"""Rolling Stop receipts against PostgreSQL, including writes through the released audit-row shape."""

from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep

import psycopg
import pytest
from _pg import connect, needs_db, throwaway_database
from psycopg.types.json import Jsonb

from service import migrations

pytestmark = needs_db

CAMPAIGN = "cmp_" + "a" * 22
SESSION = "ses_" + "s" * 22
DOC = "doc_" + "d" * 22
ANOTHER_DOC = "doc_" + "e" * 22
COMMAND = "a-legacy-command"
PACKAGED = migrations.discover()


def _through(version):
    return [m for m in PACKAGED if m.version <= version]


@pytest.fixture
def old_database():
    with throwaway_database("stop_migration") as dsn:
        migrations.migrate(dsn, packaged=_through(35))
        with connect(dsn) as conn:
            owner = conn.execute("INSERT INTO auth.users (email,password_hash) VALUES ('gm@test','x') RETURNING id"
                                 ).fetchone()[0]
            conn.execute("INSERT INTO campaign.campaigns (id,owner_id,name) VALUES (%s,%s,'test')", (CAMPAIGN, owner))
            conn.execute("INSERT INTO campaign.table_sessions (id,campaign_id,gm_user_id,state,expires_at) "
                         "VALUES (%s,%s,%s,'live',now()+interval '1 hour')", (SESSION, CAMPAIGN, owner))
        yield dsn, owner


def _event(conn, owner, command, epoch, *, document=None, reason="stop_all", campaign=CAMPAIGN, session=SESSION):
    detail = {"document_id": document, "command_id": command, "session_id": session, "reveal_epoch": epoch}
    return conn.execute(
        "INSERT INTO audit.events (campaign_id_tombstone,actor_kind,actor_ref,action,object_kind,object_ref,"
        "decision,reason_code,detail) VALUES (%s,'gm',%s,'reveal.stopped','table_session',%s,'allowed',%s,%s) "
        "RETURNING id", (campaign, str(owner), session, reason, Jsonb(detail))
    ).fetchone()[0]


def _legacy_stop(conn, owner, command, *, documents=(None,), reason="stop_all"):
    # The old revision narrows and advances before auditing, in the same
    # transaction. A refusal from its last write must roll back the epoch too.
    with conn.transaction():
        epoch = conn.execute("UPDATE campaign.table_sessions SET reveal_epoch=reveal_epoch+1 "
                             "WHERE id=%s RETURNING reveal_epoch", (SESSION,)).fetchone()[0]
        for document in documents:
            _event(conn, owner, command, epoch, document=document, reason=reason)
        return epoch


def _receipts(conn):
    return conn.execute("SELECT command_id,document_id,session_id,reveal_epoch FROM campaign.reveal_stop_receipts "
                        "ORDER BY command_id").fetchall()


def _wait_for_block(observer, waiting, holding):
    end = monotonic() + 4
    while monotonic() < end:
        blockers = observer.execute("SELECT pg_blocking_pids(%s)", (waiting.info.backend_pid,)).fetchone()[0]
        if holding.info.backend_pid in blockers:
            return
        sleep(.015)
    pytest.fail("migration did not wait for the held transaction")


def test_prior_fanout_filters_and_earliest_committed_scope_survive_both_phases(old_database):
    dsn, owner = old_database
    with connect(dsn) as conn:
        # Two rows for one successful Stop-all; this predates the old replay
        # fix, so even a later conflicting command use is possible history.
        assert _legacy_stop(conn, owner, COMMAND, documents=(DOC, ANOTHER_DOC)) == 1
        assert _legacy_stop(conn, owner, COMMAND, documents=(DOC,), reason="gm_stop") == 2
        named = "empty-document-stop"
        assert _legacy_stop(conn, owner, named, documents=(DOC,), reason="gm_stop") == 3
        _event(conn, owner, "a-confirm-command", 4, reason="replaced", document=DOC)
        _event(conn, owner, "bad-epoch-command", 10**48)
        _event(conn, owner, "bad-scope-command", 5, reason="gm_stop")
        _event(conn, owner, "a-deleted-campaign", 5, campaign="cmp_" + "x" * 22)
        _event(conn, owner + 100, "a-different-owner", 5)
        original = conn.execute("SELECT count(*) FROM audit.events").fetchone()

        migrations.migrate(dsn, packaged=_through(36))
        assert migrations.migrate(dsn, packaged=_through(35)).state == "ahead"
        assert _receipts(conn) == []
        with pytest.raises(psycopg.errors.LockNotAvailable):
            _legacy_stop(conn, owner, COMMAND)
        assert conn.execute("SELECT reveal_epoch FROM campaign.table_sessions").fetchone() == (3,)
        assert conn.execute("SELECT count(*) FROM audit.events").fetchone() == original

        fresh = "interim-stop-command"
        assert _legacy_stop(conn, owner, fresh, documents=(DOC, ANOTHER_DOC)) == 4
        assert _receipts(conn) == [(fresh, None, SESSION, 4)]
        migrations.migrate(dsn, packaged=_through(37))
        assert _receipts(conn) == sorted([(COMMAND, None, SESSION, 1), (named, DOC, SESSION, 3),
                                         (fresh, None, SESSION, 4)])
        before = conn.execute("SELECT count(*) FROM audit.events").fetchone()
        for command in (named, fresh, COMMAND):
            with pytest.raises(psycopg.errors.LockNotAvailable):
                _legacy_stop(conn, owner, command)
        assert conn.execute("SELECT reveal_epoch FROM campaign.table_sessions").fetchone() == (4,)
        assert conn.execute("SELECT count(*) FROM audit.events").fetchone() == before

        # The original session/document ids can vanish. Only the owning
        # campaign controls receipt retention; its append-only audit stays.
        conn.execute("DELETE FROM campaign.table_sessions WHERE id=%s", (SESSION,))
        assert len(_receipts(conn)) == 3
        conn.execute("DELETE FROM campaign.campaigns WHERE id=%s", (CAMPAIGN,))
        assert not _receipts(conn)
        assert conn.execute("SELECT count(*) FROM audit.events").fetchone() == before


