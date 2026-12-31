"""Tests for CN105/ITP frame building and decoding."""

import pytest

from custom_components.ha_kumo_ws.pykumo2.local.cn105 import (
    AUTO_SUB_MODE_NAMES,
    DEFAULT_INFO_CODES,
    PAYLOAD_SIZE,
    TELEMETRY_KEYS,
    InfoCode,
    build_cn105_frame,
    build_info_request,
    cn105_checksum,
    decode_info_reply,
    is_info_reply,
    valid_cn105_reply,
)
from tests.pykumo2.cn105_frames import (
    FRAME_03_ALT_HEX,
    FRAME_03_HEX,
    FRAME_09_ACTIVE_HEX,
    FRAME_09_OFF_HEX,
    INFO_03_REQUEST_HEX,
    INFO_06_REQUEST_HEX,
    INFO_09_REQUEST_HEX,
    make_0x03_reply,
    make_0x06_reply,
    make_0x09_reply,
    make_short_reply,
)


class TestChecksum:
    def test_checksum_formula(self) -> None:
        assert cn105_checksum(bytes((0xFC, 0x42))) == (0xFC - 0x13E) & 0xFF

    def test_checksum_of_known_frame(self) -> None:
        frame = bytes.fromhex(INFO_03_REQUEST_HEX)
        assert cn105_checksum(frame[:-1]) == frame[-1]


class TestFrameBuilding:
    def test_info_requests_match_known_frames(self) -> None:
        assert build_info_request(0x03).hex() == INFO_03_REQUEST_HEX
        assert build_info_request(0x06).hex() == INFO_06_REQUEST_HEX
        assert build_info_request(0x09).hex() == INFO_09_REQUEST_HEX

    def test_info_code_enum_builds_the_same_frame(self) -> None:
        assert build_info_request(InfoCode.TEMPERATURES) == build_info_request(0x03)

    def test_payload_is_padded_to_16(self) -> None:
        frame = build_cn105_frame(0x42, b"\x03")
        assert frame[4] == PAYLOAD_SIZE
        assert len(frame) == PAYLOAD_SIZE + 6

    def test_pad_to_zero_keeps_short_payload(self) -> None:
        frame = build_cn105_frame(0x5A, b"\xca", pad_to=0)
        assert frame[4] == 1
        assert len(frame) == 7

    def test_checksum_is_appended(self) -> None:
        frame = build_cn105_frame(0x42, b"\x03")
        assert frame[-1] == cn105_checksum(frame[:-1])

    def test_pad_to_beyond_payload_size_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            build_cn105_frame(0x42, b"\x03", pad_to=32)

    def test_oversized_payload_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            build_cn105_frame(0x42, b"\x00" * 17)

    def test_out_of_range_type_byte_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            build_cn105_frame(0x100, b"\x03")

    def test_out_of_range_info_code_is_rejected(self) -> None:
        with pytest.raises(ValueError):
            build_info_request(0x100)


class TestReplyValidation:
    def test_known_replies_are_valid(self) -> None:
        for hexstr in (
            FRAME_03_HEX,
            FRAME_03_ALT_HEX,
            FRAME_09_OFF_HEX,
            FRAME_09_ACTIVE_HEX,
        ):
            assert valid_cn105_reply(bytes.fromhex(hexstr)), hexstr

    def test_empty_and_none_are_invalid(self) -> None:
        assert valid_cn105_reply(None) is False
        assert valid_cn105_reply(b"") is False

    def test_too_short_for_a_header_is_invalid(self) -> None:
        assert valid_cn105_reply(b"\xfc\x62\x01\x30\x10") is False

    def test_wrong_header_is_invalid(self) -> None:
        frame = bytearray(bytes.fromhex(FRAME_03_HEX))
        frame[0] = 0xFB
        assert valid_cn105_reply(bytes(frame)) is False

    def test_wrong_subheader_is_invalid(self) -> None:
        frame = bytearray(bytes.fromhex(FRAME_03_HEX))
        frame[2] = 0x02
        assert valid_cn105_reply(bytes(frame)) is False

    def test_truncated_payload_is_invalid(self) -> None:
        assert valid_cn105_reply(bytes.fromhex(FRAME_03_HEX)[:-4]) is False

    def test_bad_checksum_is_invalid(self) -> None:
        frame = bytearray(bytes.fromhex(FRAME_03_HEX))
        frame[-1] ^= 0xFF
        assert valid_cn105_reply(bytes(frame)) is False

    def test_trailing_bytes_are_tolerated(self) -> None:
        # The readback buffer sometimes returns more than one frame.
        frame = bytes.fromhex(FRAME_03_HEX) + bytes.fromhex(FRAME_09_OFF_HEX)
        assert valid_cn105_reply(frame) is True


