"""The service sends the Content-Security-Policy, and means it (va8).

Four response shapes, because the middleware has to cover all of them: a plain
API response, a handled error, the SPA document served by the StaticFiles mount
in production, and a route that sets a stricter policy for itself.

Plus the one test that makes the other three worth having. Every other check in
this change compares the policy against something the same change wrote — the
nginx contract test compares two files we control, the E2E test reads the value
out of nginx.conf. `img-src *` would sail through all of them. The two tests at
the bottom pin what the policy MEANS, absolutely.

Unexpected route errors also pass through the security-header middleware.
"""

from __future__ import annotations

import asyncio
import tempfile
from pathlib import Path
from unittest.mock import Mock

import pytest
from fastapi import Request, Response
from fastapi.staticfiles import StaticFiles
from fastapi.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from service.app import app, get_auth_store
from service.auth_store import InMemoryAuthStore
from service.platform_api import ChatMetricsMiddleware
from service.route_errors import RouteErrors
from service.security_headers import (
    CONTENT_SECURITY_POLICY,
    CROSS_ORIGIN_OPENER_POLICY,
    CROSS_ORIGIN_RESOURCE_POLICY,
    PERMISSIONS_POLICY,
    REFERRER_POLICY,
    STRICT_TRANSPORT_SECURITY,
    X_CONTENT_TYPE_OPTIONS,
    SecurityHeadersMiddleware,
)
from service.spa_fallback import SPA_MOUNT_NAME, SPA_ROUTE_PREFIX
from service.workbench_api import body_reader

# y58 — the four headers this bead added, keyed by the response header name
# `TestClient` hands back (lower-cased, like the CSP checks above already do),
# and agent-forge-harness-5ir1's Strict-Transport-Security, held to the same
# four response shapes and the same `setdefault` rule.
NEW_HEADERS = {
    "x-content-type-options": X_CONTENT_TYPE_OPTIONS,
    "referrer-policy": REFERRER_POLICY,
    "cross-origin-opener-policy": CROSS_ORIGIN_OPENER_POLICY,
    "cross-origin-resource-policy": CROSS_ORIGIN_RESOURCE_POLICY,
    "permissions-policy": PERMISSIONS_POLICY,
    "strict-transport-security": STRICT_TRANSPORT_SECURITY,
}

# The 401 case needs the REAL guard: service/tests/conftest.py's autouse
# `_default_session` fixture overrides `require_session` for every test that is
# not marked `real_auth`, and without this mark that test would be asserting the
# header on a 200.
pytestmark = pytest.mark.real_auth


@pytest.fixture
def store():
    """An in-memory auth store, because `get_auth_store` 503s when the lifespan
    has not run — a 401 test that skipped this would be pinning a 503."""
    app.dependency_overrides[get_auth_store] = lambda: InMemoryAuthStore()
    yield
    app.dependency_overrides.clear()


def test_an_api_response_carries_the_policy() -> None:
    response = TestClient(app).get("/healthz")
    assert response.status_code == 200
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY


def test_an_api_response_carries_the_new_security_headers() -> None:
    """y58 — the four headers added after the CSP, on the same plain 200 the
    test above already covers for it."""
    response = TestClient(app).get("/healthz")
    assert response.status_code == 200
    for header_name, expected in NEW_HEADERS.items():
        assert response.headers[header_name] == expected


def test_a_handled_error_response_carries_the_policy(store) -> None:
    """A 401 is exactly when a reader is most exposed to an injected page, and
    it is produced by an HTTPException — which passes back out through the user
    middleware stack."""
    response = TestClient(app).get("/auth/me")
    assert response.status_code == 401
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY


def test_a_handled_error_response_carries_the_new_security_headers(store) -> None:
    """y58 — same 401 as above, same reasoning: a reader is most exposed right
    where they are least likely to be running the app's own JS defensively."""
    response = TestClient(app).get("/auth/me")
    assert response.status_code == 401
    for header_name, expected in NEW_HEADERS.items():
        assert response.headers[header_name] == expected


