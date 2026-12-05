"""Konimbo's order and product API (v1), as documented in github.com/konimbo/API-Documentation.

Only documented endpoints are used: ``GET /orders`` (filtered by status, payment status and
creation time),
``GET /orders/{id}``, ``PUT /orders/{id}`` (append statuses), ``GET /items`` (the catalog and
its stock, a page at a time) and ``GET /items/{id}``. Every read names the fields it wants
(``attributes``), so payment card details are never asked for; any field that comes back
unasked is dropped by the parser and never stored or logged.

Konimbo answers a listing with nothing in it with 404 ("No results found"), which here is an
empty listing, never an error. It allows 100 requests per 10 minutes per token and answers 401
both for a bad token and for a blocked one. The client keeps its own budget below that, so the
warehouse never gets the store's token blocked. Two clients of one token (safe and normal
mode) share one budget.

A read-only client (safe mode) cannot write at all: ``append_status`` refuses, and below it
the HTTP transport lets out only the four reads above (a GET with no body to ``/orders``,
``/orders/{id}``, ``/items`` or ``/items/{id}``) and refuses anything else before it leaves
the process.
"""

import logging
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, NoReturn
from urllib.parse import parse_qs, urlsplit

import httpx

from ..core.config import KONIMBO_URL
from ..domain.enums import LineKind
from ..domain.errors import ProviderError
from ..domain.hebrew.text import normalize
from ..domain.ports import (
    ProductInfo,
    ProductPage,
    StockVariant,
    StoreLine,
    StoreOrder,
    StoreProduct,
    StoreStatus,
)
from .product_images import KONIMBO_CDN

logger = logging.getLogger("teva_delivery.konimbo")

BASE_URL = KONIMBO_URL
ORDER_FIELDS = (
    "id,payment_status,name,email,phone,address,note,total_price,status_option_title,"
    "created_at,items,upgrades,shipping,statuses"
)
ITEM_FIELDS = "id,title,images"
# The catalog's stock: simple stock (quantity) and the stock of each variant (inventory).
PRODUCT_FIELDS = "id,title,code,quantity,inventory,visible,images"
MAX_VARIANTS = 100
WINDOW_SECONDS = 600
MAX_PAGES = 50
TIMEOUT = httpx.Timeout(20.0, connect=5.0)
# The only requests a read-only client lets out, below the client's base path.
READ_PATHS = re.compile(r"/orders(/\d{1,20})?|/items(/\d{1,20})?")


def _text(value: object, limit: int = 500) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text[:limit] or None


def _time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _decimal(value: object) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except InvalidOperation:
        return None


def _quantity(value: object) -> int:
    try:
        return max(int(float(str(value))), 0)
    except ValueError, OverflowError:
        return 0


def _stock(value: object) -> int | None:
    """A stock count as Konimbo gives it ("10", 10, "10.0"); it may be below zero. ``None``
    when there is no number."""
    if value is None or isinstance(value, bool) or str(value).strip() == "":
        return None
    try:
        number = Decimal(str(value).strip())
    except InvalidOperation:
        return None
    if not number.is_finite() or abs(number) > 10**9:
        return None
    return int(number)


def _flag(value: object) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, str) and value.strip().lower() in ("true", "false"):
        return value.strip().lower() == "true"
    return None


KEY_LENGTH = 120  # lines.store_key
QUANTITY_SELECTOR = (normalize("בחר כמות"), normalize("כמות"))


def unexpected(part: str, wanted: str, *, order: str | None = None) -> NoReturn:
    """Konimbo's answer is not what its documentation says: say what was missing."""
    event = {"code": "konimbo_unexpected_response", "part": part, "wanted": wanted}
    if order is not None:
        event["order"] = order
    logger.error("Konimbo's answer was not as documented", extra={"event": event})
    raise ProviderError("konimbo_unexpected_response", sent=False)


