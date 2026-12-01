"""The shared pieces every service uses: settings, the database, the clock and the providers."""

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime

from ..core.clock import Clock, utc_now
from ..core.config import Settings, StoreKind
from ..domain.ports import (
    Carrier,
    Interpreter,
    LabelPrinter,
    MockStoreReset,
    OrderStore,
    Transcriber,
)
from ..persistence.database import Database
from .events import EventBus
from .warehouse_config import RuntimeConfig, WarehouseConfig


@dataclass(slots=True)
class Providers:
    store: OrderStore | None = None
    carrier: Carrier | None = None
    printer: LabelPrinter | None = None
    transcriber: Transcriber | None = None
    interpreter: Interpreter | None = None
    # The mock store only: its own reset, which Konimbo has no counterpart for.
    mock_reset: MockStoreReset | None = None


@dataclass(slots=True)
class Context:
    settings: Settings
    db: Database
    providers: Providers
    events: EventBus = field(default_factory=EventBus)
    clock: Clock = utc_now
    # The store whose orders this context's database holds; by default the mode's own store.
    store: StoreKind | None = None
    # Whether the screens serve this store now. Set by ``Stores``; the import of a store the
    # screens do not serve waits, so safe and normal mode never spend one token's budget twice.
    serving: Callable[[], bool] = lambda: True
    # Whether this is normal mode next to the other modes, which an admin chooses on the
    # settings screen: its writes then reach Konimbo without TEVA_KONIMBO_WRITES. Set by
    # ``Stores``.
    normal_mode: Callable[[], bool] = lambda: False
    runtime: RuntimeConfig = field(init=False)

    def __post_init__(self) -> None:
        self.runtime = RuntimeConfig(self.settings, self.db)
        if self.store is None:
            self.store = "demo" if self.settings.mode == "demo" else "konimbo"

    @property
    def store_kind(self) -> StoreKind:
        return self.store or ("demo" if self.settings.mode == "demo" else "konimbo")

    def now(self) -> datetime:
        return self.clock()

    def config(self) -> WarehouseConfig:
        """The warehouse settings in force: environment defaults with the admin's changes."""
        return self.runtime.current()

    @property
    def demo(self) -> bool:
        return self.settings.mode == "demo"

    @property
    def read_only(self) -> bool:
        """Safe mode: the real Konimbo, which this context must never write to."""
        return self.store_kind == "safe"

    @property
    def store_dry_run(self) -> bool:
        """Konimbo writes are recorded but not sent: always in safe mode. Normal mode sends
        them when an admin chose it among the modes; alone (no safe mode or mock store to
        choose instead) only with TEVA_KONIMBO_WRITES. The demo and mock stores always take
        them."""
        if self.read_only:
            return True
        if self.store_kind != "konimbo":
            return False
        return not (self.settings.konimbo_writes or self.normal_mode())

    @property
    def jobs_on_hold(self) -> bool:
        """Normal mode while the screens serve another mode: its jobs (every one of them
        reaches Konimbo or Cargo) wait until an admin chooses normal mode again, so nothing
        reaches the real store while safe mode or the mock store is on the screens."""
        return self.store_kind == "konimbo" and not self.serving()

    @property
    def confirms_store_writes(self) -> bool:
        """Normal mode: a person's request that would write to Konimbo or Cargo is refused
        until it is sent again confirmed (``services/confirmation.py``)."""
        return self.store_kind == "konimbo" and not self.demo

    @property
    def can_create_shipments(self) -> bool:
        """Whether this service may create Cargo shipments itself (the ``cargo`` source)."""
        return (
            self.config().shipment_source == "cargo"
            and self.providers.carrier is not None
            and (self.demo or self.settings.cargo_writes)
        )

    @property
    def can_print_labels(self) -> bool:
        """Cargo labels need Cargo (for the label link) and teva-printer."""
        return (
            self.providers.carrier is not None
            and self.providers.printer is not None
            and bool(self.config().label_printer_id)
        )
