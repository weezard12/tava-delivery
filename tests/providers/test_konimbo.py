"""The Konimbo client against Konimbo's documented API, served by a mock transport."""

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from teva_delivery.domain.enums import LineKind
from teva_delivery.domain.errors import ProviderError
from teva_delivery.providers.konimbo import (
    MAX_PAGES,
    PRODUCT_FIELDS,
    KonimboClient,
    RequestBudget,
    next_page,
    parse_order,
    parse_product,
)

TOKEN = "konimbo-test-token"
SINCE = datetime(2026, 11, 1, tzinfo=UTC)


def order(number: int = 100, **fields: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": number,
        "created_at": "2026-11-25T09:30:00+02:00",
        "status_option_title": "הזמנה חדשה",
        "payment_status": "שולם",
        "name": "דנה כהן",
        "phone": "050-1234567",
        "email": "dana@example.com",
        "address": "הרצל 12, תל אביב",
        "note": "לעטוף כמתנה",
        "total_price": "118.00",
        "credit_card_details": {"number": "never read"},
        "items": [
            {"id": 7, "title": "סבון זית", "code": "SOAP", "quantity": 2, "price": "59"},
            {"id": 7, "title": "סבון זית", "code": "SOAP", "quantity": 1, "price": "0"},
        ],
        "upgrades": [{"item_id": 7, "title": "אריזת מתנה", "topic_title": "תוספות", "quantity": 1}],
        "shipping": {"id": 3, "title": "שליח עד הבית", "price": "30"},
        "statuses": [
            {
                "id": 1,
                "status_option_title": "הזמנה חדשה",
                "username": "אתר",
                "comment": "",
                "created_at": "2026-11-25T09:30:00+02:00",
            }
        ],
    }
    data.update(fields)
    return data


def client(handler: Any, budget: int = 50) -> KonimboClient:
    return KonimboClient(TOKEN, budget=budget, transport=httpx.MockTransport(handler))


def test_parse_order_keeps_what_the_warehouse_needs() -> None:
    parsed = parse_order(order())
    assert parsed.id == "100"
    assert parsed.created_at == datetime(2026, 11, 25, 7, 30, tzinfo=UTC)
    assert [line.key for line in parsed.lines] == [
        "item:7",
        "item:7#2",
        "upgrade:7:תוספות:אריזת מתנה",
    ]
    assert parsed.lines[2].kind is LineKind.UPGRADE
    assert parsed.shipping_title == "שליח עד הבית"
    assert parsed.statuses[0].title == "הזמנה חדשה"
    assert "never read" not in repr(parsed)


def test_parse_order_refuses_an_order_without_id() -> None:
    with pytest.raises(ProviderError):
        parse_order({"created_at": "2026-11-25T09:30:00Z"})


def test_quantity_selector_is_not_a_packable_upgrade() -> None:
    entry = order()
    entry["upgrades"].insert(0, {"item_id": 7, "topic_title": "בחר כמות:", "title": "כמות"})
    lines = parse_order(entry).lines
    assert [(line.title, line.quantity) for line in lines] == [
        ("סבון זית", 2),
        ("סבון זית", 1),
        ("תוספות: אריזת מתנה", 1),
    ]


def test_list_orders_follows_the_pagination_header() -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        page = request.url.params["page"]
        if page == "1":
            return httpx.Response(
                200,
                json=[order(1)],
                headers={
                    "X-Pagination-Links": '<https://api.konimbo.co.il/v1/orders?page=2>; rel="next"'
                },
            )
        return httpx.Response(200, json=[order(2)])

    orders = list(client(handler).list_orders("הזמנה חדשה", SINCE))
    assert [o.id for o in orders] == ["1", "2"]
    params = seen[0].params
    assert params["token"] == TOKEN
    assert params["status_option_title"] == "הזמנה חדשה"
    assert params["created_at_min"] == "2026-11-01T00:00:00Z"
    assert "credit_card_details" not in params["attributes"]


def test_list_orders_keeps_reading_when_the_next_link_is_missing() -> None:
    pickup = {"id": 3, "title": "נקודות איסוף BOX"}
    # The first three pages have 51 paid pickup orders, plus nine courier orders.
    # The remaining 26 pickup orders are beyond the missing link.
    orders = [order(number, shipping=pickup) for number in range(1, 52)]
    orders.extend(order(number) for number in range(52, 61))
    orders.extend(order(number, shipping=pickup) for number in range(61, 87))
    size = 20
    pages: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        pages.append(page)
        headers = {"X-Pagination-Total": str(len(orders)), "X-Pagination-Per-Page": str(size)}
        if page != 3 and page * size < len(orders):
            headers["X-Pagination-Links"] = f'</v1/orders?page={page + 1}>; rel="next"'
        return httpx.Response(200, json=orders[(page - 1) * size : page * size], headers=headers)

    found = list(client(handler).list_orders("הזמנה חדשה", None))
    assert pages == [1, 2, 3, 4, 5]
    assert len({found_order.id for found_order in found}) == len(orders)
    assert sum(found_order.shipping_title == pickup["title"] for found_order in found) == 77


