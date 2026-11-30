"""The table routes: screen mode over HTTP (bead 1kg.2.3's PR-B,
agent-forge-harness-1kg.2.10), through the real app over the in-memory twin,
signed in for real.

The mint calls the application's `require_session` directly — a live screen
grant decides without it (SEC-44) — so a `dependency_overrides` entry cannot
reach it: every account here holds a real signed cookie, read by the real
check against an in-memory auth store.

What a client observes: who may mint and the one `inactive` for everyone else
(SEC-46, §15.6, DV-2); the mint's answer, which signs the account out and sets
the grant in the same response (SEC-48, T-22's server half); one principal per
request (SEC-44); which answers delete a grant that is no longer live and which
cannot (L-17); Leave, which is never a 401 (SEC-49); Fetch Metadata before any
cookie or row (SEC-45, T-19); the headers every table answer carries (L-20);
the secret's one way out (T-4); and the import boundary (T-23).
"""

from __future__ import annotations

import ast
import asyncio
import logging
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path
from typing import Any, Never, cast
from uuid import uuid4

import psycopg
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from httpx import Response
from starlette.requests import ClientDisconnect
from starlette.types import Message, Scope

import config
from service import (
    account_session,
    gm_stream_api,
    ratelimit,
    reveals_api,
    security_headers,
    table_api,
    table_session_api,
)
from service import app as appmod
from service.app import app, get_auth_store
from service.audit_log import InMemoryAuditLog
from service.auth_store import InMemoryAuthStore, User
from service.campaign_store import InMemoryCampaignStore
from service.db import InMemoryDatabase
from service.document_store import InMemoryDocumentStore
from service.gm_streams import GmStreams
from service.invites import Role
from service.jobs import InMemoryJobQueue
from service.participant_store import InMemoryParticipantStore
from service.ratelimit import SlidingWindowLimiter
from service.reconciliation import enqueue_reconciliation
from service.reveal_scope import Audience, ParticipantsAudience, TableAudience
from service.reveal_store import InMemoryRevealStore
from service.reveals import DisplayCommand, Reveals, slot_clear_for
from service.screen_lookup_budget import ScreenLookupBudget
from service.session import SessionData, encode_session
from service.table_admission import StreamLease, TableAdmission, TableFull
from service.table_fanout import TableFanout
from service.table_reads import TableReads, TableStreamWatch
from service.table_session_store import SCREENS_PER_SESSION, InMemoryTableSessionStore, no_slots
from service.table_sessions import TableSessions
from service.table_streams import TableStreams
from service.workbench_api import (
    CROSS_SITE_DETAIL,
    FORBIDDEN_ORIGIN_DETAIL,
    INACTIVE_DETAIL,
    api_routes,
    install_workbench,
)
from service.workbench_contracts import Author, DocumentTypeId, GmReadyEvent, GmSnapshot, PresenceEvent, TableSnapshot

pytestmark = pytest.mark.real_auth

GM_A, GM_B, PLAYER, BYSTANDER = 1, 2, 3, 4
SECRET = "table-api-test-secret-long-enough-for-the-floor"
T0 = datetime(2026, 9, 1, 19, 0, tzinfo=UTC)
INACTIVE = {"detail": dict(INACTIVE_DETAIL)}
UNAUTHENTICATED = {"detail": "not signed in"}
MINT, LEAVE, SNAPSHOT = "/table/screen", "/table/leave", "/table/snapshot"
IDENTITY = "/table/identity"
SIGN_OUT = "/table/sign-out"
LEAVE_BODY = {"schema_version": 1}
SOURCE = Path(table_api.__file__)
SERVICE = SOURCE.parent


class _Counting:
    """The twin's database, counting the transactions it opens."""

    def __init__(self, db: InMemoryDatabase) -> None:
        self._db = db
        self.opened = 0

    @contextmanager
    def transaction(self) -> Iterator[Any]:
        self.opened += 1
        with self._db.transaction() as unit:
            yield unit


