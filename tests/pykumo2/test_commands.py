"""CommandValidator normalization and optimistic values."""

import math

import pytest

from custom_components.ha_kumo_ws.pykumo2.domain.capabilities import Capabilities
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    Batch,
    Command,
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
        "numberOfFanSpeeds": 5,
        "hasModeHeat": True,
        "hasModeDry": True,
        "hasVaneDir": True,
        "minimumSetPoints": {"heat": 10, "cool": 16, "auto": 16},
        "maximumSetPoints": {"heat": 30, "cool": 31, "auto": 31},
    }
)
V = CommandValidator()


def _state(mode: HvacMode | None, heat: float | None = 20.0, cool: float | None = 25.0):
    return DeviceState("REDACTED_SERIAL_1", power=True, mode=mode, sp_heat=heat, sp_cool=cool)


@pytest.mark.parametrize(
    ("mode", "cmd", "expected"),
    [
        (HvacMode.HEAT, SetSetpoints(heat=21.26), SetSetpoints(heat=21.5)),
        (HvacMode.HEAT, SetSetpoints(heat=21.24), SetSetpoints(heat=21.0)),
        (HvacMode.HEAT, SetSetpoints(heat=5), SetSetpoints(heat=10.0)),
        (HvacMode.HEAT, SetSetpoints(heat=35), SetSetpoints(heat=30.0)),
        (HvacMode.HEAT, SetSetpoints(cool=24), SetSetpoints(heat=20.0, cool=24.0)),
        (HvacMode.COOL, SetSetpoints(cool=12), SetSetpoints(cool=16.0)),
        (HvacMode.COOL, SetSetpoints(heat=19), SetSetpoints(heat=19.0, cool=25.0)),
        (HvacMode.DRY, SetSetpoints(cool=23.3), SetSetpoints(cool=23.5)),
        (HvacMode.AUTO, SetSetpoints(heat=19), SetSetpoints(heat=19.0, cool=25.0)),
        (HvacMode.AUTO, SetSetpoints(cool=26), SetSetpoints(heat=20.0, cool=26.0)),
        (HvacMode.AUTO, SetSetpoints(heat=12, cool=40), SetSetpoints(heat=12.0, cool=31.0)),
        (None, SetSetpoints(heat=21), SetSetpoints(heat=21.0)),
        (HvacMode.VENT, SetSetpoints(cool=22), SetSetpoints(cool=22.0)),
    ],
)
def test_setpoint_normalization(mode: HvacMode | None, cmd: Command, expected: Command) -> None:
    assert V.validate(cmd, CAPS, _state(mode)) == expected


@pytest.mark.parametrize(
    ("mode", "cmd"),
    [
        (HvacMode.HEAT, SetSetpoints()),
        (HvacMode.HEAT, SetSetpoints(cool=24)),
        (HvacMode.COOL, SetSetpoints(heat=20)),
        (HvacMode.AUTO, SetSetpoints(heat=20)),
    ],
)
def test_missing_required_setpoint_raises(mode: HvacMode, cmd: Command) -> None:
    with pytest.raises(ValueError):
        V.validate(cmd, CAPS, _state(mode, heat=None, cool=None))


def test_nan_setpoint_raises() -> None:
    with pytest.raises(ValueError):
        V.validate(SetSetpoints(heat=math.nan), CAPS, _state(HvacMode.HEAT))


@pytest.mark.parametrize(
    "cmd",
    [
        SetMode(HvacMode.VENT),
        SetFanSpeed(FanSpeed.AUTO),
        SetVane(VaneDirection.SWING),
        SetTempSource(TempSource.UNSET),
        InjectRoomTemp(-10.5),
        InjectRoomTemp(50.1),
        InjectRoomTemp(math.inf),
        SetRoomTempOffset(6),
        Batch((SetMode(HvacMode.HEAT), SetMode(HvacMode.VENT))),
    ],
)
def test_invalid_commands_raise(cmd: Command) -> None:
    with pytest.raises(ValueError):
        V.validate(cmd, CAPS, _state(HvacMode.HEAT))


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        (SetPower(True), SetPower(True)),
        (SetMode(HvacMode.OFF), SetMode(HvacMode.OFF)),
        (SetMode(HvacMode.AUTO), SetMode(HvacMode.AUTO)),
        (SetFanSpeed(FanSpeed.LOW), SetFanSpeed(FanSpeed.LOW)),
        (SetVane(VaneDirection.MIDPOINT), SetVane(VaneDirection.MIDPOINT)),
        (SetTempSource(TempSource.API), SetTempSource(TempSource.API)),
        (InjectRoomTemp(18.46), InjectRoomTemp(18.5)),
        (SetRoomTempOffset(-1.3), SetRoomTempOffset(-1.5)),
        (RebootAdapter(), RebootAdapter()),
    ],
)
def test_valid_commands(cmd: Command, expected: Command) -> None:
    assert V.validate(cmd, CAPS, _state(HvacMode.HEAT)) == expected


def test_batch_uses_mode_from_earlier_command() -> None:
    state = _state(HvacMode.HEAT, heat=20.0, cool=25.0)
    cmd = Batch((SetMode(HvacMode.COOL), SetSetpoints(heat=18)))
    assert V.validate(cmd, CAPS, state) == Batch(
        (SetMode(HvacMode.COOL), SetSetpoints(heat=18.0, cool=25.0))
    )


def test_round_half() -> None:
    assert [round_half(v) for v in (20.24, 20.25, 20.74, 20.76)] == [20.0, 20.5, 20.5, 21.0]


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        (SetPower(False), {"power": False}),
        (SetPower(True), {"power": True}),
        (SetMode(HvacMode.OFF), {"power": False}),
        (SetMode(HvacMode.COOL), {"power": True, "mode": HvacMode.COOL}),
        (SetSetpoints(heat=21.0), {"sp_heat": 21.0}),
        (SetSetpoints(heat=21.0, cool=25.0), {"sp_heat": 21.0, "sp_cool": 25.0}),
        (SetFanSpeed(FanSpeed.QUIET), {"fan_speed": FanSpeed.QUIET}),
        (SetVane(VaneDirection.AUTO), {"vane": VaneDirection.AUTO}),
        (SetTempSource(TempSource.API), {"temp_source": TempSource.API}),
        (InjectRoomTemp(19.5), {"room_temp": 19.5}),
        (SetRoomTempOffset(1.0), {"room_temp_offset": 1.0}),
        (RebootAdapter(), {}),
        (
            Batch((SetMode(HvacMode.HEAT), SetSetpoints(heat=22.0))),
            {"power": True, "mode": HvacMode.HEAT, "sp_heat": 22.0},
        ),
    ],
)
def test_optimistic_values(cmd: Command, expected: dict[str, object]) -> None:
    assert optimistic_values(cmd, _state(HvacMode.HEAT)) == expected
