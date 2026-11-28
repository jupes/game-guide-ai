"""Owned campaign erasure, revocation and competing writes against disposable PostgreSQL."""

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from _pg import connect, needs_db, throwaway_database
from test_documents_api_db import _waiting
from test_reveal_db import _campaign, _command, _confirm, _document, _pg_world, _serve, _session
from test_reveal_db import dsn as dsn
from test_table_presence_db import _page

from service import asset_jobs, campaign_identity, cue_playback, cues_api, migrations
from service.asset_store import Measured, PostgresAssetStore
from service.campaign_deletion import CampaignDeletionBusy, CampaignDeletionConflict, delete_campaign
from service.campaign_store import MissingParent, pg
from service.conversation_store import PostgresConversationStore, new_conversation_id
from service.history import ConversationUnavailable, PostgresMessageStore
from service.jobs import JobRunner, PostgresJobQueue
from service.media_objects import InMemoryObjectStore
from service.workbench_contracts import CueCreateRequest, CuePlayRequest

pytestmark = needs_db


@pytest.fixture
def work(dsn):
    world = _pg_world(dsn, fill=True)
    yield _serve(world)
    world.db.close()


def _delete(work, campaign, owner=None):
    return delete_campaign(work.w.db, campaign_id=campaign, owner_id=owner or work.w.owner,
                           sessions=work.lifecycle, queue=work.jobs, now=datetime.now(UTC))


def _asset(w, campaign, owner):
    with w.db.transaction() as unit:
        return PostgresAssetStore(PostgresJobQueue(w.db)).create(
            unit, campaign, owner_id=owner, kind="audio", media_type="audio/mpeg", size_bytes=123,
        )


def test_aggregate_isolated_outbox_and_same_owner_receipt(work, dsn):
    w = work.w
    mine, other = _campaign(w), _campaign(w, owner=w.other_owner)
    doc, canary_doc = _document(w, mine), _document(w, other)
    session = _session(w, mine)
    _confirm(work, mine, session.id, doc)
    asset = _asset(w, mine, w.owner)
    prior = _asset(w, mine, w.owner)
    untouched = _asset(w, other, w.other_owner)
    assets = PostgresAssetStore(PostgresJobQueue(w.db))
    with w.db.transaction() as unit:
        chat = PostgresConversationStore().create(
            unit, owner_id=w.owner, campaign_id=mine, title=None, started_mode="gm")
        prior_job = assets.delete(unit, mine, prior.id, owner_id=w.owner)
    objects = InMemoryObjectStore()
    for key in (asset.object_key, asset.tmp_key, asset.object_key + "/derived", prior.tmp_key, untouched.object_key):
        objects.put_stream(key, [b"x"], max_bytes=1)

    with pytest.raises(MissingParent):
        _delete(work, mine, w.other_owner)
    with pytest.raises(MissingParent):
        _delete(work, campaign_identity.new_id(campaign_identity.CAMPAIGN))
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: _delete(work, mine), range(2)))
    assert _delete(work, mine) == ()
    with pytest.raises(MissingParent):
        _delete(work, mine, w.other_owner)
    with connect(dsn) as conn:
        assert conn.execute("SELECT id FROM campaign.campaigns").fetchall() == [(other,)]
        assert conn.execute("SELECT id FROM campaign.documents").fetchall() == [(canary_doc,)]
        assert conn.execute("SELECT id FROM campaign.assets").fetchall() == [(untouched.id,)]
        assert not conn.execute("SELECT 1 FROM chat.conversations WHERE conversation_id=%s", (chat.id,)).fetchall()
        assert not conn.execute("SELECT 1 FROM campaign.reveal_disclosures").fetchall()
        assert not conn.execute("SELECT 1 FROM campaign.table_sessions").fetchall()
        assert conn.execute("SELECT actor_ref, object_ref, detail FROM audit.events WHERE action='campaign.deleted'"
                            ).fetchall() == [(str(w.owner), mine, {})]
        deleted = conn.execute("SELECT id, payload FROM app.jobs WHERE kind='asset.delete'").fetchall()
        assert {p["asset_id"] for _, p in deleted} == {asset.id, prior.id}
        assert len(deleted) == 2
        new_job, = [job for job, p in deleted if p["asset_id"] == asset.id]
        assert sum(result.count(new_job) for result in results) == 1
    assert objects.stat_object(asset.object_key) is not None
    queue = PostgresJobQueue(w.db)
    runner = JobRunner(queue)
    asset_jobs.register_jobs(runner, db=w.db, queue=queue, objects=objects)
    for job in (prior_job, new_job):
        runner.run_job(job)
    assert all(objects.stat_object(key) is None for key in
               (asset.object_key, asset.tmp_key, asset.object_key + "/derived", prior.tmp_key))
    assert objects.stat_object(untouched.object_key) is not None