class _CountingAuth(InMemoryAuthStore):
    """The auth store, counting account reads: `require_session` makes one."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    def get_user_by_id(self, user_id: int) -> User | None:
        self.reads += 1
        return super().get_user_by_id(user_id)


@dataclass
class _World:
    db: InMemoryDatabase
    counting: _Counting
    campaigns: InMemoryCampaignStore
    sessions: InMemoryTableSessionStore
    audit: InMemoryAuditLog
    jobs: InMemoryJobQueue
    auth: _CountingAuth
    lifecycle: TableSessions
    now: list[datetime] = field(default_factory=lambda: [T0])

    def campaign(self, owner: int = GM_A, name: str = "Nocturne") -> str:
        with self.db.transaction() as unit:
            return self.campaigns.create(unit, owner_id=owner, name=name, now=self.now[0]).id

    def start(self, campaign: str, owner: int = GM_A) -> str:
        return self.lifecycle.start(owner, campaign, command_id=secrets.token_urlsafe(16), now=self.now[0]).session.id

    def live(self, owner: int = GM_A, name: str = "Nocturne") -> tuple[str, str]:
        campaign = self.campaign(owner, name)
        return campaign, self.start(campaign, owner)

    def grant(self, campaign: str, owner: int = GM_A) -> str:
        return self.lifecycle.mint_screen(owner, campaign, now=self.now[0]).secret

    def ledger(self, campaign: str) -> list[tuple[str, str | None]]:
        with self.db.transaction() as unit:
            return [(event.action, event.reason_code) for event in self.audit.for_campaign(unit, campaign)]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[_World]:
    monkeypatch.setattr(config, "SESSION_SECRET", SECRET)
    monkeypatch.setattr(config, "SESSION_COOKIE_SECURE", True)
    db = InMemoryDatabase()
    counting = _Counting(db)
    campaigns = InMemoryCampaignStore(db)
    sessions = InMemoryTableSessionStore(db, slot_clear=no_slots)
    audit = InMemoryAuditLog()
    jobs = InMemoryJobQueue(db=db)
    auth = _CountingAuth()
    roles: tuple[tuple[int, Role], ...] = ((GM_A, "dm"), (GM_B, "dm"), (PLAYER, "player"), (BYSTANDER, "dm"))
    for user_id, role in roles:
        auth._users.append(User(id=user_id, email=f"u{user_id}@example.com", role=role, created_at=T0))
    now = [T0]
    lifecycle = TableSessions(
        counting,
        campaigns=campaigns,
        sessions=sessions,
        audit=audit,
        jobs=jobs,
        reconcile=lambda unit, campaign_id: enqueue_reconciliation(unit, jobs, campaign_id),
        clock=lambda: now[0],
    )
    made = _World(db, counting, campaigns, sessions, audit, jobs, auth, lifecycle, now)
    app.dependency_overrides[get_auth_store] = lambda: made.auth
    app.dependency_overrides[appmod.get_table_sessions] = lambda: made.lifecycle
    app.dependency_overrides[table_api.get_clock] = lambda: made.now[0]
    app.dependency_overrides[table_session_api.get_clock] = lambda: made.now[0]
    yield made
    for dependency in (get_auth_store, appmod.get_table_sessions, table_api.get_clock, table_session_api.get_clock):
        app.dependency_overrides.pop(dependency, None)


def _account(user_id: int) -> str:
    role: Role = "player" if user_id == PLAYER else "dm"
    return encode_session(SessionData(user_id=user_id, role=role), SECRET)


def _post(
    path: str,
    body: Any = None,
    *,
    account: int | str | None = None,
    grant: str | None = None,
    headers: dict[str, str] | None = None,
    content: bytes | None = None,
) -> Response:
    """One request from a browser holding exactly these cookies. A fresh
    client each time, so no cookie jar carries anything between requests."""
    cookies = []
    if account is not None:
        value = account if isinstance(account, str) else _account(account)
        cookies.append(f"{config.SESSION_COOKIE_NAME}={value}")
    if grant is not None:
        cookies.append(f"{table_api.SCREEN_COOKIE}={grant}")
    sent = dict(headers or {})
    if cookies:
        sent["cookie"] = "; ".join(cookies)
    client = TestClient(app)
    if content is not None:
        return client.post(path, content=content, headers={"content-type": "application/json", **sent})
    return client.post(path, json=body, headers=sent)


def _mint(campaign: str, **kwargs: Any) -> Response:
    return _post(MINT, {"schema_version": 1, "campaign_id": campaign}, **kwargs)


def _cookies(response: Response) -> list[str]:
    return response.headers.get_list("set-cookie")


def _named(response: Response, name: str) -> list[str]:
    return [cookie for cookie in _cookies(response) if cookie.startswith(f"{name}=")]


def _attributes(cookie: str) -> set[str]:
    return {part.strip().lower() for part in cookie.split(";")[1:]}


def _deletes_the_grant(response: Response) -> bool:
    found = _named(response, table_api.SCREEN_COOKIE)
    return len(found) == 1 and {"max-age=0", "path=/table"} <= _attributes(found[0])


def _shape(response: Response) -> tuple[Any, ...]:
    varying = {"date", "content-length", "server", "x-request-id"}
    return (
        response.status_code,
        response.content,
        tuple(sorted((k.lower(), v) for k, v in response.headers.items() if k.lower() not in varying)),
    )


def _stale(world: _World, campaign: str) -> str:
    """A grant that is no longer live: minted, then left."""
    secret = world.grant(campaign)
    assert world.lifecycle.leave(secret, now=world.now[0])
    return secret


# ── The mint (SEC-48, D-13; T-22's server half) ─────────────────────────────


@pytest.mark.parametrize("secure", [True, False])
def test_the_owner_mints_and_the_same_answer_signs_the_account_out(
    world: _World, monkeypatch: pytest.MonkeyPatch, secure: bool
) -> None:
    monkeypatch.setattr(config, "SESSION_COOKIE_SECURE", secure)
    campaign, _ = world.live()
    world.now[0] = T0 + timedelta(hours=1)
    answer = _mint(campaign, account=GM_A)
    assert answer.status_code == 200, answer.text
    assert answer.json() == {"schema_version": 1, "ends_at": "2026-09-02T07:00:00Z"}

    grants = _named(answer, table_api.SCREEN_COOKIE)
    assert len(grants) == 1
    secret = grants[0].split(";")[0].removeprefix(f"{table_api.SCREEN_COOKIE}=")
    expected = {"httponly", "max-age=39600", "path=/table", "samesite=strict"} | ({"secure"} if secure else set())
    assert _attributes(grants[0]) == expected, "host-only: no Domain; Max-Age is the session's remaining time"
    signed_out = _named(answer, config.SESSION_COOKIE_NAME)
    assert len(signed_out) == 1 and {"max-age=0", "path=/"} <= _attributes(signed_out[0])
    assert len(_cookies(answer)) == 2
    assert answer.headers.get_list("clear-site-data") == ['"cache", "storage"']
    assert answer.headers.get_list("cache-control") == ["no-store"]

    live = world.lifecycle.resolve_screen(secret, now=world.now[0])
    assert live is not None and live.campaign_id == campaign
    assert secret not in answer.text
    assert world.ledger(campaign)[-1] == ("screen.minted", None)


def test_only_the_owner_of_a_live_session_mints_and_everyone_else_is_one_inactive(world: _World) -> None:
    ended = world.campaign(name="Ended")
    world.lifecycle.end(GM_A, ended, world.start(ended), now=world.now[0])
    campaign, _ = world.live()
    theirs, _ = world.live(GM_B, "Theirs")
    with world.db.transaction() as unit:
        seats = InMemoryParticipantStore(world.db)
        seat = seats.add(unit, campaign, alias="Rook", now=world.now[0]).id
        seats.offer(unit, campaign, seat, user_id=PLAYER)
        seats.accept(unit, campaign, seat, user_id=PLAYER, now=world.now[0])
        seats.confirm(unit, campaign, seat, now=world.now[0])

    refusals = {
        "a seated, confirmed player": _mint(campaign, account=PLAYER),
        "an account with no campaign": _mint(campaign, account=BYSTANDER),
        "the GM of another live campaign": _mint(campaign, account=GM_B),
        "the owner, of a campaign whose session ended": _mint(ended, account=GM_A),
        "the owner, naming a missing campaign": _mint("cmp_" + "z" * 22, account=GM_A),
        "the owner, naming another GM's live campaign": _mint(theirs, account=GM_A),
        "the owner, naming an id of another kind": _mint("doc_" + "z" * 22, account=GM_A),
    }
    shapes = {name: _shape(answer) for name, answer in refusals.items()}
    assert len(set(shapes.values())) == 1, shapes
    one = next(iter(refusals.values()))
    assert (one.status_code, one.json()) == (404, INACTIVE)
    assert _cookies(one) == [], "nobody is signed out by a refusal"
    assert [event for event, _ in world.ledger(campaign)] == ["session.started"]

    nobody = _mint(campaign)
    assert (nobody.status_code, nobody.json()) == (401, UNAUTHENTICATED)
    assert _cookies(nobody) == []


def test_a_live_screen_is_judged_alone_and_cannot_mint(world: _World) -> None:
    """SEC-44(3): a live grant decides, and the account session in the same
    browser is not consulted — not even read. A screen asking to mint is
    `inactive` (DV-2), and with no account cookie it is still not a 401."""
    campaign, _ = world.live()
    live = world.grant(campaign)
    reads = world.auth.reads
    alone = _mint(campaign, grant=live)
    beside_the_owner = _mint(campaign, grant=live, account=GM_A)
    assert _shape(alone) == _shape(beside_the_owner)
    assert (alone.status_code, alone.json()) == (404, INACTIVE)
    assert world.auth.reads == reads, "require_session was not called"
    assert _cookies(beside_the_owner) == [], "a live grant is not deleted, and the account is not signed out"


def test_at_the_bound_the_mint_is_screen_limit_and_the_account_stays_signed_in(world: _World) -> None:
    campaign, _ = world.live()
    stale = _stale(world, campaign)
    for _ in range(SCREENS_PER_SESSION):
        world.grant(campaign)
    refused = _mint(campaign, account=GM_A)
    assert refused.status_code == 409
    assert refused.json()["detail"] == {
        "code": "screen_limit",
        "message": table_api.SCREEN_LIMIT_MESSAGE,
        "retryable": False,
    }
    assert _cookies(refused) == [], "the account cookie is kept"
    with_stale = _mint(campaign, account=GM_A, grant=stale)
    assert with_stale.status_code == 409
    assert _deletes_the_grant(with_stale) and len(_cookies(with_stale)) == 1


def test_a_mint_that_replaces_a_stale_grant_sends_one_grant_cookie(world: _World) -> None:
    campaign, _ = world.live()
    stale = _stale(world, campaign)
    answer = _mint(campaign, account=GM_A, grant=stale)
    assert answer.status_code == 200
    grants = _named(answer, table_api.SCREEN_COOKIE)
    assert len(grants) == 1 and "max-age=0" not in _attributes(grants[0]), "the new grant, and no deletion beside it"


# ── Which answers delete a grant that is no longer live (SEC-44, L-17) ───────


def _stale_kinds(world: _World, campaign: str, session: str) -> dict[str, str]:
    left = _stale(world, campaign)
    rotated_out = world.grant(campaign)
    world.lifecycle.rotate(GM_A, campaign, session, command_id=secrets.token_urlsafe(16), now=world.now[0])
    return {
        "left": left,
        "of a retired generation": rotated_out,
        "unknown": secrets.token_urlsafe(32),
        "not a grant at all": "garbage",
    }


def test_every_answer_from_the_principal_step_on_deletes_a_stale_grant(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    campaign, session = world.live()
    for kind, stale in _stale_kinds(world, campaign, session).items():
        answers = {
            "the mint's 401": _mint(campaign, grant=stale),
            "inactive": _mint(campaign, grant=stale, account=BYSTANDER),
            "Leave's 204": _post(LEAVE, LEAVE_BODY, grant=stale),
        }
        assert answers["the mint's 401"].json() == UNAUTHENTICATED, kind
        assert answers["inactive"].json() == INACTIVE, kind
        assert answers["Leave's 204"].status_code == 204, kind
        assert "clear-site-data" not in answers["Leave's 204"].headers, (kind, "only a live grant's Leave clears")
        for name, answer in answers.items():
            assert _deletes_the_grant(answer), (kind, name)
            assert _named(answer, config.SESSION_COOKIE_NAME) == [], (kind, name, "no account is signed out")

    stale = secrets.token_urlsafe(32)

    def unavailable(*args: Any, **kwargs: Any) -> Any:
        raise psycopg.OperationalError("the server closed the connection")

    monkeypatch.setattr(world.lifecycle, "mint_screen", unavailable)
    outage = _mint(campaign, grant=stale, account=GM_A)
    assert (outage.status_code, outage.json()["detail"]["code"]) == (503, "backend_unavailable")
    assert _deletes_the_grant(outage), "a 503 after the principal step deletes it too"


def test_the_answers_before_the_principal_step_do_not_delete_it(world: _World) -> None:
    """Pinned so the boundary cannot move silently: Fetch Metadata and the
    origin check run before any cookie is read, and a 422 is built by the
    application's one validation handler — for a malformed body and for one
    that fails the model alike. The next request deletes the grant."""
    campaign, _ = world.live()
    stale = secrets.token_urlsafe(32)
    answers = {
        "cross_site": _mint(campaign, grant=stale, account=GM_A, headers={"sec-fetch-site": "cross-site"}),
        "the origin 403": _mint(campaign, grant=stale, account=GM_A, headers={"origin": "https://evil.example"}),
        "a malformed body": _post(MINT, grant=stale, account=GM_A, content=b"{nope"),
        "a body that fails the model": _post(MINT, {"schema_version": 1}, grant=stale, account=GM_A),
        "Leave with a body that fails the model": _post(LEAVE, {"schema_version": 1, "x": 1}, grant=stale),
    }
    assert {name: answer.status_code for name, answer in answers.items()} == {
        "cross_site": 403, "the origin 403": 403, "a malformed body": 422, "a body that fails the model": 422,
        "Leave with a body that fails the model": 422,
    }
    assert {name: _cookies(answer) for name, answer in answers.items()} == {name: [] for name in answers}


@pytest.mark.parametrize("revocation", ["end", "rotate", "expiry", "a per-screen revoke", "leave"])
def test_each_revocation_leaves_the_grant_dead(world: _World, revocation: str) -> None:
    """A live grant's Leave answers `Clear-Site-Data`; a dead one's does not —
    which is how a client sees, through the route, that the grant died."""
    campaign, session = world.live()
    secret = world.grant(campaign)
    if revocation == "end":
        world.lifecycle.end(GM_A, campaign, session, now=world.now[0])
    elif revocation == "rotate":
        world.lifecycle.rotate(GM_A, campaign, session, command_id=secrets.token_urlsafe(16), now=world.now[0])
    elif revocation == "expiry":
        world.now[0] = T0 + timedelta(hours=12, seconds=1)
        world.lifecycle.expire(campaign, session, now=world.now[0])
    elif revocation == "a per-screen revoke":
        screen = world.lifecycle.resolve_screen(secret, now=world.now[0])
        assert screen is not None
        world.lifecycle.revoke_screen(GM_A, campaign, screen.grant_id, now=world.now[0])
    else:
        first = _post(LEAVE, LEAVE_BODY, grant=secret)
        assert first.headers.get_list("clear-site-data") == ['"cache", "storage"']
        assert _deletes_the_grant(first)
    dead = _post(LEAVE, LEAVE_BODY, grant=secret)
    assert dead.status_code == 204
    assert "clear-site-data" not in dead.headers
    assert _deletes_the_grant(dead)
    assert world.lifecycle.resolve_screen(secret, now=world.now[0]) is None


# ── Leave (SEC-49) ───────────────────────────────────────────────────────────


def test_leave_is_never_a_401_and_never_signs_an_account_out(world: _World) -> None:
    campaign, _ = world.live()
    for cookies in ({}, {"account": GM_A}, {"account": "not-a-session"}):
        answer = _post(LEAVE, LEAVE_BODY, **cookies)
        assert (answer.status_code, answer.content, _cookies(answer)) == (204, b"", []), cookies
        assert "clear-site-data" not in answer.headers

    live = world.grant(campaign)
    left = _post(LEAVE, LEAVE_BODY, grant=live, account=GM_A)
    assert left.status_code == 204
    assert left.headers.get_list("clear-site-data") == ['"cache", "storage"']
    assert _deletes_the_grant(left) and _named(left, config.SESSION_COOKIE_NAME) == []
    assert world.ledger(campaign)[-1] == ("screen.revoked", "left")
    assert world.lifecycle.resolve_screen(live, now=world.now[0]) is None


# ── The digest lookup's source budget (release review S6, 6621) ──────────────

SOURCE_A, SOURCE_B = {"x-forwarded-for": "203.0.113.7"}, {"x-forwarded-for": "203.0.113.8"}


def test_screen_lookup_budget_book_is_bounded_and_recently_verified_only(monkeypatch):
    now = [0.0]
    monkeypatch.setattr("service.screen_lookup_budget.time.monotonic", lambda: now[0])
    book = ScreenLookupBudget(limit=2, lifetime_s=10)
    book.remember("digest-1", "first")
    book.remember("digest-2", "second")
    book.remember("digest-1", "first")
    book.remember("digest-3", "third")
    assert book.grant_id("digest-2") is None and book.grant_id("digest-1") == "first"
    book.forget("digest-1")
    assert book.grant_id("digest-1") is None
    now[0] = 10
    assert book.grant_id("digest-3") is None


@pytest.fixture
def budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A source budget of two in place of the auth one, keyed on the address
    one trusted hop appended, so two sources can be told apart."""
    monkeypatch.setattr(ratelimit, "source_limiter", ratelimit.SlidingWindowLimiter(limit=2, window_seconds=60))
    monkeypatch.setattr(config, "AUTH_TRUSTED_PROXY_HOPS", 1)


