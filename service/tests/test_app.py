"""
Endpoint tests for the FastAPI app — TestClient with a mocked RagService
(no DB, no LLM). Overrides the get_service dependency.

Run from repo root:
    uv run --with '.[test]' python -m pytest service/test_app.py -q
"""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient

from service import service_runtime, usage_capture
from service.app import app, get_message_store, get_service, get_usage_day
from service.db import Database
from service.history import InMemoryMessageStore
from service.model_catalog import DEFAULT_ALIAS, public_model_id
from service.models import Abilities, ChatMode, ChatResponse, Source, StatBlockContent
from service.usage_ledger import DayCount
from service.workbench_contracts import CHAT_TEXT_MAX_CHARS


class _FakeService:
    def __init__(self, response): self._r = response
    def answer(self, prompt, mode="sage", conversation_id=None,
               attachment_context=None, attachment_label=None):
        # Echo mode and conversation_id back onto the canned response so tests can assert them.
        resp = self._r
        if mode != resp.mode.value or conversation_id != resp.conversation_id:
            from service.models import ChatMode as _CM
            return ChatResponse(
                answer=resp.answer,
                sources=resp.sources,
                answerable=resp.answerable,
                mode=_CM(mode),
                conversation_id=conversation_id,
            )
        return resp


def _client(response):
    app.dependency_overrides[get_service] = lambda: _FakeService(response)
    return TestClient(app)


_GROUNDED = ChatResponse(
    answer="A basilisk petrifies with its gaze [1].",
    sources=[Source(book="mm-5e", section="Stat Block", entity="Basilisk", page=12,
                    snippet="Armor Class 15 ...")],
    answerable=True,
    mode=ChatMode.sage,
    conversation_id=None,
)
_REFUSAL = ChatResponse(answer="I couldn't find that in the D&D 5e sources I have.",
                        sources=[], answerable=False, mode=ChatMode.sage, conversation_id=None)


def test_chat_happy_path():
    c = _client(_GROUNDED)
    try:
        r = c.post("/chat", json={"prompt": "What is a Basilisk?"})
        assert r.status_code == 200
        body = r.json()
        assert body["answerable"] is True
        assert "basilisk" in body["answer"].lower()
        assert body["sources"][0]["entity"] == "Basilisk"
    finally:
        app.dependency_overrides.clear()


def test_chat_refusal_path():
    c = _client(_REFUSAL)
    try:
        r = c.post("/chat", json={"prompt": "How do I evolve my Pokemon?"})
        assert r.status_code == 200
        body = r.json()
        assert body["answerable"] is False
        assert body["sources"] == []
    finally:
        app.dependency_overrides.clear()


def test_chat_empty_prompt_422():
    c = _client(_GROUNDED)
    try:
        r = c.post("/chat", json={"prompt": ""})
        assert r.status_code == 422   # pydantic min_length=1
    finally:
        app.dependency_overrides.clear()


def test_chat_missing_prompt_422():
    c = _client(_GROUNDED)
    try:
        r = c.post("/chat", json={})
        assert r.status_code == 422
    finally:
        app.dependency_overrides.clear()


def test_service_not_ready_503():
    # No override + empty state → get_service raises 503
    app.dependency_overrides.clear()
    from service import app as appmod
    appmod._state.pop("rag", None)
    c = TestClient(app)
    r = c.post("/chat", json={"prompt": "What is a Basilisk?"})
    assert r.status_code == 503


def test_healthz_ready_is_a_json_boolean():
    """`ready` is a real boolean, not the stringified "True"/"False" it once
    was — machine consumers (healthchecks, --wait) must not string-match."""
    c = _client(_GROUNDED)
    try:
        body = c.get("/healthz").json()
        assert body["status"] == "ok"
        assert isinstance(body["ready"], bool)
    finally:
        app.dependency_overrides.clear()


def test_deploy_readiness_reports_only_rag_and_migration_state(monkeypatch):
    from unittest.mock import Mock

    from service import app as appmod

    monkeypatch.delenv("K_REVISION", raising=False)
    streams = Mock()
    streams.health.side_effect = AssertionError("readiness collected realtime health")
    monkeypatch.setitem(appmod._state, "table_streams", streams)
    monkeypatch.delitem(appmod._state, "rag", raising=False)
    monkeypatch.delitem(appmod._state, "migrations", raising=False)
    client = TestClient(app)
    response = client.get("/health/ready")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {"ready": False, "migrations": "unchecked"}

    monkeypatch.setitem(appmod._state, "rag", object())
    for state in ("unavailable", "failed", "ahead", "current"):
        monkeypatch.setitem(appmod._state, "migrations", state)
        assert client.get("/health/ready").json() == {"ready": True, "migrations": state}
    streams.health.assert_not_called()


