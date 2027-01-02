"""Cloud setpoint steering: helpers, control loop, climate routing, restore and wiring."""

import asyncio
from datetime import timedelta
from itertools import pairwise
from typing import Any

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.climate.const import HVACAction
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM
from pytest_homeassistant.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.ha_kumo_ws.const import DOMAIN
from custom_components.ha_kumo_ws.coordinator import KumoDeviceCoordinator
from custom_components.ha_kumo_ws.diagnostics import async_get_config_entry_diagnostics
from custom_components.ha_kumo_ws.pykumo2.domain.capabilities import Capabilities
from custom_components.ha_kumo_ws.pykumo2.domain.enums import HvacMode
from custom_components.ha_kumo_ws.pykumo2.domain.state import DeviceState, StatePatch
from custom_components.ha_kumo_ws.pykumo2.errors import CloudError
from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind
from custom_components.ha_kumo_ws.remote_steer import (
    SetpointSteerer,
    SteerOptions,
    ema,
    freeze_reason,
    is_ours,
    quantize,
    shift_bounds,
    valid_sample,
)

from .conftest import (
    PROFILE_FULL,
    SERIAL,
    USERNAME,
    Fakes,
    cloud_fetch_entry,
    cloud_ws_entry,
    seed_store,
    setup_entry,
    unit,
    zone,
)

SENSOR = "sensor.room"
ENTITY = "climate.redacted_c"
NOW = 10_000.0


def _state(**values: Any) -> DeviceState:
    base: dict[str, Any] = {
        "power": True,
        "mode": HvacMode.HEAT,
        "room_temp": 21.0,
        "updated_at": NOW,
        "standby": False,
        "hot_adjust": False,
    }
    return DeviceState(serial=SERIAL, **{**base, **values})


def _gate(
    state: DeviceState | None = None,
    action: HVACAction | None = HVACAction.HEATING,
    remote: float | None = 20.0,
    **kwargs: Any,
) -> str | None:
    args: dict[str, Any] = {"active_since": NOW - 3600, "written_at": None, "warmup": 600.0}
    return freeze_reason(state or _state(), action, remote, NOW, **{**args, **kwargs})


# pure helpers


def test_valid_sample_passes_when_every_gate_holds() -> None:
    assert _gate() is None
    kwargs = {"active_since": NOW - 3600, "written_at": None, "warmup": 600.0}
    assert valid_sample(_state(), HVACAction.HEATING, 20.0, NOW, **kwargs)
    assert not valid_sample(_state(power=False), None, 20.0, NOW, **kwargs)


@pytest.mark.parametrize(
    ("reason", "state", "action", "remote", "kwargs"),
    [
        ("off", {"power": False}, HVACAction.HEATING, 20.0, {}),
        ("mode", {"mode": HvacMode.DRY}, HVACAction.DRYING, 20.0, {}),
        ("mode", {"mode": HvacMode.VENT}, HVACAction.FAN, 20.0, {}),
        ("unit_managed", {}, HVACAction.DEFROSTING, 20.0, {}),
        ("unit_managed", {}, HVACAction.PREHEATING, 20.0, {}),
        ("unit_managed", {"hot_adjust": True}, HVACAction.HEATING, 20.0, {}),
        ("standby", {"standby": True}, HVACAction.IDLE, 20.0, {}),
        ("warmup", {}, HVACAction.HEATING, 20.0, {"active_since": NOW - 599}),
        ("write", {}, HVACAction.HEATING, 20.0, {"written_at": NOW - 299}),
        ("stale_sensor", {}, HVACAction.HEATING, None, {}),
        ("stale_unit", {"updated_at": NOW - 901}, HVACAction.HEATING, 20.0, {}),
        ("stale_unit", {"updated_at": None}, HVACAction.HEATING, 20.0, {}),
        ("delta", {"room_temp": 28.5}, HVACAction.HEATING, 20.0, {}),
        ("delta", {"room_temp": 11.5}, HVACAction.HEATING, 20.0, {}),
        ("delta", {"room_temp": None}, HVACAction.HEATING, 20.0, {}),
    ],
)
def test_freeze_reason_blocks_learning(
    reason: str,
    state: dict[str, Any],
    action: HVACAction,
    remote: float | None,
    kwargs: dict[str, Any],
) -> None:
    assert _gate(_state(**state), action, remote, **kwargs) == reason


def test_freeze_reason_boundaries_still_learn() -> None:
    assert _gate(_state(room_temp=28.0)) is None
    assert _gate(_state(updated_at=NOW - 900)) is None
    assert _gate(active_since=NOW - 600) is None
    assert _gate(written_at=NOW - 300) is None
    assert _gate(_state(mode=HvacMode.AUTO), HVACAction.COOLING) is None


def test_ema_plain_average_then_time_weighted() -> None:
    assert ema(None, 0.0, 22.0, 30.0, 1200.0) == (22.0, 30.0)
    value, seen = ema(20.0, 100.0, 22.0, 100.0, 1200.0)
    assert value == pytest.approx(21.0) and seen == 200.0
    value, seen = ema(20.0, 1200.0, 22.0, 120.0, 1200.0)
    assert value == pytest.approx(20.0 + 2.0 * (1 - 0.9048374), abs=1e-4)
    assert seen == 1320.0


