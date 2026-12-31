"""CN105 background reads: gating, serialization, lifecycle and entities."""

import asyncio
import logging
from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.ha_kumo_ws.const import DOMAIN, MIN_CN105_INTERVAL
from custom_components.ha_kumo_ws.pykumo2.domain.commands import SetSetpoints
from custom_components.ha_kumo_ws.pykumo2.domain.enums import LinkState
from custom_components.ha_kumo_ws.pykumo2.domain.state import StatePatch
from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind

from ..pykumo2.cn105_frames import make_0x03_reply, make_0x06_reply, make_0x09_reply
from .conftest import (
    LOCAL_UNIQUE_ID,
    SERIAL,
    Fakes,
    climate_entity,
    cloud_ws_entry,
    heat_status,
    local_entry,
    seed_store,
    setup_entry,
    setup_local,
    unit,
)

PREFIX = f"mitsubishi_comfort_{SERIAL}"
INTERVAL = timedelta(seconds=90)


def _replies(fakes: Fakes) -> None:
    fakes.local.cn105_replies = {
        3: make_0x03_reply(outdoor_byte=128 + 10, room_b_byte=128 + 42),
        9: make_0x09_reply(sub_byte=0x00, stage_byte=0x03),
        6: make_0x06_reply(freq_byte=42, operating_byte=1),
    }


def _sensor_ids(hass: HomeAssistant, entry_id: str) -> set[str]:
    registry = er.async_get(hass)
    return {
        e.unique_id.removeprefix(f"{PREFIX}_")
        for e in er.async_entries_for_config_entry(registry, entry_id)
        if e.domain in ("sensor", "binary_sensor")
    }


async def _tick(hass: HomeAssistant, freezer: FrozenDateTimeFactory, delta: timedelta) -> None:
    freezer.tick(delta)
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


async def _advance(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory, seconds: float
) -> None:
    fakes.clock.advance(seconds)
    await _tick(hass, freezer, timedelta(seconds=seconds))


def _push(coordinator: Any, fakes: Fakes, **values: Any) -> None:
    fakes.local.status[SERIAL].update(values)
    coordinator.async_handle_push(StatePatch(TransportKind.LOCAL, values, fakes.clock.now()))


