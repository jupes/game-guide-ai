"""`require_session` guards the data endpoints.

Without a valid session cookie the guarded routes are 401; with one they are
not. /healthz and /metrics/ui stay open. The signing secret must be real or auth
fails closed, and the cookie is never the last word — the account is re-read per
request, so deletion and role changes take effect immediately.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.dependencies.models import Dependant
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import config
from service import app as appmod
from service.app import app, get_auth_store, get_service, require_session
from service.auth_store import InMemoryAuthStore
from service.media_objects import MediaSettings
from service.models import ChatMode, ChatResponse
from service.workbench_api import api_route_dependants

pytestmark = pytest.mark.real_auth


class _FakeService:
    def answer(self, prompt, mode="sage", conversation_id=None,
               attachment_context=None, attachment_label=None):
        return ChatResponse(answer="ok", sources=[], answerable=True,
                            mode=ChatMode(mode), conversation_id=conversation_id)


@pytest.fixture
def store(monkeypatch):
    # 1kg.8.1.2's media routes match nothing while the capability is off, which
    # it is by default; the matrix must see them live to test their guard.
    monkeypatch.setitem(appmod._state, "media_settings", MediaSettings(enabled=True, store="memory"))
    monkeypatch.setattr(config, "WORKBENCH_IMPORT_BY_URL", True)
    monkeypatch.setattr(config, "SESSION_SECRET", "test-secret-please-rotate-at-least-32-chars")
    monkeypatch.setattr(config, "SESSION_COOKIE_SECURE", False)
    s = InMemoryAuthStore()
    app.dependency_overrides[get_auth_store] = lambda: s
    app.dependency_overrides[get_service] = lambda: _FakeService()
    yield s
    app.dependency_overrides.clear()


def _authed_client(store) -> TestClient:
    token = store.create_invite(
        role="dm", expires_at=datetime.now(UTC) + timedelta(days=1),
    ).token
    client = TestClient(app)
    client.post("/auth/signup", json={"email": "a@example.com", "password": "password123", "invite": token})
    return client


# Every route behind `require_session`, as a matrix rather than a test each. This
# list IS the security contract: a guarded route missing from it is a route with
# no test that it is guarded, and attachment metadata alone carries filenames
# from other users' uploads. `test_every_session_guarded_route_is_in_the_matrix`
# checks the list against the real routing table so it cannot fall behind.
#: (method, route template as FastAPI knows it, concrete URL, JSON body or None)
Route = tuple[str, str, str, dict[str, object] | None]

PROTECTED_ROUTES: list[Route] = [
    ("POST", "/chat", "/chat", {"prompt": "What is a Basilisk?"}),
    ("GET", "/auth/me", "/auth/me", None),
    ("DELETE", "/conversations/{conversation_id}", "/conversations/abc", None),
    ("GET", "/conversations/{conversation_id}/messages",
     "/conversations/abc/messages", None),
    ("GET", "/conversations/{conversation_id}/timeline",
     "/conversations/abc/timeline", None),
    ("GET", "/conversations/{conversation_id}/attachments",
     "/conversations/abc/attachments", None),
    ("POST", "/conversations/{conversation_id}/attachments",
     "/conversations/abc/attachments",
     {"filename": "x.txt", "content_type": "text/plain", "data": "aGk="}),
    ("GET", "/conversations", "/conversations", None),
    ("POST", "/conversations", "/conversations", {"schema_version": 1, "started_mode": "sage"}),
    ("GET", "/conversations/{conversation_id}", "/conversations/abc", None),
    ("PATCH", "/conversations/{conversation_id}", "/conversations/abc", {"schema_version": 1, "archived": True}),
    ("GET", "/campaigns", "/campaigns", None),
    ("POST", "/campaigns", "/campaigns", {"schema_version": 1, "name": "Nocturne"}),
    ("GET", "/campaigns/{campaign_id}", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa", None),
    ("PATCH", "/campaigns/{campaign_id}", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa",
     {"schema_version": 1, "archived": True}),
    ("POST", "/campaigns/{campaign_id}/conclude", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/conclude", None),
    ("POST", "/campaigns/{campaign_id}/reopen", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/reopen", None),
    ("POST", "/campaigns/{campaign_id}/delete", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/delete",
     {"schema_version": 1, "password": "password123"}),
    ("GET", "/campaigns/{campaign_id}/participants", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/participants", None),
    ("POST", "/campaigns/{campaign_id}/participants", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/participants",
     {"schema_version": 1, "alias": "Rook"}),
    ("PATCH", "/campaigns/{campaign_id}/participants/{participant_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/participants/prt_aaaaaaaaaaaaaaaaaaaaaa",
     {"schema_version": 1, "alias": "Heron"}),
    ("POST", "/campaigns/{campaign_id}/participants/{participant_id}/offer",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/participants/prt_aaaaaaaaaaaaaaaaaaaaaa/offer",
     {"schema_version": 1, "email": "wren@example.com"}),
    ("POST", "/campaigns/{campaign_id}/participants/{participant_id}/confirm",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/participants/prt_aaaaaaaaaaaaaaaaaaaaaa/confirm", None),
    ("POST", "/campaigns/{campaign_id}/participants/{participant_id}/remove",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/participants/prt_aaaaaaaaaaaaaaaaaaaaaa/remove",
     {"schema_version": 1, "password": "password123"}),
    ("GET", "/seats", "/seats", None),
    ("GET", "/seats/offers", "/seats/offers", None),
    ("POST", "/seats/offers/{offer_id}/accept", "/seats/offers/sof_aaaaaaaaaaaaaaaaaaaaaa/accept", None),
    ("POST", "/seats/offers/{offer_id}/decline", "/seats/offers/sof_aaaaaaaaaaaaaaaaaaaaaa/decline",
     {"schema_version": 1, "block": False}),
    ("POST", "/campaigns/{campaign_id}/library", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/library",
     {"schema_version": 1, "campaign_id": "cmp_aaaaaaaaaaaaaaaaaaaaaa", "category": "npcs", "search": "",
      "sort": "recent", "archived": False}),
    ("POST", "/campaigns/{campaign_id}/documents", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents",
     {"schema_version": 1, "command_id": "cmd-guard-000000001", "campaign_id": "cmp_aaaaaaaaaaaaaaaaaaaaaa",
      "type": "npc", "type_version": 1, "data": {"name": "Mira"}}),
    ("POST", "/campaigns/{campaign_id}/conversations/{conversation_id}/timeline/{entry_id}/promote",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/conversations/cnv_aaaaaaaaaaaaaaaaaaaaaa"
     "/timeline/ent_aaaaaaaaaaaaaaaaaaaaaa/promote", {}),
    ("GET", "/campaigns/{campaign_id}/documents/{document_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa", None),
    ("PATCH", "/campaigns/{campaign_id}/documents/{document_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa",
     {"schema_version": 1, "type": "npc", "type_version": 1, "base_write_revision": 1,
      "fields": {"voice": "low"}}),
    ("GET", "/campaigns/{campaign_id}/documents/{document_id}/versions",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/versions", None),
    ("GET", "/campaigns/{campaign_id}/documents/{document_id}/versions/{number}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/versions/1", None),
    ("POST", "/campaigns/{campaign_id}/documents/{document_id}/restore",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/restore",
     {"schema_version": 1, "version_number": 1}),
    ("POST", "/campaigns/{campaign_id}/documents/{document_id}/bibliography",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/bibliography",
     {"schema_version": 1, "conversation_id": "cnv_aaaaaaaaaaaaaaaaaaaaaa",
      "entry_id": "ent_aaaaaaaaaaaaaaaaaaaaaa", "base_write_revision": 1}),
    ("POST", "/campaigns/{campaign_id}/documents/{document_id}/player-copy",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/player-copy",
     {"schema_version": 1, "source": {"kind": "current", "mask": ["voice"]}}),
    ("POST", "/campaigns/{campaign_id}/documents/{document_id}/seal",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/seal", None),
    ("POST", "/campaigns/{campaign_id}/documents/{document_id}/archive",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/archive", None),
    ("POST", "/campaigns/{campaign_id}/documents/{document_id}/unarchive",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/unarchive", None),
    ("GET", "/campaigns/{campaign_id}/document-edit-capability",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/document-edit-capability", None),
    ("POST", "/campaigns/{campaign_id}/documents/{document_id}/edits",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/edits",
     {"schema_version": 1, "invocation_id": "inv_guard_0000000001", "campaign_id": "cmp_aaaaaaaaaaaaaaaaaaaaaa",
      "conversation_id": "cnv_aaaaaaaaaaaaaaaaaaaaaa", "document_id": "doc_aaaaaaaaaaaaaaaaaaaaaa",
      "base_write_revision": 1, "scope": {"kind": "field", "field": "wants"},
      "instruction": {"kind": "text", "text": "Shorten it"}}),
    ("GET", "/campaigns/{campaign_id}/documents/{document_id}/edits/{invocation_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/edits/inv_guard_0000000001", None),
    ("POST", "/campaigns/{campaign_id}/documents/{document_id}/edits/{invocation_id}/cancel",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/edits/inv_guard_0000000001/cancel",
     None),
    ("POST", "/campaigns/{campaign_id}/documents/{document_id}/edits/{invocation_id}/retry",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/edits/inv_guard_0000000001/retry",
     {"schema_version": 1, "conversation_id": "cnv_aaaaaaaaaaaaaaaaaaaaaa", "attempt": 1}),
    ("POST", "/campaigns/{campaign_id}/documents/{document_id}/delete",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/delete",
     {"schema_version": 1, "password": "password123"}),
    # q156: the character-sheet link.
    ("POST", "/campaigns/{campaign_id}/documents/{document_id}/link/{participant_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/link/prt_aaaaaaaaaaaaaaaaaaaaaa",
     None),
    ("POST", "/campaigns/{campaign_id}/documents/{document_id}/unlink",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/unlink", None),
    ("GET", "/campaigns/{campaign_id}/documents/{document_id}/link",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/documents/doc_aaaaaaaaaaaaaaaaaaaaaa/link", None),
    # 1kg.8.1.2, live for this module only (the `store` fixture switches media on).
    ("POST", "/campaigns/{campaign_id}/assets", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/assets",
     {"schema_version": 1, "command_id": "cmd-guard-000000001", "campaign_id": "cmp_aaaaaaaaaaaaaaaaaaaaaa",
      "kind": "audio", "media_type": "audio/mpeg", "size_bytes": 10}),
    ("POST", "/campaigns/{campaign_id}/assets/attachment-intents",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/assets/attachment-intents",
     {"schema_version": 1, "command_id": "cmd-guard-000000001", "campaign_id": "cmp_aaaaaaaaaaaaaaaaaaaaaa",
      "kind": "audio", "media_type": "audio/mpeg", "size_bytes": 10}),
    ("POST", "/campaigns/{campaign_id}/assets/import-url",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/assets/import-url",
     {"schema_version": 1, "command_id": "cmd-guard-000000001", "campaign_id": "cmp_aaaaaaaaaaaaaaaaaaaaaa",
      "kind": "audio", "media_type": "audio/mpeg", "size_bytes": 10, "url": "https://media.invalid/sample"}),
    ("DELETE", "/campaigns/{campaign_id}/assets/{asset_id}/attachment-intent",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/assets/ast_aaaaaaaaaaaaaaaaaaaaaa/attachment-intent", None),
    ("PUT", "/campaigns/{campaign_id}/assets/{asset_id}/bytes",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/assets/ast_aaaaaaaaaaaaaaaaaaaaaa/bytes", None),
    # 1kg.8.1.3, live for this module only, like the two above.
    ("GET", "/campaigns/{campaign_id}/assets/{asset_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/assets/ast_aaaaaaaaaaaaaaaaaaaaaa", None),
    ("DELETE", "/campaigns/{campaign_id}/assets/{asset_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/assets/ast_aaaaaaaaaaaaaaaaaaaaaa", None),
    ("GET", "/campaigns/{campaign_id}/assets/upload-capability",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/assets/upload-capability", None),
    ("GET", "/campaigns/{campaign_id}/assets/{asset_id}/status",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/assets/ast_aaaaaaaaaaaaaaaaaaaaaa/status", None),
    ("POST", "/campaigns/{campaign_id}/assets/{asset_id}/attach",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/assets/ast_aaaaaaaaaaaaaaaaaaaaaa/attach",
     {"schema_version": 1, "conversation_id": "cnv_A", "use": "map"}),
    ("GET", "/campaigns/{campaign_id}/cues/capability",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/cues/capability", None),
    ("GET", "/campaigns/{campaign_id}/sessions/{session_id}/audio",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/sessions/ses_aaaaaaaaaaaaaaaaaaaaaa/audio", None),
    ("POST", "/campaigns/{campaign_id}/sessions/{session_id}/audio/play",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/sessions/ses_aaaaaaaaaaaaaaaaaaaaaa/audio/play",
     {"schema_version": 1, "command_id": "cmd_aaaaaaaaaaaaaaaa", "cue_id": "cue_aaaaaaaaaaaaaaaaaaaaaa",
      "audio_epoch": 0, "loop": False}),
    ("POST", "/campaigns/{campaign_id}/sessions/{session_id}/audio/stop",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/sessions/ses_aaaaaaaaaaaaaaaaaaaaaa/audio/stop",
     {"schema_version": 1, "command_id": "cmd_aaaaaaaaaaaaaaaa", "cue_id": None}),
    ("GET", "/campaigns/{campaign_id}/cues/{cue_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/cues/cue_aaaaaaaaaaaaaaaaaaaaaa", None),
    ("POST", "/campaigns/{campaign_id}/cues", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/cues",
     {"schema_version": 1, "campaign_id": "cmp_aaaaaaaaaaaaaaaaaaaaaa", "asset_id": "ast_aaaaaaaaaaaaaaaaaaaaaa",
      "command_id": "cmd-guard-000000001", "title": "Bell", "kind": "one_shot"}),
    ("POST", "/campaigns/{campaign_id}/cues/list", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/cues/list",
     {"schema_version": 1, "campaign_id": "cmp_aaaaaaaaaaaaaaaaaaaaaa", "archived": False, "search": "",
      "sort": "recent"}),
    ("PATCH", "/campaigns/{campaign_id}/cues/{cue_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/cues/cue_aaaaaaaaaaaaaaaaaaaaaa",
     {"schema_version": 1, "title": "Bell at dawn"}),
    ("POST", "/campaigns/{campaign_id}/cues/{cue_id}/archive",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/cues/cue_aaaaaaaaaaaaaaaaaaaaaa/archive", None),
    ("POST", "/campaigns/{campaign_id}/cues/{cue_id}/restore",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/cues/cue_aaaaaaaaaaaaaaaaaaaaaa/restore", None),
    ("POST", "/campaigns/{campaign_id}/cues/{cue_id}/delete",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/cues/cue_aaaaaaaaaaaaaaaaaaaaaa/delete",
     {"schema_version": 1, "password": "password123"}),
    ("POST", "/campaigns/{campaign_id}/cues/{cue_id}/attach",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/cues/cue_aaaaaaaaaaaaaaaaaaaaaa/attach",
     {"schema_version": 1, "conversation_id": "cnv_aaaaaaaaaaaaaaaaaaaaaa"}),
    # 1kg.2.3 PR-B (agent-forge-harness-1kg.2.10): the GM's table session.
    ("GET", "/campaigns/{campaign_id}/table-session", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/table-session", None),
    ("POST", "/campaigns/{campaign_id}/table-session", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/table-session",
     {"schema_version": 1, "command_id": "cmd_aaaaaaaaaaaaaaaa", "action": "start"}),
    ("DELETE", "/campaigns/{campaign_id}/table-session/screens/{screen_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/table-session/screens/tcr_aaaaaaaaaaaaaaaaaaaaaa", None),
    # 1kg.7.2 PR-1: the GM's reveal picture, Confirm and Stop.
    ("GET", "/campaigns/{campaign_id}/reveals", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/reveals", None),
    ("POST", "/campaigns/{campaign_id}/reveals", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/reveals",
     {"schema_version": 1, "command_id": "cmd_aaaaaaaaaaaaaaaa", "document_id": "doc_aaaaaaaaaaaaaaaaaaaaaa",
      "session_id": "ses_aaaaaaaaaaaaaaaaaaaaaa", "reveal_epoch": 0, "version": 1, "mask": ["name"],
      "audience": {"kind": "table"}}),
    ("POST", "/campaigns/{campaign_id}/reveals/stop", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/reveals/stop",
     {"schema_version": 1, "command_id": "cmd_aaaaaaaaaaaaaaaa", "scope": "all"}),
    # The screen mint calls `require_session` directly from its table principal
    # (a live screen grant decides without it, SEC-44), so the dependency walk
    # below cannot see it as guarded; it is listed so both halves run on it.
    ("POST", "/table/screen", "/table/screen", {"schema_version": 1, "campaign_id": "cmp_aaaaaaaaaaaaaaaaaaaaaa"}),
    # 1kg.7.2 PR-2: the table's snapshot read. It calls `require_session` through
    # the table principal too, so it is listed for the same reason.
    ("GET", "/table/snapshot", "/table/snapshot?campaign_id=cmp_aaaaaaaaaaaaaaaaaaaaaa", None),
    ("GET", "/table/identity", "/table/identity", None),
    ("POST", "/table/sign-out", "/table/sign-out", None),
    ("GET", "/table/assets/{handle}", "/table/assets/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", None),
    ("POST", "/table/presence", "/table/presence?campaign_id=cmp_aaaaaaaaaaaaaaaaaaaaaa", {}),
    ("GET", "/campaigns/{campaign_id}/sessions/{session_id}/audio/presence",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/sessions/ses_aaaaaaaaaaaaaaaaaaaaaa/audio/presence", None),
    ("POST", "/campaigns/{campaign_id}/sessions/{session_id}/audio/settings",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/sessions/ses_aaaaaaaaaaaaaaaaaaaaaa/audio/settings", {}),
    # 1kg.4.1 slice B: the GM's tool invocations.
    ("GET", "/campaigns/{campaign_id}/tool-availability",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/tool-availability", None),
    ("POST", "/campaigns/{campaign_id}/tool-invocations", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/tool-invocations",
     {"schema_version": 1, "invocation_id": "inv_guard_0000000001", "tool_id": "npc", "brief": "a smith",
      "campaign_id": "cmp_aaaaaaaaaaaaaaaaaaaaaa", "conversation_id": "cnv_aaaaaaaaaaaaaaaaaaaaaa"}),
    ("GET", "/campaigns/{campaign_id}/tool-invocations/{invocation_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/tool-invocations/inv_guard_0000000001", None),
    ("POST", "/campaigns/{campaign_id}/tool-invocations/{invocation_id}/cancel",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/tool-invocations/inv_guard_0000000001/cancel", None),
    # btb PR-2: the GM's named groups.
    ("GET", "/campaigns/{campaign_id}/groups", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/groups", None),
    ("POST", "/campaigns/{campaign_id}/groups", "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/groups",
     {"schema_version": 1, "command_id": "guard_command_0001", "name": "Scouts"}),
    ("PATCH", "/campaigns/{campaign_id}/groups/{group_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/groups/grp_aaaaaaaaaaaaaaaaaaaaaa",
     {"schema_version": 1, "name": "Wardens"}),
    ("POST", "/campaigns/{campaign_id}/groups/{group_id}/remove",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/groups/grp_aaaaaaaaaaaaaaaaaaaaaa/remove", None),
    ("POST", "/campaigns/{campaign_id}/groups/{group_id}/members/{participant_id}",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/groups/grp_aaaaaaaaaaaaaaaaaaaaaa/members/prt_aaaaaaaaaaaaaaaaaaaaaa",
     None),
    ("POST", "/campaigns/{campaign_id}/groups/{group_id}/members/{participant_id}/remove",
     "/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/groups/grp_aaaaaaaaaaaaaaaaaaaaaa/members/prt_aaaaaaaaaaaaaaaaaaaaaa/remove",
     None),
]

if config.TABLE_STREAMS_ENABLED:
    for resource in ("snapshot", "stream"):
        PROTECTED_ROUTES.append((
            "GET", f"/campaigns/{{campaign_id}}/{resource}", f"/campaigns/cmp_aaaaaaaaaaaaaaaaaaaaaa/{resource}", None,
        ))


#: Deliberately unguarded, and asserted so that a blanket "guard everything"
#: change has to be a conscious decision: /healthz is what the platform probes
#: (a 401 there takes the service down), /metrics/ui is the pre-auth beacon.
OPEN_ROUTES: list[tuple[str, str, dict[str, object] | None]] = [
    ("GET", "/healthz", None),
    ("GET", "/health/ready", None),
    ("POST", "/metrics/ui", {"points": []}),
    # Leave (SEC-49): a browser stops being a table screen. It never reads the
    # account session and never signs an account out, so it is never a 401 —
    # with no cookie at all it is a 204 that changes nothing.
    ("POST", "/table/leave", {"schema_version": 1}),
]


def _request(client: TestClient, method: str, path: str, body):
    return client.request(method, path, json=body) if body is not None \
        else client.request(method, path)


@pytest.mark.parametrize(("method", "template", "path", "body"), PROTECTED_ROUTES)
def test_protected_route_without_session_is_401(store, method, template, path, body):
    r = _request(TestClient(app), method, path, body)
    assert r.status_code == 401, f"{method} {template} answered {r.status_code} with no session"


@pytest.mark.parametrize(("method", "template", "path", "body"), PROTECTED_ROUTES)
def test_protected_route_with_session_is_not_401(store, method, template, path, body):
    """The other half of the matrix. Without it a route could 'pass' the guard
    test by being broken — 401 for everyone, signed in or not — and the suite
    would report the security property as intact."""
    r = _request(_authed_client(store), method, path, body)
    assert r.status_code != 401, f"{method} {template} rejected a VALID session"


@pytest.mark.parametrize(("method", "path", "body"), OPEN_ROUTES)
def test_open_route_stays_open(store, method, path, body):
    assert _request(TestClient(app), method, path, body).status_code != 401


def _depends_on(dependant: Dependant, target: object) -> bool:
    """Whether `target` is anywhere in the dependency tree: directly, or through
    a wrapper such as `workbench_api.gm_session`'s, where it is a sub-dependency."""
    return any(d.call is target or _depends_on(d, target) for d in dependant.dependencies)


