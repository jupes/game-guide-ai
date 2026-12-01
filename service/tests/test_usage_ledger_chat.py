"""The cost ledger on a live `/chat` turn (agent-forge-harness-yje.5.1.2).

Every test here drives a real `TestClient` request against a real `RagService`
(slice a's retriever fake, whose `embed` calls the REAL `embed_query`, and a
fake LLM client), with a twin ledger installed where `_build_stores` puts the
real one — `service.app._state["ledger"]`, through `monkeypatch`, so it is
restored after every test — and found by the provider `service.app` registers
at import, the only way a turn ever finds one. `chat()` itself is untouched by
this slice; these tests are what shows it did not need to be.

The questions, in order: what a turn writes; that it is written once, after the
last provider call, with nothing held open across any provider call; that a
turn nobody may take writes nothing; that no ledger failure of any kind can
change what the user gets back; that the log line and the row are independent
sinks; that no private text reaches a row; and that a store built outside any
lifespan cannot outlive the registry it was built into.

Every assertion about what was written is made from the test body, on lists
collected outside the callbacks that fill them, and asserts the count first.

Run from repo root:
    uv run --frozen --no-sync python -m pytest service/tests/test_usage_ledger_chat.py -q
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import openai
import psycopg
import pytest

import config
from service import app as appmod
from service import generate as generate_module
from service import service_runtime, usage_capture
from service.app import app, get_message_store, get_service, require_session
from service.db import Database, InMemoryDatabase, PoolSettings
from service.history import InMemoryMessageStore
from service.rag import RagService
from service.session import SessionData
from service.tests.test_usage_capture_chat import _MODE_SCRIPTS, _client, _post, _reset_service_overrides
from service.tests.test_usage_capture_graph import (
    _NO_MARKERS_ANSWER,
    _SUGG_JSON,
    _EmbeddingRetriever,
    _FakeEmbeddingsClient,
    _result,
    _ScriptedLLM,
    _SeqLLM,
    _service,
)
from service.usage_capture import AttemptRow
from service.usage_ledger import (
    SEED_PRICE_REVISIONS,
    InMemoryUsageLedgerStore,
    LedgerWriter,
    PostgresUsageLedgerStore,
    StoredAttempt,
    UsageDay,
)
from service.workbench_load import InMemoryWorkbenchLoad

_REQUEST = httpx.Request("POST", "https://api.openai.com/v1/chat/completions")
#: After the seed's effective_from, so a generation row is priced by it.
NOW = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _clear_overrides() -> Iterator[None]:
    yield
    _reset_service_overrides()
    app.dependency_overrides.pop(require_session, None)


@pytest.fixture(autouse=True)
def _fixed_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_capture, "ledger_clock", lambda: NOW)


@pytest.fixture
def no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(generate_module, "_RETRY_BACKOFF_SECONDS", 0.0)


# ---------------------------------------------------------------------------
# The twin ledger, and an event list that says when each thing happened
# ---------------------------------------------------------------------------

class _Ledger:
    """The installed sink's world. `events` interleaves the provider calls
    (each with how many ledger transactions were open during it) and the
    ledger transactions' openings and endings."""

    def __init__(self) -> None:
        self.inner = InMemoryDatabase()
        self.store = InMemoryUsageLedgerStore(self.inner)
        self.events: list[Any] = []
        self.open = 0
        self.writes: list[list[AttemptRow]] = []

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        self.events.append("ledger transaction opens")
        self.open += 1
        try:
            with self.inner.transaction() as unit:
                yield unit
        finally:
            self.open -= 1
            self.events.append("ledger transaction ends")

    def provider_called(self) -> None:
        self.events.append(("provider call", self.open))

    def rows(self) -> list[StoredAttempt]:
        """Everything stored, turn by turn, in attempt order."""
        stored: list[StoredAttempt] = []
        seen: list[str] = []
        for batch in self.writes:
            for row in batch:
                if row.operation_id not in seen:
                    seen.append(row.operation_id)
        with self.inner.transaction() as unit:
            for operation_id in seen:
                stored.extend(self.store.attempts_for_operation(unit, operation_id))
        return stored


