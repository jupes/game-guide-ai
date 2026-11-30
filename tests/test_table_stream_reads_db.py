"""The async stream read sees only the slots each live principal may read."""

from __future__ import annotations

import asyncio
import json
import logging
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from uuid import uuid4

import anyio
import psycopg
import pytest
from _pg import connect, needs_db
from psycopg import sql
from test_migrations_db import _asset_row, _insert_asset
from test_reveal_db import (
    _campaign,
    _clear,
    _command,
    _doc_of,
    _document,
    _edit,
    _parts,
    _pg_world,
    _seat,
    _serve,
    _session,
    _write,
)
from test_reveal_db import dsn as dsn

from service import campaign_identity as ident
from service import cue_playback, table_presence
from service.campaign_store import pg
from service.campaigns_api import archive_step_one, archive_step_two, restore
from service.db import Database, PoolSettings
from service.gm_stream_admission import GmAdmission
from service.gm_stream_reads import GmReads
from service.gm_streams import GmStreams
from service.reveal_scope import DocumentCopies, EndReason, TableTarget
from service.table_admission import LEASE_EXPIRY, TABLE_STREAM_LIMIT, StreamLease, TableAdmission, TableFull
from service.table_fanout import TableFanout, listen_table_wakeups
from service.table_reads import TableReads, TableStreamReads, TableStreamSignal, TableStreamWatch
from service.table_stream_events import CAMPAIGN_WAKEUP_CHANNEL, CREDENTIAL_WAKEUP_CHANNEL, SESSION_WAKEUP_CHANNEL
from service.table_streams import TableStreams
from service.tests.canary import Audience, CanaryDocument, CanaryWorld, LeakCapture
from service.workbench_contracts import (
    Author,
    CuePlayRequest,
    CueStopRequest,
    DocumentTypeId,
    TableAudioEvent,
    TablePresenceOpen,
    TablePresenceReport,
    TableRevealSnapshotEvent,
)


def _slots(snapshot):
    assert snapshot is not None
    frame = snapshot.frames[1]
    assert isinstance(frame, TableRevealSnapshotEvent)
    return {slot.slot: slot for slot in frame.slots}


@needs_db
def test_one_batch_matches_the_snapshot_gate_and_private_changes_are_invisible_to_screens(dsn: str) -> None:
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    other_campaign = _campaign(world, owner=world.other_owner)
    session = _session(world, campaign)
    other_session = _session(world, other_campaign, owner=world.other_owner)
    confirmed = _seat(world, campaign, "confirmed", world.players[0])
    accepted = _seat(world, campaign, "accepted", world.players[1])
    _seat(world, campaign, "removed", world.players[2])
    _seat(world, other_campaign, "confirmed", world.players[3])
    with world.db.transaction() as unit:
        screen, _ = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)

    def viewer(account: int) -> TableStreamWatch:
        seat = {world.players[0]: confirmed, world.players[1]: accepted}.get(account)
        return TableStreamWatch(campaign, session.id, session.link_generation, account_id=account, participant_id=seat)

    watched_screen = TableStreamWatch(campaign, session.id, session.link_generation, grant_id=screen.id)
    watches = [
        viewer(world.players[2]),
        viewer(world.owner),
        viewer(world.players[0]),
        viewer(world.players[1]),
        watched_screen,
        viewer(world.players[3]),
        replace(watched_screen, campaign_id=other_campaign),
        replace(watched_screen, campaign_id=other_campaign, session_id=other_session.id),
        replace(watched_screen, grant_id=ident.new_id(ident.TABLE_CREDENTIAL)),
        replace(viewer(world.owner), generation=session.link_generation + 1),
        viewer(world.owner),
    ]
    with world.db.transaction() as unit:
        lore = world.documents.create(
            unit, campaign, doc_type=DocumentTypeId.LORE, type_version=1,
            data={"name": "Bell Tower Almanac"}, author=Author.GM,
        )
        pg(unit).conn.execute(
            "UPDATE campaign.document_versions SET bibliography = %s::jsonb "
            "WHERE document_id = %s AND number = %s",
            (json.dumps([{"n": 2, "book": "Private bibliography canary", "chapter": None,
                          "section": None, "page": 8}]), lore.id, lore.version.number),
        )
        assert world.documents.get(unit, campaign, lore.id).bibliography[0]["book"] == "Private bibliography canary"
        world.documents.seal(unit, campaign, lore.id)
    shared = lore.id
    private = _document(world, campaign)
    _write(world, campaign, session.id, shared, TableTarget(), mask=("name",))

    async def scenario() -> None:
        db = Database(dsn, PoolSettings(sync_max=0, async_max=2))
        reader = TableStreamReads(db)
        try:
            before = await reader.snapshots(watches, now=datetime.now(UTC))
            _write(world, campaign, session.id, private, _parts(confirmed), mask=("qualifier",))
            moment = datetime.now(UTC)
            after = await reader.snapshots(watches, now=moment)
        finally:
            await db.aclose()
        assert [after[i] for i in (0, 5, 6, 7, 8, 9)] == [None] * 6
        old = TableReads(world.db, world.reveals, world.documents)
        for index in (1, 2, 3, 4, 10):
            watch = watches[index]
            assert after[index] == old.snapshot(
                campaign, now=moment, account_id=watch.account_id, grant_id=watch.grant_id
            )
            serialized = after[index].model_dump_json()
            assert "Bell Tower Almanac" in serialized
            assert "Private bibliography canary" not in serialized and "bibliography" not in serialized
        assert before[1] == after[1] == after[10]
        assert before[3] == after[3]
        assert before[4].model_dump_json() == after[4].model_dump_json()
        assert "Harbourmistress" in after[2].model_dump_json()
        assert "Harbourmistress" not in after[1].model_dump_json()
        assert "voice" not in after[2].model_dump_json()
        assert session.id not in after[2].model_dump_json()
        assert confirmed not in after[2].model_dump_json()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@needs_db
def test_reads_stop_confirmation_removal_revoke_rotation_and_expiry_from_current_rows(dsn: str) -> None:
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    session = _session(world, campaign)
    seat = _seat(world, campaign, "accepted", world.players[0])
    shared = _document(world, campaign)
    private = _document(world, campaign)
    _write(world, campaign, session.id, shared, TableTarget())
    _write(world, campaign, session.id, private, _parts(seat), mask=("qualifier",))
    with world.db.transaction() as unit:
        screen, _ = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
    confirmed = TableStreamWatch(campaign, session.id, session.link_generation,
                                 account_id=world.players[0], participant_id=seat)
    guest = TableStreamWatch(campaign, session.id, session.link_generation, grant_id=screen.id)
    owner = replace(confirmed, account_id=world.owner, participant_id=None)

    async def scenario() -> None:
        db = Database(dsn, PoolSettings(sync_max=0, async_max=1))
        reader = TableStreamReads(db)

        async def read():
            return await reader.snapshots([confirmed, guest, owner], now=datetime.now(UTC))

        try:
            initial = await read()
            assert set(_slots(initial[0])) == {"table"}
            assert _slots(initial[0])["table"].content is not None
            with world.db.transaction() as unit:
                assert world.participants.confirm(unit, campaign, seat)
            after_confirm = await read()
            assert _slots(after_confirm[0])["mine"].content is not None
            assert initial[1] == after_confirm[1]

            _clear(world, session.id, DocumentCopies(shared, EndReason.GM_STOP))
            stopped = await read()
            assert _slots(stopped[0])["table"].content is None
            assert _slots(stopped[0])["table"].seq == _slots(after_confirm[0])["table"].seq + 1
            assert _slots(stopped[0])["mine"] == _slots(after_confirm[0])["mine"]

            with world.db.transaction() as unit:
                assert world.participants.remove(unit, campaign, seat)
                assert world.sessions.revoke_screen(unit, campaign, screen.id, owner_id=world.owner)
            assert (await read())[:2] == [None, None]
            assert (await read())[2] is not None

            with world.db.transaction() as unit:
                rotated = world.sessions.rotate(unit, campaign, session.id, owner_id=world.owner, command_id=_command())
            assert rotated is not None
            fresh = replace(owner, generation=session.link_generation + 1)
            assert await read() == [None, None, TableStreamSignal.ROTATED]
            assert (await reader.snapshots([fresh], now=datetime.now(UTC)))[0] is not None
            assert await reader.snapshots([owner, fresh], now=session.expires_at) == [None, None]
            with world.db.transaction() as unit:
                assert world.sessions.end(unit, campaign, session.id, owner_id=world.owner)
            later = _session(world, campaign)
            assert later.id != session.id
            assert await reader.snapshots([owner, fresh], now=datetime.now(UTC)) == [None, None]
        finally:
            await db.aclose()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@needs_db
