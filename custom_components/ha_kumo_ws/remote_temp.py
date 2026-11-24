"""RemoteTempFeeder: feed a Home Assistant temperature sensor to one unit."""

import asyncio
import logging
import math
from collections.abc import Callable, Coroutine
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import Event, EventStateChangedData, HassJob, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import DOMAIN, RT_STALE_MAX, RT_STALE_MIN
from .coordinator import KumoDeviceCoordinator
from .pykumo2.domain.commands import InjectRoomTemp, SetTempSource
from .pykumo2.domain.enums import TempSource
from .repairs import ISSUE_REMOTE_TEMP_LOST, async_clear_unit_issue, async_raise_unit_issue

if TYPE_CHECKING:
    from .feels_like import ControlTemperature

_LOGGER = logging.getLogger(__name__)

DEBOUNCE_S = 5.0
MIN_INTERVAL_S = 5
HISTORY_S = 86400
DERIVE_INTERVAL_S = 21600
MIN_GAPS = 5
STALE_FACTOR = 1.5
RESTORE_RETRY_S = 60.0
STORAGE_VERSION = 1
_UNITS = {
    UnitOfTemperature.CELSIUS: UnitOfTemperature.CELSIUS,
    "C": UnitOfTemperature.CELSIUS,
    None: UnitOfTemperature.CELSIUS,
    UnitOfTemperature.FAHRENHEIT: UnitOfTemperature.FAHRENHEIT,
    "F": UnitOfTemperature.FAHRENHEIT,
    UnitOfTemperature.KELVIN: UnitOfTemperature.KELVIN,
}


def state_celsius(state: State | None) -> float | None:
    """Numeric temperature of state in Celsius, or None when unusable."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    unit = _UNITS.get(state.attributes.get(ATTR_UNIT_OF_MEASUREMENT))
    if unit is None or not math.isfinite(value):
        return None
    return TemperatureConverter.convert(value, unit, UnitOfTemperature.CELSIUS)


def state_percent(state: State | None) -> float | None:
    """Numeric percentage of state within 0 to 100, or None when unusable."""
    if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
        return None
    try:
        value = float(state.state)
    except ValueError:
        return None
    return value if math.isfinite(value) and 0.0 <= value <= 100.0 else None


def reported_within(state: State | None, seconds: float) -> bool:
    """The state was reported within seconds, even without a value change."""
    return state is not None and (dt_util.utcnow() - state.last_reported).total_seconds() <= seconds


def fresh_celsius(state: State | None, stale_after: float) -> float | None:
    """state_celsius of a state reported within stale_after seconds, else None."""
    return state_celsius(state) if reported_within(state, stale_after) else None


def default_stale_after(stale_after: float | None) -> float:
    """Configured stale threshold, or the maximum until one is derived from history."""
    return float(RT_STALE_MAX if stale_after is None else stale_after)


def longest_report_gap(states: list[State]) -> float | None:
    """Longest seconds between consecutive usable reports; None without enough samples."""
    gaps: list[float] = []
    previous: State | None = None
    for state in states:
        if state_celsius(state) is None:
            previous = None
            continue
        if previous is not None:
            gaps.append((state.last_updated - previous.last_reported).total_seconds())
        previous = state
    return max(gaps) if len(gaps) >= MIN_GAPS else None


def auto_stale_after(gap: float | None) -> float:
    """Stale threshold from the longest reporting gap, within 5 to 30 minutes."""
    if gap is None:
        return RT_STALE_MAX
    return min(max(gap * STALE_FACTOR, RT_STALE_MIN), RT_STALE_MAX)


async def async_longest_report_gap(hass: HomeAssistant, entity_id: str) -> float | None:
    """Longest reporting gap of entity_id over the last day, from the recorder."""
    if "recorder" not in hass.config.components:
        return None
    from homeassistant.components.recorder import history
    from homeassistant.helpers.recorder import get_instance

    start = dt_util.utcnow() - timedelta(seconds=HISTORY_S)
    try:
        states = await get_instance(hass).async_add_executor_job(
            history.state_changes_during_period, hass, start, None, entity_id
        )
    except Exception:
        _LOGGER.debug("No history for %s", entity_id, exc_info=True)
        return None
    return longest_report_gap(states.get(entity_id, []))


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.temp_source", private=True)


class SourceRecords:
    """Units a feeder switched to tempSource=api and the source to restore, by serial."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store = _store(hass, entry_id)
        self._data: dict[str, TempSource | None] = {}

    async def async_load(self) -> None:
        raw = await self._store.async_load() or {}
        self._data = {
            serial: TempSource.parse(record.get("previous"))
            for serial, record in raw.items()
            if isinstance(record, dict)
        }

    def pending(self, serial: str) -> bool:
        return serial in self._data

    def previous(self, serial: str) -> TempSource | None:
        return self._data.get(serial)

    def serials(self) -> set[str]:
        return set(self._data)

    async def async_set(self, serial: str, previous: TempSource | None) -> None:
        if serial in self._data and self._data[serial] is previous:
            return
        self._data[serial] = previous
        await self._async_save()

    async def async_pop(self, serial: str) -> None:
        if serial in self._data:
            del self._data[serial]
            await self._async_save()

    async def _async_save(self) -> None:
        await self._store.async_save(
            {
                serial: {"previous": None if source is None else source.value}
                for serial, source in sorted(self._data.items())
            }
        )


