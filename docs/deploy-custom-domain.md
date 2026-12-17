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

The owner changed the existing project-only budget to $30 with thresholds
at 50%, 90% and 100%. Using November's $9.18 over 30 days as a baseline,
a 31-day month with the illustrative frontend traffic totals about $28.17,
before additional internet transfer or usage growth. Confirm current spend
in Billing Reports. Budget notifications and automated shutdown can arrive after
charges accrue. [Pilot budget configuration](deploy-gcp.md#5-project-budget-and-billing-shutoff) ·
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

## Inspect the live project

Run this read-only check from the repository root in the project's Cloud Shell.
It needs the same inventory access as the individual `gcloud describe` and
IAM policy reads. It prints revision names, binding status and the reserved
frontend address. It does not print IAM members or the billing account ID.

```bash
python3 -m scripts.gcp.domain.inspect_hosting
```

A shared app and shutoff identity or a direct billing-account administrator
grant on the app requires review before exposure. A conditional binding needs
its condition evaluated. An absent direct grant covers only the inspected
resource policy. If the read returns `unknown`, inspect the corresponding
resource in Cloud Console. A reserved IPv4 address alone does not establish
that the HTTPS forwarding rule, IAP access or managed certificate is ready.

The initial pilot admits only the owner's Google account. On a standalone
project, prepare the IAP OAuth configuration for that account and verify the
effective access list before publishing the apex. See the cutover steps below.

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
the API command and asks before enabling it. A fresh Terraform plan creates eleven resources. Review the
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
   certificate for `realmtavern.com`, a MODERN SSL policy with a TLS 1.2 minimum,
   and an HTTP-to-HTTPS redirect on the same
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
5. Before restricting ingress, rehearse both release probes from the actual
   GitHub deploy runner. With `DEPLOY_PROBE_ROUTE` unset or set to `run`, CI
   uses the verified Cloud Run service URL and its own audience-bound token.
   Every mode first verifies the serving revision, traffic and image.

   - If the app offers **Sign in with Google**, find the web client named by
     `GOOGLE_OAUTH_CLIENT_ID` in Google Auth Platform. Add
     `https://realmtavern.com/auth/google/callback` to its authorized redirect
     URIs, keeping the previous URI for rollback. Set the GitHub Actions
     variable `GOOGLE_OAUTH_REDIRECT_URI` to that exact URL. Keep the IAP
     client's redirect URI and both secrets unchanged. The app's sign-in
     cookie belongs to the host where the flow starts. A callback on another
     host loses the cookie. Domain releases (`dual` and `apex`) refuse that
     mismatch when app sign-in is enabled. CI may still probe `run.app`
     during rehearsal. Once the new callback is deployed, always start
     browser sign-in at the apex, including during rehearsal. Test with an
     account already linked in the app.
   - Have the owner approve an OAuth client for IAP programmatic access.
     Allowlist its client ID in this backend's IAP **Programmatic access**
     settings, preserving the existing settings. The default Google-managed
     client alone cannot support this ID-token flow. Grant the service account
     named by `GCP_DEPLOY_SA` the **IAP-secured Web App User**
     (`roles/iap.httpsResourceAccessor`) role on this backend using the
     following [IAM condition](https://docs.cloud.google.com/iap/docs/cloud-iap-context-aware-access-howto).
     In the IAP console select the backend and inspect the access panel,
     including inherited grants. Check which principals, groups and custom
     roles can access this backend. Expand the deployer's binding and compare
     the entire condition below. An unconditional grant on this backend or
     an ancestor would allow the deployer to bypass this condition. Preserve the owner's browser access
     and the IAP service agent's Cloud Run Invoker binding.

     ```cel
     request.host == 'realmtavern.com' &&
       (request.path == '/' || request.path == '/workspace' ||
        request.path == '/table' || request.path == '/health/ready')
     ```

     The condition limits the host and paths. It imposes no method or query
     restriction. The checks use GET and the app retains its own authorization. [Google’s IAP service-account authentication](https://docs.cloud.google.com/iap/docs/authentication-howto) · [IAP programmatic client settings](https://docs.cloud.google.com/iap/docs/sharing-oauth-clients#programmatic_access)
   - Set the GitHub Actions repository variable `DEPLOY_IAP_CLIENT_ID` to the
     approved client ID, then set `DEPLOY_PROBE_ROUTE=dual`. Use a normal
     release from master and confirm both HTTP verification steps pass. WIF
     mints a separate short-lived ID token with the service-account email and
     the IAP client ID as audience. The workflow takes no OAuth client secret.
     [GitHub Actions authentication inputs](https://github.com/google-github-actions/auth#inputs-generating-id-tokens)
   - The apex probe contacts only `https://realmtavern.com`. It checks anonymous
     requests to `/internal` and a nested path return a 303 to the apex root
     with the query removed. Anonymous AJAX readiness must return 401 with the
     `X-Goog-IAP-Generated-Response` header. Authenticated readiness must report
     current migrations, `ready=true` and the same revision that CI verified
     holds all traffic for the built image. Cloud Run supplies the revision
     name in `K_REVISION`. [IAP response headers](https://docs.cloud.google.com/iap/docs/query-parameters-and-headers-howto#detecting_responses_from_iap) · [Cloud Run runtime contract](https://docs.cloud.google.com/run/docs/container-contract#env-vars)
     The authenticated `/`, `/workspace` and `/table` must serve their expected
     documents with the default permissions policy. The same credential must
     get an IAP-generated 403 at `/auth/google/available`. This checks one
     excluded path. Review the policy for the complete access list. The probe
     never follows a redirect. Verify the same internal-path exclusion for an admitted tester.
     If Scheduler is active, verify its OIDC call to the service URL still
     works from its configured project. [IAP AJAX responses](https://docs.cloud.google.com/iap/docs/sessions-howto#understanding_the_iap_response)
   - The CI readiness request through IAP supplies two documentation addresses
     in `X-Forwarded-For`. For this marker, the Cloud Run app reports how many
     distinct public IPs followed it and whether the rate limiter selected the
     first one. It returns no addresses. Check the count against the
     [load balancer's header behavior](https://docs.cloud.google.com/load-balancing/docs/https#x-forwarded-for_header).
     A missing or unexpected observation means stop before cutover. Arbitrary
     callers can write a prefix, so only interpret a report for a known probe.
     The application never uses the report to set its trust policy.
6. After the dual rehearsal, set `DEPLOY_PROBE_ROUTE=apex` and the production
   variable `DEPLOY_APEX_PROXY_HOPS` to the verified count for the route
   (`1` or `2`). The next deploy sets **internal and Cloud Load Balancing**
   ingress and the app's trusted proxy count together. An unset count keeps
   the normal one-hop setting and leaves ingress alone. In `apex` mode CI
   requires both the requested and active Cloud Run ingress to be
   `internal-and-cloud-load-balancing`. If either is missing or different,
   inspect the [service annotations](https://docs.cloud.google.com/run/docs/reference/rest/v1/namespaces.services)
   and confirm that Google applied the restriction. Keep the external tests
   of both direct addresses below. The authenticated apex probe also requires
   a measurable proxy chain and selection of the first added address. Verify the rate
   limiter from two independent client addresses. Test the exact OAuth
   callback `https://realmtavern.com/auth/google/callback` if enabled. Complete
   the [launch rehearsal](forge/plans/mobile-web-launch.md#rehearse-cutover-and-rollback)
   before sharing the URL. Confirm that release passes the protected frontend
   check. Require valid TLS, authorized external
   `/health/ready` with current migrations, successful sign-in and table join,
   and denial of direct external access to both `run.app` aliases using an
   identity that could invoke them before the ingress change.

If the cutover fails, restore private IAM before restoring the prior ingress.
First remove `DEPLOY_APEX_PROXY_HOPS` and restore a single trusted hop on
the service before allowing direct traffic. Once the deploy identity can
reach the private service again, set `DEPLOY_PROBE_ROUTE=run` or remove it
and verify the direct probe on the next master release. Restore affected callbacks.
Remove the dedicated IAP access grant and programmatic client entry if no
longer needed. Restore only the apex records changed for the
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

## Owner's first sign-in

If the app reports no account for the Google identity, try the existing
password first. A successful sign-in lets the owner link Google under
**Profile → Google account**. The app deliberately requires proof of the
existing account before linking it.

For the single-owner pilot, use a private Linux x86-64 Cloud Shell with
`gcloud`, Python 3 and `psql`. From a reviewed checkout run

```bash
python3 -I scripts/gcp/domain/owner_invite.py --invite-if-missing
```

The helper checks that the active user has direct, unconditional project
Owner and backend IAP access. It verifies the [Cloud SQL Auth Proxy
binary](https://github.com/GoogleCloudPlatform/cloud-sql-proxy/releases/tag/v2.28.3)
and connects to the pilot database through a temporary Unix socket using
the existing `database-url` secret. No proxy port is opened. The check
compares the active address with the login email and Google email at link
time, ignoring case. Other email addresses and aliases can have separate
accounts. Stop if you want to recover an account under a different address.

- `PASSWORD_ACCOUNT` means sign in with the existing password. Check the
  Google account section under Profile before linking. If another identity
  is linked, leave it in place until you confirm which one you use.
- `GOOGLE_LINKED` means check which Google identity the browser selected.
- `ACCOUNT_EXISTS` means review sign-in options before trying again.
- `RECENT_INVITE` means a live GM invite was issued in the last 15 minutes.
  Use your own earlier link or wait for that window to pass. Existing invite
  tokens are never returned.

If no match or recent invite exists, the helper creates a single-use GM link
valid for 15 minutes. Anyone with the link and app access can redeem it.
Keep it out of chat, recordings and logs. Open it in the browser already
admitted to the domain. Use the password form to create the GM account,
then link Google from Profile so actions requiring a password stay available.
Invitation mode never changes an account, links an identity or changes permissions.

## Owner password recovery

Only for a forgotten Game Guide password, in the same private Cloud Shell
with the same direct owner and IAP checks described above. If the helper
reports `ARGON2_REQUIRED`, install `libargon2-1` in Cloud Shell before
trying again. No password is collected if the library is missing. In a reviewed
checkout, run

```bash
python3 -I scripts/gcp/domain/owner_invite.py --reset-my-password
```

Use a new, unique app password at the two hidden prompts. The helper uses
the system Argon2 library (`libargon2.so.1`) and verifies the new hash before
opening the database connection. Only the hash is sent through the proxy.
The SQL changes the existing account's password only when the signed-in
Google address matches its login address ignoring case, the account already
has a password, and neither the account nor the address has a Google link.
There is no target email argument. Roles, workspace content and Google links
are preserved. The operation leaves current signed sessions active. Use
the [incident procedure](deploy-gcp.md#10-incident--a-leaked-invite-or-a-compromised-account)
if access by another person is suspected.

After `PASSWORD_UPDATED`, sign in with the email and new app password on
[Realm Tavern](https://realmtavern.com/). Link Google under **Profile →
Google account**. `RESET_NOT_APPLIED` means no matching unlinked password
account was updated. Check the Google account selected in Cloud Shell.
