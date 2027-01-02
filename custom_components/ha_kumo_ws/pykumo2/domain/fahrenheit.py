"""Mitsubishi's Fahrenheit to Celsius setpoint tables, see NOTICE.md."""

from collections.abc import Mapping

from .commands import round_half


class FahrenheitTable:
    """Whole Fahrenheit degrees to 0.5 C steps and back; arithmetic where the table has no entry."""

    def __init__(self, celsius: Mapping[int, float]) -> None:
        self._celsius = dict(celsius)
        self._fahrenheit = {c: f for f, c in celsius.items()}

    def to_celsius(self, fahrenheit: float) -> float:
        whole = round(fahrenheit)
        return self._celsius.get(whole, round_half((whole - 32) / 1.8))

    def to_fahrenheit(self, celsius: float) -> int:
        half = round_half(celsius)
        return self._fahrenheit.get(half, round(half * 1.8 + 32))


TABLES: dict[str, FahrenheitTable] = {
    "standard": FahrenheitTable(
        {
            **{f: 16.0 + (f - 61) / 2 for f in range(61, 68)},
            68: 20.0,
            **{f: 21.0 + (f - 69) / 2 for f in range(69, 89)},
        }
    ),
    "msz_a24na": FahrenheitTable({f: 16.0 + (f - 59) / 2 for f in range(59, 90)}),
}
