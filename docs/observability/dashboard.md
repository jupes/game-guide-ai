# Quality/cost dashboard (Phase 4 / ziw.5)

Runtime service/UI names, labels, privacy rules, and storage semantics are defined in
[`metrics-standard.md`](metrics-standard.md). Dashboard widgets and scriptable summaries must use
that catalog unchanged.

Surfaces runtime health plus the quality + cost/latency trends captured in Phases 1-3 (traces tagged
`model`/`service_version`/`mode`, latency/tokens/cost, `ragas_*` scores, the comparison
dataset). Two ways to read it: the **Langfuse
dashboard** (trends over time, in the UI) and a **scriptable summary** (`ingestion/metrics_summary.py`,
reproducible / CI-able).

## Scriptable summary (`metrics_summary.py`)

```bash
# live: model cost/latency/tokens plus timestamped runtime score series
python ingestion/metrics_summary.py --since 30d

# offline: quality by model from a comparison run (no Langfuse)
python ingestion/metrics_summary.py --from-results ingestion/compare_results.json

# offline: the same runtime-series formatter against the committed fixture
python ingestion/metrics_summary.py \
  --from-runtime-metrics ingestion/runtime_metrics.sample.json
```

Example (live): `gpt-4o-mini` cost $0.0011 / p95 1963ms vs `llama3.2:latest` free / p95 28903ms — the
fast-and-cheap-API vs free-but-slow-local tradeoff at a glance. Writes `ingestion/metrics_summary.json`.
The runtime fixture path writes the same JSON envelope with `source` and timestamped `series`, so
the dashboard contract is reproducible without credentials.

## Langfuse dashboard (trends, in the UI)

