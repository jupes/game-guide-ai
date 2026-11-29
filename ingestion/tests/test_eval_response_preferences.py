"""Exercise the preference comparison with no retrieval or model requests."""

import json
import sys
from collections.abc import Callable
from pathlib import Path

import pytest

from ingestion import eval_response_preferences as evaluation
from ingestion.eval_response_preferences import CASES, VARIANTS, compare_response_preferences
from service import rag
from service.models import REFUSAL, ChatMode, ChatResponse, ResponsePreferences, Source, SpellContent, StatBlockContent


class FixtureAnswerer:
    model = "fixture"

    def __init__(
        self, change: Callable[[ChatResponse, list[str]], None] | None = None,
    ) -> None:
        self.change = change
        self.calls: list[tuple[str, str, ResponsePreferences | None]] = []

    def answer_with_contexts(
        self, prompt: str, *, mode: str, preferences: ResponsePreferences | None = None,
    ) -> tuple[ChatResponse, list[str]]:
        self.calls.append((prompt, mode, preferences))
        case = next(
            case for case in CASES if (case.answer_case.question, case.answer_case.mode) == (prompt, mode)
        )
        if case.expects_refusal:
            reply = ChatResponse(answer=REFUSAL, answerable=False, sources=[], mode=ChatMode(mode))
            contexts = []
        else:
            facts = ", ".join(case.answer_case.key_facts)
            text = f"Synthetic answer with {facts} [1]."
            if preferences is None or preferences.verbosity != "concise":
                text += " Here is more explanation from the fixture."
            reply = ChatResponse(answer=text, answerable=True, mode=ChatMode(mode),
                                 sources=[Source(book="synthetic source", snippet=facts, page=1)])
            contexts = [facts]
            if mode == "spell":
                reply.spell_content = SpellContent(name="Shield", description="Synthetic spell card")
            if mode == "gm":
                reply.stat_block = StatBlockContent(name="Froghemoth", ac=14, hp=184)
        if preferences is not None and preferences.verbosity == "concise" and self.change is not None:
            self.change(reply, contexts)
        return reply, contexts


def test_preference_eval_compares_every_prose_variant_in_each_mode() -> None:
    answerer = FixtureAnswerer()
    report = compare_response_preferences(answerer)
    assert report["comparisons"] == 35
    assert report["comparisons_with_issues"] == 0
    assert len(answerer.calls) == 42
    assert {case["mode"] for case in report["cases"] if not case["expects_refusal"]} == {
        "sage", "spell", "rules", "gm",
    }
    for case in report["cases"]:
        assert case["baseline_issues"] == []
        assert [(choice["preference"], choice["value"]) for choice in case["variants"]] == list(VARIANTS)
        assert all(not choice["issues"] for choice in case["variants"])
        if not case["expects_refusal"]:
            concise = case["variants"][0]["observed"]
            assert concise["word_count"] < case["baseline"]["word_count"]
            assert concise["first_citation_offset"] == case["baseline"]["first_citation_offset"]


@pytest.mark.parametrize(
    ("case_id", "change", "issue"),
    [
        ("spell-shield", lambda reply, _: setattr(reply, "answer", "A reaction only [1]."),
         "missing_reference_facts"),
        ("spell-shield", lambda reply, _: setattr(reply, "answer", "A reaction gives +5 [9]."),
         "missing_or_unresolvable_citation"),
        ("spell-shield", lambda reply, _: setattr(reply, "spell_content", None), "spell_card_lost"),
        ("gm-froghemoth", lambda reply, _: setattr(reply, "stat_block", None), "stat_block_lost"),
        ("rules-shield", lambda _, contexts: contexts.append("different evidence"), "evidence_changed"),
        ("spell-shield", lambda reply, _: setattr(reply, "mode", ChatMode.sage), "mode_changed"),
        ("sage-off-topic", lambda reply, _: setattr(reply, "answer", "A made-up answer."), "expected_refusal"),
        ("rules-shield", lambda reply, _: setattr(reply.sources[0], "page", 2), "evidence_changed"),
    ],
)
def test_preference_eval_marks_the_regression_on_the_affected_pair(
    case_id: str, change: Callable[[ChatResponse, list[str]], None], issue: str,
) -> None:
    case = next(case for case in CASES if case.id == case_id)
    report = compare_response_preferences(FixtureAnswerer(change), [case])
    assert report["comparisons"] == 5
    assert report["comparisons_with_issues"] == 1
    [observed] = report["cases"]
    assert observed["baseline_issues"] == []
    assert issue in observed["variants"][0]["issues"]
    assert all(not choice["issues"] for choice in observed["variants"][1:])


def test_cli_writes_a_new_report_and_returns_failure_for_a_regression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "preferences.json"
    monkeypatch.setattr(sys, "argv", ["eval_response_preferences", "--output", str(target)])
    monkeypatch.setattr(evaluation, "_load_dotenv", lambda: None)
    monkeypatch.setattr(
        rag, "RagService",
        lambda: FixtureAnswerer(lambda reply, _: setattr(reply, "answer", "Broken fixture")),
    )
    assert evaluation.main() == 1
    report = json.loads(target.read_text(encoding="utf-8"))
    assert report["comparisons_with_issues"] == len(CASES)
    assert report["model_alias"] == "fixture"
    with pytest.raises(SystemExit) as existing:
        evaluation.main()
    assert existing.value.code == 2
    assert json.loads(target.read_text(encoding="utf-8")) == report
