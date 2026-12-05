"""The three modes side by side (mock store, safe mode, normal mode) and the admin's switch."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from teva_delivery.app import create_app, services_of, stores_of
from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.enums import JobKind, JobState
from teva_delivery.mock_konimbo.app import create_app as create_mock_app
from teva_delivery.mock_konimbo.store import MockStore
from teva_delivery.persistence.database import Database
from teva_delivery.persistence.models import AuditEvent, Job, RuntimeSetting
from teva_delivery.providers.demo import HOME
from teva_delivery.providers.konimbo import KonimboClient
from teva_delivery.providers.mock_admin import MockStoreAdmin
from teva_delivery.services.context import Providers
from teva_delivery.services.records import enqueue

from ..support import (
    ADMIN_TOKEN,
    MOCK_TOKEN,
    USER_TOKEN,
    app_transport,
    auth_service,
    headers,
    live_settings,
    make_settings,
)

KONIMBO_TOKEN = "konimbo-token"


@dataclass
class Setup:
    tmp_path: Path
    clock: ManualClock
    konimbo: MockStore
    mock: MockStore
    databases: list[Database] = field(default_factory=list)
    # Every request that reached the (faked) real Konimbo, as "METHOD /path".
    konimbo_requests: list[str] = field(default_factory=list)

    def database(self, name: str) -> Database:
        db = Database(self.tmp_path / name)
        self.databases.append(db)
        return db

    def client(self, store: MockStore, token: str, *, read_only: bool = False) -> KonimboClient:
        inner = app_transport(create_mock_app(store, token))
        seen = self.konimbo_requests if store is self.konimbo else []

        def forward(request: httpx.Request) -> httpx.Response:
            seen.append(f"{request.method} {request.url.path}")
            return inner.handle_request(request)

        return KonimboClient(
            token, budget=100, transport=httpx.MockTransport(forward), read_only=read_only
        )

    def app(
        self, *, konimbo: bool = True, writes: bool = False, mock: bool = True, **extra: Any
    ) -> FastAPI:
        """The service as production runs it, with SQLite and every store faked."""
        overrides: dict[str, Any] = {
            "konimbo_token": KONIMBO_TOKEN if konimbo else "",
            "konimbo_writes": writes,
            **extra,
        }
        if not mock:
            overrides |= {"konimbo_mock_url": None, "konimbo_mock_token": ""}
        settings = live_settings(self.tmp_path, **overrides)
        store = self.client(self.konimbo, KONIMBO_TOKEN) if konimbo else None
        safe_store = self.client(self.konimbo, KONIMBO_TOKEN, read_only=True) if konimbo else None
        return create_app(
            settings,
            providers=Providers(store=store),
            database=self.database("konimbo.sqlite3"),
            mock_providers=Providers(
                store=self.client(self.mock, MOCK_TOKEN),
                mock_reset=MockStoreAdmin(
                    MOCK_TOKEN,
                    base_url="http://teva-konimbo-mock.test/v1",
                    transport=app_transport(create_mock_app(self.mock, MOCK_TOKEN)),
                ),
            ),
            mock_database=self.database("mock.sqlite3"),
            safe_providers=Providers(store=safe_store),
            safe_database=self.database("safe.sqlite3"),
            clock=self.clock,
            auth_transport=httpx.MockTransport(auth_service),
            start_worker=False,
        )


@pytest.fixture
def setup(tmp_path: Path, clock: ManualClock) -> Iterator[Setup]:
    # The real Konimbo has three orders (30001 and up), the mock store its invented ones (200..).
    konimbo = MockStore(tmp_path / "konimbo.json", clock=clock)
    konimbo.reset()
    # Start with no demo orders.
    with konimbo._state(write=True) as state:
        state["orders"] = {}
    konimbo.add(3, status="הזמנה חדשה", seed=7)
    mock = MockStore(tmp_path / "konimbo-mock.json", clock=clock)
    mock.reset()
    built = Setup(tmp_path, clock, konimbo, mock)
    yield built
    for db in built.databases:
        db.dispose()


@pytest.fixture
def client(setup: Setup) -> Iterator[TestClient]:
    app = setup.app()
    with TestClient(app) as test_client:
        # The worker is not running: import the stores that would import (not normal mode).
        stores = stores_of(app)
        for services in stores.all():
            if services is not stores.primary:
                services.sync.run()
        yield test_client


def info(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/v1/info", headers=headers())
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def switch(client: TestClient, store: str, token: str = ADMIN_TOKEN) -> tuple[int, Any]:
    """The answer's status and body."""
    response = client.put("/api/v1/store", json={"store": store}, headers=headers(token))
    return response.status_code, response.json()


