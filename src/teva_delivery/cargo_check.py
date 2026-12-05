"""``python -m teva_delivery.cargo_check SHIPMENT``: ask Cargo for one shipment's label.

A check for the person setting up Cargo (``deploy/setup-cargo.sh`` runs it in the service's
container): it asks ``shipments/print-label`` for an existing shipment exactly as the service
does when it prints, with the API key alone, and says whether the link Cargo gives would be
printed. Nothing is printed and nothing changes, at Cargo or here.

The key is read from the first line of standard input, so it never appears in a process list;
an empty line (or no input) uses the service's own ``TEVA_CARGO_TOKEN``. The link's secret part
is never shown.

Exit status: 0 the label would print; 1 Cargo answered without a usable label; 2 wrong use;
3 Cargo refused the key.
"""

import argparse
import logging
import os
import re
import sys
from collections.abc import Sequence
from urllib.parse import urlsplit

import httpx

from .domain.errors import ProviderError
from .providers.cargo import CargoClient
from .services.printing import label_matches

KEY_REFUSED = 3
EXPLANATIONS = {
    "cargo_not_configured": "Cargo refused the API key.",
    "shipment_not_found": "Cargo does not know this shipment (or it belongs to another account).",
    "shipment_number_invalid": "A shipment number is digits only.",
    "cargo_rejected": "Cargo refused the request.",
    "cargo_unavailable": "Cargo did not answer. Try again in a minute.",
    "cargo_unexpected_response": "Cargo gave an answer this service does not understand.",
    "label_unavailable": "Cargo answered without a label link.",
}


def say(text: str, *, error: bool = False) -> None:
    (sys.stderr if error else sys.stdout).write(text + "\n")


def shown(url: str) -> str:
    """The link without its secret part: the folder and the file name up to the number."""
    parts = urlsplit(url)
    folder, _, name = parts.path.rpartition("/")
    start = re.match(r"shipments?_\d+_", name)
    return f"{parts.scheme}://{parts.hostname}{folder}/{start[0] if start else ''}….pdf"


def check(token: str, number: str, transport: httpx.BaseTransport | None = None) -> int:
    client = CargoClient(token, website="", transport=transport)
    try:
        url = client.label_url(number)
    except ProviderError as error:
        say(f"No label: {error.code}. {EXPLANATIONS.get(error.code, '')}".rstrip(), error=True)
        return KEY_REFUSED if error.code == "cargo_not_configured" else 1
    finally:
        client.close()
    if not label_matches(url, number):
        say(f"Cargo gave a link that does not name shipment {number}: {shown(url)}", error=True)
        say("The service would not print it (label_mismatch).", error=True)
        return 1
    say(f"Cargo gave the label of shipment {number}: {shown(url)}")
    say("The service would print it. Nothing was printed.")
    return 0


def main(argv: Sequence[str] | None = None, transport: httpx.BaseTransport | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m teva_delivery.cargo_check",
        description="Ask Cargo for one shipment's label with the API key alone. Prints nothing.",
    )
    parser.add_argument("shipment", help="a Cargo shipment number")
    args = parser.parse_args(argv)
    number = args.shipment.strip()
    if not number.isdigit():
        say("A shipment number is digits only.", error=True)
        return 2
    token = "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.readline().strip()
    token = token or os.environ.get("TEVA_CARGO_TOKEN", "").strip()
    if not token:
        say("No Cargo API key: give it on standard input or set TEVA_CARGO_TOKEN.", error=True)
        return 2
    # The client says, by code only, when it had to ask in the plugin's form.
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    return check(token, number, transport)


if __name__ == "__main__":
    sys.exit(main())
