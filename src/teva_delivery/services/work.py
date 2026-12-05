"""The queue and moving between orders: open, next, previous, pause, skip, batches.

An employee holds one order at a time. Opening an order claims it with a lease that every
action renews; nobody else can change it while the lease runs. Leaving an order keeps its
progress: it goes back as paused, or to awaiting inventory when something was reported
missing (and only then is Konimbo told). "Previous" works like a browser's back button over
the orders this employee opened. "Next" and "previous" never leave an order half packed: the
packer marks what went in, reports what is missing, or pauses or skips the order first.
"""

from datetime import timedelta
from typing import Any

from sqlalchemy import ColumnElement, case, func, or_, select
from sqlalchemy.orm import Session

from ..domain.enums import (
    CATEGORY_LABELS,
    QUEUE_CATEGORIES,
    STAGE_ORDER,
    Action,
    Category,
    EventKind,
    FulfillmentState,
    NoteKind,
    PrintMode,
)
from ..domain.errors import ServiceError
from ..domain.identity import Principal
from ..domain.ports import PrintCredentials
from ..persistence.models import Fulfillment, Order, SyncRun, WorkSession
from . import trial
from .completion import PURPOSE_INVENTORY, PURPOSE_RESTORE, Completion, jobs_with, store_job
from .confirmation import StoreWriteUnconfirmed, asked_separately
from .context import Context
from .packing import ActionInput, Packing, amount
from .presenter import Presenter, active_lines, line_facts, progress_of
from .printing import Printing
from .records import audit, changed, get_fulfillment, held_by_other, log_event, move
from .sync import KONIMBO_STAGE_COUNTS
from .views import (
    ActionResult,
    FulfillmentView,
    KonimboQueueCounts,
    KonimboStageCount,
    Position,
    QueueCount,
    QueueView,
    WorkView,
)

HISTORY_LIMIT = 50
QUEUE_LIMIT = 300
# How long an order may sit claimed with nobody acting on it before it is paused for others.
ABANDONED_AFTER = timedelta(minutes=30)
CLAIMABLE = (
    FulfillmentState.READY,
    FulfillmentState.PAUSED,
    FulfillmentState.SKIPPED,
    FulfillmentState.AWAITING_INVENTORY,
    FulfillmentState.PACKING,
)
VIEW_ONLY = (FulfillmentState.PACKED, FulfillmentState.COMPLETED, FulfillmentState.REVIEW)
LISTED = (
    FulfillmentState.READY,
    FulfillmentState.PACKING,
    FulfillmentState.PAUSED,
    FulfillmentState.SKIPPED,
    FulfillmentState.REVIEW,
    FulfillmentState.AWAITING_INVENTORY,
    FulfillmentState.PACKED,
)
CATEGORY_ORDER = {category.value: index for index, category in enumerate(STAGE_ORDER)}
# Products named when an order is not finished; the rest are counted.
UNFINISHED_NAMED = 3


def _queue_order() -> tuple[ColumnElement[Any], ...]:
    """The office's stage order and the within-stage sort from its Konimbo lists."""
    category = case(
        (Fulfillment.state == FulfillmentState.AWAITING_INVENTORY, Category.AWAITING_INVENTORY),
        else_=Fulfillment.category,
    )
    rank = case(CATEGORY_ORDER, value=category, else_=len(CATEGORY_ORDER))
    newest_first = category.in_((Category.CONSOLIDATION, Category.SELF_PICKUP))
    number = Order.id
    # Konimbo IDs are decimal strings. Sort by length first to preserve their numeric order.
    return (
        rank,
        case((category == Category.URGENT, Order.phone)).asc().nulls_last(),
        case((newest_first, -func.length(number)), else_=func.length(number)),
        case((newest_first, number)).desc(),
        number.asc(),
        Fulfillment.id.asc(),
    )


