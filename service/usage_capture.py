"""
One privacy-bounded structured log record per provider attempt
(agent-forge-harness-yje.5.1.1, "yje.5.1 slice a — measure now").

Production measures no model cost at all: the graph passes no AttemptObserver,
so NullAttemptObserver discards every attempt, embedding calls record nothing,
and RAG_TRACING/Langfuse are unset in production. Every cost figure in the
billing plan is therefore a list-price estimate. This module makes one real
number possible: it writes one structured record per request actually sent to a
provider — purpose, the alias actually called, provider, tokens, status, retry
index, latency — from which `scripts/usage_cost_report.py` computes cost by
mode per day and per account per month. See docs/runbooks/usage-capture.md.

Two sinks, written independently (slice b, agent-forge-harness-yje.5.1.2). The
log record above is kept exactly as slice a shipped it, and each attempt is ALSO
captured as one ledger row (`AttemptRow`) on the turn's `Operation`; the turn's
rows are written to `metering.provider_attempts` in one short transaction by
`end_operation`, which already runs in `chat()`'s `finally`. No provider call
ever waits on that write, a failed write never touches the answer, and the log
line stays the independent witness of what a lost write lost. The sink is not
held here: `end_operation` asks the one provider `service.app` registers at
import (`set_ledger_provider`), which answers the writer the app's store registry
holds at that moment, or None. The table, the store and the price table live in
`service/usage_ledger.py`, which imports this module and never the reverse; this
module sees the ledger only as `LedgerSink`.

`record_structuring_outcome` (agent-forge-harness-kyr) adds a second, sibling
event, `structuring_outcome`: a bounded, content-free counter of what happened
to a structuring purpose (`suggestions`, `spell_structuring`,
`statblock_structuring`) — `produced` / `none` / `parse_failure` /
`skipped_by_gate` — one per purpose per turn, sharing `operation_id` with that
turn's `provider_attempt` records but filtered as its own `event`. It feeds a
step-0 waste report and credit-limit sizing; it is not a price and carries no
token counts.

THREE RULES THIS MODULE EXISTS TO ENFORCE

1. *No content, ever.* A record's key set is closed (`EXPECTED_KEYS`) and every
   value is an id, an enum member, a count or a duration. No prompt, answer,
   suggestion, spell or stat-block text, no attachment name, no email, no
   exception message — `error_class` is `type(exc).__name__` and nothing more.
   `billed_account_id` is an internal integer account id, which is allowed in
   an access-controlled structured log (service/app.py:659 already logs one)
   and must never become a metric label (docs/observability/metrics-standard.md).

2. *A logging failure never fails, slows or degrades a turn.* Every public
   entry point here catches Exception, logs one bounded warning and returns a
   harmless value — mirroring `service/metrics.record_safely`. This matters
   most in two places callers cannot see: `generate_result` records inside
   `except BaseException` before re-raising (an observer that raised there
   would turn a 429 into a 500), and `suggest_node`/`structure_node` wrap their
   calls in `except Exception` and degrade to None (an observer that raised
   there would silently drop a spell card and still return 200).

3. *Nothing is recorded outside a live turn.* Capture happens only when an
   operation context exists, which only `/chat` creates. Eval scripts, the E2E
   app and unit tests call the same functions and stay silent.
"""

from __future__ import annotations

import itertools
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar, Token
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from ingestion import retrieval
from ingestion.retrieval import EMBED_MODEL

from . import gcp_logging
from .generate import AttemptObserver, GenerationResult, NullAttemptObserver
from .model_catalog import CATALOG

log = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# The contract: constants the runbook query and slice b both read
# ---------------------------------------------------------------------------

#: The filter key. Cloud Logging queries filter on `jsonPayload.event`, never on
#: message text — filtering on text is how "read the log and compare" has
#: silently proved nothing before (see service/gcp_logging.py's docstring).
EVENT = "provider_attempt"
RECORD_VERSION = 1
RECORD_MESSAGE = "provider attempt"
RECORD_SEVERITY = "INFO"

