"""Check the Realm Tavern project's monthly budget and Pub/Sub kill-switch wiring."""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from typing import Any

REGION = "us-central1"
FUNCTION = "billing-killswitch"
EVENT = "google.cloud.pubsub.topic.v1.messagePublished"


def gcloud(*args: str) -> Any:
    try:
        result = subprocess.run(
            ["gcloud", *args, "--quiet"], stdin=subprocess.DEVNULL, capture_output=True,
            text=True, check=True, timeout=90,
        )
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        # Quota/API failures can be reported as permission errors. Keep account identifiers private.
        command = " ".join(part for part in args if not part.startswith("--"))
        if isinstance(exc, subprocess.CalledProcessError):
            reason = re.search(r"(?m)^\s*reason:\s*([A-Z][A-Z0-9_]+)\s*$", exc.stderr or "")
            if (reason and reason[1] == "SERVICE_DISABLED" and args[:3] == ("billing", "budgets", "list")
                    and "billingbudgets.googleapis.com" in exc.stderr):
                project = next((arg.split("=", 1)[1] for arg in args if arg.startswith("--billing-project=")), None)
                if project:
                    raise ValueError(
                        "Google reported SERVICE_DISABLED. Enable the Budgets API and retry.\n"
                        f"gcloud services enable billingbudgets.googleapis.com --project={project}"
                    ) from exc
            if reason:
                raise ValueError(f"Could not run gcloud {command}. Google reported {reason[1]}.") from exc
        raise ValueError(f"Could not run gcloud {command}. Verify the resource and your read access.") from exc


def obj(value: Any) -> dict:
    if not isinstance(value, dict):
        raise ValueError("Incomplete gcloud JSON response. Inspect the inventory before provisioning.")
    return value


def function_topic(function: dict, project: str, number: str) -> str:
    if function.get("environment") != "GEN_2" or function.get("state") != "ACTIVE":
        raise ValueError(f"Restore the ACTIVE second-generation {FUNCTION} in {REGION}.")
    entry = obj(function.get("buildConfig")).get("entryPoint")
    settings = obj(obj(function.get("serviceConfig")).get("environmentVariables"))
    if entry != "disable_billing_if_over_budget" or settings.get("GCP_PROJECT") != project:
        raise ValueError(f"Verify the deployed kill-switch entry point and its GCP_PROJECT target ({project}).")
    trigger = obj(function.get("eventTrigger"))
    topic = trigger.get("pubsubTopic")
    if trigger.get("eventType") != EVENT or not isinstance(topic, str):
        raise ValueError(f"Configure the Pub/Sub message-published trigger on {FUNCTION}.")
    match = re.fullmatch(r"projects/([^/]+)/topics/([^/]+)", topic)
    if not match or match[1] not in (project, number):
        raise ValueError("Verify the full trigger topic name in the selected project.")
    return match[2]


