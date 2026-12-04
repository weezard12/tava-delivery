"""The Konimbo import: the orders of the warehouse's stages, kept up to date.

The stages are the office's lists in Konimbo's admin (``WarehouseConfig.stages``): each status
is read once, every page of it and however old its orders (unless ``import_days`` limits it),
with only the fields the warehouse needs (never payment card data), and each order goes to the
first stage that takes it. Konimbo stays the source of every commercial fact; packing progress,
confirmations and the event log stay here and survive every re-import.

An order that leaves the stages before packing starts leaves the queue; one already in progress
is flagged for a person instead. Because a listing can shift under the import while it pages
(an order that leaves moves the later ones up a page), an open order the listings did not show
is read on its own before it is let go.
"""

import hashlib
import logging
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import httpx
from sqlalchemy import case, func, or_, select
from sqlalchemy.orm import Session

from ..domain.duplicates import OrderFacts, address_key, email_key, find_groups, phone_key
from ..domain.enums import (
    ACTIVE_JOB_STATES,
    BLOCKING_DUPLICATE_KINDS,
    STAGE_ORDER,
    Category,
    EventKind,
    FulfillmentState,
    JobKind,
    JobState,
    LineKind,
    NoteKind,
    NoteSource,
    ReviewReason,
    ReviewStatus,
)
from ..domain.errors import ProviderError
from ..domain.identity import SYSTEM_ACTOR
from ..domain.notes import clean_note, split_instructions
from ..domain.ports import OrderStore, StoreOrder
from ..persistence.models import (
    DuplicateReview,
    Fulfillment,
    Job,
    Line,
    Note,
    Order,
    Product,
    RuntimeSetting,
    StatusOption,
    SyncRun,
    Transition,
)
from ..providers.product_images import download
from .completion import OWN_MARKER, PURPOSE_INVENTORY, jobs_with
from .context import Context
from .records import audit, changed, log_event, move
from .warehouse_config import WarehouseConfig

logger = logging.getLogger("teva_delivery.sync")

# The runtime setting that names the store this database's orders came from.
STORE_KEY = "store"

# States in which a re-import may still change what the employee sees.
OPEN = (
    FulfillmentState.READY,
    FulfillmentState.REVIEW,
    FulfillmentState.PAUSED,
    FulfillmentState.SKIPPED,
    FulfillmentState.AWAITING_INVENTORY,
    FulfillmentState.PACKING,
)
UNTOUCHED = (FulfillmentState.READY, FulfillmentState.REVIEW)
# States in which the service may have given the order one of its own statuses.
WORKED_ON = (FulfillmentState.PACKING, FulfillmentState.PAUSED, FulfillmentState.SKIPPED)
DUPLICATE_LOOKBACK = timedelta(days=14)
STATUS_DISCOVERY_ORDERS = 100
# Requests the import leaves to the writes and their read-backs: it reads a page only while
# more are left, and the worker starts it only when its last run would still leave them.
IMPORT_RESERVE = 15
IMAGE_RETRY = timedelta(days=1)
IMAGE_CANDIDATES_PER_ITEM = 4
# Open orders the listings did not show, read one by one before they leave, per import.
VERIFY_LIMIT = 10
KONIMBO_STAGE_COUNTS = {category: f"konimbo_{category.value}" for category in STAGE_ORDER}
VERIFY_PENDING = "pending_verification"
COUNTS = (
    "seen",
    "created",
    "updated",
    "left",
    "skipped",
    "unmatched",
    "failed",
    "reviews",
    "requests",
)


def note_key(source: NoteSource, text: str, index: int) -> str:
    digest = hashlib.sha256(text.encode()).hexdigest()[:16]
    return f"{source}:{index}:{digest}"


def items_signature(order: StoreOrder) -> str:
    items = sorted(
        (line.sku or line.item_id or line.title, line.quantity)
        for line in order.lines
        if line.kind is LineKind.PRODUCT
    )
    return ";".join(f"{key}x{quantity}" for key, quantity in items)


