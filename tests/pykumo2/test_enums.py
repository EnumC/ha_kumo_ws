"""Tests for lenient enum parsing and operation-mode decoding."""

import pytest

from custom_components.ha_kumo_ws.pykumo2.domain.enums import (
    SETTABLE_TEMP_SOURCES,
    FanSpeed,
    HvacMode,
    TempSource,
    decode_operation_mode,
)


def test_parse_is_case_insensitive() -> None:
    assert FanSpeed.parse("superquiet") is FanSpeed.SUPER_QUIET
    assert FanSpeed.parse("SUPERPOWERFUL") is FanSpeed.SUPER_POWERFUL
    assert HvacMode.parse("Heat") is HvacMode.HEAT


@pytest.mark.parametrize("value", ["turbo", "", None, 3, b"heat"])
def test_parse_unknown_returns_none(value: object) -> None:
    assert HvacMode.parse(value) is None


def test_parse_passes_members_through() -> None:
    assert HvacMode.parse(HvacMode.COOL) is HvacMode.COOL


def test_unset_temp_source_is_not_settable() -> None:
    assert not TempSource.UNSET.is_settable
    assert TempSource.UNSET not in SETTABLE_TEMP_SOURCES
    assert TempSource.REMOTE in SETTABLE_TEMP_SOURCES


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("autoHeat", {"power": True, "mode": HvacMode.AUTO, "auto_active": HvacMode.HEAT}),
        ("AUTOCOOL", {"power": True, "mode": HvacMode.AUTO, "auto_active": HvacMode.COOL}),
        ("off", {"power": False}),
        ("cool", {"power": True, "mode": HvacMode.COOL, "auto_active": None}),
        ("auto", {"power": True, "mode": HvacMode.AUTO, "auto_active": None}),
        ("bogus", {}),
        (None, {}),
    ],
)
def test_decode_operation_mode(raw: object, expected: dict) -> None:
    assert decode_operation_mode(raw) == expected
