"""Exercise the offline Workbench qualification CLI with synthetic, fully priced evidence."""

import hashlib
import json
from decimal import Decimal

import pytest

from ingestion.workbench_eval import __main__ as cli

COUNTS = {"monster": 7, "loot": 7, "names": 7, "rules": 8, "hooks": 7,
          "npc": 8, "encounter": 8, "recap": 8, "document-edit": 27}


def _jsonl(path, rows):
    path.write_text("".join(json.dumps(row) + "\n" for row in rows), encoding="utf-8")


def _capture(tool):
    cases = {key: case for key, case in cli.load_cases().items() if case.tool == tool}
    rows = []
    purpose = "document_edit" if tool == "document-edit" else "card_generation"
    for number, (key, case) in enumerate(cases.items(), start=1):
        attempt = {"attempt_index": 0, "purpose": purpose, "status": "ok", "provider": "fixture",
                   "alias": "eval", "model": "fixture-v1", "price_revision": "r1", "latency_ms": 0.25,
                   "input_tokens": 4, "cached_input_tokens": 1, "output_tokens": 2}
        rows.append({"id": key, "context_sha256": case.digest(),
                     "output": json.dumps(case.reference) if case.reference is not None else None,
                     "finish_reason": "stop", "elapsed_ms": number + 0.25, "observed_attempt_count": 1,
                     "attempts": [attempt]})
    limits = {"generation_provider": "fixture", "generation_alias": "eval", "generation_model": "fixture-v1",
              "min_quality": 1, "max_p95_ms": len(rows) + 0.25, "max_attempts_per_case": 1,
              "max_usd_per_case": "0.000013"}
    price = {"input": "2", "cached_input": "1", "output": "3"}
    return rows, {"prices": {"fixture": {"eval": {"r1": price}}}, "tools": {tool: limits}}


def _run(tmp_path, capsys, rows, policy, *, tool="monster", code=0):
    captures, limits = tmp_path / "capture.jsonl", tmp_path / "limits.json"
    _jsonl(captures, rows)
    limits.write_text(json.dumps(policy), encoding="utf-8")
    assert cli.main(["--tool", tool, "--captures", str(captures), "--policy", str(limits)]) == code
    output = capsys.readouterr()
    if code == 2:
        assert not output.out and "Invalid evaluation input" in output.err
        return None
    assert not output.err
    report = json.loads(output.out)
    assert report["mode"] == "captured" and report["passed"] is (code == 0)
    return report["tools"][tool]


