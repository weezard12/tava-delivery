"""The import with orders as real Konimbo sends them, and what happens when one cannot be saved.

Real orders repeat themselves (the same comment on two statuses, the same upgrade twice) and
carry texts longer than the warehouse keeps. None of that may stop the import, one order that
cannot be saved never stops the others, and a failure is recorded with a code the settings
page shows and a log entry an admin can read.
"""

import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import select

from teva_delivery.core.logbook import LogBook
from teva_delivery.persistence.models import Line, Note, Order
from teva_delivery.providers.demo import DemoStore
from teva_delivery.services.container import Services
from teva_delivery.services.sync import Sync

ORDER = "20001"


@pytest.fixture
def book() -> Iterator[LogBook]:
    """What the log screen would show (in memory only)."""
    book = LogBook(None)
    logger = logging.getLogger("teva_delivery")
    logger.addHandler(book)
    yield book
    logger.removeHandler(book)


def store_of(services: Services) -> DemoStore:
    store = services.context.providers.store
    assert isinstance(store, DemoStore)
    return store


def status(services: Services, comment: str) -> dict[str, Any]:
    order = store_of(services).get_order(ORDER)
    return {
        "status_option_title": order.status_title,
        "username": "משרד",
        "comment": comment,
        "created_at": order.created_at.isoformat(),
    }


def test_repeated_comments_and_upgrades_are_imported_once_each(services: Services) -> None:
    store = store_of(services)
    statuses = [status(services, "לארוז בזהירות")] * 2
    upgrade = {"item_id": 1, "topic_title": "אריזה", "title": "אריזת מתנה", "quantity": 1}
    store.edit(ORDER, statuses=statuses, upgrades=[upgrade, upgrade])
    run = services.sync.run()
    assert (run.outcome, run.error, run.counts["failed"]) == ("succeeded", None, 0)
    with services.context.db.session() as session:
        keys = session.scalars(select(Line.store_key).where(Line.order_id == ORDER)).all()
        notes = session.scalars(select(Note.text).where(Note.order_id == ORDER)).all()
    upgrades = sorted(key for key in keys if key.startswith("upgrade:"))
    assert len(upgrades) == 2 and upgrades[1] == upgrades[0] + "#2"
    assert notes.count("לארוז בזהירות") == 1


def test_texts_longer_than_their_columns_are_cut(services: Services) -> None:
    store = store_of(services)
    item = {"id": None, "code": "X" * 300, "title": "מוצר " * 200, "quantity": 1}
    upgrade = {"item_id": 2, "topic_title": "נושא " * 100, "title": "שדרוג " * 100}
    phones = ", ".join(["050-1234567"] * 6)
    store.edit(ORDER, items=[item, item], upgrades=[upgrade], phone=phones)
    run = services.sync.run()
    assert run.outcome == "succeeded"
    with services.context.db.session() as session:
        lines = session.scalars(select(Line).where(Line.order_id == ORDER)).all()
        order = session.get(Order, ORDER)
        assert order is not None and order.phone_key is not None
        assert len(order.phone_key) <= 30
    assert len({line.store_key for line in lines}) == len(lines) == 3
    assert all(len(line.store_key) <= 120 and len(line.title) <= 500 for line in lines)


def test_an_order_that_cannot_be_saved_leaves_the_others_imported(
    services: Services, monkeypatch: pytest.MonkeyPatch, book: LogBook
) -> None:
    upsert = Sync._upsert
    details = store_of(services).get_order(ORDER).customer_name or "?"

    def failing(self: Sync, session: Any, order: Any, config: Any) -> str:
        if order.id == ORDER:
            raise ValueError(details)
        return upsert(self, session, order, config)

    monkeypatch.setattr(Sync, "_upsert", failing)
    run = services.sync.run()
    assert (run.outcome, run.error, run.counts["failed"]) == ("partial", "orders_not_imported", 1)
    assert run.counts["created"] > 0
    with services.context.db.session() as session:
        assert session.get(Order, ORDER) is None
    entries, _ = book.read(level="WARNING")
    finished, failed = entries
    assert finished["event"]["code"] == "orders_not_imported"
    assert failed["event"] == {"order": ORDER, "error": "ValueError"}
    # Where it happened, never what the error said.
    assert failed["exception"]["type"] == "ValueError"
    assert failed["exception"]["frames"][-1]["function"] == "failing"
    assert failed["exception"]["frames"][-1]["code"] == "raise ValueError(details)"
    assert details not in json.dumps(entries, ensure_ascii=False)
    view = services.overview.sync_view().runs[0]
    assert view.error_message == "חלק מההזמנות לא נשמרו, והשאר יובאו. הפרטים ביומן המערכת."
    # A partial import never moves an order out of the queue for not being seen.
    assert run.counts["left"] == 0


def test_an_unexpected_failure_is_recorded_not_raised(
    services: Services, monkeypatch: pytest.MonkeyPatch, book: LogBook
) -> None:
    def broken(self: Sync, *args: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(Sync, "_remember_statuses", broken)
    run = services.sync.run()
    assert (run.outcome, run.error) == ("failed", "sync_failed")
    view = services.overview.sync_view().runs[0]
    assert (view.outcome, view.error) == ("failed", "sync_failed")
    assert view.error_message == "הסנכרון עם קונימבו נכשל. הפרטים ביומן המערכת."
    with services.context.db.session() as session:
        # The whole import was rolled back.
        assert session.scalars(select(Order)).first() is None
    entries, _ = book.read(level="ERROR")
    assert entries[0]["event"] == {"code": "sync_failed", "error": "RuntimeError"}
    assert entries[0]["exception"]["frames"][-1]["code"] == 'raise RuntimeError("boom")'


def test_pictures_that_cannot_be_fetched_do_not_fail_the_import(
    services: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(self: Sync) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(Sync, "_fetch_images", broken)
    run = services.sync.run()
    assert (run.outcome, run.error) == ("succeeded", None)
