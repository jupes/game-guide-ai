"""Canonical, privacy-bounded metric payloads shared by service and UI."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Annotated, Any, Literal, Protocol, get_args

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    FiniteFloat,
    StrictBool,
    model_validator,
)

from .workbench_contracts import AssetFailure, DocumentTypeId, ToolId

if TYPE_CHECKING:
    from .audit_log import AuditAction
    from .models import ChatMode, ResponsePreferences
    from .tool_invocations import ToolSettings

MediaAudience = Literal["gm", "table"]
MediaKind = Literal["image", "audio"]
PreferenceName = Literal["verbosity", "rules_citations", "stat_block_format", "tone"]
RolloutFlag = Literal["ai_edits", "media", "table_streams", "audio_cues", "image_generation"]

log = logging.getLogger(__name__)


class MetricLabels(BaseModel):
    """Low-cardinality labels only; unknown fields are rejected as potential PII."""

    model_config = ConfigDict(extra="forbid", strict=True)

    environment: Literal["local", "test", "ci", "staging", "production"] | None = None
    release: str | None = Field(default=None, min_length=1, max_length=64, pattern=r"^[\w.-]+$")
    mode: Literal["sage", "spell", "rules", "gm"] | None = None
    route_template: Literal["/", "/chat", "/metrics/ui"] | None = None
    browser_family: Literal["chromium", "firefox", "webkit", "other"] | None = None
    document_type: Annotated[DocumentTypeId, Field(strict=False)] | None = None
    tool_id: Annotated[ToolId, Field(strict=False)] | None = None
    rollout_flag: RolloutFlag | None = None
    media_audience: MediaAudience | None = None
    media_kind: MediaKind | None = None
    preference_name: PreferenceName | None = None


_SERVICE_LABELS = frozenset({"environment", "release", "mode", "route_template"})
_UI_LABELS = frozenset(
    {"environment", "release", "route_template", "browser_family"}
)
_UI_INTERACTION_LABELS = _UI_LABELS | {"mode"}
_DOCUMENT_TYPE_LABEL = frozenset({"document_type"})
_TOOL_ID_LABEL = frozenset({"tool_id"})
_ROLLOUT_FLAG_LABEL = frozenset({"rollout_flag"})
_MEDIA_LABELS = frozenset({"media_audience", "media_kind"})
_PREFERENCE_LABELS = frozenset({"mode", "preference_name"})
DocumentVersionAction = Literal["fields_saved", "field_conflict", "version_restored", "version_sealed"]
DocumentEditOutcome = Literal["changed", "no_change", "conflict", "cancelled", "failed"]
StreamAction = Literal["table.opened", "table.reconnect", "gm.opened", "gm.reconnect"]
StreamListenerState = Literal["listening", "unavailable"]
AudioCommandAction = Literal["enable", "disable", "play", "stop"]
ToolAttemptOutcome = Literal["done", "failed", "cancelled", "schema_refused"]
_TABLE_TRANSITIONS = frozenset({
    "session.started", "session.ended", "session.expired", "session.rotated",
    "reveal.displayed", "reveal.updated", "reveal.stopped",
})

_CATALOG = {
    "service.chat.duration_ms": {
        "kind": "numeric",
        "unit": "ms",
        "labels": _SERVICE_LABELS,
    },
    "ui.web_vital.lcp_ms": {
        "kind": "numeric",
        "unit": "ms",
        "labels": _UI_LABELS,
    },
    "service.chat.gate.answerable": {
        "kind": "boolean",
        "unit": "boolean",
        "labels": _SERVICE_LABELS,
    },
    "service.memory.preference_custom": {
        "kind": "boolean",
        "unit": "boolean",
        "labels": _PREFERENCE_LABELS,
        "required_labels": _PREFERENCE_LABELS,
    },
    "service.chat.error": {
        "kind": "boolean",
        "unit": "boolean",
        "labels": _SERVICE_LABELS,
    },
    "service.chat.error_category": {
        "kind": "categorical",
        "unit": "category",
        "labels": _SERVICE_LABELS,
        "categories": frozenset({"validation", "dependency", "handler", "unknown"}),
    },
    "ui.web_vital.ttfb_ms": {"kind": "numeric", "unit": "ms", "labels": _UI_LABELS},
    "ui.web_vital.fcp_ms": {"kind": "numeric", "unit": "ms", "labels": _UI_LABELS},
    "ui.web_vital.cls": {"kind": "numeric", "unit": "ratio", "labels": _UI_LABELS},
    "ui.interaction.chat_round_trip_ms": {
        "kind": "numeric",
        "unit": "ms",
        "labels": _UI_INTERACTION_LABELS,
    },
    "ui.interaction.chat_outcome": {
        "kind": "categorical",
        "unit": "category",
        "labels": _UI_INTERACTION_LABELS,
        # "throttled" (x5bz.3) is separate from http_error on purpose: it is the
        # cost guard working, not the service failing, and this metric is where
        # an operator sees the limit actually biting. "conversation_mismatch"
        # (b8o.2, D4/409) is likewise its own category: a routing contract
        # being enforced, not a service failure. Mirrored in
        # ui/src/metrics/metrics.ts and ui/src/useChat.ts's local settle()
        # type — a value missing here is rejected, so all three have to move
        # together.
        "categories": frozenset(
            {"success", "http_error", "network_error", "aborted", "throttled", "conversation_mismatch"}
        ),
    },
    "ui.client.error_count": {
        "kind": "numeric",
        "unit": "count",
        "labels": _UI_LABELS,
    },
    "ui.workbench.document_export_requested": {
        "kind": "categorical",
        "unit": "category",
        "labels": _DOCUMENT_TYPE_LABEL,
        "required_labels": _DOCUMENT_TYPE_LABEL,
        "categories": frozenset({"gm_markdown", "gm_json", "player_markdown", "gm_print", "player_print"}),
    },
    "service.workbench.document_version_action": {
        "kind": "categorical",
        "unit": "category",
        "labels": _DOCUMENT_TYPE_LABEL,
        "required_labels": _DOCUMENT_TYPE_LABEL,
        "categories": frozenset(get_args(DocumentVersionAction)),
    },
    "service.workbench.document_edit_outcome": {
        "kind": "categorical",
        "unit": "category",
        "labels": _DOCUMENT_TYPE_LABEL,
        "required_labels": _DOCUMENT_TYPE_LABEL,
        "categories": frozenset(get_args(DocumentEditOutcome)),
    },
    "service.workbench.tool_attempt_outcome": {
        "kind": "categorical",
        "unit": "category",
        "labels": _TOOL_ID_LABEL,
        "required_labels": _TOOL_ID_LABEL,
        "categories": frozenset(get_args(ToolAttemptOutcome)),
    },
    "service.workbench.tool_attempt_duration_ms": {
        "kind": "numeric",
        "unit": "ms",
        "labels": _TOOL_ID_LABEL,
        "required_labels": _TOOL_ID_LABEL,
    },
    "service.workbench.rollout_flag": {
        "kind": "boolean",
        "unit": "boolean",
        "labels": _ROLLOUT_FLAG_LABEL,
        "required_labels": _ROLLOUT_FLAG_LABEL,
    },
    "service.workbench.tool_allowlisted": {
        "kind": "boolean",
        "unit": "boolean",
        "labels": _TOOL_ID_LABEL,
        "required_labels": _TOOL_ID_LABEL,
    },
    "service.workbench.table_transition": {
        "kind": "categorical",
        "unit": "category",
        "labels": frozenset(),
        "required_labels": frozenset(),
        "categories": _TABLE_TRANSITIONS,
    },
    "service.workbench.stream_action": {
        "kind": "categorical",
        "unit": "category",
        "labels": frozenset(),
        "required_labels": frozenset(),
        "categories": frozenset(get_args(StreamAction)),
    },
    "service.workbench.stream_listener_state": {
        "kind": "categorical",
        "unit": "category",
        "labels": frozenset(),
        "categories": frozenset(get_args(StreamListenerState)),
    },
    "service.workbench.audio_command": {
        "kind": "categorical",
        "unit": "category",
        "labels": frozenset(),
        "required_labels": frozenset(),
        "categories": frozenset(get_args(AudioCommandAction)),
    },
    "service.workbench.audio_listener_count": {
        "kind": "numeric",
        "unit": "count",
        "labels": frozenset(),
        "required_labels": frozenset(),
    },
    "service.workbench.media_egress_bytes": {
        "kind": "numeric",
        "unit": "bytes",
        "labels": _MEDIA_LABELS,
        "required_labels": _MEDIA_LABELS,
    },
    "service.workbench.asset_processing_outcome": {
        "kind": "categorical",
        "unit": "category",
        "labels": frozenset(),
        "categories": frozenset({"ready", *(failure.value for failure in AssetFailure)}),
    },
}


def _validate_catalog_contract(
    *,
    name: str,
    kind: str,
    unit: str,
    labels: MetricLabels,
    category: str | None = None,
) -> None:
    # Fixed messages: /metrics/ui answers each one to anyone (agent-forge-harness-fhq9).
    definition = _CATALOG.get(name)
    if definition is None:
        raise ValueError("unknown metric")
    if kind != definition["kind"] or unit != definition["unit"]:
        raise ValueError("metric kind/unit mismatch")
    supplied_labels = set(labels.model_dump(exclude_none=True))
    required_labels = definition.get("required_labels")
    # A point with required dimensions carries an exact label contract, including which keys can be present.
    label_keys = labels.model_fields_set if required_labels is not None else supplied_labels
    if not label_keys.issubset(definition["labels"]):
        raise ValueError("unsupported labels for metric")
    if required_labels is not None and not supplied_labels.issuperset(required_labels):
        raise ValueError("missing labels for metric")
    if category is not None and category not in definition["categories"]:
        raise ValueError("unsupported category for metric")


class NumericMetricPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)

    name: str
    kind: Literal["numeric"]
    unit: Literal["ms", "ratio", "count", "bytes"]
    value: FiniteFloat = Field(ge=0)
    labels: MetricLabels = Field(default_factory=MetricLabels)

    @model_validator(mode="after")
    def validate_catalog_contract(self) -> NumericMetricPoint:
        _validate_catalog_contract(
            name=self.name, kind=self.kind, unit=self.unit, labels=self.labels
        )
        return self


class BooleanMetricPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str
    kind: Literal["boolean"]
    unit: Literal["boolean"]
    value: StrictBool
    labels: MetricLabels = Field(default_factory=MetricLabels)

    @model_validator(mode="after")
    def validate_catalog_contract(self) -> BooleanMetricPoint:
        _validate_catalog_contract(
            name=self.name, kind=self.kind, unit=self.unit, labels=self.labels
        )
        return self


class CategoricalMetricPoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    name: str
    kind: Literal["categorical"]
    unit: Literal["category"]
    value: str = Field(min_length=1, max_length=32)
    labels: MetricLabels = Field(default_factory=MetricLabels)

    @model_validator(mode="after")
    def validate_catalog_contract(self) -> CategoricalMetricPoint:
        _validate_catalog_contract(
            name=self.name,
            kind=self.kind,
            unit=self.unit,
            labels=self.labels,
            category=self.value,
        )
        return self


MetricPoint = Annotated[
    NumericMetricPoint | BooleanMetricPoint | CategoricalMetricPoint,
    Field(discriminator="kind"),
]


class MetricBatch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    points: list[MetricPoint] = Field(min_length=1, max_length=50)


class MetricsSink(Protocol):
    def record(self, point: MetricPoint) -> None: ...


class NoopMetricsSink:
    def record(self, point: MetricPoint) -> None:
        return None


class LangfuseMetricsSink:
    """Persist validated points as typed Langfuse v3 scores."""

    _DATA_TYPES = {
        "numeric": "NUMERIC",
        "boolean": "BOOLEAN",
        "categorical": "CATEGORICAL",
    }

    def __init__(self, client: Any) -> None:
        self._client = client

    def record(self, point: MetricPoint) -> None:
        labels = point.labels.model_dump(mode="json", exclude_none=True)
        observation = self._client.start_observation(
            name=f"metric:{point.name}",
            as_type="span",
            metadata={"metric_name": point.name, "unit": point.unit, **labels},
        )
        value: float | str | bool
        if point.kind == "numeric":
            value = float(point.value)
        elif point.kind == "boolean":
            value = point.value
        else:
            value = point.value
        try:
            self._client.create_score(
                name=point.name,
                value=value,
                data_type=self._DATA_TYPES[point.kind],
                trace_id=observation.trace_id,
                observation_id=observation.id,
                metadata={"unit": point.unit, **labels},
            )
        finally:
            observation.end()


def build_metrics_sink(
    *,
    enabled: bool | None = None,
    client_factory: Callable[[], Any] | None = None,
) -> MetricsSink:
    """Build the runtime sink, reusing the service's opt-in tracing switch."""
    try:
        if enabled is None:
            from .tracing import tracing_enabled

            enabled = tracing_enabled()
        if not enabled:
            return NoopMetricsSink()

        if client_factory is None:
            from langfuse import get_client

            client_factory = get_client
        return LangfuseMetricsSink(client_factory())
    except Exception:
        log.warning("metrics initialization failed; serving without metrics")
        return NoopMetricsSink()


