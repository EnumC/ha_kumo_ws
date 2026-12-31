"""Availability and cloud/local precedence."""

from typing import Any

from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.coordinator import KumoDeviceCoordinator
from custom_components.ha_kumo_ws.pykumo2.cloud.codec import CloudCodec
from custom_components.ha_kumo_ws.pykumo2.domain.enums import HvacMode, LinkState, TempSource
from custom_components.ha_kumo_ws.pykumo2.domain.state import StatePatch
from custom_components.ha_kumo_ws.pykumo2.errors import LocalConnectionError
from custom_components.ha_kumo_ws.pykumo2.transport import Node, TransportKind

from .conftest import (
    SERIAL,
    USERNAME,
    Fakes,
    cloud_fetch_entry,
    cloud_ws_entry,
    heat_status,
    seed_store,
    setup_entry,
    unit,
    zone,
)

CLIMATE = "climate.redacted_c"
STALE = {
    "operationMode": "off",
    "power": 0,
    "connected": False,
    "tempSource": "unset",
    "activeThermistor": "unset",
}


async def _setup_auto(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> tuple[MockConfigEntry, KumoDeviceCoordinator]:
    """Auto entry with local credentials; the cloud zone is stale and disconnected."""
    seed_store(hass_storage, USERNAME, unit())
    fakes.rest.zones["site1"] = [zone(**STALE)]
    fakes.local.status[SERIAL] = heat_status(mode=HvacMode.COOL, room_temp=23.0)
    entry = cloud_fetch_entry()
    await setup_entry(hass, entry)
    return entry, entry.runtime_data.coordinators[SERIAL]


def _stale_patch(name: str = "Redacted B") -> StatePatch:
    decoded = CloudCodec().decode_zone(zone(name=name, **STALE))
    assert decoded is not None
    return StatePatch(TransportKind.CLOUD, decoded[1], 0.0)


async def test_local_link_ignores_cloud_disconnected(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _entry, coordinator = await _setup_auto(hass, fakes, hass_storage)
    assert coordinator.link_is_local
    assert coordinator.data.connected is False
    assert coordinator.device_available
    state = hass.states.get(CLIMATE)
    assert state is not None and state.state == "cool"
    assert hass.states.get("binary_sensor.redacted_c_kumo_cloud_connection").state == "off"  # type: ignore[union-attr]


async def test_fallback_link_honours_cloud_disconnected(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _entry, coordinator = await _setup_auto(hass, fakes, hass_storage)
    coordinator.link._set_state(LinkState.CLOUD_FALLBACK)
    await hass.async_block_till_done()
    assert not coordinator.device_available
    assert hass.states.get(CLIMATE).state == "unavailable"  # type: ignore[union-attr]


async def test_cloud_ws_honours_cloud_disconnected(hass: HomeAssistant, fakes: Fakes) -> None:
    fakes.rest.zones["site1"] = [zone(connected=False)]
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    assert not entry.runtime_data.coordinators[SERIAL].device_available
    assert hass.states.get(CLIMATE).state == "unavailable"  # type: ignore[union-attr]


async def test_stale_seed_dropped_while_local(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    async def fail(serial: str, nodes: frozenset[Node]) -> StatePatch:
        raise LocalConnectionError("timeout")

    fakes.local.async_fetch = fail  # type: ignore[method-assign]
    _entry, coordinator = await _setup_auto(hass, fakes, hass_storage)
    assert coordinator.link.state is LinkState.LOCAL_DEGRADED
    data = coordinator.data
    assert data.name == "Redacted C" and data.model_number == "MSZ-TEST"
    assert data.connected is False and data.error_code == "A0"
    assert data.power is None and data.mode is None and data.sp_heat is None
    assert data.temp_source is None and data.wifi_rssi is None
    for entity_id in (
        "select.redacted_c_temperature_source",
        "sensor.redacted_c_active_thermistor",
    ):
        assert hass.states.get(entity_id).state == "unknown"  # type: ignore[union-attr]


async def test_cloud_patch_while_local_keeps_local_state(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _entry, coordinator = await _setup_auto(hass, fakes, hass_storage)
    coordinator.async_handle_push(_stale_patch())
    data = coordinator.data
    assert data.name == "Redacted B" and data.connected is False
    assert data.power is True and data.mode is HvacMode.COOL
    assert data.sp_heat == 21.0 and data.room_temp == 23.0
    assert data.temp_source is None and data.wifi_rssi is None


async def test_cloud_patch_applies_in_fallback(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _entry, coordinator = await _setup_auto(hass, fakes, hass_storage)
    coordinator.link._set_state(LinkState.CLOUD_FALLBACK)
    coordinator.async_handle_push(_stale_patch())
    data = coordinator.data
    assert data.name == "Redacted B" and data.connected is False
    assert data.power is False
    assert data.temp_source is TempSource.UNSET and data.wifi_rssi == -55


async def test_error_code_from_details_with_cached_model(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    seed_store(hass_storage, USERNAME, unit(), meta={SERIAL: {"model": "MSZ-CACHED"}})
    bare = zone()
    del bare["adapter"]["twoFiguresCode"]
    fakes.rest.zones["site1"] = [bare]
    fakes.rest.device_details[SERIAL] = {"twoFiguresCode": "E6"}
    fakes.local.status[SERIAL] = heat_status(mode=HvacMode.COOL, room_temp=23.0)
    entry = cloud_fetch_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data.coordinators[SERIAL]
    assert coordinator.link_is_local
    assert coordinator.data.error_code == "E6"

    fakes.rest.device_details[SERIAL] = {"twoFiguresCode": "A0"}
    await entry.runtime_data.async_refresh_inventory()
    await hass.async_block_till_done()
    assert coordinator.data.error_code == "A0"
    assert coordinator.data.mode is HvacMode.COOL
