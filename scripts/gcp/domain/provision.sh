#!/usr/bin/env bash
# Run in the owner's regular Google Cloud Shell, from a checkout of this repo.
set -euo pipefail
umask 077

project=game-guide-ai-cloud
domain=realmtavern.com
module=$(cd "$(dirname "$0")" && pwd)

case ${1:-} in
  status)
    address=$(gcloud compute addresses describe realmtavern-ipv4 --global \
      --project="$project" --format='value(address)')
    printf 'Cloudflare DNS record for %s: A  @  %s  (DNS only, TTL Auto)\n' "$domain" "$address"
    gcloud compute ssl-certificates describe realmtavern-cert --global \
      --project="$project" --format='yaml(managed.status,managed.domainStatus)'
    exit
    ;;
  plan|apply)
    if [[ $# != 2 || ! $2 =~ ^[1-9][0-9]*$ ]]; then
      echo 'Pass the approved monthly hosting budget in whole US dollars.' >&2
      exit 2
    fi
    ;;
  *)
    echo 'Usage: bash provision.sh {plan|apply} MONTHLY_USD  |  bash provision.sh status' >&2
    exit 2
    ;;
esac

# Some Cloud Shell images have a command named terraform that prints installation
# help and exits successfully. Enforce main.tf's CLI floor before any cloud changes.
if ! CHECKPOINT_DISABLE=1 terraform version -json 2>/dev/null | python3 -c '
import json, re, sys
version = json.load(sys.stdin)["terraform_version"]
release = re.fullmatch(r"([0-9]+)\.([0-9]+)\.([0-9]+)(?:\+[0-9A-Za-z.-]+)?", version)
sys.exit(0 if release and tuple(map(int, release.groups())) >= (1, 5, 0) else 1)
' 2>/dev/null; then
  echo 'Install Terraform CLI 1.5.0 or later in your home directory and select it in PATH.' >&2
  echo 'See docs/deploy-custom-domain.md#install-terraform-in-cloud-shell.' >&2
  exit 1
fi

python3 "$module/check_budget.py" --project "$project" --monthly-usd "$2"
gcloud run services describe game-guide-ai --region=us-central1 --project="$project" \
  --format='table(metadata.name,status.url)'

# Enabling an API changes project configuration. Keep plan mode read-only.
enabled=$(gcloud services list --enabled --project="$project" --format='value(config.name)')
missing=()
for api in compute.googleapis.com iap.googleapis.com; do
  if ! grep -Fxq "$api" <<<"$enabled"; then missing+=("$api"); fi
done
if (( ${#missing[@]} )); then
  printf 'Required project setup: gcloud services enable %s --project=%s\n' "${missing[*]}" "$project"
  if [[ $1 == plan ]]; then
    exit 1
  fi
  read -rp 'Enable these APIs to prepare the plan? Type yes: ' enable_apis
  if [[ $enable_apis != yes ]]; then echo 'Provisioning cancelled.'; exit 1; fi
  gcloud services enable "${missing[@]}" --project="$project"
fi

# Local state belongs to this project and operator, independent of the checkout.
state_dir="$HOME/.local/state/$project/realmtavern-domain"
mkdir -p "$state_dir"
export TF_DATA_DIR="$state_dir/providers"
tf=(terraform -chdir="$module")
"${tf[@]}" init -input=false -lockfile=readonly -reconfigure \
  -backend-config="path=$state_dir/terraform.tfstate"

plan=$(mktemp "$state_dir/pending.XXXXXXXX")
trap 'rm -f -- "$plan"' EXIT
"${tf[@]}" plan -input=false -lock-timeout=60s -out="$plan"
if [[ $1 == plan ]]; then exit 0; fi

# A provisioning retry can finish a partial apply, but replacing a live IP or
# removing a frontend needs a separately reviewed cutover.
"${tf[@]}" show -json "$plan" | python3 -c '
import json, sys
removed = [item["address"] for item in json.load(sys.stdin).get("resource_changes", [])
           if "delete" in item["change"]["actions"]]
if removed:
    sys.exit("This plan removes or replaces resources: " + ", ".join(removed))
'
printf 'Apply this plan in %s? Type yes to provision %s: ' "$project" "$domain"
read -r answer
if [[ $answer != yes ]]; then echo 'Provisioning cancelled.'; exit 1; fi
if ! "${tf[@]}" apply -input=false -lock-timeout=60s "$plan"; then
  echo "Terraform saved completed changes in $state_dir. Inspect the error and retry from this same Cloud Shell. Reserved IPs and forwarding rules can accrue charges after a partial apply." >&2
  exit 1
fi
address=$("${tf[@]}" output -raw dns_ipv4)
printf '\nCloudflare → %s → DNS → Records → Add record\n' "$domain"
printf 'Type A  |  Name @  |  IPv4 %s  |  Proxy DNS only  |  TTL Auto\n' "$address"
printf 'After saving the record, run: bash %q status\n' "$module/provision.sh"
