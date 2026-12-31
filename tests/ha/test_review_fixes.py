"""Hub lifecycle and authentication regressions."""

import asyncio
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.ha_kumo_ws import hub as hub_module
from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.coordinator import KumoDevice
from custom_components.ha_kumo_ws.pykumo2.domain.enums import LinkState

from .conftest import (
    SERIAL,
    SERIAL2,
    USERNAME,
    Fakes,
    cloud_fetch_entry,
    heat_status,
    seed_store,
    setup_entry,
    unit,
    zone,
)
from .test_options_flow import _goto


async def test_stop_drains_inventory_before_close(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_fetch_entry()
    await setup_entry(hass, entry)
    hub = entry.runtime_data
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def inventory() -> dict[str, Any]:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cancelled.set()
        return {"new": (KumoDevice(serial="new", name="New"), {})}

    async def close() -> None:
        assert cancelled.is_set()

    with (
        patch.object(hub, "_async_cloud_inventory", inventory),
        patch.object(hub.cloud, "async_close", close),
    ):
        task = asyncio.create_task(hub.async_refresh_inventory())
        await started.wait()
        await hub.async_stop()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert "new" not in hub.devices
    assert not hub._tasks
    await hub.async_refresh_inventory()
    work = AsyncMock()
    hub._spawn(work(), "late")
    work.assert_not_awaited()


async def test_options_refresh_is_drained_on_stop(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_fetch_entry()
    await setup_entry(hass, entry)
    hub = entry.runtime_data
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def refresh(*_: Any, **kwargs: Any) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            cancelled.set()

    with patch.object(hub.credentials, "async_request_refresh", refresh):
        result = await _goto(hass, entry, "credentials", "refresh_from_cloud")
        await started.wait()
        assert hub._tasks
        await hub.async_stop()
        assert cancelled.is_set()
        result = await hass.config_entries.options.async_configure(result["flow_id"])
        assert result["step_id"] == "refresh_result"
        assert result["description_placeholders"]["error"] == "cancelled"


@pytest.mark.parametrize(
    ("state", "required"),
    [
        (LinkState.LOCAL_OK, False),
        (LinkState.CLOUD_FALLBACK, False),
        (LinkState.ADDRESS_LOST, False),
        (LinkState.AUTH_STALE, True),
    ],
)
async def test_cloud_auth_is_per_unit(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    state: LinkState,
    required: bool,
) -> None:
    seed_store(hass_storage, USERNAME, unit())
    entry = cloud_fetch_entry()
    await setup_entry(hass, entry)
    hub = entry.runtime_data
    hub.links[SERIAL]._set_state(state)
    hub.devices["missing"] = KumoDevice(serial="missing", name="Missing")
    hub.tokens._login_error = hub_module.AuthenticationError("rejected")
    with pytest.raises(ConfigEntryAuthFailed):
        hub.async_check_cloud_auth("missing")
    if required:
        with pytest.raises(ConfigEntryAuthFailed):
            hub.async_check_cloud_auth(SERIAL)
    else:
        hub.async_check_cloud_auth(SERIAL)
        issue = ir.async_get(hass).async_get_issue(DOMAIN, f"cloud_auth_failed_{entry.entry_id}")
        assert issue is not None


async def test_rejected_login_keeps_local_unit_polling(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    seed_store(hass_storage, USERNAME, unit())
    fakes.rest.zones["site1"] = [zone(SERIAL, "Redacted C"), zone(SERIAL2, "Redacted D")]
    fakes.local.status[SERIAL] = heat_status()
    entry = cloud_fetch_entry()
    await setup_entry(hass, entry)
    hub = entry.runtime_data
    local, cloud = hub.coordinators[SERIAL], hub.coordinators[SERIAL2]
    assert local.link_is_local and not cloud.link_is_local
    hub.tokens._login_error = hub_module.AuthenticationError("rejected")

    for _ in range(2):
        fetches = len(fakes.local.fetches)
        fakes.clock.advance(hub.poll_interval.total_seconds())
        freezer.tick(hub.poll_interval)
        async_fire_time_changed(hass)
        await hass.async_block_till_done()
        assert len(fakes.local.fetches) > fetches

    assert local.last_update_success
    state = hass.states.get("climate.redacted_c")
    assert state is not None and state.state == "heat"
    assert not cloud.last_update_success
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == ["reauth"]
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"cloud_auth_failed_{entry.entry_id}")
    assert issue is not None


async def test_unexpected_start_error_stops_hub(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    seed_store(hass_storage, USERNAME, unit())
    stopped: list[hub_module.KumoHub] = []
    real_stop = hub_module.KumoHub.async_stop

    async def stop(self: hub_module.KumoHub) -> None:
        stopped.append(self)
        await real_stop(self)

    with (
        patch.object(
            hub_module.CredentialService,
            "async_load",
            AsyncMock(side_effect=ValueError("unsupported_version")),
        ),
        patch.object(hub_module.KumoHub, "async_stop", stop),
    ):
        entry = cloud_fetch_entry()
        await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(stopped) == 1 and stopped[0]._stopping
    assert fakes.local.closed and fakes.socket.closed


async def test_platform_setup_error_stops_hub(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    seed_store(hass_storage, USERNAME, unit())
    with patch.object(
        hass.config_entries,
        "async_forward_entry_setups",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        entry = cloud_fetch_entry()
        await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    hub = entry.runtime_data
    assert hub._stopping and not hub._tasks
    assert fakes.local.closed and fakes.socket.closed
