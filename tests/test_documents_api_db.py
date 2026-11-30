"""The document routes' compositions against a real PostgreSQL (bead 1kg.5.2).

What no twin can prove: who waits for whom. Every race here is explicit — a
third connection holds a row, the requests under test are started, the SERVER
is asked (`pg_stat_activity`) whether they are really blocked, and only then is
the row let go — so nothing depends on timing. And one thing the twin can only
claim: that its library and history orders are PostgreSQL's, ties included.

The routes' answers over the twins are `service/tests/test_documents_api.py`'s;
the store's own behaviour in both worlds is `tests/test_document_db.py`'s.

Requires DATABASE_URL (CI sets it for this file, `.github/workflows/ci.yml`,
pinned by `service/tests/test_ci_workflow.py`). Without it every test skips.
"""

from __future__ import annotations

import itertools
import json
import logging
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import psycopg
import pytest
from _pg import connect, needs_db, throwaway_database
from fastapi import HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from test_reveal_db import _campaign, _clear, _parts, _pg_world, _seat, _session, _write

import config
from service import app as appmod
from service import campaign_identity as ident
from service import migrations as mig
from service.asset_store import Measured, PostgresAssetStore
from service.audit_log import PostgresAuditLog
from service.auth_store import PostgresAuthStore
from service.campaign_store import InMemoryCampaignStore, PostgresCampaignStore
from service.conversation_store import PostgresConversationStore
from service.db import AdvisoryLock, CampaignLockSettings, Database, InMemoryDatabase, PoolSettings, UnitOfWork
from service.document_edit_store import PostgresDocumentEditStore
from service.document_lifecycle_api import (
    NOT_APPLIED_MESSAGE,
    LifecycleStores,
    archive_document,
    archive_step_one,
    archive_step_two,
    delete_document,
    delete_step_one,
    delete_step_two,
    guarded,
    unarchive_document,
)
from service.document_store import SEAL_IDLE_S, InMemoryDocumentStore, PostgresDocumentStore
from service.document_wire import decode_history_cursor, decode_library_cursor
from service.documents_api import (
    UNAVAILABLE_MESSAGE,
    DocumentStores,
    attach_bibliography,
    create_document,
    patch_document,
    promote_entry,
    query_library,
    read_document,
    read_history,
    read_snapshot,
    restore_document,
    seal_document,
)
from service.image_attachments import attach_image
from service.jobs import PostgresJobQueue
from service.metrics import MetricPoint
from service.reveal_scope import DocumentCopies, EndReason, TableTarget
from service.session import SessionData, encode_session
from service.table_session_store import PostgresTableSessionStore, TableSession, no_slots
from service.tests.canary import Audience, CanarySet, CanaryWorld, LeakCapture, Surface
from service.timeline_store import PostgresTimelineStore, new_entry_id
from service.workbench_api import FORBIDDEN_ROLE_DETAIL, NOT_FOUND_DETAIL
from service.workbench_contracts import (
    Author,
    BibliographyAttachRequest,
    Document,
    DocumentCreateRequest,
    DocumentTypeId,
    FieldPatchRequest,
    ImageAttachRequest,
    LibraryQuery,
)

pytestmark = needs_db

CAMPAIGN = "cmp_" + "d" * 22
NOW = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
#: The interleaving tests wait for a THREAD, not for the database, so RQ-8's
#: five seconds would race the harness.
PATIENT = CampaignLockSettings(lock_timeout_s=1, transaction_timeout_s=30)
#: RQ-8's own bounds: a content write that asked for the campaign lock would be
#: refused within a second.
QUICK = CampaignLockSettings(lock_timeout_s=1, transaction_timeout_s=5)
PATIENCE = 15
_COMMANDS = itertools.count()


@pytest.fixture
def dsn() -> Iterator[str]:
    with throwaway_database("docsapi") as target:
        mig.migrate(target)
        yield target


@pytest.fixture
def owner(dsn: str) -> int:
    with connect(dsn) as conn:
        gm = int(conn.execute(
            "INSERT INTO auth.users (email, password_hash) VALUES ('gm@example.com', 'x') RETURNING id"
        ).fetchone()[0])
        conn.execute("INSERT INTO campaign.campaigns (id, owner_id, name) VALUES (%s, %s, 'Nocturne')",
                     (CAMPAIGN, gm))
    return gm


def _database(dsn: str, settings: CampaignLockSettings = PATIENT) -> Database:
    return Database(dsn, PoolSettings(sync_max=6, async_max=0, acquire_timeout_s=5), settings)


def _stores() -> DocumentStores:
    return DocumentStores(PostgresCampaignStore(), PostgresDocumentStore())


def _command() -> str:
    return f"cmd-db-{next(_COMMANDS):012d}-abc"


def _create(db: Any, stores: DocumentStores, owner: int, data: dict[str, Any] | None = None, *,
            command_id: str | None = None, doc_type: str = "npc", now: datetime = NOW) -> Document:
    request = DocumentCreateRequest.model_validate({
        "schema_version": 1, "command_id": command_id or _command(), "campaign_id": CAMPAIGN, "type": doc_type,
        "type_version": 1, "data": data if data is not None else {"name": "Mira"}})
    return create_document(db, stores, campaign_id=CAMPAIGN, owner_id=owner, request=request, now=now)


def _patch(db: Any, stores: DocumentStores, owner: int, document: str, base: int, fields: dict[str, Any],
           now: datetime = NOW) -> Document:
    request = FieldPatchRequest.model_validate({
        "schema_version": 1, "type": "npc", "type_version": 1, "base_write_revision": base, "fields": fields})
    return patch_document(db, stores, campaign_id=CAMPAIGN, document_id=document, owner_id=owner,
                          request=request, now=now)


def test_document_version_metrics_count_one_concurrent_seal_and_exclude_a_rolled_back_write(
    dsn: str, owner: int,
) -> None:
    db, stores = _database(dsn), _stores()
    document = _create(db, stores, owner)
    points: list[MetricPoint] = []

    class Sink:
        def record(self, point: MetricPoint) -> None:
            points.append(point)

    class RefusingCommit:
        @contextmanager
        def transaction(self) -> Iterator[UnitOfWork]:
            with db.transaction() as unit:
                yield unit
                raise psycopg.OperationalError("commit refused")

    sink = Sink()

    with pytest.raises(HTTPException) as seal_refused:
        seal_document(RefusingCommit(), stores, campaign_id=CAMPAIGN, document_id=document.document_id,
                      owner_id=owner, now=NOW, metrics=sink)
    assert seal_refused.value.status_code == 503
    unsealed = read_document(db, stores, campaign_id=CAMPAIGN, document_id=document.document_id, owner_id=owner)
    assert not unsealed.version.sealed
    assert points == []

    def seal() -> Document:
        return seal_document(db, stores, campaign_id=CAMPAIGN, document_id=document.document_id,
                             owner_id=owner, now=NOW, metrics=sink)

    with ThreadPoolExecutor(max_workers=2) as workers:
        first, second = workers.submit(seal), workers.submit(seal)
        assert first.result(timeout=PATIENCE).version.sealed
        assert second.result(timeout=PATIENCE).version.sealed
    assert [point.value for point in points] == ["version_sealed"]

    request = FieldPatchRequest.model_validate({
        "schema_version": 1, "type": "npc", "type_version": 1, "base_write_revision": document.write_revision,
        "fields": {"voice": "Private rollback fixture"},
    })
    with pytest.raises(HTTPException) as refused:
        patch_document(RefusingCommit(), stores, campaign_id=CAMPAIGN, document_id=document.document_id,
                       owner_id=owner, request=request, now=NOW, metrics=sink)
    assert refused.value.status_code == 503
    current = read_document(db, stores, campaign_id=CAMPAIGN, document_id=document.document_id, owner_id=owner)
    assert current.write_revision == document.write_revision
    assert "voice" not in current.data
    assert [point.value for point in points] == ["version_sealed"]

    saved = patch_document(db, stores, campaign_id=CAMPAIGN, document_id=document.document_id,
                           owner_id=owner, request=request, now=NOW, metrics=sink)
    with pytest.raises(HTTPException) as restore_refused:
        restore_document(RefusingCommit(), stores, campaign_id=CAMPAIGN, document_id=document.document_id,
                         owner_id=owner, version_number=1, now=NOW, metrics=sink)
    assert restore_refused.value.status_code == 503
    current = read_document(db, stores, campaign_id=CAMPAIGN, document_id=document.document_id, owner_id=owner)
    assert current == saved
    assert [point.value for point in points] == ["version_sealed", "fields_saved"]


