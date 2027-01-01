"""Smart control: dynamic fan speeds, auto off past the setpoint, resume, cancels and lifecycle."""

import asyncio
import json
from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.climate.const import HVACAction, HVACMode
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry, async_fire_time_changed

from custom_components.ha_kumo_ws.cn105_task import FRESH_INTERVALS
from custom_components.ha_kumo_ws.const import POST_WRITE_REFRESH_S
from custom_components.ha_kumo_ws.coordinator import KumoDeviceCoordinator
from custom_components.ha_kumo_ws.diagnostics import async_get_config_entry_diagnostics
from custom_components.ha_kumo_ws.pykumo2.domain.capabilities import Capabilities
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    SetFanSpeed,
    SetMode,
    SetPower,
    optimistic_values,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import FanSpeed, HvacMode
from custom_components.ha_kumo_ws.pykumo2.domain.state import (
    Cn105Telemetry,
    StatePatch,
)
from custom_components.ha_kumo_ws.pykumo2.errors import CloudError, LocalConnectionError
from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind
from custom_components.ha_kumo_ws.smart_control import (
    PARK_RETRY_S,
    RESUME_RETRY_S,
    SETTLE_S,
    STALE_S,
    ControlOptions,
    SmartController,
    demand,
)

from .conftest import (
    LOCAL_UNIQUE_ID,
    PROFILE_BASIC,
    PROFILE_FULL,
    SERIAL,
    SERIAL2,
    Fakes,
    cloud_ws_entry,
    heat_status,
    local_entry,
    seed_store,
    setup_entry,
    unit,
    zone,
)

ENTITY = "climate.redacted_a"
SENSOR = "sensor.room"
DEFAULTS = ControlOptions()
DWELL_S = DEFAULTS.dwell
IDLE_DWELL_S = DEFAULTS.idle_dwell
MIN_ON_S = DEFAULTS.min_on
MIN_OFF_S = DEFAULTS.min_off
FAN_HOLD_S = DEFAULTS.fan_hold
# The pre-smart-control option shape: missing keys fall back to the defaults.
FP = {SERIAL: {"enabled": True, "restart_margin": 1.0}}
SMART = {SERIAL: {"smart_fan": True}}
SELECTED = {SERIAL: {"park": None, "smart_fan": True}}
IDLE_HEAT: dict[str, Any] = {"standby": True, "room_temp": 21.5}
IDLE_COOL: dict[str, Any] = {"mode": HvacMode.COOL, "standby": True, "room_temp": 23.5}
IDLE_AUTO: dict[str, Any] = {"mode": HvacMode.AUTO, "standby": True, "room_temp": 22.0}


def _key(entry_id: str) -> str:
    return f"ha_kumo_ws.{entry_id}.fan_park"


def _seed(
    hass_storage: dict[str, Any], entry_id: str, records: dict[str, Any], version: int = 2
) -> None:
    key = _key(entry_id)
    hass_storage[key] = {"version": version, "minor_version": 1, "key": key, "data": records}


def _rec(mode: str, at: Any, smart_fan: bool = False) -> dict[str, Any]:
    return {"park": {"mode": mode, "at": at}, "smart_fan": smart_fan}


def _v1(mode: str, at: float) -> dict[str, Any]:
    return {SERIAL: {"mode": mode, "at": at}}


async def _stored(
    hass: HomeAssistant, hass_storage: dict[str, Any], entry_id: str
) -> dict[str, Any] | None:
    """Stored records after pending delayed writes; frozen loop time never runs them."""
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    stored = hass_storage.get(_key(entry_id))
    return None if stored is None else stored["data"]


def _track(fakes: Fakes) -> None:
    """The fake unit applies every successful command to its status."""
    original = fakes.local.async_execute

    async def execute(serial: str, command: Any, state: Any) -> None:
        await original(serial, command, state)
        fakes.local.status[serial].update(optimistic_values(command, state))

    fakes.local.async_execute = execute  # type: ignore[method-assign]


def _cmds(fakes: Fakes) -> list[Any]:
    return [cmd for _, cmd in fakes.local.executed if isinstance(cmd, SetPower | SetMode)]


def _fans(fakes: Fakes) -> list[FanSpeed]:
    return [cmd.speed for _, cmd in fakes.local.executed if isinstance(cmd, SetFanSpeed)]


def _ctl(coordinator: KumoDeviceCoordinator) -> SmartController:
    return coordinator.hub.controllers[SERIAL]


def _state(hass: HomeAssistant) -> tuple[str, str | None]:
    state = hass.states.get(ENTITY)
    assert state is not None
    return state.state, state.attributes.get("hvac_action")


async def _advance(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    seconds: float,
    *,
    wait: bool = True,
) -> None:
    fakes.clock.advance(seconds)
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=wait)


async def _settle(hass: HomeAssistant) -> None:
    await hass.async_block_till_done(wait_background_tasks=True)


def _push(coordinator: KumoDeviceCoordinator, fakes: Fakes, **values: Any) -> None:
    fakes.local.status[SERIAL].update(values)
    coordinator.async_handle_push(StatePatch(TransportKind.LOCAL, values, fakes.clock.now()))


def _entry(fan_park: Any = FP, **options: Any) -> MockConfigEntry:
    return local_entry(fan_park=fan_park, **options)


async def _setup(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    status: dict[str, Any] | None = None,
    *,
    entry: MockConfigEntry | None = None,
    records: dict[str, Any] | None = None,
    version: int = 2,
    profile: dict[str, Any] = PROFILE_FULL,
) -> KumoDeviceCoordinator:
    """Local unit heating at 21 C; idle and past the off margin unless status says otherwise."""
    entry = entry or _entry()
    seed_store(hass_storage, LOCAL_UNIQUE_ID, unit(), meta={SERIAL: {"name": "Redacted A"}})
    fakes.local.status[SERIAL] = heat_status(**(IDLE_HEAT if status is None else status))
    fakes.local.profile[SERIAL] = Capabilities.from_profile(profile)
    if records is not None:
        _seed(hass_storage, entry.entry_id, records, version)
    _track(fakes)
    await setup_entry(hass, entry)
    return entry.runtime_data.coordinators[SERIAL]


async def _parked(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    status: dict[str, Any] | None = None,
    **kwargs: Any,
) -> KumoDeviceCoordinator:
    coordinator = await _setup(hass, fakes, hass_storage, status, **kwargs)
    await _advance(hass, fakes, freezer, MIN_ON_S)
    assert _cmds(fakes) == [SetPower(False)]
    assert _ctl(coordinator).parked_mode is not None
    return coordinator


# options and demand


def test_options_fall_back_to_defaults() -> None:
    assert ControlOptions.from_options({}) == DEFAULTS
    assert ControlOptions.from_options(FP[SERIAL]) == ControlOptions(auto_off=True)
    assert (
        ControlOptions(
            smart_fan=False,
            full_speed_at=2.0,
            fan_hysteresis=0.25,
            fan_hold=120,
            auto_off=False,
            off_margin=0.5,
            restart_margin=1.0,
            dwell=180,
            idle_dwell=60,
            min_on=600,
            min_off=300,
        )
        == DEFAULTS
    )
    assert not DEFAULTS.active
    assert ControlOptions(smart_fan=True).active


@pytest.mark.parametrize(
    ("mode", "room", "expected"),
    [
        (HvacMode.HEAT, 20.0, 1.0),
        (HvacMode.HEAT, 22.0, -1.0),
        (HvacMode.COOL, 25.5, 1.5),
        (HvacMode.COOL, 23.0, -1.0),
        (HvacMode.AUTO, 19.0, 2.0),
        (HvacMode.AUTO, 25.0, 1.0),
        (HvacMode.AUTO, 22.5, -1.5),
    ],
)
def test_demand(mode: HvacMode, room: float, expected: float) -> None:
    assert demand(mode, 21.0, 24.0, room) == pytest.approx(expected)


