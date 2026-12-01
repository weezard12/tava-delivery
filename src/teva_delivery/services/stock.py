"""The stock screen: the store's catalog and its stock, next to what the open orders need.

The catalog is read with Konimbo's documented product listing (``GET /items``, 20 products a
page), a few pages at a time, only while the request budget keeps room for the import and
the writes, so a large catalog is read over a few runs. Only the mode the screens serve
reads (safe and normal mode share one token). Nothing here writes to the store.

What is missing depends on what Konimbo's stock means, which its documentation does not say
(``WarehouseConfig.stock_counts_open_orders``): when the stock is the shelf count, an open
order still needs its units from it, so the missing units are what the open orders need
beyond the stock; when Konimbo already took each order off, they are how far the stock went
below zero.
"""

import logging
import threading
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from ..domain.enums import FulfillmentState, LineKind
from ..domain.errors import ProviderError
from ..domain.identity import SYSTEM_ACTOR
from ..domain.ports import OrderStore, StoreProduct
from ..persistence.models import Fulfillment, Line, Product, RuntimeSetting, SyncRun
from .context import Context
from .overview import run_view
from .sync import OPEN, Sync
from .views import StockProductView, StockReadView, StockVariantView, StockView

logger = logging.getLogger("teva_delivery.stock")

RUN_KIND = "konimbo.stock"
# Where the reading of the catalog has come to (a runtime setting).
STATE_KEY = "stock_read"
# Requests the reading leaves in the budget for the import, the writes and the pictures.
REQUEST_RESERVE = 20
PAGES_PER_RUN = 10
# A reading stops here (10,000 products), whatever the store's links say.
LAST_PAGE = 500


@dataclass(slots=True)
class ReadState:
    page: int | None = None  # the next page to read; None: no reading under way
    started_at: datetime | None = None
    completed_at: datetime | None = None
    read: int = 0
    total: int | None = None

    def value(self) -> dict[str, Any]:
        return {
            "page": self.page,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
            "read": self.read,
            "total": self.total,
        }

    @classmethod
    def of(cls, value: dict[str, Any] | None) -> ReadState:
        value = value or {}

        def moment(name: str) -> datetime | None:
            text = value.get(name)
            try:
                return datetime.fromisoformat(text) if isinstance(text, str) else None
            except ValueError:
                return None

        page = value.get("page")
        total = value.get("total")
        read = value.get("read")
        return cls(
            page=page if isinstance(page, int) and page >= 1 else None,
            started_at=moment("started_at"),
            completed_at=moment("completed_at"),
            read=read if isinstance(read, int) else 0,
            total=total if isinstance(total, int) else None,
        )


@dataclass(slots=True)
class Demand:
    """What the open orders still need of one product, or of one stock variant."""

    needed: int = 0
    reported_missing: int = 0
    fulfillments: set[int] = field(default_factory=set)
    awaiting: set[int] = field(default_factory=set)
    title: str | None = None
    sku: str | None = None


def shortfall(stock: int | None, needed: int, *, counts_open_orders: bool) -> int | None:
    """The units missing, or None when the stock is not known."""
    if stock is None:
        return None
    if counts_open_orders:
        return max(-stock, 0)
    return max(needed - stock, 0)