def test_portraits_require_a_ready_image_in_the_documents_campaign_and_keep_old_versions(dsn: str, owner: int) -> None:
    db, stores = _database(dsn), _stores()
    assets = PostgresAssetStore(PostgresJobQueue(db))

    def reference(asset_id: str) -> dict[str, Any]:
        return {"asset_id": asset_id, "media_type": "image", "alt": "Portrait of Mira"}

    def upload(campaign: str, kind: str = "image", *, ready: bool = True) -> str:
        media_type = "image/png" if kind == "image" else "audio/mpeg"
        with db.transaction() as unit:
            reserved = assets.create(
                unit, campaign, owner_id=owner, kind=kind, media_type=media_type, size_bytes=120, now=NOW,
                alt="Portrait" if kind == "image" else None,
            )
            if ready:
                assets.start_processing(unit, campaign, reserved.id, owner_id=owner, now=NOW)
                measurements = Measured(media_type, 120, width=10, height=12) if kind == "image" else (
                    Measured(media_type, 120, duration_ms=2_000)
                )
                assets.mark_ready(unit, campaign, reserved.id, owner_id=owner, measured=measurements, now=NOW)
        return reserved.id

    try:
        with db.transaction() as unit:
            other = stores.campaigns.create(unit, owner_id=owner, name="Another campaign", now=NOW).id
        first, second = upload(CAMPAIGN), upload(CAMPAIGN)
        invalid = [upload(other), upload(CAMPAIGN, ready=False), upload(CAMPAIGN, "audio"), "ast_" + "x" * 22]
        for asset_id in invalid:
            with pytest.raises(RequestValidationError) as refused:
                _create(db, stores, owner, {"name": "Mira", "portrait": reference(asset_id)})
            assert refused.value.errors()[0]["loc"] == ("body", "portrait")

        command = _command()
        original = _create(db, stores, owner, {"name": "Mira", "portrait": reference(first)}, command_id=command)
        replay = _create(db, stores, owner, {"name": "Other", "portrait": reference(invalid[0])}, command_id=command)
        assert replay == original
        for wrong in invalid:
            with pytest.raises(RequestValidationError) as refused:
                _patch(db, stores, owner, original.document_id, 1, {"portrait": reference(wrong)})
            assert refused.value.errors()[0]["loc"] == ("body", "portrait")

        seal_document(db, stores, campaign_id=CAMPAIGN, document_id=original.document_id, owner_id=owner, now=NOW)
        changed = _patch(db, stores, owner, original.document_id, 1, {"portrait": reference(second)})
        assert changed.version.number == 2 and changed.data["portrait"].asset_id == second
        old = read_snapshot(
            db, stores, campaign_id=CAMPAIGN, document_id=original.document_id, owner_id=owner, number=1,
        )
        assert old.data["portrait"].asset_id == first
        with db.transaction() as unit:
            assets.delete(unit, CAMPAIGN, first, owner_id=owner, now=NOW)
        with pytest.raises(RequestValidationError) as refused:
            restore_document(
                db, stores, campaign_id=CAMPAIGN, document_id=original.document_id, owner_id=owner,
                version_number=1, now=NOW,
            )
        assert refused.value.errors()[0]["loc"] == ("body", "portrait")
        still = _patch(db, stores, owner, original.document_id, changed.write_revision, {"voice": "calm"})
        assert still.data["portrait"].asset_id == second
    finally:
        db.close()


def _waiting(dsn: str, waiters: int) -> bool:
    """Whether at least `waiters` backends on this database are blocked on a
    lock — the server's own account of it."""
    deadline = time.monotonic() + PATIENCE
    with connect(dsn) as conn:
        while time.monotonic() < deadline:
            blocked = conn.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND wait_event_type = 'Lock'"
            ).fetchone()[0]
            if blocked >= waiters:
                return True
            time.sleep(0.05)
    return False


