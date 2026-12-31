"""Secret redaction."""

import dataclasses

import pytest

from custom_components.ha_kumo_ws.pykumo2.credentials.models import Secret, UnitCredentials
from custom_components.ha_kumo_ws.pykumo2.util.redact import REDACTED, redact, redact_url


def test_redact_nested() -> None:
    data = {
        "deviceSerial": "REDACTED_SERIAL_1",
        "adapter": {"status": {"Password": "dGVzdA==", "runState": "normal"}},
        "units": [{"cryptoSerial": "0123", "crypto_serial": "0123", "cryptoKeySet": "F"}],
        "tokens": ({"access": "a", "refresh": "r", "token": "t"},),
        "headers": {"Authorization": "Bearer x"},
        "m": "sig",
    }
    out = redact(data)
    assert out == {
        "deviceSerial": "REDACTED_SERIAL_1",
        "adapter": {"status": {"Password": REDACTED, "runState": "normal"}},
        "units": [{"cryptoSerial": REDACTED, "crypto_serial": REDACTED, "cryptoKeySet": REDACTED}],
        "tokens": REDACTED,
        "headers": {"Authorization": REDACTED},
        "m": REDACTED,
    }
    assert data["adapter"]["status"]["Password"] == "dGVzdA=="  # type: ignore[index]


@pytest.mark.parametrize(
    "key",
    [
        "X-Api-Key",
        "apiKey",
        "api_key",
        "api-key",
        "Set-Cookie",
        "clientSecret",
        "accessToken",
        "PASSWORD_B64",
        "crypto_serial_hex",
        "Authorization",
        "M",
        "access",
        "refresh",
    ],
)
def test_redact_key_variants(key: str) -> None:
    assert redact({key: "v", "label": "ok"}) == {key: REDACTED, "label": "ok"}


def test_redact_unit_credentials_dict() -> None:
    unit = UnitCredentials(
        serial="S", password_b64=Secret("dGVzdA=="), crypto_serial_hex=Secret("AB")
    )
    out = redact(dataclasses.asdict(unit))
    assert out["password_b64"] == REDACTED
    assert out["crypto_serial_hex"] == REDACTED
    assert out["serial"] == "S"


@pytest.mark.parametrize("value", [None, 1, "text", 2.5])
def test_redact_scalars_passthrough(value: object) -> None:
    assert redact(value) == value


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://10.0.0.5/api?m=abc123", f"http://10.0.0.5/api?m={REDACTED}"),
        ("http://h/api?x=1&m=abc&y=2", f"http://h/api?x=1&m={REDACTED}&y=2"),
        ("http://h/api?mode=heat", "http://h/api?mode=heat"),
        ("http://h/api", "http://h/api"),
    ],
)
def test_redact_url(url: str, expected: str) -> None:
    assert redact_url(url) == expected


@pytest.mark.parametrize("key", ["error", "errors", "message", "detail", "description"])
def test_redact_free_text_errors(key: str) -> None:
    assert redact({"nested": [{key: "echoed-secret", "status": 401}]}) == {
        "nested": [{key: REDACTED, "status": 401}]
    }
