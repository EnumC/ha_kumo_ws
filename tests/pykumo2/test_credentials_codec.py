"""Credential backup codecs and secret repr."""

import dataclasses
import json

import pytest

from custom_components.ha_kumo_ws.pykumo2.credentials.codec import (
    decode,
    decode_data,
    encode_backup,
    encode_kumo_cache,
)
from custom_components.ha_kumo_ws.pykumo2.credentials.models import Secret, UnitCredentials

PASSWORD = "dGVzdA=="
CRYPTO = "0123456789ABCDEF01234567"
SECRET_PASSWORD = "REDACTED_ADAPTER_PASSWORD"
SECRET_CRYPTO = "deadbeefcafebabe00"


def _raw(serial: str, **overrides: str) -> dict[str, str]:
    data = {
        "serial": serial,
        "label": f"Room {serial}",
        "password": PASSWORD,
        "cryptoSerial": CRYPTO,
        "mac": "00:11:22:33:44:55",
        "unitType": "ductless",
        "address": "192.0.2.10",
    }
    data.update(overrides)
    return data


def _unit(serial: str, **overrides: str) -> UnitCredentials:
    raw = _raw(serial, **overrides)
    return UnitCredentials(
        serial=raw["serial"],
        password_b64=Secret(raw["password"]),
        crypto_serial_hex=Secret(raw["cryptoSerial"]),
        label=raw["label"],
        mac=raw["mac"],
        unit_type=raw["unitType"],
        address=raw["address"],
        source="cloud",
        address_pinned=True,
        updated_at=12.5,
        verified_at=99.0,
    )


def _assert_imported(unit: UnitCredentials, serial: str) -> None:
    assert unit.serial == serial
    assert unit.password_b64 == PASSWORD
    assert unit.crypto_serial_hex == CRYPTO
    assert unit.label == f"Room {serial}"
    assert unit.mac == "00:11:22:33:44:55"
    assert unit.unit_type == "ductless"
    assert unit.address == "192.0.2.10"
    assert unit.source == "import"
    assert unit.address_pinned is False
    assert unit.updated_at == 0.0
    assert unit.verified_at is None
    assert unit.has_secrets is True
    unit.validate()
    assert unit.password_bytes() == b"test"
    assert unit.crypto_bytes() == bytes.fromhex(CRYPTO)


def test_decode_backup_format() -> None:
    text = json.dumps(
        {"format": "ha_kumo_ws.credentials", "version": 1, "units": [_raw("A1"), _raw("B2")]}
    )
    result = decode(text)
    assert result.errors == []
    assert [unit.serial for unit in result.units] == ["A1", "B2"]
    _assert_imported(result.units[0], "A1")


def test_decode_kumo_cache_with_grandchildren() -> None:
    text = json.dumps(
        [
            {},
            {},
            {
                "children": [
                    {
                        "zoneTable": {"P1": _raw("P1")},
                        "children": [
                            {"zoneTable": {"G1": _raw("G1")}},
                            {"zoneTable": {"G2": _raw("G2")}},
                        ],
                    }
                ]
            },
        ]
    )
    result = decode(text)
    assert result.errors == []
    assert [unit.serial for unit in result.units] == ["P1", "G1", "G2"]
    for unit in result.units:
        _assert_imported(unit, unit.serial)


def test_decode_bare_zone_table() -> None:
    result = decode(json.dumps({"Z9": _raw("Z9")}))
    assert result.errors == []
    assert len(result.units) == 1
    _assert_imported(result.units[0], "Z9")


def test_malformed_json_raises() -> None:
    with pytest.raises(ValueError, match=r"^invalid_backup$"):
        decode("{")
    with pytest.raises(ValueError, match=r"^invalid_backup$"):
        decode("not json")


def test_invalid_unit_is_skipped_without_echoing_secrets() -> None:
    text = json.dumps(
        {
            "format": "ha_kumo_ws.credentials",
            "version": 1,
            "units": [
                _raw("GOOD"),
                {
                    "serial": "BAD",
                    "password": SECRET_PASSWORD,
                    "cryptoSerial": SECRET_CRYPTO,
                    "label": "hidden",
                },
                {"password": SECRET_PASSWORD, "cryptoSerial": SECRET_CRYPTO},
                "not-an-object",
            ],
        }
    )
    result = decode(text)
    assert [unit.serial for unit in result.units] == ["GOOD"]
    blob = " ".join(result.errors)
    assert "BAD" in blob
    assert "index 2" in blob
    assert "index 3" in blob
    assert SECRET_PASSWORD not in blob
    assert SECRET_CRYPTO not in blob
    assert "hidden" not in blob