def test_lore_attachment_uses_the_saved_rules_entry_and_preserves_the_version(
    dsn: str, owner: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    db, stores = _database(dsn), _stores()
    conversations, timeline = PostgresConversationStore(), PostgresTimelineStore()
    book = "D&D 5e Wiki — dnd5e.wikidot.com (CC BY-SA 3.0)"
    document = _create(db, stores, owner, {"name": "Almanac"}, doc_type="lore")
    entry_id, second_id = new_entry_id(), new_entry_id()
    try:
        with db.transaction() as unit:
            thread = conversations.create(unit, owner_id=owner, campaign_id=CAMPAIGN, title=None, started_mode="gm").id
            wrong_thread = conversations.create(unit, owner_id=owner, campaign_id=CAMPAIGN, title=None,
                                                started_mode="gm").id
            for stored_id, page in ((entry_id, 7), (second_id, 8)):
                timeline.append(unit, thread, {
                    "schema_version": 1, "entry_kind": "tool", "entry_id": stored_id,
                    "created_at": NOW, "brief": "Rules lookup", "invocation": {
                        "schema_version": 1, "invocation_id": f"inv_rules_attach_{page:06d}",
                        "tool_id": "rules", "status": "done", "created_at": NOW, "updated_at": NOW,
                        "attempt": 1, "cancel_requested": False, "error": None, "result": {
                            "tool_id": "rules", "result_kind": "card", "prose": "", "suggestions": [],
                            "card": {"card_kind": "rules", "rules": {"title": "Cover", "answer": "Use cover [2] [4].",
                                "citations": [{"n": n, "source": {"book": book, "page": page, "chapter": "Terrain",
                                    "section": "Cover", "entity": "Private entity", "snippet": "Private passage"}}
                                    for n in (2, 4)]}},
                        },
                    },
                }, NOW, owner_id=owner)
            storage = stores.documents.stored_bytes(unit, owner)

        body = BibliographyAttachRequest(
            schema_version=1, conversation_id=thread, entry_id=entry_id, base_write_revision=1,
        )

        def attach(request: BibliographyAttachRequest, who: int = owner) -> Document:
            return attach_bibliography(
                db, stores, (conversations, timeline), campaign_id=CAMPAIGN, document_id=document.document_id,
                owner_id=who, request=request, now=NOW,
            )

        for request, who in ((body.model_copy(update={"conversation_id": wrong_thread}), owner), (body, owner + 1)):
            with pytest.raises(HTTPException) as denied:
                attach(request, who)
            assert (denied.value.status_code, denied.value.detail) == (404, dict(NOT_FOUND_DETAIL))

        with monkeypatch.context() as capped:
            capped.setattr("config.WORKBENCH_DOCUMENT_BYTES_PER_ACCOUNT_MAX", storage)
            with pytest.raises(HTTPException) as full:
                attach(body)
            assert full.value.detail["code"] == "account_limit_reached"
        assert read_document(db, stores, campaign_id=CAMPAIGN,
                             document_id=document.document_id, owner_id=owner) == document
        attached = attach(body)
        assert attached.write_revision == 2 and attached.version.number == 1 and attached.data == document.data
        assert attached.bibliography is not None
        assert [item.n for item in attached.bibliography] == [2, 4]
        assert [item.book for item in attached.bibliography] == [book, book]
        assert "Private " not in attached.model_dump_json()
        assert attach(body) == attached

        changed = body.model_copy(update={"entry_id": second_id})
        with pytest.raises(HTTPException) as stale:
            attach(changed)
        assert stale.value.status_code == 409 and stale.value.detail["code"] == "conflict"
        assert read_document(db, stores, campaign_id=CAMPAIGN,
                             document_id=document.document_id, owner_id=owner) == attached
        seal_document(db, stores, campaign_id=CAMPAIGN, document_id=document.document_id, owner_id=owner, now=NOW)
        replaced = attach(changed.model_copy(update={"base_write_revision": 2}))
        assert replaced.version.number == 2 and replaced.bibliography[0].page == 8
        prior = read_snapshot(db, stores, campaign_id=CAMPAIGN, document_id=document.document_id,
                              owner_id=owner, number=1)
        assert prior.bibliography[0].page == 7

        with ThreadPoolExecutor(max_workers=1) as executor:
            with db.transaction() as holder:
                holder.lock(AdvisoryLock.ACCOUNT_STORAGE, str(owner))
                pending = executor.submit(attach, changed.model_copy(update={"base_write_revision": 3}))
                assert _waiting(dsn, 1), "attachment never reached the held storage lock"
                with db.transaction() as unit:
                    assert conversations.set_archived(unit, thread, owner_id=owner, archived=True)
            with pytest.raises(HTTPException) as archived:
                pending.result(timeout=PATIENCE)
        assert archived.value.status_code == 404
        assert read_document(db, stores, campaign_id=CAMPAIGN,
                             document_id=document.document_id, owner_id=owner) == replaced
    finally:
        db.close()


@pytest.mark.parametrize("archiving", ["campaign", "thread"])
def test_saved_image_replay_rechecks_parent_archived_while_waiting_for_storage(
    dsn: str, owner: int, archiving: str,
) -> None:
    db, stores = _database(dsn), _stores()
    conversations, timeline = PostgresConversationStore(), PostgresTimelineStore()
    assets = PostgresAssetStore(PostgresJobQueue(db))
    try:
        with db.transaction() as unit:
            thread = conversations.create(unit, owner_id=owner, campaign_id=CAMPAIGN, title=None, started_mode="gm").id
            image = assets.create(unit, CAMPAIGN, owner_id=owner, kind="image", media_type="image/png",
                                  size_bytes=120, alt="Castle map", now=NOW)
            assets.start_processing(unit, CAMPAIGN, image.id, owner_id=owner, now=NOW)
            assets.mark_ready(unit, CAMPAIGN, image.id, owner_id=owner, now=NOW,
                              measured=Measured("image/png", 120, width=10, height=12))
        card = attach_image(db, CAMPAIGN, image.id, owner, ImageAttachRequest.model_validate({
            "schema_version": 1, "conversation_id": thread, "use": "map",
        }), NOW)

        def promote() -> Document:
            return promote_entry(db, stores, (conversations, timeline), campaign_id=CAMPAIGN, conversation_id=thread,
                                 entry_id=card.entry_id, owner_id=owner, now=NOW, media_enabled=True)

        saved = promote()
        with db.transaction() as unit:
            assets.delete(unit, CAMPAIGN, image.id, owner_id=owner, now=NOW)
        assert promote() == saved

        with ThreadPoolExecutor(max_workers=1) as executor:
            with db.transaction() as holder:
                holder.lock(AdvisoryLock.ACCOUNT_STORAGE, str(owner))
                replay = executor.submit(promote)
                assert _waiting(dsn, 1), "the promotion never reached the held account storage lock"
                with db.transaction() as unit:
                    if archiving == "campaign":
                        assert stores.campaigns.set_archived(unit, CAMPAIGN, owner_id=owner, archived=True)
                    else:
                        assert conversations.set_archived(unit, thread, owner_id=owner, archived=True)
            with pytest.raises(HTTPException) as refused:
                replay.result(timeout=PATIENCE)
            assert (refused.value.status_code, refused.value.detail) == (404, dict(NOT_FOUND_DETAIL))
    finally:
        db.close()


@contextmanager
def _holding(dsn: str, statement: str, params: tuple[Any, ...]) -> Iterator[None]:
    """A third connection that runs `statement` and keeps its transaction open
    until the block ends, then commits."""
    took, release = threading.Event(), threading.Event()
    failure: list[BaseException] = []

    def hold() -> None:
        try:
            with connect(dsn, autocommit=False) as conn:
                conn.execute(statement, params)
                took.set()
                release.wait(PATIENCE)
                conn.commit()
        except BaseException as exc:  # noqa: BLE001 - reported to the test thread
            failure.append(exc)
            took.set()

    thread = threading.Thread(target=hold, daemon=True)
    thread.start()
    assert took.wait(PATIENCE), "the holder never took its lock"
    if failure:
        raise failure[0]
    try:
        yield
    finally:
        release.set()
        thread.join(PATIENCE)
    if failure:
        raise failure[0]


def _holding_the_document(dsn: str, document: str) -> Any:
    return _holding(dsn, "SELECT 1 FROM campaign.documents WHERE id = %s FOR NO KEY UPDATE", (document,))


def _racing(dsn: str, hold: Callable[[], Any], *works: Callable[[], object]) -> list[object]:
    """Start every `work` while `hold` is held, see them all waiting, release,
    and return what each produced — its answer, or the exception it raised."""
    produced: list[list[object]] = [[] for _ in works]
    threads: list[threading.Thread] = []

    def run(index: int, work: Callable[[], object]) -> None:
        try:
            produced[index].append(work())
        except BaseException as exc:  # noqa: BLE001 - the outcome under test
            produced[index].append(exc)

    with hold():
        for index, work in enumerate(works):
            thread = threading.Thread(target=run, args=(index, work), daemon=True)
            thread.start()
            threads.append(thread)
        assert _waiting(dsn, len(works)), "nobody was blocked, so this proves nothing"
    for thread in threads:
        thread.join(PATIENCE)
        assert not thread.is_alive(), "a transaction never finished"
    return [outcome[0] for outcome in produced]


def _count(dsn: str, sql: str, params: tuple[Any, ...] = ()) -> int:
    with connect(dsn) as conn:
        return int(conn.execute(sql, params).fetchone()[0])


# ── P-1, P-2, P-11: two autosaves of one document ───────────────────────────


def test_two_patches_of_different_keys_on_one_base_both_land(dsn: str, owner: int) -> None:
    db, stores = _database(dsn), _stores()
    made = _create(db, stores, owner)
    base = made.write_revision
    outcomes = _racing(
        dsn, lambda: _holding_the_document(dsn, made.document_id),
        lambda: _patch(db, stores, owner, made.document_id, base, {"voice": "low"}),
        lambda: _patch(db, stores, owner, made.document_id, base, {"tell": "hums"}),
    )
    assert all(isinstance(outcome, Document) for outcome in outcomes), outcomes
    final = max((o for o in outcomes if isinstance(o, Document)), key=lambda d: d.write_revision)
    assert final.write_revision == base + 2
    assert {k: final.data[k] for k in ("voice", "tell")} == {"voice": "low", "tell": "hums"}


def test_two_patches_of_one_key_on_one_base_have_one_winner_and_one_conflict(dsn: str, owner: int) -> None:
    db, stores = _database(dsn), _stores()
    made = _create(db, stores, owner)
    base = made.write_revision
    outcomes = _racing(
        dsn, lambda: _holding_the_document(dsn, made.document_id),
        lambda: _patch(db, stores, owner, made.document_id, base, {"voice": "low"}),
        lambda: _patch(db, stores, owner, made.document_id, base, {"voice": "high"}),
    )
    won = [o for o in outcomes if isinstance(o, Document)]
    lost = [o for o in outcomes if isinstance(o, HTTPException)]
    assert len(won) == 1 and len(lost) == 1, outcomes
    assert lost[0].status_code == 409
    assert lost[0].detail["conflict"] == {"write_revision": base + 1, "fields": ["voice"]}
    assert won[0].write_revision == base + 1
    with connect(dsn) as conn:
        stored = conn.execute("SELECT data->>'voice', write_revision FROM campaign.documents WHERE id = %s",
                              (made.document_id,)).fetchone()
    assert stored == (won[0].data["voice"], base + 1), "the loser wrote nothing"


def test_a_retried_autosave_in_flight_beside_its_original_is_a_no_op(dsn: str, owner: int) -> None:
    """CANVAS-10's retried autosave: the second of two identical patches reads
    under the row lock what the first committed, finds nothing to change, and
    answers the document — never a conflict with itself."""
    db, stores = _database(dsn), _stores()
    made = _create(db, stores, owner)
    base = made.write_revision
    outcomes = _racing(
        dsn, lambda: _holding_the_document(dsn, made.document_id),
        lambda: _patch(db, stores, owner, made.document_id, base, {"voice": "low"}),
        lambda: _patch(db, stores, owner, made.document_id, base, {"voice": "low"}),
    )
    assert all(isinstance(outcome, Document) for outcome in outcomes), outcomes
    assert {o.write_revision for o in outcomes if isinstance(o, Document)} == {base + 1}
    assert _count(dsn, "SELECT count(*) FROM campaign.document_versions WHERE document_id = %s",
                  (made.document_id,)) == 1


# ── P-3: content writes never wait for the campaign lock ────────────────────


def test_content_writes_commit_while_another_transaction_holds_the_campaign_lock(dsn: str, owner: int) -> None:
    db, stores = _database(dsn, QUICK), _stores()
    made = _create(db, stores, owner)
    later = NOW + timedelta(seconds=SEAL_IDLE_S)
    moved = _patch(db, stores, owner, made.document_id, made.write_revision, {"voice": "low"}, later)
    assert moved.version.number == 2
    with _holding(dsn, "SELECT 1 FROM campaign.authz_state WHERE campaign_id = %s FOR UPDATE", (CAMPAIGN,)):
        created = _create(db, stores, owner, {"name": "Rook"})
        patched = _patch(db, stores, owner, made.document_id, moved.write_revision, {"tell": "hums"}, later)
        restored = restore_document(db, stores, campaign_id=CAMPAIGN, document_id=made.document_id,
                                    owner_id=owner, version_number=1, now=later)
        sealed = seal_document(db, stores, campaign_id=CAMPAIGN, document_id=created.document_id, owner_id=owner,
                               now=later)
    assert patched.write_revision == moved.write_revision + 1
    assert restored.version.restored_from == 1 and sealed.version.sealed is True
    assert _count(dsn, "SELECT count(*) FROM campaign.documents") == 2


# ── P-4: one command id, two creates in flight ──────────────────────────────


def test_two_creates_with_one_command_id_make_one_document(dsn: str, owner: int) -> None:
    db, stores = _database(dsn), _stores()
    key = _command()
    outcomes = _racing(
        dsn, lambda: _holding(dsn, "SELECT 1 FROM campaign.campaigns WHERE id = %s FOR UPDATE", (CAMPAIGN,)),
        lambda: _create(db, stores, owner, {"name": "First"}, command_id=key),
        lambda: _create(db, stores, owner, {"name": "Second"}, command_id=key),
    )
    assert all(isinstance(outcome, Document) for outcome in outcomes), outcomes
    assert len({o.document_id for o in outcomes if isinstance(o, Document)}) == 1
    assert _count(dsn, "SELECT count(*) FROM campaign.documents WHERE created_command_id = %s", (key,)) == 1


# ── P-5: the twin's orders are PostgreSQL's ─────────────────────────────────

#: Ids whose code-point order differs from a case-insensitive one, so a
#: collation other than "C" would show.
_IDS = ["doc_" + body * 22 for body in ("B", "a", "A", "b", "Z", "c", "0", "_")]
#: Names that fold together: by case, and by NFKC (a ligature).
_NAMES = ["fire", "Fire", chr(0xFB01) + "re", "FIRE", "ember", "Ember", "ash", "Ash"]


def _pages(db: Any, stores: DocumentStores, owner: int, document: str) -> list[list[str]]:
    pages: list[list[str]] = []
    for sort in ("recent", "name"):
        cursor: str | None = None
        while True:
            query = LibraryQuery.model_validate({
                "schema_version": 1, "campaign_id": CAMPAIGN, "category": "npcs", "search": "", "sort": sort,
                "archived": False, "limit": 3, **({"cursor": cursor} if cursor else {})})
            page = query_library(db, stores, campaign_id=CAMPAIGN, owner_id=owner, query=query,
                                 after_id=None if cursor is None else decode_library_cursor(cursor))
            pages.append([item.document_id for item in page.items])
            cursor = page.next_cursor
            if cursor is None:
                break
    before: int | None = None
    while True:
        history = read_history(db, stores, campaign_id=CAMPAIGN, document_id=document, owner_id=owner,
                               before_number=before, limit=2)
        pages.append([str(item.number) for item in history.items])
        if history.next_cursor is None:
            return pages
        before = decode_history_cursor(history.next_cursor, document)


def _seeded(db: Any, stores: DocumentStores, owner: int) -> str:
    """Eight documents, the first four written at one moment (every Recent row
    of them ties), the rest a minute apart; the first grows five versions."""
    for index, name in enumerate(_NAMES):
        _create(db, stores, owner, {"name": name}, now=NOW + timedelta(minutes=max(0, index - 3)))
    first = _IDS[0]
    base = 1
    for step in range(1, 5):
        base = _patch(db, stores, owner, first, base, {"voice": f"take {step}"},
                      NOW + timedelta(hours=1, seconds=SEAL_IDLE_S * step)).write_revision
    return first


def test_the_twin_pages_the_library_and_history_exactly_as_postgresql_does(
    dsn: str, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    def minted() -> Callable[[str], str]:
        ids = iter(_IDS)
        return lambda prefix: CAMPAIGN if prefix == ident.CAMPAIGN else next(ids)

    monkeypatch.setattr(ident, "new_id", minted())
    postgres = _pages(_database(dsn), _stores(), owner, _seeded(_database(dsn), _stores(), owner))

    monkeypatch.setattr(ident, "new_id", minted())
    twin_db = InMemoryDatabase()
    twin = DocumentStores(InMemoryCampaignStore(twin_db), InMemoryDocumentStore(twin_db))
    with twin_db.transaction() as unit:
        assert twin.campaigns.create(unit, owner_id=owner, name="Nocturne", now=NOW).id == CAMPAIGN
    in_memory = _pages(twin_db, twin, owner, _seeded(twin_db, twin, owner))

    assert postgres == in_memory
    assert sorted(i for page in postgres[:3] for i in page) == sorted(_IDS), "the Recent walk saw every row once"


# ── Bead ssr (PR #173 review M-1): restoring a version this build refuses ────


def test_restoring_a_damaged_version_is_document_unsupported_and_writes_nothing(dsn: str, owner: int) -> None:
    """The chosen version fails the whole-document validation in the store:
    `409 document_unsupported`, and the transaction that held the row appends
    no version and changes neither the data nor the write revision."""
    db, stores = _database(dsn), _stores()
    made = _create(db, stores, owner)
    later = NOW + timedelta(seconds=SEAL_IDLE_S)
    moved = _patch(db, stores, owner, made.document_id, made.write_revision, {"voice": "low"}, later)
    assert moved.version.number == 2
    with connect(dsn) as conn:
        conn.execute(
            "UPDATE campaign.document_versions SET data = %s::jsonb WHERE document_id = %s AND number = 1",
            (json.dumps({"name": "Mira", "secret_ally": "x"}), made.document_id),
        )
    with pytest.raises(HTTPException) as refused:
        restore_document(db, stores, campaign_id=CAMPAIGN, document_id=made.document_id, owner_id=owner,
                         version_number=1, now=later + timedelta(seconds=1))
    assert refused.value.status_code == 409
    assert refused.value.detail["code"] == "document_unsupported"  # type: ignore[index]
    assert _count(dsn, "SELECT count(*) FROM campaign.document_versions WHERE document_id = %s",
                  (made.document_id,)) == 2
    with connect(dsn) as conn:
        stored = conn.execute("SELECT data, write_revision, updated_at FROM campaign.documents WHERE id = %s",
                              (made.document_id,)).fetchone()
    assert stored == ({"name": "Mira", "voice": "low"}, moved.write_revision, later)


# ── PR-B (bead 1kg.5.8): archive, unarchive and delete under the campaign lock ─
# RC-15 (the shared ADR, section 9.1): step one narrows and commits without the
# lock; step two, unable to have it in time, answers "not applied yet" — and the
# display is already stopped. Each race holds the lock on a third connection and
# asks the server, not a clock, whether step two is really waiting.


def _lifecycle_stores() -> LifecycleStores:
    return LifecycleStores(
        PostgresCampaignStore(), PostgresDocumentStore(), PostgresTableSessionStore(slot_clear=no_slots),
        PostgresAuditLog(), PostgresDocumentEditStore(),
    )


def _live_session(db: Database, owner: int) -> TableSession:
    """`TableSessionStore.start` through this one place (the brief's P-9)."""
    with db.transaction() as unit:
        return PostgresTableSessionStore(slot_clear=no_slots).start(
            unit, CAMPAIGN, owner_id=owner, expires_at=datetime.now(UTC) + timedelta(hours=12),
            command_id=_command(),
        )


def _holding_the_campaign(dsn: str) -> Any:
    return _holding(dsn, "SELECT 1 FROM campaign.authz_state WHERE campaign_id = %s FOR UPDATE", (CAMPAIGN,))


def _epoch(dsn: str, session: TableSession) -> int:
    return _count(dsn, "SELECT reveal_epoch FROM campaign.table_sessions WHERE id = %s", (session.id,))


def _revision(dsn: str) -> int:
    return _count(dsn, "SELECT authz_revision FROM campaign.authz_state WHERE campaign_id = %s", (CAMPAIGN,))


def _archived(db: Any, document: str) -> None:
    """Archived, as another tab's archive left it."""
    with db.transaction() as unit:
        assert PostgresDocumentStore().set_archived(unit, CAMPAIGN, document, archived=True, now=NOW)


def _not_applied(work: Callable[[], object]) -> None:
    with pytest.raises(HTTPException) as refused:
        work()
    assert refused.value.status_code == 503
    assert refused.value.detail == {  # type: ignore[comparison-overlap]
        "code": "backend_unavailable", "message": NOT_APPLIED_MESSAGE, "retryable": True}


def test_archive_under_a_held_lock_has_stopped_the_display_and_is_not_applied_yet(dsn: str, owner: int) -> None:
    """P-6. The retry archives, advances once and writes exactly one row."""
    db, stores = _database(dsn, QUICK), _lifecycle_stores()
    document = _create(db, _stores(), owner).document_id
    session = _live_session(db, owner)
    with _holding_the_campaign(dsn):
        _not_applied(lambda: archive_document(db, stores, campaign_id=CAMPAIGN, document_id=document,
                                              owner_id=owner, now=NOW))
        assert _count(dsn, "SELECT count(*) FROM campaign.documents WHERE archived_at IS NULL") == 1
        assert _epoch(dsn, session) == session.reveal_epoch + 1, "step one committed"
        assert _revision(dsn) == 0
    archive_document(db, stores, campaign_id=CAMPAIGN, document_id=document, owner_id=owner, now=NOW)
    assert _count(dsn, "SELECT count(*) FROM campaign.documents WHERE archived_at IS NOT NULL") == 1
    assert _revision(dsn) == 1
    assert _count(dsn, "SELECT count(*) FROM audit.events WHERE action = 'document.archived'") == 1


def test_delete_under_a_held_lock_has_stopped_the_display_and_deleted_nothing_yet(dsn: str, owner: int) -> None:
    """P-7. After the 503 the document and its versions are all there; the retry
    deletes them, and the ledger's rows survive them."""
    db, stores = _database(dsn, QUICK), _lifecycle_stores()
    made = _create(db, _stores(), owner)
    _patch(db, _stores(), owner, made.document_id, made.write_revision, {"voice": "low"},
           NOW + timedelta(seconds=SEAL_IDLE_S))
    archive_document(db, stores, campaign_id=CAMPAIGN, document_id=made.document_id, owner_id=owner, now=NOW)
    session = _live_session(db, owner)
    versions = "SELECT count(*) FROM campaign.document_versions WHERE document_id = %s"
    with _holding_the_campaign(dsn):
        _not_applied(lambda: delete_document(db, stores, campaign_id=CAMPAIGN, document_id=made.document_id,
                                             owner_id=owner, now=NOW))
        assert _epoch(dsn, session) == session.reveal_epoch + 1, "step one committed"
        assert _count(dsn, "SELECT count(*) FROM campaign.documents") == 1
        assert _count(dsn, versions, (made.document_id,)) == 2
    delete_document(db, stores, campaign_id=CAMPAIGN, document_id=made.document_id, owner_id=owner, now=NOW)
    assert _count(dsn, "SELECT count(*) FROM campaign.documents") == 0
    assert _count(dsn, versions, (made.document_id,)) == 0
    assert _count(dsn, "SELECT count(*) FROM audit.events WHERE object_ref = %s", (made.document_id,)) == 2


def test_unarchive_under_a_held_lock_is_briefly_unavailable_and_changes_nothing(dsn: str, owner: int) -> None:
    """P-8. A locked widening that cannot have the lock answers the generic,
    retryable 503; the document stays archived and nothing advances."""
    db, stores = _database(dsn, QUICK), _lifecycle_stores()
    document = _create(db, _stores(), owner).document_id
    _archived(db, document)
    with _holding_the_campaign(dsn), pytest.raises(HTTPException) as refused:
        guarded(lambda: unarchive_document(db, stores, campaign_id=CAMPAIGN, document_id=document,
                                           owner_id=owner, now=NOW))
    assert refused.value.status_code == 503
    assert refused.value.detail == {  # type: ignore[comparison-overlap]
        "code": "backend_unavailable", "message": UNAVAILABLE_MESSAGE, "retryable": True}
    assert _count(dsn, "SELECT count(*) FROM campaign.documents WHERE archived_at IS NOT NULL") == 1
    assert (_revision(dsn), _count(dsn, "SELECT count(*) FROM audit.events")) == (0, 0)


def test_step_two_narrows_a_session_started_after_step_one(dsn: str, owner: int) -> None:
    """P-9: the scan is made again under the lock, so a table that went live
    between the two steps is narrowed too."""
    db, stores = _database(dsn), _lifecycle_stores()
    document = _create(db, _stores(), owner).document_id
    archive_step_one(db, stores, campaign_id=CAMPAIGN, document_id=document, owner_id=owner)
    session = _live_session(db, owner)
    archive_step_two(db, stores, campaign_id=CAMPAIGN, document_id=document, owner_id=owner, now=NOW)
    assert _epoch(dsn, session) == session.reveal_epoch + 1
    other = _create(db, _stores(), owner, {"name": "Rook"}).document_id
    _archived(db, other)
    delete_step_one(db, stores, campaign_id=CAMPAIGN, document_id=other, owner_id=owner)
    assert _epoch(dsn, session) == session.reveal_epoch + 2
    delete_step_two(db, stores, campaign_id=CAMPAIGN, document_id=other, owner_id=owner, now=NOW)
    assert _epoch(dsn, session) == session.reveal_epoch + 3


def test_a_delete_cascades_the_history_and_leaves_the_ledger(dsn: str, owner: int) -> None:
    """P-10: the versions go by the foreign key's cascade; the audit rows that
    name the document stay, the delete's carrying the revision it advanced to;
    the history and a version's content are then the one 404."""
    db, stores = _database(dsn), _lifecycle_stores()
    made = _create(db, _stores(), owner)
    base = made.write_revision
    for step in range(1, 4):
        base = _patch(db, _stores(), owner, made.document_id, base, {"voice": f"take {step}"},
                      NOW + timedelta(seconds=SEAL_IDLE_S * step)).write_revision
    archive_document(db, stores, campaign_id=CAMPAIGN, document_id=made.document_id, owner_id=owner, now=NOW)
    assert _count(dsn, "SELECT count(*) FROM campaign.document_versions WHERE document_id = %s",
                  (made.document_id,)) == 4
    delete_document(db, stores, campaign_id=CAMPAIGN, document_id=made.document_id, owner_id=owner, now=NOW)
    assert _count(dsn, "SELECT count(*) FROM campaign.document_versions WHERE document_id = %s",
                  (made.document_id,)) == 0
    with connect(dsn) as conn:
        rows = conn.execute(
            "SELECT action, object_kind, object_ref, actor_ref, authz_revision, detail FROM audit.events "
            "WHERE campaign_id_tombstone = %s ORDER BY id", (CAMPAIGN,)).fetchall()
    assert rows == [
        ("document.archived", "document", made.document_id, str(owner), 1, {"document_id": made.document_id}),
        ("document.deleted", "document", made.document_id, str(owner), 2, {"document_id": made.document_id}),
    ]
    assert _revision(dsn) == 2
    for read in (
        lambda: read_history(db, _stores(), campaign_id=CAMPAIGN, document_id=made.document_id, owner_id=owner,
                             before_number=None, limit=20),
        lambda: read_snapshot(db, _stores(), campaign_id=CAMPAIGN, document_id=made.document_id, owner_id=owner,
                              number=1),
    ):
        with pytest.raises(HTTPException) as missing:
            read()
        assert missing.value.status_code == 404


# ── A-18 and A-21 for R9 to R11, against PostgreSQL (review pr180-l H-1) ────
# The twin's matrices (`service/tests/test_documents_api.py`) run again over the
# real stores. Ownership is in the statement, so a request for what is not the
# caller's locks nothing, narrows nothing and answers the one 404.

SECOND = "cmp_" + "e" * 22
THEIRS = "cmp_" + "f" * 22
CANARY = "Zq7Canary"


def _stranger(dsn: str, owner: int) -> int:
    """Another GM, who owns `THEIRS`; and `SECOND`, the owner's other campaign."""
    with connect(dsn) as conn:
        other = int(conn.execute(
            "INSERT INTO auth.users (email, password_hash) VALUES ('b@example.com', 'x') RETURNING id"
        ).fetchone()[0])
        conn.execute("INSERT INTO campaign.campaigns (id, owner_id, name) VALUES (%s, %s, 'Second'), "
                     "(%s, %s, 'Theirs')", (SECOND, owner, THEIRS, other))
    return other


def test_player_copy_uses_the_current_owner_and_the_approved_postgres_version(
    dsn: str, monkeypatch: pytest.MonkeyPatch, canary_world: CanaryWorld, request: pytest.FixtureRequest,
) -> None:
    """T-1 and T-2 at the signed route, with durable editions and disclosure slots."""
    world = _pg_world(dsn, fill=True)
    request.addfinalizer(world.db.close)
    player = world.players[0]
    with connect(dsn) as conn:
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id IN (%s, %s)", (world.owner, world.other_owner))
    mine, theirs = _campaign(world), _campaign(world, owner=world.other_owner)
    session = _session(world, mine)
    seat = _seat(world, mine, "confirmed", player)
    hidden_title = canary_world.mint("private title", surface=Surface.TITLE)
    hidden_identity = canary_world.mint("private identity", surface=Surface.FIELD)
    shown_voice = canary_world.mint("published voice", surface=Surface.FIELD)
    current_voice = canary_world.mint("current voice", surface=Surface.FIELD)
    with world.db.transaction() as unit:
        doc = world.documents.create(
            unit, mine, doc_type=DocumentTypeId.NPC, type_version=1, author=Author.GM,
            data={"name": hidden_title.value, "voice": shown_voice.value, "true_identity": hidden_identity.value},
        ).id
        foreign_doc = world.documents.create(
            unit, theirs, doc_type=DocumentTypeId.NPC, type_version=1, author=Author.GM,
            data={"name": "The other GM's NPC"},
        ).id
        world.documents.seal(unit, mine, doc)

    secret = "signed-player-copy-test-key-local-only"
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    monkeypatch.delitem(appmod.app.dependency_overrides, appmod.require_session, raising=False)
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod.get_auth_store, lambda: PostgresAuthStore(db=world.db))
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod.get_timeline_database, lambda: world.db)
    gm_cookie, other_cookie, player_cookie = [
        f"{config.SESSION_COOKIE_NAME}={encode_session(SessionData(account, role), secret)}"
        for account, role in ((world.owner, "dm"), (world.other_owner, "dm"), (player, "player"))
    ]
    missing = ident.new_id(ident.DOCUMENT)
    current = {"kind": "current", "mask": ["voice"]}
    table = {"kind": "table"}
    with closing(TestClient(appmod.app, base_url="https://testserver")) as client:
        def copy(campaign: str, document: str, source: dict[str, Any], cookie: str = gm_cookie) -> httpx.Response:
            return client.post(
                f"/campaigns/{campaign}/documents/{document}/player-copy",
                json={"schema_version": 1, "source": source},
                headers={"cookie": cookie, "origin": "https://testserver"},
            )

        private = _write(world, mine, session.id, doc, _parts(seat), mask=("name",))
        assert copy(mine, doc, {**table, "disclosure_id": private.disclosure.id}).status_code == 409
        pinned = _write(world, mine, session.id, doc, TableTarget(), mask=("voice",))
        patch = client.patch(
            f"/campaigns/{mine}/documents/{doc}",
            json={"schema_version": 1, "type": "npc", "type_version": 1,
                  "base_write_revision": 1, "fields": {"voice": current_voice.value}},
            headers={"cookie": gm_cookie, "origin": "https://testserver"},
        )
        assert patch.status_code == 200, patch.text
        assert patch.json()["version"]["number"] == 2

        exact_table = {**table, "disclosure_id": pinned.disclosure.id}
        stale_table = {**table, "disclosure_id": private.disclosure.id}
        exact_current = {**current, "expected_version": 2}
        stale_version = {**current, "expected_version": 1}
        private_mask = {**current, "mask": ["true_identity"]}
        for source, owner_status in ((stale_table, 409), (stale_version, 409), (private_mask, 422)):
            assert copy(mine, doc, source).status_code == owner_status

        for source in (exact_table, stale_table, exact_current, stale_version, private_mask):
            absent = copy(mine, missing, source)
            assert (absent.status_code, absent.json()) == (404, {"detail": dict(NOT_FOUND_DETAIL)})
            for campaign, document, cookie in (
                (mine, doc, other_cookie), (theirs, doc, other_cookie),
                (theirs, foreign_doc, gm_cookie), (mine, foreign_doc, gm_cookie),
            ):
                refused = copy(campaign, document, source, cookie)
                assert (refused.status_code, refused.content) == (absent.status_code, absent.content)
                assert sorted(refused.headers.multi_items()) == sorted(absent.headers.multi_items())

        for source in (current, table):
            denied = copy(mine, doc, source, player_cookie)
            assert (denied.status_code, denied.json()) == (403, {"detail": dict(FORBIDDEN_ROLE_DETAIL)})

        published = copy(mine, doc, exact_table)
        assert published.status_code == 200, published.text
        assert published.json()["version_number"] == 1
        assert published.json()["markdown"] == f"# NPC Dossier\n\n## Voice\n\n{shown_voice.value}\n"
        assert published.json()["filename"].startswith("nocturne-npc-dossier-players-")
        _clear(world, session.id, DocumentCopies(doc, EndReason.GM_STOP))
        assert copy(mine, doc, exact_table).status_code == 409
        with world.db.transaction() as unit:
            assert not world.documents.get(unit, mine, doc).version.is_sealed
            assert not world.documents.get(unit, theirs, foreign_doc).version.is_sealed

        saved = copy(mine, doc, exact_current)
        assert saved.status_code == 200, saved.text
        assert saved.json()["version_number"] == 2
        assert saved.json()["markdown"] == f"# NPC Dossier\n\n## Voice\n\n{current_voice.value}\n"
        for artifact in (published, saved):
            payload = (artifact.text + str(artifact.headers.multi_items())).casefold()
            assert hidden_title.token not in payload
            assert hidden_identity.token not in payload
        with world.db.transaction() as unit:
            assert world.documents.get(unit, mine, doc).version.is_sealed


