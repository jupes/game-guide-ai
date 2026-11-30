"""Signed HTTP table snapshots and reauthorized byte ranges from real PostgreSQL."""

import asyncio
from contextlib import asynccontextmanager, closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from _pg import connect, needs_db
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_migrations_db import _asset_row, _insert_asset
from test_reveal_db import _campaign, _command, _confirm, _doc_of, _entry, _pg_world, _seat, _serve, _session, _stop
from test_reveal_db import dsn as dsn
from test_table_stream_reads_db import _ready_ambience

import config
from service import account_session, asset_jobs, cue_playback, cues_api, media_serving, ratelimit, table_api
from service import app as appmod
from service.asset_store import AssetRecord, Measured, PostgresAssetStore
from service.auth_store import PostgresAuthStore
from service.campaign_deletion import delete_campaign
from service.campaign_store import pg
from service.campaigns_api import confirm_seat
from service.db import Database, PoolSettings
from service.jobs import JobRunner
from service.media_objects import CHUNK_BYTES, FilesystemObjectStore, InMemoryObjectStore, MediaSettings
from service.reveal_scope import ParticipantsAudience
from service.reveals import StopDocument
from service.session import SessionData, encode_session
from service.table_admission import TableAdmission
from service.table_audio_media import TableAudioMedia
from service.table_reads import TableReads
from service.table_streams import TableStreams
from service.tests.canary import Audience, CanarySet, CanaryWorld, LeakCapture
from service.workbench_api import INACTIVE_DETAIL, install_workbench
from service.workbench_contracts import CueCreateRequest, CueKind, CuePlayRequest, CueStopRequest, DocumentTypeId

pytestmark = [needs_db, pytest.mark.real_auth]


def _playing(dsn, world, campaign, session, *, loop=True):
    asset, cue = _ready_ambience(dsn, campaign, world.owner)
    handle, start = _start_ambience(world.db, campaign, session.id, world.owner, cue, loop=loop)
    return asset, cue, handle, start


def _start_ambience(db, campaign, session_id, owner_id, cue, *, loop=True):
    start = datetime.now(UTC)
    with db.transaction() as unit:
        cue_playback.play(pg(unit), campaign, session_id, owner_id, CuePlayRequest(
            schema_version=1, command_id=_command(), cue_id=cue, audio_epoch=0, loop=loop,
        ), start)
        handle = pg(unit).conn.execute(
            "SELECT handle FROM campaign.audio_slots WHERE session_id = %s AND slot = 'ambience'", (session_id,),
        ).fetchone()[0]
    return handle, start


def _http(world, monkeypatch):
    monkeypatch.setattr(config, "SESSION_SECRET", "test-media-session-secret-over-32-characters")
    lifecycle = _serve(world).lifecycle
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod.get_auth_store, lambda: PostgresAuthStore(db=world.db))
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod.get_table_sessions, lambda: lifecycle)
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod.get_timeline_database, lambda: world.db)
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod.get_table_reads,
                        lambda: TableReads(world.db, world.reveals, world.documents))
    return TestClient(appmod.app, base_url="https://testserver")


def _account(user):
    return f"{config.SESSION_COOKIE_NAME}={encode_session(SessionData(user, 'player'), config.SESSION_SECRET)}"


def _stream_client(dsn, world):
    """Real PostgreSQL admission and HTTP headers, with a finite body for TestClient."""
    db = Database(dsn, PoolSettings(sync_max=0, async_max=2))

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            await db.aclose()

    class FiniteFanout:
        async def stream(self, watch):
            yield b": heartbeat\n\n"

    stream = TableStreams(TableAdmission(db), FiniteFanout())
    local = FastAPI(lifespan=lifespan)
    install_workbench(local)
    local.include_router(table_api.build_router(
        appmod.require_session, lambda: PostgresAuthStore(db=world.db), account_session.clear_cookie,
        lambda: _serve(world).lifecycle, lambda: None, table_streams=lambda: stream, media_enabled=lambda: True,
    ))
    return TestClient(local, base_url="https://testserver")


def test_table_audio_http_range_checks_grants_accounts_and_revocation(dsn, monkeypatch):
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    session = _session(world, campaign)
    seat = _seat(world, campaign, "accepted", world.players[0])
    asset, cue, handle, _ = _playing(dsn, world, campaign, session)
    objects = InMemoryObjectStore()
    content = bytes(i % 251 for i in range(asset["size_bytes"]))
    objects.put_stream(asset["object_key"], [content], max_bytes=len(content))
    audio = TableAudioMedia(world.db, objects)
    with world.db.transaction() as unit:
        grant, secret = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
    other = _campaign(world, owner=world.other_owner)
    foreign = _session(world, other, owner=world.other_owner)
    with world.db.transaction() as unit:
        _, foreign_secret = world.sessions.mint_screen(unit, other, foreign.id, owner_id=world.other_owner)

    client = _http(world, monkeypatch)
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod.get_table_audio_media, lambda: audio)
    path = f"/table/assets/{handle}"

    screen = f"{table_api.SCREEN_COOKIE}={secret}"
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings())
    assert client.get(path, headers={"cookie": screen}).status_code == 404
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"cookie": screen, "sec-fetch-site": "cross-site"}).status_code == 403
    assert client.get(path, headers={"cookie": screen, "sec-fetch-mode": "navigate"}).status_code == 403
    for cookie in (screen, _account(world.owner), _account(world.players[0])):
        reply = client.get(path, headers={"cookie": cookie, "range": "bytes=5-14"})
        assert reply.status_code == 206 and reply.content == content[5:15]
        assert reply.headers["content-range"] == f"bytes 5-14/{len(content)}"
        assert reply.headers["content-type"] == "audio/mpeg" and reply.headers["content-disposition"] == "inline"
        assert reply.headers["cache-control"] == "no-store"
        assert reply.headers["cross-origin-resource-policy"] == "same-origin"
        assert "etag" not in reply.headers and reply.headers["x-content-type-options"] == "nosniff"
    assert client.get(path, headers={"cookie": screen}).content == content
    invalid = client.get(path, headers={"cookie": screen, "range": "bytes=10000-"})
    assert invalid.status_code == 416 and invalid.headers["content-range"] == f"bytes */{len(content)}"

    def denied(url, cookie):
        result = client.get(url, headers={"cookie": cookie, "range": "bytes=10000-"})
        assert result.status_code == 404 and result.json() == {"detail": dict(INACTIVE_DETAIL)}
        assert "content-range" not in result.headers
        for hidden in (handle, asset["id"], asset["object_key"], cue, campaign, session.id, "Secret encounter"):
            assert hidden not in result.text + str(result.headers)

    denied(path, _account(world.players[1]))
    denied(path, _account(world.owner) + f"; {table_api.SCREEN_COOKIE}={foreign_secret}")
    denied("/table/assets/" + asset["id"], _account(world.owner))
    with world.db.transaction() as unit:
        world.participants.remove(unit, campaign, seat)
        world.sessions.revoke_screen(unit, campaign, grant.id, owner_id=world.owner)
    denied(path, _account(world.players[0]))
    assert client.get(path, headers={"cookie": screen}).status_code == 401
    with world.db.transaction() as unit:
        cue_playback.stop(pg(unit), campaign, session.id, world.owner, CueStopRequest(
            schema_version=1, command_id=_command(), cue_id=None,
        ), datetime.now(UTC))
    denied(path, _account(world.owner))


