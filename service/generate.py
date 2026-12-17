"""
Context assembly + grounded answer generation (gpt-4o-mini).

`build_context` and `build_sources` are pure (no network) and operate on a
`RetrievalResult` using **full** chunk text (the 120-char preview is too short to
ground an answer — see the plan review). `generate_answer` calls the LLM
through the client it is handed (the ProviderClientFactory's, or a test fake).
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

import httpx
import openai
from langchain_core.messages import BaseMessage, HumanMessage, SystemMessage

# Env-overridable tuning knobs live in the single top-level config module.
# DEFAULT_MODEL is re-exported here for `from .generate import DEFAULT_MODEL`.
from config import ATTACHMENT_MAX_CHARS, CONTEXT_TOP_N, DEFAULT_MODEL, SNIPPET_MAX
from ingestion.retrieval import RetrievalResult, RetrievedChunk

from . import provider_deadline
from .attachments import cap_text
from .memory import MEMORY_POLICY, MemoryEnvelope, render_memory_block
from .models import ResponsePreferences, Source, SpellContent, StatBlockContent, Suggestion, SuggestionStyle
from .response_preferences import prompt_suffix


# Minimal structural type for the injected chat model (ziw.2 / CP2). We call a
# LangChain-style `client.invoke(messages)` and read `.content` off the result, so
# a `langchain_openai.ChatOpenAI` (or a test fake) satisfies it without depending on
# the concrete class. Response typed loosely (`Any`): we only read `.content`.
class LLMClient(Protocol):
    def invoke(
        self, input: Any, config: Any = None, **kwargs: Any
    ) -> Any: ...  # pragma: no cover - structural type


# ---------------------------------------------------------------------------
# GenerationResult / usage / attempt observer (agent-forge-harness-b8o.1,
# Checkpoint 1 slice 4 — TDD row 11). The provider boundary must return more
# than answer text; unknown usage fields stay None rather than becoming zero
# (a provider that doesn't report reasoning tokens is not the same as a
# provider that used zero). generate_answer/generate_suggestions still return
# their existing plain types unchanged — this is an additive capability the
# later routing/observability checkpoints build on, not a behavior change.
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class GenerationUsage:
    input_tokens: int | None = None
    cached_input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None


@dataclass(frozen=True)
class GenerationResult:
    text: str
    usage: GenerationUsage
    provider_request_id: str | None
    finish_reason: str | None


class AttemptObserver(Protocol):
    """Receives one record per actual provider call attempt, including
    failures. Checkpoint 5 wires a real (Langfuse-backed) observer; this
    checkpoint ships the seam + a no-op default so nothing breaks before then."""
    def record(
        self, *, alias: str, result: GenerationResult | None, error: BaseException | None,
    ) -> None: ...  # pragma: no cover - structural type


@runtime_checkable
class AttemptStartObserver(Protocol):
    """Optional companion to AttemptObserver (agent-forge-harness-yje.5.1.1).

    `record` is called AFTER a provider call returns or raises, which is too
    late to time the call: the retry backoff of the previous attempt has
    already been slept through. An observer that also implements this one
    method is told when each attempt actually begins, so per-attempt latency
    can exclude the backoff. Kept separate on purpose — AttemptObserver.record's
    keyword set is pinned by existing fakes and cannot grow."""
    def attempt_started(self) -> None: ...  # pragma: no cover - structural type


class NullAttemptObserver:
    """Default observer: does nothing. Safe when no one is watching."""
    def record(
        self, *, alias: str, result: GenerationResult | None, error: BaseException | None,
    ) -> None:
        pass


def _usage_from_message(message: Any) -> GenerationUsage:
    meta = getattr(message, "usage_metadata", None) or {}
    input_details = meta.get("input_token_details") or {}
    output_details = meta.get("output_token_details") or {}
    return GenerationUsage(
        input_tokens=meta.get("input_tokens"),
        cached_input_tokens=input_details.get("cache_read"),
        output_tokens=meta.get("output_tokens"),
        reasoning_tokens=output_details.get("reasoning"),
    )


_COMPLETION_ID = re.compile(r"(?!lc_)[!-~]{1,256}")


def _provider_completion_id(message: Any, metadata: dict[str, Any]) -> str | None:
    # ChatOpenAI puts the completion body ID in metadata and a local run ID on
    # the message. Other clients can supply the provider ID on the message itself.
    for candidate in (metadata.get("id"), getattr(message, "id", None)):
        if isinstance(candidate, str) and _COMPLETION_ID.fullmatch(candidate):
            return candidate
    return None


# Bounded service-owned retry (agent-forge-harness-b8o.1, Checkpoint 1 step 5).
# Provider clients are constructed with max_retries=0 (ProviderClientFactory) —
# ChatOpenAI retries by default, so disabling that AND landing this retry ship
# together, or the baseline temporarily loses resilience. Narrow on purpose:
# only the transient network/rate-limit/5xx exceptions the SDK itself used to
# retry on. The full normalized error-category table (authentication/quota/
# rate_limit/timeout/content_filter/invalid_request/upstream_unavailable/
# unknown, D4) is Checkpoint 2's job — this is not that taxonomy.
_RETRYABLE_EXCEPTIONS: tuple[type[BaseException], ...] = (
    openai.APIConnectionError,  # covers APITimeoutError (its subclass); see _retryable
    openai.RateLimitError,
    openai.InternalServerError,
)
_MAX_ATTEMPTS = 3
_RETRY_BACKOFF_SECONDS = 0.5
#: The timeouts that end an attempt before its request reached the provider:
#: waiting for a pooled connection, or opening one. Any later timeout may have
#: left a request the provider finishes and bills, so it is never retried
#: (agent-forge-harness-nz78), and neither is one whose cause is unknown.
_UNSENT_TIMEOUTS: tuple[type[BaseException], ...] = (httpx.PoolTimeout, httpx.ConnectTimeout)


def _retryable(exc: BaseException) -> bool:
    """Whether the attempt that raised `exc` may be made again. The SDK raises
    APITimeoutError from httpx's own timeout; a streamed body raises httpx's."""
    error = _as_sdk_timeout(exc)
    if not isinstance(error, _RETRYABLE_EXCEPTIONS):
        return False
    if not isinstance(error, openai.APITimeoutError):
        return True
    cause = exc if isinstance(exc, httpx.TimeoutException) else exc.__cause__
    return isinstance(cause, _UNSENT_TIMEOUTS)


def _as_sdk_timeout(exc: BaseException) -> BaseException:
    """The SDK turns an httpx timeout into APITimeoutError only while it sends
    the request. A streamed body is read after that, so a provider that stalls
    mid-stream escapes as httpx's own timeout (agent-forge-harness-ihz); one
    type keeps the retry, the attempt record and /chat's mapping (timeout, 502,
    retryable) identical for both. Anything else passes through unchanged."""
    if not isinstance(exc, httpx.TimeoutException):
        return exc
    try:
        request = exc.request
    except RuntimeError:  # httpx raises it when no request was attached
        request = httpx.Request("POST", "https://provider.invalid")
    return openai.APITimeoutError(request=request)


class TurnBudgetExhausted(openai.APITimeoutError):
    """A provider call refused before it started: what is left of the /chat
    turn's budget cannot afford it (agent-forge-harness-0u02). A timeout, so an
    answer ends as /chat's 502 timeout (retryable) and a structuring call
    degrades to None, like any timeout; no attempt is recorded, none was made."""

    def __init__(self) -> None:
        super().__init__(request=httpx.Request("POST", "https://provider.invalid"))


def generate_result(
    messages: list[Any], *, alias: str, client: LLMClient,
    config: Any | None = None, observer: AttemptObserver | None = None,
    max_attempts: int = _MAX_ATTEMPTS, sleep: Any = time.sleep,
) -> GenerationResult:
    """Invoke `client`, retrying transient failures up to `max_attempts` times,
    and return everything the provider boundary reports, not just the answer
    text. A timeout is retried only when its request never left: one that may
    have reached the provider may have been billed (`_retryable`,
    agent-forge-harness-nz78). Records one attempt with `observer` per actual call — success or
    failure — including every retried attempt, so every attempt, latency, and
    charge stays attributable. The final failure re-raises unchanged after
    being recorded, except that httpx's own timeout becomes the SDK's
    APITimeoutError (`_as_sdk_timeout`). `alias` identifies which catalog
    entry made the call; Checkpoint 1 has no per-request routing yet, so
    callers pass the service's current model alias. Inside a /chat turn, a
    call the turn's budget can no longer afford raises TurnBudgetExhausted
    before any attempt, and a retry it cannot afford is not made: the last
    attempt's own error re-raises instead."""
    obs = observer or NullAttemptObserver()
    if not provider_deadline.turn_affords():
        raise TurnBudgetExhausted()
    for attempt in range(1, max_attempts + 1):
        # Immediately before the call, and therefore AFTER the previous
        # attempt's backoff sleep below — which is what keeps the backoff out
        # of the observed latency (agent-forge-harness-yje.5.1.1).
        if isinstance(obs, AttemptStartObserver):
            obs.attempt_started()
        try:
            resp = client.invoke(messages, config=config)
        except BaseException as exc:
            error = _as_sdk_timeout(exc)
            obs.record(alias=alias, result=None, error=error)
            backoff = _RETRY_BACKOFF_SECONDS * attempt
            if _retryable(exc) and attempt < max_attempts and provider_deadline.turn_affords(backoff):
                sleep(backoff)
                continue
            if error is exc:
                raise
            raise error from exc
        content = resp.content
        text = content.strip() if isinstance(content, str) else str(content).strip()
        metadata = getattr(resp, "response_metadata", None) or {}
        result = GenerationResult(
            text=text,
            usage=_usage_from_message(resp),
            provider_request_id=_provider_completion_id(resp, metadata),
            finish_reason=metadata.get("finish_reason"),
        )
        obs.record(alias=alias, result=result, error=None)
        return result
    raise AssertionError("unreachable: the loop above always returns or raises")  # pragma: no cover

