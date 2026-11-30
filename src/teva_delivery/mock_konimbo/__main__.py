"""``python -m teva_delivery.mock_konimbo``: run the mock store, or change its orders.

    serve [--host H] [--port P]   answer the Konimbo API (needs KONIMBO_MOCK_TOKEN)
    reset [--extra N]             start over with the demo orders and N new ones
    add [N] [--status TITLE]      place N new orders, as if from the site
    list                          the orders and their statuses
    show ID                       one order's status history: what the warehouse wrote

Settings come from the environment: ``KONIMBO_MOCK_TOKEN`` (the same value as the service's
``TEVA_KONIMBO_TOKEN``), ``KONIMBO_MOCK_DATA`` (the JSON file; by default
``$TEVA_DATA_DIR/konimbo-mock.json``), and optionally ``KONIMBO_MOCK_STATUSES`` and
``KONIMBO_MOCK_CARGO_STATUSES`` (comma separated) to change the store's status options and
the statuses that send an order to Cargo.
"""

import argparse
import os
import sys
from collections.abc import Sequence
from pathlib import Path

from .store import DEFAULT_CARGO_STATUSES, DEFAULT_STATUSES, MockOptions, MockStore


def _list(name: str, default: tuple[str, ...]) -> tuple[str, ...]:
    value = os.environ.get(name, "")
    found = tuple(part.strip() for part in value.split(",") if part.strip())
    return found or default


def say(text: str, *, error: bool = False) -> None:
    (sys.stderr if error else sys.stdout).write(text + "\n")


def default_path() -> Path:
    explicit = os.environ.get("KONIMBO_MOCK_DATA")
    if explicit:
        return Path(explicit)
    return Path(os.environ.get("TEVA_DATA_DIR") or "data") / "konimbo-mock.json"


def build_store(path: Path) -> MockStore:
    options = MockOptions(
        statuses=_list("KONIMBO_MOCK_STATUSES", DEFAULT_STATUSES),
        cargo_statuses=_list("KONIMBO_MOCK_CARGO_STATUSES", DEFAULT_CARGO_STATUSES),
    )
    return MockStore(path, options=options)


def serve(store: MockStore, host: str, port: int) -> int:
    import uvicorn

    from .app import create_app

    token = os.environ.get("KONIMBO_MOCK_TOKEN", "")
    if not token:
        say("Set KONIMBO_MOCK_TOKEN (the service's TEVA_KONIMBO_TOKEN).", error=True)
        return 2
    if not store.exists():
        store.reset()
    # No access log: Konimbo's token travels in the query string.
    uvicorn.run(create_app(store, token), host=host, port=port, access_log=False)
    return 0


def describe(order: dict[str, object]) -> str:
    items = order.get("items")
    lines = len(items) if isinstance(items, list) else 0
    shipping = order.get("shipping")
    method = shipping.get("title") if isinstance(shipping, dict) else ""
    return (
        f"{order['id']}  {order['status_option_title']}  {order['created_at']}  "
        f"{lines} lines  {method}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m teva_delivery.mock_konimbo",
        description="A mock Konimbo store with invented orders, for testing the warehouse.",
    )
    parser.add_argument("--data", type=Path, default=None, help="the JSON file of orders")
    commands = parser.add_subparsers(dest="command", required=True)
    serving = commands.add_parser("serve", help="answer the Konimbo API")
    serving.add_argument("--host", default="127.0.0.1")
    serving.add_argument("--port", type=int, default=8000)
    resetting = commands.add_parser("reset", help="start over with the demo orders")
    resetting.add_argument("--extra", type=int, default=0, help="new orders to add too")
    adding = commands.add_parser("add", help="place new orders")
    adding.add_argument("count", type=int, nargs="?", default=1)
    adding.add_argument("--status", help="the status of the new orders (a category)")
    commands.add_parser("list", help="the orders and their statuses")
    showing = commands.add_parser("show", help="one order's status history")
    showing.add_argument("order_id")
    args = parser.parse_args(argv)

    store = build_store(args.data or default_path())
    match args.command:
        case "serve":
            return serve(store, args.host, args.port)
        case "reset":
            orders = store.reset(max(args.extra, 0))
            say(f"The mock store has {len(orders)} orders: {orders[0]} to {orders[-1]}.")
        case "add":
            added = store.add(max(args.count, 1), status=args.status)
            say("Added: " + ", ".join(added))
        case "list":
            for order in store.summary():
                say(describe(order))
        case "show":
            found = store.order(args.order_id)
            if found is None:
                say(f"No order {args.order_id}.", error=True)
                return 1
            say(describe(found))
            history = found.get("statuses")
            for status in history if isinstance(history, list) else []:
                comment = f"  {status['comment']}" if status.get("comment") else ""
                say(
                    f"  {status['created_at']}  {status['status_option_title']}"
                    f"  ({status.get('username') or '-'}){comment}"
                )
    return 0


if __name__ == "__main__":
    sys.exit(main())
