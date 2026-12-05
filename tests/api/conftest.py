"""Fixtures of the API tests: the three modes side by side over faked stores."""

from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from teva_delivery.app import stores_of
from teva_delivery.core.clock import ManualClock
from teva_delivery.mock_konimbo.store import MockStore

from .stores import Setup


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
