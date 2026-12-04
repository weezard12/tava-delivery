"""The mock Konimbo store: its state, its API as the real Konimbo client reads it, and its CLI."""

import json
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.errors import ProviderError
from teva_delivery.domain.mock_orders import MockOrderOptions, MockStatuses
from teva_delivery.mock_konimbo import __main__ as cli
from teva_delivery.mock_konimbo.app import RateWindow, create_app
from teva_delivery.mock_konimbo.store import (
    CARGO_USERNAME,
    DELIVERY_NOTES,
    FIRST_GENERATED,
    FIRST_SHIPMENT,
    PACKING_NOTES,
    MockOptions,
    MockStore,
)
from teva_delivery.providers.demo import BOX, HOME, SELF_PICKUP, cargo_comment
from teva_delivery.providers.konimbo import KonimboClient
from teva_delivery.providers.mock_admin import MockStoreAdmin

from ..support import START, app_transport

TOKEN = "mock-konimbo-token"
URL = "http://konimbo.test/v1"


@pytest.fixture
def store(tmp_path: Path, clock: ManualClock) -> MockStore:
    created = MockStore(tmp_path / "konimbo-mock.json", clock=clock)
    created.reset()
    return created


def client(store: MockStore, **options: Any) -> KonimboClient:
    app = create_app(store, TOKEN, **options)
    return KonimboClient(TOKEN, budget=90, transport=app_transport(app), base_url=URL)


def history(store: MockStore, order_id: str) -> list[tuple[str, str, str]]:
    order = store.order(order_id)
    assert order is not None
    return [
        (entry["status_option_title"], entry["username"], entry["comment"])
        for entry in order["statuses"]
    ]


def shipping_order(store: MockStore, *, ships: bool) -> str:
    for order in store.summary():
        if (order["shipping"]["title"] != SELF_PICKUP) == ships:
            return str(order["id"])
    raise AssertionError("No such demo order")


# The store.


def test_reset_starts_with_the_demo_orders(tmp_path: Path, clock: ManualClock) -> None:
    store = MockStore(tmp_path / "data" / "mock.json", clock=clock)
    assert not store.exists()
    orders = store.reset(3, seed=7)
    assert store.exists()
    assert orders[0] == "20001"
    assert orders[-3:] == [str(FIRST_GENERATED + offset) for offset in range(3)]
    # Another store on the same file sees the same orders: the file is the state.
    assert [order["id"] for order in MockStore(store.path).summary()] == [
        int(number) for number in orders
    ]


def test_new_orders_look_like_store_orders(store: MockStore, clock: ManualClock) -> None:
    added = store.add(30, seed=1)
    assert added == [str(FIRST_GENERATED + offset) for offset in range(30)]
    statuses = set()
    for number in added:
        order = store.order(number)
        assert order is not None
        statuses.add(order["status_option_title"])
        assert 1 <= len(order["items"]) <= 4
        assert order["payment_status"] == "שולם"
        assert order["email"].endswith("@example.com")
        assert (
            clock() - timedelta(minutes=91) < datetime.fromisoformat(order["created_at"]) < clock()
        )
        if order["status_option_title"] == "איחוד הזמנות":
            assert "לצרף את ההזמנה הקודמת" in order["note"]
    assert {"הזמנה חדשה", "משלוחים דחופים/מיוחדים"} <= statuses
    assert store.add(2, status="ממתין למלאי") == [
        str(FIRST_GENERATED + 30),
        str(FIRST_GENERATED + 31),
    ]
    order = store.order(str(FIRST_GENERATED + 31))
    assert order is not None and order["status_option_title"] == "ממתין למלאי"


