"""`scripts/verify_deploy.py` — proving a deploy landed (x5bz.1.7).

The script exists because `gcloud run deploy` exiting 0 does not mean the code you
built is the code serving. These tests are offline: the evaluation is pure over two
parsed payloads, so every failure mode is reachable from a fixture without a Cloud
Run project.

The fixtures matter as much as the assertions. A `services describe` payload cannot
carry a serving revision's image — that lives on the revision — so the pair here is
(service, revision), and a test that tried to express "right revision, wrong image"
from the service payload alone would be describing a state Cloud Run cannot produce.

Run from repo root:
    uv run --with pytest python -m pytest tests/test_verify_deploy.py -q
"""

from __future__ import annotations

import base64
import importlib.util
import json
import subprocess
import threading
from email.message import Message
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

MODULE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "verify_deploy.py"


def _load():
    spec = importlib.util.spec_from_file_location("verify_deploy", MODULE_PATH)
    assert spec and spec.loader, f"cannot load {MODULE_PATH}"
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


V = _load()

IMAGE = "us-central1-docker.pkg.dev/p/r/game-guide-ai:d9ce257abc"
OLD_IMAGE = "us-central1-docker.pkg.dev/p/r/game-guide-ai:610cfcadef"


def service(
    *, created: str = "svc-00002-prj", ready: str = "svc-00002-prj",
    traffic: list[dict[str, Any]] | None = None,
    generation: int = 2, observed: int | None = None,
) -> dict[str, Any]:
    return {
        "metadata": {"generation": generation},
        "status": {
            "observedGeneration": generation if observed is None else observed,
            "latestCreatedRevisionName": created,
            "latestReadyRevisionName": ready,
            "traffic": (
                [{"revisionName": ready, "percent": 100}] if traffic is None else traffic
            ),
        },
    }


def revision(image: str = IMAGE) -> dict[str, Any]:
    return {"spec": {"containers": [{"image": image}]}}


# ── The one state that should pass ───────────────────────────────────────────


def test_the_expected_image_serving_all_traffic_verifies_clean() -> None:
    assert V.evaluate(service(), revision(), IMAGE) == []


# ── The failure this script was written for ──────────────────────────────────


def test_a_revision_that_never_became_ready_is_caught() -> None:
    """2026-08-09, in fixture form: a new revision is created, fails to start, and
    Cloud Run keeps the previous one serving while `gcloud run deploy` exits 0."""
    stale = service(created="svc-00003-xyz", ready="svc-00002-prj")
    failures = V.evaluate(stale, revision(OLD_IMAGE), IMAGE)

    assert failures, "a revision that never became ready must not verify"
    assert any("never became ready" in f for f in failures)
    assert any("svc-00003-xyz" in f and "svc-00002-prj" in f for f in failures), (
        "the message must name both revisions — which was built and which serves"
    )


def test_the_right_revision_running_the_wrong_image_is_caught() -> None:
    """The silent no-op: everything about the service payload looks correct — the
    latest revision is ready and holds all traffic — and it is running yesterday's
    image. Only the revision payload can see this, which is why there are two."""
    failures = V.evaluate(service(), revision(OLD_IMAGE), IMAGE)

    assert any(OLD_IMAGE in f and IMAGE in f for f in failures), (
        "the message must show what is serving AND what was expected"
    )


def test_split_traffic_does_not_count_as_deployed() -> None:
    """Mid-rollout, no revision is *the* deployed one. Answering with the majority
    would let a half-finished rollout report success."""
    split = service(traffic=[
        {"revisionName": "svc-00002-prj", "percent": 90},
        {"revisionName": "svc-00001-fcx", "percent": 10},
    ])
    assert any("100%" in f or "split" in f for f in V.evaluate(split, revision(), IMAGE))


def test_traffic_pinned_to_an_older_revision_is_caught() -> None:
    """A deliberate rollback leaves the newest revision ready but not serving."""
    pinned = service(traffic=[{"revisionName": "svc-00001-fcx", "percent": 100}])
    assert any("svc-00001-fcx" in f for f in V.evaluate(pinned, revision(), IMAGE))


# ── Fail closed, never vacuously ─────────────────────────────────────────────


