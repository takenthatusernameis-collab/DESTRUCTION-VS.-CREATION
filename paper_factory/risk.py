"""Deterministic fail-closed pre-trade risk checks for additive exposure.

This gate only evaluates proposed additions to gross exposure. It deliberately
does not net hedges or approve reductions; those need a separate, instrument-
aware order-intent model. Unknown/invalid inputs always block the proposal.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, localcontext
from .configuration import RiskPolicy
from .decimal_safety import MAX_RISK_ARITHMETIC_PRECISION, is_risk_safe_decimal


@dataclass(frozen=True, slots=True)
class RiskDecision:
    allowed: bool
    violations: tuple[str, ...]


def _valid_nonnegative(value: Decimal, name: str, violations: list[str]) -> bool:
    if not is_risk_safe_decimal(value) or value < 0:
        violations.append(
            f"{name} must be a supported finite nonnegative Decimal"
        )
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
    if type(policy) is not RiskPolicy:
        return RiskDecision(False, ("risk policy must be an exact RiskPolicy instance",))
    policy_values = (
        policy.max_gross_leverage,
        policy.max_gross_notional,
        policy.max_position_notional,
        policy.max_daily_loss_fraction,
        policy.max_drawdown_fraction,
    )
    if any(not is_risk_safe_decimal(value) for value in policy_values):
        return RiskDecision(
            False,
            ("risk policy contains unsupported or out-of-budget Decimal limits",),
        )
    if (policy.max_gross_leverage <= 0 or policy.max_gross_notional <= 0
            or policy.max_position_notional <= 0
            or policy.max_position_notional > policy.max_gross_notional
            or type(policy.max_positions) is not int or policy.max_positions < 1
            or not (Decimal("0") < policy.max_daily_loss_fraction <= Decimal("1"))
            or not (Decimal("0") < policy.max_drawdown_fraction <= Decimal("1"))):
        return RiskDecision(False, ("risk policy is internally invalid",))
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
    if type(current_open_positions) is not int or current_open_positions < 0:
        violations.append("current_open_positions must be a nonnegative integer")
        valid = False
    if not isinstance(is_new_position, bool):
        violations.append("is_new_position must be boolean")
        valid = False
    if not valid:
        return RiskDecision(False, tuple(violations))

    if current_instrument_notional > current_gross_notional:
        violations.append("current instrument notional cannot exceed account gross notional")
    if is_new_position and current_instrument_notional != 0:
        violations.append("new-position flag conflicts with existing instrument notional")
    if not is_new_position and current_instrument_notional == 0:
        violations.append("existing-position flag conflicts with zero instrument notional")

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

    # Preserve exact financial comparisons: the default Decimal precision
    # (28) can round a small proposed increment away or round leverage across
    # its limit. The bounded input envelope needs at most 801 aligned digits
    # for addition and 256 digits for the leverage cross-product.
    with localcontext() as context:
        context.prec = MAX_RISK_ARITHMETIC_PRECISION
        projected_instrument = current_instrument_notional + proposed_additional_notional
        projected_gross = current_gross_notional + proposed_additional_notional
        if projected_instrument > policy.max_position_notional:
            violations.append("proposed exposure exceeds maximum per-position notional")
        if projected_gross > policy.max_gross_notional:
            violations.append("proposed exposure exceeds maximum gross notional")
        if account_equity > 0:
            maximum_levered_notional = account_equity * policy.max_gross_leverage
            if projected_gross > maximum_levered_notional:
                violations.append("proposed exposure exceeds maximum gross leverage")

    return RiskDecision(not violations, tuple(violations))


def require_allowed(decision: RiskDecision) -> None:
    """Raise rather than proceed when a deterministic risk decision blocks.

    Revalidate the decision at this trust boundary: frozen dataclasses can be
    subclassed or deliberately mutated after construction, and callers must
    not be able to turn a malformed or contradictory result into approval.
    """
    if type(decision) is not RiskDecision:
        raise PermissionError("risk decision must be an exact RiskDecision instance")
    if (type(decision.allowed) is not bool
            or type(decision.violations) is not tuple
            or any(type(reason) is not str or not reason for reason in decision.violations)):
        raise PermissionError("risk decision is malformed; proposal blocked")
    if decision.allowed:
        if decision.violations:
            raise PermissionError("risk decision is inconsistent; proposal blocked")
        return
    if not decision.violations:
        raise PermissionError("risk decision is inconsistent; proposal blocked")
    raise PermissionError("paper order blocked by risk policy: " + "; ".join(decision.violations))
