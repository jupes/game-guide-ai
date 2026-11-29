"""What `service/document_store.py` promises the schema, the records and the
logs (1kg.5.1, slice A).

Three kinds of assertion live here, and all three run on any machine — no
database, so they also count towards the coverage floor, which the integration
step (`--no-cov`) does not:

* **the migration and the module agree** — every bound the application checks
  before a statement runs is the bound `0008` carries, because a `CHECK` the
  application did not enforce first comes back as a driver error whose `DETAIL`
  quotes the failing row (SEC-20);
* **the module's own statements**, read rather than trusted — no `UPDATE` can
  reach a sealed version, no statement touches a version without naming the
  campaign, and no row lock is stronger than `FOR NO KEY UPDATE` (RQ-3);
* **nothing private escapes** — not into a log line, not into an exception, not
  into a `repr()` (SEC-20, X-7).

The behaviour both worlds must share is in `tests/test_document_db.py`, which
runs the same suite against the twin and against PostgreSQL.
"""

from __future__ import annotations

import ast
import inspect
import logging
import re
from dataclasses import fields as dataclass_fields
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from service import document_store as docs
from service.audit_log import ACTION_DETAIL, AuditAction, MintedId, accepts
from service.campaign_identity import DOCUMENT, PARTICIPANT, id_check_regex
from service.campaign_store import InMemoryCampaignStore, MissingParent, shared_rows
from service.db import InMemoryDatabase
from service.document_store import (
    NAME_KEY_MAX,
    SEAL_IDLE_S,
    SEARCH_KEY_MAX,
    SEARCHED_KEYS,
    TYPE_MAX_CHARS,
    DocumentRecord,
    FieldConflict,
    InMemoryDocumentStore,
    LibraryRow,
    StaleTypeVersion,
    UnknownCursor,
    UnknownWriteRevision,
    VersionRecord,
    VersionSnapshot,
    check_author,
    check_page,
    check_summary,
    check_type,
    name_key,
    search_key,
    stale_fields,
)
from service.participant_store import InMemoryParticipantStore
from service.workbench_contracts import (
    HISTORY_PAGE_MAX_ITEMS,
    LIBRARY_PAGE_MAX_ITEMS,
    LIST_FIELD_MAX_ITEMS,
    LIST_ITEM_MAX_CHARS,
    MAX_CHANGED_FIELDS,
    TEXT_FIELD_MAX_CHARS,
    VERSION_NUMBER_MAX,
    WRITE_REVISION_MAX,
    Author,
    DocumentTypeId,
    LibrarySort,
)

#: The ONE place this bead's migration number appears in Python (lead ruling
#: R-7). The lead renumbers at merge if a parallel bead took 0007 first; this
#: constant and the filename, the generated `manifest.txt` line and the
#: `docs/migrations.md` row are the only three places it occurs.
DOCUMENT_MIGRATION = "0008_document_schema.sql"

SQL = (
    Path(__file__).resolve().parents[1] / "sql" / "migrations" / DOCUMENT_MIGRATION
).read_text(encoding="utf-8")
SOURCE = inspect.getsource(docs)

CAMPAIGN = "cmp_" + "a" * 22


# ── The migration and the module agree ───────────────────────────────────────


def test_the_document_id_is_constrained_by_the_registrys_own_regex():
    assert f"CHECK (id ~ '{id_check_regex(DOCUMENT)}')" in SQL


@pytest.mark.parametrize(
    ("pattern", "expected"),
    [
        (r"length\(name_key\) <= (\d+)", NAME_KEY_MAX),
        (r"length\(search_key\) <= (\d+)", SEARCH_KEY_MAX),
        (r"length\(type\) BETWEEN 1 AND (\d+)", TYPE_MAX_CHARS),
        (r"length\(summary\) <= (\d+)", TEXT_FIELD_MAX_CHARS),
        (r"write_revision BETWEEN 1 AND (\d+)", WRITE_REVISION_MAX),
        (r"number\s+INT NOT NULL CHECK \(number BETWEEN 1 AND (\d+)\)", VERSION_NUMBER_MAX),
        (r"jsonb_array_length\(changed_fields\) <= (\d+)", MAX_CHANGED_FIELDS),
        (r"type_version BETWEEN 1 AND (\d+)", 1000),
    ],
)
def test_every_bound_the_application_checks_is_the_number_the_migration_checks(
    pattern: str, expected: int
):
    """G-1's shape, for this bead. NFKC expands and a document's fields are
    bounded in Python first; if one of these numbers and the column's `CHECK`
    ever disagreed, the twin would store a row PostgreSQL refuses with an error
    quoting it, which is the one thing SEC-20 forbids."""
    found = re.search(pattern, SQL)
    assert found is not None, f"{DOCUMENT_MIGRATION} no longer carries {pattern!r}"
    assert int(found.group(1)) == expected


def test_the_idle_seal_is_one_named_constant_of_ten_minutes():
    """CANVAS-34's "ten minutes idle", spelled once. A second spelling of it is
    a second thing to keep in step."""
    assert SEAL_IDLE_S == 600
    assert len(re.findall(r"\b600\b", SOURCE)) == 1, "600 appears more than once in the module"


@pytest.mark.parametrize(
    ("index", "table", "where"),
    [
        ("document_versions_open_uidx", "campaign.document_versions", "WHERE sealed_at IS NULL"),
        ("documents_command_uidx", "campaign.documents", "WHERE created_command_id IS NOT NULL"),
        (
            "documents_participant_uidx",
            "campaign.documents",
            "WHERE linked_participant_id IS NOT NULL",
        ),
    ],
)
def test_every_unique_index_over_a_mutated_column_stays_partial(
    index: str, table: str, where: str
):
    """RQ-3, pinned as text the way `test_every_digest_is_looked_up_by_a_unique_index`
    pins `link_digest`'s. PostgreSQL builds a table's key columns from its
    NON-partial unique indexes, so a full unique index over a column this store
    updates would escalate every such UPDATE from FOR NO KEY UPDATE to FOR
    UPDATE and start deadlocking with the FOR KEY SHARE a foreign-key check
    takes. Proved on a server in `tests/test_document_db.py`."""
    found = re.search(rf"CREATE UNIQUE INDEX {index}\s+ON {re.escape(table)} \(([^)]*)\)(.*)", SQL)
    assert found is not None, f"{DOCUMENT_MIGRATION} no longer creates {index}"
    assert where in found.group(2), f"{index} must stay partial"


@pytest.mark.parametrize(
    "index",
    [
        "documents_active_recent_idx",
        "documents_archived_recent_idx",
        "documents_active_name_idx",
        "documents_archived_name_idx",
    ],
)
def test_the_library_indexes_are_campaign_scoped_and_partial_on_the_archive_filter(index: str):
    """A category is a SET of types (LIB-3), so `type` is a filter and not a key
    column: with it ahead of the sort columns the `= ANY` becomes a ScalarArrayOp
    and the planner needs a sort, while as a filter one ordered index scan
    answers the page and stops at LIMIT. The partial predicate matches
    `LibraryQuery.archived`, which is required on every query."""
    found = re.search(rf"CREATE INDEX {index}\s+ON campaign\.documents \((.*)\) (WHERE .*);", SQL)
    assert found is not None, f"{DOCUMENT_MIGRATION} no longer creates {index}"
    assert found.group(1).startswith("campaign_id, "), "the campaign is the leading column"
    assert "type" not in found.group(1), "type is a filter, never a key column"
    assert found.group(2) in ("WHERE archived_at IS NULL", "WHERE archived_at IS NOT NULL")


