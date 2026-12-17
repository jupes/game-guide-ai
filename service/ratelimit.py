"""
Rate limiting for the unauthenticated auth endpoints (x5bz.2).

The hashing semaphore bounds *memory*, but it does not bound *attempts*: without
this, `/auth/login` accepts unlimited guesses (brute force) and unlimited
concurrent callers, each of which can sit holding a request slot while it waits
for a hashing slot — modest sustained traffic starves the instance long before
any password is cracked. OWASP's Authentication Cheat Sheet calls for limiting
failed attempts; this is that limit, applied *before* any argon2 work happens.

Two keys are checked per attempt, and both must pass:

- **account** (the submitted email) — stops one account being ground down, no
  matter how many sources the attempts come from.
- **source** (client IP, read only from a *trusted* proxy hop — see
  `client_source`) — stops one source spraying many accounts, and is what
  actually protects the request slots.

Deliberate limitations, stated rather than implied:

- **Per-instance, in memory.** Cloud Run may run up to `--max-instances`, so the
  effective ceiling is that multiple. For a closed pilot with 2 instances that is
  fine; a shared store (Redis/DB) is the answer if this ever needs to be exact.
- **Not a lockout.** Counters decay with the window, so a throttled legitimate
  user recovers on their own instead of needing an admin.
"""

from __future__ import annotations

import ipaddress
import math
import threading
import time
from collections import OrderedDict, deque

import config


class RateLimited(Exception):
    """Too many attempts for this key. `retry_after` is whole seconds."""

    def __init__(self, retry_after: int):
        super().__init__(f"rate limited; retry in {retry_after}s")
        self.retry_after = retry_after


class SlidingWindowLimiter:
    """Fixed attempt budget over a sliding time window, per key.

    The key table is itself capped (`max_keys`, LRU-evicted): an attacker
    supplying a fresh email or spoofed source per request must not be able to
    grow the limiter into the memory problem it exists to prevent.
    """

    def __init__(self, limit: int, window_seconds: float, max_keys: int = 10_000):
        # These are env-derived, so a typo must fail loudly at startup rather
        # than silently disabling the control: a window <= 0 expires every hit
        # immediately (no throttling at all) and a limit < 1 can never be
        # satisfied. Refusing to construct is the fail-closed choice — the
        # container will not start with a rate limiter that does not limit.
        if limit < 1:
            raise ValueError(f"rate-limit `limit` must be >= 1, got {limit!r}")
        # `isfinite` first: nan fails EVERY comparison, so `<= 0` waves it
        # through, and inf passes too. Both survive to the retry_after
        # arithmetic, where int() of a nan/inf raises — turning /auth/login into
        # a 500 on the second attempt. A comparison alone is not a range check.
        if not math.isfinite(window_seconds) or window_seconds <= 0:
            raise ValueError(
                f"rate-limit `window_seconds` must be a finite number > 0, "
                f"got {window_seconds!r}"
            )
        if max_keys < 1:
            raise ValueError(f"rate-limit `max_keys` must be >= 1, got {max_keys!r}")
        self._limit = limit
        self._window = window_seconds
        self._max_keys = max_keys
        self._hits: OrderedDict[str, deque[float]] = OrderedDict()
        self._lock = threading.Lock()

    def check(self, key: str, *, now: float | None = None) -> None:
        """Record an attempt for `key`, or raise RateLimited without recording."""
        now = time.monotonic() if now is None else now
        with self._lock:
            hits = self._hits.get(key)
            if hits is None:
                hits = deque()
                self._hits[key] = hits
            self._hits.move_to_end(key)

            while hits and self._expired(hits[0], now):
                hits.popleft()

            if len(hits) >= self._limit:
                # Free again once the oldest hit leaves the window. The float
                # expiry test can disagree with the arithmetic estimate by one
                # ulp (22.72 - 10 < 12.72), so nudge the estimate up until the
                # same helper agrees. The ceiling stops the loop when adding a
                # whole second no longer changes `now`.
                retry_after = max(1, int(hits[0] + self._window - now) + 1)
                ceiling = math.ceil(self._window) + 1
                while retry_after < ceiling and not self._expired(hits[0], now + retry_after):
                    retry_after += 1
                raise RateLimited(retry_after)

            hits.append(now)
            self._evict_locked()

    def _expired(self, hit: float, now: float) -> bool:
        return hit <= now - self._window

    def _evict_locked(self) -> None:
        while len(self._hits) > self._max_keys:
            self._hits.popitem(last=False)  # oldest-touched key

    def reset(self) -> None:
        """Drop all state (tests; also the natural 'forget everything' hook)."""
        with self._lock:
            self._hits.clear()


