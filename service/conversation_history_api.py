"""Session-authenticated conversation deletion, message history and attachments."""

from __future__ import annotations

import base64
import binascii
import logging
from collections.abc import Callable
from enum import Enum

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

import config

from .attachments import UnsupportedAttachmentError, extract_text
from .history import AttachmentLimitReached, ConversationUnavailable, MessageStore
from .models import AttachmentResponse, AttachmentsResponse, AttachmentUploadRequest, MessagesResponse
from .session import SessionData
from .workbench_api import check_same_origin, spend_write

# Preserve the established log category for these routes and shared ownership checks.
log = logging.getLogger("service.app")


class ConversationAccess(Enum):
    """Outcome of `authorize_conversation` — see there for the rules."""

    OWNED = "owned"
    #: Unowned AND empty. The caller is authorized, but MUST NOT go on to read
    #: the conversation: it was only observed to be empty, and another user can
    #: claim and write it in the gap before that read. Serve an empty result
    #: built from nothing instead.
    EMPTY = "empty"


def _conversation_lookup[T](fn: Callable[..., T], *args: object) -> T:
    """Run an ownership/content lookup, refusing a deleted parent and failing closed on outages.

    **Fails CLOSED.** Reads and ownership checks run on separate connections, so
    a transient failure (or a role that can't see `chat.conversations`) must
    never be followed by a successful cross-user read.
    """
    try:
        return fn(*args)
    except ConversationUnavailable:
        raise HTTPException(status_code=403, detail="not your conversation") from None
    except Exception as exc:
        log.warning("conversation authorization failed (error=%s)", type(exc).__name__)
        raise HTTPException(status_code=503, detail="authorization backend unavailable") from exc


def _reject_foreign_conversation(
    store: MessageStore | None, conversation_id: str, user_id: int,
) -> None:
    """403 if `conversation_id` demonstrably belongs to someone else — without
    claiming anything.

    This is the cheap precheck that lets a write endpoint refuse an obviously
    foreign conversation before doing expensive work, while leaving the actual
    claim for the moment just before persistence. It is deliberately NOT an
    authorization decision on its own: passing it means "not known to be someone
    else's", and only the atomic claim that follows settles ownership.
    """
    if store is None:
        return
    owner = _conversation_lookup(store.owner_of, conversation_id)
    if owner is not None and owner != user_id:
        raise HTTPException(status_code=403, detail="not your conversation")


def authorize_conversation(
    store: MessageStore | None, conversation_id: str | None, user_id: int,
    *, creating: bool,
) -> ConversationAccess:
    """Authorize this user for `conversation_id`, or raise (x5bz.2 D).

    `creating=True` (writes) uses the store's **atomic** claim, which returns the
    winning owner — one call that is both the check and the claim. That closes
    the TOCTOU window where two users racing a fresh id could both pass a
    separate pre-check.

    `creating=False` (reads) claims only a conversation that **already has
    content**. That closes the ownership table's cold-start hole — conversations
    predating the table have no owner row, and "no owner ⇒ allow" would leave all
    of that history readable by any authenticated caller — while refusing to mint
    a row for an id with nothing in it, so a GET loop over random ids can't fill
    `chat.conversations`.

    An unowned, empty conversation returns `EMPTY` rather than authorizing a
    read. "Empty" is a past-tense observation on its own connection: between the
    probe and the endpoint's read, another user can claim the id and write to it,
    and the read would then serve their content. The caller must answer from
    `EMPTY` directly instead of reading.

    Either way, the first authenticated user to touch a conversation with content
    takes ownership (ids are unguessable `crypto.randomUUID()` values held only
    by their owner), and everyone else is rejected from then on.
    """
    if store is None or conversation_id is None:
        return ConversationAccess.OWNED
    owner: int | None
    if creating:
        owner = _conversation_lookup(store.claim_conversation, conversation_id, user_id)
    else:
        owner = _conversation_lookup(store.owner_of, conversation_id)
        if owner is None:
            if not _conversation_lookup(store.has_content, conversation_id):
                return ConversationAccess.EMPTY
            owner = _conversation_lookup(store.claim_conversation, conversation_id, user_id)
    if owner is not None and owner != user_id:
        raise HTTPException(status_code=403, detail="not your conversation")
    return ConversationAccess.OWNED


