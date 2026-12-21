"""Mitsubishi's Fahrenheit/Celsius mapping.

Units store setpoints in 0.5 C steps. The Comfort app and the remotes map
whole Fahrenheit degrees to those steps with a fixed table that differs from
arithmetic between 64 and 72 F (for example 70 F is 21.5 C, not 21.0 C).
Display goes through a second table, which is not the exact inverse: 19.0 C
and 19.5 C both show as 67 F. Values outside the tables use arithmetic,
rounded to a 0.5 C step on the way in and to a whole degree on the way out.

Table values from ha-comfort (https://github.com/dkmcgowan/ha-comfort),
MIT License; see NOTICE.md.
"""

from __future__ import annotations

F_TO_C: dict[int, float] = {
    61: 16.0, 62: 16.5, 63: 17.0, 64: 17.5, 65: 18.0, 66: 18.5,
    67: 19.5, 68: 20.0, 69: 21.0, 70: 21.5, 71: 22.0, 72: 22.5,
    73: 23.0, 74: 23.5, 75: 24.0, 76: 24.5, 77: 25.0, 78: 25.5,
    79: 26.0, 80: 26.5,
}  # fmt: skip

C_TO_F: dict[float, int] = {
    16.0: 61, 16.5: 62, 17.0: 63, 17.5: 64, 18.0: 65, 18.5: 66,
    19.0: 67, 19.5: 67, 20.0: 68, 20.5: 69, 21.0: 69, 21.5: 70,
    22.0: 71, 22.5: 72, 23.0: 73, 23.5: 74, 24.0: 75, 24.5: 76,
    25.0: 77, 25.5: 78, 26.0: 79, 26.5: 80,
}  # fmt: skip


def c_to_f(celsius: float) -> int:
    """Whole Fahrenheit degrees the Comfort app shows for a Celsius value."""
    if (mapped := C_TO_F.get(celsius)) is not None:
        return mapped
    return round(celsius * 9 / 5 + 32)


def f_to_c(fahrenheit: float) -> float:
    """Celsius setpoint, in 0.5 steps, the Comfort app sends for a Fahrenheit value."""
    whole = round(fahrenheit)
    if (mapped := F_TO_C.get(whole)) is not None:
        return mapped
    return round((whole - 32) * 5 / 9 * 2) / 2