def test_one_async_statement_reads_sealed_values_without_waiting_for_row_locks(dsn: str) -> None:
    world = _pg_world(dsn)
    campaign = _campaign(world)
    session = _session(world, campaign)
    doc = _document(world, campaign)
    shown = _write(world, campaign, session.id, doc, TableTarget())
    owner = TableStreamWatch(campaign, session.id, session.link_generation, account_id=world.owner)

    async def scenario() -> None:
        async with await psycopg.AsyncConnection.connect(dsn, autocommit=True) as reader:
            statements = 0
            raw_rows = []

            class CountingConnection:
                async def execute(self, *arguments):
                    nonlocal statements
                    statements += 1
                    self.cursor = await reader.execute(*arguments)
                    return self

                async def fetchall(self):
                    nonlocal raw_rows
                    raw_rows = await self.cursor.fetchall()
                    return raw_rows

            class Db:
                @asynccontextmanager
                async def async_connection(self):
                    yield CountingConnection()

            with connect(dsn) as writer, writer.transaction():
                writer.execute("SELECT id FROM campaign.table_sessions WHERE id = %s FOR UPDATE", (session.id,))
                writer.execute(
                    "SELECT id FROM campaign.reveal_disclosures WHERE id = %s FOR UPDATE", (shown.disclosure.id,)
                )
                writer.execute(
                    "UPDATE campaign.document_versions SET data = '{\"name\": \"uncommitted\"}', sealed_at = NULL "
                    "WHERE document_id = %s",
                    (doc,),
                )
                async with reader.transaction():
                    await reader.execute("SET LOCAL lock_timeout = '200ms'")
                    read = await TableStreamReads(Db()).snapshots([owner, owner], now=datetime.now(UTC))
                assert read[0] == read[1]
                assert "Vashti" in read[0].model_dump_json()
                assert "uncommitted" not in read[0].model_dump_json()
                assert statements == 1
            (unsealed,) = await TableStreamReads(Db()).snapshots([owner], now=datetime.now(UTC))
            assert _slots(unsealed)["table"].content is None
            assert statements == 2
            with world.db.transaction() as unit:
                assert world.sessions.rotate(unit, campaign, session.id, owner_id=world.owner, command_id=_command())
            fresh = replace(owner, generation=owner.generation + 1)
            rotated, current = await TableStreamReads(Db()).snapshots([owner, fresh], now=datetime.now(UTC))
            assert rotated is TableStreamSignal.ROTATED and current is not None
            assert statements == 3 and [row[0] for row in raw_rows] == [1, 2]
            # PostgreSQL returned only the watch's ordinal. No slot, sequence, document
            # metadata, audio flag or handle for the rotated account crossed the DB boundary.
            assert all(value is None for value in raw_rows[0][1:])

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


def test_empty_and_oversized_batches_do_not_acquire_a_connection() -> None:
    campaign, session = ident.new_id(ident.CAMPAIGN), ident.new_id(ident.TABLE_SESSION)
    watch = TableStreamWatch(campaign, session, 1, account_id=1)
    reader = TableStreamReads(None)
    now = datetime.now(UTC)
    assert asyncio.run(reader.snapshots([], now=now)) == []
    with pytest.raises(ValueError, match="too many"):
        asyncio.run(reader.snapshots([watch] * 21, now=now))
    with pytest.raises(ValueError, match="one principal"):
        TableStreamWatch(campaign, session, 1)
    with pytest.raises(ValueError, match="one principal"):
        replace(watch, grant_id=ident.new_id(ident.TABLE_CREDENTIAL))


@needs_db
def test_every_listener_receives_only_opaque_wakeups_after_commit(dsn: str) -> None:
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    doc = _document(world, campaign)
    player = _seat(world, campaign, "accepted", world.players[0])
    now = datetime.now(UTC)
    channels = [SESSION_WAKEUP_CHANNEL, CAMPAIGN_WAKEUP_CHANNEL, CREDENTIAL_WAKEUP_CHANNEL]

    with connect(dsn) as first, connect(dsn) as second:
        listeners = (first, second)
        for listener in listeners:
            for channel in channels:
                listener.execute(sql.SQL("LISTEN {}").format(sql.Identifier(channel)))

        def received(expected):
            for listener in listeners:
                got = [(n.channel, n.payload) for n in listener.notifies(timeout=2, stop_after=len(expected))]
                assert got == expected

        def quiet():
            for listener in listeners:
                assert list(listener.notifies(timeout=0.1)) == []

        with world.db.transaction() as unit:
            session = world.sessions.start(
                unit, campaign, owner_id=world.owner, expires_at=now + timedelta(hours=2),
                command_id=_command(), now=now,
            )
            quiet()
        received([(SESSION_WAKEUP_CHANNEL, session.id), (CAMPAIGN_WAKEUP_CHANNEL, campaign)])

        params = {
            "campaign_id": campaign,
            "session_id": session.id,
            "document_id": doc,
            "version": 1,
            "targets": TableTarget(),
            "command_id": _command(),
            "mask": ("name",),
            "now": now,
        }
        with pytest.raises(RuntimeError, match="roll back"):
            with world.db.transaction() as unit:
                world.reveals.write(unit, **params)
                quiet()
                raise RuntimeError("roll back")
        quiet()
        with world.db.transaction() as unit:
            world.reveals.write(unit, **params)
        received([(SESSION_WAKEUP_CHANNEL, session.id)])
        scope = DocumentCopies(doc, EndReason.GM_STOP)
        assert _clear(world, session.id, scope)
        received([(SESSION_WAKEUP_CHANNEL, session.id)])
        assert not _clear(world, session.id, scope)
        quiet()

        with world.db.transaction() as unit:
            assert world.participants.confirm(unit, campaign, player)
        received([(CAMPAIGN_WAKEUP_CHANNEL, campaign)])
        with world.db.transaction() as unit:
            assert world.participants.remove(unit, campaign, player)
        received([(CAMPAIGN_WAKEUP_CHANNEL, campaign)])
        with world.db.transaction() as unit:
            screen, _ = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
            assert world.sessions.revoke_screen(unit, campaign, screen.id, owner_id=world.owner)
        received([(CREDENTIAL_WAKEUP_CHANNEL, screen.id)])

        with world.db.transaction() as unit:
            screen, secret = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
            assert world.sessions.leave(unit, ident.digest(secret), now=datetime.now(UTC))
        received([(CREDENTIAL_WAKEUP_CHANNEL, screen.id)])
        with world.db.transaction() as unit:
            assert world.sessions.rotate(unit, campaign, session.id, owner_id=world.owner, command_id=_command())
        received([(SESSION_WAKEUP_CHANNEL, session.id)])
        with world.db.transaction() as unit:
            assert world.sessions.end(unit, campaign, session.id, owner_id=world.owner)
        received([(SESSION_WAKEUP_CHANNEL, session.id)])


