"""Read past warehouse work and request a guarded Konimbo status restoration."""

from typing import Annotated

from fastapi import APIRouter, Query
from pydantic import BaseModel

from ...core.config import StoreKind
from ...domain.errors import ServiceError
from ...services import history
from ...services.context import Context
from ...services.stores import Stores
from ..dependencies import Admin, ServicesDep, StoresDep

router = APIRouter(prefix="/history")
type Before = Annotated[int | None, Query(gt=0)]
type OrderNumber = Annotated[str | None, Query(min_length=1, max_length=40)]


class UndoRequest(BaseModel):
    store: StoreKind


class UndoResponse(BaseModel):
    job_id: int


def history_context(stores: Stores, store: StoreKind | None) -> Context:
    active = stores.active().context
    if store is None or store == active.store_kind:
        return active
    stack = stores.stack_for(store)
    if stack is None:
        raise ServiceError("store_unavailable")
    return stack.context


@router.get("/packages")
def packages(
    stores: StoresDep,
    actor: Admin,
    store: StoreKind | None = None,
    before: Before = None,
    order_id: OrderNumber = None,
) -> history.HistoryPage[history.PackageSummary]:
    return history.packages(history_context(stores, store), before=before, order_id=order_id)


@router.get("/packages/{fulfillment_id}")
def package_history(
    stores: StoresDep,
    actor: Admin,
    fulfillment_id: int,
    store: StoreKind | None = None,
    before: Before = None,
) -> history.PackageHistory:
    return history.package_history(history_context(stores, store), fulfillment_id, before=before)


@router.get("/writes")
def writes(
    stores: StoresDep,
    actor: Admin,
    store: StoreKind | None = None,
    before: Before = None,
    order_id: OrderNumber = None,
    fulfillment_id: Annotated[int | None, Query(gt=0)] = None,
) -> history.HistoryPage[history.StoreWrite]:
    """Read recorded status and note writes from the selected warehouse database."""
    return history.writes(
        history_context(stores, store),
        before=before,
        order_id=order_id,
        fulfillment_id=fulfillment_id,
    )


@router.post("/writes/{job_id}/undo", status_code=202)
def undo(services: ServicesDep, actor: Admin, job_id: int, body: UndoRequest) -> UndoResponse:
    if body.store != services.context.store_kind:
        raise ServiceError("store_switched")
    return UndoResponse(job_id=services.jobs.undo(actor, job_id))
