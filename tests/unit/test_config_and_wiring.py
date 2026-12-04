"""Settings validation, logging and building the providers the settings ask for."""

import io
import json
import logging
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from teva_delivery.core.clock import ManualClock
from teva_delivery.core.config import Settings
from teva_delivery.core.logging import configure_logging, request_id
from teva_delivery.domain.enums import Category
from teva_delivery.providers.cargo import CargoClient
from teva_delivery.providers.factory import (
    build_providers,
    build_safe_providers,
    close_providers,
)
from teva_delivery.providers.interpreter import ClaudeInterpreter
from teva_delivery.providers.konimbo import KonimboClient
from teva_delivery.providers.printer import PrinterClient
from teva_delivery.providers.speech import SpeechClient
from teva_delivery.services.warehouse_config import WarehouseConfig

LIVE: dict[str, Any] = {
    "mode": "live",
    "auth_url": "https://auth.internal",
    "auth_service_key": "k" * 40,
    "postgres_host": "db",
    "postgres_database": "delivery",
    "postgres_user": "delivery",
    "postgres_password": "secret-password",
}


def settings(**values: Any) -> Settings:
    return Settings(_env_file=None, **values)  # type: ignore[call-arg]  # pydantic-settings option


@pytest.mark.parametrize(
    "values",
    [
        {"mode": "live"},
        {**LIVE, "postgres_password": ""},
        {**LIVE, "auth_disabled": True},
        {"auth_service_key": "k" * 40},
        {"auth_url": "https://auth.internal/path", "auth_service_key": "k" * 40},
        {"auth_url": "https://auth.internal", "auth_service_key": "short"},
        {"timezone": "Mars/Olympus"},
        {"sync_interval_seconds": 5},
        {"ai_provider": "anthropic"},
        {**LIVE, "konimbo_safe_database": "delivery"},
        {**LIVE, "konimbo_safe_database": "delivery_mock"},
        {**LIVE, "konimbo_safe_database": "delivery; drop"},
        # The mock store always writes: it is never pointed at the real Konimbo.
        {
            **LIVE,
            "konimbo_mock_url": "https://api.konimbo.co.il/v1",
            "konimbo_mock_token": "mock-token",
        },
    ],
)
def test_invalid_settings_are_refused(values: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        settings(**values)


def test_secrets_never_appear_in_errors_or_reprs() -> None:
    live = settings(**LIVE, konimbo_token="konimbo-secret")
    assert "konimbo-secret" not in repr(live)
    assert "secret-password" not in repr(live)
    with pytest.raises(ValidationError) as error:
        settings(**{**LIVE, "auth_service_key": "short-secret"})
    assert "short-secret" not in str(error.value)


def test_blank_values_and_rules_from_the_environment() -> None:
    parsed = settings(
        printer_url="",
        shipping_rules='[{"match": "איסוף", "profile": "none"}, {"profile": "express"}]',
        log_format="JSON",
        log_level="debug",
    )
    assert parsed.printer_url is None
    assert len(parsed.shipping_rules) == 2
    assert (parsed.log_format, parsed.log_level) == ("json", "DEBUG")


def test_status_names_must_not_overlap() -> None:
    base = WarehouseConfig.from_settings(settings())
    with pytest.raises(ValidationError):
        WarehouseConfig.model_validate(
            {**base.model_dump(), "status_urgent": base.status_regular[0]}
        )
    with pytest.raises(ValidationError):
        WarehouseConfig.model_validate(
            {**base.model_dump(), "status_awaiting_pickup": base.status_self_pickup}
        )
    with pytest.raises(ValidationError):
        WarehouseConfig.model_validate({**base.model_dump(), "shipment_number_pattern": r"\d+"})


def test_live_providers_are_built_only_when_configured(tmp_path: Path) -> None:
    clock = ManualClock()
    bare = build_providers(settings(**LIVE, data_dir=tmp_path), clock, lambda: None)  # type: ignore[arg-type, return-value]
    assert (bare.store, bare.carrier, bare.printer, bare.transcriber, bare.interpreter) == (
        None,
        None,
        None,
        None,
        None,
    )
    full = build_providers(
        settings(
            **LIVE,
            konimbo_token="t",
            cargo_token="c",
            printer_url="http://printer:8000",
            stt_url="http://stt:9000",
            ai_provider="anthropic",
            anthropic_api_key="a",
        ),
        clock,
        lambda: None,  # type: ignore[arg-type, return-value]
    )
    assert isinstance(full.store, KonimboClient)
    assert isinstance(full.carrier, CargoClient)
    assert isinstance(full.printer, PrinterClient)
    assert isinstance(full.transcriber, SpeechClient)
    assert isinstance(full.interpreter, ClaudeInterpreter)
    close_providers(full)


def test_safe_mode_has_a_read_only_client_and_a_database_of_its_own(tmp_path: Path) -> None:
    live = settings(**LIVE, konimbo_token="t", data_dir=tmp_path)
    assert live.konimbo_safe_configured
    assert not settings(**LIVE).konimbo_safe_configured
    assert not settings(konimbo_token="t").konimbo_safe_configured
    names = {
        store: getattr(live.database_url_for(store), "database", None)
        for store in ("konimbo", "safe", "mock")
    }
    assert names == {"konimbo": "delivery", "safe": "delivery_safe", "mock": "delivery_mock"}
    local = settings(konimbo_token="t", data_dir=tmp_path)
    assert local.database_url_for("safe") == tmp_path / "delivery-safe.sqlite3"

    shared = build_providers(live, ManualClock(), lambda: None)  # type: ignore[arg-type, return-value]
    safe = build_safe_providers(live, shared)
    assert isinstance(shared.store, KonimboClient) and isinstance(safe.store, KonimboClient)
    assert safe.store.read_only and not shared.store.read_only
    assert safe.store.budget is shared.store.budget
    assert (safe.carrier, safe.printer) == (None, None)
    close_providers(safe)
    close_providers(shared)


def test_json_logs_carry_the_request_id() -> None:
    handler = configure_logging("INFO", "json")
    stream = io.StringIO()
    handler.setStream(stream)  # type: ignore[attr-defined]
    token = request_id.set("req-1")
    try:
        logging.getLogger("teva_delivery.test").info("hello", extra={"event": {"count": 1}})
    finally:
        request_id.reset(token)
    entry = json.loads(stream.getvalue().strip().splitlines()[-1])
    assert entry["request_id"] == "req-1"
    assert entry["event"] == {"count": 1}
    assert logging.getLogger("httpx").level == logging.WARNING
    configure_logging("WARNING", "text")


def test_stages_that_share_a_status_are_told_apart_by_their_shipping_texts() -> None:
    base = WarehouseConfig.from_settings(settings()).model_dump()
    # The office's stages: three of them share "הזמנה חדשה".
    config = WarehouseConfig.model_validate(base)
    assert config.stage_of("הזמנה חדשה", "נקודות איסוף BOX", "שולם") is Category.PICKUP_POINTS
    assert config.stage_of("הזמנה חדשה", "שליח עד הבית", "שולם") is Category.REGULAR
    assert config.stage_of("הזמנה חדשה", "שליח עד הבית", "נכשל") is None
    assert config.stage_of("הזמנה חדשה", "איסוף עצמי בתיאום מראש בלבד", None) is (
        Category.SELF_PICKUP
    )
    assert config.unmatched_shipping("הזמנה חדשה", "דואר רשום")
    assert not config.unmatched_shipping("הזמנה חדשה", "שליח עד הבית")
    assert not config.unmatched_shipping("בוטל", "דואר רשום")
    # Two stages with the same text, or a stage that takes all before another: refused.
    for clash in (
        {"match_regular": "נקודות"},
        {"match_regular": ""},
        {"match_pickup_points": " "},
    ):
        with pytest.raises(ValidationError):
            WarehouseConfig.model_validate({**base, **clash})
    # The last of them may take whatever the others leave.
    rest = WarehouseConfig.model_validate({**base, "match_self_pickup": ""})
    assert rest.stage_of("הזמנה חדשה", "דואר רשום", None) is Category.SELF_PICKUP
    # Without paid statuses payment is not checked, and nothing is filtered by it.
    unchecked = WarehouseConfig.model_validate({**base, "paid_statuses": []})
    assert unchecked.stage_of("הזמנה חדשה", "שליח עד הבית", "נכשל") is Category.REGULAR
    assert all(listing.payment_status is None for listing in unchecked.listings)