OPERATION_CHAT_TURN = "chat_turn"
#: One attempt of a GM tool invocation (agent-forge-harness-1kg.4.1). Its
#: `operation_id` is the attempt's own, minted before any provider work and
#: stored on `campaign.tool_attempts`, which is how the ledger links to it.
OPERATION_TOOL_INVOCATION = "tool_invocation"
#: One attempt of an AI document edit (agent-forge-harness-1kg.5.5). Its
#: `operation_id` is the attempt's own, minted before any provider work and
#: stored on `campaign.document_edit_attempts`, as a tool attempt's is.
OPERATION_DOCUMENT_EDIT = "document_edit"

PURPOSE_EMBEDDING = "embedding"
PURPOSE_ANSWER = "answer"
PURPOSE_SUGGESTIONS = "suggestions"
PURPOSE_SPELL_STRUCTURING = "spell_structuring"
PURPOSE_STATBLOCK_STRUCTURING = "statblock_structuring"
#: A GM tool's generated document (`1kg.5.4`, `service/document_generation.py`):
#: both a provider-attempt purpose and a structuring-outcome purpose.
PURPOSE_DOCUMENT_GENERATION = "document_generation"
#: A GM card tool's generated card (`1kg.4.3`: monster, loot, names, rules and
#: hooks): both a provider-attempt purpose and a structuring-outcome purpose.
PURPOSE_CARD_GENERATION = "card_generation"
#: A scoped AI document edit (`1kg.5.5`, `service/document_editing.py`): both
#: a provider-attempt purpose and a structuring-outcome purpose, mirroring
#: `PURPOSE_DOCUMENT_GENERATION`.
PURPOSE_DOCUMENT_EDIT = "document_edit"
PURPOSES = frozenset({
    PURPOSE_EMBEDDING, PURPOSE_ANSWER, PURPOSE_SUGGESTIONS,
    PURPOSE_SPELL_STRUCTURING, PURPOSE_STATBLOCK_STRUCTURING,
    PURPOSE_DOCUMENT_GENERATION, PURPOSE_CARD_GENERATION, PURPOSE_DOCUMENT_EDIT,
})

ACTOR_ACCOUNT = "account"
ACTOR_KINDS = frozenset({ACTOR_ACCOUNT, "participant", "guest", "system"})

STATUS_OK = "ok"
STATUS_ERROR = "error"

#: The embedding model is not in the generation catalog; its provider is known.
_EMBEDDING_PROVIDER = "openai"

#: The single `configurable` key the operation travels under inside the graph.
#: It holds the Operation OBJECT, never a bare string or int: langchain_core
#: copies primitive `configurable` values into tracing metadata, which would
#: put ids somewhere this module does not control.
CONFIG_KEY = "usage_operation"

#: A record has exactly these keys, in every branch, always. This is what makes
#: it impossible for a future field to smuggle content into the log. Asserted on
#: the BUILDER's dict: `gcp_logging.emit` then adds `severity` and `message`
#: unconditionally and the trace key only when the request carries a valid one.
EXPECTED_KEYS = frozenset({
    "event", "record_version", "operation_id", "operation", "purpose", "mode",
    "alias", "provider", "retry_index", "status", "error_class", "finish_reason",
    "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens",
    "latency_ms", "provider_request_id", "billed_account_id", "actor_kind",
    "campaign_id",
})

#: A second, independent filter key for a second, independent event
#: (agent-forge-harness-kyr). A `structuring_outcome` record answers "what
#: happened to this structuring purpose" — produced / none / parse failure /
#: skipped by the cost gate — for `suggestions`, `spell_structuring` and
#: `statblock_structuring`. It shares `operation_id` with a turn's
#: `provider_attempt` records (same Operation) but is filtered separately: a
#: gate-skip has zero `provider_attempt` records and exactly one of these.
EVENT_STRUCTURING_OUTCOME = "structuring_outcome"
RECORD_MESSAGE_OUTCOME = "structuring outcome"