def test_orders_filter_by_status_and_time_and_come_in_pages(
    tmp_path: Path, clock: ManualClock
) -> None:
    store = MockStore(tmp_path / "mock.json", clock=clock, options=MockOptions(per_page=2))
    everything = store.reset()
    first = store.orders(None, None, 1)
    assert [str(order["id"]) for order in first.orders] == everything[:2]
    assert first.has_next
    last_page = (len(everything) + 1) // 2
    assert not store.orders(None, None, last_page).has_next
    assert store.orders(None, None, last_page + 1).orders == []
    title = "משלוחים דחופים/מיוחדים"
    urgent = store.orders(title, None, 1).orders
    assert urgent and all(order["status_option_title"] == title for order in urgent)
    assert store.orders(None, clock() + timedelta(minutes=1), 1).orders == []


def test_a_note_adds_history_and_a_status_changes_the_order(store: MockStore) -> None:
    number = shipping_order(store, ships=True)
    store.append_statuses(
        number, [{"status_option_title": "הערת מחסן", "username": "מחסן", "comment": "נארז"}]
    )
    order = store.order(number)
    assert order is not None and order["status_option_title"] != "הערת מחסן"
    assert history(store, number)[-1] == ("הערת מחסן", "מחסן", "נארז")

    store.append_statuses(number, [{"status_option_title": "בהכנה במחסן"}])
    order = store.order(number)
    assert order is not None and order["status_option_title"] == "בהכנה במחסן"
    assert history(store, number)[-1] == ("בהכנה במחסן", "", "")


def test_a_cargo_status_sends_the_order_to_cargo_once(store: MockStore) -> None:
    number = shipping_order(store, ships=True)
    store.append_statuses(number, [{"status_option_title": "ממתין לאיסוף", "username": "מחסן"}])
    store.append_statuses(number, [{"status_option_title": "נשלח ל-Cargo", "username": "מחסן"}])
    sent = [entry for entry in history(store, number) if entry[1] == CARGO_USERNAME]
    assert sent == [("ממתין לאיסוף", CARGO_USERNAME, cargo_comment(FIRST_SHIPMENT))]

    # The next order gets the next shipment number; self pickup is never sent.
    other = next(
        str(order["id"])
        for order in store.summary()
        if order["shipping"]["title"] != SELF_PICKUP and str(order["id"]) != number
    )
    store.append_statuses(other, [{"status_option_title": "ממתין לאיסוף"}])
    assert history(store, other)[-1][2] == cargo_comment(FIRST_SHIPMENT + 1)
    pickup = shipping_order(store, ships=False)
    store.append_statuses(pickup, [{"status_option_title": "ממתין לאיסוף"}])
    assert all(entry[1] != CARGO_USERNAME for entry in history(store, pickup))


def test_the_status_options_can_change(tmp_path: Path, clock: ManualClock) -> None:
    options = MockOptions(statuses=("חדש", "מוכן"), cargo_statuses=("מוכן",))
    store = MockStore(tmp_path / "mock.json", clock=clock, options=options)
    number = store.reset(1, seed=3)[0]
    store.append_statuses(number, [{"status_option_title": "ממתין לאיסוף"}])
    order = store.order(number)
    assert order is not None and order["status_option_title"] != "ממתין לאיסוף"
    store.append_statuses(number, [{"status_option_title": "מוכן"}])
    order = store.order(number)
    assert order is not None and order["status_option_title"] == "מוכן"
    assert history(store, number)[-1][1] == CARGO_USERNAME


def test_unknown_orders_and_items(store: MockStore) -> None:
    assert store.order("1") is None
    assert store.append_statuses("1", [{"status_option_title": "נשלח"}]) is None
    assert store.item("1001") == {
        "id": 1001,
        "title": "סרום שפע לשיער 50 מ״ל",
        "code": "SRM-50",
        "quantity": 3,
        "visible": True,
        "images": [],
    }
    assert store.item("9") is None


