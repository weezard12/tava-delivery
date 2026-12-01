"""The stores the screens can serve: the three modes an admin chooses between.

In live mode the service runs up to three stores side by side:

* ``mock``: the mock Konimbo store (``teva_delivery.mock_konimbo``), invented orders, no API key.
* ``safe``: the real Konimbo through a read-only client. Writes are kept in safe mode's own
  database and never sent; nothing in it reaches Cargo or the label printer.
* ``konimbo``: normal mode, the real Konimbo with writes. A person confirms each request that
  writes to the store (``confirmation.py``). It can be chosen only when the server allows
  Konimbo writes (``TEVA_KONIMBO_WRITES``), so no button alone can make the service write.

Each store has its own database, providers, services and worker, so their orders, jobs and
settings never meet: the order numbers of the mock store and Konimbo can be the same, and a
write meant for a test order must never reach a real order with that number. Safe and normal
mode read the same Konimbo, but keep what was packed apart, so a test in safe mode is never
mistaken for real work once normal mode starts.

The screens serve one store at a time, the active one. Every worker keeps running its jobs, so
a job of another store still finishes against its own store, but only the active store imports
orders: safe and normal mode share one Konimbo token, whose request budget must not be spent
twice. The choice is kept in the primary database and survives a restart; when the chosen
store is no longer allowed (writes were turned off), the screens fall back to the safest one.
"""

import logging
import threading
from collections.abc import Callable
from typing import Literal

from ..domain.errors import ServiceError
from ..domain.identity import SYSTEM_ACTOR, Principal
from ..persistence.models import RuntimeSetting
from .container import Services
from .events import EventBus
from .records import audit
from .views import InfoView, Readiness, StoreChoice

logger = logging.getLogger("teva_delivery.stores")

ACTIVE_KEY = "active_store"

type Switchable = Literal["mock", "safe", "konimbo"]
# From the safest to the one that writes to the real store.
SAFEST_FIRST: tuple[Switchable, ...] = ("safe", "mock", "konimbo")
SWITCHABLE: tuple[Switchable, ...] = ("mock", "safe", "konimbo")


