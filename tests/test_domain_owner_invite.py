"""Operator output is private even when cloud clients return sensitive diagnostics."""

import json
import subprocess
import sys

import pytest

from scripts.gcp.domain import owner_invite as owner


@pytest.fixture(autouse=True)
def clear_local_auth_overrides(monkeypatch):
    for key in ("ACCESS_TOKEN", "ACCESS_TOKEN_FILE", "CREDENTIAL_FILE_OVERRIDE", "IMPERSONATE_SERVICE_ACCOUNT"):
        monkeypatch.delenv(f"CLOUDSDK_AUTH_{key}", raising=False)


def test_credentials_are_limited_to_the_app_socket():
    dsn = f"postgresql://operator:pass%3Aword@/game_guide_ai?host=/cloudsql/{owner.INSTANCE}"
    assert owner.credentials(dsn) == ("operator", "pass:word")
    for bad in (dsn.replace(owner.INSTANCE, "other"), dsn.replace("game_guide_ai", "wrong"),
                dsn.replace("%3A", "%0A"), dsn.replace("@/", "@example.com/"), dsn + "&host=other"):
        with pytest.raises(ValueError):
            owner.credentials(bad)


@pytest.mark.parametrize("missing", ["owner", "iap", "conditional", "other", "neither"])
def test_require_project_owner_and_direct_iap_user(monkeypatch, missing):
    def cloud(*args, account=None):
        if args[0] == "config":
            return "{}"
        if args[0] == "auth":
            return "owner@example.org"
        assert account == "owner@example.org"
        project = args[0] == "projects"
        role = "roles/owner" if project else "roles/iap.httpsResourceAccessor"
        binding = {"role": role, "members": ["user:owner@example.org"]}
        if not project and missing == "conditional":
            binding["condition"] = {"title": "partial"}
        if not project and missing == "other":
            binding["members"] = ["user:other@example.org"]
        return json.dumps({"bindings": [] if missing == ("owner" if project else "iap") else [binding]})

    monkeypatch.setattr(owner, "cloud", cloud)
    if missing == "neither":
        assert owner.owner_email() == "owner@example.org"
    else:
        with pytest.raises(ValueError):
            owner.owner_email()


def test_proxy_and_gcloud_are_pinned_and_private(monkeypatch):
    monkeypatch.setenv("CSQL_PROXY_ADDRESS", "0.0.0.0")
    monkeypatch.setenv("CLOUDSDK_CORE_LOG_HTTP", "true")
    env = owner.client_env("pilot@example.org")
    assert env["CLOUDSDK_CORE_ACCOUNT"] == "pilot@example.org"
    assert env["CLOUDSDK_CORE_LOG_HTTP"] == "false"
    assert env["CLOUDSDK_CORE_DISABLE_FILE_LOGGING"] == "true"
    assert not any(key.startswith("CSQL_PROXY_") for key in env)


@pytest.mark.parametrize("key", [
    "access_token", "access_token_file", "credential_file_override", "impersonate_service_account",
])
def test_reject_gcloud_overrides_before_iam_and_secret_reads(monkeypatch, key):
    def cloud(*args):
        assert args[0] == "config"
        return json.dumps({"auth": {key: "override"}})

    monkeypatch.setattr(owner, "cloud", cloud)
    with pytest.raises(ValueError, match="override"):
        owner.owner_email()
    monkeypatch.setenv(f"CLOUDSDK_AUTH_{key.upper()}", "override")
    monkeypatch.setattr(owner, "cloud", lambda *args: pytest.fail("gcloud ran with an override"))
    with pytest.raises(ValueError, match="override"):
        owner.owner_email()


