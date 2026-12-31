"""CloudSocketSession leases, subscriptions, idle disconnect and reconnect."""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.cloud.budget import CloudCallLedger
from custom_components.ha_kumo_ws.pykumo2.cloud.socket import CloudSocketSession
from custom_components.ha_kumo_ws.pykumo2.credentials.models import Secret
from custom_components.ha_kumo_ws.pykumo2.errors import AuthenticationError, CloudError
from custom_components.ha_kumo_ws.pykumo2.transport import LeaseReason

from ..fakes import FakeClock

FALLBACK = LeaseReason.FALLBACK
CLOUD_ONLY = LeaseReason.CLOUD_ONLY


class FakeTokens:
    """Token source whose token changes on every invalidation."""

    def __init__(self) -> None:
        self.version = 1
        self.invalidated: list[str] = []
        self.error: Exception | None = None

    @property
    def user_id(self) -> str | None:
        return "user-1"

    async def async_access_token(self) -> str:
        if self.error is not None:
            raise self.error
        return f"tok{self.version}"

    async def async_invalidate(self, access_token: str) -> None:
        self.invalidated.append(access_token)
        if access_token == f"tok{self.version}":
            self.version += 1


class FakeSio:
    """Stand-in for socketio.AsyncClient."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.handlers: dict[str, Callable[..., Awaitable[None]]] = {}
        self.emits: list[tuple[str, Any]] = []
        self.connected = False
        self.shutdowns = 0
        self.fail_connect = False
        self.headers: dict[str, str] = {}
        self.auth: dict[str, str] = {}
        self.responder: Callable[[FakeSio, str, Any], Awaitable[None]] | None = None
        self.gate: asyncio.Event | None = None

    def on(self, event: str, handler: Callable[..., Awaitable[None]]) -> None:
        self.handlers[event] = handler

    async def connect(self, url: str, *, headers: Any, auth: Any, **kwargs: Any) -> None:
        self.url, self.headers_fn, self.auth_fn = url, headers, auth
        await self._attempt()

    async def _attempt(self) -> None:
        self.headers = await self.headers_fn()
        self.auth = await self.auth_fn()
        if self.gate is not None:
            await self.gate.wait()
        if self.fail_connect:
            await self.handlers["connect_error"]({"message": "jwt expired"})
            raise ConnectionError("rejected")
        self.connected = True
        await self.handlers["connect"]()

    async def emit(self, event: str, data: Any = None) -> None:
        self.emits.append((event, data))
        if self.responder is not None:
            await self.responder(self, event, data)

    async def disconnect(self) -> None:
        if self.connected:
            self.connected = False
            await self.handlers["disconnect"]("client disconnect")

    async def shutdown(self) -> None:
        self.shutdowns += 1
        await self.disconnect()

    async def drop(self) -> None:
        """Server drops the connection."""
        self.connected = False
        await self.handlers["disconnect"]("transport close")

    async def kick(self) -> None:
        """Server namespace DISCONNECT: python-socketio does not reconnect."""
        self.connected = False
        await self.handlers["disconnect"]("server disconnect")

    async def reconnect(self) -> None:
        """Built-in reconnection: callables are evaluated again."""
        await self._attempt()

    async def push(self, event: str, payload: Mapping[str, Any]) -> None:
        await self.handlers[event](payload)


class FakeFactory:
    def __init__(self) -> None:
        self.clients: list[FakeSio] = []
        self.fail_next = False
        self.gate: asyncio.Event | None = None
        self.responder: Callable[[FakeSio, str, Any], Awaitable[None]] | None = None

    def __call__(self, **kwargs: Any) -> FakeSio:
        client = FakeSio(**kwargs)
        client.fail_connect, self.fail_next = self.fail_next, False
        client.responder = self.responder
        client.gate = self.gate
        self.clients.append(client)
        return client

    @property
    def last(self) -> FakeSio:
        return self.clients[-1]


class ManualSleep:
    def __init__(self) -> None:
        self.calls: list[float] = []
        self.wake = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)
        await self.wake.wait()


async def _drain() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


@pytest.fixture
def tokens() -> FakeTokens:
    return FakeTokens()


@pytest.fixture
def factory() -> FakeFactory:
    return FakeFactory()


@pytest.fixture
def sleeper() -> ManualSleep:
    return ManualSleep()


@pytest.fixture
def ledger() -> CloudCallLedger:
    return CloudCallLedger(FakeClock())


@pytest.fixture
def events() -> list[tuple[str, Mapping[str, Any]]]:
    return []


@pytest.fixture
async def session(
    tokens: FakeTokens,
    factory: FakeFactory,
    sleeper: ManualSleep,
    ledger: CloudCallLedger,
    events: list[tuple[str, Mapping[str, Any]]],
) -> AsyncIterator[CloudSocketSession]:
    sess = CloudSocketSession(
        tokens,
        ledger,
        FakeClock(),
        client_factory=factory,
        idle_disconnect=600.0,
        socket_url="https://socket.test",
        sleep=sleeper,
    )
    sess.set_listener(lambda event, payload: events.append((event, payload)))
    yield sess
    await sess.async_close()


def _subscribe(serial: str) -> list[tuple[str, Any]]:
    return [("subscribe", serial), ("device_status_v2", serial)]


async def test_lazy_connect_and_subscribe(
    session: CloudSocketSession, factory: FakeFactory, ledger: CloudCallLedger
) -> None:
    assert factory.clients == []
    assert not session.connected
    await session.acquire("S1", FALLBACK, force=("iuStatus",))
    client = factory.last
    assert client.url == "https://socket.test"
    assert client.kwargs["reconnection"] is True
    assert callable(client.headers_fn)
    assert callable(client.auth_fn)
    assert client.headers == {"Authorization": "Bearer tok1"}
    assert client.auth == {"token": "tok1"}
    assert client.emits == [
        ("subscribe", ("", "user-1")),
        *_subscribe("S1"),
        ("force_adapter_request", ("S1", "iuStatus")),
    ]
    assert session.connected
    assert session.subscribed == {"S1"}
    assert ledger.counts_last_hour()["socket_connect"] == 1
    assert ledger.counts_last_hour()["socket_emit"] == 4


async def test_incremental_acquire_and_release(
    session: CloudSocketSession, factory: FakeFactory
) -> None:
    await session.acquire("S1", FALLBACK)
    client = factory.last
    client.emits.clear()
    await session.acquire("S2", CLOUD_ONLY)
    await session.acquire("S1", LeaseReason.PROFILE_BOOTSTRAP, force=("profile",))
    assert len(factory.clients) == 1
    assert client.emits == [*_subscribe("S2"), ("force_adapter_request", ("S1", "profile"))]
    client.emits.clear()
    await session.release("S1", FALLBACK)
    assert client.emits == []
    await session.release("S1", LeaseReason.PROFILE_BOOTSTRAP)
    assert client.emits == [("unsubscribe", "S1")]
    assert session.subscribed == {"S2"}
    assert session.leased == {"S2"}


async def test_idle_disconnect_after_last_release(
    session: CloudSocketSession, factory: FakeFactory, sleeper: ManualSleep
) -> None:
    await session.acquire("S1", FALLBACK)
    client = factory.last
    await session.release("S1", FALLBACK)
    await _drain()
    assert sleeper.calls == [600.0]
    assert client.shutdowns == 0
    sleeper.wake.set()
    await _drain()
    assert client.shutdowns == 1
    assert not session.connected
    await session.acquire("S2", FALLBACK)
    assert len(factory.clients) == 2
    assert factory.last.connected


async def test_reacquire_cancels_idle_timer(
    session: CloudSocketSession, factory: FakeFactory, sleeper: ManualSleep
) -> None:
    await session.acquire("S1", FALLBACK)
    await session.release("S1", FALLBACK)
    await _drain()
    await session.acquire("S1", FALLBACK)
    sleeper.wake.set()
    await _drain()
    assert factory.last.shutdowns == 0
    assert session.connected
    assert len(factory.clients) == 1
    assert factory.last.emits[-2:] == _subscribe("S1")


async def test_close_then_acquire(session: CloudSocketSession, factory: FakeFactory) -> None:
    await session.acquire("S1", FALLBACK)
    await session.async_close()
    assert factory.last.shutdowns == 1
    assert session.leases == frozenset()
    await session.acquire("S1", FALLBACK)
    assert len(factory.clients) == 2
    assert session.connected


async def test_events_filtered_to_leased_serials(
    session: CloudSocketSession,
    factory: FakeFactory,
    events: list[tuple[str, Mapping[str, Any]]],
) -> None:
    await session.acquire("S1", FALLBACK)
    client = factory.last
    await client.push("device_update", {"deviceSerial": "S1", "roomTemp": 21})
    await client.push("device_update", {"deviceSerial": "OTHER", "roomTemp": 21})
    await client.push("device_status_v2", {"deviceSerial": "", "date": "x"})
    await client.push("acoil_update", {"date": "x"})
    assert events == [("device_update", {"deviceSerial": "S1", "roomTemp": 21})]
    await session.release("S1", FALLBACK)
    await client.push("device_update", {"deviceSerial": "S1", "roomTemp": 22})
    assert len(events) == 1


async def test_reconnect_resubscribes_with_fresh_token(
    session: CloudSocketSession, factory: FakeFactory, tokens: FakeTokens
) -> None:
    await session.acquire("S1", FALLBACK, force=("iuStatus", "profile"))
    await session.acquire("S2", FALLBACK)
    client = factory.last
    await client.push("device_update", {"deviceSerial": "S1"})
    await client.drop()
    assert not session.connected
    assert session.subscribed == frozenset()
    client.emits.clear()
    client.fail_connect = True
    with pytest.raises(ConnectionError):
        await client.reconnect()
    assert tokens.invalidated == ["tok1"]
    client.fail_connect = False
    await client.reconnect()
    assert client.auth == {"token": "tok2"}
    assert client.emits == [
        ("subscribe", ("", "user-1")),
        *_subscribe("S1"),
        ("force_adapter_request", ("S1", "profile")),
        *_subscribe("S2"),
    ]
    assert session.subscribed == {"S1", "S2"}
    assert len(factory.clients) == 1


async def test_acquire_while_reconnecting_waits_for_connect(
    session: CloudSocketSession, factory: FakeFactory
) -> None:
    await session.acquire("S1", FALLBACK)
    client = factory.last
    await client.drop()
    client.emits.clear()
    await session.acquire("S2", FALLBACK)
    assert client.emits == []
    await client.reconnect()
    assert ("subscribe", "S2") in client.emits


async def test_initial_connect_failure(
    session: CloudSocketSession, factory: FakeFactory, tokens: FakeTokens
) -> None:
    factory.fail_next = True
    with pytest.raises(CloudError):
        await session.acquire("S1", FALLBACK)
    assert factory.last.shutdowns == 1
    assert session.leases == frozenset()
    await session.acquire("S1", FALLBACK)
    assert session.connected
    assert factory.last.auth == {"token": "tok2"}


async def test_token_failure_surfaces(session: CloudSocketSession, tokens: FakeTokens) -> None:
    tokens.error = AuthenticationError("bad login")
    with pytest.raises(AuthenticationError):
        await session.acquire("S1", FALLBACK)
    assert session.leases == frozenset()


async def _answer_s1(client: FakeSio, event: str, data: Any) -> None:
    if event == "force_adapter_request" and data == ("S1", "adapterStatus"):
        payload = {"deviceSerial": "S1", "password": "pw-one", "zoneName": "A"}
        await client.push("adapter_update", payload)


async def test_request_adapter_status_partial(
    session: CloudSocketSession, factory: FakeFactory
) -> None:
    factory.responder = _answer_s1
    found = await session.request_adapter_status(["S1", "S2"], timeout=0.05)
    assert found == {"S1": "pw-one"}
    assert isinstance(found["S1"], Secret)
    assert "pw-one" not in repr(found)
    client = factory.last
    assert ("force_adapter_request", ("S1", "adapterStatus")) in client.emits
    assert ("force_adapter_request", ("S2", "adapterStatus")) in client.emits
    assert session.leases == frozenset()
    assert ("unsubscribe", "S1") in client.emits


async def test_request_adapter_status_complete(
    session: CloudSocketSession, factory: FakeFactory
) -> None:
    await session.acquire("S1", FALLBACK)
    client = factory.last
    client.responder = _answer_s1
    found = await session.request_adapter_status(["S1"], timeout=5)
    assert found == {"S1": "pw-one"}
    assert session.leases == {("S1", FALLBACK)}
    assert ("unsubscribe", "S1") not in client.emits


async def test_server_disconnect_reconnects_with_backoff(
    session: CloudSocketSession, factory: FakeFactory, sleeper: ManualSleep
) -> None:
    await session.acquire("S1", FALLBACK)
    first = factory.last
    await first.kick()
    await _drain()
    assert not session.connected
    assert sleeper.calls == [2.0]
    sleeper.wake.set()
    await _drain()
    assert len(factory.clients) == 2
    assert first.shutdowns == 1
    assert session.connected
    assert session.subscribed == {"S1"}
    assert factory.last.emits[:3] == [("subscribe", ("", "user-1")), *_subscribe("S1")]


async def test_server_disconnect_retries_failed_reconnect(
    session: CloudSocketSession, factory: FakeFactory, sleeper: ManualSleep
) -> None:
    await session.acquire("S1", FALLBACK)
    await factory.last.kick()
    factory.fail_next = True
    sleeper.wake.set()
    await _drain()
    assert sleeper.calls == [2.0, 4.0]
    assert len(factory.clients) == 3
    assert session.connected
    assert session.leased == {"S1"}


async def test_acquire_reconnects_dead_client(
    session: CloudSocketSession, factory: FakeFactory, sleeper: ManualSleep
) -> None:
    await session.acquire("S1", FALLBACK)
    await session.release("S1", FALLBACK)
    await factory.last.kick()
    await _drain()
    await session.acquire("S2", FALLBACK)
    assert len(factory.clients) == 2
    assert session.connected
    assert session.subscribed == {"S2"}


async def test_close_cancels_reconnect(
    session: CloudSocketSession, factory: FakeFactory, sleeper: ManualSleep
) -> None:
    await session.acquire("S1", FALLBACK)
    await factory.last.kick()
    await _drain()
    await session.async_close()
    sleeper.wake.set()
    await _drain()
    assert len(factory.clients) == 1
    assert not session.connected


async def test_cancelled_acquire_leaves_no_lease(
    session: CloudSocketSession, factory: FakeFactory
) -> None:
    factory.gate = asyncio.Event()
    task = asyncio.create_task(session.acquire("S1", FALLBACK))
    await _drain()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert session.leases == frozenset()
    assert factory.last.shutdowns == 1
    factory.gate = None
    await session.acquire("S2", FALLBACK)
    assert session.subscribed == {"S2"}


async def test_reconnect_skips_serial_released_meanwhile(
    session: CloudSocketSession, factory: FakeFactory
) -> None:
    await session.acquire("S1", FALLBACK)
    await session.acquire("S2", FALLBACK)
    client = factory.last
    await client.drop()

    async def release_s2(sio: FakeSio, event: str, data: Any) -> None:
        if (event, data) == ("subscribe", "S1"):
            await session.release("S2", FALLBACK)

    client.responder = release_s2
    client.emits.clear()
    await client.reconnect()
    assert ("subscribe", "S2") not in client.emits
    assert session.subscribed == {"S1"}


async def test_close_propagates_caller_cancellation(
    session: CloudSocketSession, sleeper: ManualSleep
) -> None:
    await session.acquire("S1", FALLBACK)
    await session.release("S1", FALLBACK)
    await _drain()
    closer = asyncio.create_task(session.async_close())
    await asyncio.sleep(0)
    closer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closer


async def test_refresh_on_connect_forces_status_after_reconnect(
    tokens: FakeTokens, factory: FakeFactory, sleeper: ManualSleep, ledger: CloudCallLedger
) -> None:
    session = CloudSocketSession(
        tokens,
        ledger,
        FakeClock(),
        client_factory=factory,
        refresh_on_connect=True,
        socket_url="https://socket.test",
        sleep=sleeper,
    )
    await session.acquire("S1", FALLBACK, force=("iuStatus",))
    await session.acquire("S2", LeaseReason.CREDENTIAL_REFRESH)
    client = factory.last
    assert client.emits.count(("force_adapter_request", ("S1", "iuStatus"))) == 1
    await client.push("device_update", {"deviceSerial": "S1"})
    await client.drop()
    client.emits.clear()
    await client.reconnect()
    assert client.emits == [
        ("subscribe", ("", "user-1")),
        *_subscribe("S1"),
        ("force_adapter_request", ("S1", "iuStatus")),
        *_subscribe("S2"),
    ]
    await session.async_close()


@pytest.mark.parametrize(
    "payload",
    ["jwt expired echoed-private-value", {"message": "jwt expired echoed-private-value"}],
)
async def test_connect_error_logs_only_category(
    session: CloudSocketSession,
    tokens: FakeTokens,
    caplog: pytest.LogCaptureFixture,
    payload: Any,
) -> None:
    import logging

    caplog.set_level(logging.DEBUG)
    await session.acquire("S1", FALLBACK)
    await session._on_connect_error(payload)
    assert tokens.invalidated == ["tok1"]
    assert "authentication" in caplog.text
    assert "echoed-private-value" not in caplog.text
