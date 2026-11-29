"""
FastAPI app for the D&D 5e agent service.

Stateless `POST /chat`: prompt → retrieve+gate → grounded answer + citations.
The `RagService` (vocabulary loaded once) is built at startup and supplied via a
dependency so tests can override it without a DB or LLM.

Run:
    uv run --with fastapi --with uvicorn --with openai --with "psycopg[binary,pool]" \
        uvicorn service.app:app --port 8000
"""

from __future__ import annotations

import email.message
import logging
import os
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.exceptions import RequestValidationError

import config

from . import (
    asset_jobs,
    asset_serving_api,
    assets_api,
    auth_api,
    body_limit,
    campaigns_api,
    card_executors,
    chat_api,
    conversation_history_api,
    conversations_api,
    cues_api,
    document_edits_api,
    document_lifecycle_api,
    documents_api,
    gcp_logging,
    gm_stream_api,
    google_signin_api,
    groups_api,
    job_driver,
    media_objects,
    reconciliation,
    reveals_api,
    seats_api,
    table_api,
    table_session_api,
    timeline_api,
    tool_invocations_api,
    usage_capture,
)
from .auth_store import AuthStore, PostgresAuthStore, User
from .db import Database, PoolSettings
from .gm_streams import GmStreams, build_gm_streams
from .hashing import (
    DUMMY_PASSWORD_HASH,
    HashingCapacityError,
    verify_password,
)
from .history import ConversationUnavailable, MessageStore, PostgresMessageStore
from .jobs import JobRunner, PostgresJobQueue
from .metrics import (
    BooleanMetricPoint,
    CategoricalMetricPoint,
    MetricBatch,
    MetricLabels,
    MetricsSink,
    NoopMetricsSink,
    NumericMetricPoint,
    build_metrics_sink,
    record_safely,
)
from .migrations import MigrationError, Mode, migrate
from .model_catalog import (
    AUTO_PUBLIC_ENTRY,
    enabled_profiles,
    public_model_entry,
)
from .rag import RagService
from .ratelimit import (
    RateLimited,
    check_auth_attempt,
    client_source,
)
from .reveals import Reveals
from .route_errors import RouteErrors
from .security_headers import SecurityHeadersMiddleware
from .session import SessionData, decode_session, encode_session
from .spa_fallback import install_spa
from .table_audio_media import TableAudioMedia
from .table_reads import TableReads
from .table_sessions import TableSessions
from .table_streams import TableStreams, build_table_streams
from .timeline_store import PostgresTimelineStore, TimelineStore
from .usage_ledger import UsageDayReader
from .workbench_api import gm_session, install_workbench, reauth_failed
from .workbench_contracts import ErrorCode

log = logging.getLogger(__name__)

# Match database failures in startup and route adapters. The empty tuple
# keeps the app importable in test environments without the PostgreSQL driver.
try:
    import psycopg

    _DB_ERRORS: tuple[type[BaseException], ...] = (psycopg.Error,)
except Exception:  # pragma: no cover - psycopg always present in service image
    _DB_ERRORS = ()


_state: dict[str, Any] = {}

# The cost ledger's one way in (yje.5.1.2): a turn's rows go to whatever writer
# this registry holds when the turn ends (`_build_stores` puts it there, the
# lifespan teardown clears it), or nowhere. Registered once, here.
usage_capture.set_ledger_provider(lambda: _state.get("ledger"))

# The rules card tool's corpus (agent-forge-harness-1kg.4.3, R-12): the same
# pattern as the ledger provider above, so `card_executors` imports nothing
# from this module. `_build_rag` installs `_state["rag"]` once the database
# is ready; before that, or if it never builds, the rules tool sees `None`
# and fails `backend_unavailable`, retryable (I-20).
card_executors.set_rag_provider(lambda: _state.get("rag"))


def build_reranker(enabled: bool | None = None) -> Any | None:
    """The gated cross-encoder reranker for the live service, or None.

    Off unless RAG_RERANK is truthy (see config.py). When enabled but the
    `[rerank]` extra isn't installed, degrade to no reranker with a warning
    instead of failing startup — the same posture as tracing.py's missing
    Langfuse. The model itself still lazy-loads on first reranked query.
    """
    if enabled is None:
        enabled = config.RAG_RERANK
    if not enabled:
        return None
    if find_spec("sentence_transformers") is None:
        log.warning(
            "RAG_RERANK is on but sentence-transformers is not installed "
            "(pip install '.[rerank]'); serving without a reranker."
        )
        return None
    from ingestion.rerank import CrossEncoderReranker

    return CrossEncoderReranker()


#: One refused connection at a cold start must not decide the instance's whole
#: life: a Cloud SQL blip or a full server (53300) is over in seconds. Three tries
#: cost at most ~35 s, well inside the startup window.
STARTUP_CONNECT_ATTEMPTS = 3
STARTUP_CONNECT_PAUSE_S = 2.0
_pause = time.sleep


