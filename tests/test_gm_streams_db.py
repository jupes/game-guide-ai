"""The private GM stream's projection and its independent distributed permits."""

import asyncio
import json
from contextlib import aclosing, asynccontextmanager
from datetime import UTC, datetime, timedelta

import pytest
from _pg import connect, needs_db
from test_reveal_db import _campaign, _document, _parts, _pg_world, _seat, _serve, _session, _write
from test_reveal_db import dsn as dsn
from test_table_stream_reads_db import _ready_ambience

from service import cue_playback
from service.campaign_store import pg
from service.db import Database, PoolSettings
from service.gm_stream_admission import GmAdmission
from service.gm_stream_reads import GmReads, GmWatch
from service.gm_streams import GmStreams, _updates
from service.metrics import MetricPoint
from service.reveals import GmReveal
from service.reveals_api import _state_of
from service.table_admission import LEASE_EXPIRY, TableAdmission, TableFull
from service.table_fanout import RECONNECT_FRAME, TableFanout, listen_table_wakeups
from service.table_reads import TableStreamReads
from service.table_stream_events import SESSION_WAKEUP_CHANNEL
from service.table_streams import TableStreams
from service.workbench_contracts import CuePlayRequest

pytestmark = needs_db


def _dm(dsn, user):
    with connect(dsn) as conn:
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id = %s", (user,))


def test_private_snapshot_matches_the_gm_reveal_resource_and_checks_role_on_every_read(dsn):
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    _dm(dsn, world.owner)
    _dm(dsn, world.other_owner)
    served = _serve(world)
    owner, stranger = (GmWatch(campaign, user) for user in (world.owner, world.other_owner))

    async def scenario():
        db = Database(dsn, PoolSettings(sync_max=0, async_max=1))
        reads = GmReads(db)
        try:
            empty, denied = await reads.snapshots([owner, stranger], now=datetime.now(UTC))
            assert denied is None and [row.event for row in empty.frames] == ["ready"]
            session = _session(world, campaign)
            seat = _seat(world, campaign, "confirmed", world.players[0])
            held = _seat(world, campaign, "accepted", world.players[1])
            doc = _document(world, campaign)
            _write(world, campaign, session.id, doc, _parts(seat, held))
            with world.db.transaction() as unit:
                grant, _ = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
            with connect(dsn) as conn:
                conn.execute("UPDATE campaign.documents SET data = data || jsonb_build_object('name','Changed') "
                             "WHERE id = %s", (doc,))
            now = datetime.now(UTC)
            shown, denied = await reads.snapshots([owner, GmWatch(campaign, world.players[0])], now=now)
            assert denied is None
            assert [row.event for row in shown.frames] == ["session", "snapshot", "presence", "audio", "audio", "ready"]
            wire_session = shown.frames[0].session
            assert wire_session.screens[0].screen_id == grant.id and wire_session.session_id == session.id
            picture = served.reveals.picture(campaign, owner_id=world.owner, now=now)
            expected = _state_of(GmReveal(picture, served.reveals.stale_documents(campaign, picture)))
            actual = shown.frames[1].state
            assert actual == expected
            assert all(slot.live.stale_text for slot in actual.slots if slot.live)
            assert {slot.slot.participant_id: slot.live.pending_delivery for slot in actual.slots if slot.live} == {
                seat: False, held: True,
            }
            assert _updates(empty, shown) is None
            changed = shown.model_copy(deep=True)
            changed.frames[3].seq += 2
            assert _updates(shown, changed) is None
            with connect(dsn) as conn:
                conn.execute("UPDATE auth.users SET role = 'player' WHERE id = %s", (world.owner,))
            assert await reads.snapshots([owner], now=now) == [None]
            _dm(dsn, world.owner)
            with connect(dsn) as conn:
                conn.execute("UPDATE campaign.campaigns SET archived_at = now() WHERE id = %s", (campaign,))
            assert await reads.snapshots([owner], now=now) == [None]
        finally:
            await db.aclose()
            world.db.close()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


