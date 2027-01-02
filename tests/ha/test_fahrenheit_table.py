"""Mitsubishi's Fahrenheit tables on the climate entity."""

from typing import Any

import pytest
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM, UnitSystem

from custom_components.ha_kumo_ws.const import CONF_FAHRENHEIT_TABLE, CONF_TARGET_TEMP_STEP
from custom_components.ha_kumo_ws.coordinator import KumoDeviceCoordinator
from custom_components.ha_kumo_ws.pykumo2.domain.commands import Batch, SetMode, SetSetpoints
from custom_components.ha_kumo_ws.pykumo2.domain.enums import HvacMode

from .conftest import SERIAL, Fakes, heat_status, setup_local

ENTITY = "climate.redacted_a"
TABLES = ("standard", "msz_a24na")

Storage = dict[str, Any]


async def _setup(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: Storage,
    units: UnitSystem = US_CUSTOMARY_SYSTEM,
    status: dict[str, Any] | None = None,
    **options: Any,
) -> KumoDeviceCoordinator:
    hass.config.units = units
    coordinator = await setup_local(hass, fakes, hass_storage, **options)
    fakes.local.status[SERIAL] = heat_status(**(status or {}))
    await coordinator.async_refresh()
    return coordinator


async def _set(hass: HomeAssistant, **data: Any) -> None:
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": ENTITY, **data}, blocking=True
    )


def _attrs(hass: HomeAssistant) -> dict[str, Any]:
    state = hass.states.get(ENTITY)
    assert state is not None
    return dict(state.attributes)


def _sent(fakes: Fakes) -> list[Any]:
    return [cmd for serial, cmd in fakes.local.executed if serial == SERIAL]


@pytest.mark.parametrize(
    ("table", "celsius", "shown"),
    [
        ("standard", 18.5, 66),
        ("standard", 21.5, 70),
        ("msz_a24na", 18.5, 64),
        ("msz_a24na", 20.0, 67),
    ],
)
async def test_setpoint_and_room_are_shown_through_the_table(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: Storage,
    table: str,
    celsius: float,
    shown: int,
) -> None:
    status = {"sp_heat": celsius, "room_temp": celsius}
    await _setup(hass, fakes, hass_storage, status=status, **{CONF_FAHRENHEIT_TABLE: table})
    attrs = _attrs(hass)
    assert (attrs["temperature"], attrs["current_temperature"]) == (shown, shown)


@pytest.mark.parametrize(
    ("table", "fahrenheit", "celsius"),
    [
        ("standard", 66, 18.5),
        ("standard", 70, 21.5),
        ("msz_a24na", 66, 19.5),
    ],
)
async def test_setpoint_is_sent_through_the_table(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: Storage,
    table: str,
    fahrenheit: int,
    celsius: float,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, **{CONF_FAHRENHEIT_TABLE: table})
    await _set(hass, temperature=fahrenheit)
    assert _sent(fakes) == [SetSetpoints(heat=celsius)]
    assert coordinator.data.sp_heat == celsius
    assert _attrs(hass)["temperature"] == fahrenheit


async def test_mode_change_with_a_range_is_sent_through_the_table(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage
) -> None:
    await _setup(hass, fakes, hass_storage, **{CONF_FAHRENHEIT_TABLE: "standard"})
    await _set(hass, hvac_mode="heat_cool", target_temp_low=66, target_temp_high=72)
    assert _sent(fakes) == [Batch((SetMode(HvacMode.AUTO), SetSetpoints(heat=18.5, cool=22.5)))]
    attrs = _attrs(hass)
    assert (attrs["target_temp_low"], attrs["target_temp_high"]) == (66, 72)


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize("mode", [HvacMode.HEAT, HvacMode.COOL])
async def test_every_setpoint_reads_back(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage, table: str, mode: HvacMode
) -> None:
    await _setup(hass, fakes, hass_storage, status={"mode": mode}, **{CONF_FAHRENHEIT_TABLE: table})
    assert _attrs(hass)["temperature_unit"] == UnitOfTemperature.FAHRENHEIT
    wrong = {}
    for value in range(_attrs(hass)["min_temp"], _attrs(hass)["max_temp"] + 1):
        await _set(hass, temperature=value)
        if (shown := _attrs(hass)["temperature"]) != value:
            wrong[value] = shown
    assert wrong == {}