def test_a_listing_konimbo_found_nothing_in_is_empty_not_an_error(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Konimbo documents 404 "No results found" for a listing with nothing in it: a stage with
    # no orders must not stop the import of the stages after it.
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "No results found"})

    konimbo = client(handler)
    with caplog.at_level("WARNING", logger="teva_delivery.konimbo"):
        assert list(konimbo.list_orders("איחוד הזמנות", None)) == []
    assert caplog.records == []
    empty = konimbo.list_products(1)
    assert (empty.products, empty.next_page) == ((), None)
    # One order that is not there is still an error.
    with pytest.raises(ProviderError) as missing:
        konimbo.get_order("5")
    assert missing.value.code == "konimbo_order_not_found"


def test_list_orders_filters_by_payment_and_reads_every_age() -> None:
    seen: list[httpx.URL] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(200, json=[order(1)])

    list(client(handler).list_orders("איחוד הזמנות", None, payment_status="שולם"))
    params = seen[0].params
    assert (params["status_option_title"], params["payment_status"]) == ("איחוד הזמנות", "שולם")
    # No date limit, as the office's lists have none.
    assert "created_at_min" not in params


def test_a_listing_stops_before_the_reserve_and_after_too_many_pages() -> None:
    def endless(request: httpx.Request) -> httpx.Response:
        page = int(request.url.params["page"])
        following = f'<https://api.konimbo.co.il/v1/orders?page={page + 1}>; rel="next"'
        return httpx.Response(200, json=[order(page)], headers={"X-Pagination-Links": following})

    # The writes keep their room: no page is asked for once only the reserve is left.
    konimbo = client(endless, budget=10)
    read: list[str] = []

    def collect(**options: Any) -> None:
        read.extend(found.id for found in konimbo.list_orders(None, None, **options))

    with pytest.raises(ProviderError) as short:
        collect(reserve=7)
    assert short.value.code == "konimbo_rate_limited"
    assert (read, konimbo.requests_left) == (["1", "2", "3"], 7)

    # A listing longer than the import reads is cut short, never taken for the whole of it.
    konimbo = client(endless, budget=100)
    read.clear()
    with pytest.raises(ProviderError) as long:
        collect()
    assert long.value.code == "konimbo_listing_too_long"
    assert len(read) == MAX_PAGES


def test_list_orders_stops_at_the_limit() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[order(1), order(2), order(3)])

    assert len(list(client(handler).list_orders(None, SINCE, limit=2))) == 2


def test_append_status_sends_the_documented_body() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "PUT"
        assert request.url.path == "/v1/orders/100"
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json=order(status_option_title="ממתין לאיסוף"))

    updated = client(handler).append_status(
        "100", title="ממתין לאיסוף", comment="נארז", username="מחסן"
    )
    assert updated.status_title == "ממתין לאיסוף"
    assert bodies == [
        {
            "token": TOKEN,
            "order": {
                "statuses": [
                    {"status_option_title": "ממתין לאיסוף", "username": "מחסן", "comment": "נארז"}
                ]
            },
        }
    ]


@pytest.mark.parametrize(
    ("status", "headers", "code", "retryable"),
    [
        (401, {}, "konimbo_unauthorized", False),
        (
            401,
            {"X-Rate-Limit-Current": "100", "X-Rate-Limit-Maximum": "100"},
            "konimbo_rate_limited",
            True,
        ),
        (404, {}, "konimbo_order_not_found", False),
        (422, {}, "konimbo_rejected", False),
        (429, {}, "konimbo_rate_limited", True),
        (503, {}, "konimbo_unavailable", True),
    ],
)
def test_errors_have_stable_codes(
    status: int, headers: dict[str, str], code: str, retryable: bool
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, headers=headers)

    with pytest.raises(ProviderError) as error:
        client(handler).get_order("100")
    assert (error.value.code, error.value.retryable) == (code, retryable)


def test_a_write_that_timed_out_may_have_been_sent() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(ProviderError) as error:
        client(handler).append_status("100", title="x", comment="", username="מחסן")
    assert error.value.sent is True


