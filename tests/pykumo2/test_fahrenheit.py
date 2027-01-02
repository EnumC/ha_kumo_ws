"""Mitsubishi's Fahrenheit tables."""

from itertools import pairwise

import pytest

from custom_components.ha_kumo_ws.pykumo2.domain.fahrenheit import TABLES


@pytest.mark.parametrize(
    ("table", "fahrenheit", "celsius"),
    [
        ("standard", 61, 16.0),
        ("standard", 66, 18.5),
        ("standard", 67, 19.0),
        ("standard", 70, 21.5),
        ("standard", 88, 30.5),
        ("msz_a24na", 59, 16.0),
        ("msz_a24na", 70, 21.5),
        ("msz_a24na", 89, 31.0),
    ],
)
def test_table_values(table: str, fahrenheit: int, celsius: float) -> None:
    assert TABLES[table].to_celsius(fahrenheit) == celsius
    assert TABLES[table].to_fahrenheit(celsius) == fahrenheit


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize("fahrenheit", range(40, 100))
def test_whole_degrees_round_trip(table: str, fahrenheit: int) -> None:
    celsius = TABLES[table].to_celsius(fahrenheit)
    assert (celsius * 2).is_integer()
    assert TABLES[table].to_fahrenheit(celsius) == fahrenheit


@pytest.mark.parametrize(
    ("celsius", "fahrenheit"), [(19.5, 67), (20.5, 69), (10.0, 50), (31.0, 88)]
)
def test_celsius_without_an_entry_uses_arithmetic(celsius: float, fahrenheit: int) -> None:
    assert TABLES["standard"].to_fahrenheit(celsius) == fahrenheit


@pytest.mark.parametrize(("table", "low"), [("standard", 0), ("msz_a24na", 160)])
def test_room_temperature_never_steps_back(table: str, low: int) -> None:
    shown = [TABLES[table].to_fahrenheit(tenths / 10) for tenths in range(low, 400)]
    assert all(a <= b for a, b in pairwise(shown))


def test_fractional_request_uses_the_nearest_degree() -> None:
    assert TABLES["standard"].to_celsius(69.998) == 21.5
