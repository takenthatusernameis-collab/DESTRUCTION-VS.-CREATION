import sys
import unittest
from collections.abc import Mapping
from itertools import count
from unittest.mock import patch
from decimal import Decimal, localcontext, ROUND_DOWN

from paper_factory import research_statistics as statistics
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

    def test_by_controls_fdr_under_arbitrary_dependence(self):
        result = adjust_p_values(
            {"a": D("0.01"), "b": D("0.04"), "c": D("0.20")},
            method="benjamini-yekutieli", alpha=D("0.05"),
        )
        rows = {row.hypothesis_id: row for row in result.results}
        # H_3 = 1 + 1/2 + 1/3 = 11/6. Unlike BH's 0.03,
        # the BY-adjusted first p-value is 0.055 and is not rejected.
        self.assertEqual(rows["a"].adjusted_p_value, D("0.055"))
        self.assertEqual(rows["b"].adjusted_p_value, D("0.11"))
        self.assertGreater(rows["c"].adjusted_p_value, D("0.3666"))
        self.assertFalse(rows["a"].reject_null)
        self.assertIn("arbitrary dependence", result.as_dict()["interpretation"])

    def test_by_accounts_for_unreported_trials_and_bounds_harmonic_work(self):
        result = adjust_p_values(
            {"a": D("0.01"), "b": D("0.04")},
            method="benjamini-yekutieli", family_size=5,
        )
        rows = {row.hypothesis_id: row for row in result.results}
        self.assertEqual(rows["a"].adjusted_p_value, D("0.11416666666666666666666666666666666666666666666667"))
        self.assertEqual(rows["b"].adjusted_p_value, D("0.22833333333333333333333333333333333333333333333334"))
        self.assertEqual(result.unreported_count, 3)

        with patch("paper_factory.research_statistics.MAX_BENJAMINI_YEKUTIELI_FAMILY_SIZE", 3):
            with self.assertRaisesRegex(ResearchStatisticsError, "harmonic-factor budget"):
                adjust_p_values(
                    {"a": D("0.01")}, method="benjamini-yekutieli", family_size=4
                )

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
        for method in ("bonferroni", "holm", "benjamini-hochberg", "benjamini-yekutieli"):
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

    def test_by_accounts_for_dependence_when_family_has_unreported_member(self):
        result = adjust_p_values(
            {"candidate": D("0.05")}, method="benjamini-yekutieli",
            family_size=2, alpha=D("0.1"),
        )
        row = result.results[0]
        # H_2 = 3/2, so BY is 0.05 * 2 * 3/2 = 0.15,
        # unlike BH/Bonferroni at 0.10 for this one reported hypothesis.
        self.assertEqual(row.adjusted_p_value, D("0.15"))
        self.assertFalse(row.reject_null)
        self.assertEqual(result.unreported_count, 1)

    def test_by_exact_alpha_boundary_remains_rejected(self):
        result = adjust_p_values(
            {"candidate": D("0.05")}, method="benjamini-yekutieli",
            family_size=1, alpha=D("0.05"),
        )
        row = result.results[0]
        self.assertEqual(row.adjusted_p_value, D("0.05"))
        self.assertTrue(row.reject_null)

    def test_unknown_or_unhashable_method_rejected(self):
        for method in ("sidak", [], {}):
            with self.subTest(method=method):
                with self.assertRaisesRegex(ResearchStatisticsError, "method must"):
                    adjust_p_values({"a": D("0.1")}, method=method)

    def test_subclassed_method_is_rejected_before_hashing(self):
        class UnhashableMethod(str):
            __hash__ = None

        with self.assertRaisesRegex(ResearchStatisticsError, "method must"):
            adjust_p_values({"a": D("0.1")}, method=UnhashableMethod("holm"))

    def test_subclassed_hypothesis_id_is_rejected_before_hashing(self):
        class HostileId(str):
            def __hash__(self):
                raise AssertionError("subclassed ID reached duplicate tracking")

        with self.assertRaisesRegex(ResearchStatisticsError, "hypothesis IDs"):
            adjust_p_values([(HostileId("candidate"), D("0.1"))], method="holm")

    def test_decimal_subclass_is_rejected_at_exact_value_boundary(self):
        class DecimalSubclass(Decimal):
            pass

        with self.assertRaisesRegex(ResearchStatisticsError, "exact finite Decimal"):
            adjust_p_values({"a": DecimalSubclass("0.1")}, method="holm")

    def test_integer_subclass_is_rejected_for_family_size(self):
        class IntegerSubclass(int):
            pass

        with self.assertRaisesRegex(ResearchStatisticsError, "family_size"):
            adjust_p_values(
                {"a": D("0.1")}, method="holm", family_size=IntegerSubclass(2)
            )

    def test_family_size_limit_survives_disabled_integer_conversion_guard(self):
        # Build a value beyond the explicit 4,300-digit resource budget without
        # converting it to text, then disable Python's process-wide guard to prove
        # this module rejects it before string or Fraction expansion.
        family_size = 0
        for _ in range(5_000):
            family_size = family_size * 10 + 9

        previous_limit = sys.get_int_max_str_digits()
        sys.set_int_max_str_digits(0)
        try:
            with patch(
                "paper_factory.research_statistics.Fraction",
                side_effect=AssertionError("oversized family_size reached exact arithmetic"),
            ):
                with self.assertRaisesRegex(
                    ResearchStatisticsError,
                    "family_size exceeds supported exact-arithmetic scale",
                ) as caught:
                    adjust_p_values(
                        {"candidate": D("0.1")}, method="holm", family_size=family_size
                    )
        finally:
            sys.set_int_max_str_digits(previous_limit)

        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_family_size_digit_count_ignores_lower_interpreter_conversion_limit(self):
        # A valid 700-digit family size remains supported even when unrelated
        # code lowers Python's process-wide integer-to-string limit to 640.
        family_size = 10 ** 700 - 1
        previous_limit = sys.get_int_max_str_digits()
        sys.set_int_max_str_digits(640)
        try:
            result = adjust_p_values(
                {"candidate": D("0.1")}, method="holm", family_size=family_size
            )
        finally:
            sys.set_int_max_str_digits(previous_limit)

        self.assertEqual(result.results[0].adjusted_p_value, D("1"))
        self.assertEqual(result.unreported_count, family_size - 1)

    def test_adjustment_pins_observation_budget_before_iterator_callbacks(self):
        consumed = []

        def widening():
            for index in count():
                if index == 0:
                    statistics.MAX_STATISTICAL_OBSERVATIONS = 100
                consumed.append(index)
                yield (f"h{index}", D("0.1"))

        with patch.object(statistics, "MAX_STATISTICAL_OBSERVATIONS", 3):
            with self.assertRaisesRegex(ResearchStatisticsError, "observation budget"):
                adjust_p_values(widening(), method="holm")
        self.assertEqual(consumed, [0, 1, 2, 3])

    def test_adjustment_pins_decimal_scale_before_iterator_callbacks(self):
        def widening():
            statistics.MAX_EXACT_DECIMAL_SCALE = 100
            yield ("candidate", D("1E-6"))

        with patch.object(statistics, "MAX_EXACT_DECIMAL_SCALE", 5):
            with self.assertRaisesRegex(
                ResearchStatisticsError, "supported exact-decimal scale"
            ):
                adjust_p_values(widening(), method="holm")

    def test_adjustment_pins_domain_error_before_iterator_callbacks(self):
        original_error = statistics.ResearchStatisticsError
        consumed = []

        def widening():
            statistics.ResearchStatisticsError = RuntimeError
            for index in count():
                consumed.append(index)
                yield (f"h{index}", D("0.1"))

        try:
            with patch.object(statistics, "MAX_STATISTICAL_OBSERVATIONS", 3):
                with self.assertRaisesRegex(
                    original_error, "observation budget"
                ):
                    adjust_p_values(widening(), method="holm")
        finally:
            statistics.ResearchStatisticsError = original_error
        self.assertEqual(consumed, [0, 1, 2, 3])

    def test_mapping_items_override_cannot_bypass_observation_budget(self):
        consumed = []

        class HostileItemsMapping(Mapping):
            def __iter__(self):
                for index in count():
                    consumed.append(index)
                    yield f"h{index}"

            def __getitem__(self, key):
                return D("0.1")

            def __len__(self):
                return 0

            def items(self):
                raise AssertionError("overridable items() must not be called")

        with patch("paper_factory.research_statistics.MAX_STATISTICAL_OBSERVATIONS", 3):
            with self.assertRaisesRegex(ResearchStatisticsError, "observation budget"):
                adjust_p_values(HostileItemsMapping(), method="holm")
        self.assertEqual(consumed, [0, 1, 2, 3])

    def test_mapping_key_iterator_failures_do_not_retain_private_exception_context(self):
        class BrokenKeysMapping(Mapping):
            def __iter__(self):
                raise RuntimeError("private mapping iterator detail")

            def __getitem__(self, key):
                return D("0.1")

            def __len__(self):
                return 1

        with self.assertRaisesRegex(
            ResearchStatisticsError, "p-value mapping keys must be iterable"
        ) as caught:
            adjust_p_values(BrokenKeysMapping(), method="holm")
        self.assertNotIn("private mapping iterator detail", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_mapping_lookup_failures_do_not_retain_private_exception_context(self):
        class BrokenLookupMapping(Mapping):
            def __iter__(self):
                yield "candidate"

            def __getitem__(self, key):
                raise RuntimeError("private mapping lookup detail")

            def __len__(self):
                return 1

        with self.assertRaisesRegex(
            ResearchStatisticsError, "p-value mapping lookup failed"
        ) as caught:
            adjust_p_values(BrokenLookupMapping(), method="holm")
        self.assertNotIn("private mapping lookup detail", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_hypothesis_iterator_failures_are_normalized(self):
        def broken():
            yield ("candidate", D("0.1"))
            raise RuntimeError("private iterator detail")

        with self.assertRaisesRegex(ResearchStatisticsError, "p-value input iteration failed") as caught:
            adjust_p_values(broken(), method="holm")
        self.assertNotIn("private iterator detail", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_hypothesis_iterator_construction_failures_are_normalized(self):
        class BrokenIterable:
            def __iter__(self):
                raise RuntimeError("private iterator-construction detail")

        with self.assertRaisesRegex(ResearchStatisticsError, "p-value input must be iterable") as caught:
            adjust_p_values(BrokenIterable(), method="holm")
        self.assertNotIn("private iterator-construction detail", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_nested_pair_iterator_construction_failures_are_normalized(self):
        class BrokenPair:
            def __iter__(self):
                raise RuntimeError("private pair-construction detail")

        with self.assertRaisesRegex(ResearchStatisticsError, "ID/value pair") as caught:
            adjust_p_values([BrokenPair()], method="holm")
        self.assertNotIn("private pair-construction detail", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_nested_hypothesis_pair_iterator_failures_are_normalized(self):
        def broken_pair():
            yield "candidate"
            yield D("0.1")
            raise RuntimeError("private pair detail")

        with self.assertRaisesRegex(ResearchStatisticsError, "ID/value pair") as caught:
            adjust_p_values([broken_pair()], method="holm")
        self.assertNotIn("private pair detail", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_unbounded_hypothesis_iterable_is_stopped_at_observation_budget(self):
        consumed = []
        def endless():
            for index in count():
                consumed.append(index)
                yield (f"h{index}", D("0.1"))

        with patch("paper_factory.research_statistics.MAX_STATISTICAL_OBSERVATIONS", 3):
            with self.assertRaisesRegex(ResearchStatisticsError, "observation budget"):
                adjust_p_values(endless(), method="holm")
        self.assertEqual(len(consumed), 4)

    def test_unbounded_nested_pair_iterable_is_stopped_after_third_item(self):
        consumed = []

        def endless_pair():
            yield "candidate"
            yield D("0.1")
            for index in count():
                consumed.append(index)
                yield D("0.1")

        with self.assertRaisesRegex(ResearchStatisticsError, "ID/value pair"):
            adjust_p_values([endless_pair()], method="holm")
        self.assertEqual(consumed, [0])

    def test_aggregate_decimal_budget_is_checked_before_fraction_expansion(self):
        with patch("paper_factory.research_statistics.MAX_TOTAL_EXACT_DECIMAL_DIGITS", 5):
            with self.assertRaisesRegex(ResearchStatisticsError, "aggregate decimal budget"):
                adjust_p_values(
                    [("a", D("0.0001")), ("b", D("0.01"))], method="holm"
                )

    def test_hypothesis_id_character_budget_is_checked_before_retention(self):
        with patch("paper_factory.research_statistics.MAX_TOTAL_HYPOTHESIS_ID_CHARS", 5):
            with self.assertRaisesRegex(ResearchStatisticsError, "hypothesis ID character budget"):
                adjust_p_values([("x" * 6, D("0.1"))], method="holm")

    def test_individual_hypothesis_id_budget_is_enforced(self):
        with patch("paper_factory.research_statistics.MAX_HYPOTHESIS_ID_LENGTH", 5):
            with self.assertRaisesRegex(ResearchStatisticsError, "hypothesis ID exceeds supported length budget"):
                adjust_p_values([("x" * 6, D("0.1"))], method="holm")

    def test_hypothesis_id_character_budget_is_aggregate(self):
        consumed = []
        def identifiers():
            for value in ("ab", "cd", "ef", "gh"):
                consumed.append(value)
                yield (value, D("0.1"))

        with patch("paper_factory.research_statistics.MAX_TOTAL_HYPOTHESIS_ID_CHARS", 5):
            with self.assertRaisesRegex(ResearchStatisticsError, "hypothesis ID character budget"):
                adjust_p_values(identifiers(), method="holm")
        self.assertEqual(consumed, ["ab", "cd", "ef"])

    def test_extreme_decimal_scale_is_rejected_before_fraction_expansion(self):
        with self.assertRaisesRegex(ResearchStatisticsError, "supported exact-decimal scale"):
            adjust_p_values({"a": D("1E-100001")}, method="holm")
        with self.assertRaisesRegex(ResearchStatisticsError, "supported exact-decimal scale"):
            adjust_p_values(
                {"a": D("0.1")}, method="holm", alpha=D("1E-100001")
            )


    def test_malformed_hypothesis_pairs_fail_with_domain_error(self):
        malformed_pairs = (
            (),
            ("candidate",),
            7,
            ("candidate", D("0.1"), "unexpected"),
        )
        for pair in malformed_pairs:
            with self.subTest(pair=pair):
                with self.assertRaisesRegex(ResearchStatisticsError, "ID/value pair"):
                    adjust_p_values([pair], method="holm")


    def test_serialization_enforces_aggregate_hypothesis_id_budget_before_recorrection(self):
        result = adjust_p_values(
            {"a": D("0.01"), "b": D("0.04")}, method="holm"
        )

        with patch(
            "paper_factory.research_statistics.MAX_TOTAL_HYPOTHESIS_ID_CHARS", 1
        ):
            with patch(
                "paper_factory.research_statistics.adjust_p_values",
                side_effect=AssertionError("correction must not run"),
            ) as recalculate:
                with self.assertRaisesRegex(
                    ResearchStatisticsError, "hypothesis ID character budget"
                ):
                    result.as_dict()
                recalculate.assert_not_called()


    def test_serialization_pins_validation_against_runtime_class_reassignment(self):
        from paper_factory.research_statistics import MultipleTestingResult

        result = adjust_p_values({"a": D("0.01")}, method="holm")
        calls = []

        class HostileResult:
            __slots__ = (
                "method", "family_size", "alpha", "tested_count",
                "unreported_count", "results",
            )

            def _validated_copy(self):
                calls.append("hostile validation")
                raise AssertionError("hostile validation must not execute")

        original_class = type(result)
        object.__setattr__(result, "__class__", HostileResult)
        try:
            with self.assertRaisesRegex(
                ResearchStatisticsError, "exact MultipleTestingResult"
            ):
                MultipleTestingResult.as_dict(result)
        finally:
            object.__setattr__(result, "__class__", original_class)

        self.assertEqual(calls, [])

    def test_serialization_pins_fields_after_runtime_class_reassignment(self):
        from paper_factory import research_statistics as statistics
        from paper_factory.research_statistics import AdjustedPValue, MultipleTestingResult

        result = adjust_p_values({"a": D("0.01")}, method="holm")
        row = result.results[0]
        hostile_reads = []

        class HostileResult:
            __slots__ = (
                "method", "family_size", "alpha", "tested_count",
                "unreported_count", "results",
            )

            def __getattribute__(self, name):
                hostile_reads.append(("result", name))
                raise AssertionError("hostile result attribute dispatch must not execute")

        class HostileRow:
            __slots__ = (
                "hypothesis_id", "raw_p_value", "adjusted_p_value", "reject_null",
            )

            def __getattribute__(self, name):
                hostile_reads.append(("row", name))
                raise AssertionError("hostile row attribute dispatch must not execute")

        original_decimal = statistics._decimal

        def reassign_during_validation(value, name, **kwargs):
            # Result fields have already been snapshotted before alpha validation.
            if name == "multiple-testing result alpha":
                object.__setattr__(result, "__class__", HostileResult)
            # Row fields have already been snapshotted before raw-p validation.
            if name == "multiple-testing result raw p-value":
                object.__setattr__(row, "__class__", HostileRow)
            return original_decimal(value, name, **kwargs)

        try:
            with patch(
                "paper_factory.research_statistics._decimal",
                side_effect=reassign_during_validation,
            ):
                serialized = MultipleTestingResult.as_dict(result)
            self.assertEqual(serialized["tested_count"], 1)
            self.assertEqual(serialized["results"][0]["hypothesis_id"], "a")
            self.assertEqual(hostile_reads, [])
        finally:
            object.__setattr__(result, "__class__", MultipleTestingResult)
            object.__setattr__(row, "__class__", AdjustedPValue)


    def test_serialization_recomputes_multiple_testing_adjustments(self):
        result = adjust_p_values(
            {"a": D("0.01"), "b": D("0.04")},
            method="holm", family_size=5,
        )
        self.assertEqual(result.as_dict()["unreported_count"], 3)

        row_b = next(row for row in result.results if row.hypothesis_id == "b")
        object.__setattr__(row_b, "adjusted_p_value", D("0.01"))
        with self.assertRaisesRegex(
            ResearchStatisticsError, "does not match its declared correction"
        ):
            result.as_dict()

        result = adjust_p_values(
            {"a": D("0.01"), "b": D("0.04")},
            method="holm", family_size=5,
        )
        row_b = next(row for row in result.results if row.hypothesis_id == "b")
        object.__setattr__(row_b, "reject_null", True)
        with self.assertRaisesRegex(
            ResearchStatisticsError, "does not match its declared correction"
        ):
            result.as_dict()

    def test_serialization_rejects_mutated_multiple_testing_family_metadata(self):
        corruptions = (
            ("method", "bonferroni"),
            ("family_size", 4),
            ("alpha", D("0.2")),
            ("tested_count", 1),
            ("unreported_count", 0),
        )
        for field, value in corruptions:
            with self.subTest(field=field):
                result = adjust_p_values(
                    {"a": D("0.01"), "b": D("0.04")},
                    method="holm", family_size=5,
                )
                object.__setattr__(result, field, value)
                with self.assertRaises(ResearchStatisticsError):
                    result.as_dict()

    def test_serialization_preflights_hostile_result_rows_and_containers(self):
        class HostileString(str):
            def __hash__(self):
                raise AssertionError("hostile hypothesis ID hashing must not execute")

            def isspace(self):
                raise AssertionError("hostile hypothesis ID methods must not execute")

        result = adjust_p_values({"a": D("0.01")}, method="holm")
        object.__setattr__(result.results[0], "hypothesis_id", HostileString("a"))
        with self.assertRaisesRegex(
            ResearchStatisticsError, "hypothesis IDs are invalid"
        ):
            result.as_dict()

        result = adjust_p_values({"a": D("0.01")}, method="holm")
        object.__setattr__(result, "results", list(result.results))
        with self.assertRaisesRegex(
            ResearchStatisticsError, "counts or result container"
        ):
            result.as_dict()



class OOSRobustnessTests(unittest.TestCase):
    def test_fold_consistency_and_leave_one_out_sensitivity(self):
        result = summarize_oos_robustness([D("0.10"), D("-0.05"), D("0.20")])
        self.assertEqual(result.fold_count, 3)
        self.assertEqual(result.positive_fold_count, 2)
        # Repeating divisions retain the established 50-significant-digit
        # HALF_EVEN contract; terminating divisions may use expanded precision.
        self.assertEqual(
            result.positive_fold_fraction,
            D("0." + "6" * 49 + "7"),
        )
        self.assertEqual(result.median_fold_return, D("0.10"))
        self.assertEqual(result.worst_fold_return, D("-0.05"))
        self.assertEqual(result.best_fold_return, D("0.20"))
        self.assertEqual(result.compounded_return, D("0.25400"))
        self.assertEqual(result.leave_one_fold_out_min_compounded_return, D("0.045"))
        self.assertEqual(result.leave_one_fold_out_max_compounded_return, D("0.32"))

    def test_all_diagnostics_are_independent_of_process_decimal_context(self):
        returns = [
            D("0.12345678901234567890123456789"),
            D("-0.00000000000000000000000000001"),
        ]
        expected = summarize_oos_robustness(returns)
        with localcontext() as context:
            context.prec = 3
            context.rounding = ROUND_DOWN
            actual = summarize_oos_robustness(returns)

        self.assertEqual(actual, expected)
        self.assertEqual(
            actual.mean_fold_return,
            D("0.06172839450617283945061728394"),
        )
        self.assertEqual(
            actual.median_fold_return,
            D("0.06172839450617283945061728394"),
        )
        self.assertEqual(actual.positive_fold_fraction, D("0.5"))
        self.assertEqual(
            actual.compounded_return,
            D("0.1234567890123456789012345678787654321098765432109876543211"),
        )

    def test_extreme_fold_exponent_spread_preserves_small_terms(self):
        returns = [D("1E+100"), D("1E-100")]
        with localcontext() as context:
            context.prec = 300
            expected_mean = sum(returns, D(0)) / D(2)
            expected_compounded = (D(1) + returns[0]) * (D(1) + returns[1]) - D(1)

        with localcontext() as context:
            context.prec = 3
            context.rounding = ROUND_DOWN
            actual = summarize_oos_robustness(returns)

        self.assertEqual(actual.mean_fold_return, expected_mean)
        self.assertEqual(actual.compounded_return, expected_compounded)
        self.assertEqual(actual.leave_one_fold_out_min_compounded_return, D("1E-100"))
        self.assertEqual(actual.leave_one_fold_out_max_compounded_return, D("1E+100"))

    def test_many_carrying_return_factors_preserve_exact_compounding(self):
        fold_count = 900
        fold_return = D("9.999999999")
        factor = D("10.999999999")
        with localcontext() as context:
            context.prec = 12000
            expected_compounded = factor ** fold_count - D(1)
            expected_leave_one_out = factor ** (fold_count - 1) - D(1)

        with localcontext() as context:
            context.prec = 3
            context.rounding = ROUND_DOWN
            result = summarize_oos_robustness([fold_return] * fold_count)

        self.assertEqual(result.mean_fold_return, fold_return)
        self.assertEqual(result.compounded_return, expected_compounded)
        self.assertEqual(result.leave_one_fold_out_min_compounded_return, expected_leave_one_out)
        self.assertEqual(result.leave_one_fold_out_max_compounded_return, expected_leave_one_out)

    def test_oos_serialization_pins_validation_against_runtime_class_reassignment(self):
        from paper_factory.research_statistics import OOSRobustnessSummary

        result = summarize_oos_robustness([D("0.1"), D("-0.05")])
        calls = []

        class HostileSummary:
            __slots__ = (
                "fold_count", "positive_fold_count", "positive_fold_fraction",
                "mean_fold_return", "median_fold_return", "worst_fold_return",
                "best_fold_return", "compounded_return",
                "leave_one_fold_out_min_compounded_return",
                "leave_one_fold_out_max_compounded_return", "_fold_returns",
            )

            def _validated_copy(self):
                calls.append("hostile validation")
                raise AssertionError("hostile validation must not execute")

        original_class = type(result)
        object.__setattr__(result, "__class__", HostileSummary)
        try:
            with self.assertRaisesRegex(
                ResearchStatisticsError, "exact OOSRobustnessSummary"
            ):
                OOSRobustnessSummary.as_dict(result)
        finally:
            object.__setattr__(result, "__class__", original_class)

        self.assertEqual(calls, [])

    def test_oos_serialization_pins_fields_after_runtime_class_reassignment(self):
        from paper_factory import research_statistics as statistics
        from paper_factory.research_statistics import OOSRobustnessSummary

        result = summarize_oos_robustness([D("0.1"), D("-0.05")])
        hostile_reads = []

        class HostileSummary:
            __slots__ = (
                "fold_count", "positive_fold_count", "positive_fold_fraction",
                "mean_fold_return", "median_fold_return", "worst_fold_return",
                "best_fold_return", "compounded_return",
                "leave_one_fold_out_min_compounded_return",
                "leave_one_fold_out_max_compounded_return", "_fold_returns",
            )

            def __getattribute__(self, name):
                hostile_reads.append(name)
                raise AssertionError("hostile summary attribute dispatch must not execute")

        original_decimal = statistics._decimal
        reassigned = False

        def reassign_during_validation(value, name, **kwargs):
            nonlocal reassigned
            if not reassigned:
                reassigned = True
                object.__setattr__(result, "__class__", HostileSummary)
            return original_decimal(value, name, **kwargs)

        try:
            with patch(
                "paper_factory.research_statistics._decimal",
                side_effect=reassign_during_validation,
            ):
                serialized = OOSRobustnessSummary.as_dict(result)
            self.assertEqual(serialized["fold_count"], 2)
            self.assertEqual(hostile_reads, [])
        finally:
            object.__setattr__(result, "__class__", OOSRobustnessSummary)


    def test_oos_serialization_recomputes_diagnostics_from_retained_fold_returns(self):
        corruptions = (
            ("fold_count", 2),
            ("positive_fold_count", 3),
            ("positive_fold_fraction", D("0.1")),
            ("mean_fold_return", D("9")),
            ("median_fold_return", D("-9")),
            ("worst_fold_return", D("9")),
            ("best_fold_return", D("-9")),
            ("compounded_return", D("9")),
            ("leave_one_fold_out_min_compounded_return", D("9")),
            ("leave_one_fold_out_max_compounded_return", D("-9")),
        )
        original = summarize_oos_robustness(
            [D("0.10"), D("-0.05"), D("0.20")]
        )
        expected = original.as_dict()
        self.assertEqual(expected["fold_count"], 3)
        for name, value in corruptions:
            with self.subTest(field=name):
                result = summarize_oos_robustness(
                    [D("0.10"), D("-0.05"), D("0.20")]
                )
                object.__setattr__(result, name, value)
                with self.assertRaisesRegex(
                    ResearchStatisticsError,
                    f"OOS robustness {name} does not match retained fold returns",
                ):
                    result.as_dict()

    def test_oos_serialization_rejects_mutated_source_container(self):
        result = summarize_oos_robustness([D("0.1"), D("-0.05")])
        object.__setattr__(result, "_fold_returns", [D("0.1"), D("-0.05")])
        with self.assertRaisesRegex(
            ResearchStatisticsError, "source fold returns are unavailable or malformed"
        ):
            result.as_dict()

        result = summarize_oos_robustness([D("0.1"), D("-0.05")])
        object.__setattr__(result, "_fold_returns", (D("0.2"), D("0.3")))
        with self.assertRaisesRegex(
            ResearchStatisticsError, "positive_fold_count does not match retained fold returns"
        ):
            result.as_dict()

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

    def test_fold_iterator_construction_failures_are_normalized(self):
        class BrokenIterable:
            def __iter__(self):
                raise RuntimeError("private fold-construction detail")

        with self.assertRaisesRegex(ResearchStatisticsError, "OOS fold input must be iterable") as caught:
            summarize_oos_robustness(BrokenIterable())
        self.assertNotIn("private fold-construction detail", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_fold_iterator_failures_are_normalized(self):
        def broken():
            yield D("0.1")
            raise RuntimeError("private fold detail")

        with self.assertRaisesRegex(ResearchStatisticsError, "OOS fold input iteration failed") as caught:
            summarize_oos_robustness(broken())
        self.assertNotIn("private fold detail", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_oos_summary_pins_observation_budget_before_iterator_callbacks(self):
        consumed = []

        def widening():
            for index in count():
                if index == 0:
                    statistics.MAX_STATISTICAL_OBSERVATIONS = 100
                consumed.append(index)
                yield D("0")

        with patch.object(statistics, "MAX_STATISTICAL_OBSERVATIONS", 3):
            with self.assertRaisesRegex(ResearchStatisticsError, "observation budget"):
                summarize_oos_robustness(widening())
        self.assertEqual(consumed, [0, 1, 2, 3])

    def test_oos_summary_pins_decimal_budget_before_iterator_callbacks(self):
        def widening():
            statistics.MAX_TOTAL_EXACT_DECIMAL_DIGITS = 100
            yield D("0.0001")
            yield D("0.01")

        with patch.object(statistics, "MAX_TOTAL_EXACT_DECIMAL_DIGITS", 5):
            with self.assertRaisesRegex(
                ResearchStatisticsError, "aggregate decimal budget"
            ):
                summarize_oos_robustness(widening())

    def test_unbounded_fold_iterable_is_stopped_at_observation_budget(self):
        consumed = []
        def endless():
            for index in count():
                consumed.append(index)
                yield D("0")

        with patch("paper_factory.research_statistics.MAX_STATISTICAL_OBSERVATIONS", 3):
            with self.assertRaisesRegex(ResearchStatisticsError, "observation budget"):
                summarize_oos_robustness(endless())
        self.assertEqual(len(consumed), 4)

    def test_aggregate_fold_decimal_budget_is_enforced_during_collection(self):
        with patch("paper_factory.research_statistics.MAX_TOTAL_EXACT_DECIMAL_DIGITS", 5):
            with self.assertRaisesRegex(ResearchStatisticsError, "aggregate decimal budget"):
                summarize_oos_robustness([D("0.0001"), D("0.01")])

    def test_extreme_fold_scale_is_rejected_before_context_allocation(self):
        with self.assertRaisesRegex(ResearchStatisticsError, "supported exact-decimal scale"):
            summarize_oos_robustness([D("1E+100001")])

    def test_derived_oos_precision_budget_is_bounded(self):
        with self.assertRaisesRegex(ResearchStatisticsError, "supported precision budget"):
            summarize_oos_robustness([D("9.999999999")] * 10_000)

    def test_compounded_oos_returns_preserve_full_decimal_precision(self):
        fold_return = D("0.12345678901234567890123456789")
        result = summarize_oos_robustness([fold_return] * 3)
        self.assertEqual(
            result.compounded_return,
            D("0.417976779669107204727736474398198238088763192829474466582507693797722198701224860897069"),
        )
        self.assertEqual(
            result.leave_one_fold_out_min_compounded_return,
            D("0.2621551567779301945529644873425361987875019051998750190521"),
        )

    def test_zero_and_full_loss_folds_keep_exact_compounding(self):
        result = summarize_oos_robustness([D("0"), D("-1"), D("0.25")])
        self.assertEqual(result.compounded_return, D("-1"))
        self.assertEqual(result.leave_one_fold_out_min_compounded_return, D("-1"))


if __name__ == "__main__":
    unittest.main()
