"""Operator output is private even when cloud clients return sensitive diagnostics."""

import json
import subprocess
import sys

import pytest

from scripts.gcp.domain import owner_invite as owner


def test_credentials_are_limited_to_the_app_socket():
    dsn = f"postgresql://operator:pass%3Aword@/game_guide_ai?host=/cloudsql/{owner.INSTANCE}"
    assert owner.credentials(dsn) == ("operator", "pass:word")
    for bad in (dsn.replace(owner.INSTANCE, "other"), dsn.replace("game_guide_ai", "wrong"),
                dsn.replace("%3A", "%0A"), dsn.replace("@/", "@example.com/"), dsn + "&host=other"):
        with pytest.raises(ValueError):
            owner.credentials(bad)


@pytest.mark.parametrize("missing", ["owner", "iap", "conditional", "other", "neither"])
def test_require_project_owner_and_direct_iap_user(monkeypatch, missing):
    def cloud(*args):
        if args[0] == "auth":
            return "owner@example.org"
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