OUTCOME_PRODUCED = "produced"
OUTCOME_NONE = "none"
OUTCOME_PARSE_FAILURE = "parse_failure"
OUTCOME_SKIPPED_BY_GATE = "skipped_by_gate"
OUTCOMES = frozenset({
    OUTCOME_PRODUCED, OUTCOME_NONE, OUTCOME_PARSE_FAILURE, OUTCOME_SKIPPED_BY_GATE,
})
#: The only purposes a `structuring_outcome` record may carry — never
#: `embedding` or `answer`.
STRUCTURING_PURPOSES = frozenset({
    PURPOSE_SUGGESTIONS, PURPOSE_SPELL_STRUCTURING, PURPOSE_STATBLOCK_STRUCTURING,
    PURPOSE_DOCUMENT_GENERATION, PURPOSE_CARD_GENERATION, PURPOSE_DOCUMENT_EDIT,
})

#: A structuring-outcome record has exactly these keys, in every branch,
#: always. No `alias`, `status`, token counts or any other provider-attempt
#: field — and, per X-7, no text field of any kind
#: (docs/adr/gm-workbench-interactions.md:110).
EXPECTED_OUTCOME_KEYS = frozenset({
    "event", "record_version", "operation_id", "operation", "purpose", "mode",
    "outcome", "billed_account_id", "actor_kind", "campaign_id",
})


# ---------------------------------------------------------------------------
# The ledger row (slice b) — what the second sink receives
# ---------------------------------------------------------------------------

#: The largest count an INTEGER column holds. A count outside [0, this] — or
#: anything that is not an int, a bool included — is unknown, never clamped
#: and never zero, so a provider oddity cannot make the store refuse a turn.
MAX_TOKEN_COUNT = 2**31 - 1


@dataclass(frozen=True)
class AttemptRow:
    """One provider attempt as the ledger stores it: 15 of the log record's
    keys, plus `attempt_index` (an operation-wide sequence, because
    `retry_index` repeats within a turn) and `occurred_at`. The operational
    keys (`error_class`, `finish_reason`, `latency_ms`, `provider_request_id`)
    stay in the log line and nowhere else."""

    operation_id: str
    attempt_index: int
    occurred_at: datetime
    operation: str
    purpose: str
    mode: str | None
    alias: str
    provider: str | None
    retry_index: int
    status: str
    input_tokens: int | None
    cached_input_tokens: int | None
    output_tokens: int | None
    reasoning_tokens: int | None
    billed_account_id: int
    actor_kind: str
    campaign_id: str | None


class LedgerSink(Protocol):
    """Where a turn's rows go: one call per turn, one transaction per call.
    `service.usage_ledger.LedgerWriter` is the one implementation."""

    def write(self, rows: Sequence[AttemptRow]) -> int: ...  # pragma: no cover - structural type


#: Answers the sink a turn's rows go to right now, or None: no store is built.
LedgerProvider = Callable[[], "LedgerSink | None"]

#: Registered once, by `service.app` at import, as a lookup in the app's store
#: registry (`_state`), which `_build_stores` fills and the lifespan teardown
#: clears. This module therefore holds no sink of its own: whatever rebuilds or
#: restores that registry — startup, `recover_database`, shutdown, a test's
#: fixture — is also what decides whether a turn has a ledger, and a store built
#: for one test cannot outlive it. None (nothing registered) and a provider that
#: answers None both mean the turn writes nothing.
_ledger_provider: LedgerProvider | None = None


def set_ledger_provider(provider: LedgerProvider | None) -> None:
    """Register (or, with None, remove) the one callable `end_operation` asks
    for the ledger sink when a turn ends."""
    global _ledger_provider
    _ledger_provider = provider


def installed_ledger() -> LedgerSink | None:
    """The sink a turn ending now writes to, as the registered provider answers
    it; None when no provider is registered or no store is built."""
    provider = _ledger_provider
    return None if provider is None else provider()


