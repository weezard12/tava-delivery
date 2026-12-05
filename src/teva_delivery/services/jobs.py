"""The background writes to Konimbo, and reading the Cargo shipment number back from it.

Konimbo's order API appends statuses and has no idempotency key, so every write carries a
marker made from the job's key. Before a write that may already have been sent is sent again,
the order's history is read back: if the marker is there, the first write landed. A write is
never repeated blindly:

* a write Konimbo answered is never sent again by the worker, even when its marker cannot be
  read back (only a person's confirmed retry sends it again);
* a status the order is in already is not written again, so a status that makes Konimbo act
  (send the order to Cargo, tell the customer) is never set twice;
* a status is not written onto an order the office moved out of the packing stages meanwhile
  (cancelled, payment failed), nor an older status over a newer one that already landed.
"""

import hashlib
import json
import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..domain.enums import (
    ACTIVE_JOB_STATES,
    USABLE_SHIPMENT_STATES,
    JobKind,
    JobState,
    ShipmentSource,
    ShippingProfile,
)
from ..domain.errors import ProviderError, ServiceError
from ..domain.identity import SYSTEM_ACTOR, Principal
from ..domain.ports import StoreOrder
from ..persistence.models import Fulfillment, Job, Line, Order, Shipment
from .completion import (
    PURPOSE_FIND,
    PURPOSE_INVENTORY,
    PURPOSE_PICKUP,
    PURPOSE_TRANSMIT,
    PURPOSE_UNDO,
    SETTLED_BY_STATUS,
    Completion,
    find_job,
    jobs_with,
    marked,
    store_effect,
    store_job,
    store_numbers,
    usable_shipment,
)
from .confirmation import StoreEffect, require
from .context import Context
from .records import audit, changed, get_fulfillment, present
from .shipments import Shipments

logger = logging.getLogger("teva_delivery.jobs")

STORE_WRITES = (JobKind.KONIMBO_STATUS, JobKind.KONIMBO_NOTE)
UNDO_STOP_ERRORS = frozenset(
    {"store_undo_conflict", "store_undo_newer", "store_undo_shipping", "konimbo_status_unknown"}
)

# Konimbo's own comments are trusted from this long before the status change on.
CLOCK_SKEW = timedelta(minutes=5)
# Added to the confirmation of a retry that writes to an order outside the packing stages.
LEFT_SCOPE_WARNING = (
    "שימו לב: ההזמנה נמצאת בקונימבו במצב שהמחסן לא מטפל בו (למשל בוטלה). "
    "העדכון יחזיר אותה לטיפול המחסן."
)


def backoff(attempts: int, *, base: float = 30, cap: float = 1800) -> timedelta:
    return timedelta(seconds=min(base * 2 ** max(attempts - 1, 0), cap))


def finish(job: Job, state: JobState, now: Any, result: dict[str, Any] | None = None) -> None:
    job.state = state
    job.result = result
    job.lease_until = None
    job.updated_at = now
    job.finished_at = now


def retry_later(job: Job, code: str, now: Any, delay: timedelta) -> None:
    job.state = JobState.PENDING
    job.last_error = code
    job.lease_until = None
    job.run_after = now + delay
    job.updated_at = now


def landed(order: StoreOrder, marker: str) -> bool:
    return any(status.comment and marker in status.comment for status in order.statuses)


def settled(payload: dict[str, Any], order: StoreOrder) -> bool:
    """The order is already in the status this job would set, and the status is all the job
    is for: nothing is written. Setting a status again could make Konimbo act again (send the
    order to Cargo once more, write to the customer once more)."""
    return (
        payload.get("purpose") in SETTLED_BY_STATUS
        and bool(payload.get("changes_state"))
        and order.status_title == payload.get("title")
    )


def superseded(session: Session, job: Job) -> bool:
    """A later status the service wrote to the same order has landed: this older one would
    move the order backwards (packing started over waiting for pickup)."""
    if job.kind != JobKind.KONIMBO_STATUS or job.order_id is None:
        return False
    newer = select(Job.id).where(
        Job.order_id == job.order_id,
        Job.kind == JobKind.KONIMBO_STATUS,
        Job.id > job.id,
        Job.state == JobState.SUCCEEDED,
        Job.dry_run.is_(False),
    )
    return session.scalar(newer.limit(1)) is not None


