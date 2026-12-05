"""Normal mode on trial: the real store with writes, for one chosen order; the rest untouched."""

from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from teva_delivery.app import stores_of
from teva_delivery.domain.enums import JobState
from teva_delivery.domain.errors import ProviderError
from teva_delivery.persistence.models import AuditEvent, Job, RuntimeSetting
from teva_delivery.providers.demo import HOME
from teva_delivery.services.stores import ACTIVE_KEY

from ..support import ADMIN_TOKEN, USER_TOKEN, headers
from .stores import Setup, action, info, not_reads, run_workers, switch

PREPARING = "בהכנה במחסן"
# The real store's orders: three that look like one customer's duplicates (held for review),
# a self pickup order, which is the trial's, and a home delivery ahead of it in the queue.
TRIAL = "30003"
AHEAD = "30005"
OTHERS = ["30001", "30002", "30004", AHEAD]
PACKER = {**headers(), "X-Teva-Store": "konimbo"}
CONFIRMED = {**PACKER, "X-Teva-Confirm-Store": "yes"}
ADMIN = {**headers(ADMIN_TOKEN), "X-Teva-Store": "konimbo", "X-Teva-Confirm-Store": "yes"}


@pytest.fixture
def store(setup: Setup) -> Setup:
    setup.konimbo.add(2, status="הזמנה חדשה", shipping=HOME, seed=11)
    return setup


def queue(client: TestClient) -> dict[str, dict[str, Any]]:
    """The queue's packages by their order number."""
    response = client.get("/api/v1/queue", headers=PACKER)
    assert response.status_code == 200
    return {item["order_ids"][0]: item for item in response.json()["items"]}


def status_in_konimbo(setup: Setup, order_id: str) -> str:
    order = setup.konimbo.order(order_id)
    assert order is not None
    return str(order["status_option_title"])


def pack(client: TestClient, fulfillment: dict[str, Any]) -> None:
    for line in fulfillment["lines"]:
        action(
            client,
            CONFIRMED,
            fulfillment["id"],
            action="confirm_product",
            line_id=line["id"],
            everything=True,
        )
    for note in fulfillment["notes"]:
        if note["requires_confirmation"]:
            action(
                client,
                CONFIRMED,
                fulfillment["id"],
                action="confirm_order_note",
                note_id=note["id"],
            )
    action(client, CONFIRMED, fulfillment["id"], action="complete_order")


def test_normal_mode_opened_for_one_order_touches_nothing_else(store: Setup) -> None:
    setup = store
    app = setup.app(konimbo_status_preparing=PREPARING)
    with TestClient(app) as client:
        stores = stores_of(app)
        status, refused = switch(client, "konimbo", token=USER_TOKEN, trial=[TRIAL])
        assert (status, refused["code"]) == (403, "admin_required")
        status, shown = switch(client, "konimbo", trial=[TRIAL])
        assert (status, shown["store"], shown["confirm_store_writes"]) == (200, "konimbo", True)
        # Not imported yet: the trial names the order, and says it has not been found so far.
        assert shown["trial"] == {"orders": [{"id": TRIAL, "fulfillment_id": None, "state": None}]}
        stores.primary.sync.run()
        listed = queue(client)
        assert sorted(listed) == sorted([TRIAL, *OTHERS])
        # The whole queue is shown; everything but the trial's order is locked, and the trial's
        # order leads the list although the office's order has it last.
        assert [order for order, item in listed.items() if not item["locked"]] == [TRIAL]
        assert next(iter(listed)) == TRIAL
        assert listed[AHEAD]["category"] == "regular"
        assert listed[TRIAL]["category"] == "self_pickup"
        counted = client.get("/api/v1/queue", headers=PACKER).json()["counts"]
        assert {count["category"]: count["ready"] for count in counted if count["ready"]} == {
            "self_pickup": 1
        }
        trial = info(client)["trial"]["orders"]
        assert trial == [{"id": TRIAL, "fulfillment_id": listed[TRIAL]["id"], "state": "ready"}]

        # A locked order cannot be opened, by anyone, confirmed or not. Nothing is recorded.
        for who in (CONFIRMED, ADMIN):
            opened = client.post(f"/api/v1/fulfillments/{listed[AHEAD]['id']}/open", headers=who)
            assert (opened.status_code, opened.json()["code"]) == (409, "trial_other_order")
            assert "ניסיון" in opened.json()["detail"]
        linked = client.post(
            f"/api/v1/fulfillments/{listed[AHEAD]['id']}/shipment/link",
            json={"number": "51000001"},
            headers=ADMIN,
        )
        assert (linked.status_code, linked.json()["code"]) == (409, "trial_other_order")
        assert queue(client)[AHEAD]["state"] == "ready"

        # "Next order" goes straight to the trial's order, wherever it stands in the queue,
        # and still asks before its write.
        asked = client.post("/api/v1/work/next", headers=PACKER)
        assert (asked.status_code, asked.json()["code"]) == (409, "store_write_unconfirmed")
        assert [effect["order_id"] for effect in asked.json()["effects"]] == [TRIAL]
        opened = client.post("/api/v1/work/next", headers=CONFIRMED)
        assert opened.status_code == 200
        fulfillment = opened.json()["fulfillment"]
        assert [order["id"] for order in fulfillment["orders"]] == [TRIAL]
        pack(client, fulfillment)
        # There is no other order to go on to while the trial lasts.
        after = client.post("/api/v1/work/next", headers=CONFIRMED)
        assert (after.status_code, after.json()["code"]) == (404, "no_next_order")

        # The workers do what they do by themselves, for an hour.
        run_workers(app, setup, minutes=60)
        # The real Konimbo got the trial order's two statuses, and nothing else was written.
        assert not_reads(setup) == [f"PUT /v1/orders/{TRIAL}"] * 2
        assert status_in_konimbo(setup, TRIAL) == "ממתין לאיסוף"
        for other in OTHERS:
            assert status_in_konimbo(setup, other) == "הזמנה חדשה"
        with stores.primary.context.db.session() as session:
            assert {job.order_id for job in session.scalars(select(Job))} == {TRIAL}
        assert info(client)["trial"]["orders"][0]["state"] == "completed"


