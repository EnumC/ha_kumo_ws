"""DeviceState patching and the optimistic hold table."""

import logging

import pytest

from custom_components.ha_kumo_ws.pykumo2.domain.enums import FanSpeed, HvacMode
from custom_components.ha_kumo_ws.pykumo2.domain.holds import HoldTable
from custom_components.ha_kumo_ws.pykumo2.domain.state import (
    DeviceState,
    StatePatch,
    WirelessSensor,
    apply_patch,
)
from custom_components.ha_kumo_ws.pykumo2.transport import TransportKind

from .fakes import FakeClock

LOCAL = TransportKind.LOCAL


def _patch(values: dict[str, object], at: float = 1.0) -> StatePatch:
    return StatePatch(source=LOCAL, values=values, at=at)


def test_apply_patch_without_holds() -> None:
    state = DeviceState("REDACTED_SERIAL_1")
    new = apply_patch(state, _patch({"sp_heat": 21.0, "mode": HvacMode.HEAT}, at=5.0), None, 0)
    assert new.sp_heat == 21.0
    assert new.mode is HvacMode.HEAT
    assert new.source is LOCAL
    assert new.updated_at == 5.0
    assert state.sp_heat is None


def test_unknown_and_identity_keys_ignored(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    state = DeviceState("REDACTED_SERIAL_1")
    new = apply_patch(state, _patch({"bogus": 1, "serial": "OTHER", "room_temp": 22.5}), None, 0)
    assert new.serial == "REDACTED_SERIAL_1"
    assert new.room_temp == 22.5
    assert "bogus" in caplog.text


def test_held_key_keeps_optimistic_value() -> None:
    clock = FakeClock()
    holds = HoldTable()
    state = DeviceState("REDACTED_SERIAL_1", sp_heat=22.0, fan_speed=FanSpeed.LOW)
    holds.add("REDACTED_SERIAL_1", {"sp_heat": 22.0}, ttl=12, now=clock.monotonic())
    clock.advance(5)
    new = apply_patch(
        state,
        _patch({"sp_heat": 20.0, "fan_speed": FanSpeed.QUIET}),
        holds,
        clock.monotonic(),
    )
    assert new.sp_heat == 22.0
    assert new.fan_speed is FanSpeed.QUIET
    assert holds.active("REDACTED_SERIAL_1", clock.monotonic()) == {"sp_heat": 22.0}


def test_matching_value_preserves_echo_window() -> None:
    clock = FakeClock()
    holds = HoldTable()
    holds.add("REDACTED_SERIAL_1", {"sp_heat": 22.0}, ttl=12, now=clock.monotonic())
    state = apply_patch(
        DeviceState("REDACTED_SERIAL_1"), _patch({"sp_heat": 22.0}), holds, clock.monotonic()
    )
    assert state.sp_heat == 22.0
    assert holds.active("REDACTED_SERIAL_1", clock.monotonic()) == {"sp_heat": 22.0}
    state = apply_patch(state, _patch({"sp_heat": 19.5}), holds, clock.monotonic())
    assert state.sp_heat == 22.0
    clock.advance(12)
    assert holds.filter("REDACTED_SERIAL_1", {}, clock.monotonic()) == {"sp_heat": 19.5}


def test_hold_expires() -> None:
    clock = FakeClock()
    holds = HoldTable()
    holds.add("REDACTED_SERIAL_1", {"power": True}, ttl=10, now=clock.monotonic())
    clock.advance(10)
    state = apply_patch(
        DeviceState("REDACTED_SERIAL_1"), _patch({"power": False}), holds, clock.monotonic()
    )
    assert state.power is False


def test_holds_are_per_serial() -> None:
    holds = HoldTable()
    holds.add("REDACTED_SERIAL_1", {"power": True}, ttl=10, now=0)
    assert holds.filter("REDACTED_SERIAL_2", {"power": False}, now=1) == {"power": False}
    assert holds.filter("REDACTED_SERIAL_1", {"power": False}, now=1) == {}


def test_rollback_and_clear() -> None:
    holds = HoldTable()
    holds.add("REDACTED_SERIAL_1", {"power": True, "sp_cool": 24.0}, ttl=10, now=0)
    holds.rollback("REDACTED_SERIAL_1", ["power"])
    assert holds.filter("REDACTED_SERIAL_1", {"power": False, "sp_cool": 26.0}, now=1) == {
        "power": False
    }
    holds.clear("REDACTED_SERIAL_1")
    assert holds.filter("REDACTED_SERIAL_1", {"sp_cool": 26.0}, now=1) == {"sp_cool": 26.0}
    holds.rollback("UNKNOWN", ["power"])


def test_effective_properties() -> None:
    sensor = WirelessSensor(index=0, uuid="u1", humidity=40.0)
    state = DeviceState("REDACTED_SERIAL_1", power=False, mode=HvacMode.HEAT, sensors=(sensor,))
    assert state.effective_mode is HvacMode.OFF
    assert state.effective_humidity == 40.0
    assert DeviceState("REDACTED_SERIAL_1", mhk2_humidity=35.0).effective_humidity == 35.0
    assert (
        DeviceState("REDACTED_SERIAL_1", humidity=50.0, sensors=(sensor,)).effective_humidity
        == 50.0
    )


def test_read_started_before_write_cannot_revert_after_ttl() -> None:
    holds = HoldTable()
    since = holds.begin_read()
    holds.add("REDACTED_SERIAL_1", {"sp_heat": 22.0}, ttl=12, now=0)
    # The slow read finishes long after the hold expired.
    assert holds.filter("REDACTED_SERIAL_1", {"sp_heat": 20.0, "room_temp": 21.0}, 100, since) == {
        "room_temp": 21.0
    }
    # A read that confirms the write is accepted.
    assert holds.filter("REDACTED_SERIAL_1", {"sp_heat": 22.0}, 100, since) == {"sp_heat": 22.0}
    # A read started after the write applies normally.
    assert holds.filter("REDACTED_SERIAL_1", {"sp_heat": 20.0}, 100, holds.begin_read()) == {
        "sp_heat": 20.0
    }


def test_push_without_generation_still_subject_to_hold() -> None:
    holds = HoldTable()
    holds.add("REDACTED_SERIAL_1", {"mode": HvacMode.COOL}, ttl=10, now=0)
    assert holds.filter("REDACTED_SERIAL_1", {"mode": HvacMode.HEAT}, 5, holds.begin_read()) == {}
    assert holds.filter("REDACTED_SERIAL_1", {"mode": HvacMode.HEAT}, 11, holds.begin_read()) == {
        "mode": HvacMode.HEAT
    }


def test_newer_hold_replaces_older_and_rollback_keeps_newer() -> None:
    holds = HoldTable()
    old = holds.add("REDACTED_SERIAL_1", {"sp_cool": 24.0, "power": True}, ttl=10, now=0)
    new = holds.add("REDACTED_SERIAL_1", {"sp_cool": 25.0}, ttl=10, now=1)
    assert holds.active("REDACTED_SERIAL_1", 2) == {"sp_cool": 25.0, "power": True}
    assert holds.rollback_token("REDACTED_SERIAL_1", old) == {"power"}
    assert holds.active("REDACTED_SERIAL_1", 2) == {"sp_cool": 25.0}
    assert holds.rollback_token("REDACTED_SERIAL_1", new) == {"sp_cool"}
    assert holds.active("REDACTED_SERIAL_1", 2) == {}


def test_rollback_restores_previous_write_generation() -> None:
    holds = HoldTable()
    since = holds.begin_read()
    holds.add("REDACTED_SERIAL_1", {"sp_heat": 21.0}, ttl=1, now=0)
    failed = holds.add("REDACTED_SERIAL_1", {"sp_heat": 23.0}, ttl=1, now=0)
    holds.rollback_token("REDACTED_SERIAL_1", failed)
    # The earlier successful write still guards against the pre-write read.
    assert holds.filter("REDACTED_SERIAL_1", {"sp_heat": 19.0}, 50, since) == {}
    assert holds.filter("REDACTED_SERIAL_1", {"sp_heat": 21.0}, 50, since) == {"sp_heat": 21.0}


def test_extend_restarts_ttl_for_owner_only() -> None:
    holds = HoldTable()
    first = holds.add("REDACTED_SERIAL_1", {"power": True}, ttl=10, now=0)
    holds.add("REDACTED_SERIAL_1", {"sp_cool": 24.0}, ttl=10, now=0)
    holds.extend("REDACTED_SERIAL_1", first, ttl=10, now=8)
    assert holds.active("REDACTED_SERIAL_1", 15) == {"power": True}


def test_apply_patch_honors_since() -> None:
    holds = HoldTable()
    state = DeviceState("REDACTED_SERIAL_1", mode=HvacMode.COOL)
    since = holds.begin_read()
    holds.add("REDACTED_SERIAL_1", {"mode": HvacMode.COOL}, ttl=1, now=0)
    new = apply_patch(state, _patch({"mode": HvacMode.HEAT, "sp_cool": 25.0}), holds, 60, since)
    assert new.mode is HvacMode.COOL
    assert new.sp_cool == 25.0


def test_in_flight_hold_has_no_expiry() -> None:
    holds = HoldTable()
    token = holds.add("S", {"sp_heat": 23}, 12, 0, in_flight=True)
    assert holds.filter("S", {"sp_heat": 20}, 100) == {}
    holds.extend("S", token, 12, 100)
    assert holds.filter("S", {"sp_heat": 20}, 111) == {}
    assert holds.filter("S", {"sp_heat": 20}, 112) == {"sp_heat": 20}


def test_rollback_restores_previous_hold_and_expiry() -> None:
    holds = HoldTable()
    holds.add("S", {"sp_heat": 22}, 12, 0)
    token = holds.add("S", {"sp_heat": 23}, 12, 2, in_flight=True)
    holds.rollback_token("S", token, now=3)
    assert holds.active("S", 11) == {"sp_heat": 22}
    assert holds.filter("S", {"sp_heat": 20}, 11) == {}
    assert holds.active("S", 12) == {}


def test_confirmed_conflict_latest_and_generation() -> None:
    holds = HoldTable()
    before = holds.begin_read()
    holds.add("S", {"sp_heat": 23}, 12, 0)
    holds.filter("S", {"sp_heat": 23}, 1)
    holds.filter("S", {"sp_heat": 19}, 2)
    holds.filter("S", {"sp_heat": 18}, 3)
    holds.filter("S", {"sp_heat": 20}, 4, before)
    assert holds.expire("S", 12) == {"sp_heat": 18}


def test_conflict_is_dropped_when_a_newer_report_matches() -> None:
    holds = HoldTable()
    holds.add("S", {"power": False}, 10, 0)
    assert holds.filter("S", {"power": False}, 1) == {"power": False}
    assert holds.filter("S", {"power": True}, 2) == {}
    assert holds.filter("S", {"power": False}, 3) == {"power": False}
    assert holds.conflict_deadline("S") is None
    assert holds.expire("S", 10) == {}
    assert not holds.pop_recheck("S")


def test_conflict_after_a_match_is_kept() -> None:
    holds = HoldTable()
    holds.add("S", {"power": False}, 10, 0)
    for at, power in enumerate((False, True, False, True), start=1):
        holds.filter("S", {"power": power}, at)
    assert holds.expire("S", 10) == {"power": True}


def test_contradicted_hold_requests_recheck_once() -> None:
    holds = HoldTable()
    holds.add("S", {"sp_heat": 23}, 10, 0)
    assert holds.filter("S", {"sp_heat": 19}, 1) == {}
    assert holds.conflict_deadline("S") == 10
    assert holds.expire("S", 10) == {}
    assert holds.pop_recheck("S")
    assert not holds.pop_recheck("S")


def test_confirmed_hold_needs_no_recheck() -> None:
    holds = HoldTable()
    holds.add("S", {"sp_heat": 23}, 10, 0)
    holds.filter("S", {"sp_heat": 19}, 1)
    holds.filter("S", {"sp_heat": 23}, 2)
    assert holds.conflict_deadline("S") is None
    holds.expire("S", 10)
    assert not holds.pop_recheck("S")
