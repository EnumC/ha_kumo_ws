"""CloudCodec request bodies and payload decoding."""

from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.cloud.codec import CloudCodec, CloudRequest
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
from custom_components.ha_kumo_ws.pykumo2.domain.state import DeviceState
from custom_components.ha_kumo_ws.pykumo2.errors import CommandNotSupportedError

CODEC = CloudCodec()
STATE = DeviceState("REDACTED_SERIAL_1", power=True, mode=HvacMode.HEAT)


def _send(commands: dict[str, Any]) -> CloudRequest:
    return CloudRequest("send", {"deviceSerial": "REDACTED_SERIAL_1", "commands": commands})


@pytest.mark.parametrize(
    ("cmd", "expected"),
    [
        (SetPower(False), [_send({"power": 0, "operationMode": "off"})]),
        (SetMode(HvacMode.OFF), [_send({"power": 0, "operationMode": "off"})]),
        (SetPower(True), [_send({"power": 1, "operationMode": "heat"})]),
        (SetMode(HvacMode.COOL), [_send({"power": 1, "operationMode": "cool"})]),
        (SetMode(HvacMode.VENT), [_send({"power": 1, "operationMode": "vent"})]),
        (SetSetpoints(heat=21.5), [_send({"operationMode": "heat", "spHeat": 21.5})]),
        (
            SetSetpoints(heat=20.0, cool=25.0),
            [_send({"operationMode": "heat", "spHeat": 20.0, "spCool": 25.0})],
        ),
        (SetFanSpeed(FanSpeed.LOW), [_send({"fanSpeed": "low"})]),
        (SetVane(VaneDirection.SWING), [_send({"airDirection": "swing"})]),
        (
            SetRoomTempOffset(-1.5),
            [
                CloudRequest(
                    "relay",
                    {
                        "serial": "REDACTED_SERIAL_1",
                        "adapter": {"status": {"roomTempOffset": -1.5}},
                    },
                )
            ],
        ),
    ],
)
def test_encode(cmd: Command, expected: list[CloudRequest]) -> None:
    assert CODEC.supports(cmd)
    assert CODEC.encode(cmd, STATE) == expected


@pytest.mark.parametrize("mode", [None, HvacMode.OFF])
def test_power_on_without_known_mode(mode: HvacMode | None) -> None:
    state = DeviceState("REDACTED_SERIAL_1", power=False, mode=mode)
    assert CODEC.encode(SetPower(True), state) == [_send({"power": 1})]


def test_batch_merges_sends_and_keeps_relays() -> None:
    cmd = Batch(
        (
            SetMode(HvacMode.AUTO),
            SetSetpoints(heat=20.0, cool=24.0),
            SetRoomTempOffset(1.0),
            SetFanSpeed(FanSpeed.AUTO),
        )
    )
    assert CODEC.encode(cmd, STATE) == [
        _send({"power": 1, "operationMode": "auto", "spHeat": 20.0, "spCool": 24.0}),
        CloudRequest(
            "relay", {"serial": "REDACTED_SERIAL_1", "adapter": {"status": {"roomTempOffset": 1.0}}}
        ),
        _send({"fanSpeed": "auto"}),
    ]


@pytest.mark.parametrize(
    "cmd",
    [
        SetTempSource(TempSource.API),
        InjectRoomTemp(20.0),
        RebootAdapter(),
        Batch((SetMode(HvacMode.HEAT), RebootAdapter())),
    ],
)
def test_local_only_commands(cmd: Command) -> None:
    assert not CODEC.supports(cmd)
    with pytest.raises(CommandNotSupportedError):
        CODEC.encode(cmd, STATE)


