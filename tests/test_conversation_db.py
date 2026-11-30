"""The conversation store, against the twin and against a real PostgreSQL (1kg.2.4).

One behavioural suite, run twice: once on `InMemoryConversationStore` and once
on `PostgresConversationStore`. A rule only one of them keeps is a rule the two
will drift apart on, and the drift shows up in the bead that composes them, not
here. The `postgres` parameter carries `needs_db` and skips without a server;
the `fake` parameter runs anywhere.

Below the shared suite are the tests **no fake can prove**: that a campaign
refused inside the INSERT never comes back as a `ForeignKeyViolation` at COMMIT
(the whole point of validating in the statement, 0006's edge being DEFERRABLE
INITIALLY DEFERRED), that `create` leaves the model-routing columns NULL so the
first `/chat` turn still binds affinity, that a committed row is visible from a
second connection, and who **blocks** whom when two requests race for the same
conversation.

The tests marked `needs_db` need DATABASE_URL, which CI sets for this file
(`.github/workflows/ci.yml`, pinned by `service/tests/test_ci_workflow.py`).
Without it they skip, and a skip is reported as a skip. From the repo root:

    DATABASE_URL=postgresql://... uv run python -m pytest tests/test_conversation_db.py -q
"""

from __future__ import annotations

import base64
import json
import re
import threading
import uuid
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
import pytest
from _pg import connect, needs_db, throwaway_database

import config
from service import conversations_api, history
from service import migrations as mig
from service.campaign_store import InMemoryCampaignStore, MissingParent, PostgresCampaignStore, pg
from service.campaign_store import shared_rows as twin_table
from service.conversation_store import (
    Conversation,
    ForeignCampaignConversation,
    InMemoryConversationStore,
    InvalidCursor,
    PostgresConversationStore,
    new_conversation_id,
)
from service.db import Database, InMemoryDatabase, PoolSettings
from service.history import AttachmentLimitReached, ConversationUnavailable, PostgresMessageStore
from service.model_catalog import CATALOG_REVISION, enabled_profiles

#: A fixed clock, so a test can place rows in a known order without sleeping.
T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
#: How long a test waits for another thread before calling it a hang.
PATIENCE = 15


@pytest.fixture
def dsn() -> Iterator[str]:
    with throwaway_database("conversation") as target:
        mig.migrate(target)
        yield target


def _database(dsn: str) -> Database:
    return Database(dsn, PoolSettings(sync_max=4, async_max=0, acquire_timeout_s=5))


# ── The shared behavioural suite ─────────────────────────────────────────────


@dataclass
class World:
    """A conversation store and a campaign store over one database, and two GMs."""

    kind: str
    db: Any
    campaigns: Any
    conversations: Any
    owner: int
    other_owner: int
    #: Only for the `postgres` world: what a raw-SQL legacy row is inserted through.
    dsn: str | None = None


@pytest.fixture(params=["fake", pytest.param("postgres", marks=needs_db)])
def world(request: pytest.FixtureRequest) -> Iterator[World]:
    if request.param == "fake":
        db = InMemoryDatabase()
        yield World(
            "fake",
            db,
            InMemoryCampaignStore(db),
            InMemoryConversationStore(db),
            owner=1,
            other_owner=2,
        )
        return

    target = request.getfixturevalue("dsn")
    with connect(target) as conn:
        gms = [
            conn.execute(
                "INSERT INTO auth.users (email, password_hash) VALUES (%s, 'x') RETURNING id",
                (email,),
            ).fetchone()[0]
            for email in ("gm@example.com", "other@example.com")
        ]
    yield World(
        "postgres",
        _database(target),
        PostgresCampaignStore(),
        PostgresConversationStore(),
        owner=int(gms[0]),
        other_owner=int(gms[1]),
        dsn=target,
    )


def _a_campaign(world: World, *, owner: int | None = None, archived: bool = False) -> str:
    with world.db.transaction() as unit:
        campaign = world.campaigns.create(
            unit, owner_id=world.owner if owner is None else owner, name="Nocturne"
        )
    if archived:
        with world.db.transaction() as unit:
            world.campaigns.set_archived(
                unit,
                campaign.id,
                owner_id=world.owner if owner is None else owner,
                archived=True,
            )
    return str(campaign.id)


def _create(
    world: World,
    *,
    owner: int | None = None,
    campaign_id: str | None = None,
    title: str | None = None,
    started_mode: str | None = "sage",
    now: datetime | None = None,
) -> Conversation:
    with world.db.transaction() as unit:
        return world.conversations.create(
            unit,
            owner_id=world.owner if owner is None else owner,
            campaign_id=campaign_id,
            title=title,
            started_mode=started_mode,
            now=now,
        )


def _a_legacy_conversation(
    world: World,
    *,
    owner: int | None = None,
    now: datetime | None = None,
    conversation_id: str | None = None,
) -> str:
    """A row this bead's store did not create — a client-minted `randomUUID()`,
    no title, no campaign, no `started_mode`. That is what `chat.conversations`
    holds today for every conversation in production, and every one of them must
    keep working on every method here, forever, with no deprecation. An explicit
    `conversation_id` is any other string `/chat` once accepted."""
    owner_id = world.owner if owner is None else owner
    conversation_id = str(uuid.uuid4()) if conversation_id is None else conversation_id
    moment = T0 if now is None else now
    if world.kind == "fake":
        with world.db.transaction() as unit:
            twin_table(world.db, "conversations").add(
                unit,
                conversation_id,
                Conversation(
                    id=conversation_id,
                    owner_id=owner_id,
                    campaign_id=None,
                    title=None,
                    started_mode=None,
                    created_at=moment,
                    updated_at=None,
                    archived_at=None,
                ),
            )
        return conversation_id
    assert world.dsn is not None
    with connect(world.dsn) as conn:
        conn.execute(
            "INSERT INTO chat.conversations (conversation_id, user_id, created_at) "
            "VALUES (%s, %s, %s)",
            (conversation_id, owner_id, moment),
        )
    return conversation_id


def _ids(world: World, **filters: Any) -> list[str]:
    with world.db.transaction() as unit:
        page = world.conversations.list_for_owner(unit, world.owner, **filters)
    return [row.id for row in page.items]


# ── Create ───────────────────────────────────────────────────────────────────


def test_a_created_conversation_is_immediately_in_its_owners_index(world: World) -> None:
    """The bead's first acceptance criterion, in the store's half: a
    server-minted conversation appears in the list at once, with no second
    write and nothing to reconcile."""
    made = _create(world, title="Session one")
    assert _ids(world) == [made.id]


def test_a_created_conversation_is_minted_server_side_and_reads_back_whole(
    world: World,
) -> None:
    made = _create(world, title="Session one", started_mode="gm", now=T0)
    with world.db.transaction() as unit:
        read = world.conversations.get_for_owner(unit, made.id, owner_id=world.owner)
    assert read is not None
    assert read.id == made.id and read.id.startswith("cnv_")
    assert (read.owner_id, read.campaign_id, read.title) == (world.owner, None, "Session one")
    assert (read.started_mode, read.created_at, read.archived_at) == ("gm", T0, None)
    assert read.updated_at is None, "nothing has updated it yet"


def test_a_conversation_can_be_created_already_inside_a_campaign(world: World) -> None:
    campaign = _a_campaign(world)
    made = _create(world, campaign_id=campaign, started_mode="gm")
    with world.db.transaction() as unit:
        assert world.conversations.campaign_for_owner(unit, made.id, owner_id=world.owner) == (
            campaign
        )


def test_two_creates_never_mint_the_same_id(world: World) -> None:
    assert _create(world).id != _create(world).id


@pytest.mark.parametrize("mode", ["sage", "spell", "rules", "gm", None])
def test_every_channel_the_enum_carries_is_a_channel_a_conversation_can_start_in(
    world: World, mode: str | None
) -> None:
    """Both halves of the migration's CHECK: each of the four is accepted, and
    NULL — *not recorded* — is accepted too."""
    assert _create(world, started_mode=mode).started_mode == mode


def test_a_channel_the_enum_does_not_carry_is_refused_before_the_statement(
    world: World,
) -> None:
    with pytest.raises(ValueError, match="channels"), world.db.transaction() as unit:
        world.conversations.create(
            unit,
            owner_id=world.owner,
            campaign_id=None,
            title=None,
            started_mode="oracle",
        )


def test_an_over_long_title_is_refused_without_quoting_the_title(world: World) -> None:
    """SEC-20: the refusal names the field and never the value, so a title
    cannot reach a traceback. Checked before the statement, so it is this
    `ValueError` rather than the driver's error carrying the text."""
    secret = "x" * 201
    with pytest.raises(ValueError) as refusal, world.db.transaction() as unit:
        world.conversations.create(
            unit, owner_id=world.owner, campaign_id=None, title=secret, started_mode="gm"
        )
    assert secret not in str(refusal.value)


# ── The campaign is validated in the statement ───────────────────────────────


@pytest.mark.parametrize("which", ["missing", "foreign", "archived"])
def test_a_campaign_that_is_not_a_live_one_of_the_owners_refuses_the_create(
    world: World, which: str
) -> None:
    campaign = {
        "missing": "cmp_" + "z" * 22,
        "foreign": lambda: _a_campaign(world, owner=world.other_owner),
        "archived": lambda: _a_campaign(world, archived=True),
    }[which]
    named = campaign() if callable(campaign) else campaign

    with pytest.raises(MissingParent), world.db.transaction() as unit:
        world.conversations.create(
            unit, owner_id=world.owner, campaign_id=named, title=None, started_mode="gm"
        )
    assert _ids(world) == [], "a refused create must leave no row behind"


