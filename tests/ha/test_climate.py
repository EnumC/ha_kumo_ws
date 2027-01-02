"""Climate entity: capabilities, commands, holds and rollback."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock

import pytest
from homeassistant.components.climate.const import ClimateEntityFeature, HVACAction, HVACMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.ha_kumo_ws.cn105_task import FRESH_INTERVALS
from custom_components.ha_kumo_ws.coordinator import KumoDeviceCoordinator
from custom_components.ha_kumo_ws.pykumo2.domain.capabilities import Capabilities
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    Batch,
    SetFanSpeed,
    SetMode,
    SetPower,
    SetSetpoints,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import FanSpeed, HvacMode
from custom_components.ha_kumo_ws.pykumo2.domain.state import Cn105Telemetry, StatePatch
from custom_components.ha_kumo_ws.pykumo2.errors import LocalConnectionError
from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind
from custom_components.ha_kumo_ws.smart_control import ControlOptions

from .conftest import (
    LOCAL_UNIQUE_ID,
    PROFILE_BASIC,
    PROFILE_FULL,
    SERIAL,
    Fakes,
    cloud_ws_entry,
    heat_status,
    local_entry,
    seed_store,
    setup_entry,
    setup_local,
    unit,
)

ENTITY = "climate.redacted_a"


async def _call(hass: HomeAssistant, service: str, **data: Any) -> None:
    await hass.services.async_call("climate", service, {"entity_id": ENTITY, **data}, blocking=True)


def _sent(fakes: Fakes) -> list[Any]:
    return [cmd for serial, cmd in fakes.local.executed if serial == SERIAL]


async def test_capabilities_full(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await setup_local(hass, fakes, hass_storage)
    state = hass.states.get(ENTITY)
    assert state is not None
    assert state.state == HVACMode.HEAT
    assert state.attributes["hvac_modes"] == [
        HVACMode.OFF,
        HVACMode.HEAT,
        HVACMode.COOL,
        HVACMode.HEAT_COOL,
        HVACMode.DRY,
        HVACMode.FAN_ONLY,
    ]
    features = ClimateEntityFeature(state.attributes["supported_features"])
    assert ClimateEntityFeature.TARGET_TEMPERATURE in features
    assert ClimateEntityFeature.TARGET_TEMPERATURE_RANGE in features
    assert ClimateEntityFeature.FAN_MODE in features
    assert ClimateEntityFeature.SWING_MODE in features
    assert (state.attributes["min_temp"], state.attributes["max_temp"]) == (10, 28)
    assert state.attributes["temperature"] == 21.0
    assert state.attributes["current_temperature"] == 20.0
    assert "swing" in state.attributes["swing_modes"]


async def test_capabilities_basic(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await setup_local(hass, fakes, hass_storage, profile=PROFILE_BASIC)
    state = hass.states.get(ENTITY)
    assert state is not None
    modes = state.attributes["hvac_modes"]
    assert HVACMode.DRY not in modes and HVACMode.FAN_ONLY not in modes
    assert HVACMode.HEAT in modes
    features = ClimateEntityFeature(state.attributes["supported_features"])
    assert ClimateEntityFeature.SWING_MODE not in features
    assert (state.attributes["min_temp"], state.attributes["max_temp"]) == (12, 26)


async def test_set_temperature_heat(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await setup_local(hass, fakes, hass_storage)
    await _call(hass, "set_temperature", temperature=22.5)
    assert _sent(fakes) == [SetSetpoints(heat=22.5)]
    assert hass.states.get(ENTITY).attributes["temperature"] == 22.5  # type: ignore[union-attr]


async def test_set_temperature_cool(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    fakes.local.status[SERIAL] = heat_status(mode=HvacMode.COOL)
    await coordinator.async_refresh()
    await _call(hass, "set_temperature", temperature=25)
    assert _sent(fakes) == [SetSetpoints(cool=25.0)]
    assert coordinator.data.sp_cool == 25.0 and coordinator.data.sp_heat == 21.0


async def test_set_temperature_range_in_auto(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    fakes.local.status[SERIAL] = heat_status(mode=HvacMode.AUTO)
    await coordinator.async_refresh()
    state = hass.states.get(ENTITY)
    assert state is not None and state.state == HVACMode.HEAT_COOL
    assert state.attributes["target_temp_low"] == 21.0
    assert state.attributes["target_temp_high"] == 24.0
    await _call(hass, "set_temperature", target_temp_low=19, target_temp_high=26)
    assert _sent(fakes) == [SetSetpoints(heat=19.0, cool=26.0)]


@pytest.mark.parametrize("sides", [("low", "high"), ("high", "low")])
async def test_range_requests_show_while_a_command_is_sending(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    sides: tuple[str, str],
) -> None:
    """Matterbridge sends one side at a time with the other side as last shown."""
    coordinator = await setup_local(hass, fakes, hass_storage)
    fakes.local.status[SERIAL] = heat_status(mode=HvacMode.AUTO)
    await coordinator.async_refresh()
    sending = asyncio.Event()
    execute = coordinator.link.async_execute

    async def slow(*args: Any, **kwargs: Any) -> Any:
        await sending.wait()
        return await execute(*args, **kwargs)

    monkeypatch.setattr(coordinator.link, "async_execute", slow)

    def shown() -> dict[str, float]:
        state = hass.states.get(ENTITY)
        assert state is not None
        return {f"target_temp_{side}": state.attributes[f"target_temp_{side}"] for side in sides}

    calls = [hass.async_create_task(_call(hass, "set_fan_mode", fan_mode="low"))]
    wanted = {"target_temp_low": 19.0, "target_temp_high": 26.0}
    while_sending = {}
    for side in sides:
        key = f"target_temp_{side}"
        calls.append(
            hass.async_create_task(
                _call(hass, "set_temperature", **{**shown(), key: wanted[key] + 0.1})
            )
        )
        for _ in range(20):
            await asyncio.sleep(0)
        while_sending[key] = shown()[key]
    sending.set()
    await asyncio.gather(*calls)
    assert while_sending == wanted
    assert shown() == wanted
    assert _sent(fakes)[-1] == SetSetpoints(heat=19.0, cool=26.0)


async def test_failed_range_request_is_no_longer_shown(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    fakes.local.status[SERIAL] = heat_status(mode=HvacMode.AUTO)
    await coordinator.async_refresh()
    monkeypatch.setattr(
        coordinator.link, "async_execute", AsyncMock(side_effect=LocalConnectionError("down"))
    )
    with pytest.raises(HomeAssistantError):
        await _call(hass, "set_temperature", target_temp_low=19, target_temp_high=26)
    state = hass.states.get(ENTITY)
    assert state is not None
    assert state.attributes["target_temp_low"] == 21.0
    assert state.attributes["target_temp_high"] == 24.0


async def test_set_temperature_needs_setpoint_for_mode(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    fakes.local.status[SERIAL] = heat_status(mode=HvacMode.VENT)
    await coordinator.async_refresh()
    with pytest.raises(ServiceValidationError):
        await _call(hass, "set_temperature", temperature=22)
    assert _sent(fakes) == []


async def test_heat_cool_maps_to_auto(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await setup_local(hass, fakes, hass_storage)
    await _call(hass, "set_hvac_mode", hvac_mode=HVACMode.HEAT_COOL)
    assert _sent(fakes) == [SetMode(HvacMode.AUTO)]
    assert hass.states.get(ENTITY).state == HVACMode.HEAT_COOL  # type: ignore[union-attr]
    await _call(hass, "set_hvac_mode", hvac_mode=HVACMode.OFF)
    assert _sent(fakes)[-1] == SetPower(False)


async def test_turn_on_keeps_last_mode(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    fakes.local.status[SERIAL] = heat_status(power=False, mode=HvacMode.COOL)
    await coordinator.async_refresh()
    assert hass.states.get(ENTITY).state == HVACMode.OFF  # type: ignore[union-attr]
    await _call(hass, "turn_on")
    assert _sent(fakes) == [SetPower(True)]
    assert hass.states.get(ENTITY).state == HVACMode.COOL  # type: ignore[union-attr]


async def test_set_temperature_with_mode_is_one_batch(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await setup_local(hass, fakes, hass_storage)
    await _call(hass, "set_temperature", temperature=25, hvac_mode=HVACMode.COOL)
    assert _sent(fakes) == [Batch((SetMode(HvacMode.COOL), SetSetpoints(cool=25.0)))]
    state = hass.states.get(ENTITY)
    assert state is not None and state.state == HVACMode.COOL
    assert state.attributes["temperature"] == 25.0


async def test_set_temperature_with_mode_cloud_single_request(
    hass: HomeAssistant, fakes: Fakes
) -> None:
    await setup_entry(hass, cloud_ws_entry())
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.redacted_c", "temperature": 25, "hvac_mode": "cool"},
        blocking=True,
    )
    assert fakes.rest.sent == [
        {
            "deviceSerial": SERIAL,
            "commands": {"power": 1, "operationMode": "cool", "spCool": 25.0},
        }
    ]


async def test_hold_blocks_stale_poll(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    await _call(hass, "set_temperature", temperature=23)
    # The unit has not applied it yet: the next poll still reports 21.
    await coordinator.async_refresh()
    assert coordinator.data.sp_heat == 23.0
    # Confirmation keeps the echo protection window.
    fakes.local.status[SERIAL] = heat_status(sp_heat=23.0)
    await coordinator.async_refresh()
    assert coordinator.holds.active(SERIAL, fakes.clock.monotonic()) == {"sp_heat": 23.0}
    # After the hold, a later change on the unit wins.
    fakes.clock.advance(12)
    fakes.local.status[SERIAL] = heat_status(sp_heat=20.0)
    await coordinator.async_refresh()
    assert coordinator.data.sp_heat == 20.0


async def test_failure_rolls_back(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    fakes.local.exec_errors = [LocalConnectionError("timeout")]
    with pytest.raises(HomeAssistantError) as err:
        await _call(hass, "set_temperature", temperature=23)
    assert err.value.translation_key == "command_failed"
    assert coordinator.data.sp_heat == 21.0
    assert hass.states.get(ENTITY).attributes["temperature"] == 21.0  # type: ignore[union-attr]
    assert coordinator.holds.active(SERIAL, fakes.clock.monotonic()) == {}
    await hass.async_block_till_done()


async def test_unsupported_mode_rejected(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await setup_local(hass, fakes, hass_storage, profile=PROFILE_BASIC)
    with pytest.raises(ServiceValidationError):
        await _call(hass, "set_hvac_mode", hvac_mode=HVACMode.DRY)
    assert _sent(fakes) == []


def _push_cn105(fakes: Fakes, coordinator: Any, **values: Any) -> None:
    telemetry = Cn105Telemetry(**{"read_at": fakes.clock.now(), **values})
    coordinator.async_handle_push(StatePatch(TransportKind.LOCAL, {"cn105": telemetry}, 0.0))


def _action(hass: HomeAssistant) -> str | None:
    return hass.states.get(ENTITY).attributes.get("hvac_action")  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("status", "telemetry", "expected"),
    [
        ({"power": False}, {"sub_mode": "DEFROST"}, HVACAction.OFF),
        ({}, {"operating": False}, HVACAction.IDLE),
        ({}, {"operating": True}, HVACAction.HEATING),
        ({"standby": True}, {"operating": True}, HVACAction.IDLE),
        ({"defrost": True}, {"operating": True}, HVACAction.DEFROSTING),
        ({}, {"sub_mode": "DEFROST"}, HVACAction.DEFROSTING),
        ({"defrost": True, "hot_adjust": True}, {}, HVACAction.DEFROSTING),
        ({"hot_adjust": True}, {"operating": True}, HVACAction.PREHEATING),
        ({"hot_adjust": True, "standby": True}, {}, HVACAction.PREHEATING),
        ({}, {"sub_mode": "PREHEAT", "operating": True}, HVACAction.PREHEATING),
        ({}, {"sub_mode": "WARMUP"}, HVACAction.PREHEATING),
        ({"mode": HvacMode.VENT, "hot_adjust": True}, {}, HVACAction.PREHEATING),
        ({}, {"sub_mode": "STANDBY"}, HVACAction.IDLE),
        ({}, {"sub_mode": "OFF"}, HVACAction.IDLE),
        ({"mode": HvacMode.VENT}, {"operating": False}, HVACAction.FAN),
        ({"mode": HvacMode.VENT, "standby": True}, {}, HVACAction.FAN),
        ({"mode": HvacMode.DRY}, {"operating": True}, HVACAction.DRYING),
        ({"mode": HvacMode.DRY, "standby": True}, {}, HVACAction.IDLE),
        ({"mode": HvacMode.COOL}, {}, HVACAction.COOLING),
        ({"mode": HvacMode.AUTO}, {"operating": True, "auto_sub_mode": "AUTO_COOL"}, "cooling"),
        ({"mode": HvacMode.AUTO}, {"auto_sub_mode": "AUTO_HEAT"}, "heating"),
        ({"mode": HvacMode.AUTO}, {"auto_sub_mode": "AUTO_IDLE"}, None),
        ({"mode": HvacMode.AUTO}, {"operating": True}, None),
        ({"mode": HvacMode.AUTO, "auto_active": HvacMode.HEAT}, {"operating": True}, "heating"),
        (
            {"mode": HvacMode.AUTO, "auto_active": HvacMode.COOL},
            {"auto_sub_mode": "AUTO_HEAT"},
            "cooling",
        ),
        ({"standby": True}, {"sub_mode": "NORMAL"}, HVACAction.IDLE),
        ({}, {"sub_mode": "NORMAL"}, HVACAction.HEATING),
        # The runtime counter alone is not a compressor signal.
        ({"mode": HvacMode.COOL}, {"compressor_runtime_minutes": 100}, HVACAction.COOLING),
    ],
)
async def test_hvac_action_from_cn105(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    status: dict[str, Any],
    telemetry: dict[str, Any],
    expected: str | None,
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    fakes.local.status[SERIAL] = heat_status(**status)
    await coordinator.async_refresh()
    _push_cn105(fakes, coordinator, **telemetry)
    await hass.async_block_till_done()
    assert _action(hass) == expected


async def test_hvac_action_ignores_stale_cn105(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    _push_cn105(fakes, coordinator, operating=False)
    await hass.async_block_till_done()
    assert _action(hass) == HVACAction.IDLE
    fakes.clock.advance(FRESH_INTERVALS * coordinator.hub.cn105_interval + 1)
    coordinator.async_update_listeners()
    await hass.async_block_till_done()
    assert _action(hass) == HVACAction.HEATING


async def test_hvac_action_ignores_unread_cn105(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    fakes.local.status[SERIAL] = heat_status(cn105=Cn105Telemetry(operating=False))
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _action(hass) == HVACAction.HEATING


async def _setup_parked(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    parked: str = "heat",
    **status: Any,
) -> KumoDeviceCoordinator:
    """Local unit restored as parked: off, with a fan park record."""
    entry = local_entry(fan_park={SERIAL: {"enabled": True, "restart_margin": 1.0}})
    seed_store(hass_storage, LOCAL_UNIQUE_ID, unit(), meta={SERIAL: {"name": "Redacted A"}})
    key = f"ha_kumo_ws.{entry.entry_id}.fan_park"
    records = {SERIAL: {"mode": parked, "at": fakes.clock.now()}}
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": records}
    fakes.local.status[SERIAL] = heat_status(**{"power": False, "room_temp": 21.5, **status})
    fakes.local.profile[SERIAL] = Capabilities.from_profile(PROFILE_FULL)
    await setup_entry(hass, entry)
    return entry.runtime_data.coordinators[SERIAL]


def _parked(coordinator: KumoDeviceCoordinator) -> HvacMode | None:
    return coordinator.hub.controllers[SERIAL].parked_mode


async def test_parked_shows_intended_mode(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await _setup_parked(hass, fakes, hass_storage, "auto", mode=None)
    state = hass.states.get(ENTITY)
    assert state is not None
    assert state.state == HVACMode.HEAT_COOL
    assert state.attributes["hvac_action"] == HVACAction.IDLE
    assert state.attributes["target_temp_low"] == 21.0
    assert state.attributes["target_temp_high"] == 24.0
    assert state.attributes["min_temp"] == 10.0
    assert state.attributes["max_temp"] == 31.0


async def test_turn_on_resumes_parked_mode(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await _setup_parked(hass, fakes, hass_storage, "auto", mode=None)
    await _call(hass, "turn_on")
    assert _sent(fakes) == [SetMode(HvacMode.AUTO)]
    assert _parked(coordinator) is None
    assert hass.states.get(ENTITY).state == HVACMode.HEAT_COOL  # type: ignore[union-attr]


async def test_turn_on_resume_failure_stays_parked(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await _setup_parked(hass, fakes, hass_storage)
    fakes.local.exec_errors = [LocalConnectionError("timeout")]
    with pytest.raises(HomeAssistantError):
        await _call(hass, "turn_on")
    assert _parked(coordinator) is HvacMode.HEAT
    state = hass.states.get(ENTITY)
    assert state is not None and state.state == HVACMode.HEAT
    assert state.attributes["hvac_action"] == HVACAction.IDLE
    await hass.async_block_till_done()


async def test_turn_off_while_parked(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await _setup_parked(hass, fakes, hass_storage)
    await _call(hass, "turn_off")
    assert _sent(fakes) == [SetPower(False)]
    assert _parked(coordinator) is None
    assert hass.states.get(ENTITY).state == HVACMode.OFF  # type: ignore[union-attr]


async def test_set_hvac_mode_while_parked(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await _setup_parked(hass, fakes, hass_storage)
    await _call(hass, "set_hvac_mode", hvac_mode=HVACMode.HEAT)
    assert _sent(fakes) == []
    assert _parked(coordinator) is HvacMode.HEAT
    await _call(hass, "set_hvac_mode", hvac_mode=HVACMode.COOL)
    assert _sent(fakes) == [SetMode(HvacMode.COOL)]
    assert _parked(coordinator) is None
    assert hass.states.get(ENTITY).state == HVACMode.COOL  # type: ignore[union-attr]


async def test_set_hvac_mode_off_while_parked(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await _setup_parked(hass, fakes, hass_storage)
    await _call(hass, "set_hvac_mode", hvac_mode=HVACMode.OFF)
    assert _sent(fakes) == [SetPower(False)]
    assert _parked(coordinator) is None
    state = hass.states.get(ENTITY)
    assert state is not None and state.state == HVACMode.OFF
    assert state.attributes["hvac_action"] == HVACAction.OFF


async def test_set_hvac_mode_validates_before_cancel(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await _setup_parked(hass, fakes, hass_storage)
    coordinator.capabilities = Capabilities.from_profile(PROFILE_BASIC)
    with pytest.raises(ServiceValidationError):
        await _call(hass, "set_hvac_mode", hvac_mode=HVACMode.DRY)
    assert _sent(fakes) == []
    assert _parked(coordinator) is HvacMode.HEAT


async def test_set_temperature_while_parked_stays_parked(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await _setup_parked(hass, fakes, hass_storage)
    await _call(hass, "set_temperature", temperature=21.5)
    await _call(hass, "set_temperature", temperature=21.0, hvac_mode=HVACMode.HEAT)
    assert _sent(fakes) == [SetSetpoints(heat=21.5), SetSetpoints(heat=21.0)]
    assert _parked(coordinator) is HvacMode.HEAT
    state = hass.states.get(ENTITY)
    assert state is not None and state.state == HVACMode.HEAT
    assert state.attributes["temperature"] == 21.0


async def test_set_temperature_with_new_mode_cancels_park(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await _setup_parked(hass, fakes, hass_storage)
    await _call(hass, "set_temperature", temperature=25, hvac_mode=HVACMode.COOL)
    assert _sent(fakes) == [Batch((SetMode(HvacMode.COOL), SetSetpoints(cool=25.0)))]
    assert _parked(coordinator) is None


async def test_setpoint_change_past_margin_resumes(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await _setup_parked(hass, fakes, hass_storage)
    fakes.clock.advance(ControlOptions().min_off)
    await _call(hass, "set_temperature", temperature=22.5)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _sent(fakes) == [SetSetpoints(heat=22.5), SetMode(HvacMode.HEAT)]
    assert _parked(coordinator) is None


async def test_hvac_action_without_telemetry(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    assert _action(hass) == HVACAction.HEATING
    for status, expected in (
        ({"standby": True}, HVACAction.IDLE),
        ({"hot_adjust": True}, HVACAction.PREHEATING),
        ({"defrost": True}, HVACAction.DEFROSTING),
        ({"mode": HvacMode.AUTO}, None),
        ({"mode": HvacMode.AUTO, "auto_active": HvacMode.COOL}, HVACAction.COOLING),
        ({"power": False}, HVACAction.OFF),
    ):
        flags = {"standby": False, "hot_adjust": False, "defrost": False}
        fakes.local.status[SERIAL] = heat_status(**{**flags, **status})
        await coordinator.async_refresh()
        await hass.async_block_till_done()
        assert _action(hass) == expected, status


# dynamic fan mode

SMART = {SERIAL: {"smart_fan": True}}


def _fan(hass: HomeAssistant) -> tuple[list[str], str | None]:
    state = hass.states.get(ENTITY)
    assert state is not None
    return state.attributes["fan_modes"], state.attributes.get("fan_mode")


def _smart_stored(hass_storage: dict[str, Any], entry_id: str) -> Any:
    return hass_storage[f"ha_kumo_ws.{entry_id}.fan_park"]["data"]


async def test_smart_fan_mode_listed_only_when_enabled(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await setup_local(hass, fakes, hass_storage)
    modes, mode = _fan(hass)
    assert "dynamic" not in modes and mode == "auto"
    with pytest.raises(ServiceValidationError):
        await _call(hass, "set_fan_mode", fan_mode="dynamic")
    assert _sent(fakes) == []


async def test_auto_off_only_has_no_smart_mode(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await setup_local(hass, fakes, hass_storage, fan_park={SERIAL: {"enabled": True}})
    assert "dynamic" not in _fan(hass)[0]


async def test_smart_fan_mode_selection_and_persistence(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage, fan_park=SMART)
    entry = coordinator.config_entry
    modes, mode = _fan(hass)
    assert modes[-1] == "dynamic" and mode == "auto"
    assert _sent(fakes) == []
    await _call(hass, "set_fan_mode", fan_mode="dynamic")
    await hass.async_block_till_done(wait_background_tasks=True)
    # 1 C below the heat setpoint is half of the 2 C full speed distance.
    assert _sent(fakes) == [SetFanSpeed(FanSpeed.LOW)]
    assert _fan(hass)[1] == "dynamic"
    assert coordinator.hub.controllers[SERIAL].smart_fan_active
    assert _smart_stored(hass_storage, entry.entry_id) == {
        SERIAL: {"park": None, "smart_fan": True}
    }
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _fan(hass)[1] == "dynamic"
    await _call(hass, "set_fan_mode", fan_mode="quiet")
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _sent(fakes)[-1] == SetFanSpeed(FanSpeed.QUIET)
    assert _fan(hass)[1] == "quiet"
    assert _smart_stored(hass_storage, entry.entry_id) == {}


async def test_smart_fan_selection_ignored_when_option_disabled(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage, fan_park=SMART)
    entry = coordinator.config_entry
    await _call(hass, "set_fan_mode", fan_mode="dynamic")
    await hass.async_block_till_done(wait_background_tasks=True)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "fan_park": {SERIAL: {"enabled": True}}}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    modes, mode = _fan(hass)
    assert "dynamic" not in modes
    assert mode == "auto"
