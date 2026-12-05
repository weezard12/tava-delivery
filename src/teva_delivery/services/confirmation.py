"""Normal mode asks a person before anything is written to the real store.

In normal mode (the real Konimbo, with writes) a request from a screen that would write to
Konimbo or Cargo is refused unless it says it was confirmed (the ``X-Teva-Confirm-Store``
header). The refusal is ``store_write_unconfirmed`` and lists what would have been written;
the screen shows that list and, when the person agrees, sends the same request again,
confirmed. Nothing of the refused request is kept: the check runs just before its transaction
commits, so the whole unit of work rolls back.

The check sits where the writes are recorded (the outbox jobs), not in the screens, so every
path is covered: buttons, voice commands, navigation that claims an order, office actions and
retries. What the worker does in the background is the follow-up of a request a person
already confirmed (a status after a printed label, the next attempt of a job), and is not
asked about again. A request that has already done something outside, a label sent to the
printer, has its follow-ups checked before that, and is then let through (``follow_up``).
"""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..domain.errors import ServiceError
from ..persistence.database import before_commit
from .context import Context

CONFIRM_HEADER = "x-teva-confirm-store"
PENDING_KEY = "unconfirmed_store_writes"


class StoreEffect(BaseModel):
    """One write to the real store or courier, in words a packer understands."""

    target: Literal["konimbo", "cargo"]
    order_id: str | None
    text: str


@dataclass(frozen=True, slots=True)
class RequestScope:
    """A request from a screen, and whether the person confirmed writes to the store."""

    confirmed: bool


# Set for each HTTP request by the API middleware. The worker's thread has none.
_scope: ContextVar[RequestScope | None] = ContextVar("store_write_scope", default=None)


class StoreWriteUnconfirmed(ServiceError):
    def __init__(self, effects: Sequence[StoreEffect]) -> None:
        listed = [effect.model_dump() for effect in effects]
        super().__init__("store_write_unconfirmed", extra={"effects": listed})
        self.effects = list(effects)


@contextmanager
def request_scope(*, confirmed: bool) -> Iterator[None]:
    token = _scope.set(RequestScope(confirmed=confirmed))
    try:
        yield
    finally:
        _scope.reset(token)


@contextmanager
def follow_up() -> Iterator[None]:
    """Writes that follow something already done outside (a printed label) go ahead."""
    token = _scope.set(None)
    try:
        yield
    finally:
        _scope.reset(token)


@contextmanager
def asked_separately() -> Iterator[None]:
    """What runs inside is more than the person confirmed (the next order opening after a
    completion): within a request its writes are refused until they are asked about on their
    own, whatever the request confirmed."""
    if _scope.get() is None:
        yield
        return
    token = _scope.set(RequestScope(confirmed=False))
    try:
        yield
    finally:
        _scope.reset(token)


def needs_confirmation(context: Context) -> bool:
    """Whether a write recorded now must first be confirmed by the person asking."""
    if not context.confirms_store_writes:
        return False
    scope = _scope.get()
    return scope is not None and not scope.confirmed


def require(session: Session, context: Context, effects: Sequence[StoreEffect]) -> None:
    """Refuse this unit of work at commit unless the person confirmed these writes."""
    if not effects or not needs_confirmation(context):
        return
    pending: list[StoreEffect] | None = session.info.get(PENDING_KEY)
    if pending is None:
        pending = []
        session.info[PENDING_KEY] = pending

        def refuse() -> None:
            raise StoreWriteUnconfirmed(pending)

        before_commit(session, refuse)
    for effect in effects:
        if effect not in pending:
            pending.append(effect)