def test_a_refused_campaign_leaves_the_transaction_usable_and_the_commit_clean(
    world: World,
) -> None:
    """A9(a). This is what discriminates in-statement validation from letting
    the deferred foreign key do the refusing: an implementation that passed a
    bad campaign id into a plain INSERT would get no error here at all, and the
    COMMIT below would raise instead — after the refusal was supposed to have
    been reported."""
    foreign = _a_campaign(world, owner=world.other_owner)
    with world.db.transaction() as unit:
        with pytest.raises(MissingParent):
            world.conversations.create(
                unit, owner_id=world.owner, campaign_id=foreign, title=None, started_mode="gm"
            )
        kept = world.conversations.create(
            unit, owner_id=world.owner, campaign_id=None, title="after", started_mode="sage"
        )
    with world.db.transaction() as unit:
        assert world.conversations.get_for_owner(unit, kept.id, owner_id=world.owner) is not None


# ── The index, and every filter on it ────────────────────────────────────────


def test_the_index_is_newest_metadata_first(world: World) -> None:
    old = _create(world, now=T0)
    middle = _create(world, now=T0 + timedelta(hours=1))
    new = _create(world, now=T0 + timedelta(hours=2))
    assert _ids(world) == [new.id, middle.id, old.id]


def test_a_renamed_conversation_rises_to_the_top(world: World) -> None:
    """`COALESCE(updated_at, created_at)`, observable: the index orders by
    metadata changes. (A chat turn does not bump `updated_at` and is not meant
    to — that would be a new statement on /chat's request path.)"""
    old = _create(world, now=T0)
    _create(world, now=T0 + timedelta(hours=2))
    with world.db.transaction() as unit:
        world.conversations.rename(
            unit, old.id, owner_id=world.owner, title="Renamed", now=T0 + timedelta(hours=9)
        )
    assert _ids(world)[0] == old.id


def test_the_index_holds_only_the_callers_own_conversations(world: World) -> None:
    mine = _create(world)
    theirs = _create(world, owner=world.other_owner)
    listed = _ids(world)
    assert listed == [mine.id] and theirs not in listed


def test_the_index_can_be_filtered_to_one_campaign(world: World) -> None:
    campaign = _a_campaign(world)
    inside = _create(world, campaign_id=campaign, started_mode="gm")
    _create(world, started_mode="gm")
    assert _ids(world, campaign_id=campaign) == [inside.id]


def test_filtering_by_a_campaign_the_caller_does_not_own_is_an_empty_page(
    world: World,
) -> None:
    """No 404, no oracle, no second query: the campaign is not resolved
    separately at all, so one that is not the caller's simply matches no rows."""
    theirs = _a_campaign(world, owner=world.other_owner)
    _create(world)
    assert _ids(world, campaign_id=theirs) == []


def test_the_index_can_be_filtered_to_one_channel(world: World) -> None:
    gm = _create(world, started_mode="gm")
    _create(world, started_mode="sage")
    assert _ids(world, started_mode="gm") == [gm.id]


def test_a_conversation_of_unknown_channel_is_in_no_channels_filter(world: World) -> None:
    """Every conversation that exists today has `started_mode` NULL. It belongs
    in no channel's list — it is unknown, not guessed — and it is still in the
    unfiltered index, so nothing is hidden."""
    legacy = _a_legacy_conversation(world)
    assert _ids(world, started_mode="gm") == []
    assert _ids(world) == [legacy]


def test_archived_conversations_are_out_of_the_default_page_and_back_on_request(
    world: World,
) -> None:
    kept = _create(world, now=T0 + timedelta(hours=1))
    gone = _create(world, now=T0)
    with world.db.transaction() as unit:
        assert world.conversations.set_archived(
            unit, gone.id, owner_id=world.owner, archived=True, now=T0 + timedelta(hours=2)
        )
    assert _ids(world) == [kept.id]
    assert set(_ids(world, include_archived=True)) == {kept.id, gone.id}


# ── Paging ───────────────────────────────────────────────────────────────────


def _every_page(world: World, *, limit: int, **filters: Any) -> list[str]:
    """Every id the cursor walks, one page at a time, with a hard stop so a
    cursor that failed to advance is a failure rather than a hang."""
    seen: list[str] = []
    cursor: str | None = None
    for _ in range(50):
        with world.db.transaction() as unit:
            page = world.conversations.list_for_owner(
                unit, world.owner, cursor=cursor, limit=limit, **filters
            )
        assert len(page.items) <= limit
        seen.extend(row.id for row in page.items)
        cursor = page.next_cursor
        if cursor is None:
            return seen
    raise AssertionError("the cursor never reached the last page")


def test_paging_walks_every_conversation_once_and_in_the_same_order(world: World) -> None:
    made = [_create(world, now=T0 + timedelta(hours=hour)) for hour in range(5)]
    expected = [row.id for row in reversed(made)]
    assert _ids(world) == expected
    assert _every_page(world, limit=2) == expected


def test_paging_across_a_tie_never_repeats_or_skips_a_row(world: World) -> None:
    """The tie-break is what makes the order TOTAL, and a cursor over a
    non-total order silently repeats or drops rows at a page boundary. Asserted
    against the store's own single-page order rather than a hard-coded one, so
    this claims nothing about which collation decides the tie."""
    for _ in range(5):
        _create(world, now=T0)
    whole = _ids(world)
    assert len(whole) == 5
    assert _every_page(world, limit=1) == whole
    assert _every_page(world, limit=2) == whole


def test_the_last_page_says_so_with_a_null_cursor(world: World) -> None:
    _create(world)
    with world.db.transaction() as unit:
        page = world.conversations.list_for_owner(unit, world.owner, limit=10)
    assert page.next_cursor is None


def test_a_full_page_with_more_behind_it_carries_a_cursor(world: World) -> None:
    _create(world, now=T0)
    _create(world, now=T0 + timedelta(hours=1))
    with world.db.transaction() as unit:
        page = world.conversations.list_for_owner(unit, world.owner, limit=1)
    assert len(page.items) == 1 and page.next_cursor is not None


@pytest.mark.parametrize(("asked", "served"), [(0, 1), (-5, 1), (1000, 100), (None, 100)])
def test_a_limit_outside_the_bounds_is_clamped_and_never_refused(
    world: World, asked: int | None, served: int
) -> None:
    """A page size is a hint, not an assertion about a resource. Proved on the
    small end by serving exactly one row of two."""
    _create(world, now=T0)
    _create(world, now=T0 + timedelta(hours=1))
    with world.db.transaction() as unit:
        page = world.conversations.list_for_owner(unit, world.owner, limit=asked)
    assert len(page.items) == min(2, served)


def test_a_cursor_carries_no_owner_no_filter_and_no_text(world: World) -> None:
    """SEC-20 and the contract's Pagination rule. A cursor is client-held data,
    so the owner comes from the session and never from the cursor, and no search
    text, title or campaign id may be encoded in one."""
    campaign = _a_campaign(world)
    _create(world, campaign_id=campaign, title="The cellar", now=T0)
    newest = _create(world, campaign_id=campaign, title="The duke", now=T0 + timedelta(hours=1))
    with world.db.transaction() as unit:
        page = world.conversations.list_for_owner(
            unit, world.owner, campaign_id=campaign, limit=1
        )
    assert page.next_cursor is not None

    # Structural, not a substring search: the cursor decodes to EXACTLY the two
    # ordering values and nothing else, which is a stronger claim than "no title
    # appears in it" and does not accidentally pass on a single-digit owner id.
    raw = base64.urlsafe_b64decode(page.next_cursor + "=" * (-len(page.next_cursor) % 4))
    assert json.loads(raw.decode("utf-8")) == [newest.sort_key.isoformat(), newest.id]
    assert re.fullmatch(r"[A-Za-z0-9_-]{1,512}", page.next_cursor), "a cursor is base64url"


def test_a_cursor_this_server_did_not_mint_is_refused(world: World) -> None:
    with pytest.raises(InvalidCursor), world.db.transaction() as unit:
        world.conversations.list_for_owner(unit, world.owner, cursor="not-a-cursor")


@pytest.mark.parametrize(
    "character",
    ["\x00", "\x01", "\n", "\x1f", "\x7f", "\x85", "\x9f", "\ud800"],
    ids=["nul", "soh", "newline", "us", "del", "nel", "apc", "lone-surrogate"],
)
def test_a_cursor_whose_id_carries_a_control_character_is_refused_before_the_statement(
    world: World, character: str
) -> None:
    """agent-forge-harness-kky (PR #127's review, N-1). A cursor is client-held,
    and JSON carries any character as an escape. A NUL in its id reached
    PostgreSQL's parameter, where psycopg raised `DataError`, the route's
    retryable 503 for a value the client itself sent; a lone surrogate raised
    `UnicodeEncodeError`, a 500. No id the index lists has either, or any other
    control character, so each is the one refusal, `InvalidCursor`, raised
    before the statement: the same transaction still reads afterwards."""
    made = _create(world, now=T0).id
    payload = json.dumps([(T0 + timedelta(hours=1)).isoformat(), f"cnv_{character}"])
    forged = base64.urlsafe_b64encode(payload.encode("ascii")).decode("ascii").rstrip("=")
    with world.db.transaction() as unit:
        with pytest.raises(InvalidCursor):
            world.conversations.list_for_owner(unit, world.owner, cursor=forged)
        assert [row.id for row in world.conversations.list_for_owner(unit, world.owner).items] == [made]


