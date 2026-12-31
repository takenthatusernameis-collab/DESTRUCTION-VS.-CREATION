"""Shared resource bounds for untrusted financial Decimal values.

The limits keep caller-controlled coefficients and exponents bounded before
financial arithmetic. Risk comparisons convert validated Decimals to exact
rational values rather than relying on the ambient Decimal context.
"""
from __future__ import annotations

from decimal import Context, Decimal, DivisionByZero, InvalidOperation, Overflow, ROUND_HALF_EVEN, localcontext
from functools import wraps

MAX_DECIMAL_COEFFICIENT_DIGITS = 128
MAX_DECIMAL_TEXT_LENGTH = 128
# Keep accepted ratios inside Decimal's default exponent range, including
# one carry digit from addition. ±1,000 allowed overflow in risk arithmetic.
MAX_DECIMAL_EXPONENT = 1_000
# Accepted values span ±1,000 exponents and 128 coefficient digits. This
# fixed working budget preserves sub-ULP debits across that full span while
# bounding arithmetic and aggregation independently of caller Decimal state.
MAX_DECIMAL_ARITHMETIC_PRECISION = 4_544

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
    \"\"\"Run financial arithmetic in a fixed context isolated from caller settings.\"\"\"
    @wraps(function)
    def wrapped(*args, **kwargs):
        with localcontext(_FINANCIAL_CONTEXT):
            return function(*args, **kwargs)
    return wrapped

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