def prepare_database() -> Database:
    """The schema first (1kg.1.5): ordered migrations, before anything is served.

    Two kinds of failure, deliberately treated differently. A `MigrationError`
    is a verdict — drift, a migration that failed, a broken package — and so is
    a bad setting. Retrying cannot change either, so both may stop startup:
    on Cloud Run that fails the new revision and keeps traffic on the old one.
    An unreachable database is an outage: after a few tries it degrades exactly
    as it always has — history off, auth endpoints 503, `/healthz` answering —
    and `_state["migrations"]` says `unavailable`.

    The `Database` is returned either way. It connects to nothing until it is
    used, and retrieval must stay inside the connection budget even on an
    instance that started during an outage.
    """
    db = Database(settings=PoolSettings.from_env())
    mode = Mode(os.environ.get("MIGRATIONS_MODE") or Mode.APPLY.value)
    for attempt in range(1, STARTUP_CONNECT_ATTEMPTS + 1):
        try:
            _state["migrations"] = migrate(mode=mode).state
            return db
        except MigrationError:
            raise
        except _AUTH_BACKEND_ERRORS as exc:  # psycopg's hierarchy and socket errors; defined below
            # The class and SQLSTATE only: the driver's text names hosts and users,
            # and libpq quotes whatever it could not parse (SEC-21).
            sqlstate = getattr(exc, "sqlstate", None)
            log.warning(
                "startup: database unreachable, attempt %d of %d (%s%s)",
                attempt,
                STARTUP_CONNECT_ATTEMPTS,
                type(exc).__name__,
                f", SQLSTATE {sqlstate}" if sqlstate else "",
            )
        if attempt < STARTUP_CONNECT_ATTEMPTS:
            _pause(STARTUP_CONNECT_PAUSE_S)
    _state["migrations"] = "unavailable"
    log.warning("startup: database unavailable; history is disabled and auth endpoints will 503")
    return db


#: A degraded instance looks for its database again this often and no more: the
#: look is a connection attempt on a request's own thread, so it is rationed,
#: short, and made by one request at a time.
RECOVERY_INTERVAL_S = 15.0
RECOVERY_CONNECT_TIMEOUT_S = 3
_recovery_lock = threading.Lock()
_clock = time.monotonic


def _build_stores(db: Database) -> None:
    """Message history (best-effort: chat answers work without it) and the auth
    store — invite-gated accounts (x5bz.2). Both go through the one bounded gate.
    Only ever called once the schema has been checked."""
    _state["store"] = PostgresMessageStore(db=db)
    _state["auth"] = PostgresAuthStore(db=db)
    _state["timeline"] = PostgresTimelineStore()
    # The provider-attempt cost ledger (yje.5.1.2). A store like the others, so
    # it lives and dies with this registry; `usage_capture` finds it through the
    # provider registered below `_state`, because `chat()` does not change.
    # The daily caps' reader (agent-forge-harness-u2uj) shares the same store:
    # one table, read by the caps and written by the turns that spend it.
    from .usage_ledger import LedgerWriter, PostgresUsageLedgerStore, UsageDay

    ledger_store = PostgresUsageLedgerStore()
    _state["ledger"] = LedgerWriter(ledger_store, db)
    _state["usage_day"] = UsageDay(ledger_store, db)
    # The job outbox's drivers (1kg.2.7), and the kinds this build registers,
    # each retried until it succeeds (registering one turns the request hook on
    # for every signed-in request): `campaign.reconcile`, which every revocation
    # leaves behind (1kg.2.2, RQ-5), its slot step the reveal fill (1kg.7.1:
    # `reveals.make_reconcile_slots`, which clears a dead session's slots and a
    # removed seat's copy); `table_session.expire`
    # (1kg.2.3), the delayed job a Start enqueues at `expires_at`; and
    # `timeline.session_divider` (1kg.3.5), which a Start and an ending leave
    # behind to write the session's dividers. End, Rotate and expiry enqueue their
    # reconciliation through 1kg.2.2's helper, and the lifecycle its divider jobs
    # through 1kg.3.5's enqueuer, never naming either kind here.
    from .audit_log import PostgresAuditLog
    from .campaign_store import PostgresCampaignStore
    from .document_store import PostgresDocumentStore
    from .reveal_store import PostgresRevealStore
    from .reveals import make_reconcile_slots, slot_clear_for
    from .session_divider_store import PostgresSessionDividerStore
    from .session_dividers import DIVIDER_KIND, SessionDividers, enqueuer
    from .table_session_store import PostgresTableSessionStore
    from .table_sessions import EXPIRE_KIND, TableSessions

    queue = PostgresJobQueue(db)
    runner = JobRunner(queue, single_flight=job_driver.JOB_LOCK)
    # Every session store here clears what its narrowing invalidates (RQ-7).
    reveal_rows = PostgresRevealStore()
    sessions = PostgresTableSessionStore(slot_clear=slot_clear_for(reveal_rows))
    runner.register(
        reconciliation.RECONCILE_KIND,
        reconciliation.handler(
            db, slots=make_reconcile_slots(sessions, reveal_rows, clock=lambda: datetime.now(UTC))
        ),
    )
    _state["job_queue"] = queue
    metrics = getattr(app.state, "metrics_sink", NoopMetricsSink())
    table_sessions = TableSessions(
        db,
        campaigns=PostgresCampaignStore(),
        sessions=sessions,
        audit=PostgresAuditLog(),
        jobs=queue,
        reconcile=lambda unit, campaign_id: reconciliation.enqueue_reconciliation(unit, queue, campaign_id),
        dividers=enqueuer(queue),
        metrics=metrics,
    )
    _state["table_sessions"] = table_sessions
    # The GM's reveal service (1kg.7.2), over the same stores and the same rows.
    _state["reveals"] = Reveals(
        db,
        campaigns=PostgresCampaignStore(),
        sessions=sessions,
        reveals=reveal_rows,
        documents=PostgresDocumentStore(),
        audit=PostgresAuditLog(),
        metrics=metrics,
    )
    # The table's read side (1kg.7.2 PR-2): the one module through which a table
    # route reaches stored text (T-23), over the same rows.
    _state["table_reads"] = TableReads(db, reveal_rows, PostgresDocumentStore())
    if config.TABLE_STREAMS_ENABLED:
        table_streams = build_table_streams(db, metrics=metrics)
        _state["table_streams"] = table_streams
        _state["gm_streams"] = build_gm_streams(db, table_streams, metrics=metrics)
    runner.register(EXPIRE_KIND, table_sessions.expire_handler())
    runner.register(
        DIVIDER_KIND, SessionDividers(db, sessions=sessions, store=PostgresSessionDividerStore()).handler()
    )
    # Media (1kg.8.1.2): an object store only when the settings name one, and
    # then its job kinds whatever the capability switch says — a
    # deployment switched off still owes the deletions it enqueued (MS-3). With
    # none named nothing is built or registered: no bucket, no client, no cost.
    objects = media_objects.build_object_store(_state.get("media_settings", media_objects.MediaSettings()))
    if objects is not None:
        from .asset_store import PostgresAssetStore

        assets = PostgresAssetStore(queue)
        asset_jobs.register_jobs(runner, db=db, queue=queue, objects=objects, assets=assets, metrics=metrics)
        _state["media"] = assets_api.MediaRuntime(objects, assets)
        _state["table_audio_media"] = TableAudioMedia(db, objects, metrics=metrics)
    _state["jobs"] = job_driver.JobDriver(runner, healthy=_schema_understood)