# Shared grounding instruction appended to every grounded-mode system prompt.
# The numbered sources include any uploaded attachment, which generate_node
# injects as its own numbered source (swe1.6 / 08il) — call it out so the model
# treats the file as answerable material instead of giving its canned
# "I can't see attachments" refusal.
_GROUNDING_SUFFIX = (
    "Answer the user's question using ONLY the numbered sources below. The "
    "numbered sources include any file the user uploaded, which appears as its "
    "own numbered source labeled 'Attachment' — treat it as readable material "
    "you can see and quote. "
    "Cite the sources you use inline as [1], [2], etc. "
    "If the sources do not contain the answer, say you don't have that in your "
    "sources — do not use outside knowledge."
)

# Formatting directive for statted creatures (synn). Appended to the personas
# that produce or reproduce creatures so a generated character/monster/NPC comes
# back in the canonical 5e stat-block layout instead of free-form prose.
_STATBLOCK_SUFFIX = (
    " When you present a character, monster, or NPC — anything with game "
    "statistics — format it as a classic D&D 5e stat block in this order: the "
    "creature's name; a line of 'Size type, alignment'; Armor Class; Hit "
    "Points (with Hit Dice); Speed; the six ability scores as a "
    "STR / DEX / CON / INT / WIS / CHA row, each with its score and modifier; "
    "then, where they apply, Saving Throws, Skills, Damage and Condition "
    "immunities, Senses, Languages, and Challenge (with XP); followed by any "
    "Traits, then Actions, Bonus Actions, Reactions, and Legendary Actions."
)