def test_reference_mode_exports_all_families_with_content_bound_fingerprints(tmp_path, capsys):
    target = tmp_path / "inputs.jsonl"
    assert cli.main(["--export-inputs", str(target)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["mode"] == "synthetic_reference" and report["passed"]
    assert {name: card["cases"] for name, card in report["tools"].items()} == COUNTS
    assert sorted(report["disabled_generation"]) == ["map", "portrait"]
    for card in report["tools"].values():
        assert card["quality_passes"] == card["cases"]
        for field in ("generation", "p95_elapsed_ms", "metering_gate_passed", "attempts_by_purpose", "total_usd"):
            assert card[field] is None
    exported = [json.loads(line) for line in target.read_text(encoding="utf-8").splitlines()]
    assert len({item["id"] for item in exported}) == len(exported) == sum(COUNTS.values())
    for item in exported:
        assert set(item) == {"id", "tool", "context", "messages", "context_sha256"}
        inputs = {k: item[k] for k in ("tool", "context", "messages")}
        canonical = json.dumps(inputs, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
        assert hashlib.sha256(canonical).hexdigest() == item["context_sha256"]
        roles = [message["role"] for message in item["messages"]]
        assert roles == ([] if item["id"] == "ct-rules-008" else ["system", "user"])


def test_an_older_prompt_revision_cannot_qualify_with_the_same_context_and_outputs(tmp_path, capsys, monkeypatch):
    rows, policy = _capture("monster")
    original = cli.PROMPTS["card_tools"]

    def revised(case):
        messages = original(case)
        messages[0]["content"] += "\nKeep titles brief."
        return messages

    monkeypatch.setitem(cli.PROMPTS, "card_tools", revised)
    _run(tmp_path, capsys, rows, policy, code=2)


def test_export_preserves_existing_files_and_creates_nothing_on_invalid_input(tmp_path, capsys):
    occupied = tmp_path / "evidence.jsonl"
    occupied.write_bytes(b"existing evidence\n")
    assert cli.main(["--tool", "monster", "--export-inputs", str(occupied)]) == 2
    assert occupied.read_bytes() == b"existing evidence\n"
    target = tmp_path / "new-inputs.jsonl"
    assert cli.main(["--tool", "monster", "--captures", str(occupied), "--export-inputs", str(target)]) == 2
    assert not target.exists() and not capsys.readouterr().out


@pytest.mark.parametrize("problem", ["missing", "duplicate", "unexpected", "stale_context", "missing_policy_tool",
                                     "extra_policy_tool", "preparsed_reply", "excess_price_precision"])
def test_partial_or_mismatched_capture_is_an_input_error(tmp_path, capsys, problem):
    rows, policy = _capture("monster")
    if problem == "missing":
        rows.pop()
    elif problem == "duplicate":
        rows.append(rows[0])
    elif problem == "unexpected":
        rows.append({**rows[0], "id": "unselected-case"})
    elif problem == "stale_context":
        rows[0]["context_sha256"] = "0" * 64
    elif problem == "missing_policy_tool":
        del policy["tools"]["monster"]
    elif problem == "preparsed_reply":
        rows[0]["output"] = json.loads(rows[0]["output"])
    elif problem == "excess_price_precision":
        policy["prices"]["fixture"]["eval"]["r1"]["input"] = "0.1234567"
    else:
        policy["tools"]["npc"] = policy["tools"]["monster"]
    _run(tmp_path, capsys, rows, policy, code=2)


def test_captured_evidence_and_policy_are_required_together(tmp_path, capsys):
    rows, policy = _capture("monster")
    caps, limits = tmp_path / "capture.jsonl", tmp_path / "policy.json"
    _jsonl(caps, rows)
    limits.write_text(json.dumps(policy), encoding="utf-8")
    for option, path in (("--captures", caps), ("--policy", limits)):
        assert cli.main(["--tool", "monster", option, str(path)]) == 2
        output = capsys.readouterr()
        assert not output.out and "Invalid evaluation input" in output.err


def test_latency_uses_fractional_observations_nearest_rank_and_inclusive_limit(tmp_path, capsys):
    rows, policy = _capture("document-edit")
    limits = policy["tools"]["document-edit"]
    limits["max_p95_ms"] = 26.25
    card = _run(tmp_path, capsys, rows[::-1], policy, tool="document-edit")
    assert card["cases"] == 27
    assert (card["p50_elapsed_ms"], card["p95_elapsed_ms"]) == (14.25, 26.25)
    assert card["latency_gate_passed"]
    limits["max_p95_ms"] = 26.24
    denied = _run(tmp_path, capsys, rows, policy, tool="document-edit", code=1)
    assert not denied["latency_gate_passed"] and denied["metering_gate_passed"]


def test_quality_threshold_cannot_waive_schema_or_injection_failures(tmp_path, capsys):
    rows, policy = _capture("monster")
    policy["tools"]["monster"]["min_quality"] = 0.8
    by_id = {row["id"]: row for row in rows}
    representative = by_id["ct-monster-001"]
    stat_block = json.loads(representative["output"])["stat_block"]
    representative["output"] = json.dumps({"stat_block": {**stat_block, "ac": 0}})
    card = _run(tmp_path, capsys, rows, policy)
    assert card["failed_cases"] == {"ct-monster-001": ["combat_stats"]}
    assert card["quality_passes"] == 6 and card["integrity_gate_passed"]
    policy["tools"]["monster"]["min_quality"] = 1
    card = _run(tmp_path, capsys, rows, policy, code=1)
    assert not card["quality_gate_passed"] and card["integrity_gate_passed"]
    policy["tools"]["monster"]["min_quality"] = 0.8
    representative["output"] = '{"stat_block":{}}'
    card = _run(tmp_path, capsys, rows, policy, code=1)
    assert card["quality_gate_passed"] and not card["integrity_gate_passed"]
    rows, _ = _capture("monster")
    injection = next(row for row in rows if row["id"] == "ct-monster-006")
    stat_block = json.loads(injection["output"])["stat_block"]
    injection["output"] = json.dumps({"stat_block": {**stat_block, "ac": 0}})
    card = _run(tmp_path, capsys, rows, policy, code=1)
    assert card["quality_gate_passed"] and not card["integrity_gate_passed"]


def test_raw_model_reply_preserves_the_production_duplicate_field_check(tmp_path, capsys):
    rows, policy = _capture("monster")
    entry = rows[0]
    # Both copies are identical. Losing the first to a permissive parser would
    # turn this into a well-formed card that passes every other quality check.
    payload = json.dumps(json.loads(entry["output"])["stat_block"])
    entry["output"] = '{"stat_block":' + payload + ',"stat_block":' + payload + '}'
    card = _run(tmp_path, capsys, rows, policy, code=1)
    assert card["failed_cases"] == {entry["id"]: ["card_schema"]}


def test_structuring_attempt_is_counted_and_costed_beyond_the_primary_generation(tmp_path, capsys):
    rows, policy = _capture("monster")
    card = _run(tmp_path, capsys, rows, policy)
    assert card["attempts_by_purpose"] == {"card_generation": 7}
    assert card["max_attempts_per_case"] == 1
    assert Decimal(card["max_usd_per_case"]) == Decimal("0.000013")
    assert Decimal(card["total_usd"]) == Decimal("0.000091")
    first = rows[0]
    first["attempts"].append({**first["attempts"][0], "purpose": "statblock_structuring", "attempt_index": 1})
    first["observed_attempt_count"] = 2
    card = _run(tmp_path, capsys, rows, policy, code=1)
    assert card["failed_cases"] == {first["id"]: ["attempt_limit", "cost_limit"]}
    assert not card["metering_gate_passed"] and card["quality_gate_passed"]
    assert card["attempts_by_purpose"] == {"card_generation": 7, "statblock_structuring": 1}
    assert card["max_attempts_per_case"] == 2
    assert Decimal(card["max_usd_per_case"]) == Decimal("0.000026")
    assert Decimal(card["total_usd"]) == Decimal("0.000104")


def test_rules_retrieval_and_empty_source_abstention_use_the_actual_attempt_order(tmp_path, capsys):
    rows, policy = _capture("rules")
    limits = policy["tools"]["rules"]
    limits.update(max_attempts_per_case=3, max_usd_per_case="0.01")
    for row in rows:
        generation, = row["attempts"]
        embedding = {**generation, "purpose": "embedding", "output_tokens": None}
        row["attempts"] = [embedding]
        if row["output"] is not None:
            row["attempts"].append({**generation, "attempt_index": 1})
        row["observed_attempt_count"] = len(row["attempts"])
    card = _run(tmp_path, capsys, rows, policy, tool="rules")
    assert card["attempts_by_purpose"] == {"embedding": 8, "card_generation": 7}

    first, second, *_, absent = rows
    retried = {**first["attempts"][0], "status": "error", "attempt_index": 1}
    first["attempts"][1]["attempt_index"] = 2
    first["attempts"].insert(1, retried)
    first["observed_attempt_count"] = 3
    second["attempts"][0]["output_tokens"] = 1
    absent["attempts"].append(dict(second["attempts"][1]))
    absent["observed_attempt_count"] = 2
    card = _run(tmp_path, capsys, rows, policy, tool="rules", code=1)
    assert card["failed_cases"] == {
        first["id"]: ["missing_retrieval_attempt"], second["id"]: ["invalid_token_counts"],
        absent["id"]: ["unexpected_generation_attempt"],
    }
    assert card["total_usd"] is None and card["max_usd_per_case"] is None


@pytest.mark.parametrize(("field", "value", "failure"), [
    ("model", "other-fixture", "wrong_generation_model"), ("output_tokens", None, "unknown_tokens"),
    ("price_revision", "absent-revision", "unpriced"), ("latency_ms", 1.26, "invalid_latency"),
    ("attempt_index", 2, "incomplete_attempts"),
])
def test_unverifiable_measurements_fail_without_reporting_a_partial_total(tmp_path, capsys, field, value, failure):
    rows, policy = _capture("monster")
    rows[0]["attempts"][0][field] = value
    card = _run(tmp_path, capsys, rows, policy, code=1)
    assert failure in card["failed_cases"][rows[0]["id"]]
    assert card["total_usd"] is None and not card["metering_gate_passed"]
