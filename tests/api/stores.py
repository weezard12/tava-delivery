"""The service as production runs it, with its three modes, for the tests of the API."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from teva_delivery.app import create_app, stores_of
from teva_delivery.core.clock import ManualClock
from teva_delivery.mock_konimbo.app import create_app as create_mock_app
from teva_delivery.mock_konimbo.store import MockStore
from teva_delivery.persistence.database import Database
from teva_delivery.providers.konimbo import KonimboClient
from teva_delivery.providers.mock_admin import MockStoreAdmin
from teva_delivery.services.context import Providers

from ..support import (
    ADMIN_TOKEN,
    MOCK_TOKEN,
    app_transport,
    auth_service,
    headers,
    live_settings,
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


def info(client: TestClient) -> dict[str, Any]:
    response = client.get("/api/v1/info", headers=headers())
    assert response.status_code == 200
    body: dict[str, Any] = response.json()
    return body


def switch(
    client: TestClient,
    store: str,
    token: str = ADMIN_TOKEN,
    *,
    trial: list[str] | None = None,
) -> tuple[int, Any]:
    """The answer's status and body. ``trial``: normal mode for these orders only."""
    body: dict[str, Any] = {"store": store}
    if trial is not None:
        body["trial_orders"] = trial
    response = client.put("/api/v1/store", json=body, headers=headers(token))
    return response.status_code, response.json()


def choices(shown: dict[str, Any]) -> dict[str, tuple[bool, list[str]]]:
    return {item["store"]: (item["available"], item["missing"]) for item in shown["stores"]}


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
