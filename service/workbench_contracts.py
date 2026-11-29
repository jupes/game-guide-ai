"""Workbench wire contract, v1 (1kg.1.2).

The request, response and event shapes the GM Workbench speaks. The decisions
behind them are in ``docs/adr/gm-workbench-interactions.md``; the conventions,
the forward-version rules and what is still to come are in
``docs/workbench-wire-contract.md``.

Three rules shape everything here:

* **The fixtures are the specification.** ``contracts/workbench/v1/*.json`` is
  validated by this module *and* by ``ui/src/gm/contracts.ts``, so the two cannot
  drift apart without a test failing.
* **The server fails closed.** Every model forbids undeclared fields, every enum
  is closed, and nothing is coerced between JSON types — a ``brief`` of ``42`` is
  an error, not the string ``"42"``. (Within JSON's one number type, ``1.0`` *is*
  the integer ``1``, on both sides, because JavaScript cannot tell them apart.)
  A client, by contrast, tolerates additive fields from a newer server; that
  asymmetry is recorded per example with ``applies_to``.
* **The registry facts below are not the registry.** They are the minimum the
  validators need (which tool lands as which kind, which may run without a
  brief). ``1kg.3.1`` owns the full catalogue and extends the shared
  ``registry.json`` that pins these.

A flat module rather than a subpackage: ``pyproject.toml`` lists packages
explicitly, so a subpackage would be silently dropped from the built image.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal, Self

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    SecretStr,
    SerializerFunctionWrapHandler,
    StrictBool,
    StrictStr,
    StringConstraints,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic_core import PydanticCustomError

from service.models import (
    ChatMode,
    RoutingInfo,
    Source,
    SpellContent,
    StatBlockContent,
    Suggestion,
    SuggestionsRoutingInfo,
)

CONTRACT_VERSION = 1

#: Decision RAIL-6. Counted in Unicode code points, after trimming — the Zod
#: side counts code points too, so an emoji costs one on both sides.
BRIEF_MAX_CHARS = 2000
#: Decision RAIL-8: a suggestion's prefilled brief.
SUGGESTION_BRIEF_MAX_CHARS = 200
PROSE_MAX_CHARS = 4000
MAX_SUGGESTIONS = 3
#: A ceiling on a stored prompt or answer, so a page has a bounded size. It sits
#: far above anything the pipeline produces; ``agent-forge-harness-764`` owns the
#: request-side bound on ``/chat``, which must not exceed it.
CHAT_TEXT_MAX_CHARS = 100_000
MAX_SOURCES = 50
TIMELINE_PAGE_MAX_ITEMS = 100

#: The card payloads' bounds (``1kg.4.3``), code points. ``ui/src/gm/contracts.ts``
#: holds the same numbers and the fixtures pin every one on both sides. Every
#: list's minimum is 1, so an empty card validates nowhere.
CARD_TITLE_MAX_CHARS = 200
LOOT_MAX_ITEMS = 20
LOOT_VALUE_MAX_CHARS = 60
LOOT_NOTE_MAX_CHARS = 500
LOOT_QUANTITY_MAX = 1_000_000
NAMES_MAX_ENTRIES = 20
NAME_MAX_CHARS = 80
NAME_NOTE_MAX_CHARS = 200
HOOKS_MAX_ENTRIES = 5
HOOK_TITLE_MAX_CHARS = 120
HOOK_TEXT_MAX_CHARS = 1000
RULES_ANSWER_MAX_CHARS = PROSE_MAX_CHARS
#: Equal to ``document_generation.CORPUS_MAX_PASSAGES``: a citation's ``n`` names
#: a passage the server handed the model (a test pins the two).
RULES_MAX_CITATIONS = 8
#: An inline citation marker in a rules answer. The pattern text is byte-identical
#: in ``contracts.ts``; ``re.ASCII`` makes ``\d`` mean 0-9 here, as it does in
#: JavaScript. One or two digits, so ``[1d6]`` and ``[DC 15]`` are not markers.
RULES_MARKER = re.compile(r"\[(\d{1,2})\]", re.ASCII)

#: Ceilings per field kind. ``1kg.5.3`` may set tighter caps per type, and
#: ``1kg.5.5`` a cap on the whole document; both are checked before provider
#: work, so a pasted book is not re-sent on every edit (RAIL-6).
TEXT_FIELD_MAX_CHARS = 200
PROSE_FIELD_MAX_CHARS = 20_000
LIST_FIELD_MAX_ITEMS = 100
LIST_ITEM_MAX_CHARS = 2000
#: An ``integer`` field holds a count, a score or a budget, never an id and never
#: a revision: a range a person could type, wide enough for an XP budget.
INTEGER_FIELD_MIN = -1_000_000
INTEGER_FIELD_MAX = 1_000_000
#: A 5e ability score. ``0`` is allowed because a creature can lack an ability
#: outright; the ceiling is well past anything the rules produce.
ABILITY_SCORE_MIN = 0
ABILITY_SCORE_MAX = 99
MAX_CHANGED_FIELDS = 64
#: Decision CANVAS-27 pages history by 20 and LIB-23 the library by 25; a page
#: may hold up to 50 so a server can choose a larger page without a new contract.
HISTORY_PAGE_MAX_ITEMS = 50
LIBRARY_PAGE_MAX_ITEMS = 50
#: Decision LIB-20.
SEARCH_MIN_CHARS = 2
SEARCH_MAX_CHARS = 100
#: JavaScript's largest safe integer: a write revision must survive ``JSON.parse``.
WRITE_REVISION_MAX = 2**53 - 1
VERSION_NUMBER_MAX = 1_000_000

# Field and collection ceilings checked against the shared wire registry.
ERROR_MESSAGE_MAX_CHARS = 500
ERROR_FIELD_MAX_CHARS = 64
ERROR_RETRY_AFTER_MAX_S = 86_400
ERROR_IN_FLIGHT_MAX_ITEMS = 8
SUGGESTION_LABEL_MAX_CHARS = 60
DOCUMENT_LINK_TITLE_MAX_CHARS = 200
ALT_MAX_CHARS = 300
ASSET_REF_MAX_SIDE = 20_000
INVOCATION_ATTEMPT_MAX = 100
DOCUMENT_TYPE_VERSION_MAX = 1000
BIBLIOGRAPHIC_PAGE_MAX = 2_147_483_647
TABLE_PLAYING_HANDLES_MAX = 2
GM_PRESENCE_ALIAS_MAX_CHARS = 60
GM_PRESENCE_COUNT_MAX = 1000
GM_SNAPSHOT_MAX_FRAMES = 200
TABLE_SNAPSHOT_MAX_FRAMES = 50
TABLE_EVENT_MAX_SLOTS = 2


# ── Identifiers ──────────────────────────────────────────────────────────────

#: Opaque, URL-fragment-safe and log-safe. Conversation ids are UUIDs today and
#: fit; nothing on the wire may carry meaning in an id.
OpaqueId = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9_-]{1,64}$")]
#: Client-minted, and the idempotency key of an invocation (RAIL-18), so it has
#: a floor: sixteen characters keeps accidental collisions out of reach.
InvocationId = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9_-]{16,64}$")]
#: One grammar for every timestamp (CANVAS-27): seconds, at most microseconds,
#: and ``Z`` or a ``+HH:MM`` offset. The Zod side carries the same pattern.
_ISO_TIMESTAMP = re.compile(
    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?(Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)"
)


def _iso_text_or_datetime(value: object) -> object:
    """No coercion. Left alone, Pydantic reads ``1758050000`` as a moment and
    accepts a space for the ``T``; Zod accepts neither."""
    if isinstance(value, datetime) or (isinstance(value, str) and _ISO_TIMESTAMP.fullmatch(value)):
        return value
    raise ValueError("a timestamp is ISO 8601 text with seconds and an offset")


Timestamp = Annotated[AwareDatetime, BeforeValidator(_iso_text_or_datetime)]


def _an_integer(value: object) -> object:
    """An integer is any JSON number with an integral value: ``1.0`` is ``1``,
    as it is in JavaScript, which cannot tell the two apart. Nothing else is —
    not ``true`` (to Python ``True == 1``, so a bare ``Literal[1]`` would take
    it; Zod does not) and not ``"1"``."""
    if isinstance(value, bool):
        raise ValueError("must be an integer")
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if not isinstance(value, int):
        raise ValueError("must be an integer")
    return value


WireInt = Annotated[int, BeforeValidator(_an_integer)]
SchemaVersion = Annotated[Literal[1], BeforeValidator(_an_integer)]


def _well_formed(value: str) -> str:
    """JSON allows the escape of a lone surrogate; UTF-8 does not, so neither
    does anything that stores or answers. Refused here, it is a 422, not a 500."""
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("must be well-formed Unicode text") from None
    return value


#: A bounded string refuses a lone surrogate by itself (Pydantic decodes it to
#: count). The three fields bounded only after trimming need the refusal added.
WireText = Annotated[StrictStr, AfterValidator(_well_formed)]

#: What ``String.prototype.trim`` removes, by code point: ASCII whitespace, the
#: Unicode space separators, the line and paragraph separators and the byte
#: order mark. ``str.strip`` differs at the edges — it also takes NEL and the
#: ASCII separators, and leaves the mark — so both sides trim exactly this set.
_TRIMMED = "".join(
    chr(code)
    for code in (
        *range(0x09, 0x0E),
        0x20,
        0xA0,
        0x1680,
        *range(0x2000, 0x200B),
        0x2028,
        0x2029,
        0x202F,
        0x205F,
        0x3000,
        0xFEFF,
    )
)


def trim(value: str) -> str:
    """Trim as the client does, so the two never disagree about emptiness or length."""
    return value.strip(_TRIMMED)


#: The code points stored text refuses, as inclusive ranges, each with the class
#: a refusal names. Written as numbers so that no invisible character ever sits
#: in this file. ``REFUSED_TEXT_CODE_POINTS`` in ``ui/src/gm/contracts.ts`` is the
#: same table, and both suites pin it to one literal list.
_REFUSED_TEXT_RANGES: tuple[tuple[int, int, str], ...] = (
    (0x0000, 0x0008, "a control character"),
    (0x000B, 0x000C, "a control character"),
    (0x000E, 0x001F, "a control character"),
    (0x007F, 0x009F, "a control character"),
    (0x061C, 0x061C, "a bidirectional control character"),
    (0x200E, 0x200F, "a bidirectional control character"),
    (0x202A, 0x202E, "a bidirectional control character"),
    (0x2066, 0x2069, "a bidirectional control character"),
    (0xFEFF, 0xFEFF, "a byte order mark"),
)
_REFUSED_TEXT_CLASS: dict[int, str] = {
    code: what for low, high, what in _REFUSED_TEXT_RANGES for code in range(low, high + 1)
}
#: Lead ruling of 2026-09-21 on bead ``1kg.5.7.2``: what stored text refuses —
#: NUL and the other C0 and C1 controls, DEL, the whole Bidi_Control set and the
#: byte order mark. The refused set is the set that changes what a reader **sees**
#: relative to what is stored. Tab is allowed; line feed and carriage return are
#: allowed wherever a line break already is (``_one_line`` still refuses them in
#: a one-line value); U+200C, U+200D and U+FE0F are allowed, because real names
#: and emoji sequences need them.
REFUSED_TEXT_CODE_POINTS: frozenset[int] = frozenset(_REFUSED_TEXT_CLASS)


def check_plain_text(value: str) -> str:
    """Refuse text holding any code point in :data:`REFUSED_TEXT_CODE_POINTS`.

    Why it exists: PostgreSQL's ``text`` and ``jsonb`` refuse U+0000, so an
    unrefused NUL is a failure to **store** — a 500 — rather than an answer the GM
    can act on; and a bidirectional override makes displayed text differ from its
    logical order, a spoofing vector in names a GM trusts. Refused here, the raised
    ``ValueError`` names the class and never the value (X-7). For a document field
    (validated through :func:`check_fields`) that message is folded into a
    model-level error with no field location, so the 422 body a client receives is
    the fixed, generic envelope every :func:`check_fields` refusal answers with —
    ``field`` is ``None`` and ``message`` never names the class or the field; both
    reach only a log line (:func:`redacted_errors`) and the client's own
    pre-flight check.

    The one shared helper for this rule. It is applied to the document field
    kinds and to the reveal family's projection text (``1kg.5.7.2``), and — bead
    ``5mj`` — to every other stored text: a brief, an edit instruction, a search,
    alt text, a cue's title and a version's summary here, ``/chat``'s prompt in
    its route (``service/app.py``), and, through :func:`check_stored_text`, a participant's
    alias (``participant_store.check_alias``, bead ``ysj``) and a summary a store
    is handed. Folding characters out of a comparison key is ``ysj``'s
    ``alias_key``, not this function's — this one only accepts or refuses. It
    never changes ``value``, and a lone surrogate stays the well-formedness
    checks' to refuse.
    """
    for character in value:
        what = _REFUSED_TEXT_CLASS.get(ord(character))
        if what is not None:
            raise ValueError(f"must not contain {what}")
    return value


def check_stored_text(value: str) -> str:
    """:func:`check_plain_text` for a value no contract type has read — a store's
    own argument, such as a participant's alias or a version's summary (bead
    ``5mj``). A bare ``str`` may still hold a lone surrogate, which UTF-8, and so
    PostgreSQL, cannot carry; a bounded contract string refuses one by itself,
    and this refuses it here with the wire's own sentence. The same rule, applied
    where the contract's types are not — never a second opinion about it.
    """
    return check_plain_text(_well_formed(value))

#: Opaque to clients and base64url, because a cursor may ride in a query string.
#: Search text may not (X-7), which is why a cursor never encodes any.
Cursor = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9_-]{1,512}$")]
#: Client-minted idempotency key of a mutation that has no invocation: creating
#: a document today, reveal and audio commands later (AUDIO-24).
CommandId = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9_-]{16,64}$")]
#: Decision CANVAS-19: a field is a top-level key of a document type's data — one
#: flat, snake_case namespace. It is the unit of concurrency, of change lists, of
#: an edit's field scope and of a reveal mask. There are no paths into a field.
FieldKey = Annotated[str, StringConstraints(strict=True, pattern=r"^[a-z][a-z0-9_]{0,39}$")]
#: Decision CANVAS-34: the concurrency token. It counts committed writes and is
#: never a history version.
WriteRevision = Annotated[WireInt, Field(ge=1, le=WRITE_REVISION_MAX)]
#: For people, and for pinning a reveal to a sealed version (REVEAL-8).
VersionNumber = Annotated[WireInt, Field(ge=1, le=VERSION_NUMBER_MAX)]


# ── Closed vocabularies ──────────────────────────────────────────────────────


class ToolId(str, Enum):
    NPC = "npc"
    MONSTER = "monster"
    LOOT = "loot"
    NAMES = "names"
    RULES = "rules"
    PORTRAIT = "portrait"
    ENCOUNTER = "encounter"
    HOOKS = "hooks"
    RECAP = "recap"
    MAP = "map"


class ResultKind(str, Enum):
    CARD = "card"
    DOCUMENT = "document"
    MEDIA = "media"


class CardKind(str, Enum):
    """Card payloads are a closed union, one kind per card tool (``1kg.4.3``).
    ``monster`` reuses the ``/chat`` stat block; the other four are this
    contract's own shapes."""

    STAT_BLOCK = "stat_block"
    LOOT = "loot"
    NAMES = "names"
    RULES = "rules"
    HOOKS = "hooks"


class DocumentTypeId(str, Enum):
    NPC = "npc"
    STATBLOCK = "statblock"
    HANDOUT = "handout"
    SESSION_NOTES = "session-notes"
    QUEST_LOG = "quest-log"
    CHARACTER_SHEET = "character-sheet"
    LORE = "lore"
    ENCOUNTER = "encounter"


class LibraryCategory(str, Enum):
    NPCS = "npcs"
    BESTIARY = "bestiary"
    DOCUMENTS = "documents"
    SESSION_LOG = "session-log"
    CUES = "cues"


class BriefPolicy(str, Enum):
    REQUIRED = "required"
    OPTIONAL = "optional"


class InvocationStatus(str, Enum):
    """``unknown`` is deliberately absent: it is a client-only state (RAIL-21)."""

    WORKING = "working"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


class FieldKind(str, Enum):
    """What a document field holds. A kind is a registry fact and never appears
    on the wire: values are bare JSON, and the type's definition says what each
    key must be. ``1kg.5.3`` adds kinds (integers, ability scores, entry lists)
    as it defines the types that need them; that is not a version bump, because
    a client strips a key it does not know."""

    TEXT = "text"
    PROSE = "prose"
    TEXT_LIST = "text_list"
    ASSET = "asset"
    INTEGER = "integer"
    ABILITIES = "abilities"
    ENTRY_LIST = "entry_list"


class Author(str, Enum):
    """Decision AUD-1: one GM per campaign, and players cannot write."""

    GM = "gm"
    ASSISTANT = "assistant"


class EditAction(str, Enum):
    """The ``SelectionBar``'s complete requests (CANVAS-23)."""

    REWRITE = "rewrite"
    SHORTER = "shorter"
    DARKER = "darker"


class LibrarySort(str, Enum):
    """Decision LIB-22. Each has a stable total order, the id breaking ties."""

    RECENT = "recent"
    NAME = "name"


class EntryKind(str, Enum):
    """Timeline entry kinds. A client can show a placeholder for an unknown kind."""

    CHAT = "chat"
    TOOL = "tool"
    EDIT = "edit"
    SESSION_DIVIDER = "session_divider"
    ATTACHED_CUE = "attached_cue"
    ATTACHED_IMAGE = "attached_image"
    OPAQUE = "opaque"


class SessionBoundary(str, Enum):
    START = "start"
    END = "end"


class OpaqueReason(str, Enum):
    """Closed and free of stored text, so a reason is safe as a metric label."""

    NEWER_VERSION = "newer_version"
    UNREADABLE = "unreadable"


class ErrorCode(str, Enum):
    """Closed, lower-case and free of user text, so a code is always safe as a
    metric label (plan invariant 10). Clients treat an unknown code as generic."""

    VALIDATION_FAILED = "validation_failed"
    UNSUPPORTED_SCHEMA_VERSION = "unsupported_schema_version"
    BRIEF_REQUIRED = "brief_required"
    BRIEF_TOO_LONG = "brief_too_long"
    UNKNOWN_TOOL = "unknown_tool"
    TOOL_DISABLED = "tool_disabled"
    CAMPAIGN_REQUIRED = "campaign_required"
    NOTHING_TO_RECAP = "nothing_to_recap"
    NOT_FOUND = "not_found"
    FORBIDDEN = "forbidden"
    CONFLICT = "conflict"
    CAP_REACHED = "cap_reached"
    THROTTLED_USER = "throttled_user"
    THROTTLED_DAILY = "throttled_daily"
    PROVIDER_FAILED = "provider_failed"
    PROVIDER_TIMEOUT = "provider_timeout"
    ATTEMPT_EXPIRED = "attempt_expired"
    BACKEND_UNAVAILABLE = "backend_unavailable"
    #: A link to a campaign for a conversation that is already in one (1kg.2.4).
    #: A new code rather than ``conflict`` with a widened meaning: a new code is
    #: no version bump, a changed meaning is one.
    ALREADY_LINKED = "already_linked"
    # An edit has a separate capability from Workbench tools.
    EDIT_DISABLED = "edit_disabled"
    #: Campaigns and seats (1kg.2.2). Each 409 is reachable only by the
    #: campaign's owner, after ownership was shown (SEC-3); none names a value.
    ALIAS_TAKEN = "alias_taken"
    SEAT_NOT_OPEN = "seat_not_open"
    SEAT_NOT_ACCEPTED = "seat_not_accepted"
    SEAT_CAP_REACHED = "seat_cap_reached"
    CAMPAIGN_ARCHIVED = "campaign_archived"
    #: A Remove or a document delete whose password did not check out (SEC-40).
    #: A 403, never a 401: the client signs out on any 401.
    REAUTH_FAILED = "reauth_failed"
    #: A stored document this build cannot read or write over (1kg.5.2): an
    #: unknown stored type, a stored type version this build does not write,
    #: stored data that is not an object or fails the tolerant read, or — for a
    #: write that merges over it — a stored key or sub-key this build does not
    #: declare. Reachable only by the document's owner; fail closed, not retryable.
    DOCUMENT_UNSUPPORTED = "document_unsupported"
    #: A delete of a document that is not archived (1kg.5.2, LIB-18: delete is
    #: offered only from the Archived filter). Refused before anything narrows;
    #: reachable only by the document's owner; not retryable.
    DOCUMENT_NOT_ARCHIVED = "document_not_archived"
    #: The table-session family (1kg.2.3). ``inactive`` is SEC-46's one table
    #: answer — a 404 for every signed-in caller not entitled, whatever the
    #: reason; ``cross_site`` is SEC-45's Fetch Metadata refusal, a 403 that
    #: depends on nothing but those headers; ``screen_limit`` is SEC-48's
    #: per-session bound on screens; ``live_elsewhere`` is a Start while the
    #: GM's table is live in another campaign (REVEAL-2): the client ends that
    #: one first, and Start never ends it on its own.
    INACTIVE = "inactive"
    CROSS_SITE = "cross_site"
    SCREEN_LIMIT = "screen_limit"
    LIVE_ELSEWHERE = "live_elsewhere"
    #: Named groups (btb). Each 409 is reachable only by the campaign's owner,
    #: after ownership was shown (SEC-3); neither names a value (SEC-20).
    #: ``group_name_taken``: another live group of the campaign has that name,
    #: up to case. ``group_cap_reached``: the campaign's 51st live group.
    GROUP_NAME_TAKEN = "group_name_taken"
    GROUP_CAP_REACHED = "group_cap_reached"
    #: The rules tool's corpus did not ground the brief (``1kg.4.3`` I-7). Final:
    #: the GM edits the brief. Seen on a stored invocation only, never as a
    #: response status, like ``attempt_expired``.
    NOT_IN_SOURCES = "not_in_sources"
    #: A character-sheet link that would give a sheet a second seat or a seat a
    #: second sheet (q156, AUD-15, AUD-13): never a re-point — unlink first. The
    #: policy oracle's ``link_taken``. Reachable only by the campaign's owner;
    #: names neither id. Not ``already_linked``, which is a conversation's
    #: campaign link.
    LINK_TAKEN = "link_taken"
    #: The account's campaign count or stored document bytes is at its limit
    #: (agent-forge-harness-531x, PR-B): ``409``, not retryable, message fixed
    #: and number-free. A new code rather than widening ``cap_reached``, whose
    #: documented meaning is X-5's retryable in-flight cap and which
    #: ``ui/src/gm/pendingWork.ts`` already reads that way — changing what it
    #: means would need a version bump; a new code does not.
    ACCOUNT_LIMIT_REACHED = "account_limit_reached"


