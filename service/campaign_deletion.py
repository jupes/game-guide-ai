"""End a GM's table, then delete the owned aggregate and enqueue its media cleanup."""

from datetime import datetime

import psycopg

from .asset_store import PostgresAssetStore
from .audit_log import ActorKind, AuditAction, Decision, ObjectKind, PostgresAuditLog
from .campaign_store import MissingParent, pg
from .conversation_store import ForeignCampaignConversation, PostgresConversationStore
from .db import CampaignAuthzMissing, TransactionalDatabase, UnitOfWork
from .jobs import JobQueue
from .table_sessions import TableSessions

DELETE_TIMEOUT_S = 30
MAX_ATTEMPTS = 3
_BUSY = (psycopg.errors.LockNotAvailable, psycopg.errors.TransactionTimeout, psycopg.errors.DeadlockDetected)


class CampaignDeletionConflict(Exception):
    """An existing relationship crosses the owned aggregate boundary."""


class CampaignDeletionBusy(Exception):
    """The destructive phase did not commit. The owner can retry."""


def _check_links(unit: UnitOfWork, campaign_id: str, owner_id: int) -> None:
    # These old single-column foreign keys do not prove that the two parents
    # share a campaign. A cascade or SET NULL must never change a different one.
    conflict = pg(unit).conn.execute(
        """WITH edges(a, b) AS NOT MATERIALIZED (
             SELECT d.campaign_id AS a, p.campaign_id AS b
               FROM campaign.documents d JOIN campaign.participants p ON p.id = d.linked_participant_id
             UNION ALL
             SELECT c.campaign_id, a.campaign_id FROM campaign.audio_cues c JOIN campaign.assets a ON a.id = c.asset_id
             UNION ALL
             SELECT s.campaign_id, c.campaign_id FROM campaign.audio_slots x
               JOIN campaign.table_sessions s ON s.id = x.session_id JOIN campaign.audio_cues c ON c.id = x.cue_id
             UNION ALL
             SELECT s.campaign_id, p.campaign_id FROM campaign.audio_presence r
               JOIN campaign.table_sessions s ON s.id = r.session_id
               JOIN campaign.participants p ON p.id = r.participant_id
             UNION ALL
             SELECT s.campaign_id, g.campaign_id FROM (
               SELECT session_id, grant_id FROM campaign.table_stream_connections
               UNION ALL SELECT session_id, grant_id FROM campaign.audio_presence
             ) r JOIN campaign.table_sessions s ON s.id = r.session_id
               JOIN campaign.table_credentials t ON t.id = r.grant_id
               JOIN campaign.table_sessions g ON g.id = t.session_id
           )
           SELECT 1 FROM edges WHERE a = %(campaign)s AND b <> %(campaign)s
           UNION ALL
           SELECT 1 FROM edges WHERE b = %(campaign)s AND a <> %(campaign)s
           UNION ALL
           SELECT 1 FROM campaign.audio_cues WHERE campaign_id = %(campaign)s AND created_by <> %(owner)s
           LIMIT 1""",
        {"campaign": campaign_id, "owner": owner_id},
    ).fetchone()
    if conflict is not None:
        raise CampaignDeletionConflict


def _bound_reads(unit: UnitOfWork) -> None:
    transaction = pg(unit)
    transaction.conn.execute(
        "SELECT set_config('lock_timeout', %s, true), set_config('transaction_timeout', %s, true)",
        (transaction.campaign_lock.lock_timeout, transaction.transaction_bound(None)),
    )


def _was_deleted(db: TransactionalDatabase, campaign_id: str, owner_id: int) -> bool:
    # A simultaneous delete can win while we wait for authz_state. Verify its
    # committed receipt in a fresh transaction, without loading the ledger.
    try:
        with db.transaction() as unit:
            _bound_reads(unit)
            return pg(unit).conn.execute(
                """SELECT 1 FROM audit.events WHERE campaign_id_tombstone = %s AND actor_kind = 'gm'
                     AND actor_ref = %s AND action = 'campaign.deleted' AND object_kind = 'campaign'
                     AND object_ref = %s AND decision = 'allowed'
                     AND NOT EXISTS (SELECT 1 FROM campaign.campaigns WHERE id = %s) LIMIT 1""",
                (campaign_id, str(owner_id), campaign_id, campaign_id),
            ).fetchone() is not None
    except _BUSY:
        raise CampaignDeletionBusy from None


