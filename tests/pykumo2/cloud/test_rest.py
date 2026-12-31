"""CloudRestClient endpoints, 401 retry, rate limits, ledger and log redaction."""

import json
import logging
from collections.abc import AsyncIterator, Iterator

import httpx
import pytest
import respx

from custom_components.ha_kumo_ws.pykumo2.cloud.budget import CloudCallLedger
from custom_components.ha_kumo_ws.pykumo2.cloud.const import APP_VERSION, BASE_URL
from custom_components.ha_kumo_ws.pykumo2.cloud.rest import CloudRestClient
from custom_components.ha_kumo_ws.pykumo2.cloud.tokens import TokenManager
from custom_components.ha_kumo_ws.pykumo2.errors import (
    AuthenticationError,
    CloudError,
    RateLimitedError,
)

from ..fakes import FakeClock
from .helpers import make_jwt

USERNAME = "redacted@example.com"
PASSWORD = "REDACTED_PASSWORD"
CRYPTO = "FIXTURECRYPTOSERIAL0123"
ADAPTER_PASSWORD = "fixture-adapter-password"
ACCESS1 = make_jwt(id="u1", n=1, exp=1_700_000_900)
ACCESS2 = make_jwt(id="u1", n=2, exp=1_700_001_800)
REFRESH = make_jwt(n="r", exp=1_702_000_000)
SECRETS = (PASSWORD, CRYPTO, ADAPTER_PASSWORD, ACCESS1, ACCESS2, REFRESH)
LOGIN_BODY = {"token": {"access": ACCESS1, "refresh": REFRESH}, "username": USERNAME}


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def ledger(clock: FakeClock) -> CloudCallLedger:
    return CloudCallLedger(clock)


@pytest.fixture
async def rest(ledger: CloudCallLedger, clock: FakeClock) -> AsyncIterator[CloudRestClient]:
    client = CloudRestClient(httpx.AsyncClient, ledger, clock)
    client.bind_tokens(TokenManager(client, USERNAME, PASSWORD, clock))
    yield client
    await client.async_close()


@pytest.fixture
def api() -> Iterator[respx.MockRouter]:
    with respx.mock(base_url=BASE_URL, assert_all_called=False) as router:
        router.post("/v3/login", name="login").respond(json=LOGIN_BODY)
        router.post("/v3/refresh", name="refresh").respond(
            json={"access": ACCESS2, "refresh": REFRESH}
        )
        yield router


def _bearer(request: httpx.Request) -> str:
    return request.headers["Authorization"].removeprefix("Bearer ")


async def test_login_request(rest: CloudRestClient, api: respx.MockRouter) -> None:
    info = await rest.login(USERNAME, PASSWORD)
    assert info.access == ACCESS1
    assert info.user_id == "u1"
    request = api["login"].calls.last.request
    assert json.loads(request.content) == {
        "username": USERNAME,
        "password": PASSWORD,
        "appVersion": APP_VERSION,
    }
    assert request.headers["x-app-version"] == APP_VERSION
    assert "Authorization" not in request.headers


@pytest.mark.parametrize("status", [400, 401, 403])
async def test_login_rejected(rest: CloudRestClient, api: respx.MockRouter, status: int) -> None:
    api["login"].respond(status, json={"error": "bad"})
    with pytest.raises(AuthenticationError):
        await rest.login(USERNAME, PASSWORD)


async def test_refresh_request(rest: CloudRestClient, api: respx.MockRouter) -> None:
    info = await rest.refresh(REFRESH)
    assert info.access == ACCESS2
    request = api["refresh"].calls.last.request
    assert json.loads(request.content) == {"refresh": REFRESH}
    assert _bearer(request) == REFRESH


@pytest.mark.parametrize(
    ("call", "method", "path", "payload"),
    [
        ("get_sites", "GET", "/v3/sites/", [{"id": "site1"}]),
        ("get_zones", "GET", "/v3/sites/site1/zones", [{"id": "z1"}]),
        ("get_device", "GET", "/v3/devices/S1", {"serialNumber": "x"}),
        ("get_device_status", "GET", "/v3/devices/S1/status", {"cryptoSerial": CRYPTO}),
    ],
)
async def test_get_endpoints(
    rest: CloudRestClient,
    api: respx.MockRouter,
    call: str,
    method: str,
    path: str,
    payload: object,
) -> None:
    route = api.route(method=method, path=path).respond(json=payload)
    args = {"get_sites": (), "get_zones": ("site1",)}.get(call, ("S1",))
    assert await getattr(rest, call)(*args) == payload
    assert _bearer(route.calls.last.request) == ACCESS1


async def test_send_and_relay(
    rest: CloudRestClient, api: respx.MockRouter, ledger: CloudCallLedger
) -> None:
    send = api.post("/v3/devices/send-command").respond(json={"ok": True})
    relay = api.post("/v3/devices/S1/relay-command").respond(204)
    body = {"deviceSerial": "S1", "commands": {"power": 0}}
    relay_body = {"serial": "S1", "adapter": {"status": {"roomTempOffset": 1.0}}}
    assert await rest.send_command(body) == {"ok": True}
    assert await rest.relay_command("S1", relay_body) is None
    assert json.loads(send.calls.last.request.content) == body
    assert send.calls.last.request.headers["x-allow-cache"] == "false"
    assert json.loads(relay.calls.last.request.content) == relay_body
    assert relay.calls.last.request.headers["x-allow-cache"] == "true"
    counts = ledger.counts_last_hour()
    assert (counts["login"], counts["command"], counts["relay"], counts["get"]) == (1, 1, 1, 0)


