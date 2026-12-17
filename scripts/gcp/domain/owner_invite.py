"""One-time Realm Tavern owner onboarding from a private Google Cloud Shell.

Use --invite-if-missing for onboarding or --reset-my-password for the owner's
existing unlinked password account. Never run in CI, record the terminal or
share the output link. Neither mode can accept an arbitrary account address.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import warnings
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


# Keep the hash out of SQL text and command arguments. COPY uses the private
# psql input stream. Only the password hash of the signed-in owner may change.
RESET_SQL = r"""
BEGIN;
SET LOCAL lock_timeout = '3s';
SET LOCAL statement_timeout = '8s';
SET LOCAL search_path = pg_catalog;
CREATE TEMP TABLE owner_replacement (encoded text NOT NULL) ON COMMIT DROP;
COPY owner_replacement FROM STDIN;
__ENCODED__
\.
LOCK TABLE auth.identities IN SHARE MODE;
WITH changed AS (
    UPDATE auth.users u SET password_hash = (SELECT encoded FROM pg_temp.owner_replacement)
    WHERE lower(u.email) = lower(:'owner') AND u.has_password
      AND NOT EXISTS (
          SELECT 1 FROM auth.identities i WHERE i.provider = 'google'
          AND (i.user_id = u.id OR lower(i.email_at_link) = lower(:'owner'))
      )
    RETURNING u.id
)
SELECT CASE WHEN EXISTS (SELECT 1 FROM changed) THEN 'PASSWORD_UPDATED' ELSE 'RESET_NOT_APPLIED' END;
COMMIT;
"""


def encoded_password(password: str, lib) -> str:
    """Use the system Argon2 library with the app's Argon2id parameters."""
    from ctypes import c_char_p, c_int, c_size_t, c_uint32, create_string_buffer

    encode = lib.argon2id_hash_encoded
    encode.argtypes = [
        c_uint32, c_uint32, c_uint32, c_char_p, c_size_t, c_char_p, c_size_t,
        c_size_t, c_char_p, c_size_t,
    ]
    encode.restype = c_int
    verify = lib.argon2id_verify
    verify.argtypes = [c_char_p, c_char_p, c_size_t]
    verify.restype = c_int
    salt = os.urandom(16)
    raw = password.encode("utf-8")
    out = create_string_buffer(256)
    if encode(3, 65536, 4, raw, len(raw), salt, len(salt), 32, out, len(out)) != 0:
        raise ValueError("hash failed")
    if verify(out.value, raw, len(raw)) != 0:
        raise ValueError("hash did not verify")
    return out.value.decode("ascii")


def password_library():
    from ctypes import CDLL

    return CDLL("libargon2.so.1")


def replacement_sql(email: str) -> str:
    lib = password_library()
    # Fail before reading a password if the terminal can't disable echo.
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        first = getpass.getpass(f"New Game Guide password for {email} (8–1024 characters): ")
        if not 8 <= len(first) <= 1024 or first.isspace() or "\x00" in first:
            raise ValueError("invalid length or contents")
        if first != getpass.getpass("Repeat new Game Guide password: "):
            raise ValueError("passwords did not match")
    value = encoded_password(first, lib)
    if not re.fullmatch(r"\$argon2id\$v=19\$m=65536,t=3,p=4\$[A-Za-z0-9+/]{22}\$[A-Za-z0-9+/]{43}", value):
        raise ValueError("unexpected hash format")
    return RESET_SQL.replace("__ENCODED__", value)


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


def query(socket: Path, email: str, user: str, password: str, statement: str = SQL) -> str:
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
            input=statement, text=True, capture_output=True, check=True, timeout=30, pass_fds=(fd,),
            env={"PATH": os.environ["PATH"], "PGPASSFILE": f"/proc/self/fd/{fd}", "PGCONNECT_TIMEOUT": "12"},
        )
    return result.stdout.strip()


def onboard(email: str, directory: Path, statement: str) -> str:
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
                    return query(socket, email, user, password, statement)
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
    reset = sys.argv[1:] == ["--reset-my-password"]
    if (not reset and sys.argv[1:] != ["--invite-if-missing"]) or not sys.stdout.isatty() or os.environ.get("CI"):
        print("Use --invite-if-missing or --reset-my-password in a private Cloud Shell.", file=sys.stderr)
        return 2
    if reset and not (sys.stdin.isatty() and sys.stderr.isatty()):
        print("Password reset needs an interactive terminal.", file=sys.stderr)
        return 2
    stage = "OWNER_CHECK"
    try:
        email = owner_email()
        stage = "NEW_PASSWORD"
        try:
            statement = replacement_sql(email) if reset else SQL
        except OSError as exc:
            if "libargon2.so.1" in str(exc):
                print("ARGON2_REQUIRED — install libargon2-1 in Cloud Shell before trying again.", file=sys.stderr)
                return 1
            raise
        stage = "CLOUD_SQL"
        with tempfile.TemporaryDirectory(dir="/tmp") as directory:
            value = onboard(email, Path(directory), statement)
        if reset:
            if value not in {"PASSWORD_UPDATED", "RESET_NOT_APPLIED"}:
                raise ValueError("unexpected output")
            print(value)
            return 0 if value == "PASSWORD_UPDATED" else 1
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
