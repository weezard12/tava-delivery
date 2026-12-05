"""Shared fixtures: settings, a manual clock and the service container over a temporary database."""

import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from teva_delivery.core.clock import ManualClock
from teva_delivery.services.container import Services

from .live import LiveStores
from .support import START, build, make_settings


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    """The service reads TEVA_* variables; a developer's own must not leak into tests.

    TEVA_TEST_* variables configure the tests themselves (the PostgreSQL URL) and stay.
    """
    for name in list(os.environ):
        if name.startswith("TEVA_") and not name.startswith("TEVA_TEST_"):
            monkeypatch.delenv(name)


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(START)


@pytest.fixture
def services(tmp_path: Path, clock: ManualClock) -> Iterator[Services]:
    """The demo store, Cargo and printer, as demo mode runs them."""
    built = build(make_settings(tmp_path), clock)
    yield built
    built.context.db.dispose()


@pytest.fixture
def live(tmp_path: Path, clock: ManualClock) -> Iterator[LiveStores]:
    """Live-mode stores over Konimbo faked in memory: ``live()`` is normal mode with writes."""
    stores = LiveStores(tmp_path, clock)
    yield stores
    stores.close()
