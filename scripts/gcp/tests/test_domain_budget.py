"""Read-only inventory checks for the domain provisioner's budget guard."""

import pytest

from scripts.gcp.domain import check_budget as preflight

PROJECT = "fixture-project"
NUMBER = "12345678901"
TOPIC = f"projects/{PROJECT}/topics/pilot-only"
ACCOUNT = "billingAccounts/example"


def budget():
    return {
        "name": "billingAccounts/example/budgets/example",
        "budgetFilter": {"projects": [f"projects/{NUMBER}"]},
        "amount": {"specifiedAmount": {"currencyCode": "USD", "units": "47"}},
        "notificationsRule": {"pubsubTopic": TOPIC},
    }


def function():
    return {
        "environment": "GEN_2", "state": "ACTIVE",
        "buildConfig": {"entryPoint": "disable_billing_if_over_budget"},
        "serviceConfig": {"environmentVariables": {"GCP_PROJECT": PROJECT}},
        "eventTrigger": {"eventType": preflight.EVENT, "pubsubTopic": TOPIC},
    }


def test_inventory_reads_linked_account_and_normalizes_project_references(monkeypatch):
    expected = budget()
    expected["allUpdatesRule"] = expected.pop("notificationsRule")
    expected["allUpdatesRule"]["pubsubTopic"] = f"projects/{NUMBER}/topics/pilot-only"
    unrelated = {**budget(), "budgetFilter": {}, "notificationsRule": {"pubsubTopic": f"{TOPIC}-elsewhere"}}
    calls = []

    def read(*args):
        calls.append(args)
        if args[:3] == ("billing", "projects", "describe"):
            return {"billingEnabled": True, "billingAccountName": "billingAccounts/example"}
        if args[:2] == ("projects", "describe"):
            return {"projectNumber": NUMBER}
        if args[:2] == ("functions", "describe"):
            assert "--v2" in args and f"--project={PROJECT}" in args and "--region=us-central1" in args
            return function()
        assert args[:3] == ("billing", "budgets", "list") and "--billing-account=example" in args
        assert f"--billing-project={PROJECT}" in args
        return [expected, unrelated]

    monkeypatch.setattr(preflight, "gcloud", read)
    result = preflight.check(PROJECT, 47)
    assert len(calls) == 4 and "net of all credits" in result and TOPIC in result
    assert ACCOUNT not in result


@pytest.mark.parametrize("scope_change", [
    {"projects": []}, {"projects": [f"projects/{NUMBER}", "projects/999"]},
    {"services": ["services/example"]}, {"labels": {"team": ["pilot"]}}, {"calendarPeriod": "QUARTER"},
    {"customPeriod": {"startDate": {"year": 2025}}}, {"creditTypesTreatment": "UNKNOWN_POLICY"},
])
def test_partial_or_non_monthly_scope_cannot_pass(scope_change):
    data = budget()
    data["budgetFilter"].update(scope_change)
    with pytest.raises(ValueError):
        preflight.check_budget([data], PROJECT, NUMBER, "pilot-only", 47, account=ACCOUNT)


def test_an_accountwide_budget_on_the_same_topic_is_a_conflict():
    another = {**budget(), "budgetFilter": {}}
    with pytest.raises(ValueError, match="2 budgets"):
        preflight.check_budget([budget(), another], PROJECT, NUMBER, "pilot-only", 47, account=ACCOUNT)


@pytest.mark.parametrize("amount", [
    {"lastPeriodAmount": {}}, {"specifiedAmount": {"currencyCode": "EUR", "units": "47"}},
    {"specifiedAmount": {"currencyCode": "USD", "units": "47", "nanos": 42}},
    {"specifiedAmount": {"currencyCode": "USD", "units": "48"}},
])
def test_amount_must_match_exactly(amount):
    with pytest.raises(ValueError) as error:
        preflight.check_budget([{**budget(), "amount": amount}], PROJECT, NUMBER, "pilot-only", 47, account=ACCOUNT)
    assert "gcloud billing budgets update" not in str(error.value)
    if amount.get("specifiedAmount", {}).get("currencyCode") == "USD":
        assert "current-month spend" in str(error.value)


def test_only_a_validated_existing_budget_below_the_ceiling_gets_an_update_command():
    data = budget()
    data["amount"] = {"specifiedAmount": {"currencyCode": "USD", "units": "43", "nanos": 125000000}}
    with pytest.raises(ValueError) as error:
        preflight.check_budget([data], PROJECT, NUMBER, "pilot-only", 47, account=ACCOUNT)
    message = str(error.value)
    assert "43.125 USD" in message and "47 USD" in message
    assert message.splitlines()[-1] == (
        "gcloud billing budgets update billingAccounts/example/budgets/example "
        f"--budget-amount=47USD --billing-project={PROJECT}"
    )
    for invalid in ("billingAccounts/other/budgets/example", f"{ACCOUNT}/budgets/bad; command"):
        data["name"] = invalid
        with pytest.raises(ValueError, match="linked billing account") as rejected:
            preflight.check_budget([data], PROJECT, NUMBER, "pilot-only", 47, account=ACCOUNT)
        assert "gcloud billing budgets update" not in str(rejected.value)


def test_active_named_function_alone_is_insufficient():
    data = function()
    data["eventTrigger"]["eventType"] = "google.cloud.storage.object.v1.finalized"
    with pytest.raises(ValueError, match="Pub/Sub"):
        preflight.function_topic(data, PROJECT, NUMBER)
    data = function()
    data["serviceConfig"]["environmentVariables"]["GCP_PROJECT"] = "different-project"
    with pytest.raises(ValueError, match="target"):
        preflight.function_topic(data, PROJECT, NUMBER)


def test_disabled_budgets_api_shows_project_fix_and_redacts_provider_diagnostics(monkeypatch):
    def disabled(cmd, **kwargs):
        raise preflight.subprocess.CalledProcessError(1, cmd, stderr=(
            "user@example.com cannot access billingAccounts/private-account\n"
            "    service: billingbudgets.googleapis.com\n  reason: SERVICE_DISABLED\n"
        ))

    monkeypatch.setattr(preflight.subprocess, "run", disabled)
    with pytest.raises(ValueError) as error:
        preflight.gcloud("billing", "budgets", "list", "--billing-account=private-account",
                         f"--billing-project={PROJECT}", "--format=json")
    message = str(error.value)
    assert "SERVICE_DISABLED" in message
    assert message.endswith(f"gcloud services enable billingbudgets.googleapis.com --project={PROJECT}")
    assert "example.com" not in message and "private-account" not in message