def test_past_the_source_budget_a_grant_shaped_cookie_is_429_and_nothing_is_looked_up(
    world: _World, budget: None
) -> None:
    campaign, _ = world.live()
    stale, live = secrets.token_urlsafe(32), world.grant(campaign)
    within = [_post(LEAVE, LEAVE_BODY, grant=stale, headers=SOURCE_A),
              _mint(campaign, grant=stale, account=BYSTANDER, headers=SOURCE_A)]
    assert [answer.status_code for answer in within] == [204, 404]
    assert (within[0].content, within[1].json()) == (b"", INACTIVE)
    assert all(_deletes_the_grant(answer) for answer in within), "under the budget, the answers are unchanged"

    opened, reads = world.counting.opened, world.auth.reads
    refused = {
        "leave": _post(LEAVE, LEAVE_BODY, grant=live, headers=SOURCE_A),
        "mint": _mint(campaign, grant=live, account=GM_A, headers=SOURCE_A),
    }
    assert (world.counting.opened, world.auth.reads) == (opened, reads), "no row read, no account read"
    for name, answer in refused.items():
        detail = answer.json()["detail"]
        assert (answer.status_code, detail["code"], detail["retryable"]) == (429, "throttled_user", True), name
        assert answer.headers.get_list("retry-after") == [str(detail["retry_after_s"])], name
        assert _cookies(answer) == [], (name, "a throttled request deletes nothing and signs nothing out")
        assert answer.headers.get_list("cache-control") == ["no-store"], name

    other = _post(LEAVE, LEAVE_BODY, grant=live, headers=SOURCE_B)
    assert other.headers.get_list("clear-site-data") == ['"cache", "storage"'], "another source has its own budget"


def test_no_cookie_and_a_cookie_that_is_not_a_grant_spend_nothing(world: _World, budget: None) -> None:
    for grant in (None, "garbage", None, "garbage"):
        assert _post(LEAVE, LEAVE_BODY, grant=grant, headers=SOURCE_A).status_code == 204, grant
    stale = secrets.token_urlsafe(32)
    answers = [_post(LEAVE, LEAVE_BODY, grant=stale, headers=SOURCE_A).status_code for _ in range(3)]
    assert answers == [204, 204, 429], "the whole budget of two was still there"


# ── Fetch Metadata and the origin check (SEC-45, SEC-7; T-19) ────────────────


