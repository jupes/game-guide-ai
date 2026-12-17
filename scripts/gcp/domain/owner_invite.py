"""One-time Realm Tavern owner onboarding from a private Google Cloud Shell.

Run with --invite-if-missing in an interactive shell. Never run in CI, record
the terminal or share the output link. No file outside the scratch directory
is modified. The only database write possible is a new, expiring DM invite.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

PROJECT = "game-guide-ai-cloud"
INSTANCE = f"{PROJECT}:us-central1:game-guide-ai"
DATABASE = "game_guide_ai"
# Official Linux amd64 binary and hash from Google's v2.28.3 GitHub release.
PROXY = "https://storage.googleapis.com/cloud-sql-connectors/cloud-sql-proxy/v2.28.3/cloud-sql-proxy.linux.amd64"
DIGEST = "a7005c702c875987bcece83230403f456a1388e4517faffaad9ff688fd2202a2"

# Serialize retries, including parallel invocations. Never select a pre-existing
# token. The database generates 32 random-looking bytes from three independent
# random UUIDs so neither a statement nor its parameters contain the invite.
SQL = """
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '8s';
SET LOCAL search_path = pg_catalog;
LOCK TABLE auth.invites IN SHARE ROW EXCLUSIVE MODE;
WITH matched AS (
    SELECT u.has_password, lower(i.email_at_link) = lower(:'owner') AS linked
    FROM auth.users u LEFT JOIN auth.identities i
      ON i.user_id = u.id AND i.provider = 'google'
    WHERE lower(u.email) = lower(:'owner') OR lower(i.email_at_link) = lower(:'owner')
), issued AS (
    INSERT INTO auth.invites (token, role, expires_at)
    SELECT translate(encode(sha256(uuid_send(gen_random_uuid()) || uuid_send(gen_random_uuid())
           || uuid_send(gen_random_uuid())), 'base64'), '+/=', '-_'), 'dm', now() + interval '15 minutes'
    WHERE NOT EXISTS (SELECT 1 FROM matched)
      AND NOT EXISTS (
          SELECT 1 FROM auth.invites WHERE role = 'dm' AND used_at IS NULL AND revoked_at IS NULL
          AND created_at > now() - interval '15 minutes' AND expires_at > now()
      )
    RETURNING token
)
SELECT CASE WHEN EXISTS (SELECT 1 FROM matched WHERE linked) THEN 'GOOGLE_LINKED'
            WHEN EXISTS (SELECT 1 FROM matched WHERE has_password) THEN 'PASSWORD_ACCOUNT'
            WHEN EXISTS (SELECT 1 FROM matched) THEN 'ACCOUNT_EXISTS'
            ELSE COALESCE((SELECT token FROM issued), 'RECENT_INVITE') END;
COMMIT;
"""


def client_env(account: str | None = None) -> dict[str, str]:
    """Keep inherited proxy flags and client logging out of the credential path."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CSQL_PROXY_")}
    env.update(CLOUDSDK_CORE_LOG_HTTP="false", CLOUDSDK_CORE_DISABLE_FILE_LOGGING="true")
    if account:
        env["CLOUDSDK_CORE_ACCOUNT"] = account
    return env


def cloud(*args: str, account: str | None = None) -> str:
    return subprocess.run(
        ["gcloud", *args, f"--project={PROJECT}", "--quiet"],
        capture_output=True, text=True, check=True, timeout=45, env=client_env(account),
    ).stdout.strip()


def owner_email() -> str:
    # A configured account can differ from the principal used for API calls.
    overrides = ("access_token", "access_token_file", "credential_file_override", "impersonate_service_account")
    if any(os.environ.get(f"CLOUDSDK_AUTH_{key.upper()}") for key in overrides):
        raise ValueError("credential override")
    properties = json.loads(cloud("config", "list", "--format=json")).get("auth", {})
    if any(properties.get(key) for key in overrides):
        raise ValueError("credential override")
    email = cloud("auth", "list", "--filter=status:ACTIVE", "--format=value(account)")
    if not re.fullmatch(r"[A-Za-z0-9._+-]+@[A-Za-z0-9.-]+", email):
        raise ValueError("active user")
    policies = [
        (("projects", "get-iam-policy", PROJECT), "roles/owner"),
        (("iap", "web", "get-iam-policy", "--resource-type=backend-services",
          "--service=realmtavern-backend"), "roles/iap.httpsResourceAccessor"),
    ]
    for args, role in policies:
        bindings = json.loads(cloud(*args, "--format=json", account=email))["bindings"]
        if not any(b["role"] == role and "condition" not in b and f"user:{email}" in b["members"] for b in bindings):
            raise ValueError("direct owner and IAP access required")
    return email


