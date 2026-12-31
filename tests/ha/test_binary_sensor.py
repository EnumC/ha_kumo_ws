"""Binary sensors: creation per setup method, states and availability."""

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.domain.enums import LinkState
from custom_components.ha_kumo_ws.pykumo2.domain.state import Cn105Telemetry

from .conftest import (
    SERIAL,
    SERIAL2,
    Fakes,
    cloud_ws_entry,
    heat_status,
    setup_entry,
    setup_local,
    zone,
)

PREFIX = f"mitsubishi_comfort_{SERIAL}"


def _entity_id(hass: HomeAssistant, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("binary_sensor", DOMAIN, f"{PREFIX}_{key}")
    assert entity_id is not None, key
    return entity_id


def _state(hass: HomeAssistant, key: str) -> str:
    state = hass.states.get(_entity_id(hass, key))
    assert state is not None
    return state.state


def _keys(hass: HomeAssistant, entry_id: str) -> set[str]:
    registry = er.async_get(hass)
    return {
        e.unique_id.removeprefix(f"{PREFIX}_")
        for e in er.async_entries_for_config_entry(registry, entry_id)
        if e.domain == "binary_sensor"
    }


async def test_cloud_ws_has_no_local_only_entities(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    assert _keys(hass, entry.entry_id) == {"filter_dirty", "cloud_connected"}
    assert _state(hass, "cloud_connected") == "on"
    assert _state(hass, "filter_dirty") == "unknown"


async def test_local_states(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    entity_registry_enabled_by_default: None,
) -> None:
    coordinator = await setup_local(
        hass, fakes, hass_storage, cn105_enabled=True, cn105_codes=[3, 9, 6]
    )
    entry_id = coordinator.config_entry.entry_id
    assert _keys(hass, entry_id) == {"filter_dirty", "compressor_running", "local_reachable"}
    assert _state(hass, "local_reachable") == "on"

    fakes.local.status[SERIAL] = heat_status(
        filter_dirty=True, cn105=Cn105Telemetry(operating=True)
    )
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _state(hass, "filter_dirty") == "on"
    assert _state(hass, "compressor_running") == "on"


async def test_removes_retired_defrost_and_standby(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry()
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for key in ("defrost", "standby"):
        registry.async_get_or_create("binary_sensor", DOMAIN, f"{PREFIX}_{key}", config_entry=entry)
    sub_mode = registry.async_get_or_create(
        "sensor", DOMAIN, f"{PREFIX}_sub_mode", config_entry=entry
    )
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert _keys(hass, entry.entry_id) == {"filter_dirty", "cloud_connected"}
    assert registry.async_get(sub_mode.entity_id) is not None


async def test_compressor_enabled_with_cn105(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(
        hass, fakes, hass_storage, cn105_enabled=True, cn105_codes=[3, 9, 6]
    )
    fakes.local.status[SERIAL] = heat_status(cn105=Cn105Telemetry(operating=True))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    entity_id = _entity_id(hass, "compressor_running")
    assert er.async_get(hass).async_get(entity_id).disabled_by is None  # type: ignore[union-attr]
    assert _state(hass, "compressor_running") == "on"


@pytest.mark.parametrize(
    ("link_state", "reachable"),
    [
        (LinkState.LOCAL_DEGRADED, "on"),
        (LinkState.RECOVERING, "on"),
        (LinkState.AUTH_STALE, "off"),
        (LinkState.ADDRESS_LOST, "off"),
    ],
)
async def test_local_reachable_follows_link(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    link_state: LinkState,
    reachable: str,
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    coordinator.link._set_state(link_state)
    await hass.async_block_till_done()
    assert _state(hass, "local_reachable") == reachable
    # Local-only entry: unit flags need a route, the reachability flag does not.
    expected = "unavailable" if reachable == "off" else "unknown"
    assert _state(hass, "filter_dirty") == expected


async def test_new_device_adds_entities(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    fakes.rest.zones["site1"].append(zone(SERIAL2, "Redacted D"))
    await entry.runtime_data.async_refresh_inventory()
    await hass.async_block_till_done()
    registry = er.async_get(hass)
    for key in ("filter_dirty", "cloud_connected"):
        assert registry.async_get_entity_id(
            "binary_sensor", DOMAIN, f"mitsubishi_comfort_{SERIAL2}_{key}"
        )
