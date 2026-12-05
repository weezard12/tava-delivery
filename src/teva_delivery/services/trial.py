"""Normal mode on trial: the real Konimbo with writes, for a chosen order or two only.

Before normal mode is opened to every packer, an admin can try it on one package: the screens
serve normal mode, the whole queue is imported and shown (reading never changes the store),
but only the trial's orders can be opened, packed, printed or written to. Every other order
is locked: nothing is recorded for it and nothing reaches Konimbo, Cargo or the printer.

The limit is checked at every layer, so one missing check never lets a write out:

* opening an order (``Work``), and choosing the next one, take only a package all of whose
  orders are in the trial;
* recording a write (``store_job``, the one place every Konimbo write is recorded) refuses
  another order, whatever screen or command asked;
* labels and shipments (``Printing``, ``Shipments``) refuse another package;
* the worker leaves the jobs of other orders waiting (those recorded before the trial began
  too), and checks again just before it sends;
* the Konimbo client itself refuses a write to an order outside the trial.

The trial ends when an admin chooses normal mode for every order (the waiting jobs then run,
each still checked against the order as it is in Konimbo at that moment), or another mode.
"""

import re
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..domain.errors import ServiceError
from ..persistence.models import Fulfillment, Order
from .context import Context

# How many orders a trial may name: a package can hold a few orders packed together.
LIMIT = 10
# A Konimbo order number.
ORDER_ID = re.compile(r"[0-9]{1,20}")


def parse(values: Iterable[str]) -> frozenset[str]:
    """The order numbers of a trial, as an admin typed them."""
    orders = frozenset(value.strip() for value in values if value.strip())
    if not orders or len(orders) > LIMIT or not all(ORDER_ID.fullmatch(order) for order in orders):
        raise ServiceError("trial_orders_invalid")
    return orders


def covers(context: Context, fulfillment: Fulfillment) -> bool:
    """Whether this package may be worked on now: always, except during a trial it is not in."""
    if context.trial_orders is None:
        return True
    return context.in_trial(order.id for order in fulfillment.orders)


def require(context: Context, fulfillment: Fulfillment) -> None:
    if not covers(context, fulfillment):
        raise ServiceError("trial_other_order")


def packages(context: Context, session: Session) -> list[int] | None:
    """The packages a trial lets be worked on; ``None`` when there is no trial."""
    on_trial = context.trial_orders
    if on_trial is None:
        return None
    candidates = session.scalars(
        select(Fulfillment).where(Fulfillment.orders.any(Order.id.in_(on_trial)))
    )
    return [fulfillment.id for fulfillment in candidates if covers(context, fulfillment)]