def test_demand_without_setpoints() -> None:
    assert demand(HvacMode.COOL, 21.0, None, 25.0) is None
    assert demand(HvacMode.AUTO, 21.0, None, 20.0) == 1.0
    assert demand(HvacMode.AUTO, None, None, 20.0) is None


# dynamic fan


async def _smart(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    status: dict[str, Any] | None = None,
    options: dict[str, Any] | None = None,
    **kwargs: Any,
) -> KumoDeviceCoordinator:
    """Dynamic fan enabled and selected; the unit starts on automatic fan speed."""
    entry = _entry({SERIAL: {"smart_fan": True, **(options or {})}})
    status = {"room_temp": 20.0, **(status or {})}
    coordinator = await _setup(
        hass, fakes, hass_storage, status, entry=entry, records=SELECTED, **kwargs
    )
    await _settle(hass)
    return coordinator


@pytest.mark.parametrize(
    ("status", "speed"),
    [
        ({"room_temp": 21.0}, FanSpeed.SUPER_QUIET),
        ({"room_temp": 22.0}, FanSpeed.SUPER_QUIET),
        ({"room_temp": 20.8}, FanSpeed.SUPER_QUIET),
        ({"room_temp": 20.6}, FanSpeed.QUIET),
        ({"room_temp": 20.0}, FanSpeed.LOW),
        ({"room_temp": 19.5}, FanSpeed.POWERFUL),
        ({"room_temp": 19.0}, FanSpeed.SUPER_POWERFUL),
        ({"room_temp": 15.0}, FanSpeed.SUPER_POWERFUL),
        ({"mode": HvacMode.COOL, "room_temp": 25.0}, FanSpeed.LOW),
        ({"mode": HvacMode.COOL, "room_temp": 23.0}, FanSpeed.SUPER_QUIET),
        ({"mode": HvacMode.AUTO, "room_temp": 19.0}, FanSpeed.SUPER_POWERFUL),
        ({"mode": HvacMode.AUTO, "room_temp": 25.0}, FanSpeed.LOW),
        ({"mode": HvacMode.AUTO, "room_temp": 22.5}, FanSpeed.SUPER_QUIET),
    ],
)
async def test_fan_speed_bands(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    status: dict[str, Any],
    speed: FanSpeed,
) -> None:
    coordinator = await _smart(hass, fakes, hass_storage, status)
    assert _fans(fakes) == [speed]
    assert coordinator.data.fan_speed is speed
    assert hass.states.get(ENTITY).attributes["fan_mode"] == "dynamic"  # type: ignore[union-attr]
    assert _cmds(fakes) == []