def _session_guarded_routes(rows: list[tuple[str, APIRoute, Dependant]]) -> list[tuple[str, str]]:
    """(method, effective path) of every route in `rows` behind `require_session`,
    judged on the EFFECTIVE dependant, which holds include-time dependencies too."""
    return [
        (method, path)
        for path, route, dependant in rows
        if _depends_on(dependant, require_session)
        for method in (route.methods or set()) - {"HEAD", "OPTIONS"}
    ]


def test_every_session_guarded_route_is_in_the_matrix(store):
    """The matrix cannot silently fall behind the app.

    Walk the real routing table for anything depending on `require_session` and
    require it to be listed above. A new guarded endpoint that nobody adds here
    would otherwise ship with no test that it is guarded at all.

    The walk goes through `workbench_api.api_route_dependants()`, not
    `app.routes`, for three reasons (agent-forge-harness-oe6). A router-mounted
    route is not in `app.routes` at all: `include_router` appends one private
    object there. A Workbench route reaches `require_session` through
    `gm_session`'s wrapper, so it is a SUB-dependency; a check of the direct
    dependencies alone would pass over it. And a guard passed to
    `include_router(..., dependencies=...)` is on the route's effective
    dependant only, never on the route object's own. Each way, the old walk
    found nothing and passed.
    """
    listed = {(method, template) for method, template, _, _ in PROTECTED_ROUTES}
    rows = api_route_dependants(app)
    assert rows, "api_route_dependants() is empty; this walk would pass over nothing"
    guarded = _session_guarded_routes(rows)
    assert guarded, "found no route behind require_session; the walk is not seeing the app"
    for method, path in guarded:
        assert (method, path) in listed, (
            f"{method} {path} is behind require_session but is missing "
            f"from PROTECTED_ROUTES — add it, so the guard is actually tested"
        )