def test_the_library_indexes_order_by_the_collation_the_twin_uses():
    """`COLLATE "C"` is code-point order, which is what Python produces — the
    same reason `list_for_owner` orders by `id COLLATE "C"`. Without it the
    database's collation provider decides and the two worlds disagree about the
    tiebreaker, silently."""
    for index in ("documents_active_recent_idx", "documents_active_name_idx"):
        found = re.search(rf"CREATE INDEX {index}\s+ON campaign\.documents \((.*)\)", SQL)
        assert found is not None
        assert 'id COLLATE "C"' in found.group(1), f"{index} must tie-break in code-point order"


def test_the_version_table_carries_no_campaign_of_its_own():
    """Ownership lives in the query (SEC-2): every statement against a version
    joins through `campaign.documents` and names the campaign there, so a
    version of another campaign's document is indistinguishable from one that
    does not exist. A denormalised column here would be a second place for that
    fact to be wrong."""
    block = SQL.split("CREATE TABLE campaign.document_versions (", 1)[1].split("\n);", 1)[0]
    assert "campaign_id" not in block


def test_the_migration_opens_no_transaction_of_its_own():
    """The runner owns the transaction; a file that commits by itself never gets
    a ledger row."""
    statements = "\n".join(
        line for line in SQL.splitlines() if not line.lstrip().startswith("--")
    )
    assert not re.search(r"\b(BEGIN|COMMIT|END)\b", statements)


# ── Nothing about visibility is stored (ED-6) ────────────────────────────────

#: A column or field named for any of these would be storing what ED-6 keeps off
#: a document and a version entirely.
VISIBILITY_WORDS = ("mask", "reveal", "audience", "class", "disclos", "pin", "visib", "slot")


def _declared_columns(table: str) -> list[str]:
    block = SQL.split(f"CREATE TABLE {table} (", 1)[1].split("\n);", 1)[0]
    return [
        line.strip().split()[0]
        for line in block.splitlines()
        if re.match(r"^\s+[a-z_]+\s+[A-Z]", line)
    ]


@pytest.mark.parametrize("table", ["campaign.documents", "campaign.document_versions"])
def test_no_column_of_the_document_schema_is_named_as_though_it_held_visibility(table: str):
    """A name-based check, and it claims no more than that. It catches the
    mistake that actually happens — a `revealed` flag beside the content — and
    it cannot catch a visibility flag hidden behind an innocuous name. What
    rules that out is the reviewer reading the DDL.

    ED-6: nothing about visibility is stored on a document or a version row. A
    reveal's pin lives on 1kg.7.1's slot row and references (document_id,
    number) from here."""
    columns = _declared_columns(table)
    assert columns, f"this test found no column of {table}, so it proves nothing"
    for column in columns:
        offending = [word for word in VISIBILITY_WORDS if word in column]
        assert not offending, f"{table}.{column} reads like it held {offending[0]}"


@pytest.mark.parametrize(
    "record", [DocumentRecord, VersionRecord, VersionSnapshot, LibraryRow]
)
def test_no_field_of_a_document_record_is_named_as_though_it_held_visibility(record: type):
    """The same claim, and the same limit, on the records the store hands
    downstream — because a field the store invented would reach `1kg.5.2`
    whether or not a column backed it."""
    for found in dataclass_fields(record):
        offending = [word for word in VISIBILITY_WORDS if word in found.name]
        assert not offending, f"{record.__name__}.{found.name} reads like it held {offending[0]}"


# ── The module's own statements, read rather than trusted ────────────────────


def _statements() -> list[str]:
    """Every SQL string this module can hand to `.execute(...)`.

    Read out of the calls themselves rather than grepped for, so that a sentence
    in a docstring cannot satisfy — or break — an assertion about a statement.
    """
    found: list[str] = []
    for node in ast.walk(ast.parse(SOURCE)):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr != "execute" or not node.args:
            continue
        found.append(_rendered(node.args[0]))
    return found


def _rendered(node: ast.expr) -> str:
    """One statement's text, with an interpolated module constant substituted in
    — the column lists are named constants, and a check that could not see them
    would be reading half a statement."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(_rendered(part) for part in node.values)
    if isinstance(node, ast.FormattedValue) and isinstance(node.value, ast.Name):
        return str(getattr(docs, node.value.id, ""))
    return ""


def _definition(function: str, inside: str | None = None) -> ast.FunctionDef:
    """One function's AST — the module-level one, or the method of a named class.

    `inside` matters: `write_fields` is written three times, once per world and
    once as the Protocol's stub, and a check that walked the module as a whole
    would be satisfied by whichever copy still called the guard.
    """
    tree = ast.parse(SOURCE)
    scope: ast.AST = tree
    if inside is not None:
        owners = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.ClassDef) and node.name == inside
        ]
        assert len(owners) == 1, f"this module no longer defines {inside} exactly once"
        scope = owners[0]
    found = [
        node
        for node in ast.walk(scope)
        if isinstance(node, ast.FunctionDef) and node.name == function
    ]
    assert len(found) == 1, f"{inside or 'the module'} no longer defines {function} once"
    return found[0]


@pytest.mark.parametrize(
    ("owner", "guard"),
    [
        (None, "next_write_revision"),
        ("PostgresDocumentStore", "next_version_number"),
        ("InMemoryDocumentStore", "next_version_number"),
        ("PostgresDocumentStore", "check_summary"),
        ("InMemoryDocumentStore", "check_summary"),
    ],
)
def test_every_value_a_column_checks_goes_through_its_guard_on_the_way_in(
    owner: str | None, guard: str
):
    """The guards are worth their line only if the write path calls them, and
    **both worlds** must call them or the twin and PostgreSQL disagree about
    which writes are refused — the divergence this bead's whole shape exists to
    prevent. Read out of the AST rather than grepped, and asserted per world, so
    a lost call in one cannot hide behind the other."""
    node = _definition("_planned" if owner is None else "write_fields", owner)
    called = {
        inner.func.id
        for inner in ast.walk(node)
        if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name)
    }
    assert guard in called, f"{owner or '_planned'} no longer routes through {guard}"


def test_the_statement_reader_finds_the_modules_statements():
    """Guarding the guards: every assertion below is vacuous if this returns an
    empty list, and an empty list is exactly what a refactor to a query builder
    would produce."""
    statements = _statements()
    assert len(statements) >= 8, statements
    assert any("campaign.document_versions" in text for text in statements)
    assert any("campaign.documents" in text for text in statements)


def _version_statements() -> list[str]:
    return [text for text in _statements() if "campaign.document_versions" in text]


def test_no_update_in_this_module_can_reach_a_sealed_version():
    """CANVAS-34's "immutable once sealed", asserted as a property of the module
    the way `test_the_audit_module_offers_no_update_and_no_delete_path` asserts
    the ledger's. A comment saying so is not a guarantee."""
    updates = [text for text in _version_statements() if re.search(r"\bUPDATE\b", text)]
    assert updates, "this test found no UPDATE against the version table, so it proves nothing"
    for text in updates:
        assert re.search(r"sealed_at IS NULL", text), text


def test_this_module_never_deletes_a_version():
    """The only removal is the cascade from deleting the document or the
    campaign. History is append-only: no version is ever removed, renumbered or
    reused."""
    for text in _version_statements():
        assert not re.search(r"\b(DELETE|TRUNCATE|DROP)\b", text), text


