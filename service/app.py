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

import logging
import os
import threading
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Request, Response, status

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
    platform_api,
    ratelimit,
    reveals_api,
    seats_api,
    service_runtime,
    table_api,
    table_session_api,
    timeline_api,
    tool_invocations_api,
)
from .auth_store import AuthStore
from .metrics import record_workbench_rollout
from .platform_api import ChatMetricsMiddleware, get_metrics_sink
from .route_errors import RouteErrors, require_json
from .security_headers import SecurityHeadersMiddleware
from .service_dependencies import ServiceDependencies
from .service_runtime import DATABASE_ERRORS as _DB_ERRORS
from .service_runtime import DATABASE_UNAVAILABLE_ERRORS as _AUTH_BACKEND_ERRORS
from .session import SessionData
from .spa_fallback import install_spa
from .workbench_api import gm_session, install_workbench

log = logging.getLogger(__name__)
_state: dict[str, Any] = {}
_recovery_lock = threading.Lock()
service_runtime.bind_providers(lambda: _state)


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with service_runtime.lifespan(app, _state):
        record_workbench_rollout(
            app.state.metrics_sink, tool_invocations_api.get_tool_settings(),
            ai_edits=document_edits_api.get_edit_settings(), media=_media_enabled(),
            table_streams=config.TABLE_STREAMS_ENABLED,
        )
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


# Bind each dependency once so the routes and their overrides use the same callable.
_dependencies = ServiceDependencies(lambda: _state, lambda: recover_database(), _AUTH_BACKEND_ERRORS, log)
get_service = _dependencies.get_service
get_message_store = _dependencies.get_message_store
get_usage_day = _dependencies.get_usage_day
get_timeline_store = _dependencies.get_timeline_store
get_timeline_database = _dependencies.get_timeline_database
get_auth_store = _dependencies.get_auth_store
get_table_audio_media = _dependencies.get_table_audio_media
get_table_sessions = _dependencies.get_table_sessions
get_reveals = _dependencies.get_reveals
get_table_reads = _dependencies.get_table_reads
get_table_streams = _dependencies.get_table_streams
get_gm_streams = _dependencies.get_gm_streams
_job_driver = _dependencies._job_driver
_job_queue = _dependencies._job_queue
_media = _dependencies._media
_media_enabled = _dependencies._media_enabled


def require_session(
    request: Request, store: AuthStore = Depends(get_auth_store),
) -> SessionData:
    return account_session.require_session(request, store)


# Convert unhandled route and dependency errors before chat metrics and the
# security-header layer see the response.
app.add_middleware(RouteErrors)
app.add_middleware(ChatMetricsMiddleware)


# The job hook wraps chat metrics so job time stays outside chat duration.
app.add_middleware(job_driver.JobHookMiddleware, driver=lambda: _state.get("jobs"))

# The body ceiling (agent-forge-harness-ust7, release review S1): declared after
# the job hook, so it wraps every route and every other middleware except
# SecurityHeadersMiddleware, which stays outermost and puts its headers on the
# 413 too.
app.add_middleware(body_limit.BodyLimitMiddleware, media_enabled=lambda: _media_enabled())


# Registered last so defaults also apply to the body ceiling's 413 and
# unexpected route failures converted to responses by RouteErrors.
app.add_middleware(SecurityHeadersMiddleware)


@app.get("/healthz")
def healthz() -> dict[str, object]:
    return platform_api.health_payload(_state)


@app.get("/health/ready")
def readiness(response: Response, request: Request) -> dict[str, object]:
    response.headers["Cache-Control"] = "no-store"
    payload = platform_api.readiness_payload(_state)
    if revision := os.environ.get("K_REVISION"):
        payload["revision"] = revision
        if report := ratelimit.release_proxy_observation(request):
            payload["proxy_probe"] = report
    return payload


app.get("/models")(platform_api.get_models)


app.include_router(chat_api.build_router(chat_api.ChatDeps(
    require_session=require_session,
    get_service=get_service,
    get_message_store=get_message_store,
    get_metrics_sink=get_metrics_sink,
    get_timeline_store=get_timeline_store,
    get_timeline_database=get_timeline_database,
    get_usage_day=get_usage_day,
    require_json=require_json,
    routing_store=_dependencies.routing_store,
    db_errors=_DB_ERRORS,
)))


app.post("/metrics/ui", status_code=status.HTTP_202_ACCEPTED)(platform_api.record_ui_metrics)


app.include_router(conversation_history_api.build_router(
    require_session, get_message_store, require_json=require_json, db_errors=_DB_ERRORS,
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
app.include_router(document_edits_api.build_router(
    WORKBENCH_GM, get_timeline_database, metrics_sink=get_metrics_sink,
))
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
app.include_router(tool_invocations_api.build_router(
    WORKBENCH_GM, get_timeline_database, get_usage_day, metrics_sink=get_metrics_sink,
))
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