def _build(limit: int, window_seconds: float, env_name: str, window_env: str) -> SlidingWindowLimiter:
    """Construct a limiter, naming the offending env vars if the values are bad.

    The window is a parameter rather than read from `config` here: this builds
    limiters for two different controls (auth attempts, chat requests) whose
    windows differ by an order of magnitude, and a hardcoded one would silently
    give a caller the other control's window.
    """
    try:
        return SlidingWindowLimiter(limit=limit, window_seconds=window_seconds)
    except ValueError as exc:
        raise ValueError(
            f"invalid rate-limit configuration ({env_name} / {window_env}): {exc}"
        ) from exc


# One limiter per dimension. Sizing: the account limit is the brute-force
# ceiling; the source limit is deliberately looser (a household or office can
# share an egress IP) but still far below what it takes to starve request slots.
account_limiter = _build(
    config.AUTH_RATE_LIMIT_PER_ACCOUNT, config.AUTH_RATE_LIMIT_WINDOW_S,
    "AUTH_RATE_LIMIT_PER_ACCOUNT", "AUTH_RATE_LIMIT_WINDOW_S",
)
source_limiter = _build(
    config.AUTH_RATE_LIMIT_PER_SOURCE, config.AUTH_RATE_LIMIT_WINDOW_S,
    "AUTH_RATE_LIMIT_PER_SOURCE", "AUTH_RATE_LIMIT_WINDOW_S",
)
# Sign in with Google's own source budget (lvs7, Critic C-3). Same numbers as
# `source_limiter` and no new variable, but a SEPARATE table: the start route and
# the callback can be driven cross-site with no user action (an <img src> is
# enough), so if they spent the login budget, a page could lock one IP out of
# password sign-in, a whole school or office NAT included.
google_source_limiter = _build(
    config.AUTH_RATE_LIMIT_PER_SOURCE, config.AUTH_RATE_LIMIT_WINDOW_S,
    "AUTH_RATE_LIMIT_PER_SOURCE", "AUTH_RATE_LIMIT_WINDOW_S",
)

# The chat budget (x5bz.3) is a cost control, not an abuse control: the caller is
# already authenticated and invited, so one limiter keyed on identity is the
# whole story. Same class, a much longer window.
chat_user_limiter = _build(
    config.CHAT_RATE_LIMIT_PER_USER, config.CHAT_RATE_LIMIT_WINDOW_S,
    "CHAT_RATE_LIMIT_PER_USER", "CHAT_RATE_LIMIT_WINDOW_S",
)

# The Workbench write throttle (agent-forge-harness-531x) is a storage-abuse
# control, not a cost control: keyed on the account, shared across every
# campaign, tab and route so switching any of them gains nothing.
workbench_write_limiter = _build(
    config.WORKBENCH_WRITE_RATE_LIMIT_PER_ACCOUNT, config.WORKBENCH_WRITE_RATE_LIMIT_WINDOW_S,
    "WORKBENCH_WRITE_RATE_LIMIT_PER_ACCOUNT", "WORKBENCH_WRITE_RATE_LIMIT_WINDOW_S",
)

# The reveal Stop's own budget (agent-forge-harness-1kg.7.2, ID-8): the same shape
# as the write throttle, a separate table, so a Stop is never refused for the
# autosaves that spent the shared one.
reveal_stop_limiter = _build(
    config.REVEAL_STOP_RATE_LIMIT_PER_ACCOUNT, config.REVEAL_STOP_RATE_LIMIT_WINDOW_S,
    "REVEAL_STOP_RATE_LIMIT_PER_ACCOUNT", "REVEAL_STOP_RATE_LIMIT_WINDOW_S",
)

# The entitled table read's budget (agent-forge-harness-1kg.7.2 PR-2): keyed by
# the table principal, so a screen and an account never share a key.
table_read_limiter = _build(
    config.TABLE_READ_RATE_LIMIT_PER_PRINCIPAL, config.TABLE_READ_RATE_LIMIT_WINDOW_S,
    "TABLE_READ_RATE_LIMIT_PER_PRINCIPAL", "TABLE_READ_RATE_LIMIT_WINDOW_S",
)

if config.AUTH_TRUSTED_PROXY_HOPS < 0:
    raise ValueError(
        f"AUTH_TRUSTED_PROXY_HOPS must be >= 0, got {config.AUTH_TRUSTED_PROXY_HOPS!r}"
    )


def reset_all() -> None:
    account_limiter.reset()
    source_limiter.reset()
    google_source_limiter.reset()
    chat_user_limiter.reset()
    workbench_write_limiter.reset()
    reveal_stop_limiter.reset()
    table_read_limiter.reset()


def check_workbench_write(user_id: int) -> None:
    """Spend one write from `user_id`'s Workbench budget, or raise `RateLimited`."""
    workbench_write_limiter.check(str(user_id))


def check_reveal_stop(user_id: int) -> None:
    """Spend one Stop from `user_id`'s narrowing budget, or raise `RateLimited`."""
    reveal_stop_limiter.check(str(user_id))


def check_table_read(principal_key: str) -> None:
    """Spend one entitled read from `principal_key`'s budget, or raise `RateLimited`."""
    table_read_limiter.check(principal_key)