def _ready_ambience(dsn, campaign, owner, *, asset_number: int = 1, title: str = "Secret encounter"):
    asset = _asset_row("audio", "ready", n=asset_number, campaign_id=campaign)
    cue = ident.new_id(ident.CUE)
    with connect(dsn) as conn:
        _insert_asset(conn, asset)
        conn.execute(
            "INSERT INTO campaign.audio_cues (id, campaign_id, asset_id, created_by, command_id, title, kind, "
            "created_at, updated_at) VALUES (%s,%s,%s,%s,%s,%s,'ambience',now(),now())",
            (cue, campaign, asset["id"], owner, _command(), title),
        )
    return asset, cue


@needs_db
def test_campaign_archive_clears_player_audio_and_restore_cannot_revive_it(dsn: str) -> None:
    world = _pg_world(dsn, fill=True)
    served = _serve(world)
    campaign = _campaign(world)
    session = _session(world, campaign)
    _, cue = _ready_ambience(dsn, campaign, world.owner)
    reader = TableReads(world.db, world.reveals, world.documents)
    now = datetime.now(UTC)
    with world.db.transaction() as unit:
        screen, _ = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
        cue_playback.play(pg(unit), campaign, session.id, world.owner, CuePlayRequest(
            schema_version=1, command_id=_command(), cue_id=cue, audio_epoch=0, loop=True,
        ), now)

    def ambience():
        picture, context = reader.snapshot_with_context(campaign, grant_id=screen.id, now=now)
        assert picture is not None
        if context is None:
            assert all(not isinstance(f, TableAudioEvent) for f in picture.frames)
            return None
        return next(f for f in picture.frames if isinstance(f, TableAudioEvent) and f.slot == "ambience")

    active = ambience()
    assert active.playing is not None
    for operation in (archive_step_one, archive_step_two, restore):
        operation(served.db, served.stores, campaign_id=campaign, owner_id=world.owner, now=now)
        cleared = ambience()
        if operation is archive_step_two:
            assert cleared is None
        else:
            assert cleared.seq > active.seq and cleared.playing is None


@needs_db
def test_two_instances_deliver_reveals_audio_stops_and_end_without_leaking_a_private_frame(dsn: str) -> None:
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    session = _session(world, campaign)
    seat = _seat(world, campaign, "confirmed", world.players[0])
    shared, private = _document(world, campaign), _document(world, campaign)
    _write(world, campaign, session.id, shared, TableTarget())
    with world.db.transaction() as unit:
        screen, _ = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
    asset, cue = _ready_ambience(dsn, campaign, world.owner)

    async def scenario() -> None:
        db_a, db_b = (Database(dsn, PoolSettings(sync_max=0, async_max=1)) for _ in range(2))
        listen = partial(listen_table_wakeups, dsn)
        # Keep fallback polling beyond the assertion deadline to prove delivery
        # came from notifications, even though the two hubs share no process state.
        a = TableFanout(TableStreamReads(db_a), listen, poll_s=8, heartbeat_s=0.2)
        b = TableFanout(TableStreamReads(db_b), listen, poll_s=8, heartbeat_s=0.2)
        player = a.stream(TableStreamWatch(campaign, session.id, session.link_generation,
                                           account_id=world.players[0], participant_id=seat))
        guest = b.stream(TableStreamWatch(campaign, session.id, session.link_generation, grant_id=screen.id))

        async def next_event(stream):
            while (frame := await anext(stream)).startswith(b":"):
                pass
            return frame

        async def next_for_both(prefix: bytes):
            frames = await asyncio.wait_for(asyncio.gather(next_event(player), next_event(guest)), 3)
            assert all(frame.startswith(prefix) for frame in frames)
            return frames

        try:
            await next_for_both(b"event: session")
            assert a.listening and b.listening
            first_player, first_guest = await next_for_both(b"event: snapshot")
            assert b'"mine"' in first_player and b'"mine"' not in first_guest
            for slot in ("ambience", "one_shot"):
                player_frame, guest_frame = await next_for_both(b"event: audio")
                assert player_frame == guest_frame
                assert json.loads(player_frame.splitlines()[1][6:]) == {
                    "schema_version": 1, "event": "audio", "slot": slot, "seq": 0, "playing": None,
                }
            await next_for_both(b"event: ready")
            assert await asyncio.wait_for(anext(guest), 1) == b": heartbeat\n\n"
            _write(world, campaign, session.id, private, _parts(seat), mask=("qualifier",))
            changed = await asyncio.wait_for(next_event(player), 1)
            assert changed.startswith(b"event: slot") and b"Harbourmistress" in changed
            assert await asyncio.wait_for(anext(guest), 1) == b": heartbeat\n\n"
            assert _clear(world, session.id, DocumentCopies(shared, EndReason.GM_STOP))
            stopped = await next_for_both(b"event: slot")
            assert stopped[0] == stopped[1] and b'"content":null' in stopped[0]
            started = datetime.now(UTC)
            with world.db.transaction() as unit:
                cue_playback.play(pg(unit), campaign, session.id, world.owner, CuePlayRequest(
                    schema_version=1, command_id=_command(), cue_id=cue, audio_epoch=session.audio_epoch, loop=True,
                ), started)
            player_frame, guest_frame = await next_for_both(b"event: audio")
            assert player_frame == guest_frame
            event = json.loads(player_frame.splitlines()[1][6:])
            assert event["slot"] == "ambience" and event["seq"] == 1
            assert event["playing"]["loop"] and len(event["playing"]["asset"]["handle"]) == 32
            for secret in (cue, asset["id"], campaign, session.id, "Secret encounter", asset["object_key"]):
                assert secret.encode() not in guest_frame
            refresh = TableReads(world.db, world.reveals, world.documents).snapshot(
                campaign, grant_id=screen.id, now=started + timedelta(seconds=23),
            )
            assert refresh is not None
            assert event in [frame.model_dump(mode="json") for frame in refresh.frames]
            with world.db.transaction() as unit:
                cue_playback.stop(pg(unit), campaign, session.id, world.owner, CueStopRequest(
                    schema_version=1, command_id=_command(), cue_id=cue,
                ), datetime.now(UTC))
            player_frame, guest_frame = await next_for_both(b"event: audio")
            assert player_frame == guest_frame
            assert json.loads(player_frame.splitlines()[1][6:]) == {
                "schema_version": 1, "event": "audio", "slot": "ambience", "seq": 2, "playing": None,
            }
            with world.db.transaction() as unit:
                assert world.sessions.end(unit, campaign, session.id, owner_id=world.owner)
            stopped = await next_for_both(b"event: inactive")
            assert stopped[0] == stopped[1]
            with pytest.raises(StopAsyncIteration):
                await anext(player)
            with pytest.raises(StopAsyncIteration):
                await anext(guest)
            assert not a.listening and not b.listening
        finally:
            await player.aclose()
            await guest.aclose()
            await a.close()
            await b.close()
            await db_a.aclose()
            await db_b.aclose()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@needs_db