async def test_fan_speed_ladder_skips_auto_and_follows_capabilities(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await _smart(hass, fakes, hass_storage, profile=PROFILE_BASIC)
    # Four speeds: 1 C of 2 C is the middle of quiet..superPowerful, rounded up.
    assert _fans(fakes) == [FanSpeed.POWERFUL]


async def test_full_speed_at_option(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await _smart(hass, fakes, hass_storage, options={"full_speed_at": 4.0})
    assert _fans(fakes) == [FanSpeed.QUIET]


async def test_fan_steps_up_without_hysteresis_and_down_with_it(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _smart(hass, fakes, hass_storage)
    assert _fans(fakes) == [FanSpeed.LOW]
    # 0.55 C is below the low band edge (0.75 C) but within the hysteresis.
    _push(coordinator, fakes, room_temp=20.45)
    await _advance(hass, fakes, freezer, FAN_HOLD_S)
    assert _fans(fakes) == [FanSpeed.LOW]
    _push(coordinator, fakes, room_temp=20.55)
    await _settle(hass)
    assert _fans(fakes) == [FanSpeed.LOW, FanSpeed.QUIET]
    # Stepping back up has no hysteresis.
    _push(coordinator, fakes, room_temp=20.2)
    await _advance(hass, fakes, freezer, FAN_HOLD_S)
    assert _fans(fakes) == [FanSpeed.LOW, FanSpeed.QUIET, FanSpeed.LOW]


async def test_fan_hysteresis_option(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await _smart(hass, fakes, hass_storage, options={"fan_hysteresis": 0.0})
    _push(coordinator, fakes, room_temp=20.3)
    await _settle(hass)
    assert _fans(fakes) == [FanSpeed.LOW]
    _ctl(coordinator)._fan_at = None
    _push(coordinator, fakes, room_temp=20.35)
    await _settle(hass)
    assert _fans(fakes) == [FanSpeed.LOW, FanSpeed.QUIET]


async def test_fan_rate_limit(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _smart(hass, fakes, hass_storage)
    _push(coordinator, fakes, room_temp=19.0)
    await _advance(hass, fakes, freezer, FAN_HOLD_S - 30)
    assert _fans(fakes) == [FanSpeed.LOW]
    _push(coordinator, fakes, room_temp=21.0)
    _push(coordinator, fakes, room_temp=19.0)
    await _settle(hass)
    assert _fans(fakes) == [FanSpeed.LOW]
    await _advance(hass, fakes, freezer, 30)
    assert _fans(fakes) == [FanSpeed.LOW, FanSpeed.SUPER_POWERFUL]
    # Unchanged target: no command, and the hold does not restart.
    await _advance(hass, fakes, freezer, FAN_HOLD_S * 2)
    assert _fans(fakes) == [FanSpeed.LOW, FanSpeed.SUPER_POWERFUL]
    # 0.8 C plus the hysteresis is still in the low band.
    _push(coordinator, fakes, room_temp=20.2)
    await _settle(hass)
    assert _fans(fakes) == [FanSpeed.LOW, FanSpeed.SUPER_POWERFUL, FanSpeed.LOW]


async def test_fan_hold_option(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _smart(hass, fakes, hass_storage, options={"fan_hold": 300})
    _push(coordinator, fakes, room_temp=19.0)
    await _advance(hass, fakes, freezer, 270)
    assert _fans(fakes) == [FanSpeed.LOW]
    await _advance(hass, fakes, freezer, 30)
    assert _fans(fakes) == [FanSpeed.LOW, FanSpeed.SUPER_POWERFUL]


async def test_fan_matches_current_speed(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await _smart(hass, fakes, hass_storage, {"fan_speed": FanSpeed.LOW})
    assert _fans(fakes) == []


@pytest.mark.parametrize(
    "status",
    [
        {"power": False},
        {"mode": HvacMode.DRY},
        {"mode": HvacMode.VENT},
        {"defrost": True},
        {"hot_adjust": True},
        {"room_temp": None},
    ],
)
async def test_no_fan_change(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    status: dict[str, Any],
) -> None:
    await _smart(hass, fakes, hass_storage, status)
    await _advance(hass, fakes, freezer, FAN_HOLD_S * 2)
    assert _fans(fakes) == []


async def test_no_fan_change_during_defrost_then_resumes(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _smart(hass, fakes, hass_storage)
    _push(coordinator, fakes, defrost=True, room_temp=19.0)
    await _advance(hass, fakes, freezer, FAN_HOLD_S)
    _push(coordinator, fakes, defrost=False, hot_adjust=True)
    await _advance(hass, fakes, freezer, FAN_HOLD_S)
    assert _fans(fakes) == [FanSpeed.LOW]
    _push(coordinator, fakes, hot_adjust=False)
    await _settle(hass)
    assert _fans(fakes) == [FanSpeed.LOW, FanSpeed.SUPER_POWERFUL]


async def test_no_fan_change_when_not_selected(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, {"room_temp": 19.0}, entry=_entry(SMART))
    await _advance(hass, fakes, freezer, FAN_HOLD_S)
    assert _fans(fakes) == []
    assert not _ctl(coordinator).smart_fan_active
    assert hass.states.get(ENTITY).attributes["fan_mode"] == "auto"  # type: ignore[union-attr]


async def test_selecting_smart_applies_now_and_another_speed_hands_back(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, {"room_temp": 20.0}, entry=_entry(SMART))
    entry_id = coordinator.config_entry.entry_id
    await hass.services.async_call(
        "climate", "set_fan_mode", {"entity_id": ENTITY, "fan_mode": "dynamic"}, blocking=True
    )
    await _settle(hass)
    assert _fans(fakes) == [FanSpeed.LOW]
    assert await _stored(hass, hass_storage, entry_id) == SELECTED
    await hass.services.async_call(
        "climate", "set_fan_mode", {"entity_id": ENTITY, "fan_mode": "quiet"}, blocking=True
    )
    await _settle(hass)
    assert _fans(fakes) == [FanSpeed.LOW, FanSpeed.QUIET]
    assert not _ctl(coordinator).smart_fan_active
    _push(coordinator, fakes, room_temp=19.0)
    await _advance(hass, fakes, freezer, FAN_HOLD_S)
    assert _fans(fakes) == [FanSpeed.LOW, FanSpeed.QUIET]
    assert hass.states.get(ENTITY).attributes["fan_mode"] == "quiet"  # type: ignore[union-attr]
    assert await _stored(hass, hass_storage, entry_id) == {}


async def test_fan_failure_is_logged_and_held(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    fakes.local.exec_errors = [LocalConnectionError("down")]
    coordinator = await _smart(hass, fakes, hass_storage)
    assert _fans(fakes) == [FanSpeed.LOW]
    assert coordinator.data.fan_speed is FanSpeed.AUTO
    assert "Could not set the fan speed" in caplog.text
    await _advance(hass, fakes, freezer, FAN_HOLD_S - 30)
    assert _fans(fakes) == [FanSpeed.LOW]
    await _advance(hass, fakes, freezer, 30)
    assert _fans(fakes) == [FanSpeed.LOW, FanSpeed.LOW]


async def test_no_fan_change_while_parked_and_set_after_resume(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = _entry({SERIAL: {"smart_fan": True, "enabled": True}})
    coordinator = await _setup(hass, fakes, hass_storage, entry=entry, records=SELECTED)
    await _settle(hass)
    assert _fans(fakes) == [FanSpeed.SUPER_QUIET]
    await _advance(hass, fakes, freezer, MIN_ON_S)
    assert _cmds(fakes) == [SetPower(False)]
    _push(coordinator, fakes, room_temp=20.5)
    await _advance(hass, fakes, freezer, MIN_OFF_S - 30)
    assert _fans(fakes) == [FanSpeed.SUPER_QUIET]
    _push(coordinator, fakes, room_temp=19.0)
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.HEAT)]
    await _settle(hass)
    assert _fans(fakes) == [FanSpeed.SUPER_QUIET, FanSpeed.SUPER_POWERFUL]


# auto off


@pytest.mark.parametrize(
    ("status", "mode", "ha_mode"),
    [
        (IDLE_HEAT, HvacMode.HEAT, HVACMode.HEAT),
        (IDLE_COOL, HvacMode.COOL, HVACMode.COOL),
        (IDLE_AUTO, HvacMode.AUTO, HVACMode.HEAT_COOL),
    ],
)
async def test_parks_after_min_on(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    status: dict[str, Any],
    mode: HvacMode,
    ha_mode: HVACMode,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, status)
    await _advance(hass, fakes, freezer, MIN_ON_S - 30)
    assert _cmds(fakes) == []
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False)]
    assert _ctl(coordinator).parked_mode is mode
    assert coordinator.data.power is False
    assert _state(hass) == (ha_mode, HVACAction.IDLE)
    entry_id = coordinator.config_entry.entry_id
    assert await _stored(hass, hass_storage, entry_id) == {
        SERIAL: _rec(mode.value, fakes.clock.now())
    }
    # Polls of the parked unit keep it parked.
    await _advance(hass, fakes, freezer, 120)
    assert _cmds(fakes) == [SetPower(False)]
    assert _state(hass) == (ha_mode, HVACAction.IDLE)


async def test_parks_after_dwell_without_idle_signal(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, {"room_temp": 21.0})
    await _advance(hass, fakes, freezer, MIN_ON_S)
    assert _cmds(fakes) == []
    _push(coordinator, fakes, room_temp=21.5)
    await _advance(hass, fakes, freezer, DWELL_S - 30)
    assert _cmds(fakes) == []
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False)]


async def test_standby_shortens_dwell(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, {"room_temp": 21.0})
    await _advance(hass, fakes, freezer, MIN_ON_S)
    _push(coordinator, fakes, room_temp=21.5, standby=True)
    await _advance(hass, fakes, freezer, IDLE_DWELL_S - 30)
    assert _cmds(fakes) == []
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False)]


async def test_dwell_restarts_when_back_within_margin(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, {"room_temp": 21.0})
    await _advance(hass, fakes, freezer, MIN_ON_S)
    _push(coordinator, fakes, room_temp=21.5)
    await _advance(hass, fakes, freezer, DWELL_S - 30)
    _push(coordinator, fakes, room_temp=21.4)
    _push(coordinator, fakes, room_temp=21.5)
    await _advance(hass, fakes, freezer, 60)
    assert _cmds(fakes) == []
    await _advance(hass, fakes, freezer, DWELL_S)
    assert _cmds(fakes) == [SetPower(False)]


@pytest.mark.parametrize(
    "status",
    [
        {**IDLE_HEAT, "room_temp": 21.4},
        {**IDLE_HEAT, "room_temp": 20.5},
        {**IDLE_COOL, "room_temp": 23.6},
        {**IDLE_AUTO, "room_temp": 21.4},
        {**IDLE_AUTO, "room_temp": 23.6},
        {**IDLE_HEAT, "mode": HvacMode.DRY},
        {**IDLE_HEAT, "mode": HvacMode.VENT},
        {**IDLE_HEAT, "defrost": True},
        {**IDLE_HEAT, "hot_adjust": True},
        {**IDLE_HEAT, "power": False},
        {**IDLE_HEAT, "room_temp": None},
    ],
)
async def test_no_park(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    status: dict[str, Any],
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, status)
    await _advance(hass, fakes, freezer, MIN_ON_S + DWELL_S)
    assert _cmds(fakes) == []
    assert _ctl(coordinator).parked_mode is None


async def test_no_park_when_disabled(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, entry=_entry({}))
    await _advance(hass, fakes, freezer, MIN_ON_S + DWELL_S)
    assert _cmds(fakes) == []
    assert coordinator.hub.controllers == {}


async def test_no_park_with_smart_fan_only(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, entry=_entry(SMART))
    await _advance(hass, fakes, freezer, MIN_ON_S + DWELL_S)
    assert _cmds(fakes) == []
    assert _ctl(coordinator).parked_mode is None


async def test_off_margin_and_timing_options(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    options = {"enabled": True, "off_margin": 0.0, "dwell": 120, "idle_dwell": 0, "min_on": 60}
    status = {"room_temp": 21.0}
    coordinator = await _setup(hass, fakes, hass_storage, status, entry=_entry({SERIAL: options}))
    assert _ctl(coordinator).options == ControlOptions(
        auto_off=True, off_margin=0.0, dwell=120, idle_dwell=0, min_on=60
    )
    await _advance(hass, fakes, freezer, 90)
    assert _cmds(fakes) == []
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False)]


async def test_idle_dwell_never_lengthens_dwell(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    options = {"enabled": True, "dwell": 60, "idle_dwell": 600, "min_on": 0}
    coordinator = await _setup(hass, fakes, hass_storage, entry=_entry({SERIAL: options}))
    await _advance(hass, fakes, freezer, 60)
    assert _cmds(fakes) == [SetPower(False)]
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT


async def test_no_park_while_unavailable(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage)
    fakes.clock.advance(MIN_ON_S)
    coordinator.last_update_success = False
    _ctl(coordinator)._evaluate()
    await _settle(hass)
    assert _cmds(fakes) == []


async def test_no_park_on_stale_room_temp(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage)
    fakes.clock.advance(STALE_S + 1)
    _ctl(coordinator)._evaluate()
    await _settle(hass)
    assert _cmds(fakes) == []


# CN105


def _telemetry(fakes: Fakes, **values: Any) -> Cn105Telemetry:
    return Cn105Telemetry(**{"read_at": fakes.clock.now(), **values})


async def test_cn105_stop_shortens_dwell(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, {"room_temp": 21.0})
    await _advance(hass, fakes, freezer, MIN_ON_S)
    _push(coordinator, fakes, room_temp=21.5, cn105=_telemetry(fakes, operating=True))
    await _advance(hass, fakes, freezer, IDLE_DWELL_S)
    assert _cmds(fakes) == []
    _push(coordinator, fakes, cn105=_telemetry(fakes, operating=False))
    await _settle(hass)
    assert _cmds(fakes) == [SetPower(False)]


async def test_cn105_running_does_not_block_park(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, {"room_temp": 21.5})
    _push(coordinator, fakes, cn105=_telemetry(fakes, operating=True, compressor_frequency=30))
    await _advance(hass, fakes, freezer, MIN_ON_S)
    assert _cmds(fakes) == [SetPower(False)]


async def test_cn105_defrost_and_preheat_block_control(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, {"room_temp": 21.5})
    _push(coordinator, fakes, cn105=_telemetry(fakes, sub_mode="DEFROST"))
    await _advance(hass, fakes, freezer, MIN_ON_S)
    _push(coordinator, fakes, cn105=_telemetry(fakes, sub_mode="PREHEAT"))
    await _settle(hass)
    assert _cmds(fakes) == []
    _push(coordinator, fakes, cn105=_telemetry(fakes, sub_mode="NORMAL"))
    await _advance(hass, fakes, freezer, DWELL_S)
    assert _cmds(fakes) == [SetPower(False)]


async def test_ignores_telemetry_read_before_power_on(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, {"room_temp": 21.5, "power": False})
    controller = _ctl(coordinator)
    _push(coordinator, fakes, cn105=_telemetry(fakes, operating=False))
    await _advance(hass, fakes, freezer, 30)
    _push(coordinator, fakes, power=True)
    await _settle(hass)
    assert coordinator.data.cn105 is not None
    assert not controller._idle(coordinator.data)
    # The climate entity still trusts the fresh read.
    assert _state(hass) == (HVACMode.HEAT, HVACAction.IDLE)
    _push(coordinator, fakes, cn105=_telemetry(fakes, operating=False))
    assert controller._idle(coordinator.data)


async def test_stale_cn105_does_not_shorten_dwell(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, {"room_temp": 21.0})
    _push(coordinator, fakes, cn105=_telemetry(fakes, operating=False))
    await _advance(hass, fakes, freezer, FRESH_INTERVALS * coordinator.hub.cn105_interval + 30)
    await _advance(hass, fakes, freezer, MIN_ON_S)
    _push(coordinator, fakes, room_temp=21.5)
    await _advance(hass, fakes, freezer, IDLE_DWELL_S)
    assert _cmds(fakes) == []
    await _advance(hass, fakes, freezer, DWELL_S - IDLE_DWELL_S)
    assert _cmds(fakes) == [SetPower(False)]


# resume


@pytest.mark.parametrize(
    ("status", "room", "mode"),
    [
        (IDLE_HEAT, 20.0, HvacMode.HEAT),
        (IDLE_COOL, 25.0, HvacMode.COOL),
        (IDLE_AUTO, 20.0, HvacMode.AUTO),
        (IDLE_AUTO, 25.0, HvacMode.AUTO),
    ],
)
async def test_resumes_past_margin_after_min_off(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    status: dict[str, Any],
    room: float,
    mode: HvacMode,
) -> None:
    coordinator = await _parked(hass, fakes, hass_storage, freezer, status)
    _push(coordinator, fakes, room_temp=room)
    await _advance(hass, fakes, freezer, MIN_OFF_S - 30)
    assert _cmds(fakes) == [SetPower(False)]
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False), SetMode(mode)]
    assert _ctl(coordinator).parked_mode is None
    assert coordinator.data.power is True and coordinator.data.mode is mode
    await _settle(hass)
    assert await _stored(hass, hass_storage, coordinator.config_entry.entry_id) == {}


