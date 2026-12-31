"""Fingerprint scan, signed probe, and serial-to-address matching."""

from __future__ import annotations

import base64
import importlib.util
import json
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from custom_components.ha_kumo_ws.pykumo2.credentials.models import UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.local.discovery import (
    _expand_cidrs,
    fingerprint_scan,
    match_units,
    signed_probe,
)
from custom_components.ha_kumo_ws.pykumo2.local.signing import compute_token

CRYPTO = "0123456789ABCDEF01234567"
STATUS = b'{"c":{"indoorUnit":{"status":{}}}}'
Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def _creds(serial: str, password: bytes, crypto: str = CRYPTO) -> UnitCredentials:
    return UnitCredentials(serial, base64.b64encode(password).decode(), crypto)


def _accepting(*units: UnitCredentials) -> Handler:
    expected = {compute_token(unit.password_bytes(), unit.crypto_bytes(), STATUS) for unit in units}

    async def handler(request: web.Request) -> web.Response:
        body = await request.read()
        if body == STATUS and request.query.get("m") in expected:
            return web.json_response({"r": {"indoorUnit": {"status": {"mode": "off"}}}})
        return web.json_response({"_api_error": "device_authentication_error"})

    return handler


@asynccontextmanager
async def _serve(handler: Handler) -> AsyncIterator[str]:
    app = web.Application()
    app.router.add_put("/api", handler)
    server = TestServer(app)
    await server.start_server(access_log=None)
    try:
        yield f"{server.host}:{server.port}"
    finally:
        await server.close()


