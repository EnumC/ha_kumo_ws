"""Async CN105 bus and telemetry reader.

Cases follow pykumo tests/test_cn105_bus.py. The unit is an async fake client.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from custom_components.ha_kumo_ws.pykumo2.errors import LocalTimeoutError
from custom_components.ha_kumo_ws.pykumo2.local.cn105 import InfoCode
from custom_components.ha_kumo_ws.pykumo2.local.cn105.bus import (
    POLL_INTERVAL_SECONDS,
    AsyncCn105Bus,
)
from custom_components.ha_kumo_ws.pykumo2.local.cn105.telemetry import (
    Cn105TelemetryReader,
    compressor_running,
)
from tests.pykumo2.cn105_frames import (
    FRAME_03_HEX,
    FRAME_09_ACTIVE_HEX,
    INFO_03_REQUEST_HEX,
    make_0x06_reply,
)
from tests.pykumo2.fakes import FakeClock


def readback(frame: bytes | None) -> dict[str, Any]:
    """Response the adapter returns when the reply buffer is read."""
    node = {"frame": frame.hex()} if frame else {}
    return {"r": {"indoorUnit": {"settings": {"rawITPFrame": node}}}}


class FakeClient:
    """Records request bodies and hands back scripted responses."""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self.responses = list(responses or [])
        self.requests: list[bytes] = []
        self.unbracketed = 0
        self.cycles_opened = 0
        self._depth = 0

    async def request(self, body: bytes) -> Any:
        self.requests.append(body)
        if self._depth == 0:
            self.unbracketed += 1
        if not self.responses:
            return {}
        response = self.responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        return response

    @asynccontextmanager
    async def cycle(self) -> AsyncIterator[None]:
        self.cycles_opened += 1
        self._depth += 1
        try:
            yield
        finally:
            self._depth -= 1


def make_bus(
    responses: list[Any] | None = None,
    clock: FakeClock | None = None,
) -> tuple[AsyncCn105Bus, FakeClient, list[float]]:
    client = FakeClient(responses)
    clock = clock or FakeClock()
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        clock.advance(seconds)

    bus = AsyncCn105Bus(client, "Fake Unit", sleep=sleep, clock=clock)
    return bus, client, sleeps


class StubBus:
    """read_info double used by the telemetry reader."""

    def __init__(self, replies: dict[int, bytes | None] | None = None) -> None:
        self.replies = dict(replies or {})
        self.sent: list[int] = []
        self.error: BaseException | None = None

    async def read_info(
        self,
        code: int,
        timeout: float = 20.0,  # noqa: ASYNC109
    ) -> bytes | None:
        if self.error is not None:
            raise self.error
        self.sent.append(code)
        return self.replies.get(code)


async def test_send_command_shape() -> None:
    bus, client, _sleeps = make_bus([{"r": {}}])
    frame = bytes.fromhex(INFO_03_REQUEST_HEX)
    assert await bus.send(frame) is True
    expected = (
        '{"c":{"indoorUnit":{"settings":{"rawITPFrame":'
        f'{{"frame":"{frame.hex()}","len":{len(frame)},"id":1}}}}}}}}}}'
    ).encode()
    assert client.requests == [expected]


async def test_send_custom_id_byte() -> None:
    bus, client, _sleeps = make_bus([{"r": {}}])
    assert await bus.send(bytes.fromhex(INFO_03_REQUEST_HEX), id_byte=2) is True
    assert b'"id":2' in client.requests[0]


@pytest.mark.parametrize(
    ("frame", "id_byte"),
    [(b"", 1), (b"\x00" * 128, 1), (bytes.fromhex(INFO_03_REQUEST_HEX), 256)],
)
async def test_send_rejects_bad_frame_without_a_request(frame: bytes, id_byte: int) -> None:
    bus, client, _sleeps = make_bus()
    assert await bus.send(frame, id_byte=id_byte) is False
    assert client.requests == []


async def test_send_api_error_and_empty_response_fail() -> None:
    bus, _client, _sleeps = make_bus([{"_api_error": "device_authentication_error"}])
    assert await bus.send(bytes.fromhex(INFO_03_REQUEST_HEX)) is False
    bus, _client, _sleeps = make_bus([None])
    assert await bus.send(bytes.fromhex(INFO_03_REQUEST_HEX)) is False


async def test_read_frame_empty_malformed_and_non_hex() -> None:
    reply = bytes.fromhex(FRAME_03_HEX)
    bus, _client, _sleeps = make_bus([readback(reply)])
    assert await bus.read() == reply
    bus, _client, _sleeps = make_bus([readback(None)])
    assert await bus.read() is None
    bus, _client, _sleeps = make_bus([{"r": {}}])
    assert await bus.read() is None
    bus, _client, _sleeps = make_bus([None])
    assert await bus.read() is None
    bus, _client, _sleeps = make_bus(
        [{"r": {"indoorUnit": {"settings": {"rawITPFrame": {"frame": "zz"}}}}}]
    )
    assert await bus.read() is None


def _bus_with_reads(reads: list[bytes | None]) -> tuple[AsyncCn105Bus, FakeClient, list[float]]:
    return make_bus([{"r": {}}] + [readback(frame) for frame in reads])


async def test_transceive_returns_the_matching_reply() -> None:
    reply = bytes.fromhex(FRAME_03_HEX)
    bus, _client, _sleeps = _bus_with_reads([reply])
    got = await bus.transceive(
        bytes.fromhex(INFO_03_REQUEST_HEX), expect_type=0x62, expect_code=0x03
    )
    assert got == reply


async def test_transceive_skips_a_stale_reply() -> None:
    stale = bytes.fromhex(FRAME_09_ACTIVE_HEX)
    wanted = bytes.fromhex(FRAME_03_HEX)
    bus, _client, _sleeps = _bus_with_reads([stale, None, wanted])
    got = await bus.transceive(
        bytes.fromhex(INFO_03_REQUEST_HEX), expect_type=0x62, expect_code=0x03
    )
    assert got == wanted


async def test_transceive_timeout_and_failed_send() -> None:
    bus, _client, sleeps = _bus_with_reads([None, None])
    assert await bus.transceive(bytes.fromhex(INFO_03_REQUEST_HEX), timeout=1.0) is None
    assert sleeps == [POLL_INTERVAL_SECONDS, POLL_INTERVAL_SECONDS]

    bus, client, sleeps = make_bus([{"_api_error": "x"}])
    assert await bus.transceive(bytes.fromhex(INFO_03_REQUEST_HEX)) is None
    assert sleeps == []
    assert len(client.requests) == 1


async def test_transceive_reuses_one_connection() -> None:
    bus, client, _sleeps = _bus_with_reads([None, None, bytes.fromhex(FRAME_03_HEX)])
    await bus.transceive(bytes.fromhex(INFO_03_REQUEST_HEX), expect_type=0x62, expect_code=0x03)
    assert client.unbracketed == 0
    assert client.cycles_opened == 1
    assert len(client.requests) == 4


async def test_poll_count_follows_the_timeout() -> None:
    bus, _client, sleeps = _bus_with_reads([None] * 10)
    await bus.transceive(bytes.fromhex(INFO_03_REQUEST_HEX), timeout=2.0)
    assert len(sleeps) == 4


async def test_slow_reads_stop_at_the_deadline() -> None:
    clock = FakeClock()
    bus, client, _sleeps = make_bus(clock=clock)

    async def slow_read(body: bytes) -> Any:
        client.requests.append(body)
        if len(client.requests) == 1:
            return {"r": {}}
        clock.advance(9.2)
        raise LocalTimeoutError("read")

    client.request = slow_read  # type: ignore[method-assign]
    start = clock.monotonic()
    assert await bus.transceive(bytes.fromhex(INFO_03_REQUEST_HEX), timeout=20.0) is None
    assert len(client.requests) == 4
    assert clock.monotonic() - start < 20.0 + 9.2 + POLL_INTERVAL_SECONDS


async def test_an_in_flight_read_is_cut_off_at_the_deadline() -> None:
    bus, client, _sleeps = make_bus()
    hang = asyncio.Event()

    async def stuck_after_send(body: bytes) -> Any:
        client.requests.append(body)
        if len(client.requests) > 1:
            await hang.wait()
        return {"r": {}}

    client.request = stuck_after_send  # type: ignore[method-assign]
    async with asyncio.timeout(2.0):
        got = await bus.transceive(bytes.fromhex(INFO_03_REQUEST_HEX), timeout=0.05)
    assert got is None
    assert len(client.requests) == 2


def _never_answers() -> tuple[AsyncCn105Bus, FakeClient, list[float]]:
    bus, client, sleeps = make_bus()
    client.responses = [{"r": {}}] * 200
    return bus, client, sleeps


async def test_compressor_code_latches_after_one_miss() -> None:
    bus, client, _sleeps = _never_answers()
    assert await bus.read_info(InfoCode.COMPRESSOR, timeout=1.0) is None
    assert bus.unsupported_codes == frozenset({InfoCode.COMPRESSOR})
    before = len(client.requests)
    assert await bus.read_info(InfoCode.COMPRESSOR, timeout=1.0) is None
    assert len(client.requests) == before


async def test_default_codes_never_latch() -> None:
    bus, _client, _sleeps = _never_answers()
    await bus.read_info(InfoCode.TEMPERATURES, timeout=1.0)
    await bus.read_info(InfoCode.SUB_MODE, timeout=1.0)
    assert bus.unsupported_codes == frozenset()


async def test_a_code_that_answered_once_never_latches() -> None:
    reply = make_0x06_reply(operating_byte=0x01)
    bus, client, _sleeps = make_bus([{"r": {}}, readback(reply)])
    assert await bus.read_info(InfoCode.COMPRESSOR, timeout=1.0) == reply
    client.responses = [{"r": {}}] * 200
    assert await bus.read_info(InfoCode.COMPRESSOR, timeout=1.0) is None
    assert bus.unsupported_codes == frozenset()


async def test_forget_unsupported_allows_a_retry() -> None:
    bus, client, _sleeps = _never_answers()
    await bus.read_info(InfoCode.COMPRESSOR, timeout=1.0)
    bus.forget_unsupported()
    assert bus.unsupported_codes == frozenset()
    before = len(client.requests)
    await bus.read_info(InfoCode.COMPRESSOR, timeout=1.0)
    assert len(client.requests) > before


async def test_read_default_codes() -> None:
    bus = StubBus({0x03: bytes.fromhex(FRAME_03_HEX), 0x09: bytes.fromhex(FRAME_09_ACTIVE_HEX)})
    clock = FakeClock(monotonic=1000.0, now=2000.0)
    reader = Cn105TelemetryReader(bus, clock=clock)
    telemetry = await reader.read(mode="cool")
    assert bus.sent == [0x03, 0x09]
    assert telemetry.room_temperature == 22.0
    assert telemetry.outdoor_temperature == 27.0
    assert telemetry.compressor_runtime_minutes == 66051
    assert telemetry.sub_mode == "NORMAL"
    assert telemetry.stage == "GENTLE"
    assert telemetry.auto_sub_mode == "AUTO_INACTIVE"
    assert telemetry.operating is None
    assert telemetry.read_at == 2000.0


async def test_read_fields_are_none_when_nothing_answers() -> None:
    reader = Cn105TelemetryReader(StubBus({}), clock=FakeClock())
    telemetry = await reader.read()
    assert telemetry.room_temperature is None
    assert telemetry.outdoor_temperature is None
    assert telemetry.compressor_runtime_minutes is None
    assert telemetry.operating is None
    assert telemetry.sub_mode is None
    assert telemetry.stage is None
    assert telemetry.auto_sub_mode is None
    assert telemetry.read_at is None


async def test_compressor_code_is_opt_in() -> None:
    bus = StubBus({0x06: make_0x06_reply(freq_byte=0x2A, operating_byte=0x01)})
    reader = Cn105TelemetryReader(bus, clock=FakeClock())
    telemetry = await reader.read(mode="cool", codes=[InfoCode.COMPRESSOR])
    assert bus.sent == [0x06]
    assert telemetry.operating is True
    assert telemetry.compressor_frequency == 0x2A


async def test_one_code_failing_keeps_the_other() -> None:
    bus = StubBus({0x09: bytes.fromhex(FRAME_09_ACTIVE_HEX)})
    reader = Cn105TelemetryReader(bus, clock=FakeClock())
    telemetry = await reader.read()
    assert telemetry.sub_mode == "NORMAL"
    assert telemetry.outdoor_temperature is None
    assert telemetry.read_at is not None


async def test_unknown_code_is_skipped_without_a_send() -> None:
    bus = StubBus({})
    reader = Cn105TelemetryReader(bus, clock=FakeClock())
    telemetry = await reader.read(codes=[0x11])
    assert bus.sent == []
    assert telemetry.read_at is None
    assert telemetry.operating is None


async def test_a_raising_read_is_contained() -> None:
    bus = StubBus({})
    bus.error = RuntimeError("boom")
    reader = Cn105TelemetryReader(bus, clock=FakeClock())
    telemetry = await reader.read()
    assert telemetry.outdoor_temperature is None
    assert telemetry.sub_mode is None
    assert telemetry.operating is None
    assert telemetry.read_at is None


async def test_a_refresh_replaces_the_previous_snapshot() -> None:
    bus = StubBus({0x03: bytes.fromhex(FRAME_03_HEX)})
    reader = Cn105TelemetryReader(bus, clock=FakeClock())
    first = await reader.read(codes=[InfoCode.TEMPERATURES])
    assert first.outdoor_temperature == 27.0
    bus.replies.clear()
    second = await reader.read(codes=[InfoCode.TEMPERATURES])
    assert second.outdoor_temperature is None


def test_compressor_running_uses_the_0x06_flag_only() -> None:
    assert compressor_running(None, "off") is False
    assert compressor_running(None, "idle") is False
    assert compressor_running(True, "off") is True
    assert compressor_running(False, "cool") is False
    assert compressor_running(None, "cool") is None


async def test_off_mode_on_a_read() -> None:
    bus = StubBus({0x03: bytes.fromhex(FRAME_03_HEX)})
    reader = Cn105TelemetryReader(bus, clock=FakeClock())
    telemetry = await reader.read(mode="off", codes=[InfoCode.TEMPERATURES])
    assert telemetry.operating is False


async def test_operating_flag_wins() -> None:
    running = StubBus({0x06: make_0x06_reply(operating_byte=0x01)})
    reader = Cn105TelemetryReader(running, clock=FakeClock())
    assert (await reader.read(mode="cool", codes=[InfoCode.COMPRESSOR])).operating is True
    stopped = StubBus({0x06: make_0x06_reply(operating_byte=0x00)})
    reader = Cn105TelemetryReader(stopped, clock=FakeClock())
    assert (await reader.read(mode="cool", codes=[InfoCode.COMPRESSOR])).operating is False


async def test_runtime_counter_does_not_set_running() -> None:
    clock = FakeClock(monotonic=1000.0, now=1000.0)
    bus = StubBus({0x03: bytes.fromhex(FRAME_03_HEX)})
    reader = Cn105TelemetryReader(bus, clock=clock)
    first = await reader.read(mode="cool", codes=[InfoCode.TEMPERATURES])
    assert first.operating is None
    advanced = bytearray(bytes.fromhex(FRAME_03_HEX))
    advanced[18] += 1
    advanced[-1] = (advanced[-1] - 1) & 0xFF
    bus.replies[0x03] = bytes(advanced)
    clock.advance(80)
    second = await reader.read(mode="cool", codes=[InfoCode.TEMPERATURES])
    assert second.compressor_runtime_minutes == first.compressor_runtime_minutes + 1  # type: ignore[operator]
    assert second.operating is None


async def test_a_failed_send_does_not_latch_a_code() -> None:
    bus, _client, _sleeps = make_bus([LocalTimeoutError("timeout")] * 5)
    assert await bus.read_info(InfoCode.COMPRESSOR, timeout=1.0) is None
    assert bus.unsupported_codes == frozenset()
