# Service and UI metrics standard

This is the canonical contract for runtime metrics produced by the Python service, browser UI,
and Playwright. Code validates the contract in `service/metrics.py`; producers must not invent
names, units, labels, or categorical values outside that catalog.

## Event shape

Metrics travel in batches of 1–50 points. Every level rejects unknown fields, numeric values must
be finite and non-negative, and labels/categories are bounded.

```json
{
  "points": [{
    "name": "ui.web_vital.lcp_ms",
    "kind": "numeric",
    "unit": "ms",
    "value": 1840.5,
    "labels": {
      "environment": "production",
      "release": "abc123",
      "route_template": "/",
      "browser_family": "chromium"
    }
  }]
}
```

## Catalog

| Name | Kind | Unit / values | Producer |
|---|---|---|---|
| `service.chat.duration_ms` | numeric | `ms` | `/chat` middleware |
| `service.chat.gate.answerable` | boolean | `boolean` | chat handler |
| `service.chat.error` | boolean | `boolean` | `/chat` middleware |
| `service.chat.error_category` | categorical | `validation`, `dependency`, `handler`, `unknown` | `/chat` middleware |
| `service.workbench.document_version_action` | categorical | `fields_saved`, `field_conflict`, `version_restored`, `version_sealed` | GM document routes |
| `service.workbench.document_edit_outcome` | categorical | `changed`, `no_change`, `conflict`, `cancelled`, `failed` | committed AI document edits |
| `service.workbench.tool_attempt_outcome` | categorical | `done`, `failed`, `cancelled`, `schema_refused` | committed GM tool attempts |
| `service.workbench.tool_attempt_duration_ms` | numeric | `ms` | committed GM tool attempts |
| `service.workbench.rollout_flag` | boolean | `boolean` | validated deployment switches at service startup |
| `service.workbench.tool_allowlisted` | boolean | `boolean` | membership in the deployment's tool allowlist at service startup |
| `service.workbench.table_transition` | categorical | `session.started`, `session.ended`, `session.expired`, `session.rotated`, `reveal.displayed`, `reveal.updated`, `reveal.stopped` | table lifecycle and reveal services |
| `service.workbench.stream_action` | categorical | `table.opened`, `table.reconnect`, `gm.opened`, `gm.reconnect` | table and GM stream bodies |
| `service.workbench.stream_listener_state` | categorical | `listening`, `unavailable` | shared PostgreSQL wakeup listener |
| `service.workbench.audio_command` | categorical | `play`, `stop`, `enable`, `disable` | GM table audio controls |
| `service.workbench.audio_listener_count` | numeric | `count` | opted-in GM stream openings and authorized presence reads while table audio is enabled |
| `service.workbench.media_egress_bytes` | numeric | `bytes` | GM asset and table audio responses |
| `service.workbench.asset_processing_outcome` | categorical | `ready`, `unsupported_type`, `too_large`, `too_many_pixels`, `too_long`, `unreadable`, `timed_out`, `quota_exceeded` | media upload and stale-intent sweep |
| `ui.web_vital.ttfb_ms` | numeric | `ms` | browser |
| `ui.web_vital.fcp_ms` | numeric | `ms` | browser |
| `ui.web_vital.lcp_ms` | numeric | `ms` | browser |
| `ui.web_vital.cls` | numeric | unitless `ratio` | browser |
| `ui.interaction.chat_round_trip_ms` | numeric | `ms` | browser chat client |
| `ui.interaction.chat_outcome` | categorical | `success`, `http_error`, `network_error`, `aborted` | browser chat client |
| `ui.client.error_count` | numeric | `count` | browser error collector |
| `ui.workbench.document_export_requested` | categorical | `gm_markdown`, `gm_json`, `player_markdown`, `gm_print`, `player_print` | GM canvas export |

With runtime metrics enabled, count the `service.chat.duration_ms` scores for observed HTTP
request volume. Use the provider-attempt ledger for executions that reached a provider, individual attempts, tokens
and cost estimates. A single turn may call several providers or retry a call. The local synthetic
answer eval can separately collect node spans for model comparisons. [Usage accounting](../runbooks/usage-capture.md)

Audio listener samples include seats and screens with a current playing handle. The presence
roll-up counts a seat or screen once even when it has several tabs. The metric carries no
labels or identities. An opening or authorized read contributes one count, including a zero
when audio is enabled and nobody is listening. Event updates and heartbeats contribute nothing.

## Labels

| Label | Allowed values | Applies to |
|---|---|---|
| `environment` | `local`, `test`, `ci`, `staging`, `production` | service chat, browser chat, Web Vitals and client errors |
| `release` | 1–64 safe identifier characters (`A-Z`, `a-z`, digits, `_`, `.`, `-`) | service chat, browser chat, Web Vitals and client errors |
| `mode` | `sage`, `spell`, `rules`, `gm` | service chat and browser chat |
| `route_template` | `/`, `/chat`, `/metrics/ui` | service chat, browser chat, Web Vitals and client errors |
| `browser_family` | `chromium`, `firefox`, `webkit`, `other` | chat interaction, Web Vitals and client errors |
| `document_type` | Workbench document type IDs | required for canvas export, document version actions and AI edit outcomes |
| `tool_id` | Workbench tool IDs | required for tool attempt outcome, duration, and allowlist membership |
| `rollout_flag` | `ai_edits`, `media`, `table_streams`, `audio_cues`, `image_generation` | required for the startup rollout flag observation |
| `media_audience` | `gm`, `table` | required for media egress |
| `media_kind` | `image`, `audio` | required for media egress |

