"""Fakes at the pykumo2 boundary and entry fixtures for HA tests."""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import (
    CONF_CONNECTION_MODE,
    CONF_SETUP_METHOD,
    CONF_SITE_IDS,
    DEFAULT_OPTIONS,
    DOMAIN,
)
from custom_components.ha_kumo_ws.coordinator import KumoDeviceCoordinator
from custom_components.ha_kumo_ws.pykumo2.cloud.tokens import TokenInfo
from custom_components.ha_kumo_ws.pykumo2.credentials.models import Secret, UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.credentials.repository import (
    StoredCredentials,
    to_json_dict,
)
from custom_components.ha_kumo_ws.pykumo2.domain.capabilities import Capabilities
from custom_components.ha_kumo_ws.pykumo2.domain.commands import Command, SetRoomTempOffset
from custom_components.ha_kumo_ws.pykumo2.domain.enums import FanSpeed, HvacMode, VaneDirection
from custom_components.ha_kumo_ws.pykumo2.domain.state import DeviceState, StatePatch
from custom_components.ha_kumo_ws.pykumo2.errors import AuthenticationError, LocalError
from custom_components.ha_kumo_ws.pykumo2.transport import Node, TransportKind
from custom_components.ha_kumo_ws.storage import storage_key

from ..pykumo2.cloud.helpers import make_jwt
from ..pykumo2.fakes import FakeClock

SERIAL = "REDACTED_SERIAL_1"
SERIAL2 = "REDACTED_SERIAL_2"
USERNAME = "redacted@example.com"
PASSWORD = "REDACTED_PASSWORD"
PASSWORD_B64 = "dGVzdA=="
CRYPTO = "0123456789ABCDEF01234567"
LOCAL_UNIQUE_ID = "local:abc123"
MAC = "aa:bb:cc:dd:ee:01"

PROFILE_FULL: dict[str, Any] = {
    "hasModeDry": True,
    "hasModeHeat": True,
    "hasModeVent": True,
    "hasFanSpeedAuto": True,
    "hasVaneDir": True,
    "hasVaneSwing": True,
    "numberOfFanSpeeds": 5,
    "minimumSetPoints": {"heat": 10, "cool": 16, "auto": 16},
    "maximumSetPoints": {"heat": 28, "cool": 31, "auto": 31},
}
PROFILE_BASIC: dict[str, Any] = {
    "hasModeHeat": True,
    "numberOfFanSpeeds": 4,
    "minimumSetPoints": {"heat": 12, "cool": 18},
    "maximumSetPoints": {"heat": 26, "cool": 30},
}


def zone(serial: str = SERIAL, name: str = "Redacted C", **adapter: Any) -> dict[str, Any]:
    """A /zones item."""
    base = {
        "deviceSerial": serial,
        "macAddress": MAC,
        "operationMode": "heat",
        "power": 1,
        "spHeat": 21.0,
        "spCool": 24.0,
        "roomTemp": 20.5,
        "fanSpeed": "auto",
        "airDirection": "auto",
        "modelNumber": "MSZ-TEST",
        "rssi": -55,
        "twoFiguresCode": "A0",
        "connected": True,
    }
    return {"id": f"z-{serial}", "name": name, "adapter": {**base, **adapter}}