def test_phase_one_is_prompt_and_replacements_stay_ended_on_cascade_rollback(work, dsn, monkeypatch):
    w = work.w
    campaign = _campaign(w)
    initial = _session(w, campaign)
    doc = _document(w, campaign)
    _confirm(work, campaign, initial.id, doc)
    now = datetime.now(UTC)
    asset = _asset(w, campaign, w.owner)
    assets = PostgresAssetStore(PostgresJobQueue(w.db))
    with w.db.transaction() as unit:
        assets.start_processing(unit, campaign, asset.id, owner_id=w.owner, now=now)
        assets.mark_ready(unit, campaign, asset.id, owner_id=w.owner, now=now,
                          measured=Measured("audio/mpeg", 123, duration_ms=2000))
        cue = cues_api.create(pg(unit), campaign, w.owner, CueCreateRequest.model_validate({
            "schema_version": 1, "campaign_id": campaign, "command_id": _command(), "asset_id": asset.id,
            "title": "private", "kind": "ambience",
        }))
        grant, _ = w.sessions.mint_screen(unit, campaign, initial.id, owner_id=w.owner, now=now)
    _page((w, campaign, initial), None, grant.id, now)
    with w.db.transaction() as unit:
        cue_playback.play(pg(unit), campaign, initial.id, w.owner, CuePlayRequest(
            schema_version=1, command_id=_command(), cue_id=cue.cue_id, audio_epoch=0, loop=True), now)
    original = PostgresAssetStore.delete_campaign_assets

    def fail_after_enqueue(self, *args, **kwargs):
        assert original(self, *args, **kwargs)
        raise RuntimeError("simulated failure before database commit")

    monkeypatch.setattr(PostgresAssetStore, "delete_campaign_assets", fail_after_enqueue)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with w.db.transaction() as holder:
            holder.lock_campaign(campaign, shared=False)
            with connect(dsn) as conn:
                before = conn.execute("SELECT reveal_epoch, audio_epoch FROM campaign.table_sessions WHERE id=%s",
                                      (initial.id,)).fetchone()
            pending = pool.submit(_delete, work, campaign)
            assert _waiting(dsn, 1)
            with connect(dsn) as conn:
                assert conn.execute("SELECT state,reveal_epoch,audio_epoch FROM campaign.table_sessions WHERE id=%s",
                                    (initial.id,)).fetchone() == ("ended", before[0] + 1, before[1] + 1)
                assert conn.execute("SELECT revoked_at IS NOT NULL FROM campaign.table_credentials WHERE id=%s",
                                    (grant.id,)).fetchone() == (True,)
                assert not conn.execute("SELECT 1 FROM campaign.audio_slots WHERE handle IS NOT NULL").fetchall()
                assert conn.execute("SELECT 1 FROM campaign.reveal_slots WHERE disclosure_id IS NOT NULL"
                                    ).fetchone() is None
                assert not conn.execute("SELECT 1 FROM campaign.audio_presence").fetchall()
            replacement = w.sessions.start(holder, campaign, owner_id=w.owner, expires_at=now + timedelta(hours=1),
                                           command_id=_command(), now=now)
        with pytest.raises(RuntimeError, match="simulated failure"):
            pending.result(timeout=8)
    with connect(dsn) as conn:
        assert conn.execute("SELECT state FROM campaign.table_sessions WHERE id=%s", (replacement.id,)).fetchone() == (
            "ended",)
        assert conn.execute("SELECT id FROM campaign.audio_cues").fetchall() == [(cue.cue_id,)]
        assert conn.execute("SELECT id FROM campaign.documents").fetchall() == [(doc,)]
        assert not conn.execute("SELECT 1 FROM audit.events WHERE action='campaign.deleted'").fetchall()
        assert not conn.execute("SELECT 1 FROM app.jobs WHERE kind='asset.delete'").fetchall()
    monkeypatch.setattr(PostgresAssetStore, "delete_campaign_assets", original)
    assert _delete(work, campaign)


