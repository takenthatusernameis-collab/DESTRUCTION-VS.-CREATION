"""Shared resource bounds for untrusted financial Decimal values.

The limits keep caller-controlled coefficients and exponents bounded before
financial arithmetic reaches the default Decimal context.
"""
from __future__ import annotations

from decimal import Decimal, localcontext
from functools import wraps

MAX_DECIMAL_COEFFICIENT_DIGITS = 128
MAX_DECIMAL_TEXT_LENGTH = 128
# Keep accepted ratios inside Decimal's default exponent range, including
# one carry digit from addition. ±1,000 allowed overflow in risk arithmetic.
MAX_DECIMAL_EXPONENT = 1_000
MAX_RISK_DECIMAL_EXPONENT = 400
# The accepted input exponents span ±1,000. Four chained input magnitudes,
# their full exponent alignment, and bounded aggregation fit inside this
# isolated working context without inheriting the process-wide 28-digit default.
MAX_DECIMAL_ARITHMETIC_PRECISION = (
    MAX_DECIMAL_EXPONENT * 4 + MAX_DECIMAL_COEFFICIENT_DIGITS * 4 + 32
)


def financial_precision(function):
    """Run one financial calculation under a bounded, isolated Decimal context."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        with localcontext() as context:
            context.prec = MAX_DECIMAL_ARITHMETIC_PRECISION
            return function(*args, **kwargs)
    return wrapped



def is_risk_safe_decimal(value: object) -> bool:
    """Return whether a finite Decimal is safe for risk-gate arithmetic.

    The tighter ±400 adjusted-exponent envelope keeps ratios of accepted
    magnitudes within the default Decimal context while preserving the wider
    general-purpose budget used by historical backtests.
    """
    if not is_supported_decimal(value):
        return False
    _sign, _digits, exponent = value.as_tuple()
    if type(exponent) is not int or abs(exponent) > MAX_RISK_DECIMAL_EXPONENT:
        return False
    return value.is_zero() or abs(value.adjusted()) <= MAX_RISK_DECIMAL_EXPONENT


def is_supported_decimal(value: object) -> bool:
    """Return whether value is an exact finite Decimal within the resource budget."""
    if type(value) is not Decimal or not value.is_finite():
        return False
    _sign, digits, exponent = value.as_tuple()
    if type(exponent) is not int or len(digits) > MAX_DECIMAL_COEFFICIENT_DIGITS:
        return False
    if abs(exponent) > MAX_DECIMAL_EXPONENT:
        return False
    return value.is_zero() or abs(value.adjusted()) <= MAX_DECIMAL_EXPONENT
