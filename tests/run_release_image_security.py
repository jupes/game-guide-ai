"""Check signed table responses served by a local Dockerfile.cloud build."""

from __future__ import annotations

import argparse
import os
import re
import secrets
import subprocess
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from http.cookies import SimpleCookie
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx
from _pg import connect, throwaway_database
from run_table_stream_browser import _require_local_database
from test_reveal_db import _campaign, _command, _document, _pg_world, _serve, _session, _write

from service import cues_api, migrations
from service.asset_store import Measured, PostgresAssetStore
from service.campaign_store import pg
from service.hashing import hash_password
from service.media_objects import FilesystemObjectStore
from service.reveal_scope import TableTarget
from service.security_headers import (
    CROSS_ORIGIN_OPENER_POLICY,
    PERMISSIONS_POLICY,
    STRICT_TRANSPORT_SECURITY,
    TABLE_PAGE_HEADERS,
    X_CONTENT_TYPE_OPTIONS,
)
from service.workbench_contracts import CueCreateRequest, CueKind

ACCOUNT_COOKIE = "gga_session"
SCREEN_COOKIE = "gga_screen"
TABLE_TITLE = "Release fixture handout"
REPLACEMENT_TITLE = "Replacement release handout"
# A silent MPEG-2 Layer III fixture. Each 36-byte frame plays 36 ms at 16 kHz.
AUDIO_BYTES = (bytes.fromhex("fff318c4") + bytes(32)) * 445
PORT = 18081
ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class Fixture:
    owner_email: str
    password: str
    campaign: str
    session: str
    cue: str
    replacement_id: str


def prepare_fixture(dsn: str, media: Path) -> Fixture:
    migrations.migrate(dsn)
    world = _pg_world(dsn, fill=True)
    try:
        owner_email = "account0@example.com"
        password = secrets.token_urlsafe(24)
        with connect(dsn) as conn:
            conn.execute(
                "UPDATE auth.users SET password_hash = %s, role = 'dm' WHERE id = %s",
                (hash_password(password), world.owner),
            )
        campaign = _campaign(world)
        session = _session(world, campaign, hours=1)
        doc = _document(world, campaign, name=TABLE_TITLE)
        replacement_id = _document(world, campaign, name=REPLACEMENT_TITLE)
        _write(world, campaign, session.id, doc, TableTarget(), mask=("name",))
        assets = PostgresAssetStore(_serve(world).jobs)
        size = len(AUDIO_BYTES)
        with world.db.transaction() as unit:
            asset = assets.create(unit, campaign, owner_id=world.owner, kind="audio", media_type="audio/mpeg",
                                  size_bytes=size)
        FilesystemObjectStore(media).put_stream(asset.object_key, [AUDIO_BYTES], max_bytes=size)
        with world.db.transaction() as unit:
            assets.start_processing(unit, campaign, asset.id, owner_id=world.owner)
            assets.mark_ready(unit, campaign, asset.id, owner_id=world.owner,
                              measured=Measured("audio/mpeg", size, duration_ms=16020))
            cue = cues_api.create(pg(unit), campaign, world.owner, CueCreateRequest(
                schema_version=1, command_id=_command(), campaign_id=campaign,
                asset_id=asset.id, title="Quiet tide", kind=CueKind.AMBIENCE,
            ))
        return Fixture(owner_email, password, campaign, session.id, cue.cue_id, replacement_id)
    finally:
        world.db.close()


def release_env(dsn: str) -> dict[str, str]:
    return {
        "DATABASE_URL": dsn,
        "MIGRATIONS_MODE": "verify",
        "PORT": str(PORT),
        "RAG_TRACING": "0",
        "SESSION_SECRET": secrets.token_urlsafe(48),
        "WORKBENCH_MEDIA_ENABLED": "1",
        "WORKBENCH_MEDIA_STORE": "filesystem",
        "WORKBENCH_MEDIA_DIR": "/probe-media",
        "WORKBENCH_TABLE_STREAMS_ENABLED": "1",
    }


