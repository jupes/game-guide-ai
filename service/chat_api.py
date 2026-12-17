"""Ordinary chat request, quota checks, provider routing, and turn persistence."""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal, Protocol
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError

import config
from ingestion.retrieval import EmbeddingUnavailableError

from . import conversation_history_api, gcp_logging, usage_capture
from .attachments import cap_text
from .db import Database
from .evidence import RetrievalStageError
from .history import MessageStore
from .memory import MemoryEnvelope, budget_memory, build_retrieval_query, complete_turns
from .metrics import BooleanMetricPoint, MetricLabels, MetricsSink, record_response_preferences, record_safely
from .model_catalog import (
    CATALOG,
    CATALOG_REVISION,
    DEFAULT_ALIAS,
    PRE_D9_CATALOG_REVISION,
    PUBLIC_MODELS,
    ModelProfile,
    get_profile,
    get_profile_by_public_id,
    public_model_id,
)
from .models import DEFAULT_RESPONSE_PREFERENCES, ChatRequest, ChatResponse, RoutingInfo, SuggestionsRoutingInfo
from .provider_deadline import begin_turn, end_turn
from .rag import RagService
from .ratelimit import RateLimited, check_chat_request, client_source
from .session import SessionData
from .timeline_store import TimelineStore, new_entry_id
from .usage_ledger import UsageDayReader
from .workbench_api import SessionDependency, check_same_origin
from .workbench_contracts import CHAT_TEXT_MAX_CHARS, CONTRACT_VERSION, check_plain_text

# Preserve the logger used by the installed route and its existing log filters.
log = logging.getLogger("service.app")

# The base SDK class covers typed failures from the LangChain wrapper as well.


try:
    import openai

    # OpenAIError, not just APIError: ContentFilterFinishReasonError (raised
    # by the LangChain wrapper on a content-filtered finish_reason) inherits
    # OpenAIError directly, not APIError -- narrower scope would let it fall
    # through to the generic 500 handler instead of the D4 mapping below.
    _LLM_ERRORS: tuple[type[BaseException], ...] = (openai.OpenAIError,)
except Exception:  # pragma: no cover - openai always present in service image
    _LLM_ERRORS = ()


# Normalized LLM error category -> (HTTP status, retryable). See the plan's
# "Error and status contract" (D4).
# conversation_strategy_mismatch (409) and budget/daily-cap (429) are handled
# directly at their own raise sites (claim_conversation_strategy's caller,
# _enforce_daily_cap/_throttle_chat) -- not through this table, since neither
# originates as an openai SDK exception.
ERROR_STATUS: dict[str, tuple[int, bool]] = {
    "rate_limit": (429, True),
    "content_filter": (422, False),
    "invalid_request": (422, False),
    "authentication": (502, False),
    "quota": (502, False),
    "timeout": (502, True),
    "upstream_unavailable": (502, True),
    "unknown": (502, True),
}

# Human-readable message per category, exposed alongside the machine-readable
# category/retryable pair in the 4xx/5xx response body — the UI switches on
# `category`, not this string (which may still be shown to a tester).
_ERROR_DETAIL: dict[str, str] = {
    "rate_limit": "the model provider is rate-limiting requests; retry shortly",
    "content_filter": "the request was refused by the model provider's content policy",
    "invalid_request": "the request was rejected as invalid",
    "authentication": "the model provider rejected our credentials",
    "quota": "the model provider account has no remaining quota",
    "timeout": "the model provider timed out",
    "upstream_unavailable": "the model provider is temporarily unavailable",
    "unknown": "an unexpected upstream error occurred",
}


def _retrieval_stage_error(exc: RetrievalStageError) -> HTTPException:
    """The /chat answer to a typed retrieval-stage fault.

    A request the provider refused as invalid (an over-long prompt the
    embeddings API rejects, say) keeps the D4 `invalid_request` 422: retrying
    cannot help, so a 503 "try again" would be false. Any other embed fault is
    the embedding backend's 503, and any other stage the retrieval backend's.
    Never the cause's `Retry-After`: the 429 belonged to a provider call the
    client did not make."""
    if exc.outcome == "rejected":
        status_code, retryable = ERROR_STATUS["invalid_request"]
        return HTTPException(status_code=status_code, detail={
            "category": "invalid_request", "retryable": retryable, "message": _ERROR_DETAIL["invalid_request"],
        })
    if exc.stage == "embed":
        return HTTPException(status_code=503, detail="embedding backend unavailable")
    return HTTPException(status_code=503, detail="retrieval backend unavailable")