def test_deploy_readiness_identifies_the_cloud_run_revision(monkeypatch):
    monkeypatch.setenv("K_REVISION", "game-guide-ai-00042-abc")
    client = TestClient(app)
    response = client.get("/health/ready")
    assert response.json()["revision"] == "game-guide-ai-00042-abc"
    assert response.headers["cache-control"] == "no-store"
    assert "revision" not in client.get("/healthz").json()


def test_readiness_proxy_probe_counts_only_the_suffix_and_never_returns_an_ip(monkeypatch):
    import config

    monkeypatch.setenv("K_REVISION", "svc-00042-abc")
    monkeypatch.setattr(config, "AUTH_TRUSTED_PROXY_HOPS", 1)
    client = TestClient(app)
    marker = "192.0.2.81, 198.51.100.82"
    single = marker + ", 1.1.1.1"
    double = single + ", 8.8.4.4"

    def observe(chain):
        response = client.get("/health/ready", headers={"X-Forwarded-For": chain})
        assert response.headers["cache-control"] == "no-store"
        assert "1.1.1.1" not in response.text and "8.8.4.4" not in response.text
        return response.json().get("proxy_probe")

    assert observe(single) == {"hops": 1, "selected": True}
    assert observe(double) == {"hops": 2, "selected": False}
    monkeypatch.setattr(config, "AUTH_TRUSTED_PROXY_HOPS", 2)
    assert observe(double) == {"hops": 2, "selected": True}
    for chain in ("1.1.1.1, 8.8.4.4", marker, marker + ", bad", single + ", 1.1.1.1",
                  single + ", 10.1.1.1", double + ", 8.8.8.8", double + " " * 256):
        assert observe(chain) is None
    duplicate = client.get("/health/ready", headers=[("X-Forwarded-For", double), ("X-Forwarded-For", single)])
    assert "proxy_probe" not in duplicate.json()
    monkeypatch.delenv("K_REVISION")
    assert observe(double) is None


def test_healthz_includes_gm_only_activity_and_listener_outage(monkeypatch):
    from unittest.mock import Mock

    from service import app as appmod
    from service.gm_stream_reads import GmWatch
    from service.gm_streams import GmStreams, _Viewer
    from service.table_streams import TableStreams

    fanout = Mock(stream_count=0, listening=False)
    table = TableStreams(Mock(), fanout)
    gm = GmStreams(Mock(), Mock(), table)
    viewer = _Viewer(GmWatch("private-campaign", 42))
    gm._viewers.add(viewer)
    monkeypatch.setitem(appmod._state, "table_streams", table)
    monkeypatch.setitem(appmod._state, "gm_streams", gm)
    client = TestClient(app)
    expected = {"listener": "reconnecting", "streams": 0, "cap": 16, "gm_streams": 1, "gm_cap": 4,
                "total_streams": 1, "total_cap": 20}
    assert client.get("/healthz").json()["realtime"] == expected
    fanout.listening = True
    assert client.get("/healthz").json()["realtime"] == {**expected, "listener": "listening"}
    viewer.closed = True
    fanout.listening = False
    assert client.get("/healthz").json()["realtime"] == {**expected, "listener": "idle", "gm_streams": 0,
                                                         "total_streams": 0}


def test_get_models_returns_default_and_enabled_catalog():
    # b8o.1 (Checkpoint 1): only the read surface exists yet — no request
    # actually uses model_preference until b8o.2.
    c = TestClient(app)
    body = c.get("/models").json()
    assert body["default"] == "auto"
    ids = [m["id"] for m in body["models"]]
    assert ids[0] == "auto"
    # D-9 (au3): the enabled model is listed by its public id, not its alias.
    assert public_model_id(DEFAULT_ALIAS) in ids
    assert DEFAULT_ALIAS not in ids


def test_get_models_auto_entry_has_no_tier_or_attachment_fields():
    # auto is a routing strategy, not a concrete model profile — it must not
    # look like one to a client trying to distinguish them.
    c = TestClient(app)
    auto = c.get("/models").json()["models"][0]
    assert auto["id"] == "auto"
    assert "tier" not in auto
    assert "supports_attachments" not in auto
    assert "description" in auto


