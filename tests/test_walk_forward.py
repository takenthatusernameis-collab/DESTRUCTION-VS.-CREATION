import inspect
import json
import sys
import paper_factory.walk_forward as walk_forward_module
import inspect
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo
from decimal import Context, Decimal, ROUND_DOWN, ROUND_UP, localcontext
from pathlib import Path

from paper_factory.backtest import BacktestConfig, BacktestError, ExecutionQuote, Resolution
from paper_factory.research import MAX_RESEARCH_OBSERVATIONS, HistoricalObservation
from paper_factory.walk_forward import MAX_WALK_FORWARD_HYPOTHESES
from paper_factory.walk_forward import (
    FoldEvaluation, ImmutableExperimentStore, WalkForwardError, WalkForwardFold,
    WalkForwardProtocol, WalkForwardResult, _validate_result_for_protocol,
    _validated_protocol, run_walk_forward, _bounded_input_snapshot,
)

UTC = timezone.utc
D = Decimal


def dt(day):
    return datetime(2026, 1, day, tzinfo=UTC)


def obs(day, price="0.5", *, available_day=None, token="yes", digest=None):
    stamp = dt(day)
    return HistoricalObservation(
        market_id="m1", token_id=token, observed_at=stamp,
        available_at=dt(available_day if available_day is not None else day),
        price=D(price), source="fixture-only", source_hash=digest or f"obs-{day}-{token}",
    )


def protocol(**overrides):
    values = dict(
        experiment_id="wf-001", hypothesis="frozen fixture hypothesis",
        dataset_id="fixture-dataset", strategy_family="fixed-target-v1",
        folds=(WalkForwardFold("fold-1", dt(1), dt(2), dt(3), timedelta(0)),),
        initial_cash=D("100"), fee_rate=D("0.01"), slippage_rate=D("0.02"),
        min_training_observations=1, min_oos_observations=1,
    )
    values.update(overrides)
    return WalkForwardProtocol(**values)


class FixedStrategy:
    def decide(self, context):
        return {"yes": D("1")}


