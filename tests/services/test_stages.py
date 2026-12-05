"""The packing stages read as the office's lists in Konimbo's admin, through the real client.

The office works through six lists: awaiting stock, consolidation (paid), urgent, then the new
orders by shipping method: pickup points (paid, "נקודות"), home courier (paid, "שליח") and self
pickup ("איסוף עצמי בתיאום מראש בלבד"), with no date limit. Konimbo's API filters by status and
payment status only, and answers a listing with nothing in it with 404.
"""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from teva_delivery.core.clock import ManualClock
from teva_delivery.core.config import StoreKind
from teva_delivery.domain.enums import Action, Category, FulfillmentState
from teva_delivery.domain.mock_orders import MockOrderOptions
from teva_delivery.mock_konimbo.app import create_app
from teva_delivery.mock_konimbo.store import MockStore
from teva_delivery.persistence.database import Database
from teva_delivery.persistence.models import Fulfillment, Order, RuntimeSetting
from teva_delivery.providers.demo import BOX, HOME, SELF_PICKUP
from teva_delivery.providers.konimbo import KonimboClient
from teva_delivery.services.container import Services, build_services
from teva_delivery.services.context import Context, Providers
from teva_delivery.services.sync import IMPORT_RESERVE, VERIFY_LIMIT
from teva_delivery.services.warehouse_config import SETTINGS_KEY, RuntimeConfig

from ..support import ADMIN, DANA, MOCK_TOKEN, act, app_transport, live_settings

AWAITING = "ממתין למלאי"
CONSOLIDATION = "איחוד הזמנות"
URGENT = "משלוחים דחופים/מיוחדים"
NEW = "הזמנה חדשה"
PAID = "שולם"
UNPAID = "ממתין לתשלום"


