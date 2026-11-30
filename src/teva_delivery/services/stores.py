"""The stores the screens can serve: Konimbo (or the demo store) and the mock Konimbo store.

In live mode the service can run the mock store (``teva_delivery.mock_konimbo``) next to
Konimbo. Each store has its own database, providers, services and worker, so their orders,
jobs and settings never meet: the order numbers of the two can be the same, and a status write
for an invented order must never reach the real order with that number. The mock store never
reaches Cargo or the label printer (``build_mock_providers``).

The screens serve one store at a time, the active one, which an admin switches on the settings
screen. Both workers keep running, so a job of the other store still finishes against its own
store. The choice is kept in the primary database and survives a restart.
"""

import logging
import threading
from typing import Literal

from ..domain.errors import ServiceError
from ..domain.identity import Principal
from ..persistence.models import RuntimeSetting
from .container import Services
from .events import EventBus
from .records import audit
from .views import InfoView

logger = logging.getLogger("teva_delivery.stores")

ACTIVE_KEY = "active_store"

type Switchable = Literal["konimbo", "mock"]


class Stores:
    def __init__(self, primary: Services, mock: Services | None, events: EventBus) -> None:
        self.primary = primary
        self.mock = mock
        self.events = events
        self._lock = threading.Lock()
        self._active = primary

    def all(self) -> list[Services]:
        return [self.primary] if self.mock is None else [self.primary, self.mock]

    def active(self) -> Services:
        with self._lock:
            return self._active

    def load(self) -> None:
        """Serve the store an admin chose last.

        With no choice recorded, Konimbo when its token is set, otherwise the mock store.
        """
        if self.mock is None:
            return
        with self.primary.context.db.session() as session:
            row = session.get(RuntimeSetting, ACTIVE_KEY)
            chosen = row.value.get("store") if row is not None else None
        if chosen not in ("konimbo", "mock"):
            chosen = "konimbo" if self.primary.context.providers.store is not None else "mock"
        with self._lock:
            self._active = self.mock if chosen == "mock" else self.primary

    def switch(self, actor: Principal, store: Switchable) -> InfoView:
        """Make the screens serve ``store``. Open screens refetch everything at once."""
        if not actor.admin:
            raise ServiceError("admin_required")
        if self.mock is None:
            raise ServiceError("store_switch_unavailable")
        target = self.mock if store == "mock" else self.primary
        context = self.primary.context
        now = context.now()
        with context.db.session(write=True) as session:
            row = session.get(RuntimeSetting, ACTIVE_KEY, with_for_update=True)
            if row is None:
                session.add(
                    RuntimeSetting(
                        key=ACTIVE_KEY, value={"store": store}, updated_at=now, updated_by=actor.id
                    )
                )
            else:
                row.value = {"store": store}
                row.updated_at = now
                row.updated_by = actor.id
            audit(session, "store.switched", actor=actor.id, now=now, store=store)
        with self._lock:
            self._active = target
        logger.info("The screens now serve another store", extra={"event": {"store": store}})
        self.events.publish({"type": "store", "active": store})
        return self.info()

    def info(self) -> InfoView:
        """The active store's info, with both stores' readiness when the mock runs too."""
        info = self.active().overview.info()
        if self.mock is None:
            return info
        return info.model_copy(
            update={
                "konimbo": self.primary.overview.store_readiness(),
                "konimbo_mock": self.mock.overview.store_readiness(),
                "store_switch": True,
            }
        )
