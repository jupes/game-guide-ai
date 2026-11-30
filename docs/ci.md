# CI / CD pipeline

GitHub Actions, defined in [`.github/workflows/ci.yml`](../.github/workflows/ci.yml),
runs on pull requests targeting `master`, every push to `master` (the default
branch is `master`, not `main`), and manual dispatch. Pull requests never deploy.
Master pushes and manual runs execute the full set of checks.

When a newer commit starts CI for a pull request, it cancels that pull
request's older run. A running `master` push or manual dispatch stays active
when a newer run queues.

```text
pull request / push to master
   ├─ changes             classifies the proposed merge on a pull request
   ├─ docs-check          checks threat model cross-references
   ├─ python-tests        ruff · mypy · Workbench scorecards · pytest            ─┐
   ├─ python-db-tests     pytest against a real PostgreSQL service ──────────────┤
   ├─ ui-tests            typecheck · lint · vitest ───────────────────────────┤
   ├─ contract-parity     Pydantic vs Zod, differential fuzz                   │
   ├─ ui-e2e              production Compose + perf budgets                    │
   ├─ release-image-security   table headers and cookies from Dockerfile.cloud │
   └─ retrieval-metrics   eval_golden vs live corpus DB → regression gate      │
          │                    (skips loudly until secrets are configured)     │
          ▼                                                                    ▼
       deploy             push/manual, master only; requires every job above to pass
                          (skipped until hosting exists — never a green
                           check for having deployed nothing)
```

`python-tests` and `python-db-tests` used to be one job, run one after the other:
the unit/coverage step then the PostgreSQL integration step. They are now two
jobs that start together, because the second needs nothing the first produces
(agent-forge-harness-k768). `python-tests` also caches the downloaded `ffmpeg`
`.deb` with `actions/cache`, keyed on the runner's OS and image — some runners
draw a slow package mirror, and a cache hit skips that download entirely;
`apt-get` still re-fetches the signed package lists and verifies the cached
`.deb` against them, so a poisoned cache entry cannot install an unverified
package. `ui-e2e` builds its own Compose stack and runs alongside the unit
and integration suites once `changes` has reported.

On pull requests, `changes` compares the proposed merge with its base.

- Documentation-only changes run the documentation check.
- UI-only changes skip the two Python test jobs and the retrieval evaluation.
- Python-only changes under `service/`, `tests/`, or `ingestion/`, or in
  `config.py`, skip the UI unit suite. Browser E2E, release-image security and
  contract parity still run.
- Workflow, shared contract, dependency manifest, lockfile, Dockerfile, mixed,
  and unrecognized changes run every quality gate. An unavailable diff does too.

## Contract parity

`contract-parity` is the one job that installs both toolchains. It runs
`contracts/workbench/tools/differential_fuzz.py`. The job first compares the
named Python and TypeScript contract limits against the shared registry,
including error, legacy asset, invocation and realtime ceilings. It then
mutates every valid example of the Workbench wire contract. Pydantic and Zod
must agree on the verdict, and the client must be able to read whatever the
server emits. The shared fixtures already run inside `python-tests`
and `ui-tests`; this covers the cases nobody thought to write. It gates
`deploy`: the conversation timeline route serves that contract, so a Pydantic/Zod
disagreement is a screen that breaks after a deploy with nothing red anywhere.
The fuzz is deterministic (fixed fixtures, a fixed replacement list), so the gate
adds no flake. `force_deploy` does not waive it (agent-forge-harness-oe6). See
[`workbench-wire-contract.md`](workbench-wire-contract.md).

## Release-image table security

`release-image-security` builds `Dockerfile.cloud` and starts it on the isolated
Linux runner with temporary PostgreSQL and filesystem fixtures. The probe reads
the built table shell and its script and stylesheet. It signs in, starts a
seeded audio cue, mints a real screen grant, reads the live snapshot and verifies
both a successful audio range and a refused anonymous range. It checks the
security headers and the cookies that the image actually sends. Headless
mobile Chromium then joins as a signed screen, plays the fixture cue after
sound consent, and observes a replacement reveal and Stop. It captures CSP
violations from navigation onward and checks that an attempted inline style
produces the expected event after the normal flow. The job gates deploy and
needs no provider credentials. Deployed ingress is a separate T-17 check.

To run the same probe on Linux, set `DATABASE_URL` to a disposable local
PostgreSQL 17 database with a role that can create databases. Docker host
networking connects the image to that database and to the probe on port 18081.