def _lifecycle_calls(db: Database, stores: LifecycleStores, campaign: str, document: str,
                     caller: int) -> list[Callable[[], object]]:
    """R9 to R11 as their routes run them, for one caller."""
    return [
        lambda: archive_document(db, stores, campaign_id=campaign, document_id=document, owner_id=caller, now=NOW),
        lambda: guarded(lambda: unarchive_document(db, stores, campaign_id=campaign, document_id=document,
                                                   owner_id=caller, now=NOW)),
        lambda: delete_document(db, stores, campaign_id=campaign, document_id=document, owner_id=caller, now=NOW),
    ]


def test_every_lifecycle_composition_answers_whatever_is_not_the_callers_the_one_404(dsn: str, owner: int) -> None:
    """A-18 (T-2) for R9 to R11. Each case is tried with the document as it
    is, not archived (what provokes the owner's `409 document_not_archived`),
    and then archived. Every answer is the one 404, and nothing is archived,
    deleted, narrowed, advanced or recorded."""
    db, stores = _database(dsn), _lifecycle_stores()
    document = _create(db, _stores(), owner).document_id
    stranger = _stranger(dsn, owner)
    session = _live_session(db, owner)
    cases = [
        (CAMPAIGN, document, stranger),
        (THEIRS, document, stranger),
        (SECOND, document, owner),
        (CAMPAIGN, "doc_" + "z" * 22, owner),
        ("cmp_" + "z" * 22, document, owner),
    ]
    for archived in (False, True):
        for campaign, target, caller in cases:
            for route, call in zip(("archive", "unarchive", "delete"),
                                   _lifecycle_calls(db, stores, campaign, target, caller), strict=True):
                with pytest.raises(HTTPException) as refused:
                    call()
                assert (refused.value.status_code, refused.value.detail, refused.value.headers) == (
                    404, dict(NOT_FOUND_DETAIL), None), (archived, route, campaign, target, caller)
        if not archived:
            _archived(db, document)
    assert _count(dsn, "SELECT count(*) FROM campaign.documents WHERE id = %s AND archived_at IS NOT NULL",
                  (document,)) == 1
    assert _count(dsn, "SELECT count(*) FROM campaign.document_versions WHERE document_id = %s", (document,)) == 1
    assert _epoch(dsn, session) == session.reveal_epoch, "no refused step one narrowed the owner's table"
    assert _count(dsn, "SELECT coalesce(sum(authz_revision), 0) FROM campaign.authz_state") == 0
    assert _count(dsn, "SELECT count(*) FROM audit.events") == 0