def test_presence_http_registration_is_scoped_to_its_live_picture_and_principal(dsn, monkeypatch):
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    session = _session(world, campaign)
    _seat(world, campaign, "confirmed", world.players[0])
    with world.db.transaction() as unit:
        grant, secret = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
    client = _http(world, monkeypatch)
    endpoint = f"/table/presence?campaign_id={campaign}"
    snapshot = f"/table/snapshot?campaign_id={campaign}"
    player = _account(world.players[0])
    screen = f"{table_api.SCREEN_COOKIE}={secret}"

    def post(cookie, action, **props):
        return client.post(endpoint, headers={"cookie": cookie}, json={"schema_version": 1, "action": action, **props})

    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings())
    missing = client.post("/table/no-such-capability", json={})
    dark = post(screen, "open")
    assert (dark.status_code, dark.content) == (missing.status_code, missing.content)
    assert "x-table-audio-context" not in client.get(snapshot, headers={"cookie": screen}).headers
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    assert client.post(endpoint, json={}).status_code == 401
    assert client.post(endpoint, headers={"cookie": screen, "origin": "https://other.test"}, json={}).status_code == 403
    picture = client.get(snapshot, headers={"cookie": screen})
    context = picture.headers["x-table-audio-context"]
    assert len(context) == 64 and context not in picture.text
    player_context = client.get(snapshot, headers={"cookie": player}).headers["x-table-audio-context"]
    assert context != player_context
    with _stream_client(dsn, world) as streams:
        for cookie, expected in [(screen, context), (player, player_context)]:
            opened = streams.get(f"/table/stream?campaign_id={campaign}", headers={"cookie": cookie})
            assert opened.status_code == 200 and opened.headers["x-table-audio-context"] == expected
    page = str(uuid4())
    rejected = post(player, "open", page_id=page, context=context)
    assert rejected.status_code == 404 and rejected.json() == {"detail": dict(INACTIVE_DETAIL)}
    assert post(screen, "open", page_id=page, context="Secret encounter").status_code == 422
    reply = post(screen, "open", page_id=page, context=context)
    assert reply.status_code == 200 and set(reply.json()) == {"schema_version", "registration"}
    assert reply.headers["cache-control"] == "no-store"
    registration = reply.json()["registration"]
    report = dict(registration=registration, revision=1, state="pending", playing_handles=[])
    assert post(screen, "report", **report).status_code == 204
    collision = post(screen, "report", **(report | {"state": "muted"}))
    assert collision.status_code == 409 and collision.json()["detail"]["code"] == "conflict"
    assert post(player, "close", registration=registration).status_code == 404
    assert post(screen, "close", registration=registration).status_code == 204
    assert post(screen, "report", **report).status_code == 404
    for _ in range(3):
        assert post(screen, "open", page_id=str(uuid4()), context=context).status_code == 200
    full = post(screen, "open", page_id=str(uuid4()), context=context)
    assert full.status_code == 503 and full.headers["retry-after"] == "5"
    for result in (rejected, collision, full):
        assert all(value not in result.text for value in (session.id, grant.id, secret, context, registration, page))
    with connect(dsn) as conn:
        conn.execute("UPDATE campaign.table_sessions SET table_audio = false WHERE id = %s", (session.id,))
    assert "x-table-audio-context" not in client.get(snapshot, headers={"cookie": player}).headers
    assert post(screen, "open", page_id=page, context=context).status_code == 404
    with _stream_client(dsn, world) as streams:
        url = f"/table/stream?campaign_id={campaign}"
        assert "x-table-audio-context" not in streams.get(url, headers={"cookie": screen}).headers
        with connect(dsn) as conn:
            conn.execute("UPDATE campaign.table_sessions SET table_audio = true WHERE id = %s", (session.id,))
        rotated = streams.get(url, headers={"cookie": screen}).headers["x-table-audio-context"]
        assert rotated != context
        assert rotated == client.get(snapshot, headers={"cookie": screen}).headers["x-table-audio-context"]
    assert post(screen, "open", page_id=page, context=context).status_code == 404


