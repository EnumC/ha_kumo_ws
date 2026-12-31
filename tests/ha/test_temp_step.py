"""Target temperature step option and Fahrenheit display."""

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM, UnitSystem

from custom_components.ha_kumo_ws.const import CONF_TARGET_TEMP_STEP
from custom_components.ha_kumo_ws.pykumo2.domain.commands import SetSetpoints

from .conftest import SERIAL, Fakes, climate_entity, setup_local

ENTITY = "climate.redacted_a"


async def _setup(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    units: UnitSystem,
    step: str | None,
) -> Any:
    hass.config.units = units
    options = {} if step is None else {CONF_TARGET_TEMP_STEP: step}
    await setup_local(hass, fakes, hass_storage, **options)
    return climate_entity(hass)


@pytest.mark.parametrize(
    ("units", "step", "expected", "whole"),
    [
        (METRIC_SYSTEM, None, 0.5, False),
        (METRIC_SYSTEM, "auto", 0.5, False),
        (US_CUSTOMARY_SYSTEM, None, 1.0, True),
        (US_CUSTOMARY_SYSTEM, "half", 0.5, False),
        (US_CUSTOMARY_SYSTEM, "whole", 1.0, True),
        (METRIC_SYSTEM, "whole", 1.0, False),
    ],
)
async def test_step_and_precision(
    hass: HomeAssistant,
    fakes: Fakes,
    hass_storage: dict[str, Any],
    units: UnitSystem,
    step: str | None,
    expected: float,
    whole: bool,
) -> None:
    entity = await _setup(hass, fakes, hass_storage, units, step)
    assert entity.target_temperature_step == expected
    # Explicit 0.5 keeps HA's default precision (whole for imperial, tenths for metric).
    assert entity.precision == (1 if units is US_CUSTOMARY_SYSTEM else 0.1)
    assert ("_attr_precision" in vars(entity)) is (whole and units is US_CUSTOMARY_SYSTEM)


async def test_set_71f_commands_half_celsius(
    hass: HomeAssistant, fakes: Fakes, hass_storage: dict[str, Any]
) -> None:
    await _setup(hass, fakes, hass_storage, US_CUSTOMARY_SYSTEM, "auto")
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": ENTITY, "temperature": 71}, blocking=True
    )
    sent = [cmd for serial, cmd in fakes.local.executed if serial == SERIAL]
    assert sent == [SetSetpoints(heat=21.5)]
    assert hass.states.get(ENTITY).attributes["temperature"] == 71  # type: ignore[union-attr]