@contextmanager
def running_image(image: str, env: dict[str, str], media: Path) -> Iterator[None]:
    # The Linux CI runner and the image share the local test PostgreSQL port.
    # No repository source, dependency fallback, or test API is mounted.
    name = "gga-release-policy-" + secrets.token_hex(8)
    selected = [arg for key in env for arg in ("--env", key)]
    subprocess.run(
        [
            "docker", "run", "--detach", "--rm", "--pull", "never", "--name", name, "--network", "host",
            "--mount", f"type=bind,source={media},target={env['WORKBENCH_MEDIA_DIR']}",
            *selected, image,
        ],
        env=os.environ | env,
        check=True,
        timeout=30,
    )
    try:
        yield
    finally:
        subprocess.run(["docker", "stop", "--timeout", "5", name], check=True, timeout=15)


def wait_for_image(client: httpx.Client) -> None:
    deadline = time.monotonic() + 25
    while time.monotonic() < deadline:
        try:
            reply = client.get("/healthz", timeout=1)
        except (httpx.ConnectError, httpx.TimeoutException):
            time.sleep(0.2)
            continue
        reply.raise_for_status()
        local = reply.json()
        assert local["migrations"] == "current", "release image did not verify the disposable schema"
        external = client.get("/health/ready", timeout=1)
        external.raise_for_status()
        assert external.json() == {"ready": local["ready"], "migrations": "current"}
        return
    raise AssertionError("the local release image did not answer /healthz")


def check_headers(reply: httpx.Response, expected: Mapping[str, str]) -> None:
    for name, value in expected.items():
        assert reply.headers.get_list(name) == [value], f"{reply.request.url.path} must serve one {name} header"


def cookies_from(reply: httpx.Response) -> SimpleCookie:
    cookies = SimpleCookie()
    for header in reply.headers.get_list("set-cookie"):
        parsed = SimpleCookie(header)
        assert len(parsed) == 1 and not (parsed.keys() & cookies.keys()), "invalid or duplicate cookie"
        cookies.update(parsed)
    return cookies