def test_the_index_never_lists_an_id_no_cursor_could_carry_so_paging_never_skips_past_one(
    world: World,
) -> None:
    """agent-forge-harness-1ag, and PR #127's review (H-1). `/chat` accepted any
    string as an id once, and a cursor is base64 of `[sort_key, id]`: a row
    whose id is long, or whose characters JSON escapes, anchors a cursor past
    the wire `Cursor`'s 512 characters, and the route can then only end the walk
    there and skip every older row. So the index lists only a row whose id is 1
    to 64 printable ASCII characters. The longest cursor such an id can anchor
    is one whose every character JSON escapes, with a microsecond timestamp, and
    it is asserted here to fit. Every row has its own moment, so the order
    claims nothing about a collation."""
    worst = '"\\' * 32
    assert len(worst) == 64
    moments = iter(T0 + timedelta(minutes=m, microseconds=123_456) for m in range(8))
    oldest = _create(world, now=next(moments)).id
    left_out = [_a_legacy_conversation(world, now=next(moments), conversation_id="x" * 360)]
    uuid_row = _a_legacy_conversation(world, now=next(moments))
    left_out.append(_a_legacy_conversation(world, now=next(moments), conversation_id="y" * 65))
    listed_worst = _a_legacy_conversation(world, now=next(moments), conversation_id=worst)
    left_out.append(_a_legacy_conversation(world, now=next(moments), conversation_id="a\x01b"))
    left_out.append(_a_legacy_conversation(world, now=next(moments), conversation_id="café"))
    newest = _create(world, now=next(moments)).id
    expected = [newest, listed_worst, uuid_row, oldest]

    assert _ids(world) == expected
    assert _every_page(world, limit=2) == expected
    seen: list[str] = []
    cursor: str | None = None
    for _ in range(len(expected) + 1):
        with world.db.transaction() as unit:
            page = world.conversations.list_for_owner(unit, world.owner, cursor=cursor, limit=1)
        seen.extend(row.id for row in page.items)
        cursor = page.next_cursor
        if cursor is None:
            break
        assert re.fullmatch(r"[A-Za-z0-9_-]{1,512}", cursor), f"a {len(cursor)}-char cursor"
    assert seen == expected, "paging skipped or repeated rows"
    assert cursor is None
    assert not set(left_out) & set(seen)
    # Left out of the index only: the row is still there for the legacy routes.
    with world.db.transaction() as unit:
        assert all(
            world.conversations.get_for_owner(unit, row, owner_id=world.owner) is not None
            for row in left_out
        )


# ── Rename, archive, unarchive ───────────────────────────────────────────────


def test_a_rename_changes_the_title_and_the_moment_it_changed(world: World) -> None:
    made = _create(world, title="First", now=T0)
    with world.db.transaction() as unit:
        assert world.conversations.rename(
            unit, made.id, owner_id=world.owner, title="Second", now=T0 + timedelta(hours=1)
        )
        read = world.conversations.get_for_owner(unit, made.id, owner_id=world.owner)
    assert read is not None
    assert (read.title, read.updated_at) == ("Second", T0 + timedelta(hours=1))


def test_archiving_is_reversible_and_destroys_nothing(world: World) -> None:
    """Archive is not deletion. Deletion arrives with `agent-forge-harness-1ka.5`
    and this bead ships none."""
    made = _create(world, title="Kept", now=T0)
    with world.db.transaction() as unit:
        assert world.conversations.set_archived(
            unit, made.id, owner_id=world.owner, archived=True, now=T0 + timedelta(hours=1)
        )
        assert not world.conversations.set_archived(
            unit, made.id, owner_id=world.owner, archived=True
        ), "archiving an archived conversation changes nothing"
        assert world.conversations.set_archived(
            unit, made.id, owner_id=world.owner, archived=False, now=T0 + timedelta(hours=2)
        )
        read = world.conversations.get_for_owner(unit, made.id, owner_id=world.owner)
    assert read is not None
    assert (read.archived_at, read.title) == (None, "Kept")


# ── Linking to a campaign ────────────────────────────────────────────────────


def test_an_uncampaigned_conversation_can_be_linked_to_a_live_campaign(world: World) -> None:
    made = _create(world, started_mode="gm", now=T0)
    campaign = _a_campaign(world)
    with world.db.transaction() as unit:
        assert world.conversations.link_campaign(
            unit,
            made.id,
            owner_id=world.owner,
            campaign_id=campaign,
            now=T0 + timedelta(hours=1),
        )
        read = world.conversations.get_for_owner(unit, made.id, owner_id=world.owner)
    assert read is not None
    assert (read.campaign_id, read.updated_at) == (campaign, T0 + timedelta(hours=1))


def test_a_conversation_already_in_a_campaign_is_never_moved_to_another(world: World) -> None:
    """Re-pointing a conversation would silently re-scope stored turns that were
    answered under another campaign's authorisation. The caller sees the refusal
    and re-reads to tell it from a missing campaign; there is no second oracle
    here."""
    first, second = _a_campaign(world), _a_campaign(world)
    made = _create(world, campaign_id=first, started_mode="gm")
    with world.db.transaction() as unit:
        assert not world.conversations.link_campaign(
            unit, made.id, owner_id=world.owner, campaign_id=second
        )
        read = world.conversations.get_for_owner(unit, made.id, owner_id=world.owner)
    assert read is not None and read.campaign_id == first


@pytest.mark.parametrize("which", ["missing", "foreign", "archived"])
def test_linking_to_a_campaign_that_is_not_a_live_one_of_the_owners_changes_nothing(
    world: World, which: str
) -> None:
    made = _create(world, started_mode="gm")
    named = {
        "missing": lambda: "cmp_" + "z" * 22,
        "foreign": lambda: _a_campaign(world, owner=world.other_owner),
        "archived": lambda: _a_campaign(world, archived=True),
    }[which]()
    with world.db.transaction() as unit:
        assert not world.conversations.link_campaign(
            unit, made.id, owner_id=world.owner, campaign_id=named
        )
    with world.db.transaction() as unit:
        assert world.conversations.campaign_for_owner(unit, made.id, owner_id=world.owner) is None


def test_a_legacy_conversation_can_be_linked_renamed_and_archived(world: World) -> None:
    """A4, in the store's half: a client-minted UUID is a conversation id like
    any other, on every method, with no deprecation and no warning."""
    legacy = _a_legacy_conversation(world)
    campaign = _a_campaign(world)
    with world.db.transaction() as unit:
        assert world.conversations.rename(unit, legacy, owner_id=world.owner, title="Old thread")
        assert world.conversations.link_campaign(
            unit, legacy, owner_id=world.owner, campaign_id=campaign
        )
        assert world.conversations.bind_started_mode(
            unit, legacy, owner_id=world.owner, mode="gm"
        ) == "gm"
        assert world.conversations.set_archived(unit, legacy, owner_id=world.owner, archived=True)
        read = world.conversations.get_for_owner(unit, legacy, owner_id=world.owner)
    assert read is not None
    assert (read.title, read.campaign_id, read.started_mode) == ("Old thread", campaign, "gm")


# ── campaign_for_owner — the one thing 1ir.2.4 needs ─────────────────────────


def test_campaign_for_owner_answers_none_for_uncampaigned_missing_and_foreign_alike(
    world: World,
) -> None:
    """The three are deliberately NOT distinguished: one answer, so nothing here
    can be used to tell a conversation that is not yours from one that does not
    exist."""
    uncampaigned = _create(world)
    theirs = _create(world, owner=world.other_owner, campaign_id=_a_campaign(
        world, owner=world.other_owner
    ), started_mode="gm")
    with world.db.transaction() as unit:
        assert world.conversations.campaign_for_owner(
            unit, uncampaigned.id, owner_id=world.owner
        ) is None
        assert world.conversations.campaign_for_owner(
            unit, theirs.id, owner_id=world.owner
        ) is None
        assert world.conversations.campaign_for_owner(
            unit, new_conversation_id(), owner_id=world.owner
        ) is None


# ── Ownership isolation ──────────────────────────────────────────────────────


def test_no_method_touches_a_conversation_that_is_not_the_callers(world: World) -> None:
    """The cross-tenant matrix at the store level: every method names the owner
    in its own statement, so a foreign conversation is refused by every one of
    them and told apart from a missing one by none of them."""
    theirs = _create(world, owner=world.other_owner, title="Theirs", started_mode="gm")
    campaign = _a_campaign(world)
    with world.db.transaction() as unit:
        assert world.conversations.get_for_owner(unit, theirs.id, owner_id=world.owner) is None
        assert not world.conversations.rename(unit, theirs.id, owner_id=world.owner, title="Mine")
        assert not world.conversations.set_archived(
            unit, theirs.id, owner_id=world.owner, archived=True
        )
        assert not world.conversations.link_campaign(
            unit, theirs.id, owner_id=world.owner, campaign_id=campaign
        )
        assert world.conversations.bind_started_mode(
            unit, theirs.id, owner_id=world.owner, mode="sage"
        ) is None
    with world.db.transaction() as unit:
        read = world.conversations.get_for_owner(
            unit, theirs.id, owner_id=world.other_owner
        )
    assert read is not None
    assert (read.title, read.campaign_id, read.started_mode, read.archived_at) == (
        "Theirs",
        None,
        "gm",
        None,
    )


# ── started_mode: bound once, first writer wins ──────────────────────────────


