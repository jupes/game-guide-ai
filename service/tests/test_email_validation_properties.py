"""Properties of the account email rule shared by signup, login and Google sign-in."""

from __future__ import annotations

import string

import pytest
from hypothesis import example, given
from hypothesis import strategies as st
from pydantic import ValidationError

from service import google_oidc
from service.models import LoginRequest, SignupRequest, _validate_email
from service.tests import google_fakes as gf

_EMAIL_TEXT = st.one_of(
    st.builds(lambda a, b: a + "@" + b, st.text(max_size=20), st.text(max_size=20)),
    st.text(),
)
_ORDINARY_PART = st.text(
    alphabet=string.ascii_letters + string.digits + "._-+", min_size=1, max_size=20,
)
_CONTROL_WHITESPACE = ("\x00", "\t", "\n", "\r")
_CLAIM_EMAIL = st.builds(
    lambda middle, bad: f"a{middle}{bad}b@c",
    st.text(alphabet=string.ascii_letters + string.digits + "@._-", max_size=20),
    st.sampled_from(_CONTROL_WHITESPACE),
)


def _accepted_emails(email: str) -> list[str]:
    accepted: list[str] = []
    try:
        accepted.append(SignupRequest(email=email, password="12345678", invite="x").email)
    except ValidationError:
        pass
    try:
        accepted.append(LoginRequest(email=email, password="12345678").email)
    except ValidationError:
        pass
    return accepted


@given(_EMAIL_TEXT)
@example("a@b\x00")
@example("a\tb@c")
@example("a\nb@c")
def test_an_accepted_email_is_printable_and_has_no_whitespace(email: str) -> None:
    for accepted in _accepted_emails(email):
        assert 3 <= len(accepted) <= 254
        assert accepted.isprintable()
        assert not any(ch.isspace() for ch in accepted)
        assert accepted == accepted.strip()
        assert "@" in accepted and not accepted.startswith("@") and not accepted.endswith("@")


@given(_EMAIL_TEXT)
def test_email_validation_is_idempotent(email: str) -> None:
    for accepted in _accepted_emails(email):
        assert _validate_email(accepted) == accepted


@given(_ORDINARY_PART, _ORDINARY_PART)
@example(local="é", domain="ü")
def test_ordinary_addresses_are_accepted_unchanged(local: str, domain: str) -> None:
    email = f"{local}@{domain}"
    assert SignupRequest(email=email, password="12345678", invite="x").email == email
    assert LoginRequest(email=email, password="12345678").email == email


@given(_CLAIM_EMAIL)
@example("a@b\x00")
@example("a\tb@c")
@example("a\nb@c")
@example("a\rb@c")
def test_google_email_claims_with_control_whitespace_are_refused(email: str) -> None:
    claims = gf.default_claims("n-1", email=email)
    with pytest.raises(google_oidc.IdTokenError) as caught:
        google_oidc._check_claims(claims, gf.settings(), "n-1")
    assert caught.value.reason == "failed"
