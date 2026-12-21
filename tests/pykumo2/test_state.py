"""Tests for device state helpers and patch application."""

from custom_components.ha_kumo_ws.pykumo2.domain.enums import HvacMode
from custom_components.ha_kumo_ws.pykumo2.domain.holds import HoldTable
from custom_components.ha_kumo_ws.pykumo2.domain.state import (
    DeviceState,
    StatePatch,
    WirelessSensor,
    apply_patch,
)
from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind


def test_effective_mode() -> None:
    assert DeviceState("S", power=False, mode=HvacMode.HEAT).effective_mode is HvacMode.OFF
    assert DeviceState("S", power=True, mode=HvacMode.HEAT).effective_mode is HvacMode.HEAT
    assert DeviceState("S", power=None, mode=HvacMode.COOL).effective_mode is HvacMode.COOL


def test_effective_humidity_prefers_unit_then_sensor_then_mhk2() -> None:
    sensors = (WirelessSensor(0), WirelessSensor(1, humidity=40.0))
    assert DeviceState("S", humidity=50.0, sensors=sensors).effective_humidity == 50.0
    assert DeviceState("S", sensors=sensors, mhk2_humidity=30.0).effective_humidity == 40.0
    assert DeviceState("S", mhk2_humidity=30.0).effective_humidity == 30.0
    assert DeviceState("S").effective_humidity is None


def test_apply_patch_sets_values_and_metadata() -> None:
    patch = StatePatch(TransportKind.CLOUD, {"sp_heat": 21.0, "power": True}, at=123.0)
    out = apply_patch(DeviceState("S"), patch, holds=None, now=123.0)
    assert out.sp_heat == 21.0
    assert out.power is True
    assert out.source is TransportKind.CLOUD
    assert out.updated_at == 123.0


def test_apply_patch_ignores_unknown_and_protected_keys() -> None:
    patch = StatePatch(TransportKind.LOCAL, {"serial": "HIJACK", "bogus": 1, "name": "Den"}, at=1)
    out = apply_patch(DeviceState("S"), patch, holds=None, now=1)
    assert out.serial == "S"
    assert out.name == "Den"


def test_apply_patch_respects_holds() -> None:
    holds = HoldTable()
    holds.add("S", {"sp_heat": 22.0}, ttl=10, now=0)
    start = DeviceState("S", sp_heat=22.0)
    patch = StatePatch(TransportKind.CLOUD, {"sp_heat": 20.0, "power": True}, at=1)
    out = apply_patch(start, patch, holds, now=1)
    assert out.sp_heat == 22.0
    assert out.power is True