def normalize_llm_error(exc: BaseException) -> str:
    """Map an openai SDK exception (or anything else that reaches the /chat
    handler's LLM-error branch) to one of ERROR_STATUS's bounded categories.
    Order matters: APITimeoutError is a subclass of APIConnectionError, so it
    must be checked first or every timeout would classify as the broader
    upstream_unavailable category instead of the more specific, retryable
    timeout one (same status/retryable pair today, but a real distinction —
    see the plan's rationale for keeping them separate categories)."""
    if isinstance(exc, openai.RateLimitError):
        return "rate_limit"
    if isinstance(exc, openai.ContentFilterFinishReasonError):
        return "content_filter"
    if isinstance(exc, (openai.BadRequestError, openai.UnprocessableEntityError)):
        return "invalid_request"
    if isinstance(exc, openai.AuthenticationError):
        return "authentication"
    if isinstance(exc, openai.PermissionDeniedError):
        return "quota"
    if isinstance(exc, openai.APITimeoutError):
        return "timeout"
    if isinstance(exc, (openai.APIConnectionError, openai.InternalServerError)):
        return "upstream_unavailable"
    return "unknown"


class RoutingStore(Protocol):
    def __call__[T](self, call: Callable[[], T], /) -> T: ...


@dataclass(frozen=True)
class ChatDeps:
    require_session: SessionDependency
    get_service: Callable[[], RagService]
    get_message_store: Callable[[], MessageStore | None]
    get_metrics_sink: Callable[..., MetricsSink | Awaitable[MetricsSink]]
    get_timeline_store: Callable[[], TimelineStore | None]
    get_timeline_database: Callable[[], Database | None]
    get_usage_day: Callable[[], UsageDayReader | None]
    require_json: Callable[[Request], None]
    routing_store: RoutingStore
    db_errors: tuple[type[BaseException], ...]


def _persist_turn(
    store: MessageStore | None, conversation_id: str | None,
    mode: str, prompt: str, answer: str,
    suggestions: list[dict[str, Any]] | None = None,
) -> tuple[int | None, int | None]:
    """Save both history rows atomically. A generated answer is still served
    if the history write fails. The typed timeline links any saved row IDs."""
    if store is None or conversation_id is None:
        return None, None
    try:
        return store.append_exchange(conversation_id, mode, prompt, answer, suggestions=suggestions)
    except Exception as exc:
        log.warning(
            "history write failed (mode=%s): %s", mode, type(exc).__name__,
        )
        return None, None


#: What `/chat` answered, under the names `ChatAnswer` keeps it by. `text` is
#: `resp.answer` and `created_at` is minted: `ChatResponse` has no time.
_ANSWER_FIELDS = {
    "answerable", "sources", "suggestions", "routing", "suggestions_routing", "spell_content", "stat_block",
}


def _record_timeline_entry(
    timeline: TimelineStore | None, tdb: Database | None, *,
    conversation_id: str, owner_id: int, req: ChatRequest, resp: ChatResponse,
    user_message_id: int | None, assistant_message_id: int | None,
) -> None:
    """Best-effort: the answered turn as one typed timeline entry (1kg.4.2).

    The posture of `_persist_turn`, and for the same reason: an answer must
    never fail because a record of it did. The call sits inside `chat()`'s
    `try:`, so this catch-all is load-bearing — without it a failure here
    would be answered as a 500. It runs only once `svc.answer` has returned
    and the paired message write has been attempted, on one short transaction of its own,
    and makes no provider call. A turn it cannot write — the contract bounds
    what `/chat`'s own models do not — is served by the legacy adapter from its
    rows instead.

    The log line is content-free: the exception's TYPE, never its message,
    which can quote a statement and with it the prompt or the answer (X-7).
    """
    if timeline is None or tdb is None:
        return
    try:
        created_at = datetime.now(UTC)
        answer = resp.model_dump(mode="json", include=_ANSWER_FIELDS)
        entry = {
            "schema_version": CONTRACT_VERSION, "entry_kind": "chat", "entry_id": new_entry_id(),
            "created_at": created_at, "mode": req.mode.value, "prompt": req.prompt,
            "answer": {**answer, "text": resp.answer, "created_at": created_at},
        }
        with tdb.transaction() as unit:
            timeline.append(
                unit, conversation_id, entry, created_at, owner_id=owner_id,
                user_message_id=user_message_id, assistant_message_id=assistant_message_id,
            )
    except Exception as exc:
        log.warning(
            "timeline entry write failed (mode=%s): %s", req.mode.value, type(exc).__name__,
        )