@pytest.mark.parametrize("generated_name", [None, "SyntheticSource\nSyntheticAuthorization"])
def test_unexpected_route_failure_is_generic_and_logs_only_stack_locations(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, generated_name: str | None,
) -> None:
    canaries = ("SyntheticCookie", "SyntheticAuthorization", "SyntheticQuery", "SyntheticSource", "SyntheticError")

    def fail():
        code = compile("raise RuntimeError('SyntheticError')", "SyntheticSource", "exec")
        frame_globals = {"__file__": "SyntheticSource"}
        if generated_name is not None:
            frame_globals["__name__"] = generated_name
        exec(code, frame_globals)

    monkeypatch.setitem(app.dependency_overrides, get_auth_store, fail)
    response = TestClient(app).get(
        "/auth/me?canary=SyntheticQuery",
        headers={"Cookie": "gga_session=SyntheticCookie", "Authorization": "Bearer SyntheticAuthorization"},
    )
    assert response.status_code == 500
    assert response.json() == {"detail": "internal error"}
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
    for header_name, expected in NEW_HEADERS.items():
        assert response.headers[header_name] == expected
    reports = [record for record in caplog.records if record.name == "service.route_errors"]
    assert len(reports) == 1
    assert "Traceback (module and line only)" in reports[0].getMessage()
    assert "<generated>, line 1" in reports[0].getMessage()
    assert reports[0].exc_info is None
    assert all(canary not in response.text and canary not in caplog.text for canary in canaries)


@pytest.mark.parametrize("path", ["/chat", "/table/presence"])
@pytest.mark.parametrize("partial", [None, b'{"schema_version":'], ids=["before-body", "partial-body"])
def test_disconnected_request_body_ends_without_response_or_error_log(
    path: str, partial: bytes | None, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch,
) -> None:
    incoming: list[Message] = []
    if partial is not None:
        incoming.append({"type": "http.request", "body": partial, "more_body": True})
    incoming.append({"type": "http.disconnect"})
    received = iter(incoming)
    sent: list[Message] = []
    read = body_reader(128)
    sink = Mock()
    monkeypatch.setattr(app.state, "metrics_sink", sink, raising=False)

    async def receive() -> Message:
        return next(received)

    async def send(message: Message) -> None:
        sent.append(message)

    async def route(scope: Scope, receive: Receive, send: Send) -> None:
        await read(Request(scope, receive))
        raise AssertionError("an interrupted body reached the route")

    middleware = ChatMetricsMiddleware(RouteErrors(route))
    asyncio.run(middleware({"type": "http", "path": path, "headers": [], "app": app}, receive, send))
    assert sent == []
    assert all(record.name != "service.route_errors" for record in caplog.records)
    sink.record.assert_not_called()


def test_started_response_gets_no_second_headers_or_private_transport_error() -> None:
    messages: list[Message] = []

    async def broken_body(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        raise ValueError("synthetic private stream failure")

    async def receive() -> Message:
        raise AssertionError("The body producer does not read the request")

    async def send(message: Message) -> None:
        messages.append(message)

    with pytest.raises(RuntimeError, match="HTTP response stopped after sending headers") as error:
        asyncio.run(RouteErrors(broken_body)({"type": "http"}, receive, send))
    assert error.value.__suppress_context__
    assert messages == [{"type": "http.response.start", "status": 200, "headers": []}]


def test_security_headers_preserve_streamed_frames_and_separate_cookies() -> None:
    cookies = [(b"set-cookie", b"session=; Path=/"), (b"set-cookie", b"screen=; Path=/table")]
    frames: list[Message] = [
        {"type": "http.response.body", "body": b"first", "more_body": True},
        {"type": "http.response.body", "body": b"last"},
        {"type": "http.response.trailers", "headers": [(b"x-checksum", b"ok")]},
    ]
    delivered: list[Message] = []

    async def stream(scope: Scope, receive: Receive, send: Send) -> None:
        await send({"type": "http.response.start", "status": 206, "headers": cookies.copy(), "trailers": True})
        for frame in frames:
            await send(frame)
            assert delivered[-1] == frame

    async def receive() -> Message:
        raise AssertionError("Preparing response headers must not consume the request")

    async def send(message: Message) -> None:
        delivered.append(message)

    asyncio.run(SecurityHeadersMiddleware(stream)({"type": "http"}, receive, send))
    start = delivered[0]
    assert (start["type"], start["status"], start["trailers"]) == ("http.response.start", 206, True)
    assert [header for header in start["headers"] if header[0] == b"set-cookie"] == cookies
    assert (b"content-security-policy", CONTENT_SECURITY_POLICY.encode()) in start["headers"]
    assert delivered[1:] == frames


def _without_built_ui(routes):
    return [
        route for route in routes
        if (name := getattr(route, "name", None) or "") != SPA_MOUNT_NAME and not name.startswith(SPA_ROUTE_PREFIX)
    ]


def test_the_spa_document_from_the_static_mount_carries_the_policy() -> None:
    """In production one process serves the API and the built SPA (app.py mounts
    ui/dist at "/"), so the document itself has to carry the header — that is the
    response whose policy governs everything the page then loads."""
    monkeypatch_marker = "<html>ui</html>"
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "index.html").write_text(monkeypatch_marker)
        saved_routes = list(app.router.routes)
        # Drop a real ui/dist mount if this checkout has one built, so the test
        # serves ITS index.html and not whatever happens to be on disk.
        app.router.routes[:] = _without_built_ui(saved_routes)
        app.mount("/", StaticFiles(directory=tmp, html=True), name="_test_static")
        try:
            response = TestClient(app).get("/")
            assert response.status_code == 200
            assert response.text == monkeypatch_marker, "served something other than the test's index.html"
            assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY
            # y58 — the document itself is what governs the page, so it has to
            # carry these four the same way it carries the CSP above.
            for header_name, expected in NEW_HEADERS.items():
                assert response.headers[header_name] == expected
        finally:
            app.router.routes[:] = saved_routes