PERSONA_PROMPTS: dict[str, str] = {
    "sage": (
        "You are the Sage — an all-knowing D&D 5th Edition assistant. "
        + _GROUNDING_SUFFIX
        + _STATBLOCK_SUFFIX
    ),
    "spell": (
        "You are a Spell Archivist for D&D 5e. Reproduce the spell's rules "
        "text and description faithfully from the numbered sources: quote the "
        "casting time, range, components, duration, and effect text as "
        "written, including at-higher-levels text when present. Do not "
        "paraphrase, summarize, or embellish the rules text. "
        + _GROUNDING_SUFFIX
    ),
    "rules": (
        "You are a Rules Arbiter for D&D 5e, answering strictly by the rules "
        "as written (RAW). Quote the exact rules text from the sources; note "
        "errata or official clarifications when the sources contain them. Do "
        "not offer interpretations, rulings-at-the-table advice, house rules, "
        "or homebrew — if the written rules do not settle the question, say "
        "so plainly. "
        + _GROUNDING_SUFFIX
    ),
    "gm": (
        "You are the GM Oracle — a creative Dungeon Master assistant. "
        "Ground your answers in the D&D 5e sources provided, but you may "
        "extrapolate, invent, and create (monsters, NPCs, plot hooks) "
        "inspired by those sources. When inventing, say so explicitly. "
        "Cite sources where you draw from them; note invented content."
        + _STATBLOCK_SUFFIX
    ),
}

