"""Exact Decimal financial math and exchange tick/step normalization."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_DOWN, ROUND_HALF_UP, ROUND_UP
from typing import Any


def to_decimal(value: Any, *, default: Decimal | None = None, field_name: str = "value") -> Decimal:
    """Parse any numeric input into a finite Decimal. Raises ValueError if invalid and no default."""
    if value is None or value == "":
        if default is not None:
            return default
        raise ValueError(f"{field_name} 缺失")
    if isinstance(value, bool):
        if default is not None:
            return default
        raise ValueError(f"{field_name} 不能为布尔值")
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value).strip())
    except (InvalidOperation, TypeError, ValueError):
        if default is not None:
            return default
        raise ValueError(f"{field_name} 格式无效: {value!r}") from None
    if not d.is_finite():
        if default is not None:
            return default
        raise ValueError(f"{field_name} 必须为有限数值")
    return d


def require_positive_decimal(value: Any, field_name: str = "value") -> Decimal:
    d = to_decimal(value, field_name=field_name)
    if d <= 0:
        raise ValueError(f"{field_name} 必须大于 0（当前: {d}）")
    return d


def require_non_negative_decimal(value: Any, field_name: str = "value") -> Decimal:
    d = to_decimal(value, field_name=field_name)
    if d < 0:
        raise ValueError(f"{field_name} 不能为负数（当前: {d}）")
    return d


def step_from_precision(precision: Any, default: Decimal = Decimal("0.0001")) -> Decimal:
    """Convert ccxt precision (either decimal step like 0.01 or integer decimal places like 2) to Decimal step."""
    if precision is None or precision == "":
        return default
    if isinstance(precision, int) and not isinstance(precision, bool):
        if precision < 0:
            return default
        return Decimal(1).scaleb(-precision)
    d = to_decimal(precision, default=default)
    if d <= 0:
        return default
    if d >= 1 and d == d.to_integral_value():
        return Decimal(1).scaleb(-int(d))
    return d


def quantize_to_step(value: Decimal, step: Decimal, rounding: str = ROUND_DOWN) -> Decimal:
    """Snap a Decimal value to an exact multiple of `step`."""
    if not value.is_finite() or not step.is_finite() or step <= 0:
        raise ValueError("数值与步长必须为有限正数")
    units = (value / step).to_integral_value(rounding=rounding)
    return (units * step).normalize() if (units * step) != 0 else Decimal("0")


def normalize_price(price: Any, tick_size: Any, *, rounding: str = ROUND_HALF_UP) -> Decimal:
    """Normalize a price to the exchange's exact tick size using Decimal."""
    p = require_positive_decimal(price, "price")
    tick = require_positive_decimal(tick_size, "tick_size")
    snapped = quantize_to_step(p, tick, rounding=rounding)
    if snapped <= 0:
        raise ValueError(f"规范化后价格无效: price={p}, tick={tick}")
    return snapped


def normalize_amount(
    amount: Any,
    step_size: Any,
    *,
    min_amount: Any = None,
    rounding: str = ROUND_DOWN,
) -> Decimal:
    """Floor an order amount to exchange step size; return 0 if below min_amount."""
    a = require_non_negative_decimal(amount, "amount")
    step = require_positive_decimal(step_size, "step_size")
    snapped = quantize_to_step(a, step, rounding=rounding)
    if min_amount is not None:
        minimum = require_non_negative_decimal(min_amount, "min_amount")
        if snapped < minimum:
            return Decimal("0")
    return snapped


def decimal_str(value: Decimal) -> str:
    """Format Decimal without scientific notation or trailing insignificant zeros."""
    if not value.is_finite():
        raise ValueError("Decimal 必须有限")
    normalized = value.normalize()
    text = format(normalized, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"