# An IPv6 address in text form is at most 45 characters; anything longer is not
# an address, and accepting it would let a caller inflate the key table.
_MAX_SOURCE_LEN = 64


def _parse_ip(raw: str) -> str | None:
    """Normalize one X-Forwarded-For / peer entry to a canonical IP, or None.

    Normalizing (rather than using the raw text) matters: `::1`, `0:0:0:0:0:0:0:1`
    and `[::1]:443` are the same caller, and treating them as three keys would
    hand an attacker three budgets.
    """
    candidate = raw.strip()
    if not candidate or len(candidate) > _MAX_SOURCE_LEN:
        return None
    if candidate.startswith("["):  # [2001:db8::1]:443
        candidate = candidate[1:].partition("]")[0]
    elif candidate.count(":") == 1:  # 203.0.113.7:443 (a bare IPv6 has >1 colon)
        candidate = candidate.rpartition(":")[0]
    try:
        return ipaddress.ip_address(candidate).compressed
    except ValueError:
        return None


def release_proxy_observation(request) -> dict[str, int | bool] | None:
    """Count entries added to CI's two documentation addresses.

    This diagnostic never changes the trusted hop setting or returns addresses.
    Only a sender that knows the exact prefix it sent can interpret the count.
    Unexpected or ambiguous chains provide no evidence.
    """
    fields = request.headers.getlist("x-forwarded-for")
    if len(fields) != 1 or len(fields[0]) > 256:
        return None
    parts = [p.strip() for p in fields[0].split(",")]
    if len(parts) not in (3, 4) or parts[:2] != ["192.0.2.81", "198.51.100.82"]:
        return None
    try:
        appended = [ipaddress.ip_address(p) for p in parts[2:]]
    except ValueError:
        return None
    if any(not ip.is_global or ip.is_multicast for ip in appended) or len(set(appended)) != len(appended):
        return None
    hops = len(appended)
    selected = config.AUTH_TRUSTED_PROXY_HOPS == hops and client_source(request) == appended[0].compressed
    return {"hops": hops, "selected": selected}


def client_source(request) -> str:
    """Caller identity for throttling, taken only from a **trusted** hop.

    `X-Forwarded-For` is caller-writable: Google's front end *preserves* whatever
    the client sent and *appends* its own observation, and the docs are explicit
    that the client-supplied part is unverified. Reading the leftmost entry —
    the intuitive "original client" — therefore reads attacker-controlled text,
    and an attacker who rotates it gets a fresh budget every request, which is
    exactly the throttle this module exists to apply.

    So the header is parsed from the RIGHT instead, and only when we know how
    many entries our own infrastructure appended:

    - `AUTH_TRUSTED_PROXY_HOPS = 0` (default) — trust nothing in the header; key
      on the peer address. Correct for direct/local serving.
    - `= 1` — one trusted hop appended the caller's address (Cloud Run's default
      run.app front end). Set by `scripts/deploy.sh`.
    - `= 2` — an external HTTPS load balancer in front of Cloud Run.

    Entries left of the trusted hops are ignored no matter what they contain, and
    the chosen value must parse as an IP address or we fall back to the peer.
    Ingress must also be restricted to that infrastructure (see
    `docs/deploy-gcp.md`), or a caller could reach the service directly and
    become the "trusted" hop themselves.
    """
    hops = config.AUTH_TRUSTED_PROXY_HOPS
    if hops > 0:
        chain = [p for p in request.headers.get("x-forwarded-for", "").split(",") if p.strip()]
        # Fewer entries than trusted hops ⇒ our proxies did not write this
        # header, so none of it is trustworthy.
        if len(chain) >= hops:
            source = _parse_ip(chain[-hops])
            if source is not None:
                return source
    client = getattr(request, "client", None)
    return _parse_ip(getattr(client, "host", "") or "") or "unknown"


def check_auth_attempt(request, account: str) -> None:
    """Throttle one auth attempt, or raise RateLimited. Call BEFORE hashing."""
    source_limiter.check(client_source(request))
    account_limiter.check(account.strip().lower())


def check_auth_source(request) -> None:
    """Spend one token of this source's Sign in with Google budget, or raise
    RateLimited. Source only, on its own table (`google_source_limiter`): there
    is no account to key on before the caller has proved a Google identity, and a
    constant account key would turn the per-account budget into one global bucket
    for every Google start."""
    google_source_limiter.check(client_source(request))


def check_chat_request(user_id: int) -> None:
    """Spend one of this tester's chat budget, or raise RateLimited.

    Only the authenticated user id is keyed — unlike the auth endpoints, there is
    no second source dimension. An authenticated caller cannot rotate their
    identity the way an anonymous one rotates addresses, so the IP adds no
    protection here and would only split one person's budget across networks.
    """
    chat_user_limiter.check(str(user_id))
