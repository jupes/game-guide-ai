"""Lifespan, store composition, and database recovery for the service."""

from __future__ import annotations

import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib.util import find_spec
from typing import Any

from fastapi import FastAPI
from starlette.datastructures import State

import config

from . import asset_jobs, assets_api, card_executors, job_driver, media_objects, reconciliation, usage_capture
from .auth_store import PostgresAuthStore
from .db import Database, PoolSettings
from .gm_streams import build_gm_streams
from .history import PostgresMessageStore
from .jobs import JobRunner, PostgresJobQueue
from .metrics import NoopMetricsSink, build_metrics_sink
from .migrations import MigrationError, Mode, migrate
from .rag import RagService
from .reveals import Reveals
from .table_audio_media import TableAudioMedia
from .table_reads import TableReads
from .table_streams import build_table_streams
from .timeline_store import PostgresTimelineStore

# Preserve the application's operational log category.
log = logging.getLogger("service.app")

# Match database failures in startup and route adapters. The empty tuple
# keeps the app importable in test environments without the PostgreSQL driver.
try:
    import psycopg

    DATABASE_ERRORS: tuple[type[BaseException], ...] = (psycopg.Error,)
except Exception:  # pragma: no cover - psycopg always present in service image
    DATABASE_ERRORS = ()

# Driver and connection failures share the same unavailable response.
DATABASE_UNAVAILABLE_ERRORS: tuple[type[BaseException], ...] = (*DATABASE_ERRORS, OSError)

state: dict[str, Any] = {}

# The cost ledger's one way in (yje.5.1.2): a turn's rows go to whatever writer
# this registry holds when the turn ends (`_build_stores` puts it there, the
# lifespan teardown clears it), or nowhere. Registered once, here.
usage_capture.set_ledger_provider(lambda: state.get("ledger"))

