"""Config flow: setup methods, hass-kumo import, dhcp, reauth and reconfigure."""

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.config_entries import (
    SOURCE_DHCP,
    SOURCE_USER,
    ConfigFlowResult,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.dhcp import DhcpServiceInfo
from pytest_homeassistant.common import MockConfigEntry

from custom_components.ha_kumo_ws import config_flow
from custom_components.ha_kumo_ws.config_flow import local_unique_id
from custom_components.ha_kumo_ws.const import (
    CONF_CIDRS,
    CONF_CN105_CODES,
    CONF_CN105_ENABLED,
    CONF_CONNECTION_MODE,
    CONF_SETUP_METHOD,
    CONF_SITE_IDS,
    DOMAIN,
)
from custom_components.ha_kumo_ws.pykumo2.credentials.codec import (
    encode_backup,
    encode_kumo_cache,
)
from custom_components.ha_kumo_ws.pykumo2.errors import AuthenticationError, CloudError
from custom_components.ha_kumo_ws.storage import storage_key

from .conftest import (
    CRYPTO,
    LOCAL_UNIQUE_ID,
    MAC,
    PASSWORD,
    PASSWORD_B64,
    SERIAL,
    SERIAL2,
    USERNAME,
    Fakes,
    cloud_fetch_entry,
    cloud_ws_entry,
    heat_status,
    local_entry,
    seed_store,
    setup_entry,
    unit,
    zone,
)

LOCAL_UID = local_unique_id([SERIAL])
SECRETS = (PASSWORD, PASSWORD_B64, CRYPTO)


class FlowSocket:
    """CloudSocketSession stand-in for the credential fetch."""

    def __init__(self) -> None:
        self.passwords: dict[str, str] = {}
        self.closed = False

    async def request_adapter_status(self, serials: Any, _timeout: float) -> dict[str, str]:
        return {s: self.passwords[s] for s in serials if s in self.passwords}

    async def async_close(self) -> None:
        self.closed = True


@dataclass
class FlowFakes:
    fakes: Fakes
    socket: FlowSocket
    discovered: dict[str, str] = field(default_factory=dict)
    discover_calls: list[tuple[list[str], list[str]]] = field(default_factory=list)
    rest_built: int = 0
    sockets_built: int = 0

    @property
    def rest(self) -> Any:
        return self.fakes.rest


@pytest.fixture
def flow(hass: HomeAssistant, fakes: Fakes, tmp_path: Path) -> Iterator[FlowFakes]:
    """Patch the flow's cloud and discovery seams; config dir is empty."""
    hass.config.config_dir = str(tmp_path)
    result = FlowFakes(fakes, FlowSocket())
    fakes.local.status[SERIAL] = heat_status()

    def rest_factory(_client: Any, ledger: Any, _clock: Any) -> Any:
        result.rest_built += 1
        return fakes.rest.attach(ledger)

    def socket_factory(*_: Any, **__: Any) -> FlowSocket:
        result.sockets_built += 1
        return result.socket

    async def discover(_hass: Any, units: Any, cidrs: Any) -> dict[str, str]:
        result.discover_calls.append((sorted(units), list(cidrs)))
        return dict(result.discovered)

    with (
        patch.object(config_flow, "CloudRestClient", rest_factory),
        patch.object(config_flow, "CloudSocketSession", socket_factory),
        patch.object(config_flow, "async_discover_addresses", discover),
    ):
        yield result


async def _menu(hass: HomeAssistant) -> ConfigFlowResult:
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.MENU
    return result


async def _start(hass: HomeAssistant, option: str) -> ConfigFlowResult:
    result = await _menu(hass)
    return await _next(hass, result, {"next_step_id": option})


async def _next(
    hass: HomeAssistant, result: ConfigFlowResult, user_input: dict[str, Any] | None = None
) -> ConfigFlowResult:
    return await hass.config_entries.flow.async_configure(result["flow_id"], user_input)


async def _progress(hass: HomeAssistant, result: ConfigFlowResult) -> ConfigFlowResult:
    assert result["type"] is FlowResultType.SHOW_PROGRESS, result
    await hass.async_block_till_done()
    return await _next(hass, result)


async def _cn105(
    hass: HomeAssistant, result: ConfigFlowResult, user_input: dict[str, Any] | None = None
) -> ConfigFlowResult:
    assert result["step_id"] == "cn105"
    result = await _next(hass, result, user_input or {CONF_CN105_ENABLED: False})
    return await _control(hass, result)


async def _control(
    hass: HomeAssistant, result: ConfigFlowResult, user_input: dict[str, Any] | None = None
) -> ConfigFlowResult:
    if result["step_id"] == "remote_sensors":
        result = await _next(hass, result, {})
    assert result["step_id"] == "smart_control", result
    return await _next(hass, result, user_input or {})


def _suggested(result: ConfigFlowResult, name: str) -> Any:
    key = next(k for k in result["data_schema"].schema if k == name)
    return (key.description or {}).get("suggested_value")


def _no_secrets(result: ConfigFlowResult) -> None:
    text = json.dumps(result.get("description_placeholders") or {})
    assert not any(secret in text for secret in SECRETS)


def _stored(hass_storage: dict[str, Any], unique_id: str) -> dict[str, Any]:
    units: dict[str, Any] = hass_storage[storage_key(unique_id)]["data"]["units"]
    return units


async def _login(hass: HomeAssistant, result: ConfigFlowResult) -> ConfigFlowResult:
    assert result["step_id"] == "cloud_login"
    result = await _next(hass, result, {CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD})
    assert result["step_id"] == "sites"
    return result


# menu


async def test_menu_has_three_methods(hass: HomeAssistant, flow: FlowFakes) -> None:
    result = await _menu(hass)
    assert result["menu_options"] == ["cloud_ws", "import_backup", "cloud_fetch"]


# method 1


async def test_local_backup_happy_path(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    flow.discovered = {SERIAL: "192.0.2.20"}
    entries_at_save: list[int] = []
    real_save = config_flow.async_save_units

    async def save(*args: Any) -> None:
        entries_at_save.append(len(hass.config_entries.async_entries(DOMAIN)))
        await real_save(*args)

    result = await _start(hass, "import_backup")
    assert result["step_id"] == "import_backup"
    with patch.object(config_flow, "async_save_units", save):
        result = await _next(
            hass,
            result,
            {"backup": encode_backup([unit()]), CONF_CIDRS: ["192.0.2.0/24"]},
        )
        result = await _progress(hass, result)
        assert result["step_id"] == "confirm_addresses"
        assert _suggested(result, SERIAL) == "192.0.2.20"
        row = "| REDACTED_SERIAL_1 | Redacted A | 192.0.2.20 | yes |"
        assert row in result["description_placeholders"]["units"]
        _no_secrets(result)
        result = await _next(hass, result, {SERIAL: "192.0.2.20"})
        result = await _cn105(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {CONF_SETUP_METHOD: "local_backup"}
    assert result["options"][CONF_CONNECTION_MODE] == "local_only"
    assert result["options"][CONF_CIDRS] == ["192.0.2.0/24"]
    assert result["result"].unique_id == LOCAL_UID
    assert flow.discover_calls == [([SERIAL], ["192.0.2.0/24"])]
    # Store written before the entry existed; no cloud objects at all.
    assert entries_at_save == [0]
    stored = _stored(hass_storage, LOCAL_UID)[SERIAL]
    assert stored["address"] == "192.0.2.20" and stored["password"] == PASSWORD_B64
    assert flow.rest_built == 0 and flow.sockets_built == 0
    await hass.async_block_till_done()


async def test_local_backup_accepts_kumo_cache_and_empty_address(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    result = await _start(hass, "import_backup")
    result = await _next(hass, result, {"backup": encode_kumo_cache([unit(address="")])})
    result = await _progress(hass, result)
    assert _suggested(result, SERIAL) == ""
    result = await _next(hass, result, {})
    result = await _cn105(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _stored(hass_storage, LOCAL_UID)[SERIAL]["address"] == ""
    await hass.async_block_till_done()


async def _local_backup_to_cn105(hass: HomeAssistant) -> ConfigFlowResult:
    result = await _start(hass, "import_backup")
    result = await _next(hass, result, {"backup": encode_backup([unit()])})
    result = await _progress(hass, result)
    return await _next(hass, result, {SERIAL: "192.0.2.20"})


async def test_cn105_defaults_off_with_0x03_0x09(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    result = await _local_backup_to_cn105(hass)
    assert result["step_id"] == "cn105"
    defaults = {str(k): k.default() for k in result["data_schema"].schema}
    assert defaults == {CONF_CN105_ENABLED: False, CONF_CN105_CODES: ["3", "9"]}
    result = await _cn105(hass, result, {CONF_CN105_ENABLED: True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_CN105_ENABLED] is True
    assert result["options"][CONF_CN105_CODES] == [3, 9]
    await hass.async_block_till_done()


async def test_cn105_custom_codes(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    result = await _local_backup_to_cn105(hass)
    result = await _cn105(hass, result, {CONF_CN105_ENABLED: True, CONF_CN105_CODES: ["9", "6"]})
    assert result["options"][CONF_CN105_CODES] == [9, 6]
    await hass.async_block_till_done()


async def test_smart_control_defaults_off(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    result = await _local_backup_to_cn105(hass)
    result = await _cn105(hass, result)
    assert result["options"]["fan_park_defaults"] == {"smart_fan": False, "enabled": False}
    await hass.async_block_till_done()


async def test_smart_control_defaults_enabled(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    result = await _local_backup_to_cn105(hass)
    result = await _next(hass, result, {CONF_CN105_ENABLED: False})
    result = await _control(hass, result, {"smart_fan": True, "enabled": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"]["fan_park_defaults"] == {"smart_fan": True, "enabled": True}
    assert result["options"]["fan_park"] == {}
    await hass.async_block_till_done()


async def test_cn105_abandoned_writes_no_store(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    result = await _local_backup_to_cn105(hass)
    assert result["step_id"] == "cn105"
    hass.config_entries.flow.async_abort(result["flow_id"])
    assert storage_key(LOCAL_UID) not in hass_storage


async def test_cn105_skipped_without_usable_credentials(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    result = await _local_backup_to_cn105(hass)
    flow_obj = hass.config_entries.flow._progress[result["flow_id"]]
    flow_obj._units = {}
    result = await flow_obj._async_finish_units()
    assert result["step_id"] == "smart_control"
    result = await flow_obj.async_step_smart_control({})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_CN105_ENABLED] is False
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("backup", "error"),
    [("not json", "invalid_backup"), ("{}", "no_units"), ("[1, 2]", "no_units")],
)
async def test_local_backup_rejects_input(
    hass: HomeAssistant, flow: FlowFakes, backup: str, error: str
) -> None:
    result = await _start(hass, "import_backup")
    result = await _next(hass, result, {"backup": backup})
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": error}


async def test_local_backup_no_usable_units_lists_reasons(
    hass: HomeAssistant, flow: FlowFakes
) -> None:
    table = {SERIAL: {"serial": SERIAL, "password": PASSWORD_B64, "cryptoSerial": ""}}
    result = await _start(hass, "import_backup")
    result = await _next(hass, result, {"backup": json.dumps(table)})
    assert result["errors"] == {"base": "no_units"}
    assert result["description_placeholders"]["skipped"] == f"{SERIAL}: missing_crypto_serial"
    _no_secrets(result)


@pytest.mark.parametrize("cidr", ["10.0.0.0/16", "nonsense"])
async def test_local_backup_invalid_cidr(hass: HomeAssistant, flow: FlowFakes, cidr: str) -> None:
    result = await _start(hass, "import_backup")
    result = await _next(hass, result, {"backup": encode_backup([unit()]), CONF_CIDRS: [cidr]})
    assert result["errors"] == {CONF_CIDRS: "invalid_cidr"}


async def test_local_backup_invalid_ip(hass: HomeAssistant, flow: FlowFakes) -> None:
    result = await _start(hass, "import_backup")
    result = await _next(hass, result, {"backup": encode_backup([unit()])})
    result = await _progress(hass, result)
    result = await _next(hass, result, {SERIAL: "999.1.1.1"})
    assert result["errors"] == {SERIAL: "invalid_ip"}


async def test_local_backup_already_configured(hass: HomeAssistant, flow: FlowFakes) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=LOCAL_UID, data={}).add_to_hass(hass)
    result = await _start(hass, "import_backup")
    result = await _next(hass, result, {"backup": encode_backup([unit()])})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# method 2


async def test_cloud_ws_happy_path(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    result = await _start(hass, "cloud_ws")
    flow.rest.login_error = AuthenticationError("no")
    result = await _next(hass, result, {CONF_USERNAME: USERNAME, CONF_PASSWORD: "wrong"})
    assert result["errors"] == {"base": "invalid_auth"}
    flow.rest.login_error = CloudError("down")
    result = await _next(hass, result, {CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD})
    assert result["errors"] == {"base": "cannot_connect"}
    flow.rest.login_error = None
    result = await _login(hass, result)
    result = await _control(hass, await _next(hass, result, {CONF_SITE_IDS: ["site1"]}))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"] == {
        CONF_SETUP_METHOD: "cloud_ws",
        CONF_USERNAME: USERNAME,
        CONF_PASSWORD: PASSWORD,
        CONF_SITE_IDS: ["site1"],
    }
    assert result["options"][CONF_CONNECTION_MODE] == "cloud_only"
    assert result["result"].unique_id == USERNAME
    await hass.async_block_till_done()
    assert storage_key(USERNAME) not in hass_storage
    assert flow.discover_calls == [] and flow.sockets_built == 0


async def test_cloud_already_configured(hass: HomeAssistant, flow: FlowFakes) -> None:
    MockConfigEntry(domain=DOMAIN, unique_id=USERNAME, data={}).add_to_hass(hass)
    result = await _start(hass, "cloud_ws")
    result = await _next(hass, result, {CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


# method 3


async def test_cloud_fetch_happy_path(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    flow.socket.passwords = {SERIAL: PASSWORD_B64}
    flow.discovered = {SERIAL: "192.0.2.30"}
    result = await _login(hass, await _start(hass, "cloud_fetch"))
    result = await _next(hass, result, {CONF_SITE_IDS: ["site1"]})
    result = await _progress(hass, result)  # fetch
    result = await _progress(hass, result)  # discovery
    assert result["step_id"] == "confirm_addresses"
    result = await _next(hass, result, {SERIAL: "192.0.2.30"})
    result = await _cn105(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SETUP_METHOD] == "cloud_fetch"
    assert result["options"][CONF_CONNECTION_MODE] == "auto"
    stored = _stored(hass_storage, USERNAME)[SERIAL]
    assert stored["source"] == "cloud" and stored["address"] == "192.0.2.30"
    assert flow.socket.closed
    await hass.async_block_till_done()


async def _partial_fetch(hass: HomeAssistant, flow: FlowFakes) -> ConfigFlowResult:
    flow.rest.zones["site1"] = [zone(SERIAL), zone(SERIAL2, name="Redacted B")]
    flow.socket.passwords = {SERIAL: PASSWORD_B64}
    result = await _login(hass, await _start(hass, "cloud_fetch"))
    result = await _next(hass, result, {CONF_SITE_IDS: ["site1"]})
    result = await _progress(hass, result)
    assert result["step_id"] == "fetch_result"
    assert result["errors"] == {}
    assert result["description_placeholders"] == {
        "fetched": "1",
        "missing": f"{SERIAL2} (no_password)",
    }
    return result


async def test_cloud_fetch_partial_retry(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    result = await _partial_fetch(hass, flow)
    flow.socket.passwords[SERIAL2] = PASSWORD_B64
    result = await _next(hass, result, {"action": "retry"})
    result = await _progress(hass, result)
    result = await _progress(hass, result)
    assert result["step_id"] == "confirm_addresses"
    result = await _next(hass, result, {})
    result = await _cn105(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert set(_stored(hass_storage, USERNAME)) == {SERIAL, SERIAL2}
    await hass.async_block_till_done()


async def test_cloud_fetch_partial_continue(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    result = await _partial_fetch(hass, flow)
    result = await _next(hass, result, {"action": "continue"})
    result = await _progress(hass, result)
    result = await _next(hass, result, {})
    result = await _cn105(hass, result)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_CONNECTION_MODE] == "auto"
    # The unit without credentials stays cloud-routed.
    assert set(_stored(hass_storage, USERNAME)) == {SERIAL}
    await hass.async_block_till_done()


async def test_cloud_fetch_partial_abort(hass: HomeAssistant, flow: FlowFakes) -> None:
    result = await _partial_fetch(hass, flow)
    result = await _next(hass, result, {"action": "abort"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "fetch_aborted"


async def test_cloud_fetch_total_failure(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    result = await _login(hass, await _start(hass, "cloud_fetch"))
    with patch.object(
        config_flow.KumoConfigFlow, "_async_fetch_credentials", side_effect=CloudError("down")
    ):
        result = await _next(hass, result, {CONF_SITE_IDS: ["site1"]})
        result = await _progress(hass, result)
    assert result["step_id"] == "fetch_result"
    assert result["errors"] == {"base": "credential_fetch_failed"}
    result = await _control(hass, await _next(hass, result, {"action": "continue"}))
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["data"][CONF_SETUP_METHOD] == "cloud_fetch"
    await hass.async_block_till_done()
    # No credentials; the hub only caches inventory metadata.
    assert _stored(hass_storage, USERNAME) == {}


# dhcp


def _dhcp(mac: str = MAC, ip: str = "192.0.2.99") -> DhcpServiceInfo:
    return DhcpServiceInfo(ip=ip, hostname="kumo", macaddress=mac.replace(":", ""))


async def test_dhcp_updates_loaded_entry(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    seed_store(hass_storage, LOCAL_UNIQUE_ID, unit())
    fakes.local.status[SERIAL] = heat_status()
    entry = local_entry()
    await setup_entry(hass, entry)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=_dhcp()
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    creds = entry.runtime_data.credentials.get(SERIAL)
    assert creds.address == "192.0.2.99" and not creds.address_pinned
    assert _stored(hass_storage, LOCAL_UNIQUE_ID)[SERIAL]["address"] == "192.0.2.99"


async def test_dhcp_updates_unloaded_entry_store(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    seed_store(hass_storage, LOCAL_UNIQUE_ID, unit())
    local_entry().add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=_dhcp()
    )
    assert result["reason"] == "already_configured"
    assert _stored(hass_storage, LOCAL_UNIQUE_ID)[SERIAL]["address"] == "192.0.2.99"


async def test_dhcp_unknown_mac(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    seed_store(hass_storage, LOCAL_UNIQUE_ID, unit())
    local_entry().add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_DHCP}, data=_dhcp(mac="00:11:22:33:44:55")
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "not_kumo_device"
    assert _stored(hass_storage, LOCAL_UNIQUE_ID)[SERIAL]["address"] == "192.0.2.10"


# reauth and reconfigure


async def test_reauth(hass: HomeAssistant, flow: FlowFakes) -> None:
    entry = cloud_ws_entry()
    entry.add_to_hass(hass)
    result = await entry.start_reauth_flow(hass)
    assert result["step_id"] == "reauth_confirm"
    flow.rest.login_error = AuthenticationError("no")
    result = await _next(hass, result, {CONF_PASSWORD: "still-wrong"})
    assert result["errors"] == {"base": "invalid_auth"}
    flow.rest.login_error = None
    result = await _next(hass, result, {CONF_PASSWORD: "new-password"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new-password"
    await hass.async_block_till_done()


async def test_reconfigure_local_backup_adds_login(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    seed_store(hass_storage, LOCAL_UNIQUE_ID, unit())
    entry = local_entry()
    await setup_entry(hass, entry)
    assert not entry.runtime_data.has_cloud
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure_login"
    flow.rest.login_error = AuthenticationError("no")
    result = await _next(hass, result, {CONF_USERNAME: USERNAME, CONF_PASSWORD: "wrong"})
    assert result["errors"] == {"base": "invalid_auth"}
    flow.rest.login_error = None
    result = await _next(hass, result, {CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_SETUP_METHOD] == "local_backup"
    assert entry.data[CONF_USERNAME] == USERNAME and entry.data[CONF_PASSWORD] == PASSWORD
    assert entry.options[CONF_CONNECTION_MODE] == "local_only"
    assert entry.runtime_data.has_cloud


async def test_reconfigure_cloud_ws_imports_backup(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    entry = cloud_ws_entry()
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    assert result["step_id"] == "reconfigure_import"
    result = await _next(hass, result, {"backup": encode_backup([unit()])})
    result = await _progress(hass, result)
    result = await _next(hass, result, {SERIAL: "192.0.2.10"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.data[CONF_SETUP_METHOD] == "cloud_fetch"
    assert entry.data[CONF_USERNAME] == USERNAME
    assert entry.options[CONF_CONNECTION_MODE] == "auto"
    assert set(_stored(hass_storage, USERNAME)) == {SERIAL}


async def test_reconfigure_cloud_fetch_wrong_account(hass: HomeAssistant, flow: FlowFakes) -> None:
    entry = cloud_fetch_entry()
    entry.add_to_hass(hass)
    result = await entry.start_reconfigure_flow(hass)
    result = await _next(hass, result, {CONF_USERNAME: "redacted2@example.com", CONF_PASSWORD: "x"})
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"


async def test_menu_ignores_other_kumo_setups(
    hass: HomeAssistant, flow: FlowFakes, tmp_path: Path
) -> None:
    (tmp_path / "kumo_cache.json").write_text(encode_kumo_cache([unit()]))
    MockConfigEntry(
        domain="kumo", data={CONF_USERNAME: USERNAME, CONF_PASSWORD: PASSWORD}
    ).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": SOURCE_USER})
    assert result["menu_options"] == ["cloud_ws", "import_backup", "cloud_fetch"]


# remote_sensors step

ROOM_A = f"Redacted A ({SERIAL})"
ROOM_C = f"Redacted C ({SERIAL})"
ROOM_B = f"Redacted B ({SERIAL2})"


def _fields(result: ConfigFlowResult) -> list[str]:
    return [str(key) for key in result["data_schema"].schema]


async def _cloud_ws_to_sensors(hass: HomeAssistant) -> ConfigFlowResult:
    result = await _login(hass, await _start(hass, "cloud_ws"))
    return await _next(hass, result, {CONF_SITE_IDS: ["site1"]})


async def test_remote_sensors_step_on_the_local_path(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    result = await _local_backup_to_cn105(hass)
    result = await _next(hass, result, {CONF_CN105_ENABLED: False})
    assert result["step_id"] == "remote_sensors"
    assert result["last_step"] is False
    assert _fields(result) == [ROOM_A]
    result = await _next(hass, result, {ROOM_A: "sensor.room"})
    assert result["step_id"] == "smart_control"
    result = await _next(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"]["remote_temp"] == {SERIAL: {"entity_id": "sensor.room"}}
    await hass.async_block_till_done()


async def test_remote_sensors_step_on_the_fetch_path(
    hass: HomeAssistant, flow: FlowFakes, hass_storage: dict[str, Any]
) -> None:
    flow.socket.passwords = {SERIAL: PASSWORD_B64}
    flow.discovered = {SERIAL: "192.0.2.30"}
    result = await _login(hass, await _start(hass, "cloud_fetch"))
    result = await _next(hass, result, {CONF_SITE_IDS: ["site1"]})
    result = await _progress(hass, result)
    result = await _progress(hass, result)
    result = await _next(hass, result, {SERIAL: "192.0.2.30"})
    result = await _next(hass, result, {CONF_CN105_ENABLED: False})
    assert result["step_id"] == "remote_sensors"
    assert len(_fields(result)) == 1 and SERIAL in _fields(result)[0]
    result = await _next(hass, result, {_fields(result)[0]: "sensor.room"})
    result = await _next(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"]["remote_temp"] == {SERIAL: {"entity_id": "sensor.room"}}
    await hass.async_block_till_done()


async def test_remote_sensors_step_on_the_cloud_ws_path_lists_the_zones(
    hass: HomeAssistant, flow: FlowFakes
) -> None:
    flow.rest.zones["site1"] = [zone(SERIAL), zone(SERIAL2, name="Redacted B")]
    result = await _cloud_ws_to_sensors(hass)
    assert result["step_id"] == "remote_sensors"
    assert sorted(_fields(result)) == sorted([ROOM_C, ROOM_B])
    result = await _next(hass, result, {ROOM_B: "sensor.redacted_b"})
    result = await _next(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"]["remote_temp"] == {SERIAL2: {"entity_id": "sensor.redacted_b"}}
    assert flow.rest.closed
    await hass.async_block_till_done()


async def test_remote_sensors_units_left_empty_are_omitted(
    hass: HomeAssistant, flow: FlowFakes
) -> None:
    flow.rest.zones["site1"] = [zone(SERIAL), zone(SERIAL2, name="Redacted B")]
    result = await _cloud_ws_to_sensors(hass)
    result = await _next(hass, result, {ROOM_C: "sensor.redacted_c"})
    result = await _next(hass, result, {})
    assert result["options"]["remote_temp"] == {SERIAL: {"entity_id": "sensor.redacted_c"}}
    await hass.async_block_till_done()


async def test_remote_sensors_none_chosen_stores_an_empty_mapping(
    hass: HomeAssistant, flow: FlowFakes
) -> None:
    result = await _cloud_ws_to_sensors(hass)
    assert result["step_id"] == "remote_sensors"
    result = await _next(hass, result, {})
    result = await _next(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"]["remote_temp"] == {}
    await hass.async_block_till_done()


async def test_remote_sensors_skipped_when_no_units_can_be_listed(
    hass: HomeAssistant, flow: FlowFakes
) -> None:
    flow.rest.zones["site1"] = []
    result = await _cloud_ws_to_sensors(hass)
    assert result["step_id"] == "smart_control"
    result = await _next(hass, result, {})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"]["remote_temp"] == {}
    await hass.async_block_till_done()


async def test_remote_sensors_skipped_when_listing_fails(
    hass: HomeAssistant, flow: FlowFakes
) -> None:
    result = await _login(hass, await _start(hass, "cloud_ws"))

    async def fail(_site: str) -> list[dict[str, Any]]:
        raise CloudError("down")

    flow.rest.get_zones = fail  # type: ignore[method-assign]
    result = await _next(hass, result, {CONF_SITE_IDS: ["site1"]})
    assert result["step_id"] == "smart_control"
    await hass.async_block_till_done()