# ── Registry facts the validators need (pinned by registry.json) ─────────────

TOOL_RESULT_KIND: dict[ToolId, ResultKind] = {
    ToolId.NPC: ResultKind.DOCUMENT,
    ToolId.MONSTER: ResultKind.CARD,
    ToolId.LOOT: ResultKind.CARD,
    ToolId.NAMES: ResultKind.CARD,
    ToolId.RULES: ResultKind.CARD,
    ToolId.PORTRAIT: ResultKind.MEDIA,
    ToolId.ENCOUNTER: ResultKind.DOCUMENT,
    ToolId.HOOKS: ResultKind.CARD,
    ToolId.RECAP: ResultKind.DOCUMENT,
    ToolId.MAP: ResultKind.MEDIA,
}

#: Decision RAIL-5: only ``recap`` may run without a brief in v1.
TOOL_BRIEF_POLICY: dict[ToolId, BriefPolicy] = {
    tool: (BriefPolicy.OPTIONAL if tool is ToolId.RECAP else BriefPolicy.REQUIRED) for tool in ToolId
}

TOOL_CREATES_DOC_TYPE: dict[ToolId, DocumentTypeId] = {
    ToolId.NPC: DocumentTypeId.NPC,
    ToolId.ENCOUNTER: DocumentTypeId.ENCOUNTER,
    ToolId.RECAP: DocumentTypeId.SESSION_NOTES,
}

TOOL_CARD_KIND: dict[ToolId, CardKind] = {
    ToolId.MONSTER: CardKind.STAT_BLOCK,
    ToolId.LOOT: CardKind.LOOT,
    ToolId.NAMES: CardKind.NAMES,
    ToolId.RULES: CardKind.RULES,
    ToolId.HOOKS: CardKind.HOOKS,
}

#: Decision LIB-1 to LIB-6: membership is a registry fact, not a free field.
DOC_TYPE_LIBRARY_CATEGORY: dict[DocumentTypeId, LibraryCategory] = {
    DocumentTypeId.NPC: LibraryCategory.NPCS,
    DocumentTypeId.STATBLOCK: LibraryCategory.BESTIARY,
    DocumentTypeId.HANDOUT: LibraryCategory.DOCUMENTS,
    DocumentTypeId.SESSION_NOTES: LibraryCategory.SESSION_LOG,
    DocumentTypeId.QUEST_LOG: LibraryCategory.DOCUMENTS,
    DocumentTypeId.CHARACTER_SHEET: LibraryCategory.DOCUMENTS,
    DocumentTypeId.LORE: LibraryCategory.DOCUMENTS,
    DocumentTypeId.ENCOUNTER: LibraryCategory.DOCUMENTS,
}

#: Every document type has these. ``name`` is the document's title everywhere
#: and the one field that cannot be empty (LIB-12).
COMMON_FIELDS: dict[str, FieldKind] = {
    "name": FieldKind.TEXT,
    "qualifier": FieldKind.TEXT,
    "tags": FieldKind.TEXT_LIST,
}

#: A type's own fields, all eight declared (``1kg.5.3``), in the handoff's keys
#: transliterated to snake_case. A key this does not name fails closed, the same
#: posture as card kinds. Nothing *here* says who may see a field: the per-field
#: rule in ``workbench_registry.py`` does, following ED-5, and the mask that acts
#: on it is ``agent-forge-harness-1kg.1.6``'s.
DOC_TYPE_FIELDS: dict[DocumentTypeId, dict[str, FieldKind]] = {
    DocumentTypeId.NPC: {
        "portrait": FieldKind.ASSET,
        "voice": FieldKind.TEXT,
        "tell": FieldKind.TEXT,
        "attitude": FieldKind.TEXT,
        "wants": FieldKind.PROSE,
        "leverage": FieldKind.PROSE,
        "if_attacked": FieldKind.PROSE,
        "notes": FieldKind.PROSE,
        "true_identity": FieldKind.PROSE,
    },
    DocumentTypeId.STATBLOCK: {
        "ac": FieldKind.INTEGER,
        "ac_note": FieldKind.TEXT,
        "hp": FieldKind.INTEGER,
        "hit_dice": FieldKind.TEXT,
        "speed": FieldKind.TEXT,
        "size": FieldKind.TEXT,
        "creature_type": FieldKind.TEXT,
        "alignment": FieldKind.TEXT,
        "abilities": FieldKind.ABILITIES,
        "saving_throws": FieldKind.TEXT,
        "skills": FieldKind.TEXT,
        "damage_immunities": FieldKind.TEXT,
        "condition_immunities": FieldKind.TEXT,
        "senses": FieldKind.TEXT,
        "languages": FieldKind.TEXT,
        "challenge_rating": FieldKind.TEXT,
        "xp": FieldKind.INTEGER,
        "traits": FieldKind.ENTRY_LIST,
        "actions": FieldKind.ENTRY_LIST,
        "bonus_actions": FieldKind.ENTRY_LIST,
        "reactions": FieldKind.ENTRY_LIST,
        "legendary_actions": FieldKind.ENTRY_LIST,
    },
    DocumentTypeId.HANDOUT: {
        "portrait": FieldKind.ASSET,
        "body": FieldKind.PROSE,
    },
    DocumentTypeId.SESSION_NOTES: {
        "session": FieldKind.INTEGER,
        "date": FieldKind.TEXT,
        "present": FieldKind.TEXT_LIST,
        "recap": FieldKind.PROSE,
        "beats": FieldKind.TEXT_LIST,
        "loose_threads": FieldKind.TEXT_LIST,
    },
    DocumentTypeId.QUEST_LOG: {
        "open_threads": FieldKind.ENTRY_LIST,
        "cold_threads": FieldKind.ENTRY_LIST,
        "resolved_threads": FieldKind.ENTRY_LIST,
    },
    DocumentTypeId.CHARACTER_SHEET: {
        "portrait": FieldKind.ASSET,
        "ac": FieldKind.INTEGER,
        "hp": FieldKind.INTEGER,
        "speed": FieldKind.TEXT,
        "abilities": FieldKind.ABILITIES,
        "features": FieldKind.ENTRY_LIST,
        "equipment": FieldKind.TEXT_LIST,
        "notes": FieldKind.PROSE,
    },
    DocumentTypeId.LORE: {
        "region": FieldKind.TEXT,
        "era": FieldKind.TEXT,
        "status": FieldKind.TEXT,
        "summary": FieldKind.PROSE,
        "history": FieldKind.PROSE,
        "rumours": FieldKind.TEXT_LIST,
    },
    DocumentTypeId.ENCOUNTER: {
        "difficulty": FieldKind.TEXT,
        "xp_budget": FieldKind.INTEGER,
        "party_level": FieldKind.INTEGER,
        "setup": FieldKind.PROSE,
        "combatants": FieldKind.ENTRY_LIST,
        "terrain": FieldKind.PROSE,
        "outcome": FieldKind.PROSE,
    },
}

#: The revision of each type's field definitions. A stored document says which
#: one its data conforms to; ``1kg.5.3`` bumps a type's and supplies the adapter.
DOC_TYPE_VERSION: dict[DocumentTypeId, int] = {doc_type: 1 for doc_type in DocumentTypeId}

#: Decision LIB-12: *"A stat block first asks for its name, AC and HP in a small
#: dialog, because a stat block without them is not valid; nothing is stored
#: until they are given."* The keys a **write** of each type must carry, present
#: and not empty — the type's own and the common ones together, which is why
#: ``name`` appears on all eight (it is a common field rule).
#:
#: The registry (``workbench_registry.py``) is where the flag is *declared*, per
#: field. This module cannot import it — the import runs the other way — so the
#: set the validator reads is here, and
#: ``test_workbench_contracts.py::test_the_required_fields_are_the_registrys``
#: pins it to ``registry.json`` for every type. Two independent definitions of
#: one safety fact is the defect that pinning exists to prevent.
#:
#: The character sheet's own ``ac`` and ``hp`` are deliberately **not** here: the
#: record speaks of stat blocks, and a player character in progress is a
#: legitimate state — you name a character before you know its hit points.
REQUIRED_FIELDS: dict[DocumentTypeId, frozenset[str]] = {
    DocumentTypeId.NPC: frozenset({"name"}),
    DocumentTypeId.STATBLOCK: frozenset({"name", "ac", "hp"}),
    DocumentTypeId.HANDOUT: frozenset({"name"}),
    DocumentTypeId.SESSION_NOTES: frozenset({"name"}),
    DocumentTypeId.QUEST_LOG: frozenset({"name"}),
    DocumentTypeId.CHARACTER_SHEET: frozenset({"name"}),
    DocumentTypeId.LORE: frozenset({"name"}),
    DocumentTypeId.ENCOUNTER: frozenset({"name"}),
}

#: What one **use** of an ``integer`` field narrows its kind to. An armour class
#: is not negative, and there is no session 0 or party level 0; the kind's own
#: range stays what it is, and a field may narrow it. Pinned to ``registry.json``
#: the same way :data:`REQUIRED_FIELDS` is.
#:
#: ``statblock.xp`` is absent on purpose. It is the one declared ``integer``
#: field left at the kind's full range, which is what keeps
#: :data:`INTEGER_FIELD_MIN` reachable through a declared field at all — and so
#: keeps the shared boundary fixtures that pin the floor honest.
INTEGER_FIELD_BOUNDS: dict[DocumentTypeId, dict[str, tuple[int, int]]] = {
    DocumentTypeId.NPC: {},
    DocumentTypeId.STATBLOCK: {"ac": (0, INTEGER_FIELD_MAX), "hp": (0, INTEGER_FIELD_MAX)},
    DocumentTypeId.HANDOUT: {},
    DocumentTypeId.SESSION_NOTES: {"session": (1, INTEGER_FIELD_MAX)},
    DocumentTypeId.QUEST_LOG: {},
    DocumentTypeId.CHARACTER_SHEET: {"ac": (0, INTEGER_FIELD_MAX), "hp": (0, INTEGER_FIELD_MAX)},
    DocumentTypeId.LORE: {},
    DocumentTypeId.ENCOUNTER: {"xp_budget": (0, INTEGER_FIELD_MAX), "party_level": (1, INTEGER_FIELD_MAX)},
}


# ── Models ───────────────────────────────────────────────────────────────────


class _Contract(BaseModel):
    """Every Workbench payload forbids undeclared fields: a typo, a smuggled
    document body or a remote URL fails instead of riding along.

    Its errors hide their input: ``str(exc)`` says what was wrong, never what
    was sent (X-7). ``exc.errors()`` still carries ``input``; a log line takes
    :func:`redacted_errors` instead."""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


#: For an adapter of a union or an annotated type, which has no model config of
#: its own to hide the input with.
_HIDE_INPUT = ConfigDict(hide_input_in_errors=True)


class ConflictInfo(_Contract):
    """What moved, for a document write that lost a race (CANVAS-19, CANVAS-20).

    It names the fields and the revision to rebase on, and **never carries their
    text**: an error body is where logs and traces look (X-7). A client reads the
    latest values through the document endpoint, then offers Keep mine / Use latest.
    """

    write_revision: WriteRevision
    fields: Annotated[list[FieldKey], Field(min_length=1, max_length=MAX_CHANGED_FIELDS)]


class ErrorInfo(_Contract):
    code: ErrorCode
    #: Presentable as-is, and never echoes GM-private text back (X-7).
    message: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=ERROR_MESSAGE_MAX_CHARS)]
    retryable: StrictBool
    #: The request field at fault, for a validation failure.
    field: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=ERROR_FIELD_MAX_CHARS)] | None = None
    #: Only for ``throttled_user`` (RAIL-20): the daily cap has no window to wait out.
    retry_after_s: Annotated[WireInt, Field(ge=0, le=ERROR_RETRY_AFTER_MAX_S)] | None = None
    #: Only for ``cap_reached`` (X-5): what is holding the cap.
    in_flight: Annotated[list[InvocationId], Field(max_length=ERROR_IN_FLIGHT_MAX_ITEMS)] | None = None
    #: Only for ``conflict`` on a document write or an AI edit.
    conflict: ConflictInfo | None = None
    #: The mask keys at fault, for a 422 answering a reveal (``1kg.1.6``). **Keys
    #: only, never their text** (X-7): an error body is where logs and traces
    #: look, and the key shape makes prose unrepresentable. Additive, so it is
    #: no version bump; the field is declared where ``ConflictInfo`` already sets
    #: the precedent of naming fields and never their values.
    #:
    #: ``FieldKey`` rather than ``MaskKey``, which is defined further down with
    #: the reveal family: the envelope is declared before it. Nothing is lost —
    #: a request whose mask says ``all`` is refused by ``MaskKey`` before any
    #: key can be at fault, so ``keys`` never carries one.
    keys: Annotated[list[FieldKey], Field(min_length=1, max_length=MAX_CHANGED_FIELDS)] | None = None


class ErrorBody(_Contract):
    """The Workbench error envelope. It keeps FastAPI's ``detail`` key so that one
    client reader covers a legacy string, a 422 list and this object."""

    detail: ErrorInfo


#: Fixed sentences: a validation answer never interpolates anything it was sent.
_VALIDATION_MESSAGES: dict[ErrorCode, str] = {
    ErrorCode.VALIDATION_FAILED: "That request isn't valid.",
    ErrorCode.UNSUPPORTED_SCHEMA_VERSION: "This version of Aetheril is out of date. Reload to update.",
    ErrorCode.UNKNOWN_TOOL: "That tool doesn't exist.",
    ErrorCode.BRIEF_REQUIRED: "Describe what you want first.",
    ErrorCode.BRIEF_TOO_LONG: f"A brief can be at most {BRIEF_MAX_CHARS:,} characters.",
}
_SAFE_FIELD_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
#: The first element of a FastAPI ``loc``: which part of the request it came from.
_REQUEST_PARTS = frozenset({"body", "query", "path", "header", "cookie"})


def _location(error: Mapping[str, Any]) -> list[Any]:
    loc = list(error.get("loc", ()))
    return loc[1:] if loc and loc[0] in _REQUEST_PARTS else loc


def _is_a_version_error(error: Mapping[str, Any]) -> bool:
    """A well-formed version this server does not speak — the contract's, or a
    document type's field definitions'. A missing or malformed version is an
    ordinary validation failure: there is nothing to be out of date about."""
    kind = error.get("type")
    return (kind == "literal_error" and _location(error) == ["schema_version"]) or kind == "unsupported_type_version"


def _validation_code(error: Mapping[str, Any]) -> tuple[ErrorCode, str | None]:
    kind, loc = error.get("type"), _location(error)
    if kind == "brief_required":
        return ErrorCode.BRIEF_REQUIRED, "brief"
    if kind == "brief_too_long":
        return ErrorCode.BRIEF_TOO_LONG, "brief"
    if loc == ["tool_id"] and kind == "enum":
        return ErrorCode.UNKNOWN_TOOL, "tool_id"
    if kind == "unsupported_type_version":
        return ErrorCode.UNSUPPORTED_SCHEMA_VERSION, "type_version"
    if _is_a_version_error(error):
        return ErrorCode.UNSUPPORTED_SCHEMA_VERSION, "schema_version"
    # An undeclared key is the client's text, not a field name of ours: never echoed.
    named = kind != "extra_forbidden" and loc and isinstance(loc[0], str) and _SAFE_FIELD_NAME.fullmatch(loc[0])
    return ErrorCode.VALIDATION_FAILED, loc[0] if named else None


def validation_error_body(errors: Sequence[Mapping[str, Any]]) -> ErrorBody:
    """The Workbench answer to a request that failed validation (a 422).

    Every Workbench route must answer with this rather than FastAPI's default,
    which returns each error's ``input`` — the request itself, GM-private text
    included (X-7). Pass ``exc.errors()`` from a ``RequestValidationError`` or a
    ``ValidationError``; only ``type`` and ``loc`` are read, and nothing of the
    request is echoed.

    A stale client tends to fail in more than one place at once — the version it
    names and a key it sends — and Pydantic lists the errors in field order. A
    version error wins whatever its position, because the answer to it is *reload*.
    """
    code, field = ErrorCode.VALIDATION_FAILED, None
    first = next((error for error in errors if _is_a_version_error(error)), errors[0] if errors else None)
    if first is not None:
        code, field = _validation_code(first)
    return ErrorBody(detail=ErrorInfo(code=code, message=_VALIDATION_MESSAGES[code], retryable=False, field=field))


def redacted_errors(errors: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """A validation error list fit for a log line or a trace: ``type``, ``loc``
    and ``msg`` only.

    ``exc.errors()`` carries each error's ``input`` — the request — and
    ``str(exc)`` prints it: always for FastAPI's ``RequestValidationError``, and
    for a Pydantic error unless its model hides it, as every model here does.
    Neither is ever logged. The location of an undeclared key is that key, which
    is the client's text, so it is replaced as well.
    """
    out: list[dict[str, Any]] = []
    for error in errors:
        loc = list(error.get("loc", ()))
        if error.get("type") == "extra_forbidden" and loc:
            loc[-1] = "(undeclared)"
        out.append({"type": error.get("type"), "loc": loc, "msg": error.get("msg")})
    return out


class ToolInvocationRequest(_Contract):
    """Decisions RAIL-5 to RAIL-9. There is no free-form ``context``: the server
    assembles context from state it has authorised; a client sends ids only."""

    schema_version: SchemaVersion
    invocation_id: InvocationId
    tool_id: ToolId
    #: Always present; a brief-optional tool sends the empty string.
    brief: WireText
    campaign_id: OpaqueId
    conversation_id: OpaqueId
    #: The timeline entry a suggestion was armed from (RAIL-8).
    source_entry_id: OpaqueId | None = None

    @field_validator("brief")
    @classmethod
    def _trim(cls, value: str) -> str:
        # Stored trimmed, so the one rule reads what is stored (bead 5mj): a
        # mark the trim removes is never stored, and one inside is refused.
        return check_plain_text(trim(value))

    @model_validator(mode="after")
    def _brief_fits_its_tool(self) -> Self:
        # Typed errors, so that ``validation_error_body`` can answer with the
        # specific code without reading a message.
        if len(self.brief) > BRIEF_MAX_CHARS:
            raise PydanticCustomError(
                "brief_too_long", "a brief can be at most {max} characters", {"max": BRIEF_MAX_CHARS}
            )
        if not self.brief and TOOL_BRIEF_POLICY[self.tool_id] is BriefPolicy.REQUIRED:
            raise PydanticCustomError("brief_required", "this tool needs a brief")
        return self


class ToolSuggestion(_Contract):
    """Decision RAIL-8: a suggestion arms the composer; it never runs."""

    tool_id: ToolId
    label: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=SUGGESTION_LABEL_MAX_CHARS)]
    #: A Material Symbols Rounded ligature.
    icon: Annotated[str, StringConstraints(strict=True, pattern=r"^[a-z0-9_]{1,40}$")] | None = None
    brief: (
        Annotated[str, StringConstraints(strict=True, min_length=1, max_length=SUGGESTION_BRIEF_MAX_CHARS)] | None
    ) = None


class DocumentLink(_Contract):
    """What a document result carries: enough to link and title it, and nothing
    of its body (``1kg.4.4``: a response does not embed hidden data)."""

    document_id: OpaqueId
    type: DocumentTypeId
    title: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=DOCUMENT_LINK_TITLE_MAX_CHARS)]
    library_category: LibraryCategory

    @model_validator(mode="after")
    def _category_belongs_to_type(self) -> Self:
        expected = DOC_TYPE_LIBRARY_CATEGORY[self.type]
        if self.library_category is not expected:
            raise ValueError(f"{self.type.value} documents live in {expected.value}")
        return self


class AssetRef(_Contract):
    """No URL, ever (X-10): a client builds a same-origin URL from the id."""

    asset_id: OpaqueId
    #: Audio is a cue, never a media result.
    media_type: Literal["image"]
    alt: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=ALT_MAX_CHARS)]
    width: Annotated[WireInt, Field(ge=1, le=ASSET_REF_MAX_SIDE)] | None = None
    height: Annotated[WireInt, Field(ge=1, le=ASSET_REF_MAX_SIDE)] | None = None


class StatBlockCard(_Contract):
    card_kind: Literal["stat_block"]
    #: The existing /chat stat-block contract, reused rather than re-declared.
    stat_block: StatBlockContent


# ── The other card kinds (1kg.4.3) ───────────────────────────────────────────
#
# Plain text only: a card renders as text nodes, never as Markdown (X-10,
# SEC-33). A line is one line; a text may break lines. Both refuse the stored-text
# code points and a value that the contract's trim empties, and a refusal names
# the class, never the value (X-7).


def _card_line(value: str) -> str:
    _one_line(value)
    return _card_text(value)


def _card_text(value: str) -> str:
    check_plain_text(value)
    if not trim(value):
        raise ValueError("must not be blank")
    return value


def _bounded(max_chars: int) -> StringConstraints:
    return StringConstraints(strict=True, min_length=1, max_length=max_chars)


_CardTitle = Annotated[str, _bounded(CARD_TITLE_MAX_CHARS), AfterValidator(_card_line)]
_LootValue = Annotated[str, _bounded(LOOT_VALUE_MAX_CHARS), AfterValidator(_card_line)]
_LootNote = Annotated[str, _bounded(LOOT_NOTE_MAX_CHARS), AfterValidator(_card_text)]
_Name = Annotated[str, _bounded(NAME_MAX_CHARS), AfterValidator(_card_line)]
_NameNote = Annotated[str, _bounded(NAME_NOTE_MAX_CHARS), AfterValidator(_card_line)]
_HookTitle = Annotated[str, _bounded(HOOK_TITLE_MAX_CHARS), AfterValidator(_card_line)]
_HookText = Annotated[str, _bounded(HOOK_TEXT_MAX_CHARS), AfterValidator(_card_text)]
_RulesAnswer = Annotated[str, _bounded(RULES_ANSWER_MAX_CHARS), AfterValidator(_card_text)]


