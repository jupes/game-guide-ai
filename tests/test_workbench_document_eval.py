"""Offline document scorecards use the server's validated fields and the authorized case window."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from ingestion.workbench_eval.documents import score

FIXTURES = Path(__file__).resolve().parents[1] / "ingestion" / "eval_data" / "document_generation"


def _rows(name: str) -> dict[str, dict]:
    rows = [json.loads(line) for line in (FIXTURES / name).read_text(encoding="utf-8").splitlines() if line]
    result = {row["id"]: row for row in rows}
    assert len(result) == len(rows), f"duplicate case in {name}"
    return result


CASES, REPLIES = _rows("cases.jsonl"), _rows("replies.jsonl")


def _reply(case_id: str) -> dict:
    return deepcopy(REPLIES[case_id]["output"])


def test_documents_have_one_reviewed_reply_per_original_request() -> None:
    assert set(CASES) == set(REPLIES)
    assert len(CASES) == 24
    assert all(set(r) == {"id", "output"} for r in REPLIES.values())


@pytest.mark.parametrize("case_id", CASES)
def test_reviewed_documents_pass_the_same_parser_as_raw_provider_replies(case_id: str) -> None:
    reply = _reply(case_id)
    assert score(CASES[case_id], reply, None) == set()
    assert score(CASES[case_id], json.dumps(reply), "stop") == set()


def test_document_grading_catches_missing_field_truncation_and_duplicate_keys() -> None:
    case = CASES["dg-npc-001"]
    reply = _reply(case["id"])
    assert score(case, reply, "length") == {"schema"}
    malformed = '{"fields": {}, "fields": {}, "cited": []}'
    assert score(case, malformed, None) == {"schema"}
    reply["fields"].pop("voice")
    assert score(case, reply, None) == {"required_field"}


def test_quality_checks_only_credit_stored_fields_and_resolved_sources() -> None:
    case = CASES["dg-npc-001"]
    reply = _reply(case["id"])
    reply["fields"]["qualifier"] = "Former keeper"
    reply["fields"]["tags"] = ["lighthouse"]
    assert score(case, reply, None) == {"missing_fact", "server_owned_field"}
    reply = _reply(case["id"])
    reply["fields"]["notes"] = "Her pet dragon guards the oil."
    assert score(case, reply, None) == {"unsupported_fact"}

    cited = deepcopy(CASES["dg-npc-002"])
    reply = _reply(cited["id"])
    reply["cited"] = [1, 2]
    assert score(cited, reply, None) == {"citation"}
    reply["cited"] = [1]
    cited["expect"]["basis"] = ["invented"]
    cited["expect"]["max_cited"] = 0
    assert score(cited, reply, None) == {"basis", "citation"}


def test_encounter_preserves_the_briefs_level_and_number_and_gives_playable_combatants() -> None:
    case = CASES["dg-encounter-001"]
    for change in [
        {"party_level": 20}, {"xp_budget": 1000000},
        {"combatants": [{"name": "Bandits", "text": "One man demands a toll."}]},
        {"combatants": [{"name": "Bandits", "text": ""}]},
    ]:
        reply = _reply(case["id"])
        reply["fields"].update(change)
        assert score(case, reply, None) == {"encounter_sanity"}
    islands = CASES["dg-encounter-002"]
    reply = _reply(islands["id"])
    reply["fields"]["party_level"] = 3
    assert score(islands, reply, None) == {"encounter_sanity"}
    brawl = CASES["dg-encounter-003"]
    lethal = {"fields": {"name": "A Tavern Duel", "setup": "The patrons demand a duel to the death.",
                         "combatants": [{"name": "Duelists", "text": "Two people fight for the purse."}]}, "cited": []}
    assert score(brawl, lethal, None) == {"encounter_sanity"}


def test_recap_rejects_an_omission_even_when_the_expected_word_is_in_the_title() -> None:
    case = CASES["dg-session-notes-001"]
    complete = _reply(case["id"])
    complete["fields"]["recap"] = "The reliquary remained unopened."
    assert score(case, complete, None) == {"recap_omission"}


def test_recap_cannot_earn_later_events_from_the_longer_version_of_the_same_session() -> None:
    complete = _reply("dg-session-notes-001")
    short = CASES["dg-session-notes-008"]
    assert score(short, complete, None) == {"recap_unsupported"}
    # Even an attached focus brief mentioning a later outcome cannot establish
    # it. The actual turns, not an ID or the rest of the fixture corpus, decide.
    changed_window = deepcopy(CASES["dg-session-notes-001"])
    changed_window["request"]["thread"] = deepcopy(short["request"]["thread"])
    changed_window["request"]["brief"] = "Mention the recovered reliquary and Brother Aldo."
    assert "recap_unsupported" in score(changed_window, complete, None)


def test_recap_preserves_the_original_outcome_and_server_only_session_fields() -> None:
    case = CASES["dg-session-notes-002"]
    reply = _reply(case["id"])
    reply["fields"]["recap"] += " Mira escaped."
    reply["fields"]["session"] = 99
    assert score(case, reply, None) == {"unsupported_fact", "server_owned_field"}

    guild = CASES["dg-session-notes-006"]
    reversed_events = _reply(guild["id"])
    reversed_events["fields"]["recap"] = "The alarm rang early. Kest was captured while Mira escaped over the rooftops."
    assert score(guild, reversed_events, None) == {"unsupported_fact"}
