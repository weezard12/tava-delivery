"""Helpers the tests share: settings, the container, and walking an order through packing."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from teva_delivery.core.clock import ManualClock
from teva_delivery.core.config import Settings
from teva_delivery.domain.enums import Action
from teva_delivery.domain.identity import Principal
from teva_delivery.domain.ports import PrintCredentials
from teva_delivery.persistence.database import Database
from teva_delivery.providers.factory import build_providers
from teva_delivery.services.container import Services, build_services
from teva_delivery.services.context import Context, Providers
from teva_delivery.services.packing import ActionInput
from teva_delivery.services.views import ActionResult, FulfillmentView

START = datetime(2026, 11, 26, 8, 0, tzinfo=UTC)
DANA = Principal("dana")
YOSSI = Principal("yossi")
ADMIN = Principal("manager", "admin")
NO_CREDENTIALS = PrintCredentials()

# The workspace auth service, faked: two sessions, an admin's and an employee's.
ADMIN_TOKEN = "a" * 32
USER_TOKEN = "u" * 32
COOKIE = "__Host-teva_session"
ORIGIN = "https://teva.example"


def auth_service(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    accounts = {ADMIN_TOKEN: ("manager", "admin"), USER_TOKEN: ("dana", "user")}
    if body["token"] not in accounts:
        return httpx.Response(401)
    if body["method"] != "GET" and body["csrf_token"] != "csrf":
        return httpx.Response(403)
    account, role = accounts[body["token"]]
    return httpx.Response(200, json={"id": account, "role": role})


def headers(token: str = USER_TOKEN) -> dict[str, str]:
    """A signed-in request's cookie and CSRF headers."""
    return {"Cookie": f"{COOKIE}={token}", "Origin": ORIGIN, "X-CSRF-Token": "csrf"}


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "mode": "demo",
        "auth_disabled": True,
        "data_dir": tmp_path,
        "worker_enabled": False,
        "log_level": "WARNING",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]  # pydantic-settings option


MOCK_TOKEN = "mock-konimbo-token"
MOCK_URL = "http://teva-konimbo-mock:8000/v1/"


def live_settings(tmp_path: Path, **overrides: Any) -> Settings:
    """Live mode with the mock Konimbo store next to Konimbo. Tests give it SQLite databases."""
    values: dict[str, Any] = {
        "mode": "live",
        "auth_disabled": False,
        "auth_url": "http://auth.internal",
        "auth_service_key": "k" * 40,
        "postgres_host": "db",
        "postgres_database": "delivery",
        "postgres_user": "delivery",
        "postgres_password": "not-used-sqlite-instead",
        "konimbo_mock_url": MOCK_URL,
        "konimbo_mock_token": MOCK_TOKEN,
    }
    values.update(overrides)
    return make_settings(tmp_path, **values)


def build(settings: Settings, clock: ManualClock, providers: Providers | None = None) -> Services:
    db = Database(settings.database_url)
    db.migrate()
    context = Context(settings=settings, db=db, providers=Providers(), clock=clock)
    context.providers = providers or build_providers(settings, clock, context.config)
    return build_services(context)


def act(
    services: Services, actor: Principal, fulfillment_id: int, action: Action, **fields: Any
) -> ActionResult:
    return services.work.act(
        actor, fulfillment_id, ActionInput(action=action, **fields), credentials=NO_CREDENTIALS
    )


def pack_everything(services: Services, actor: Principal, view: FulfillmentView) -> None:
    """Confirm every product and packing note of an opened order."""
    for line in view.lines:
        if line.remaining and not line.removed:
            act(services, actor, view.id, Action.CONFIRM_PRODUCT, line_id=line.id, everything=True)
    for note in view.notes:
        if note.requires_confirmation and not note.confirmed:
            act(services, actor, view.id, Action.CONFIRM_ORDER_NOTE, note_id=note.id)


def settle(services: Services, clock: ManualClock, *, rounds: int = 8, step: float = 30) -> None:
    """Let the worker run its jobs, moving the clock past their delays."""
    for _ in range(rounds):
        clock.advance(step)
        services.worker.drain()


def steps(view: FulfillmentView) -> dict[str, str]:
    return {step.key: step.state for step in view.steps}


def app_transport(app: FastAPI) -> httpx.MockTransport:
    """Send a client's requests to an app in this process, as they would go over the network."""
    inner = TestClient(app, base_url="http://konimbo.test")

    def forward(request: httpx.Request) -> httpx.Response:
        answer = inner.request(
            request.method, str(request.url), content=request.content, headers=request.headers
        )
        return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)

    return httpx.MockTransport(forward)