def history_fingerprint(order: StoreOrder, *, without: str | None = None) -> str:
    """Compare provider snapshots without keeping the history's text or depending on its order."""
    entries = sorted(
        json.dumps([entry.title, entry.comment, entry.username, str(entry.created_at)])
        for entry in order.statuses
        if without is None or without not in (entry.comment or "")
    )
    data = [entries, sorted(order.references), order.payment_status, order.shipping_id]
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def undo_shipping_risk(session: Session, context: Context, job: Job) -> bool:
    fulfillment = session.get(Fulfillment, job.fulfillment_id) if job.fulfillment_id else None
    if fulfillment is None:
        return True
    order = session.get(Order, job.order_id) if job.order_id else None
    if order is None or order.fulfillment_id != fulfillment.id:
        return True
    if session.scalar(
        select(Shipment.id).where(Shipment.fulfillment_id == fulfillment.id).limit(1)
    ):
        return True
    config = context.config()
    titles = (job.payload.get("before_status"), job.payload.get("title"))
    if config.status_transmit and config.status_transmit in titles:
        return True
    if fulfillment.shipping_profile == ShippingProfile.NONE:
        return False
    if job.payload.get("purpose") == PURPOSE_PICKUP or config.status_awaiting_pickup in titles:
        return True
    # A transmit/pickup job can have opened a shipment even before its number is imported.
    return (
        session.scalar(
            select(Job.id)
            .where(
                Job.fulfillment_id == fulfillment.id,
                Job.payload["purpose"].as_string().in_((PURPOSE_TRANSMIT, PURPOSE_PICKUP)),
                Job.payload["sent"].as_boolean().is_(True),
            )
            .limit(1)
        )
        is not None
    )


def undo_block(
    session: Session, context: Context, job: Job, *, queued_id: int | None = None
) -> str | None:
    payload = job.payload
    if (
        context.store_dry_run
        or context.jobs_on_hold
        or context.providers.store is None
        or not context.serving()
    ):
        return "store_undo_unavailable"
    if job.kind == JobKind.KONIMBO_NOTE:
        return "store_undo_note"
    if (
        job.kind != JobKind.KONIMBO_STATUS
        or job.dry_run
        or not job.order_id
        or job.state != JobState.SUCCEEDED
        or not payload.get("before_status")
        or payload.get("purpose") == PURPOSE_UNDO
    ):
        return "store_undo_not_confirmed"
    if payload["before_status"] == payload.get("title"):
        return "store_undo_no_change"
    if payload.get("purpose") == PURPOSE_TRANSMIT:
        return "store_undo_shipping"
    if not (job.result or {}).get("undo_fingerprint"):
        return "store_undo_not_confirmed"
    related = select(Job.id).where(
        Job.order_id == job.order_id,
        Job.kind.in_(STORE_WRITES),
        Job.id != job.id,
        (Job.id > job.id) | Job.state.in_(ACTIVE_JOB_STATES),
    )
    if queued_id is not None:
        related = related.where(Job.id != queued_id)
    if session.scalar(related.limit(1)) is not None:
        return "store_undo_newer"
    if undo_shipping_risk(session, context, job):
        return "store_undo_shipping"
    return None


def retryable_store_job(job: Job) -> bool:
    return (
        job.kind in (*STORE_WRITES, JobKind.KONIMBO_FIND_SHIPMENT)
        and job.state in (JobState.FAILED, JobState.UNCERTAIN)
        and (job.payload.get("purpose") != PURPOSE_UNDO or job.last_error not in UNDO_STOP_ERRORS)
    )


def missing_summary(session: Session, fulfillment_id: int) -> str | None:
    lines = session.scalars(
        select(Line)
        .where(Line.fulfillment_id == fulfillment_id, Line.missing > 0, Line.removed.is_(False))
        .order_by(Line.position)
    ).all()
    if not lines:
        return None
    parts = []
    for line in lines:
        part = f"{line.title} ×{line.missing}"
        if line.missing_reason:
            part += f" ({line.missing_reason})"
        parts.append(part)
    return "חסר במלאי: " + "; ".join(parts)