@pytest.mark.parametrize("current", [21.0, 21.5])
@pytest.mark.parametrize("value", [21.2, 21.25, 21.3])
def test_quantize_does_not_chatter_around_the_midpoint(value: float, current: float) -> None:
    assert quantize(value, current) is None


def test_quantize_rounds_to_half_degrees_past_the_threshold() -> None:
    assert quantize(21.35, 21.0) == 21.5
    assert quantize(21.74, 21.0) == 21.5
    assert quantize(20.6, 21.0) == 20.5
    assert quantize(21.3, None) == 21.5
    assert quantize(21.1, None) == 21.0


def test_shift_bounds_clamp_to_the_unit_range() -> None:
    caps = Capabilities.default()
    assert shift_bounds(HvacMode.HEAT, 21.0, 24.0, caps) == (-5.0, 10.0)
    assert shift_bounds(HvacMode.COOL, 21.0, 24.0, caps) == (-8.0, 7.0)
    assert shift_bounds(HvacMode.HEAT, 30.5, 24.0, caps) == (-14.5, 0.5)
    assert shift_bounds(HvacMode.HEAT, None, 24.0, caps) == (0.0, 0.0)
    assert shift_bounds(HvacMode.DRY, 21.0, 24.0, caps) == (0.0, 0.0)
    assert shift_bounds(None, 21.0, 24.0, caps) == (0.0, 0.0)


def test_shift_bounds_auto_shares_one_shift() -> None:
    caps = Capabilities.default()
    assert shift_bounds(HvacMode.AUTO, 21.0, 24.0, caps) == (-5.0, 7.0)
    assert shift_bounds(HvacMode.AUTO, 17.0, 30.0, caps) == (-1.0, 1.0)
    assert shift_bounds(HvacMode.AUTO, 10.0, 31.0, caps) == (0.0, 0.0)


def test_is_ours_matches_the_last_write_and_recent_echoes() -> None:
    history = [(22.0, NOW - 100), (22.5, NOW - 80), (23.0, NOW - 10)]
    assert is_ours(23.1, 23.0, [], NOW)
    assert not is_ours(23.4, 23.0, [], NOW)
    assert is_ours(22.5, 23.0, history, NOW)
    assert not is_ours(22.0, 23.0, history, NOW)
    assert not is_ours(22.5, 23.0, [(22.5, NOW - 91)], NOW)
    assert is_ours(22.5, 23.0, [(22.5, NOW - 90)], NOW)
    old = [(20.0, NOW - 80), (21.0, NOW - 60), (22.0, NOW - 40), (23.0, NOW - 20)]
    assert not is_ours(20.0, None, old, NOW)
    assert not is_ours(20.0, None, [], NOW)


def test_steer_options_defaults_and_overrides() -> None:
    assert SteerOptions.from_options({}) == SteerOptions()
    opts = SteerOptions.from_options({"trim": False, "warmup": 0, "max_trim": 1.5})
    assert not opts.trim and opts.warmup == 0.0 and opts.max_trim == 1.5
    assert opts.bias_tau == 1200.0 and opts.min_write == 300.0


# harness

ISSUE_ID = f"remote_temp_source_lost_{SERIAL}"


class Room:
    """The sensor's room and the unit's reading; written setpoints echo into the fake cloud."""

    def __init__(self, hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory) -> None:
        self.hass, self.fakes, self.freezer = hass, fakes, freezer
        self.temp = 20.0
        self.bias = 1.5
        self.sensor = True
        self.echo = True
        self.entry: MockConfigEntry
        self.coordinator: KumoDeviceCoordinator | None = None
        original = fakes.rest.send_command

        async def send(body: Any) -> Any:
            result = await original(body)
            if self.echo:
                for key, value in body["commands"].items():
                    keep = key == "operationMode" and str(self.adapter[key]).startswith("auto")
                    if not (keep and value == "auto"):
                        self.adapter[key] = value
            return result

        fakes.rest.send_command = send  # type: ignore[method-assign]

    @property
    def adapter(self) -> dict[str, Any]:
        return self.fakes.rest.zones["site1"][0]["adapter"]

    @property
    def hub(self) -> Any:
        return self.entry.runtime_data

    @property
    def steerer(self) -> SetpointSteerer:
        return self.hub.steerers[SERIAL]

    def publish(self) -> None:
        if self.sensor:
            self.hass.states.async_set(SENSOR, str(self.temp), {"unit_of_measurement": "C"})
        self.adapter["roomTemp"] = self.temp + self.bias
        if self.coordinator is not None:
            self.push(room_temp=self.temp + self.bias)

    def push(self, **values: Any) -> None:
        assert self.coordinator is not None
        now = self.fakes.clock.now()
        self.coordinator.async_handle_push(StatePatch(TransportKind.CLOUD, values, now))

    def set_unit(self, **adapter: Any) -> None:
        """The unit reports new values through the cloud, and polls agree."""
        self.adapter.update(adapter)
        names = {"spHeat": "sp_heat", "spCool": "sp_cool", "power": "power"}
        self.push(**{names[k]: v for k, v in adapter.items() if k in names})

    async def run(self, seconds: float, step: float = 30.0) -> None:
        for _ in range(round(seconds / step)):
            self.publish()
            self.fakes.clock.advance(step)
            self.freezer.tick(timedelta(seconds=step))
            async_fire_time_changed(self.hass)
            await self.hass.async_block_till_done(wait_background_tasks=True)

    async def until(self, writes: int, limit: float = 7200) -> None:
        for _ in range(round(limit / 30)):
            if len(self.fakes.rest.sent) >= writes:
                return
            await self.run(30)
        raise AssertionError(f"only {len(self.fakes.rest.sent)} writes")

    async def until_written(self, value: float, key: str = "spHeat", limit: float = 7200) -> None:
        for _ in range(round(limit / 30)):
            if _writes(self, key)[-1:] == [value]:
                return
            await self.run(30)
        raise AssertionError(f"writes {_writes(self, key)}")


