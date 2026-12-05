"""Warehouse settings that the office changes at run time: Konimbo status names and rules.

The environment gives the defaults; an admin changes them on the settings screen and they are
stored in the database, so a change takes effect without a deploy. Konimbo has no endpoint
that lists its order statuses, so the screen offers the status names seen in recent orders.

The packing stages are the office's lists in Konimbo's admin. Each is a status; the stages
that share a status (pickup points, home courier and self pickup are all "הזמנה חדשה") are told
apart by a piece of the shipping method's title, which is what the admin's search box finds,
and some take paid orders only. Konimbo's API filters by status and payment status but has no
search, so the shipping text is matched here.
"""

import re
import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator
from sqlalchemy import select

from ..core.config import DEFAULT_SHIPPING_RULES, Settings, ShippingRule, split_list
from ..domain.enums import Category, ShippingProfile
from ..domain.errors import ServiceError
from ..domain.hebrew.text import normalize
from ..persistence.database import Database
from ..persistence.models import RuntimeSetting

SETTINGS_KEY = "warehouse"
DEFAULT_SHIPMENT_PATTERN = (
    r"(?i)(?:cargo|קארגו|קרגו|משלוח|shipment|tracking|מעקב)\D{0,30}?(\d{6,12})"
)


# Demo mode only, when unset: the status that sends an order to Cargo, and the label printer.
DEMO_TRANSMIT_STATUS = "הועבר ל-Cargo"
DEMO_PRINTER_ID = "demo-label"

# Settings saved before the stages were told apart by the shipping method. A value still at its
# old default moves to the new one; a value an admin chose stays.
STAGES_FIELD = "status_self_pickup"
OLD_DEFAULTS: dict[str, object] = {
    "status_urgent": "מיוחדים דחופים",
    "status_pickup_points": "נקודות איסוף",
    "paid_statuses": [],
}
# Only these stages are told apart from others of their status by a shipping text.
MATCH_FIELDS = {
    Category.PICKUP_POINTS: "match_pickup_points",
    Category.REGULAR: "match_regular",
    Category.SELF_PICKUP: "match_self_pickup",
}
ONE_PURPOSE = "כל סטטוס בקונימבו משמש למטרה אחת בלבד."


@dataclass(frozen=True, slots=True)
class Stage:
    """One of the office's lists in Konimbo's admin: the orders in these statuses whose
    shipping method's title holds ``match`` (any, when empty), paid ones only when
    ``paid_only``."""

    category: Category
    statuses: tuple[str, ...]
    match: str = ""
    paid_only: bool = False

    def takes(self, shipping_title: str | None) -> bool:
        return not self.match or normalize(self.match) in normalize(shipping_title or "")


@dataclass(frozen=True, slots=True)
class Listing:
    """One listing the import reads from Konimbo: the orders in a status, only those with a
    payment status when set. ``own`` marks the warehouse's own statuses (packing started, sent
    to Cargo), read only for the orders it is working on."""

    status: str
    payment_status: str | None = None
    own: bool = False