def test_four_reserved_permits_across_instances_and_expired_lease_cannot_release_replacement(dsn):
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    _dm(dsn, world.owner)
    other = _campaign(world, owner=world.other_owner)
    _dm(dsn, world.other_owner)
    session = _session(world, campaign)
    # Saturate all sixteen public permits so the reservation is proved in the
    # presence of actual existing rows on exactly the same database.
    now = datetime.now(UTC)
    with connect(dsn) as conn:
        conn.execute("INSERT INTO campaign.table_stream_connections "
                     "(permit,lease_id,instance_id,session_id,account_id,opened_at,last_seen_at) "
                     "SELECT n,gen_random_uuid(),gen_random_uuid(),%s,%s,%s,%s FROM generate_series(1,16) n",
                     (session.id, world.owner, now, now))

    async def scenario():
        db = Database(dsn, PoolSettings(sync_max=0, async_max=2))
        a, b = GmAdmission(db), GmAdmission(db)
        try:
            assert await b.open(campaign, account_id=world.players[0], now=now) is None
            leases = await asyncio.gather(*(a.open(campaign, account_id=world.owner, now=now) for _ in range(3)))
            with pytest.raises(TableFull):
                await b.open(campaign, account_id=world.owner, now=now)
            assert await b.open(other, account_id=world.other_owner, now=now) is not None
            with pytest.raises(TableFull):
                await a.open(other, account_id=world.other_owner, now=now)
            later = now + LEASE_EXPIRY
            fresh = await b.open(campaign, account_id=world.owner, now=later)
            assert fresh is not None
            for lease in leases:
                assert not await a.renew(lease, now=later)
                await a.release(lease)
            assert await b.renew(fresh, now=later)
            await b.release(fresh)
        finally:
            await db.aclose()
            world.db.close()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


@pytest.mark.parametrize("broken_sink", [False, True])
def test_stream_metrics_count_authorized_response_start_and_terminal_reconnect(dsn, broken_sink):
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    _dm(dsn, world.owner)
    _session(world, campaign)
    player = world.players[0]
    _seat(world, campaign, "confirmed", player)
    points: list[MetricPoint] = []

    class Sink:
        def record(self, point: MetricPoint) -> None:
            points.append(point)
            if broken_sink:
                raise RuntimeError("metrics unavailable")

    async def scenario():
        db = Database(dsn, PoolSettings(sync_max=0, async_max=2))
        sink = Sink()
        table = TableStreams(
            TableAdmission(db),
            TableFanout(TableStreamReads(db), lambda notify: listen_table_wakeups(dsn, notify), lifetime_s=lambda: 0),
            metrics=sink,
        )
        gm = GmStreams(GmAdmission(db), GmReads(db), table, lifetime_s=lambda: 0, metrics=sink)
        now = datetime.now(UTC)
        try:
            assert await table.admission.open(campaign, account_id=world.players[1], grant_id=None, now=now) is None
            assert await gm.admission.open(campaign, account_id=player, now=now) is None
            assert points == []

            lease = await table.admission.open(campaign, account_id=player, grant_id=None, now=now)
            assert lease is not None
            assert [frame async for frame in table.bytes(lease)] == [RECONNECT_FRAME]

            gm_lease = await gm.admission.open(campaign, account_id=world.owner, now=now)
            assert gm_lease is not None
            assert [frame async for frame in gm.bytes(gm_lease, auth_expires_at=now + timedelta(hours=1))] == [
                RECONNECT_FRAME,
            ]
        finally:
            await gm.close()
            await table.close()
            await db.aclose()
            world.db.close()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)
    with connect(dsn) as conn:
        assert conn.execute("SELECT count(*) FROM campaign.table_stream_connections").fetchone() == (0,)
    assert [point.model_dump(mode="json", exclude_none=True) for point in points] == [
        {"name": "service.workbench.stream_action", "kind": "categorical", "unit": "category",
         "value": action, "labels": {}}
        for action in ("table.opened", "table.reconnect", "gm.opened", "gm.reconnect")
    ]


def test_delayed_opening_subscribes_before_read_and_captures_one_shot_committed_during_first_read(dsn):
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    _dm(dsn, world.owner)
    session = _session(world, campaign)
    asset, cue = _ready_ambience(dsn, campaign, world.owner)
    with connect(dsn) as conn:
        conn.execute("UPDATE campaign.audio_cues SET kind = 'one_shot' WHERE id = %s", (cue,))
        conn.execute("UPDATE campaign.assets SET duration_ms = 3000 WHERE id = %s", (asset["id"],))

    async def scenario():
        db = Database(dsn, PoolSettings(sync_max=0, async_max=2))
        attempting, subscribe, noticed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        read_started, unblock_read = asyncio.Event(), asyncio.Event()

        @asynccontextmanager
        async def listen():
            attempting.set()
            await subscribe.wait()
            async with listen_table_wakeups(dsn) as notices:
                async def observed():
                    async for channel, payload in notices:
                        yield channel, payload
                        if channel == SESSION_WAKEUP_CHANNEL and payload == session.id:
                            noticed.set()
                yield observed()

        class DelayedReads(GmReads):
            async def snapshots(self, watches, *, now):
                pictures = await super().snapshots(watches, now=now)
                if not read_started.is_set():
                    read_started.set()
                    await unblock_read.wait()
                return pictures

        fanout = TableFanout(TableStreamReads(db), listen, poll_s=20)
        streams = GmStreams(GmAdmission(db), DelayedReads(db), TableStreams(None, fanout), poll_s=20, heartbeat_s=.03)
        try:
            now = datetime.now(UTC)
            lease = await streams.admission.open(campaign, account_id=world.owner, now=now)
            async with aclosing(streams.bytes(lease, auth_expires_at=now + timedelta(minutes=1))) as stream:
                assert await asyncio.wait_for(anext(stream), 1) == b": heartbeat\n\n"
                assert attempting.is_set() and not read_started.is_set()
                subscribe.set()
                await asyncio.wait_for(read_started.wait(), 1)
                assert await anext(stream) == b": heartbeat\n\n"
                with world.db.transaction() as unit:
                    cue_playback.play(pg(unit), campaign, session.id, world.owner, CuePlayRequest(
                        schema_version=1, command_id="short-push-at-open", cue_id=cue, audio_epoch=0, loop=False,
                    ), datetime.now(UTC))
                await asyncio.wait_for(noticed.wait(), 1)
                unblock_read.set()
                frames = []
                async with asyncio.timeout(2):
                    while not frames or frames[-1]["event"] != "ready":
                        frame = await anext(stream)
                        if frame.startswith(b"event:"):
                            frames.append(json.loads(frame.split(b"data: ", 1)[1]))
                assert frames[0]["session"]["audio_epoch"] == 1
                assert frames[-2]["slot"] == "one_shot" and frames[-2]["playing"]["cue_id"] == cue
        finally:
            await streams.close()
            await fanout.close()
            await db.aclose()
            world.db.close()

    asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)