async def test_401_retries_once_with_fresh_token(
    rest: CloudRestClient, api: respx.MockRouter, ledger: CloudCallLedger
) -> None:
    route = api.get("/v3/sites/").mock(
        side_effect=[httpx.Response(401), httpx.Response(200, json=[])]
    )
    assert await rest.get_sites() == []
    assert [_bearer(call.request) for call in route.calls] == [ACCESS1, ACCESS2]
    assert api["refresh"].call_count == 1
    assert ledger.counts_last_hour()["get"] == 2


async def test_second_401_raises(rest: CloudRestClient, api: respx.MockRouter) -> None:
    route = api.get("/v3/sites/").respond(401)
    with pytest.raises(AuthenticationError):
        await rest.get_sites()
    assert route.call_count == 2
    assert api["refresh"].call_count == 1


async def test_429(rest: CloudRestClient, api: respx.MockRouter) -> None:
    api.get("/v3/sites/").respond(429, headers={"Retry-After": "12"})
    with pytest.raises(RateLimitedError) as err:
        await rest.get_sites()
    assert err.value.retry_after == 12.0


async def test_error_does_not_echo_body(rest: CloudRestClient, api: respx.MockRouter) -> None:
    api.get("/v3/devices/S1/status").respond(500, json={"cryptoSerial": CRYPTO})
    with pytest.raises(CloudError) as err:
        await rest.get_device_status("S1")
    assert "500" in str(err.value)
    assert CRYPTO not in str(err.value)


async def test_transport_error(rest: CloudRestClient, api: respx.MockRouter) -> None:
    api.get("/v3/sites/").mock(side_effect=httpx.ConnectError("down"))
    with pytest.raises(CloudError):
        await rest.get_sites()


async def test_unbound_tokens(ledger: CloudCallLedger, clock: FakeClock) -> None:
    with pytest.raises(AuthenticationError):
        await CloudRestClient(httpx.AsyncClient, ledger, clock).get_sites()


async def test_low_headroom_refuses_non_essential(
    rest: CloudRestClient, api: respx.MockRouter, ledger: CloudCallLedger
) -> None:
    sites = api.get("/v3/sites/").respond(json=[], headers={"x-ratelimit-remaining": "5"})
    send = api.post("/v3/devices/send-command").respond(json={})
    await rest.get_sites()
    with pytest.raises(RateLimitedError):
        await rest.get_sites()
    await rest.send_command({"deviceSerial": "S1", "commands": {"power": 0}})
    assert sites.call_count == 1
    assert send.call_count == 1
    assert ledger.remaining == 5


async def test_no_secrets_in_debug_logs(
    rest: CloudRestClient, api: respx.MockRouter, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    status = {"cryptoSerial": CRYPTO, "password": ADAPTER_PASSWORD, "roomTempOffset": 1}
    api.get("/v3/devices/S1/status").respond(json=status)
    api.get("/v3/sites/").mock(side_effect=[httpx.Response(401), httpx.Response(200, json=[])])
    api.post("/v3/devices/send-command").respond(500, json={"password": ADAPTER_PASSWORD})
    await rest.get_device_status("S1")
    await rest.get_sites()
    with pytest.raises(CloudError):
        await rest.send_command({"deviceSerial": "S1", "commands": {"password": PASSWORD}})
    assert "/v3/devices/S1/status" in caplog.text
    for secret in SECRETS:
        assert secret not in caplog.text


async def test_prebuilt_client_is_used_and_not_closed(
    ledger: CloudCallLedger, clock: FakeClock, api: respx.MockRouter
) -> None:
    http = httpx.AsyncClient()
    client = CloudRestClient(http, ledger, clock)
    try:
        info = await client.login(USERNAME, PASSWORD)
        assert info.access == ACCESS1
        await client.async_close()
        assert not http.is_closed
    finally:
        await http.aclose()


async def test_factory_client_is_closed(
    ledger: CloudCallLedger, clock: FakeClock, api: respx.MockRouter
) -> None:
    made: list[httpx.AsyncClient] = []

    def factory() -> httpx.AsyncClient:
        made.append(httpx.AsyncClient())
        return made[0]

    client = CloudRestClient(factory, ledger, clock)
    await client.login(USERNAME, PASSWORD)
    await client.async_close()
    assert made[0].is_closed


@pytest.mark.parametrize("payload", ["echoed-private-value", {"message": "echoed-private-value"}])
@pytest.mark.parametrize("status", [401, 403, 500])
async def test_error_logs_omit_response_text(
    rest: CloudRestClient,
    api: respx.MockRouter,
    caplog: pytest.LogCaptureFixture,
    payload: object,
    status: int,
) -> None:
    caplog.set_level(logging.DEBUG)
    api.get("/v3/sites/").respond(status, json=payload)
    with pytest.raises(CloudError):
        await rest.get_sites()
    assert "echoed-private-value" not in caplog.text