def choices(shown: dict[str, Any]) -> dict[str, tuple[bool, list[str]]]:
    return {item["store"]: (item["available"], item["missing"]) for item in shown["stores"]}


def test_with_a_token_the_screens_start_in_safe_mode(client: TestClient) -> None:
    shown = info(client)
    assert (shown["mode"], shown["store"], shown["store_switch"]) == ("live", "safe", True)
    # Safe mode never writes; normal mode, one choice away, would, with no server setting.
    assert shown["konimbo_safe"] == {"ready": True, "missing": [], "writes": False, "note": None}
    assert shown["konimbo"]["writes"] is True
    assert shown["konimbo_mock"] == {"ready": True, "missing": [], "writes": True, "note": None}
    assert choices(shown) == {"mock": (True, []), "safe": (True, []), "konimbo": (True, [])}
    assert [item["store"] for item in shown["stores"] if item["active"]] == ["safe"]
    # Safe mode never reaches Cargo or the label printer, and asks nothing before writes.
    assert shown["cargo"]["note"] == shown["printer"]["note"] == "safe_store"
    assert shown["confirm_store_writes"] is False
    assert client.get("/healthz").json() == {"status": "ok"}


def test_safe_mode_serves_the_real_orders_from_a_database_of_its_own(
    client: TestClient, setup: Setup
) -> None:
    stores = stores_of(client.app)  # type: ignore[arg-type]
    assert services_of(client.app) is stores.safe  # type: ignore[arg-type]
    work = client.post("/api/v1/work/next", headers=headers()).json()
    assert work["fulfillment"]["orders"][0]["id"].startswith("300")
    # Normal mode's database holds none of it: it imports only while the screens serve it.
    with stores.primary.context.db.session() as session:
        assert session.query(AuditEvent).filter_by(action="order.imported").count() == 0
    assert not any(request.startswith("PUT") for request in setup.konimbo_requests)


def test_an_admin_switches_every_screen_between_the_modes(client: TestClient) -> None:
    status, refused = switch(client, "mock", token=USER_TOKEN)
    assert (status, refused["code"]) == (403, "admin_required")
    assert switch(client, "real")[0] == 422

    status, switched = switch(client, "mock")
    assert (status, switched["store"]) == (200, "mock")
    shown = info(client)
    assert shown["store"] == "mock"
    assert shown["cargo"]["note"] == shown["printer"]["note"] == "mock_store"
    stores = stores_of(client.app)  # type: ignore[arg-type]
    assert services_of(client.app) is stores.mock  # type: ignore[arg-type]
    work = client.post("/api/v1/work/next", headers=headers()).json()
    assert work["fulfillment"]["orders"][0]["id"].startswith("200")

    # A screen that still shows safe mode is refused, not served the mock store's orders.
    stale = client.post("/api/v1/work/next", headers={**headers(), "X-Teva-Store": "safe"})
    assert (stale.status_code, stale.json()["code"]) == (409, "store_switched")
    fresh = client.get("/api/v1/sync", headers={**headers(), "X-Teva-Store": "mock"})
    assert fresh.status_code == 200

    # Normal mode needs no server setting: every screen then warns, and each write asks.
    status, switched = switch(client, "konimbo")
    assert (status, switched["store"], switched["confirm_store_writes"]) == (200, "konimbo", True)
    shown = info(client)
    assert shown["konimbo"]["writes"] is True
    assert shown["cargo"]["note"] is None
    assert services_of(client.app) is stores.primary  # type: ignore[arg-type]

    assert switch(client, "safe")[1]["store"] == "safe"
    assert services_of(client.app) is stores.safe  # type: ignore[arg-type]
    with stores.primary.context.db.session() as session:
        audited = session.query(AuditEvent).filter_by(action="store.switched").all()
    assert [(event.actor, event.details) for event in audited] == [
        ("manager", {"store": "mock"}),
        ("manager", {"store": "konimbo"}),
        ("manager", {"store": "safe"}),
    ]