def credentials(dsn: str) -> tuple[str, str]:
    parsed = urlsplit(dsn)
    user, password = unquote(parsed.username or ""), unquote(parsed.password or "")
    if (parsed.scheme not in {"postgresql", "postgres"} or parsed.hostname or parsed.port
            or parsed.path != f"/{DATABASE}" or parse_qs(parsed.query).get("host") != [f"/cloudsql/{INSTANCE}"]
            or not re.fullmatch(r"[a-zA-Z0-9_-]+", user) or not password or re.search(r"[\r\n\x00]", password)):
        raise ValueError("unexpected database settings")
    return user, password


def query(socket: Path, email: str, user: str, password: str) -> str:
    # Use a private, anonymous in-memory file. Never put the DSN or password
    # in argv, the process environment, shell history or error output.
    with tempfile.TemporaryFile(dir="/dev/shm") as pgpass:
        escaped = password.replace("\\", "\\\\").replace(":", "\\:")
        pgpass.write(f"*:*:{DATABASE}:{user}:{escaped}\n".encode())
        pgpass.flush()
        fd = pgpass.fileno()
        result = subprocess.run(
            ["psql", "-XqAtw", "-v", "ON_ERROR_STOP=1", "-v", f"owner={email}",
             "-h", str(socket), "-U", user, "-d", DATABASE],
            input=SQL, text=True, capture_output=True, check=True, timeout=30, pass_fds=(fd,),
            env={"PATH": os.environ["PATH"], "PGPASSFILE": f"/proc/self/fd/{fd}", "PGCONNECT_TIMEOUT": "12"},
        )
    return result.stdout.strip()


def onboard(email: str, directory: Path) -> str:
    binary = directory / "proxy"
    with urllib.request.urlopen(PROXY, timeout=45) as download:
        data = download.read(80 * 1024 * 1024)
    if hashlib.sha256(data).hexdigest() != DIGEST:
        raise ValueError("proxy verification failed")
    binary.write_bytes(data)
    binary.chmod(0o700)
    with subprocess.Popen(
        [str(binary), "--gcloud-auth", "--unix-socket", str(directory), INSTANCE],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=client_env(email),
    ) as proxy:
        try:
            socket = directory / INSTANCE
            for _ in range(150):
                if (socket / ".s.PGSQL.5432").is_socket():
                    dsn = cloud("secrets", "versions", "access", "latest", "--secret=database-url", account=email)
                    user, password = credentials(dsn)
                    return query(socket, email, user, password)
                if proxy.poll() is not None:
                    break
                time.sleep(0.1)
            raise RuntimeError("proxy unavailable")
        finally:
            proxy.terminate()
            try:
                proxy.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proxy.kill()


def main() -> int:
    if sys.argv[1:] != ["--invite-if-missing"] or not sys.stdout.isatty() or os.environ.get("CI"):
        print("Use --invite-if-missing only in a private Cloud Shell terminal.", file=sys.stderr)
        return 2
    stage = "OWNER_CHECK"
    try:
        email = owner_email()
        stage = "CLOUD_SQL"
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            value = onboard(email, Path(directory))
        if value in {"GOOGLE_LINKED", "PASSWORD_ACCOUNT", "ACCOUNT_EXISTS", "RECENT_INVITE"}:
            print(value)
        elif re.fullmatch(r"[A-Za-z0-9_-]{43}", value):
            print("Private GM invite, valid for 15 minutes. Open it yourself. Never paste the link into chat.")
            print(f"https://realmtavern.com/#invite={value}")
        else:
            raise ValueError("unexpected output")
    except Exception as exc:
        # Neither subprocess exceptions nor database messages are safe to print.
        print(f"{stage}_FAILED ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