def _fetch_attachment_context(
    store: MessageStore | None, conversation_id: str | None,
) -> tuple[str | None, str | None]:
    """Best-effort: join a conversation's stored attachment texts for the RAG
    prompt. Mirrors `_persist_turn` — a fetch failure must never fail the chat
    answer (deliberately swallowed, not the _DB_ERRORS → 503 taxonomy)."""
    if store is None or conversation_id is None:
        return None, None
    try:
        attachments = store.attachments_for(conversation_id)
    except Exception as exc:
        log.warning("attachment fetch failed (error=%s)", type(exc).__name__)
        return None, None
    if not attachments:
        return None, None
    context = cap_text("\n\n".join(a.extracted_text for a in attachments), max(0, config.ATTACHMENT_MAX_CHARS))
    label = ", ".join(a.filename for a in attachments)
    return context, label


def _fetch_memory(
    store: MessageStore | None,
    requested_conversation_id: str | None,
    conversation_id: str,
    req: ChatRequest,
) -> tuple[MemoryEnvelope | None, str | None]:
    """Best-effort recent-turn memory for one turn, plus a follow-up retrieval query.

    Scoping: only the conversation that authorize_conversation just claimed
    for this session's user is read, and only complete turns of the request's
    own mode are replayed — a GM turn never reaches Sage/Rules/Spell or vice
    versa. A request that carried no conversation id was minted fresh this
    turn, so there is nothing to read and the store is not touched. A read
    failure (for example store.recent() raising ValueError on a legacy row
    with an unknown mode) answers the turn statelessly instead of failing it.

    The retrieval hint comes from the newest complete turn even when the token
    budget excluded it from memory: the hint has its own character cap. Returns
    (None, None) when there are no turns to replay or hint from.
    """
    if (
        config.HISTORY_WINDOW <= 0
        or store is None
        or requested_conversation_id is None
    ):
        return None, None
    try:
        limit = 2 * max(config.HISTORY_QUERY_CAP, config.HISTORY_WINDOW)
        messages = store.recent(conversation_id, limit)
        turns = complete_turns(messages, mode=req.mode.value, current_prompt=req.prompt)
        if not turns:
            return None, None
        envelope = budget_memory(
            turns,
            window=config.HISTORY_WINDOW,
            token_budget=config.HISTORY_TOKEN_BUDGET,
        )
        memory = envelope if envelope.recent_turns else None
        query = build_retrieval_query(
            req.prompt,
            turns[-1],
            hint_chars=config.HISTORY_RETRIEVAL_HINT_CHARS,
        )
        retrieval_query = None if query == req.prompt else query
        log.debug(
            "conversation memory read (turns=%d, estimated_tokens=%d)",
            len(envelope.recent_turns), envelope.estimated_tokens,
        )
        return memory, retrieval_query
    except Exception as exc:
        log.warning("conversation memory read failed (error=%s)", type(exc).__name__)
        return None, None


#: Marks a 429 as the CHAT limiter's, the way AUTH_THROTTLE_HEADER does for auth.
#: Cloud Run emits its own 429 when no instance is available, so the status code
#: alone proves nothing. The value also says WHICH control fired, because "slow
#: down" and "the day's budget is gone" need different words in the UI.
CHAT_THROTTLE_HEADER = "X-Chat-Throttled"


def _refuse_unstorable_prompt(prompt: str) -> None:
    """Bead 5mj: the prompt is stored text, so it takes the one rule
    (`check_plain_text`). It is persisted to PostgreSQL `text` and `jsonb`, which
    refuse U+0000, so an unrefused NUL was a provider call paid for and then a
    write that failed; a bidi override is stored text that reads differently
    from how it is stored. Raised as a validation error that carries no `input`,
    so the application's one handler (`workbench_api.handle_validation_error`)
    answers FastAPI's default 422 list with nothing of the prompt in it: the
    field, never the value."""
    try:
        check_plain_text(prompt)
    except ValueError as refused:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("body", "prompt"), "msg": f"Value error, {refused}"}]
        ) from None