def test_private_slot_changes_leave_unrelated_wire_transcripts_unchanged(dsn: str) -> None:
    """T-8 across two listeners, with raw wire frames and an entitled control."""
    world = _pg_world(dsn, fill=True)
    with connect(dsn) as conn:
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id = %s", (world.owner,))
    campaign = _campaign(world)
    session = _session(world, campaign)
    private_player, other_player, late_player = world.players[:3]
    private_seat = _seat(world, campaign, "confirmed", private_player)
    other_seat = _seat(world, campaign, "confirmed", other_player)
    shared = _document(world, campaign, name="Shared harbour chart")
    private = _document(world, campaign, name="Private chart first edition")
    _write(world, campaign, session.id, shared, TableTarget())
    with world.db.transaction() as unit:
        screen, _ = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)

    def watch(
        *, account_id: int | None = None, participant_id: str | None = None, grant_id: str | None = None,
    ) -> TableStreamWatch:
        return TableStreamWatch(
            campaign, session.id, session.link_generation,
            account_id=account_id, participant_id=participant_id, grant_id=grant_id,
        )

    async def scenario() -> None:
        pools = [Database(dsn, PoolSettings(sync_max=0, async_max=1)) for _ in range(2)]
        listen = partial(listen_table_wakeups, dsn)
        a, b = [TableFanout(TableStreamReads(pool), listen, poll_s=0.2, heartbeat_s=0.1) for pool in pools]
        tasks: list[asyncio.Task[None]] = []

        async def collect(hub: TableFanout, viewer: TableStreamWatch, data: asyncio.Queue[bytes]) -> None:
            async with aclosing(hub.stream(viewer)) as stream:
                async for frame in stream:
                    # Heartbeat comments have no data and their cadence depends on transport timing.
                    if not frame.startswith(b":"):
                        data.put_nowait(frame)

        def subscribe(hub: TableFanout, viewer: TableStreamWatch) -> asyncio.Queue[bytes]:
            queue: asyncio.Queue[bytes] = asyncio.Queue()
            tasks.append(asyncio.create_task(collect(hub, viewer, queue)))
            return queue

        async def through(queue: asyncio.Queue[bytes], prefix: bytes, text: bytes = b"") -> list[bytes]:
            frames = []
            async with asyncio.timeout(6):
                while True:
                    frame = await queue.get()
                    frames.append(frame)
                    if frame.startswith(prefix) and text in frame:
                        return frames

        viewers = (
            (a, watch(account_id=other_player, participant_id=other_seat)),
            (b, watch(account_id=world.owner)),
            (b, watch(grant_id=screen.id)),
        )
        try:
            treatment = [subscribe(hub, viewer) for hub, viewer in viewers]
            entitled = subscribe(a, watch(account_id=private_player, participant_id=private_seat))
            opening = await asyncio.gather(*(through(queue, b"event: ready\n") for queue in treatment))
            await through(entitled, b"event: ready\n")
            assert a.listening and b.listening
            assert all(b"Shared harbour chart" in b"".join(frames) for frames in opening)

            _write(world, campaign, session.id, private, _parts(private_seat))
            shown = await through(entitled, b"event: slot\n", b"Private chart first edition")
            assert len(shown) == 1 and b'"slot":"mine"' in shown[0]
            _edit(world, campaign, private, {"name": "Private chart second edition"})
            with world.db.transaction() as unit:
                sealed = world.documents.seal(unit, campaign, private)
                assert sealed is not None and sealed.version.number == 2
            _write(world, campaign, session.id, private, _parts(private_seat), version=2)
            updated = await through(entitled, b"event: slot\n", b"Private chart second edition")
            assert len(updated) == 1 and b'"slot":"mine"' in updated[0]
            assert _clear(world, session.id, DocumentCopies(private, EndReason.GM_STOP))
            private_stop = await through(entitled, b"event: slot\n", b'"content":null')
            assert len(private_stop) == 1 and b'"slot":"mine"' in private_stop[0]
            with world.db.transaction() as unit:
                assert world.participants.remove(unit, campaign, private_seat)
            assert len(await through(entitled, b"event: inactive\n")) == 1
            _seat(world, campaign, "confirmed", late_player)
            joined = TableReads(world.db, world.reveals, world.documents).snapshot(
                campaign, account_id=late_player, now=datetime.now(UTC),
            )
            assert set(_slots(joined)) == {"table", "mine"}

            # Fresh controls see the same opening picture after the private activity.
            controls = [subscribe(hub, viewer) for hub, viewer in viewers]
            replay = await asyncio.gather(*(through(queue, b"event: ready\n") for queue in controls))
            assert replay == opening

            # The treatment streams kept recording during the private writes. A
            # public Stop marks the end of that interval without a timing-based silence check.
            queues = treatment + controls
            assert _clear(world, session.id, DocumentCopies(shared, EndReason.GM_STOP))
            public_stops = await asyncio.gather(*(
                through(queue, b"event: slot\n", b'"slot":"table"') for queue in queues
            ))
            assert public_stops[:3] == public_stops[3:]
            assert all(len(frames) == 1 and b'"content":null' in frames[0] for frames in public_stops)
            with world.db.transaction() as unit:
                assert world.sessions.end(unit, campaign, session.id, owner_id=world.owner)
            ended = await asyncio.gather(*(through(queue, b"event: inactive\n") for queue in queues))
            assert ended[:3] == ended[3:] and all(len(frames) == 1 for frames in ended)
            await asyncio.wait_for(asyncio.gather(*tasks), timeout=6)
            assert all(queue.empty() for queue in queues)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            await a.close()
            await b.close()
            for pool in pools:
                await pool.aclose()
            world.db.close()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@needs_db
