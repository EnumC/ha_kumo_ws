"""Feels-like control temperature: humidity-relative apparent temperature adjustment."""

import math
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Self

from homeassistant.core import HomeAssistant

from .const import (
    CONF_FL_HUMIDITY,
    CONF_FL_MAX_ADJUST,
    CONF_FL_MODE,
    CONF_FL_REF_RH,
    CONF_FL_TAU,
    CONF_FL_WEIGHT,
    FL_HEAT_COOL,
    FL_HUMIDITY_STALE_S,
    FL_LIMITS,
    FL_MODES,
    FL_OFF,
)
from .coordinator import KumoDeviceCoordinator
from .pykumo2.domain.enums import HvacMode
from .remote_temp import fresh_celsius, reported_within, state_celsius, state_percent


def apparent_temp(t_c: float, rh: float) -> float:
    """Steadman indoor apparent temperature in C at zero wind."""
    vapor = rh / 100 * 6.105 * math.exp(17.27 * t_c / (237.7 + t_c))
    return t_c + 0.33 * vapor - 4.0


def comfort_adjust(t_c: float, rh: float, ref_rh: float, weight: float, max_adjust: float) -> float:
    """Clamped weight * (AT at rh - AT at ref_rh), in C."""
    delta = weight * (apparent_temp(t_c, rh) - apparent_temp(t_c, ref_rh))
    return min(max(delta, -max_adjust), max_adjust)


@dataclass(frozen=True, slots=True)
class FeelsLikeOptions:
    """Per-unit feels-like tunables; temperatures in C, durations in seconds."""

    mode: str = FL_OFF
    humidity_entity: str | None = None
    ref_rh: float = FL_LIMITS[CONF_FL_REF_RH][0]
    weight: float = FL_LIMITS[CONF_FL_WEIGHT][0]
    max_adjust: float = FL_LIMITS[CONF_FL_MAX_ADJUST][0]
    tau: float = FL_LIMITS[CONF_FL_TAU][0]

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> Self:
        """Stored unit options; missing keys use the defaults and values are clamped."""

        def value(key: str) -> float:
            default, low, high = FL_LIMITS[key]
            try:
                number = float(options.get(key, default))
            except (TypeError, ValueError):
                return default
            return min(max(number, low), high) if math.isfinite(number) else default

        mode = options.get(CONF_FL_MODE, FL_OFF)
        return cls(
            mode=mode if mode in FL_MODES else FL_OFF,
            humidity_entity=options.get(CONF_FL_HUMIDITY) or None,
            ref_rh=value(CONF_FL_REF_RH),
            weight=value(CONF_FL_WEIGHT),
            max_adjust=value(CONF_FL_MAX_ADJUST),
            tau=value(CONF_FL_TAU),
        )

    @property
    def enabled(self) -> bool:
        return self.mode != FL_OFF

    def applies(self, mode: HvacMode | None, auto_active: HvacMode | None = None) -> bool:
        """True when the option covers mode; auto_active is the AUTO operating direction."""
        if self.mode == FL_OFF:
            return False
        if mode is HvacMode.COOL:
            return True
        if mode is HvacMode.HEAT:
            return self.mode == FL_HEAT_COOL
        if mode is HvacMode.AUTO:
            if self.mode == FL_HEAT_COOL:
                return True
            return auto_active is HvacMode.COOL
        return False


class ControlTemperature:
    """Dry temperature plus a smoothed feels-like adjustment for one unit."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: KumoDeviceCoordinator,
        entity_id: str,
        options: FeelsLikeOptions,
        parked_mode: Callable[[], HvacMode | None] | None = None,
    ) -> None:
        self._hass = hass
        self._coordinator = coordinator
        self.entity_id = entity_id
        self.options = options
        self._parked_mode = parked_mode
        self._adjust = 0.0
        self._raw = 0.0
        self._at: float | None = None
        self._source: str | None = None
        self._auto_active: HvacMode | None = None

    @property
    def entities(self) -> list[str]:
        """Entity ids whose state changes affect the control temperature."""
        if self.options.humidity_entity:
            return [self.entity_id, self.options.humidity_entity]
        return [self.entity_id]

    @property
    def adjust(self) -> float:
        """Smoothed adjustment in C; 0.0 when the option does not cover the parked or unit mode."""
        return self._adjust if self._applies() else 0.0

    @property
    def raw_adjust(self) -> float:
        """Unsmoothed adjustment from the latest update, in C."""
        return self._raw

    @property
    def humidity_source(self) -> str | None:
        """Source of the last humidity read: "entity", "unit" or None."""
        return self._source

    def auto_active(self) -> HvacMode | None:
        """AUTO operating direction: the reported one, else the last one reported."""
        active = self._coordinator.data.auto_active
        if active in (HvacMode.HEAT, HvacMode.COOL):
            self._auto_active = active
        return self._auto_active

    def seed_auto_active(self, active: HvacMode) -> None:
        """Last AUTO direction known from before a restart, used until one is reported."""
        if self._auto_active is None:
            self._auto_active = active

    def applies(self, mode: HvacMode | None) -> bool:
        """The option covers mode, with AUTO resolved by auto_active()."""
        return self.options.applies(mode, self.auto_active())

    def _applies(self) -> bool:
        parked = None if self._parked_mode is None else self._parked_mode()
        return self.applies(parked or self._coordinator.data.effective_mode)

    def humidity(self) -> float | None:
        """Configured entity humidity reported within FL_HUMIDITY_STALE_S, else the unit's."""
        entity = self.options.humidity_entity
        if entity:
            state = self._hass.states.get(entity)
            if reported_within(state, FL_HUMIDITY_STALE_S):
                value = state_percent(state)
                if value is not None:
                    self._source = "entity"
                    return value
        unit = self._coordinator.data.effective_humidity
        if unit is not None and 0.0 <= unit <= 100.0:
            self._source = "unit"
            return float(unit)
        self._source = None
        return None

    def dry_celsius(self, stale_after: float) -> float | None:
        """Fresh dry temperature of the mapped sensor in C."""
        return fresh_celsius(self._hass.states.get(self.entity_id), stale_after)

    def update(self, now: float | None = None) -> float:
        """Advance the smoothed adjustment toward the current raw value and return it."""
        now = time.monotonic() if now is None else now
        dry = state_celsius(self._hass.states.get(self.entity_id))
        rh = self.humidity()
        opts = self.options
        if dry is None or rh is None:
            self._raw = 0.0
        else:
            self._raw = comfort_adjust(dry, rh, opts.ref_rh, opts.weight, opts.max_adjust)
        if self._at is None or opts.tau <= 0:
            self._adjust = self._raw
        else:
            alpha = 1.0 - math.exp(-max(now - self._at, 0.0) / opts.tau)
            self._adjust += alpha * (self._raw - self._adjust)
        self._at = now
        return self._adjust

    def celsius(self, stale_after: float, now: float | None = None) -> float | None:
        """Dry temperature plus the adjustment when it applies; None when dry is not fresh."""
        dry = self.dry_celsius(stale_after)
        self.update(now)
        if dry is None:
            return None
        return dry + self.adjust