class LootItem(_Contract):
    name: _CardTitle
    quantity: Annotated[WireInt, Field(ge=1, le=LOOT_QUANTITY_MAX)] | None = None
    #: A price as the GM reads it, such as "25 gp".
    value: _LootValue | None = None
    note: _LootNote | None = None


class LootContent(_Contract):
    title: _CardTitle
    items: Annotated[list[LootItem], Field(min_length=1, max_length=LOOT_MAX_ITEMS)]


class LootCard(_Contract):
    card_kind: Literal["loot"]
    loot: LootContent


class NameEntry(_Contract):
    name: _Name
    note: _NameNote | None = None


class NamesContent(_Contract):
    title: _CardTitle
    entries: Annotated[list[NameEntry], Field(min_length=1, max_length=NAMES_MAX_ENTRIES)]


class NamesCard(_Contract):
    card_kind: Literal["names"]
    names: NamesContent


class HookEntry(_Contract):
    title: _HookTitle
    text: _HookText


class HooksContent(_Contract):
    title: _CardTitle
    entries: Annotated[list[HookEntry], Field(min_length=1, max_length=HOOKS_MAX_ENTRIES)]


class HooksCard(_Contract):
    card_kind: Literal["hooks"]
    hooks: HooksContent


class CitedSource(_Contract):
    """``service.models.Source``'s keys, read strictly (1kg.4.3). ``Source`` is an
    older contract's lax model: it coerces ``"12"`` to a page and defaults a missing
    key, where the client's ``SourceSchema`` refuses both. Reused under ``sources``
    that laxness is inherited and tolerated; a new shape is this contract's own,
    so it agrees with the client instead. The server fills it from a retrieved
    ``Source``; a test pins the two key sets equal."""

    book: StrictStr
    chapter: StrictStr | None
    section: StrictStr | None
    entity: StrictStr | None
    page: WireInt | None
    snippet: StrictStr


class RulesCitation(_Contract):
    #: The number of a passage the server retrieved and handed to the model; the
    #: model never supplies a source (I-5).
    n: Annotated[WireInt, Field(ge=1, le=RULES_MAX_CITATIONS)]
    source: CitedSource


class RulesContent(_Contract):
    title: _CardTitle
    answer: _RulesAnswer
    citations: Annotated[list[RulesCitation], Field(min_length=1, max_length=RULES_MAX_CITATIONS)]

    @model_validator(mode="after")
    def _citations_are_authoritative(self) -> Self:
        """``n`` strictly increases, and every inline ``[k]`` in the answer is some
        citation's ``n``, so a stored card never shows a marker that points nowhere."""
        numbers = [citation.n for citation in self.citations]
        if any(later <= earlier for earlier, later in zip(numbers, numbers[1:], strict=False)):
            raise ValueError("citation numbers must strictly increase")
        cited = set(numbers)
        if any(int(marker) not in cited for marker in RULES_MARKER.findall(self.answer)):
            raise ValueError("every citation marker in the answer must name a citation")
        return self


class RulesCard(_Contract):
    card_kind: Literal["rules"]
    rules: RulesContent


#: One kind per card tool; the discriminator fails closed on an unknown kind (X-8).
CardContent = Annotated[
    StatBlockCard | LootCard | NamesCard | RulesCard | HooksCard, Field(discriminator="card_kind")
]


class _ResultBase(_Contract):
    tool_id: ToolId
    #: The assistant's own sentence. Quoted rules text stays inside the card.
    prose: Annotated[str, StringConstraints(strict=True, max_length=PROSE_MAX_CHARS)]
    #: Always present; "none" is the empty list.
    suggestions: Annotated[list[ToolSuggestion], Field(max_length=MAX_SUGGESTIONS)]

    def _require_kind(self, kind: ResultKind) -> None:
        expected = TOOL_RESULT_KIND[self.tool_id]
        if expected is not kind:
            raise ValueError(f"{self.tool_id.value} results land as {expected.value}, not {kind.value}")


class CardResult(_ResultBase):
    result_kind: Literal["card"]
    card: CardContent

    @model_validator(mode="after")
    def _agrees_with_the_registry(self) -> Self:
        self._require_kind(ResultKind.CARD)
        expected = TOOL_CARD_KIND.get(self.tool_id)
        if expected is None or expected.value != self.card.card_kind:
            raise ValueError(f"{self.tool_id.value} has no {self.card.card_kind} card")
        return self


class DocumentResult(_ResultBase):
    result_kind: Literal["document"]
    document: DocumentLink

    @model_validator(mode="after")
    def _agrees_with_the_registry(self) -> Self:
        self._require_kind(ResultKind.DOCUMENT)
        expected = TOOL_CREATES_DOC_TYPE[self.tool_id]
        if self.document.type is not expected:
            raise ValueError(f"{self.tool_id.value} creates {expected.value} documents")
        return self


class MediaResult(_ResultBase):
    result_kind: Literal["media"]
    asset: AssetRef

    @model_validator(mode="after")
    def _agrees_with_the_registry(self) -> Self:
        self._require_kind(ResultKind.MEDIA)
        return self


#: "Size decides placement": the discriminator is the routing rule, and an
#: unknown kind fails closed (X-8).
ToolResult = Annotated[CardResult | DocumentResult | MediaResult, Field(discriminator="result_kind")]


_PAYLOAD_FOR_STATUS: dict[InvocationStatus, tuple[bool, bool]] = {
    InvocationStatus.WORKING: (False, False),
    InvocationStatus.DONE: (True, False),
    InvocationStatus.FAILED: (False, True),
    InvocationStatus.CANCELLED: (False, False),
}


def _require_matching_payload(status: InvocationStatus, result: object, error: object) -> None:
    """Only ``done`` carries a result and only ``failed`` an error — for a tool
    and for an edit alike — so a stale result can never sit under a working lane."""
    if (result is not None, error is not None) != _PAYLOAD_FOR_STATUS[status]:
        raise ValueError(f"a {status.value} invocation carries the wrong result/error pair")


class ToolInvocation(_Contract):
    """The status resource behind a lane (RAIL-15 to RAIL-27)."""

    schema_version: SchemaVersion
    invocation_id: InvocationId
    tool_id: ToolId
    status: InvocationStatus
    #: Counts from one; a retry of a failed attempt increments it (RAIL-18).
    attempt: Annotated[WireInt, Field(ge=1, le=INVOCATION_ATTEMPT_MAX)]
    #: With ``status: done`` this is "finished before it could be cancelled" (RAIL-23).
    cancel_requested: StrictBool
    created_at: Timestamp
    updated_at: Timestamp
    result: ToolResult | None
    error: ErrorInfo | None

    @model_validator(mode="after")
    def _status_and_payload_agree(self) -> Self:
        _require_matching_payload(self.status, self.result, self.error)
        if self.result is not None and self.result.tool_id is not self.tool_id:
            raise ValueError("the result belongs to another tool")
        return self


# ── Documents ────────────────────────────────────────────────────────────────
#
# A document's ``data`` is flat: one value per field key. Values are bare JSON;
# what each key must hold is the type's definition (``DOC_TYPE_FIELDS``). The
# server rejects a key the type does not declare. A client strips one instead,
# which is what lets a type gain fields without a version bump.

#: CR, LF, and the Unicode line and paragraph separators, by code point so that
#: no invisible character ever sits in this file.
_LINE_BREAKS = tuple(chr(code) for code in (0x0A, 0x0D, 0x2028, 0x2029))


def _one_line(value: str) -> str:
    """A function rather than a pattern, so that a validation message never has
    to quote an invisible separator."""
    if any(mark in value for mark in _LINE_BREAKS):
        raise ValueError("must be a single line")
    return value


_TextValue = Annotated[str, StringConstraints(strict=True, max_length=TEXT_FIELD_MAX_CHARS), AfterValidator(_one_line)]
_ProseValue = Annotated[str, StringConstraints(strict=True, max_length=PROSE_FIELD_MAX_CHARS)]
_ListItem = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=LIST_ITEM_MAX_CHARS)]
_TextListValue = Annotated[list[_ListItem], Field(max_length=LIST_FIELD_MAX_ITEMS)]
_IntegerValue = Annotated[WireInt, Field(ge=INTEGER_FIELD_MIN, le=INTEGER_FIELD_MAX)]
#: A document field's own text kinds: the shapes above, plus ``check_plain_text``.
#: New annotations rather than a change to the three above, which also carry a
#: library item's ``qualifier`` and ``tags`` — read back out of a document's own
#: fields, which these already refused on the way in. A version's ``summary`` is
#: stored text of its own and takes ``_FieldTextValue`` (bead ``5mj``).
_FieldTextValue = Annotated[_TextValue, AfterValidator(check_plain_text)]
_FieldProseValue = Annotated[_ProseValue, AfterValidator(check_plain_text)]
_FieldListItem = Annotated[_ListItem, AfterValidator(check_plain_text)]
_FieldTextListValue = Annotated[list[_FieldListItem], Field(max_length=LIST_FIELD_MAX_ITEMS)]

#: The six 5e ability scores, as a **mapping with a closed key set** rather than a
#: model: ``Abilities`` in ``models.py`` must spell ``int`` as ``int_`` with an
#: alias, and an alias is the kind of asymmetry the differential fuzz exists to
#: find. Any subset may be given; an unknown key is refused on both sides.
AbilityKey = Literal["str", "dex", "con", "int", "wis", "cha"]
#: Registry order, for a client that lays the block out.
ABILITY_KEYS: tuple[str, ...] = ("str", "dex", "con", "int", "wis", "cha")
_AbilityScore = Annotated[WireInt, Field(ge=ABILITY_SCORE_MIN, le=ABILITY_SCORE_MAX)]
#: One spelling of "no score" (requirement 7e): a score that is not known is a
#: key left **out**, never ``{"str": null}``. The whole block still clears to
#: ``None``, and ``{}`` is a block with no score in it yet.
_AbilitiesValue = dict[AbilityKey, _AbilityScore] | None


class _Entry(_Contract):
    """One named block of a stat block or a quest log — the name is rendered as a
    heading, the text is its body. Plain text on both (X-10)."""

    name: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=TEXT_FIELD_MAX_CHARS)]
    text: Annotated[
        str, StringConstraints(strict=True, max_length=LIST_ITEM_MAX_CHARS), AfterValidator(check_plain_text)
    ]

    @field_validator("name")
    @classmethod
    def _name_is_one_line(cls, value: str) -> str:
        """The name is what a renderer shows as its heading, so it cannot be
        blank — by the contract's own trim, exactly as a document's name."""
        _one_line(value)
        check_plain_text(value)
        if not trim(value):
            raise ValueError("an entry has a name, and it cannot be blank")
        return value


_EntryListValue = Annotated[list[_Entry], Field(max_length=LIST_FIELD_MAX_ITEMS)]

#: Text and prose clear to ``""``, a list to ``[]``, and an asset, an integer and
#: an ability block to ``None``.
_FIELD_VALUE: dict[FieldKind, TypeAdapter[Any]] = {
    FieldKind.TEXT: TypeAdapter(_FieldTextValue, config=_HIDE_INPUT),
    FieldKind.PROSE: TypeAdapter(_FieldProseValue, config=_HIDE_INPUT),
    FieldKind.TEXT_LIST: TypeAdapter(_FieldTextListValue, config=_HIDE_INPUT),
    FieldKind.ASSET: TypeAdapter(AssetRef | None, config=_HIDE_INPUT),
    FieldKind.INTEGER: TypeAdapter(_IntegerValue | None, config=_HIDE_INPUT),
    FieldKind.ABILITIES: TypeAdapter(_AbilitiesValue, config=_HIDE_INPUT),
    FieldKind.ENTRY_LIST: TypeAdapter(_EntryListValue, config=_HIDE_INPUT),
}


def _is_empty(kind: FieldKind, value: Any) -> bool:
    # justification: a document field value is bare JSON of whatever shape its
    # kind declares, which is how ``check_fields`` and ``_FIELD_VALUE`` already
    # spell it; the kind is what narrows it, one line down.
    """*Empty* per kind, defined once and the same on both sides — it is the
    other half of what ``required`` means. The kinds table of the wire contract
    is the same fact read the other way round: what a field clears **to**."""
    if kind in (FieldKind.TEXT, FieldKind.PROSE):
        return not trim(value)
    if kind in (FieldKind.TEXT_LIST, FieldKind.ENTRY_LIST):
        return not value
    # ``asset``, ``integer`` and ``abilities`` all clear to ``null``.
    return value is None


def is_empty_value(kind: FieldKind, value: Any) -> bool:
    # justification: the same bare JSON value :func:`_is_empty` takes.
    """The contract's one definition of *empty*, for a caller outside this
    module (``1kg.5.4``'s generated fields strip an empty optional value rather
    than store it). It delegates, so there is never a second definition. The
    caller hands it a value of the kind's own JSON type."""
    return _is_empty(kind, value)


def check_fields(
    doc_type: DocumentTypeId,
    type_version: int,
    fields: dict[str, Any],
    *,
    whole: bool,
    enforce_required: bool = True,
) -> dict[str, Any]:
    """Validate field values against a type's definition, failing closed.

    ``whole`` is a complete document, which must have a name; otherwise ``fields``
    is a patch, which may touch any subset. Messages name keys and kinds, never
    values: they can reach a response body (X-7).

    ``enforce_required`` is decision LIB-12 as a switch, and lead ruling 5.7#1
    scopes it: *"nothing is **stored** until they are given"* is about storing, so
    a **write** enforces :data:`REQUIRED_FIELDS` and a **read of something already
    stored** does not. Left alone it enforces, because a write is the common case
    and the document store (``1kg.5.1``) calls exactly ``whole=True``; the two
    response models and :func:`read_stored_fields` opt out explicitly. Making a
    response strict would instead show a GM the *"made by a newer version"*
    placeholder for their own stat block after a data defect — the mirror of the
    hazard :func:`read_stored_fields` exists to remove.

    The dedicated name check is **not** part of that switch. Every document has a
    name from the moment it exists, so it is checked on every path, read included.

    On a ``whole`` document every required key must be present and non-empty; on a
    patch, only a key the patch actually **sets** is checked, so a patch that does
    not mention a required field touches nothing and raises nothing.
    """
    if type_version != DOC_TYPE_VERSION[doc_type]:
        # Typed, so that ``validation_error_body`` answers "reload" (the client
        # is out of date) rather than "malformed".
        raise PydanticCustomError(
            "unsupported_type_version",
            "{type} field definitions are at version {version}",
            {"type": doc_type.value, "version": DOC_TYPE_VERSION[doc_type]},
        )
    declared = {**COMMON_FIELDS, **DOC_TYPE_FIELDS[doc_type]}
    bounds_of = INTEGER_FIELD_BOUNDS[doc_type]
    checked: dict[str, Any] = {}
    for key, value in fields.items():
        kind = declared.get(key)
        if kind is None:
            raise ValueError(f"{doc_type.value} documents do not declare that field")
        try:
            checked[key] = _FIELD_VALUE[kind].validate_python(value)
        except ValidationError as err:
            # ``from None``: a chained cause would put the value in the traceback.
            raise ValueError(f"{key} is not a valid {kind.value} field: {err.errors()[0]['msg']}") from None
        # After the kind's own range, never instead of it: the kind says what an
        # integer is at all, the field says what this use of one may mean.
        bounds = bounds_of.get(key)
        if bounds is not None and checked[key] is not None and not bounds[0] <= checked[key] <= bounds[1]:
            raise ValueError(
                f"{key} is not a valid integer field: a {doc_type.value} takes {bounds[0]} to {bounds[1]} here"
            )
    name = checked.get("name")
    if (whole and name is None) or (name is not None and not trim(name)):
        raise ValueError("a document has a name, and it cannot be blank")
    if enforce_required:
        for key in sorted(REQUIRED_FIELDS[doc_type]):
            if key not in checked:
                if whole:
                    raise ValueError(f"{doc_type.value} documents require {key}, and it cannot be empty")
                continue
            if _is_empty(declared[key], checked[key]):
                raise ValueError(f"{doc_type.value} documents require {key}, and it cannot be empty")
    return checked


def read_stored_fields(doc_type: DocumentTypeId, type_version: int, data: Mapping[str, Any]) -> dict[str, Any]:
    """Read a **stored** document the way a client reads a response: undeclared
    keys ignored, everything else validated exactly as :func:`check_fields` does.

    Called by ``1kg.5.1`` when it reads a stored row and by ``1kg.5.2`` when it
    serves one. Nothing else calls it: what the server **stores and emits stays
    strict**, so :class:`Document`, :class:`DocumentVersionSnapshot`,
    :class:`FieldPatchRequest` and :class:`DocumentCreateRequest` all go on
    calling :func:`check_fields`.

    *Why it has to exist.* This contract's own rule is that **adding a field or a
    kind is not a version bump**. A strict stored read plus that rule is a
    rollback hazard: release N+1 adds ``npc.secret_ally``, a GM uses it, and a
    rollback to N makes every such dossier unreadable — where a timeline entry in
    the same situation renders, because the versioning table already prescribes
    exactly this tolerance for a stored entry.

    What it drops: a top-level key the type does not declare; a key of an
    ``abilities`` value that is not one of the six ability keys; a sub-key of an
    entry other than ``name`` and ``text``; a sub-key of an ``asset`` value that
    :class:`AssetRef` does not declare. The client's ``readFields(…, {strict:
    false})`` already drops the same four, so the two tolerant reads agree.

    It does **not** apply the ``required`` rule (lead ruling 5.7#1): the record's
    words are *"nothing is **stored** until they are given"*, so the rule binds a
    write. The tolerance here is scoped to the changes that are **not** bumps —
    a new field, a new kind. Making a declared field required, narrowing a field's
    bounds or retiring a key **is** a bump, and the adapter walk handles a
    document written before one.

    An unrecognised ``type_version`` raises the same typed
    ``unsupported_type_version`` error :func:`check_fields` raises: an opaque
    document is ``1kg.5.1``/``1kg.5.2``'s to invent, not this function's.

    Pure: it returns a new dict and never touches ``data``. *The stored row is
    left untouched*, so it renders again after a roll-forward.

    ``data`` comes out of a ``jsonb`` column, which holds any JSON value, so it is
    ``Any`` to its caller whatever this signature says. Anything but an object —
    a string, a list, ``null``, a number — is refused with the typed
    ``stored_data_not_an_object`` error (after the version check, like every other
    refusal here), never an untyped ``AttributeError`` from reaching for
    ``.items()``.
    """
    if type_version != DOC_TYPE_VERSION[doc_type]:
        raise PydanticCustomError(
            "unsupported_type_version",
            "{type} field definitions are at version {version}",
            {"type": doc_type.value, "version": DOC_TYPE_VERSION[doc_type]},
        )
    if not isinstance(data, Mapping):
        raise PydanticCustomError(
            "stored_data_not_an_object",
            "stored {type} document data is not a JSON object",
            {"type": doc_type.value},
        )
    declared = {**COMMON_FIELDS, **DOC_TYPE_FIELDS[doc_type]}
    kept: dict[str, Any] = {}
    for key, value in data.items():
        kind = declared.get(key)
        if kind is None:
            continue
        kept[key] = _without_undeclared_sub_keys(kind, value)
    return check_fields(doc_type, type_version, kept, whole=True, enforce_required=False)


#: The sub-keys each structured kind declares. Everything else is dropped by a
#: tolerant read, exactly as the client's non-strict schemas drop it.
_ENTRY_KEYS: frozenset[str] = frozenset({"name", "text"})


def _without_undeclared_sub_keys(kind: FieldKind, value: Any) -> Any:
    # justification: same as ``_is_empty`` — a stored field value is bare JSON,
    # and this runs before any schema has narrowed it.
    """One level down from :func:`read_stored_fields`'s own drop, for the kinds
    that have structure inside them. Anything that is not the shape this kind
    expects is left exactly as it is, so :func:`check_fields` still refuses it."""
    if kind is FieldKind.ABILITIES and isinstance(value, Mapping):
        return {key: item for key, item in value.items() if key in ABILITY_KEYS}
    if kind is FieldKind.ASSET and isinstance(value, Mapping):
        return {key: item for key, item in value.items() if key in AssetRef.model_fields}
    if kind is FieldKind.ENTRY_LIST and isinstance(value, list):
        return [
            {key: item for key, item in entry.items() if key in _ENTRY_KEYS} if isinstance(entry, Mapping) else entry
            for entry in value
        ]
    return value


class DocumentVersion(_Contract):
    """One row of a document's history (CANVAS-27). The handoff's ``label`` and
    display ``time`` are not on the wire; a client derives both."""

    number: VersionNumber
    author: Author
    #: One line. May be empty: a burst of GM autosaves needs no summary. Stored
    #: text, so under the one rule, as ``document_store.check_summary`` is (5mj).
    summary: _FieldTextValue
    created_at: Timestamp
    #: Decision CANVAS-34: the GM's open working version is not sealed, and only
    #: a sealed version may be pinned by a reveal or exported (REVEAL-8).
    sealed: StrictBool
    #: Against the version before it. It survives the gold wash (CANVAS-29).
    changed_fields: Annotated[list[FieldKey], Field(max_length=MAX_CHANGED_FIELDS)]
    #: Decision CANVAS-26: a restore appends a version equal to an earlier one.
    restored_from: VersionNumber | None

    @model_validator(mode="after")
    def _restores_the_past(self) -> Self:
        if self.restored_from is not None and self.restored_from >= self.number:
            raise ValueError("a version can only be restored from an earlier one")
        return self


class _TypedFields(_Contract):
    type: DocumentTypeId
    type_version: Annotated[WireInt, Field(ge=1, le=DOCUMENT_TYPE_VERSION_MAX)]


class BibliographicReference(_Contract):
    """Inert attribution to a cited passage, as it was numbered in Rules."""

    n: Annotated[WireInt, Field(ge=1, le=RULES_MAX_CITATIONS)]
    book: _CardTitle = Field(repr=False)
    chapter: _CardTitle | None = Field(repr=False)
    section: _CardTitle | None = Field(repr=False)
    page: Annotated[WireInt, Field(ge=0, le=BIBLIOGRAPHIC_PAGE_MAX)] | None


