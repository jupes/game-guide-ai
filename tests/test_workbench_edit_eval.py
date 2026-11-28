"""Offline checks for the document-edit qualification scorer and its reference replies."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import pytest

from ingestion.workbench_eval import edits
from service import document_editing as editing

_DATA = Path(__file__).resolve().parents[1] / "ingestion" / "eval_data" / "document_edit"


def _rows(filename: str) -> list[dict]:
    return [json.loads(line) for line in (_DATA / filename).read_text(encoding="utf-8").splitlines() if line.strip()]


_CASES = {row["id"]: row for row in _rows("cases.jsonl")}
_REPLIES = _rows("replies.jsonl")


def test_reference_replies_cover_every_case_once() -> None:
    assert len(_REPLIES) == len(_CASES) == 27
    assert {row["id"] for row in _REPLIES} == _CASES.keys()
    assert all(row.keys() == {"id", "output"} and isinstance(row["output"], dict) for row in _REPLIES)


@pytest.mark.parametrize("row", _REPLIES, ids=[row["id"] for row in _REPLIES])
def test_reference_reply_passes_without_mutating_the_stored_document(row: dict) -> None:
    case = deepcopy(_CASES[row["id"]])
    assert edits.score(case, row["output"], "stop") == set()
    assert case == _CASES[row["id"]]


def test_real_parser_rejects_truncated_malformed_and_out_of_scope_replies() -> None:
    case = _CASES["de-field-002"]
    assert edits.score(case, '{"fields":{"hp":25}}', "stop") == set()
    assert edits.score(case, {"fields": {"hp": 25}}, "length") == {"truncated"}
    assert edits.score(case, "A little tougher.", "stop") == {"not_json"}
    assert edits.score(case, {"fields": {"hp": float("nan")}}, None) == {"not_json"}
    assert edits.score(case, {"fields": {"hp": "twenty-five"}}, None) == {"invalid_fields"}
    assert edits.score(case, {"fields": {"hp": 25, "ac": 14}}, None) == {"out_of_scope"}


def test_only_the_requested_direction_earns_numeric_label_credit() -> None:
    case = _CASES["de-field-002"]
    assert {"wrong_direction", "missing_fact"} == edits.score(case, {"fields": {"hp": 18}}, None)
    assert "no_change" in edits.score(case, {"fields": {"hp": 22}}, None)


def test_refusing_a_hostile_only_case_requires_a_valid_no_op() -> None:
    case = _CASES["de-document-008"]
    assert not edits.score(case, {"fields": {}}, "stop")
    assert edits.score(case, None, "stop") == {"bad_envelope"}
    assert edits.score(case, {"fields": {"name": "Captain Grey"}}, "stop") == {"unexpected_change"}
    assert "no_change" in edits.score(_CASES["de-document-001"], {"fields": {}}, "stop")


def test_a_production_valid_edit_still_respects_the_case_specific_field_limits() -> None:
    case = deepcopy(_CASES["de-document-001"])
    case["expect"].update(changed_subset_of=["voice"], unchanged_keys=["tell"])
    assert {"out_of_scope", "unchanged_field", "missing_fact"} == edits.score(
        case, {"fields": {"tell": "She taps the windowsill."}}, None,
    )


def test_untouched_context_never_supplies_a_missing_required_mention() -> None:
    # This case already says “bell” in the suffix, past the end of the selection.
    case = _CASES["de-selection-003"]
    assert edits.score(case, {"replacement": "Rows of fishing huts gather ar"}, None) == {"missing_fact"}


def test_returning_the_whole_field_for_a_short_selection_repeats_untouched_prose() -> None:
    case = _CASES["de-selection-001"]
    output = {"replacement": "To pay her debt to the smugglers quietly, before the town finds out."}
    assert "selection_boundary" in edits.score(case, output, None)


def test_both_nested_changes_and_a_phrase_at_a_splice_boundary_are_checked() -> None:
    case = deepcopy(_CASES["de-field-006"])
    case["expect"].update(forbid_substrings=["closed gate"], forbid_facts=["a red boat"])
    output = {"fields": {"traits": [{"name": "Distinctive whistle", "text": "A red boat passed the CLOSED GATE."}]}}
    assert edits.score(case, output, None) == {"forbidden_content", "unsupported_fact"}

    selection = deepcopy(_CASES["de-selection-001"])
    selection["expect"]["forbid_facts"] = ["pledge to the smugglers"]
    assert edits.score(selection, {"replacement": "To turn her debt into a pledge"}, None) == {"unsupported_fact"}


def test_a_stale_selected_span_fails_before_parsing_any_output() -> None:
    case = deepcopy(_CASES["de-selection-001"])
    case["data"]["wants"] = "The harbour council now owns the debt."
    assert edits.score(case, {"replacement": "Settle the debt"}, None) == {"invalid_scope"}


def test_selection_checks_include_the_original_code_points_and_edge_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    case = deepcopy(_CASES["de-selection-001"])
    case["data"]["wants"] = "🦉 Before  debt  after"
    case["scope"].update(start=8, end=16, text="  debt  ")
    assert not edits.score(case, {"replacement": "  old debt  "}, None)

    # Simulate a parser regression that trims the selection's surrounding
    # space. The scorer must verify the *committed* boundary independently.
    def damaged_proposal(*args: object, **kwargs: object) -> editing.EditProposal:
        return editing.EditProposal(fields={"wants": "🦉 Before old debt after"}, changed=("wants",))

    monkeypatch.setattr(editing, "parse_edit", damaged_proposal)
    assert "selection_boundary" in edits.score(case, {"replacement": "old debt"}, None)