def test_the_channel_is_bound_by_the_first_writer_and_never_changed(world: World) -> None:
    """A10's server half. The loser is TOLD it lost, by being handed the
    winner's channel rather than its own — a caller that trusted its own value
    would be the thing that silently mixes a conversation."""
    legacy = _a_legacy_conversation(world)
    with world.db.transaction() as unit:
        assert world.conversations.bind_started_mode(
            unit, legacy, owner_id=world.owner, mode="gm"
        ) == "gm"
    with world.db.transaction() as unit:
        assert world.conversations.bind_started_mode(
            unit, legacy, owner_id=world.owner, mode="sage"
        ) == "gm"
        read = world.conversations.get_for_owner(unit, legacy, owner_id=world.owner)
    assert read is not None and read.started_mode == "gm"


def test_binding_a_channel_that_was_never_recorded_reports_no_such_conversation(
    world: World,
) -> None:
    with world.db.transaction() as unit:
        assert world.conversations.bind_started_mode(
            unit, new_conversation_id(), owner_id=world.owner, mode="gm"
        ) is None


# ── Transactions ─────────────────────────────────────────────────────────────


class _Abort(Exception):
    """Raised to roll a transaction back, and never caught by the code under test."""


def test_a_rolled_back_transaction_leaves_no_trace_of_any_write(world: World) -> None:
    kept = _create(world, title="Kept", now=T0)
    with pytest.raises(_Abort), world.db.transaction() as unit:
        world.conversations.create(
            unit, owner_id=world.owner, campaign_id=None, title="Lost", started_mode="gm"
        )
        world.conversations.rename(unit, kept.id, owner_id=world.owner, title="Renamed")
        world.conversations.set_archived(unit, kept.id, owner_id=world.owner, archived=True)
        raise _Abort
    with world.db.transaction() as unit:
        read = world.conversations.get_for_owner(unit, kept.id, owner_id=world.owner)
    assert read is not None
    assert (read.title, read.archived_at) == ("Kept", None)
    assert _ids(world) == [kept.id], "the created row must not have survived the rollback"


def test_a_committed_conversation_is_there_for_the_next_transaction(world: World) -> None:
    made = _create(world, title="Committed")
    with world.db.transaction() as unit:
        assert world.conversations.get_for_owner(unit, made.id, owner_id=world.owner) is not None


# ── What no fake can prove ───────────────────────────────────────────────────


@needs_db
def test_creating_a_conversation_binds_no_model_routing_strategy(dsn: str) -> None:
    """A8, and it is not cosmetic. `claim_conversation_strategy` binds with
    `UPDATE ... WHERE selection_strategy IS NULL`, so a create that pre-set even
    `'auto'` would make the conversation's FIRST /chat turn with a manual model
    preference return 409 instead of binding. "Started model affinity is
    preserved" means exactly this."""
    with connect(dsn) as conn:
        owner = conn.execute(
            "INSERT INTO auth.users (email, password_hash) VALUES ('gm@example.com', 'x') "
            "RETURNING id"
        ).fetchone()[0]
    with _database(dsn).transaction() as unit:
        made = PostgresConversationStore().create(
            unit, owner_id=int(owner), campaign_id=None, title=None, started_mode="gm"
        )
    with connect(dsn) as conn:
        row = conn.execute(
            "SELECT selection_strategy, manual_alias, catalog_revision "
            "FROM chat.conversations WHERE conversation_id = %s",
            (made.id,),
        ).fetchone()
    assert row == (None, None, None)


@needs_db
@pytest.mark.parametrize("which", ["missing", "foreign", "archived"])
def test_a_refused_campaign_never_raises_a_foreign_key_violation_even_at_commit(
    dsn: str, which: str
) -> None:
    """A9(b). `chat.conversations.campaign_id` is DEFERRABLE INITIALLY DEFERRED,
    so an implementation that passed a bad campaign id into a plain INSERT would
    raise HERE — at the COMMIT, outside every `try`, and after a route had
    already composed its answer. Validating in the statement is what makes this
    test pass, and nothing else does."""
    store = PostgresConversationStore()
    campaigns = PostgresCampaignStore()
    database = _database(dsn)
    with connect(dsn) as conn:
        gms = [
            conn.execute(
                "INSERT INTO auth.users (email, password_hash) VALUES (%s, 'x') RETURNING id",
                (email,),
            ).fetchone()[0]
            for email in ("gm@example.com", "other@example.com")
        ]
    owner, stranger = int(gms[0]), int(gms[1])

    if which == "missing":
        named = "cmp_" + "z" * 22
    else:
        holder = stranger if which == "foreign" else owner
        with database.transaction() as unit:
            named = campaigns.create(unit, owner_id=holder, name="Theirs").id
        if which == "archived":
            with database.transaction() as unit:
                campaigns.set_archived(unit, named, owner_id=owner, archived=True)

    try:
        with database.transaction() as unit:
            with pytest.raises(MissingParent):
                store.create(
                    unit, owner_id=owner, campaign_id=named, title=None, started_mode="gm"
                )
            # The transaction is still usable, and this row must survive the
            # COMMIT that the deferred constraint would otherwise abort.
            kept = store.create(
                unit, owner_id=owner, campaign_id=None, title=None, started_mode="sage"
            )
    except psycopg.errors.ForeignKeyViolation as violation:  # pragma: no cover - the bug
        raise AssertionError(
            "the deferred foreign key refused at COMMIT, so the campaign was not "
            "validated in the statement"
        ) from violation

    with connect(dsn) as conn:
        assert conn.execute(
            "SELECT count(*) FROM chat.conversations WHERE campaign_id IS NOT NULL"
        ).fetchone()[0] == 0
        assert conn.execute(
            "SELECT count(*) FROM chat.conversations WHERE conversation_id = %s", (kept.id,)
        ).fetchone()[0] == 1


@needs_db
def test_a_conversation_is_invisible_until_it_commits_and_then_visible_everywhere(
    dsn: str,
) -> None:
    """A2's other half: a server-minted conversation survives a reload and a
    second device, which is a second connection reading what this one wrote."""
    database = _database(dsn)
    with connect(dsn) as conn:
        owner = int(
            conn.execute(
                "INSERT INTO auth.users (email, password_hash) VALUES ('gm@example.com', 'x') "
                "RETURNING id"
            ).fetchone()[0]
        )
    store = PostgresConversationStore()
    seen_midway: list[int] = []
    with database.transaction() as unit:
        made = store.create(
            unit, owner_id=owner, campaign_id=None, title="Mid-flight", started_mode="gm"
        )
        with connect(dsn) as other:
            seen_midway.append(
                other.execute(
                    "SELECT count(*) FROM chat.conversations WHERE conversation_id = %s",
                    (made.id,),
                ).fetchone()[0]
            )
    assert seen_midway == [0], "an uncommitted conversation was visible to another connection"
    with _database(dsn).transaction() as unit:
        read = store.get_for_owner(unit, made.id, owner_id=owner)
    assert read is not None and read.title == "Mid-flight"


# ── Concurrency: who blocks whom (A14) ───────────────────────────────────────


def _an_owner(dsn: str) -> int:
    with connect(dsn) as conn:
        return int(
            conn.execute(
                "INSERT INTO auth.users (email, password_hash) VALUES ('gm@example.com', 'x') "
                "RETURNING id"
            ).fetchone()[0]
        )


def _waiting_on_a_row(dsn: str) -> int:
    """How many backends of this database are blocked on a row lock right now.

    Without this a "race" test passes when the second transaction never waited
    at all, which is the failure mode these tests exist to catch.
    """
    with connect(dsn) as conn:
        return int(
            conn.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            ).fetchone()[0]
        )


def _until_blocked(dsn: str) -> bool:
    """Wait until another backend is really blocked on a lock, or give up.

    Every race below asserts on this: without it a "race" test passes when the
    second transaction never contended at all, which is the failure mode these
    tests exist to catch.
    """
    for _ in range(PATIENCE * 10):
        if _waiting_on_a_row(dsn):
            return True
        threading.Event().wait(0.1)
    return False


def test_delete_is_owner_scoped_idempotent_and_rolled_back_with_its_parent(world: World) -> None:
    campaign = _a_campaign(world)
    linked = _create(world, campaign_id=campaign)
    adjacent = _create(world)
    with pytest.raises(MissingParent), world.db.transaction() as unit:
        world.conversations.delete_campaign_conversations(unit, campaign, owner_id=world.other_owner)
    with pytest.raises(RuntimeError, match="roll back"), world.db.transaction() as unit:
        assert world.conversations.delete_campaign_conversations(unit, campaign, owner_id=world.owner) == 1
        assert world.conversations.get_for_owner(unit, linked.id, owner_id=world.owner) is None
        raise RuntimeError("roll back")
    assert set(_ids(world)) == {linked.id, adjacent.id}
    with world.db.transaction() as unit:
        assert world.conversations.delete_campaign_conversations(unit, campaign, owner_id=world.owner) == 1
        assert world.conversations.delete_campaign_conversations(unit, campaign, owner_id=world.owner) == 0
    assert _ids(world) == [adjacent.id]


