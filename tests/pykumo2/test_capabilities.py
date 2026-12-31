"""Capabilities.from_profile, ported from pykumo tests/test_fan_speeds.py plus masking."""

from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.domain.capabilities import (
    Capabilities,
    SetpointRange,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import FanSpeed, HvacMode, VaneDirection

F = FanSpeed
FIVE = [F.SUPER_QUIET, F.QUIET, F.LOW, F.POWERFUL, F.SUPER_POWERFUL]
FOUR = [F.QUIET, F.LOW, F.POWERFUL, F.SUPER_POWERFUL]
VANES = [
    VaneDirection.HORIZONTAL,
    VaneDirection.MIDHORIZONTAL,
    VaneDirection.MIDPOINT,
    VaneDirection.MIDVERTICAL,
    VaneDirection.VERTICAL,
    VaneDirection.AUTO,
]

FULL_PROFILE: dict[str, Any] = {
    "numberOfFanSpeeds": 3,
    "hasFanSpeedAuto": True,
    "hasModeDry": True,
    "hasModeHeat": True,
    "hasModeVent": True,
    "hasVaneDir": True,
    "hasVaneSwing": True,
    "usesSetPointInDryMode": True,
    "hasDefrost": True,
    "hasStandby": True,
    "hasHotAdjust": True,
    "maximumSetPoints": {"auto": 31, "cool": 31, "heat": 31},
    "minimumSetPoints": {"auto": 16, "cool": 16, "heat": 10},
}


@pytest.mark.parametrize(
    ("speeds", "has_auto", "expected", "raw_low"),
    [
        (3, False, FIVE, False),
        (3, True, [*FIVE, F.AUTO], False),
        (4, False, FOUR, True),
        (4, True, [*FOUR, F.AUTO], True),
        (5, False, FIVE, False),
        (None, False, FIVE, False),
        (7, False, FIVE, False),
    ],
)
def test_fan_speeds(
    speeds: int | None, has_auto: bool, expected: list[FanSpeed], raw_low: bool
) -> None:
    profile: dict[str, Any] = {} if speeds is None else {"numberOfFanSpeeds": speeds}
    if has_auto:
        profile["hasFanSpeedAuto"] = True
    caps = Capabilities.from_profile(profile)
    assert list(caps.fan_speeds) == expected
    assert caps.raw_low_label is raw_low
    assert caps.number_of_fan_speeds == speeds


def test_three_speed_full_range_bounds() -> None:
    caps = Capabilities.from_profile({"numberOfFanSpeeds": 3})
    assert caps.fan_speeds[0] is F.SUPER_QUIET
    assert caps.fan_speeds[-1] is F.SUPER_POWERFUL


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        ({}, []),
        ({"hasVaneDir": False, "hasVaneSwing": True}, []),
        ({"hasVaneDir": True}, VANES),
        ({"hasVaneDir": True, "hasVaneSwing": True}, [*VANES, VaneDirection.SWING]),
    ],
)
def test_vane_directions(profile: dict[str, Any], expected: list[VaneDirection]) -> None:
    caps = Capabilities.from_profile(profile)
    assert list(caps.vane_directions) == expected
    assert caps.has_vane is bool(expected)
    assert caps.has_swing is (VaneDirection.SWING in expected)


M = HvacMode
ALL = {M.OFF, M.COOL, M.HEAT, M.DRY, M.VENT, M.AUTO}


@pytest.mark.parametrize(
    ("overlay", "expected"),
    [
        (None, ALL),
        # Prevention set, but profile has auto setpoints: auto stays (pykumo quirk).
        ({"autoModePrevention": True, "userHasModeDry": True, "userHasModeHeat": True}, ALL),
        ({"autoModeDisable": True}, ALL),
        ({"userHasModeDry": False, "userHasModeHeat": True}, ALL - {M.DRY}),
        ({"userHasModeDry": True, "userHasModeHeat": False}, ALL - {M.HEAT}),
        # Local overlay: a missing flag masks the mode (pykumo parity).
        ({"userHasModeDry": True}, ALL - {M.HEAT}),
        ({"userHasModeHeat": True}, ALL - {M.DRY}),
        ({"autoModePrevention": False}, ALL - {M.DRY, M.HEAT}),
        ({"autoModePrevention": True, "userHasModeDry": 0, "userHasModeHeat": 1}, ALL - {M.DRY}),
        # Cloud overlay stays lenient.
        ({"modeDry": False}, ALL - {M.DRY}),
        ({"modeHeat": False}, ALL - {M.HEAT}),
        ({"modeDry": True}, ALL),
        ({"modeDry": False, "modeHeat": False}, ALL - {M.DRY, M.HEAT}),
        ({"userHasModeDry": True, "userHasModeHeat": True}, ALL),
        ({"userHasModeDry": False, "userHasModeHeat": False}, ALL - {M.DRY, M.HEAT}),
    ],
)
def test_mode_masking(overlay: dict[str, Any] | None, expected: set[HvacMode]) -> None:
    assert Capabilities.from_profile(FULL_PROFILE, overlay).hvac_modes == expected


