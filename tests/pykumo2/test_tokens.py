"""TokenManager: stored refresh tokens instead of a password."""

import base64
import json

import pytest

from custom_components.ha_kumo_ws.pykumo2.cloud.tokens import TokenInfo, TokenManager
from custom_components.ha_kumo_ws.pykumo2.errors import AuthenticationError

NOW = 1_800_000_000.0
YEAR = 365 * 86400


def _jwt(exp: float, sub: str) -> str:
    def part(obj: object) -> str:
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{part({'alg': 'none'})}.{part({'exp': exp, 'sub': sub, 'id': 'u1'})}.sig"


class Clock:
    def __init__(self) -> None:
        self.t = NOW

    def now(self) -> float:
        return self.t

    def monotonic(self) -> float:
        return self.t


class Auth:
    """Fake Kumo auth: every login and refresh issues a new refresh token."""

    def __init__(self, clock: Clock, *, reject_refresh: bool = False) -> None:
        self.clock = clock
        self.reject_refresh = reject_refresh
        self.logins = 0
        self.refreshed: list[str] = []
        self.issued = 0

    def _pair(self) -> TokenInfo:
        self.issued += 1
        now = self.clock.now()
        access = _jwt(now + 1200, f"a{self.issued}")
        refresh = _jwt(now + YEAR, f"r{self.issued}")
        return TokenInfo.from_tokens(access, refresh, now)

    async def login(self, username: str, password: str) -> TokenInfo:
        self.logins += 1
        return self._pair()

    async def refresh(self, refresh_token: str) -> TokenInfo:
        self.refreshed.append(refresh_token)
        if self.reject_refresh:
            raise AuthenticationError("refresh rejected")
        return self._pair()


async def test_stored_refresh_token_is_used_without_login() -> None:
    clock = Clock()
    auth = Auth(clock)
    stored = _jwt(NOW + YEAR, "stored")
    saved: list[str] = []
    tokens = TokenManager(
        auth, "user", None, clock, refresh_token=stored, on_refresh_token=saved.append
    )

    access = await tokens.async_access_token()

    assert auth.logins == 0
    assert auth.refreshed == [stored]
    assert access
    assert saved == [tokens.refresh_token]
    assert tokens.refresh_token != stored


async def test_every_new_refresh_token_is_reported_once() -> None:
    clock = Clock()
    auth = Auth(clock)
    saved: list[str] = []
    tokens = TokenManager(auth, "user", "pw", clock, on_refresh_token=saved.append)

    await tokens.async_access_token()  # login
    await tokens.async_access_token()  # cached access token, nothing new
    clock.t += 1300  # access token expired
    await tokens.async_access_token()  # refresh

    assert auth.logins == 1
    assert len(saved) == 2
    assert saved[-1] == tokens.refresh_token


async def test_rejected_token_without_password_asks_for_login() -> None:
    clock = Clock()
    auth = Auth(clock, reject_refresh=True)
    tokens = TokenManager(auth, "user", None, clock, refresh_token=_jwt(NOW + YEAR, "stored"))

    with pytest.raises(AuthenticationError):
        await tokens.async_access_token()
    assert tokens.auth_failed
    assert auth.logins == 0

    # The rejected token is not retried on the next call.
    with pytest.raises(AuthenticationError):
        await tokens.async_access_token()
    assert len(auth.refreshed) == 1


async def test_expired_stored_token_asks_for_login() -> None:
    clock = Clock()
    auth = Auth(clock)
    tokens = TokenManager(auth, "user", None, clock, refresh_token=_jwt(NOW - 60, "old"))

    with pytest.raises(AuthenticationError):
        await tokens.async_access_token()
    assert auth.refreshed == []
    assert auth.logins == 0


async def test_password_still_used_when_refresh_is_rejected() -> None:
    clock = Clock()
    auth = Auth(clock, reject_refresh=True)
    tokens = TokenManager(auth, "user", "pw", clock, refresh_token=_jwt(NOW + YEAR, "stored"))

    assert await tokens.async_access_token()
    assert auth.logins == 1
