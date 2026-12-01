"""Request IDs, the store-write confirmation and the access log.

Each request gets an ID, taken from a well-formed ``X-Request-ID`` header (as a proxy
may set) or generated. It is returned in the response header and attached to every log
line written while the request runs, with the mode that serves it. ``X-Teva-Confirm-Store:
yes`` says the person confirmed the writes to the real store this request makes (normal
mode, ``services/confirmation.py``); without it such a request is rolled back and answered
``store_write_unconfirmed``. The access log records the method, path, status and duration,
never the query string.
"""

import logging
import re
from time import perf_counter
from uuid import uuid4

from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ..core.logging import request_id, store
from ..services.confirmation import CONFIRM_HEADER, request_scope

REQUEST_ID_HEADER = "x-request-id"
_VALID_REQUEST_ID = re.compile(r"[A-Za-z0-9._-]{1,64}")
# Docker polls these every few seconds, and reading the log must not fill it. Log them only
# at DEBUG.
QUIET_PATHS = frozenset({"/healthz", "/livez", "/api/v1/logs"})

access_log = logging.getLogger("teva_delivery.access")


def confirmed_store_writes(scope: Scope) -> bool:
    """The person confirmed that this request may write to the real store (normal mode)."""
    return any(
        name == CONFIRM_HEADER.encode() and value.strip().lower() in (b"yes", b"true", b"1")
        for name, value in scope.get("headers", ())
    )


def serving_store(scope: Scope) -> str | None:
    """The mode the screens serve now, which serves this request (for the log)."""
    stores = getattr(getattr(scope.get("app"), "state", None), "stores", None)
    active = getattr(stores, "active", None)
    return active().context.store_kind if callable(active) else None


def incoming_request_id(scope: Scope) -> str:
    for name, value in scope.get("headers", ()):
        if name == REQUEST_ID_HEADER.encode():
            text: str = value.decode("latin-1")
            if _VALID_REQUEST_ID.fullmatch(text):
                return text
            break
    return uuid4().hex


class RequestContextMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        current = incoming_request_id(scope)
        serving = serving_store(scope)
        scope.setdefault("state", {}).update(request_id=current, store=serving)
        token = request_id.set(current)
        mode = store.set(serving)
        started = perf_counter()
        status = 500

        async def send_with_id(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message).append("X-Request-ID", current)
            await send(message)

        try:
            # Every request from a screen is checked before it writes to the real store.
            with request_scope(confirmed=confirmed_store_writes(scope)):
                await self.app(scope, receive, send_with_id)
        finally:
            method, path = scope.get("method", ""), scope.get("path", "")
            duration_ms = round((perf_counter() - started) * 1000)
            access_log.log(
                logging.DEBUG if path in QUIET_PATHS else logging.INFO,
                "%s %s %s %dms",
                method,
                path,
                status,
                duration_ms,
                extra={
                    "http": {
                        "method": method,
                        "path": path,
                        "status": status,
                        "duration_ms": duration_ms,
                    }
                },
            )
            request_id.reset(token)
            store.reset(mode)
