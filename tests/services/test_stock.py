"""The stock screen: the store's catalog and its stock, next to what the open orders need.

The demo store's invented stock leaves three products short of what its orders need: 1003
(3 ordered, none in stock), 1005 (2 ordered, 1 in stock) and 1007 (3 ordered, 2 in stock).
"""

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select

from teva_delivery.core.clock import ManualClock
from teva_delivery.core.logbook import LogBook
from teva_delivery.domain.enums import Action, FulfillmentState
from teva_delivery.domain.errors import ProviderError
from teva_delivery.domain.ports import ProductInfo
from teva_delivery.persistence.models import RuntimeSetting, SyncRun
from teva_delivery.providers import demo
from teva_delivery.services.container import Services
from teva_delivery.services.context import Providers
from teva_delivery.services.stock import PAGES_PER_RUN, REQUEST_RESERVE, RUN_KIND, shortfall
from teva_delivery.services.sync import STORE_KEY
from teva_delivery.services.views import StockProductView, StockView

from ..fakes import CatalogStore
from ..support import ADMIN, DANA, act, build, make_settings, settle


@pytest.fixture
def imported(services: Services) -> Services:
    services.sync.run()
    return services


def product(view: StockView, item_id: str) -> StockProductView:
    return next(entry for entry in view.products if entry.item_id == item_id)


@pytest.fixture
def catalog(tmp_path: Path, clock: ManualClock) -> Iterator[tuple[Services, CatalogStore]]:
    """A store whose catalog is 250 products (13 pages)."""
    settings = make_settings(tmp_path)
    services = build(settings, clock, Providers())
    store = CatalogStore(clock, services.context.config, products=250)
    services.context.providers.store = store
    yield services, store
    services.context.db.dispose()


def test_the_stock_screen_shows_what_each_product_is_missing(imported: Services) -> None:
    run = imported.stock.read()
    assert run is not None
    assert (run.kind, run.outcome, run.error) == (RUN_KIND, "succeeded", None)
    assert run.counts == {"pages": 1, "products": 12}
    view = imported.stock.view()
    assert view.can_read and not view.counts_open_orders
    assert not view.read.in_progress and view.read.completed_at is not None
    assert (view.read.products_read, view.read.total) == (12, 12)
    # The shortest first: what is missing, then what is needed.
    shown = [
        (entry.item_id, entry.needed, entry.quantity, entry.missing) for entry in view.products
    ]
    assert shown[:3] == [("1003", 3, 0, 3), ("1007", 3, 2, 1), ("1005", 2, 1, 1)]
    assert (view.products_short, view.units_missing) == (3, 5)
    enough = product(view, "1002")
    assert (enough.needed, enough.quantity, enough.missing, enough.orders) == (5, 12, 0, 3)
    assert enough.title == "סבון זית טבעי" and enough.code == "SOAP-OLV" and enough.in_catalog
    # In the catalog, ordered by nobody.
    brush = product(view, "1012")
    assert (brush.needed, brush.quantity, brush.missing, brush.orders) == (0, 7, 0, 0)
    # Stock kept per variant.
    gift = product(view, "1011")
    assert gift.quantity is None and gift.missing == 0
    assert [(variant.code, variant.title, variant.free) for variant in gift.variants] == [
        ("GIFT-S", "גודל: קטן", 4),
        ("GIFT-L", "גודל: גדול", 0),
    ]


