"""Behavior tests for the shared service/UI metrics contract (eiio.4)."""

from typing import Any, get_args

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from ingestion.retrieval import EmbeddingUnavailableError
from service.app import app, get_service
from service.metrics import (
    LangfuseMetricsSink,
    MetricBatch,
    NoopMetricsSink,
    PreferenceName,
    build_metrics_sink,
)
from service.models import ChatResponse, ResponsePreferences


def test_ui_web_vital_uses_the_canonical_catalog_contract():
    payload = {
        "points": [
            {
                "name": "ui.web_vital.lcp_ms",
                "kind": "numeric",
                "unit": "ms",
                "value": 1840.5,
                "labels": {
                    "environment": "production",
                    "release": "abc123",
                    "route_template": "/",
                    "browser_family": "chromium",
                },
            }
        ]
    }

    batch = MetricBatch.model_validate(payload)
    assert batch.points[0].name == "ui.web_vital.lcp_ms"

    payload["points"][0]["name"] = "ui.web_vital.prompt_text"
    with pytest.raises(ValidationError, match="unknown metric"):
        MetricBatch.model_validate(payload)


def test_service_gate_metric_accepts_a_bounded_boolean_point():
    batch = MetricBatch.model_validate(
        {
            "points": [
                {
                    "name": "service.chat.gate.answerable",
                    "kind": "boolean",
                    "unit": "boolean",
                    "value": True,
                    "labels": {
                        "environment": "production",
                        "release": "abc123",
                        "mode": "sage",
                        "route_template": "/chat",
                    },
                }
            ]
        }
    )

    assert batch.points[0].value is True


def test_preference_metrics_cover_only_the_request_settings() -> None:
    assert set(get_args(PreferenceName)) == set(ResponsePreferences.model_fields)


@pytest.mark.parametrize(("name", "labels"), [
    ("rollout_flag", {}),
    ("rollout_flag", {"rollout_flag": "private-setting"}),
    ("rollout_flag", {"rollout_flag": "media", "release": "extra"}),
    ("tool_allowlisted", {"tool_id": "private-tool"}),
    ("tool_allowlisted", {"tool_id": "npc", "rollout_flag": "media"}),
])
def test_rollout_observations_require_only_the_bounded_switch_or_tool(name, labels):
    with pytest.raises(ValidationError):
        MetricBatch.model_validate({"points": [{
            "name": f"service.workbench.{name}", "kind": "boolean", "unit": "boolean",
            "value": True, "labels": labels,
        }]})