```bash
docker build --platform linux/amd64 -f Dockerfile.cloud -t game-guide-ai:release-policy .
(cd ui && bun install --frozen-lockfile && bunx playwright install --with-deps --only-shell chromium)
uv run --frozen --extra dev python tests/run_release_image_security.py --image game-guide-ai:release-policy --browser
```

## Static analysis gates

`python-tests` runs `ruff` and `mypy` before pytest; both are configured in
[`pyproject.toml`](../pyproject.toml).

The same job scores every Workbench reference output against its synthetic input. This
step needs the locked Python environment and uses no provider key or corpus database.
See [Workbench tool qualification](observability/workbench-tool-eval.md).

`mypy` runs with **`warn_unreachable = true`**. Its scope is mypy's own
`files = ["service", "config.py"]` — it is the **Python** gate over those two
paths, every module in them and whoever wrote them, not a repository-wide
setting. It went on because a statement after a `return` is what a validator
looks like when it was edited without being re-read, and neither `ruff` nor
mypy's defaults see one. Tightening a gate that already passes can only add a
refusal class, never turn a currently-green tree red; the tree was verified
clean under it at the point it was turned on.

`warn_unreachable` has a known class of false positives: `if TYPE_CHECKING:`
bodies, `sys.version_info` guards, `assert_never` exhaustiveness arms, and
narrowing on a value typed `Any`. Silence one **per line**, with
`# type: ignore[unreachable]` and a comment naming which of those it is — never
by removing the flag, because the next genuinely dead branch then ships unseen.

## Parallel unit tests (pytest-xdist)

