"""The media upload route against a real PostgreSQL (agent-forge-harness-1kg.8.1.2).

AC 7 — **no request holds a database connection while bytes move**
(requirement 3.8, SEC-35). The route's object store is wrapped so that at every
chunk boundary — the body streaming to `tmp/`, the copy to the scratch
directory, the processed object's write — it opens `DB_POOL_MAX` concurrent
transactions on the route's own `Database` and requires every one of them to be
acquired within `DB_POOL_TIMEOUT_S` (`docs/migrations.md` section 5). It cannot
pass while the request holds a gate permit: one of the probes would find the
pool one short and time out. The twin has no permits, so this is PostgreSQL's.

Requires DATABASE_URL (CI sets it for this file, `.github/workflows/ci.yml`,
pinned by `service/tests/test_ci_workflow.py`). Without it every test skips.
"""

from __future__ import annotations

import io
import threading
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import UTC, datetime
from typing import Any, cast

import pytest
from _pg import connect, needs_db, throwaway_database
from fastapi.testclient import TestClient
from PIL import Image

from service import app as appmod
from service import asset_jobs, assets_api
from service import migrations as mig
from service.app import app, get_timeline_database, get_timeline_store, require_session
from service.asset_store import PostgresAssetStore, new_object_key, new_tmp_key
from service.db import Database, PoolSettings
from service.jobs import JobRunner, PostgresJobQueue
from service.media_objects import WAVEFORM_NAME, InMemoryObjectStore, MediaSettings, ObjectPage, ObjectStat
from service.session import SessionData
from service.timeline_store import PostgresTimelineStore
from service.workbench_api import reauth_failed

pytestmark = needs_db

# justification: `cast(Any, ...)` hands the probing double to a Protocol-typed
# parameter, and reads the unit's connection without narrowing its type.

CAMPAIGN = "cmp_" + "u" * 22
#: `docs/migrations.md` section 5: the gate's permits and how long a request
#: waits for one. The route's own database is built with exactly these.
POOL = PoolSettings()


@pytest.fixture
def dsn() -> Iterator[str]:
    with throwaway_database("assetsapi") as target:
        mig.migrate(target)
        yield target


@pytest.fixture
def owner(dsn: str) -> int:
    with connect(dsn) as conn:
        gm = int(conn.execute(
            "INSERT INTO auth.users (email, password_hash) VALUES ('gm@example.com', 'x') RETURNING id"
        ).fetchone()[0])
        conn.execute("INSERT INTO campaign.campaigns (id, owner_id, name) VALUES (%s, %s, 'Nocturne')",
                     (CAMPAIGN, gm))
    return gm


class Probing:
    """An object store that, at every chunk boundary, takes every permit the
    gate has — all at once — and records each one that did not come."""

    def __init__(self, db: Database) -> None:
        self.inner = InMemoryObjectStore()
        self.db = db
        self.probes = 0
        self.failures: list[str] = []

    def _probe(self) -> None:
        self.probes += 1
        together = threading.Barrier(POOL.sync_max)
        failures: list[str] = []

        def hold() -> None:
            try:
                with self.db.transaction() as unit:
                    cast(Any, unit).conn.execute("SELECT 1")
                    together.wait(timeout=POOL.acquire_timeout_s)
            except Exception as exc:  # noqa: BLE001 - every failure is the finding
                failures.append(type(exc).__name__)

        threads = [threading.Thread(target=hold) for _ in range(POOL.sync_max)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=POOL.acquire_timeout_s * 3)
        self.failures += failures

    def put_stream(self, key: str, chunks: Iterable[bytes], *, max_bytes: int) -> int:
        def probed() -> Iterator[bytes]:
            for chunk in chunks:
                self._probe()
                yield chunk

        return self.inner.put_stream(key, probed(), max_bytes=max_bytes)

    def get_stream(self, key: str, *, offset: int = 0, length: int | None = None) -> Iterator[bytes]:
        found = self.inner.get_stream(key, offset=offset, length=length)

        def probed() -> Iterator[bytes]:
            for chunk in found:
                self._probe()
                yield chunk

        return probed()

    def stat_object(self, key: str) -> ObjectStat | None:
        return self.inner.stat_object(key)

    def delete_object(self, key: str) -> None:
        self.inner.delete_object(key)

    def list_objects(self, prefix: str, *, older_than: datetime, start_after: str | None = None,
                     limit: int) -> ObjectPage:
        return self.inner.list_objects(prefix, older_than=older_than, start_after=start_after, limit=limit)

    def reachable(self) -> bool:
        return True


