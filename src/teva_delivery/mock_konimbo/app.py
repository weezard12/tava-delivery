"""The mock store's HTTP API: the Konimbo v1 calls the warehouse makes, and nothing else.

- ``GET /v1/orders`` with ``status_option_title``, ``created_at_min``, ``page`` and
  ``attributes``; the next page is named in an ``X-Pagination-Links`` header.
- ``GET /v1/orders/{id}`` and ``PUT /v1/orders/{id}`` with ``{"order": {"statuses": [...]}}``.
- ``GET /v1/items`` with ``page`` and ``attributes`` (the catalog and its stock, with
  ``X-Pagination-Links`` and ``X-Pagination-Total``) and ``GET /v1/items/{id}``.

The token is checked on every call (query or body), and the answers carry Konimbo's rate
headers, counted over a sliding ten minutes, so the client's budget runs as it would.

One call is the mock's own, not Konimbo's: ``POST /v1/mock/reset`` with ``{"token", "options"}``
throws the orders away and makes new ones as the options say (``providers/mock_admin.py``), for
the reset on the warehouse settings screen.
"""

import hmac
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from ..domain.mock_orders import MockOrderOptions, MockResetResult
from .store import MockStore

WINDOW_SECONDS = 600
LIMIT = 100
TITLE_LIMIT = 200
COMMENT_LIMIT = 2000


