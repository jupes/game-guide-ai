"""
Client-router server fallback: an ALLOWLIST, not a catch-all
(agent-forge-harness-y40).

Three client-side screens -- `/`, `/workspace`, `/profile` -- need to resolve
on a COLD load in the built SPA, not only in dev (where Vite's own dev-server
fallback already serves `index.html` for anything unmatched). In production
this app mounts the built `ui/dist` at "/" with `StaticFiles(html=True)`, and
a `StaticFiles` mount only answers a path that is a real file on disk --
`/profile` is not one, so it 404s today. `docs/adr/client-routing.md` has the
fact table this fixes and the two behaviour changes it causes.

The fallback is deliberately an ALLOWLIST rather than a catch-all
`/{path:path}` route: threat-model SEC-3 requires that Workbench routes not
enumerate, and a catch-all would swallow a mistyped API path into `text/html`
where a caller expected JSON (and would shadow `/assets/...`, MS-7).
`CLIENT_ROUTES` identifies the paths that serve the main application shell.
Unknown reads receive a JSON 404. Non-read methods on API paths use FastAPI's
normal route matching, including its 405 and Allow on a known path.
`service/app.py` installs the application-wide error handlers through
`install_workbench`. They delegate ordinary API errors to FastAPI.

`install_spa` must be the LAST thing `service/app.py` calls: the `StaticFiles`
mount it registers can match a read at every path, so it must follow API routes
(`service/tests/test_spa_fallback.py::test_spa_fallback_is_registered_after_every_api_route`
pins the order with an AST check over `service/app.py`).
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.routing import Match, Mount
from starlette.types import Scope

from .security_headers import TABLE_PAGE_HEADERS

#: The client screens. `ui/src/shell/routes.ts` is the client half of
#: this table; `tests/test_spa_routes_parity.py` fails if the two drift.
#: Exact-match only -- no parameters, no wildcards, no trailing slash.
CLIENT_ROUTES: tuple[str, ...] = ("/", "/workspace", "/profile", "/tavern")

#: Name prefix for each allowlist route `install_spa` registers. Exported so
#: a test can filter these (and the mount below) out of the live route table
#: deterministically -- never by `isinstance` alone, since a normal API route
#: and one of these look identical to it.
SPA_ROUTE_PREFIX = "spa:"

#: Name of the `StaticFiles` mount that serves everything else under `dist`
#: (chiefly `/assets/...`, the built bundle).
SPA_MOUNT_NAME = "ui"


class _BundleMount(Mount):
    """Serve bundle reads while leaving API method selection to the router."""

    def __init__(self, dist: Path) -> None:
        self._static = StaticFiles(directory=dist, html=True)
        super().__init__("/", app=self._static, name=SPA_MOUNT_NAME)
        # The release bundle is immutable. Its actual files can answer 405
        # without a filesystem lookup on the event loop for every unknown POST.
        self._files = frozenset(
            str(path.relative_to(dist)) for path in dist.rglob("*") if not path.is_symlink() and path.is_file()
        )

    def matches(self, scope: Scope) -> tuple[Match, Scope]:
        if scope["type"] != "http":
            return Match.NONE, {}
        if scope["method"] in {"GET", "HEAD"}:
            return super().matches(scope)
        if self._static.get_path(scope) in self._files:
            # An earlier API route with the same path retains its Allow header.
            _, child_scope = super().matches(scope)
            return Match.PARTIAL, child_scope
        return Match.NONE, {}


def install_spa(app: FastAPI, dist: Path) -> None:
    """Serve the built SPA from `dist`, if it exists; otherwise do nothing.

    Call this LAST -- after every API route is registered. When `dist` is a
    directory, registers, in this order:

    1. one route per `CLIENT_ROUTES` entry, answering GET and HEAD with
       `dist / "index.html"`. Not guarded by `require_session`: the
       signed-out visitor needs this shell to be able to reach Login at all.
    2. a `StaticFiles` mount at "/", so `/assets/...` keeps serving the
       built bundle.

    When `dist` is not a directory (a service-only image, or any checkout
    that has not run `cd ui && bun run build`), this registers nothing --
    today's behaviour for that shape of deployment is unchanged.
    """
    if not dist.is_dir():
        return

    index_html = dist / "index.html"

    async def _serve_index_html() -> FileResponse:
        return FileResponse(index_html)

    for path in CLIENT_ROUTES:
        app.add_api_route(
            path,
            _serve_index_html,
            methods=["GET", "HEAD"],
            include_in_schema=False,
            name=f"{SPA_ROUTE_PREFIX}{path}",
        )

    table_html = dist / "table.html"

    async def _serve_table() -> FileResponse:
        if not table_html.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(table_html, headers=TABLE_PAGE_HEADERS)

    async def _hide_table_file() -> None:
        raise HTTPException(status_code=404)

    app.add_api_route("/table", _serve_table, methods=["GET", "HEAD"], include_in_schema=False, name="spa:/table")
    app.add_api_route(
        "/table.html", _hide_table_file, methods=["GET", "HEAD"], include_in_schema=False, name="spa:/table.html"
    )

    manifest = dist / "manifest.webmanifest"

    async def _serve_manifest() -> FileResponse:
        if not manifest.is_file():
            raise HTTPException(status_code=404)
        return FileResponse(manifest, media_type="application/manifest+json")

    app.add_api_route(
        "/manifest.webmanifest", _serve_manifest, methods=["GET", "HEAD"],
        include_in_schema=False, name="spa:/manifest.webmanifest",
    )
    app.router.routes.append(_BundleMount(dist))