async def _setup(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any] | None = None,
    *,
    zone_values: dict[str, Any] | None = None,
    mapping: dict[str, Any] | None = None,
    mapped: bool = True,
    records: dict[str, Any] | None = None,
    profile: bool = False,
    temp: float = 20.0,
    bias: float = 1.5,
    **extra: Any,
) -> Room:
    fakes.rest.zones["site1"] = [zone(**(zone_values or {}))]
    room = Room(hass, fakes, freezer)
    room.temp, room.bias = temp, bias
    room.publish()
    options = {"remote_temp": {SERIAL: {"entity_id": SENSOR, **(mapping or {})}}} if mapped else {}
    room.entry = cloud_ws_entry(**options, **extra)
    if records is not None:
        assert hass_storage is not None
        key = f"{DOMAIN}.{room.entry.entry_id}.steer"
        hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": records}
    await setup_entry(hass, room.entry)
    room.coordinator = room.entry.runtime_data.coordinators[SERIAL]
    if profile:
        room.coordinator.capabilities = Capabilities.from_profile(PROFILE_FULL)
    await hass.async_block_till_done(wait_background_tasks=True)
    return room


def _writes(room: Room, key: str = "spHeat") -> list[float]:
    return [b["commands"][key] for b in room.fakes.rest.sent if key in b["commands"]]


def _attrs(hass: HomeAssistant) -> dict[str, Any]:
    state = hass.states.get(ENTITY)
    assert state is not None
    return dict(state.attributes)


def _diag(room: Room) -> dict[str, Any]:
    return room.steerer.diagnostics()


async def _converged(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory, **kwargs: Any
) -> Room:
    """Unit reads 1.5 C above the sensor; writes ramp the setpoint to 22.5."""
    room = await _setup(hass, fakes, freezer, **kwargs)
    await room.until_written(22.5)
    await room.run(60)
    assert _writes(room)[-1] == 22.5
    return room


# bias, writes and limits


