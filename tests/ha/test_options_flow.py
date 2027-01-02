"""Options flow: menus, connection, network, CN105, remote temp, credentials."""

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType, InvalidData
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import (
    CONF_CIDRS,
    CONF_CN105_CODES,
    CONF_CN105_ENABLED,
    CONF_CN105_INTERVAL,
    CONF_CONNECTION_MODE,
    CONF_FAHRENHEIT_TABLE,
    CONF_FAN_PARK,
    CONF_IP_OVERRIDES,
    CONF_POLL_INTERVAL,
    CONF_REFRESH_ON_CONNECT,
    CONF_SOCKET_IDLE_DISCONNECT,
    CONF_TARGET_TEMP_STEP,
)
from custom_components.ha_kumo_ws.pykumo2.credentials import codec
from custom_components.ha_kumo_ws.pykumo2.credentials.service import RefreshResult
from custom_components.ha_kumo_ws.smart_control import ControlOptions
from custom_components.ha_kumo_ws.storage import storage_key

from .conftest import (
    CRYPTO,
    LOCAL_UNIQUE_ID,
    PASSWORD,
    PASSWORD_B64,
    SERIAL,
    SERIAL2,
    USERNAME,
    Fakes,
    cloud_fetch_entry,
    cloud_ws_entry,
    local_entry,
    seed_store,
    setup_entry,
    setup_local,
    unit,
)

Storage = dict[str, Any]


