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

import importlib.util
import json
import subprocess
import threading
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


def test_ci_passes_the_verified_origin_to_the_token_step(monkeypatch, tmp_path) -> None:
    output = tmp_path / "github-output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    description = service()
    description["status"]["url"] = URL
    monkeypatch.setattr(V, "_gcloud_json", lambda *args: description if "services" in args else revision())
    assert V.main(["verify", "svc", "region", "project", IMAGE]) == 0
    assert output.read_text().strip() == f"service_url={URL}"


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
        assert args[-1] == URL + "/health/ready"
        assert input == b"Authorization: Bearer fixture-token\n"
        assert all("fixture-token" not in arg for arg in args)
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        return subprocess.CompletedProcess(args, 0, data + f"\n{code}".encode())

    monkeypatch.setattr(V.subprocess, "run", curl)
    assert V._probe_health(URL, "fixture-token", 10)[0] is healthy


@pytest.mark.parametrize(("replies", "expected", "elapsed"), [
    ([(False, "ready=False"), (True, "ready=True")], 0, 5),
    ([(False, "migrations=unavailable"), (False, "migrations=failed")], 1, 8),
    ([(False, "HTTP 403")], 1, 0),
])
def test_health_cli_waits_within_the_cold_start_budget(monkeypatch, replies, expected, elapsed) -> None:
    now = 0.0
    results = iter(replies)

    def sleep(seconds):
        nonlocal now
        now += seconds

    def probe(url, token, timeout):
        assert (url, token) == (URL, "fixture")
        assert 0 < timeout <= 8 - now
        return next(results)

    monkeypatch.setenv("CLOUD_RUN_ID_TOKEN", "fixture")
    monkeypatch.setattr(V, "HEALTH_WAIT_SECONDS", 8)
    monkeypatch.setattr(V.time, "monotonic", lambda: now)
    monkeypatch.setattr(V.time, "sleep", sleep)
    monkeypatch.setattr(V, "_probe_health", probe)
    assert V.main(["verify", "--health", URL]) == expected
    assert now == elapsed


@pytest.mark.parametrize(("url", "token"), [
    ("https://example.org", "fixture"),
    ("https://svc.run.app@example.org", "fixture"),
    ("http://svc.run.app", "fixture"),
    (URL, ""),
])
def test_invalid_probe_configuration_stops_before_http(monkeypatch, url, token) -> None:
    monkeypatch.setenv("CLOUD_RUN_ID_TOKEN", token)
    monkeypatch.setattr(V, "_probe_health", lambda *args: pytest.fail("unexpected request"))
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
def test_deployed_document_policy(monkeypatch, capsys, path, code, mime, policies, marker, expected) -> None:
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
            assert host == URL.removeprefix("https://")
            return HTTPConnection("127.0.0.1", server.server_port, timeout=timeout)

        monkeypatch.setattr(V.http.client, "HTTPSConnection", connect)
        monkeypatch.setenv("CLOUD_RUN_ID_TOKEN", "private-fixture-token")
        try:
            assert V.main(["verify", "--document-policy", URL]) == expected
        finally:
            server.shutdown()
            thread.join()
    routes = ["/", "/workspace", "/table"]
    visited = routes[:routes.index(path) + 1] if expected else routes
    assert requests == [(route, "Bearer private-fixture-token") for route in visited]
    output = capsys.readouterr()
    assert "private-fixture-token" not in output.out + output.err
    if expected:
        assert f"on {path} (" in output.err