def test_get_models_never_leaks_secret_or_provider_fields():
    # TDD row 1: the catalog + endpoint must never expose keys, secret names,
    # base URLs, or the exact provider model/snapshot string — only a public
    # id is expected to appear (D-9, au3: not even the alias).
    c = TestClient(app)
    serialized = str(c.get("/models").json())
    for leaked in ("OPENAI_API_KEY", "api_model", "base_url", "secret_env"):
        assert leaked not in serialized


def test_response_schema():
    c = _client(_GROUNDED)
    try:
        body = c.post("/chat", json={"prompt": "x"}).json()
        # z7fl.1: ChatResponse grew spell_content (Checkpoint A) and
        # stat_block (Checkpoint B) — both None-valued here, but FastAPI's
        # response_model has no exclude_none, so the keys are always present.
        # This exact-set assertion must track every field ChatResponse
        # serializes, or it silently drifts.
        assert set(body.keys()) == {
            "answer", "sources", "answerable", "mode", "conversation_id", "suggestions",
            "routing", "suggestions_routing",
            "spell_content", "stat_block",
        }
        assert set(body["sources"][0].keys()) == {"book", "chapter", "section", "entity", "page", "snippet"}
    finally:
        app.dependency_overrides.clear()


def test_abilities_int_field_serializes_with_wire_key_int_not_int_underscore():
    """Behavior 8c: Abilities.int_ (the Python attribute, avoiding a builtin-
    shadowing collision) must serialize on the wire as "int", matching the
    frontend contract's ability-key set exactly. Pydantic v2's Field(alias=)
    covers both validation AND serialization by default, but that's easy to
    get backwards (e.g. with a validation-only `validation_alias`) -- this
    pins the direction that actually matters for API consumers."""
    sb = StatBlockContent(name="Goblin", ac=15, hp=7, abilities=Abilities(int_=10))
    dumped = sb.model_dump(mode="json", by_alias=True)
    assert dumped["abilities"] == {
        "str": None, "dex": None, "con": None, "int": 10, "wis": None, "cha": None,
    }
    assert "int_" not in dumped["abilities"]


# ---------------------------------------------------------------------------
# CP-F4.1 — ChatMode enum + API contract (behavior #15)
# ---------------------------------------------------------------------------

def test_chat_default_mode_is_sage():
    """Omitting mode defaults to sage — backward compatible."""
    c = _client(_GROUNDED)
    try:
        r = c.post("/chat", json={"prompt": "What is a Basilisk?"})
        assert r.status_code == 200
        assert r.json()["mode"] == "sage"
    finally:
        app.dependency_overrides.clear()


def test_chat_mode_and_conversation_id_echoed():
    """mode and conversation_id are accepted and echoed back."""
    c = _client(_GROUNDED)
    try:
        r = c.post("/chat", json={"prompt": "x", "mode": "spell", "conversation_id": "abc123"})
        assert r.status_code == 200
        body = r.json()
        assert body["mode"] == "spell"
        assert body["conversation_id"] == "abc123"
    finally:
        app.dependency_overrides.clear()


def test_chat_invalid_mode_422():
    """Invalid mode value produces a 422 validation error."""
    c = _client(_GROUNDED)
    try:
        r = c.post("/chat", json={"prompt": "x", "mode": "invalid_mode"})
        assert r.status_code == 422
    finally:
        app.dependency_overrides.clear()


def test_chat_all_valid_modes_accepted():
    """All four mode values are accepted without error."""
    c = _client(_GROUNDED)
    try:
        for mode in ("sage", "spell", "rules", "gm"):
            r = c.post("/chat", json={"prompt": "x", "mode": mode})
            assert r.status_code == 200, f"mode={mode!r} should return 200"
    finally:
        app.dependency_overrides.clear()


def test_chat_resolves_with_static_mount():
    """POST /chat is not shadowed by a '/' StaticFiles mount (API routes registered first)."""
    import tempfile

    from fastapi.staticfiles import StaticFiles

    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "index.html").write_text("<html>ui</html>")
        saved_routes = list(app.router.routes)
        app.mount("/", StaticFiles(directory=tmp, html=True), name="_test_static")
        try:
            c = _client(_GROUNDED)
            r = c.post("/chat", json={"prompt": "test"})
            assert r.status_code == 200
            assert r.json()["answerable"] is True
        finally:
            app.router.routes[:] = saved_routes
            app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 02t.2 — /chat error handling + structured logging