def _throttle_chat(request: Request, user_id: int) -> None:
    """Spend one chat request from this tester's budget, or 429."""
    try:
        check_chat_request(user_id)
    except RateLimited as exc:
        # Same reasoning as _throttle_auth: log the DERIVED source so the
        # trusted-hop configuration can be confirmed from outside.
        source = client_source(request)
        if not gcp_logging.emit(
            "WARNING", "chat request throttled", request,
            source=source, user_id=user_id, retry_after=exc.retry_after,
        ):
            log.warning(
                "chat request throttled (user_id=%s, source=%s, retry_after=%ss)",
                user_id, source, exc.retry_after,
            )
        raise HTTPException(
            status_code=429,
            detail="You're asking faster than the tavern can pour. Try again shortly.",
            headers={
                "Retry-After": str(exc.retry_after),
                CHAT_THROTTLE_HEADER: "user",
            },
        ) from exc


#: The per-account cap's refusal. Distinct wording
#: from the pilot-wide one below, since the UI needs different words for "your
#: own budget is gone" and "the pilot's shared budget is gone" (D-9: neither
#: names a model, an alias or a provider).
ACCOUNT_CAP_DETAIL: Final = "You have spent today's question limit. It resets overnight."


def _enforce_daily_caps(day: UsageDayReader | None, account_id: int) -> None:
    """Refuse once this account, or the pilot, has spent its question budget for
    the day.

    A chat turn that reached a provider counts once, including failures. The
    pilot total also includes every admitted Workbench tool or AI edit attempt.
    Read both counts from durable records before starting provider work.
    A refusal never names a model, alias or provider (D-9).

    **Fails closed**, in the style of `_conversation_lookup`: a count that
    cannot be read becomes a 503, never an allowed request. The alternative —
    letting the call through when the database hiccups — makes the ceiling
    optional at precisely the moment nobody is watching.

    `day is None` means no database is configured at all (local dev). There is
    nothing to count and nothing to bill against a shared key, so there is no
    cap. No role exemption — the account most likely to run up a bill by
    accident is the one being used to test.
    """
    if day is None:
        return
    try:
        count = day.for_account(account_id, now=usage_capture.ledger_clock())
    except Exception as exc:
        log.warning("daily cap check failed (error=%s)", type(exc).__name__)
        raise HTTPException(
            status_code=503, detail="usage backend unavailable"
        ) from exc
    if count.account_operations >= config.CHAT_ACCOUNT_DAILY_CAP:
        log.warning(
            "account daily chat cap reached (account=%s, %s/%s)",
            account_id, count.account_operations, config.CHAT_ACCOUNT_DAILY_CAP,
        )
        raise HTTPException(
            status_code=429, detail=ACCOUNT_CAP_DETAIL, headers={CHAT_THROTTLE_HEADER: "account"},
        )
    if count.pilot_operations < config.CHAT_DAILY_CAP:
        return
    log.warning("daily chat cap reached (%s/%s)", count.pilot_operations, config.CHAT_DAILY_CAP)
    raise HTTPException(
        status_code=429,
        detail="The tavern is closed for today — the daily question limit is spent.",
        headers={CHAT_THROTTLE_HEADER: "daily"},
    )


def _pre_d9_binding(
    store: MessageStore | None, conversation_id: str, alias: str,
) -> ModelProfile | None:
    """The enabled profile this conversation was bound to by naming `alias`
    itself, before D-9 (a6o), or None. Such a client keeps sending the alias it
    bound by; honouring it tells the caller nothing they did not tell the
    server. A binding made since D-9 never counts, or a caller could bind one
    through a public id and then test aliases against it."""
    if store is None:
        return None
    if store.conversation_binding(conversation_id) != ("manual", alias, PRE_D9_CATALOG_REVISION):
        return None
    return get_profile(alias)


# justification: FastAPI's openapi_extra is an untyped JSON dict.
def _documented_body(model: type[BaseModel]) -> dict[str, Any]:
    """Document a manually read body, including its request-only preferences."""
    schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
    definitions = schema.pop("$defs", {})
    # ChatMode is already published through ChatResponse. Preferences only
    # occur in this request, so inline their schema rather than use a missing component.
    if "ResponsePreferences" in definitions:
        schema["properties"]["preferences"] = definitions["ResponsePreferences"]
    return {"requestBody": {"required": True, "content": {"application/json": {"schema": schema}}}}


