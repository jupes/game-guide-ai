"""Preview or retire a bounded batch of expired, unclaimed media uploads."""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime

import psycopg

from .asset_attachment_intents import ATTACHMENT_GRACE, EXPIRE_ATTACHMENT_JOB, MAX_CANDIDATES, AttachmentIntents
from .asset_store import UPLOADING_BOUND, AssetStore, PostgresAssetStore, bound_before_locking
from .db import Database, PgTransaction, TransactionalDatabase, UnitOfWork
from .jobs import JobQueue, PostgresJobQueue


def expire_attachment(
    unit: UnitOfWork, assets: AssetStore, intents: AttachmentIntents, asset_id: str, *,
    now: datetime, queue: JobQueue | None = None,
) -> bool:
    if isinstance(unit, PgTransaction):
        # Even a deferred attempt can wait on the outbox's deduplication index.
        bound_before_locking(unit, None)
    candidate = intents.lookup(unit, asset_id)
    # A cue written under the old FK can temporarily protect a pending row.
    # Recheck it tomorrow if its intent still exists. A genuine claim or
    # deletion removes the marker and ends the job chain.
    next_check = now + ATTACHMENT_GRACE
    if candidate is not None:
        if candidate.settled_at is None:
            next_check = now + UPLOADING_BOUND
        elif candidate.settled_at + ATTACHMENT_GRACE > now:
            next_check = candidate.settled_at + ATTACHMENT_GRACE
        else:
            # Recheck under the owner and asset locks. Only the winner frees quota.
            removed = assets.discard_attachment(
                unit, candidate.campaign_id, asset_id, owner_id=candidate.owner_id, now=now, expired_only=True,
            )
            if removed is not None:
                return True
    if queue is not None and intents.marker_exists(unit, asset_id):
        queue.enqueue(unit, EXPIRE_ATTACHMENT_JOB, {"asset_id": asset_id}, dedupe_key=asset_id,
                      run_after=next_check, now=now)
    return False


def sweep_expired_attachments(
    db: TransactionalDatabase, assets: AssetStore, intents: AttachmentIntents, *,
    now: datetime, limit: int, dry_run: bool,
) -> int:
    with db.transaction() as unit:
        if isinstance(unit, PgTransaction):
            unit.conn.execute("SELECT set_config('statement_timeout', %s, true)", (unit.transaction_bound(None),))
        selected = intents.expired_ids(unit, now=now, limit=limit)
    if dry_run:
        return len(selected)
    retired = 0
    for asset_id in selected:
        # Release one account's locks before moving to another candidate.
        with db.transaction() as unit:
            retired += expire_attachment(unit, assets, intents, asset_id, now=now)
    return retired


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="release the reservations and queue byte deletion")
    mode.add_argument("--dry-run", action="store_true", help="count eligible reservations (default)")
    parser.add_argument("--limit", type=int, default=100, help=f"maximum candidates to consider (1–{MAX_CANDIDATES})")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= MAX_CANDIDATES:
        parser.error(f"--limit must be between 1 and {MAX_CANDIDATES}")
    db = Database()
    try:
        count = sweep_expired_attachments(
            db, PostgresAssetStore(PostgresJobQueue(db)), AttachmentIntents(None),
            now=datetime.now(UTC), limit=args.limit, dry_run=not args.apply,
        )
    except psycopg.Error:
        print("Attachment cleanup stopped. Retry to process any remaining reservations.", file=sys.stderr)
        return 1
    finally:
        db.close()
    label = "Reservations released" if args.apply else "Eligible reservations"
    print(f"{label} in this batch: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