class RateWindow:
    def __init__(self, limit: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.clock = clock
        self._sent: deque[float] = deque()
        self._lock = threading.Lock()

    def take(self) -> tuple[int, bool]:
        """Count one request: the count in the window, and whether it is within the limit."""
        with self._lock:
            now = self.clock()
            while self._sent and now - self._sent[0] >= WINDOW_SECONDS:
                self._sent.popleft()
            if len(self._sent) >= self.limit:
                return len(self._sent), False
            self._sent.append(now)
            return len(self._sent), True


def _fields(data: dict[str, Any], attributes: str | None) -> dict[str, Any]:
    if not attributes:
        return data
    wanted = {name.strip() for name in attributes.split(",") if name.strip()}
    return {key: value for key, value in data.items() if key in wanted}


def _created_min(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _statuses(body: Any) -> list[dict[str, str]] | None:
    """The statuses of a PUT body, or None when the body is not what the mock accepts."""
    if not isinstance(body, dict) or not isinstance(body.get("order"), dict):
        return None
    order = body["order"]
    entries = order.get("statuses")
    if set(order) != {"statuses"} or not isinstance(entries, list) or not entries:
        return None
    statuses: list[dict[str, str]] = []
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        title = entry.get("status_option_title")
        if not isinstance(title, str) or not title.strip() or len(title) > TITLE_LIMIT:
            return None
        status = {"status_option_title": title.strip()}
        for name in ("username", "comment"):
            value = entry.get(name)
            if value is None:
                continue
            if not isinstance(value, str) or len(value) > COMMENT_LIMIT:
                return None
            status[name] = value
        statuses.append(status)
    return statuses


def create_app(
    store: MockStore,
    token: str,
    *,
    limit: int = LIMIT,
    rate_clock: Callable[[], float] | None = None,
) -> FastAPI:
    if not token:
        raise ValueError("The mock store needs a token.")
    app = FastAPI(title="Mock Konimbo", docs_url=None, redoc_url=None, openapi_url=None)
    window = RateWindow(limit, rate_clock or time.monotonic)
    expected = token.encode()

    def answer(
        content: Any, status: int = 200, headers: dict[str, str] | None = None
    ) -> JSONResponse:
        return JSONResponse(content, status_code=status, headers=headers)

    def admitted(request: Request, body_token: object = None) -> JSONResponse | dict[str, str]:
        """The rate headers for this request, or the refusal to send instead."""
        given = request.query_params.get("token") or (
            body_token if isinstance(body_token, str) else ""
        )
        if not hmac.compare_digest(given.encode(), expected):
            return answer({"error": "Unauthorized"}, 401)
        count, allowed = window.take()
        headers = {"x-rate-limit-current": str(count), "x-rate-limit-maximum": str(limit)}
        if not allowed:
            return answer({"error": "Too many requests"}, 401, headers=headers)
        return headers

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/v1/orders")
    def list_orders(request: Request) -> JSONResponse:
        headers = admitted(request)
        if isinstance(headers, JSONResponse):
            return headers
        query = request.query_params
        try:
            page = int(query.get("page") or 1)
            created_min = _created_min(query.get("created_at_min"))
        except ValueError:
            return answer({"error": "Bad request"}, 400, headers=headers)
        if page < 1:
            return answer({"error": "Bad request"}, 400, headers=headers)
        found = store.orders(
            query.get("status_option_title"), created_min, page, query.get("payment_status")
        )
        if not found.orders:
            # As Konimbo documents: a listing with nothing in it is "No results found".
            return answer({"error": "No results found"}, 404, headers=headers)
        if found.has_next:
            following = request.url.remove_query_params("token").include_query_params(page=page + 1)
            headers["X-Pagination-Links"] = f'<{following}>; rel="next"'
        attributes = query.get("attributes")
        return answer([_fields(order, attributes) for order in found.orders], headers=headers)

    @app.get("/v1/orders/{order_id}")
    def get_order(order_id: str, request: Request) -> JSONResponse:
        headers = admitted(request)
        if isinstance(headers, JSONResponse):
            return headers
        order = store.order(order_id) if order_id.isdigit() else None
        if order is None:
            return answer({"error": "Not found"}, 404, headers=headers)
        return answer(_fields(order, request.query_params.get("attributes")), headers=headers)

    @app.put("/v1/orders/{order_id}")
    async def put_order(order_id: str, request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            body = None
        headers = admitted(request, body.get("token") if isinstance(body, dict) else None)
        if isinstance(headers, JSONResponse):
            return headers
        statuses = _statuses(body)
        if statuses is None:
            # The mock takes only what the warehouse sends: statuses to append.
            return answer({"error": "Unprocessable"}, 422, headers=headers)
        order = (
            await run_in_threadpool(store.append_statuses, order_id, statuses)
            if order_id.isdigit()
            else None
        )
        if order is None:
            return answer({"error": "Not found"}, 404, headers=headers)
        return answer(_fields(order, request.query_params.get("attributes")), headers=headers)

    @app.post("/v1/mock/reset")
    async def reset(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            body = None
        headers = admitted(request, body.get("token") if isinstance(body, dict) else None)
        if isinstance(headers, JSONResponse):
            return headers
        try:
            options = MockOrderOptions.model_validate(
                body.get("options") if isinstance(body, dict) else None
            )
        except ValidationError:
            return answer({"error": "Unprocessable"}, 422, headers=headers)
        orders = await run_in_threadpool(store.reset_with, options)
        result = MockResetResult(
            orders=len(orders),
            first=orders[0] if orders else None,
            last=orders[-1] if orders else None,
        )
        return answer(result.model_dump(), headers=headers)

    @app.get("/v1/items")
    def list_items(request: Request) -> JSONResponse:
        headers = admitted(request)
        if isinstance(headers, JSONResponse):
            return headers
        try:
            page = int(request.query_params.get("page") or 1)
        except ValueError:
            return answer({"error": "Bad request"}, 400, headers=headers)
        if page < 1:
            return answer({"error": "Bad request"}, 400, headers=headers)
        items, has_next, total = store.items(page)
        if not items:
            return answer({"error": "No results found"}, 404, headers=headers)
        headers["X-Pagination-Total"] = str(total)
        if has_next:
            following = request.url.remove_query_params("token").include_query_params(page=page + 1)
            headers["X-Pagination-Links"] = f'<{following}>; rel="next"'
        attributes = request.query_params.get("attributes")
        return answer([_fields(item, attributes) for item in items], headers=headers)

    @app.get("/v1/items/{item_id}")
    def get_item(item_id: str, request: Request) -> JSONResponse:
        headers = admitted(request)
        if isinstance(headers, JSONResponse):
            return headers
        item = store.item(item_id) if item_id.isdigit() else None
        if item is None:
            return answer({"error": "Not found"}, 404, headers=headers)
        return answer(_fields(item, request.query_params.get("attributes")), headers=headers)

    return app
