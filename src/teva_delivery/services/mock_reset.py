"""Starting the mock Konimbo store over, with orders made as an admin asks.

The mock store throws its orders away and makes new ones (``domain/mock_orders.py`` says what
can be asked), numbered from the start again. What the mock mode's database knew about the old
orders goes with them: their packing, jobs, shipments, prints, duplicate reviews and
transcripts. A job still waiting for an old order must never reach the new order with its
number. The mock mode's settings, the status names it learned, product nicknames, the catalog,
the import history and the audit log stay.

The worker's thread is paused meanwhile, so no job or import of the mock runs half before and
half after. Then the import runs at once when the screens serve the mock store, and every
screen refetches. Only the mock store can be reset: neither Konimbo mode has anything like it.
"""

import logging

from sqlalchemy import Table, update
from sqlalchemy.orm import Session

from ..domain.errors import ProviderError, ServiceError
from ..domain.identity import Principal
from ..domain.mock_orders import MockOrderOptions, MockStatuses
from ..persistence.models import (
    ActionRequest,
    Base,
    DuplicateReview,
    Fulfillment,
    Job,
    Line,
    Note,
    Order,
    PackingEvent,
    PrintJob,
    Shipment,
    Transition,
    Utterance,
    WorkSession,
)
from .container import Services
from .overview import run_view
from .records import audit
from .views import MockResetView

logger = logging.getLogger("teva_delivery.mock_reset")

# What a reset throws away, each table after those that point at it.
FORGOTTEN = (
    PrintJob,
    Shipment,
    PackingEvent,
    Transition,
    ActionRequest,
    Utterance,
    WorkSession,
    DuplicateReview,
    Job,
    Note,
    Line,
    Fulfillment,
    Order,
)
# What stays: the mock mode's settings and what it learned, the import history, the audit log.
KEPT = frozenset(
    {
        "runtime_settings",
        "status_options",
        "product_aliases",
        "products",
        "sync_runs",
        "audit_events",
    }
)


def forgotten_tables() -> list[Table]:
    return [model.__table__ for model in FORGOTTEN]  # type: ignore[misc]


def unaccounted_tables() -> set[str]:
    """Tables a reset neither throws away nor keeps on purpose (a new table needs a choice)."""
    names = {table.name for table in forgotten_tables()}
    return {name for name in Base.metadata.tables if name not in names | KEPT}


def forget_orders(session: Session) -> int:
    """Delete every order and what hangs on it. Returns the orders deleted."""
    # Orders and packing units point at each other (and a unit at the one it was merged into).
    session.execute(update(Order).values(fulfillment_id=None))
    session.execute(update(Fulfillment).values(merged_into_id=None))
    orders = 0
    for table in forgotten_tables():
        result = session.execute(table.delete())
        if table.name == Order.__tablename__:
            orders = int(getattr(result, "rowcount", 0) or 0)
    return orders


def statuses_of(services: Services) -> MockStatuses:
    """The mock mode's own category names, so every new order lands in a category it reads."""
    config = services.context.config()
    return MockStatuses(
        regular=config.status_regular[0],
        self_pickup=config.status_self_pickup,
        urgent=config.status_urgent,
        pickup_points=config.status_pickup_points,
        consolidation=config.status_consolidation,
        awaiting_inventory=config.status_awaiting_inventory,
    )


def reset_mock(services: Services, actor: Principal, options: MockOrderOptions) -> MockResetView:
    """Reset the mock store behind ``services`` (the mock mode's stack)."""
    context = services.context
    reset = context.providers.mock_reset
    if context.store_kind != "mock" or reset is None:
        raise ServiceError("store_unavailable")
    options = options.model_copy(update={"statuses": statuses_of(services)})
    with services.worker.paused():
        try:
            made = reset.reset(options)
        except ProviderError as error:
            raise ServiceError(error.code) from None
        with context.db.session(write=True) as session:
            forgotten = forget_orders(session)
            audit(
                session,
                "mock.reset",
                actor=actor.id,
                now=context.now(),
                orders=made.orders,
                forgotten=forgotten,
            )
    logger.info(
        "The mock store was reset",
        extra={"event": {"orders": made.orders, "forgotten": forgotten}},
    )
    imported = run_view(services.sync.run()) if context.serving() else None
    return MockResetView(
        orders=made.orders, first=made.first, last=made.last, forgotten=forgotten, sync=imported
    )
