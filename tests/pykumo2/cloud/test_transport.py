"""CloudTransport routing, zone backstop and push patches."""

from collections.abc import Callable, Iterable, Mapping
from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.cloud.codec import CloudCodec
from custom_components.ha_kumo_ws.pykumo2.cloud.transport import CloudTransport
from custom_components.ha_kumo_ws.pykumo2.domain.capabilities import Capabilities
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    Batch,
    RebootAdapter,
    SetMode,
    SetRoomTempOffset,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import HvacMode
from custom_components.ha_kumo_ws.pykumo2.domain.state import DeviceState, StatePatch
from custom_components.ha_kumo_ws.pykumo2.errors import CloudError, CommandNotSupportedError
from custom_components.ha_kumo_ws.pykumo2.transport import LeaseReason, TransportKind

from ..fakes import FakeClock

PROFILE: dict[str, Any] = {
    "hasModeDry": True,
    "hasModeHeat": True,
    "numberOfFanSpeeds": 3,
    "maximumSetPoints": {"cool": 30, "heat": 28, "auto": 28},
    "minimumSetPoints": {"cool": 19, "heat": 10, "auto": 19},
    "deviceSerial": "S1",
}
ZONES = [
    {"name": "Redacted D", "adapter": {"deviceSerial": "S2", "roomTemp": 19}},
    {"name": "Redacted A", "adapter": {"deviceSerial": "S1", "roomTemp": 21.5, "spHeat": 20}},
]


class FakeRest:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any]] = []
        self.closed = False

    async def send_command(self, body: Mapping[str, Any]) -> None:
        self.calls.append(("send", body))

    async def relay_command(self, serial: str, body: Mapping[str, Any]) -> None:
        self.calls.append(("relay", (serial, body)))

    async def get_zones(self, site_id: str) -> list[dict[str, Any]]:
        self.calls.append(("zones", site_id))
        return ZONES

    async def async_close(self) -> None:
        self.closed = True


class FakeSocket:
    def __init__(self) -> None:
        self.listener: Callable[[str, Mapping[str, Any]], None] | None = None
        self.acquired: list[tuple[str, LeaseReason, tuple[str, ...]]] = []
        self.released: list[tuple[str, LeaseReason]] = []
        self.closed = False

    def set_listener(self, cb: Callable[[str, Mapping[str, Any]], None]) -> None:
        self.listener = cb

    async def acquire(self, serial: str, reason: LeaseReason, force: Iterable[str] = ()) -> None:
        self.acquired.append((serial, reason, tuple(force)))

    async def release(self, serial: str, reason: LeaseReason) -> None:
        self.released.append((serial, reason))

    async def async_close(self) -> None:
        self.closed = True

    def push(self, event: str, payload: Mapping[str, Any]) -> None:
        assert self.listener is not None
        self.listener(event, payload)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def rest() -> FakeRest:
    return FakeRest()


@pytest.fixture
def sock() -> FakeSocket:
    return FakeSocket()


@pytest.fixture
def transport(rest: FakeRest, sock: FakeSocket, clock: FakeClock) -> CloudTransport:
    return CloudTransport(rest, sock, CloudCodec(), clock)  # type: ignore[arg-type]


async def test_execute_routes_send_and_relay(transport: CloudTransport, rest: FakeRest) -> None:
    state = DeviceState("S1", power=True, mode=HvacMode.HEAT)
    await transport.async_execute(
        "S1", Batch((SetMode(HvacMode.COOL), SetRoomTempOffset(1.0))), state
    )
    assert rest.calls == [
        ("send", {"deviceSerial": "S1", "commands": {"power": 1, "operationMode": "cool"}}),
        ("relay", ("S1", {"serial": "S1", "adapter": {"status": {"roomTempOffset": 1.0}}})),
    ]
    assert transport.kind is TransportKind.CLOUD


async def test_execute_local_only(transport: CloudTransport, rest: FakeRest) -> None:
    assert not transport.supports(RebootAdapter())
    with pytest.raises(CommandNotSupportedError):
        await transport.async_execute("S1", RebootAdapter(), DeviceState("S1"))
    assert rest.calls == []


