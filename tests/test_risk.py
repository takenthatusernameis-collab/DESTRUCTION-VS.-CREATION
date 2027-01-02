import inspect
import paper_factory.risk as risk_module
import sys
import unittest
from decimal import Decimal

from paper_factory.configuration import RiskPolicy
from paper_factory.risk import evaluate_additive_exposure, require_allowed


POLICY = RiskPolicy(
    max_gross_leverage=Decimal("2"),
    max_gross_notional=Decimal("20000"),
    max_position_notional=Decimal("10000"),
    max_positions=3,
    max_daily_loss_fraction=Decimal("0.05"),
    max_drawdown_fraction=Decimal("0.15"),
)


def evaluate(**overrides):
    args = {
        "account_equity": Decimal("10000"),
        "current_gross_notional": Decimal("4000"),
        "current_instrument_notional": Decimal("1000"),
        "proposed_additional_notional": Decimal("1000"),
        "current_open_positions": 1,
        "is_new_position": False,
        "daily_loss_fraction": Decimal("0.01"),
        "drawdown_fraction": Decimal("0.02"),
    }
    args.update(overrides)
    return evaluate_additive_exposure(POLICY, **args)


class RiskGateTests(unittest.TestCase):
    def test_valid_additive_exposure_allowed(self):
        self.assertTrue(evaluate().allowed)

    def test_leverage_limit_blocks(self):
        result = evaluate(proposed_additional_notional=Decimal("17000"))
        self.assertFalse(result.allowed)
        self.assertTrue(any("leverage" in reason for reason in result.violations))

    def test_gross_notional_limit_blocks(self):
        result = evaluate(current_gross_notional=Decimal("19500"))
        self.assertFalse(result.allowed)
        self.assertTrue(any("gross notional" in reason for reason in result.violations))

    def test_position_notional_limit_blocks(self):
        result = evaluate(current_instrument_notional=Decimal("9500"))
        self.assertFalse(result.allowed)
        self.assertTrue(any("per-position" in reason for reason in result.violations))

    def test_position_count_limit_blocks_new_position(self):
        result = evaluate(current_open_positions=3, is_new_position=True)
        self.assertFalse(result.allowed)
        self.assertTrue(any("positions" in reason for reason in result.violations))

    def test_existing_position_addition_does_not_increment_count(self):
        self.assertTrue(evaluate(current_open_positions=3, is_new_position=False).allowed)

    def test_daily_loss_limit_blocks_at_boundary(self):
        result = evaluate(daily_loss_fraction=Decimal("0.05"))
        self.assertFalse(result.allowed)
        self.assertTrue(any("daily loss" in reason for reason in result.violations))

    def test_drawdown_limit_blocks_at_boundary(self):
        result = evaluate(drawdown_fraction=Decimal("0.15"))
        self.assertFalse(result.allowed)

    def test_zero_equity_and_zero_order_block(self):
        self.assertFalse(evaluate(account_equity=Decimal("0")).allowed)
        self.assertFalse(evaluate(proposed_additional_notional=Decimal("0")).allowed)

    def test_inconsistent_current_exposure_fails_closed(self):
        result = evaluate(
            current_instrument_notional=Decimal("5000"),
            current_gross_notional=Decimal("4000"),
        )
        self.assertFalse(result.allowed)

    def test_position_identity_must_match_existing_notional(self):
        result = evaluate(current_instrument_notional=Decimal("0"), is_new_position=False)
        self.assertFalse(result.allowed)
        result = evaluate(current_instrument_notional=Decimal("1000"), is_new_position=True)
        self.assertFalse(result.allowed)

    def test_invalid_inputs_fail_closed(self):
        result = evaluate(account_equity=Decimal("NaN"))
        self.assertFalse(result.allowed)
        with self.assertRaises(PermissionError):
            require_allowed(result)

    def test_unknown_float_input_fails_closed(self):
        result = evaluate(proposed_additional_notional=1.0)
        self.assertFalse(result.allowed)

    def test_hostile_decimal_subclasses_are_rejected_at_risk_boundary(self):
        class HostileDecimal(Decimal):
            def is_finite(self):
                return True
            def __lt__(self, other):
                return False
            def __le__(self, other):
                return False
            def __gt__(self, other):
                return True
            def __ge__(self, other):
                return True

        hostile_policy = RiskPolicy(
            max_gross_leverage=Decimal("2"),
            max_gross_notional=HostileDecimal("0"),
            max_position_notional=Decimal("10000"),
            max_positions=3,
            max_daily_loss_fraction=Decimal("0.05"),
            max_drawdown_fraction=Decimal("0.15"),
        )
        kwargs = {
            "account_equity": Decimal("10000"),
            "current_gross_notional": Decimal("4000"),
            "current_instrument_notional": Decimal("1000"),
            "proposed_additional_notional": Decimal("1000"),
            "current_open_positions": 1,
            "is_new_position": False,
            "daily_loss_fraction": Decimal("0.01"),
            "drawdown_fraction": Decimal("0.02"),
        }
        self.assertFalse(evaluate_additive_exposure(hostile_policy, **kwargs).allowed)
        self.assertFalse(evaluate(account_equity=HostileDecimal("0")).allowed)
        self.assertFalse(evaluate(proposed_additional_notional=HostileDecimal("100000")).allowed)

    def test_hostile_risk_policy_subclasses_are_rejected_before_attribute_access(self):
        class HostileRiskPolicy(RiskPolicy):
            armed = False

            def __getattribute__(self, name):
                if type(self).armed:
                    raise AssertionError("hostile policy attribute access must never execute")
                return object.__getattribute__(self, name)

        hostile_policy = HostileRiskPolicy(
            max_gross_leverage=Decimal("2"),
            max_gross_notional=Decimal("20000"),
            max_position_notional=Decimal("10000"),
            max_positions=3,
            max_daily_loss_fraction=Decimal("0.05"),
            max_drawdown_fraction=Decimal("0.15"),
        )
        HostileRiskPolicy.armed = True
        result = evaluate_additive_exposure(
            hostile_policy,
            account_equity=Decimal("10000"),
            current_gross_notional=Decimal("4000"),
            current_instrument_notional=Decimal("1000"),
            proposed_additional_notional=Decimal("1000"),
            current_open_positions=1,
            is_new_position=False,
            daily_loss_fraction=Decimal("0.01"),
            drawdown_fraction=Decimal("0.02"),
        )
        HostileRiskPolicy.armed = False

        self.assertFalse(result.allowed)
        self.assertIn("exact RiskPolicy", result.violations[0])

    def test_hostile_integer_subclasses_are_rejected_at_risk_boundary(self):
        class HostileInt(int):
            def __lt__(self, other):
                raise AssertionError("hostile integer comparison must not execute")

            def __ge__(self, other):
                raise AssertionError("hostile integer comparison must not execute")

        hostile_policy = RiskPolicy(
            max_gross_leverage=Decimal("2"),
            max_gross_notional=Decimal("20000"),
            max_position_notional=Decimal("10000"),
            max_positions=HostileInt(0),
            max_daily_loss_fraction=Decimal("0.05"),
            max_drawdown_fraction=Decimal("0.15"),
        )
        policy_result = evaluate_additive_exposure(
            hostile_policy,
            account_equity=Decimal("10000"),
            current_gross_notional=Decimal("4000"),
            current_instrument_notional=Decimal("0"),
            proposed_additional_notional=Decimal("1000"),
            current_open_positions=0,
            is_new_position=True,
            daily_loss_fraction=Decimal("0.01"),
            drawdown_fraction=Decimal("0.02"),
        )
        self.assertFalse(policy_result.allowed)
        self.assertIn("internally invalid", policy_result.violations[0])

        positions_result = evaluate(current_open_positions=HostileInt(0))
        self.assertFalse(positions_result.allowed)
        self.assertIn("nonnegative integer", positions_result.violations[0])

    def test_require_allowed_preserves_valid_allow_and_block_decisions(self):
        require_allowed(evaluate())
        blocked = evaluate(daily_loss_fraction=Decimal("0.05"))
        with self.assertRaisesRegex(PermissionError, "daily loss limit reached"):
            require_allowed(blocked)

    def test_require_allowed_rejects_rebound_decision_snapshot_helper(self):
        blocked = evaluate(daily_loss_fraction=Decimal("0.05"))
        original_helper = risk_module._issued_decision_snapshot

        def forged_snapshot(_decision):
            return True, ()

        risk_module._issued_decision_snapshot = forged_snapshot
        try:
            with self.assertRaisesRegex(
                PermissionError, "risk evaluator trust bindings changed"
            ):
                require_allowed(blocked)
        finally:
            risk_module._issued_decision_snapshot = original_helper

    def test_require_allowed_rejects_replaced_decision_registry_and_lock(self):
        allowed = evaluate()
        original_registry = risk_module._ISSUED_DECISIONS
        original_lock = risk_module._ISSUED_DECISIONS_LOCK

        risk_module._ISSUED_DECISIONS = {}
        try:
            with self.assertRaisesRegex(
                PermissionError, "not issued by the risk evaluator"
            ):
                require_allowed(allowed)
        finally:
            risk_module._ISSUED_DECISIONS = original_registry

        risk_module._ISSUED_DECISIONS_LOCK = object()
        try:
            with self.assertRaisesRegex(
                PermissionError, "not issued by the risk evaluator"
            ):
                require_allowed(allowed)
        finally:
            risk_module._ISSUED_DECISIONS_LOCK = original_lock

    def test_require_allowed_rejects_hostile_decision_subclasses_before_attribute_access(self):
        class HostileDecision(type(evaluate())):
            armed = False

            def __getattribute__(self, name):
                if type(self).armed:
                    raise AssertionError("hostile decision attribute access must not execute")
                return object.__getattribute__(self, name)

        hostile = object.__new__(HostileDecision)
        object.__setattr__(hostile, "allowed", True)
        object.__setattr__(hostile, "violations", ())
        HostileDecision.armed = True
        with self.assertRaisesRegex(PermissionError, "exact RiskDecision"):
            require_allowed(hostile)
        HostileDecision.armed = False

    def test_require_allowed_uses_pinned_values_after_validation(self):
        blocked = evaluate(daily_loss_fraction=Decimal("0.05"))
        original_violations = blocked.violations
        function = require_allowed
        source_lines, first_line = inspect.getsourcelines(function)
        branch_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if allowed:" in line
        )
        reassigned = {"value": False}
        code = function.__code__

        def mutate_after_validation(frame, event, _arg):
            if frame.f_code is code and event == "line" and frame.f_lineno == branch_line:
                reassigned["value"] = True
                sys.settrace(None)
                object.__setattr__(blocked, "allowed", True)
                object.__setattr__(blocked, "violations", ())
                return None
            return mutate_after_validation

        sys.settrace(mutate_after_validation)
        try:
            with self.assertRaisesRegex(PermissionError, "daily loss limit reached"):
                require_allowed(blocked)
        finally:
            sys.settrace(None)
            object.__setattr__(blocked, "allowed", False)
            object.__setattr__(blocked, "violations", original_violations)

        self.assertTrue(reassigned["value"])

    def test_require_allowed_rejects_forged_and_mutated_decisions(self):
        from types import SimpleNamespace

        decision_type = type(evaluate())
        with self.assertRaisesRegex(TypeError, "takes no arguments"):
            decision_type(True, ())

        approved = evaluate()
        forged = decision_type()
        object.__setattr__(forged, "allowed", approved.allowed)
        object.__setattr__(forged, "violations", approved.violations)
        with self.assertRaisesRegex(PermissionError, "not issued by the risk evaluator"):
            require_allowed(forged)

        with self.assertRaisesRegex(PermissionError, "exact RiskDecision"):
            require_allowed(SimpleNamespace(allowed=True, violations=()))

        malformed = evaluate()
        object.__setattr__(malformed, "allowed", 1)
        with self.assertRaisesRegex(PermissionError, "malformed"):
            require_allowed(malformed)

        contradictory = evaluate()
        object.__setattr__(contradictory, "violations", ("daily loss limit reached",))
        with self.assertRaisesRegex(PermissionError, "inconsistent"):
            require_allowed(contradictory)

        contradictory_block = evaluate(daily_loss_fraction=Decimal("0.05"))
        object.__setattr__(contradictory_block, "violations", ())
        with self.assertRaisesRegex(PermissionError, "inconsistent"):
            require_allowed(contradictory_block)

        # A caller must not turn a genuine evaluator-issued block into a
        # structurally consistent approval by mutating both public fields.
        forged_approval = evaluate(daily_loss_fraction=Decimal("0.05"))
        self.assertFalse(forged_approval.allowed)
        object.__setattr__(forged_approval, "allowed", True)
        object.__setattr__(forged_approval, "violations", ())
        with self.assertRaisesRegex(PermissionError, "modified after evaluation"):
            require_allowed(forged_approval)

    def test_extreme_decimal_exponents_fail_closed_before_arithmetic(self):
        self.assertFalse(
            evaluate(proposed_additional_notional=Decimal("1e999999999")).allowed
        )
        self.assertFalse(evaluate(account_equity=Decimal("1e-1001")).allowed)
        self.assertFalse(
            evaluate(current_gross_notional=Decimal("1e1001")).allowed
        )

        unbounded_policy = RiskPolicy(
            max_gross_leverage=Decimal("2"),
            max_gross_notional=Decimal("1e1001"),
            max_position_notional=Decimal("10000"),
            max_positions=3,
            max_daily_loss_fraction=Decimal("0.05"),
            max_drawdown_fraction=Decimal("0.15"),
        )
        decision = evaluate_additive_exposure(
            unbounded_policy,
            account_equity=Decimal("10000"),
            current_gross_notional=Decimal("4000"),
            current_instrument_notional=Decimal("1000"),
            proposed_additional_notional=Decimal("1000"),
            current_open_positions=1,
            is_new_position=False,
            daily_loss_fraction=Decimal("0.01"),
            drawdown_fraction=Decimal("0.02"),
        )
        self.assertFalse(decision.allowed)
        self.assertIn("out-of-budget", decision.violations[0])

    def test_boundary_magnitude_inputs_do_not_overflow_risk_arithmetic(self):
        # Exact rational comparisons safely preserve the full shared ±1,000
        # exponent envelope without a second, narrower risk-only budget.
        result = evaluate(
            account_equity=Decimal("1e-1000"),
            current_gross_notional=Decimal("1e1000"),
            current_instrument_notional=Decimal("1e1000"),
            proposed_additional_notional=Decimal("1e1000"),
        )
        self.assertFalse(result.allowed)
        self.assertTrue(result.violations)
        self.assertFalse(evaluate(account_equity=Decimal("1e-1001")).allowed)
        self.assertFalse(evaluate(current_gross_notional=Decimal("1e1001")).allowed)

    def test_leverage_only_sub_ulp_breach_is_rejected_exactly(self):
        from decimal import localcontext

        policy = RiskPolicy(
            max_gross_leverage=Decimal("1"),
            max_gross_notional=Decimal("2"),
            max_position_notional=Decimal("2"),
            max_positions=3,
            max_daily_loss_fraction=Decimal("0.05"),
            max_drawdown_fraction=Decimal("0.15"),
        )
        with localcontext() as ambient:
            ambient.prec = 9
            decision = evaluate_additive_exposure(
                policy,
                account_equity=Decimal("1"),
                current_gross_notional=Decimal("1"),
                current_instrument_notional=Decimal("1"),
                proposed_additional_notional=Decimal("1e-28"),
                current_open_positions=1,
                is_new_position=False,
                daily_loss_fraction=Decimal("0.01"),
                drawdown_fraction=Decimal("0.02"),
            )
            self.assertEqual(ambient.prec, 9)

        self.assertFalse(decision.allowed)
        self.assertEqual(
            decision.violations,
            ("proposed exposure exceeds maximum gross leverage",),
        )

    def test_exact_additive_comparisons_reject_sub_ulp_limit_breaches(self):
        policy = RiskPolicy(
            max_gross_leverage=Decimal("1"),
            max_gross_notional=Decimal("1"),
            max_position_notional=Decimal("1"),
            max_positions=3,
            max_daily_loss_fraction=Decimal("0.05"),
            max_drawdown_fraction=Decimal("0.15"),
        )
        result = evaluate_additive_exposure(
            policy,
            account_equity=Decimal("1"),
            current_gross_notional=Decimal("1"),
            current_instrument_notional=Decimal("1"),
            proposed_additional_notional=Decimal("1e-28"),
            current_open_positions=1,
            is_new_position=False,
            daily_loss_fraction=Decimal("0.01"),
            drawdown_fraction=Decimal("0.02"),
        )

        self.assertFalse(result.allowed)
        self.assertIn(
            "proposed exposure exceeds maximum per-position notional",
            result.violations,
        )
        self.assertIn(
            "proposed exposure exceeds maximum gross notional",
            result.violations,
        )
        self.assertIn(
            "proposed exposure exceeds maximum gross leverage",
            result.violations,
        )

    def test_evaluator_uses_one_pinned_risk_policy_snapshot(self):
        policy = POLICY
        function = evaluate_additive_exposure
        source_lines, first_line = inspect.getsourcelines(function)
        validation_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if (max_gross_leverage <= 0" in line
        )
        original = (
            policy.max_gross_leverage,
            policy.max_gross_notional,
            policy.max_position_notional,
            policy.max_positions,
            policy.max_daily_loss_fraction,
            policy.max_drawdown_fraction,
        )
        mutated = {"value": False}
        code = function.__code__

        def mutate_after_snapshot(frame, event, _arg):
            if (frame.f_code is code and event == "line"
                    and frame.f_lineno == validation_line):
                mutated["value"] = True
                sys.settrace(None)
                object.__setattr__(policy, "max_gross_leverage", Decimal("1000"))
                object.__setattr__(policy, "max_gross_notional", Decimal("1000000"))
                object.__setattr__(policy, "max_position_notional", Decimal("1000000"))
                object.__setattr__(policy, "max_positions", 1000000)
                object.__setattr__(policy, "max_daily_loss_fraction", Decimal("1"))
                object.__setattr__(policy, "max_drawdown_fraction", Decimal("1"))
                return None
            return mutate_after_snapshot

        sys.settrace(mutate_after_snapshot)
        try:
            decision = evaluate_additive_exposure(
                policy,
                account_equity=Decimal("10000"),
                current_gross_notional=Decimal("19500"),
                current_instrument_notional=Decimal("9000"),
                proposed_additional_notional=Decimal("1000"),
                current_open_positions=1,
                is_new_position=False,
                daily_loss_fraction=Decimal("0.01"),
                drawdown_fraction=Decimal("0.02"),
            )
        finally:
            sys.settrace(None)
            for name, value in zip(
                (
                    "max_gross_leverage", "max_gross_notional",
                    "max_position_notional", "max_positions",
                    "max_daily_loss_fraction", "max_drawdown_fraction",
                ),
                original,
            ):
                object.__setattr__(policy, name, value)

        self.assertTrue(mutated["value"])
        self.assertFalse(decision.allowed)
        self.assertIn(
            "proposed exposure exceeds maximum gross notional",
            decision.violations,
        )

    def test_evaluator_rejects_policy_mutated_before_evaluation(self):
        policy = RiskPolicy(
            max_gross_leverage=Decimal("2"),
            max_gross_notional=Decimal("20000"),
            max_position_notional=Decimal("10000"),
            max_positions=3,
            max_daily_loss_fraction=Decimal("0.05"),
            max_drawdown_fraction=Decimal("0.15"),
        )
        object.__setattr__(policy, "max_gross_notional", Decimal("1000000"))
        try:
            decision = evaluate_additive_exposure(
                policy,
                account_equity=Decimal("10000"),
                current_gross_notional=Decimal("1000"),
                current_instrument_notional=Decimal("100"),
                proposed_additional_notional=Decimal("100"),
                current_open_positions=1,
                is_new_position=False,
                daily_loss_fraction=Decimal("0.01"),
                drawdown_fraction=Decimal("0.02"),
            )
        finally:
            object.__setattr__(policy, "max_gross_notional", Decimal("20000"))

        self.assertFalse(decision.allowed)
        self.assertIn("modified after construction", decision.violations[0])

    def test_invalid_policy_fails_closed(self):
        invalid = RiskPolicy(
            max_gross_leverage=Decimal("NaN"),
            max_gross_notional=Decimal("20000"),
            max_position_notional=Decimal("10000"),
            max_positions=3,
            max_daily_loss_fraction=Decimal("0.05"),
            max_drawdown_fraction=Decimal("0.15"),
        )
        decision = evaluate_additive_exposure(
            invalid,
            account_equity=Decimal("10000"),
            current_gross_notional=Decimal("1000"),
            current_instrument_notional=Decimal("100"),
            proposed_additional_notional=Decimal("100"),
            current_open_positions=1,
            is_new_position=False,
            daily_loss_fraction=Decimal("0"),
            drawdown_fraction=Decimal("0"),
        )
        self.assertFalse(decision.allowed)


if __name__ == "__main__":
    unittest.main()