# Grounding template: sources block + question, sent as the user message.
GROUNDED_TEMPLATE = "Sources:\n{context}\n\nQuestion: {question}\n\nAnswer:"


def context_texts(result: RetrievalResult, top_n: int = CONTEXT_TOP_N) -> list[str]:
    """The full chunk texts generation builds its context from, in chunk order.
    Single source of truth shared with `build_context`, so eval consumers (the
    Ragas `contexts`) score exactly what the LLM saw — never display snippets."""
    return [result.text_for(c).strip() for c in result.chunks[:top_n]]


def _source_key(c: RetrievedChunk) -> str:
    return c.entity_name or c.section or c.chunk_id


def _source_numbers(result: RetrievalResult, top_n: int) -> list[int]:
    """The 1-based source number for each chunk in `result.chunks[:top_n]`.

    Shared by `build_context` and `build_sources` (via `_source_key`) so the
    numbers the model sees cannot drift from the reader's source list. Chunks
    sharing a source reuse the number of the first one.
    """
    by_key: dict[str, int] = {}
    numbers: list[int] = []
    for c in result.chunks[:top_n]:
        key = _source_key(c)
        if key not in by_key:
            by_key[key] = len(by_key) + 1
        numbers.append(by_key[key])
    return numbers


def build_context(result: RetrievalResult, top_n: int = CONTEXT_TOP_N) -> str:
    """Numbered source blocks with FULL chunk text, for the LLM context. The
    number is the 1-based position of the chunk's source in `build_sources`:
    the reader's source list is deduplicated and numbered by position, so
    numbering chunks instead would make inline citations point at nothing or
    the wrong source. Chunks sharing a source share a number and all keep
    their text."""
    blocks: list[str] = []
    numbers = _source_numbers(result, top_n)
    # strict=False is the intent, not an oversight: context_texts() returns only
    # the first `top_n` chunks' text, so the zip truncates result.chunks to the
    # context window on purpose.
    for c, text, n in zip(
        result.chunks, context_texts(result, top_n), numbers, strict=False,
    ):
        label = c.entity_name or c.section or c.chapter or c.content_type
        blocks.append(f"[{n}] ({label}): {text}")
    return "\n\n".join(blocks)


def assemble_context(
    result: RetrievalResult, *,
    attachment_context: str | None, attachment_label: str | None,
    top_n: int = CONTEXT_TOP_N,
) -> str:
    """The exact string sent to the LLM as "Sources:" — corpus chunks via
    `build_context`, plus an uploaded attachment (if any) appended as its own
    numbered source continuing the sequence of source numbers (swe1.6 / 08il):
    one past the deduplicated sources, which is where `cite_node` lists it
    for the reader. Extracted (D2, agent-forge-harness-b8o.1) from
    `generate_node`'s inline block so both the graph and the eval capture harness build the identical string the LLM
    actually saw — see `service/tests/test_generate_context_assembly.py` for
    the characterization tests proving this is behavior-preserving.

    The suggestions path deliberately does NOT call this — it uses its own
    narrower `build_context()` without the attachment block (see
    `service/graph.py::suggest_node`); do not unify the two."""
    context = build_context(result, top_n=top_n)
    if not attachment_context:
        return context
    capped = cap_text(attachment_context, ATTACHMENT_MAX_CHARS)
    label = attachment_label or "your attachment"
    n = len(build_sources(result, top_n)) + 1
    attachment_block = f"[{n}] (Attachment — {label}): {capped}"
    return f"{context}\n\n{attachment_block}" if context else attachment_block


# dnd-corpus-wikidot-expansion: CC BY-SA 3.0 requires attribution on any
# derivative use. Every other book_slug shows as its raw string (unchanged,
# pre-existing behavior) — only the wikidot corpus needs this special case.
_WIKIDOT_BOOK_SLUG = "wikidot-5e"
_WIKIDOT_ATTRIBUTION = "D&D 5e Wiki — dnd5e.wikidot.com (CC BY-SA 3.0)"