DEVICE_UPDATE: dict[str, Any] = {
    "id": "adapter-id",
    "deviceSerial": "REDACTED_SERIAL_1",
    "rssi": -42,
    "power": 1,
    "operationMode": "autoHeat",
    "humidity": 43,
    "scheduleOwner": "adapter",
    "fanSpeed": "auto",
    "airDirection": "vertical",
    "roomTemp": 22,
    "twoFiguresCode": "A0",
    "spCool": 23,
    "spHeat": 21.5,
    "spAuto": None,
    "activeThermistor": None,
    "tempSource": None,
    "modelNumber": "REDACTED_MODEL",
    "connected": True,
    "displayConfig": {"filter": True, "defrost": False, "hotAdjust": False, "standby": True},
    "unknownKey": {"nested": 1},
}


def test_decode_device_update() -> None:
    assert CODEC.decode_event("device_update", DEVICE_UPDATE) == (
        "REDACTED_SERIAL_1",
        {
            "power": True,
            "mode": HvacMode.AUTO,
            "auto_active": HvacMode.HEAT,
            "sp_heat": 21.5,
            "sp_cool": 23.0,
            "room_temp": 22.0,
            "humidity": 43.0,
            "wifi_rssi": -42,
            "error_code": "A0",
            "model_number": "REDACTED_MODEL",
            "fan_speed": FanSpeed.AUTO,
            "vane": VaneDirection.VERTICAL,
            "connected": True,
            "filter_dirty": True,
            "defrost": False,
            "standby": True,
            "hot_adjust": False,
        },
    )


@pytest.mark.parametrize("on", [True, False])
def test_decode_device_fast_display_skips_filter(on: bool) -> None:
    values = CODEC.decode_device(
        {
            "displayConfigFast": {
                "filter": on,
                "defrost": on,
                "hotAdjust": on,
                "standby": on,
            }
        }
    )
    assert values == {"defrost": on, "hot_adjust": on, "standby": on}


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"power": 0, "operationMode": "heat"}, {"power": False, "mode": HvacMode.HEAT}),
        ({"power": 1, "operationMode": "off"}, {"power": False}),
        ({"power": 1}, {"power": True}),
        ({"operationMode": "cool"}, {"power": True, "mode": HvacMode.COOL}),
        ({"power": "x", "operationMode": "warp"}, {}),
    ],
)
def test_decode_device_power_mode(payload: dict[str, Any], expected: dict[str, Any]) -> None:
    values = CODEC.decode_device(payload)
    assert {k: values[k] for k in ("power", "mode") if k in values} == expected


def test_decode_device_skips_invalid_values() -> None:
    values = CODEC.decode_device(
        {"spHeat": "hot", "roomTemp": True, "fanSpeed": "turbo", "displayConfig": "x"}
    )
    assert values == {}


@pytest.mark.parametrize(
    ("status", "expected"),
    [("connected", {"connected": True}), ("disconnected", {"connected": False}), (None, {})],
)
def test_decode_device_status_v2(status: str | None, expected: dict[str, Any]) -> None:
    payload = {"deviceSerial": "REDACTED_SERIAL_1", "status": status, "lastTimeConnected": "t"}
    assert CODEC.decode_event("device_status_v2", payload) == ("REDACTED_SERIAL_1", expected)


ADAPTER_UPDATE: dict[str, Any] = {
    "id": "adapter-id",
    "deviceSerial": "REDACTED_SERIAL_1",
    "zoneName": "Redacted A",
    "autoModeDisable": True,
    "firmwareVersion": "REDACTED_FIRMWARE",
    "roomTempDisplayOffset": -1,
    "routerSsid": "REDACTED_SSID",
    "routerRssi": -55,
    "minSetpoint": 16,
    "maxSetpoint": 30,
    "password": "dGVzdA==",
    "modeHeat": True,
    "modeDry": False,
}


def test_decode_adapter_update_drops_password() -> None:
    result = CODEC.decode_event("adapter_update", ADAPTER_UPDATE)
    assert result == (
        "REDACTED_SERIAL_1",
        {
            "room_temp_offset": -1.0,
            "wifi_rssi": -55,
            "firmware_version": "REDACTED_FIRMWARE",
            "name": "Redacted A",
        },
    )
    values, overlay = CODEC.decode_adapter(ADAPTER_UPDATE)
    assert overlay == {
        "autoModeDisable": True,
        "modeDry": False,
        "modeHeat": True,
        "minSetpoint": 16,
        "maxSetpoint": 30,
    }
    assert "dGVzdA==" not in repr((result, values, overlay))