class Stock:
    def __init__(self, context: Context, sync: Sync) -> None:
        self.context = context
        self.sync = sync
        self._lock = threading.Lock()

    # Reading the catalog.

    def read(self) -> SyncRun | None:
        """Read the next pages of the catalog, as many as the budget allows. ``None`` when
        there is no store, the stock screen is off, or a reading is already running."""
        context = self.context
        store = context.providers.store
        if store is None or context.settings.stock_sync_minutes <= 0:
            return None
        if self.sync.store_conflict() is not None:
            # This database holds another store's orders: the import refuses it too.
            return None
        if not self._lock.acquire(blocking=False):
            return None
        try:
            return self._read(store)
        finally:
            self._lock.release()

    def _read(self, store: OrderStore) -> SyncRun:
        context = self.context
        started = context.now()
        pages = products = 0
        error: str | None = None
        try:
            with context.db.session() as session:
                state = self._state(session)
            if state.page is None:
                state = ReadState(page=1, started_at=started, completed_at=state.completed_at)
            while state.page is not None and pages < PAGES_PER_RUN:
                if store.requests_left <= REQUEST_RESERVE:
                    break
                result = store.list_products(state.page)
                pages += 1
                products += len(result.products)
                with context.db.session(write=True) as session:
                    self._save(session, result.products)
                    state.read += len(result.products)
                    state.total = result.total if result.total is not None else state.total
                    following = result.next_page if result.products else None
                    if following is not None and following <= LAST_PAGE:
                        state.page = following
                    else:
                        self._finish(session, state)
                    self._store_state(session, state)
        except ProviderError as failure:
            error = failure.code
            logger.warning(
                "The stock could not be read from Konimbo",
                extra={"event": {"code": failure.code, "pages": pages}},
            )
        except Exception as failure:
            error = "stock_read_failed"
            logger.error(
                "The stock could not be read from Konimbo",
                exc_info=failure,
                extra={"event": {"error": type(failure).__name__, "pages": pages}},
            )
        if error:
            outcome = "partial" if pages else "failed"
        else:
            outcome = "succeeded" if pages else "skipped"
        return self._record(started, outcome, error, pages, products)

    def _save(self, session: Session, products: tuple[StoreProduct, ...]) -> None:
        now = self.context.now()
        for found in products:
            row = session.get(Product, found.item_id)
            if row is None:
                row = Product(item_id=found.item_id, found=True)
                session.add(row)
            if found.title:
                row.title = found.title[:500]
            row.code = found.code
            row.quantity = found.quantity
            row.variants = [
                {"code": variant.code, "title": variant.title, "free": variant.free}
                for variant in found.variants
            ] or None
            row.visible = found.visible
            row.listed = True
            row.stock_read_at = now
        session.flush()

    def _finish(self, session: Session, state: ReadState) -> None:
        """A whole reading is done: a product it did not see has left the catalog."""
        begun = state.started_at or self.context.now()
        session.execute(
            update(Product)
            .where(
                Product.listed.is_(True),
                or_(Product.stock_read_at.is_(None), Product.stock_read_at < begun),
            )
            .values(listed=False)
        )
        state.page = None
        state.completed_at = self.context.now()

    def _state(self, session: Session) -> ReadState:
        row = session.get(RuntimeSetting, STATE_KEY)
        return ReadState.of(row.value if row is not None else None)

    def _store_state(self, session: Session, state: ReadState) -> None:
        row = session.get(RuntimeSetting, STATE_KEY)
        now = self.context.now()
        if row is None:
            session.add(
                RuntimeSetting(
                    key=STATE_KEY, value=state.value(), updated_at=now, updated_by=SYSTEM_ACTOR
                )
            )
        else:
            row.value = state.value()
            row.updated_at = now

    def _record(
        self, started: datetime, outcome: str, error: str | None, pages: int, products: int
    ) -> SyncRun:
        with self.context.db.session(write=True) as session:
            run = SyncRun(
                kind=RUN_KIND,
                started_at=started,
                finished_at=self.context.now(),
                outcome=outcome,
                error=error,
                counts={"pages": pages, "products": products},
            )
            session.add(run)
        logger.log(
            logging.INFO if outcome in ("succeeded", "skipped") else logging.WARNING,
            "The stock reading finished",
            extra={"event": {"outcome": outcome, "code": error, "pages": pages}},
        )
        return run

    # The screen.

    def view(self) -> StockView:
        context = self.context
        counts_open_orders = context.config().stock_counts_open_orders
        with context.db.session() as session:
            state = self._state(session)
            last = session.scalars(
                select(SyncRun)
                .where(SyncRun.kind == RUN_KIND)
                .order_by(SyncRun.started_at.desc(), SyncRun.id.desc())
                .limit(1)
            ).first()
            rows = session.execute(
                select(Line, Fulfillment.state)
                .join(Fulfillment, Fulfillment.id == Line.fulfillment_id)
                .where(Fulfillment.state.in_(list(OPEN)), Line.removed.is_(False))
            ).all()
            by_item: dict[str, Demand] = defaultdict(Demand)
            by_variant: dict[str, Demand] = defaultdict(Demand)
            awaiting_total: set[int] = set()
            for line, state_value in rows:
                awaiting = FulfillmentState(state_value) is FulfillmentState.AWAITING_INVENTORY
                if awaiting:
                    awaiting_total.add(line.fulfillment_id)
                if line.kind == LineKind.UPGRADE:
                    if line.sku:
                        _add(by_variant[line.sku], line, awaiting=awaiting)
                    continue
                key = line.item_id or (f"sku:{line.sku}" if line.sku else f"title:{line.title}")
                _add(by_item[key], line, awaiting=awaiting)
            wanted = [key for key in by_item if not key.startswith(("sku:", "title:"))]
            catalog = session.scalars(
                select(Product).where(
                    or_(Product.listed.is_(True), Product.item_id.in_(wanted or [""]))
                )
            ).all()
            last_run = run_view(last) if last is not None else None
        by_code = {row.code: row.item_id for row in catalog if row.code}
        # A line known only by its SKU joins the catalog product with that SKU.
        for key in [key for key in by_item if key.startswith("sku:")]:
            item_id = by_code.get(key[4:])
            if item_id is not None:
                _merge(by_item[item_id], by_item.pop(key))
        products = [
            self._product(row, by_item.pop(row.item_id, None), by_variant, counts_open_orders)
            for row in catalog
            if row.listed or row.item_id in by_item
        ]
        for key, demand in by_item.items():
            # Ordered, but not in the catalog as read so far.
            products.append(
                StockProductView(
                    item_id=None if key.startswith(("sku:", "title:")) else key,
                    title=demand.title or "מוצר",
                    code=demand.sku,
                    image_url=None,
                    quantity=None,
                    variants=[],
                    in_catalog=False,
                    visible=None,
                    needed=demand.needed,
                    orders=len(demand.fulfillments),
                    awaiting_orders=len(demand.awaiting),
                    reported_missing=demand.reported_missing,
                    missing=None,
                )
            )
        products.sort(
            key=lambda product: (
                -(product.missing or 0),
                -product.awaiting_orders,
                -product.needed,
                product.title,
            )
        )
        reads = context.providers.store is not None and context.settings.stock_sync_minutes > 0
        return StockView(
            can_read=reads,
            counts_open_orders=counts_open_orders,
            read=StockReadView(
                started_at=state.started_at,
                completed_at=state.completed_at,
                in_progress=state.page is not None,
                products_read=state.read,
                total=state.total,
                last_run=last_run,
            ),
            products=products,
            products_short=sum(1 for product in products if (product.missing or 0) > 0),
            units_missing=sum(product.missing or 0 for product in products),
            awaiting_orders=len(awaiting_total),
        )

    def _product(
        self,
        row: Product,
        demand: Demand | None,
        by_variant: dict[str, Demand],
        counts_open_orders: bool,
    ) -> StockProductView:
        demand = demand or Demand()
        variants: list[StockVariantView] = []
        for entry in row.variants or []:
            if not isinstance(entry, dict) or not isinstance(entry.get("code"), str):
                continue
            code = entry["code"]
            free = entry.get("free")
            free = free if isinstance(free, int) else None
            wanted = by_variant.get(code)
            needed = wanted.needed if wanted is not None else 0
            title = entry.get("title")
            variants.append(
                StockVariantView(
                    code=code,
                    title=title if isinstance(title, str) else None,
                    free=free,
                    needed=needed,
                    missing=shortfall(free, needed, counts_open_orders=counts_open_orders),
                )
            )
        if variants:
            # The stock is kept per variant: what is missing is the variants' missing units.
            known = [variant.missing for variant in variants if variant.missing is not None]
            missing = sum(known) if known else None
        else:
            missing = shortfall(row.quantity, demand.needed, counts_open_orders=counts_open_orders)
        if not row.listed:
            missing = None
        return StockProductView(
            item_id=row.item_id,
            title=row.title or demand.title or "מוצר",
            code=row.code or demand.sku,
            image_url=row.image_url,
            quantity=row.quantity if row.listed else None,
            variants=variants if row.listed else [],
            in_catalog=row.listed,
            visible=row.visible,
            needed=demand.needed,
            orders=len(demand.fulfillments),
            awaiting_orders=len(demand.awaiting),
            reported_missing=demand.reported_missing,
            missing=missing,
        )


def _add(demand: Demand, line: Line, *, awaiting: bool) -> None:
    demand.needed += max(line.required - line.confirmed, 0)
    demand.reported_missing += line.missing
    demand.fulfillments.add(line.fulfillment_id)
    if awaiting:
        demand.awaiting.add(line.fulfillment_id)
    demand.title = demand.title or line.title
    demand.sku = demand.sku or line.sku


def _merge(into: Demand, other: Demand) -> None:
    into.needed += other.needed
    into.reported_missing += other.reported_missing
    into.fulfillments |= other.fulfillments
    into.awaiting |= other.awaiting
    into.title = into.title or other.title
    into.sku = into.sku or other.sku
