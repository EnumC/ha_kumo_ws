"""CloudCallLedger rolling counts, rate-limit headers and admission."""

import httpx
import pytest

from custom_components.ha_kumo_ws.pykumo2.cloud.budget import CATEGORIES, CloudCallLedger

from ..fakes import FakeClock


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def ledger(clock: FakeClock) -> CloudCallLedger:
    return CloudCallLedger(clock)


def test_rolling_window(ledger: CloudCallLedger, clock: FakeClock) -> None:
    ledger.record("get")
    clock.advance(1800)
    ledger.record("command")
    ledger.record("get")
    assert ledger.count_last_hour() == 3
    clock.advance(1800)
    assert ledger.count_last_hour() == 2
    assert ledger.count_last_hour("get") == 1
    counts = ledger.counts_last_hour()
    assert set(counts) == set(CATEGORIES)
    assert counts["command"] == 1
    assert counts["login"] == 0
    assert ledger.total == 3
    assert ledger.total_for("get") == 2


@pytest.mark.parametrize(
    "headers",
    [
        {"x-ratelimit-limit": "50", "x-ratelimit-remaining": "4", "x-ratelimit-reset": "30"},
        {"RateLimit-Limit": "50", "RateLimit-Remaining": "4", "RateLimit-Reset": "30"},
        {"X-Rate-Limit-Limit": "50", "X-Rate-Limit-Remaining": "4", "X-Rate-Limit-Reset": "30"},
        {"RateLimit": "limit=50, remaining=4, reset=30"},
        {"x-ratelimit-limit": "50, 50;w=60", "x-ratelimit-remaining": "4", "ratelimit": "t=30"},
    ],
)
def test_header_variants(
    ledger: CloudCallLedger, clock: FakeClock, headers: dict[str, str]
) -> None:
    ledger.update_from_headers(httpx.Headers(headers))
    assert ledger.limit == 50
    assert ledger.remaining == 4
    assert ledger.reset_at == clock.now() + 30
    assert ledger.seconds_until_reset() == 30


def test_epoch_reset_and_expiry(ledger: CloudCallLedger, clock: FakeClock) -> None:
    epoch = int(clock.now()) + 120
    ledger.update_from_headers({"x-ratelimit-remaining": "0", "x-ratelimit-reset": str(epoch)})
    assert ledger.reset_at == epoch
    assert ledger.remaining == 0
    clock.advance(121)
    assert ledger.remaining is None
    assert ledger.seconds_until_reset() == 0


def test_irrelevant_headers_ignored(ledger: CloudCallLedger) -> None:
    calls: list[int] = []
    ledger.add_listener(lambda: calls.append(1))
    ledger.update_from_headers({"content-type": "application/json", "x-ratelimit-foo": "1"})
    assert ledger.remaining is None
    assert ledger.limit is None
    assert calls == []


def test_allow(ledger: CloudCallLedger) -> None:
    assert ledger.allow(essential=False)
    ledger.update_from_headers({"x-ratelimit-remaining": "6"})
    assert ledger.allow(essential=False)
    ledger.update_from_headers({"x-ratelimit-remaining": "5"})
    assert not ledger.allow(essential=False)
    assert ledger.allow(essential=True)


def test_listener(ledger: CloudCallLedger) -> None:
    calls: list[int] = []
    remove = ledger.add_listener(lambda: calls.append(1))
    ledger.record("login")
    ledger.update_from_headers({"x-ratelimit-remaining": "9"})
    remove()
    ledger.record("login")
    assert len(calls) == 2


def test_low_remaining_without_reset_expires_after_window(
    ledger: CloudCallLedger, clock: FakeClock
) -> None:
    ledger.update_from_headers({"x-ratelimit-remaining": "0"})
    assert ledger.remaining == 0
    assert not ledger.allow(essential=False)
    clock.advance(3599)
    assert ledger.remaining == 0
    clock.advance(1)
    assert ledger.remaining is None
    assert ledger.allow(essential=False)


def test_remaining_with_reset_not_expired_by_window(
    ledger: CloudCallLedger, clock: FakeClock
) -> None:
    ledger.update_from_headers({"x-ratelimit-remaining": "0", "x-ratelimit-reset": "7200"})
    clock.advance(3700)
    assert ledger.remaining == 0