def test_two_screens_on_one_network_can_poll_report_and_seek_for_five_minutes(dsn, monkeypatch):
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    session = _session(world, campaign)
    asset, _, handle, _ = _playing(dsn, world, campaign, session)
    objects = InMemoryObjectStore()
    size = asset["size_bytes"]
    objects.put_stream(asset["object_key"], [b"a" * size], max_bytes=size)
    client = _http(world, monkeypatch)
    audio = TableAudioMedia(world.db, objects)
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod.get_table_audio_media, lambda: audio)
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    virtual_time = [0]

    class TimedBudget(ratelimit.SlidingWindowLimiter):
        attempts = 0

        def check(self, key):
            self.attempts += 1
            super().check(key, now=virtual_time[0])

    source = TimedBudget(limit=30, window_seconds=300)
    monkeypatch.setattr(ratelimit, "source_limiter", source)
    monkeypatch.setattr(ratelimit, "table_read_limiter", TimedBudget(limit=120, window_seconds=60))
    snapshot = f"/table/snapshot?campaign_id={campaign}"
    presence = f"/table/presence?campaign_id={campaign}"
    screens = []
    for _ in range(2):
        with world.db.transaction() as unit:
            grant, secret = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
        cookie = {"cookie": f"{table_api.SCREEN_COOKIE}={secret}"}
        context = client.get(snapshot, headers=cookie).headers["x-table-audio-context"]
        opened = client.post(presence, headers=cookie, json={"schema_version": 1, "action": "open",
                             "page_id": str(uuid4()), "context": context})
        screens.append((grant.id, cookie, opened.json()["registration"]))

    for moment in range(0, 300, 5):
        virtual_time[0] = moment
        for _, cookie, registration in screens:
            assert client.get(snapshot, headers=cookie).status_code == 200
            if moment % 15 == 0:
                report = {"schema_version": 1, "action": "report", "registration": registration,
                          "revision": moment // 15 + 1, "state": "listening", "playing_handles": [handle]}
                assert client.post(presence, headers=cookie, json=report).status_code == 204
            if moment % 30 == 0:
                assert client.get(f"/table/assets/{handle}", headers=cookie | {"range": "bytes=0-1"}).status_code == 206
    assert source.attempts == len(screens)
    revoked, old_cookie, _ = screens[0]
    with world.db.transaction() as unit:
        world.sessions.revoke_screen(unit, campaign, revoked, owner_id=world.owner)
    assert client.get(snapshot, headers=old_cookie).status_code == 401
    assert source.attempts == len(screens) + 1
    for _ in range(30 - source.attempts):
        assert client.get(snapshot, headers=old_cookie).status_code == 401
    assert client.get(snapshot, headers=old_cookie).status_code == 429
    assert client.get(snapshot, headers=screens[1][1]).status_code == 200


@pytest.mark.parametrize("change", ["stop", "cookie expiry", "session expiry", "playback ended"])
def test_live_byte_response_stops_after_a_chunk_recheck(dsn, change):
    world = _pg_world(dsn, fill=True)
    campaign = _campaign(world)
    session = _session(world, campaign)
    asset, _, handle, start = _playing(dsn, world, campaign, session, loop=change != "playback ended")
    length = 6 * CHUNK_BYTES
    with connect(dsn) as conn:
        conn.execute("UPDATE campaign.assets SET size_bytes = %s WHERE id = %s", (length, asset["id"]))
    objects = InMemoryObjectStore()
    objects.put_stream(asset["object_key"], [b"a" * length], max_bytes=length)
    clock = [start]
    media = TableAudioMedia(world.db, objects, clock=lambda: clock[0])
    deadline = start + timedelta(hours=24) if change != "cookie expiry" else start + timedelta(seconds=2)

    async def run():
        async def read():
            return await media.read(handle, account_id=world.owner, grant_id=None, expires_at=deadline,
                                    range_header="bytes=0-", if_range=None)

        reply = await read()
        assert reply is not None and reply.status_code == 206
        sent = 0

        async def send(message):
            nonlocal sent
            chunk = message.get("body", b"")
            if chunk and sent == 0:
                if change == "stop":
                    with world.db.transaction() as unit:
                        cue_playback.stop(pg(unit), campaign, session.id, world.owner, CueStopRequest(
                            schema_version=1, command_id=_command(), cue_id=None,
                        ), start + timedelta(seconds=1))
                else:
                    clock[0] = {"cookie expiry": deadline, "session expiry": session.expires_at,
                                "playback ended": start + timedelta(milliseconds=asset["duration_ms"])}[change]
            sent += len(chunk)

        async def no_receive():
            raise AssertionError("ASGI 2.4 uses send to detect a dropped client")

        with pytest.raises(media_serving.ReadRevoked):
            await reply({"type": "http", "asgi": {"spec_version": "2.4"}}, no_receive, send)
        assert sent == media_serving.RECHECK_BYTES < length
        assert await read() is None

    asyncio.run(run())


@pytest.mark.parametrize("document_type", list(DocumentTypeId))
def test_signed_snapshots_keep_each_document_inside_its_mask(
    leak_capture: LeakCapture, canary_world: CanaryWorld, dsn: str,
    monkeypatch: pytest.MonkeyPatch, document_type: DocumentTypeId,
) -> None:
    """T-1 and T-23 through signed table reads, with a canary in every text field."""
    world = _pg_world(dsn, fill=True)
    with connect(dsn) as conn:
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id = %s", (world.owner,))
    served = _serve(world)
    campaign = _campaign(world)
    session = _session(world, campaign)
    target, other, outsider = world.players[:3]
    target_seat = _seat(world, campaign, "accepted", target)
    _seat(world, campaign, "confirmed", other)
    with world.db.transaction() as unit:
        _, secret = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)

    private = canary_world.document(document_type)
    data = dict(private.data)
    portrait = data.get("portrait")
    if isinstance(portrait, dict):
        image = _asset_row("image", "ready", campaign_id=campaign)
        with connect(dsn) as conn:
            _insert_asset(conn, image)
        data["portrait"] = {**portrait, "asset_id": image["id"]}

    public = canary_world.document(DocumentTypeId.NPC)
    shared_id = _doc_of(world, campaign, public.doc_type, {"name": public.data["name"]})
    private_id = _doc_of(world, campaign, private.doc_type, data)
    audience = ParticipantsAudience(frozenset({target_seat}))
    _confirm(served, campaign, session.id, shared_id, mask=("name",))
    held = _confirm(served, campaign, session.id, private_id, audience, mask=("qualifier",))
    assert _entry(held.picture, target_seat).live.held
    public_name = public.field("name")
    private_qualifier = private.field("qualifier")
    private_name = private.field("name")
    assert public_name and private_qualifier and private_name

    _fresh_table_http_budgets(monkeypatch)
    client = _http(world, monkeypatch)
    path = f"/table/snapshot?campaign_id={campaign}"
    visible: dict[str, CanarySet] = {}
    readers = {
        "target": _account(target),
        "other": _account(other),
        "owner": _account(world.owner),
        "screen": f"{table_api.SCREEN_COOKIE}={secret}",
    }

    def read(label: str, cookie: str, allowed: CanarySet, status: int = 200) -> None:
        response = client.get(path, headers={"cookie": cookie})
        leak_capture.http(label, response, audience=Audience.PLAYER)
        assert response.status_code == status, label
        assert response.headers["cache-control"] == "no-store"
        assert all(token.encode() in response.content for token in allowed.tokens), label
        for header in response.headers.values():
            assert not any(token in header.lower() for token in allowed.tokens), label
        for identifier in (campaign, session.id, shared_id, private_id, target_seat, secret):
            assert identifier.encode() not in response.content, label
        visible[label] = allowed

    def snapshot_round(stage: str, target_fields: CanarySet = CanarySet()) -> None:
        for label, cookie in readers.items():
            fields = public_name | target_fields if label == "target" else public_name
            read(f"{stage}-{label}", cookie, fields)

    try:
        snapshot_round("held")
        read("inactive-outsider", _account(outsider), CanarySet(), status=404)
        confirm_seat(
            served.db, served.stores, campaign_id=campaign, participant_id=target_seat,
            owner_id=world.owner, now=datetime.now(UTC),
        )
        snapshot_round("delivered", private_qualifier)
        _confirm(served, campaign, session.id, private_id, audience, mask=("name",))
        snapshot_round("changed-mask", private_name)
        assert _stop(served, campaign, StopDocument(private_id)) is not None
        snapshot_round("stopped")
        leak_capture.assert_clean(visible=visible, must_see=visible)
    finally:
        client.close()
        world.db.close()