@pytest.mark.parametrize("labels", [
    {},
    {"tool_id": "a private adventure"},
    {"tool_id": "npc", "release": "arbitrary-release"},
    {"tool_id": "npc", "invocation_id": "inv_private"},
])
def test_tool_attempt_metric_rejects_missing_or_unbounded_dimensions(labels: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        MetricBatch.model_validate({"points": [{
            "name": "service.workbench.tool_attempt_outcome", "kind": "categorical", "unit": "category",
            "value": "done", "labels": labels,
        }]})


@pytest.mark.parametrize(("labels", "value"), [
    ({}, "conflict"),
    ({"document_type": "unknown"}, "conflict"),
    ({"document_type": "npc", "field": "wants"}, "conflict"),
    ({"document_type": "npc"}, "free-form failure"),
])
def test_document_edit_metric_rejects_extra_dimensions_and_unbounded_outcomes(
    labels: dict[str, str], value: str,
) -> None:
    with pytest.raises(ValidationError):
        MetricBatch.model_validate({"points": [{
            "name": "service.workbench.document_edit_outcome", "kind": "categorical", "unit": "category",
            "value": value, "labels": labels,
        }]})


@pytest.mark.parametrize("labels", [
    {"mode": "gm"},
    {"preference_name": "tone"},
    {"mode": "gm", "preference_name": "private text"},
    {"mode": "gm", "preference_name": "tone", "value": "warm"},
    {"mode": "gm", "preference_name": "tone", "release": "sample"},
])
def test_preference_metric_rejects_incomplete_or_unbounded_labels(labels: dict[str, str]) -> None:
    with pytest.raises(ValidationError):
        MetricBatch.model_validate({"points": [{
            "name": "service.memory.preference_custom", "kind": "boolean", "unit": "boolean",
            "value": True, "labels": labels,
        }]})


def test_error_category_rejects_unbounded_values():
    payload = {
        "points": [
            {
                "name": "service.chat.error_category",
                "kind": "categorical",
                "unit": "category",
                "value": "dependency",
                "labels": {"route_template": "/chat"},
            }
        ]
    }

    batch = MetricBatch.model_validate(payload)
    assert batch.points[0].value == "dependency"

    payload["points"][0]["value"] = "database"
    with pytest.raises(ValidationError, match="unsupported category"):
        MetricBatch.model_validate(payload)


def test_catalog_covers_the_standard_service_and_ui_metrics():
    points = [
        {"name": "service.chat.duration_ms", "kind": "numeric", "unit": "ms", "value": 12.0},
        {"name": "service.chat.gate.answerable", "kind": "boolean", "unit": "boolean", "value": True},
        {"name": "service.chat.error", "kind": "boolean", "unit": "boolean", "value": False},
        {
            "name": "service.chat.error_category",
            "kind": "categorical",
            "unit": "category",
            "value": "handler",
        },
        {"name": "ui.web_vital.ttfb_ms", "kind": "numeric", "unit": "ms", "value": 1.0},
        {"name": "ui.web_vital.fcp_ms", "kind": "numeric", "unit": "ms", "value": 2.0},
        {"name": "ui.web_vital.lcp_ms", "kind": "numeric", "unit": "ms", "value": 3.0},
        {"name": "ui.web_vital.cls", "kind": "numeric", "unit": "ratio", "value": 0.01},
        {
            "name": "ui.interaction.chat_round_trip_ms",
            "kind": "numeric",
            "unit": "ms",
            "value": 4.0,
        },
        {
            "name": "ui.interaction.chat_outcome",
            "kind": "categorical",
            "unit": "category",
            "value": "success",
        },
        {"name": "ui.client.error_count", "kind": "numeric", "unit": "count", "value": 1},
    ]

    assert len(MetricBatch.model_validate({"points": points}).points) == len(points)


def test_throttled_is_an_accepted_chat_outcome():
    """The cost guard's own outcome (x5bz.3). This category list is duplicated in
    `ui/src/metrics/metrics.ts`, and TypeScript cannot see across the boundary:
    the UI would happily send a value this side rejects, and the only symptom
    would be throttle events quietly missing from the metrics — the one place an
    operator would look to see whether the limit is biting."""
    point = {
        "name": "ui.interaction.chat_outcome",
        "kind": "categorical",
        "unit": "category",
        "value": "throttled",
    }
    assert MetricBatch.model_validate({"points": [point]}).points[0].value == "throttled"


def test_conversation_mismatch_is_an_accepted_chat_outcome():
    """The routing strategy 409 (b8o.2, D4) is likewise duplicated in
    ui/src/metrics/metrics.ts and ui/src/useChat.ts's local settle() type —
    same cross-boundary trap as throttled above."""
    point = {
        "name": "ui.interaction.chat_outcome",
        "kind": "categorical",
        "unit": "category",
        "value": "conversation_mismatch",
    }
    assert MetricBatch.model_validate({"points": [point]}).points[0].value == "conversation_mismatch"


def test_an_unknown_chat_outcome_is_still_rejected():
    """The allow-list has to stay an allow-list — widening it for `throttled`
    must not have turned it into "any string"."""
    point = {
        "name": "ui.interaction.chat_outcome",
        "kind": "categorical",
        "unit": "category",
        "value": "banana",
    }
    with pytest.raises(ValidationError):
        MetricBatch.model_validate({"points": [point]})


def test_payload_rejects_extra_private_non_finite_and_oversized_input():
    point = {
        "name": "ui.web_vital.cls",
        "kind": "numeric",
        "unit": "ratio",
        "value": 0.01,
        "labels": {"environment": "production"},
    }

    with pytest.raises(ValidationError):
        MetricBatch.model_validate({"points": [point], "prompt": "private"})

    private_label = {**point, "labels": {"conversation_id": "private"}}
    with pytest.raises(ValidationError):
        MetricBatch.model_validate({"points": [private_label]})

    unrelated_label = {**point, "labels": {"document_type": "npc"}}
    with pytest.raises(ValidationError, match="unsupported labels"):
        MetricBatch.model_validate({"points": [unrelated_label]})

    non_finite = {**point, "value": float("inf")}
    with pytest.raises(ValidationError):
        MetricBatch.model_validate({"points": [non_finite]})

    with pytest.raises(ValidationError):
        MetricBatch.model_validate({"points": [point] * 51})


class _RecordingSink:
    def __init__(self) -> None:
        self.points: list[Any] = []

    def record(self, point) -> None:
        self.points.append(point)


def test_ui_metrics_endpoint_records_a_valid_batch():
    sink = _RecordingSink()
    app.state.metrics_sink = sink
    try:
        response = TestClient(app).post(
            "/metrics/ui",
            json={
                "points": [
                    {
                        "name": "ui.web_vital.lcp_ms",
                        "kind": "numeric",
                        "unit": "ms",
                        "value": 1840.5,
                        "labels": {"browser_family": "chromium"},
                    }
                ]
            },
        )
    finally:
        del app.state.metrics_sink

    assert response.status_code == 202
    assert response.json() == {"accepted": 1}
    assert sink.points[0].name == "ui.web_vital.lcp_ms"


def test_document_export_metric_records_only_variant_and_document_type(monkeypatch):
    variants = ("gm_markdown", "gm_json", "player_markdown", "gm_print", "player_print")
    points = [
        {"name": "ui.workbench.document_export_requested", "kind": "categorical", "unit": "category",
         "value": variant, "labels": {"document_type": "handout"}}
        for variant in variants
    ]
    sink = _RecordingSink()
    monkeypatch.setattr(app.state, "metrics_sink", sink, raising=False)
    response = TestClient(app).post("/metrics/ui", json={"points": points})
    assert response.status_code == 202
    assert response.json() == {"accepted": len(variants)}
    assert [point.model_dump(mode="json", exclude_none=True) for point in sink.points] == points


@pytest.mark.parametrize("change", [
    {"value": "PRIVATE_EXPORT_CANARY"},
    {"labels": {}},
    {"labels": {"document_type": "PRIVATE_EXPORT_CANARY"}},
    {"labels": {"document_type": "npc", "filename": "PRIVATE_EXPORT_CANARY"}},
    {"labels": {"document_type": "npc", "release": "PRIVATE_EXPORT_CANARY"}},
    {"labels": {"document_type": "npc", "release": None}},
    {"labels": {"document_type": "npc", "mode": "gm"}},
])
def test_document_export_metric_refuses_unbounded_or_unrelated_data(change, monkeypatch):
    sink = _RecordingSink()
    monkeypatch.setattr(app.state, "metrics_sink", sink, raising=False)
    point = {"name": "ui.workbench.document_export_requested", "kind": "categorical", "unit": "category",
             "value": "gm_print", "labels": {"document_type": "npc"}}
    refused = TestClient(app).post("/metrics/ui", json={"points": [{**point, **change}]})
    assert refused.status_code == 422
    assert "PRIVATE_EXPORT_CANARY" not in refused.text
    assert sink.points == []


def test_ui_metrics_endpoint_rejects_service_metric_names():
    response = TestClient(app).post(
        "/metrics/ui",
        json={
            "points": [
                {
                    "name": "service.chat.error",
                    "kind": "boolean",
                    "unit": "boolean",
                    "value": True,
                }
            ]
        },
    )

    assert response.status_code == 422


class _RaisingSink:
    def record(self, point) -> None:
        raise RuntimeError("private-telemetry-response")


def test_ui_metrics_endpoint_fails_open_when_storage_is_unavailable(caplog):
    app.state.metrics_sink = _RaisingSink()
    try:
        response = TestClient(app).post(
            "/metrics/ui",
            json={
                "points": [
                    {
                        "name": "ui.client.error_count",
                        "kind": "numeric",
                        "unit": "count",
                        "value": 1.0,
                    },
                    {
                        "name": "ui.workbench.document_export_requested",
                        "kind": "categorical",
                        "unit": "category",
                        "value": "player_print",
                        "labels": {"document_type": "handout"},
                    },
                ]
            },
        )
    finally:
        del app.state.metrics_sink

    assert response.status_code == 202
    assert response.json() == {"accepted": 2}
    assert "metric recording failed" in caplog.text
    assert "private-telemetry-response" not in caplog.text


class _FakeObservation:
    id = "observation-1"
    trace_id = "trace-1"

    def end(self) -> None:
        return None


class _FakeLangfuse:
    def __init__(self) -> None:
        self.scores: list[Any] = []

    def start_observation(self, **kwargs):
        return _FakeObservation()

    def create_score(self, **kwargs) -> None:
        self.scores.append(kwargs)


def test_langfuse_sink_preserves_numeric_boolean_and_categorical_types():
    client = _FakeLangfuse()
    sink = LangfuseMetricsSink(client)
    batch = MetricBatch.model_validate(
        {
            "points": [
                {
                    "name": "ui.web_vital.lcp_ms",
                    "kind": "numeric",
                    "unit": "ms",
                    "value": 1200.0,
                },
                {
                    "name": "service.chat.error",
                    "kind": "boolean",
                    "unit": "boolean",
                    "value": False,
                },
                {
                    "name": "service.chat.error_category",
                    "kind": "categorical",
                    "unit": "category",
                    "value": "handler",
                },
            ]
        }
    )

    for point in batch.points:
        sink.record(point)

    assert [(score["name"], score["data_type"]) for score in client.scores] == [
        ("ui.web_vital.lcp_ms", "NUMERIC"),
        ("service.chat.error", "BOOLEAN"),
        ("service.chat.error_category", "CATEGORICAL"),
    ]
    assert client.scores[1]["value"] is False


def test_metrics_sink_is_offline_by_default():
    def unexpected_client():
        raise AssertionError("disabled telemetry must not construct a client")

    assert isinstance(
        build_metrics_sink(enabled=False, client_factory=unexpected_client),
        NoopMetricsSink,
    )


def test_metrics_sink_degrades_when_enabled_storage_cannot_start(caplog):
    def unavailable_client():
        raise RuntimeError("private-client-credentials")

    sink = build_metrics_sink(enabled=True, client_factory=unavailable_client)

    assert isinstance(sink, NoopMetricsSink)
    assert "serving without metrics" in caplog.text
    assert "private-client-credentials" not in caplog.text


def test_metrics_configuration_failure_still_serves_without_metrics(monkeypatch, caplog):
    def unavailable():
        raise RuntimeError("private-configuration")

    monkeypatch.setattr("service.tracing.tracing_enabled", unavailable)
    assert isinstance(build_metrics_sink(), NoopMetricsSink)
    assert "serving without metrics" in caplog.text
    assert "private-configuration" not in caplog.text


class _AnsweringService:
    def answer(self, prompt, **kwargs):
        return ChatResponse(
            answer="A grounded answer.",
            sources=[],
            answerable=True,
            mode=kwargs["mode"],
            conversation_id=kwargs["conversation_id"],
        )


class _RaisingService:
    def __init__(self, error):
        self._error = error

    def answer(self, prompt, **kwargs):
        raise self._error


def test_chat_success_records_duration_error_and_gate_metrics():
    sink = _RecordingSink()
    app.state.metrics_sink = sink
    app.dependency_overrides[get_service] = _AnsweringService
    try:
        response = TestClient(app).post(
            "/chat",
            json={"prompt": "What is a basilisk?", "mode": "rules"},
        )
    finally:
        app.dependency_overrides.clear()
        del app.state.metrics_sink

    assert response.status_code == 200
    points = {point.name: point for point in sink.points}
    assert points["service.chat.duration_ms"].value >= 0
    assert points["service.chat.error"].value is False
    assert points["service.chat.gate.answerable"].value is True
    assert points["service.chat.gate.answerable"].labels.mode == "rules"


def test_chat_succeeds_when_metrics_storage_fails():
    app.state.metrics_sink = _RaisingSink()
    app.dependency_overrides[get_service] = _AnsweringService
    try:
        response = TestClient(app).post(
            "/chat",
            json={"prompt": "What is a basilisk?"},
        )
    finally:
        app.dependency_overrides.clear()
        del app.state.metrics_sink

    assert response.status_code == 200
    assert response.json()["answerable"] is True


def test_chat_dependency_failure_records_one_bounded_handler_error(monkeypatch):
    sink = _RecordingSink()

    def fail():
        raise RuntimeError("synthetic dependency failure")

    monkeypatch.setattr(app.state, "metrics_sink", sink, raising=False)
    monkeypatch.setitem(app.dependency_overrides, get_service, fail)
    response = TestClient(app).post("/chat", json={"prompt": "question"})
    assert response.status_code == 500 and response.json() == {"detail": "internal error"}
    assert [point.name for point in sink.points] == [
        "service.chat.duration_ms", "service.chat.error", "service.chat.error_category",
    ]
    assert sink.points[0].value >= 0 and sink.points[1].value is True and sink.points[2].value == "handler"


@pytest.mark.parametrize(
    ("payload", "service", "status_code", "category"),
    [
        ({}, _AnsweringService(), 422, "validation"),
        (
            {"prompt": "question"},
            _RaisingService(EmbeddingUnavailableError("not configured")),
            503,
            "dependency",
        ),
        (
            {"prompt": "question"},
            _RaisingService(RuntimeError("retrieval unavailable")),
            500,
            "handler",
        ),
    ],
)
def test_chat_failures_record_bounded_error_categories(
    payload, service, status_code, category
):
    sink = _RecordingSink()
    app.state.metrics_sink = sink
    app.dependency_overrides[get_service] = lambda: service
    try:
        response = TestClient(app, raise_server_exceptions=False).post(
            "/chat",
            json=payload,
        )
    finally:
        app.dependency_overrides.clear()
        del app.state.metrics_sink

    assert response.status_code == status_code
    points = {point.name: point for point in sink.points}
    assert points["service.chat.duration_ms"].value >= 0
    assert points["service.chat.error"].value is True
    assert points["service.chat.error_category"].value == category
