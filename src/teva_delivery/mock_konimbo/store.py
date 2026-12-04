"""The mock store's state: invented orders in Konimbo's JSON shape, kept in one JSON file.

Every operation reads, changes and writes the file under an exclusive lock, so the server and
the command line (``python -m teva_delivery.mock_konimbo add``) can change it side by side.
"""

import fcntl
import json
import os
import random
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..core.clock import Clock, utc_now
from ..domain.mock_orders import MockOrderOptions
from ..providers.demo import (
    BOX,
    HOME,
    PRODUCTS,
    SELF_PICKUP,
    cargo_comment,
    catalog_items,
    demo_orders,
    store_order,
)

# The store's status options. A status written with one of these titles changes the order's
# state; any other title (the warehouse note title) only adds a line to its history.
DEFAULT_STATUSES = (
    "הזמנה חדשה",
    "משלוחים דחופים/מיוחדים",
    "איחוד הזמנות",
    "ממתין למלאי",
    "בהכנה במחסן",
    "נשלח ל-Cargo",
    "ממתין לאיסוף",
    "נשלח",
    "בוטל",
)
# The statuses whose change makes the (simulated) Cargo integration send the order.
DEFAULT_CARGO_STATUSES = ("נשלח ל-Cargo", "ממתין לאיסוף")
CARGO_USERNAME = "Cargo"
FIRST_GENERATED = 30_001
FIRST_SHIPMENT = 51_000_001
PER_PAGE = 20

# Invented customers: (name, phone, e-mail, address).
CUSTOMERS: tuple[tuple[str, str, str, str], ...] = (
    ("אביגיל רוזן", "050-0000101", "avigail@example.com", "האלון 4, כפר סבא"),
    ("בני אדלר", "052-0000102", "beni@example.com", "הירקון 21, תל אביב"),
    ("גלית נחום", "054-0000103", "galit@example.com", "הזית 9, נתניה"),
    ("דוד שגיא", "053-0000104", "david@example.com", "בן גוריון 77, הרצליה"),
    ("הדס מור", "058-0000105", "hadas@example.com", "השקד 3, רחובות"),
    ("ויקטוריה לב", "050-0000106", "victoria@example.com", "הנשיא 15, חיפה"),
    ("זיו קרמר", "052-0000107", "ziv@example.com", "המעיין 6, ירושלים"),
    ("חן אלמוג", "054-0000108", "chen@example.com", "התאנה 11, אשדוד"),
    ("טל יוסף", "053-0000109", "tal@example.com", "הפרחים 2, עפולה"),
    ("יעל דנינו", "058-0000110", "yael@example.com", "הגליל 30, כרמיאל"),
)
PACKING_NOTES = (
    "בבקשה לעטוף באריזת מתנה",
    "בלי שקית ניילון בבקשה",
    "לצרף כרטיס ברכה: מזל טוב!",
    "לשים את הסבונים בשקית נפרדת",
)
DELIVERY_NOTES = ("להשאיר ליד הדלת", "להתקשר לפני ההגעה", "קומה 3, אין מעלית")
# A reset with options gives each new order a customer of its own, made from these, so only
# the duplicates it was asked for share a phone.
FIRST_NAMES = ("אורי", "בתיה", "גיל", "דנה", "הילה", "ורד", "זהבה", "חיים", "טליה", "יונתן")
LAST_NAMES = ("אברהם", "ברק", "גולן", "דהן", "הררי", "וייס", "זילבר", "חזן", "טל", "ירון")
STREETS = ("הרצל", "ויצמן", "הגפן", "הנרקיס", "ז'בוטינסקי", "הדקל", "השלום", "רוטשילד")
CITIES = ("פתח תקווה", "ראשון לציון", "חולון", "רעננה", "מודיעין", "באר שבע", "טבריה")
# (status, shipping, weight): what a new order looks like, by stage. Pickup points, home
# courier and self pickup share the new order status, told apart by the shipping method.
KINDS: tuple[tuple[str, str, int], ...] = (
    ("הזמנה חדשה", HOME, 6),
    ("הזמנה חדשה", SELF_PICKUP, 1),
    ("משלוחים דחופים/מיוחדים", HOME, 2),
    ("הזמנה חדשה", BOX, 2),
    ("איחוד הזמנות", HOME, 1),
)


@dataclass(frozen=True)
class MockOptions:
    statuses: tuple[str, ...] = DEFAULT_STATUSES
    cargo_statuses: tuple[str, ...] = DEFAULT_CARGO_STATUSES
    per_page: int = PER_PAGE


@dataclass(frozen=True)
class Page:
    orders: list[dict[str, Any]] = field(default_factory=list)
    has_next: bool = False


