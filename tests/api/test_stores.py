"""The three modes side by side (mock store, safe mode, normal mode) and the admin's switch."""

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from teva_delivery.app import create_app, services_of, stores_of
from teva_delivery.core.clock import ManualClock
from teva_delivery.mock_konimbo.app import create_app as create_mock_app
from teva_delivery.mock_konimbo.store import MockStore
from teva_delivery.persistence.database import Database
from teva_delivery.persistence.models import AuditEvent
from teva_delivery.providers.konimbo import KonimboClient
from teva_delivery.services.context import Providers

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
            mock_providers=Providers(store=self.client(self.mock, MOCK_TOKEN)),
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
    # Safe mode never writes; normal mode is locked until the server allows writes.
    assert shown["konimbo_safe"] == {"ready": True, "missing": [], "writes": False, "note": None}
    assert shown["konimbo"]["writes"] is False
    assert shown["konimbo_mock"] == {"ready": True, "missing": [], "writes": True, "note": None}
    assert choices(shown) == {
        "mock": (True, []),
        "safe": (True, []),
        "konimbo": (False, ["TEVA_KONIMBO_WRITES"]),
    }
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

    # Normal mode stays locked: the server does not allow writes to Konimbo.
    status, locked = switch(client, "konimbo")
    assert (status, locked["code"]) == (409, "normal_mode_locked")
    assert info(client)["store"] == "mock"

    assert switch(client, "safe")[1]["store"] == "safe"
    assert services_of(client.app) is stores.safe  # type: ignore[arg-type]
    with stores.primary.context.db.session() as session:
        audited = session.query(AuditEvent).filter_by(action="store.switched").all()
    assert [(event.actor, event.details) for event in audited] == [
        ("manager", {"store": "mock"}),
        ("manager", {"store": "safe"}),
    ]


def test_normal_mode_needs_writes_allowed_on_the_server(setup: Setup) -> None:
    with TestClient(setup.app(writes=True)) as client:
        # Never chosen by itself: the screens start in safe mode.
        assert info(client)["store"] == "safe"
        assert choices(info(client))["konimbo"] == (True, [])
        status, switched = switch(client, "konimbo")
        assert (status, switched["store"]) == (200, "konimbo")
        shown = info(client)
        assert shown["confirm_store_writes"] is True
        assert shown["konimbo"]["writes"] is True
        assert shown["cargo"]["note"] is None
    # Writes turned off on the server: the next start leaves normal mode for safe mode.
    with TestClient(setup.app(writes=False)) as client:
        assert info(client)["store"] == "safe"
    # Allowing writes again does not resume normal mode: an admin chooses it again.
    with TestClient(setup.app(writes=True)) as client:
        assert info(client)["store"] == "safe"
    with setup.databases[0].session() as session:
        fallback = session.query(AuditEvent).filter_by(action="store.fallback").one()
    assert (fallback.actor, fallback.details) == ("system", {"store": "safe"})


def test_in_normal_mode_a_write_waits_for_the_person_to_confirm_it(setup: Setup) -> None:
    app = setup.app(writes=True, konimbo_status_preparing="בהכנה במחסן")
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
            "konimbo": (False, ["TEVA_KONIMBO_TOKEN", "TEVA_KONIMBO_WRITES"]),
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