def test_every_version_statement_names_the_campaign_in_the_same_statement():
    """SEC-2's "one query, one 404". A version of another campaign's document
    must be indistinguishable from one that does not exist, and a check that
    happens after the fetch is a check something can skip.

    **`stored_bytes` is the one deliberate exception** (agent-forge-harness-
    531x, PR-B): it is an ACCOUNT total, by design spanning every campaign the
    owner has, so its ownership check is `c.owner_id = %(owner)s` through a
    join rather than one campaign's id — the account-wide analogue of SEC-2,
    not a lapse of it."""
    statements = _version_statements()
    assert statements, "this test found no version statement, so it proves nothing"
    account_wide = [text for text in statements if "c.owner_id" in text]
    assert account_wide, "stored_bytes's statement must still be found here"
    for text in statements:
        assert "campaign.documents" in text, text
        assert "campaign_id = %s" in text or text in account_wide, text


def test_every_row_lock_this_module_takes_is_the_weaker_one():
    """RQ-3: `FOR NO KEY UPDATE`, never `FOR UPDATE`. The stronger lock conflicts
    with the `FOR KEY SHARE` a foreign-key check takes, so it would make a join
    wait behind a hold and let two of them deadlock."""
    locks = [text for text in _statements() if "FOR NO KEY UPDATE" in text]
    assert locks, "this test found no row lock, so it proves nothing"
    for text in _statements():
        assert "FOR UPDATE" not in text, text
        assert "FOR SHARE" not in text, text


def test_no_statement_asks_the_database_to_fold_or_to_match_a_pattern():
    """Requirement 8's forbidden list. `lower()` in SQL and `str.lower()` in
    Python disagree about a final sigma and a dotted capital I, silently — a bug
    PR #76 already paid for. `LIKE` would need `%`, `_` and `\\` escaped in the
    term, so a GM searching `50%` would match every document; `strpos` is not a
    pattern and needs no escaping."""
    for text in _statements():
        for forbidden in ("ILIKE", "LIKE", "lower(", "citext"):
            assert forbidden not in text, f"{forbidden} in {text}"


def test_this_module_takes_no_campaign_lock_and_advances_no_revision():
    """These primitives change one row and report it. The two-step orchestration
    — `table_session_store.narrow`, then the exclusive campaign lock, the
    re-scan and `advance_authz_revision` — is 1kg.5.2's (RQ-5, RQ-7), so a
    reviewer never has to ask why it is missing here."""
    body = "\n".join(
        line for line in SOURCE.splitlines() if not line.lstrip().startswith(("#", "*"))
    )
    assert "advance_authz_revision(" not in body
    assert ".lock_campaign(" not in body


# ── The fold, and the two keys derived from field text ───────────────────────


def test_the_fold_is_the_comparison_both_worlds_make():
    """Computed by the application on purpose, exactly as `alias_key` is."""
    assert docs._fold("ROOK") == docs._fold("rook") == "rook"
    assert docs._fold("Straße") == docs._fold("STRASSE") == "strasse"
    assert docs._fold("ΑΣ") == docs._fold("ας"), "a final sigma folds with a medial one"
    assert docs._fold("Ａｎａ") == docs._fold("Ana") == "ana", "NFKC, not only casefold"
    assert docs._fold("İ") == docs._fold("i̇"), "a dotted capital I folds the way casefold says"


def test_the_fold_sweeps_control_characters_out_before_anything_else():
    """Since F-9 (1kg.5.7.2) `check_fields` refuses NUL, ESC and the bidirectional
    controls in every document field kind on write, but category C is wider than
    that refusal — U+200C and U+200D are allowed in real names, and format,
    private-use and unassigned code points are stored. Any separator
    `search_key` picked could otherwise occur inside a value.

    This is NOT validation and must not become validation: refusing characters
    is `check_plain_text`'s, and this module must keep reading whatever a stored
    row already holds."""
    assert docs._fold("a\x00b\x1fc\x1bd") == "a b c d"
    assert docs._fold(f"  a {chr(0x200B)} b  ") == "a b"
    assert docs._fold("\ud800lone") == "lone", "a lone surrogate is swept, not raised on"


def test_a_name_that_check_fields_accepts_can_never_overflow_its_key():
    """The refusal branch in `name_key` is unreachable for any document
    `check_fields` accepts: `name` is bounded at TEXT_FIELD_MAX_CHARS and NFKC's
    worst single-character expansion is eighteenfold (U+FDFA)."""
    assert len(docs._fold("ﷺ")) == 18, "U+FDFA is still the worst expansion"
    worst = docs._fold("ﷺ" * TEXT_FIELD_MAX_CHARS)
    assert len(worst) == 3600
    assert len(worst) < NAME_KEY_MAX, "the refusal is unreachable through check_fields"


def test_an_over_long_name_key_is_refused_without_being_quoted():
    """Refused rather than truncated, because this is the `Name A-Z` sort key and
    truncation would silently change the order. Reached only by calling
    `name_key` directly, which is what covers the branch the test above proves
    unreachable through a document."""
    private = "q" * (NAME_KEY_MAX + 1)
    with pytest.raises(ValueError, match=f"at most {NAME_KEY_MAX}") as refusal:
        name_key(private)
    assert private not in str(refusal.value), "a refusal never repeats private text"


def test_the_search_key_holds_the_three_keys_a_search_matches_and_no_others():
    """LIB-20: name, qualifier and tags. Never the body, never `notes`, never
    `npc.true_identity` — an identity link is a GM-only relation and never
    enters any index (ED-20)."""
    assert SEARCHED_KEYS == ("name", "qualifier", "tags")
    key = search_key(
        {
            "name": "Vashti",
            "qualifier": "Broker",
            "tags": ["Harbour"],
            "notes": "sleeper-agent",
            "true_identity": "the Archivist",
            "body": "a long body",
        }
    )
    assert "vashti" in key and "broker" in key and "harbour" in key
    for never in ("sleeper-agent", "the archivist", "a long body"):
        assert never not in key


def test_a_control_character_in_a_tag_cannot_forge_a_field_boundary():
    """U+001F is safe as the separator precisely because the fold has already
    removed it from every contributing value."""
    forged = search_key({"name": "a", "qualifier": "", "tags": [f"x{chr(0x1F)}y"]})
    assert forged.split(chr(0x1F))[-1] == "x y"


def test_the_search_key_truncates_and_loses_tags_before_it_loses_the_name():
    """Truncation rather than refusal (lead ruling 5.1#4): `tags` admits 100
    items of up to 2,000 characters, so a bound that refused would make a legal
    document unsaveable. The ORDER is what makes it survivable — and the cost is
    real and accepted: past SEARCH_KEY_MAX folded characters a document is no
    longer findable by its later tags, silently, against LIB-20's promise."""
    maximal = search_key(
        {
            "name": "Vashti",
            "qualifier": "Broker",
            "tags": ["t" * LIST_ITEM_MAX_CHARS] * LIST_FIELD_MAX_ITEMS,
        }
    )
    assert len(maximal) == SEARCH_KEY_MAX
    assert maximal.startswith(f"vashti{chr(0x1F)}broker{chr(0x1F)}"), "the name survives"


