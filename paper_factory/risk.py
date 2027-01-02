"""Deterministic fail-closed pre-trade risk checks for additive exposure.

This gate only evaluates proposed additions to gross exposure. It deliberately
does not net hedges or approve reductions; those need a separate, instrument-
aware order-intent model. Unknown/invalid inputs always block the proposal.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from threading import Lock
import weakref
from .configuration import RiskPolicy, _RISK_POLICY_FIELDS, _risk_policy_snapshot
from .decimal_safety import is_supported_decimal


@dataclass(frozen=True, slots=True, init=False, weakref_slot=True)
class RiskDecision:
    """An evaluation-issued decision; callers cannot construct approvals directly."""

    allowed: bool
    violations: tuple[str, ...]


_ISSUED_DECISIONS: dict[
    int, tuple[weakref.ReferenceType[RiskDecision], bool, tuple[str, ...]]
] = {}
_ISSUED_DECISIONS_LOCK = Lock()


def _register_decision(decision: RiskDecision) -> None:
    """Track the exact evaluator-issued object without retaining it strongly."""
    identity = id(decision)

    def discard(reference: weakref.ReferenceType[RiskDecision]) -> None:
        with _ISSUED_DECISIONS_LOCK:
            current = _ISSUED_DECISIONS.get(identity)
            if current is not None and current[0] is reference:
                _ISSUED_DECISIONS.pop(identity, None)

    reference = weakref.ref(decision, discard)
    with _ISSUED_DECISIONS_LOCK:
        _ISSUED_DECISIONS[identity] = (reference, decision.allowed, decision.violations)


def _build_issued_decision_snapshot(registry, registry_lock):
    """Pin the evaluator-owned registry and lock across untrusted callbacks."""

    def snapshot(decision: RiskDecision) -> tuple[bool, tuple[str, ...]] | None:
        if (
            _ISSUED_DECISIONS is not registry
            or _ISSUED_DECISIONS_LOCK is not registry_lock
        ):
            return None
        with registry_lock:
            entry = registry.get(id(decision))
            if entry is None or entry[0]() is not decision:
                return None
            return entry[1], entry[2]

    return snapshot


_issued_decision_snapshot = _build_issued_decision_snapshot(
    _ISSUED_DECISIONS, _ISSUED_DECISIONS_LOCK
)


def _issue_decision(allowed: bool, violations: tuple[str, ...]) -> RiskDecision:
    """Create and register a decision that passed through the evaluator."""
    decision = object.__new__(RiskDecision)
    object.__setattr__(decision, "allowed", allowed)
    object.__setattr__(decision, "violations", violations)
    _register_decision(decision)
    return decision


def _valid_nonnegative(value: Decimal, name: str, violations: list[str]) -> bool:
    if not is_supported_decimal(value) or value < 0:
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
        return _issue_decision(False, ("risk policy must be an exact RiskPolicy instance",))
    policy_values = _risk_policy_snapshot(policy)
    if policy_values is None:
        return _issue_decision(False, ("risk policy has no trusted constructor snapshot",))
    current_values = tuple(
        RiskPolicy.__dict__[name].__get__(policy, RiskPolicy)
        for name in _RISK_POLICY_FIELDS
    )
    # Identity comparison is deliberate: Decimal and int policy fields are
    # immutable built-ins. Any post-construction replacement is rejected,
    # while all calculations below use the trusted constructor-time tuple.
    if any(current is not original
           for current, original in zip(current_values, policy_values)):
        return _issue_decision(False, ("risk policy was modified after construction",))
    (
        max_gross_leverage,
        max_gross_notional,
        max_position_notional,
        max_positions,
        max_daily_loss_fraction,
        max_drawdown_fraction,
    ) = policy_values
    if any(not is_supported_decimal(value) for value in (
        max_gross_leverage,
        max_gross_notional,
        max_position_notional,
        max_daily_loss_fraction,
        max_drawdown_fraction,
    )):
        return _issue_decision(
            False,
            ("risk policy contains unsupported or out-of-budget Decimal limits",),
        )
    if (max_gross_leverage <= 0 or max_gross_notional <= 0
            or max_position_notional <= 0
            or max_position_notional > max_gross_notional
            or type(max_positions) is not int or max_positions < 1
            or not (Decimal("0") < max_daily_loss_fraction <= Decimal("1"))
            or not (Decimal("0") < max_drawdown_fraction <= Decimal("1"))):
        return _issue_decision(False, ("risk policy is internally invalid",))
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
        return _issue_decision(False, tuple(violations))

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
    if daily_loss_fraction >= max_daily_loss_fraction:
        violations.append("daily loss limit reached or exceeded")
    if drawdown_fraction >= max_drawdown_fraction:
        violations.append("maximum drawdown limit reached or exceeded")
    if is_new_position and current_open_positions >= max_positions:
        violations.append("maximum open positions reached")

    # Decimal's ambient context rounds at 28 significant digits. A positive
    # increment smaller than one ULP can disappear and falsely approve an
    # exposure exactly at a hard limit. Convert bounded, validated Decimals to
    # exact rational values for all additive-limit comparisons instead.
    additional = Fraction(proposed_additional_notional)
    projected_instrument = Fraction(current_instrument_notional) + additional
    projected_gross = Fraction(current_gross_notional) + additional
    if projected_instrument > Fraction(max_position_notional):
        violations.append("proposed exposure exceeds maximum per-position notional")
    if projected_gross > Fraction(max_gross_notional):
        violations.append("proposed exposure exceeds maximum gross notional")
    if account_equity > 0 and projected_gross > (
        Fraction(account_equity) * Fraction(max_gross_leverage)
    ):
        violations.append("proposed exposure exceeds maximum gross leverage")

    return _issue_decision(not violations, tuple(violations))


def _build_require_allowed(decision_type, snapshot_helper):
    """Bind the risk approval boundary to its original decision type and registry."""

    def require_allowed(decision: RiskDecision) -> None:
        """Raise rather than proceed when a deterministic risk decision blocks.

        Revalidate the decision at this trust boundary: frozen dataclasses can be
        subclassed or deliberately mutated after construction, and callers must
        not be able to turn a malformed or contradictory result into approval.
        """
        if (
            RiskDecision is not decision_type
            or _issued_decision_snapshot is not snapshot_helper
        ):
            raise PermissionError(
                "risk evaluator trust bindings changed; proposal blocked"
            )
        if type(decision) is not decision_type:
            raise PermissionError("risk decision must be an exact RiskDecision instance")
        snapshot = snapshot_helper(decision)
        if snapshot is None:
            raise PermissionError("risk decision was not issued by the risk evaluator")
        # Read the mutable slots exactly once. A caller can use object.__setattr__
        # despite the frozen dataclass; re-reading the object after validation would
        # leave a check/use race in which a blocked decision becomes an approval.
        allowed = RiskDecision.__dict__["allowed"].__get__(decision, RiskDecision)
        violations = RiskDecision.__dict__["violations"].__get__(decision, RiskDecision)
        if (type(allowed) is not bool
                or type(violations) is not tuple
                or any(type(reason) is not str or not reason for reason in violations)):
            raise PermissionError("risk decision is malformed; proposal blocked")
        if allowed is not snapshot[0] or violations != snapshot[1]:
            raise PermissionError(
                "risk decision is inconsistent because it was modified after evaluation; proposal blocked"
            )
        if allowed:
            if violations:
                raise PermissionError("risk decision is inconsistent; proposal blocked")
            return
        if not violations:
            raise PermissionError("risk decision is inconsistent; proposal blocked")
        raise PermissionError("paper order blocked by risk policy: " + "; ".join(violations))

    return require_allowed


require_allowed = _build_require_allowed(RiskDecision, _issued_decision_snapshot)
