"""Safe mode never writes to Konimbo; normal mode writes only what a person confirmed."""

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select

from teva_delivery.core.clock import ManualClock
from teva_delivery.core.config import StoreKind
from teva_delivery.domain.enums import Action, FulfillmentState, JobKind, JobState, PrintMode
from teva_delivery.domain.errors import ServiceError
from teva_delivery.domain.ports import ShipmentStatus
from teva_delivery.persistence.database import Database
from teva_delivery.persistence.models import Job, Order, PrintJob, WorkSession
from teva_delivery.providers.demo import DemoCarrier, DemoPrinter, DemoStore
from teva_delivery.services.confirmation import StoreWriteUnconfirmed, request_scope
from teva_delivery.services.container import Services, build_services
from teva_delivery.services.context import Context, Providers
from teva_delivery.services.records import enqueue
from teva_delivery.services.views import FulfillmentView
from teva_delivery.services.warehouse_config import DEMO_PRINTER_ID

from ..fakes import FlakyStore
from ..support import ADMIN, DANA, NO_CREDENTIALS, act, live_settings, pack_everything, settle

PREPARING = "בהכנה במחסן"
PICKUP = "ממתין לאיסוף"

type Build = Callable[..., Services]


@pytest.fixture
def build_live(tmp_path: Path, clock: ManualClock) -> Iterator[Build]:
    """A live-mode store of one kind, over Konimbo faked in memory (``FlakyStore``)."""
    built: list[Database] = []

    def make(
        store: StoreKind = "konimbo",
        *,
        writes: bool = True,
        labels: bool = False,
        **overrides: Any,
    ) -> Services:
        values: dict[str, Any] = {
            "konimbo_token": "konimbo-token",
            "konimbo_writes": writes,
            "konimbo_status_preparing": PREPARING,
        }
        if labels:
            values |= {
                "cargo_token": "cargo-token",
                "printer_url": "http://teva-printer:8000",
                "label_printer_id": DEMO_PRINTER_ID,
                "konimbo_status_transmit": "נשלח ל-Cargo",
            }
        values.update(overrides)
        settings = live_settings(tmp_path, **values)
        db = Database(tmp_path / f"{store}-{len(built)}.sqlite3")
        db.migrate()
        built.append(db)
        context = Context(settings=settings, db=db, providers=Providers(), clock=clock, store=store)
        context.providers.store = FlakyStore(clock, context.config)
        if labels:
            context.providers.carrier = DemoCarrier()
            context.providers.printer = DemoPrinter()
        services = build_services(context)
        services.sync.run()
        return services

    yield make
    for db in built:
        db.dispose()


def konimbo(services: Services) -> FlakyStore:
    found = services.context.providers.store
    assert isinstance(found, FlakyStore)
    return found


def jobs(services: Services) -> list[Job]:
    with services.context.db.session() as session:
        return list(session.scalars(select(Job).order_by(Job.id)))


def opened(services: Services) -> FulfillmentView:
    view = services.work.next(DANA).fulfillment
    assert view is not None
    return view


def finish(services: Services, clock: ManualClock) -> FulfillmentView:
    view = opened(services)
    pack_everything(services, DANA, view)
    act(services, DANA, view.id, Action.COMPLETE_ORDER)
    settle(services, clock)
    return services.work.show(DANA, view.id)


# Safe mode.


def test_safe_mode_packs_real_orders_and_writes_nothing_to_konimbo(
    build_live: Build, clock: ManualClock
) -> None:
    safe = build_live("safe", writes=True)
    assert safe.context.read_only and safe.context.store_dry_run
    assert not safe.context.confirms_store_writes
    done = finish(safe, clock)
    assert done.state is FulfillmentState.COMPLETED
    # Nothing reached Konimbo, although the server allows writes in normal mode.
    assert konimbo(safe).writes == []
    written = [job for job in jobs(safe) if job.kind == JobKind.KONIMBO_STATUS]
    assert {job.payload["purpose"] for job in written} == {"preparing", "awaiting_pickup"}
    assert all(job.dry_run and job.state == JobState.SUCCEEDED for job in written)
    store_step = next(step for step in done.steps if step.key == "store_status")
    assert store_step.dry_run
    assert store_step.message == "מצב בטוח: העדכון נשמר במסד הבדיקה ולא נשלח לקונימבו"
    # The test database shows the status Konimbo would have now, and keeps it on import.
    order_id = done.orders[0].id
    assert done.orders[0].status_title == PICKUP
    assert konimbo(safe).get_order(order_id).status_title != PICKUP
    safe.sync.run()
    with safe.context.db.session() as session:
        assert session.get(Order, order_id).status_title == PICKUP  # type: ignore[union-attr]


