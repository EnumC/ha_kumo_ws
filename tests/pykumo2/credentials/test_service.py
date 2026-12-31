"""CredentialService, provider and repository behaviour."""

import asyncio
import logging
from collections.abc import Mapping, Sequence
from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.credentials.models import Secret, UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.credentials.provider import (
    CloudCredentialProvider,
    CloudUnitInfo,
)
from custom_components.ha_kumo_ws.pykumo2.credentials.repository import (
    InMemoryCredentialRepository,
    StoredCredentials,
    from_json_dict,
    to_json_dict,
)
from custom_components.ha_kumo_ws.pykumo2.credentials.service import CredentialService
from custom_components.ha_kumo_ws.pykumo2.errors import (
    AuthenticationError,
    CloudError,
    RateLimitedError,
)
from tests.pykumo2.fakes import FakeClock

PW1 = "dGVzdA=="
PW2 = "dGVzdDI="
C1 = "0123456789ABCDEF01234567"
C2 = "FEDCBA9876543210FEDCBA98"


def _u(serial: str = "S1", pw: str = PW1, crypto: str = C1, **kw: Any) -> UnitCredentials:
    return UnitCredentials(
        serial=serial, password_b64=Secret(pw), crypto_serial_hex=Secret(crypto), **kw
    )


class FakeProber:
    def __init__(self, good: set[tuple[str, str]]) -> None:
        self.good = good
        self.calls: list[tuple[str, str]] = []

    async def probe(self, creds: UnitCredentials) -> bool:
        pair = (creds.password_b64.reveal(), creds.crypto_serial_hex.reveal())
        self.calls.append(pair)
        return pair in self.good


class FakeCloud:
    def __init__(self, crypto: dict[str, str | None], passwords: dict[str, str]) -> None:
        self.infos = [CloudUnitInfo(serial=s, label=f"L{s}", mac="m", site_id="x") for s in crypto]
        self.crypto = crypto
        self.passwords = passwords
        self.fetches = 0
        self.fail = False

    async def async_list_units(self) -> list[CloudUnitInfo]:
        self.fetches += 1
        if self.fail:
            raise AuthenticationError("x")
        return self.infos

    async def async_crypto_serial(self, serial: str) -> str | None:
        return self.crypto.get(serial)

    async def async_passwords(self, serials: Sequence[str], timeout: float) -> Mapping[str, str]:  # noqa: ASYNC109
        return {s: self.passwords[s] for s in serials if s in self.passwords}


def _service(
    *,
    cloud: FakeCloud | None = None,
    prober: FakeProber | None = None,
    clock: FakeClock | None = None,
    repo: InMemoryCredentialRepository | None = None,
) -> CredentialService:
    clock = clock or FakeClock()
    provider = CloudCredentialProvider(cloud, cloud, cloud, clock) if cloud else None
    return CredentialService(
        repo or InMemoryCredentialRepository(), provider=provider, prober=prober, clock=clock
    )


async def test_new_unit_added_and_empty_never_overwrites() -> None:
    svc = _service()
    report = await svc.async_merge([_u(label="A", address="10.0.0.5")])
    assert report.added == ["S1"]
    empty = UnitCredentials(serial="S1", password_b64=Secret(""), crypto_serial_hex=Secret(""))
    report = await svc.async_merge([empty])
    assert report.rejected == {}
    got = svc.get("S1")
    assert got is not None
    assert got.password_b64.reveal() == PW1
    assert got.label == "A"
    assert got.address == "10.0.0.5"


async def test_empty_unknown_rejected_and_invalid_rejected() -> None:
    svc = _service()
    empty = UnitCredentials(serial="E", password_b64=Secret(""), crypto_serial_hex=Secret(""))
    report = await svc.async_merge([empty, _u("B", pw="!!!notb64")])
    assert report.rejected == {"E": "missing_secrets", "B": "invalid_credentials"}
    assert not svc.all()


async def test_newest_nonempty_metadata_wins_and_pair_is_unit() -> None:
    svc = _service()
    await svc.async_merge([_u(label="A", mac="m1")])
    await svc.async_merge([_u(pw=PW2, crypto=C2, label="", mac="m2")])
    got = svc.get("S1")
    assert got is not None
    assert (got.password_b64.reveal(), got.crypto_serial_hex.reveal()) == (PW2, C2)
    assert (got.label, got.mac) == ("A", "m2")
    assert got.verified_at is None


