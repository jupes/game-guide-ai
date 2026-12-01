"""
service/tests/test_spa_fallback.py -- agent-forge-harness-y40, R10.

Proves the cold-load allowlist against FastAPI directly, not against nginx:
nginx's `try_files` is a catch-all, so a browser E2E spec "passing" there
proves nothing about production, where `service/app.py` + `StaticFiles` is
the only thing standing between a deep link and a 404
(docs/adr/client-routing.md has the fact table this fixes).

The routing table under test is built FRESH for every test in this file, in
`_fresh_app()` -- NEVER by calling `install_spa` on the `service.app.app`
singleton. FastAPI has no unmount; `service/tests/conftest.py` already lives
on that singleton for the whole suite, and a mount added there would leak
into every later test file in the session, making
`test_missing_dist_registers_nothing_and_chat_is_405` pass or fail depending
on pytest's file ordering. `_fresh_app()` gives byte-identical answers
whether or not this checkout has a real `ui/dist` built, because it removes
exactly the routes `install_spa` would have added and nothing else.

The middleware smoke tests drive requests through the REAL `service.app.app`
because a fresh `FastAPI()` carries no middleware. They use the same
save/mutate/restore pattern already used
by `service/tests/test_app.py::test_chat_resolves_with_static_mount` and
`service/tests/test_security_headers.py::test_the_spa_document_from_the_static_mount_carries_the_policy`
(both un-edited by this change): capture `app.router.routes`, install onto
the singleton, assert, and restore the exact prior list in `finally` --
so nothing survives the test even if an assertion raises.
"""

from __future__ import annotations

import ast
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.routing import Mount

import config
import service.app as service_app
from service import google_oidc
from service.security_headers import CONTENT_SECURITY_POLICY, TABLE_PAGE_HEADERS
from service.spa_fallback import (
    CLIENT_ROUTES,
    SPA_MOUNT_NAME,
    SPA_ROUTE_PREFIX,
    install_spa,
)

APP_PY = Path(service_app.__file__)


def _is_spa_route(route: object) -> bool:
    name = getattr(route, "name", "") or ""
    return name == SPA_MOUNT_NAME or name.startswith(SPA_ROUTE_PREFIX)


def _fresh_app() -> FastAPI:
    """A FastAPI carrying every real API route and NONE of the SPA fallback.

    Verified (alignment doc, section 2) to answer every one of `/profile`,
    `/`, `/nope`, `/chat`, `/assets/app-abc.js`, `/table/x` byte-identically
    whether or not the singleton this filters from has a real `ui/dist`
    mounted -- because the filter removes exactly what `install_spa` would
    have added, by name, and nothing else.
    """
    api_routes = [r for r in service_app.app.routes if not _is_spa_route(r)]

    # Anti-vacuity guards -- run unconditionally, fail loudly. If these ever
    # stop holding (e.g. a rename in spa_fallback.py the filter above wasn't
    # updated for), the table this builds is not what its name claims.
    assert api_routes, "the filtered route list is empty -- did the app fail to import its routes?"
    assert not any(isinstance(r, Mount) for r in api_routes), (
        "a Mount survived the SPA-route filter -- SPA_MOUNT_NAME must have "
        "changed without this filter being updated"
    )
    assert not any(getattr(r, "path", None) in CLIENT_ROUTES for r in api_routes), (
        "a CLIENT_ROUTES path survived the SPA-route filter -- SPA_ROUTE_PREFIX "
        "must have changed without this filter being updated"
    )

    fresh = FastAPI()
    fresh.router.routes = list(api_routes)
    return fresh


@pytest.fixture
def tmp_dist(tmp_path: Path) -> Path:
    dist = tmp_path / "dist"
    dist.mkdir()
    (dist / "index.html").write_text(
        "<html><body>test-fixture-index</body></html>", encoding="utf-8",
    )
    (dist / "table.html").write_text("<html><body>test-fixture-table</body></html>", encoding="utf-8")
    (dist / "manifest.webmanifest").write_text('{"start_url":"/"}', encoding="utf-8")
    assets = dist / "assets"
    assets.mkdir()
    (assets / "app-abc123.js").write_text(
        "console.log('test-fixture-asset');", encoding="utf-8",
    )
    return dist


@pytest.fixture
def routed_client(tmp_dist: Path) -> TestClient:
    app = _fresh_app()
    install_spa(app, tmp_dist)
    return TestClient(app)