def parse_order(data: dict[str, Any]) -> StoreOrder:
    """Keep the fields the warehouse needs. Unknown and payment fields are dropped here.

    Every text is cut to its column's length, and every line gets a key of its own within
    the order (the same item or upgrade twice is numbered), so no real order can stop the
    import when it is saved.
    """
    order_id = _text(data.get("id"), 40)
    created = _time(data.get("created_at"))
    if order_id is None:
        unexpected("order", "an id")
    if created is None:
        unexpected("order", "a creation time it can read", order=order_id)
    lines: list[StoreLine] = []
    seen: dict[str, int] = {}

    def unique(base: str) -> str:
        base = base[: KEY_LENGTH - 8]
        seen[base] = seen.get(base, 0) + 1
        return base if seen[base] == 1 else f"{base}#{seen[base]}"

    for item in data.get("items") or []:
        if not isinstance(item, dict):
            continue
        item_id = _text(item.get("id"), 40)
        key = unique(f"item:{item_id}" if item_id else f"sku:{_text(item.get('code'), 120)}")
        quantity = _quantity(item.get("quantity"))
        if quantity <= 0:
            continue
        lines.append(
            StoreLine(
                key=key,
                item_id=item_id,
                sku=_text(item.get("code"), 120),
                title=_text(item.get("title")) or "מוצר",
                quantity=quantity,
            )
        )
    for upgrade in data.get("upgrades") or []:
        if not isinstance(upgrade, dict):
            continue
        title = _text(upgrade.get("title")) or "שדרוג"
        topic = _text(upgrade.get("topic_title"))
        if (normalize(topic or ""), normalize(title)) == QUANTITY_SELECTOR:
            # Konimbo includes the storefront's quantity selector among the upgrades.
            # The actual quantity is already on the product row.
            continue
        quantity = _quantity(upgrade.get("quantity") or 1)
        if quantity <= 0:
            continue
        key = unique(f"upgrade:{upgrade.get('item_id')}:{topic}:{title}")
        lines.append(
            StoreLine(
                key=key,
                item_id=None,
                sku=_text(upgrade.get("inventory_code"), 120),
                title=(f"{topic}: {title}" if topic else title)[:500],
                quantity=quantity,
                kind=LineKind.UPGRADE,
            )
        )
    statuses = tuple(
        StoreStatus(
            title=_text(status.get("status_option_title"), 200) or "",
            comment=_text(status.get("comment"), 2000),
            username=_text(status.get("username"), 200),
            created_at=_time(status.get("created_at")),
        )
        for status in data.get("statuses") or []
        if isinstance(status, dict)
    )
    shipping = data.get("shipping") if isinstance(data.get("shipping"), dict) else {}
    return StoreOrder(
        id=order_id,
        created_at=created,
        status_title=_text(data.get("status_option_title"), 200),
        payment_status=_text(data.get("payment_status"), 200),
        customer_name=_text(data.get("name"), 300),
        email=_text(data.get("email"), 320),
        phone=_text(data.get("phone"), 60),
        address=_text(data.get("address"), 600),
        note=_text(data.get("note"), 2000),
        total_price=_decimal(data.get("total_price")),
        shipping_id=_text(shipping.get("id"), 60) if shipping else None,
        shipping_title=_text(shipping.get("title"), 300) if shipping else None,
        lines=tuple(lines),
        statuses=statuses,
    )


def parse_product(data: dict[str, Any]) -> StoreProduct | None:
    """A catalog entry: its ID, title, SKU and stock. ``None`` when it has no ID."""
    item_id = _text(data.get("id"), 40)
    if item_id is None or not item_id.isdigit():
        return None
    variants: list[StockVariant] = []
    for entry in data.get("inventory") or []:
        if not isinstance(entry, dict) or len(variants) >= MAX_VARIANTS:
            continue
        code = _text(entry.get("code"), 120)
        if code is None:
            continue
        topic = _text(entry.get("upgrade_topic_title"), 200)
        title = _text(entry.get("upgrade_title") or entry.get("title"), 200)
        variants.append(
            StockVariant(
                code=code,
                title=(f"{topic}: {title}" if topic and title else title or topic),
                free=_stock(entry.get("free")),
            )
        )
    images = _image_urls(data)
    return StoreProduct(
        item_id=item_id,
        title=_text(data.get("title")),
        code=_text(data.get("code"), 120),
        quantity=_stock(data.get("quantity")),
        visible=_flag(data.get("visible")),
        variants=tuple(variants),
        image_url=images[0] if images else None,
    )


def next_page(header: str | None) -> int | None:
    """The page number of rel="next" in an X-Pagination-Links header, if there is one."""
    # The URL itself can contain commas, for example in the attributes parameter.
    for link in re.finditer(r"<([^<>]+)>([^<]*)", header or ""):
        relation = re.search(r';\s*rel\s*=\s*(?:"([^"]*)"|([^;,\s]+))', link[2])
        if relation is None or "next" not in (relation[1] or relation[2] or "").split():
            continue
        pages = parse_qs(urlsplit(link[1]).query).get("page")
        if pages and pages[0].isdigit():
            return int(pages[0])
    return None


