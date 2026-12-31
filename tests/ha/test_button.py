"""Buttons: reboot adapter and credential refresh."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.button import DOMAIN as BUTTON_DOMAIN
from homeassistant.components.button import SERVICE_PRESS
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.credentials.service import RefreshResult
from custom_components.ha_kumo_ws.pykumo2.domain.commands import RebootAdapter
from custom_components.ha_kumo_ws.pykumo2.domain.enums import LinkState

from .conftest import (
    SERIAL,
    Fakes,
    cloud_fetch_entry,
    cloud_ws_entry,
    seed_store,
    setup_entry,
    setup_local,
    unit,
)

REBOOT = "button.redacted_a_reboot_adapter"
USERNAME_STORE = "redacted@example.com"


async def _press(hass: HomeAssistant, entity_id: str) -> None:
    await hass.services.async_call(
        BUTTON_DOMAIN, SERVICE_PRESS, {"entity_id": entity_id}, blocking=True
    )


def _button_ids(hass: HomeAssistant, entry_id: str) -> set[str]:
    registry = er.async_get(hass)
    return {
        e.unique_id
        for e in er.async_entries_for_config_entry(registry, entry_id)
        if e.domain == "button"
    }


async def test_cloud_ws_has_no_buttons(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    assert _button_ids(hass, entry.entry_id) == set()


async def test_reboot_disabled_by_default(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(
        "button", DOMAIN, f"mitsubishi_comfort_{SERIAL}_reboot_adapter"
    )
    assert entity_id is not None
    assert registry.async_get(entity_id).disabled_by is not None  # type: ignore[union-attr]
    assert _button_ids(hass, coordinator.config_entry.entry_id) == {
        f"mitsubishi_comfort_{SERIAL}_reboot_adapter"
    }


async def test_reboot_routes_through_coordinator(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    entity_registry_enabled_by_default: None,
) -> None:
    await setup_local(hass, fakes, hass_storage)
    await _press(hass, REBOOT)
    assert fakes.local.executed == [(SERIAL, RebootAdapter())]


async def test_reboot_unavailable_when_link_not_local(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    entity_registry_enabled_by_default: None,
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    assert hass.states.get(REBOOT).state != "unavailable"  # type: ignore[union-attr]
    coordinator.link._set_state(LinkState.ADDRESS_LOST)
    await hass.async_block_till_done()
    assert hass.states.get(REBOOT).state == "unavailable"  # type: ignore[union-attr]
    coordinator.link._set_state(LinkState.RECOVERING)
    await hass.async_block_till_done()
    assert hass.states.get(REBOOT).state != "unavailable"  # type: ignore[union-attr]


async def test_refresh_credentials_button(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    seed_store(hass_storage, USERNAME_STORE, unit())
    entry = cloud_fetch_entry()
    await setup_entry(hass, entry)
    hub = entry.runtime_data
    refresh = AsyncMock(return_value=RefreshResult(refreshed=[SERIAL]))
    hub.credentials.async_request_refresh = refresh
    entity_id = "button.kumo_fetch_refresh_local_credentials"
    await _press(hass, entity_id)
    refresh.assert_awaited_once_with([SERIAL], reason="manual", force=True)

    refresh.return_value = RefreshResult(error="no_cloud_login")
    with pytest.raises(HomeAssistantError):
        await _press(hass, entity_id)
