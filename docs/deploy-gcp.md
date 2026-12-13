# Deploy runbook — GCP pilot hosting (`game-guide-ai-cloud`)

Decision record + operator runbook for the closed pilot deployment (bead `x5bz.1`,
epic `17u`). Hosting decision (2026-07-22): **one Cloud Run service** (the
`Dockerfile.cloud` single-container UI+API image) backed by **Cloud SQL Postgres +
pgvector** (`db-f1-micro`, `us-central1`) and CI deploy via **Workload Identity
Federation**. The original pilot used a $10 monthly budget. The Realm Tavern
pilot uses a $30 monthly project budget with an automated billing shutoff.
Charges can accrue before Google sends the notification.

> **Licensing lock.** The pilot serves a **closed** tester group on the full corpus
> (`x5bz.5`). `scripts/deploy.sh` never grants unauthenticated invocation.
> The Realm Tavern pilot uses owner-only browser access through IAP. The final
> cutover restricts Cloud Run ingress to internal traffic and Cloud Load Balancing.
> Follow the [domain runbook](deploy-custom-domain.md) for this pilot.
>
> Deploys default to `ACCESS=preserve`, which sends **no IAM flag at all** — not
> "figure out the current mode and re-send it", which would re-lock a live public
> service the moment a `describe` call hit a network blip or an expired
> credential. A new service is private anyway unless `allUsers` is granted. That
> default matters in both directions: a deploy must not open access, and once §9
> has opened it, a routine deploy must not silently take it away either.
> `ACCESS=locked` re-closes on purpose.

The code side (Checkpoints A, B, and the kill-switch + CI wiring) is done and
tested. This runbook is the one-time infra bootstrap (Checkpoint C), the first
live deploy (Checkpoint D), and CI activation (Checkpoint E) — the steps that need
`gcloud` and the billing account.

## 0. Prerequisites

- `gcloud` CLI authenticated as an owner of the billing account (`gcloud auth login`).
- The billing account id: `gcloud billing accounts list` → `BILLING_ACCOUNT_ID`.
- The local corpus DB running on **port 5433** (db `game_guide_ai`) — **never 5432**,
  which is the legacy pre-rename corpus with corrupted PHB chunks.
- `docker` (for `deploy.sh`) and `pg_dump`/`pg_restore` (Postgres 17 client) locally.

```bash
export PROJECT=game-guide-ai-cloud
export REGION=us-central1
export BILLING_ACCOUNT_ID=XXXXXX-XXXXXX-XXXXXX   # from the list above
```

## 1. Project + APIs

```bash
gcloud projects create "$PROJECT"
gcloud billing projects link "$PROJECT" --billing-account="$BILLING_ACCOUNT_ID"
gcloud config set project "$PROJECT"
gcloud services enable \
  run.googleapis.com sqladmin.googleapis.com secretmanager.googleapis.com \
  artifactregistry.googleapis.com cloudbilling.googleapis.com pubsub.googleapis.com \
  cloudfunctions.googleapis.com cloudbuild.googleapis.com \
  iamcredentials.googleapis.com sts.googleapis.com
```

## 2. Artifact Registry

```bash
gcloud artifacts repositories create game-guide-ai \
  --repository-format=docker --location="$REGION" \
  --description="game-guide-ai container images"
gcloud auth configure-docker "${REGION}-docker.pkg.dev"
```

## 3. Cloud SQL — Postgres 17 + pgvector (`db-f1-micro`)

No authorized networks: nothing reaches the DB over its public IP; admin/migration
goes through the **Cloud SQL Auth Proxy** (IAM), and the app connects over the
Cloud Run socket (`--add-cloudsql-instances`).

**`--edition=ENTERPRISE` is required.** New Postgres 17 instances default to the
Enterprise **Plus** edition, which has no shared-core tiers — `db-f1-micro` only
exists on the Enterprise edition. (Enterprise Plus's cheapest tier alone exceeds
the $10 cap, so Enterprise is also the budget-correct choice.)

**Use a URL-safe password.** It gets embedded in the `DATABASE_URL` secret as a
URL DSN (`postgresql://postgres:PW@/...`) that the app parses at runtime, so a `:`,
`@`, `/`, `[` etc. will break both `psql` here and the deployed service. Generate a
pure-hex one — strong and safe everywhere: `export DBPW="$(openssl rand -hex 24)"`.

```bash
gcloud sql instances create game-guide-ai \
  --database-version=POSTGRES_17 --edition=ENTERPRISE --tier=db-f1-micro --region="$REGION" \
  --storage-size=10 --storage-type=HDD --availability-type=zonal
gcloud sql databases create game_guide_ai --instance=game-guide-ai
gcloud sql users set-password postgres --instance=game-guide-ai --password="$DBPW"

# Enable pgvector + create the corpus schema. Via the Auth Proxy in one terminal:
#   cloud-sql-proxy "$PROJECT:$REGION:game-guide-ai" --port 6543
# then, in another. $PROXY is the operator DSN through that proxy; §6 and the
# §10/§11 incident sections all reuse it, so re-export it in every new shell:
export PROXY="postgresql://postgres:<PW>@localhost:6543/game_guide_ai"
scripts/bootstrap-db.sh "$PROXY"
# The application schema (chat, auth, app) — the ordered migrations:
DATABASE_URL="$PROXY" python -m service.migrations migrate
```

The script applies the corpus schema in order and stops at the first failure
(exit 1). The application schema belongs to the migration runner
([migrations.md](migrations.md)): the service runs it at every startup before it
serves anything. `python -m service.admin_invites` only *checks* the schema and
stops if a migration is pending — an operator's checkout is not the deployed image —
so run the explicit `migrate` above before minting the first invite.
`python -m service.migrations status` shows what a database has.

The `INSTANCE_CONNECTION_NAME` is `"$PROJECT:$REGION:game-guide-ai"` — used by
`deploy.sh` (`CLOUDSQL_INSTANCE`) and the `DATABASE_URL` secret below.

## 4. Secret Manager

Secrets are injected by **reference** — `deploy.sh` never inlines a value.

```bash
printf '%s' "<YOUR_OPENAI_KEY>" | gcloud secrets create openai-api-key --data-file=-

# App DSN over the Cloud Run Cloud SQL socket (unix path form):
printf '%s' "postgresql://postgres:<PW>@/game_guide_ai?host=/cloudsql/$PROJECT:$REGION:game-guide-ai" \
  | gcloud secrets create database-url --data-file=-

# Session-cookie signing key (auth, x5bz.2). REQUIRED — without it the service
# fails closed: every auth endpoint 503s and no tester can log in. Generate it
# randomly; nobody needs to know or read this value:
openssl rand -base64 48 | tr -d '\n' | gcloud secrets create session-secret --data-file=-

# Let the Cloud Run runtime SA read them:
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
for s in openai-api-key database-url session-secret; do
  gcloud secrets add-iam-policy-binding "$s" \
    --member="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com" \
    --role=roles/secretmanager.secretAccessor
done
```

**Rotating `session-secret` logs everyone out.** Sessions are stateless signed
cookies, so there is no server-side session list to revoke; adding a new secret
version and redeploying invalidates every outstanding session at once. That is
the intended lever if a session (or the secret) is ever suspected compromised:

```bash
openssl rand -base64 48 | tr -d '\n' | gcloud secrets versions add session-secret --data-file=-
bash scripts/deploy.sh game-guide-ai "$(git rev-parse --short HEAD)"   # picks up :latest
```

### Model routing provider secrets (b8o.1, when a profile is enabled)

`deepseek-v4-flash` / `qwen-flash-us` / `kimi-k3` are **disabled by default**
(`service/model_catalog.py`) — none of this is needed until a provider passes
Checkpoint 3's evaluation matrix and gets flipped to `enabled=True`. When that
happens, provision its secret the same way as the others above, then add it to
`deploy.sh`'s `--set-secrets` list and the runtime SA loop:

```bash
printf '%s' "<YOUR_DEEPSEEK_KEY>"  | gcloud secrets create deepseek-api-key --data-file=-
printf '%s' "<YOUR_DASHSCOPE_KEY>" | gcloud secrets create dashscope-api-key --data-file=-
printf '%s' "<YOUR_MOONSHOT_KEY>"  | gcloud secrets create moonshot-api-key --data-file=-

for s in deepseek-api-key dashscope-api-key moonshot-api-key; do
  gcloud secrets add-iam-policy-binding "$s" \
    --member="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com" \
    --role=roles/secretmanager.secretAccessor
done
```

**Known gaps, not yet closed (flagged by the plan, not attempted here without
live GCP access):**

- `deploy.sh`'s `--set-secrets` pins every secret to `:latest`, not a numbered
  version. Google recommends a specific version — an env-var secret resolves
  at instance start, so an in-place `:latest` rotation can silently affect a
  *running* revision's next cold start rather than only a new deploy. Fixing
  this needs the actual current version number of each live secret, which
  requires `gcloud` access this environment doesn't have.
- The runtime service account above is still the **default compute SA**
  (`${PROJECT_NUMBER}-compute@developer.gserviceaccount.com`), not a
  dedicated one scoped to only this service's secrets. Creating one and
  migrating the live Cloud Run service to it is an operator action against
  the live pilot, not something to do speculatively from a plan document.

<a id="5-10-budget--pubsub-kill-switch"></a>

## 5. Project budget and billing shutoff