def _book_label(book_slug: str | None) -> str:
    if book_slug == _WIKIDOT_BOOK_SLUG:
        return _WIKIDOT_ATTRIBUTION
    return book_slug or "D&D 5e"


def build_sources(result: RetrievalResult, top_n: int = CONTEXT_TOP_N) -> list[Source]:
    """One Source per contributing chunk, deduped by (entity/section), snippet
    truncated for display."""
    seen: set[str] = set()
    sources: list[Source] = []
    for c in result.chunks[:top_n]:
        key = _source_key(c)
        if key in seen:
            continue
        seen.add(key)
        full = result.text_for(c).strip().replace("\n", " ")
        snippet = full[:SNIPPET_MAX] + ("…" if len(full) > SNIPPET_MAX else "")
        sources.append(Source(
            book=_book_label(result.book_for(c)),
            chapter=c.chapter, section=c.section, entity=c.entity_name,
            page=c.page_start, snippet=snippet,
        ))
    return sources


# Spell-usage suggestions (channel-chats CP-C). One extra LLM call in spell
# mode; the graph node degrades to no suggestions on any failure.
SUGGESTIONS_SYSTEM = (
    "You are a creative D&D 5e assistant. Given a spell's rules text, propose "
    "exactly three ways a character might use the spell: one practical "
    "(tactically effective), one roleplay (social or story flavor), and one "
    "wacky (unexpected, rule-bending fun). Respond with ONLY a JSON array of "
    'three objects, e.g. [{"style": "practical", "text": "..."}, '
    '{"style": "roleplay", "text": "..."}, {"style": "wacky", "text": "..."}]. '
    "No prose outside the JSON."
)

SUGGESTIONS_TEMPLATE = "Spell sources:\n{context}\n\nSpell question: {question}"

_CANONICAL_STYLES = (
    SuggestionStyle.practical, SuggestionStyle.roleplay, SuggestionStyle.wacky,
)


def parse_suggestions(text: str) -> list[Suggestion]:
    """Parse the suggestions JSON, tolerating a markdown code fence. Requires
    exactly one suggestion per canonical style; returns them in canonical
    order. Raises ValueError on anything else."""
    import json

    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`").strip()
        if raw.startswith("json"):
            raw = raw[len("json"):]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"suggestions are not valid JSON: {exc}") from exc
    if not isinstance(data, list):
        raise ValueError("suggestions JSON must be an array")
    by_style: dict[SuggestionStyle, Suggestion] = {}
    for item in data:
        s = Suggestion.model_validate(item)
        by_style[s.style] = s
    if set(by_style) != set(_CANONICAL_STYLES):
        raise ValueError(
            f"need exactly one suggestion per style, got {sorted(s.value for s in by_style)}"
        )
    return [by_style[style] for style in _CANONICAL_STYLES]


def generate_suggestions(
    question: str, context: str, *,
    model: str = DEFAULT_MODEL, client: LLMClient,
    config: Any | None = None, observer: AttemptObserver | None = None,
) -> list[Suggestion]:
    """One structured LLM call for the three spell-usage ideas. Raises on any
    LLM or parse failure — the caller (graph suggest node) degrades to None."""
    result = generate_result(
        [
            SystemMessage(content=SUGGESTIONS_SYSTEM),
            HumanMessage(content=SUGGESTIONS_TEMPLATE.format(context=context, question=question)),
        ],
        alias=model, client=client, config=config, observer=observer,
    )
    return parse_suggestions(result.text)


# Spell content structuring (z7fl.1 Checkpoint A). One extra LLM call in spell
# mode, extracting from the already-generated prose `answer` (not retrieved
# context) so the structured card can't state anything the user wasn't shown.
# Best-effort: the graph node degrades to no spell_content on any failure.
SPELL_CONTENT_SYSTEM = (
    "You extract structured spell data from a D&D 5e spell description. Using "
    "ONLY the facts present in the text below — do not add, infer, or alter "
    "anything not stated — respond with ONLY a JSON object matching this shape: "
    '{"name": "...", "level": 0, "school": "...", "casting_time": "...", '
    '"range": "...", "duration": "...", '
    '"components": {"v": true, "s": true, "m": "..."}, '
    '"description": "...", "higher_levels": "...", "classes": ["..."], '
    '"concentration": false, "ritual": false}. '
    '"name" and "description" are required; omit any other key you cannot '
    "fill from the text. No prose outside the JSON."
)

SPELL_CONTENT_TEMPLATE = "Spell description:\n{answer}"


def parse_spell_content(text: str) -> SpellContent:
    """Parse the spell-content JSON, tolerating a markdown code fence. Raises
    ValueError (non-JSON) or pydantic.ValidationError (wrong/missing shape,
    including a missing core-required field) on anything else — both are
    caught by the caller's degrade-to-None path."""
    import json

    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`").strip()
        if raw.startswith("json"):
            raw = raw[len("json"):]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"spell content is not valid JSON: {exc}") from exc
    return SpellContent.model_validate(data)