def test_no_private_text_reaches_a_lifecycle_refusal_a_log_line_or_an_audit_row(
    dsn: str, owner: int, caplog: pytest.LogCaptureFixture
) -> None:
    """A-21 for R9 to R11. The documents carry canaries. The 409, a stranger's
    404s, the lock timeouts' 503s, and a server error whose own message quotes
    the row: none answers, chains or logs a canary, and no ledger row holds one."""
    caplog.set_level(logging.DEBUG)
    db, stores = _database(dsn, QUICK), _lifecycle_stores()
    stranger = _stranger(dsn, owner)
    private = {"name": CANARY, "voice": CANARY, "notes": CANARY}
    kept = _create(db, _stores(), owner, private).document_id
    other = _create(db, _stores(), owner, private).document_id
    refusals: list[HTTPException] = []

    def refused(call: Callable[[], object]) -> int:
        with pytest.raises(HTTPException) as caught:
            call()
        refusals.append(caught.value)
        return caught.value.status_code

    assert refused(lambda: delete_document(db, stores, campaign_id=CAMPAIGN, document_id=kept, owner_id=owner,
                                           now=NOW)) == 409
    assert [refused(call) for call in _lifecycle_calls(db, stores, CAMPAIGN, kept, stranger)] == [404] * 3
    with _holding_the_campaign(dsn):
        assert refused(_lifecycle_calls(db, stores, CAMPAIGN, kept, owner)[0]) == 503
    archive_document(db, stores, campaign_id=CAMPAIGN, document_id=kept, owner_id=owner, now=NOW)
    with _holding_the_campaign(dsn):
        assert [refused(call) for call in _lifecycle_calls(db, stores, CAMPAIGN, kept, owner)[1:]] == [503] * 2

    with connect(dsn) as conn:
        conn.execute("CREATE FUNCTION public.quote_the_row() RETURNS trigger LANGUAGE plpgsql AS "
                     "$$ BEGIN RAISE EXCEPTION 'refused %', OLD.data::text; END $$")
        conn.execute("CREATE TRIGGER quote_the_row BEFORE UPDATE OR DELETE ON campaign.documents "
                     "FOR EACH ROW EXECUTE FUNCTION public.quote_the_row()")
        with pytest.raises(psycopg.errors.RaiseException) as quoted:
            conn.execute("UPDATE campaign.documents SET data = data WHERE id = %s", (other,))
    assert CANARY in str(quoted.value), "the server's own message quotes the row"
    assert refused(_lifecycle_calls(db, stores, CAMPAIGN, other, owner)[0]) == 503
    assert [refused(call) for call in _lifecycle_calls(db, stores, CAMPAIGN, kept, owner)[1:]] == [503] * 2
    with connect(dsn) as conn:
        conn.execute("DROP TRIGGER quote_the_row ON campaign.documents")
    delete_document(db, stores, campaign_id=CAMPAIGN, document_id=kept, owner_id=owner, now=NOW)

    for refusal in refusals:
        assert CANARY.lower() not in (str(refusal) + json.dumps(refusal.detail)).lower()
        assert (refusal.__cause__, refusal.__context__) == (None, None), "no driver error is chained"
    assert CANARY.lower() not in caplog.text.lower()
    assert all(CANARY.lower() not in record.getMessage().lower() for record in caplog.records)
    lines = [r.getMessage() for r in caplog.records if r.name == "service.document_lifecycle_api"]
    assert any("LockNotAvailable, 55P03" in line for line in lines), lines
    assert sum("RaiseException, P0001" in line for line in lines) == 3, lines
    with connect(dsn) as conn:
        rows = [text for (text,) in conn.execute("SELECT to_jsonb(e)::text FROM audit.events e ORDER BY id")]
    assert len(rows) == 2 and all(CANARY.lower() not in row.lower() for row in rows), rows
    assert _count(dsn, "SELECT count(*) FROM campaign.documents WHERE id = %s AND archived_at IS NULL",
                  (other,)) == 1