@needs_db
@pytest.mark.parametrize("legacy_writer", [False, True])
@pytest.mark.parametrize("linked", [False, True], ids=["personal", "campaign"])
def test_a_claim_waiting_on_deletion_cannot_resurrect_legacy_history(
    dsn: str, legacy_writer: bool, linked: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner, db = _an_owner(dsn), _database(dsn)
    conversations, messages = PostgresConversationStore(), PostgresMessageStore(dsn)
    # Old arbitrary user-supplied IDs include human-readable text, not just UUIDs.
    retired = "Private title from a legacy client"
    assert messages.claim_conversation(retired, owner) == owner
    campaign = None
    if linked:
        with db.transaction() as unit:
            campaign = PostgresCampaignStore().create(unit, owner_id=owner, name="A").id
            assert conversations.link_campaign(unit, retired, owner_id=owner, campaign_id=campaign)
    messages.append_exchange(retired, "sage", "private question", "private answer")
    messages.append_attachment(retired, "notes.txt", "text/plain", "private handout")

    def claim() -> None:
        if legacy_writer:
            with pytest.raises(psycopg.DatabaseError) as refused, connect(dsn) as conn:
                conn.execute(
                    "INSERT INTO chat.conversations (conversation_id,user_id) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                    (retired, owner),
                )
            assert refused.value.sqlstate == "GGC01"
        else:
            with pytest.raises(ConversationUnavailable):
                messages.claim_conversation(retired, owner)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction() as unit:
            if campaign is None:
                # Keep the real delete transaction open until the older writer is waiting on it.
                deleting = PostgresMessageStore(dsn)
                monkeypatch.setattr(deleting, "_connect", lambda: nullcontext(pg(unit).conn))
                deleting.delete_owned(retired, owner)
            else:
                assert conversations.delete_campaign_conversations(unit, campaign, owner_id=owner) == 1
            pending = pool.submit(claim)
            assert _until_blocked(dsn)
        pending.result(timeout=PATIENCE)
    assert messages.owner_of(retired) is None
    assert messages.recent(retired, 10) == [] and messages.attachments_for(retired) == []
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        messages.append_exchange(retired, "sage", "late", "late response")
    with pytest.raises(ConversationUnavailable):
        messages.append_attachment(retired, "late.txt", "text/plain", "late content")
    with pytest.raises(ConversationUnavailable):
        messages.claim_conversation_strategy(retired, strategy="automatic", manual_alias=None, catalog_revision="v1")
    assert messages.claim_conversation(str(uuid.uuid4()), owner) == owner
    with connect(dsn) as conn:
        assert conn.execute("SELECT octet_length(digest) FROM chat.retired_conversations").fetchall() == [(32,)]
        assert conn.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema='chat' AND table_name='retired_conversations'"
        ).fetchall() == [("digest",)]


@needs_db
@pytest.mark.parametrize("isolation", [psycopg.IsolationLevel.REPEATABLE_READ, psycopg.IsolationLevel.SERIALIZABLE])
def test_an_old_transaction_snapshot_cannot_reclaim_a_post_snapshot_retirement(dsn: str, isolation) -> None:
    owner, db = _an_owner(dsn), _database(dsn)
    conversations = PostgresConversationStore()
    messages = PostgresMessageStore(dsn)
    retired = str(uuid.uuid4())
    messages.claim_conversation(retired, owner)
    with db.transaction() as unit:
        campaign = PostgresCampaignStore().create(unit, owner_id=owner, name="A").id
        conversations.link_campaign(unit, retired, owner_id=owner, campaign_id=campaign)
    insert = "INSERT INTO chat.conversations(conversation_id,user_id) VALUES(%s,%s) ON CONFLICT DO NOTHING"
    with pytest.raises(psycopg.DatabaseError) as refusal, connect(dsn, autocommit=False) as stale:
        stale.isolation_level = isolation
        assert stale.execute("SELECT 1 FROM chat.conversations WHERE conversation_id=%s", (retired,)).fetchone()
        with db.transaction() as unit:
            assert conversations.delete_campaign_conversations(unit, campaign, owner_id=owner) == 1
        stale.execute(insert, (retired, owner))
    assert refusal.value.sqlstate in {"GGC01", "40001"}
    assert messages.owner_of(retired) is None

    fresh = str(uuid.uuid4())
    with connect(dsn, autocommit=False) as client:
        client.isolation_level = isolation
        with client.transaction(force_rollback=True):
            client.execute(insert, (fresh, owner))
        assert messages.owner_of(fresh) is None
        client.execute(insert, (fresh, owner))
    assert messages.owner_of(fresh) == owner
    with connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM chat.retired_conversations").fetchone() == (1,)


@needs_db
@pytest.mark.parametrize("operation", ["create", "link"])
def test_create_and_link_recheck_parent_after_a_winning_campaign_deletion(dsn: str, operation: str) -> None:
    owner, db = _an_owner(dsn), _database(dsn)
    conversations = PostgresConversationStore()
    with db.transaction() as unit:
        campaign = PostgresCampaignStore().create(unit, owner_id=owner, name="A").id
        thread = conversations.create(unit, owner_id=owner, campaign_id=None, started_mode="sage", title=None)

    def enter() -> None:
        with db.transaction() as unit:
            if operation == "link":
                assert not conversations.link_campaign(unit, thread.id, owner_id=owner, campaign_id=campaign)
            else:
                with pytest.raises(MissingParent):
                    conversations.create(unit, owner_id=owner, campaign_id=campaign, started_mode="gm", title=None)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with connect(dsn, autocommit=False) as deleter:
            deleter.execute("SELECT id FROM campaign.campaigns WHERE id=%s FOR UPDATE", (campaign,))
            entered = pool.submit(enter)
            assert _until_blocked(dsn)
            deleter.execute("DELETE FROM campaign.campaigns WHERE id=%s", (campaign,))
        entered.result(timeout=PATIENCE)
    with connect(dsn) as conn:
        assert conn.execute("SELECT conversation_id,campaign_id FROM chat.conversations").fetchall() == [
            (thread.id, None)
        ]


@needs_db
@pytest.mark.parametrize("corruption", ["owner", "outside_entry", "outside_message"])
def test_preflight_refuses_crossed_links_without_destroying_either_history(dsn: str, corruption: str) -> None:
    owner, db = _an_owner(dsn), _database(dsn)
    store, messages = PostgresConversationStore(), PostgresMessageStore(dsn)
    with db.transaction() as unit:
        campaign = PostgresCampaignStore().create(unit, owner_id=owner, name="A").id
        inside = store.create(unit, owner_id=owner, campaign_id=campaign, title=None, started_mode="gm").id
        outside = store.create(unit, owner_id=owner, campaign_id=None, title=None, started_mode="gm").id
    if corruption == "owner":
        with connect(dsn) as conn:
            other = conn.execute(
                "INSERT INTO auth.users(email,password_hash) VALUES('second@example.com','x') RETURNING id"
            ).fetchone()[0]
            conn.execute("UPDATE chat.conversations SET user_id=%s WHERE conversation_id=%s", (other, inside))
    else:
        message_thread, entry_thread = (inside, outside) if corruption == "outside_entry" else (outside, inside)
        message = messages.append(message_thread, "gm", "user", "another thread's text")
        with connect(dsn) as conn:
            conn.execute(
                "INSERT INTO chat.timeline_entries(entry_id,conversation_id,entry_kind,schema_version,"
                "created_at,payload,user_message_id) VALUES (%s,%s,'chat',1,now(),'{}',%s)",
                ("ent_" + "x" * 22, entry_thread, message),
            )
    with pytest.raises(ForeignCampaignConversation), db.transaction() as unit:
        store.delete_campaign_conversations(unit, campaign, owner_id=owner)
    with connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM chat.conversations").fetchone()[0] == 2
        assert conn.execute("SELECT count(*) FROM chat.retired_conversations").fetchone()[0] == 0


@needs_db
@pytest.mark.parametrize("kind", ["tool", "edit"])
@pytest.mark.parametrize("edge", ["campaign", "thread", "entry"])
def test_crossed_invocation_edges_are_refused_from_either_side(dsn: str, kind: str, edge: str) -> None:
    owner, db = _an_owner(dsn), _database(dsn)
    campaigns, store = PostgresCampaignStore(), PostgresConversationStore()
    with db.transaction() as unit:
        a = campaigns.create(unit, owner_id=owner, name="A").id
        b = campaigns.create(unit, owner_id=owner, name="B").id
        first = store.create(unit, owner_id=owner, campaign_id=a, title=None, started_mode="gm").id
        second = store.create(unit, owner_id=owner, campaign_id=b, title=None, started_mode="gm").id
    entry = "ent_" + "z" * 22
    with connect(dsn) as conn:
        conn.execute(
            "INSERT INTO chat.timeline_entries(entry_id,conversation_id,entry_kind,schema_version,created_at,payload)"
            " VALUES(%s,%s,%s,1,now(),'{}')", (entry, first if edge == "entry" else second, kind),
        )
        common = "owner_id,campaign_id,conversation_id,entry_id,invocation_id,status,attempt,attempt_deadline,"
        common += "cancel_requested,schema_version,created_at,updated_at"
        values = "%s,%s,%s,%s,'zzzzzzzzzzzzzzzz','working',1,now(),false,1,now(),now()"
        args = (owner, a if edge == "campaign" else b, first if edge == "thread" else second, entry)
        if kind == "tool":
            conn.execute(f"INSERT INTO campaign.tool_invocations({common},tool_id,brief) "
                         f"VALUES({values},'npc','scoped brief')", args)
        else:
            conn.execute(f"INSERT INTO campaign.document_edits({common},document_id,document_type,document_title,"
                         f"scope_kind,instruction_kind,instruction_text,base_write_revision) "
                         f"VALUES({values},%s,'npc','private','document','text','scope',1)", (*args, "doc_" + "x" * 22))
    for campaign in (a, b):
        with pytest.raises(ForeignCampaignConversation), db.transaction() as unit:
            store.delete_campaign_conversations(unit, campaign, owner_id=owner)
    with connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM chat.conversations").fetchone() == (2,)