# Upstream LLM errors -> 502, retrieval/DB errors -> 503, real bugs -> 500.
# ---------------------------------------------------------------------------

import logging  # noqa: E402


class _RaisingService:
    """Fake RagService whose answer() always raises a supplied exception."""

    def __init__(self, exc): self._exc = exc
    def answer(self, prompt, mode="sage", conversation_id=None,
               attachment_context=None, attachment_label=None):
        raise self._exc


def _client_raising(exc):
    app.dependency_overrides[get_service] = lambda: _RaisingService(exc)
    return TestClient(app, raise_server_exceptions=False)


class _RecordingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


class _CaptureLogs:
    """Attach a handler to the service.app logger and collect emitted records."""

    def __init__(self, name: str = "service.app") -> None:
        self.logger = logging.getLogger(name)
        self._handler = _RecordingHandler()

    @property
    def records(self) -> list[logging.LogRecord]:
        return self._handler.records

    def __enter__(self) -> _CaptureLogs:
        self._prev_level = self.logger.level
        self.logger.addHandler(self._handler)
        self.logger.setLevel(logging.DEBUG)
        return self

    def __exit__(self, *exc: object) -> None:
        self.logger.removeHandler(self._handler)
        self.logger.setLevel(self._prev_level)


def _make_llm_error():
    """An openai.APIError instance without invoking its strict constructor."""
    import openai

    class _FakeAPIError(openai.APIError):
        def __init__(self): pass

    return _FakeAPIError()


def test_chat_llm_upstream_error_502():
    """openai.APIError from answer() maps to 502 Bad Gateway."""
    c = _client_raising(_make_llm_error())
    try:
        r = c.post("/chat", json={"prompt": "What is a Basilisk?"})
        assert r.status_code == 502
    finally:
        app.dependency_overrides.clear()


def test_chat_db_upstream_error_503():
    """psycopg.Error (retrieval backend) from answer() maps to 503."""
    import psycopg

    c = _client_raising(psycopg.OperationalError("connection refused"))
    try:
        r = c.post("/chat", json={"prompt": "What is a Basilisk?"})
        assert r.status_code == 503
    finally:
        app.dependency_overrides.clear()


def test_chat_internal_error_500():
    """An unexpected bug (ValueError) maps to 500, not 503."""
    c = _client_raising(ValueError("off-by-one in citation builder"))
    try:
        r = c.post("/chat", json={"prompt": "What is a Basilisk?"})
        assert r.status_code == 500
    finally:
        app.dependency_overrides.clear()


def test_chat_embedding_unavailable_503():
    """EmbeddingUnavailableError (e.g. missing OPENAI_API_KEY) maps to 503 —
    a service-side availability problem, not a crash (1em.3)."""
    from ingestion.retrieval import EmbeddingUnavailableError

    c = _client_raising(EmbeddingUnavailableError("OPENAI_API_KEY is not set"))
    try:
        r = c.post("/chat", json={"prompt": "What is a Basilisk?"})
        assert r.status_code == 503
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# 1em.1 / CP-A — env-gated reranker wiring (RAG_RERANK, default off)
# ---------------------------------------------------------------------------


def test_reranker_off_by_default():
    """With RAG_RERANK unset/false (the documented default), the app wires no
    reranker — production keeps today's behavior unless explicitly opted in."""
    import config
    from service.service_runtime import build_reranker

    assert config.RAG_RERANK is False  # documented default
    assert build_reranker() is None


def test_reranker_built_when_enabled(monkeypatch):
    """RAG_RERANK=1 at startup builds the gated cross-encoder (constructor is
    cheap — torch only loads lazily on first use). The extra-availability probe
    is stubbed present so the test runs in the extras-free CI env."""
    from ingestion.rerank import CrossEncoderReranker

    monkeypatch.setattr(service_runtime, "find_spec", lambda name: object())
    reranker = service_runtime.build_reranker(enabled=True)
    assert isinstance(reranker, CrossEncoderReranker)