class _Writer(LedgerWriter):
    """The real writer, keeping a copy of what it was handed."""

    def __init__(self, ledger: _Ledger) -> None:
        super().__init__(ledger.store, ledger)
        self._ledger = ledger

    def write(self, rows: Sequence[AttemptRow]) -> int:
        self._ledger.writes.append(list(rows))
        return super().write(rows)


@pytest.fixture
def ledger(monkeypatch: pytest.MonkeyPatch) -> _Ledger:
    world = _Ledger()
    monkeypatch.setitem(appmod._state, "ledger", _Writer(world))
    return world


@pytest.fixture
def usage_day(ledger: _Ledger, monkeypatch: pytest.MonkeyPatch) -> UsageDay:
    """The daily caps' reader (agent-forge-harness-u2uj), over the SAME twin
    `ledger` writes into -- a turn that spends the ledger is a turn the caps
    see, with no gap between the write and the read."""
    day = UsageDay(ledger.store, ledger, InMemoryWorkbenchLoad(ledger.inner))
    monkeypatch.setitem(appmod._state, "usage_day", day)
    return day


@pytest.fixture
def records(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Slice a's log records, collected through its own seam."""
    collected: list[dict[str, Any]] = []
    monkeypatch.setattr(
        usage_capture, "_emit_record", lambda operation, fields: collected.append(dict(fields)),
    )
    return collected


class _WatchedLLM:
    def __init__(self, inner: Any, ledger: _Ledger) -> None:
        self._inner, self._ledger = inner, ledger

    def invoke(self, input: Any, config: Any = None, **kwargs: Any) -> Any:  # noqa: A002 - LLMClient's name
        self._ledger.provider_called()
        return self._inner.invoke(input, config=config, **kwargs)


class _WatchedEmbeddings(_FakeEmbeddingsClient):
    def __init__(self, ledger: _Ledger) -> None:
        super().__init__(prompt_tokens=9)
        self._ledger = ledger

    def create(self, model: Any, input: Any) -> Any:  # noqa: A002 - the SDK's parameter name
        self._ledger.provider_called()
        return super().create(model, input)


def _watched(llm: Any, ledger: _Ledger) -> RagService:
    return _service(_WatchedLLM(llm, ledger), embed_client=_WatchedEmbeddings(ledger))


def _rate_limited() -> openai.RateLimitError:
    response = httpx.Response(429, headers={"retry-after": "17"}, request=_REQUEST)
    return openai.RateLimitError("rate limited", response=response, body=None)


# ---------------------------------------------------------------------------
# What a turn writes
# ---------------------------------------------------------------------------

def test_a_spell_turn_writes_one_row_per_attempt_under_one_operation(ledger: _Ledger) -> None:
    response = _post(_client(_service(_SeqLLM(_MODE_SCRIPTS["spell"]))))

    assert response.status_code == 200, response.text
    rows = ledger.rows()
    assert len(rows) == 4
    assert [(r.attempt_index, r.purpose, r.retry_index) for r in rows] == [
        (0, "embedding", 0), (1, "answer", 0), (2, "suggestions", 0), (3, "spell_structuring", 0),
    ]
    assert len({r.operation_id for r in rows}) == 1
    assert {(r.operation, r.mode, r.billed_account_id, r.actor_kind, r.campaign_id) for r in rows} == {
        ("chat_turn", "spell", 1, "account", None),
    }
    assert {r.occurred_at for r in rows} == {NOW}
    [seed] = SEED_PRICE_REVISIONS
    assert [r.price_revision_id for r in rows] == [None, seed.id, seed.id, seed.id], (
        "generation rows carry the seed's revision; nothing prices the embedding yet"
    )


def test_a_flaky_answer_advances_the_attempt_index_across_its_retries(ledger: _Ledger, no_backoff: None) -> None:
    llm = _ScriptedLLM([_rate_limited(), _rate_limited(), _NO_MARKERS_ANSWER])

    response = _post(_client(_service(llm)), mode="rules")

    assert response.status_code == 200, response.text
    rows = ledger.rows()
    assert [(r.attempt_index, r.purpose, r.retry_index, r.status) for r in rows] == [
        (0, "embedding", 0, "ok"), (1, "answer", 0, "error"), (2, "answer", 1, "error"), (3, "answer", 2, "ok"),
    ]


def test_one_ledger_transaction_per_turn_after_the_last_provider_call(ledger: _Ledger) -> None:
    """The budget, as behaviour: the turn's rows are written once, after its
    last provider call, and no ledger transaction is open during any of them."""
    response = _post(_client(_watched(_SeqLLM(_MODE_SCRIPTS["spell"]), ledger)))

    assert response.status_code == 200, response.text
    assert ledger.events == [
        ("provider call", 0), ("provider call", 0), ("provider call", 0), ("provider call", 0),
        "ledger transaction opens", "ledger transaction ends",
    ]
    assert [len(batch) for batch in ledger.writes] == [4]


def test_a_turn_refused_by_a_gate_writes_nothing_and_opens_nothing(ledger: _Ledger) -> None:
    app.dependency_overrides[require_session] = lambda: SessionData(user_id=1, role="player")

    response = _post(_client(_watched(_SeqLLM(_MODE_SCRIPTS["gm"]), ledger)), mode="gm")

    assert response.status_code == 403
    assert ledger.events == []
    assert ledger.writes == []


def test_a_turn_with_no_embedding_key_writes_nothing_and_opens_nothing(
    ledger: _Ledger, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing key raises before any request is sent: not an attempt."""
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    retriever = _EmbeddingRetriever(_result(), embed_client=None)
    svc = RagService(retriever=retriever, llm_client=_WatchedLLM(_SeqLLM(["unused"]), ledger))

    response = _post(_client(svc), mode="rules")

    assert response.status_code == 503, response.text
    assert retriever.calls == 1, "the embedding really was attempted and refused"
    assert ledger.events == []
    assert ledger.writes == []


def test_a_provider_rate_limit_is_still_a_429_and_its_attempts_are_written(
    ledger: _Ledger, records: list[dict[str, Any]], no_backoff: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured = _post(_client(_service(_ScriptedLLM([_rate_limited()]))), mode="sage")
    _reset_service_overrides()
    monkeypatch.delitem(appmod._state, "ledger", raising=False)
    control = _post(_client(_service(_ScriptedLLM([_rate_limited()]))), mode="sage")

    assert captured.status_code == control.status_code == 429
    assert captured.content == control.content
    assert captured.headers.get("retry-after") == control.headers.get("retry-after") == "17"
    rows = ledger.rows()
    first_turn = [r for r in records if r["operation_id"] == rows[0].operation_id] if rows else []
    assert len(rows) >= 2, "the embedding and at least one answer attempt"
    assert [(r.purpose, r.retry_index, r.status) for r in rows] == [
        (r["purpose"], r["retry_index"], r["status"]) for r in first_turn
    ], "one row per attempt the log line witnessed"
    assert rows[-1].status == "error"


# ---------------------------------------------------------------------------
# The daily caps, from the ledger a real turn just wrote (agent-forge-harness-u2uj)
# ---------------------------------------------------------------------------

def _timed_out() -> openai.APITimeoutError:
    return openai.APITimeoutError(request=_REQUEST)


def test_a_turn_that_fails_after_a_provider_attempt_spends_the_pilot_day(
    ledger: _Ledger, usage_day: UsageDay, no_backoff: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn that reaches a provider and then fails still counts: `chat()`
    reads the pilot day from `metering.provider_attempts`, never from
    `chat.messages`, so the old `calls_today()` count (which this turn never
    reaches -- it 502s before persistence) would have missed it entirely."""
    monkeypatch.setattr(config, "CHAT_DAILY_CAP", 1)

    first = _post(_client(_service(_ScriptedLLM([_timed_out()]))), mode="sage", conversation_id="c-1")
    assert first.status_code == 502, first.text
    assert ledger.rows(), "the failed turn wrote at least one row"

    second = _post(_client(_service(_ScriptedLLM([_timed_out()]))), mode="sage", conversation_id="c-2")
    assert second.status_code == 429
    assert second.headers["x-chat-throttled"] == "daily"

    # Positive control: the identical two turns, but the day reader answers
    # from an EMPTY twin -- without it, a bug that always refuses could not
    # be told apart from this test correctly proving the ledger is read.
    empty = _Ledger()
    empty_day = UsageDay(empty.store, empty, InMemoryWorkbenchLoad(empty.inner))
    monkeypatch.setitem(appmod._state, "usage_day", empty_day)
    control_first = _post(_client(_service(_ScriptedLLM([_timed_out()]))), mode="sage", conversation_id="c-3")
    assert control_first.status_code == 502
    control_second = _post(_client(_service(_ScriptedLLM([_timed_out()]))), mode="sage", conversation_id="c-4")
    assert control_second.status_code != 429


def test_a_turn_whose_embedding_times_out_spends_the_pilot_day(
    ledger: _Ledger, usage_day: UsageDay, no_backoff: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A turn whose EMBEDDING attempt times out still spends the pilot day: the
    ledger counts an operation with an attempt at a provider, whatever its
    status -- including a turn that never reaches the LLM at all because the
    embedding call is where it failed (agent-forge-harness-u2uj, H-1)."""
    monkeypatch.setattr(config, "CHAT_DAILY_CAP", 1)
    failing_embeddings = _FakeEmbeddingsClient(error=_timed_out())

    first = _post(
        _client(_service(_ScriptedLLM(["unused"]), embed_client=failing_embeddings)),
        mode="sage", conversation_id="c-1",
    )
    assert first.status_code == 503, first.text
    rows = ledger.rows()
    assert rows, "the failed embedding wrote at least one row"
    assert {r.status for r in rows} == {"error"}

    second = _post(
        _client(_service(_ScriptedLLM(["unused"]), embed_client=failing_embeddings)),
        mode="sage", conversation_id="c-2",
    )
    assert second.status_code == 429
    assert second.headers["x-chat-throttled"] == "daily"


def test_a_failed_turn_spends_its_own_accounts_day_and_nobody_elses(
    ledger: _Ledger, usage_day: UsageDay, no_backoff: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from service.chat_api import ACCOUNT_CAP_DETAIL

    monkeypatch.setattr(config, "CHAT_ACCOUNT_DAILY_CAP", 1)
    monkeypatch.setattr(config, "CHAT_DAILY_CAP", 500)

    first = _post(_client(_service(_ScriptedLLM([_timed_out()]))), mode="sage", conversation_id="c-1")
    assert first.status_code == 502, first.text

    second = _post(_client(_service(_ScriptedLLM([_timed_out()]))), mode="sage", conversation_id="c-2")
    assert second.status_code == 429
    assert second.headers["x-chat-throttled"] == "account"
    assert second.json() == {"detail": ACCOUNT_CAP_DETAIL}
    assert "retry-after" not in second.headers

    app.dependency_overrides[require_session] = lambda: SessionData(user_id=2, role="player")
    third = _post(_client(_service(_ScriptedLLM([_NO_MARKERS_ANSWER]))), mode="rules", conversation_id="c-3")
    assert third.status_code == 200, third.text


def test_a_cap_refusal_names_no_model(
    ledger: _Ledger, usage_day: UsageDay, no_backoff: None, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """D-9: neither the account nor the pilot refusal names a model, an alias
    or a provider, in the body or in any header value."""
    from service.model_catalog import CATALOG, DEFAULT_ALIAS, get_profile

    profile = get_profile(DEFAULT_ALIAS)
    assert profile is not None
    words = {"openai", DEFAULT_ALIAS, profile.display_name, profile.api_model, *CATALOG}

    monkeypatch.setattr(config, "CHAT_ACCOUNT_DAILY_CAP", 1)
    _post(_client(_service(_ScriptedLLM([_timed_out()]))), mode="sage", conversation_id="c-1")
    account_refusal = _post(_client(_service(_ScriptedLLM([_timed_out()]))), mode="sage", conversation_id="c-2")
    assert account_refusal.status_code == 429 and account_refusal.headers["x-chat-throttled"] == "account"

    monkeypatch.setattr(config, "CHAT_ACCOUNT_DAILY_CAP", 500)
    monkeypatch.setattr(config, "CHAT_DAILY_CAP", 0)
    daily_refusal = _post(_client(_service(_ScriptedLLM([_timed_out()]))), mode="sage", conversation_id="c-3")
    assert daily_refusal.status_code == 429 and daily_refusal.headers["x-chat-throttled"] == "daily"

    for response in (account_refusal, daily_refusal):
        haystack = response.text + "\n" + "\n".join(f"{k}: {v}" for k, v in response.headers.items())
        for word in words:
            assert word.lower() not in haystack.lower(), word


# ---------------------------------------------------------------------------
# Isolation: no ledger failure changes a status, a body or a header
# ---------------------------------------------------------------------------

class _BrokenStore(InMemoryUsageLedgerStore):
    def record_attempts(self, unit: Any, rows: Sequence[AttemptRow]) -> int:
        raise RuntimeError("INSERT ... VALUES ('zzq-secret')")


class _BrokenDatabase:
    def transaction(self) -> Any:
        raise psycopg.OperationalError("connection to 10.0.0.1 refused zzq-secret")


@contextmanager
def _failing_sink(failure: str) -> Iterator[tuple[Any, str]]:
    """A sink whose one write fails the named way, and the class it fails with."""
    if failure == "the store raises":
        twin = InMemoryDatabase()
        yield LedgerWriter(_BrokenStore(twin), twin), "RuntimeError"
    elif failure == "the gate times out":
        gated = Database(
            "postgresql://ledger@127.0.0.1:9/nowhere", PoolSettings(sync_max=1, async_max=0, acquire_timeout_s=1),
        )
        gate = gated._gate
        assert gate is not None and gate.acquire(timeout=1), "the gate's one slot is taken"
        try:
            yield LedgerWriter(PostgresUsageLedgerStore(), gated), "PoolTimeout"
        finally:
            gate.release()
    else:
        yield LedgerWriter(InMemoryUsageLedgerStore(InMemoryDatabase()), _BrokenDatabase()), "OperationalError"


FAILURES = ["the store raises", "the gate times out", "db.transaction raises"]


def _warnings(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if r.levelno >= logging.WARNING]


@pytest.mark.parametrize("failure", FAILURES)
@pytest.mark.parametrize(("mode", "field", "rows"), [("spell", "spell_content", 4), ("gm", "stat_block", 3)])
def test_a_failing_ledger_changes_nothing_the_user_gets(
    mode: str, field: str, rows: int, failure: str, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delitem(appmod._state, "ledger", raising=False)
    control = _post(_client(_service(_SeqLLM(_MODE_SCRIPTS[mode]))), mode=mode)
    _reset_service_overrides()
    assert control.status_code == 200, control.text
    assert control.json()[field] is not None

    caplog.set_level(logging.WARNING)
    caplog.clear()
    with _failing_sink(failure) as (sink, error):
        monkeypatch.setitem(appmod._state, "ledger", sink)
        broken = _post(_client(_service(_SeqLLM(_MODE_SCRIPTS[mode]))), mode=mode)

    assert broken.status_code == control.status_code
    assert broken.content == control.content
    assert dict(broken.headers) == dict(control.headers)
    assert [r.getMessage() for r in _warnings(caplog)] == [
        f"usage ledger write failed (rows={rows}, error={error})",
    ]


@pytest.mark.parametrize("failure", FAILURES)
def test_a_failing_ledger_leaves_a_429_exactly_as_it_was(
    failure: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, no_backoff: None,
) -> None:
    monkeypatch.delitem(appmod._state, "ledger", raising=False)
    control = _post(_client(_service(_ScriptedLLM([_rate_limited()]))), mode="sage")
    _reset_service_overrides()
    assert control.status_code == 429

    caplog.clear()
    with _failing_sink(failure) as (sink, error):
        monkeypatch.setitem(appmod._state, "ledger", sink)
        broken = _post(_client(_service(_ScriptedLLM([_rate_limited()]))), mode="sage")

    assert broken.status_code == 429
    assert broken.content == control.content
    assert broken.headers.get("retry-after") == control.headers.get("retry-after") == "17"
    ledger_warnings = [r.getMessage() for r in _warnings(caplog) if "ledger" in r.getMessage()]
    assert len(ledger_warnings) == 1
    assert ledger_warnings[0].endswith(f"error={error})")
    for text in ("zzq-secret", "10.0.0.1", "rate limited"):
        assert text not in ledger_warnings[0]


# ---------------------------------------------------------------------------
# Two independent sinks
# ---------------------------------------------------------------------------

def test_a_raising_emitter_still_leaves_the_rows(ledger: _Ledger, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def broken(operation: Any, fields: Any) -> None:
        calls.append(1)
        raise RuntimeError("the emitter is broken")

    monkeypatch.setattr(usage_capture, "_emit_record", broken)
    response = _post(_client(_service(_SeqLLM(_MODE_SCRIPTS["spell"]))))

    assert response.status_code == 200, response.text
    assert len(calls) == 4, "the emitter really was called, and raised, for every attempt"
    assert [r.purpose for r in ledger.rows()] == ["embedding", "answer", "suggestions", "spell_structuring"]


def test_a_raising_ledger_still_lets_every_log_line_out(
    records: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch,
) -> None:
    with _failing_sink("the store raises") as (sink, _):
        monkeypatch.setitem(appmod._state, "ledger", sink)
        response = _post(_client(_service(_SeqLLM(_MODE_SCRIPTS["spell"]))))

    assert response.status_code == 200, response.text
    assert [r["purpose"] for r in records] == ["embedding", "answer", "suggestions", "spell_structuring"]
    assert {frozenset(r) for r in records} == {usage_capture.EXPECTED_KEYS}


# ---------------------------------------------------------------------------
# X-7: no private text reaches a row
# ---------------------------------------------------------------------------

def test_no_prompt_answer_filename_attachment_or_email_reaches_any_row(ledger: _Ledger) -> None:
    unique_prompt = "zzqprompt-5d1c what does my homebrew file say"
    unique_answer = "zzqanswer-0b7e the orb hums with malice [1]."
    unique_filename = "zzqfilename-73aa.txt"
    unique_attachment = "zzqattachment-19fe the vault lies north"
    email = "player@example.com"
    store = InMemoryMessageStore()
    store.append_attachment("c-fixed", unique_filename, "text/plain", unique_attachment)
    llm = _SeqLLM([unique_answer, _SUGG_JSON, _MODE_SCRIPTS["spell"][2]])

    response = _post(_client(_service(llm), store=store), prompt=f"{unique_prompt} {email}")

    assert response.status_code == 200, response.text
    rows = ledger.rows()
    assert len(rows) == 4, "rows must exist before a privacy assertion means anything"
    for row in rows:
        values = dataclasses.asdict(row).values()
        for value in values:
            text = str(value)
            for secret in (unique_prompt, unique_answer, unique_filename, unique_attachment, email):
                assert secret not in text
            assert "@" not in text


# ---------------------------------------------------------------------------
# No sink outlives the registry it was built into
# ---------------------------------------------------------------------------

def test_the_app_registers_the_one_provider_and_it_answers_the_store_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer = _Writer(_Ledger())
    monkeypatch.delitem(appmod._state, "ledger", raising=False)
    assert usage_capture._ledger_provider is not None, "service.app registers it at import"
    assert usage_capture.installed_ledger() is None

    monkeypatch.setitem(appmod._state, "ledger", writer)
    assert usage_capture.installed_ledger() is writer

    monkeypatch.delitem(appmod._state, "ledger")
    assert usage_capture.installed_ledger() is None


def test_a_store_built_outside_any_lifespan_cannot_outlive_its_registry(caplog: pytest.LogCaptureFixture) -> None:
    """What `service/tests/test_startup_recovery.py` does: `recover_database`
    builds the stores with no lifespan around them, and the test's fixture then
    restores the registry it saved. The PostgreSQL ledger goes with it. A sink
    that outlived it would be handed every later test's turn, and each of those
    turns would log a failed write to a database that is not there."""
    saved = dict(appmod._state)
    try:
        service_runtime._build_stores(
            Database("postgresql://nobody@127.0.0.1:1/none"), appmod.app.state, appmod._state,
        )
        assert isinstance(usage_capture.installed_ledger(), LedgerWriter), "built like the other stores"
    finally:
        appmod._state.clear()
        appmod._state.update(saved)
    assert usage_capture.installed_ledger() is None

    caplog.set_level(logging.WARNING)
    caplog.clear()
    response = _post(_client(_service(_SeqLLM(_MODE_SCRIPTS["spell"]))))

    assert response.status_code == 200, response.text
    assert [r.getMessage() for r in _warnings(caplog)] == []


def test_the_message_store_override_is_reset_between_tests() -> None:
    """Sanity for the fixtures above: nothing this module installs outlives it."""
    assert get_service not in app.dependency_overrides
    assert get_message_store not in app.dependency_overrides
    assert "ledger" not in appmod._state
    assert usage_capture.installed_ledger() is None
