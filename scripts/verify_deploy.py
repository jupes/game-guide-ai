#!/usr/bin/env python3
"""Verify that a deploy actually landed (x5bz.1.7).

`gcloud run deploy` returning 0 does not mean the code you built is the code now
serving. A revision can be created and never become Ready, in which case Cloud Run
keeps the previous one at 100% and the deploy command still succeeds. On
2026-08-09 a green deploy job was read as "auth is live"; the running revision was
the previous build, and ingress was opened onto it.

So this asks one question — **is the image we just pushed the image now serving
100% of traffic?** — and answers it from the platform, not from an exit code.

Two payloads are required, and that is the whole subtlety. The image is NOT in the
service payload: `spec.template` is the Configuration for the *next* revision, and
`status.traffic[]` carries only revision names. In the exact failure this exists to
catch, `spec.template` already holds the new image while an older revision serves —
so reading it there would report success. The serving revision is resolved from
traffic, then its own image is read from a second call. `verify_auth_throttle.py`
documents the same trap for a different field.

Usage:
    python scripts/verify_deploy.py <service> <region> <project> <expected-image> [<expected-digest>]
    python scripts/verify_deploy.py --health <service-url>
    python scripts/verify_deploy.py --document-policy <service-url>
    python scripts/verify_deploy.py --check-probe-config
    python scripts/verify_deploy.py --iap

The direct checks use CLOUD_RUN_ID_TOKEN. The IAP check uses IAP_ID_TOKEN only
at the fixed apex, after checking the unauthenticated frontend rules.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import re
import subprocess
import sys
import time
from typing import Any

#: Cloud Run splits traffic in whole percent, so this is exact, not a tolerance.
ALL_TRAFFIC = 100
HEALTH_WAIT_SECONDS = 90
DOCUMENT_POLICY = "camera=(), microphone=(), geolocation=(), payment=()"
IAP_ORIGIN = "https://realmtavern.com"


def _service_url(value: Any) -> bool:
    # Only send the deploy identity to a canonical Cloud Run HTTPS origin.
    return isinstance(value, str) and re.fullmatch(r"https://[a-z0-9.-]+\.run\.app", value) is not None


def _iap_client_id() -> str | None:
    client = os.environ.get("DEPLOY_IAP_CLIENT_ID", "")
    return client if re.fullmatch(r"[0-9]+(?:-[a-z0-9]+)?\.apps\.googleusercontent\.com", client) else None


def verify_probe_configuration() -> int:
    route = os.environ.get("DEPLOY_PROBE_ROUTE") or "run"
    if route not in {"run", "dual", "apex"}:
        print("Set DEPLOY_PROBE_ROUTE to run, dual or apex.", file=sys.stderr)
        return 1
    if route != "run" and not _iap_client_id():
        print("Set DEPLOY_IAP_CLIENT_ID to the approved IAP OAuth client ID.", file=sys.stderr)
        return 1
    return 0


def _probe_health(url: str, token: str, timeout: float, expected_revision: str | None = None) -> tuple[bool, str]:
    # Read headers from stdin. Keep the token out of argv, logs and redirect requests.
    headers = f"Authorization: Bearer {token}\n"
    if url == IAP_ORIGIN:
        headers += "X-Forwarded-For: 192.0.2.81, 198.51.100.82\n"
    try:
        response = subprocess.run(
            ["curl", "--disable", "--silent", "--max-time", str(timeout),
             "--max-filesize", "16384", "--max-redirs", "0", "--header", "@-",
             "--write-out", "\\n%{http_code}", f"{url}/health/ready"],
            input=headers.encode(), capture_output=True, timeout=timeout, check=True,
        ).stdout
    except (subprocess.SubprocessError, OSError):
        return False, "health request failed"
    body, _, status = response.rpartition(b"\n")
    if status != b"200":
        return False, f"HTTP {int(status)}" if len(status) == 3 and status.isdigit() else "invalid HTTP response"
    try:
        payload = json.loads(body)
    except (ValueError, UnicodeDecodeError, RecursionError):
        return False, "invalid health JSON"
    if not isinstance(payload, dict):
        return False, "invalid health payload"
    if expected_revision is not None and payload.get("revision") != expected_revision:
        return False, "serving revision missing or different from the verified revision"
    ready = payload.get("ready") is True
    migrations = payload.get("migrations")
    if migrations not in ("current", "unavailable", "unchecked", "failed", "ahead"):
        migrations = "unknown"
    if url == IAP_ORIGIN and ready and migrations == "current":
        report = payload.get("proxy_probe")
        hops = _dig(report, "hops")
        selected = _dig(report, "selected")
        if type(hops) is int and hops in (1, 2) and isinstance(selected, bool):
            print(f"Frontend appended {hops} addresses. Limiter selects first appended address: {selected}.")
        else:
            selected = False
            print("Proxy chain could not be measured.")
        if os.environ.get("DEPLOY_PROBE_ROUTE") == "apex" and not selected:
            return False, "limiter source unverified"
    return ready and migrations == "current", f"ready={ready}, migrations={migrations}"


def _deploy_token(url: str) -> str | None:
    if url == IAP_ORIGIN:
        audience = _iap_client_id()
        token = os.environ.get("IAP_ID_TOKEN", "")
    elif _service_url(url):
        audience = url
        token = os.environ.get("CLOUD_RUN_ID_TOKEN", "")
    else:
        print("Unsupported probe origin.", file=sys.stderr)
        return None
    # Catch swapped credentials before transmitting them. Google verifies the signature on receipt.
    parts = re.fullmatch(r"[\w-]+\.([\w-]+)\.[\w-]+", token, re.ASCII)
    if parts and audience:
        payload = parts[1]
        try:
            claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        except (ValueError, UnicodeDecodeError, RecursionError):
            claims = None
        if isinstance(claims, dict) and claims.get("aud") == audience:
            return token
    print("The probe needs an identity token for its configured audience.", file=sys.stderr)
    return None


def verify_document_policy(url: str) -> int:
    token = _deploy_token(url)
    if token is None:
        return 1
    for path, marker in (("/", b'id="root"'), ("/workspace", b'id="root"'), ("/table", b'id="player-table"')):
        # Connect directly to the verified origin. HTTPConnection never follows
        # redirects, and the bearer token stays out of process arguments and logs.
        connection = http.client.HTTPSConnection(url.removeprefix("https://"), timeout=10)
        try:
            connection.request("GET", path, headers={"Authorization": f"Bearer {token}"})
            response = connection.getresponse()
            if response.status != 200:
                error = f"HTTP {response.status}"
            elif response.headers.get_content_type() != "text/html" or marker not in response.read(65536):
                error = "expected app document missing"
            elif response.headers.get_all("Permissions-Policy") != [DOCUMENT_POLICY]:
                error = "expected a single default-deny Permissions-Policy"
            else:
                continue
        except (OSError, http.client.HTTPException):
            error = "document request failed"
        finally:
            connection.close()
        print(f"Document policy verification failed on {path} ({error}).", file=sys.stderr)
        return 1
    print("OK — /, /workspace and /table serve HTML with the default microphone denial")
    return 0


def verify_health(url: str) -> int:
    token = _deploy_token(url)
    if token is None:
        return 1
    expected_revision = os.environ.get("EXPECTED_REVISION") if url == IAP_ORIGIN else None
    if url == IAP_ORIGIN and not expected_revision:
        print("The IAP readiness probe requires the verified revision.", file=sys.stderr)
        return 1
    deadline = time.monotonic() + HEALTH_WAIT_SECONDS
    detail = "no response"
    while (remaining := deadline - time.monotonic()) > 0:
        healthy, detail = _probe_health(url, token, min(10, remaining), expected_revision)
        if healthy:
            suffix = " on the verified revision" if expected_revision is not None else ""
            print(f"OK — /health/ready reports ready=true and migrations=current{suffix}")
            return 0
        if detail in ("HTTP 401", "HTTP 403", "limiter source unverified"):
            break
        time.sleep(max(0, min(5, deadline - time.monotonic())))
    print(f"Application readiness verification failed ({detail}).", file=sys.stderr)
    return 1


def verify_release_scope(token: str) -> int:
    """Check IAP rejects the same credential on an API outside the four probe paths."""
    connection = http.client.HTTPSConnection(IAP_ORIGIN.removeprefix("https://"), timeout=10)
    try:
        connection.request("GET", "/auth/google/available", headers={
            "Authorization": f"Bearer {token}", "X-Requested-With": "XMLHttpRequest",
        })
        response = connection.getresponse()
        if response.status == 403 and "X-Goog-IAP-Generated-Response" in response.headers:
            print("OK — IAP denied the release identity access to the Google availability API")
            return 0
        print(f"Expected IAP denial on the Google availability API. Got HTTP {response.status}.", file=sys.stderr)
    except (OSError, http.client.HTTPException):
        print("Could not confirm the release identity's access boundary.", file=sys.stderr)
    finally:
        connection.close()
    return 1


def verify_iap() -> int:
    token = _deploy_token(IAP_ORIGIN)
    if token is None:
        return 1
    # These anonymous requests test the URL map and access gate before any token is sent.
    # HTTPSConnection neither follows Location nor retains cookies between requests.
    for path in ("/internal?probe=ci", "/internal/ci-probe?probe=ci", "/health/ready"):
        health = path == "/health/ready"
        connection = http.client.HTTPSConnection(IAP_ORIGIN.removeprefix("https://"), timeout=10)
        try:
            headers = {"X-Requested-With": "XMLHttpRequest"} if health else {}
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            if health:
                passed = response.status == 401 and "X-Goog-IAP-Generated-Response" in response.headers
                expected = "401 with X-Goog-IAP-Generated-Response"
            else:
                passed = response.status == 303 and response.headers.get_all("Location") == [f"{IAP_ORIGIN}/"]
                expected = f"303 to {IAP_ORIGIN}/"
            if not passed:
                print(f"Anonymous {path} returned HTTP {response.status}. Expected {expected}.", file=sys.stderr)
                return 1
        except (OSError, http.client.HTTPException):
            print(f"Anonymous IAP frontend request failed on {path}.", file=sys.stderr)
            return 1
        finally:
            connection.close()
    return verify_health(IAP_ORIGIN) or verify_document_policy(IAP_ORIGIN) or verify_release_scope(token)


def _dig(payload: Any, *path: str) -> Any:
    """Walk nested dicts, returning None rather than raising on a missing key.

    Every field below is read this way: a payload that changed shape must produce
    a reported failure, never a KeyError that reads like a broken script.
    """
    for key in path:
        if not isinstance(payload, dict):
            return None
        payload = payload.get(key)
    return payload


def serving_revision(service: dict[str, Any]) -> str | None:
    """The revision taking ALL traffic, or None if traffic is split or absent.

    Split traffic is deliberately not "the biggest share": during a partial
    rollout no single revision is *the* deployed one, and answering with the
    majority would let a half-finished rollout report success.
    """
    targets = _dig(service, "status", "traffic")
    if not isinstance(targets, list):
        return None
    full = [
        t.get("revisionName")
        for t in targets
        if isinstance(t, dict) and t.get("percent") == ALL_TRAFFIC
    ]
    return full[0] if len(full) == 1 and isinstance(full[0], str) else None


def image_matches(serving: str, expected_image: str, expected_digest: str) -> bool:
    """Does the serving image refer to what we pushed?

    Two spellings of the same thing. `docker push` sends a TAG; Cloud Run
    RESOLVES that tag to a digest when it creates the revision, so the revision
    reports `repo/name@sha256:...` and a tag-to-tag comparison can never match.
    That is not hypothetical — it failed the first real merge (run 32309272588)
    on a deploy that had in fact succeeded.

    Matching either spelling keeps the check honest in both directions: the
    digest is the strong form (right bytes, not just the right label), and the
    tag remains valid for any path that reports one.
    """
    return serving == expected_image or (bool(expected_digest) and serving == expected_digest)


def evaluate(
    service: dict[str, Any], revision: dict[str, Any], expected_image: str,
    expected_digest: str = "",
) -> list[str]:
    """Every reason this deploy has not landed. Empty list means it has.

    All four conditions are reported together: told only the first, an operator
    fixes it, re-runs, and meets the next one — during an incident, that is three
    round trips instead of one.
    """
    failures: list[str] = []

    # Staleness first. Everything below reads `status`, and a status read back
    # before the control plane reconciles describes the PREVIOUS rollout while
    # being perfectly well-formed — internally consistent and wrong.
    generation = _dig(service, "metadata", "generation")
    observed = _dig(service, "status", "observedGeneration")
    if generation is None or observed is None:
        failures.append(
            f"cannot confirm the status is current "
            f"(metadata.generation={generation!r}, status.observedGeneration={observed!r})"
        )
    elif generation != observed:
        failures.append(
            f"status is stale: generation {generation} but the controller has "
            f"only observed {observed} — it describes the previous rollout"
        )

    created = _dig(service, "status", "latestCreatedRevisionName")
    ready = _dig(service, "status", "latestReadyRevisionName")
    if created is None or ready is None:
        failures.append(
            f"cannot read the latest revisions "
            f"(created={created!r}, ready={ready!r})"
        )
    elif created != ready:
        failures.append(
            f"the new revision never became ready: created {created}, but the "
            f"latest ready one is {ready} — the old revision is still serving"
        )

    serving = serving_revision(service)
    if serving is None:
        failures.append(
            "no single revision holds 100% of traffic — the rollout is split or "
            "traffic could not be read"
        )
    elif ready is not None and serving != ready:
        failures.append(
            f"traffic is on {serving}, not the latest ready revision {ready}"
        )

    containers = _dig(revision, "spec", "containers")
    image = (
        containers[0].get("image")
        if isinstance(containers, list) and containers and isinstance(containers[0], dict)
        else None
    )
    if image is None:
        failures.append("could not read the serving revision's container image")
    elif not image_matches(image, expected_image, expected_digest):
        # Both forms in the message: a reader has to be able to tell a genuine
        # mismatch from the two-spellings-of-one-image case at a glance.
        wanted = f"{expected_image} ({expected_digest})" if expected_digest else expected_image
        failures.append(
            f"the serving revision runs {image}, not the image just built "
            f"({wanted}) — the deploy did not take effect"
        )

    return failures


def _gcloud_json(*args: str) -> dict[str, Any]:
    """Run a gcloud command expecting JSON. Any failure is an empty payload, which
    `evaluate` then reports as unreadable rather than crashing."""
    try:
        out = subprocess.run(
            ["gcloud", *args, "--format=json"],
            capture_output=True, text=True, timeout=120, check=True,
        ).stdout
        parsed = json.loads(out)
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError) as exc:
        print(f"  gcloud {' '.join(args)} failed: {exc}", file=sys.stderr)
        return {}
    return parsed if isinstance(parsed, dict) else {}


def main(argv: list[str]) -> int:
    if argv[1:] == ["--check-probe-config"]:
        return verify_probe_configuration()
    if argv[1:] == ["--iap"]:
        return verify_iap()
    if len(argv) == 3 and argv[1] == "--document-policy":
        return verify_document_policy(argv[2])
    if len(argv) == 3 and argv[1] == "--health":
        return verify_health(argv[2])
    if len(argv) not in (5, 6) or argv[1].startswith("--"):
        print(__doc__)
        return 2
    service_name, region, project, expected_image = argv[1:5]
    expected_digest = argv[5] if len(argv) == 6 else ""

    service = _gcloud_json(
        "run", "services", "describe", service_name,
        f"--region={region}", f"--project={project}",
    )
    serving = serving_revision(service)
    revision: dict[str, Any] = {}
    if serving is not None:
        revision = _gcloud_json(
            "run", "revisions", "describe", serving,
            f"--region={region}", f"--project={project}",
        )

    failures = evaluate(service, revision, expected_image, expected_digest)
    if failures:
        print(f"DEPLOY NOT VERIFIED — {service_name} is not serving {expected_image}")
        for failure in failures:
            print(f"  FAIL  {failure}")
        print(
            "\nThe deploy step exiting 0 is not evidence on its own; this is why.\n"
            "Roll back with: gcloud run services update-traffic "
            f"{service_name} --region={region} --to-revisions=<known-good>=100"
        )
        return 1

    route = os.environ.get("DEPLOY_PROBE_ROUTE")
    if route == "apex":
        # IAP checks the load balancer. A successful request there says nothing
        # about direct service access. During reconciliation the requested and
        # active ingress can differ, even when the revision is already serving.
        for key in ("run.googleapis.com/ingress", "run.googleapis.com/ingress-status"):
            if _dig(service, "metadata", "annotations", key) != "internal-and-cloud-load-balancing":
                print(f"Apex cutover unverified. Check {key} on the Cloud Run service.", file=sys.stderr)
                return 1

    output = os.getenv("GITHUB_OUTPUT")
    if output:
        fields = {}
        if route != "apex":
            url = _dig(service, "status", "url")
            if not _service_url(url):
                print("Cannot determine the Cloud Run service URL for the health check.", file=sys.stderr)
                return 1
            fields["service_url"] = url
        if route in ("dual", "apex"):
            if not serving or not re.fullmatch(r"[a-z0-9][a-z0-9.-]{0,62}", serving):
                print("Cannot export the verified Cloud Run revision.", file=sys.stderr)
                return 1
            fields["expected_revision"] = serving
        with open(output, "a", encoding="utf-8") as stream:
            for name, value in fields.items():
                print(f"{name}={value}", file=stream)
    print(f"OK — {serving} is serving 100% of traffic and runs {expected_image}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv))
