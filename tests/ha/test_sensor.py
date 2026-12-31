"""Sensor unique ids, dynamic discovery and hub sensors."""

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.domain.enums import LinkState, TempSource
from custom_components.ha_kumo_ws.pykumo2.domain.state import WirelessSensor

from .conftest import SERIAL, Fakes, cloud_ws_entry, heat_status, setup_entry, setup_local, zone

PREFIX = f"mitsubishi_comfort_{SERIAL}"


def _unique_ids(hass: HomeAssistant, entry_id: str) -> set[str]:
    registry = er.async_get(hass)
    return {e.unique_id for e in er.async_entries_for_config_entry(registry, entry_id)}


async def test_cloud_ws_unique_ids(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    assert _unique_ids(hass, entry.entry_id) == {
        PREFIX,
        f"{PREFIX}_wifi_rssi",
        f"{PREFIX}_two_figures_code",
        f"{PREFIX}_active_transport",
        f"{PREFIX}_link_state",
        f"{PREFIX}_local_temperature_calibration",
        f"{PREFIX}_filter_dirty",
        f"{PREFIX}_cloud_connected",
        f"mitsubishi_comfort_{entry.entry_id}_cloud_calls_last_hour",
        f"mitsubishi_comfort_{entry.entry_id}_cloud_rate_limit_remaining",
    }
    assert hass.states.get("sensor.redacted_c_wi_fi_signal").state == "-55"  # type: ignore[union-attr]
    assert hass.states.get("sensor.redacted_c_error_code").state == "A0"  # type: ignore[union-attr]
    assert hass.states.get("sensor.redacted_c_link_state").state == "cloud_only"  # type: ignore[union-attr]
    assert hass.states.get("sensor.redacted_c_active_connection").state == "cloud"  # type: ignore[union-attr]


async def test_hub_sensors_track_ledger(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    calls = hass.states.get("sensor.mitsubishi_comfort_cloud_calls_last_hour")
    assert calls is not None and int(calls.state) >= 1
    before = int(calls.state)
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.redacted_c", "temperature": 22},
        blocking=True,
    )
    await hass.async_block_till_done()
    calls = hass.states.get("sensor.mitsubishi_comfort_cloud_calls_last_hour")
    assert calls is not None and int(calls.state) == before + 1


async def test_local_has_no_hub_or_offset_entities(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    ids = _unique_ids(hass, coordinator.config_entry.entry_id)
    assert not any("cloud_" in uid for uid in ids)
    assert f"{PREFIX}_local_temperature_calibration" not in ids
    assert hass.states.get("sensor.redacted_a_active_connection").state == "local"  # type: ignore[union-attr]


async def test_wireless_sensor_and_humidity_discovery(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    entry_id = coordinator.config_entry.entry_id
    assert f"{PREFIX}_humidity" not in _unique_ids(hass, entry_id)

    sensor = WirelessSensor(
        index=0, uuid="abc", temperature=19.5, humidity=40, battery=90, rssi=-60
    )
    fakes.local.status[SERIAL] = heat_status(sensors=(sensor,))
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    ids = _unique_ids(hass, entry_id)
    for key in ("temperature", "battery", "rssi"):
        assert f"{PREFIX}_sensor_abc_{key}" in ids
    assert f"{PREFIX}_humidity" in ids
    registry = er.async_get(hass)
    rssi = registry.async_get_entity_id("sensor", DOMAIN, f"{PREFIX}_sensor_abc_rssi")
    assert rssi is not None and registry.async_get(rssi).disabled_by is not None  # type: ignore[union-attr]
    temp = registry.async_get_entity_id("sensor", DOMAIN, f"{PREFIX}_sensor_abc_temperature")
    assert temp is not None and hass.states.get(temp).state == "19.5"  # type: ignore[union-attr]
    humidity = registry.async_get_entity_id("sensor", DOMAIN, f"{PREFIX}_humidity")
    assert humidity is not None and hass.states.get(humidity).state == "40"  # type: ignore[union-attr]

    # Re-polls do not add duplicates; a removed sensor goes unavailable.
    fakes.local.status[SERIAL] = heat_status(sensors=())
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _unique_ids(hass, entry_id) == ids
    assert hass.states.get(temp).state == "unavailable"  # type: ignore[union-attr]


async def test_new_device_adds_sensors(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    fakes.rest.zones["site1"].append(zone("REDACTED_SERIAL_2", "Redacted D"))
    await entry.runtime_data.async_refresh_inventory()
    await hass.async_block_till_done()
    assert hass.states.get("sensor.redacted_d_link_state") is not None


async def test_active_thermistor_shows_raw_value(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    assert f"{PREFIX}_active_thermistor" in _unique_ids(hass, coordinator.config_entry.entry_id)
    entity_id = "sensor.redacted_a_active_thermistor"
    assert hass.states.get(entity_id).state == "unknown"  # type: ignore[union-attr]
    for source in (TempSource.UNSET, TempSource.RETURNAIR, TempSource.API):
        fakes.local.status[SERIAL] = heat_status(active_thermistor=source)
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert hass.states.get(entity_id).state == source.value  # type: ignore[union-attr]
    coordinator.link._set_state(LinkState.ADDRESS_LOST)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "unavailable"  # type: ignore[union-attr]