def _ordered_references(references: list[BibliographicReference]) -> list[BibliographicReference]:
    if any(first.n >= second.n for first, second in zip(references, references[1:], strict=False)):
        raise ValueError("bibliography numbers must strictly increase")
    return references


Bibliography = Annotated[
    list[BibliographicReference],
    Field(min_length=1, max_length=RULES_MAX_CITATIONS),
    AfterValidator(_ordered_references),
]


class _DocumentWithBibliography(_TypedFields):
    bibliography: Bibliography | None = Field(default=None, repr=False, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def _bibliography_is_lore(self) -> Self:
        if self.bibliography is not None and self.type is not DocumentTypeId.LORE:
            raise ValueError("only Lore can have a bibliography")
        return self


class Document(_DocumentWithBibliography):
    """The GM-side read of a document, and the answer to every document write.
    It carries its current version only, never its history, and nothing about
    reveal: that is server state with a resource of its own (CANVAS-33)."""

    schema_version: SchemaVersion
    document_id: OpaqueId
    campaign_id: OpaqueId
    data: dict[str, Any]
    write_revision: WriteRevision
    version: DocumentVersion
    #: Decision LIB-16.
    archived: StrictBool
    created_at: Timestamp
    updated_at: Timestamp

    @model_validator(mode="after")
    def _data_fits_its_type(self) -> Self:
        # ``enforce_required=False`` is lead ruling 5.7#1: LIB-12's words are
        # "nothing is STORED until they are given", so the rule binds a write.
        # A response that refused a stat block whose ``hp`` a data defect lost
        # would show the GM the "made by a newer version" placeholder for their
        # own document. The name check still runs: every document has a name.
        self.data = check_fields(self.type, self.type_version, self.data, whole=True, enforce_required=False)
        return self


class DocumentVersionSnapshot(_DocumentWithBibliography):
    """The content of one version: the history preview, and old text beside new
    when a live reveal is updated (REVEAL-7). It is a read of history, so it
    has no write revision — nobody may base a write on the past."""

    schema_version: SchemaVersion
    document_id: OpaqueId
    version: DocumentVersion
    data: dict[str, Any]

    @model_validator(mode="after")
    def _data_fits_its_type(self) -> Self:
        # ``enforce_required=False`` is lead ruling 5.7#1: LIB-12's words are
        # "nothing is STORED until they are given", so the rule binds a write.
        # A response that refused a stat block whose ``hp`` a data defect lost
        # would show the GM the "made by a newer version" placeholder for their
        # own document. The name check still runs: every document has a name.
        self.data = check_fields(self.type, self.type_version, self.data, whole=True, enforce_required=False)
        return self


class DocumentHistoryPage(_Contract):
    """Newest first (CANVAS-27)."""

    schema_version: SchemaVersion
    document_id: OpaqueId
    items: Annotated[list[DocumentVersion], Field(max_length=HISTORY_PAGE_MAX_ITEMS)]
    next_cursor: Cursor | None


class FieldPatchRequest(_TypedFields):
    """Decision CANVAS-10: one autosave. The server compares ``base_write_revision``
    with the last change of each field the patch touches (CANVAS-19); the author
    is always the GM and is never the client's to state. Answered with a
    :class:`Document`, or a 409 whose ``conflict`` names what moved."""

    schema_version: SchemaVersion
    base_write_revision: WriteRevision
    fields: Annotated[dict[str, Any], Field(min_length=1, max_length=MAX_CHANGED_FIELDS)]

    @model_validator(mode="after")
    def _fields_fit_the_type(self) -> Self:
        self.fields = check_fields(self.type, self.type_version, self.fields, whole=False)
        return self


class DocumentCreateRequest(_TypedFields):
    """Decision LIB-12: New in a library category. ``command_id`` makes a retry
    open the document already made instead of making a second one.

    It is a **write**, so it enforces :data:`REQUIRED_FIELDS`: a stat block with a
    name alone is refused here, and the New dialog that gathers a name, an AC and
    an HP (``1kg.6.4``) is the ergonomics rather than the guarantee."""

    schema_version: SchemaVersion
    command_id: CommandId
    campaign_id: OpaqueId
    data: dict[str, Any]

    @model_validator(mode="after")
    def _data_fits_its_type(self) -> Self:
        self.data = check_fields(self.type, self.type_version, self.data, whole=True)
        return self


class RestoreRequest(_Contract):
    """Decision CANVAS-26. Additive, so it needs no base revision, and naturally
    idempotent: restoring what the document already equals changes nothing."""

    schema_version: SchemaVersion
    version_number: VersionNumber


class BibliographyAttachRequest(_Contract):
    """The client supplies a saved card reference and the Lore revision it saw."""

    schema_version: SchemaVersion
    conversation_id: OpaqueId
    entry_id: OpaqueId
    base_write_revision: WriteRevision


# ── AI edits ─────────────────────────────────────────────────────────────────


class DocumentScope(_Contract):
    kind: Literal["document"]


class FieldScope(_Contract):
    kind: Literal["field"]
    field: FieldKey


class SelectionScope(_Contract):
    """A span of one field, in **code points**, with the exact text the GM saw.
    The server refuses a span that no longer matches before any provider work,
    and constrains the model to it (``1kg.5.5``)."""

    kind: Literal["selection"]
    field: FieldKey
    start: Annotated[WireInt, Field(ge=0, le=PROSE_FIELD_MAX_CHARS)]
    end: Annotated[WireInt, Field(ge=1, le=PROSE_FIELD_MAX_CHARS)]
    text: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=PROSE_FIELD_MAX_CHARS)]

    @model_validator(mode="after")
    def _span_and_text_agree(self) -> Self:
        if self.end - self.start != len(self.text):
            raise ValueError("the selected text is not as long as its span")
        return self


class SelectionScopeSummary(_Contract):
    """What the thread keeps of a selection: which field, never the text (EXPORT-12)."""

    kind: Literal["selection"]
    field: FieldKey


EditScope = Annotated[DocumentScope | FieldScope | SelectionScope, Field(discriminator="kind")]
EditScopeSummary = Annotated[DocumentScope | FieldScope | SelectionScopeSummary, Field(discriminator="kind")]


class TextInstruction(_Contract):
    kind: Literal["text"]
    #: Decision RAIL-6: an instruction shares the brief's bound, and is stored trimmed.
    text: WireText

    @field_validator("text")
    @classmethod
    def _trimmed_and_bounded(cls, value: str) -> str:
        trimmed = trim(value)
        if not 1 <= len(trimmed) <= BRIEF_MAX_CHARS:
            raise ValueError(f"an instruction is 1 to {BRIEF_MAX_CHARS} characters")
        return check_plain_text(trimmed)


class ActionInstruction(_Contract):
    kind: Literal["action"]
    action: EditAction


EditInstruction = Annotated[TextInstruction | ActionInstruction, Field(discriminator="kind")]


def _require_action_on_a_selection(scope_kind: str, instruction: TextInstruction | ActionInstruction) -> None:
    """Decision CANVAS-23: this is what stops a one-line fix rewriting the dossier."""
    if isinstance(instruction, ActionInstruction) and scope_kind != "selection":
        raise ValueError("a SelectionBar action is scoped to a selection")


class EditRequest(_Contract):
    """Decisions CANVAS-21 to CANVAS-25. The same lifecycle and cap as a tool
    (X-5). The create route also accepts legacy retries with a supplied base."""

    schema_version: SchemaVersion
    invocation_id: InvocationId
    campaign_id: OpaqueId
    conversation_id: OpaqueId
    document_id: OpaqueId
    base_write_revision: WriteRevision
    scope: EditScope
    instruction: EditInstruction

    @model_validator(mode="after")
    def _action_needs_a_selection(self) -> Self:
        _require_action_on_a_selection(self.scope.kind, self.instruction)
        return self


class EditRetryRequest(_Contract):
    """Retry a saved invocation using its stored scope and instruction."""

    schema_version: SchemaVersion
    conversation_id: OpaqueId
    attempt: Annotated[WireInt, Field(ge=1, le=INVOCATION_ATTEMPT_MAX)]


class _EditResultBase(_Contract):
    prose: Annotated[str, StringConstraints(strict=True, max_length=PROSE_MAX_CHARS)]
    suggestions: Annotated[list[ToolSuggestion], Field(max_length=MAX_SUGGESTIONS)]


class EditChanged(_EditResultBase):
    outcome: Literal["changed"]
    #: The lane's badge reads ``EDIT · v<n>`` (CANVAS-24).
    version_number: VersionNumber
    write_revision: WriteRevision
    #: What to wash gold (CANVAS-28). Derived from the committed diff (``1kg.5.5``).
    changed_fields: Annotated[list[FieldKey], Field(min_length=1, max_length=MAX_CHANGED_FIELDS)]


class EditNoChange(_EditResultBase):
    """Decision CANVAS-25: no version is created, so there is none to name."""

    outcome: Literal["no_change"]


#: A conflict is a *failed* invocation, not an outcome.
EditResult = Annotated[EditChanged | EditNoChange, Field(discriminator="outcome")]


class EditInvocation(_Contract):
    """The status resource behind an edit lane. It never carries the document,
    which travels through the document endpoints only."""

    schema_version: SchemaVersion
    invocation_id: InvocationId
    document_id: OpaqueId
    status: InvocationStatus
    attempt: Annotated[WireInt, Field(ge=1, le=INVOCATION_ATTEMPT_MAX)]
    cancel_requested: StrictBool
    created_at: Timestamp
    updated_at: Timestamp
    result: EditResult | None
    error: ErrorInfo | None

    @model_validator(mode="after")
    def _status_and_payload_agree(self) -> Self:
        _require_matching_payload(self.status, self.result, self.error)
        return self


# ── Campaign Library ─────────────────────────────────────────────────────────


def _require_document_category(category: LibraryCategory) -> None:
    if category is LibraryCategory.CUES:
        raise ValueError("cues are not documents; their listing belongs to the cue family")


class LibraryQuery(_Contract):
    """Decisions LIB-20 to LIB-23. A request *body* even without a search: search
    text may never travel in a URL (X-7), and one shape is simpler than two."""

    schema_version: SchemaVersion
    campaign_id: OpaqueId
    category: LibraryCategory
    #: Trimmed; empty for no search, otherwise 2 to 100 characters.
    search: WireText
    sort: LibrarySort
    archived: StrictBool
    #: Only in Documents, the one category that holds more than one type (LIB-22).
    type: DocumentTypeId | None = None
    cursor: Cursor | None = None
    limit: Annotated[WireInt, Field(ge=1, le=LIBRARY_PAGE_MAX_ITEMS)] | None = None

    @field_validator("search")
    @classmethod
    def _trimmed_and_bounded(cls, value: str) -> str:
        trimmed = trim(value)
        if trimmed and not SEARCH_MIN_CHARS <= len(trimmed) <= SEARCH_MAX_CHARS:
            raise ValueError(f"a search is {SEARCH_MIN_CHARS} to {SEARCH_MAX_CHARS} characters")
        return check_plain_text(trimmed)

    @model_validator(mode="after")
    def _filters_fit_the_category(self) -> Self:
        _require_document_category(self.category)
        if self.type is not None:
            if self.category is not LibraryCategory.DOCUMENTS:
                raise ValueError("only Documents can be filtered by type")
            if DOC_TYPE_LIBRARY_CATEGORY[self.type] is not self.category:
                raise ValueError(f"{self.type.value} documents do not live in Documents")
        return self


class LibraryItem(_Contract):
    """Enough to list, match and open a document, and nothing of its body."""

    document_id: OpaqueId
    type: DocumentTypeId
    title: Annotated[
        str, StringConstraints(strict=True, min_length=1, max_length=TEXT_FIELD_MAX_CHARS), AfterValidator(_one_line)
    ]
    qualifier: _TextValue
    tags: _TextListValue
    archived: StrictBool
    updated_at: Timestamp


class LibraryPage(_Contract):
    """It echoes the campaign and category it answers, so a response for a
    campaign the GM has left is dropped and a stale row never flashes (LIB-25)."""

    schema_version: SchemaVersion
    campaign_id: OpaqueId
    category: LibraryCategory
    items: Annotated[list[LibraryItem], Field(max_length=LIBRARY_PAGE_MAX_ITEMS)]
    next_cursor: Cursor | None

    @model_validator(mode="after")
    def _rows_belong_to_the_category(self) -> Self:
        _require_document_category(self.category)
        if any(DOC_TYPE_LIBRARY_CATEGORY[item.type] is not self.category for item in self.items):
            raise ValueError(f"a row does not belong in {self.category.value}")
        return self


# ── Timeline ─────────────────────────────────────────────────────────────────
#
# One entry per *exchange*: a turn carries its own outcome. A page boundary can
# therefore never separate a prompt from its result (``1kg.4.2``), results sit
# beneath the turn that asked for them however late they finish (RAIL-16), and
# the shape matches what the client already keeps (``useChat``'s ``Exchange``).


class ChatAnswer(_Contract):
    """A complete assistant outcome. The pieces are the existing ``/chat`` models,
    reused rather than re-declared, so the evidence payload ``xiu.5.2`` adds to
    them round-trips here instead of growing a second definition."""

    #: Markdown, rendered without remote subresources (X-10).
    text: Annotated[str, StringConstraints(strict=True, max_length=CHAT_TEXT_MAX_CHARS)]
    #: ``None`` is "not recorded" — a row older than the durable timeline. The
    #: key is required so that absence can never be mistaken for ``True``.
    answerable: StrictBool | None
    #: ``None`` is "not recorded"; the empty list is "recorded, and none".
    sources: Annotated[list[Source], Field(max_length=MAX_SOURCES)] | None
    created_at: Timestamp
    suggestions: Annotated[list[Suggestion], Field(max_length=MAX_SUGGESTIONS)] | None = None
    routing: RoutingInfo | None = None
    suggestions_routing: SuggestionsRoutingInfo | None = None
    spell_content: SpellContent | None = None
    stat_block: StatBlockContent | None = None


class _EntryBase(_Contract):
    #: Per entry, not only per page: entries are stored one by one and may
    #: outlive the server version that wrote them.
    schema_version: SchemaVersion
    entry_id: OpaqueId
    #: When the turn was made. Order is the page's, never re-derived from this.
    created_at: Timestamp


class ChatEntry(_EntryBase):
    """A plain message and its answer, in any mode (RAIL-14)."""

    entry_kind: Literal["chat"]
    mode: ChatMode
    #: ``None`` only for an old answer whose prompt was never recorded.
    prompt: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=CHAT_TEXT_MAX_CHARS)] | None
    #: ``None`` while the turn has no stored answer: it failed, or is still running.
    answer: ChatAnswer | None

    @model_validator(mode="after")
    def _has_something_to_show(self) -> Self:
        if self.prompt is None and self.answer is None:
            raise ValueError("a chat entry needs a prompt or an answer")
        return self


class ToolEntry(_EntryBase):
    """Decision RAIL-9: the stored GM turn is a tool and a brief, never the slash
    string. The tool is ``invocation.tool_id`` — kept in one place so that the
    turn and its lane cannot disagree."""

    entry_kind: Literal["tool"]
    #: Bounded on the way back out too (RAIL-6). The brief *policy* is not
    #: re-judged here: it belongs to the moment a tool runs, and a registry
    #: change must never make an old turn unreadable.
    brief: Annotated[str, StringConstraints(strict=True, max_length=BRIEF_MAX_CHARS)]
    #: The entry whose suggestion armed this turn (RAIL-8).
    source_entry_id: OpaqueId | None = None
    invocation: ToolInvocation


class EditEntry(_EntryBase):
    """An AI edit and its outcome. The GM's words are the turn, as a brief is
    for a tool; the thread keeps the scope's kind and field, and never the
    selected text or the document (EXPORT-12)."""

    entry_kind: Literal["edit"]
    #: The title as it was when the edit was asked for.
    document: DocumentLink
    scope: EditScopeSummary
    instruction: EditInstruction
    invocation: EditInvocation

    @model_validator(mode="after")
    def _agrees_with_itself(self) -> Self:
        if self.document.document_id != self.invocation.document_id:
            raise ValueError("the edit touched another document than the one the entry links")
        _require_action_on_a_selection(self.scope.kind, self.instruction)
        return self


class SessionDividerEntry(_EntryBase):
    """The only thing that separates prep from play. ``/recap`` reads from the
    most recent ``start``; rotating a link moves neither boundary (REVEAL-17)."""

    entry_kind: Literal["session_divider"]
    session_id: OpaqueId
    boundary: SessionBoundary


class OpaqueEntry(_EntryBase):
    """Stands in for a stored entry this server cannot read — written by a newer
    version before a rollback, or damaged. It keeps the entry's place in the
    thread and carries **nothing** of it: a server never forwards bytes it has
    not validated. The stored row itself is left untouched."""

    entry_kind: Literal["opaque"]
    reason: OpaqueReason


class AttachedCueEntry(_EntryBase):
    """A GM-thread reference resolved through the campaign's cue library."""

    entry_kind: Literal["attached_cue"]
    cue_id: OpaqueId


class CueAttachRequest(_Contract):
    schema_version: SchemaVersion
    conversation_id: OpaqueId


ImageUse = Literal["portrait", "map"]


class AttachedImageEntry(_EntryBase):
    """A deliberate GM attachment, distinct from a generated tool result."""

    entry_kind: Literal["attached_image"]
    use: ImageUse
    asset_id: OpaqueId


class ImageAttachRequest(_Contract):
    schema_version: SchemaVersion
    conversation_id: OpaqueId
    use: ImageUse


AnyEntry = ChatEntry | ToolEntry | EditEntry | SessionDividerEntry | AttachedCueEntry | AttachedImageEntry | OpaqueEntry
TimelineEntry = Annotated[AnyEntry, Field(discriminator="entry_kind")]


class TimelinePage(_Contract):
    """The pagination envelope's first concrete page. Items run **newest first**
    and ``next_cursor`` leads to older entries."""

    schema_version: SchemaVersion
    conversation_id: OpaqueId
    items: Annotated[list[TimelineEntry], Field(max_length=TIMELINE_PAGE_MAX_ITEMS)]
    #: Required: the end of the list is ``None``, never a missing key.
    next_cursor: Cursor | None


_ENTRY_ADAPTER: TypeAdapter[Any] = TypeAdapter(TimelineEntry, config=_HIDE_INPUT)


def _version_named(value: object) -> int | None:
    """A version is an integral JSON number; ``true``, ``"2"`` and ``1.5`` are not."""
    if isinstance(value, bool):
        return None
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    return value if isinstance(value, int) else None


def _names_a_newer_version(raw: object) -> bool:
    """Whether the payload's own ``schema_version`` — or its embedded
    invocation's, the one other versioned object an entry holds — is beyond
    this contract. A ``schema_version`` anywhere deeper is content, not a
    version, and does not make a damaged row look like the future."""
    if not isinstance(raw, dict):
        return False
    invocation = raw.get("invocation")
    named = [raw.get("schema_version"), invocation.get("schema_version") if isinstance(invocation, dict) else None]
    return any((version := _version_named(value)) is not None and version > CONTRACT_VERSION for value in named)


#: The row's columns, checked before the payload is read.
_ROW_ID: TypeAdapter[str] = TypeAdapter(OpaqueId, config=_HIDE_INPUT)
_ROW_TIME: TypeAdapter[datetime] = TypeAdapter(Timestamp, config=_HIDE_INPUT)


def _placeholder(entry_id: str, created_at: datetime, reason: OpaqueReason) -> OpaqueEntry:
    return OpaqueEntry(schema_version=1, entry_kind="opaque", entry_id=entry_id, created_at=created_at, reason=reason)


def entry_or_opaque(raw: object, *, entry_id: str, created_at: datetime) -> AnyEntry:
    """The forward-version rule for stored entries, as code (``1kg.4.2`` calls it).

    A payload this server can validate is served. Anything else — a newer
    version's after a rollback, an unknown kind, a damaged row — becomes an
    :class:`OpaqueEntry` in the same place. It is never dropped, never
    rewritten, and never forwarded unvalidated.

    The payload is read the way a client reads a response: **undeclared keys
    are ignored**. The versioning table lets a newer server add an optional
    field without a bump, and after a rollback that field must cost the entry
    nothing. What the server *emits* stays strict; that is the adapter's
    default, and the fixtures pin it.

    ``entry_id`` and ``created_at`` are the row's own columns, validated when
    the row was written. They are what the placeholder is built from, so a row
    whose columns are unusable raises before the payload is read — a storage
    fault, not a version gap. The row is also the authority on identity: a
    payload that validates but names another entry's id is served as
    ``unreadable``.
    """
    _ROW_ID.validate_python(entry_id)
    _ROW_TIME.validate_python(created_at)
    try:
        entry: AnyEntry = _ENTRY_ADAPTER.validate_python(raw, extra="ignore")
    except ValidationError:
        reason = OpaqueReason.NEWER_VERSION if _names_a_newer_version(raw) else OpaqueReason.UNREADABLE
        return _placeholder(entry_id, created_at, reason)
    if entry.entry_id != entry_id:
        return _placeholder(entry_id, created_at, OpaqueReason.UNREADABLE)
    return entry


# ── Media assets and cues ────────────────────────────────────────────────────
#
# Bytes travel in two steps (``docs/adr/gm-workbench-media-and-realtime.md``,
# MS-3 to MS-5): a JSON request creates the asset and reserves its declared size
# against the quota, then one raw request — ``Content-Type`` the declared media
# type, ``Content-Length`` required — carries the bytes. The state machine and
# the caps are the ADR's and the threat model's (SEC-26); the shapes are here.

IMAGE_MAX_BYTES = 10_000_000
AUDIO_MAX_BYTES = 20_000_000
IMAGE_MAX_SIDE = 8_192
IMAGE_MAX_PIXELS = 25_000_000
AMBIENCE_MAX_MS = 600_000
ONE_SHOT_MAX_MS = 30_000
CUE_TITLE_MAX_CHARS = 200
CUE_PAGE_MAX_ITEMS = 50
PRESENCE_MAX_PARTICIPANTS = 100


class AssetKind(str, Enum):
    IMAGE = "image"
    AUDIO = "audio"


class AssetState(str, Enum):
    """ADR MS-3. ``deleted`` is a tombstone and is never served."""

    UPLOADING = "uploading"
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