def test_the_konimbo_client_itself_refuses_a_write_outside_the_trial(setup: Setup) -> None:
    app = setup.app()
    with TestClient(app) as client:
        assert switch(client, "konimbo", trial=[TRIAL])[0] == 200
        store = stores_of(app).primary.context.providers.store
        assert store is not None
        # Whatever asked for it: the request never leaves the service.
        with pytest.raises(ProviderError) as refused:
            store.append_status("30001", title=PREPARING, comment="x", username="מחסן")
        assert (refused.value.code, refused.value.sent) == ("trial_other_order", False)
        assert not_reads(setup) == []
        # Once normal mode is open to every order, the same write goes out.
        assert switch(client, "konimbo")[0] == 200
        store.append_status("30001", title=PREPARING, comment="x", username="מחסן")
        assert not_reads(setup) == ["PUT /v1/orders/30001"]


def test_writes_recorded_before_the_trial_wait_until_normal_mode_is_open_to_all(
    store: Setup,
) -> None:
    setup = store
    app = setup.app(konimbo_status_preparing=PREPARING)
    with TestClient(app) as client:
        stores = stores_of(app)
        # Normal mode was on for a moment: an order was opened, and its write never left.
        assert switch(client, "konimbo")[0] == 200
        stores.primary.sync.run()
        first = client.post("/api/v1/work/next", headers=CONFIRMED).json()["fulfillment"]
        earlier = first["orders"][0]["id"]
        assert earlier == AHEAD
        assert switch(client, "safe")[0] == 200
        # The settings screen says a write is waiting in normal mode.
        choice = next(item for item in info(client)["stores"] if item["store"] == "konimbo")
        assert choice["waiting_writes"] == 1

        # The trial: the earlier write stays where it is, and its order stays locked.
        status, shown = switch(client, "konimbo", trial=[TRIAL])
        assert status == 200
        assert next(i for i in shown["stores"] if i["store"] == "konimbo")["waiting_writes"] == 1
        run_workers(app, setup, minutes=60)
        assert not_reads(setup) == []
        assert queue(client)[earlier]["locked"] is True
        opened = client.post(
            f"/api/v1/fulfillments/{queue(client)[TRIAL]['id']}/open", headers=CONFIRMED
        )
        assert opened.status_code == 200
        run_workers(app, setup, minutes=10)
        assert not_reads(setup) == [f"PUT /v1/orders/{TRIAL}"]
        with stores.primary.context.db.session() as session:
            waiting = session.scalars(select(Job).where(Job.state == JobState.PENDING)).all()
            assert [(job.order_id, job.attempts) for job in waiting] == [(earlier, 0)]

        # Opened to every order: the trial is over, and the waiting write goes out.
        status, shown = switch(client, "konimbo")
        assert (status, shown["trial"]) == (200, None)
        assert not any(item["locked"] for item in queue(client).values())
        stores.primary.worker.drain()
        assert not_reads(setup) == [f"PUT /v1/orders/{TRIAL}", f"PUT /v1/orders/{earlier}"]