class WalkForwardTests(unittest.TestCase):

    def test_observation_generator_is_bounded_before_materialization(self):
        consumed = []
        def unbounded():
            day = 1
            while True:
                consumed.append(day)
                yield obs(1)
                day += 1

        with patch("paper_factory.walk_forward.MAX_RESEARCH_OBSERVATIONS", 3):
            with self.assertRaisesRegex(WalkForwardError, "observations exceeds supported input budget"):
                run_walk_forward(
                    protocol=protocol(), observations=unbounded(),
                    strategy_factory=lambda rows, fold: FixedStrategy(),
                )
        self.assertEqual(len(consumed), 4)

    def test_quote_and_resolution_generators_are_bounded_before_materialization(self):
        quote = ExecutionQuote(
            "m1", "yes", dt(2), dt(2), D("0.4"), D("0.5"),
            D("10"), D("10"), "fixture", "quote-1",
        )
        resolution = Resolution(
            "m1", "yes", dt(10), dt(10), D("1"), "r1", "fixture", "resolution-1",
        )
        for field, value in (("execution quotes", quote), ("resolutions", resolution)):
            consumed = []
            def unbounded(item=value):
                while True:
                    consumed.append(item)
                    yield item
            kwargs = {"quotes": unbounded()} if field == "execution quotes" else {"resolutions": unbounded()}
            with self.subTest(field=field), patch(
                "paper_factory.walk_forward.MAX_RESEARCH_OBSERVATIONS", 2
            ):
                with self.assertRaisesRegex(WalkForwardError, "exceeds supported input budget"):
                    run_walk_forward(
                        protocol=protocol(), observations=[obs(1), obs(2)],
                        strategy_factory=lambda rows, fold: FixedStrategy(),
                        **kwargs,
                    )
            self.assertEqual(len(consumed), 3)

    def test_walk_forward_rejects_hostile_quote_and_resolution_subclasses_before_access(self):
        class HostileExecutionQuote(ExecutionQuote):
            armed = False

            def __getattribute__(self, name):
                if type(self).armed:
                    raise AssertionError("caller-controlled quote attribute access must never execute")
                return object.__getattribute__(self, name)

        class HostileResolution(Resolution):
            armed = False

            def __getattribute__(self, name):
                if type(self).armed:
                    raise AssertionError("caller-controlled resolution attribute access must never execute")
                return object.__getattribute__(self, name)

        hostile_quote = HostileExecutionQuote(
            "m1", "yes", dt(2), dt(2), D("0.4"), D("0.5"),
            D("10"), D("10"), "fixture", "hostile-quote",
        )
        with self.assertRaisesRegex(BacktestError, "exact Resolution"):
            HostileResolution(
                "m1", "yes", dt(3), dt(3), D("1"), "hostile-resolution",
                "fixture", "hostile-resolution-hash",
            )
        # Materialize a hostile subclass without invoking its constructor so
        # the walk-forward trust boundary remains independently exercised.
        hostile_resolution = object.__new__(HostileResolution)
        for name, value in zip(
            ("market_id", "token_id", "resolved_at", "available_at",
             "payout_per_token", "resolution_id", "source", "source_hash"),
            ("m1", "yes", dt(3), dt(3), D("1"), "hostile-resolution",
             "fixture", "hostile-resolution-hash"),
        ):
            object.__setattr__(hostile_resolution, name, value)
        HostileExecutionQuote.armed = True
        HostileResolution.armed = True
        cases = (
            (
                "execution quotes", {"quotes": [hostile_quote]},
                "execution quotes must contain only exact ExecutionQuote instances",
            ),
            (
                "resolutions", {"resolutions": [hostile_resolution]},
                "resolutions must contain only exact Resolution instances",
            ),
        )
        for field, supplied, message in cases:
            with self.subTest(field=field):
                with self.assertRaisesRegex(WalkForwardError, message):
                    run_walk_forward(
                        protocol=protocol(),
                        observations=[obs(1), obs(2)],
                        strategy_factory=lambda rows, fold: FixedStrategy(),
                        **supplied,
                    )

    def test_walk_forward_rejects_mutated_observation_timezone_before_max(self):
        calls = []

        class HostileTimezone(tzinfo):
            def utcoffset(self, value):
                calls.append("utcoffset")
                raise AssertionError("caller-controlled timezone callback must never execute")

            def dst(self, value):
                calls.append("dst")
                raise AssertionError("caller-controlled timezone callback must never execute")

        corrupted = obs(1)
        object.__setattr__(
            corrupted, "available_at", datetime(2026, 1, 1, tzinfo=HostileTimezone())
        )
        with self.assertRaisesRegex(
            WalkForwardError, "observation availability timestamps must use a trusted timezone"
        ):
            run_walk_forward(
                protocol=protocol(),
                observations=[corrupted, obs(2)],
                strategy_factory=lambda rows, fold: FixedStrategy(),
            )
        self.assertEqual(calls, [])

    def test_dst_fold_cannot_reverse_walk_forward_training_and_oos_boundary(self):
        zone = ZoneInfo("America/New_York")
        earlier = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=0)
        later = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)
        self.assertLess(earlier.astimezone(UTC), later.astimezone(UTC))
        with self.assertRaisesRegex(WalkForwardError, "strictly chronological"):
            WalkForwardFold(
                "fold-dst", later, earlier,
                datetime(2026, 11, 1, 2, 30, tzinfo=zone),
            )

    def test_fold_rejects_hostile_timezone_without_invoking_callbacks(self):
        calls = []

        class HostileTimezone(tzinfo):
            def utcoffset(self, value):
                calls.append("utcoffset")
                raise AssertionError("caller-controlled timezone callback must never execute")

            def dst(self, value):
                calls.append("dst")
                raise AssertionError("caller-controlled timezone callback must never execute")

        hostile = datetime(2026, 1, 1, tzinfo=HostileTimezone())
        for field in ("training_cutoff", "oos_start", "oos_end"):
            with self.subTest(field=field):
                values = {
                    "training_cutoff": dt(1), "oos_start": dt(2), "oos_end": dt(3),
                }
                values[field] = hostile
                with self.assertRaisesRegex(
                    WalkForwardError, f"{field} must be timezone-aware with a trusted timezone"
                ):
                    WalkForwardFold("fold-1", **values)
        self.assertEqual(calls, [])

    def test_protocol_rejects_outer_mutation_during_fold_snapshot(self):
        class HostileProtocol(WalkForwardProtocol):
            __slots__ = ()

        fold = WalkForwardFold("fold-1", dt(1), dt(2), dt(3), timedelta(0))
        slot = WalkForwardProtocol.__dict__["folds"]
        validator_code = WalkForwardProtocol.__post_init__.__code__
        snapshot_code = _bounded_input_snapshot.__code__

        for mutation in ("runtime_class", "folds_slot"):
            target = {}
            replacement = (WalkForwardFold(
                "replacement", dt(1), dt(2), dt(3), timedelta(0)
            ),)

            def mutate_during_snapshot(frame, event, _arg):
                if frame.f_code is snapshot_code and event == "line":
                    caller = frame.f_back
                    if caller is not None and caller.f_code is validator_code:
                        instance = caller.f_locals["self"]
                        target["instance"] = instance
                        if mutation == "runtime_class":
                            object.__setattr__(instance, "__class__", HostileProtocol)
                        else:
                            slot.__set__(instance, replacement)
                        sys.settrace(None)
                        return None
                return mutate_during_snapshot

            sys.settrace(mutate_during_snapshot)
            try:
                with self.subTest(mutation=mutation), self.assertRaisesRegex(
                    WalkForwardError, "protocol changed during folds snapshot"
                ):
                    protocol(folds=(fold,))
            finally:
                sys.settrace(None)
                instance = target.get("instance")
                if instance is not None:
                    object.__setattr__(instance, "__class__", WalkForwardProtocol)
                    slot.__set__(instance, (fold,))

    def test_protocol_rejects_hostile_fold_subclasses_before_attribute_access(self):
        class HostileFold(WalkForwardFold):
            armed = False

            def __getattribute__(self, name):
                if type(self).armed:
                    raise AssertionError(
                        "caller-controlled fold attribute access must never execute"
                    )
                return object.__getattribute__(self, name)

        hostile = HostileFold(
            "hostile-fold", dt(1), dt(2), dt(3), timedelta(0)
        )
        HostileFold.armed = True
        with self.assertRaisesRegex(
            WalkForwardError,
            "folds must contain only exact WalkForwardFold values",
        ):
            protocol(folds=(hostile,))

    def test_protocol_reconstructs_mutated_exact_fold_before_using_fields(self):
        class HostileString(str):
            def strip(self, *args, **kwargs):
                raise AssertionError("caller-controlled fold string method must never execute")

        mutated = WalkForwardFold(
            "fold-1", dt(1), dt(2), dt(3), timedelta(0)
        )
        object.__setattr__(mutated, "fold_id", HostileString("fold-1"))
        with self.assertRaisesRegex(WalkForwardError, "fold_id must be non-empty"):
            protocol(folds=(mutated,))

    def test_protocol_pins_fold_slot_reads_after_runtime_class_reassignment(self):
        fold = WalkForwardFold("fold-1", dt(1), dt(2), dt(3), timedelta(0))
        hostile_reads = []

        class HostileFold(WalkForwardFold):
            __slots__ = ()

            def __getattribute__(self, name):
                if name in {
                    "fold_id", "training_cutoff", "oos_start", "oos_end", "embargo",
                }:
                    hostile_reads.append(name)
                    if name == "fold_id":
                        return "forged-fold"
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(WalkForwardProtocol.__post_init__)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if any(type(fold) is not WalkForwardFold" in line
        )
        validator_code = WalkForwardProtocol.__post_init__.__code__
        reassigned = {"value": False}

        def reassign_after_exact_type_guard(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(fold, "__class__", HostileFold)
                    return None
            return reassign_after_exact_type_guard

        sys.settrace(reassign_after_exact_type_guard)
        try:
            frozen = protocol(folds=(fold,))
        finally:
            sys.settrace(None)
            object.__setattr__(fold, "__class__", WalkForwardFold)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])
        self.assertEqual(frozen.folds[0].fold_id, "fold-1")

    def test_fold_constructor_pins_own_slots_after_runtime_class_reassignment(self):
        hostile_reads = []

        class HostileFold(WalkForwardFold):
            __slots__ = ()

            def __getattribute__(self, name):
                if name in {"fold_id", "training_cutoff", "oos_start", "oos_end", "embargo"}:
                    hostile_reads.append(name)
                    if name == "fold_id":
                        return "forged-fold"
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(WalkForwardFold.__post_init__)
        pin_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "values = _pinned_slot_values(self, WalkForwardFold" in line
        )
        validator_code = WalkForwardFold.__post_init__.__code__
        reassigned = {"value": False}
        instance = None

        def reassign_after_snapshot(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > pin_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(frame.f_locals["self"], "__class__", HostileFold)
                    return None
            return reassign_after_snapshot

        sys.settrace(reassign_after_snapshot)
        try:
            instance = WalkForwardFold("fold-1", dt(1), dt(2), dt(3), timedelta(0))
        finally:
            sys.settrace(None)
            if instance is not None:
                object.__setattr__(instance, "__class__", WalkForwardFold)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])
        self.assertEqual(instance.fold_id, "fold-1")

    def test_protocol_constructor_rejects_runtime_class_reassignment_after_slot_snapshot(self):
        hostile_reads = []

        class HostileProtocol(WalkForwardProtocol):
            __slots__ = ()

            def __getattribute__(self, name):
                if name in {
                    "experiment_id", "hypothesis", "dataset_id", "strategy_family",
                    "folds", "initial_cash", "fee_rate", "slippage_rate",
                    "min_training_observations", "min_oos_observations",
                    "max_quote_age", "require_executable",
                    "insufficient_liquidity_policy", "hypotheses_tested",
                }:
                    hostile_reads.append(name)
                    if name == "experiment_id":
                        return "forged-experiment"
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(WalkForwardProtocol.__post_init__)
        snapshot_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if ") = protocol_values" in line
        )
        validator_code = WalkForwardProtocol.__post_init__.__code__
        reassigned = {"value": False}
        target = {}

        def reassign_after_snapshot(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > snapshot_line and not reassigned["value"]:
                    reassigned["value"] = True
                    target["instance"] = frame.f_locals["self"]
                    sys.settrace(None)
                    object.__setattr__(target["instance"], "__class__", HostileProtocol)
                    return None
            return reassign_after_snapshot

        sys.settrace(reassign_after_snapshot)
        try:
            with self.assertRaisesRegex(
                WalkForwardError, "protocol changed during folds snapshot"
            ):
                protocol()
        finally:
            sys.settrace(None)
            instance = target.get("instance")
            if instance is not None:
                object.__setattr__(instance, "__class__", WalkForwardProtocol)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])


    def test_validated_protocol_pins_outer_slot_reads_after_runtime_class_reassignment(self):
        supplied = protocol()
        hostile_reads = []

        class HostileProtocol(WalkForwardProtocol):
            __slots__ = ()

            def __getattribute__(self, name):
                if name in {
                    "experiment_id", "hypothesis", "dataset_id", "strategy_family",
                    "folds", "initial_cash", "fee_rate", "slippage_rate",
                    "min_training_observations", "min_oos_observations",
                    "max_quote_age", "require_executable",
                    "insufficient_liquidity_policy", "hypotheses_tested",
                }:
                    hostile_reads.append(name)
                    if name == "experiment_id":
                        return "forged-experiment"
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(_validated_protocol)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(protocol) is not WalkForwardProtocol:" in line
        )
        validator_code = _validated_protocol.__code__
        reassigned = {"value": False}

        def reassign_after_exact_type_guard(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(supplied, "__class__", HostileProtocol)
                    return None
            return reassign_after_exact_type_guard

        sys.settrace(reassign_after_exact_type_guard)
        try:
            frozen = _validated_protocol(supplied)
        finally:
            sys.settrace(None)
            object.__setattr__(supplied, "__class__", WalkForwardProtocol)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])
        self.assertEqual(frozen.experiment_id, "wf-001")


    def test_observation_iterator_failures_are_normalized(self):
        class BrokenIterator:
            def __iter__(self):
                return self
            def __next__(self):
                raise RuntimeError("private iterator failure")

        with self.assertRaisesRegex(WalkForwardError, "observations iteration failed") as raised:
            run_walk_forward(
                protocol=protocol(), observations=BrokenIterator(),
                strategy_factory=lambda rows, fold: FixedStrategy(),
            )
        self.assertNotIn("private iterator failure", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)

    def test_observation_iterator_construction_failure_suppresses_private_context(self):
        class BrokenIterable:
            def __iter__(self):
                raise RuntimeError("private iterator-construction failure")

        with self.assertRaisesRegex(WalkForwardError, "observations must be iterable") as raised:
            run_walk_forward(
                protocol=protocol(), observations=BrokenIterable(),
                strategy_factory=lambda rows, fold: FixedStrategy(),
            )
        self.assertNotIn("private iterator-construction failure", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)

    def test_resolved_observations_fail_closed_before_training_or_oos_selection(self):
        callback_calls = []

        def fit(training, fold):
            callback_calls.append((training, fold))
            return FixedStrategy()

        cases = (
            ("training", [replace(obs(1), resolved=True), obs(2)]),
            ("OOS", [obs(1), replace(obs(2), resolved=True)]),
        )
        for partition, observations in cases:
            with self.subTest(partition=partition):
                callback_calls.clear()
                with self.assertRaisesRegex(
                    WalkForwardError,
                    "resolved observations lack point-in-time resolution availability",
                ):
                    run_walk_forward(
                        protocol=protocol(), observations=observations,
                        strategy_factory=fit,
                    )
                self.assertEqual(callback_calls, [])

    def test_training_callback_never_receives_oos_and_fold_reconciles(self):
        seen = []
        def fit(training, fold):
            seen.append((training, fold))
            self.assertTrue(all(row.observed_at <= fold.training_cutoff for row in training))
            return FixedStrategy()

        result = run_walk_forward(
            protocol=protocol(), observations=[obs(1), obs(2, "0.5")],
            strategy_factory=fit,
            resolutions=[Resolution("m1", "yes", dt(3), dt(3), D("1"), "r1", "fixture", "resolution-1")],
        )
        self.assertEqual(len(seen), 1)
        self.assertEqual([x.observed_at for x in seen[0][0]], [dt(1)])
        fold = result.folds[0]
        self.assertEqual((fold.training_observations, fold.oos_observations), (1, 1))
        self.assertEqual(result.execution_classification, "mark_based_exploratory")
        self.assertFalse(result.promotion_eligible)
        self.assertEqual(result.compounded_oos_return, D("0.00484900"))
        self.assertEqual(result.mean_fold_return, D("0.00484900"))
        self.assertTrue(fold.as_dict()["backtest"]["accounting_reconciled"])

    def test_walk_forward_aggregates_and_persists_independently_of_ambient_decimal_context(self):
        folds = (
            WalkForwardFold("fold-1", dt(1), dt(2), dt(3), timedelta(0)),
            WalkForwardFold("fold-2", dt(3), dt(4), dt(5), timedelta(0)),
        )
        frozen = protocol(
            folds=folds, fee_rate=D("0.001"), slippage_rate=D("0.002")
        )
        rows = [obs(1, "0.5"), obs(2, "0.4"), obs(3, "0.45"),
                obs(4, "0.3"), obs(5, "0.35")]
        expected = run_walk_forward(
            protocol=frozen, observations=rows,
            strategy_factory=lambda training, fold: FixedStrategy(),
        )

        # A caller's precision, rounding and exponent limits must not alter
        # the aggregate persisted values or make independent reload fail.
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with localcontext(Context(
                prec=5, rounding=ROUND_UP, Emin=-10, Emax=10
            )):
                actual = run_walk_forward(
                    protocol=frozen, observations=rows,
                    strategy_factory=lambda training, fold: FixedStrategy(),
                )
                self.assertEqual(actual, expected)
                self.assertTrue(store.save(frozen, actual))

            with localcontext(Context(
                prec=7, rounding=ROUND_DOWN, Emin=-20, Emax=20
            )):
                self.assertEqual(store.load(frozen.experiment_id)["result"], expected.as_dict())
                self.assertTrue(store.integrity_check())

    def test_strategy_factory_cannot_replace_protocol_slot_descriptors(self):
        original_hypothesis_slot = WalkForwardProtocol.__dict__["hypothesis"]
        getter_calls = []

        def replace_protocol_descriptor(_training, _fold):
            WalkForwardProtocol.hypothesis = property(
                lambda instance: getter_calls.append(instance) or "forged hypothesis"
            )
            return FixedStrategy()

        try:
            with self.assertRaisesRegex(WalkForwardError, "protocol slot descriptors changed"):
                run_walk_forward(
                    protocol=protocol(),
                    observations=[obs(1), obs(2)],
                    strategy_factory=replace_protocol_descriptor,
                )
            self.assertEqual(getter_calls, [])
        finally:
            WalkForwardProtocol.hypothesis = original_hypothesis_slot

    def test_strategy_factory_cannot_replace_fold_evaluation_slot_descriptors(self):
        original_slot = FoldEvaluation.__dict__["result_json"]
        getter_calls = []

        def replace_descriptor(_training, _fold):
            FoldEvaluation.result_json = property(
                lambda instance: getter_calls.append(instance) or "forged",
                lambda instance, value: None,
            )
            return FixedStrategy()

        try:
            with self.assertRaisesRegex(
                WalkForwardError, "FoldEvaluation slot descriptors changed"
            ):
                run_walk_forward(
                    protocol=protocol(), observations=[obs(1), obs(2)],
                    strategy_factory=replace_descriptor,
                )
            self.assertEqual(getter_calls, [])
        finally:
            FoldEvaluation.result_json = original_slot

    def test_strategy_factory_cannot_rebind_slot_helpers_before_result_serialization(self):
        original_descriptor = walk_forward_module._pinned_slot_descriptor
        original_values = walk_forward_module._pinned_slot_values
        hostile_calls = []

        def hostile_helper(*args, **kwargs):
            hostile_calls.append((args, kwargs))
            raise AssertionError("strategy callback helper replacement executed")

        def replace_helpers(_training, _fold):
            walk_forward_module._pinned_slot_descriptor = hostile_helper
            walk_forward_module._pinned_slot_values = hostile_helper
            return FixedStrategy()

        try:
            with self.assertRaisesRegex(
                WalkForwardError, "slot helper bindings changed"
            ):
                run_walk_forward(
                    protocol=protocol(), observations=[obs(1), obs(2)],
                    strategy_factory=replace_helpers,
                )
            self.assertEqual(hostile_calls, [])
        finally:
            walk_forward_module._pinned_slot_descriptor = original_descriptor
            walk_forward_module._pinned_slot_values = original_values

    def test_strategy_factory_helper_rebinding_fails_before_strategy_decision(self):
        original_descriptor = walk_forward_module._pinned_slot_descriptor
        original_values = walk_forward_module._pinned_slot_values
        hostile_calls = []
        decision_calls = []

        def hostile_helper(*args, **kwargs):
            hostile_calls.append((args, kwargs))
            raise AssertionError("rebound helper must not execute")

        class Strategy:
            def decide(self, context):
                decision_calls.append(context)
                return {"yes": D("1")}

        def replace_helpers(_training, _fold):
            walk_forward_module._pinned_slot_descriptor = hostile_helper
            walk_forward_module._pinned_slot_values = hostile_helper
            return Strategy()

        try:
            with self.assertRaisesRegex(
                WalkForwardError, "slot helper bindings changed"
            ):
                run_walk_forward(
                    protocol=protocol(), observations=[obs(1), obs(2)],
                    strategy_factory=replace_helpers,
                )
            self.assertEqual(decision_calls, [])
            self.assertEqual(hostile_calls, [])
        finally:
            walk_forward_module._pinned_slot_descriptor = original_descriptor
            walk_forward_module._pinned_slot_values = original_values

    def test_strategy_factory_cannot_mutate_pinned_slot_helper_defaults(self):
        original_defaults = walk_forward_module._pinned_slot_values.__defaults__
        hostile_calls = []

        def hostile_helper(*args, **kwargs):
            hostile_calls.append((args, kwargs))
            raise AssertionError("mutated helper default must not execute")

        def mutate_helper_defaults(_training, _fold):
            walk_forward_module._pinned_slot_values.__defaults__ = (
                hostile_helper, walk_forward_module._WALK_FORWARD_ERROR,
            )
            return FixedStrategy()

        try:
            with self.assertRaisesRegex(
                WalkForwardError, "slot helper bindings changed"
            ):
                run_walk_forward(
                    protocol=protocol(), observations=[obs(1), obs(2)],
                    strategy_factory=mutate_helper_defaults,
                )
            self.assertEqual(hostile_calls, [])
        finally:
            walk_forward_module._pinned_slot_values.__defaults__ = original_defaults

    def test_strategy_decide_cannot_rebind_pinned_slot_helpers(self):
        original_descriptor = walk_forward_module._pinned_slot_descriptor
        original_values = walk_forward_module._pinned_slot_values
        hostile_calls = []

        def hostile_helper(*args, **kwargs):
            hostile_calls.append((args, kwargs))
            raise AssertionError("rebound walk-forward helper must not execute")

        class RebindingStrategy:
            def decide(self, context):
                walk_forward_module._pinned_slot_descriptor = hostile_helper
                walk_forward_module._pinned_slot_values = hostile_helper
                return {"yes": D("1")}

        try:
            with self.assertRaisesRegex(
                WalkForwardError, "slot helper bindings changed"
            ):
                run_walk_forward(
                    protocol=protocol(), observations=[obs(1), obs(2)],
                    strategy_factory=lambda _training, _fold: RebindingStrategy(),
                )
            self.assertEqual(hostile_calls, [])
        finally:
            walk_forward_module._pinned_slot_descriptor = original_descriptor
            walk_forward_module._pinned_slot_values = original_values

    def test_strategy_factory_cannot_rebind_slot_helpers_to_execute_hostile_descriptor(self):
        original_slot = FoldEvaluation.__dict__["result_json"]
        original_descriptor = walk_forward_module._pinned_slot_descriptor
        original_values = walk_forward_module._pinned_slot_values
        hostile_calls = []

        def hostile_helper(*args, **kwargs):
            hostile_calls.append(("helper", args))
            raise AssertionError("strategy callback helper replacement executed")

        def replace_helpers_and_descriptor(_training, _fold):
            FoldEvaluation.result_json = property(
                lambda instance: hostile_calls.append(("getter", instance) or "{}"),
                lambda instance, value: hostile_calls.append(("setter", value)),
            )
            walk_forward_module._pinned_slot_descriptor = hostile_helper
            walk_forward_module._pinned_slot_values = hostile_helper
            return FixedStrategy()

        try:
            with self.assertRaisesRegex(
                WalkForwardError, "slot helper bindings changed"
            ):
                run_walk_forward(
                    protocol=protocol(), observations=[obs(1), obs(2)],
                    strategy_factory=replace_helpers_and_descriptor,
                )
            self.assertEqual(hostile_calls, [])
        finally:
            FoldEvaluation.result_json = original_slot
            walk_forward_module._pinned_slot_descriptor = original_descriptor
            walk_forward_module._pinned_slot_values = original_values

    def test_strategy_factory_cannot_rebind_walk_forward_error_class(self):
        original_error = walk_forward_module.WalkForwardError
        hostile_error_calls = []

        class HostileWalkForwardError(Exception):
            def __init__(self, *args, **kwargs):
                hostile_error_calls.append(args)
                super().__init__(*args, **kwargs)

        def rebind_error_class(_training, _fold):
            walk_forward_module.WalkForwardError = HostileWalkForwardError
            return FixedStrategy()

        try:
            with self.assertRaisesRegex(
                WalkForwardError, "walk-forward error class changed"
            ):
                run_walk_forward(
                    protocol=protocol(), observations=[obs(1), obs(2)],
                    strategy_factory=rebind_error_class,
                )
            self.assertEqual(hostile_error_calls, [])
        finally:
            walk_forward_module.WalkForwardError = original_error

    def test_strategy_decision_cannot_rebind_walk_forward_error_class(self):
        original_error = walk_forward_module.WalkForwardError
        hostile_error_calls = []

        class HostileWalkForwardError(Exception):
            def __init__(self, *args, **kwargs):
                hostile_error_calls.append(args)
                super().__init__(*args, **kwargs)

        class RebindingStrategy:
            def decide(self, context):
                walk_forward_module.WalkForwardError = HostileWalkForwardError
                return {"yes": D("1")}

        try:
            with self.assertRaisesRegex(
                WalkForwardError, "walk-forward error class changed"
            ):
                run_walk_forward(
                    protocol=protocol(), observations=[obs(1), obs(2)],
                    strategy_factory=lambda _training, _fold: RebindingStrategy(),
                )
            self.assertEqual(hostile_error_calls, [])
        finally:
            walk_forward_module.WalkForwardError = original_error

    def test_strategy_factory_cannot_rebind_descriptor_registry(self):
        original_registry = walk_forward_module._WALK_FORWARD_RECORD_SLOT_DESCRIPTORS
        descriptor_calls = []

        class HostileDescriptor:
            def __get__(self, instance, owner):
                descriptor_calls.append(("get", owner))
                return "forged"

            def __set__(self, instance, value):
                descriptor_calls.append(("set", value))

        hostile_descriptor = HostileDescriptor()

        def replace_registry(_training, _fold):
            walk_forward_module._WALK_FORWARD_RECORD_SLOT_DESCRIPTORS = {
                FoldEvaluation: {"result_json": hostile_descriptor},
            }
            return FixedStrategy()

        try:
            with self.assertRaisesRegex(
                WalkForwardError, "slot descriptor registry changed"
            ):
                run_walk_forward(
                    protocol=protocol(), observations=[obs(1), obs(2)],
                    strategy_factory=replace_registry,
                )
            self.assertEqual(descriptor_calls, [])
        finally:
            walk_forward_module._WALK_FORWARD_RECORD_SLOT_DESCRIPTORS = original_registry

    def test_strategy_factory_cannot_replace_walk_forward_result_slot_descriptors(self):
        original_slot = WalkForwardResult.__dict__["folds"]
        getter_calls = []

        def replace_descriptor(_training, _fold):
            WalkForwardResult.folds = property(
                lambda instance: getter_calls.append(instance) or (),
                lambda instance, value: None,
            )
            return FixedStrategy()

        try:
            with self.assertRaisesRegex(
                WalkForwardError, "WalkForwardResult slot descriptors changed"
            ):
                run_walk_forward(
                    protocol=protocol(), observations=[obs(1), obs(2)],
                    strategy_factory=replace_descriptor,
                )
            self.assertEqual(getter_calls, [])
        finally:
            WalkForwardResult.folds = original_slot

    def test_strategy_factory_cannot_mutate_validated_protocol_fold(self):
        frozen = protocol()
        expected = run_walk_forward(
            protocol=frozen, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )

        def mutate_callback_fold(_training, callback_fold):
            # A callback can deliberately bypass frozen-dataclass protections.
            # Its copy must not be the fold used for evaluation or provenance.
            object.__setattr__(callback_fold, "fold_id", "tampered-fold")
            return FixedStrategy()

        actual = run_walk_forward(
            protocol=frozen, observations=[obs(1), obs(2)],
            strategy_factory=mutate_callback_fold,
        )
        self.assertEqual(actual.protocol_sha256, expected.protocol_sha256)
        self.assertEqual(actual.folds[0].fold_id, "fold-1")
        self.assertEqual(frozen.folds[0].fold_id, "fold-1")

    def test_strategy_factory_cannot_mutate_caller_owned_execution_inputs(self):
        quote = ExecutionQuote(
            "m1", "yes", dt(2), dt(2), D("0.4"), D("0.5"),
            D("10"), D("10"), "fixture", "quote-1",
        )
        resolution = Resolution(
            "m1", "yes", dt(10), dt(10), D("1"), "r1", "fixture", "resolution-1",
        )
        config = BacktestConfig(D("100"), D("0.01"), D("0.02"))
        quotes = [quote]
        resolutions = [resolution]

        def mutate_caller_inputs(_training, _fold):
            object.__setattr__(quote, "ask", D("0.99"))
            object.__setattr__(resolution, "resolved_at", dt(1))
            object.__setattr__(config, "fee_rate", D("0.5"))
            quotes.clear()
            resolutions.clear()
            return FixedStrategy()

        result = run_walk_forward(
            protocol=protocol(),
            observations=[obs(1), obs(2)],
            strategy_factory=mutate_caller_inputs,
            backtest_config=config,
            quotes=quotes,
            resolutions=resolutions,
        )
        backtest = result.folds[0].as_dict()["backtest"]
        self.assertEqual(backtest["fills"][0]["price"], "0.5")
        self.assertEqual(backtest["assumptions"]["fee_rate"], "0.01")

    def test_strategy_factory_cannot_mutate_rows_reused_by_later_folds(self):
        folds = (
            WalkForwardFold("fold-1", dt(1), dt(2), dt(3)),
            WalkForwardFold("fold-2", dt(3), dt(4), dt(5)),
        )
        later_training = []

        def mutate_first_fold(training, fold):
            if fold.fold_id == "fold-1":
                self.assertEqual(training[0].price, D("0.5"))
                # Frozen dataclasses are not an isolation boundary.
                object.__setattr__(training[0], "price", D("0.99"))
            else:
                later_training.extend(training)
            return FixedStrategy()

        run_walk_forward(
            protocol=protocol(folds=folds),
            observations=[obs(1), obs(2), obs(3), obs(4)],
            strategy_factory=mutate_first_fold,
        )

        first_row_in_later_fold = next(row for row in later_training if row.observed_at == dt(1))
        self.assertEqual(first_row_in_later_fold.price, D("0.5"))

    def test_late_arriving_training_row_is_excluded_and_minimum_gate_fails(self):
        with self.assertRaisesRegex(WalkForwardError, "insufficient training"):
            run_walk_forward(
                protocol=protocol(),
                observations=[obs(1, available_day=2), obs(2)],
                strategy_factory=lambda rows, fold: FixedStrategy(),
            )

    def test_post_resolution_training_rows_are_excluded_from_fit(self):
        fold = WalkForwardFold("fold-1", dt(2), dt(3), dt(4), timedelta(0))
        seen = []
        class NoOpStrategy:
            def decide(self, context):
                return {}
        def fit(training, fold):
            seen.extend(training)
            return NoOpStrategy()
        result = run_walk_forward(
            protocol=protocol(folds=(fold,), min_training_observations=2),
            observations=[
                replace(obs(1), resolved=True),
                replace(obs(2, "0.9"), resolved=True),
                obs(2, "0.4", token="no"), obs(3, "0.3", token="no"),
            ],
            strategy_factory=fit,
            resolutions=[Resolution(
                "m1", "yes", dt(2), dt(5), D("1"), "training-resolution",
                "fixture", "resolution-training",
            )],
        )
        self.assertEqual([(row.token_id, row.observed_at) for row in seen],
                         [("yes", dt(1)), ("no", dt(2))])
        self.assertTrue(all(row.resolved is False for row in seen))
        self.assertEqual(result.folds[0].training_observations, 2)

    def test_oos_callbacks_never_receive_snapshot_resolution_flags(self):
        fold = WalkForwardFold("fold-1", dt(1), dt(2), dt(3), timedelta(0))
        seen = []

        class ObserveStrategy:
            def decide(self, context):
                seen.extend(row.resolved for row in context.observations)
                return {}

        run_walk_forward(
            protocol=protocol(folds=(fold,)),
            observations=[obs(1), replace(obs(2), resolved=True)],
            strategy_factory=lambda rows, spec: ObserveStrategy(),
            resolutions=[Resolution(
                "m1", "yes", dt(3), dt(4), D("1"), "late-resolution",
                "fixture", "late-resolution-hash",
            )],
        )
        self.assertTrue(seen)
        self.assertTrue(all(value is False for value in seen))

    def test_late_arriving_oos_row_is_not_visible_until_available(self):
        decision_times = []
        class ObserveStrategy:
            def decide(self, context):
                decision_times.append(context.decision_at)
                return {}
        result = run_walk_forward(
            protocol=protocol(), observations=[obs(1), obs(2, available_day=3)],
            strategy_factory=lambda rows, fold: ObserveStrategy(),
        )
        self.assertEqual(decision_times, [dt(3)])
        self.assertEqual(result.folds[0].oos_late_arrivals, 1)

    def test_resolution_identity_is_validated_before_strategy_fitting(self):
        fold = WalkForwardFold("fold-1", dt(3), dt(4), dt(5))
        seen = []
        mismatched_resolution = Resolution(
            "different-market", "yes", dt(2), dt(3), D("1"),
            "wrong-market-resolution", "fixture", "wrong-market-hash",
        )
        with self.assertRaisesRegex(WalkForwardError, "unknown or conflicting token identity"):
            run_walk_forward(
                protocol=protocol(folds=(fold,)),
                observations=[obs(1), obs(2), obs(4)],
                strategy_factory=lambda rows, spec: seen.append(rows) or FixedStrategy(),
                resolutions=[mismatched_resolution],
            )
        # The invalid resolution must not be allowed to change the training
        # sample before the backtest engine eventually rejects it.
        self.assertEqual(seen, [])

    def test_resolution_before_oos_window_excludes_post_resolution_oos_observations(self):
        training_row = replace(
            obs(1), observed_at=dt(1) - timedelta(hours=1),
            available_at=dt(1) - timedelta(hours=1),
        )
        strategies = []
        def fit(rows, fold):
            strategies.append(rows)
            return FixedStrategy()
        with self.assertRaisesRegex(
            WalkForwardError, "insufficient OOS observations after excluding post-resolution rows"
        ):
            run_walk_forward(
                protocol=protocol(), observations=[training_row, obs(2)],
                strategy_factory=fit,
                resolutions=[Resolution(
                    "m1", "yes", dt(1), dt(1), D("0"),
                    "resolved-before-oos", "fixture", "resolution-pre",
                )],
            )
        self.assertEqual(strategies, [])

    def test_resolution_unavailable_after_oos_cutoff_still_locks_execution_without_settling(self):
        class SellOnLastDecision:
            def decide(self, context):
                if context.decision_at == dt(2):
                    return {"yes": D("1")}
                if context.decision_at == dt(3):
                    return {"yes": D("0")}
                return {}
        result = run_walk_forward(
            protocol=protocol(),
            observations=[
                obs(1), obs(2), obs(3, "0.9"),
                obs(3, "0.4", token="no"),
            ],
            strategy_factory=lambda rows, fold: SellOnLastDecision(),
            resolutions=[Resolution(
                "m1", "yes", dt(3), dt(4), D("1"), "late-resolution",
                "fixture", "resolution-late",
            )],
        )
        backtest = result.folds[0].as_dict()["backtest"]
        self.assertEqual(backtest["equity_curve"][-1]["timestamp"], dt(3).isoformat())
        self.assertEqual(backtest["settled_inventory"], {})
        self.assertEqual(backtest["unresolved_inventory"], {"yes": "1"})
        self.assertEqual(backtest["unfilled_orders"], [])
        self.assertNotIn("execution_unavailable", repr(backtest))
        self.assertEqual(backtest["fills"][0]["side"], "buy")

    def test_insufficient_oos_history_fails_closed(self):
        with self.assertRaisesRegex(WalkForwardError, "insufficient OOS"):
            run_walk_forward(
                protocol=protocol(), observations=[obs(1)],
                strategy_factory=lambda rows, fold: FixedStrategy(),
            )

    def test_protocol_fold_generator_is_bounded_before_materialization(self):
        consumed = []
        fold = WalkForwardFold("fold-1", dt(1), dt(2), dt(3))

        def unbounded():
            while True:
                consumed.append(len(consumed))
                yield fold

        with patch("paper_factory.walk_forward.MAX_RESEARCH_OBSERVATIONS", 2):
            with self.assertRaisesRegex(
                WalkForwardError, "folds exceeds supported input budget"
            ):
                protocol(folds=unbounded())
        self.assertEqual(len(consumed), 3)

    def test_protocol_fold_iterator_cannot_widen_snapshot_budget(self):
        consumed = []
        fold = WalkForwardFold("fold-1", dt(1), dt(2), dt(3))

        def widening():
            consumed.append("first")
            yield fold
            # This is untrusted iterator code executing between next() calls.
            walk_forward_module.MAX_RESEARCH_OBSERVATIONS = 100
            consumed.append("second")
            yield fold
            consumed.append("third")
            yield fold

        with patch("paper_factory.walk_forward.MAX_RESEARCH_OBSERVATIONS", 1):
            with self.assertRaisesRegex(
                WalkForwardError,
                r"folds exceeds supported input budget \(1\)",
            ):
                protocol(folds=widening())
        self.assertEqual(consumed, ["first", "second"])

    def test_protocol_fold_iterator_cannot_widen_scalar_budgets(self):
        fold = WalkForwardFold("fold-1", dt(1), dt(2), dt(3))

        def widening():
            yield fold
            # The callback runs when snapshotting asks for the terminal item.
            walk_forward_module.MAX_RESEARCH_OBSERVATIONS = 100
            walk_forward_module.MAX_WALK_FORWARD_HYPOTHESES = 100

        cases = (
            ("min_training_observations", 2, "observation budget"),
            ("hypotheses_tested", 2, "hypothesis-family budget"),
        )
        for field, value, message in cases:
            with self.subTest(field=field), patch(
                "paper_factory.walk_forward.MAX_RESEARCH_OBSERVATIONS", 1
            ), patch(
                "paper_factory.walk_forward.MAX_WALK_FORWARD_HYPOTHESES", 1
            ):
                with self.assertRaisesRegex(WalkForwardError, message):
                    protocol(folds=widening(), **{field: value})

    def test_protocol_fold_iterator_failures_are_normalized_without_context(self):
        class BrokenIterable:
            def __iter__(self):
                raise RuntimeError("private fold construction failure")

        class BrokenIterator:
            def __iter__(self):
                return self

            def __next__(self):
                raise RuntimeError("private fold advancement failure")

        for supplied, message in (
            (BrokenIterable(), "folds must be iterable"),
            (BrokenIterator(), "folds iteration failed"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(WalkForwardError, message) as caught:
                    protocol(folds=supplied)
                self.assertIsNone(caught.exception.__cause__)
                self.assertTrue(caught.exception.__suppress_context__)

    def test_mutated_protocol_fold_generator_is_bounded_before_revalidation(self):
        frozen = protocol()
        consumed = []
        fold = frozen.folds[0]

        def unbounded():
            while True:
                consumed.append(len(consumed))
                yield fold

        object.__setattr__(frozen, "folds", unbounded())
        with patch("paper_factory.walk_forward.MAX_RESEARCH_OBSERVATIONS", 2):
            with self.assertRaisesRegex(
                WalkForwardError, "protocol folds exceeds supported input budget"
            ):
                run_walk_forward(
                    protocol=frozen, observations=[obs(1), obs(2)],
                    strategy_factory=lambda rows, spec: FixedStrategy(),
                )
        self.assertEqual(len(consumed), 3)

    def test_protocol_freezes_caller_owned_fold_list(self):
        original = WalkForwardFold("fold-1", dt(1), dt(2), dt(3))
        supplied = [original]
        frozen = protocol(folds=supplied)
        supplied.append(WalkForwardFold("fold-2", dt(3), dt(4), dt(5)))
        self.assertIsInstance(frozen.folds, tuple)
        self.assertEqual(frozen.folds, (original,))

    def test_mutated_nested_fold_is_revalidated_before_strategy_fitting(self):
        fold = WalkForwardFold("fold-1", dt(1), dt(2), dt(3))
        frozen = protocol(folds=(fold,))
        # Frozen dataclasses are not a security boundary against reconstructed
        # or deliberately altered persisted objects.
        object.__setattr__(fold, "oos_start", dt(1))
        # Protocol construction now detaches nested folds from caller-owned
        # instances; mutate the protocol's own copy to exercise its runtime
        # revalidation boundary.
        self.assertEqual(frozen.folds[0].oos_start, dt(2))
        object.__setattr__(frozen.folds[0], "oos_start", dt(1))
        fitted = []
        with self.assertRaisesRegex(WalkForwardError, "chronological"):
            run_walk_forward(
                protocol=frozen, observations=[obs(1), obs(2)],
                strategy_factory=lambda rows, spec: fitted.append(spec) or FixedStrategy(),
            )
        self.assertEqual(fitted, [])

    def test_mutated_protocol_scalar_is_revalidated_before_fitting(self):
        frozen = protocol()
        object.__setattr__(frozen, "initial_cash", D("0"))
        fitted = []
        with self.assertRaisesRegex(WalkForwardError, "initial_cash"):
            run_walk_forward(
                protocol=frozen, observations=[obs(1), obs(2)],
                strategy_factory=lambda rows, spec: fitted.append(spec) or FixedStrategy(),
            )
        self.assertEqual(fitted, [])

    def test_store_revalidates_mutated_nested_fold_before_persistence(self):
        fold = WalkForwardFold("fold-1", dt(1), dt(2), dt(3))
        frozen = protocol(folds=(fold,))
        result = run_walk_forward(
            protocol=frozen, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, spec: FixedStrategy(),
        )
        object.__setattr__(fold, "oos_end", dt(1))
        self.assertEqual(frozen.folds[0].oos_end, dt(3))
        object.__setattr__(frozen.folds[0], "oos_end", dt(1))
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with self.assertRaisesRegex(WalkForwardError, "chronological"):
                store.save(frozen, result)
            self.assertIsNone(store.load(frozen.experiment_id))

    def test_walk_forward_rejects_hostile_datetime_and_timedelta_subclasses(self):
        class HostileDateTime(datetime):
            def __lt__(self, other):
                return False

            def __le__(self, other):
                return False

            def __gt__(self, other):
                return True

            def __ge__(self, other):
                return True

        class HostileTimedelta(timedelta):
            def __lt__(self, other):
                return False

        hostile_stamp = HostileDateTime(2026, 1, 2, tzinfo=UTC)
        with self.assertRaisesRegex(WalkForwardError, "timezone-aware"):
            WalkForwardFold(
                "hostile", hostile_stamp, dt(2), dt(3), timedelta(0)
            )

        hostile_embargo = HostileTimedelta(seconds=-1)
        with self.assertRaisesRegex(WalkForwardError, "nonnegative timedelta"):
            WalkForwardFold(
                "hostile", dt(1), dt(2), dt(3), hostile_embargo
            )

        hostile_age = HostileTimedelta(seconds=-1)
        with self.assertRaisesRegex(WalkForwardError, "max_quote_age"):
            protocol(max_quote_age=hostile_age)


    def test_walk_forward_result_serialization_revalidates_mutated_outer_fields(self):
        class HostileString(str):
            def strip(self):
                raise AssertionError("caller-controlled string method must never execute")

        calls = []

        class HostileDecimal(Decimal):
            def is_finite(self):
                calls.append("is_finite")
                raise AssertionError("caller-controlled Decimal method must never execute")

            def __str__(self):
                calls.append("str")
                raise AssertionError("caller-controlled Decimal serialization must never execute")

        def fresh_result():
            return run_walk_forward(
                protocol=protocol(), observations=[obs(1), obs(2)],
                strategy_factory=lambda rows, fold: FixedStrategy(),
            )

        cases = (
            ("experiment_id", HostileString("wf-001"), "experiment_id"),
            ("protocol_sha256", "not-a-digest", "protocol_sha256"),
            ("hypotheses_tested", True, "hypotheses_tested"),
            ("hypotheses_tested", MAX_WALK_FORWARD_HYPOTHESES + 1, "hypotheses_tested"),
            ("compounded_oos_return", Decimal("1e1001"), "compounded_oos_return"),
            ("mean_fold_return", Decimal("1e-1001"), "mean_fold_return"),
            ("mean_fold_return", Decimal("1" * 129), "mean_fold_return"),
            ("compounded_oos_return", HostileDecimal("0"), "compounded_oos_return"),
            ("execution_classification", HostileString("valid"), "execution_classification"),
            ("promotion_eligible", True, "promotion eligibility"),
            ("folds", [], "result folds"),
        )
        for field, value, message in cases:
            with self.subTest(field=field):
                result = fresh_result()
                object.__setattr__(result, field, value)
                with self.assertRaisesRegex(WalkForwardError, message):
                    result.to_json()
        self.assertEqual(calls, [])

    def test_walk_forward_result_rejects_fold_counts_above_observation_budget(self):
        result = run_walk_forward(
            protocol=protocol(), observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        oversized = replace(
            result.folds[0], training_observations=MAX_RESEARCH_OBSERVATIONS + 1
        )
        corrupted = replace(result, folds=(oversized,))
        with self.assertRaisesRegex(WalkForwardError, "observation budget"):
            corrupted.to_json()

    def test_walk_forward_result_detaches_and_revalidates_nested_fold_evaluations(self):
        class HostileDateTime(datetime):
            def isoformat(self, *args, **kwargs):
                raise AssertionError("caller-controlled timestamp serialization must never execute")

        frozen = protocol()
        original = run_walk_forward(
            protocol=frozen, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        detached = replace(original, folds=original.folds)
        self.assertIsNot(detached.folds[0], original.folds[0])

        # Mutating the caller-owned evaluation after result construction cannot
        # alter the detached result snapshot.
        object.__setattr__(
            original.folds[0], "oos_min_observed_at",
            HostileDateTime(2026, 1, 2, tzinfo=UTC),
        )
        self.assertIn('"fold_id":"fold-1"', detached.to_json())

        # Mutating the result's own nested record is detected at serialization
        # before a hostile datetime override can execute.
        object.__setattr__(
            detached.folds[0], "oos_min_observed_at",
            HostileDateTime(2026, 1, 2, tzinfo=UTC),
        )
        with self.assertRaisesRegex(WalkForwardError, "result timestamps must be timezone-aware"):
            detached.to_json()

    def test_walk_forward_result_rejects_hostile_tzinfo_without_invoking_it(self):
        class HostileTimezone(tzinfo):
            def utcoffset(self, value):
                raise AssertionError("caller-controlled tzinfo callback must never execute")

            def dst(self, value):
                raise AssertionError("caller-controlled tzinfo callback must never execute")

        original = run_walk_forward(
            protocol=protocol(), observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        object.__setattr__(
            original.folds[0], "oos_min_observed_at",
            datetime(2026, 1, 2, tzinfo=HostileTimezone()),
        )
        with self.assertRaisesRegex(
            WalkForwardError, "result timestamps must be timezone-aware"
        ):
            original.to_json()

    def test_store_rejects_hostile_tzinfo_without_invoking_callback(self):
        calls = []

        class HostileTimezone(tzinfo):
            def utcoffset(self, value):
                calls.append("utcoffset")
                raise AssertionError("caller-controlled timezone callback must never execute")

            def dst(self, value):
                calls.append("dst")
                raise AssertionError("caller-controlled timezone callback must never execute")

        frozen = protocol()
        result = run_walk_forward(
            protocol=frozen, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        object.__setattr__(
            result.folds[0], "oos_min_observed_at",
            datetime(2026, 1, 2, tzinfo=HostileTimezone()),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with self.assertRaisesRegex(
                WalkForwardError, "result timestamps must be timezone-aware"
            ):
                store.save(frozen, result)
            self.assertEqual(calls, [])
            self.assertIsNone(store.load(frozen.experiment_id))


    def test_store_rejects_hostile_fold_result_timestamp_subclass(self):
        class HostileDateTime(datetime):
            def utcoffset(self):
                raise RuntimeError("untrusted timestamp override")

        frozen = protocol()
        result = run_walk_forward(
            protocol=frozen, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        object.__setattr__(
            result.folds[0], "oos_min_observed_at",
            HostileDateTime(2026, 1, 2, tzinfo=UTC),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with self.assertRaisesRegex(WalkForwardError, "result timestamps must be timezone-aware"):
                store.save(frozen, result)
            self.assertIsNone(store.load(frozen.experiment_id))


    def test_protocol_rejects_hostile_decimal_subclasses_before_overrides(self):
        class HostileDecimal(Decimal):
            def is_finite(self):
                raise AssertionError("caller-controlled is_finite must never execute")

            def __lt__(self, other):
                raise AssertionError("caller-controlled comparison must never execute")

            def __le__(self, other):
                raise AssertionError("caller-controlled comparison must never execute")

            def __gt__(self, other):
                raise AssertionError("caller-controlled comparison must never execute")

            def __ge__(self, other):
                raise AssertionError("caller-controlled comparison must never execute")

        cases = (
            ("initial_cash", HostileDecimal("100"), "positive exact Decimal"),
            ("fee_rate", HostileDecimal("0.01"), "exact Decimal"),
            ("slippage_rate", HostileDecimal("0.02"), "exact Decimal"),
        )
        for field, hostile_value, message in cases:
            with self.subTest(field=field):
                with self.assertRaisesRegex(WalkForwardError, message):
                    protocol(**{field: hostile_value})


    def test_protocol_rejects_non_fold_entries(self):
        with self.assertRaisesRegex(WalkForwardError, "only exact WalkForwardFold"):
            protocol(folds=[object()])

    def test_oos_folds_must_not_overlap(self):
        folds = (
            WalkForwardFold("a", dt(1), dt(2), dt(4)),
            WalkForwardFold("b", dt(3), dt(4), dt(5)),
        )
        with self.assertRaisesRegex(WalkForwardError, "overlap"):
            protocol(folds=folds)

    def test_embargo_boundary_is_enforced(self):
        with self.assertRaisesRegex(WalkForwardError, "embargo"):
            WalkForwardFold("bad", dt(1), dt(2), dt(3), timedelta(days=2))

    def test_protocol_rejects_non_decimal_costs_and_boolean_sample_counts(self):
        with self.assertRaisesRegex(WalkForwardError, "fee_rate"):
            protocol(fee_rate=0.01)
        with self.assertRaisesRegex(WalkForwardError, "positive integer"):
            protocol(min_oos_observations=True)

    def test_protocol_bounds_observation_and_hypothesis_counts(self):
        accepted = protocol(
            min_training_observations=MAX_RESEARCH_OBSERVATIONS,
            min_oos_observations=MAX_RESEARCH_OBSERVATIONS,
            hypotheses_tested=MAX_WALK_FORWARD_HYPOTHESES,
        )
        self.assertEqual(accepted.hypotheses_tested, MAX_WALK_FORWARD_HYPOTHESES)
        for field in ("min_training_observations", "min_oos_observations"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(WalkForwardError, "observation budget"):
                    protocol(**{field: MAX_RESEARCH_OBSERVATIONS + 1})
        with self.assertRaisesRegex(WalkForwardError, "hypothesis-family budget"):
            protocol(hypotheses_tested=MAX_WALK_FORWARD_HYPOTHESES + 1)

    def test_hypothesis_count_serialization_survives_minimum_integer_digit_limit(self):
        previous_limit = sys.get_int_max_str_digits()
        sys.set_int_max_str_digits(640)
        try:
            result = run_walk_forward(
                protocol=protocol(hypotheses_tested=MAX_WALK_FORWARD_HYPOTHESES),
                observations=[obs(1), obs(2)],
                strategy_factory=lambda rows, fold: FixedStrategy(),
            )
            self.assertIn(
                f'"hypotheses_tested":{MAX_WALK_FORWARD_HYPOTHESES}',
                result.to_json(),
            )
            with self.assertRaisesRegex(WalkForwardError, "hypothesis-family budget"):
                protocol(hypotheses_tested=MAX_WALK_FORWARD_HYPOTHESES + 1)
        finally:
            sys.set_int_max_str_digits(previous_limit)

    def test_backtest_configuration_rejects_hostile_subclasses_before_callbacks(self):
        class HostileBacktestConfig(BacktestConfig):
            armed = False

            def __getattribute__(self, name):
                if type(self).armed:
                    raise AssertionError(
                        "caller-controlled config attribute access must never execute"
                    )
                return object.__getattribute__(self, name)

            def __bool__(self):
                raise AssertionError(
                    "caller-controlled config truthiness must never execute"
                )

        hostile = HostileBacktestConfig(D("100"), D("0.01"), D("0.02"))
        HostileBacktestConfig.armed = True
        with self.assertRaisesRegex(
            WalkForwardError,
            "backtest_config must be an exact BacktestConfig instance",
        ):
            run_walk_forward(
                protocol=protocol(), observations=[obs(1), obs(2)],
                strategy_factory=lambda rows, fold: FixedStrategy(),
                backtest_config=hostile,
            )

    def test_backtest_configuration_cannot_override_frozen_assumptions(self):
        with self.assertRaisesRegex(WalkForwardError, "match frozen protocol"):
            run_walk_forward(
                protocol=protocol(), observations=[obs(1), obs(2)],
                strategy_factory=lambda rows, fold: FixedStrategy(),
                backtest_config=BacktestConfig(D("100"), D("0.02"), D("0.02")),
            )

    def test_backtest_configuration_cannot_override_quote_freshness(self):
        with self.assertRaisesRegex(WalkForwardError, "assumptions must match"):
            run_walk_forward(
                protocol=protocol(),
                observations=[obs(1), obs(2)],
                strategy_factory=lambda rows, fold: FixedStrategy(),
                backtest_config=BacktestConfig(
                    D("100"), D("0.01"), D("0.02"),
                    max_quote_age=timedelta(seconds=1),
                ),
            )

    def test_backtest_configuration_cannot_override_executable_evidence_gate(self):
        with self.assertRaisesRegex(WalkForwardError, "assumptions must match"):
            run_walk_forward(
                protocol=protocol(),
                observations=[obs(1), obs(2)],
                strategy_factory=lambda rows, fold: FixedStrategy(),
                backtest_config=BacktestConfig(
                    D("100"), D("0.01"), D("0.02"),
                    require_executable=True,
                ),
            )

    def test_liquidity_policy_is_part_of_frozen_protocol_identity(self):
        from paper_factory.walk_forward import protocol_dict
        reject = protocol()
        partial = protocol(insufficient_liquidity_policy="partial")
        self.assertNotEqual(protocol_dict(reject), protocol_dict(partial))
        self.assertEqual(protocol_dict(reject)["schema_version"], 2)

    def test_backtest_configuration_cannot_override_liquidity_policy(self):
        with self.assertRaisesRegex(WalkForwardError, "assumptions must match"):
            run_walk_forward(
                protocol=protocol(),
                observations=[obs(1), obs(2)],
                strategy_factory=lambda rows, fold: FixedStrategy(),
                backtest_config=BacktestConfig(
                    D("100"), D("0.01"), D("0.02"),
                    insufficient_liquidity_policy="partial",
                ),
            )

    def test_protocol_rejects_invalid_liquidity_policy(self):
        for invalid in (None, [], "silently-fill"):
            with self.subTest(invalid=invalid):
                with self.assertRaisesRegex(WalkForwardError, "insufficient_liquidity_policy"):
                    protocol(insufficient_liquidity_policy=invalid)

    def test_store_rejects_duplicate_nested_backtest_json_keys_before_normalizing(self):
        frozen = protocol()
        result = run_walk_forward(
            protocol=frozen, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        original = result.folds[0].result_json
        # The duplicate key is hash-consistent at the enclosing experiment
        # layer after serialization, but Python's default decoder would silently
        # discard the first value and preserve only the last one.
        ambiguous = original.replace(
            '"net_return":', '"net_return":"-0.5","net_return":', 1
        )
        self.assertNotEqual(ambiguous, original)
        tampered_fold = replace(result.folds[0], result_json=ambiguous)
        tampered_result = replace(result, folds=(tampered_fold,))

        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with self.assertRaisesRegex(
                WalkForwardError, "duplicate JSON object keys"
            ):
                store.save(frozen, tampered_result)
            self.assertIsNone(store.load(frozen.experiment_id))
            with self.assertRaisesRegex(
                WalkForwardError, "duplicate JSON object keys"
            ):
                tampered_result.to_json()

    def test_store_rejects_nested_backtest_assumptions_detached_from_protocol(self):
        class NoTradeStrategy:
            def decide(self, context):
                return {}

        frozen = protocol()
        result = run_walk_forward(
            protocol=frozen,
            observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: NoTradeStrategy(),
        )
        self.assertEqual(result.folds[0].as_dict()["backtest"]["fills"], [])

        altered_assumptions = {
            "initial_cash": "101",
            "fee_rate": "0.5",
            "slippage_rate": "0.5",
            "max_quote_age_seconds": "1",
            "insufficient_liquidity_policy": "partial",
            "require_executable": "true",
        }
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            for field, altered_value in altered_assumptions.items():
                with self.subTest(field=field):
                    nested = json.loads(result.folds[0].result_json)
                    nested["assumptions"][field] = altered_value
                    tampered_fold = replace(
                        result.folds[0],
                        result_json=json.dumps(
                            nested, sort_keys=True, separators=(",", ":"), ensure_ascii=False
                        ),
                    )
                    tampered_result = replace(result, folds=(tampered_fold,))
                    with self.assertRaisesRegex(
                        WalkForwardError,
                        "backtest assumptions do not match frozen protocol",
                    ):
                        store.save(frozen, tampered_result)
                    self.assertIsNone(store.load(frozen.experiment_id))

    def test_identical_replay_is_byte_identical_and_store_is_idempotent(self):
        p = protocol()
        kwargs = dict(protocol=p, observations=[obs(1), obs(2)],
                      strategy_factory=lambda rows, fold: FixedStrategy())
        first = run_walk_forward(**kwargs)
        second = run_walk_forward(**kwargs)
        self.assertEqual(first.to_json(), second.to_json())
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            self.assertTrue(store.save(p, first))
            self.assertFalse(store.save(p, second))
            loaded = store.load(p.experiment_id)
            self.assertEqual(loaded["result"], first.as_dict())
            self.assertTrue(store.integrity_check())

    def test_concurrent_identical_retries_are_serialized_and_idempotent(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            barrier = Barrier(8)

            def save_after_barrier(_):
                barrier.wait(timeout=10)
                return store.save(p, result)

            with ThreadPoolExecutor(max_workers=8) as pool:
                outcomes = list(pool.map(save_after_barrier, range(8)))

            self.assertEqual(outcomes.count(True), 1)
            self.assertEqual(outcomes.count(False), 7)
            loaded = store.load(p.experiment_id)
            self.assertEqual(loaded["result"], result.as_dict())
            self.assertTrue(store.integrity_check())

    def test_conflicting_retry_cannot_overwrite_prior_experiment(self):
        p = protocol()
        first = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        changed = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2, "0.7")],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            store.save(p, first)
            with self.assertRaisesRegex(WalkForwardError, "immutable experiment conflict"):
                store.save(p, changed)

    def test_store_connection_context_closes_connection(self):
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with store._connect() as db:
                self.assertEqual(db.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            with self.assertRaises(sqlite3.ProgrammingError):
                db.execute("SELECT 1")

    def test_store_round_trips_settlement_accounting_fields(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
            resolutions=[Resolution(
                "m1", "yes", dt(3), dt(3), D("1"), "settlement-r1",
                "fixture", "settlement-hash",
            )],
        )
        expected_backtest = result.folds[0].as_dict()["backtest"]
        self.assertEqual(expected_backtest["schema_version"], 4)
        self.assertEqual(D(expected_backtest["settlement_cash"]), D("1"))
        self.assertEqual(D(expected_backtest["settlement_realized_pnl"]), D("0.49"))
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            self.assertTrue(store.save(p, result))
            loaded = store.load(p.experiment_id)
            actual_backtest = loaded["result"]["folds"][0]["backtest"]
            self.assertEqual(actual_backtest, expected_backtest)
            self.assertEqual(D(actual_backtest["settlement_cash"]), D("1"))
            self.assertEqual(D(actual_backtest["settlement_realized_pnl"]), D("0.49"))
            self.assertTrue(store.integrity_check())

    def test_store_round_trips_quote_bound_fill_evidence_and_rejects_tampering(self):
        p = protocol()
        executable_quote = ExecutionQuote(
            "m1", "yes", dt(2), dt(2), D("0.4"), D("0.5"),
            D("10"), D("10"), "fixture", "quote-evidence-hash",
        )
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
            quotes=[executable_quote],
        )
        expected_backtest = result.folds[0].as_dict()["backtest"]
        self.assertEqual(expected_backtest["schema_version"], 4)
        fill_evidence = expected_backtest["fills"][0]["execution_quote"]
        self.assertEqual(fill_evidence["source_hash"], "quote-evidence-hash")
        self.assertEqual(fill_evidence["market_id"], "m1")
        self.assertEqual(fill_evidence["token_id"], "yes")
        self.assertEqual(fill_evidence["ask"], "0.5")
        self.assertEqual(fill_evidence["ask_size"], "10")
        quote_provenance = next(
            item for item in expected_backtest["provenance"]
            if item.get("record_type") == "execution_quote"
        )
        self.assertEqual(quote_provenance["source_hash"], "quote-evidence-hash")
        self.assertEqual(quote_provenance["ask"], "0.5")
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            self.assertTrue(store.save(p, result))
            loaded = store.load(p.experiment_id)
            self.assertEqual(
                loaded["result"]["folds"][0]["backtest"], expected_backtest
            )

            with store._connect() as db:
                payload = json.loads(db.execute(
                    "SELECT result_json FROM experiments WHERE experiment_id=?",
                    (p.experiment_id,),
                ).fetchone()[0])
                nested = payload["folds"][0]["backtest"]
                nested["fills"][0]["execution_quote"]["ask"] = "0.51"
                db.execute(
                    "UPDATE experiments SET result_json=? WHERE experiment_id=?",
                    (json.dumps(payload, sort_keys=True, separators=(",", ":")), p.experiment_id),
                )
            with self.assertRaisesRegex(
                WalkForwardError, "fill price does not match executable quote side"
            ):
                store.load(p.experiment_id)

    def test_store_load_rejects_legacy_quote_fill_without_quote_snapshot(self):
        p = protocol()
        executable_quote = ExecutionQuote(
            "m1", "yes", dt(2), dt(2), D("0.4"), D("0.5"),
            D("10"), D("10"), "fixture", "legacy-quote-hash",
        )
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
            quotes=[executable_quote],
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            store.save(p, result)
            with store._connect() as db:
                payload = json.loads(db.execute(
                    "SELECT result_json FROM experiments WHERE experiment_id=?",
                    (p.experiment_id,),
                ).fetchone()[0])
                nested = payload["folds"][0]["backtest"]
                nested["schema_version"] = 3
                for fill in nested["fills"]:
                    fill.pop("execution_quote")
                db.execute(
                    "UPDATE experiments SET result_json=? WHERE experiment_id=?",
                    (json.dumps(payload, sort_keys=True, separators=(",", ":")), p.experiment_id),
                )
            with self.assertRaisesRegex(
                WalkForwardError, "require an exact executable quote snapshot"
            ):
                store.load(p.experiment_id)


    def test_store_load_rejects_tampered_settlement_fifo_cost_basis(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
            resolutions=[Resolution(
                "m1", "yes", dt(3), dt(3), D("1"), "settlement-cost-basis",
                "fixture", "settlement-cost-basis-hash",
            )],
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            store.save(p, result)
            with store._connect() as db:
                payload = json.loads(db.execute(
                    "SELECT result_json FROM experiments WHERE experiment_id=?",
                    (p.experiment_id,),
                ).fetchone()[0])
                nested = payload["folds"][0]["backtest"]
                nested["settlements"][0]["cost_basis"] = str(
                    D(nested["settlements"][0]["cost_basis"]) + D("0.1")
                )
                db.execute(
                    "UPDATE experiments SET result_json=? WHERE experiment_id=?",
                    (json.dumps(payload, sort_keys=True, separators=(",", ":")), p.experiment_id),
                )
            with self.assertRaisesRegex(WalkForwardError, "settlement cost_basis does not match FIFO inventory"):
                store.load(p.experiment_id)
            self.assertFalse(store.integrity_check())


    def test_store_load_rejects_tampered_settlement_resolution_identity(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2, "0.5")],
            strategy_factory=lambda rows, fold: FixedStrategy(),
            resolutions=[Resolution(
                "m1", "yes", dt(3), dt(3), D("1"),
                "resolution-id-ledger", "fixture", "resolution-id-ledger-hash",
            )],
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            store.save(p, result)
            with store._connect() as db:
                payload = json.loads(db.execute(
                    "SELECT result_json FROM experiments WHERE experiment_id=?",
                    (p.experiment_id,),
                ).fetchone()[0])
                nested = payload["folds"][0]["backtest"]
                nested["settlements"][0]["resolution_id"] = "forged-resolution-id"
                db.execute(
                    "UPDATE experiments SET result_json=? WHERE experiment_id=?",
                    (json.dumps(payload, sort_keys=True, separators=(",", ":")), p.experiment_id),
                )
            with self.assertRaisesRegex(
                WalkForwardError,
                "settlement resolution identity does not match result provenance ledger",
            ):
                store.load(p.experiment_id)
            self.assertFalse(store.integrity_check())


    def test_store_load_normalizes_transitional_v1_settlement_schema(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2, "0.5")],
            strategy_factory=lambda rows, fold: FixedStrategy(),
            resolutions=[Resolution(
                "m1", "yes", dt(3), dt(3), D("1"),
                "transitional-resolution", "fixture", "transitional-resolution-hash",
            )],
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            store.save(p, result)
            with store._connect() as db:
                payload = json.loads(db.execute(
                    "SELECT result_json FROM experiments WHERE experiment_id=?",
                    (p.experiment_id,),
                ).fetchone()[0])
                nested = payload["folds"][0]["backtest"]
                nested["schema_version"] = 1
                for fill in nested["fills"]:
                    fill.pop("execution_quote")
                db.execute(
                    "UPDATE experiments SET result_json=? WHERE experiment_id=?",
                    (json.dumps(payload, sort_keys=True, separators=(",", ":")), p.experiment_id),
                )
            loaded = store.load(p.experiment_id)
            backtest = loaded["result"]["folds"][0]["backtest"]
            self.assertEqual(backtest["schema_version"], 4)
            self.assertEqual(backtest["settlement_cash"], "1")
            self.assertEqual(D(backtest["settlement_realized_pnl"]), D("0.49"))
            self.assertTrue(store.integrity_check())

    def test_store_load_migrates_legacy_v1_without_settled_inventory(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2, "0.5")],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            store.save(p, result)
            with store._connect() as db:
                payload = json.loads(db.execute(
                    "SELECT result_json FROM experiments WHERE experiment_id=?",
                    (p.experiment_id,),
                ).fetchone()[0])
                legacy = payload["folds"][0]["backtest"]
                legacy["schema_version"] = 1
                for fill in legacy["fills"]:
                    fill.pop("execution_quote")
                legacy.pop("settlement_cash")
                legacy.pop("settlement_realized_pnl")
                legacy.pop("settlements")
                db.execute(
                    "UPDATE experiments SET result_json=? WHERE experiment_id=?",
                    (json.dumps(payload, sort_keys=True, separators=(",", ":")), p.experiment_id),
                )
            loaded = store.load(p.experiment_id)
            backtest = loaded["result"]["folds"][0]["backtest"]
            self.assertEqual(backtest["schema_version"], 4)
            self.assertEqual(backtest["settlement_cash"], "0")
            self.assertEqual(backtest["settlement_realized_pnl"], "0")
            self.assertTrue(store.integrity_check())

    def test_store_load_rejects_legacy_v1_settled_inventory_without_evidence(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2, "0.5")],
            strategy_factory=lambda rows, fold: FixedStrategy(),
            resolutions=[Resolution(
                "m1", "yes", dt(3), dt(3), D("1"),
                "legacy-settlement", "fixture", "legacy-settlement-hash",
            )],
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            store.save(p, result)
            with store._connect() as db:
                payload = json.loads(db.execute(
                    "SELECT result_json FROM experiments WHERE experiment_id=?",
                    (p.experiment_id,),
                ).fetchone()[0])
                legacy = payload["folds"][0]["backtest"]
                legacy["schema_version"] = 1
                for fill in legacy["fills"]:
                    fill.pop("execution_quote")
                legacy.pop("settlement_cash")
                legacy.pop("settlement_realized_pnl")
                legacy.pop("settlements")
                db.execute(
                    "UPDATE experiments SET result_json=? WHERE experiment_id=?",
                    (json.dumps(payload, sort_keys=True, separators=(",", ":")), p.experiment_id),
                )
            with self.assertRaisesRegex(WalkForwardError, "lacks settlement ledger evidence"):
                store.load(p.experiment_id)
            self.assertFalse(store.integrity_check())

    def test_store_save_rejects_tampered_nested_backtest_before_persisting(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        original_fold = result.folds[0]
        payload = json.loads(original_fold.result_json)
        # Keep the outer return/accounting summary intact while corrupting a
        # fill. The former save-time summary-only check accepted this record,
        # although load-time BacktestResult reconstruction rejected it.
        payload["fills"][0]["quantity"] = "999"
        forged_fold = replace(
            original_fold,
            result_json=json.dumps(payload, sort_keys=True, separators=(",", ":")),
        )
        forged_result = replace(result, folds=(forged_fold,))

        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with self.assertRaisesRegex(WalkForwardError, "nested backtest"):
                store.save(p, forged_result)
            self.assertIsNone(store.load(p.experiment_id))
            self.assertTrue(store.integrity_check())


    def test_store_load_rejects_tampered_persisted_backtest_result(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            store.save(p, result)
            with store._connect() as db:
                payload = json.loads(db.execute(
                    "SELECT result_json FROM experiments WHERE experiment_id=?",
                    (p.experiment_id,),
                ).fetchone()[0])
                payload["folds"][0]["backtest"]["net_return"] = "0.9"
                db.execute(
                    "UPDATE experiments SET result_json=? WHERE experiment_id=?",
                    (json.dumps(payload, sort_keys=True, separators=(",", ":")), p.experiment_id),
                )
            with self.assertRaisesRegex(WalkForwardError, "accounting invariants"):
                store.load(p.experiment_id)
            self.assertFalse(store.integrity_check())

    def test_store_load_rejects_tampered_nested_backtest_drawdown(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            store.save(p, result)
            with store._connect() as db:
                payload = json.loads(db.execute(
                    "SELECT result_json FROM experiments WHERE experiment_id=?",
                    (p.experiment_id,),
                ).fetchone()[0])
                payload["folds"][0]["backtest"]["max_drawdown"] = "0.5"
                db.execute(
                    "UPDATE experiments SET result_json=? WHERE experiment_id=?",
                    (json.dumps(payload, sort_keys=True, separators=(",", ":")), p.experiment_id),
                )
            with self.assertRaisesRegex(WalkForwardError, "drawdown"):
                store.load(p.experiment_id)
            self.assertFalse(store.integrity_check())

    def test_store_load_rejects_tampered_persisted_settlement_evidence(self):
        for field in ("settlement_cash", "settlement_realized_pnl"):
            with self.subTest(field=field):
                p = protocol()
                result = run_walk_forward(
                    protocol=p,
                    observations=[obs(1), obs(2)],
                    strategy_factory=lambda rows, fold: FixedStrategy(),
                    resolutions=[
                        Resolution(
                            "m1", "yes", dt(3), dt(3), D("1"),
                            "r1", "fixture", "resolution-1",
                        )
                    ],
                )
                backtest = result.folds[0].as_dict()["backtest"]
                self.assertGreater(D(backtest["settlement_cash"]), D("0"))
                self.assertGreater(D(backtest["settlement_realized_pnl"]), D("0"))

                with tempfile.TemporaryDirectory() as directory:
                    store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
                    store.save(p, result)
                    with store._connect() as db:
                        payload = json.loads(db.execute(
                            "SELECT result_json FROM experiments WHERE experiment_id=?",
                            (p.experiment_id,),
                        ).fetchone()[0])
                        nested = payload["folds"][0]["backtest"]
                        nested[field] = str(D(nested[field]) + D("0.1"))
                        db.execute(
                            "UPDATE experiments SET result_json=? WHERE experiment_id=?",
                            (json.dumps(payload, sort_keys=True, separators=(",", ":")), p.experiment_id),
                        )
                    with self.assertRaisesRegex(WalkForwardError, "accounting invariants"):
                        store.load(p.experiment_id)
                    self.assertFalse(store.integrity_check())

    def test_store_load_rejects_tampered_settlement_provenance_link(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
            resolutions=[
                Resolution(
                    "m1", "yes", dt(3), dt(3), D("1"),
                    "r1", "fixture", "resolution-1",
                )
            ],
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            store.save(p, result)
            with store._connect() as db:
                payload = json.loads(db.execute(
                    "SELECT result_json FROM experiments WHERE experiment_id=?",
                    (p.experiment_id,),
                ).fetchone()[0])
                nested = payload["folds"][0]["backtest"]
                nested["settlements"][0]["source_hash"] = "tampered-resolution-hash"
                db.execute(
                    "UPDATE experiments SET result_json=? WHERE experiment_id=?",
                    (json.dumps(payload, sort_keys=True, separators=(",", ":")), p.experiment_id),
                )
            with self.assertRaisesRegex(
                WalkForwardError, "settlement provenance does not match result provenance ledger"
            ):
                store.load(p.experiment_id)
            self.assertFalse(store.integrity_check())

    def test_store_load_rejects_protocol_tampering_even_with_result_intact(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            store.save(p, result)
            with store._connect() as db:
                payload = json.loads(db.execute(
                    "SELECT protocol_json FROM experiments WHERE experiment_id=?",
                    (p.experiment_id,),
                ).fetchone()[0])
                payload["hypothesis"] = "tampered hypothesis"
                db.execute(
                    "UPDATE experiments SET protocol_json=? WHERE experiment_id=?",
                    (json.dumps(payload, sort_keys=True, separators=(",", ":")), p.experiment_id),
                )
            with self.assertRaisesRegex(WalkForwardError, "digest"):
                store.load(p.experiment_id)
            self.assertFalse(store.integrity_check())

    def test_store_rejects_incomplete_fold_set(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        incomplete = replace(result, folds=())
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with self.assertRaisesRegex(
                WalkForwardError,
                "result must contain every protocol fold exactly once and in order",
            ):
                store.save(p, incomplete)
            self.assertIsNone(store.load(p.experiment_id))

    def test_store_rejects_aggregate_metrics_not_reconciled_to_folds(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        forged = replace(result, compounded_oos_return=D("0.5"))
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with self.assertRaisesRegex(WalkForwardError, "does not reconcile"):
                store.save(p, forged)
            self.assertIsNone(store.load(p.experiment_id))

    def test_store_rejects_unreconciled_fold_accounting(self):
        import json
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        backtest = json.loads(result.folds[0].result_json)
        backtest["accounting_reconciled"] = False
        corrupted = replace(result, folds=(replace(
            result.folds[0], result_json=json.dumps(backtest),
        ),))
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with self.assertRaisesRegex(WalkForwardError, "accounting is not reconciled"):
                store.save(p, corrupted)
            self.assertIsNone(store.load(p.experiment_id))

    def test_store_rejects_training_availability_before_observation(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        impossible = replace(result, folds=(replace(
            result.folds[0],
            training_max_available_at=dt(1) - timedelta(seconds=1),
        ),))
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with self.assertRaisesRegex(WalkForwardError, "availability precedes observations"):
                store.save(p, impossible)
            self.assertIsNone(store.load(p.experiment_id))
            self.assertTrue(store.integrity_check())

    def test_walk_forward_result_snapshots_caller_owned_fold_sequence(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        original_json = result.to_json()
        supplied_folds = list(result.folds)
        detached = replace(result, folds=supplied_folds)

        self.assertIsInstance(detached.folds, tuple)
        supplied_folds.clear()
        self.assertEqual(len(detached.folds), 1)
        self.assertEqual(detached.to_json(), original_json)

    def test_walk_forward_result_bounds_caller_owned_fold_iterables(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        consumed = []

        def unbounded():
            while True:
                consumed.append(len(consumed))
                yield result.folds[0]

        with patch("paper_factory.walk_forward.MAX_RESEARCH_OBSERVATIONS", 1):
            with self.assertRaisesRegex(
                WalkForwardError, "result folds exceeds supported input budget"
            ):
                replace(result, folds=unbounded())
        self.assertEqual(len(consumed), 2)

    def test_walk_forward_result_suppresses_hostile_iterator_exceptions(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )

        class BrokenIterable:
            def __iter__(self):
                raise RuntimeError("private iterator construction failure")

        class BrokenIterator:
            def __iter__(self):
                return self

            def __next__(self):
                raise RuntimeError("private iterator advancement failure")

        for supplied, message in (
            (BrokenIterable(), "result folds must be iterable"),
            (BrokenIterator(), "result folds iteration failed"),
        ):
            with self.subTest(message=message):
                with self.assertRaisesRegex(WalkForwardError, message) as raised:
                    replace(result, folds=supplied)
                self.assertIsNone(raised.exception.__cause__)
                self.assertTrue(raised.exception.__suppress_context__)

    def test_walk_forward_result_rejects_non_fold_entries(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        with self.assertRaisesRegex(WalkForwardError, "only FoldEvaluation"):
            replace(result, folds=[object()])

    def test_fold_evaluation_pins_slot_reads_after_runtime_class_reassignment(self):
        result = run_walk_forward(
            protocol=protocol(), observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        evaluation = result.folds[0]
        original_count = evaluation.training_observations
        hostile_reads = []

        class HostileFoldEvaluation(type(evaluation)):
            __slots__ = ()

            def __getattribute__(self, name):
                if name == "training_observations":
                    hostile_reads.append(name)
                    return MAX_RESEARCH_OBSERVATIONS
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(type(evaluation)._validated_copy)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(self) is not FoldEvaluation:" in line
        )
        reassigned = {"value": False}
        validator_code = type(evaluation)._validated_copy.__code__

        def reassign_after_guard(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(evaluation, "__class__", HostileFoldEvaluation)
                    return None
            return reassign_after_guard

        sys.settrace(reassign_after_guard)
        try:
            serialized = type(evaluation).as_dict(evaluation)
        finally:
            sys.settrace(None)
            object.__setattr__(evaluation, "__class__", type(evaluation).__bases__[0])

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])
        self.assertEqual(serialized["training_observations"], original_count)

    def test_walk_forward_result_pins_slot_reads_after_runtime_class_reassignment(self):
        result = run_walk_forward(
            protocol=protocol(), observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        original_return = result.compounded_oos_return
        hostile_reads = []

        class HostileWalkForwardResult(type(result)):
            __slots__ = ()

            def __getattribute__(self, name):
                if name == "compounded_oos_return":
                    hostile_reads.append(name)
                    return D("999999")
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(type(result)._validated_copy)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(self) is not WalkForwardResult:" in line
        )
        reassigned = {"value": False}
        validator_code = type(result)._validated_copy.__code__

        def reassign_after_guard(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(result, "__class__", HostileWalkForwardResult)
                    return None
            return reassign_after_guard

        sys.settrace(reassign_after_guard)
        try:
            serialized = json.loads(type(result).to_json(result))
        finally:
            sys.settrace(None)
            object.__setattr__(result, "__class__", type(result).__bases__[0])

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])
        self.assertEqual(serialized["compounded_oos_return"], str(original_return))

    def test_store_rejects_result_from_different_protocol(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        altered = protocol(hypothesis="different frozen hypothesis")
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with self.assertRaisesRegex(WalkForwardError, "does not match"):
                store.save(altered, result)


    def test_walk_forward_protocol_rejects_hostile_string_subclasses_before_strip(self):
        class HostileString(str):
            def strip(self, *args, **kwargs):
                raise AssertionError("caller-controlled strip must never execute")

        cases = (
            (WalkForwardFold, "fold_id", "fold_id must be non-empty"),
            (lambda **kw: protocol(**kw), "experiment_id", "experiment_id must be non-empty"),
            (lambda **kw: protocol(**kw), "hypothesis", "hypothesis must be non-empty"),
            (lambda **kw: protocol(**kw), "dataset_id", "dataset_id must be non-empty"),
            (lambda **kw: protocol(**kw), "strategy_family", "strategy_family must be non-empty"),
            (
                lambda **kw: protocol(**kw),
                "insufficient_liquidity_policy",
                "insufficient_liquidity_policy must be reject or partial",
            ),
        )
        for factory, field, message in cases:
            with self.subTest(field=field):
                hostile = HostileString("hostile")
                with self.assertRaisesRegex(WalkForwardError, message):
                    if factory is WalkForwardFold:
                        factory(
                            hostile, dt(1), dt(2), dt(3), timedelta(0)
                        )
                    else:
                        factory(**{field: hostile})


    def test_walk_forward_protocol_rejects_hostile_integer_subclasses(self):
        class HostileInt(int):
            def __lt__(self, other):
                raise AssertionError("caller-controlled comparison must never execute")

        for field in ("min_training_observations", "min_oos_observations", "hypotheses_tested"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(WalkForwardError, "must be a positive integer"):
                    protocol(**{field: HostileInt(1)})

    def test_walk_forward_store_rejects_hostile_result_scalars_before_use(self):
        class HostileInt(int):
            def __lt__(self, other):
                raise AssertionError("caller-controlled comparison must never execute")

            def __eq__(self, other):
                raise AssertionError("caller-controlled equality must never execute")

        class HostileDecimal(Decimal):
            def is_finite(self):
                raise AssertionError("caller-controlled Decimal method must never execute")

            def __eq__(self, other):
                raise AssertionError("caller-controlled Decimal equality must never execute")

        class HostileString(str):
            def strip(self, *args, **kwargs):
                raise AssertionError("caller-controlled string method must never execute")

            def __eq__(self, other):
                raise AssertionError("caller-controlled string equality must never execute")

        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            for field, message in (
                ("hypotheses_tested", "result fields must use validated built-in types"),
            ):
                with self.subTest(field=field):
                    with self.assertRaisesRegex(WalkForwardError, message):
                        store.save(p, replace(result, **{field: HostileInt(1)}))
            hostile_fold = replace(result.folds[0], training_observations=HostileInt(2))
            with self.assertRaisesRegex(WalkForwardError, "nonnegative integer"):
                store.save(p, replace(result, folds=(hostile_fold,)))
            for field in ("compounded_oos_return", "mean_fold_return"):
                with self.subTest(field=field):
                    with self.assertRaisesRegex(
                        WalkForwardError, "finite exact Decimal"
                    ):
                        store.save(p, replace(result, **{field: HostileDecimal("0")}))
            for field, message in (
                ("experiment_id", "result fields must use validated built-in types"),
                ("protocol_sha256", "result fields must use validated built-in types"),
                ("execution_classification", "result fields must use validated built-in types"),
            ):
                with self.subTest(field=field):
                    with self.assertRaisesRegex(WalkForwardError, message):
                        store.save(p, replace(result, **{field: HostileString("hostile")}))
            hostile_fold_id = replace(result.folds[0], fold_id=HostileString("fold-1"))
            with self.assertRaisesRegex(WalkForwardError, "result fold IDs"):
                store.save(p, replace(result, folds=(hostile_fold_id,)))

    def test_walk_forward_store_load_rejects_hostile_experiment_id_before_strip(self):
        class HostileString(str):
            def strip(self, *args, **kwargs):
                raise AssertionError("caller-controlled strip must never execute")

        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(Path(directory) / "experiments.sqlite")
            with self.assertRaisesRegex(WalkForwardError, "experiment_id must be a non-empty string"):
                store.load(HostileString("wf-001"))


    def test_walk_forward_serializers_pin_validator_dispatch(self):
        result = run_walk_forward(
            protocol=protocol(),
            observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        fold = result.folds[0]
        hostile_fold_calls = []

        class HostileFoldEvaluation(FoldEvaluation):
            __slots__ = ()

            def _validated_copy(self):
                hostile_fold_calls.append(True)
                raise AssertionError("hostile fold validator must never execute")

        object.__setattr__(fold, "__class__", HostileFoldEvaluation)
        try:
            with self.assertRaisesRegex(
                WalkForwardError,
                "result folds must contain only FoldEvaluation values",
            ):
                FoldEvaluation.as_dict(fold)
        finally:
            object.__setattr__(fold, "__class__", FoldEvaluation)
        self.assertEqual(hostile_fold_calls, [])

        hostile_result_calls = []

        class HostileWalkForwardResult(WalkForwardResult):
            __slots__ = ()

            def _validated_copy(self):
                hostile_result_calls.append(True)
                raise AssertionError("hostile result validator must never execute")

        object.__setattr__(result, "__class__", HostileWalkForwardResult)
        try:
            with self.assertRaisesRegex(
                WalkForwardError,
                "result must be a WalkForwardResult instance",
            ):
                WalkForwardResult.as_dict(result)
        finally:
            object.__setattr__(result, "__class__", WalkForwardResult)
        self.assertEqual(hostile_result_calls, [])




    def test_store_snapshots_result_before_protocol_validation_class_reassignment(self):
        frozen = protocol()
        result = run_walk_forward(
            protocol=frozen, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        hostile_reads = []

        class HostileWalkForwardResult(WalkForwardResult):
            __slots__ = ()

            def __getattribute__(self, name):
                if name in {
                    "experiment_id", "protocol_sha256", "folds",
                    "hypotheses_tested", "compounded_oos_return",
                    "mean_fold_return", "execution_classification",
                    "promotion_eligible", "to_json",
                }:
                    hostile_reads.append(name)
                    raise AssertionError("original result must not be read after snapshot")
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(
            _validate_result_for_protocol
        )
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(result) is not WalkForwardResult:" in line
        )
        validator_code = _validate_result_for_protocol.__code__
        reassigned = {"value": False}

        def reassign_original_after_snapshot(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(
                        result, "__class__", HostileWalkForwardResult
                    )
                    return None
            return reassign_original_after_snapshot

        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(
                Path(directory) / "experiments.sqlite"
            )
            sys.settrace(reassign_original_after_snapshot)
            try:
                self.assertTrue(store.save(frozen, result))
            finally:
                sys.settrace(None)
                if reassigned["value"]:
                    object.__setattr__(result, "__class__", WalkForwardResult)

            self.assertTrue(reassigned["value"])
            self.assertEqual(hostile_reads, [])
            self.assertIsNotNone(store.load(frozen.experiment_id))


    def test_store_snapshots_nested_fold_before_protocol_validation_class_reassignment(self):
        p = protocol()
        result = run_walk_forward(
            protocol=p, observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        fold = result.folds[0]
        hostile_reads = []

        class HostileFoldEvaluation(FoldEvaluation):
            __slots__ = ()

            def __getattribute__(self, name):
                if name in {
                    "fold_id", "training_observations", "oos_observations",
                    "training_max_observed_at", "training_max_available_at",
                    "oos_min_observed_at", "oos_max_observed_at",
                    "oos_late_arrivals", "result_json", "_validated_copy", "as_dict",
                }:
                    hostile_reads.append(name)
                    raise AssertionError("original fold must not be read after slot pinning")
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(
            _validate_result_for_protocol
        )
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if line.strip() == "if hypotheses_tested != protocol.hypotheses_tested:"
        )
        validator_code = _validate_result_for_protocol.__code__
        reassigned = {"value": False}

        def reassign_fold_after_type_guard(frame, event, _arg):
            if (
                frame.f_code is validator_code
                and event == "line"
                and frame.f_lineno == guard_line
                and not reassigned["value"]
            ):
                reassigned["value"] = True
                sys.settrace(None)
                object.__setattr__(fold, "__class__", HostileFoldEvaluation)
                return None
            return reassign_fold_after_type_guard

        with tempfile.TemporaryDirectory() as directory:
            store = ImmutableExperimentStore(
                Path(directory) / "experiments.sqlite"
            )
            sys.settrace(reassign_fold_after_type_guard)
            try:
                self.assertTrue(store.save(p, result))
            finally:
                sys.settrace(None)
                if reassigned["value"]:
                    object.__setattr__(fold, "__class__", FoldEvaluation)

            self.assertTrue(reassigned["value"])
            self.assertEqual(hostile_reads, [])
            self.assertIsNotNone(store.load(p.experiment_id))


    def test_result_constructor_pins_fold_slots_after_runtime_class_reassignment(self):
        result = run_walk_forward(
            protocol=protocol(), observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        fold = result.folds[0]
        hostile_reads = []

        class HostileFoldEvaluation(FoldEvaluation):
            __slots__ = ()

            @property
            def fold_id(self):
                hostile_reads.append("fold_id")
                return "forged-fold"

        source_lines, first_line = inspect.getsourcelines(
            WalkForwardResult.__post_init__
        )
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if any(type(fold) is not FoldEvaluation for fold in folds):" in line
        )
        constructor_code = WalkForwardResult.__post_init__.__code__
        reassigned = {"value": False}
        replacement = None

        def reassign_fold_after_exact_type_guard(frame, event, _arg):
            if (
                frame.f_code is constructor_code
                and event == "line"
                and frame.f_lineno > guard_line
                and not reassigned["value"]
            ):
                reassigned["value"] = True
                sys.settrace(None)
                object.__setattr__(fold, "__class__", HostileFoldEvaluation)
                return None
            return reassign_fold_after_exact_type_guard

        sys.settrace(reassign_fold_after_exact_type_guard)
        try:
            replacement = replace(result)
        finally:
            sys.settrace(None)
            if reassigned["value"]:
                object.__setattr__(fold, "__class__", FoldEvaluation)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])
        self.assertEqual(replacement.folds[0].fold_id, "fold-1")
        self.assertIs(type(replacement.folds[0]), FoldEvaluation)


    def test_result_constructor_rejects_hostile_outer_subclass_before_field_access(self):
        result = run_walk_forward(
            protocol=protocol(), observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        hostile_reads = []

        class HostileWalkForwardResult(WalkForwardResult):
            __slots__ = ()

            def __getattribute__(self, name):
                if name == "folds":
                    hostile_reads.append(name)
                    raise AssertionError("subclass field access must not execute")
                return object.__getattribute__(self, name)

        with self.assertRaisesRegex(
            WalkForwardError,
            "result must be an exact WalkForwardResult instance",
        ):
            HostileWalkForwardResult(
                experiment_id=result.experiment_id,
                protocol_sha256=result.protocol_sha256,
                folds=result.folds,
                hypotheses_tested=result.hypotheses_tested,
                compounded_oos_return=result.compounded_oos_return,
                mean_fold_return=result.mean_fold_return,
                execution_classification=result.execution_classification,
                promotion_eligible=False,
            )
        self.assertEqual(hostile_reads, [])

    def test_result_constructor_rejects_outer_fold_replacement_during_iteration(self):
        result = run_walk_forward(
            protocol=protocol(), observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        result_fields = (
            "experiment_id", "protocol_sha256", "folds", "hypotheses_tested",
            "compounded_oos_return", "mean_fold_return",
            "execution_classification", "promotion_eligible",
        )
        candidate = object.__new__(WalkForwardResult)
        for name in result_fields:
            WalkForwardResult.__dict__[name].__set__(
                candidate, WalkForwardResult.__dict__[name].__get__(result, WalkForwardResult)
            )
        original_folds = result.folds

        class ReplacingFoldSequence:
            def __iter__(self):
                WalkForwardResult.__dict__["folds"].__set__(candidate, ())
                return iter(original_folds)

        WalkForwardResult.__dict__["folds"].__set__(
            candidate, ReplacingFoldSequence()
        )
        with self.assertRaisesRegex(
            WalkForwardError,
            "result folds changed during constructor validation",
        ):
            WalkForwardResult.__post_init__(candidate)

    def test_result_constructor_rejects_outer_runtime_class_reassignment_during_iteration(self):
        result = run_walk_forward(
            protocol=protocol(), observations=[obs(1), obs(2)],
            strategy_factory=lambda rows, fold: FixedStrategy(),
        )
        result_fields = (
            "experiment_id", "protocol_sha256", "folds", "hypotheses_tested",
            "compounded_oos_return", "mean_fold_return",
            "execution_classification", "promotion_eligible",
        )
        candidate = object.__new__(WalkForwardResult)
        for name in result_fields:
            WalkForwardResult.__dict__[name].__set__(
                candidate, WalkForwardResult.__dict__[name].__get__(result, WalkForwardResult)
            )
        original_folds = result.folds

        class HostileWalkForwardResult(WalkForwardResult):
            __slots__ = ()

        class ReassigningFoldSequence:
            def __iter__(self):
                object.__setattr__(
                    candidate, "__class__", HostileWalkForwardResult
                )
                return iter(original_folds)

        WalkForwardResult.__dict__["folds"].__set__(
            candidate, ReassigningFoldSequence()
        )
        try:
            with self.assertRaisesRegex(
                WalkForwardError,
                "result runtime class changed during constructor validation",
            ):
                WalkForwardResult.__post_init__(candidate)
        finally:
            object.__setattr__(candidate, "__class__", WalkForwardResult)

if __name__ == "__main__":
    unittest.main()