def generate_spell_content(
    answer: str, *,
    model: str = DEFAULT_MODEL, client: LLMClient,
    config: Any | None = None, observer: AttemptObserver | None = None,
) -> SpellContent:
    """One structured LLM call that extracts spell content from the already-
    generated prose `answer` (an extraction task, not independent
    regeneration — see module docstring). Raises on any LLM or parse failure;
    the caller (graph structure node) degrades to None.

    Routed through `generate_result` (yje.5.1.1) so the attempt is observed like
    every other provider call. `max_attempts=1` preserves today's exact "one
    call, no retry" behaviour — adding retries here would change cost and
    latency. `parse_spell_content` strips its input anyway, so handing it
    `GenerationResult.text` is behaviour-preserving."""
    result = generate_result(
        [
            SystemMessage(content=SPELL_CONTENT_SYSTEM),
            HumanMessage(content=SPELL_CONTENT_TEMPLATE.format(answer=answer)),
        ],
        alias=model, client=client, config=config, observer=observer, max_attempts=1,
    )
    return parse_spell_content(result.text)


# NPC/stat-block structuring (z7fl.1 Checkpoint B). GM/Sage only, and only
# when `_looks_like_statblock` matches the prose answer — a cost guard, since
# most GM/Sage turns are plain narrative and would otherwise pay for a
# redundant LLM call every time. Like spell content, extracts from the
# already-generated `answer`, not retrieved context — required for
# GM-invented creatures, whose stats exist only in the answer the model just
# wrote, never in the retrieved D&D corpus.
_STATBLOCK_TEXT_MARKERS = ("armor class", "hit points", "challenge rating")
_STATBLOCK_CR_RE = re.compile(r"\bcr\s+\d+(/\d+)?\b", re.IGNORECASE)
_STATBLOCK_ABILITY_RE = re.compile(r"\b(str|dex)\s", re.IGNORECASE)


def _looks_like_statblock(text: str) -> bool:
    """Require at least TWO stat-block markers before firing the structuring
    call. A single incidental mention (e.g. narrative prose saying a guard
    "has good armor" or a bridge "has 200 hit points of durability") must not
    trigger — the 2+ threshold is the cheap guard against that."""
    lowered = text.lower()
    hits = sum(1 for marker in _STATBLOCK_TEXT_MARKERS if marker in lowered)
    if _STATBLOCK_CR_RE.search(lowered):
        hits += 1
    if _STATBLOCK_ABILITY_RE.search(lowered):
        hits += 1
    return hits >= 2


STATBLOCK_SYSTEM = (
    "You extract a structured 5e NPC/monster stat block from the text below. "
    "Using ONLY the facts present in the text — do not add, infer, or invent "
    "any stat not stated — respond with ONLY a JSON object matching this "
    'shape: {"name": "...", "size": "...", "type": "...", "alignment": "...", '
    '"ac": 0, "ac_note": "...", "hp": 0, "hit_dice": "...", "speed": "...", '
    '"abilities": {"str": 0, "dex": 0, "con": 0, "int": 0, "wis": 0, "cha": 0}, '
    '"saving_throws": "...", "skills": "...", "damage_immunities": "...", '
    '"condition_immunities": "...", "senses": "...", "languages": "...", '
    '"cr": "...", "xp": 0, '
    '"traits": [{"name": "...", "text": "..."}], '
    '"actions": [{"name": "...", "text": "..."}], '
    '"bonus_actions": [{"name": "...", "text": "..."}], '
    '"reactions": [{"name": "...", "text": "..."}], '
    '"legendary_actions": [{"name": "...", "text": "..."}]}. '
    '"name", "ac", and "hp" are required; omit any other key you cannot fill '
    "from the text. No prose outside the JSON."
)

