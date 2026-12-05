"""Undoing a write to the real Konimbo: only when it is certain what it would put back."""

import pytest

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import Action, FulfillmentState, JobKind, JobState, ReviewDecision
from teva_delivery.domain.errors import ServiceError
from teva_delivery.providers.demo import DemoStore
from teva_delivery.services import history
from teva_delivery.services.confirmation import StoreWriteUnconfirmed, request_scope

from ..live import PICKUP, PREPARING, LiveStores, finish, job_with, jobs, konimbo, opened
from ..support import ADMIN, DANA, act, settle


def test_an_undo_puts_the_status_back_once(live: LiveStores, clock: ManualClock) -> None:
    normal = live()
    store = konimbo(normal)
    view = opened(normal)
    order_id = view.orders[0].id
    before = store.get_order(order_id).status_title
    assert before is not None
    settle(normal, clock)
    original = job_with(normal, "preparing")
    assert original.payload["before_status"] == before
    undo_id = normal.jobs.undo(ADMIN, original.id)
    # Asking twice (a double tap, two admins) is one undo.
    assert normal.jobs.undo(ADMIN, original.id) == undo_id
    settle(normal, clock)
    assert normal.jobs.undo(ADMIN, original.id) == undo_id
    assert store.writes == [(order_id, PREPARING), (order_id, before)]
    assert store.get_order(order_id).status_title == before
    undo = job_with(normal, "undo")
    assert (undo.id, undo.state, undo.payload["reverts_id"]) == (
        undo_id,
        JobState.SUCCEEDED,
        original.id,
    )
    # The undo itself is not something to undo.
    with pytest.raises(ServiceError, match="store_undo_not_confirmed"):
        normal.jobs.undo(ADMIN, undo_id)
    listed = history.writes(normal.context, before=None, order_id=order_id, fulfillment_id=None)
    first = next(entry for entry in listed.entries if entry.id == original.id)
    assert (first.undo_id, first.undo_state, first.undo_blocked) == (
        undo_id,
        JobState.SUCCEEDED,
        None,
    )


def test_only_an_admin_undoes(live: LiveStores, clock: ManualClock) -> None:
    normal = live()
    opened(normal)
    settle(normal, clock)
    with pytest.raises(ServiceError, match="admin_required"):
        normal.jobs.undo(DANA, job_with(normal, "preparing").id)


def test_an_undo_is_a_write_a_person_confirms(live: LiveStores, clock: ManualClock) -> None:
    normal = live()
    view = opened(normal)
    settle(normal, clock)
    original = job_with(normal, "preparing")
    with request_scope(confirmed=False), pytest.raises(StoreWriteUnconfirmed) as refused:
        normal.jobs.undo(ADMIN, original.id)
    assert "ביטול" in refused.value.effects[0].text
    assert [job.payload["purpose"] for job in jobs(normal)] == ["preparing"]
    with request_scope(confirmed=True):
        normal.jobs.undo(ADMIN, original.id)
    assert [job.payload["purpose"] for job in jobs(normal)] == ["preparing", "undo"]
    assert konimbo(normal).writes == [(view.orders[0].id, PREPARING)]