Never record prompts, responses, conversation or user IDs, attachment names/content, stack traces,
filenames, arbitrary URLs/query strings, IP addresses, or free-form exception text. Details needed
for debugging belong in access-controlled structured logs, not metric values or labels.

The canvas export point contains the variant and document type. It fires after the browser starts
a Markdown or JSON download or opens a dedicated print view. Preparing a preview and declining the
export produce no point. The operating system print prompt can still be canceled after the point
is sent. Use these best-effort interaction counts to measure observed feature use.

The document version point contains the action and document type. The direct canvas save,
restore, and seal routes emit after a change commits. A rejected overlapping field save records
`field_conflict` after the transaction rolls back. A retry that leaves the document unchanged
produces no point. These counts cover the three direct document routes. See the
[usage ledger](../runbooks/usage-capture.md) for provider calls made during AI edits.

An AI document edit contributes one outcome when the fenced completion commits its attempt
and timeline entry. A `changed` result includes a committed document revision. A `no_change`
result leaves the revision number intact. A `conflict` means a write conflicted while applying
the edit. Replays, refusals before admission, stale completions and writes rolled back after the
deadline produce no point. The metric includes only the registered document type as a label.

A newly committed GM tool attempt emits one outcome and one duration. The duration uses a
monotonic clock around execution and result validation. Admission and the completion transaction
fall outside that interval. `schema_refused` means the executor refused a generated output or
the result failed the Workbench contract. A retry that runs starts a new attempt. Replays,
preflight refusals, expired or superseded completions, and rolled-back completions produce no
sample. An attempt can make zero, one or several provider calls. Use the separate usage ledger
for those calls, their tokens and cost estimates.

A table transition point carries only the action. Sessions emit when a start, end, expiry,
or rotation commits. A reveal update emits once, and replacing a disclosure can produce one
stop point alongside the new display point. Stop-all can end several disclosures in one
transaction. An empty Stop remains in the audit ledger as an authorized request and produces
no transition point. Session closure records the session action for its implicit cleanup.

A stream open point counts the start of a response body backed by an admitted lease. A reconnect
point counts creation of the terminal reconnect frame. The Table inactive frame, rejected admission
and a client closing its stream produce no reconnect point. The GM protocol uses a reconnect frame
to prompt a fresh authorized read when its stream closes. Browser receipt and recovery are separate
from these server counts. Both audiences use bounded categories with an empty label set.

A listener point records the initial outcome and each availability change while
the PostgreSQL wakeup worker is active. Consecutive failed attempts contribute one
`unavailable` point until recovery. Idle shutdown contributes zero points.
Both table and GM streams share the point and it carries no labels.

An audio command point counts one new committed GM command receipt. Replays and refusals produce
no point. A new Play can preserve the currently looping ambience, and a new Stop can fence older
commands even when the slots are empty. Use table presence for evidence of player listening.

A media egress sample sums the body bytes accepted by the server's ASGI send calls for one
authorized response. Range reads count the sent window. Interrupted responses count their sent
prefix. A refusal or an empty body produces no sample. The audience names the endpoint surface.
Image thumbnails and audio waveforms count toward their source's media kind.

A media processing point counts one committed terminal outcome. The upload path
records the persisted failure when measured bytes exceed quota. A stale-intent
sweep records `timed_out` when its guarded update commits. Preflight refusals,
retries that leave the asset uploading, lost updates, and cleanup retries add no points.
The metric carries no labels.

## Transport, storage, and failure behavior

- Service producers call an injected server-side metrics sink.
- Browser producers send same-origin batches to `POST /metrics/ui`; the browser never receives a
  Langfuse secret.
- The browser buffers at most 50 points per request, prefers `sendBeacon` during page exit, and
  falls back to a keepalive fetch. Web Vital collection uses buffered performance observers.
- The service validates the batch against this allowlist, then records numeric, boolean, or
  categorical Langfuse scores. Invalid input receives `422`.
- Telemetry is off/no-op without configured credentials. Sink or transport failures are logged as
  bounded warnings and never fail chat, navigation, or rendering.
- Langfuse is the durable store and trend dashboard. No second metrics database is introduced.
- This repo pins `langfuse>=3,<4`. Live summaries must extend the existing legacy Metrics API
  query shape, including `timeDimension`; SDK-v4/v2-client migration is separate work.
- Retention is deployment-defined in Langfuse. Changing retention requires an operational review;
  application code must not assume a retention period.

The service owner owns service points and sink behavior, the UI owner owns browser collection, and
the release/observability owner owns the catalog and dashboard. Any catalog change updates this
document, `service/metrics.py`, producer tests and runtime-summary fixtures. Update Playwright
budgets for performance measures.

## Worked service example

```json
{
  "points": [{
    "name": "service.chat.gate.answerable",
    "kind": "boolean",
    "unit": "boolean",
    "value": true,
    "labels": {
      "environment": "production",
      "release": "abc123",
      "mode": "sage",
      "route_template": "/chat"
    }
  }]
}
```

The handler validates this point and records it server-side as a Langfuse boolean score. The
dashboard trends its true-rate by time and the bounded labels remain score metadata for
record-level inspection. Failure to record is fail-open.

## Worked UI example

The LCP event at the top of this document is queued by the browser, posted to `/metrics/ui`, and
recorded server-side as a numeric Langfuse score. The runtime dashboard and Playwright artifact use
the exact name `ui.web_vital.lcp_ms` and unit `ms`, so production trends and CI budgets are directly
comparable.