def test_signed_gm_snapshot_and_stream_open_only_for_the_campaign_owner(dsn, monkeypatch):
    """T-2 through the optional mounted GM routes and real admission and projection."""
    import httpx
    from fastapi import FastAPI

    import config
    from service import app as appmod
    from service import campaign_identity as ident
    from service import gm_stream_api, ratelimit, table_api
    from service.auth_store import PostgresAuthStore
    from service.security_headers import SecurityHeadersMiddleware
    from service.session import SessionData, encode_session
    from service.workbench_api import NOT_FOUND_DETAIL, install_workbench

    world = _pg_world(dsn, fill=True)
    owners = (world.owner, world.other_owner)
    players = world.players[:2]
    campaigns = {owner: _campaign(world, owner=owner) for owner in owners}
    archived = {owner: _campaign(world, owner=owner) for owner in owners}
    absent = ident.new_id(ident.CAMPAIGN)
    seats, docs, grants, cues = {}, {}, {}, {}
    for index, (owner, player) in enumerate(zip(owners, players, strict=True), start=1):
        _dm(dsn, owner)
        campaign = campaigns[owner]
        session = _session(world, campaign, owner=owner)
        seats[owner] = _seat(world, campaign, "confirmed", player)
        docs[owner] = _document(world, campaign, name=f"Private lore {owner}")
        _write(world, campaign, session.id, docs[owner], _parts(seats[owner]))
        _, cues[owner] = _ready_ambience(dsn, campaign, owner, asset_number=index, title=f"Private sound {owner}")
        with world.db.transaction() as unit:
            world.campaigns.set_archived(unit, archived[owner], owner_id=owner, archived=True)
        with world.db.transaction() as unit:
            grant, secret = world.sessions.mint_screen(unit, campaign, session.id, owner_id=owner)
            grants[owner] = (grant.id, secret)
        with world.db.transaction() as unit:
            cue_playback.play(pg(unit), campaign, session.id, owner, CuePlayRequest(
                schema_version=1, command_id=f"cmd-gm-stream-{index:04d}", cue_id=cues[owner], audio_epoch=0, loop=True,
            ), datetime.now(UTC))

    origin, secret = "https://testserver", "local-signed-gm-stream-test-secret"
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    monkeypatch.setattr(ratelimit, "table_read_limiter", ratelimit.SlidingWindowLimiter(
        config.TABLE_READ_RATE_LIMIT_PER_PRINCIPAL, config.TABLE_READ_RATE_LIMIT_WINDOW_S,
    ))

    def account(user_id, role):
        return f"{config.SESSION_COOKIE_NAME}={encode_session(SessionData(user_id, role), secret)}"

    def same_refusal(foreign, absent_reply):
        assert (foreign.status_code, foreign.content) == (absent_reply.status_code, absent_reply.content)
        assert sorted(foreign.headers.multi_items()) == sorted(absent_reply.headers.multi_items())
        assert foreign.headers["cache-control"] == "no-store"
        assert "x-accel-buffering" not in foreign.headers and "text/event-stream" not in foreign.headers["content-type"]

    def stable_frame(frame):
        if frame["event"] != "audio" or frame["playing"] is None:
            return frame
        playing = frame["playing"].copy()
        assert 0 <= playing.pop("start_offset_ms") < playing["duration_ms"]
        return {**frame, "playing": playing}

    async def scenario():
        db = Database(dsn, PoolSettings(sync_max=0, async_max=2))
        opened = []

        class OpeningStreams(GmStreams):
            async def bytes(self, lease, *, auth_expires_at, include_presence=True):
                async with db.async_connection() as conn:
                    committed = await conn.execute(
                        "SELECT campaign_id, account_id FROM campaign.gm_stream_connections WHERE lease_id = %s",
                        (lease.id,),
                    )
                    opened.append(await committed.fetchone())
                # Consume the real first snapshot without keeping the HTTP test open for the full SSE lifetime.
                async with aclosing(super().bytes(
                    lease, auth_expires_at=auth_expires_at, include_presence=include_presence,
                )) as stream:
                    async for frame in stream:
                        yield frame
                        if frame.startswith(b"event: ready\n"):
                            return

        table = TableStreams(TableAdmission(db), TableFanout(
            TableStreamReads(db), lambda notify: listen_table_wakeups(dsn, notify),
        ))
        gm = OpeningStreams(GmAdmission(db), GmReads(db), table)
        local = FastAPI()
        install_workbench(local)
        local.add_middleware(SecurityHeadersMiddleware)
        local.include_router(gm_stream_api.build_router(appmod.WORKBENCH_GM, lambda: gm, media_enabled=lambda: True))
        local.dependency_overrides[appmod.get_auth_store] = lambda: PostgresAuthStore(db=world.db)

        def remaining_permits():
            with connect(dsn) as conn:
                return conn.execute("SELECT campaign_id, account_id FROM campaign.gm_stream_connections").fetchall()

        try:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=local), base_url=origin) as client:
                async def get(campaign, route, cookie=None):
                    headers = {"Origin": origin, "Sec-Fetch-Site": "same-origin", "X-Table-Audio-Presence": "1"}
                    if cookie is not None:
                        headers["Cookie"] = cookie
                    return await asyncio.wait_for(client.get(f"/campaigns/{campaign}/{route}", headers=headers), 10)

                for index, (owner, other) in enumerate(zip(owners, reversed(owners), strict=True)):
                    signed = account(owner, "dm")
                    owned = campaigns[owner]
                    screen = f"{table_api.SCREEN_COOKIE}={grants[owner][1]}"
                    player = account(players[index], "player")
                    for route in ("snapshot", "stream"):
                        unknown = await get(absent, route, signed)
                        assert (unknown.status_code, unknown.json()) == (404, {"detail": dict(NOT_FOUND_DETAIL)})
                        same_refusal(await get(campaigns[other], route, signed), unknown)
                        same_refusal(await get(archived[owner], route, signed), unknown)
                        anonymous = await get(owned, route)
                        assert anonymous.status_code == 401
                        same_refusal(await get(owned, route, screen), anonymous)
                        same_refusal(await get(owned, route, f"{account(other, 'dm')}; {screen}"), unknown)
                        seated = await get(owned, route, player)
                        assert seated.status_code == 403
                        same_refusal(await get(owned, route, f"{player}; {screen}"), seated)
                        assert len(opened) == index and remaining_permits() == []

                    snapshot = await get(owned, "snapshot", signed)
                    assert snapshot.status_code == 200
                    assert snapshot.headers["cross-origin-resource-policy"] == "same-origin"
                    frames = snapshot.json()["frames"]
                    assert [frame["event"] for frame in frames] == [
                        "session", "snapshot", "presence", "audio", "audio", "ready",
                    ]
                    assert [slot["live"]["document_id"] for slot in frames[1]["state"]["slots"] if slot["live"]] == [
                        docs[owner],
                    ]
                    assert frames[0]["session"]["screens"][0]["screen_id"] == grants[owner][0]
                    assert frames[2]["participants"][0]["alias"] == f"Seat {players[index]}"
                    assert frames[3]["playing"]["title"] == f"Private sound {owner}"
                    assert docs[other] not in snapshot.text and grants[owner][1] not in snapshot.text

                    streamed = await get(owned, "stream", signed)
                    assert streamed.status_code == 200 and streamed.headers["x-accel-buffering"] == "no"
                    assert streamed.headers["content-type"].startswith("text/event-stream")
                    events = [json.loads(line[6:]) for line in streamed.text.splitlines() if line.startswith("data: ")]
                    assert [stable_frame(event) for event in events] == [stable_frame(frame) for frame in frames]
                    assert opened[-1] == (owned, owner)
                    assert remaining_permits() == [] and gm.stream_count == 0
        finally:
            await gm.close()
            await table.close()
            await db.aclose()

    try:
        asyncio.run(scenario(), loop_factory=asyncio.SelectorEventLoop)
    finally:
        world.db.close()
