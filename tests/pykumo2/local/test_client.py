"""LocalUnitClient against an aiohttp fake adapter."""

from __future__ import annotations

import asyncio
import json
import logging
import socket
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer

from custom_components.ha_kumo_ws.pykumo2.credentials.models import UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.errors import (
    LocalAuthError,
    LocalBusyError,
    LocalConnectionError,
    LocalError,
    LocalProtocolError,
)
from custom_components.ha_kumo_ws.pykumo2.local.client import LocalUnitClient
from custom_components.ha_kumo_ws.pykumo2.local.signing import compute_token
from tests.pykumo2.fakes import FakeClock

PASSWORD_B64 = "dGVzdA=="
CRYPTO = "0123456789ABCDEF01234567"
STATUS = b'{"c":{"indoorUnit":{"status":{}}}}'
TOKEN = "dd8a8984bb75779122753255df26086b2c1a4a5ddfa11c3b823bfce0ab1ee34c"
REBOOT = b'{"c":{"adapter":{"status":{"runState":"reboot"}}}}'

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def _creds() -> UnitCredentials:
    return UnitCredentials("UNIT1", PASSWORD_B64, CRYPTO)


def _client(server: TestServer, **kwargs: Any) -> LocalUnitClient:
    return LocalUnitClient(f"{server.host}:{server.port}", _creds(), **kwargs)


@asynccontextmanager
async def _server(handler: Handler) -> Any:
    app = web.Application()
    app.router.add_put("/api", handler)
    server = TestServer(app)
    await server.start_server(access_log=None)
    try:
        yield server
    finally:
        await server.close()


def _conn(request: web.Request) -> Any:
    """Identity of the server-side connection, stable when the socket is reused."""
    transport = request.transport
    return transport


async def _json(payload: Any, status: int = 200) -> web.Response:
    return web.json_response(payload, status=status)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (b"not-json", LocalProtocolError),
        ([], LocalProtocolError),
        ({"ok": True}, LocalProtocolError),
        ({"_api_error": "device_authentication_error"}, LocalAuthError),
        ({"_api_error": "serializer_error"}, LocalBusyError),
        ({"r": {"note": "__no_memory"}}, LocalBusyError),
        ({"_api_error": "__set_no_such_option"}, LocalProtocolError),
        ({"r": {"note": "__set_out_of_bounds"}}, LocalProtocolError),
    ],
)
async def test_error_classification(payload: Any, expected: type[LocalError]) -> None:
    seen: list[bytes] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append(await request.read())
        if isinstance(payload, bytes):
            return web.Response(body=payload, content_type="text/plain")
        return await _json(payload)

    async with _server(handler) as server:
        client = _client(server)
        try:
            with pytest.raises(expected):
                await client.request(STATUS)
        finally:
            await client.aclose()
    assert seen == [STATUS] * (2 if expected is LocalAuthError else 1)


async def test_http_error_status_still_classifies_json() -> None:
    async def handler(request: web.Request) -> web.Response:
        await request.read()
        return await _json({"_api_error": "device_authentication_error"}, status=401)

    async with _server(handler) as server:
        client = _client(server)
        try:
            with pytest.raises(LocalAuthError):
                await client.request(STATUS)
        finally:
            await client.aclose()


async def test_exact_body_and_token() -> None:
    password, crypto = _creds().password_bytes(), _creds().crypto_bytes()
    assert compute_token(password, crypto, STATUS) == TOKEN
    captured: dict[str, Any] = {}

    async def handler(request: web.Request) -> web.Response:
        captured["body"] = await request.read()
        captured["m"] = request.query.get("m")
        captured["method"] = request.method
        captured["path"] = request.path
        captured["accept"] = request.headers.get("Accept")
        captured["type"] = request.headers.get("Content-Type")
        return await _json({"r": {"indoorUnit": {"status": {"mode": "off"}}}})

    async with _server(handler) as server:
        client = _client(server)
        try:
            result = await client.request(STATUS)
        finally:
            await client.aclose()
    assert result == {"r": {"indoorUnit": {"status": {"mode": "off"}}}}
    assert captured == {
        "body": STATUS,
        "m": TOKEN,
        "method": "PUT",
        "path": "/api",
        "accept": "application/json, text/plain, */*",
        "type": "application/json",
    }