def _following_order_page(headers: httpx.Headers, page: int) -> int | None:
    """Use Konimbo's reported total and page size even when a next link is missing."""
    total = headers.get("x-pagination-total", "")
    per_page = headers.get("x-pagination-per-page", "")
    if total.isdigit() and per_page.isdigit() and 0 < page * int(per_page) < int(total):
        return page + 1
    return next_page(headers.get("x-pagination-links"))


class RequestBudget:
    """Requests per sliding ten minutes, kept below Konimbo's own limit."""

    def __init__(self, limit: int, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit = limit
        self.clock = clock
        self._sent: deque[float] = deque()
        self._lock = threading.Lock()

    def _trim(self, now: float) -> None:
        while self._sent and now - self._sent[0] >= WINDOW_SECONDS:
            self._sent.popleft()

    @property
    def left(self) -> int:
        with self._lock:
            self._trim(self.clock())
            return max(self.limit - len(self._sent), 0)

    def take(self) -> None:
        with self._lock:
            now = self.clock()
            self._trim(now)
            if len(self._sent) >= self.limit:
                raise ProviderError("konimbo_rate_limited", retryable=True, sent=False)
            self._sent.append(now)

    def exhaust(self) -> None:
        """Konimbo says the window is used up: stop until it rolls over."""
        with self._lock:
            now = self.clock()
            self._trim(now)
            while len(self._sent) < self.limit:
                self._sent.append(now)


class ReadOnlyTransport(httpx.BaseTransport):
    """Lets out only Konimbo's four reads: a GET with no body to ``/orders``, ``/orders/{id}``,
    ``/items`` or ``/items/{id}`` below ``base_path``. Anything else is refused before it
    leaves the process, so safe mode cannot change the store whatever the code above it asks
    for."""

    def __init__(self, inner: httpx.BaseTransport, base_path: str = "") -> None:
        self._inner = inner
        self._base_path = base_path.rstrip("/")

    def allows(self, request: httpx.Request) -> bool:
        path = request.url.path
        if request.method != "GET" or not path.startswith(self._base_path):
            return False
        if request.headers.get("content-length", "0") != "0" or request.content:
            return False
        return READ_PATHS.fullmatch(path[len(self._base_path) :]) is not None

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if not self.allows(request):
            logger.error(
                "A request to Konimbo was refused: this client is read only",
                extra={"event": {"code": "konimbo_read_only", "method": request.method}},
            )
            raise ProviderError("konimbo_read_only", sent=False)
        return self._inner.handle_request(request)

    def close(self) -> None:
        self._inner.close()


class KonimboClient:
    def __init__(
        self,
        token: str,
        *,
        budget: int | RequestBudget,
        transport: httpx.BaseTransport | None = None,
        base_url: str = BASE_URL,
        clock: Callable[[], float] = time.monotonic,
        read_only: bool = False,
    ) -> None:
        self._token = token
        self._budget = budget if isinstance(budget, RequestBudget) else RequestBudget(budget, clock)
        self.read_only = read_only
        self._may_write: Callable[[str], bool] | None = None
        if read_only:
            transport = ReadOnlyTransport(
                transport or httpx.HTTPTransport(trust_env=False),
                base_path=httpx.URL(base_url).path,
            )
        self._client = httpx.Client(
            base_url=base_url,
            timeout=TIMEOUT,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            headers={"Accept": "application/json"},
        )

    @property
    def requests_left(self) -> int:
        return self._budget.left

    @property
    def budget(self) -> RequestBudget:
        """The token's request budget, for another client of the same token to share."""
        return self._budget

    def guard_writes(self, may_write: Callable[[str], bool]) -> None:
        """Ask ``may_write`` with the order's number before each write. Normal mode on trial
        lets out writes to the trial's orders only, whatever the rest of the service asked."""
        self._may_write = may_write

    def close(self) -> None:
        self._client.close()

    # Requests.

    def _listing(self, path: str, params: dict[str, str]) -> httpx.Response:
        """A page of a listing; a 404 answer is Konimbo saying it found nothing."""
        return self._request("GET", path, params=params, missing_ok=True)

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        body: dict[str, Any] | None = None,
        missing_ok: bool = False,
    ) -> httpx.Response:
        self._budget.take()
        query = {"token": self._token, **(params or {})}
        write = method != "GET"
        try:
            if body is not None:
                response = self._client.request(
                    method, path, params=query, json={"token": self._token, **body}
                )
            else:
                response = self._client.request(method, path, params=query)
        except httpx.ConnectError, httpx.ConnectTimeout:
            self._unreachable(method, path, "connect")
            raise ProviderError("konimbo_unavailable", retryable=True, sent=False) from None
        except httpx.HTTPError as failure:
            # The request may have arrived: a write is uncertain until read back.
            self._unreachable(method, path, type(failure).__name__)
            raise ProviderError("konimbo_unavailable", retryable=True, sent=write) from None
        self._observe_limit(response)
        if missing_ok and response.status_code == 404:
            # A listing with nothing in it, as Konimbo documents.
            return response
        if response.status_code != 200:
            # The status and the endpoint, never the URL (the token is in it) or the body.
            logger.warning(
                "Konimbo answered with an error",
                extra={
                    "event": {
                        "status": response.status_code,
                        "method": method,
                        "endpoint": re.sub(r"/\d+", "/{id}", path),
                    }
                },
            )
        if response.status_code == 401:
            if self._blocked(response):
                self._budget.exhaust()
                raise ProviderError("konimbo_rate_limited", retryable=True, sent=False)
            raise ProviderError("konimbo_unauthorized", sent=False)
        if response.status_code == 404:
            raise ProviderError("konimbo_order_not_found", sent=False)
        if response.status_code in (400, 422):
            raise ProviderError("konimbo_rejected", sent=False)
        if response.status_code == 429:
            self._budget.exhaust()
            raise ProviderError("konimbo_rate_limited", retryable=True, sent=False)
        if response.status_code >= 500:
            raise ProviderError("konimbo_unavailable", retryable=True, sent=write)
        if response.status_code != 200:
            raise ProviderError("konimbo_unexpected_response", sent=write)
        return response

    def _unreachable(self, method: str, path: str, error: str) -> None:
        logger.warning(
            "Konimbo could not be reached",
            extra={
                "event": {
                    "method": method,
                    "endpoint": re.sub(r"/\d+", "/{id}", path),
                    "error": error,
                }
            },
        )

    def _observe_limit(self, response: httpx.Response) -> None:
        current = response.headers.get("x-rate-limit-current")
        maximum = response.headers.get("x-rate-limit-maximum")
        if (
            current
            and maximum
            and current.isdigit()
            and maximum.isdigit()
            and int(current) >= int(maximum) - 2
        ):
            logger.warning("Konimbo's request window is almost used up")
            self._budget.exhaust()

    def _blocked(self, response: httpx.Response) -> bool:
        current = response.headers.get("x-rate-limit-current")
        maximum = response.headers.get("x-rate-limit-maximum")
        return bool(
            current
            and maximum
            and current.isdigit()
            and maximum.isdigit()
            and int(current) >= int(maximum)
        )

    def _json(self, response: httpx.Response) -> Any:
        try:
            return response.json()
        except ValueError:
            unexpected("answer", "JSON")

    # The store port.

    def list_orders(
        self,
        status: str | None,
        created_after: datetime | None,
        *,
        payment_status: str | None = None,
        limit: int | None = None,
        reserve: int = 0,
    ) -> Iterator[StoreOrder]:
        """Every order of a listing, page by page. A page is asked for only while more than
        ``reserve`` requests are left, so the writes keep their room; a listing cut short raises
        (``konimbo_rate_limited``, or ``konimbo_listing_too_long`` past ``MAX_PAGES``), after the
        orders of the pages read."""
        params = {"attributes": ORDER_FIELDS, "sort_by": "id"}
        if created_after is not None:
            params["created_at_min"] = created_after.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        if status:
            params["status_option_title"] = status
        if payment_status:
            params["payment_status"] = payment_status
        page: int | None = 1
        seen_pages: set[int] = set()
        count = 0
        while page is not None and page not in seen_pages:
            if len(seen_pages) >= MAX_PAGES:
                logger.warning(
                    "A Konimbo listing has more pages than the import reads",
                    extra={"event": {"code": "konimbo_listing_too_long", "pages": MAX_PAGES}},
                )
                raise ProviderError("konimbo_listing_too_long", sent=False)
            if reserve and self._budget.left <= reserve:
                raise ProviderError("konimbo_rate_limited", retryable=True, sent=False)
            seen_pages.add(page)
            response = self._listing("/orders", {**params, "page": str(page)})
            if response.status_code == 404:
                return
            data = self._json(response)
            if not isinstance(data, list):
                unexpected("orders", f"a list, not {type(data).__name__}")
            for entry in data:
                if isinstance(entry, dict):
                    yield parse_order(entry)
                    count += 1
                    if limit is not None and count >= limit:
                        return
            page = _following_order_page(response.headers, page) if data else None

    def get_order(self, order_id: str) -> StoreOrder:
        response = self._request(
            "GET", f"/orders/{_path(order_id)}", params={"attributes": ORDER_FIELDS}
        )
        data = self._json(response)
        if not isinstance(data, dict):
            raise ProviderError("konimbo_unexpected_response", sent=False)
        return parse_order(data)

    def append_status(
        self, order_id: str, *, title: str, comment: str, username: str
    ) -> StoreOrder:
        if self.read_only:
            raise ProviderError("konimbo_read_only", sent=False)
        if self._may_write is not None and not self._may_write(order_id):
            raise ProviderError("trial_other_order", sent=False)
        status: dict[str, str] = {"status_option_title": title, "username": username}
        if comment:
            status["comment"] = comment
        response = self._request(
            "PUT",
            f"/orders/{_path(order_id)}",
            params={"attributes": ORDER_FIELDS},
            body={"order": {"statuses": [status]}},
        )
        data = self._json(response)
        if not isinstance(data, dict):
            raise ProviderError("konimbo_unexpected_response", sent=True)
        try:
            return parse_order(data)
        except ProviderError:
            raise ProviderError("konimbo_unexpected_response", sent=True) from None

    def get_product(self, item_id: str) -> ProductInfo | None:
        try:
            response = self._request(
                "GET", f"/items/{_path(item_id)}", params={"attributes": ITEM_FIELDS}
            )
        except ProviderError as error:
            if error.code == "konimbo_order_not_found":
                return None
            raise
        data = self._json(response)
        if not isinstance(data, dict):
            return None
        urls = _image_urls(data)
        return ProductInfo(
            item_id=item_id,
            title=_text(data.get("title")),
            image_url=urls[0] if urls else None,
            alternate_images=urls[1:],
        )

    def list_products(self, page: int) -> ProductPage:
        """One page of the catalog (Konimbo pages by 20), oldest product first, so a new
        product joins the last page instead of moving the others."""
        if page < 1 or page > 10_000:
            raise ProviderError("konimbo_rejected", sent=False)
        response = self._listing(
            "/items", {"attributes": PRODUCT_FIELDS, "sort_by": "id", "page": str(page)}
        )
        if response.status_code == 404:
            # An empty catalog, or a page past its end.
            return ProductPage(products=(), next_page=None, total=None)
        data = self._json(response)
        if not isinstance(data, list):
            unexpected("items", f"a list, not {type(data).__name__}")
        products = tuple(
            product
            for entry in data
            if isinstance(entry, dict) and (product := parse_product(entry)) is not None
        )
        total = response.headers.get("x-pagination-total", "")
        following = next_page(response.headers.get("x-pagination-links")) if data else None
        return ProductPage(
            products=products,
            next_page=following if following is not None and following > page else None,
            total=int(total) if total.isdigit() else None,
        )


def _image_urls(data: dict[str, Any]) -> tuple[str, ...]:
    raw = data.get("images")
    entries: list[object] = raw if isinstance(raw, list) else [raw]
    images = [entry if isinstance(entry, dict) else {"url": entry} for entry in entries]
    images.sort(key=lambda image: _quantity(image.get("position") or 0))
    candidates = [
        value
        for image in images
        for field in ("url", "image_url", "image_path")
        if (value := _image_url(image.get(field)))
    ]
    urls = tuple(dict.fromkeys(candidates))
    return tuple(sorted(urls, key=lambda url: not url.startswith("https://")))


def _image_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    url = value.strip()
    if url.startswith(("https://", "http://")):
        return url
    if url.startswith("//"):
        return f"https:{url}"
    if url.startswith(("/system/photos/", "system/photos/")):
        return f"https://{KONIMBO_CDN}/{url.lstrip('/')}"
    return None


def _path(value: str) -> str:
    """Order and item IDs are digits; anything else never reaches the URL."""
    if not value.isdigit() or len(value) > 20:
        raise ProviderError("konimbo_order_not_found", sent=False)
    return value