def _schema_understood() -> bool:
    """A degraded instance runs no job: `unavailable` never checked the schema,
    `failed` refused it. `ahead` is an older build mid-rollout, which runs the
    kinds it knows."""
    return _state.get("migrations") in ("current", "ahead")


def _build_rag(db: Database) -> None:
    # Build the service once (loads corpus vocabulary). Guarded so the app can
    # still start for endpoint tests that override the dependency without a DB.
    try:
        _state["rag"] = RagService(
            reranker=build_reranker(), connect=db.connection, additive_evidence=config.RAG_ADDITIVE_EVIDENCE,
        )
    except Exception:  # pragma: no cover - depends on live DB
        log.warning(
            "startup: RagService unavailable; /chat will 503 until ready", exc_info=True
        )


def recover_database() -> None:
    """An instance that started while the database was away gets it back without
    a restart (1kg.9.8).

    Until now nothing ever looked again: every login answered 503 until Cloud Run
    recycled the instance, which it does not do while the instance keeps receiving
    traffic. The dependencies below call this when they find nothing to hand out.
    A healthy instance pays one dictionary lookup; a degraded one makes at most one
    short attempt every RECOVERY_INTERVAL_S, by one request at a time — the others
    answer 503 at once, as before, instead of queueing behind it.

    The schema is checked (or applied, per MIGRATIONS_MODE) before any store
    exists, exactly as at startup. A verdict ends the looking: it is logged as
    an error, `/healthz` says `failed`, and the instance stays as it was — it
    cannot be stopped from here the way a starting one can, but it must not
    serve a schema it does not understand, and it must not loop."""
    if _state.get("migrations") != "unavailable":
        return
    db = _state.get("db")
    if db is None:
        return
    if _clock() < _state.get("recover_after", 0.0) or not _recovery_lock.acquire(blocking=False):
        return
    try:
        _state["recover_after"] = _clock() + RECOVERY_INTERVAL_S
        mode = Mode(os.environ.get("MIGRATIONS_MODE") or Mode.APPLY.value)
        try:
            report = migrate(mode=mode, connect_timeout_s=RECOVERY_CONNECT_TIMEOUT_S)
        except MigrationError as exc:
            _state["migrations"] = "failed"
            log.error("recovery: the database is back but its schema is refused; not retrying (%s)", exc)
            return
        except _AUTH_BACKEND_ERRORS as exc:
            log.warning("recovery: database still unreachable (%s)", type(exc).__name__)
            return
        _build_stores(db)
        if "rag" not in _state:
            _build_rag(db)
        _state["migrations"] = report.state  # last: this is what every reader keys off
        log.info("recovery: database reachable again; stores built")
    finally:
        _recovery_lock.release()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # A media setting that cannot be used stops startup, like a migration
    # verdict (1kg.8.1.2): retrying cannot change it. Off by default (Q-5).
    _state["media_settings"] = media_objects.startup_settings()
    app.state.metrics_sink = build_metrics_sink()
    db = prepare_database()
    _state["db"] = db
    _build_rag(db)
    # With no database at startup no store exists yet — the schema was never
    # checked, so nothing may write to it. `recover_database` looks again later.
    if _state["migrations"] != "unavailable":
        _build_stores(db)
    try:
        yield
    finally:
        gm_streams = _state.get("gm_streams")
        if gm_streams is not None:
            await gm_streams.close()
        streams = _state.get("table_streams")
        if streams is not None:
            await streams.close()
        _state.clear()
        await db.aclose()
        del app.state.metrics_sink


# /docs, /redoc and /openapi.json exist only for a local run that asks for them
# (agent-forge-harness-ust7, release review S2). Tests read `app.openapi()`,
# which needs none of the three.
app = FastAPI(
    title="D&D 5e RAG — Agent Service",
    version="1.0",
    lifespan=lifespan,
    docs_url="/docs" if config.API_DOCS_ENABLED else None,
    redoc_url="/redoc" if config.API_DOCS_ENABLED else None,
    openapi_url="/openapi.json" if config.API_DOCS_ENABLED else None,
)
install_workbench(app)


