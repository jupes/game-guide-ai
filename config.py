"""
Centralized, env-overridable RAG tuning constants (02t.3).

This is the **single documented home** for every retrieval + generation tuning
knob. Each value reads from an environment variable (prefix ``RAG_``) with a
documented default and the rationale for that default. Override any of them via
the environment — or the repo-root ``.env`` (loaded below) — to tune answer
quality with **no code change or redeploy**.

It lives at the top level (not inside ``service`` or ``ingestion``) because both
packages import it, and ``ingestion`` is the lower layer: a config module in
``service`` would invert the ``service`` → ``ingestion`` dependency.
"""

from __future__ import annotations

import math
import os
from pathlib import Path
from typing import Literal

# --- .env loading ----------------------------------------------------------
# Mirror the repo-root .env into the environment (idempotent; never overrides an
# already-set variable) so these constants pick up local overrides regardless of
# which module imports config first. Mirrors the loader in ingestion/retrieval.py.
_ENV_PATH = Path(__file__).resolve().parent / ".env"
if _ENV_PATH.exists():
    for _line in _ENV_PATH.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _, _v = _line.partition("=")
            _v = _v.strip()
            # Strip one layer of matched surrounding quotes (standard .env syntax);
            # otherwise a quoted value like LANGFUSE_BASE_URL="https://..." keeps its
            # quotes and breaks consumers (e.g. the Langfuse OTEL endpoint URL).
            if len(_v) >= 2 and _v[0] == _v[-1] and _v[0] in ("'", '"'):
                _v = _v[1:-1]
            os.environ.setdefault(_k.strip(), _v)


def _int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


