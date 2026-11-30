"""The service in live mode against the mock Konimbo store, through the real Konimbo client.

The import, the claim, the status writes, their read-back and the shipment number that the
(simulated) Cargo integration writes into the order's history: what a tester sees when the
service points ``TEVA_KONIMBO_URL`` at the mock store.
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from teva_delivery.app import create_app as create_service
from teva_delivery.core.clock import ManualClock
from teva_delivery.core.config import Settings
from teva_delivery.domain.enums import Action, FulfillmentState
from teva_delivery.mock_konimbo.app import create_app
from teva_delivery.mock_konimbo.store import CARGO_USERNAME, FIRST_SHIPMENT, MockStore
from teva_delivery.persistence.database import Database
from teva_delivery.providers.demo import cargo_comment
from teva_delivery.providers.konimbo import KonimboClient
from teva_delivery.services.container import Services, build_services
from teva_delivery.services.context import Context, Providers

from ..support import DANA, act, app_transport, make_settings, pack_everything, settle, steps

TOKEN = "mock-konimbo-token"


@pytest.fixture
def mock(tmp_path: Path, clock: ManualClock) -> MockStore:
    store = MockStore(tmp_path / "konimbo-mock.json", clock=clock)
    store.reset()
    return store


def live_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "mode": "live",
        "auth_disabled": False,
        "auth_url": "http://auth.internal",
        "auth_service_key": "k" * 40,
        "postgres_host": "db",
        "postgres_database": "delivery",
        "postgres_user": "delivery",
        "postgres_password": "not-used-sqlite-instead",
        "konimbo_token": TOKEN,
        "konimbo_url": "http://teva-konimbo-mock:8000/v1/",
        "konimbo_writes": True,
    }
    values.update(overrides)
    return make_settings(tmp_path, **values)


@pytest.fixture
def live(tmp_path: Path, clock: ManualClock, mock: MockStore) -> Iterator[Services]:
    settings = live_settings(tmp_path)
    konimbo = KonimboClient(
        TOKEN,
        budget=settings.konimbo_request_budget,
        transport=app_transport(create_app(mock, TOKEN)),
        base_url=settings.konimbo_base_url,
    )
    db = Database(tmp_path / "live.sqlite3")
    db.migrate()
    services = build_services(
        Context(settings=settings, db=db, providers=Providers(store=konimbo), clock=clock)
    )
    yield services
    db.dispose()


def test_the_service_says_it_runs_on_the_mock_store(live: Services) -> None:
    info = live.overview.info()
    assert info.mode == "live"
    assert info.konimbo_mock
    assert live.context.settings.konimbo_base_url == "http://teva-konimbo-mock:8000/v1"


def test_an_order_from_the_mock_store_is_packed_and_handed_to_cargo(
    live: Services, mock: MockStore, clock: ManualClock
) -> None:
    live.sync.run()
    live.work.choose(DANA, category="urgent", batch=None)  # type: ignore[arg-type]
    view = live.work.next(DANA).fulfillment
    assert view is not None
    assert [order.id for order in view.orders] == ["20001"]
    pack_everything(live, DANA, view)
    act(live, DANA, view.id, Action.COMPLETE_ORDER)
    settle(live, clock)

    done = live.work.show(DANA, view.id)
    assert done.state is FulfillmentState.COMPLETED
    assert done.shipment is not None
    assert done.shipment.external_id == str(FIRST_SHIPMENT)
    # No Cargo key: the label cannot be fetched, so that step is skipped, not failed.
    assert steps(done) == {"shipment": "done", "label": "skipped", "store_status": "done"}

    order = mock.order("20001")
    assert order is not None
    assert order["status_option_title"] == "ממתין לאיסוף"
    written = [(entry["username"], entry["comment"]) for entry in order["statuses"][1:]]
    assert (CARGO_USERNAME, cargo_comment(FIRST_SHIPMENT)) in written
    assert all(username in {"מחסן", CARGO_USERNAME} for username, _ in written)


def test_new_mock_orders_arrive_with_the_next_import(live: Services, mock: MockStore) -> None:
    first = live.sync.run()
    assert first.outcome == "succeeded"
    assert first.counts["created"] == len(mock.summary())
    mock.add(2, status="מיוחדים דחופים", seed=5)
    second = live.sync.run()
    assert second.outcome == "succeeded"
    assert (second.counts["created"], second.counts["left"]) == (2, 0)


def test_orders_of_the_mock_store_never_meet_konimbos(
    live: Services, tmp_path: Path, clock: ManualClock
) -> None:
    assert make_settings(tmp_path).store_kind == "demo"
    assert live.context.settings.store_kind == "mock"
    assert live.sync.store_conflict() is None
    live.sync.run()

    # The same database, now pointed at Konimbo itself: nothing is read or written there.
    real = live_settings(tmp_path, konimbo_url=None)
    assert real.store_kind == "konimbo"

    def untouched(request: httpx.Request) -> httpx.Response:
        raise AssertionError("Konimbo was called")

    konimbo = KonimboClient(TOKEN, budget=10, transport=httpx.MockTransport(untouched))
    db = live.context.db
    switched = build_services(
        Context(settings=real, db=db, providers=Providers(store=konimbo), clock=clock)
    )
    assert switched.sync.store_conflict() == "mock"
    run = switched.sync.run()
    assert (run.outcome, run.error) == ("failed", "store_changed")
    service = create_service(
        real, providers=Providers(), database=db, clock=clock, start_worker=False
    )
    with pytest.raises(RuntimeError, match="another store"), TestClient(service):
        pass

    # Back on the mock store, the same database carries on.
    assert live.sync.run().outcome == "succeeded"