def check_budget(
    budgets: Any, project: str, number: str, topic_id: str, monthly_usd: int, *, account: str,
) -> tuple[str, str]:
    # Budgets commonly return project numbers in filters and project IDs in topic paths.
    projects = {f"projects/{project}", f"projects/{number}"}
    topics = {f"{ref}/topics/{topic_id}" for ref in projects}
    if not isinstance(budgets, list):
        raise ValueError("Expected the complete budget list from the project's billing account.")
    on_topic = []
    for item in budgets:
        budget = obj(item)
        # notificationsRule is v1, allUpdatesRule is the v1beta1 spelling.
        for key in ("notificationsRule", "allUpdatesRule"):
            destination = obj(budget.get(key, {})).get("pubsubTopic")
            if destination is not None and not isinstance(destination, str):
                raise ValueError("Could not read a budget topic from the account inventory.")
            if destination in topics:
                on_topic.append(budget)
                break
    if len(on_topic) != 1:
        raise ValueError(
            f"Found {len(on_topic)} budgets on projects/{project}/topics/{topic_id}. "
            "Connect only the approved project budget to this topic. Any publisher budget can trigger the switch."
        )
    budget = on_topic[0]
    scope = obj(budget.get("budgetFilter", {}))
    if not any(scope.get("projects") == [ref] for ref in projects):
        raise ValueError("Scope the publishing budget to this project alone. Account-wide budgets cover other spend.")
    for key in ("services", "labels", "resourceAncestors", "subaccounts"):
        if scope.get(key):
            raise ValueError(f"Remove the {key} filter so the budget covers all costs in this project.")
    if "customPeriod" in scope or scope.get("calendarPeriod", "MONTH") != "MONTH":
        raise ValueError("Set the publishing budget period to calendar month.")
    credits = scope.get("creditTypesTreatment", "INCLUDE_ALL_CREDITS")
    credit_bases = {
        "INCLUDE_ALL_CREDITS": "net of all credits", "EXCLUDE_ALL_CREDITS": "before credits",
        "INCLUDE_SPECIFIED_CREDITS": "net of selected credits",
    }
    if not isinstance(credits, str) or credits not in credit_bases:
        raise ValueError("Review the budget's credit treatment.")
    if bool(scope.get("creditTypes")) != (credits == "INCLUDE_SPECIFIED_CREDITS"):
        raise ValueError("Review the budget's credit treatment and selected credit types.")
    amount = obj(budget.get("amount", {}))
    specified = obj(amount.get("specifiedAmount", {}))
    if "lastPeriodAmount" in amount or specified.get("currencyCode") != "USD":
        raise ValueError("Verify that the publishing budget uses an approved fixed monthly USD amount.")
    units = str(specified.get("units", 0))
    nanos = specified.get("nanos", 0)
    if not re.fullmatch(r"[0-9]{1,19}", units) or type(nanos) is not int or not 0 <= nanos < 1_000_000_000:
        raise ValueError("Could not read the publishing budget's USD amount.")
    name = budget.get("name")
    resource = re.fullmatch(r"(billingAccounts/[A-Za-z0-9-]+)/budgets/([A-Za-z0-9-]+)", str(name))
    if not resource or resource[1] != account:
        raise ValueError("Could not identify the publishing budget on the linked billing account.")
    current = (int(units), nanos)
    if current != (monthly_usd, 0):
        dollars = f"{current[0]}.{nanos:09d}".rstrip("0").rstrip(".")
        detail = f"The existing monthly budget is {dollars} USD. The approved amount is {monthly_usd} USD."
        if current < (monthly_usd, 0):
            raise ValueError(
                f"{detail} To raise this existing budget, run this command.\n"
                f"gcloud billing budgets update {name} --budget-amount={monthly_usd}USD --billing-project={project}"
            )
        raise ValueError(f"{detail} Review current-month spend before lowering the cutoff.")
    return resource[2], credit_bases[credits]


def check(project: str, monthly_usd: int) -> str:
    if monthly_usd <= 0 or not re.fullmatch(r"[a-z][a-z0-9-]{4,28}[a-z0-9]", project):
        raise ValueError("Supply the Google Cloud project ID and a positive whole-dollar monthly amount.")
    info = obj(gcloud("billing", "projects", "describe", project, "--format=json(billingEnabled,billingAccountName)"))
    account = info.get("billingAccountName")
    if info.get("billingEnabled") is not True or not isinstance(account, str) or not re.fullmatch(
        r"billingAccounts/[A-Za-z0-9-]+", account,
    ):
        raise ValueError("Verify that the selected project has an active linked billing account.")
    metadata = obj(gcloud("projects", "describe", project, "--format=json(projectNumber)"))
    number = str(metadata.get("projectNumber", ""))
    if not re.fullmatch(r"[0-9]+", number):
        raise ValueError("Could not resolve the selected project's number.")
    fields = "environment,state,eventTrigger.eventType,eventTrigger.pubsubTopic,buildConfig.entryPoint"
    function = obj(gcloud("functions", "describe", FUNCTION, "--v2", f"--project={project}", f"--region={REGION}",
                          f"--format=json({fields},serviceConfig.environmentVariables.GCP_PROJECT)"))
    topic_id = function_topic(function, project, number)
    budgets = gcloud("billing", "budgets", "list", f"--billing-account={account.split('/')[1]}",
                     f"--billing-project={project}", "--format=json")
    budget_id, basis = check_budget(budgets, project, number, topic_id, monthly_usd, account=account)
    return (f"Verified monthly USD budget {budget_id} ({basis}) for {project} ({number}). "
            f"Topic projects/{project}/topics/{topic_id} routes to {FUNCTION} in {REGION}.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--monthly-usd", required=True, type=int, help="owner-approved positive whole USD")
    args = parser.parse_args()
    try:
        print(check(args.project, args.monthly_usd))
    except ValueError as exc:
        print(f"Budget preflight failed. {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