class AssetFailure(str, Enum):
    """Closed and free of user text, so a reason is safe as a metric label."""

    UNSUPPORTED_TYPE = "unsupported_type"
    TOO_LARGE = "too_large"
    TOO_MANY_PIXELS = "too_many_pixels"
    TOO_LONG = "too_long"
    UNREADABLE = "unreadable"
    TIMED_OUT = "timed_out"
    QUOTA_EXCEEDED = "quota_exceeded"


#: What a kind accepts, judged by magic bytes on upload (SEC-25). Audio is
#: transcoded to ``audio/mpeg`` (ADR MS-6), so a ready audio asset is always that.
MEDIA_TYPES: dict[AssetKind, tuple[str, ...]] = {
    AssetKind.IMAGE: ("image/png", "image/jpeg", "image/webp"),
    AssetKind.AUDIO: ("audio/mpeg", "audio/mp4", "audio/ogg", "audio/wav"),
}
ASSET_MAX_BYTES: dict[AssetKind, int] = {AssetKind.IMAGE: IMAGE_MAX_BYTES, AssetKind.AUDIO: AUDIO_MAX_BYTES}

MediaType = Annotated[str, StringConstraints(strict=True, pattern=r"^(image|audio)/[a-z0-9.+-]{1,32}$")]
#: Stored text, so under the one rule (bead ``5mj``), as a cue's title is.
AltText = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=ALT_MAX_CHARS),
    AfterValidator(_one_line),
    AfterValidator(check_plain_text),
]
Pixels = Annotated[WireInt, Field(ge=1, le=IMAGE_MAX_SIDE)]
DurationMs = Annotated[WireInt, Field(ge=1, le=AMBIENCE_MAX_MS)]


def _media_type_fits(kind: AssetKind, media_type: str) -> None:
    if media_type not in MEDIA_TYPES[kind]:
        raise ValueError(f"{media_type} is not a type this contract accepts for {kind.value}")


def _alt_fits(kind: AssetKind, alt: str | None) -> None:
    """An image needs alt text (X-10 renders it, and a screen reader hears it);
    an audio asset carries no text at all — its title is the cue's (AUDIO-29)."""
    if (kind is AssetKind.IMAGE) != (alt is not None):
        raise ValueError("an image has alt text and an audio asset has none")


class AssetCreateRequest(_Contract):
    """Step one of an upload: what is coming, so that the quota (SEC-31) and the
    caps (SEC-26) are checked before a byte is accepted (ADR MS-4)."""

    schema_version: SchemaVersion
    command_id: CommandId
    campaign_id: OpaqueId
    kind: AssetKind
    media_type: MediaType
    size_bytes: Annotated[WireInt, Field(ge=1, le=AUDIO_MAX_BYTES)]
    alt: AltText | None = None

    @model_validator(mode="after")
    def _fits_its_kind(self) -> Self:
        _media_type_fits(self.kind, self.media_type)
        _alt_fits(self.kind, self.alt)
        if self.size_bytes > ASSET_MAX_BYTES[self.kind]:
            raise ValueError(f"{self.kind.value} assets are at most {ASSET_MAX_BYTES[self.kind]:,} bytes")
        return self


class Asset(_Contract):
    """The GM-side asset resource. Dimensions and duration exist only once the
    bytes are processed; a failure carries a closed reason and never a message."""

    schema_version: SchemaVersion
    asset_id: OpaqueId
    campaign_id: OpaqueId
    kind: AssetKind
    state: AssetState
    #: Declared until ``ready``, then the type the server recorded (SEC-19).
    media_type: MediaType
    #: Declared until ``ready``, then real.
    size_bytes: Annotated[WireInt, Field(ge=1, le=AUDIO_MAX_BYTES)]
    width: Pixels | None
    height: Pixels | None
    duration_ms: DurationMs | None
    alt: AltText | None
    failure: AssetFailure | None
    created_at: Timestamp
    updated_at: Timestamp

    @model_validator(mode="after")
    def _agrees_with_its_state(self) -> Self:
        _media_type_fits(self.kind, self.media_type)
        _alt_fits(self.kind, self.alt)
        if (self.failure is not None) != (self.state is AssetState.FAILED):
            raise ValueError("only a failed asset carries a failure, and every failed asset does")
        ready = self.state is AssetState.READY
        measured_image = self.width is not None and self.height is not None
        if (self.kind is AssetKind.IMAGE and ready) != measured_image or (self.kind is AssetKind.AUDIO and ready) != (
            self.duration_ms is not None
        ):
            raise ValueError(
                "a ready image has its dimensions and a ready audio asset its duration; nothing else has them"
            )
        if measured_image and (self.width or 0) * (self.height or 0) > IMAGE_MAX_PIXELS:
            raise ValueError(f"an image is at most {IMAGE_MAX_PIXELS:,} pixels")
        if ready and self.kind is AssetKind.AUDIO and self.media_type != "audio/mpeg":
            raise ValueError("processed audio is audio/mpeg")
        return self


class TableAssetRef(_Contract):
    """What a table client is given instead of an asset id (SEC-15): a per-slot
    handle that dies with its slot, the type, and what a player needs to lay it
    out — never a title, a filename or the GM-side id."""

    handle: OpaqueId
    kind: AssetKind
    media_type: MediaType
    width: Pixels | None
    height: Pixels | None
    duration_ms: DurationMs | None

    @model_validator(mode="after")
    def _measured_for_its_kind(self) -> Self:
        _media_type_fits(self.kind, self.media_type)
        image = self.kind is AssetKind.IMAGE
        if image != (self.width is not None and self.height is not None) or image == (self.duration_ms is not None):
            raise ValueError("an image handle carries its dimensions and an audio handle its duration")
        return self


class CueKind(str, Enum):
    """Decision AUDIO-1: one ambience slot, one one-shot slot. A cue's kind is
    immutable after upload (AUDIO-4)."""

    AMBIENCE = "ambience"
    ONE_SHOT = "one_shot"


CUE_MAX_MS: dict[CueKind, int] = {CueKind.AMBIENCE: AMBIENCE_MAX_MS, CueKind.ONE_SHOT: ONE_SHOT_MAX_MS}
CueTitle = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=CUE_TITLE_MAX_CHARS),
    AfterValidator(_one_line),
    AfterValidator(check_plain_text),
]


class Cue(_Contract):
    """A cue record (LIB-26): a title and a kind over a ready audio asset. The
    GM's own resource; a table client never sees one (AUDIO-29)."""

    schema_version: SchemaVersion
    cue_id: OpaqueId
    campaign_id: OpaqueId
    title: CueTitle
    kind: CueKind
    asset_id: OpaqueId
    duration_ms: DurationMs
    archived: StrictBool
    created_at: Timestamp
    updated_at: Timestamp

    @model_validator(mode="after")
    def _fits_its_kind(self) -> Self:
        if self.duration_ms > CUE_MAX_MS[self.kind]:
            raise ValueError(f"a {self.kind.value} cue is at most {CUE_MAX_MS[self.kind]:,} ms")
        return self


class CueCreateRequest(_Contract):
    """Upload takes a title and a kind (LIB-26). The asset must be ready audio of
    a length the kind allows — a state check the route makes (AUDIO-26)."""

    schema_version: SchemaVersion
    command_id: CommandId
    campaign_id: OpaqueId
    asset_id: OpaqueId
    title: CueTitle
    kind: CueKind


class CueRenameRequest(_Contract):
    """The title can be edited; the kind cannot (AUDIO-4), so it is not here."""

    schema_version: SchemaVersion
    title: CueTitle


class CueListQuery(_Contract):
    """The Cues category of the library (LIB-5, LIB-26), with the library's search
    and sort rules; a request body for the same reason as :class:`LibraryQuery`."""

    schema_version: SchemaVersion
    campaign_id: OpaqueId
    search: WireText
    sort: LibrarySort
    archived: StrictBool
    cursor: Cursor | None = None
    limit: Annotated[WireInt, Field(ge=1, le=CUE_PAGE_MAX_ITEMS)] | None = None

    @field_validator("search")
    @classmethod
    def _trimmed_and_bounded(cls, value: str) -> str:
        trimmed = trim(value)
        if trimmed and not SEARCH_MIN_CHARS <= len(trimmed) <= SEARCH_MAX_CHARS:
            raise ValueError(f"a search is {SEARCH_MIN_CHARS} to {SEARCH_MAX_CHARS} characters")
        return check_plain_text(trimmed)


class CuePage(_Contract):
    schema_version: SchemaVersion
    campaign_id: OpaqueId
    items: Annotated[list[Cue], Field(max_length=CUE_PAGE_MAX_ITEMS)]
    next_cursor: Cursor | None


class AudioSlot(str, Enum):
    AMBIENCE = "ambience"
    ONE_SHOT = "one_shot"


#: Decision AUDIO-8: a push always starts at zero; the field stays for forward
#: compatibility, and today only zero is a valid value.
StartOffsetMs = Annotated[Literal[0], BeforeValidator(_an_integer)]
#: The audio epoch (AUDIO-28): every Stop and every committed push advances it.
AudioEpoch = Annotated[WireInt, Field(ge=0, le=WRITE_REVISION_MAX)]
#: Decision REVEAL-22, ED-9: the reveal epoch — every narrowing advances it, on
#: an empty slot too. ``AudioEpoch``'s twin, and a session row carries both.
RevealEpoch = Annotated[WireInt, Field(ge=0, le=WRITE_REVISION_MAX)]
#: A slot's sequence (AUDIO-15): per slot, monotonic, assigned by the database.
SlotSequence = Annotated[WireInt, Field(ge=0, le=WRITE_REVISION_MAX)]
#: A link generation (SEC-9): counts rotations, and every frame names the one it was produced under.
LinkGeneration = Annotated[WireInt, Field(ge=1, le=WRITE_REVISION_MAX)]


class CuePlayRequest(_Contract):
    """Play to table (AUDIO-8). Idempotent by ``command_id``; a stale epoch is a
    409 (AUDIO-28). ``loop`` on a one-shot is refused against the cue's kind by
    the route (AUDIO-3)."""

    schema_version: SchemaVersion
    command_id: CommandId
    cue_id: OpaqueId
    audio_epoch: AudioEpoch
    loop: StrictBool
    start_offset_ms: StartOffsetMs = 0


class CueStopRequest(_Contract):
    """Decision AUDIO-9: a card's Stop names its cue and clears a slot only if that
    cue still holds it; the strip's Stop is Stop all (``cue_id`` null). A Stop
    carries no epoch and is never queued (X-3)."""

    schema_version: SchemaVersion
    command_id: CommandId
    cue_id: OpaqueId | None


class AudioSettingsRequest(_Contract):
    schema_version: SchemaVersion
    command_id: CommandId
    enabled: StrictBool
    audio_epoch: AudioEpoch | None = None

    @model_validator(mode="after")
    def _epoch_only_on_enable(self) -> Self:
        if self.enabled != (self.audio_epoch is not None) or (
            not self.enabled and "audio_epoch" in self.model_fields_set
        ):
            raise ValueError("only enabling audio takes the current epoch")
        return self

    @model_serializer(mode="wrap")
    def _omit_epoch_for_disable(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        emitted: dict[str, Any] = handler(self)
        if self.audio_epoch is None:
            emitted.pop("audio_epoch", None)
        return emitted


class AudioSettingsAnswer(_Contract):
    schema_version: SchemaVersion
    enabled: StrictBool
    audio_epoch: AudioEpoch


PresenceHandle = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9_-]{32}$")]


class TablePresenceOpen(_Contract):
    schema_version: SchemaVersion
    action: Literal["open"]
    page_id: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]
    context: Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]


class TablePresenceRegistration(_Contract):
    schema_version: SchemaVersion
    registration: PresenceHandle


class TablePresenceReport(TablePresenceRegistration):
    action: Literal["report"]
    revision: WriteRevision
    state: Literal["pending", "idle", "listening", "muted"]
    playing_handles: Annotated[list[PresenceHandle], Field(max_length=TABLE_PLAYING_HANDLES_MAX)]

    @model_validator(mode="after")
    def _playing_evidence(self) -> Self:
        if bool(self.playing_handles) != (self.state == "listening") or len(set(self.playing_handles)) != len(
            self.playing_handles
        ):
            raise ValueError("only listening reports carry one or two distinct playing handles")
        return self


class TablePresenceClose(TablePresenceRegistration):
    action: Literal["close"]


TablePresenceRequest = Annotated[
    TablePresenceOpen | TablePresenceReport | TablePresenceClose, Field(discriminator="action"),
]
TABLE_PRESENCE_REQUEST: TypeAdapter[TablePresenceRequest] = TypeAdapter(TablePresenceRequest)


# ── Table sessions ───────────────────────────────────────────────────────────
#
# Reopened by threat model §15.11 and rebuilt by 1kg.2.3 (L-14): there is no
# table link, no join and no enrolment, so no token is on the wire for any
# account (SEC-41, SEC-43). The one bearer secret left, the screen grant
# (SEC-48, D-13), leaves the server in a `Set-Cookie` header and is in no body.


class TableRole(str, Enum):
    PARTICIPANT = "participant"
    GUEST = "guest"


class SessionState(str, Enum):
    """``ended`` covers an End and an expiry alike: a session past ``ends_at``
    reads ``ended``, with ``ended_at`` its ``ends_at`` (SEC-42)."""

    LIVE = "live"
    ENDED = "ended"


#: How many screens a ``TableSession`` may list. Above SEC-48's per-session
#: bound (four, *suggested*), so that tuning the bound is not a contract change.
TABLE_SCREENS_MAX = 16


class TableScreen(_Contract):
    """One live screen of a live session as its GM sees it (SEC-48, D-13): an id
    to revoke it by, when it was made and when it was last seen. Never the grant,
    its digest or its generation (SEC-5, SEC-15)."""

    screen_id: OpaqueId
    created_at: Timestamp
    last_seen_at: Timestamp | None


class TableSession(_Contract):
    """The GM's view of a session (REVEAL-2, REVEAL-17): its state, its
    admission generation (``gen``, §15.11), when it ends, whether table audio is
    on, and the screens that hold a live grant. No secret is here, and none is
    anywhere else on the wire: a screen's grant travels in its cookie alone."""

    schema_version: SchemaVersion
    session_id: OpaqueId
    campaign_id: OpaqueId
    state: SessionState
    gen: LinkGeneration
    #: Decision AUDIO-24: two GM tabs converge on the epoch the resource carries.
    audio_epoch: AudioEpoch
    #: Decisions REVEAL-22, ED-9: its twin, for the same reason. REVEAL-22
    #: advances the reveal epoch on **every** narrowing, "on an empty slot too"
    #: — a Stop with nothing live, a Rotate with nothing live, a participant
    #: removed. No slot changed, so there is no ``slot`` frame to carry the new
    #: number, and a GM tab whose own narrowing advanced it would otherwise send
    #: a stale epoch on its next Confirm and get a 409 for an ordinary
    #: stop-then-reveal. Carrying it on the session resource is what lets two GM
    #: tabs converge, exactly as they do on the audio epoch (AUDIO-24).
    reveal_epoch: RevealEpoch
    started_at: Timestamp
    ends_at: Timestamp
    ended_at: Timestamp | None
    audio: StrictBool
    #: The live grants of a live session, oldest first; none once it has ended.
    screens: Annotated[list[TableScreen], Field(max_length=TABLE_SCREENS_MAX)]

    @model_validator(mode="after")
    def _times_agree(self) -> Self:
        if (self.ended_at is not None) != (self.state is SessionState.ENDED):
            raise ValueError("an ended session says when, and a live one does not")
        if self.ends_at <= self.started_at:
            raise ValueError("a session ends after it starts")
        if self.screens and self.state is SessionState.ENDED:
            raise ValueError("an ended session has no live screen")
        return self


class SessionAction(str, Enum):
    START = "start"
    END = "end"
    ROTATE = "rotate"


