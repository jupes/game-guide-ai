"""Summarize read-only Cloud Shell evidence for the Realm Tavern cutover."""

from __future__ import annotations

import ipaddress
import json
import re
import sys

from scripts.gcp.domain.check_budget import FUNCTION, REGION, gcloud

PROJECT = "game-guide-ai-cloud"
SERVICE = "game-guide-ai"
SHUTOFF = f"gga-budget-shutoff@{PROJECT}.iam.gserviceaccount.com"
UNKNOWN = "unknown"


def read(*args: str):
    """Keep denied reads distinct from an empty result and omit account diagnostics."""
    try:
        return gcloud(*args, f"--project={PROJECT}", f"--billing-project={PROJECT}")
    except ValueError:
        return None


def serving_identity(service: str) -> tuple[str | None, str | None]:
    record = read("run", "services", "describe", service, f"--region={REGION}", "--format=json(status.traffic)")
    traffic = (record or {}).get("status", {}).get("traffic", [])
    active = [target for target in traffic if target.get("percent", 0) > 0]
    if len(active) != 1 or active[0].get("percent") != 100:
        return None, None
    revision = active[0].get("revisionName")
    if not isinstance(revision, str) or not re.fullmatch(re.escape(service) + r"-[a-z0-9-]+", revision):
        return None, None
    details = read("run", "revisions", "describe", revision, f"--region={REGION}",
                   "--format=json(spec.serviceAccountName)")
    identity = (details or {}).get("spec", {}).get("serviceAccountName")
    return revision, identity if isinstance(identity, str) and "@" in identity else None


def direct_binding(policy: dict | None, role: str, identity: str | None) -> str:
    if not identity or not isinstance(policy, dict) or not isinstance(policy.get("bindings"), list):
        return UNKNOWN
    member = f"serviceAccount:{identity}"
    # Version 1 policies may only expose a conditional role's _withcond_ name.
    matches = [b for b in policy["bindings"] if member in b.get("members", [])
               and (b.get("role") == role or b.get("role", "").startswith(role + "_withcond_"))]
    if any(b["role"] == role and "condition" not in b for b in matches):
        return "present"
    return "conditional" if matches else "absent"


def inventory() -> dict:
    app_revision, app = serving_identity(SERVICE)
    ks_revision, runtime = serving_identity(FUNCTION)
    billing = read("billing", "projects", "describe", PROJECT, "--format=json(billingAccountName)")
    account = (billing or {}).get("billingAccountName", "")
    policy = None
    if isinstance(account, str) and re.fullmatch(r"billingAccounts/[A-Za-z0-9-]+", account):
        policy = read("billing", "accounts", "get-iam-policy", account.split("/")[1], "--format=json(bindings)")
    project_policy = read("projects", "get-iam-policy", PROJECT, "--format=json(bindings)")
    addresses = read("compute", "addresses", "list", "--global", "--filter=name=realmtavern-ipv4",
                     "--format=json(name,address,status)")
    frontend = UNKNOWN
    if addresses == []:
        frontend = "unreserved"
    elif isinstance(addresses, list) and len(addresses) == 1 and addresses[0].get("name") == "realmtavern-ipv4":
        try:
            frontend = str(ipaddress.IPv4Address(addresses[0]["address"]))
        except (KeyError, ValueError):
            pass
    return {
        "app_revision": app_revision or UNKNOWN,
        "shutoff_revision": ks_revision or UNKNOWN,
        "separate_serving_identities": app != runtime if app and runtime else UNKNOWN,
        "dedicated_shutoff_serving": runtime == SHUTOFF if runtime else UNKNOWN,
        "app_direct_account_billing_admin": direct_binding(policy, "roles/billing.admin", app),
        "shutoff_direct_project_billing_manager": direct_binding(
            project_policy, "roles/billing.projectManager", runtime,
        ),
        "reserved_frontend_ipv4": frontend,
    }


def main() -> int:
    result = inventory()
    print(json.dumps(result, indent=2))
    if UNKNOWN in result.values():
        print("Some reads were unavailable or traffic was split. Check those resources in Cloud Console.",
              file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
