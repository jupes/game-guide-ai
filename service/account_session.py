"""Signed account sessions, cookie policy, and password re-authentication."""

from __future__ import annotations

import logging
from collections.abc import Callable

from fastapi import HTTPException, Request, Response

import config

from . import campaigns_api, gcp_logging
from .auth_store import AuthStore, User
from .hashing import DUMMY_PASSWORD_HASH, HashingCapacityError, verify_password
from .ratelimit import RateLimited, check_auth_attempt, client_source
from .service_runtime import DATABASE_UNAVAILABLE_ERRORS
from .session import SessionData, decode_session, encode_session
from .workbench_api import reauth_failed
from .workbench_contracts import ErrorCode

# Keep the operational logger used by the installed account routes.
log = logging.getLogger("service.app")


def lookup[T](what: str, call: Callable[[], T]) -> T:
    """Run an auth-store call, converting a backend *outage* into 503.

    `auth backend unavailable → 503` is the contract the rest of the auth path
    already speaks: `get_auth_store` 503s when the store never came up at all,
    and startup logs that intent explicitly. But a store that comes up and *then*
    breaks raised straight out of the endpoint as a 500. That is the wrong thing
    to tell a client: 500 means "this request is broken, retrying won't help", so
    the UI surfaced a transient outage as a permanent error, and an operator
    reading status codes saw an application bug rather than a sick dependency.

    Only the errors in `DATABASE_UNAVAILABLE_ERRORS` are translated. Domain outcomes
    (a taken email, a spent invite) and genuine bugs both pass through
    untouched, to be answered by the caller and by the 500 handler respectively.
    """
    try:
        return call()
    except DATABASE_UNAVAILABLE_ERRORS as exc:
        log.warning("auth store unavailable (%s)", what)
        raise HTTPException(status_code=503, detail="auth backend unavailable") from exc


# Any secret shipped in an example/template is public by definition — copying it
# unchanged would let anyone forge a session (including a DM one), so these are
# rejected as if unset. Compared case-insensitively.
_PLACEHOLDER_SESSION_SECRETS = frozenset({
    "replace-me-with-a-random-string",
    "replace-me",
    "changeme",
    "change-me",
    "secret",
    "your-secret-here",
})

# Short enough to be brute-forced offline against a signed cookie. `openssl rand
# -base64 48` gives 64 chars, so a real secret clears this comfortably.
MIN_SESSION_SECRET_LENGTH = 32


def signing_secret() -> str:
    """Fail CLOSED unless the signing secret is real: never sign or verify with
    an empty, placeholder, or trivially short key. In Cloud Run it comes from the
    `session-secret` Secret Manager entry; locally from SESSION_SECRET in .env."""
    secret = config.SESSION_SECRET
    # Normalize FIRST, then judge. Checking emptiness on the raw value while
    # measuring its length let a whitespace-only secret through: 32 spaces is
    # truthy and 32 chars long, but trivially guessable — enough to forge any
    # session, including a DM one.
    normalized = secret.strip() if secret else ""
    if not normalized:
        log.error(
            "SESSION_SECRET is unset or whitespace-only — auth is disabled "
            "(see docs/deploy-gcp.md)"
        )
        raise HTTPException(status_code=503, detail="auth not configured")
    if normalized.lower() in _PLACEHOLDER_SESSION_SECRETS:
        log.error(
            "SESSION_SECRET is a known placeholder value — refusing to sign sessions "
            "with a publicly known key. Generate one: openssl rand -base64 48"
        )
        raise HTTPException(status_code=503, detail="auth not configured")
    if len(normalized) < MIN_SESSION_SECRET_LENGTH:
        log.error(
            "SESSION_SECRET is too short (%d meaningful chars; need >= %d) — refusing "
            "to sign sessions with a weak key. Generate one: openssl rand -base64 48",
            len(normalized), MIN_SESSION_SECRET_LENGTH,
        )
        raise HTTPException(status_code=503, detail="auth not configured")
    return secret


def require_session(
    request: Request, store: AuthStore,
) -> SessionData:
    """Dependency guarding the data endpoints: a valid session cookie or 401.

    The cookie is authentic-but-stale by nature (it is signed once and lives for
    days), so the account is **re-read from the store on every request**: a
    deleted account stops working immediately instead of at cookie expiry, and
    the role used for authorization is the CURRENT one — demoting a DM takes
    effect at once rather than requiring a secret rotation to log everyone out.
    """
    token = request.cookies.get(config.SESSION_COOKIE_NAME)
    if not token:
        raise HTTPException(status_code=401, detail="authentication required")
    session = decode_session(token, signing_secret(), config.SESSION_TTL_DAYS * 86400)
    if session is None:
        raise HTTPException(status_code=401, detail="invalid or expired session")
    # Fails CLOSED — never authorize on a failed lookup (`lookup` 503s).
    user = lookup("session user lookup", lambda: store.get_user_by_id(session.user_id))
    if user is None:
        raise HTTPException(status_code=401, detail="account no longer exists")
    # Stash the account this request has already re-read. /auth/me answers from
    # it instead of repeating the identical query — a second round trip that was
    # also a second chance to fail, and did so as an unguarded 500.
    request.state.auth_user = user
    return SessionData(user_id=user.id, role=user.role, expires_at=session.expires_at)


def set_cookie(response: Response, token: str) -> None:
    response.set_cookie(
        key=config.SESSION_COOKIE_NAME,
        value=token,
        max_age=config.SESSION_TTL_DAYS * 86400,
        httponly=True,
        secure=config.SESSION_COOKIE_SECURE,
        samesite=config.SESSION_COOKIE_SAMESITE,
        path="/",
    )