@needs_db
def test_two_requests_racing_to_bind_a_channel_leave_exactly_one_winner(dsn: str) -> None:
    """A14. The loser really waits — `pg_stat_activity` says so — and when the
    winner commits, READ COMMITTED re-evaluates the loser's WHERE, finds
    `started_mode` is no longer NULL, updates nothing and reads the winner back."""
    owner = _an_owner(dsn)
    store = PostgresConversationStore()
    conversation = str(uuid.uuid4())
    with connect(dsn) as conn:
        conn.execute(
            "INSERT INTO chat.conversations (conversation_id, user_id) VALUES (%s, %s)",
            (conversation, owner),
        )

    loser: list[str | None] = []
    blocked: list[bool] = []

    def second() -> None:
        with _database(dsn).transaction() as unit:
            loser.append(store.bind_started_mode(unit, conversation, owner_id=owner, mode="sage"))

    thread = threading.Thread(target=second, daemon=True)
    with _database(dsn).transaction() as unit:
        winner = store.bind_started_mode(unit, conversation, owner_id=owner, mode="gm")
        thread.start()
        blocked.append(_until_blocked(dsn))
    thread.join(PATIENCE)

    assert blocked == [True], "the second transaction never waited, so this test proves nothing"
    assert not thread.is_alive(), "the second transaction never finished"
    assert winner == "gm"
    assert loser == ["gm"], "the loser must be handed the winner's channel, not its own"


@needs_db
def test_two_requests_racing_to_link_the_same_conversation_leave_exactly_one_link(
    dsn: str,
) -> None:
    owner = _an_owner(dsn)
    store, campaigns, database = (
        PostgresConversationStore(),
        PostgresCampaignStore(),
        _database(dsn),
    )
    with database.transaction() as unit:
        first = campaigns.create(unit, owner_id=owner, name="First").id
    with database.transaction() as unit:
        second_campaign = campaigns.create(unit, owner_id=owner, name="Second").id
    with database.transaction() as unit:
        made = store.create(
            unit, owner_id=owner, campaign_id=None, title=None, started_mode="gm"
        )

    loser: list[bool] = []
    blocked: list[bool] = []

    def contend() -> None:
        with _database(dsn).transaction() as unit:
            loser.append(
                store.link_campaign(
                    unit, made.id, owner_id=owner, campaign_id=second_campaign
                )
            )

    thread = threading.Thread(target=contend, daemon=True)
    with database.transaction() as unit:
        won = store.link_campaign(unit, made.id, owner_id=owner, campaign_id=first)
        thread.start()
        blocked.append(_until_blocked(dsn))
    thread.join(PATIENCE)

    assert blocked == [True], "the second transaction never waited, so this test proves nothing"
    assert won and loser == [False], "exactly one link, and the loser is told it did not link"
    with database.transaction() as unit:
        assert store.campaign_for_owner(unit, made.id, owner_id=owner) == first


@needs_db
def test_a_rename_racing_an_archive_leaves_one_consistent_row(dsn: str) -> None:
    """Both writes touch the same row, so the second waits for the first; it
    then applies on top rather than overwriting it, and the row carries both."""
    owner = _an_owner(dsn)
    store, database = PostgresConversationStore(), _database(dsn)
    with database.transaction() as unit:
        made = store.create(
            unit, owner_id=owner, campaign_id=None, title="Before", started_mode="gm"
        )

    blocked: list[bool] = []

    def archive() -> None:
        with _database(dsn).transaction() as unit:
            store.set_archived(unit, made.id, owner_id=owner, archived=True)

    thread = threading.Thread(target=archive, daemon=True)
    with database.transaction() as unit:
        store.rename(unit, made.id, owner_id=owner, title="After")
        thread.start()
        blocked.append(_until_blocked(dsn))
    thread.join(PATIENCE)

    assert blocked == [True], "the archive never waited, so this test proves nothing"
    with database.transaction() as unit:
        read = store.get_for_owner(unit, made.id, owner_id=owner)
    assert read is not None
    assert read.title == "After" and read.is_archived


# ── What the routes rely on, proved on PostgreSQL (1kg.2.4 A2) ───────────────


@needs_db
def test_a_created_conversation_is_claimed_by_its_creator_and_binds_a_manual_model(dsn: str) -> None:
    """A8's PostgreSQL half (ruling A2-16). `POST /chat` is not modified: a
    conversation the store created already has its ownership row, so the claim
    returns the creator, and the model-routing columns are still NULL, so the
    first turn's manual preference BINDS rather than losing to the create and
    answering 409 (`b8o.2`)."""
    owner = _an_owner(dsn)
    with _database(dsn).transaction() as unit:
        made = PostgresConversationStore().create(
            unit, owner_id=owner, campaign_id=None, title=None, started_mode="gm"
        )
    messages = PostgresMessageStore(dsn)
    alias = enabled_profiles()[0].alias
    assert messages.claim_conversation(made.id, owner) == owner
    assert messages.claim_conversation_strategy(
        made.id, strategy="manual", manual_alias=alias, catalog_revision=CATALOG_REVISION
    ) == ("manual", alias)


@needs_db
def test_attachment_context_and_metadata_for_older_rows(dsn: str, monkeypatch) -> None:
    store = PostgresMessageStore(dsn)
    conversation_id = str(uuid.uuid4())
    store.claim_conversation(conversation_id, _an_owner(dsn))
    for filename, text in [("first.txt", "Map"), ("second.txt", "Café at the crossroads")]:
        store.append_attachment(conversation_id, filename, "text/plain", text)

    # The conversation was written before the current text cap applied.
    monkeypatch.setattr(config, "ATTACHMENT_MAX_CHARS", 9)
    context = store.attachments_for(conversation_id)
    assert [item.extracted_text for item in context] == ["Map", "Café"]
    assert [(item.filename, item.chars) for item in store.attachment_summaries(conversation_id)] == [
        ("first.txt", 3), ("second.txt", len("Café at the crossroads")),
    ]


@needs_db
def test_concurrent_uploads_share_the_same_attachment_limit(dsn: str, monkeypatch) -> None:
    monkeypatch.setattr(history, "MAX_CONVERSATION_ATTACHMENTS", 1)
    store = PostgresMessageStore(dsn)
    conversation_id = str(uuid.uuid4())
    store.claim_conversation(conversation_id, _an_owner(dsn))
    ready = threading.Barrier(2, timeout=PATIENCE)

    def upload(filename: str) -> bool:
        ready.wait()
        try:
            store.append_attachment(conversation_id, filename, "text/plain", "A note")
        except AttachmentLimitReached:
            return False
        return True

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(upload, ("first.txt", "second.txt"))) == [False, True]
    assert len(store.attachment_summaries(conversation_id)) == 1


@needs_db
def test_a_conversation_chat_claimed_by_a_client_uuid_reads_back_with_nothing_recorded(dsn: str) -> None:
    """A4's PostgreSQL half (ruling A2-16). Every conversation in production was
    made by `claim_conversation` with a client-minted UUID; it reads back through
    both read methods with all five metadata fields NULL, and the wire carries it
    as a valid `Conversation`."""
    owner = _an_owner(dsn)
    legacy = str(uuid.uuid4())
    assert PostgresMessageStore(dsn).claim_conversation(legacy, owner) == owner
    store = PostgresConversationStore()
    with _database(dsn).transaction() as unit:
        read = store.get_for_owner(unit, legacy, owner_id=owner)
        page = store.list_for_owner(unit, owner)
    assert read is not None
    assert [page_row.id for page_row in page.items] == [legacy]
    for row in (read, page.items[0]):
        assert (row.campaign_id, row.title, row.started_mode, row.updated_at, row.archived_at) == (None,) * 5
        wire = conversations_api.to_wire(row)
        assert wire.conversation_id == legacy and wire.started_mode is None


#: Three ids that differ only in `-`, `_` and nothing, which a linguistic
#: collation may order differently from code points. The ORDER BY is the index's
#: and deliberately carries no `COLLATE "C"` (ruling A2-15: residual accepted).
_COLLATION_IDS = ("cnv_a-b", "cnv_ab", "cnv_a_b")


@needs_db
def test_postgresql_pages_ids_that_tie_on_time_exactly_once_in_its_own_order(dsn: str) -> None:
    """Ruling A2-15. The twin orders a tie by code point and PostgreSQL by the
    database's collation, so the two may disagree about the ORDER of these ids;
    what must hold is that PostgreSQL's cursor pages them exactly once, in the
    order its own single page shows, at every page size. The collation facts are
    in the message so a failing run shows what the server was using."""
    owner = _an_owner(dsn)
    with connect(dsn) as conn:
        for conversation_id in _COLLATION_IDS:
            conn.execute(
                "INSERT INTO chat.conversations (conversation_id, user_id, created_at) VALUES (%s, %s, %s)",
                (conversation_id, owner, T0),
            )
        collation = conn.execute(
            "SELECT datcollate FROM pg_database WHERE datname = current_database()"
        ).fetchone()[0]
        dash_first = conn.execute("SELECT 'cnv_a-b' < 'cnv_ab'").fetchone()[0]
    facts = f"datcollate={collation!r}, 'cnv_a-b' < 'cnv_ab' is {dash_first}"
    store, database = PostgresConversationStore(), _database(dsn)
    with database.transaction() as unit:
        whole = [row.id for row in store.list_for_owner(unit, owner).items]
    assert sorted(whole) == sorted(_COLLATION_IDS), facts
    for size in (1, 2):
        walked: list[str] = []
        cursor: str | None = None
        for _ in range(10):
            with database.transaction() as unit:
                page = store.list_for_owner(unit, owner, cursor=cursor, limit=size)
            walked.extend(row.id for row in page.items)
            cursor = page.next_cursor
            if cursor is None:
                break
        assert walked == whole, f"limit {size}: {walked} against {whole}; {facts}"