def _fresh_table_http_budgets(monkeypatch: pytest.MonkeyPatch) -> None:
    # Each database fixture reuses account IDs and the TestClient source address.
    monkeypatch.setattr(ratelimit, "source_limiter", ratelimit.SlidingWindowLimiter(
        config.AUTH_RATE_LIMIT_PER_SOURCE, config.AUTH_RATE_LIMIT_WINDOW_S,
    ))
    monkeypatch.setattr(ratelimit, "table_read_limiter", ratelimit.SlidingWindowLimiter(
        config.TABLE_READ_RATE_LIMIT_PER_PRINCIPAL, config.TABLE_READ_RATE_LIMIT_WINDOW_S,
    ))


@pytest.mark.parametrize("lifecycle", ["live", "ended", "expired", "missing"])
def test_signed_snapshot_and_stream_follow_the_same_table_grants(
    dsn: str, monkeypatch: pytest.MonkeyPatch, lifecycle: str, request: pytest.FixtureRequest,
) -> None:
    """T-6 and SEC-46 on signed HTTP requests and real PostgreSQL admission."""
    world = _pg_world(dsn, fill=True)
    request.addfinalizer(world.db.close)
    confirmed, awaiting, offered, removed, foreign_seat, outsider = world.players[:6]
    campaign = _campaign(world)
    other = _campaign(world, owner=world.other_owner)
    other_session = _session(world, other, owner=world.other_owner)
    _seat(world, other, "confirmed", foreign_seat)
    target = _seat(world, campaign, "confirmed", confirmed)
    for player, standing in ((awaiting, "accepted"), (offered, "offered"), (removed, "removed")):
        _seat(world, campaign, standing, player)

    with world.db.transaction() as unit:
        _, foreign_secret = world.sessions.mint_screen(unit, other, other_session.id, owner_id=world.other_owner)
    live_secret = None
    retired_secret = "z" * 43  # A well-formed grant that was never issued.
    public_title, private_title = "Public lighthouse notice", "Private east pier directions"
    if lifecycle != "missing":
        session = _session(world, campaign)
        served = _serve(world)
        shared_id = _doc_of(world, campaign, DocumentTypeId.NPC, {"name": public_title})
        private_id = _doc_of(world, campaign, DocumentTypeId.NPC, {"name": private_title})
        _confirm(served, campaign, session.id, shared_id)
        _confirm(served, campaign, session.id, private_id, ParticipantsAudience(frozenset({target})))
        with world.db.transaction() as unit:
            _, live_secret = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
            retired, retired_secret = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
            assert world.sessions.revoke_screen(unit, campaign, retired.id, owner_id=world.owner)
            if lifecycle == "ended":
                assert world.sessions.end(unit, campaign, session.id, owner_id=world.owner)
        if lifecycle == "expired":
            now = datetime.now(UTC)
            with connect(dsn) as conn:
                conn.execute(
                    "UPDATE campaign.table_sessions SET started_at = %s, expires_at = %s WHERE id = %s",
                    (now - timedelta(hours=2), now - timedelta(seconds=1), session.id),
                )

    def screen(secret: str) -> str:
        return f"{table_api.SCREEN_COOKIE}={secret}"

    def check_route(route: str, client: TestClient) -> None:
        # Each route matrix starts with the same production rate-limit budget.
        _fresh_table_http_budgets(monkeypatch)
        def fetch(cookie: str = "", address: str = campaign):
            return client.get(f"/table/{route}?campaign_id={address}", headers={"cookie": cookie})

        unknown = "cmp_" + "z" * 22
        absent = fetch(_account(outsider), unknown)
        assert (absent.status_code, absent.json()) == (404, {"detail": dict(INACTIVE_DETAIL)})
        nobody = fetch()
        assert nobody.status_code == 401
        _assert_same_refusal(fetch(address=unknown), nobody)

        def check_view(answer, own: bool = False) -> None:
            assert answer.status_code == 200
            if route == "stream":
                assert answer.headers["content-type"].startswith("text/event-stream")
                assert answer.content == b": heartbeat\n\n"
                return
            frame = next(frame for frame in answer.json()["frames"] if frame["event"] == "snapshot")
            slots = {slot["slot"]: slot["content"] for slot in frame["slots"]}
            expected = {"table": public_title}
            if own:
                expected["mine"] = private_title
            assert {slot: content["fields"][0]["value"] for slot, content in slots.items()} == expected

        for player in (offered, removed, foreign_seat, outsider, world.other_owner):
            _assert_same_refusal(fetch(_account(player)), absent)
        _assert_same_refusal(fetch(screen(foreign_secret)), absent)
        _assert_same_refusal(fetch(f"{_account(confirmed)}; {screen(foreign_secret)}"), absent)
        _assert_same_refusal(fetch(screen(retired_secret)), nobody, clears_grant=True)

        for player in (world.owner, confirmed, awaiting):
            response = fetch(_account(player))
            if lifecycle == "live":
                check_view(response, own=player == confirmed)
            else:
                _assert_same_refusal(response, absent)

        fallback = fetch(f"{_account(confirmed)}; {screen(retired_secret)}")
        if lifecycle == "live":
            check_view(fallback, own=True)
            _assert_clears_screen(fallback)
            assert live_secret is not None
            check_view(fetch(screen(live_secret)))
            check_view(fetch(f"{_account(confirmed)}; {screen(live_secret)}"))
        else:
            _assert_same_refusal(fallback, absent, clears_grant=True)
            if live_secret is not None:
                _assert_same_refusal(fetch(screen(live_secret)), nobody, clears_grant=True)

    with closing(_http(world, monkeypatch)) as snapshot, _stream_client(dsn, world) as stream:
        check_route("snapshot", snapshot)
        check_route("stream", stream)