def get_service() -> RagService:
    if "rag" not in _state:
        recover_database()
    svc = _state.get("rag")
    if svc is None:
        raise HTTPException(status_code=503, detail="service not ready")
    return svc


def get_message_store() -> MessageStore | None:
    # None is a valid state (history disabled) — /chat degrades gracefully;
    # only the history endpoint itself hard-fails without a store.
    if "store" not in _state:
        recover_database()
    return _state.get("store")


def get_usage_day() -> UsageDayReader | None:
    # Same posture as `get_message_store`: None is a valid state (no database
    # at all, local dev) and means no caps (agent-forge-harness-u2uj).
    if "usage_day" not in _state:
        recover_database()
    return _state.get("usage_day")


def get_timeline_store() -> TimelineStore | None:
    # Same posture as `get_message_store`: None is a valid state. Without one
    # the timeline route answers 503 and no other path is affected.
    if "timeline" not in _state:
        recover_database()
    return _state.get("timeline")


def get_timeline_database() -> Database | None:
    # The database only when a store exists, so a degraded instance whose schema
    # was never checked cannot be read through.
    if "timeline" not in _state:
        recover_database()
    return _state.get("db") if "timeline" in _state else None


async def get_metrics_sink(request: Request) -> MetricsSink:
    # A sync dependency hands this Request, including its parsed body, to a worker thread.
    # This app-state lookup needs no worker and can release the request on the event loop.
    return getattr(request.app.state, "metrics_sink", NoopMetricsSink())


# ── Auth (x5bz.2) ─────────────────────────────────────────────────────────────

def get_auth_store() -> AuthStore:
    if "auth" not in _state:
        recover_database()
    store = _state.get("auth")
    if store is None:
        raise HTTPException(status_code=503, detail="auth backend unavailable")
    return store


#: What "the auth backend is unavailable" actually looks like: psycopg's error
#: hierarchy (connection lost, Cloud SQL failover, connections exhausted, a
#: statement timeout) plus socket-level failures reaching it at all.
#:
#: Deliberately NOT `Exception`. A bare catch would relabel a TypeError or an
#: IndexError inside a store implementation as a retryable 503, contradicting
#: the documented taxonomy (`502` upstream · `503` unavailable · `500` bug) and
#: hiding the classification operators alert on — while the client dutifully
#: retried a request that can never succeed. Bugs stay 500s.
_AUTH_BACKEND_ERRORS: tuple[type[BaseException], ...] = (*_DB_ERRORS, OSError)


def _auth_lookup[T](what: str, call: Callable[[], T]) -> T:
    """Run an auth-store call, converting a backend *outage* into 503.

    `auth backend unavailable → 503` is the contract the rest of the auth path
    already speaks: `get_auth_store` 503s when the store never came up at all,
    and startup logs that intent explicitly. But a store that comes up and *then*
    breaks raised straight out of the endpoint as a 500. That is the wrong thing
    to tell a client: 500 means "this request is broken, retrying won't help", so
    the UI surfaced a transient outage as a permanent error, and an operator
    reading status codes saw an application bug rather than a sick dependency.

    Only the errors in `_AUTH_BACKEND_ERRORS` are translated. Domain outcomes
    (a taken email, a spent invite) and genuine bugs both pass through
    untouched, to be answered by the caller and by the 500 handler respectively.
    """
    try:
        return call()
    except _AUTH_BACKEND_ERRORS as exc:
        log.warning("auth store unavailable (%s)", what)
        raise HTTPException(status_code=503, detail="auth backend unavailable") from exc


def _routing_store[T](call: Callable[[], T]) -> T:
    """Run a conversation-routing (strategy binding) store call, failing CLOSED
    on a backend outage with the ownership lookup's handled 503 (xiu.2.3, N-6).

    The binding lives on the same `chat.conversations` row as ownership. An
    outage here used to escape `chat()` before its `try:` as Starlette's raw
    500, with no JSON body, no security headers and no chat metrics. A parent
    deleted after authorization gets the same refusal as a failed claim."""
    try:
        return call()
    except ConversationUnavailable:
        raise HTTPException(status_code=403, detail="not your conversation") from None
    except _AUTH_BACKEND_ERRORS as exc:
        log.warning(
            "conversation routing store unavailable (error=%s)", type(exc).__name__,
        )
        raise HTTPException(status_code=503, detail="authorization backend unavailable") from exc


# Any secret shipped in an example/template is public by definition — copying it
# unchanged would let anyone forge a session (including a DM one), so these are
# rejected as if unset. Compared case-insensitively.
_PLACEHOLDER_SESSION_SECRETS = frozenset({
    "replace-me-with-a-random-string",
    "replace-me",
    "changeme",
    "change-me",
    "secret",
    "your-secret-here",
})

# Short enough to be brute-forced offline against a signed cookie. `openssl rand
# -base64 48` gives 64 chars, so a real secret clears this comfortably.
MIN_SESSION_SECRET_LENGTH = 32


