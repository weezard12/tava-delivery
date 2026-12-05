"""What the screens show about the service itself: readiness, sync health and settings."""

from typing import Any

from pydantic import BaseModel
from sqlalchemy import func, select

from .. import __version__
from ..domain.enums import (
    ACTIVE_JOB_STATES,
    CATEGORY_LABELS,
    FulfillmentState,
    JobKind,
    JobState,
)
from ..domain.errors import ProviderError, ServiceError, message_for
from ..domain.hebrew.commands import HelpText
from ..domain.identity import Principal
from ..domain.ports import PrintCredentials
from ..persistence.models import Job, Order, StatusOption, SyncRun
from .context import Context
from .presenter import job_view
from .records import audit
from .sync import Sync
from .views import InfoView, Readiness, SyncRunView, SyncView, TrialOrder, TrialView
from .warehouse_config import WarehouseConfig

RECENT_RUNS = 20
LISTED_JOBS = 50
# The jobs that write to Konimbo or order a Cargo shipment.
WRITING_JOBS = (JobKind.KONIMBO_STATUS, JobKind.KONIMBO_NOTE, JobKind.CARGO_CREATE_SHIPMENT)


class StatusOptionView(BaseModel):
    title: str
    orders_seen: int
    in_use: bool


class SettingsView(BaseModel):
    config: WarehouseConfig
    defaults: WarehouseConfig
    updated_at: str | None
    updated_by: str | None
    status_options: list[StatusOptionView]


def run_view(row: SyncRun) -> SyncRunView:
    return SyncRunView(
        kind=row.kind,
        started_at=row.started_at,
        finished_at=row.finished_at,
        outcome=row.outcome,
        error=row.error,
        error_message=message_for(row.error) if row.error else None,
        counts=dict(row.counts),
    )