def test_a_change_made_in_konimbo_afterwards_shows_again_in_safe_mode(
    build_live: Build, clock: ManualClock
) -> None:
    safe = build_live("safe")
    order_id = finish(safe, clock).orders[0].id
    clock.advance(60)
    # The office moves the order in Konimbo itself, after the kept write.
    urgent = safe.context.config().status_urgent
    DemoStore.append_status(konimbo(safe), order_id, title=urgent, comment="", username="office")
    safe.sync.run()
    with safe.context.db.session() as session:
        assert session.get(Order, order_id).status_title == urgent  # type: ignore[union-attr]


def test_safe_mode_never_sends_a_write_even_if_a_job_asks_for_it(
    build_live: Build, clock: ManualClock
) -> None:
    safe = build_live("safe")
    order_id = opened(safe).orders[0].id
    with safe.context.db.session(write=True) as session:
        # A job that, by mistake, says it should be sent.
        enqueue(
            session,
            JobKind.KONIMBO_STATUS,
            "by-mistake",
            {
                "order_id": order_id,
                "title": PICKUP,
                "comment": "x [מחסן #0000000000]",
                "marker": "[מחסן #0000000000]",
                "purpose": "awaiting_pickup",
                "changes_state": True,
            },
            now=clock(),
            max_attempts=3,
            order_id=order_id,
            dry_run=False,
        )
    settle(safe, clock)
    assert konimbo(safe).writes == []
    mistaken = next(job for job in jobs(safe) if job.idempotency_key == "by-mistake")
    assert (mistaken.state, mistaken.dry_run) == (JobState.SUCCEEDED, True)


def test_safe_mode_asks_nothing_even_inside_a_request(build_live: Build) -> None:
    safe = build_live("safe")
    with request_scope(confirmed=False):
        assert opened(safe).state is FulfillmentState.PACKING


# Normal mode.


def test_normal_mode_refuses_an_unconfirmed_write_and_keeps_nothing(build_live: Build) -> None:
    normal = build_live()
    assert normal.context.confirms_store_writes and not normal.context.store_dry_run
    with request_scope(confirmed=False), pytest.raises(StoreWriteUnconfirmed) as refused:
        normal.work.next(DANA)
    [effect] = refused.value.effects
    assert effect.target == "konimbo"
    assert (
        effect.text == f'הזמנה {effect.order_id} תעבור בקונימבו לסטטוס "{PREPARING}" (התחלת אריזה).'
    )
    assert refused.value.extra == {"effects": [effect.model_dump()]}
    # The whole unit of work rolled back: no job, no claim, no place in the queue.
    assert jobs(normal) == []
    with normal.context.db.session() as session:
        assert session.get(WorkSession, DANA.id) is None
    assert FulfillmentState.PACKING not in {item.state for item in normal.work.queue(DANA).items}

    with request_scope(confirmed=True):
        view = opened(normal)
    assert view.state is FulfillmentState.PACKING
    [written] = jobs(normal)
    assert (written.payload["purpose"], written.dry_run) == ("preparing", False)


def test_normal_mode_lists_every_write_of_a_completion(
    build_live: Build, clock: ManualClock
) -> None:
    normal = build_live()
    with request_scope(confirmed=True):
        view = opened(normal)
        pack_everything(normal, DANA, view)
    # Confirming products writes nothing, so nothing is asked.
    with request_scope(confirmed=False), pytest.raises(StoreWriteUnconfirmed) as refused:
        act(normal, DANA, view.id, Action.COMPLETE_ORDER)
    assert [effect.text for effect in refused.value.effects] == [
        f'הזמנה {view.orders[0].id} תעבור בקונימבו לסטטוס "{PICKUP}".'
    ]
    assert normal.work.show(DANA, view.id).state is FulfillmentState.PACKING
    with request_scope(confirmed=True):
        act(normal, DANA, view.id, Action.COMPLETE_ORDER)
    # The worker's follow-ups (the read-back, the shipment number) are not asked about again.
    settle(normal, clock)
    assert normal.work.show(DANA, view.id).state is FulfillmentState.COMPLETED
    assert [title for _, title in konimbo(normal).writes] == [PREPARING, PICKUP]