@pytest.mark.parametrize(
    "metadata",
    [
        {"sec-fetch-site": "cross-site"},
        {"sec-fetch-site": "same-site"},
        {"sec-fetch-site": "none"},
        {"sec-fetch-site": "same-origin", "sec-fetch-mode": "navigate"},
        {"sec-fetch-mode": "navigate"},
    ],
)
def test_fetch_metadata_is_refused_before_any_cookie_or_row(
    world: _World, metadata: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    campaign, _ = world.live()
    live = world.grant(campaign)

    def unreachable() -> Never:
        raise AssertionError("a refused request reached a table data dependency")

    def cookie_read(_request: Request) -> Never:
        raise AssertionError("a refused request accessed cookies")

    local = FastAPI()
    install_workbench(local)
    local.include_router(table_api.build_router(
        appmod.require_session, lambda: world.auth, account_session.clear_cookie,
        lambda: world.lifecycle, unreachable, table_streams=unreachable,
        table_media=unreachable, presence_database=unreachable, media_enabled=lambda: True,
    ))
    monkeypatch.setattr(Request, "cookies", property(cookie_read))
    cases = {
        MINT: ("POST", MINT, {"schema_version": 1, "campaign_id": campaign}),
        LEAVE: ("POST", LEAVE, LEAVE_BODY),
        IDENTITY: ("GET", IDENTITY, None),
        SIGN_OUT: ("POST", SIGN_OUT, None),
        SNAPSHOT: ("GET", f"{SNAPSHOT}?campaign_id={campaign}", None),
        "/table/stream": ("GET", f"/table/stream?campaign_id={campaign}", None),
        "/table/assets/{handle}": ("GET", f"/table/assets/{'a' * 32}", None),
        "/table/presence": ("POST", f"/table/presence?campaign_id={campaign}", {"schema_version": 1}),
    }
    registered = {
        (method, path)
        for path, route in api_routes(local) if path.startswith("/table/")
        for method in (route.methods or ())
    }
    assert registered == {(method, path) for path, (method, _, _) in cases.items()}
    cookies = f"{config.SESSION_COOKIE_NAME}={_account(GM_A)}; {table_api.SCREEN_COOKIE}={live}"
    headers = {"cookie": cookies, **metadata}
    opened, reads = world.counting.opened, world.auth.reads
    client = TestClient(local, base_url="https://testserver")
    for method, target, body in cases.values():
        answer = client.request(method, target, json=body, headers=headers)
        assert (answer.status_code, answer.json()) == (403, {"detail": dict(CROSS_SITE_DETAIL)}), target
        assert answer.headers.get_list("cache-control") == ["no-store"], target
        assert answer.headers.get_list("cross-origin-resource-policy") == ["same-origin"], target
        assert not _cookies(answer), target
        assert "clear-site-data" not in answer.headers, target
        assert (world.counting.opened, world.auth.reads) == (opened, reads), target
    assert world.lifecycle.resolve_screen(live, now=world.now[0]) is not None


def test_without_fetch_metadata_the_origin_check_judges(world: _World) -> None:
    campaign, _ = world.live()
    foreign = _mint(campaign, account=GM_A, headers={"origin": "https://evil.example"})
    assert (foreign.status_code, foreign.json()) == (403, {"detail": dict(FORBIDDEN_ORIGIN_DETAIL)})
    own = {"origin": "http://testserver", "sec-fetch-site": "same-origin", "sec-fetch-mode": "cors"}
    assert _mint(campaign, account=GM_A, headers=own).status_code == 200
    assert _post(LEAVE, LEAVE_BODY).status_code == 204, "no browser headers at all: not a browser, allowed"


# ── Headers every table answer carries (L-20, TA-6) ──────────────────────────


def test_every_table_answer_carries_no_store_and_corp_once_and_each_app_header_once(world: _World) -> None:
    campaign, _ = world.live()
    stale = secrets.token_urlsafe(32)
    answers = {
        "mint 200": _mint(campaign, account=GM_A),
        "mint 401": _mint(campaign, grant=stale),
        "mint inactive": _mint(campaign, account=BYSTANDER),
        "mint 422": _post(MINT, {"schema_version": 1}, account=GM_A),
        "cross_site": _mint(campaign, account=GM_A, headers={"sec-fetch-site": "cross-site"}),
        "origin 403": _mint(campaign, account=GM_A, headers={"origin": "https://evil.example"}),
        "leave 204": _post(LEAVE, LEAVE_BODY, grant=stale),
        "identity 200": _get(IDENTITY, account=GM_A),
        "identity 401": _get(IDENTITY),
        "identity 403": _get(IDENTITY, account=GM_A, headers={"sec-fetch-site": "cross-site"}),
        "sign-out 204": _post(SIGN_OUT, account=GM_A),
        "sign-out 401": _post(SIGN_OUT),
        "sign-out 409": _post(SIGN_OUT, account=GM_A, grant=world.grant(campaign)),
    }
    app_headers = {
        "content-security-policy": security_headers.CONTENT_SECURITY_POLICY,
        "x-content-type-options": security_headers.X_CONTENT_TYPE_OPTIONS,
        "referrer-policy": security_headers.REFERRER_POLICY,
        "cross-origin-opener-policy": security_headers.CROSS_ORIGIN_OPENER_POLICY,
        "permissions-policy": security_headers.PERMISSIONS_POLICY,
    }
    for name, answer in answers.items():
        assert answer.headers.get_list("cache-control") == ["no-store"], name
        assert answer.headers.get_list("cross-origin-resource-policy") == ["same-origin"], name
        for header, value in app_headers.items():
            assert answer.headers.get_list(header) == [value], (name, header)


def test_a_gm_route_uses_the_shared_resource_policy_and_its_own_referrer_policy(world: _World) -> None:
    """The table's stricter referrer policy still applies only on table routes."""
    answer = TestClient(app).get("/campaigns")
    assert answer.status_code == 401
    assert answer.headers.get_list("cross-origin-resource-policy") == ["same-origin"]
    assert answer.headers["referrer-policy"] == "strict-origin-when-cross-origin"


# ── The grant reaches no GM or account route (SEC-44(4)) ─────────────────────


def test_a_grant_alone_is_no_account_on_a_gm_or_account_route(world: _World) -> None:
    campaign, _ = world.live()
    live = world.grant(campaign)
    client = TestClient(app)
    cookie = {"cookie": f"{table_api.SCREEN_COOKIE}={live}"}
    assert client.get("/campaigns", headers=cookie).status_code == 401
    assert client.get(f"/campaigns/{campaign}/table-session", headers=cookie).status_code == 401
    assert client.get("/auth/me", headers=cookie).status_code == 401


# ── The secret's one way out (T-4, SEC-5, SEC-20) ────────────────────────────


def test_the_grant_leaves_in_its_cookie_and_nowhere_else(world: _World, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    campaign, _ = world.live()
    minted = _mint(campaign, account=GM_A)
    secret = _named(minted, table_api.SCREEN_COOKIE)[0].split(";")[0].split("=", 1)[1]
    digest = sha256(secret.encode()).hexdigest()
    gm = TestClient(app).get(
        f"/campaigns/{campaign}/table-session",
        headers={"cookie": f"{config.SESSION_COOKIE_NAME}={_account(GM_A)}"},
    )
    assert gm.status_code == 200 and len(gm.json()["session"]["screens"]) == 1
    left = _post(LEAVE, LEAVE_BODY, grant=secret)
    for text in (minted.text, gm.text, left.text, caplog.text):
        assert secret not in text and digest not in text
    with world.db.transaction() as unit:
        rows = world.audit.for_campaign(unit, campaign)
    assert all(secret not in repr(row.detail) and digest not in repr(row.detail) for row in rows)


def test_the_minted_secret_is_mentioned_once_in_the_set_cookie_call() -> None:
    tree = ast.parse(SOURCE.read_text(encoding="utf-8"))
    mentions = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Attribute) and node.attr == "secret"
        and isinstance(node.value, ast.Name) and node.value.id == "minted"
    ]
    assert len(mentions) == 1
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "set_cookie"
    ]
    assert len(calls) == 1 and mentions[0] in calls[0].args


def test_the_cookie_name_is_spelled_in_the_table_module_alone() -> None:
    spelled = sorted(
        path.name for path in SERVICE.glob("*.py") if table_api.SCREEN_COOKIE in path.read_text(encoding="utf-8")
    )
    assert spelled == ["table_api.py"]
    readers = sorted(
        path.name for path in SERVICE.glob("*.py")
        if path.name != "table_api.py" and "SCREEN_COOKIE" in path.read_text(encoding="utf-8")
    )
    assert readers == []


# ── The import boundary (SEC-44(2), T-23) ────────────────────────────────────

#: What a table route module may never import: a GM route module, or a store
#: that holds GM-private content. Content reaches a table only through the
#: projection builder and the slot resolver (SEC-14, SEC-16).
FORBIDDEN_IMPORTS = frozenset({
    "conversations_api", "timeline_api", "table_session_api", "campaigns_api", "documents_api", "seats_api",
    "document_store", "document_wire", "history", "conversation_store", "timeline_store", "timeline",
    "asset_store", "asset_jobs", "media_objects", "attachments", "app",
    # 1kg.7.2 PR-2, T-23, C-6(c): stored text reaches a table route through
    # `table_reads` alone, so the route module names no reveal service or store
    # and no projection builder either.
    "reveals", "reveal_store", "table_projection",
    # T-23, SEC-44 (1kg.4.3 I-27): a table route acts with table authority
    # only, so it may never reach the Workbench tool modules either.
    "tool_invocations", "tool_invocations_api", "document_generation", "document_tools",
    "card_generation", "card_executors",
})


