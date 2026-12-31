"""Diagnostics never leak secrets or identifiers."""

import json
from typing import Any

from homeassistant.core import HomeAssistant

from custom_components.ha_kumo_ws.diagnostics import async_get_config_entry_diagnostics

from .conftest import (
    CRYPTO,
    MAC,
    PASSWORD,
    PASSWORD_B64,
    SERIAL,
    USERNAME,
    Fakes,
    cloud_fetch_entry,
    seed_store,
    setup_entry,
    unit,
)


async def test_diagnostics_redacted(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    seed_store(hass_storage, USERNAME, unit(address="192.0.2.10"))
    entry = cloud_fetch_entry(ip_overrides={SERIAL: "192.0.2.10"})
    await setup_entry(hass, entry)

    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = json.dumps(diag, default=str)
    for secret in (PASSWORD, USERNAME, SERIAL, MAC, CRYPTO, PASSWORD_B64, "192.0.2.10"):
        assert secret not in text, secret
    assert diag["setup_method"] == "cloud_fetch"
    assert diag["policy"]["has_local"] and diag["policy"]["has_cloud"]
    device = diag["devices"][0]
    assert device["device"] == "device_0"
    assert device["link_state"] == "local_ok"
    assert device["has_local_credentials"] is True
    assert diag["entry"]["data"]["password"] == "**REDACTED**"
    assert diag["cloud"]["total_calls"] >= 1