def _answer_turn(
    req: ChatRequest,
    request: Request,
    svc: RagService,
    store: MessageStore | None,
    metrics: MetricsSink,
    session: SessionData,
    timeline: TimelineStore | None,
    tdb: Database | None,
    day: UsageDayReader | None,
    *,
    routing_store: RoutingStore,
    db_errors: tuple[type[BaseException], ...],
) -> ChatResponse:
    # Stored-text rule (5mj): a prompt that cannot be stored is refused before
    # anything is spent on it — the budget below included.
    _refuse_unstorable_prompt(req.prompt)
    # Cost guard (x5bz.3): spend one of this tester's chat budget before any
    # work happens. Before the try for the same reason as the gates below — a
    # 429 raised inside it would be caught by the `except Exception` and
    # reported as an internal error.
    _throttle_chat(request, session.user_id)
    # ...then the per-account and pilot-wide day, counted from the ledger.
    # Second because it costs a database read and
    # the per-tester budget above does not: a caller in a loop is already refused
    # before this runs.
    _enforce_daily_caps(day, session.user_id)
    # Prompt length gate: reuse the Workbench's own
    # request-side ceiling rather than a `Field(max_length=...)` on
    # ChatRequest.prompt, whose rejection would go through FastAPI's default
    # RequestValidationError handler and echo the whole oversized prompt back
    # in the 422 body (R-12, docs/adr/gm-workbench-threat-model.md). A plain
    # HTTPException here is handled ordinarily -- no echo -- exactly like the
    # model_preference 422 below. `detail` stays a static string; the prompt
    # itself must never appear in it. Raised before the try so it isn't masked
    # as a 500, same as the gates around it.
    if len(req.prompt) > CHAT_TEXT_MAX_CHARS:
        raise HTTPException(
            status_code=422,
            detail=f"prompt exceeds the {CHAT_TEXT_MAX_CHARS}-character limit",
        )
    # Server-side role gate: the GM channel is DM-only, enforced from the session
    # role (not the UI toggle). Raised before the try so it isn't masked as a 500.
    if req.mode.value == "gm" and session.role != "dm":
        raise HTTPException(status_code=403, detail="the GM channel requires the DM role")
    # A client may omit conversation_id. It has been optional since the field was
    # a pass-through stub, and every consumer since — persistence, attachments,
    # ownership — independently chose to SKIP on None rather than reject it. That
    # made `None` mean "opt out of every server-side control", which the daily cap
    # (x5bz.3.3) would have inherited: a turn nobody persists is a turn nobody can
    # count. Minting here gives None one honest meaning instead — start a new
    # conversation — and puts these requests through the same ownership claim and
    # the same persistence as any other.
    conversation_id = req.conversation_id or str(uuid4())
    # Ownership: one atomic claim-or-reject (403 if it's someone else's).
    # Before the try for the same reason (403, not 500).
    conversation_history_api.authorize_conversation(store, conversation_id, session.user_id, creating=True)

    # Model routing (b8o.2): validate the request, then atomically bind this
    # conversation's strategy before any provider call (D6). D1's "null
    # conversation_id" branch from the plan doesn't apply here — conversation_id
    # is always minted above before this point (a design decision made after
    # the plan was written), so every request already has a real key to bind
    # against; there's no stateless-single-turn path left to special-case.
    # Before the try for the same reason as ownership (409/422, not 500).
    #
    # Retired-binding recovery: a conversation
    # already bound to a manual pick the catalog no longer serves (disabled or
    # removed since) gets ONE defined outcome — answered by that pick's own
    # configured successor (`fallback_alias`) if THAT is itself enabled, else
    # by auto — instead of a 422/409 on every further turn. Keyed on the
    # EXISTING binding, never on what this request happens to send, because
    # the client that bound it (D6's conversation affinity) never resends
    # anything else: posting the retired id is the model-preference 422
    # below, and posting anything different is the mismatch 409 below — both
    # forever, with no recovery, unless the server heals it here.
    #
    # The stored binding moves only once the client has provably SEEN the
    # heal: on the turn whose model_preference already names the successor
    # (`routing.requested` of a healed turn). A healed turn whose provider
    # call fails, or whose response never reaches the client, leaves the
    # binding where the client still believes it is, so the next turn heals
    # again instead of refusing a retired id the client was never told about
    # (pr156 M-1). A client that ignores `routing` altogether keeps being
    # answered by the successor on every turn.
    existing_binding = (
        routing_store(lambda: store.conversation_binding(conversation_id))
        if store is not None else None
    )
    strategy: Literal["auto", "manual"]
    manual_alias: str | None
    requested: str
    retired_public_id: str | None = None
    retired_alias = (
        existing_binding[1]
        if existing_binding is not None and existing_binding[0] == "manual"
        and existing_binding[1] is not None
        # A pre-D-9 (v1) binding to a never-served alias is _pre_d9_binding's
        # own refusal below (test_legacy_model_preference.py's "any other
        # pre-D-9 binding" row) — never this healing, which is only for a
        # D-9-era manual pick that WAS served and has since been retired.
        and existing_binding[2] != PRE_D9_CATALOG_REVISION
        and get_profile(existing_binding[1]) is None
        else None
    )
    if retired_alias is not None:
        assert store is not None  # existing_binding only comes from a real store
        # CATALOG.get, never CATALOG[...]: an alias removed from the catalog
        # outright (not just disabled) has no row left to read a successor
        # from, and heals to auto like one with no successor (pr156 H-2).
        retired = CATALOG.get(retired_alias)
        successor_alias = retired.fallback_alias if retired is not None else None
        if successor_alias is not None and get_profile(successor_alias) is not None:
            strategy, manual_alias = "manual", successor_alias
        else:
            strategy, manual_alias = "auto", None
        # The binding this conversation moves to: what a client adopts as its
        # preference from here on. Never `effective`, which for 'auto' is the
        # model that answered and would be refused as a mismatch (pr156 H-1).
        requested = public_model_id(manual_alias) if manual_alias is not None else "auto"
        if req.model_preference == requested:
            # The client already names the successor: it has seen a healed
            # turn, so the stored binding follows it and this turn is ordinary.
            routing_store(lambda: store.rebind_conversation_strategy(
                conversation_id, strategy=strategy, manual_alias=manual_alias,
                catalog_revision=CATALOG_REVISION, require_existing=True,
            ))
        else:
            # A healed turn. `fallback_from` is the retired pick's public id;
            # PUBLIC_MODELS.get, not public_model_id, since a removed alias
            # has lost that row too (H-2) and would raise KeyError. With no id
            # left to name, it carries this request's own preference back, so
            # the client still learns to stop sending it; the server never
            # names an alias either way (D-9).
            retired_public = PUBLIC_MODELS.get(retired_alias)
            retired_public_id = (
                retired_public.id if retired_public is not None else req.model_preference
            )
    else:
        # D-9 (au3): the client names a model by its PUBLIC id, never the alias; a
        # real alias sent here is as unknown as any other string (no oracle), save
        # on a conversation bound by that alias before D-9 (a6o, _pre_d9_binding).
        requested = req.model_preference
        requested_profile = None if requested == "auto" else get_profile_by_public_id(requested)
        if requested != "auto" and requested_profile is None:
            requested_profile = routing_store(
                lambda: _pre_d9_binding(store, conversation_id, requested),
            )
            if requested_profile is None:
                raise HTTPException(
                    status_code=422, detail=f"unknown or disabled model: {requested!r}",
                )
            requested = public_model_id(requested_profile.alias)
        strategy = "auto" if requested == "auto" else "manual"
        manual_alias = None if requested_profile is None else requested_profile.alias
        if store is not None:
            bound_strategy, bound_alias = routing_store(lambda: store.claim_conversation_strategy(
                conversation_id, strategy=strategy, manual_alias=manual_alias,
                catalog_revision=CATALOG_REVISION,
            ))
            if (bound_strategy, bound_alias) != (strategy, manual_alias):
                raise HTTPException(
                    status_code=409,
                    detail="this conversation is bound to a different model preference; "
                           "start a new conversation to change it",
                )
    # Effective model resolution: Checkpoint 4 (b8o.4) adds the real per-turn
    # Auto classifier; until then 'auto' resolves to the catalog default and a
    # manual alias resolves to itself (already validated enabled above).
    if strategy == "manual":
        assert manual_alias is not None  # invariant: set exactly when strategy == "manual"
        effective_alias = manual_alias
    else:
        effective_alias = DEFAULT_ALIAS
    assert get_profile(effective_alias) is not None  # validated above; DEFAULT_ALIAS is always enabled
    # The alias and provider stay server-side (logs, traces and usage records
    # take them from generate.py); the client is told the public id only.
    # `fallback_from` is set ONLY on a healed turn above — the one signal a
    # client needs to stop sending the retired pick and adopt `requested`
    # (never an alias the server names, D-9).
    routing = RoutingInfo(
        requested=requested, effective=public_model_id(effective_alias), strategy=strategy,
        fallback_from=retired_public_id,
    )

    # yje.5.1.1: one usage-capture operation per turn, created AFTER every gate
    # above (a turn a gate refuses makes no provider call and must record
    # nothing) and before any provider call below. It is outside the try on
    # purpose — `begin_operation` cannot raise, by construction rather than by
    # hope — and torn down in the finally at the end of this chain.
    op_token = usage_capture.begin_operation(
        mode=req.mode.value, billed_account_id=session.user_id,
        actor_kind=usage_capture.ACTOR_ACCOUNT, campaign_id=None, request=request,
    )
    # 0u02: the turn's one provider budget, which every call below draws down,
    # so the turn answers before Cloud Run's request timeout cuts it off.
    # Beside the operation for the same reasons, and ended in the same finally.
    turn_token = begin_turn()
    try:
        attachment_context, attachment_label = _fetch_attachment_context(
            store, conversation_id,
        )
        memory, retrieval_query = _fetch_memory(
            store, req.conversation_id, conversation_id, req,
        )
        options: dict[str, Any] = (
            {} if req.preferences == DEFAULT_RESPONSE_PREFERENCES else {"preferences": req.preferences}
        )
        if memory is not None:
            options["memory"] = memory
        if retrieval_query is not None:
            options["retrieval_query"] = retrieval_query
        resp = svc.answer(
            req.prompt, mode=req.mode.value, conversation_id=conversation_id,
            attachment_context=attachment_context, attachment_label=attachment_label,
            **options,
        )
        resp.routing = routing
        if req.mode.value == "spell" and resp.suggestions is not None:
            # Suggestions always route to the economy subroute regardless of
            # the answer's routing (D3) — one enabled profile today, so
            # "economy subroute" is the same baseline; Checkpoint 4 gives
            # this its own real resolution once more tiers exist.
            resp.suggestions_routing = SuggestionsRoutingInfo(
                effective=public_model_id(DEFAULT_ALIAS),
            )
        record_safely(
            metrics,
            BooleanMetricPoint(
                name="service.chat.gate.answerable",
                kind="boolean",
                unit="boolean",
                value=resp.answerable,
                labels=MetricLabels(mode=req.mode.value, route_template="/chat"),
            ),
        )
        record_response_preferences(metrics, req.mode, req.preferences)
        user_message_id, assistant_message_id = _persist_turn(
            store, conversation_id, req.mode.value, req.prompt, resp.answer,
            suggestions=(
                [s.model_dump(mode="json") for s in resp.suggestions]
                if resp.suggestions else None
            ),
        )
        _record_timeline_entry(
            timeline, tdb, conversation_id=conversation_id, owner_id=session.user_id, req=req, resp=resp,
            user_message_id=user_message_id, assistant_message_id=assistant_message_id,
        )
        return resp
    except RetrievalStageError as exc:
        # xiu.2.3: a typed retrieval-stage fault, never a generation error. One
        # content-free line per lost stage the turn carries.
        for attempt in exc.attempts or (exc.attempt(),):
            log.warning(
                "retrieval stage failed on /chat (mode=%s, source=%s, stage=%s, outcome=%s, error=%s)",
                req.mode.value, attempt.source_kind, attempt.stage, attempt.outcome, attempt.error_class,
            )
        raise _retrieval_stage_error(exc) from exc
    except _LLM_ERRORS as exc:
        # D4: normalize to a bounded category, then look up its status/
        # retryable pair — replaces the old blanket "LLM error -> 502".
        category = normalize_llm_error(exc)
        status_code, retryable = ERROR_STATUS[category]
        # The class, never the message: a provider error can echo the prompt (N-1).
        log.warning(
            "LLM error on /chat (mode=%s, category=%s, error=%s)",
            req.mode.value, category, type(exc).__name__,
        )
        headers: dict[str, str] = {}
        if category == "rate_limit":
            response = getattr(exc, "response", None)
            retry_after = response.headers.get("retry-after") if response is not None else None
            if retry_after:
                headers["Retry-After"] = retry_after
        raise HTTPException(
            status_code=status_code,
            detail={
                "category": category, "retryable": retryable,
                "message": _ERROR_DETAIL[category],
            },
            headers=headers or None,
        ) from exc
    except db_errors as exc:
        # Retrieval backend (Postgres/pgvector) unavailable — upstream, retryable.
        log.warning(
            "retrieval backend error on /chat (mode=%s, error=%s)", req.mode.value, type(exc).__name__,
        )
        raise HTTPException(status_code=503, detail="retrieval backend unavailable") from exc
    except EmbeddingUnavailableError as exc:
        # Embedding can't run (missing OPENAI_API_KEY) — service-side
        # unavailability, not a crash (1em.3; previously sys.exit killed the worker).
        log.warning(
            "embedding unavailable on /chat (mode=%s, error=%s)", req.mode.value, type(exc).__name__,
        )
        raise HTTPException(status_code=503, detail="embedding backend unavailable") from exc
    except Exception:
        # A provider, parser or store may repeat private turn content in its exception.
        log.error("internal error on /chat (mode=%s)", req.mode.value)
        raise HTTPException(status_code=500, detail="internal error") from None
    finally:
        end_turn(turn_token)
        usage_capture.end_operation(op_token)


