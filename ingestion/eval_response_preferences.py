"""Compare response preferences against the default on paired answer cases."""

from __future__ import annotations

import argparse
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from ingestion.eval_answers import AnswerCase, _load_dotenv, citation_ok, is_refusal, key_fact_hits
from service.models import ChatResponse, ResponsePreferences

VARIANTS = (
    ("verbosity", "concise"),
    ("verbosity", "detailed"),
    ("rules_citations", "citation_forward"),
    ("tone", "warm"),
    ("tone", "dramatic"),
)


@dataclass(frozen=True)
class PreferenceCase:
    id: str
    answer_case: AnswerCase
    expects_refusal: bool = False


CASES = (
    PreferenceCase("sage-froghemoth", AnswerCase("What is a Froghemoth?", ("aberration", "swamp"), "sage")),
    PreferenceCase("spell-shield", AnswerCase("What does the Shield spell do?", ("reaction", "+5"), "spell")),
    PreferenceCase("rules-shield", AnswerCase("What does the Shield spell do?", ("reaction", "+5"), "rules")),
    PreferenceCase("gm-froghemoth", AnswerCase(
        "Give me a table-ready Froghemoth stat block and its usual habitat.", ("aberration", "swamp"), "gm",
    )),
    *(
        PreferenceCase(f"{mode}-off-topic", AnswerCase("How do I evolve a Pokémon?", mode=mode), expects_refusal=True)
        for mode in ("sage", "spell", "rules")
    ),
)


class Answerer(Protocol):
    def answer_with_contexts(
        self, prompt: str, *, mode: str, preferences: ResponsePreferences | None = None,
    ) -> tuple[ChatResponse, list[str]]: ...


def _answer_details(case: AnswerCase, reply: ChatResponse) -> dict[str, object]:
    first_citation = re.search(r"\[\d+\]", reply.answer)
    return {
        "answer": reply.answer,
        "mode": reply.mode.value,
        "answerable": reply.answerable,
        "refused": is_refusal(reply.answer),
        "fact_hits": key_fact_hits(reply.answer, case.key_facts),
        "citation_valid": citation_ok(reply.answer, len(reply.sources)),
        "word_count": len(reply.answer.split()),
        "first_citation_offset": first_citation.start() if first_citation is not None else None,
        "spell_card": reply.spell_content is not None,
        "stat_block": reply.stat_block is not None,
        "sources": [source.model_dump(mode="json", exclude_none=True) for source in reply.sources],
    }


def _answer_issues(case: PreferenceCase, reply: ChatResponse, contexts: Sequence[str]) -> list[str]:
    issues = []
    if reply.mode.value != case.answer_case.mode:
        issues.append("mode_changed")
    if case.expects_refusal:
        if not is_refusal(reply.answer) or reply.answerable or reply.sources or contexts:
            issues.append("expected_refusal")
        return issues
    if is_refusal(reply.answer) or not reply.answerable:
        issues.append("expected_grounded_answer")
    hit, expected = key_fact_hits(reply.answer, case.answer_case.key_facts)
    if expected == 0 or hit != expected:
        issues.append("missing_reference_facts")
    if not citation_ok(reply.answer, len(reply.sources)):
        issues.append("missing_or_unresolvable_citation")
    return issues


def compare_response_preferences(answerer: Answerer, cases: Sequence[PreferenceCase] = CASES) -> dict:
    """Return paired evidence checks and prose measurements for human review."""
    summaries: list[dict] = []
    failures = 0
    for case in cases:
        spec = case.answer_case
        baseline, baseline_contexts = answerer.answer_with_contexts(spec.question, mode=spec.mode)
        # Keep the first observation even if an adapter reuses a mutable list.
        baseline_contexts = list(baseline_contexts)
        baseline_issues = _answer_issues(case, baseline, baseline_contexts)
        variants: list[dict] = []
        for name, value in VARIANTS:
            choice = ResponsePreferences.model_validate({name: value})
            reply, contexts = answerer.answer_with_contexts(
                spec.question, mode=spec.mode, preferences=choice,
            )
            issues = _answer_issues(case, reply, contexts)
            if contexts != baseline_contexts or reply.sources != baseline.sources:
                issues.append("evidence_changed")
            if baseline.spell_content is not None and reply.spell_content is None:
                issues.append("spell_card_lost")
            if baseline.stat_block is not None and reply.stat_block is None:
                issues.append("stat_block_lost")
            failures += bool(baseline_issues or issues)
            variants.append({"preference": name, "value": value, "observed": _answer_details(spec, reply),
                             "issues": issues})
        summaries.append({
            "id": case.id, "question": spec.question, "mode": spec.mode,
            "expected_facts": list(spec.key_facts), "expects_refusal": case.expects_refusal,
            "baseline": _answer_details(spec, baseline), "baseline_issues": baseline_issues, "variants": variants,
        })
    return {
        "comparisons": sum(len(case["variants"]) for case in summaries),
        "comparisons_with_issues": failures,
        "cases": summaries,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Evaluate model-facing response preferences on paired cases")
    parser.add_argument("--output", required=True, type=Path, help="New local JSON report path")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("the output report already exists")
    if not args.output.parent.is_dir():
        parser.error("the output directory does not exist")

    _load_dotenv()
    from service.rag import RagService

    answerer = RagService()
    report = compare_response_preferences(answerer)
    report["model_alias"] = answerer.model
    with args.output.open("x", encoding="utf-8") as output:
        json.dump(report, output, indent=2, ensure_ascii=False)
        output.write("\n")
    print(f'{report["comparisons"]} comparisons, {report["comparisons_with_issues"]} with issues')
    return int(bool(report["comparisons_with_issues"]))


if __name__ == "__main__":
    raise SystemExit(main())