async def async_remove_sources(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the temperature source Store for entry_id."""
    await _store(hass, entry_id).async_remove()


async def async_restore_source(coordinator: KumoDeviceCoordinator, records: SourceRecords) -> None:
    """The unit is left on api without a feeder: restore its source, retrying until done."""
    serial = coordinator.serial
    warned = False
    while records.pending(serial):
        current = coordinator.data.temp_source
        if current is not None and current is not TempSource.API:
            break
        if current is TempSource.API:
            try:
                await coordinator.async_execute(
                    SetTempSource(records.previous(serial) or TempSource.RETURNAIR)
                )
            except ServiceValidationError as err:
                _LOGGER.warning("Could not restore temperature source for %s: %s", serial, err)
                break
            except HomeAssistantError as err:
                if not warned:
                    warned = True
                    _LOGGER.warning("Could not restore temperature source for %s: %s", serial, err)
            else:
                break
        await asyncio.sleep(RESTORE_RETRY_S)
    await records.async_pop(serial)


class RemoteTempFeeder:
    """Injects the mapped sensor on change (debounced) and on a heartbeat."""

    # With manage_source the previous tempSource is restored if the sensor is lost or on unload.
    # Injection pauses while the unit reports a source other than api (user override).

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        coordinator: KumoDeviceCoordinator,
        records: SourceRecords,
        *,
        entity_id: str,
        interval: float,
        manage_source: bool,
        stale_after: float | None,
        lost_after: float,
        feels_like: ControlTemperature | None = None,
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._coordinator = coordinator
        self._records = records
        self.entity_id = entity_id
        self._feels_like = feels_like
        self._injected_dry = 0.0
        self._injected_adjust = 0.0
        self._interval = max(float(interval), MIN_INTERVAL_S)
        self._manage_source = manage_source
        self._auto_stale = stale_after is None
        self._stale_after = timedelta(seconds=default_stale_after(stale_after))
        self._lost_after = lost_after
        self._lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self._unsubs: list[Callable[[], None]] = []
        self._unsub_debounce: Callable[[], None] | None = None
        self._unsub_lost: Callable[[], None] | None = None
        self._debounce_job = HassJob(self._on_debounce, cancel_on_shutdown=True)
        self._lost_job = HassJob(self._on_lost, cancel_on_shutdown=True)
        self._previous = records.previous(coordinator.serial)
        self._managed = False
        self._paused = False
        self._lost = False
        self._stopping = False

    @property
    def managed(self) -> bool:
        """True while the unit regulates on this feeder (tempSource=api set by us)."""
        return self._managed

    @callback
    def async_start(self) -> None:
        self._unsubs.append(
            async_track_state_change_event(self._hass, [self.entity_id], self._on_state)
        )
        if self._feels_like is not None and (humidity := self._feels_like.options.humidity_entity):
            self._unsubs.append(
                async_track_state_change_event(self._hass, [humidity], self._on_humidity)
            )
        self._unsubs.append(
            async_track_time_interval(
                self._hass,
                self._on_heartbeat,
                timedelta(seconds=self._interval),
                cancel_on_shutdown=True,
            )
        )
        if self._auto_stale:
            self._unsubs.append(
                async_track_time_interval(
                    self._hass,
                    self._on_derive,
                    timedelta(seconds=DERIVE_INTERVAL_S),
                    cancel_on_shutdown=True,
                )
            )
            self._spawn(self._async_derive_stale_after(), "derive")
        if self._dry() is None:
            self._start_lost_timer()
        else:
            self._spawn(self._async_inject(), "inject")

    async def async_stop(self) -> None:
        """Cancel timers and pending work, then restore the previous source."""
        self._stopping = True
        while self._unsubs:
            self._unsubs.pop()()
        self._cancel_debounce()
        self._cancel_lost_timer()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self._async_restore()
        async_clear_unit_issue(self._hass, ISSUE_REMOTE_TEMP_LOST, self._coordinator.serial)

    def _dry(self) -> float | None:
        return state_celsius(self._hass.states.get(self.entity_id))

    def _adjust(self) -> float:
        if self._feels_like is None:
            return 0.0
        self._feels_like.update()
        return self._feels_like.adjust

    @property
    def injected_dry(self) -> float | None:
        """Dry part of the last injected value while the unit uses an adjusted one, else None."""
        if not self._injected_adjust or self._coordinator.data.temp_source is not TempSource.API:
            return None
        return self._injected_dry

    @property
    def stale_after(self) -> float:
        """Seconds without a report before the sensor counts as stale."""
        return self._stale_after.total_seconds()

    @callback
    def _on_derive(self, _now: datetime) -> None:
        self._spawn(self._async_derive_stale_after(), "derive")

    async def _async_derive_stale_after(self) -> None:
        gap = await async_longest_report_gap(self._hass, self.entity_id)
        self._stale_after = timedelta(seconds=auto_stale_after(gap))

    def _fresh(self) -> bool:
        return reported_within(self._hass.states.get(self.entity_id), self.stale_after)

    def _pending(self) -> bool:
        """A restore is owed: api was set this session, or by an earlier one and persisted."""
        return self._managed or (
            self._manage_source and self._records.pending(self._coordinator.serial)
        )

    def _spawn(self, coro: Coroutine[Any, Any, None], what: str) -> None:
        task = self._entry.async_create_background_task(
            self._hass, coro, f"{DOMAIN} {self._coordinator.serial} remote temp {what}"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    @callback
    def _on_state(self, event: Event[EventStateChangedData]) -> None:
        if state_celsius(event.data["new_state"]) is None:
            self._start_lost_timer()
            return
        self._cancel_lost_timer()
        if self._lost:
            self._lost = False
            async_clear_unit_issue(self._hass, ISSUE_REMOTE_TEMP_LOST, self._coordinator.serial)
        # Changes within the window coalesce; the latest value is sent when it closes.
        if self._unsub_debounce is None:
            self._unsub_debounce = async_call_later(self._hass, DEBOUNCE_S, self._debounce_job)

    @callback
    def _on_humidity(self, _event: Event[EventStateChangedData]) -> None:
        if not self._lost and self._unsub_debounce is None:
            self._unsub_debounce = async_call_later(self._hass, DEBOUNCE_S, self._debounce_job)

    @callback
    def _on_debounce(self, _now: datetime) -> None:
        self._unsub_debounce = None
        self._spawn(self._async_inject(), "inject")

    @callback
    def _on_heartbeat(self, _now: datetime) -> None:
        if self._lost:
            # Retry a restore that failed while the link was not local.
            if self._pending():
                self._spawn(self._async_restore(), "restore")
            return
        self._spawn(self._async_inject(), "inject")

    @callback
    def _on_lost(self, _now: datetime) -> None:
        self._unsub_lost = None
        self._lost = True
        _LOGGER.warning(
            "Remote temperature sensor for %s unavailable for %d s",
            self._coordinator.serial,
            self._lost_after,
        )
        if self._manage_source:
            async_raise_unit_issue(self._hass, ISSUE_REMOTE_TEMP_LOST, self._coordinator)
            self._spawn(self._async_restore(), "restore")

    @callback
    def _start_lost_timer(self) -> None:
        if self._unsub_lost is None and not self._lost:
            self._unsub_lost = async_call_later(self._hass, self._lost_after, self._lost_job)

    @callback
    def _cancel_lost_timer(self) -> None:
        if self._unsub_lost is not None:
            self._unsub_lost()
            self._unsub_lost = None

    @callback
    def _cancel_debounce(self) -> None:
        if self._unsub_debounce is not None:
            self._unsub_debounce()
            self._unsub_debounce = None

    async def _async_inject(self) -> None:
        coordinator = self._coordinator
        async with self._lock:
            celsius = self._dry()
            adjust = self._adjust()
            if celsius is None or self._lost or self._stopping or not coordinator.link_is_local:
                return
            current = coordinator.data.temp_source
            if self._manage_source and current is TempSource.UNSET:
                # unset cannot be written, so the adapter lost the source (reset or reconnect).
                self._paused = False
                self._managed = False
            try:
                if self._manage_source and not self._managed and not self._paused:
                    if not self._fresh():
                        return
                    await coordinator.async_execute(SetTempSource(TempSource.API))
                    self._managed = True
                    if current not in (None, TempSource.API, TempSource.UNSET):
                        self._previous = current
                    await self._records.async_set(coordinator.serial, self._previous)
                elif current is not TempSource.API:
                    await self._async_release()
                    return
                elif self._paused:
                    self._paused = False
                    self._managed = True
                previous = self._injected_dry, self._injected_adjust
                self._injected_dry, self._injected_adjust = celsius, adjust
                try:
                    await coordinator.async_execute(InjectRoomTemp(celsius + adjust))
                except HomeAssistantError:
                    self._injected_dry, self._injected_adjust = previous
                    coordinator.async_update_listeners()
                    raise
            except HomeAssistantError as err:
                _LOGGER.debug("Remote temperature for %s not sent: %s", coordinator.serial, err)

    async def _async_restore(self) -> None:
        async with self._lock:
            current = self._coordinator.data.temp_source
            if not self._pending() or current is None:
                return
            if current is not TempSource.API:
                await self._async_release()
                return
            target = self._previous or TempSource.RETURNAIR
            try:
                await self._coordinator.async_execute(SetTempSource(target))
            except HomeAssistantError as err:
                _LOGGER.warning(
                    "Could not restore temperature source for %s: %s",
                    self._coordinator.serial,
                    err,
                )
                return
            self._managed = False
            self._previous = None
            await self._records.async_pop(self._coordinator.serial)

    async def _async_release(self) -> None:
        """Another source was chosen: stop managing it until api is reported again."""
        self._paused = self._manage_source
        self._managed = False
        self._previous = None
        await self._records.async_pop(self._coordinator.serial)