async def test_candidate_verified_commits_with_timestamp() -> None:
    clock = FakeClock()
    prober = FakeProber({(PW2, C2)})
    svc = _service(prober=prober, clock=clock)
    await svc.async_merge([_u(address="10.0.0.5")])
    report = await svc.async_merge([_u(pw=PW2, crypto=C2)])
    assert report.updated == ["S1"]
    got = svc.get("S1")
    assert got is not None
    assert got.password_b64.reveal() == PW2
    assert got.verified_at == clock.now()


async def test_failing_candidate_keeps_working_old_pair() -> None:
    svc = _service(prober=FakeProber({(PW1, C1)}))
    await svc.async_merge([_u(address="10.0.0.5", label="A")])
    report = await svc.async_merge([_u(pw=PW2, crypto=C2, label="B")])
    assert report.kept_old_pair == ["S1"]
    got = svc.get("S1")
    assert got is not None
    assert got.password_b64.reveal() == PW1
    assert got.label == "B"


async def test_unreachable_takes_newest_unverified() -> None:
    svc = _service(prober=FakeProber(set()))
    await svc.async_merge([_u(address="10.0.0.5")])
    report = await svc.async_merge([_u(pw=PW2, crypto=C2)])
    assert report.kept_old_pair == []
    got = svc.get("S1")
    assert got is not None
    assert got.password_b64.reveal() == PW2
    assert got.verified_at is None


async def test_no_address_or_prober_commits_newest_unless_verified() -> None:
    prober = FakeProber(set())
    svc = _service(prober=prober)
    await svc.async_merge([_u()])
    await svc.async_merge([_u(pw=PW2, crypto=C2)])
    assert prober.calls == []
    got = svc.get("S1")
    assert got is not None
    assert got.verified_at is None
    await svc.async_merge([_u(pw=PW1, crypto=C1)], verified=True)
    got = svc.get("S1")
    assert got is not None
    assert got.verified_at is not None
    assert got.password_b64.reveal() == PW1


async def test_pinned_address_precedence() -> None:
    svc = _service()
    await svc.async_merge([_u(address="10.0.0.5")])
    await svc.async_set_address("S1", "10.0.0.9", pinned=True)
    await svc.async_merge([_u(address="10.0.0.7"), _u("S2")])
    await svc.async_set_address("S1", "10.0.0.8")
    await svc.async_merge([_u()])
    got = svc.get("S1")
    assert got is not None
    assert (got.address, got.address_pinned) == ("10.0.0.9", True)
    await svc.async_clear_pin("S1")
    await svc.async_set_address("S1", "10.0.0.8")
    got = svc.get("S1")
    assert got is not None
    assert (got.address, got.address_pinned) == ("10.0.0.8", False)


async def test_verified_address_beats_import_but_import_beats_cloud_none() -> None:
    svc = _service()
    await svc.async_merge([_u(address="10.0.0.5")])
    await svc.async_mark_verified("S1")
    await svc.async_merge([_u(address="10.0.0.6")])
    got = svc.get("S1")
    assert got is not None
    assert got.address == "10.0.0.5"
    await svc.async_merge([_u("S2", address="10.0.0.20")])
    await svc.async_merge([_u("S2", address="10.0.0.21")])
    got = svc.get("S2")
    assert got is not None
    assert got.address == "10.0.0.21"


async def test_missing_units_kept_and_unchanged_reported() -> None:
    svc = _service()
    await svc.async_merge([_u("A"), _u("B")])
    report = await svc.async_merge([_u("A")])
    assert report.unchanged == ["A"]
    assert set(svc.all()) == {"A", "B"}


async def test_listener_notified_and_unsubscribed() -> None:
    svc = _service()
    seen: list[set[str]] = []
    remove = svc.add_listener(seen.append)
    await svc.async_merge([_u("A"), _u("B")])
    await svc.async_merge([_u("A")])
    await svc.async_set_address("A", "10.0.0.1")
    assert seen == [{"A", "B"}, {"A"}]
    remove()
    await svc.async_mark_verified("A")
    assert len(seen) == 2


async def test_persists_and_reloads() -> None:
    repo = InMemoryCredentialRepository()
    svc = _service(repo=repo)
    await svc.async_merge([_u(label="A")])
    await svc.async_set_meta("S1", model="X", fw="1")
    other = _service(repo=repo)
    await other.async_load()
    assert other.get("S1") == svc.get("S1")
    assert other.meta("S1") == {"model": "X", "fw": "1"}


async def test_meta_serials_include_units_without_credentials() -> None:
    svc = _service()
    await svc.async_set_meta("S9", name="Redacted B")
    assert svc.meta_serials() == ["S9"]
    assert svc.get("S9") is None


