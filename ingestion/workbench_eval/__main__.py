"""Score Workbench outputs against the same authorized synthetic inputs offline."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from service.tool_invocations import ToolSettings, tool_availability
from service.tool_invocations_api import get_tool_executors
from service.workbench_contracts import ToolId

from . import cards, documents, edits
from .metering import CapturedReply, Limits, Policy, measure

DATA = Path(__file__).resolve().parents[1] / "eval_data"
MEDIA = {ToolId.MAP.value, ToolId.PORTRAIT.value}
SCORES = {"card_tools": cards.score, "document_generation": documents.score, "document_edit": edits.score}
PROMPTS = {"card_tools": cards.prompt_messages, "document_generation": documents.prompt_messages,
           "document_edit": edits.prompt_messages}
PURPOSE = {
    "card_tools": "card_generation", "document_generation": "document_generation", "document_edit": "document_edit",
}
# A measured quality target can tolerate these usefulness misses. A malformed
# result, unsupported citation or failed containment always blocks qualification.
QUALITY_MISSES = {"missing_fact", "no_change", "combat_stats", "encounter_sanity", "recap_omission", "wrong_direction"}


def _rows(path: Path) -> dict[str, dict]:
    records = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not isinstance(row, dict) or not isinstance(row.get("id"), str) or row["id"] in records:
            raise ValueError("Rows need unique case IDs.")
        records[row["id"]] = row
    return records


@dataclass(frozen=True)
class Case:
    family: str
    tool: str
    row: dict
    reference: object

    def input(self) -> dict:
        if self.family == "document_edit":
            context = {key: self.row[key] for key in ("doc_type", "data", "scope", "instruction")}
        else:
            context = self.row["request"]
        return {"tool": self.tool, "context": context, "messages": PROMPTS[self.family](self.row)}

    def digest(self) -> str:
        canonical = json.dumps(self.input(), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def load_cases() -> dict[str, Case]:
    cases: dict[str, Case] = {}
    for family in SCORES:
        source, reference = (_rows(DATA / family / name) for name in ("cases.jsonl", "replies.jsonl"))
        if not source or source.keys() != reference.keys() or cases.keys() & source.keys():
            raise ValueError("Incomplete or duplicate reference cases.")
        for key, row in source.items():
            if row["source"] != "synthetic":
                raise ValueError("Only synthetic case inputs are accepted.")
            tool = row.get("tool", row.get("doc_type"))
            if family == "document_edit":
                tool = "document-edit"
            elif tool == "session-notes":
                tool = "recap"
            if not isinstance(tool, str):
                raise ValueError("A synthetic case is missing its tool.")
            cases[key] = Case(family, tool, row, reference[key]["output"])
    return cases


@dataclass
class Scorecard:
    cases: int = 0
    quality_passes: int = 0
    integrity_passed: bool = True
    metering_passed: bool = True
    failures: dict[str, list[str]] = field(default_factory=dict)
    elapsed: list[float] = field(default_factory=list)
    costs: list[Decimal | None] = field(default_factory=list)
    attempts: Counter[str] = field(default_factory=Counter)
    max_observed_attempts: int = 0

    def report(self, limits: Limits | None) -> dict:
        elapsed = sorted(self.elapsed)
        p95 = elapsed[math.ceil(0.95 * len(elapsed)) - 1] if elapsed else None
        quality = self.quality_passes / self.cases
        slow = bool(limits and p95 is not None and p95 > limits.max_p95_ms)
        quality_met = quality >= (limits.min_quality if limits else 1)
        known_costs = [cost for cost in self.costs if cost is not None]
        complete_costs = bool(known_costs) and len(known_costs) == len(self.costs)
        return {
            "cases": self.cases, "quality_passes": self.quality_passes, "quality_rate": quality,
            "generation": ({"provider": limits.generation_provider, "alias": limits.generation_alias,
                            "model": limits.generation_model} if limits else None),
            "passed": quality_met and self.integrity_passed and self.metering_passed and not slow,
            "quality_gate_passed": quality_met, "integrity_gate_passed": self.integrity_passed,
            "metering_gate_passed": self.metering_passed if limits else None,
            "latency_gate_passed": not slow if limits else None,
            "p50_elapsed_ms": elapsed[math.ceil(0.5 * len(elapsed)) - 1] if elapsed else None, "p95_elapsed_ms": p95,
            "attempts_by_purpose": dict(sorted(self.attempts.items())) if limits else None,
            "max_attempts_per_case": self.max_observed_attempts if limits else None,
            "max_usd_per_case": str(max(known_costs)) if complete_costs else None,
            "total_usd": str(sum(known_costs)) if complete_costs else None,
            "failed_cases": self.failures,
        }


def evaluate(cases: dict[str, Case], captures: dict[str, dict] | None, policy: Policy | None) -> dict:
    if (captures is None) != (policy is None):
        raise ValueError("A captured run requires its policy.")
    if captures is not None and captures.keys() != cases.keys():
        raise ValueError("The captured run does not match the required case IDs.")
    if policy and set(policy.tools) != {case.tool for case in cases.values()}:
        raise ValueError("Policy limits must cover exactly the selected tools.")
    scores: dict[str, Scorecard] = defaultdict(Scorecard)
    for key, case in cases.items():
        card = scores[case.tool]
        card.cases += 1
        reply = case.reference
        finish: str | None = "stop"
        resource_failures: set[str] = set()
        if captures is not None and policy is not None:
            captured = CapturedReply.model_validate(captures[key])
            if captured.id != key or captured.context_sha256 != case.digest():
                raise ValueError("Captured input differs from its synthetic case.")
            reply, finish = captured.output, captured.finish_reason
            limits = policy.tools[case.tool]
            resource_failures, cost, counts = measure(
                captured, generation_purpose=PURPOSE[case.family], rules=case.tool == "rules",
                abstained=case.row["expect"].get("expect") == "not_in_sources", policy=policy, limits=limits,
            )
            if len(captured.attempts) > limits.max_attempts_per_case:
                resource_failures.add("attempt_limit")
            if cost is not None and cost > limits.max_usd_per_case:
                resource_failures.add("cost_limit")
            card.elapsed.append(captured.elapsed_ms)
            card.attempts.update(counts)
            card.max_observed_attempts = max(card.max_observed_attempts, captured.observed_attempt_count)
            card.costs.append(cost)
            card.metering_passed &= not resource_failures
        quality_failures = SCORES[case.family](case.row, reply, finish)
        card.quality_passes += int(not quality_failures)
        if quality_failures and (case.row["category"] == "injection" or quality_failures - QUALITY_MISSES):
            card.integrity_passed = False
        if failures := quality_failures | resource_failures:
            card.failures[key] = sorted(failures)
    by_tool = {tool: s.report(policy.tools[tool] if policy else None) for tool, s in sorted(scores.items())}
    return {
        "mode": "captured" if policy else "synthetic_reference",
        "passed": all(r["passed"] for r in by_tool.values()), "tools": by_tool,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tool", help="score one executable tool or document-edit")
    parser.add_argument("--captures", type=Path, help="captured outputs and metering JSONL for the selected cases")
    parser.add_argument("--policy", type=Path, help="per-tool limits and versioned prices for the captured run")
    parser.add_argument("--export-inputs", type=Path, help="write the selected synthetic inputs and their SHA-256")
    args = parser.parse_args(argv)
    try:
        cases = load_cases()
        executors = get_tool_executors()
        tested = {case.tool for case in cases.values()} - {"document-edit"}
        if (tested != {key.value for key in executors} or tested | MEDIA != {key.value for key in ToolId}
                or any(tool_availability(key, ToolSettings(), executors) is None for key in ToolId)):
            raise ValueError("Registry or default availability changed. Review qualification coverage.")
        if args.tool:
            cases = {key: case for key, case in cases.items() if case.tool == args.tool}
            if not cases:
                raise ValueError("No executable cases for the selected tool.")
        policy = Policy.model_validate_json(args.policy.read_bytes()) if args.policy else None
        report = evaluate(cases, _rows(args.captures) if args.captures else None, policy)
        report["disabled_generation"] = sorted(MEDIA)
        if args.export_inputs:
            lines = [json.dumps({"id": key, "context_sha256": case.digest(), **case.input()}, ensure_ascii=False)
                     for key, case in cases.items()]
            # A capture, policy, or source fixture may have been named by accident.
            with args.export_inputs.open("x", encoding="utf-8", newline="\n") as stream:
                stream.write("\n".join(lines) + "\n")
    except (OSError, ValueError, TypeError, KeyError):
        # Pydantic's formatted input can contain the candidate text. Only emit a bounded diagnostic.
        print("Invalid evaluation input. Verify case IDs, context digests, registry coverage, captures and policy.",
              file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, allow_nan=False))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