def test_an_undo_stops_when_the_office_changed_the_order_meanwhile(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    view = opened(normal)
    order_id = view.orders[0].id
    settle(normal, clock)
    original = job_with(normal, "preparing")
    normal.jobs.undo(ADMIN, original.id)
    # Between the request and the worker, the office moves the order.
    urgent = normal.context.config().status_urgent
    DemoStore.append_status(store, order_id, title=urgent, comment="", username="office")
    settle(normal, clock)
    undo = job_with(normal, "undo")
    assert (undo.state, undo.last_error) == (JobState.FAILED, "store_undo_conflict")
    assert store.writes == [(order_id, PREPARING)]
    assert store.get_order(order_id).status_title == urgent
    # The stop is final: trying again would only put the old status over the office's.
    with pytest.raises(ServiceError, match="job_not_retryable"):
        normal.jobs.retry(ADMIN, undo.id)


def test_an_undo_stops_when_only_a_comment_was_added_meanwhile(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    view = opened(normal)
    order_id = view.orders[0].id
    settle(normal, clock)
    normal.jobs.undo(ADMIN, job_with(normal, "preparing").id)
    note = normal.context.config().note_title
    DemoStore.append_status(store, order_id, title=note, comment="הלקוח ביקש", username="office")
    settle(normal, clock)
    assert job_with(normal, "undo").last_error == "store_undo_conflict"
    assert store.writes == [(order_id, PREPARING)]


def test_only_the_latest_write_to_an_order_can_be_undone(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    # A self pickup order: no shipment hangs on its statuses.
    self_pickup = next(
        item for item in normal.work.queue(DANA).items if item.category == "self_pickup"
    )
    view = normal.work.open(DANA, self_pickup.id).fulfillment
    assert view is not None
    for line in view.lines:
        act(normal, DANA, view.id, Action.CONFIRM_PRODUCT, line_id=line.id, everything=True)
    for note in view.notes:
        if note.requires_confirmation and not note.confirmed:
            act(normal, DANA, view.id, Action.CONFIRM_ORDER_NOTE, note_id=note.id)
    act(normal, DANA, view.id, Action.COMPLETE_ORDER)
    settle(normal, clock)
    assert normal.work.show(DANA, view.id).state is FulfillmentState.COMPLETED
    preparing, pickup = job_with(normal, "preparing"), job_with(normal, "awaiting_pickup")
    with pytest.raises(ServiceError, match="store_undo_newer"):
        normal.jobs.undo(ADMIN, preparing.id)
    # The latest one can: the order goes back to the status it had before it.
    normal.jobs.undo(ADMIN, pickup.id)
    settle(normal, clock)
    order_id = view.orders[0].id
    assert konimbo(normal).get_order(order_id).status_title == PREPARING
    # And then nothing older: the undo is the latest write now.
    with pytest.raises(ServiceError, match="store_undo_newer"):
        normal.jobs.undo(ADMIN, preparing.id)


def test_a_status_that_sent_the_order_on_its_way_cannot_be_undone(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    done = finish(normal, clock)
    assert done.state is FulfillmentState.COMPLETED and done.shipment is not None
    # Konimbo wrote the shipment into the history next to the status: the order is no longer
    # what it was before the write, so there is no certain way back.
    with pytest.raises(ServiceError, match="store_undo_not_confirmed"):
        normal.jobs.undo(ADMIN, job_with(normal, "awaiting_pickup").id)
    assert konimbo(normal).get_order(done.orders[0].id).status_title == PICKUP


def test_a_status_that_may_have_sent_the_order_cannot_be_undone_either(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    # Nothing shows in the order's history, but the order ships: the status may have sent it.
    konimbo(normal).cargo_integration = False
    view = finish(normal, clock)
    pickup = job_with(normal, "awaiting_pickup")
    assert pickup.state == JobState.SUCCEEDED and pickup.result is not None
    assert pickup.result.get("undo_fingerprint")
    with pytest.raises(ServiceError, match="store_undo_shipping"):
        normal.jobs.undo(ADMIN, pickup.id)
    listed = history.writes(
        normal.context, before=None, order_id=view.orders[0].id, fulfillment_id=None
    )
    assert listed.entries[0].undo_blocked is not None


def test_a_note_in_the_history_cannot_be_undone(live: LiveStores, clock: ManualClock) -> None:
    normal = live()
    review = normal.duplicates.reviews()[0]
    normal.duplicates.decide(DANA, review.id, ReviewDecision.MARK_DUPLICATE)
    settle(normal, clock)
    note = next(job for job in jobs(normal) if job.kind == JobKind.KONIMBO_NOTE)
    assert note.state == JobState.SUCCEEDED
    with pytest.raises(ServiceError, match="store_undo_note"):
        normal.jobs.undo(ADMIN, note.id)


def test_a_write_that_did_not_change_the_status_has_nothing_to_undo(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live(konimbo_status_preparing="")
    store = konimbo(normal)
    waiting = normal.context.config().status_awaiting_inventory
    view = opened(normal)
    order_id = view.orders[0].id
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
    inventory = job_with(normal, "inventory")
    assert inventory.state == JobState.SUCCEEDED
    with pytest.raises(ServiceError, match="store_undo_no_change"):
        normal.jobs.undo(ADMIN, inventory.id)


def test_nothing_is_undone_while_another_mode_is_on_the_screens(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    store = konimbo(normal)
    view = opened(normal)
    order_id = view.orders[0].id
    settle(normal, clock)
    original = job_with(normal, "preparing")
    undo_id = normal.jobs.undo(ADMIN, original.id)
    # An admin switches the screens to safe mode before the worker ran the undo.
    normal.context.serving = lambda: False
    settle(normal, clock)
    assert job_with(normal, "undo").state == JobState.PENDING
    assert store.writes == [(order_id, PREPARING)]
    listed = history.writes(normal.context, before=None, order_id=None, fulfillment_id=None)
    assert listed.entries[0].undo_id == undo_id
    assert listed.entries[0].undo_state == JobState.PENDING
    # Normal mode is chosen again: the undo runs, after checking the order once more.
    normal.context.serving = lambda: True
    settle(normal, clock)
    assert job_with(normal, "undo").state == JobState.SUCCEEDED
    assert len(store.writes) == 2


def test_an_undo_asked_in_safe_mode_is_refused(live: LiveStores, clock: ManualClock) -> None:
    safe = live("safe")
    opened(safe)
    settle(safe, clock)
    kept = job_with(safe, "preparing")
    assert kept.dry_run
    with pytest.raises(ServiceError, match="store_undo_unavailable"):
        safe.jobs.undo(ADMIN, kept.id)
    assert konimbo(safe).writes == []