def test_round_trip_backup_and_kumo_cache() -> None:
    units = [_unit("b-unit"), _unit("a-unit", unitType="mvz", address="")]
    restored = decode(encode_backup(units))
    assert restored.errors == []
    assert [unit.serial for unit in restored.units] == ["a-unit", "b-unit"]
    assert restored.units[0].unit_type == "mvz"
    assert restored.units[0].address == ""
    assert restored.units[0].source == "import"
    assert restored.units[1].address_pinned is True
    assert restored.units[1].verified_at == 99.0
    plain = dataclasses.replace(restored.units[1], address_pinned=False, verified_at=None)
    _assert_imported(plain, "b-unit")

    cache = json.loads(encode_kumo_cache(units))
    assert cache[0] == {}
    assert cache[1] == {}
    zone = cache[2]["children"][0]["zoneTable"]
    assert list(zone) == ["a-unit", "b-unit"]
    assert zone["a-unit"]["reachable"] is False
    assert zone["b-unit"]["reachable"] is True
    assert zone["b-unit"]["password"] == PASSWORD
    from_cache = decode(encode_kumo_cache(units))
    assert from_cache.errors == []
    assert [unit.serial for unit in from_cache.units] == ["a-unit", "b-unit"]
    assert from_cache.units[0].source == "import"
    assert from_cache.units[1].password_bytes() == b"test"
    assert from_cache.units[1].address_pinned is False
    assert from_cache.units[1].verified_at is None
    assert "addressPinned" not in zone["b-unit"]
    assert "verifiedAt" not in zone["b-unit"]


def test_backup_encodes_pin_and_verified_state() -> None:
    unit = dataclasses.replace(_unit("a"), address_pinned=False, verified_at=None)
    raw = json.loads(encode_backup([_unit("b"), unit]))["units"]
    assert (raw[0]["addressPinned"], raw[0]["verifiedAt"]) == (False, None)
    assert (raw[1]["addressPinned"], raw[1]["verifiedAt"]) == (True, 99.0)
    restored = decode(encode_backup([unit])).units[0]
    assert (restored.address_pinned, restored.verified_at) == (False, None)


def test_secret_repr_is_hidden_on_credentials() -> None:
    unit = _unit("S1")
    text = repr(unit)
    assert "Secret('**********')" in text
    assert PASSWORD not in text
    assert CRYPTO not in text
    assert str(unit.password_b64) == PASSWORD
    assert unit.password_b64.reveal() == PASSWORD
    assert type(unit.password_b64.reveal()) is str

    plain = UnitCredentials(serial="S2", password_b64=PASSWORD, crypto_serial_hex=CRYPTO)
    assert isinstance(plain.password_b64, Secret)
    assert PASSWORD not in repr(plain)
    assert plain.has_secrets is True
    plain.validate()

    empty = UnitCredentials(serial="S3", password_b64=Secret(""), crypto_serial_hex=Secret(""))
    assert empty.has_secrets is False
    with pytest.raises(ValueError):
        empty.validate()


def test_decode_pykumo_kumo_cfg() -> None:
    """kumo.cfg: {username: {serial: unit}}; the key is the serial when the unit has none."""
    without_serial = {k: v for k, v in _raw("B2").items() if k != "serial"}
    cfg = {
        "redacted@example.com": {
            "A1": _raw("A1"),
            "B2": without_serial,
            "C3": _raw("C3", password=""),
        }
    }
    result = decode(json.dumps(cfg))
    assert result.account_username == "redacted@example.com"
    assert [unit.serial for unit in result.units] == ["A1", "B2"]
    _assert_imported(result.units[1], "B2")
    assert result.errors == ["C3: missing_password"]


def test_zone_table_is_not_taken_for_kumo_cfg() -> None:
    result = decode_data({"A1": _raw("A1")})
    assert result.account_username is None
    assert [unit.serial for unit in result.units] == ["A1"]
    assert decode_data({}).units == []