class Stores:
    def __init__(
        self,
        primary: Services,
        mock: Services | None,
        events: EventBus,
        safe: Services | None = None,
    ) -> None:
        self.primary = primary
        self.mock = mock
        self.safe = safe
        self.events = events
        self._lock = threading.Lock()
        self._active = primary
        # Stores that could not start (their database), by kind, with the reason.
        self.unavailable: dict[str, str] = {}
        for stack in self.all():
            stack.context.serving = self._serving(stack)

    def _serving(self, stack: Services) -> Callable[[], bool]:
        def serving() -> bool:
            return self.active() is stack or len(self.all()) == 1

        return serving

    def all(self) -> list[Services]:
        return [stack for stack in (self.primary, self.safe, self.mock) if stack is not None]

    def active(self) -> Services:
        with self._lock:
            return self._active

    def drop(self, stack: Services, reason: str) -> None:
        """A store that cannot start (its database is missing) is left out; the rest run."""
        kind = stack.context.store_kind
        if stack is self.safe:
            self.safe = None
        elif stack is self.mock:
            self.mock = None
        else:
            raise RuntimeError("The primary store cannot be left out.")
        self.unavailable[kind] = reason
        logger.error(
            "A store could not start and is left out",
            extra={"event": {"store": kind, "code": reason}},
        )

    def stack_for(self, store: str) -> Services | None:
        if store == "mock":
            return self.mock
        if store == "safe":
            return self.safe
        if store == "konimbo" and self.primary.context.store_kind == "konimbo":
            return self.primary
        return None

    def allowed(self, store: str) -> bool:
        """Whether the screens may serve ``store`` now."""
        stack = self.stack_for(store)
        if stack is None:
            return False
        if store == "konimbo" and (self.safe is not None or self.mock is not None):
            # Normal mode writes to the real store: only when the server allows it.
            context = stack.context
            return context.providers.store is not None and context.settings.konimbo_writes
        return True

    def switchable(self) -> bool:
        return self.safe is not None or self.mock is not None

    def load(self) -> None:
        """Serve the store an admin chose last, when it is still allowed; else the safest."""
        if not self.switchable():
            return
        with self.primary.context.db.session() as session:
            row = session.get(RuntimeSetting, ACTIVE_KEY)
            chosen = row.value.get("store") if row is not None else None
        recorded = chosen
        if not isinstance(chosen, str) or not self.allowed(chosen):
            chosen = next((store for store in SAFEST_FIRST if self.allowed(store)), None)
        if recorded is not None and chosen != recorded:
            # The chosen store is no longer allowed: normal mode after writes were turned off
            # (or, before safe mode existed, "konimbo" meaning Konimbo without writes). The
            # fallback is recorded, so turning writes on again never resumes normal mode by
            # itself: an admin chooses it again.
            logger.warning(
                "The chosen store is not allowed now; the screens serve a safer one",
                extra={"event": {"store": chosen, "was": recorded}},
            )
            if chosen is not None:
                self._record(SYSTEM_ACTOR, chosen, "store.fallback")
        target = self.stack_for(chosen) if chosen else None
        with self._lock:
            self._active = target or self.primary

    def switch(self, actor: Principal, store: Switchable) -> InfoView:
        """Make the screens serve ``store``. Open screens refetch everything at once."""
        if not actor.admin:
            raise ServiceError("admin_required")
        if not self.switchable():
            raise ServiceError("store_switch_unavailable")
        target = self.stack_for(store)
        if target is None:
            raise ServiceError("store_unavailable")
        if not self.allowed(store):
            raise ServiceError("normal_mode_locked")
        self._record(actor.id, store, "store.switched")
        with self._lock:
            self._active = target
        logger.info("The screens now serve another store", extra={"event": {"store": store}})
        self.events.publish({"type": "store", "active": store})
        return self.info()

    def _record(self, actor: str, store: str, action: str) -> None:
        context = self.primary.context
        now = context.now()
        with context.db.session(write=True) as session:
            row = session.get(RuntimeSetting, ACTIVE_KEY, with_for_update=True)
            if row is None:
                session.add(
                    RuntimeSetting(
                        key=ACTIVE_KEY, value={"store": store}, updated_at=now, updated_by=actor
                    )
                )
            else:
                row.value = {"store": store}
                row.updated_at = now
                row.updated_by = actor
            audit(session, action, actor=actor, now=now, store=store)

    def info(self) -> InfoView:
        """The active store's info, with every mode's readiness when there is a choice."""
        active = self.active()
        info = active.overview.info()
        if not self.switchable():
            return info
        konimbo = self.primary.overview.store_readiness()
        return info.model_copy(
            update={
                "konimbo": konimbo,
                "konimbo_safe": self._readiness("safe"),
                "konimbo_mock": self._readiness("mock"),
                "store_switch": True,
                "stores": [self._choice(store) for store in SWITCHABLE],
            }
        )

    def _readiness(self, store: str) -> Readiness | None:
        stack = self.stack_for(store)
        if stack is not None:
            return stack.overview.store_readiness()
        reason = self.unavailable.get(store)
        if reason is None:
            return None
        database = "TEVA_KONIMBO_SAFE_DATABASE" if store == "safe" else "TEVA_KONIMBO_MOCK_DATABASE"
        return Readiness(ready=False, missing=[database], note=reason)

    def _choice(self, store: Switchable) -> StoreChoice:
        """Whether an admin can choose ``store``, and what the server lacks if not."""
        missing: list[str] = []
        note = self.unavailable.get(store)
        if store == "mock" and self.mock is None:
            missing.append("TEVA_KONIMBO_MOCK_DATABASE" if note else "TEVA_KONIMBO_MOCK_URL")
        if store in ("safe", "konimbo"):
            settings = self.primary.context.settings
            if not settings.konimbo_configured:
                missing.append("TEVA_KONIMBO_TOKEN")
            elif store == "safe" and self.safe is None:
                missing.append("TEVA_KONIMBO_SAFE_DATABASE")
            if store == "konimbo" and not settings.konimbo_writes:
                missing.append("TEVA_KONIMBO_WRITES")
        return StoreChoice(
            store=store,
            available=self.allowed(store),
            active=self.stack_for(store) is self.active(),
            missing=missing,
            note=note,
        )