def test_normal_mode_is_chosen_on_the_screen_and_never_by_itself(setup: Setup) -> None:
    with TestClient(setup.app()) as client:
        # The screens start in safe mode; normal mode is one admin's choice away.
        assert info(client)["store"] == "safe"
        assert switch(client, "konimbo")[0] == 200
    # A restart keeps the choice an admin made among the modes.
    with TestClient(setup.app()) as client:
        shown = info(client)
        assert (shown["store"], shown["confirm_store_writes"]) == ("konimbo", True)


def test_a_choice_made_before_safe_mode_existed_gives_way_to_safe_mode(setup: Setup) -> None:
    with TestClient(setup.app()):
        pass
    # Before safe mode, "konimbo" meant Konimbo without writes: it must not become normal mode.
    primary = setup.databases[0]
    with primary.session(write=True) as session:
        session.add(
            RuntimeSetting(
                key="active_store",
                value={"store": "konimbo"},
                updated_at=setup.clock(),
                updated_by="manager",
            )
        )
    with TestClient(setup.app()) as client:
        assert info(client)["store"] == "safe"
    with primary.session() as session:
        fallback = session.query(AuditEvent).filter_by(action="store.fallback").one()
        row = session.get(RuntimeSetting, "active_store")
        assert row is not None and row.value == {"store": "safe", "safe": True}
    assert (fallback.actor, fallback.details) == ("system", {"store": "safe"})
    # The mock store chosen while there was no API key gives way to safe mode once there is one.
    with TestClient(setup.app(konimbo=False)) as client:
        assert switch(client, "mock")[0] == 200
    with TestClient(setup.app()) as client:
        assert info(client)["store"] == "safe"


def test_normal_mode_alone_writes_only_with_the_server_setting(
    setup: Setup, tmp_path: Path, clock: ManualClock
) -> None:
    # Safe mode's database is missing (PostgreSQL at "db") and there is no mock store, so normal
    # mode runs alone: nobody chose it, so its writes are test mode until TEVA_KONIMBO_WRITES.
    for writes in (False, True):
        settings = live_settings(
            tmp_path,
            konimbo_token=KONIMBO_TOKEN,
            konimbo_writes=writes,
            konimbo_mock_url=None,
            konimbo_mock_token="",
        )
        app = create_app(
            settings,
            providers=Providers(store=setup.client(setup.konimbo, KONIMBO_TOKEN)),
            database=setup.database(f"konimbo-{writes}.sqlite3"),
            clock=clock,
            auth_transport=httpx.MockTransport(auth_service),
            start_worker=False,
        )
        with TestClient(app) as client:
            shown = info(client)
            assert (shown["store"], shown["store_switch"]) == ("konimbo", False)
            assert shown["konimbo"]["writes"] is writes
            assert shown["confirm_store_writes"] is writes


def test_in_normal_mode_a_write_waits_for_the_person_to_confirm_it(setup: Setup) -> None:
    app = setup.app(konimbo_status_preparing="בהכנה במחסן")
    with TestClient(app) as client:
        assert switch(client, "konimbo")[0] == 200
        stores = stores_of(app)
        stores.primary.sync.run()
        shown = {**headers(), "X-Teva-Store": "konimbo"}

        refused = client.post("/api/v1/work/next", headers=shown)
        assert refused.status_code == 409
        body = refused.json()
        assert body["code"] == "store_write_unconfirmed"
        assert body["detail"] == "הפעולה תשנה את החנות האמיתית. צריך לאשר אותה לפני שהיא נשלחת."
        [effect] = body["effects"]
        assert effect["target"] == "konimbo" and effect["order_id"].startswith("300")
        assert "בהכנה במחסן" in effect["text"]
        # Nothing was claimed and nothing is on its way to Konimbo.
        assert client.get("/api/v1/work", headers=shown).json()["fulfillment"] is None

        confirmed = client.post(
            "/api/v1/work/next", headers={**shown, "X-Teva-Confirm-Store": "yes"}
        )
        assert confirmed.status_code == 200
        assert confirmed.json()["fulfillment"]["orders"][0]["id"] == effect["order_id"]
        assert not any(request.startswith("PUT") for request in setup.konimbo_requests)
        stores.primary.worker.drain()
        assert f"PUT /v1/orders/{effect['order_id']}" in setup.konimbo_requests


