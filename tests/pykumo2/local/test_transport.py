"""LocalTransport fetch, execute, and probe with a fake unit client."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.credentials.models import UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.domain.capabilities import Capabilities
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    SetFanSpeed,
    SetMode,
    SetRoomTempOffset,
    SetSetpoints,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import FanSpeed, HvacMode
from custom_components.ha_kumo_ws.pykumo2.domain.state import DeviceState
from custom_components.ha_kumo_ws.pykumo2.errors import (
    CredentialsMissingError,
    LocalConnectionError,
    LocalTimeoutError,
)
from custom_components.ha_kumo_ws.pykumo2.local.codec import LocalCodec
from custom_components.ha_kumo_ws.pykumo2.local.transport import LocalTransport
from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind
from tests.pykumo2.fakes import FakeClock

PASSWORD = "REDACTED_ADAPTER_PASSWORD"
SERIAL = "REDACTED_SERIAL_1"
CODEC = LocalCodec()
STATE = DeviceState(SERIAL, power=True, mode=HvacMode.COOL)

STATUS = {
    "r": {
        "indoorUnit": {
            "status": {
                "mode": "heat",
                "roomTemp": 21.5,
                "spHeat": 20,
                "fanSpeed": "quiet",
                "filterDirty": True,
            }
        }
    }
}
SENSOR_0 = {
    "uuid": "ble-0",
    "temperature": 21.0,
    "humidity": 40,
    "battery": 80,
    "rssi": -60,
    "txPower": 4,
}
SENSOR_1 = {"uuid": "ble-1", "temperature": 19.5, "humidity": 35, "battery": 70, "rssi": -70}
SENSORS = {
    "0": {"r": {"sensors": {"0": SENSOR_0}}},
    "1": {"r": {"sensors": {"1": SENSOR_1}}},
    "2": {"r": {"sensors": {"2": {}}}},
}
ADAPTER = {
    "r": {
        "adapter": {
            "status": {
                "password": PASSWORD,
                "runState": "normal",
                "roomTempOffset": 1,
                "autoModePrevention": True,
                "userHasModeHeat": True,
                "localNetwork": {"stationMode": {"RSSI": -48}},
            },
            "info": {"firmwareVersion": "1.2.3"},
        }
    }
}
PROFILE = {
    "r": {
        "indoorUnit": {
            "profile": {
                "numberOfFanSpeeds": 4,
                "hasModeHeat": True,
                "hasModeDry": True,
                "hasModeAuto": True,
            }
        }
    }
}
MHK2 = {"r": {"mhk2": {"status": {"indoorHumid": 41}}}}


class FakeClient:
    """Stand-in for LocalUnitClient. Records bodies and scripted replies."""

    def __init__(self, address: str, creds: UnitCredentials) -> None:
        self.address = address
        self.creds = creds
        self.bodies: list[bytes] = []
        self.reads: list[tuple[tuple[str, ...], tuple[str, ...]]] = []
        self.cycles = 0
        self.depth = 0
        self.max_depth = 0
        self.closed = False
        self.handler: Callable[[bytes], Any] = lambda _body: {"r": {}}

    def set_address(self, address: str) -> None:
        self.address = address

    def set_credentials(self, creds: UnitCredentials) -> None:
        self.creds = creds

    @asynccontextmanager
    async def cycle(self) -> AsyncIterator[None]:
        self.cycles += 1
        self.depth += 1
        self.max_depth = max(self.max_depth, self.depth)
        try:
            yield
        finally:
            self.depth -= 1

    async def request(self, body: bytes) -> dict[str, Any]:
        self.bodies.append(body)
        result = self.handler(body)
        if isinstance(result, Exception):
            raise result
        return result

    async def retrieve(self, path: Sequence[str], needed: Sequence[str]) -> dict[str, Any]:
        import json

        self.reads.append((tuple(path), tuple(needed)))
        leaf: Any = {}
        for key in reversed(path):
            leaf = {key: leaf}
        return await self.request(json.dumps({"c": leaf}, separators=(",", ":")).encode())

    async def send(self, body: bytes) -> dict[str, Any]:
        return await self.request(body)

    async def aclose(self) -> None:
        self.closed = True


def _unit(serial: str = SERIAL, address: str = "10.0.0.5") -> UnitCredentials:
    return UnitCredentials(serial, "dGVzdA==", "0123456789ABCDEF01234567", address=address)


def _transport(clock: FakeClock | None = None) -> tuple[LocalTransport, list[FakeClient]]:
    made: list[FakeClient] = []

    def factory(address: str, creds: UnitCredentials) -> FakeClient:
        client = FakeClient(address, creds)
        made.append(client)
        return client

    transport = LocalTransport(CODEC, client_factory=factory, clock=clock or FakeClock())
    return transport, made


def _reply(body: bytes) -> dict[str, Any]:
    if body == CODEC.query("status"):
        return STATUS
    for index in range(4):
        if body == CODEC.query("sensors", index):
            if index == 3:
                raise AssertionError("sensor index 3 must not be queried")
            return SENSORS[str(index)]
    if body == CODEC.query("adapter"):
        return ADAPTER
    if body == CODEC.query("profile"):
        return PROFILE
    if body == CODEC.query("mhk2"):
        return MHK2
    raise AssertionError(body)


def _contains(obj: object, needle: str) -> bool:
    if isinstance(obj, str):
        return needle in obj
    if isinstance(obj, dict):
        return any(_contains(key, needle) or _contains(value, needle) for key, value in obj.items())
    if isinstance(obj, tuple | list):
        return any(_contains(item, needle) for item in obj)
    if hasattr(obj, "__dict__"):
        return _contains(vars(obj), needle)
    return needle in repr(obj)


async def test_fetch_builds_patch_and_stops_sensors_at_missing_uuid() -> None:
    clock = FakeClock()
    transport, made = _transport(clock)
    transport.add_unit(SERIAL, _unit())
    made[0].handler = _reply
    patch = await transport.async_fetch(
        SERIAL, frozenset({"status", "sensors", "adapter", "profile", "mhk2", "cn105"})
    )
    _values, overlay = CODEC.decode_adapter(ADAPTER)
    expected: dict[str, Any] = {}
    expected.update(CODEC.decode_status(STATUS))
    expected.update(CODEC.decode_sensors({"r": {"sensors": {"0": SENSOR_0, "1": SENSOR_1}}}))
    expected.update(_values)
    expected["capabilities"] = CODEC.decode_profile(PROFILE, overlay)
    expected.update(CODEC.decode_mhk2(MHK2))
    assert patch.source is TransportKind.LOCAL
    assert patch.at == clock.now()
    assert patch.values == expected
    assert patch.values["capabilities"] == Capabilities.from_profile(
        PROFILE["r"]["indoorUnit"]["profile"], overlay
    )
    assert not _contains(patch.values, PASSWORD)
    assert [body for body in made[0].bodies if b'"sensors"' in body] == [
        CODEC.query("sensors", 0),
        CODEC.query("sensors", 1),
        CODEC.query("sensors", 2),
    ]
    assert made[0].cycles == 1
    assert all(b"cn105" not in body and b"rawITPFrame" not in body for body in made[0].bodies)


async def test_fetch_status_only_ignores_cn105() -> None:
    transport, made = _transport()
    transport.add_unit(SERIAL, _unit())
    made[0].handler = _reply
    patch = await transport.async_fetch(SERIAL, frozenset({"status", "cn105"}))
    assert made[0].bodies == [CODEC.query("status")]
    assert patch.values["mode"] is HvacMode.HEAT
    assert "capabilities" not in patch.values


async def test_status_failure_raises_and_other_node_failure_is_skipped() -> None:
    transport, made = _transport()
    transport.add_unit(SERIAL, _unit())

    def fail_status(body: bytes) -> Any:
        if body == CODEC.query("status"):
            raise LocalTimeoutError("timeout")
        return _reply(body)

    made[0].handler = fail_status
    with pytest.raises(LocalTimeoutError):
        await transport.async_fetch(SERIAL, frozenset({"status", "sensors"}))
    assert CODEC.query("sensors", 0) not in made[0].bodies

    def fail_adapter(body: bytes) -> Any:
        if body == CODEC.query("adapter"):
            raise LocalConnectionError("connect_failed")
        return _reply(body)

    made[0].bodies.clear()
    made[0].handler = fail_adapter
    patch = await transport.async_fetch(SERIAL, frozenset({"status", "adapter", "profile"}))
    assert patch.values["mode"] is HvacMode.HEAT
    assert "wifi_rssi" not in patch.values
    assert "capabilities" in patch.values


async def test_execute_sends_codec_bodies_in_order_on_one_cycle() -> None:
    transport, made = _transport()
    transport.add_unit(SERIAL, _unit())
    command = SetSetpoints(heat=20.0, cool=25.5)
    expected = CODEC.encode(command, STATE, Capabilities.default())
    await transport.async_execute(SERIAL, command, STATE)
    assert made[0].bodies == expected
    assert made[0].cycles == 1
    assert made[0].max_depth == 1


async def test_execute_uses_cached_profile_for_four_speed_low() -> None:
    transport, made = _transport()
    transport.add_unit(SERIAL, _unit())
    made[0].handler = _reply
    await transport.async_fetch(SERIAL, frozenset({"profile"}))
    made[0].bodies.clear()
    made[0].cycles = 0
    made[0].handler = lambda _body: {"r": {}}
    await transport.async_execute(SERIAL, SetFanSpeed(FanSpeed.LOW), STATE)
    assert made[0].bodies == [b'{"c":{"indoorUnit":{"status":{"fanSpeed":"Low"}}}}']
    assert made[0].cycles == 1


async def test_probe_and_unit_registry() -> None:
    transport, made = _transport()
    creds = _unit()
    assert transport.has_unit(SERIAL) is False
    with pytest.raises(CredentialsMissingError):
        await transport.async_probe(SERIAL)
    transport.add_unit(SERIAL, creds)
    assert transport.has_unit(SERIAL) is True
    assert made[0].address == "10.0.0.5"
    made[0].handler = _reply
    assert await transport.async_probe(SERIAL) is True
    assert made[0].cycles == 0

    def fail(_body: bytes) -> Any:
        raise LocalTimeoutError("timeout")

    made[0].handler = fail
    with pytest.raises(LocalTimeoutError):
        await transport.async_probe(SERIAL)
    transport.update_address(SERIAL, "10.0.0.9")
    assert made[0].address == "10.0.0.9"
    replacement = _unit(address="10.0.0.9")
    transport.update_credentials(SERIAL, replacement)
    assert made[0].creds == replacement
    assert transport.supports(SetMode(HvacMode.HEAT)) is True
    assert transport.supports(SetRoomTempOffset(1.0)) is False
    transport.remove_unit(SERIAL)
    assert transport.has_unit(SERIAL) is False
    transport.add_unit(SERIAL, creds)
    await transport.async_close()
    assert made[-1].closed is True
    assert transport.has_unit(SERIAL) is False


async def test_polling_uses_reference_attribute_fallback_lists() -> None:
    transport, made = _transport()
    transport.add_unit(SERIAL, _unit())
    made[0].handler = _reply
    await transport.async_fetch(
        SERIAL, frozenset({"status", "profile", "adapter", "sensors", "mhk2"})
    )
    reads = dict(made[0].reads)
    assert reads[("indoorUnit", "status")] == (
        "mode",
        "standby",
        "spHeat",
        "spCool",
        "roomTemp",
        "fanSpeed",
        "vaneDir",
        "filterDirty",
        "defrost",
        "tempSource",
        "activeThermistor",
    )
    assert reads[("indoorUnit", "profile")] == (
        "numberOfFanSpeeds",
        "hasFanSpeedAuto",
        "hasVaneSwing",
        "hasModeDry",
        "hasModeHeat",
        "hasModeVent",
        "hasModeAuto",
        "hasVaneDir",
        "maximumSetPoints",
        "minimumSetPoints",
    )
    assert reads[("adapter", "status")] == (
        "autoModePrevention",
        "userHasModeDry",
        "userHasModeHeat",
        "localNetwork",
        "runState",
    )
    assert reads[("sensors", "0")] == (
        "uuid",
        "humidity",
        "temperature",
        "battery",
        "rssi",
        "txPower",
    )
    assert ("mhk2", "status") not in reads


async def test_adapter_overlay_refreshes_cached_profile_capabilities() -> None:
    from copy import deepcopy

    transport, made = _transport()
    transport.add_unit(SERIAL, _unit())
    made[0].handler = _reply
    initial = await transport.async_fetch(SERIAL, frozenset({"profile", "adapter"}))
    changed = deepcopy(ADAPTER)
    changed["r"]["adapter"]["status"]["autoModePrevention"] = False
    changed["r"]["adapter"]["status"]["userHasModeHeat"] = False
    made[0].handler = lambda _body: changed
    patch = await transport.async_fetch(SERIAL, frozenset({"adapter"}))
    expected = CODEC.decode_profile(PROFILE, CODEC.decode_adapter(changed)[1])
    assert patch.values["capabilities"] == expected
    assert expected != initial.values["capabilities"]
    assert transport._capabilities[SERIAL] == expected
    same = await transport.async_fetch(SERIAL, frozenset({"adapter"}))
    assert "capabilities" not in same.values
    transport.remove_unit(SERIAL)
    assert SERIAL not in transport._profiles


async def test_polling_runs_real_retrieve_retries_merge_and_throttled_reboot() -> None:
    import json

    from custom_components.ha_kumo_ws.pykumo2.errors import LocalAuthError, LocalBusyError
    from custom_components.ha_kumo_ws.pykumo2.local.client import LocalUnitClient

    naps: list[float] = []
    bodies: list[bytes] = []
    busy = False
    rebooted = False

    async def nap(seconds: float) -> None:
        naps.append(seconds)

    class ScriptedClient(LocalUnitClient):
        async def _exchange(self, body: bytes) -> dict[str, Any]:
            nonlocal rebooted
            bodies.append(body)
            payload = json.loads(body)["c"]
            if "adapter" in payload:
                rebooted = True
                return {"r": {"adapter": {"status": {"runState": "reboot"}}}}
            if busy and not rebooted:
                raise LocalBusyError("serializer_error")
            status = payload["indoorUnit"]["status"]
            if not status:
                raise LocalAuthError("device_authentication_error")
            attribute = next(iter(status))
            values = {"mode": "heat", "roomTemp": 21.5}
            return {
                "r": {
                    "indoorUnit": {
                        "status": {attribute: values[attribute]} if attribute in values else {}
                    }
                }
            }

    clock = FakeClock()
    transport = LocalTransport(
        CODEC,
        client_factory=lambda address, creds: ScriptedClient(
            address, creds, clock=clock, sleep=nap
        ),
        clock=clock,
    )
    transport.add_unit(SERIAL, _unit())
    patch = await transport.async_fetch(SERIAL, frozenset({"status"}))
    assert patch.values["mode"] is HvacMode.HEAT
    assert patch.values["room_temp"] == 21.5
    assert naps == [0.5, 1.0] * 3
    busy = True
    await transport.async_fetch(SERIAL, frozenset({"status"}))
    reboot = b'{"c":{"adapter":{"status":{"runState":"reboot"}}}}'
    assert bodies.count(reboot) == 1
    assert 5.0 in naps
    rebooted = False
    with pytest.raises(LocalBusyError):
        await transport.async_fetch(SERIAL, frozenset({"status"}))
    assert bodies.count(reboot) == 1


async def test_partial_write_reports_sent_keys() -> None:
    transport, clients = _transport()
    transport.add_unit(SERIAL, _unit())
    clients[0].handler = lambda body: (
        LocalConnectionError("failed") if len(clients[0].bodies) == 2 else {"r": {}}
    )
    with pytest.raises(LocalConnectionError) as exc:
        await transport.async_execute(SERIAL, SetSetpoints(heat=21, cool=25), STATE)
    assert getattr(exc.value, "sent_count", None) == 1
    assert getattr(exc.value, "sent_keys", None) == {"sp_heat"}


async def test_encoding_uses_command_capability_snapshot() -> None:
    import dataclasses

    transport, clients = _transport()
    transport.add_unit(SERIAL, _unit())
    snapshot = CODEC.decode_profile(PROFILE)
    transport._capabilities[SERIAL] = Capabilities.default()
    state = dataclasses.replace(STATE, command_capabilities=snapshot)
    await transport.async_execute(SERIAL, SetFanSpeed(FanSpeed.LOW), state)
    assert clients[0].bodies == CODEC.encode(SetFanSpeed(FanSpeed.LOW), state, snapshot)


def test_cn105_bus_shares_client_and_follows_unit() -> None:
    transport, made = _transport()
    with pytest.raises(CredentialsMissingError):
        transport.cn105_bus(SERIAL)
    transport.add_unit(SERIAL, _unit())
    bus = transport.cn105_bus(SERIAL)
    assert transport.cn105_bus(SERIAL) is bus
    assert bus._client is made[0]
    transport.add_unit(SERIAL, _unit(address="10.0.0.6"))
    assert transport.cn105_bus(SERIAL)._client is made[1]
    transport.remove_unit(SERIAL)
    with pytest.raises(CredentialsMissingError):
        transport.cn105_bus(SERIAL)
