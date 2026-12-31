"""RemoteTempFeeder: conversion, debounce, heartbeat, source management and restore."""

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN, UnitOfTemperature
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import issue_registry as ir
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.ha_kumo_ws.const import DEFAULT_RT_LOST_AFTER, DOMAIN
from custom_components.ha_kumo_ws.coordinator import KumoDeviceCoordinator
from custom_components.ha_kumo_ws.pykumo2.domain.commands import InjectRoomTemp, SetTempSource
from custom_components.ha_kumo_ws.pykumo2.domain.enums import LinkState, TempSource
from custom_components.ha_kumo_ws.pykumo2.domain.state import StatePatch
from custom_components.ha_kumo_ws.pykumo2.errors import LocalConnectionError
from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind
from custom_components.ha_kumo_ws.remote_temp import (
    DEBOUNCE_S,
    RESTORE_RETRY_S,
    RemoteTempFeeder,
    async_longest_report_gap,
    async_remove_sources,
    auto_stale_after,
    longest_report_gap,
    state_celsius,
)

from .conftest import (
    LOCAL_UNIQUE_ID,
    SERIAL,
    Fakes,
    cloud_ws_entry,
    heat_status,
    local_entry,
    seed_store,
    setup_entry,
    setup_local,
    unit,
)

SOURCE = "sensor.room"
ISSUE_ID = f"remote_temp_source_lost_{SERIAL}"
F = UnitOfTemperature.FAHRENHEIT
C = UnitOfTemperature.CELSIUS
LOST_AFTER_S = DEFAULT_RT_LOST_AFTER


def _set(hass: HomeAssistant, value: str, unit: str = C) -> None:
    hass.states.async_set(SOURCE, value, {"unit_of_measurement": unit})


def _mapping(**values: Any) -> dict[str, Any]:
    return {SERIAL: {"entity_id": SOURCE, "interval": 20, "manage_source": True, **values}}


def _sent(fakes: Fakes) -> list[Any]:
    return [
        cmd
        for serial, cmd in fakes.local.executed
        if serial == SERIAL and isinstance(cmd, InjectRoomTemp | SetTempSource)
    ]


def _injects(fakes: Fakes) -> list[float]:
    return [cmd.celsius for cmd in _sent(fakes) if isinstance(cmd, InjectRoomTemp)]


def _feeder(coordinator: KumoDeviceCoordinator) -> RemoteTempFeeder:
    return coordinator.hub.feeders[SERIAL]


def _issue(hass: HomeAssistant) -> ir.IssueEntry | None:
    return ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID)


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, seconds: float) -> None:
    freezer.tick(timedelta(seconds=seconds))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _setup(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any], **mapping: Any
) -> KumoDeviceCoordinator:
    """Unit with an unknown tempSource, so restores fall back to returnair."""
    return await setup_local(hass, fakes, hass_storage, remote_temp=_mapping(**mapping))


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        ("70", F, pytest.approx(21.111, abs=1e-3)),
        ("21.5", C, 21.5),
        ("21.5", "C", 21.5),
        ("68", "F", 20.0),
        ("294.15", UnitOfTemperature.KELVIN, pytest.approx(21.0)),
        ("abc", C, None),
        ("nan", C, None),
        ("21", "%", None),
        (STATE_UNAVAILABLE, C, None),
        (STATE_UNKNOWN, C, None),
    ],
)
def test_state_celsius(value: str, unit: str, expected: Any) -> None:
    assert state_celsius(State(SOURCE, value, {"unit_of_measurement": unit})) == expected


def test_state_celsius_missing() -> None:
    assert state_celsius(None) is None


async def test_start_sets_api_and_injects_fahrenheit(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "70", F)
    fakes.local.status[SERIAL] = heat_status(temp_source=TempSource.SENSOR0)
    coordinator = await setup_local(hass, fakes, hass_storage, remote_temp=_mapping())
    await hass.async_block_till_done()
    assert _sent(fakes) == [SetTempSource(TempSource.API), InjectRoomTemp(21.1)]
    assert _feeder(coordinator).managed