class WarehouseConfig(BaseModel):
    """Everything here is safe to show to any signed-in employee."""

    status_awaiting_inventory: str = Field(min_length=1, max_length=200)
    status_consolidation: str = Field(min_length=1, max_length=200)
    status_urgent: str = Field(min_length=1, max_length=200)
    status_pickup_points: str = Field(min_length=1, max_length=200)
    status_regular: list[str] = Field(min_length=1, max_length=10)
    status_self_pickup: str = Field(min_length=1, max_length=200)
    # A piece of the shipping method's title that marks the stage among the orders of its
    # status (Konimbo's admin search). Empty: every order of the status.
    match_pickup_points: str = Field(default="", max_length=200)
    match_regular: str = Field(default="", max_length=200)
    match_self_pickup: str = Field(default="", max_length=200)
    # Optional: set when packing starts, so the office sees the warehouse has the order.
    status_preparing: str = Field(default="", max_length=200)
    # The status whose change makes Konimbo's Cargo integration send the order to Cargo. It
    # may be the awaiting pickup status itself.
    status_transmit: str = Field(default="", max_length=200)
    # When to set it: when packing starts (the label is ready when packing ends), when packing
    # ends, or never (the office keeps doing it).
    transmit_on: Literal["claim", "complete", "off"] = "complete"
    status_awaiting_pickup: str = Field(min_length=1, max_length=200)
    note_title: str = Field(min_length=1, max_length=200)
    paid_statuses: list[str] = Field(default_factory=list, max_length=20)
    # The stages that take paid orders only: an unpaid order of such a stage is not imported.
    paid_categories: list[Category] = Field(default_factory=list, max_length=len(Category))
    failed_payment_statuses: list[str] = Field(default_factory=list, max_length=20)
    # konimbo: Konimbo's integration creates the shipment; the service finds its number.
    # cargo: the service creates the shipment through Cargo's API itself.
    shipment_source: Literal["konimbo", "cargo"] = "konimbo"
    shipment_number_pattern: str = Field(default=DEFAULT_SHIPMENT_PATTERN, max_length=300)
    shipping_rules: list[ShippingRule] = Field(
        default_factory=lambda: list(DEFAULT_SHIPPING_RULES), max_length=30
    )
    auto_print: bool = False
    require_label_print: bool = True
    label_printer_id: str = Field(default="", max_length=128)

    @field_validator(
        "status_regular",
        "paid_statuses",
        "paid_categories",
        "failed_payment_statuses",
        mode="before",
    )
    @classmethod
    def split(cls, value: object) -> object:
        return list(split_list(value)) if isinstance(value, str) else value

    @field_validator(
        "status_awaiting_inventory",
        "status_consolidation",
        "status_urgent",
        "status_pickup_points",
        "status_self_pickup",
        "match_pickup_points",
        "match_regular",
        "match_self_pickup",
    )
    @classmethod
    def trimmed(cls, value: str) -> str:
        return value.strip()

    @field_validator("status_regular", "paid_categories")
    @classmethod
    def unique(cls, value: list[Any]) -> list[Any]:
        return list(dict.fromkeys(_trim(item) for item in value))

    @field_validator("shipment_number_pattern")
    @classmethod
    def pattern(cls, value: str) -> str:
        try:
            compiled = re.compile(value)
        except re.error:
            raise ValueError("תבנית מספר המשלוח אינה ביטוי תקין.") from None
        if compiled.groups < 1:
            raise ValueError("בתבנית מספר המשלוח צריך קבוצה אחת סביב המספר.")
        return value

    @model_validator(mode="after")
    def distinct(self) -> WarehouseConfig:
        categories = self.category_statuses
        if any(not name for name in categories):
            raise ValueError("לכל שלב צריך סטטוס בקונימבו.")
        self._stages_apart()
        names = [*categories, self.status_awaiting_pickup.strip()]
        if not names[-1] or names[-1] in categories:
            raise ValueError(ONE_PURPOSE)
        if self.note_title.strip() in {*names, self.status_preparing, self.status_transmit}:
            raise ValueError(
                "כותרת הערת המחסן לא יכולה להיות סטטוס של הזמנה, אחרת כל הערה תעביר את ההזמנה."
            )
        if self.transmits_at_pickup and self.transmit_on == "claim":
            raise ValueError(
                "כשהסטטוס 'ממתין לאיסוף' הוא גם זה ששולח ל-Cargo, הוא נכתב בסיום האריזה "
                "ולא בתחילתה."
            )
        if self.status_preparing and self.status_preparing in names:
            raise ValueError("סטטוס ההכנה לא יכול להיות סטטוס של שלב או של המתנה לאיסוף.")
        if self.status_transmit and self.status_transmit in categories:
            raise ValueError("הסטטוס ששולח ל-Cargo לא יכול להיות סטטוס של שלב.")
        return self

    def _stages_apart(self) -> None:
        """Stages that share a status are told apart by their shipping texts: each different,
        and only the last of them may take every order of the status (no text)."""
        sharing: dict[str, list[Stage]] = {}
        for stage in self.stages:
            for status in stage.statuses:
                sharing.setdefault(status, []).append(stage)
        for stages in sharing.values():
            if len(stages) < 2:
                continue
            if any(stage.category not in MATCH_FIELDS for stage in stages):
                raise ValueError(ONE_PURPOSE)
            texts = [normalize(stage.match) for stage in stages]
            if "" in texts[:-1] or len(set(texts)) != len(texts):
                raise ValueError(
                    "שלבים עם אותו סטטוס צריכים טקסט שונה משיטת המשלוח, ורק האחרון מביניהם "
                    "יכול להישאר בלי טקסט."
                )

    @classmethod
    def from_settings(cls, settings: Settings) -> WarehouseConfig:
        demo = settings.mode == "demo"
        return cls(
            status_awaiting_inventory=settings.konimbo_status_awaiting_inventory,
            status_consolidation=settings.konimbo_status_consolidation,
            status_urgent=settings.konimbo_status_urgent,
            status_pickup_points=settings.konimbo_status_pickup_points,
            status_regular=list(split_list(settings.konimbo_status_regular)),
            status_self_pickup=settings.konimbo_status_self_pickup,
            match_pickup_points=settings.konimbo_match_pickup_points,
            match_regular=settings.konimbo_match_regular,
            match_self_pickup=settings.konimbo_match_self_pickup,
            status_preparing=settings.konimbo_status_preparing,
            status_transmit=settings.konimbo_status_transmit
            or (DEMO_TRANSMIT_STATUS if demo else ""),
            transmit_on=settings.transmit_on,
            status_awaiting_pickup=settings.konimbo_status_awaiting_pickup,
            note_title=settings.konimbo_note_title,
            paid_statuses=list(split_list(settings.konimbo_paid_statuses)),
            paid_categories=[
                Category(item) for item in split_list(settings.konimbo_paid_categories)
            ],
            failed_payment_statuses=list(split_list(settings.konimbo_failed_payment_statuses)),
            shipment_source=settings.shipment_source,
            shipment_number_pattern=settings.shipment_number_pattern,
            shipping_rules=list(settings.shipping_rules),
            auto_print=settings.auto_print,
            require_label_print=settings.require_label_print,
            label_printer_id=settings.label_printer_id or (DEMO_PRINTER_ID if demo else ""),
        )

    # Derived lookups.

    @property
    def stages(self) -> tuple[Stage, ...]:
        """The office's lists in Konimbo's admin, in the order the office works through them."""
        paid = set(self.paid_categories) if self.paid_statuses else set()

        def stage(category: Category, statuses: list[str], match: str = "") -> Stage:
            return Stage(category, tuple(statuses), match, category in paid)

        return (
            stage(Category.AWAITING_INVENTORY, [self.status_awaiting_inventory]),
            stage(Category.CONSOLIDATION, [self.status_consolidation]),
            stage(Category.URGENT, [self.status_urgent]),
            stage(Category.PICKUP_POINTS, [self.status_pickup_points], self.match_pickup_points),
            stage(Category.REGULAR, self.status_regular, self.match_regular),
            stage(Category.SELF_PICKUP, [self.status_self_pickup], self.match_self_pickup),
        )

    @property
    def category_statuses(self) -> tuple[str, ...]:
        """Every status a stage reads, once each, in the stages' order."""
        return tuple(dict.fromkeys(status for stage in self.stages for status in stage.statuses))

    def stage_of(
        self, status: str | None, shipping_title: str | None, payment_status: str | None
    ) -> Category | None:
        """The stage an order is in, as the office's lists would show it: the first stage of
        its status whose shipping text its shipping method holds and, for a stage of paid
        orders only, with a paid status. ``None``: in none of them."""
        for stage in self.stages:
            if status not in stage.statuses or not stage.takes(shipping_title):
                continue
            if stage.paid_only and (payment_status or "") not in self.paid_statuses:
                continue
            return stage.category
        return None

    def unmatched_shipping(self, status: str | None, shipping_title: str | None) -> bool:
        """In a stage's status, but no stage of that status takes its shipping method: an order
        none of the office's lists shows (a shipping method the texts do not name)."""
        stages = [stage for stage in self.stages if status in stage.statuses]
        return bool(stages) and not any(stage.takes(shipping_title) for stage in stages)

    @property
    def listings(self) -> tuple[Listing, ...]:
        """What the import reads: each stage status once (only its paid orders when every stage
        of the status takes paid orders only), then the warehouse's own statuses."""
        result: list[Listing] = []
        for status in self.category_statuses:
            stages = [stage for stage in self.stages if status in stage.statuses]
            if all(stage.paid_only for stage in stages):
                result.extend(Listing(status, paid) for paid in self.paid_statuses)
            else:
                result.append(Listing(status))
        read = set(self.category_statuses)
        for extra in (self.status_preparing, self.status_transmit):
            if extra and extra not in read and extra != self.status_awaiting_pickup:
                read.add(extra)
                result.append(Listing(extra, own=True))
        return tuple(result)

    @property
    def transmits_at_pickup(self) -> bool:
        """The awaiting pickup status is also the one that sends the order to Cargo."""
        return bool(self.status_transmit) and self.status_transmit == self.status_awaiting_pickup

    @property
    def transmit_status(self) -> str | None:
        """The status the service sets to send the order to Cargo, apart from the final one."""
        if not self.status_transmit or self.transmit_on == "off" or self.transmits_at_pickup:
            return None
        return self.status_transmit

    @property
    def own_statuses(self) -> frozenset[str]:
        """Statuses the service itself sets while the order is still the warehouse's."""
        return frozenset(
            status
            for status in (self.status_preparing, self.status_transmit)
            if status and status != self.status_awaiting_pickup
        )

    def holds(
        self, status: str | None, shipping_title: str | None, payment_status: str | None
    ) -> bool:
        """Whether an order in Konimbo is the warehouse's to work on: in one of the office's
        stages, or in a status the service itself set while packing it. One the office
        cancelled, or whose payment no longer qualifies for its stage, is not."""
        return (
            self.stage_of(status, shipping_title, payment_status) is not None
            or status in self.own_statuses
        )

    def shipment_numbers(self, text: str) -> list[str]:
        return [match.group(1) for match in re.finditer(self.shipment_number_pattern, text)]

    def shipping_profile(self, category: Category, shipping_title: str | None) -> ShippingProfile:
        title = normalize(shipping_title or "")
        for rule in self.shipping_rules:
            if rule.category is not None and rule.category is not category:
                continue
            if rule.match is not None and normalize(rule.match) not in title:
                continue
            return rule.profile
        return ShippingProfile.EXPRESS


