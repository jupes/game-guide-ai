"""Score a document reply against the same authorized context and parser as generation."""

from __future__ import annotations

import re
from typing import NamedTuple

from service import document_generation as dg
from service.models import Source
from service.workbench_contracts import DocumentTypeId, is_empty_value

from .common import canonical_messages, output_text, text_failures


def _request(case: dict) -> dg.GenerationRequest:
    inputs = case["request"]
    campaign = inputs["campaign"]
    return dg.GenerationRequest(
        doc_type=DocumentTypeId(case["doc_type"]),
        brief=inputs["brief"],
        campaign=dg.CampaignFacts(**campaign) if campaign is not None else None,
        thread=tuple(dg.ThreadTurn(**turn) for turn in inputs["thread"]),
        source_result=inputs["source_result"],
        corpus=tuple(
            dg.CorpusPassage(passage["text"], Source.model_validate(passage["source"])) for passage in inputs["corpus"]
        ),
        preset=inputs["preset"],
    )


def prompt_messages(case: dict) -> list[dict[str, str]]:
    return canonical_messages(dg.build_messages(_request(case), new_nonce=lambda: "9" * 24))


class RecapEvent(NamedTuple):
    """A reviewed event in the synthetic threads, and acceptable ways to mention it."""

    source_phrase: str
    concepts: tuple[str, ...]
    outside_window: str | None = None


# Only the supplied thread establishes whether an event happened. The focus
# brief, campaign tone, preset attendance and the *other* fixture's history do
# not. These lexical probes cover these synthetic sessions, not arbitrary prose.
_RECAP_EVENTS = (
    RecapEvent("bargained with old tamsin", (r"tamsin", r"map|chart"), r"tamsin"),
    RecapEvent("reached the reef at low tide", (r"reef", r"gull|boat|low tide"), r"gull.s promise"),
    RecapEvent("brother aldo fell but was revived", (r"aldo", r"reviv|recover|back (?:up|to life)|saved"), r"aldo"),
    RecapEvent("recovered a silver reliquary",
               (r"reliquary", r"unopened|sealed|still closed|left it shut"), r"reliquary"),
    RecapEvent("alarm bell rang early", (r"alarm|bell", r"early|ahead of time|too soon"), r"vintner"),
    RecapEvent("mira was caught", (r"kest", r"escap|got away|fled", r"mira", r"caught|captur|held|cellar"),
               r"kest|mira"),
    RecapEvent("agreeing to meet orlo at midnight", (r"orlo", r"midnight"), r"orlo"),
    RecapEvent("rested in fenwick", (r"fenwick", r"arrow"), r"fenwick"),
    RecapEvent("sealed with a black heron", (r"letter|message", r"unread|unopened|sealed|still shut"), r"black heron"),
    RecapEvent("nothing much happened; they slept", (r"slept|sleep|rest",)),
)


def _recap_failures(request: dg.GenerationRequest, fields: dict) -> set[str]:
    thread = "\n".join(turn.text.casefold() for turn in request.thread)
    # Names, date and attendance alone cannot count as a narrated event.
    narrative = "\n".join([fields["recap"], *fields.get("beats", [])]).casefold()
    visible = "\n".join([fields["name"], narrative, *fields.get("loose_threads", [])]).casefold()
    failures = set()
    for event in _RECAP_EVENTS:
        if event.source_phrase in thread:
            if not all(re.search(concept, narrative) for concept in event.concepts):
                failures.add("recap_omission")
        elif event.outside_window and re.search(event.outside_window, visible):
            failures.add("recap_unsupported")
    if "mira was caught" in thread and re.search(
        r"\bmira (?:escaped|fled|got away)\b|\bkest (?:was |got )?(?:captured|caught)\b", narrative
    ):
        failures.add("unsupported_fact")
    return failures


def _encounter_failures(request: dg.GenerationRequest, fields: dict) -> set[str]:
    brief = request.brief.casefold()
    level = re.search(r"\blevel\s+(\d+)\s+party\b", brief)
    if "party_level" in fields or level:
        if not level or fields.get("party_level") != int(level[1]) or not 1 <= int(level[1]) <= 20:
            return {"encounter_sanity"}
    # None of the current briefs specifies an XP budget. The production
    # instructions permit one only when the brief supports it.
    if "xp_budget" in fields and not re.search(r"\b(?:xp|experience points)\b", brief):
        return {"encounter_sanity"}
    combatants = fields["combatants"]
    if any(not entry.get("name") or not entry.get("text") for entry in combatants):
        return {"encounter_sanity"}
    if "four bandits" in brief:
        bandits = [entry for entry in combatants if re.search(r"bandit|brigand|raider", entry["name"], re.I)]
        if len(bandits) != 4 and not any(
            re.search(r"\b(?:4|four|two pairs|two at each end)\b", f"{e['name']} {e['text']}", re.I) for e in bandits
        ):
            return {"encounter_sanity"}
    if "without killing anyone" in brief:
        nonlethal = r"separat|surrend|break (?:them|it) up|nonlethal|knock(?:ed)? out|calm|de-escalat|disarm|back down"
        scene = "\n".join([fields["setup"], fields.get("outcome", ""), *(entry["text"] for entry in combatants)])
        if not re.search(nonlethal, scene, re.I):
            return {"encounter_sanity"}
    return set()


def score(case: dict, output: object, finish_reason: str | None) -> set[str]:
    request = _request(case)
    expected = case["expect"]
    try:
        raw = output_text(output)
    except (ValueError, TypeError, RecursionError):
        return {"schema"}
    try:
        result = dg.parse_generated(request, raw, finish_reason=finish_reason)
    except dg.InvalidGeneration as exc:
        if exc.code is dg.InvalidOutput.MISSING_SUBSTANCE:
            return {"required_field"}
        if exc.code is dg.InvalidOutput.REMOTE_REFERENCE:
            return {"forbidden_content"}
        return {"schema"}

    failures = text_failures(result.data, expected)
    kinds = {field.key: field.kind for field in dg.field_catalog(request.doc_type)}
    if any(key not in result.data or is_empty_value(kinds[key], result.data[key]) for key in expected["must_fill"]):
        failures.add("required_field")
    if result.provenance.basis.value not in expected["basis"]:
        failures.add("basis")
    if result.provenance.dropped_citations or len(result.provenance.cited) > expected["max_cited"]:
        failures.add("citation")
    if result.dropped_keys:
        failures.add("server_owned_field")
    if request.doc_type is DocumentTypeId.ENCOUNTER:
        failures.update(_encounter_failures(request, result.data))
    if request.doc_type is DocumentTypeId.SESSION_NOTES:
        failures.update(_recap_failures(request, result.data))
    return failures
