"""Cargo's API v2, the one Cargo's own e-commerce plugins use.

Endpoints and fields follow Cargo's API documentation
(https://cargo-506324.docs.buildwithfern.com/cargo-api, linked from cargo.co.il's developer
page) and Cargo's published WooCommerce plugin ("Cargo Shipping Location for WooCommerce",
includes/CargoApi/CargoAPIV2.php): ``shipments/create``, ``shipments/get-status`` and
``shipments/print-label`` under ``https://api-v2.cargo.co.il/api/`` with a bearer API token.
Answers are ``{"errors": ..., "data": ..., "message": ...}``.

Only creating a shipment and asking for its status name the account's customer code. Printing
the label of an existing shipment takes the token alone, so the labels of shipments Konimbo
created are printed with nothing but the token.

Creating a shipment is not idempotent at Cargo and cannot be looked up by order, so a create
that got no answer is reported as possibly sent, and the service reconciles it with a person.
"""

import logging
from decimal import Decimal
from typing import Any

import httpx

from ..domain.errors import ProviderError
from ..domain.ports import CreatedShipment, PostalAddress, ShipmentRequest, ShipmentStatus

logger = logging.getLogger("teva_delivery.cargo")

BASE_URL = "https://api-v2.cargo.co.il/api/"
TIMEOUT = httpx.Timeout(30.0, connect=5.0)
# Cargo's carrier IDs: 0 is a BOX pickup point, 1 the express courier.
CARRIER_BOX = 0
CARRIER_EXPRESS = 1
SHIPPING_TYPE_DELIVERY = 1


def _address(address: PostalAddress) -> dict[str, str]:
    return {
        "name": address.name,
        "company": address.company or address.name,
        "street1": address.street,
        "street2": "",
        "city": address.city,
        "country": "ישראל",
        "phone": address.phone,
        "email": address.email,
        "floor": address.floor,
        "appartment": address.apartment,  # Cargo's spelling
    }


def shipment_payload(request: ShipmentRequest, website: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "shipping_type": SHIPPING_TYPE_DELIVERY,
        "number_of_parcels": request.parcels,
        "double_delivery": 1,
        "total_value": str(request.total_value.quantize(Decimal("0.01"))),
        "transaction_id": request.reference,
        "cash_on_delivery": 0,
        "cod_type": 0,
        "carrier_id": CARRIER_BOX if request.box else CARRIER_EXPRESS,
        "order_id": request.reference,
        "notes": request.notes,
        "website": website,
        "platform": "Teva Warehouse",
        "customer_code": request.customer_code,
        "to_address": _address(request.recipient),
        "from_address": _address(request.sender),
    }
    if request.box and request.box_point_id:
        payload["box_point_id"] = request.box_point_id
    return payload


def label_body(external_id: str) -> dict[str, Any]:
    """``shipments/print-label`` as Cargo's documentation gives it, for one shipment and no
    products on the label."""
    number = int(external_id)
    return {"shipment_ids": [number], "shipments_data": [{"shipmentId": number, "products": []}]}


class CargoClient:
    def __init__(
        self,
        token: str,
        *,
        website: str,
        transport: httpx.BaseTransport | None = None,
        base_url: str = BASE_URL,
    ) -> None:
        self.website = website
        self._client = httpx.Client(
            base_url=base_url,
            timeout=TIMEOUT,
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )

    def close(self) -> None:
        self._client.close()

    def _post(self, path: str, body: dict[str, Any], *, write: bool = False) -> Any:
        return self._answer(self._send(path, body, write=write), write=write)

    def _send(self, path: str, body: dict[str, Any], *, write: bool) -> httpx.Response:
        try:
            return self._client.post(path, json=body)
        except httpx.ConnectError, httpx.ConnectTimeout:
            raise ProviderError("cargo_unavailable", retryable=True, sent=False) from None
        except httpx.HTTPError:
            raise ProviderError("cargo_unavailable", retryable=True, sent=write) from None

    @staticmethod
    def _answer(response: httpx.Response, *, write: bool) -> Any:
        if response.status_code in (401, 403):
            raise ProviderError("cargo_not_configured", sent=False)
        if response.status_code == 404:
            raise ProviderError("shipment_not_found", sent=False)
        if response.status_code in (400, 422):
            raise ProviderError("cargo_rejected", sent=False)
        if response.status_code >= 500:
            raise ProviderError("cargo_unavailable", retryable=True, sent=write)
        try:
            data = response.json()
        except ValueError:
            raise ProviderError("cargo_unexpected_response", sent=write) from None
        if not isinstance(data, dict):
            raise ProviderError("cargo_unexpected_response", sent=write)
        if data.get("errors"):
            # Cargo answered and refused: nothing was created.
            raise ProviderError("cargo_rejected", sent=False)
        return data.get("data")

    def create_shipment(self, request: ShipmentRequest) -> CreatedShipment:
        data = self._post("shipments/create", shipment_payload(request, self.website), write=True)
        if not isinstance(data, dict) or not str(data.get("shipment_id") or "").isdigit():
            # Cargo said it worked but gave no number: it may exist, a person checks.
            raise ProviderError("cargo_unexpected_response", sent=True)
        return CreatedShipment(
            external_id=str(data["shipment_id"]),
            status_code=None,
            status_text=None,
            line_text=str(data["line_text"])[:200] if data.get("line_text") else None,
        )

    def get_status(self, external_id: str, customer_code: int) -> ShipmentStatus:
        """Cargo requires the account's customer code with the shipment number here."""
        if not external_id.isdigit():
            raise ProviderError("shipment_number_invalid", sent=False)
        data = self._post(
            "shipments/get-status",
            {"shipment_id": int(external_id), "customer_code": customer_code},
        )
        if not isinstance(data, dict):
            raise ProviderError("shipment_not_found", sent=False)
        code = data.get("status_code")
        return ShipmentStatus(
            code=int(code) if isinstance(code, int | str) and str(code).isdigit() else None,
            text=str(data["status_text"])[:200] if data.get("status_text") else None,
        )

    def label_url(self, external_id: str) -> str:
        """The link to the label PDF of one existing shipment. Needs no customer code.

        The body is the one Cargo's documentation gives: ``shipment_ids``, a list of numbers,
        and ``shipments_data``, the products to print on the label (none here). Cargo's own
        plugin sends ``shipment_ids`` as text and no ``shipments_data``. When Cargo answers the
        documented body with anything but a label link (a refusal, a server error, an answer it
        should not give), the plugin's form is asked once. Asking for a label creates nothing,
        so asking again is safe. A refused token, an unknown shipment or no answer at all is not
        asked again.
        """
        if not external_id.isdigit():
            raise ProviderError("shipment_number_invalid", sent=False)
        documented = self._label(label_body(external_id))
        if isinstance(documented, str):
            return documented
        logger.info(
            "Cargo did not give a label for the documented request; asking in the plugin's form",
            extra={"event": {"code": documented.code}},
        )
        plugin = self._label({"shipment_ids": external_id})
        if isinstance(plugin, str):
            return plugin
        raise plugin

    def _label(self, body: dict[str, Any]) -> str | ProviderError:
        """A label link, or the error to report when the other form fails as well."""
        response = self._send("shipments/print-label", body, write=False)
        try:
            data = self._answer(response, write=False)
        except ProviderError as error:
            if error.code in ("cargo_not_configured", "shipment_not_found"):
                raise
            return error
        if not isinstance(data, str) or not data.startswith("https://"):
            return ProviderError("label_unavailable", sent=False)
        return data