def test_no_connection_is_held_while_an_upload_moves_bytes(
    dsn: str, owner: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (POOL.sync_max, POOL.acquire_timeout_s) == (4, 5)
    db = Database(dsn, PoolSettings(sync_max=POOL.sync_max, async_max=0, acquire_timeout_s=POOL.acquire_timeout_s))
    objects = Probing(db)
    runtime = assets_api.MediaRuntime(cast(Any, objects), PostgresAssetStore(PostgresJobQueue(db)))
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    app.dependency_overrides[get_timeline_database] = lambda: db
    app.dependency_overrides[appmod._media] = lambda: runtime
    app.dependency_overrides[require_session] = lambda: SessionData(user_id=owner, role="dm")
    image = io.BytesIO()
    Image.new("RGB", (64, 48), (1, 2, 3)).save(image, "PNG")
    try:
        client = TestClient(app)
        made = client.post(f"/campaigns/{CAMPAIGN}/assets", json={
            "schema_version": 1, "command_id": "cmd-db-upload-0000001", "campaign_id": CAMPAIGN, "kind": "image",
            "media_type": "image/png", "size_bytes": len(image.getvalue()), "alt": "A test card"})
        assert made.status_code == 201, made.text
        answer = client.put(f"/campaigns/{CAMPAIGN}/assets/{made.json()['asset_id']}/bytes",
                            content=image.getvalue(), headers={"content-type": "image/png"})
        assert answer.status_code == 200, answer.text
        assert answer.json()["state"] == "ready"
    finally:
        for dependency in (get_timeline_database, appmod._media, require_session):
            app.dependency_overrides.pop(dependency, None)
        db.close()
    assert objects.probes >= 3, "the stream in, the copy out and the processed write were each probed"
    assert objects.failures == []


def test_an_owned_image_can_be_attached_and_saved_once_and_reused_after_reload(
    dsn: str, owner: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from service import campaign_identity as ident
    from service.conversation_store import new_conversation_id
    from service.timeline_store import EntryInvalid, new_entry_id

    db = Database(dsn, PoolSettings(sync_max=4, async_max=0))
    runtime = assets_api.MediaRuntime(InMemoryObjectStore(), PostgresAssetStore(PostgresJobQueue(db)))
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    monkeypatch.setitem(app.dependency_overrides, get_timeline_database, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, get_timeline_store, PostgresTimelineStore)
    monkeypatch.setitem(app.dependency_overrides, appmod._media, lambda: runtime)
    principal = SessionData(user_id=owner, role="dm")
    monkeypatch.setitem(app.dependency_overrides, require_session, lambda: principal)
    other = ident.new_id(ident.CAMPAIGN)
    audio = ident.new_id(ident.ASSET)
    thread, sage, outsider, archived = (new_conversation_id() for _ in range(4))
    with connect(dsn) as conn:
        foreign_owner = conn.execute(
            "INSERT INTO auth.users (email, password_hash) VALUES ('reader@example.org','x') RETURNING id"
        ).fetchone()[0]
        conn.execute("INSERT INTO campaign.campaigns (id,owner_id,name) VALUES (%s,%s,'Other')", (other, owner))
        for cid, campaign, mode in [(thread, CAMPAIGN, "gm"), (sage, CAMPAIGN, "sage"),
                                    (outsider, other, "gm"), (archived, CAMPAIGN, "gm")]:
            conn.execute("INSERT INTO chat.conversations (conversation_id,user_id,campaign_id,started_mode) "
                         "VALUES (%s,%s,%s,%s)", (cid, owner, campaign, mode))
        conn.execute("UPDATE chat.conversations SET archived_at=now() WHERE conversation_id=%s", (archived,))
        conn.execute(
            "INSERT INTO campaign.assets (id,campaign_id,kind,state,declared_media_type,declared_size_bytes,"
            "media_type,size_bytes,duration_ms,object_key,tmp_key) "
            "VALUES (%s,%s,'audio','ready','audio/mpeg',10,'audio/mpeg',10,90,%s,%s)",
            (audio, CAMPAIGN, new_object_key(), new_tmp_key()),
        )
    buffer = io.BytesIO()
    Image.new("RGB", (16, 20)).save(buffer, "PNG")
    now = datetime.now(UTC)
    try:
        with closing(TestClient(app)) as client:
            collection = f"/campaigns/{CAMPAIGN}/assets"
            made = client.post(collection, json={
                "schema_version": 1, "campaign_id": CAMPAIGN, "command_id": "cmd_image_attach_pg_01", "kind": "image",
                "media_type": "image/png", "size_bytes": len(buffer.getvalue()), "alt": "North gate",
            })
            assert made.status_code == 201, made.text
            aid = made.json()["asset_id"]
            path = f"{collection}/{aid}"

            def attach(use="map", conversation=thread, asset=path):
                return client.post(asset + "/attach", json={
                    "schema_version": 1, "conversation_id": conversation, "use": use,
                })

            def promote(entry_id, conversation=thread):
                return client.post(f"/campaigns/{CAMPAIGN}/conversations/{conversation}/timeline/{entry_id}/promote")

            assert attach().status_code == 404
            assert attach(asset=f"{collection}/{audio}").status_code == 404
            uploaded = client.put(path + "/bytes", content=buffer.getvalue(), headers={"content-type": "image/png"})
            assert uploaded.is_success
            for wrong in (sage, outsider, archived):
                assert attach(conversation=wrong).status_code == 404
            assert attach(asset=f"/campaigns/{other}/assets/{aid}").status_code == 404
            principal = SessionData(user_id=foreign_owner, role="dm")
            assert attach().status_code == 404
            principal = SessionData(user_id=owner, role="dm")
            with ThreadPoolExecutor(max_workers=2) as executor:
                first, second = list(executor.map(lambda _: attach(), range(2)))
            assert first.status_code == second.status_code == 200, first.text
            card = first.json()
            assert card == second.json()
            assert set(card) == {"schema_version", "entry_kind", "entry_id", "created_at", "use", "asset_id"}
            assert (card["entry_kind"], card["asset_id"], card["use"]) == ("attached_image", aid, "map")
            with db.transaction() as unit, pytest.raises(EntryInvalid):
                PostgresTimelineStore().append(
                    unit, sage, card, datetime.fromisoformat(card["created_at"]), owner_id=owner,
                )
            assert client.get(f"/conversations/{thread}/timeline").json()["items"] == [card]
            portrait = attach(use="portrait").json()
            assert portrait["entry_id"] != card["entry_id"]
            assert promote(card["entry_id"], sage).status_code == 404
            with ThreadPoolExecutor(max_workers=2) as executor:
                first, second = list(executor.map(promote, [card["entry_id"]] * 2))
            assert first.status_code == second.status_code == 200, first.text
            handout = first.json()
            assert second.json() == handout
            reference = {"asset_id": aid, "media_type": "image", "alt": "North gate", "width": 16, "height": 20}
            assert handout["data"] == {"name": "North gate", "portrait": reference} and handout["type"] == "handout"
            assert handout["version"]["author"] == "gm"
            renamed = client.patch(f"/campaigns/{CAMPAIGN}/documents/{handout['document_id']}", json={
                "schema_version": 1, "type": "handout", "type_version": 1,
                "base_write_revision": handout["write_revision"], "fields": {"name": "The gatehouse"},
            })
            assert renamed.is_success, renamed.text
            handout = renamed.json()
            assert promote(card["entry_id"]).json() == handout
            # A retained generation result also saves the current, authorized metadata.
            generated = new_entry_id()
            with db.transaction() as unit:
                PostgresTimelineStore().append(unit, thread, {
                    "schema_version": 1, "entry_kind": "tool", "entry_id": generated, "created_at": now,
                    "brief": "A picture", "invocation": {
                        "schema_version": 1, "invocation_id": "inv_image_tool_01", "tool_id": "portrait",
                        "status": "done", "created_at": now, "updated_at": now, "attempt": 1,
                        "cancel_requested": False, "error": None, "result": {
                            "tool_id": "portrait", "result_kind": "media", "prose": "", "suggestions": [],
                            "asset": {**reference, "alt": "Old"},
                        },
                    },
                }, now, owner_id=owner)
            recovered = promote(generated)
            assert recovered.status_code == 200, recovered.text
            assert recovered.json()["data"] == {"name": "North gate", "portrait": reference}
            monkeypatch.setitem(appmod._state, "media_settings", MediaSettings())
            assert attach().status_code == 404
            assert promote(card["entry_id"]).status_code == 404
            monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
            with connect(dsn) as conn:
                conn.execute("UPDATE campaign.campaigns SET archived_at=now() WHERE id=%s", (CAMPAIGN,))
            assert attach().status_code == 404
            assert promote(portrait["entry_id"]).status_code == 404
            with connect(dsn) as conn:
                conn.execute("UPDATE campaign.campaigns SET archived_at=NULL WHERE id=%s", (CAMPAIGN,))
            assert client.delete(path).status_code == 204
            assert attach().status_code == 404
            assert promote(portrait["entry_id"]).status_code == 404
            assert promote(card["entry_id"]).json() == handout
            assert client.get(path).status_code == 404
            with connect(dsn) as conn:
                assert conn.execute("SELECT count(*) FROM campaign.assets WHERE kind='image'").fetchone()[0] == 1
    finally:
        db.close()


def test_cues_are_private_idempotent_paginated_and_follow_the_asset(
    dsn: str, owner: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from service import campaign_identity as ident
    from service.conversation_store import new_conversation_id

    first, second, long, pending, foreign = (ident.new_id(ident.ASSET) for _ in range(5))
    other = ident.new_id(ident.CAMPAIGN)
    second_campaign = ident.new_id(ident.CAMPAIGN)
    thread, second_thread, legacy_thread, other_campaign_thread = (new_conversation_id() for _ in range(4))
    with connect(dsn) as conn:
        outsider = int(conn.execute(
            "INSERT INTO auth.users (email, password_hash) VALUES ('other@example.com', 'x') RETURNING id"
        ).fetchone()[0])
        conn.execute("INSERT INTO campaign.campaigns (id, owner_id, name) VALUES (%s, %s, 'Other')", (other, outsider))
        conn.execute("INSERT INTO campaign.campaigns (id, owner_id, name) VALUES (%s, %s, 'Next')",
                     (second_campaign, owner))
        for conversation, campaign in [(thread, CAMPAIGN), (second_thread, CAMPAIGN),
                                       (legacy_thread, None), (other_campaign_thread, second_campaign)]:
            conn.execute(
                "INSERT INTO chat.conversations (conversation_id, user_id, campaign_id, started_mode) "
                "VALUES (%s,%s,%s,'gm')",
                (conversation, owner, campaign),
            )
        for asset, campaign, duration in [(first, CAMPAIGN, 900), (second, CAMPAIGN, 1500),
                                         (long, CAMPAIGN, 31_000), (foreign, other, 900)]:
            conn.execute(
                "INSERT INTO campaign.assets (id, campaign_id, kind, state, declared_media_type, declared_size_bytes, "
                "media_type, size_bytes, duration_ms, object_key, tmp_key) "
                "VALUES (%s,%s,'audio','ready','audio/mpeg',100,'audio/mpeg',100,%s,%s,%s)",
                (asset, campaign, duration, new_object_key(), new_tmp_key()),
            )
        conn.execute(
            "INSERT INTO campaign.assets (id, campaign_id, kind, state, declared_media_type, declared_size_bytes, "
            "object_key, tmp_key) VALUES (%s,%s,'audio','uploading','audio/mpeg',100,%s,%s)",
            (pending, CAMPAIGN, new_object_key(), new_tmp_key()),
        )
    db = Database(dsn, PoolSettings(async_max=0))
    runtime = assets_api.MediaRuntime(InMemoryObjectStore(), PostgresAssetStore(PostgresJobQueue(db)))
    principal = SessionData(user_id=owner, role="dm")
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    monkeypatch.setitem(app.dependency_overrides, get_timeline_database, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, get_timeline_store, PostgresTimelineStore)
    monkeypatch.setitem(app.dependency_overrides, appmod._media, lambda: runtime)
    monkeypatch.setitem(app.dependency_overrides, require_session, lambda: principal)
    prefix = f"/campaigns/{CAMPAIGN}/cues"
    try:
        with closing(TestClient(app)) as client:
            def post(asset: str, title: str, command: str):
                return client.post(prefix, json={
                    "schema_version": 1, "campaign_id": CAMPAIGN, "asset_id": asset,
                    "command_id": command, "title": title, "kind": "one_shot",
                })

            def listed(**overrides: object):
                return client.post(prefix + "/list", json={
                    "schema_version": 1, "campaign_id": CAMPAIGN, "search": "", "sort": "name",
                    "archived": False, **overrides,
                })

            assert client.get(prefix + "/capability").status_code == 204
            assert client.get(f"/campaigns/{CAMPAIGN}/assets/{pending}/status").json()["state"] == "uploading"
            assert post(foreign, "Private foreign sound", "cmd-cue-foreign-01").status_code == 404
            assert post(pending, "An unfinished sound", "cmd-cue-pending-01").status_code == 409
            assert post(long, "Long sound", "cmd-cue-too-long-01").status_code == 422
            made = post(first, "Storm % at dusk", "cmd-cue-created-01")
            assert made.status_code == 201, made.text
            assert made.headers["cache-control"] == "no-store"
            cue_id = made.json()["cue_id"]
            assert made.json()["duration_ms"] == 900
            assert post(first, "Storm % at dusk", "cmd-cue-created-01").json()["cue_id"] == cue_id

            def attach(conversation: str):
                return client.post(f"{prefix}/{cue_id}/attach", json={
                    "schema_version": 1, "conversation_id": conversation,
                })

            assert attach(legacy_thread).status_code == 404
            assert attach(other_campaign_thread).status_code == 404
            with ThreadPoolExecutor(max_workers=2) as executor:
                first_attach, second_attach = list(executor.map(attach, [thread, thread]))
            assert first_attach.status_code == 200, first_attach.text
            assert first_attach.json() == second_attach.json()
            attached = first_attach.json()
            assert attached["entry_kind"] == "attached_cue" and attached["cue_id"] == cue_id
            assert set(attached) == {"schema_version", "entry_kind", "entry_id", "cue_id", "created_at"}
            assert client.get(f"/conversations/{thread}/timeline").json()["items"] == [attached]
            assert client.get(f"/conversations/{second_thread}/timeline").json()["items"] == []
            assert client.get(f"{prefix}/{cue_id}").json()["title"] == "Storm % at dusk"
            assert post(first, "Duplicate", "cmd-cue-created-02").status_code == 409
            assert post(second, "Bell", "cmd-cue-created-03").status_code == 201
            page = listed(limit=1).json()
            assert [cue["title"] for cue in page["items"]] == ["Bell"]
            assert [cue["title"] for cue in listed(limit=1, cursor=page["next_cursor"]).json()["items"]] == [
                "Storm % at dusk"
            ]
            assert [cue["cue_id"] for cue in listed(search="% at").json()["items"]] == [cue_id]
            rename = client.patch(f"{prefix}/{cue_id}", json={"schema_version": 1, "title": "Rain"})
            assert rename.json()["kind"] == "one_shot"
            assert rename.json()["title"] == "Rain"
            assert client.post(f"{prefix}/{cue_id}/archive").json()["archived"] is True
            assert attach(second_thread).status_code == 404
            assert client.get(f"{prefix}/{cue_id}").json()["title"] == "Rain"
            assert [cue["title"] for cue in listed(archived=True).json()["items"]] == ["Rain"]
            assert client.post(f"{prefix}/{cue_id}/restore").json()["archived"] is False

            principal = SessionData(user_id=outsider, role="dm")
            assert listed().status_code == 404
            assert attach(thread).status_code == 404
            assert client.get(f"{prefix}/{cue_id}").status_code == 404
            assert client.get(f"/conversations/{thread}/timeline").status_code == 404
            assert client.get(f"/campaigns/{CAMPAIGN}/assets/{first}/status").status_code == 404
            assert client.post(f"{prefix}/{cue_id}/archive").status_code == 404
            principal = SessionData(user_id=owner, role="dm")
            with connect(dsn) as conn:
                conn.execute("DELETE FROM campaign.assets WHERE id = %s", (first,))
            assert [cue["title"] for cue in listed().json()["items"]] == ["Bell"]
            assert client.post(f"{prefix}/{cue_id}/archive").status_code == 404
            assert client.get(f"{prefix}/{cue_id}").status_code == 404
            assert client.get(f"/conversations/{thread}/timeline").json()["items"] == [attached]
            monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=False, store="memory"))
            dark = listed()
            missing = client.post(f"{prefix}/missing", json={})
            assert (dark.status_code, dark.content) == (missing.status_code, missing.content)
    finally:
        db.close()


def test_live_cue_controls_and_archive_confirmation(
    dsn: str, owner: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from service import campaign_identity as ident
    from service import ratelimit

    asset, session = ident.new_id(ident.ASSET), ident.new_id(ident.TABLE_SESSION)
    with connect(dsn) as conn:
        conn.execute(
            "INSERT INTO campaign.assets (id, campaign_id, kind, state, declared_media_type, declared_size_bytes, "
            "media_type, size_bytes, duration_ms, object_key, tmp_key) "
            "VALUES (%s,%s,'audio','ready','audio/mpeg',100,'audio/mpeg',100,30000,%s,%s)",
            (asset, CAMPAIGN, new_object_key(), new_tmp_key()),
        )
        conn.execute(
            "INSERT INTO campaign.table_sessions (id, campaign_id, gm_user_id, state, expires_at) "
            "VALUES (%s,%s,%s,'live',now() + interval '1 hour')", (session, CAMPAIGN, owner),
        )

    with closing(Database(dsn, PoolSettings(async_max=0))) as db, closing(TestClient(app)) as client:
        runtime = assets_api.MediaRuntime(InMemoryObjectStore(), PostgresAssetStore(PostgresJobQueue(db)))
        principal = SessionData(user_id=owner, role="dm")
        monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
        monkeypatch.setitem(app.dependency_overrides, appmod._media, lambda: runtime)
        monkeypatch.setitem(app.dependency_overrides, require_session, lambda: principal)
        monkeypatch.setitem(app.dependency_overrides, get_timeline_database, lambda: db)
        monkeypatch.setattr(ratelimit, "workbench_write_limiter", ratelimit.SlidingWindowLimiter(60, 3600))
        monkeypatch.setattr(ratelimit, "reveal_stop_limiter", ratelimit.SlidingWindowLimiter(60, 3600))
        prefix = f"/campaigns/{CAMPAIGN}"
        audio = f"{prefix}/sessions/{session}/audio"
        made = client.post(f"{prefix}/cues", json={
            "schema_version": 1, "campaign_id": CAMPAIGN, "command_id": "cmd-cue-playback-001",
            "asset_id": asset, "kind": "one_shot", "title": "Bell",
        })
        assert made.status_code == 201, made.text
        cue = made.json()["cue_id"]
        archive = f"{prefix}/cues/{cue}/archive"
        play = {"schema_version": 1, "cue_id": cue, "command_id": "cmd-cue-playback-002", "loop": False,
                "audio_epoch": 0}
        stop = {"schema_version": 1, "cue_id": None, "command_id": "cmd-cue-playback-003"}
        state = client.get(audio)
        assert state.status_code == 200 and state.headers["cache-control"] == "no-store"
        assert [(frame["slot"], frame["playing"]) for frame in state.json()] == [
            ("ambience", None), ("one_shot", None),
        ]

        principal = SessionData(user_id=owner + 1, role="dm")
        refusals = [
            client.get(audio), client.post(f"{audio}/play", json=play), client.post(f"{audio}/stop", json=stop),
        ]
        assert all(r.status_code == 404 and r.content == refusals[0].content for r in refusals)
        principal = SessionData(user_id=owner, role="player")
        assert client.post(f"{audio}/play", json=play).status_code == 403
        principal = SessionData(user_id=owner, role="dm")
        assert client.post(f"{audio}/play", headers={"origin": "https://other.example"}, json=play).status_code == 403
        assert client.post(f"{audio}/play", json={**play, "audio_epoch": 11}).status_code == 409
        assert client.post(f"{audio}/play", json={**play, "loop": True}).status_code == 422
        heard = client.post(f"{audio}/play", json=play)
        assert heard.status_code == 200, heard.text
        assert heard.json()[1]["playing"]["cue_id"] == cue
        assert client.post(f"{audio}/play", json=play).json() == heard.json()
        assert client.post(archive).status_code == 409
        assert client.get(audio).json() == heard.json()
        assert client.post(archive, params={"confirm_stop": "true"}).json()["archived"] is True
        silent = client.get(audio).json()
        assert all(frame["playing"] is None for frame in silent)
        assert silent[1]["seq"] == heard.json()[1]["seq"] + 1

        # SEC-35: exhaust both the ordinary write and the separate reveal Stop budgets.
        monkeypatch.setattr(ratelimit, "workbench_write_limiter", ratelimit.SlidingWindowLimiter(1, 3600))
        client.post(f"{audio}/play", json=play)
        assert client.post(f"{audio}/play", json=play).status_code == 429
        monkeypatch.setattr(ratelimit, "reveal_stop_limiter", ratelimit.SlidingWindowLimiter(1, 3600))
        ratelimit.check_reveal_stop(owner)
        with pytest.raises(ratelimit.RateLimited):
            ratelimit.check_reveal_stop(owner)
        stopped = client.post(f"{audio}/stop", json=stop)
        assert stopped.status_code == 200, stopped.text
        assert client.post(f"{audio}/stop", json=stop).json() == stopped.json()
        monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=False, store="memory"))
        assert client.get(audio).status_code == 404