def ledger_clock() -> datetime:
    """When an attempt was recorded: the application's UTC wall clock. The one
    place `occurred_at` comes from, so a test can move it."""
    return datetime.now(UTC)


def _count(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_TOKEN_COUNT:
        return value
    return None


def ledger_row(fields: Mapping[str, Any], *, attempt_index: int, occurred_at: datetime) -> AttemptRow:
    """The log record's values as a ledger row — the same values, never a
    second reading of the attempt, so the two sinks cannot disagree."""
    return AttemptRow(
        operation_id=fields["operation_id"],
        attempt_index=attempt_index,
        occurred_at=occurred_at,
        operation=fields["operation"],
        purpose=fields["purpose"],
        mode=fields["mode"],
        alias=fields["alias"],
        provider=fields["provider"],
        retry_index=fields["retry_index"],
        status=fields["status"],
        input_tokens=_count(fields["input_tokens"]),
        cached_input_tokens=_count(fields["cached_input_tokens"]),
        output_tokens=_count(fields["output_tokens"]),
        reasoning_tokens=_count(fields["reasoning_tokens"]),
        billed_account_id=fields["billed_account_id"],
        actor_kind=fields["actor_kind"],
        campaign_id=fields["campaign_id"],
    )


# ---------------------------------------------------------------------------
# The operation context — one per /chat turn
# ---------------------------------------------------------------------------

class _NoHeaders:
    """Stand-in for a request when there is none. `gcp_logging.emit` reads
    `.headers` to find the trace id; an empty mapping simply means no trace."""

    headers: Mapping[str, str] = {}


@dataclass(frozen=True)
class Operation:
    """What every attempt of one logical turn shares. Carries the live request
    because `gcp_logging.emit` needs `.headers` for the trace join, and the
    capture points are five frames below the endpoint that has it."""

    operation_id: str
    operation: str
    mode: str
    billed_account_id: int
    actor_kind: str
    campaign_id: str | None
    # justification: FastAPI's Request, or any object exposing `.headers`. The
    # emitter reads nothing else off it and typing it as Request would force
    # every test to build one.
    request: Any
    # The turn's rows, the operation-wide attempt sequence and the lock both are
    # taken under. On the operation rather than in a context variable because
    # the graph nodes reach the operation through the run config (slice a D-2).
    _batch: list[AttemptRow] = field(init=False, repr=False, compare=False, default_factory=list)
    _sequence: itertools.count[int] = field(
        init=False, repr=False, compare=False, default_factory=itertools.count,
    )
    _lock: threading.Lock = field(init=False, repr=False, compare=False, default_factory=threading.Lock)


_CURRENT: ContextVar[Operation | None] = ContextVar("usage_capture_operation", default=None)


# Every isolation guard in this module is `except Exception`, never
# `except BaseException` — reviewed and ruled deliberate (yje.5.1.1 rework 1,
# review finding F2). The emitter is `print(json.dumps(...), flush=True)`, whose
# real failures (TypeError, BrokenPipeError, MemoryError) are all Exception and
# so ARE isolated; `/chat` is a sync threadpool endpoint, so CancelledError and
# KeyboardInterrupt cannot arrive inside it. Widening to BaseException would
# swallow KeyboardInterrupt, SystemExit and genuine cancellation — strictly
# worse than the hypothetical it guards against — and would diverge from
# `service/metrics.record_safely` and `chat_api._persist_turn`, which catch
# Exception on this same path. Keep them aligned: change all three or none.
def _warn(stage: str, exc: BaseException) -> None:
    """One bounded warning. The exception CLASS only — never its message, which
    can contain the prompt, the answer or a key."""
    log.warning("usage capture failed (stage=%s, error=%s)", stage, type(exc).__name__)


def begin_operation(
    *, mode: str, billed_account_id: int, actor_kind: str = ACTOR_ACCOUNT,
    campaign_id: str | None = None, request: Any = None,
    operation: str = OPERATION_CHAT_TURN, operation_id: str | None = None,
) -> Token[Operation | None] | None:
    """Start one turn's capture context. Called from `chat()` OUTSIDE its try,
    so it must not be able to raise — that is the mechanism, not a hope.

    `operation` and `operation_id` default to what `/chat` has always recorded,
    a `chat_turn` under a fresh id. A GM tool attempt passes its own kind and
    the id its admission record already holds (1kg.4.1)."""
    try:
        record = Operation(
            operation_id=operation_id if operation_id is not None else uuid.uuid4().hex,
            operation=operation,
            mode=mode,
            billed_account_id=billed_account_id,
            actor_kind=actor_kind,
            campaign_id=campaign_id,
            request=request if request is not None else _NoHeaders(),
        )
        return _CURRENT.set(record)
    except Exception as exc:
        _warn("begin_operation", exc)
        return None


def end_operation(token: Token[Operation | None] | None) -> None:
    """Write the turn's ledger rows, then tear the context down. Tolerates a
    None token (begin_operation failed) and a token from another context (it is
    still better to leave the variable alone than to fail a request that has
    already been answered).

    This runs in `chat()`'s `finally`, after the last provider call of the turn
    on every path — 200, 429, 503 and 500 alike — so the one ledger write never
    holds a connection across a provider call, and it can raise nothing."""
    if token is None:
        return
    try:
        _flush(current_operation())
    finally:
        try:
            _CURRENT.reset(token)
        except Exception as exc:
            _warn("end_operation", exc)


def _flush(operation: Operation | None) -> None:
    """The turn's rows, in one transaction through the sink installed NOW.

    The sink is asked for here, when the turn ends, and never earlier: a turn
    holds no reference to a store, so a registry that is rebuilt or cleared
    mid-turn (a recovery, a shutdown) decides where — or whether — its rows go,
    all of them at once. No sink: the rows are dropped, silently, as they are
    on any instance that has no database.

    An empty batch asks for nothing and opens nothing. A failed write drops the
    turn's rows and logs one line naming the row count and the exception's
    CLASS — no id, no prompt, no exception text, which can quote a statement
    and with it a row's values. The log record of every one of those attempts
    was already written, and is the witness of what was lost."""
    rows: list[AttemptRow] = []
    try:
        if operation is None:
            return
        with operation._lock:
            rows = list(operation._batch)
            operation._batch.clear()
        if not rows:
            return
        sink = installed_ledger()
        if sink is not None:
            sink.write(rows)
    except Exception as exc:
        log.warning("usage ledger write failed (rows=%d, error=%s)", len(rows), type(exc).__name__)


def current_operation() -> Operation | None:
    try:
        return _CURRENT.get()
    except Exception as exc:  # pragma: no cover - ContextVar.get does not raise
        _warn("current_operation", exc)
        return None


def run_config_with_operation(config: dict[str, Any] | None) -> dict[str, Any] | None:
    """Merge the current operation into a LangChain run config under one key.

    Returns `config` untouched when there is no operation — so a service with
    tracing off and no turn in flight still invokes the graph with `config=None`
    exactly as it does today (service/tests/test_tracing.py pins that).
    """
    try:
        operation = current_operation()
        if operation is None:
            return config
        merged: dict[str, Any] = dict(config or {})
        configurable: dict[str, Any] = dict(merged.get("configurable") or {})
        configurable[CONFIG_KEY] = operation
        merged["configurable"] = configurable
        return merged
    except Exception as exc:
        _warn("run_config_with_operation", exc)
        return config


def operation_from_config(config: Any) -> Operation | None:
    """Read the operation back out of a node's run config. Never raises: a
    malformed or hostile config yields None and capture simply does not happen."""
    try:
        if config is None:
            return None
        configurable = config.get("configurable") or {}
        candidate = configurable.get(CONFIG_KEY)
        return candidate if isinstance(candidate, Operation) else None
    except Exception as exc:
        _warn("operation_from_config", exc)
        return None


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------

def _provider_for(alias: str) -> str | None:
    """The provider that was actually called, or None. Never a guess."""
    if alias == EMBED_MODEL:
        return _EMBEDDING_PROVIDER
    profile = CATALOG.get(alias)
    return profile.provider if profile is not None else None


def build_record(
    *, operation: Operation, purpose: str, alias: str, retry_index: int,
    status: str, error_class: str | None, finish_reason: str | None,
    input_tokens: int | None, cached_input_tokens: int | None,
    output_tokens: int | None, reasoning_tokens: int | None,
    latency_ms: float, provider_request_id: str | None,
) -> dict[str, Any]:
    """The one place a record is shaped. Every key of `EXPECTED_KEYS` is written
    here literally, in every branch, so no branch can add or drop one.

    Unknown token counts stay None. A provider that did not report output tokens
    is not a provider that used zero, and the report must be able to tell the
    difference (service/tests/test_generation_result.py pins the same contract
    one layer down).
    """
    return {
        "event": EVENT,
        "record_version": RECORD_VERSION,
        "operation_id": operation.operation_id,
        "operation": operation.operation,
        "purpose": purpose,
        "mode": operation.mode,
        "alias": alias,
        "provider": _provider_for(alias),
        "retry_index": retry_index,
        "status": status,
        "error_class": error_class,
        "finish_reason": finish_reason,
        "input_tokens": input_tokens,
        "cached_input_tokens": cached_input_tokens,
        "output_tokens": output_tokens,
        "reasoning_tokens": reasoning_tokens,
        "latency_ms": latency_ms,
        "provider_request_id": provider_request_id,
        "billed_account_id": operation.billed_account_id,
        "actor_kind": operation.actor_kind,
        "campaign_id": operation.campaign_id,
    }


def _emit_record(operation: Operation, fields: dict[str, Any]) -> None:
    """One synchronous in-process write. No network call, no retry, no sleep,
    no lock, no buffer — emission is on the request path."""
    if not gcp_logging.emit(RECORD_SEVERITY, RECORD_MESSAGE, operation.request, **fields):
        # Off Cloud Run `emit` writes nothing and returns False; keep local runs
        # and tests readable with one ordinary log line carrying the same fields.
        log.info("usage capture record: %s", json.dumps(fields, sort_keys=True, default=str))


def build_outcome_record(*, operation: Operation, purpose: str, outcome: str) -> dict[str, Any]:
    """The one place a `structuring_outcome` record is shaped. Every key of
    `EXPECTED_OUTCOME_KEYS` is written here literally, every branch, always —
    same discipline as `build_record`, deliberately not reused: this record
    carries no `alias`, `status` or token fields, and no text field of any
    kind (X-7)."""
    return {
        "event": EVENT_STRUCTURING_OUTCOME,
        "record_version": RECORD_VERSION,
        "operation_id": operation.operation_id,
        "operation": operation.operation,
        "purpose": purpose,
        "mode": operation.mode,
        "outcome": outcome,
        "billed_account_id": operation.billed_account_id,
        "actor_kind": operation.actor_kind,
        "campaign_id": operation.campaign_id,
    }


def _emit_outcome_record(operation: Operation, fields: dict[str, Any]) -> None:
    """One synchronous in-process write for a `structuring_outcome` record.

    Deliberately NOT `_emit_record`: `test_usage_capture_graph.py`'s `records`
    fixture monkeypatches `_emit_record` by name and asserts exact
    purpose-count lists for `provider_attempt` records. Routing outcome
    records through the same emitter would silently inflate every one of
    those existing assertions.
    """
    if not gcp_logging.emit(RECORD_SEVERITY, RECORD_MESSAGE_OUTCOME, operation.request, **fields):
        log.info("usage capture outcome record: %s", json.dumps(fields, sort_keys=True, default=str))


# ---------------------------------------------------------------------------
# The per-call-site recorder
# ---------------------------------------------------------------------------

class AttemptRecorder:
    """One recorder per call site (one `generate_*` call, or one `embed_query`).

    It counts its own records to produce `retry_index`, and learns each
    attempt's start through `attempt_started` — which `generate_result` calls
    immediately before `client.invoke`, and therefore AFTER the backoff sleep of
    the previous attempt. That is what keeps the backoff out of `latency_ms`.
    The clock is injected so a test can move it and watch the assertion fail.

    Satisfies `service.generate.AttemptObserver` (`record`) and its optional
    companion `AttemptStartObserver` (`attempt_started`); `record_embedding` is
    the embedding seam's equivalent of `record`.
    """

    def __init__(
        self, operation: Operation, *, purpose: str, alias: str,
        now: Callable[[], float] = time.perf_counter,
        emit: Callable[[Operation, dict[str, Any]], None] | None = None,
    ):
        self._operation = operation
        self._purpose = purpose
        self._alias = alias
        self._now = now
        self._emit = emit
        self._retry_index = 0
        self._started: float | None = None

    # -- the attempt-start hook (requirement 3a) ----------------------------
    def attempt_started(self) -> None:
        try:
            self._started = self._now()
        except Exception as exc:
            _warn("attempt_started", exc)
            self._started = None

    # -- generation attempts ------------------------------------------------
    def record(
        self, *, alias: str, result: GenerationResult | None, error: BaseException | None,
    ) -> None:
        try:
            usage = result.usage if result is not None else None
            self._write(
                alias=alias,
                status=STATUS_OK if error is None else STATUS_ERROR,
                error_class=type(error).__name__ if error is not None else None,
                finish_reason=result.finish_reason if result is not None else None,
                input_tokens=usage.input_tokens if usage is not None else None,
                cached_input_tokens=usage.cached_input_tokens if usage is not None else None,
                output_tokens=usage.output_tokens if usage is not None else None,
                reasoning_tokens=usage.reasoning_tokens if usage is not None else None,
                provider_request_id=result.provider_request_id if result is not None else None,
            )
        except Exception as exc:
            _warn("record", exc)

    # -- embedding attempts -------------------------------------------------
    def record_embedding(
        self, *, input_tokens: int | None, error: BaseException | None,
    ) -> None:
        try:
            self._write(
                alias=self._alias,
                status=STATUS_OK if error is None else STATUS_ERROR,
                error_class=type(error).__name__ if error is not None else None,
                finish_reason=None,
                input_tokens=input_tokens,
                cached_input_tokens=None,
                output_tokens=None,
                reasoning_tokens=None,
                provider_request_id=None,
            )
        except Exception as exc:
            _warn("record_embedding", exc)

    def _write(
        self, *, alias: str, status: str, error_class: str | None,
        finish_reason: str | None, input_tokens: int | None,
        cached_input_tokens: int | None, output_tokens: int | None,
        reasoning_tokens: int | None, provider_request_id: str | None,
    ) -> None:
        started = self._started
        latency_ms = 0.0
        if started is not None:
            latency_ms = (self._now() - started) * 1000.0
        self._started = None
        fields = build_record(
            operation=self._operation, purpose=self._purpose, alias=alias,
            retry_index=self._retry_index, status=status, error_class=error_class,
            finish_reason=finish_reason, input_tokens=input_tokens,
            cached_input_tokens=cached_input_tokens, output_tokens=output_tokens,
            reasoning_tokens=reasoning_tokens, latency_ms=latency_ms,
            provider_request_id=provider_request_id,
        )
        self._retry_index += 1
        # The ledger row first, in its own guard, and never inside the emitter:
        # the two sinks are independent, so an emitter that raises still leaves
        # the row, and a row that cannot be captured still lets the line out.
        _append_row(self._operation, fields)
        emitter = self._emit if self._emit is not None else _emit_record
        emitter(self._operation, fields)


def _append_row(operation: Operation, fields: Mapping[str, Any]) -> None:
    """Capture one attempt on its operation's batch. The next `attempt_index`
    is taken under the operation's lock, in recording order; nothing is written
    here — `end_operation` writes the batch once the turn is over, to whatever
    sink is installed then (none: the batch is dropped with the operation)."""
    try:
        with operation._lock:
            operation._batch.append(ledger_row(
                fields, attempt_index=next(operation._sequence), occurred_at=ledger_clock(),
            ))
    except Exception as exc:
        _warn("ledger_append", exc)


# ---------------------------------------------------------------------------
# What the graph nodes call. None of these can raise.
# ---------------------------------------------------------------------------

def observer_for(config: Any, *, purpose: str, alias: str) -> AttemptObserver:
    """An observer bound to this call site, or a no-op one when there is no
    turn in flight. Built BEFORE the caller's `try:` so that a failure here
    could never be swallowed into a 200 with missing content — and it cannot
    fail anyway, which is what this except exists to guarantee."""
    try:
        operation = operation_from_config(config)
        if operation is None:
            return NullAttemptObserver()
        return AttemptRecorder(operation, purpose=purpose, alias=alias)
    except Exception as exc:
        _warn("observer_for", exc)
        return NullAttemptObserver()


def outcome_for_failure(exc: BaseException) -> str:
    """The one classification of a structuring call that degraded to None. A
    `ValueError` is ours — bad JSON or the wrong shape out of a provider
    response that arrived fine (pydantic's `ValidationError` IS a `ValueError`
    subclass): `parse_failure`, and it was still billed. Anything else
    (network, rate limit, auth, timeout) is the provider's: `none`. Always an
    `OUTCOMES` constant, never anything derived from `exc`."""
    return OUTCOME_PARSE_FAILURE if isinstance(exc, ValueError) else OUTCOME_NONE


def record_structuring_outcome(config: Any, *, purpose: str, outcome: str) -> None:
    """Record one bounded, content-free outcome for a structuring purpose:
    `produced`, `none`, `parse_failure` or `skipped_by_gate` (agent-forge-
    harness-kyr). A no-op when there is no turn in flight, same as
    `observer_for`. Never raises — a logging failure must never fail, slow or
    degrade a turn, mirroring rule 2 in this module's docstring.

    `purpose` and `outcome` are closed sets enforced HERE, not trusted to the
    callers: a free string in either is a text field by another name (X-7), so
    anything outside `STRUCTURING_PURPOSES` / `OUTCOMES` is refused with one
    bounded warning that never echoes the value."""
    try:
        if purpose not in STRUCTURING_PURPOSES or outcome not in OUTCOMES:
            _warn("record_structuring_outcome", ValueError("outside the closed set"))
            return
        operation = operation_from_config(config)
        if operation is None:
            return
        fields = build_outcome_record(operation=operation, purpose=purpose, outcome=outcome)
        _emit_outcome_record(operation, fields)
    except Exception as exc:
        _warn("record_structuring_outcome", exc)


def begin_embedding_scope(config: Any) -> Any:
    """Install the embedding sink for the duration of one `embed` call.

    The sink is scoped rather than passed because neither `RagRetriever.embed`
    nor its test fakes can carry a new argument, and a per-instance attribute
    would be a race: the service and its compiled graph are process-wide
    singletons and /chat is served concurrently from a thread pool.
    """
    try:
        operation = operation_from_config(config)
        if operation is None:
            return None
        recorder = AttemptRecorder(operation, purpose=PURPOSE_EMBEDDING, alias=EMBED_MODEL)
        return retrieval.set_embedding_sink(recorder)
    except Exception as exc:
        _warn("begin_embedding_scope", exc)
        return None


def end_embedding_scope(token: Any) -> None:
    if token is None:
        return
    try:
        retrieval.reset_embedding_sink(token)
    except Exception as exc:
        _warn("end_embedding_scope", exc)