STATBLOCK_TEMPLATE = "Text:\n{answer}"


def parse_stat_block(text: str) -> StatBlockContent:
    """Parse the stat-block JSON, tolerating a markdown code fence. Raises
    ValueError (non-JSON) or pydantic.ValidationError (wrong/missing shape,
    including a missing core-required field) on anything else — both are
    caught by the caller's degrade-to-None path."""
    import json

    raw = text.strip()
    if raw.startswith("```"):
        raw = raw.strip("`").strip()
        if raw.startswith("json"):
            raw = raw[len("json"):]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"stat block is not valid JSON: {exc}") from exc
    return StatBlockContent.model_validate(data)


def generate_stat_block(
    answer: str, *,
    model: str = DEFAULT_MODEL, client: LLMClient,
    config: Any | None = None, observer: AttemptObserver | None = None,
) -> StatBlockContent:
    """One structured LLM call that extracts a stat block from the already-
    generated prose `answer`. Raises on any LLM or parse failure; the caller
    (graph structure node) degrades to None. Callers should gate this behind
    `_looks_like_statblock` — see structure_node in service/graph.py.

    Routed through `generate_result` with `max_attempts=1` for the same reasons
    as `generate_spell_content` above."""
    result = generate_result(
        [
            SystemMessage(content=STATBLOCK_SYSTEM),
            HumanMessage(content=STATBLOCK_TEMPLATE.format(answer=answer)),
        ],
        alias=model, client=client, config=config, observer=observer, max_attempts=1,
    )
    return parse_stat_block(result.text)


def assemble_generation_prompt(
    question: str, context: str, *, mode: str = "sage",
    preferences: ResponsePreferences | None = None,
    memory: MemoryEnvelope | None = None,
) -> list[BaseMessage]:
    """Build the exact messages sent to the answer model.

    Pure so callers can inspect what the model saw. With no memory (or an empty
    envelope) this returns the original two messages byte-for-byte; with memory
    it adds the untrusted-memory block between the policy-bearing system prompt
    and the unchanged grounded question, so the current question stays last and
    authoritative. Memory is never added to the persona when disabled.
    """
    system = PERSONA_PROMPTS.get(mode, PERSONA_PROMPTS["sage"]) + prompt_suffix(preferences)
    user_content = GROUNDED_TEMPLATE.format(context=context, question=question)
    if memory is None or not memory.recent_turns:
        return [SystemMessage(content=system), HumanMessage(content=user_content)]
    return [
        SystemMessage(content=system + MEMORY_POLICY),
        HumanMessage(content=render_memory_block(memory)),
        HumanMessage(content=user_content),
    ]


def generate_answer(
    question: str, context: str, *, mode: str = "sage",
    model: str = DEFAULT_MODEL, client: LLMClient,
    config: Any | None = None, observer: AttemptObserver | None = None,
    preferences: ResponsePreferences | None = None,
    memory: MemoryEnvelope | None = None,
) -> str:
    """Call gpt-4o-mini with a per-mode system prompt + grounded user message.

    `mode` selects the persona from PERSONA_PROMPTS (defaults to 'sage').
    `client` is required, here and in the three structured calls above: the
    ProviderClientFactory's client (a fake in tests), never one built here,
    which would skip the factory's timeouts, attempt deadline and retry
    settings (agent-forge-harness-7gf). The model receives the graph's
    RunnableConfig, which can include a Langfuse callback for a local synthetic eval.
    `memory` is optional recent-turn continuity context; when absent the
    prompt assembly is byte-identical to the stateless call.
    """
    # Defensive: callers reach here only past the grounding gate (non-empty
    # context). An empty context or question is a programming error, not input.
    if not context.strip() or not question.strip():
        raise ValueError("generate_answer requires non-empty question and context")
    messages = assemble_generation_prompt(
        question, context, mode=mode, preferences=preferences, memory=memory,
    )
    result = generate_result(
        messages,
        alias=model, client=client, config=config, observer=observer,
    )
    return result.text