@pytest.mark.parametrize(("status", "room"), [(IDLE_HEAT, 20.1), (IDLE_COOL, 24.9)])
async def test_stays_parked_within_margin(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    status: dict[str, Any],
    room: float,
) -> None:
    coordinator = await _parked(hass, fakes, hass_storage, freezer, status)
    _push(coordinator, fakes, room_temp=room)
    await _advance(hass, fakes, freezer, MIN_OFF_S * 2)
    assert _cmds(fakes) == [SetPower(False)]
    assert _ctl(coordinator).parked_mode is not None


async def test_custom_margin(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = _entry({SERIAL: {"enabled": True, "restart_margin": 2.0}})
    coordinator = await _parked(hass, fakes, hass_storage, freezer, entry=entry)
    _push(coordinator, fakes, room_temp=19.5)
    await _advance(hass, fakes, freezer, MIN_OFF_S)
    assert _cmds(fakes) == [SetPower(False)]
    _push(coordinator, fakes, room_temp=19.0)
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.HEAT)]


async def test_custom_min_off(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = _entry({SERIAL: {"enabled": True, "min_off": 900}})
    coordinator = await _parked(hass, fakes, hass_storage, freezer, entry=entry)
    _push(coordinator, fakes, room_temp=19.0)
    await _advance(hass, fakes, freezer, 870)
    assert _cmds(fakes) == [SetPower(False)]
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.HEAT)]


async def test_resumes_when_room_temp_stale(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _parked(hass, fakes, hass_storage, freezer)
    fakes.clock.advance(STALE_S + 1)
    _ctl(coordinator)._evaluate()
    await _settle(hass)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.HEAT)]


# remote sensor


def _sensor(hass: HomeAssistant, value: str) -> None:
    hass.states.async_set(SENSOR, value, {"unit_of_measurement": "C"})


def _sensor_entry() -> MockConfigEntry:
    mapping = {SERIAL: {"entity_id": SENSOR, "interval": 20, "manage_source": False}}
    return _entry(remote_temp=mapping)


async def test_remote_sensor_takes_precedence(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _sensor(hass, "21.0")
    coordinator = await _setup(hass, fakes, hass_storage, entry=_sensor_entry())
    assert _ctl(coordinator).entity_id == SENSOR
    await _advance(hass, fakes, freezer, MIN_ON_S)
    assert _cmds(fakes) == []
    _sensor(hass, "21.5")
    await _advance(hass, fakes, freezer, IDLE_DWELL_S - 30)
    assert _cmds(fakes) == []
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False)]
    # Unit room temp is past the margin, the sensor is not.
    _push(coordinator, fakes, room_temp=18.0)
    await _advance(hass, fakes, freezer, MIN_OFF_S)
    assert _cmds(fakes) == [SetPower(False)]
    _sensor(hass, "20.0")
    await _settle(hass)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.HEAT)]


