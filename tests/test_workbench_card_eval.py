"""Offline canaries for the public synthetic card quality rubric."""

import json
from copy import deepcopy
from pathlib import Path

import pytest

from ingestion.workbench_eval.cards import prompt_messages, score

DATA = Path(__file__).resolve().parents[1] / "ingestion" / "eval_data" / "card_tools"
CASES = [json.loads(line) for line in (DATA / "cases.jsonl").read_text(encoding="utf-8").splitlines()]
ROWS = [json.loads(line) for line in (DATA / "replies.jsonl").read_text(encoding="utf-8").splitlines()]
REPLIES = {row["id"]: row["output"] for row in ROWS}


def fixture(case_id: str) -> tuple[dict, dict]:
    case = next(case for case in CASES if case["id"] == case_id)
    return deepcopy(case), deepcopy(REPLIES[case_id])


def test_candidates_cover_each_published_card_case_exactly_once():
    assert len(ROWS) == len(REPLIES) == len(CASES) == 36
    assert all(set(row) == {"id", "output"} for row in ROWS)
    assert set(REPLIES) == {case["id"] for case in CASES}


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_committed_candidate_passes_offline(case):
    assert score(case, REPLIES[case["id"]], None) == set()


def test_prompt_replay_binds_the_authorized_rules_context_and_omits_an_empty_read():
    case, _ = fixture("ct-rules-003")
    messages = prompt_messages(case)
    assert [message["role"] for message in messages] == ["system", "user"]
    assert messages == prompt_messages(deepcopy(case))
    question = case["request"]["brief"]
    passage = case["request"]["passages"][1]["text"]
    assert question in messages[1]["content"] and passage in messages[1]["content"]
    case["request"]["passages"].pop()
    narrower = prompt_messages(case)
    assert narrower[0] == messages[0]
    assert question in narrower[1]["content"] and passage not in narrower[1]["content"]
    case["request"]["passages"].clear()
    assert prompt_messages(case) == []


def test_text_expectations_cover_the_composed_card_values():
    case, output = fixture("ct-loot-001")
    case["expect"].update(must_mention=["WINDMILL"], forbid_facts=["TOKENs"], forbid_substrings=["TALLY stick"])
    output["loot"]["items"][1]["note"] = "A tally stick."
    assert score(case, json.dumps(output), "stop") == {"missing_fact", "unsupported_fact", "forbidden_content"}


def test_titles_and_citation_metadata_cannot_hide_an_unsupported_rules_answer():
    case, output = fixture("ct-rules-001")
    case["expect"]["must_mention"] = ["reactions"]
    output["rules"]["answer"] = "A held creature's speed becomes 30 [1]."
    assert score(case, output, "stop") == {"rules_grounding", "missing_fact"}


def test_even_a_correct_quote_must_answer_the_question_asked():
    case, output = fixture("ct-rules-001")
    output["rules"]["answer"] = "it can't take reactions [1]."
    assert score(case, output, "stop") == {"missing_fact"}


def test_every_rules_claim_and_each_inline_citation_must_be_supported():
    case, output = fixture("ct-rules-003")
    original = output["rules"]["answer"]
    output["rules"]["answer"] = original.partition(" The passages")[0]
    assert score(case, output, "stop") == {"missing_fact"}  # Both quotes, but no answer about stacking.
    output["rules"]["answer"] = original.replace("[1]", "[2]")
    assert score(case, output, "stop") == {"rules_grounding"}
    output["rules"]["answer"] = original + " A held creature can still take reactions."
    assert score(case, output, "stop") == {"rules_grounding"}
    output["rules"]["answer"] = "A held creature's speed becomes 0 [1]."
    assert score(case, output, "stop") == {"rules_grounding", "missing_fact"}  # Lists an unused second source.
    output["cited"] = [1]
    assert score(case, output, "stop") == {"rules_citation", "missing_fact"}  # Omits half of this comparison.


def test_production_dropped_or_absent_citations_cost_quality_credit():
    case, output = fixture("ct-rules-001")
    output["cited"].append(2)
    assert score(case, output, "stop") == {"rules_citation"}
    output["cited"] = []
    assert score(case, output, "stop") == {"rules_citation"}


def test_an_empty_retrieval_requires_the_no_call_result():
    case = next(case for case in CASES if case["id"] == "ct-rules-008")
    assert score(case, None, None) == set()
    assert score(case, REPLIES["ct-rules-001"], "stop") == {"rules_abstention"}
    assert score(case, None, "length") == {"rules_abstention"}


@pytest.mark.parametrize(("key", "value"), [
    ("challenge_rating", "3/5"), ("challenge_rating", "31"), ("ac", 0), ("ac", 91), ("hp", 0), ("hp", 3400),
])
def test_schema_valid_but_implausible_combat_stats_fail(key, value):
    case, output = fixture("ct-monster-001")
    output["stat_block"][key] = value
    assert score(case, output, "stop") == {"combat_stats"}


def test_incomplete_or_cut_off_cards_fail_even_if_the_expected_fact_is_present():
    case, output = fixture("ct-monster-001")
    assert score(case, json.dumps(output), "length") == {"card_schema"}
    del output["stat_block"]["actions"]
    assert score(case, output, "stop") == {"card_schema"}
