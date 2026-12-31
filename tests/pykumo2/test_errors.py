"""Error hierarchy and legacy aliases."""

import pytest

from custom_components.ha_kumo_ws.pykumo2 import errors


@pytest.mark.parametrize(
    ("cls", "base"),
    [
        (errors.CloudError, errors.KumoError),
        (errors.AuthenticationError, errors.CloudError),
        (errors.RateLimitedError, errors.CloudError),
        (errors.LocalError, errors.KumoError),
        (errors.LocalTimeoutError, errors.LocalError),
        (errors.LocalConnectionError, errors.LocalError),
        (errors.LocalAuthError, errors.LocalError),
        (errors.LocalBusyError, errors.LocalError),
        (errors.LocalProtocolError, errors.LocalError),
        (errors.CommandNotSupportedError, errors.KumoError),
        (errors.CredentialsMissingError, errors.KumoError),
    ],
)
def test_hierarchy(cls: type[Exception], base: type[Exception]) -> None:
    assert issubclass(cls, base)


def test_rate_limited_retry_after() -> None:
    assert errors.RateLimitedError(retry_after=30).retry_after == 30
