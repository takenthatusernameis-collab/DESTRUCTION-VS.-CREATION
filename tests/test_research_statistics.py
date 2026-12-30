import unittest
from decimal import Decimal

from paper_factory.research_statistics import (
    ResearchStatisticsError,
    adjust_p_values,
    summarize_oos_robustness,
)

D = Decimal


class MultipleTestingTests(unittest.TestCase):
    def test_bonferroni_uses_declared_family_size(self):
        result = adjust_p_values(
            {"a": D("0.01"), "b": D("0.04")},
            method="bonferroni", family_size=5,
        )
        rows = {row.hypothesis_id: row for row in result.results}
        self.assertEqual(rows["a"].adjusted_p_value, D("0.05"))
        self.assertEqual(rows["b"].adjusted_p_value, D("0.20"))
        self.assertEqual(result.unreported_count, 3)

    def test_holm_step_down_adjustment(self):
        result = adjust_p_values(
            {"a": D("0.01"), "b": D("0.02"), "c": D("0.20")},
            method="holm",
        )
        rows = {row.hypothesis_id: row for row in result.results}
        self.assertEqual(rows["a"].adjusted_p_value, D("0.03"))
        self.assertEqual(rows["b"].adjusted_p_value, D("0.04"))
        self.assertEqual(rows["c"].adjusted_p_value, D("0.20"))

    def test_benjamini_hochberg_monotonic_adjusted_values(self):
        result = adjust_p_values(
            {"a": D("0.01"), "b": D("0.04"), "c": D("0.20")},
            method="benjamini-hochberg",
        )
        rows = {row.hypothesis_id: row for row in result.results}
        self.assertEqual(rows["a"].adjusted_p_value, D("0.03"))
        self.assertEqual(rows["b"].adjusted_p_value, D("0.06"))
        self.assertEqual(rows["c"].adjusted_p_value, D("0.20"))

    def test_bh_accounts_for_unreported_trials(self):
        result = adjust_p_values(
            {"a": D("0.01"), "b": D("0.04")},
            method="benjamini-hochberg", family_size=5,
        )
        rows = {row.hypothesis_id: row for row in result.results}
        self.assertEqual(rows["a"].adjusted_p_value, D("0.05"))
        self.assertEqual(rows["b"].adjusted_p_value, D("0.10"))
        self.assertEqual(result.unreported_count, 3)

    def test_input_order_does_not_change_results(self):
        first = adjust_p_values(
            [("a", D("0.01")), ("b", D("0.04")), ("c", D("0.2"))],
            method="holm",
        )
        second = adjust_p_values(
            [("c", D("0.2")), ("a", D("0.01")), ("b", D("0.04"))],
            method="holm",
        )
        self.assertEqual(first.as_dict(), second.as_dict())

    def test_invalid_or_incomplete_family_fails_closed(self):
        with self.assertRaisesRegex(ResearchStatisticsError, "family_size"):
            adjust_p_values({"a": D("0.1"), "b": D("0.2")},
                            method="holm", family_size=1)
        with self.assertRaisesRegex(ResearchStatisticsError, "exact finite Decimal"):
            adjust_p_values({"a": 0.01}, method="holm")
        with self.assertRaisesRegex(ResearchStatisticsError, "unique"):
            adjust_p_values([("a", D("0.1")), ("a", D("0.2"))], method="holm")
        with self.assertRaisesRegex(ResearchStatisticsError, "within"):
            adjust_p_values({"a": D("1.1")}, method="holm")

    def test_high_precision_values_above_alpha_never_round_down_to_rejection(self):
        # With the default Decimal precision, multiplying this 29-digit p-value
        # by two rounds 0.100000...0002 down to exactly 0.1.
        p_value = D("0.050000000000000000000000000001")
        for method in ("bonferroni", "holm", "benjamini-hochberg"):
            with self.subTest(method=method):
                result = adjust_p_values(
                    {"candidate": p_value}, method=method, family_size=2,
                    alpha=D("0.1"),
                )
                row = result.results[0]
                self.assertGreater(row.adjusted_p_value, D("0.1"))
                self.assertFalse(row.reject_null)

    def test_exact_alpha_boundary_remains_rejected(self):
        for method in ("bonferroni", "holm", "benjamini-hochberg"):
            with self.subTest(method=method):
                result = adjust_p_values(
                    {"candidate": D("0.05")}, method=method, family_size=2,
                    alpha=D("0.1"),
                )
                row = result.results[0]
                self.assertEqual(row.adjusted_p_value, D("0.10"))
                self.assertTrue(row.reject_null)

    def test_unknown_method_rejected(self):
        with self.assertRaisesRegex(ResearchStatisticsError, "method must"):
            adjust_p_values({"a": D("0.1")}, method="sidak")


class OOSRobustnessTests(unittest.TestCase):
    def test_fold_consistency_and_leave_one_out_sensitivity(self):
        result = summarize_oos_robustness([D("0.10"), D("-0.05"), D("0.20")])
        self.assertEqual(result.fold_count, 3)
        self.assertEqual(result.positive_fold_count, 2)
        self.assertEqual(
            result.positive_fold_fraction,
            D("0.66666666666666666666666666666666666666666666666667"),
        )
        self.assertEqual(result.median_fold_return, D("0.10"))
        self.assertEqual(result.worst_fold_return, D("-0.05"))
        self.assertEqual(result.best_fold_return, D("0.20"))
        self.assertEqual(result.compounded_return, D("0.25400"))
        self.assertEqual(result.leave_one_fold_out_min_compounded_return, D("0.045"))
        self.assertEqual(result.leave_one_fold_out_max_compounded_return, D("0.32"))

    def test_high_precision_fold_returns_survive_oos_diagnostics(self):
        precise = D("0.12345678901234567890123456789")
        result = summarize_oos_robustness([precise, D("-0.1")])
        self.assertEqual(
            result.mean_fold_return,
            D("0.011728394506172839450617283945"),
        )
        self.assertEqual(
            result.median_fold_return,
            D("0.011728394506172839450617283945"),
        )
        self.assertEqual(
            result.compounded_return,
            D("0.011111110111111111011111111101"),
        )
        self.assertEqual(result.leave_one_fold_out_min_compounded_return, D("-0.1"))
        self.assertEqual(result.leave_one_fold_out_max_compounded_return, precise)

    def test_single_high_precision_fold_compounds_without_rounding(self):
        precise = D("0.12345678901234567890123456789")
        result = summarize_oos_robustness([precise])
        self.assertEqual(result.mean_fold_return, precise)
        self.assertEqual(result.compounded_return, precise)

    def test_single_fold_has_no_leave_one_out_diagnostic(self):
        result = summarize_oos_robustness([D("0.05")])
        self.assertIsNone(result.leave_one_fold_out_min_compounded_return)
        self.assertIsNone(result.leave_one_fold_out_max_compounded_return)

    def test_invalid_fold_returns_fail_closed(self):
        with self.assertRaisesRegex(ResearchStatisticsError, "at least one"):
            summarize_oos_robustness([])
        with self.assertRaisesRegex(ResearchStatisticsError, "exact finite Decimal"):
            summarize_oos_robustness([0.05])
        with self.assertRaisesRegex(ResearchStatisticsError, "below -100%"):
            summarize_oos_robustness([D("-1.01")])


if __name__ == "__main__":
    unittest.main()
