"""CloudLeaseManager acquire, cooldown release and permanent holds."""

import asyncio

import pytest

from custom_components.ha_kumo_ws.pykumo2.errors import CloudError
from custom_components.ha_kumo_ws.pykumo2.routing.session_manager import (
    BACKOFF_INITIAL_S,
    BACKOFF_MAX_S,
    CloudLeaseManager,
)
from custom_components.ha_kumo_ws.pykumo2.transport import LeaseReason

from ..fakes import FakeClock
from .fakes import FakeCloud, FakeTimers, settle


def _manager() -> tuple[CloudLeaseManager, FakeCloud, FakeTimers]:
    clock = FakeClock()
    cloud = FakeCloud(clock)
    timers = FakeTimers(clock)
    return CloudLeaseManager(cloud, clock, sleep=timers.sleep), cloud, timers


async def test_fallback_release_after_cooldown() -> None:
    leases, cloud, timers = _manager()
    await leases.async_enter_fallback("S1")
    await leases.async_enter_fallback("S1")
    assert cloud.calls == [("acquire", "S1", LeaseReason.FALLBACK)]
    await leases.async_leave_fallback("S1")
    assert leases.release_pending("S1")
    await timers.advance(599)
    assert leases.is_leased("S1")
    await timers.advance(2)
    assert not leases.is_leased("S1")
    assert cloud.calls[-1] == ("release", "S1", LeaseReason.FALLBACK)


async def test_reenter_cancels_release() -> None:
    leases, cloud, timers = _manager()
    await leases.async_enter_fallback("S1")
    await leases.async_leave_fallback("S1")
    await timers.advance(300)
    await leases.async_enter_fallback("S1")
    await timers.advance(1000)
    assert leases.leased == {"S1"}
    assert cloud.count("acquire") == 1
    assert cloud.count("release") == 0


async def test_permanent_and_close() -> None:
    leases, cloud, timers = _manager()
    await leases.async_hold_permanent("S1")
    await leases.async_leave_fallback("S1")
    await timers.advance(1000)
    assert leases.is_leased("S1")
    await leases.async_enter_fallback("S2")
    await leases.async_leave_fallback("S2")
    await leases.async_close()
    await timers.advance(1000)
    assert leases.leased == frozenset()
    assert sorted(c for c in cloud.calls if c[0] == "release") == [
        ("release", "S1", LeaseReason.CLOUD_ONLY),
        ("release", "S2", LeaseReason.FALLBACK),
    ]


async def test_failed_acquire_backs_off_and_resets_on_success() -> None:
    leases, cloud, timers = _manager()
    cloud.acquire_error = CloudError("down")
    with pytest.raises(CloudError):
        await leases.async_enter_fallback("S1")
    for _ in range(5):
        await leases.async_enter_fallback("S1")
        await leases.async_hold_permanent("S1")
    assert cloud.count("acquire") == 1
    await timers.advance(BACKOFF_INITIAL_S + 1)
    with pytest.raises(CloudError):
        await leases.async_enter_fallback("S1")
    await timers.advance(BACKOFF_INITIAL_S + 1)
    await leases.async_enter_fallback("S1")
    assert cloud.count("acquire") == 2
    await timers.advance(BACKOFF_INITIAL_S)
    cloud.acquire_error = None
    await leases.async_enter_fallback("S1")
    assert leases.is_leased("S1")
    assert cloud.count("acquire") == 3
    await leases.async_drop("S1")
    cloud.acquire_error = CloudError("down")
    with pytest.raises(CloudError):
        await leases.async_enter_fallback("S1")
    await timers.advance(BACKOFF_INITIAL_S + 1)
    with pytest.raises(CloudError):
        await leases.async_enter_fallback("S1")


async def test_backoff_caps_at_max() -> None:
    leases, cloud, timers = _manager()
    cloud.acquire_error = CloudError("down")
    for _ in range(12):
        await timers.advance(BACKOFF_MAX_S + 1)
        with pytest.raises(CloudError):
            await leases.async_enter_fallback("S1")
    assert leases.retry_at("S1") == timers.clock.monotonic() + BACKOFF_MAX_S


async def test_permanent_passes_want_profile() -> None:
    leases, cloud, _ = _manager()
    await leases.async_hold_permanent("S1", want_profile=True)
    assert cloud.profile_requests == ["S1"]


async def test_cancelled_acquire_releases() -> None:
    leases, cloud, _ = _manager()
    cloud.acquire_gate = asyncio.Event()
    task = asyncio.create_task(leases.async_enter_fallback("S1"))
    await settle()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not leases.is_leased("S1")
    assert cloud.calls[-1] == ("release", "S1", LeaseReason.FALLBACK)


async def test_concurrent_fallback_and_permanent_leave_no_orphan() -> None:
    leases, cloud, _ = _manager()
    cloud.acquire_gate = asyncio.Event()
    tasks = [
        asyncio.create_task(leases.async_enter_fallback("S1")),
        asyncio.create_task(leases.async_hold_permanent("S1")),
    ]
    await settle()
    cloud.acquire_gate.set()
    await asyncio.gather(*tasks)
    await leases.async_close()
    acquired = sorted(c[2] for c in cloud.calls if c[0] == "acquire")
    released = sorted(c[2] for c in cloud.calls if c[0] == "release")
    assert acquired == released