async def test_remote_sensor_drives_fan_speed(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _sensor(hass, "19.0")
    mapping = {SERIAL: {"entity_id": SENSOR, "interval": 20, "manage_source": False}}
    entry = _entry(SMART, remote_temp=mapping)
    await _setup(hass, fakes, hass_storage, {"room_temp": 21.0}, entry=entry, records=SELECTED)
    await _settle(hass)
    assert _fans(fakes) == [FanSpeed.SUPER_POWERFUL]


async def test_resumes_when_sensor_unavailable(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _sensor(hass, "21.5")
    coordinator = await _parked(hass, fakes, hass_storage, freezer, entry=_sensor_entry())
    await _advance(hass, fakes, freezer, MIN_OFF_S)
    assert _cmds(fakes) == [SetPower(False)]
    _sensor(hass, STATE_UNAVAILABLE)
    await _advance(hass, fakes, freezer, STALE_S - 30)
    assert _cmds(fakes) == [SetPower(False)]
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.HEAT)]
    assert _ctl(coordinator).parked_mode is None


async def test_sensor_loss_waits_again_after_next_park(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _sensor(hass, "21.5")
    coordinator = await _parked(hass, fakes, hass_storage, freezer, entry=_sensor_entry())
    await _advance(hass, fakes, freezer, MIN_OFF_S)
    _sensor(hass, STATE_UNAVAILABLE)
    await _advance(hass, fakes, freezer, STALE_S)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.HEAT)]
    _sensor(hass, "21.5")
    await _advance(hass, fakes, freezer, MIN_ON_S + DWELL_S)
    assert _cmds(fakes)[-1] == SetPower(False)
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    _sensor(hass, STATE_UNAVAILABLE)
    await _advance(hass, fakes, freezer, MIN_OFF_S)
    assert _cmds(fakes)[-1] == SetPower(False)
    await _advance(hass, fakes, freezer, STALE_S - 30)
    assert _cmds(fakes)[-1] == SetPower(False)
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes)[-1] == SetMode(HvacMode.HEAT)


async def test_restart_before_sensor_loads_stays_parked(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    records = {SERIAL: _rec("heat", fakes.clock.now() - 3600)}
    status = {**IDLE_HEAT, "power": False}
    coordinator = await _setup(
        hass, fakes, hass_storage, status, entry=_sensor_entry(), records=records
    )
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == []
    _sensor(hass, "21.5")
    await _advance(hass, fakes, freezer, STALE_S)
    assert _cmds(fakes) == []
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    _sensor(hass, "20.0")
    await _settle(hass)
    assert _cmds(fakes) == [SetMode(HvacMode.HEAT)]


async def test_resumes_when_sensor_frozen(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _sensor(hass, "21.5")
    mapping = {SERIAL: {"entity_id": SENSOR, "manage_source": False, "stale_after": 900}}
    entry = _entry(remote_temp=mapping)
    coordinator = await _parked(hass, fakes, hass_storage, freezer, entry=entry)
    await _advance(hass, fakes, freezer, MIN_OFF_S)
    assert _cmds(fakes) == [SetPower(False)]
    # The last report is now past stale_after; the value never changes.
    await _advance(hass, fakes, freezer, 30)
    await _advance(hass, fakes, freezer, STALE_S - 30)
    assert _cmds(fakes) == [SetPower(False)]
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.HEAT)]
    assert _ctl(coordinator).parked_mode is None


async def test_sensor_reports_keep_parked_unit_off(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _sensor(hass, "21.5")
    mapping = {SERIAL: {"entity_id": SENSOR, "manage_source": False, "stale_after": 900}}
    entry = _entry(remote_temp=mapping)
    coordinator = await _parked(hass, fakes, hass_storage, freezer, entry=entry)
    for _ in range(6):
        await _advance(hass, fakes, freezer, 300)
        _sensor(hass, "21.5")
    assert _cmds(fakes) == [SetPower(False)]
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT


# cancel


async def test_external_power_on_cancels(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _parked(hass, fakes, hass_storage, freezer)
    await _advance(hass, fakes, freezer, SETTLE_S)
    fakes.local.status[SERIAL]["power"] = True
    await coordinator.async_refresh()
    await _settle(hass)
    assert _ctl(coordinator).parked_mode is None
    assert _cmds(fakes) == [SetPower(False)]
    assert _state(hass)[0] == HVACMode.HEAT
    # A fresh power-on restarts the minimum on time.
    await _advance(hass, fakes, freezer, MIN_ON_S - 30)
    assert _cmds(fakes) == [SetPower(False)]
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False), SetPower(False)]


def _cloud_push(coordinator: KumoDeviceCoordinator, fakes: Fakes, **values: Any) -> None:
    coordinator.async_handle_push(StatePatch(TransportKind.CLOUD, values, fakes.clock.now()))


