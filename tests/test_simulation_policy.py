import copy
import tempfile
import unittest
from pathlib import Path

from paper_factory.simulation_policy import (
    SimulationPolicyError,
    load_simulation_policy,
    validate_simulation_policy,
)


POLICY_PATH = Path(__file__).parents[1] / "config" / "simulation-policy-v1.toml"


class SimulationPolicyTests(unittest.TestCase):
    def setUp(self):
        self.policy = load_simulation_policy(POLICY_PATH)

    def test_v1_policy_is_provisional_and_exposure_is_disabled(self):
        self.assertEqual(self.policy["meta"]["policy_id"], "paper-defaults-v1")
        self.assertEqual(self.policy["meta"]["status"], "provisional")
        self.assertIs(self.policy["activation"]["exposure_enabled"], False)
        self.assertEqual(self.policy["activation"]["activation_state"], "blocked")

    def test_designated_venue_and_unverified_target_currency_are_preserved(self):
        account = self.policy["account"]
        self.assertEqual(account["venue_id"], "Kolshe")
        self.assertEqual(account["venue_identity_status"], "unverified")
        self.assertEqual(account["currency"], "USDT")
        self.assertEqual(account["currency_status"], "provisional")
        self.assertEqual(account["product_scope"], ["linear-perpetual"])
        self.assertEqual(account["product_scope_status"], "provisional")

    def test_nominal_equity_and_exposure_caps_are_explicit(self):
        self.assertEqual(self.policy["account"]["initial_equity"], "10000.00")
        risk = self.policy["risk"]
        self.assertEqual(risk["max_gross_leverage"], "0.25")
        self.assertEqual(risk["max_gross_notional"], "2500.00")
        self.assertEqual(risk["max_position_notional"], "500.00")
        self.assertEqual(risk["max_positions"], 3)
        self.assertEqual(risk["max_daily_loss_fraction"], "0.01")
        self.assertEqual(risk["max_drawdown_fraction"], "0.05")

    def test_exposure_cannot_be_enabled_in_provisional_v1(self):
        raw = copy.deepcopy(self.policy)
        raw["activation"]["exposure_enabled"] = True
        with self.assertRaisesRegex(SimulationPolicyError, "must remain false"):
            validate_simulation_policy(raw)

    def test_risk_limits_cannot_be_relaxed_beyond_v1_ceilings(self):
        raw = copy.deepcopy(self.policy)
        raw["risk"]["max_gross_leverage"] = "1.0"
        with self.assertRaisesRegex(SimulationPolicyError, "max_gross_leverage"):
            validate_simulation_policy(raw)

    def test_execution_stress_assumptions_cannot_be_weakened(self):
        raw = copy.deepcopy(self.policy)
        raw["execution_stress"]["taker_fee_rate"] = "0.0001"
        with self.assertRaisesRegex(SimulationPolicyError, "taker_fee_rate"):
            validate_simulation_policy(raw)

    def test_unknown_policy_fields_are_rejected(self):
        raw = copy.deepcopy(self.policy)
        raw["account"]["venue_url"] = "https://example.invalid"
        with self.assertRaisesRegex(SimulationPolicyError, "unknown account field"):
            validate_simulation_policy(raw)

    def test_all_activation_gates_are_mandatory(self):
        raw = copy.deepcopy(self.policy)
        raw["activation"]["required_gates"].remove(
            "official_kolshe_identity_and_domain_verified"
        )
        with self.assertRaisesRegex(SimulationPolicyError, "required_gates"):
            validate_simulation_policy(raw)

    def test_malformed_policy_toml_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.toml"
            path.write_text("[account\n", encoding="utf-8")
            with self.assertRaisesRegex(SimulationPolicyError, "invalid policy TOML"):
                load_simulation_policy(path)


if __name__ == "__main__":
    unittest.main()