def test_json_round_trip() -> None:
    data = StoredCredentials(
        units={"S1": _u(label="A", address="1.2.3.4", address_pinned=True, verified_at=5.0)},
        meta={"S1": {"model": "X"}},
    )
    raw = to_json_dict(data)
    assert raw["version"] == 1
    assert raw["units"]["S1"]["password"] == PW1
    assert from_json_dict(raw) == data
    with pytest.raises(ValueError):
        from_json_dict({"version": 2})


async def test_refresh_without_provider() -> None:
    svc = _service()
    result = await svc.async_request_refresh(["S1"], reason="auth")
    assert result.error == "no_cloud_login"


async def test_refresh_cooldowns_and_force() -> None:
    clock = FakeClock()
    cloud = FakeCloud({"A": C1, "B": C2}, {"A": PW1, "B": PW2})
    svc = _service(cloud=cloud, clock=clock)
    first = await svc.async_request_refresh(["A"], reason="auth")
    assert first.refreshed == ["A"]
    assert svc.get("A") is not None
    again = await svc.async_request_refresh(["A", "B"], reason="auth")
    assert again.skipped_cooldown == ["A", "B"]
    assert cloud.fetches == 1
    clock.advance(1801)
    mixed = await svc.async_request_refresh(["A", "B"], reason="auth")
    assert mixed.skipped_cooldown == ["A"]
    assert mixed.refreshed == ["B"]
    forced = await svc.async_request_refresh(["A", "B"], reason="user", force=True)
    assert forced.refreshed == ["A", "B"]
    clock.advance(6 * 3600 + 1)
    later = await svc.async_request_refresh(["A"], reason="auth")
    assert later.refreshed == ["A"]


async def test_refresh_cloud_errors() -> None:
    cloud = FakeCloud({"A": C1}, {"A": PW1})
    cloud.fail = True
    svc = _service(cloud=cloud)
    result = await svc.async_request_refresh(["A"], reason="auth")
    assert result.error == "auth_failed"


async def test_provider_partial_results() -> None:
    cloud = FakeCloud({"A": C1, "B": None, "C": C2}, {"A": PW1})
    provider = CloudCredentialProvider(cloud, cloud, cloud, FakeClock())
    result = await provider.fetch(["A", "B", "C", "Z"])
    assert [u.serial for u in result.units] == ["A"]
    assert result.units[0].source == "cloud"
    assert result.units[0].label == "LA"
    assert result.missing == {
        "B": "no_crypto_serial",
        "C": "no_password",
        "Z": "not_in_account",
    }
    everything = await provider.fetch()
    assert [u.serial for u in everything.units] == ["A"]


async def test_import_backup_and_kumo_cache_and_export_round_trip() -> None:
    src = _service()
    await src.async_merge([_u("A", label="LA", address="10.0.0.1"), _u("B", pw=PW2, crypto=C2)])
    for text in (src.export_backup(), src.export_kumo_cache()):
        dst = _service()
        report = await dst.async_import(text)
        assert sorted(report.added) == ["A", "B"]
        got = dst.get("A")
        assert got is not None
        assert got.source == "import"
        assert got.address == "10.0.0.1"
        assert got.label == "LA"
    dst = _service()
    report = await dst.async_import("not json")
    assert report.rejected == {"import": "invalid_backup"}
    report = await dst.async_import(
        '{"format":"ha_kumo_ws.credentials","version":1,"units":[{"serial":"Q"}]}'
    )
    assert report.rejected == {"Q": "missing_password"}


async def test_no_secrets_in_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    cloud = FakeCloud({"A": C1, "B": C2}, {"A": PW1, "B": PW2})
    svc = _service(cloud=cloud, prober=FakeProber({(PW1, C1)}))
    await svc.async_request_refresh(["A", "B"], reason="auth", force=True)
    await svc.async_merge([_u("A", pw=PW2, crypto=C2, address="10.0.0.1")])
    await svc.async_import(svc.export_backup())
    assert caplog.records
    for secret in (PW1, PW2, C1, C2):
        assert secret not in caplog.text


class BlockingRepo(InMemoryCredentialRepository):
    """Repository whose saves block until released, once armed."""

    def __init__(self) -> None:
        super().__init__()
        self.armed = False
        self.entered = asyncio.Event()
        self.gate = asyncio.Event()

    async def async_save(self, data: StoredCredentials) -> None:
        if self.armed:
            self.entered.set()
            await self.gate.wait()
        await super().async_save(data)