async def _cloud_parked(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> KumoDeviceCoordinator:
    fakes.rest.zones["site1"] = [zone(roomTemp=21.5)]
    entry = cloud_ws_entry(fan_park=FP)
    await setup_entry(hass, entry)
    coordinator: KumoDeviceCoordinator = entry.runtime_data.coordinators[SERIAL]
    _cloud_push(coordinator, fakes, standby=True)
    await _advance(hass, fakes, freezer, MIN_ON_S)
    assert [sent["commands"]["power"] for sent in fakes.rest.sent] == [0]
    fakes.rest.zones["site1"] = [zone(roomTemp=21.5, power=0)]
    _cloud_push(coordinator, fakes, power=False)
    await _advance(hass, fakes, freezer, SETTLE_S)
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    return coordinator


def _status_requests(fakes: Fakes) -> int:
    return sum("iuStatus" in force for _, _, force in fakes.socket.acquired)


async def test_stale_cloud_power_on_keeps_parked(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator = await _cloud_parked(hass, fakes, freezer)
    for available in (True, False):
        asked = _status_requests(fakes)
        with monkeypatch.context() as patch:
            patch.setattr(KumoDeviceCoordinator, "device_available", available)
            _cloud_push(coordinator, fakes, power=True)
            await _settle(hass)
        assert _status_requests(fakes) == asked + 1
        _cloud_push(coordinator, fakes, power=False)
        await _advance(hass, fakes, freezer, MIN_OFF_S)
        assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    assert len(fakes.rest.sent) == 1
    _cloud_push(coordinator, fakes, power=False, room_temp=19.0)
    await _advance(hass, fakes, freezer, 30)
    assert fakes.rest.sent[1:] == [
        {"deviceSerial": SERIAL, "commands": {"power": 1, "operationMode": "heat"}}
    ]


async def test_lasting_cloud_power_on_cancels(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = await _cloud_parked(hass, fakes, freezer)
    asked = _status_requests(fakes)
    _cloud_push(coordinator, fakes, power=True)
    await _advance(hass, fakes, freezer, 1)
    _cloud_push(coordinator, fakes, power=True)
    await _advance(hass, fakes, freezer, 24)
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    await _advance(hass, fakes, freezer, 30)
    assert _ctl(coordinator).parked_mode is None
    assert _status_requests(fakes) == asked + 1
    assert len(fakes.rest.sent) == 1


async def test_local_power_on_after_a_stale_cloud_one_cancels(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    coordinator = await _cloud_parked(hass, fakes, freezer)
    for power in (True, False):
        _cloud_push(coordinator, fakes, power=power)
        await _settle(hass)
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    coordinator.async_handle_push(
        StatePatch(TransportKind.LOCAL, {"power": True}, fakes.clock.now())
    )
    assert _ctl(coordinator).parked_mode is None


async def test_unanswered_cloud_power_on_keeps_parked(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    coordinator = await _cloud_parked(hass, fakes, freezer)
    asked = _status_requests(fakes)
    fakes.rest.zones["site1"] = [zone(roomTemp=21.0, power=1)]
    _cloud_push(coordinator, fakes, power=True)
    for _ in range(40):
        await _advance(hass, fakes, freezer, 30)
        _cloud_push(coordinator, fakes, standby=True)
    # The stored cloud copy was fetched, and its power-on did not count as an answer.
    assert coordinator.data.room_temp == 21.0
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    assert _status_requests(fakes) > asked + 10
    warnings = [r for r in caplog.records if "did not answer" in r.getMessage()]
    assert [r.levelname for r in warnings] == ["WARNING"]
    _cloud_push(coordinator, fakes, power=False, room_temp=19.0)
    await _advance(hass, fakes, freezer, 30)
    assert fakes.rest.sent[1:] == [
        {"deviceSerial": SERIAL, "commands": {"power": 1, "operationMode": "heat"}}
    ]


async def test_failed_status_request_is_retried(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator = await _cloud_parked(hass, fakes, freezer)

    async def fail(*_: Any, **__: Any) -> None:
        raise CloudError("down")

    with monkeypatch.context() as patch:
        patch.setattr(fakes.socket, "acquire", fail)
        _cloud_push(coordinator, fakes, power=True)
        await _advance(hass, fakes, freezer, 60)
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    asked = _status_requests(fakes)
    await _advance(hass, fakes, freezer, 60)
    assert _status_requests(fakes) > asked
    await _advance(hass, fakes, freezer, 1)
    _cloud_push(coordinator, fakes, power=True)
    await _advance(hass, fakes, freezer, 60)
    assert _ctl(coordinator).parked_mode is None


async def test_cloud_power_on_during_a_status_request_is_checked_again(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    coordinator = await _cloud_parked(hass, fakes, freezer)
    release = asyncio.Event()

    async def block(*_: Any, **__: Any) -> None:
        await release.wait()

    with monkeypatch.context() as patch:
        patch.setattr(fakes.socket, "acquire", block)
        _cloud_push(coordinator, fakes, power=True)
        await asyncio.sleep(0)
        freezer.tick(1)
        fakes.clock.advance(1)
        _cloud_push(coordinator, fakes, power=False)
        _cloud_push(coordinator, fakes, power=True)
        release.set()
        await _settle(hass)
    asked = _status_requests(fakes)
    await _advance(hass, fakes, freezer, 60)
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    assert _status_requests(fakes) > asked


async def test_lagging_read_within_settle_keeps_parked(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _parked(hass, fakes, hass_storage, freezer)
    fakes.local.status[SERIAL]["power"] = True
    await _advance(hass, fakes, freezer, 13)
    await coordinator.async_refresh()
    await _settle(hass)
    assert coordinator.data.power is True
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    fakes.local.status[SERIAL]["power"] = False
    await coordinator.async_refresh()
    await _advance(hass, fakes, freezer, SETTLE_S)
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    assert _cmds(fakes) == [SetPower(False)]


async def test_cancel_during_park(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage)
    gate = fakes.local.exec_gate = asyncio.Event()
    fakes.local.exec_started.clear()
    await _advance(hass, fakes, freezer, MIN_ON_S, wait=False)
    await fakes.local.exec_started.wait()
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    call = hass.async_create_task(
        hass.services.async_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": ENTITY, "hvac_mode": HVACMode.COOL},
            blocking=True,
        )
    )
    for _ in range(20):
        if _ctl(coordinator).parked_mode is None:
            break
        await asyncio.sleep(0)
    assert _ctl(coordinator).parked_mode is None
    gate.set()
    await call
    await _settle(hass)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.COOL)]
    assert _ctl(coordinator).parked_mode is None
    assert _state(hass)[0] == HVACMode.COOL
    assert await _stored(hass, hass_storage, coordinator.config_entry.entry_id) == {}


async def test_turn_off_while_parked_cancels(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _parked(hass, fakes, hass_storage, freezer)
    await hass.services.async_call("climate", "turn_off", {"entity_id": ENTITY}, blocking=True)
    assert _ctl(coordinator).parked_mode is None
    _push(coordinator, fakes, room_temp=18.0)
    await _advance(hass, fakes, freezer, MIN_OFF_S)
    assert _cmds(fakes) == [SetPower(False), SetPower(False)]
    assert _state(hass) == (HVACMode.OFF, HVACAction.OFF)


# failures


async def test_park_failure_retries_later(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage)
    fakes.local.exec_errors = [LocalConnectionError("down")]
    await _advance(hass, fakes, freezer, MIN_ON_S)
    assert _cmds(fakes) == [SetPower(False)]
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    await _advance(hass, fakes, freezer, SETTLE_S)
    assert _ctl(coordinator).parked_mode is None
    assert coordinator.data.power is True
    assert await _stored(hass, hass_storage, coordinator.config_entry.entry_id) == {}
    await _advance(hass, fakes, freezer, PARK_RETRY_S - SETTLE_S - 30)
    assert _cmds(fakes) == [SetPower(False)]
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False), SetPower(False)]
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT


async def test_park_timeout_that_applied_stays_parked(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage)
    fakes.local.exec_errors = [LocalConnectionError("timeout")]
    await _advance(hass, fakes, freezer, MIN_ON_S)
    fakes.local.status[SERIAL]["power"] = False
    await _advance(hass, fakes, freezer, POST_WRITE_REFRESH_S)
    assert coordinator.data.power is False
    await _advance(hass, fakes, freezer, SETTLE_S - POST_WRITE_REFRESH_S)
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    assert _state(hass) == (HVACMode.HEAT, HVACAction.IDLE)
    _push(coordinator, fakes, room_temp=19.0)
    await _advance(hass, fakes, freezer, MIN_OFF_S - SETTLE_S - 30)
    assert _cmds(fakes) == [SetPower(False)]
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.HEAT)]
    assert _ctl(coordinator).parked_mode is None


async def test_min_off_counts_from_delivery(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage)
    gate = fakes.local.exec_gate = asyncio.Event()
    fakes.local.exec_started.clear()
    await _advance(hass, fakes, freezer, MIN_ON_S, wait=False)
    await fakes.local.exec_started.wait()
    await _advance(hass, fakes, freezer, 120, wait=False)
    gate.set()
    await _settle(hass)
    _push(coordinator, fakes, room_temp=19.0)
    await _advance(hass, fakes, freezer, MIN_OFF_S - 60)
    assert _cmds(fakes) == [SetPower(False)]
    await _advance(hass, fakes, freezer, 60)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.HEAT)]


async def test_resume_failure_stays_parked_and_retries(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _parked(hass, fakes, hass_storage, freezer)
    _push(coordinator, fakes, room_temp=19.0)
    fakes.local.exec_errors = [LocalConnectionError("down")]
    await _advance(hass, fakes, freezer, MIN_OFF_S)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.HEAT)]
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    assert _state(hass) == (HVACMode.HEAT, HVACAction.IDLE)
    await _advance(hass, fakes, freezer, RESUME_RETRY_S - 30)
    assert len(_cmds(fakes)) == 2
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes)[2:] == [SetMode(HvacMode.HEAT)]
    assert _ctl(coordinator).parked_mode is None


