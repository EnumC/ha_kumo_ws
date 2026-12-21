"""Tests for optimistic holds that mask stale reads after a command."""

from custom_components.ha_kumo_ws.pykumo2.domain.holds import HoldTable

S = "S1"


def test_unheld_values_pass_through() -> None:
    table = HoldTable()
    assert table.filter(S, {"sp_heat": 20.0}, now=0) == {"sp_heat": 20.0}


def test_stale_read_is_masked_until_hold_expires() -> None:
    table = HoldTable()
    table.add(S, {"sp_heat": 22.0}, ttl=10, now=0)
    assert table.filter(S, {"sp_heat": 20.0}, now=1) == {}
    assert table.active(S, now=1) == {"sp_heat": 22.0}
    assert table.active(S, now=11) == {}


def test_contradicted_hold_requests_one_recheck() -> None:
    table = HoldTable()
    table.add(S, {"sp_heat": 22.0}, ttl=10, now=0)
    table.filter(S, {"sp_heat": 20.0}, now=1)
    assert table.conflict_deadline(S) == 10
    assert table.expire(S, now=10) == {}
    assert table.pop_recheck(S) is True
    assert table.pop_recheck(S) is False


def test_confirmed_hold_then_conflict_is_released_on_expiry() -> None:
    # The unit confirmed our value, then someone changed it (e.g. the remote).
    table = HoldTable()
    table.add(S, {"fan_speed": "low"}, ttl=10, now=0)
    assert table.filter(S, {"fan_speed": "low"}, now=1) == {"fan_speed": "low"}
    assert table.filter(S, {"fan_speed": "quiet"}, now=2) == {}
    assert table.filter(S, {}, now=10) == {"fan_speed": "quiet"}
    assert table.pop_recheck(S) is False


def test_in_flight_hold_never_expires_until_extended() -> None:
    table = HoldTable()
    token = table.add(S, {"power": True}, ttl=5, now=0, in_flight=True)
    assert table.active(S, now=1_000_000) == {"power": True}
    table.extend(S, token, ttl=5, now=100)
    assert table.active(S, now=104) == {"power": True}
    assert table.active(S, now=105) == {}


def test_read_started_before_write_is_ignored_after_hold_expires() -> None:
    table = HoldTable()
    since = table.begin_read()
    table.add(S, {"mode": "heat"}, ttl=1, now=0)
    # The hold has expired, but this read began before the write: drop the stale value.
    assert table.filter(S, {"mode": "cool"}, now=5, since=since) == {}
    # A read that began after the write is trusted.
    assert table.filter(S, {"mode": "cool"}, now=5, since=table.begin_read()) == {"mode": "cool"}


def test_rollback_releases_holds() -> None:
    table = HoldTable()
    table.add(S, {"sp_heat": 22.0, "power": True}, ttl=10, now=0)
    table.rollback(S, ["sp_heat"])
    assert table.active(S, now=1) == {"power": True}
    table.rollback(S, ["power"])
    assert table.active(S, now=1) == {}
    table.rollback("unknown", ["x"])


def test_rollback_token_restores_previous_hold() -> None:
    table = HoldTable()
    table.add(S, {"sp_heat": 21.0}, ttl=10, now=0)
    failed = table.add(S, {"sp_heat": 23.0}, ttl=10, now=1)
    assert table.rollback_token(S, failed, now=2) == {"sp_heat"}
    assert table.active(S, now=2) == {"sp_heat": 21.0}


def test_rollback_token_drops_expired_previous_hold() -> None:
    table = HoldTable()
    table.add(S, {"sp_heat": 21.0}, ttl=1, now=0)
    failed = table.add(S, {"sp_heat": 23.0}, ttl=10, now=1)
    table.rollback_token(S, failed, now=5)
    assert table.active(S, now=5) == {}


def test_rollback_token_only_touches_its_own_keys() -> None:
    table = HoldTable()
    keep = table.add(S, {"power": True}, ttl=10, now=0)
    failed = table.add(S, {"sp_heat": 23.0}, ttl=10, now=0)
    assert table.rollback_token(S, failed, now=1) == {"sp_heat"}
    assert table.active(S, now=1) == {"power": True}
    assert table.rollback_token(S, keep, keys=["other"], now=1) == set()


def test_clear_forgets_everything_for_serial() -> None:
    table = HoldTable()
    table.add(S, {"power": True}, ttl=10, now=0)
    table.add("S2", {"power": False}, ttl=10, now=0)
    table.clear(S)
    assert table.active(S, now=1) == {}
    assert table.active("S2", now=1) == {"power": False}
