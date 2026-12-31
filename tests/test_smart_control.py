from types import SimpleNamespace
from unittest.mock import Mock

from custom_components.ha_kumo_ws.pykumo2.domain.enums import HvacMode
from custom_components.ha_kumo_ws.pykumo2.domain.state import DeviceState
from custom_components.ha_kumo_ws.smart_control import Park, SmartController


class _Records:
    def __init__(self, record: Park) -> None:
        self.record = record

    def pop(self, _serial: str) -> Park | None:
        record, self.record = self.record, None
        return record

    def get(self, _serial: str) -> Park | None:
        return self.record


def _controller(record: Park) -> SmartController:
    controller = SmartController.__new__(SmartController)
    controller._records = _Records(record)
    controller._serial = "unit"
    controller._coordinator = SimpleNamespace(async_update_listeners=Mock())
    controller._epoch = 0
    controller._settle_until = 30.0
    controller._retry_at = 0.0
    controller._parked_power_on_pending = False
    controller._parked_power_on_updated_at = None
    controller.options = SimpleNamespace(min_off=300.0)
    return controller


def test_single_stale_power_on_report_does_not_cancel_park() -> None:
    record = Park(HvacMode.HEAT, 0.0)
    controller = _controller(record)
    stale_on = DeviceState("unit", power=True, updated_at=40.0)

    controller._evaluate_parked(record, stale_on, 40.0)
    controller._evaluate_parked(record, stale_on, 70.0)
    controller._evaluate_parked(
        record, DeviceState("unit", power=False, updated_at=80.0), 80.0
    )

    assert controller._records.get("unit") is record
    controller._coordinator.async_update_listeners.assert_not_called()


def test_distinct_power_on_reports_cancel_park() -> None:
    record = Park(HvacMode.HEAT, 0.0)
    controller = _controller(record)

    controller._evaluate_parked(record, DeviceState("unit", power=True, updated_at=40.0), 40.0)
    controller._evaluate_parked(record, DeviceState("unit", power=True, updated_at=80.0), 80.0)

    assert controller._records.get("unit") is None
    controller._coordinator.async_update_listeners.assert_called_once()