def _narrow_first(
    db: TransactionalDatabase, conversations: PostgresConversationStore, sessions: TableSessions,
    campaign_id: str, owner_id: int, now: datetime,
) -> tuple[int, ...]:
    # As with ordinary End, a deadlock victim retries in a fresh transaction.
    # A long-running shared authorization read must never postpone revocation.
    for _ in range(MAX_ATTEMPTS):
        try:
            with db.transaction() as unit:
                _bound_reads(unit)
                conversations.check_campaign_deletion(unit, campaign_id, owner_id=owner_id)
                _check_links(unit, campaign_id, owner_id)
                ended = sessions.end_live_in_transaction(unit, owner_id, campaign_id, now=now)
                return () if ended is None else ended.reconcile_jobs
        except psycopg.errors.DeadlockDetected:
            continue
    raise CampaignDeletionBusy


def delete_campaign(
    db: TransactionalDatabase, *, campaign_id: str, owner_id: int, now: datetime,
    sessions: TableSessions, queue: JobQueue,
) -> tuple[int, ...]:
    """Return committed outbox jobs. Bytes are removed independently after response."""
    conversations = PostgresConversationStore()
    assets = PostgresAssetStore(queue)
    jobs: list[int] = []
    try:
        jobs.extend(_narrow_first(db, conversations, sessions, campaign_id, owner_id, now))
        for _ in range(MAX_ATTEMPTS):
            with db.transaction() as unit:
                unit.lock_campaign(campaign_id, shared=False, transaction_timeout_s=DELETE_TIMEOUT_S)
                conn = pg(unit).conn
                # The parent row fences FK inserts, including creates from older
                # instances which don't take an authorization lock.
                parent = conn.execute(
                    "SELECT id FROM campaign.campaigns WHERE id = %s AND owner_id = %s FOR UPDATE",
                    (campaign_id, owner_id),
                ).fetchone()
                if parent is None:
                    raise MissingParent
                conversations.check_campaign_deletion(unit, campaign_id, owner_id=owner_id)
                _check_links(unit, campaign_id, owner_id)
                replacement = sessions.end_live_in_transaction(unit, owner_id, campaign_id, now=now)
                if replacement is not None:
                    # Commit this replacement's End before attempting destructive
                    # work. A rollback below cannot bring its links or audio back.
                    jobs.extend(replacement.reconcile_jobs)
                    continue
                conversations.delete_campaign_conversations(unit, campaign_id, owner_id=owner_id)
                conn.execute("DELETE FROM campaign.audio_cues WHERE campaign_id = %s AND created_by = %s",
                             (campaign_id, owner_id))
                revision = unit.advance_authz_revision(campaign_id)
                PostgresAuditLog().append(
                    unit, campaign_id=campaign_id, actor_kind=ActorKind.GM, actor_ref=str(owner_id),
                    action=AuditAction.CAMPAIGN_DELETED, object_kind=ObjectKind.CAMPAIGN,
                    object_ref=campaign_id, decision=Decision.ALLOWED, authz_revision=revision, detail={}, now=now,
                )
                jobs.extend(assets.delete_campaign_assets(unit, campaign_id, owner_id=owner_id, now=now,
                                                         transaction_timeout_s=DELETE_TIMEOUT_S))
                conn.execute("DELETE FROM campaign.campaigns WHERE id = %s AND owner_id = %s", (campaign_id, owner_id))
            return tuple(jobs)
    except (MissingParent, CampaignAuthzMissing):
        if _was_deleted(db, campaign_id, owner_id):
            return tuple(jobs)
        raise MissingParent from None
    except ForeignCampaignConversation:
        raise CampaignDeletionConflict from None
    except _BUSY:
        raise CampaignDeletionBusy from None
    raise CampaignDeletionBusy