def _imported_modules(source: str) -> set[str]:
    names: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.update(alias.name.rsplit(".", 1)[-1] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module:
                names.add(node.module.rsplit(".", 1)[-1])
            names.update(alias.name for alias in node.names)
    return names


def test_the_table_module_imports_no_gm_route_module_and_no_private_store() -> None:
    imported = _imported_modules(SOURCE.read_text(encoding="utf-8"))
    assert imported & FORBIDDEN_IMPORTS == set()
    assert {"table_sessions", "workbench_api", "table_reads"} <= imported, "the check reads the imports it should"


@pytest.mark.parametrize(
    "added",
    [
        "from .conversations_api import read_body",
        "from . import timeline_api",
        "import service.document_store",
        "from .reveals import Reveals",
        "from . import reveal_store",
    ],
)
def test_the_import_boundary_fails_when_an_import_is_added(added: str) -> None:
    source = SOURCE.read_text(encoding="utf-8").replace("import config\n", f"import config\n{added}\n", 1)
    assert _imported_modules(source) & FORBIDDEN_IMPORTS != set()


# ── The proxies (L-21) ───────────────────────────────────────────────────────

NGINX = SERVICE.parent / "ui" / "nginx.conf"


def test_nginx_names_each_table_route_and_forwards_host_and_source() -> None:
    """Each table API has an exact location and forwards Host and X-Real-IP.

    The /table document has its own location and is served by Nginx directly.
    """
    conf = NGINX.read_text(encoding="utf-8")
    table_paths = sorted({path for path, _ in api_routes(app) if path.startswith("/table/")})
    expected = {"/table/assets/{handle}", IDENTITY, LEAVE, "/table/presence", MINT, SIGN_OUT, SNAPSHOT}
    if config.TABLE_STREAMS_ENABLED:
        expected.add("/table/stream")
    assert table_paths == sorted(expected)
    blocks = dict(re.findall(r"location\s+=\s+(/table/\S+)\s*\{([^}]*)\}", conf))
    # The client can already probe this exact path while the server stream is built.
    assert set(blocks) == {IDENTITY, LEAVE, MINT, SIGN_OUT, SNAPSHOT, "/table/stream", "/table/presence"}
    assets = re.search(r"location\s+\^~\s+/table/assets/\s*\{([^}]*)\}", conf)
    assert assets and "proxy_buffering    off;" in assets[1] and "proxy_cache        off;" in assets[1]
    blocks["/table/assets/{handle}"] = assets[1]
    for path, block in blocks.items():
        assert "proxy_set_header   Host $host;" in block, path
        assert "proxy_set_header   X-Real-IP $remote_addr;" in block, path
        assert "proxy_pass         http://service:8000;" in block, path
    stream = blocks["/table/stream"]
    assert re.search(r"proxy_buffering\s+off;", stream)
    assert re.search(r"proxy_cache\s+off;", stream)
    assert re.search(r"proxy_read_timeout\s+320s;", stream)


def test_stream_is_off_by_default_and_opt_in_reuses_the_table_route_guards(world: _World) -> None:
    campaign, _ = world.live()
    path = f"/table/stream?campaign_id={campaign}"
    assert path.split("?", 1)[0] not in {route for route, _ in api_routes(app)}

    class Streams:
        calls = []
        result: str | Exception | None = "lease"

        @property
        def admission(self) -> Streams:
            return self

        async def open(self, campaign_id, **arguments):
            self.calls.append((campaign_id, arguments))
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

        async def bytes(self, lease, *, auth_expires_at):
            assert lease == "lease"
            assert auth_expires_at is not None and auth_expires_at > datetime.now(UTC)
            yield b'event: inactive\ndata: {"schema_version":1,"event":"inactive"}\n\n'

    streams = Streams()
    local = FastAPI()
    install_workbench(local)
    local.include_router(table_api.build_router(
        appmod.require_session, lambda: world.auth, account_session.clear_cookie,
        # The route only uses the admission and streaming interfaces on this fake.
        lambda: world.lifecycle, lambda: None, table_streams=lambda: cast(TableStreams, streams),
    ))
    local.dependency_overrides[table_api.get_clock] = lambda: world.now[0]
    client = TestClient(local, base_url="https://testserver")
    cookie = {"cookie": f"{config.SESSION_COOKIE_NAME}={_account(GM_A)}"}

    assert client.get(path, headers={**cookie, "sec-fetch-site": "cross-site"}).status_code == 403
    assert client.get(path).status_code == 401
    assert streams.calls == []
    streamed = client.get(path, headers=cookie)
    assert streamed.status_code == 200 and streamed.text.startswith("event: inactive")
    assert streamed.headers["content-type"].startswith("text/event-stream")
    assert streamed.headers["x-accel-buffering"] == "no"
    assert streamed.headers["cache-control"] == "no-store"
    assert streamed.headers["cross-origin-resource-policy"] == "same-origin"
    assert streams.calls == [(campaign, {"account_id": GM_A, "grant_id": None, "now": world.now[0]})]

    streams.result = None
    refused = client.get(path, headers=cookie)
    assert refused.status_code == 404 and refused.json() == INACTIVE
    streams.result = TableFull()
    full = client.get(path, headers=cookie)
    assert full.status_code == 503 and full.headers["retry-after"] == "5"
    assert full.json()["detail"]["message"] == "This table is full."
    streams.result = psycopg.OperationalError("synthetic private database text")
    unavailable = client.get(path, headers=cookie)
    assert unavailable.status_code == 503 and "retry-after" not in unavailable.headers
    assert "synthetic private database text" not in unavailable.text


# ── The snapshot read (1kg.7.2 PR-2; ID-15, SEC-46, SEC-47, T-1, T-23) ───────


def test_gm_stream_and_snapshot_require_the_owner_account_not_a_table_grant(world: _World, monkeypatch) -> None:
    campaign, session = world.live()
    deadlines: list[datetime] = []
    released = []
    samples: list[bool] = []
    ready = GmReadyEvent(schema_version=1, event="ready")
    presence = PresenceEvent.model_validate({"schema_version": 1, "event": "presence", "session_id": session,
        "gen": 1, "participants": [{"participant_id": "seat", "alias": "Player", "audio": "idle"}],
        "guests": {"connected": 0, "listening": 0, "muted": 0, "pending": 0}})

    class Streams:
        admission_result: Exception | None = None
        projection_error = False

        @property
        def admission(self):
            return self

        async def open(self, campaign_id, *, account_id, now):
            if self.admission_result is not None:
                raise self.admission_result
            return "lease" if campaign_id == campaign and account_id == GM_A else None

        async def snapshot(self, campaign_id, *, account_id, now, sample_presence):
            if self.projection_error:
                raise gm_stream_api.GmProjectionUnavailable("private projection details")
            if campaign_id == campaign and account_id == GM_A:
                samples.append(sample_presence)
                return GmSnapshot(schema_version=1, frames=[presence, ready])
            return None

        async def release(self, lease):
            released.append(lease)

        async def bytes(self, lease, *, auth_expires_at, include_presence):
            assert lease == "lease"
            deadlines.append(auth_expires_at)
            if include_presence:
                yield f"event: presence\ndata: {presence.model_dump_json()}\n\n".encode()
            yield f"event: ready\ndata: {ready.model_dump_json()}\n\n".encode()

    streams = Streams()
    local = FastAPI()
    install_workbench(local)
    live_media = [True]
    local.include_router(gm_stream_api.build_router(
        appmod.WORKBENCH_GM, lambda: cast(GmStreams, streams), media_enabled=lambda: live_media[0],
    ))
    local.dependency_overrides[get_auth_store] = lambda: world.auth
    client = TestClient(local, base_url="https://testserver")
    resources = [f"/campaigns/{campaign}/{name}" for name in ("snapshot", "stream")]
    assert {path for path, _ in api_routes(local) if path.startswith("/campaigns/")} == {
        "/campaigns/{campaign_id}/snapshot", "/campaigns/{campaign_id}/stream",
    }

    def account(account_id: int):
        return {"cookie": f"{config.SESSION_COOKIE_NAME}={_account(account_id)}"}

    grant = world.grant(campaign)
    for path in resources:
        assert client.get(path, headers={"sec-fetch-mode": "navigate"}).status_code == 403
        assert client.get(path, headers={"origin": "https://other.example"}).status_code == 403
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"cookie": f"{table_api.SCREEN_COOKIE}={grant}"}).status_code == 401
        assert client.get(path, headers=account(PLAYER)).status_code == 403
        assert client.get(path, headers=account(GM_B)).status_code == 404
        assert client.get(path.replace(campaign, "malformed"), headers=account(GM_A)).status_code == 404
    opening = client.get(resources[0], headers=account(GM_A))
    assert opening.json()["frames"] == [ready.model_dump(mode="json")]
    assert opening.headers["cross-origin-resource-policy"] == "same-origin"
    modern = {**account(GM_A), "X-Table-Audio-Presence": "1"}
    assert client.get(resources[0], headers=modern).json()["frames"] == [
        presence.model_dump(mode="json"), ready.model_dump(mode="json"),
    ]
    assert client.get(resources[1], headers=modern).text.startswith("event: presence\n")
    live_media[0] = False
    assert client.get(resources[0], headers=modern).json()["frames"] == [ready.model_dump(mode="json")]
    assert samples == [False, True, False]
    streams.projection_error = True
    failed = client.get(resources[0], headers=account(GM_A))
    assert failed.status_code == 503 and "private projection details" not in failed.text
    response = client.get(resources[1], headers=account(GM_A))
    assert response.status_code == 200 and response.text.startswith("event: ready\n")
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers["cache-control"] == "no-store" and response.headers["x-accel-buffering"] == "no"
    assert response.headers["cross-origin-resource-policy"] == "same-origin"
    delta = deadlines[0] - (datetime.now(UTC) + timedelta(days=config.SESSION_TTL_DAYS))
    assert abs(delta.total_seconds()) < 5
    streams.admission_result = TableFull()
    full = client.get(resources[1], headers=account(GM_A))
    assert full.status_code == 503 and full.headers["retry-after"] == "5"
    streams.admission_result = psycopg.OperationalError("private connection details")
    unavailable = client.get(resources[1], headers=account(GM_A))
    assert unavailable.status_code == 503 and "private connection details" not in unavailable.text

    async def disconnected_before_headers(self, send):
        raise OSError("disconnected")

    streams.admission_result = None
    monkeypatch.setattr(gm_stream_api.StreamingResponse, "stream_response", disconnected_before_headers)
    TestClient(local, raise_server_exceptions=False).get(resources[1], headers=account(GM_A))
    assert released == ["lease"] and len(deadlines) == 2