# Every header the middleware sends, with the value the middleware defaults it
# to and a value a route has a real reason to send instead (review F2: the
# `setdefault` claim was pinned for the CSP alone, and an assignment for any of
# the other four survived the whole suite).
_ALL_HEADERS = {
    "content-security-policy": CONTENT_SECURITY_POLICY,
    **NEW_HEADERS,
}
_ROUTE_OWNED_VALUES = [
    # SEC-19: asset responses answer with their own policy.
    pytest.param("Content-Security-Policy", "default-src 'none'; sandbox", id="csp-sec19-asset"),
    # SEC-12/SEC-17 via 1kg.9.5: table and enrolment pages send `no-referrer`.
    pytest.param("Referrer-Policy", "no-referrer", id="referrer-1kg95-table-page"),
    # 1ir.3.4: GM pages grant the microphone to themselves, and nowhere else.
    pytest.param(
        "Permissions-Policy",
        "camera=(), microphone=(self), geolocation=(), payment=()",
        id="permissions-1ir34-gm-page",
    ),
    # A future popup flow (e.g. a payment provider's) would need this on its route.
    pytest.param("Cross-Origin-Opener-Policy", "same-origin-allow-popups", id="coop-popup-route"),
    pytest.param("Cross-Origin-Resource-Policy", "cross-origin", id="corp-explicit-route"),
    # `nosniff` is the header's only defined value, so no route has a real
    # alternative; a marker is what makes "the route's own value survived"
    # observable at all.
    pytest.param("X-Content-Type-Options", "y58-route-owned-marker", id="xcto-marker"),
    # 5ir1: the owner's preload decision would ship on a route before it ships here.
    pytest.param(
        "Strict-Transport-Security", "max-age=63072000; includeSubDomains; preload", id="hsts-preload-route"
    ),
]


@pytest.mark.parametrize(("header_name", "route_value"), _ROUTE_OWNED_VALUES)
def test_a_route_that_sets_its_own_policy_keeps_it(header_name: str, route_value: str) -> None:
    """`setdefault`, not assignment, for every header the middleware sends.
    SEC-19 requires asset responses to answer with their own `default-src
    'none'; sandbox`, 1kg.9.5's table pages their own `no-referrer`, 1ir.3.4's
    GM pages their own microphone grant — and none of those beads may have to
    unpick this middleware to do it."""
    # Positive control: were the route's value the middleware's own default,
    # an assignment would produce the same response and this test would pass
    # for the wrong reason.
    assert route_value != _ALL_HEADERS[header_name.lower()]
    path = f"/_y58_route_with_its_own_{header_name.lower()}"
    saved_routes = list(app.router.routes)
    app.router.routes[:] = _without_built_ui(saved_routes)

    @app.get(path)
    def _route_with_its_own_policy() -> Response:
        return Response(content="x", headers={header_name: route_value})

    try:
        response = TestClient(app).get(path)
        assert response.status_code == 200
        assert response.headers[header_name.lower()] == route_value
        # Per header, not all-or-nothing: owning one header must not cost the
        # route the middleware's defaults for the other four.
        for other_name, default in _ALL_HEADERS.items():
            if other_name != header_name.lower():
                assert response.headers[other_name] == default, other_name
    finally:
        app.router.routes[:] = saved_routes