def test_rotation_only_reconnects_the_original_live_account_standing_across_instances(dsn: str) -> None:
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    session = _session(world, campaign)
    confirmed, accepted, removed, replaced = world.players[:4]
    seats = {user: _seat(world, campaign, "accepted" if user == accepted else "confirmed", user)
             for user in (confirmed, accepted, removed, replaced)}
    doc, private = _document(world, campaign), _document(world, campaign)
    _write(world, campaign, session.id, doc, TableTarget())
    _, cue = _ready_ambience(dsn, campaign, world.owner)
    with world.db.transaction() as unit:
        screen, _ = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
        cue_playback.play(pg(unit), campaign, session.id, world.owner, CuePlayRequest(
            schema_version=1, command_id=_command(), cue_id=cue, audio_epoch=session.audio_epoch, loop=True,
        ), datetime.now(UTC))

    async def event(stream):
        async with asyncio.timeout(3):
            while (frame := await anext(stream)).startswith(b":"):
                pass
        return json.loads(frame.splitlines()[1][6:])

    async def picture(stream):
        frames = [await event(stream) for _ in range(5)]
        assert [f["event"] for f in frames] == ["session", "snapshot", "audio", "audio", "ready"]
        return frames

    async def scenario() -> None:
        async with AsyncExitStack() as cleanup:
            hubs = []
            for _ in range(2):
                db = Database(dsn, PoolSettings(sync_max=0, async_max=2))
                cleanup.push_async_callback(db.aclose)
                fan = TableFanout(TableStreamReads(db), partial(listen_table_wakeups, dsn), poll_s=20, heartbeat_s=.2)
                hub = TableStreams(TableAdmission(db), fan)
                hubs.append(hub)
                cleanup.push_async_callback(hub.close)

            async def admit(instance, account, grant=None):
                lease = await hubs[instance].admission.open(
                    campaign, account_id=account, grant_id=grant, now=datetime.now(UTC),
                )
                assert lease is not None
                return await cleanup.enter_async_context(aclosing(hubs[instance].bytes(lease)))

            users = (world.owner, confirmed, accepted, removed, replaced, None)
            tabs = [await admit(i % 2, user, screen.id if user is None else None) for i, user in enumerate(users)]
            initial = await asyncio.gather(*(picture(tab) for tab in tabs))
            old_handle = initial[0][2]["playing"]["asset"]["handle"]
            assert all(pic[2]["playing"]["asset"]["handle"] == old_handle for pic in initial)
            assert all("Vashti" in json.dumps(pic[1]) for pic in initial)

            # Commit the removals, the replacement for the very same account, Rotate, and a new
            # reveal and cue together: neither listener can observe an intermediate standing.
            with world.db.transaction() as unit:
                for user in (removed, replaced):
                    world.participants.remove(unit, campaign, seats[user])
                new_seat = world.participants.add(unit, campaign, alias="Replacement").id
                world.participants.offer(unit, campaign, new_seat, user_id=replaced)
                world.participants.accept(unit, campaign, new_seat, user_id=replaced)
                world.participants.confirm(unit, campaign, new_seat)
                rotated = world.sessions.rotate(unit, campaign, session.id, owner_id=world.owner, command_id=_command())
                assert rotated is not None
                for document, target, mask in (
                    (doc, TableTarget(), ("qualifier",)), (private, _parts(seats[confirmed]), ("voice",)),
                ):
                    world.reveals.write(
                        unit, campaign_id=campaign, session_id=session.id, document_id=document, version=1,
                        command_id=_command(), targets=target, mask=mask, now=datetime.now(UTC),
                    )
                cue_playback.play(pg(unit), campaign, session.id, world.owner, CuePlayRequest(
                    schema_version=1, command_id=_command(), cue_id=cue, audio_epoch=rotated.session.audio_epoch,
                    loop=True,
                ), datetime.now(UTC))

            expected = ["reconnect"] * 3 + ["inactive"] * 3
            terminals = await asyncio.gather(*(event(tab) for tab in tabs))
            assert terminals == [{"schema_version": 1, "event": disposition} for disposition in expected]
            for tab in tabs:
                with pytest.raises(StopAsyncIteration):
                    await anext(tab)
            with connect(dsn) as conn:
                assert conn.execute("SELECT count(*) FROM campaign.table_stream_connections").fetchone() == (0,)

            # Reopen each continuing account on the other service. A polling client gets
            # exactly the same fresh, audience-scoped frames as a new stream.
            reader = TableReads(world.db, world.reveals, world.documents)
            for i, user in enumerate(users[:3]):
                fresh = await picture(await admit(1 - i % 2, user))
                polled = reader.snapshot(campaign, account_id=user, now=datetime.now(UTC))
                assert polled is not None and fresh == [f.model_dump(mode="json") for f in polled.frames]
                assert "Harbourmistress" in json.dumps(fresh[1])
                assert ("voice" in json.dumps(fresh[1])) == (user == confirmed)
                assert "Vashti" not in json.dumps(fresh)
                assert fresh[2]["playing"]["asset"]["handle"] != old_handle
            assert reader.snapshot(campaign, grant_id=screen.id, now=datetime.now(UTC)) is None
            assert reader.snapshot(campaign, account_id=removed, now=datetime.now(UTC)) is None

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@needs_db
def test_two_gm_instances_share_audio_updates_and_release_revoked_or_expired_streams(dsn: str) -> None:
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    session = _session(world, campaign)
    player = world.players[0]
    seat = _seat(world, campaign, "accepted", player)
    _, cue = _ready_ambience(dsn, campaign, world.owner)
    with connect(dsn) as conn:
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id IN (%s, %s)", (world.owner, world.other_owner))

    async def scenario() -> None:
        async with AsyncExitStack() as cleanup:
            hubs = []
            fans = []
            tabs = []
            now = datetime.now(UTC)
            for presence in (False, True):
                db = Database(dsn, PoolSettings(sync_max=0, async_max=2))
                cleanup.push_async_callback(db.aclose)
                fan = TableFanout(TableStreamReads(db), partial(listen_table_wakeups, dsn), poll_s=20, heartbeat_s=.2)
                fans.append(fan)
                table = TableStreams(TableAdmission(db), fan)
                cleanup.push_async_callback(table.close)
                gm = GmStreams(GmAdmission(db), GmReads(db), table, poll_s=20, heartbeat_s=.2)
                cleanup.push_async_callback(gm.close)
                hubs.append(gm)
                assert await gm.admission.open(campaign, account_id=world.other_owner, now=now) is None
                assert await gm.snapshot(campaign, account_id=world.players[0], now=now) is None
                lease = await gm.admission.open(campaign, account_id=world.owner, now=now)
                assert lease is not None
                tabs.append(await cleanup.enter_async_context(aclosing(
                    gm.bytes(lease, auth_expires_at=now + timedelta(hours=1), include_presence=presence),
                )))

            async def read(tab):
                async with asyncio.timeout(4):
                    while (frame := await anext(tab)).startswith(b":"):
                        pass
                return json.loads(frame.splitlines()[1][6:])

            async def until(tab, matches):
                async with asyncio.timeout(4):
                    while True:
                        frame = await read(tab)
                        if matches(frame):
                            return frame

            opening = await hubs[0].snapshot(campaign, account_id=world.owner, now=now)
            assert opening is not None
            with connect(dsn) as conn:
                assert conn.execute("SELECT count(*) FROM campaign.gm_stream_connections").fetchone() == (2,)
            for tab, presence in zip(tabs, (False, True), strict=True):
                expected = [f for f in opening.frames if presence or f.event != "presence"]
                frames = [await read(tab) for _ in expected]
                assert frames == [frame.model_dump(mode="json") for frame in expected]
                assert [f["slot"] for f in frames if f["event"] == "audio"] == ["ambience", "one_shot"]
                assert frames[-1]["event"] == "ready"
            async with asyncio.timeout(4):
                while not all(fan.listening for fan in fans):
                    await asyncio.sleep(.02)

            _, context = TableReads(world.db, world.reveals, world.documents).snapshot_with_context(
                campaign, account_id=player, now=now,
            )
            with world.db.transaction() as unit:
                opened = table_presence.apply(pg(unit), campaign, account_id=player, grant_id=None, now=now,
                    body=TablePresenceOpen(schema_version=1, action="open", page_id=str(uuid4()), context=context))
                table_presence.apply(pg(unit), campaign, account_id=player, grant_id=None, now=now,
                    body=TablePresenceReport(schema_version=1, action="report", registration=opened.registration,
                                             revision=1, state="idle", playing_handles=[]))
            update = await read(tabs[1])
            assert update["event"] == "presence"
            assert [(p["participant_id"], p["audio"]) for p in update["participants"]] == [(seat, "idle")]
            assert await asyncio.wait_for(anext(tabs[0]), 1) == b": heartbeat\n\n"

            def heard(frame):
                return frame["event"] == "audio" and frame["slot"] == "ambience"

            with world.db.transaction() as unit:
                cue_playback.play(pg(unit), campaign, session.id, world.owner, CuePlayRequest(
                    schema_version=1, command_id=_command(), cue_id=cue, audio_epoch=0, loop=True,
                ), datetime.now(UTC))
            first, second = await asyncio.gather(*(until(tab, heard) for tab in tabs))
            assert first == second and first["playing"]["cue_id"] == cue
            assert first["playing"]["title"] == "Secret encounter" and first["audio_epoch"] == 1
            idle = await gm.snapshot(campaign, account_id=world.owner, now=session.expires_at)
            assert idle is not None and [frame.event for frame in idle.frames] == ["ready"]
            with world.db.transaction() as unit:
                cue_playback.stop(pg(unit), campaign, session.id, world.owner, CueStopRequest(
                    schema_version=1, command_id=_command(), cue_id=None,
                ), datetime.now(UTC))
            first, second = await asyncio.gather(*(until(tab, heard) for tab in tabs))
            assert first == second and first["playing"] is None and first["audio_epoch"] == 2

            with connect(dsn) as conn:
                conn.execute("UPDATE auth.users SET role = 'player' WHERE id = %s", (world.owner,))
                conn.execute("SELECT pg_notify(%s, %s)", (SESSION_WAKEUP_CHANNEL, session.id))
            await asyncio.gather(*(until(tab, lambda f: f["event"] == "reconnect") for tab in tabs))
            for tab in tabs:
                with pytest.raises(StopAsyncIteration):
                    await anext(tab)
            assert await gm.snapshot(campaign, account_id=world.owner, now=now) is None
            with connect(dsn) as conn:
                assert conn.execute("SELECT count(*) FROM campaign.gm_stream_connections").fetchone() == (0,)
                conn.execute("UPDATE auth.users SET role = 'dm' WHERE id = %s", (world.owner,))
            lease = await gm.admission.open(campaign, account_id=world.owner, now=now)
            assert lease is not None
            async with aclosing(gm.bytes(lease, auth_expires_at=now - timedelta(seconds=1))) as expired:
                assert (await read(expired))["event"] == "reconnect"
                with pytest.raises(StopAsyncIteration):
                    await anext(expired)
            with connect(dsn) as conn:
                assert conn.execute("SELECT count(*) FROM campaign.gm_stream_connections").fetchone() == (0,)

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@needs_db
def test_distributed_admission_caps_different_tables_even_under_concurrent_requests(dsn: str) -> None:
    world = _pg_world(dsn)
    owners = (world.owner, world.other_owner, world.players[0], world.players[1])
    offers = []
    for owner in owners:
        campaign = _campaign(world, owner=owner)
        session = _session(world, campaign, owner=owner)
        offers.append((campaign, owner, None))
        for _ in range(4):
            with world.db.transaction() as unit:
                grant, _ = world.sessions.mint_screen(unit, campaign, session.id, owner_id=owner)
            offers.append((campaign, None, grant.id))

    async def scenario() -> None:
        dbs = [Database(dsn, PoolSettings(sync_max=0, async_max=3)) for _ in range(2)]
        instances = [TableAdmission(db) for db in dbs]
        try:
            now = datetime.now(UTC)
            replies = await asyncio.gather(*[
                instances[i % 2].open(campaign, account_id=account, grant_id=grant, now=now)
                for i, (campaign, account, grant) in enumerate(offers)
            ], return_exceptions=True)
            assert sum(isinstance(reply, StreamLease) for reply in replies) == TABLE_STREAM_LIMIT == 16
            assert sum(isinstance(reply, TableFull) for reply in replies) == len(offers) - TABLE_STREAM_LIMIT
            with connect(dsn) as conn:
                assert conn.execute("SELECT count(*) FROM campaign.table_stream_connections").fetchone() == (16,)
            accepted = next(i for i, reply in enumerate(replies) if isinstance(reply, StreamLease))
            lease = replies[accepted]
            assert isinstance(lease, StreamLease)
            await instances[1 - accepted % 2].release(lease)
            denied = next(i for i, reply in enumerate(replies) if isinstance(reply, TableFull))
            campaign, account, grant = offers[denied]
            with pytest.raises(TableFull):
                await instances[denied % 2].open(campaign, account_id=account, grant_id=grant, now=now)
            await instances[accepted % 2].release(lease)
            assert await instances[denied % 2].open(campaign, account_id=account, grant_id=grant, now=now) is not None
        finally:
            for db in dbs:
                await db.aclose()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@needs_db
