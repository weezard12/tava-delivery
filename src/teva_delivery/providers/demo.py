"""Demo providers: a small Konimbo store, Cargo and a label printer that live in memory.

Demo mode runs the whole flow with nothing leaving the process. The store keeps its orders in
Konimbo's own JSON shape and reads them with the real parser. It also plays Konimbo's Cargo
integration: when an order gets the status that sends it to Cargo, a status comment with a
shipment number appears in its history, as the real integration is expected to write it.
The customers are invented.
"""

import itertools
import threading
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

from ..core.clock import Clock
from ..domain.errors import ProviderError
from ..domain.ports import (
    CreatedShipment,
    PrintCredentials,
    PrintReceipt,
    ProductInfo,
    ProductPage,
    ShipmentRequest,
    ShipmentStatus,
    StoreOrder,
)
from ..services.warehouse_config import DEMO_PRINTER_ID, WarehouseConfig
from .konimbo import parse_order, parse_product

# Shipping methods as the store names them: the stages that share "הזמנה חדשה" are told apart by
# them (pickup points by "נקודות", home courier by "שליח", self pickup by its whole title).
SELF_PICKUP = "איסוף עצמי בתיאום מראש בלבד"
HOME = "שליח עד הבית"
BOX = "נקודות איסוף BOX"

PRODUCTS: dict[str, tuple[str, str]] = {
    "1001": ("סרום שפע לשיער 50 מ״ל", "SRM-50"),
    "1002": ("סבון זית טבעי", "SOAP-OLV"),
    "1003": ("קרם ידיים לבנדר", "HND-LAV"),
    "1004": ("שמן ארגן אורגני 100 מ״ל", "ARG-100"),
    "1005": ("סרום ויטמין C כתום", "SRM-VTC"),
    "1006": ("תה צמחים מרגיע", "TEA-CLM"),
    "1007": ("משחת שיניים מנטה", "TP-MNT"),
    "1008": ("ספוג ליפה טבעי", "LUFA"),
    "1009": ("מגבון פנים במבוק", "BMB-WIPE"),
    "1010": ("שמפו מוצק רוזמרין", "SHMP-RSM"),
}

# Invented stock left to sell (Konimbo takes each order off), so the stock screen has something
# to show: 1003 is sold out. None: a stock the store does not keep.
STOCK: dict[str, int | None] = {
    "1001": 3,
    "1002": 12,
    "1003": 0,
    "1004": 8,
    "1005": 1,
    "1006": 20,
    "1007": 2,
    "1008": 6,
    "1009": 10,
    "1010": 15,
}
# Products only in the catalog (no demo order has them), one with stock variants.
CATALOG_ONLY: dict[str, dict[str, Any]] = {
    "1011": {
        "title": "מארז מתנה טבעי",
        "code": "GIFT-BOX",
        "quantity": None,
        "inventory": [
            {"code": "GIFT-S", "upgrade_topic_title": "גודל", "upgrade_title": "קטן", "free": 4},
            {"code": "GIFT-L", "upgrade_topic_title": "גודל", "upgrade_title": "גדול", "free": 0},
        ],
    },
    "1012": {"title": "מברשת שיער מעץ", "code": "BRUSH-WD", "quantity": 7},
}


def catalog_items() -> list[dict[str, Any]]:
    """The demo catalog in Konimbo's item shape, with its stock, oldest product first."""
    items: list[dict[str, Any]] = [
        {"id": int(item), "title": title, "code": code, "quantity": STOCK.get(item, 0)}
        for item, (title, code) in PRODUCTS.items()
    ]
    items += [{"id": int(item), **fields} for item, fields in CATALOG_ONLY.items()]
    for item in items:
        item["visible"] = True
    return items