@needs_db
@pytest.mark.parametrize("linked", [False, True], ids=["personal", "campaign"])
def test_signed_conversation_delete_cascades_and_refuses_stale_writes(
    dsn: str, monkeypatch: pytest.MonkeyPatch, linked: bool,
) -> None:
    from contextlib import closing
    from unittest.mock import Mock
    from urllib.parse import quote

    from fastapi.testclient import TestClient

    import service.app as appmod
    from service import ratelimit
    from service.auth_store import PostgresAuthStore
    from service.session import SessionData, encode_session
    from service.timeline_store import PostgresTimelineStore, new_entry_id

    owner = _an_owner(dsn)
    role = "dm" if linked else "player"
    with connect(dsn) as connection:
        connection.execute("UPDATE auth.users SET role = %s WHERE id = %s", (role, owner))
        other = connection.execute(
            "INSERT INTO auth.users (email, password_hash) VALUES ('other@example.com', 'x') RETURNING id"
        ).fetchone()[0]
    db = _database(dsn)
    messages, timeline = PostgresMessageStore(db=db), PostgresTimelineStore()
    deleted = "personal history from an old client"
    kept = "history from another account"
    missing = "conversation never created"
    private_text = "Owner private deletion canary"
    other_text = "Keep this other account history"
    messages.claim_conversation(deleted, owner)
    messages.claim_conversation(kept, other)
    messages.append_exchange(deleted, "sage", private_text, "private answer")
    messages.append_exchange(kept, "sage", other_text, "another answer")
    messages.append_attachment(deleted, "private-canary.txt", "text/plain", private_text)
    messages.claim_conversation_strategy(deleted, strategy="auto", manual_alias=None, catalog_revision=CATALOG_REVISION)
    try:
        with db.transaction() as unit:
            if linked:
                campaign = PostgresCampaignStore().create(unit, owner_id=owner, name="Harbour").id
                assert PostgresConversationStore().link_campaign(unit, deleted, owner_id=owner, campaign_id=campaign)
            timeline.append(unit, deleted, {
                "schema_version": 1, "entry_kind": "chat", "entry_id": new_entry_id(),
                "created_at": T0.isoformat(), "mode": "sage", "prompt": private_text, "answer": None,
            }, T0, owner_id=owner)
            assert len(timeline.entry_window(unit, deleted, before=None, limit=10)) == 1

        secret = "conversation-delete-signed-test-only"
        provider = Mock()
        monkeypatch.setattr(config, "SESSION_SECRET", secret)
        monkeypatch.setattr(ratelimit, "check_chat_request", lambda _owner: None)
        monkeypatch.delitem(appmod.app.dependency_overrides, appmod.require_session, raising=False)
        overrides = {
            appmod.get_auth_store: lambda: PostgresAuthStore(db=db),
            appmod.get_message_store: lambda: messages,
            appmod.get_service: lambda: provider,
            appmod.get_timeline_database: lambda: db,
            appmod.get_timeline_store: lambda: timeline,
            appmod.get_usage_day: lambda: None,
        }
        for dependency, substitute in overrides.items():
            monkeypatch.setitem(appmod.app.dependency_overrides, dependency, substitute)

        def headers(account: int, account_role: str) -> dict[str, str]:
            cookie = encode_session(SessionData(account, account_role), secret)
            return {"Cookie": f"{config.SESSION_COOKIE_NAME}={cookie}", "Origin": "https://testserver"}

        owner_headers, other_headers = headers(owner, role), headers(other, "player")
        path = "/conversations/" + quote(deleted, safe="")
        absent_path = "/conversations/" + quote(missing, safe="")
        with closing(TestClient(appmod.app, base_url="https://testserver")) as client:
            assert private_text in client.get(path + "/messages", headers=owner_headers).text
            refused_origin = client.delete(path, headers={**owner_headers, "Origin": "https://other.invalid"})
            assert refused_origin.status_code == 403
            denied = client.delete(path, headers=other_headers)
            absent = client.delete(absent_path, headers=owner_headers)
            assert messages.owner_of(deleted) == owner
            erased = client.delete(path, headers=owner_headers)
            replay = client.delete(path, headers=owner_headers)
            for response in (denied, absent, erased, replay):
                assert (response.status_code, response.content) == (204, b"")
                assert response.headers["Cache-Control"] == "no-store"
                assert response.headers == erased.headers

            assert client.get(path + "/messages", headers=owner_headers).json()["messages"] == []
            assert client.get(path + "/attachments", headers=owner_headers).json()["attachments"] == []
            retry = client.post("/chat", headers=owner_headers, json={
                "prompt": "Tell me about initiative", "mode": "sage", "conversation_id": deleted,
            })
            assert (retry.status_code, retry.json()) == (403, {"detail": "not your conversation"})
        assert provider.mock_calls == []
        assert messages.owner_of(deleted) is None
        assert messages.recent(deleted, 10) == []
        assert messages.attachments_for(deleted) == []
        assert messages.conversation_binding(deleted) is None
        with db.transaction() as unit:
            assert timeline.entry_window(unit, deleted, before=None, limit=10) == []
        assert messages.owner_of(kept) == other
        assert messages.recent(kept, 10)[0].content == other_text
        for account in (owner, other):
            with pytest.raises(ConversationUnavailable):
                messages.claim_conversation(deleted, account)
        with connect(dsn) as connection:
            digests = connection.execute("SELECT octet_length(digest) FROM chat.retired_conversations").fetchall()
            assert digests == [(32,)]
        assert messages.claim_conversation(missing, owner) == owner
    finally:
        db.close()


