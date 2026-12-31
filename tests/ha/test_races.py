"""Ordering and race handling of commands, polls and refreshes."""

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.climate.const import HVACMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import async_fire_time_changed

from custom_components.ha_kumo_ws.const import HOLD_TTL_LOCAL, POST_WRITE_REFRESH_S
from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    Batch,
    SetMode,
    SetRoomTempOffset,
    SetSetpoints,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import HvacMode
from custom_components.ha_kumo_ws.pykumo2.errors import LocalConnectionError

from .conftest import SERIAL, Fakes, climate_entity, setup_local


def _sent(fakes: Fakes) -> list[Any]:
    return [cmd for serial, cmd in fakes.local.executed if serial == SERIAL]


async def _gated(fakes: Fakes) -> asyncio.Event:
    gate = asyncio.Event()
    fakes.local.exec_gate = gate
    fakes.local.exec_started.clear()
    return gate


async def test_mode_then_setpoint_in_order(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    entity = climate_entity(hass)
    gate = await _gated(fakes)
    mode = hass.async_create_task(entity.async_set_hvac_mode(HVACMode.COOL))
    await fakes.local.exec_started.wait()
    setpoint = hass.async_create_task(entity.async_set_temperature(temperature=25))
    await asyncio.sleep(0)
    # The setpoint waits for the mode write; nothing else was sent yet.
    assert _sent(fakes) == [SetMode(HvacMode.COOL)]
    gate.set()
    await asyncio.gather(mode, setpoint)
    assert _sent(fakes) == [SetMode(HvacMode.COOL), SetSetpoints(cool=25.0)]
    assert coordinator.data.mode is HvacMode.COOL
    assert coordinator.data.sp_cool == 25.0 and coordinator.data.sp_heat == 21.0


async def test_setpoint_validated_against_pending_mode(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    # 30 C fits the cool range (16-31) but not heat (10-28).
    coordinator = await setup_local(hass, fakes, hass_storage)
    entity = climate_entity(hass)
    gate = await _gated(fakes)
    mode = hass.async_create_task(entity.async_set_hvac_mode(HVACMode.COOL))
    await fakes.local.exec_started.wait()
    setpoint = hass.async_create_task(entity.async_set_temperature(temperature=30))
    gate.set()
    await asyncio.gather(mode, setpoint)
    assert _sent(fakes)[-1] == SetSetpoints(cool=30.0)
    assert coordinator.data.sp_heat == 21.0


async def test_slow_poll_does_not_revert_write(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    entity = climate_entity(hass)
    fakes.local.fetch_gate = asyncio.Event()
    fakes.local.fetch_started.clear()
    poll = hass.async_create_task(coordinator.async_refresh())
    await fakes.local.fetch_started.wait()
    await entity.async_set_temperature(temperature=23)
    # The poll returns stale data well after the hold expired.
    fakes.clock.advance(HOLD_TTL_LOCAL * 3)
    fakes.local.fetch_gate.set()
    await poll
    assert coordinator.data.sp_heat == 23.0
    assert hass.states.get("climate.redacted_a").attributes["temperature"] == 23.0  # type: ignore[union-attr]
    # A read that starts after the write is trusted again.
    fakes.local.fetch_gate = None
    await coordinator.async_refresh()
    assert coordinator.data.sp_heat == 21.0


async def test_push_during_hold_is_masked(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    from custom_components.ha_kumo_ws.pykumo2.domain.state import StatePatch
    from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind

    coordinator = await setup_local(hass, fakes, hass_storage)
    await climate_entity(hass).async_set_temperature(temperature=23)
    coordinator.async_handle_push(
        StatePatch(TransportKind.LOCAL, {"sp_heat": 21.0, "room_temp": 19.5}, 0.0)
    )
    assert coordinator.data.sp_heat == 23.0
    assert coordinator.data.room_temp == 19.5


async def test_older_failure_keeps_newer_value(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    entity = climate_entity(hass)
    fakes.local.exec_errors = [LocalConnectionError("timeout")]
    # The rollback refresh reads stale data slowly.
    fakes.local.fetch_gate = asyncio.Event()
    fakes.local.fetch_started.clear()
    with pytest.raises(HomeAssistantError):
        await entity.async_set_temperature(temperature=22)
    assert coordinator.data.sp_heat == 21.0
    assert coordinator.post_write_refresh_pending
    await entity.async_set_temperature(temperature=23)
    fakes.local.fetch_gate.set()
    await hass.async_block_till_done()
    assert coordinator.data.sp_heat == 23.0
    assert _sent(fakes) == [SetSetpoints(heat=22.0), SetSetpoints(heat=23.0)]


async def test_failure_restores_only_owned_keys(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    entity = climate_entity(hass)
    await entity.async_set_temperature(temperature=23)
    fakes.local.exec_errors = [LocalConnectionError("timeout")]
    with pytest.raises(HomeAssistantError):
        await entity.async_set_hvac_mode(HVACMode.COOL)
    assert coordinator.data.mode is HvacMode.HEAT
    # The earlier setpoint write is still held.
    assert coordinator.holds.active(SERIAL, fakes.clock.monotonic()) == {"sp_heat": 23.0}
    await hass.async_block_till_done()
    assert coordinator.data.sp_heat == 23.0


async def test_rapid_setpoints_coalesce(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    entity = climate_entity(hass)
    gate = await _gated(fakes)
    first = hass.async_create_task(entity.async_set_temperature(temperature=21.5))
    await fakes.local.exec_started.wait()
    rest = [
        hass.async_create_task(entity.async_set_temperature(temperature=t))
        for t in (22.0, 22.5, 23.0, 23.5)
    ]
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(first, *rest)
    assert _sent(fakes) == [SetSetpoints(heat=21.5), SetSetpoints(heat=23.5)]
    assert coordinator.data.sp_heat == 23.5


async def test_mode_and_setpoint_batch_under_lock(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    entity = climate_entity(hass)
    gate = await _gated(fakes)
    setpoint = hass.async_create_task(entity.async_set_temperature(temperature=22))
    await fakes.local.exec_started.wait()
    batch = hass.async_create_task(
        entity.async_set_temperature(temperature=26, hvac_mode=HVACMode.COOL)
    )
    gate.set()
    await asyncio.gather(setpoint, batch)
    assert _sent(fakes) == [
        SetSetpoints(heat=22.0),
        Batch((SetMode(HvacMode.COOL), SetSetpoints(cool=26.0))),
    ]
    assert coordinator.data.mode is HvacMode.COOL
    assert (coordinator.data.sp_heat, coordinator.data.sp_cool) == (22.0, 26.0)


async def test_room_temp_offset_batch(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage, local_room_temp_offset=True)
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": "number.redacted_a_local_temperature_calibration", "value": -1.5},
        blocking=True,
    )
    assert _sent(fakes) == [Batch((SetRoomTempOffset(-1.5), SetSetpoints(heat=21.0, cool=24.0)))]
    assert coordinator.data.room_temp_offset == -1.5


async def test_post_write_refresh_coalesced(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    entity = climate_entity(hass)
    polls = len(fakes.local.fetches)
    await entity.async_set_temperature(temperature=22)
    assert coordinator.post_write_refresh_pending
    freezer.tick(timedelta(seconds=5))
    async_fire_time_changed(hass)
    await entity.async_set_temperature(temperature=23)
    # Past the first write's deadline: it was rescheduled, not fired.
    freezer.tick(timedelta(seconds=POST_WRITE_REFRESH_S - 1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(fakes.local.fetches) == polls
    freezer.tick(timedelta(seconds=2))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert len(fakes.local.fetches) == polls + 1
    assert not coordinator.post_write_refresh_pending


async def test_long_delivery_and_caller_cancellation(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    from custom_components.ha_kumo_ws.pykumo2.domain.state import StatePatch
    from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind

    coordinator = await setup_local(hass, fakes, hass_storage)
    gate = await _gated(fakes)
    task = hass.async_create_task(coordinator.async_execute(SetSetpoints(heat=23)))
    await fakes.local.exec_started.wait()
    fakes.clock.advance(100)
    coordinator.async_handle_push(StatePatch(TransportKind.LOCAL, {"sp_heat": 21}, 0))
    assert coordinator.data.sp_heat == 23
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert coordinator._command_tasks
    gate.set()
    await asyncio.gather(*coordinator._command_tasks)
    assert coordinator.holds.active(SERIAL, fakes.clock.monotonic()) == {"sp_heat": 23}
    assert coordinator.post_write_refresh_pending


async def test_coalescing_mode_barrier_and_cancelled_newest(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    gate = await _gated(fakes)
    first = hass.async_create_task(coordinator.async_execute(SetSetpoints(heat=22)))
    await fakes.local.exec_started.wait()
    heat = hass.async_create_task(coordinator.async_execute(SetSetpoints(heat=23), coalesce="sp"))
    mode = hass.async_create_task(coordinator.async_execute(SetMode(HvacMode.COOL)))
    cool = hass.async_create_task(coordinator.async_execute(SetSetpoints(cool=25), coalesce="sp"))
    newest = hass.async_create_task(coordinator.async_execute(SetSetpoints(cool=26), coalesce="sp"))
    await asyncio.sleep(0)
    newest.cancel()
    with pytest.raises(asyncio.CancelledError):
        await newest
    gate.set()
    await asyncio.gather(first, heat, mode, cool)
    assert _sent(fakes) == [
        SetSetpoints(heat=22),
        SetSetpoints(heat=23),
        SetMode(HvacMode.COOL),
        SetSetpoints(cool=25),
    ]


async def test_range_endpoints_coalesce_individually(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await setup_local(hass, fakes, hass_storage)
    entity = climate_entity(hass)
    await entity.async_set_hvac_mode(HVACMode.HEAT_COOL)
    gate = await _gated(fakes)
    first = hass.async_create_task(entity.async_set_temperature(target_temp_low=20))
    await fakes.local.exec_started.wait()
    both = hass.async_create_task(
        entity.async_set_temperature(target_temp_low=21, target_temp_high=26)
    )
    low = hass.async_create_task(
        entity.async_set_temperature(target_temp_low=22, target_temp_high=None)
    )
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(first, both, low)
    assert _sent(fakes)[-1] == SetSetpoints(heat=22, cool=26)


async def test_shutdown_drains_commands_without_new_timer(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    gate = await _gated(fakes)
    command = hass.async_create_task(coordinator.async_execute(SetSetpoints(heat=23)))
    await fakes.local.exec_started.wait()
    shutdown = hass.async_create_task(coordinator.async_shutdown())
    await asyncio.sleep(0)
    with pytest.raises(HomeAssistantError):
        await coordinator.async_execute(SetSetpoints(heat=24))
    gate.set()
    await asyncio.gather(command, shutdown)
    assert not coordinator.post_write_refresh_pending


async def test_stale_fetch_capabilities_and_command_snapshot(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    from custom_components.ha_kumo_ws.pykumo2.domain.capabilities import Capabilities
    from custom_components.ha_kumo_ws.pykumo2.domain.state import StatePatch
    from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind

    coordinator = await setup_local(hass, fakes, hass_storage)
    old_version = coordinator._caps_version
    caps = Capabilities.default()
    coordinator.async_handle_push(StatePatch(TransportKind.CLOUD, {"capabilities": caps}, 0))
    coordinator._merge(
        StatePatch(TransportKind.LOCAL, {"capabilities": fakes.local.profile[SERIAL]}, 0),
        coordinator.holds.begin_read(),
        old_version,
    )
    assert coordinator.capabilities is caps


async def test_partial_failure_keeps_successful_keys_and_delays_refresh(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    from custom_components.ha_kumo_ws.pykumo2.local.transport import LocalWriteError

    coordinator = await setup_local(hass, fakes, hass_storage)
    polls = len(fakes.local.fetches)
    fakes.local.exec_errors = [LocalWriteError(1, {"sp_heat"})]
    with pytest.raises(HomeAssistantError):
        await coordinator.async_execute(SetSetpoints(heat=23, cool=25))
    assert coordinator.data.sp_heat == 23
    assert coordinator.data.sp_cool == 24
    assert coordinator.holds.active(SERIAL, fakes.clock.monotonic()) == {"sp_heat": 23}
    assert coordinator.post_write_refresh_pending
    assert len(fakes.local.fetches) == polls


async def test_cancelled_caller_still_rolls_back_failed_delivery(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    gate = await _gated(fakes)
    fakes.local.exec_errors = [LocalConnectionError("private failed payload")]
    caller = hass.async_create_task(coordinator.async_execute(SetSetpoints(heat=23)))
    await fakes.local.exec_started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    owned = tuple(coordinator._command_tasks)
    gate.set()
    results = await asyncio.gather(*owned, return_exceptions=True)
    assert any(isinstance(result, HomeAssistantError) for result in results)
    assert "without a waiting caller" in caplog.text
    assert "private failed payload" not in caplog.text
    assert coordinator.data.sp_heat == 21
    assert coordinator.holds.active(SERIAL, fakes.clock.monotonic()) == {}
    assert coordinator.post_write_refresh_pending


async def test_cancelled_newest_preserves_previous_queued_candidate(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    gate = await _gated(fakes)
    first = hass.async_create_task(coordinator.async_execute(SetSetpoints(heat=22)))
    await fakes.local.exec_started.wait()
    previous = hass.async_create_task(
        coordinator.async_execute(SetSetpoints(heat=23), coalesce="sp")
    )
    newest = hass.async_create_task(coordinator.async_execute(SetSetpoints(heat=24), coalesce="sp"))
    await asyncio.sleep(0)
    newest.cancel()
    with pytest.raises(asyncio.CancelledError):
        await newest
    gate.set()
    await asyncio.gather(first, previous)
    assert _sent(fakes) == [SetSetpoints(heat=22), SetSetpoints(heat=23)]


@pytest.mark.parametrize("invalid", [False, True])
async def test_coalesced_callers_share_failure(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any], invalid: bool
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    gate = await _gated(fakes)
    first = hass.async_create_task(coordinator.async_execute(SetSetpoints(heat=22)))
    await fakes.local.exec_started.wait()

    def invalid_builder(_state: Any) -> Any:
        raise ValueError("invalid setpoint")

    callers = [
        hass.async_create_task(
            coordinator.async_execute(
                invalid_builder if invalid and value == 100 else SetSetpoints(heat=value),
                coalesce="sp",
            )
        )
        for value in (23, 100 if invalid else 24)
    ]
    await asyncio.sleep(0)
    if not invalid:
        # The in-flight command consumes the first error slot.
        fakes.local.exec_errors = [None, LocalConnectionError("private payload")]
    gate.set()
    await first
    results = await asyncio.gather(*callers, return_exceptions=True)
    assert all(isinstance(result, HomeAssistantError) for result in results)
    assert results[0] is results[1]


async def test_shutdown_rejects_admitted_queue(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    coordinator = await setup_local(hass, fakes, hass_storage)
    gate = await _gated(fakes)
    first = hass.async_create_task(coordinator.async_execute(SetSetpoints(heat=22)))
    await fakes.local.exec_started.wait()
    queued = hass.async_create_task(coordinator.async_execute(SetSetpoints(heat=23)))
    await asyncio.sleep(0)
    shutdown = hass.async_create_task(coordinator.async_shutdown())
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(first, shutdown)
    with pytest.raises(HomeAssistantError):
        await queued
    assert _sent(fakes) == [SetSetpoints(heat=22)]


@pytest.mark.parametrize("batch", [False, True])
async def test_injection_skips_refresh(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any], batch: bool
) -> None:
    from custom_components.ha_kumo_ws.pykumo2.domain.commands import InjectRoomTemp

    coordinator = await setup_local(hass, fakes, hass_storage)
    command = InjectRoomTemp(20)
    await coordinator.async_execute(Batch((command, command)) if batch else command)
    assert not coordinator.post_write_refresh_pending
    await coordinator.async_execute(Batch((command, SetSetpoints(heat=23))))
    assert coordinator.post_write_refresh_pending


@pytest.mark.parametrize("cloud_only", [False, True])
async def test_confirmed_conflict_expires_without_patch(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    freezer: FrozenDateTimeFactory,
    cloud_only: bool,
) -> None:
    from custom_components.ha_kumo_ws.pykumo2.domain.state import StatePatch
    from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind

    if cloud_only:
        from .conftest import cloud_ws_entry, setup_entry

        entry = cloud_ws_entry()
        await setup_entry(hass, entry)
        coordinator = entry.runtime_data.coordinators[SERIAL]
    else:
        coordinator = await setup_local(hass, fakes, hass_storage)
    kind = TransportKind.CLOUD if cloud_only else TransportKind.LOCAL
    await coordinator.async_execute(SetSetpoints(heat=23))
    coordinator.async_handle_push(StatePatch(kind, {"sp_heat": 23}, 0))
    coordinator.async_handle_push(StatePatch(kind, {"sp_heat": 19}, 0))
    assert coordinator.data.sp_heat == 23
    # Keep the regular post-write poll from replacing the expiry observation.
    if coordinator._unsub_post_write is not None:
        coordinator._unsub_post_write()
        coordinator._unsub_post_write = None
    polls = len(fakes.local.fetches)
    fakes.local.fetch_gate = asyncio.Event()
    from custom_components.ha_kumo_ws.const import HOLD_TTL_CLOUD

    ttl = HOLD_TTL_CLOUD if cloud_only else HOLD_TTL_LOCAL
    from unittest.mock import AsyncMock

    zones = AsyncMock(wraps=fakes.rest.get_zones)
    fakes.rest.get_zones = zones
    cloud_calls = len(fakes.rest.sent)
    fakes.clock.advance(ttl)
    freezer.tick(timedelta(seconds=ttl))
    async_fire_time_changed(hass)
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert coordinator.data.sp_heat == 19
    fakes.local.fetch_gate.set()
    await hass.async_block_till_done()
    assert len(fakes.local.fetches) == polls + (0 if cloud_only else 1)
    assert len(fakes.rest.sent) == cloud_calls
    zones.assert_not_awaited()


async def test_fallback_preserves_both_attempts_progress(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    from custom_components.ha_kumo_ws.pykumo2.errors import CloudError
    from custom_components.ha_kumo_ws.pykumo2.local.transport import LocalWriteError

    from .conftest import USERNAME, cloud_fetch_entry, heat_status, seed_store, setup_entry, unit

    seed_store(hass_storage, USERNAME, unit())
    entry = cloud_fetch_entry(local_room_temp_offset=True)
    fakes.local.status[SERIAL] = heat_status()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data.coordinators[SERIAL]
    fakes.local.exec_errors = [LocalWriteError(1, {"sp_heat"})]
    fakes.rest.send_error = CloudError("private response")
    with pytest.raises(HomeAssistantError):
        await coordinator.async_execute(
            Batch((SetRoomTempOffset(1), SetSetpoints(heat=23, cool=25)))
        )
    assert coordinator.data.room_temp_offset == 1
    assert coordinator.data.sp_heat == 23
    assert coordinator.data.sp_cool == 24


async def test_contradicted_cloud_hold_rereads_status(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    from unittest.mock import AsyncMock

    from custom_components.ha_kumo_ws.const import HOLD_TTL_CLOUD
    from custom_components.ha_kumo_ws.pykumo2.domain.state import StatePatch
    from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind

    from .conftest import cloud_ws_entry, setup_entry, zone

    entry = cloud_ws_entry()
    await setup_entry(hass, entry)
    coordinator = entry.runtime_data.coordinators[SERIAL]
    await coordinator.async_execute(SetSetpoints(heat=23))
    coordinator.async_handle_push(StatePatch(TransportKind.CLOUD, {"sp_heat": 19.0}, 0))
    assert coordinator.data.sp_heat == 23
    fakes.rest.zones["site1"] = [zone(spHeat=19.0)]
    zones = AsyncMock(wraps=fakes.rest.get_zones)
    fakes.rest.get_zones = zones
    fakes.clock.advance(HOLD_TTL_CLOUD)
    freezer.tick(timedelta(seconds=HOLD_TTL_CLOUD))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    zones.assert_awaited_once()
    assert coordinator.data.sp_heat == 19.0


async def test_unexpected_delivery_error_releases_hold(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    from custom_components.ha_kumo_ws.pykumo2.domain.state import StatePatch
    from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind

    coordinator = await setup_local(hass, fakes, hass_storage)
    fakes.local.exec_errors = [RuntimeError("encoder bug")]  # type: ignore[list-item]
    with pytest.raises(HomeAssistantError):
        await climate_entity(hass).async_set_temperature(temperature=23)
    assert coordinator.holds.active(SERIAL, fakes.clock.monotonic()) == {}
    assert coordinator.data.sp_heat == 21.0
    coordinator.async_handle_push(StatePatch(TransportKind.LOCAL, {"sp_heat": 20.0}, 0.0))
    assert coordinator.data.sp_heat == 20.0
