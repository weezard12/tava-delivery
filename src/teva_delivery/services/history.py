"""Warehouse history from the durable packing records and Konimbo outbox."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from ..core.config import StoreKind
from ..domain.enums import (
    Category,
    FulfillmentState,
    JobState,
    PrintMode,
    PrintState,
    ShipmentState,
)
from ..domain.errors import message_for
from ..persistence.models import (
    Fulfillment,
    Job,
    Line,
    Order,
    PackingEvent,
    PrintJob,
    Shipment,
    Transition,
)
from .context import Context
from .jobs import STORE_WRITES, undo_block
from .records import get_fulfillment

PAGE_SIZE = 35


class HistoryPage[T](BaseModel):
    store: StoreKind
    entries: list[T]
    next_before: int | None


class PackageSummary(BaseModel):
    id: int
    order_ids: list[str]
    state: FulfillmentState
    category: Category
    created_at: datetime
    updated_at: datetime
    packed_at: datetime | None
    packed_by: str | None
    completed_at: datetime | None
    merged_into_id: int | None


class PackageEvent(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    at: datetime
    actor: str
    kind: str
    source: str
    line_id: int | None
    note_id: int | None
    quantity: int | None
    reverts_id: int | None
    reverted: bool
    product: str | None = None


class PackageTransition(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    at: datetime
    actor: str
    from_state: FulfillmentState | None
    to_state: FulfillmentState


class PackageShipment(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    state: ShipmentState
    source: str
    external_id: str | None
    requested_by: str
    created_at: datetime


class PackagePrint(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    mode: PrintMode
    state: PrintState
    requested_by: str
    created_at: datetime


class PackageHistory(BaseModel):
    package: PackageSummary
    events: HistoryPage[PackageEvent]
    transitions: list[PackageTransition]
    shipments: list[PackageShipment]
    prints: list[PackagePrint]


class StoreWrite(BaseModel):
    id: int
    fulfillment_id: int | None
    order_id: str | None
    purpose: str | None
    title: str | None
    before_status: str | None
    observed_status: str | None
    state: JobState
    delivery: Literal["confirmed", "attempted"]
    send_attempts: int | None
    created_at: datetime
    first_sent_at: datetime | None
    last_sent_at: datetime | None
    finished_at: datetime | None
    error_message: str | None
    reverts_id: int | None
    requested_by: str | None
    undo_id: int | None
    undo_state: JobState | None
    undo_error: str | None
    undo_blocked: str | None


def _summary(package: Fulfillment) -> PackageSummary:
    return PackageSummary(
        id=package.id,
        order_ids=sorted({package.primary_order_id, *(order.id for order in package.orders)}),
        state=FulfillmentState(package.state),
        category=Category(package.category),
        created_at=package.created_at,
        updated_at=package.updated_at,
        packed_at=package.packed_at,
        packed_by=package.packed_by,
        completed_at=package.completed_at,
        merged_into_id=package.merged_into_id,
    )


def _page[T: (Fulfillment, Job, PackingEvent)](rows: list[T]) -> int | None:
    return rows[PAGE_SIZE - 1].id if len(rows) > PAGE_SIZE else None


def packages(
    context: Context, *, before: int | None, order_id: str | None
) -> HistoryPage[PackageSummary]:
    with context.db.session() as session:
        query = select(Fulfillment).options(selectinload(Fulfillment.orders))
        if before is not None:
            query = query.where(Fulfillment.id < before)
        if order_id is not None:
            query = query.where(
                (Fulfillment.primary_order_id == order_id)
                | Fulfillment.orders.any(Order.id == order_id)
            )
        rows = list(session.scalars(query.order_by(Fulfillment.id.desc()).limit(PAGE_SIZE + 1)))
        return HistoryPage(
            store=context.store_kind,
            entries=[_summary(row) for row in rows[:PAGE_SIZE]],
            next_before=_page(rows),
        )


def package_history(context: Context, fulfillment_id: int, *, before: int | None) -> PackageHistory:
    with context.db.session() as session:
        package = get_fulfillment(session, fulfillment_id)
        query = (
            select(PackingEvent, Line.title)
            .outerjoin(Line, PackingEvent.line_id == Line.id)
            .where(PackingEvent.fulfillment_id == fulfillment_id)
        )
        if before is not None:
            query = query.where(PackingEvent.id < before)
        rows = session.execute(query.order_by(PackingEvent.id.desc()).limit(PAGE_SIZE + 1)).all()
        return PackageHistory(
            package=_summary(package),
            events=HistoryPage(
                store=context.store_kind,
                entries=[
                    PackageEvent.model_validate(event).model_copy(update={"product": title})
                    for event, title in rows[:PAGE_SIZE]
                ],
                next_before=_page([event for event, _ in rows]),
            ),
            transitions=[
                PackageTransition.model_validate(row)
                for row in session.scalars(
                    select(Transition)
                    .where(Transition.fulfillment_id == fulfillment_id)
                    .order_by(Transition.id.desc())
                )
            ],
            shipments=[
                PackageShipment.model_validate(row)
                for row in session.scalars(
                    select(Shipment)
                    .where(Shipment.fulfillment_id == fulfillment_id)
                    .order_by(Shipment.id.desc())
                )
            ],
            prints=[
                PackagePrint.model_validate(row)
                for row in session.scalars(
                    select(PrintJob)
                    .where(PrintJob.fulfillment_id == fulfillment_id)
                    .order_by(PrintJob.id.desc())
                )
            ],
        )


def writes(
    context: Context, *, before: int | None, order_id: str | None, fulfillment_id: int | None
) -> HistoryPage[StoreWrite]:
    with context.db.session() as session:
        # Older successful writes can be shown even if they lack send-attempt metadata.
        query = select(Job).where(
            Job.kind.in_(STORE_WRITES),
            Job.dry_run.is_(False),
            Job.payload["sent"].as_boolean().is_(True) | (Job.state == JobState.SUCCEEDED),
            # The order was in the status already and nothing was sent: not a write.
            Job.result["unchanged"].as_boolean().is_not(True),
        )
        if before is not None:
            query = query.where(Job.id < before)
        if order_id is not None:
            query = query.where(Job.order_id == order_id)
        if fulfillment_id is not None:
            query = query.where(Job.fulfillment_id == fulfillment_id)
        rows = list(session.scalars(query.order_by(Job.id.desc()).limit(PAGE_SIZE + 1)))
        keys = [
            f"undo:{job.id}"
            for job in rows[:PAGE_SIZE]
            if (job.result or {}).get("undo_fingerprint")
        ]
        reversals = (
            {
                job.idempotency_key: job
                for job in session.scalars(select(Job).where(Job.idempotency_key.in_(keys)))
            }
            if keys
            else {}
        )
        entries = []
        for job in rows[:PAGE_SIZE]:
            payload, result = job.payload, job.result or {}
            reverts_id = payload.get("reverts_id")
            reversal = reversals.get(f"undo:{job.id}")
            blocked = None
            delivery: Literal["confirmed", "attempted"] = "attempted"
            if (
                result.get("write_confirmed")
                or job.state == JobState.SUCCEEDED
                or (job.last_error == "konimbo_status_unknown" and result)
            ):
                delivery = "confirmed"
                if reverts_id is None and reversal is None:
                    blocked = undo_block(session, context, job)
            entries.append(
                StoreWrite(
                    id=job.id,
                    fulfillment_id=job.fulfillment_id,
                    order_id=job.order_id,
                    purpose=payload.get("purpose"),
                    title=payload.get("title"),
                    before_status=payload.get("before_status"),
                    observed_status=result.get("status"),
                    state=JobState(job.state),
                    delivery=delivery,
                    send_attempts=payload.get("send_attempts"),
                    created_at=job.created_at,
                    first_sent_at=payload.get("first_sent_at"),
                    last_sent_at=payload.get("last_sent_at"),
                    finished_at=job.finished_at,
                    error_message=message_for(job.last_error) if job.last_error else None,
                    reverts_id=reverts_id,
                    requested_by=payload.get("actor"),
                    undo_id=reversal.id if reversal else None,
                    undo_state=JobState(reversal.state) if reversal else None,
                    undo_error=message_for(reversal.last_error)
                    if reversal and reversal.last_error
                    else None,
                    undo_blocked=message_for(blocked) if blocked else None,
                )
            )
        return HistoryPage(store=context.store_kind, entries=entries, next_before=_page(rows))