@pytest.mark.parametrize("document_type", list(DocumentTypeId))
def test_every_signed_player_copy_keeps_unselected_fields_out_of_the_artifact(
    leak_capture: LeakCapture, canary_world: CanaryWorld, dsn: str,
    monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest, document_type: DocumentTypeId,
) -> None:
    """T-1 and EXPORT-9 through both installed player-copy paths."""
    field, title = {
        DocumentTypeId.NPC: ("voice", "NPC Dossier"),
        DocumentTypeId.STATBLOCK: ("actions", "Stat Block"),
        DocumentTypeId.HANDOUT: ("body", "Player Handout"),
        DocumentTypeId.SESSION_NOTES: ("loose_threads", "Session Notes"),
        DocumentTypeId.QUEST_LOG: ("open_threads", "Quest Log"),
        DocumentTypeId.CHARACTER_SHEET: ("features", "Character Sheet"),
        DocumentTypeId.LORE: ("summary", "Lore Entry"),
        DocumentTypeId.ENCOUNTER: ("terrain", "Encounter"),
    }[document_type]
    private = canary_world.document(document_type)
    chosen = private.field(field)
    table_qualifier = private.field("qualifier")
    assert chosen and table_qualifier and private.field("name")
    world = _pg_world(dsn, fill=True)
    request.addfinalizer(world.db.close)
    with connect(dsn) as conn:
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id IN (%s, %s)", (world.owner, world.other_owner))
    campaign = _campaign(world)
    session = _session(world, campaign)
    data = dict(private.data)
    portrait = data.get("portrait")
    with world.db.transaction() as unit:
        if isinstance(portrait, dict):
            assets = PostgresAssetStore(PostgresJobQueue(world.db))
            at = datetime.now(UTC)
            image = assets.create(
                unit, campaign, owner_id=world.owner, kind="image",
                media_type="image/png", size_bytes=120, now=at, alt=portrait["alt"],
            )
            assets.start_processing(unit, campaign, image.id, owner_id=world.owner, now=at)
            assets.mark_ready(
                unit, campaign, image.id, owner_id=world.owner,
                measured=Measured("image/png", 120, width=10, height=12), now=at,
            )
            data["portrait"] = {**portrait, "asset_id": image.id}
        document = world.documents.create(
            unit, campaign, doc_type=document_type, type_version=private.type_version, author=Author.GM, data=data,
        ).id

    secret = "signed-export-mask-canary-key-local-only"
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    monkeypatch.delitem(appmod.app.dependency_overrides, appmod.require_session, raising=False)
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod.get_auth_store, lambda: PostgresAuthStore(db=world.db))
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod.get_timeline_database, lambda: world.db)
    missing = ident.new_id(ident.DOCUMENT)
    visible: dict[str, CanarySet] = {}

    with closing(TestClient(appmod.app, base_url="https://testserver")) as client:
        def copy(document_id: str, account: int, source: dict[str, Any]) -> httpx.Response:
            signed = encode_session(SessionData(account, "dm"), secret)
            return client.post(
                f"/campaigns/{campaign}/documents/{document_id}/player-copy",
                json={"schema_version": 1, "source": source},
                headers={"cookie": f"{config.SESSION_COOKIE_NAME}={signed}", "origin": "https://testserver"},
            )

        def check(label: str, source: dict[str, Any], allowed: CanarySet) -> None:
            exported = copy(document, world.owner, source)
            leak_capture.http(label, exported, audience=Audience.PLAYER)
            assert exported.status_code == 200
            artifact = exported.json()
            assert artifact["source"] == source["kind"] and artifact["type"] == document_type.value
            assert artifact["version_number"] == 1
            assert artifact["markdown"].startswith(f"# {title}\n")
            assert all(token in artifact["markdown"] for token in allowed.tokens)
            assert artifact["filename"].startswith(f"nocturne-{title.lower().replace(' ', '-')}-players-")
            assert artifact["filename"].endswith(".md")
            assert all(token not in artifact["filename"] for token in allowed.tokens)
            raw = exported.content + repr(exported.headers.multi_items()).encode()
            ids = (campaign, session.id, document, source.get("disclosure_id", missing))
            assert all(identifier.encode() not in raw for identifier in ids)
            if isinstance(portrait, dict):
                assert data["portrait"]["asset_id"].encode() not in raw
            for header in exported.headers.values():
                assert all(token not in header.lower() for token in allowed.tokens)
            visible[label] = allowed
            absent = copy(missing, world.other_owner, source)
            denied = copy(document, world.other_owner, source)
            assert (absent.status_code, absent.json()) == (404, {"detail": dict(NOT_FOUND_DETAIL)})
            assert (denied.status_code, denied.content) == (absent.status_code, absent.content)
            assert sorted(denied.headers.multi_items()) == sorted(absent.headers.multi_items())
            leak_capture.http(f"{label}-denied", denied, audience=Audience.PLAYER)

        check("current", {"kind": "current", "expected_version": 1, "mask": [field]}, chosen)
        disclosed = _write(world, campaign, session.id, document, TableTarget(), mask=("qualifier",))
        check("table", {"kind": "table", "disclosure_id": disclosed.disclosure.id}, table_qualifier)
        leak_capture.assert_clean(visible=visible, must_see=visible)