def build_router(
    require_session: Callable[..., SessionData],
    get_message_store: Callable[[], MessageStore | None],
    *,
    require_json: Callable[[Request], None],
    db_errors: tuple[type[BaseException], ...],
) -> APIRouter:
    router = APIRouter()

    @router.delete(
        "/conversations/{conversation_id}", status_code=204, dependencies=[Depends(check_same_origin)],
    )
    def delete_conversation(
        conversation_id: str,
        session: SessionData = Depends(require_session),
        store: MessageStore | None = Depends(get_message_store),
    ) -> Response:
        """Delete the caller's conversation. Any absent or foreign ID is a no-op."""
        spend_write(session.user_id)
        if store is None:
            raise HTTPException(status_code=503, detail="message history unavailable")
        try:
            store.delete_owned(conversation_id, session.user_id)
        except db_errors as exc:
            log.warning("conversation deletion failed (error=%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail="message history unavailable") from None
        return Response(status_code=204, headers={"Cache-Control": "no-store"})

    @router.get("/conversations/{conversation_id}/messages", response_model=MessagesResponse)
    def conversation_messages(
        conversation_id: str,
        limit: int | None = None,
        store: MessageStore | None = Depends(get_message_store),
        session: SessionData = Depends(require_session),
    ) -> MessagesResponse:
        if store is None:
            raise HTTPException(status_code=503, detail="message history unavailable")
        access = authorize_conversation(store, conversation_id, session.user_id, creating=False)
        if access is ConversationAccess.EMPTY:
            # Unowned and empty: answer from the authorization result, do NOT read.
            # A second read could land after another user claimed and wrote the id.
            return MessagesResponse(conversation_id=conversation_id, messages=[])
        # config.HISTORY_LIMIT read at request time (not import) so env/test
        # overrides of the knob take effect; client may ask for fewer, never more.
        cap = config.HISTORY_LIMIT
        effective = cap if limit is None else max(1, min(limit, cap))
        try:
            messages = store.recent(conversation_id, effective)
        except db_errors as exc:
            log.warning("history read failed (error=%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail="message history unavailable") from exc
        return MessagesResponse(conversation_id=conversation_id, messages=messages)


    async def _attachment_upload(
        request: Request, session: SessionData = Depends(require_session),
    ) -> AttachmentUploadRequest:
        """Read the upload after authentication and the account write throttle.

        FastAPI parses a declared body model before dependencies run. Read it here
        so the body-limit middleware and authentication can reject it first.
        Keep strict JSON validation and omit submitted input from errors.
        """
        check_same_origin(request)
        spend_write(session.user_id)
        raw = await request.body()
        require_json(request)
        try:
            return AttachmentUploadRequest.model_validate_json(raw)
        except ValidationError as exc:
            errors = exc.errors(include_url=False, include_context=False, include_input=False)
        raise RequestValidationError([{**error, "loc": ("body", *error["loc"])} for error in errors])


    @router.post(
        "/conversations/{conversation_id}/attachments", response_model=AttachmentResponse,
        openapi_extra={"requestBody": {"required": True, "content": {
            "application/json": {"schema": AttachmentUploadRequest.model_json_schema()}}}},
    )
    def upload_attachment(
        conversation_id: str,
        req: AttachmentUploadRequest = Depends(_attachment_upload),
        store: MessageStore | None = Depends(get_message_store),
        session: SessionData = Depends(require_session),
    ) -> AttachmentResponse:
        if store is None:
            raise HTTPException(status_code=503, detail="attachments unavailable")
        # Ownership is settled in two steps here, deliberately:
        #   1. a precheck that only REJECTS a conversation already owned by someone
        #      else, so a foreign id still 403s without any decoding work; then
        #   2. validation; then
        #   3. the atomic claim, immediately before persisting.
        # Claiming up front instead would let a stream of rejected uploads (bad
        # base64, oversized, unsupported type) mint an ownership row per request —
        # unbounded writes to chat.conversations for input that never gets stored.
        _reject_foreign_conversation(store, conversation_id, session.user_id)
        try:
            data = base64.b64decode(req.data, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise HTTPException(status_code=422, detail="attachment data is not valid base64") from exc
        if len(data) > config.ATTACHMENT_MAX_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"attachment exceeds the {config.ATTACHMENT_MAX_BYTES}-byte limit",
            )
        try:
            text = extract_text(data, req.filename)
        except UnsupportedAttachmentError as exc:
            raise HTTPException(status_code=415, detail=str(exc)) from exc
        # Payload is good — now take ownership atomically. The claim (not the
        # precheck above) is the authorization decision: it settles the race between
        # two users reaching a fresh id at once.
        authorize_conversation(store, conversation_id, session.user_id, creating=True)
        try:
            stored = store.append_attachment(conversation_id, req.filename, req.content_type, text)
        except ConversationUnavailable:
            raise HTTPException(status_code=403, detail="not your conversation") from None
        except AttachmentLimitReached as exc:
            raise HTTPException(status_code=409, detail="this conversation has reached its attachment limit") from exc
        except db_errors as exc:
            log.warning("attachment write failed (error=%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail="attachment storage unavailable") from exc
        return AttachmentResponse(conversation_id=conversation_id, attachment=stored.summary())


    @router.get("/conversations/{conversation_id}/attachments", response_model=AttachmentsResponse)
    def conversation_attachments(
        conversation_id: str,
        store: MessageStore | None = Depends(get_message_store),
        session: SessionData = Depends(require_session),
    ) -> AttachmentsResponse:
        if store is None:
            raise HTTPException(status_code=503, detail="attachments unavailable")
        access = authorize_conversation(store, conversation_id, session.user_id, creating=False)
        if access is ConversationAccess.EMPTY:
            # See conversation_messages: answer from the authorization result rather
            # than re-reading an id that another user may have claimed since.
            return AttachmentsResponse(conversation_id=conversation_id, attachments=[])
        try:
            summaries = store.attachment_summaries(conversation_id)
        except db_errors as exc:
            log.warning("attachment read failed (error=%s)", type(exc).__name__)
            raise HTTPException(status_code=503, detail="attachments unavailable") from exc
        return AttachmentsResponse(conversation_id=conversation_id, attachments=summaries)

    return router
