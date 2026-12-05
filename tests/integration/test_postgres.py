"""The same flows on PostgreSQL, where row locks keep two packers off one order.

Run with a throwaway database: ``TEVA_TEST_POSTGRES_URL=postgresql+psycopg://user@host/db
pytest -m postgres``. The test drops and recreates the ``public`` schema.
"""

import os
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import make_url, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import Action, FulfillmentState, PrintMode
from teva_delivery.domain.errors import ServiceError
from teva_delivery.domain.identity import Principal
from teva_delivery.domain.ports import StoreOrder
from teva_delivery.persistence.database import Database
from teva_delivery.persistence.models import Fulfillment, Job
from teva_delivery.providers.demo import DemoStore
from teva_delivery.providers.factory import build_providers
from teva_delivery.services import history
from teva_delivery.services.container import Services, build_services
from teva_delivery.services.context import Context, Providers
from teva_delivery.services.packing import ActionInput
from teva_delivery.services.sync import Sync
from teva_delivery.services.views import ActionResult

from ..support import ADMIN, DANA, act, make_settings, pack_everything, settle

URL = os.environ.get("TEVA_TEST_POSTGRES_URL", "")
pytestmark = [
    pytest.mark.postgres,
    pytest.mark.skipif(not URL, reason="TEVA_TEST_POSTGRES_URL is not set"),
]


@pytest.fixture
def empty(tmp_path: Path, clock: ManualClock) -> Iterator[Services]:
    """A new database, nothing imported yet."""
    db = Database(make_url(URL))
    with db.engine.begin() as connection:
        connection.execute(text("DROP SCHEMA public CASCADE"))
        connection.execute(text("CREATE SCHEMA public"))
    db.migrate()
    db.migrate()  # A second start finds nothing to do.
    settings = make_settings(tmp_path)
    context = Context(settings=settings, db=db, providers=Providers(), clock=clock)
    context.providers = build_providers(settings, clock, context.config)
    yield build_services(context)
    db.dispose()


@pytest.fixture
def postgres(empty: Services) -> Services:
    empty.sync.run()
    return empty


def test_the_queue_reads_the_last_konimbo_counts_from_postgres(empty: Services) -> None:
    empty.context.store = "safe"
    assert empty.work.queue(DANA).konimbo is None
    run = empty.sync.run()
    counts = empty.work.queue(DANA).konimbo
    assert counts is not None and counts.total > 0 and counts.counted_at == run.started_at


def test_an_order_from_the_queue_to_pickup(postgres: Services, clock: ManualClock) -> None:
    view = postgres.work.next(DANA).fulfillment
    assert view is not None
    pack_everything(postgres, DANA, view)
    act(postgres, DANA, view.id, Action.COMPLETE_ORDER)
    settle(postgres, clock)
    act(postgres, DANA, view.id, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.MANUAL)
    settle(postgres, clock)
    assert postgres.work.show(DANA, view.id).state is FulfillmentState.COMPLETED


def test_packers_asking_at_the_same_moment_get_different_orders(postgres: Services) -> None:
    packers = [Principal(f"packer-{index}") for index in range(6)]
    taken: dict[str, int | None] = {}
    start = threading.Barrier(len(packers))

    def take(packer: Principal) -> None:
        start.wait()
        view = postgres.work.next(packer).fulfillment
        taken[packer.id] = view.id if view else None

    threads = [threading.Thread(target=take, args=(packer,)) for packer in packers]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    ids = [value for value in taken.values() if value is not None]
    assert len(ids) == len(set(ids)) == len(packers)


def test_real_orders_that_repeat_themselves_are_imported(empty: Services) -> None:
    """As a real order was: the same office comment on two statuses, the same upgrade twice,
    and texts longer than their columns, which PostgreSQL (unlike SQLite) refuses."""
    store = empty.context.providers.store
    assert isinstance(store, DemoStore)
    order = store.get_order("20001")
    comment = "<p>נא להוסיף סבון פנים נוסף&nbsp;</p>"
    statuses = [
        {"status_option_title": title, "username": "משרד", "comment": comment}
        for title in ("הערה", order.status_title, "הערה")
    ]
    upgrade = {"item_id": 1, "topic_title": "אריזה " * 50, "title": "מתנה " * 100}
    item = {"id": None, "code": "X" * 300, "title": "מוצר", "quantity": 1}
    store.edit(
        "20001",
        statuses=statuses,
        upgrades=[upgrade, upgrade],
        items=[item, item],
        phone=", ".join(["050-1234567"] * 6),
    )
    run = empty.sync.run()
    assert (run.outcome, run.error, run.counts["failed"]) == ("succeeded", None, 0)


