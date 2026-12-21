"""Exact decimal strings for stored financial values."""

import re
from decimal import Context, Decimal

_MONEY = re.compile(r"-?[0-9]+(?:\.[0-9]+)?")
_MAX_STORED = Decimal("9999999999999999.99")
_CENT = Decimal("0.01")
_ZERO = Decimal("0.00")


class StoredMoneyRangeError(ValueError):
    pass


class StoredMoneyPrecisionError(ValueError):
    pass


def parse_stored_money(value: object) -> Decimal:
    if not isinstance(value, str) or _MONEY.fullmatch(value) is None:
        raise ValueError("Expected a decimal string.")
    return validate_stored_money(Decimal(value))


def validate_stored_money(amount: Decimal) -> Decimal:
    if not isinstance(amount, Decimal) or not amount.is_finite():
        raise ValueError("Expected a finite decimal amount.")
    if amount.copy_abs() > _MAX_STORED:
        raise StoredMoneyRangeError("Amount exceeds the storage range.")
    cents = amount.quantize(_CENT, context=Context(prec=18))
    if cents != amount:
        raise StoredMoneyPrecisionError("Amount must be exact to the kopeck.")
    return _ZERO if cents.is_zero() else cents


def format_money(amount: Decimal) -> str:
    """Serialize an amount already expressed in whole kopecks."""
    return format(_ZERO if amount.is_zero() else amount, ".2f")