def test_admission_rechecks_identity_and_enforces_principal_session_and_lease_limits(dsn: str) -> None:
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    foreign = _campaign(world, owner=world.other_owner)
    session = _session(world, campaign)
    _session(world, foreign, owner=world.other_owner)
    _seat(world, campaign, "accepted", world.players[0])
    _seat(world, campaign, "offered", world.players[1])
    screens = []
    for _ in range(4):
        with world.db.transaction() as unit:
            grant, _ = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
            screens.append(grant.id)

    async def scenario() -> None:
        db = Database(dsn, PoolSettings(sync_max=0, async_max=2))
        admission = TableAdmission(db)
        now = datetime.now(UTC)

        async def admit(*, account=None, grant=None, at=now):
            return await admission.open(campaign, account_id=account, grant_id=grant, now=at)

        try:
            assert await admit(account=world.players[1]) is None
            assert await admit(account=world.other_owner) is None
            assert await admission.open(foreign, account_id=None, grant_id=screens[0], now=now) is None
            owner = await admit(account=world.owner)
            assert owner is not None and owner.watch.session_id == session.id
            assert owner.session_expires_at == session.expires_at
            accepted = await admit(account=world.players[0])
            assert accepted is not None and accepted.session_expires_at == session.expires_at
            for _ in range(2):
                assert await admit(account=world.players[0]) is not None
            with pytest.raises(TableFull):
                await admit(account=world.players[0])
            for screen_id in (*screens, screens[0], screens[0], screens[1], screens[1]):
                screen = await admit(grant=screen_id)
                assert screen is not None and screen.session_expires_at == session.expires_at
            with pytest.raises(TableFull):
                await admit(grant=screens[2])
            assert await admission.renew(owner, now=now + timedelta(seconds=15))
            fresh = now + LEASE_EXPIRY
            assert not await admission.renew(accepted, now=fresh)
            new = await admit(grant=screens[3], at=fresh)
            assert new is not None and new.id != accepted.id
            await admission.release(accepted)
            assert await admission.renew(new, now=fresh)
            assert await admission.renew(owner, now=fresh)
            assert await admit(account=world.owner, at=session.expires_at) is None
            with world.db.transaction() as unit:
                assert world.sessions.revoke_screen(unit, campaign, screens[3], owner_id=world.owner)
            assert await admit(grant=screens[3], at=fresh) is None
        finally:
            await db.aclose()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@needs_db
def test_replacing_a_table_at_the_same_generation_closes_both_old_streams(dsn: str) -> None:
    """T-20: a newly live session cannot inherit an earlier session's streams."""
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    original = _session(world, campaign)
    player = world.players[0]
    _seat(world, campaign, "confirmed", player)
    before = _document(world, campaign, name="Original lighthouse handout")
    after = _document(world, campaign, name="Replacement lighthouse handout")
    _write(world, campaign, original.id, before, TableTarget())
    with world.db.transaction() as unit:
        screen, _ = world.sessions.mint_screen(unit, campaign, original.id, owner_id=world.owner)

    async def data_frame(stream):
        async with asyncio.timeout(5):
            while (frame := await anext(stream)).startswith(b":"):
                pass
        return frame

    async def opening_picture(stream, title: bytes) -> None:
        frames = [await data_frame(stream) for _ in range(5)]
        assert [frame.splitlines()[0] for frame in frames] == [
            b"event: session", b"event: snapshot", b"event: audio", b"event: audio", b"event: ready",
        ]
        assert title in frames[1]

    async def scenario() -> None:
        async with AsyncExitStack() as cleanup:
            listeners = []
            hubs = []
            for _ in range(2):
                db = Database(dsn, PoolSettings(sync_max=0, async_max=2))
                cleanup.push_async_callback(db.aclose)
                # Make the test depend on wakeups within its assertion timeout.
                fanout = TableFanout(
                    TableStreamReads(db), partial(listen_table_wakeups, dsn), poll_s=20, heartbeat_s=0.2,
                )
                hub = TableStreams(TableAdmission(db), fanout)
                cleanup.push_async_callback(hub.close)
                listeners.append(fanout)
                hubs.append(hub)

            async def admit(hub, *, account=None, grant=None):
                lease = await hub.admission.open(
                    campaign, account_id=account, grant_id=grant, now=datetime.now(UTC),
                )
                assert lease is not None
                stream = await cleanup.enter_async_context(aclosing(hub.bytes(lease)))
                return lease, stream

            player_lease, player_stream = await admit(hubs[0], account=player)
            screen_lease, screen_stream = await admit(hubs[1], grant=screen.id)
            assert player_lease.watch.session_id == screen_lease.watch.session_id == original.id
            await asyncio.gather(*(
                opening_picture(stream, b"Original lighthouse handout")
                for stream in (player_stream, screen_stream)
            ))
            assert all(listener.listening for listener in listeners)

            # All three writes commit before control returns to either listener.
            # They cannot observe an intermediate period with no live session.
            with world.db.transaction() as unit:
                assert world.sessions.end(unit, campaign, original.id, owner_id=world.owner)
            replacement = _session(world, campaign)
            assert replacement.id != original.id
            assert replacement.link_generation == original.link_generation == 1
            _write(world, campaign, replacement.id, after, TableTarget())

            expected = b'event: inactive\ndata: {"schema_version":1,"event":"inactive"}\n\n'
            assert await asyncio.gather(data_frame(player_stream), data_frame(screen_stream)) == [expected, expected]
            for stream in (player_stream, screen_stream):
                with pytest.raises(StopAsyncIteration):
                    await data_frame(stream)
            assert all(listener.stream_count == 0 for listener in listeners)
            with connect(dsn) as conn:
                assert conn.execute(
                    "SELECT lease_id FROM campaign.table_stream_connections WHERE lease_id IN (%s, %s)",
                    (player_lease.id, screen_lease.id),
                ).fetchall() == []

            assert await hubs[0].admission.open(
                campaign, account_id=None, grant_id=screen.id, now=datetime.now(UTC),
            ) is None
            fresh_lease, fresh_stream = await admit(hubs[1], account=player)
            assert fresh_lease.watch.session_id == replacement.id
            await opening_picture(fresh_stream, b"Replacement lighthouse handout")

    try:
        asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)
    finally:
        world.db.close()