def test_stale_fields_reports_exactly_the_keys_that_moved():
    record = _a_record(write_revision=5, field_revisions={"name": 5, "tags": 2})
    assert stale_fields(record, 4, ["name", "tags"]) == ["name"]
    assert stale_fields(record, 5, ["name", "tags"]) == []
    assert stale_fields(record, 1, ["name", "tags"]) == ["name", "tags"], "sorted"
    assert stale_fields(record, 0, ["voice"]) == [], "a field never written cannot have moved"


def test_changed_fields_is_the_difference_and_not_the_patch():
    """A GM burst that sets a field and sets it back leaves that key out, because
    the comparison is against the version before this one."""
    assert docs._changed({}, {"name": "a", "tags": []}) == ("name", "tags")
    assert docs._changed({"name": "a"}, {"name": "a", "qualifier": ""}) == ("qualifier",)
    assert docs._changed({"name": "a"}, {"name": "a"}) == ()


@pytest.mark.parametrize("bad", ["not-a-type", "", "NPC"])
def test_a_type_the_build_does_not_declare_is_refused_without_being_quoted(bad: str):
    """`0008` deliberately does not enumerate the type — adding a ninth must not
    need a migration (ED-24) — so this is what refuses anything else."""
    with pytest.raises(ValueError, match="not a document type") as refusal:
        check_type(bad)
    assert bad not in str(refusal.value) or bad == ""


def test_only_the_gm_and_the_assistant_write_a_version():
    """AUD-1: one GM per campaign, and players cannot write."""
    assert check_author("gm") is Author.GM
    assert check_author(Author.ASSISTANT) is Author.ASSISTANT
    with pytest.raises(ValueError, match="gm or the assistant"):
        check_author("player")


@pytest.mark.parametrize("bad", [0, -1, HISTORY_PAGE_MAX_ITEMS + 1, True])
def test_a_page_outside_the_contracts_cap_is_refused(bad: int):
    """LIB-23's 25 and CANVAS-27's 20 are the client's page sizes; this is the
    server's cap. A bool is an int to Python and would pass a bare range check."""
    with pytest.raises(ValueError, match=f"1 to {HISTORY_PAGE_MAX_ITEMS}"):
        check_page(bad, HISTORY_PAGE_MAX_ITEMS)


# ── Nothing private escapes ──────────────────────────────────────────────────

#: Each is a value a document legitimately holds and nothing outside the
#: database may repeat (SEC-20). They are nonsense words so that a match is
#: never a coincidence.
PRIVATE = {
    "name": "Vashtizzle-CANARY",
    "qualifier": "Harbourmistress-CANARY",
    "tag": "smuggler-CANARY",
    "prose": "she keeps the ledger of every debt-CANARY",
    "summary": "tidied her wants-CANARY",
    "search": "vashtizzle-CANARY",
    "alias": "Rookish-CANARY",
}


def _a_record(
    *,
    write_revision: int = 1,
    field_revisions: dict[str, int] | None = None,
    type_version: int = 1,
) -> DocumentRecord:
    moment = datetime.now(UTC)
    return DocumentRecord(
        id="doc_" + "a" * 22,
        campaign_id=CAMPAIGN,
        type=DocumentTypeId.NPC.value,
        type_version=type_version,
        data={"name": PRIVATE["name"], "notes": PRIVATE["prose"]},
        write_revision=write_revision,
        field_revisions={} if field_revisions is None else field_revisions,
        archived_at=None,
        linked_participant_id=None,
        created_at=moment,
        updated_at=moment,
        version=VersionRecord(
            document_id="doc_" + "a" * 22,
            number=1,
            author=Author.GM.value,
            summary=PRIVATE["summary"],
            changed_fields=("name",),
            restored_from=None,
            sealed_at=None,
            created_at=moment,
            updated_at=moment,
        ),
    )


def _a_world() -> tuple[InMemoryDatabase, InMemoryDocumentStore]:
    db = InMemoryDatabase()
    campaigns = InMemoryCampaignStore(db)
    store = InMemoryDocumentStore(db)
    with db.transaction() as unit:
        campaigns.create(unit, owner_id=1, name="Nocturne")
    return db, store


def _a_campaign_id(db: InMemoryDatabase) -> str:
    with db.transaction() as unit:
        return InMemoryCampaignStore(db).list_for_owner(unit, 1)[0].id


def test_no_private_text_reaches_a_log_line(caplog):
    """The whole store surface at once, at DEBUG. An exception message is a log
    line as soon as anything catches it."""
    db, store = _a_world()
    campaign = _a_campaign_id(db)
    with caplog.at_level(logging.DEBUG):
        with db.transaction() as unit:
            made = store.create(
                unit,
                campaign,
                doc_type=DocumentTypeId.NPC,
                type_version=1,
                data={
                    "name": PRIVATE["name"],
                    "qualifier": PRIVATE["qualifier"],
                    "tags": [PRIVATE["tag"]],
                    "notes": PRIVATE["prose"],
                },
                author=Author.GM,
                command_id="cmd-1",
            )
            store.write_fields(
                unit,
                campaign,
                made.id,
                fields={"wants": PRIVATE["prose"]},
                author=Author.GM,
                base_write_revision=made.write_revision,
                summary=PRIVATE["summary"],
            )
            store.seal(unit, campaign, made.id)
            store.history(unit, campaign, made.id, before_number=None, limit=10)
            store.snapshot(unit, campaign, made.id, 1)
            search_key({"name": PRIVATE["search"]})
            _every_slice_b_path(db, unit, store, campaign, made.id)

    for canary in PRIVATE.values():
        assert canary not in caplog.text


def _every_slice_b_path(
    db: InMemoryDatabase, unit, store: InMemoryDocumentStore, campaign: str, document_id: str
) -> None:
    """Search, page, restore, archive, link, unlink and delete, over
    canary-filled documents and a canary search string and alias."""
    seat = InMemoryParticipantStore(db).add(unit, campaign, alias=PRIVATE["alias"]).id
    sheet = store.create(
        unit, campaign, doc_type=DocumentTypeId.CHARACTER_SHEET, type_version=1,
        data={"name": PRIVATE["name"], "qualifier": PRIVATE["qualifier"],
              "tags": [PRIVATE["tag"]], "notes": PRIVATE["prose"]},
        author=Author.GM,
    )
    for sort in LibrarySort:
        found = store.list_documents(
            unit, campaign, types=["npc", "character-sheet"], archived=False,
            search=PRIVATE["search"], sort=sort, limit=10,
        )
        assert found, "the canary search found the canary documents, so it really ran"
        store.list_documents(unit, campaign, types=["npc"], archived=False, sort=sort,
                             after_id=document_id, limit=10)
    store.write_fields(unit, campaign, document_id, fields={"voice": PRIVATE["prose"]},
                       author=Author.GM, base_write_revision=None)
    assert store.restore(unit, campaign, document_id, version_number=1).version.restored_from
    store.set_archived(unit, campaign, document_id, archived=True)
    store.set_archived(unit, campaign, document_id, archived=False)
    assert store.link_character_sheet(unit, campaign, sheet.id, participant_id=seat)
    store.sheet_for_participant(unit, campaign, seat)
    store.unlink_character_sheet(unit, campaign, sheet.id)
    assert store.delete(unit, campaign, sheet.id)