# (hours ago, status, payment, customer, phone, email, address, note, shipping, items)
ORDERS: tuple[tuple[Any, ...], ...] = (
    (
        30,
        "משלוחים דחופים/מיוחדים",
        "שולם",
        "דנה כהן",
        "050-1234567",
        "dana@example.com",
        "הרצל 12, תל אביב",
        "בבקשה לעטוף באריזת מתנה. להשאיר ליד הדלת",
        HOME,
        (("1001", 2), ("1002", 1)),
    ),
    (
        26,
        "הזמנה חדשה",
        "שולם",
        "יוסי לוי",
        "052-7654321",
        "yossi@example.com",
        "ז׳בוטינסקי 40, רמת גן",
        "",
        HOME,
        (("1003", 1), ("1004", 1), ("1007", 3)),
    ),
    (
        25,
        "הזמנה חדשה",
        "שולם",
        "מיכל אברהם",
        "054-1112233",
        "michal@example.com",
        "העצמאות 5, חיפה",
        "בלי שקית ניילון בבקשה",
        HOME,
        (("1005", 1), ("1008", 2)),
    ),
    (
        20,
        "הזמנה חדשה",
        "שולם",
        "אורי שמש",
        "053-9998877",
        "ori@example.com",
        "הנביאים 3, ירושלים",
        "",
        BOX,
        (("1006", 2), ("1010", 1)),
    ),
    (
        18,
        "הזמנה חדשה",
        "שולם",
        "רונית גל",
        "058-4445566",
        "ronit@example.com",
        "הגפן 8, כרכור",
        "",
        SELF_PICKUP,
        (("1009", 4),),
    ),
    # The same customer twice within an hour, with the same items: a duplicate to review.
    (
        12,
        "הזמנה חדשה",
        "שולם",
        "נועה פרץ",
        "050-3216549",
        "noa@example.com",
        "הדקל 17, באר שבע",
        "",
        HOME,
        (("1002", 2), ("1003", 1)),
    ),
    (
        11.5,
        "הזמנה חדשה",
        "שולם",
        "נועה פרץ",
        "050-3216549",
        "noa@example.com",
        "הדקל 17, באר שבע",
        "",
        HOME,
        (("1002", 2), ("1003", 1)),
    ),
    (
        6,
        "איחוד הזמנות",
        "שולם",
        "עמית ברק",
        "052-1239876",
        "amit@example.com",
        "הרימון 2, מודיעין",
        "לצרף את ההזמנה הקודמת של הלקוח",
        HOME,
        (("1001", 1), ("1005", 1), ("1004", 2)),
    ),
)


