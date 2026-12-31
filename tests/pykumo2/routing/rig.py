"""Wires DeviceLinks to fakes."""

import random
from dataclasses import dataclass, field

from custom_components.ha_kumo_ws.pykumo2.domain.commands import CommandValidator
from custom_components.ha_kumo_ws.pykumo2.domain.enums import ConnectionMode
from custom_components.ha_kumo_ws.pykumo2.routing.address import AddressResolver
from custom_components.ha_kumo_ws.pykumo2.routing.health import HealthTracker
from custom_components.ha_kumo_ws.pykumo2.routing.policy import RoutingPolicy
from custom_components.ha_kumo_ws.pykumo2.routing.router import DeviceLink
from custom_components.ha_kumo_ws.pykumo2.routing.session_manager import CloudLeaseManager

from ..fakes import FakeClock
from .fakes import FakeCloud, FakeCreds, FakeLocal, FakeScanner, FakeTimers

PROBE_WAIT = 60 * 1.1 + 1
NODES = frozenset({"status"})
OPEN_RIGS: list["Rig"] = []


@dataclass
class Rig:
    serials: tuple[str, ...] = ("S1",)
    mode: ConnectionMode = ConnectionMode.AUTO
    has_local: bool = True
    clock: FakeClock = field(default_factory=FakeClock)

    def __post_init__(self) -> None:
        self.timers = FakeTimers(self.clock)
        self.local = FakeLocal(*self.serials)
        self.cloud = FakeCloud(self.clock)
        self.creds = FakeCreds(*self.serials)
        self.scanner = FakeScanner()
        self.cidrs = ["10.0.0.0/24"]
        self.leases = CloudLeaseManager(self.cloud, self.clock, sleep=self.timers.sleep)
        self.addresses = AddressResolver(
            self.creds,
            self.local,
            self.scanner,
            self.clock,
            cidrs_provider=lambda: self.cidrs,
        )
        self.policy = RoutingPolicy(self.mode, has_local=self.has_local, has_cloud=True)
        self.links = {s: self._link(s) for s in self.serials}
        OPEN_RIGS.append(self)

    def _link(self, serial: str) -> DeviceLink:
        local = self.has_local
        return DeviceLink(
            serial,
            policy=self.policy,
            health=HealthTracker(self.clock, rng=random.Random(1)),
            local=self.local if local else None,
            cloud=self.cloud,
            creds=self.creds if local else None,
            addresses=self.addresses if local else None,
            leases=self.leases,
            clock=self.clock,
            validator=CommandValidator(),
        )

    @property
    def link(self) -> DeviceLink:
        return self.links[self.serials[0]]

    async def start(self) -> None:
        for link in self.links.values():
            await link.async_start()

    @staticmethod
    async def close_all() -> None:
        while OPEN_RIGS:
            await OPEN_RIGS.pop().close()

    async def close(self) -> None:
        for link in self.links.values():
            await link.async_close()
        await self.leases.async_close()
        await self.addresses.async_close()