def test_no_private_text_reaches_an_exception():
    """Every refusal path, provoked. `str()` and `repr()` are both collected:
    a traceback prints the one and a caught-and-logged error prints the other."""
    db, store = _a_world()
    campaign = _a_campaign_id(db)
    said: list[str] = []

    with db.transaction() as unit:
        made = store.create(
            unit,
            campaign,
            doc_type=DocumentTypeId.NPC,
            type_version=1,
            data={"name": PRIVATE["name"], "tags": [PRIVATE["tag"]]},
            author=Author.GM,
        )
        moved = store.write_fields(
            unit,
            campaign,
            made.id,
            fields={"name": PRIVATE["name"] + "!"},
            author=Author.GM,
            base_write_revision=made.write_revision,
        )
        said.append(_refusal(store.write_fields, unit, campaign, made.id,
                             fields={"name": PRIVATE["name"] + "?"},
                             author=Author.GM, base_write_revision=1))
        said.append(_refusal(store.write_fields, unit, campaign, made.id,
                             fields={"name": "x" * (TEXT_FIELD_MAX_CHARS + 1)},
                             author=Author.GM, base_write_revision=None))
        said.append(_refusal(store.write_fields, unit, campaign, made.id,
                             fields={"nonesuch": PRIVATE["prose"]},
                             author=Author.GM, base_write_revision=None))
        said.append(_refusal(store.get, unit, "cmp_" + "z" * 22, made.id, expect=None))
        said.append(_refusal(store.write_fields, unit, "cmp_" + "z" * 22, made.id,
                             fields={"name": "x"}, author=Author.GM, base_write_revision=None))
        said.append(_refusal(store.history, unit, campaign, made.id,
                             before_number=99, limit=10))
        said.append(_refusal(name_key, "q" * (NAME_KEY_MAX + 1)))
        # The summary is private text too, and the only bound reachable through
        # `write_fields` that used to travel all the way to the column's CHECK.
        said.append(_refusal(store.write_fields, unit, campaign, made.id,
                             fields={"name": "x"}, author=Author.GM,
                             base_write_revision=None,
                             summary=PRIVATE["summary"] * 40))
        said.append(_refusal(store.write_fields, unit, campaign, made.id,
                             fields={"name": "x"}, author=Author.GM,
                             base_write_revision=made.write_revision + 99))
        said.append(_refusal(docs._planned, _a_record(type_version=2), {"name": "x"},
                             Author.GM, None, None))
        said.append(_refusal(store.create, unit, "cmp_" + "z" * 22,
                             doc_type=DocumentTypeId.NPC, type_version=1,
                             data={"name": PRIVATE["name"]}, author=Author.GM))
        said.extend(_every_slice_b_refusal(db, unit, store, campaign, made.id))
    assert moved.write_revision == 2

    spoken = "\n".join(said)
    for canary in PRIVATE.values():
        assert canary not in spoken, spoken
    # SEC-20's rule generally, not only for `SheetAlreadyLinked`: no refusal
    # collected above, slice A's or slice B's, names the id of a document, a
    # participant or a campaign, however it is spelled.
    for shape in ("doc_", "prt_", "cmp_"):
        assert shape not in spoken, spoken


def _every_slice_b_refusal(
    db: InMemoryDatabase, unit, store: InMemoryDocumentStore, campaign: str, document_id: str
) -> list[str]:
    """Every refusal slice B added, provoked with canaries in reach: the
    document's name and tag, the seat's alias, and a search string. The
    caller sweeps what they say for canaries and for ids alike."""
    seats = InMemoryParticipantStore(db)
    seat = seats.add(unit, campaign, alias=PRIVATE["alias"]).id
    other = seats.add(unit, campaign, alias="Wren").id
    gone = seats.add(unit, campaign, alias="Gone").id
    seats.remove(unit, campaign, gone)
    sheet = store.create(
        unit, campaign, doc_type=DocumentTypeId.CHARACTER_SHEET, type_version=1,
        data={"name": PRIVATE["name"], "tags": [PRIVATE["tag"]]}, author=Author.GM,
    ).id
    spare = store.create(
        unit, campaign, doc_type=DocumentTypeId.CHARACTER_SHEET, type_version=1,
        data={"name": PRIVATE["name"] + "2"}, author=Author.GM,
    ).id
    assert store.link_character_sheet(unit, campaign, sheet, participant_id=seat)
    link = store.link_character_sheet
    unlink = store.unlink_character_sheet
    elsewhere = "cmp_" + "z" * 22
    return [
        _refusal(link, unit, campaign, sheet, participant_id=other),
        _refusal(link, unit, campaign, spare, participant_id=seat),
        _refusal(link, unit, campaign, document_id, participant_id=other),
        _refusal(link, unit, campaign, spare, participant_id=gone),
        _refusal(link, unit, elsewhere, sheet, participant_id=seat),
        _refusal(unlink, unit, elsewhere, sheet),
        _refusal(store.restore, unit, campaign, document_id, version_number=99),
        _refusal(store.restore, unit, elsewhere, document_id, version_number=1),
        _refusal(store.list_documents, unit, campaign, types=["npc"], archived=False,
                 search=PRIVATE["search"] * 10, limit=10),
        _refusal(store.list_documents, unit, campaign, types=["npc"], archived=False,
                 after_id="doc_" + "z" * 22, limit=10),
        _refusal(store.list_documents, unit, campaign, types=[], archived=False, limit=10),
        _refusal(store.list_documents, unit, campaign, types=["npc"], archived=False,
                 sort=PRIVATE["search"], limit=10),
        _refusal(store.set_archived, unit, campaign, document_id, archived=PRIVATE["name"]),
    ]