def _session_secret() -> str:
    """Fail CLOSED unless the signing secret is real: never sign or verify with
    an empty, placeholder, or trivially short key. In Cloud Run it comes from the
    `session-secret` Secret Manager entry; locally from SESSION_SECRET in .env."""
    secret = config.SESSION_SECRET
    # Normalize FIRST, then judge. Checking emptiness on the raw value while
    # measuring its length let a whitespace-only secret through: 32 spaces is
    # truthy and 32 chars long, but trivially guessable — enough to forge any
    # session, including a DM one.
    normalized = secret.strip() if secret else ""
    if not normalized:
        log.error(
            "SESSION_SECRET is unset or whitespace-only — auth is disabled "
            "(see docs/deploy-gcp.md)"
        )
        raise HTTPException(status_code=503, detail="auth not configured")
    if normalized.lower() in _PLACEHOLDER_SESSION_SECRETS:
        log.error(
            "SESSION_SECRET is a known placeholder value — refusing to sign sessions "
            "with a publicly known key. Generate one: openssl rand -base64 48"
        )
        raise HTTPException(status_code=503, detail="auth not configured")
    if len(normalized) < MIN_SESSION_SECRET_LENGTH:
        log.error(
            "SESSION_SECRET is too short (%d meaningful chars; need >= %d) — refusing "
            "to sign sessions with a weak key. Generate one: openssl rand -base64 48",
            len(normalized), MIN_SESSION_SECRET_LENGTH,
        )
        raise HTTPException(status_code=503, detail="auth not configured")
    return secret


def require_session(
    request: Request, store: AuthStore = Depends(get_auth_store),
) -> SessionData:
    """Dependency guarding the data endpoints: a valid session cookie or 401.

    The cookie is authentic-but-stale by nature (it is signed once and lives for
    days), so the account is **re-read from the store on every request**: a
    deleted account stops working immediately instead of at cookie expiry, and
    the role used for authorization is the CURRENT one — demoting a DM takes
    effect at once rather than requiring a secret rotation to log everyone out.
    """
    token = request.cookies.get(config.SESSION_COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="authentication required")
    session = decode_session(token, _session_secret(), config.SESSION_TTL_DAYS * 86400)
    if session is None:
        raise HTTPException(status_code=401, detail="invalid or expired session")
    # Fails CLOSED — never authorize on a failed lookup (`_auth_lookup` 503s).
    user = _auth_lookup("session user lookup", lambda: store.get_user_by_id(session.user_id))
    if user is None:
        raise HTTPException(status_code=401, detail="account no longer exists")
    # Stash the account this request has already re-read. /auth/me answers from
    # it instead of repeating the identical query — a second round trip that was
    # also a second chance to fail, and did so as an unguarded 500.
    request.state.auth_user = user
    return SessionData(user_id=user.id, role=user.role, expires_at=session.expires_at)


def _set_session_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=config.SESSION_COOKIE_NAME,
        value=token,
        max_age=config.SESSION_TTL_DAYS * 86400,
        httponly=True,
        secure=config.SESSION_COOKIE_SECURE,
        samesite=config.SESSION_COOKIE_SAMESITE,
        path="/",
    )


def _optional_session_user(request: Request, store: AuthStore) -> User | None:
    """`require_session` without the 401: the account this request's session
    cookie belongs to, re-read from the store as `require_session` does, or None
    for no cookie, a bad or expired one, or an account that no longer exists.

    For Sign in with Google (lvs7), whose start and callback routes serve
    signed-out visitors and signed-in ones alike. Stashes the account on
    `request.state.auth_user`, as `require_session` does, because the SEC-40
    re-authentication reads it from there. A store outage is `_auth_lookup`'s 503.
    """
    token = request.cookies.get(config.SESSION_COOKIE_NAME)
    if not token:
        return None
    session = decode_session(token, _session_secret(), config.SESSION_TTL_DAYS * 86400)
    if session is None:
        return None
    user = _auth_lookup("session user lookup", lambda: store.get_user_by_id(session.user_id))
    if user is not None:
        request.state.auth_user = user
    return user


def _encode_user_session(user: User, secret: str) -> str:
    return encode_session(SessionData(user_id=user.id, role=user.role), secret)


#: Set on every 429 the auth limiter raises, and on no other response. It exists
#: so an external check can tell an application throttle from a Cloud Run
#: platform 429 (no instance available), which is indistinguishable by status.
AUTH_THROTTLE_HEADER = "X-Auth-Throttled"


def _throttle_auth(request: Request, account: str) -> None:
    """Apply the auth attempt budget, or 429. Must run BEFORE any argon2 work —
    the whole point is to cap how much hashing an anonymous caller can trigger."""
    try:
        check_auth_attempt(request, account)
    except RateLimited as exc:
        # The DERIVED source key is logged, not just the fact of throttling: it
        # is the only way to confirm from outside that AUTH_TRUSTED_PROXY_HOPS
        # matches the real topology — it must equal the address Google observed
        # (docs/deploy-gcp.md §9). That comparison needs Cloud Run's *request*
        # log, which is a separate entry, so on Cloud Run this goes out as a
        # structured record carrying the trace that joins the two. No new
        # exposure: Cloud Run already logs the peer address per request.
        source = client_source(request)
        if not gcp_logging.emit(
            "WARNING", "auth attempt throttled", request,
            source=source, retry_after=exc.retry_after,
        ):
            log.warning(
                "auth attempt throttled (source=%s, retry_after=%ss)",
                source, exc.retry_after,
            )
        raise HTTPException(
            status_code=429,
            detail="Too many attempts — please wait and try again.",
            # AUTH_THROTTLE_HEADER marks this 429 as OURS. Cloud Run returns 429
            # of its own when no instance is available, and a status code alone
            # cannot tell the two apart — so a verifier that accepted any 429 as
            # "the limiter fired" could certify a broken proxy configuration on
            # the strength of a transient platform response. Only this header
            # means the application's budget was actually enforced.
            # scripts/verify_auth_throttle.py requires it before reporting PASS.
            headers={
                "Retry-After": str(exc.retry_after),
                AUTH_THROTTLE_HEADER: "1",
            },
        ) from exc


