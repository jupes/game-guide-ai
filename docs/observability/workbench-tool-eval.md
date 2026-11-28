# Qualifying a Workbench tool

CI checks 87 synthetic cases against checked-in reference replies on every run of
`python-tests`. This checks the current prompts, parsers and rubrics offline. To qualify a
particular provider and model, score its captured replies, latency and cost for the same
cases against the owner's chosen limits. Production enablement also requires the E-8 usage
budget decision and the SEC-39 provider terms record. [Workbench decisions](../adr/gm-workbench-interactions.md) · [Provider terms](../adr/gm-workbench-threat-model.md)

| Cases | Tools | What the score checks |
| --- | --- | --- |
| 36 [card requests](../../ingestion/eval_data/card_tools/README.md) | `monster`, `loot`, `names`, `hooks`, `rules` | Card schema and requested facts, monster statistics, Rules answers grounded in supplied passages or abstention |
| 24 [document requests](../../ingestion/eval_data/document_generation/README.md) | `npc`, `encounter`, `recap` | Required fields, provenance and citations, encounter constraints, recap omissions and invented facts against the supplied turn window |
| 27 [edit requests](../../ingestion/eval_data/document_edit/README.md) | `document-edit` | Document, field and selection boundaries, requested changes and preservation of out-of-scope values |

The report lists `map` and `portrait` under `disabled_generation`. Both registry entries
lack a generation executor. A GM attaching an existing image uses a separate upload path.

## Run the offline checks

From the repository root, install the locked development dependencies once. The scorecard
command itself needs no network, API key or database.

```sh
uv sync --frozen --extra dev
uv run --frozen --no-sync python -m ingestion.workbench_eval
```

In `synthetic_reference` mode every reference case must pass. Measured latency, attempt
counts and cost are `null`. Use `--tool recap` or another tool name from the table to
inspect a single scorecard. The fixture rubrics recognize specific facts and failures.
Review candidate replies against their supplied scenarios when assessing their usefulness
at the table.

## Prepare a measured run

1. Export the inputs for the candidate tool to a new file. Each JSONL row contains the
   case `id`, `tool`, authorized synthetic `context`, production `messages` with a
   repeatable delimiter, and `context_sha256`. The digest covers the tool, context and
   messages. A changed prompt or context requires a fresh export and capture.

   ```sh
   uv run --frozen --no-sync python -m ingestion.workbench_eval --tool names --export-inputs names-inputs.jsonl
   ```

2. In the authorized evaluation environment, run the candidate once per exported case
   with the supplied input. Keep the repository revision, exported inputs, candidate
   model/version, price revisions and the policy with the results. Combine the provider
   transport observations with the operation's attempt ledger and timing events. There is
   one capture row per case ID, including failed attempts and abstentions. Counting a
   replay of an already settled operation a second time would duplicate the original spend.

3. Use an independent transport-level count of every dispatched provider attempt for
   `observed_attempt_count`. Copying the length of the exported attempt list into this
   field hides lost rows. For example, Rules can dispatch an embedding and two generation
   attempts after a retry. The independent count remains three if the exporter loses the
   failed attempt. The scorer reports `incomplete_attempts` even if the two surviving
   rows have consecutive indexes. The [route-to-ledger regression](../../tests/test_workbench_eval_ledger.py)
   exercises this case with a synthetic client.

### Capture format

Write UTF-8 JSONL. Rows must cover exactly the selected IDs once. The runner reports
case IDs and failure codes without echoing candidate text.

| Fields | Evidence to record |
| --- | --- |
| `id`, `context_sha256` | Copy from the export for the exact input dispatched. |
| `output`, `finish_reason` | Preserve the raw provider text, including its JSON spelling, and its actual finish reason or `null` if unavailable. Use `null` output for the Rules retrieval abstention. Parsing and re-serializing an output can erase evidence such as duplicate fields. |
| `elapsed_ms`, `observed_attempt_count` | End-to-end elapsed milliseconds including retrieval, repair and retries, and the independent dispatch count. |
| `attempts` | One record per actual dispatch, including failures. Index them from zero in dispatch order. Include any embedding, generation, repair or structuring work the executor actually performed. |

Each attempt has `attempt_index`, `purpose`, `status` (`ok` or `error`), `provider`,
`alias`, exact `model`, `price_revision`, `latency_ms`, `input_tokens`,
`cached_input_tokens` and `output_tokens`. Use measured values and the ledger's concrete
price revision. Keep missing values nullable in the token and price fields. Obtain the
model version at the provider boundary, since the persisted alias alone cannot identify
the candidate. Rules requires a successful embedding before generation. An abstention has
only embedding attempts. The applicable generation purpose is `card_generation`,
`document_generation` or `document_edit`, and the final generation attempt must succeed.
[Capture events](../../service/usage_capture.py) · [Pricing and ledger](../../service/usage_ledger.py)

### Policy and decision

Supply a JSON policy covering exactly the selected tools. This example shows the accepted
shape for `names`. Its provider, model, revision, prices and thresholds are illustrative.
Use the actual agreed limits and applicable prices for a release decision.

```json
{
  "tools": {
    "names": {
      "generation_provider": "fixture",
      "generation_alias": "demo-text",
      "generation_model": "demo-text-v1",
      "min_quality": 0.9,
      "max_p95_ms": 3000,
      "max_attempts_per_case": 2,
      "max_usd_per_case": "0.01"
    }
  },
  "prices": {
    "fixture": {
      "demo-text": {
        "revision-1": {"input": "2", "cached_input": "1", "output": "5"}
      }
    }
  }
}
```

Each rate is USD per million tokens, keyed by provider, alias and price revision. The
ledger applies the input rate to uncached input, the cached rate to the cached portion
(or the input rate when the cached rate is `null`), and the output rate to generated
tokens. An embedding needs input usage and can omit output usage. A failed call whose
required usage is unknown leaves the tool's total cost unknown.

```sh
uv run --frozen --no-sync python -m ingestion.workbench_eval --tool names --captures names-captures.jsonl --policy names-policy.json
```

In `captured` mode inspect each tool's quality rate, integrity and metering gates,
nearest-rank p50/p95 elapsed time, attempts by purpose, maximum attempts and cost per
case, total USD, and failed case IDs. Ordinary usefulness misses can fall within the
selected quality tolerance. Any failed injection case or integrity check (such as
malformed output, unsupported citation or scope escape) blocks qualification. Every
tool must also meet its p95 bound and every case must fit its attempt and cost limits.
An incomplete capture, an unpriced attempt or a mismatched generation model prevents
qualification even if the reply reads well.

Exit code `0` means the selected mode passed. Exit `1` includes a scorecard with failed
gates. Exit `2` means the runner could not score the input, for example a duplicate ID,
stale digest, mismatched policy or an already-used export path. Record any release
decision separately from the scorecard. [Workbench availability and enablement](../ARCHITECTURE.md)