def _float(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _str(name: str, default: str) -> str:
    return os.environ.get(name, default)


def _seconds(name: str, default: float) -> float:
    """A timeout in seconds, rejected at import unless finite and positive:
    `float()` accepts "inf" and "nan", and either would quietly remove the
    bound the value exists to set."""
    value = _float(name, default)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite number of seconds above 0, got {value!r}")
    return value


#: The most output any provider call may ask for (agent-forge-harness-nz78). The
#: cost review put a 16k-token answer at 110-270 s, about 60 tokens a second
#: at the slow end, so 3,000 finish in some 50 s, inside one attempt's 60 s.
MAX_OUTPUT_TOKENS_CEILING = 3_000


def _output_tokens(name: str, default: int) -> int:
    """An output-token cap, rejected at import unless 1 to the ceiling: 0 or less
    breaks every call, and more lets an answer outlast its attempt's deadline,
    which bills it, fails it and leaves the turn uncounted."""
    value = _int(name, default)
    if not 1 <= value <= MAX_OUTPUT_TOKENS_CEILING:
        raise ValueError(f"{name} must be from 1 to {MAX_OUTPUT_TOKENS_CEILING} tokens, got {value!r}")
    return value


def _limit(name: str, default: int) -> int:
    """A per-account cap, rejected at import unless at least 1 (agent-forge-harness
    -531x): 0 or less would refuse every write from every account, which is an
    outage, not a limit. There is no ceiling — an operator raising a cap is
    never the unsafe direction (plan section 7: "a limit cannot be turned off,
    only raised")."""
    value = _int(name, default)
    if value < 1:
        raise ValueError(f"{name} must be a whole number of at least 1, got {value!r}")
    return value


SameSite = Literal["lax", "strict", "none"]
_SAMESITE_VALUES: tuple[SameSite, ...] = ("lax", "strict", "none")


def _samesite(name: str, default: SameSite) -> SameSite:
    """Read a SameSite policy, rejecting anything else at import.

    Browsers *ignore* an unrecognised SameSite value rather than erroring, so a
    typo would not fail anywhere — the cookie would just fall back to whatever
    the browser defaults to, quietly changing the CSRF posture this value exists
    to set. Validating here also gives the value a Literal type, which is what
    Starlette's `set_cookie` actually accepts.
    """
    raw = _str(name, default).strip().lower()
    for allowed in _SAMESITE_VALUES:
        if raw == allowed:
            return allowed
    raise ValueError(
        f"{name} must be one of {_SAMESITE_VALUES}, got {raw!r}"
    )


# Truthy set shared with service/tracing.py's RAG_TRACING parsing — boolean
# knobs across the service accept the same spellings.
_TRUTHY = {"1", "true", "yes", "on"}


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in _TRUTHY


# --- Retrieval (ingestion.retrieval) ---------------------------------------

# How many chunks the vector search returns per query before reranking + answer
# assembly. 10 balances recall against prompt size; the reranker trims further.
TOP_K: int = _int("RAG_TOP_K", 10)

# ipl gate threshold — **eval-only**: a *filtered* retrieval whose top-1 cosine
# distance exceeds this looks over-restricted, and `eval_golden.py --ipl-fallback`
# retries unfiltered past it. The A/B showed that fallback is net-harmful, so the
# LIVE SERVICE never uses it (the generic-entity stoplist in ingestion/retrieval.py
# is the production fix for filter over-restriction). 0.42 was tuned on the golden
# set. (Name kept stable for ingestion.retrieval / eval_golden importers.)
IPL_FALLBACK_DISTANCE: float = _float("RAG_FALLBACK_DISTANCE", 0.42)

# koz gate: the corpus is judged to plausibly contain an answer only when top-1
# cosine distance is within this bound; beyond it the service refuses rather than
# hallucinate. 0.50 was tuned on the golden set to separate answerable from
# out-of-corpus questions. (Name kept stable for existing importers.)
KOZ_ANSWERABLE_DISTANCE: float = _float("RAG_ANSWERABLE_DISTANCE", 0.50)

# Per-attempt timeout on the service's query-embeddings client
# (agent-forge-harness-xiu.2.3): how long one read, write or pool wait may block
# before the embed fails as a timeout. It used to be the SDK's 600 s with two
# SDK retries, so a silent provider held a /chat worker for about 30 minutes.
# One short query embeds in well under a second; 10 s leaves headroom for a slow
# provider, and ingestion/retrieval.py's two attempts end within
# 2 x (5 + 10) + 0.5 s of backoff = 30.5 s against a silent provider. The bound
# is per wait, not wall-clock: a provider that trickles bytes can outlast it.
# Read when the client is built, so a test can monkeypatch it.
EMBED_REQUEST_TIMEOUT_S: float = _seconds("RAG_EMBED_REQUEST_TIMEOUT_S", 10.0)
# Connect bound for the same client; 5 s is the OpenAI SDK's own default.
EMBED_CONNECT_TIMEOUT_S: float = _seconds("RAG_EMBED_CONNECT_TIMEOUT_S", 5.0)


# --- Generation / answer assembly (service) --------------------------------

# How many top chunks feed the LLM context and the cited Sources list. 5 keeps
# the prompt focused and citations legible while still covering the answer.
CONTEXT_TOP_N: int = _int("RAG_CONTEXT_TOP_N", 5)

# Max characters of each source's text shown as a display snippet. Full text
# still grounds the answer; this only trims the UI preview. 240 ≈ a few lines.
SNIPPET_MAX: int = _int("RAG_SNIPPET_MAX", 240)

# OpenAI chat model used for grounded answer generation. gpt-4o-mini is the
# cost/quality sweet spot for this RAG workload.
DEFAULT_MODEL: str = _str("RAG_DEFAULT_MODEL", "gpt-4o-mini")
# Hosted rollout requires per-account eligibility (xiu.5.6).
RAG_ADDITIVE_EVIDENCE: bool = _bool("RAG_ADDITIVE_EVIDENCE", False) and not os.environ.get("K_SERVICE")

# Sampling temperature for answer generation. 0.2 keeps answers faithful to the
# cited sources and largely deterministic while allowing minor phrasing
# variation; higher values drift away from the source text.
TEMPERATURE: float = _float("RAG_TEMPERATURE", 0.2)

# Per-attempt timeout on every generation provider client (agent-forge-harness-ihz):
# how long one read, write or pool wait may block, streamed or not, before the
# call fails as a timeout. /chat is synchronous, so a provider that stalls holds
# a worker thread for at most this long per attempt. 60 s lets a long answer
# finish, and service/generate.py's three attempts still end within
# 3 x (5 + 60) + 1.5 s of backoff = 196.5 s, under Cloud Run's 300 s request
# timeout (scripts/deploy.sh; pinned in service/tests/test_providers.py).
# Those bounds are per wait, so a provider that trickles a byte at a time would
# outlast them; the two added together are also each attempt's wall-clock
# deadline (agent-forge-harness-2bb, service/provider_deadline.py), which keeps
# that sum true whatever the provider sends.
LLM_REQUEST_TIMEOUT_S: float = _seconds("RAG_LLM_REQUEST_TIMEOUT_S", 60.0)
# Connect bound for the same clients; 5 s is the OpenAI SDK's own default.
LLM_CONNECT_TIMEOUT_S: float = _seconds("RAG_LLM_CONNECT_TIMEOUT_S", 5.0)

# Output cap (agent-forge-harness-nz78) that every factory-built client sends as
# max_tokens: the answer, the suggestions and the structuring calls alike.
# Without one the model's own maximum applied, and a long answer outlasted its
# attempt's deadline, was billed, retried and failed. Document generation keeps
# its own per-call 3,000 (C-1). A structuring payload cut short at the cap is not
# valid JSON, which the graph already degrades to no widget.
LLM_MAX_OUTPUT_TOKENS: int = _output_tokens("RAG_LLM_MAX_OUTPUT_TOKENS", 2_000)

# --- Chat history (service) -------------------------------------------------

# How many stored messages GET /conversations/{id}/messages returns per
# conversation (the most recent N, served oldest-first for display). Bounds the
# startup payload when the UI recalls a conversation; older messages stay in
# the DB, just unloaded. 50 ≈ 25 exchanges — beyond what a Q&A thread scrolls.
HISTORY_LIMIT: int = _int("RAG_HISTORY_LIMIT", 50)

# Max prior complete turns replayed as conversation memory in one answer; 0
# disables memory entirely. Stays 0 until the launch gates in the memory plan
# pass (ownership, deletion, injection suite, tracing suppression, retention).
HISTORY_WINDOW: int = _int("RAG_HISTORY_WINDOW", 0)

# Hard cap on estimated tokens of replayed memory turns. A turn that would
# cross the remaining budget is dropped rather than truncated.
HISTORY_TOKEN_BUDGET: int = _int("RAG_HISTORY_TOKEN_BUDGET", 2000)

# Max recent complete turns read from the store before budgeting, bounding the
# rows fetched even when a larger history exists.
HISTORY_QUERY_CAP: int = _int("RAG_HISTORY_QUERY_CAP", 12)

# Cap on prior-turn text appended to a detected follow-up's search query, so
# continuity helps retrieval without drowning the current prompt.
HISTORY_RETRIEVAL_HINT_CHARS: int = _int("RAG_HISTORY_RETRIEVAL_HINT_CHARS", 400)

# --- File attachments (service; swe1.6) ------------------------------------

# Max size (bytes) of an uploaded attachment's decoded content. base64 in the
# JSON body inflates the request ~33%; this caps the decoded file. 2 MB ≈ a
# long homebrew PDF.
ATTACHMENT_MAX_BYTES: int = _int("RAG_ATTACHMENT_MAX_BYTES", 2_000_000)

# Max characters of extracted attachment text injected into the RAG context.
# Bounds token cost (x5bz.3) — a big file must not blow up the prompt. ~6000
# chars ≈ 1500 tokens.
ATTACHMENT_MAX_CHARS: int = _int("RAG_ATTACHMENT_MAX_CHARS", 6000)

# Supported attachment extensions. Policy, not a tuning knob (config has no _set
# helper) — image OCR is out of scope (no OCR lib in the runtime).
ATTACHMENT_TYPES: frozenset[str] = frozenset({"txt", "md", "pdf"})

# --- Request bodies and API docs (service; agent-forge-harness-ust7) -------

#: The request-body ceiling's default and bounds. 1 MiB holds the largest
#: ordinary body, a /chat prompt at CHAT_TEXT_MAX_CHARS (100,000 code points,
#: at most about 600 KB of JSON), with room to spare. Below 64 KiB a legitimate
#: body would be refused; above 32 MiB, Cloud Run's own request limit, the
#: setting would bound nothing. `ui/nginx.conf` declares the same default.
DEFAULT_REQUEST_BODY_MAX_BYTES = 1024 * 1024
REQUEST_BODY_MAX_BYTES_FLOOR = 64 * 1024
REQUEST_BODY_MAX_BYTES_CEILING = 32 * 1024 * 1024


def _body_bytes(name: str, default: int) -> int:
    """A request-body ceiling, rejected at import unless inside the bounds: 0
    would refuse every body, and a huge value would remove the bound it sets."""
    value = _int(name, default)
    if not REQUEST_BODY_MAX_BYTES_FLOOR <= value <= REQUEST_BODY_MAX_BYTES_CEILING:
        raise ValueError(
            f"{name} must be from {REQUEST_BODY_MAX_BYTES_FLOOR} to {REQUEST_BODY_MAX_BYTES_CEILING} bytes,"
            f" got {value!r}"
        )
    return value


# Every request body except an upload's is refused with 413 above this many
# bytes, before any route reads it (service/body_limit.py, release review S1).
REQUEST_BODY_MAX_BYTES: int = _body_bytes("RAG_REQUEST_BODY_MAX_BYTES", DEFAULT_REQUEST_BODY_MAX_BYTES)

# /docs, /redoc and /openapi.json (release review S2): they list every route and
# its schema, and /docs loads a script from a CDN on the app's own origin. Off
# unless this is set, and never on Cloud Run, which sets K_SERVICE on every
# instance: a setting for a local run only.
API_DOCS_ENABLED: bool = _bool("RAG_API_DOCS_ENABLED", False) and not os.environ.get("K_SERVICE")

# Gated cross-encoder rerank in the live service (bo4 model, prose categories
# only via ingestion.rerank.should_rerank). OFF by default: it needs the
# `[rerank]` extra (torch — several hundred MB) and adds ~234ms per reranked
# query; the +6pt prose Hit@1 should be confirmed via a Langfuse experiment A/B
# before flipping this on in an environment.
RAG_RERANK: bool = _bool("RAG_RERANK", False)

# --- Auth / session (x5bz.2) -----------------------------------------------

# Server secret that signs session cookies (itsdangerous). Empty by default so
# a misconfigured prod fails loudly rather than signing with a guessable key —
# service startup asserts it is set when auth is enabled. Injected in Cloud Run
# from the `session-secret` Secret Manager entry (Checkpoint F).
SESSION_SECRET: str = _str("SESSION_SECRET", "")

# Session lifetime. A signed cookie can't be revoked server-side, so keep it
# modest; rotating SESSION_SECRET invalidates all sessions if needed.
SESSION_TTL_DAYS: int = _int("SESSION_TTL_DAYS", 14)

SESSION_COOKIE_NAME: str = _str("SESSION_COOKIE_NAME", "gga_session")

# Cookie hardening. `Secure` is forced on by default and must NOT be derived from
# the request scheme: Cloud Run terminates TLS and forwards HTTP, so scheme
# sniffing would see http and wrongly drop Secure. Set SESSION_COOKIE_SECURE=0
# only for local http dev. SameSite=Lax is the CSRF mitigation for the
# same-origin cookie-authed POSTs.
SESSION_COOKIE_SECURE: bool = _bool("SESSION_COOKIE_SECURE", True)
SESSION_COOKIE_SAMESITE: SameSite = _samesite("SESSION_COOKIE_SAMESITE", "lax")

# Default lifetime of a minted invite link (admin CLI --ttl-days overrides).
INVITE_TTL_DAYS: int = _int("INVITE_TTL_DAYS", 14)

# --- Sign in with Google (lvs7) ---------------------------------------------
# A server-side OpenID Connect authorization-code flow with PKCE: the browser only
# NAVIGATES to Google and back, so no Google script runs on our pages and the CSP
# and COOP stay as they are (docs/adr/google-sign-in.md). OFF unless all three of
# the first values are set and valid: every /auth/google route then answers 404.
#
# The client id is public (it is in the URL the browser visits). The client secret
# is a secret: Secret Manager in Cloud Run (scripts/deploy.sh --set-secrets), the
# git-ignored .env locally. It is read here only so service/google_oidc.py can put
# it in one token-exchange request body; it is never logged, echoed or put in a URL.
GOOGLE_OAUTH_CLIENT_ID: str = _str("GOOGLE_OAUTH_CLIENT_ID", "").strip()
GOOGLE_OAUTH_CLIENT_SECRET: str = _str("GOOGLE_OAUTH_CLIENT_SECRET", "").strip()
# Where Google sends the browser back: exactly <origin>/auth/google/callback, and the
# origin the testers browse (the flow cookie lives on it). Validated, without
# crashing the service, by service/google_oidc.py.
GOOGLE_OAUTH_REDIRECT_URI: str = _str("GOOGLE_OAUTH_REDIRECT_URI", "").strip()
# A bound on every call to Google. The client itself uses tighter, per-phase
# timeouts (service/google_oidc.py); this is the ceiling no phase may exceed.
GOOGLE_OAUTH_HTTP_TIMEOUT_S: float = _seconds("GOOGLE_OAUTH_HTTP_TIMEOUT_S", 10.0)


def _clock_skew(name: str, default: int) -> int:
    """How far an ID token's `iat` / `exp` may be off our clock, in seconds: 0 to
    120. Rejected at import, because a larger value quietly widens how long a
    stolen token stays acceptable."""
    value = _int(name, default)
    if not 0 <= value <= 120:
        raise ValueError(f"{name} must be from 0 to 120 seconds, got {value!r}")
    return value


GOOGLE_OAUTH_CLOCK_SKEW_S: int = _clock_skew("GOOGLE_OAUTH_CLOCK_SKEW_S", 60)
# The flow cookie carries state, nonce and the PKCE verifier between the start and the
# callback. A constant, not a variable: it is a name and a lifetime, not a tuning knob.
GOOGLE_FLOW_COOKIE_NAME: str = "gga_oidc"
GOOGLE_FLOW_TTL_S: int = 600

# --- Password hashing cost + capacity (x5bz.2) ------------------------------
# argon2id parameters. 64 MiB / t=3 / p=4 matches argon2-cffi's defaults and
# RFC 9106's interactive-login guidance. Declared explicitly because peak memory
# is ARGON2_MEMORY_KIB * MAX_CONCURRENT_HASHES and must be a reviewable number.
# Changing these does not invalidate existing hashes (params live in the hash).
ARGON2_TIME_COST: int = _int("ARGON2_TIME_COST", 3)
ARGON2_MEMORY_KIB: int = _int("ARGON2_MEMORY_KIB", 65536)  # 64 MiB per hash
ARGON2_PARALLELISM: int = _int("ARGON2_PARALLELISM", 4)

# How many argon2 operations may run at once. /auth/login hashes on EVERY
# attempt (including unknown emails), so without a cap a public endpoint could
# exhaust the instance's memory and get it killed. 2 * 64 MiB = 128 MiB peak,
# which fits comfortably in the 1 GiB the deploy requests. Keep this in sync
# with --memory / --concurrency in scripts/deploy.sh.
MAX_CONCURRENT_HASHES: int = _int("MAX_CONCURRENT_HASHES", 2)

# How long a request waits for a hashing slot before being shed as a 503.
# Bounded so overload fails fast instead of queueing until the request times out.
# Kept short: a waiting request still occupies one of the instance's
# --concurrency slots, so a long wait converts a hashing queue into request
# starvation. Rate limiting (below) is the primary defence; this is the backstop.
HASH_ACQUIRE_TIMEOUT_S: float = _float("HASH_ACQUIRE_TIMEOUT_S", 2.0)

# --- Auth rate limiting (x5bz.2) -------------------------------------------
# Attempt budgets for the unauthenticated auth endpoints, enforced BEFORE any
# argon2 work. Without them /auth/login accepts unlimited guesses and unlimited
# concurrent callers holding request slots. Per-instance and in-memory — with
# --max-instances N the effective ceiling is N x these numbers (see ratelimit.py).
AUTH_RATE_LIMIT_WINDOW_S: float = _float("AUTH_RATE_LIMIT_WINDOW_S", 300.0)  # 5 min
# Per account: the brute-force ceiling. 10 tries / 5 min is generous for a human
# who forgot their password and hopeless for a guessing attack.
AUTH_RATE_LIMIT_PER_ACCOUNT: int = _int("AUTH_RATE_LIMIT_PER_ACCOUNT", 10)
# Per source IP: looser, since a household/office shares an egress IP, but still
# far below what it takes to starve the instance's request slots.
AUTH_RATE_LIMIT_PER_SOURCE: int = _int("AUTH_RATE_LIMIT_PER_SOURCE", 30)

# --- Chat cost guard (x5bz.3) ----------------------------------------------
# Every /chat call spends the operator's OpenAI key. The $10 GCP budget
# kill-switch does NOT cover it — that detaches billing on the Cloud project,
# while tokens are billed by a separate vendor — so this is the only
# application-side bound on what a loop can spend.
#
# Keyed on the SESSION user id, not the client IP: testers are invited and
# known, so identity is the meaningful unit. Keying on IP would put a household
# behind one NAT on a single budget and hand anyone on a fresh address a new one.
CHAT_RATE_LIMIT_WINDOW_S: float = _float("CHAT_RATE_LIMIT_WINDOW_S", 3600.0)  # 1 hour
# 20 an hour is a question every three minutes sustained for an hour — beyond
# any real reading session, and it stops a runaway loop within a minute.
CHAT_RATE_LIMIT_PER_USER: int = _int("CHAT_RATE_LIMIT_PER_USER", 20)
# The pilot-wide ceiling, counted from metering.provider_attempts: every turn
# that reached a provider, answered or failed (agent-forge-harness-u2uj).
# Durable, shared across instances, and it survives the scale-to-zero that
# would reset an in-process daily count exactly when testers come back after a
# break. Resets at UTC midnight.
CHAT_DAILY_CAP: int = _int("CHAT_DAILY_CAP", 500)

# Per account (agent-forge-harness-u2uj): every operation billed to one account
# since UTC midnight -- chat turns, tool attempts and AI edits -- counted from
# the same ledger, so one account cannot spend the pilot's day and a
# failed-but-billed turn still counts. Checked before the pilot-wide cap. 0 (or
# less) refuses every turn: an operator lowers it, never disables it.
CHAT_ACCOUNT_DAILY_CAP: int = _int("CHAT_ACCOUNT_DAILY_CAP", 100)

# --- Workbench write throttle (agent-forge-harness-531x) -------------------
# Every Workbench mutation (campaigns, documents, versions, timeline, groups,
# tool results) has no throttle today: one script can fill the Cloud SQL disk
# (auto-increase never shrinks). This is the write-count half of the fix; the
# storage-byte caps are a separate change. Keyed on the SESSION user id (per
# account, never per IP) so switching campaigns, tabs or routes gains nothing:
# one account's budget is shared across all of them. Per-instance, in memory,
# like chat (x5bz.3) — the effective ceiling is this number x --max-instances.
WORKBENCH_WRITE_RATE_LIMIT_WINDOW_S: float = _float("WORKBENCH_WRITE_RATE_LIMIT_WINDOW_S", 3600.0)  # 1 hour
# 600 an hour is one commit every 6s for a full hour. Field commits (CANVAS-10)
# happen on blur or Ctrl+S, not on a timer, so an honest GM stays well below it;
# a script is stopped within about a minute. This bounds write RATE, not
# storage — the byte cap below is what bounds storage.
WORKBENCH_WRITE_RATE_LIMIT_PER_ACCOUNT: int = _int("WORKBENCH_WRITE_RATE_LIMIT_PER_ACCOUNT", 600)

# --- Reveal Stop budget (agent-forge-harness-1kg.7.2, ID-8) -----------------
# A Stop is a narrowing: it must not fail because autosaves spent the shared
# write budget above (X-3, REVEAL-16). It has its own bound instead, because
# every Stop writes an epoch update and at least one audit row while a session
# is live. 100 per 600 s is an hourly ceiling of 600, the shared budget's own, so
# the storage ceiling does not rise; a human, backoff included, never reaches it.
# Per account, per instance, like the write budget.
REVEAL_STOP_RATE_LIMIT_PER_ACCOUNT: int = _int("REVEAL_STOP_RATE_LIMIT_PER_ACCOUNT", 100)
REVEAL_STOP_RATE_LIMIT_WINDOW_S: float = _float("REVEAL_STOP_RATE_LIMIT_WINDOW_S", 600.0)

# --- Table snapshot read budget (agent-forge-harness-1kg.7.2 PR-2) ----------
# A table client polls `GET /table/snapshot` (RT-9). Each read is one
# transaction, so the entitled read has its own bound, keyed by the principal
# (an account id or a screen grant id, never a source address that a table
# sharing one egress would share). 120 a minute is two a second: a client that
# polls every few seconds stays far below it. Per instance, like the others.
TABLE_READ_RATE_LIMIT_PER_PRINCIPAL: int = _int("TABLE_READ_RATE_LIMIT_PER_PRINCIPAL", 120)
TABLE_READ_RATE_LIMIT_WINDOW_S: float = _float("TABLE_READ_RATE_LIMIT_WINDOW_S", 60.0)
TABLE_STREAMS_ENABLED: bool = _bool("WORKBENCH_TABLE_STREAMS_ENABLED", False)

# --- Per-account storage caps (agent-forge-harness-531x, PR-B) --------------
# The write throttle above bounds RATE; these bound STORAGE itself, so a
# script that stays under the rate limit cannot still fill the disk by running
# for a long time. Both are database-enforced (never per instance), and
# neither has an owner or admin override: a limit can only be raised, never
# switched off (plan section 7). An honest GM never approaches either.

#: How many campaigns one account may hold at once. Archived and concluded
#: campaigns count too — rows are never deleted, so excluding them would let an
#: archive-then-create loop get around this cap and, with it, every
#: per-campaign cap behind it (seats, groups, media). A hundred is far past
#: what an honest GM runs (fewer than ten).
WORKBENCH_CAMPAIGNS_PER_ACCOUNT_MAX: int = _limit("WORKBENCH_CAMPAIGNS_PER_ACCOUNT_MAX", 100)

#: The account's total stored document-and-version bytes (every campaign it
#: owns), measured as the UTF-8 length of the JSON each write stores — the one
#: number both the twin and PostgreSQL can compute identically, with no
#: de-TOAST read on every write (`service/document_store.py:measured_bytes`).
#: 256 MiB: a maximum-size stat block with a few versions is about 20 MB, and
#: honest campaigns are text-light.
WORKBENCH_DOCUMENT_BYTES_PER_ACCOUNT_MAX: int = _limit("WORKBENCH_DOCUMENT_BYTES_PER_ACCOUNT_MAX", 268_435_456)

# Across all of one owner's campaigns, including archived campaigns and
# uploads whose original bytes are still reserved. Defaults allow two full
# per-campaign media quotas. Each thumbnail and waveform has a separate size bound.
WORKBENCH_MEDIA_BYTES_PER_ACCOUNT_MAX: int = _limit("WORKBENCH_MEDIA_BYTES_PER_ACCOUNT_MAX", 1_000_000_000)
WORKBENCH_MEDIA_ASSETS_PER_ACCOUNT_MAX: int = _limit("WORKBENCH_MEDIA_ASSETS_PER_ACCOUNT_MAX", 1000)
WORKBENCH_IMPORT_BY_URL: bool = _bool("WORKBENCH_IMPORT_BY_URL", False)

# --- GM tools (agent-forge-harness-1kg.4.1) -----------------------------------

# The GM tools this deployment runs, as comma-separated registry ids ("npc,loot").
# Empty, the default, runs none: every tool answers 409 tool_disabled. Setting it
# in production needs E-8's owner-chosen limits, the tool's 1kg.4.6 threshold
# and the SEC-39 terms record first. An id the registry does not know fails
# startup (service/tool_invocations.py parses both variables).
WORKBENCH_ENABLED_TOOLS: str = _str("WORKBENCH_ENABLED_TOOLS", "")
# AI document edits are enabled independently of Workbench tools.
WORKBENCH_AI_EDITS_ENABLED: bool = _bool("WORKBENCH_AI_EDITS_ENABLED", False)
# The registry capabilities switched on ("image_generation"). Empty by default;
# portrait and map are paid under D-3, so image_generation stays unset in
# production until yje.4.1's entitlement gate covers them.
WORKBENCH_CAPABILITIES: str = _str("WORKBENCH_CAPABILITIES", "")
# How many X-Forwarded-For entries our OWN infrastructure appends. X-Forwarded-For
# is caller-writable — Google preserves what the client sent and appends to it —
# so the source key is taken from the right-hand (trusted) end of the chain, this
# many entries in, and everything to its left is ignored. The default of 0 trusts
# nothing in the header and keys on the peer address; deployments behind a proxy
# MUST set it (scripts/deploy.sh sets 1 for Cloud Run's run.app front end; use 2
# behind an external HTTPS load balancer) or every caller collapses into one
# shared bucket. Getting it too HIGH is the unsafe direction: it starts trusting
# caller-supplied entries. See service/ratelimit.py:client_source.
AUTH_TRUSTED_PROXY_HOPS: int = _int("AUTH_TRUSTED_PROXY_HOPS", 0)
