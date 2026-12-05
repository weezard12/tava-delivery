"""A write to the real Konimbo is sent once, to an order that is still the warehouse's.

Konimbo's API appends statuses and has no idempotency key, and a status can make Konimbo act
(send the order to Cargo, write to the customer). So the service must never send a status
twice, write over what the office decided meanwhile, or move an order backwards.
"""

import pytest

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import Action, FulfillmentState, JobKind, JobState, ReviewDecision
from teva_delivery.domain.errors import ServiceError
from teva_delivery.persistence.models import Job, Order
from teva_delivery.services import history
from teva_delivery.services.completion import COMMENT_LIMIT, OWN_MARKER, marked, marker_for
from teva_delivery.services.confirmation import StoreWriteUnconfirmed, request_scope
from teva_delivery.services.container import Services
from teva_delivery.services.jobs import LEFT_SCOPE_WARNING
from teva_delivery.services.packing import ActionInput
from teva_delivery.services.views import ActionResult

from ..live import (
    CANCELLED,
    PICKUP,
    PREPARING,
    TRANSMIT,
    LiveStores,
    finish,
    job_with,
    jobs,
    konimbo,
    opened,
)
from ..support import ADMIN, DANA, NO_CREDENTIALS, act, pack_everything, settle


def first_order(services: Services) -> str:
    """The order the queue hands out first."""
    return services.work.queue(DANA).items[0].order_ids[0]


# The marker and what the store cuts off.


def test_a_comment_leads_with_its_marker_and_is_cut_to_a_length_the_store_keeps() -> None:
    marker = marker_for("pickup:1:20001")
    short = marked(marker, "ההזמנה נארזה במחסן ומוכנה לאיסוף.")
    assert short == f"{marker} ההזמנה נארזה במחסן ומוכנה לאיסוף."
    long = marked(marker, "חסר במלאי: " + "סרום שפע לשיער 50 מ״ל ×3 (נגמר); " * 60)
    assert long.startswith(f"{marker} חסר במלאי: ")
    assert len(long) == COMMENT_LIMIT and long.endswith("…")
    assert marked(marker, "") == marker


