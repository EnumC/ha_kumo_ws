"""AddressResolver: pinned, DHCP hint, shared rate-limited rescan."""

import asyncio

from custom_components.ha_kumo_ws.pykumo2.routing.address import AddressResolver

from ..fakes import FakeClock
from .fakes import FakeCreds, FakeLocal, FakeScanner, settle


def _resolver(
    *serials: str,
) -> tuple[AddressResolver, FakeCreds, FakeLocal, FakeScanner, FakeClock]:
    clock = FakeClock()
    creds, local, scanner = FakeCreds(*serials), FakeLocal(*serials), FakeScanner()
    resolver = AddressResolver(creds, local, scanner, clock, cidrs_provider=lambda: ["10.0.0.0/24"])
    return resolver, creds, local, scanner, clock


async def test_pinned_is_returned_without_scan() -> None:
    resolver, creds, _local, scanner, _clock = _resolver("S1")
    creds.units["S1"].address = "10.0.0.50"
    creds.units["S1"].address_pinned = True
    resolver.mark_lost("S1")
    assert await resolver.async_resolve("S1") == "10.0.0.50"
    assert scanner.scan_calls == []
    assert creds.set_calls == []


async def test_dhcp_hint_probed_before_rescan() -> None:
    resolver, creds, local, scanner, _clock = _resolver("S1")
    local.good_ip["S1"] = "10.0.0.9"
    resolver.note_dhcp("S1", "10.0.0.9")
    resolver.mark_lost("S1")
    assert await resolver.async_resolve("S1") == "10.0.0.9"
    assert scanner.scan_calls == []
    assert creds.set_calls == [("S1", "10.0.0.9", False)]
    assert "S1" not in resolver.lost


async def test_bad_hint_reverts_and_rescans() -> None:
    resolver, creds, local, scanner, _clock = _resolver("S1")
    local.good_ip["S1"] = "10.0.0.7"
    scanner.found = {"S1": "10.0.0.7"}
    resolver.note_dhcp("S1", "10.0.0.8")
    resolver.mark_lost("S1")
    assert await resolver.async_resolve("S1") == "10.0.0.7"
    assert len(scanner.scan_calls) == 1
    assert local.addresses["S1"] == "10.0.0.7"
    assert creds.units["S1"].address == "10.0.0.7"


async def test_concurrent_callers_share_one_rate_limited_rescan() -> None:
    resolver, creds, local, scanner, clock = _resolver("S1", "S2", "S3")
    scanner.found = {"S1": "10.0.0.11", "S2": "10.0.0.12"}
    scanner.gate = asyncio.Event()
    resolver.mark_lost("S1")
    resolver.mark_lost("S2")
    t1 = asyncio.create_task(resolver.async_resolve("S1"))
    t2 = asyncio.create_task(resolver.async_resolve("S2"))
    await settle()
    scanner.gate.set()
    assert await asyncio.gather(t1, t2) == ["10.0.0.11", "10.0.0.12"]
    assert len(scanner.scan_calls) == 1
    assert scanner.match_calls[0][1] == ["S1", "S2"]
    assert local.addresses == {"S1": "10.0.0.11", "S2": "10.0.0.12"}
    assert {(s, a) for s, a, _ in creds.set_calls} == {("S1", "10.0.0.11"), ("S2", "10.0.0.12")}
    resolver.mark_lost("S3")
    clock.advance(899)
    assert await resolver.async_resolve("S3") is None
    assert len(scanner.scan_calls) == 1
    clock.advance(2)
    scanner.found["S3"] = "10.0.0.13"
    assert await resolver.async_resolve("S3") == "10.0.0.13"
    assert len(scanner.scan_calls) == 2


async def test_pinned_units_excluded_from_match() -> None:
    resolver, creds, _local, scanner, _clock = _resolver("S1", "S2")
    creds.units["S1"].address_pinned = True
    scanner.found = {"S1": "10.0.0.99", "S2": "10.0.0.12"}
    resolver.mark_lost("S1")
    resolver.mark_lost("S2")
    assert await resolver.async_resolve("S2") == "10.0.0.12"
    assert scanner.match_calls[0][1] == ["S2"]
    assert creds.units["S1"].address == "10.0.0.1"