@needs_db
@pytest.mark.parametrize("document_type", list(DocumentTypeId))
def test_admitted_stream_frames_keep_each_document_inside_its_mask(
    leak_capture: LeakCapture, canary_world: CanaryWorld, dsn: str,
    request: pytest.FixtureRequest, document_type: DocumentTypeId,
) -> None:
    """T-1 and T-23 across actual admissions, both listeners, and raw SSE bytes."""
    world = _pg_world(dsn, fill=True)
    request.addfinalizer(world.db.close)
    with connect(dsn) as conn:
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id = %s", (world.owner,))
    campaign = _campaign(world)
    session = _session(world, campaign)
    recipient, other = world.players[:2]
    seat = _seat(world, campaign, "confirmed", recipient)
    _seat(world, campaign, "confirmed", other)
    with world.db.transaction() as unit:
        screen, _ = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)

    def save(doc: CanaryDocument, asset_number: int) -> str:
        data = dict(doc.data)
        portrait = data.get("portrait")
        if isinstance(portrait, dict):
            asset = _asset_row("image", "ready", n=asset_number, campaign_id=campaign)
            with connect(dsn) as conn:
                _insert_asset(conn, asset)
            data["portrait"] = {**portrait, "asset_id": asset["id"]}
        return _doc_of(world, campaign, doc.doc_type, data)

    shared = canary_world.document(document_type)
    private = canary_world.document(document_type)
    shared_id, private_id = save(shared, 1), save(private, 2)
    _write(world, campaign, session.id, shared_id, TableTarget(), mask=("name",))
    _write(world, campaign, session.id, private_id, _parts(seat), mask=("qualifier",))
    shared_name = shared.field("name")
    old_private = private.field("qualifier")
    new_private = private.field("name")
    assert shared_name and old_private and new_private
    viewers = {
        "recipient": (0, recipient, None),
        "other": (1, other, None),
        "owner": (0, world.owner, None),
        "screen": (1, None, screen.id),
    }
    wire = {label: leak_capture.channel(label, audience=Audience.PLAYER) for label in viewers}

    async def scenario() -> None:
        async with AsyncExitStack() as cleanup:
            hubs = []
            for _ in range(2):
                db = Database(dsn, PoolSettings(sync_max=0, async_max=2))
                cleanup.push_async_callback(db.aclose)
                fanout = TableFanout(
                    TableStreamReads(db), partial(listen_table_wakeups, dsn), poll_s=20, heartbeat_s=0.2,
                )
                hub = TableStreams(TableAdmission(db), fanout)
                cleanup.push_async_callback(hub.close)
                hubs.append(hub)
            streams = {}
            for label, (index, account, grant) in viewers.items():
                hub = hubs[index]
                lease = await hub.admission.open(campaign, account_id=account, grant_id=grant, now=datetime.now(UTC))
                assert lease is not None
                streams[label] = await cleanup.enter_async_context(aclosing(hub.bytes(lease)))

            async def data_frame(label: str) -> bytes:
                async with asyncio.timeout(5):
                    while True:
                        frame = await anext(streams[label])
                        wire[label].publish(frame, topic="table")
                        if not frame.startswith(b":"):
                            return frame

            async def opening(label: str) -> None:
                frames = [await data_frame(label) for _ in range(5)]
                assert [frame.splitlines()[0] for frame in frames] == [
                    b"event: session", b"event: snapshot", b"event: audio", b"event: audio", b"event: ready",
                ]
                snapshot = json.loads(frames[1].splitlines()[1][6:])
                keys = {
                    slot["slot"]: [field["key"] for field in slot["content"]["fields"]]
                    for slot in snapshot["slots"] if slot["content"] is not None
                }
                expected = {"table": ["name"]}
                if label == "recipient":
                    expected["mine"] = ["qualifier"]
                assert keys == expected
                assert all(token.encode() in frames[1] for token in shared_name.tokens)
                assert all((token.encode() in frames[1]) == (label == "recipient") for token in old_private.tokens)

            await asyncio.gather(*(opening(label) for label in viewers))
            _write(world, campaign, session.id, private_id, _parts(seat), mask=("name",))
            changed = await data_frame("recipient")
            assert changed.startswith(b"event: slot\n") and b'"slot":"mine"' in changed
            change = json.loads(changed.splitlines()[1][6:])
            assert [field["key"] for field in change["content"]["fields"]] == ["name"]
            assert all(token.encode() in changed for token in new_private.tokens)
            assert all(token.encode() not in changed for token in old_private.tokens)

            # The next shared event exposes any unexpected frame queued for an unrelated viewer.
            assert _clear(world, session.id, DocumentCopies(shared_id, EndReason.GM_STOP))
            stops = await asyncio.gather(*(data_frame(label) for label in viewers))
            assert all(frame == stops[0] for frame in stops)
            assert stops[0].startswith(b"event: slot\n") and b'"slot":"table"' in stops[0]
            assert b'"content":null' in stops[0]
            with world.db.transaction() as unit:
                assert world.sessions.end(unit, campaign, session.id, owner_id=world.owner)
            terminals = await asyncio.gather(*(data_frame(label) for label in viewers))
            assert terminals == [b'event: inactive\ndata: {"schema_version":1,"event":"inactive"}\n\n'] * len(viewers)
            for label in viewers:
                with pytest.raises(StopAsyncIteration):
                    await data_frame(label)

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)
    allowed = {
        label: shared_name | old_private | new_private if label == "recipient" else shared_name
        for label in viewers
    }
    leak_capture.assert_clean(visible=allowed, must_see=allowed)


