"""The service in live mode against the mock Konimbo store, through the real Konimbo client.

The import, the claim, the status writes, their read-back and the shipment number that the
(simulated) Cargo integration writes into the order's history: what a tester sees when an admin
switches the screens to the mock store (``services/stores.py``).
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import select

from teva_delivery.app import refuse_another_store
from teva_delivery.core.clock import ManualClock
from teva_delivery.core.config import Settings
from teva_delivery.domain.enums import Action, Category, FulfillmentState
from teva_delivery.domain.errors import ServiceError
from teva_delivery.domain.mock_orders import MockOrderOptions
from teva_delivery.mock_konimbo.app import create_app
from teva_delivery.mock_konimbo.store import CARGO_USERNAME, FIRST_SHIPMENT, MockStore
from teva_delivery.persistence.database import Database
from teva_delivery.persistence.models import AuditEvent, Job, Order, PackingEvent
from teva_delivery.providers.demo import cargo_comment
from teva_delivery.providers.factory import build_mock_providers, close_providers
from teva_delivery.providers.konimbo import KonimboClient
from teva_delivery.providers.mock_admin import MockStoreAdmin
from teva_delivery.services.container import Services, build_services
from teva_delivery.services.context import Context, Providers
from teva_delivery.services.mock_reset import reset_mock, unaccounted_tables

from ..support import (
    ADMIN,
    DANA,
    MOCK_TOKEN,
    MOCK_URL,
    act,
    app_transport,
    live_settings,
    make_settings,
    pack_everything,
    settle,
    steps,
)


@pytest.fixture
def mock(tmp_path: Path, clock: ManualClock) -> MockStore:
    store = MockStore(tmp_path / "konimbo-mock.json", clock=clock)
    store.reset()
    return store


def mock_client(store: MockStore, settings: Settings) -> KonimboClient:
    return KonimboClient(
        MOCK_TOKEN,
        budget=settings.konimbo_request_budget,
        transport=app_transport(create_app(store, MOCK_TOKEN)),
        base_url=settings.konimbo_mock_base_url,
    )


@pytest.fixture
def live(tmp_path: Path, clock: ManualClock, mock: MockStore) -> Iterator[Services]:
    """The mock store's side of the service, wired as ``create_app`` wires it."""
    settings = live_settings(tmp_path)
    db = Database(tmp_path / "mock.sqlite3")
    db.migrate()
    context = Context(
        settings=settings,
        db=db,
        providers=Providers(store=mock_client(mock, settings)),
        clock=clock,
        store="mock",
    )
    services = build_services(context)
    yield services
    db.dispose()


def test_the_mock_store_has_settings_of_its_own(tmp_path: Path) -> None:
    settings = live_settings(tmp_path)
    assert settings.konimbo_mock_configured
    assert settings.konimbo_mock_base_url == "http://teva-konimbo-mock:8000/v1"
    real, mock = settings.database_url_for("konimbo"), settings.database_url_for("mock")
    assert getattr(real, "database", None) == "delivery"
    assert getattr(mock, "database", None) == "delivery_mock"
    assert settings.database_url == real
    # Demo mode never runs it, and SQLite gives it a file of its own.
    demo = make_settings(tmp_path, konimbo_mock_url=MOCK_URL, konimbo_mock_token=MOCK_TOKEN)
    assert not demo.konimbo_mock_configured
    assert demo.database_url_for("mock") != demo.database_url


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"konimbo_url": MOCK_URL}, "TEVA_KONIMBO_URL is no longer used"),
        ({"konimbo_mock_token": ""}, "requires TEVA_KONIMBO_MOCK_TOKEN"),
        ({"konimbo_mock_database": "delivery"}, "must differ"),
    ],
)
def test_mock_store_settings_that_would_mix_the_stores_are_refused(
    tmp_path: Path, overrides: dict[str, Any], message: str
) -> None:
    with pytest.raises(ValueError, match=message):
        live_settings(tmp_path, **overrides)


def test_the_mock_store_never_reaches_cargo_or_the_printer(tmp_path: Path) -> None:
    settings = live_settings(tmp_path)
    shared = Providers(transcriber=object(), interpreter=object())  # type: ignore[arg-type]
    providers = build_mock_providers(settings, shared)
    assert providers.store is not None
    assert (providers.carrier, providers.printer) == (None, None)
    assert providers.transcriber is shared.transcriber
    assert providers.interpreter is shared.interpreter
    close_providers(Providers(store=providers.store))


def test_the_mock_side_says_it_serves_the_mock_store(live: Services) -> None:
    info = live.overview.info()
    assert (info.mode, info.store) == ("live", "mock")
    assert info.konimbo.ready and info.konimbo.writes
    assert info.cargo.note == info.printer.note == "mock_store"
    assert not info.cargo.ready and not info.printer.ready
    assert not live.context.store_dry_run