SNAPSHOT_AT = "/table/snapshot?campaign_id="
CANARY: dict[str, Any] = {
    "name": "Canary-Name-9f1c",
    "qualifier": "Canary-Qualifier-3a7d",
    "voice": "Canary-Voice-55b0",
    "tags": ["Canary-Tag-c21e"],
}
CONFIRMED, AWAITING = PLAYER, 5


@dataclass
class _Reading:
    world: _World
    campaign: str
    session: str
    ids: set[str]
    grant: str
    grant_id: str
    document: str


@pytest.mark.parametrize("principal", ["player", "screen"])
@pytest.mark.parametrize("disconnect_at", ["headers", "body", None])
@pytest.mark.parametrize("asgi_version", ["2.3", "2.4"])
def test_table_stream_releases_the_admitted_lease_before_asgi_request_returns(
    reading: _Reading, principal: str, disconnect_at: str | None, asgi_version: str,
) -> None:
    """A failed send may occur before the stream generator is ever entered."""
    account = PLAYER if principal == "player" else None
    grant = reading.grant_id if principal == "screen" else None
    cookie = (f"{config.SESSION_COOKIE_NAME}={_account(PLAYER)}" if account is not None
              else f"{table_api.SCREEN_COOKIE}={reading.grant}")
    watch = TableStreamWatch(reading.campaign, reading.session, 1, account_id=account, grant_id=grant)
    lease = StreamLease(uuid4(), watch, session_expires_at=datetime.now(UTC) + timedelta(hours=1))
    events: list[str] = []

    class Admission:
        async def open(self, campaign_id, *, account_id, grant_id, now):
            assert (campaign_id, account_id, grant_id, now) == (reading.campaign, account, grant, T0)
            events.append("admitted")
            return lease

        async def release(self, removed):
            assert removed is lease
            await asyncio.sleep(0)  # Real admission cleanup awaits a database connection.
            events.append("released")

    class Fanout:
        async def stream(self, subscribed):
            assert subscribed == watch
            events.append("subscribed")
            try:
                yield b": heartbeat\n\n"
            finally:
                events.append("unsubscribed")

    streams = TableStreams(cast(TableAdmission, Admission()), cast(TableFanout, Fanout()))
    local = FastAPI()
    install_workbench(local)
    local.include_router(table_api.build_router(
        appmod.require_session, lambda: reading.world.auth, account_session.clear_cookie,
        lambda: reading.world.lifecycle, lambda: None, table_streams=lambda: streams,
    ))
    local.dependency_overrides[table_api.get_clock] = lambda: T0
    scope: Scope = {
        "type": "http", "asgi": {"version": "3.0", "spec_version": asgi_version}, "http_version": "1.1",
        "method": "GET", "scheme": "https", "path": "/table/stream", "raw_path": b"/table/stream",
        "query_string": f"campaign_id={reading.campaign}".encode(),
        "headers": [(b"host", b"testserver"), (b"cookie", cookie.encode())],
        "client": ("127.0.0.1", 1000), "server": ("testserver", 443),
    }

    send_blocked = asyncio.Event()
    request_received = False

    async def receive() -> Message:
        nonlocal request_received
        if not request_received:
            request_received = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await send_blocked.wait()
        return {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            assert message["status"] == 200
            phase = "headers"
        elif message.get("body"):
            assert message["body"] == b": heartbeat\n\n"
            phase = "body"
        else:
            return
        events.append(phase)
        if phase == disconnect_at:
            if asgi_version == "2.4":
                raise OSError("disconnected during send")
            # Uvicorn's ASGI 2.3 path cancels the blocked writer when the
            # simultaneous receive returns http.disconnect.
            send_blocked.set()
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                events.append("send cancelled")
                raise

    async def run() -> None:
        async with asyncio.timeout(3):
            if asgi_version == "2.4" and disconnect_at is not None:
                with pytest.raises(ClientDisconnect):
                    await local(scope, receive, send)
            else:
                await local(scope, receive, send)
        # Check inside the running loop so Python's shutdown cleanup of an
        # orphaned async generator cannot make a leaking request appear to pass.
        assert events[:2] == ["admitted", "headers"]
        assert events.count("released") == 1
        assert events.count("send cancelled") == int(asgi_version == "2.3" and disconnect_at is not None)
        for event in ("subscribed", "body", "unsubscribed"):
            assert events.count(event) == (0 if disconnect_at == "headers" else 1)

    asyncio.run(run())


def _get(
    path: str, *, account: int | None = None, grant: str | None = None, headers: dict[str, str] | None = None
) -> Response:
    """One GET from a browser holding exactly these cookies."""
    cookies = []
    if account is not None:
        cookies.append(f"{config.SESSION_COOKIE_NAME}={_account(account)}")
    if grant is not None:
        cookies.append(f"{table_api.SCREEN_COOKIE}={grant}")
    sent = {**(headers or {}), **({"cookie": "; ".join(cookies)} if cookies else {})}
    return TestClient(app).get(path, headers=sent)


def test_identity_returns_only_the_account_kind_without_a_campaign_or_seat(world: _World) -> None:
    opened = world.counting.opened
    for account in (GM_A, PLAYER):
        result = _get(IDENTITY, account=account)
        assert (result.status_code, result.json()) == (200, {"schema_version": 1, "kind": "account"})
        assert _cookies(result) == []
    anonymous = _get(IDENTITY)
    assert (anonymous.status_code, anonymous.json()) == (401, UNAUTHENTICATED)
    assert world.counting.opened == opened


def test_identity_prefers_a_live_screen_and_falls_back_after_revocation(world: _World) -> None:
    campaign, _ = world.live()
    grant = world.grant(campaign)
    account_reads = world.auth.reads
    for account in (None, GM_A):
        result = _get(IDENTITY, account=account, grant=grant)
        assert (result.status_code, result.json()) == (200, {"schema_version": 1, "kind": "screen"})
        assert _cookies(result) == []
    assert world.auth.reads == account_reads
    assert world.lifecycle.leave(grant, now=world.now[0])
    fallback = _get(IDENTITY, account=GM_A, grant=grant)
    assert (fallback.status_code, fallback.json()) == (200, {"schema_version": 1, "kind": "account"})
    anonymous = _get(IDENTITY, grant=grant)
    assert (anonymous.status_code, anonymous.json()) == (401, UNAUTHENTICATED)
    for result in (fallback, anonymous):
        assert _deletes_the_grant(result)
        assert _named(result, config.SESSION_COOKIE_NAME) == []


def test_table_sign_out_clears_the_account_and_cache_only_on_success(world: _World) -> None:
    client = TestClient(app, base_url="https://table.example")
    client.cookies.set(config.SESSION_COOKIE_NAME, _account(PLAYER), domain="table.example", path="/")
    assert client.get(IDENTITY).json()["kind"] == "account"
    foreign = client.post(SIGN_OUT, headers={"origin": "https://elsewhere.example"})
    assert (foreign.status_code, foreign.json()) == (403, {"detail": dict(FORBIDDEN_ORIGIN_DETAIL)})
    assert _cookies(foreign) == [] and "clear-site-data" not in foreign.headers
    signed_out = client.post(SIGN_OUT)
    assert (signed_out.status_code, signed_out.content) == (204, b"")
    assert len(_cookies(signed_out)) == 1
    assert {"path=/", "max-age=0"} <= _attributes(_named(signed_out, config.SESSION_COOKIE_NAME)[0])
    assert signed_out.headers.get_list("clear-site-data") == ['"cache", "storage"']
    for subsequent in (client.get(IDENTITY), client.post(SIGN_OUT)):
        assert (subsequent.status_code, subsequent.json()) == (401, UNAUTHENTICATED)
        assert _cookies(subsequent) == [] and "clear-site-data" not in subsequent.headers


@pytest.mark.parametrize("account", [None, PLAYER])
def test_table_sign_out_refuses_a_screen_even_after_account_preflight(world: _World, account: int | None) -> None:
    campaign, _ = world.live()
    grant = world.grant(campaign)
    client = TestClient(app, base_url="https://table.example")
    if account is not None:
        client.cookies.set(config.SESSION_COOKIE_NAME, _account(account), domain="table.example", path="/")
        assert client.get(IDENTITY).json()["kind"] == "account"
    client.cookies.set(table_api.SCREEN_COOKIE, grant, domain="table.example", path="/table")
    account_reads = world.auth.reads
    refused = client.post(SIGN_OUT)
    assert (refused.status_code, refused.json()) == (409, {"detail": {
        "code": "conflict", "message": "The table access changed. Refresh the table.", "retryable": False,
    }})
    assert _cookies(refused) == [] and "clear-site-data" not in refused.headers
    assert client.get(IDENTITY).json()["kind"] == "screen"
    assert world.auth.reads == account_reads
    assert client.get("/auth/me").status_code == (401 if account is None else 200)


def test_table_sign_out_discards_a_revoked_screen_and_signs_out_the_account(world: _World) -> None:
    campaign, _ = world.live()
    stale = _stale(world, campaign)
    signed_out = _post(SIGN_OUT, account=PLAYER, grant=stale)
    assert (signed_out.status_code, signed_out.content) == (204, b"")
    assert _deletes_the_grant(signed_out)
    assert {"path=/", "max-age=0"} <= _attributes(_named(signed_out, config.SESSION_COOKIE_NAME)[0])
    assert signed_out.headers.get_list("clear-site-data") == ['"cache", "storage"']
    refused = _post(SIGN_OUT, grant=stale)
    assert (refused.status_code, refused.json()) == (401, UNAUTHENTICATED)
    assert _deletes_the_grant(refused) and _named(refused, config.SESSION_COOKIE_NAME) == []
    assert "clear-site-data" not in refused.headers


@pytest.fixture
def reading(world: _World) -> Iterator[_Reading]:
    """A live table whose table slot shows an NPC's name and whose confirmed seat
    holds a private copy of its voice, an awaiting seat holding a held one."""
    world.auth._users.append(User(id=AWAITING, email="u5@example.com", role="dm", created_at=T0))
    rows = InMemoryRevealStore(world.db)
    documents = InMemoryDocumentStore(world.db)
    seats = InMemoryParticipantStore(world.db)
    served = Reveals(
        world.db,
        campaigns=world.campaigns,
        sessions=InMemoryTableSessionStore(world.db, slot_clear=slot_clear_for(rows)),
        reveals=rows,
        documents=documents,
        audit=world.audit,
    )
    campaign, session = world.live()
    seat_ids = []
    for player, confirm in ((CONFIRMED, True), (AWAITING, False)):
        with world.db.transaction() as unit:
            seat = seats.add(unit, campaign, alias=f"Seat {player}", now=T0).id
            seats.offer(unit, campaign, seat, user_id=player)
            seats.accept(unit, campaign, seat, user_id=player, now=T0)
            if confirm:
                seats.confirm(unit, campaign, seat, now=T0)
        seat_ids.append(str(seat))

    def new_document() -> str:
        with world.db.transaction() as unit:
            made = documents.create(
                unit, campaign, doc_type=DocumentTypeId.NPC, type_version=1, data=dict(CANARY), author=Author.GM
            )
        with world.db.transaction() as unit:
            documents.seal(unit, campaign, made.id)
        return str(made.id)

    shown, private, held = new_document(), new_document(), new_document()
    plan: list[tuple[str, Audience, tuple[str, ...]]] = [
        (shown, TableAudience(), ("name",)),
        (private, ParticipantsAudience(frozenset({seat_ids[0]})), ("voice",)),
        (held, ParticipantsAudience(frozenset({seat_ids[1]})), ("voice",)),
    ]
    for n, (document, audience, mask) in enumerate(plan):
        with world.db.transaction() as unit:
            found = world.sessions.get(unit, session)
        assert found is not None
        command = DisplayCommand(
            campaign, session, f"cmd_reading_{n:010d}", found.reveal_epoch, document, 1, mask, audience
        )
        served.display(command, owner_id=GM_A, now=T0)
    reads = TableReads(world.counting, rows, documents)
    app.dependency_overrides[appmod.get_table_reads] = lambda: reads
    app.dependency_overrides[appmod.get_reveals] = lambda: served
    app.dependency_overrides[reveals_api.get_clock] = lambda: world.now[0]
    secret = world.grant(campaign)
    live = world.lifecycle.resolve_screen(secret, now=T0)
    assert live is not None
    ids = {campaign, session, shown, private, held, *seat_ids, secret, live.grant_id}
    yield _Reading(world, campaign, session, ids, secret, live.grant_id, new_document())
    app.dependency_overrides.pop(appmod.get_table_reads, None)
    app.dependency_overrides.pop(appmod.get_reveals, None)
    app.dependency_overrides.pop(reveals_api.get_clock, None)


def test_every_viewers_bytes_hold_the_masked_text_and_no_other_field_and_no_id(reading: _Reading) -> None:
    """T-1 on the raw response bytes and headers, and T-23's owner row: the
    owner's account on a table route reads the table slot only, as a guest.
    Kills: a projection built from the whole document, a private copy sent to
    anyone but its seat, an id in a body or a header, a missing header."""
    at = SNAPSHOT_AT + reading.campaign
    viewers = {
        "owner": _get(at, account=GM_A),
        "confirmed seat": _get(at, account=CONFIRMED),
        "awaiting seat": _get(at, account=AWAITING),
        "screen": _get(at, grant=reading.grant),
    }
    for name, answer in viewers.items():
        assert answer.status_code == 200, (name, answer.text)
        assert answer.headers["cache-control"] == "no-store"
        assert answer.headers["cross-origin-resource-policy"] == "same-origin"
        assert answer.headers["content-type"].startswith("application/json")
        assert answer.headers["x-content-type-options"] == "nosniff"
        assert answer.headers["referrer-policy"] == "strict-origin-when-cross-origin"
        TableSnapshot.model_validate_json(answer.content)
        raw = answer.content.decode()
        assert CANARY["name"] in raw, name
        assert "Canary-Qualifier" not in raw and "Canary-Tag" not in raw, name
        assert ("Canary-Voice" in raw) == (name == "confirmed seat"), name
        assert not any(i in raw or i in str(answer.headers) for i in reading.ids), name
        for key in ("session_id", "document_id", "participant_id", "disclosure_id", "epoch"):
            assert key not in raw, (name, key)
    assert '"role":"participant"' in viewers["confirmed seat"].text.replace(" ", "")
    assert '"role":"guest"' in viewers["owner"].text.replace(" ", "")


def test_everyone_not_entitled_gets_the_one_inactive(reading: _Reading) -> None:
    """SEC-46: a stranger, another GM, no live session, a missing campaign, an id
    of another kind, a missing or empty query: one body, one set of headers, and
    no cookie deleted or set. Kills: a distinct answer for any of them."""
    world = reading.world
    ended = world.campaign(GM_B, "Ended")
    world.lifecycle.end(GM_B, ended, world.start(ended, GM_B), now=T0)
    refusals = {
        "a stranger": _get(SNAPSHOT_AT + reading.campaign, account=BYSTANDER),
        "another GM": _get(SNAPSHOT_AT + reading.campaign, account=GM_B),
        "no live session": _get(SNAPSHOT_AT + ended, account=GM_B),
        "a missing campaign": _get(SNAPSHOT_AT + "cmp_" + "z" * 22, account=GM_A),
        "another kind of id": _get(SNAPSHOT_AT + "doc_" + "z" * 22, account=GM_A),
        "no query": _get("/table/snapshot", account=GM_A),
        "an empty query": _get(SNAPSHOT_AT, account=GM_A),
        "a live screen of this campaign, asked about another": _get(
            SNAPSHOT_AT + "cmp_" + "z" * 22, account=BYSTANDER, grant=reading.grant
        ),
    }
    shapes = {name: _shape(answer) for name, answer in refusals.items()}
    assert len(set(shapes.values())) == 1, shapes
    one = refusals["a stranger"]
    assert (one.status_code, one.json()) == (404, INACTIVE) and _cookies(one) == []
    signed_out = _get(SNAPSHOT_AT + reading.campaign)
    assert (signed_out.status_code, signed_out.json()) == (401, UNAUTHENTICATED)


def test_the_order_of_checks_opens_no_transaction_before_the_id_shape(reading: _Reading) -> None:
    """Fetch Metadata, then the principal, then the id shape, then the budget:
    a cross-site read is the 403 and a malformed id the 404, and neither opens a
    transaction. Kills: the id shape checked after the read."""
    world = reading.world
    before = world.counting.opened
    cross = _get(SNAPSHOT_AT + reading.campaign, account=GM_A, headers={"sec-fetch-site": "cross-site"})
    assert (cross.status_code, cross.json()["detail"]["code"]) == (403, "cross_site")
    assert _get(SNAPSHOT_AT + "not-an-id", account=GM_A).status_code == 404
    assert _get(SNAPSHOT_AT + "cmp_" + "a" * 21 + "!", account=GM_A).status_code == 404
    assert world.counting.opened == before
    assert _get(SNAPSHOT_AT + reading.campaign, account=GM_A).status_code == 200
    assert world.counting.opened == before + 1, "one transaction per entitled read"


@pytest.mark.parametrize("path", [SNAPSHOT, IDENTITY])
def test_the_read_budget_is_keyed_by_the_principal_and_never_by_the_source(
    reading: _Reading, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """SEC-47(1). Two accounts and a screen behind one source spend their own
    budgets: the keys are `account:<id>` and `screen:<grant>`, and past its bound
    one principal is the 429 while the others still read. Kills: keying by
    `client_source`; one shared budget."""
    seen: list[str] = []
    real = ratelimit.check_table_read

    def spy(key: str) -> None:
        seen.append(key)
        real(key)

    monkeypatch.setattr(ratelimit, "check_table_read", spy)
    monkeypatch.setattr(ratelimit, "table_read_limiter", SlidingWindowLimiter(2, 3600))
    at = SNAPSHOT_AT + reading.campaign if path == SNAPSHOT else IDENTITY
    assert [_get(at, account=GM_A).status_code for _ in range(2)] == [200, 200]
    spent = reading.world.counting.opened
    refused = _get(at, account=GM_A)
    assert refused.status_code == 429 and refused.json()["detail"]["code"] == "throttled_user"
    assert int(refused.headers["retry-after"]) >= 1
    assert reading.world.counting.opened == spent, "a throttled read opens no transaction"
    assert _get(at, account=CONFIRMED).status_code == 200
    assert _get(at, grant=reading.grant).status_code == 200
    assert seen == [f"account:{GM_A}"] * 3 + [f"account:{CONFIRMED}", f"screen:{reading.grant_id}"]


def test_a_refusal_is_counted_against_the_source_and_never_an_entitled_read(
    reading: _Reading, monkeypatch: pytest.MonkeyPatch
) -> None:
    """SEC-47(2): only a request that failed spends the source's refusal budget,
    after the lookup; past it the next would-be refusal is a 429, and an entitled
    principal on the same source still reads. Kills: counting before the lookup."""
    monkeypatch.setattr(ratelimit, "source_limiter", SlidingWindowLimiter(2, 3600))
    at = SNAPSHOT_AT + reading.campaign
    assert [_get(at, account=GM_A).status_code for _ in range(4)] == [200] * 4
    assert [_get(at, account=BYSTANDER).status_code for _ in range(3)] == [404, 404, 429]
    assert _get(at, account=GM_A).status_code == 200


def test_a_degraded_instance_and_a_database_error_are_a_retryable_503_that_names_no_text(
    reading: _Reading, caplog: pytest.LogCaptureFixture
) -> None:
    """Kills: a 500; a log line that carries the driver's message."""
    at = SNAPSHOT_AT + reading.campaign
    app.dependency_overrides[appmod.get_table_reads] = lambda: None
    degraded = _get(at, account=GM_A)
    assert (degraded.status_code, degraded.json()["detail"]["code"]) == (503, "backend_unavailable")

    class Failing:
        def snapshot(self, *args: Any, **kwargs: Any) -> Any:
            raise psycopg.OperationalError("the row says Canary-Name-9f1c")

    app.dependency_overrides[appmod.get_table_reads] = lambda: Failing()
    with caplog.at_level(logging.DEBUG):
        failed = _get(at, account=GM_A)
    assert (failed.status_code, failed.json()["detail"]["retryable"]) == (503, True)
    assert "OperationalError" in caplog.text and "Canary" not in caplog.text + failed.text


def _confirm_route(reading: _Reading, *, audience: dict[str, Any], mask: list[str], command: str) -> Response:
    with reading.world.db.transaction() as unit:
        found = reading.world.sessions.get(unit, reading.session)
    assert found is not None
    body = {
        "schema_version": 1,
        "command_id": command,
        "document_id": reading.document,
        "session_id": reading.session,
        "reveal_epoch": found.reveal_epoch,
        "version": 1,
        "mask": mask,
        "audience": audience,
    }
    return _post(f"/campaigns/{reading.campaign}/reveals", body, account=GM_A)


def test_a_confirm_after_a_fact_narrowing_is_refused_at_the_route_and_no_reader_sees_it(reading: _Reading) -> None:
    """RC-2's route half, end to end through both route families. A Confirm made
    before a fact-changing narrowing shows (a reader sees it); the narrowing
    (an archive; a removed seat) lands; the Confirm composed before it is refused
    (409 for the archived campaign, 422 `audience` for the removed seat) and
    what a reader sees is byte for byte what it was. Kills: a Confirm that
    survives an archive or names a removed seat."""
    world, at = reading.world, SNAPSHOT_AT + reading.campaign
    shown = _confirm_route(reading, audience={"kind": "table"}, mask=["qualifier"], command="cmd_rc2_before_0001")
    assert shown.status_code == 200, shown.text
    assert "Canary-Qualifier" in _get(at, account=CONFIRMED).text, "a Confirm before the narrowing shows"
    before = _get(at, account=CONFIRMED).content
    with world.db.transaction() as unit:
        seats = InMemoryParticipantStore(world.db)
        removed = seats.add(unit, reading.campaign, alias="Gone", now=T0).id
        seats.offer(unit, reading.campaign, removed, user_id=BYSTANDER)
        seats.accept(unit, reading.campaign, removed, user_id=BYSTANDER, now=T0)
        seats.confirm(unit, reading.campaign, removed, now=T0)
    with world.db.transaction() as unit:
        InMemoryParticipantStore(world.db).remove(unit, reading.campaign, removed, now=T0)
    to_removed = {"kind": "participants", "participant_ids": [str(removed)]}
    gone = _confirm_route(reading, audience=to_removed, mask=["voice"], command="cmd_rc2_removed_0001")
    assert (gone.status_code, gone.json()["detail"]["field"]) == (422, "audience")
    with world.db.transaction() as unit:
        world.campaigns.set_archived(unit, reading.campaign, owner_id=GM_A, archived=True)
    late = _confirm_route(reading, audience={"kind": "table"}, mask=["voice"], command="cmd_rc2_archived_001")
    assert (late.status_code, late.json()["detail"]["code"]) == (409, "conflict")
    assert _get(at, account=CONFIRMED).content == before, "nothing a reader sees changed"