def _clear_session_cookie(response: Response) -> None:
    response.delete_cookie(
        key=config.SESSION_COOKIE_NAME,
        httponly=True,
        secure=config.SESSION_COOKIE_SECURE,
        samesite=config.SESSION_COOKIE_SAMESITE,
        path="/",
    )


def _chat_error_category(status_code: int) -> str:
    if status_code == 422:
        return "validation"
    if status_code in {502, 503}:
        return "dependency"
    if status_code >= 500:
        return "handler"
    return "unknown"


# Convert unhandled route and dependency errors before chat metrics and the
# security-header layer see the response.
app.add_middleware(RouteErrors)


@app.middleware("http")
async def capture_chat_metrics(request: Request, call_next):
    if request.url.path != "/chat":
        return await call_next(request)

    started_at = time.perf_counter()
    response = await call_next(request)
    sink = await get_metrics_sink(request)
    labels = MetricLabels(route_template="/chat")
    record_safely(
        sink,
        NumericMetricPoint(
            name="service.chat.duration_ms",
            kind="numeric",
            unit="ms",
            value=(time.perf_counter() - started_at) * 1000,
            labels=labels,
        ),
    )
    is_error = response.status_code >= 400
    record_safely(
        sink,
        BooleanMetricPoint(
            name="service.chat.error",
            kind="boolean",
            unit="boolean",
            value=is_error,
            labels=labels,
        ),
    )
    if is_error:
        record_safely(
            sink,
            CategoricalMetricPoint(
                name="service.chat.error_category",
                kind="categorical",
                unit="category",
                value=_chat_error_category(response.status_code),
                labels=labels,
            ),
        )
    return response


# The job hook wraps capture_chat_metrics so job time stays outside chat duration.
app.add_middleware(job_driver.JobHookMiddleware, driver=lambda: _state.get("jobs"))

# The body ceiling (agent-forge-harness-ust7, release review S1): declared after
# the job hook, so it wraps every route and every other middleware except
# SecurityHeadersMiddleware, which stays outermost and puts its headers on the
# 413 too. The lambda defers the name, which is defined further down.
app.add_middleware(body_limit.BodyLimitMiddleware, media_enabled=lambda: _media_enabled())


# Registered last so defaults also apply to the body ceiling's 413 and
# unexpected route failures converted to responses by RouteErrors.
app.add_middleware(SecurityHeadersMiddleware)


@app.get("/healthz")
def healthz() -> dict[str, object]:
    # `migrations` (1kg.1.5) is a field of its own: `status` and `ready` are what
    # both Compose health checks assert, and neither changes meaning. It says
    # `current`, `ahead` (an older build on a newer schema, mid-rollout),
    # `unavailable` (no database yet; the instance keeps looking), `failed` (the
    # database came back with a schema this build refuses) or `unchecked` (a
    # process that never ran the startup path, like the E2E stub) — and never a
    # version.
    status: dict[str, object] = {
        "status": "ok",
        "ready": "rag" in _state,
        "migrations": str(_state.get("migrations", "unchecked")),
    }
    streams = _state.get("table_streams")
    if streams is not None:
        gm = _state.get("gm_streams")
        status["realtime"] = streams.health(gm_count=gm.stream_count if gm is not None else None)
    return status


@app.get("/models")
def get_models() -> dict[str, object]:
    """Server-owned model catalog (agent-forge-harness-b8o.1, Checkpoint 1),
    as the client may know it: public ids and tier labels only (D-9, au3).
    Never an alias, model or provider name, secret name, base URL, or the
    exact provider model/snapshot string — see model_catalog.PUBLIC_MODELS."""
    return {
        "default": "auto",
        "models": [dict(AUTO_PUBLIC_ENTRY), *(public_model_entry(p) for p in enabled_profiles())],
    }


def _require_json(request: Request) -> None:
    """FastAPI's strict content type, for a body a route reads by hand: a body
    that is not JSON is refused as FastAPI refuses it, echoing nothing."""
    kind = email.message.Message()
    kind["content-type"] = request.headers.get("content-type", "")
    subtype = kind.get_content_subtype()
    if kind.get_content_maintype() != "application" or not (subtype == "json" or subtype.endswith("+json")):
        raise RequestValidationError([{"type": "model_attributes_type", "loc": ("body",),
                                       "msg": "Input should be a valid dictionary or object to extract fields from"}])


app.include_router(chat_api.build_router(chat_api.ChatDeps(
    require_session=require_session,
    get_service=get_service,
    get_message_store=get_message_store,
    get_metrics_sink=get_metrics_sink,
    get_timeline_store=get_timeline_store,
    get_timeline_database=get_timeline_database,
    get_usage_day=get_usage_day,
    require_json=_require_json,
    routing_store=_routing_store,
    db_errors=_DB_ERRORS,
)))


