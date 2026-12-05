"""Normal mode on trial, layer by layer: every way to touch another order is closed."""

from collections.abc import Callable

import pytest
from sqlalchemy import select

from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import (
    Action,
    FulfillmentState,
    JobKind,
    JobState,
    PrintMode,
    ReviewDecision,
)
from teva_delivery.domain.errors import ServiceError
from teva_delivery.persistence.models import Fulfillment, Job
from teva_delivery.services import trial
from teva_delivery.services.completion import marker_for
from teva_delivery.services.container import Services
from teva_delivery.services.records import enqueue

from ..live import PICKUP, PREPARING, LiveStores, finish, job_with, jobs, konimbo, opened
from ..support import ADMIN, DANA, YOSSI, act, pack_everything, settle


def on_trial(services: Services, *orders: str) -> None:
    """Open normal mode for these orders only, as ``Stores`` does for an admin."""
    chosen = frozenset(orders)
    services.context.trial = lambda: chosen


def open_to_all(services: Services) -> None:
    services.context.trial = lambda: None


def ready(services: Services) -> list[tuple[int, str]]:
    """The packages that can be packed, as (package, order number), in queue order."""
    return [
        (item.id, item.order_ids[0])
        for item in services.work.queue(DANA).items
        if item.state is FulfillmentState.READY
    ]


def refused(call: Callable[[], object]) -> None:
    with pytest.raises(ServiceError) as error:
        call()
    assert error.value.code == "trial_other_order"