def _when(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def cargo_comment(number: int) -> str:
    """The history comment Konimbo's Cargo integration is expected to write (a guess, see
    docs/open-questions.md), with a number the default shipment pattern finds."""
    return f"ההזמנה נשלחה ל-Cargo. מספר משלוח: {number}"


def store_order(
    number: int,
    created: datetime,
    status: str,
    payment: str,
    customer: tuple[str, str, str, str],
    note: str,
    shipping: str,
    items: tuple[tuple[str, int], ...],
) -> dict[str, Any]:
    """One order in Konimbo's JSON shape. ``customer`` is (name, phone, e-mail, address)."""
    name, phone, email, address = customer
    return {
        "id": number,
        "created_at": _when(created),
        "status_option_title": status,
        "payment_status": payment,
        "name": name,
        "phone": phone,
        "email": email,
        "address": address,
        "note": note,
        "total_price": str(sum(quantity * 59 for _, quantity in items)),
        "shipping": {"id": 1 if shipping != SELF_PICKUP else 2, "title": shipping},
        "items": [
            {
                "id": int(item),
                "title": PRODUCTS[item][0],
                "code": PRODUCTS[item][1],
                "quantity": quantity,
                "price": "59",
            }
            for item, quantity in items
        ],
        "upgrades": [],
        "statuses": [
            {
                "status_option_title": status,
                "username": "אתר",
                "comment": "",
                "created_at": _when(created),
            }
        ],
    }


def demo_orders(now: datetime) -> dict[str, dict[str, Any]]:
    """The invented orders, numbered from 20001, created relative to ``now``."""
    orders: dict[str, dict[str, Any]] = {}
    for number, row in enumerate(ORDERS, start=20_001):
        hours, status, payment, name, phone, email, address, note, shipping, items = row
        orders[str(number)] = store_order(
            number,
            now - timedelta(hours=hours),
            status,
            payment,
            (name, phone, email, address),
            note,
            shipping,
            items,
        )
    return orders


class DemoStore:
    """Konimbo, in memory. ``config`` gives the statuses in force, as the real store has them."""

    def __init__(self, clock: Clock, config: Callable[[], WarehouseConfig]) -> None:
        self._clock = clock
        self._config = config
        self._lock = threading.Lock()
        self._shipments = itertools.count(51_000_001)
        # Whether the store plays Konimbo's Cargo integration (tests turn it off).
        self.cargo_integration = True
        self._orders = demo_orders(clock())

    @property
    def requests_left(self) -> int:
        return 100

    def list_orders(
        self,
        status: str | None,
        created_after: datetime | None,
        *,
        payment_status: str | None = None,
        limit: int | None = None,
        reserve: int = 0,
    ) -> Iterator[StoreOrder]:
        with self._lock:
            orders = [parse_order(data) for data in self._orders.values()]
        found = [
            order
            for order in orders
            if (created_after is None or order.created_at >= created_after)
            and (status is None or order.status_title == status)
            and (payment_status is None or order.payment_status == payment_status)
        ]
        found.sort(key=lambda order: order.created_at)
        yield from found[:limit] if limit else found

    def get_order(self, order_id: str) -> StoreOrder:
        with self._lock:
            data = self._orders.get(order_id)
            if data is None:
                raise ProviderError("konimbo_order_not_found", sent=False)
            return parse_order(data)

    def append_status(
        self, order_id: str, *, title: str, comment: str, username: str
    ) -> StoreOrder:
        config = self._config()
        with self._lock:
            data = self._orders.get(order_id)
            if data is None:
                raise ProviderError("konimbo_order_not_found", sent=False)
            now = self._clock()
            statuses: list[dict[str, Any]] = data["statuses"]
            statuses.append(
                {
                    "status_option_title": title,
                    "username": username,
                    "comment": comment,
                    "created_at": _when(now),
                }
            )
            if title != config.note_title:
                data["status_option_title"] = title
            trigger = config.status_transmit or config.status_awaiting_pickup
            ships = data["shipping"]["title"] != SELF_PICKUP
            already = any(entry.get("username") == "Cargo" for entry in statuses)
            integrated = self.cargo_integration and config.shipment_source == "konimbo"
            if integrated and title == trigger and ships and not already:
                statuses.append(
                    {
                        "status_option_title": title,
                        "username": "Cargo",
                        "comment": cargo_comment(next(self._shipments)),
                        "created_at": _when(now),
                    }
                )
            return parse_order(data)

    def edit(self, order_id: str, **fields: Any) -> None:
        """Change an order as the office would in Konimbo's admin (tests and demos)."""
        with self._lock:
            self._orders[order_id].update(fields)

    def transmit(self, order_id: str, number: int | None = None) -> str:
        """The office presses שידור on the order in Konimbo's admin (tests and demos): Konimbo's
        Cargo integration sends it and writes the shipment number into its history."""
        with self._lock:
            data = self._orders[order_id]
            number = number or next(self._shipments)
            data["statuses"].append(
                {
                    "status_option_title": data["status_option_title"],
                    "username": "Cargo",
                    "comment": cargo_comment(number),
                    "created_at": _when(self._clock()),
                }
            )
            return str(number)

    def get_product(self, item_id: str) -> ProductInfo | None:
        product = PRODUCTS.get(item_id)
        if product is None:
            return None
        return ProductInfo(item_id=item_id, title=product[0], image_url=None)

    def list_products(self, page: int) -> ProductPage:
        """The whole demo catalog is one page."""
        items = catalog_items()
        found = [parse_product(item) for item in items] if page == 1 else []
        return ProductPage(
            products=tuple(product for product in found if product is not None),
            next_page=None,
            total=len(items),
        )


class DemoCarrier:
    """Cargo, in memory. Any shipment number exists; numbers ending in 0000 are cancelled."""

    def __init__(self) -> None:
        self._numbers = itertools.count(52_000_001)
        self._lock = threading.Lock()

    def create_shipment(self, request: ShipmentRequest) -> CreatedShipment:
        with self._lock:
            number = str(next(self._numbers))
        return CreatedShipment(
            external_id=number, status_code=1, status_text="נקלט", line_text="קו הדגמה"
        )

    def get_status(self, external_id: str, customer_code: int) -> ShipmentStatus:
        if not external_id.isdigit():
            raise ProviderError("shipment_number_invalid", sent=False)
        if external_id.endswith("0000"):
            return ShipmentStatus(code=8, text="בוטל")
        return ShipmentStatus(code=1, text="נקלט")

    def label_url(self, external_id: str) -> str:
        if not external_id.isdigit():
            raise ProviderError("shipment_number_invalid", sent=False)
        return f"https://api-v2.cargo.co.il/labels/demo/shipment_{external_id}_demo.pdf"


class DemoPrinter:
    """teva-printer, in memory. Every label prints at once."""

    def __init__(self) -> None:
        self._jobs = itertools.count(1)
        self._lock = threading.Lock()
        self.printed: list[str] = []

    def print_label(
        self,
        label_url: str,
        *,
        printer_id: str,
        direct: bool,
        credentials: PrintCredentials,
    ) -> PrintReceipt:
        if printer_id != DEMO_PRINTER_ID:
            raise ProviderError("printer_not_configured", sent=False)
        name = urlsplit(label_url).path.rsplit("/", 1)[-1]
        shipment = name.split("_")[1] if name.startswith("shipment_") else None
        with self._lock:
            job = next(self._jobs)
            self.printed.append(label_url)
        return PrintReceipt(
            job_id=f"demo-{job}", shipment=shipment, warning=None, job_state="completed"
        )

    def printers(self, credentials: PrintCredentials) -> list[dict[str, Any]]:
        return [{"id": DEMO_PRINTER_ID, "label": "מדפסת מדבקות (הדגמה)"}]
