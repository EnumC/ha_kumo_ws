"""Setup, unload, migration and config flow."""

from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws.const import (
    CONF_CONNECTION_MODE,
    CONF_REFRESH_ON_CONNECT,
    CONF_SETUP_METHOD,
    CONF_SITE_IDS,
    DEFAULT_OPTIONS,
    DOMAIN,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import LinkState
from custom_components.ha_kumo_ws.pykumo2.errors import AuthenticationError, CloudError
from custom_components.ha_kumo_ws.pykumo2.transport import LeaseReason
from custom_components.ha_kumo_ws.storage import storage_key

from .conftest import (
    LOCAL_UNIQUE_ID,
    PASSWORD,
    SERIAL,
    USERNAME,
    Fakes,
    cloud_fetch_entry,
    cloud_ws_entry,
    local_entry,
    seed_store,
    setup_entry,
    unit,
)


async def test_cloud_ws_setup_unload(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    hub = entry.runtime_data
    assert hub.local is None and hub.credentials is None
    assert fakes.local_built == [] and fakes.repos_built == []
    assert storage_key(USERNAME) not in hass_storage
    assert hub.links[SERIAL].state is LinkState.CLOUD_ONLY
    assert fakes.socket.acquired == [(SERIAL, str(LeaseReason.CLOUD_ONLY), ("iuStatus", "profile"))]
    state = hass.states.get("climate.redacted_c")
    assert state is not None and state.state == "heat"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.NOT_LOADED
    assert fakes.socket.closed


async def test_cloud_ws_commands_use_rest(hass: HomeAssistant, fakes: Fakes) -> None:
    await setup_entry(hass, cloud_ws_entry())
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.redacted_c", "temperature": 22.5},
        blocking=True,
    )
    assert len(fakes.rest.sent) == 1
    body = fakes.rest.sent[0]
    assert body["deviceSerial"] == SERIAL
    assert body["commands"] == {"operationMode": "heat", "spHeat": 22.5}
    assert None not in body["commands"].values()


async def test_cloud_ws_login_rejected_starts_reauth(hass: HomeAssistant, fakes: Fakes) -> None:
    fakes.rest.login_error = AuthenticationError("bad password")
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert [f["context"]["source"] for f in flows] == ["reauth"]


async def test_cloud_ws_cloud_down_is_not_ready(hass: HomeAssistant, fakes: Fakes) -> None:
    async def fail(site_id: str) -> list[dict[str, Any]]:
        raise CloudError("down")

    fakes.rest.get_zones = fail  # type: ignore[method-assign]
    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.SETUP_RETRY


async def test_local_backup_setup_unload(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    seed_store(hass_storage, LOCAL_UNIQUE_ID, unit(), meta={SERIAL: {"name": "Redacted A"}})
    fakes.local.status[SERIAL] = {"power": True, "room_temp": 19.0}
    entry = local_entry()
    await setup_entry(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    hub = entry.runtime_data
    assert hub.rest is None and hub.cloud is None
    assert fakes.rest.logins == 0
    assert fakes.local.has_unit(SERIAL)
    assert hub.links[SERIAL].state is LinkState.LOCAL_OK
    assert "status" in fakes.local.fetches[0]
    state = hass.states.get("climate.redacted_a")
    assert state is not None and state.attributes["current_temperature"] == 19.0
    assert hass.states.get("sensor.cloud_calls_last_hour") is None

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert fakes.local.closed


async def test_local_backup_without_units_loads_empty(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = local_entry()
    await setup_entry(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.coordinators == {}


async def test_cloud_fetch_setup_unload(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    key = seed_store(hass_storage, USERNAME, unit())
    fakes.local.status[SERIAL] = {"room_temp": 18.5}
    entry = cloud_fetch_entry()
    await setup_entry(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    hub = entry.runtime_data
    assert hub.links[SERIAL].state is LinkState.LOCAL_OK
    state = hass.states.get("climate.redacted_c")
    assert state is not None and state.attributes["current_temperature"] == 18.5
    # Inventory metadata is cached for offline starts.
    await hass.async_block_till_done()
    assert hass_storage[key]["data"]["meta"][SERIAL]["name"] == "Redacted C"

    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert fakes.local.closed and fakes.socket.closed


async def test_cloud_fetch_login_rejected_starts_local_units(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    seed_store(hass_storage, USERNAME, unit(), meta={SERIAL: {"name": "Redacted B"}})
    fakes.rest.login_error = AuthenticationError("bad password")
    entry = cloud_fetch_entry()
    await setup_entry(hass, entry)

    assert entry.state is ConfigEntryState.LOADED
    assert hass.states.get("climate.redacted_b") is not None
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"cloud_auth_failed_{entry.entry_id}")
    assert issue is not None


async def test_remove_entry_deletes_store(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    key = seed_store(hass_storage, LOCAL_UNIQUE_ID, unit())
    entry = local_entry()
    await setup_entry(hass, entry)
    await hass.config_entries.async_remove(entry.entry_id)
    await hass.async_block_till_done()
    assert key not in hass_storage


async def test_migrate_v1_to_v2(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        unique_id=USERNAME,
        data={
            CONF_USERNAME: USERNAME,
            CONF_PASSWORD: PASSWORD,
            CONF_SITE_IDS: ["site1"],
            CONF_REFRESH_ON_CONNECT: False,
        },
    )
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    old_rssi = registry.async_get_or_create(
        "sensor", DOMAIN, f"mitsubishi_comfort_{SERIAL}_RSSI", config_entry=entry
    )
    old_code = registry.async_get_or_create(
        "sensor", DOMAIN, f"mitsubishi_comfort_{SERIAL}_Two-Figures Code", config_entry=entry
    )
    climate = registry.async_get_or_create(
        "climate", DOMAIN, f"mitsubishi_comfort_{SERIAL}", config_entry=entry
    )

    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert (entry.version, entry.minor_version) == (2, 1)
    assert entry.data == {
        CONF_SETUP_METHOD: "cloud_ws",
        CONF_USERNAME: USERNAME,
        CONF_PASSWORD: PASSWORD,
        CONF_SITE_IDS: ["site1"],
    }
    assert entry.options == {
        **DEFAULT_OPTIONS,
        CONF_CONNECTION_MODE: "cloud_only",
        CONF_REFRESH_ON_CONNECT: False,
    }
    rssi = registry.async_get(old_rssi.entity_id)
    code = registry.async_get(old_code.entity_id)
    assert rssi is not None and rssi.unique_id == f"mitsubishi_comfort_{SERIAL}_wifi_rssi"
    assert code is not None and code.unique_id == f"mitsubishi_comfort_{SERIAL}_two_figures_code"
    kept = registry.async_get(climate.entity_id)
    assert kept is not None and kept.unique_id == f"mitsubishi_comfort_{SERIAL}"
    # Entities keep their ids; nothing duplicated.
    assert registry.async_get_entity_id("sensor", DOMAIN, f"mitsubishi_comfort_{SERIAL}_wifi_rssi")
    assert len(er.async_entries_for_config_entry(registry, entry.entry_id)) == len(
        {e.unique_id for e in er.async_entries_for_config_entry(registry, entry.entry_id)}
    )


async def test_migrate_future_version_fails(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = MockConfigEntry(domain=DOMAIN, version=3, data={})
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.MIGRATION_ERROR