class Konimbo:
    """The mock store, empty, and every request the client sent it."""

    def __init__(self, tmp_path: Path, clock: ManualClock) -> None:
        self.store = MockStore(tmp_path / "konimbo.json", clock=clock)
        self.store.reset_with(MockOrderOptions.model_validate(EMPTY))
        self.requests: list[httpx.Request] = []
        self.hidden: set[str] = set()
        self.placed = 0
        served = app_transport(create_app(self.store, MOCK_TOKEN))

        def handler(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            answer = served.handle_request(request)
            if self.hidden and request.url.path.endswith("/orders") and answer.status_code == 200:
                # The listing shifted while it paged: some orders were on no page.
                answer.read()
                kept = [entry for entry in answer.json() if str(entry["id"]) not in self.hidden]
                headers = {
                    key: value
                    for key, value in answer.headers.items()
                    if key.lower().startswith("x-")
                }
                return httpx.Response(200, json=kept, headers=headers)
            return answer

        self.transport = httpx.MockTransport(handler)

    def place(
        self,
        status: str,
        shipping: str = HOME,
        payment: str = PAID,
        days: float = 0,
        *,
        phone: str | None = None,
    ) -> str:
        """One order, placed ``days`` ago (and a few minutes), the same one in every run."""
        age = timedelta(days=days, minutes=5)
        self.placed += 1
        number = self.placed
        # A customer of its own, so no two orders look like a duplicate.
        name, email = f"לקוח {number}", f"c{number}@example.com"
        phone = phone or f"055-{number:07d}"
        customer = (name, phone, email, f"הגפן {number}, חיפה")
        return self.store.add(
            1,
            status=status,
            shipping=shipping,
            payment=payment,
            age=age,
            seed=number,
            customer=customer,
        )[0]

    def listings(self) -> list[dict[str, str]]:
        return [
            dict(request.url.params)
            for request in self.requests
            if request.url.path.endswith("/orders")
        ]


EMPTY: dict[str, Any] = {
    "demo_orders": False,
    "regular": 0,
    "self_pickup": 0,
    "urgent": 0,
    "pickup_points": 0,
    "consolidation": 0,
    "awaiting_inventory": 0,
}


@pytest.fixture
def konimbo(tmp_path: Path, clock: ManualClock) -> Konimbo:
    return Konimbo(tmp_path, clock)


def wire(
    tmp_path: Path,
    clock: ManualClock,
    konimbo: Konimbo,
    *,
    store: StoreKind = "mock",
    **overrides: Any,
) -> Services:
    settings = live_settings(tmp_path, **overrides)
    db = Database(tmp_path / f"stages-{len(overrides)}.sqlite3")
    db.migrate()
    client = KonimboClient(
        MOCK_TOKEN,
        budget=settings.konimbo_request_budget,
        transport=konimbo.transport,
        base_url=settings.konimbo_mock_base_url,
        read_only=store == "safe",
    )
    context = Context(
        settings=settings, db=db, providers=Providers(store=client), clock=clock, store=store
    )
    return build_services(context)


@pytest.fixture
def live(tmp_path: Path, clock: ManualClock, konimbo: Konimbo) -> Iterator[Services]:
    services = wire(tmp_path, clock, konimbo)
    yield services
    services.context.db.dispose()


def stage(services: Services, order_id: str) -> tuple[Category, FulfillmentState] | None:
    with services.context.db.session() as session:
        order = session.get(Order, order_id)
        if order is None or order.fulfillment_id is None:
            return None
        fulfillment = session.get(Fulfillment, order.fulfillment_id)
        assert fulfillment is not None
        return Category(fulfillment.category), FulfillmentState(fulfillment.state)


def test_a_stage_with_no_orders_does_not_stop_the_stages_after_it(
    live: Services, konimbo: Konimbo
) -> None:
    # Awaiting stock has orders, consolidation and urgent have none (Konimbo answers 404), and
    # the new orders after them are still read.
    waiting = konimbo.place(AWAITING)
    courier = konimbo.place(NEW, HOME)
    run = live.sync.run()
    assert (run.outcome, run.error) == ("succeeded", None)
    awaiting = (Category.AWAITING_INVENTORY, FulfillmentState.AWAITING_INVENTORY)
    assert stage(live, waiting) == awaiting
    assert stage(live, courier) == (Category.REGULAR, FulfillmentState.READY)
    statuses = [listing.get("status_option_title") for listing in konimbo.listings()]
    assert statuses == [AWAITING, CONSOLIDATION, URGENT, NEW]


def test_each_stage_holds_what_the_offices_list_shows(live: Services, konimbo: Konimbo) -> None:
    orders = {
        # No date limit: an order waiting for stock for half a year is still in its list.
        "old awaiting stock": konimbo.place(AWAITING, payment=UNPAID, days=180),
        "paid consolidation": konimbo.place(CONSOLIDATION),
        "unpaid consolidation": konimbo.place(CONSOLIDATION, payment=UNPAID),
        "unpaid urgent": konimbo.place(URGENT, payment=UNPAID),
        "paid pickup point": konimbo.place(NEW, BOX),
        "unpaid pickup point": konimbo.place(NEW, BOX, payment=UNPAID),
        "paid courier": konimbo.place(NEW, HOME),
        "old paid courier": konimbo.place(NEW, HOME, days=60),
        "unpaid courier": konimbo.place(NEW, HOME, payment=UNPAID),
        "unpaid self pickup": konimbo.place(NEW, SELF_PICKUP, payment=UNPAID),
        "registered mail": konimbo.place(NEW, "דואר רשום"),
        "cancelled": konimbo.place("בוטל"),
    }
    run = live.sync.run()
    assert run.outcome == "succeeded"
    found = {name: stage(live, order_id) for name, order_id in orders.items()}
    ready = FulfillmentState.READY
    assert found == {
        "old awaiting stock": (
            Category.AWAITING_INVENTORY,
            FulfillmentState.AWAITING_INVENTORY,
        ),
        "paid consolidation": (Category.CONSOLIDATION, ready),
        "unpaid consolidation": None,
        "unpaid urgent": (Category.URGENT, ready),
        "paid pickup point": (Category.PICKUP_POINTS, ready),
        "unpaid pickup point": None,
        "paid courier": (Category.REGULAR, ready),
        "old paid courier": (Category.REGULAR, ready),
        "unpaid courier": None,
        "unpaid self pickup": (Category.SELF_PICKUP, ready),
        "registered mail": None,
        "cancelled": None,
    }
    # A new order whose shipping method no stage names is counted, so the office sees it.
    assert run.counts["unmatched"] == 1
    # Konimbo filters consolidation by payment itself; the new orders are read once for the
    # three stages that share their status, since self pickup takes unpaid orders too.
    listings = [
        (listing.get("status_option_title"), listing.get("payment_status"))
        for listing in konimbo.listings()
    ]
    assert listings == [(AWAITING, None), (CONSOLIDATION, PAID), (URGENT, None), (NEW, None)]
    assert all("created_at_min" not in listing for listing in konimbo.listings())
    # The packing screen's counts follow the office's order of the stages.
    queue = live.work.queue(DANA)
    assert [(count.category, count.label, count.ready) for count in queue.counts] == [
        (Category.CONSOLIDATION, "איחוד הזמנות", 1),
        (Category.URGENT, "מיוחדים דחופים", 1),
        (Category.PICKUP_POINTS, "נקודות איסוף", 1),
        (Category.REGULAR, "שליח עד הבית", 2),
        (Category.SELF_PICKUP, "איסוף עצמי", 1),
    ]
    assert queue.awaiting_inventory == 1


def test_an_order_the_listing_missed_is_read_before_it_leaves(
    live: Services, konimbo: Konimbo
) -> None:
    kept = konimbo.place(NEW, HOME)
    moved = konimbo.place(NEW, HOME)
    live.sync.run()
    # The office cancels one order; the other is on no page of the listing (it shifted while
    # the import paged), but Konimbo still has it in its stage.
    konimbo.store.append_statuses(moved, [{"status_option_title": "בוטל", "username": "משרד"}])
    konimbo.hidden = {kept}
    konimbo.requests.clear()
    run = live.sync.run()
    assert (run.outcome, run.counts["left"]) == ("succeeded", 1)
    assert stage(live, kept) == (Category.REGULAR, FulfillmentState.READY)
    assert stage(live, moved) == (Category.REGULAR, FulfillmentState.CANCELLED)
    read_alone = sorted(
        request.url.path.rsplit("/", 1)[-1]
        for request in konimbo.requests
        if not request.url.path.endswith("/orders")
    )
    assert read_alone == sorted([kept, moved])

    # An order brought back by the office can be picked again.
    konimbo.store.append_statuses(moved, [{"status_option_title": NEW, "username": "משרד"}])
    live.sync.run()
    assert stage(live, moved) == (Category.REGULAR, FulfillmentState.READY)


def test_safe_mode_counts_konimbo_orders_separately_from_local_stock_holds(
    tmp_path: Path, clock: ManualClock, konimbo: Konimbo
) -> None:
    real_stock = [konimbo.place(AWAITING) for _ in range(3)]
    local_stock = [konimbo.place(NEW) for _ in range(28)]
    safe = wire(tmp_path, clock, konimbo, store="safe")
    try:
        assert safe.work.queue(DANA).konimbo is None
        safe.sync.run()
        for _ in local_stock:
            view = safe.work.next(DANA).fulfillment
            assert view is not None
            act(safe, DANA, view.id, Action.REPORT_MISSING_INVENTORY, line_id=view.lines[0].id)
            safe.work.release(DANA, view.id)
        safe.worker.drain()
        assert safe.sync.run().outcome == "succeeded"
        queue = safe.work.queue(DANA)
        assert queue.awaiting_inventory == 31
        assert queue.total == 31
        assert queue.konimbo is not None and queue.konimbo.total == 31
        stages = {stage.category: stage.orders for stage in queue.konimbo.stages}
        assert stages[Category.AWAITING_INVENTORY] == 3
        assert stages[Category.REGULAR] == 28

        # The office takes twelve orders out of the packing stages in Konimbo.
        removed = local_stock[: VERIFY_LIMIT + 2]
        for order_id in removed:
            konimbo.store.append_statuses(
                order_id, [{"status_option_title": "בוטל", "username": "משרד"}]
            )
        run = safe.sync.run()
        assert (run.outcome, run.error) == ("partial", "orders_pending_verification")
        assert run.counts["pending_verification"] == 2
        assert safe.sync.run().outcome == "succeeded"
        reconciled = safe.work.queue(DANA, Category.AWAITING_INVENTORY)
        assert reconciled.total == reconciled.awaiting_inventory == 31 - len(removed)
        assert {item.order_ids[0] for item in reconciled.items} == set(
            real_stock + local_stock[len(removed) :]
        )
        assert reconciled.konimbo is not None and reconciled.konimbo.total == reconciled.total
        assert safe.stock.view().awaiting_orders == reconciled.awaiting_inventory
        assert all(request.method == "GET" for request in konimbo.requests)
    finally:
        safe.context.db.dispose()


def test_verification_moves_past_orders_the_listing_keeps_missing(
    live: Services, konimbo: Konimbo, clock: ManualClock
) -> None:
    orders = [konimbo.place(NEW) for _ in range(VERIFY_LIMIT + 1)]
    live.sync.run()
    konimbo.hidden.update(orders)
    last = orders[-1]
    konimbo.store.append_statuses(last, [{"status_option_title": "בוטל", "username": "משרד"}])

    clock.advance(60)
    first = live.sync.run()
    assert first.counts["pending_verification"] == 1
    assert stage(live, last) == (Category.REGULAR, FulfillmentState.READY)
    clock.advance(60)
    live.sync.run()
    assert stage(live, last) == (Category.REGULAR, FulfillmentState.CANCELLED)


def test_queue_follows_the_admin_lists_and_includes_orders_moved_to_waiting_stock(
    live: Services, konimbo: Konimbo
) -> None:
    courier = konimbo.place(NEW, HOME)
    consolidation = [konimbo.place(CONSOLIDATION) for _ in range(2)]
    self_pickup = [konimbo.place(NEW, SELF_PICKUP) for _ in range(2)]
    urgent_later = konimbo.place(URGENT, phone="059-1234567")
    urgent_earlier = konimbo.place(URGENT, phone="050-1234567")
    box = konimbo.place(NEW, BOX)
    waiting = konimbo.place(AWAITING)
    moved = konimbo.place(NEW, HOME)
    live.sync.run()
    konimbo.store.append_statuses(moved, [{"status_option_title": AWAITING, "username": "משרד"}])
    live.sync.run()

    def ids(category: Category | None = None) -> list[str]:
        return [item.order_ids[0] for item in live.work.queue(DANA, category).items]

    assert ids(Category.AWAITING_INVENTORY) == [waiting, moved]
    assert ids(Category.REGULAR) == [courier]
    assert ids() == [
        waiting,
        moved,
        *reversed(consolidation),
        urgent_earlier,
        urgent_later,
        box,
        courier,
        *reversed(self_pickup),
    ]


def test_the_service_reads_its_own_statuses_only_as_far_back_as_its_work(
    tmp_path: Path, clock: ManualClock, konimbo: Konimbo
) -> None:
    live = wire(tmp_path, clock, konimbo, konimbo_status_preparing="בהכנה במחסן")
    try:
        old = konimbo.place(NEW, HOME, days=40)
        konimbo.place(NEW, HOME)
        live.sync.run()
        # Nothing is being worked on: the service's own status is not read at all.
        assert [listing.get("status_option_title") for listing in konimbo.listings()][-1] == NEW
        view = live.work.next(DANA).fulfillment
        assert view is not None and view.orders[0].id == old
        live.worker.drain()
        packing = konimbo.store.order(old)
        assert packing is not None and packing["status_option_title"] == "בהכנה במחסן"
        konimbo.requests.clear()
        run = live.sync.run()
        assert (run.outcome, run.counts["left"]) == ("succeeded", 0)
        own = konimbo.listings()[-1]
        assert own["status_option_title"] == "בהכנה במחסן"
        # As far back as the order being packed, which is 40 days old.
        assert own["created_at_min"] == (clock() - timedelta(days=40, minutes=6)).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        )
        assert stage(live, old) == (Category.REGULAR, FulfillmentState.PACKING)
    finally:
        live.context.db.dispose()


