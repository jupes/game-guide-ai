"""Count or remove one bounded batch of unusable screen grants."""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime

import psycopg

from .db import Database
from .table_session_store import GRANT_SWEEP_BATCH, GRANT_SWEEP_MAX, sweep_retired_screen_grants


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="delete the selected batch")
    mode.add_argument("--dry-run", action="store_true", help="count the selected batch (default)")
    parser.add_argument("--limit", type=int, default=GRANT_SWEEP_BATCH, help=f"batch size (1–{GRANT_SWEEP_MAX})")
    args = parser.parse_args(argv)
    if not 1 <= args.limit <= GRANT_SWEEP_MAX:
        parser.error(f"--limit must be between 1 and {GRANT_SWEEP_MAX}")
    db = Database()
    try:
        with db.transaction() as unit:
            count = sweep_retired_screen_grants(unit, now=datetime.now(UTC), limit=args.limit, dry_run=not args.apply)
    except psycopg.Error:
        print("Screen grant cleanup could not complete. Retry the batch.", file=sys.stderr)
        return 1
    finally:
        db.close()
    print(f"{'Removed' if args.apply else 'Eligible in this batch'}: {count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