@app.post("/metrics/ui", status_code=status.HTTP_202_ACCEPTED)
def record_ui_metrics(
    batch: MetricBatch,
    sink: MetricsSink = Depends(get_metrics_sink),
) -> dict[str, int]:
    if any(not point.name.startswith("ui.") for point in batch.points):
        raise HTTPException(status_code=422, detail="only UI metrics are accepted")
    for point in batch.points:
        record_safely(sink, point)
    return {"accepted": len(batch.points)}


app.include_router(conversation_history_api.build_router(
    require_session, get_message_store, require_json=_require_json, db_errors=_DB_ERRORS,
))


app.include_router(auth_api.build_router(auth_api.AuthDeps(
    get_auth_store=get_auth_store,
    require_session=require_session,
    lookup=_auth_lookup,
    session_secret=_session_secret,
    throttle=_throttle_auth,
    encode_user_session=_encode_user_session,
    set_session_cookie=_set_session_cookie,
    clear_session_cookie=_clear_session_cookie,
    logger=log,
)))


def _job_driver() -> job_driver.JobDriver | None:
    # A scheduler call may be the only traffic a degraded instance gets, so it
    # looks for the database like the other getters (it runs in the thread pool).
    if "jobs" not in _state:
        recover_database()
    return _state.get("jobs")


def _job_queue() -> PostgresJobQueue | None:
    """The outbox a revocation enqueues its reconciliation in (1kg.2.2)."""
    if "job_queue" not in _state:
        recover_database()
    return _state.get("job_queue")


def _media() -> assets_api.MediaRuntime | None:
    """The media runtime, once a store exists (1kg.8.1.2); None otherwise."""
    if "jobs" not in _state:
        recover_database()
    return _state.get("media")


def _media_enabled() -> bool:
    """The capability switch the media routes consult on every match: off
    unless startup read it on (Q-5), so a test app with no lifespan is dark."""
    settings = _state.get("media_settings")
    return isinstance(settings, media_objects.MediaSettings) and settings.enabled


def get_table_audio_media() -> TableAudioMedia | None:
    if "jobs" not in _state:
        recover_database()
    return _state.get("table_audio_media")


def get_table_sessions() -> TableSessions | None:
    """The live table session's lifecycle (1kg.2.3), built with the stores; None
    on a degraded instance, which the table-session routes answer with a 503."""
    if "table_sessions" not in _state:
        recover_database()
    return _state.get("table_sessions")


def get_reveals() -> Reveals | None:
    """The GM's reveal service (1kg.7.2), built with the stores; None on a
    degraded instance, which the reveal routes answer with a 503."""
    if "reveals" not in _state:
        recover_database()
    return _state.get("reveals")


def get_table_reads() -> TableReads | None:
    """The table's read side (1kg.7.2 PR-2), built with the stores; None on a
    degraded instance, which `GET /table/snapshot` answers with a 503."""
    if "table_reads" not in _state:
        recover_database()
    return _state.get("table_reads")


def get_table_streams() -> TableStreams | None:
    if "table_streams" not in _state:
        recover_database()
    return _state.get("table_streams")


def get_gm_streams() -> GmStreams | None:
    if "gm_streams" not in _state:
        recover_database()
    return _state.get("gm_streams")


def start_gate(caller: SessionData) -> None:
    """The one check point for starting a live table (1kg.2.3, L-19; owner
    decision D-3: running a live table is Paid, joining one is Free).

    Start calls it once, before any database access, and nothing else calls it:
    End, Rotate, the status read, a screen revoke, the screen mint and Leave are
    never gated on a tier — a narrowing is never gated on payment, and a session
    in progress runs to its end. Today it admits every account the `dm` gate
    admits. `ubw` and `yje.4.1` replace its body and give its refusal a shape."""
    return None


#: The Workbench envelope of the auth throttle's 429 and of a hashing outage,
#: for the Workbench routes that check a password (a seat's Remove and a
#: document's delete, SEC-40).
REAUTH_THROTTLED_MESSAGE = "Too many attempts. Wait, then try again."
REAUTH_BUSY_MESSAGE = "That can't be checked right now. Try again."


def reauthenticator(request: Request, store: AuthStore = Depends(get_auth_store)) -> Callable[[str], None]:
    """The re-authentication of a seat's Remove and a document's delete
    (SEC-40), as a dependency: it hands the route a `check(password)` bound to
    this request's account and auth store. The store is the one
    `require_session` already resolved for this request, so declaring it here
    adds no lookup and no outage path of its own."""

    def check(password: str) -> None:
        reauthenticate(request, store, password)

    return check