async def test_resume_validation_error_cancels(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _parked(hass, fakes, hass_storage, freezer)
    _push(coordinator, fakes, room_temp=19.0)
    fakes.local.exec_errors = [ValueError("rejected")]  # type: ignore[list-item]
    await _advance(hass, fakes, freezer, MIN_OFF_S)
    assert _cmds(fakes) == [SetPower(False), SetMode(HvacMode.HEAT)]
    assert _ctl(coordinator).parked_mode is None
    assert _state(hass)[0] == HVACMode.OFF
    await _advance(hass, fakes, freezer, MIN_OFF_S)
    assert len(_cmds(fakes)) == 2


# lifecycle and storage


async def test_restores_parked_unit_after_restart(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = _entry()
    records = {SERIAL: _rec("auto", fakes.clock.now() - MIN_OFF_S + 60)}
    status = {**IDLE_AUTO, "power": False, "mode": None}
    coordinator = await _setup(hass, fakes, hass_storage, status, entry=entry, records=records)
    assert _ctl(coordinator).parked_mode is HvacMode.AUTO
    assert _state(hass) == (HVACMode.HEAT_COOL, HVACAction.IDLE)
    assert hass.states.get(ENTITY).attributes["target_temp_low"] == 21.0  # type: ignore[union-attr]
    _push(coordinator, fakes, room_temp=25.0)
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == []
    await _advance(hass, fakes, freezer, 30)
    assert _cmds(fakes) == [SetMode(HvacMode.AUTO)]
    assert _state(hass)[0] == HVACMode.HEAT_COOL


async def test_migrates_v1_store(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    entry = _entry()
    at = fakes.clock.now() - 60
    records = {**_v1("heat", at), SERIAL2: "junk"}
    status = {**IDLE_HEAT, "power": False}
    coordinator = await _setup(
        hass, fakes, hass_storage, status, entry=entry, records=records, version=1
    )
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT
    assert not _ctl(coordinator).smart_fan_selected
    stored = hass_storage[_key(entry.entry_id)]
    assert stored["version"] == 2
    assert stored["data"] == {
        SERIAL: _rec("heat", at),
        SERIAL2: {"park": "junk", "smart_fan": False},
    }
    await coordinator.hub.controllers[SERIAL].async_set_smart_fan(True)
    assert hass_storage[_key(entry.entry_id)]["data"] == {SERIAL: _rec("heat", at, True)}


async def test_restart_with_unit_on_cancels(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    entry = _entry()
    records = _v1("heat", fakes.clock.now() - 60)
    coordinator = await _setup(hass, fakes, hass_storage, entry=entry, records=records, version=1)
    assert _ctl(coordinator).parked_mode is None
    assert _cmds(fakes) == []
    await _settle(hass)
    assert await _stored(hass, hass_storage, entry.entry_id) == {}


async def test_release_when_disabled(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    entry = _entry({})
    records = {
        SERIAL: _rec("auto", fakes.clock.now()),
        "GONE": _rec("heat", fakes.clock.now()),
    }
    status = {**IDLE_HEAT, "power": False}
    coordinator = await _setup(hass, fakes, hass_storage, status, entry=entry, records=records)
    await _settle(hass)
    assert _cmds(fakes) == [SetMode(HvacMode.AUTO)]
    assert coordinator.data.mode is HvacMode.AUTO
    assert await _stored(hass, hass_storage, entry.entry_id) == {}


async def test_release_when_only_auto_off_disabled(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = _entry(SMART)
    records = {SERIAL: _rec("heat", fakes.clock.now() - MIN_OFF_S, True)}
    status = {**IDLE_HEAT, "power": False, "room_temp": 19.0}
    coordinator = await _setup(hass, fakes, hass_storage, status, entry=entry, records=records)
    await _settle(hass)
    assert _cmds(fakes) == [SetMode(HvacMode.HEAT)]
    assert _ctl(coordinator).parked_mode is None
    await _advance(hass, fakes, freezer, 30)
    assert _fans(fakes) == [FanSpeed.SUPER_POWERFUL]
    await _advance(hass, fakes, freezer, MIN_ON_S + DWELL_S)
    assert _cmds(fakes) == [SetMode(HvacMode.HEAT)]
    assert await _stored(hass, hass_storage, entry.entry_id) == SELECTED


async def test_release_retries_until_on(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = _entry({})
    records = {SERIAL: _rec("heat", fakes.clock.now())}
    status = {**IDLE_HEAT, "power": False}
    fakes.local.exec_errors = [LocalConnectionError("down")]
    coordinator = await _setup(hass, fakes, hass_storage, status, entry=entry, records=records)
    await hass.async_block_till_done()
    assert _cmds(fakes) == [SetMode(HvacMode.HEAT)]
    assert entry.runtime_data.park_records.get(SERIAL) is not None
    await _advance(hass, fakes, freezer, RESUME_RETRY_S)
    assert _cmds(fakes) == [SetMode(HvacMode.HEAT), SetMode(HvacMode.HEAT)]
    assert coordinator.data.power is True
    assert await _stored(hass, hass_storage, entry.entry_id) == {}


async def test_turn_off_during_release_retry_stops_release(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    entry = _entry({})
    records = {SERIAL: _rec("heat", fakes.clock.now())}
    status = {**IDLE_HEAT, "power": False}
    fakes.local.exec_errors = [LocalConnectionError("down")]
    coordinator = await _setup(hass, fakes, hass_storage, status, entry=entry, records=records)
    await hass.async_block_till_done()
    await hass.services.async_call("climate", "turn_off", {"entity_id": ENTITY}, blocking=True)
    assert entry.runtime_data.park_records.get(SERIAL) is None
    await _advance(hass, fakes, freezer, RESUME_RETRY_S * 2)
    assert _cmds(fakes) == [SetMode(HvacMode.HEAT), SetPower(False)]
    assert coordinator.data.power is False


async def test_release_skips_unit_already_on(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    entry = _entry({})
    records = {SERIAL: _rec("auto", fakes.clock.now())}
    await _setup(hass, fakes, hass_storage, entry=entry, records=records)
    await _settle(hass)
    assert _cmds(fakes) == []
    assert await _stored(hass, hass_storage, entry.entry_id) == {}


@pytest.mark.parametrize(
    "records",
    [
        {SERIAL: _rec("dry", 1.0), SERIAL2: "junk"},
        {SERIAL: {"park": {"mode": "heat", "at": True}, "smart_fan": "yes"}},
        {SERIAL: {"park": "junk"}},
    ],
)
async def test_drops_invalid_records(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any], records: dict[str, Any]
) -> None:
    entry = _entry()
    status = {**IDLE_HEAT, "power": False}
    coordinator = await _setup(hass, fakes, hass_storage, status, entry=entry, records=records)
    assert _ctl(coordinator).parked_mode is None
    assert not _ctl(coordinator).smart_fan_selected
    assert _state(hass)[0] == HVACMode.OFF


async def test_unload_keeps_record_and_remove_deletes_store(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _parked(hass, fakes, hass_storage, freezer)
    entry = coordinator.config_entry
    hub = entry.runtime_data
    assert await hass.config_entries.async_unload(entry.entry_id)
    await _settle(hass)
    assert hub.controllers == {}
    assert _cmds(fakes) == [SetPower(False)]
    assert await _stored(hass, hass_storage, entry.entry_id) == {
        SERIAL: _rec("heat", pytest.approx(fakes.clock.now()))
    }
    assert await hass.config_entries.async_setup(entry.entry_id)
    await _settle(hass)
    assert entry.runtime_data.controllers[SERIAL].parked_mode is HvacMode.HEAT
    assert _state(hass) == (HVACMode.HEAT, HVACAction.IDLE)
    assert await hass.config_entries.async_remove(entry.entry_id)
    await _settle(hass)
    assert _key(entry.entry_id) not in hass_storage


async def test_cloud_entry_commands(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    fakes.rest.zones["site1"] = [zone(roomTemp=21.5)]
    entry = cloud_ws_entry(fan_park=FP)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data.coordinators[SERIAL]
    values = {"standby": True}
    coordinator.async_handle_push(StatePatch(TransportKind.CLOUD, values, fakes.clock.now()))
    await _advance(hass, fakes, freezer, MIN_ON_S)
    assert fakes.rest.sent == [
        {"deviceSerial": SERIAL, "commands": {"power": 0, "operationMode": "off"}}
    ]
    assert hass.states.get("climate.redacted_c").state == HVACMode.HEAT  # type: ignore[union-attr]
    fakes.rest.zones["site1"] = [zone(roomTemp=20.0, power=0)]
    values = {"power": False, "room_temp": 20.0}
    coordinator.async_handle_push(StatePatch(TransportKind.CLOUD, values, fakes.clock.now()))
    await _advance(hass, fakes, freezer, MIN_OFF_S)
    assert fakes.rest.sent[1:] == [
        {"deviceSerial": SERIAL, "commands": {"power": 1, "operationMode": "heat"}}
    ]


async def test_device_added_later(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    fp = {**FP, SERIAL2: {"smart_fan": True}}
    entry = cloud_ws_entry(fan_park=fp)
    await setup_entry(hass, entry)
    hub = entry.runtime_data
    assert set(hub.controllers) == {SERIAL}
    fakes.rest.zones["site1"].append(zone(SERIAL2, "Redacted D"))
    await hub.async_refresh_inventory()
    await hass.async_block_till_done(wait_background_tasks=True)
    assert set(hub.controllers) == {SERIAL, SERIAL2}
    assert hub.controllers[SERIAL2].options == ControlOptions(smart_fan=True)


async def test_no_park_in_mode_without_capability(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    fakes.rest.zones["site1"] = [zone(operationMode="auto", roomTemp=22.0)]
    entry = cloud_ws_entry(fan_park=FP)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data.coordinators[SERIAL]
    assert HvacMode.AUTO not in coordinator.capabilities.hvac_modes
    values = {"standby": True}
    coordinator.async_handle_push(StatePatch(TransportKind.CLOUD, values, fakes.clock.now()))
    await _advance(hass, fakes, freezer, MIN_ON_S + DWELL_S)
    assert fakes.rest.sent == []


async def test_diagnostics_report_control_state(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _parked(hass, fakes, hass_storage, freezer)
    diag = await async_get_config_entry_diagnostics(hass, coordinator.config_entry)
    device = diag["devices"][0]
    assert device["smart_fan"] is False
    assert device["smart_fan_active"] is False
    assert device["auto_off"] is True
    assert device["parked_mode"] == "heat"
    assert diag["entry"]["options"]["fan_park"] == "**REDACTED**"
    assert SERIAL not in json.dumps(diag, default=str)


async def test_diagnostics_without_controller(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await _setup(hass, fakes, hass_storage, entry=_entry({}))
    diag = await async_get_config_entry_diagnostics(hass, coordinator.config_entry)
    device = diag["devices"][0]
    assert (device["smart_fan"], device["auto_off"], device["parked_mode"]) == (False, False, None)


# steered cloud unit: virtual targets, and the sensor only when mapped


def _commands(fakes: Fakes) -> list[dict[str, Any]]:
    return [body["commands"] for body in fakes.rest.sent]


async def _steered(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    *,
    sensor: str,
    fan_park: Any = FP,
    selected: bool = False,
) -> KumoDeviceCoordinator:
    """Cloud unit heating to a virtual 21 C target; the unit holds the shifted 23.5 C."""
    fakes.rest.zones["site1"] = [zone(spHeat=23.5, spCool=26.0, roomTemp=23.0)]
    _sensor(hass, sensor)
    mapping = {SERIAL: {"entity_id": SENSOR}}
    entry = cloud_ws_entry(fan_park=fan_park, remote_temp=mapping)
    steer_key = f"ha_kumo_ws.{entry.entry_id}.steer"
    steer = {
        SERIAL: {
            "targets": {"heat": 21.0, "cool": 24.0},
            "written": {"heat": 23.5, "cool": None},
            "bias": {"heat": 2.5, "cool": None},
            "n": {"heat": 1200, "cool": 0},
        }
    }
    hass_storage[steer_key] = {"version": 1, "minor_version": 1, "key": steer_key, "data": steer}
    if selected:
        _seed(hass_storage, entry.entry_id, SELECTED)
    await setup_entry(hass, entry)
    await _settle(hass)
    assert SERIAL in entry.runtime_data.steerers
    return entry.runtime_data.coordinators[SERIAL]


async def test_park_uses_the_virtual_target_while_steering(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _steered(hass, fakes, hass_storage, sensor="21.5")
    coordinator.async_handle_push(
        StatePatch(TransportKind.CLOUD, {"standby": True}, fakes.clock.now())
    )
    await _advance(hass, fakes, freezer, MIN_ON_S)
    assert _commands(fakes) == [{"power": 0, "operationMode": "off"}]
    assert _ctl(coordinator).parked_mode is HvacMode.HEAT


async def test_resume_uses_the_virtual_target_while_steering(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await _steered(hass, fakes, hass_storage, sensor="21.5")
    coordinator.async_handle_push(
        StatePatch(TransportKind.CLOUD, {"standby": True}, fakes.clock.now())
    )
    await _advance(hass, fakes, freezer, MIN_ON_S)
    fakes.rest.zones["site1"][0]["adapter"]["power"] = 0
    coordinator.async_handle_push(
        StatePatch(TransportKind.CLOUD, {"power": False}, fakes.clock.now())
    )
    await _advance(hass, fakes, freezer, MIN_OFF_S)
    _sensor(hass, "20.5")
    await _advance(hass, fakes, freezer, 60)
    assert _commands(fakes) == [{"power": 0, "operationMode": "off"}]
    _sensor(hass, "19.5")
    await _advance(hass, fakes, freezer, 60)
    assert _commands(fakes)[1:] == [{"power": 1, "operationMode": "heat"}]
    assert _ctl(coordinator).parked_mode is None


async def test_dynamic_fan_uses_the_virtual_target_while_steering(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    await _steered(hass, fakes, hass_storage, sensor="20.0", fan_park=SMART, selected=True)
    for _ in range(6):
        await _advance(hass, fakes, freezer, FAN_HOLD_S + 30)
    assert _commands(fakes)[-1] == {"fanSpeed": FanSpeed.LOW.value}


async def test_dynamic_fan_first_pick_uses_the_virtual_target(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await _steered(hass, fakes, hass_storage, sensor="20.0", fan_park=SMART, selected=True)
    assert _commands(fakes) == [{"fanSpeed": FanSpeed.LOW.value}]


@pytest.mark.parametrize(
    ("mapped", "speed"),
    [(True, FanSpeed.SUPER_POWERFUL), (False, FanSpeed.SUPER_QUIET)],
)
async def test_unit_temperature_is_used_only_when_no_sensor_is_mapped(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    mapped: bool,
    speed: FanSpeed,
) -> None:
    _sensor(hass, "19.0")
    options: dict[str, Any] = (
        {"remote_temp": _sensor_entry().options["remote_temp"]} if mapped else {}
    )
    entry = _entry(SMART, **options)
    await _setup(hass, fakes, hass_storage, {"room_temp": 21.0}, entry=entry, records=SELECTED)
    await _settle(hass)
    assert _fans(fakes) == [speed]


async def test_stale_sensor_does_not_fall_back_to_the_unit_temperature(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _sensor(hass, STATE_UNAVAILABLE)
    entry = _entry(SMART, remote_temp=_sensor_entry().options["remote_temp"])
    await _setup(hass, fakes, hass_storage, {"room_temp": 17.0}, entry=entry, records=SELECTED)
    await _settle(hass)
    assert _fans(fakes) == []
