"""Documents, their versions, and per-field concurrency (1kg.5.1, slice A).

A document is one of the GM Workbench's eight kinds of page: a flat bag of
field values (`data`), a history of versions behind it, and the two counters
that keep two browsers from overwriting each other.

**The two counters are not the same thing** (CANVAS-34). `write_revision` is
the concurrency token: every committed write advances it by one, and
`field_revisions` records, per top-level key, which write last touched that key
(CANVAS-19). A version `number` is history: consecutive from 1, never reused,
never renumbered. Neither can be derived from the other, which is why both are
stored.

**Sealed means immutable; open means staging** (CANVAS-34). A burst of GM
autosaves accumulates into ONE open working version, rewritten in place, so a
document does not grow a whole-document snapshot per pause. That version is
sealed by another author's write, by ten minutes of idleness, or by an explicit
`seal(...)` — which is the primitive the route events of CANVAS-34 (closing the
canvas, starting an AI edit, opening the reveal sheet or an export dialog) call.
There is no timer, no job and no background sealer: every mutator that writes a
timestamp takes `now`, so the rule is deterministic and a test needs no sleep.
Once sealed a version never changes again — every `UPDATE` against
`campaign.document_versions` here carries `AND sealed_at IS NULL`, and this
module runs no `DELETE` against that table at all.

**Ownership is in the query** (`docs/migrations.md` section 4, SEC-2). Every
statement names the **campaign** in the same statement as the row, and every
statement that touches a version joins through `campaign.documents` and binds
the campaign there — so a document of another GM's campaign, and a version of
one, are indistinguishable from rows that do not exist. A missing or foreign
parent is `MissingParent`, raised from a `WHERE EXISTS` guard rather than from a
caught foreign-key violation, so the transaction stays usable.

**The store validates on write and never on read** (requirement 3, SEC-33). It
calls `workbench_contracts.check_fields(..., whole=True)` on the **merged**
document before it commits — a check that lives only in a route is a check a
route can forget — and it compares the row's stored `type_version` against
`DOC_TYPE_VERSION` itself first, so a stale type is the named `StaleTypeVersion`
rather than a Pydantic error code a caller would have to string-match. Refusing
is the fail-closed answer. On the way out it returns `data` as a plain `dict`
exactly as stored and constructs no wire model: building `Document`,
`DocumentVersion` and friends, and answering a stored key the type no longer
declares, are `1kg.5.2`'s and `1kg.5.7`'s.

**Nothing about visibility is stored here** (ED-6). No mask, no revealed flag,
no class, no audience, no disclosure, no pin, no slot. A reveal's pin lives on
`1kg.7.1`'s slot row and references `(document_id, number)` from here.

**Private text** (SEC-20). A field value, a version summary, and the `name_key`
and `search_key` folded from field text are private text. They live in this
module and in the database, and nowhere else: every record that can hold one
hides it from `repr()` — a traceback prints every `repr()` on the way out — and
every refusal names the **field**, never the value.

**Slice B adds the rest of the aggregate's life.** `list_documents` is the
library (LIB-20 to LIB-23): one campaign, a category as a set of types, Recent
or Name A-Z in the library indexes' own order, Active or Archived, a search
folded as the stored key is and matched with `strpos`, keyset pages anchored on
a document id. "Restore" means two things and both are here: `restore` appends
a version equal to an earlier one (CANVAS-26), and `set_archived(archived=False)`
brings an archived document back (LIB-16); neither brings back a reveal.
`delete` is LIB-18's hard delete, the one `DELETE` in this module. The
character-sheet link's two primitives, and `sheet_for_participant`, hold the
document row and only read the seat. **None of them takes the campaign lock or
advances the authorisation revision**: the two-step orchestration around
archive, delete and unlink (RQ-5, RQ-7) is `1kg.5.2`'s and `1kg.2.2`'s.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, LiteralString, Protocol

import psycopg
from pydantic import TypeAdapter

from . import campaign_identity as ident
from .asset_attachment_intents import claim_twin_attachment
from .campaign_store import (
    CampaignStoreError,
    MissingParent,
    Staging,
    fake,
    now_or,
    pg,
    shared_rows,
)
from .db import AdvisoryLock, InMemoryDatabase, InMemoryTransaction, UnitOfWork
from .participant_store import Participant
from .workbench_contracts import (
    DOC_TYPE_VERSION,
    HISTORY_PAGE_MAX_ITEMS,
    LIBRARY_PAGE_MAX_ITEMS,
    SEARCH_MAX_CHARS,
    TEXT_FIELD_MAX_CHARS,
    VERSION_NUMBER_MAX,
    WRITE_REVISION_MAX,
    Author,
    Bibliography,
    DocumentTypeId,
    LibrarySort,
    check_fields,
    check_stored_text,
)

#: CANVAS-34's "ten minutes idle": a write that arrives this long or longer
#: after the open version's `updated_at` seals it and starts a new one. One
#: named constant, because the rule is stated once in the record and a second
#: spelling of it is a second thing to keep in step.
SEAL_IDLE_S = 600

#: The bounds `0008_document_schema.sql` puts on the two folded keys, pinned to
#: the migration's own text by `service/tests/test_document_store.py`. NFKC
#: expands — one `U+FDFA` folds to eighteen characters — so a field's own bound
#: does not bound its key, and each is checked here before the statement runs.
#: A key column's `CHECK` that the application does not enforce first fails in
#: PostgreSQL with a driver error whose `DETAIL` quotes the row, which is
#: exactly the leak SEC-20 forbids.
NAME_KEY_MAX = 4000
SEARCH_KEY_MAX = 8000

#: The bound `0008`'s `type` column carries. The closed set is `DocumentTypeId`;
#: this is only the width the column will hold.
TYPE_MAX_CHARS = 64

#: What `search_key` joins its parts with. Safe as a separator precisely because
#: `_fold`'s first step has already removed it from every contributing value.
_SEPARATOR = chr(0x1F)

#: The three keys a library search matches, in the order they enter
#: `search_key` (LIB-20). Never the body, never `notes`, never
#: `npc.true_identity`: an identity link is a GM-only relation and never enters
#: any index (ED-20).
SEARCHED_KEYS: tuple[str, ...] = ("name", "qualifier", "tags")


# ── The refusals ─────────────────────────────────────────────────────────────
#
# Each subclasses `campaign_store.CampaignStoreError`, as `AliasTaken` and
# `NotLive` do, so that `1kg.5.2` and `1kg.7.1` catch them by name. None of them
# carries a field value, a name, a summary, a tag or a search string — only
# keys, ids and numbers (SEC-20, X-7).


class FieldConflict(CampaignStoreError):
    """A write on a stale base touched a field that has moved since that base
    (CANVAS-19). It carries the moved keys and the document's current write
    revision, and **no field text**: the wire's `ConflictInfo` is
    `{write_revision, fields[]}`, and `1kg.5.2` builds the 409 body from this.

    A stale base that touches only *untouched* fields is deliberately **not**
    this: the store merges the patch over the row's current `data` under the
    lock and re-validates, which IS CANVAS-19's server-side rebase.
    """

    def __init__(self, fields: Iterable[str], write_revision: int) -> None:
        self.fields: tuple[str, ...] = tuple(sorted(fields))
        self.write_revision = write_revision
        super().__init__(
            f"{len(self.fields)} field(s) of this document moved after the write's base revision"
        )


class StaleTypeVersion(CampaignStoreError):
    """The stored document conforms to a version of its type's field
    definitions that this build no longer knows, so the write is refused —
    fail closed. The migration step that would bring it forward is ED-24's and
    belongs to `1kg.5.2`; this store never guesses.

    `check_fields` raises `PydanticCustomError("unsupported_type_version", ...)`
    for the same case and `1kg.5.2` sees that from its own call. The store
    raises this instead, so nothing has to string-match an error code.
    """

    def __init__(self, doc_type: str, stored: int, current: int) -> None:
        self.type = doc_type
        self.stored = stored
        self.current = current
        super().__init__(
            f"{doc_type} documents are stored at type version {stored}; this build writes {current}"
        )


class BibliographyConflict(CampaignStoreError):
    """An attribution change was based on an older Lore revision."""


class UnknownWriteRevision(CampaignStoreError):
    """A write whose base revision is one this document has never reached.

    A base from the future is not a harmless spelling of "no base": every key
    would compare un-moved, so `stale_fields` could never answer anything and
    conflict detection would be **silently off** for that write — the caller
    would be told its edit rebased cleanly when nothing was compared. A
    negative or stale base is the safe direction and stays allowed: it conflicts
    on every key that has moved. It carries the two numbers and no field text.
    """

    def __init__(self, base_write_revision: int, write_revision: int) -> None:
        self.base_write_revision = base_write_revision
        self.write_revision = write_revision
        super().__init__("that write's base revision is ahead of this document's")


class UnknownCursor(CampaignStoreError, LookupError):
    """A keyset anchor that names no row of the thing being paged.

    **Never a silent restart at page one**, which would loop for ever. It is a
    `LookupError` as well, because "there is no such row" is what the standard
    exception means. It names the KIND of cursor and nothing else: an anchor is
    an id or a number (inferred decision 13), never a name or a timestamp.
    """

    def __init__(self, kind: str) -> None:
        self.kind = kind
        super().__init__(f"that {kind} cursor names no row")


class SheetAlreadyLinked(CampaignStoreError):
    """A character sheet links to at most one seat (AUD-15), and a seat to at
    most one sheet (AUD-13, lead ruling 5.1#2) — and this link would break one
    of the two. A linked sheet is never re-pointed: moving it is an unlink and
    a link, and the unlink is the route's narrowing step (RQ-5).

    It carries the two ids as attributes for the route, and its message names
    neither: which seat already holds a sheet is the GM's to be told by a
    route, not a traceback's.
    """

    def __init__(self, document_id: str, participant_id: str) -> None:
        self.document_id = document_id
        self.participant_id = participant_id
        super().__init__("a character sheet links to one seat, and a seat to one sheet")


class NotLinkable(CampaignStoreError):
    """Only a character sheet links to a seat — AUD-15 names a character sheet,
    and this is decided on the document's TYPE, in Python, in both worlds.

    **Not on the registry's `audience` flag.** Owner decision O-2 narrowed that
    flag to whose default reveal a type seeds (ED-14 as amended), and nothing
    ties an audience to a document type. The two rules coincide today and
    would part the moment another type seeded its owner's reveal. There is no
    database constraint either: nothing in the schema ties a link to a type.
    """

    def __init__(self, doc_type: str) -> None:
        self.type = doc_type
        super().__init__(f"a {doc_type} document is not a character sheet and links to no seat")


class StorageQuotaReached(CampaignStoreError):
    """The write would push the account's stored document-and-version bytes
    past its quota (agent-forge-harness-531x, PR-B).

    **Not a `ValueError`**: `documents_api._guarded` maps a bare `ValueError`
    to a 422, and this is a 409. The message is fixed and carries no number
    (SEC-20); the constructor takes nothing, so no caller can put one in."""


# ── Per-account storage caps (agent-forge-harness-531x, PR-B) ───────────────


def measured_bytes(content: Mapping[str, Any]) -> int:
    """How many bytes one document's or version's `data` costs toward the
    account's storage cap: the UTF-8 length of exactly the JSON text both
    `create`, `write_fields` and `restore` already send as the `data`
    parameter (`json.dumps`, no special separators).

    Both worlds call this SAME Python function on the SAME in-memory value, so
    a write's growth is identical in the twin and in PostgreSQL to the byte —
    there is no TOAST or compression to reconcile, because growth is computed
    from this function alone, never from `pg_column_size` or `octet_length` on
    a value neither world has written yet (the no-migration alternative that
    plan section 3b rejected: de-TOASTing and re-summing every row on every
    write is a DB-CPU amplifier at exactly the accounts the cap exists for)."""
    return len(json.dumps(content).encode("utf-8"))


def _bibliography_json(bibliography: list[dict[str, Any]] | None) -> str | None:
    """The version column's JSON. The default ASCII escapes make length equal byte cost."""
    return None if bibliography is None else json.dumps(bibliography)


_BIBLIOGRAPHY = TypeAdapter(Bibliography)


@dataclass(frozen=True)
class ByteQuota:
    """The account's stored-byte ceiling, carried into a mutator so its
    default `None` behaves exactly as every existing caller and test already
    does (agent-forge-harness-531x, PR-B)."""

    owner_id: int
    max_bytes: int


def _require_account_lock(twin: InMemoryTransaction, quota: ByteQuota) -> None:
    """The twin's half of the account lock's contract: catches a dropped lock
    that no fake can otherwise prove (PostgreSQL's half is the two-connection
    race test in `tests/test_account_quotas_db.py`). The caller — one of
    `documents_api`'s three write routes — takes `AdvisoryLock.ACCOUNT_STORAGE`
    itself, immediately after ownership and before this store is called, so a
    write that reaches here quota'd but unlocked is a programming error, not a
    race: it fails loudly rather than under-counting silently."""
    if (AdvisoryLock.ACCOUNT_STORAGE, str(quota.owner_id)) not in twin.locks:
        raise RuntimeError("a quota'd document write must hold the account's storage lock first")


# ── The fold, and the two keys derived from field text ───────────────────────


def _fold(value: str) -> str:
    """The one comparison rule `name_key`, `search_key` and a search term share.

    Computed by the application rather than by the database for the reason
    `participant_store.alias_key` is: `lower()` answers according to the
    database's collation provider while the in-memory twin answers with Python,
    and the two disagree about a final sigma and a dotted capital I, silently.

    Four steps, in this order:

    1. every character whose Unicode general category begins with ``C`` — a
       control, a format character, a lone surrogate, a private-use or
       unassigned code point — becomes one space;
    2. NFKC, so compatibility forms fold together;
    3. ``casefold``, the full case-insensitive comparison Unicode defines and
       ``lower()`` is not;
    4. surrounding whitespace trimmed and inner runs collapsed to one space.

    **Step 1 is not validation and must not become validation.** Refusing NUL,
    ESC and the bidirectional controls is `check_fields`'s: since F-9
    (`1kg.5.7.2`) every document field kind refuses them on write, through
    `check_plain_text`, before this module composes any SQL. The sweep stays,
    because category C is wider than that refusal — U+200C and U+200D are
    allowed in real names, and format, private-use and unassigned code points
    are all stored — and because this module must keep reading whatever a row
    already holds. Any separator `search_key` picked could otherwise occur
    inside a value.
    """
    swept = "".join(" " if unicodedata.category(ch)[0] == "C" else ch for ch in value)
    return " ".join(unicodedata.normalize("NFKC", swept).casefold().split())


def name_key(name: str) -> str:
    """The `Name A-Z` sort key: `_fold(name)`, **refused** rather than truncated
    when it is too long.

    Truncation is forbidden here because this is a sort key and truncating it
    would silently change the order. The refusal names the field and never the
    value, following `check_alias`'s precedent — and it is **unreachable for any
    document `check_fields` accepts**: `name` is bounded at
    `TEXT_FIELD_MAX_CHARS` (200) and NFKC's worst single-character expansion is
    eighteenfold (`U+FDFA`), so 200 characters fold to at most 3600.
    """
    folded = _fold(name)
    if len(folded) > NAME_KEY_MAX:
        raise ValueError(f"a document name folds to at most {NAME_KEY_MAX} characters")
    return folded


def search_key(data: Mapping[str, Any]) -> str:
    """What a library search matches: the folded `name`, `qualifier` and `tags`
    of a document, joined by U+001F, **truncated** at `SEARCH_KEY_MAX`.

    Truncated rather than refused, unlike `name_key`, because `tags` admits 100
    items of up to 2,000 characters — 200,000 characters before NFKC and up to
    3.6 million after — so a bound that refused would make a legal document
    unsaveable. **The cost is real and is accepted** (lead ruling 5.1#4): past
    8,000 folded characters a document is no longer findable by its later tags,
    silently, against LIB-20's promise. The order is what makes that survivable
    — truncation loses tags first and never the name.
    """
    parts: list[str] = []
    for key in SEARCHED_KEYS:
        value = data.get(key)
        if isinstance(value, list):
            parts.extend(_fold(str(item)) for item in value)
        else:
            parts.append(_fold("" if value is None else str(value)))
    return _SEPARATOR.join(parts)[:SEARCH_KEY_MAX]


def stale_fields(
    record: DocumentRecord, base_write_revision: int, keys: Iterable[str]
) -> list[str]:
    """Which of `keys` moved after `base_write_revision` — sorted, and pure.

    A key with no `field_revisions` entry is a field that has never been
    written, so it cannot have moved and is **not** stale.
    """
    return sorted(
        key
        for key in set(keys)
        if record.field_revisions.get(key, 0) > base_write_revision
    )


# ── The records this bead hands downstream ───────────────────────────────────
#
# These are the STORE's types, not the wire's: `1kg.5.2` builds `Document`,
# `DocumentVersion`, `DocumentVersionSnapshot` and `LibraryItem` from them.
# Every field that can hold private text carries `field(repr=False)`, following
# `campaign_store.Participant.alias`'s precedent (SEC-20).
#
# justification: a document's `data` is bare JSON whose value types are the
# field kinds of `DOC_TYPE_FIELDS` — strings, integers, lists, mappings and
# None. A narrower annotation would have to name a union this module is not the
# owner of; `service/workbench_contracts.py` spells `data: dict[str, Any]` for
# the same reason.


@dataclass(frozen=True)
class VersionRecord:
    """One row of a document's history — metadata only, never its content."""

    document_id: str
    number: int
    #: `"gm"` or `"assistant"` (AUD-1: players cannot write).
    author: str
    #: Private text: a summary is whatever the GM or the assistant wrote.
    summary: str = field(repr=False)
    #: Sorted, against the version before this one.
    changed_fields: tuple[str, ...]
    restored_from: int | None
    #: `None` marks the one open working version (CANVAS-34).
    sealed_at: datetime | None
    created_at: datetime
    updated_at: datetime

    @property
    def is_sealed(self) -> bool:
        return self.sealed_at is not None


@dataclass(frozen=True)
class VersionSnapshot:
    """One version's metadata and the content as of it."""

    version: VersionRecord
    type: str
    type_version: int
    data: dict[str, Any] = field(repr=False)
    bibliography: list[dict[str, Any]] | None = field(default=None, repr=False)


@dataclass(frozen=True)
class DocumentRecord:
    """A document's live state, and its **current** version's metadata.

    `version` is not optional: without it `1kg.5.2` would pay a second query on
    every write to build the wire's `Document.version`. The current version is
    `MAX(number)` — there is deliberately no `current_version` pointer column,
    which would be a second source of truth that can disagree with the rows it
    names. `archived` on the wire is `archived_at is not None`, and the wire's
    `schema_version` is a wire constant that is not stored.
    """

    id: str
    campaign_id: str
    type: str
    type_version: int
    data: dict[str, Any] = field(repr=False)
    write_revision: int
    field_revisions: dict[str, int]
    archived_at: datetime | None
    linked_participant_id: str | None
    created_at: datetime
    updated_at: datetime
    version: VersionRecord
    bibliography: list[dict[str, Any]] | None = field(default=None, repr=False)

    @property
    def is_archived(self) -> bool:
        return self.archived_at is not None


@dataclass(frozen=True)
class LibraryRow:
    """One row of a library page: enough to list, match and open a document,
    and nothing of its body.

    Read with `data->>'name'`, `data->>'qualifier'` and `data->'tags'`, so a
    list page never loads a 1.3 MB document (F-10). It is not a wire model and
    the store validates none of it (requirement 3): `1kg.5.2` builds the wire's
    `LibraryItem` from it. A qualifier the document does not have is None
    rather than a guess. The three listed keys are private text (SEC-20).
    """

    id: str
    type: str
    type_version: int
    name: str = field(repr=False)
    qualifier: str | None = field(repr=False)
    tags: tuple[str, ...] = field(repr=False)
    archived_at: datetime | None
    updated_at: datetime


def _library_row(
    identity: tuple[str, str, int],
    listed: tuple[Any, Any, Any],
    archived_at: datetime | None,
    updated_at: datetime,
) -> LibraryRow:
    """One conversion for both worlds, from `(id, type, type_version)` and the
    three listed values as JSON gives them — so a missing name, qualifier or tag
    list reads back the same whichever world stored it."""
    name, qualifier, tags = listed
    return LibraryRow(
        id=identity[0],
        type=identity[1],
        type_version=int(identity[2]),
        name="" if name is None else name,
        qualifier=qualifier,
        tags=tuple(tags or ()),
        archived_at=archived_at,
        updated_at=updated_at,
    )


# ── Guards the store applies before any statement runs ───────────────────────


def check_type(doc_type: DocumentTypeId | str) -> DocumentTypeId:
    """The closed set of document types, which `0008` deliberately does not
    enumerate: adding a ninth type must not need a migration (ED-24), so the
    column bounds its length only and this is what refuses anything else."""
    try:
        return DocumentTypeId(doc_type)
    except ValueError:
        # `from None`: the chained cause would repeat whatever was passed.
        raise ValueError("not a document type this build declares") from None


def check_author(author: Author | str) -> Author:
    try:
        return Author(author)
    except ValueError:
        raise ValueError("a document version is written by the gm or the assistant") from None


def check_summary(summary: str) -> str:
    """The bound `document_versions.summary` carries, applied **before any
    statement runs** and in both worlds.

    `TEXT_FIELD_MAX_CHARS` rather than a second constant: the column's `CHECK`
    is that number, and `test_every_bound_the_application_checks_is_the_number_
    the_migration_checks` pins the two together the way `ALIAS_KEY_MAX` is
    pinned. A summary is private text (SEC-20), so the refusal names the FIELD
    and never the value — and it is raised before the first statement, so the
    caller's transaction is still usable, where a `CheckViolation` would both
    abort it and quote the failing row's `summary` and `data` in its `DETAIL`.

    A summary may be empty: a burst of GM autosaves needs no summary. The
    line-break rule the wire's `_TextValue` also applies is `1kg.5.2`'s, not
    this column's — the `CHECK` bounds length and nothing else.

    **Its characters follow the one rule for stored text** (bead `5mj`,
    `check_stored_text`): `text` refuses U+0000 with SQLSTATE 22021 and UTF-8
    cannot carry a lone surrogate, so either would otherwise be a driver error
    in PostgreSQL and a stored row in the twin.
    """
    if len(summary) > TEXT_FIELD_MAX_CHARS:
        raise ValueError(f"a version summary is at most {TEXT_FIELD_MAX_CHARS} characters")
    try:
        check_stored_text(summary)
    except ValueError as refused:
        raise ValueError(f"a version summary {refused}") from None
    return summary


def next_write_revision(write_revision: int) -> int:
    """The document's next write revision, bounded by the column's `CHECK`.

    Unreachable by any caller — it advances by exactly one per committed write,
    so `WRITE_REVISION_MAX` (2**53-1) is 9x10**15 writes away — but it is a
    value this module computes and writes into a statement, and an unchecked
    `CHECK` is the SEC-20 leak whatever makes it fire. Same reason `name_key`
    keeps a refusal `check_fields` can never reach.
    """
    revision = write_revision + 1
    if revision > WRITE_REVISION_MAX:
        raise ValueError(f"a document takes at most {WRITE_REVISION_MAX} writes")
    return revision


def next_version_number(current: VersionRecord, opens_new: bool) -> int:
    """The number the version about to be written carries: the open version's
    own when the write joins it, one more when it starts a new one.

    Bounded here for `next_write_revision`'s reason, and computed here rather
    than in each world so that the two cannot drift.
    """
    number = current.number + 1 if opens_new else current.number
    if number > VERSION_NUMBER_MAX:
        raise ValueError(f"a document keeps at most {VERSION_NUMBER_MAX} versions")
    return number


def check_archived(archived: bool) -> bool:
    """The archive flag, which is a bool and nothing that merely behaves like
    one: `LibraryQuery.archived` is a `StrictBool`, and a truthy string would
    otherwise archive in the twin while PostgreSQL's driver refused it."""
    if not isinstance(archived, bool):
        raise ValueError("archived is true or false")
    return archived


def _library_terms(
    types: Sequence[DocumentTypeId | str],
    archived: bool,
    search: str,
    sort: LibrarySort | str,
    limit: int,
) -> tuple[list[str], bool, str, LibrarySort, int]:
    """Everything `list_documents` checks before either world reads a row, so
    the two cannot disagree about which queries are refused (B-11). The search
    comes back FOLDED with the one rule the stored key was folded with; an
    empty result means no search clause at all. Every refusal names the field
    and never the value: a search string is private text (SEC-20)."""
    kinds = sorted({check_type(kind).value for kind in types})
    if not kinds:
        raise ValueError("a library page lists at least one document type")
    if len(search) > SEARCH_MAX_CHARS:
        raise ValueError(f"a search is at most {SEARCH_MAX_CHARS} characters")
    try:
        order = LibrarySort(sort)
    except ValueError:
        raise ValueError("a library sorts by recent or by name") from None
    return (
        kinds,
        check_archived(archived),
        _fold(search),
        order,
        check_page(limit, LIBRARY_PAGE_MAX_ITEMS),
    )


#: The three keys a library row reads out of the JSON, and nothing of the body.
_LIBRARY_COLUMNS = (
    "id, type, type_version, data->>'name', data->>'qualifier', data->'tags', "
    "archived_at, updated_at"
)
#: The two total orders of LIB-22, spelled exactly as the four library indexes
#: of `0008` key them, `COLLATE "C"` included: code-point order is what the twin
#: produces in Python, and an ORDER BY that differed from the index's would sort
#: every page instead of reading it off the index.
_LIBRARY_ORDER: dict[LibrarySort, str] = {
    LibrarySort.RECENT: 'updated_at DESC, id COLLATE "C"',
    LibrarySort.NAME: 'name_key COLLATE "C", id COLLATE "C"',
}
#: "Strictly after the anchor" in each order, with the same collations. The
#: recent order mixes directions, so it cannot be one row comparison.
_LIBRARY_AFTER: dict[LibrarySort, str] = {
    LibrarySort.RECENT: '(updated_at < %s OR (updated_at = %s AND id COLLATE "C" > %s))',
    LibrarySort.NAME: (
        '(name_key COLLATE "C" > %s OR (name_key COLLATE "C" = %s AND id COLLATE "C" > %s))'
    ),
}


def _library_statement(
    campaign_id: str,
    *,
    types: list[str],
    archived: bool,
    term: str,
    sort: LibrarySort,
    anchor: tuple[Any, str] | None,
    limit: int,
) -> tuple[str, tuple[Any, ...]]:
    """The one statement `PostgresDocumentStore.list_documents` runs, built from
    fixed fragments only. Pure, so a test can read every variant's text and
    `EXPLAIN` the default one against a seeded database.

    **The archive filter is literal SQL, never a parameter**: the four library
    indexes are partial on `archived_at`, and the planner can use a partial
    index only when it can prove, while planning, that the query's WHERE
    implies the index's — which a `(archived_at IS NULL) = $n` in a generic
    plan never lets it do. `type = ANY(%s)` is a filter, not a key (LIB-3).
    The search is `strpos` over the already-folded key — case-SENSITIVE,
    because both sides are folded, and not a pattern, so a `%`, `_` or
    backslash in the term needs no escaping.
    """
    clauses = [
        f"SELECT {_LIBRARY_COLUMNS} FROM campaign.documents "
        f"WHERE campaign_id = %s AND type = ANY(%s)",
        "AND archived_at IS NOT NULL" if archived else "AND archived_at IS NULL",
    ]
    params: list[Any] = [campaign_id, types]
    if term:
        clauses.append("AND strpos(search_key, %s) > 0")
        params.append(term)
    if anchor is not None:
        clauses.append(f"AND {_LIBRARY_AFTER[sort]}")
        params.extend((anchor[0], anchor[0], anchor[1]))
    clauses.append(f"ORDER BY {_LIBRARY_ORDER[sort]} LIMIT %s")
    params.append(limit)
    return " ".join(clauses), tuple(params)


def check_page(limit: int, cap: int) -> int:
    """A page size the caller chose, bounded by the contract's cap. LIB-23's 25
    and CANVAS-27's 20 are the *client's* page sizes; these are the server's."""
    if isinstance(limit, bool) or not 1 <= limit <= cap:
        raise ValueError(f"a page holds 1 to {cap} rows")
    return limit


def _require_current_type_version(doc_type: DocumentTypeId, stored: int) -> None:
    current = DOC_TYPE_VERSION[doc_type]
    if stored != current:
        raise StaleTypeVersion(doc_type.value, stored, current)


def _validated(doc_type: DocumentTypeId, type_version: int, merged: dict[str, Any]) -> None:
    """SEC-33's re-validation of the **merged** document, before the commit.

    The return value is deliberately discarded. `check_fields` answers with
    Pydantic objects — an `AssetRef` model, a list of `_Entry` models — and what
    is stored is the bare JSON the caller gave, so the call is used as a
    validator and never as a converter. That is also what keeps requirement 3's
    other half true: the store returns `data` exactly as stored.
    """
    check_fields(doc_type, type_version, merged, whole=True)


def _changed(previous: Mapping[str, Any], current: Mapping[str, Any]) -> tuple[str, ...]:
    """The sorted keys whose value differs between two versions' contents.

    Deterministic, and **not** the key set of the write that produced it: a GM
    burst that sets a field and sets it back leaves that key out, because the
    comparison is against the version before this one and not against the
    patch.
    """
    keys = set(previous) | set(current)
    sentinel = object()
    return tuple(
        sorted(key for key in keys if previous.get(key, sentinel) != current.get(key, sentinel))
    )


# ── The store ────────────────────────────────────────────────────────────────


class DocumentStore(Protocol):
    """Documents and their versions.

    **Every mutator takes the unit of work first** (the `JobQueue.enqueue` and
    campaign-store pattern), so `1kg.5.2` can compose this store with the
    participant and audit writers in one transaction that commits or rolls back
    together — and **every mutator that writes a timestamp takes `now`**, so
    the sealing rules are deterministic. The readers take none, because nothing
    they do depends on the clock, and neither do `delete` and the two link
    primitives, which write no timestamp (B-9).
    """

    def create(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        *,
        doc_type: DocumentTypeId,
        type_version: int,
        data: dict[str, Any],
        author: Author,
        command_id: str | None = None,
        summary: str = "",
        now: datetime | None = None,
        quota: ByteQuota | None = None,
    ) -> DocumentRecord:
        """Mint a document and its version 1 — open when `author` is `gm`,
        sealed when `assistant`.

        `summary` is version 1's one-line summary (`1kg.5.4`, I-17): a document
        the assistant generated carries its closed disclosure line there, so
        the version history says what made it. It is bounded by `check_summary`
        in `_minted`, before either world runs a statement. The documents route
        passes none, and version 1 keeps `''`.

        **`command_id` is optional here although the wire's is required, and
        that asymmetry is deliberate.** `DocumentCreateRequest.command_id` is
        required because `1kg.5.2`'s route always has one and always passes it;
        the parameter defaults to `None` so that `1kg.5.5`'s AI edits and
        `1kg.5.4`'s tool creates can mint a document without inventing one.
        When it is given, a second `create` with the same
        `(campaign_id, command_id)` **returns the document already made**, and
        `documents_command_uidx` is what makes that race-safe. Which requests
        carry a command id, and what a replay answers, stay `1kg.5.2`'s.

        **`quota`** (agent-forge-harness-531x, PR-B): `None` (every existing
        caller — `persist_generated`'s T2 path included) behaves exactly as
        before. Given one, the caller has already taken
        `AdvisoryLock.ACCOUNT_STORAGE` for `quota.owner_id` (the twin refuses
        with `RuntimeError` when it has not); this then refuses with
        `StorageQuotaReached`, before any statement runs, when the document
        plus its version 1 would push the account's `stored_bytes` past
        `quota.max_bytes`.
        """
        ...  # pragma: no cover - structural type

    def created_by_command(self, unit: UnitOfWork, campaign_id: str, command_id: str) -> DocumentRecord | None:
        """The current document a creation command already made in this campaign."""
        ...  # pragma: no cover - structural type

    def get(
        self, unit: UnitOfWork, campaign_id: str, document_id: str
    ) -> DocumentRecord | None:
        """That campaign's document, or None — which is also the answer for one
        that belongs to somebody else (SEC-2).

        **It takes no lock**, and must not: a Confirm reads the document under
        the campaign's share lock and locks no document row (RQ-3).
        """
        ...  # pragma: no cover - structural type

    def hold(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        transaction_timeout_s: float | None = None,
    ) -> DocumentRecord | None:
        """Hold the document's row for the rest of this transaction and hand it
        back, so the caller reads its state **under the lock**.

        The lock is `FOR NO KEY UPDATE`, never `FOR UPDATE` (RQ-3): the weaker
        lock does not conflict with the `FOR KEY SHARE` a foreign-key check
        takes. The transaction is bounded first (RQ-8), and **the first bound a
        transaction sets is the one that fires** — see
        `db._CampaignLockOrder.transaction_bound` — so a caller that needs
        longer passes its bound to the first primitive it calls, which for
        every fact-changing path is `lock_campaign`.

        **Both holds require the campaign; only the spelling differs, and that
        is not drift.** `ParticipantStore.hold` takes it as a required keyword
        (`hold(unit, participant_id, *, campaign_id, ...)`), and here it is
        positional; in both it goes into the statement that takes the lock, so
        another campaign's row is None and is never locked, and SEC-2's "one
        query, one 404" is unconditional. (The enrolment route that once looked
        a seat up before it knew the campaign is retired, bead `fma`.)
        """
        ...  # pragma: no cover - structural type

    def write_fields(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        fields: dict[str, Any],
        author: Author,
        base_write_revision: int | None,
        summary: str = "",
        now: datetime | None = None,
        quota: ByteQuota | None = None,
        bibliography: list[dict[str, Any]] | None = None,
    ) -> DocumentRecord:
        """Merge `fields` over the document's current `data` under the lock,
        re-validate the merged document, advance the write revision, and write
        the open version.

        **With `base_write_revision` given it refuses** when `stale_fields` is
        non-empty, raising `FieldConflict`. A stale base that touches only
        untouched fields is **not** a conflict: the merge under the lock IS
        CANVAS-19's server-side rebase, and nothing is left to the caller. If
        the merged document fails validation the later writer gets the
        validation refusal, which `1kg.5.2` turns into a 422.
        `base_write_revision=None` means "no base", which is what `create` and
        a restore use.

        **An empty `fields` dict is a no-op**: no version, no revision advance,
        no `updated_at` change. A non-empty one **always** advances the write
        revision, even when every value equals what is stored — CANVAS-34's
        "every committed write advances the document's write revision" taken
        literally — and `changed_fields` simply does not grow. CANVAS-25's "a
        no-op patch creates no version" is an AI-edit-lane rule and is
        `1kg.5.5`'s.

        An explicit bibliography replaces Lore attribution at the exact base
        revision. An identical retry leaves the version and revision alone.

        **An archived document is still writable** (lead ruling 5.1#1): LIB-16
        keeps it open under a Restore banner and never calls it read-only. The
        route decides, and says so once.

        **`quota`** (agent-forge-harness-531x, PR-B): `None` behaves exactly as
        before. Given one, the caller has already taken
        `AdvisoryLock.ACCOUNT_STORAGE` for `quota.owner_id`; this refuses with
        `StorageQuotaReached`, before any statement runs, when the write's
        **growth** — the merged document replacing the stored one, plus
        either a brand new version or the open version rewritten in place,
        whichever this write does — would push `stored_bytes` past
        `quota.max_bytes`. A write that does not grow storage is always
        admitted: trimming, at or over the cap, is never refused.
        """
        ...  # pragma: no cover - structural type

    def seal(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, *, now: datetime | None = None
    ) -> DocumentRecord | None:
        """Seal the open version if there is one; idempotent.

        This is the whole of what CANVAS-34's other sealing triggers need —
        closing or switching the canvas, the start of an AI edit, a restore,
        opening the reveal sheet or an export dialog are **route events**, and
        no timer, job or background sealer is required or permitted. Sealing is
        not a content write, so it advances no write revision and does not move
        the document's `updated_at`.
        """
        ...  # pragma: no cover - structural type

    def seal_with_outcome(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, *, now: datetime | None = None
    ) -> tuple[DocumentRecord | None, bool]:
        """Seal and determine under the same row lock whether a working version was sealed."""
        ...  # pragma: no cover - structural type

    def history(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        before_number: int | None,
        limit: int,
    ) -> list[VersionRecord]:
        """A page of the document's history, newest first, keyset-paged.

        A `before_number` that names no version of that document is
        `UnknownCursor` — never a silent restart at page one, which would loop
        for ever.
        """
        ...  # pragma: no cover - structural type

    def snapshot(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, version_number: int
    ) -> VersionSnapshot | None:
        """One version's metadata, type and content, or None."""
        ...  # pragma: no cover - structural type

    def list_documents(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        *,
        types: Sequence[DocumentTypeId | str],
        archived: bool,
        search: str = "",
        sort: LibrarySort | str = LibrarySort.RECENT,
        after_id: str | None = None,
        limit: int,
    ) -> list[LibraryRow]:
        """A page of one campaign's library (LIB-20 to LIB-23).

        **One scoping rule and three shapes.** Every page is one campaign's.
        `types` is a library category — a SET of types (LIB-3) — or the one
        type the Documents category narrows to (LIB-22); it is a filter and
        never an index key. `sort` is Recent (`updated_at` newest first) or
        Name A-Z (`name_key`), each with the id as the tiebreaker so the order
        is total. `archived` is Active or Archived and never both (LIB-22):
        there is deliberately no query for every document of a campaign.

        **Search** (LIB-20) matches `name`, `qualifier` and `tags` only — never
        the body, never `notes`, never `npc.true_identity` (ED-20) — by folding
        the term with the same `_fold` as the stored `search_key` and comparing
        case-sensitively. A term with nothing left after folding adds no
        clause; one longer than `SEARCH_MAX_CHARS` is refused naming the field.
        It is not full text (LIB-21), and past `SEARCH_KEY_MAX` folded
        characters a document's later tags stop matching (lead ruling 5.1#4).

        **Paging** is keyset, and the anchor is a document id and nothing else
        (inferred decision 13): its sort key is looked up server-side by id and
        campaign alone, and an anchor that names no document of that campaign
        is `UnknownCursor("library")` — never a silent restart at page one.
        `limit` is bounded by `LIBRARY_PAGE_MAX_ITEMS`; LIB-23's 25 is the
        client's page size. It takes no lock and no `now`.
        """
        ...  # pragma: no cover - structural type

    def stored_bytes(self, unit: UnitOfWork, owner_id: int) -> int:
        """The account's total document-and-version bytes, `measured_bytes`
        summed over every document and every version of every campaign
        `owner_id` owns — across campaigns, which is the whole point of an
        ACCOUNT cap (agent-forge-harness-531x, PR-B).

        It takes no lock: every quota'd write takes
        `AdvisoryLock.ACCOUNT_STORAGE` itself before calling this, so two
        writes of one account never race here, and a plain read (this store's
        callers never refuse on staleness alone) needs none. A document
        written before migration 0021 has no stored `data_bytes` and falls
        back to its JSON text's own length, which is what `measured_bytes`
        would have measured had the column existed then.
        """
        ...  # pragma: no cover - structural type

    def restore(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        version_number: int,
        now: datetime | None = None,
        quota: ByteQuota | None = None,
    ) -> DocumentRecord:
        """Restore a **version** (CANVAS-26) — not an archived document, which
        is `set_archived(archived=False)`.

        **Additive**: it seals the open version, then appends a new version,
        sealed as it is written, whose content equals the chosen one, with
        `restored_from` naming it — nothing is moved or deleted. It advances the
        write revision and the field revision of every key whose value changed,
        a key the chosen version lacks included, because to a browser holding
        an older base that key did move. It needs no base revision.

        **An equal-content restore is a no-op** (B-5): when, under the row lock,
        the live content already equals the chosen version's, nothing is
        sealed, advanced or appended and the record comes back unchanged — so
        Restore pressed twice appends once. The comparison comes after the
        stale-type check and the read of the chosen version, and before that
        version is validated: a restore that stores nothing refuses nothing.

        In order: hold the row; refuse a stale stored type (`StaleTypeVersion`);
        read the chosen version in a statement that names the campaign
        (`MissingParent` when it, or the document, is not there); validate it
        as a whole document with required keys enforced; seal; append; rewrite
        the document. There is no `author` parameter: a restore is the GM's.
        Neither kind of restore brings back a reveal (LIB-16).

        **`quota`** (agent-forge-harness-531x, PR-B): `None` behaves exactly as
        before. Given one, the caller has already taken
        `AdvisoryLock.ACCOUNT_STORAGE` for `quota.owner_id`; this refuses with
        `StorageQuotaReached`, before any statement runs, when the restore's
        growth — the document rewritten to the chosen content, plus the new
        version that always carries it — would push `stored_bytes` past
        `quota.max_bytes`. The no-op case above still writes nothing and is
        never refused.
        """
        ...  # pragma: no cover - structural type

    def set_archived(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        archived: bool,
        now: datetime | None = None,
    ) -> bool:
        """Archive a document, or **restore an archived one** (LIB-16: the Undo
        toast and the Archived filter's Restore) — the un-archive meaning of
        "restore", which is not `restore`'s. Reports whether a row changed, so
        an Undo pressed twice is not an error, and a missing or foreign document
        is `False` (the `CampaignStore.set_archived` precedent).

        It writes `archived_at` and nothing else: archiving is not an edit, so
        the write revision, the history and `updated_at` — the Recent order —
        stay where they were. Neither meaning of restore brings back a reveal
        that LIB-17 stopped.

        **It takes no campaign lock and advances no revision, deliberately.**
        Archiving changes a fact a display's preconditions read (RQ-4, RQ-10),
        and RQ-5 puts it in the same two-step shape as an unlink: first
        `table_session_store.narrow`, then the exclusive campaign lock, the
        re-scan and the one advancing call. That orchestration is `1kg.5.2`'s
        (RQ-7 names it among `narrow`'s callers); this primitive holds the one
        row, changes it, and reports whether it did.
        """
        ...  # pragma: no cover - structural type

    def delete(self, unit: UnitOfWork, campaign_id: str, document_id: str) -> bool:
        """Delete the document **and its whole history**, permanently (LIB-18:
        "This can't be undone"). There is no soft delete: archiving is the
        reversible state. The versions go by the foreign key's cascade, and the
        character-sheet link goes with the row it is a column of. What survives
        is whatever audit row the route writes, which carries ids and codes only
        (ED-18(a), ED-26). Reports whether a row went; a missing or foreign
        document is `False`.

        Like `set_archived` it takes no campaign lock and advances no revision:
        the two-step orchestration around it is `1kg.5.2`'s. It writes no
        timestamp, so it takes no `now`.
        """
        ...  # pragma: no cover - structural type

    def link_character_sheet(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, *, participant_id: str
    ) -> bool:
        """Link a character sheet to a seat of the same campaign (AUD-15).

        It holds the document row and reads the seat **without locking it**:
        RQ-3 puts participant and document rows at one level of the lock order
        with no order between them, so no primitive here takes both (inferred
        decision 9). It decides in B-4's order: a missing or foreign document
        is `MissingParent`; a type other than `character-sheet` is
        `NotLinkable`; a missing, foreign or removed seat is `MissingParent`
        (B-1) — any other seat, open, offered or accepted, is linkable (B-2);
        already linked to that seat is `False`; linked to another seat is
        `SheetAlreadyLinked`, never a re-point; and a seat that already has a
        sheet is `SheetAlreadyLinked` too, which in PostgreSQL the partial
        unique index decides inside a savepoint, so the caller's transaction
        survives it. An archived sheet is linkable: the route decides.

        **It changes the link and nothing else.** No timestamp (so no `now`),
        no write revision, no version — and no campaign lock and no revision
        advance, for `set_archived`'s reason. Linking widens what a seat may
        be shown, so the route that calls it (`service/document_lifecycle_api.py`,
        q156) takes the campaign lock first and advances the revision (RQ-4,
        RQ-10), and writes the `participant.linked` audit row that names this
        document (SEC-38).
        """
        ...  # pragma: no cover - structural type

    def unlink_character_sheet(
        self, unit: UnitOfWork, campaign_id: str, document_id: str
    ) -> str | None:
        """Clear the sheet's link and return the seat it was linked to, or None
        when it was not linked — so the route can write its
        `participant.unlinked` row. A missing or foreign document is
        `MissingParent`.

        **This is only the second half of an unlink.** An unlink is a
        fact-changing narrowing (RQ-5, ED-12, A-17): its first step stops the
        live private display of that sheet and advances the reveal epoch under
        the session row through `table_session_store.narrow`, never waiting for
        the campaign lock; its second clears the link under the exclusive
        campaign lock, scans again and advances the revision, in the request,
        answering "not applied yet" when the lock cannot be had in time (RC-15).
        All of that is the route's (`service/document_lifecycle_api.py`, q156).
        This primitive holds the document row, clears one column and writes no
        timestamp.
        """
        ...  # pragma: no cover - structural type

    def sheet_for_participant(
        self, unit: UnitOfWork, campaign_id: str, participant_id: str
    ) -> DocumentRecord | None:
        """The sheet linked to that seat, for REVEAL-4's seeding (`1kg.7.1`) —
        and only for a seat of that campaign that is not removed (B-3). A
        missing, foreign or removed seat is None, one answer (SEC-2).

        Removing a seat does NOT unlink its sheet (AUD-16 says what Remove does,
        and unlinking is not on the list): the link survives on
        `DocumentRecord.linked_participant_id`, read through `get`. It takes no
        lock.
        """
        ...  # pragma: no cover - structural type


_D_COLUMNS = (
    "d.id, d.campaign_id, d.type, d.type_version, d.data, d.write_revision, d.field_revisions, "
    "d.name_key, d.search_key, d.linked_participant_id, d.created_command_id, "
    "d.created_at, d.updated_at, d.archived_at"
)
#: Create leaves the character-sheet link unset. Its own primitive sets it.
_D_INSERT = (
    "id, campaign_id, type, type_version, data, write_revision, field_revisions, "
    "name_key, search_key, created_command_id, created_at, updated_at, archived_at, data_bytes"
)
_V_METADATA = (
    "v.document_id, v.number, v.author, v.summary, v.changed_fields, v.restored_from, "
    "v.created_at, v.updated_at, v.sealed_at"
)
_V_COLUMNS = f"{_V_METADATA}, v.data"


def _version(row: tuple) -> VersionRecord:
    return VersionRecord(
        document_id=row[0],
        number=int(row[1]),
        author=row[2],
        summary=row[3],
        changed_fields=tuple(row[4]),
        restored_from=None if row[5] is None else int(row[5]),
        created_at=row[6],
        updated_at=row[7],
        sealed_at=row[8],
    )


def _document(row: tuple, current: VersionRecord, bibliography: list[dict[str, Any]] | None) -> DocumentRecord:
    return DocumentRecord(
        id=row[0],
        campaign_id=row[1],
        type=row[2],
        type_version=int(row[3]),
        data=row[4],
        write_revision=int(row[5]),
        field_revisions={key: int(value) for key, value in row[6].items()},
        archived_at=row[13],
        linked_participant_id=row[9],
        created_at=row[11],
        updated_at=row[12],
        version=current,
        bibliography=bibliography,
    )


class PostgresDocumentStore:
    """`campaign.documents` and `campaign.document_versions` (migration 0008).

    Every statement here names the campaign, and every statement that touches a
    version joins through `campaign.documents` to do so (SEC-2). The two
    `UPDATE`s against `campaign.document_versions` both carry
    `AND v.sealed_at IS NULL`, and there is no `DELETE` against that table at
    all: `service/tests/test_document_store.py` reads this module's own
    statements and asserts both, rather than trusting this paragraph.
    """

    # ── Reads ────────────────────────────────────────────────────────────────

    def get(
        self, unit: UnitOfWork, campaign_id: str, document_id: str
    ) -> DocumentRecord | None:
        return self._with_current(unit, campaign_id, "d.id = %s", document_id)

    def _with_current(
        self, unit: UnitOfWork, campaign_id: str, predicate: LiteralString, value: str
    ) -> DocumentRecord | None:
        """Read fields and latest bibliography in one READ COMMITTED snapshot.

        The predicate is fixed SQL from a store call site. All values are bound.
        """
        row = pg(unit).conn.execute(
            f"SELECT {_D_COLUMNS}, {_V_METADATA}, v.bibliography FROM campaign.documents d "
            "CROSS JOIN LATERAL (SELECT * FROM campaign.document_versions "
            "WHERE document_id = d.id ORDER BY number DESC LIMIT 1) v "
            f"WHERE d.campaign_id = %s AND {predicate}",
            (campaign_id, value),
        ).fetchone()
        if row is None:
            return None
        document_columns, version_columns, bibliography = row[:14], row[14:-1], row[-1]
        return _document(document_columns, _version(version_columns), bibliography)

    def _open_version(
        self, unit: UnitOfWork, campaign_id: str, document_id: str
    ) -> tuple | None:
        return pg(unit).conn.execute(
            f"SELECT {_V_COLUMNS} FROM campaign.document_versions v "
            f"JOIN campaign.documents d ON d.id = v.document_id "
            f"WHERE v.document_id = %s AND d.campaign_id = %s AND v.sealed_at IS NULL",
            (document_id, campaign_id),
        ).fetchone()

    def _content_of(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, number: int
    ) -> dict[str, Any]:
        """The content as of one version, or `{}` when there is none — which is
        what version 1 is compared against."""
        row = pg(unit).conn.execute(
            "SELECT v.data FROM campaign.document_versions v "
            "JOIN campaign.documents d ON d.id = v.document_id "
            "WHERE v.document_id = %s AND d.campaign_id = %s AND v.number = %s",
            (document_id, campaign_id, number),
        ).fetchone()
        return {} if row is None else row[0]

    def _has_version(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, number: int
    ) -> bool:
        """Whether that version exists, without reading its content: a cursor
        check has no business loading private text (SEC-20)."""
        return (
            pg(unit).conn.execute(
                "SELECT 1 FROM campaign.document_versions v "
                "JOIN campaign.documents d ON d.id = v.document_id "
                "WHERE v.document_id = %s AND d.campaign_id = %s AND v.number = %s",
                (document_id, campaign_id, number),
            ).fetchone()
            is not None
        )

    def history(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        before_number: int | None,
        limit: int,
    ) -> list[VersionRecord]:
        page = check_page(limit, HISTORY_PAGE_MAX_ITEMS)
        if before_number is not None and not self._has_version(
            unit, campaign_id, document_id, before_number
        ):
            raise UnknownCursor("history")
        rows = pg(unit).conn.execute(
            f"SELECT {_V_METADATA} FROM campaign.document_versions v "
            f"JOIN campaign.documents d ON d.id = v.document_id "
            f"WHERE v.document_id = %s AND d.campaign_id = %s AND (%s::int IS NULL OR v.number < %s) "
            f"ORDER BY v.number DESC LIMIT %s",
            (document_id, campaign_id, before_number, before_number, page),
        ).fetchall()
        return [_version(row) for row in rows]

    def snapshot(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, version_number: int
    ) -> VersionSnapshot | None:
        row = pg(unit).conn.execute(
            f"SELECT {_V_COLUMNS}, d.type, d.type_version, v.bibliography FROM campaign.document_versions v "
            f"JOIN campaign.documents d ON d.id = v.document_id "
            f"WHERE v.document_id = %s AND d.campaign_id = %s AND v.number = %s",
            (document_id, campaign_id, version_number),
        ).fetchone()
        if row is None:
            return None
        return VersionSnapshot(_version(row), row[10], int(row[11]), row[9], row[12])

    def list_documents(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        *,
        types: Sequence[DocumentTypeId | str],
        archived: bool,
        search: str = "",
        sort: LibrarySort | str = LibrarySort.RECENT,
        after_id: str | None = None,
        limit: int,
    ) -> list[LibraryRow]:
        kinds, flag, term, order, page = _library_terms(types, archived, search, sort, limit)
        anchor: tuple[Any, str] | None = None
        if after_id is not None:
            found = pg(unit).conn.execute(
                "SELECT updated_at, name_key, id FROM campaign.documents "
                "WHERE id = %s AND campaign_id = %s",
                (after_id, campaign_id),
            ).fetchone()
            if found is None:
                raise UnknownCursor("library")
            anchor = (found[0] if order is LibrarySort.RECENT else found[1], found[2])
        statement, params = _library_statement(
            campaign_id, types=kinds, archived=flag, term=term, sort=order,
            anchor=anchor, limit=page,
        )
        rows = pg(unit).conn.execute(statement, params).fetchall()
        return [
            _library_row((row[0], row[1], row[2]), (row[3], row[4], row[5]), row[6], row[7])
            for row in rows
        ]

    def stored_bytes(self, unit: UnitOfWork, owner_id: int) -> int:
        # `coalesce(d.data_bytes, octet_length(d.data::text))`: a row written
        # before 0021 has no stored measure and falls back to its JSON text's
        # own length — the de-TOASTing read the migration exists to avoid,
        # paid only for rows old enough to have no better answer.
        row = pg(unit).conn.execute(
            "SELECT (SELECT coalesce(sum(coalesce(d.data_bytes, octet_length(d.data::text))), 0) "
            "FROM campaign.documents d JOIN campaign.campaigns c ON c.id = d.campaign_id "
            "WHERE c.owner_id = %(owner)s) "
            "+ (SELECT coalesce(sum(coalesce(v.data_bytes, octet_length(v.data::text))), 0) "
            "FROM campaign.document_versions v JOIN campaign.documents d ON d.id = v.document_id "
            "JOIN campaign.campaigns c ON c.id = d.campaign_id WHERE c.owner_id = %(owner)s)",
            {"owner": owner_id},
        ).fetchone()
        return int(row[0])

    # ── Mutators ─────────────────────────────────────────────────────────────

    def hold(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        transaction_timeout_s: float | None = None,
    ) -> DocumentRecord | None:
        transaction = pg(unit)
        transaction.note_row_lock()
        transaction.conn.execute(
            "SELECT set_config('transaction_timeout', %s, true)",
            (transaction.transaction_bound(transaction_timeout_s),),
        )
        # The campaign goes into the statement that takes the lock, never into a
        # comparison after it: a row the WHERE does not match is not locked at
        # all, which is the whole difference.
        row = transaction.conn.execute(
            "SELECT id FROM campaign.documents WHERE id = %s AND campaign_id = %s FOR NO KEY UPDATE",
            (document_id, campaign_id),
        ).fetchone()
        return None if row is None else self.get(unit, campaign_id, document_id)

    def create(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        *,
        doc_type: DocumentTypeId,
        type_version: int,
        data: dict[str, Any],
        author: Author,
        command_id: str | None = None,
        summary: str = "",
        now: datetime | None = None,
        quota: ByteQuota | None = None,
    ) -> DocumentRecord:
        kind, writer, content, moment = _minted(doc_type, type_version, data, author, now, summary)
        if quota is not None and command_id is not None:
            # A replay of a command id that already made a document writes
            # nothing (the `ON CONFLICT ... DO NOTHING` below), so it must
            # never be refused for growth it will not cause. Checked only on
            # the quota'd path: every other caller keeps the one-statement
            # happy path it had before.
            existing = self.created_by_command(unit, campaign_id, command_id)
            if existing is not None:
                return existing
        content_bytes = measured_bytes(content)
        if quota is not None:
            # The account lock is the CALLER's (documents_api, immediately
            # after ownership and before this call) — there is no twin-style
            # programmatic proof that it was taken in PostgreSQL, which is why
            # the race test in tests/test_account_quotas_db.py exists.
            growth = 2 * content_bytes  # the document, plus its version 1
            if growth > 0 and self.stored_bytes(unit, quota.owner_id) + growth > quota.max_bytes:
                raise StorageQuotaReached()
        # INSERT ... SELECT ... WHERE EXISTS rather than letting the foreign key
        # raise: a ForeignKeyViolation aborts the whole transaction and arrives
        # carrying the driver's text, so an ordinary wrong id would cost the
        # caller every other write it had composed.
        row = pg(unit).conn.execute(
            f"INSERT INTO campaign.documents ({_D_INSERT}) "
            f"SELECT %s, %s, %s, %s, %s::jsonb, 1, %s::jsonb, %s, %s, %s, %s, %s, NULL, %s "
            f"WHERE EXISTS (SELECT 1 FROM campaign.campaigns WHERE id = %s) "
            f"ON CONFLICT (campaign_id, created_command_id) WHERE created_command_id IS NOT NULL "
            "DO NOTHING RETURNING id",
            (
                ident.new_id(ident.DOCUMENT),
                campaign_id,
                kind.value,
                type_version,
                json.dumps(content),
                json.dumps({key: 1 for key in content}),
                name_key(str(content.get("name", ""))),
                search_key(content),
                command_id,
                moment,
                moment,
                content_bytes,
                campaign_id,
            ),
        ).fetchone()
        if row is None:
            return self._replay_or_refuse(unit, campaign_id, command_id)
        pg(unit).conn.execute(
            "INSERT INTO campaign.document_versions "
            "(document_id, number, author, summary, changed_fields, restored_from, data, "
            "created_at, updated_at, sealed_at, data_bytes) "
            "SELECT d.id, 1, %s, %s, %s::jsonb, NULL, %s::jsonb, %s, %s, %s, %s "
            "FROM campaign.documents d WHERE d.id = %s AND d.campaign_id = %s",
            (
                writer.value,
                summary,
                json.dumps(list(_changed({}, content))),
                json.dumps(content),
                moment,
                moment,
                None if writer is Author.GM else moment,
                content_bytes,
                row[0],
                campaign_id,
            ),
        )
        found = self.get(unit, campaign_id, row[0])
        if found is None:  # pragma: no cover - both inserts are in this transaction
            raise MissingParent("that document has no version")
        return found

    def _replay_or_refuse(
        self, unit: UnitOfWork, campaign_id: str, command_id: str | None
    ) -> DocumentRecord:
        """Which of the two conditions refused the insert — asked only on the
        way to an answer, so the happy path stays one statement. A second
        `create` carrying a command id that already made a document gets that
        document back; anything else names a campaign that is not there."""
        if command_id is not None:
            made = self.created_by_command(unit, campaign_id, command_id)
            if made is not None:
                return made
        raise MissingParent("no such campaign")

    def created_by_command(self, unit: UnitOfWork, campaign_id: str, command_id: str) -> DocumentRecord | None:
        return self._with_current(unit, campaign_id, "d.created_command_id = %s", command_id)

    def write_fields(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        fields: dict[str, Any],
        author: Author,
        base_write_revision: int | None,
        summary: str = "",
        now: datetime | None = None,
        quota: ByteQuota | None = None,
        bibliography: list[dict[str, Any]] | None = None,
    ) -> DocumentRecord:
        check_summary(summary)
        record = self.hold(unit, campaign_id, document_id)
        if record is None:
            raise MissingParent("no such document in that campaign")
        writer, merged, plan = _planned(record, fields, author, base_write_revision, now, bibliography)
        if plan is None:
            return record
        moment, revision = plan
        # The open-version read and the seal decision move ABOVE the documents
        # UPDATE (only reads move; the write statements' order is unchanged) so
        # a quota'd write can measure the OLD document and OLD open-version
        # bytes before either is overwritten.
        open_row = self._open_version(unit, campaign_id, document_id)
        seals_first = open_row is not None and _seals_first(_version(open_row), writer, moment)
        new_doc_bytes = measured_bytes(merged)
        old_references = _bibliography_json(record.bibliography)
        references = old_references if bibliography is None else _bibliography_json(bibliography)
        new_version_bytes = new_doc_bytes + len(references or "")
        if quota is not None:
            version_growth = new_version_bytes if (open_row is None or seals_first) else (
                new_version_bytes - measured_bytes(open_row[9]) - len(old_references or "")
            )
            growth = (new_doc_bytes - measured_bytes(record.data)) + version_growth
            if growth > 0 and self.stored_bytes(unit, quota.owner_id) + growth > quota.max_bytes:
                raise StorageQuotaReached()
        pg(unit).conn.execute(
            "UPDATE campaign.documents SET data = %s::jsonb, write_revision = %s, "
            "field_revisions = %s::jsonb, name_key = %s, search_key = %s, updated_at = %s, "
            "data_bytes = %s WHERE id = %s AND campaign_id = %s",
            (
                json.dumps(merged),
                revision,
                json.dumps({**record.field_revisions, **{key: revision for key in fields}}),
                name_key(str(merged.get("name", ""))),
                search_key(merged),
                moment,
                new_doc_bytes,
                document_id,
                campaign_id,
            ),
        )
        if seals_first:
            self._seal_open(unit, campaign_id, document_id, moment)
            open_row = None
        number = next_version_number(record.version, open_row is None)
        changed = _changed(self._content_of(unit, campaign_id, document_id, number - 1), merged)
        if open_row is None:
            pg(unit).conn.execute(
                "INSERT INTO campaign.document_versions "
                "(document_id, number, author, summary, changed_fields, restored_from, data, "
                "created_at, updated_at, sealed_at, data_bytes, bibliography) "
                "SELECT d.id, %s, %s, %s, %s::jsonb, NULL, %s::jsonb, %s, %s, %s, %s, %s::jsonb "
                "FROM campaign.documents d WHERE d.id = %s AND d.campaign_id = %s",
                (
                    number,
                    writer.value,
                    summary,
                    json.dumps(list(changed)),
                    json.dumps(merged),
                    moment,
                    moment,
                    None if writer is Author.GM else moment,
                    new_version_bytes,
                    references,
                    document_id,
                    campaign_id,
                ),
            )
        else:
            pg(unit).conn.execute(
                "UPDATE campaign.document_versions v SET data = %s::jsonb, "
                "changed_fields = %s::jsonb, summary = %s, updated_at = %s, data_bytes = %s, bibliography = %s::jsonb "
                "FROM campaign.documents d "
                "WHERE v.document_id = d.id AND d.id = %s AND d.campaign_id = %s "
                "AND v.sealed_at IS NULL",
                (
                    json.dumps(merged),
                    json.dumps(list(changed)),
                    summary or record.version.summary,
                    moment,
                    new_version_bytes,
                    references,
                    document_id,
                    campaign_id,
                ),
            )
        found = self.get(unit, campaign_id, document_id)
        if found is None:  # pragma: no cover - the row is held by this transaction
            raise MissingParent("no such document in that campaign")
        return found

    def _seal_open(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, moment: datetime
    ) -> None:
        """The one statement in this module that seals a version.

        `AND v.sealed_at IS NULL` is what makes a sealed version immutable: no
        `UPDATE` here can reach one, however it is called.
        """
        pg(unit).conn.execute(
            "UPDATE campaign.document_versions v SET sealed_at = %s FROM campaign.documents d "
            "WHERE v.document_id = d.id AND d.id = %s AND d.campaign_id = %s "
            "AND v.sealed_at IS NULL",
            (moment, document_id, campaign_id),
        )

    def seal(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, *, now: datetime | None = None
    ) -> DocumentRecord | None:
        document, _ = self.seal_with_outcome(unit, campaign_id, document_id, now=now)
        return document

    def seal_with_outcome(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, *, now: datetime | None = None
    ) -> tuple[DocumentRecord | None, bool]:
        record = self.hold(unit, campaign_id, document_id)
        if record is None:
            return None, False
        self._seal_open(unit, campaign_id, document_id, now_or(now))
        return self.get(unit, campaign_id, document_id), not record.version.is_sealed

    def restore(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        version_number: int,
        now: datetime | None = None,
        quota: ByteQuota | None = None,
    ) -> DocumentRecord:
        record = self.hold(unit, campaign_id, document_id)
        if record is None:
            raise MissingParent("no such document in that campaign")
        kind = _writable_kind(record)
        chosen = self.snapshot(unit, campaign_id, document_id, version_number)
        plan = _restoring(record, kind, chosen, now)
        if plan is None:
            return record
        content, changed, moment, revision, sources = plan
        content_bytes = measured_bytes(content)
        bibliography = _bibliography_json(sources)
        version_bytes = content_bytes + len(bibliography or "")
        if quota is not None:
            # A restore always seals the open version and appends a new one:
            # the document is rewritten to `content`, and the new version
            # carries `content` too.
            growth = content_bytes - measured_bytes(record.data) + version_bytes
            if growth > 0 and self.stored_bytes(unit, quota.owner_id) + growth > quota.max_bytes:
                raise StorageQuotaReached()
        number = next_version_number(record.version, True)
        self._seal_open(unit, campaign_id, document_id, moment)
        pg(unit).conn.execute(
            "INSERT INTO campaign.document_versions "
            "(document_id, number, author, summary, changed_fields, restored_from, data, "
            "created_at, updated_at, sealed_at, data_bytes, bibliography) "
            "SELECT d.id, %s, %s, '', %s::jsonb, %s, %s::jsonb, %s, %s, %s, %s, %s::jsonb "
            "FROM campaign.documents d WHERE d.id = %s AND d.campaign_id = %s",
            (
                number,
                Author.GM.value,
                json.dumps(list(changed)),
                version_number,
                json.dumps(content),
                moment,
                moment,
                moment,
                version_bytes,
                bibliography,
                document_id,
                campaign_id,
            ),
        )
        pg(unit).conn.execute(
            "UPDATE campaign.documents SET data = %s::jsonb, write_revision = %s, "
            "field_revisions = %s::jsonb, name_key = %s, search_key = %s, updated_at = %s, "
            "data_bytes = %s WHERE id = %s AND campaign_id = %s",
            (
                json.dumps(content),
                revision,
                json.dumps({**record.field_revisions, **{key: revision for key in changed}}),
                name_key(str(content.get("name", ""))),
                search_key(content),
                moment,
                content_bytes,
                document_id,
                campaign_id,
            ),
        )
        found = self.get(unit, campaign_id, document_id)
        if found is None:  # pragma: no cover - the row is held by this transaction
            raise MissingParent("no such document in that campaign")
        return found

    def set_archived(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        archived: bool,
        now: datetime | None = None,
    ) -> bool:
        flag, moment = check_archived(archived), now_or(now)
        if self.hold(unit, campaign_id, document_id) is None:
            return False
        changed = pg(unit).conn.execute(
            "UPDATE campaign.documents SET archived_at = %s "
            "WHERE id = %s AND campaign_id = %s AND (archived_at IS NULL) = %s RETURNING id",
            (moment if flag else None, document_id, campaign_id, flag),
        ).fetchone()
        return changed is not None

    def delete(self, unit: UnitOfWork, campaign_id: str, document_id: str) -> bool:
        if self.hold(unit, campaign_id, document_id) is None:
            return False
        gone = pg(unit).conn.execute(
            "DELETE FROM campaign.documents WHERE id = %s AND campaign_id = %s RETURNING id",
            (document_id, campaign_id),
        ).fetchone()
        return gone is not None

    def _seat_is_live(self, unit: UnitOfWork, campaign_id: str, participant_id: str) -> bool:
        """Whether that campaign has that seat and it is not removed — read, and
        deliberately NOT locked (inferred decision 9)."""
        return (
            pg(unit).conn.execute(
                "SELECT 1 FROM campaign.participants "
                "WHERE id = %s AND campaign_id = %s AND removed_at IS NULL",
                (participant_id, campaign_id),
            ).fetchone()
            is not None
        )

    def link_character_sheet(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, *, participant_id: str
    ) -> bool:
        record = _linkable(self.hold(unit, campaign_id, document_id))
        live = self._seat_is_live(unit, campaign_id, participant_id)
        if not _needs_link(record, live, participant_id):
            return False
        conn = pg(unit).conn
        changed: tuple | None = None
        try:
            # A savepoint, because the one refusal this statement cannot express
            # in its WHERE — the seat already has another sheet — is the partial
            # unique index's, and a UniqueViolation would otherwise abort the
            # caller's whole transaction. The index decides it, so two links
            # racing for one seat leave exactly one.
            with conn.transaction():
                changed = conn.execute(
                    "UPDATE campaign.documents SET linked_participant_id = %s "
                    "WHERE id = %s AND campaign_id = %s AND linked_participant_id IS NULL "
                    "RETURNING id",
                    (participant_id, document_id, campaign_id),
                ).fetchone()
        except psycopg.errors.UniqueViolation:
            # Its DETAIL quotes the seat's id. The refusal is raised below,
            # OUTSIDE this handler: raised in here, even `from None`, it would
            # carry the driver's error on `__context__`.
            changed = None
        if changed is None:
            raise SheetAlreadyLinked(document_id, participant_id)
        return True

    def unlink_character_sheet(
        self, unit: UnitOfWork, campaign_id: str, document_id: str
    ) -> str | None:
        record = self.hold(unit, campaign_id, document_id)
        if record is None:
            raise MissingParent("no such document in that campaign")
        if record.linked_participant_id is None:
            return None
        pg(unit).conn.execute(
            "UPDATE campaign.documents SET linked_participant_id = NULL "
            "WHERE id = %s AND campaign_id = %s",
            (document_id, campaign_id),
        )
        return record.linked_participant_id

    def sheet_for_participant(
        self, unit: UnitOfWork, campaign_id: str, participant_id: str
    ) -> DocumentRecord | None:
        return self._with_current(
            unit, campaign_id,
            "d.linked_participant_id = %s "
            "AND EXISTS (SELECT 1 FROM campaign.participants p "
            "WHERE p.id = d.linked_participant_id AND p.campaign_id = d.campaign_id "
            "AND p.removed_at IS NULL)",
            participant_id,
        )


# ── The rules both worlds obey, spelled once ─────────────────────────────────


def _minted(
    doc_type: DocumentTypeId | str,
    type_version: int,
    data: dict[str, Any],
    author: Author | str,
    now: datetime | None,
    summary: str = "",
) -> tuple[DocumentTypeId, Author, dict[str, Any], datetime]:
    """Everything `create` checks before either world writes a row, so the twin
    and PostgreSQL cannot disagree about which creates are refused — version
    1's `summary` included (`1kg.5.4`)."""
    kind = check_type(doc_type)
    writer = check_author(author)
    _require_current_type_version(kind, type_version)
    _validated(kind, type_version, data)
    check_summary(summary)
    content = dict(data)
    # Bounded here, before the statement: a CHECK the application did not
    # enforce first comes back as a driver error whose DETAIL quotes the row.
    name_key(str(content.get("name", "")))
    return kind, writer, content, now_or(now)


def _seals_first(open_version: VersionRecord, writer: Author, moment: datetime) -> bool:
    """CANVAS-34's two automatic seals, and no others: another author's write,
    and `SEAL_IDLE_S` of idleness. Only a `gm` version is ever open — an
    `assistant` version is sealed as it is written — so the author rule is what
    makes an assistant's write close the GM's staging row."""
    if open_version.author != writer.value:
        return True
    return (moment - open_version.updated_at).total_seconds() >= SEAL_IDLE_S


def _planned(
    record: DocumentRecord,
    fields: dict[str, Any],
    author: Author | str,
    base_write_revision: int | None,
    now: datetime | None,
    bibliography: list[dict[str, Any]] | None = None,
) -> tuple[Author, dict[str, Any], tuple[datetime, int] | None]:
    """Everything `write_fields` decides before either world writes a row: the
    refusals, the merge, and the new revision — or `None` for the no-op."""
    writer = check_author(author)
    changes_bibliography = bibliography is not None and bibliography != record.bibliography
    if bibliography is not None:
        if record.type != DocumentTypeId.LORE.value or writer is not Author.GM or base_write_revision is None:
            raise ValueError("bibliography requires a GM write to Lore at the current revision")
        _BIBLIOGRAPHY.validate_python(bibliography)
        if base_write_revision > record.write_revision:
            raise UnknownWriteRevision(base_write_revision, record.write_revision)
        if changes_bibliography and base_write_revision < record.write_revision:
            raise BibliographyConflict()
    if not fields and not changes_bibliography:
        return writer, record.data, None
    kind = check_type(record.type)
    _require_current_type_version(kind, record.type_version)
    if base_write_revision is not None:
        if base_write_revision > record.write_revision:
            raise UnknownWriteRevision(base_write_revision, record.write_revision)
        moved = stale_fields(record, base_write_revision, fields)
        if moved:
            raise FieldConflict(moved, record.write_revision)
    merged = {**record.data, **fields}
    _validated(kind, record.type_version, merged)
    name_key(str(merged.get("name", "")))
    return writer, merged, (now_or(now), next_write_revision(record.write_revision))


def _linkable(record: DocumentRecord | None) -> DocumentRecord:
    """B-4's first two decisions, spelled once for both worlds: the document
    (`MissingParent`), then its TYPE (`NotLinkable`) — the type and not the
    registry's `audience` flag, which O-2 narrowed to reveal seeding."""
    if record is None:
        raise MissingParent("no such document in that campaign")
    if record.type != DocumentTypeId.CHARACTER_SHEET.value:
        raise NotLinkable(record.type)
    return record


def _needs_link(record: DocumentRecord, seat_is_live: bool, participant_id: str) -> bool:
    """B-4's next three: a missing, foreign or removed seat (`MissingParent`,
    B-1), then `False` for a sheet already linked to that seat, then
    `SheetAlreadyLinked` for one linked to another — never a re-point. The
    sixth, a seat that already has another sheet, is each world's own."""
    if not seat_is_live:
        raise MissingParent("no such seat in that campaign")
    if record.linked_participant_id == participant_id:
        return False
    if record.linked_participant_id is not None:
        raise SheetAlreadyLinked(record.id, participant_id)
    return True


def _writable_kind(record: DocumentRecord) -> DocumentTypeId:
    """The document's type, refused when its stored type version is not this
    build's — B-6's step 2, taken before `restore` reads the chosen version so
    that a missing number cannot mask a stale type."""
    kind = check_type(record.type)
    _require_current_type_version(kind, record.type_version)
    return kind


def _restoring(
    record: DocumentRecord,
    kind: DocumentTypeId,
    chosen: VersionSnapshot | None,
    now: datetime | None,
) -> tuple[dict[str, Any], tuple[str, ...], datetime, int, list[dict[str, Any]] | None] | None:
    """Everything `restore` decides between reading the chosen version and
    writing a row, spelled once for both worlds: the refusal of a missing
    version, B-5's equal-content no-op (`None`), the whole-document validation,
    and the content, changed keys, clock and revision of the new version."""
    if chosen is None:
        raise MissingParent("no such version of that document")
    content = dict(chosen.data)
    if content == record.data and chosen.bibliography == record.bibliography:
        return None
    _validated(kind, record.type_version, content)
    name_key(str(content.get("name", "")))
    return (
        content,
        _changed(record.data, content),
        now_or(now),
        next_write_revision(record.write_revision),
        chosen.bibliography,
    )


# ── The in-memory twin ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class _DocumentRow:
    """What the twin keeps per document. It is **not** `DocumentRecord`: that
    carries the current version, which is derived, and a derived value stored
    beside the rows it summarises is a second thing that can be wrong."""

    id: str
    campaign_id: str
    type: str
    type_version: int
    data: dict[str, Any] = field(repr=False)
    write_revision: int
    field_revisions: dict[str, int]
    name_key: str = field(repr=False)
    search_key: str = field(repr=False)
    linked_participant_id: str | None
    created_command_id: str | None
    created_at: datetime
    updated_at: datetime
    archived_at: datetime | None
    #: A deleted document (B-10). The tombstone keeps only its id and campaign.
    gone: bool = False


#: The timestamps a tombstone carries: nothing about the deleted row survives.
_GONE_AT = datetime.fromtimestamp(0, UTC)


def _tombstone(row: _DocumentRow) -> _DocumentRow:
    """What a deleted document leaves in the twin: its id and its campaign, and
    no field text, folded key, link or command id of any kind."""
    return _DocumentRow(
        id=row.id,
        campaign_id=row.campaign_id,
        type="",
        type_version=0,
        data={},
        write_revision=0,
        field_revisions={},
        name_key="",
        search_key="",
        linked_participant_id=None,
        created_command_id=None,
        created_at=_GONE_AT,
        updated_at=_GONE_AT,
        archived_at=None,
        gone=True,
    )


def _in_library_order(rows: list[_DocumentRow], order: LibrarySort) -> list[_DocumentRow]:
    """The twin's half of `_LIBRARY_ORDER`, by code point as `COLLATE "C"`
    orders. Recent is newest first with the id ascending among equals: a sort
    by id, then a stable sort by time reversed, which keeps equals in id order
    (`seats_for_user` does the same)."""
    if order is LibrarySort.NAME:
        return sorted(rows, key=lambda row: (row.name_key, row.id))
    by_id = sorted(rows, key=lambda row: row.id)
    return sorted(by_id, key=lambda row: row.updated_at, reverse=True)


def _comes_after(row: _DocumentRow, anchor: _DocumentRow, order: LibrarySort) -> bool:
    """The twin's half of `_LIBRARY_AFTER`: strictly after the anchor in that
    total order."""
    if order is LibrarySort.NAME:
        return (row.name_key, row.id) > (anchor.name_key, anchor.id)
    return row.updated_at < anchor.updated_at or (
        row.updated_at == anchor.updated_at and row.id > anchor.id
    )


@dataclass(frozen=True)
class _VersionRow:
    version: VersionRecord
    data: dict[str, Any] = field(repr=False)
    bibliography: list[dict[str, Any]] | None = field(default=None, repr=False)


def _version_key(document_id: str, number: int) -> str:
    return f"{document_id}#{number}"


class InMemoryDocumentStore:
    """The twin. It keeps every rule the parametrised suite asserts — the one
    open version, the sealing triggers, the per-field conflict, the merge that
    rebases a stale-but-compatible write, the folded keys — because a rule the
    fake is not obliged to keep is a rule it will drift on.

    Its tables are the database's, shared with the other twins
    (`campaign_store.shared_rows`), so a document whose campaign does not exist
    is refused here as a foreign key refuses it there, and every write is staged
    through `Staging` so a second reader sees what READ COMMITTED would show it
    and a rollback needs no undo.

    **It supports ONE open writer and models no conflict.** Its transactions are
    serial, so every race — two writes on one document, two creates with one
    command id — is proved against PostgreSQL with two connections in
    `tests/test_document_db.py`, never by nesting units here.
    """

    def __init__(self, db: InMemoryDatabase) -> None:
        self._db = db
        self._campaigns: Staging[Any] = shared_rows(db, "campaigns")
        self._participants: Staging[Participant] = shared_rows(db, "participants")
        self._documents: Staging[_DocumentRow] = shared_rows(db, "documents")
        self._versions: Staging[_VersionRow] = shared_rows(db, "document_versions")

    # ── Reads ────────────────────────────────────────────────────────────────

    def get(
        self, unit: UnitOfWork, campaign_id: str, document_id: str
    ) -> DocumentRecord | None:
        twin = fake(unit)
        row = self._row(twin, campaign_id, document_id)
        return None if row is None else self._with_current(twin, row)

    def _live(self, twin: InMemoryTransaction) -> dict[str, _DocumentRow]:
        """Every document this transaction can see, **tombstones hidden**. The
        one caller of the documents table's `visible(`, pinned by a test that
        reads this module: a second direct reader would see a deleted document
        that PostgreSQL no longer has."""
        return {key: row for key, row in self._documents.visible(twin).items() if not row.gone}

    def _row(
        self, twin: InMemoryTransaction, campaign_id: str, document_id: str
    ) -> _DocumentRow | None:
        found = self._live(twin).get(document_id)
        return None if found is None or found.campaign_id != campaign_id else found

    def _versions_of(self, twin: InMemoryTransaction, document_id: str) -> list[_VersionRow]:
        rows = [v for v in self._versions.visible(twin).values() if v.version.document_id == document_id]
        return sorted(rows, key=lambda v: v.version.number)

    def _with_current(self, twin: InMemoryTransaction, row: _DocumentRow) -> DocumentRecord:
        history = self._versions_of(twin, row.id)
        if not history:  # pragma: no cover - the twin writes the pair together
            raise MissingParent("that document has no version")
        return DocumentRecord(
            id=row.id,
            campaign_id=row.campaign_id,
            type=row.type,
            type_version=row.type_version,
            data=row.data,
            write_revision=row.write_revision,
            field_revisions=row.field_revisions,
            archived_at=row.archived_at,
            linked_participant_id=row.linked_participant_id,
            created_at=row.created_at,
            updated_at=row.updated_at,
            version=history[-1].version,
            bibliography=history[-1].bibliography,
        )

    def _open_version(self, twin: InMemoryTransaction, document_id: str) -> _VersionRow | None:
        for row in self._versions_of(twin, document_id):
            if row.version.sealed_at is None:
                return row
        return None

    def history(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        before_number: int | None,
        limit: int,
    ) -> list[VersionRecord]:
        twin = fake(unit)
        page = check_page(limit, HISTORY_PAGE_MAX_ITEMS)
        rows = (
            []
            if self._row(twin, campaign_id, document_id) is None
            else self._versions_of(twin, document_id)
        )
        if before_number is not None and not any(v.version.number == before_number for v in rows):
            raise UnknownCursor("history")
        newest = [v.version for v in reversed(rows)]
        if before_number is not None:
            newest = [v for v in newest if v.number < before_number]
        return newest[:page]

    def snapshot(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, version_number: int
    ) -> VersionSnapshot | None:
        twin = fake(unit)
        row = self._row(twin, campaign_id, document_id)
        if row is None:
            return None
        for found in self._versions_of(twin, document_id):
            if found.version.number == version_number:
                return VersionSnapshot(found.version, row.type, row.type_version, found.data, found.bibliography)
        return None

    def list_documents(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        *,
        types: Sequence[DocumentTypeId | str],
        archived: bool,
        search: str = "",
        sort: LibrarySort | str = LibrarySort.RECENT,
        after_id: str | None = None,
        limit: int,
    ) -> list[LibraryRow]:
        kinds, flag, term, order, page = _library_terms(types, archived, search, sort, limit)
        live = self._live(fake(unit))
        rows = [
            row
            for row in live.values()
            if row.campaign_id == campaign_id
            and row.type in kinds
            and (row.archived_at is not None) == flag
            and term in row.search_key
        ]
        if after_id is not None:
            anchor = live.get(after_id)
            if anchor is None or anchor.campaign_id != campaign_id:
                raise UnknownCursor("library")
            rows = [row for row in rows if _comes_after(row, anchor, order)]
        return [
            _library_row(
                (row.id, row.type, row.type_version),
                (row.data.get("name"), row.data.get("qualifier"), row.data.get("tags")),
                row.archived_at,
                row.updated_at,
            )
            for row in _in_library_order(rows, order)[:page]
        ]

    def stored_bytes(self, unit: UnitOfWork, owner_id: int) -> int:
        twin = fake(unit)
        owned = {cid for cid, c in self._campaigns.visible(twin).items() if c.owner_id == owner_id}
        live = {doc_id: row for doc_id, row in self._live(twin).items() if row.campaign_id in owned}
        total = sum(measured_bytes(row.data) for row in live.values())
        total += sum(
            measured_bytes(v.data) + len(_bibliography_json(v.bibliography) or "")
            for v in self._versions.visible(twin).values()
            if v.version.document_id in live
        )
        return total

    # ── Mutators ─────────────────────────────────────────────────────────────

    def _claim_portrait(self, twin: InMemoryTransaction, campaign_id: str, data: Mapping[str, Any]) -> None:
        portrait = data.get("portrait")
        if isinstance(portrait, Mapping) and isinstance(asset_id := portrait.get("asset_id"), str):
            claim_twin_attachment(self._db, twin, campaign_id, asset_id)

    def hold(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        transaction_timeout_s: float | None = None,
    ) -> DocumentRecord | None:
        twin = fake(unit)
        twin.note_row_lock()
        twin.transaction_bound(transaction_timeout_s)
        row = self._row(twin, campaign_id, document_id)
        return None if row is None else self._with_current(twin, row)

    def create(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        *,
        doc_type: DocumentTypeId,
        type_version: int,
        data: dict[str, Any],
        author: Author,
        command_id: str | None = None,
        summary: str = "",
        now: datetime | None = None,
        quota: ByteQuota | None = None,
    ) -> DocumentRecord:
        twin = fake(unit)
        kind, writer, content, moment = _minted(doc_type, type_version, data, author, now, summary)
        if campaign_id not in self._campaigns.visible(twin):
            raise MissingParent("no such campaign")
        if command_id is not None:
            existing = self.created_by_command(unit, campaign_id, command_id)
            if existing is not None:
                return existing
        if quota is not None:
            _require_account_lock(twin, quota)
            growth = 2 * measured_bytes(content)  # the document, plus its version 1
            if growth > 0 and self.stored_bytes(unit, quota.owner_id) + growth > quota.max_bytes:
                raise StorageQuotaReached()
        row = _DocumentRow(
            id=ident.new_id(ident.DOCUMENT),
            campaign_id=campaign_id,
            type=kind.value,
            type_version=type_version,
            data=content,
            write_revision=1,
            field_revisions={key: 1 for key in content},
            name_key=name_key(str(content.get("name", ""))),
            search_key=search_key(content),
            linked_participant_id=None,
            created_command_id=command_id,
            created_at=moment,
            updated_at=moment,
            archived_at=None,
        )
        self._claim_portrait(twin, campaign_id, content)
        self._documents.add(twin, row.id, row)
        self._append(
            twin,
            row.id,
            number=1,
            writer=writer,
            summary=summary,
            changed=_changed({}, content),
            data=content,
            moment=moment,
        )
        return self._with_current(twin, row)

    def created_by_command(self, unit: UnitOfWork, campaign_id: str, command_id: str) -> DocumentRecord | None:
        twin = fake(unit)
        for row in self._live(twin).values():
            if row.campaign_id == campaign_id and row.created_command_id == command_id:
                return self._with_current(twin, row)
        return None

    def _append(
        self,
        twin: InMemoryTransaction,
        document_id: str,
        *,
        number: int,
        writer: Author,
        summary: str,
        changed: tuple[str, ...],
        data: dict[str, Any],
        moment: datetime,
        restored_from: int | None = None,
        bibliography: list[dict[str, Any]] | None = None,
    ) -> None:
        """Append a version. Only a GM's ordinary write opens one: an
        assistant's version, and a restore's, are sealed as they are written."""
        version = VersionRecord(
            document_id=document_id,
            number=number,
            author=writer.value,
            summary=summary,
            changed_fields=changed,
            restored_from=restored_from,
            sealed_at=None if writer is Author.GM and restored_from is None else moment,
            created_at=moment,
            updated_at=moment,
        )
        self._versions.add(twin, _version_key(document_id, number), _VersionRow(version, data, bibliography))

    def write_fields(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        fields: dict[str, Any],
        author: Author,
        base_write_revision: int | None,
        summary: str = "",
        now: datetime | None = None,
        quota: ByteQuota | None = None,
        bibliography: list[dict[str, Any]] | None = None,
    ) -> DocumentRecord:
        check_summary(summary)
        twin = fake(unit)
        record = self.hold(unit, campaign_id, document_id)
        if record is None:
            raise MissingParent("no such document in that campaign")
        writer, merged, plan = _planned(record, fields, author, base_write_revision, now, bibliography)
        if plan is None:
            return record
        moment, revision = plan
        # Read the open version and decide sealing BEFORE the document row is
        # replaced, so a quota'd write can measure the OLD document and OLD
        # open-version bytes (Postgres implementation, same reason).
        open_row = self._open_version(twin, document_id)
        seals_first = open_row is not None and _seals_first(open_row.version, writer, moment)
        new_doc_bytes = measured_bytes(merged)
        references = record.bibliography if bibliography is None else bibliography
        if quota is not None:
            _require_account_lock(twin, quota)
            new_version_bytes = new_doc_bytes + len(_bibliography_json(references) or "")
            if open_row is None or seals_first:
                version_growth = new_version_bytes
            else:
                version_growth = new_version_bytes - measured_bytes(open_row.data) - len(
                    _bibliography_json(open_row.bibliography) or ""
                )
            growth = (new_doc_bytes - measured_bytes(record.data)) + version_growth
            if growth > 0 and self.stored_bytes(unit, quota.owner_id) + growth > quota.max_bytes:
                raise StorageQuotaReached()
        number = next_version_number(record.version, open_row is None or seals_first)
        row = self._live(twin)[document_id]
        self._claim_portrait(twin, campaign_id, merged)
        self._documents.replace(
            twin,
            document_id,
            _DocumentRow(
                id=row.id,
                campaign_id=row.campaign_id,
                type=row.type,
                type_version=row.type_version,
                data=merged,
                write_revision=revision,
                field_revisions={**row.field_revisions, **{key: revision for key in fields}},
                name_key=name_key(str(merged.get("name", ""))),
                search_key=search_key(merged),
                linked_participant_id=row.linked_participant_id,
                created_command_id=row.created_command_id,
                created_at=row.created_at,
                updated_at=moment,
                archived_at=row.archived_at,
            ),
        )
        if seals_first:
            self._seal_open(twin, document_id, moment)
            open_row = None
        previous = self._versions.visible(twin).get(_version_key(document_id, number - 1))
        changed = _changed({} if previous is None else previous.data, merged)
        if open_row is None:
            self._append(
                twin,
                document_id,
                number=number,
                writer=writer,
                summary=summary,
                changed=changed,
                data=merged,
                moment=moment,
                bibliography=references,
            )
        else:
            was = open_row.version
            self._versions.replace(
                twin,
                _version_key(document_id, number),
                _VersionRow(
                    VersionRecord(
                        document_id=was.document_id,
                        number=was.number,
                        author=was.author,
                        summary=summary or was.summary,
                        changed_fields=changed,
                        restored_from=was.restored_from,
                        sealed_at=None,
                        created_at=was.created_at,
                        updated_at=moment,
                    ),
                    merged,
                    references,
                ),
            )
        return self._with_current(twin, self._live(twin)[document_id])

    def _seal_open(
        self, twin: InMemoryTransaction, document_id: str, moment: datetime
    ) -> None:
        """The twin's half of the one rule that makes a sealed version
        immutable: only a row whose `sealed_at` is None is ever replaced, and
        only its `sealed_at` changes."""
        open_row = self._open_version(twin, document_id)
        if open_row is None:
            return
        was = open_row.version
        self._versions.replace(
            twin,
            _version_key(document_id, was.number),
            replace(open_row, version=replace(was, sealed_at=moment)),
        )

    def seal(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, *, now: datetime | None = None
    ) -> DocumentRecord | None:
        document, _ = self.seal_with_outcome(unit, campaign_id, document_id, now=now)
        return document

    def seal_with_outcome(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, *, now: datetime | None = None
    ) -> tuple[DocumentRecord | None, bool]:
        twin = fake(unit)
        record = self.hold(unit, campaign_id, document_id)
        if record is None:
            return None, False
        self._seal_open(twin, document_id, now_or(now))
        return self.get(unit, campaign_id, document_id), not record.version.is_sealed

    def set_archived(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        archived: bool,
        now: datetime | None = None,
    ) -> bool:
        flag, moment = check_archived(archived), now_or(now)
        record = self.hold(unit, campaign_id, document_id)
        if record is None or record.is_archived == flag:
            return False
        twin = fake(unit)
        row = self._live(twin)[document_id]
        self._documents.replace(
            twin, document_id, replace(row, archived_at=moment if flag else None)
        )
        return True

    def restore(
        self,
        unit: UnitOfWork,
        campaign_id: str,
        document_id: str,
        *,
        version_number: int,
        now: datetime | None = None,
        quota: ByteQuota | None = None,
    ) -> DocumentRecord:
        twin = fake(unit)
        record = self.hold(unit, campaign_id, document_id)
        if record is None:
            raise MissingParent("no such document in that campaign")
        kind = _writable_kind(record)
        chosen = self.snapshot(unit, campaign_id, document_id, version_number)
        plan = _restoring(record, kind, chosen, now)
        if plan is None:
            return record
        content, changed, moment, revision, bibliography = plan
        if quota is not None:
            _require_account_lock(twin, quota)
            # A restore always seals the open version and appends a new one.
            growth = 2 * measured_bytes(content) - measured_bytes(record.data) + len(
                _bibliography_json(bibliography) or ""
            )
            if growth > 0 and self.stored_bytes(unit, quota.owner_id) + growth > quota.max_bytes:
                raise StorageQuotaReached()
        number = next_version_number(record.version, True)
        self._claim_portrait(twin, campaign_id, content)
        self._seal_open(twin, document_id, moment)
        self._append(
            twin,
            document_id,
            number=number,
            writer=Author.GM,
            summary="",
            changed=changed,
            data=content,
            moment=moment,
            restored_from=version_number,
            bibliography=bibliography,
        )
        row = self._live(twin)[document_id]
        self._documents.replace(
            twin,
            document_id,
            replace(
                row,
                data=content,
                write_revision=revision,
                field_revisions={**row.field_revisions, **{key: revision for key in changed}},
                name_key=name_key(str(content.get("name", ""))),
                search_key=search_key(content),
                updated_at=moment,
            ),
        )
        return self._with_current(twin, self._live(twin)[document_id])

    def delete(self, unit: UnitOfWork, campaign_id: str, document_id: str) -> bool:
        if self.hold(unit, campaign_id, document_id) is None:
            return False
        twin = fake(unit)
        self._documents.replace(twin, document_id, _tombstone(self._live(twin)[document_id]))
        for row in self._versions_of(twin, document_id):
            self._versions.remove(twin, _version_key(document_id, row.version.number))
        return True

    def _seat_is_live(
        self, twin: InMemoryTransaction, campaign_id: str, participant_id: str
    ) -> bool:
        seat = self._participants.visible(twin).get(participant_id)
        return seat is not None and seat.campaign_id == campaign_id and seat.is_active

    def link_character_sheet(
        self, unit: UnitOfWork, campaign_id: str, document_id: str, *, participant_id: str
    ) -> bool:
        twin = fake(unit)
        record = _linkable(self.hold(unit, campaign_id, document_id))
        live = self._seat_is_live(twin, campaign_id, participant_id)
        if not _needs_link(record, live, participant_id):
            return False
        # `documents_participant_uidx`, kept here as the index keeps it there:
        # over the rows this unit can see, tombstones excluded.
        if any(
            row.linked_participant_id == participant_id
            for row in self._live(twin).values()
            if row.id != document_id
        ):
            raise SheetAlreadyLinked(document_id, participant_id)
        row = self._live(twin)[document_id]
        self._documents.replace(
            twin, document_id, replace(row, linked_participant_id=participant_id)
        )
        return True

    def unlink_character_sheet(
        self, unit: UnitOfWork, campaign_id: str, document_id: str
    ) -> str | None:
        record = self.hold(unit, campaign_id, document_id)
        if record is None:
            raise MissingParent("no such document in that campaign")
        if record.linked_participant_id is None:
            return None
        twin = fake(unit)
        row = self._live(twin)[document_id]
        self._documents.replace(twin, document_id, replace(row, linked_participant_id=None))
        return record.linked_participant_id

    def sheet_for_participant(
        self, unit: UnitOfWork, campaign_id: str, participant_id: str
    ) -> DocumentRecord | None:
        twin = fake(unit)
        if not self._seat_is_live(twin, campaign_id, participant_id):
            return None
        for row in self._live(twin).values():
            if row.campaign_id == campaign_id and row.linked_participant_id == participant_id:
                return self._with_current(twin, row)
        return None