class RuntimeConfig:
    """Reads the warehouse settings once and again whenever an admin saves them."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db
        self._lock = threading.Lock()
        self._cached: WarehouseConfig | None = None
        self.defaults = WarehouseConfig.from_settings(settings)

    def current(self) -> WarehouseConfig:
        with self._lock:
            if self._cached is not None:
                return self._cached
        with self.db.session() as session:
            row = session.get(RuntimeSetting, SETTINGS_KEY)
            stored = dict(row.value) if row is not None else {}
        merged = {**self.defaults.model_dump(), **upgraded(stored, self.defaults)}
        try:
            config = WarehouseConfig.model_validate(merged)
        except ValidationError:
            # A stored value no longer validates (for example after an upgrade): use defaults.
            config = self.defaults
        with self._lock:
            self._cached = config
        return config

    def update(self, changes: dict[str, Any], *, actor: str, now: datetime) -> WarehouseConfig:
        merged = {**self.current().model_dump(), **changes}
        try:
            config = WarehouseConfig.model_validate(merged)
        except ValidationError as error:
            first = error.errors()[0]
            raise ServiceError("settings_invalid", message=_message(first)) from None
        stored = config.model_dump(mode="json")
        with self.db.session(write=True) as session:
            row = session.get(RuntimeSetting, SETTINGS_KEY, with_for_update=True)
            if row is None:
                session.add(
                    RuntimeSetting(key=SETTINGS_KEY, value=stored, updated_at=now, updated_by=actor)
                )
            else:
                row.value = stored
                row.updated_at = now
                row.updated_by = actor
        with self._lock:
            self._cached = config
        return config

    def updated(self) -> tuple[datetime, str] | None:
        with self.db.session() as session:
            row = session.scalars(
                select(RuntimeSetting).where(RuntimeSetting.key == SETTINGS_KEY)
            ).one_or_none()
            return (row.updated_at, row.updated_by) if row is not None else None


def upgraded(stored: dict[str, Any], defaults: WarehouseConfig) -> dict[str, Any]:
    """Settings saved before the stages were told apart by the shipping method, brought up to
    date: a value still at its old default takes the new one, and a stage whose status no other
    stage shares keeps taking every order of it (no shipping text), as it did."""
    if not stored or STAGES_FIELD in stored:
        return stored
    result = dict(stored)
    for key, old in OLD_DEFAULTS.items():
        if result.get(key) == old:
            result[key] = getattr(defaults, key)
    merged = {**defaults.model_dump(), **result}
    statuses: dict[Category, list[str]] = {
        Category.AWAITING_INVENTORY: [merged["status_awaiting_inventory"]],
        Category.CONSOLIDATION: [merged["status_consolidation"]],
        Category.URGENT: [merged["status_urgent"]],
        Category.PICKUP_POINTS: [merged["status_pickup_points"]],
        Category.REGULAR: list(merged["status_regular"]),
        Category.SELF_PICKUP: [merged["status_self_pickup"]],
    }
    for category, field in MATCH_FIELDS.items():
        others = {
            status for other, names in statuses.items() if other is not category for status in names
        }
        if not others.intersection(statuses[category]):
            result[field] = ""
    return result


def _trim(item: Any) -> Any:
    # A stage (a string enum) stays itself.
    return item if isinstance(item, Category) or not isinstance(item, str) else item.strip()


def _message(error: Any) -> str:
    text = str(error.get("msg", ""))
    if text.startswith("Value error, "):
        text = text.removeprefix("Value error, ")
    return f"ההגדרות לא נשמרו: {text}"
