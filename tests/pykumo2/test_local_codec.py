"""LocalCodec request bodies and response decoding."""

from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.domain.capabilities import Capabilities
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    Batch,
    Command,
    InjectRoomTemp,
    RebootAdapter,
    SetFanSpeed,
    SetMode,
    SetPower,
    SetRoomTempOffset,
    SetSetpoints,
    SetTempSource,
    SetVane,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import (
    FanSpeed,
    HvacMode,
    TempSource,
    VaneDirection,
)
from custom_components.ha_kumo_ws.pykumo2.domain.state import DeviceState, WirelessSensor
from custom_components.ha_kumo_ws.pykumo2.errors import (
    CommandNotSupportedError,
    LocalProtocolError,
)
from custom_components.ha_kumo_ws.pykumo2.local.codec import LocalCodec

CODEC = LocalCodec()
CAPS = Capabilities.default()
CAPS_4 = Capabilities.from_profile({"numberOfFanSpeeds": 4, "hasModeHeat": True})
STATE = DeviceState(
    "REDACTED_SERIAL_1", power=True, mode=HvacMode.COOL, temp_source=TempSource.RETURNAIR
)


def _iu(body: str) -> bytes:
    return ('{"c":{"indoorUnit":{"status":{' + body + "}}}}").encode()


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        (SetPower(False), [_iu('"mode":"off"')]),
        (SetMode(HvacMode.OFF), [_iu('"mode":"off"')]),
        (SetMode(HvacMode.HEAT), [_iu('"mode":"heat"')]),
        (SetMode(HvacMode.AUTO), [_iu('"mode":"auto"')]),
        (SetPower(True), [_iu('"mode":"cool"')]),
        (SetSetpoints(heat=21.5), [_iu('"spHeat":21.5')]),
        (SetSetpoints(cool=24.0), [_iu('"spCool":24.0')]),
        (SetSetpoints(heat=20.0, cool=25.5), [_iu('"spHeat":20.0'), _iu('"spCool":25.5')]),
        (SetFanSpeed(FanSpeed.LOW), [_iu('"fanSpeed":"low"')]),
        (SetFanSpeed(FanSpeed.SUPER_QUIET), [_iu('"fanSpeed":"superQuiet"')]),
        (SetVane(VaneDirection.MIDHORIZONTAL), [_iu('"vaneDir":"midhorizontal"')]),
        (SetTempSource(TempSource.API), [_iu('"tempSource":"api"')]),
        (RebootAdapter(), [b'{"c":{"adapter":{"status":{"runState":"reboot"}}}}']),
    ],
)
def test_encode(cmd: Command, expected: list[bytes]) -> None:
    assert CODEC.encode(cmd, STATE, CAPS) == expected


def test_low_label_on_four_speed_units() -> None:
    assert CODEC.encode(SetFanSpeed(FanSpeed.LOW), STATE, CAPS_4) == [_iu('"fanSpeed":"Low"')]
    assert CODEC.encode(SetFanSpeed(FanSpeed.QUIET), STATE, CAPS_4) == [_iu('"fanSpeed":"quiet"')]


@pytest.mark.parametrize(
    ("mode", "caps", "expected"),
    [
        (None, CAPS, "heat"),
        (HvacMode.OFF, CAPS, "heat"),
        (HvacMode.DRY, CAPS, "dry"),
        (None, Capabilities.from_profile({}, {"autoModePrevention": True}), "cool"),
    ],
)
def test_power_on_resumes_mode(mode: HvacMode | None, caps: Capabilities, expected: str) -> None:
    state = DeviceState("REDACTED_SERIAL_1", power=False, mode=mode)
    assert CODEC.encode(SetPower(True), state, caps) == [_iu(f'"mode":"{expected}"')]