@needs_db
def test_signed_conversation_metadata_and_timeline_refuse_foreign_and_missing_alike(
    dsn: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-2 through mounted GM routes and PostgreSQL, including a real cursor and relink conflict."""
    from contextlib import closing

    import httpx
    from fastapi.testclient import TestClient

    import service.app as appmod
    from service.auth_store import PostgresAuthStore
    from service.session import SessionData, encode_session
    from service.tests.test_recap_window import append_chat
    from service.timeline_store import PostgresTimelineStore
    from service.workbench_api import NOT_FOUND_DETAIL

    with connect(dsn) as connection:
        owners = [
            connection.execute(
                "INSERT INTO auth.users (email, password_hash, role) VALUES (%s, 'x', 'dm') RETURNING id",
                (email,),
            ).fetchone()[0]
            for email in ("gm@example.com", "other@example.com")
        ]
    campaigns, conversations, timeline = PostgresCampaignStore(), PostgresConversationStore(), PostgresTimelineStore()
    secret = "local-conversation-authorization-test"
    origin = "https://testserver"
    missing = new_conversation_id()
    titles = {owner: f"Private route title {owner}" for owner in owners}
    newer = {owner: f"Private latest turn {owner}" for owner in owners}
    older = {owner: f"Private earlier turn {owner}" for owner in owners}
    tokens = {
        owner: {"Cookie": f"{config.SESSION_COOKIE_NAME}={encode_session(SessionData(owner, 'dm'), secret)}",
                "Origin": origin}
        for owner in owners
    }

    with closing(_database(dsn)) as db:
        linked: dict[int, Conversation] = {}
        alternatives: dict[int, str] = {}
        with db.transaction() as unit:
            for owner in owners:
                campaign = campaigns.create(unit, owner_id=owner, name="Current campaign").id
                alternatives[owner] = campaigns.create(unit, owner_id=owner, name="Other own campaign").id
                row = conversations.create(
                    unit, owner_id=owner, campaign_id=campaign, title=titles[owner], started_mode="gm", now=T0,
                )
                linked[owner] = row
                append_chat(timeline, unit, row.id, owner, T0, older[owner], "Recorded")
                append_chat(timeline, unit, row.id, owner, T0 + timedelta(seconds=1), newer[owner], "Recorded")

        monkeypatch.setattr(config, "SESSION_SECRET", secret)
        monkeypatch.delitem(appmod.app.dependency_overrides, appmod.require_session, raising=False)
        for dependency, substitute in {
            appmod.get_auth_store: lambda: PostgresAuthStore(db=db),
            appmod.get_timeline_database: lambda: db,
            appmod.get_timeline_store: lambda: timeline,
        }.items():
            monkeypatch.setitem(appmod.app.dependency_overrides, dependency, substitute)

        def expect_same_refusal(foreign: httpx.Response, absent: httpx.Response) -> None:
            assert (absent.status_code, absent.json()) == (404, {"detail": dict(NOT_FOUND_DETAIL)})
            assert (foreign.status_code, foreign.content) == (absent.status_code, absent.content)
            assert sorted(foreign.headers.multi_items()) == sorted(absent.headers.multi_items())
            assert foreign.headers["Cache-Control"] == "no-store"
            for canary in (*titles.values(), *newer.values(), *older.values()):
                assert canary not in foreign.text

        with closing(TestClient(appmod.app, base_url=origin)) as client:
            headers_and_paths = {
                owner: (tokens[owner], f"/conversations/{linked[owner].id}") for owner in owners
            }
            absent_path = f"/conversations/{missing}"
            receipts: dict[int, tuple[bytes, bytes, bytes]] = {}
            cursors: dict[int, str] = {}
            for owner, (headers, path) in headers_and_paths.items():
                metadata = client.get(path, headers=headers)
                assert metadata.status_code == 200 and metadata.json()["title"] == titles[owner]
                first = client.get(path + "/timeline", headers=headers, params={"limit": 1})
                assert first.status_code == 200
                assert first.json()["items"][0]["prompt"] == newer[owner]
                cursor = first.json()["next_cursor"]
                assert isinstance(cursor, str) and cursor
                cursors[owner] = cursor
                second = client.get(path + "/timeline", headers=headers, params={"limit": 1, "cursor": cursor})
                assert second.status_code == 200
                assert second.json()["items"][0]["prompt"] == older[owner]
                assert second.json()["next_cursor"] is None
                receipts[owner] = metadata.content, first.content, second.content

            for owner, caller in zip(owners, reversed(owners), strict=True):
                _, own_path = headers_and_paths[owner]
                other_headers, other_path = headers_and_paths[caller]
                patch = {"schema_version": 1, "campaign_id": alternatives[caller]}
                conflict = client.patch(other_path, headers=other_headers, json=patch)
                assert conflict.status_code == 409
                assert conflict.json()["detail"]["code"] == "already_linked"
                rebind = {"schema_version": 1, "started_mode": "sage"}
                invalid = client.patch(other_path, headers=other_headers, json=rebind)
                assert invalid.status_code == 422
                assert invalid.json()["detail"]["field"] == "started_mode"
                expect_same_refusal(client.get(own_path, headers=other_headers),
                                    client.get(absent_path, headers=other_headers))
                for mutation in (patch, rebind, {"schema_version": 1, "title": "Should never be written"}):
                    expect_same_refusal(client.patch(own_path, headers=other_headers, json=mutation),
                                        client.patch(absent_path, headers=other_headers, json=mutation))
                for params in ({"limit": 1}, {"limit": 1, "cursor": cursors[owner]}):
                    expect_same_refusal(client.get(own_path + "/timeline", headers=other_headers, params=params),
                                        client.get(absent_path + "/timeline", headers=other_headers, params=params))

            for owner, (own_headers, own_path) in headers_and_paths.items():
                current = client.get(own_path, headers=own_headers)
                first = client.get(own_path + "/timeline", headers=own_headers, params={"limit": 1})
                second = client.get(
                    own_path + "/timeline", headers=own_headers, params={"limit": 1, "cursor": cursors[owner]},
                )
                assert (current.content, first.content, second.content) == receipts[owner]

        with db.transaction() as unit:
            assert timeline.owner_of(unit, missing) is None
            for owner, row in linked.items():
                assert timeline.owner_of(unit, row.id) == owner


@needs_db
def test_signed_conversation_index_and_create_stay_in_the_requested_channel_and_owner_scope(
    dsn: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-2 for signed conversation collection reads, cursors and creation."""
    from contextlib import closing

    import httpx
    from fastapi.testclient import TestClient

    import service.app as appmod
    from service import campaign_identity as ident
    from service import ratelimit
    from service.auth_store import PostgresAuthStore
    from service.session import SessionData, encode_session
    from service.workbench_api import NOT_FOUND_DETAIL

    with connect(dsn) as conn:
        owners = [
            conn.execute(
                "INSERT INTO auth.users (email, password_hash, role) VALUES (%s, 'x', 'dm') RETURNING id",
                (f"owner{index}@example.com",),
            ).fetchone()[0]
            for index in range(2)
        ]
    absent_campaign = ident.new_id(ident.CAMPAIGN)
    origin, secret = "https://testserver", "local-signed-conversation-index-test-only"
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    monkeypatch.setattr(ratelimit, "workbench_write_limiter", ratelimit.SlidingWindowLimiter(
        config.WORKBENCH_WRITE_RATE_LIMIT_PER_ACCOUNT, config.WORKBENCH_WRITE_RATE_LIMIT_WINDOW_S,
    ))
    monkeypatch.delitem(appmod.app.dependency_overrides, appmod.require_session, raising=False)

    def same_response(foreign: httpx.Response, absent: httpx.Response) -> None:
        assert (foreign.status_code, foreign.content) == (absent.status_code, absent.content)
        assert sorted(foreign.headers.multi_items()) == sorted(absent.headers.multi_items())
        assert foreign.headers["cache-control"] == "no-store"

    def durable_rows() -> dict[str, list[tuple[str]]]:
        with connect(dsn) as conn:
            return {
                table: conn.execute(f"SELECT to_jsonb(r)::text AS payload FROM {table} r ORDER BY payload").fetchall()
                for table in (
                    "chat.conversations", "chat.timeline_entries", "chat.messages", "chat.attachments",
                    "campaign.authz_state", "audit.events",
                )
            }

    with closing(_database(dsn)) as db, closing(TestClient(appmod.app, base_url=origin)) as client:
        for dependency, substitute in {
            appmod.get_auth_store: lambda: PostgresAuthStore(db=db),
            appmod.get_timeline_database: lambda: db,
        }.items():
            monkeypatch.setitem(appmod.app.dependency_overrides, dependency, substitute)
        with db.transaction() as unit:
            store = PostgresCampaignStore()
            campaigns = {owner: store.create(unit, owner_id=owner, name=f"Campaign {owner}").id for owner in owners}

        def request(
            owner: int, method: str, *, body: dict[str, Any] | None = None, params: dict[str, Any] | None = None,
        ) -> httpx.Response:
            signed = encode_session(SessionData(owner, "dm"), secret)
            return client.request(method, "/conversations", json=body, params=params, headers={
                "Cookie": f"{config.SESSION_COOKIE_NAME}={signed}", "Origin": origin,
            })

        rows: dict[int, dict[str, str]] = {}
        for owner_index, owner in enumerate(owners):
            rows[owner] = {}
            for index, (key, mode) in enumerate((
                ("sage", "sage"), ("old-spell", "spell"), ("new-spell", "spell"), ("table", "gm"),
            )):
                campaign = campaigns[owner] if mode == "gm" else None
                result = request(owner, "POST", body={
                    "schema_version": 1, "started_mode": mode, "title": f"Private {key} {owner}",
                    "campaign_id": campaign,
                })
                assert result.status_code == 201
                made = result.json()
                assert (made["campaign_id"], made["started_mode"]) == (campaign, mode)
                conversation = made["conversation_id"]
                rows[owner][key] = conversation
                # Keep every sort key distinct so an unknown cursor at the same cutoff has identical ordering.
                with connect(dsn) as conn:
                    conn.execute("UPDATE chat.conversations SET created_at = %s WHERE conversation_id = %s",
                                 (T0 + timedelta(minutes=owner_index, seconds=index), conversation))

        cursors, pages = {}, {}
        for owner in owners:
            sage = request(owner, "GET", params={"started_mode": "sage"})
            assert sage.status_code == 200
            assert [item["conversation_id"] for item in sage.json()["items"]] == [rows[owner]["sage"]]
            first = request(owner, "GET", params={"started_mode": "spell", "limit": 1})
            assert first.status_code == 200
            assert [item["conversation_id"] for item in first.json()["items"]] == [rows[owner]["new-spell"]]
            cursors[owner] = first.json()["next_cursor"]
            assert isinstance(cursors[owner], str) and cursors[owner]
            second = request(owner, "GET", params={"started_mode": "spell", "limit": 1, "cursor": cursors[owner]})
            assert second.status_code == 200 and second.json()["next_cursor"] is None
            assert [item["conversation_id"] for item in second.json()["items"]] == [rows[owner]["old-spell"]]
            table = request(owner, "GET", params={"campaign_id": campaigns[owner]})
            assert table.status_code == 200
            assert [item["conversation_id"] for item in table.json()["items"]] == [rows[owner]["table"]]
            pages[owner] = sage.content, first.content, table.content

        before = durable_rows()
        assert len(before["chat.conversations"]) == 8
        for owner_index, (caller, target) in enumerate(zip(owners, reversed(owners), strict=True)):
            foreign = campaigns[target]
            cursor = cursors[target]
            absent_page = request(caller, "GET", params={"campaign_id": absent_campaign, "cursor": cursor})
            assert absent_page.status_code == 200
            assert absent_page.json() == {"schema_version": 1, "items": [], "next_cursor": None}
            same_response(request(caller, "GET", params={"campaign_id": foreign, "cursor": cursor}), absent_page)

            timestamp, _ = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
            missing_tuple = json.dumps([timestamp, new_conversation_id()]).encode()
            absent_cursor = base64.urlsafe_b64encode(missing_tuple).decode().rstrip("=")
            comparison = request(caller, "GET", params={"started_mode": "spell", "cursor": absent_cursor})
            assert comparison.status_code == 200
            expected = [rows[caller]["new-spell"], rows[caller]["old-spell"]] if owner_index == 0 else []
            assert [item["conversation_id"] for item in comparison.json()["items"]] == expected
            same_response(request(caller, "GET", params={"started_mode": "spell", "cursor": cursor}), comparison)

            create = {"schema_version": 1, "started_mode": "gm", "title": "Uncommitted table"}
            absent_create = request(caller, "POST", body={**create, "campaign_id": absent_campaign})
            assert (absent_create.status_code, absent_create.json()) == (404, {"detail": dict(NOT_FOUND_DETAIL)})
            same_response(request(caller, "POST", body={**create, "campaign_id": foreign}), absent_create)

        for owner in owners:
            assert (
                request(owner, "GET", params={"started_mode": "sage"}).content,
                request(owner, "GET", params={"started_mode": "spell", "limit": 1}).content,
                request(owner, "GET", params={"campaign_id": campaigns[owner]}).content,
            ) == pages[owner]
        assert durable_rows() == before