@pytest.fixture(params=["service-only", "with-bundle"])
def api_client(request: pytest.FixtureRequest, tmp_dist: Path) -> TestClient:
    app = _fresh_app()
    install_spa(app, tmp_dist if request.param == "with-bundle" else tmp_dist / "not-built")
    return TestClient(app, follow_redirects=False)


@pytest.mark.parametrize(("method", "path"), [
    ("POST", "/auth/no-such-operation"),
    ("PUT", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/assetz/ast_bbbbbbbbbbbbbbbbbbbbbb"),
    ("PATCH", "/no-such-api"),
    ("DELETE", "/table/no-such-operation"),
    ("OPTIONS", "/auth/no-such-operation"),
    ("POST", "/auth/no-such-operation/"),
])
def test_unknown_non_read_api_paths_have_a_neutral_json_404(api_client: TestClient, method: str, path: str) -> None:
    response = api_client.request(method, path)
    assert (response.status_code, response.content) == (404, b'{"detail":"Not Found"}')
    assert response.headers["content-type"] == "application/json"
    assert "allow" not in response.headers
    assert "location" not in response.headers


def test_known_trailing_slash_write_keeps_the_route_redirect(api_client: TestClient) -> None:
    response = api_client.post("/auth/login/?source=test")
    assert response.status_code == 307
    assert response.headers["location"] == "http://testserver/auth/login?source=test"


def test_non_read_static_route_requires_an_existing_file(routed_client: TestClient) -> None:
    for filename, status, detail in (
        ("app-abc123.js", 405, "Method Not Allowed"),
        ("app-missing.js", 404, "Not Found"),
    ):
        response = routed_client.post(f"/assets/{filename}", follow_redirects=False)
        assert response.status_code == status
        assert response.json() == {"detail": detail}
        assert response.headers["content-type"] == "application/json"
        assert "location" not in response.headers


@pytest.mark.parametrize(("method", "path", "allow"), [
    ("DELETE", "/healthz", "GET"),
    ("DELETE", "/health/ready", "GET"),
    ("PATCH", "/auth/login", "POST"),
    ("PUT", "/chat", "POST"),
    ("OPTIONS", "/campaigns", "GET"),
])
def test_wrong_method_on_an_api_path_preserves_its_allow_header(
    api_client: TestClient, method: str, path: str, allow: str,
) -> None:
    response = api_client.request(method, path)
    assert (response.status_code, response.content) == (405, b'{"detail":"Method Not Allowed"}')
    assert response.headers["content-type"] == "application/json"
    assert response.headers["allow"] == allow


def test_disabled_sign_in_is_indistinguishable_from_an_unknown_api_path(
    api_client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    for setting in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_OAUTH_REDIRECT_URI"):
        monkeypatch.setattr(config, setting, "")

    def unexpected_provider_call(*args: object, **kwargs: object) -> None:
        pytest.fail("disabled sign-in reached the provider")

    monkeypatch.setattr(google_oidc, "http_client", unexpected_provider_call)
    monkeypatch.setattr(google_oidc, "authorization_url", unexpected_provider_call)
    for method, path in (("GET", "/auth/google/start"), ("GET", "/auth/google/callback"),
                         ("POST", "/auth/google/start"), ("POST", "/auth/google/unlink")):
        headers = {"Sec-Fetch-Site": "cross-site"}
        unknown = api_client.request(method, "/auth/no-such-sign-in", headers=headers)
        response = api_client.request(method, path, headers=headers)
        assert response.status_code == unknown.status_code == 404, path
        assert response.content == unknown.content == b'{"detail":"Not Found"}'
        assert response.headers["content-type"] == unknown.headers["content-type"] == "application/json"
        for name in ("allow", "location", "set-cookie"):
            assert name not in response.headers and name not in unknown.headers


# ── A1 -- cold load of an allowlisted path ───────────────────────────────────


@pytest.mark.parametrize("path", ["/profile", "/workspace", "/", "/tavern"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_allowlisted_path_serves_index_html(
    routed_client: TestClient, tmp_dist: Path, path: str, method: str,
) -> None:
    response = routed_client.request(method, path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    if method == "GET":
        assert response.content == (tmp_dist / "index.html").read_bytes()
    else:
        assert response.content == b""


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_table_deep_link_serves_a_shell_with_its_own_policy(
    routed_client: TestClient, tmp_dist: Path, method: str,
) -> None:
    response = routed_client.request(
        method, "/table?campaign_id=cmp_example", headers={"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"}
    )
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    for name, value in TABLE_PAGE_HEADERS.items():
        assert response.headers[name] == value
    if method == "GET":
        assert response.content == (tmp_dist / "table.html").read_bytes()
    else:
        assert response.content == b""


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_public_manifest_serves_the_built_file(routed_client: TestClient, method: str) -> None:
    response = routed_client.request(method, "/manifest.webmanifest")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/manifest+json"
    assert "set-cookie" not in response.headers
    if method == "GET":
        assert response.json() == {"start_url": "/"}


# ── A2 -- the fallback is an allowlist, not a catch-all ──────────────────────


@pytest.mark.parametrize(
    "path",
    # `/auth/nope`: an unknown subpath of a real API prefix (N-2) must not
    # fall through to index.html either.
    [
        "/nope", "/verify", "/reset", "/billing/return", "/table/x", "/table.html", "/t/abc",
        "/profile/", "/auth/nope", "/tavern/", "/taverns",
    ],
)
def test_unknown_path_is_a_json_404(routed_client: TestClient, path: str) -> None:
    response = routed_client.get(path)
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {"detail": "Not Found"}


def test_chat_is_404_not_405_when_the_spa_is_mounted(routed_client: TestClient) -> None:
    """Different from a service-only deployment (405 there --
    `test_missing_dist_registers_nothing_and_chat_is_405`, below): a
    `Mount("/")` takes the full unmatched path, so GET /chat never reaches
    the 405 that "wrong method on a real route" would otherwise produce.
    Recorded as a known behaviour change in docs/adr/client-routing.md."""
    response = routed_client.get("/chat")
    assert response.status_code == 404
    assert response.headers["content-type"] == "application/json"


@pytest.mark.parametrize("path", ["/healthz", "/health/ready"])
def test_health_routes_are_unaffected(routed_client: TestClient, path: str) -> None:
    response = routed_client.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"


# ── A3 -- /assets is not shadowed, and API routes still win ──────────────────


@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_assets_are_not_shadowed(routed_client: TestClient, tmp_dist: Path, method: str) -> None:
    response = routed_client.request(method, "/assets/app-abc123.js")
    assert response.status_code == 200
    asset = (tmp_dist / "assets" / "app-abc123.js").read_bytes()
    assert response.content == (asset if method == "GET" else b"")
    assert int(response.headers["content-length"]) == len(asset)
    # Deliberately not asserting the exact subtype: `mimetypes` reads the
    # Windows registry, so it is a per-machine fact on this dev box and would
    # differ from CI's Linux runner. Only the shape that matters is pinned.
    assert not response.headers["content-type"].startswith("text/html")


def test_post_chat_reaches_the_api(routed_client: TestClient) -> None:
    response = routed_client.post("/chat", json={})
    # Never text/html: whatever status this is (422 for a bad body, most
    # likely), it came from the API, not from the SPA mount swallowing it.
    assert not response.headers["content-type"].startswith("text/html")


# ── A4 -- nothing is registered after the SPA installer ─────────────────────


def test_spa_fallback_is_registered_after_every_api_route() -> None:
    """`install_spa(app, _UI_DIST)` is the ONLY installer call in
    `service/app.py`, a bare top-level statement, and the module's LAST one.

    A `Mount("/")` shadows everything registered after it, however it is
    registered: `@app.get`, `@app.api_route`, `app.router.add_api_route`,
    `app.add_route`, `app.mount`, a helper handed `app`, even a second
    statement on the same line. A list of registration methods can only ever
    name some of those; "nothing comes after the installer" covers them all.
    And there must be exactly one call: an earlier one would shadow every
    route registered between the two."""
    tree = ast.parse(APP_PY.read_text(encoding="utf-8"))
    installer_calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "install_spa"
    ]
    assert len(installer_calls) == 1, (
        f"expected exactly one install_spa(...) call in service/app.py, found "
        f"{len(installer_calls)} at line(s) {[call.lineno for call in installer_calls]}"
    )
    (installer,) = installer_calls

    positions = [
        index
        for index, statement in enumerate(tree.body)
        if isinstance(statement, ast.Expr) and statement.value is installer
    ]
    assert positions, (
        f"install_spa(...) (line {installer.lineno}) must be a bare top-level "
        "statement of service/app.py, not nested inside another statement"
    )
    after_installer = positions[0] + 1
    trailing = [
        f"line {statement.lineno}: {ast.unparse(statement).splitlines()[0]}"
        for statement in tree.body[after_installer:]
    ]
    assert not trailing, (
        f"statement(s) found AFTER install_spa(...) (line {installer.lineno}) in "
        f"service/app.py: {trailing}. A Mount('/') matches everything, so any route "
        "registered after it is unreachable -- keep install_spa(...) the last statement."
    )


# ── A5 -- with no ui/dist, the service behaves exactly as today ─────────────


def test_missing_dist_registers_nothing_and_chat_is_405(tmp_path: Path) -> None:
    app = _fresh_app()
    before = list(app.router.routes)

    install_spa(app, tmp_path / "does-not-exist")

    assert list(app.router.routes) == before, "install_spa registered something despite a missing dist"

    client = TestClient(app)
    assert client.get("/profile").status_code == 404
    # No StaticFiles mount at all, so an unregistered method on a real path
    # gets FastAPI's ordinary 405 -- not a Mount's blanket 404. `app` is
    # fresh, so this cannot depend on pytest's file ordering.
    assert client.get("/chat").status_code == 405


# ── LA-3 -- the CSP middleware still wraps an allowlisted route ─────────────


@pytest.fixture
def _spa_installed_on_the_real_app(tmp_dist: Path) -> Iterator[None]:
    """Install onto the REAL singleton -- the only way to exercise its actual
    middleware stack (LA-3: "R10's fresh FastAPI() carries no middleware, so
    it cannot be this proof") -- and restore it unconditionally. `install_spa`
    only ever APPENDS to `app.router.routes`, so replacing the list with the
    exact snapshot taken before this fixture ran fully undoes it, the same
    way `test_app.py::test_chat_resolves_with_static_mount` and
    `test_security_headers.py::test_the_spa_document_from_the_static_mount_carries_the_policy`
    already do for their own temporary mounts."""
    saved_routes = list(service_app.app.routes)
    try:
        # Inside the `try`: an install that fails partway through must not
        # leak the routes it did register.
        # A checkout with its own built UI must serve the explicit fixture too.
        service_app.app.router.routes[:] = [route for route in saved_routes if not _is_spa_route(route)]
        install_spa(service_app.app, tmp_dist)
        yield
    finally:
        service_app.app.router.routes[:] = saved_routes


def test_the_csp_middleware_still_wraps_an_allowlisted_route(
    _spa_installed_on_the_real_app: None,
) -> None:
    """The security-header middleware also covers the SPA entry routes (LA-3)."""
    response = TestClient(service_app.app).get("/profile")
    assert response.status_code == 200
    assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY


def test_bundled_application_preserves_api_errors_and_serves_its_asset(
    _spa_installed_on_the_real_app: None, tmp_dist: Path,
) -> None:
    client = TestClient(service_app.app, follow_redirects=False)
    missing = client.post("/auth/no-such-operation")
    wrong_method = client.delete("/healthz")
    assert (missing.status_code, missing.json()) == (404, {"detail": "Not Found"})
    assert "allow" not in missing.headers
    assert (wrong_method.status_code, wrong_method.json()) == (405, {"detail": "Method Not Allowed"})
    assert wrong_method.headers["allow"] == "GET"
    for response in (missing, wrong_method):
        assert response.headers["content-type"] == "application/json"
        assert response.headers["content-security-policy"] == CONTENT_SECURITY_POLICY

    asset = client.get("/assets/app-abc123.js")
    assert asset.status_code == 200
    assert asset.content == (tmp_dist / "assets" / "app-abc123.js").read_bytes()


def test_the_csp_header_is_absent_when_the_middleware_is_bypassed() -> None:
    """The red half of the test above: talk to a fresh app that carries the
    SAME allowlisted route but NONE of the real app's middleware, and show
    the header is genuinely absent -- proving the assertion above is actually
    exercising the middleware, not something the allowlist route sets on its
    own."""
    with tempfile.TemporaryDirectory() as tmp:
        dist = Path(tmp)
        (dist / "index.html").write_text("<html>bypassed</html>", encoding="utf-8")
        bypassed = _fresh_app()  # carries the API routes but no middleware
        install_spa(bypassed, dist)

        response = TestClient(bypassed).get("/profile")
        assert response.status_code == 200
        assert "content-security-policy" not in {k.lower() for k in response.headers}