def reauthenticate(request: Request, store: AuthStore, password: str) -> None:
    """SEC-40: the password of the account this request signed in as, checked
    again before a Remove or a document delete — BEFORE any transaction
    opens, because argon2 never runs while a lock is held (bead 1kg.2.2, L-12).

    In order: the auth attempt budget (`_throttle_auth`), whose legacy 429 is
    answered in the Workbench envelope with both of its headers; the
    credentials, whose outage is a 503; exactly one argon2 verification, against
    `DUMMY_PASSWORD_HASH` when there are no credentials, as login does, whose
    capacity refusal is a 503; and a wrong password is `reauth_failed()` — a
    403 that names nothing, never the 401 the client would sign out on. The
    password is never logged, echoed or chained into an exception."""
    user = getattr(request.state, "auth_user", None)
    if not isinstance(user, User):
        reauth_failed()
    throttled: HTTPException | None = None
    try:
        _throttle_auth(request, user.email)
    except HTTPException as exc:
        throttled = exc
    if throttled is not None:
        headers = dict(throttled.headers or {})
        wait = headers.get("Retry-After", "")
        raise campaigns_api.refusal(
            429,
            ErrorCode.THROTTLED_USER,
            REAUTH_THROTTLED_MESSAGE,
            retryable=True,
            retry_after_s=int(wait) if wait.isdigit() else None,
            headers=headers,
        )
    outage = False
    try:
        creds = _auth_lookup("credentials lookup", lambda: store.get_credentials(user.email))
    except HTTPException:
        outage, creds = True, None
    if outage:
        raise campaigns_api.unavailable(REAUTH_BUSY_MESSAGE)
    stored_hash = creds[1] if creds is not None else None
    busy = False
    try:
        matches = verify_password(stored_hash or DUMMY_PASSWORD_HASH, password)
    except HashingCapacityError:
        busy, matches = True, False
    if busy:
        raise campaigns_api.unavailable(REAUTH_BUSY_MESSAGE)
    if creds is None or not matches or creds[0].id != user.id:
        reauth_failed()


def get_group_stores() -> groups_api.GroupStores:
    """The group routes' stores (agent-forge-harness-btb). The campaigns, the
    sessions and the ledger are `campaigns_api.get_campaign_stores()`'s own, so
    whatever slot clear that module gives its sessions reaches the group routes
    too; only this module may build a concrete eligibility store (T-G2). The
    table-namespace narrowing is passed by name until `1ir.2.3` builds that
    namespace. Tests override this dependency."""
    from .document_store import PostgresDocumentStore
    from .eligibility import no_table_namespace
    from .eligibility_store import PostgresEligibilityStore

    shared = campaigns_api.get_campaign_stores()
    return groups_api.GroupStores(
        campaigns=shared.campaigns,
        eligibility=PostgresEligibilityStore(),
        documents=PostgresDocumentStore(),
        sessions=shared.sessions,
        audit=shared.audit,
        table_namespace=no_table_namespace,
    )


#: The GM gate every Workbench router is built with (agent-forge-harness-oe6).
WORKBENCH_GM = gm_session(require_session)
app.include_router(conversations_api.build_router(WORKBENCH_GM, get_timeline_database))
app.include_router(timeline_api.build_router(WORKBENCH_GM, get_timeline_store, get_timeline_database))
app.include_router(
    campaigns_api.build_router(WORKBENCH_GM, get_timeline_database, reauthenticator, _job_queue, _job_driver,
                               get_table_sessions)
)
app.include_router(seats_api.build_router(require_session, get_timeline_database))
app.include_router(documents_api.build_router(
    WORKBENCH_GM, get_timeline_database, media_enabled=_media_enabled, metrics_sink=get_metrics_sink,
))
app.include_router(document_edits_api.build_router(WORKBENCH_GM, get_timeline_database))
if config.TABLE_STREAMS_ENABLED:
    app.include_router(gm_stream_api.build_router(WORKBENCH_GM, get_gm_streams, media_enabled=_media_enabled))
app.include_router(document_lifecycle_api.build_router(WORKBENCH_GM, get_timeline_database, reauthenticator))
app.include_router(assets_api.build_router(
    WORKBENCH_GM, get_timeline_database, _media, _media_enabled, metrics_sink=get_metrics_sink,
))
app.include_router(
    cues_api.build_router(
        WORKBENCH_GM, get_timeline_database, _media, _media_enabled, reauthenticator, _job_driver,
        metrics_sink=get_metrics_sink,
    )
)
app.include_router(
    asset_serving_api.build_router(
        WORKBENCH_GM, get_timeline_database, _media, _media_enabled, _job_driver, metrics_sink=get_metrics_sink,
    )
)
app.include_router(table_session_api.build_router(WORKBENCH_GM, get_table_sessions, _job_driver, start_gate))
app.include_router(
    table_api.build_router(
        require_session, get_auth_store, _clear_session_cookie, get_table_sessions, get_table_reads,
        table_streams=get_table_streams if config.TABLE_STREAMS_ENABLED else None,
        table_media=get_table_audio_media, presence_database=get_timeline_database, media_enabled=_media_enabled,
    )
)
app.include_router(reveals_api.build_router(WORKBENCH_GM, get_reveals))
app.include_router(tool_invocations_api.build_router(WORKBENCH_GM, get_timeline_database, get_usage_day))
app.include_router(groups_api.build_router(WORKBENCH_GM, get_timeline_database, get_group_stores))


app.include_router(job_driver.build_router(_job_driver))
# Sign in with Google (lvs7). OFF unless configured: every route 404s until then.
app.include_router(
    google_signin_api.build_router(
        google_signin_api.GoogleDeps(
            get_auth_store=get_auth_store,
            session_secret=_session_secret,
            set_session_cookie=_set_session_cookie,
            encode_session=_encode_user_session,
            optional_user=_optional_session_user,
            reauthenticate=reauthenticate,
            backend_errors=_AUTH_BACKEND_ERRORS,
        )
    )
)
# Mount the pre-built UI last, as an ALLOWLIST fallback, not a catch-all
# (agent-forge-harness-y40) -- see service/spa_fallback.py for what each path
# answers and why the order matters. Only active when `cd ui && bun run build`
# has been run (ui/dist/ must exist).
_UI_DIST = Path(__file__).resolve().parent.parent / "ui" / "dist"
install_spa(app, _UI_DIST)
