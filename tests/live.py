"""A live-mode store of one kind over Konimbo faked in memory, for the tests of the modes."""

from pathlib import Path
from typing import Any

from sqlalchemy import select

from teva_delivery.core.clock import ManualClock
from teva_delivery.core.config import StoreKind
from teva_delivery.domain.enums import Action
from teva_delivery.persistence.database import Database
from teva_delivery.persistence.models import Job
from teva_delivery.providers.demo import DemoCarrier, DemoPrinter
from teva_delivery.services.container import Services, build_services
from teva_delivery.services.context import Context, Providers
from teva_delivery.services.views import FulfillmentView
from teva_delivery.services.warehouse_config import DEMO_PRINTER_ID

from .fakes import FlakyStore
from .support import DANA, act, live_settings, pack_everything, settle

PREPARING = "בהכנה במחסן"
TRANSMIT = "נשלח ל-Cargo"
PICKUP = "ממתין לאיסוף"
CANCELLED = "מבוטל"


class LiveStores:
    """Builds live-mode stores (normal mode by default, with writes) and closes them."""

    def __init__(self, tmp_path: Path, clock: ManualClock) -> None:
        self.tmp_path = tmp_path
        self.clock = clock
        self.databases: list[Database] = []

    def __call__(
        self,
        store: StoreKind = "konimbo",
        *,
        writes: bool = True,
        labels: bool = False,
        **overrides: Any,
    ) -> Services:
        values: dict[str, Any] = {
            "konimbo_token": "konimbo-token",
            "konimbo_writes": writes,
            "konimbo_status_preparing": PREPARING,
        }
        if labels:
            values |= {
                "cargo_token": "cargo-token",
                "printer_url": "http://teva-printer:8000",
                "label_printer_id": DEMO_PRINTER_ID,
                "konimbo_status_transmit": TRANSMIT,
            }
        values.update(overrides)
        settings = live_settings(self.tmp_path, **values)
        db = Database(self.tmp_path / f"{store}-{len(self.databases)}.sqlite3")
        db.migrate()
        self.databases.append(db)
        context = Context(
            settings=settings, db=db, providers=Providers(), clock=self.clock, store=store
        )
        context.providers.store = FlakyStore(self.clock, context.config)
        if labels:
            context.providers.carrier = DemoCarrier()
            context.providers.printer = DemoPrinter()
        services = build_services(context)
        services.sync.run()
        return services

    def close(self) -> None:
        for db in self.databases:
            db.dispose()


def konimbo(services: Services) -> FlakyStore:
    found = services.context.providers.store
    assert isinstance(found, FlakyStore)
    return found


def jobs(services: Services) -> list[Job]:
    with services.context.db.session() as session:
        return list(session.scalars(select(Job).order_by(Job.id)))


def job_with(services: Services, purpose: str) -> Job:
    """The latest job of a purpose (preparing, transmit, awaiting_pickup, inventory, ...)."""
    found = [job for job in jobs(services) if job.payload.get("purpose") == purpose]
    assert found, purpose
    return found[-1]


def opened(services: Services) -> FulfillmentView:
    view = services.work.next(DANA).fulfillment
    assert view is not None
    return view


def packed(services: Services) -> FulfillmentView:
    """Open the next order, confirm everything in it and complete it; the worker has not run."""
    view = opened(services)
    pack_everything(services, DANA, view)
    act(services, DANA, view.id, Action.COMPLETE_ORDER)
    return view


def finish(services: Services, clock: ManualClock) -> FulfillmentView:
    view = packed(services)
    settle(services, clock)
    return services.work.show(DANA, view.id)
