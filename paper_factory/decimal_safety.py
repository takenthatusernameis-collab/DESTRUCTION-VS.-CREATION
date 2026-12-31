"""Shared resource bounds for untrusted financial Decimal values.

Raw caller-controlled coefficients and exponents are bounded before use.
Operations combining accepted values run in an isolated fixed-precision context
so ambient process settings cannot silently erase increments or change results.
"""
from __future__ import annotations

from decimal import (Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext)
from functools import wraps

MAX_DECIMAL_COEFFICIENT_DIGITS = 128
MAX_DECIMAL_TEXT_LENGTH = 128
# Bound raw input exponents; additive risk-limit comparisons use exact
# rational arithmetic rather than ambient-context Decimal addition.
MAX_DECIMAL_EXPONENT = 1_000
MAX_RISK_DECIMAL_EXPONENT = 400
# The accepted input exponents span ±1,000. Four chained input magnitudes,
# their full exponent alignment, and bounded aggregation fit inside this
# deterministic working context.
MAX_DECIMAL_ARITHMETIC_PRECISION = (
    MAX_DECIMAL_EXPONENT * 4 + MAX_DECIMAL_COEFFICIENT_DIGITS * 4 + 32
)
_FINANCIAL_CONTEXT = Context(
    prec=MAX_DECIMAL_ARITHMETIC_PRECISION,
    rounding=ROUND_HALF_EVEN,
    Emin=-999_999,
    Emax=999_999,
    capitals=1,
    clamp=0,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)


def financial_precision(function):
    """Run one financial calculation under the shared deterministic context."""
    @wraps(function)
    def wrapped(*args, **kwargs):
        with localcontext(_FINANCIAL_CONTEXT):
            return function(*args, **kwargs)
    return wrapped


def is_risk_safe_decimal(value: object) -> bool:
    """Return whether a finite Decimal is safe for risk-gate arithmetic.

    The tighter ±400 adjusted-exponent envelope keeps risk inputs within the
    operational budget. Additive limit comparisons use exact rational arithmetic.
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