def test_new_asset_waits_for_parent_and_cannot_escape_the_cleanup(work, dsn, monkeypatch):
    w = work.w
    campaign = _campaign(w)
    held, resume = threading.Event(), threading.Event()
    original = PostgresAssetStore.delete_campaign_assets

    def pause_before_asset_delete(self, *args, **kwargs):
        held.set()
        assert resume.wait(8)
        return original(self, *args, **kwargs)

    monkeypatch.setattr(PostgresAssetStore, "delete_campaign_assets", pause_before_asset_delete)
    with ThreadPoolExecutor(max_workers=2) as pool:
        deleting = pool.submit(_delete, work, campaign)
        assert held.wait(8)
        adding = pool.submit(_asset, w, campaign, w.owner)
        try:
            assert _waiting(dsn, 1)
        finally:
            resume.set()
        deleting.result(timeout=8)
        with pytest.raises(MissingParent):
            adding.result(timeout=8)
    with connect(dsn) as conn:
        assert not conn.execute("SELECT 1 FROM campaign.assets").fetchall()


def test_busy_aggregate_leaves_the_table_ended_and_can_be_retried(work, dsn):
    w = work.w
    campaign = _campaign(w)
    live = _session(w, campaign)
    _asset(w, campaign, w.owner)
    with ThreadPoolExecutor(max_workers=1) as pool, w.db.transaction() as holder:
        holder.lock_campaign(campaign, shared=True)
        pending = pool.submit(_delete, work, campaign)
        with pytest.raises(CampaignDeletionBusy):
            pending.result(timeout=8)
        with connect(dsn) as conn:
            assert conn.execute("SELECT state FROM campaign.table_sessions WHERE id=%s", (live.id,)).fetchone() == (
                "ended",)
            assert conn.execute("SELECT id FROM campaign.campaigns").fetchall() == [(campaign,)]
            assert not conn.execute("SELECT 1 FROM app.jobs WHERE kind='asset.delete'").fetchall()
    assert _delete(work, campaign)


def test_a_blocked_preflight_is_bounded_before_any_revocation(work, dsn):
    w = work.w
    campaign = _campaign(w)
    live = _session(w, campaign)
    with ThreadPoolExecutor(max_workers=1) as pool, connect(dsn, autocommit=False) as maintenance:
        maintenance.execute("LOCK TABLE campaign.audio_cues IN ACCESS EXCLUSIVE MODE")
        pending = pool.submit(_delete, work, campaign)
        with pytest.raises(CampaignDeletionBusy):
            pending.result(timeout=8)
        assert maintenance.execute("SELECT state FROM campaign.table_sessions WHERE id=%s", (live.id,)).fetchone() == (
            "live",)
        audits = maintenance.execute("SELECT count(*) FROM audit.events WHERE action='campaign.deleted'").fetchone()
        assert audits == (0,)
    _delete(work, campaign)