def test_the_worker_starts_an_import_only_when_the_budget_has_room(
    live: Services, konimbo: Konimbo
) -> None:
    for _ in range(3):
        konimbo.place(NEW, HOME)
    first = live.sync.scheduled()
    assert first is not None and first.counts["requests"] == 4
    store = live.context.providers.store
    assert isinstance(store, KonimboClient)
    # Spend the budget down to less than an import and the writes' reserve.
    while store.requests_left >= first.counts["requests"] + IMPORT_RESERVE:
        store.budget.take()
    assert live.sync.scheduled() is None
    # An admin's "import now" still runs, and stops where only the writes' reserve is left.
    run = live.sync.run()
    assert (run.outcome, run.error) == ("failed", "konimbo_rate_limited")
    assert store.requests_left == IMPORT_RESERVE


def test_settings_saved_with_the_old_names_move_to_the_offices_stages(
    clock: ManualClock, live: Services
) -> None:
    context = live.context
    old = context.runtime.defaults.model_dump(mode="json")
    for field in ("status_self_pickup", "match_pickup_points", "match_regular"):
        old.pop(field)
    old.pop("match_self_pickup")
    old.pop("paid_categories")
    old.update(
        status_urgent="מיוחדים דחופים", status_pickup_points="נקודות איסוף", paid_statuses=[]
    )
    with context.db.session(write=True) as session:
        session.add(
            RuntimeSetting(key=SETTINGS_KEY, value=old, updated_at=clock(), updated_by="admin")
        )
    config = RuntimeConfig(context.settings, context.db).current()
    assert (config.status_urgent, config.status_pickup_points) == (URGENT, NEW)
    assert (config.match_pickup_points, config.match_regular) == ("נקודות", "שליח")
    assert config.paid_statuses == [PAID]

    # A name an admin chose stays; a stage with a status of its own keeps taking all of it.
    old.update(status_urgent="דחוף", status_pickup_points="משלוח לנקודה")
    with context.db.session(write=True) as session:
        row = session.get(RuntimeSetting, SETTINGS_KEY)
        assert row is not None
        row.value = dict(old)
    context.runtime = RuntimeConfig(context.settings, context.db)
    config = context.config()
    assert (config.status_urgent, config.status_pickup_points) == ("דחוף", "משלוח לנקודה")
    assert (config.match_pickup_points, config.match_regular) == ("", "שליח")
    # Saving stores the new form, which is read as it is from then on.
    saved = live.overview.update_settings(ADMIN, {"match_self_pickup": "איסוף עצמי"})
    assert saved.config.match_self_pickup == "איסוף עצמי"
    with context.db.session() as session:
        stored = session.scalars(
            select(RuntimeSetting).where(RuntimeSetting.key == SETTINGS_KEY)
        ).one()
        assert stored.value["status_self_pickup"] == NEW