def record_safely(sink: MetricsSink, point: MetricPoint) -> None:
    """Telemetry is best-effort and must never escape into a product request."""
    try:
        sink.record(point)
    except Exception:
        log.warning("metric recording failed (name=%s)", point.name)


def record_response_preferences(sink: MetricsSink, mode: ChatMode, preferences: ResponsePreferences) -> None:
    """Count a custom choice by setting and mode without emitting the selected value."""
    for name in get_args(PreferenceName):
        if getattr(preferences, name) != "default":
            record_safely(sink, BooleanMetricPoint(
                name="service.memory.preference_custom", kind="boolean", unit="boolean", value=True,
                labels=MetricLabels(mode=mode.value, preference_name=name),
            ))


def record_document_version_action(
    sink: MetricsSink, document_type: DocumentTypeId, action: DocumentVersionAction,
) -> None:
    record_safely(sink, CategoricalMetricPoint(
        name="service.workbench.document_version_action", kind="categorical", unit="category",
        value=action, labels=MetricLabels(document_type=document_type),
    ))


def record_workbench_rollout(
    sink: MetricsSink, settings: ToolSettings, *, ai_edits: bool, media: bool, table_streams: bool,
) -> None:
    flags: dict[RolloutFlag, bool] = {
        "ai_edits": ai_edits,
        "media": media,
        "table_streams": table_streams,
        "audio_cues": "audio_cues" in settings.capabilities,
        "image_generation": "image_generation" in settings.capabilities,
    }
    for flag, enabled in flags.items():
        record_safely(sink, BooleanMetricPoint(
            name="service.workbench.rollout_flag", kind="boolean", unit="boolean",
            value=enabled, labels=MetricLabels(rollout_flag=flag),
        ))
    for tool_id in ToolId:
        record_safely(sink, BooleanMetricPoint(
            name="service.workbench.tool_allowlisted", kind="boolean", unit="boolean",
            value=tool_id in settings.enabled_tools, labels=MetricLabels(tool_id=tool_id),
        ))


