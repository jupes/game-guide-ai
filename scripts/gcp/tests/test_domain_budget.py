"""Read-only inventory checks for the domain provisioner's budget guard."""

import os
import subprocess
from pathlib import Path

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


@pytest.mark.skipif(os.name != "posix", reason="the provisioner runs in Linux Cloud Shell")
@pytest.mark.parametrize(("args", "terraform_output", "expected_calls"), [
    (["apply", "30"], "Install Terraform in Cloud Shell", ["terraform version -json"]),
    (["apply", "30"], '{"terraform_version":"1.4.10"}', ["terraform version -json"]),
    (["plan", "30"], '{"terraform_version":"1.5.0"}', ["terraform version -json", "gcloud billing projects describe"]),
    (["status"], "", ["gcloud compute addresses describe", "gcloud compute ssl-certificates describe"]),
])
def test_provisioner_checks_terraform_before_inventory(tmp_path, args, terraform_output, expected_calls):
    calls = tmp_path / "calls"
    commands = {
        "terraform": 'echo "terraform $*" >> "$CALLS"\nprintf "%s\\n" "$TF_OUTPUT"',
        # Only status reaches a second read. A real plan would continue after validating the budget.
        "gcloud": 'echo "gcloud $1 $2 $3" >> "$CALLS"\n[ "$1" = compute ]',
    }
    for name, command in commands.items():
        stub = tmp_path / name
        stub.write_text("#!/bin/sh\n" + command + "\n", encoding="utf-8")
        stub.chmod(0o700)
    env = {"HOME": str(tmp_path), "PATH": f"{tmp_path}:{os.defpath}",
           "CALLS": str(calls), "TF_OUTPUT": terraform_output}
    script = Path(preflight.__file__).with_name("provision.sh")
    result = subprocess.run(["bash", str(script), *args], env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, text=True, timeout=15)
    assert calls.read_text().splitlines() == expected_calls
    assert (result.returncode == 0) == (args == ["status"])
    if len(expected_calls) == 1:
        assert "Terraform" in result.stderr and "1.5.0" in result.stderr
        assert "Traceback" not in result.stderr
