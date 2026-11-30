"""Konimbo and the mock Konimbo store side by side, and the admin's switch between them."""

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

    def database(self, name: str) -> Database:
        db = Database(self.tmp_path / name)
        self.databases.append(db)
        return db

    def client(self, store: MockStore, token: str) -> KonimboClient:
        return KonimboClient(
            token, budget=100, transport=app_transport(create_mock_app(store, token))
        )

    def app(self, *, konimbo: bool = True) -> FastAPI:
        """The service as production runs it, with SQLite and both stores faked."""
        settings = live_settings(self.tmp_path, konimbo_token=KONIMBO_TOKEN if konimbo else "")
        store = self.client(self.konimbo, KONIMBO_TOKEN) if konimbo else None
        return create_app(
            settings,
            providers=Providers(store=store),
            database=self.database("konimbo.sqlite3"),
            mock_providers=Providers(store=self.client(self.mock, MOCK_TOKEN)),
            mock_database=self.database("mock.sqlite3"),
            clock=self.clock,
            auth_transport=httpx.MockTransport(auth_service),
            start_worker=False,
        )


@pytest.fixture
def setup(tmp_path: Path, clock: ManualClock) -> Iterator[Setup]:
    # Konimbo has no orders to pack; the mock store has its invented ones.
    mock = MockStore(tmp_path / "konimbo-mock.json", clock=clock)
    mock.reset()
    built = Setup(tmp_path, clock, MockStore(tmp_path / "konimbo.json", clock=clock), mock)
    yield built
    for db in built.databases:
        db.dispose()


@pytest.fixture
def client(setup: Setup) -> Iterator[TestClient]:
    app = setup.app()
    with TestClient(app) as test_client:
        for services in stores_of(app).all():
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


def test_settings_show_konimbo_and_the_mock_store_apart(client: TestClient) -> None:
    shown = info(client)
    assert (shown["mode"], shown["store"], shown["store_switch"]) == ("live", "konimbo", True)
    # Konimbo is in test mode (writes off); the mock store always takes writes.
    assert shown["konimbo"] == {"ready": True, "missing": [], "writes": False, "note": None}
    assert shown["konimbo_mock"] == {"ready": True, "missing": [], "writes": True, "note": None}
    assert shown["cargo"]["note"] is None
    assert client.get("/healthz").json() == {"status": "ok"}


def test_an_admin_switches_every_screen_to_the_mock_store(client: TestClient) -> None:
    assert client.post("/api/v1/work/next", headers=headers()).json()["code"] == "no_next_order"

    status, refused = switch(client, "mock", token=USER_TOKEN)
    assert (status, refused["code"]) == (403, "admin_required")
    assert switch(client, "real")[0] == 422

    status, switched = switch(client, "mock")
    assert (status, switched["store"]) == (200, "mock")
    shown = info(client)
    assert shown["store"] == "mock"
    # The mock store never reaches Cargo or the label printer.
    assert shown["cargo"]["note"] == shown["printer"]["note"] == "mock_store"
    stores = stores_of(client.app)  # type: ignore[arg-type]
    assert services_of(client.app) is stores.mock  # type: ignore[arg-type]
    work = client.post("/api/v1/work/next", headers=headers()).json()
    assert work["fulfillment"]["orders"][0]["id"].startswith("200")

    # A screen that still shows Konimbo is refused, not served the mock store's orders.
    stale = client.post("/api/v1/work/next", headers={**headers(), "X-Teva-Store": "konimbo"})
    assert (stale.status_code, stale.json()["code"]) == (409, "store_switched")
    fresh = client.get("/api/v1/sync", headers={**headers(), "X-Teva-Store": "mock"})
    assert fresh.status_code == 200

    assert switch(client, "konimbo")[1]["store"] == "konimbo"
    assert services_of(client.app) is stores.primary  # type: ignore[arg-type]
    with stores.primary.context.db.session() as session:
        audited = session.query(AuditEvent).filter_by(action="store.switched").all()
    assert [(event.actor, event.details) for event in audited] == [
        ("manager", {"store": "mock"}),
        ("manager", {"store": "konimbo"}),
    ]


def test_the_choice_survives_a_restart(setup: Setup) -> None:
    with TestClient(setup.app()) as client:
        assert switch(client, "mock")[0] == 200
    with TestClient(setup.app()) as client:
        assert info(client)["store"] == "mock"


def test_without_a_konimbo_token_the_screens_start_on_the_mock_store(setup: Setup) -> None:
    with TestClient(setup.app(konimbo=False)) as client:
        shown = info(client)
        assert shown["store"] == "mock"
        assert shown["konimbo"]["ready"] is False
        assert shown["konimbo"]["missing"] == ["TEVA_KONIMBO_TOKEN"]
        assert shown["konimbo_mock"]["ready"] is True


def test_screens_hear_only_the_store_they_serve(client: TestClient) -> None:
    stores = stores_of(client.app)  # type: ignore[arg-type]
    assert stores.mock is not None
    with client.websocket_connect("/api/v1/events", headers=headers()) as socket:
        assert socket.receive_json() == {"type": "hello"}
        stores.mock.context.events.queue_changed()
        stores.primary.context.events.queue_changed()
        assert socket.receive_json() == {"type": "queue", "store": "konimbo"}
        assert switch(client, "mock")[0] == 200
        assert socket.receive_json() == {"type": "store", "active": "mock"}
        stores.primary.context.events.queue_changed()
        stores.mock.context.events.queue_changed()
        assert socket.receive_json() == {"type": "queue", "store": "mock"}


def test_without_the_mock_store_there_is_nothing_to_switch(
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
        status, refused = switch(client, "mock")
        assert (status, refused["code"]) == (409, "store_switch_unavailable")