def test_a_failed_save_leaves_the_file_as_it_was(
    store: MockStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = store.path.read_bytes()

    def broken(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(json, "dump", broken)
    with pytest.raises(OSError, match="disk full"):
        store.add()
    assert store.path.read_bytes() == before
    assert sorted(path.name for path in store.path.parent.iterdir()) == [
        "konimbo-mock.json",
        "konimbo-mock.json.lock",
    ]


# The API, through the real Konimbo client.


def test_the_client_reads_every_page(tmp_path: Path, clock: ManualClock) -> None:
    store = MockStore(tmp_path / "mock.json", clock=clock, options=MockOptions(per_page=3))
    everything = store.reset(4, seed=2)
    konimbo = client(store)
    found = list(konimbo.list_orders(None, START - timedelta(days=30)))
    assert [order.id for order in found] == everything
    assert konimbo.requests_left == 90 - (len(everything) + 2) // 3
    urgent = list(konimbo.list_orders("משלוחים דחופים/מיוחדים", START - timedelta(days=30)))
    assert urgent and {order.status_title for order in urgent} == {"משלוחים דחופים/מיוחדים"}
    assert list(konimbo.list_orders(None, START + timedelta(hours=1))) == []


def test_the_client_writes_a_status_and_reads_the_shipment_back(store: MockStore) -> None:
    konimbo = client(store)
    number = shipping_order(store, ships=True)
    order = konimbo.get_order(number)
    assert order.id == number and order.lines
    written = konimbo.append_status(number, title="ממתין לאיסוף", comment="", username="מחסן")
    assert written.status_title == "ממתין לאיסוף"
    assert [status.comment for status in written.statuses][-1] == cargo_comment(FIRST_SHIPMENT)
    noted = konimbo.append_status(number, title="הערת מחסן", comment="[מחסן #1]", username="מחסן")
    assert noted.status_title == "ממתין לאיסוף"
    assert noted.statuses[-1].comment == "[מחסן #1]"


def test_the_client_reads_products_without_pictures(store: MockStore) -> None:
    konimbo = client(store)
    product = konimbo.get_product("1002")
    assert product is not None
    assert (product.title, product.image_url) == ("סבון זית טבעי", None)
    assert konimbo.get_product("4242") is None


def test_the_client_sees_konimbos_refusals(store: MockStore) -> None:
    with pytest.raises(ProviderError) as unknown:
        client(store).get_order("99999")
    assert unknown.value.code == "konimbo_order_not_found"

    stranger = KonimboClient(
        "wrong", budget=10, transport=app_transport(create_app(store, TOKEN)), base_url=URL
    )
    with pytest.raises(ProviderError) as refused:
        stranger.get_order("20001")
    assert refused.value.code == "konimbo_unauthorized"


def test_the_window_runs_out_like_konimbos() -> None:
    now = [0.0]
    window = RateWindow(2, lambda: now[0])
    assert window.take() == (1, True)
    assert window.take() == (2, True)
    assert window.take() == (2, False)
    now[0] = 600
    assert window.take() == (1, True)


# The API, as raw requests.


@pytest.fixture
def raw(store: MockStore) -> TestClient:
    return TestClient(create_app(store, TOKEN, limit=4, rate_clock=lambda: 0.0))


def test_the_api_checks_the_token_and_counts_requests(raw: TestClient) -> None:
    assert raw.get("/healthz").json() == {"status": "ok"}
    assert raw.get("/v1/orders", params={"token": "nope"}).status_code == 401
    answer = raw.get("/v1/orders/20001", params={"token": TOKEN, "attributes": "id,status"})
    assert answer.status_code == 200
    assert answer.json() == {"id": 20001}
    assert answer.headers["x-rate-limit-current"] == "1"
    assert answer.headers["x-rate-limit-maximum"] == "4"
    for _ in range(3):
        assert raw.get("/v1/items/1001", params={"token": TOKEN}).status_code == 200
    blocked = raw.get("/v1/items/1001", params={"token": TOKEN})
    assert blocked.status_code == 401
    assert blocked.headers["x-rate-limit-current"] == "4"


def test_the_next_page_link_has_no_token(tmp_path: Path, clock: ManualClock) -> None:
    store = MockStore(tmp_path / "mock.json", clock=clock, options=MockOptions(per_page=2))
    store.reset()
    raw = TestClient(create_app(store, TOKEN))
    answer = raw.get("/v1/orders", params={"token": TOKEN, "status_option_title": "הזמנה חדשה"})
    link = answer.headers["x-pagination-links"]
    assert TOKEN not in link
    assert link.endswith('page=2>; rel="next"')


@pytest.mark.parametrize(
    "params",
    [{"page": "0"}, {"page": "two"}, {"created_at_min": "yesterday"}],
)
def test_bad_queries_are_refused(raw: TestClient, params: dict[str, str]) -> None:
    assert raw.get("/v1/orders", params={"token": TOKEN, **params}).status_code == 400


def test_a_naive_time_is_utc(raw: TestClient) -> None:
    answer = raw.get("/v1/orders", params={"token": TOKEN, "created_at_min": "2026-10-01T07:00:00"})
    assert answer.status_code == 200 and answer.json()


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        {"order": {"statuses": []}},
        {"order": {"statuses": [{"status_option_title": "נשלח"}], "note": "x"}},
        {"order": {"statuses": ["נשלח"]}},
        {"order": {"statuses": [{"status_option_title": " "}]}},
        {"order": {"statuses": [{"status_option_title": "נשלח", "comment": 5}]}},
        {"order": {"statuses": [{"status_option_title": "נשלח", "comment": "x" * 2001}]}},
        {"order": "statuses"},
    ],
)
def test_only_status_writes_are_accepted(raw: TestClient, body: Any) -> None:
    content = body if isinstance(body, str) else json.dumps({"token": TOKEN, **body})
    answer = raw.put(
        "/v1/orders/20001",
        params={"token": TOKEN},
        content=content,
        headers={"Content-Type": "application/json"},
    )
    assert answer.status_code == 422