def test_a_stale_status_is_refused_rather_than_believed() -> None:
    """Well-formed but read back before the controller reconciled: it describes the
    PREVIOUS rollout. Every other field would agree with itself and be wrong."""
    lagging = service(generation=3, observed=2)
    assert any("stale" in f for f in V.evaluate(lagging, revision(), IMAGE))


def test_an_empty_payload_fails_instead_of_passing() -> None:
    """What a failed or unauthenticated gcloud call produces. The dangerous outcome
    is not an error — it is reporting success because nothing contradicted us."""
    failures = V.evaluate({}, {}, IMAGE)
    assert len(failures) >= 3, f"an empty payload must fail loudly, got {failures}"


def test_a_payload_missing_the_container_image_fails() -> None:
    assert any("image" in f for f in V.evaluate(service(), {"spec": {}}, IMAGE))


# ── serving_revision, directly ───────────────────────────────────────────────


def test_serving_revision_finds_the_sole_full_traffic_target() -> None:
    assert V.serving_revision(service()) == "svc-00002-prj"


def test_serving_revision_is_none_when_nothing_holds_all_traffic() -> None:
    split = service(traffic=[
        {"revisionName": "a", "percent": 50}, {"revisionName": "b", "percent": 50},
    ])
    assert V.serving_revision(split) is None
    assert V.serving_revision({}) is None


# ── Exit codes: CI reads these, not the prose ────────────────────────────────


def test_main_refuses_a_wrong_argument_count() -> None:
    assert V.main(["verify_deploy.py"]) == 2


def test_evaluate_reports_every_failure_not_just_the_first() -> None:
    """During an incident, one-at-a-time diagnostics cost a round trip each."""
    broken = service(created="new", ready="old", generation=3, observed=2)
    assert len(V.evaluate(broken, revision(OLD_IMAGE), IMAGE)) >= 3


# ── Tag vs digest: the false alarm that failed the first real merge ──────────
# `docker push` sends a TAG. Cloud Run RESOLVES it to a digest when it creates
# the revision, so the revision reports repo/name@sha256:... A tag-to-tag
# comparison can never match, and on run 32309272588 it reported DEPLOY NOT
# VERIFIED for a deploy that had actually succeeded — revision ready, serving
# 100%, only this condition failing.

DIGEST = "us-central1-docker.pkg.dev/p/r/game-guide-ai@sha256:c2988387b4ffb6b6"


def test_a_revision_reporting_the_resolved_digest_verifies_clean() -> None:
    """The real-world shape. Without this the tool cries wolf on every deploy —
    which is worse than useless: it trains people to ignore the one check that
    would tell them a deploy silently did not land."""
    assert V.evaluate(service(), revision(DIGEST), IMAGE, DIGEST) == []


def test_the_tag_still_verifies_when_that_is_what_is_reported() -> None:
    assert V.evaluate(service(), revision(IMAGE), IMAGE, DIGEST) == []


def test_a_genuine_mismatch_still_fails_with_a_digest_supplied() -> None:
    """Accepting two spellings must not become accepting anything."""
    other = "us-central1-docker.pkg.dev/p/r/game-guide-ai@sha256:0000000000000000"
    failures = V.evaluate(service(), revision(other), IMAGE, DIGEST)

    assert failures, "a different image must still fail"
    assert any(other in f and DIGEST in f for f in failures), (
        "the message must show both the serving image and what was expected, "
        "so a reader can tell a real mismatch from a spelling difference"
    )


def test_an_unresolved_digest_falls_back_to_the_tag() -> None:
    """docker inspect can come back empty; the check must degrade to the tag
    rather than start passing everything."""
    assert V.evaluate(service(), revision(IMAGE), IMAGE, "") == []
    assert V.evaluate(service(), revision(DIGEST), IMAGE, "") != []


URL = "https://game-guide-ai-abc-uc.a.run.app"
CLIENT = "123-example.apps.googleusercontent.com"
REVISION = "svc-00002-prj"


def fixture_token(audience: str) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"aud": audience}).encode()).decode().rstrip("=")
    return f"e30.{payload}.fixture"


PROBE_TOKENS = [(URL, fixture_token(URL)), ("https://realmtavern.com", fixture_token(CLIENT))]