def test_the_choice_survives_a_restart(setup: Setup) -> None:
    with TestClient(setup.app()) as client:
        assert switch(client, "mock")[0] == 200
    with TestClient(setup.app()) as client:
        assert info(client)["store"] == "mock"


def test_without_a_konimbo_token_the_screens_serve_the_mock_store(setup: Setup) -> None:
    with TestClient(setup.app(konimbo=False)) as client:
        shown = info(client)
        assert shown["store"] == "mock"
        assert shown["konimbo"]["ready"] is False
        assert shown["konimbo"]["missing"] == ["TEVA_KONIMBO_TOKEN"]
        assert shown["konimbo_safe"] is None
        assert shown["konimbo_mock"]["ready"] is True
        assert choices(shown) == {
            "mock": (True, []),
            "safe": (False, ["TEVA_KONIMBO_TOKEN"]),
            "konimbo": (False, ["TEVA_KONIMBO_TOKEN"]),
        }
        status, refused = switch(client, "safe")
        assert (status, refused["code"]) == (409, "store_unavailable")


def test_safe_mode_runs_without_the_mock_store(setup: Setup) -> None:
    with TestClient(setup.app(mock=False)) as client:
        shown = info(client)
        assert (shown["store"], shown["store_switch"]) == ("safe", True)
        assert choices(shown)["mock"] == (False, ["TEVA_KONIMBO_MOCK_URL"])


def test_a_store_whose_database_is_missing_is_left_out(
    setup: Setup, tmp_path: Path, clock: ManualClock
) -> None:
    settings = live_settings(tmp_path, konimbo_token=KONIMBO_TOKEN)
    # No safe database is passed, so safe mode uses PostgreSQL at "db", which does not exist.
    app = create_app(
        settings,
        providers=Providers(store=setup.client(setup.konimbo, KONIMBO_TOKEN)),
        database=setup.database("konimbo.sqlite3"),
        mock_providers=Providers(store=setup.client(setup.mock, MOCK_TOKEN)),
        mock_database=setup.database("mock.sqlite3"),
        clock=clock,
        auth_transport=httpx.MockTransport(auth_service),
        start_worker=False,
    )
    with TestClient(app) as client:
        shown = info(client)
        assert shown["store"] == "mock"
        assert shown["konimbo_safe"] == {
            "ready": False,
            "missing": ["TEVA_KONIMBO_SAFE_DATABASE"],
            "writes": None,
            "note": "database_unavailable",
        }
        assert choices(shown)["safe"] == (False, ["TEVA_KONIMBO_SAFE_DATABASE"])
        assert stores_of(app).unavailable == {"safe": "database_unavailable"}


def test_screens_hear_only_the_store_they_serve(client: TestClient) -> None:
    stores = stores_of(client.app)  # type: ignore[arg-type]
    assert stores.mock is not None and stores.safe is not None
    with client.websocket_connect("/api/v1/events", headers=headers()) as socket:
        assert socket.receive_json() == {"type": "hello"}
        stores.mock.context.events.queue_changed()
        stores.primary.context.events.queue_changed()
        stores.safe.context.events.queue_changed()
        assert socket.receive_json() == {"type": "queue", "store": "safe"}
        assert switch(client, "mock")[0] == 200
        assert socket.receive_json() == {"type": "store", "active": "mock"}
        stores.safe.context.events.queue_changed()
        stores.mock.context.events.queue_changed()
        assert socket.receive_json() == {"type": "queue", "store": "mock"}


