"""Deterministic fail-closed pre-trade risk checks for additive exposure.

This gate only evaluates proposed additions to gross exposure. It deliberately
does not net hedges or approve reductions; those need a separate, instrument-
aware order-intent model. Unknown/invalid inputs always block the proposal.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable

from .configuration import RiskPolicy


@dataclass(frozen=True, slots=True)
class RiskDecision:
    allowed: bool
    violations: tuple[str, ...]


def _valid_nonnegative(value: Decimal, name: str, violations: list[str]) -> bool:
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        violations.append(f"{name} must be a finite nonnegative Decimal")
        return False
    return True


def evaluate_additive_exposure(
    policy: RiskPolicy,
    *,
    account_equity: Decimal,
    current_gross_notional: Decimal,
    current_instrument_notional: Decimal,
    proposed_additional_notional: Decimal,
    current_open_positions: int,
    is_new_position: bool,
    daily_loss_fraction: Decimal,
    drawdown_fraction: Decimal,
) -> RiskDecision:
    """Return whether a proposed opening exposure respects the configured policy.

    The proposed notional is conservatively added to gross and instrument
    notional. No offset/hedge credit is granted. All monetary values must be
    expressed in the account's currency, after valid contract normalization.
    """
    violations: list[str] = []
    values = (
        (account_equity, "account_equity"),
        (current_gross_notional, "current_gross_notional"),
        (current_instrument_notional, "current_instrument_notional"),
        (proposed_additional_notional, "proposed_additional_notional"),
        (daily_loss_fraction, "daily_loss_fraction"),
        (drawdown_fraction, "drawdown_fraction"),
    )
    valid = True
    for value, name in values:
        valid = _valid_nonnegative(value, name, violations) and valid
    if isinstance(current_open_positions, bool) or not isinstance(current_open_positions, int) or current_open_positions < 0:
        violations.append("current_open_positions must be a nonnegative integer")
        valid = False
    if not isinstance(is_new_position, bool):
        violations.append("is_new_position must be boolean")
        valid = False
    if not valid:
        return RiskDecision(False, tuple(violations))

    if account_equity <= 0:
        violations.append("account equity must be positive")
    if proposed_additional_notional <= 0:
        violations.append("proposed additional notional must be positive")
    if daily_loss_fraction >= policy.max_daily_loss_fraction:
        violations.append("daily loss limit reached or exceeded")
    if drawdown_fraction >= policy.max_drawdown_fraction:
        violations.append("maximum drawdown limit reached or exceeded")
    if is_new_position and current_open_positions >= policy.max_positions:
        violations.append("maximum open positions reached")

    projected_instrument = current_instrument_notional + proposed_additional_notional
    projected_gross = current_gross_notional + proposed_additional_notional
    if projected_instrument > policy.max_position_notional:
        violations.append("proposed exposure exceeds maximum per-position notional")
    if projected_gross > policy.max_gross_notional:
        violations.append("proposed exposure exceeds maximum gross notional")
    if account_equity > 0:
        projected_leverage = projected_gross / account_equity
        if projected_leverage > policy.max_gross_leverage:
            violations.append("proposed exposure exceeds maximum gross leverage")

    return RiskDecision(not violations, tuple(violations))


def require_allowed(decision: RiskDecision) -> None:
    """Raise rather than proceed when a deterministic risk decision blocks."""
    if not decision.allowed:
        raise PermissionError("paper order blocked by risk policy: " + "; ".join(decision.violations))
