"""Request-local tracing policy for the private graph and local answer evaluation."""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

logger = logging.getLogger(__name__)

_TRUTHY = {"1", "true", "yes", "on"}
_local_eval = ContextVar("local_answer_evaluation", default=False)


def tracing_enabled() -> bool:
    """True when RAG_TRACING is set to a truthy value (off by default)."""
    return os.environ.get("RAG_TRACING", "").strip().lower() in _TRUTHY


@contextmanager
def local_evaluation_tracing(*, has_score_client: bool) -> Iterator[None]:
    """Mark only the local evaluator's answer call as eligible for content tracing."""
    token = _local_eval.set(has_score_client)
    try:
        yield
    finally:
        _local_eval.reset(token)


@contextmanager
def private_model_tracing() -> Iterator[None]:
    """Detach inherited SDK recorders while preserving turn metering and other contexts."""
    from langchain_core.globals import get_debug
    from langchain_core.runnables.config import var_child_runnable_config
    from langchain_core.tracers.context import run_collector_var, tracing_v2_callback_var
    from langsmith import tracing_context

    # LangChain adds a console callback to every run in process-wide debug mode.
    # It cannot be disabled inside a single request without affecting other callers.
    if get_debug():
        message = "Disable LangChain process-wide debug with set_debug(False) before model calls."
        logger.error(message)
        raise RuntimeError(message)

    with tracing_context(enabled=False, parent=False):
        callbacks = var_child_runnable_config.set(None)
        tracer = tracing_v2_callback_var.set(None)
        collector = run_collector_var.set(None)
        try:
            yield
        finally:
            run_collector_var.reset(collector)
            tracing_v2_callback_var.reset(tracer)
            var_child_runnable_config.reset(callbacks)


_VERSION_CACHE: str | None = None


def service_version() -> str:
    """Version tag for traces: SERVICE_VERSION env if set (e.g. baked into the
    image), else the short git SHA, else 'unknown'. The git lookup is cached —
    build_trace_config calls this per request when tracing is on, and spawning
    a subprocess per /chat (that always fails inside the git-less container)
    is pure overhead. The env var is re-read each call so tests can override it."""
    env = os.environ.get("SERVICE_VERSION")
    if env:
        return env
    global _VERSION_CACHE
    if _VERSION_CACHE is None:
        try:
            _VERSION_CACHE = subprocess.check_output(
                ["git", "rev-parse", "--short", "HEAD"],
                text=True, stderr=subprocess.DEVNULL,
            ).strip() or "unknown"
        except Exception:
            _VERSION_CACHE = "unknown"
    return _VERSION_CACHE


def trace_metadata(*, model: str, mode: str, version: str | None = None) -> dict[str, Any]:
    """Per-request trace metadata: lets the Langfuse dashboard filter by model +
    service_version + mode (the epic's core comparison axes)."""
    version = version or service_version()
    return {
        "langfuse_tags": ["game-guide-ai", f"mode:{mode}"],
        "model": model,
        "service_version": version,
        "mode": mode,
    }


def build_trace_config(*, model: str, mode: str, version: str | None = None) -> dict[str, Any]:
    """Attach a content-bearing callback only for explicitly opted-in local evaluation."""
    if (not _local_eval.get() or "K_SERVICE" in os.environ or not tracing_enabled()
            or os.environ.get("RAG_TRACE_FULL_CONTENT", "").strip().lower() not in _TRUTHY):
        return {}
    config: dict[str, Any] = {"metadata": trace_metadata(model=model, mode=mode, version=version)}
    try:
        from langfuse.langchain import CallbackHandler

        config["callbacks"] = [CallbackHandler()]
    except Exception:
        logger.warning("Local evaluation content tracing is unavailable.")
    return config