def _load_scan() -> ModuleType:
    path = Path(__file__).resolve().parents[3] / "scripts" / "scan_units.py"
    spec = importlib.util.spec_from_file_location("scan_units_under_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def test_expand_refuses_prefixes_broader_than_22() -> None:
    assert len(_expand_cidrs(["10.1.0.0/22"])) == 1022
    assert _expand_cidrs(["127.0.0.1/32"]) == ["127.0.0.1"]
    with pytest.raises(ValueError):
        await fingerprint_scan(["10.0.0.0/21"])
    with pytest.raises(ValueError):
        await fingerprint_scan(["10.0.0.0/16"])
    with pytest.raises(ValueError):
        await fingerprint_scan(["not-a-cidr"])


async def test_fingerprint_match_nonmatch_and_closed_port() -> None:
    seen: list[tuple[bytes, str | None]] = []

    async def match(request: web.Request) -> web.Response:
        seen.append((await request.read(), request.query.get("m")))
        return web.json_response({"_api_error": "device_authentication_error"})

    async def other(request: web.Request) -> web.Response:
        await request.read()
        return web.json_response({"ok": True})

    async with _serve(match) as address:
        host, port_s = address.rsplit(":", 1)
        found = await fingerprint_scan(
            [f"{host}/32"],
            port=int(port_s),
            connect_timeout=0.5,
            request_timeout=1.0,
        )
    assert found == [host]
    assert seen == [(STATUS, "")]

    async with _serve(other) as address:
        host, port_s = address.rsplit(":", 1)
        found = await fingerprint_scan(
            [f"{host}/32"],
            port=int(port_s),
            connect_timeout=0.5,
            request_timeout=1.0,
        )
    assert found == []

    closed = await fingerprint_scan(
        ["127.0.0.1/32"], port=1, connect_timeout=0.2, request_timeout=0.2
    )
    assert closed == []


async def test_signed_probe() -> None:
    unit = _creds("REDACTED_SERIAL_1", b"pw1")
    async with _serve(_accepting(unit)) as address:
        assert await signed_probe(address, unit, timeout=1.0) is True
    async with _serve(_accepting(_creds("OTHER", b"other"))) as address:
        assert await signed_probe(address, unit, timeout=1.0) is False
    assert await signed_probe("127.0.0.1:1", unit, timeout=0.3) is False


async def test_match_reachable_unit() -> None:
    """Scenario 1: the cached address answers the signed status read."""
    unit = _creds("REDACTED_SERIAL_1", b"pw1")
    async with _serve(_accepting(unit)) as address:
        assert await match_units([address], {"REDACTED_SERIAL_1": unit}, timeout=1.0) == {
            "REDACTED_SERIAL_1": address
        }


async def test_unreachable_address_is_omitted() -> None:
    """Scenario 2: an address that refuses the connection is not returned."""
    unit = _creds("REDACTED_SERIAL_1", b"pw1")
    other = _creds("REDACTED_SERIAL_2", b"pw2")
    async with _serve(_accepting(unit)) as address:
        found = await match_units(
            ["127.0.0.1:1", address],
            {"REDACTED_SERIAL_1": unit, "REDACTED_SERIAL_2": other},
            timeout=0.4,
        )
    assert found == {"REDACTED_SERIAL_1": address}


async def test_stale_address_loses_to_the_one_that_answers() -> None:
    """Scenario 3: the old address fails and the new one is kept."""
    unit = _creds("REDACTED_SERIAL_1", b"pw1")

    async def stale(request: web.Request) -> web.Response:
        await request.read()
        return web.json_response({"_api_error": "device_authentication_error"})

    async with _serve(stale) as old, _serve(_accepting(unit)) as new:
        found = await match_units([old, new], {"REDACTED_SERIAL_1": unit}, timeout=1.0)
    assert found == {"REDACTED_SERIAL_1": new}


async def test_two_units_match_distinct_addresses() -> None:
    """Scenario 5: each serial is claimed by the address that accepts it."""
    first = _creds("REDACTED_SERIAL_1", b"pw1")
    second = _creds("REDACTED_SERIAL_2", b"pw2")
    async with _serve(_accepting(first)) as addr1, _serve(_accepting(second)) as addr2:
        found = await match_units(
            [addr1, addr2], {"REDACTED_SERIAL_1": first, "REDACTED_SERIAL_2": second}, timeout=1.0
        )
    assert found == {"REDACTED_SERIAL_1": addr1, "REDACTED_SERIAL_2": addr2}


async def test_missing_unit_is_omitted() -> None:
    """Scenario 6: a serial with no answering address is left out."""
    first = _creds("REDACTED_SERIAL_1", b"pw1")
    second = _creds("REDACTED_SERIAL_2", b"pw2")
    async with _serve(_accepting(first)) as address:
        found = await match_units(
            [address], {"REDACTED_SERIAL_1": first, "REDACTED_SERIAL_2": second}, timeout=1.0
        )
    assert found == {"REDACTED_SERIAL_1": address}


async def test_false_positive_address_is_ignored() -> None:
    """An open host that does not return ``r`` is not a unit."""

    async def decoy(request: web.Request) -> web.Response:
        await request.read()
        return web.json_response({"ok": True})

    unit = _creds("REDACTED_SERIAL_1", b"pw1")
    async with _serve(decoy) as address:
        assert await match_units([address], {"REDACTED_SERIAL_1": unit}, timeout=1.0) == {}


async def test_one_address_is_claimed_by_one_serial() -> None:
    first = _creds("REDACTED_SERIAL_1", b"pw1")
    second = _creds("REDACTED_SERIAL_2", b"pw2")
    async with _serve(_accepting(first, second)) as address:
        found = await match_units(
            [address], {"REDACTED_SERIAL_1": first, "REDACTED_SERIAL_2": second}, timeout=1.0
        )
    assert found == {"REDACTED_SERIAL_1": address}


async def test_invalid_crypto_serial_is_skipped() -> None:
    hits = 0

    async def handler(request: web.Request) -> web.Response:
        nonlocal hits
        hits += 1
        await request.read()
        return web.json_response({"r": {}})

    bad = UnitCredentials("BAD", "dGVzdA==", "aa")
    empty = UnitCredentials("EMPTY", "", CRYPTO)
    async with _serve(handler) as address:
        found = await match_units([address], {"BAD": bad, "EMPTY": empty}, timeout=1.0)
    assert found == {}
    assert hits == 0


async def test_match_units_empty_inputs() -> None:
    unit = _creds("REDACTED_SERIAL_1", b"pw1")
    assert await match_units([], {"REDACTED_SERIAL_1": unit}) == {}
    assert await match_units(["127.0.0.1"], {}) == {}


def test_scan_script_prints_json(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    scan = _load_scan()

    async def fake(cidrs: list[str], **kwargs: object) -> list[str]:
        assert list(cidrs) == ["192.0.2.0/29"]
        assert kwargs["concurrency"] == 255
        assert kwargs["connect_timeout"] == 1
        assert kwargs["request_timeout"] == 10
        return ["192.0.2.1", "192.0.2.4"]

    monkeypatch.setattr(scan, "fingerprint_scan", fake)
    monkeypatch.setattr(sys, "argv", ["scan_units.py", "192.0.2.0/29"])
    assert scan.main() == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out) == ["192.0.2.1", "192.0.2.4"]
    assert "MATCH  192.0.2.1" in captured.err
    assert "MATCH  192.0.2.4" in captured.err


def test_scan_script_rejects_a_broad_cidr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    scan = _load_scan()
    monkeypatch.setattr(sys, "argv", ["scan_units.py", "10.0.0.0/16"])
    assert scan.main() == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Invalid CIDR" in captured.err


@pytest.mark.parametrize("status", [199, 300, 401, 500])
async def test_signed_probe_rejects_non_success_status(
    status: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from custom_components.ha_kumo_ws.pykumo2.local.client import LocalUnitClient

    response = MagicMock(status=status)
    response.read = AsyncMock(return_value=b'{"r":{}}')
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=response)
    context.__aexit__ = AsyncMock(return_value=False)
    session = MagicMock(closed=False)
    session.put.return_value = context
    session.close = AsyncMock()
    monkeypatch.setattr(LocalUnitClient, "_open_session", lambda _self: session)
    assert not await signed_probe("unit", _creds("REDACTED_SERIAL_1", b"pw"))
    session.close.assert_awaited_once()


@pytest.mark.parametrize("concurrency", [None, 2])
async def test_match_limits_signed_probe_concurrency(
    concurrency: int | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio

    from custom_components.ha_kumo_ws.pykumo2.local import discovery

    active = peak = 0

    async def probe(_address: str, _creds: UnitCredentials, **_kwargs: object) -> bool:
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return False

    monkeypatch.setattr(discovery, "signed_probe", probe)
    kwargs = {} if concurrency is None else {"concurrency": concurrency}
    assert (
        await match_units(
            [str(i) for i in range(40)],
            {"REDACTED_SERIAL_1": _creds("REDACTED_SERIAL_1", b"pw")},
            **kwargs,
        )
        == {}
    )
    assert peak == (16 if concurrency is None else concurrency)


async def test_duplicate_addresses_cannot_match_multiple_serials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncio

    from custom_components.ha_kumo_ws.pykumo2.local import discovery

    hits: list[str] = []

    async def probe(address: str, _creds: UnitCredentials, **_kwargs: object) -> bool:
        hits.append(address)
        await asyncio.sleep(0)
        return True

    monkeypatch.setattr(discovery, "signed_probe", probe)
    units = {serial: _creds(serial, b"pw") for serial in ("REDACTED_SERIAL_1", "SER2")}
    assert await match_units(["unit", "unit", "unit"], units) == {"REDACTED_SERIAL_1": "unit"}
    assert hits == ["unit"]


async def test_signed_probe_does_not_retry_a_rejection() -> None:
    hits = 0
    inner = _accepting(_creds("OTHER", b"other"))

    async def counting(request: web.Request) -> web.StreamResponse:
        nonlocal hits
        hits += 1
        return await inner(request)

    async with _serve(counting) as address:
        assert (
            await signed_probe(address, _creds("REDACTED_SERIAL_1", b"pw1"), timeout=1.0) is False
        )
    assert hits == 1