@pytest.mark.parametrize("table", TABLES)
async def test_every_heat_cool_setpoint_reads_back(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage, table: str
) -> None:
    options = {CONF_FAHRENHEIT_TABLE: table}
    coordinator = await _setup(hass, fakes, hass_storage, **options)
    heat_max = _attrs(hass)["max_temp"]
    fakes.local.status[SERIAL] = heat_status(mode=HvacMode.COOL)
    await coordinator.async_refresh()
    cool_min = _attrs(hass)["min_temp"]
    fakes.local.status[SERIAL] = heat_status(mode=HvacMode.AUTO)
    await coordinator.async_refresh()
    low, high = _attrs(hass)["min_temp"], _attrs(hass)["max_temp"]
    pairs = [(value, high) for value in range(low, heat_max + 1)]
    pairs += [(low, value) for value in range(cool_min, high + 1)]
    wrong = {}
    for pair in pairs:
        await _set(hass, target_temp_low=pair[0], target_temp_high=pair[1])
        attrs = _attrs(hass)
        if (shown := (attrs["target_temp_low"], attrs["target_temp_high"])) != pair:
            wrong[pair] = shown
    assert wrong == {}


@pytest.mark.parametrize(("table", "limits"), [("standard", (50, 83)), ("msz_a24na", (50, 83))])
async def test_limits_are_shown_through_the_table(
    hass: HomeAssistant, fakes: Fakes, hass_storage: Storage, table: str, limits: tuple[int, int]
) -> None:
    """The heat range is 10 to 28 C."""
    await _setup(hass, fakes, hass_storage, **{CONF_FAHRENHEIT_TABLE: table})
    assert (_attrs(hass)["min_temp"], _attrs(hass)["max_temp"]) == limits
    await _set(hass, temperature=limits[1])
    assert _sent(fakes) == [SetSetpoints(heat=28.0)]


@pytest.mark.parametrize(
    ("units", "options", "request_temp", "sent"),
    [
        (US_CUSTOMARY_SYSTEM, {}, 70, 21.0),
        (US_CUSTOMARY_SYSTEM, {CONF_FAHRENHEIT_TABLE: "off"}, 70, 21.0),
        (
            US_CUSTOMARY_SYSTEM,
            {CONF_FAHRENHEIT_TABLE: "standard", CONF_TARGET_TEMP_STEP: "half"},
            70,
            21.0,
        ),
        (METRIC_SYSTEM, {CONF_FAHRENHEIT_TABLE: "standard"}, 18.5, 18.5),
        (
            METRIC_SYSTEM,
            {CONF_FAHRENHEIT_TABLE: "standard", CONF_TARGET_TEMP_STEP: "whole"},
            19,
            19.0,
        ),
    ],
)
async def test_arithmetic_is_kept_otherwise(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: Storage,
    units: UnitSystem,
    options: dict[str, Any],
    request_temp: float,
    sent: float,
) -> None:
    status = {"sp_heat": 18.5, "room_temp": 18.5}
    await _setup(hass, fakes, hass_storage, units, status, **options)
    attrs = _attrs(hass)
    shown = 65 if units is US_CUSTOMARY_SYSTEM else 18.5
    limits = (50, 82) if units is US_CUSTOMARY_SYSTEM else (10, 28)
    assert (attrs["temperature"], attrs["current_temperature"]) == (shown, shown)
    assert (attrs["min_temp"], attrs["max_temp"]) == limits
    await _set(hass, temperature=request_temp)
    command = _sent(fakes)[0]
    assert round(command.heat * 2) / 2 == sent