def test_a_comment_the_store_cut_short_is_still_read_back(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    # Konimbo keeps only the first characters of a comment.
    konimbo(normal).comment_limit = 30
    view = opened(normal)
    line = view.lines[0]
    reason = "הספק הודיע שהמשלוח הבא מגיע רק בשבוע הבא ואין תחליף על המדף " * 4
    act(normal, DANA, view.id, Action.REPORT_MISSING_INVENTORY, line_id=line.id, reason=reason)
    normal.work.next(DANA)
    settle(normal, clock)
    order_id = view.orders[0].id
    waiting = normal.context.config().status_awaiting_inventory
    assert konimbo(normal).writes.count((order_id, waiting)) == 1
    inventory = job_with(normal, "inventory")
    assert inventory.state == JobState.SUCCEEDED
    assert inventory.result is not None and inventory.result["write_confirmed"] is True
    sent = konimbo(normal).comments[konimbo(normal).writes.index((order_id, waiting))]
    assert sent.startswith(OWN_MARKER) and len(sent) <= COMMENT_LIMIT


# A write Konimbo answered is never sent again by the worker.


def test_a_write_whose_marker_cannot_be_read_back_is_sent_once(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live(labels=True, require_label_print=False)
    konimbo(normal).unmarked = True
    done = finish(normal, clock)
    order_id = done.orders[0].id
    # Each status reached Konimbo exactly once, although no marker ever came back.
    assert konimbo(normal).writes == [
        (order_id, PREPARING),
        (order_id, TRANSMIT),
        (order_id, PICKUP),
    ]
    assert done.state is FulfillmentState.COMPLETED
    written = [job for job in jobs(normal) if job.kind == JobKind.KONIMBO_STATUS]
    assert all(job.state == JobState.SUCCEEDED for job in written)
    # The status moved, so the write counts; without the marker it is not confirmed, and it
    # cannot be undone from the history screen.
    assert all(
        job.result == {"status": job.payload["title"], "write_confirmed": False} for job in written
    )
    with pytest.raises(ServiceError, match="store_undo_not_confirmed"):
        normal.jobs.undo(ADMIN, written[0].id)


def test_a_lost_answer_is_settled_by_the_status_when_the_marker_cannot_be_read(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    store.unmarked = True
    store.lose_next_answer = True
    view = opened(normal)
    settle(normal, clock)
    preparing = job_with(normal, "preparing")
    assert preparing.state == JobState.SUCCEEDED
    assert store.writes == [(view.orders[0].id, PREPARING)]


def test_an_answered_note_that_cannot_be_verified_stops_after_one_send(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    store.unmarked = True
    review = normal.duplicates.reviews()[0]
    normal.duplicates.decide(DANA, review.id, ReviewDecision.MARK_DUPLICATE)
    settle(normal, clock, rounds=40, step=600)
    notes = [job for job in jobs(normal) if job.kind == JobKind.KONIMBO_NOTE]
    assert notes and all(
        (job.state, job.last_error) == (JobState.FAILED, "konimbo_unverified") for job in notes
    )
    note_title = normal.context.config().note_title
    sent = [write for write in store.writes if write[1] == note_title]
    # Six attempts each, one send each: the later attempts only looked.
    assert len(sent) == len(notes)
    assert all(job.attempts == job.max_attempts for job in notes)

    # A person who looked at the order may send it once more.
    normal.jobs.retry(ADMIN, notes[0].id)
    settle(normal, clock, rounds=40, step=600)
    assert len([write for write in store.writes if write[1] == note_title]) == len(notes) + 1


def test_a_failed_read_after_the_write_never_sends_it_again(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    store.unmarked = True
    view = opened(normal)
    # The read before the write works; the read that verifies it fails.
    original = store.append_status

    def then_fail(*args: object, **kwargs: object) -> object:
        result = original(*args, **kwargs)  # type: ignore[arg-type]
        store.failing_reads = 1
        return result

    store.append_status = then_fail  # type: ignore[method-assign,assignment]
    normal.worker.drain()
    preparing = job_with(normal, "preparing")
    assert (preparing.state, preparing.last_error) == (JobState.PENDING, "konimbo_unavailable")
    assert preparing.payload["answered"] is True
    settle(normal, clock)
    assert job_with(normal, "preparing").state == JobState.SUCCEEDED
    assert store.writes == [(view.orders[0].id, PREPARING)]


# A status the order is in already is not written again.


def test_an_order_the_office_already_sent_to_cargo_is_not_sent_again(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live(labels=True, require_label_print=False)
    store = konimbo(normal)
    view = opened(normal)
    order_id = view.orders[0].id
    settle(normal, clock)
    # The office sends the order from Konimbo itself while it is being packed.
    store.edit(order_id, status_option_title=TRANSMIT)
    number = store.transmit(order_id)
    clock.advance(3600)
    pack_everything(normal, DANA, view)
    act(normal, DANA, view.id, Action.COMPLETE_ORDER)
    settle(normal, clock)
    transmit = job_with(normal, "transmit")
    assert transmit.state == JobState.SUCCEEDED
    assert transmit.result == {"status": TRANSMIT, "write_confirmed": False, "unchanged": True}
    assert "sent" not in transmit.payload
    assert (order_id, TRANSMIT) not in store.writes
    # The number the office's send produced is the order's shipment, however old it is.
    done = normal.work.show(DANA, view.id)
    assert done.shipment is not None and done.shipment.external_id == number
    assert done.state is FulfillmentState.COMPLETED
    # Nothing was written, so the history of writes does not list it.
    listed = history.writes(normal.context, before=None, order_id=order_id, fulfillment_id=None)
    assert [entry.purpose for entry in listed.entries] == ["awaiting_pickup", "preparing"]


def test_a_missing_report_is_written_even_when_the_order_already_waits_for_stock(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    view = opened(normal)
    order_id = view.orders[0].id
    waiting = normal.context.config().status_awaiting_inventory
    settle(normal, clock)
    store.edit(order_id, status_option_title=waiting)
    act(
        normal,
        DANA,
        view.id,
        Action.REPORT_MISSING_INVENTORY,
        line_id=view.lines[0].id,
        reason="נגמר",
    )
    normal.work.next(DANA)
    settle(normal, clock)
    # The list of what is missing is the point of this write.
    assert store.writes.count((order_id, waiting)) == 1
    assert any("חסר במלאי" in comment for comment in store.comments)


# An order the office moved out of the packing stages is not written to.


def test_an_order_cancelled_before_packing_started_is_left_alone(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    order_id = first_order(normal)
    # Between two imports the office cancels the order; a packer opens it a moment later.
    store.edit(order_id, status_option_title=CANCELLED)
    view = opened(normal)
    assert view.orders[0].id == order_id
    settle(normal, clock)
    preparing = job_with(normal, "preparing")
    assert (preparing.state, preparing.last_error) == (JobState.FAILED, "order_left_scope")
    assert store.writes == []
    assert store.get_order(order_id).status_title == CANCELLED
    # The packer's screen says so at once, as the next import would.
    shown = normal.work.show(DANA, view.id)
    assert shown.upstream_warning == "order_left_scope"
    with normal.context.db.session() as session:
        assert session.get(Order, order_id).in_scope is False  # type: ignore[union-attr]


def test_an_order_cancelled_while_it_was_packed_is_not_sent_to_cargo(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live(labels=True, require_label_print=False)
    store = konimbo(normal)
    view = opened(normal)
    order_id = view.orders[0].id
    settle(normal, clock)
    assert store.writes == [(order_id, PREPARING)]
    store.edit(order_id, status_option_title=CANCELLED)
    pack_everything(normal, DANA, view)
    act(normal, DANA, view.id, Action.COMPLETE_ORDER)
    settle(normal, clock)
    transmit = job_with(normal, "transmit")
    assert (transmit.state, transmit.last_error) == (JobState.FAILED, "order_left_scope")
    # Nothing was written: the order stays cancelled and no shipment was ordered.
    assert store.writes == [(order_id, PREPARING)]
    assert store.get_order(order_id).status_title == CANCELLED
    stuck = normal.work.show(DANA, view.id)
    assert stuck.state is FulfillmentState.PACKED and stuck.shipment is None
    assert stuck.upstream_warning == "order_left_scope"
    shipment_step = next(step for step in stuck.steps if step.key == "shipment")
    assert (shipment_step.state, shipment_step.code) == ("failed", "order_left_scope")


def test_an_admin_who_checked_with_the_office_can_send_it_anyway(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    view = opened(normal)
    order_id = view.orders[0].id
    settle(normal, clock)
    store.edit(order_id, status_option_title=CANCELLED)
    pack_everything(normal, DANA, view)
    act(normal, DANA, view.id, Action.COMPLETE_ORDER)
    settle(normal, clock)
    pickup = job_with(normal, "awaiting_pickup")
    assert (pickup.state, pickup.last_error) == (JobState.FAILED, "order_left_scope")
    # The confirmation says where the order stands, besides what will be written.
    with request_scope(confirmed=False), pytest.raises(StoreWriteUnconfirmed) as refused:
        normal.jobs.retry(ADMIN, pickup.id)
    assert [effect.text for effect in refused.value.effects] == [
        f'הזמנה {order_id} תעבור בקונימבו לסטטוס "{PICKUP}".',
        LEFT_SCOPE_WARNING,
    ]
    assert store.writes == [(order_id, PREPARING)]
    with request_scope(confirmed=True):
        normal.jobs.retry(ADMIN, pickup.id)
    settle(normal, clock)
    assert store.writes == [(order_id, PREPARING), (order_id, PICKUP)]
    assert normal.work.show(DANA, view.id).state is FulfillmentState.COMPLETED


def test_an_order_whose_payment_no_longer_qualifies_is_left_alone(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    order_id = first_order(normal)
    order = store.get_order(order_id)
    config = normal.context.config()
    # Its stage takes paid orders only.
    assert config.stage_of(order.status_title, order.shipping_title, "שולם") is not None
    assert config.stage_of(order.status_title, order.shipping_title, "נכשל") is None
    store.edit(order_id, payment_status="נכשל")
    opened(normal)
    settle(normal, clock)
    assert job_with(normal, "preparing").last_error == "order_left_scope"
    assert store.writes == []


def test_an_order_the_office_moved_to_another_stage_is_still_the_warehouses(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    order_id = first_order(normal)
    store.edit(order_id, status_option_title=normal.context.config().status_urgent)
    opened(normal)
    settle(normal, clock)
    assert job_with(normal, "preparing").state == JobState.SUCCEEDED
    assert store.writes == [(order_id, PREPARING)]


# An older status never overwrites a newer one.


def test_a_failed_older_status_is_not_sent_over_a_newer_one(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    store.refused_titles = {PREPARING}
    done = finish(normal, clock)
    order_id = done.orders[0].id
    preparing = job_with(normal, "preparing")
    assert (preparing.state, preparing.last_error) == (JobState.FAILED, "konimbo_rejected")
    assert done.state is FulfillmentState.COMPLETED
    assert store.get_order(order_id).status_title == PICKUP
    # Konimbo takes the status now, but the order has moved on: packing started must not
    # replace waiting for pickup.
    store.refused_titles = set()
    with pytest.raises(ServiceError, match="job_superseded"):
        normal.jobs.retry(ADMIN, preparing.id)
    assert store.writes == [(order_id, PICKUP)]
    assert store.get_order(order_id).status_title == PICKUP


def test_the_worker_itself_never_sends_an_older_status_over_a_newer_one(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    store.refused_titles = {PREPARING}
    done = finish(normal, clock)
    order_id = done.orders[0].id
    store.refused_titles = set()
    # However the old job came to be waiting again (not through the retry, which refuses).
    with normal.context.db.session(write=True) as session:
        old = session.get(Job, job_with(normal, "preparing").id)
        assert old is not None
        old.state = JobState.PENDING
        old.attempts = 0
        old.run_after = clock()
    settle(normal, clock)
    stopped = job_with(normal, "preparing")
    assert (stopped.state, stopped.last_error) == (JobState.FAILED, "job_superseded")
    assert store.writes == [(order_id, PICKUP)]
    assert store.get_order(order_id).status_title == PICKUP


# What a confirmation covers.


def complete_and_go_on(services: Services, fulfillment_id: int) -> ActionResult:
    return services.work.act(
        DANA,
        fulfillment_id,
        ActionInput(action=Action.COMPLETE_ORDER),
        credentials=NO_CREDENTIALS,
        auto_next=True,
    )


def test_confirming_a_completion_does_not_confirm_the_next_orders_write(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    with request_scope(confirmed=True):
        view = opened(normal)
        pack_everything(normal, DANA, view)
    with request_scope(confirmed=False), pytest.raises(StoreWriteUnconfirmed) as refused:
        complete_and_go_on(normal, view.id)
    # The person is asked about this order's status only.
    assert [effect.order_id for effect in refused.value.effects] == [view.orders[0].id]
    with request_scope(confirmed=True):
        result = complete_and_go_on(normal, view.id)
    # The order is completed; the next one was not opened, because opening it writes to the
    # store too and nobody was asked about that.
    assert result.ok and result.navigated_to is None
    assert result.speech.endswith('אמרו "הזמנה הבאה" כדי להמשיך.')
    purposes = [job.payload["purpose"] for job in jobs(normal)]
    assert purposes.count("preparing") == 1 and purposes.count("awaiting_pickup") == 1
    with request_scope(confirmed=False), pytest.raises(StoreWriteUnconfirmed) as asked:
        normal.work.next(DANA)
    assert [effect.order_id for effect in asked.value.effects] != [view.orders[0].id]


def test_going_on_after_a_completion_opens_the_next_order_when_nothing_is_written(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live(konimbo_status_preparing="")
    with request_scope(confirmed=True):
        view = opened(normal)
        pack_everything(normal, DANA, view)
        result = complete_and_go_on(normal, view.id)
    assert result.navigated_to not in (None, view.id)


def test_going_on_after_the_last_order_says_the_queue_is_empty(services: Services) -> None:
    services.sync.run()
    only = services.work.queue(DANA).items[0]
    services.work.choose(DANA, category=None, batch=[only.id])
    view = opened(services)
    pack_everything(services, DANA, view)
    result = complete_and_go_on(services, view.id)
    assert result.ok and result.navigated_to is None
    assert result.speech.endswith("אין עוד הזמנות בתור.")
