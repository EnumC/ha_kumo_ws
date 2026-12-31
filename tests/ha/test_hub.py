"""Hub follow-ups: startup credential fetch and socket options."""

from typing import Any
from unittest.mock import AsyncMock, patch

from homeassistant.core import HomeAssistant

from custom_components.ha_kumo_ws import hub as hub_module
from custom_components.ha_kumo_ws.const import CONF_CONNECTION_MODE, CONF_REFRESH_ON_CONNECT
from custom_components.ha_kumo_ws.pykumo2.credentials.service import (
    CredentialService,
    RefreshResult,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import LinkState

from .conftest import SERIAL, USERNAME, Fakes, cloud_fetch_entry, seed_store, setup_entry, unit


async def test_cloud_fetch_requests_missing_credentials_once(
    hass: HomeAssistant, fakes: Fakes
) -> None:
    refresh = AsyncMock(return_value=RefreshResult(missing={SERIAL: "no_password"}))
    with patch.object(CredentialService, "async_request_refresh", refresh):
        entry = cloud_fetch_entry()
        await setup_entry(hass, entry)
    refresh.assert_awaited_once_with([SERIAL], reason="missing")
    # Without credentials the unit stays cloud-routed.
    assert entry.runtime_data.links[SERIAL].state is not LinkState.LOCAL_OK


async def test_no_fetch_when_credentials_present_or_local_only(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    refresh = AsyncMock(return_value=RefreshResult())
    with patch.object(CredentialService, "async_request_refresh", refresh):
        seed_store(hass_storage, USERNAME, unit())
        await setup_entry(hass, cloud_fetch_entry())
    refresh.assert_not_awaited()


async def test_no_fetch_in_local_only(hass: HomeAssistant, fakes: Fakes) -> None:
    refresh = AsyncMock(return_value=RefreshResult())
    with patch.object(CredentialService, "async_request_refresh", refresh):
        await setup_entry(hass, cloud_fetch_entry(**{CONF_CONNECTION_MODE: "local_only"}))
    refresh.assert_not_awaited()


async def test_refresh_on_connect_reaches_socket(hass: HomeAssistant, fakes: Fakes) -> None:
    calls: list[dict[str, Any]] = []

    def socket_factory(*_: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return fakes.socket

    with patch.object(hub_module, "CloudSocketSession", socket_factory):
        await setup_entry(hass, cloud_fetch_entry(**{CONF_REFRESH_ON_CONNECT: False}))
    assert calls[0]["refresh_on_connect"] is False


async def test_discover_addresses_probes_then_scans(hass: HomeAssistant) -> None:
    from custom_components.ha_kumo_ws import adapters

    known, lost = unit("A", address="192.0.2.5"), unit("B", address="192.0.2.9")
    scanned: list[list[str]] = []

    async def probe(address: str, _unit: Any) -> bool:
        return address == "192.0.2.5"

    async def scan(cidrs: Any) -> list[str]:
        scanned.append(list(cidrs))
        return ["192.0.2.5", "192.0.2.6"]

    async def match(ips: Any, units: Any) -> dict[str, str]:
        assert list(ips) == ["192.0.2.6"] and list(units) == ["B"]
        return {"B": "192.0.2.6"}

    with (
        patch.object(adapters.discovery, "signed_probe", probe),
        patch.object(adapters.discovery, "fingerprint_scan", scan),
        patch.object(adapters.discovery, "match_units", match),
    ):
        found = await adapters.async_discover_addresses(hass, {"A": known, "B": lost}, ["x"])
    assert found == {"A": "192.0.2.5", "B": "192.0.2.6"}
    assert scanned == [["x"]]
