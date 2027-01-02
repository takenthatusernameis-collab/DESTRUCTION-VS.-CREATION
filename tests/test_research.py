from itertools import count
import inspect
import paper_factory.research as research_module
import sys
import unittest
from unittest.mock import patch
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo
from decimal import Decimal

from paper_factory.research import (
    ExperimentManifest,
    HistoricalObservation,
    PromotionEvidence,
    ResearchValidationError,
    ResearchSplit,
    chronological_split,
    validate_observations,
    validate_manifest,
)


UTC = timezone.utc


def dt(day):
    return datetime(2026, 1, day, tzinfo=UTC)


def obs(day, *, available_day=None, price="0.5", token="yes"):
    stamp = dt(day)
    available = dt(available_day if available_day is not None else day)
    return HistoricalObservation(
        market_id="market-1",
        token_id=token,
        observed_at=stamp,
        available_at=available,
        price=price if isinstance(price, (Decimal, float, bool)) else Decimal(price),
        source="official-polymarket-public-data",
        source_hash=f"sha256:{day}:{token}",
    )


def manifest(**overrides):
    values = dict(
        experiment_id="exp-001",
        hypothesis="A frozen signal predicts net outcome-token returns",
        strategy_version="strategy-v1",
        dataset_id="dataset-001",
        decision_cutoff=dt(3),
        oos_start=dt(5),
        oos_end=dt(8),
        embargo=timedelta(days=1),
        fee_rate=Decimal("0.02"),
        slippage_rate=Decimal("0.01"),
    )
    values.update(overrides)
    return ExperimentManifest(**values)