def check_release_image(client: httpx.Client, fixture: Fixture) -> None:
    defaults = {
        "x-content-type-options": X_CONTENT_TYPE_OPTIONS,
        "cross-origin-opener-policy": CROSS_ORIGIN_OPENER_POLICY,
        "permissions-policy": PERMISSIONS_POLICY,
        "strict-transport-security": STRICT_TRANSPORT_SECURITY,
    }
    table_route = {"cache-control": "no-store", "cross-origin-resource-policy": "same-origin"}
    query = {"campaign_id": fixture.campaign}
    shell = client.get("/table", params=query)
    shell.raise_for_status()
    assert shell.status_code == 200 and 'id="player-table"' in shell.text
    check_headers(shell, TABLE_PAGE_HEADERS | defaults)
    head = client.head("/table", params=query)
    assert head.status_code == 200 and head.content == b""
    check_headers(head, TABLE_PAGE_HEADERS | defaults)
    # Follow the built entrypoints. A bare development shell or SPA fallback
    # must not pass the image check.
    for attribute, extension, mime in (("src", "js", "javascript"), ("href", "css", "text/css")):
        paths = re.findall(rf'{attribute}="(/assets/[^"]+\.{extension})"', shell.text)
        assert paths, f"the table shell has no built {extension} entrypoint"
        for path in paths:
            asset = client.get(path)
            assert asset.status_code == 200 and asset.content and mime in asset.headers["content-type"]
            check_headers(asset, defaults)

    origin = str(client.base_url).rstrip("/")
    fetched = {"origin": origin, "sec-fetch-site": "same-origin", "sec-fetch-mode": "cors"}
    login = client.post("/auth/login", json={"email": fixture.owner_email, "password": fixture.password})
    assert login.status_code == 200
    issued = cookies_from(login)
    assert set(issued) == {ACCOUNT_COOKIE}
    account = issued[ACCOUNT_COOKIE]
    assert account.value and account["secure"] and account["httponly"]
    assert account["samesite"].lower() in {"lax", "strict"} and account["path"] == "/" and not account["domain"]
    signed = fetched | {"cookie": f"{ACCOUNT_COOKIE}={account.value}"}
    playback = f"/campaigns/{fixture.campaign}/sessions/{fixture.session}/audio/play"
    played = client.post(playback, headers=signed, json={
        "schema_version": 1, "command_id": _command(), "cue_id": fixture.cue, "audio_epoch": 0, "loop": True,
    })
    assert played.status_code == 200, "the release image did not start the seeded cue"

    mint = client.post("/table/screen", headers=signed, json={"schema_version": 1, **query})
    assert mint.status_code == 200
    check_headers(mint, table_route | {"clear-site-data": '"cache", "storage"'})
    issued = cookies_from(mint)
    assert set(issued) == {ACCOUNT_COOKIE, SCREEN_COOKIE}
    cleared, grant = issued[ACCOUNT_COOKIE], issued[SCREEN_COOKIE]
    assert cleared.value == "" and cleared["max-age"] == "0" and cleared["path"] == "/"
    assert grant.value and grant["secure"] and grant["httponly"] and grant["samesite"].lower() == "strict"
    assert grant["path"] == "/table" and not grant["domain"] and 0 < int(grant["max-age"]) <= 3600
    assert grant.value not in mint.text
    # The local listener speaks HTTP. Forward the parsed Secure cookie
    # explicitly so production cookie settings stay in force.
    screened = fetched | {"cookie": f"{SCREEN_COOKIE}={grant.value}"}
    snapshot = client.get("/table/snapshot", params=query, headers=screened)
    assert snapshot.status_code == 200 and TABLE_TITLE in snapshot.text
    check_headers(snapshot, table_route | defaults)
    [ambience] = [
        frame for frame in snapshot.json()["frames"]
        if frame["event"] == "audio" and frame["slot"] == "ambience"
    ]
    path = "/table/assets/" + ambience["playing"]["asset"]["handle"]
    ranged = client.get(path, headers=screened | {"range": "bytes=0-7"})
    assert ranged.status_code == 206 and ranged.content == AUDIO_BYTES[:8]
    check_headers(ranged, table_route | defaults | {
        "content-security-policy": "default-src 'none'; sandbox",
        "content-type": "audio/mpeg",
        "content-range": f"bytes 0-7/{len(AUDIO_BYTES)}",
        "content-disposition": "inline",
        "accept-ranges": "bytes",
    })
    assert "etag" not in ranged.headers and "last-modified" not in ranged.headers
    client.cookies.clear()
    refused = client.get(path, headers=fetched | {"range": "bytes=0-7"})
    assert refused.status_code == 401 and "content-range" not in refused.headers
    check_headers(refused, table_route | defaults)


def check_browser(origin: str, fixture: Fixture) -> None:
    subprocess.run(
        ["bun", "run", "test:e2e", "--config", "playwright.release-image.config.ts"],
        cwd=ROOT / "ui",
        env=os.environ | {
            "RELEASE_BROWSER_ORIGIN": origin,
            "RELEASE_BROWSER_EMAIL": fixture.owner_email,
            "RELEASE_BROWSER_PASSWORD": fixture.password,
            "RELEASE_BROWSER_CAMPAIGN": fixture.campaign,
            "RELEASE_BROWSER_REPLACEMENT": fixture.replacement_id,
            "RELEASE_BROWSER_INITIAL_TITLE": TABLE_TITLE,
            "RELEASE_BROWSER_REPLACEMENT_TITLE": REPLACEMENT_TITLE,
        },
        check=True,
        timeout=90,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True, help="Locally built Dockerfile.cloud image")
    parser.add_argument("--browser", action="store_true", help="Also run the headless mobile Chromium profile")
    args = parser.parse_args()
    _require_local_database()
    with throwaway_database("release_policy") as dsn, TemporaryDirectory(prefix="release-policy-") as directory:
        media = Path(directory)
        fixture = prepare_fixture(dsn, media)
        origin = f"http://127.0.0.1:{PORT}"
        with (
            running_image(args.image, release_env(dsn), media),
            httpx.Client(base_url=origin, timeout=10, trust_env=False) as client,
        ):
            wait_for_image(client)
            check_release_image(client, fixture)
            if args.browser:
                check_browser(origin, fixture)
    print("Release image table, cookies, snapshot and audio policy verified.")


if __name__ == "__main__":
    main()