@needs_db
def test_last_table_disconnect_lets_a_running_postgres_read_finish_cancelling(
    dsn: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """T-12: disconnect during a real read, then borrow from the same one-slot pool."""
    caplog.set_level(logging.WARNING, logger="psycopg")
    cancel_query = psycopg.AsyncConnection._try_cancel

    async def scenario() -> None:
        db = Database(dsn, PoolSettings(sync_max=0, async_max=1))
        cancel_started = asyncio.Event()
        allow_cancel = asyncio.Event()
        cancel_completed = asyncio.Event()

        async def controlled_cancel(connection, *, timeout):
            if connection.info.parameter_status("application_name") != "game-guide-ai:async":
                return await cancel_query(connection, timeout=timeout)
            # Pause at the real driver's cancel handshake so a second cancellation
            # from the disconnected request has a chance to interrupt it.
            cancel_started.set()
            await allow_cancel.wait()
            await cancel_query(connection, timeout=timeout)
            cancel_completed.set()

        class Reading(TableStreamReads):
            async def snapshots(self, watches, *, now):
                async with db.async_connection() as connection:
                    await connection.execute("SELECT pg_sleep(30)")
                return [None] * len(watches)

        monkeypatch.setattr(psycopg.AsyncConnection, "_try_cancel", controlled_cancel)
        fanout = TableFanout(Reading(db), partial(listen_table_wakeups, dsn))
        watch = TableStreamWatch("cmp_disconnect_test", "ses_disconnect_test", 1, account_id=1)
        disconnect = anyio.CancelScope()

        async def client() -> None:
            with disconnect:
                async with aclosing(fanout.stream(watch)) as frames:
                    await anext(frames)

        try:
            async with asyncio.timeout(6), await psycopg.AsyncConnection.connect(dsn, autocommit=True) as monitor:
                async with asyncio.TaskGroup() as tasks:
                    stream = tasks.create_task(client())
                    while True:
                        cursor = await monitor.execute(
                            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                            "WHERE application_name = 'game-guide-ai:async' AND wait_event = 'PgSleep')"
                        )
                        if await cursor.fetchone() == (True,):
                            break
                        await asyncio.sleep(0.01)
                    disconnect.cancel()
                    try:
                        await cancel_started.wait()
                        await anyio.wait_all_tasks_blocked()
                    finally:
                        allow_cancel.set()
                    await stream

                assert fanout.stream_count == 0
                async with db.async_connection() as connection:
                    assert await (await connection.execute("SELECT 42")).fetchone() == (42,)
                assert cancel_completed.is_set(), "the outer client cancellation interrupted the driver's cancel"
        finally:
            await fanout.close()
            await db.aclose()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)
    assert not any("error ignored in rollback" in record.getMessage() for record in caplog.records)


@needs_db
def test_admitted_streams_hide_additional_recipients_and_clear_a_disclosure_atomically(
    dsn: str, request: pytest.FixtureRequest,
) -> None:
    """ED-15 and REVEAL-24 across PostgreSQL stream admission, projection and Stop."""
    world = _pg_world(dsn, fill=True)
    request.addfinalizer(world.db.close)
    owners = [world.owner, world.other_owner]
    first, second = world.players[:2]
    campaigns = [_campaign(world, owner=owner) for owner in owners]
    sessions = [_session(world, campaign, owner=owner).id for campaign, owner in zip(campaigns, owners, strict=True)]
    seats = [(_seat(world, campaign, "confirmed", first), _seat(world, campaign, "confirmed", second))
             for campaign in campaigns]
    private_name = "Private harbour chart"
    private_docs = [_document(world, campaign, name=private_name) for campaign in campaigns]
    public_docs = [_document(world, campaign, name="Public harbour chart") for campaign in campaigns]
    for campaign, session, document in zip(campaigns, sessions, public_docs, strict=True):
        _write(world, campaign, session, document, TableTarget())

    viewers = {
        "single recipient": (0, first), "single peer": (0, second),
        "multiple first": (1, first), "multiple second": (1, second),
    }
    recipients = ("single recipient", "multiple first", "multiple second")
    transcripts: dict[str, list[bytes]] = {label: [] for label in viewers}

    async def scenario() -> None:
        async with AsyncExitStack() as cleanup:
            readers, hubs = [], []
            for _ in campaigns:
                db = Database(dsn, PoolSettings(sync_max=0, async_max=2))
                cleanup.push_async_callback(db.aclose)
                reader = TableStreamReads(db)
                fanout = TableFanout(reader, partial(listen_table_wakeups, dsn), poll_s=0.2, heartbeat_s=0.1)
                hub = TableStreams(TableAdmission(db), fanout)
                cleanup.push_async_callback(hub.close)
                readers.append(reader)
                hubs.append(hub)

            streams, watches = {}, {}
            for label, (index, account) in viewers.items():
                hub = hubs[index]
                lease = await hub.admission.open(campaigns[index], account_id=account, grant_id=None,
                                                 now=datetime.now(UTC))
                assert lease is not None
                streams[label] = await cleanup.enter_async_context(aclosing(hub.bytes(lease)))
                watches[label] = lease.watch

            async def data_frame(label: str) -> bytes:
                async with asyncio.timeout(6):
                    while True:
                        frame = await anext(streams[label])
                        if not frame.startswith(b":"):
                            transcripts[label].append(frame)
                            return frame

            async def ready(label: str) -> None:
                while not (await data_frame(label)).startswith(b"event: ready\n"):
                    pass
                assert b"Public harbour chart" in b"".join(transcripts[label])
                assert private_name.encode() not in b"".join(transcripts[label])

            await asyncio.gather(*(ready(label) for label in viewers))
            for index, targets in enumerate((seats[0][:1], seats[1])):
                _write(world, campaigns[index], sessions[index], private_docs[index], _parts(*targets))
            shown = await asyncio.gather(*(data_frame(label) for label in recipients))
            assert all(frame == shown[0] for frame in shown)
            assert shown[0].startswith(b"event: slot\n") and b'"slot":"mine"' in shown[0]
            assert private_name.encode() in shown[0]

            multi_watches = [watches[label] for label in recipients[1:]]
            with world.db.transaction() as unit:
                stopped = world.reveals.clear(
                    unit, sessions[1], DocumentCopies(private_docs[1], EndReason.GM_STOP), now=datetime.now(UTC),
                )
                assert len(stopped) == 1 and stopped[0].ended
                assert set(stopped[0].participant_ids) == set(seats[1])
                # The other database pool still sees both copies while Stop is uncommitted.
                async with asyncio.timeout(6):
                    before_commit = await readers[0].snapshots(multi_watches, now=datetime.now(UTC))
                assert all(_slots(picture)["mine"].content is not None for picture in before_commit)
            after_commit = await readers[0].snapshots(multi_watches, now=datetime.now(UTC))
            assert all(_slots(picture)["mine"].content is None for picture in after_commit)
            assert _clear(world, sessions[0], DocumentCopies(private_docs[0], EndReason.GM_STOP))

            clears = await asyncio.gather(*(data_frame(label) for label in recipients))
            assert all(frame == clears[0] for frame in clears)
            assert clears[0].startswith(b"event: slot\n") and b'"slot":"mine"' in clears[0]
            assert b'"content":null' in clears[0]

            for session, document, campaign, owner in zip(sessions, public_docs, campaigns, owners, strict=True):
                assert _clear(world, session, DocumentCopies(document, EndReason.GM_STOP))
                labels = [label for label, (index, _) in viewers.items() if campaigns[index] == campaign]
                public_clears = await asyncio.gather(*(data_frame(label) for label in labels))
                assert all(frame.startswith(b"event: slot\n") and b'"slot":"table"' in frame for frame in public_clears)
                with world.db.transaction() as unit:
                    assert world.sessions.end(unit, campaign, session, owner_id=owner)
            terminals = await asyncio.gather(*(data_frame(label) for label in viewers))
            assert all(frame.startswith(b"event: inactive\n") for frame in terminals)
            for label in viewers:
                with pytest.raises(StopAsyncIteration):
                    await data_frame(label)

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)
    assert transcripts[recipients[0]] == transcripts[recipients[1]] == transcripts[recipients[2]]
    assert transcripts["single peer"] == [
        frame for frame in transcripts["single recipient"]
        if not (frame.startswith(b"event: slot\n") and b'"slot":"mine"' in frame)
    ]
