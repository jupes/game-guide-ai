"""Health, the public model catalog, and HTTP metrics for the API."""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

from fastapi import Depends, HTTPException, Request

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
from .model_catalog import AUTO_PUBLIC_ENTRY, enabled_profiles, public_model_entry


def health_payload(state: Mapping[str, Any]) -> dict[str, object]:
    # Compose probes status and readiness. The migration field reports a
    # state such as current, ahead, unavailable, failed, or unchecked.
    status: dict[str, object] = {
        "status": "ok",
        "ready": "rag" in state,
        "migrations": str(state.get("migrations", "unchecked")),
    }
    streams = state.get("table_streams")
    if streams is not None:
        gm = state.get("gm_streams")
        status["realtime"] = streams.health(gm_count=gm.stream_count if gm is not None else None)
    return status


def get_models() -> dict[str, object]:
    """Server-owned model catalog (agent-forge-harness-b8o.1, Checkpoint 1),
    as the client may know it: public ids and tier labels only (D-9, au3).
    Never an alias, model or provider name, secret name, base URL, or the
    exact provider model/snapshot string — see model_catalog.PUBLIC_MODELS."""
    return {
        "default": "auto",
        "models": [dict(AUTO_PUBLIC_ENTRY), *(public_model_entry(p) for p in enabled_profiles())],
    }


async def get_metrics_sink(request: Request) -> MetricsSink:
    # A sync dependency hands this Request, including its parsed body, to a worker thread.
    # This app-state lookup needs no worker and can release the request on the event loop.
    return getattr(request.app.state, "metrics_sink", NoopMetricsSink())


def record_ui_metrics(
    batch: MetricBatch,
    sink: MetricsSink = Depends(get_metrics_sink),
) -> dict[str, int]:
    if any(not point.name.startswith("ui.") for point in batch.points):
        raise HTTPException(status_code=422, detail="only UI metrics are accepted")
    for point in batch.points:
        record_safely(sink, point)
    return {"accepted": len(batch.points)}


def _chat_error_category(status_code: int) -> str:
    if status_code == 422:
        return "validation"
    if status_code in {502, 503}:
        return "dependency"
    if status_code >= 500:
        return "handler"
    return "unknown"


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
