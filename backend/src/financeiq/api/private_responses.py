"""Protect private API responses from caching and unhandled error details."""

import logging

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from financeiq.api.errors import error_response

_logger = logging.getLogger(__name__)


class PrivateResponseMiddleware:
    def __init__(self, app: ASGIApp, *, prefixes: tuple[str, ...]) -> None:
        self.app = app
        self.prefixes = prefixes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not any(
            scope["path"] == prefix or scope["path"].startswith(prefix + "/")
            for prefix in self.prefixes
        ):
            await self.app(scope, receive, send)
            return

        started = False

        async def send_private(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                MutableHeaders(scope=message)["Cache-Control"] = "no-store"
            await send(message)

        try:
            await self.app(scope, receive, send_private)
        except Exception:
            _logger.error("internal_error")
            if started:
                raise RuntimeError("Private response failed.") from None
            await error_response(500)(scope, receive, send_private)