def test_room_temp_requires_api_source() -> None:
    with pytest.raises(CommandNotSupportedError):
        CODEC.encode(InjectRoomTemp(18.5), STATE, CAPS)
    api = DeviceState("REDACTED_SERIAL_1", temp_source=TempSource.API)
    assert CODEC.encode(InjectRoomTemp(18.46), api, CAPS) == [_iu('"roomTemp":18.5')]
    assert CODEC.encode(InjectRoomTemp(18), api, CAPS) == [_iu('"roomTemp":18.0')]


def test_batch_concatenates_and_threads_temp_source() -> None:
    cmd = Batch((SetTempSource(TempSource.API), InjectRoomTemp(19.0), SetMode(HvacMode.HEAT)))
    assert CODEC.encode(cmd, STATE, CAPS) == [
        _iu('"tempSource":"api"'),
        _iu('"roomTemp":19.0'),
        _iu('"mode":"heat"'),
    ]


def test_set_unset_temp_source_raises() -> None:
    with pytest.raises(ValueError):
        CODEC.encode(SetTempSource(TempSource.UNSET), STATE, CAPS)


def test_room_temp_offset_gated_by_flag() -> None:
    assert not CODEC.supports(SetRoomTempOffset(1.0))
    assert not CODEC.supports(Batch((SetMode(HvacMode.HEAT), SetRoomTempOffset(1.0))))
    with pytest.raises(CommandNotSupportedError):
        CODEC.encode(SetRoomTempOffset(1.0), STATE, CAPS)
    enabled = LocalCodec(local_room_temp_offset=True)
    assert enabled.supports(SetRoomTempOffset(1.0))
    assert enabled.encode(SetRoomTempOffset(-1.5), STATE, CAPS) == [
        b'{"c":{"adapter":{"status":{"roomTempOffset":-1.5}}}}'
    ]
    assert enabled.encode(SetRoomTempOffset(2.0), STATE, CAPS) == [
        b'{"c":{"adapter":{"status":{"roomTempOffset":2}}}}'
    ]


@pytest.mark.parametrize(
    "cmd", [SetTempSource(TempSource.API), InjectRoomTemp(20), RebootAdapter(), SetPower(True)]
)
def test_supports_local_commands(cmd: Command) -> None:
    assert CODEC.supports(cmd)


@pytest.mark.parametrize(
    ("node", "index", "expected"),
    [
        ("status", 0, b'{"c":{"indoorUnit":{"status":{}}}}'),
        ("profile", 0, b'{"c":{"indoorUnit":{"profile":{}}}}'),
        ("adapter", 0, b'{"c":{"adapter":{"status":{}}}}'),
        ("mhk2", 0, b'{"c":{"mhk2":{"status":{}}}}'),
        ("sensors", 2, b'{"c":{"sensors":{"2":{}}}}'),
    ],
)
def test_query(node: Any, index: int, expected: bytes) -> None:
    assert CODEC.query(node, index) == expected


@pytest.mark.parametrize(("node", "index"), [("cn105", 0), ("sensors", 4)])
def test_query_invalid(node: Any, index: int) -> None:
    with pytest.raises(ValueError):
        CODEC.query(node, index)


STATUS: dict[str, Any] = {
    "activeThermistor": "unset",
    "defrost": False,
    "fanSpeed": "auto",
    "filterDirty": True,
    "hotAdjust": False,
    "mode": "cool",
    "roomTemp": 25.5,
    "runTest": 0,
    "spCool": 25.5,
    "spHeat": 21,
    "standby": False,
    "tempSource": "returnair",
    "vaneDir": "auto",
}


def _status(**overrides: Any) -> dict[str, Any]:
    return {"r": {"indoorUnit": {"status": {**STATUS, **overrides}}}}


def test_decode_status() -> None:
    assert CODEC.decode_status(_status()) == {
        "power": True,
        "mode": HvacMode.COOL,
        "auto_active": None,
        "sp_heat": 21.0,
        "sp_cool": 25.5,
        "room_temp": 25.5,
        "filter_dirty": True,
        "defrost": False,
        "standby": False,
        "hot_adjust": False,
        "fan_speed": FanSpeed.AUTO,
        "vane": VaneDirection.AUTO,
        "temp_source": TempSource.RETURNAIR,
        "active_thermistor": TempSource.UNSET,
    }


