"""DeviceLink state machine, leases, backstop and command routing."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.domain.commands import (
    RebootAdapter,
    SetMode,
    SetPower,
    SetRoomTempOffset,
    SetTempSource,
)
from custom_components.ha_kumo_ws.pykumo2.domain.enums import (
    ConnectionMode,
    HvacMode,
    LinkState,
    TempSource,
)
from custom_components.ha_kumo_ws.pykumo2.domain.state import DeviceState, StatePatch
from custom_components.ha_kumo_ws.pykumo2.errors import (
    CloudError,
    CommandNotSupportedError,
    CredentialsMissingError,
    LocalAuthError,
    LocalBusyError,
    LocalTimeoutError,
)
from custom_components.ha_kumo_ws.pykumo2.routing.router import DeviceLink
from custom_components.ha_kumo_ws.pykumo2.transport import LeaseReason, TransportKind

from ..local.test_transport import _transport, _unit
from .fakes import FakeRefresh
from .rig import NODES, PROBE_WAIT, Rig

STATE = DeviceState(serial="S1", power=True, mode=HvacMode.HEAT, sp_heat=21.0)
LOCAL, CLOUD = TransportKind.LOCAL, TransportKind.CLOUD


@pytest.fixture(autouse=True)
async def _close_rigs() -> AsyncIterator[None]:
    """Close every Rig so no lease timer lingers."""
    yield
    await Rig.close_all()


async def _polls(link: DeviceLink, n: int) -> StatePatch:
    patch = None
    for _ in range(n):
        patch = await link.async_poll(NODES)
    assert patch is not None
    return patch


async def _fallback(rig: Rig, error: Exception | None = None) -> None:
    rig.local.fail["S1"] = error or LocalBusyError()
    await _polls(rig.link, 3)
    assert rig.link.state is LinkState.CLOUD_FALLBACK


async def _recovering(rig: Rig) -> None:
    await _fallback(rig)
    del rig.local.fail["S1"]
    for _ in range(2):
        await rig.timers.advance(PROBE_WAIT)
        patch = await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.RECOVERING
    assert patch.source is LOCAL


async def test_single_failure_degrades_without_lease() -> None:
    rig = Rig()
    await rig.start()
    rig.local.fail["S1"] = LocalBusyError()
    patch = await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.LOCAL_DEGRADED
    assert patch.values == {"link_state": LinkState.LOCAL_DEGRADED}
    assert rig.cloud.calls == []
    assert rig.leases.leased == frozenset()
    del rig.local.fail["S1"]
    await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.LOCAL_OK


async def test_three_failures_open_circuit_and_lease_only_that_serial() -> None:
    rig = Rig(serials=("S1", "S2"))
    await rig.start()
    states: list[LinkState] = []
    rig.link.add_listener(states.append)
    rig.local.fail["S1"] = LocalBusyError()
    for _ in range(3):
        await rig.links["S1"].async_poll(NODES)
        await rig.links["S2"].async_poll(NODES)
    assert states == [LinkState.LOCAL_DEGRADED, LinkState.CLOUD_FALLBACK]
    assert rig.links["S2"].state is LinkState.LOCAL_OK
    assert rig.cloud.calls == [("acquire", "S1", LeaseReason.FALLBACK)]
    assert rig.leases.leased == {"S1"}
    assert rig.link.active_transport is CLOUD
    fetches = rig.local.count("fetch")
    await _polls(rig.link, 5)
    assert rig.local.count("fetch") == fetches
    assert rig.cloud.calls == [("acquire", "S1", LeaseReason.FALLBACK)]


async def test_recovery_releases_lease_after_cooldown() -> None:
    rig = Rig()
    await rig.start()
    await _fallback(rig)
    del rig.local.fail["S1"]
    await rig.timers.advance(PROBE_WAIT)
    patch = await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.CLOUD_FALLBACK
    assert rig.local.count("probe") == 1
    assert patch.values == {"link_state": LinkState.CLOUD_FALLBACK}
    await rig.timers.advance(PROBE_WAIT)
    patch = await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.RECOVERING
    assert patch.source is LOCAL
    assert patch.values["room_temp"] == 21.0
    assert rig.leases.release_pending("S1")
    await rig.timers.advance(590)
    await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.RECOVERING
    assert rig.cloud.count("release") == 0
    await rig.timers.advance(20)
    assert rig.cloud.calls[-1] == ("release", "S1", LeaseReason.FALLBACK)
    await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.LOCAL_OK
    assert rig.cloud.count("fetch") == 0


async def test_failure_during_cooldown_returns_to_fallback_without_new_acquire() -> None:
    rig = Rig()
    await rig.start()
    await _recovering(rig)
    rig.local.fail["S1"] = LocalBusyError()
    await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.CLOUD_FALLBACK
    assert not rig.leases.release_pending("S1")
    await rig.timers.advance(1000)
    assert rig.cloud.count("acquire") == 1
    assert rig.cloud.count("release") == 0
    assert rig.leases.is_leased("S1")


async def test_auth_stale_refreshes_once_then_recovers() -> None:
    rig = Rig()
    await rig.start()
    rig.creds.refresh_result = FakeRefresh(refreshed=["S1"])
    rig.creds.on_refresh = lambda: rig.local.fail.pop("S1")
    rig.local.fail["S1"] = LocalAuthError()
    await _polls(rig.link, 3)
    assert rig.link.state is LinkState.AUTH_STALE
    await rig.link.async_drain()
    assert rig.creds.refresh_calls == [(["S1"], "auth_stale")]
    assert rig.local.count("probe") == 1
    await rig.timers.advance(PROBE_WAIT)
    await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.RECOVERING
    assert len(rig.creds.refresh_calls) == 1


async def test_auth_stale_rerequests_refresh_on_failed_probes() -> None:
    """The credential service rate-limits; the link asks again after each failed probe."""
    rig = Rig()
    await rig.start()
    rig.creds.refresh_result = FakeRefresh(error="auth_failed")
    rig.local.fail["S1"] = LocalAuthError()
    await _polls(rig.link, 3)
    await rig.link.async_drain()
    assert len(rig.creds.refresh_calls) == 1
    for _ in range(5):
        await rig.timers.advance(1000)
        await rig.link.async_poll(NODES)
        await rig.link.async_drain()
    assert rig.link.state is LinkState.AUTH_STALE
    assert rig.local.count("probe") == 5
    assert rig.creds.refresh_calls == [(["S1"], "auth_stale")] * 6
    assert rig.link.refresh_error == "auth_failed"
    rig.creds.refresh_result = FakeRefresh()
    await rig.timers.advance(1000)
    await rig.link.async_poll(NODES)
    await rig.link.async_drain()
    assert rig.link.refresh_error == "auth_failed"


async def test_local_only_auth_stale_never_requests_cloud_refresh() -> None:
    rig = Rig(mode=ConnectionMode.LOCAL_ONLY)
    await rig.start()
    rig.local.fail["S1"] = LocalAuthError()
    for _ in range(5):
        with pytest.raises(LocalAuthError):
            await rig.link.async_poll(NODES)
    await rig.link.async_drain()
    assert rig.link.state is LinkState.AUTH_STALE
    assert rig.creds.refresh_calls == []
    assert rig.cloud.calls == []


async def test_address_lost_one_rescan_for_several_units() -> None:
    rig = Rig(serials=("S1", "S2"))
    await rig.start()
    rig.local.good_ip = {"S1": "10.0.0.11", "S2": "10.0.0.12"}
    rig.scanner.found = dict(rig.local.good_ip)
    rig.scanner.gate = asyncio.Event()
    for _ in range(3):
        await rig.links["S1"].async_poll(NODES)
        await rig.links["S2"].async_poll(NODES)
    assert {link.state for link in rig.links.values()} == {LinkState.ADDRESS_LOST}
    await asyncio.sleep(0)
    rig.scanner.gate.set()
    for link in rig.links.values():
        await link.async_drain()
    assert len(rig.scanner.scan_calls) == 1
    assert rig.scanner.match_calls[0][1] == ["S1", "S2"]
    assert rig.local.addresses == rig.local.good_ip
    assert rig.creds.units["S1"].address == "10.0.0.11"
    assert rig.local.count("probe") == 2
    await rig.timers.advance(PROBE_WAIT)
    for link in rig.links.values():
        await link.async_poll(NODES)
        assert link.state is LinkState.RECOVERING
    assert rig.addresses.lost == frozenset()


def _real_local(rig: Rig) -> list[Any]:
    transport, made = _transport()
    transport.add_unit("S1", _unit("S1"))
    rig.local = transport  # type: ignore[assignment]
    rig.links = {"S1": rig._link("S1")}
    return made


@pytest.mark.parametrize(
    ("error", "probes", "expected"),
    [
        (LocalTimeoutError(), 1, LinkState.ADDRESS_LOST),
        (LocalAuthError(), 3, LinkState.AUTH_STALE),
    ],
)
async def test_failed_local_probe_reclassifies_fallback(
    error: Exception, probes: int, expected: LinkState
) -> None:
    rig = Rig()
    made = _real_local(rig)
    await rig.start()
    made[0].handler = lambda _body: LocalBusyError()
    await _polls(rig.link, 3)
    assert rig.link.state is LinkState.CLOUD_FALLBACK
    made[0].handler = lambda _body: error
    for _ in range(probes):
        await rig.timers.advance(1000)
        await rig.link.async_poll(NODES)
    await rig.link.async_drain()
    assert rig.link.state is expected
    assert rig.link.health.last_error is error


async def test_pinned_address_never_rescanned() -> None:
    rig = Rig()
    await rig.start()
    rig.creds.units["S1"].address_pinned = True
    rig.local.fail["S1"] = LocalTimeoutError()
    await _polls(rig.link, 3)
    assert rig.link.state is LinkState.ADDRESS_LOST
    for _ in range(3):
        await rig.timers.advance(1000)
        await rig.link.async_poll(NODES)
        await rig.link.async_drain()
    assert rig.scanner.scan_calls == []
    assert rig.creds.set_calls == []


async def test_local_only_never_touches_cloud_and_raises() -> None:
    rig = Rig(mode=ConnectionMode.LOCAL_ONLY)
    await rig.start()
    rig.local.fail["S1"] = LocalTimeoutError()
    for _ in range(5):
        with pytest.raises(LocalTimeoutError):
            await rig.link.async_poll(NODES)
    await rig.link.async_drain()
    assert rig.link.state is LinkState.ADDRESS_LOST
    rig.local.exec_fail["S1"] = LocalTimeoutError()
    with pytest.raises(LocalTimeoutError):
        await rig.link.async_execute(SetPower(on=True), STATE)
    with pytest.raises(CommandNotSupportedError, match="cloud_disabled"):
        await rig.link.async_execute(SetRoomTempOffset(1.0), STATE)
    del rig.local.fail["S1"]
    del rig.local.exec_fail["S1"]
    await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.LOCAL_OK
    assert await rig.link.async_execute(SetTempSource(TempSource.API), STATE) is LOCAL
    assert rig.cloud.calls == []
    assert rig.leases.leased == frozenset()


async def test_local_only_without_credentials_raises() -> None:
    rig = Rig(mode=ConnectionMode.LOCAL_ONLY)
    rig.local.units.clear()
    await rig.start()
    assert rig.link.state is LinkState.NO_CREDENTIALS
    assert rig.link.active_transport is None
    with pytest.raises(CredentialsMissingError):
        await rig.link.async_poll(NODES)
    rig.local.units.add("S1")
    await rig.link.async_on_credentials_changed()
    assert rig.link.state is LinkState.LOCAL_OK
    assert rig.cloud.calls == []


async def test_auto_without_credentials_uses_cloud_until_they_arrive() -> None:
    rig = Rig()
    rig.local.units.clear()
    await rig.start()
    assert rig.link.state is LinkState.NO_CREDENTIALS
    assert rig.cloud.calls == [("acquire", "S1", LeaseReason.FALLBACK)]
    rig.local.units.add("S1")
    await rig.link.async_on_credentials_changed()
    assert rig.link.state is LinkState.CLOUD_FALLBACK
    assert rig.local.count("probe") == 1
    await rig.timers.advance(PROBE_WAIT)
    await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.RECOVERING


@pytest.mark.parametrize(
    ("mode", "has_local"),
    [(ConnectionMode.CLOUD_ONLY, True), (ConnectionMode.AUTO, False)],
    ids=["cloud_only", "cloud_ws"],
)
async def test_cloud_only_holds_permanent_lease_and_never_touches_local(
    mode: ConnectionMode, has_local: bool
) -> None:
    rig = Rig(mode=mode, has_local=has_local)
    await rig.start()
    assert rig.link.state is LinkState.CLOUD_ONLY
    assert rig.cloud.calls == [("acquire", "S1", LeaseReason.CLOUD_ONLY)]
    await _polls(rig.link, 10)
    assert rig.cloud.count("fetch") == 0
    assert await rig.link.async_execute(SetPower(on=False), STATE) is CLOUD
    with pytest.raises(CommandNotSupportedError, match="not_supported_cloud"):
        await rig.link.async_execute(RebootAdapter(), STATE)
    await rig.timers.advance(901)
    patch = await rig.link.async_poll(NODES)
    assert patch.source is CLOUD
    assert rig.cloud.count("fetch") == 1
    assert rig.local.calls == []
    assert rig.leases.is_leased("S1")


async def test_healthy_steady_state_makes_zero_cloud_calls() -> None:
    rig = Rig(serials=("S1", "S2"))
    await rig.start()
    for _ in range(100):
        await rig.timers.advance(30)
        for link in rig.links.values():
            patch = await link.async_poll(NODES)
            assert patch.source is LOCAL
    assert await rig.link.async_execute(SetPower(on=True), STATE) is LOCAL
    assert rig.cloud.calls == []
    assert rig.creds.refresh_calls == []
    assert rig.scanner.scan_calls == []
    assert rig.leases.leased == frozenset()


async def test_command_routing() -> None:
    rig = Rig()
    await rig.start()
    assert await rig.link.async_execute(SetPower(on=True), STATE) is LOCAL
    with pytest.raises(ValueError):
        await rig.link.async_execute(SetMode(HvacMode.DRY), STATE)
    rig.local.exec_fail["S1"] = LocalTimeoutError()
    assert await rig.link.async_execute(SetPower(on=True), STATE) is CLOUD
    assert rig.cloud.calls == [("execute", "S1", SetPower(on=True))]
    assert rig.link.state is LinkState.LOCAL_DEGRADED
    with pytest.raises(LocalTimeoutError):
        await rig.link.async_execute(RebootAdapter(), STATE)
    del rig.local.exec_fail["S1"]
    await _fallback(rig)
    for cmd in (SetTempSource(TempSource.API), RebootAdapter()):
        with pytest.raises(CommandNotSupportedError, match="local_unavailable"):
            await rig.link.async_execute(cmd, STATE)
    assert await rig.link.async_execute(SetPower(on=False), STATE) is CLOUD


async def test_backstop_fetch_only_after_quiet_period() -> None:
    rig = Rig()
    await rig.start()
    await _fallback(rig)
    await rig.timers.advance(500)
    await rig.link.async_poll(NODES)
    push = StatePatch(source=CLOUD, values={"room_temp": 20.0}, at=0.0)
    assert rig.link.on_push(push) is push
    await rig.timers.advance(899)
    await rig.link.async_poll(NODES)
    assert rig.cloud.count("fetch") == 0
    await rig.timers.advance(2)
    patch = await rig.link.async_poll(NODES)
    assert rig.cloud.count("fetch") == 1
    assert patch.values["link_state"] is LinkState.CLOUD_FALLBACK
    await rig.link.async_poll(NODES)
    assert rig.cloud.count("fetch") == 1


async def test_request_backstop_fetches_on_next_poll() -> None:
    rig = Rig()
    await rig.start()
    await _fallback(rig)
    await rig.link.async_poll(NODES)
    assert rig.cloud.count("fetch") == 0
    rig.link.request_backstop()
    await rig.link.async_poll(NODES)
    assert rig.cloud.count("fetch") == 1


async def test_request_status_reuses_the_held_lease() -> None:
    rig = Rig()
    await rig.start()
    await rig.link.async_request_status()
    assert rig.cloud.count("acquire") == 0
    await _fallback(rig)
    before = rig.cloud.count("acquire")
    await rig.link.async_request_status()
    assert rig.cloud.count("acquire") == before + 1
    assert rig.cloud.calls[-1] == ("acquire", "S1", LeaseReason.FALLBACK)
    await rig.link.async_close()
    assert rig.cloud.count("release") == 1


async def test_close_releases_lease() -> None:
    rig = Rig()
    await rig.start()
    await _fallback(rig)
    await rig.link.async_close()
    assert rig.cloud.calls[-1] == ("release", "S1", LeaseReason.FALLBACK)


async def test_failed_lease_backs_off_instead_of_every_poll() -> None:
    rig = Rig()
    await rig.start()
    rig.cloud.acquire_error = CloudError("down")
    await _fallback(rig)
    await _polls(rig.link, 10)
    assert rig.cloud.count("acquire") == 1
    await rig.timers.advance(31)
    await _polls(rig.link, 3)
    assert rig.cloud.count("acquire") == 2
    rig.cloud.acquire_error = None
    await rig.timers.advance(61)
    await _polls(rig.link, 3)
    assert rig.cloud.count("acquire") == 3
    assert rig.leases.is_leased("S1")


async def test_local_success_while_open_releases_lease() -> None:
    """A command started while healthy finishes after concurrent polls opened the circuit."""
    rig = Rig()
    await rig.start()
    rig.local.exec_gate = asyncio.Event()
    command = asyncio.create_task(rig.link.async_execute(SetPower(on=True), STATE))
    await asyncio.sleep(0)
    await _fallback(rig)
    assert rig.leases.is_leased("S1")
    del rig.local.fail["S1"]
    rig.local.exec_gate.set()
    assert await command is LOCAL
    assert rig.link.state is LinkState.RECOVERING
    assert rig.leases.release_pending("S1")
    await rig.timers.advance(601)
    assert not rig.leases.is_leased("S1")
    await rig.link.async_poll(NODES)
    assert rig.link.state is LinkState.LOCAL_OK


async def test_failed_backstop_backs_off_without_raising() -> None:
    rig = Rig()
    await rig.start()
    await _fallback(rig)
    rig.cloud.fetch_error = CloudError("zones down")
    await rig.timers.advance(901)
    patch = await rig.link.async_poll(NODES)
    assert patch.values == {"link_state": LinkState.CLOUD_FALLBACK}
    await _polls(rig.link, 5)
    assert rig.cloud.count("fetch") == 1
    rig.cloud.fetch_error = None
    await rig.timers.advance(901)
    patch = await rig.link.async_poll(NODES)
    assert patch.source is CLOUD
    assert rig.cloud.count("fetch") == 2


async def test_cloud_only_requests_profile_when_needed() -> None:
    rig = Rig(mode=ConnectionMode.CLOUD_ONLY)
    rig.link.need_profile = True
    await rig.start()
    assert rig.cloud.profile_requests == ["S1"]


async def test_missing_profile_retries_on_live_lease_with_bounded_backoff() -> None:
    rig = Rig(mode=ConnectionMode.CLOUD_ONLY)
    rig.link.need_profile = True
    await rig.start()
    for delay in (60, 120, 240, 480, 960, 1920, 3600, 3600):
        count = len(rig.cloud.profile_requests)
        await rig.timers.advance(delay - 1)
        await rig.link.async_poll(NODES)
        assert len(rig.cloud.profile_requests) == count
        await rig.timers.advance(1)
        await rig.link.async_poll(NODES)
        assert len(rig.cloud.profile_requests) == count + 1
    assert rig.cloud.count("acquire") == 1
    rig.link.on_push(StatePatch(source=CLOUD, values={"capabilities": {}}, at=0))
    await rig.timers.advance(7200)
    await rig.link.async_poll(NODES)
    assert len(rig.cloud.profile_requests) == 9
    rig.link.need_profile = True
    await rig.link.async_close()
    await rig.timers.advance(7200)
    await rig.link.async_poll(NODES)
    assert len(rig.cloud.profile_requests) == 9


async def test_profile_retry_failure_keeps_lease_and_backoff() -> None:
    rig = Rig(mode=ConnectionMode.CLOUD_ONLY)
    rig.link.need_profile = True
    await rig.start()
    rig.cloud.acquire_error = CloudError("unavailable")
    await rig.timers.advance(60)
    await rig.link.async_poll(NODES)
    assert rig.leases.is_leased("S1")
    assert len(rig.cloud.profile_requests) == 2
    await rig.link.async_poll(NODES)
    assert len(rig.cloud.profile_requests) == 2
    rig.cloud.acquire_error = None
    await rig.timers.advance(120)
    await rig.link.async_poll(NODES)
    assert len(rig.cloud.profile_requests) == 3
