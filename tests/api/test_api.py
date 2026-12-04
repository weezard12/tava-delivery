"""The HTTP API and the live-update WebSocket, with the workspace auth service faked."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from teva_delivery.app import create_app, services_of
from teva_delivery.core.clock import ManualClock
from teva_delivery.domain.ports import PrintCredentials, PrintReceipt, Transcript
from teva_delivery.persistence.models import Product
from teva_delivery.providers.demo import DemoPrinter
from teva_delivery.services.container import Services

from ..support import ADMIN_TOKEN, USER_TOKEN, auth_service, headers, make_settings, settle


class RecordingPrinter(DemoPrinter):
    def __init__(self) -> None:
        super().__init__()
        self.credentials: list[PrintCredentials] = []

    def print_label(
        self, label_url: str, *, printer_id: str, direct: bool, credentials: PrintCredentials
    ) -> PrintReceipt:
        self.credentials.append(credentials)
        return super().print_label(
            label_url, printer_id=printer_id, direct=direct, credentials=credentials
        )


class FakeTranscriber:
    def transcribe(self, audio: bytes, content_type: str) -> Transcript:
        return Transcript(text="מה עוד חסר?", confidence=0.95)


@pytest.fixture
def client(tmp_path: Path, clock: ManualClock) -> Iterator[TestClient]:
    settings = make_settings(
        tmp_path, auth_disabled=False, auth_url="http://auth.internal", auth_service_key="k" * 40
    )
    app = create_app(
        settings, clock=clock, auth_transport=httpx.MockTransport(auth_service), start_worker=False
    )
    with TestClient(app) as test_client:
        services_of(app).context.providers.printer = RecordingPrinter()
        services_of(app).sync.run()
        yield test_client


def services(client: TestClient) -> Services:
    return services_of(client.app)  # type: ignore[arg-type]


def test_health_needs_no_sign_in(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
    assert client.get("/livez").json() == {"status": "ok"}


def test_every_api_call_needs_a_workspace_session(client: TestClient) -> None:
    response = client.get("/api/v1/info")
    assert response.status_code == 401
    assert response.json()["code"] == "invalid_session"
    assert response.json()["detail"]
    forged = client.post("/api/v1/work/next", headers={**headers(), "X-CSRF-Token": "wrong"})
    assert forged.status_code == 403


def test_cached_product_image_requires_sign_in_and_matches_the_active_store(
    client: TestClient,
) -> None:
    with services(client).context.db.session(write=True) as session:
        row = session.get(Product, "1003")
        assert row is not None
        row.image_type = "image/jpeg"
        row.image_data = b"\xff\xd8\xffdemo picture"
    path = "/api/v1/product-images/demo/1003"
    assert client.get(path).status_code == 401
    result = client.get(path, headers=headers())
    assert result.status_code == 200
    assert result.headers["content-type"] == "image/jpeg"
    assert result.headers["cache-control"].startswith("private")
    assert result.content == b"\xff\xd8\xffdemo picture"
    assert client.get(path.replace("/demo/", "/safe/"), headers=headers()).status_code == 404


def test_settings_are_for_admins(client: TestClient) -> None:
    change = {"changes": {"status_urgent": "דחוף"}}
    assert client.patch("/api/v1/settings", json=change, headers=headers()).status_code == 403
    response = client.patch("/api/v1/settings", json=change, headers=headers(ADMIN_TOKEN))
    assert response.status_code == 200
    assert response.json()["config"]["status_urgent"] == "דחוף"
    unknown = client.patch(
        "/api/v1/settings", json={"changes": {"token": "x"}}, headers=headers(ADMIN_TOKEN)
    )
    assert unknown.json()["code"] == "settings_invalid"


def test_packing_over_http(client: TestClient, clock: ManualClock) -> None:
    info = client.get("/api/v1/info", headers=headers()).json()
    assert info["mode"] == "demo" and info["printer"]["ready"]
    work = client.post("/api/v1/work/next", headers=headers()).json()
    order = work["fulfillment"]
    path = f"/api/v1/fulfillments/{order['id']}/actions"
    for line in order["lines"]:
        result = client.post(
            path,
            json={"action": "confirm_product", "line_id": line["id"], "everything": True},
            headers=headers(),
        )
        assert result.status_code == 200 and result.json()["ok"]
    for note in order["notes"]:
        if note["requires_confirmation"]:
            client.post(
                path,
                json={"action": "confirm_order_note", "note_id": note["id"]},
                headers=headers(),
            )
    done = client.post(path, json={"action": "complete_order"}, headers=headers())
    assert done.json()["fulfillment"]["state"] == "packed"

    settle(services(client), clock)
    printed = client.post(
        path, json={"action": "print_shipping_label", "print_mode": "manual"}, headers=headers()
    )
    assert printed.status_code == 200, printed.json()
    printer = services(client).context.providers.printer
    assert isinstance(printer, RecordingPrinter)
    # teva-printer gets the employee's own session, so it records who printed.
    assert printer.credentials[0].session == USER_TOKEN
    assert printer.credentials[0].csrf_token == "csrf"

    again = client.post(
        path, json={"action": "print_shipping_label", "print_mode": "manual"}, headers=headers()
    )
    assert again.status_code == 409
    assert again.json()["code"] == "already_printed"

    order_path = f"/api/v1/fulfillments/{order['id']}"
    packed = client.get(order_path, headers=headers()).json()
    overview = client.post(f"{order_path}/release?overview=true", headers=headers())
    assert overview.status_code == 200 and overview.json()["fulfillment"] is None
    assert client.get("/api/v1/work", headers=headers()).json()["fulfillment"] is None
    assert client.get(order_path, headers=headers()).json() == packed


def test_errors_carry_a_code_and_a_hebrew_message(client: TestClient) -> None:
    missing = client.get("/api/v1/fulfillments/9999", headers=headers())
    assert missing.status_code == 404
    assert missing.json() == {"code": "fulfillment_not_found", "detail": "ההזמנה לא נמצאה."}
    invalid = client.post(
        "/api/v1/fulfillments/1/actions", json={"action": "launch_rocket"}, headers=headers()
    )
    assert invalid.status_code == 422
    assert invalid.json()["code"] == "request_invalid"
    assert "launch_rocket" not in invalid.text
    assert client.get("/api/v1/nothing-here", headers=headers()).json()["code"] == "not_found"


def test_voice_text_and_audio(client: TestClient) -> None:
    work = client.post("/api/v1/work/next", headers=headers()).json()
    body = {
        "transcript": "מה עוד חסר?",
        "utterance_id": "utt-api-0001",
        "fulfillment_id": work["fulfillment"]["id"],
    }
    spoken = client.post("/api/v1/voice/text", json=body, headers=headers()).json()
    assert spoken["outcome"] == "executed"

    files = {"audio": ("clip.webm", b"\x1a\x45\xdf\xa3", "audio/webm")}
    form = {"utterance_id": "utt-api-0002", "fulfillment_id": str(work["fulfillment"]["id"])}
    unavailable = client.post("/api/v1/voice/audio", files=files, data=form, headers=headers())
    assert unavailable.json()["code"] == "stt_not_configured"

    services(client).context.providers.transcriber = FakeTranscriber()
    heard = client.post("/api/v1/voice/audio", files=files, data=form, headers=headers()).json()
    assert heard["transcript"] == "מה עוד חסר?"


def test_the_service_says_that_it_reads_hands_free_listening(client: TestClient) -> None:
    assert client.get("/api/v1/info", headers=headers()).json()["voice_hands_free"] is True


def test_voice_heard_hands_free_is_read_by_the_hands_free_rules(client: TestClient) -> None:
    work = client.post("/api/v1/work/next", headers=headers()).json()
    order = work["fulfillment"]["id"]
    chatter = {
        "transcript": "מה נשמע אחי",
        "utterance_id": "utt-api-hf-0001",
        "fulfillment_id": order,
        "hands_free": True,
    }
    heard = client.post("/api/v1/voice/text", json=chatter, headers=headers()).json()
    assert (heard["outcome"], heard["speech"]) == ("ignored", "")
    # Asked for, a sentence that is not a command is ignored too; the word that differs is the
    # one that is stricter: a command to print a label is not taken from the room.
    label = {**chatter, "transcript": "תדפיס מדבקה", "utterance_id": "utt-api-hf-0002"}
    assert client.post("/api/v1/voice/text", json=label, headers=headers()).json()["outcome"] == (
        "ignored"
    )
    asked = {**label, "utterance_id": "utt-api-hf-0003", "hands_free": False}
    assert client.post("/api/v1/voice/text", json=asked, headers=headers()).json()["outcome"] == (
        "failed"
    )

    services(client).context.providers.transcriber = FakeTranscriber()
    files = {"audio": ("clip.wav", b"RIFF", "audio/wav")}
    form = {"utterance_id": "utt-api-hf-0004", "fulfillment_id": str(order), "hands_free": "true"}
    audio = client.post("/api/v1/voice/audio", files=files, data=form, headers=headers()).json()
    # "מה עוד חסר?" is a question about the order: only a press of the button answers it.
    assert (audio["outcome"], audio["speech"]) == ("ignored", "")


def test_shipment_numbers_are_digits(client: TestClient) -> None:
    response = client.post(
        "/api/v1/fulfillments/1/shipment/link", json={"number": "abc123"}, headers=headers()
    )
    assert response.json()["code"] == "request_invalid"


def test_duplicates_aliases_and_sync(client: TestClient) -> None:
    reviews = client.get("/api/v1/duplicates", headers=headers()).json()
    assert reviews and reviews[0]["orders"][0]["masked_phone"].startswith("•")
    work = client.post("/api/v1/work/next", headers=headers()).json()
    line = work["fulfillment"]["lines"][0]
    alias = client.post(
        "/api/v1/aliases", json={"line_id": line["id"], "alias": "הבקבוק הקטן"}, headers=headers()
    )
    assert alias.status_code == 201
    listed = client.get("/api/v1/aliases", headers=headers()).json()
    assert [row["alias"] for row in listed] == ["הבקבוק הקטן"]
    assert (
        client.delete(f"/api/v1/aliases/{alias.json()['id']}", headers=headers()).status_code == 204
    )
    sync = client.get("/api/v1/sync", headers=headers()).json()
    assert sync["runs"][0]["kind"]
    assert client.post("/api/v1/sync/run", headers=headers()).status_code == 403
    assert client.post("/api/v1/sync/run", headers=headers(ADMIN_TOKEN)).status_code == 200
    printers = client.get("/api/v1/printers", headers=headers(ADMIN_TOKEN)).json()
    assert printers == [{"id": "demo-label", "label": "מדפסת מדבקות (הדגמה)"}]


def test_everyone_sees_the_stock_and_admins_read_it_again(client: TestClient) -> None:
    before = client.get("/api/v1/stock", headers=headers())
    assert before.status_code == 200
    assert before.json()["read"]["completed_at"] is None
    refused = client.post("/api/v1/stock/refresh", headers=headers())
    assert refused.json()["code"] == "admin_required"
    read = client.post("/api/v1/stock/refresh", headers=headers(ADMIN_TOKEN)).json()
    assert read["read"]["completed_at"] and read["read"]["last_run"]["outcome"] == "succeeded"
    first = read["products"][0]
    assert (first["item_id"], first["sold_out"], first["quantity"], first["needed"]) == (
        "1003",
        True,
        0,
        3,
    )
    assert (read["products_sold_out"], read["awaiting_orders"]) == (2, 0)
    # No customer detail on the stock screen.
    assert "דנה כהן" not in str(read) and "050-" not in str(read)


def test_live_updates(client: TestClient) -> None:
    with client.websocket_connect("/api/v1/events", headers=headers()) as socket:
        assert socket.receive_json() == {"type": "hello"}
        work = client.post("/api/v1/work/next", headers=headers()).json()
        events: list[dict[str, Any]] = [socket.receive_json(), socket.receive_json()]
        assert {"type": "fulfillment", "id": work["fulfillment"]["id"]}.items() <= next(
            event for event in events if event["type"] == "fulfillment"
        ).items()


def test_live_updates_need_a_session(client: TestClient) -> None:
    from starlette.websockets import WebSocketDisconnect

    with (
        pytest.raises(WebSocketDisconnect) as closed,
        client.websocket_connect("/api/v1/events") as socket,
    ):
        socket.receive_json()
    assert closed.value.code == 4401


def test_admins_read_the_log_without_customer_details(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    overview = services(client).overview
    name = "דנה לוי 050-1234567"

    def broken() -> None:
        raise RuntimeError(name)

    monkeypatch.setattr(overview, "sync_view", broken)
    failing = TestClient(client.app, raise_server_exceptions=False)
    answer = failing.get("/api/v1/sync", headers=headers())
    assert answer.json()["code"] == "internal_error"
    request = answer.headers["X-Request-ID"]

    assert client.get("/api/v1/logs", headers=headers()).json()["code"] == "admin_required"
    logs = client.get(
        "/api/v1/logs", params={"level": "ERROR"}, headers=headers(ADMIN_TOKEN)
    ).json()
    assert logs["kept_in_files"] and not logs["more"]
    entry = logs["entries"][0]
    assert entry["message"] == "Unhandled error on GET /api/v1/sync"
    assert (entry["request_id"], entry["store"]) == (request, "demo")
    assert entry["exception"]["type"] == "RuntimeError"
    assert entry["exception"]["frames"][-1]["code"] == "raise RuntimeError(name)"
    assert name not in answer.text + str(logs)

    one = client.get(
        "/api/v1/logs", params={"request_id": request}, headers=headers(ADMIN_TOKEN)
    ).json()
    assert [row["id"] for row in one["entries"]] == [entry["id"]]
    none = client.get(
        "/api/v1/logs", params={"search": "nothing like it"}, headers=headers(ADMIN_TOKEN)
    ).json()
    assert none["entries"] == []
    params = {"before": entry["id"], "level": "ERROR"}
    older = client.get("/api/v1/logs", params=params, headers=headers(ADMIN_TOKEN)).json()
    assert entry["id"] not in [row["id"] for row in older["entries"]]