async def test_debounce_coalesces_changes(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _set(hass, "20")
    await _setup(hass, fakes, hass_storage)
    await hass.async_block_till_done()
    assert _injects(fakes) == [20.0]
    _set(hass, "21")
    await _tick(hass, freezer, 2)
    _set(hass, "22")
    await _tick(hass, freezer, 2)
    assert _injects(fakes) == [20.0]
    await _tick(hass, freezer, DEBOUNCE_S - 4 + 0.1)
    assert _injects(fakes) == [20.0, 22.0]


async def test_heartbeat_reinjects(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _set(hass, "20.5")
    await _setup(hass, fakes, hass_storage, interval=10)
    await hass.async_block_till_done()
    await _tick(hass, freezer, 10)
    await _tick(hass, freezer, 10)
    assert _injects(fakes) == [20.5, 20.5, 20.5]
    # tempSource is switched once.
    assert _sent(fakes).count(SetTempSource(TempSource.API)) == 1


async def test_ignores_unusable_states(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _set(hass, "20")
    await _setup(hass, fakes, hass_storage)
    await hass.async_block_till_done()
    for value in ("abc", STATE_UNKNOWN, STATE_UNAVAILABLE):
        _set(hass, value)
        await _tick(hass, freezer, DEBOUNCE_S + 1)
    await _tick(hass, freezer, 20)
    assert _injects(fakes) == [20.0]


async def test_unavailable_restores_and_raises_issue(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _set(hass, "20")
    coordinator = await _setup(hass, fakes, hass_storage)
    await hass.async_block_till_done()
    _set(hass, STATE_UNAVAILABLE)
    await _tick(hass, freezer, LOST_AFTER_S - 1)
    assert _issue(hass) is None
    await _tick(hass, freezer, 2)
    issue = _issue(hass)
    assert issue is not None and issue.translation_placeholders == {"name": "Redacted A"}
    assert _sent(fakes)[-1] == SetTempSource(TempSource.RETURNAIR)
    assert not _feeder(coordinator).managed

    # Recovery clears the issue and resumes with tempSource=api.
    _set(hass, "21")
    await hass.async_block_till_done()
    assert _issue(hass) is None
    await _tick(hass, freezer, DEBOUNCE_S + 0.1)
    assert _sent(fakes)[-2:] == [SetTempSource(TempSource.API), InjectRoomTemp(21.0)]
    assert _feeder(coordinator).managed


async def test_lost_after_option(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _set(hass, "20")
    await _setup(hass, fakes, hass_storage, lost_after=120)
    await hass.async_block_till_done()
    _set(hass, STATE_UNAVAILABLE)
    await _tick(hass, freezer, 119)
    assert _issue(hass) is None
    await _tick(hass, freezer, 2)
    assert _issue(hass) is not None
    assert _sent(fakes)[-1] == SetTempSource(TempSource.RETURNAIR)


async def test_restores_previous_source_on_unload(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "20")
    coordinator = await setup_local(hass, fakes, hass_storage)
    entry = coordinator.config_entry
    fakes.local.status[SERIAL] = heat_status(temp_source=TempSource.SENSOR0)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "remote_temp": _mapping()}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _sent(fakes) == [SetTempSource(TempSource.API), InjectRoomTemp(20.0)]
    hub = entry.runtime_data
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _sent(fakes)[-1] == SetTempSource(TempSource.SENSOR0)
    assert hub.feeders == {}


async def test_unload_after_loss_clears_issue(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage, remote_temp=_mapping())
    # The sensor never reported: the loss timer starts at setup, nothing to restore.
    await _tick(hass, freezer, LOST_AFTER_S + 1)
    assert _issue(hass) is not None
    assert _sent(fakes) == []
    assert await hass.config_entries.async_unload(coordinator.config_entry.entry_id)
    await hass.async_block_till_done()
    assert _issue(hass) is None
    assert _sent(fakes) == []


async def test_pauses_while_not_local(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _set(hass, "20")
    coordinator = await _setup(hass, fakes, hass_storage)
    await hass.async_block_till_done()
    feeder = _feeder(coordinator)
    sent = len(_sent(fakes))
    _set(hass, "23")
    # Callbacks are driven directly: a timed poll could move the link back to local.
    for state in (LinkState.ADDRESS_LOST, LinkState.AUTH_STALE, LinkState.CLOUD_FALLBACK):
        coordinator.link._set_state(state)
        feeder._on_heartbeat(None)  # type: ignore[arg-type]
        feeder._on_debounce(None)  # type: ignore[arg-type]
        await hass.async_block_till_done()
        assert len(_sent(fakes)) == sent, state
    _set(hass, "20")
    await hass.async_block_till_done()
    coordinator.link._set_state(LinkState.LOCAL_OK)
    feeder._on_heartbeat(None)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert _injects(fakes)[-1] == 20.0


async def test_failed_restore_retried_on_heartbeat(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "20")
    coordinator = await _setup(hass, fakes, hass_storage)
    await hass.async_block_till_done()
    feeder = _feeder(coordinator)
    assert feeder.managed
    fakes.local.exec_errors = [LocalConnectionError("down")]
    _set(hass, STATE_UNAVAILABLE)
    feeder._on_lost(None)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert feeder.managed
    assert _issue(hass) is not None
    feeder._on_heartbeat(None)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert not feeder.managed
    assert _sent(fakes)[-1] == SetTempSource(TempSource.RETURNAIR)


async def test_manage_source_false_only_injects(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _set(hass, "19")
    coordinator = await _setup(hass, fakes, hass_storage, manage_source=False)
    await hass.async_block_till_done()
    # Injection waits until the unit reports tempSource=api.
    assert _sent(fakes) == []
    fakes.local.status[SERIAL] = heat_status(temp_source=TempSource.API)
    await coordinator.async_refresh()
    _feeder(coordinator)._on_heartbeat(None)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert _sent(fakes) == [InjectRoomTemp(19.0)]
    _set(hass, STATE_UNAVAILABLE)
    await _tick(hass, freezer, LOST_AFTER_S + 1)
    assert _issue(hass) is None
    assert await hass.config_entries.async_unload(coordinator.config_entry.entry_id)
    assert not any(isinstance(cmd, SetTempSource) for cmd in _sent(fakes))


async def test_user_override_pauses_and_resumes(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "20")
    coordinator = await _setup(hass, fakes, hass_storage)
    await hass.async_block_till_done()
    feeder = _feeder(coordinator)
    assert _sent(fakes) == [SetTempSource(TempSource.API), InjectRoomTemp(20.0)]

    await _select(hass, "returnair")
    feeder._on_heartbeat(None)  # type: ignore[arg-type]
    feeder._on_debounce(None)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert _sent(fakes)[2:] == [SetTempSource(TempSource.RETURNAIR)]
    assert not feeder.managed

    await _select(hass, "api")
    feeder._on_heartbeat(None)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert _sent(fakes)[3:] == [SetTempSource(TempSource.API), InjectRoomTemp(20.0)]
    assert feeder.managed


async def test_unit_reset_to_unset_reasserts_api(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "20")
    coordinator = await _setup(hass, fakes, hass_storage)
    await hass.async_block_till_done()
    feeder = _feeder(coordinator)
    assert _sent(fakes) == [SetTempSource(TempSource.API), InjectRoomTemp(20.0)]
    # An adapter reset or reconnect reports unset, which cannot be chosen by a user.
    fakes.clock.advance(600)
    values = {"temp_source": TempSource.UNSET}
    fakes.local.status[SERIAL].update(values)
    coordinator.async_handle_push(StatePatch(TransportKind.LOCAL, values, fakes.clock.now()))
    assert coordinator.data.temp_source is TempSource.UNSET
    feeder._on_heartbeat(None)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert _sent(fakes)[2:] == [SetTempSource(TempSource.API), InjectRoomTemp(20.0)]
    assert feeder.managed


async def test_unset_waits_for_fresh_reading(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _set(hass, "20")
    coordinator = await _setup(hass, fakes, hass_storage, stale_after=600)
    await hass.async_block_till_done()
    feeder = _feeder(coordinator)
    await _tick(hass, freezer, 601)
    fakes.clock.advance(601)
    values = {"temp_source": TempSource.UNSET}
    fakes.local.status[SERIAL].update(values)
    coordinator.async_handle_push(StatePatch(TransportKind.LOCAL, values, fakes.clock.now()))
    sent = len(_sent(fakes))
    feeder._on_heartbeat(None)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert len(_sent(fakes)) == sent
    assert not feeder.managed
    # Same value, new report.
    _set(hass, "20")
    feeder._on_heartbeat(None)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert _sent(fakes)[sent:] == [SetTempSource(TempSource.API), InjectRoomTemp(20.0)]
    assert feeder.managed


async def test_start_waits_for_fresh_reading(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _set(hass, "20")
    await _tick(hass, freezer, 601)
    coordinator = await _setup(hass, fakes, hass_storage, stale_after=600)
    await hass.async_block_till_done()
    assert _sent(fakes) == []
    _set(hass, "20")
    _feeder(coordinator)._on_heartbeat(None)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert _sent(fakes) == [SetTempSource(TempSource.API), InjectRoomTemp(20.0)]


async def test_manage_source_false_ignores_unset(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "19")
    fakes.local.status[SERIAL] = heat_status(temp_source=TempSource.UNSET)
    coordinator = await _setup(hass, fakes, hass_storage, manage_source=False)
    _feeder(coordinator)._on_heartbeat(None)  # type: ignore[arg-type]
    await hass.async_block_till_done()
    assert _sent(fakes) == []


async def test_unload_keeps_user_source(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "20")
    coordinator = await _setup(hass, fakes, hass_storage)
    await hass.async_block_till_done()
    await _select(hass, "remote")
    sent = list(_sent(fakes))
    assert sent[-1] == SetTempSource(TempSource.REMOTE)
    assert await hass.config_entries.async_unload(coordinator.config_entry.entry_id)
    await hass.async_block_till_done()
    assert _sent(fakes) == sent


async def _select(hass: HomeAssistant, option: str) -> None:
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.redacted_a_temperature_source", "option": option},
        blocking=True,
    )


async def test_cloud_ws_entry_has_no_feeder(hass: HomeAssistant, fakes: Fakes) -> None:
    _set(hass, "20")
    entry = cloud_ws_entry(remote_temp=_mapping())
    await setup_entry(hass, entry)
    assert entry.runtime_data.feeders == {}
    assert fakes.rest.sent == [] and fakes.rest.relayed == []


T0 = datetime(2026, 10, 1, tzinfo=UTC)


def _report(value: str, updated: float, reported: float | None = None) -> State:
    return State(
        SOURCE,
        value,
        {"unit_of_measurement": C},
        last_changed=T0 + timedelta(seconds=updated),
        last_reported=T0 + timedelta(seconds=updated if reported is None else reported),
        last_updated=T0 + timedelta(seconds=updated),
    )


def test_longest_report_gap() -> None:
    # Gaps run from the last report of a value to the first report of the next one.
    states = [
        _report("20", 0, 300),
        _report("20.5", 400),
        _report("21", 500, 800),
        _report(STATE_UNAVAILABLE, 5000),
        _report("21", 9000),
        _report("21.5", 9100),
        _report("22", 9350),
        _report("22.5", 9400),
    ]
    assert longest_report_gap(states) == 250


def test_longest_report_gap_needs_samples() -> None:
    assert longest_report_gap([_report("20", 0), _report("21", 60), _report("22", 120)]) is None


@pytest.mark.parametrize(
    ("gap", "expected"),
    [(None, 1800), (60, 300), (400, 600), (1100, 1650), (1500, 1800)],
)
def test_auto_stale_after(gap: float | None, expected: float) -> None:
    assert auto_stale_after(gap) == expected


async def test_auto_stale_after_from_history(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "20")
    with patch(
        "custom_components.ha_kumo_ws.remote_temp.async_longest_report_gap", return_value=400.0
    ):
        coordinator = await _setup(hass, fakes, hass_storage)
        await hass.async_block_till_done()
    assert _feeder(coordinator).stale_after == 600


async def test_custom_stale_after_skips_history(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "20")
    with patch(
        "custom_components.ha_kumo_ws.remote_temp.async_longest_report_gap", return_value=400.0
    ) as gap:
        coordinator = await _setup(hass, fakes, hass_storage, stale_after=900)
        await hass.async_block_till_done()
    gap.assert_not_called()
    assert _feeder(coordinator).stale_after == 900


async def test_longest_report_gap_without_recorder(hass: HomeAssistant) -> None:
    assert await async_longest_report_gap(hass, SOURCE) is None


def _source_key(entry_id: str) -> str:
    return f"ha_kumo_ws.{entry_id}.temp_source"


def _stored_sources(hass_storage: dict[str, Any], entry_id: str) -> dict[str, Any] | None:
    stored = hass_storage.get(_source_key(entry_id))
    return None if stored is None else stored["data"]


async def test_previous_source_persisted_and_cleared(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "20")
    coordinator = await setup_local(hass, fakes, hass_storage)
    entry = coordinator.config_entry
    fakes.local.status[SERIAL] = heat_status(temp_source=TempSource.SENSOR0)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "remote_temp": _mapping()}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _stored_sources(hass_storage, entry.entry_id) == {SERIAL: {"previous": "sensor0"}}
    # An options reload restores the source, and the feeder records it again.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _sent(fakes)[-3:] == [
        SetTempSource(TempSource.SENSOR0),
        SetTempSource(TempSource.API),
        InjectRoomTemp(20.0),
    ]
    assert _stored_sources(hass_storage, entry.entry_id) == {SERIAL: {"previous": "sensor0"}}
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _stored_sources(hass_storage, entry.entry_id) == {}


async def test_previous_source_survives_restart(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "20")
    entry = local_entry(remote_temp=_mapping())
    key = _source_key(entry.entry_id)
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {SERIAL: {"previous": "sensor0"}},
    }
    seed_store(hass_storage, LOCAL_UNIQUE_ID, unit(), meta={SERIAL: {"name": "Redacted A"}})
    fakes.local.status[SERIAL] = heat_status(temp_source=TempSource.API)
    await setup_entry(hass, entry)
    await hass.async_block_till_done()
    assert entry.runtime_data.feeders[SERIAL].managed
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _sent(fakes)[-1] == SetTempSource(TempSource.SENSOR0)
    assert _stored_sources(hass_storage, entry.entry_id) == {}


async def test_removed_mapping_retries_restore_until_done(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _set(hass, "20")
    coordinator = await setup_local(hass, fakes, hass_storage)
    entry = coordinator.config_entry
    fakes.local.status[SERIAL] = heat_status(temp_source=TempSource.SENSOR0)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "remote_temp": _mapping()}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    fakes.local.status[SERIAL]["temp_source"] = TempSource.API
    fakes.local.exec_errors = [LocalConnectionError("down"), LocalConnectionError("down")]
    hass.config_entries.async_update_entry(entry, options={**entry.options, "remote_temp": {}})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.runtime_data.feeders == {}
    assert _sent(fakes)[-2:] == [SetTempSource(TempSource.SENSOR0)] * 2
    assert _stored_sources(hass_storage, entry.entry_id) == {SERIAL: {"previous": "sensor0"}}
    await _tick(hass, freezer, RESTORE_RETRY_S)
    assert _sent(fakes)[-3:] == [SetTempSource(TempSource.SENSOR0)] * 3
    assert _stored_sources(hass_storage, entry.entry_id) == {}
    sent = len(_sent(fakes))
    await _tick(hass, freezer, RESTORE_RETRY_S)
    assert len(_sent(fakes)) == sent


async def test_restore_skipped_when_source_changed(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    entry = local_entry()
    key = _source_key(entry.entry_id)
    hass_storage[key] = {
        "version": 1,
        "minor_version": 1,
        "key": key,
        "data": {SERIAL: {"previous": "sensor0"}, "GONE": {"previous": None}},
    }
    seed_store(hass_storage, LOCAL_UNIQUE_ID, unit(), meta={SERIAL: {"name": "Redacted A"}})
    fakes.local.status[SERIAL] = heat_status(temp_source=TempSource.RETURNAIR)
    await setup_entry(hass, entry)
    await hass.async_block_till_done()
    assert _sent(fakes) == []
    assert _stored_sources(hass_storage, entry.entry_id) == {}


async def test_remove_entry_deletes_source_store(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "20")
    coordinator = await setup_local(hass, fakes, hass_storage, remote_temp=_mapping())
    entry = coordinator.config_entry
    fakes.local.exec_errors = [LocalConnectionError("down")]
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _source_key(entry.entry_id) in hass_storage
    await async_remove_sources(hass, entry.entry_id)
    assert _source_key(entry.entry_id) not in hass_storage


async def test_reload_after_failed_restore_keeps_previous_source(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _set(hass, "20")
    coordinator = await setup_local(hass, fakes, hass_storage)
    entry = coordinator.config_entry
    fakes.local.status[SERIAL] = heat_status(temp_source=TempSource.SENSOR0)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "remote_temp": _mapping()}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    fakes.local.status[SERIAL]["temp_source"] = TempSource.API
    fakes.local.exec_errors = [LocalConnectionError("down")]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _stored_sources(hass_storage, entry.entry_id) == {SERIAL: {"previous": "sensor0"}}
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert _sent(fakes)[-1] == SetTempSource(TempSource.SENSOR0)
    assert _stored_sources(hass_storage, entry.entry_id) == {}