def test_decode_device_status_rest_drops_crypto() -> None:
    payload = {"roomTempDisplayOffset": 0, "cryptoSerial": "0123", "cryptoKeySet": "F"}
    values, overlay = CODEC.decode_adapter(payload)
    assert values == {"room_temp_offset": 0.0}
    assert overlay == {}


@pytest.mark.parametrize("event", ["acoil_update", "profile_update", "unknown_event"])
def test_ignored_events(event: str) -> None:
    assert CODEC.decode_event(event, {"deviceSerial": "REDACTED_SERIAL_1"}) is None


def test_event_without_serial() -> None:
    assert CODEC.decode_event("device_update", {"power": 1}) is None


PROFILE: dict[str, Any] = {
    "hasModeDry": True,
    "hasModeHeat": True,
    "hasVaneDir": False,
    "hasModeVent": True,
    "hasFanSpeedAuto": True,
    "numberOfFanSpeeds": 3,
    "maximumSetPoints": {"cool": 30, "heat": 28, "auto": 28},
    "minimumSetPoints": {"cool": 19, "heat": 10, "auto": 19},
    "deviceSerial": "REDACTED_SERIAL_1",
}


def test_decode_profile() -> None:
    caps = CODEC.decode_profile(PROFILE, {"modeDry": False})
    assert caps is not None
    assert caps.hvac_modes == {
        HvacMode.OFF,
        HvacMode.COOL,
        HvacMode.HEAT,
        HvacMode.VENT,
        HvacMode.AUTO,
    }
    assert caps.setpoints.cool.low == 19
    assert CODEC.decode_profile([PROFILE]) == CODEC.decode_profile(PROFILE)
    assert CODEC.decode_profile([]) is None


ZONE: dict[str, Any] = {
    "id": "zone-id",
    "name": "Redacted E",
    "isActive": True,
    "group": {"id": "group-id", "name": "Redacted Site"},
    "adapter": {
        "id": "adapter-id",
        "deviceSerial": "REDACTED_SERIAL_1",
        "roomTemp": 22,
        "spCool": 23,
        "spHeat": 21.5,
        "spAuto": None,
        "humidity": None,
        "power": 1,
        "operationMode": "heat",
        "connected": True,
        "hasMhk2": True,
    },
}


def test_decode_zone() -> None:
    assert CODEC.decode_zone(ZONE) == (
        "REDACTED_SERIAL_1",
        {
            "power": True,
            "mode": HvacMode.HEAT,
            "auto_active": None,
            "sp_heat": 21.5,
            "sp_cool": 23.0,
            "room_temp": 22.0,
            "connected": True,
            "name": "Redacted E",
        },
    )
    assert CODEC.decode_zone({"name": "x"}) is None
    assert CODEC.decode_zone({"adapter": {"deviceSerial": None}}) is None


def test_setpoints_while_off_carry_mode() -> None:
    state = DeviceState("REDACTED_SERIAL_1", power=False, mode=HvacMode.OFF)
    assert CODEC.encode(SetSetpoints(heat=21.0), state) == [
        _send({"operationMode": "off", "spHeat": 21.0})
    ]


def test_setpoints_while_powered_off_send_off() -> None:
    state = DeviceState("REDACTED_SERIAL_1", power=False, mode=HvacMode.AUTO)
    assert CODEC.encode(SetSetpoints(heat=21.0), state) == [
        _send({"operationMode": "off", "spHeat": 21.0})
    ]


def test_batch_mode_then_setpoints_from_off() -> None:
    state = DeviceState("REDACTED_SERIAL_1", power=False, mode=HvacMode.AUTO)
    cmd = Batch((SetMode(HvacMode.HEAT), SetSetpoints(heat=21.0)))
    assert CODEC.encode(cmd, state) == [
        _send({"power": 1, "operationMode": "heat", "spHeat": 21.0})
    ]