def test_konimbo_stock_that_already_counts_the_orders(
    imported: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(demo.STOCK, "1003", -2)
    imported.stock.read()
    imported.overview.update_settings(ADMIN, {"stock_counts_open_orders": True})
    view = imported.stock.view()
    assert view.counts_open_orders
    # Only what went below zero is missing: the open orders were already taken off.
    assert [(entry.item_id, entry.missing) for entry in view.products if entry.missing] == [
        ("1003", 2)
    ]
    assert shortfall(None, 4, counts_open_orders=True) is None
    assert shortfall(5, 4, counts_open_orders=False) == 0


def test_packed_units_are_no_longer_needed_and_missing_ones_are_shown(
    imported: Services, clock: ManualClock
) -> None:
    imported.stock.read()
    view = imported.work.next(DANA).fulfillment
    assert view is not None
    packed, short = view.lines[0], view.lines[1]
    before = imported.stock.view()
    act(imported, DANA, view.id, Action.CONFIRM_PRODUCT, line_id=packed.id, everything=True)
    act(imported, DANA, view.id, Action.REPORT_MISSING_INVENTORY, line_id=short.id, reason="נגמר")
    imported.work.next(DANA)
    settle(imported, clock, rounds=2)
    assert imported.work.show(DANA, view.id).state is FulfillmentState.AWAITING_INVENTORY
    after = imported.stock.view()
    assert after.awaiting_orders == 1
    by_sku = {code: item for item, (_, code) in demo.PRODUCTS.items()}
    item = by_sku[packed.sku or ""]
    assert product(after, item).needed == product(before, item).needed - packed.required
    waiting = product(after, by_sku[short.sku or ""])
    assert (waiting.awaiting_orders, waiting.reported_missing) == (1, short.required)


def test_an_ordered_product_the_catalog_has_not_given_yet(imported: Services) -> None:
    view = imported.stock.view()
    assert view.read.completed_at is None and view.read.last_run is None
    ordered = product(view, "1003")
    assert not ordered.in_catalog
    assert (ordered.needed, ordered.quantity, ordered.missing) == (3, None, None)
    assert ordered.title == demo.PRODUCTS["1003"][0]
    assert view.products_short == 0


def test_a_large_catalog_is_read_over_a_few_runs_within_the_budget(
    catalog: tuple[Services, CatalogStore], clock: ManualClock
) -> None:
    services, store = catalog
    first = services.stock.read()
    assert first is not None and first.counts == {"pages": PAGES_PER_RUN, "products": 200}
    view = services.stock.view()
    assert view.read.in_progress and (view.read.products_read, view.read.total) == (200, 250)
    second = services.stock.read()
    assert second is not None and second.counts == {"pages": 3, "products": 50}
    view = services.stock.view()
    assert not view.read.in_progress and len(view.products) == 250
    assert store.pages == list(range(1, 14))

    # The budget keeps room for the import: the reading stops at the reserve.
    clock.advance(600)
    store.left = REQUEST_RESERVE + 2
    del store.catalog[:20]  # the first page's products left the store
    third = services.stock.read()
    assert third is not None and third.counts["pages"] == 2 and third.outcome == "succeeded"
    skipped = services.stock.read()
    assert skipped is not None and (skipped.outcome, skipped.counts["pages"]) == ("skipped", 0)
    store.left = 100
    clock.advance(600)
    services.stock.read()
    # A whole reading later, the products it did not see are gone from the screen.
    view = services.stock.view()
    assert not view.read.in_progress
    assert len(view.products) == 230 and all(entry.in_catalog for entry in view.products)


def test_a_failed_reading_is_recorded_and_logged_without_its_text(
    catalog: tuple[Services, CatalogStore],
) -> None:
    services, store = catalog
    store.fail_with = ProviderError("konimbo_unavailable", retryable=True, sent=False)
    run = services.stock.read()
    assert run is not None and (run.outcome, run.error) == ("failed", "konimbo_unavailable")
    book = LogBook(None)
    logger = logging.getLogger("teva_delivery")
    logger.addHandler(book)
    try:
        store.fail_with = ValueError("secret-product-note")
        run = services.stock.read()
    finally:
        logger.removeHandler(book)
    assert run is not None and (run.outcome, run.error) == ("failed", "stock_read_failed")
    last = services.stock.view().read.last_run
    assert (
        last is not None
        and last.error_message == "קריאת המלאי מקונימבו נכשלה. הפרטים ביומן המערכת."
    )
    entries, _ = book.read(level="WARNING", before=None, request=None, search=None, limit=10)
    assert "secret-product-note" not in str(entries)
    assert any(entry.get("exception", {}).get("type") == "ValueError" for entry in entries)


def test_no_reading_without_a_store_or_with_another_stores_database(
    tmp_path: Path, clock: ManualClock, imported: Services
) -> None:
    with imported.context.db.session(write=True) as session:
        row = session.get(RuntimeSetting, STORE_KEY)
        assert row is not None
        row.value = {"kind": "mock"}
    assert imported.stock.read() is None
    off = build(make_settings(tmp_path / "off", stock_sync_minutes=0), clock)
    try:
        assert off.stock.read() is None
        assert not off.stock.view().can_read
    finally:
        off.context.db.dispose()


def test_the_worker_reads_the_stock_and_the_import_card_shows_only_imports(
    imported: Services,
) -> None:
    imported.worker.run_tasks()
    with imported.context.db.session() as session:
        kinds = set(session.scalars(select(SyncRun.kind)).all())
    assert kinds == {"konimbo.import", RUN_KIND}
    assert {run.kind for run in imported.overview.sync_view().runs} == {"konimbo.import"}


def test_products_the_stock_screen_read_still_get_their_pictures(
    services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = services.context.providers.store
    assert store is not None

    def picture(item_id: str) -> ProductInfo:
        return ProductInfo(item_id=item_id, title=None, image_url=f"https://img.test/{item_id}.jpg")

    monkeypatch.setattr(store, "get_product", picture)
    services.stock.read()  # the catalog first: a row for every product, no picture yet
    services.sync.run()
    view = services.stock.view()
    assert product(view, "1003").image_url == "https://img.test/1003.jpg"
    # The catalog's title stays when the picture's answer has none.
    assert product(view, "1003").title == demo.PRODUCTS["1003"][0]
    opened = services.work.next(DANA).fulfillment
    assert opened is not None and all(line.image_url for line in opened.lines)
