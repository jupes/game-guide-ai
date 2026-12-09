"""Check cutover observations without contacting either provider."""

import json

import pytest

from scripts.gcp.domain import inspect_hosting as inspector


@pytest.mark.parametrize("policy,expected", [
    (None, "unknown"),
    ({"bindings": []}, "absent"),
    ({"bindings": [{"role": "roles/billing.admin", "members": ["serviceAccount:app"], "condition": {}}]},
     "conditional"),
    ({"bindings": [{"role": "roles/billing.admin_withcond_aabbcc", "members": ["serviceAccount:app"]}]},
     "conditional"),
    ({"bindings": [{"role": "roles/billing.admin", "members": ["serviceAccount:app"]}]}, "present"),
])
def test_direct_bindings_are_not_effective_permissions(policy, expected):
    assert inspector.direct_binding(policy, "roles/billing.admin", "app") == expected


def test_split_traffic_cannot_establish_a_single_identity(monkeypatch):
    monkeypatch.setattr(inspector, "read", lambda *args: {"status": {"traffic": [
        {"percent": 50, "revisionName": "app-one"}, {"percent": 50, "revisionName": "app-two"},
    ]}})
    assert inspector.serving_identity("app") == (None, None)


@pytest.mark.parametrize("addresses,frontend", [([], "unreserved"), (None, "unknown"),
    ([{"name": "realmtavern-ipv4", "address": "192.0.2.2"}], "192.0.2.2")])
def test_live_report_redacts_identities_and_distinguishes_missing_from_unreadable(monkeypatch, addresses, frontend):
    app_identity = "private-app@example.invalid"

    def fake(*args):
        assert f"--project={inspector.PROJECT}" in args and "--quiet" not in args
        if args[:3] == ("run", "services", "describe"):
            return {"status": {"traffic": [{"percent": 100, "revisionName": args[3] + "-001"}]}}
        if args[:3] == ("run", "revisions", "describe"):
            account = app_identity if args[3] == inspector.SERVICE + "-001" else inspector.SHUTOFF
            return {"spec": {"serviceAccountName": account}}
        if args[:3] == ("billing", "projects", "describe"):
            return {"billingAccountName": "billingAccounts/PRIVATE-LINK"}
        if args[:3] == ("billing", "accounts", "get-iam-policy"):
            return {"bindings": [{"role": "roles/billing.admin", "members": ["serviceAccount:" + app_identity]}]}
        if args[:2] == ("projects", "get-iam-policy"):
            return {"bindings": [{"role": "roles/billing.projectManager",
                                  "members": ["serviceAccount:" + inspector.SHUTOFF]}]}
        assert args[:3] == ("compute", "addresses", "list") and "--global" in args
        if addresses is None:
            raise ValueError("private account details")
        return addresses

    monkeypatch.setattr(inspector, "gcloud", fake)
    result = inspector.inventory()
    assert result["separate_serving_identities"] and result["dedicated_shutoff_serving"]
    assert result["app_direct_account_billing_admin"] == result["shutoff_direct_project_billing_manager"] == "present"
    assert result["reserved_frontend_ipv4"] == frontend
    output = json.dumps(result)
    assert "@" not in output and "PRIVATE-LINK" not in output and "private account details" not in output
