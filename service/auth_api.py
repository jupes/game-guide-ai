"""Invite signup, password login, and account session endpoints."""

from collections.abc import Callable
from dataclasses import dataclass
from logging import Logger
from typing import Protocol

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from .auth_store import AuthStore, EmailTaken, User
from .hashing import DUMMY_PASSWORD_HASH, HashingCapacityError, hash_password, verify_password
from .invites import InviteError
from .models import AuthUser, LoginRequest, SignupRequest
from .security_headers import CLEAR_SITE_DATA
from .session import SessionData
from .workbench_api import SessionDependency, check_same_origin


class AuthLookup(Protocol):
    def __call__[T](self, what: str, call: Callable[[], T], /) -> T: ...


@dataclass(frozen=True)
class AuthDeps:
    get_auth_store: Callable[[], AuthStore]
    require_session: SessionDependency
    lookup: AuthLookup
    session_secret: Callable[[], str]
    throttle: Callable[[Request, str], None]
    encode_user_session: Callable[[User, str], str]
    set_session_cookie: Callable[[Response, str], None]
    clear_session_cookie: Callable[[Response], None]
    logger: Logger


def build_router(deps: AuthDeps) -> APIRouter:
    router = APIRouter()

    @router.post("/auth/signup", response_model=AuthUser)
    def signup(
        req: SignupRequest,
        request: Request,
        response: Response,
        store: AuthStore = Depends(deps.get_auth_store),
    ) -> AuthUser:
        """Create an account by redeeming a one-time invite, then start a session.
        The invite carries the role; the token is consumed atomically."""
        secret = deps.session_secret()
        deps.throttle(request, req.email)
        # Cheap pre-check BEFORE the (deliberately expensive) argon2 hash, so an
        # unauthenticated caller without a usable invite can't burn CPU/memory at
        # will. The atomic re-check inside redeem_invite is still what actually
        # guarantees single use — this only short-circuits the obvious rejects.
        invite = deps.lookup("invite lookup", lambda: store.get_invite(req.invite))
        if invite is None:
            raise HTTPException(status_code=400, detail="Unknown invite link.")
        try:
            invite.check_redeemable()
        except InviteError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            # Hashing runs outside the guarded lookup: it is CPU work in this process, not
            # a call to the backend, so its failures are not backend unavailability.
            password_hash = hash_password(req.password)
            # ...and the store call is wrapped, so an outage mid-redemption is a 503
            # rather than a 500. The domain errors below pass straight through it.
            user = deps.lookup(
                "redeem invite",
                lambda: store.redeem_invite(req.invite, req.email, password_hash),
            )
        except HashingCapacityError as exc:
            # Overloaded, not rejected — shed load with a retryable status.
            deps.logger.warning("signup shed: %s", exc)
            raise HTTPException(status_code=503, detail="busy, please retry") from exc
        except EmailTaken as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except InviteError as exc:
            # Unknown / used / expired / revoked — the message says which.
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        deps.set_session_cookie(
            response, deps.encode_user_session(user, secret),
        )
        return AuthUser(email=user.email, role=user.role)


    @router.post("/auth/login", response_model=AuthUser)
    def login(
        req: LoginRequest,
        request: Request,
        response: Response,
        store: AuthStore = Depends(deps.get_auth_store),
    ) -> AuthUser:
        secret = deps.session_secret()
        # Before the lookup AND before hashing: this is the brute-force ceiling and
        # what keeps waiting-for-a-hash-slot requests from starving the instance.
        deps.throttle(request, req.email)
        # Identity and hash together, in one guarded query. A store outage here must
        # not become a 500: this is the endpoint testers hit when the pilot looks
        # broken, and "retry later" is the truthful answer.
        creds = deps.lookup("credentials lookup", lambda: store.get_credentials(req.email))
        stored_hash = creds[1] if creds is not None else None
        # Always run one argon2 verification, even for an unknown email — otherwise
        # the response time itself reveals whether an account exists, and the generic
        # message below buys nothing. DUMMY_PASSWORD_HASH never matches.
        try:
            ok = verify_password(stored_hash or DUMMY_PASSWORD_HASH, req.password)
        except HashingCapacityError as exc:
            # Overloaded, not wrong credentials — must NOT be reported as a 401.
            deps.logger.warning("login shed: %s", exc)
            raise HTTPException(status_code=503, detail="busy, please retry") from exc
        if creds is None or not ok:
            # One generic message — never reveal whether the email is registered.
            raise HTTPException(status_code=401, detail="invalid email or password")
        user = creds[0]
        deps.set_session_cookie(
            response, deps.encode_user_session(user, secret),
        )
        return AuthUser(email=user.email, role=user.role)


    @router.post("/auth/logout")
    def logout(request: Request, response: Response) -> dict[str, bool]:
        check_same_origin(request)
        deps.clear_session_cookie(response)
        response.headers["clear-site-data"] = CLEAR_SITE_DATA
        response.headers["cache-control"] = "no-store"
        return {"ok": True}


    @router.get("/auth/me", response_model=AuthUser)
    def me(
        request: Request,
        session: SessionData = Depends(deps.require_session),
        store: AuthStore = Depends(deps.get_auth_store),
    ) -> AuthUser:
        """Who the session cookie belongs to.

        `require_session` has already re-read the account this request (that re-read
        is what makes a deleted account stop working immediately), so normally there
        is nothing left to fetch. The lookup below is for a caller that supplies its
        own session dependency and therefore never populated the stash — it is
        guarded, because an unguarded repeat of this query is exactly how a store
        outage used to leave here as a 500.
        """
        user: User | None = getattr(request.state, "auth_user", None)
        if user is None:
            user = deps.lookup("account lookup", lambda: store.get_user_by_id(session.user_id))
        if user is None:
            # Session points at a since-deleted account — treat as unauthenticated.
            raise HTTPException(status_code=401, detail="account not found")
        return AuthUser(email=user.email, role=user.role)

    return router