def test_only_the_trials_package_can_be_opened_packed_and_written_to(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    (first, first_order), (second, second_order), *_ = ready(normal)
    on_trial(normal, second_order)
    assert [item.id for item in normal.work.queue(DANA).items if not item.locked] == [second]
    refused(lambda: normal.work.open(DANA, first))
    # "Next" takes the trial's package although another one is ahead of it.
    view = opened(normal)
    assert (view.id, view.orders[0].id) == (second, second_order)
    pack_everything(normal, DANA, view)
    act(normal, DANA, view.id, Action.COMPLETE_ORDER)
    with pytest.raises(ServiceError) as nothing_else:
        normal.work.next(DANA)
    assert nothing_else.value.code == "no_next_order"
    settle(normal, clock)
    assert konimbo(normal).writes == [(second_order, PREPARING), (second_order, PICKUP)]
    assert {job.order_id for job in jobs(normal)} == {second_order}
    assert normal.work.show(DANA, first).state is FulfillmentState.READY
    assert first_order not in {order for order, _ in konimbo(normal).writes}


def test_a_trial_is_of_normal_mode_only(live: LiveStores) -> None:
    safe = live("safe")
    on_trial(safe, "1")
    # Safe mode and the mock store never write to the real store: nothing is locked there.
    assert safe.context.trial_orders is None
    assert opened(safe).state is FulfillmentState.PACKING


def test_a_label_or_a_shipment_is_only_for_the_trials_package(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live(labels=True)
    done = finish(normal, clock)
    assert done.state is FulfillmentState.PACKED and done.shipment is not None
    other = ready(normal)[0][1]
    on_trial(normal, other)
    printer = normal.context.providers.printer
    # A label also completes the order in Konimbo: not for a package outside the trial.
    refused(
        lambda: act(normal, DANA, done.id, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.MANUAL)
    )
    assert getattr(printer, "printed", None) == []
    refused(lambda: normal.shipments.link(DANA, done.id, "51000099"))
    assert normal.work.show(DANA, done.id).state is FulfillmentState.PACKED
    # Once every order is open again, the label prints and the order is completed.
    open_to_all(normal)
    act(normal, DANA, done.id, Action.PRINT_SHIPPING_LABEL, print_mode=PrintMode.MANUAL)
    settle(normal, clock)
    assert normal.work.show(DANA, done.id).state is FulfillmentState.COMPLETED


def test_office_actions_on_another_order_are_refused(live: LiveStores, clock: ManualClock) -> None:
    normal = live()
    view = opened(normal)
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
    assert normal.work.show(DANA, view.id).state is FulfillmentState.AWAITING_INVENTORY
    writes = list(konimbo(normal).writes)
    review = normal.duplicates.reviews()[0]
    on_trial(normal, "99999")
    refused(lambda: normal.work.resolve_inventory(ADMIN, view.id))
    refused(lambda: normal.duplicates.decide(ADMIN, review.id, ReviewDecision.MARK_DUPLICATE))
    refused(lambda: normal.jobs.undo(ADMIN, job_with(normal, "inventory").id))
    settle(normal, clock)
    assert konimbo(normal).writes == writes
    assert normal.work.show(DANA, view.id).state is FulfillmentState.AWAITING_INVENTORY
    assert normal.duplicates.reviews()[0].id == review.id


def test_an_order_left_open_when_the_trial_began_is_paused_without_a_word_to_konimbo(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live(konimbo_status_preparing="")
    view = opened(normal)
    act(
        normal,
        DANA,
        view.id,
        Action.REPORT_MISSING_INVENTORY,
        line_id=view.lines[0].id,
        reason="נגמר",
    )
    other = ready(normal)[0][1]
    on_trial(normal, other)
    # Nobody touches it for an hour: outside a trial this would write "awaiting inventory".
    clock.advance(3600)
    assert normal.work.pause_abandoned() == 1
    settle(normal, clock)
    assert konimbo(normal).writes == []
    assert jobs(normal) == []
    shown = normal.work.show(DANA, view.id)
    assert shown.state is FulfillmentState.PAUSED
    # What was reported is kept for when the order can be worked on again.
    assert any(line.missing for line in shown.lines)


def test_jobs_of_other_orders_wait_and_never_crowd_out_the_trials(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    (_, first_order), (_, second_order), *_ = ready(normal)
    # Sixty writes for another order were recorded before the trial (more than one round).
    with normal.context.db.session(write=True) as session:
        for index in range(60):
            key = f"held:{index}"
            enqueue(
                session,
                JobKind.KONIMBO_STATUS,
                key,
                {
                    "order_id": first_order,
                    "title": PREPARING,
                    "comment": marker_for(key),
                    "marker": marker_for(key),
                    "purpose": "preparing",
                    "changes_state": True,
                },
                now=clock(),
                max_attempts=6,
                order_id=first_order,
            )
    on_trial(normal, second_order)
    view = opened(normal)
    assert view.orders[0].id == second_order
    settle(normal, clock)
    assert konimbo(normal).writes == [(second_order, PREPARING)]
    held = [job for job in jobs(normal) if job.order_id == first_order]
    assert len(held) == 60
    assert all((job.state, job.attempts) == (JobState.PENDING, 0) for job in held)
    assert normal.overview.waiting_writes() == 60


def test_a_job_already_running_when_the_trial_begins_is_not_sent(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    view = opened(normal)
    order_id = view.orders[0].id
    # The worker has taken the job; an admin starts a trial of another order before it sends.
    job_id = normal.worker.claim()
    assert job_id is not None
    on_trial(normal, "99999")
    normal.worker.run_job(job_id)
    waiting = job_with(normal, "preparing")
    assert (waiting.state, waiting.attempts, waiting.last_error) == (
        JobState.PENDING,
        0,
        "trial_other_order",
    )
    assert "sent" not in waiting.payload
    settle(normal, clock)
    assert konimbo(normal).writes == []
    open_to_all(normal)
    settle(normal, clock)
    assert konimbo(normal).writes == [(order_id, PREPARING)]


def test_a_package_of_two_orders_needs_both_in_the_trial(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    review = normal.duplicates.reviews()[0]
    normal.duplicates.decide(ADMIN, review.id, ReviewDecision.CONSOLIDATE)
    with normal.context.db.session() as session:
        package = next(row for row in session.scalars(select(Fulfillment)) if len(row.orders) > 1)
        package_id, orders = package.id, sorted(order.id for order in package.orders)
    assert len(orders) == 2
    on_trial(normal, orders[0])
    # One of its two orders would be written to without being part of the trial.
    refused(lambda: normal.work.open(DANA, package_id))
    assert not trial.covers(normal.context, _package(normal, package_id))
    on_trial(normal, *orders)
    view = normal.work.open(DANA, package_id).fulfillment
    assert view is not None and view.state is FulfillmentState.PACKING
    pack_everything(normal, DANA, view)
    act(normal, DANA, view.id, Action.COMPLETE_ORDER)
    settle(normal, clock)
    assert {order for order, _ in konimbo(normal).writes} == set(orders)


def _package(services: Services, package_id: int) -> Fulfillment:
    with services.context.db.session() as session:
        package = session.get(Fulfillment, package_id)
        assert package is not None
        assert package.orders is not None  # loaded while the session is open
        return package


def test_a_batch_and_going_back_skip_what_is_outside_the_trial(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live(konimbo_status_preparing="")
    (first, _), (second, second_order), (third, _), *_ = ready(normal)
    # Yossi opened one package and left it, before the trial.
    normal.work.open(YOSSI, first)
    normal.work.release(YOSSI, first)
    on_trial(normal, second_order)
    with pytest.raises(ServiceError) as no_way_back:
        normal.work.previous(YOSSI)
    assert no_way_back.value.code == "no_previous_order"
    # A batch chosen on the queue screen: only the trial's package is handed out.
    normal.work.choose(DANA, category=None, batch=[first, third, second])
    view = opened(normal)
    assert view.id == second
    pack_everything(normal, DANA, view)
    act(normal, DANA, view.id, Action.COMPLETE_ORDER)
    with pytest.raises(ServiceError) as done:
        normal.work.next(DANA)
    assert done.value.code == "no_next_order"
    assert normal.work.show(DANA, first).state is FulfillmentState.READY
    assert normal.work.show(DANA, third).state is FulfillmentState.READY


def test_a_trials_order_numbers_are_checked() -> None:
    assert trial.parse([" 30002 ", "30003", "30002", ""]) == {"30002", "30003"}
    for bad in ([], [""], ["abc"], ["12 34"], ["1" * 21], [str(n) for n in range(11)]):
        with pytest.raises(ServiceError) as invalid:
            trial.parse(bad)
        assert invalid.value.code == "trial_orders_invalid"


def test_jobs_recorded_for_the_trial_order_before_it_began_are_sent(
    live: LiveStores, clock: ManualClock
) -> None:
    normal = live()
    view = opened(normal)
    order_id = view.orders[0].id
    on_trial(normal, order_id)
    settle(normal, clock)
    assert konimbo(normal).writes == [(order_id, PREPARING)]
    with normal.context.db.session() as session:
        assert session.scalars(select(Job)).one().state == JobState.SUCCEEDED


def test_the_queue_counts_and_leads_with_what_the_trial_lets_be_packed(live: LiveStores) -> None:
    normal = live()
    before = normal.work.queue(DANA)
    waiting = sum(count.ready for count in before.counts)
    assert waiting > 1
    last, last_order = ready(normal)[-1]

    on_trial(normal, last_order)
    during = normal.work.queue(DANA)
    # One order can be packed, and the screen that offers to start says so.
    assert sum(count.ready for count in during.counts) == 1
    # The trial's package leads the list, and every package is still shown and counted.
    assert during.items[0].id == last
    assert [item.locked for item in during.items] == [False] + [True] * (len(during.items) - 1)
    assert {item.id for item in during.items} == {item.id for item in before.items}
    assert (during.total, during.review) == (before.total, before.review)

    # An order of the trial that the import has not brought leaves nothing to pack.
    on_trial(normal, "999999")
    assert sum(count.ready for count in normal.work.queue(DANA).counts) == 0

    open_to_all(normal)
    assert normal.work.queue(DANA) == before
