"""What a reset of the mock Konimbo store makes: how many orders of each kind, and how.

The warehouse settings screen sends these (admins, the mock store only); the service passes
them to the mock store (``providers/mock_admin.py``), which makes the orders
(``mock_konimbo/store.py``). Nothing here reaches the real Konimbo.
"""

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_ORDERS = 300


class MockStatuses(BaseModel):
    """The status each kind of new order is placed in: the mock mode's category names."""

    model_config = ConfigDict(extra="forbid")

    regular: str = Field(default="הזמנה חדשה", min_length=1, max_length=200)
    self_pickup: str = Field(default="הזמנה חדשה", min_length=1, max_length=200)
    urgent: str = Field(default="משלוחים דחופים/מיוחדים", min_length=1, max_length=200)
    pickup_points: str = Field(default="הזמנה חדשה", min_length=1, max_length=200)
    consolidation: str = Field(default="איחוד הזמנות", min_length=1, max_length=200)
    awaiting_inventory: str = Field(default="ממתין למלאי", min_length=1, max_length=200)


class MockOrderOptions(BaseModel):
    """What a reset of the mock store makes. Every new order is paid and placed within the
    last hour and a half, by one of the invented customers."""

    model_config = ConfigDict(extra="forbid")

    # The fixed demo orders (20001 and up), which show every case the warehouse handles:
    # duplicates, a failed payment, a consolidation, self pickup.
    demo_orders: bool = True
    # How many new orders of each kind.
    regular: int = Field(default=10, ge=0, le=MAX_ORDERS)
    self_pickup: int = Field(default=2, ge=0, le=MAX_ORDERS)
    urgent: int = Field(default=3, ge=0, le=MAX_ORDERS)
    pickup_points: int = Field(default=3, ge=0, le=MAX_ORDERS)
    consolidation: int = Field(default=1, ge=0, le=MAX_ORDERS)
    awaiting_inventory: int = Field(default=0, ge=0, le=MAX_ORDERS)
    # Products per order, and the most units of one product.
    min_items: int = Field(default=1, ge=1, le=10)
    max_items: int = Field(default=4, ge=1, le=10)
    max_quantity: int = Field(default=3, ge=1, le=20)
    # The share of new orders, in percent, with a packing note and with a delivery note.
    packing_notes: int = Field(default=40, ge=0, le=100)
    delivery_notes: int = Field(default=30, ge=0, le=100)
    # New orders placed a second time by the same customer, with the same products.
    duplicates: int = Field(default=0, ge=0, le=50)
    # The same seed makes the same orders again.
    seed: int | None = Field(default=None, ge=0, le=2**31)
    statuses: MockStatuses = Field(default_factory=MockStatuses)

    @property
    def new_orders(self) -> int:
        return (
            self.regular
            + self.self_pickup
            + self.urgent
            + self.pickup_points
            + self.consolidation
            + self.awaiting_inventory
        )

    @model_validator(mode="after")
    def sensible(self) -> MockOrderOptions:
        if self.min_items > self.max_items:
            raise ValueError("min_items is more than max_items.")
        if self.new_orders > MAX_ORDERS:
            raise ValueError(f"At most {MAX_ORDERS} new orders.")
        if self.duplicates > self.new_orders:
            raise ValueError("More duplicates than new orders.")
        return self


class MockResetResult(BaseModel):
    orders: int = Field(ge=0)
    first: str | None = None
    last: str | None = None