@pytest.mark.parametrize(("route", "client", "expected"), [
    ("", "", 0), ("run", "", 0), ("dual", CLIENT, 0), ("apex", CLIENT, 0),
    ("unsupported", CLIENT, 1), ("dual", "", 1), ("apex", URL, 1), ("dual", CLIENT + ".invalid", 1),
])
def test_release_probe_configuration(monkeypatch, route, client, expected):
    monkeypatch.setenv("DEPLOY_PROBE_ROUTE", route)
    monkeypatch.setenv("DEPLOY_IAP_CLIENT_ID", client)
    assert V.main(["verify", "--check-probe-config"]) == expected


@pytest.mark.parametrize("route", ["run", "dual"])
def test_ci_passes_the_verified_origin_to_the_token_step(monkeypatch, tmp_path, route) -> None:
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("DEPLOY_PROBE_ROUTE", route)
    description = service()
    description["status"]["url"] = URL
    monkeypatch.setattr(V, "_gcloud_json", lambda *args: description if "services" in args else revision())
    assert V.main(["verify", "svc", "region", "project", IMAGE]) == 0
    expected = [f"service_url={URL}"]
    if route == "dual":
        expected.append(f"expected_revision={REVISION}")
    assert output.read_text().splitlines() == expected


@pytest.mark.parametrize(("route", "expected"), [("run", 1), ("dual", 1), ("apex", 0)])
def test_only_direct_probes_require_the_revision_to_export_a_service_url(monkeypatch, tmp_path, route, expected):
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("DEPLOY_PROBE_ROUTE", route)
    description = service()
    description["metadata"]["annotations"] = {
        "run.googleapis.com/ingress": "internal-and-cloud-load-balancing",
        "run.googleapis.com/ingress-status": "internal-and-cloud-load-balancing",
    }
    monkeypatch.setattr(V, "_gcloud_json", lambda *args: description if "services" in args else revision())
    assert V.main(["verify", "svc", "region", "project", IMAGE]) == expected
    if route == "apex":
        assert output.read_text().splitlines() == [f"expected_revision={REVISION}"]
    else:
        assert not output.exists()


@pytest.mark.parametrize("requested,active", [
    (None, None), ("all", "all"), ("internal", "internal"),
    ("internal-and-cloud-load-balancing", None), ("internal-and-cloud-load-balancing", "all"),
    ("all", "internal-and-cloud-load-balancing"),
])
def test_apex_requires_confirmed_ingress_before_exporting_a_revision(monkeypatch, tmp_path, requested, active):
    description = service()
    description["metadata"]["annotations"] = {
        key: value for key, value in (
            ("run.googleapis.com/ingress", requested), ("run.googleapis.com/ingress-status", active),
        ) if value is not None
    }
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("DEPLOY_PROBE_ROUTE", "apex")
    monkeypatch.setattr(V, "_gcloud_json", lambda *args: description if "services" in args else revision())
    assert V.main(["verify", "svc", "region", "project", IMAGE]) == 1
    assert not output.exists()


@pytest.mark.parametrize(("code", "body", "healthy"), [
    (200, {"ready": True, "migrations": "current"}, True),
    (200, {"ready": True, "migrations": "failed"}, False),
    (200, {"ready": True, "migrations": "unavailable"}, False),
    (200, {"ready": False, "migrations": "current"}, False),
    (200, {"ready": 1, "migrations": "current"}, False),
    (200, {}, False),
    (200, [], False),
    (200, b"invalid", False),
    (302, {"ready": True, "migrations": "current"}, False),
    (503, {"ready": True, "migrations": "current"}, False),
])
def test_health_requires_both_fields_and_http_success(monkeypatch, code, body, healthy) -> None:
    def curl(args, *, input, **kwargs):
        assert args[:2] == ["curl", "--disable"]
        assert not {"-L", "--location", "--location-trusted"}.intersection(args)
        assert args[args.index("--max-redirs") + 1] == "0"
        assert args[-1] == URL + "/health/ready"
        assert input == b"Authorization: Bearer fixture-token\n"
        assert all("fixture-token" not in arg for arg in args)
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        return subprocess.CompletedProcess(args, 0, data + f"\n{code}".encode())

    monkeypatch.setattr(V.subprocess, "run", curl)
    assert V._probe_health(URL, "fixture-token", 10)[0] is healthy


