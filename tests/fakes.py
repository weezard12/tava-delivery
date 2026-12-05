"""Providers that misbehave on purpose, built on the demo ones."""

import re
from typing import Any

from teva_delivery.domain.errors import ProviderError
from teva_delivery.domain.ports import (
    Interpretation,
    InterpreterContext,
    PrintCredentials,
    PrintReceipt,
    ProductPage,
    ProposedAction,
    StoreOrder,
    StoreProduct,
)
from teva_delivery.providers.demo import DemoCarrier, DemoPrinter, DemoStore


class FlakyStore(DemoStore):
    """Konimbo with a lost answer, ignored or refused statuses, comments it cuts short or
    keeps without the service's marker, and no Cargo integration, on request."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.writes: list[tuple[str, str]] = []
        self.comments: list[str] = []
        self.lose_next_answer = False
        self.ignored_titles: set[str] = set()
        self.refused_titles: set[str] = set()
        self.extra_comments: list[str] = []
        # The store keeps only this much of a comment (a short database column).
        self.comment_limit: int | None = None
        # The store keeps a comment without the warehouse's marker (it cannot be read back).
        self.unmarked = False
        self.reads: list[str] = []
        self.failing_reads = 0

    def get_order(self, order_id: str) -> StoreOrder:
        self.reads.append(order_id)
        if self.failing_reads:
            self.failing_reads -= 1
            raise ProviderError("konimbo_unavailable", retryable=True, sent=False)
        return super().get_order(order_id)

    def append_status(
        self, order_id: str, *, title: str, comment: str, username: str
    ) -> StoreOrder:
        if title in self.refused_titles:
            raise ProviderError("konimbo_rejected", sent=True)
        self.writes.append((order_id, title))
        self.comments.append(comment)
        if self.unmarked:
            comment = re.sub(r"\[מחסן #[0-9a-f]+\]", "", comment).strip()
        if self.comment_limit is not None:
            comment = comment[: self.comment_limit]
        if title in self.ignored_titles:
            # Konimbo records an unknown title as history only.
            before = self.get_order(order_id).status_title
            super().append_status(order_id, title=title, comment=comment, username=username)
            self.edit(order_id, status_option_title=before)
            return self.get_order(order_id)
        result = super().append_status(order_id, title=title, comment=comment, username=username)
        for text in self.extra_comments:
            super().append_status(
                order_id, title=self._config().note_title, comment=text, username="Cargo"
            )
        self.extra_comments = []
        if self.lose_next_answer:
            self.lose_next_answer = False
            raise ProviderError("konimbo_unavailable", retryable=True, sent=True)
        return result


class CatalogStore(DemoStore):
    """The demo store with a catalog of any size, 20 products a page, a request budget the
    test sets, and a failure on request."""

    def __init__(self, *args: Any, products: int = 0, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.catalog = [
            StoreProduct(item_id=str(5000 + n), title=f"מוצר {n}", code=f"P{n}", quantity=n)
            for n in range(products)
        ]
        self.left = 100
        self.pages: list[int] = []
        self.fail_with: Exception | None = None

    @property
    def requests_left(self) -> int:
        return self.left

    def list_products(self, page: int) -> ProductPage:
        if self.fail_with is not None:
            raise self.fail_with
        self.pages.append(page)
        self.left -= 1
        start = (page - 1) * 20
        following = page + 1 if start + 20 < len(self.catalog) else None
        return ProductPage(
            products=tuple(self.catalog[start : start + 20]),
            next_page=following,
            total=len(self.catalog),
        )


class WrongLabelCarrier(DemoCarrier):
    def label_url(self, external_id: str) -> str:
        return "https://api-v2.cargo.co.il/labels/demo/shipment_99999999_demo.pdf"


class UncertainPrinter(DemoPrinter):
    def __init__(self) -> None:
        super().__init__()
        self.fail_with: str | None = None

    def print_label(
        self, label_url: str, *, printer_id: str, direct: bool, credentials: PrintCredentials
    ) -> PrintReceipt:
        if self.fail_with:
            code, self.fail_with = self.fail_with, None
            raise ProviderError(code, sent=code == "print_outcome_unknown")
        return super().print_label(
            label_url, printer_id=printer_id, direct=direct, credentials=credentials
        )


class ScriptedInterpreter:
    def __init__(self, *actions: ProposedAction, unrelated: bool = False) -> None:
        self.actions = actions
        self.unrelated = unrelated
        self.asked: list[str] = []

    @property
    def name(self) -> str:
        return "scripted"

    def interpret(self, transcript: str, context: InterpreterContext) -> Interpretation:
        self.asked.append(transcript)
        return Interpretation(actions=self.actions, unrelated=self.unrelated)


class FlakyCarrier(DemoCarrier):
    """Cargo that refuses or loses the answer on request."""

    def __init__(self) -> None:
        super().__init__()
        self.fail_with: ProviderError | None = None
        self.created = 0

    def create_shipment(self, request: Any) -> Any:
        if self.fail_with is not None:
            error, self.fail_with = self.fail_with, None
            raise error
        self.created += 1
        return super().create_shipment(request)