def test_campaign_deletion_revokes_signed_audio_before_erasing_its_files(
    dsn: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, request: pytest.FixtureRequest,
) -> None:
    world = _pg_world(dsn, fill=True)
    request.addfinalizer(world.db.close)
    removed, retained = _campaign(world), _campaign(world, owner=world.other_owner)
    removed_table = _session(world, removed)
    retained_table = _session(world, retained, owner=world.other_owner)
    removed_player, retained_player = world.players[:2]
    _seat(world, removed, "confirmed", removed_player)
    _seat(world, retained, "confirmed", retained_player)
    served = _serve(world)
    assets = PostgresAssetStore(served.jobs)
    objects = FilesystemObjectStore(tmp_path)

    def create_audio(campaign: str, session_id: str, owner: int, marker: bytes) -> tuple[AssetRecord, str, set[str]]:
        payload = marker * 900
        with world.db.transaction() as unit:
            asset = assets.create(unit, campaign, owner_id=owner, kind="audio", media_type="audio/mpeg",
                                  size_bytes=len(payload))
        with world.db.transaction() as unit:
            assets.start_processing(unit, campaign, asset.id, owner_id=owner)
            assets.mark_ready(unit, campaign, asset.id, owner_id=owner,
                              measured=Measured("audio/mpeg", len(payload), duration_ms=12000))
            cue = cues_api.create(pg(unit), campaign, owner, CueCreateRequest(
                schema_version=1, command_id=_command(), campaign_id=campaign,
                asset_id=asset.id, title="Ambience", kind=CueKind.AMBIENCE,
            ))
        handle, _ = _start_ambience(world.db, campaign, session_id, owner, cue.cue_id)
        original, temporary = asset.object_key, asset.tmp_key
        objects.put_stream(original, [payload], max_bytes=len(payload))
        derivatives = {original + "/waveform", original + "/preview"}
        for key in derivatives | {temporary}:
            objects.put_stream(key, [marker], max_bytes=1)
        return asset, handle, derivatives | {original, temporary}

    removed_audio, removed_handle, removed_keys = create_audio(removed, removed_table.id, world.owner, b"A")
    _, retained_handle, retained_keys = create_audio(retained, retained_table.id, world.other_owner, b"B")
    listing_cutoff = datetime.now(UTC) + timedelta(seconds=1)

    def listed_keys() -> set[str]:
        keys: set[str] = set()
        for prefix in ("assets/", "tmp/"):
            page = objects.list_objects(prefix, older_than=listing_cutoff, limit=16)
            assert page.cursor is None
            keys.update(page.keys)
        return keys

    _fresh_table_http_budgets(monkeypatch)
    audio = TableAudioMedia(world.db, objects)
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod.get_table_audio_media, lambda: audio)
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(
        enabled=True, store="filesystem", media_dir=tmp_path,
    ))

    def delete() -> tuple[int, ...]:
        return delete_campaign(
            world.db, campaign_id=removed, owner_id=world.owner,
            sessions=served.lifecycle, queue=served.jobs, now=datetime.now(UTC),
        )

    def read(client: TestClient, handle: str, player: int):
        return client.get(f"/table/assets/{handle}", headers={"cookie": _account(player), "range": "bytes=0-7"})

    with closing(_http(world, monkeypatch)) as client:
        assert listed_keys() == removed_keys | retained_keys
        first = read(client, removed_handle, removed_player)
        assert (first.status_code, first.content, first.headers["cache-control"]) == (206, b"A" * 8, "no-store")
        other = read(client, retained_handle, retained_player)
        assert (other.status_code, other.content) == (206, b"B" * 8)

        jobs = delete()
        assert listed_keys() == removed_keys | retained_keys
        refused = read(client, removed_handle, removed_player)
        assert refused.status_code == 404 and refused.json() == {"detail": dict(INACTIVE_DETAIL)}
        assert "content-range" not in refused.headers
        other = read(client, retained_handle, retained_player)
        assert (other.status_code, other.content) == (206, b"B" * 8)

        with connect(dsn) as conn:
            [(job_id,)] = conn.execute(
                "SELECT id FROM app.jobs WHERE kind='asset.delete' AND payload->>'asset_id'=%s",
                (removed_audio.id,),
            ).fetchall()
        assert job_id in jobs
        runner = JobRunner(served.jobs)
        asset_jobs.register_jobs(runner, db=world.db, queue=served.jobs, objects=objects)
        result = runner.run_job(job_id)
        assert (result.ran, result.failed) == (1, 0)
        assert listed_keys() == retained_keys
        after = read(client, removed_handle, removed_player)
        assert (after.status_code, after.content) == (refused.status_code, refused.content)
        other = read(client, retained_handle, retained_player)
        assert (other.status_code, other.content) == (206, b"B" * 8)

        assert delete() == ()
        assert runner.run_job(job_id).ran == 0
        assert listed_keys() == retained_keys


