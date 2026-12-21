"""Tests for building unit capabilities from a profile."""

from custom_components.ha_kumo_ws.pykumo2.domain.capabilities import (
    DEFAULT_MAX_C,
    DEFAULT_MIN_C,
    Capabilities,
    SetpointRange,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import FanSpeed, HvacMode, VaneDirection

FULL_PROFILE = {
    "hasModeDry": True,
    "hasModeHeat": True,
    "hasModeVent": True,
    "hasFanSpeedAuto": True,
    "hasVaneDir": True,
    "hasVaneSwing": True,
    "numberOfFanSpeeds": 5,
    "minimumSetPoints": {"heat": 10, "cool": 16, "auto": 16},
    "maximumSetPoints": {"heat": 31, "cool": 31, "auto": 31},
}


def test_setpoint_range_clamp() -> None:
    rng = SetpointRange(16, 31)
    assert rng.clamp(10) == 16
    assert rng.clamp(40) == 31
    assert rng.clamp(20.5) == 20.5


def test_default_is_conservative() -> None:
    caps = Capabilities.default()
    assert caps.hvac_modes == {HvacMode.OFF, HvacMode.COOL, HvacMode.HEAT}
    assert FanSpeed.AUTO in caps.fan_speeds
    assert not caps.has_vane
    assert not caps.has_swing


def test_full_profile() -> None:
    caps = Capabilities.from_profile(FULL_PROFILE)
    assert caps.hvac_modes == set(HvacMode)
    assert caps.fan_speeds[-1] is FanSpeed.AUTO
    assert len(caps.fan_speeds) == 6
    assert caps.has_swing and caps.has_vane
    assert caps.setpoints.heat == SetpointRange(10, 31)
    assert caps.number_of_fan_speeds == 5
    assert not caps.raw_low_label


def test_minimal_profile_has_off_cool_and_auto() -> None:
    caps = Capabilities.from_profile({})
    assert caps.hvac_modes == {HvacMode.OFF, HvacMode.COOL, HvacMode.AUTO}
    assert FanSpeed.AUTO not in caps.fan_speeds
    assert caps.vane_directions == ()
    assert caps.setpoints.heat == SetpointRange(DEFAULT_MIN_C, DEFAULT_MAX_C)


def test_four_speed_units_use_raw_low_label() -> None:
    caps = Capabilities.from_profile({"numberOfFanSpeeds": 4})
    assert caps.fan_speeds == (
        FanSpeed.QUIET,
        FanSpeed.LOW,
        FanSpeed.POWERFUL,
        FanSpeed.SUPER_POWERFUL,
    )
    assert caps.raw_low_label


def test_three_speed_units_accept_five_speeds() -> None:
    caps = Capabilities.from_profile({"numberOfFanSpeeds": 3})
    assert len(caps.fan_speeds) == 5


def test_vane_without_swing() -> None:
    caps = Capabilities.from_profile({"hasVaneDir": True})
    assert caps.has_vane
    assert not caps.has_swing
    assert VaneDirection.SWING not in caps.vane_directions


def test_local_overlay_requires_flags() -> None:
    overlay = {"userHasModeDry": False, "userHasModeHeat": True}
    caps = Capabilities.from_profile(FULL_PROFILE, overlay)
    assert HvacMode.DRY not in caps.hvac_modes
    assert HvacMode.HEAT in caps.hvac_modes


def test_cloud_overlay_masks_only_when_false() -> None:
    caps = Capabilities.from_profile(FULL_PROFILE, {"modeDry": False})
    assert HvacMode.DRY not in caps.hvac_modes
    assert HvacMode.HEAT in caps.hvac_modes


def test_auto_prevention_respected_without_auto_setpoints() -> None:
    profile = {"hasModeHeat": True}
    caps = Capabilities.from_profile(profile, {"autoModeDisable": True})
    assert HvacMode.AUTO not in caps.hvac_modes


def test_auto_prevention_ignored_when_profile_has_auto_setpoints() -> None:
    caps = Capabilities.from_profile(FULL_PROFILE, {"autoModePrevention": True})
    assert HvacMode.AUTO in caps.hvac_modes


def test_user_limits_narrow_ranges() -> None:
    caps = Capabilities.from_profile(
        FULL_PROFILE, {"userMaxHeatSetPoint": 24, "userMinCoolSetPoint": 20}
    )
    assert caps.setpoints.heat == SetpointRange(10, 24)
    assert caps.setpoints.cool == SetpointRange(20, 31)


def test_inverted_user_limit_is_ignored() -> None:
    caps = Capabilities.from_profile(FULL_PROFILE, {"maxSetpoint": 5})
    assert caps.setpoints.heat == SetpointRange(10, 31)


def test_inverted_profile_range_falls_back_to_default() -> None:
    caps = Capabilities.from_profile(
        {"minimumSetPoints": {"cool": 30}, "maximumSetPoints": {"cool": 20}}
    )
    assert caps.setpoints.cool == SetpointRange()