class Sync:
    def __init__(self, context: Context) -> None:
        self.context = context
        # Safe mode: the status each order has after the writes kept instead of sent.
        self._simulated: dict[str, tuple[str, datetime]] = {}
        # Requests the last import spent, so the worker starts one only when it fits.
        self.last_requests = 0

    # The import.

    def run(self) -> SyncRun:
        """Import now. An unexpected failure is recorded as a failed import (and logged with
        its type and where it happened), never left to the caller."""
        started = self.context.now()
        try:
            return self._run(started)
        except Exception as failure:
            logger.error(
                "The Konimbo import failed unexpectedly",
                exc_info=failure,
                extra={"event": {"code": "sync_failed", "error": type(failure).__name__}},
            )
            return self._record(started, "failed", "sync_failed", dict.fromkeys(COUNTS, 0))

    def scheduled(self) -> SyncRun | None:
        """The worker's import: only when the request budget has room for a whole one (as much
        as the last took) and the writes after it; otherwise it waits for the next round."""
        store = self.context.providers.store
        needed = self.last_requests + IMPORT_RESERVE
        if store is not None and self.last_requests and store.requests_left < needed:
            logger.info(
                "The Konimbo import waits for the request budget",
                extra={"event": {"left": store.requests_left, "needed": self.last_requests}},
            )
            return None
        return self.run()

    def _run(self, started: datetime) -> SyncRun:
        context = self.context
        store = context.providers.store
        counts = dict.fromkeys(COUNTS, 0)
        error: str | None = None
        if store is None:
            return self._record(started, "skipped", "konimbo_not_configured", counts)
        if self.store_conflict() is not None:
            return self._record(started, "failed", "store_changed", counts)
        config = context.config()
        days = context.settings.import_days
        created_after = started - timedelta(days=days) if days else None
        before = store.requests_left
        with context.db.session() as session:
            self._simulated = self._simulated_statuses(session)
            worked_since = self._worked_on_since(session, config)
        seen: dict[str, StoreOrder] = {}
        complete = True
        for listing in config.listings:
            since = created_after
            if listing.own:
                # The service's own statuses hold every order the office ever moved there:
                # read only as far back as the orders the warehouse is working on.
                if worked_since is None:
                    continue
                since = max(worked_since, created_after) if created_after else worked_since
            try:
                for order in store.list_orders(
                    listing.status,
                    since,
                    payment_status=listing.payment_status,
                    reserve=IMPORT_RESERVE,
                ):
                    seen[order.id] = order
            except ProviderError as failure:
                complete = False
                error = failure.code
                logger.warning("Konimbo import stopped", extra={"event": {"code": failure.code}})
                break
        gone: set[str] = set()
        if complete:
            with context.db.session() as session:
                missing, gone = self._missing(session, set(seen), created_after)
            found, left = self._verify(store, missing, config)
            seen.update(found)
            gone |= left
            counts[VERIFY_PENDING] = len(missing) - len(found) - len(left)
            counts.update(dict.fromkeys(KONIMBO_STAGE_COUNTS.values(), 0))
            for order in seen.values():
                stage = config.stage_of(
                    order.status_title, order.shipping_title, order.payment_status
                )
                if stage is not None:
                    counts[KONIMBO_STAGE_COUNTS[stage]] += 1
                elif (
                    order.status_title not in config.own_statuses
                    and (order.payment_status or "") not in config.failed_payment_statuses
                ):
                    # A shared status listing can include orders whose shipping or payment
                    # no longer qualifies. The listing itself verified that they left.
                    gone.add(order.id)
        counts["seen"] = len(seen)
        counts["requests"] = max(before - store.requests_left, 0)
        self.last_requests = counts["requests"]
        with context.db.session(write=True) as session:
            if seen:
                self._claim_store(session)
            for order in seen.values():
                outcome = self._upsert_alone(session, order, config)
                counts[outcome] += 1
            self._remember_statuses(session, seen.values())
            if complete and not counts["failed"]:
                counts["left"] = self._scope_out(session, gone)
            counts["reviews"] = self._duplicates(session, config)
        try:
            self._fetch_images()
        except Exception as failure:
            # The orders are in; their pictures wait for the next import.
            logger.error(
                "Product pictures could not be fetched",
                exc_info=failure,
                extra={"event": {"error": type(failure).__name__}},
            )
        if counts["failed"]:
            complete = False
            error = error or "orders_not_imported"
        if counts.get(VERIFY_PENDING):
            complete = False
            error = error or "orders_pending_verification"
        outcome = (
            "succeeded"
            if complete
            else ("partial" if seen or VERIFY_PENDING in counts else "failed")
        )
        return self._record(started, outcome, error, counts)

    def _upsert_alone(self, session: Session, order: StoreOrder, config: WarehouseConfig) -> str:
        """One order in a savepoint of its own: an order that cannot be saved is left out and
        logged (its number, the error's type and where), and the others are imported."""
        try:
            with session.begin_nested():
                return self._upsert(session, order, config)
        except Exception as failure:
            logger.error(
                "An order from Konimbo could not be imported; the others were",
                exc_info=failure,
                extra={"event": {"order": order.id, "error": type(failure).__name__}},
            )
            return "failed"

    # The store this database belongs to.

    def store_conflict(self) -> str | None:
        """The store this database's orders came from, when it is not the configured one.

        Order numbers of the demo store, the mock store and Konimbo can be the same, so orders
        and their pending writes must never meet in one database: a status meant for a test
        order would reach a real order with that number.
        """
        with self.context.db.session() as session:
            row = session.get(RuntimeSetting, STORE_KEY)
            recorded = row.value.get("kind") if row is not None else None
        if recorded is None or recorded == self.context.store_kind:
            return None
        return str(recorded)

    def _claim_store(self, session: Session) -> None:
        if session.get(RuntimeSetting, STORE_KEY) is None:
            session.add(
                RuntimeSetting(
                    key=STORE_KEY,
                    value={"kind": self.context.store_kind},
                    updated_at=self.context.now(),
                    updated_by=SYSTEM_ACTOR,
                )
            )

    def _record(
        self, started: datetime, outcome: str, error: str | None, counts: dict[str, int]
    ) -> SyncRun:
        with self.context.db.session(write=True) as session:
            run = SyncRun(
                kind="konimbo.import",
                started_at=started,
                finished_at=self.context.now(),
                outcome=outcome,
                error=error,
                counts=counts,
            )
            session.add(run)
        logger.log(
            logging.INFO if outcome in ("succeeded", "skipped") else logging.WARNING,
            "The Konimbo import finished",
            extra={"event": {"outcome": outcome, "code": error, **counts}},
        )
        self.context.events.queue_changed()
        return run

    # One order.

    def _upsert(self, session: Session, store_order: StoreOrder, config: WarehouseConfig) -> str:
        now = self.context.now()
        status = store_order.status_title or ""
        category = config.stage_of(status, store_order.shipping_title, store_order.payment_status)
        row = session.get(Order, store_order.id)
        failed_payment = (store_order.payment_status or "") in config.failed_payment_statuses
        if row is None:
            if category is None and config.unmatched_shipping(status, store_order.shipping_title):
                # In a stage's status, but none of the stages names its shipping method.
                return "unmatched"
            if category is None or failed_payment:
                # In none of the stages (one of the service's own statuses set by someone else,
                # or unpaid where a stage takes paid orders only), or a failed payment: never
                # enters the queue.
                return "skipped"
            row = Order(id=store_order.id, imported_at=now, origin_status=status)
            self._copy(row, store_order, now)
            session.add(row)
            fulfillment = self._new_fulfillment(session, row, store_order, category, config)
            row.fulfillment_id = fulfillment.id
            session.flush()
            self._sync_lines(session, fulfillment, row, store_order)
            self._sync_notes(session, fulfillment, row, store_order)
            changed(session, self.context.events, fulfillment, now)
            return "created"
        had_left = not row.in_scope
        self._copy(row, store_order, now)
        if category is not None or status in config.own_statuses:
            row.in_scope = True
        current = (
            session.get(Fulfillment, row.fulfillment_id, with_for_update=True)
            if row.fulfillment_id
            else None
        )
        if current is None:
            return "updated"
        fulfillment = current
        if category is not None:
            if category is not Category.AWAITING_INVENTORY or row.origin_status is None:
                row.origin_status = status
            if had_left and fulfillment.upstream_warning == "order_left_scope":
                fulfillment.upstream_warning = None
            if had_left and not failed_payment and fulfillment.state == FulfillmentState.CANCELLED:
                self._restore_to_scope(session, fulfillment, category)
        if fulfillment.state not in OPEN:
            return "updated"
        self._follow_status(session, fulfillment, row, category, failed_payment, config)
        lines_changed = self._sync_lines(session, fulfillment, row, store_order)
        self._sync_notes(session, fulfillment, row, store_order)
        if lines_changed and fulfillment.state == FulfillmentState.PACKING:
            fulfillment.upstream_warning = "store_order_changed"
            log_event(session, fulfillment, EventKind.UPSTREAM_CHANGED, actor=SYSTEM_ACTOR, now=now)
        changed(session, self.context.events, fulfillment, now)
        return "updated"

    def _restore_to_scope(
        self, session: Session, fulfillment: Fulfillment, category: Category
    ) -> None:
        reason = session.scalar(
            select(Transition.reason)
            .where(Transition.fulfillment_id == fulfillment.id)
            .order_by(Transition.id.desc())
            .limit(1)
        )
        if reason != "left_scope":
            return
        state = (
            FulfillmentState.AWAITING_INVENTORY
            if category is Category.AWAITING_INVENTORY
            else FulfillmentState.READY
        )
        if fulfillment.review_reason is not None:
            state = FulfillmentState.REVIEW
        move(
            session,
            fulfillment,
            state,
            actor=SYSTEM_ACTOR,
            now=self.context.now(),
            reason="returned_to_scope",
        )
        fulfillment.category = category

    def _simulated_statuses(self, session: Session) -> dict[str, tuple[str, datetime]]:
        if not self.context.read_only:
            return {}
        jobs = session.scalars(
            select(Job)
            .where(
                Job.kind == JobKind.KONIMBO_STATUS,
                Job.state == JobState.SUCCEEDED,
                Job.dry_run.is_(True),
                Job.order_id.is_not(None),
                Job.finished_at.is_not(None),
            )
            .order_by(Job.finished_at, Job.id)
        ).all()
        simulated: dict[str, tuple[str, datetime]] = {}
        for job in jobs:
            if job.order_id and job.finished_at and job.payload.get("changes_state"):
                simulated[job.order_id] = (str(job.payload["title"]), job.finished_at)
        return simulated

    def _status_shown(self, store_order: StoreOrder) -> str | None:
        """Konimbo's status, or in safe mode the one a kept write gave the order since."""
        kept = self._simulated.get(store_order.id)
        if kept is None:
            return store_order.status_title
        title, at = kept
        changes = [status.created_at for status in store_order.statuses if status.created_at]
        if changes and max(changes) > at:
            # Someone changed the order in Konimbo after that: Konimbo's status counts again.
            return store_order.status_title
        return title

    def _copy(self, row: Order, store_order: StoreOrder, now: datetime) -> None:
        row.store_created_at = store_order.created_at
        row.synced_at = now
        row.status_title = self._status_shown(store_order)
        row.payment_status = store_order.payment_status
        row.customer_name = store_order.customer_name
        row.phone = store_order.phone
        row.email = store_order.email
        row.address = store_order.address
        row.phone_key = phone_key(store_order.phone)
        row.email_key = email_key(store_order.email)
        row.address_key = address_key(store_order.address)
        row.note = clean_note(store_order.note) or None
        row.total_price = store_order.total_price
        row.shipping_id = store_order.shipping_id
        row.shipping_title = store_order.shipping_title
        row.items_signature = items_signature(store_order)

    def _new_fulfillment(
        self,
        session: Session,
        row: Order,
        store_order: StoreOrder,
        category: Category,
        config: WarehouseConfig,
    ) -> Fulfillment:
        now = self.context.now()
        # Payment is part of the stage: a stage of paid orders only never takes an unpaid one.
        state = FulfillmentState.READY
        reason = None
        if category is Category.AWAITING_INVENTORY:
            state = FulfillmentState.AWAITING_INVENTORY
        fulfillment = Fulfillment(
            state=state,
            category=category,
            primary_order_id=row.id,
            queued_at=store_order.created_at,
            created_at=now,
            updated_at=now,
            shipping_profile=config.shipping_profile(category, store_order.shipping_title),
            review_reason=reason,
        )
        session.add(fulfillment)
        session.flush()
        audit(
            session,
            "order.imported",
            actor=SYSTEM_ACTOR,
            now=now,
            fulfillment_id=fulfillment.id,
            order=row.id,
            state=str(state),
        )
        return fulfillment

    def _follow_status(
        self,
        session: Session,
        fulfillment: Fulfillment,
        row: Order,
        category: Category | None,
        failed_payment: bool,
        config: WarehouseConfig,
    ) -> None:
        """Konimbo moved the order: follow the office's decision where it is safe to."""
        now = self.context.now()
        state = FulfillmentState(fulfillment.state)
        if failed_payment and state in UNTOUCHED:
            move(
                session,
                fulfillment,
                FulfillmentState.REVIEW,
                actor=SYSTEM_ACTOR,
                now=now,
                reason="payment_failed",
            )
            fulfillment.review_reason = ReviewReason.PAYMENT_FAILED
            return
        if (
            state is FulfillmentState.REVIEW
            and fulfillment.review_reason == ReviewReason.PAYMENT_UNVERIFIED
            and category is not None
        ):
            # Held before payment was part of the stages; its stage takes it now.
            move(
                session,
                fulfillment,
                FulfillmentState.READY,
                actor=SYSTEM_ACTOR,
                now=now,
                reason="payment_confirmed",
            )
            fulfillment.review_reason = None
        if category is None:
            # One of the service's own statuses (packing started, sent to Cargo): no change.
            return
        if category is Category.AWAITING_INVENTORY:
            if state in (FulfillmentState.READY, FulfillmentState.PAUSED, FulfillmentState.SKIPPED):
                move(
                    session,
                    fulfillment,
                    FulfillmentState.AWAITING_INVENTORY,
                    actor=SYSTEM_ACTOR,
                    now=now,
                    reason="store_awaiting_inventory",
                )
            elif state is FulfillmentState.PACKING:
                fulfillment.upstream_warning = "store_awaiting_inventory"
            return
        if state is FulfillmentState.AWAITING_INVENTORY:
            inventory = jobs_with(session, fulfillment.id, PURPOSE_INVENTORY)
            last = inventory[-1] if inventory else None
            if last is not None and (
                last.state in ACTIVE_JOB_STATES
                or (
                    last.dry_run
                    and (
                        not self.context.read_only
                        or row.status_title == config.status_awaiting_inventory
                    )
                )
            ):
                # Our own update is on its way, or was only recorded (test mode).
                return
            # The office moved it back to a packing category: the stock is here.
            for line in fulfillment.lines:
                line.missing = 0
                line.missing_reason = None
            move(
                session,
                fulfillment,
                FulfillmentState.READY,
                actor=SYSTEM_ACTOR,
                now=now,
                reason="store_inventory_resolved",
            )
            log_event(
                session, fulfillment, EventKind.INVENTORY_RESOLVED, actor=SYSTEM_ACTOR, now=now
            )
        if row.id == fulfillment.primary_order_id and fulfillment.category != category:
            # The office moved the order to another category (for example to urgent).
            fulfillment.category = category

    def _sync_lines(
        self, session: Session, fulfillment: Fulfillment, row: Order, store_order: StoreOrder
    ) -> bool:
        existing = {line.store_key: line for line in fulfillment.lines if line.order_id == row.id}
        position = max((line.position for line in fulfillment.lines), default=-1) + 1
        changed_lines = False
        keys = set()
        for store_line in store_order.lines:
            keys.add(store_line.key)
            line = existing.get(store_line.key)
            if line is None:
                fulfillment.lines.append(
                    Line(
                        order_id=row.id,
                        store_key=store_line.key,
                        position=position,
                        kind=store_line.kind,
                        item_id=store_line.item_id,
                        sku=store_line.sku,
                        title=store_line.title,
                        required=store_line.quantity,
                        confirmed=0,
                        missing=0,
                    )
                )
                position += 1
                changed_lines = changed_lines or bool(existing)
                continue
            if (
                line.removed
                or line.required != store_line.quantity
                or line.title != store_line.title
            ):
                changed_lines = True
            line.removed = False
            line.title = store_line.title
            line.required = store_line.quantity
            line.confirmed = min(line.confirmed, line.required)
            line.missing = min(line.missing, line.required)
        for key, line in existing.items():
            if key not in keys and not line.removed:
                line.removed = True
                changed_lines = True
        return changed_lines

    def _sync_notes(
        self, session: Session, fulfillment: Fulfillment, row: Order, store_order: StoreOrder
    ) -> None:
        wanted: list[tuple[str, NoteSource, NoteKind, str]] = []
        for index, item in enumerate(
            split_instructions(store_order.note, default=NoteKind.PACKING)
        ):
            wanted.append(
                (
                    note_key(NoteSource.CUSTOMER, item.text, index),
                    NoteSource.CUSTOMER,
                    item.kind,
                    item.text,
                )
            )
        username = self.context.settings.konimbo_status_username
        for status in store_order.statuses:
            comment = (status.comment or "").strip()
            if not comment or OWN_MARKER in comment or status.username == username:
                continue
            for index, item in enumerate(split_instructions(comment, default=NoteKind.INFO)):
                wanted.append(
                    (
                        note_key(NoteSource.OFFICE, item.text, index),
                        NoteSource.OFFICE,
                        item.kind,
                        item.text,
                    )
                )
        existing = {note.store_key: note for note in fulfillment.notes if note.order_id == row.id}
        position = max((note.position for note in fulfillment.notes), default=-1) + 1
        keys = {key for key, *_ in wanted}
        cleaned = {}
        for key, note in existing.items():
            if key not in keys and note.source != NoteSource.WAREHOUSE:
                text = clean_note(note.text)
                if text != note.text:
                    note.text = text
                    cleaned[(note.source, text)] = note
        added: set[str] = set()
        for key, source, kind, text in wanted:
            # The same comment on two statuses (Konimbo repeats them) is one note.
            if key in existing or key in added:
                continue
            added.add(key)
            if previous := cleaned.pop((source, text), None):
                previous.store_key = key
                continue
            fulfillment.notes.append(
                Note(
                    order_id=row.id,
                    store_key=key,
                    position=position,
                    source=source,
                    kind=kind,
                    text=text,
                )
            )
            position += 1
        for note in existing.values():
            # A note the customer or office rewrote: the old text goes unless it was done.
            if (
                note.store_key not in keys
                and note.source != NoteSource.WAREHOUSE
                and note.confirmed_at is None
            ):
                fulfillment.notes.remove(note)

    # Leaving the warehouse's stages.

    def _worked_on_since(self, session: Session, config: WarehouseConfig) -> datetime | None:
        """When the oldest order the warehouse is working on was placed: how far back the
        service's own statuses are read. ``None``: no such order, nothing to read there."""
        own = config.own_statuses
        if not own:
            return None
        oldest = session.scalar(
            select(func.min(Order.store_created_at))
            .join(Fulfillment, Fulfillment.id == Order.fulfillment_id)
            .where(
                Fulfillment.state.in_(list(OPEN)),
                or_(Fulfillment.state.in_(list(WORKED_ON)), Order.status_title.in_(list(own))),
            )
        )
        if oldest is None:
            return None
        return _aware(oldest) - timedelta(minutes=1)

    def _missing(
        self, session: Session, seen: set[str], created_after: datetime | None
    ) -> tuple[list[str], set[str]]:
        """Separate orders the listings missed from those already known to have left.

        Check the least recently seen first. An order outside the import window was not
        requested, so its absence tells us nothing.
        """
        rows = session.scalars(
            select(Order)
            .join(Fulfillment, Fulfillment.id == Order.fulfillment_id)
            .where(Fulfillment.state.in_(list(OPEN)))
            .order_by(Order.synced_at, Order.store_created_at, Order.id)
        ).all()
        missing = [
            row
            for row in rows
            if row.id not in seen
            and (created_after is None or _aware(row.store_created_at) >= created_after)
        ]
        return [row.id for row in missing if row.in_scope], {
            row.id for row in missing if not row.in_scope
        }

    def _verify(
        self, store: OrderStore, missing: list[str], config: WarehouseConfig
    ) -> tuple[dict[str, StoreOrder], set[str]]:
        """Read the missing orders one by one (a few per import, while the budget has room):
        those still in a stage or one of the service's own statuses are kept and updated, the
        others are gone. One not read this time is neither: it waits for the next import."""
        found: dict[str, StoreOrder] = {}
        gone: set[str] = set()
        for order_id in missing[:VERIFY_LIMIT]:
            if store.requests_left <= IMPORT_RESERVE:
                break
            try:
                order = store.get_order(order_id)
            except ProviderError as failure:
                if failure.code == "konimbo_order_not_found":
                    gone.add(order_id)
                    continue
                break
            if (
                config.stage_of(order.status_title, order.shipping_title, order.payment_status)
                is not None
                or order.status_title in config.own_statuses
            ):
                found[order.id] = order
            else:
                gone.add(order_id)
        return found, gone

    def _scope_out(self, session: Session, gone: set[str]) -> int:
        """Packing units all of whose orders are gone from the stages leave the queue; one
        being worked on is flagged for the employee instead."""
        if not gone:
            return 0
        now = self.context.now()
        rows = session.scalars(
            select(Fulfillment)
            .where(Fulfillment.state.in_(list(OPEN)), Fulfillment.orders.any(Order.id.in_(gone)))
            .with_for_update()
        ).all()
        left = 0
        for fulfillment in rows:
            orders = fulfillment.orders
            for order in orders:
                if order.id in gone:
                    order.in_scope = False
            if any(order.in_scope for order in orders):
                continue
            if fulfillment.state in UNTOUCHED:
                move(
                    session,
                    fulfillment,
                    FulfillmentState.CANCELLED,
                    actor=SYSTEM_ACTOR,
                    now=now,
                    reason="left_scope",
                )
            else:
                if fulfillment.upstream_warning == "order_left_scope":
                    continue
                fulfillment.upstream_warning = "order_left_scope"
            changed(session, self.context.events, fulfillment, now)
            left += 1
        return left

    # Duplicate orders.

    def _duplicates(self, session: Session, config: WarehouseConfig) -> int:
        now = self.context.now()
        since = now - DUPLICATE_LOOKBACK
        orders = session.scalars(select(Order).where(Order.store_created_at >= since)).all()
        facts = []
        for order in orders:
            fulfillment = order.fulfillment
            finished = not order.in_scope or fulfillment is None or fulfillment.state not in OPEN
            facts.append(
                OrderFacts(
                    order_id=order.id,
                    created_at=order.store_created_at,
                    phone=order.phone,
                    email=order.email,
                    address=order.address,
                    items=tuple(
                        (part.rsplit("x", 1)[0], int(part.rsplit("x", 1)[1]))
                        for part in order.items_signature.split(";")
                        if "x" in part and part.rsplit("x", 1)[1].isdigit()
                    ),
                    total=str(order.total_price.quantize(Decimal("0.01")))
                    if order.total_price is not None
                    else None,
                    payment_failed=(order.payment_status or "") in config.failed_payment_statuses,
                    finished=finished,
                )
            )
        created = 0
        by_id = {order.id: order for order in orders}
        for group in find_groups(facts):
            review = session.scalars(
                select(DuplicateReview).where(DuplicateReview.signature == group.signature)
            ).one_or_none()
            if review is not None:
                continue
            blocking = group.kind in BLOCKING_DUPLICATE_KINDS
            session.add(
                DuplicateReview(
                    signature=group.signature,
                    kind=group.kind,
                    status=ReviewStatus.PENDING,
                    blocking=blocking,
                    order_ids=list(group.order_ids),
                    suspects=list(group.suspects),
                    reasons=list(group.reasons),
                    created_at=now,
                )
            )
            created += 1
            if not blocking:
                continue
            for order_id in group.order_ids:
                fulfillment = by_id[order_id].fulfillment
                if fulfillment is not None and fulfillment.state == FulfillmentState.READY:
                    move(
                        session,
                        fulfillment,
                        FulfillmentState.REVIEW,
                        actor=SYSTEM_ACTOR,
                        now=now,
                        reason="duplicate",
                    )
                    fulfillment.review_reason = ReviewReason.DUPLICATE
                    changed(session, self.context.events, fulfillment, now)
        return created

    # Status names for the settings screen.

    def _remember_statuses(self, session: Session, orders: Iterable[StoreOrder]) -> None:
        now = self.context.now()
        counts: dict[str, int] = {}
        for order in orders:
            if title := (order.status_title or "").strip()[:200]:
                counts[title] = counts.get(title, 0) + 1
            for status in order.statuses:
                if title := status.title.strip()[:200]:
                    counts.setdefault(title, 0)
        for title, seen in counts.items():
            option = session.get(StatusOption, title)
            if option is None:
                session.add(StatusOption(title=title, last_seen_at=now, orders_seen=seen))
            else:
                option.last_seen_at = now
                option.orders_seen = seen or option.orders_seen

    def discover_statuses(self) -> int:
        """Read recent orders in any status, only to learn the store's status names."""
        store = self.context.providers.store
        if store is None:
            return 0
        since = self.context.now() - timedelta(days=30)
        try:
            orders = list(store.list_orders(None, since, limit=STATUS_DISCOVERY_ORDERS))
        except ProviderError:
            return 0
        with self.context.db.session(write=True) as session:
            self._remember_statuses(session, orders)
        return len(orders)

    # Product pictures.

    def _fetch_images(self) -> None:
        context = self.context
        store = context.providers.store
        limit = context.settings.product_image_fetches_per_sync
        if store is None or not context.settings.product_images or limit == 0:
            return
        retry_before = context.now() - IMAGE_RETRY
        with context.db.session() as session:
            known = select(Product.item_id).where(
                or_(Product.image_type.is_not(None), Product.fetched_at > retry_before)
            )
            packing_first = case((Fulfillment.state == FulfillmentState.PACKING, 0), else_=1)
            wanted = session.execute(
                select(Line.item_id, Product.image_url)
                .join(Fulfillment, Fulfillment.id == Line.fulfillment_id)
                .outerjoin(Product, Product.item_id == Line.item_id)
                .where(
                    Line.item_id.is_not(None),
                    Line.item_id.not_in(known),
                    Line.removed.is_(False),
                    Fulfillment.state.in_(list(OPEN)),
                )
                .group_by(Line.item_id, Product.image_url)
                .order_by(func.min(packing_first), func.min(Fulfillment.queued_at), Line.item_id)
                .limit(limit)
            ).all()
        if not wanted:
            return
        extra_hosts = {host.strip().lower() for host in context.settings.product_image_hosts}
        saved: set[str] = set()
        checked = 0
        api_available = True
        # Public media uses the deployment's proxy and TLS settings, without the API token.
        with httpx.Client(timeout=5) as media:
            for item_id, cached_url in wanted:
                if (
                    item_id is None
                    or len(item_id) > 20
                    or not item_id.isascii()
                    or not item_id.isdigit()
                ):
                    continue
                source = cached_url
                picture = download(media, cached_url, extra_hosts) if cached_url else None
                product = None
                if picture is None and api_available and store.requests_left >= 10:
                    try:
                        product = store.get_product(item_id)
                    except ProviderError as error:
                        if error.retryable or error.code == "konimbo_unauthorized":
                            logger.warning(
                                "Konimbo product detail is unavailable",
                                extra={"event": {"code": error.code}},
                            )
                            api_available = False
                            continue
                    if product is not None:
                        source = product.image_url or cached_url
                        candidates = (product.image_url, *product.alternate_images)
                        for url in candidates[:IMAGE_CANDIDATES_PER_ITEM]:
                            if url and url != cached_url:
                                picture = download(media, url, extra_hosts)
                                if picture is not None:
                                    source = url
                                    break
                elif picture is None and not cached_url:
                    # A lookup postponed for the API budget is not a negative result.
                    continue
                checked += 1
                with context.db.session(write=True) as session:
                    row = session.get(Product, item_id, with_for_update=True)
                    if row is None:
                        row = Product(item_id=item_id)
                        session.add(row)
                    elif row.image_type is not None:
                        continue
                    row.title = (product.title if product else None) or row.title
                    row.image_url = source
                    row.image_type = picture.media_type if picture else None
                    row.image_data = picture.content if picture else None
                    row.fetched_at = context.now()
                    row.found = product is not None or source is not None
                if picture is not None:
                    saved.add(item_id)
        if checked:
            logger.info(
                "Konimbo product picture cache updated",
                extra={"event": {"checked": checked, "cached": len(saved)}},
            )
        if saved:
            with context.db.session() as session:
                packing = session.execute(
                    select(Fulfillment.id, Fulfillment.version)
                    .join(Line, Line.fulfillment_id == Fulfillment.id)
                    .where(Fulfillment.state == FulfillmentState.PACKING, Line.item_id.in_(saved))
                    .distinct()
                ).all()
            for fulfillment_id, version in packing:
                context.events.fulfillment_changed(fulfillment_id, version)


def _aware(moment: datetime) -> datetime:
    """SQLite gives times back without their zone; they are stored in UTC."""
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