class TableSessionRequest(_Contract):
    """Start, End and Rotate (REVEAL-17), idempotent by ``command_id``. The
    path names the campaign. End and Rotate name the session they act on, so a
    retried End of yesterday's session can never end today's; Start names none,
    because it makes one."""

    schema_version: SchemaVersion
    command_id: CommandId
    action: SessionAction
    session_id: OpaqueId | None = None

    @field_validator("session_id", mode="before")
    @classmethod
    def _sent_means_a_value(cls, value: object) -> object:
        if value is None:
            raise ValueError("send a session id, or leave the key out")
        return value

    @model_validator(mode="after")
    def _a_session_for_end_and_rotate(self) -> Self:
        if (self.session_id is not None) != (self.action is not SessionAction.START):
            raise ValueError("End and Rotate name their session, and Start names none")
        return self

    @model_serializer(mode="wrap")
    def _no_session_key_for_start(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A Start is emitted without the key, as it was sent: ``null`` is not a
        value the contract accepts for it."""
        emitted: dict[str, Any] = handler(self)
        if emitted.get("session_id") is None:
            emitted.pop("session_id", None)
        return emitted


class TableSessionAnswer(_Contract):
    """The answer to a session request and to the GM's status read: the session,
    or ``null`` for the status of a campaign that never started one. No answer
    carries a token (§15.11): there is none."""

    schema_version: SchemaVersion
    session: TableSession | None


class ScreenMintRequest(_Contract):
    """Make this browser a table screen (SEC-48, D-13): the owner names the
    campaign whose live session it will show. The same answer signs the account
    out of this browser."""

    schema_version: SchemaVersion
    campaign_id: OpaqueId


class ScreenMintAnswer(_Contract):
    """What a new screen is told: when its grant ends, with its session. No id,
    no generation and no session id (SEC-15); the grant is in the answer's
    ``Set-Cookie`` and nowhere else."""

    schema_version: SchemaVersion
    ends_at: Timestamp


class TableLeaveRequest(_Contract):
    """Leave (SEC-49): this browser stops being a screen. It names nothing — the
    grant it ends is the cookie the request carries."""

    schema_version: SchemaVersion


class TableIdentity(_Contract):
    """The effective browser credential used to choose the table exit (SEC-49)."""

    schema_version: SchemaVersion
    kind: Literal["account", "screen"]


class TableSnapshotQuery(_Contract):
    """``GET /table/snapshot?campaign_id=`` (1kg.7.2, ID-15): which campaign's
    table this principal reads. The campaign is in the URL's query because it is
    not a secret (SEC-43); the **principal** is the cookie, and nothing here can
    name a participant, a slot or a grant. A query is not a payload, so it
    carries no ``schema_version``: the answer does (``TableSnapshot``)."""

    campaign_id: OpaqueId


class Capabilities(_Contract):
    """What the deployment has switched on (RAIL-10, AE-58): the answer to the
    lookup a GM client makes once per load. Every switch is off until the owner
    approves a provider (record 3.3). A newer server may add a switch; a client
    strips it, because its registry cannot name a tool for it."""

    schema_version: SchemaVersion
    image_generation: StrictBool
    audio_cues: StrictBool


# ── Reveal ───────────────────────────────────────────────────────────────────
#
# The family through which GM-private text could reach a player, so its shapes
# are a security boundary (`agent-forge-harness-1kg.1.6`). Decisions:
# ``docs/adr/gm-workbench-interactions.md`` §7–8 (REVEAL, AUD, X),
# ``gm-workbench-threat-model.md`` (SEC-13 to SEC-16, §8.2, §8.3) and
# ``shared-eligibility-display-disclosure.md`` (ED-8 to ED-16, ED-25).


#: A mask never lists more keys than a document has fields to change.
MASK_MAX_KEYS = MAX_CHANGED_FIELDS
#: One table slot, plus one per participant (AUD-8, ``PRESENCE_MAX_PARTICIPANTS``).
REVEAL_MAX_SLOTS = PRESENCE_MAX_PARTICIPANTS + 1

#: Decisions REVEAL-9, ED-8: ``all`` is never stored and never sent — the client
#: expands it into the keys that exist at the moment the GM decides, so a field
#: added later is never revealed by a wildcard. It is a *word*, not a pattern:
#: ``all`` matches ``FieldKey``, while ``*`` and ``%`` do not, so it is refused
#: by name. A document type may therefore not declare a field called ``all``.
RESERVED_MASK_KEYS = frozenset({"all"})


def _not_a_wildcard(value: str) -> str:
    if value in RESERVED_MASK_KEYS:
        raise PydanticCustomError("wildcard_mask_key", "a mask lists field keys, never a wildcard")
    return value


#: A field key as a mask, a GM-side slot and a projection name it.
MaskKey = Annotated[FieldKey, AfterValidator(_not_a_wildcard)]

#: Decisions REVEAL-10, ED-5: the **allowlist** of the fields every type shares
#: — one answer, in one place, to *may this field reach a player*. It is
#: ``1kg.5.3``'s per-field ``revealable`` rule (``registry.json`` →
#: ``common_field_rules``), held here as a constant because
#: ``workbench_registry`` imports this module and so cannot be imported back;
#: both suites pin it to that file, for every type, so the two cannot drift.
#: ``tags`` is off it, on every type.
REVEALABLE_COMMON_FIELDS: frozenset[str] = frozenset({"name", "qualifier"})

#: The same allowlist for each type's **own** fields (``registry.json`` →
#: ``document_types[].field_rules``). It is an allowlist and not an opt-out
#: list: a key whose rule does not say ``revealable`` is not revealable, so a
#: field a type gains later is withheld until the registry says otherwise —
#: ``npc.true_identity`` is ED-20's worked case and is absent below.
REVEALABLE_FIELDS: dict[DocumentTypeId, frozenset[str]] = {
    DocumentTypeId.NPC: frozenset(
        {"portrait", "voice", "tell", "attitude", "wants", "leverage", "if_attacked", "notes"}
    ),
    DocumentTypeId.STATBLOCK: frozenset(
        {
            "ac",
            "ac_note",
            "hp",
            "hit_dice",
            "speed",
            "size",
            "creature_type",
            "alignment",
            "abilities",
            "saving_throws",
            "skills",
            "damage_immunities",
            "condition_immunities",
            "senses",
            "languages",
            "challenge_rating",
            "xp",
            "traits",
            "actions",
            "bonus_actions",
            "reactions",
            "legendary_actions",
        }
    ),
    DocumentTypeId.HANDOUT: frozenset({"portrait", "body"}),
    DocumentTypeId.SESSION_NOTES: frozenset({"session", "date", "present", "recap", "beats", "loose_threads"}),
    DocumentTypeId.QUEST_LOG: frozenset({"open_threads", "cold_threads", "resolved_threads"}),
    DocumentTypeId.CHARACTER_SHEET: frozenset(
        {"portrait", "ac", "hp", "speed", "abilities", "features", "equipment", "notes"}
    ),
    DocumentTypeId.LORE: frozenset({"region", "era", "status", "summary", "history", "rumours"}),
    DocumentTypeId.ENCOUNTER: frozenset(
        {"difficulty", "xp_budget", "party_level", "setup", "combatants", "terrain", "outcome"}
    ),
}


def revealable_fields(doc_type: DocumentTypeId) -> dict[str, FieldKind]:
    """The keys of ``doc_type`` a mask may name, and the kind each holds.

    Decisions REVEAL-10 and ED-5. The allowlist is intersected with what the
    type declares, so a key on the list that the type does not declare has no
    kind and cannot be projected: unknown is never revealable (X-8).
    """
    declared = {**COMMON_FIELDS, **DOC_TYPE_FIELDS[doc_type]}
    allowed = REVEALABLE_COMMON_FIELDS | REVEALABLE_FIELDS[doc_type]
    return {key: kind for key, kind in declared.items() if key in allowed}


def _distinct_ids(ids: list[str]) -> list[str]:
    """A recipient list is a set: a repeat would mean two copies of one
    disclosure for one participant, and it is always a client bug."""
    if len(set(ids)) != len(ids):
        raise ValueError("a recipient list names each participant once")
    return ids


#: Owner decision O-3: a group display is **per-recipient copies of one
#: disclosure**, so a Confirm names one or more participants. The addendum says
#: only *bounded*; this is the **participant-roster** bound
#: (``PRESENCE_MAX_PARTICIPANTS``), because revealing to everyone on the roster
#: is the largest list that can exist. It is deliberately looser than SEC-10's
#: 24 and RT-8's 12: those count *credentials* and *connections* — who can hold
#: the link and who is connected right now — while a Confirm names identities,
#: including participants who are not enrolled at all (AUD-10). A schema that
#: bounded a Confirm by the credential count would refuse a legal reveal to a
#: roster member who has not joined yet.
ParticipantIds = Annotated[
    list[OpaqueId],
    Field(min_length=1, max_length=PRESENCE_MAX_PARTICIPANTS),
    AfterValidator(_distinct_ids),
]


class TableAudience(_Contract):
    """The whole table: everyone holding a live table credential, guests included."""

    kind: Literal["table"]


class ParticipantsAudience(_Contract):
    """One or more participants, by **id** (AUD-2, ED-10, owner decision O-3).

    A reveal to one player is a list of one; there is no separate singular
    shape. A named group is expanded by the client into its member ids at the
    moment the GM confirms, exactly as ``all`` is expanded into field keys
    (ED-8) — so **no group id and no wildcard ever travels or is stored**, and a
    group whose membership changes later cannot silently widen a live reveal.

    An audience is an identity, not a credential; an alias is a display name and
    never leaves the GM's channel (AUD-11), so it is refused here even beside an
    id.
    """

    kind: Literal["participants"]
    participant_ids: ParticipantIds


class EveryoneSeatedAudience(_Contract):
    """TA-5, threat model 15.11: every accepted, GM-confirmed, not-removed seat,
    expanded by the server at Confirm and never from a list the client sends."""

    kind: Literal["everyone_seated"]


#: Decision ED-14, owner decision O-2: nothing here ties an audience to a
#: document type — a participant audience is legal for **any** type, and the
#: registry's ``audience`` flag now says only whose default reveal a type seeds.
RevealAudience = Annotated[
    TableAudience | ParticipantsAudience | EveryoneSeatedAudience, Field(discriminator="kind")
]


class TableSlotRef(_Contract):
    """The table slot."""

    kind: Literal["table"]


class ParticipantSlotRef(_Contract):
    """One participant's slot, by id."""

    kind: Literal["participant"]
    participant_id: OpaqueId


#: A **slot** is one region, so it names one participant, while an audience may
#: name many: one Confirm to three players fills three slots with three copies
#: of one disclosure (O-3).
RevealSlotRef = Annotated[TableSlotRef | ParticipantSlotRef, Field(discriminator="kind")]


def _distinct_keys(keys: list[str]) -> list[str]:
    """A mask is a set: a repeat would make the ledger's one row per field
    ambiguous (ED-17), and it is always a client bug."""
    if len(set(keys)) != len(keys):
        raise ValueError("a mask names each field once")
    return keys


#: The keys one Confirm shows, explicit and non-empty (REVEAL-9, ED-8).
Mask = Annotated[
    list[MaskKey],
    Field(min_length=1, max_length=MASK_MAX_KEYS),
    AfterValidator(_distinct_keys),
]


class RevealRequest(_Contract):
    """Confirm (REVEAL-5, ED-9): one atomic mutation covering reveal, update,
    replace and move — the server derives which, and the request never says.

    It names the **sealed** version the sheet displayed (CANVAS-34), so what the
    GM reviewed is what the table gets; the mask as explicit keys; the audience;
    and **both** the session it was composed for and that session's reveal epoch,
    so that a number from last night's session can never match tonight's (ED-9).

    No ``campaign_id``: the session names the campaign, and ownership is the
    route's (SEC-3) — the same shape as ``CuePlayRequest``.
    """

    schema_version: SchemaVersion
    command_id: CommandId
    document_id: OpaqueId
    session_id: OpaqueId
    reveal_epoch: RevealEpoch
    version: VersionNumber
    mask: Mask
    audience: RevealAudience


class PlayerCopyTable(_Contract):
    kind: Literal["table"]
    disclosure_id: OpaqueId | None = None


class PlayerCopyCurrent(_Contract):
    kind: Literal["current"]
    mask: Mask
    expected_version: VersionNumber | None = None


class PlayerDocumentCopyRequest(_Contract):
    """An explicit choice of the table slot or a mask on the current version."""

    schema_version: SchemaVersion
    source: Annotated[PlayerCopyTable | PlayerCopyCurrent, Field(discriminator="kind")]


class PlayerDocumentCopy(_Contract):
    """The prepared artifact. The preview and file are the same Markdown."""

    schema_version: SchemaVersion
    source: Literal["table", "current"]
    type: DocumentTypeId
    version_number: VersionNumber
    filename: Annotated[str, StringConstraints(strict=True, pattern=r"^[a-z0-9-]{1,98}\.md$")]
    markdown: Annotated[str, StringConstraints(strict=True, min_length=1)]


class _StopBase(_Contract):
    """Decision X-3: **no epoch on any Stop.** A narrowing is never stale, never
    queued and never refused for state, so there is no number to be stale
    against; ``extra="forbid"`` is what makes sending one an error."""

    schema_version: SchemaVersion
    command_id: CommandId


class StopDocument(_StopBase):
    """Stop showing **this document**, wherever it is live (REVEAL-6, REVEAL-7).

    Decision REVEAL-22: *a Stop clears a slot only if it holds what the Stop
    names*. A **slot**-scoped Stop could not honour that — it names an audience
    and nothing else — so tab A's retried slot Stop (REVEAL-16 retries with
    backoff) would clear whatever tab B had deliberately revealed into that slot
    in the meantime. Naming the document makes the rule hold by construction: a
    GM client always knows the document, because every slot's document id is in
    the GM's reveal picture, and a document has **at most one live disclosure**
    (owner decision O-3, amending ED-15's "at most one slot"), so *what the Stop
    names* is unambiguous however many copies that disclosure has — a Stop on
    the document clears every copy. The scope exists so that the canvas header
    can stop *that document* without knowing which slots hold it.
    """

    scope: Literal["document"]
    document_id: OpaqueId


class StopAll(_StopBase):
    """Every slot of the session, whatever is in them (REVEAL-6)."""

    scope: Literal["all"]


#: Stop showing (REVEAL-6, REVEAL-22, ED-16 — there is no Retract in v1). A Stop
#: names a **document**, or **all**.
RevealStopRequest = Annotated[StopDocument | StopAll, Field(discriminator="scope")]


class ContentKind(str, Enum):
    """Decision ADR §7.4: ``document`` is the **only** member in v1. Adding one
    later *is* a version bump; what reserving the discriminator buys is that a v1
    table client meets an unknown kind as its neutral placeholder rather than as
    a parse failure."""

    DOCUMENT = "document"


def _not_blank(value: str) -> str:
    """Decisions REVEAL-5, ED-9: *present and non-empty* has to mean a player
    sees something. A value that trimming empties renders as a blank heading on
    a table, so a projection refuses it where a document would keep it — and the
    trim is the contract's own, so both sides agree on what "blank" is."""
    if not trim(value):
        raise ValueError("a revealed value is blank if trimming empties it")
    return value


#: ``check_plain_text`` on all three, so that a value a document refuses can never
#: ride in a projection instead (requirement 6, 1kg.5.7.2).
_PresentText = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=TEXT_FIELD_MAX_CHARS),
    AfterValidator(_one_line),
    AfterValidator(check_plain_text),
    AfterValidator(_not_blank),
]
_PresentProse = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=PROSE_FIELD_MAX_CHARS),
    AfterValidator(check_plain_text),
    AfterValidator(_not_blank),
]
_PresentListItem = Annotated[
    str,
    StringConstraints(strict=True, min_length=1, max_length=LIST_ITEM_MAX_CHARS),
    AfterValidator(check_plain_text),
    AfterValidator(_not_blank),
]
_PresentList = Annotated[list[_PresentListItem], Field(min_length=1, max_length=LIST_FIELD_MAX_ITEMS)]
#: Decision ED-9: a block a player is shown carries scores, not gaps. A document
#: spells a score that is not known by leaving its key out (requirement 7e), and
#: so does a projection of it, so no cell is drawn empty under a masked heading.
_PresentAbilities = Annotated[dict[AbilityKey, _AbilityScore], Field(min_length=1)]


class _PresentEntry(_Contract):
    """One named block as a player sees it: a heading **and** its body, both
    present. A document may hold a trait whose text is still empty; projecting it
    would put a lone heading on a table, which REVEAL-5's *present and non-empty*
    rules out — so the Confirm is refused rather than half-shown."""

    name: _PresentText
    text: _PresentListItem


_PresentEntryList = Annotated[list[_PresentEntry], Field(min_length=1, max_length=LIST_FIELD_MAX_ITEMS)]

#: The same kinds a document declares, but a masked key is **present and
#: non-empty** in the pinned version (REVEAL-5, ED-9), so nothing clears to a
#: blank heading on a table; and an asset is the per-slot handle, never the
#: GM-side ``AssetRef`` (SEC-15). Every kind ``1kg.5.3`` declares has a shape
#: here: an ``integer`` is a count a player may read, never an id and never a
#: revision, and it is present rather than ``None``.
_PROJECTION_VALUE: dict[FieldKind, TypeAdapter[Any]] = {
    FieldKind.TEXT: TypeAdapter(_PresentText, config=_HIDE_INPUT),
    FieldKind.PROSE: TypeAdapter(_PresentProse, config=_HIDE_INPUT),
    FieldKind.TEXT_LIST: TypeAdapter(_PresentList, config=_HIDE_INPUT),
    FieldKind.ASSET: TypeAdapter(TableAssetRef),
    FieldKind.INTEGER: TypeAdapter(_IntegerValue, config=_HIDE_INPUT),
    FieldKind.ABILITIES: TypeAdapter(_PresentAbilities, config=_HIDE_INPUT),
    FieldKind.ENTRY_LIST: TypeAdapter(_PresentEntryList, config=_HIDE_INPUT),
}


class ProjectedField(_Contract):
    """One masked field as a player sees it: the key, and the text.

    The heading is **not** on the wire. A table client renders the registry's
    label for ``(type, key)``, which its bundle already holds, so the projection
    has no free-text member at all — and a title, an alias, a filename, a
    version or an id has nowhere to ride (TABLE-3, SEC-15). The page title is
    still built from the projection: the document's name appears only when
    ``name`` is masked.
    """

    key: MaskKey
    #: The shapes a field kind can take on a table; which one this key must be,
    #: and its bounds, are checked against the type in ``TableProjection``.
    value: StrictStr | list[StrictStr] | TableAssetRef | WireInt | dict[AbilityKey, WireInt] | list[_PresentEntry]


class TableProjection(_Contract):
    """What a table client is given, and the whole of it (SEC-14, SEC-15).

    It is **built** from a sealed version, a mask and an audience by one
    server-side builder, never derived by deleting keys from a GM payload, and
    the same builder answers the player-safe export and print (EXPORT-3,
    EXPORT-7). This schema is the second half of that guarantee: every member is
    closed — a literal, an enum, a key on the type's allowlist, a value checked
    against that key's kind — so an asset id, a version number, either epoch,
    another slot's sequence, a title outside the mask, an alias or any
    eligibility class is refused here rather than emitted.

    The *server* is the confidentiality boundary: by the time a client parses,
    the bytes are on the device. An undeclared key is refused here and stripped
    by the client, and both halves are pinned (``applies_to: ["server"]``
    fixtures, and the client's strip test).
    """

    content_kind: Literal[ContentKind.DOCUMENT]
    type: DocumentTypeId
    fields: Annotated[list[ProjectedField], Field(min_length=1, max_length=MASK_MAX_KEYS)]

    @model_validator(mode="after")
    def _only_revealable_fields_of_this_type(self) -> Self:
        revealable = revealable_fields(self.type)
        seen: set[str] = set()
        for field in self.fields:
            if field.key in seen:
                raise ValueError("a projection shows each field once")
            seen.add(field.key)
            kind = revealable.get(field.key)
            if kind is None:
                raise ValueError("that field is not revealable for this type")
            # ``.get``, not ``[]``: a kind ``1kg.5.3`` adds without a projection
            # shape must refuse the payload, not raise out of validation and
            # answer 500. The TypeScript side gets this from an exhaustive switch.
            shape = _PROJECTION_VALUE.get(kind)
            if shape is None:
                raise ValueError(f"{kind.value} fields have no shape a table can be shown")
            try:
                shape.validate_python(field.value)
            except ValidationError:
                # ``from None``: a chained cause would put revealed text in a traceback.
                raise ValueError(f"{field.key} is not a present {kind.value} value") from None
        return self


class RevealLive(_Contract):
    """What one slot holds, as the **GM** sees it.

    The GM channel and ``GmSnapshot`` only: the threat model's §8.3 row reads
    *reveal state, with the epoch, every slot, version numbers and mask keys —
    GM yes, participant never, guest never*.

    ``stale_text`` is the alignment's *whether a newer version exists*, named for
    the predicate REVEAL-8 actually fixes: **the comparison is of text, not of
    version numbers**, so ten autosaves raise one notice and reverting the text
    clears it. It is what raises ``Table is seeing an earlier version`` and its
    *Use latest version*. ``pending_delivery`` is AUD-10 — a reveal to a
    participant who is **not enrolled, or enrolled and not currently connected**
    confirms normally and waits, and never falls back to the table. Both cases
    are one flag because they are one fact for the GM, *nobody is reading this
    yet*; it is **per entry**, because one participant may be waiting while the
    others holding copies of the same disclosure are not.

    ``disclosure_id`` is owner decision O-3: a group display is per-recipient
    copies of **one** disclosure, and every copy carries its id. It is what makes
    *stop all copies* expressible, and what tells the GM's indicator that three
    slots are one act rather than three.
    """

    disclosure_id: OpaqueId
    document_id: OpaqueId
    type: DocumentTypeId
    #: The **sealed** version the table is pinned to (REVEAL-8, CANVAS-34).
    version: VersionNumber
    mask: Mask
    stale_text: StrictBool
    pending_delivery: StrictBool

    @model_validator(mode="after")
    def _mask_is_revealable_for_its_type(self) -> Self:
        revealable = revealable_fields(self.type)
        if any(key not in revealable for key in self.mask):
            raise ValueError("a slot's mask names only fields that are revealable for its type")
        return self


class RevealSlot(_Contract):
    """One slot of the live session, GM-side. ``live`` is ``None`` for a slot the
    GM can see and which is empty. A slot a client is **not** entitled to is
    absent rather than marked: a marker would confirm that it exists (WT-7,
    threat model §8.2)."""

    slot: RevealSlotRef
    seq: SlotSequence
    live: RevealLive | None

    @model_validator(mode="after")
    def _only_a_participant_waits_for_a_device(self) -> Self:
        """Decision AUD-10: the table has no one to wait for."""
        if self.live is not None and self.live.pending_delivery and isinstance(self.slot, TableSlotRef):
            raise ValueError("only a participant slot can be waiting for a device")
        return self


def _named(slot: RevealSlotRef) -> str:
    """A slot's identity as a string. Namespaced, because ``table`` is a legal
    participant id and would otherwise collide with the table slot."""
    return "table" if isinstance(slot, TableSlotRef) else f"p:{slot.participant_id}"


class RevealState(_Contract):
    """The GM's whole reveal picture, carried by the GM channel's ``snapshot``
    frame and nothing else: the session, its link generation, its reveal epoch,
    and one entry per slot (AUD-8).

    **The table slot is always listed.** "Nothing revealed" is the table slot,
    present and empty — never an absent entry, because a GM client must not read
    missing state as *nothing revealed* (REVEAL-13).
    """

    session_id: OpaqueId
    gen: LinkGeneration
    reveal_epoch: RevealEpoch
    slots: Annotated[list[RevealSlot], Field(min_length=1, max_length=REVEAL_MAX_SLOTS)]

    @model_validator(mode="after")
    def _one_live_disclosure_per_document(self) -> Self:
        """Owner decision O-3, amending §7.1, REVEAL-7 and NG-20.

        A **document has at most one live disclosure**, and a disclosure is
        *either* the table slot alone *or* one or more participant slots. So:
        every entry of one document carries the same ``disclosure_id``; one
        ``disclosure_id`` belongs to one document; and a disclosure is never
        mixed — the table and a private copy of the same document at once would
        make *stop all copies* ambiguous and let a player's private copy be
        mistaken for the shared one.
        """
        names = [_named(slot.slot) for slot in self.slots]
        if len(set(names)) != len(names):
            raise ValueError("a slot is listed once")
        if "table" not in names:
            raise ValueError("the reveal picture always lists the table slot")

        live = [(slot.slot, slot.live) for slot in self.slots if slot.live is not None]
        by_document: dict[str, set[str]] = {}
        by_disclosure: dict[str, set[str]] = {}
        on_the_table: set[str] = set()
        privately: set[str] = set()
        for named_slot, held in live:
            by_document.setdefault(held.document_id, set()).add(held.disclosure_id)
            by_disclosure.setdefault(held.disclosure_id, set()).add(held.document_id)
            (on_the_table if isinstance(named_slot, TableSlotRef) else privately).add(held.disclosure_id)

        if any(len(ids) > 1 for ids in by_document.values()):
            raise ValueError("a document has at most one live disclosure")
        if any(len(documents) > 1 for documents in by_disclosure.values()):
            raise ValueError("a disclosure shows one document")
        if on_the_table & privately:
            raise ValueError("a disclosure is the table slot, or participant slots, never both")
        return self


class RevealAnswer(_Contract):
    """The GM's reveal picture as a top-level answer: the read, a Confirm and a
    Stop (1kg.7.2). `state` is null only when the campaign has no live session."""

    schema_version: SchemaVersion
    state: RevealState | None


# ── Realtime events ──────────────────────────────────────────────────────────
#
# Two channels, two unions (ADR RT-1, threat model 8.3): the GM channel carries
# lane status, sessions, audio with titles, and presence with aliases; the table
# channel carries the session, audio by handle, and nothing that names anyone.
# Every frame carries its own ``schema_version``. The heartbeat is an SSE comment,
# not an event. The ``snapshot`` and ``slot`` kinds arrive with the reveal family
# (``agent-forge-harness-1ir.1.2`` first); until v1 is declared complete, adding
# them is not a version bump.


class _EventBase(_Contract):
    schema_version: SchemaVersion


class ToolLaneEvent(_EventBase):
    """A tool lane's status changed (RAIL-15 to RAIL-27)."""

    event: Literal["tool_lane"]
    conversation_id: OpaqueId
    entry_id: OpaqueId
    invocation: ToolInvocation


class EditLaneEvent(_EventBase):
    event: Literal["edit_lane"]
    conversation_id: OpaqueId
    entry_id: OpaqueId
    invocation: EditInvocation


class GmSessionEvent(_EventBase):
    event: Literal["session"]
    session: TableSession


class GmPlaying(_Contract):
    """What a slot holds, as the GM sees it: the cue by id and title (AUDIO-11)."""

    cue_id: OpaqueId
    title: CueTitle
    started_at: Timestamp
    start_offset_ms: StartOffsetMs
    loop: StrictBool
    duration_ms: DurationMs


def _playing_fits_its_slot(slot: AudioSlot, loop: bool, duration_ms: int) -> None:
    """Decision AUDIO-3: a one-shot never loops, and is at most 30 s."""
    if slot is AudioSlot.ONE_SHOT and (loop or duration_ms > ONE_SHOT_MAX_MS):
        raise ValueError("a one-shot never loops and is at most 30 seconds")


class GmAudioEvent(_EventBase):
    event: Literal["audio"]
    session_id: OpaqueId
    gen: LinkGeneration
    audio_epoch: AudioEpoch
    slot: AudioSlot
    seq: SlotSequence
    playing: GmPlaying | None

    @model_validator(mode="after")
    def _fits_its_slot(self) -> Self:
        if self.playing is not None:
            _playing_fits_its_slot(self.slot, self.playing.loop, self.playing.duration_ms)
        return self


class PresenceAudio(str, Enum):
    """Decision AUDIO-21, AUDIO-22: listening means playing and unmuted."""

    LISTENING = "listening"
    MUTED = "muted"
    PENDING = "pending"
    IDLE = "idle"
    ABSENT = "absent"


class ParticipantPresence(_Contract):
    participant_id: OpaqueId
    #: Decision AUD-11: an alias travels only on the GM's channel.
    alias: Annotated[
        str, StringConstraints(strict=True, min_length=1, max_length=GM_PRESENCE_ALIAS_MAX_CHARS),
        AfterValidator(_one_line),
    ]
    audio: PresenceAudio