class FakeRest:
    """CloudRestClient stand-in; authed calls go through the bound TokenManager."""

    def __init__(self) -> None:
        self.sites: list[dict[str, Any]] = [{"id": "site1", "name": "Redacted Site"}]
        self.zones: dict[str, list[dict[str, Any]]] = {"site1": [zone()]}
        self.login_error: Exception | None = None
        self.send_error: Exception | None = None
        self.sent: list[dict[str, Any]] = []
        self.relayed: list[tuple[str, dict[str, Any]]] = []
        self.logins = 0
        self.closed = False
        self.device_details: dict[str, dict[str, Any]] = {}
        self._tokens: Any = None
        self.ledger: Any = None

    def attach(self, ledger: Any) -> "FakeRest":
        self.ledger = ledger
        return self

    def _record(self, category: str) -> None:
        if self.ledger is not None:
            self.ledger.record(category)

    def bind_tokens(self, tokens: Any) -> None:
        self._tokens = tokens

    async def login(self, username: str, password: str) -> TokenInfo:
        self.logins += 1
        self._record("login")
        if self.login_error is not None:
            raise self.login_error
        now = 1_700_000_000.0
        access = make_jwt(id="user-1", exp=now + 1e9)
        return TokenInfo.from_tokens(access, make_jwt(exp=now + 2e9), now)

    async def refresh(self, refresh_token: str) -> TokenInfo:
        raise AuthenticationError("no refresh in tests")

    async def _auth(self, category: str = "get") -> None:
        await self._tokens.async_access_token()
        self._record(category)

    async def get_sites(self) -> list[dict[str, Any]]:
        await self._auth()
        return self.sites

    async def get_zones(self, site_id: str) -> list[dict[str, Any]]:
        await self._auth()
        return self.zones.get(site_id, [])

    async def get_device(self, serial: str) -> dict[str, Any]:
        await self._auth()
        return {
            "deviceSerial": serial,
            "modelNumber": "MSZ-DETAIL",
            **self.device_details.get(serial, {}),
        }

    async def get_device_status(self, serial: str) -> dict[str, Any]:
        await self._auth()
        return {"cryptoSerial": CRYPTO, "routerSsid": "REDACTED_SSID"}

    async def send_command(self, body: Mapping[str, Any]) -> Any:
        await self._auth("command")
        if self.send_error is not None:
            raise self.send_error
        self.sent.append(dict(body))
        return {}

    async def relay_command(self, serial: str, body: Mapping[str, Any]) -> Any:
        await self._auth("relay")
        self.relayed.append((serial, dict(body)))
        return {}

    async def async_close(self) -> None:
        self.closed = True


class FakeSocket:
    """CloudSocketSession stand-in."""

    def __init__(self) -> None:
        self.listener: Callable[[str, Mapping[str, Any]], None] | None = None
        self.acquired: list[tuple[str, str, tuple[str, ...]]] = []
        self.released: list[tuple[str, str]] = []
        self.connected = False
        self.closed = False

    def set_listener(self, cb: Callable[[str, Mapping[str, Any]], None] | None) -> None:
        self.listener = cb

    async def acquire(self, serial: str, reason: Any, force: Any = ()) -> None:
        self.acquired.append((serial, str(reason), tuple(force)))
        self.connected = True

    async def release(self, serial: str, reason: Any) -> None:
        self.released.append((serial, str(reason)))

    async def async_close(self) -> None:
        self.closed = True
        self.connected = False

    async def request_adapter_status(self, serials: Any, *_: Any, **__: Any) -> dict[str, str]:
        return {}

    def push(self, event: str, payload: Mapping[str, Any]) -> None:
        assert self.listener is not None
        self.listener(event, payload)


