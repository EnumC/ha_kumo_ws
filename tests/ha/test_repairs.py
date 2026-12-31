"""Repair issues raised from link state."""

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.pykumo2.domain.enums import LinkState
from custom_components.ha_kumo_ws.repairs import (
    ISSUE_REMOTE_TEMP_LOST,
    async_clear_unit_issue,
    async_raise_unit_issue,
)

from .conftest import (
    SERIAL,
    Fakes,
    cloud_fetch_entry,
    cloud_ws_entry,
    seed_store,
    setup_entry,
    setup_local,
    unit,
)

ISSUE_ID = f"local_auth_stale_{SERIAL}"


def _issue(hass: HomeAssistant, issue_id: str) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, issue_id)


async def test_local_auth_stale_created_and_cleared(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    assert _issue(hass, ISSUE_ID) is None
    coordinator.link._set_state(LinkState.AUTH_STALE)
    await hass.async_block_till_done()
    issue = _issue(hass, ISSUE_ID)
    assert issue is not None
    assert issue.translation_key == "local_auth_stale"
    assert issue.translation_placeholders == {"name": "Redacted A"}
    assert not issue.is_fixable

    coordinator.link._set_state(LinkState.LOCAL_OK)
    await hass.async_block_till_done()
    assert _issue(hass, ISSUE_ID) is None


async def test_issue_removed_on_unload(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    coordinator.link._set_state(LinkState.AUTH_STALE)
    await hass.async_block_till_done()
    assert _issue(hass, ISSUE_ID) is not None
    await hass.config_entries.async_unload(coordinator.config_entry.entry_id)
    assert _issue(hass, ISSUE_ID) is None


async def test_no_issue_when_cloud_available(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    seed_store(hass_storage, "redacted@example.com", unit())
    entry = cloud_fetch_entry()
    await setup_entry(hass, entry)
    entry.runtime_data.links[SERIAL]._set_state(LinkState.AUTH_STALE)
    await hass.async_block_till_done()
    assert _issue(hass, ISSUE_ID) is None


async def test_cloud_ws_has_no_watcher(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    assert _issue(hass, ISSUE_ID) is None


async def test_remote_temp_issue_helpers(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    async_raise_unit_issue(hass, ISSUE_REMOTE_TEMP_LOST, coordinator)
    issue = _issue(hass, f"{ISSUE_REMOTE_TEMP_LOST}_{SERIAL}")
    assert issue is not None and issue.translation_placeholders == {"name": "Redacted A"}
    async_clear_unit_issue(hass, ISSUE_REMOTE_TEMP_LOST, SERIAL)
    assert _issue(hass, f"{ISSUE_REMOTE_TEMP_LOST}_{SERIAL}") is None