async def test_retry_timeout_then_success() -> None:
    hits: list[Any] = []
    sessions = 0

    def factory() -> ClientSession:
        nonlocal sessions
        sessions += 1
        return ClientSession(trust_env=False)

    async def handler(request: web.Request) -> web.Response:
        hits.append(_conn(request))
        await request.read()
        if len(hits) == 1:
            await asyncio.sleep(0.6)
        return await _json({"r": {"indoorUnit": {"status": {"mode": "heat"}}}})

    async with _server(handler) as server:
        client = _client(server, session_factory=factory, timeouts=(0.4, 0.15))
        try:
            result = await client.request(STATUS)
        finally:
            await client.aclose()
    assert result["r"]["indoorUnit"]["status"]["mode"] == "heat"
    assert len(hits) == 2
    assert sessions == 2
    assert hits[0] != hits[1]


async def test_connect_failure_retries_with_a_fresh_session() -> None:
    sessions = 0

    def factory() -> ClientSession:
        nonlocal sessions
        sessions += 1
        return ClientSession(trust_env=False)

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    client = LocalUnitClient(
        f"127.0.0.1:{port}",
        _creds(),
        session_factory=factory,
        timeouts=(0.3, 0.3),
    )
    try:
        with pytest.raises(LocalConnectionError):
            await client.request(STATUS)
    finally:
        await client.aclose()
    assert sessions == 2


async def test_cycle_uses_one_connection_and_nested_cycles_share_it() -> None:
    peers: list[Any] = []

    async def handler(request: web.Request) -> web.Response:
        peers.append(_conn(request))
        await request.read()
        return await _json({"r": {}})

    async with _server(handler) as server:
        client = _client(server)
        try:
            await client.request(STATUS)
            await client.request(STATUS)
            async with client.cycle():
                async with client.cycle():
                    await client.request(STATUS)
                    await client.request(STATUS)
                await client.request(STATUS)
            await client.request(STATUS)
        finally:
            await client.aclose()
    outside = peers[:2]
    nested = peers[2:5]
    after = peers[5]
    assert outside[0] != outside[1]
    assert len({peer for peer in nested}) == 1
    assert nested[0] not in outside
    assert after != nested[0]
    assert after != outside[0]


async def test_attribute_fallback_merges_and_skips_missing() -> None:
    naps: list[float] = []

    async def nap(seconds: float) -> None:
        naps.append(seconds)

    async def handler(request: web.Request) -> web.Response:
        body = await request.read()
        status = json.loads(body)["c"]["indoorUnit"]["status"]
        if status == {}:
            return await _json({"_api_error": "device_authentication_error"})
        if "mode" in status:
            return await _json({"r": {"indoorUnit": {"status": {"mode": "heat"}}}})
        if "roomTemp" in status:
            return await _json({"r": {"indoorUnit": {"status": {"roomTemp": 21.5}}}})
        return await _json({"r": {"indoorUnit": {"status": {}}}})

    async with _server(handler) as server:
        client = _client(server, sleep=nap)
        try:
            result = await client.retrieve(
                ["indoorUnit", "status"], ["mode", "roomTemp", "nope"], retries=2
            )
        finally:
            await client.aclose()
    assert result == {"r": {"indoorUnit": {"status": {"mode": "heat", "roomTemp": 21.5}}}}
    assert naps == [0.5, 1.0, 0.5, 1.0]


async def test_whole_node_success_does_not_fall_back() -> None:
    hits = 0

    async def handler(request: web.Request) -> web.Response:
        nonlocal hits
        hits += 1
        await request.read()
        return await _json({"r": {"indoorUnit": {"status": {"mode": "dry"}}}})

    async with _server(handler) as server:
        client = _client(server)
        try:
            result = await client.retrieve(["indoorUnit", "status"], ["mode"])
        finally:
            await client.aclose()
    assert result["r"]["indoorUnit"]["status"]["mode"] == "dry"
    assert hits == 1


async def test_retrieve_raises_when_nothing_is_read() -> None:
    async def handler(request: web.Request) -> web.Response:
        await request.read()
        return await _json({"_api_error": "device_authentication_error"})

    async def nap(_seconds: float) -> None:
        return None

    async with _server(handler) as server:
        client = _client(server, sleep=nap)
        try:
            with pytest.raises(LocalAuthError):
                await client.retrieve(["indoorUnit", "status"], ["mode"], retries=1)
        finally:
            await client.aclose()


