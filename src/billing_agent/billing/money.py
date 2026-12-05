"""Money helpers. Amounts are ``Decimal`` with two places; the API gets strings like ``"1500.00"``.

``float`` is rejected everywhere: a price that went through float once is not trusted.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any

CURRENCY = "RUB"
CENT = Decimal("0.01")


class MoneyError(ValueError):
    pass


def to_money(value: Decimal | str | int) -> Decimal:
    """Convert to a two-place ``Decimal``. Rejects float, negatives and fractions of a kopeck."""
    if isinstance(value, (bool, float)):
        raise MoneyError(f"money must not be {type(value).__name__}: {value!r}")
    try:
        d = value if isinstance(value, Decimal) else Decimal(str(value))
    except InvalidOperation as exc:
        raise MoneyError(f"not a money value: {value!r}") from exc
    if not d.is_finite():
        raise MoneyError(f"not a money value: {value!r}")
    if d < 0:
        raise MoneyError(f"money must not be negative: {value!r}")
    q = d.quantize(CENT)
    if q != d:
        raise MoneyError(f"money has more than two decimals: {value!r}")
    return q


def fmt(value: Decimal) -> str:
    """``Decimal("1500")`` → ``"1500.00"``."""
    return f"{to_money(value):.2f}"


def amount_obj(value: Decimal, currency: str = CURRENCY) -> dict[str, str]:
    return {"value": fmt(value), "currency": currency}


def parse_amount(obj: Any) -> Decimal:
    """Read ``{"value": "1500.00", "currency": "RUB"}`` from an MCP response."""
    if not isinstance(obj, dict) or "value" not in obj:
        raise MoneyError(f"not an amount object: {obj!r}")
    if obj.get("currency", CURRENCY) != CURRENCY:
        raise MoneyError(f"unexpected currency: {obj.get('currency')!r}")
    return to_money(str(obj["value"]))