def test_a_trial_is_only_of_normal_mode_and_of_order_numbers(client: TestClient) -> None:
    status, refused = switch(client, "safe", trial=[TRIAL])
    assert (status, refused["code"]) == (422, "trial_needs_normal_mode")
    for orders in ([], ["  "], ["30002; DROP"], ["abc"]):
        status, refused = switch(client, "konimbo", trial=orders)
        assert (status, refused["code"]) == (422, "trial_orders_invalid"), orders
    assert switch(client, "konimbo", trial=[str(30000 + n) for n in range(11)])[0] == 422
    # Nothing changed: the screens still serve safe mode.
    shown = info(client)
    assert (shown["store"], shown["trial"]) == ("safe", None)
    # A package of orders packed together is a trial of a few numbers, typed with spaces.
    status, shown = switch(client, "konimbo", trial=[" 30002 ", "30003"])
    assert status == 200
    assert [order["id"] for order in shown["trial"]["orders"]] == ["30002", "30003"]


def test_leaving_normal_mode_ends_the_trial(client: TestClient) -> None:
    assert switch(client, "konimbo", trial=[TRIAL])[0] == 200
    status, shown = switch(client, "safe")
    assert (status, shown["store"], shown["trial"]) == (200, "safe", None)
    stores = stores_of(client.app)  # type: ignore[arg-type]
    assert stores.trial_orders() is None
    assert stores.primary.context.trial_orders is None
    # Choosing normal mode again is for every order, unless a trial is asked for again.
    assert switch(client, "konimbo")[1]["trial"] is None


def test_a_trial_survives_a_restart(setup: Setup) -> None:
    with TestClient(setup.app()) as client:
        assert switch(client, "konimbo", trial=[TRIAL])[0] == 200
    with TestClient(setup.app()) as client:
        shown = info(client)
        assert shown["store"] == "konimbo"
        assert [order["id"] for order in shown["trial"]["orders"]] == [TRIAL]
        assert stores_of(client.app).primary.context.trial_orders == frozenset({TRIAL})  # type: ignore[arg-type]


def recorded(setup: Setup) -> Any:
    primary = setup.database("konimbo.sqlite3")
    with primary.session() as session:
        row = session.get(RuntimeSetting, ACTIVE_KEY)
        assert row is not None
        return dict(row.value)


def test_a_trial_is_recorded_so_that_an_older_service_cannot_open_normal_mode(
    setup: Setup,
) -> None:
    with TestClient(setup.app()) as client:
        assert switch(client, "konimbo", trial=[TRIAL])[0] == 200
    # Not "konimbo": a service from before trials reads a mode it does not know, and falls
    # back to the safest one instead of opening normal mode for every order.
    assert recorded(setup) == {"store": "trial", "safe": True, "orders": [TRIAL]}


@pytest.mark.parametrize("orders", [None, [], ["abc"], "30003", [30003]])
def test_a_trial_that_cannot_be_read_back_is_never_normal_mode_for_all(
    setup: Setup, orders: object
) -> None:
    with TestClient(setup.app()) as client:
        assert switch(client, "konimbo", trial=[TRIAL])[0] == 200
    primary = setup.database("konimbo.sqlite3")
    with primary.session(write=True) as session:
        row = session.get(RuntimeSetting, ACTIVE_KEY)
        assert row is not None
        damaged = {"store": "trial", "safe": True}
        row.value = damaged if orders is None else {**damaged, "orders": orders}
    with TestClient(setup.app()) as client:
        shown = info(client)
        assert (shown["store"], shown["trial"]) == ("safe", None)
        assert stores_of(client.app).primary.context.jobs_on_hold  # type: ignore[arg-type]
    with primary.session() as session:
        fallback = session.query(AuditEvent).filter_by(action="store.fallback").one()
        assert fallback.details == {"store": "safe"}
    assert recorded(setup) == {"store": "safe", "safe": True}
