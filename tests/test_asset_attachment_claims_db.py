"""An older service revision's durable writes claim temporary media in PostgreSQL itself."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from uuid import uuid4

import psycopg
import pytest
from _pg import connect, needs_db, throwaway_database
from fastapi.exceptions import RequestValidationError
from psycopg.types.json import Jsonb
from test_asset_db import _someone_waits_on_a_lock
from test_documents_api_db import CAMPAIGN, NOW, _command, _create, _database, _patch, _stores

from service import campaign_identity as ident
from service import migrations
from service.asset_attachment_intents import AttachmentIntents
from service.asset_store import Measured, PostgresAssetStore, new_object_key, new_tmp_key
from service.campaign_store import pg
from service.image_attachments import attach_image
from service.jobs import PostgresJobQueue
from service.timeline_store import new_entry_id
from service.workbench_contracts import ImageAttachRequest

pytestmark = needs_db


@pytest.fixture
def world() -> Iterator:
    with throwaway_database("attachmentclaims") as dsn:
        migrations.migrate(dsn)
        with connect(dsn) as conn:
            owner = _owner(conn, CAMPAIGN)
        db = _database(dsn)
        try:
            yield dsn, db, owner, PostgresAssetStore(PostgresJobQueue(db))
        finally:
            db.close()


def _owner(conn, campaign):
    owner = conn.execute("INSERT INTO auth.users(email,password_hash) VALUES(%s,'x') RETURNING id",
                         (f"{uuid4()}@example.org",)).fetchone()[0]
    conn.execute("INSERT INTO campaign.campaigns(id,owner_id,name) VALUES(%s,%s,'Campaign')", (campaign, owner))
    return owner


def _ready(world, *, kind="image"):
    _, db, owner, assets = world
    media = "image/png" if kind == "image" else "audio/mpeg"
    measured = Measured(media, 48, width=4, height=3) if kind == "image" else Measured(media, 48, duration_ms=600)
    with db.transaction() as unit:
        asset = assets.create(unit, CAMPAIGN, owner_id=owner, kind=kind, media_type=media, size_bytes=48,
                              alt="Portrait" if kind == "image" else None, temporary_attachment=True, now=NOW)
        assets.start_processing(unit, CAMPAIGN, asset.id, owner_id=owner, now=NOW)
        assets.mark_ready(unit, CAMPAIGN, asset.id, owner_id=owner, measured=measured, now=NOW)
    return asset.id


def _ref(asset):
    return {"asset_id": asset, "media_type": "image", "alt": "Portrait"}


def _marker(conn, asset):
    return conn.execute("SELECT settled_at FROM campaign.asset_attachment_intents WHERE asset_id=%s",
                        (asset,)).fetchone()


def _thread(conn, owner, campaign=CAMPAIGN):
    thread = str(uuid4())
    conn.execute("INSERT INTO chat.conversations(conversation_id,user_id,campaign_id,started_mode) "
                 "VALUES(%s,%s,%s,'gm')", (thread, owner, campaign))
    return thread


def _entry(conn, thread, kind, payload):
    entry = new_entry_id()
    conn.execute("INSERT INTO chat.timeline_entries(entry_id,conversation_id,entry_kind,schema_version,created_at,"
                 "payload) VALUES(%s,%s,%s,1,%s,%s)", (entry, thread, kind, NOW, Jsonb(payload)))
    return entry


def _cue(conn, campaign, owner, asset):
    conn.execute("INSERT INTO campaign.audio_cues(id,campaign_id,asset_id,created_by,command_id,title,kind,"
                 "created_at,updated_at) VALUES(%s,%s,%s,%s,%s,'Bell','one_shot',now(),now())",
                 (ident.new_id(ident.CUE), campaign, asset, owner, _command()))


@pytest.mark.parametrize("state", ["ready", "failed"])
def test_upgrade_does_not_adopt_existing_assets_and_old_bytes_writer_arms_only_tracked_uploads(state):
    def processing(conn):
        asset = ident.new_id(ident.ASSET)
        conn.execute("INSERT INTO campaign.assets(id,campaign_id,kind,state,declared_media_type,"
                     "declared_size_bytes,alt,object_key,tmp_key) VALUES(%s,%s,'image','processing',"
                     "'image/png',48,'Upload description',%s,%s)",
                     (asset, CAMPAIGN, new_object_key(), new_tmp_key()))
        return asset

    def settle(conn, asset):
        if state == "ready":
            conn.execute("UPDATE campaign.assets SET state='ready',media_type='image/png',size_bytes=48,width=4,"
                         "height=3,state_changed_at=%s WHERE id=%s", (NOW, asset))
        else:
            conn.execute("UPDATE campaign.assets SET state='failed',failure='unreadable',state_changed_at=%s "
                         "WHERE id=%s", (NOW, asset))

    with throwaway_database("intentupgrade") as dsn:
        migrations.migrate(dsn, packaged=[m for m in migrations.discover() if m.version < 35])
        with connect(dsn) as conn:
            _owner(conn, CAMPAIGN)
            legacy = processing(conn)
            settle(conn, legacy)
        migrations.migrate(dsn)
        with connect(dsn) as conn:
            assert _marker(conn, legacy) is None
            asset = processing(conn)
            conn.execute("INSERT INTO campaign.asset_attachment_intents(asset_id) VALUES(%s)", (asset,))
            assert _marker(conn, asset) == (None,)
            settle(conn, asset)
            assert _marker(conn, asset) == (NOW,)
            conn.execute("UPDATE campaign.assets SET state=state,updated_at=now() WHERE id=%s", (asset,))
            assert _marker(conn, asset) == (NOW,)
            conn.execute("UPDATE campaign.assets SET state='deleted',alt=NULL,failure=NULL,media_type=NULL,"
                         "size_bytes=NULL,width=NULL,height=NULL WHERE id=%s", (asset,))
            assert _marker(conn, asset) is None
            assert conn.execute("SELECT state,alt,failure FROM campaign.assets WHERE id=%s",
                                (legacy,)).fetchone() == (state, "Upload description",
                                                          "unreadable" if state == "failed" else None)


def test_document_save_and_its_history_remain_claimed_after_removal_or_archive(world):
    dsn, db, owner, assets = world
    first, second, historical = (_ready(world) for _ in range(3))
    doc = _create(db, _stores(), owner, {"name": "The gate", "portrait": _ref(first)})
    changed = _patch(db, _stores(), owner, doc.document_id, doc.write_revision, {"portrait": _ref(second)},
                     now=NOW + timedelta(hours=1))
    _patch(db, _stores(), owner, doc.document_id, changed.write_revision, {"portrait": None},
           now=NOW + timedelta(hours=2))
    with connect(dsn) as conn:
        # A restored/imported sealed version and its live reveal both use this same FK target.
        conn.execute("INSERT INTO campaign.document_versions(document_id,number,author,summary,changed_fields,data,"
                     "created_at,updated_at,sealed_at) VALUES(%s,9,'gm','','[]',%s,now(),now(),now())",
                     (doc.document_id, Jsonb({"name": "An earlier gate", "portrait": _ref(historical)})))
        session, disclosure = ident.new_id(ident.TABLE_SESSION), ident.new_id(ident.DISCLOSURE)
        conn.execute("INSERT INTO campaign.table_sessions(id,campaign_id,gm_user_id,state,expires_at) "
                     "VALUES(%s,%s,%s,'live',now()+interval '1 hour')", (session, CAMPAIGN, owner))
        conn.execute("INSERT INTO campaign.reveal_disclosures(id,campaign_id,session_id,document_id,version_number,"
                     "mask,audience_kind,command_id,created_at) VALUES(%s,%s,%s,%s,9,'{name}','table',%s,now())",
                     (disclosure, CAMPAIGN, session, doc.document_id, _command()))
        conn.execute("INSERT INTO campaign.reveal_slots(id,campaign_id,session_id,audience_kind,disclosure_id,"
                     "updated_at) VALUES(%s,%s,%s,'table',%s,now())",
                     (ident.new_id(ident.REVEAL_SLOT), CAMPAIGN, session, disclosure))
        assert all(_marker(conn, aid) is None for aid in (first, second, historical))
    with db.transaction() as unit:
        for aid in (first, second, historical):
            assert assets.discard_attachment(unit, CAMPAIGN, aid, owner_id=owner, now=NOW) is None
        # A GM's explicit delete of retained bytes remains available.
        assert assets.delete(unit, CAMPAIGN, first, owner_id=owner, now=NOW)
    with connect(dsn) as conn:
        assert conn.execute("SELECT a.state FROM campaign.reveal_slots s "
                            "JOIN campaign.reveal_disclosures r ON r.id=s.disclosure_id "
                            "JOIN campaign.document_versions v ON (v.document_id,v.number)="
                            "(r.document_id,r.version_number) "
                            "JOIN campaign.assets a ON a.id=v.data #>> '{portrait,asset_id}' WHERE s.session_id=%s",
                            (session,)).fetchone() == ("ready",)
        assert conn.execute("SELECT data #>> '{portrait,asset_id}' FROM campaign.document_versions "
                            "WHERE document_id=%s AND number=1", (doc.document_id,)).fetchone() == (first,)
        conn.execute("DELETE FROM campaign.reveal_slots WHERE disclosure_id=%s", (disclosure,))
        conn.execute("UPDATE campaign.reveal_disclosures SET ended_at=now(),ended_reason='document_archived' "
                     "WHERE id=%s", (disclosure,))
        conn.execute("UPDATE campaign.documents SET archived_at=now() WHERE id=%s", (doc.document_id,))
        assert _marker(conn, historical) is None


def test_typed_sources_claim_only_their_own_asset_and_ignore_other_payload_text(world):
    dsn, db, owner, _ = world
    attached, lane, invocation, unrelated = (_ready(world) for _ in range(4))
    sound = _ready(world, kind="audio")
    with connect(dsn) as conn:
        thread = _thread(conn, owner)
        other = ident.new_id(ident.CAMPAIGN)
        foreign_owner = _owner(conn, other)
        foreign_thread = _thread(conn, foreign_owner, other)
        _entry(conn, foreign_thread, "attached_image", {"asset_id": unrelated, "use": "map"})
        _entry(conn, thread, "chat", {"content": unrelated, "asset_id": unrelated})
        _entry(conn, thread, "tool", {"invocation": {"status": "done", "result": {
            "result_kind": "card", "asset": _ref(unrelated)}}})
        assert _marker(conn, unrelated) == (NOW,)
        command = ImageAttachRequest(schema_version=1, conversation_id=thread, use="map")
        answer = attach_image(db, CAMPAIGN, attached, owner, command, NOW)
        assert attach_image(db, CAMPAIGN, attached, owner, command, NOW) == answer
        result = {"result_kind": "media", "tool_id": "map", "asset": _ref(lane), "prose": "", "suggestions": []}
        eid = _entry(conn, thread, "tool", {"invocation": {"status": "working", "result": None}})
        conn.execute("UPDATE chat.timeline_entries SET payload=%s WHERE entry_id=%s",
                     (Jsonb({"invocation": {"status": "done", "result": result}}), eid))
        conn.execute("INSERT INTO campaign.tool_invocations(owner_id,campaign_id,invocation_id,conversation_id,"
                     "entry_id,tool_id,brief,status,attempt,attempt_deadline,cancel_requested,result,schema_version,"
                     "created_at,updated_at) VALUES(%s,%s,%s,%s,%s,'map','','done',1,now(),false,%s,1,now(),now())",
                     (owner, CAMPAIGN, uuid4().hex, thread, eid, Jsonb({**result, "asset": _ref(invocation)})))
        _cue(conn, CAMPAIGN, owner, sound)
        conn.execute("UPDATE campaign.audio_cues SET archived=TRUE WHERE asset_id=%s", (sound,))
        assert all(_marker(conn, asset) is None for asset in (attached, lane, invocation, sound))
        assert _marker(conn, unrelated) == (NOW,)


@pytest.mark.parametrize("roll_back", [False, True])
def test_old_writer_claim_serializes_with_cleanup_and_rolls_back_with_its_reference(world, roll_back):
    dsn, db, owner, assets = world
    asset = _ready(world)
    with connect(dsn) as conn:
        thread = _thread(conn, owner)

    def discard():
        with db.transaction() as unit:
            return assets.discard_attachment(unit, CAMPAIGN, asset, owner_id=owner, now=NOW)

    with ThreadPoolExecutor(max_workers=1) as pool, connect(dsn, autocommit=False) as writer:
        _entry(writer, thread, "attached_image", {"asset_id": asset, "use": "portrait"})
        pending = pool.submit(discard)
        try:
            assert _someone_waits_on_a_lock(dsn)
        finally:
            if roll_back:
                writer.rollback()
            else:
                writer.commit()
        job = pending.result(timeout=8)
    assert (job is not None) == roll_back
    with connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM chat.timeline_entries WHERE conversation_id=%s",
                            (thread,)).fetchone() == (int(not roll_back),)
        assert conn.execute("SELECT state FROM campaign.assets WHERE id=%s", (asset,)).fetchone() == (
            "deleted" if roll_back else "ready",)


@pytest.mark.parametrize("writer", ["document", "lane", "foreign_cue"])
def test_cleanup_winner_refuses_delayed_writers_without_leaving_a_durable_reference(world, writer):
    dsn, db, owner, assets = world
    asset = _ready(world, kind="audio" if writer == "foreign_cue" else "image")
    with connect(dsn) as conn:
        thread = _thread(conn, owner)
        other = ident.new_id(ident.CAMPAIGN)
        foreign = _owner(conn, other)

    def save():
        if writer == "document":
            return _create(db, _stores(), owner, {"name": "The gate", "portrait": _ref(asset)})
        with connect(dsn) as conn:
            if writer == "foreign_cue":
                _cue(conn, other, foreign, asset)
            else:
                _entry(conn, thread, "tool", {"invocation": {"status": "done", "result": {
                    "result_kind": "media", "asset": _ref(asset)}}})

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.transaction() as unit:
            assert assets.discard_attachment(unit, CAMPAIGN, asset, owner_id=owner, now=NOW)
            pending = pool.submit(save)
            assert _someone_waits_on_a_lock(dsn)
        if writer == "document":
            with pytest.raises(RequestValidationError):
                pending.result(timeout=8)
        else:
            with pytest.raises(psycopg.DatabaseError) as error:
                pending.result(timeout=8)
            assert error.value.sqlstate == "GGA01"
    with db.transaction() as unit:
        assert not AttachmentIntents().lookup(unit, asset)
        for table in ("campaign.documents", "chat.timeline_entries", "campaign.audio_cues"):
            assert pg(unit).conn.execute(f"SELECT count(*) FROM {table}").fetchone() == (0,)


def test_older_foreign_cue_wins_race_without_losing_it_or_starving_the_next_orphan(world):
    dsn, db, owner, assets = world
    sound, orphan = _ready(world, kind="audio"), _ready(world)
    with connect(dsn) as conn:
        other = ident.new_id(ident.CAMPAIGN)
        foreign = _owner(conn, other)
        conn.execute("UPDATE campaign.asset_attachment_intents SET settled_at=%s WHERE asset_id=%s",
                     (NOW - timedelta(days=1), sound))

    def discard():
        with db.transaction() as unit:
            return assets.discard_attachment(unit, CAMPAIGN, sound, owner_id=owner, now=NOW)

    with ThreadPoolExecutor(max_workers=1) as pool, connect(dsn, autocommit=False) as old_writer:
        _cue(old_writer, other, foreign, sound)
        pending = pool.submit(discard)
        try:
            assert _someone_waits_on_a_lock(dsn)
        finally:
            old_writer.commit()
        assert pending.result(timeout=8) is None
    with db.transaction() as unit:
        intents = AttachmentIntents()
        assert intents.lookup(unit, sound) is None
        assert intents.expired_ids(unit, now=NOW + timedelta(days=2), limit=1) == [orphan]
        assert pg(unit).conn.execute("SELECT campaign_id FROM campaign.audio_cues WHERE asset_id=%s",
                                     (sound,)).fetchone() == (other,)


@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "SERIALIZABLE"])
def test_prior_snapshot_cannot_schedule_purge_across_a_new_cross_campaign_cue(world, isolation):
    dsn, db, owner, assets = world
    asset = _ready(world, kind="audio")
    with connect(dsn) as setup:
        other = ident.new_id(ident.CAMPAIGN)
        foreign = _owner(setup, other)
    # Pin a maintenance reader before another connection adds the old-style FK.
    # The production DB factory chooses READ COMMITTED, where a fresh SELECT
    # suffices. An old snapshot must instead retry the locked marker read.
    with pytest.raises(psycopg.errors.SerializationFailure), db.transaction() as stale:
        pg(stale).conn.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}")
        assert AttachmentIntents().lookup(stale, asset) is not None
        with connect(dsn) as other_writer:
            _cue(other_writer, other, foreign, asset)
        assets.discard_attachment(stale, CAMPAIGN, asset, owner_id=owner, now=NOW)
    with db.transaction() as fresh:
        assert assets.discard_attachment(fresh, CAMPAIGN, asset, owner_id=owner, now=NOW) is None
        state = pg(fresh).conn.execute("SELECT state FROM campaign.assets WHERE id=%s", (asset,)).fetchone()
        assert state == ("ready",)


@pytest.mark.parametrize("isolation", ["REPEATABLE READ", "SERIALIZABLE"])
def test_snapshot_of_pending_image_cannot_commit_a_late_document_after_cleanup(world, isolation):
    dsn, db, owner, assets = world
    asset = _ready(world)
    document = _create(db, _stores(), owner, {"name": "The gate"})
    with pytest.raises(psycopg.errors.SerializationFailure), connect(dsn, autocommit=False) as writer:
        writer.execute(f"SET TRANSACTION ISOLATION LEVEL {isolation}")
        assert _marker(writer, asset) == (NOW,)
        with db.transaction() as cleanup:
            assert assets.discard_attachment(cleanup, CAMPAIGN, asset, owner_id=owner, now=NOW)
        writer.execute("UPDATE campaign.documents SET data=%s WHERE id=%s",
                       (Jsonb({"name": "The gate", "portrait": _ref(asset)}), document.document_id))
    with connect(dsn) as conn:
        assert conn.execute("SELECT data FROM campaign.documents WHERE id=%s",
                            (document.document_id,)).fetchone() == ({"name": "The gate"},)


def test_ordinary_transcript_and_text_document_writes_do_not_even_read_the_intent_table(world):
    dsn, db, owner, _ = world
    doc = _create(db, _stores(), owner, {"name": "The gate"})
    with connect(dsn) as setup:
        thread = _thread(setup, owner)
    with connect(dsn, autocommit=False) as maintainer, connect(dsn, autocommit=False) as writer:
        maintainer.execute("LOCK campaign.asset_attachment_intents IN ACCESS EXCLUSIVE MODE")
        writer.execute("SET LOCAL lock_timeout='500ms'")
        writer.execute("INSERT INTO chat.timeline_entries(entry_id,conversation_id,entry_kind,schema_version,"
                       "created_at,payload) SELECT 'ent_' || lpad(n::text,22,'0'),%s,'chat',1,now(),'{}' "
                       "FROM generate_series(1,100) n", (thread,))
        writer.execute("UPDATE campaign.documents SET data=data || jsonb_build_object('name','North gate') "
                       "WHERE id=%s", (doc.document_id,))
        assert writer.execute("SELECT count(*) FROM chat.timeline_entries WHERE conversation_id=%s",
                              (thread,)).fetchone() == (100,)
