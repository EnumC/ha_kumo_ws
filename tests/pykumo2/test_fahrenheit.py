"""Tests for Mitsubishi's Fahrenheit/Celsius mapping."""

import pytest

from custom_components.ha_kumo_ws.pykumo2.domain.fahrenheit import C_TO_F, F_TO_C, c_to_f, f_to_c


@pytest.mark.parametrize(
    ("fahrenheit", "celsius"),
    [(64, 17.5), (65, 18.0), (66, 18.5), (67, 19.5), (69, 21.0), (70, 21.5), (72, 22.5)],
)
def test_f_to_c_uses_mitsubishi_table(fahrenheit: int, celsius: float) -> None:
    assert f_to_c(fahrenheit) == celsius


@pytest.mark.parametrize(
    ("celsius", "fahrenheit"),
    # Issue #8: 18.5 C shows as 66 F in the app (arithmetic gives 65).
    # 18.0, 21.0 and 22.0 C read 65, 69 and 71 F on a real unit in the app.
    [(18.0, 65), (18.5, 66), (19.0, 67), (19.5, 67), (21.0, 69), (22.0, 71), (22.5, 72)],
)
def test_c_to_f_uses_mitsubishi_table(celsius: float, fahrenheit: int) -> None:
    assert c_to_f(celsius) == fahrenheit


@pytest.mark.parametrize(
    ("celsius", "fahrenheit"), [(15.0, 59), (28.0, 82), (30.0, 86), (22.3, 72)]
)
def test_c_to_f_outside_table_rounds(celsius: float, fahrenheit: int) -> None:
    assert c_to_f(celsius) == fahrenheit


@pytest.mark.parametrize(
    ("fahrenheit", "celsius"), [(59, 15.0), (82, 28.0), (86, 30.0), (70.4, 21.5)]
)
def test_f_to_c_outside_table_rounds_to_half_degree(fahrenheit: float, celsius: float) -> None:
    assert f_to_c(fahrenheit) == celsius


@pytest.mark.parametrize("fahrenheit", range(50, 91))
def test_setpoint_round_trips(fahrenheit: int) -> None:
    """A setpoint chosen in Fahrenheit reads back as the same Fahrenheit value."""
    celsius = f_to_c(fahrenheit)
    assert celsius * 2 == int(celsius * 2)
    assert c_to_f(celsius) == fahrenheit


def test_tables_cover_same_setpoints() -> None:
    assert set(F_TO_C.values()) <= set(C_TO_F)