class TestIsInfoReply:
    def test_matching_code_is_a_reply(self) -> None:
        assert is_info_reply(bytes.fromhex(FRAME_03_HEX), 0x03) is True

    def test_other_code_is_not_a_reply(self) -> None:
        assert is_info_reply(bytes.fromhex(FRAME_03_HEX), 0x09) is False

    def test_request_frame_is_not_a_reply(self) -> None:
        # A 0x42 request carrying code 0x03 must not pass as its own answer.
        assert is_info_reply(build_info_request(0x03), 0x03) is False

    def test_invalid_frame_is_not_a_reply(self) -> None:
        assert is_info_reply(b"\xfc\x62", 0x03) is False


class TestDecodeTemperatures:
    def _decode(self, frame: bytes | None) -> dict[str, object]:
        return decode_info_reply(frame, InfoCode.TEMPERATURES)

    def test_known_frame(self) -> None:
        assert self._decode(bytes.fromhex(FRAME_03_HEX)) == {
            "room_temperature": 22.0,
            "outdoor_temperature": 27.0,
            "compressor_runtime_minutes": 66051,
        }

    def test_second_known_frame(self) -> None:
        result = self._decode(bytes.fromhex(FRAME_03_ALT_HEX))
        assert result["room_temperature"] == 23.0
        assert result["outdoor_temperature"] == 24.0

    def test_outdoor_encoding(self) -> None:
        result = self._decode(make_0x03_reply(outdoor_byte=0xB6))
        assert result["outdoor_temperature"] == 27.0

    def test_outdoor_unavailable_bytes(self) -> None:
        # Many outdoor units send 0x00 or 0x01 while the compressor is idle.
        for byte in (0x00, 0x01):
            assert self._decode(make_0x03_reply(outdoor_byte=byte))["outdoor_temperature"] is None

    def test_room_prefers_encoding_b(self) -> None:
        result = self._decode(make_0x03_reply(room_b_byte=0xAC, legacy_byte=0x05))
        assert result["room_temperature"] == 22.0

    def test_room_falls_back_to_legacy_map(self) -> None:
        result = self._decode(make_0x03_reply(room_b_byte=0x00, legacy_byte=0x0C))
        assert result["room_temperature"] == 22

    def test_room_out_of_legacy_range(self) -> None:
        result = self._decode(make_0x03_reply(room_b_byte=0x00, legacy_byte=0x40))
        assert result["room_temperature"] is None

    def test_runtime_counter_is_24_bit_big_endian(self) -> None:
        assert self._decode(bytes.fromhex(FRAME_03_HEX))["compressor_runtime_minutes"] == (
            (0x01 << 16) | (0x02 << 8) | 0x03
        )

    def test_short_frame_degrades_every_field(self) -> None:
        # Valid 0x03 reply but too short to hold anything, so every value is None.
        assert self._decode(make_short_reply(0x03)) == {
            "room_temperature": None,
            "outdoor_temperature": None,
            "compressor_runtime_minutes": None,
        }

    def test_reply_for_another_code_yields_all_none(self) -> None:
        result = self._decode(bytes.fromhex(FRAME_09_ACTIVE_HEX))
        assert set(result) == set(TELEMETRY_KEYS[InfoCode.TEMPERATURES])
        assert all(value is None for value in result.values())