The existing Realm Tavern project already has its $30 monthly budget and topic.
Use `python3 -m scripts.gcp.domain.check_budget --project game-guide-ai-cloud --monthly-usd 30`
in Cloud Shell to verify the active configuration. Update that budget in place
if the approved amount changes. A second publishing budget can trigger an
earlier shutdown. The function compares actual cost with the budget amount in
each notification. Delivery and billing data can lag.
[Budget alerts](https://docs.cloud.google.com/billing/docs/how-to/budgets)

For a **new project** with no budget or shutoff deployment, create a dedicated
runtime identity and limit its billing permission to that project. The
deployment operator needs permission to attach this identity. Run from the
repository root. [Permissions for unlinking project billing](https://docs.cloud.google.com/billing/docs/how-to/modify-project)

```bash
gcloud pubsub topics create budget-alerts --project="$PROJECT"
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')

gcloud billing budgets create --billing-project="$PROJECT" \
  --billing-account="$BILLING_ACCOUNT_ID" \
  --display-name="Realm Tavern monthly project budget" \
  --budget-amount=30USD --calendar-period=month \
  --filter-projects="projects/$PROJECT_NUMBER" \
  --threshold-rule=percent=0.5 --threshold-rule=percent=0.9 --threshold-rule=percent=1.0 \
  --notifications-rule-pubsub-topic="projects/$PROJECT/topics/budget-alerts"

KS_SA="gga-budget-shutoff@${PROJECT}.iam.gserviceaccount.com"
gcloud iam service-accounts create gga-budget-shutoff --project="$PROJECT" \
  --display-name="Game Guide AI budget shutoff"
gcloud projects add-iam-policy-binding "$PROJECT" \
  --member="serviceAccount:$KS_SA" --role=roles/billing.projectManager

gcloud functions deploy billing-killswitch \
  --gen2 --runtime=python312 --project="$PROJECT" --region="$REGION" \
  --run-service-account="$KS_SA" \
  --source=scripts/gcp/billing_killswitch \
  --entry-point=disable_billing_if_over_budget \
  --trigger-topic=budget-alerts \
  --set-env-vars="GCP_PROJECT=$PROJECT"

```

For an existing installation originally bootstrapped with a shared runtime,
check the identity of the revision serving traffic for each service. Inspect
any direct billing-account administrator grant on the app identity. Verify
normal budget-event delivery and the shutoff identity's project unlink
permission, and identify other dependents before changing an existing shared
grant. Use the [hosting inventory](deploy-custom-domain.md#inspect-the-live-project)
for a redacted summary.

## 6. Corpus migration (Checkpoint C, data)

Move the embedded corpus from local **:5433** into Cloud SQL — **no re-embedding**.
**Set `DATABASE_URL` explicitly**; `verify_db.py`'s fallback is `localhost:5432`
(the legacy corrupted corpus) and it does a sentinel insert+delete, not a read-only probe.

```bash
# Dump the dnd schema (corpus) from the CORRECT local DB (:5433):
pg_dump "postgresql://rag:rag_dev_change_me@localhost:5433/game_guide_ai" \
  -Fc --schema=dnd -f corpus-dnd.dump

# No local pg_dump? Use the running pg17 container's client and redirect stdout to
# a host file (exact server version; inside the container Postgres is on 5432, not
# the 5433 host mapping). Redirecting avoids an in-container path + docker cp — and
# on Windows Git Bash it also sidesteps MSYS path translation mangling `-f /tmp/...`:
#   docker exec game-guide-ai-vector-db pg_dump \
#     "postgresql://rag:rag_dev_change_me@localhost:5432/game_guide_ai" \
#     -Fc --schema=dnd > corpus-dnd.dump      # NB: no -t, it would corrupt the binary dump

# Restore DATA ONLY through the Auth Proxy (started in step 3, port 6543).
# $PROXY is set in step 3 — re-export it if this is a fresh shell. Unset, it is
# an empty DSN, and pg_restore loads 9,067 rows into a LOCAL database instead.
# The dnd.chunks table + indexes already exist (init/02 applied in step 3), so a
# full restore would collide on CREATE ("already exists"). --data-only loads just
# the 9,067 rows into the existing table.
#
# IMPORTANT: use a pg_restore at least as new as the pg17 pg_dump that wrote the
# archive, or you get "unsupported version (1.16) in file header". Cloud Shell's
# bundled client is older, so run the restore via the matching pg17 image
# (--network host lets it reach the proxy on 127.0.0.1:6543):
docker run --rm --network host -v ~/corpus-dnd.dump:/dump:ro pgvector/pgvector:pg17-bookworm \
  pg_restore --no-owner --data-only --dbname="$PROXY" /dump

# Verify with psql — version-independent, and needs no psycopg (Cloud Shell's
# system python lacks it, so `python vector-db/verify_db.py` would ModuleNotFound):
psql "$PROXY" -tAc "select count(*) from dnd.chunks;"   # → 9067
# Optional kNN smoke test (needs psycopg): uv run --with 'psycopg[binary]' --with pgvector \
#   env DATABASE_URL="$PROXY" PYTHONUTF8=1 python vector-db/verify_db.py
```

## 7. First locked deploy (Checkpoint D)

```bash
# Real deploy (preview first with --dry-run):
bash scripts/deploy.sh --dry-run
bash scripts/deploy.sh game-guide-ai "$(git rev-parse --short HEAD)"
```

> **Cloud Shell: `docker push` refused?** Pushes to `*-docker.pkg.dev` from Cloud
> Shell can fail at the TCP level (`dial tcp ...:443: connect: connection refused`)
> even with credentials correctly registered (hit 2026-07-25, twice, different
> Google IPs). Bypass Cloud Shell's push path by building server-side with Cloud
> Build, then run the `gcloud run deploy` step from `deploy.sh --dry-run` manually:
>
> ```bash
> IMAGE="us-central1-docker.pkg.dev/$PROJECT/game-guide-ai/game-guide-ai:$(git rev-parse --short HEAD)"
> cat > /tmp/cloudbuild.yaml <<EOF
> steps:
> - name: 'gcr.io/cloud-builders/docker'
>   args: ['build', '-f', 'Dockerfile.cloud', '-t', '${IMAGE}', '.']
> images: ['${IMAGE}']
> EOF
> gcloud builds submit --config /tmp/cloudbuild.yaml .
> ```
>
> (CI is unaffected — GitHub runners push over a different network path.)

**Verify the lock and the app:**

```bash
SVC_URL=$(gcloud run services describe game-guide-ai --region="$REGION" --format='value(status.url)')

# Compare the anonymous response with the authenticated success below.
# A 404 is inconclusive. Check the route, default URL and ingress settings.
curl -s -o /dev/null -w '%{http_code}\n' "$SVC_URL/health/ready"       # expected: 403
```

> **Human operators: verify via the proxy, not a raw identity-token curl.**
> `curl -H "Authorization: Bearer $(gcloud auth print-identity-token)"` works from a
> **service account** (what CI uses in step 8), but a **user** account mints a token
> whose audience doesn't match the service URL, so Cloud Run rejects it (you get the
> same 403/404). Use `gcloud run services proxy`, which authenticates correctly:

```bash
# Full chat round-trip through the authenticated proxy:
gcloud run services proxy game-guide-ai --region="$REGION"   # → http://127.0.0.1:8080
# In Cloud Shell: Web Preview → port 8080. Append /health/ready for {"ready":true,"migrations":"current"}.
```

Ask a Sage-channel question in the proxied browser — a grounded answer with
citations from Cloud SQL confirms Checkpoint D. Cold start builds the corpus
vocabulary first, so the first `/health/ready` may read `ready:false` for ~20-30s.

**Optional HTTP startup probe.** The pilot uses Cloud Run's default TCP startup
probe on `--port`. A container-local HTTP probe can also check that FastAPI is
responding. It uses the HTTP status only, so a degraded instance can pass.
The deployment verifier reads the JSON body to check application readiness.
To configure the startup probe, add the following to the service definition.

```yaml
# in `gcloud run services describe game-guide-ai --format=export > svc.yaml`, under the container:
startupProbe:
  httpGet: { path: /healthz, port: 8000 }
  periodSeconds: 5
  failureThreshold: 48   # 240 s: a start may apply migrations, or wait up to 150 s for another instance's run
# then: gcloud run services replace svc.yaml
```

## 8. CI auto-deploy via Workload Identity Federation (Checkpoint E)

The `deploy` job in `.github/workflows/ci.yml` is already wired (WIF auth +
`id-token: write`). It stays dormant until these exist:

**Select the project explicitly.** Cloud Shell carries whatever project was last
selected, and none of the `iam` commands below take `--project`. Creating the
pool in the wrong project is silent — it succeeds.

```bash
export PROJECT=game-guide-ai-cloud REGION=us-central1
gcloud config set project "$PROJECT"

# §1 enables iamcredentials + sts; these two are additionally required here.
gcloud services enable iam.googleapis.com cloudresourcemanager.googleapis.com
```

```bash
# Pool + provider. The trust condition is deliberately narrow — see below.
REPO_ID=1223937247          # jupes/game-guide-ai   (gh api repos/jupes/game-guide-ai --jq .id)
OWNER_ID=58599529           # jupes                 (gh api repos/jupes/game-guide-ai --jq .owner.id)
WORKFLOW_REF="jupes/game-guide-ai/.github/workflows/ci.yml@refs/heads/master"

gcloud iam workload-identity-pools create github --location=global --display-name="GitHub"
gcloud iam workload-identity-pools providers create-oidc github \
  --location=global --workload-identity-pool=github \
  --display-name="GitHub OIDC" \
  --attribute-mapping="google.subject=assertion.sub,attribute.repository_id=assertion.repository_id" \
  --attribute-condition="assertion.repository_id=='${REPO_ID}' && assertion.repository_owner_id=='${OWNER_ID}' && assertion.ref=='refs/heads/master' && assertion.workflow_ref=='${WORKFLOW_REF}' && assertion.environment=='production'" \
  --issuer-uri="https://token.actions.githubusercontent.com"

# Deploy service account. run.admin + artifactregistry.writer are project-wide;
# cloudsql.client lets it attach the instance at deploy time.
gcloud iam service-accounts create gha-deployer --display-name="GitHub Actions deployer"
DEPLOYER="gha-deployer@${PROJECT}.iam.gserviceaccount.com"
for r in run.admin artifactregistry.writer cloudsql.client; do
  gcloud projects add-iam-policy-binding "$PROJECT" --member="serviceAccount:$DEPLOYER" --role="roles/$r"
done

# actAs, scoped to the ONE runtime SA — not project-wide. Project-wide
# iam.serviceAccountUser would let the deployer run code as any service account
# in the project, including any future one with broader rights.
PROJECT_NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
RUNTIME_SA="${PROJECT_NUMBER}-compute@developer.gserviceaccount.com"
gcloud iam service-accounts add-iam-policy-binding "$RUNTIME_SA" \
  --member="serviceAccount:$DEPLOYER" --role=roles/iam.serviceAccountUser

POOL=$(gcloud iam workload-identity-pools describe github --location=global --format='value(name)')
gcloud iam service-accounts add-iam-policy-binding "$DEPLOYER" \
  --role=roles/iam.workloadIdentityUser \
  --member="principalSet://iam.googleapis.com/$POOL/attribute.repository_id/${REPO_ID}"
```

**Why the condition is this long.** `assertion.repository=='jupes/game-guide-ai'`
trusts a *name*, and it trusts every workflow on every branch in that repo.
Names are reassignable — transfer or rename the repo and the string can be
claimed by someone else — so the binding keys on `repository_id`, which is
immutable. The rest narrows *who inside the repo* may deploy: `master` is
currently unprotected and the `production` environment has no protection rules,
so without `ref` + `workflow_ref` + `environment` pins, any workflow file on any
pushed branch could mint a token with `run.admin`. Those four claims are all in
GitHub's OIDC token. The cost is that changing the workflow filename, the
default branch, or the job's `environment:` breaks deploys until this condition
is updated — which is the intended trade.

**The runtime identity is a different principal.** `deploy.sh` passes no
`--service-account`, so the container runs as the default compute SA, and roles
granted to `gha-deployer` do nothing for it. It needs its own:

```bash
# Cloud SQL: project-level.
gcloud projects get-iam-policy "$PROJECT" --flatten='bindings[].members' \
  --filter="bindings.members:${RUNTIME_SA}" --format='value(bindings.role)' | sort
#   → must include roles/cloudsql.client (roles/editor subsumes it on older projects)

# Secrets: granted per-secret in §4, so they do NOT appear above. Guarded with
# `describe` because a secret created by an earlier pass of §4 may simply not
# exist yet — `session-secret` was added to §4 with auth, after the first run of
# it, and a bare get-iam-policy on a missing secret just errors.
for s in openai-api-key database-url session-secret; do
  if gcloud secrets describe "$s" >/dev/null 2>&1; then
    echo "$s -> $(gcloud secrets get-iam-policy "$s" --flatten='bindings[].members' \
      --filter="bindings.members:${RUNTIME_SA}" --format='value(bindings.role)' | tr '\n' ' ')"
  else
    echo "$s -> MISSING (create it: §4)"
  fi
done
#   → each must EXIST and show roles/secretmanager.secretAccessor

# A missing secret is not a soft failure: `gcloud run deploy --set-secrets`
# refuses to deploy against one, so the CI job fails at the deploy step.

# Grant whatever is missing:
gcloud projects add-iam-policy-binding "$PROJECT" \
  --member="serviceAccount:${RUNTIME_SA}" --role=roles/cloudsql.client
```

Then set on the GitHub repo (Settings → Secrets and variables → Actions):

| Kind | Name | Value |
|------|------|-------|
| Variable | `DEPLOY_TARGET` | `game-guide-ai` |
| Secret | `GCP_WIF_PROVIDER` | the provider resource name (`.../providers/github`) |
| Secret | `GCP_DEPLOY_SA` | `gha-deployer@game-guide-ai-cloud.iam.gserviceaccount.com` |

**Set the two secrets before the variable.** The WIF steps are gated on a *secret*,
and the `secrets` context cannot gate a job — so `DEPLOY_TARGET` alone starts a run
with no credentials that fails at `docker push`.

Merge to `master` → the `deploy` job authenticates via WIF and runs `deploy.sh`,
then `scripts/verify_deploy.py` confirms that the image serves 100% of traffic.
CI mints a fresh deployer ID token with the service's canonical URL as its audience.
It calls `/health/ready` at that URL and allows up to 90 seconds for HTTP 200 with
`ready: true` and `migrations: "current"`. A 401 or 403 fails immediately. Check
the audience and the deployer's `run.routes.invoke` permission if that happens.
After readiness passes, the same identity fetches the landing page, workspace,
and player table. Each must serve its expected HTML shell with one
`Permissions-Policy` header matching the default device denial, including
`microphone=()`. The check reads the documents without starting a browser.
Cloud Run reserves some paths ending in `z`. In the first deployed probe,
the authenticated request returned 404 for `/healthz` throughout the 90-second window.
Use `/health/ready` for external requests. Container-local probes can still
use `/healthz`. [Cloud Run reserved paths](https://docs.cloud.google.com/run/docs/known-issues#reserved-url-paths)
`/health/ready` reports the instance's current migration state. After a startup
database outage, a store-dependent request triggers recovery. An idle revision
that stays degraded throughout the probe fails verification.
Until `DEPLOY_TARGET` exists the job is **skipped**,
not green (`x5bz.1.7` — a green deploy job used to mean nothing at all).
Watch: `gh run watch` and `gcloud run revisions list --service game-guide-ai --region "$REGION"`.

`ci.yml` also declares `workflow_dispatch`, so once the three settings above
exist the same deploy is available on demand: Actions → CI → *Run workflow*, or
`gh workflow run ci.yml --ref master`. A manual run deploys **only from
`master`**: the `deploy` job's `if:` requires `github.ref == 'refs/heads/master'`,
so a run on any other ref tests without deploying — the job is skipped instead
of running and failing at authentication. That guard is for accidents, not a
replacement for the `ref` pin in the trust condition above: a branch can edit
its own copy of `ci.yml`, so the WIF condition stays the security boundary.

### Verify a deploy actually landed by hand

`scripts/verify_deploy.py` now runs this check automatically on every deploy
(`x5bz.1.7`). The steps below are the manual equivalent — for an ad-hoc check,
or when diagnosing a deploy that the automated gate flagged.

Three separate questions: is the new revision *ready*, is it *taking traffic*,
and is it the *code you think*. Check all three — a revision can be Ready at 0%.

```bash
gcloud run services describe game-guide-ai \
  --project="$PROJECT" --region="$REGION" \
  --format='yaml(status.latestCreatedRevisionName,status.latestReadyRevisionName,status.traffic)'
```

`latestCreated` == `latestReady`, and that revision at `percent: 100`. If created
and ready differ, the new revision failed to start and the old one is still
serving.

Then ask the running service what code it is. `gcloud run services proxy`
authenticates as you, so this works while the service is still IAM-locked —
which is the point: verify *before* opening ingress. **The proxy blocks, so use
two terminals:**

```bash
# Terminal 1 — stays in the foreground
gcloud run services proxy game-guide-ai --project="$PROJECT" --region="$REGION"

# Terminal 2
curl --fail --silent http://127.0.0.1:8080/health/ready | jq -e '.ready == true and .migrations == "current"'
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/auth/me   # 401 = auth build
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8080/openapi.json   # 404 = API docs hidden
```

`401` (not `404`) on `/auth/me` means the auth build is serving. `404` on
`/openapi.json` means the API docs are off, as they must be on Cloud Run
(`agent-forge-harness-ust7`): `RAG_API_DOCS_ENABLED` is for a local run only,
and the service ignores it wherever `K_SERVICE` is set. Only then go to
§9 and restore unauthenticated invocation.

## 9. Open ingress (DEFERRED — `x5bz.1.6`)

**Do not run this until invite auth (`x5bz.2`) has shipped.** Opening ingress
before app-level auth exposes the full-corpus app publicly and violates the
licensing posture (`x5bz.5`). When auth is live and verified:

```bash
gcloud run services add-iam-policy-binding game-guide-ai \
  --region="$REGION" --member=allUsers --role=roles/run.invoker

# Confirm — the same check §10 step 1 uses:
gcloud run services get-iam-policy game-guide-ai --region "$REGION" \
  --format='value(bindings.members)' | grep -q allUsers \
  && echo "public invoke intact" || echo "still IAM-LOCKED"
```

Opening ingress is an **IAM binding**, not a service setting.
`--allow-unauthenticated` is sugar on `gcloud run deploy`, which expands to this
same binding; `gcloud run services update` rejects it outright
(`unrecognized arguments`). Granting `roles/run.invoker` to `allUsers` is the
form that works against an already-deployed service, and it is what makes the
Google front end stop returning 403 before a request ever reaches the app.

Public *invoke* is not public *access*: every endpoint still requires a session,
which is the whole point of gating this behind `x5bz.2`. `deploy.sh` never
requests either form — the guard test keeps `--allow-unauthenticated` out of it.

**It stays open across later deploys.** `deploy.sh` defaults to
`ACCESS=preserve` and passes no IAM flag at all, so shipping code — or the
incident-response redeploy in §10 — leaves this binding
untouched. It used to hardcode `--no-allow-unauthenticated`, which would have
quietly re-locked the service on the next CI push and handed every tester an
edge 403 with no login page behind it. `preserve` deliberately does **not** read
the current mode back first: every way that read can fail (transient API error,
expired credential, missing permission) looks identical to "no such service",
and acting on that would re-lock a live public service. To re-close
deliberately: `ACCESS=locked bash scripts/deploy.sh …`.

### Before you run it: the ingress + proxy-hop pair

Opening ingress makes `/auth/login` reachable by anyone, so its rate limiting has
to be keying on something real. Two settings have to agree, and getting either
wrong is silent:

1. **Ingress stays restricted to Google's front end** — `--ingress all` means
   "all *via the run.app front end*", which is what we want; it must **not** be
   `internal` (testers can't reach it) and the container must not be reachable by
   any path that bypasses that front end. A caller who can reach the container
   directly becomes the "trusted" hop and can write the whole
   `X-Forwarded-For` chain themselves.
2. **`AUTH_TRUSTED_PROXY_HOPS` matches the topology** — `deploy.sh` defaults
   to `1` for the Cloud Run front end. The [domain cutover](deploy-custom-domain.md#frontend-configuration-and-final-cutover)
   sets the verified apex count alongside restricted ingress. Use `0` for a
   deployment with nothing in front. Too high and the limiter starts trusting
   caller-supplied entries (an attacker rotates them for unlimited budget); left
   at `0` behind a proxy, every tester shares one bucket.

### Verify it — behaviorally, not by reading a log

A request log only shows what **Google** observed (`httpRequest.remoteIp`); it
never shows the value `client_source()` picked out of the `X-Forwarded-For`
chain, and hop counts of 0, 1 or a badly wrong value all produce
identical-looking entries. The check has to be behavioral:

```bash
SVC_URL=$(gcloud run services describe game-guide-ai --region="$REGION" --format='value(status.url)')
python scripts/verify_auth_throttle.py "$SVC_URL"
```

It sends attempts that differ **only** in a spoofed `X-Forwarded-For` (rotating
the email too, so the account limiter can't be what trips) and reports through
its exit status:

| Exit | Verdict | Meaning |
|---|---|---|
| `0` | **PASS** | A 429 carrying the app's `X-Auth-Throttled` marker. The spoofed values shared one budget, so the key is not caller-controlled |
| `1` | **FAIL** | The whole budget spent, all 401s. Each spoof bought its own budget — the hop count reaches past the trusted entries into caller-written text, or ingress can be bypassed |
| `2` | REFUSE | The attempt count can't exhaust the derived budget, so a FAIL would be meaningless. Nothing is sent |
| `3` | ABORT | Something unexplained (403, 422, 5xx, or a 429 **without** the marker). Inconclusive — never a pass |

The marker is why a bare 429 isn't enough: **Cloud Run returns 429 itself when
no instance is available**, which is indistinguishable by status code, so
accepting any 429 would certify the proxy configuration on the strength of a
transient platform response. Only the header the app sets counts, and an
unmarked 429 aborts. (`tests/test_throttle_verifier.py` pins all of these.)

The run spends your own source budget for `AUTH_RATE_LIMIT_WINDOW_S` (5 min) and
then decays; nothing to clear.

That test can't tell hops `0` from hops `1` — both resist spoofing, but `0`
collapses every tester into one shared bucket. For that half, compare the key the
service *derived* against the address Google *observed*.

Those are two different log entries: the throttle line is an application log
(`jsonPayload`), while `httpRequest.remoteIp` belongs to Cloud Run's separate
request log. A single query over one of them cannot show both — join them by
**trace**, which the service now emits on the structured entry:

```bash
# 1. the derived key + the trace of the request it came from
gcloud logging read \
  'resource.type="cloud_run_revision" AND jsonPayload.message="auth attempt throttled"' \
  --project "$PROJECT" --limit 1 --format='value(jsonPayload.source, trace)'
# -> 203.0.113.7   projects/<PROJECT>/traces/<TRACE_ID>

# 2. the request entry for that same trace
gcloud logging read \
  'logName:"run.googleapis.com%2Frequests" AND trace="projects/'"$PROJECT"'/traces/<TRACE_ID>"' \
  --project "$PROJECT" --limit 1 --format='value(httpRequest.remoteIp)'
# -> 203.0.113.7
```

The two must be equal. If they differ, `AUTH_TRUSTED_PROXY_HOPS` is reading the
wrong position in the chain. If entries from **different** testers' networks all
report the same `jsonPayload.source`, the hop count is too low and everyone is
sharing one budget.

(The trace field needs `GCP_PROJECT`, which `deploy.sh` sets. Without it the
entry still carries a bare trace id — searchable, just not auto-correlated.)

## 10. Incident — a leaked invite or a compromised account

**Set the shell up first.** Every command below reads `$PROXY`, and the failure
is silent: unset, it is an empty DSN, so `psql` connects to whatever local
database it finds and `admin_invites` falls back to the local development DSN.
Both then report success — against the wrong database, with production access
left exactly where it was.

```bash
export PROJECT=game-guide-ai-cloud REGION=us-central1
cloud-sql-proxy "$PROJECT:$REGION:game-guide-ai" --port 6543 &   # if not already up

export PROXY="postgresql://postgres:<PW>@localhost:6543/game_guide_ai"   # as in §3
export DATABASE_URL="$PROXY"    # what `python -m service.admin_invites` reads
export SVC_URL="$(gcloud run services describe game-guide-ai \
  --region="$REGION" --format='value(status.url)')"

# Prove you are on Cloud SQL before touching anything:
psql "$PROXY" -tAc 'select current_user, current_database();'   # → postgres|game_guide_ai
```

`postgres` is the discriminator — the local development DSN connects as `rag`.
Run `admin_invites` from the repo root.

An invite that has **not** been redeemed — revoke it and you are done:

```bash
python -m service.admin_invites revoke <token>
```

If it *was* redeemed, the account exists, and the order below is load-bearing.
`require_session` validates at the **start** of a request, so a request already
admitted keeps its authorization for as long as it runs — up to Cloud Run's
`--timeout` (300s). Deleting first leaves exactly that window for an in-flight
`/chat` or upload to write rows after the cleanup.

**1. Cut off access.** Rotate the signing secret and redeploy; every session
cookie becomes unverifiable, so no *new* request can authenticate.

```bash
openssl rand -base64 48 | tr -d '\n' | gcloud secrets versions add session-secret --data-file=-
bash scripts/deploy.sh game-guide-ai "$(git rev-parse --short HEAD)"
```

This logs **everyone** out — stateless cookies have no server-side revocation —
so the other testers must still be able to reach the login screen. `deploy.sh`
defaults to `ACCESS=preserve` and leaves the IAM mode alone precisely so this
mid-incident redeploy cannot also revoke invocation and turn every session into
an edge 403 with no login page behind it. Confirm:

```bash
gcloud run services get-iam-policy game-guide-ai --region "$REGION" \
  --format='value(bindings.members)' | grep -q allUsers \
  && echo "public invoke intact" \
  || echo "IAM-LOCKED — testers cannot reach the login page"
```

(Before §9 opens ingress the service *is* IAM-locked, and that second line is
the correct state.)

**2. Drain.** Traffic allocation is the signal, not readiness: a retired
revision normally stays `Ready` at 0%, so one still taking every request looks
identical to one taking none.

```bash
gcloud run services describe game-guide-ai --region "$REGION" \
  --format='value(status.traffic[].revisionName, status.traffic[].percent)'
```

Wait for the new revision at 100% and the old at 0 (or gone) **before** starting
the clock — requests the old revision already admitted may still be running.

```bash
sleep 360   # > --timeout, counted from the 100% cutover, not from the deploy
```

**3. Delete.** Now nothing can write on the account's behalf.

```bash
psql "$PROXY" -c "DELETE FROM auth.users WHERE lower(email) = lower('them@example.com');"
```

One statement suffices: `chat.conversations.user_id` references `auth.users`
`ON DELETE CASCADE`, and messages/attachments cascade from conversations, so the
content goes too. `auth.invites.used_by` is `ON DELETE SET NULL` — the invite row
survives as the audit trail that its token was spent, it just forgets who.

Those keys are also the backstop for step 1: a write that slips through anyway is
rejected by the database rather than silently recreating an ownership row for a
user id that no longer exists. Verify:

```bash
psql "$PROXY" -c "SELECT count(*) FROM chat.conversations c
                    LEFT JOIN auth.users u ON u.id = c.user_id
                   WHERE u.id IS NULL;"   -- expect 0
```

Conversations predating the ownership table are the one exception the cascade
cannot reach (their messages have no owner row, which is why the constraint is
`NOT VALID`). That is pre-auth data, not this account's.

**An account with a linked Google account** (`auth.identities`, section 14) has a
second way in that rotating `session-secret` does not touch: signing in with Google
mints a fresh session. If the Google account itself is compromised, cut it off
*before* step 1, or the attacker signs straight back in after the rotation:

```bash
psql "$PROXY" -c "DELETE FROM auth.identities WHERE user_id = <id> AND provider = 'google';"
```

(Or turn the feature off for everyone: section 14, "Turn it off".) The account's
password, if it has one, is unaffected; a Google-only account (`has_password = false`)
is then unreachable until step 3 deletes it.

## 11. A tester forgot their password

**There is no password reset.** It needs outbound email, which the pilot does
not have, and there is no admin reset command. Minting a second invite does not
help on its own: signup rejects an email that already has an account
(`EmailTaken`, 409). The invite remains unused, but it cannot create a second
account with that email until the old account is deleted.

Recovery is **delete the account, then re-invite** — and it is destructive. Set
the shell up as in §10 first; `$SVC_URL` matters here because `--base-url`
otherwise defaults to `http://localhost:8000` and mints a link to nowhere.

```bash
# 1. Delete. This CASCADES: their conversations, messages and attachments go too.
psql "$PROXY" -c "DELETE FROM auth.users WHERE lower(email) = lower('them@example.com');"

# 2. Mint a fresh invite for the same person (--role dm to restore GM access).
python -m service.admin_invites create --role player --base-url "$SVC_URL"
```

They sign up again with the same email — now unused — and start with empty
history. Tell them that before you do it.

No secret rotation and no drain here: this is a cooperative user, not an
adversary with a live session, so there is nothing to race. If you are *not*
sure the account is uncompromised, treat it as §10 instead.

A tester who has **linked Google** (section 14) does not need this: they can sign in
with Google instead of a reset. A tester who signed up **with Google** has no password
to forget, so there is nothing to recover; if they lose that Google account, the
recovery is this section (delete, then re-invite).

## 12. The job scheduler (DEFERRED — `1kg.9.5`)

**Documentation only until `1kg.9.5`. UNVERIFIED: none of these commands has
been run.** `1kg.9.5` runs these steps, in this order (RT-15), and checks each
flag and log field against the current `gcloud` and Cloud Logging references as
it does. While `JOB_SCHEDULER_SECRET` is unset, `POST /internal/jobs` answers
exactly what a path that does not exist answers — to everyone.

**What waits for it.** The service registers its job kinds in `_build_stores`
(`service/app.py`) — on this build a campaign's reconciliation, a table
session's expiry and a session's dividers — and runs them only while it serves a
request: when the transaction that enqueued a job commits, after a response
(`run_after_response`), and from the request hook after a signed-in request
(`docs/migrations.md` §4, "Who runs jobs"). Until this job exists, anything that
falls due while no signed-in request reaches the service waits for the next one:
the expiry job of a table session (readers already treat the session as over at
`expires_at`, SEC-42; the job triggers what follows), and every retry of a job
that failed.

The route runs the job outbox for a quiet service: up to 20 due jobs per call,
starting none after 30 s and interrupting none, answering only `{"ran",
"failed", "remaining"}`. It is never proxied by a public front end — Cloud
Scheduler calls the service's own `run.app` URL.

### How the call is authenticated

| Credential | Sent as | Checked by | Standing |
|---|---|---|---|
| the scheduler's identity, the `job-scheduler` service account (step 3) | an OIDC token Cloud Scheduler mints for every call, audience = the service URL | **Cloud Run IAM** (`roles/run.invoker`), while the service is IAM-locked. Once §9 grants invoke to `allUsers`, IAM no longer requires it | lasting: `1kg.9.5` verifies it in the application, and then it replaces the header |
| the shared secret `JOB_SCHEDULER_SECRET` (step 1) | the header `X-Job-Scheduler-Secret`, exactly once | **the application**, in constant time. Unset, under 32 characters, wrong, sent twice, or on any method but `POST`, and the route does not match at all | **INTERIM** |

**The header is interim.** Cloud Scheduler stores its value in the job's
configuration, readable by anyone who can read the job. After §9 it is also the
**only** thing that authenticates the call, until `1kg.9.5` verifies the OIDC
token in the application. That verification needs the service account below to
exist first, which is why the header comes first.

```bash
# 0. The API. It is not in §1's list:
gcloud services enable cloudscheduler.googleapis.com

# 1. The secret, and the runtime SA's read access to it (like §4's):
openssl rand -base64 48 | tr -d '\n' | gcloud secrets create job-scheduler-secret --data-file=-
gcloud secrets add-iam-policy-binding job-scheduler-secret \
  --member="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com" \
  --role=roles/secretmanager.secretAccessor

# 2. deploy.sh passes it: add JOB_SCHEDULER_SECRET=job-scheduler-secret:latest to
#    its --set-secrets list (1kg.9.5 edits deploy.sh and its guard test), deploy.
#    Fewer than 32 characters and the service refuses it: the route stays missing.

# 3. A service account for the scheduler, allowed to invoke the service — the
#    service is IAM-locked until §9, and its OIDC token is also what 1kg.9.5
#    will verify in the application. Step 4 needs iam.serviceAccounts.actAs on
#    this one account (an owner has it; §8's CI deployer does not need it):
gcloud iam service-accounts create job-scheduler --display-name="Cloud Scheduler: /internal/jobs"
gcloud run services add-iam-policy-binding game-guide-ai --region="$REGION" \
  --member="serviceAccount:job-scheduler@${PROJECT}.iam.gserviceaccount.com" --role=roles/run.invoker

# 4. The job: every ten minutes (RT-15; the first three jobs are free).
SERVICE_URL=$(gcloud run services describe game-guide-ai --region "$REGION" --format='value(status.url)')
gcloud scheduler jobs create http game-guide-ai-jobs --location="$REGION" \
  --schedule="*/10 * * * *" --http-method=POST --uri="$SERVICE_URL/internal/jobs" \
  --headers="X-Job-Scheduler-Secret=$(gcloud secrets versions access latest --secret=job-scheduler-secret)" \
  --oidc-service-account-email="job-scheduler@${PROJECT}.iam.gserviceaccount.com" \
  --oidc-token-audience="$SERVICE_URL" --attempt-deadline=120s
```

The attempt deadline outlasts the route's 30 s budget and a cold start (§7), and
stays inside Cloud Run's 300 s request timeout (`deploy.sh --timeout`). Cloud
Scheduler does not retry a failed attempt by default; the next tick is the
retry, and a missed tick loses nothing, because the rows are the record.

### Verify it

```bash
gcloud scheduler jobs run game-guide-ai-jobs --location="$REGION"
# then its attempt in the scheduler's log (below): HTTP status 200.

# A caller without the secret must get exactly what a missing path gets.
# IAM-locked (before §9), through the authenticated proxy of §7:
gcloud run services proxy game-guide-ai --region="$REGION"      # terminal 1 → http://127.0.0.1:8080
curl -s -i -X POST http://127.0.0.1:8080/internal/jobs           # terminal 2: the same status
curl -s -i -X POST http://127.0.0.1:8080/nope                    # and body as this
# After §9, the same pair against "$SERVICE_URL" directly.
```

**Rotating the secret.** Each instance reads `job-scheduler-secret:latest` when
it starts, and the job sends the header it was last given, so no order of the
steps avoids a gap: until both sides hold the new value, calls are refused (the
`404` below) and run nothing. That is harmless — the rows wait for the next call
and for the request hook — so keep the gap short and confirm its end. Add a
version (step 1, with `versions add` in place of `create`); redeploy, so that
every instance starts on it; set the job's header (`gcloud scheduler jobs update
http game-guide-ai-jobs --location="$REGION"
--update-headers="X-Job-Scheduler-Secret=…"`); then run the job once and see a
200.

### Observing it

Cloud Scheduler logs each attempt's HTTP status, not its body. What each status
means, from the route's side:

| Status | What it means | What to do |
|---|---|---|
| `200` | The route ran. The body is `{"ran": n, "failed": m, "remaining": true/false}`, counts only. `ran: 0, remaining: true` is also what an instance answers at once when it is already running job work, or has no free database connection | Nothing. A batch that stopped with work `remaining` goes on at the next tick, and the request hook runs jobs between ticks |
| `503` | `{"detail": "jobs unavailable"}`: this instance cannot run jobs now. It has no database yet (it started during an outage; the call itself looks again, rationed like every getter), its schema is one this build refuses, the database went away during the call (a WARNING line below), or something failed around a job (an ERROR line below) | `/health/ready` (through the §7 proxy before §9) shows `migrations`; the service's log shows the line; then §3's instance |
| `404` | The service answers the same way as a missing path with or without the UI installed. The scheduler secret is unset, shorter than 32 characters, or differs from the job's header | Compare the job's header with the secret version the revision reads. Follow "Rotating the secret" above |
| `403` | Google's front end refused the OIDC token before the service saw it: the `job-scheduler` account lacks `roles/run.invoker` on the service, or the audience is not the service URL | Step 3; step 4's `--oidc-token-audience` |
| deadline exceeded | The call outlived `--attempt-deadline`, usually on a cold instance whose start waited for another instance's migrations (§7) | Nothing unless it repeats. Jobs are at-least-once with a lease, so whatever ran is recorded or runs again |

```bash
# The scheduler's attempts, newest first:
gcloud logging read \
  'resource.type="cloud_scheduler_job" AND resource.labels.job_id="game-guide-ai-jobs"' \
  --project "$PROJECT" --freshness=1d --limit 20 \
  --format='table(timestamp, httpRequest.status, jsonPayload.status)'

# What the job path wrote in the service's own log:
gcloud logging read \
  'resource.type="cloud_run_revision" AND resource.labels.service_name="game-guide-ai" AND textPayload:"jobs: "' \
  --project "$PROJECT" --freshness=1d --limit 50 --format='value(timestamp, textPayload)'
```

The job path writes one line per event, and only a kind, a job id, an attempt
count, an exception class and a SQLSTATE — never a payload, a message or a
driver's text (SEC-20). They are plain lines, so they land in `textPayload`:

| Line | Level | What it means |
|---|---|---|
| `jobs: <kind> #<id> failed on attempt <n> (<Class>)` | WARNING | A handler raised. The job is retried after 5 s, 10 s, 20 s … capped at an hour. Every kind this build registers retries until it succeeds, so a failing job shows as this line coming back with a rising `<n>` |
| the same line ending `; giving up` | WARNING | A kind with a finite `max_attempts` ran out: its row stays, with `dead_at` set (no kind of this build has one) |
| `jobs: database unavailable (<Class>, SQLSTATE <code>); backing off` | WARNING | A claim met an outage. The hook waits 30 s before it asks again; a scheduler call answers `503` |
| `jobs: the attempt failed (<Class>)` | ERROR | Something else failed around a job, outside any handler. A defect: file it with the class |
| `jobs: the request hook failed (<Class>)` | ERROR | The hook itself failed, after its response had been sent. A defect: file it with the class |
| `jobs: no database connection came free; attempt skipped` | INFO — never in the log | Every gate connection was serving a request, so the attempt stepped aside. The image runs `uvicorn` with its default logging, which gives the application's loggers no handler: only WARNING and above reach the log |

The outbox itself, through §3's Auth Proxy. Read-only, and no column here holds
anything a user wrote (migration `0003`: payloads are identifiers, `last_error`
is a class name):

```bash
psql "$PROXY" -c "
  SELECT kind,
         count(*) FILTER (WHERE dead_at IS NULL AND locked_until >= now())              AS running,
         count(*) FILTER (WHERE dead_at IS NULL AND run_after <= now()
                            AND (locked_until IS NULL OR locked_until < now()))         AS due,
         count(*) FILTER (WHERE dead_at IS NULL AND run_after > now())                  AS later,
         count(*) FILTER (WHERE dead_at IS NOT NULL)                                    AS dead,
         max(attempts)                                                                  AS most_attempts,
         min(run_after) FILTER (WHERE dead_at IS NULL)                                  AS oldest
    FROM app.jobs GROUP BY kind ORDER BY kind;"
psql "$PROXY" -c "SELECT kind, last_error, count(*), max(attempts) FROM app.jobs
                   WHERE last_error IS NOT NULL GROUP BY 1, 2 ORDER BY 1, 2;"
```

`due` above zero across several ticks, with `oldest` falling further behind,
means nothing is claiming those rows: the scheduler is not getting through (read
its attempts), or they are of a kind the running build does not register (an
older build leaves a newer build's jobs alone). `most_attempts` climbing on one
kind, with its `last_error`, is a failing handler: the log line above has its
class. A lease lasts 300 s: the job of an instance that stopped mid-run shows as
`running` until then, and is `due` again after it.

## 13. The media bucket (DEFERRED — `1kg.9.5`)

**Documentation only. UNVERIFIED: none of these commands has been run.**
The service reads the media settings at startup. Configuring a store registers
the media jobs, including cleanup after the upload routes are switched off.
The upload routes require `WORKBENCH_MEDIA_ENABLED=true` and ship off by
default (Q-5). Provisioning the bucket and verifying the deployment are tracked
in `1kg.9.5`.

What the bucket must be (media ADR MS-1): **private**, **regional** (the
service's region), **uniform bucket-level access**, **public access
prevention enforced**, **no object versioning**, **soft delete off** (a deleted
asset is gone at once, MS-12; there is no backup, Q-3), and object
administration granted **on this bucket only** to the runtime service account,
never project-wide. Its one lifecycle rule deletes `tmp/` objects older than a
day, the backstop for uploads that never finished and for anything the orphan
reconcile has not reached yet (MS-3).

```bash
# UNVERIFIED — not run. The runtime SA is still the default compute SA (§4).
export MEDIA_BUCKET="${PROJECT}-workbench-media"

# 1. The bucket: regional, private, uniform access, no soft delete.
gcloud storage buckets create "gs://${MEDIA_BUCKET}" --location="$REGION" \
  --default-storage-class=STANDARD --uniform-bucket-level-access \
  --public-access-prevention --soft-delete-duration=0

# 2. No versioning (off by default; stated so a later change is deliberate).
gcloud storage buckets update "gs://${MEDIA_BUCKET}" --no-versioning

# 3. The tmp/ rule: delete after one day.
cat > media-lifecycle.json <<'JSON'
{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 1, "matchesPrefix": ["tmp/"]}}]}
JSON
gcloud storage buckets update "gs://${MEDIA_BUCKET}" --lifecycle-file=media-lifecycle.json

# 4. Object administration on THIS bucket only, for the runtime SA.
gcloud storage buckets add-iam-policy-binding "gs://${MEDIA_BUCKET}" \
  --member="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com" \
  --role=roles/storage.objectAdmin
```

Verify with `gcloud storage buckets describe "gs://${MEDIA_BUCKET}"`: the
location, `uniform_bucket_level_access: true`, `public_access_prevention:
enforced`, no versioning, a soft-delete retention of zero, and the one
lifecycle rule. An unauthenticated `curl` of any object URL must be refused.

**The service side.** The Cloud Storage client is the optional `gcs` extra, so
the default image has none, and a service told `WORKBENCH_MEDIA_STORE=gcs`
without it refuses to start (`MediaStoreNotBuilt`, at startup, whether or not
the database is reachable). The object-store
role is enough: the store creates, reads, lists and deletes objects and never
reads the bucket itself (it switches off the client's own background read of
bucket metadata, `DISABLE_GCS_PYTHON_CLIENT_OTEL_BUCKET_METADATA`). The first
object operation uses the runtime service account. If credentials are
unavailable, uploads return a retryable 503. A later object operation retries
credential lookup while the database and job driver remain available.

```bash
# UNVERIFIED — not run, and only when the owner switches media on (Q-5).
# 5. Build the image with the client: in Dockerfile.cloud's export step, add the
#    extra, e.g. EXTRAS="--extra gcs" (beside the INSTALL_RERANK switch).
# 6. Point the service at the bucket (slice b reads these at startup).
gcloud run services update game-guide-ai --region="$REGION"   --update-env-vars="WORKBENCH_MEDIA_STORE=gcs,WORKBENCH_MEDIA_BUCKET=${MEDIA_BUCKET}"
```

For Compose or a local run against `fake-gcs-server`, the client honours
`STORAGE_EMULATOR_HOST` and uses anonymous credentials. Keep both
`STORAGE_EMULATOR_HOST` and `API_ENDPOINT_OVERRIDE` unset on Cloud Run so
the client sends bucket traffic to the standard Cloud Storage endpoint.

## 14. Sign in with Google (owner steps)

Code: `service/google_oidc.py`, `service/google_signin_api.py`; decisions:
`docs/adr/google-sign-in.md`. **Off until you do the steps below**: until the
variables in step 5 are set, every `/auth/google/*` route answers 404 and no button is
drawn, so merging the code changes nothing a tester can see. Google sign-in is free.

Set the shell up as in §10 (`$PROJECT`, `$REGION`, `$PROXY`, `$SVC_URL`). Placeholders
below are in angle brackets; no real value belongs in a command you save or paste.

**1. Use the same host throughout sign-in.** The browser must be able to reach the
callback on the host where sign-in began. The flow cookie is host-only. A callback
to another Cloud Run alias or from the domain to `run.app` can result in `expired`
with `reason=no_cookie` in the app log. For the [private domain
pilot](deploy-custom-domain.md#frontend-configuration-and-final-cutover), use
`https://realmtavern.com/auth/google/callback` in steps 3 and 5. The IAP service
agent can invoke private Cloud Run on behalf of admitted users. Keep this web
client separate from the IAP client. Public Cloud Run access is unnecessary.

**2. Consent screen** (Google Cloud Console, Google Auth Platform):

- *Branding*: app name `Aetheril`, a support email, a developer contact.
- *Audience*: **External**, publishing status **Testing**. Add each tester's Google
  address as a **test user** (at most 100; anyone else gets "access blocked").
- *Data access*: the scopes `openid` and `.../auth/userinfo.email` only. Both are
  non-sensitive, so no verification review is needed.

**3. OAuth client.** Clients, Create client, **Web application**.
*Authorized redirect URI*: exactly `https://<SERVICE_HOST>/auth/google/callback`.
*Authorized JavaScript origins*: none (we run no Google script). Copy the **client id**
(`<CLIENT_ID>.apps.googleusercontent.com`); the client secret is shown once, so copy it
straight into step 4.

**4. Secret Manager, and the accessor binding, before anything else.** A variable set
in step 5 before this exists makes the next `gcloud run deploy` fail (the old revision
keeps serving, but master's deploy goes red). No echo, no shell history:

```bash
read -rs GOOGLE_SECRET && printf '%s' "$GOOGLE_SECRET" \
  | gcloud secrets create google-oauth-client-secret --data-file=- ; unset GOOGLE_SECRET

PROJECT_NUMBER=$(gcloud projects describe "$PROJECT" --format='value(projectNumber)')
gcloud secrets add-iam-policy-binding google-oauth-client-secret \
  --member="serviceAccount:${PROJECT_NUMBER}-compute@developer.gserviceaccount.com" \
  --role=roles/secretmanager.secretAccessor

# Prints nothing secret; "ok" means the secret exists and you can read it:
gcloud secrets versions access latest --secret=google-oauth-client-secret >/dev/null && echo ok
```

**5. Turn it on** with two GitHub repository **variables** (not secrets: the client id
is in the URL the browser visits; the client secret is never a GitHub secret):

```bash
gh variable set GOOGLE_OAUTH_CLIENT_ID    --body '<CLIENT_ID>.apps.googleusercontent.com'
gh variable set GOOGLE_OAUTH_REDIRECT_URI --body 'https://<SERVICE_HOST>/auth/google/callback'
```

The next deploy from `master` carries them (`scripts/deploy.sh` passes the client
secret as a `--set-secrets` reference to `google-oauth-client-secret`, and the id and
URI as `--set-env-vars`). **Do not** set them with `gcloud run services update` alone:
`--set-env-vars` and `--set-secrets` replace the service's whole set on every deploy,
so the next CI deploy would silently turn the feature off again (the `1kg.9.5`
release-review finding). `deploy.sh` refuses a malformed id or URI, a secret *name* that
looks like a client secret (`GOCSPX-...`), and a deploy environment that carries
`GOOGLE_OAUTH_CLIENT_SECRET` at all: the repository is public, so Actions logs are
public and `run` prints whole commands.

**6. Verify.**

```bash
curl -s -o /dev/null -w '%{http_code}\n' "$SVC_URL/auth/google/available"   # 200 (404 = still off)

# Sign in as a listed test user through an invite link, then:
psql "$PROXY" -c "SELECT provider, user_id, created_at FROM auth.identities;"
psql "$PROXY" -c "SELECT action, decision, reason_code, created_at FROM auth.identity_events ORDER BY id DESC LIMIT 10;"

# The client secret must be in no log. Search the revision's logs for its first six
# characters (typed here, never saved):
gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.service_name="game-guide-ai"' \
  --limit=500 --format='value(textPayload,jsonPayload)' | grep -c '<FIRST_SIX_OF_SECRET>'   # expect 0
```

**Turn it off.** Unset both variables (`gh variable delete ...`) and redeploy: every
Google route 404s and the buttons go. Existing links stay in `auth.identities`, inert,
and password sign-in is unaffected.

**Rotate the client secret.** Add a new secret in the OAuth client (the console allows
two at once), then `printf '%s' ... | gcloud secrets versions add
google-oauth-client-secret --data-file=-`, redeploy (the service reads `:latest` at
start), and disable the old secret in the console.

**Remove one tester's link** (they lost the Google account, or it is compromised; see
also §10): `DELETE FROM auth.identities WHERE user_id = <id> AND provider = 'google';`
There is no unlink in the app. A Google-only account (`has_password = false`) is then
unreachable until you delete it and re-invite (§11).

**Known limitation, until a follow-up lands.** A Google-only account has no password,
so it cannot pass the re-authentication that a seat's Remove and a document's delete
ask for (SEC-40). The UI has no such dialog yet, so nothing visible breaks today, but
**a DM should keep a password and link Google** (sign up with the invite's password
form, then Profile, Link Google account) until Google re-authentication ships.

## 15. GM tools (owner steps)

Code: `service/tool_invocations.py` (availability), `service/document_tools.py` and
`service/card_executors.py` (the executors); setting: `WORKBENCH_ENABLED_TOOLS`
(`config.py`). **Off until you set the repository variable below**: with it unset or
empty the deploy passes nothing, and every tool answers `409 tool_disabled` in the
Workbench. Merging code changes nothing a tester can see.

**Why a repository variable.** `scripts/deploy.sh` passes `--set-env-vars`, which
REPLACES the service's whole environment on every deploy (the `1kg.9.5` finding). A
value set with `gcloud run services update` alone is wiped by the next CI push, so the
list is carried by the deploy job, like the Google id in §14.

**Which ids work today.** The id is the registry's tool id. Only a tool with a
server executor runs; the others are valid ids that stay inert.

Working ids: `npc`, `encounter`, `monster`, `loot`, `names`, `rules`, `hooks`

- `npc` and `encounter` are document tools (`1kg.4.4`): the result is saved into the
  campaign as a document.
- `monster` (a stat block), `loot`, `names`, `rules` (a cited answer from the corpus)
  and `hooks` are card tools (`1kg.4.3`).
- `recap` has no executor yet, so naming it changes nothing (the recap tool follows
  `1kg.4.4`). `portrait` and `map` have no executor either, and both need the
  `image_generation` capability, which is **off**: see the last paragraph.

**Switch tools on** (set the shell up as in §10):

```bash
gh variable set WORKBENCH_ENABLED_TOOLS --body "npc,encounter,monster,loot,names,rules,hooks"
```

then push or re-run the deploy job. The value is a comma list; spaces around an id and
a repeated id are tidied. `scripts/deploy.sh` checks every id against the registry's
tool ids **before** `docker` or `gcloud` runs, and a name it does not know fails the
deploy with exit code 2 naming the variable and listing the valid ids (it never prints
the value you gave: the repository is public, so Actions logs are public). The service
checks the same list at start and refuses to boot on an unknown id, which would make
the deploy fail late, after the image was pushed; the early check is what
prevents that.

**Verify it.** After the deploy, ask the running service what it was given (the proxy
as in §8, or the revision's env):

```bash
gcloud run services describe game-guide-ai --project="$PROJECT" --region="$REGION" \
  --format='yaml(spec.template.spec.containers[0].env)' | grep -A1 'name: WORKBENCH'
```

A tool then runs when a GM asks for it in the Workbench. Each run is a billable model
call and passes the same cost guards, per-user window and pilot-day cap as any
Workbench operation (`docs/ARCHITECTURE.md`, the tool-invocation section).
`docs/ARCHITECTURE.md` also names what a production owner should settle before naming a
tool: E-8's chosen limits, the SEC-39 terms record and the tool's measured quality, latency
and cost result. See [Workbench tool qualification](observability/workbench-tool-eval.md).
There are no production users today, so this is your call; it is recorded here so it is
made on purpose.

**Turn it off.** Unset the variable (`gh variable delete WORKBENCH_ENABLED_TOOLS`) and
redeploy: every tool answers `409 tool_disabled` again. Naming fewer ids switches the
rest off the same way.

**`image_generation` stays off.** `scripts/deploy.sh` has no input for
`WORKBENCH_CAPABILITIES`: it never forwards one, and a stray value in the deploy
environment is ignored. Portrait and map are paid under D-3, so the capability stays off
until `yje.4.1`'s entitlement gate covers them; naming `portrait` or `map` meanwhile
changes nothing, and `image_generation` itself is not a tool id, so it is refused.

## Cost

~$9.4/mo steady state (Cloud SQL `db-f1-micro`), within the $10 cap. Corpus
migration is $0 (no re-embedding). Cloud Run scales to zero between testers.