@dataclass
class FakeLocal:
    """LocalTransport stand-in with gates for ordering tests."""

    status: dict[str, dict[str, Any]] = field(default_factory=dict)
    profile: dict[str, Capabilities] = field(default_factory=dict)
    units: dict[str, UnitCredentials] = field(default_factory=dict)
    executed: list[tuple[str, Command]] = field(default_factory=list)
    fetches: list[frozenset[Node]] = field(default_factory=list)
    exec_errors: list[LocalError | None] = field(default_factory=list)
    exec_gate: asyncio.Event | None = None
    exec_started: asyncio.Event = field(default_factory=asyncio.Event)
    fetch_gate: asyncio.Event | None = None
    fetch_started: asyncio.Event = field(default_factory=asyncio.Event)
    local_offset: bool = False
    closed: bool = False
    clock: FakeClock | None = None
    kind: TransportKind = TransportKind.LOCAL
    # CN105 bus: replies per info code, reads in order, and overlap with polls/commands.
    cn105_replies: dict[int, bytes | None] = field(default_factory=dict)
    cn105_reads: list[int] = field(default_factory=list)
    cn105_gate: asyncio.Event | None = None
    cn105_started: asyncio.Event = field(default_factory=asyncio.Event)
    overlaps: int = 0
    _active: set[str] = field(default_factory=set)

    def _enter(self, kind: str) -> None:
        others = self._active - {kind}
        if (kind == "cn105" and others) or (kind != "cn105" and "cn105" in others):
            self.overlaps += 1
        self._active.add(kind)

    def cn105_bus(self, serial: str) -> "FakeLocal":
        return self

    async def read_info(self, code: int, timeout: float = 20.0) -> bytes | None:  # noqa: ASYNC109
        self._enter("cn105")
        try:
            self.cn105_reads.append(code)
            self.cn105_started.set()
            if self.cn105_gate is not None:
                await self.cn105_gate.wait()
            return self.cn105_replies.get(code)
        finally:
            self._active.discard("cn105")

    def supports(self, command: Command) -> bool:
        return self.local_offset or not isinstance(command, SetRoomTempOffset)

    def add_unit(self, serial: str, creds: UnitCredentials) -> None:
        self.units[serial] = creds

    def remove_unit(self, serial: str) -> None:
        self.units.pop(serial, None)

    def update_credentials(self, serial: str, creds: UnitCredentials) -> None:
        self.units[serial] = creds

    def update_address(self, serial: str, address: str) -> None:
        pass

    def has_unit(self, serial: str) -> bool:
        return serial in self.units

    async def async_fetch(self, serial: str, nodes: frozenset[Node]) -> StatePatch:
        self.fetches.append(nodes)
        values = dict(self.status.get(serial, {}))
        self._enter("fetch")
        try:
            self.fetch_started.set()
            if self.fetch_gate is not None:
                await self.fetch_gate.wait()
        finally:
            self._active.discard("fetch")
        if "profile" in nodes and serial in self.profile:
            values["capabilities"] = self.profile[serial]
        at = self.clock.now() if self.clock is not None else 0.0
        return StatePatch(source=TransportKind.LOCAL, values=values, at=at)

    async def async_execute(self, serial: str, command: Command, state: DeviceState) -> None:
        self.executed.append((serial, command))
        self._enter("exec")
        try:
            self.exec_started.set()
            if self.exec_gate is not None:
                gate, self.exec_gate = self.exec_gate, None
                await gate.wait()
        finally:
            self._active.discard("exec")
        if self.exec_errors and (error := self.exec_errors.pop(0)) is not None:
            raise error

    async def async_probe(self, serial: str) -> bool:
        return True

    async def async_close(self) -> None:
        self.closed = True


@dataclass
class Fakes:
    rest: FakeRest
    socket: FakeSocket
    local: FakeLocal
    clock: FakeClock
    local_built: list[Any] = field(default_factory=list)
    repos_built: list[Any] = field(default_factory=list)


@pytest.fixture
def fakes() -> Iterator[Fakes]:
    """Patch the hub's pykumo2 constructors with fakes."""
    clock = FakeClock()
    result = Fakes(FakeRest(), FakeSocket(), FakeLocal(clock=clock), clock)

    def local_factory(codec: Any, **_: Any) -> FakeLocal:
        result.local.local_offset = codec._local_room_temp_offset
        result.local_built.append(codec)
        return result.local

    from custom_components.ha_kumo_ws import hub

    real_repo = hub.HaCredentialRepository

    def repo_factory(*args: Any) -> Any:
        result.repos_built.append(args)
        return real_repo(*args)

    with (
        patch.object(hub, "CloudRestClient", lambda _c, ledger, _k: result.rest.attach(ledger)),
        patch.object(hub, "CloudSocketSession", lambda *a, **k: result.socket),
        patch.object(hub, "LocalTransport", local_factory),
        patch.object(hub, "HaCredentialRepository", repo_factory),
        patch.object(hub, "SystemClock", lambda: clock),
        patch.object(hub, "async_default_cidrs", _no_cidrs),
    ):
        yield result