async def test_writes_respect_min_write_and_the_step_limit(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _setup(hass, fakes, freezer, mapping={"min_write": 600, "trim": False}, bias=3.0)
    await room.until(1)
    first = _writes(room)
    await room.run(570)
    assert _writes(room) == first
    await room.until_written(24.0)
    writes = [21.0, *_writes(room)]
    steps = [b - a for a, b in pairwise(writes)]
    assert max(steps) == 1.0 and all(step > 0 for step in steps)


async def test_slow_learning_outside_the_steady_band_still_converges(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _setup(hass, fakes, freezer, mapping={"trim": False}, temp=16.0, bias=3.0)
    record = room.hub.steer_records.record(SERIAL)
    record.bias["heat"], record.n["heat"] = 0.0, 1200.0
    await room.run(1200)
    early = _diag(room)["bias"]["heat"]
    assert 0.0 < early < 1.0
    await room.run(14400)
    assert _diag(room)["bias"]["heat"] > 2.5
    assert _writes(room)[-1] >= 23.5


async def test_trim_integrates_only_outside_the_deadband(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _setup(hass, fakes, freezer, mapping={"trim_time": 1800}, temp=20.9, bias=0.0)
    await room.run(3600)
    assert _diag(room)["trim"]["heat"] == 0.0
    room.temp = 20.0
    await room.run(1800)
    assert 0.2 < _diag(room)["trim"]["heat"] <= 2.0


async def test_trim_stops_at_the_range_limit_and_reports_saturation(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    values = {"spHeat": 30.5}
    room = await _setup(
        hass, fakes, freezer, zone_values=values, mapping={"trim_time": 1800}, temp=29.0, bias=0.0
    )
    await room.run(7200)
    assert _diag(room)["trim"]["heat"] < 0.6
    assert _diag(room)["saturated"] is True
    assert room.steerer.saturated
    assert max(_writes(room)) == 31.0


async def test_trim_option_off_leaves_the_shift_to_the_bias(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _setup(hass, fakes, freezer, mapping={"trim": False}, temp=19.0, bias=0.0)
    await room.run(3600)
    assert _diag(room)["trim"]["heat"] == 0.0
    assert fakes.rest.sent == []


# AUTO


async def test_auto_keeps_the_heat_cool_gap(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    values = {"operationMode": "autoHeat", "spHeat": 20.0, "spCool": 24.0}
    room = await _setup(hass, fakes, freezer, zone_values=values, profile=True, temp=19.5)
    await room.until_written(21.5)
    assert _diag(room)["side"] == "heat"
    for body in fakes.rest.sent:
        commands = body["commands"]
        assert commands["spCool"] - commands["spHeat"] == 4.0
    assert _writes(room)[-1] == 21.5
    assert _writes(room, "spCool")[-1] == 25.5
    attrs = _attrs(hass)
    assert (attrs["target_temp_low"], attrs["target_temp_high"]) == (20.0, 24.0)


async def test_auto_without_an_active_side_does_not_learn(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    values = {"operationMode": "auto", "spHeat": 20.0, "spCool": 24.0}
    room = await _setup(hass, fakes, freezer, zone_values=values, profile=True)
    await room.run(1800)
    assert _diag(room)["freeze_reason"] == "auto_side"
    assert _diag(room)["bias"] == {"heat": None, "cool": None}
    assert fakes.rest.sent == []


async def test_auto_uses_the_active_sides_bias(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    values = {"operationMode": "autoCool", "spHeat": 20.0, "spCool": 24.0}
    records = {SERIAL: {"bias": {"heat": 1.0, "cool": -1.0}, "n": {"heat": 1200, "cool": 1200}}}
    room = await _setup(
        hass, fakes, freezer, hass_storage, zone_values=values, profile=True, records=records
    )
    await room.run(30)
    assert _diag(room)["side"] == "cool"
    assert _writes(room) == [19.0] and _writes(room, "spCool") == [23.0]
    room.set_unit(operationMode="autoHeat")
    room.push(auto_active=HvacMode.HEAT)
    await room.run(30)
    assert _diag(room)["side"] == "heat"
    assert _writes(room)[-1] == 21.0 and _writes(room, "spCool")[-1] == 25.0


# external changes


async def test_external_change_is_mapped_absolutely_after_confirmation(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    room.set_unit(spHeat=23.0)
    await room.run(30)
    assert _diag(room)["targets"]["heat"] == 21.0
    await room.run(60)
    assert _diag(room)["targets"]["heat"] == 23.0
    assert _diag(room)["external_changes"] == 1
    assert _writes(room)[-1] == 24.5
    assert _attrs(hass)["temperature"] == 23.0


async def test_our_own_echo_is_not_an_external_change(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    count = len(_writes(room))
    await room.run(600)
    assert _diag(room)["external_changes"] == 0
    assert _diag(room)["targets"]["heat"] == 21.0
    assert len(_writes(room)) == count


async def test_a_stale_push_of_a_recent_write_is_ignored(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    await room.run(30)
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": ENTITY, "temperature": 22}, blocking=True
    )
    assert _writes(room)[-1] == 23.5
    await room.run(30)
    room.set_unit(spHeat=22.5)
    await room.run(30)
    assert _diag(room)["external_changes"] == 0
    assert _diag(room)["targets"]["heat"] == 22.0
    room.set_unit(spHeat=23.5)
    await room.run(600)
    assert _diag(room)["external_changes"] == 0
    assert _diag(room)["targets"]["heat"] == 22.0


async def test_fighting_the_unit_backs_off(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer, mapping={"trim": False})
    for value in (23.0, 20.0, 24.0):
        room.set_unit(spHeat=value)
        await room.run(90)
        assert _diag(room)["paused_until"] is None
    sent = len(fakes.rest.sent)
    room.set_unit(spHeat=19.0)
    await room.run(90)
    assert _diag(room)["external_changes"] == 4
    assert _diag(room)["paused_until"] is not None
    room.set_unit(spHeat=18.0)
    await room.run(600)
    assert _diag(room)["targets"]["heat"] == 18.0
    assert len(fakes.rest.sent) == sent
    await room.run(1800)
    assert _diag(room)["paused_until"] is None
    assert _writes(room)[-1] == 19.5


# climate


async def test_set_temperature_routes_through_the_steerer(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": ENTITY, "temperature": 23}, blocking=True
    )
    assert _attrs(hass)["temperature"] == 23.0
    assert _writes(room)[-1] == 24.5
    assert room.coordinator is not None and room.coordinator.data.sp_heat == 24.5
    assert room.hub.targets(SERIAL, room.coordinator.data) == (23.0, 24.0)
    await room.run(600)
    assert _attrs(hass)["temperature"] == 23.0
    assert _diag(room)["external_changes"] == 0


async def test_set_temperature_with_a_mode_is_one_batch(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _setup(hass, fakes, freezer)
    record = room.hub.steer_records.record(SERIAL)
    record.bias["cool"], record.n["cool"] = 1.0, 1200.0
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": ENTITY, "temperature": 25, "hvac_mode": "cool"},
        blocking=True,
    )
    assert fakes.rest.sent == [
        {
            "deviceSerial": SERIAL,
            "commands": {"power": 1, "operationMode": "cool", "spCool": 26.0},
        }
    ]
    attrs = _attrs(hass)
    assert attrs["temperature"] == 25.0
    assert hass.states.get(ENTITY).state == "cool"  # type: ignore[union-attr]


async def test_current_temperature_shows_the_remote_sensor(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _setup(hass, fakes, freezer)
    await room.run(60)
    assert _attrs(hass)["current_temperature"] == 20.0
    assert room.coordinator is not None and room.coordinator.data.room_temp == 21.5
    room.sensor = False
    hass.states.async_set(SENSOR, "unavailable", {"unit_of_measurement": "C"})
    room.coordinator.async_update_listeners()
    assert _attrs(hass)["current_temperature"] == 21.5


# sensor loss, restore and restart


async def test_sensor_loss_holds_then_restores_the_target_and_raises_the_issue(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer, mapping={"lost_after": 300})
    before = _writes(room)
    room.sensor = False
    hass.states.async_set(SENSOR, "unavailable", {"unit_of_measurement": "C"})
    await room.run(240)
    assert _diag(room)["freeze_reason"] == "stale_sensor"
    assert _writes(room) == before
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None
    await room.run(120)
    assert _diag(room)["lost"] is True
    assert _writes(room)[-1] == 21.0
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is not None
    assert _attrs(hass)["temperature"] == 21.0
    room.sensor = True
    await room.run(60)
    assert _diag(room)["lost"] is False
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_ID) is None
    assert _writes(room)[-1] == 22.5


async def test_unload_restores_the_target(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    assert await hass.config_entries.async_unload(room.entry.entry_id)
    assert _writes(room)[-1] == 21.0
    assert room.adapter["spHeat"] == 21.0


def _record(**values: Any) -> dict[str, Any]:
    base = {
        "targets": {"heat": 21.0, "cool": 24.0},
        "written": {"heat": 22.5, "cool": None},
        "bias": {"heat": 1.5, "cool": None},
        "n": {"heat": 1200.0, "cool": 0.0},
    }
    return {SERIAL: {**base, **values}}


async def test_restart_resumes_when_the_unit_holds_the_written_value(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    room = await _setup(
        hass,
        fakes,
        freezer,
        hass_storage,
        zone_values={"spHeat": 22.5},
        records=_record(),
    )
    await room.run(120)
    assert fakes.rest.sent == []
    assert _diag(room)["targets"]["heat"] == 21.0
    assert _diag(room)["written"]["heat"] == 22.5
    assert _attrs(hass)["temperature"] == 21.0


async def test_restart_adopts_the_reported_value_when_it_changed(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    room = await _setup(
        hass,
        fakes,
        freezer,
        hass_storage,
        zone_values={"spHeat": 24.0},
        records=_record(),
    )
    await room.run(120)
    assert _diag(room)["targets"]["heat"] == 24.0
    assert _writes(room) == [25.5]
    assert _attrs(hass)["temperature"] == 24.0


async def test_removed_mapping_with_a_pending_record_restores_on_start(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    room = await _setup(
        hass,
        fakes,
        freezer,
        hass_storage,
        zone_values={"spHeat": 22.5},
        mapped=False,
        records=_record(),
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert room.hub.steerers == {}
    assert _writes(room) == [21.0]
    assert not room.hub.steer_records.pending(SERIAL)
    assert _attrs(hass)["temperature"] == 21.0


async def test_dry_restores_the_targets(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer, profile=True)
    room.set_unit(operationMode="dry")
    room.push(mode=HvacMode.DRY)
    await room.run(60)
    assert _writes(room)[-1] == 21.0
    assert _diag(room)["freeze_reason"] == "mode"
    assert _diag(room)["written"]["heat"] is None
    sent = len(fakes.rest.sent)
    await room.run(600)
    assert len(fakes.rest.sent) == sent


async def test_nothing_is_written_or_learned_while_off_and_power_on_applies_the_bias(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    records = {SERIAL: {"bias": {"heat": 1.5, "cool": None}, "n": {"heat": 1200, "cool": 0}}}
    room = await _setup(
        hass, fakes, freezer, hass_storage, zone_values={"power": 0}, records=records
    )
    await room.run(3600)
    assert fakes.rest.sent == []
    assert _diag(room)["freeze_reason"] == "off"
    assert _diag(room)["bias"]["heat"] == 1.5 and _diag(room)["n"]["heat"] == 1200
    room.temp, room.bias = 20.0, 0.0
    room.set_unit(power=1)
    room.push(power=True, mode=HvacMode.HEAT)
    await room.run(30)
    assert _writes(room) == [22.5]
    await room.run(900)
    assert _diag(room)["freeze_reason"] is None
    assert _diag(room)["bias"]["heat"] < 1.5


# entities, diagnostics and wiring

OFFSET = "number.redacted_c_local_temperature_calibration"
SHIFT = "sensor.redacted_c_setpoint_shift"
UNIT_TEMP = "sensor.redacted_c_unit_room_temperature"


async def test_offset_number_is_unavailable_when_steered(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, fakes, freezer)
    state = hass.states.get(OFFSET)
    assert state is not None and state.state == "unavailable"


async def test_offset_number_is_available_without_steering(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, fakes, freezer, mapped=False)
    state = hass.states.get(OFFSET)
    assert state is not None and state.state != "unavailable"


async def test_steer_sensors_exist_only_for_steered_units(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    unit_temp, shift = hass.states.get(UNIT_TEMP), hass.states.get(SHIFT)
    assert unit_temp is not None and float(unit_temp.state) == 21.5
    assert shift is not None and float(shift.state) == 1.5
    assert room.steerer.shift == 1.5


async def test_steer_sensors_are_absent_without_steering(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    await _setup(hass, fakes, freezer, mapped=False)
    registry = er.async_get(hass)
    assert registry.async_get(UNIT_TEMP) is None and registry.async_get(SHIFT) is None
    assert hass.states.get(UNIT_TEMP) is None and hass.states.get(SHIFT) is None


async def test_diagnostics_include_the_steering_block(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    diag = await async_get_config_entry_diagnostics(hass, room.entry)
    steering = diag["devices"][0]["steering"]
    assert steering["side"] == "heat"
    assert steering["targets"] == {"heat": 21.0, "cool": 24.0}
    assert steering["written"]["heat"] == 22.5
    assert steering["bias"]["heat"] == pytest.approx(1.5)
    assert steering["saturated"] is False
    assert steering["external_changes"] == 0 and steering["paused_until"] is None
    assert steering["last_write_age"] == 60.0
    assert SERIAL not in str(steering)


async def test_diagnostics_steering_is_none_without_a_steerer(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _setup(hass, fakes, freezer, mapped=False)
    diag = await async_get_config_entry_diagnostics(hass, room.entry)
    assert diag["devices"][0]["steering"] is None


async def _fetch_setup(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    *,
    creds: bool,
    **options: Any,
) -> MockConfigEntry:
    hass.states.async_set(SENSOR, "20", {"unit_of_measurement": "C"})
    if creds:
        seed_store(hass_storage, USERNAME, unit(address="192.0.2.10"))
    entry = cloud_fetch_entry(remote_temp={SERIAL: {"entity_id": SENSOR}}, **options)
    await setup_entry(hass, entry)
    return entry


async def test_auto_entry_unit_without_local_credentials_is_steered(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    entry = await _fetch_setup(hass, fakes, hass_storage, creds=False)
    hub = entry.runtime_data
    assert set(hub.steerers) == {SERIAL} and hub.feeders == {}


async def test_auto_entry_unit_with_local_credentials_gets_the_feeder(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    fakes.local.status[SERIAL] = {"power": True, "mode": HvacMode.HEAT, "sp_heat": 21.0}
    entry = await _fetch_setup(hass, fakes, hass_storage, creds=True)
    hub = entry.runtime_data
    assert hub.steerers == {} and set(hub.feeders) == {SERIAL}


async def test_cloud_only_mode_steers_a_unit_with_local_credentials(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    fakes.local.status[SERIAL] = {"power": True, "mode": HvacMode.HEAT, "sp_heat": 21.0}
    entry = await _fetch_setup(hass, fakes, hass_storage, creds=True, connection_mode="cloud_only")
    hub = entry.runtime_data
    assert set(hub.steerers) == {SERIAL} and hub.feeders == {}


async def test_cloud_only_mode_keeps_steering_when_credentials_arrive(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    fakes.local.status[SERIAL] = {"power": True, "mode": HvacMode.HEAT, "sp_heat": 21.0}
    entry = await _fetch_setup(hass, fakes, hass_storage, creds=False, connection_mode="cloud_only")
    hub = entry.runtime_data
    assert hub.credentials is not None
    await hub.credentials.async_merge([unit(address="192.0.2.10")], verified=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert set(hub.steerers) == {SERIAL} and hub.feeders == {}


async def test_a_steered_unit_that_gains_credentials_switches_to_the_feeder(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    fakes.local.status[SERIAL] = {"power": True, "mode": HvacMode.HEAT, "sp_heat": 21.0}
    entry = await _fetch_setup(hass, fakes, hass_storage, creds=False)
    hub = entry.runtime_data
    assert set(hub.steerers) == {SERIAL}
    assert hub.credentials is not None
    await hub.credentials.async_merge([unit(address="192.0.2.10")], verified=True)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hub.steerers == {} and set(hub.feeders) == {SERIAL}


async def test_switching_to_steering_starts_from_the_units_setpoint(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    fakes.local.status[SERIAL] = {"power": True, "mode": HvacMode.HEAT, "sp_heat": 21.0}
    hass.states.async_set(SENSOR, "20", {"unit_of_measurement": "C"})
    seed_store(hass_storage, USERNAME, unit(address="192.0.2.10"))
    entry = cloud_fetch_entry(remote_temp={SERIAL: {"entity_id": SENSOR}})
    key = f"{DOMAIN}.{entry.entry_id}.steer"
    data = _record(targets={"heat": 23.0, "cool": 25.0}, written={"heat": None, "cool": None})
    hass_storage[key] = {"version": 1, "minor_version": 1, "key": key, "data": data}
    await setup_entry(hass, entry)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.runtime_data.steerers == {}

    options = {**entry.options, "connection_mode": "cloud_only"}
    hass.config_entries.async_update_entry(entry, options=options)
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _attrs(hass)["temperature"] == 21.0
    fakes.clock.advance(30)
    freezer.tick(timedelta(seconds=30))
    async_fire_time_changed(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    steering = entry.runtime_data.steerers[SERIAL].diagnostics()
    assert steering["targets"]["heat"] == 21.0
    assert steering["bias"]["heat"] == 1.5


async def test_turning_steering_off_and_on_ignores_the_old_shifted_setpoint(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    room = await _setup(
        hass,
        fakes,
        freezer,
        hass_storage,
        zone_values={"spHeat": 22.5},
        mapped=False,
        records=_record(),
    )
    assert _writes(room) == [21.0]
    room.adapter["spHeat"] = 22.5
    options = {**room.entry.options, "remote_temp": {SERIAL: {"entity_id": SENSOR}}}
    hass.config_entries.async_update_entry(room.entry, options=options)
    await hass.config_entries.async_reload(room.entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    room.coordinator = room.hub.coordinators[SERIAL]
    room.set_unit(spHeat=21.0)
    await room.run(60)
    assert _diag(room)["targets"]["heat"] == 21.0
    assert _writes(room) == [21.0, 22.5]


LEARNED = {SERIAL: {"bias": {"heat": 1.5, "cool": None}, "n": {"heat": 1200.0, "cool": 0.0}}}


async def test_first_target_is_not_taken_from_an_old_answer(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    room = await _setup(hass, fakes, freezer, hass_storage, records=LEARNED)
    room.set_unit(spHeat=23.0)
    await room.run(20, 10)
    assert fakes.rest.sent == []
    assert _diag(room)["targets"]["heat"] is None
    await room.run(10, 10)
    assert _diag(room)["targets"]["heat"] == 23.0
    assert _writes(room) == [24.5]


async def test_target_set_right_after_starting_is_used_at_once(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    room = await _setup(hass, fakes, freezer, hass_storage, records=LEARNED)
    await _set_target(hass, 19)
    assert _writes(room) == [20.5]
    await room.run(60)
    assert _diag(room)["targets"]["heat"] == 19.0


async def test_reload_keeps_the_target_while_the_cloud_reports_the_shifted_value(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    room = await _setup(
        hass,
        fakes,
        freezer,
        hass_storage,
        zone_values={"spHeat": 22.5},
        records=_record(written={"heat": None, "cool": None}),
    )
    room.set_unit(spHeat=21.0)
    await room.run(120)
    assert _diag(room)["targets"]["heat"] == 21.0
    assert _writes(room) == [22.5]


async def test_stopping_the_steerer_twice_is_harmless(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    steerer = room.steerer
    await steerer.async_stop()
    sent = len(fakes.rest.sent)
    await steerer.async_stop()
    assert len(fakes.rest.sent) == sent
    assert _writes(room)[-1] == 21.0


# write timing, rollback and later behaviour


async def test_range_requests_while_a_command_is_sending_keep_both_targets(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    """Turning on, then each side with the other as last shown, as Matterbridge does."""
    record = _record(
        targets={"heat": 18.5, "cool": 25.0},
        written={"heat": 20.0, "cool": 26.5},
        auto_side="heat",
    )
    values = {"operationMode": "autoHeat", "power": 0, "spHeat": 20.0, "spCool": 26.5}
    room = await _setup(
        hass, fakes, freezer, hass_storage, records=record, zone_values=values, profile=True
    )
    sending = asyncio.Event()
    send = fakes.rest.send_command

    async def slow(body: Any) -> Any:
        await sending.wait()
        return await send(body)

    fakes.rest.send_command = slow  # type: ignore[method-assign]
    calls = []
    for service, data in (
        ("set_hvac_mode", {"hvac_mode": "heat_cool"}),
        ("set_temperature", {"target_temp_low": 20.0}),
        ("set_temperature", {"target_temp_high": 25.5}),
    ):
        if service == "set_temperature":
            shown = _attrs(hass)
            data = {k: shown[k] for k in ("target_temp_low", "target_temp_high")} | data
        calls.append(
            hass.async_create_task(
                hass.services.async_call(
                    "climate", service, {"entity_id": ENTITY, **data}, blocking=True
                )
            )
        )
        for _ in range(20):
            await asyncio.sleep(0)
    sending.set()
    await asyncio.gather(*calls)
    assert _diag(room)["targets"] == {"heat": 20.0, "cool": 25.5}


async def _set_target(hass: HomeAssistant, temperature: float) -> None:
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": ENTITY, "temperature": temperature},
        blocking=True,
    )


async def test_a_fahrenheit_table_leaves_steering_in_celsius(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    hass.config.units = US_CUSTOMARY_SYSTEM
    room = await _setup(hass, fakes, freezer, temp=18.5, bias=0.0, fahrenheit_table="standard")
    await _set_target(hass, 70)
    assert _diag(room)["targets"]["heat"] == 21.5
    assert room.steerer.remote_temp == 18.5
    assert _writes(room)[-1] == 21.5
    attrs = _attrs(hass)
    assert (attrs["temperature"], attrs["current_temperature"]) == (70, 66)


async def test_a_failed_send_rolls_the_written_value_back(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    fakes.rest.send_error = CloudError("down")
    with pytest.raises(HomeAssistantError):
        await _set_target(hass, 23)
    assert _diag(room)["written"]["heat"] == 22.5
    assert room.hub.steer_records.record(SERIAL).written["heat"] == 22.5


async def test_written_is_recorded_before_delivery(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    gate, started = asyncio.Event(), asyncio.Event()
    original = fakes.rest.send_command

    async def slow(body: Any) -> Any:
        started.set()
        await gate.wait()
        return await original(body)

    fakes.rest.send_command = slow  # type: ignore[method-assign]
    task = hass.async_create_task(_set_target(hass, 23))
    await started.wait()
    assert _diag(room)["written"]["heat"] == 24.5
    gate.set()
    await task
    assert _diag(room)["written"]["heat"] == 24.5


async def test_stopping_during_an_in_flight_write_still_restores_the_target(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    gate, started = asyncio.Event(), asyncio.Event()
    original = fakes.rest.send_command
    blocked = True

    async def slow(body: Any) -> Any:
        nonlocal blocked
        if blocked:
            blocked = False
            started.set()
            await gate.wait()
        return await original(body)

    fakes.rest.send_command = slow  # type: ignore[method-assign]
    write = hass.async_create_task(_set_target(hass, 23))
    await started.wait()
    unload = hass.async_create_task(hass.config_entries.async_unload(room.entry.entry_id))
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(write, unload, return_exceptions=True)
    await hass.async_block_till_done()
    assert _writes(room)[-2:] == [24.5, 23.0]
    assert room.adapter["spHeat"] == 23.0


async def test_external_change_on_an_unshifted_side_is_detected(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _setup(hass, fakes, freezer)
    await room.run(30)
    room.set_unit(spHeat=23.0)
    await room.run(30)
    assert _diag(room)["targets"]["heat"] == 21.0
    await room.run(120)
    assert _diag(room)["targets"]["heat"] == 23.0
    assert _diag(room)["written"]["heat"] is None
    assert _diag(room)["external_changes"] == 1
    assert _attrs(hass)["temperature"] == 23.0


async def test_target_change_while_off_is_written_and_kept(
    hass: HomeAssistant,
    fakes: Fakes,
    freezer: FrozenDateTimeFactory,
    hass_storage: dict[str, Any],
) -> None:
    records = {SERIAL: {"bias": {"heat": 1.5, "cool": None}, "n": {"heat": 1200, "cool": 0}}}
    room = await _setup(
        hass, fakes, freezer, hass_storage, zone_values={"power": 0}, records=records
    )
    await _set_target(hass, 22)
    assert _writes(room) == [23.5]
    assert _attrs(hass)["temperature"] == 22.0
    await room.run(300)
    assert _attrs(hass)["temperature"] == 22.0
    assert _diag(room)["targets"]["heat"] == 22.0
    assert _diag(room)["external_changes"] == 0


async def test_stale_sensor_holds_the_setpoint_until_it_is_fresh_again(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    before = _writes(room)
    room.sensor = False
    hass.states.async_set(SENSOR, "unavailable", {"unit_of_measurement": "C"})
    room.set_unit(spHeat=23.0)
    await room.run(300)
    assert _diag(room)["lost"] is False
    assert _diag(room)["targets"]["heat"] == 23.0
    assert _writes(room) == before
    room.sensor = True
    await room.run(60)
    assert _writes(room)[-1] == 24.5


async def test_an_external_change_is_not_confirmed_within_the_echo_window(
    hass: HomeAssistant, fakes: Fakes, freezer: FrozenDateTimeFactory
) -> None:
    room = await _converged(hass, fakes, freezer)
    await room.run(120)
    await _set_target(hass, 22)
    await room.run(12, step=12)
    room.set_unit(spHeat=25.0)
    await room.run(60, step=60)
    assert _diag(room)["external_changes"] == 0
    assert _diag(room)["targets"]["heat"] == 22.0
    await room.run(30)
    assert _diag(room)["external_changes"] == 1
    assert _diag(room)["targets"]["heat"] == 25.0
