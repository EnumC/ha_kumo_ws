"""Tests for command validation and optimistic values."""

import math

import pytest

from custom_components.ha_kumo_ws.pykumo2.domain.capabilities import Capabilities
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    Batch,
    CommandValidator,
    InjectRoomTemp,
    RebootAdapter,
    SetFanSpeed,
    SetMode,
    SetPower,
    SetRoomTempOffset,
    SetSetpoints,
    SetTempSource,
    SetVane,
    optimistic_values,
    round_half,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import (
    FanSpeed,
    HvacMode,
    TempSource,
    VaneDirection,
)
from custom_components.ha_kumo_ws.pykumo2.domain.state import DeviceState

CAPS = Capabilities.from_profile(
    {
        "hasModeHeat": True,
        "hasModeDry": True,
        "hasVaneDir": True,
        "hasFanSpeedAuto": True,
        "minimumSetPoints": {"heat": 10, "cool": 16},
        "maximumSetPoints": {"heat": 30, "cool": 31},
    }
)
V = CommandValidator()


def state(**kwargs: object) -> DeviceState:
    return DeviceState(serial="S1", **kwargs)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("value", "expected"),
    [(20.0, 20.0), (20.24, 20.0), (20.25, 20.5), (20.74, 20.5), (20.75, 21.0), (-0.25, 0.0)],
)
def test_round_half(value: float, expected: float) -> None:
    assert round_half(value) == expected


def test_mode_must_be_supported() -> None:
    assert V.validate(SetMode(HvacMode.HEAT), CAPS, state()) == SetMode(HvacMode.HEAT)
    with pytest.raises(ValueError, match="unsupported mode"):
        V.validate(SetMode(HvacMode.VENT), CAPS, state())


def test_fan_and_vane_must_be_supported() -> None:
    assert V.validate(SetFanSpeed(FanSpeed.AUTO), CAPS, state()) == SetFanSpeed(FanSpeed.AUTO)
    with pytest.raises(ValueError, match="unsupported vane"):
        V.validate(SetVane(VaneDirection.SWING), CAPS, state())
    no_auto = Capabilities.from_profile({})
    with pytest.raises(ValueError, match="unsupported fan speed"):
        V.validate(SetFanSpeed(FanSpeed.AUTO), no_auto, state())


def test_unset_temp_source_rejected() -> None:
    with pytest.raises(ValueError, match="not settable"):
        V.validate(SetTempSource(TempSource.UNSET), CAPS, state())
    assert V.validate(SetTempSource(TempSource.REMOTE), CAPS, state()).source is TempSource.REMOTE  # type: ignore[union-attr]


def test_setpoint_rounded_and_clamped() -> None:
    heat = state(mode=HvacMode.HEAT)
    assert V.validate(SetSetpoints(heat=21.3), CAPS, heat) == SetSetpoints(heat=21.5)
    assert V.validate(SetSetpoints(heat=45), CAPS, heat) == SetSetpoints(heat=30.0)
    cool = state(mode=HvacMode.COOL)
    assert V.validate(SetSetpoints(cool=5), CAPS, cool) == SetSetpoints(cool=16.0)


def test_auto_fills_missing_setpoint_from_state() -> None:
    auto = state(mode=HvacMode.AUTO, sp_heat=19.0, sp_cool=25.0)
    assert V.validate(SetSetpoints(cool=24), CAPS, auto) == SetSetpoints(heat=19.0, cool=24.0)


def test_auto_without_known_setpoint_errors() -> None:
    auto = state(mode=HvacMode.AUTO, sp_heat=19.0)
    with pytest.raises(ValueError, match="needs a cool setpoint"):
        V.validate(SetSetpoints(heat=20), CAPS, auto)


def test_empty_setpoints_rejected() -> None:
    with pytest.raises(ValueError, match="no setpoint"):
        V.validate(SetSetpoints(), CAPS, state(mode=HvacMode.HEAT))


@pytest.mark.parametrize("bad", [math.nan, math.inf, True, "20"])
def test_non_finite_setpoint_rejected(bad: object) -> None:
    with pytest.raises(ValueError, match="invalid setpoint"):
        V.validate(SetSetpoints(heat=bad), CAPS, state(mode=HvacMode.HEAT))  # type: ignore[arg-type]


def test_inject_room_temp_range_and_rounding() -> None:
    assert V.validate(InjectRoomTemp(21.26), CAPS, state()) == InjectRoomTemp(21.3)
    with pytest.raises(ValueError, match="out of range"):
        V.validate(InjectRoomTemp(60), CAPS, state())


def test_offset_range_and_rounding() -> None:
    assert V.validate(SetRoomTempOffset(1.3), CAPS, state()) == SetRoomTempOffset(1.5)
    with pytest.raises(ValueError, match="out of range"):
        V.validate(SetRoomTempOffset(-6), CAPS, state())


def test_batch_validates_against_state_after_earlier_commands() -> None:
    # Switching from cool to heat: the setpoint step must be judged in heat mode.
    cmd = Batch((SetMode(HvacMode.HEAT), SetSetpoints(heat=40)))
    result = V.validate(cmd, CAPS, state(mode=HvacMode.COOL))
    assert result == Batch((SetMode(HvacMode.HEAT), SetSetpoints(heat=30.0)))


def test_passthrough_commands() -> None:
    assert V.validate(SetPower(True), CAPS, state()) == SetPower(True)
    assert V.validate(RebootAdapter(), CAPS, state()) == RebootAdapter()


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        (SetPower(False), {"power": False}),
        (SetMode(HvacMode.OFF), {"power": False}),
        (SetMode(HvacMode.COOL), {"power": True, "mode": HvacMode.COOL}),
        (SetSetpoints(heat=20.0), {"sp_heat": 20.0}),
        (SetSetpoints(heat=20.0, cool=24.0), {"sp_heat": 20.0, "sp_cool": 24.0}),
        (SetFanSpeed(FanSpeed.LOW), {"fan_speed": FanSpeed.LOW}),
        (SetVane(VaneDirection.AUTO), {"vane": VaneDirection.AUTO}),
        (SetTempSource(TempSource.REMOTE), {"temp_source": TempSource.REMOTE}),
        (InjectRoomTemp(21.0), {"room_temp": 21.0}),
        (SetRoomTempOffset(1.0), {"room_temp_offset": 1.0}),
        (RebootAdapter(), {}),
    ],
)
def test_optimistic_values(cmd: object, expected: dict) -> None:
    assert optimistic_values(cmd, state()) == expected  # type: ignore[arg-type]


def test_optimistic_values_batch_merges_in_order() -> None:
    cmd = Batch((SetMode(HvacMode.HEAT), SetSetpoints(heat=21.0), SetPower(False)))
    assert optimistic_values(cmd, state()) == {
        "power": False,
        "mode": HvacMode.HEAT,
        "sp_heat": 21.0,
    }
