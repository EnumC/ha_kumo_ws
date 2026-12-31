"""The config entry stores Kumo's refresh token instead of the account password."""

import base64
import json
import time
from collections.abc import Iterator
from unittest.mock import patch

import httpx2 as httpx
import pytest
from homeassistant.config_entries import SOURCE_REAUTH, SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.diagnostics import async_get_config_entry_diagnostics

PACKAGE = "custom_components.ha_kumo_ws"
USER = "user@example.com"
YEAR = 365 * 86400


def _jwt(name: str, lifetime: float) -> str:
    def part(obj: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part({'exp': time.time() + lifetime, 'sub': name})}.sig"


class FakeKumo:
    """Kumo Cloud with one site and no units; every login and refresh rotates the token."""

    def __init__(self) -> None:
        self.issued: list[str] = []
        self.paths: list[str] = []
        self.reject_refresh = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.paths.append(path)
        if path == "/v3/login":
            if json.loads(request.content)["password"] != "pw":
                return httpx.Response(403, json={"message": "bad login"})
            return httpx.Response(200, json={"token": self._pair()})
        if path == "/v3/refresh":
            if self.reject_refresh:
                return httpx.Response(401)
            return httpx.Response(200, json=self._pair())
        if path == "/v3/sites/":
            return httpx.Response(200, json=[{"id": "site1", "name": "Home"}])
        return httpx.Response(200, json=[])

    def _pair(self) -> dict[str, str]:
        self.issued.append(_jwt(f"refresh{len(self.issued)}", YEAR))
        return {"access": _jwt("access", 1200), "refresh": self.issued[-1]}


@pytest.fixture(autouse=True)
def _custom_integration(enable_custom_integrations: None) -> None:
    """Let Home Assistant load the integration from custom_components."""


@pytest.fixture
def kumo() -> Iterator[FakeKumo]:
    fake = FakeKumo()
    client = httpx.AsyncClient(transport=httpx.MockTransport(fake.handle))
    with (
        patch(f"{PACKAGE}.config_flow.get_async_client", return_value=client),
        patch(f"{PACKAGE}.hub.get_async_client", return_value=client),
    ):
        yield fake


def _entry(hass: HomeAssistant, method: str = "cloud_ws", **login: str) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        unique_id=USER,
        data={"setup_method": method, "username": USER, "site_ids": ["site1"], **login},
    )
    entry.add_to_hass(hass)
    return entry


async def test_existing_entry_drops_the_password(hass: HomeAssistant, kumo: FakeKumo) -> None:
    entry = _entry(hass, password="pw")
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert "password" not in entry.data
    assert entry.data["refresh_token"] == kumo.issued[-1]
    assert kumo.paths.count("/v3/login") == 1


async def test_restart_uses_only_the_token(hass: HomeAssistant, kumo: FakeKumo) -> None:
    stored = _jwt("stored", YEAR)
    entry = _entry(hass, refresh_token=stored)
    assert await hass.config_entries.async_setup(entry.entry_id)
    assert "/v3/login" not in kumo.paths
    assert entry.data["refresh_token"] == kumo.issued[-1] != stored


async def test_rejected_token_starts_reauth(hass: HomeAssistant, kumo: FakeKumo) -> None:
    kumo.reject_refresh = True
    entry = _entry(hass, refresh_token=_jwt("stored", YEAR))
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_reauth_stores_the_token(hass: HomeAssistant, kumo: FakeKumo) -> None:
    old = _jwt("stored", -60)
    entry = _entry(hass, refresh_token=old)
    flow = await entry.start_reauth_flow(hass)

    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"password": "wrong"})
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data["refresh_token"] == old

    result = await hass.config_entries.flow.async_configure(flow["flow_id"], {"password": "pw"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert "password" not in entry.data
    assert entry.data["refresh_token"] == kumo.issued[-1]


async def test_reconfigure_stores_the_token(hass: HomeAssistant, kumo: FakeKumo) -> None:
    entry = _entry(hass, method="local_backup")
    flow = await entry.start_reconfigure_flow(hass)
    with patch(f"{PACKAGE}.async_setup_entry", return_value=True):
        result = await hass.config_entries.flow.async_configure(
            flow["flow_id"], {"username": USER, "password": "pw"}
        )
        await hass.async_block_till_done()
    assert result["reason"] == "reconfigure_successful"
    assert "password" not in entry.data
    assert entry.data["refresh_token"] == kumo.issued[-1]


async def test_diagnostics_redact_the_token(hass: HomeAssistant, kumo: FakeKumo) -> None:
    entry = _entry(hass, refresh_token=_jwt("stored", YEAR))
    assert await hass.config_entries.async_setup(entry.entry_id)
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["entry"]["data"]["refresh_token"] == "**REDACTED**"
    assert entry.data["refresh_token"] not in json.dumps(diagnostics, default=str)


async def test_setup_never_stores_the_password(hass: HomeAssistant, kumo: FakeKumo) -> None:
    flows = hass.config_entries.flow
    result = await flows.async_init(DOMAIN, context={"source": SOURCE_USER})
    result = await flows.async_configure(result["flow_id"], {"next_step_id": "cloud_ws"})
    result = await flows.async_configure(result["flow_id"], {"username": USER, "password": "pw"})
    with patch(f"{PACKAGE}.async_setup_entry", return_value=True):
        for _ in range(4):  # the remaining steps all have defaults
            if result["type"] is not FlowResultType.FORM:
                break
            result = await flows.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert "password" not in result["data"]
    assert result["data"]["refresh_token"] == kumo.issued[-1]