async def test_reads_default_codes_into_state(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _replies(fakes)
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await hass.async_block_till_done()
    assert fakes.local.cn105_reads == [3, 9]
    telemetry = coordinator.data.cn105
    assert telemetry is not None
    assert telemetry.outdoor_temperature == 5.0
    assert telemetry.room_temperature == 21.0
    assert (telemetry.sub_mode, telemetry.stage) == ("NORMAL", "MEDIUM")
    assert telemetry.read_at == fakes.clock.now()
    assert telemetry.compressor_frequency is None
    ids = _sensor_ids(hass, coordinator.config_entry.entry_id)
    assert {
        "outdoor_temperature",
        "compressor_runtime",
        "cn105_room_temperature",
        "sub_mode",
        "fan_stage",
    } <= ids
    assert not ids & {"compressor_frequency", "compressor_running"}
    registry = er.async_get(hass)
    outdoor = registry.async_get_entity_id("sensor", DOMAIN, f"{PREFIX}_outdoor_temperature")
    assert outdoor is not None
    assert registry.async_get(outdoor).disabled_by is None  # type: ignore[union-attr]


async def test_reenables_integration_disabled_entities(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _replies(fakes)
    seed_store(hass_storage, LOCAL_UNIQUE_ID, unit(), meta={SERIAL: {"name": "Redacted A"}})
    fakes.local.status[SERIAL] = heat_status()
    entry = local_entry(cn105_enabled=True)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    by_integration = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{PREFIX}_compressor_runtime",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.INTEGRATION,
    )
    by_user = registry.async_get_or_create(
        "sensor",
        DOMAIN,
        f"{PREFIX}_outdoor_temperature",
        config_entry=entry,
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    await setup_entry(hass, entry)
    assert registry.async_get(by_integration.entity_id).disabled_by is None  # type: ignore[union-attr]
    assert (
        registry.async_get(by_user.entity_id).disabled_by  # type: ignore[union-attr]
        is er.RegistryEntryDisabler.USER
    )


async def test_disabled_by_default(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _replies(fakes)
    coordinator = await setup_local(hass, fakes, hass_storage)
    await hass.async_block_till_done()
    assert fakes.local.cn105_reads == []
    assert coordinator.hub.cn105_pollers == {}
    ids = _sensor_ids(hass, coordinator.config_entry.entry_id)
    assert not ids & {"outdoor_temperature", "sub_mode", "compressor_running"}


async def test_cloud_ws_has_no_cn105(hass: HomeAssistant, fakes: Fakes) -> None:
    entry = cloud_ws_entry(cn105_enabled=True)
    await setup_entry(hass, entry)
    assert entry.runtime_data.cn105_pollers == {}
    assert not entry.runtime_data.cn105_enabled
    assert "outdoor_temperature" not in _sensor_ids(hass, entry.entry_id)


async def test_compressor_code_only_when_selected(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    _replies(fakes)
    with caplog.at_level(logging.WARNING):
        coordinator = await setup_local(
            hass, fakes, hass_storage, cn105_enabled=True, cn105_codes=[9, 3, 6]
        )
        await hass.async_block_till_done()
    assert fakes.local.cn105_reads == [3, 9, 6]
    assert coordinator.data.cn105 is not None
    assert coordinator.data.cn105.compressor_frequency == 42
    assert coordinator.data.cn105.operating is True
    assert sum("0x06" in r.getMessage() for r in caplog.records) == 1
    # The frequency sensor appears once 0x06 reports a value.
    assert "compressor_frequency" in _sensor_ids(hass, coordinator.config_entry.entry_id)


async def test_interval_floor_and_ticks(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _replies(fakes)
    coordinator = await setup_local(
        hass, fakes, hass_storage, cn105_enabled=True, cn105_interval=10
    )
    await hass.async_block_till_done()
    assert coordinator.hub.cn105_interval == MIN_CN105_INTERVAL
    assert len(fakes.local.cn105_reads) == 2
    await _tick(hass, freezer, timedelta(seconds=MIN_CN105_INTERVAL - 1))
    assert len(fakes.local.cn105_reads) == 2
    await _tick(hass, freezer, timedelta(seconds=2))
    assert len(fakes.local.cn105_reads) == 4


async def test_runs_only_in_local_ok(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _replies(fakes)
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await hass.async_block_till_done()
    reads = len(fakes.local.cn105_reads)
    poller = coordinator.hub.cn105_pollers[SERIAL]
    # Ticks directly: a successful poll would move the link back to LOCAL_OK.
    for state in (LinkState.LOCAL_DEGRADED, LinkState.RECOVERING, LinkState.ADDRESS_LOST):
        coordinator.link._set_state(state)
        poller._on_tick(None)
        await hass.async_block_till_done()
        assert len(fakes.local.cn105_reads) == reads, state
    coordinator.link._set_state(LinkState.LOCAL_OK)
    await _tick(hass, freezer, INTERVAL)
    assert len(fakes.local.cn105_reads) == reads + 2


async def test_pauses_mid_read_when_link_drops(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    fakes.local.cn105_gate = asyncio.Event()
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await fakes.local.cn105_started.wait()
    coordinator.link._set_state(LinkState.LOCAL_DEGRADED)
    fakes.local.cn105_gate.set()
    await hass.async_block_till_done()
    # The second code is skipped once the link left LOCAL_OK.
    assert fakes.local.cn105_reads == [3]


async def test_never_overlaps_poll_or_command(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _replies(fakes)
    fakes.local.cn105_gate = asyncio.Event()
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await fakes.local.cn105_started.wait()
    fakes.local.fetch_started.clear()
    fakes.local.exec_started.clear()
    poll = hass.async_create_task(coordinator.async_refresh())
    command = hass.async_create_task(climate_entity(hass).async_set_temperature(temperature=23))
    for _ in range(5):
        await asyncio.sleep(0)
    assert not fakes.local.fetch_started.is_set()
    assert not fakes.local.exec_started.is_set()
    fakes.local.cn105_gate.set()
    await asyncio.gather(poll, command)
    await hass.async_block_till_done()
    assert fakes.local.overlaps == 0
    assert (SERIAL, SetSetpoints(heat=23.0)) in fakes.local.executed
    assert coordinator.data.cn105 is not None


async def test_poll_in_flight_delays_read(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _replies(fakes)
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await hass.async_block_till_done()
    reads = len(fakes.local.cn105_reads)
    fakes.local.fetch_gate = asyncio.Event()
    fakes.local.fetch_started.clear()
    poll = hass.async_create_task(coordinator.async_refresh())
    await fakes.local.fetch_started.wait()
    poller = coordinator.hub.cn105_pollers[SERIAL]
    poller._on_tick(None)
    for _ in range(5):
        await asyncio.sleep(0)
    assert len(fakes.local.cn105_reads) == reads
    fakes.local.fetch_gate.set()
    await poll
    await hass.async_block_till_done()
    assert len(fakes.local.cn105_reads) == reads + 2
    assert fakes.local.overlaps == 0


async def test_errors_keep_device_available(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def boom(code: int, timeout: float = 20.0) -> bytes | None:  # noqa: ASYNC109
        raise OSError("bus down")

    monkeypatch.setattr(fakes.local, "read_info", boom)
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await hass.async_block_till_done()
    assert coordinator.data.cn105 is None
    assert coordinator.last_update_success
    assert hass.states.get("climate.redacted_a").state == "heat"  # type: ignore[union-attr]


async def test_stops_on_unload(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    fakes.local.cn105_gate = asyncio.Event()
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await fakes.local.cn105_started.wait()
    poller = coordinator.hub.cn105_pollers[SERIAL]
    assert poller.reading
    assert await hass.config_entries.async_unload(coordinator.config_entry.entry_id)
    await hass.async_block_till_done()
    assert not poller.reading
    assert coordinator.hub.cn105_pollers == {}
    reads = len(fakes.local.cn105_reads)
    fakes.local.cn105_gate.set()
    await _tick(hass, freezer, INTERVAL * 2)
    assert len(fakes.local.cn105_reads) == reads


async def test_options_change_restarts_with_new_codes(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _replies(fakes)
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await hass.async_block_till_done()
    entry = coordinator.config_entry
    old = coordinator.hub.cn105_pollers[SERIAL]
    fakes.local.cn105_reads.clear()
    hass.config_entries.async_update_entry(entry, options={**entry.options, "cn105_codes": [9]})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not old.reading
    assert fakes.local.cn105_reads == [9]
    assert entry.runtime_data.cn105_pollers[SERIAL] is not old


def _disabled(hass: HomeAssistant, domain: str, key: str) -> er.RegistryEntryDisabler | None:
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id(domain, DOMAIN, f"{PREFIX}_{key}")
    assert entity_id is not None
    return registry.async_get(entity_id).disabled_by  # type: ignore[union-attr]


async def _reload_with(hass: HomeAssistant, entry: Any, **options: Any) -> None:
    hass.config_entries.async_update_entry(entry, options={**entry.options, **options})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()


async def test_entities_follow_selected_codes(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _replies(fakes)
    coordinator = await setup_local(
        hass, fakes, hass_storage, cn105_enabled=True, cn105_codes=[3, 9, 6]
    )
    await hass.async_block_till_done()
    entry = coordinator.config_entry
    integration = er.RegistryEntryDisabler.INTEGRATION
    await _reload_with(hass, entry, cn105_codes=[9])
    assert _disabled(hass, "sensor", "outdoor_temperature") is integration
    assert _disabled(hass, "sensor", "compressor_frequency") is integration
    assert _disabled(hass, "binary_sensor", "compressor_running") is integration
    assert _disabled(hass, "sensor", "sub_mode") is None
    await _reload_with(hass, entry, cn105_codes=[9, 6])
    assert _disabled(hass, "binary_sensor", "compressor_running") is None
    assert _disabled(hass, "sensor", "compressor_frequency") is None
    assert _disabled(hass, "sensor", "outdoor_temperature") is integration
    assert hass.states.get("binary_sensor.redacted_a_compressor") is not None
    await _reload_with(hass, entry, cn105_enabled=False)
    for domain, key in (("sensor", "sub_mode"), ("binary_sensor", "compressor_running")):
        assert _disabled(hass, domain, key) is integration
    await _reload_with(hass, entry, cn105_enabled=True, cn105_codes=[3, 9])
    assert _disabled(hass, "sensor", "outdoor_temperature") is None
    assert _disabled(hass, "sensor", "compressor_runtime") is None
    assert _disabled(hass, "binary_sensor", "compressor_running") is integration
    assert _disabled(hass, "sensor", "compressor_frequency") is integration
    await _reload_with(hass, entry, cn105_codes=[6])
    assert _disabled(hass, "binary_sensor", "compressor_running") is None
    assert _disabled(hass, "sensor", "compressor_runtime") is integration


async def test_user_disabled_entity_left_alone(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    _replies(fakes)
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await hass.async_block_till_done()
    entry = coordinator.config_entry
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"{PREFIX}_outdoor_temperature")
    assert entity_id is not None
    registry.async_update_entity(entity_id, disabled_by=er.RegistryEntryDisabler.USER)
    await _reload_with(hass, entry, cn105_codes=[9])
    await _reload_with(hass, entry, cn105_codes=[3, 9])
    assert _disabled(hass, "sensor", "outdoor_temperature") is er.RegistryEntryDisabler.USER


async def test_state_change_schedules_early_read(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _replies(fakes)
    await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await hass.async_block_till_done()
    assert len(fakes.local.cn105_reads) == 2
    await climate_entity(hass).async_set_temperature(temperature=23)
    await hass.async_block_till_done()
    await _advance(hass, fakes, freezer, 4)
    assert len(fakes.local.cn105_reads) == 2
    await _advance(hass, fakes, freezer, 2)
    assert len(fakes.local.cn105_reads) == 4
    await _advance(hass, fakes, freezer, 70)
    assert len(fakes.local.cn105_reads) == 4
    await _advance(hass, fakes, freezer, 12)
    assert len(fakes.local.cn105_reads) == 4
    await _advance(hass, fakes, freezer, 10)
    assert len(fakes.local.cn105_reads) == 6


async def test_state_change_early_read_rate_limited(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _replies(fakes)
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await hass.async_block_till_done()
    _push(coordinator, fakes, sp_heat=22.0)
    await _advance(hass, fakes, freezer, 6)
    assert len(fakes.local.cn105_reads) == 4
    _push(coordinator, fakes, sp_heat=23.0)
    await _advance(hass, fakes, freezer, 10)
    assert len(fakes.local.cn105_reads) == 4
    await _advance(hass, fakes, freezer, 70)
    assert len(fakes.local.cn105_reads) == 4
    await _advance(hass, fakes, freezer, 12)
    assert len(fakes.local.cn105_reads) == 6
    _push(coordinator, fakes, sp_heat=24.0)
    await _advance(hass, fakes, freezer, 4)
    assert len(fakes.local.cn105_reads) == 6
    await _advance(hass, fakes, freezer, 2)
    assert len(fakes.local.cn105_reads) == 8


async def test_non_trigger_change_does_not_schedule_read(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _replies(fakes)
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await hass.async_block_till_done()
    _push(coordinator, fakes, room_temp=19.0)
    await _advance(hass, fakes, freezer, 10)
    assert len(fakes.local.cn105_reads) == 2


async def test_off_skips_compressor_and_sub_mode(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _replies(fakes)
    coordinator = await setup_local(
        hass, fakes, hass_storage, cn105_enabled=True, cn105_codes=[3, 9, 6]
    )
    await hass.async_block_till_done()
    fakes.local.cn105_reads.clear()
    _push(coordinator, fakes, power=False)
    await _advance(hass, fakes, freezer, 6)
    assert fakes.local.cn105_reads == [3]
    telemetry = coordinator.data.cn105
    assert telemetry is not None
    assert telemetry.operating is False
    assert telemetry.sub_mode is None


async def test_off_without_remaining_codes_skips_bus(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _replies(fakes)
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True, cn105_codes=[9])
    await hass.async_block_till_done()
    fakes.local.cn105_reads.clear()
    _push(coordinator, fakes, power=False)
    await _advance(hass, fakes, freezer, 6)
    assert fakes.local.cn105_reads == []
    assert coordinator.data.cn105 is not None
    assert coordinator.data.cn105.operating is False


async def test_in_flight_read_retries_after_state_change_delay(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    _replies(fakes)
    fakes.local.cn105_gate = asyncio.Event()
    coordinator = await setup_local(hass, fakes, hass_storage, cn105_enabled=True)
    await fakes.local.cn105_started.wait()
    await _advance(hass, fakes, freezer, 90)
    assert fakes.local.cn105_reads == [3]
    fakes.local.cn105_gate.set()
    await coordinator.hub.cn105_pollers[SERIAL]._task
    assert fakes.local.cn105_reads == [3, 9]
    await _advance(hass, fakes, freezer, 4)
    assert len(fakes.local.cn105_reads) == 2
    await _advance(hass, fakes, freezer, 2)
    assert len(fakes.local.cn105_reads) == 4