def build_router(deps: ChatDeps) -> APIRouter:
    router = APIRouter()

    async def _chat_request(request: Request, _session: SessionData = Depends(deps.require_session)) -> ChatRequest:
        """The chat body, read only once the caller is signed in, as the attachment upload
        reads its own: a declared body model is parsed before any dependency runs,
        so an anonymous caller could make the app parse a default body, about 27 MB
        of objects, only to be refused. Parsed by the standard library, as FastAPI
        parses it, so a lone surrogate still reaches the stored-text rule (5mj)."""
        check_same_origin(request)
        raw = await request.body()
        if not raw:
            raise RequestValidationError([{"type": "missing", "loc": ("body",), "msg": "Field required"}])
        deps.require_json(request)
        try:
            parsed = json.loads(raw)
        except (ValueError, RecursionError) as exc:
            # A JSONDecodeError, bytes that are no Unicode text, or nesting past the
            # recursion limit.
            # justification: RequestValidationError takes pydantic's untyped error dicts.
            errors: list[Any] = [{"type": "json_invalid", "loc": ("body", getattr(exc, "pos", 0)),
                                  "msg": "JSON decode error"}]
        else:
            if parsed is None:  # FastAPI treats a JSON null as a missing body.
                raise RequestValidationError([{"type": "missing", "loc": ("body",), "msg": "Field required"}])
            try:
                # from_attributes, as FastAPI validates a declared body: JSON that is
                # no object gets model_attributes_type.
                return ChatRequest.model_validate(parsed, from_attributes=True)
            except ValidationError as exc:
                errors = [{**error, "loc": ("body", *error["loc"])}
                          for error in exc.errors(include_url=False, include_context=False, include_input=False)]
        raise RequestValidationError(errors)

    @router.post("/chat", response_model=ChatResponse, openapi_extra=_documented_body(ChatRequest))
    def chat(
        request: Request,
        req: ChatRequest = Depends(_chat_request),
        svc: RagService = Depends(deps.get_service),
        store: MessageStore | None = Depends(deps.get_message_store),
        metrics: MetricsSink = Depends(deps.get_metrics_sink),
        session: SessionData = Depends(deps.require_session),
        timeline: TimelineStore | None = Depends(deps.get_timeline_store),
        tdb: Database | None = Depends(deps.get_timeline_database),
        day: UsageDayReader | None = Depends(deps.get_usage_day),
    ) -> ChatResponse:
        return _answer_turn(
            req, request, svc, store, metrics, session, timeline, tdb, day,
            routing_store=deps.routing_store, db_errors=deps.db_errors,
        )

    return router