def test_a_refused_connection_sent_nothing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ProviderError) as error:
        client(handler).append_status("100", title="x", comment="", username="מחסן")
    assert error.value.sent is False


def test_only_numeric_ids_reach_the_url() -> None:
    def handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - never called
        raise AssertionError("no request expected")

    with pytest.raises(ProviderError):
        client(handler).get_order("../items")


def test_product_images_come_from_the_first_https_image() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/items/8":
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "id": 7,
                "title": "סבון",
                "images": [
                    {"url": "http://insecure/x.jpg", "position": 0},
                    {"url": "https://cdn.example/b.jpg", "position": 2},
                    {"url": "https://cdn.example/a.jpg", "position": 1},
                    {"image_path": "/system/photos/123/original/a.jpg", "position": 3},
                ],
            },
        )

    product = client(handler).get_product("7")
    assert product is not None and product.image_url == "https://cdn.example/a.jpg"
    assert product.alternate_images == (
        "https://cdn.example/b.jpg",
        "https://d3m9l0v76dty0.cloudfront.net/system/photos/123/original/a.jpg",
        "http://insecure/x.jpg",
    )
    assert client(handler).get_product("8") is None


def test_the_request_budget_holds_back_before_konimbo_blocks() -> None:
    now = [0.0]
    budget = RequestBudget(2, clock=lambda: now[0])
    budget.take()
    budget.take()
    with pytest.raises(ProviderError) as error:
        budget.take()
    assert error.value.code == "konimbo_rate_limited"
    now[0] = 601
    budget.take()
    assert budget.left == 1


def test_konimbo_near_its_limit_stops_the_client() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=order(), headers={"X-Rate-Limit-Current": "99", "X-Rate-Limit-Maximum": "100"}
        )

    konimbo = client(handler)
    konimbo.get_order("100")
    assert konimbo.requests_left == 0


def test_next_page() -> None:
    header = (
        '<https://api.konimbo.co.il/v1/orders?page=1>; rel="prev", '
        '<https://api.konimbo.co.il/v1/orders?attributes=id,shipping&page=3>; rel="next"'
    )
    assert next_page(header) == 3
    assert next_page(None) is None


def test_a_read_only_client_reads_and_never_writes() -> None:
    sent: list[str] = []

    def konimbo(request: httpx.Request) -> httpx.Response:
        sent.append(request.method)
        return httpx.Response(200, json=order())

    store = KonimboClient(TOKEN, budget=50, transport=httpx.MockTransport(konimbo), read_only=True)
    assert store.get_order("100").id == "100"
    with pytest.raises(ProviderError) as refused:
        store.append_status("100", title="ממתין לאיסוף", comment="", username="מחסן")
    assert (refused.value.code, refused.value.sent) == ("konimbo_read_only", False)
    # Below the client too: the transport refuses any request that is not a read.
    for method in ("PUT", "POST", "PATCH", "DELETE"):
        with pytest.raises(ProviderError) as blocked:
            store._client.request(method, "/orders/100", json={"order": {}})
        assert blocked.value.code == "konimbo_read_only"
    assert sent == ["GET"]
    store.close()


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PUT", "orders/100", {"order": {"statuses": []}}),
        ("POST", "orders", {"order": {}}),
        ("PATCH", "orders/100", {"order": {}}),
        ("DELETE", "orders/100", None),
        ("HEAD", "orders/100", None),
        ("OPTIONS", "orders", None),
        ("PUT", "items/7", {"item": {"quantity": "5"}}),
        ("POST", "items", {"item": {}}),
        ("DELETE", "items/7", None),
        # A GET that carries a body, or goes anywhere but the four documented reads.
        ("GET", "orders/100", {"order": {"statuses": []}}),
        ("GET", "items", {"item": {"quantity": "5"}}),
        ("GET", "orders/100/statuses", None),
        ("GET", "orders/abc", None),
        ("GET", "customers", None),
        ("GET", "store_categories", None),
        ("GET", "items/0", {"item": {}}),
        ("GET", "items/7/inventory", None),
        ("GET", "https://api.konimbo.co.il/v2/orders", None),
        ("GET", "https://api.konimbo.co.il/orders", None),
    ],
)
def test_a_read_only_client_lets_out_only_the_four_reads(
    method: str, path: str, body: dict[str, Any] | None
) -> None:
    sent: list[str] = []

    def konimbo(request: httpx.Request) -> httpx.Response:
        sent.append(f"{request.method} {request.url.path}")
        listing = request.url.path.endswith(("/orders", "/items"))
        return httpx.Response(200, json=[] if listing else order())

    store = KonimboClient(TOKEN, budget=50, transport=httpx.MockTransport(konimbo), read_only=True)
    with pytest.raises(ProviderError) as refused:
        store._client.request(method, path, params={"token": TOKEN}, json=body)
    assert (refused.value.code, refused.value.sent) == ("konimbo_read_only", False)
    assert sent == []
    # The four reads the service uses still go out, to Konimbo's documented paths.
    store.get_order("100")
    list(store.list_orders(None, datetime(2026, 11, 1, tzinfo=UTC)))
    store.get_product("7")
    store.list_products(1)
    assert sent == [
        "GET /v1/orders/100",
        "GET /v1/orders",
        "GET /v1/items/7",
        "GET /v1/items",
    ]
    store.close()


