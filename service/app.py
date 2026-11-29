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
import threading
import time
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError

import config

from . import (
    account_session,
    asset_serving_api,
    assets_api,
    auth_api,
    body_limit,
    campaigns_api,
    chat_api,
    conversation_history_api,
    conversations_api,
    cues_api,
    document_edits_api,
    document_lifecycle_api,
    documents_api,
    gm_stream_api,
    google_signin_api,
    groups_api,
    job_driver,
    media_objects,
    reveals_api,
    seats_api,
    service_runtime,
    table_api,
    table_session_api,
    timeline_api,
    tool_invocations_api,
)
from .auth_store import AuthStore
from .db import Database
from .gm_streams import GmStreams
from .history import ConversationUnavailable, MessageStore
from .jobs import PostgresJobQueue
from .metrics import (
    BooleanMetricPoint,
    CategoricalMetricPoint,
    MetricBatch,
    MetricLabels,
    MetricsSink,
    NoopMetricsSink,
    NumericMetricPoint,
    record_safely,
)
from .model_catalog import (
    AUTO_PUBLIC_ENTRY,
    enabled_profiles,
    public_model_entry,
)
from .rag import RagService
from .reveals import Reveals
from .route_errors import RouteErrors
from .security_headers import SecurityHeadersMiddleware
from .service_runtime import DATABASE_ERRORS as _DB_ERRORS
from .service_runtime import DATABASE_UNAVAILABLE_ERRORS as _AUTH_BACKEND_ERRORS
from .session import SessionData
from .spa_fallback import install_spa
from .table_audio_media import TableAudioMedia
from .table_reads import TableReads
from .table_sessions import TableSessions
from .table_streams import TableStreams
from .timeline_store import TimelineStore
from .usage_ledger import UsageDayReader
from .workbench_api import gm_session, install_workbench

log = logging.getLogger(__name__)
_state: dict[str, Any] = {}
_recovery_lock = threading.Lock()
service_runtime.bind_providers(lambda: _state)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with service_runtime.lifespan(app, _state):
        yield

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


def recover_database() -> None:
    service_runtime.recover_database(_state, app.state, _recovery_lock)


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


def require_session(
    request: Request, store: AuthStore = Depends(get_auth_store),
) -> SessionData:
    return account_session.require_session(request, store)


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
    lookup=account_session.lookup,
    session_secret=account_session.signing_secret,
    throttle=account_session.throttle,
    encode_user_session=account_session.encode_user,
    set_session_cookie=account_session.set_cookie,
    clear_session_cookie=account_session.clear_cookie,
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


def reauthenticator(request: Request, store: AuthStore = Depends(get_auth_store)) -> Callable[[str], None]:
    """The re-authentication of a seat's Remove and a document's delete
    (SEC-40), as a dependency: it hands the route a `check(password)` bound to
    this request's account and auth store. The store is the one
    `require_session` already resolved for this request, so declaring it here
    adds no lookup and no outage path of its own."""

    def check(password: str) -> None:
        account_session.reauthenticate(request, store, password)

    return check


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
        require_session, get_auth_store, account_session.clear_cookie, get_table_sessions, get_table_reads,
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
            session_secret=account_session.signing_secret,
            set_session_cookie=account_session.set_cookie,
            encode_session=account_session.encode_user,
            optional_user=account_session.optional_user,
            reauthenticate=account_session.reauthenticate,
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