async def test_reboot_at_most_once_per_30_minutes(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    clock = FakeClock()
    naps: list[float] = []
    bodies: list[bytes] = []
    tokens: list[str | None] = []
    busy = True

    async def nap(seconds: float) -> None:
        naps.append(seconds)

    async def handler(request: web.Request) -> web.Response:
        nonlocal busy
        body = await request.read()
        bodies.append(body)
        tokens.append(request.query.get("m"))
        if body == REBOOT:
            busy = False
            return await _json({"r": {"adapter": {"status": {"runState": "reboot"}}}})
        if busy:
            return await _json({"_api_error": "serializer_error"})
        return await _json({"r": {"indoorUnit": {"status": {"mode": "cool"}}}})

    async with _server(handler) as server:
        client = _client(server, clock=clock, sleep=nap)
        try:
            first = await client.retrieve(["indoorUnit", "status"], ["mode"])
            assert first["r"]["indoorUnit"]["status"]["mode"] == "cool"
            assert bodies.count(REBOOT) == 1
            busy = True
            clock.advance(30 * 60)
            with pytest.raises(LocalBusyError):
                await client.retrieve(["indoorUnit", "status"], ["mode"])
            assert bodies.count(REBOOT) == 1
            clock.advance(1)
            second = await client.retrieve(["indoorUnit", "status"], ["mode"])
        finally:
            await client.aclose()
    assert second["r"]["indoorUnit"]["status"]["mode"] == "cool"
    assert bodies.count(REBOOT) == 2
    assert naps == [5.0, 5.0]
    text = caplog.text
    for token in tokens:
        assert token is None or token not in text
    assert PASSWORD_B64 not in text
    assert CRYPTO not in text
    assert "test" not in text


async def test_write_sends_one_body() -> None:
    seen: list[bytes] = []

    async def handler(request: web.Request) -> web.Response:
        seen.append(await request.read())
        return await _json({"r": {}})

    async with _server(handler) as server:
        client = _client(server)
        try:
            await client.write(("indoorUnit", "status"), {"mode": "heat"})
            client.set_address("10.0.0.8")
            assert client.address == "10.0.0.8"
        finally:
            await client.aclose()
    assert seen == [b'{"c":{"indoorUnit":{"status":{"mode":"heat"}}}}']


async def test_logs_omit_signature_and_password(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    async def handler(request: web.Request) -> web.Response:
        await request.read()
        return await _json({"_api_error": "device_authentication_error"})

    async with _server(handler) as server:
        client = _client(server)
        try:
            with pytest.raises(LocalAuthError):
                await client.request(STATUS)
        finally:
            await client.aclose()
    assert TOKEN not in caplog.text
    assert PASSWORD_B64 not in caplog.text
    assert CRYPTO not in caplog.text
    assert "rejected request signature" in caplog.text
    assert "indoorUnit.status" in caplog.text


@pytest.mark.parametrize("error", [asyncio.CancelledError(), RuntimeError("failure")])
async def test_unexpected_failure_closes_session(error: BaseException) -> None:
    from unittest.mock import AsyncMock, MagicMock

    session = MagicMock(closed=False)
    session.close = AsyncMock()
    session.put.side_effect = error
    client = LocalUnitClient("unit", _creds(), session_factory=lambda: session)
    with pytest.raises(type(error)):
        await client.request(STATUS)
    session.close.assert_awaited_once()
    assert client._session is None


async def test_invalid_credentials_do_not_open_session() -> None:
    from unittest.mock import MagicMock

    factory = MagicMock()
    client = LocalUnitClient(
        "unit", UnitCredentials("UNIT", "dGVzdA==", "aa"), session_factory=factory
    )
    with pytest.raises(ValueError):
        await client.request(STATUS)
    factory.assert_not_called()


async def test_transport_exception_traceback_is_sanitized() -> None:
    import traceback
    from unittest.mock import AsyncMock, MagicMock

    from aiohttp import ClientConnectionError

    session = MagicMock(closed=False)
    session.close = AsyncMock()
    session.put.side_effect = ClientConnectionError(f"http://unit/api?m={TOKEN}")
    client = LocalUnitClient("unit", _creds(), session_factory=lambda: session)
    with pytest.raises(LocalConnectionError) as caught:
        await client.request(STATUS)
    assert caught.value.__cause__ is None
    assert TOKEN not in "".join(traceback.format_exception(caught.value))


async def test_request_and_session_timeouts_have_finite_total() -> None:
    from unittest.mock import AsyncMock, MagicMock

    response = MagicMock(status=200)
    response.read = AsyncMock(return_value=b'{"r":{}}')
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock(closed=False)
    session.put.return_value = context
    session.close = AsyncMock()
    client = LocalUnitClient("unit", _creds(), session_factory=lambda: session, timeouts=(2, 3))
    await client.request(STATUS)
    assert session.put.call_args.kwargs["timeout"].total == 5
    real = LocalUnitClient("unit", _creds(), timeouts=(2, 3))._open_session()
    try:
        assert real.timeout.total == 5
    finally:
        await real.close()


@pytest.mark.parametrize("token", ["serializer_error", "device_authentication_error"])
@pytest.mark.parametrize("payload", ["note", "extended_error"])
def test_only_exact_api_errors_are_classified(token: str, payload: str) -> None:
    from custom_components.ha_kumo_ws.pykumo2.local.client import _decode_body

    value = (
        {"r": {"note": token}} if payload == "note" else {"r": {}, "_api_error": f"prefix_{token}"}
    )
    assert _decode_body(json.dumps(value).encode()) == value


async def test_connection_identity_retains_transport() -> None:
    from unittest.mock import MagicMock

    transport = MagicMock()
    request = MagicMock(transport=transport)
    assert _conn(request) is transport


async def test_invalid_credentials_close_existing_cycle_session() -> None:
    from unittest.mock import AsyncMock, MagicMock

    response = MagicMock(status=200)
    response.read = AsyncMock(return_value=b'{"r":{}}')
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock(closed=False)
    session.put.return_value = context
    session.close = AsyncMock()
    client = LocalUnitClient("unit", _creds(), session_factory=lambda: session)
    async with client.cycle():
        await client.request(STATUS)
        client.set_credentials(UnitCredentials("UNIT", "dGVzdA==", "aa"))
        with pytest.raises(ValueError):
            await client.request(STATUS)
        session.close.assert_awaited_once()


async def test_retried_auth_error_logs_only_when_retries_run_out(
    caplog: pytest.LogCaptureFixture,
) -> None:
    hits = 0

    async def nap(_seconds: float) -> None:
        return None

    async def handler(_request: web.Request) -> web.Response:
        nonlocal hits
        hits += 1
        if hits == 1:
            return await _json({"_api_error": "device_authentication_error"})
        return await _json({"r": {"indoorUnit": {"status": {"mode": "heat"}}}})

    caplog.set_level(logging.DEBUG)
    async with _server(handler) as server:
        client = _client(server, sleep=nap)
        try:
            await client.retrieve(["indoorUnit", "status"], ["mode"], retries=3)
        finally:
            await client.aclose()
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_exhausted_auth_retries_log_one_warning(caplog: pytest.LogCaptureFixture) -> None:
    async def nap(_seconds: float) -> None:
        return None

    async def handler(_request: web.Request) -> web.Response:
        return await _json({"_api_error": "device_authentication_error"})

    caplog.set_level(logging.DEBUG)
    async with _server(handler) as server:
        client = _client(server, sleep=nap)
        try:
            with pytest.raises(LocalAuthError):
                await client.retrieve(["indoorUnit", "status"], [], retries=2)
        finally:
            await client.aclose()
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1


async def test_a_single_rejection_is_retried_for_writes(caplog: pytest.LogCaptureFixture) -> None:
    bodies: list[bytes] = []
    naps: list[float] = []

    async def nap(seconds: float) -> None:
        naps.append(seconds)

    async def handler(request: web.Request) -> web.Response:
        bodies.append(await request.read())
        if len(bodies) == 1:
            return await _json({"_api_error": "device_authentication_error"})
        return await _json({"r": {}})

    caplog.set_level(logging.DEBUG)
    async with _server(handler) as server:
        client = _client(server, sleep=nap)
        try:
            await client.write(("indoorUnit", "status"), {"roomTemp": 21.5})
        finally:
            await client.aclose()
    assert len(bodies) == 2
    assert bodies[0] == bodies[1]
    assert naps == [0.5]
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


async def test_a_repeated_rejection_fails_the_write(caplog: pytest.LogCaptureFixture) -> None:
    hits = 0

    async def nap(_seconds: float) -> None:
        return None

    async def handler(_request: web.Request) -> web.Response:
        nonlocal hits
        hits += 1
        return await _json({"_api_error": "device_authentication_error"})

    caplog.set_level(logging.DEBUG)
    async with _server(handler) as server:
        client = _client(server, sleep=nap)
        try:
            with pytest.raises(LocalAuthError):
                await client.write(("indoorUnit", "status"), {"roomTemp": 21.5})
        finally:
            await client.aclose()
    assert hits == 2
    assert len([r for r in caplog.records if r.levelno >= logging.WARNING]) == 1
