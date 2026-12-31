"""Golden vectors for local request signing."""

import pytest

from custom_components.ha_kumo_ws.pykumo2.local.const import (
    CONNECT_TIMEOUT,
    DEVICE_AUTHENTICATION_ERROR,
    NO_MEMORY,
    READ_TIMEOUT,
    S_PARAM,
    SERIALIZER_ERROR,
    SET_NO_SUCH_OPTION,
    SET_OUT_OF_BOUNDS,
    W_PARAM,
)
from custom_components.ha_kumo_ws.pykumo2.local.signing import compute_token, decode_credentials

PASSWORD_B64 = "dGVzdA=="
CRYPTO_HEX = "0123456789ABCDEF01234567"
BODY_STATUS = b'{"c":{"indoorUnit":{"status":{}}}}'
BODY_HEAT = b'{"c":{"indoorUnit":{"status":{"mode":"heat"}}}}'
TOKEN_STATUS = "dd8a8984bb75779122753255df26086b2c1a4a5ddfa11c3b823bfce0ab1ee34c"
TOKEN_HEAT = "6b8f493a294e0fe89e16d61dd262b94f552965562eb5f4c49d99ed4bdafcb600"


def test_compute_token_golden_vectors() -> None:
    password, crypto = decode_credentials(PASSWORD_B64, CRYPTO_HEX)
    assert password == b"test"
    assert crypto == bytes.fromhex(CRYPTO_HEX)
    assert compute_token(password, crypto, BODY_STATUS) == TOKEN_STATUS
    assert compute_token(password, crypto, BODY_HEAT) == TOKEN_HEAT


def test_decode_credentials_rejects_bad_input() -> None:
    with pytest.raises(ValueError, match="invalid_password"):
        decode_credentials("!!!!", CRYPTO_HEX)
    with pytest.raises(ValueError, match="invalid_password"):
        decode_credentials("dGVzdA", CRYPTO_HEX)
    with pytest.raises(ValueError, match="invalid_crypto_serial"):
        decode_credentials(PASSWORD_B64, "zz")
    with pytest.raises(ValueError, match="invalid_crypto_serial"):
        decode_credentials(PASSWORD_B64, "abc")
    with pytest.raises(ValueError, match="crypto_serial_too_short"):
        decode_credentials(PASSWORD_B64, "")
    with pytest.raises(ValueError, match="crypto_serial_too_short"):
        decode_credentials(PASSWORD_B64, "0011223344556677")


def test_decode_credentials_accepts_nine_byte_serial() -> None:
    password, crypto = decode_credentials(PASSWORD_B64, "001122334455667788")
    assert password == b"test"
    assert len(crypto) == 9
    compute_token(password, crypto, BODY_STATUS)


def test_local_constants() -> None:
    assert CONNECT_TIMEOUT == 1.2
    assert READ_TIMEOUT == 8.0
    assert S_PARAM == 0
    assert isinstance(W_PARAM, bytes)
    assert W_PARAM.hex() == "44c73283b498d432ff25f5c8e06a016aef931e68f0a00ea710e36e6338fb22db"
    assert SERIALIZER_ERROR == "serializer_error"
    assert DEVICE_AUTHENTICATION_ERROR == "device_authentication_error"
    assert NO_MEMORY == "__no_memory"
    assert SET_NO_SUCH_OPTION == "__set_no_such_option"
    assert SET_OUT_OF_BOUNDS == "__set_out_of_bounds"