@pytest.mark.parametrize(("revision_field", "healthy"), [
    ({"revision": REVISION}, True), ({"revision": "svc-00001-old"}, False),
    ({"revision": "wrong-backend-00002-prj"}, False), ({}, False),
])
def test_healthy_apex_must_serve_the_verified_revision(monkeypatch, revision_field, healthy):
    body = json.dumps({"ready": True, "migrations": "current", **revision_field}).encode()
    response = subprocess.CompletedProcess(["curl"], 0, body + b"\n200")
    monkeypatch.setattr(V.subprocess, "run", lambda *args, **kwargs: response)
    assert V._probe_health(V.IAP_ORIGIN, "fixture-token", 10, REVISION)[0] is healthy


@pytest.mark.parametrize(("route", "report", "passed"), [
    ("apex", {"hops": 1, "selected": True}, True),
    ("apex", {"hops": 2, "selected": True}, True),
    ("apex", {"hops": 2, "selected": False}, False),
    ("apex", {"hops": True, "selected": True}, False),
    ("apex", {"hops": 3, "selected": True}, False),
    ("apex", {"hops": 1, "selected": "secret"}, False),
    ("apex", None, False), ("dual", None, True),
    ("dual", {"hops": 2, "selected": False}, True),
])
def test_domain_proxy_measurement_is_required_at_cutover(monkeypatch, capsys, route, report, passed):
    def curl(args, *, input, **kwargs):
        assert input == b"Authorization: Bearer secret\nX-Forwarded-For: 192.0.2.81, 198.51.100.82\n"
        data = {"ready": True, "migrations": "current", "revision": REVISION, "proxy_probe": report}
        return subprocess.CompletedProcess(args, 0, json.dumps(data).encode() + b"\n200")
    monkeypatch.setenv("DEPLOY_PROBE_ROUTE", route)
    monkeypatch.setattr(V.subprocess, "run", curl)
    assert V._probe_health(V.IAP_ORIGIN, "secret", 10, REVISION)[0] is passed
    assert "secret" not in capsys.readouterr().out


@pytest.mark.parametrize(("status", "marker", "expected"), [
    (403, True, 0), (403, False, 1), (200, True, 1), (302, True, 1), (401, True, 1),
    (OSError, False, 1), (V.http.client.HTTPException, False, 1),
])
def test_machine_access_requires_an_iap_denial(monkeypatch, capsys, status, marker, expected):
    class Frontend:
        def __init__(self, host, timeout):
            assert host == "realmtavern.com"

        def request(self, method, path, headers):
            assert method == "GET" and path == "/auth/google/available"
            assert headers["Authorization"] == "Bearer secret"

        def getresponse(self):
            if isinstance(status, type):
                raise status("secret")
            self.status = status
            self.headers = {"X-Goog-IAP-Generated-Response": "true"} if marker else {}
            return self

        def close(self):
            pass

    monkeypatch.setattr(V.http.client, "HTTPSConnection", Frontend)
    assert V.verify_release_scope("secret") == expected
    stdout, stderr = capsys.readouterr()
    assert "secret" not in stdout + stderr


@pytest.mark.parametrize(("replies", "expected", "elapsed"), [
    ([(False, "ready=False"), (True, "ready=True")], 0, 5),
    ([(False, "migrations=unavailable"), (False, "migrations=failed")], 1, 8),
    ([(False, "HTTP 403")], 1, 0),
])
@pytest.mark.parametrize(("url", "token"), PROBE_TOKENS)
def test_health_cli_waits_within_the_cold_start_budget(monkeypatch, replies, expected, elapsed, url, token) -> None:
    now = 0.0
    results = iter(replies)

    def sleep(seconds):
        nonlocal now
        now += seconds

    def probe(probe_url, probe_token, timeout, expected_revision):
        assert (probe_url, probe_token) == (url, token)
        assert expected_revision == (REVISION if url == V.IAP_ORIGIN else None)
        assert 0 < timeout <= 8 - now
        return next(results)

    monkeypatch.setenv("DEPLOY_IAP_CLIENT_ID", CLIENT)
    monkeypatch.setenv("EXPECTED_REVISION", REVISION)
    monkeypatch.setenv("CLOUD_RUN_ID_TOKEN", fixture_token(URL))
    monkeypatch.setenv("IAP_ID_TOKEN", fixture_token(CLIENT))
    monkeypatch.setattr(V, "HEALTH_WAIT_SECONDS", 8)
    monkeypatch.setattr(V.time, "monotonic", lambda: now)
    monkeypatch.setattr(V.time, "sleep", sleep)
    monkeypatch.setattr(V, "_probe_health", probe)
    assert V.main(["verify", "--health", url]) == expected
    assert now == elapsed