def test_signed_document_history_and_lifecycle_keep_foreign_and_missing_targets_indistinguishable(
    dsn: str, owner: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-2 and SEC-40 on mounted routes with existing drafts and snapshots."""
    from unittest.mock import Mock

    from service import document_lifecycle_api, documents_api, ratelimit
    from service.document_wire import encode_history_cursor
    from service.hashing import hash_password
    from service.workbench_api import REAUTH_FAILED_DETAIL

    other = _stranger(dsn, owner)
    owners = (owner, other)
    passwords = {account: f"fixture-password-for-{account}" for account in owners}
    with connect(dsn) as conn:
        for account in owners:
            conn.execute("UPDATE auth.users SET role = 'dm', password_hash = %s WHERE id = %s",
                         (hash_password(passwords[account]), account))
    for limiter, maximum in (
        ("account_limiter", config.AUTH_RATE_LIMIT_PER_ACCOUNT),
        ("source_limiter", config.AUTH_RATE_LIMIT_PER_SOURCE),
    ):
        fresh = ratelimit.SlidingWindowLimiter(maximum, config.AUTH_RATE_LIMIT_WINDOW_S)
        monkeypatch.setattr(ratelimit, limiter, fresh)

    secret, origin = "signed-document-lifecycle-local-only", "https://testserver"
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    monkeypatch.delitem(appmod.app.dependency_overrides, appmod.require_session, raising=False)
    campaigns = {owner: CAMPAIGN, other: THEIRS}
    earlier = {account: f"Private sealed voice {account}" for account in owners}
    current = {account: f"Private current voice {account}" for account in owners}
    absent_document = ident.new_id(ident.DOCUMENT)
    absent_campaign = ident.new_id(ident.CAMPAIGN)
    schema = {"schema_version": 1}
    wrong = "incorrect-fixture-password"

    def state() -> tuple[Any, ...]:
        with connect(dsn) as conn:
            return (
                conn.execute("SELECT to_jsonb(d)::text FROM campaign.documents d ORDER BY d.id").fetchall(),
                conn.execute(
                    "SELECT to_jsonb(v)::text FROM campaign.document_versions v ORDER BY v.document_id, v.number",
                ).fetchall(),
                conn.execute(
                    "SELECT to_jsonb(a)::text FROM campaign.authz_state a ORDER BY a.campaign_id",
                ).fetchall(),
                conn.execute("SELECT to_jsonb(e)::text FROM audit.events e ORDER BY e.id").fetchall(),
            )

    def root(campaign_id: str, document_id: str) -> str:
        return f"/campaigns/{campaign_id}/documents/{document_id}"

    def compare(denied: httpx.Response, absent: httpx.Response, *, confirmed: bool = True) -> None:
        expected = (404, NOT_FOUND_DETAIL) if confirmed else (403, REAUTH_FAILED_DETAIL)
        assert (absent.status_code, absent.json()) == (expected[0], {"detail": dict(expected[1])})
        assert (denied.status_code, denied.content) == (absent.status_code, absent.content)
        assert sorted(denied.headers.multi_items()) == sorted(absent.headers.multi_items())
        assert denied.headers["Cache-Control"] == "no-store"
        for value in (*earlier.values(), *current.values(), *passwords.values(), wrong):
            assert value not in denied.text

    with closing(_database(dsn)) as db, closing(TestClient(appmod.app, base_url=origin)) as client:
        for dependency, substitute in {
            appmod.get_auth_store: lambda: PostgresAuthStore(db=db),
            appmod.get_timeline_database: lambda: db,
            documents_api.get_clock: lambda: NOW,
            document_lifecycle_api.get_clock: lambda: NOW,
        }.items():
            monkeypatch.setitem(appmod.app.dependency_overrides, dependency, substitute)

        def send(
            account: int, method: str, path: str, body: dict[str, Any] | None = None,
            params: dict[str, Any] | None = None,
        ) -> httpx.Response:
            signed = encode_session(SessionData(account, "dm"), secret)
            return client.request(method, path, json=body, params=params, headers={
                "Cookie": f"{config.SESSION_COOKIE_NAME}={signed}", "Origin": origin,
            })

        execute = psycopg.Cursor.execute

        def with_statements(
            account: int, method: str, path: str, body: dict[str, Any] | None,
            params: dict[str, Any] | None,
        ) -> tuple[httpx.Response, list[tuple[int, str]]]:
            connections: dict[object, int] = {}
            statements: list[tuple[int, str]] = []

            def record(cursor: psycopg.Cursor[Any], query: Any, *args: Any, **kwargs: Any) -> Any:
                # Keep each statement template and its connection's ordinal. Never keep bind parameters.
                connection = connections.setdefault(cursor.connection, len(connections))
                statements.append((connection, str(query)))
                return execute(cursor, query, *args, **kwargs)

            with monkeypatch.context() as probe:
                probe.setattr(psycopg.Cursor, "execute", record)
                response = send(account, method, path, body, params)
            return response, statements

        def compare_work(
            caller: int, method: str, foreign_path: str, missing_path: str, body: dict[str, Any] | None = None,
            *, foreign_params: dict[str, Any] | None = None, missing_params: dict[str, Any] | None = None,
        ) -> None:
            denied, denied_work = with_statements(caller, method, foreign_path, body, foreign_params)
            absent, absent_work = with_statements(caller, method, missing_path, body, missing_params)
            assert any("campaign." in query for _, query in denied_work), method
            assert denied_work == absent_work, (method, foreign_path, missing_path)
            compare(denied, absent)

        documents: dict[int, str] = {}
        for account in owners:
            campaign_id = campaigns[account]
            created = send(account, "POST", f"/campaigns/{campaign_id}/documents", {
                **schema, "command_id": _command(), "campaign_id": campaign_id, "type": "npc",
                "type_version": 1, "data": {"name": "Mira", "voice": earlier[account]},
            })
            assert created.status_code == 201
            row = Document.model_validate_json(created.content)
            documents[account] = row.document_id
            path = root(campaign_id, row.document_id)
            sealed = send(account, "POST", path + "/seal", schema)
            assert sealed.status_code == 200
            written = send(account, "PATCH", path, {
                **schema, "type": "npc", "type_version": 1, "base_write_revision": sealed.json()["write_revision"],
                "fields": {"voice": current[account]},
            })
            assert written.status_code == 200

        paths = {account: root(campaigns[account], documents[account]) for account in owners}
        assert send(other, "POST", paths[other] + "/archive", schema).status_code == 204
        receipts: dict[int, tuple[bytes, ...]] = {}
        for account, path in paths.items():
            draft = send(account, "GET", path)
            snapshot = send(account, "GET", path + "/versions/1")
            versions = send(account, "GET", path + "/versions")
            assert draft.status_code == snapshot.status_code == versions.status_code == 200
            assert draft.json()["data"]["voice"] == current[account]
            assert snapshot.json()["data"]["voice"] == earlier[account]
            assert versions.json()["items"]
            receipts[account] = (draft.content, snapshot.content, versions.content)
        before = state()
        assert before[-1], "the archive wrote a real audit row"
        destructive = {"type": "npc", "type_version": 1, "base_write_revision": 1, "fields": {"voice": "Changed"}}

        for caller, target in zip(owners, reversed(owners), strict=True):
            candidate_paths = (
                ((campaigns[target], documents[target]), (absent_campaign, documents[target])),
                ((campaigns[caller], documents[target]), (campaigns[caller], absent_document)),
            )
            confirmed = {**schema, "password": passwords[caller]}
            for (foreign_campaign, foreign_document), (missing_campaign, missing_document) in candidate_paths:
                denied_path = root(foreign_campaign, foreign_document)
                missing_path = root(missing_campaign, missing_document)
                for method, suffix, body in (
                    ("GET", "", None), ("GET", "/versions", None), ("GET", "/versions/1", None),
                    ("PATCH", "", {**schema, **destructive}),
                    ("POST", "/restore", {**schema, "version_number": 1}), ("POST", "/seal", schema),
                    ("POST", "/archive", schema), ("POST", "/unarchive", schema), ("POST", "/delete", confirmed),
                ):
                    compare_work(caller, method, denied_path + suffix, missing_path + suffix, body)
                # A history cursor contains its document ID. Compare equally valid cursors for the two paths.
                compare_work(
                    caller, "GET", denied_path + "/versions", missing_path + "/versions",
                    foreign_params={
                        "limit": 1, "cursor": encode_history_cursor(foreign_document, 2),
                    },
                    missing_params={
                        "limit": 1, "cursor": encode_history_cursor(missing_document, 2),
                    },
                )

            wrong_confirmation = {**schema, "password": wrong}
            missing_delete = root(campaigns[caller], absent_document) + "/delete"
            document_transaction = Mock(wraps=db.transaction)
            with monkeypatch.context() as probe:
                probe.setattr(db, "transaction", document_transaction)
                missing_wrong = send(caller, "POST", missing_delete, wrong_confirmation)
                for path in (paths[caller], paths[target]):
                    compare(send(caller, "POST", path + "/delete", wrong_confirmation), missing_wrong, confirmed=False)
            document_transaction.assert_not_called()

        active = send(owner, "POST", paths[owner] + "/delete", {**schema, "password": passwords[owner]})
        assert active.status_code == 409
        assert active.json()["detail"]["code"] == "document_not_archived"
        for account, path in paths.items():
            observed = tuple(send(account, "GET", path + suffix).content for suffix in ("", "/versions/1", "/versions"))
            assert observed == receipts[account]
        assert state() == before


def test_signed_document_library_search_and_create_stay_inside_the_campaign(
    dsn: str, owner: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """T-2 across mounted document collection searches, continuation and Create."""
    from service import documents_api, ratelimit
    from service.document_wire import encode_library_cursor

    other = _stranger(dsn, owner)
    campaigns = {owner: CAMPAIGN, other: THEIRS}
    with connect(dsn) as conn:
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id = ANY(%s)", (list(campaigns),))

    origin, secret = "https://testserver", "local-signed-document-library-test-only"
    absent_campaign = ident.new_id(ident.CAMPAIGN)
    absent_cursor = encode_library_cursor(ident.new_id(ident.DOCUMENT))
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    monkeypatch.setattr(ratelimit, "workbench_write_limiter", ratelimit.SlidingWindowLimiter(
        config.WORKBENCH_WRITE_RATE_LIMIT_PER_ACCOUNT, config.WORKBENCH_WRITE_RATE_LIMIT_WINDOW_S,
    ))
    monkeypatch.delitem(appmod.app.dependency_overrides, appmod.require_session, raising=False)

    def state() -> dict[str, list[tuple[str]]]:
        with connect(dsn) as conn:
            return {
                table: conn.execute(f"SELECT to_jsonb(r)::text AS payload FROM {table} r ORDER BY payload").fetchall()
                for table in (
                    "campaign.documents", "campaign.document_versions", "campaign.authz_state",
                    "audit.events", "app.jobs",
                )
            }

    def same_response(foreign: httpx.Response, absent: httpx.Response) -> None:
        assert (foreign.status_code, foreign.content) == (absent.status_code, absent.content)
        assert sorted(foreign.headers.multi_items()) == sorted(absent.headers.multi_items())
        assert foreign.headers["cache-control"] == "no-store"

    def query(campaign: str, **fields: Any) -> dict[str, Any]:
        return {
            "schema_version": 1, "campaign_id": campaign, "category": "npcs", "archived": False,
            "sort": "name", "search": "Sentinel", "limit": 1,
        } | fields

    with closing(_database(dsn)) as db, closing(TestClient(appmod.app, base_url=origin)) as client:
        for dependency, substitute in {
            appmod.get_auth_store: lambda: PostgresAuthStore(db=db),
            appmod.get_timeline_database: lambda: db,
            documents_api.get_clock: lambda: NOW,
        }.items():
            monkeypatch.setitem(appmod.app.dependency_overrides, dependency, substitute)

        def send(account: int, campaign: str, route: str, body: dict[str, Any]) -> httpx.Response:
            signed = encode_session(SessionData(account, "dm"), secret)
            return client.post(f"/campaigns/{campaign}/{route}", json=body, headers={
                "Cookie": f"{config.SESSION_COOKIE_NAME}={signed}", "Origin": origin,
            })

        created, creates, cursors = {}, {}, {}
        for account, campaign in campaigns.items():
            created[account] = []
            for index in range(2):
                body = {
                    "schema_version": 1, "campaign_id": campaign, "type": "npc", "type_version": 1,
                    "command_id": f"cmd-library-create-{index:04d}",
                    "data": {"name": f"Sentinel {account}-{index}", "voice": f"Private voice {account}"},
                }
                result = send(account, campaign, "documents", body)
                assert result.status_code == 201
                made = Document.model_validate_json(result.content)
                assert made.campaign_id == campaign and made.data == body["data"]
                created[account].append(result.json())
                creates[account] = body

            first = send(account, campaign, "library", query(campaign))
            assert first.status_code == 200
            first_page = first.json()
            assert [item["document_id"] for item in first_page["items"]] == [created[account][0]["document_id"]]
            cursors[account] = first_page["next_cursor"]
            assert cursors[account] == encode_library_cursor(created[account][0]["document_id"])
            continuation = send(account, campaign, "library", query(campaign, cursor=cursors[account]))
            assert continuation.status_code == 200
            assert [item["title"] for item in continuation.json()["items"]] == [f"Sentinel {account}-1"]
            last_cursor = continuation.json()["next_cursor"]
            assert last_cursor == encode_library_cursor(created[account][1]["document_id"])
            tail = send(account, campaign, "library", query(campaign, cursor=last_cursor))
            assert tail.status_code == 200 and tail.json()["items"] == [] and tail.json()["next_cursor"] is None

        before = state()
        assert len(before["campaign.documents"]) == len(before["campaign.document_versions"]) == 4
        monkeypatch.setattr(config, "WORKBENCH_DOCUMENT_BYTES_PER_ACCOUNT_MAX", 0)
        for caller, target in ((owner, other), (other, owner)):
            own, foreign = campaigns[caller], campaigns[target]
            search = {"search": f"Sentinel {target}", "cursor": cursors[target]}
            nonexistent = send(caller, absent_campaign, "library", query(absent_campaign, **search))
            assert (nonexistent.status_code, nonexistent.json()) == (404, {"detail": dict(NOT_FOUND_DETAIL)})
            same_response(send(caller, foreign, "library", query(foreign, **search)), nonexistent)
            out_of_scope = send(caller, own, "library", query(own, cursor=absent_cursor))
            assert out_of_scope.status_code == 422 and out_of_scope.json()["detail"]["field"] == "cursor"
            same_response(send(caller, own, "library", query(own, cursor=cursors[target])), out_of_scope)
            matching_peer = send(caller, own, "library", query(own, search=f"Sentinel {target}"))
            no_match = send(caller, own, "library", query(own, search="An uncatalogued sentinel"))
            assert no_match.status_code == 200 and no_match.json()["items"] == []
            same_response(matching_peer, no_match)

            known = creates[target]
            absent_create = send(caller, absent_campaign, "documents", {**known, "campaign_id": absent_campaign})
            assert (absent_create.status_code, absent_create.json()) == (404, {"detail": dict(NOT_FOUND_DETAIL)})
            same_response(send(caller, foreign, "documents", known), absent_create)
            replay = send(caller, own, "documents", creates[caller])
            assert replay.status_code == 201 and replay.json() == created[caller][1]
            new = send(caller, own, "documents", {
                **creates[caller], "command_id": "cmd-library-create-quota", "data": {"name": "Fresh document"},
            })
            assert new.status_code == 409 and new.json()["detail"]["code"] == "account_limit_reached"

        assert state() == before