def test_committed_delete_replay_waits_only_within_its_bound_for_the_owner_receipt(work, dsn):
    campaign = _campaign(work.w)
    assert _delete(work, campaign) == ()
    with ThreadPoolExecutor(max_workers=1) as pool, connect(dsn, autocommit=False) as maintenance:
        maintenance.execute("LOCK TABLE audit.events IN ACCESS EXCLUSIVE MODE")
        replay = pool.submit(_delete, work, campaign)
        with pytest.raises(CampaignDeletionBusy):
            replay.result(timeout=4)
    assert _delete(work, campaign) == ()
    with pytest.raises(MissingParent):
        _delete(work, campaign, work.w.other_owner)
    with connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM audit.events WHERE action='campaign.deleted'").fetchone() == (1,)


def test_cross_owner_thread_refused_before_end_and_after_lock_wait(work, dsn):
    w = work.w
    campaign = _campaign(w)
    initial = _session(w, campaign)
    thread = new_conversation_id()
    with connect(dsn) as conn:
        conn.execute("INSERT INTO chat.conversations(conversation_id,campaign_id,user_id) VALUES(%s,%s,%s)",
                     (thread, campaign, w.other_owner))
    with pytest.raises(CampaignDeletionConflict):
        _delete(work, campaign)
    with connect(dsn) as conn:
        assert conn.execute("SELECT state FROM campaign.table_sessions WHERE id=%s", (initial.id,)).fetchone() == (
            "live",)
        conn.execute("UPDATE chat.conversations SET campaign_id=NULL WHERE conversation_id=%s", (thread,))
    with ThreadPoolExecutor(max_workers=1) as pool:
        with w.db.transaction() as holder:
            holder.lock_campaign(campaign, shared=False)
            pending = pool.submit(_delete, work, campaign)
            assert _waiting(dsn, 1)
            pg(holder).conn.execute("UPDATE chat.conversations SET campaign_id=%s WHERE conversation_id=%s",
                                    (campaign, thread))
        with pytest.raises(CampaignDeletionConflict):
            pending.result(timeout=8)
    with connect(dsn) as conn:
        row = conn.execute("SELECT user_id FROM chat.conversations WHERE conversation_id=%s", (thread,)).fetchone()
        assert row == (w.other_owner,)
        assert conn.execute("SELECT id FROM campaign.campaigns").fetchall() == [(campaign,)]


def test_a_foreign_campaigns_cue_cannot_be_erased_via_an_old_asset_relation(work, dsn):
    w = work.w
    target, other = _campaign(w), _campaign(w, owner=w.other_owner)
    session = _session(w, target)
    asset = _asset(w, target, w.owner)
    cue = campaign_identity.new_id(campaign_identity.CUE)
    with connect(dsn) as conn:
        conn.execute(
            "INSERT INTO campaign.audio_cues(id,campaign_id,asset_id,created_by,command_id,title,kind,"
            "created_at,updated_at) VALUES(%s,%s,%s,%s,%s,'Canary','ambience',now(),now())",
            (cue, other, asset.id, w.other_owner, _command()),
        )
    with pytest.raises(MissingParent):
        _delete(work, target, w.other_owner)
    with pytest.raises(CampaignDeletionConflict):
        _delete(work, target)
    with connect(dsn) as conn:
        assert conn.execute("SELECT id FROM campaign.assets").fetchall() == [(asset.id,)]
        assert conn.execute("SELECT campaign_id FROM campaign.audio_cues WHERE id=%s", (cue,)).fetchone() == (other,)
        assert conn.execute("SELECT state FROM campaign.table_sessions WHERE id=%s", (session.id,)).fetchone() == (
            "live",)
        assert not conn.execute("SELECT 1 FROM audit.events WHERE action='campaign.deleted'").fetchall()