class StoreJobs:
    """Runs ``konimbo.status``, ``konimbo.note`` and ``konimbo.find_shipment`` jobs."""

    def __init__(self, context: Context, completion: Completion, shipments: Shipments) -> None:
        self.context = context
        self.completion = completion
        self.shipments = shipments

    # Status and note writes.

    def undo(self, actor: Principal, job_id: int) -> int:
        if not actor.admin:
            raise ServiceError("admin_required")
        context = self.context
        with context.db.session(write=True) as session:
            original = session.get(Job, job_id, with_for_update=True)
            if original is None or original.kind not in STORE_WRITES:
                raise ServiceError("job_not_found")
            if context.store_dry_run or not context.serving():
                raise ServiceError("store_undo_unavailable")
            key = f"undo:{job_id}"
            existing = find_job(session, key)
            if existing is not None:
                return existing.id
            blocked = undo_block(session, context, original)
            if blocked:
                raise ServiceError(blocked)
            fulfillment = get_fulfillment(session, original.fulfillment_id or 0)
            job = store_job(
                session,
                context,
                fulfillment,
                str(original.order_id),
                purpose=PURPOSE_UNDO,
                title=str(original.payload["before_status"]),
                comment=f"שחזור סטטוס קודם על ידי המחסן (ביטול עדכון {job_id}).",
                key=key,
                actor=actor.id,
                reverts_id=job_id,
            )
            audit(
                session,
                "konimbo.undo_requested",
                actor=actor.id,
                now=context.now(),
                fulfillment_id=fulfillment.id,
                job=job.id,
                original=job_id,
            )
            return job.id

    def _prepare_send(
        self, job_id: int, order: StoreOrder | None, lease: datetime
    ) -> datetime | None:
        """Persist an attempt before calling the provider, after the fresh undo safety check."""
        context = self.context
        with context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            now = context.now()
            if (
                job is None
                or job.state != JobState.RUNNING
                or job.lease_until != lease
                or lease < now
            ):
                return None
            if context.jobs_on_hold:
                job.attempts -= 1
                retry_later(job, "store_switched", now, timedelta())
                return None
            if not context.in_trial([str(job.payload["order_id"])]):
                # A trial began (or changed) while this job was running: it waits, unsent.
                job.attempts -= 1
                retry_later(job, "trial_other_order", now, timedelta())
                return None
            payload = dict(job.payload)
            reverts_id = payload.get("reverts_id")
            if reverts_id is not None:
                original = present(session.get(Job, reverts_id))
                reason = undo_block(session, context, original, queued_id=job.id)
                if reason is None and (
                    order is None
                    or order.status_title != original.payload.get("title")
                    or history_fingerprint(order) != (original.result or {}).get("undo_fingerprint")
                ):
                    reason = "store_undo_conflict"
                if reason is None and order is not None and store_numbers(context.config(), order):
                    reason = "store_undo_shipping"
                if reason:
                    job.last_error = reason
                    finish(job, JobState.FAILED, now)
                    self._notify(session, job)
                    return None
            elif (reason := self._stopped(session, job, payload, order)) is not None:
                job.last_error = reason
                finish(job, JobState.FAILED, now)
                if reason == "order_left_scope":
                    self._flag_left_scope(session, job)
                self._notify(session, job)
                return None
            if order is not None and not payload.get("sent"):
                payload["before_status"] = order.status_title
                payload["before_fingerprint"] = history_fingerprint(order)
            job.payload = {
                **payload,
                "sent": True,
                "first_sent_at": payload.get("first_sent_at")
                if payload.get("sent")
                else now.isoformat(),
                "last_sent_at": now.isoformat(),
                "send_attempts": int(payload.get("send_attempts", 0)) + 1,
            }
            job.lease_until = now + timedelta(seconds=context.settings.lease_seconds)
            return job.lease_until

    def _stopped(
        self, session: Session, job: Job, payload: dict[str, Any], order: StoreOrder | None
    ) -> str | None:
        """Why a status must not be written now, although it was asked for a moment ago."""
        if job.kind != JobKind.KONIMBO_STATUS:
            return None
        if superseded(session, job):
            return "job_superseded"
        if order is None or payload.get("forced"):
            return None
        config = self.context.config()
        if not config.holds(order.status_title, order.shipping_title, order.payment_status):
            # The office moved the order meanwhile (cancelled it, or its payment failed):
            # the next import would take it off the queue. A person decides, not the worker.
            return "order_left_scope"
        return None

    def _flag_left_scope(self, session: Session, job: Job) -> None:
        """Show the packer what the next import would: the order is no longer the warehouse's."""
        order = session.get(Order, job.order_id) if job.order_id else None
        if order is not None:
            order.in_scope = False
        if job.fulfillment_id is not None:
            fulfillment = get_fulfillment(session, job.fulfillment_id, lock=True)
            fulfillment.upstream_warning = "order_left_scope"
        audit(
            session,
            "konimbo.write_stopped",
            actor=SYSTEM_ACTOR,
            now=self.context.now(),
            fulfillment_id=job.fulfillment_id,
            job=job.id,
            purpose=job.payload.get("purpose"),
            code="order_left_scope",
        )

    def _answered(self, job_id: int) -> None:
        """Konimbo answered the write: whatever happens next, the worker never sends it again."""
        with self.context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is not None:
                job.payload = {**job.payload, "answered": True}

    def run_write(self, job_id: int) -> None:
        context = self.context
        with context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None or job.state != JobState.RUNNING or job.lease_until is None:
                return
            lease = job.lease_until
            payload = dict(job.payload)
            now = context.now()
            if payload.get("purpose") == PURPOSE_INVENTORY and job.fulfillment_id is not None:
                summary = missing_summary(session, job.fulfillment_id)
                if summary is None:
                    # The missing report was undone before it was sent.
                    finish(job, JobState.CANCELLED, now)
                    return
                payload["comment"] = marked(str(payload["marker"]), summary)
                job.payload = payload
            if job.dry_run or context.read_only:
                # Kept, never sent. Safe mode never writes, whatever the job says.
                job.dry_run = True
                finish(job, JobState.SUCCEEDED, now, {"dry_run": True})
                if context.read_only:
                    self._simulate(session, job, payload)
                audit(
                    session,
                    "konimbo.dry_run",
                    actor=SYSTEM_ACTOR,
                    now=now,
                    fulfillment_id=job.fulfillment_id,
                    job=job.id,
                    purpose=payload.get("purpose"),
                )
                self.completion.after_store_job(session, job)
                return
            if context.providers.store is None:
                job.last_error = "konimbo_not_configured"
                finish(job, JobState.FAILED, now)
                self._notify(session, job)
                return
            maybe_sent = bool(payload.get("sent"))
            read_first = maybe_sent or job.kind == JobKind.KONIMBO_STATUS
        store = context.providers.store
        order_id = str(payload["order_id"])
        marker = str(payload["marker"])
        # Konimbo answered an earlier attempt: this one only looks, it never sends again.
        answered = bool(payload.get("answered"))
        unchanged = False
        try:
            order = store.get_order(order_id) if read_first else None
            if order is not None and not landed(order, marker) and not answered:
                # Nothing of ours is in the order, and it is in the status already.
                unchanged = settled(payload, order)
            if order is None or not (landed(order, marker) or answered or unchanged):
                renewed_lease = self._prepare_send(job_id, order, lease)
                if renewed_lease is None:
                    return
                lease = renewed_lease
                order = store.append_status(
                    order_id,
                    title=str(payload["title"]),
                    comment=str(payload["comment"]),
                    username=context.settings.konimbo_status_username,
                )
                answered = True
                self._answered(job_id)
                if not landed(order, marker):
                    order = store.get_order(order_id)
        except ProviderError as error:
            self._failed_attempt(job_id, error, lease)
            return
        with context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None or job.state != JobState.RUNNING or job.lease_until != lease:
                return
            now = context.now()
            confirmed = landed(order, marker)
            moved = bool(payload.get("changes_state")) and order.status_title == payload["title"]
            if not confirmed and not (moved and (answered or unchanged)):
                # Not in the history, and the order is not in the status either.
                self._give_up_or_retry(job, "konimbo_unverified", now)
                self._notify(session, job)
                return
            result: dict[str, Any] = {"status": order.status_title, "write_confirmed": confirmed}
            if unchanged and not maybe_sent:
                # Never sent: the order was in this status before the service wrote anything.
                result["unchanged"] = True
            if payload.get("changes_state") and order.status_title != payload["title"]:
                # Konimbo kept the line in the history but the order did not move: the name
                # is not one of the store's order states.
                job.last_error = "konimbo_status_unknown"
                finish(job, JobState.FAILED, now, result)
                self._notify(session, job)
                return
            if (
                confirmed
                and payload.get("purpose") != PURPOSE_UNDO
                and job.payload.get("before_fingerprint")
                == history_fingerprint(order, without=marker)
            ):
                result["undo_fingerprint"] = history_fingerprint(order)
            job.last_error = None
            finish(job, JobState.SUCCEEDED, now, result)
            self._record_status(session, job, order)
            if payload.get("purpose") == PURPOSE_UNDO:
                audit(
                    session,
                    "konimbo.undo_applied",
                    actor=payload["actor"],
                    now=now,
                    fulfillment_id=job.fulfillment_id,
                    job=job.id,
                    original=payload["reverts_id"],
                )
                self._notify(session, job)
            else:
                self.completion.after_store_job(session, job)

    def _simulate(self, session: Session, job: Job, payload: dict[str, Any]) -> None:
        """Safe mode: the order's status changes in the safe database as Konimbo's would."""
        if job.order_id is None or not payload.get("changes_state"):
            return
        order = session.get(Order, job.order_id)
        if order is not None:
            order.status_title = str(payload["title"])

    def _record_status(self, session: Session, job: Job, store_order: StoreOrder) -> None:
        if job.order_id is None:
            return
        order = session.get(Order, job.order_id)
        if order is not None and store_order.status_title:
            order.status_title = store_order.status_title

    def _failed_attempt(self, job_id: int, error: ProviderError, lease: datetime) -> None:
        with self.context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None or job.state != JobState.RUNNING or job.lease_until != lease:
                return
            now = self.context.now()
            if error.code in ("konimbo_rejected", "konimbo_order_not_found"):
                job.last_error = error.code
                finish(job, JobState.FAILED, now)
            else:
                # Timeouts and outages: the next attempt reads the history back before sending.
                self._give_up_or_retry(job, error.code, now)
            self._notify(session, job)

    def _give_up_or_retry(self, job: Job, code: str, now: Any) -> None:
        if job.attempts < job.max_attempts:
            retry_later(job, code, now, backoff(job.attempts))
        else:
            job.last_error = code
            finish(job, JobState.FAILED, now)

    def _notify(self, session: Session, job: Job) -> None:
        if job.fulfillment_id is not None:
            fulfillment = get_fulfillment(session, job.fulfillment_id)
            changed(session, self.context.events, fulfillment, self.context.now())

    # Reading the shipment number back.

    def run_find(self, job_id: int) -> None:
        context = self.context
        with context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None or job.state != JobState.RUNNING or job.fulfillment_id is None:
                return
            fulfillment = get_fulfillment(session, job.fulfillment_id)
            now = context.now()
            if (
                fulfillment.shipping_profile == ShippingProfile.NONE
                or usable_shipment(session, fulfillment.id) is not None
            ):
                finish(job, JobState.SUCCEEDED, now, {"found": "already"})
                return
            if context.providers.store is None:
                job.last_error = "konimbo_not_configured"
                finish(job, JobState.FAILED, now)
                return
            since = self._sent_at(session, fulfillment)
            box = fulfillment.shipping_profile == ShippingProfile.BOX
            excluded = self._excluded_numbers(session, fulfillment)
            order_id = str(job.payload["order_id"])
        try:
            order = context.providers.store.get_order(order_id)
        except ProviderError as error:
            with context.db.session(write=True) as session:
                job = session.get(Job, job_id, with_for_update=True)
                job = present(job)
                self._find_retry(job, error.code, context.now())
            return
        numbers = [
            number for number in self.numbers_in(order, since=since) if number not in excluded
        ]
        verified: tuple[int | None, Any] = (None, None)
        if len(numbers) == 1:
            try:
                verified = self.shipments.verify(numbers[0], box=box)
            except ServiceError as error:
                numbers = []
                logger.warning(
                    "A shipment number found in Konimbo was not accepted",
                    extra={"event": {"job": job_id, "code": error.code}},
                )
        with context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            job = present(job)
            now = context.now()
            if not numbers:
                self._find_retry(job, "shipment_not_in_store", now)
                if job.state == JobState.FAILED:
                    self._notify(session, job)
                return
            if len(numbers) > 1:
                job.last_error = "shipment_number_ambiguous"
                finish(job, JobState.FAILED, now, {"count": len(numbers)})
                self._notify(session, job)
                return
            fulfillment = get_fulfillment(session, job.fulfillment_id or 0, lock=True)
            customer_code, status = verified
            try:
                self.shipments.attach(
                    session,
                    fulfillment,
                    numbers[0],
                    source=ShipmentSource.KONIMBO,
                    actor=SYSTEM_ACTOR,
                    customer_code=customer_code,
                    status_code=status.code if status else None,
                    status_text=status.text if status else None,
                )
            except ServiceError as error:
                job.last_error = error.code
                finish(job, JobState.FAILED, now)
                self._notify(session, job)
                return
            finish(job, JobState.SUCCEEDED, now, {"shipment": numbers[0]})

    def numbers_in(self, order: StoreOrder, *, since: Any) -> list[str]:
        """Shipment numbers in the order: Konimbo's own history lines and tracking fields."""
        return store_numbers(self.context.config(), order, since=since)

    def _sent_at(self, session: Session, fulfillment: Fulfillment) -> Any:
        """When the order was sent to Cargo, if this service sent it."""
        transmit = [
            job
            for job in jobs_with(session, fulfillment.id, PURPOSE_TRANSMIT)
            if job.state == JobState.SUCCEEDED and job.finished_at is not None
        ]
        if not transmit or (transmit[-1].result or {}).get("unchanged"):
            # The office sent it before the warehouse did: its number is as old as that.
            return None
        if transmit[-1].finished_at is not None:
            return transmit[-1].finished_at - CLOCK_SKEW
        return None

    def _excluded_numbers(self, session: Session, fulfillment: Fulfillment) -> set[str]:
        """Numbers that must not be taken: cancelled or failed here, or an order's own number."""
        rows = session.scalars(
            select(Shipment.external_id).where(
                Shipment.fulfillment_id == fulfillment.id,
                Shipment.external_id.is_not(None),
                Shipment.state.not_in(list(USABLE_SHIPMENT_STATES)),
            )
        ).all()
        excluded = {row for row in rows if row}
        excluded.update(order.id for order in fulfillment.orders)
        return excluded

    def _find_retry(self, job: Job, code: str, now: Any) -> None:
        if job.attempts < job.max_attempts:
            retry_later(job, code, now, backoff(job.attempts, base=20, cap=300))
        else:
            job.last_error = code
            finish(job, JobState.FAILED, now)

    # A person asks for another try.

    def retry(self, actor: Principal, job_id: int) -> None:
        context = self.context
        with context.db.session(write=True) as session:
            job = session.get(Job, job_id, with_for_update=True)
            if job is None:
                raise ServiceError("job_not_found")
            if not retryable_store_job(job):
                raise ServiceError("job_not_retryable")
            if superseded(session, job):
                raise ServiceError("job_superseded")
            dry_run = job.dry_run and context.store_dry_run
            left_scope = job.last_error == "order_left_scope"
            if job.kind != JobKind.KONIMBO_FIND_SHIPMENT and not dry_run:
                # Normal mode: another try writes to the real store, so a person confirms it.
                order_id = str(job.payload.get("order_id", job.order_id or ""))
                effects = [
                    store_effect(
                        job.payload.get("purpose"), order_id, str(job.payload.get("title", ""))
                    )
                ]
                if left_scope:
                    effects.append(
                        StoreEffect(target="konimbo", order_id=order_id, text=LEFT_SCOPE_WARNING)
                    )
                require(session, context, effects)
            if job.kind != JobKind.KONIMBO_FIND_SHIPMENT:
                # A person asked again, knowing why it stopped: this try may send once more,
                # and may write to an order that left the packing stages.
                payload = {key: value for key, value in job.payload.items() if key != "answered"}
                job.payload = {**payload, "forced": True} if left_scope else payload
            now = context.now()
            job.state = JobState.PENDING
            job.attempts = 0
            job.run_after = now
            job.finished_at = None
            job.updated_at = now
            job.dry_run = dry_run
            audit(
                session,
                "job.retried",
                actor=actor.id,
                now=now,
                fulfillment_id=job.fulfillment_id,
                job=job.id,
                kind=job.kind,
            )
            self._notify(session, job)


def is_find_job(job: Job) -> bool:
    return job.payload.get("purpose") == PURPOSE_FIND