class TestDecodeCompressor:
    def _decode(self, frame: bytes | None) -> dict[str, object]:
        return decode_info_reply(frame, InfoCode.COMPRESSOR)

    def test_operating_and_frequency(self) -> None:
        assert self._decode(make_0x06_reply(freq_byte=0x2A, operating_byte=0x01)) == {
            "operating": True,
            "compressor_frequency": 0x2A,
        }

    def test_standby_zeroes_the_frequency(self) -> None:
        # Some units report noise on the frequency byte while idle.
        assert self._decode(make_0x06_reply(freq_byte=0x2A, operating_byte=0x00)) == {
            "operating": False,
            "compressor_frequency": 0,
        }

    def test_short_frame_degrades_every_field(self) -> None:
        assert self._decode(make_short_reply(0x06)) == {
            "operating": None,
            "compressor_frequency": None,
        }

    def test_reply_for_another_code_yields_all_none(self) -> None:
        result = self._decode(make_0x09_reply())
        assert all(value is None for value in result.values())


class TestDecodeSubMode:
    def _decode(self, frame: bytes | None) -> dict[str, object]:
        return decode_info_reply(frame, InfoCode.SUB_MODE)

    def test_off_frame(self) -> None:
        assert self._decode(bytes.fromhex(FRAME_09_OFF_HEX)) == {
            "sub_mode": "OFF",
            "stage": "IDLE",
            "auto_sub_mode": "AUTO_INACTIVE",
        }

    def test_active_frame(self) -> None:
        assert self._decode(bytes.fromhex(FRAME_09_ACTIVE_HEX)) == {
            "sub_mode": "NORMAL",
            "stage": "GENTLE",
            "auto_sub_mode": "AUTO_INACTIVE",
        }

    def test_sub_mode_names(self) -> None:
        for byte, name in ((0x00, "NORMAL"), (0x02, "DEFROST"), (0x10, "OFF")):
            assert self._decode(make_0x09_reply(sub_byte=byte))["sub_mode"] == name

    def test_stage_names(self) -> None:
        for byte, name in ((0x00, "IDLE"), (0x03, "MEDIUM"), (0x06, "DIFFUSE")):
            assert self._decode(make_0x09_reply(stage_byte=byte))["stage"] == name

    def test_auto_sub_mode_covers_both_protocol_generations(self) -> None:
        for byte, name in AUTO_SUB_MODE_NAMES.items():
            assert self._decode(make_0x09_reply(auto_byte=byte))["auto_sub_mode"] == name

    def test_unrecognized_enum_byte_is_none(self) -> None:
        # Nothing is remembered between calls, so there is no old value to reuse.
        result = self._decode(make_0x09_reply(sub_byte=0x7F, stage_byte=0x7F, auto_byte=0x7F))
        assert result == {"sub_mode": None, "stage": None, "auto_sub_mode": None}

    def test_short_frame_degrades_every_field(self) -> None:
        assert self._decode(make_short_reply(0x09)) == {
            "sub_mode": None,
            "stage": None,
            "auto_sub_mode": None,
        }


class TestDecodeInfoReplyContract:
    def test_absent_and_invalid_frames_still_return_the_key_set(self) -> None:
        for frame in (None, b"", b"\xfc\x62", build_info_request(0x03)):
            result = decode_info_reply(frame, InfoCode.TEMPERATURES)
            assert set(result) == set(TELEMETRY_KEYS[InfoCode.TEMPERATURES])
            assert all(value is None for value in result.values()), frame

    def test_unknown_code_raises(self) -> None:
        with pytest.raises(ValueError):
            decode_info_reply(bytes.fromhex(FRAME_03_HEX), 0x11)

    def test_telemetry_keys_match_what_decoders_return(self) -> None:
        for code, keys in TELEMETRY_KEYS.items():
            assert set(decode_info_reply(None, code)) == set(keys)

    def test_default_codes_exclude_the_compressor_code(self) -> None:
        assert DEFAULT_INFO_CODES == (InfoCode.TEMPERATURES, InfoCode.SUB_MODE)
        assert InfoCode.COMPRESSOR not in DEFAULT_INFO_CODES
