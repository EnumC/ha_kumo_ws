"""TokenInfo parsing and TokenManager login/refresh decisions."""

import asyncio

import pytest

from custom_components.ha_kumo_ws.pykumo2.cloud.tokens import (
    ACCESS_FALLBACK_S,
    LOGIN_FAILURE_COOLDOWN_S,
    REFRESH_FALLBACK_S,
    TokenInfo,
    TokenManager,
    jwt_claims,
)
from custom_components.ha_kumo_ws.pykumo2.errors import AuthenticationError, CloudError

from ..fakes import FakeClock
from .helpers import make_jwt


def test_jwt_exp_and_user_id() -> None:
    access = make_jwt(id=42, exp=1_700_000_900)
    refresh = make_jwt(exp=1_702_000_000)
    info = TokenInfo.from_tokens(access, refresh, now=1_700_000_000.0)
    assert info.access_expires_at == 1_700_000_900
    assert info.refresh_expires_at == 1_702_000_000
    assert info.user_id == "42"
    assert access not in repr(info)


@pytest.mark.parametrize("token", ["not-a-jwt", "a.!!!.c", "a." + "W10" + ".c", ""])
def test_malformed_jwt_falls_back(token: str) -> None:
    assert jwt_claims(token) == {}
    info = TokenInfo.from_tokens(token or "x", "opaque", now=100.0)
    assert info.access_expires_at == 100.0 + ACCESS_FALLBACK_S
    assert info.refresh_expires_at == 100.0 + REFRESH_FALLBACK_S
    assert info.user_id is None


def test_from_response_shapes() -> None:
    nested = TokenInfo.from_response({"token": {"access": "a1", "refresh": "r1"}}, 0.0)
    top = TokenInfo.from_response({"access": "a2", "refresh": "r2"}, 0.0)
    assert (nested.access, nested.refresh) == ("a1", "r1")
    assert (top.access, top.refresh) == ("a2", "r2")
    with pytest.raises(AuthenticationError):
        TokenInfo.from_response({"token": {}}, 0.0)
    with pytest.raises(AuthenticationError):
        TokenInfo.from_response([], 0.0)


class FakeAuth:
    """Issues JWTs valid for 15 min / 1 day relative to the clock."""

    def __init__(self, clock: FakeClock) -> None:
        self.clock = clock
        self.logins = 0
        self.refreshes = 0
        self.refresh_error: Exception | None = None
        self.login_error: Exception | None = None
        self.omit_refresh = False

    def _issue(self, n: int) -> TokenInfo:
        now = self.clock.now()
        refresh = "" if self.omit_refresh else make_jwt(n=n, exp=now + 86400)
        return TokenInfo.from_tokens(make_jwt(id="u1", n=n, exp=now + 900), refresh, now)

    async def login(self, username: str, password: str) -> TokenInfo:
        assert (username, password) == ("redacted@example.com", "REDACTED_PASSWORD")
        self.logins += 1
        await asyncio.sleep(0)
        if self.login_error is not None:
            raise self.login_error
        return self._issue(self.logins * 100)

    async def refresh(self, refresh_token: str) -> TokenInfo:
        assert refresh_token
        self.refreshes += 1
        await asyncio.sleep(0)
        if self.refresh_error is not None:
            raise self.refresh_error
        return self._issue(self.refreshes)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def auth(clock: FakeClock) -> FakeAuth:
    return FakeAuth(clock)


@pytest.fixture
def manager(auth: FakeAuth, clock: FakeClock) -> TokenManager:
    return TokenManager(auth, "redacted@example.com", "REDACTED_PASSWORD", clock)


async def test_login_then_cached(manager: TokenManager, auth: FakeAuth) -> None:
    assert manager.user_id is None
    first = await manager.async_access_token()
    assert await manager.async_access_token() == first
    assert (auth.logins, auth.refreshes) == (1, 0)
    assert manager.user_id == "u1"
    assert "REDACTED_PASSWORD" not in repr(manager)


async def test_refresh_within_skew(manager: TokenManager, auth: FakeAuth, clock: FakeClock) -> None:
    first = await manager.async_access_token()
    clock.advance(900 - 61)
    assert await manager.async_access_token() == first
    clock.advance(2)
    assert await manager.async_access_token() != first
    assert (auth.logins, auth.refreshes) == (1, 1)


async def test_login_when_refresh_expired(
    manager: TokenManager, auth: FakeAuth, clock: FakeClock
) -> None:
    await manager.async_access_token()
    clock.advance(86400)
    await manager.async_access_token()
    assert (auth.logins, auth.refreshes) == (2, 0)


async def test_concurrent_invalidations_refresh_once(manager: TokenManager, auth: FakeAuth) -> None:
    token = await manager.async_access_token()
    await asyncio.gather(*(manager.async_invalidate(token) for _ in range(5)))
    fresh = await asyncio.gather(*(manager.async_access_token() for _ in range(5)))
    assert auth.refreshes == 1
    assert len(set(fresh)) == 1
    assert fresh[0] != token


async def test_invalidate_stale_token_is_noop(manager: TokenManager, auth: FakeAuth) -> None:
    await manager.async_invalidate("never-issued")
    token = await manager.async_access_token()
    await manager.async_invalidate(token)
    await manager.async_invalidate(token)
    assert auth.refreshes == 1


async def test_refresh_auth_failure_logs_in(
    manager: TokenManager, auth: FakeAuth, clock: FakeClock
) -> None:
    await manager.async_access_token()
    auth.refresh_error = AuthenticationError("rejected")
    clock.advance(900)
    await manager.async_access_token()
    assert (auth.logins, auth.refreshes) == (2, 1)


async def test_refresh_network_failure_propagates(
    manager: TokenManager, auth: FakeAuth, clock: FakeClock
) -> None:
    await manager.async_access_token()
    auth.refresh_error = CloudError("boom")
    clock.advance(900)
    with pytest.raises(CloudError):
        await manager.async_access_token()
    assert auth.logins == 1


async def test_refresh_without_refresh_token_keeps_old(
    manager: TokenManager, auth: FakeAuth, clock: FakeClock
) -> None:
    token = await manager.async_access_token()
    auth.omit_refresh = True
    await manager.async_invalidate(token)
    clock.advance(900)
    await manager.async_access_token()
    assert (auth.logins, auth.refreshes) == (1, 2)


async def test_login_failure_cached_for_cooldown(
    manager: TokenManager, auth: FakeAuth, clock: FakeClock
) -> None:
    auth.login_error = AuthenticationError("bad password")
    for _ in range(3):
        with pytest.raises(AuthenticationError):
            await manager.async_access_token()
    assert auth.logins == 1
    clock.advance(LOGIN_FAILURE_COOLDOWN_S + 1)
    with pytest.raises(AuthenticationError):
        await manager.async_access_token()
    assert auth.logins == 2
    auth.login_error = None
    manager.reset_auth_failure()
    await manager.async_access_token()
    assert auth.logins == 3


async def test_new_credentials_clear_login_failure(manager: TokenManager, auth: FakeAuth) -> None:
    auth.login_error = AuthenticationError("bad password")
    with pytest.raises(AuthenticationError):
        await manager.async_access_token()
    auth.login_error = None
    manager.update_credentials("redacted@example.com", "REDACTED_PASSWORD")
    await manager.async_access_token()
    assert auth.logins == 2


async def test_login_network_error_not_cached(manager: TokenManager, auth: FakeAuth) -> None:
    auth.login_error = CloudError("timeout")
    with pytest.raises(CloudError):
        await manager.async_access_token()
    auth.login_error = None
    await manager.async_access_token()
    assert auth.logins == 2