Langfuse dashboards are built in the UI (there's no dashboard-creation API). Create a dashboard
(or clone the curated **Cost / Latency / Usage** ones) and add widgets. **What actually works as a
grouping dimension matters** (discovered live):

| Widget | View | Measure / agg | Group by | Notes |
|---|---|---|---|---|
| Cost by model | observations | `totalCost` / sum | **`providedModelName`** | our best "by model" axis |
| p95 latency by model | observations | `latency` / p95 | `providedModelName` | local models show high latency |
| Token usage by model | observations | `totalTokens` / sum | `providedModelName` | |
| Observed chat request volume | scores-numeric | `count` / count | time | filter to `service.chat.duration_ms`, one point per observed HTTP request |
| Answer quality | scores | `value` / avg | score `name` | `ragas_faithfulness`, `ragas_answer_correctness`, … |
| Retrieval quality | scores | `value` / avg or time series | score `name` + time | `retrieval_hit_at_1`, `retrieval_recall_at_10`, `retrieval_mrr`, `retrieval_precision_at_5` — one point per `eval_golden.py` run (7m9g) |
| Chat + Web Vital latency | scores-numeric | `value` / avg or p95 | `name` + time | `service.chat.duration_ms`, `ui.*_ms` |
| Gate/error rate | scores-boolean | `value` / avg | `name` + time | average is the true-rate |
| Error/outcome mix | scores-categorical | `count` / count | `name`, `stringValue`, time | bounded categories only |
| Client errors | scores-numeric | `value` / sum | `name` + time | `ui.client.error_count` |
| Document export requests | scores-categorical | `count` / count | `stringValue` + time | filter to `ui.workbench.document_export_requested`. Inspect bounded `document_type` in score metadata. |
| Document version actions | scores-categorical | `count` / count | `stringValue` + time | filter to `service.workbench.document_version_action`. Read `field_conflict` alongside `fields_saved` when checking canvas save health. |
| AI document edit outcomes | scores-categorical | `count` / count | `stringValue` + time | filter to `service.workbench.document_edit_outcome`. Compare `conflict`, `no_change` and `changed` when checking edit outcomes. |
| GM tool attempt outcomes | scores-categorical | `count` / count | `stringValue` + time | filter to `service.workbench.tool_attempt_outcome`. Inspect the bounded `tool_id` metadata when investigating `schema_refused`. |
| GM tool execution latency | scores-numeric | `value` / avg or p95 | time | filter to `service.workbench.tool_attempt_duration_ms`. Compare with provider attempt latency to distinguish slow execution from repeated calls. |
| Workbench switches at startup | scores-boolean | `count` / count | time | Filter to `service.workbench.rollout_flag` or `service.workbench.tool_allowlisted`. Inspect each observation's boolean and its `rollout_flag` or `tool_id` metadata. |
| Table lifecycle and reveals | scores-categorical | `count` / count | `stringValue` + time | filter to `service.workbench.table_transition` for counts by committed action. Traffic and reconnect health use separate measures. |
| Stream opens and reconnect signals | scores-categorical | `count` / count | `stringValue` + time | filter to `service.workbench.stream_action` by audience and action. Reconnect signals include planned connection rollover. |
| Shared listener health | scores-categorical | `count` / count | `stringValue` + time | filter to `service.workbench.stream_listener_state` for listener availability and recovery while streams are open. |
| GM audio commands | scores-categorical | `count` / count | `stringValue` + time | filter to `service.workbench.audio_command` for newly accepted play, stop and settings commands. |
| Active audio listeners per GM observation | scores-numeric | `value` / avg or p95 | time | filter to `service.workbench.audio_listener_count`. Refreshing or reconnecting can sample the same table again. Average and p95 describe the observations. |
| Media response bytes | scores-numeric | `value` / sum | time | filter to `service.workbench.media_egress_bytes` for app-observed bytes, including partial reads. |
| Media processing outcomes | scores-categorical | `count` / count | `stringValue` + time | filter to `service.workbench.asset_processing_outcome` for committed ready and failure outcomes. |

Model observations describe explicitly traced synthetic evaluations. For authenticated chat, obtain
provider attempts, tokens and estimated cost from the [usage ledger](../runbooks/usage-capture.md).
For Workbench tools, read the committed attempt outcome and execution latency in the same window
as the provider ledger. One retried invocation can produce several committed attempt outcomes
and a different number of provider attempts. Compare outcome proportions and execution duration
before using provider attempts and reported tokens to estimate cost.
For an AI edit, compare the committed outcome with the provider ledger in the same time window.
A valid provider response can still end in a document write conflict. The `no_change` category
describes a completed edit that left the document revision intact.

Use a daily time bucket for long windows and hourly for incident windows. The repository's pinned
Langfuse v3 client uses the legacy Metrics API query with
`timeDimension: {"granularity": "day"}`. Numeric, boolean, and categorical scores use their
matching typed score views. Labels are retained as bounded score/observation metadata for
record-level inspection; dashboard aggregations use the native dimensions above.

> **Gotcha (important):** trace **metadata** (`model`, `service_version`, `mode`) is **not** a
> queryable dashboard dimension — Langfuse only exposes `id/name/tags/userId/sessionId/release/
> version/environment` on traces, and `providedModelName` (+ others) on observations. So:
> - **Model** filtering → use `providedModelName` on the **observations** view (works today).
> - **Version** filtering → set the trace's **native `version`** field to the git SHA (a small
>   follow-up on `service/tracing.py`; currently it's only in metadata). Until then, filter by
>   `mode`/`model` and use `metrics_summary.py --from-results` for per-version comparison.

## How to read it for an A/B decision

Compare candidate vs baseline (model or version) on:

1. **Quality** — `ragas_faithfulness` + `ragas_answer_correctness` (from the scores widget or
   `--from-results`). Is the candidate as grounded/correct?
2. **Cost** — `sum totalCost` per request. Local generators are free; API models are not.
3. **Latency** — `p95 latency`. Local models can be much slower (see the 29s example).

**Decision:** the candidate wins if quality is within noise **and** cost/latency are materially
better, **or** quality is clearly higher at acceptable cost/latency. This mirrors the Phase 3 CI gate
(`compare_models.py --gate-metric/--gate-threshold`) — the dashboard shows the trend, the gate enforces
it in CI.

## Workbench incident triage

For a rollout, inspect the startup observations in the deployment's UTC time
window. Each service process emits one boolean per switch and per registered
tool ID, including disabled values. Restarts and scaling repeat the snapshot.
The count for one switch measures observed process starts. User exposure
depends on traffic routing and access policy.
A tool on the allowlist still needs its required capability and an executor.
The `media` switch controls media routes, while `audio_cues` and
`image_generation` reflect the tool capability configuration. Missing
observations can mean no process started in the window or collection was unavailable.

Start with the affected surface and a UTC time window. Record whether a signed player, a shared
screen, or the GM saw the problem. Use a disposable signed table for reproduction. Keep cookies,
handles, private text, and provider output out of dashboard filters and incident notes.

1. **Check service and schema state.** Read `/healthz`. `status` is process liveness, `ready`
   reflects retrieval readiness, and `migrations` reports schema state. When streams are enabled,
   `realtime` shows listener state and current stream counts and caps for the instance that
   answered. Check a fresh signed table view to establish whether players can load the table
   and receive a new reveal. [Local signed browser rehearsal](../ci.md#mobile-table-and-private-media-with-two-services)
2. **Check which part of realtime is degrading.** A listener with zero open streams can be idle.
   Read `service.workbench.stream_listener_state` alongside `service.workbench.stream_action`
   when a table is active. A reconnect frame can be normal rollover. During listener recovery
   the service polls PostgreSQL every two seconds. A player page without a usable stream falls
   back to five-second snapshot polling. If polling works during an outage, focus on the live
   stream or listener. If a fresh signed snapshot also fails, check database readiness, table
   state, and admission. [Realtime and media behavior](../adr/gm-workbench-media-and-realtime.md)
3. **Separate audio consent, file access, and upload processing.** Compare
   `service.workbench.audio_command` with `service.workbench.audio_listener_count` during
   playback. A successful Play can precede consent, and the listener samples can repeat the
   same table as it refreshes. Check `service.workbench.media_egress_bytes` for the affected
   surface and `service.workbench.asset_processing_outcome` for uploads. A successful range says
   bytes were sent. A signed browser rehearsal confirms playback and Stop. Preflight upload
   refusals and denied ranges add no outcome or egress sample. [Release image rehearsal](../ci.md#release-image-table-security)
4. **Separate write conflicts, output failures, and usage.** Use
   `service.workbench.document_version_action` for direct Canvas saves and
   `service.workbench.document_edit_outcome` for admitted AI edits. Compare
   `service.workbench.tool_attempt_outcome` with `service.workbench.tool_attempt_duration_ms`
   for GM tool execution. One execution can involve several provider calls. Reconcile calls,
   reported tokens, and estimated costs in the provider-attempt ledger. [Usage accounting](../runbooks/usage-capture.md)

If there are gaps in the dashboard, check whether collection was enabled, whether the requested
window is retained, and whether the service logged metric-recording failures. Compare with the
same signed rehearsal and the ledger. An empty series can come from disabled or interrupted
collection, or from a quiet feature. Rehearse the summary using the committed offline fixture
above. When configuring alerts, record the deployment's retention window, thresholds, and
notification destination. [Metrics storage and failure behavior](metrics-standard.md#transport-storage-and-failure-behavior)

## Cost

Reading the dashboard / running the summary is free (Metrics API reads). The underlying data was
already produced by the eval/comparison runs; no extra spend here.