async def test_fetch_decodes_zone(
    transport: CloudTransport, rest: FakeRest, clock: FakeClock
) -> None:
    transport.register("S1", "site1")
    transport.register("S2", "site1")
    patch = await transport.async_fetch("S1", frozenset({"status", "sensors"}))
    assert patch.source is TransportKind.CLOUD
    assert patch.at == clock.now()
    assert patch.values["room_temp"] == 21.5
    assert patch.values["sp_heat"] == 20.0
    assert patch.values["name"] == "Redacted A"
    other = await transport.async_fetch("S2", frozenset({"status"}))
    assert other.values["room_temp"] == 19.0
    assert rest.calls == [("zones", "site1")]
    clock.advance(11)
    await transport.async_fetch("S1", frozenset({"status"}))
    assert rest.calls == [("zones", "site1")] * 2


async def test_fetch_errors_and_non_status(transport: CloudTransport, rest: FakeRest) -> None:
    with pytest.raises(CloudError):
        await transport.async_fetch("S1", frozenset({"status"}))
    transport.register("S9", "site1")
    with pytest.raises(CloudError):
        await transport.async_fetch("S9", frozenset({"status"}))
    patch = await transport.async_fetch("S1", frozenset({"profile"}))
    assert patch.values == {}


async def test_listener_patches(transport: CloudTransport, sock: FakeSocket) -> None:
    received: list[tuple[str, StatePatch]] = []
    transport.set_listener(lambda serial, patch: received.append((serial, patch)))
    sock.push("device_update", {"deviceSerial": "S1", "roomTemp": 22, "power": 0})
    sock.push("device_status_v2", {"deviceSerial": "S1", "status": "disconnected"})
    sock.push("adapter_update", {"deviceSerial": "S1", "password": "pw", "modeDry": False})
    sock.push("profile_update", PROFILE)
    sock.push("acoil_update", {"deviceSerial": "S1"})
    serials = {serial for serial, _ in received}
    values = [patch.values for _, patch in received]
    assert serials == {"S1"}
    assert values[0] == {"room_temp": 22.0, "power": False}
    assert values[1] == {"connected": False}
    caps = values[-1]["capabilities"]
    assert isinstance(caps, Capabilities)
    assert caps == CloudCodec().decode_profile(PROFILE, {"modeDry": False})
    assert HvacMode.DRY not in caps.hvac_modes
    assert all("password" not in str(v) for v in values)
    assert len(received) == 3


@pytest.mark.parametrize(
    ("reason", "want_profile", "force"),
    [
        (LeaseReason.FALLBACK, False, ("iuStatus",)),
        (LeaseReason.CLOUD_ONLY, True, ("iuStatus", "profile")),
        (LeaseReason.PROFILE_BOOTSTRAP, False, ("profile",)),
        (LeaseReason.CREDENTIAL_REFRESH, False, ("adapterStatus",)),
    ],
)
async def test_acquire_force_requests(
    transport: CloudTransport,
    sock: FakeSocket,
    reason: LeaseReason,
    want_profile: bool,
    force: tuple[str, ...],
) -> None:
    await transport.async_acquire("S1", reason, want_profile=want_profile)
    await transport.async_release("S1", reason)
    assert sock.acquired == [("S1", reason, force)]
    assert sock.released == [("S1", reason)]


async def test_close(transport: CloudTransport, sock: FakeSocket, rest: FakeRest) -> None:
    await transport.async_close()
    assert sock.closed
    assert rest.closed


def test_overlay_after_profile_republishes_capabilities(
    transport: CloudTransport, sock: FakeSocket
) -> None:
    patches: list[StatePatch] = []
    transport.set_listener(lambda serial, patch: patches.append(patch))
    sock.push("profile_update", PROFILE)
    sock.push("adapter_update", {"deviceSerial": "S1", "modeDry": False})
    assert patches[-1].values["capabilities"] == CloudCodec().decode_profile(
        PROFILE, {"modeDry": False}
    )


async def test_partial_cloud_progress(transport: CloudTransport, rest: FakeRest) -> None:
    from unittest.mock import AsyncMock

    from custom_components.ha_kumo_ws.pykumo2.domain.commands import SetSetpoints

    rest.send_command = AsyncMock(side_effect=CloudError("private response"))
    with pytest.raises(CloudError) as caught:
        await transport.async_execute(
            "S1", Batch((SetRoomTempOffset(1), SetSetpoints(heat=23))), DeviceState("S1")
        )
    assert caught.value.sent_keys == {"room_temp_offset"}
    assert rest.calls[0][0] == "relay"