async def _init(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    return await hass.config_entries.options.async_init(entry.entry_id)


async def _step(
    hass: HomeAssistant, result: dict[str, Any], user_input: dict[str, Any]
) -> dict[str, Any]:
    return await hass.config_entries.options.async_configure(result["flow_id"], user_input)


async def _goto(hass: HomeAssistant, entry: MockConfigEntry, *steps: str) -> dict[str, Any]:
    result = await _init(hass, entry)
    for step in steps:
        result = await _step(hass, result, {"next_step_id": step})
    return result


async def _progress(hass: HomeAssistant, result: dict[str, Any]) -> dict[str, Any]:
    """Drive a progress step to its next form."""
    assert result["type"] is FlowResultType.SHOW_PROGRESS
    await hass.async_block_till_done()
    return await hass.config_entries.options.async_configure(result["flow_id"])


def _fields(result: dict[str, Any]) -> dict[str, Any]:
    return {str(key): key for key in result["data_schema"].schema}


def _stored_unit(hass_storage: Storage, serial: str = SERIAL) -> dict[str, Any]:
    return hass_storage[storage_key(LOCAL_UNIQUE_ID)]["data"]["units"][serial]


def _with_login(entry: MockConfigEntry) -> MockConfigEntry:
    return MockConfigEntry(
        domain=entry.domain,
        version=entry.version,
        unique_id=entry.unique_id,
        title=entry.title,
        data={**entry.data, CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD},
        options=dict(entry.options),
    )


# menu


async def test_menu_cloud_ws(hass: HomeAssistant, fakes: Fakes, hass_storage: Storage) -> None:
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    result = await _init(hass, entry)
    assert result["type"] is FlowResultType.MENU and result["step_id"] == "init"
    assert result["menu_options"] == ["connection", "climate", "fan_park", "remote_temp"]


async def test_menu_local(hass: HomeAssistant, fakes: Fakes, hass_storage: Storage) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    result = await _init(hass, entry)
    assert result["menu_options"] == [
        "connection",
        "climate",
        "fan_park",
        "network",
        "cn105",
        "remote_temp",
        "credentials",
    ]


# climate


@pytest.mark.parametrize("make", [cloud_ws_entry, cloud_fetch_entry])
async def test_climate_step(hass: HomeAssistant, fakes: Fakes, make: Any) -> None:
    entry = make(other_option=5)
    entry.add_to_hass(hass)
    result = await _goto(hass, entry, "climate")
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "climate"
    selector = result["data_schema"].schema[_fields(result)[CONF_TARGET_TEMP_STEP]]
    assert selector.config["options"] == ["auto", "half", "whole"]
    table = _fields(result)[CONF_FAHRENHEIT_TABLE]
    assert table.description == {"suggested_value": "off"}
    selector = result["data_schema"].schema[table]
    assert selector.config["options"] == ["off", "standard", "msz_a24na"]
    result = await _step(
        hass, result, {CONF_TARGET_TEMP_STEP: "whole", CONF_FAHRENHEIT_TABLE: "standard"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_TARGET_TEMP_STEP] == "whole"
    assert entry.options[CONF_FAHRENHEIT_TABLE] == "standard"
    assert entry.options["other_option"] == 5


# connection


async def test_connection_local_backup_no_login(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    result = await _goto(hass, entry, "connection")
    assert result["step_id"] == "connection"
    assert set(_fields(result)) == {CONF_POLL_INTERVAL}


async def test_connection_local_backup_with_login(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = _with_login(local_entry())
    entry.add_to_hass(hass)
    result = await _goto(hass, entry, "connection")
    fields = _fields(result)
    assert CONF_SOCKET_IDLE_DISCONNECT in fields and CONF_REFRESH_ON_CONNECT in fields
    selector = result["data_schema"].schema[fields[CONF_CONNECTION_MODE]]
    assert selector.config["options"] == ["auto", "local_only", "cloud_only"]


async def test_connection_cloud_fetch_modes(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_fetch_entry()
    entry.add_to_hass(hass)
    result = await _goto(hass, entry, "connection")
    fields = _fields(result)
    selector = result["data_schema"].schema[fields[CONF_CONNECTION_MODE]]
    assert selector.config["options"] == ["auto", "local_only", "cloud_only"]


async def test_connection_cloud_ws_fields(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry()
    entry.add_to_hass(hass)
    result = await _goto(hass, entry, "connection")
    assert set(_fields(result)) == {
        CONF_POLL_INTERVAL,
        CONF_SOCKET_IDLE_DISCONNECT,
        CONF_REFRESH_ON_CONNECT,
    }


async def test_connection_saves_and_reloads(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    entry = cloud_fetch_entry()
    await setup_entry(hass, entry)
    old_hub = entry.runtime_data
    result = await _goto(hass, entry, "connection")
    result = await _step(
        hass,
        result,
        {
            CONF_CONNECTION_MODE: "auto",
            CONF_POLL_INTERVAL: 60,
            CONF_SOCKET_IDLE_DISCONNECT: 600,
            CONF_REFRESH_ON_CONNECT: True,
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options[CONF_POLL_INTERVAL] == 60
    assert isinstance(entry.options[CONF_POLL_INTERVAL], int)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data is not old_hub


# network


async def test_network_invalid_cidr(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    for bad in ("10.0.0.0/16", "garbage"):
        result = await _goto(hass, entry, "network")
        result = await _step(hass, result, {CONF_CIDRS: [bad], "rescan": False})
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {CONF_CIDRS: "invalid_cidr"}


async def test_network_saves_cidrs(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    result = await _goto(hass, entry, "network")
    result = await _step(hass, result, {CONF_CIDRS: ["192.0.2.0/24"], "rescan": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_CIDRS] == ["192.0.2.0/24"]
    await hass.async_block_till_done()


async def test_network_pin(hass: HomeAssistant, fakes: Fakes, hass_storage: Storage) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    result = await _goto(hass, entry, "network")
    result = await _step(hass, result, {"unit": SERIAL, "rescan": False})
    assert result["step_id"] == "network_pin"
    bad = await _step(hass, result, {"address": "not-an-ip"})
    assert bad["type"] is FlowResultType.FORM and bad["errors"] == {"address": "invalid_ip"}
    done = await _step(hass, result, {"address": "192.0.2.50"})
    assert done["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_IP_OVERRIDES] == {SERIAL: "192.0.2.50"}
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert _stored_unit(hass_storage)["address_pinned"] is True
    assert _stored_unit(hass_storage)["address"] == "192.0.2.50"


async def test_network_clear_pin(hass: HomeAssistant, fakes: Fakes, hass_storage: Storage) -> None:
    await setup_local(hass, fakes, hass_storage, **{CONF_IP_OVERRIDES: {SERIAL: "192.0.2.50"}})
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    assert _stored_unit(hass_storage)["address_pinned"] is True
    result = await _goto(hass, entry, "network")
    result = await _step(hass, result, {"unit": SERIAL, "rescan": False})
    result = await _step(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert SERIAL not in entry.options[CONF_IP_OVERRIDES]
    await hass.async_block_till_done()
    assert _stored_unit(hass_storage)["address_pinned"] is False


async def test_network_rescan(hass: HomeAssistant, fakes: Fakes, hass_storage: Storage) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]

    async def discover(*_: Any) -> dict[str, str]:
        return {SERIAL: "192.0.2.77"}

    with patch("custom_components.ha_kumo_ws.config_flow.async_discover_addresses", discover):
        result = await _goto(hass, entry, "network")
        result = await _step(hass, result, {"rescan": True})
        result = await _progress(hass, result)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "rescan_result"
    assert result["description_placeholders"]["found"] == "1"
    result = await _step(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert _stored_unit(hass_storage)["address"] == "192.0.2.77"


# cn105


async def test_cn105(hass: HomeAssistant, fakes: Fakes, hass_storage: Storage) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    result = await _goto(hass, entry, "cn105")
    low = {CONF_CN105_ENABLED: True, CONF_CN105_CODES: ["3"], CONF_CN105_INTERVAL: 60}
    with pytest.raises(InvalidData):
        await _step(hass, result, low)
    result = await _step(
        hass,
        result,
        {CONF_CN105_ENABLED: True, CONF_CN105_CODES: ["9", "3", "6"], CONF_CN105_INTERVAL: 120},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_CN105_CODES] == [3, 9, 6]
    assert entry.options[CONF_CN105_INTERVAL] == 120
    assert isinstance(entry.options[CONF_CN105_INTERVAL], int)
    assert entry.options[CONF_CN105_ENABLED] is True
    await hass.async_block_till_done()


# smart control

FAN = {"smart_fan": False, "full_speed_at": 2.0, "fan_hysteresis": 0.25, "fan_hold": 120}
AUTO_OFF = {
    "enabled": False,
    "off_margin": 0.5,
    "restart_margin": 1.0,
    "dwell": 3,
    "idle_dwell": 1,
    "min_on": 10,
    "min_off": 5,
}
STORED_DEFAULTS = {
    **FAN,
    **AUTO_OFF,
    "dwell": 180,
    "idle_dwell": 60,
    "min_on": 600,
    "min_off": 300,
}


def _sections(result: dict[str, Any]) -> dict[str, Any]:
    schema = result["data_schema"].schema
    return {str(key): value for key, value in schema.items() if str(key) != "use_defaults"}


def _use_defaults(result: dict[str, Any]) -> bool:
    key = next(key for key in result["data_schema"].schema if str(key) == "use_defaults")
    return bool(key.description["suggested_value"])


def _section_fields(result: dict[str, Any], name: str) -> dict[str, Any]:
    schema = _sections(result)[name].schema.schema
    return {str(key): (key, value) for key, value in schema.items()}


def _control_suggested(result: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        name: {
            field: key.description["suggested_value"]
            for field, (key, _) in _section_fields(result, name).items()
        }
        for name in _sections(result)
    }


def _bounds(result: dict[str, Any], name: str) -> dict[str, tuple[Any, Any, Any]]:
    bounds = {}
    for field, (_, selector) in _section_fields(result, name).items():
        config = selector.config
        if "min" in config:
            bounds[field] = (config["min"], config["max"], config["unit_of_measurement"])
    return bounds


async def _unit_step(hass: HomeAssistant, entry: MockConfigEntry) -> dict[str, Any]:
    result = await _goto(hass, entry, "fan_park")
    return await _step(hass, result, {"unit": SERIAL})


async def test_smart_control_enable_and_disable(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    result = await _goto(hass, entry, "fan_park")
    assert result["step_id"] == "fan_park"
    assert result["description_placeholders"] == {"enabled": "-"}
    units = result["data_schema"].schema["unit"].config["options"]
    assert units == [{"value": SERIAL, "label": f"Redacted A ({SERIAL})"}]
    result = await _step(hass, result, {"unit": SERIAL})
    assert result["step_id"] == "fan_park_unit"
    assert result["description_placeholders"] == {"unit": f"Redacted A ({SERIAL})"}
    assert list(_sections(result)) == ["fan", "auto_off"]
    assert _use_defaults(result)
    assert _control_suggested(result) == {"fan": FAN, "auto_off": AUTO_OFF}
    assert _bounds(result, "fan") == {
        "full_speed_at": (1.0, 5.0, "°C"),
        "fan_hysteresis": (0.0, 1.0, "°C"),
        "fan_hold": (30, 900, "s"),
    }
    assert _bounds(result, "auto_off") == {
        "off_margin": (0.0, 2.0, "°C"),
        "restart_margin": (0.5, 3.0, "°C"),
        "dwell": (1, 30, "min"),
        "idle_dwell": (0, 10, "min"),
        "min_on": (0, 60, "min"),
        "min_off": (3, 60, "min"),
    }
    fan = {**FAN, "smart_fan": True, "full_speed_at": 3.0, "fan_hysteresis": 0.5, "fan_hold": 300}
    auto_off = {**AUTO_OFF, "enabled": True, "restart_margin": 1.5, "dwell": 4, "min_off": 10}
    result = await _step(hass, result, {"fan": fan, "auto_off": auto_off})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    stored = {
        **STORED_DEFAULTS,
        "smart_fan": True,
        "full_speed_at": 3.0,
        "fan_hysteresis": 0.5,
        "fan_hold": 300,
        "enabled": True,
        "restart_margin": 1.5,
        "dwell": 240,
        "min_off": 600,
    }
    assert entry.options[CONF_FAN_PARK] == {SERIAL: stored}
    await hass.async_block_till_done()
    controller = entry.runtime_data.controllers[SERIAL]
    assert controller.options == ControlOptions(
        smart_fan=True,
        full_speed_at=3.0,
        fan_hysteresis=0.5,
        fan_hold=300,
        auto_off=True,
        restart_margin=1.5,
        dwell=240,
        min_off=600,
    )

    result = await _goto(hass, entry, "fan_park")
    assert result["description_placeholders"] == {"enabled": f"Redacted A ({SERIAL})"}
    result = await _step(hass, result, {"unit": SERIAL})
    assert not _use_defaults(result)
    assert _control_suggested(result) == {"fan": fan, "auto_off": auto_off}
    result = await _step(hass, result, {"fan": FAN, "auto_off": AUTO_OFF})
    assert entry.options[CONF_FAN_PARK] == {}
    await hass.async_block_till_done()
    assert entry.runtime_data.controllers == {}


@pytest.mark.parametrize(
    ("fan", "auto_off", "smart_fan", "auto"),
    [({"smart_fan": True}, {}, True, False), ({}, {"enabled": True}, False, True)],
)
async def test_smart_control_either_feature_starts_controller(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: Storage,
    fan: dict[str, Any],
    auto_off: dict[str, Any],
    smart_fan: bool,
    auto: bool,
) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    result = await _unit_step(hass, entry)
    result = await _step(
        hass, result, {"fan": {**FAN, **fan}, "auto_off": {**AUTO_OFF, **auto_off}}
    )
    assert entry.options[CONF_FAN_PARK][SERIAL]["smart_fan"] is smart_fan
    assert entry.options[CONF_FAN_PARK][SERIAL]["enabled"] is auto
    await hass.async_block_till_done()
    options = entry.runtime_data.controllers[SERIAL].options
    assert (options.smart_fan, options.auto_off) == (smart_fan, auto)


async def test_smart_control_legacy_option_keeps_working(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    legacy = {SERIAL: {"enabled": True, "restart_margin": 2.0}}
    await setup_local(hass, fakes, hass_storage, fan_park=legacy)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    assert entry.runtime_data.controllers[SERIAL].options == ControlOptions(
        auto_off=True, restart_margin=2.0
    )
    result = await _unit_step(hass, entry)
    assert _control_suggested(result) == {
        "fan": FAN,
        "auto_off": {**AUTO_OFF, "enabled": True, "restart_margin": 2.0},
    }


async def test_smart_control_defaults_apply_to_all_units(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    defaults = {"fan_park_defaults": {"smart_fan": True, "enabled": True}}
    await setup_local(hass, fakes, hass_storage, **defaults)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    assert entry.runtime_data.controllers[SERIAL].options == ControlOptions(
        smart_fan=True, auto_off=True
    )
    result = await _goto(hass, entry, "fan_park")
    assert result["description_placeholders"] == {"enabled": f"Redacted A ({SERIAL})"}
    result = await _step(hass, result, {"smart_fan": True, "enabled": True, "unit": SERIAL})
    assert _control_suggested(result) == {
        "fan": {**FAN, "smart_fan": True},
        "auto_off": {**AUTO_OFF, "enabled": True},
    }
    result = await _step(hass, result, {"fan": FAN, "auto_off": AUTO_OFF})
    assert entry.options["fan_park_defaults"] == {"smart_fan": True, "enabled": True}
    assert entry.options[CONF_FAN_PARK] == {SERIAL: STORED_DEFAULTS}
    await hass.async_block_till_done()
    assert entry.runtime_data.controllers == {}


async def test_smart_control_use_defaults_clears_unit(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    opted_out = {SERIAL: STORED_DEFAULTS}
    defaults = {"smart_fan": True, "enabled": True}
    await setup_local(hass, fakes, hass_storage, fan_park=opted_out, fan_park_defaults=defaults)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    assert entry.runtime_data.controllers == {}
    result = await _goto(hass, entry, "fan_park")
    result = await _step(hass, result, {**defaults, "unit": SERIAL})
    assert not _use_defaults(result)
    fan = {**FAN, "full_speed_at": 4.0}
    result = await _step(hass, result, {"use_defaults": True, "fan": fan, "auto_off": AUTO_OFF})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_FAN_PARK] == {}
    await hass.async_block_till_done()
    assert entry.runtime_data.controllers[SERIAL].options == ControlOptions(
        smart_fan=True, auto_off=True
    )


async def test_smart_control_defaults_saved_without_unit(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    result = await _goto(hass, entry, "fan_park")
    result = await _step(hass, result, {"smart_fan": False, "enabled": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options["fan_park_defaults"] == {"smart_fan": False, "enabled": True}
    assert entry.options[CONF_FAN_PARK] == {}
    await hass.async_block_till_done()
    assert entry.runtime_data.controllers[SERIAL].options == ControlOptions(auto_off=True)


async def test_smart_control_rejects_out_of_range(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    result = await _unit_step(hass, entry)
    with pytest.raises(InvalidData):
        await _step(hass, result, {"fan": FAN, "auto_off": {**AUTO_OFF, "min_off": 2}})
    with pytest.raises(InvalidData):
        await _step(hass, result, {"fan": {**FAN, "fan_hold": 10}, "auto_off": AUTO_OFF})


async def test_smart_control_fahrenheit(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    result = await _unit_step(hass, entry)
    assert _bounds(result, "fan")["full_speed_at"] == (1.8, 9.0, "°F")
    assert _bounds(result, "fan")["fan_hysteresis"] == (0.0, 1.8, "°F")
    assert _bounds(result, "auto_off")["off_margin"] == (0.0, 3.6, "°F")
    assert _bounds(result, "auto_off")["restart_margin"] == (0.9, 5.4, "°F")
    assert _bounds(result, "auto_off")["dwell"] == (1, 30, "min")
    suggested = _control_suggested(result)
    assert suggested["fan"]["full_speed_at"] == 3.6
    assert suggested["fan"]["fan_hysteresis"] == 0.45
    assert suggested["auto_off"]["off_margin"] == 0.9
    assert suggested["auto_off"]["restart_margin"] == 1.8
    fan = {**suggested["fan"], "smart_fan": True, "full_speed_at": 4.5}
    auto_off = {**suggested["auto_off"], "enabled": True, "restart_margin": 2.7}
    result = await _step(hass, result, {"fan": fan, "auto_off": auto_off})
    stored = entry.options[CONF_FAN_PARK][SERIAL]
    assert stored == {
        **STORED_DEFAULTS,
        "smart_fan": True,
        "full_speed_at": 2.5,
        "enabled": True,
        "restart_margin": 1.5,
    }
    await hass.async_block_till_done()


async def test_smart_control_cloud_entry_uses_devices(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    result = await _goto(hass, entry, "fan_park")
    units = result["data_schema"].schema["unit"].config["options"]
    assert units == [{"value": SERIAL, "label": f"Redacted C ({SERIAL})"}]
    result = await _step(hass, result, {"unit": SERIAL})
    result = await _step(hass, result, {"fan": FAN, "auto_off": {**AUTO_OFF, "enabled": True}})
    assert entry.options[CONF_FAN_PARK] == {SERIAL: {**STORED_DEFAULTS, "enabled": True}}
    await hass.async_block_till_done()
    assert SERIAL in entry.runtime_data.controllers


async def test_smart_control_no_devices(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry()
    entry.add_to_hass(hass)
    result = await _goto(hass, entry, "fan_park")
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices"


# credentials


async def test_credentials_menu_refresh_visibility(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    await setup_local(hass, fakes, hass_storage)
    local = hass.config_entries.async_entries("ha_kumo_ws")[0]
    result = await _goto(hass, local, "credentials")
    assert "refresh_from_cloud" not in result["menu_options"]

    fetch = cloud_fetch_entry()
    await setup_entry(hass, fetch)
    result = await _goto(hass, fetch, "credentials")
    assert "refresh_from_cloud" in result["menu_options"]


async def _check_copy(hass: HomeAssistant, entry: MockConfigEntry, step: str) -> dict[str, Any]:
    result = await _goto(hass, entry, "credentials", step)
    assert result["step_id"] == step and not _fields(result)
    result = await _step(hass, result, {})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "credentials_copy"
    placeholders = result["description_placeholders"]
    assert SERIAL in placeholders["units"] and "Redacted A" in placeholders["units"]
    assert "yes" in placeholders["units"]
    for value in placeholders.values():
        assert PASSWORD_B64 not in value and CRYPTO not in value
    return result


def _suggested(result: dict[str, Any]) -> str:
    (key,) = result["data_schema"].schema
    assert str(key) == "backup"
    return str(key.description["suggested_value"])


async def test_view_credentials(hass: HomeAssistant, fakes: Fakes, hass_storage: Storage) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    hub, options = entry.runtime_data, dict(entry.options)
    result = await _check_copy(hass, entry, "view_credentials")
    text = _suggested(result)
    assert json.loads(text)["format"] == "ha_kumo_ws.credentials"
    assert PASSWORD_B64 in text and CRYPTO in text
    result = await _step(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data is hub and dict(entry.options) == options


async def test_export_kumo_cache(hass: HomeAssistant, fakes: Fakes, hass_storage: Storage) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    hub, options = entry.runtime_data, dict(entry.options)
    result = await _check_copy(hass, entry, "export_kumo_cache")
    parsed = json.loads(_suggested(result))
    assert isinstance(parsed, list) and len(parsed) == 3
    result = await _step(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data is hub and dict(entry.options) == options


async def test_import_credentials(hass: HomeAssistant, fakes: Fakes, hass_storage: Storage) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    hub = entry.runtime_data
    backup = codec.encode_backup([unit(SERIAL2, label="Redacted B", address="192.0.2.11")])
    result = await _goto(hass, entry, "credentials", "import_credentials")
    result = await _step(hass, result, {"backup": backup})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "import_result"
    assert SERIAL2 in result["description_placeholders"]["added"]
    result = await _step(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data is hub
    assert SERIAL2 in hass_storage[storage_key(LOCAL_UNIQUE_ID)]["data"]["units"]
    assert SERIAL2 in entry.runtime_data.coordinators


async def test_import_credentials_errors(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    await setup_local(hass, fakes, hass_storage)
    entry = hass.config_entries.async_entries("ha_kumo_ws")[0]
    result = await _goto(hass, entry, "credentials", "import_credentials")
    bad = await _step(hass, result, {"backup": "not json"})
    assert bad["type"] is FlowResultType.FORM and bad["errors"] == {"base": "invalid_backup"}
    empty = await _step(hass, result, {"backup": "{}"})
    assert empty["errors"] == {"base": "no_units"}


async def test_refresh_from_cloud(hass: HomeAssistant, fakes: Fakes, hass_storage: Storage) -> None:
    entry = cloud_fetch_entry()
    await setup_entry(hass, entry)
    hub = entry.runtime_data
    refresh = AsyncMock(return_value=RefreshResult(refreshed=[SERIAL]))
    with patch.object(hub.credentials, "async_request_refresh", refresh):
        result = await _goto(hass, entry, "credentials", "refresh_from_cloud")
        result = await _progress(hass, result)
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "refresh_result"
    assert refresh.await_args.kwargs["force"] is True
    assert SERIAL in result["description_placeholders"]["refreshed"]
    result = await _step(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data is hub


async def test_credentials_on_unloaded_entry(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    seed_store(hass_storage, LOCAL_UNIQUE_ID, unit(), meta={SERIAL: {"name": "Redacted A"}})
    entry = local_entry()
    entry.add_to_hass(hass)
    assert entry.state is ConfigEntryState.NOT_LOADED
    await _check_copy(hass, entry, "view_credentials")