def test_a_label_that_finishes_the_order_is_confirmed_before_it_prints(
    build_live: Build, clock: ManualClock
) -> None:
    normal = build_live(labels=True)
    printer = normal.context.providers.printer
    assert isinstance(printer, DemoPrinter)
    with request_scope(confirmed=True):
        view = opened(normal)
        pack_everything(normal, DANA, view)
        act(normal, DANA, view.id, Action.COMPLETE_ORDER)
    settle(normal, clock)
    assert normal.work.show(DANA, view.id).shipment is not None
    with request_scope(confirmed=False), pytest.raises(StoreWriteUnconfirmed) as refused:
        act(normal, DANA, view.id, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.MANUAL)
    assert [effect.text for effect in refused.value.effects] == [
        f'הזמנה {view.orders[0].id} תעבור בקונימבו לסטטוס "{PICKUP}".'
    ]
    # Nothing was printed or recorded.
    assert printer.printed == []
    with normal.context.db.session() as session:
        assert session.scalars(select(PrintJob)).all() == []
    with request_scope(confirmed=True):
        act(normal, DANA, view.id, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.MANUAL)
    assert len(printer.printed) == 1
    settle(normal, clock)
    assert normal.work.show(DANA, view.id).state is FulfillmentState.COMPLETED


class StatusRecordingCarrier(DemoCarrier):
    def __init__(self) -> None:
        super().__init__()
        self.status_calls = 0
        self.labels: list[str] = []

    def get_status(self, external_id: str, customer_code: int) -> ShipmentStatus:
        self.status_calls += 1
        return super().get_status(external_id, customer_code)

    def label_url(self, external_id: str) -> str:
        self.labels.append(external_id)
        return super().label_url(external_id)


def test_konimbos_shipments_print_with_the_cargo_token_alone(
    build_live: Build, clock: ManualClock
) -> None:
    normal = build_live(labels=True)
    carrier = StatusRecordingCarrier()
    normal.context.providers.carrier = carrier
    settings = normal.context.settings
    assert settings.cargo_customer_code_express is None
    assert settings.cargo_customer_code_box is None
    assert not settings.cargo_sender_complete and not settings.cargo_writes
    info = normal.overview.info()
    assert (info.cargo.ready, info.cargo.missing, info.cargo.writes) == (True, [], False)
    assert info.printer.ready
    with request_scope(confirmed=True):
        view = opened(normal)
        pack_everything(normal, DANA, view)
        act(normal, DANA, view.id, Action.COMPLETE_ORDER)
        settle(normal, clock)
        shipment = normal.work.show(DANA, view.id).shipment
        assert shipment is not None and shipment.external_id is not None
        act(normal, DANA, view.id, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.MANUAL)
    settle(normal, clock)
    assert normal.work.show(DANA, view.id).state is FulfillmentState.COMPLETED
    assert carrier.labels == [shipment.external_id]
    # Without a customer code Cargo is never asked for a status; the label did not need one.
    assert carrier.status_calls == 0
    assert normal.shipments.sync_statuses() == 0


def test_creating_shipments_says_what_it_needs_besides_the_token(build_live: Build) -> None:
    normal = build_live(labels=True, shipment_source="cargo", cargo_customer_code_box=77)
    assert normal.overview.info().cargo.missing == [
        "TEVA_CARGO_CUSTOMER_CODE_EXPRESS",
        "TEVA_CARGO_FROM_*",
    ]
    ready = build_live(
        labels=True,
        shipment_source="cargo",
        cargo_customer_code_express=1234,
        cargo_from_street="התעשייה",
        cargo_from_street_number="1",
        cargo_from_city="כרכור",
        cargo_from_phone="046000000",
    )
    assert ready.overview.info().cargo.missing == []


def test_a_reprint_writes_nothing_and_asks_nothing(build_live: Build, clock: ManualClock) -> None:
    normal = build_live(labels=True)
    with request_scope(confirmed=True):
        view = opened(normal)
        pack_everything(normal, DANA, view)
        act(normal, DANA, view.id, Action.COMPLETE_ORDER)
        settle(normal, clock)
        act(normal, DANA, view.id, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.MANUAL)
    settle(normal, clock)
    with request_scope(confirmed=False):
        act(normal, DANA, view.id, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.REPRINT)


def test_trying_a_failed_write_again_is_confirmed_first(
    build_live: Build, clock: ManualClock
) -> None:
    normal = build_live()
    konimbo(normal).ignored_titles = {PREPARING}
    with request_scope(confirmed=True):
        opened(normal)
    settle(normal, clock)
    [failed] = jobs(normal)
    assert (failed.state, failed.last_error) == (JobState.FAILED, "konimbo_status_unknown")
    with request_scope(confirmed=False), pytest.raises(StoreWriteUnconfirmed):
        normal.jobs.retry(ADMIN, failed.id)
    assert jobs(normal)[0].state == JobState.FAILED
    with request_scope(confirmed=True):
        normal.jobs.retry(ADMIN, failed.id)
    assert jobs(normal)[0].state == JobState.PENDING