def _assert_clears_screen(reply) -> None:
    [cookie] = reply.headers.get_list("set-cookie")
    assert cookie.startswith(f'{table_api.SCREEN_COOKIE}=""') and "Max-Age=0" in cookie


def _assert_same_refusal(reply, baseline, *, clears_grant: bool = False) -> None:
    assert (reply.status_code, reply.content) == (baseline.status_code, baseline.content)
    headers = reply.headers.multi_items()
    if clears_grant:
        _assert_clears_screen(reply)
        headers = [item for item in headers if item[0] != "set-cookie"]
    assert sorted(headers) == sorted(baseline.headers.multi_items())


@pytest.mark.parametrize("lifecycle", ["live", "ended", "expired", "missing"])
def test_signed_audio_ranges_and_presence_require_the_current_table_grant(
    dsn: str, monkeypatch: pytest.MonkeyPatch, lifecycle: str, request: pytest.FixtureRequest,
) -> None:
    world = _pg_world(dsn, fill=True)
    request.addfinalizer(world.db.close)
    campaign, foreign = _campaign(world), _campaign(world, owner=world.other_owner)
    foreign_session = _session(world, foreign, owner=world.other_owner)
    confirmed, awaiting, offered, removed, foreign_seat, outsider = world.players[:6]
    standings = ((confirmed, "confirmed"), (awaiting, "accepted"), (offered, "offered"), (removed, "removed"))
    for user, standing in standings:
        _seat(world, campaign, standing, user)
    _seat(world, foreign, "confirmed", foreign_seat)

    def screen_cookie(secret: str) -> str:
        return f"{table_api.SCREEN_COOKIE}={secret}"

    with world.db.transaction() as unit:
        _, secret = world.sessions.mint_screen(unit, foreign, foreign_session.id, owner_id=world.other_owner)
    foreign_screen = screen_cookie(secret)
    unknown_handle = "z" * 32
    unknown_campaign = "cmp_" + "z" * 22
    handle = unknown_handle
    stale_screen = screen_cookie("z" * 43)
    live_screen = None
    session = None
    audio_content = b""
    objects = InMemoryObjectStore()
    if lifecycle != "missing":
        session = _session(world, campaign)
        asset, _, handle, _ = _playing(dsn, world, campaign, session)
        audio_content = bytes(i % 251 for i in range(asset["size_bytes"]))
        objects.put_stream(asset["object_key"], [audio_content], max_bytes=len(audio_content))
        with world.db.transaction() as unit:
            _, secret = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
            retired, stale = world.sessions.mint_screen(unit, campaign, session.id, owner_id=world.owner)
            assert world.sessions.revoke_screen(unit, campaign, retired.id, owner_id=world.owner)
        live_screen, stale_screen = screen_cookie(secret), screen_cookie(stale)

    audio = TableAudioMedia(world.db, objects)
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod.get_table_audio_media, lambda: audio)
    registrations: set[str] = set()

    with closing(_http(world, monkeypatch)) as client:
        _fresh_table_http_budgets(monkeypatch)
        owner, seated, waiting = (_account(user) for user in (world.owner, confirmed, awaiting))
        eligible = (owner, seated, waiting)
        contexts: dict[str, str] = {}
        if session is not None:
            assert live_screen is not None
            for cookie in (*eligible, live_screen):
                picture = client.get(f"/table/snapshot?campaign_id={campaign}", headers={"cookie": cookie})
                assert picture.status_code == 200
                contexts[cookie] = picture.headers["x-table-audio-context"]
            if lifecycle == "ended":
                with world.db.transaction() as unit:
                    assert world.sessions.end(unit, campaign, session.id, owner_id=world.owner)
            elif lifecycle == "expired":
                now = datetime.now(UTC)
                with connect(dsn) as conn:
                    row = conn.execute(
                        "UPDATE campaign.table_sessions SET started_at=%s, expires_at=%s WHERE id=%s RETURNING state",
                        (now - timedelta(hours=2), now - timedelta(seconds=1), session.id),
                    ).fetchone()
                    assert row == ("live",)

        def check_route(route: str) -> None:
            _fresh_table_http_budgets(monkeypatch)

            def fetch(cookie: str = "", *, absent: bool = False, as_principal: str | None = None):
                headers = {"cookie": cookie}
                if route == "range":
                    target = unknown_handle if absent else handle
                    return client.get(f"/table/assets/{target}", headers=headers | {"range": "bytes=5-12"})
                target = unknown_campaign if absent else campaign
                return client.post("/table/presence", params={"campaign_id": target}, headers=headers, json={
                    "schema_version": 1, "action": "open", "page_id": str(uuid4()),
                    "context": contexts.get(as_principal or cookie, contexts.get(owner, "a" * 64)),
                })

            def assert_open(reply) -> None:
                assert reply.headers["cache-control"] == "no-store"
                assert reply.headers["cross-origin-resource-policy"] == "same-origin"
                if route == "range":
                    assert reply.status_code == 206 and reply.content == audio_content[5:13]
                    assert reply.headers["content-range"] == f"bytes 5-12/{len(audio_content)}"
                else:
                    assert reply.status_code == 200
                    result = reply.json()
                    assert set(result) == {"schema_version", "registration"} and result["schema_version"] == 1
                    assert result["registration"] not in registrations
                    registrations.add(result["registration"])

            denied = fetch(_account(outsider), absent=True)
            assert denied.status_code == 404 and denied.json() == {"detail": dict(INACTIVE_DETAIL)}
            assert "content-range" not in denied.headers
            no_cookie = fetch()
            assert no_cookie.status_code == 401
            _assert_same_refusal(fetch(absent=True), no_cookie)
            for user in (offered, removed, foreign_seat, outsider, world.other_owner):
                _assert_same_refusal(fetch(_account(user)), denied)
            _assert_same_refusal(fetch(foreign_screen), denied)
            _assert_same_refusal(fetch(f"{seated}; {foreign_screen}", as_principal=seated), denied)
            _assert_same_refusal(fetch(stale_screen), no_cookie, clears_grant=True)

            fallback = fetch(f"{seated}; {stale_screen}", as_principal=seated)
            if lifecycle == "live":
                assert live_screen is not None
                for cookie in (*eligible, live_screen):
                    assert_open(fetch(cookie))
                assert_open(fetch(f"{seated}; {live_screen}", as_principal=live_screen))
                if route == "presence":
                    _assert_same_refusal(fetch(f"{seated}; {live_screen}", as_principal=seated), denied)
                assert_open(fallback)
                _assert_clears_screen(fallback)
            else:
                for cookie in eligible:
                    _assert_same_refusal(fetch(cookie), denied)
                _assert_same_refusal(fallback, denied, clears_grant=True)
                if live_screen is not None:
                    _assert_same_refusal(fetch(live_screen), no_cookie, clears_grant=True)
                    stale_with_account = fetch(f"{seated}; {live_screen}", as_principal=seated)
                    _assert_same_refusal(stale_with_account, denied, clears_grant=True)

        check_route("range")
        check_route("presence")

    with connect(dsn) as conn:
        durable = {key for (key,) in conn.execute("SELECT registration FROM campaign.audio_presence").fetchall()}
    assert durable == registrations and len(durable) == (6 if lifecycle == "live" else 0)