def _refusal(call, *args, expect: object = ..., **kwargs) -> str:
    """`str(exc)` and `repr(exc)` of whatever `call` refuses with, joined."""
    try:
        produced = call(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 - the outcome under test
        return f"{exc!s}\n{exc!r}"
    assert expect is not ... and produced == expect, f"{call} did not refuse"
    return ""


def test_the_conflict_names_the_keys_that_moved_and_never_their_values():
    """X-7: the wire's `ConflictInfo` is `{write_revision, fields[]}` and carries
    no text. The 409 body `1kg.5.2` builds from this error can hold no more than
    the error does."""
    refused = FieldConflict(["tags", "name"], 7)
    assert refused.fields == ("name", "tags"), "sorted"
    assert refused.write_revision == 7
    assert PRIVATE["name"] not in f"{refused!s}{refused!r}"


def test_a_stale_type_version_is_a_class_and_not_a_message():
    """`check_fields` raises `PydanticCustomError("unsupported_type_version", ...)`
    for the same case; the store must not string-match on it."""
    refused = StaleTypeVersion(DocumentTypeId.NPC.value, 2, 1)
    assert (refused.type, refused.stored, refused.current) == ("npc", 2, 1)
    assert issubclass(StaleTypeVersion, docs.CampaignStoreError)


def test_an_unknown_cursor_is_a_lookup_error_and_names_only_its_kind():
    """Never a silent restart at page one, which would loop for ever."""
    assert issubclass(UnknownCursor, LookupError)
    assert "history" in str(UnknownCursor("history"))


def test_a_base_revision_from_the_future_carries_two_numbers_and_no_text():
    """Ahead of the document is not a spelling of "no base": `stale_fields`
    would compare against a revision nothing has reached, so nothing could ever
    be stale and conflict detection would be silently off."""
    refused = UnknownWriteRevision(2**60, 3)
    assert (refused.base_write_revision, refused.write_revision) == (2**60, 3)
    assert issubclass(UnknownWriteRevision, docs.CampaignStoreError)
    assert PRIVATE["name"] not in f"{refused!s}{refused!r}"


def test_the_summary_is_bounded_in_python_and_the_refusal_never_quotes_it():
    """The one column `CHECK` reachable through `write_fields` that the
    application used to leave to PostgreSQL. A `CheckViolation`'s `DETAIL`
    quotes the failing row — the summary and the document's `data` — and aborts
    the transaction; this refusal does neither."""
    private = PRIVATE["summary"] * 40
    assert len(private) > TEXT_FIELD_MAX_CHARS
    with pytest.raises(ValueError, match=f"at most {TEXT_FIELD_MAX_CHARS}") as refusal:
        check_summary(private)
    assert private not in f"{refusal.value!s}{refusal.value!r}"
    assert check_summary("x" * TEXT_FIELD_MAX_CHARS), "the bound itself is accepted"
    assert check_summary("") == "", "a burst of GM autosaves needs no summary"


def test_the_two_row_counters_are_bounded_before_the_statement_too():
    """`write_revision` and `number` are the remaining column `CHECK`s the
    application computes rather than receives. Neither is reachable by a caller
    — one advance per committed write puts `WRITE_REVISION_MAX` 9x10**15 writes
    away — but an unchecked `CHECK` is the same SEC-20 leak whatever fires it,
    so both are bounded where the value is made. `name_key` keeps a refusal
    `check_fields` can never reach for exactly this reason."""
    assert docs.next_write_revision(1) == 2
    with pytest.raises(ValueError, match=str(WRITE_REVISION_MAX)):
        docs.next_write_revision(WRITE_REVISION_MAX)

    open_version = _a_record().version
    assert docs.next_version_number(open_version, False) == open_version.number
    assert docs.next_version_number(open_version, True) == open_version.number + 1
    at_the_bound = replace(open_version, number=VERSION_NUMBER_MAX)
    assert docs.next_version_number(at_the_bound, False) == VERSION_NUMBER_MAX
    with pytest.raises(ValueError, match=str(VERSION_NUMBER_MAX)):
        docs.next_version_number(at_the_bound, True)


def test_the_two_lifecycle_properties_read_their_own_timestamps():
    """`is_sealed` and `is_archived` are the records' only derived state and are
    what `1kg.5.2` branches a Restore banner and a read-only canvas on. Two
    one-line properties, and until this test the only uncovered statements in
    the module that were not the PostgreSQL body."""
    made = _a_record()
    moment = made.updated_at
    assert made.is_archived is False
    assert replace(made, archived_at=moment).is_archived is True
    assert made.version.is_sealed is False, "a GM's version 1 is the open one"
    assert replace(made.version, sealed_at=moment).is_sealed is True


@pytest.mark.parametrize("record", ["document", "version", "snapshot", "library"])
def test_no_private_text_reaches_a_repr(record: str):
    """`field(repr=False)`, following `Participant.alias`'s precedent: a
    traceback prints every `repr()` on the way out."""
    made = _a_record()
    shown = {
        "document": repr(made),
        "version": repr(made.version),
        "snapshot": repr(VersionSnapshot(made.version, made.type, 1, made.data)),
        "library": repr(
            LibraryRow(
                id=made.id, type=made.type, type_version=1, name=PRIVATE["name"],
                qualifier=PRIVATE["qualifier"], tags=(PRIVATE["tag"],),
                archived_at=None, updated_at=made.updated_at,
            )
        ),
    }[record]
    for canary in (PRIVATE["name"], PRIVATE["prose"], PRIVATE["summary"],
                   PRIVATE["qualifier"], PRIVATE["tag"]):
        assert canary not in shown, shown
    assert "doc_" in shown, "the opaque id is exactly what a log line may carry"


# ── The twin's own guards ────────────────────────────────────────────────────


def test_the_twin_refuses_a_document_whose_campaign_does_not_exist():
    """Its tables are the database's, shared with the other twins, so a child of
    a parent that is not there is refused here as a foreign key refuses it."""
    db = InMemoryDatabase()
    store = InMemoryDocumentStore(db)
    with db.transaction() as unit:
        with pytest.raises(MissingParent, match="campaign"):
            store.create(
                unit,
                CAMPAIGN,
                doc_type=DocumentTypeId.NPC,
                type_version=1,
                data={"name": "Vashti"},
                author=Author.GM,
            )


def test_the_twin_and_the_postgres_store_offer_the_same_methods():
    """Parity of the interface, not only of the behaviour: a method one world
    grew and the other did not is a drift the shared suite cannot see, because
    the suite can only call what both have."""
    def surface(store: type) -> list[str]:
        return sorted(n for n in dir(store) if not n.startswith("_"))

    assert surface(docs.InMemoryDocumentStore) == surface(docs.PostgresDocumentStore)
    assert surface(docs.InMemoryDocumentStore) == [
        "create", "created_by_command", "delete", "get", "history", "hold", "link_character_sheet", "list_documents",
        "restore", "seal", "seal_with_outcome", "set_archived", "sheet_for_participant", "snapshot", "stored_bytes",
        "unlink_character_sheet", "write_fields",
    ]


def test_a_rolled_back_transaction_leaves_the_twin_untouched():
    """`Staging` publishes on commit and drops on rollback, so an aborted unit
    needs no undo and can leave no half-written document behind."""
    db, store = _a_world()
    campaign = _a_campaign_id(db)
    with pytest.raises(RuntimeError, match="deliberate"):
        with db.transaction() as unit:
            store.create(
                unit,
                campaign,
                doc_type=DocumentTypeId.NPC,
                type_version=1,
                data={"name": "Vashti"},
                author=Author.GM,
            )
            raise RuntimeError("deliberate")

    with db.transaction() as unit:
        assert store.history(unit, campaign, "doc_" + "a" * 22, before_number=None, limit=10) == []


def test_a_postgres_document_store_refuses_the_twins_unit_of_work():
    """Without the guard it would reach for a connection that is not there — or,
    worse, quietly do nothing and report success."""
    with InMemoryDatabase().transaction() as unit:
        with pytest.raises(TypeError, match="PostgreSQL transaction"):
            docs.PostgresDocumentStore().get(unit, CAMPAIGN, "doc_x")


def test_the_idle_seal_needs_no_clock_of_its_own():
    """Every mutator takes `now`, so CANVAS-34's ten minutes is deterministic and
    no test sleeps — and no timer, job or background sealer is required or
    permitted."""
    mutators = ("create", "write_fields", "seal", "seal_with_outcome", "set_archived", "restore")
    for name in mutators:
        signature = inspect.signature(getattr(docs.PostgresDocumentStore, name))
        assert "now" in signature.parameters, name
    for name in (
        "get", "history", "snapshot", "hold", "delete", "list_documents",
        "sheet_for_participant", "link_character_sheet", "unlink_character_sheet",
    ):
        signature = inspect.signature(getattr(docs.PostgresDocumentStore, name))
        assert "now" not in signature.parameters, f"{name} reads; nothing it does needs a clock"
    assert timedelta(seconds=SEAL_IDLE_S) == timedelta(minutes=10)


# ── Slice B: the audit vocabulary this bead adds (requirement 9) ─────────────


def test_the_link_rows_name_the_sheet_by_its_minted_id_and_nothing_else():
    """SEC-38 audits "participant add, remove, link and unlink", and until this
    bead a link row could not say WHICH sheet. The vocabulary is added here and
    the row is written by the route (`1kg.2.2`, `1kg.5.2`), the precedent
    `1kg.2.1` set. Both kinds are minted ids: an id is what a ledger row may
    carry, and a name, a fold or a count of field text is not (ED-26)."""
    for action in (AuditAction.PARTICIPANT_LINKED, AuditAction.PARTICIPANT_UNLINKED):
        assert ACTION_DETAIL[action] == {
            "participant_id": MintedId(PARTICIPANT),
            "document_id": MintedId(DOCUMENT),
        }, action
        assert accepts(ACTION_DETAIL[action]["document_id"], "doc_" + "a" * 22)
        assert not accepts(ACTION_DETAIL[action]["document_id"], "prt_" + "a" * 22)


def _statements_of(sql: str) -> str:
    return "\n".join(line for line in sql.splitlines() if not line.lstrip().startswith("--"))


def test_nothing_derived_from_field_text_is_stored_outside_the_document_row():
    """ED-26: no value derived from field text may outlive the text. The two
    folded keys live on `campaign.documents` and are deleted with it; no other
    table of any migration declares either, and the document migration writes
    nothing into `audit.events`, which survives campaign deletion by design."""
    migrations = Path(__file__).resolve().parents[1] / "sql" / "migrations"
    files = sorted(migrations.glob("*.sql"))
    assert DOCUMENT_MIGRATION in [path.name for path in files]
    for path in files:
        body = _statements_of(path.read_text(encoding="utf-8"))
        for table in re.findall(r"CREATE TABLE (\S+) \((.*?)\n\);", body, flags=re.S):
            if table[0] == "campaign.documents":
                continue
            for derived in ("name_key", "search_key"):
                assert derived not in table[1], f"{path.name}: {table[0]} holds {derived}"
    assert "audit." not in _statements_of(SQL), "the document schema touches the ledger"


# ── Slice B: the module's statements, read rather than trusted ───────────────


def test_the_modules_only_delete_removes_one_document_of_one_campaign():
    """LIB-18's hard delete, and the only `DELETE` this module runs (B-7). It
    names the campaign in the same statement (SEC-2), and the versions go by
    the foreign key's cascade — never by a statement here, which is what keeps
    history append-only for as long as the document exists."""
    deletes = [text for text in _statements() if re.search(r"\bDELETE\b", text)]
    assert deletes == [
        "DELETE FROM campaign.documents WHERE id = %s AND campaign_id = %s RETURNING id"
    ]


def test_the_twin_reads_its_documents_through_one_accessor_that_hides_tombstones():
    """B-10: `Staging` has no removal (it is bead `ixa`'s), so the twin's delete
    leaves a tombstone. That is only safe while EVERY read goes through `_live`
    — one direct `visible(` elsewhere and a deleted document is back, in the
    twin alone, which is the divergence this suite exists to prevent."""
    tree = ast.parse(SOURCE)
    callers = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef):
            continue
        for inner in ast.walk(node):
            if (
                isinstance(inner, ast.Call)
                and isinstance(inner.func, ast.Attribute)
                and inner.func.attr == "visible"
                and isinstance(inner.func.value, ast.Attribute)
                and inner.func.value.attr == "_documents"
            ):
                callers.append(node.name)
    assert callers == ["_live"]