def test_only_the_store_on_the_screens_imports(client: TestClient, setup: Setup) -> None:
    stores = stores_of(client.app)  # type: ignore[arg-type]
    assert stores.safe is not None and stores.mock is not None
    imports = {
        stack.context.store_kind: next(
            task for task in stack.worker.tasks if task.name == "konimbo.import"
        )
        for stack in stores.all()
    }
    assert [kind for kind, task in imports.items() if task.when and task.when()] == ["safe"]
    before = len(setup.konimbo_requests)
    stores.primary.worker.run_tasks()
    assert len(setup.konimbo_requests) == before
    assert switch(client, "mock")[0] == 200
    assert [kind for kind, task in imports.items() if task.when and task.when()] == ["mock"]


def test_without_any_other_store_there_is_nothing_to_switch(
    tmp_path: Path, clock: ManualClock
) -> None:
    settings = make_settings(
        tmp_path, auth_disabled=False, auth_url="http://auth.internal", auth_service_key="k" * 40
    )
    app = create_app(
        settings, clock=clock, auth_transport=httpx.MockTransport(auth_service), start_worker=False
    )
    with TestClient(app) as client:
        shown = info(client)
        assert (shown["store"], shown["konimbo_mock"], shown["store_switch"]) == (
            "demo",
            None,
            False,
        )
        assert shown["stores"] == []
        status, refused = switch(client, "mock")
        assert (status, refused["code"]) == (409, "store_switch_unavailable")


# Safe mode never changes the real store: whatever is done on the screens, and whatever the
# workers do by themselves meanwhile, only reads reach Konimbo.


def not_reads(setup: Setup) -> list[str]:
    """Every request that reached the (faked) real Konimbo and was not a read."""
    return [request for request in setup.konimbo_requests if not request.startswith("GET ")]