def test_two_clients_of_one_token_share_its_budget() -> None:
    def konimbo(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=order())

    normal = KonimboClient(TOKEN, budget=5, transport=httpx.MockTransport(konimbo))
    safe = KonimboClient(
        TOKEN, budget=normal.budget, transport=httpx.MockTransport(konimbo), read_only=True
    )
    for _ in range(3):
        normal.get_order("100")
    assert safe.requests_left == 2
    safe.get_order("100")
    safe.get_order("100")
    with pytest.raises(ProviderError) as limited:
        normal.get_order("100")
    assert limited.value.code == "konimbo_rate_limited"


def test_the_catalog_is_read_a_page_at_a_time_with_its_stock() -> None:
    asked: list[dict[str, str]] = []
    links = (
        '<https://api.konimbo.co.il/v1/items?page=1>; rel="first", '
        '<https://api.konimbo.co.il/v1/items?page=3>; rel="next"'
    )

    def konimbo(request: httpx.Request) -> httpx.Response:
        asked.append(dict(request.url.params))
        items: list[Any] = [
            {"id": 7, "title": "סבון", "code": "SOAP", "quantity": "12", "visible": True},
            {"id": "8", "title": "שמן", "code": None, "quantity": -3.0, "visible": "false"},
            {
                "id": 9,
                "title": "מארז",
                "quantity": None,
                "inventory": [
                    {
                        "id": 1,
                        "code": "GIFT-S",
                        "upgrade_topic_title": "גודל",
                        "upgrade_title": "קטן",
                        "free": "4",
                        "price": "0",
                    },
                    {"code": "GIFT-L", "free": "lots"},
                    {"free": 3},
                    "not an entry",
                ],
            },
            {"id": "abc", "title": "no id"},
            {"title": "no id at all"},
            "not an item",
            {"id": 10, "quantity": "", "cost": "secret cost"},
        ]
        headers = {"X-Pagination-Links": links, "X-Pagination-Total": "41"}
        return httpx.Response(200, json=items, headers=headers)

    page = client(konimbo).list_products(2)
    assert asked == [{"token": TOKEN, "attributes": PRODUCT_FIELDS, "sort_by": "id", "page": "2"}]
    assert (page.next_page, page.total) == (3, 41)
    assert [(p.item_id, p.code, p.quantity, p.visible) for p in page.products] == [
        ("7", "SOAP", 12, True),
        ("8", None, -3, False),
        ("9", None, None, None),
        ("10", None, None, None),
    ]
    variants = page.products[2].variants
    assert [(v.code, v.title, v.free) for v in variants] == [
        ("GIFT-S", "גודל: קטן", 4),
        ("GIFT-L", None, None),
    ]
    assert parse_product({"id": 11, "quantity": True}) is not None
    assert parse_product({"id": 11, "quantity": "1e30"}).quantity is None  # type: ignore[union-attr]


def test_the_catalog_listing_stops_where_konimbo_says_and_refuses_odd_answers() -> None:
    def last_page(request: httpx.Request) -> httpx.Response:
        back = '<https://api.konimbo.co.il/v1/items?page=1>; rel="next"'
        return httpx.Response(200, json=[{"id": 1}], headers={"X-Pagination-Links": back})

    page = client(last_page).list_products(4)
    # A "next" link that goes back would read the catalog in circles.
    assert (page.next_page, page.total) == (None, None)

    empty = client(lambda request: httpx.Response(200, json=[])).list_products(1)
    assert (empty.products, empty.next_page) == ((), None)

    with pytest.raises(ProviderError) as odd:
        client(lambda request: httpx.Response(200, json={"items": []})).list_products(1)
    assert odd.value.code == "konimbo_unexpected_response"
    with pytest.raises(ProviderError) as refused:
        client(lambda request: httpx.Response(200, json=[])).list_products(0)
    assert refused.value.code == "konimbo_rejected"