def test_private_invitation_output(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["owner_invite.py", "--invite-if-missing"])
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    monkeypatch.setattr(owner, "owner_email", lambda: pytest.fail("attempted an IAM read"))
    assert owner.main() == 2
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("CI", "true")
    assert owner.main() == 2
    monkeypatch.delenv("CI")
    monkeypatch.setattr(owner, "owner_email", lambda: "owner@example.org")

    def failed(*args):
        raise subprocess.CalledProcessError(1, ["fake", "sensitive"], stderr="sensitive")

    monkeypatch.setattr(owner, "onboard", failed)
    assert owner.main() == 1
    monkeypatch.setattr(owner, "onboard", lambda *args: "sensitive\n" + "x" * 43)
    assert owner.main() == 1
    monkeypatch.setattr(owner, "onboard", lambda *args: "PASSWORD_ACCOUNT")
    assert owner.main() == 0
    out, errors = capsys.readouterr()
    assert out.strip() == "PASSWORD_ACCOUNT"
    assert "sensitive" not in errors and "owner@example.org" not in errors
    monkeypatch.setattr(owner, "onboard", lambda *args: "x" * 43)
    assert owner.main() == 0
    assert capsys.readouterr().out.endswith("https://realmtavern.com/#invite=" + "x" * 43 + "\n")


@pytest.mark.skipif(sys.platform != "linux", reason="Cloud Shell runs Linux")
def test_private_password_input_matches_the_app(monkeypatch):
    from service.hashing import verify_password

    try:
        owner.password_library()
    except OSError:
        pytest.skip("Cloud Shell test requires libargon2-1")
    sample = "test-only Çanary 123"
    monkeypatch.setattr(owner.getpass, "getpass", lambda *args: sample)
    statement = owner.replacement_sql("pilot@example.org")
    assert sample not in statement and "pilot@example.org" not in statement
    digest = statement.split("FROM STDIN;\n")[1].splitlines()[0]
    assert verify_password(digest, sample)
    assert not verify_password(digest, "different")


@pytest.mark.parametrize("answers", [("short",), (" " * 18,), ("different-1", "different-2")])
def test_password_mistake_never_reaches_database(monkeypatch, answers, capsys):
    monkeypatch.setattr(sys, "argv", ["owner_invite.py", "--reset-my-password"])
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        monkeypatch.setattr(stream, "isatty", lambda: True)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(owner, "owner_email", lambda: "pilot@example.org")
    monkeypatch.setattr(owner, "onboard", lambda *a: pytest.fail("database called"))
    monkeypatch.setattr(owner, "password_library", object)
    entries = iter(answers)
    monkeypatch.setattr(owner.getpass, "getpass", lambda *a: next(entries))
    assert owner.main() == 1
    out, err = capsys.readouterr()
    assert not out and "NEW_PASSWORD_FAILED" in err
    assert not any(value in err for value in answers)


def test_reset_rejects_account_arguments_or_an_unprotected_terminal(monkeypatch):
    monkeypatch.setattr(owner, "owner_email", lambda: pytest.fail("looked up an account"))
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    monkeypatch.setattr(sys, "argv", ["owner_invite.py", "--reset-my-password"])
    assert owner.main() == 2
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    monkeypatch.setattr(sys, "argv", ["owner_invite.py", "--reset-my-password", "other@example.org"])
    assert owner.main() == 2


def test_missing_library_does_not_collect_a_password(monkeypatch):
    def missing():
        raise OSError("libargon2.so.1 unavailable")

    monkeypatch.setattr(owner, "password_library", missing)
    monkeypatch.setattr(owner.getpass, "getpass", lambda *a: pytest.fail("password requested"))
    with pytest.raises(OSError):
        owner.replacement_sql("pilot@example.org")


def test_no_password_echo_fallback(monkeypatch):
    import warnings

    def unavailable(*_args):
        warnings.warn("Echo off unavailable", owner.getpass.GetPassWarning, stacklevel=1)
        pytest.fail("attempted to read with echo")

    monkeypatch.setattr(owner, "password_library", object)
    monkeypatch.setattr(owner.getpass, "getpass", unavailable)
    with pytest.raises(owner.getpass.GetPassWarning):
        owner.replacement_sql("pilot@example.org")
