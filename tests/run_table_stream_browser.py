"""Run the opt-in two-service player table profile against local PostgreSQL."""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.request import urlopen

from _pg import DSN, connect, throwaway_database
from psycopg import ProgrammingError
from psycopg.conninfo import conninfo_to_dict
from test_reveal_db import _campaign, _doc_of, _document, _edit, _parts, _pg_world, _seat, _session, _write
from test_table_stream_reads_db import _ready_ambience

from service import migrations
from service.conversation_store import PostgresConversationStore
from service.hashing import hash_password
from service.reveal_scope import TableTarget
from service.session import SessionData, encode_session
from service.timeline_store import PostgresTimelineStore, new_entry_id
from service.workbench_contracts import TIMELINE_PAGE_MAX_ITEMS, DocumentTypeId

ROOT = Path(__file__).resolve().parent.parent
LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_SERVE = """
import asyncio
import socket
import sys
from pathlib import Path

import uvicorn
from service.app import app

with socket.socket() as listener:
    listener.bind(("127.0.0.1", 0))
    Path(sys.argv[1]).write_text(str(listener.getsockname()[1]), encoding="ascii")
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", access_log=False))
    asyncio.run(server.serve(sockets=[listener]), loop_factory=asyncio.SelectorEventLoop)
"""


def _require_local_database() -> None:
    if DSN is None or not DSN.startswith(("postgresql://", "postgres://")):
        raise SystemExit("Set DATABASE_URL to the URI of your local PostgreSQL test server.")
    try:
        settings = conninfo_to_dict(DSN)
    except ProgrammingError:
        raise SystemExit("DATABASE_URL is not a valid local PostgreSQL URI.") from None
    if settings.get("host") not in LOOPBACK or settings.get("hostaddr", "127.0.0.1") not in LOOPBACK:
        raise SystemExit("The table browser profile requires a loopback PostgreSQL test server.")


