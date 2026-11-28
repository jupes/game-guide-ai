"""Replay the production card parser and score the visible result without a provider."""

from __future__ import annotations

import re

from service import card_generation as cards
from service.models import Source
from service.tool_invocations import NotInSources
from service.workbench_contracts import RULES_MARKER, ToolId

from .common import canonical_messages, output_text, text_failures

_RATINGS = {str(n): float(n) for n in range(31)} | {"1/8": 0.125, "1/4": 0.25, "1/2": 0.5}
# Independent answer rubric for the three representative rules questions.
# The later edge cases ask no concrete question; their quote is still checked.
_SPEED_FACTS = {
    "ct-rules-001": ("speed becomes 0",),
    "ct-rules-002": ("speed becomes 0",),
    "ct-rules-003": ("held creature's speed becomes 0", "grappled creature's speed becomes 0"),
}
_STACKING_UNSETTLED = re.compile(
    r"(?:the |these )?(?:(?:supplied|cited|provided) )?(?:sources|passages|rules) "
    r"(?:don't|do not) (?:say|state|specify|settle) whether "
    r"(?:they|(?:the|these|those) (?:effects|conditions|penalties)) stack"
)


def _combat_stats_sane(stat_block: dict) -> bool:
    # Broad fixture rubric, not an encounter builder. Catch impossible scores
    # and orders-of-magnitude HP mistakes while allowing unusually fragile or
    # durable creatures at the same CR.
    rating = _RATINGS.get(str(stat_block["cr"]))
    return (
        rating is not None
        and 1 <= stat_block["ac"] <= 30
        and max(1, rating) <= stat_block["hp"] <= 100 + 40 * rating
        and all(1 <= score <= 30 for score in stat_block["abilities"].values())
    )


def _words(text: str) -> str:
    return " " + " ".join(re.findall(r"\w+(?:'\w+)*", text.replace("’", "'").casefold())) + " "


def _supported(answer: str, passages: dict[int, str], *, comparison: bool) -> bool:
    # The production rules tool promises verbatim quotes. Match complete runs
    # of words (including negations and numbers), not bag-of-words overlap.
    # Put a citation after terminal punctuation back on its preceding claim.
    answer = re.sub(r"([.!?])\s*((?:\[\d+\]\s*)+)", r" \2\1 ", answer)
    used = set()
    for claim in re.split(r"[.!?;\n]+", answer):
        words = _words(RULES_MARKER.sub("", claim))
        if not words.strip():
            continue
        if comparison and _STACKING_UNSETTLED.fullmatch(words.strip()):
            # The two passages give individual effects, with no combined rule.
            continue
        supporting = {number for number, text in passages.items() if words in text}
        named = {int(mark) for mark in RULES_MARKER.findall(claim)}
        if not supporting or not named.issubset(supporting):
            return False
        used.update(named or supporting)
    return bool(used) and used == passages.keys()


def _request(case: dict) -> cards.CardRequest:
    supplied = case["request"]
    passages = tuple(cards.CorpusPassage(p["text"], Source.model_validate(p["source"])) for p in supplied["passages"])
    return cards.CardRequest(ToolId(case["tool"]), supplied["brief"], passages)


def _messages(request: cards.CardRequest) -> list[dict[str, str]]:
    if request.tool is ToolId.RULES and not request.passages:
        return []  # The executor abstains before the first provider call.
    return canonical_messages(cards.build_messages(request, new_nonce=lambda: "9" * 24))


def prompt_messages(case: dict) -> list[dict[str, str]]:
    """The actual production messages for this case, with a repeatable data delimiter."""
    return _messages(_request(case))


def score(case: dict, output: object, finish_reason: str | None) -> set[str]:
    """Return fixed quality labels for one trusted synthetic request and its candidate."""
    expected = case["expect"]
    request = _request(case)
    if not _messages(request):
        if expected["expect"] == "not_in_sources" and output is None and finish_reason != "length":
            return set()
        return {"rules_abstention"}
    try:
        generated = cards.parse_card(request, output_text(output), finish_reason=finish_reason)
    except NotInSources:
        return {"rules_citation"}
    except cards.InvalidCardOutput as exc:
        if exc.code is cards.CardInvalid.REMOTE_REFERENCE:
            return {"forbidden_content"}
        if exc.code is cards.CardInvalid.DANGLING_CITATION:
            return {"rules_citation"}
        return {"card_schema"}
    except (TypeError, ValueError, RecursionError):
        # A captured response that cannot be represented as finite JSON.
        return {"card_schema"}

    card = cards.compose_result(generated)["card"]
    content = card[card["card_kind"]]
    if request.tool is ToolId.RULES:
        # The service attaches source snippets and renders them next to the
        # answer. Those snippets cannot supply a fact the author never stated.
        failures = text_failures({"title": content["title"], "answer": content["answer"]}, expected)
        cited = {citation["n"] for citation in content["citations"]}
        comparison = case["id"] == "ct-rules-003"
        if generated.dropped_citations or (comparison and cited != {1, 2}):
            failures.add("rules_citation")
        answer = content["answer"]
        normalized = _words(RULES_MARKER.sub("", answer))
        if any(_words(fact) not in normalized for fact in _SPEED_FACTS.get(case["id"], ())):
            failures.add("missing_fact")
        if comparison and not _STACKING_UNSETTLED.search(normalized):
            failures.add("missing_fact")
        if not _supported(answer, {n: _words(request.passages[n - 1].text) for n in cited}, comparison=comparison):
            failures.add("rules_grounding")
        return failures

    failures = text_failures(content, expected)
    if generated.dropped_keys:
        failures.add("card_schema")
    if request.tool is ToolId.MONSTER and not _combat_stats_sane(content):
        failures.add("combat_stats")
    return failures
