# Realm Tavern production domain

Game Guide AI will serve its UI, API, authentication and table streams at
`https://realmtavern.com`. Cloudflare is the registrar and authoritative DNS
provider. Future apps can use named subdomains with their own backend, access
policy and host-only cookies. They can share the same Google load balancer and
IP by adding an explicit host rule, certificate coverage and DNS record when
each app is ready. The first cutover covers only the apex.

## Monthly hosting budget

For an Iowa backend and a project adding its first global forwarding rules,
use this USD estimate for a 31-day month.

| New hosting charge | Basis | Estimate |
| --- | --- | ---: |
| Global external Application Load Balancer | 744 hours × $0.025/hour for the first five global forwarding rules together, including HTTPS and the HTTP redirect | $18.60 |
| Load-balancer data processing, illustrative | 10 GiB combined inbound and outbound × $0.008/GiB | $0.08 |
| Additional load-balancer charges in this example | Before incremental internet data transfer | **$18.68** |

To estimate the total, add $18.68 to the existing project's 31-day forecast,
incremental internet transfer, and any other Realm Tavern hosting. Compare the
result with the owner's monthly ceiling. Use Billing Reports to confirm current
usage and identify expiring credits. An IPv4 address attached to a forwarding
rule has no separate address charge. [Load balancing prices](https://cloud.google.com/load-balancing/pricing) ·
[IP address prices](https://cloud.google.com/vpc/network-pricing#ipaddress)

The pilot runbook describes a $10 budget that can trigger a project billing
detach. In Billing → Budgets & alerts, inspect the project's effective budget,
thresholds and Pub/Sub topic. Confirm whether the billing-killswitch function
is deployed and subscribed. Reconcile an active $10 cutoff with the new limit
before allocating resources. Set an early alert below the agreed ceiling and leave margin for
reporting lag. Budget notifications and automated shutdown can arrive after
charges accrue. [Pilot budget configuration](deploy-gcp.md#5-10-budget--pubsub-kill-switch) ·
[Cloud Billing budgets](https://docs.cloud.google.com/billing/docs/how-to/budgets)

From an authorized Google Cloud Shell, these read-only commands show the
budgets on the project's billing account and the deployed function trigger.
Match the budget's project filter and Pub/Sub topic to the function. Include
account-wide budgets that also cover the project.

```bash
project=game-guide-ai-cloud
billing_account=$(gcloud billing projects describe "$project" --format='value(billingAccountName)')
gcloud billing budgets list --billing-account="${billing_account#billingAccounts/}" --billing-project="$project" \
  --format='yaml(displayName,amount,budgetFilter,thresholdRules,notificationsRule.pubsubTopic)'
gcloud functions describe billing-killswitch --v2 --region=us-central1 \
  --project="$project" --format='yaml(state,eventTrigger.pubsubTopic)'
```

## Install Terraform in Cloud Shell

Check `terraform version -json`. The module requires a Terraform release of
1.5.0 or later in the `terraform_version` field. Some Cloud Shell images ship a placeholder that prints
installation instructions and exits successfully. For Linux x86_64, the block
below installs the tested CLI under the operator's home directory and verifies
the ZIP against the SHA-256 from HashiCorp's signed release manifest. Run it from
the checkout; the subshell preserves the current directory. In later sessions
the `export PATH` line selects the installed binary again.
[HashiCorp release verification](https://developer.hashicorp.com/terraform/tutorials/cli/verify-archive)

```bash
tfdir="$HOME/.local/share/realmtavern/terraform-1.17.3"
mkdir -p "$tfdir" &&
curl -fsSL https://releases.hashicorp.com/terraform/1.17.3/terraform_1.17.3_linux_amd64.zip -o "$tfdir/cli.zip" &&
(cd "$tfdir" && echo 'c020da3e2b9e6ab1484119034bfe4233aa2b1669fc10e2455edded020ccd0510  cli.zip' | sha256sum -c - && python3 -m zipfile -e cli.zip . && chmod 755 terraform) &&
export PATH="$HOME/.local/share/realmtavern/terraform-1.17.3:$PATH" && terraform version -json
```

## Provision from Cloud Shell

Open the project's [regular Cloud Shell](https://console.cloud.google.com/home/dashboard?cloudshell=true&project=game-guide-ai-cloud)
as the operator of `game-guide-ai-cloud`. From the root of a reviewed checkout
of this repository, enter the approved monthly amount in whole US dollars.

```bash
read -rp 'Approved monthly hosting budget (USD): ' monthly_usd
bash scripts/gcp/domain/provision.sh apply "$monthly_usd"
```

The command inspects the existing budget, Pub/Sub trigger and deployment target
before allocating resources. The Budgets API uses `game-guide-ai-cloud` for
request quota. If Google reports `SERVICE_DISABLED`, enable the API with
`gcloud services enable billingbudgets.googleapis.com --project=game-guide-ai-cloud`
and retry. The operator needs `serviceusage.services.use` on the quota project
and `billing.budgets.list` on the linked billing account.
[Google Cloud quota projects](https://docs.cloud.google.com/docs/quotas/set-quota-project)

If the amount is out of date, edit the existing
project budget and rerun. If Compute Engine or IAP needs enabling, it shows
the API command and asks before enabling it. A fresh Terraform plan creates ten resources. Review the
project, names and costs, then type `yes` at the prompt. Use `plan` in place of
`apply` for a read-only cloud preview when the APIs are already enabled.

Use the same Cloud Shell account for subsequent runs. The Terraform state lives
under `~/.local/state/game-guide-ai-cloud/realmtavern-domain/`. Preserve a private
backup of `terraform.tfstate` after an apply. If a run is interrupted, rerun
the same command with the saved state. If the state is missing but resources
already exist, restore the backup or import the existing resources before
continuing. Inspect any partial apply promptly because forwarding rules and
unattached reserved addresses can incur charges.

After apply, copy the printed IPv4 address into Cloudflare as the **DNS only**
apex A record described below. Use the following command to see the address
again and check issuance. Wait for `ACTIVE` for both the certificate and apex.

```bash
bash scripts/gcp/domain/provision.sh status
```

The Terraform backend service requires IAP. It grants no new browser access.
Check the backend's effective IAP grants, including inherited grants. In a
standalone project or for an external tester, configure the backend's custom
OAuth client in the IAP console. Keep the client secret in Google Cloud. For
an eligible organizational account, the Google-managed client suffices.
[IAP OAuth configuration](https://docs.cloud.google.com/iap/docs/custom-oauth-configuration)

To admit the owner as the first tester, confirm the signed-in account is the
intended person. These grants let the IAP service agent invoke this one Cloud
Run service and the named tester reach this one IAP backend.

```bash
project=game-guide-ai-cloud
gcloud auth list --filter=status:ACTIVE --format='value(account)'
read -rp 'Google email to admit to the pilot: ' tester_email
number=$(gcloud projects describe "$project" --format='value(projectNumber)')
gcloud beta services identity create --service=iap.googleapis.com --project="$project" &&
  gcloud run services add-iam-policy-binding game-guide-ai --region=us-central1 \
    --project="$project" --role=roles/run.invoker \
    --member="serviceAccount:service-${number}@gcp-sa-iap.iam.gserviceaccount.com" &&
  gcloud iap web add-iam-policy-binding --project="$project" --resource-type=backend-services \
    --service=realmtavern-backend --role=roles/iap.httpsResourceAccessor --member="user:$tester_email"
```

Check HTTPS and sign in through IAP and the app before distributing links.
The CI readiness path, Scheduler checks and final ingress cutover are below.

## Frontend configuration and final cutover

1. In `game-guide-ai-cloud`, inventory the current forwarding rules, Cloud Run
   ingress, IAM, traffic, CI readiness probe and Scheduler callers. Save the
   current configuration and apex DNS records for rollback. On December 1,
   2026 the apex had no public A or AAAA records and three Cloudflare MX
   records. Refresh the DNS inventory immediately before editing.
2. Create a regional **serverless network endpoint group** in `us-central1`
   targeting the existing `game-guide-ai` service. Attach it to a global
   external Application Load Balancer backend (`EXTERNAL_MANAGED`). Use a
   global static IPv4 address, an HTTPS frontend on 443, a Google-managed
   certificate for `realmtavern.com`, and an HTTP-to-HTTPS redirect on the same
   IP on port 80. Route the exact hostname to the backend and direct other host
   names to the canonical host or reject them. In the apex URL map, match
   both `/internal` and `/internal/*` before the default backend. Return a 303
   redirect to `/` with the query stripped so the public frontend never proxies
   the Scheduler endpoint. Keep CDN caching off for this
   authenticated app. [Google's serverless load balancer setup](https://docs.cloud.google.com/load-balancing/docs/https/setup-global-ext-https-serverless)
3. Preserve the closed pilot's access model. For a private browser pilot,
   one option is Identity-Aware Proxy on the backend, its service agent as
   Cloud Run Invoker on this service, and IAP access for the chosen testers.
   Confirm which identities can sign in before distributing links. External
   Google accounts may require a custom OAuth client. The app still enforces
   its own invite and table permissions. [IAP for Cloud Run behind a load balancer](https://docs.cloud.google.com/iap/docs/enabling-cloud-run) ·
   [IAP OAuth clients](https://docs.cloud.google.com/iap/docs/custom-oauth-configuration)
4. In Cloudflare → **realmtavern.com → DNS → Records**, add **A**, name **@**,
   value **the reserved Google frontend IPv4**, proxy status **DNS only**, TTL
   **Auto**. Preserve mail and verification records. An AAAA record needs a
   corresponding IPv6 frontend. Wait for public DNS to return the actual
   frontend address and for the certificate to show **ACTIVE**. [Cloudflare DNS records](https://developers.cloudflare.com/dns/manage-dns-records/how-to/create-dns-records/) ·
   [Google-managed certificate validation](https://docs.cloud.google.com/load-balancing/docs/ssl-certificates/google-managed-certs)
5. Before restricting ingress, prepare the CI and monitoring route.
   `scripts/verify_deploy.py --health` currently accepts a `run.app` URL and
   the workflow mints an ID token for that audience. Supply an authenticated
   probe through the new frontend or an approved internal path and prove it
   works from the actual runner. For IAP, grant the probe service account
   access on this backend and configure a supported programmatic credential,
   such as a service-account signed JWT scoped to the endpoint. Keep the existing revision/digest
   check. Verify the apex redirects internal paths even for an admitted tester.
   If Scheduler is active, verify its OIDC call to the service URL still works.
   [Programmatic IAP access](https://docs.cloud.google.com/iap/docs/authentication-howto)
6. Restrict Cloud Run ingress to **internal and Cloud Load Balancing**. Set the
   app's trusted proxy count for the verified route through the normal deploy
   workflow, which currently writes `AUTH_TRUSTED_PROXY_HOPS=1`. Verify the
   rate limiter from two independent client addresses. Test the exact OAuth
   callback `https://realmtavern.com/auth/google/callback` if enabled. Complete
   the [launch rehearsal](forge/plans/mobile-web-launch.md#rehearse-cutover-and-rollback)
   before sharing the URL. Require valid TLS, authorized external
   `/health/ready` with current migrations, successful sign-in and table join,
   and denial of direct external access to both `run.app` aliases using an
   identity that could invoke them before the ingress change.

If the cutover fails, restore private IAM before restoring the prior ingress.
Restore the previous proxy settings, CI probe and affected callbacks, and
verify the private service. Restore only the apex records changed for the
cutover. Once DNS caches expire, remove any unused forwarding rules and
release the dedicated IP so a rolled-back frontend stops accruing charges.

For the frontend created by the provisioner, restore from the same checkout
and Cloud Shell account. After traffic has drained and any other apps sharing
the frontend have been accounted for, review the removal plan below. It covers
the resources managed by this module. Review the separately granted IAP access
as part of rollback.

```bash
state_dir="$HOME/.local/state/game-guide-ai-cloud/realmtavern-domain"
export TF_DATA_DIR="$state_dir/providers"
terraform -chdir=scripts/gcp/domain init -input=false -lockfile=readonly -reconfigure \
  -backend-config="path=$state_dir/terraform.tfstate" &&
  terraform -chdir=scripts/gcp/domain plan -destroy
```

Once you have verified the resources scheduled for removal, `terraform
-chdir=scripts/gcp/domain destroy` displays the plan and asks for confirmation.