def record_document_edit_outcome(
    sink: MetricsSink, document_type: DocumentTypeId, outcome: DocumentEditOutcome,
) -> None:
    record_safely(sink, CategoricalMetricPoint(
        name="service.workbench.document_edit_outcome", kind="categorical", unit="category",
        value=outcome, labels=MetricLabels(document_type=document_type),
    ))


def record_tool_attempt(
    sink: MetricsSink, tool_id: ToolId, outcome: ToolAttemptOutcome, execution_ms: float,
) -> None:
    labels = MetricLabels(tool_id=tool_id)
    record_safely(sink, CategoricalMetricPoint(
        name="service.workbench.tool_attempt_outcome", kind="categorical", unit="category",
        value=outcome, labels=labels,
    ))
    record_safely(sink, NumericMetricPoint(
        name="service.workbench.tool_attempt_duration_ms", kind="numeric", unit="ms",
        value=execution_ms, labels=labels,
    ))


def record_table_transition(sink: MetricsSink, action: AuditAction) -> None:
    record_safely(sink, CategoricalMetricPoint(
        name="service.workbench.table_transition", kind="categorical", unit="category", value=action.value,
    ))


def record_stream_action(sink: MetricsSink, action: StreamAction) -> None:
    record_safely(sink, CategoricalMetricPoint(
        name="service.workbench.stream_action", kind="categorical", unit="category", value=action,
    ))


def record_stream_listener_state(sink: MetricsSink, state: StreamListenerState) -> None:
    record_safely(sink, CategoricalMetricPoint(
        name="service.workbench.stream_listener_state", kind="categorical", unit="category", value=state,
    ))


def record_audio_command(sink: MetricsSink, action: AudioCommandAction) -> None:
    record_safely(sink, CategoricalMetricPoint(
        name="service.workbench.audio_command", kind="categorical", unit="category", value=action,
    ))


def record_media_bytes(sink: MetricsSink, audience: MediaAudience, media_kind: MediaKind, size: int) -> None:
    record_safely(sink, NumericMetricPoint(
        name="service.workbench.media_egress_bytes", kind="numeric", unit="bytes", value=size,
        labels=MetricLabels(media_audience=audience, media_kind=media_kind),
    ))


def record_asset_processing(sink: MetricsSink, failure: AssetFailure | None) -> None:
    record_safely(sink, CategoricalMetricPoint(
        name="service.workbench.asset_processing_outcome", kind="categorical", unit="category",
        value="ready" if failure is None else failure.value,
    ))
