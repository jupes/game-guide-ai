"""Answer unexpected request failures without echoing request or exception values."""

from __future__ import annotations

import email.message
import logging
from collections import deque
from traceback import walk_tb

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .body_limit import BodyTooLarge

_log = logging.getLogger(__name__)


def require_json(request: Request) -> None:
    """Apply FastAPI's strict content type check to a manually read body."""
    kind = email.message.Message()
    kind["content-type"] = request.headers.get("content-type", "")
    subtype = kind.get_content_subtype()
    if kind.get_content_maintype() != "application" or not (subtype == "json" or subtype.endswith("+json")):
        raise RequestValidationError([{"type": "model_attributes_type", "loc": ("body",),
                                       "msg": "Input should be a valid dictionary or object to extract fields from"}])


class RouteErrors:
    """Recover before the headers are sent, within the response middleware."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return

        started = False

        async def sending(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self._app(scope, receive, sending)
        except BodyTooLarge:
            raise
        except ClientDisconnect:
            # The receive channel already reported that the client left.
            return
        except Exception as exc:
            if started:
                # The server must terminate an incomplete response. Its log
                # receives a fixed error instead of the underlying exception.
                raise RuntimeError("HTTP response stopped after sending headers") from None
            locations: deque[str] = deque(maxlen=40)
            for frame, line in walk_tb(exc.__traceback__):
                globals_ = frame.f_globals
                name = globals_.get("__name__")
                module = (
                    name
                    if frame.f_code.co_filename == globals_.get("__file__")
                    and isinstance(name, str) and len(name) <= 120
                    and all(part.isidentifier() for part in name.split("."))
                    else "<generated>"
                )
                locations.append(f"  {module}, line {line}")
            _log.error("Unexpected route failure\nTraceback (module and line only):\n%s", "\n".join(locations))
            await JSONResponse(
                {"detail": "internal error"}, status_code=500, headers={"Cache-Control": "no-store"},
            )(scope, receive, send)
