"""Reporting gap from the real recorder history."""

from collections.abc import Iterator
from datetime import timedelta

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from pytest_homeassistant.common import async_fire_time_changed
from pytest_homeassistant.components.recorder.common import (
    async_wait_recording_done,
)
from pytest_homeassistant.typing import RecorderInstanceGenerator

from custom_components.ha_kumo_ws.remote_temp import async_longest_report_gap

SOURCE = "sensor.room"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(
    recorder_db_url: str, enable_custom_integrations: None
) -> Iterator[None]:
    """The recorder database must be prepared before hass."""
    yield


@pytest.fixture(autouse=True)
def unload_entries() -> Iterator[None]:
    """No config entries here."""
    yield


async def test_longest_report_gap_from_recorder(
    async_setup_recorder_instance: RecorderInstanceGenerator,
    hass: HomeAssistant,
    freezer: FrozenDateTimeFactory,
) -> None:
    await async_setup_recorder_instance(hass)
    attributes = {"unit_of_measurement": "C"}
    for value, wait in (
        ("20", 60),
        ("20", 60),
        ("20.5", 120),
        ("21", 60),
        ("21.5", 300),
        ("22", 60),
        ("22.5", 0),
    ):
        hass.states.async_set(SOURCE, value, attributes)
        await hass.async_block_till_done()
        freezer.tick(timedelta(seconds=wait))
        async_fire_time_changed(hass)
    await async_wait_recording_done(hass)
    # 21.5 was reported once, then 300 s passed before 22.
    assert await async_longest_report_gap(hass, SOURCE) == 300