def unfinished(fulfillment: Fulfillment) -> str | None:
    """What is still to be packed, in words, or None when every product is in the box and
    every packing note is done."""
    lines = [line for line in active_lines(fulfillment) if line_facts(line).remaining > 0]
    notes = sum(
        1
        for note in fulfillment.notes
        if note.kind == NoteKind.PACKING and note.confirmed_at is None
    )
    if not lines and not notes:
        return None
    parts = [amount(line_facts(line).remaining, line.title) for line in lines[:UNFINISHED_NAMED]]
    if len(lines) > UNFINISHED_NAMED:
        parts.append(f"ועוד {len(lines) - UNFINISHED_NAMED} מוצרים")
    if notes:
        parts.append("הוראת אריזה אחת" if notes == 1 else f"{notes} הוראות אריזה")
    return (
        "ההזמנה עוד לא נארזה עד הסוף. נשאר: "
        + ", ".join(parts)
        + ". סמנו מה ששמתם, דווחו על מה שחסר, או השהו את ההזמנה או דלגו עליה עם סיבה."
    )


class Work:
    def __init__(
        self,
        context: Context,
        completion: Completion,
        presenter: Presenter,
        packing: Packing,
        printing: Printing,
    ) -> None:
        self.context = context
        self.completion = completion
        self.presenter = presenter
        self.packing = packing
        self.printing = printing

    # The employee's place.

    def _session_of(self, session: Session, actor: Principal) -> WorkSession:
        row = session.get(WorkSession, actor.id, with_for_update=True)
        if row is None:
            row = WorkSession(actor=actor.id, history=[], batch=[], updated_at=self.context.now())
            session.add(row)
            session.flush()
        return row

    def current(self, actor: Principal) -> WorkView:
        with self.context.db.session() as session:
            row = session.get(WorkSession, actor.id)
            fulfillment = None
            if row is not None and row.current_id is not None:
                fulfillment = session.get(Fulfillment, row.current_id)
            return self._view(session, actor, row, fulfillment)

    def _view(
        self,
        session: Session,
        actor: Principal,
        row: WorkSession | None,
        fulfillment: Fulfillment | None,
    ) -> WorkView:
        category = Category(row.category) if row is not None and row.category else None
        batch = list(row.batch) if row is not None else []
        history = list(row.history) if row is not None else []
        if batch:
            index = (
                batch.index(fulfillment.id) + 1 if fulfillment and fulfillment.id in batch else 0
            )
            total = len(batch)
        else:
            index = len(history) + (1 if fulfillment else 0)
            total = index
        position = Position(
            index=index,
            total=total,
            remaining_in_queue=self._ready_count(session, category, batch),
            can_go_back=bool(history),
            batch=bool(batch),
            category=category,
        )
        view = self.presenter.fulfillment(session, fulfillment, actor) if fulfillment else None
        return WorkView(fulfillment=view, position=position)

    def _ready_count(self, session: Session, category: Category | None, batch: list[int]) -> int:
        query = select(func.count(Fulfillment.id)).where(
            Fulfillment.state.in_([FulfillmentState.READY, FulfillmentState.PAUSED]),
            Fulfillment.orders.any(Order.in_scope.is_(True)),
        )
        if batch:
            query = query.where(Fulfillment.id.in_(batch))
        elif category is not None:
            query = query.where(Fulfillment.category == category)
        return int(session.scalar(query) or 0)

    # Opening and leaving.

    def show(self, actor: Principal, fulfillment_id: int) -> FulfillmentView:
        """Look at an order without taking it, for example a finished one."""
        with self.context.db.session() as session:
            fulfillment = get_fulfillment(session, fulfillment_id)
            return self.presenter.fulfillment(session, fulfillment, actor)

    def open(self, actor: Principal, fulfillment_id: int) -> WorkView:
        context = self.context
        with context.db.session(write=True) as session:
            row = self._session_of(session, actor)
            fulfillment = get_fulfillment(session, fulfillment_id, lock=True)
            self._move_to(session, actor, row, fulfillment)
            return self._view(session, actor, row, fulfillment)

    def _move_to(
        self, session: Session, actor: Principal, row: WorkSession, fulfillment: Fulfillment
    ) -> None:
        """Leave the current order (keeping its progress) and take this one."""
        if row.current_id is not None and row.current_id != fulfillment.id:
            previous = session.get(Fulfillment, row.current_id, with_for_update=True)
            if previous is not None:
                self._leave(session, actor, previous)
            history = [entry for entry in row.history if entry != row.current_id]
            row.history = [*history, row.current_id][-HISTORY_LIMIT:]
        self._claim(session, actor, fulfillment)
        row.current_id = fulfillment.id
        row.updated_at = self.context.now()

    def _claim(self, session: Session, actor: Principal, fulfillment: Fulfillment) -> None:
        now = self.context.now()
        state = FulfillmentState(fulfillment.state)
        if state in VIEW_ONLY:
            # Packed and completed orders open for viewing and printing only.
            return
        if state is FulfillmentState.CANCELLED:
            raise ServiceError("invalid_state")
        # Normal mode on trial: only the trial's package is opened for packing.
        trial.require(self.context, fulfillment)
        if held_by_other(fulfillment, actor.id, now):
            raise ServiceError("fulfillment_locked")
        if state is not FulfillmentState.PACKING:
            move(
                session,
                fulfillment,
                FulfillmentState.PACKING,
                actor=actor.id,
                now=now,
                reason="claimed",
            )
        fulfillment.assigned_to = actor.id
        fulfillment.lease_until = now + timedelta(seconds=self.context.settings.lease_seconds)
        fulfillment.skip_reason = None
        log_event(session, fulfillment, EventKind.CLAIMED, actor=actor.id, now=now)
        if not fulfillment.preparing_sent:
            self.completion.on_claim(session, fulfillment, actor=actor.id)
        changed(session, self.context.events, fulfillment, now)

    def _leave(self, session: Session, actor: Principal, fulfillment: Fulfillment) -> None:
        if fulfillment.state != FulfillmentState.PACKING or fulfillment.assigned_to != actor.id:
            return
        now = self.context.now()
        lines = active_lines(fulfillment)
        missing = any(line.missing for line in lines)
        if missing and trial.covers(self.context, fulfillment):
            self._to_awaiting_inventory(session, actor, fulfillment)
        else:
            # Also an order outside a trial that began while it was open: it is paused with
            # what was reported, and Konimbo is told nothing until the trial ends.
            progress = progress_of(fulfillment)
            touched = (
                missing
                or progress.units_confirmed > 0
                or any(note.confirmed_at for note in fulfillment.notes)
            )
            target = FulfillmentState.PAUSED if touched else FulfillmentState.READY
            move(session, fulfillment, target, actor=actor.id, now=now, reason="left")
        fulfillment.assigned_to = None
        fulfillment.lease_until = None
        fulfillment.clarification = None
        fulfillment.clarification_until = None
        log_event(session, fulfillment, EventKind.RELEASED, actor=actor.id, now=now)
        changed(session, self.context.events, fulfillment, now)

    def _to_awaiting_inventory(
        self, session: Session, actor: Principal, fulfillment: Fulfillment
    ) -> None:
        now = self.context.now()
        move(
            session,
            fulfillment,
            FulfillmentState.AWAITING_INVENTORY,
            actor=actor.id,
            now=now,
            reason="missing_inventory",
        )
        config = self.context.config()
        count = len(jobs_with(session, fulfillment.id, PURPOSE_INVENTORY))
        for order in fulfillment.orders:
            # The comment is written when the job runs, from what is missing at that moment.
            store_job(
                session,
                self.context,
                fulfillment,
                order.id,
                purpose=PURPOSE_INVENTORY,
                title=config.status_awaiting_inventory,
                comment="",
                key=f"inventory:{fulfillment.id}:{order.id}:{count + 1}",
                actor=actor.id,
            )
        audit(session, "inventory.missing", actor=actor.id, now=now, fulfillment_id=fulfillment.id)

    # Navigation.

    def next(self, actor: Principal) -> WorkView:
        context = self.context
        with context.db.session(write=True) as session:
            row = self._session_of(session, actor)
            self._require_finished(session, actor, row)
            candidate = self._next_candidate(session, actor, row)
            if candidate is None:
                if row.current_id is not None:
                    current = session.get(Fulfillment, row.current_id, with_for_update=True)
                    if current is not None:
                        self._leave(session, actor, current)
                        row.history = [
                            *[entry for entry in row.history if entry != row.current_id],
                            row.current_id,
                        ][-HISTORY_LIMIT:]
                    row.current_id = None
                raise ServiceError("no_next_order")
            self._move_to(session, actor, row, candidate)
            return self._view(session, actor, row, candidate)

    def _next_candidate(
        self, session: Session, actor: Principal, row: WorkSession
    ) -> Fulfillment | None:
        now = self.context.now()
        if row.batch:
            for fulfillment_id in row.batch:
                if fulfillment_id == row.current_id:
                    continue
                fulfillment = session.get(Fulfillment, fulfillment_id, with_for_update=True)
                if (
                    fulfillment is not None
                    and fulfillment.state in (FulfillmentState.READY, FulfillmentState.PAUSED)
                    and any(order.in_scope for order in fulfillment.orders)
                    and not held_by_other(fulfillment, actor.id, now)
                    and trial.covers(self.context, fulfillment)
                ):
                    return fulfillment
            return None
        # Rank without locking, then lock one order at a time: locking every candidate would
        # leave nothing for a packer asking at the same moment.
        query = (
            select(Fulfillment.id)
            .outerjoin(Order, Order.id == Fulfillment.primary_order_id)
            .where(
                Fulfillment.state == FulfillmentState.READY,
                Fulfillment.orders.any(Order.in_scope.is_(True)),
            )
        )
        if row.category:
            query = query.where(Fulfillment.category == row.category)
        if row.current_id is not None:
            query = query.where(Fulfillment.id != row.current_id)
        on_trial = self.context.trial_orders
        if on_trial is not None:
            # The trial's package only, wherever it stands in the queue.
            query = query.where(Fulfillment.orders.any(Order.id.in_(on_trial)))
        ids = session.scalars(query.order_by(*_queue_order()).limit(QUEUE_LIMIT)).all()
        for fulfillment_id in ids:
            fulfillment = session.scalars(
                select(Fulfillment)
                .where(
                    Fulfillment.id == fulfillment_id,
                    Fulfillment.state == FulfillmentState.READY,
                )
                .with_for_update(skip_locked=True)
                .execution_options(populate_existing=True)
            ).first()
            if (
                fulfillment is not None
                and not held_by_other(fulfillment, actor.id, now)
                and trial.covers(self.context, fulfillment)
            ):
                return fulfillment
        return None

    def previous(self, actor: Principal) -> WorkView:
        context = self.context
        with context.db.session(write=True) as session:
            row = self._session_of(session, actor)
            self._require_finished(session, actor, row, untouched_may_leave=True)
            history = list(row.history)
            while history:
                fulfillment_id = history.pop()
                fulfillment = session.get(Fulfillment, fulfillment_id, with_for_update=True)
                if fulfillment is None or fulfillment.state == FulfillmentState.CANCELLED:
                    continue
                if fulfillment.state == FulfillmentState.PACKING and held_by_other(
                    fulfillment, actor.id, context.now()
                ):
                    continue
                if fulfillment.state not in VIEW_ONLY and not trial.covers(context, fulfillment):
                    continue
                current = row.current_id
                if current is not None:
                    leaving = session.get(Fulfillment, current, with_for_update=True)
                    if leaving is not None:
                        self._leave(session, actor, leaving)
                self._claim(session, actor, fulfillment)
                row.history = history
                row.current_id = fulfillment.id
                row.updated_at = context.now()
                return self._view(session, actor, row, fulfillment)
            row.history = []
            raise ServiceError("no_previous_order")

    def _require_finished(
        self,
        session: Session,
        actor: Principal,
        row: WorkSession,
        *,
        untouched_may_leave: bool = False,
    ) -> None:
        """Refuse to move on from an order this employee is packing until it is completed, so
        nothing is left out of a box and no packed order misses its awaiting pickup status.
        Pausing or skipping it, or reporting something missing (the whole order then waits
        for stock), still leaves it. Going back may leave an order nothing was marked in yet,
        one opened by mistake."""
        if row.current_id is None:
            return
        current = session.get(Fulfillment, row.current_id)
        if (
            current is None
            or current.state != FulfillmentState.PACKING
            or current.assigned_to != actor.id
            or any(line.missing for line in active_lines(current))
        ):
            return
        if untouched_may_leave:
            touched = progress_of(current).units_confirmed > 0 or any(
                note.confirmed_at for note in current.notes
            )
            if not touched:
                return
        left = unfinished(current)
        if left is not None:
            raise ServiceError("order_not_finished", message=left)
        raise ServiceError("order_not_completed")

    def release(self, actor: Principal, fulfillment_id: int, *, overview: bool = False) -> WorkView:
        """Pause a claimed order, or leave the displayed order for the packing overview."""
        context = self.context
        with context.db.session(write=True) as session:
            row = self._session_of(session, actor)
            if overview and row.current_id != fulfillment_id:
                # A retry or a stale tab cannot close a different order.
                current = session.get(Fulfillment, row.current_id) if row.current_id else None
                return self._view(session, actor, row, current)
            fulfillment = get_fulfillment(session, fulfillment_id, lock=True)
            if not overview and (
                fulfillment.state != FulfillmentState.PACKING or fulfillment.assigned_to != actor.id
            ):
                raise ServiceError("not_claimed")
            self._leave(session, actor, fulfillment)
            if row.current_id == fulfillment_id:
                row.history = [
                    *[entry for entry in row.history if entry != fulfillment_id],
                    fulfillment_id,
                ][-HISTORY_LIMIT:]
                row.current_id = None
                if overview:
                    row.category = None
                    row.batch = []
                row.updated_at = context.now()
            return self._view(session, actor, row, None)

    def skip(self, actor: Principal, fulfillment_id: int, reason: str | None) -> WorkView:
        text = (reason or "").strip()
        if not text:
            raise ServiceError("skip_reason_required")
        context = self.context
        with context.db.session(write=True) as session:
            row = self._session_of(session, actor)
            fulfillment = get_fulfillment(session, fulfillment_id, lock=True)
            if fulfillment.state != FulfillmentState.PACKING or fulfillment.assigned_to != actor.id:
                raise ServiceError("not_claimed")
            now = context.now()
            move(
                session,
                fulfillment,
                FulfillmentState.SKIPPED,
                actor=actor.id,
                now=now,
                reason="skipped",
            )
            fulfillment.skip_reason = text[:500]
            fulfillment.assigned_to = None
            fulfillment.lease_until = None
            log_event(
                session, fulfillment, EventKind.SKIPPED, actor=actor.id, now=now, reason=text[:500]
            )
            changed(session, context.events, fulfillment, now)
            if row.current_id == fulfillment_id:
                row.history = [*row.history, fulfillment_id][-HISTORY_LIMIT:]
                row.current_id = None
            candidate = self._next_candidate(session, actor, row)
            if candidate is not None:
                self._claim(session, actor, candidate)
                row.current_id = candidate.id
            return self._view(session, actor, row, candidate)

    def heartbeat(self, actor: Principal, fulfillment_id: int) -> None:
        context = self.context
        with context.db.session(write=True) as session:
            fulfillment = get_fulfillment(session, fulfillment_id, lock=True)
            if fulfillment.state != FulfillmentState.PACKING:
                return
            if fulfillment.assigned_to != actor.id:
                raise ServiceError(
                    "fulfillment_locked"
                    if held_by_other(fulfillment, actor.id, context.now())
                    else "not_claimed"
                )
            fulfillment.lease_until = context.now() + timedelta(
                seconds=context.settings.lease_seconds
            )

    # Choosing what to work on.

    def choose(
        self, actor: Principal, *, category: Category | None, batch: list[int] | None
    ) -> WorkView:
        """Work through one category, or a batch of chosen orders, or everything (neither)."""
        context = self.context
        with context.db.session(write=True) as session:
            row = self._session_of(session, actor)
            if batch is not None:
                ids = list(dict.fromkeys(batch))[:QUEUE_LIMIT]
                if not ids:
                    raise ServiceError("batch_empty")
                row.batch = ids
                row.category = None
            else:
                row.batch = []
                row.category = category
            row.updated_at = context.now()
            current = session.get(Fulfillment, row.current_id) if row.current_id else None
            return self._view(session, actor, row, current)

    def queue(self, actor: Principal, category: Category | None = None) -> QueueView:
        with self.context.db.session() as session:
            visible = (
                Fulfillment.state.in_(list(LISTED)),
                Fulfillment.orders.any(Order.in_scope.is_(True)),
            )
            by_stage_and_state = self._counted(session, *visible)
            # During a trial of normal mode only its packages can be packed: they are what
            # "ready" counts, and they lead the list, where an admin looks for them.
            on_trial = trial.packages(self.context, session)
            workable = (
                by_stage_and_state
                if on_trial is None
                else self._counted(session, *visible, Fulfillment.id.in_(on_trial))
            )
            counts = [
                QueueCount(
                    category=stage,
                    label=CATEGORY_LABELS[stage],
                    ready=workable.get((stage, FulfillmentState.READY), 0),
                    in_progress=sum(
                        workable.get((stage, state), 0)
                        for state in (
                            FulfillmentState.PACKING,
                            FulfillmentState.PAUSED,
                            FulfillmentState.SKIPPED,
                        )
                    ),
                )
                for stage in QUEUE_CATEGORIES
            ]
            query = (
                select(Fulfillment)
                .outerjoin(Order, Order.id == Fulfillment.primary_order_id)
                .where(*visible)
            )
            waiting = Fulfillment.state == FulfillmentState.AWAITING_INVENTORY
            if category is Category.AWAITING_INVENTORY:
                query = query.where(or_(Fulfillment.category == category, waiting))
            elif category is not None:
                query = query.where(Fulfillment.category == category, ~waiting)
            order = _queue_order()
            if on_trial is not None:
                order = (case((Fulfillment.id.in_(on_trial), 0), else_=1), *order)
            rows = session.scalars(query.order_by(*order).limit(QUEUE_LIMIT)).all()
            return QueueView(
                counts=counts,
                awaiting_inventory=sum(
                    count
                    for (_, state), count in by_stage_and_state.items()
                    if state == FulfillmentState.AWAITING_INVENTORY
                ),
                review=sum(
                    count
                    for (_, state), count in by_stage_and_state.items()
                    if state == FulfillmentState.REVIEW
                ),
                total=sum(by_stage_and_state.values()),
                konimbo=self._konimbo_counts(session),
                items=[self.presenter.queue_item(item, actor) for item in rows],
            )

    @staticmethod
    def _counted(session: Session, *where: ColumnElement[bool]) -> dict[tuple[str, str], int]:
        """How many packages each stage has in each state."""
        return {
            (stage, state): count
            for stage, state, count in session.execute(
                select(Fulfillment.category, Fulfillment.state, func.count(Fulfillment.id))
                .where(*where)
                .group_by(Fulfillment.category, Fulfillment.state)
            )
        }

    def _konimbo_counts(self, session: Session) -> KonimboQueueCounts | None:
        if self.context.store_kind not in ("safe", "konimbo"):
            return None
        key = KONIMBO_STAGE_COUNTS[Category.AWAITING_INVENTORY]
        run = session.scalars(
            select(SyncRun)
            .where(SyncRun.kind == "konimbo.import", SyncRun.counts[key].as_integer().is_not(None))
            .order_by(SyncRun.started_at.desc(), SyncRun.id.desc())
            .limit(1)
        ).first()
        if run is None:
            return None
        stages = [
            KonimboStageCount(category=stage, label=CATEGORY_LABELS[stage], orders=run.counts[key])
            for stage, key in KONIMBO_STAGE_COUNTS.items()
        ]
        return KonimboQueueCounts(
            counted_at=run.started_at, total=sum(stage.orders for stage in stages), stages=stages
        )

    # Inventory came back.

    def resolve_inventory(self, actor: Principal, fulfillment_id: int) -> None:
        """Stock arrived: back to the queue with its progress, and Konimbo moves back too."""
        context = self.context
        with context.db.session(write=True) as session:
            fulfillment = get_fulfillment(session, fulfillment_id, lock=True)
            if fulfillment.state != FulfillmentState.AWAITING_INVENTORY:
                raise ServiceError("not_awaiting_inventory")
            now = context.now()
            for line in fulfillment.lines:
                line.missing = 0
                line.missing_reason = None
            move(
                session,
                fulfillment,
                FulfillmentState.READY,
                actor=actor.id,
                now=now,
                reason="inventory_resolved",
            )
            fulfillment.queued_at = min(fulfillment.queued_at, now)
            log_event(session, fulfillment, EventKind.INVENTORY_RESOLVED, actor=actor.id, now=now)
            count = len(jobs_with(session, fulfillment.id, PURPOSE_RESTORE))
            for order in fulfillment.orders:
                if order.origin_status and order.status_title != order.origin_status:
                    store_job(
                        session,
                        context,
                        fulfillment,
                        order.id,
                        purpose=PURPOSE_RESTORE,
                        title=order.origin_status,
                        comment="המלאי הגיע, ההזמנה חזרה לתור האריזה.",
                        key=f"restore:{fulfillment.id}:{order.id}:{count + 1}",
                        actor=actor.id,
                    )
            audit(
                session,
                "inventory.resolved",
                actor=actor.id,
                now=now,
                fulfillment_id=fulfillment.id,
            )
            changed(session, context.events, fulfillment, now)

    # Housekeeping (scheduler).

    def pause_abandoned(self) -> int:
        """Orders claimed and left untouched for a long time go back for anyone to resume."""
        context = self.context
        cutoff = context.now() - ABANDONED_AFTER
        paused = 0
        with context.db.session(write=True) as session:
            rows = session.scalars(
                select(Fulfillment)
                .where(
                    Fulfillment.state == FulfillmentState.PACKING,
                    Fulfillment.lease_until.is_not(None),
                    Fulfillment.lease_until < cutoff,
                )
                .with_for_update(skip_locked=True)
                .limit(50)
            ).all()
            for fulfillment in rows:
                holder = Principal(fulfillment.assigned_to or "system")
                # ``_leave`` pauses a package outside a trial without telling Konimbo.
                self._leave(session, holder, fulfillment)
                paused += 1
        return paused

    # The one entry point for every action, from a button or from the voice assistant.

    def act(
        self,
        actor: Principal,
        fulfillment_id: int,
        request: ActionInput,
        *,
        credentials: PrintCredentials,
        auto_next: bool = False,
    ) -> ActionResult:
        match request.action:
            case Action.NEXT_ORDER:
                view = self.next(actor)
                return self._navigated(Action.NEXT_ORDER, view)
            case Action.PREVIOUS_ORDER:
                view = self.previous(actor)
                return self._navigated(Action.PREVIOUS_ORDER, view)
            case Action.PAUSE_ORDER:
                self.release(actor, fulfillment_id)
                message = "ההזמנה הושהתה. ההתקדמות נשמרה."
                return ActionResult(ok=True, action=request.action, message=message, speech=message)
            case Action.SKIP_ORDER:
                view = self.skip(actor, fulfillment_id, request.reason)
                message = "דילגתי על ההזמנה."
                result = self._navigated(Action.SKIP_ORDER, view)
                result.message = message
                result.speech = message + (" " + result.speech if view.fulfillment else "")
                return result
            case Action.REOPEN_ORDER:
                return self.packing.reopen(actor, fulfillment_id)
            case Action.PRINT_SHIPPING_LABEL:
                return self.printing.print_label(
                    actor,
                    fulfillment_id,
                    mode=request.print_mode or PrintMode.MANUAL,
                    credentials=credentials,
                    idempotency_key=request.idempotency_key,
                )
        result = self.packing.execute(actor, fulfillment_id, request)
        if request.action is Action.COMPLETE_ORDER and auto_next:
            try:
                # Opening the next order can write to the store too (packing started). The
                # person confirmed the completion, not that: it is asked about on its own.
                with asked_separately():
                    view = self.next(actor)
            except StoreWriteUnconfirmed:
                result.speech += ' אמרו "הזמנה הבאה" כדי להמשיך.'
            except ServiceError as error:
                if error.code != "no_next_order":
                    raise
                result.speech += " אין עוד הזמנות בתור."
            else:
                result.navigated_to = view.fulfillment.id if view.fulfillment else None
                result.speech += " " + self._announce(view)
        return result

    def _navigated(self, action: Action, view: WorkView) -> ActionResult:
        speech = self._announce(view)
        return ActionResult(
            ok=True,
            action=action,
            message=speech,
            speech=speech,
            fulfillment=view.fulfillment,
            navigated_to=view.fulfillment.id if view.fulfillment else None,
        )

    def _announce(self, view: WorkView) -> str:
        fulfillment = view.fulfillment
        if fulfillment is None:
            return "אין הזמנה פתוחה."
        order = fulfillment.orders[0] if fulfillment.orders else None
        name = f" של {order.customer_name}" if order and order.customer_name else ""
        number = f" {order.id}" if order else ""
        lines = sum(1 for line in fulfillment.lines if not line.removed)
        return f"הזמנה{number}{name}, {lines} מוצרים."
