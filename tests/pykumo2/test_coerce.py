"""Tests for lenient wire-value coercion."""

import math

import pytest

from custom_components.ha_kumo_ws.pykumo2.util.coerce import as_bool, as_float, as_int, as_str, dig


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (1, 1.0),
        (2.5, 2.5),
        (-3, -3.0),
        (True, None),
        (False, None),
        ("1", None),
        (None, None),
        (math.inf, None),
        (-math.inf, None),
        (math.nan, None),
    ],
)
def test_as_float(value: object, expected: float | None) -> None:
    assert as_float(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(3, 3), (3.0, 3), (3.5, None), (True, None), ("3", None), (math.nan, None)],
)
def test_as_int(value: object, expected: int | None) -> None:
    assert as_int(value) == expected


@pytest.mark.parametrize(
    ("value", "expected"),
    [(True, True), (False, False), (1, True), (0, False), (2, None), ("true", None), (1.0, None)],
)
def test_as_bool(value: object, expected: bool | None) -> None:
    assert as_bool(value) is expected


@pytest.mark.parametrize(
    ("value", "expected"), [("abc", "abc"), ("", None), (5, None), (None, None)]
)
def test_as_str(value: object, expected: str | None) -> None:
    assert as_str(value) == expected


def test_dig_walks_nested_mappings() -> None:
    data = {"a": {"b": {"c": 7}}}
    assert dig(data, "a", "b", "c") == 7
    assert dig(data, "a", "x", "c") is None
    assert dig(data, "a", "b", "c", "d") is None
    assert dig([1, 2], "a") is None
    assert dig(data) == data