def optional_user(request: Request, store: AuthStore) -> User | None:
    """`require_session` without the 401: the account this request's session
    cookie belongs to, re-read from the store as `require_session` does, or None
    for no cookie, a bad or expired one, or an account that no longer exists.

    For Sign in with Google (lvs7), whose start and callback routes serve
    signed-out visitors and signed-in ones alike. Stashes the account on
    `request.state.auth_user`, as `require_session` does, because the SEC-40
    re-authentication reads it from there. A store outage is `lookup`'s 503.
    """
    token = request.cookies.get(config.SESSION_COOKIE_NAME)
    if not token:
        return None
    session = decode_session(token, signing_secret(), config.SESSION_TTL_DAYS * 86400)
    if session is None:
        return None
    user = lookup("session user lookup", lambda: store.get_user_by_id(session.user_id))
    if user is not None:
        request.state.auth_user = user
    return user


def encode_user(user: User, secret: str) -> str:
    return encode_session(SessionData(user_id=user.id, role=user.role), secret)


#: Set on every 429 the auth limiter raises, and on no other response. It exists
#: so an external check can tell an application throttle from a Cloud Run
#: platform 429 (no instance available), which is indistinguishable by status.
AUTH_THROTTLE_HEADER = "X-Auth-Throttled"


def throttle(request: Request, account: str) -> None:
    """Apply the auth attempt budget, or 429. Must run BEFORE any argon2 work —
    the whole point is to cap how much hashing an anonymous caller can trigger."""
    try:
        check_auth_attempt(request, account)
    except RateLimited as exc:
        # The DERIVED source key is logged, not just the fact of throttling: it
        # is the only way to confirm from outside that AUTH_TRUSTED_PROXY_HOPS
        # matches the real topology — it must equal the address Google observed
        # (docs/deploy-gcp.md §9). That comparison needs Cloud Run's *request*
        # log, which is a separate entry, so on Cloud Run this goes out as a
        # structured record carrying the trace that joins the two. No new
        # exposure: Cloud Run already logs the peer address per request.
        source = client_source(request)
        if not gcp_logging.emit(
            "WARNING", "auth attempt throttled", request,
            source=source, retry_after=exc.retry_after,
        ):
            log.warning(
                "auth attempt throttled (source=%s, retry_after=%ss)",
                source, exc.retry_after,
            )
        raise HTTPException(
            status_code=429,
            detail="Too many attempts — please wait and try again.",
            # AUTH_THROTTLE_HEADER marks this 429 as OURS. Cloud Run returns 429
            # of its own when no instance is available, and a status code alone
            # cannot tell the two apart — so a verifier that accepted any 429 as
            # "the limiter fired" could certify a broken proxy configuration on
            # the strength of a transient platform response. Only this header
            # means the application's budget was actually enforced.
            # scripts/verify_auth_throttle.py requires it before reporting PASS.
            headers={
                "Retry-After": str(exc.retry_after),
                AUTH_THROTTLE_HEADER: "1",
            },
        ) from exc


def clear_cookie(response: Response) -> None:
    response.delete_cookie(
        key=config.SESSION_COOKIE_NAME,
        httponly=True,
        secure=config.SESSION_COOKIE_SECURE,
        samesite=config.SESSION_COOKIE_SAMESITE,
        path="/",
    )


#: The Workbench envelope of the auth throttle's 429 and of a hashing outage,
#: for the Workbench routes that check a password (a seat's Remove and a
#: document's delete, SEC-40).
REAUTH_THROTTLED_MESSAGE = "Too many attempts. Wait, then try again."
REAUTH_BUSY_MESSAGE = "That can't be checked right now. Try again."


def reauthenticate(request: Request, store: AuthStore, password: str) -> None:
    """SEC-40: the password of the account this request signed in as, checked
    again before a Remove or a document delete — BEFORE any transaction
    opens, because argon2 never runs while a lock is held (bead 1kg.2.2, L-12).

    In order: the auth attempt budget (`throttle`), whose legacy 429 is
    answered in the Workbench envelope with both of its headers; the
    credentials, whose outage is a 503; exactly one argon2 verification, against
    `DUMMY_PASSWORD_HASH` when there are no credentials, as login does, whose
    capacity refusal is a 503; and a wrong password is `reauth_failed()` — a
    403 that names nothing, never the 401 the client would sign out on. The
    password is never logged, echoed or chained into an exception."""
    user = getattr(request.state, "auth_user", None)
    if not isinstance(user, User):
        reauth_failed()
    throttled: HTTPException | None = None
    try:
        throttle(request, user.email)
    except HTTPException as exc:
        throttled = exc
    if throttled is not None:
        headers = dict(throttled.headers or {})
        wait = headers.get("Retry-After", "")
        raise campaigns_api.refusal(
            429,
            ErrorCode.THROTTLED_USER,
            REAUTH_THROTTLED_MESSAGE,
            retryable=True,
            retry_after_s=int(wait) if wait.isdigit() else None,
            headers=headers,
        )
    outage = False
    try:
        creds = lookup("credentials lookup", lambda: store.get_credentials(user.email))
    except HTTPException:
        outage, creds = True, None
    if outage:
        raise campaigns_api.unavailable(REAUTH_BUSY_MESSAGE)
    stored_hash = creds[1] if creds is not None else None
    busy = False
    try:
        matches = verify_password(stored_hash or DUMMY_PASSWORD_HASH, password)
    except HashingCapacityError:
        busy, matches = True, False
    if busy:
        raise campaigns_api.unavailable(REAUTH_BUSY_MESSAGE)
    if creds is None or not matches or creds[0].id != user.id:
        reauth_failed()