@pytest.mark.parametrize(
    ("mode", "expected"),
    [
        ("off", {"power": False}),
        ("autoHeat", {"power": True, "mode": HvacMode.AUTO, "auto_active": HvacMode.HEAT}),
        ("autoCool", {"power": True, "mode": HvacMode.AUTO, "auto_active": HvacMode.COOL}),
        ("auto", {"power": True, "mode": HvacMode.AUTO, "auto_active": None}),
        ("bogus", {}),
    ],
)
def test_decode_status_mode(mode: str, expected: dict[str, Any]) -> None:
    values = CODEC.decode_status(_status(mode=mode))
    assert {k: values[k] for k in ("power", "mode", "auto_active") if k in values} == expected


def test_decode_status_lenient_values() -> None:
    values = CODEC.decode_status(_status(fanSpeed="Low", vaneDir="sideways", spHeat=None))
    assert values["fan_speed"] is FanSpeed.LOW
    assert "vane" not in values
    assert "sp_heat" not in values


def test_decode_status_missing_node() -> None:
    with pytest.raises(LocalProtocolError):
        CODEC.decode_status({"_api_error": "device_authentication_error"})


ADAPTER: dict[str, Any] = {
    "r": {
        "adapter": {
            "status": {
                "autoModePrevention": True,
                "ledDisabled": True,
                "localNetwork": {"stationMode": {"RSSI": -41, "SSID": "REDACTED_SSID"}},
                "name": "Redacted A",
                "password": "dGVzdA==",
                "receiverRelay": "none",
                "roomTempOffset": 0,
                "runState": "normal",
                "userHasModeDry": True,
                "userHasModeHeat": False,
                "userMaxHeatSetPoint": 30,
                "userMinCoolSetPoint": 16,
            }
        }
    }
}


def test_decode_adapter_drops_password() -> None:
    values, overlay = CODEC.decode_adapter(ADAPTER)
    assert values == {"wifi_rssi": -41, "run_state": "normal", "room_temp_offset": 0.0}
    assert overlay == {
        "autoModePrevention": True,
        "userHasModeDry": True,
        "userHasModeHeat": False,
        "userMinCoolSetPoint": 16,
        "userMaxHeatSetPoint": 30,
    }
    assert "dGVzdA==" not in repr((values, overlay))


def test_decode_profile_with_adapter_overlay() -> None:
    _, overlay = CODEC.decode_adapter(ADAPTER)
    profile = {"r": {"indoorUnit": {"profile": {"hasModeHeat": True, "hasModeDry": True}}}}
    caps = CODEC.decode_profile(profile, overlay)
    assert caps.hvac_modes == {HvacMode.OFF, HvacMode.COOL, HvacMode.DRY}


def test_decode_sensors() -> None:
    response = {
        "r": {
            "sensors": {
                "0": {
                    "uuid": "u-0",
                    "temperature": 21.5,
                    "humidity": 40,
                    "battery": 90,
                    "rssi": -60,
                    "txPower": 4,
                },
                "1": {"uuid": None, "temperature": None},
                "2": {"uuid": "u-2", "humidity": None},
            }
        }
    }
    assert CODEC.decode_sensors(response) == {
        "sensors": (
            WirelessSensor(0, "u-0", 21.5, 40.0, 90, -60, 4),
            WirelessSensor(2, "u-2"),
        )
    }


def test_decode_mhk2() -> None:
    assert CODEC.decode_mhk2({"r": {"mhk2": {"status": {"indoorHumid": 45}}}}) == {
        "mhk2_humidity": 45.0
    }
    assert CODEC.decode_mhk2({"r": {"mhk2": {"status": {"indoorHumid": None}}}}) == {}
    assert CODEC.decode_mhk2({"r": {"mhk2": "__no_such_option"}}) == {}