def test_an_order_from_the_mock_store_is_packed_and_handed_to_cargo(
    live: Services, mock: MockStore, clock: ManualClock
) -> None:
    live.sync.run()
    live.work.choose(DANA, category="urgent", batch=None)  # type: ignore[arg-type]
    view = live.work.next(DANA).fulfillment
    assert view is not None
    assert [order.id for order in view.orders] == ["20001"]
    pack_everything(live, DANA, view)
    act(live, DANA, view.id, Action.COMPLETE_ORDER)
    settle(live, clock)

    done = live.work.show(DANA, view.id)
    assert done.state is FulfillmentState.COMPLETED
    assert done.shipment is not None
    assert done.shipment.external_id == str(FIRST_SHIPMENT)
    # No Cargo for the mock store: the label is never fetched, so that step is skipped.
    assert steps(done) == {"shipment": "done", "label": "skipped", "store_status": "done"}

    order = mock.order("20001")
    assert order is not None
    assert order["status_option_title"] == "ממתין לאיסוף"
    written = [(entry["username"], entry["comment"]) for entry in order["statuses"][1:]]
    assert (CARGO_USERNAME, cargo_comment(FIRST_SHIPMENT)) in written
    assert all(username in {"מחסן", CARGO_USERNAME} for username, _ in written)


def test_new_mock_orders_arrive_with_the_next_import(live: Services, mock: MockStore) -> None:
    first = live.sync.run()
    assert first.outcome == "succeeded"
    assert first.counts["created"] == len(mock.summary())
    mock.add(2, status="משלוחים דחופים/מיוחדים", seed=5)
    second = live.sync.run()
    assert second.outcome == "succeeded"
    assert (second.counts["created"], second.counts["left"]) == (2, 0)


def test_the_stock_screen_reads_the_mock_catalog_through_the_real_client(
    live: Services, mock: MockStore
) -> None:
    live.sync.run()
    run = live.stock.read()
    assert run is not None and (run.outcome, run.counts) == (
        "succeeded",
        {"pages": 1, "products": 12},
    )
    view = live.stock.view()
    assert (len(view.products), view.products_sold_out) == (12, 2)
    assert view.read.total == 12 and not view.read.in_progress


def test_a_database_of_mock_orders_never_serves_konimbo(
    live: Services, tmp_path: Path, clock: ManualClock
) -> None:
    live.sync.run()
    assert live.sync.store_conflict() is None

    # The mock store's database, given to Konimbo: nothing is read or written there.
    def untouched(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Konimbo was called")

    konimbo = KonimboClient(MOCK_TOKEN, budget=10, transport=httpx.MockTransport(untouched))
    switched = build_services(
        Context(
            settings=live.context.settings,
            db=live.context.db,
            providers=Providers(store=konimbo),
            clock=clock,
        )
    )
    assert switched.context.store_kind == "konimbo"
    assert switched.sync.store_conflict() == "mock"
    run = switched.sync.run()
    assert (run.outcome, run.error) == ("failed", "store_changed")
    with pytest.raises(RuntimeError, match="another store"):
        refuse_another_store(switched)

    # The mock store's side carries on with it.
    assert live.sync.run().outcome == "succeeded"


def test_a_reset_starts_the_mock_over_and_forgets_the_old_packing(
    live: Services, mock: MockStore, clock: ManualClock
) -> None:
    live.overview.update_settings(ADMIN, {"status_urgent": "דחוף מאוד"})
    live.sync.run()
    view = live.work.next(DANA).fulfillment
    assert view is not None
    pack_everything(live, DANA, view)
    act(live, DANA, view.id, Action.COMPLETE_ORDER)
    with live.context.db.session() as session:
        assert session.scalars(select(Job)).first() is not None

    live.context.providers.mock_reset = MockStoreAdmin(
        MOCK_TOKEN,
        base_url=live.context.settings.konimbo_mock_base_url,
        transport=app_transport(create_app(mock, MOCK_TOKEN)),
    )
    options = MockOrderOptions(
        demo_orders=False,
        regular=3,
        self_pickup=0,
        urgent=2,
        pickup_points=0,
        consolidation=0,
        duplicates=1,
        seed=4,
    )
    result = reset_mock(live, ADMIN, options)
    assert (result.orders, result.first, result.last) == (6, "30001", "30006")
    assert result.forgotten > 0
    assert result.sync is not None and result.sync.outcome == "succeeded"
    assert result.sync.counts["created"] == 6

    # The urgent orders were placed in the mock mode's own urgent status.
    assert sum(order["status_option_title"] == "דחוף מאוד" for order in mock.summary()) >= 2
    with live.context.db.session() as session:
        assert session.scalars(select(Job)).first() is None
        assert session.scalars(select(PackingEvent)).first() is None
        assert {order.id for order in session.scalars(select(Order))} == {
            str(number) for number in range(30001, 30007)
        }
        assert session.scalars(select(AuditEvent).filter_by(action="mock.reset")).one()
    assert live.context.config().status_urgent == "דחוף מאוד"
    queue = live.work.queue(DANA)
    assert sum(item.category is Category.URGENT for item in queue.items) >= 2
    # A new table must be either thrown away by a reset or kept on purpose.
    assert unaccounted_tables() == set()


def test_only_the_mock_store_can_be_reset(live: Services, tmp_path: Path) -> None:
    with pytest.raises(ServiceError) as missing:
        reset_mock(live, ADMIN, MockOrderOptions())
    assert missing.value.code == "store_unavailable"
    live.context.providers.mock_reset = MockStoreAdmin(
        MOCK_TOKEN,
        base_url=live.context.settings.konimbo_mock_base_url,
        transport=httpx.MockTransport(lambda _: httpx.Response(503)),
    )
    with pytest.raises(ServiceError) as down:
        reset_mock(live, ADMIN, MockOrderOptions())
    assert down.value.code == "konimbo_mock_unavailable"
