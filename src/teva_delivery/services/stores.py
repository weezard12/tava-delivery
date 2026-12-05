"""The stores the screens can serve: the three modes an admin chooses between.

In live mode the service runs up to three stores side by side:

* ``mock``: the mock Konimbo store (``teva_delivery.mock_konimbo``), invented orders, no API key.
* ``safe``: the real Konimbo through a read-only client. Writes are kept in safe mode's own
  database and never sent; nothing in it reaches Cargo or the label printer.
* ``konimbo``: normal mode, the real Konimbo with writes. An admin chooses it on the settings
  screen; it is never chosen by itself while another mode runs, every screen warns while it is
  on, and a person confirms each request that writes to the store (``confirmation.py``).

Each store has its own database, providers, services and worker, so their orders, jobs and
settings never meet: the order numbers of the mock store and Konimbo can be the same, and a
write meant for a test order must never reach a real order with that number. Safe and normal
mode read the same Konimbo, but keep what was packed apart, so a test in safe mode is never
mistaken for real work once normal mode starts.

The screens serve one store at a time, the active one. Only the active store imports orders:
safe and normal mode share one Konimbo token, whose request budget must not be spent twice.
The mock store and safe mode keep running their jobs (they never reach the real store), but
normal mode's jobs wait while another mode is on the screens (``Context.jobs_on_hold``), so
nothing reaches Konimbo or Cargo until an admin chooses normal mode again.

The choice is kept in the primary database and survives a restart. With no choice, or one
that cannot be honoured (that mode is gone, or the choice was made before safe mode existed),
the screens serve the safest mode: safe mode, then the mock store.

Normal mode can be chosen as a trial: for a few named orders, one package, while every other
order stays locked and untouched (``services/trial.py``). A trial is recorded under a name of
its own (``trial``), so a version of the service that knows no trials falls back to the safest
mode instead of opening normal mode for every order.
"""

import logging
import threading
from collections.abc import Callable
from typing import Any, Literal

from ..domain.errors import ServiceError
from ..domain.identity import SYSTEM_ACTOR, Principal
from ..domain.mock_orders import MockOrderOptions
from ..persistence.models import RuntimeSetting
from . import trial
from .container import Services
from .events import EventBus
from .mock_reset import reset_mock
from .records import audit
from .views import InfoView, MockResetView, Readiness, StoreChoice

logger = logging.getLogger("teva_delivery.stores")