`python-tests`' pytest step runs with **`-n auto --dist loadfile`**
(agent-forge-harness-eddy, a follow-up to `agent-forge-harness-k768`), splitting
the ~6.8k unit/repo-guard tests across worker processes instead of one core.
`loadfile` assigns every test in a module to the same worker, so module-scoped
fixtures (and anything else a module's tests share) never split across workers.
`pytest-cov` combines each worker's coverage data automatically, so the coverage
gate is unchanged. `auto` sizes the worker count to the runner's own CPU count —
GitHub's public-repo Linux runners are 4 vCPU, so expect ~4 workers there.

The PostgreSQL job (`python-db-tests`) stays serial: per-worker databases are a
separate decision (agent-forge-harness-eddy), so it runs no `-n` flag.

Before switching, the full unit suite was run locally three consecutive times
under `-n 4 --dist loadfile`, plus once more with a reversed test-file order
(`pytest-randomly` is not a project dependency), to shake out order and
shared-state dependence. All runs matched the serial baseline's passed/skipped
counts — see the PR that introduced this section for the measured numbers and
wall-clock times.

A test that only fails under `-n`/`--dist` is depending on state shared across
the process (a module-global rate limiter, a reloaded env var, a fixed port or
temp path, captured logging). Fix the test's isolation when that's small;
otherwise pin it to a single worker with
`@pytest.mark.xdist_group(name="<reason>")` and a one-line reason for the pin.
Never weaken or delete an assertion to make a test pass under parallel workers.

### Reproducing local jsdom timeouts

The jsdom coverage gate runs at the configured timeouts. When a timeout only
appears under local CPU contention, compare the jsdom project with the same
worker count in a constrained Linux environment. CPU affinity makes the
constraint repeatable and leaves the other CPUs free. Choose an allowed CPU
from `taskset -pc $$`, then run the jsdom project from `ui/`.

```bash
vitest_cpu=2
taskset -c "$vitest_cpu" bunx vitest run --project=jsdom --maxWorkers=4
```

Record the CPU allocation, worker count, wall time, and any timed-out tests.
Run the Storybook hang check separately so a jsdom timeout can be traced to
the affected test. Keep the regular suite as the release gate.

## Browser release tracer and UI performance gate

`ui-e2e` uses Playwright against the same production Nginx UI image used for
deployment. Its global setup owns a two-service
[`docker-compose.e2e.yml`](../docker-compose.e2e.yml) stack: the production UI
and a deterministic FastAPI adapter. It deliberately needs no database, LLM
key, Langfuse account, or network font service.

The release tracer enters the app, changes channels, creates and sends a
conversation, reloads, reselects the persisted conversation, recalls its
history, and uploads an attachment. It also verifies that UI fonts are
self-hosted.

Performance observers are installed before navigation and enforce the versioned
budgets in [`ui/e2e/performance-budget.json`](../ui/e2e/performance-budget.json):

| Metric | Unit | Budget |
| --- | --- | ---: |
| TTFB | milliseconds | ≤ 1500 |
| FCP | milliseconds | ≤ 2000 |
| LCP | milliseconds | ≤ 2500 |
| CLS | score | ≤ 0.1 |

Every run writes machine-readable `ui/e2e-results/performance.json` and a human
summary at `ui/e2e-results/performance.md`. CI adds the Markdown table to the
run summary and retains the directory as a 30-day artifact even when the gate
fails.

The contract parity job also checks the self-hosted icon subset against the
locked UI font and current icon names. After installing UI dependencies, run
`uv run ui/scripts/subsetMaterialSymbols.py` to refresh the WOFF2, icon list, and
license. Dynamic icons outside that list load the original same-origin font on demand.

## The regression gate ("flag, then proceed or back out")

`retrieval-metrics` runs `ingestion/eval_golden.py` against the corpus DB and then
`scripts/ci/eval_gate.py`, which compares the run's **Hit@1** and **Recall@10**
against the baseline committed at `ingestion/eval_results.json`. A drop of more
than **2.0 points** in either fails the job, which:

- marks the run red and writes a metric table + delta to the run's summary page
  (**the flag**), and
- blocks the `deploy` job.

Your two options from there:

- **Proceed anyway** — re-run the pipeline with the override:
  `gh workflow run CI -f force_deploy=true` (or Actions → CI → Run workflow →
  check *force_deploy*). Tests still must pass; only the metrics gate is waived.
  A manual run deploys **only from `master`**: `gh workflow run` targets the
  default branch unless you pass `--ref`, and the `deploy` job requires
  `github.ref == 'refs/heads/master'`. A run on any other ref tests without
  deploying — the job is skipped, with or without *force_deploy*.
- **Back out** — create a revert branch from current `master` and run
  `git revert -m 1 <merge-sha>` for a PR merge commit. Open a revert PR
  against `master`. After it merges, verify the pipeline and serving revision.

When retrieval genuinely changed for the better (or a corpus re-ingest moved the
numbers), refresh the baseline by committing the new `ingestion/eval_results.json`
produced by a local `eval_golden.py` run — the gate always compares against the
committed file.

## Activation switches

The pipeline ships fully wired but two stages wait on infrastructure. Nothing
pretends to run:

| Stage | Lights up when | Why it waits |
| --- | --- | --- |
| `retrieval-metrics` | Repo **secrets** `EVAL_DATABASE_URL` (a reachable, ingested pgvector DSN) + `OPENAI_API_KEY` | The corpus is deliberately **not in git** (licensing: no verbatim book text in the repo), so CI can't rebuild it — it must query a live DB. Until hosting (epic `17u`) provides one, the job skips with a notice. |
| `deploy` | Repo **variable** `DEPLOY_TARGET` + WIF secrets `GCP_WIF_PROVIDER` / `GCP_DEPLOY_SA` (the job authenticates to GCP via Workload Identity Federation) | Hosting is the GCP pilot (epic `17u`, bead `x5bz.1`). The job **skips** until `DEPLOY_TARGET` is set — it never reports a green check for having deployed nothing (`x5bz.1.7`) — and once it runs it verifies the built image is actually serving 100% of traffic before succeeding. Set the WIF **secrets before** the variable: the `secrets` context cannot gate a job, so the variable alone starts a run with no credentials that fails at `docker push`. The one-time bootstrap — project, Cloud SQL, corpus, WIF — is the runbook [`docs/deploy-gcp.md`](deploy-gcp.md). `scripts/deploy.sh` encodes the "how", the variable the "where". |

Optional: the `deploy` job is bound to the `production` GitHub **environment** —
adding a required reviewer there (Settings → Environments) turns every deploy
into click-to-approve, independent of the metrics gate.

## Planned next stages (tracked in Beads)

- **Answer-quality eval on a schedule** — `eval_answers.py` / `compare_models.py`
  (Ragas judge, real LLM cost) as a nightly/weekly `schedule:` job rather than
  per merge; its CI gate already exists in `compare_models.py`.

## Local parity

Everything CI runs works locally, same commands:

```bash
uv run --with '.[dev]' python -m pytest -q -n auto --dist loadfile  # python-tests (dev extra: pytest-xdist)
DATABASE_URL=postgresql://<user>:<pass>@localhost:5432/<db> \
    uv run --with '.[test]' python -m pytest -q --no-cov \
    tests/test_schema.py ...                                 # python-db-tests (needs a real Postgres)
cd ui && bun run typecheck && bun run lint && bun run test  # ui-tests
uv run python contracts/workbench/tools/differential_fuzz.py  # contract-parity (needs bun too)
cd ui && bun run test:e2e                                   # production Compose E2E
cd ui && bun run test:e2e --config playwright.google.config.ts # Google-enabled Compose E2E
docker compose -f docker-compose.e2e.yml config             # validate stack wiring
PYTHONUTF8=1 uv run --with "psycopg[binary]" --with openai \
    python ingestion/eval_golden.py                          # metrics (needs DB + key)
uv run python scripts/ci/eval_gate.py \
    --baseline <committed> --fresh ingestion/eval_results.json
```

The Google-enabled suite starts its own Compose stack on `127.0.0.1:4173`.
Its local identity provider handles browser redirects, token exchange, and
signing certificates with a throwaway key. The suite needs no Google
credentials or network access to Google.

### Mobile table and private media with two services

Set `DATABASE_URL` to a local PostgreSQL 17 URI for a role that can create a
temporary database. Install the UI dependencies and Playwright Chromium or WebKit,
then run from the repository root.

```bash
(cd ui && bun run build)
uv run --frozen --extra dev python tests/run_table_stream_browser.py
# Give WebKit its own fresh table fixture.
uv run --frozen --extra dev python tests/run_table_stream_browser.py --browser webkit
```

The profile creates a temporary database and a shared temporary media
directory, then starts two media-enabled loopback FastAPI services and one
with media disabled. Each scenario uses a pair of services. Player and shared-screen
browser contexts at 320 and 390 pixels check reconnect, slot visibility,
GM Stop and End. When the GM rotates the session on the second service, the
player automatically rejoins the cleared table and receives a new reveal.
The old shared screen loses access. The private media check runs in desktop
Chromium and both mobile profiles. It uploads an image to one service, verifies that only the
owning GM can read the image and its thumbnail from the other service, and
checks that deletion revokes access on both. A second test uses **Attach image**
in the GM workspace to upload a sample map. It expands the card with the
keyboard, saves it as a handout, and reads it from a second service. The GM
links the image to an NPC, then uses the NPC’s image as a portrait in the
same conversation. Each phone profile also deletes a separate live campaign
from its GM workspace. A seated player's phone and the shared screen on the
other service must clear their projections. The GM retries on that service,
then verifies that the campaign and its thread stay unavailable after reload.

The signed print matrix covers all eight Workbench document types at 320 px
in Chromium and WebKit. The GM previews and opens **What the table sees**
on one service while a signed player views the pin on the other. The three
views show the same selected fields. The test checks the raw copy response and
the rendered surfaces for unshared fields, later edits and internal IDs.

With a document open and a reveal live, both phone profiles exercise the GM
conversation at 667 × 375 and 844 × 390. The GM scrolls back to a map, opens
its document action, keeps a draft through Chat and Canvas, and stops sharing.
The second service verifies that the table cleared. Chromium scrolls with a
touch gesture. The iPhone WebKit profile uses keyboard scrolling and touch
activation. A 320 × 568 portrait case checks reading space and access to the
composer, table address and Stop.

Desktop Chromium and WebKit also keep Share table open beside a live document
and ambience cue at 1024 and 1280 pixels wide. The GM scrolls the conversation,
types a draft at 200% text, scans the displayed QR, and stops the reveal and
audio. Closing Share preserves the draft.

Two signed-in GM browsers also use separate services for the same live campaign.
One shares an NPC, changes the visible fields, and stops sharing while the other
stays on the same page. The test checks the observing GM's header and the
player's view with media enabled, with media disabled, and during snapshot
fallback after stream capacity is reached. Both phone engines also test a
peer removing a single reveal or replacing a playing cue while the GM has
its named Stop focused. They check the next keyboard destination and verify
that pressing Enter there sends no Stop request.

The runner stops its services and removes its temporary
data. Playwright writes failure traces to
`ui/e2e-results/table-stream-chromium` or `ui/e2e-results/table-stream-webkit`.