def _when(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _created(order: dict[str, Any]) -> datetime:
    return datetime.fromisoformat(order["created_at"])


def _customer(index: int, rng: random.Random) -> tuple[str, str, str, str]:
    """An invented customer of its own for the ``index``-th new order: (name, phone, e-mail,
    address). The phone and e-mail come from the index, so no two are the same."""
    name = f"{rng.choice(FIRST_NAMES)} {rng.choice(LAST_NAMES)}"
    address = f"{rng.choice(STREETS)} {rng.randint(1, 120)}, {rng.choice(CITIES)}"
    return name, f"055-{index + 1:07d}", f"customer{index + 1}@example.com", address


class MockStore:
    def __init__(
        self, path: Path, *, clock: Clock = utc_now, options: MockOptions | None = None
    ) -> None:
        self.path = path
        self.clock = clock
        self.options = options or MockOptions()

    # The file.

    @contextmanager
    def _state(self, *, write: bool) -> Iterator[dict[str, Any]]:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path.with_name(self.path.name + ".lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                state = self._load()
                yield state
                if write:
                    self._save(state)
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _load(self) -> dict[str, Any]:
        try:
            with open(self.path, encoding="utf-8") as handle:
                state: dict[str, Any] = json.load(handle)
        except FileNotFoundError:
            state = {}
        state.setdefault("orders", {})
        state.setdefault("next_order", FIRST_GENERATED)
        state.setdefault("next_shipment", FIRST_SHIPMENT)
        return state

    def _save(self, state: dict[str, Any]) -> None:
        handle, temporary = tempfile.mkstemp(dir=self.path.parent, prefix=".konimbo-mock-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as output:
                json.dump(state, output, ensure_ascii=False, indent=1)
            os.replace(temporary, self.path)
        except BaseException:
            Path(temporary).unlink(missing_ok=True)
            raise

    # Setting up.

    def exists(self) -> bool:
        return self.path.exists()

    def reset(self, extra: int = 0, *, seed: int | None = None) -> list[str]:
        """Start over with the demo orders (20001 and up) and ``extra`` new ones."""
        with self._state(write=True) as state:
            state.clear()
            state.update(
                orders=demo_orders(self.clock()),
                next_order=FIRST_GENERATED,
                next_shipment=FIRST_SHIPMENT,
            )
            # Invented test orders, not security: any generator will do.
            self._generate(state, extra, None, random.Random(seed))  # noqa: S311
            return list(state["orders"])

    def reset_with(self, options: MockOrderOptions) -> list[str]:
        """Start over as ``options`` say: the demo orders or none, then new orders of each kind,
        a customer of their own each, and the duplicates asked for."""
        # Invented test orders, not security: any generator will do.
        rng = random.Random(options.seed)  # noqa: S311
        statuses = options.statuses
        plan = (
            [(statuses.regular, HOME)] * options.regular
            + [(statuses.self_pickup, SELF_PICKUP)] * options.self_pickup
            + [(statuses.urgent, HOME)] * options.urgent
            + [(statuses.pickup_points, BOX)] * options.pickup_points
            + [(statuses.consolidation, HOME)] * options.consolidation
            + [(statuses.awaiting_inventory, HOME)] * options.awaiting_inventory
        )
        rng.shuffle(plan)
        now = self.clock()
        with self._state(write=True) as state:
            state.clear()
            state.update(
                orders=demo_orders(now) if options.demo_orders else {},
                next_order=FIRST_GENERATED,
                next_shipment=FIRST_SHIPMENT,
            )
            made: list[dict[str, Any]] = []
            for index, (status, shipping) in enumerate(plan):
                items = tuple(
                    (item, rng.randint(1, options.max_quantity))
                    for item in rng.sample(
                        sorted(PRODUCTS),
                        min(rng.randint(options.min_items, options.max_items), len(PRODUCTS)),
                    )
                )
                notes = []
                if rng.random() * 100 < options.packing_notes:
                    notes.append(rng.choice(PACKING_NOTES))
                if rng.random() * 100 < options.delivery_notes:
                    notes.append(rng.choice(DELIVERY_NOTES))
                if status == statuses.consolidation:
                    notes.append("לצרף את ההזמנה הקודמת של הלקוח")
                order = self._place(
                    state,
                    now - timedelta(minutes=rng.randint(10, 90)),
                    status,
                    _customer(index, rng),
                    ". ".join(notes),
                    shipping,
                    items,
                )
                made.append(order)
            for original in rng.sample(made, options.duplicates):
                # The customer placed the same order again a few minutes later.
                self._place(
                    state,
                    _created(original) + timedelta(minutes=rng.randint(1, 9)),
                    original["status_option_title"],
                    (original["name"], original["phone"], original["email"], original["address"]),
                    original["note"],
                    original["shipping"]["title"],
                    tuple((str(item["id"]), int(item["quantity"])) for item in original["items"]),
                )
            return list(state["orders"])

    def _place(
        self,
        state: dict[str, Any],
        created: datetime,
        status: str,
        customer: tuple[str, str, str, str],
        note: str,
        shipping: str,
        items: tuple[tuple[str, int], ...],
    ) -> dict[str, Any]:
        number = int(state["next_order"])
        state["next_order"] = number + 1
        order = store_order(number, created, status, "שולם", customer, note, shipping, items)
        state["orders"][str(number)] = order
        return order

    def add(
        self,
        count: int = 1,
        *,
        status: str | None = None,
        seed: int | None = None,
        shipping: str | None = None,
        payment: str = "שולם",
        age: timedelta | None = None,
        customer: tuple[str, str, str, str] | None = None,
    ) -> list[str]:
        """New orders from invented customers, as if they were just placed on the site (or
        ``age`` ago), with the status, shipping method, payment status and customer given."""
        with self._state(write=True) as state:
            return self._generate(
                state,
                count,
                status,
                random.Random(seed),  # noqa: S311
                shipping=shipping,
                payment=payment,
                age=age,
                customer=customer,
            )

    def _generate(
        self,
        state: dict[str, Any],
        count: int,
        status: str | None,
        rng: random.Random,
        *,
        shipping: str | None = None,
        payment: str = "שולם",
        age: timedelta | None = None,
        customer: tuple[str, str, str, str] | None = None,
    ) -> list[str]:
        now = self.clock()
        added: list[str] = []
        for _ in range(count):
            kind_status, kind_shipping, _weight = rng.choices(
                KINDS, weights=[kind[2] for kind in KINDS]
            )[0]
            items = tuple(
                (item, rng.choice((1, 1, 1, 2, 3)))
                for item in rng.sample(sorted(PRODUCTS), rng.randint(1, 4))
            )
            notes = []
            if rng.random() < 0.4:
                notes.append(rng.choice(PACKING_NOTES))
            if rng.random() < 0.3:
                notes.append(rng.choice(DELIVERY_NOTES))
            if kind_status == "איחוד הזמנות":
                notes.append("לצרף את ההזמנה הקודמת של הלקוח")
            number = int(state["next_order"])
            state["next_order"] = number + 1
            order = store_order(
                number,
                now - (age if age is not None else timedelta(minutes=rng.randint(1, 90))),
                status or kind_status,
                payment,
                customer or rng.choice(CUSTOMERS),
                ". ".join(notes),
                shipping or kind_shipping,
                items,
            )
            state["orders"][str(number)] = order
            added.append(str(number))
        return added

    # What the API reads and writes.

    def orders(
        self,
        status: str | None,
        created_min: datetime | None,
        page: int,
        payment_status: str | None = None,
    ) -> Page:
        with self._state(write=False) as state:
            found = [
                order
                for order in state["orders"].values()
                if (status is None or order["status_option_title"] == status)
                and (created_min is None or _created(order) >= created_min)
                and (payment_status is None or order["payment_status"] == payment_status)
            ]
        found.sort(key=lambda order: int(order["id"]))
        size = self.options.per_page
        start = (page - 1) * size
        return Page(orders=found[start : start + size], has_next=len(found) > start + size)

    def order(self, order_id: str) -> dict[str, Any] | None:
        with self._state(write=False) as state:
            order: dict[str, Any] | None = state["orders"].get(order_id)
            return order

    def append_statuses(
        self, order_id: str, statuses: list[dict[str, str]]
    ) -> dict[str, Any] | None:
        """Konimbo's ``PUT /orders/{id}`` with statuses: append each one to the history."""
        with self._state(write=True) as state:
            order: dict[str, Any] | None = state["orders"].get(order_id)
            if order is None:
                return None
            now = _when(self.clock())
            history: list[dict[str, Any]] = order["statuses"]
            for status in statuses:
                title = status["status_option_title"]
                history.append(
                    {
                        "status_option_title": title,
                        "username": status.get("username", ""),
                        "comment": status.get("comment", ""),
                        "created_at": now,
                    }
                )
                if title in self.options.statuses:
                    order["status_option_title"] = title
                sent = any(entry.get("username") == CARGO_USERNAME for entry in history)
                ships = order["shipping"]["title"] != SELF_PICKUP
                if title in self.options.cargo_statuses and ships and not sent:
                    number = int(state["next_shipment"])
                    state["next_shipment"] = number + 1
                    history.append(
                        {
                            "status_option_title": title,
                            "username": CARGO_USERNAME,
                            "comment": cargo_comment(number),
                            "created_at": now,
                        }
                    )
            return order

    def item(self, item_id: str) -> dict[str, Any] | None:
        found = next((item for item in catalog_items() if str(item["id"]) == item_id), None)
        if found is None:
            return None
        # No pictures: the service takes only https picture links, and there are none here.
        return {**found, "images": []}

    def items(self, page: int) -> tuple[list[dict[str, Any]], bool, int]:
        """Konimbo's ``GET /items``: one page of the catalog with its stock, whether another
        page follows, and how many products there are in all."""
        found = catalog_items()
        size = self.options.per_page
        start = (page - 1) * size
        return found[start : start + size], len(found) > start + size, len(found)

    def summary(self) -> list[dict[str, Any]]:
        with self._state(write=False) as state:
            orders = list(state["orders"].values())
        orders.sort(key=lambda order: int(order["id"]))
        return orders