@pytest.mark.parametrize(
    ("setpoint_keys", "overlay", "has_auto"),
    [
        ({}, {"autoModePrevention": True}, False),
        ({}, {"autoModeDisable": True}, False),
        ({}, {"autoModePrevention": False}, True),
        ({}, None, True),
        ({"maximumSetPoints": {"auto": 30}}, {"autoModePrevention": True}, True),
        ({"minimumSetPoints": {"auto": 16}}, {"autoModePrevention": True}, True),
        ({"minimumSetPoints": {"cool": 16}}, {"autoModePrevention": True}, False),
    ],
)
def test_auto_mode(
    setpoint_keys: dict[str, Any], overlay: dict[str, Any] | None, has_auto: bool
) -> None:
    caps = Capabilities.from_profile(setpoint_keys, overlay)
    assert (M.AUTO in caps.hvac_modes) is has_auto


def test_profile_without_optional_modes() -> None:
    caps = Capabilities.from_profile({"hasModeDry": False}, {"autoModePrevention": True})
    assert caps.hvac_modes == {M.OFF, M.COOL}


def test_setpoint_limits_from_profile() -> None:
    caps = Capabilities.from_profile(FULL_PROFILE)
    assert caps.setpoints.heat == SetpointRange(10, 31)
    assert caps.setpoints.cool == SetpointRange(16, 31)
    assert caps.setpoints.auto == SetpointRange(16, 31)
    assert caps.uses_setpoint_in_dry and caps.has_defrost
    assert caps.has_standby and caps.has_hot_adjust


@pytest.mark.parametrize(
    "overlay",
    [
        {"userMinCoolSetPoint": 18, "userMaxHeatSetPoint": 28},
        {"minSetpoint": 18, "maxSetpoint": 28},
        {"minSetPoint": 18, "maxSetPoint": 28},
    ],
)
def test_setpoint_overlay_narrows(overlay: dict[str, Any]) -> None:
    caps = Capabilities.from_profile(FULL_PROFILE, overlay)
    assert caps.setpoints.heat == SetpointRange(10, 28)
    assert caps.setpoints.cool == SetpointRange(18, 31)
    assert caps.setpoints.auto == SetpointRange(16, 31)
    assert caps.heat_range(M.AUTO) == SetpointRange(10, 28)
    assert caps.cool_range(M.AUTO) == SetpointRange(18, 31)
    assert caps.heat_range(M.HEAT) == SetpointRange(10, 28)
    assert caps.cool_range(M.DRY) == SetpointRange(18, 31)


def test_setpoint_overlay_ignored_when_inverting_range() -> None:
    caps = Capabilities.from_profile(FULL_PROFILE, {"userMinCoolSetPoint": 40})
    assert caps.setpoints.cool == SetpointRange(16, 31)


def test_setpoint_defaults_for_missing_or_bad_values() -> None:
    caps = Capabilities.from_profile(
        {"minimumSetPoints": {"heat": "x", "cool": 20}, "maximumSetPoints": {"cool": 18}}
    )
    assert caps.setpoints.heat == SetpointRange(16, 31)
    assert caps.setpoints.cool == SetpointRange(16, 31)


def test_cloud_profile_payload_keys_accepted() -> None:
    payload = {
        **FULL_PROFILE,
        "numberOfFanSpeeds": 4,
        "deviceSerial": "REDACTED_SERIAL_1",
        "date": "2025-01-01T00:00:00Z",
    }
    caps = Capabilities.from_profile(payload, {"autoModeDisable": False, "modeDry": False})
    assert caps.raw_low_label
    assert M.DRY not in caps.hvac_modes


def test_default() -> None:
    caps = Capabilities.default()
    assert caps.hvac_modes == {M.OFF, M.COOL, M.HEAT}
    assert list(caps.fan_speeds) == [*FIVE, F.AUTO]
    assert caps.vane_directions == ()
    for rng in (caps.setpoints.heat, caps.setpoints.cool, caps.setpoints.auto):
        assert rng == SetpointRange(16, 31)