@pytest.mark.parametrize(("url", "token"), [
    ("https://example.org", "fixture"),
    ("https://svc.run.app@example.org", "fixture"),
    ("http://svc.run.app", "fixture"),
    ("https://realmtavern.com.other.example", "fixture"),
    ("https://realmtavern.com/", "fixture"),
    ("https://realmtavern.com@other.example", "fixture"),
    (URL, ""),
])
def test_invalid_probe_configuration_stops_before_http(monkeypatch, url, token) -> None:
    monkeypatch.setenv("CLOUD_RUN_ID_TOKEN", fixture_token(url) if token else "")
    monkeypatch.setenv("DEPLOY_IAP_CLIENT_ID", CLIENT)
    monkeypatch.setenv("IAP_ID_TOKEN", fixture_token(CLIENT))
    monkeypatch.setattr(V, "_probe_health", lambda *args: pytest.fail("unexpected request"))
    monkeypatch.setattr(V.http.client, "HTTPSConnection", lambda *a, **kw: pytest.fail("unexpected request"))
    assert V.main(["verify", "--health", url]) == 1
    assert V.main(["verify", "--document-policy", url]) == 1


@pytest.mark.parametrize(("path", "code", "mime", "policies", "marker", "expected"), [
    ("/table", 200, "text/html; charset=utf-8", [V.DOCUMENT_POLICY], "player-table", 0),
    ("/", 200, "text/html", [], "root", 1),
    ("/workspace", 200, "text/html", [], "root", 1),
    ("/table", 200, "text/html", [], "player-table", 1),
    ("/table", 200, "text/html", [V.DOCUMENT_POLICY, V.DOCUMENT_POLICY], "player-table", 1),
    ("/table", 200, "text/html", ["camera=(), microphone=(self), geolocation=(), payment=()"], "player-table", 1),
    ("/table", 200, "text/html", [V.DOCUMENT_POLICY], "root", 1),
    ("/table", 200, "application/json", [V.DOCUMENT_POLICY], "player-table", 1),
    ("/table", 302, "text/html", [V.DOCUMENT_POLICY], "player-table", 1),
    ("/table", 403, "text/html", [V.DOCUMENT_POLICY], "player-table", 1),
])
@pytest.mark.parametrize(("url", "token"), PROBE_TOKENS)
def test_deployed_document_policy(
    monkeypatch, capsys, path, code, mime, policies, marker, expected, url, token,
) -> None:
    requests = []

    class DocumentHandler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.path, self.headers.get("Authorization")))
            target = self.path == path
            self.send_response(code if target else 200)
            self.send_header("Content-Type", mime if target else "text/html")
            if target and code == 302:
                self.send_header("Location", "/unexpected")
            for value in policies if target else [V.DOCUMENT_POLICY]:
                self.send_header("Permissions-Policy", value)
            self.end_headers()
            element = marker if target else "root"
            self.wfile.write(f'<main id="{element}"></main>'.encode())

        def log_message(self, *_args):
            pass

    with HTTPServer(("127.0.0.1", 0), DocumentHandler) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        thread.start()

        def connect(host, timeout):
            assert host == url.removeprefix("https://")
            return HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)

        monkeypatch.setattr(V.http.client, "HTTPSConnection", connect)
        monkeypatch.setenv("DEPLOY_IAP_CLIENT_ID", CLIENT)
        monkeypatch.setenv("CLOUD_RUN_ID_TOKEN", fixture_token(URL))
        monkeypatch.setenv("IAP_ID_TOKEN", fixture_token(CLIENT))
        try:
            assert V.main(["verify", "--document-policy", url]) == expected
        finally:
            server.shutdown()
            thread.join()
    routes = ["/", "/workspace", "/table"]
    visited = routes[:routes.index(path) + 1] if expected else routes
    assert requests == [(route, f"Bearer {token}") for route in visited]
    output = capsys.readouterr()
    assert token not in output.out + output.err
    if expected:
        assert f"on {path} (" in output.err