@contextmanager
def _service(env: dict[str, str], address: Path) -> Iterator[str]:
    with subprocess.Popen(
        [sys.executable, "-c", _SERVE, str(address)],
        cwd=ROOT,
        env=env,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and process.poll() is None:
                if address.is_file() and (port := address.read_text(encoding="ascii").strip()).isdigit():
                    origin = f"http://127.0.0.1:{port}"
                    try:
                        with urlopen(f"{origin}/healthz", timeout=0.5) as reply:
                            if reply.status == 200:
                                break
                    except (URLError, OSError):
                        pass
                time.sleep(0.1)
            else:
                raise RuntimeError("The local table service did not reach readiness.")
            yield origin
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()


def _fixture(dsn: str, media_dir: Path) -> dict[str, str]:
    migrations.migrate(dsn)
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    session = _session(world, campaign)
    player = world.players[0]
    seat = _seat(world, campaign, "confirmed", player)
    pending = world.players[1]
    _seat(world, campaign, "accepted", pending)
    offered = world.players[2]
    _seat(world, campaign, "offered", offered)
    outsider = world.players[3]
    shared, private = _document(world, campaign), _document(world, campaign)
    _write(world, campaign, session.id, shared, TableTarget())
    _write(world, campaign, session.id, private, _parts(seat), mask=("qualifier",))
    with world.db.transaction() as unit:
        _, grant = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
        _, exit_grant = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)

    # The deletion profile owns its own live campaign. Ending it cannot change
    # the campaign used by the rotation, audio and media profiles.
    with world.db.transaction() as unit:
        disposable = world.campaigns.create(unit, owner_id=world.other_owner, name="Lantern Crossing").id
    disposable_session = _session(world, disposable, owner=world.other_owner)
    seated = world.players[-1]
    _seat(world, disposable, "confirmed", seated)
    _write(world, disposable, disposable_session.id, _document(world, disposable), TableTarget())
    with world.db.transaction() as unit:
        _, disposable_grant = world.sessions.mint_screen(
            unit,
            disposable,
            disposable_session.id,
            owner_id=world.other_owner,
        )
    print_owner = world.players[4]
    test_password = secrets.token_urlsafe(24)
    with connect(dsn) as connection:
        connection.execute(
            "UPDATE auth.users SET role = 'dm' WHERE id IN (%s, %s, %s)",
            (world.owner, world.other_owner, print_owner),
        )
        connection.execute(
            "UPDATE auth.users SET password_hash = %s WHERE id = %s",
            (hash_password(test_password), world.other_owner),
        )
        media_owner = connection.execute(
            "INSERT INTO auth.users (email, password_hash, role) VALUES ('cartographer@example.invalid', 'x', 'dm') "
            "RETURNING id"
        ).fetchone()[0]
        peer_owner = connection.execute(
            "INSERT INTO auth.users (email, password_hash, role) VALUES ('keeper@example.invalid', 'x', 'dm') "
            "RETURNING id"
        ).fetchone()[0]
        peer_player = connection.execute(
            "INSERT INTO auth.users (email, password_hash, role) VALUES ('lookout@example.invalid', 'x', 'player') "
            "RETURNING id"
        ).fetchone()[0]

    # Stopping the map viewer's live share must not clear another browser profile's table.
    with world.db.transaction() as unit:
        media_campaign = world.campaigns.create(unit, owner_id=media_owner, name="Tidepool Cartographers").id
    _session(world, media_campaign, owner=media_owner)
    media_document = _document(world, media_campaign)
    _, media_cue = _ready_ambience(dsn, media_campaign, media_owner)

    # Opening the GM thread loads a full page. Four earlier turns remain for
    # the real cursor request. Paragraphs rewrap when a phone rotates in Canvas.
    with world.db.transaction() as unit:
        history = PostgresConversationStore().create(
            unit, campaign_id=media_campaign, owner_id=media_owner, started_mode="gm", title="Harbour log",
        )
        timeline = PostgresTimelineStore()
        start = datetime.now(UTC) - timedelta(days=1)
        reply = (
            "The ferry reached the harbour before sunset. The crew tied up near the lighthouse "
            "while the shipwright inspected the rudder. By morning, the ferry was ready for "
            "its next crossing and the passengers could board."
        )
        for number in range(TIMELINE_PAGE_MAX_ITEMS + 4):
            moment = start + timedelta(seconds=number)
            timeline.append(unit, history.id, {
                "schema_version": 1, "entry_kind": "chat", "entry_id": new_entry_id(),
                "created_at": moment.isoformat(), "mode": "gm", "prompt": f"Harbour log turn {number}",
                "answer": {"created_at": moment.isoformat(), "text": reply, "sources": [],
                           "answerable": False},
            }, moment, owner_id=media_owner)

    # Two GM browsers use this table without rotating, ending or stopping any other fixture.
    with world.db.transaction() as unit:
        peer_campaign = world.campaigns.create(unit, owner_id=peer_owner, name="Saltwater Lanterns").id
    _session(world, peer_campaign, owner=peer_owner)
    peer_document = _document(world, peer_campaign)
    peer_private_document = _document(world, peer_campaign, name="Maris")
    peer_seat = _seat(world, peer_campaign, "confirmed", peer_player)
    _, peer_rain = _ready_ambience(dsn, peer_campaign, peer_owner, asset_number=2, title="Harbour rain")
    _, peer_bells = _ready_ambience(dsn, peer_campaign, peer_owner, asset_number=3, title="Lantern bells")
    _, peer_other_bells = _ready_ambience(dsn, peer_campaign, peer_owner, asset_number=4, title="Lantern bells")

    # Printing compares a live handout on two services without changing the other fixtures' tables.
    with world.db.transaction() as unit:
        print_campaign = world.campaigns.create(unit, owner_id=print_owner, name="Greywatch Ferries").id
    print_session = _session(world, print_campaign, owner=print_owner)
    _seat(world, print_campaign, "confirmed", player)
    print_document = _doc_of(world, print_campaign, DocumentTypeId.HANDOUT, {
        "name": "Greywatch ferry notice",
        "body": "The ferry leaves the west landing at dusk. Bring a lantern.",
    })
    _write(world, print_campaign, print_session.id, print_document, TableTarget(), mask=("name", "body"))
    _edit(world, print_campaign, print_document, {
        "name": "Greywatch sealed orders",
        "body": "Hide the patrol ledger under the old bridge.",
        "tags": ["PRIVATE-PRINT-CANARY"],
    })

    secret = secrets.token_urlsafe(48)
    return os.environ | {
        "DATABASE_URL": dsn,
        "MIGRATIONS_MODE": "verify",
        "WORKBENCH_TABLE_STREAMS_ENABLED": "1",
        "WORKBENCH_MEDIA_ENABLED": "1",
        "WORKBENCH_MEDIA_STORE": "filesystem",
        "WORKBENCH_MEDIA_DIR": str(media_dir),
        "DB_ASYNC_POOL_MAX": "2",
        "SESSION_SECRET": secret,
        "SESSION_COOKIE_NAME": "gga_session",
        "SESSION_COOKIE_SECURE": "0",
        "RAG_TRACING": "0",
        "OPENAI_API_KEY": "local-table-browser-profile",
        "TABLE_BROWSER_CAMPAIGN": campaign,
        "TABLE_BROWSER_PRINT_CAMPAIGN": print_campaign,
        "TABLE_BROWSER_PRINT_DOCUMENT": print_document,
        "TABLE_BROWSER_PRINT_OWNER_COOKIE": encode_session(SessionData(print_owner, "dm"), secret),
        "TABLE_BROWSER_SESSION": session.id,
        "TABLE_BROWSER_PUBLIC_DOCUMENT": shared,
        "TABLE_BROWSER_MEDIA_CAMPAIGN": media_campaign,
        "TABLE_BROWSER_MEDIA_CUE": media_cue,
        "TABLE_BROWSER_HISTORY_THREAD": history.id,
        "TABLE_BROWSER_MEDIA_OWNER_COOKIE": encode_session(SessionData(media_owner, "dm"), secret),
        "TABLE_BROWSER_MEDIA_PUBLIC_DOCUMENT": media_document,
        "TABLE_BROWSER_PEER_CAMPAIGN": peer_campaign,
        "TABLE_BROWSER_PEER_DOCUMENT": peer_document,
        "TABLE_BROWSER_PEER_PRIVATE_DOCUMENT": peer_private_document,
        "TABLE_BROWSER_PEER_SEAT": peer_seat,
        "TABLE_BROWSER_PEER_RAIN": peer_rain,
        "TABLE_BROWSER_PEER_BELLS": peer_bells,
        "TABLE_BROWSER_PEER_OTHER_BELLS": peer_other_bells,
        "TABLE_BROWSER_PEER_OWNER_COOKIE": encode_session(SessionData(peer_owner, "dm"), secret),
        "TABLE_BROWSER_PEER_PLAYER_COOKIE": encode_session(SessionData(peer_player, "player"), secret),
        "TABLE_BROWSER_OWNER_COOKIE": encode_session(SessionData(world.owner, "dm"), secret),
        "TABLE_BROWSER_OTHER_GM_COOKIE": encode_session(SessionData(world.other_owner, "dm"), secret),
        "TABLE_BROWSER_PLAYER_COOKIE": encode_session(SessionData(player, "player"), secret),
        "TABLE_BROWSER_PENDING_COOKIE": encode_session(SessionData(pending, "player"), secret),
        "TABLE_BROWSER_OFFERED_COOKIE": encode_session(SessionData(offered, "player"), secret),
        "TABLE_BROWSER_OUTSIDER_COOKIE": encode_session(SessionData(outsider, "player"), secret),
        "TABLE_BROWSER_SCREEN_COOKIE": grant,
        "TABLE_BROWSER_EXIT_SCREEN_COOKIE": exit_grant,
        "TABLE_BROWSER_DELETE_CAMPAIGN": disposable,
        "TABLE_BROWSER_DELETE_PASSWORD": test_password,
        "TABLE_BROWSER_DELETE_PLAYER": encode_session(SessionData(seated, "player"), secret),
        "TABLE_BROWSER_DELETE_SCREEN": disposable_grant,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Verify live player tables and private GM media across two local services."
    )
    parser.add_argument("--browser", choices=("chromium", "webkit"), default="chromium")
    args = parser.parse_args()
    _require_local_database()
    bun = shutil.which("bun")
    if bun is None or not (ROOT / "ui/dist/table.html").is_file():
        raise SystemExit("Build the mobile frontend in ui/ with bun run build before running the profile.")
    with throwaway_database("table_browser") as dsn, TemporaryDirectory(prefix="table-browser-") as scratch:
        root = Path(scratch)
        env = _fixture(dsn, root / "media")
        with (
            _service(env, root / "player-port") as player,
            _service(env, root / "screen-port") as screen,
            _service(env | {"WORKBENCH_MEDIA_ENABLED": "0"}, root / "text-port") as text,
        ):
            subprocess.run(
                [bun, "run", "test:e2e", "--config", "playwright.table-stream.config.ts"],
                cwd=ROOT / "ui",
                check=True,
                # Each phone profile runs serially, including three real degraded-mode poll cycles.
                timeout=180,
                env=env
                | {
                    "TABLE_BROWSER_ENGINE": args.browser,
                    "TABLE_BROWSER_PLAYER_URL": player,
                    "TABLE_BROWSER_SCREEN_URL": screen,
                    "TABLE_BROWSER_TEXT_URL": text,
                },
            )


if __name__ == "__main__":
    main()
