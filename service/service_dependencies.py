"""Route dependencies for one application's runtime stores."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from logging import Logger
from typing import Any

from fastapi import HTTPException

from .assets_api import MediaRuntime
from .auth_store import AuthStore
from .db import Database
from .gm_streams import GmStreams
from .history import ConversationUnavailable, MessageStore
from .job_driver import JobDriver
from .jobs import PostgresJobQueue
from .media_objects import MediaSettings
from .rag import RagService
from .reveals import Reveals
from .table_audio_media import TableAudioMedia
from .table_reads import TableReads
from .table_sessions import TableSessions
from .table_streams import TableStreams
from .timeline_store import TimelineStore
from .usage_ledger import UsageDayReader


class ServiceDependencies:
    def __init__(
        self,
        state: Callable[[], Mapping[str, Any]],
        recover_database: Callable[[], None],
        backend_errors: tuple[type[BaseException], ...],
        logger: Logger,
    ) -> None:
        self._state = state
        self._recover_database = recover_database
        self._backend_errors = backend_errors
        self._log = logger

    def _ready_state(self, key: str) -> Mapping[str, Any]:
        state = self._state()
        if key not in state:
            self._recover_database()
            state = self._state()
        return state

    def get_service(self) -> RagService:
        svc = self._ready_state("rag").get("rag")
        if svc is None:
            raise HTTPException(status_code=503, detail="service not ready")
        return svc

    def get_message_store(self) -> MessageStore | None:
        # An absent history store lets chat work without persistence.
        return self._ready_state("store").get("store")

    def get_usage_day(self) -> UsageDayReader | None:
        # Local development without a database has no durable cap reader.
        return self._ready_state("usage_day").get("usage_day")

    def get_timeline_store(self) -> TimelineStore | None:
        return self._ready_state("timeline").get("timeline")

    def get_timeline_database(self) -> Database | None:
        # A degraded instance whose schema was never checked stays unreadable.
        state = self._ready_state("timeline")
        return state.get("db") if "timeline" in state else None

    def get_auth_store(self) -> AuthStore:
        store = self._ready_state("auth").get("auth")
        if store is None:
            raise HTTPException(status_code=503, detail="auth backend unavailable")
        return store

    def _job_driver(self) -> JobDriver | None:
        # A scheduler call can be the first traffic on a degraded instance.
        return self._ready_state("jobs").get("jobs")

    def _job_queue(self) -> PostgresJobQueue | None:
        return self._ready_state("job_queue").get("job_queue")

    def _media(self) -> MediaRuntime | None:
        return self._ready_state("jobs").get("media")

    def _media_enabled(self) -> bool:
        settings = self._state().get("media_settings")
        return isinstance(settings, MediaSettings) and settings.enabled

    def get_table_audio_media(self) -> TableAudioMedia | None:
        return self._ready_state("jobs").get("table_audio_media")

    def get_table_sessions(self) -> TableSessions | None:
        return self._ready_state("table_sessions").get("table_sessions")

    def get_reveals(self) -> Reveals | None:
        return self._ready_state("reveals").get("reveals")

    def get_table_reads(self) -> TableReads | None:
        return self._ready_state("table_reads").get("table_reads")

    def get_table_streams(self) -> TableStreams | None:
        return self._ready_state("table_streams").get("table_streams")

    def get_gm_streams(self) -> GmStreams | None:
        return self._ready_state("gm_streams").get("gm_streams")

    def routing_store[T](self, call: Callable[[], T]) -> T:
        """Apply the conversation ownership refusal to routing store failures.

        A deleted parent gets the same 403 as a failed claim. A database
        outage yields the handled 503 before route metrics and headers.
        """
        try:
            return call()
        except ConversationUnavailable:
            raise HTTPException(status_code=403, detail="not your conversation") from None
        except self._backend_errors as exc:
            self._log.warning(
                "conversation routing store unavailable (error=%s)", type(exc).__name__,
            )
            raise HTTPException(status_code=503, detail="authorization backend unavailable") from exc