def test_chat_with_session_is_200(store):
    r = _authed_client(store).post("/chat", json={"prompt": "What is a Basilisk?"})
    assert r.status_code == 200
    assert r.json()["answerable"] is True


# ── A weak/known signing secret must disable auth, not sign with it ──────────


@pytest.mark.parametrize(
    "secret",
    [
        "",                                   # unset
        "   ",                                # whitespace-only
        " " * 40,                             # long enough to pass a naive length check
        "\t\n  \t",                           # other whitespace
        "replace-me-with-a-random-string",    # the shipped .env.example placeholder
        "CHANGEME",                           # case-insensitive placeholder
        "  replace-me-with-a-random-string ", # placeholder with padding
        "short-secret",                       # brute-forceable
        "  short  ",                          # short once trimmed
    ],
)
def test_placeholder_or_weak_secret_disables_auth(store, monkeypatch, secret):
    """A secret that ships in a template is public by definition — signing with
    it would let anyone forge a session (including a DM one). Fail closed."""
    monkeypatch.setattr(config, "SESSION_SECRET", secret)
    r = TestClient(app).post(
        "/auth/login", json={"email": "a@example.com", "password": "password123"},
    )
    assert r.status_code == 503, f"expected auth disabled for secret {secret!r}"


# ── The cookie is not the last word ──────────────────────────────────────────


def test_deleted_account_cannot_keep_using_its_cookie(store):
    """The session cookie stays cryptographically valid for days, so the account
    is re-read per request: deleting it must revoke access immediately."""
    client = _authed_client(store)
    assert client.post("/chat", json={"prompt": "hi"}).status_code == 200

    store._users.clear()  # noqa: SLF001 - simulate the account being removed
    assert client.post("/chat", json={"prompt": "hi"}).status_code == 401


def test_role_change_takes_effect_without_re_login(store):
    """A demoted DM must lose GM access at once — authorization uses the CURRENT
    stored role, not the one baked into the cookie at login."""
    client = _authed_client(store)  # signs up as dm
    assert client.post("/chat", json={"prompt": "x", "mode": "gm"}).status_code == 200

    store._users[0].role = "player"  # noqa: SLF001 - admin demotes them
    assert client.post("/chat", json={"prompt": "x", "mode": "gm"}).status_code == 403
    # ...but non-GM channels still work.
    assert client.post("/chat", json={"prompt": "x", "mode": "sage"}).status_code == 200