class GuestPresence(_Contract):
    """The v1 guests field counts distinct authorized screen grants (threat model §15.7)."""

    connected: Annotated[WireInt, Field(ge=0, le=GM_PRESENCE_COUNT_MAX)]
    listening: Annotated[WireInt, Field(ge=0, le=GM_PRESENCE_COUNT_MAX)]
    muted: Annotated[WireInt, Field(ge=0, le=GM_PRESENCE_COUNT_MAX)]
    pending: Annotated[WireInt, Field(ge=0, le=GM_PRESENCE_COUNT_MAX)]

    @model_validator(mode="after")
    def _adds_up(self) -> Self:
        if self.listening + self.muted + self.pending > self.connected:
            raise ValueError("guest states cannot exceed the guests connected")
        return self


class PresenceEvent(_EventBase):
    event: Literal["presence"]
    session_id: OpaqueId
    gen: LinkGeneration
    participants: Annotated[list[ParticipantPresence], Field(max_length=PRESENCE_MAX_PARTICIPANTS)]
    guests: GuestPresence


class GmSlotEvent(_EventBase):
    """One reveal slot changed (REVEAL-22, ADR RT-4). The GM's twin of
    ``GmAudioEvent``: it names the session, the link generation it was produced
    under (SEC-9) and the reveal epoch, because the GM's next Confirm must carry
    that number (REVEAL-13). ``live`` is ``None`` for a slot that was stopped."""

    event: Literal["slot"]
    session_id: OpaqueId
    gen: LinkGeneration
    reveal_epoch: RevealEpoch
    slot: RevealSlotRef
    seq: SlotSequence
    live: RevealLive | None

    @model_validator(mode="after")
    def _only_a_participant_waits_for_a_device(self) -> Self:
        if self.live is not None and self.live.pending_delivery and isinstance(self.slot, TableSlotRef):
            raise ValueError("only a participant slot can be waiting for a device")
        return self


class GmRevealSnapshotEvent(_EventBase):
    """The whole reveal picture in one frame (ADR RT-4), so a GM tab that has seen
    ``ready`` knows every slot and the epoch — and never reads missing state as
    *nothing revealed* (REVEAL-13)."""

    event: Literal["snapshot"]
    state: RevealState


class GmAssetEvent(_EventBase):
    """An asset changed state (ADR MS-3): the GM's `Still processing…` ends here."""

    event: Literal["asset"]
    asset: Asset


class GmReadyEvent(_EventBase):
    """The snapshot is complete; what follows is live (ADR RT-4). This is the
    boundary TABLE-7's *fresh snapshot* needs."""

    event: Literal["ready"]


class GmReconnectEvent(_EventBase):
    """The server is closing this stream on purpose (ADR RT-3); reopen with backoff."""

    event: Literal["reconnect"]


GmEvent = Annotated[
    ToolLaneEvent
    | EditLaneEvent
    | GmSessionEvent
    | GmAudioEvent
    | GmSlotEvent
    | GmRevealSnapshotEvent
    | PresenceEvent
    | GmAssetEvent
    | GmReadyEvent
    | GmReconnectEvent,
    Field(discriminator="event"),
]


def _ends_with_ready(frames: Sequence[Any]) -> None:
    """A snapshot ends with ``ready`` and holds no ``reconnect``: ``ready`` is the
    boundary a client trusts nothing before (TABLE-7), and a reconnect belongs to
    a stream, never to a resource."""
    if not frames or frames[-1].event != "ready":
        raise ValueError("a snapshot ends with ready")
    if any(frame.event == "reconnect" for frame in frames):
        raise ValueError("a snapshot never carries a reconnect")


def _one_reveal_picture_while_live(frames: Sequence[Any], *, live: bool) -> None:
    """Decision ADR RT-4: a snapshot is **complete** before ``ready``, so a client
    that has seen ``ready`` knows every slot it is entitled to — and never reads
    the absence of the picture as *nothing revealed* (REVEAL-13).

    A live channel therefore carries exactly one ``snapshot`` frame, and a channel
    with no live session carries none: there is no epoch and there are no slots to
    describe. That is why ``GmSnapshot``'s *no session running* and
    ``TableSnapshot``'s *inactive table* stay valid as they are (TABLE-9).
    """
    pictures = sum(1 for frame in frames if frame.event == "snapshot")
    if pictures != (1 if live else 0):
        raise ValueError("a live snapshot carries one reveal picture, and one with no session carries none")


class GmSnapshot(_Contract):
    """The GM channel read as a resource — a stream's opening frames, and the
    polling mode of ADR RT-9 — ending with ``ready``."""

    schema_version: SchemaVersion
    frames: Annotated[list[GmEvent], Field(min_length=1, max_length=GM_SNAPSHOT_MAX_FRAMES)]

    @model_validator(mode="after")
    def _complete(self) -> Self:
        _ends_with_ready(self.frames)
        sessions = [frame for frame in self.frames if frame.event == "session"]
        if len(sessions) > 1:
            raise ValueError("a snapshot describes one session")
        live = any(frame.session.state is SessionState.LIVE for frame in sessions)
        _one_reveal_picture_while_live(self.frames, live=live)
        if sessions and live:
            self._the_picture_is_of_the_session_beside_it(sessions[0].session)
        return self

    def _the_picture_is_of_the_session_beside_it(self, session: TableSession) -> None:
        """Decision ED-9: the reveal epoch is **per session**, so a picture from
        another session — or from a generation before a Rotate — is exactly the
        "number from last night" a Confirm must never be able to match. A GM tab
        that took its epoch from such a frame would compose a Confirm that is
        either a 409 forever or, worse, valid against the wrong session.
        """
        for frame in self.frames:
            if frame.event != "snapshot":
                continue
            if frame.state.session_id != session.session_id:
                raise ValueError("a reveal picture describes the session beside it")
            if frame.state.gen != session.gen:
                raise ValueError("a reveal picture is of the link generation beside it")


class TableSessionEvent(_EventBase):
    """A live session as a table client may know it: whether table audio is on
    (AUDIO-19) and this device's own role. The link generation a frame was
    produced under is the server's to check, never the client's to see (SEC-15)."""

    event: Literal["session"]
    audio: StrictBool
    role: TableRole


class TableInactiveEvent(_EventBase):
    """Ended, expired or rotated: one generic event, then the connection closes
    (TABLE-9, SEC-9). It never says which."""

    event: Literal["inactive"]


class TablePlaying(_Contract):
    """What a slot holds, as a table client sees it: a handle, never a title (AUDIO-29)."""

    asset: TableAssetRef
    started_at: Timestamp
    start_offset_ms: StartOffsetMs
    loop: StrictBool
    duration_ms: DurationMs

    @model_validator(mode="after")
    def _is_audio(self) -> Self:
        if self.asset.kind is not AssetKind.AUDIO:
            raise ValueError("a slot plays audio")
        return self


class TableAudioEvent(_EventBase):
    event: Literal["audio"]
    slot: AudioSlot
    seq: SlotSequence
    playing: TablePlaying | None

    @model_validator(mode="after")
    def _fits_its_slot(self) -> Self:
        if self.playing is not None:
            _playing_fits_its_slot(self.slot, self.playing.loop, self.playing.duration_ms)
        return self


class TableSlotName(str, Enum):
    """How a **table** client is told which region a projection belongs in.

    Deliberately *not* a ``RevealSlotRef``: a slot reference carries a
    participant id, and every table-side shape in this contract is id-free —
    ``TableRole`` is an enum, and ``ScreenMintAnswer`` carries a time alone.
    Which participant ``mine`` is, the server resolves from the table principal,
    "never from request fields"
    (eligibility ADR §4), so the id never has to be on the wire at all (SEC-15).

    It also carries no ``disclosure_id`` and no count: under owner decision O-3
    a private reveal may be one copy of several, and nothing a player's client
    receives may say so (REVEAL-24).
    """

    TABLE = "table"
    MINE = "mine"


class TableSlot(_Contract):
    """One slot as a table client sees it: where it goes, its sequence, and what
    it holds (ADR RT-4). ``content`` is ``None`` for a slot this device is
    entitled to and which is empty."""

    slot: TableSlotName
    seq: SlotSequence
    content: TableProjection | None


def _entitled_slots(slots: Sequence[TableSlot]) -> None:
    """Decision threat model §8.2: a table client is entitled to the table slot
    and, with the enrolled device credential, its own — and to nothing else.

    A slot it is *not* entitled to is **absent**, never marked: a marker would
    confirm the slot exists and that a private reveal is happening (WT-7, T-8).
    So the whole picture is one or two entries, the table one always present.
    """
    names = [slot.slot for slot in slots]
    if TableSlotName.TABLE not in names:
        raise ValueError("every table client is entitled to the table slot")
    if len(set(names)) != len(names):
        raise ValueError("a device holds one credential, so it has one of each slot")


class TableSlotEvent(_EventBase):
    """One reveal slot changed, as a table client is told it. The twin of
    ``TableAudioEvent``: no session id, no link generation, no epoch — nothing a
    table client has no use for (SEC-15, REVEAL-24)."""

    event: Literal["slot"]
    slot: TableSlotName
    seq: SlotSequence
    content: TableProjection | None


class TableRevealSnapshotEvent(_EventBase):
    """The whole picture this device is entitled to, in one frame (ADR RT-4): the
    table slot, and with the enrolled device credential its own."""

    event: Literal["snapshot"]
    slots: Annotated[list[TableSlot], Field(min_length=1, max_length=TABLE_EVENT_MAX_SLOTS)]

    @model_validator(mode="after")
    def _only_what_this_device_is_entitled_to(self) -> Self:
        _entitled_slots(self.slots)
        return self


class TableReadyEvent(_EventBase):
    event: Literal["ready"]


class TableReconnectEvent(_EventBase):
    event: Literal["reconnect"]


TableEvent = Annotated[
    TableSessionEvent
    | TableInactiveEvent
    | TableAudioEvent
    | TableSlotEvent
    | TableRevealSnapshotEvent
    | TableReadyEvent
    | TableReconnectEvent,
    Field(discriminator="event"),
]


def _the_role_decides_the_slots(frames: Sequence[Any], *, role: TableRole) -> None:
    """Decision threat model §8.2, ED-10: a private slot exists for this device
    only with the **enrolled device credential**, which is exactly what
    ``role == participant`` means on the wire.

    So a guest's resource holds no ``mine`` anywhere — not in the reveal
    picture and not as a later ``slot`` frame — and a participant's picture is
    exactly ``table`` and ``mine``: for an entitled device, *absent* and
    *present and empty* are different facts, and only the second is legal. This
    is the entitlement rule the family is built on, expressed where an emitter
    is checked against it (``1kg.7.2``), so a snapshot route that resolved a
    revoked device as a guest and still attached its slot cannot be emitted.
    """
    mine = [
        frame
        for frame in frames
        if (frame.event == "slot" and frame.slot is TableSlotName.MINE)
        or (frame.event == "snapshot" and any(slot.slot is TableSlotName.MINE for slot in frame.slots))
    ]
    if role is TableRole.GUEST and mine:
        raise ValueError("a guest is entitled to the table slot and nothing else")
    if role is TableRole.PARTICIPANT:
        pictures = [frame for frame in frames if frame.event == "snapshot"]
        if any(not any(slot.slot is TableSlotName.MINE for slot in picture.slots) for picture in pictures):
            raise ValueError("an enrolled device's picture holds its own slot, present and possibly empty")


def _the_table_is_live(frames: Sequence[Any]) -> bool:
    """The one liveness predicate for a table resource, read by every rule that
    needs it.

    Two facts, not one. ``TableSessionEvent`` exists only while live, so a
    ``session`` frame is *necessary*; but TABLE-9 makes ``inactive`` the frame a
    **dead** table sends, so an ``inactive`` frame anywhere in the list is
    decisive against it. Holding a session frame alone is not the test: a
    snapshot route answering a link the GM has just rotated (SEC-9, TABLE-13)
    builds the ``inactive`` frame and then appends the head frames it had
    buffered for the session it was serving — session frame included — and a
    "no session frame" predicate would read that resource as live and switch
    **every** table rule off, letting the projection travel in the reveal
    picture as readily as in a ``slot`` frame.

    Order carries no meaning here and neither does count: ``inactive`` says the
    table is dead wherever it sits and however often it is repeated.
    ``TableSnapshot._complete`` additionally refuses the combination outright —
    the two frames are mutually exclusive in a well-formed resource — but the
    refusal is the second line of defence, not the predicate.
    """
    return any(frame.event == "session" for frame in frames) and not any(
        frame.event == "inactive" for frame in frames
    )


def _a_dead_resource_shows_nothing(frames: Sequence[Any], *, live: bool) -> None:
    """Decisions REVEAL-17 and AE-51: ending, expiring or rotating a link
    **clears every projection**, so a resource that is not live (``_the_table_is_live``)
    shows nothing at all.

    ``_one_reveal_picture_while_live`` says that of the picture; this says it of
    the incremental ``slot`` frames, which are the other half of the frames that
    can carry a projection — from the *same* liveness, computed once in
    ``_complete``. Without it ``[inactive, slot(mine, …), ready]`` would be
    emittable, and a snapshot route answering a rotated link (SEC-9, TABLE-13)
    could still attach the slots it had buffered to a device whose session is
    dead. A dead resource carries no role either, so
    ``_the_role_decides_the_slots`` never runs over it: ``mine`` is refused here
    rather than left unchecked.

    An *empty* ``table`` slot frame is the permitted half and stays emittable:
    ``[inactive, slot(table, …, content=None), ready]`` reports that a region
    holds nothing, which is what a cleared table is.
    """
    if live:
        return
    for frame in frames:
        if frame.event != "slot":
            continue
        if frame.slot is TableSlotName.MINE:
            raise ValueError("a dead resource carries no private slot")
        if frame.content is not None:
            raise ValueError("a dead resource shows nothing")


class TableSnapshot(_Contract):
    """The table channel read as a resource: the session, one audio frame per
    slot, later the reveal slots, then ``ready`` (ADR RT-4, RT-9)."""

    schema_version: SchemaVersion
    frames: Annotated[list[TableEvent], Field(min_length=1, max_length=TABLE_SNAPSHOT_MAX_FRAMES)]

    @model_validator(mode="after")
    def _complete(self) -> Self:
        _ends_with_ready(self.frames)
        sessions = [frame for frame in self.frames if frame.event == "session"]
        if len(sessions) > 1:
            # Two session frames could disagree about the role, and a reader that
            # took the first would read a different resource from one that took
            # the last. One frame, one answer.
            raise ValueError("a snapshot describes one session")
        # One notion of liveness, computed once and handed to every rule that
        # needs it — the predicate, not a re-derivation, is what each rule reads.
        live = _the_table_is_live(self.frames)
        _one_reveal_picture_while_live(self.frames, live=live)
        _a_dead_resource_shows_nothing(self.frames, live=live)
        if sessions and not live:
            # The projection rules above have already cleared this resource of
            # anything it could show; what is left is the contradiction itself,
            # and an emitter that builds it has confused two generations of the
            # same link (SEC-9, TABLE-13). Refused rather than normalised, so
            # ``1kg.7.2`` learns of it here instead of on a player's screen.
            raise ValueError("a resource is inactive or it has a session, never both")
        if live:
            _the_role_decides_the_slots(self.frames, role=sessions[0].role)
        return self


# ── The conversation family (1kg.2.4) ────────────────────────────────────────
#
# A conversation's identity and metadata, served by ``service/conversations_api.py``.
# What a conversation says and when is the timeline family's; this family is the
# index a sidebar is built from. The owner, the model-routing strategy, its alias
# and the catalog revision are never on the wire (owner decision D-9): the owner
# is the session, and the strategy is ``/chat``'s own, bound first-writer-wins.

#: A page of the owner's index. The store clamps to the same number
#: (``service.conversation_store.LIMIT_MAX``); a test holds the two together.
CONVERSATION_PAGE_MAX_ITEMS = 100
#: 0006's CHECK, in code points on both sides (``service.conversation_store.TITLE_MAX_CHARS``).
CONVERSATION_TITLE_MAX_CHARS = 200

def _a_conversation_title(value: str) -> str:
    """A title as a request sends it: trimmed as the client trims, then 1 to 200
    code points, held to one line (:func:`_one_line` — a title is not the place
    for a multi-line prose field's line breaks), with none of
    :data:`REFUSED_TEXT_CODE_POINTS` left inside either — the one shared
    stored-text rule (lead ruling of 2026-09-21), not a title-only list. Ruling
    A2-9 originally gave titles their own, narrower ``REFUSED_IN_A_TITLE``;
    agent-forge-harness-644 retired it, since a conversation title is stored
    text (0006 ``conversations.title``) like any other :func:`check_plain_text`
    refuses, and a second opinion here could only drift from the first. The
    one-line-plus-plain-text composition below mirrors ``ui/src/gm/contracts.ts``'s
    ``plainOneLine`` (a cue's title and the like). The trimmed value is what is
    stored. The refusal names the field, never the title."""
    trimmed = trim(value)
    if not 1 <= len(trimmed) <= CONVERSATION_TITLE_MAX_CHARS:
        raise ValueError(f"a title is 1 to {CONVERSATION_TITLE_MAX_CHARS} characters after trimming")
    return check_plain_text(_one_line(trimmed))


#: What a client may send as a title.
ConversationTitleRequest = Annotated[WireText, AfterValidator(_a_conversation_title)]
#: What the server answers with: the stored value, read tolerantly — bounded, but
#: with no trim rule, because a response carries what is stored (ruling A2-9).
ConversationTitle = Annotated[
    str, StringConstraints(strict=True, min_length=1, max_length=CONVERSATION_TITLE_MAX_CHARS)
]


class Conversation(_Contract):
    """One conversation's metadata. Every key is present; what a row never
    recorded is ``null`` (*Not recorded*) — which is every one of these for a
    conversation that existed before this family did."""

    schema_version: SchemaVersion
    conversation_id: OpaqueId
    campaign_id: OpaqueId | None
    title: ConversationTitle | None
    #: The channel the conversation was started in, bound once. ``None`` for a
    #: conversation whose channel was never recorded.
    started_mode: ChatMode | None
    created_at: Timestamp
    #: Moves on a metadata change, never on a chat turn (ruling R-2).
    updated_at: Timestamp | None
    archived_at: Timestamp | None


class ConversationPage(_Contract):
    """The owner's index, newest metadata first. No filter is echoed back."""

    schema_version: SchemaVersion
    items: Annotated[list[Conversation], Field(max_length=CONVERSATION_PAGE_MAX_ITEMS)]
    #: Required: the end of the list is ``None``, never a missing key.
    next_cursor: Cursor | None


class ConversationCreateRequest(_Contract):
    """``POST /conversations``. The server mints the id and the owner is the
    session: there is no claim (threat model §8.1) and no ``command_id``
    (ruling 2.4#5)."""

    schema_version: SchemaVersion
    started_mode: ChatMode
    campaign_id: OpaqueId | None = None
    title: ConversationTitleRequest | None = None

    @field_validator("campaign_id")
    @classmethod
    def _a_campaign_thread_is_a_gm_thread(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Ruling A2-10. It depends on nothing but the body, so it is a body
        validation and answers before any resource is looked at."""
        mode = info.data.get("started_mode")
        if value is not None and mode is not None and mode is not ChatMode.gm:
            raise ValueError("a conversation inside a campaign is started in gm")
        return value


class ConversationPatchRequest(_Contract):
    """``PATCH /conversations/{id}``: rename, archive, unarchive, link an
    uncampaigned conversation to a campaign, bind the channel. At least one key,
    and **none is nullable**: moving a conversation between campaigns, or
    unlinking one, is not in v1 (requirement 6)."""

    schema_version: SchemaVersion
    title: ConversationTitleRequest | None = None
    archived: StrictBool | None = None
    campaign_id: OpaqueId | None = None
    started_mode: ChatMode | None = None

    @field_validator("title", "archived", "campaign_id", "started_mode", mode="before")
    @classmethod
    def _sent_means_a_value(cls, value: object) -> object:
        # A "before" validator runs only for a key that was sent, so a key left
        # out keeps its ``None`` default while a ``null`` that was sent is refused.
        if value is None:
            raise ValueError("send a value, or leave the key out")
        return value

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        if not self.model_fields_set - {"schema_version"}:
            raise ValueError("a patch names at least one of title, archived, campaign_id and started_mode")
        return self

    @model_serializer(mode="wrap")
    def _only_what_was_sent(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """A patch is emitted as it was sent. The defaults are ``None`` only so
        that a key can be left out; written back as ``null`` they would be the
        very nulls this model refuses, and the client refuses them too (the
        differential fuzz's emission check found it)."""
        emitted: dict[str, Any] = handler(self)
        return {key: value for key, value in emitted.items() if key in self.model_fields_set}


# ── Campaigns and seats (1kg.2.2) ────────────────────────────────────────────
#
# A GM's campaigns and the seats at their table (`/campaigns`), and an account's
# own side of it (`/seats`): the offers made to its verified address and the
# seats it holds. No numeric account id is on the wire anywhere in this family
# (SEC-50(1)), and nothing on the account side carries an address, a campaign
# owner or a participant id (SEC-43, SEC-50(4)).

#: A page of any list in this family.
CAMPAIGN_PAGE_MAX_ITEMS = 50
#: 0004's CHECK on `campaigns.name`, in code points on both sides.
CAMPAIGN_NAME_MAX_CHARS = 120
#: 0004's CHECK on `participants.alias` (`participant_store.ALIAS_MAX_CHARS`).
SEAT_ALIAS_MAX_CHARS = 40
#: 0012's CHECK on `seat_offers.address`, and `service/models.py`'s
#: `MAX_EMAIL_LENGTH` (RFC 5321's practical maximum).
EMAIL_MIN_CHARS = 3
EMAIL_MAX_CHARS = 254
#: `service/models.py`'s `MAX_PASSWORD_LENGTH`.
PASSWORD_MAX_CHARS = 1024
#: 0013's CHECK on `campaigns.tone`, the card's tone line (bead cfx).
CAMPAIGN_TONE_MAX_CHARS = 80
#: The most seats a campaign holds, open, offered and accepted alike: the cap
#: `service/campaigns_api.py` enforces under the campaign lock (SEC-50(3)).
CAMPAIGN_SEATS_MAX = 40


def is_email_shaped(value: str) -> bool:
    """The one-line structural rule of ``service/models.py::_validate_email``,
    restated (bead 1kg.2.2, L-7): an ``@`` that is neither first nor last, and
    no U+0020 space. Restated rather than called, because that function is
    private to its module and strips with Python's ``str.strip``, whose set is
    not the wire's ``trim``; ``isEmailShaped`` in ``contracts.ts`` is its twin.
    Deliverability is never judged — the verified address is the trust anchor."""
    return "@" in value and not value.startswith("@") and not value.endswith("@") and " " not in value


def _stored_request_text(value: str, *, low: int, high: int, what: str) -> str:
    """Trimmed as the client trims, bounded in code points, and plain text
    (``check_plain_text``). The trimmed value is what is stored. A refusal names
    the rule, never the value."""
    trimmed = trim(value)
    if not low <= len(trimmed) <= high:
        raise ValueError(f"{what} is {low} to {high} characters after trimming")
    check_plain_text(trimmed)
    return trimmed


def _a_campaign_name(value: str) -> str:
    return _stored_request_text(value, low=1, high=CAMPAIGN_NAME_MAX_CHARS, what="a campaign name")


def _a_campaign_tone(value: str) -> str:
    return _stored_request_text(value, low=1, high=CAMPAIGN_TONE_MAX_CHARS, what="a tone line")


def _a_seat_alias(value: str) -> str:
    """The contract's half of an alias. The server's ``check_alias`` is
    stricter still (NFC, collapsed whitespace, no invisible characters) and
    refuses the rest with the same 422 before any statement."""
    return _stored_request_text(value, low=1, high=SEAT_ALIAS_MAX_CHARS, what="an alias")


def _an_email_address(value: str) -> str:
    trimmed = _stored_request_text(value, low=EMAIL_MIN_CHARS, high=EMAIL_MAX_CHARS, what="an address")
    if not is_email_shaped(trimmed):
        raise ValueError("an address has an @ that is neither first nor last, and no space")
    return trimmed


def _a_password(value: SecretStr) -> SecretStr:
    """Well-formed text, as every string the server hashes must be: argon2
    encodes it as UTF-8, which cannot carry a lone surrogate. The refusal names
    the rule and never the value."""
    _well_formed(value.get_secret_value())
    return value


#: What a client may send as a campaign's name; what the server answers with is
#: read as stored — bounded, with no trim rule.
CampaignNameRequest = Annotated[WireText, AfterValidator(_a_campaign_name)]
CampaignName = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=CAMPAIGN_NAME_MAX_CHARS)]
CampaignToneRequest = Annotated[WireText, AfterValidator(_a_campaign_tone)]
CampaignTone = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=CAMPAIGN_TONE_MAX_CHARS)]
#: A Material Symbols name, the tool registry's icon rule. The server picks one
#: per campaign from a palette it may extend, so the wire bounds the shape and
#: names no list (`service/campaign_summary_store.py`, AVATAR_ICONS).
AvatarIcon = Annotated[str, StringConstraints(strict=True, pattern=r"^[a-z0-9_]{1,40}$")]
SeatCount = Annotated[WireInt, Field(ge=0, le=CAMPAIGN_SEATS_MAX)]
SeatAliasRequest = Annotated[WireText, AfterValidator(_a_seat_alias)]
SeatAlias = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=SEAT_ALIAS_MAX_CHARS)]
EmailAddress = Annotated[WireText, AfterValidator(_an_email_address)]
StoredEmailAddress = Annotated[
    str, StringConstraints(strict=True, min_length=EMAIL_MIN_CHARS, max_length=EMAIL_MAX_CHARS)
]