async def _settle() -> None:
    for _ in range(5):
        await asyncio.sleep(0)


async def test_verified_pair_not_replaced_by_unverified_without_probe() -> None:
    svc = _service()
    await svc.async_merge([_u(address="10.0.0.5")], verified=True)
    report = await svc.async_merge([_u(pw=PW2, crypto=C2, label="new")])
    assert report.rejected == {"S1": "unverified_candidate"}
    assert report.updated == []
    got = svc.get("S1")
    assert got is not None
    assert got.password_b64.reveal() == PW1
    assert got.verified_at is not None
    assert got.label == ""


async def test_verified_pair_kept_when_both_probes_fail() -> None:
    svc = _service(prober=FakeProber(set()))
    await svc.async_merge([_u(address="10.0.0.5")], verified=True)
    report = await svc.async_merge([_u(pw=PW2, crypto=C2)])
    assert report.rejected == {"S1": "unverified_candidate"}
    got = svc.get("S1")
    assert got is not None
    assert got.password_b64.reveal() == PW1
    assert got.verified_at is not None


async def test_verified_pair_replaced_when_flagged_verified() -> None:
    svc = _service()
    await svc.async_merge([_u()], verified=True)
    report = await svc.async_merge([_u(pw=PW2, crypto=C2)], verified=True)
    assert report.updated == ["S1"]
    got = svc.get("S1")
    assert got is not None
    assert got.password_b64.reveal() == PW2


async def test_set_address_pin_check_is_under_lock() -> None:
    repo = BlockingRepo()
    svc = _service(repo=repo)
    await svc.async_merge([_u(address="10.0.0.5")])
    repo.armed = True
    merge = asyncio.create_task(svc.async_merge([_u(label="x")]))
    await repo.entered.wait()
    pin = asyncio.create_task(svc.async_set_address("S1", "10.0.0.9", pinned=True))
    unpinned = asyncio.create_task(svc.async_set_address("S1", "10.0.0.8"))
    await _settle()
    repo.gate.set()
    await asyncio.gather(merge, pin, unpinned)
    got = svc.get("S1")
    assert got is not None
    assert (got.address, got.address_pinned) == ("10.0.0.9", True)


async def test_load_waits_for_in_flight_merge() -> None:
    repo = BlockingRepo()
    svc = _service(repo=repo)
    repo.armed = True
    merge = asyncio.create_task(svc.async_merge([_u(address="10.0.0.5")]))
    await repo.entered.wait()
    load = asyncio.create_task(svc.async_load())
    await _settle()
    repo.gate.set()
    await asyncio.gather(merge, load)
    assert svc.get("S1") is not None


async def test_new_unit_keeps_verified_at_when_not_verified() -> None:
    svc = _service()
    await svc.async_merge([_u(verified_at=42.0)])
    got = svc.get("S1")
    assert got is not None
    assert got.verified_at == 42.0


async def test_backup_restore_keeps_pin_and_verified() -> None:
    src = _service()
    await src.async_merge([_u(address="10.0.0.1")], verified=True)
    await src.async_set_address("S1", "10.0.0.2", pinned=True)
    want = src.get("S1")
    assert want is not None
    dst = _service()
    await dst.async_import(src.export_backup())
    got = dst.get("S1")
    assert got is not None
    assert got.address_pinned is True
    assert got.verified_at == want.verified_at
    assert got.source == "import"


async def test_crypto_error_for_one_serial_does_not_abort_fetch() -> None:
    class Flaky(FakeCloud):
        async def async_crypto_serial(self, serial: str) -> str | None:
            if serial == "A":
                raise CloudError("boom")
            return await super().async_crypto_serial(serial)

    cloud = Flaky({"A": C1, "B": C2}, {"A": PW1, "B": PW2})
    result = await CloudCredentialProvider(cloud, cloud, cloud, FakeClock()).fetch(["A", "B"])
    assert [u.serial for u in result.units] == ["B"]
    assert result.missing == {"A": "crypto_error"}


@pytest.mark.parametrize("exc", [AuthenticationError("x"), RateLimitedError("x")])
async def test_crypto_auth_and_rate_errors_propagate(exc: CloudError) -> None:
    class Failing(FakeCloud):
        async def async_crypto_serial(self, serial: str) -> str | None:
            raise exc

    cloud = Failing({"A": C1}, {"A": PW1})
    with pytest.raises(type(exc)):
        await CloudCredentialProvider(cloud, cloud, cloud, FakeClock()).fetch(["A"])