def test_a_deleted_documents_tombstone_keeps_only_its_id_and_campaign():
    """B-10: `_tombstone`'s docstring claims the twin's delete keeps nothing but
    a document's id and campaign_id — no field text, folded key, link or
    command id of any kind. Proven on a row started full of canaries, a link
    and a command id, read back through `shared_rows` itself (never `_live`,
    which only hides the row and would let a leftover value hide with it)."""
    db, store = _a_world()
    campaign = _a_campaign_id(db)
    with db.transaction() as unit:
        seat = InMemoryParticipantStore(db).add(unit, campaign, alias=PRIVATE["alias"]).id
        made = store.create(
            unit, campaign, doc_type=DocumentTypeId.CHARACTER_SHEET, type_version=1,
            data={"name": PRIVATE["name"], "tags": [PRIVATE["tag"]]},
            author=Author.GM, command_id="cmd-canary",
        )
        assert store.link_character_sheet(unit, campaign, made.id, participant_id=seat)
        assert store.set_archived(unit, campaign, made.id, archived=True)
        assert store.delete(unit, campaign, made.id)
        row = shared_rows(db, "documents").visible(unit)[made.id]
    assert row.gone is True
    assert row.created_at == row.updated_at == docs._GONE_AT
    assert row.archived_at is None, "archived before the delete, and not after it"
    assert row.data == {}
    assert row.name_key == "" and row.search_key == ""
    assert row.linked_participant_id is None
    assert row.created_command_id is None
    assert row.type == "" and row.type_version == 0
    assert row.write_revision == 0 and row.field_revisions == {}
    assert row.id == made.id and row.campaign_id == campaign


def test_a_restore_is_the_gms_and_takes_no_author():
    """B-6: the appended version's author is always `gm`. A parameter would be
    a way to write an assistant version that no AI edit produced."""
    for store in (docs.PostgresDocumentStore, docs.InMemoryDocumentStore):
        assert "author" not in inspect.signature(store.restore).parameters


@pytest.mark.parametrize("owner", ["PostgresDocumentStore", "InMemoryDocumentStore"])
@pytest.mark.parametrize("guard", ["_writable_kind", "_restoring", "next_version_number"])
def test_both_worlds_restore_through_the_same_decisions(owner: str, guard: str):
    """The refusals, the equal-content no-op and the new version's number are
    decided once, in module functions both worlds call — read out of each
    world's `restore`, so a lost call in one cannot hide behind the other."""
    node = _definition("restore", owner)
    called = {
        inner.func.id
        for inner in ast.walk(node)
        if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name)
    }
    assert guard in called, f"{owner}.restore no longer routes through {guard}"


#: The two orders, spelled here rather than read from the module, so a change to
#: `_LIBRARY_ORDER` turns this red instead of agreeing with itself.
ORDER_BY = {
    LibrarySort.RECENT: 'ORDER BY updated_at DESC, id COLLATE "C" LIMIT %s',
    LibrarySort.NAME: 'ORDER BY name_key COLLATE "C", id COLLATE "C" LIMIT %s',
}
AFTER = {
    LibrarySort.RECENT: '(updated_at < %s OR (updated_at = %s AND id COLLATE "C" > %s))',
    LibrarySort.NAME: (
        '(name_key COLLATE "C" > %s OR (name_key COLLATE "C" = %s AND id COLLATE "C" > %s))'
    ),
}


@pytest.mark.parametrize("sort", list(LibrarySort))
@pytest.mark.parametrize("archived", [False, True])
@pytest.mark.parametrize("term", ["", "vashti"])
@pytest.mark.parametrize("anchored", [False, True])
def test_every_library_statement_orders_as_its_index_keys_and_matches_no_pattern(
    sort: LibrarySort, archived: bool, term: str, anchored: bool
):
    """B-12: the ORDER BY is exactly the library indexes' keys, `COLLATE "C"`
    included, and the keyset predicate uses the same collations; the archive
    filter is literal so the partial index is provable at plan time; the search
    is `strpos` and never a pattern or a database fold. Every variant, because
    the statement is composed and `_statements()` sees only literals."""
    anchor = (datetime.now(UTC), "doc_" + "a" * 22) if anchored else None
    text, params = docs._library_statement(
        CAMPAIGN, types=["npc"], archived=archived, term=term, sort=sort,
        anchor=anchor, limit=25,
    )

    assert text.startswith(
        "SELECT id, type, type_version, data->>'name', data->>'qualifier', data->'tags', "
        "archived_at, updated_at FROM campaign.documents "
        "WHERE campaign_id = %s AND type = ANY(%s) "
    ), "three keys of the JSON and never the body, one campaign, a set of types"
    assert text.endswith(ORDER_BY[sort])
    assert ("AND archived_at IS NOT NULL" if archived else "AND archived_at IS NULL") in text
    assert ("AND strpos(search_key, %s) > 0" in text) == bool(term)
    assert (f"AND {AFTER[sort]}" in text) == anchored
    for forbidden in ("ILIKE", "LIKE", "lower(", "citext", "FOR UPDATE", "FOR SHARE"):
        assert forbidden not in text
    assert text.count("%s") == len(params)
    assert params[0] == CAMPAIGN and params[-1] == 25


