"""``python -m teva_delivery.cargo_check``: one label asked from Cargo with the key alone."""

import io
import json
from typing import Any

import httpx
import pytest

from teva_delivery.cargo_check import check, main, shown

LABEL = "https://api-v2.cargo.co.il/labels/2026.12.05/shipment_5550001_77_secret-part.pdf"


def answering(response: httpx.Response, seen: list[httpx.Request] | None = None) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return response

    return httpx.MockTransport(handler)


def test_a_label_that_would_print_is_shown_without_its_secret(
    capsys: pytest.CaptureFixture[str],
) -> None:
    seen: list[httpx.Request] = []
    ok = httpx.Response(201, json={"data": LABEL, "errors": False})
    assert check("cargo-token", "5550001", answering(ok, seen)) == 0
    out = capsys.readouterr().out
    assert "https://api-v2.cargo.co.il/labels/2026.12.05/shipment_5550001_….pdf" in out
    assert "secret-part" not in out and "cargo-token" not in out
    assert seen[0].headers["authorization"] == "Bearer cargo-token"
    assert "customer_code" not in json.loads(seen[0].content)


def test_a_refused_key_says_so_with_its_own_exit_status(
    capsys: pytest.CaptureFixture[str],
) -> None:
    refused = httpx.Response(401, json={"message": "Unauthenticated."})
    assert check("wrong", "5550001", answering(refused)) == 3
    assert "Cargo refused the API key." in capsys.readouterr().err


def test_a_label_of_another_shipment_would_not_print(
    capsys: pytest.CaptureFixture[str],
) -> None:
    other = LABEL.replace("5550001", "5550002")
    assert check("t", "5550001", answering(httpx.Response(201, json={"data": other}))) == 1
    err = capsys.readouterr().err
    assert "label_mismatch" in err and "secret-part" not in err


def test_an_unknown_shipment_is_reported(capsys: pytest.CaptureFixture[str]) -> None:
    missing = httpx.Response(404, json={"message": "Not found"})
    assert check("t", "5550001", answering(missing)) == 1
    assert "shipment_not_found" in capsys.readouterr().err


def test_the_documented_link_form_is_shown_too() -> None:
    link = "https://api-v2.cargo.co.il/storage/shipmentLabels/2024.06.13/shipments_57833352_1.pdf"
    assert shown(link) == (
        "https://api-v2.cargo.co.il/storage/shipmentLabels/2024.06.13/shipments_57833352_….pdf"
    )
    assert shown("https://api-v2.cargo.co.il/x/y.pdf") == "https://api-v2.cargo.co.il/x/….pdf"


def test_the_key_comes_from_standard_input_or_the_services_own(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    seen: list[httpx.Request] = []
    ok = httpx.Response(201, json={"data": LABEL})
    monkeypatch.setenv("TEVA_CARGO_TOKEN", "service-token")
    monkeypatch.setattr("sys.stdin", io.StringIO("typed-token\n"))
    assert main(["5550001"], answering(ok, seen)) == 0
    monkeypatch.setattr("sys.stdin", io.StringIO("\n"))
    assert main(["5550001"], answering(ok, seen)) == 0
    assert [request.headers["authorization"] for request in seen] == [
        "Bearer typed-token",
        "Bearer service-token",
    ]
    monkeypatch.delenv("TEVA_CARGO_TOKEN")
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert main(["5550001"], answering(ok)) == 2
    assert main(["55-01"], answering(ok)) == 2
    assert "digits only" in capsys.readouterr().err