@pytest.mark.parametrize(("index", "status", "locations"), [
    (None, 0, []),
    (0, 302, ["https://realmtavern.com/"]),
    (0, 303, ["/"]), (0, 303, ["https://example.org/"]),
    (1, 303, ["https://realmtavern.com/?probe=ci"]),
    (1, 303, ["https://realmtavern.com/", "https://example.org/"]),
    (2, 200, []), (2, 503, []), (2, 401, []),  # an ordinary application's 401
    (3, 0, []), (4, 0, []), (5, 0, []),  # stop at each failing authenticated check
])
def test_iap_checks_url_map_and_anonymous_access_before_bearer_probes(monkeypatch, index, status, locations):
    calls = []
    paths = ["/internal?probe=ci", "/internal/ci-probe?probe=ci", "/health/ready"]

    class Frontend:
        def __init__(self, host, timeout):
            assert host == "realmtavern.com" and 0 < timeout <= 10

        def request(self, method, path, headers):
            assert method == "GET" and path == paths[len(calls)]
            assert headers == ({"X-Requested-With": "XMLHttpRequest"} if path == "/health/ready" else {})
            calls.append(path)

        def getresponse(self):
            self.headers = Message()
            i = len(calls) - 1
            self.status = status if i == index else (401 if i == 2 else 303)
            if i == 2 and i != index:
                self.headers["X-Goog-IAP-Generated-Response"] = "true"
            for loc in locations if i == index else ([] if i == 2 else ["https://realmtavern.com/"]):
                self.headers["Location"] = loc
            return self

        def close(self):
            pass

    monkeypatch.setenv("DEPLOY_IAP_CLIENT_ID", CLIENT)
    monkeypatch.setenv("IAP_ID_TOKEN", fixture_token(CLIENT))
    monkeypatch.setattr(V.http.client, "HTTPSConnection", Frontend)
    monkeypatch.setattr(V, "verify_health", lambda origin: calls.append(("health", origin)) or int(index == 3))
    monkeypatch.setattr(V, "verify_document_policy", lambda origin: calls.append(("docs", origin)) or int(index == 4))
    monkeypatch.setattr(V, "verify_release_scope", lambda token: calls.append("denial") or int(index == 5))
    assert V.main(["verify", "--iap"]) == int(index is not None)
    order = [*paths, ("health", "https://realmtavern.com"), ("docs", "https://realmtavern.com"), "denial"]
    assert calls == (order if index is None else order[:index + 1])


def test_each_route_requires_its_own_token(monkeypatch):
    monkeypatch.setattr(V.http.client, "HTTPSConnection", lambda *a, **kw: pytest.fail("unexpected request"))
    monkeypatch.setattr(V, "_probe_health", lambda *a: pytest.fail("unexpected request"))
    monkeypatch.setenv("DEPLOY_IAP_CLIENT_ID", CLIENT)
    monkeypatch.delenv("IAP_ID_TOKEN", raising=False)
    monkeypatch.setenv("CLOUD_RUN_ID_TOKEN", fixture_token(URL))
    assert V.main(["verify", "--iap"]) == 1
    assert V.main(["verify", "--iap", URL]) == 2
    monkeypatch.setenv("IAP_ID_TOKEN", fixture_token(CLIENT))
    monkeypatch.delenv("CLOUD_RUN_ID_TOKEN")
    assert V.main(["verify", "--health", URL]) == 1
    assert V.main(["verify", "--document-policy", URL]) == 1
    monkeypatch.setenv("IAP_ID_TOKEN", fixture_token(URL))
    monkeypatch.setenv("CLOUD_RUN_ID_TOKEN", fixture_token(CLIENT))
    assert V.main(["verify", "--iap"]) == 1
    assert V.main(["verify", "--health", URL]) == 1


def test_apex_without_a_verified_revision_sends_no_bearer_request(monkeypatch):
    monkeypatch.setattr(V, "_probe_health", lambda *a: pytest.fail("unexpected request"))
    monkeypatch.setenv("DEPLOY_IAP_CLIENT_ID", CLIENT)
    monkeypatch.setenv("IAP_ID_TOKEN", fixture_token(CLIENT))
    monkeypatch.delenv("EXPECTED_REVISION", raising=False)
    assert V.main(["verify", "--health", V.IAP_ORIGIN]) == 1