def test_an_order_that_fails_in_the_database_leaves_the_others_imported(
    empty: Services, monkeypatch: pytest.MonkeyPatch
) -> None:
    upsert = Sync._upsert

    def failing(self: Sync, session: Session, order: StoreOrder, config: Any) -> str:
        if order.id == "20001":
            # A statement PostgreSQL refuses aborts the transaction, up to the savepoint.
            session.execute(text("SELECT 1 / 0"))
        return upsert(self, session, order, config)

    monkeypatch.setattr(Sync, "_upsert", failing)
    run = empty.sync.run()
    assert (run.outcome, run.error, run.counts["failed"]) == ("partial", "orders_not_imported", 1)
    assert run.counts["created"] > 0


def test_the_stock_screen_on_postgresql(postgres: Services, clock: ManualClock) -> None:
    first = postgres.stock.read()
    assert first is not None and first.outcome == "succeeded"
    clock.advance(600)
    again = postgres.stock.read()  # a second whole reading marks nothing as gone
    assert again is not None and again.outcome == "succeeded"
    view = postgres.stock.view()
    assert len(view.products) == 12 and all(entry.in_catalog for entry in view.products)
    assert (view.products_sold_out, view.awaiting_orders) == (2, 0)
    gift = next(entry for entry in view.products if entry.item_id == "1011")
    assert [variant.code for variant in gift.variants] == ["GIFT-S", "GIFT-L"]


def test_a_request_sent_twice_at_the_same_moment_is_applied_once(postgres: Services) -> None:
    """A double tap, or a resend while the first is still on its way: the second waits for the
    order, then answers as the first did. On PostgreSQL both pass the first look for the key."""
    view = postgres.work.next(DANA).fulfillment
    assert view is not None
    line = next(line for line in view.lines if line.remaining)
    request = ActionInput(
        action=Action.CONFIRM_PRODUCT, line_id=line.id, quantity=1, idempotency_key="k" * 32
    )
    answers: list[object] = []

    def send() -> None:
        try:
            answers.append(postgres.packing.execute(DANA, view.id, request))
        except (ServiceError, SQLAlchemyError) as error:
            answers.append(error)

    threads = [threading.Thread(target=send) for _ in range(2)]
    # Both requests find no record of the key, then wait for the order, which is held here.
    with postgres.context.db.session(write=True) as session:
        session.get(Fulfillment, view.id, with_for_update=True)
        for thread in threads:
            thread.start()
        deadline = time.monotonic() + 10
        waiting = text("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")
        with postgres.context.db.engine.connect() as watcher:
            while watcher.execute(waiting).scalar() != 2:
                assert time.monotonic() < deadline, "the two requests never queued for the order"
                time.sleep(0.05)
    for thread in threads:
        thread.join(30)
    assert all(isinstance(answer, ActionResult) and answer.ok for answer in answers), answers
    shown = postgres.work.show(DANA, view.id)
    confirmed = next(entry for entry in shown.lines if entry.id == line.id)
    assert confirmed.confirmed == 1


def test_the_history_of_writes_and_an_undo_on_postgresql(
    postgres: Services, clock: ManualClock
) -> None:
    """The JSON conditions of the write history, the undo checks and the stale-write guard."""
    store = postgres.context.providers.store
    assert isinstance(store, DemoStore)
    view = postgres.work.next(DANA).fulfillment
    assert view is not None
    order_id = view.orders[0].id
    transmit = postgres.context.config().status_transmit
    # The office already sent this order to Cargo: the service must not set the status again.
    store.edit(order_id, status_option_title=transmit)
    store.transmit(order_id)
    pack_everything(postgres, DANA, view)
    act(postgres, DANA, view.id, Action.COMPLETE_ORDER)
    settle(postgres, clock)
    with postgres.context.db.session() as session:
        jobs = {
            job.payload["purpose"]: job
            for job in session.scalars(select(Job).where(Job.order_id == order_id))
        }
    assert jobs["transmit"].result is not None and jobs["transmit"].result["unchanged"] is True
    listed = history.writes(postgres.context, before=None, order_id=order_id, fulfillment_id=None)
    assert "transmit" not in [entry.purpose for entry in listed.entries]
    with pytest.raises(ServiceError) as refused:
        postgres.jobs.undo(ADMIN, jobs["transmit"].id)
    assert refused.value.code == "store_undo_not_confirmed"
    with pytest.raises(ServiceError) as stale:
        postgres.jobs.retry(ADMIN, jobs["transmit"].id)
    assert stale.value.code == "job_not_retryable"