async def _no_cidrs(hass: HomeAssistant) -> list[str]:
    return ["192.0.2.0/24"]


def unit(
    serial: str = SERIAL, label: str = "Redacted A", address: str = "192.0.2.10"
) -> UnitCredentials:
    return UnitCredentials(
        serial=serial,
        password_b64=Secret(PASSWORD_B64),
        crypto_serial_hex=Secret(CRYPTO),
        label=label,
        mac=MAC,
        address=address,
        source="import",
        verified_at=1.0,
    )


def seed_store(
    hass_storage: dict[str, Any], unique_id: str, *units: UnitCredentials, meta: Any = None
) -> str:
    key = storage_key(unique_id)
    data = StoredCredentials(units={u.serial: u for u in units}, meta=meta or {})
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": to_json_dict(data)}
    return key


def cloud_ws_entry(**options: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=USERNAME,
        title="Mitsubishi Comfort",
        data={
            CONF_SETUP_METHOD: "cloud_ws",
            CONF_USERNAME: USERNAME,
            CONF_PASSWORD: PASSWORD,
            CONF_SITE_IDS: ["site1"],
        },
        options={**DEFAULT_OPTIONS, CONF_CONNECTION_MODE: "cloud_only", **options},
    )


def local_entry(**options: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=LOCAL_UNIQUE_ID,
        title="Kumo local",
        data={CONF_SETUP_METHOD: "local_backup"},
        options={**DEFAULT_OPTIONS, CONF_CONNECTION_MODE: "local_only", **options},
    )


def cloud_fetch_entry(**options: Any) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=USERNAME,
        title="Kumo fetch",
        data={
            CONF_SETUP_METHOD: "cloud_fetch",
            CONF_USERNAME: USERNAME,
            CONF_PASSWORD: PASSWORD,
            CONF_SITE_IDS: ["site1"],
        },
        options={**DEFAULT_OPTIONS, CONF_CONNECTION_MODE: "auto", **options},
    )


async def setup_entry(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


def heat_status(**values: Any) -> dict[str, Any]:
    """Local status for a unit heating at 21 C."""
    return {
        "power": True,
        "mode": HvacMode.HEAT,
        "sp_heat": 21.0,
        "sp_cool": 24.0,
        "room_temp": 20.0,
        "fan_speed": FanSpeed.AUTO,
        "vane": VaneDirection.AUTO,
        **values,
    }


async def setup_local(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    profile: Mapping[str, Any] = PROFILE_FULL,
    **options: Any,
) -> KumoDeviceCoordinator:
    """Load a local_backup entry with one heating unit named Redacted A."""
    seed_store(hass_storage, LOCAL_UNIQUE_ID, unit(), meta={SERIAL: {"name": "Redacted A"}})
    fakes.local.status[SERIAL] = heat_status()
    fakes.local.profile[SERIAL] = Capabilities.from_profile(profile)
    entry = local_entry(**options)
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data.coordinators[SERIAL]
    assert coordinator.capabilities == fakes.local.profile[SERIAL]
    return coordinator


def climate_entity(hass: HomeAssistant, entity_id: str = "climate.redacted_a") -> Any:
    """The live ClimateEntity object."""
    return hass.data["climate"].get_entity(entity_id)


@pytest.fixture(autouse=True)
async def unload_entries(hass: HomeAssistant) -> AsyncIterator[None]:
    """Unload loaded entries so the harness can check for lingering timers."""
    yield
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.state is ConfigEntryState.LOADED:
            assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()


@pytest.fixture
def entity_registry_enabled_by_default() -> Iterator[None]:
    """Create entities that are disabled by default as enabled."""
    with patch(
        "homeassistant.helpers.entity.Entity.entity_registry_enabled_default",
        new=True,
    ):
        yield
