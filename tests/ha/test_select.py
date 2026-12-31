"""Temperature source select."""

from typing import Any

import pytest
from homeassistant.components.select import DOMAIN as SELECT_DOMAIN
from homeassistant.components.select import SERVICE_SELECT_OPTION
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.domain.commands import SetTempSource
from custom_components.ha_kumo_ws.pykumo2.domain.enums import LinkState, TempSource
from custom_components.ha_kumo_ws.pykumo2.domain.state import WirelessSensor

from .conftest import SERIAL, Fakes, cloud_ws_entry, heat_status, setup_entry, setup_local

ENTITY = "select.redacted_a_temperature_source"


async def test_cloud_ws_has_no_select(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    registry = er.async_get(hass)
    assert (
        registry.async_get_entity_id(
            "select", DOMAIN, f"mitsubishi_comfort_{SERIAL}_temperature_source"
        )
        is None
    )


async def test_options_exclude_empty_sensor_slots(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    state = hass.states.get(ENTITY)
    assert state is not None
    assert state.attributes["options"] == ["returnair", "remote", "api_setup_required"]

    sensors = (WirelessSensor(index=1, uuid="abc"),)
    fakes.local.status[SERIAL] = heat_status(temp_source=TempSource.SENSOR1, sensors=sensors)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get(ENTITY)
    assert state is not None and state.state == "sensor1"
    assert state.attributes["options"] == ["sensor1", "returnair", "remote", "api_setup_required"]


async def test_missing_source_is_unknown(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await setup_local(hass, fakes, hass_storage)
    assert hass.states.get(ENTITY).state == "unknown"  # type: ignore[union-attr]


async def test_unset_source_is_shown(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    fakes.local.status[SERIAL] = heat_status(temp_source=TempSource.UNSET)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get(ENTITY)
    assert state is not None and state.state == "unset"
    assert state.attributes["options"] == ["returnair", "remote", "api_setup_required", "unset"]

    with pytest.raises(HomeAssistantError) as err:
        await _select(hass, "unset")
    assert err.value.translation_key == "temp_source_not_settable"
    assert fakes.local.executed == []

    await _select(hass, "returnair")
    assert fakes.local.executed == [(SERIAL, SetTempSource(TempSource.RETURNAIR))]
    state = hass.states.get(ENTITY)
    assert state is not None and state.state == "returnair"
    assert "unset" not in state.attributes["options"]


async def test_select_sends_command(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    await _select(hass, "remote")
    assert fakes.local.executed == [(SERIAL, SetTempSource(TempSource.REMOTE))]
    assert coordinator.data.temp_source is TempSource.REMOTE
    assert hass.states.get(ENTITY).state == "remote"  # type: ignore[union-attr]


async def test_api_needs_remote_temp_mapping(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await setup_local(hass, fakes, hass_storage)
    with pytest.raises(HomeAssistantError) as err:
        await _select(hass, "api_setup_required")
    assert err.value.translation_key == "api_setup_required"
    with pytest.raises(HomeAssistantError):
        await _select(hass, "api")
    assert fakes.local.executed == []


async def test_api_offered_when_mapped(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    mapping = {SERIAL: {"entity_id": "sensor.room", "interval": 20, "manage_source": False}}
    await setup_local(hass, fakes, hass_storage, remote_temp=mapping)
    state = hass.states.get(ENTITY)
    assert state is not None and state.attributes["options"] == ["returnair", "remote", "api"]
    await _select(hass, "api")
    assert fakes.local.executed == [(SERIAL, SetTempSource(TempSource.API))]
    assert hass.states.get(ENTITY).state == "api"  # type: ignore[union-attr]


async def test_external_api_shown_when_unmapped(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    fakes.local.status[SERIAL] = heat_status(temp_source=TempSource.API)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get(ENTITY)
    assert state is not None and state.state == "api"
    assert state.attributes["options"] == ["returnair", "remote", "api"]
    with pytest.raises(HomeAssistantError) as err:
        await _select(hass, "api")
    assert err.value.translation_key == "api_setup_required"
    assert fakes.local.executed == []


async def _select(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call(
        SELECT_DOMAIN,
        SERVICE_SELECT_OPTION,
        {"entity_id": ENTITY, "option": option},
        blocking=True,
    )


@pytest.mark.parametrize(
    ("link_state", "available"),
    [
        (LinkState.LOCAL_DEGRADED, True),
        (LinkState.RECOVERING, True),
        (LinkState.AUTH_STALE, False),
        (LinkState.ADDRESS_LOST, False),
    ],
)
async def test_availability_per_link_state(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    link_state: LinkState,
    available: bool,
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    coordinator.link._set_state(link_state)
    await hass.async_block_till_done()
    assert (hass.states.get(ENTITY).state != "unavailable") is available  # type: ignore[union-attr]