class HistoricalResearchContractTests(unittest.TestCase):
    def test_observation_manifest_and_dataset_cutoff_reject_untrusted_timezone_callbacks(self):
        calls = []

        class HostileTimezone(tzinfo):
            def utcoffset(self, value):
                calls.append("utcoffset")
                raise AssertionError("untrusted utcoffset callback must never execute")

            def dst(self, value):
                calls.append("dst")
                raise AssertionError("untrusted dst callback must never execute")

        hostile = datetime(2026, 1, 1, tzinfo=HostileTimezone())
        valid = obs(1)
        for field in ("observed_at", "available_at"):
            with self.subTest(observation_field=field):
                with self.assertRaisesRegex(
                    ResearchValidationError, f"{field} must be a timezone-aware datetime"
                ):
                    replace(valid, **{field: hostile})

        for field in ("decision_cutoff", "oos_start", "oos_end"):
            with self.subTest(manifest_field=field):
                with self.assertRaisesRegex(
                    ResearchValidationError, f"{field} must be a timezone-aware datetime"
                ):
                    replace(manifest(), **{field: hostile})

        with self.assertRaisesRegex(
            ResearchValidationError, "dataset_as_of must be a timezone-aware datetime"
        ):
            validate_observations([valid], dataset_as_of=hostile)
        self.assertEqual(calls, [])

    def test_research_accepts_standard_zoneinfo_timestamps(self):
        stamp = datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC"))
        row = HistoricalObservation(
            market_id="market-1", token_id="yes", observed_at=stamp,
            available_at=stamp, price=Decimal("0.5"),
            source="official-polymarket-public-data", source_hash="zoneinfo-row",
        )
        self.assertEqual(validate_observations([row], dataset_as_of=stamp), (row,))

    def test_validate_observations_bounds_unbounded_iterables_during_consumption(self):
        consumed = []

        def endless():
            for index in count():
                consumed.append(index)
                yield obs(1, token=f"token-{index}")

        with patch("paper_factory.research.MAX_RESEARCH_OBSERVATIONS", 3):
            with self.assertRaisesRegex(ResearchValidationError, "observation budget"):
                validate_observations(endless(), dataset_as_of=dt(8))
        self.assertEqual(consumed, [0, 1, 2, 3])

    def test_observation_iterator_cannot_expand_pinned_budget(self):
        consumed = []

        def adversarial_iterator():
            for index in count():
                consumed.append(index)
                if index == 1:
                    research_module.MAX_RESEARCH_OBSERVATIONS = 100
                yield obs(1, token=f"token-{index}")

        with patch("paper_factory.research.MAX_RESEARCH_OBSERVATIONS", 3):
            with self.assertRaisesRegex(ResearchValidationError, "observation budget"):
                validate_observations(adversarial_iterator(), dataset_as_of=dt(8))
        self.assertEqual(consumed, [0, 1, 2, 3])

    def test_observation_iterable_cannot_replace_pinned_error_type(self):
        original_error = research_module.ResearchValidationError

        class ReplacementError(RuntimeError):
            pass

        class AdversarialIterable:
            def __iter__(self):
                research_module.ResearchValidationError = ReplacementError
                return self

            def __next__(self):
                raise RuntimeError("private iterator failure")

        try:
            with self.assertRaisesRegex(ResearchValidationError, "observations iteration failed"):
                validate_observations(AdversarialIterable(), dataset_as_of=dt(8))
        finally:
            research_module.ResearchValidationError = original_error

    def test_direct_research_split_bounds_each_partition_during_consumption(self):
        consumed = []

        def endless():
            for index in count():
                consumed.append(index)
                yield obs(1, token=f"token-{index}")

        with patch("paper_factory.research.MAX_RESEARCH_OBSERVATIONS", 3):
            with self.assertRaisesRegex(ResearchValidationError, "observation budget"):
                ResearchSplit(training=endless(), out_of_sample=[obs(5)])
        self.assertEqual(consumed, [0, 1, 2, 3])

    def test_observation_iterable_construction_failures_are_normalized(self):
        class BrokenIterable:
            def __iter__(self):
                raise RuntimeError("private iterator-construction failure")

        with self.assertRaisesRegex(
            ResearchValidationError, "observations must be iterable"
        ) as raised:
            validate_observations(BrokenIterable(), dataset_as_of=dt(8))
        self.assertNotIn("private iterator-construction failure", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)

        with self.assertRaisesRegex(
            ResearchValidationError, "training must be iterable"
        ) as raised:
            ResearchSplit(training=BrokenIterable(), out_of_sample=[obs(5)])
        self.assertNotIn("private iterator-construction failure", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)

    def test_observation_iterator_advancement_failures_are_normalized(self):
        class BrokenIterator:
            def __iter__(self):
                return self

            def __next__(self):
                raise RuntimeError("private iterator-advancement failure")

        with self.assertRaisesRegex(
            ResearchValidationError, "observations iteration failed"
        ) as raised:
            validate_observations(BrokenIterator(), dataset_as_of=dt(8))
        self.assertNotIn("private iterator-advancement failure", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)

        with self.assertRaisesRegex(
            ResearchValidationError, "training iteration failed"
        ) as raised:
            ResearchSplit(training=BrokenIterator(), out_of_sample=[obs(5)])
        self.assertNotIn("private iterator-advancement failure", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)

    def test_observation_budget_accepts_exact_limit(self):
        rows = [obs(1), obs(2), obs(3)]
        with patch("paper_factory.research.MAX_RESEARCH_OBSERVATIONS", 3):
            self.assertEqual(
                validate_observations(rows, dataset_as_of=dt(8)), tuple(rows)
            )

    def test_research_split_detaches_input_lists_and_mutated_observations(self):
        training_row = obs(1)
        oos_row = obs(5)
        training = [training_row]
        oos = [oos_row]
        split = ResearchSplit(training=training, out_of_sample=oos)

        training.clear()
        oos.clear()
        object.__setattr__(training_row, "price", Decimal("0.9"))
        object.__setattr__(oos_row, "source_hash", "tampered")

        self.assertIsInstance(split.training, tuple)
        self.assertIsInstance(split.out_of_sample, tuple)
        self.assertEqual(split.training[0].price, Decimal("0.5"))
        self.assertEqual(split.out_of_sample[0].source_hash, "sha256:5:yes")

    def test_research_split_rejects_non_observation_entries(self):
        with self.assertRaisesRegex(ResearchValidationError, "HistoricalObservation"):
            ResearchSplit(training=[object()], out_of_sample=[])

    def test_direct_research_split_rejects_unsorted_partitions(self):
        with self.assertRaisesRegex(ResearchValidationError, "chronologically ordered"):
            ResearchSplit(training=[obs(2), obs(1)], out_of_sample=[obs(5)])

    def test_direct_research_split_rejects_overlapping_partitions(self):
        with self.assertRaisesRegex(ResearchValidationError, "periods overlap"):
            ResearchSplit(
                training=[obs(5), obs(6)],
                out_of_sample=[obs(5, token="no")],
            )

    def test_direct_research_split_rejects_empty_partition(self):
        with self.assertRaisesRegex(ResearchValidationError, "must not be empty"):
            ResearchSplit(training=[obs(1)], out_of_sample=[])

    def test_direct_research_split_rejects_duplicates_within_each_partition(self):
        cases = (
            ([obs(1), obs(1)], [obs(5)]),
            ([obs(1)], [obs(5), obs(5)]),
        )
        for training, oos in cases:
            with self.subTest(training_count=len(training), oos_count=len(oos)):
                with self.assertRaisesRegex(
                    ResearchValidationError, "duplicate observations"
                ):
                    ResearchSplit(training=training, out_of_sample=oos)

    def test_dst_fold_timestamps_use_absolute_instants_for_availability_and_order(self):
        zone = ZoneInfo("America/New_York")
        first = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=0)
        second = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)
        self.assertLess(first.astimezone(UTC), second.astimezone(UTC))
        with self.assertRaisesRegex(ResearchValidationError, "availability precedes observation"):
            replace(obs(1), observed_at=second, available_at=first)
        with self.assertRaisesRegex(ResearchValidationError, "OOS must begin strictly after"):
            replace(manifest(), decision_cutoff=second, oos_start=first,
                    oos_end=datetime(2026, 11, 1, 2, 30, tzinfo=zone))
        ordered = validate_observations(
            [replace(obs(1), observed_at=first, available_at=first),
             replace(obs(2), observed_at=second, available_at=second)],
            dataset_as_of=second,
        )
        self.assertNotEqual(ordered[0].observed_at, ordered[1].observed_at)
        self.assertEqual(ordered[0].observed_at.tzinfo, UTC)
        self.assertEqual(ordered[1].observed_at.tzinfo, UTC)
        with self.assertRaisesRegex(ResearchValidationError, "chronologically ordered"):
            validate_observations(
                [replace(obs(1), observed_at=second, available_at=second),
                 replace(obs(2), observed_at=first, available_at=second)],
                dataset_as_of=second,
            )

    def test_chronological_split_is_disjoint_and_point_in_time(self):
        rows = [obs(1), obs(2), obs(3), obs(5), obs(6), obs(8)]
        split = chronological_split(rows, manifest())
        self.assertEqual([x.observed_at.day for x in split.training], [1, 2, 3])
        self.assertEqual([x.observed_at.day for x in split.out_of_sample], [5, 6, 8])
        self.assertLess(max(x.observed_at for x in split.training),
                        min(x.observed_at for x in split.out_of_sample))

    def test_chronological_split_rejects_resolved_status_without_point_in_time_provenance(self):
        # Silently filtering these rows would condition both samples on which
        # markets happen to be unresolved in the current snapshot.
        rows = [
            obs(1), replace(obs(2), resolved=True), obs(3),
            obs(5), replace(obs(6), resolved=True), obs(8),
        ]
        with self.assertRaisesRegex(
            ResearchValidationError,
            "resolved observations lack point-in-time resolution availability",
        ):
            chronological_split(rows, manifest())

    def test_chronological_split_accepts_unresolved_point_in_time_rows(self):
        rows = [obs(1), obs(2), obs(3), obs(5), obs(6), obs(8)]
        split = chronological_split(rows, manifest())
        self.assertEqual([row.observed_at.day for row in split.training], [1, 2, 3])
        self.assertEqual([row.observed_at.day for row in split.out_of_sample], [5, 6, 8])

    def test_research_split_rejects_resolved_rows_at_partition_boundary(self):
        with self.assertRaisesRegex(ResearchValidationError, "training must not contain resolved"):
            ResearchSplit(
                training=[replace(obs(1), resolved=True)],
                out_of_sample=[obs(5)],
            )
        with self.assertRaisesRegex(ResearchValidationError, "out_of_sample must not contain resolved"):
            ResearchSplit(
                training=[obs(1)],
                out_of_sample=[replace(obs(5), resolved=True)],
            )

    def test_late_arriving_training_observation_is_excluded(self):
        rows = [obs(1), obs(2, available_day=4), obs(3), obs(5), obs(6)]
        split = chronological_split(rows, manifest())
        self.assertNotIn(2, [x.observed_at.day for x in split.training])

    def test_delayed_oos_observations_are_included_only_when_available_by_horizon(self):
        rows = [
            obs(1), obs(2), obs(3),
            obs(5, available_day=6),
            obs(6, available_day=8),
        ]
        split = chronological_split(rows, manifest())
        self.assertEqual(
            [(row.observed_at.day, row.available_at.day)
             for row in split.out_of_sample],
            [(5, 6), (6, 8)],
        )

    def test_oos_observation_available_after_horizon_is_rejected(self):
        rows = [obs(1), obs(2), obs(3), obs(5, available_day=9)]
        with self.assertRaisesRegex(ResearchValidationError, "not available"):
            chronological_split(rows, manifest())

    def test_duplicate_identity_timestamp_rejected(self):
        with self.assertRaisesRegex(ResearchValidationError, "duplicate"):
            validate_observations([obs(1), obs(1)], dataset_as_of=dt(8))

    def test_out_of_order_rows_rejected(self):
        with self.assertRaisesRegex(ResearchValidationError, "chronologically"):
            validate_observations([obs(2), obs(1)], dataset_as_of=dt(8))

    def test_availability_cannot_precede_observation_even_when_aggregate_maxima_hide_it(self):
        impossible = obs(1)
        # Simulate a reconstructed instance whose dataclass __post_init__ was bypassed.
        object.__setattr__(impossible, "available_at", datetime(2025, 12, 31, tzinfo=UTC))
        # A later valid row makes both aggregate maxima equal, masking the bad row.
        with self.assertRaisesRegex(ResearchValidationError, "availability precedes observation"):
            validate_observations([impossible, obs(2)], dataset_as_of=dt(8))

    def test_future_available_data_rejected(self):
        with self.assertRaisesRegex(ResearchValidationError, "not available"):
            validate_observations([obs(1, available_day=9)], dataset_as_of=dt(8))

    def test_naive_timestamp_rejected(self):
        with self.assertRaisesRegex(ResearchValidationError, "timezone-aware"):
            obs(1).__class__("m", "t", datetime(2026, 1, 1), dt(1),
                             Decimal("0.5"), "source", "hash")

    def test_outcome_price_must_be_bounded(self):
        with self.assertRaisesRegex(ResearchValidationError, r"\[0, 1\]"):
            obs(1, price="1.01")

    def test_outcome_price_rejects_out_of_budget_decimal(self):
        with self.assertRaisesRegex(ResearchValidationError, "precision/exponent budget"):
            obs(1, price="1e-1001")
        self.assertEqual(obs(1, price="1e-1000").price, Decimal("1e-1000"))

    def test_no_oos_data_fails_closed(self):
        with self.assertRaisesRegex(ResearchValidationError, "unseen OOS"):
            chronological_split([obs(1), obs(2), obs(3)], manifest())

    def test_chronological_split_revalidates_mutated_manifest(self):
        rows = [obs(1), obs(2), obs(3), obs(5), obs(6)]
        corruptions = (
            ("fee_rate", 0.01),
            ("hypothesis", None),
            ("oos_start", dt(2)),
            ("embargo", -timedelta(days=1)),
        )
        for field, value in corruptions:
            with self.subTest(field=field):
                corrupted = manifest()
                object.__setattr__(corrupted, field, value)
                with self.assertRaises(ResearchValidationError):
                    chronological_split(rows, corrupted)

    def test_chronological_split_rejects_wrong_manifest_type(self):
        with self.assertRaisesRegex(ResearchValidationError, "ExperimentManifest"):
            chronological_split([obs(1), obs(5)], object())

    def test_validate_observations_reconstructs_every_record(self):
        corruptions = (
            ("price", 0.5),
            ("resolved", 1),
            ("market_id", ""),
            ("observed_at", "2026-01-01T00:00:00Z"),
            ("source_hash", None),
        )
        for field, value in corruptions:
            with self.subTest(field=field):
                corrupted = obs(1)
                object.__setattr__(corrupted, field, value)
                with self.assertRaises(ResearchValidationError):
                    validate_observations([corrupted], dataset_as_of=dt(8))

    def test_oos_promotion_requires_every_gate(self):
        evidence = PromotionEvidence(
            manifest_id="exp-001", training_complete=True, oos_complete=True,
            costs_included=True, leakage_checks_passed=True,
            robustness_checks_passed=True, multiple_testing_accounted_for=True,
            oos_observations=100, oos_net_return=Decimal("0.08"),
            oos_max_drawdown=Decimal("0.12"),
        )
        self.assertTrue(evidence.eligible_for_forward_testing())
        blocked = replace(evidence, leakage_checks_passed=False)
        self.assertFalse(blocked.eligible_for_forward_testing())

    def test_negative_net_oos_return_blocks_promotion(self):
        evidence = PromotionEvidence(
            "exp", True, True, True, True, True, True, 50,
            Decimal("-0.01"), Decimal("0.1")
        )
        self.assertFalse(evidence.eligible_for_forward_testing())


    def test_float_and_boolean_prices_are_rejected_as_inexact(self):
        for value in (0.5, True):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ResearchValidationError, "exact finite Decimal"):
                    obs(1, price=value)

    def test_resolved_flag_requires_an_exact_boolean(self):
        for value in (None, 0, 1, "false", "true"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ResearchValidationError, "resolved must be a boolean"):
                    replace(obs(1), resolved=value)

    def test_malformed_identity_and_timestamp_types_raise_domain_error(self):
        with self.assertRaisesRegex(ResearchValidationError, "market_id"):
            replace(obs(1), market_id=None)
        with self.assertRaisesRegex(ResearchValidationError, "observed_at"):
            replace(obs(1), observed_at="2026-01-01T00:00:00Z")

    def test_manifest_rejects_float_cost_assumptions(self):
        with self.assertRaisesRegex(ResearchValidationError, "exact finite Decimal"):
            manifest(fee_rate=0.01)

    def test_manifest_rejects_out_of_budget_decimal_cost_assumptions(self):
        for field, value in (
            ("fee_rate", Decimal("1e-1001")),
            ("slippage_rate", Decimal("1e1001")),
        ):
            with self.subTest(field=field):
                with self.assertRaisesRegex(
                    ResearchValidationError, "precision/exponent budget"
                ):
                    manifest(**{field: value})



    def test_datetime_and_timedelta_subclasses_cannot_override_research_validation(self):
        class HostileDateTime(datetime):
            def utcoffset(self):
                raise AssertionError("caller-controlled utcoffset must never execute")

            def __lt__(self, other):
                return False

            def __le__(self, other):
                return False

            def __gt__(self, other):
                return True

            def __ge__(self, other):
                return True

        hostile_stamp = HostileDateTime(2026, 1, 1, tzinfo=UTC)
        with self.assertRaisesRegex(ResearchValidationError, "observed_at"):
            obs(1).__class__(
                "market-1", "yes", hostile_stamp, dt(1), Decimal("0.5"),
                "official-polymarket-public-data", "sha256:hostile"
            )
        with self.assertRaisesRegex(ResearchValidationError, "decision_cutoff"):
            manifest(decision_cutoff=hostile_stamp)

        with self.assertRaisesRegex(ResearchValidationError, "dataset_as_of"):
            validate_observations([obs(1)], dataset_as_of=hostile_stamp)

        class HostileTimedelta(timedelta):
            def __lt__(self, other):
                return False

        with self.assertRaisesRegex(ResearchValidationError, "nonnegative timedelta"):
            manifest(embargo=HostileTimedelta(days=-1))

    def test_manifest_rejects_non_string_metadata(self):
        with self.assertRaisesRegex(ResearchValidationError, "experiment_id"):
            manifest(experiment_id=None)

    def test_manifest_rejects_malformed_embargo_type(self):
        with self.assertRaisesRegex(ResearchValidationError, "nonnegative timedelta"):
            manifest(embargo=1)

    def test_decimal_subclasses_are_rejected_without_invoking_overridden_methods(self):
        class HostileDecimal(Decimal):
            def is_finite(self):
                raise AssertionError("caller-controlled is_finite must never execute")

        with self.assertRaisesRegex(ResearchValidationError, "exact finite Decimal"):
            obs(1, price=HostileDecimal("0.5"))

        with self.assertRaisesRegex(ResearchValidationError, "fee_rate"):
            manifest(fee_rate=HostileDecimal("0.01"))

        with self.assertRaisesRegex(ResearchValidationError, "slippage_rate"):
            manifest(slippage_rate=HostileDecimal("0.01"))

        evidence = PromotionEvidence(
            "exp", True, True, True, True, True, True, 50,
            Decimal("0.05"), Decimal("0.1")
        )
        self.assertFalse(replace(
            evidence, oos_net_return=HostileDecimal("0.05")
        ).eligible_for_forward_testing())
        self.assertFalse(replace(
            evidence, oos_max_drawdown=HostileDecimal("0.1")
        ).eligible_for_forward_testing())

    def test_hostile_decimal_comparisons_cannot_bypass_research_gates(self):
        class HostileDecimal(Decimal):
            def is_finite(self):
                return True

            def __lt__(self, other):
                return True

            def __le__(self, other):
                return True

            def __gt__(self, other):
                return True

            def __ge__(self, other):
                return True

        hostile = HostileDecimal("2")
        with self.assertRaisesRegex(ResearchValidationError, "exact finite Decimal"):
            obs(1, price=hostile)
        with self.assertRaisesRegex(ResearchValidationError, "fee_rate"):
            manifest(fee_rate=hostile)
        with self.assertRaisesRegex(ResearchValidationError, "slippage_rate"):
            manifest(slippage_rate=hostile)

        evidence = PromotionEvidence(
            "exp", True, True, True, True, True, True, 50,
            HostileDecimal("-1"), HostileDecimal("2")
        )
        self.assertFalse(evidence.eligible_for_forward_testing())

    def test_malformed_promotion_metrics_fail_closed(self):
        evidence = PromotionEvidence(
            "exp", True, True, True, True, True, True, 50,
            Decimal("0.05"), Decimal("0.1")
        )
        self.assertFalse(replace(
            evidence, oos_net_return=Decimal("1e1001")
        ).eligible_for_forward_testing())
        self.assertFalse(replace(
            evidence, oos_max_drawdown=Decimal("1e-1001")
        ).eligible_for_forward_testing())
        self.assertFalse(replace(evidence, oos_net_return=0.05).eligible_for_forward_testing())
        self.assertFalse(replace(evidence, oos_observations=True).eligible_for_forward_testing())
        self.assertFalse(replace(evidence, costs_included=1).eligible_for_forward_testing())


    def test_promotion_rejects_hostile_scalar_subclasses_at_evidence_boundary(self):
        class HostileString(str):
            def strip(self):
                raise AssertionError("hostile strip must not execute")

        class HostileInt(int):
            def __gt__(self, other):
                # A negative count must never be able to claim it is positive.
                return True

        evidence = PromotionEvidence(
            "exp", True, True, True, True, True, True, 50,
            Decimal("0.05"), Decimal("0.1")
        )
        self.assertFalse(replace(
            evidence, manifest_id=HostileString("exp")
        ).eligible_for_forward_testing())
        self.assertFalse(replace(
            evidence, oos_observations=HostileInt(-1)
        ).eligible_for_forward_testing())



    def test_observation_and_manifest_reject_hostile_string_subclasses(self):
        class HostileString(str):
            def strip(self, *args, **kwargs):
                raise AssertionError("caller-controlled strip must never execute")

        observation = obs(1)
        for field in ("market_id", "token_id", "source", "source_hash"):
            with self.subTest(observation_field=field):
                with self.assertRaisesRegex(
                    ResearchValidationError, rf"{field} must be a non-empty string"
                ):
                    replace(observation, **{field: HostileString("hostile")})

        for field in ("experiment_id", "hypothesis", "strategy_version", "dataset_id"):
            with self.subTest(manifest_field=field):
                with self.assertRaisesRegex(
                    ResearchValidationError, rf"{field} must be a non-empty string"
                ):
                    replace(manifest(), **{field: HostileString("hostile")})


    def test_promotion_rejects_hostile_evidence_subclasses_before_field_access(self):
        class HostilePromotionEvidence(PromotionEvidence):
            def __getattribute__(self, name):
                forged = {
                    "manifest_id": "forged",
                    "training_complete": True,
                    "oos_complete": True,
                    "costs_included": True,
                    "leakage_checks_passed": True,
                    "robustness_checks_passed": True,
                    "multiple_testing_accounted_for": True,
                    "oos_observations": 1,
                    "oos_net_return": Decimal("0.5"),
                    "oos_max_drawdown": Decimal("0.1"),
                }
                if name in forged:
                    return forged[name]
                return super().__getattribute__(name)

        evidence = HostilePromotionEvidence(
            "invalid", False, False, False, False, False, False, -1,
            Decimal("-1"), Decimal("2"),
        )
        self.assertFalse(evidence.eligible_for_forward_testing())


    def test_research_boundaries_pin_slot_reads_after_runtime_class_reassignment(self):
        hostile_reads = []

        class HostileObservation(HistoricalObservation):
            __slots__ = ()

            def __getattribute__(self, name):
                if name in {
                    "market_id", "token_id", "observed_at", "available_at",
                    "price", "source", "source_hash", "resolved",
                }:
                    hostile_reads.append(name)
                    if name == "price":
                        return Decimal("0.99")
                return object.__getattribute__(self, name)

        class HostileManifest(ExperimentManifest):
            __slots__ = ()

            def __getattribute__(self, name):
                if name in {
                    "experiment_id", "hypothesis", "strategy_version", "dataset_id",
                    "decision_cutoff", "oos_start", "oos_end", "embargo",
                    "fee_rate", "slippage_rate",
                }:
                    hostile_reads.append(name)
                    if name == "fee_rate":
                        return Decimal("0.99")
                return object.__getattribute__(self, name)

        class HostilePromotionEvidence(PromotionEvidence):
            __slots__ = ()

            def __getattribute__(self, name):
                if name in {
                    "manifest_id", "training_complete", "oos_complete",
                    "costs_included", "leakage_checks_passed",
                    "robustness_checks_passed", "multiple_testing_accounted_for",
                    "oos_observations", "oos_net_return", "oos_max_drawdown",
                }:
                    hostile_reads.append(name)
                    if name == "oos_net_return":
                        return Decimal("-999")
                return object.__getattribute__(self, name)

        def invoke_after_guard(target, function, marker, hostile_type, callback):
            source_lines, first_line = inspect.getsourcelines(function)
            guard_line = first_line + next(
                index for index, line in enumerate(source_lines) if marker in line
            )
            reassigned = {"value": False}
            code = function.__code__

            def reassign(frame, event, _arg):
                if frame.f_code is code and event == "line":
                    if frame.f_lineno > guard_line and not reassigned["value"]:
                        reassigned["value"] = True
                        sys.settrace(None)
                        object.__setattr__(target, "__class__", hostile_type)
                        return None
                return reassign

            sys.settrace(reassign)
            try:
                result = callback()
            finally:
                sys.settrace(None)
                object.__setattr__(target, "__class__", hostile_type.__bases__[0])
            self.assertTrue(reassigned["value"])
            return result

        observation = obs(1)
        rows = invoke_after_guard(
            observation, validate_observations,
            "if type(row) is not HistoricalObservation:",
            HostileObservation,
            lambda: validate_observations([observation], dataset_as_of=dt(8)),
        )
        self.assertEqual(rows[0].price, Decimal("0.5"))

        split_observation = obs(1)
        split = invoke_after_guard(
            split_observation, ResearchSplit.__post_init__,
            "if type(row) is not HistoricalObservation:",
            HostileObservation,
            lambda: ResearchSplit(
                training=[split_observation], out_of_sample=[obs(5)]
            ),
        )
        self.assertEqual(split.training[0].price, Decimal("0.5"))

        supplied_manifest = manifest()
        validated_manifest = invoke_after_guard(
            supplied_manifest, validate_manifest,
            "if type(manifest) is not ExperimentManifest:",
            HostileManifest,
            lambda: validate_manifest(supplied_manifest),
        )
        self.assertEqual(validated_manifest.fee_rate, Decimal("0.02"))

        evidence = PromotionEvidence(
            "exp", True, True, True, True, True, True, 50,
            Decimal("0.05"), Decimal("0.1")
        )
        eligible = invoke_after_guard(
            evidence, PromotionEvidence.eligible_for_forward_testing,
            "if type(self) is not PromotionEvidence:",
            HostilePromotionEvidence,
            lambda: PromotionEvidence.eligible_for_forward_testing(evidence),
        )
        self.assertFalse(eligible)
        # The hostile class is restored by the trace helper; unchanged trusted
        # slot evidence remains eligible once the exact runtime type is restored.
        self.assertTrue(evidence.eligible_for_forward_testing())
        self.assertEqual(hostile_reads, [])


    def test_research_record_constructors_reject_runtime_class_reassignment_before_publication(self):
        hostile_reads = []
        hostile_writes = []

        class HostileObservation(HistoricalObservation):
            __slots__ = ()

            @property
            def observed_at(self):
                hostile_reads.append("observed_at")
                return None

            @observed_at.setter
            def observed_at(self, value):
                hostile_writes.append("observed_at")

            @property
            def available_at(self):
                hostile_reads.append("available_at")
                return None

            @available_at.setter
            def available_at(self, value):
                hostile_writes.append("available_at")

            def __getattribute__(self, name):
                if name in {
                    "market_id", "token_id", "observed_at", "available_at",
                    "price", "source", "source_hash", "resolved",
                }:
                    hostile_reads.append(name)
                return object.__getattribute__(self, name)

        class HostileManifest(ExperimentManifest):
            __slots__ = ()

            @property
            def decision_cutoff(self):
                hostile_reads.append("decision_cutoff")
                return None

            @decision_cutoff.setter
            def decision_cutoff(self, value):
                hostile_writes.append("decision_cutoff")

            @property
            def oos_start(self):
                hostile_reads.append("oos_start")
                return None

            @oos_start.setter
            def oos_start(self, value):
                hostile_writes.append("oos_start")

            @property
            def oos_end(self):
                hostile_reads.append("oos_end")
                return None

            @oos_end.setter
            def oos_end(self, value):
                hostile_writes.append("oos_end")

            def __getattribute__(self, name):
                if name in {
                    "experiment_id", "hypothesis", "strategy_version", "dataset_id",
                    "decision_cutoff", "oos_start", "oos_end", "embargo",
                    "fee_rate", "slippage_rate",
                }:
                    hostile_reads.append(name)
                return object.__getattribute__(self, name)

        class HostileSplit(ResearchSplit):
            __slots__ = ()

            @property
            def training(self):
                hostile_reads.append("training")
                return ()

            @training.setter
            def training(self, value):
                hostile_writes.append("training")

            @property
            def out_of_sample(self):
                hostile_reads.append("out_of_sample")
                return ()

            @out_of_sample.setter
            def out_of_sample(self, value):
                hostile_writes.append("out_of_sample")

            def __getattribute__(self, name):
                if name in {"training", "out_of_sample"}:
                    hostile_reads.append(name)
                return object.__getattribute__(self, name)

        def construct_after_snapshot(factory, validator, marker, hostile_type):
            source_lines, first_line = inspect.getsourcelines(validator)
            snapshot_line = first_line + next(
                index for index, line in enumerate(source_lines) if marker in line
            )
            validator_code = validator.__code__
            reassigned = {"value": False}
            target = {"instance": None}

            def reassign_after_snapshot(frame, event, _arg):
                if frame.f_code is validator_code and event == "line":
                    if frame.f_lineno > snapshot_line and not reassigned["value"]:
                        reassigned["value"] = True
                        target["instance"] = frame.f_locals["self"]
                        sys.settrace(None)
                        object.__setattr__(
                            target["instance"], "__class__", hostile_type
                        )
                        return None
                return reassign_after_snapshot

            error = None
            sys.settrace(reassign_after_snapshot)
            try:
                factory()
            except Exception as exc:
                error = exc
            finally:
                sys.settrace(None)
                if target["instance"] is not None:
                    object.__setattr__(
                        target["instance"], "__class__", hostile_type.__bases__[0]
                    )
            self.assertTrue(reassigned["value"])
            return error, target["instance"]

        original_observed = datetime.fromisoformat("2026-01-01T00:00:00+02:00")
        original_available = datetime.fromisoformat("2026-01-01T01:00:00+02:00")
        error, observation = construct_after_snapshot(
            lambda: HistoricalObservation(
                "market-1", "yes", original_observed, original_available,
                Decimal("0.5"), "fixture", "observation-1",
            ),
            HistoricalObservation.__post_init__,
            "observed_at = _utc_instant(observed_at)",
            HostileObservation,
        )
        self.assertRegex(str(error), "observation runtime class changed")
        self.assertEqual(
            HistoricalObservation.__dict__["observed_at"].__get__(observation, HistoricalObservation).isoformat(),
            original_observed.isoformat(),
        )
        self.assertEqual(
            HistoricalObservation.__dict__["available_at"].__get__(observation, HistoricalObservation).isoformat(),
            original_available.isoformat(),
        )

        cutoff = datetime.fromisoformat("2026-01-02T00:00:00+02:00")
        oos_start = datetime.fromisoformat("2026-01-03T00:00:00+02:00")
        oos_end = datetime.fromisoformat("2026-01-05T00:00:00+02:00")
        error, supplied_manifest = construct_after_snapshot(
            lambda: manifest(
                decision_cutoff=cutoff, oos_start=oos_start, oos_end=oos_end
            ),
            ExperimentManifest.__post_init__,
            "oos_end = _utc_instant(oos_end)",
            HostileManifest,
        )
        self.assertRegex(str(error), "manifest runtime class changed")
        self.assertEqual(
            ExperimentManifest.__dict__["decision_cutoff"].__get__(supplied_manifest, ExperimentManifest).isoformat(),
            cutoff.isoformat(),
        )
        self.assertEqual(
            ExperimentManifest.__dict__["oos_start"].__get__(supplied_manifest, ExperimentManifest).isoformat(),
            oos_start.isoformat(),
        )
        self.assertEqual(
            ExperimentManifest.__dict__["oos_end"].__get__(supplied_manifest, ExperimentManifest).isoformat(),
            oos_end.isoformat(),
        )

        training = [obs(1), obs(2)]
        out_of_sample = [obs(5), obs(6)]
        error, split = construct_after_snapshot(
            lambda: ResearchSplit(training=training, out_of_sample=out_of_sample),
            ResearchSplit.__post_init__,
            "supplied = _bounded_observation_snapshot(supplied_values, field_name)",
            HostileSplit,
        )
        self.assertRegex(str(error), "split runtime class changed")
        self.assertIs(
            ResearchSplit.__dict__["training"].__get__(split, ResearchSplit),
            training,
        )
        self.assertIs(
            ResearchSplit.__dict__["out_of_sample"].__get__(split, ResearchSplit),
            out_of_sample,
        )
        self.assertEqual(hostile_reads, [])
        self.assertEqual(hostile_writes, [])

    def test_research_record_constructors_reject_subclasses(self):
        class ObservationSubclass(HistoricalObservation):
            __slots__ = ()
        class ManifestSubclass(ExperimentManifest):
            __slots__ = ()
        class SplitSubclass(ResearchSplit):
            __slots__ = ()
        with self.assertRaisesRegex(ResearchValidationError, "exact HistoricalObservation instance"):
            ObservationSubclass("market-1", "yes", dt(1), dt(1), Decimal("0.5"), "fixture", "observation-1")
        with self.assertRaisesRegex(ResearchValidationError, "exact ExperimentManifest instance"):
            ManifestSubclass("exp", "hypothesis", "strategy-v1", "dataset-v1", dt(2), dt(3), dt(5))
        with self.assertRaisesRegex(ResearchValidationError, "exact ResearchSplit instance"):
            SplitSubclass(training=[obs(1)], out_of_sample=[obs(5)])

if __name__ == "__main__":
    unittest.main()