class SeatStatus(str, Enum):
    """A seat as its GM sees it, derived by one function in both worlds
    (``service.seat_offer_store.seat_status``). The wording a GM reads is the
    design lane's; these are the states."""

    OPEN = "open"
    OFFERED = "offered"
    NOT_ACCEPTED = "not_accepted"
    AWAITING_CONFIRMATION = "awaiting_confirmation"
    CONFIRMED = "confirmed"
    REMOVED = "removed"


class GameSystem(str, Enum):
    """The rules a campaign is played under: the card's system chip. One value,
    because the service answers from the D&D 5e books alone (0013's CHECK)."""

    DND5E = "dnd5e"


class AvatarTone(str, Enum):
    """A campaign avatar's colour family: the spec's two card tones."""

    EMBER = "ember"
    GOLD = "gold"


class CampaignBadge(str, Enum):
    """The one badge a card carries, or none — which means idle (bead cfx).
    ``live``: a table session is running now. ``ready``: the next session has
    prepared material waiting (interactions ADR §19 A-31)."""

    LIVE = "live"
    READY = "ready"


class Campaign(_Contract):
    """One of the GM's campaigns. Every key is present; ``archived_at`` is
    ``null`` for a campaign in use. The owner is the session and is never on the
    wire.

    The card's facts (bead cfx) ride on every answer that carries a campaign:
    what the GM states — ``tone`` (optional), ``game_system``, ``concluded_at``
    — and what the server derives at read time: the avatar, the badge, the seat
    count, ``last_activity_at`` (the latest of a session played, a document
    edited and a GM turn, never before ``created_at``), ``last_played_at``
    (``null`` until the table first meets) and ``dormant``. Concluded is not
    archived: a concluded campaign keeps its seats, documents and table."""

    schema_version: SchemaVersion
    campaign_id: OpaqueId
    name: CampaignName
    created_at: Timestamp
    updated_at: Timestamp
    archived_at: Timestamp | None
    concluded_at: Timestamp | None
    tone: CampaignTone | None
    game_system: GameSystem
    avatar_icon: AvatarIcon
    avatar_tone: AvatarTone
    badge: CampaignBadge | None
    seat_count: SeatCount
    last_activity_at: Timestamp
    last_played_at: Timestamp | None
    dormant: StrictBool


class CampaignPage(_Contract):
    """The GM's campaigns, newest first. A short page is not the end of the
    list; only a ``null`` cursor is."""

    schema_version: SchemaVersion
    items: Annotated[list[Campaign], Field(max_length=CAMPAIGN_PAGE_MAX_ITEMS)]
    next_cursor: Cursor | None


class CampaignCreateRequest(_Contract):
    """``POST /campaigns``: the caller becomes its GM (D-5). No ``command_id``:
    a retried create makes a second campaign, which archive recovers. Only a
    name is required (§12.2); a tone line is optional (§19 A-31)."""

    schema_version: SchemaVersion
    name: CampaignNameRequest
    tone: CampaignToneRequest | None = None


class CampaignPatchRequest(_Contract):
    """``PATCH /campaigns/{id}``: rename, archive, restore, and set the tone
    line. At least one key. ``name`` and ``archived`` are never ``null``;
    ``tone: null`` clears the tone line, which is how a line is removed."""

    schema_version: SchemaVersion
    name: CampaignNameRequest | None = None
    archived: StrictBool | None = None
    tone: CampaignToneRequest | None = None

    @field_validator("name", "archived", mode="before")
    @classmethod
    def _sent_means_a_value(cls, value: object) -> object:
        if value is None:
            raise ValueError("send a value, or leave the key out")
        return value

    @model_validator(mode="after")
    def _changes_something(self) -> Self:
        if not self.model_fields_set - {"schema_version"}:
            raise ValueError("a patch names at least one of name, archived and tone")
        return self

    @model_serializer(mode="wrap")
    def _only_what_was_sent(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        emitted: dict[str, Any] = handler(self)
        return {key: value for key, value in emitted.items() if key in self.model_fields_set}


class Seat(_Contract):
    """A seat as its GM sees it. ``address`` is the latest offer's address as
    the GM typed it — for an accepted seat, the verified address the account
    accepted under, up to ASCII case (SEC-50(4), (5)) — and ``null`` for a seat
    never offered. There is no account id (SEC-50(1))."""

    schema_version: SchemaVersion
    participant_id: OpaqueId
    alias: SeatAlias
    status: SeatStatus
    address: StoredEmailAddress | None
    created_at: Timestamp
    offered_at: Timestamp | None
    offer_expires_at: Timestamp | None
    accepted_at: Timestamp | None
    confirmed_at: Timestamp | None
    removed_at: Timestamp | None


class SeatPage(_Contract):
    """A campaign's seats, oldest first."""

    schema_version: SchemaVersion
    items: Annotated[list[Seat], Field(max_length=CAMPAIGN_PAGE_MAX_ITEMS)]
    next_cursor: Cursor | None


class SeatCreateRequest(_Contract):
    """``POST /campaigns/{id}/participants``: an open seat. A retried add of
    the same alias is ``409 alias_taken``, its defined behaviour."""

    schema_version: SchemaVersion
    alias: SeatAliasRequest


class SeatOfferRequest(_Contract):
    """``POST …/participants/{id}/offer``: an ADDRESS, never an account
    (SEC-50(1)). The answer is ``204`` whatever the address holds."""

    schema_version: SchemaVersion
    email: EmailAddress


class _ReauthenticatedRequest(_Contract):
    """An SEC-40 password is write-only and excluded from representations."""

    schema_version: SchemaVersion
    password: Annotated[SecretStr, Field(min_length=1, max_length=PASSWORD_MAX_CHARS), AfterValidator(_a_password)]


class SeatRemoveRequest(_ReauthenticatedRequest):
    """Remove a campaign seat after checking the owner's current password."""


class CampaignDeleteRequest(_ReauthenticatedRequest):
    """Permanently delete the campaign named by the path and its owned contents."""


class ArchivedDeleteRequest(_ReauthenticatedRequest):
    """Write-only reauthentication body for deleting an archived resource."""


class DocumentDeleteRequest(ArchivedDeleteRequest):
    """``POST /campaigns/{id}/documents/{id}/delete``: deleting a document takes
    its whole history with it and cannot be undone, so it asks for the password
    again (SEC-40; the 1kg.5.2 brief's I-13). Write-only, hidden from ``repr``,
    never echoed."""


class SeatOffer(_Contract):
    """An offer as its invitee sees it: what the GM wrote and chose to send, and
    nothing that names the GM's account, the campaign's id or the seat's
    (SEC-50(4))."""

    schema_version: SchemaVersion
    offer_id: OpaqueId
    campaign_name: CampaignName
    alias: SeatAlias
    offered_at: Timestamp
    expires_at: Timestamp


class SeatOfferPage(_Contract):
    """The offers made to the caller's verified address, newest first."""

    schema_version: SchemaVersion
    items: Annotated[list[SeatOffer], Field(max_length=CAMPAIGN_PAGE_MAX_ITEMS)]
    next_cursor: Cursor | None


class SeatDeclineRequest(_Contract):
    """``POST /seats/offers/{id}/decline``; ``block`` also refuses every later
    offer from that GM, silently."""

    schema_version: SchemaVersion
    block: StrictBool


class PlayerSeat(_Contract):
    """One of the caller's own seats. ``campaign_id`` is what the table address
    will name (SEC-43); a participant id never reaches a table client.

    The seated card's facts (bead cfx) are the table's and nothing more: the
    GM's tone line and system, the avatar, whether the campaign is concluded,
    when the table last met and whether it is meeting now. Nothing about other
    players — no seat count, no other seat — and no signal of the GM's private
    prep: no READY, no last-edit time."""

    schema_version: SchemaVersion
    campaign_id: OpaqueId
    campaign_name: CampaignName
    alias: SeatAlias
    accepted_at: Timestamp
    confirmed: StrictBool
    tone: CampaignTone | None
    game_system: GameSystem
    avatar_icon: AvatarIcon
    avatar_tone: AvatarTone
    concluded: StrictBool
    last_played_at: Timestamp | None
    live: StrictBool


class PlayerSeatPage(_Contract):
    """The caller's seats, newest acceptance first."""

    schema_version: SchemaVersion
    items: Annotated[list[PlayerSeat], Field(max_length=CAMPAIGN_PAGE_MAX_ITEMS)]
    next_cursor: Cursor | None


# ── Named groups (btb) ───────────────────────────────────────────────────────
#
# A GM's named groups of seats (owner decision O-3; shared eligibility ADR ED-4,
# ED-12, ED-13, ED-15), served by `btb`'s GM routes under
# `/campaigns/{id}/groups`. A group's name and its members are GM-only: no
# table-side shape carries either, and the audience a table sees never names a
# group (ED-15, REVEAL-24). A group is a label, **not an audience**: its members
# include seats the GM has not confirmed, so whatever delivers to a group's
# members applies SEC-50(5) seat by seat.

#: 0019's CHECK on `groups.name`, and ``eligibility_store.check_group_name``'s bound.
GROUP_NAME_MAX_CHARS = 40
#: ``eligibility_store.GROUPS_PER_CAMPAIGN_MAX``: one page holds every live group.
GROUP_PAGE_MAX_ITEMS = 50


def _a_group_name(value: str) -> str:
    """The contract's half of a group name. The server's ``check_group_name``
    (the alias rules) is stricter still and refuses the rest with the same 422
    before any statement."""
    return _stored_request_text(value, low=1, high=GROUP_NAME_MAX_CHARS, what="a group name")


def _distinct_members(ids: list[str]) -> list[str]:
    """A group holds a seat once. Not ``_distinct_ids``: that one words a
    recipient list, and a group's members are not recipients."""
    if len(set(ids)) != len(ids):
        raise ValueError("a group names each seat once")
    return ids


#: What a client may send as a group's name; what the server answers with is
#: read as stored — bounded, with no trim rule.
GroupNameRequest = Annotated[WireText, AfterValidator(_a_group_name)]
GroupName = Annotated[str, StringConstraints(strict=True, min_length=1, max_length=GROUP_NAME_MAX_CHARS)]


class Group(_Contract):
    """A GM's named group of seats. GM-only: never on a table channel (SEC-44).

    ``member_ids`` are the seats in it that are not removed, distinct, ascending
    by code point. They include seats that are open, offered, or accepted and
    not yet confirmed, so they are **not recipients**: a consumer that delivers
    to them applies SEC-50(5) and A-27 per seat. No campaign id and no removed
    state: a removed group is never listed, and is never restored."""

    schema_version: SchemaVersion
    group_id: OpaqueId
    name: GroupName
    member_ids: Annotated[list[OpaqueId], Field(max_length=CAMPAIGN_SEATS_MAX), AfterValidator(_distinct_members)]
    created_at: Timestamp
    updated_at: Timestamp


class GroupPage(_Contract):
    """The campaign's live groups, by the name's fold, then id. One page:
    ``next_cursor`` is always ``null`` today, and the key stays so that paging
    can arrive without a version bump."""

    schema_version: SchemaVersion
    items: Annotated[list[Group], Field(max_length=GROUP_PAGE_MAX_ITEMS)]
    next_cursor: Cursor | None


class GroupCreateRequest(_Contract):
    """``POST /campaigns/{id}/groups``: an empty group. Keyed: live names are
    unique, so an unkeyed retry of a create that landed would be ``409
    group_name_taken``. A repeat of the key answers the group it made, whatever
    name the repeat sends. Members are added one by one, each its own change."""

    schema_version: SchemaVersion
    command_id: CommandId
    name: GroupNameRequest


class GroupPatchRequest(_Contract):
    """``PATCH /campaigns/{id}/groups/{group_id}``: a rename, and only that.
    Removal is its own route and cannot be undone, so there is no archive."""

    schema_version: SchemaVersion
    name: GroupNameRequest


class CharacterSheetLink(_Contract):
    """``GET /campaigns/{id}/documents/{id}/link`` (q156): the seat a character
    sheet is linked to, or null. The link survives the seat's removal (AUD-16),
    so ``participant_id`` may name a removed seat; ``seat_active`` says whether
    it is live, which is when REVEAL-4 seeds from it (B-3). GM-only, never on a
    table channel. Ids only: no alias, no document content."""

    schema_version: SchemaVersion
    document_id: OpaqueId
    participant_id: OpaqueId | None
    seat_active: StrictBool

    @model_validator(mode="after")
    def _active_needs_a_seat(self) -> Self:
        if self.participant_id is None and self.seat_active:
            raise ValueError("an unlinked sheet has no active seat")
        return self


#: Name → validator, in the order ``contracts/workbench/v1/schemas.json`` lists them.
CONTRACT_SCHEMAS: dict[str, TypeAdapter[Any]] = {
    "Timestamp": TypeAdapter(Timestamp, config=_HIDE_INPUT),
    "ErrorBody": TypeAdapter(ErrorBody),
    "ToolInvocationRequest": TypeAdapter(ToolInvocationRequest),
    "ToolSuggestion": TypeAdapter(ToolSuggestion),
    "DocumentLink": TypeAdapter(DocumentLink),
    "AssetRef": TypeAdapter(AssetRef),
    "ToolResult": TypeAdapter(ToolResult, config=_HIDE_INPUT),
    "ToolInvocation": TypeAdapter(ToolInvocation),
    "DocumentVersion": TypeAdapter(DocumentVersion),
    "Document": TypeAdapter(Document),
    "DocumentVersionSnapshot": TypeAdapter(DocumentVersionSnapshot),
    "DocumentHistoryPage": TypeAdapter(DocumentHistoryPage),
    "FieldPatchRequest": TypeAdapter(FieldPatchRequest),
    "DocumentCreateRequest": TypeAdapter(DocumentCreateRequest),
    "RestoreRequest": TypeAdapter(RestoreRequest),
    "BibliographyAttachRequest": TypeAdapter(BibliographyAttachRequest),
    "DocumentDeleteRequest": TypeAdapter(DocumentDeleteRequest),
    "CampaignDeleteRequest": TypeAdapter(CampaignDeleteRequest),
    "EditRequest": TypeAdapter(EditRequest),
    "EditRetryRequest": TypeAdapter(EditRetryRequest),
    "EditInvocation": TypeAdapter(EditInvocation),
    "LibraryQuery": TypeAdapter(LibraryQuery),
    "LibraryPage": TypeAdapter(LibraryPage),
    "TimelineEntry": _ENTRY_ADAPTER,
    "TimelinePage": TypeAdapter(TimelinePage),
    "AssetCreateRequest": TypeAdapter(AssetCreateRequest),
    "Asset": TypeAdapter(Asset),
    "TableAssetRef": TypeAdapter(TableAssetRef),
    "Cue": TypeAdapter(Cue),
    "CueCreateRequest": TypeAdapter(CueCreateRequest),
    "CueAttachRequest": TypeAdapter(CueAttachRequest),
    "ImageAttachRequest": TypeAdapter(ImageAttachRequest),
    "CueRenameRequest": TypeAdapter(CueRenameRequest),
    "CueListQuery": TypeAdapter(CueListQuery),
    "CuePage": TypeAdapter(CuePage),
    "CuePlayRequest": TypeAdapter(CuePlayRequest),
    "CueStopRequest": TypeAdapter(CueStopRequest),
    "AudioSettingsRequest": TypeAdapter(AudioSettingsRequest),
    "AudioSettingsAnswer": TypeAdapter(AudioSettingsAnswer),
    "TablePresenceRequest": TABLE_PRESENCE_REQUEST,
    "TablePresenceRegistration": TypeAdapter(TablePresenceRegistration),
    "TableSession": TypeAdapter(TableSession),
    "TableSessionRequest": TypeAdapter(TableSessionRequest),
    "TableSessionAnswer": TypeAdapter(TableSessionAnswer),
    "ScreenMintRequest": TypeAdapter(ScreenMintRequest),
    "ScreenMintAnswer": TypeAdapter(ScreenMintAnswer),
    "TableLeaveRequest": TypeAdapter(TableLeaveRequest),
    "TableIdentity": TypeAdapter(TableIdentity),
    "TableSnapshotQuery": TypeAdapter(TableSnapshotQuery),
    "Capabilities": TypeAdapter(Capabilities),
    "RevealAudience": TypeAdapter(RevealAudience, config=_HIDE_INPUT),
    "RevealSlotRef": TypeAdapter(RevealSlotRef, config=_HIDE_INPUT),
    "RevealRequest": TypeAdapter(RevealRequest),
    "PlayerDocumentCopyRequest": TypeAdapter(PlayerDocumentCopyRequest),
    "PlayerDocumentCopy": TypeAdapter(PlayerDocumentCopy),
    "RevealStopRequest": TypeAdapter(RevealStopRequest, config=_HIDE_INPUT),
    "RevealLive": TypeAdapter(RevealLive),
    "RevealState": TypeAdapter(RevealState),
    "RevealAnswer": TypeAdapter(RevealAnswer),
    "TableProjection": TypeAdapter(TableProjection),
    "GmEvent": TypeAdapter(GmEvent, config=_HIDE_INPUT),
    "TableEvent": TypeAdapter(TableEvent, config=_HIDE_INPUT),
    "GmSnapshot": TypeAdapter(GmSnapshot),
    "TableSnapshot": TypeAdapter(TableSnapshot),
    "Conversation": TypeAdapter(Conversation),
    "ConversationPage": TypeAdapter(ConversationPage),
    "ConversationCreateRequest": TypeAdapter(ConversationCreateRequest),
    "ConversationPatchRequest": TypeAdapter(ConversationPatchRequest),
    "Campaign": TypeAdapter(Campaign),
    "CampaignPage": TypeAdapter(CampaignPage),
    "CampaignCreateRequest": TypeAdapter(CampaignCreateRequest),
    "CampaignPatchRequest": TypeAdapter(CampaignPatchRequest),
    "Seat": TypeAdapter(Seat),
    "SeatPage": TypeAdapter(SeatPage),
    "SeatCreateRequest": TypeAdapter(SeatCreateRequest),
    "SeatOfferRequest": TypeAdapter(SeatOfferRequest),
    "SeatRemoveRequest": TypeAdapter(SeatRemoveRequest),
    "SeatOffer": TypeAdapter(SeatOffer),
    "SeatOfferPage": TypeAdapter(SeatOfferPage),
    "SeatDeclineRequest": TypeAdapter(SeatDeclineRequest),
    "PlayerSeat": TypeAdapter(PlayerSeat),
    "PlayerSeatPage": TypeAdapter(PlayerSeatPage),
    "Group": TypeAdapter(Group),
    "GroupPage": TypeAdapter(GroupPage),
    "GroupCreateRequest": TypeAdapter(GroupCreateRequest),
    "GroupPatchRequest": TypeAdapter(GroupPatchRequest),
    "CharacterSheetLink": TypeAdapter(CharacterSheetLink),
}