# The rules card tool's corpus (R-12): the same
# pattern as the ledger provider above, so `card_executors` imports nothing
# from this module. `_build_rag` installs `state["rag"]` once the database
# is ready; before that, or if it never builds, the rules tool sees `None`
# and fails `backend_unavailable`, retryable (I-20).
card_executors.set_rag_provider(lambda: state.get("rag"))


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
    and `state["migrations"]` says `unavailable`.

    The `Database` is returned either way. It connects to nothing until it is
    used, and retrieval must stay inside the connection budget even on an
    instance that started during an outage.
    """
    db = Database(settings=PoolSettings.from_env())
    mode = Mode(os.environ.get("MIGRATIONS_MODE") or Mode.APPLY.value)
    for attempt in range(1, STARTUP_CONNECT_ATTEMPTS + 1):
        try:
            state["migrations"] = migrate(mode=mode).state
            return db
        except MigrationError:
            raise
        except DATABASE_UNAVAILABLE_ERRORS as exc:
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
    state["migrations"] = "unavailable"
    log.warning("startup: database unavailable; history is disabled and auth endpoints will 503")
    return db


#: A degraded instance looks for its database again this often and no more: the
#: look is a connection attempt on a request's own thread, so it is rationed,
#: short, and made by one request at a time.
RECOVERY_INTERVAL_S = 15.0
RECOVERY_CONNECT_TIMEOUT_S = 3
_recovery_lock = threading.Lock()
_clock = time.monotonic


def _build_stores(db: Database, app_state: State) -> None:
    """Message history (best-effort: chat answers work without it) and the auth
    store — invite-gated accounts (x5bz.2). Both go through the one bounded gate.
    Only ever called once the schema has been checked."""
    state["store"] = PostgresMessageStore(db=db)
    state["auth"] = PostgresAuthStore(db=db)
    state["timeline"] = PostgresTimelineStore()
    # The provider-attempt cost ledger (yje.5.1.2). A store like the others, so
    # it lives and dies with this registry; `usage_capture` finds it through the
    # provider registered below `state`, because `chat()` does not change.
    # The daily caps' reader shares the same store:
    # one table, read by the caps and written by the turns that spend it.
    from .usage_ledger import LedgerWriter, PostgresUsageLedgerStore, UsageDay

    ledger_store = PostgresUsageLedgerStore()
    state["ledger"] = LedgerWriter(ledger_store, db)
    state["usage_day"] = UsageDay(ledger_store, db)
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
    state["job_queue"] = queue
    metrics = getattr(app_state, "metrics_sink", NoopMetricsSink())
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
    state["table_sessions"] = table_sessions
    # The GM's reveal service (1kg.7.2), over the same stores and the same rows.
    state["reveals"] = Reveals(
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
    state["table_reads"] = TableReads(db, reveal_rows, PostgresDocumentStore())
    if config.TABLE_STREAMS_ENABLED:
        table_streams = build_table_streams(db, metrics=metrics)
        state["table_streams"] = table_streams
        state["gm_streams"] = build_gm_streams(db, table_streams, metrics=metrics)
    runner.register(EXPIRE_KIND, table_sessions.expire_handler())
    runner.register(
        DIVIDER_KIND, SessionDividers(db, sessions=sessions, store=PostgresSessionDividerStore()).handler()
    )
    # Media (1kg.8.1.2): an object store only when the settings name one, and
    # then its job kinds whatever the capability switch says — a
    # deployment switched off still owes the deletions it enqueued (MS-3). With
    # none named nothing is built or registered: no bucket, no client, no cost.
    objects = media_objects.build_object_store(state.get("media_settings", media_objects.MediaSettings()))
    if objects is not None:
        from .asset_store import PostgresAssetStore

        assets = PostgresAssetStore(queue)
        asset_jobs.register_jobs(runner, db=db, queue=queue, objects=objects, assets=assets, metrics=metrics)
        state["media"] = assets_api.MediaRuntime(objects, assets)
        state["table_audio_media"] = TableAudioMedia(db, objects, metrics=metrics)
    state["jobs"] = job_driver.JobDriver(runner, healthy=_schema_understood)


def _schema_understood() -> bool:
    """A degraded instance runs no job: `unavailable` never checked the schema,
    `failed` refused it. `ahead` is an older build mid-rollout, which runs the
    kinds it knows."""
    return state.get("migrations") in ("current", "ahead")


def _build_rag(db: Database) -> None:
    # Build the service once (loads corpus vocabulary). Guarded so the app can
    # still start for endpoint tests that override the dependency without a DB.
    try:
        state["rag"] = RagService(
            reranker=build_reranker(), connect=db.connection, additive_evidence=config.RAG_ADDITIVE_EVIDENCE,
        )
    except Exception:  # pragma: no cover - depends on live DB
        log.warning(
            "startup: RagService unavailable; /chat will 503 until ready", exc_info=True
        )


def recover_database(app_state: State) -> None:
    """An instance that started while the database was away gets it back without
    a restart (1kg.9.8).

    Until now nothing ever looked again: every login answered 503 until Cloud Run
    recycled the instance, which it does not do while the instance keeps receiving
    traffic. The app dependencies call this when they find nothing to hand out.
    A healthy instance pays one dictionary lookup; a degraded one makes at most one
    short attempt every RECOVERY_INTERVAL_S, by one request at a time — the others
    answer 503 at once, as before, instead of queueing behind it.

    The schema is checked (or applied, per MIGRATIONS_MODE) before any store
    exists, exactly as at startup. A verdict ends the looking: it is logged as
    an error, `/healthz` says `failed`, and the instance stays as it was — it
    cannot be stopped from here the way a starting one can, but it must not
    serve a schema it does not understand, and it must not loop."""
    if state.get("migrations") != "unavailable":
        return
    db = state.get("db")
    if db is None:
        return
    if _clock() < state.get("recover_after", 0.0) or not _recovery_lock.acquire(blocking=False):
        return
    try:
        state["recover_after"] = _clock() + RECOVERY_INTERVAL_S
        mode = Mode(os.environ.get("MIGRATIONS_MODE") or Mode.APPLY.value)
        try:
            report = migrate(mode=mode, connect_timeout_s=RECOVERY_CONNECT_TIMEOUT_S)
        except MigrationError as exc:
            state["migrations"] = "failed"
            log.error("recovery: the database is back but its schema is refused; not retrying (%s)", exc)
            return
        except DATABASE_UNAVAILABLE_ERRORS as exc:
            log.warning("recovery: database still unreachable (%s)", type(exc).__name__)
            return
        _build_stores(db, app_state)
        if "rag" not in state:
            _build_rag(db)
        state["migrations"] = report.state  # last: this is what every reader keys off
        log.info("recovery: database reachable again; stores built")
    finally:
        _recovery_lock.release()


@asynccontextmanager
async def lifespan(app: FastAPI):
    # A media setting that cannot be used stops startup, like a migration
    # verdict (1kg.8.1.2): retrying cannot change it. Off by default (Q-5).
    state["media_settings"] = media_objects.startup_settings()
    app.state.metrics_sink = build_metrics_sink()
    db = prepare_database()
    state["db"] = db
    _build_rag(db)
    # With no database at startup no store exists yet — the schema was never
    # checked, so nothing may write to it. `recover_database` looks again later.
    if state["migrations"] != "unavailable":
        _build_stores(db, app.state)
    try:
        yield
    finally:
        gm_streams = state.get("gm_streams")
        if gm_streams is not None:
            await gm_streams.close()
        streams = state.get("table_streams")
        if streams is not None:
            await streams.close()
        state.clear()
        await db.aclose()
        del app.state.metrics_sink