def test_reranker_missing_extra_degrades_with_warning(monkeypatch):
    """RAG_RERANK=1 without the [rerank] extra installed must not break startup:
    the app serves without a reranker and logs a warning (tracing.py pattern)."""

    monkeypatch.setattr(service_runtime, "find_spec", lambda name: None)
    with _CaptureLogs() as cap:
        reranker = service_runtime.build_reranker(enabled=True)
    assert reranker is None
    blob = "\n".join(r.getMessage() for r in cap.records)
    assert "RAG_RERANK" in blob and "sentence-transformers" in blob
    assert any(r.levelno >= logging.WARNING for r in cap.records)


def test_chat_error_is_logged_with_context_no_prompt_leak():
    """Failures are logged with mode context; the raw prompt is not leaked."""
    secret_prompt = "my-secret-prompt-text-123"
    try:
        with _CaptureLogs() as cap:
            c = _client_raising(ValueError(secret_prompt))
            response = c.post("/chat", json={"prompt": secret_prompt, "mode": "spell"})
        assert response.status_code == 500
        assert response.json() == {"detail": "internal error"}
        assert cap.records, "expected an error to be logged"
        blob = "\n".join(logging.Formatter().format(r) for r in cap.records)
        assert "spell" in blob, "expected mode in log context"
        assert all(r.exc_info is None for r in cap.records)
        assert secret_prompt not in blob, "raw prompt must not be logged"
    finally:
        app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# agent-forge-harness-764 — bound ChatRequest.prompt server-side, before any
# provider work, without echoing the oversized prompt back in the 422 body.
# ---------------------------------------------------------------------------


def test_chat_prompt_over_limit_is_422_before_provider_call():
    """An over-limit prompt is rejected before svc.answer() ever runs. The fake
    service raises RuntimeError (not one of _LLM_ERRORS) if it is called, which
    _client_raising's `raise_server_exceptions=False` turns into a 500 -- so a
    422 here proves the gate ran first."""
    c = _client_raising(RuntimeError("svc.answer() should never be reached"))
    try:
        oversized = "a" * (CHAT_TEXT_MAX_CHARS + 1)
        r = c.post("/chat", json={"prompt": oversized})
        assert r.status_code == 422
    finally:
        app.dependency_overrides.clear()


def test_chat_prompt_over_limit_does_not_echo_prompt():
    """The 422 body never contains the oversized prompt (X-7 / R-12): a plain
    HTTPException goes through FastAPI's ordinary handling, not the default
    RequestValidationError handler that echoes each error's `input`.

    The whole body is pinned, not just "no long run of the filler": a partial
    echo (say the first 80 characters) would slip past a substring check. The
    canary prefix is what any truncated echo would start with."""
    c = _client(_GROUNDED)
    try:
        canary = "ECHO-CANARY-764-"
        oversized = canary + "z" * (CHAT_TEXT_MAX_CHARS + 1 - len(canary))
        r = c.post("/chat", json={"prompt": oversized})
        assert r.status_code == 422
        assert r.json() == {
            "detail": f"prompt exceeds the {CHAT_TEXT_MAX_CHARS}-character limit",
        }
        assert canary not in r.text
        assert "z" * 100 not in r.text
    finally:
        app.dependency_overrides.clear()


def test_chat_prompt_bound_answers_before_the_model_check_with_its_own_422():
    """764 x au3 (D-9, PR #119): /chat now raises two different 422s. An
    over-limit prompt that ALSO names an unknown model gets the bound's static
    body -- never the model check's, and never the prompt -- because the bound
    runs first. The control shows the same model on a within-limit prompt
    still gets the model check's own 422, word for word."""
    c = _client(_GROUNDED)
    try:
        canary = "ECHO-CANARY-764-AU3-"
        oversized = canary + "z" * (CHAT_TEXT_MAX_CHARS + 1 - len(canary))
        r = c.post("/chat", json={"prompt": oversized, "model_preference": "not-a-real-model"})
        assert r.status_code == 422
        assert r.json() == {
            "detail": f"prompt exceeds the {CHAT_TEXT_MAX_CHARS}-character limit",
        }
        assert canary not in r.text

        control = c.post("/chat", json={"prompt": "hi", "model_preference": "not-a-real-model"})
        assert control.status_code == 422
        assert control.json() == {"detail": "unknown or disabled model: 'not-a-real-model'"}
    finally:
        app.dependency_overrides.clear()