def run_workers(app: FastAPI, setup: Setup, *, minutes: int) -> None:
    """Every store's worker, as its thread would run it: periodic tasks, then due jobs."""
    stores = stores_of(app)
    for _ in range(minutes // 5):
        setup.clock.advance(300)
        for stack in stores.all():
            stack.worker.run_once()
            stack.worker.drain()


def action(client: TestClient, shown: dict[str, str], fulfillment: int, **body: Any) -> Any:
    response = client.post(f"/api/v1/fulfillments/{fulfillment}/actions", json=body, headers=shown)
    assert response.status_code == 200, response.text
    return response.json()


def test_in_safe_mode_nothing_but_a_read_ever_reaches_konimbo(
    client: TestClient, setup: Setup
) -> None:
    app: FastAPI = client.app  # type: ignore[assignment]
    stores = stores_of(app)
    assert services_of(app) is stores.safe and stores.safe is not None
    shown = {**headers(), "X-Teva-Store": "safe"}
    admin = {**headers(ADMIN_TOKEN), "X-Teva-Store": "safe"}
    # Two more real orders, imported from the office.
    setup.konimbo.add(2, status="הזמנה חדשה", shipping=HOME, seed=11)
    assert client.post("/api/v1/sync/run", headers=admin).status_code == 200

    # A whole order: claimed, packed and completed (awaiting pickup in Konimbo).
    first = client.post("/api/v1/work/next", headers=shown).json()["fulfillment"]
    for line in first["lines"]:
        action(
            client,
            shown,
            first["id"],
            action="confirm_product",
            line_id=line["id"],
            everything=True,
        )
    for note in first["notes"]:
        if note["requires_confirmation"]:
            action(client, shown, first["id"], action="confirm_order_note", note_id=note["id"])
    action(client, shown, first["id"], action="complete_order")
    # Safe mode has no Cargo and no printer: a label is refused, nothing goes out either.
    printed = client.post(
        f"/api/v1/fulfillments/{first['id']}/actions",
        json={"action": "print_shipping_label"},
        headers=shown,
    )
    assert printed.json()["code"] == "label_printing_unavailable"

    # Another order: items reported missing, then left open, so the worker pauses it by itself
    # an hour later and records "awaiting inventory".
    second = client.post("/api/v1/work/next", headers=shown).json()["fulfillment"]
    line = second["lines"][0]["id"]
    action(client, shown, second["id"], action="report_missing_inventory", line_id=line)
    voice = client.post(
        "/api/v1/voice/text",
        json={"fulfillment_id": second["id"], "transcript": "מה נשאר", "utterance_id": "utter-01"},
        headers=shown,
    )
    assert voice.status_code == 200

    # The office: a duplicate marked (a note in Konimbo), the status names read from Konimbo,
    # and a failed write tried again.
    review = client.get("/api/v1/duplicates", headers=admin).json()[0]
    duplicate = review["orders"][-1]["id"]
    decided = client.post(
        f"/api/v1/duplicates/{review['id']}/decision",
        json={"decision": "mark_duplicate", "duplicates": [duplicate]},
        headers=admin,
    )
    assert decided.status_code == 200, decided.text
    assert client.post("/api/v1/settings/discover-statuses", headers=admin).status_code == 200
    with stores.safe.context.db.session(write=True) as session:
        job = session.scalars(
            select(Job).where(Job.kind == JobKind.KONIMBO_STATUS).order_by(Job.id)
        ).first()
        assert job is not None
        # As if it had been recorded to be sent: safe mode still never sends it.
        job.state, job.dry_run, failed = JobState.FAILED, False, job.id
    assert client.post(f"/api/v1/jobs/{failed}/retry", headers=admin).status_code == 204

    # An hour of the workers doing what they do by themselves.
    run_workers(app, setup, minutes=60)

    # Konimbo was read (the test is not vacuous), and never asked for anything else.
    assert any(request.startswith("GET /v1/orders") for request in setup.konimbo_requests)
    assert not_reads(setup) == []
    with stores.safe.context.db.session() as session:
        safe_jobs = session.scalars(select(Job)).all()
        # Every write was kept; looking for the shipment number is a read.
        writes = [job for job in safe_jobs if job.kind != JobKind.KONIMBO_FIND_SHIPMENT]
        assert writes and all(job.dry_run for job in writes)
        purposes = {job.payload.get("purpose") for job in safe_jobs}
        assert {"awaiting_pickup", "inventory", "note"} <= purposes, purposes
    # Normal mode, which shares the key, did nothing at all meanwhile.
    with stores.primary.context.db.session() as session:
        assert session.scalars(select(Job)).all() == []


def test_normal_mode_jobs_wait_while_another_mode_is_on_the_screens(setup: Setup) -> None:
    app = setup.app(konimbo_status_preparing="בהכנה במחסן")
    with TestClient(app) as client:
        stores = stores_of(app)
        assert switch(client, "konimbo")[0] == 200
        stores.primary.sync.run()
        shown = {**headers(), "X-Teva-Store": "konimbo", "X-Teva-Confirm-Store": "yes"}
        claimed = client.post("/api/v1/work/next", headers=shown)
        assert claimed.status_code == 200
        fulfillment = claimed.json()["fulfillment"]
        order = fulfillment["orders"][0]["id"]
        line = fulfillment["lines"][0]["id"]
        action(client, shown, fulfillment["id"], action="report_missing_inventory", line_id=line)
        # The person confirmed the write, but the admin switched to safe mode before it went.
        assert switch(client, "safe")[0] == 200
        assert stores.primary.context.jobs_on_hold
        assert stores.primary.worker.drain() == 0
        # An hour later, nothing has gone out: not the confirmed write, nor "awaiting
        # inventory", which the worker recorded by itself when it paused the abandoned order.
        run_workers(app, setup, minutes=60)
        assert not_reads(setup) == []
        with stores.primary.context.db.session() as session:
            waiting = session.scalars(select(Job).where(Job.state == JobState.PENDING)).all()
            assert [job.payload["purpose"] for job in waiting] == ["preparing", "inventory"]

        # Back in normal mode (the screens warn again), the waiting writes go out, in order.
        assert switch(client, "konimbo")[0] == 200
        assert not stores.primary.context.jobs_on_hold
        stores.primary.worker.drain()
        assert not_reads(setup) == [f"PUT /v1/orders/{order}"] * 2


def test_an_admin_starts_the_mock_store_over(client: TestClient, setup: Setup) -> None:
    body = {
        "demo_orders": False,
        "regular": 2,
        "self_pickup": 0,
        "urgent": 1,
        "pickup_points": 0,
        "consolidation": 0,
        "seed": 3,
    }
    url = "/api/v1/store/mock/reset"
    refused = client.post(url, json=body, headers=headers())
    assert (refused.status_code, refused.json()["code"]) == (403, "admin_required")
    assert client.post(url, json={"regular": -1}, headers=headers(ADMIN_TOKEN)).status_code == 422

    made = client.post(url, json=body, headers=headers(ADMIN_TOKEN))
    assert made.status_code == 200
    shown = made.json()
    assert (shown["orders"], shown["first"], shown["last"]) == (3, "30001", "30003")
    # The screens serve safe mode: the mock store imports once an admin chooses it.
    assert shown["sync"] is None
    assert switch(client, "mock")[0] == 200
    stores = stores_of(client.app)  # type: ignore[arg-type]
    assert stores.mock is not None
    stores.mock.sync.run()
    queue = client.get("/api/v1/queue", headers=headers()).json()
    assert sorted(id_ for item in queue["items"] for id_ in item["order_ids"]) == [
        "30001",
        "30002",
        "30003",
    ]
    # The real Konimbo was only read.
    assert all(request.startswith("GET") for request in setup.konimbo_requests)


def test_without_the_mock_store_there_is_nothing_to_reset(setup: Setup) -> None:
    with TestClient(setup.app(mock=False)) as plain:
        refused = plain.post("/api/v1/store/mock/reset", json={}, headers=headers(ADMIN_TOKEN))
    assert (refused.status_code, refused.json()["code"]) == (409, "store_unavailable")


@pytest.mark.parametrize("office_changed_history", [False, True])
def test_history_and_confirmed_undo(setup: Setup, office_changed_history: bool) -> None:
    app = setup.app(konimbo_status_preparing="בהכנה במחסן")
    with TestClient(app) as client:
        primary = stores_of(app).primary
        assert switch(client, "konimbo")[0] == 200
        primary.sync.run()
        admin = headers(ADMIN_TOKEN)
        confirmed = {**admin, "X-Teva-Confirm-Store": "yes"}
        work = client.post("/api/v1/work/next", headers=confirmed).json()["fulfillment"]
        order_id, fulfillment_id = work["orders"][0]["id"], work["id"]

        def writes() -> list[dict[str, Any]]:
            requests_before = list(setup.konimbo_requests)
            response = client.get(
                "/api/v1/history/writes",
                params={"order_id": order_id, "store": "konimbo"},
                headers=admin,
            )
            assert response.status_code == 200
            assert setup.konimbo_requests == requests_before
            return list(response.json()["entries"])

        assert client.get("/api/v1/history/writes", headers=headers()).status_code == 403
        assert client.get("/api/v1/history/packages", headers=headers()).status_code == 403
        assert writes() == []
        primary.worker.drain()
        # Even a successful Konimbo read job belongs outside the write audit.
        with primary.context.db.session(write=True) as session:
            read_job = enqueue(
                session,
                JobKind.KONIMBO_FIND_SHIPMENT,
                "history-test:find-shipment",
                {"order_id": order_id},
                order_id=order_id,
                fulfillment_id=fulfillment_id,
                now=setup.clock(),
                max_attempts=1,
            )
            read_job.state = JobState.SUCCEEDED
        [original] = writes()
        assert original["delivery"] == "confirmed"
        assert original["before_status"] == "הזמנה חדשה"
        assert original["observed_status"] == "בהכנה במחסן"
        assert original["send_attempts"] == 1 and original["first_sent_at"]
        assert original["requested_by"] == "manager"
        assert original["undo_blocked"] is None
        assert "comment" not in original and "payload" not in original

        undo_path = f"/api/v1/history/writes/{original['id']}/undo"
        body = {"store": "konimbo"}
        assert client.post(undo_path, json=body, headers=headers()).status_code == 403
        prompt = client.post(undo_path, json=body, headers=admin)
        assert prompt.status_code == 409 and prompt.json()["code"] == "store_write_unconfirmed"
        assert "הזמנה חדשה" in prompt.json()["effects"][0]["text"]
        assert writes()[0]["undo_id"] is None

        requested = client.post(undo_path, json=body, headers=confirmed)
        assert requested.status_code == 202
        assert client.post(undo_path, json=body, headers=confirmed).json() == requested.json()
        undo_id = requested.json()["job_id"]

        assert switch(client, "safe")[0] == 200
        assert (
            client.post(undo_path, json=body, headers=confirmed).json()["code"] == "store_switched"
        )
        assert primary.worker.drain() == 0
        [waiting] = writes()
        assert waiting["id"] == original["id"] and waiting["undo_id"] == undo_id
        assert waiting["undo_state"] == "pending"
        requests_before = list(setup.konimbo_requests)
        response = client.get(
            "/api/v1/history/packages",
            params={"store": "konimbo", "order_id": order_id},
            headers=admin,
        )
        assert response.status_code == 200
        [package] = response.json()["entries"]
        assert package["id"] == fulfillment_id
        detail = client.get(
            f"/api/v1/history/packages/{fulfillment_id}",
            params={"store": "konimbo"},
            headers=admin,
        ).json()
        assert [event["kind"] for event in detail["events"]["entries"]] == ["claimed"]
        assert detail["transitions"][0]["to_state"] == "packing"
        assert setup.konimbo_requests == requests_before

        if office_changed_history:
            # Even an office note that leaves the status title the same invalidates the snapshot.
            setup.konimbo.append_statuses(
                order_id,
                [
                    {
                        "status_option_title": "הערת משרד",
                        "username": "office",
                        "comment": "טיפול משרדי",
                    }
                ],
            )
        assert switch(client, "konimbo")[0] == 200
        primary.worker.drain()
        entries = writes()
        provider_order = setup.konimbo.order(order_id)
        assert provider_order is not None
        puts = setup.konimbo_requests.count(f"PUT /v1/orders/{order_id}")
        if office_changed_history:
            [original] = entries
            assert (puts, provider_order["status_option_title"]) == (1, "בהכנה במחסן")
            assert original["undo_id"] == undo_id
            assert original["undo_state"] == "failed" and original["undo_error"]
            assert (
                client.post(
                    f"/api/v1/jobs/{undo_id}/retry",
                    headers=confirmed,
                ).json()["code"]
                == "job_not_retryable"
            )
        else:
            reversal, original = entries
            assert (puts, provider_order["status_option_title"]) == (2, "הזמנה חדשה")
            assert reversal["reverts_id"] == original["id"] and original["undo_id"] == undo_id
            assert reversal["state"] == original["undo_state"] == "succeeded"
            assert reversal["delivery"] == "confirmed"
        with primary.context.db.session() as session:
            actions = session.scalars(
                select(AuditEvent.action)
                .where(AuditEvent.action.like("konimbo.undo_%"))
                .order_by(AuditEvent.id)
            ).all()
        assert list(actions) == (
            ["konimbo.undo_requested"]
            if office_changed_history
            else ["konimbo.undo_requested", "konimbo.undo_applied"]
        )


def test_safe_mode_simulation_stays_out_of_the_write_audit(setup: Setup) -> None:
    app = setup.app(konimbo_status_preparing="בהכנה במחסן")
    with TestClient(app) as client:
        safe = stores_of(app).safe
        assert safe is not None
        safe.sync.run()
        admin = headers(ADMIN_TOKEN)
        assert client.post("/api/v1/work/next", headers=admin).status_code == 200
        assert safe.worker.drain() == 1
        with safe.context.db.session() as session:
            simulated = session.scalars(select(Job)).one()
            assert simulated.dry_run and simulated.state == JobState.SUCCEEDED
        requests_before = list(setup.konimbo_requests)
        response = client.get("/api/v1/history/writes", headers=admin)
        assert response.status_code == 200
        assert response.json() == {"store": "safe", "entries": [], "next_before": None}
        assert setup.konimbo_requests == requests_before