def test_archived_cue_delete_reauthenticates_and_cleans_up_audio_and_waveform(
    dsn: str, owner: int, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from service import campaign_identity as ident

    asset, object_key, tmp_key = ident.new_id(ident.ASSET), new_object_key(), new_tmp_key()
    waveform_key = f"{object_key}/{WAVEFORM_NAME}"
    with connect(dsn) as conn:
        outsider = int(conn.execute(
            "INSERT INTO auth.users (email, password_hash) VALUES ('other@example.com', 'x') RETURNING id"
        ).fetchone()[0])
        conn.execute(
            "INSERT INTO campaign.assets (id, campaign_id, kind, state, declared_media_type, declared_size_bytes, "
            "media_type, size_bytes, duration_ms, object_key, tmp_key) "
            "VALUES (%s,%s,'audio','ready','audio/mpeg',100,'audio/mpeg',100,1000,%s,%s)",
            (asset, CAMPAIGN, object_key, tmp_key),
        )
        conn.execute(
            "UPDATE campaign.media_usage SET bytes_reserved = 100, asset_count = 1 WHERE campaign_id = %s", (CAMPAIGN,),
        )
    objects = InMemoryObjectStore()
    objects.put_stream(object_key, [b"test audio"], max_bytes=100)
    objects.put_stream(waveform_key, [b'{"schema_version":1,"peaks":[0,1]}'], max_bytes=100)

    db = Database(dsn, PoolSettings(async_max=0))
    queue = PostgresJobQueue(db)
    runtime = assets_api.MediaRuntime(objects, PostgresAssetStore(queue))
    principal = SessionData(user_id=owner, role="dm")
    checking = threading.Event()
    restored = threading.Event()

    def check_password(password: str) -> None:
        if password == "restore race":
            checking.set()
            assert restored.wait(5)
        elif password != "correct password":
            reauth_failed()

    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    monkeypatch.setitem(app.dependency_overrides, get_timeline_database, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, appmod._media, lambda: runtime)
    monkeypatch.setitem(app.dependency_overrides, appmod._job_driver, lambda: None)
    monkeypatch.setitem(app.dependency_overrides, appmod.reauthenticator, lambda: check_password)
    monkeypatch.setitem(app.dependency_overrides, require_session, lambda: principal)
    prefix = f"/campaigns/{CAMPAIGN}"
    try:
        with closing(TestClient(app)) as client:
            created = client.post(f"{prefix}/cues", json={
                "schema_version": 1, "campaign_id": CAMPAIGN, "command_id": "cmd-cue-remove-0001",
                "asset_id": asset, "title": "Private bell", "kind": "one_shot",
            })
            assert created.status_code == 201, created.text
            path = f"{prefix}/cues/{created.json()['cue_id']}"

            def remove(password: str):
                return client.post(f"{path}/delete", json={"schema_version": 1, "password": password})

            assert remove("correct password").status_code == 409
            assert client.post(f"{path}/archive").status_code == 200
            wrong = remove("wrong password")
            assert wrong.status_code == 403 and wrong.json()["detail"]["code"] == "reauth_failed"
            assert client.delete(f"{prefix}/assets/{asset}").status_code == 404
            principal = SessionData(user_id=outsider, role="dm")
            assert remove("correct password").status_code == 404
            principal = SessionData(user_id=owner, role="dm")

            with ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(remove, "restore race")
                try:
                    assert checking.wait(5)
                    assert client.post(f"{path}/restore").status_code == 200
                finally:
                    restored.set()
                assert pending.result(timeout=5).status_code == 409

            assert client.post(f"{path}/archive").status_code == 200
            removed = remove("correct password")
            assert removed.status_code == 204 and removed.headers["cache-control"] == "no-store"
            assert remove("correct password").status_code == 404
            assert client.post(f"{path}/restore").status_code == 404
            assert client.get(f"{prefix}/assets/{asset}").status_code == 404
            assert client.get(f"{prefix}/assets/{asset}?rendition=waveform").status_code == 404

        with connect(dsn) as conn:
            assert conn.execute("SELECT state FROM campaign.assets WHERE id = %s", (asset,)).fetchone() == ("deleted",)
            assert conn.execute("SELECT id FROM campaign.audio_cues WHERE asset_id = %s", (asset,)).fetchone() is None
            assert conn.execute(
                "SELECT bytes_reserved, asset_count FROM campaign.media_usage WHERE campaign_id = %s", (CAMPAIGN,),
            ).fetchone() == (0, 0)
            assert conn.execute(
                "SELECT detail FROM audit.events WHERE action = 'asset.deleted' AND object_ref = %s", (asset,),
            ).fetchall() == [({"asset_id": asset},)]
            jobs = conn.execute(
                "SELECT id FROM app.jobs WHERE kind = 'asset.delete' AND dedupe_key = %s", (asset,),
            ).fetchall()
            assert len(jobs) == 1
        runner = JobRunner(queue)
        asset_jobs.register_jobs(runner, db=db, queue=queue, objects=objects)
        runner.run_job(int(jobs[0][0]))
        assert objects.stat_object(object_key) is None and objects.stat_object(waveform_key) is None
        with connect(dsn) as conn:
            assert conn.execute("SELECT id FROM campaign.assets WHERE id = %s", (asset,)).fetchone() is None
    finally:
        db.close()


def test_signed_gm_cue_library_hides_foreign_cues_assets_threads_and_cursors(
    dsn: str, owner: int, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> None:
    """T-2 for capability, list, create, read, attach, rename, archive, restore and delete."""
    import httpx

    import config
    from service import campaign_identity as ident
    from service import ratelimit
    from service.auth_store import PostgresAuthStore
    from service.conversation_store import new_conversation_id
    from service.hashing import hash_password
    from service.session import encode_session
    from service.workbench_api import NOT_FOUND_DETAIL

    other_campaign, absent_campaign = (ident.new_id(ident.CAMPAIGN) for _ in range(2))
    absent_asset, absent_cue = ident.new_id(ident.ASSET), ident.new_id(ident.CUE)
    absent_thread = new_conversation_id()
    passwords = {owner: "correct password for first private cue owner"}
    objects = InMemoryObjectStore()
    with connect(dsn) as conn:
        other_password = "correct password for second private cue owner"
        other = int(conn.execute(
            "INSERT INTO auth.users (email, password_hash, role) VALUES ('other@example.com', %s, 'dm') RETURNING id",
            (hash_password(other_password),),
        ).fetchone()[0])
        passwords[other] = other_password
        conn.execute("UPDATE auth.users SET role = 'dm', password_hash = %s WHERE id = %s",
                     (hash_password(passwords[owner]), owner))
        conn.execute("INSERT INTO campaign.campaigns (id, owner_id, name) VALUES (%s, %s, 'Aubade')",
                     (other_campaign, other))
        campaigns = {owner: CAMPAIGN, other: other_campaign}
        threads = {account: new_conversation_id() for account in campaigns}
        assets, keys = {}, {}
        for account, campaign in campaigns.items():
            assets[account] = []
            reserved_bytes = 0
            conn.execute("INSERT INTO chat.conversations (conversation_id, user_id, campaign_id, started_mode) "
                         "VALUES (%s, %s, %s, 'gm')", (threads[account], account, campaign))
            for index in range(2):
                asset, key = ident.new_id(ident.ASSET), new_object_key()
                payload = f"Private cue audio {account}-{index}".encode()
                objects.put_stream(key, [payload], max_bytes=100)
                reserved_bytes += len(payload)
                conn.execute(
                    "INSERT INTO campaign.assets (id, campaign_id, kind, state, declared_media_type, "
                    "declared_size_bytes, media_type, size_bytes, duration_ms, object_key, tmp_key) "
                    "VALUES (%s,%s,'audio','ready','audio/mpeg',%s,'audio/mpeg',%s,1000,%s,%s)",
                    (asset, campaign, len(payload), len(payload), key, new_tmp_key()),
                )
                assets[account].append(asset)
                keys[asset] = key
            conn.execute("UPDATE campaign.media_usage SET bytes_reserved = %s, asset_count = 2 WHERE campaign_id = %s",
                         (reserved_bytes, campaign))

    db = Database(dsn, PoolSettings(async_max=0))
    request.addfinalizer(db.close)
    runtime = assets_api.MediaRuntime(objects, PostgresAssetStore(PostgresJobQueue(db)))
    origin, secret = "https://testserver", "local-signed-gm-cue-library-test-only"
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    # Local accounts and TestClient share limiter keys with other PostgreSQL tests.
    for limiter, maximum, window in (
        ("account_limiter", config.AUTH_RATE_LIMIT_PER_ACCOUNT, config.AUTH_RATE_LIMIT_WINDOW_S),
        ("source_limiter", config.AUTH_RATE_LIMIT_PER_SOURCE, config.AUTH_RATE_LIMIT_WINDOW_S),
        ("workbench_write_limiter", config.WORKBENCH_WRITE_RATE_LIMIT_PER_ACCOUNT,
         config.WORKBENCH_WRITE_RATE_LIMIT_WINDOW_S),
    ):
        monkeypatch.setattr(ratelimit, limiter, ratelimit.SlidingWindowLimiter(maximum, window))
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    monkeypatch.delitem(app.dependency_overrides, require_session, raising=False)
    for dependency, replacement in {
        get_timeline_database: lambda: db,
        appmod._media: lambda: runtime,
        appmod.get_auth_store: lambda: PostgresAuthStore(db=db),
        appmod._job_driver: lambda: None,
    }.items():
        monkeypatch.setitem(app.dependency_overrides, dependency, replacement)

    def data(campaign: str, **fields: Any) -> dict[str, Any]:
        return {"schema_version": 1, "campaign_id": campaign, **fields}

    def same_response(foreign: httpx.Response, absent: httpx.Response) -> None:
        assert (foreign.status_code, foreign.content) == (absent.status_code, absent.content)
        assert sorted(foreign.headers.multi_items()) == sorted(absent.headers.multi_items())
        assert foreign.headers["cache-control"] == "no-store"

    def same_refusal(foreign: httpx.Response, absent: httpx.Response) -> None:
        assert (absent.status_code, absent.json()) == (404, {"detail": dict(NOT_FOUND_DETAIL)})
        same_response(foreign, absent)

    def durable_state() -> dict[str, list[tuple[str]]]:
        with connect(dsn) as conn:
            return {
                table: conn.execute(f"SELECT to_jsonb(r)::text AS payload FROM {table} r ORDER BY payload").fetchall()
                for table in (
                    "campaign.audio_cues", "campaign.assets", "campaign.media_usage", "campaign.authz_state",
                    "chat.timeline_entries", "audit.events", "app.jobs",
                )
            }

    with closing(TestClient(app, base_url=origin)) as client:
        def send(
            account: int, method: str, campaign: str, suffix: str = "", body: dict[str, Any] | None = None,
        ) -> httpx.Response:
            signed = encode_session(SessionData(account, "dm"), secret)
            return client.request(method, f"/campaigns/{campaign}/cues" + suffix, json=body, headers={
                "Cookie": f"{config.SESSION_COOKIE_NAME}={signed}", "Origin": origin,
            })

        created, cursors = {}, {}
        page = {"search": "", "sort": "name", "archived": False, "limit": 1}
        for account, campaign in campaigns.items():
            assert send(account, "GET", campaign, "/capability").status_code == 204
            created[account] = []
            for index, asset in enumerate(assets[account]):
                added = send(account, "POST", campaign, body=data(
                    campaign, command_id=f"cmd-signed-cue-{account:04d}-{index:04d}", asset_id=asset,
                    title=f"Private cue {account}-{index}", kind="one_shot",
                ))
                assert added.status_code == 201, added.text
                created[account].append(added.json()["cue_id"])
            first = send(account, "POST", campaign, "/list", data(campaign, **page)).json()
            cursors[account] = first["next_cursor"]
            assert cursors[account] == created[account][0]
            second = send(account, "POST", campaign, "/list", data(campaign, **page, cursor=cursors[account])).json()
            assert [cue["cue_id"] for cue in second["items"]] == [created[account][1]]
            attached = send(account, "POST", campaign, f"/{created[account][0]}/attach",
                            {"schema_version": 1, "conversation_id": threads[account]})
            assert attached.status_code == 200 and attached.json()["cue_id"] == created[account][0]

        before = durable_state()
        before_objects = {key: objects.stat_object(key) for key in keys.values()}
        assert len(before_objects) == 4 and all(before_objects.values())
        assert len(before["campaign.audio_cues"]) == 4 and len(before["chat.timeline_entries"]) == 2
        for caller, target in ((owner, other), (other, owner)):
            own, foreign = campaigns[caller], campaigns[target]
            own_cue, rival_cue = created[caller][0], created[target][0]
            attach = {"schema_version": 1, "conversation_id": threads[caller]}
            rename = {"schema_version": 1, "title": "Changed title"}
            remove = {"schema_version": 1, "password": passwords[caller]}
            conflict = send(caller, "POST", own, f"/{own_cue}/delete", remove)
            assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "conflict"
            same_refusal(send(caller, "GET", foreign, "/capability"),
                         send(caller, "GET", absent_campaign, "/capability"))
            rival_page = {**page, "cursor": cursors[target]}
            same_refusal(send(caller, "POST", foreign, "/list", data(foreign, **rival_page)),
                         send(caller, "POST", absent_campaign, "/list", data(absent_campaign, **rival_page)))
            unknown_cursor = send(caller, "POST", own, "/list", data(own, **page, cursor=absent_cue))
            assert unknown_cursor.status_code == 200 and unknown_cursor.json()["items"] == []
            same_response(send(caller, "POST", own, "/list", data(own, **page, cursor=cursors[target])), unknown_cursor)

            new_cue = {
                "command_id": "cmd-signed-cue-unknown", "title": "Candidate", "kind": "one_shot",
                "asset_id": assets[target][0],
            }
            same_refusal(send(caller, "POST", foreign, body=data(foreign, **new_cue)),
                         send(caller, "POST", absent_campaign, body=data(absent_campaign, **new_cue)))
            same_refusal(send(caller, "POST", own, body=data(own, **new_cue)),
                         send(caller, "POST", own, body=data(own, **{**new_cue, "asset_id": absent_asset})))
            for method, suffix, body in (
                ("GET", "", None), ("PATCH", "", rename), ("POST", "/attach", attach),
                ("POST", "/archive", None), ("POST", "/restore", None), ("POST", "/delete", remove),
            ):
                same_refusal(send(caller, method, foreign, f"/{rival_cue}{suffix}", body),
                             send(caller, method, absent_campaign, f"/{rival_cue}{suffix}", body))
                same_refusal(send(caller, method, own, f"/{rival_cue}{suffix}", body),
                             send(caller, method, own, f"/{absent_cue}{suffix}", body))
            same_refusal(send(caller, "POST", own, f"/{own_cue}/attach",
                              {**attach, "conversation_id": threads[target]}),
                         send(caller, "POST", own, f"/{own_cue}/attach",
                              {**attach, "conversation_id": absent_thread}))
            wrong = {**remove, "password": "wrong password for every test owner"}
            missing = send(caller, "POST", absent_campaign, f"/{rival_cue}/delete", wrong)
            assert missing.status_code == 403 and missing.json()["detail"]["code"] == "reauth_failed"
            same_response(send(caller, "POST", foreign, f"/{rival_cue}/delete", wrong), missing)
            same_response(send(caller, "POST", own, f"/{own_cue}/delete", wrong), missing)

        assert durable_state() == before
        assert {key: objects.stat_object(key) for key in keys.values()} == before_objects
        chooser = f"/{created[owner][0]}"
        renamed = send(owner, "PATCH", CAMPAIGN, chooser, {"schema_version": 1, "title": "Evening cue"})
        assert renamed.status_code == 200 and renamed.json()["title"] == "Evening cue"
        assert send(owner, "POST", CAMPAIGN, chooser + "/archive").json()["archived"] is True
        assert send(owner, "POST", CAMPAIGN, chooser + "/restore").json()["archived"] is False
        assert send(owner, "POST", CAMPAIGN, chooser + "/archive").json()["archived"] is True
        removed = send(owner, "POST", CAMPAIGN, chooser + "/delete",
                       {"schema_version": 1, "password": passwords[owner]})
        assert (removed.status_code, removed.content) == (204, b"")
        assert send(owner, "GET", CAMPAIGN, chooser).status_code == 404
        assert send(other, "GET", other_campaign, f"/{created[other][0]}").json()["title"] == f"Private cue {other}-0"
        after = durable_state()
        assert len(after["campaign.audio_cues"]) == 3
        assert after["chat.timeline_entries"] == before["chat.timeline_entries"]
        assert len(after["audit.events"]) == len(before["audit.events"]) + 1
        assert len(after["app.jobs"]) == len(before["app.jobs"]) + 1
        with connect(dsn) as conn:
            deleted = conn.execute("SELECT id FROM campaign.assets WHERE state = 'deleted'").fetchall()
            assert deleted == [(assets[owner][0],)]
            audited = conn.execute("SELECT actor_ref, object_ref FROM audit.events WHERE action = 'asset.deleted'")
            assert audited.fetchall() == [(str(owner), assets[owner][0])]
            queued = conn.execute("SELECT dedupe_key FROM app.jobs WHERE kind = 'asset.delete'")
            assert queued.fetchall() == [(assets[owner][0],)]


def test_signed_asset_writes_hide_foreign_campaigns_assets_and_attachment_targets(
    dsn: str, owner: int, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest,
) -> None:
    """T-2 across media reservation, upload, read, attach, discard and delete."""
    from datetime import timedelta

    import httpx

    import config
    from service import campaign_identity as ident
    from service import ratelimit
    from service.auth_store import PostgresAuthStore
    from service.conversation_store import new_conversation_id
    from service.media_objects import ASSETS_PREFIX, TMP_PREFIX
    from service.session import encode_session
    from service.workbench_api import NOT_FOUND_DETAIL

    rival_campaign = ident.new_id(ident.CAMPAIGN)
    absent_campaign = ident.new_id(ident.CAMPAIGN)
    absent_asset, absent_thread = ident.new_id(ident.ASSET), new_conversation_id()
    with connect(dsn) as conn:
        other = int(conn.execute(
            "INSERT INTO auth.users (email, password_hash, role) VALUES ('peer@example.com', 'x', 'dm') RETURNING id",
        ).fetchone()[0])
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id = %s", (owner,))
        conn.execute("INSERT INTO campaign.campaigns (id, owner_id, name) VALUES (%s, %s, 'Aubade')",
                     (rival_campaign, other))
        campaigns = {owner: CAMPAIGN, other: rival_campaign}
        threads = {account: new_conversation_id() for account in campaigns}
        for account, campaign in campaigns.items():
            conn.execute("INSERT INTO chat.conversations (conversation_id, user_id, campaign_id, started_mode) "
                         "VALUES (%s, %s, %s, 'gm')", (threads[account], account, campaign))

    objects = InMemoryObjectStore()
    db = Database(dsn, PoolSettings(async_max=0))
    request.addfinalizer(db.close)
    runtime = assets_api.MediaRuntime(objects, PostgresAssetStore(PostgresJobQueue(db)))
    origin, secret = "https://testserver", "local-signed-asset-write-test-only"
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    monkeypatch.setattr(ratelimit, "workbench_write_limiter", ratelimit.SlidingWindowLimiter(
        config.WORKBENCH_WRITE_RATE_LIMIT_PER_ACCOUNT, config.WORKBENCH_WRITE_RATE_LIMIT_WINDOW_S,
    ))
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    monkeypatch.delitem(app.dependency_overrides, require_session, raising=False)
    for dependency, replacement in {
        get_timeline_database: lambda: db,
        appmod._media: lambda: runtime,
        appmod.get_auth_store: lambda: PostgresAuthStore(db=db),
        appmod._job_driver: lambda: None,
    }.items():
        monkeypatch.setitem(app.dependency_overrides, dependency, replacement)

    payloads = {}
    for account in campaigns:
        image = io.BytesIO()
        Image.new("RGB", (64, 48), (account, 47, 91)).save(image, "PNG")
        payloads[account] = image.getvalue()

    def reservation(account: int, campaign: str, name: str) -> dict[str, Any]:
        return {
            "schema_version": 1, "campaign_id": campaign, "command_id": f"cmd-signed-asset-{account:04d}-{name}",
            "kind": "image", "media_type": "image/png", "size_bytes": len(payloads[account]),
            "alt": f"Private image {account}-{name}",
        }

    def durable_rows() -> dict[str, list[tuple[str]]]:
        with connect(dsn) as conn:
            return {
                table: conn.execute(f"SELECT to_jsonb(r)::text AS payload FROM {table} r ORDER BY payload").fetchall()
                for table in (
                    "campaign.assets", "campaign.asset_attachment_intents", "campaign.media_usage",
                    "chat.timeline_entries", "campaign.authz_state", "audit.events", "app.jobs",
                )
            }

    def local_objects() -> dict[str, bytes]:
        cutoff = datetime.now(UTC) + timedelta(days=1)
        return {
            key: b"".join(objects.get_stream(key))
            for prefix in (ASSETS_PREFIX, TMP_PREFIX)
            for key in objects.list_objects(prefix, older_than=cutoff, limit=100).keys
        }

    def same_response(foreign: httpx.Response, absent: httpx.Response, status: int = 404) -> None:
        assert absent.status_code == status
        if status == 404:
            assert absent.json() == {"detail": dict(NOT_FOUND_DETAIL)}
        else:
            assert absent.content == b""
        assert (foreign.status_code, foreign.content) == (status, absent.content)
        assert sorted(foreign.headers.multi_items()) == sorted(absent.headers.multi_items())
        assert foreign.headers["cache-control"] == "no-store" and "content-range" not in foreign.headers

    with closing(TestClient(app, base_url=origin)) as client:
        def send(
            account: int, method: str, campaign: str, suffix: str = "", body: dict[str, Any] | None = None,
            *, payload: bytes | None = None, extra_headers: dict[str, str] | None = None,
        ) -> httpx.Response:
            signed = encode_session(SessionData(account, "dm"), secret)
            return client.request(
                method, f"/campaigns/{campaign}/assets{suffix}", json=body, content=payload,
                headers={"Cookie": f"{config.SESSION_COOKIE_NAME}={signed}", "Origin": origin} | (extra_headers or {}),
            )

        pending, ready = {}, {}
        png = {"Content-Type": "image/png"}
        head = {"Range": "bytes=0-7"}
        for account, campaign in campaigns.items():
            assert send(account, "GET", campaign, "/upload-capability").status_code == 204
            for path, records, name in (("", pending, "pending"), ("/attachment-intents", ready, "ready")):
                reserved = send(account, "POST", campaign, path, reservation(account, campaign, name))
                assert reserved.status_code == 201 and reserved.json()["state"] == "uploading"
                records[account] = reserved.json()["asset_id"]
            asset = ready[account]
            uploaded = send(account, "PUT", campaign, f"/{asset}/bytes", payload=payloads[account], extra_headers=png)
            assert uploaded.status_code == 200 and uploaded.json()["state"] == "ready"
            downloaded = send(account, "GET", campaign, f"/{asset}", extra_headers=head)
            assert downloaded.status_code == 206 and downloaded.content == payloads[account][:8]
            thumb = send(account, "GET", campaign, f"/{asset}?rendition=thumb")
            assert thumb.status_code == 200 and thumb.headers["content-type"] == "image/webp"

        before, original_objects = durable_rows(), local_objects()
        assert len(before["campaign.assets"]) == len(original_objects) == 4
        assert len(before["campaign.asset_attachment_intents"]) == 2
        for caller, target in ((owner, other), (other, owner)):
            own, foreign = campaigns[caller], campaigns[target]
            same_response(send(caller, "GET", foreign, "/upload-capability"),
                          send(caller, "GET", absent_campaign, "/upload-capability"))
            for path, name in (("", "pending"), ("/attachment-intents", "ready")):
                body = reservation(target, foreign, name)
                # The known command and body/path mismatch both stay behind path ownership.
                same_response(send(caller, "POST", foreign, path, body),
                              send(caller, "POST", absent_campaign, path, body))
                same_response(send(caller, "POST", foreign, path, body),
                              send(caller, "POST", absent_campaign, path, {**body, "campaign_id": absent_campaign}))

            attach = {"schema_version": 1, "conversation_id": threads[caller], "use": "map"}
            for method, asset, suffix, body, headers, payload in (
                ("GET", ready[target], "/status", None, None, None),
                ("GET", ready[target], "", None, head, None),
                ("GET", ready[target], "?rendition=thumb", None, None, None),
                ("PUT", pending[target], "/bytes", None, png, payloads[target]),
                ("POST", ready[target], "/attach", attach, None, None),
                ("DELETE", ready[target], "", None, None, None),
                ("DELETE", ready[target], "/attachment-intent", None, None, None),
            ):
                options = {"extra_headers": headers, "payload": payload}
                same_response(send(caller, method, foreign, f"/{asset}{suffix}", body, **options),
                              send(caller, method, absent_campaign, f"/{asset}{suffix}", body, **options))
                nested_status = 204 if suffix == "/attachment-intent" else 404
                same_response(send(caller, method, own, f"/{asset}{suffix}", body, **options),
                              send(caller, method, own, f"/{absent_asset}{suffix}", body, **options), nested_status)
            own_attachment = f"/{ready[caller]}/attach"
            same_response(send(caller, "POST", own, own_attachment, {**attach, "conversation_id": threads[target]}),
                          send(caller, "POST", own, own_attachment, {**attach, "conversation_id": absent_thread}))

        assert durable_rows() == before and local_objects() == original_objects

        attached = send(owner, "POST", CAMPAIGN, f"/{ready[owner]}/attach", {
            "schema_version": 1, "conversation_id": threads[owner], "use": "map",
        })
        assert attached.status_code == 200 and attached.json()["asset_id"] == ready[owner]
        claimed = durable_rows()
        assert len(claimed["campaign.asset_attachment_intents"]) == 1
        assert len(claimed["chat.timeline_entries"]) == 1
        discard = send(owner, "DELETE", CAMPAIGN, f"/{ready[owner]}/attachment-intent")
        assert (discard.status_code, discard.content) == (204, b"")
        assert durable_rows() == claimed and local_objects() == original_objects

        disposable = send(owner, "POST", CAMPAIGN, "/attachment-intents", reservation(owner, CAMPAIGN, "discard"))
        assert disposable.status_code == 201
        asset = disposable.json()["asset_id"]
        assert send(owner, "DELETE", CAMPAIGN, f"/{asset}/attachment-intent").status_code == 204
        assert send(owner, "DELETE", CAMPAIGN, f"/{pending[owner]}").status_code == 204
        assert send(other, "GET", rival_campaign, f"/{ready[other]}/status").json()["state"] == "ready"
        assert send(other, "GET", rival_campaign, f"/{pending[other]}/status").json()["state"] == "uploading"
        with connect(dsn) as conn:
            deleted = sorted(conn.execute("SELECT id FROM campaign.assets WHERE state = 'deleted'").fetchall())
            assert deleted == sorted([(asset,), (pending[owner],)])
            audit = conn.execute("SELECT actor_ref, object_ref FROM audit.events WHERE action = 'asset.deleted'")
            assert sorted(audit.fetchall()) == sorted([(str(owner), asset), (str(owner), pending[owner])])
            queued = conn.execute("SELECT dedupe_key FROM app.jobs WHERE kind = 'asset.delete'").fetchall()
            assert sorted(queued) == deleted


def test_signed_url_import_is_dark_by_default_and_uses_the_upload_pipeline(
    dsn: str, owner: int, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    import config
    from service import campaign_identity as ident
    from service import ratelimit, remote_media
    from service.auth_store import PostgresAuthStore
    from service.session import encode_session
    from service.workbench_api import NOT_FOUND_DETAIL

    with connect(dsn) as conn:
        conn.execute("UPDATE auth.users SET role = 'dm' WHERE id = %s", (owner,))
        other = conn.execute(
            "INSERT INTO auth.users (email, password_hash, role) VALUES ('other@example.com', 'x', 'dm') RETURNING id",
        ).fetchone()[0]
    origin, secret = "https://testserver", "local-signed-url-import-test-only"
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    monkeypatch.setattr(config, "WORKBENCH_IMPORT_BY_URL", False)
    monkeypatch.setattr(ratelimit, "workbench_write_limiter", ratelimit.SlidingWindowLimiter(
        config.WORKBENCH_WRITE_RATE_LIMIT_PER_ACCOUNT, config.WORKBENCH_WRITE_RATE_LIMIT_WINDOW_S,
    ))
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    monkeypatch.delitem(app.dependency_overrides, require_session, raising=False)
    image = io.BytesIO()
    Image.new("RGB", (64, 48), (91, 7, 32)).save(image, "PNG")
    fixture = image.getvalue()
    sources = []
    private = "remote-fixture-private-canary"

    async def stage(url, target, max_bytes):
        sources.append((str(url), max_bytes))
        target.write_bytes(fixture)
        return len(fixture)

    monkeypatch.setattr(remote_media, "download", stage)
    objects = InMemoryObjectStore()
    with closing(Database(dsn, PoolSettings(async_max=0))) as db, closing(TestClient(app, base_url=origin)) as client:
        runtime = assets_api.MediaRuntime(objects, PostgresAssetStore(PostgresJobQueue(db)))
        for dependency, replacement in {
            get_timeline_database: lambda: db,
            appmod._media: lambda: runtime,
            appmod.get_auth_store: lambda: PostgresAuthStore(db=db),
        }.items():
            monkeypatch.setitem(app.dependency_overrides, dependency, replacement)

        def headers(account):
            signed = encode_session(SessionData(account, "dm"), secret)
            return {"Cookie": f"{config.SESSION_COOKIE_NAME}={signed}", "Origin": origin}

        collection = f"/campaigns/{CAMPAIGN}/assets"
        route = collection + "/import-url"
        body = {
            "schema_version": 1, "campaign_id": CAMPAIGN, "command_id": "cmd-fixture-import-01",
            "kind": "image", "media_type": "image/png", "size_bytes": 4096, "alt": "GM map",
            "url": f"https://source.invalid/{private}",
        }
        dark = client.post(route, json=body, headers=headers(owner))
        absent = client.post(collection + "/unknown-import", json=body, headers=headers(owner))
        assert (dark.status_code, dark.content, dark.headers) == (absent.status_code, absent.content, absent.headers)

        monkeypatch.setattr(config, "WORKBENCH_IMPORT_BY_URL", True)
        denied = client.post(route, json=body, headers=headers(other))
        missing_campaign = ident.new_id(ident.CAMPAIGN)
        missing = client.post(
            f"/campaigns/{missing_campaign}/assets/import-url",
            json={**body, "campaign_id": missing_campaign}, headers=headers(other),
        )
        assert (denied.status_code, denied.json()) == (404, {"detail": dict(NOT_FOUND_DETAIL)})
        assert (denied.content, denied.headers) == (missing.content, missing.headers)
        untrusted_origin = client.post(
            route, json=body, headers={**headers(owner), "Origin": "https://untrusted.invalid"},
        )
        assert untrusted_origin.status_code == 403
        with monkeypatch.context() as limited:
            limited.setattr(config, "WORKBENCH_MEDIA_BYTES_PER_ACCOUNT_MAX", body["size_bytes"] - 1)
            over_quota = client.post(route, json=body, headers=headers(owner))
            assert over_quota.status_code == 409
            assert over_quota.json()["detail"]["code"] == "account_limit_reached"
        assert sources == []

        imported = client.post(route, json=body, headers=headers(owner))
        assert imported.status_code == 200, imported.text
        saved = imported.json()
        assert (saved["state"], saved["width"], saved["height"]) == ("ready", 64, 48)
        assert sources == [(body["url"], body["size_bytes"])]
        path = f"{collection}/{saved['asset_id']}"
        original = client.get(path, headers=headers(owner))
        assert original.status_code == 200 and original.content.startswith(b"\x89PNG\r\n\x1a\n")
        assert client.get(path + "?rendition=thumb", headers=headers(owner)).headers["content-type"] == "image/webp"
        replay = client.post(route, json=body, headers=headers(owner))
        assert replay.content == imported.content and len(sources) == 1

        wrong_kind = client.post(
            route, json={**body, "command_id": "cmd-fixture-import-02", "media_type": "image/jpeg"},
            headers=headers(owner),
        )
        assert wrong_kind.status_code == 415 and wrong_kind.json()["failure"] == "unsupported_type"
        assert private not in (imported.text + replay.text + wrong_kind.text + caplog.text)
        with connect(dsn) as conn:
            rows = conn.execute("SELECT to_jsonb(a)::text FROM campaign.assets a").fetchall()
            audit = conn.execute("SELECT to_jsonb(e)::text FROM audit.events e").fetchall()
            jobs = conn.execute("SELECT to_jsonb(j)::text FROM app.jobs j").fetchall()
        assert all(private not in row[0] for row in [*rows, *audit, *jobs])