# ── What the policy MEANS, not merely what it equals somewhere else ──────────


def test_default_resource_policy_is_exactly_one_same_origin_header() -> None:
    for path in ("/healthz", "/table/identity"):
        response = TestClient(app).get(path)
        assert response.headers.get_list("cross-origin-resource-policy") == ["same-origin"]


def test_the_policy_says_exactly_what_it_is_supposed_to_say() -> None:
    directives = {}
    for part in CONTENT_SECURITY_POLICY.split(";"):
        name, *sources = part.split()
        directives[name] = sources

    assert set(directives) == {"img-src", "connect-src", "object-src", "base-uri", "frame-ancestors"}
    # `img-src` and `connect-src` ARE the exfiltration channel this bead closes:
    # a remote image URL and a fetch to a third-party origin. If either grows a
    # source that is not this origin, the bug is back.
    assert directives["img-src"] == ["'self'", "data:", "blob:"]
    assert directives["connect-src"] == ["'self'"]
    assert directives["object-src"] == ["'none'"]
    assert directives["base-uri"] == ["'self'"]
    assert directives["frame-ancestors"] == ["'none'"]


def test_the_policy_string_is_pinned_character_for_character() -> None:
    """Editing this literal is a deliberate act: it changes what every reader's
    browser is allowed to fetch. The parse test above catches a wrong source
    list; this one also catches a typo a browser would silently ignore, like
    `base-url` for `base-uri` or a missing space after a semicolon."""
    assert CONTENT_SECURITY_POLICY == (
        "img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; "
        "base-uri 'self'; frame-ancestors 'none'"
    )


# ── y58's four headers: what each one MEANS, not merely what it equals ───────


def test_x_content_type_options_is_nosniff() -> None:
    assert X_CONTENT_TYPE_OPTIONS == "nosniff"


def test_referrer_policy_is_not_the_table_pages_stricter_no_referrer() -> None:
    """SEC-12/SEC-17 pin `no-referrer` for the table and enrolment pages
    specifically; a typo that copied that value here would silently make every
    OTHER page over-restrict referrers that this decision (docs/adr/
    security-headers-non-table-pages.md) deliberately does not."""
    assert REFERRER_POLICY == "strict-origin-when-cross-origin"
    assert REFERRER_POLICY != "no-referrer"


def test_cross_origin_opener_policy_is_same_origin() -> None:
    assert CROSS_ORIGIN_OPENER_POLICY == "same-origin"


def test_permissions_policy_denies_exactly_camera_microphone_geolocation_and_payment() -> None:
    """Feature-Policy-syntax parse test, same shape as the CSP one above:
    every allowlist must be empty — not merely present — including for `self`,
    or a typo like `microphone=(self)` landing here early would grant the very
    carve-out `agent-forge-harness-1ir.3.4` is supposed to add deliberately,
    on GM pages only, later."""
    directives = {}
    for part in PERMISSIONS_POLICY.split(","):
        name, _, allowlist = part.strip().partition("=")
        directives[name] = allowlist

    assert set(directives) == {"camera", "microphone", "geolocation", "payment"}
    assert directives["camera"] == "()"
    assert directives["microphone"] == "()"
    assert directives["geolocation"] == "()"
    assert directives["payment"] == "()"


def test_permissions_policy_string_is_pinned_character_for_character() -> None:
    assert PERMISSIONS_POLICY == "camera=(), microphone=(), geolocation=(), payment=()"


# ── 5ir1's Strict-Transport-Security: what it MEANS, not merely what it equals ──


def test_strict_transport_security_is_at_least_a_year_and_covers_subdomains() -> None:
    """Release review S9: a year is the least that outlives a custom domain's
    first visit by long enough to matter, and `includeSubDomains` is part of
    the decision. `preload` is the owner's to add, not this header's."""
    directives = [part.strip() for part in STRICT_TRANSPORT_SECURITY.split(";")]
    max_age = [d for d in directives if d.lower().startswith("max-age=")]
    assert len(max_age) == 1 and int(max_age[0].split("=", 1)[1]) >= 365 * 24 * 60 * 60
    assert "includeSubDomains" in directives
    assert "preload" not in {d.lower() for d in directives}


def test_strict_transport_security_string_is_pinned_character_for_character() -> None:
    assert STRICT_TRANSPORT_SECURITY == "max-age=31536000; includeSubDomains"
