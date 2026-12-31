"""Fakes for the routing ports."""

import asyncio
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    Command,
    InjectRoomTemp,
    RebootAdapter,
    SetRoomTempOffset,
    SetTempSource,
)
from custom_components.ha_kumo_ws.pykumo2.domain.state import DeviceState, StatePatch
from custom_components.ha_kumo_ws.pykumo2.errors import KumoError, LocalError, LocalTimeoutError
from custom_components.ha_kumo_ws.pykumo2.transport import LeaseReason, Node, TransportKind

from ..fakes import FakeClock


class FakeLocal:
    """Local transport; a unit fails with fail[serial], or times out off its good_ip."""

    kind = TransportKind.LOCAL

    def __init__(self, *serials: str) -> None:
        self.units = set(serials)
        self.calls: list[tuple[Any, ...]] = []
        self.fail: dict[str, LocalError] = {}
        self.exec_fail: dict[str, LocalError] = {}
        self.addresses: dict[str, str] = {}
        self.good_ip: dict[str, str] = {}
        self.unsupported: tuple[type, ...] = (SetRoomTempOffset,)
        self.exec_gate: asyncio.Event | None = None

    def _error(self, serial: str) -> LocalError | None:
        if serial in self.fail:
            return self.fail[serial]
        good = self.good_ip.get(serial)
        if good is not None and self.addresses.get(serial) != good:
            return LocalTimeoutError(serial)
        return None

    def supports(self, command: Command) -> bool:
        return not isinstance(command, self.unsupported)

    async def async_fetch(self, serial: str, nodes: frozenset[Node]) -> StatePatch:
        self.calls.append(("fetch", serial))
        if (err := self._error(serial)) is not None:
            raise err
        return StatePatch(source=TransportKind.LOCAL, values={"room_temp": 21.0}, at=0.0)

    async def async_execute(self, serial: str, command: Command, state: DeviceState) -> None:
        self.calls.append(("execute", serial, command))
        if self.exec_gate is not None:
            await self.exec_gate.wait()
        if serial in self.exec_fail:
            raise self.exec_fail[serial]

    async def async_close(self) -> None:
        pass

    async def async_probe(self, serial: str) -> bool:
        self.calls.append(("probe", serial))
        if (err := self._error(serial)) is not None:
            raise err
        return True

    def update_address(self, serial: str, address: str) -> None:
        self.addresses[serial] = address

    def has_unit(self, serial: str) -> bool:
        return serial in self.units

    def count(self, op: str) -> int:
        return sum(1 for call in self.calls if call[0] == op)


class FakeCloud:
    """Cloud port recording every I/O call (supports() is pure and not recorded)."""

    kind = TransportKind.CLOUD

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.calls: list[tuple[Any, ...]] = []
        self.unsupported: tuple[type, ...] = (SetTempSource, InjectRoomTemp, RebootAdapter)
        self.fetch_error: KumoError | None = None
        self.acquire_error: KumoError | None = None
        self.acquire_gate: asyncio.Event | None = None
        self.profile_requests: list[str] = []

    def supports(self, command: Command) -> bool:
        return not isinstance(command, self.unsupported)

    async def async_fetch(self, serial: str, nodes: frozenset[Node]) -> StatePatch:
        self.calls.append(("fetch", serial))
        if self.fetch_error is not None:
            raise self.fetch_error
        return StatePatch(source=TransportKind.CLOUD, values={"room_temp": 22.0}, at=0.0)

    async def async_execute(self, serial: str, command: Command, state: DeviceState) -> None:
        self.calls.append(("execute", serial, command))

    async def async_acquire(
        self, serial: str, reason: LeaseReason, *, want_profile: bool = False
    ) -> None:
        self.calls.append(("acquire", serial, reason))
        if want_profile:
            self.profile_requests.append(serial)
        if self.acquire_gate is not None:
            await self.acquire_gate.wait()
        if self.acquire_error is not None:
            raise self.acquire_error

    async def async_request_profile(self, serial: str) -> None:
        self.profile_requests.append(serial)
        if self.acquire_error is not None:
            raise self.acquire_error

    async def async_release(self, serial: str, reason: LeaseReason) -> None:
        self.calls.append(("release", serial, reason))

    def count(self, op: str) -> int:
        return sum(1 for call in self.calls if call[0] == op)


@dataclass
class FakeUnit:
    address: str = "10.0.0.1"
    address_pinned: bool = False


@dataclass
class FakeRefresh:
    refreshed: list[str] = field(default_factory=list)
    error: str | None = None


class FakeCreds:
    """Credential port; on_refresh lets a test fix the unit during a refresh."""

    def __init__(self, *serials: str) -> None:
        self.units = {s: FakeUnit() for s in serials}
        self.refresh_calls: list[tuple[list[str], str]] = []
        self.set_calls: list[tuple[str, str, bool]] = []
        self.refresh_result = FakeRefresh()
        self.on_refresh: Any = None

    def get(self, serial: str) -> FakeUnit | None:
        return self.units.get(serial)

    async def async_request_refresh(
        self, serials: Sequence[str], *, reason: str, force: bool = False
    ) -> FakeRefresh:
        self.refresh_calls.append((list(serials), reason))
        if self.on_refresh is not None:
            self.on_refresh()
        return self.refresh_result

    async def async_set_address(self, serial: str, address: str, *, pinned: bool = False) -> None:
        self.set_calls.append((serial, address, pinned))
        unit = self.units.setdefault(serial, FakeUnit())
        if unit.address_pinned and not pinned:
            return
        unit.address = address
        unit.address_pinned = pinned


class FakeScanner:
    """Scanner over a fixed serial -> ip map; gate lets callers overlap."""

    def __init__(self, found: dict[str, str] | None = None) -> None:
        self.found = dict(found or {})
        self.scan_calls: list[list[str]] = []
        self.match_calls: list[tuple[list[str], list[str]]] = []
        self.gate: asyncio.Event | None = None

    async def scan(self, cidrs: Sequence[str]) -> list[str]:
        self.scan_calls.append(list(cidrs))
        if self.gate is not None:
            await self.gate.wait()
        return sorted(self.found.values())

    async def match(self, ips: Sequence[str], serials: Sequence[str]) -> dict[str, str]:
        self.match_calls.append((list(ips), list(serials)))
        return {s: self.found[s] for s in serials if s in self.found}


class FakeTimers:
    """sleep() bound to a FakeClock; advance() wakes due sleepers."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self._waiters: list[tuple[float, asyncio.Future[None]]] = []

    async def sleep(self, delay: float) -> None:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._waiters.append((self.clock.monotonic() + delay, fut))
        await fut

    async def advance(self, seconds: float) -> None:
        await settle()
        self.clock.advance(seconds)
        now = self.clock.monotonic()
        for due, fut in list(self._waiters):
            if due <= now and not fut.done():
                fut.set_result(None)
        self._waiters = [(d, f) for d, f in self._waiters if not f.done()]
        await settle()


async def settle() -> None:
    """Let pending callbacks and tasks run."""
    for _ in range(20):
        await asyncio.sleep(0)
