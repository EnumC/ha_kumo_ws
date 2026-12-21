"""Tests for secret redaction in logs and diagnostics."""

from custom_components.ha_kumo_ws.pykumo2.util.redact import REDACTED, redact, redact_url


def test_redacts_secret_keys_recursively() -> None:
    data = {
        "username": "me@example.com",
        "password": "hunter2",
        "accessToken": "abc",
        "nested": {"cryptoSerial": "ff", "list": [{"Authorization": "Bearer x"}, {"ok": 1}]},
        "m": "signature",
        "serial": "1234",
    }
    out = redact(data)
    assert out["username"] == "me@example.com"
    assert out["serial"] == "1234"
    assert out["password"] == REDACTED
    assert out["accessToken"] == REDACTED
    assert out["m"] == REDACTED
    assert out["nested"]["cryptoSerial"] == REDACTED
    assert out["nested"]["list"][0]["Authorization"] == REDACTED
    assert out["nested"]["list"][1] == {"ok": 1}


def test_redact_does_not_mutate_input() -> None:
    data = {"password": "hunter2", "inner": {"token": "t"}}
    redact(data)
    assert data == {"password": "hunter2", "inner": {"token": "t"}}


def test_redact_handles_non_string_keys_and_scalars() -> None:
    assert redact({1: "x"}) == {1: "x"}
    assert redact("plain") == "plain"
    assert redact(("a", {"secret": 1})) == ["a", {"secret": REDACTED}]


def test_redact_url_masks_signature_only() -> None:
    url = "http://10.0.0.5/api?m=deadbeef&other=1#frag"
    assert redact_url(url) == f"http://10.0.0.5/api?m={REDACTED}&other=1#frag"
    assert redact_url("http://x/api?a=1&m=abc") == f"http://x/api?a=1&m={REDACTED}"
    assert redact_url("http://x/api?mode=heat") == "http://x/api?mode=heat"