def test_chat_prompt_at_limit_is_not_rejected():
    """A prompt of exactly CHAT_TEXT_MAX_CHARS chars is unaffected by the gate."""
    c = _client(_GROUNDED)
    try:
        at_limit = "a" * CHAT_TEXT_MAX_CHARS
        r = c.post("/chat", json={"prompt": at_limit})
        assert r.status_code == 200
    finally:
        app.dependency_overrides.clear()


class _RecordingStore:
    """An InMemoryMessageStore that records the name of every store method a
    /chat turn calls, in order -- reads and writes alike."""

    def __init__(self) -> None:
        self._inner = InMemoryMessageStore()
        self.calls: list[str] = []

    def __getattr__(self, name: str) -> object:
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def _recorded(*args: object, **kwargs: object) -> object:
            self.calls.append(name)
            return attr(*args, **kwargs)

        return _recorded


class _RecordingDay:
    """Records the name of every method the daily-cap gate calls
    (agent-forge-harness-u2uj); answers as though nothing has been spent."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def chat_turns(self, *, now: object) -> int:
        self.calls.append("chat_turns")
        return 0

    def for_account(self, billed_account_id: int, *, now: object) -> DayCount:
        self.calls.append("for_account")
        return DayCount(pilot_operations=0, account_operations=0)


def test_chat_prompt_over_limit_touches_no_store_write_and_opens_no_usage_operation(
    monkeypatch,
):
    """The gate runs before the conversation claim, the strategy bind and the
    usage-capture operation: an over-limit turn writes nothing and records
    nothing. The daily cap now reads the usage ledger's day reader rather than
    the message store (agent-forge-harness-u2uj), so the message store sees no
    call at all; the one read the gate makes is the ledger's, which runs ahead
    of the length gate by design."""
    store = _RecordingStore()
    day = _RecordingDay()
    begun: list[str] = []
    real_begin = usage_capture.begin_operation

    def _recording_begin(**kwargs):
        begun.append(kwargs["mode"])
        return real_begin(**kwargs)

    monkeypatch.setattr(usage_capture, "begin_operation", _recording_begin)
    app.dependency_overrides[get_service] = lambda: _FakeService(_GROUNDED)
    app.dependency_overrides[get_message_store] = lambda: store
    app.dependency_overrides[get_usage_day] = lambda: day
    c = TestClient(app)
    try:
        # Control: a within-limit turn reaches every recorder, so the empty
        # lists asserted below can't be an artefact of recorders never wired.
        ok = c.post("/chat", json={"prompt": "What is a Basilisk?"})
        assert ok.status_code == 200
        assert "claim_conversation" in store.calls
        assert "claim_conversation_strategy" in store.calls
        assert begun == ["sage"]

        store.calls.clear()
        day.calls.clear()
        begun.clear()
        r = c.post("/chat", json={"prompt": "a" * (CHAT_TEXT_MAX_CHARS + 1)})
        assert r.status_code == 422
        assert store.calls == [], "no chat.messages scan any more"
        assert day.calls == ["for_account"]
        assert begun == []
    finally:
        app.dependency_overrides.clear()


def test_build_stores_registers_the_ledger_day_reader_beside_the_writer():
    """agent-forge-harness-u2uj: `_build_stores` must register `usage_day`
    alongside `ledger`, sharing one `PostgresUsageLedgerStore`, or the caps are
    silently off in production (`get_usage_day` would answer `None` forever)."""
    from service import app as appmod
    from service.tests.test_auth_guard import _depends_on
    from service.usage_ledger import LedgerWriter, PostgresUsageLedgerStore, UsageDay
    from service.workbench_api import api_route_dependants

    saved = dict(appmod._state)
    try:
        service_runtime._build_stores(
            Database("postgresql://nobody@127.0.0.1:1/none"), appmod.app.state, appmod._state,
        )
        day = appmod.get_usage_day()
        writer = appmod._state["ledger"]
        assert isinstance(day, UsageDay)
        assert isinstance(writer, LedgerWriter)
        # justification: reaching into both objects' private store to prove they
        # share it is the only way to pin "beside", never each its own.
        assert day._store is writer._store  # noqa: SLF001
        assert isinstance(day._store, PostgresUsageLedgerStore)  # noqa: SLF001
    finally:
        appmod._state.clear()
        appmod._state.update(saved)

    _path, _route, dependant = next(
        row for row in api_route_dependants(appmod.app)
        if row[0] == "/campaigns/{campaign_id}/tool-invocations" and "POST" in (row[1].methods or set())
    )
    assert _depends_on(dependant, appmod.get_usage_day)