class Overview:
    def __init__(self, context: Context, sync: Sync) -> None:
        self.context = context
        self.sync = sync

    def trial(self, orders: frozenset[str]) -> TrialView:
        """The orders of a trial of normal mode, and where each stands once imported."""
        with self.context.db.session() as session:
            found = {
                row.id: row for row in session.scalars(select(Order).where(Order.id.in_(orders)))
            }
            listed: list[TrialOrder] = []
            for order_id in sorted(orders):
                row = found.get(order_id)
                package = row.fulfillment if row is not None else None
                listed.append(
                    TrialOrder(
                        id=order_id,
                        fulfillment_id=package.id if package is not None else None,
                        state=FulfillmentState(package.state) if package is not None else None,
                    )
                )
            return TrialView(orders=listed)

    def waiting_writes(self) -> int:
        """Writes to the real store recorded in this store's database that were not sent yet:
        those of other orders during a trial, and all of them while another mode is served."""
        context = self.context
        if context.store_dry_run:
            return 0
        query = select(func.count(Job.id)).where(
            Job.state.in_(list(ACTIVE_JOB_STATES)),
            Job.kind.in_(list(WRITING_JOBS)),
            Job.dry_run.is_(False),
        )
        on_trial = context.trial_orders
        if on_trial is not None:
            query = query.where(Job.order_id.not_in(on_trial) | Job.order_id.is_(None))
        with context.db.session() as session:
            return int(session.scalar(query) or 0)

    def info(self) -> InfoView:
        context = self.context
        settings = context.settings
        providers = context.providers
        config = context.config()
        demo = context.demo

        # The mock store and safe mode never reach Cargo or the label printer.
        test_store = context.store_kind in ("mock", "safe")
        cargo_missing: list[str] = []
        if providers.carrier is None:
            cargo_missing.append("TEVA_CARGO_TOKEN")
        if not demo and config.shipment_source == "cargo":
            if not settings.cargo_configured:
                cargo_missing.append("TEVA_CARGO_CUSTOMER_CODE_EXPRESS")
            if not settings.cargo_sender_complete:
                cargo_missing.append("TEVA_CARGO_FROM_*")
        printer_missing: list[str] = []
        if providers.printer is None:
            printer_missing.append("TEVA_PRINTER_URL")
        if not config.label_printer_id:
            printer_missing.append("label_printer_id")
        unused = Readiness(ready=False, missing=[], note=f"{context.store_kind}_store")
        return InfoView(
            mode=settings.mode,
            version=__version__,
            timezone=settings.timezone,
            store=context.store_kind,
            konimbo=self.store_readiness(),
            confirm_store_writes=context.confirms_store_writes and not context.store_dry_run,
            cargo=unused
            if test_store
            else Readiness(
                ready=not cargo_missing,
                missing=cargo_missing,
                writes=context.can_create_shipments,
            ),
            printer=unused
            if test_store
            else Readiness(ready=context.can_print_labels, missing=printer_missing),
            speech=Readiness(
                ready=providers.transcriber is not None,
                missing=[] if providers.transcriber else ["TEVA_STT_URL"],
            ),
            ai=Readiness(
                ready=providers.interpreter is not None,
                missing=[] if providers.interpreter else ["TEVA_AI_PROVIDER"],
            ),
            auto_print=config.auto_print,
            require_label_print=config.require_label_print,
            label_printer_id=config.label_printer_id or None,
            categories={category.value: label for category, label in CATEGORY_LABELS.items()},
            statuses={
                "awaiting_inventory": config.status_awaiting_inventory,
                "consolidation": config.status_consolidation,
                "urgent": config.status_urgent,
                "pickup_points": config.status_pickup_points,
                "regular": ", ".join(config.status_regular),
                "self_pickup": config.status_self_pickup,
                "preparing": config.status_preparing,
                "transmit": config.status_transmit,
                "awaiting_pickup": config.status_awaiting_pickup,
                "note": config.note_title,
            },
            voice_examples=list(HelpText().examples),
        )

    def store_readiness(self) -> Readiness:
        """Whether this context's store is connected, and whether writes reach it."""
        context = self.context
        ready = context.providers.store is not None
        name = "TEVA_KONIMBO_MOCK_TOKEN" if context.store_kind == "mock" else "TEVA_KONIMBO_TOKEN"
        # writes: whether a write reaches the store. Never in safe mode (kept in its database),
        # in normal mode when it is one of the modes, or alone with TEVA_KONIMBO_WRITES.
        return Readiness(
            ready=ready, missing=[] if ready else [name], writes=not context.store_dry_run
        )

    def sync_view(self) -> SyncView:
        store = self.context.providers.store
        with self.context.db.session() as session:
            runs = session.scalars(
                select(SyncRun)
                .where(SyncRun.kind == "konimbo.import")
                .order_by(SyncRun.started_at.desc())
                .limit(RECENT_RUNS)
            ).all()

            def jobs(state: JobState) -> list[Job]:
                return list(
                    session.scalars(
                        select(Job)
                        .where(Job.state == state)
                        .order_by(Job.created_at.desc())
                        .limit(LISTED_JOBS)
                    )
                )

            pending = session.scalar(
                select(func.count(Job.id)).where(Job.state.in_(ACTIVE_JOB_STATES))
            )
            return SyncView(
                runs=[run_view(row) for row in runs],
                failed_jobs=[job_view(job) for job in jobs(JobState.FAILED)],
                uncertain_jobs=[job_view(job) for job in jobs(JobState.UNCERTAIN)],
                pending_jobs=pending or 0,
                konimbo_requests_left=store.requests_left if store is not None else None,
            )

    def run_sync(self) -> SyncRunView:
        return run_view(self.sync.run())

    # Settings.

    def settings(self) -> SettingsView:
        context = self.context
        config = context.config()
        in_use = {
            *config.category_statuses,
            config.status_preparing,
            config.status_transmit,
            config.status_awaiting_pickup,
            config.note_title,
        }
        with context.db.session() as session:
            rows = session.scalars(
                select(StatusOption).order_by(StatusOption.orders_seen.desc(), StatusOption.title)
            ).all()
            options = [
                StatusOptionView(
                    title=row.title, orders_seen=row.orders_seen, in_use=row.title in in_use
                )
                for row in rows
            ]
        updated = context.runtime.updated()
        return SettingsView(
            config=config,
            defaults=context.runtime.defaults,
            updated_at=updated[0].isoformat() if updated else None,
            updated_by=updated[1] if updated else None,
            status_options=options,
        )

    def update_settings(self, actor: Principal, changes: dict[str, Any]) -> SettingsView:
        if not actor.admin:
            raise ServiceError("admin_required")
        context = self.context
        unknown = set(changes) - set(WarehouseConfig.model_fields)
        if unknown:
            raise ServiceError("settings_invalid")
        now = context.now()
        context.runtime.update(changes, actor=actor.id, now=now)
        with context.db.session(write=True) as session:
            audit(session, "settings.updated", actor=actor.id, now=now, fields=sorted(changes))
        context.events.queue_changed()
        return self.settings()

    def discover_statuses(self, actor: Principal) -> SettingsView:
        if not actor.admin:
            raise ServiceError("admin_required")
        if self.context.providers.store is None:
            raise ServiceError("konimbo_not_configured")
        self.sync.discover_statuses()
        return self.settings()

    def printers(self, actor: Principal, credentials: PrintCredentials) -> list[dict[str, Any]]:
        printer = self.context.providers.printer
        if printer is None:
            raise ServiceError("printer_not_configured")
        try:
            return printer.printers(credentials)
        except ProviderError as error:
            raise ServiceError(error.code) from None
