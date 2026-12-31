"""HealthTracker circuit states and probe backoff."""

import random

import pytest

from custom_components.ha_kumo_ws.pykumo2.errors import LocalAuthError, LocalTimeoutError
from custom_components.ha_kumo_ws.pykumo2.routing.health import CircuitState, HealthTracker

from ..fakes import FakeClock


class EdgeRandom(random.Random):
    """uniform() always returns one bound."""

    def __init__(self, high: bool) -> None:
        super().__init__(0)
        self.high = high

    def uniform(self, a: float, b: float) -> float:
        return b if self.high else a


def _delay(tracker: HealthTracker, clock: FakeClock) -> float:
    assert tracker.next_probe_at is not None
    return tracker.next_probe_at - clock.monotonic()


def test_degrade_then_open() -> None:
    clock = FakeClock()
    tracker = HealthTracker(clock)
    assert tracker.state is CircuitState.CLOSED
    tracker.record_failure(LocalTimeoutError())
    assert tracker.state is CircuitState.DEGRADED
    tracker.record_success()
    assert tracker.state is CircuitState.CLOSED
    for _ in range(3):
        tracker.record_failure(LocalTimeoutError())
    assert tracker.state is CircuitState.OPEN
    assert tracker.is_open


@pytest.mark.parametrize("high", [False, True])
def test_backoff_doubles_with_jitter_and_caps(high: bool) -> None:
    clock = FakeClock()
    tracker = HealthTracker(clock, rng=EdgeRandom(high))
    for _ in range(3):
        tracker.record_failure(LocalTimeoutError())
    factor = 1.1 if high else 0.9
    assert _delay(tracker, clock) == pytest.approx(60 * factor)
    for base in (120, 240, 480, 900, 900, 900):
        clock.advance(_delay(tracker, clock))
        assert tracker.probe_due
        assert tracker.state is CircuitState.HALF_OPEN
        tracker.record_failure(LocalTimeoutError())
        assert _delay(tracker, clock) == pytest.approx(min(base * factor, 900))
    assert _delay(tracker, clock) <= 900


def test_random_jitter_bounds() -> None:
    clock = FakeClock()
    tracker = HealthTracker(clock, rng=random.Random(7))
    tracker.trip()
    base = 60.0
    for _ in range(12):
        delay = _delay(tracker, clock)
        assert base * 0.9 <= delay <= min(base * 1.1, 900)
        clock.advance(delay)
        tracker.record_failure(None)
        base = min(base * 2, 900)


def test_recovery_needs_two_successes_and_failure_resets() -> None:
    clock = FakeClock()
    tracker = HealthTracker(clock, rng=EdgeRandom(False))
    tracker.trip()
    tracker.record_success()
    assert tracker.is_open
    assert tracker.state is CircuitState.HALF_OPEN
    assert _delay(tracker, clock) == pytest.approx(54)
    tracker.record_failure(LocalTimeoutError())
    assert tracker.probe_successes == 0
    assert _delay(tracker, clock) == pytest.approx(108)
    tracker.record_success()
    tracker.record_success()
    assert tracker.state is CircuitState.CLOSED
    assert tracker.next_probe_at is None


def test_auth_failure_counter_and_request_probe() -> None:
    clock = FakeClock()
    tracker = HealthTracker(clock)
    tracker.record_failure(LocalAuthError())
    tracker.record_failure(LocalAuthError())
    assert tracker.consecutive_auth_failures == 2
    tracker.record_failure(LocalTimeoutError())
    assert tracker.consecutive_auth_failures == 0
    assert not tracker.probe_due
    tracker.request_probe()
    assert tracker.probe_due
    tracker.reset()
    assert tracker.state is CircuitState.CLOSED
    assert tracker.consecutive_failures == 0
