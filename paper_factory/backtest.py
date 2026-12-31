"""Deterministic historical simulation for long-only Polymarket outcome tokens.

This engine consumes caller-supplied, provenance-bearing observations. It does
not fetch data, infer historical order-book depth, submit orders, or create
paper-account events. Chart-price executions are explicitly exploratory.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from functools import wraps
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence

from .research import (
    MAX_RESEARCH_OBSERVATIONS, HistoricalObservation, ResearchValidationError,
    validate_manifest, validate_observations,
)
from .decimal_safety import (
    MAX_DECIMAL_COEFFICIENT_DIGITS, MAX_DECIMAL_EXPONENT, is_supported_decimal,
)


def _bounded_input_snapshot(values, name: str):
    """Snapshot an untrusted iterable with one-row overflow detection."""
    try:
        iterator = iter(values)
    except Exception:
        raise BacktestError(f"{name} must be iterable") from None
    rows = []
    while len(rows) <= MAX_RESEARCH_OBSERVATIONS:
        try:
            rows.append(next(iterator))
        except StopIteration:
            return tuple(rows)
        except Exception:
            raise BacktestError(f"{name} iteration failed") from None
    raise BacktestError(
        f"{name} exceeds supported input budget ({MAX_RESEARCH_OBSERVATIONS})"
    )


_ZERO = Decimal("0")
_ONE = Decimal("1")
# Derived values are bounded to ±4,000 adjusted exponent and at most four
# 128-digit input coefficients. Exact reconciliation may align values at both
# exponent extremes (8,000 places); up to 100,000² bounded fills add at most
# ten carry digits. Keep a fixed, finite margin without relying on ambient
# Decimal precision or silently rounding supported accounting values.
_FINANCIAL_PRECISION = (
    MAX_DECIMAL_COEFFICIENT_DIGITS * 4
    + MAX_DECIMAL_EXPONENT * 8
    + 16
    + 10
)


def _financial_precision(function):
    @wraps(function)
    def wrapped(*args, **kwargs):
        with localcontext() as context:
            context.prec = _FINANCIAL_PRECISION
            return function(*args, **kwargs)
    return wrapped


class BacktestError(ValueError):
    """Raised when a backtest cannot be evaluated without unsafe assumptions."""


class BacktestExecutionError(BacktestError):
    """Raised when the requested execution-evidence standard is unavailable."""


def _snapshot_strategy_targets(
    targets: Mapping[str, Decimal],
    visible_latest: Mapping[str, HistoricalObservation],
) -> tuple[tuple[str, Decimal], ...]:
    """Bound and detach untrusted strategy output before sorting or execution."""
    if not isinstance(targets, Mapping):
        raise BacktestError("strategy.decide must return a token_id to Decimal mapping")
    try:
        iterator = iter(targets)
    except Exception:
        raise BacktestError("strategy target mapping keys must be iterable") from None

    pairs: list[tuple[str, Decimal]] = []
    seen: set[str] = set()
    maximum = len(visible_latest)
    while len(pairs) <= maximum:
        try:
            token_id = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise BacktestError("strategy target mapping iteration failed") from None
        if len(pairs) == maximum:
            raise BacktestError("strategy target mapping exceeds visible token budget")
        if type(token_id) is not str:
            raise BacktestError("strategy target token IDs must be strings")
        if token_id not in visible_latest:
            raise BacktestError("strategy requested a token without point-in-time observations")
        if token_id in seen:
            raise BacktestError("strategy target mapping contains duplicate token IDs")
        seen.add(token_id)
        try:
            value = targets[token_id]
        except Exception:
            raise BacktestError("strategy target mapping lookup failed") from None
        pairs.append((token_id, value))
    return tuple(sorted(pairs, key=lambda item: item[0]))


def _aware(value: datetime, field_name: str) -> None:
    if type(value) is not datetime or value.tzinfo is None or value.utcoffset() is None:
        raise BacktestError(f"{field_name} must be a timezone-aware datetime")


def _decimal(value: object, field_name: str, *, minimum: Decimal | None = None,
             maximum: Decimal | None = None) -> Decimal:
    if not is_supported_decimal(value):
        raise BacktestError(
            f"{field_name} must be an exact finite Decimal within the precision/exponent budget"
        )
    if minimum is not None and value < minimum:
        raise BacktestError(f"{field_name} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise BacktestError(f"{field_name} must be at most {maximum}")
    return value


def _derived_decimal(value: object, field_name: str, *,
                     minimum: Decimal | None = None,
                     maximum: Decimal | None = None) -> Decimal:
    """Bound arithmetic outputs separately from raw caller-supplied Decimal inputs."""
    if type(value) is not Decimal or not value.is_finite():
        raise BacktestError(f"{field_name} must be a finite Decimal")
    _sign, digits, exponent = value.as_tuple()
    exponent_limit = MAX_DECIMAL_EXPONENT * 4
    if (type(exponent) is not int
            or len(digits) > _FINANCIAL_PRECISION
            or abs(exponent) > exponent_limit
            or (not value.is_zero() and abs(value.adjusted()) > exponent_limit)):
        raise BacktestError(f"{field_name} exceeds the derived Decimal budget")
    if minimum is not None and value < minimum:
        raise BacktestError(f"{field_name} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise BacktestError(f"{field_name} must be at most {maximum}")
    return value