def test_a_cargo_shipment_is_confirmed_before_it_is_ordered(
    build_live: Build, clock: ManualClock
) -> None:
    normal = build_live(
        labels=True,
        cargo_writes=True,
        shipment_source="cargo",
        cargo_customer_code_express=1234,
        konimbo_status_preparing="",
    )
    view = opened(normal)
    pack_everything(normal, DANA, view)
    with request_scope(confirmed=False), pytest.raises(StoreWriteUnconfirmed) as refused:
        act(normal, DANA, view.id, Action.COMPLETE_ORDER)
    assert [(effect.target, effect.text) for effect in refused.value.effects] == [
        ("cargo", f"ייווצר משלוח חדש ב-Cargo להזמנה {view.orders[0].id}.")
    ]


def test_normal_mode_without_writes_records_and_asks_nothing(build_live: Build) -> None:
    normal = build_live(writes=False)
    assert normal.context.store_dry_run
    with request_scope(confirmed=False):
        opened(normal)
    assert all(job.dry_run for job in jobs(normal))


def test_a_voice_command_that_writes_asks_on_the_screen(build_live: Build) -> None:
    normal = build_live()
    with request_scope(confirmed=False):
        answer = normal.voice.text(
            DANA,
            None,
            "עבור להזמנה הבאה",
            utterance_id="utterance-0001",
            confidence=None,
            credentials=NO_CREDENTIALS,
        )
    assert answer.outcome == "confirm"
    assert answer.speech == "הפעולה תשנה את החנות בקונימבו. אשרו אותה במסך."
    [result] = answer.results
    assert (result.ok, result.code) == (False, "store_write_unconfirmed")
    assert result.data["request"] == {"action": "next_order"}
    assert result.data["fulfillment_id"] is None
    assert [effect["target"] for effect in result.data["effects"]] == ["konimbo"]
    assert jobs(normal) == []


def test_a_completion_heard_by_the_open_microphone_is_confirmed_on_the_screen(
    build_live: Build,
) -> None:
    normal = build_live()
    with request_scope(confirmed=True):
        view = opened(normal)
        pack_everything(normal, DANA, view)
    with request_scope(confirmed=False):
        answer = normal.voice.text(
            DANA,
            view.id,
            "סיימתי את ההזמנה",
            utterance_id="utterance-0002",
            confidence=0.9,
            credentials=NO_CREDENTIALS,
            hands_free=True,
        )
    # Overheard or not, a write to the real store is a person's tap: nothing was done.
    assert answer.outcome == "confirm"
    [result] = answer.results
    assert (result.ok, result.code) == (False, "store_write_unconfirmed")
    assert result.data["request"]["action"] == "complete_order"
    assert normal.work.show(DANA, view.id).state is FulfillmentState.PACKING
    assert [job.payload["purpose"] for job in jobs(normal)] == ["preparing"]


def test_undo_reads_back_a_lost_answer_without_repeating_the_write(
    build_live: Build, clock: ManualClock
) -> None:
    live = build_live()
    view = opened(live)
    store = konimbo(live)
    order_id = view.orders[0].id
    before = store.get_order(order_id).status_title
    assert before is not None
    live.worker.drain()
    [original] = jobs(live)
    reversal_id = live.jobs.undo(ADMIN, original.id)
    store.lose_next_answer = True
    live.worker.drain()
    assert jobs(live)[-1].state == JobState.PENDING

    settle(live, clock)
    reversal = jobs(live)[-1]
    assert (reversal.id, reversal.state) == (reversal_id, JobState.SUCCEEDED)
    assert store.get_order(order_id).status_title == before
    assert store.writes == [(order_id, PREPARING), (order_id, before)]


def test_an_update_that_transmits_to_cargo_cannot_be_undone(build_live: Build) -> None:
    live = build_live(labels=True, transmit_on="claim")
    opened(live)
    live.worker.drain()
    original = next(job for job in jobs(live) if job.payload["purpose"] == "transmit")
    assert original.state == JobState.SUCCEEDED
    with pytest.raises(ServiceError, match="store_undo_shipping"):
        live.jobs.undo(ADMIN, original.id)