@pytest.mark.parametrize("owner", ["PostgresDocumentStore", "InMemoryDocumentStore"])
def test_both_worlds_refuse_the_same_library_queries(owner: str):
    """The type set, the archive flag, the search bound and fold, the sort and
    the page cap are checked in one function both worlds call, so they cannot
    disagree about which queries are refused or what a term matches."""
    node = _definition("list_documents", owner)
    called = {
        inner.func.id
        for inner in ast.walk(node)
        if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name)
    }
    assert "_library_terms" in called
    assert ("_library_statement" in called) == (owner == "PostgresDocumentStore")


def test_the_library_cap_is_the_contracts():
    """LIB-23's 25 is the client's page size; the server's cap is the
    contract's, and a bool is not a page size."""
    for bad in (0, LIBRARY_PAGE_MAX_ITEMS + 1, True):
        with pytest.raises(ValueError, match=f"1 to {LIBRARY_PAGE_MAX_ITEMS}"):
            docs._library_terms(["npc"], False, "", LibrarySort.RECENT, bad)


# ── Slice B: the character-sheet link ────────────────────────────────────────


def _code_names(tree: ast.AST) -> set[str]:
    """Every identifier and attribute the module's CODE uses — docstrings and
    comments are not code, so a sentence explaining a rule cannot satisfy or
    break a check about the code."""
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            names.add(node.id)
        elif isinstance(node, ast.Attribute):
            names.add(node.attr)
        elif isinstance(node, ast.alias):
            names.add(node.name)
        elif isinstance(node, ast.ImportFrom) and node.module:
            names.add(node.module)
    return names


def test_the_link_is_decided_by_type_and_never_by_the_registrys_audience_flag():
    """AUD-15 names a character sheet. Owner decision O-2 narrowed the
    registry's `audience` flag to reveal seeding (ED-14 as amended), and
    `1kg.7.1`'s owner comment says nothing ties an audience to a type: the two
    rules coincide today and part the moment another type seeds its owner."""
    used = _code_names(ast.parse(SOURCE))
    assert "audience" not in used
    assert not any("workbench_registry" in name for name in used)
    checks = {
        inner.attr
        for inner in ast.walk(_definition("_linkable"))
        if isinstance(inner, ast.Attribute)
    }
    assert "CHARACTER_SHEET" in checks


def test_no_link_primitive_locks_a_participant_row():
    """RQ-3 puts participant and document rows at one level of the lock order
    with no order between them, so no primitive here may hold both (inferred
    decision 9): the document row is held, the seat is only read. The module
    imports the seat's record and no participant store at all."""
    seat_reads = [text for text in _statements() if "campaign.participants" in text]
    assert seat_reads, "this test found no read of a seat, so it proves nothing"
    for text in seat_reads:
        assert " FOR " not in text, text
    imported = [
        alias.name
        for node in ast.walk(ast.parse(SOURCE))
        if isinstance(node, ast.ImportFrom) and node.module == "participant_store"
        for alias in node.names
    ]
    assert imported == ["Participant"]


def test_the_postgres_link_meets_a_taken_seat_inside_a_savepoint():
    """B-4: the `UPDATE` runs inside `with conn.transaction():`, so the
    `UniqueViolation` a taken seat raises rolls back a savepoint and not the
    caller's transaction; and `SheetAlreadyLinked` is raised OUTSIDE the
    handler, so the driver's error — whose DETAIL quotes the seat's id — is not
    on its `__context__` (the `participant_store.offer` precedent)."""
    node = _definition("link_character_sheet", "PostgresDocumentStore")
    savepoints = [
        inner
        for inner in ast.walk(node)
        if isinstance(inner, ast.With)
        and any(
            isinstance(item.context_expr, ast.Call)
            and isinstance(item.context_expr.func, ast.Attribute)
            and item.context_expr.func.attr == "transaction"
            for item in inner.items
        )
    ]
    assert len(savepoints) == 1
    assert any(
        isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Attribute)
        and inner.func.attr == "execute"
        for inner in ast.walk(savepoints[0])
    ), "the UPDATE is inside the savepoint"
    handlers = [inner for inner in ast.walk(node) if isinstance(inner, ast.ExceptHandler)]
    assert [ast.unparse(handler.type) for handler in handlers if handler.type] == [
        "psycopg.errors.UniqueViolation"
    ]
    for handler in handlers:
        assert not any(isinstance(inner, ast.Raise) for inner in ast.walk(handler))


@pytest.mark.parametrize("owner", ["PostgresDocumentStore", "InMemoryDocumentStore"])
@pytest.mark.parametrize("guard", ["_linkable", "_needs_link"])
def test_both_worlds_link_through_the_same_decisions(owner: str, guard: str):
    """B-4's first five decisions are module functions both worlds call, so the
    order of the refusals cannot differ between them."""
    node = _definition("link_character_sheet", owner)
    called = {
        inner.func.id
        for inner in ast.walk(node)
        if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Name)
    }
    assert guard in called


@pytest.mark.parametrize(
    "method",
    ["set_archived", "delete", "restore", "link_character_sheet", "unlink_character_sheet"],
)
@pytest.mark.parametrize("owner", ["PostgresDocumentStore", "InMemoryDocumentStore"])
def test_every_slice_b_mutator_holds_the_document_row_first(owner: str, method: str):
    """B-7: each begins with `self.hold(...)`, for RQ-8's transaction bound and
    RQ-3's `note_row_lock` — so taking the campaign lock after one of these is
    refused, as it is after a write."""
    node = _definition(method, owner)
    first_call = next(
        inner
        for statement in node.body
        for inner in ast.walk(statement)
        if isinstance(inner, ast.Call)
        and isinstance(inner.func, ast.Attribute)
        and isinstance(inner.func.value, ast.Name)
        and inner.func.value.id == "self"
    )
    assert isinstance(first_call.func, ast.Attribute) and first_call.func.attr == "hold"


def test_the_link_refusals_carry_ids_and_codes_and_say_neither():
    """SEC-20: an alias is private text and which seat holds a sheet is the
    route's to tell the GM, so the messages are fixed; the ids ride on the
    exception for the route, which is where `1kg.5.2` reads them."""
    taken = docs.SheetAlreadyLinked("doc_" + "a" * 22, "prt_" + "b" * 22)
    assert (taken.document_id, taken.participant_id) == ("doc_" + "a" * 22, "prt_" + "b" * 22)
    assert "doc_" not in str(taken) and "prt_" not in str(taken)
    wrong = docs.NotLinkable("npc")
    assert wrong.type == "npc"
    for refusal in (docs.SheetAlreadyLinked, docs.NotLinkable):
        assert issubclass(refusal, docs.CampaignStoreError)