ACTIVE_KEY = "active_store"
# How a trial of normal mode is recorded as the chosen store.
TRIAL = "trial"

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
        # Normal mode on trial: the only orders it works on. None: no trial.
        self._trial: frozenset[str] | None = None
        # Stores that could not start (their database), by kind, with the reason.
        self.unavailable: dict[str, str] = {}
        for stack in self.all():
            stack.context.serving = self._serving(stack)
        # Normal mode writes when it is one of the modes an admin chooses between; alone it
        # keeps TEVA_KONIMBO_WRITES (off: every write is recorded as test mode).
        if primary.context.store_kind == "konimbo":
            primary.context.normal_mode = self.switchable
            primary.context.trial = self.trial_orders

    def _serving(self, stack: Services) -> Callable[[], bool]:
        def serving() -> bool:
            return self.active() is stack or len(self.all()) == 1

        return serving

    def all(self) -> list[Services]:
        return [stack for stack in (self.primary, self.safe, self.mock) if stack is not None]

    def active(self) -> Services:
        with self._lock:
            return self._active

    def trial_orders(self) -> frozenset[str] | None:
        """The orders normal mode is on trial for; ``None`` when it is not on trial."""
        with self._lock:
            return self._trial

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
        """Whether the screens may serve ``store`` now: normal mode needs the Konimbo token."""
        stack = self.stack_for(store)
        if stack is None:
            return False
        if store == "konimbo" and (self.safe is not None or self.mock is not None):
            return stack.context.providers.store is not None
        return True

    def switchable(self) -> bool:
        return self.safe is not None or self.mock is not None

    def load(self) -> None:
        """Serve the mode an admin chose last, when it can still be honoured; else the safest."""
        if not self.switchable():
            return
        with self.primary.context.db.session() as session:
            row = session.get(RuntimeSetting, ACTIVE_KEY)
            value = dict(row.value) if row is not None else {}
        recorded = value.get("store")
        on_trial = self._recorded_trial(value)
        # A trial is normal mode; one whose orders cannot be read is not honoured at all,
        # rather than opened for every order.
        wanted = "konimbo" if recorded == TRIAL and on_trial else recorded
        chosen = wanted if self._honoured(value) else None
        if not isinstance(chosen, str) or not self.allowed(chosen):
            chosen = next((store for store in SAFEST_FIRST if self.allowed(store)), None)
        if chosen != wanted:
            on_trial = None
        if recorded is not None and (chosen != wanted or "safe" not in value):
            # The choice is not honoured: its mode is gone, or it was made before safe mode
            # existed (when "konimbo" meant Konimbo without writes, and before safe mode was
            # there to choose). The fallback is recorded, so normal mode is never resumed by
            # itself: an admin chooses it again.
            if chosen != wanted:
                logger.warning(
                    "The chosen mode cannot be honoured; the screens serve a safer one",
                    extra={"event": {"store": chosen, "was": recorded}},
                )
            if chosen is not None:
                self._record(SYSTEM_ACTOR, chosen, "store.fallback", on_trial)
        target = self.stack_for(chosen) if chosen else None
        with self._lock:
            self._active = target or self.primary
            self._trial = on_trial if target is self.primary and chosen == "konimbo" else None

    def _recorded_trial(self, value: dict[str, object]) -> frozenset[str] | None:
        """The orders of a recorded trial; ``None`` when the choice is not a (readable) trial."""
        if value.get("store") != TRIAL:
            return None
        orders = value.get("orders")
        if not isinstance(orders, list) or not all(isinstance(order, str) for order in orders):
            return None
        try:
            return trial.parse(orders)
        except ServiceError:
            return None

    def _honoured(self, value: dict[str, object]) -> bool:
        """A choice is honoured when it was made among the modes that run now.

        One recorded before safe mode existed (no "safe" entry) is not: its "konimbo" meant
        Konimbo without writes, and the mock store was chosen when safe mode was not there to
        choose. Nor is one recorded without safe mode once safe mode runs: it starts in safe
        mode, the default, until an admin chooses again.
        """
        if "safe" not in value:
            return False
        return not (self.safe is not None and value["safe"] is False)

    def switch(
        self, actor: Principal, store: Switchable, *, trial_orders: list[str] | None = None
    ) -> InfoView:
        """Make the screens serve ``store``. Open screens refetch everything at once.

        With ``trial_orders`` normal mode is opened for those orders only; without, for every
        order (which also ends a trial).
        """
        if not actor.admin:
            raise ServiceError("admin_required")
        if not self.switchable():
            raise ServiceError("store_switch_unavailable")
        on_trial: frozenset[str] | None = None
        if trial_orders is not None:
            if store != "konimbo":
                raise ServiceError("trial_needs_normal_mode")
            on_trial = trial.parse(trial_orders)
        target = self.stack_for(store)
        if target is None or not self.allowed(store):
            raise ServiceError("store_unavailable")
        self._record(actor.id, store, "store.switched", on_trial)
        with self._lock:
            self._active = target
            self._trial = on_trial
        logger.info(
            "The screens now serve another store",
            extra={"event": {"store": store, "trial_orders": len(on_trial or ())}},
        )
        self.events.publish({"type": "store", "active": store})
        return self.info()

    def reset_mock(self, actor: Principal, options: MockOrderOptions) -> MockResetView:
        """Start the mock store over with new orders (admins); every screen refetches."""
        if not actor.admin:
            raise ServiceError("admin_required")
        if self.mock is None:
            raise ServiceError("store_unavailable")
        result = reset_mock(self.mock, actor, options)
        self.events.publish({"type": "store", "active": self.active().context.store_kind})
        return result

    def _record(
        self, actor: str, store: str, action: str, on_trial: frozenset[str] | None = None
    ) -> None:
        context = self.primary.context
        now = context.now()
        # Whether safe mode was there to choose: a choice made without it gives way to safe
        # mode once it runs (``_honoured``).
        value: dict[str, object] = {"store": store, "safe": self.safe is not None}
        if on_trial is not None:
            value = {**value, "store": TRIAL, "orders": sorted(on_trial)}
        with context.db.session(write=True) as session:
            row = session.get(RuntimeSetting, ACTIVE_KEY, with_for_update=True)
            if row is None:
                session.add(
                    RuntimeSetting(key=ACTIVE_KEY, value=value, updated_at=now, updated_by=actor)
                )
            else:
                row.value = value
                row.updated_at = now
                row.updated_by = actor
            details: dict[str, Any] = {"store": store}
            if on_trial is not None:
                details["trial_orders"] = sorted(on_trial)
            audit(session, action, actor=actor, now=now, **details)

    def info(self) -> InfoView:
        """The active store's info, with every mode's readiness when there is a choice."""
        active = self.active()
        info = active.overview.info()
        if not self.switchable():
            return info
        konimbo = self.primary.overview.store_readiness()
        on_trial = self.trial_orders() if active is self.primary else None
        return info.model_copy(
            update={
                "konimbo": konimbo,
                "konimbo_safe": self._readiness("safe"),
                "konimbo_mock": self._readiness("mock"),
                "store_switch": True,
                "stores": [self._choice(store) for store in SWITCHABLE],
                "trial": self.primary.overview.trial(on_trial) if on_trial is not None else None,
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
        return StoreChoice(
            store=store,
            available=self.allowed(store),
            active=self.stack_for(store) is self.active(),
            missing=missing,
            note=note,
            waiting_writes=self.primary.overview.waiting_writes()
            if store == "konimbo" and self.allowed(store)
            else 0,
        )