def test_writer_barrier_includes_lower_pk_allocated_before_higher_committed_pk(old_database):
    dsn, owner = old_database
    with connect(dsn) as first, connect(dsn) as later, connect(dsn) as upgrade, ThreadPoolExecutor(1) as pool:
        with first.transaction():
            low = _event(first, owner, COMMAND, 1)
            high = _event(later, owner, "later-command-id", 3)
            assert low < high
            upgrading = pool.submit(upgrade.execute, _through(36)[-1].sql)
            _wait_for_block(later, upgrade, first)
        upgrading.result(timeout=5)
        assert later.execute("SELECT last_audit_id FROM campaign.reveal_stop_history_window").fetchone() == (high,)
        with pytest.raises(psycopg.errors.LockNotAvailable):
            _legacy_stop(later, owner, COMMAND)


def test_bulk_import_allows_old_writer_while_cutover_is_uncommitted_and_can_retry(old_database):
    dsn, owner = old_database
    with connect(dsn) as writer, connect(dsn) as upgrading:
        _legacy_stop(writer, owner, COMMAND)
        migrations.migrate(dsn, packaged=_through(36))
        with upgrading.transaction(force_rollback=True):
            upgrading.execute(_through(37)[-1].sql)
            # Hold every lock of the backfill until both concurrent writes
            # finish; a CREATE/DROP TRIGGER here would block all audit inserts.
            writer.execute("SET lock_timeout='800ms'")
            assert _legacy_stop(writer, owner, "another-new-stop") == 2
            with pytest.raises(psycopg.errors.LockNotAvailable, match="already recorded"):
                _legacy_stop(writer, owner, COMMAND)
        assert writer.execute("SELECT last_audit_id IS NOT NULL FROM campaign.reveal_stop_history_window"
                              ).fetchone() == (True,)
        assert len(_receipts(writer)) == 1
        migrations.migrate(dsn, packaged=_through(37))
        assert writer.execute("SELECT last_audit_id FROM campaign.reveal_stop_history_window").fetchone() == (None,)
        assert len(_receipts(writer)) == 2


def test_campaign_deleted_while_bulk_import_waits_leaves_surviving_receipts_guarded(old_database):
    dsn, owner = old_database
    survivor = "cmp_" + "b" * 22
    with connect(dsn) as admin, connect(dsn) as deleting, connect(dsn) as upgrading, ThreadPoolExecutor(1) as pool:
        admin.execute("INSERT INTO campaign.campaigns (id,owner_id,name) VALUES (%s,%s,'survivor')", (survivor, owner))
        _event(admin, owner, COMMAND, 1)
        _event(admin, owner, COMMAND, 2, campaign=survivor)
        migrations.migrate(dsn, packaged=_through(36))
        with deleting.transaction():
            deleting.execute("DELETE FROM campaign.campaigns WHERE id=%s", (CAMPAIGN,))
            import_rows = pool.submit(upgrading.execute, _through(37)[-1].sql)
            _wait_for_block(admin, upgrading, deleting)
        import_rows.result(timeout=5)
        assert admin.execute("SELECT campaign_id,command_id,reveal_epoch FROM campaign.reveal_stop_receipts"
                             ).fetchall() == [(survivor, COMMAND, 2)]
        assert admin.execute("SELECT last_audit_id FROM campaign.reveal_stop_history_window").fetchone() == (None,)
        with pytest.raises(psycopg.errors.LockNotAvailable):
            _event(admin, owner, COMMAND, 3, campaign=survivor)
        assert admin.execute("SELECT count(*) FROM audit.events").fetchone() == (2,)


def test_preclaimed_scope_and_session_stamp_must_match_every_fanout_row(old_database):
    dsn, owner = old_database
    migrations.migrate(dsn, packaged=_through(37))
    with connect(dsn) as conn:
        for key, doc, session, epoch in (("preclaimed-named", DOC, SESSION, 1), ("preclaimed-empty", None, None, None)):
            conn.execute("INSERT INTO campaign.reveal_stop_receipts VALUES (%s,%s,%s,%s,%s,%s)",
                         (CAMPAIGN, owner, key, doc, session, epoch))
        for reason, doc, session, epoch in (("stop_all", DOC, SESSION, 1), ("gm_stop", ANOTHER_DOC, SESSION, 1),
                                           ("gm_stop", DOC, "ses_" + "t" * 22, 1), ("gm_stop", DOC, SESSION, 2)):
            with pytest.raises(psycopg.errors.LockNotAvailable):
                _event(conn, owner, "preclaimed-named", epoch, document=doc, reason=reason, session=session)
        with pytest.raises(psycopg.errors.LockNotAvailable):
            _event(conn, owner, "preclaimed-empty", 1)
        _event(conn, owner, "preclaimed-named", 1, document=DOC, reason="gm_stop")
        assert conn.execute("SELECT count(*) FROM audit.events").fetchone() == (1,)