def test_the_token_may_come_in_the_body(raw: TestClient, store: MockStore) -> None:
    body = {
        "token": TOKEN,
        "order": {"statuses": [{"status_option_title": "נשלח", "comment": None}]},
    }
    answer = raw.put("/v1/orders/20001", json=body)
    assert answer.status_code == 200
    assert answer.json()["status_option_title"] == "נשלח"
    assert raw.put("/v1/orders/abc", json=body).status_code == 404
    assert raw.put("/v1/orders/99999", json=body).status_code == 404
    assert raw.get("/v1/orders/abc", params={"token": TOKEN}).status_code == 404


def test_the_app_needs_a_token(store: MockStore) -> None:
    with pytest.raises(ValueError, match="token"):
        create_app(store, "")


# The command line.


def run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = cli.main(args)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_the_command_line_changes_the_orders(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = str(tmp_path / "mock.json")
    code, out, _ = run(capsys, "--data", data, "reset", "--extra", "2")
    assert code == 0 and out.startswith("The mock store has ")
    assert f"to {FIRST_GENERATED + 1}." in out
    code, out, _ = run(capsys, "--data", data, "add", "2", "--status", "מיוחדים דחופים")
    assert (code, out) == (0, f"Added: {FIRST_GENERATED + 2}, {FIRST_GENERATED + 3}\n")
    code, out, _ = run(capsys, "--data", data, "list")
    assert code == 0 and out.splitlines()[0].startswith("20001  ")
    assert f"{FIRST_GENERATED + 3}  מיוחדים דחופים" in out
    code, out, _ = run(capsys, "--data", data, "show", "20001")
    assert code == 0 and "  (אתר)" in out
    code, _, err = run(capsys, "--data", data, "show", "5")
    assert (code, err) == (1, "No order 5.\n")


def test_the_command_line_reads_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("KONIMBO_MOCK_DATA", raising=False)
    monkeypatch.setenv("TEVA_DATA_DIR", str(tmp_path))
    assert cli.default_path() == tmp_path / "konimbo-mock.json"
    monkeypatch.setenv("KONIMBO_MOCK_DATA", str(tmp_path / "other.json"))
    assert cli.default_path() == tmp_path / "other.json"
    monkeypatch.setenv("KONIMBO_MOCK_STATUSES", " חדש , מוכן,, ")
    monkeypatch.setenv("KONIMBO_MOCK_CARGO_STATUSES", "")
    built = cli.build_store(tmp_path / "x.json")
    assert built.options.statuses == ("חדש", "מוכן")
    assert built.options.cargo_statuses == ("נשלח ל-Cargo", "ממתין לאיסוף")


def test_serve_needs_a_token_and_seeds_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    data = tmp_path / "mock.json"
    monkeypatch.delenv("KONIMBO_MOCK_TOKEN", raising=False)
    code, _, err = run(capsys, "--data", str(data), "serve")
    assert code == 2 and "KONIMBO_MOCK_TOKEN" in err
    assert not data.exists()

    served: dict[str, Any] = {}

    def fake_run(app: Any, **options: Any) -> None:
        served.update(options, app=app)

    monkeypatch.setattr("uvicorn.run", fake_run)
    monkeypatch.setenv("KONIMBO_MOCK_TOKEN", TOKEN)
    code, _, _ = run(capsys, "--data", str(data), "serve", "--port", "8123")
    assert code == 0 and data.exists()
    assert (served["host"], served["port"], served["access_log"]) == ("127.0.0.1", 8123, False)


def test_the_mock_catalog_pages_with_its_stock(tmp_path: Path, clock: ManualClock) -> None:
    store = MockStore(tmp_path / "konimbo-mock.json", clock=clock, options=MockOptions(per_page=5))
    store.reset()
    konimbo = client(store)
    first = konimbo.list_products(1)
    assert (len(first.products), first.next_page, first.total) == (5, 2, 12)
    assert (first.products[0].item_id, first.products[0].quantity) == ("1001", 3)
    last = konimbo.list_products(3)
    assert (len(last.products), last.next_page) == (2, None)
    gift = next(product for product in last.products if product.item_id == "1011")
    assert [(variant.code, variant.free) for variant in gift.variants] == [
        ("GIFT-S", 4),
        ("GIFT-L", 0),
    ]
    api = TestClient(create_app(store, TOKEN))
    assert api.get("/v1/items", params={"token": TOKEN, "page": "0"}).status_code == 400
    assert api.get("/v1/items", params={"token": TOKEN, "page": "x"}).status_code == 400
    assert api.get("/v1/items", params={"token": "wrong"}).status_code == 401
    # Past the last page there is nothing: Konimbo's "No results found".
    answer = api.get("/v1/items", params={"token": TOKEN, "page": "9"})
    assert answer.status_code == 404


# Starting over with orders made to measure.


def only(**counts: Any) -> dict[str, Any]:
    """Options with no new orders but the ones named."""
    kinds = ("regular", "self_pickup", "urgent", "pickup_points", "consolidation")
    return {**dict.fromkeys(kinds, 0), "awaiting_inventory": 0, **counts}


def options_with(**fields: Any) -> MockOrderOptions:
    """Those options as the model (mypy reads ``**`` of a dict as every field's type)."""
    return MockOrderOptions.model_validate(only(**fields))


def test_a_reset_makes_the_orders_asked_for(store: MockStore) -> None:
    options = MockOrderOptions(
        demo_orders=False,
        **only(
            regular=4,
            self_pickup=1,
            urgent=2,
            pickup_points=3,
            consolidation=1,
            awaiting_inventory=2,
        ),
        min_items=2,
        max_items=3,
        max_quantity=1,
        packing_notes=100,
        delivery_notes=0,
        duplicates=2,
        seed=5,
        statuses=MockStatuses(regular="חדשה", self_pickup="חדשה", pickup_points="חדשה"),
    )
    numbers = store.reset_with(options)
    assert numbers[0] == str(FIRST_GENERATED) and len(numbers) == 13 + 2
    orders = store.summary()
    planned, again = orders[:13], orders[13:]
    assert Counter(order["status_option_title"] for order in planned) == {
        "חדשה": 8,
        "משלוחים דחופים/מיוחדים": 2,
        "איחוד הזמנות": 1,
        "ממתין למלאי": 2,
    }
    shipping = Counter(order["shipping"]["title"] for order in planned)
    assert (shipping[SELF_PICKUP], shipping[BOX], shipping[HOME]) == (1, 3, 9)
    for order in planned:
        assert 2 <= len(order["items"]) <= 3
        assert {item["quantity"] for item in order["items"]} == {1}
        assert any(note in order["note"] for note in PACKING_NOTES)
        assert not any(note in order["note"] for note in DELIVERY_NOTES)
    # Each customer is someone else, but for the two orders placed twice.
    assert len({order["phone"] for order in planned}) == 13
    for copy in again:
        original = next(order for order in planned if order["phone"] == copy["phone"])
        assert copy["items"] == original["items"] and copy["name"] == original["name"]
        assert copy["created_at"] > original["created_at"]
    # The same seed makes the same orders.
    store.reset_with(options)
    assert store.summary() == orders


def test_a_reset_can_keep_the_demo_orders(store: MockStore) -> None:
    numbers = store.reset_with(options_with(urgent=1))
    assert "20001" in numbers and numbers[-1] == str(FIRST_GENERATED)


@pytest.mark.parametrize(
    "fields",
    [
        {"min_items": 3, "max_items": 2},
        {"regular": 301},
        {**only(regular=1), "duplicates": 2},
        {"surprise": 1},
    ],
)
def test_options_that_make_no_sense_are_refused(fields: dict[str, Any]) -> None:
    with pytest.raises(ValueError, match="validation error"):
        MockOrderOptions(**fields)


def test_the_reset_call_needs_the_token_and_sensible_options(store: MockStore) -> None:
    api = TestClient(create_app(store, TOKEN))
    made = api.post(
        "/v1/mock/reset",
        json={"token": TOKEN, "options": {"demo_orders": False, **only(regular=2)}},
    )
    assert made.status_code == 200
    assert made.json() == {"orders": 2, "first": "30001", "last": "30002"}
    assert api.post("/v1/mock/reset", json={"token": "wrong", "options": {}}).status_code == 401
    for options in ({"regular": -1}, {"surprise": 1}, None):
        refused = api.post("/v1/mock/reset", json={"token": TOKEN, "options": options})
        assert refused.status_code == 422
    assert api.post("/v1/mock/reset", content=b"not json").status_code == 401


def test_the_service_resets_the_mock_through_its_own_call(store: MockStore) -> None:
    transport = app_transport(create_app(store, TOKEN))
    admin = MockStoreAdmin(TOKEN, base_url=URL, transport=transport)
    result = admin.reset(options_with(demo_orders=False, regular=1))
    assert (result.orders, result.first, result.last) == (1, "30001", "30001")
    admin.close()

    def failing(status: int) -> MockStoreAdmin:
        return MockStoreAdmin(
            TOKEN, base_url=URL, transport=httpx.MockTransport(lambda _: httpx.Response(status))
        )

    def down(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    cases = [
        (MockStoreAdmin("wrong", base_url=URL, transport=transport), "konimbo_unauthorized"),
        (failing(500), "konimbo_mock_unavailable"),
        (failing(200), "konimbo_mock_unavailable"),
        (
            MockStoreAdmin(TOKEN, base_url=URL, transport=httpx.MockTransport(down)),
            "konimbo_mock_unavailable",
        ),
        (
            MockStoreAdmin(TOKEN, base_url=URL, transport=httpx.MockTransport(slow)),
            "konimbo_mock_unavailable",
        ),
    ]
    for client_, code in cases:
        with pytest.raises(ProviderError) as error:
            client_.reset(MockOrderOptions())
        assert error.value.code == code
