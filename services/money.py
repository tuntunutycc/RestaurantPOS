"""Deterministic whole-Kyat (1 Kyat) rounding using Decimal ROUND_HALF_UP."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

_ONE_KYAT = Decimal("1")
_HUNDRED = Decimal("100")


def to_decimal(value) -> Decimal:
    """Convert numeric input to Decimal cleanly via str() to avoid binary float artifacts."""
    if value is None or value == "":
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")
    if not d.is_finite():
        return Decimal("0")
    return d


def round_kyat(value) -> float:
    """Round any computed money amount to whole 1 Kyat using ROUND_HALF_UP."""
    rounded = to_decimal(value).quantize(_ONE_KYAT, rounding=ROUND_HALF_UP)
    if rounded == 0:
        return 0.0
    return float(rounded)


def percent_of_kyat(base_amount, percent_value) -> float:
    """Compute (base_amount * percent_value / 100) in Decimal, then round to whole Kyat."""
    base_d = to_decimal(base_amount)
    pct_d = to_decimal(percent_value)
    if base_d <= 0 or pct_d <= 0:
        return 0.0
    return round_kyat((base_d * pct_d) / _HUNDRED)


def subtract_kyat(a, b, *, floor_zero: bool = False) -> float:
    """Exact Decimal subtraction rounded to whole Kyat."""
    diff = to_decimal(a) - to_decimal(b)
    if floor_zero and diff < 0:
        return 0.0
    return round_kyat(diff)


def add_kyat(*values) -> float:
    """Exact Decimal summation rounded to whole Kyat."""
    total = sum((to_decimal(v) for v in values), Decimal("0"))
    return round_kyat(total)