def test_signed_live_gm_audio_hides_foreign_sessions_cues_and_presence(
    dsn: str, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> None:
    """T-2 for mounted GM audio state, presence, settings, Play and Stop."""
    import httpx

    from service import campaign_identity as ident
    from service.assets_api import MediaRuntime
    from service.jobs import PostgresJobQueue
    from service.workbench_api import NOT_FOUND_DETAIL

    world = _pg_world(dsn, fill=True)
    request.addfinalizer(world.db.close)
    owners = (world.owner, world.other_owner)
    with connect(dsn) as conn:
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id = ANY(%s)", (list(owners),))
    campaigns = {owner: _campaign(world, owner=owner) for owner in owners}
    sessions, cues, seats, titles = {}, {}, {}, {}
    for index, (owner, player) in enumerate(zip(owners, world.players[:2], strict=True), start=1):
        campaign = campaigns[owner]
        sessions[owner] = _session(world, campaign, owner=owner).id
        seats[owner] = _seat(world, campaign, "confirmed", player)
        titles[owner] = f"Private sound {owner}"
        _, cues[owner] = _ready_ambience(dsn, campaign, owner, asset_number=index, title=titles[owner])

    missing_campaign = ident.new_id(ident.CAMPAIGN)
    missing_session = ident.new_id(ident.TABLE_SESSION)
    missing_cue = ident.new_id(ident.CUE)
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    monkeypatch.delitem(appmod.app.dependency_overrides, appmod.require_session, raising=False)
    runtime = MediaRuntime(InMemoryObjectStore(), PostgresAssetStore(PostgresJobQueue(world.db)))
    now = datetime.now(UTC)
    monkeypatch.setitem(appmod.app.dependency_overrides, appmod._media, lambda: runtime)
    monkeypatch.setitem(appmod.app.dependency_overrides, cues_api.get_clock, lambda: lambda: now)
    monkeypatch.setattr(ratelimit, "workbench_write_limiter", ratelimit.SlidingWindowLimiter(
        config.WORKBENCH_WRITE_RATE_LIMIT_PER_ACCOUNT, config.WORKBENCH_WRITE_RATE_LIMIT_WINDOW_S,
    ))

    def durable_state() -> dict[str, list[tuple[str]]]:
        with connect(dsn) as conn:
            return {
                table: conn.execute(f"SELECT to_jsonb(r)::text AS payload FROM {table} r ORDER BY payload").fetchall()
                for table in (
                    "campaign.table_sessions", "campaign.audio_cues", "campaign.audio_slots",
                    "campaign.audio_commands", "campaign.audio_presence", "campaign.authz_state",
                    "audit.events", "app.jobs",
                )
            }

    def same_refusal(foreign: httpx.Response, absent: httpx.Response) -> None:
        assert (absent.status_code, absent.json()) == (404, {"detail": dict(NOT_FOUND_DETAIL)})
        _assert_same_refusal(foreign, absent)
        assert foreign.headers["cache-control"] == "no-store"
        assert "x-table-audio-enabled" not in foreign.headers and "x-table-audio-epoch" not in foreign.headers

    with closing(_http(world, monkeypatch)) as client:
        def send(caller, campaign, session, suffix="", body=None):
            signed = encode_session(SessionData(caller, "dm"), config.SESSION_SECRET)
            return client.request(
                "GET" if body is None else "POST", f"/campaigns/{campaign}/sessions/{session}/audio{suffix}",
                json=body, headers={"Cookie": f"{config.SESSION_COOKIE_NAME}={signed}", "Origin": "https://testserver"},
            )

        plays, pictures, presences = {}, {}, {}
        for index, owner in enumerate(owners):
            campaign, session = campaigns[owner], sessions[owner]
            play = {
                "schema_version": 1, "command_id": _command(), "cue_id": cues[owner], "loop": True, "audio_epoch": 0,
            }
            playing = send(owner, campaign, session, "/play", play)
            assert playing.status_code == 200, playing.text
            ambience, silence = playing.json()
            assert ambience["slot"] == "ambience" and ambience["audio_epoch"] == 1
            assert (ambience["playing"]["cue_id"], ambience["playing"]["title"]) == (cues[owner], titles[owner])
            assert silence["playing"] is None
            assert send(owner, campaign, session).content == playing.content
            presence = send(owner, campaign, session, "/presence")
            assert presence.status_code == 200
            assert presence.headers["x-table-audio-enabled"] == "1" and presence.headers["x-table-audio-epoch"] == "1"
            assert presence.json()["participants"] == [{
                "participant_id": seats[owner], "alias": f"Seat {world.players[index]}", "audio": "absent",
            }]
            plays[owner], pictures[owner], presences[owner] = play, playing.content, presence.content

        before = durable_state()
        assert len(before["campaign.audio_commands"]) == len(before["campaign.audio_slots"]) == 2
        for caller, target in zip(owners, reversed(owners), strict=True):
            own, rival = campaigns[caller], campaigns[target]
            own_session, rival_session = sessions[caller], sessions[target]
            stale = {**plays[caller], "command_id": _command()}
            stale_reply = send(caller, own, own_session, "/play", stale)
            assert stale_reply.status_code == 409 and stale_reply.json()["detail"]["code"] == "conflict"
            for suffix, body in (
                ("", None), ("/presence", None),
                ("/settings", {"schema_version": 1, "command_id": _command(), "enabled": True, "audio_epoch": 1}),
                ("/settings", {"schema_version": 1, "command_id": _command(), "enabled": False}),
                ("/play", plays[target]),
                ("/stop", {"schema_version": 1, "command_id": _command(), "cue_id": None}),
                ("/stop", {"schema_version": 1, "command_id": _command(), "cue_id": cues[target]}),
            ):
                same_refusal(send(caller, rival, rival_session, suffix, body),
                             send(caller, missing_campaign, rival_session, suffix, body))
                same_refusal(send(caller, own, rival_session, suffix, body),
                             send(caller, own, missing_session, suffix, body))
            fresh = {**stale, "audio_epoch": 1}
            same_refusal(send(caller, own, own_session, "/play", {**fresh, "cue_id": cues[target]}),
                         send(caller, own, own_session, "/play", {**fresh, "cue_id": missing_cue}))

        assert durable_state() == before
        for owner in owners:
            assert send(owner, campaigns[owner], sessions[owner]).content == pictures[owner]
            assert send(owner, campaigns[owner], sessions[owner], "/presence").content == presences[owner]

        owner, other = owners
        own, session = campaigns[owner], sessions[owner]
        initial = send(owner, own, session).json()
        for epoch, cue in enumerate((cues[other], missing_cue), start=2):
            miss = {"schema_version": 1, "command_id": _command(), "cue_id": cue}
            fenced = send(owner, own, session, "/stop", miss)
            assert fenced.status_code == 200
            assert fenced.json() == [{**frame, "audio_epoch": epoch} for frame in initial]
        after_misses = durable_state()
        assert after_misses["campaign.audio_slots"] == before["campaign.audio_slots"]
        with connect(dsn) as conn:
            unmatched = conn.execute(
                "SELECT session_id, cue_id FROM campaign.audio_commands WHERE operation = 'stop'",
            ).fetchall()
        assert sorted(unmatched) == sorted([(session, cues[other]), (session, missing_cue)])

        stop = {"schema_version": 1, "command_id": _command(), "cue_id": cues[owner]}
        cleared = send(owner, own, session, "/stop", stop)
        assert cleared.status_code == 200 and all(frame["playing"] is None for frame in cleared.json())
        assert {frame["audio_epoch"] for frame in cleared.json()} == {4}
        after_stop = durable_state()
        assert send(owner, own, session, "/stop", stop).content == cleared.content
        same_refusal(send(other, own, session, "/stop", stop),
                     send(other, missing_campaign, session, "/stop", stop))
        assert durable_state() == after_stop

        disable = {"schema_version": 1, "command_id": _command(), "enabled": False}
        disabled = send(owner, own, session, "/settings", disable)
        assert disabled.status_code == 200 and disabled.json()["enabled"] is False
        assert send(owner, own, session, "/presence").headers["x-table-audio-enabled"] == "0"
        assert send(other, campaigns[other], sessions[other]).content == pictures[other]
        assert send(other, campaigns[other], sessions[other], "/presence").content == presences[other]