def test_selective_restore_detects_a_personal_chat_linked_and_deleted_after_the_backup(work, dsn):
    """Exercise a post-cutoff erasure using two disposable databases and a live canary."""
    w = work.w
    campaign = _campaign(w)
    retired, survivor = "Earlier personal conversation", "Retained personal conversation"
    messages = PostgresMessageStore(db=w.db)
    for chat in (retired, survivor):
        assert messages.claim_conversation(chat, w.owner) == w.owner
        messages.append_exchange(chat, "sage", "A private question", "An answer")
        messages.append_attachment(chat, "note.txt", "text/plain", "An encounter")

    with throwaway_database("restoredcampaign") as recovery_dsn:
        migrations.migrate(recovery_dsn)
        with connect(dsn) as source, connect(recovery_dsn) as recovered:
            # Copy the two personal chats and their descendants as they existed at the cutoff.
            recovered.execute("INSERT INTO auth.users(id,email,password_hash) VALUES (%s,'test@example.org','x')",
                              (w.owner,))
            recovered.execute("INSERT INTO campaign.campaigns(id,owner_id,name) VALUES (%s,%s,'Restored')",
                              (campaign, w.owner))
            with recovered.cursor() as copy:
                copy.executemany("INSERT INTO chat.conversations(conversation_id,user_id) VALUES (%s,%s)",
                                 source.execute("SELECT conversation_id,user_id FROM chat.conversations").fetchall())
                copy.executemany(
                    "INSERT INTO chat.messages(conversation_id,mode,role,content) VALUES (%s,%s,%s,%s)",
                    source.execute("SELECT conversation_id,mode,role,content FROM chat.messages").fetchall(),
                )
                copy.executemany("INSERT INTO chat.attachments(conversation_id,filename,content_type,extracted_text) "
                                 "VALUES (%s,%s,%s,%s)", source.execute(
                                     "SELECT conversation_id,filename,content_type,extracted_text FROM chat.attachments"
                                 ).fetchall())
            with w.db.transaction() as unit:
                assert PostgresConversationStore().link_campaign(unit, retired, owner_id=w.owner, campaign_id=campaign)
            _delete(work, campaign)
            # Replaying the campaign erase alone cannot reach the restored personal row.
            recovered.execute("DELETE FROM campaign.campaigns WHERE id=%s AND owner_id=%s", (campaign, w.owner))
            recovered.execute("UPDATE chat.retirement_secret SET secret=%s",
                              source.execute("SELECT secret FROM chat.retirement_secret").fetchone())
            with recovered.cursor() as copy:
                copy.executemany("INSERT INTO chat.retired_conversations VALUES (%s) ON CONFLICT DO NOTHING",
                                 source.execute("SELECT digest FROM chat.retired_conversations").fetchall())

            marker_match = """EXISTS (
                SELECT 1 FROM chat.retirement_secret k JOIN chat.retired_conversations r
                  ON r.digest = sha256(k.secret || sha256(convert_to(c.conversation_id, 'UTF8'))) WHERE k.singleton)"""
            count_matches = f"SELECT count(*) FROM chat.conversations c WHERE {marker_match}"
            assert recovered.execute(count_matches).fetchone() == (1,)
            # Remove just the named row from this fixture after verifying its receipt.
            removed = recovered.execute(
                f"DELETE FROM chat.conversations c WHERE c.conversation_id=%s AND {marker_match} RETURNING 1",
                (retired,),
            ).fetchall()
            assert removed == [(1,)]
            assert recovered.execute(count_matches).fetchone() == (0,)
            assert recovered.execute("SELECT conversation_id FROM chat.messages").fetchall() == [(survivor,)] * 2
            assert recovered.execute("SELECT conversation_id FROM chat.attachments").fetchall() == [(survivor,)]
        # A fresh request for the removed row also meets the restored digest.
        restored_messages = PostgresMessageStore(recovery_dsn)
        with pytest.raises(ConversationUnavailable):
            restored_messages.claim_conversation(retired, w.owner)
