import inspect
import sys
import unittest
import json
import itertools
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo
from decimal import Decimal
from unittest.mock import patch
from types import MappingProxyType
from collections.abc import Mapping

import paper_factory.backtest as backtest_module

from paper_factory.backtest import (
    BacktestConfig, BacktestError, BacktestExecutionError, BacktestFill, BacktestResult, BacktestSettlement, ExecutionQuote,
    Resolution, run_backtest, MAX_BACKTEST_EVIDENCE_TEXT_BYTES,
    MAX_BACKTEST_EQUITY_CURVE_TEXT_CHARS, _bounded_input_snapshot,
)
from paper_factory.research import ExperimentManifest, HistoricalObservation


UTC = timezone.utc
D = Decimal


def dt(day, hour=0):
    return datetime(2026, 1, day, hour, tzinfo=UTC)


def observation(day, price="0.5", *, available_day=None, token="yes", market="m1",
                source_hash=None):
    stamp = dt(day)
    return HistoricalObservation(
        market_id=market, token_id=token, observed_at=stamp,
        available_at=dt(available_day if available_day is not None else day),
        price=D(price), source="fixture-chart-mark",
        source_hash=source_hash or f"obs-{day}-{token}",
    )


def manifest():
    return ExperimentManifest(
        experiment_id="exp-1", hypothesis="test hypothesis",
        strategy_version="strategy-v1", dataset_id="dataset-1",
        decision_cutoff=dt(1) - timedelta(microseconds=1), oos_start=dt(1), oos_end=dt(5),
        fee_rate=D("0.01"), slippage_rate=D("0.02"),
    )


def config(**kwargs):
    values = dict(initial_cash=D("100"), fee_rate=D("0.01"),
                  slippage_rate=D("0.02"))
    values.update(kwargs)
    return BacktestConfig(**values)


class FixedTarget:
    def __init__(self, targets):
        self.targets = targets
        self.contexts = []

    def decide(self, context):
        self.contexts.append(context)
        return self.targets(context) if callable(self.targets) else self.targets


def quote(day, *, bid="0.48", ask="0.52", bid_size="100", ask_size="100",
          token="yes", observed_hour=0, available_hour=None):
    stamp = dt(day, observed_hour)
    return ExecutionQuote(
        market_id="m1", token_id=token, observed_at=stamp,
        available_at=dt(day, observed_hour if available_hour is None else available_hour),
        bid=D(bid), ask=D(ask), bid_size=D(bid_size), ask_size=D(ask_size),
        source="fixture-l2", source_hash=f"quote-{day}-{observed_hour}-{token}",
    )


def resolution(day, payout="1", token="yes", available_day=None):
    return Resolution(
        market_id="m1", token_id=token, resolved_at=dt(day),
        available_at=dt(available_day if available_day is not None else day),
        payout_per_token=D(payout), resolution_id=f"resolution-{day}-{token}",
        source="fixture-resolution", source_hash=f"resolution-hash-{day}-{token}",
    )


class DeterministicBacktestTests(unittest.TestCase):
    def test_result_fill_snapshot_uses_budget_pinned_before_curve_callback(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        original_curve = result.equity_curve
        original_fill = result.fills[0]
        object.__setattr__(result, "fills", (original_fill, original_fill))

        class ExpandingCurve:
            def __iter__(self):
                # The equity-curve iterator is caller-controlled. It must not
                # be able to widen the later fill-snapshot resource ceiling.
                backtest_module.MAX_BACKTEST_CALLBACK_OBSERVATIONS = 100
                return iter(original_curve)

        object.__setattr__(result, "equity_curve", ExpandingCurve())
        with patch("paper_factory.backtest.MAX_BACKTEST_CALLBACK_OBSERVATIONS", 1):
            with self.assertRaisesRegex(
                BacktestError, r"fills exceeds supported input budget \(1\)"
            ):
                BacktestResult.__post_init__(result)

    def test_result_constructor_rejects_field_reassignment_during_fills_iteration(self):
        for field in ("experiment_id", "strategy_version", "dataset_id"):
            with self.subTest(field=field):
                result = run_backtest(
                    manifest=manifest(), observations=[observation(1)],
                    strategy=FixedTarget({"yes": D("1")}), config=config(),
                )
                original_fills = result.fills

                class MutatingFills:
                    def __iter__(self):
                        object.__setattr__(result, field, "tampered-" + field)
                        return iter(original_fills)

                object.__setattr__(result, "fills", MutatingFills())
                with self.assertRaisesRegex(
                    BacktestError,
                    f"result {field} changed during constructor validation",
                ):
                    BacktestResult.__post_init__(result)

    def test_result_constructor_rejects_field_reassignment_during_equity_curve_iteration(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        original_curve = result.equity_curve

        class MutatingCurve:
            def __iter__(self):
                object.__setattr__(result, "dataset_id", "tampered-dataset")
                return iter(original_curve)

        object.__setattr__(result, "equity_curve", MutatingCurve())
        with self.assertRaisesRegex(
            BacktestError,
            "result dataset_id changed during constructor validation",
        ):
            BacktestResult.__post_init__(result)

    def test_result_constructor_rejects_financial_field_reassignment_during_fills_iteration(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        original_fills = result.fills

        class MutatingFills:
            def __iter__(self):
                object.__setattr__(result, "ending_cash", D("999999"))
                return iter(original_fills)

        object.__setattr__(result, "fills", MutatingFills())
        with self.assertRaisesRegex(
            BacktestError,
            "result ending_cash changed during constructor validation",
        ):
            BacktestResult.__post_init__(result)

    def test_persisted_evidence_text_is_utf8_valid_and_byte_bounded(self):
        limit = MAX_BACKTEST_EVIDENCE_TEXT_BYTES

        self.assertEqual(replace(quote(1), source="x" * limit).source, "x" * limit)
        with self.assertRaisesRegex(BacktestError, "source exceeds supported UTF-8 byte budget"):
            replace(quote(1), source="x" * (limit + 1))

        # UTF-8 byte length, not code-point count, defines the limit. Reject
        # malformed Unicode before canonical ensure_ascii=False serialization.
        with self.assertRaisesRegex(BacktestError, "source_hash exceeds supported UTF-8 byte budget"):
            replace(quote(1), source_hash="é" * (limit // 2 + 1))
        with self.assertRaisesRegex(BacktestError, "source must be valid UTF-8 text"):
            replace(quote(1), source="\ud800")

        # Reject huge ASCII identifiers before allocating an equally huge UTF-8 copy.
        import tracemalloc
        oversized = "x" * (limit * 1024 - 1) + " "
        tracemalloc.start()
        try:
            with self.assertRaisesRegex(
                BacktestError, "source exceeds supported UTF-8 byte budget"
            ):
                replace(quote(1), source=oversized)
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 1024 * 1024)

        with self.assertRaisesRegex(BacktestError, "resolution_id exceeds supported UTF-8 byte budget"):
            replace(resolution(4), resolution_id="r" * (limit + 1))

        settlement = BacktestSettlement(
            market_id="m1", token_id="yes", resolved_at=dt(4),
            available_at=dt(4), settled_at=dt(4), payout_per_token=D("1"),
            quantity=D("1"), cost_basis=D("0.5"), resolution_id="res-4",
            source="fixture-resolution", source_hash="settlement-hash",
        )
        with self.assertRaisesRegex(BacktestError, "source_hash exceeds supported UTF-8 byte budget"):
            replace(settlement, source_hash="h" * (limit + 1))

        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        with self.assertRaisesRegex(BacktestError, "dataset_id exceeds supported UTF-8 byte budget"):
            replace(result, dataset_id="d" * (limit + 1))
        with self.assertRaisesRegex(BacktestError, "token_id exceeds supported UTF-8 byte budget"):
            replace(result.fills[0], token_id="t" * (limit + 1))


    def test_result_mapping_keys_and_values_must_be_utf8_serializable(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}),
            config=config(),
        )

        with self.assertRaisesRegex(
            BacktestError, "assumptions must contain valid UTF-8 text"
        ):
            replace(
                result,
                assumptions={
                    "fee_rate": "0.01",
                    "max_quote_age_seconds": "300",
                    "\ud800": "invalid-key",
                },
            )

        with self.assertRaisesRegex(
            BacktestError, "assumptions must contain valid UTF-8 text"
        ):
            replace(
                result,
                assumptions={
                    "fee_rate": "0.01",
                    "max_quote_age_seconds": "300",
                    "invalid-value": "\ud800",
                },
            )

    def test_all_backtest_timestamp_boundaries_reject_untrusted_timezone_callbacks(self):
        calls = []

        class HostileTimezone(tzinfo):
            def utcoffset(self, value):
                calls.append("utcoffset")
                raise AssertionError("untrusted utcoffset callback must never execute")

            def dst(self, value):
                calls.append("dst")
                raise AssertionError("untrusted dst callback must never execute")

        hostile = datetime(2026, 1, 2, tzinfo=HostileTimezone())
        valid_quote = quote(1)
        for field in ("observed_at", "available_at"):
            with self.subTest(quote_field=field):
                with self.assertRaisesRegex(BacktestError, "timezone-aware datetime"):
                    replace(valid_quote, **{field: hostile})

        valid_resolution = resolution(4)
        for field in ("resolved_at", "available_at"):
            with self.subTest(resolution_field=field):
                with self.assertRaisesRegex(BacktestError, "timezone-aware datetime"):
                    replace(valid_resolution, **{field: hostile})

        settlement = BacktestSettlement(
            market_id="m1", token_id="yes", resolved_at=dt(4),
            available_at=dt(4), settled_at=dt(4), payout_per_token=D("1"),
            quantity=D("1"), cost_basis=D("0.5"), resolution_id="res-4",
            source="fixture-resolution", source_hash="settlement-hash",
        )
        for field in ("resolved_at", "available_at", "settled_at"):
            with self.subTest(settlement_field=field):
                with self.assertRaisesRegex(BacktestError, "timezone-aware datetime"):
                    replace(settlement, **{field: hostile})

        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        fill = result.fills[0]
        with self.assertRaisesRegex(BacktestError, "fill timestamp must be a timezone-aware datetime"):
            replace(fill, timestamp=hostile)
        object.__setattr__(fill, "timestamp", hostile)
        with self.assertRaisesRegex(BacktestError, "fill timestamp must be timezone-aware"):
            replace(result)
        self.assertEqual(calls, [])

    def test_standalone_fill_and_settlement_serialization_revalidate_mutated_evidence(self):
        calls = []

        class HostileTimezone(tzinfo):
            def utcoffset(self, value):
                calls.append("utcoffset")
                raise AssertionError("untrusted timezone callback must not execute")

            def dst(self, value):
                calls.append("dst")
                raise AssertionError("untrusted timezone callback must not execute")

        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        fill = result.fills[0]
        self.assertEqual(fill.as_dict()["price"], str(fill.price))
        object.__setattr__(fill, "price", D("1.01"))
        with self.assertRaisesRegex(BacktestError, "fill price"):
            fill.as_dict()

        valid_settlement = BacktestSettlement(
            market_id="m1", token_id="yes", resolved_at=dt(4),
            available_at=dt(4), settled_at=dt(4), payout_per_token=D("1"),
            quantity=D("1"), cost_basis=D("0.5"), resolution_id="res-4",
            source="fixture-resolution", source_hash="settlement-hash",
        )
        self.assertEqual(
            valid_settlement.as_dict()["payout_per_token"],
            str(valid_settlement.payout_per_token),
        )
        object.__setattr__(valid_settlement, "payout_per_token", D("0.5"))
        with self.assertRaisesRegex(BacktestError, "payout must be exactly zero or one"):
            valid_settlement.as_dict()

        hostile = datetime(2026, 1, 2, tzinfo=HostileTimezone())
        object.__setattr__(fill, "timestamp", hostile)
        with self.assertRaisesRegex(BacktestError, "fill timestamp must be a timezone-aware datetime"):
            fill.as_dict()
        object.__setattr__(valid_settlement, "available_at", hostile)
        with self.assertRaisesRegex(BacktestError, "available_at must be a timezone-aware datetime"):
            valid_settlement.as_dict()
        self.assertEqual(calls, [])

    def test_dst_fold_timestamps_cannot_reverse_execution_or_resolution_availability(self):
        zone = ZoneInfo("America/New_York")
        earlier = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=0)
        later = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)
        self.assertLess(earlier.astimezone(UTC), later.astimezone(UTC))
        with self.assertRaisesRegex(BacktestError, "quote available_at cannot precede"):
            replace(quote(1), observed_at=later, available_at=earlier)
        with self.assertRaisesRegex(BacktestError, "resolution available_at cannot precede"):
            replace(resolution(4), resolved_at=later, available_at=earlier)
        settlement = BacktestSettlement(
            market_id="m1", token_id="yes", resolved_at=dt(4),
            available_at=dt(4), settled_at=dt(4), payout_per_token=D("1"),
            quantity=D("1"), cost_basis=D("0.5"), resolution_id="res-4",
            source="fixture-resolution", source_hash="settlement-hash",
        )
        with self.assertRaisesRegex(BacktestError, "settlement available_at cannot precede"):
            replace(settlement, resolved_at=later, available_at=earlier, settled_at=earlier)

    def test_backtest_accepts_standard_zoneinfo_timestamps(self):
        stamp = datetime(2026, 1, 1, tzinfo=ZoneInfo("UTC"))
        item = replace(quote(1), observed_at=stamp, available_at=stamp)
        self.assertEqual(item.observed_at, stamp)

    def test_strategy_target_mapping_is_bounded_before_lookup_or_sort(self):
        consumed = []

        class EndlessTargets(Mapping):
            def __iter__(self):
                for token_id in ("yes", "no", "unbounded-extra"):
                    consumed.append(token_id)
                    yield token_id
                while True:
                    consumed.append("more")
                    yield "more"

            def __len__(self):
                raise AssertionError("target mapping length must not be trusted")

            def __getitem__(self, token_id):
                return D("0")

        with self.assertRaisesRegex(
            BacktestError, "strategy target mapping exceeds visible token budget"
        ):
            run_backtest(
                manifest=manifest(),
                observations=[observation(1, token="yes"), observation(1, token="no")],
                strategy=FixedTarget(EndlessTargets()), config=config(),
            )
        self.assertEqual(consumed, ["yes", "no", "unbounded-extra"])

    def test_quote_resolution_and_policy_reject_hostile_string_subclasses(self):
        class HostileString(str):
            def strip(self, *args, **kwargs):
                raise AssertionError("caller-controlled strip must never execute")

            def __hash__(self):
                raise AssertionError("caller-controlled hash must never execute")

        with self.assertRaisesRegex(BacktestError, "source must be a non-empty string"):
            replace(quote(1), source=HostileString("fixture-quote"))

        with self.assertRaisesRegex(BacktestError, "source must be a non-empty string"):
            replace(resolution(4), source=HostileString("fixture-resolution"))

        with self.assertRaisesRegex(
            BacktestError, "insufficient_liquidity_policy must be reject or partial"
        ):
            config(insufficient_liquidity_policy=HostileString("reject"))

    def test_strategy_target_decimal_rejects_hostile_subclasses(self):
        class HostileDecimal(Decimal):
            def is_finite(self):
                raise RuntimeError("private decimal implementation detail")

        with self.assertRaisesRegex(
            BacktestError, "target quantity for yes must be an exact finite Decimal"
        ):
            run_backtest(
                manifest=manifest(), observations=[observation(1)],
                strategy=FixedTarget({"yes": HostileDecimal("1")}), config=config(),
            )

    def test_strategy_target_mapping_iteration_failure_is_normalized(self):
        class BrokenTargets(Mapping):
            def __iter__(self):
                raise RuntimeError("private mapping iterator detail")

            def __len__(self):
                return 1

            def __getitem__(self, token_id):
                return D("0")

        with self.assertRaisesRegex(
            BacktestError, "strategy target mapping keys must be iterable"
        ) as raised:
            run_backtest(
                manifest=manifest(), observations=[observation(1)],
                strategy=FixedTarget(BrokenTargets()), config=config(),
            )
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)

    def test_run_backtest_bounds_observation_iterables_before_materialization(self):
        consumed = []

        def unbounded():
            while True:
                consumed.append(len(consumed))
                yield observation(1)

        with patch("paper_factory.backtest.MAX_RESEARCH_OBSERVATIONS", 2):
            with self.assertRaisesRegex(BacktestError, "observations exceeds supported input budget"):
                run_backtest(
                    manifest=manifest(), observations=unbounded(),
                    strategy=FixedTarget({}), config=config(),
                )
        self.assertEqual(len(consumed), 3)

    def test_run_backtest_bounds_quote_iterables_before_materialization(self):
        consumed = []
        row = quote(2)

        def unbounded():
            while True:
                consumed.append(len(consumed))
                yield row

        with patch("paper_factory.backtest.MAX_RESEARCH_OBSERVATIONS", 2):
            with self.assertRaisesRegex(BacktestError, "execution quotes exceeds supported input budget"):
                run_backtest(
                    manifest=manifest(), observations=[observation(1)],
                    strategy=FixedTarget({}), config=config(), quotes=unbounded(),
                )
        self.assertEqual(len(consumed), 3)

    def test_run_backtest_bounds_resolution_iterables_before_materialization(self):
        consumed = []
        item = resolution(4)

        def unbounded():
            while True:
                consumed.append(len(consumed))
                yield item

        with patch("paper_factory.backtest.MAX_RESEARCH_OBSERVATIONS", 2):
            with self.assertRaisesRegex(BacktestError, "resolutions exceeds supported input budget"):
                run_backtest(
                    manifest=manifest(), observations=[observation(1)],
                    strategy=FixedTarget({}), config=config(), resolutions=unbounded(),
                )
        self.assertEqual(len(consumed), 3)

    def test_run_backtest_suppresses_untrusted_iterator_exception_context(self):
        class BrokenIterable:
            def __iter__(self):
                raise RuntimeError("private iterator failure")

        with self.assertRaisesRegex(BacktestError, "observations must be iterable") as raised:
            run_backtest(
                manifest=manifest(), observations=BrokenIterable(),
                strategy=FixedTarget({}), config=config(),
            )
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)

    def test_backtest_rejects_hostile_datetime_and_timedelta_subclasses(self):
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
        with self.assertRaisesRegex(BacktestError, "timezone-aware datetime"):
            ExecutionQuote(
                "m1", "yes", hostile_stamp, hostile_stamp,
                D("0.4"), D("0.5"), D("10"), D("10"), "fixture", "hostile-time",
            )

        hostile_age = HostileTimedelta(seconds=-1)
        with self.assertRaisesRegex(BacktestError, "nonnegative timedelta"):
            config(max_quote_age=hostile_age)


    def test_run_backtest_rejects_hostile_execution_evidence_subclasses_before_attribute_access(self):
        class HostileQuote(ExecutionQuote):
            armed = False

            def __getattribute__(self, name):
                if type(self).armed:
                    raise AssertionError("hostile quote attribute access must never execute")
                return object.__getattribute__(self, name)

        class HostileResolution(Resolution):
            armed = False

            def __getattribute__(self, name):
                if type(self).armed:
                    raise AssertionError("hostile resolution attribute access must never execute")
                return object.__getattribute__(self, name)

        valid_quote = quote(1)
        hostile_quote = HostileQuote(
            valid_quote.market_id, valid_quote.token_id, valid_quote.observed_at,
            valid_quote.available_at, valid_quote.bid, valid_quote.ask,
            valid_quote.bid_size, valid_quote.ask_size, valid_quote.source,
            valid_quote.source_hash,
        )
        HostileQuote.armed = True
        with self.assertRaisesRegex(BacktestError, "exact ExecutionQuote"):
            run_backtest(
                manifest=manifest(), observations=[observation(1)],
                strategy=FixedTarget({}), config=config(), quotes=[hostile_quote],
            )
        HostileQuote.armed = False

        valid_resolution = resolution(4)
        # Subclasses are rejected before their attribute hooks can run during
        # base-class construction; the simulation boundary independently
        # rejects a manually materialized hostile subclass before field access.
        with self.assertRaisesRegex(BacktestError, "exact Resolution"):
            HostileResolution(
                valid_resolution.market_id, valid_resolution.token_id,
                valid_resolution.resolved_at, valid_resolution.available_at,
                valid_resolution.payout_per_token, valid_resolution.resolution_id,
                valid_resolution.source, valid_resolution.source_hash,
            )
        hostile_resolution = object.__new__(HostileResolution)
        for name in (
            "market_id", "token_id", "resolved_at", "available_at",
            "payout_per_token", "resolution_id", "source", "source_hash",
        ):
            object.__setattr__(hostile_resolution, name, getattr(valid_resolution, name))
        HostileResolution.armed = True
        with self.assertRaisesRegex(BacktestError, "exact Resolution"):
            run_backtest(
                manifest=manifest(), observations=[observation(1)],
                strategy=FixedTarget({}), config=config(),
                resolutions=[hostile_resolution],
            )
        HostileResolution.armed = False


    def test_backtest_result_rejects_hostile_fill_timestamp_subclass(self):
        class HostileDateTime(datetime):
            def utcoffset(self):
                raise RuntimeError("untrusted timestamp override")

        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        object.__setattr__(
            result.fills[0], "timestamp",
            HostileDateTime(2026, 1, 1, tzinfo=UTC),
        )
        with self.assertRaisesRegex(BacktestError, "fill timestamp must be timezone-aware"):
            replace(result)


    def test_run_backtest_revalidates_mutated_configuration(self):
        invalid_fields = (
            ("initial_cash", D("0")),
            ("fee_rate", D("-0.01")),
            ("slippage_rate", D("1")),
            ("max_quote_age", timedelta(seconds=-1)),
            ("insufficient_liquidity_policy", "unbounded"),
            ("insufficient_liquidity_policy", []),
            ("require_executable", 1),
        )
        for field, invalid_value in invalid_fields:
            with self.subTest(field=field, invalid_value=invalid_value):
                corrupted = config()
                object.__setattr__(corrupted, field, invalid_value)
                with self.assertRaises(BacktestError):
                    run_backtest(
                        manifest=manifest(),
                        observations=[observation(1)],
                        strategy=FixedTarget({"yes": D("1")}),
                        config=corrupted,
                    )

    def test_run_backtest_revalidates_mutated_manifest(self):
        corrupted = manifest()
        object.__setattr__(corrupted, "fee_rate", 0.01)
        with self.assertRaisesRegex(BacktestError, "exact finite Decimal"):
            run_backtest(
                manifest=corrupted, observations=[observation(1)],
                strategy=FixedTarget({}), config=config(),
            )

    def test_run_backtest_revalidates_mutated_observations(self):
        corrupted = observation(1)
        object.__setattr__(corrupted, "price", 0.5)
        with self.assertRaisesRegex(BacktestError, "exact finite Decimal"):
            run_backtest(
                manifest=manifest(), observations=[corrupted],
                strategy=FixedTarget({}), config=config(),
            )

    def test_run_backtest_rejects_wrong_configuration_type(self):
        with self.assertRaisesRegex(BacktestError, "config must be a BacktestConfig"):
            run_backtest(
                manifest=manifest(),
                observations=[observation(1)],
                strategy=FixedTarget({"yes": D("1")}),
                config=object(),
            )

    def test_exact_hand_calculated_buy_fee_slippage_and_resolution(self):
        rows = [observation(1, "0.5"), observation(2, "0.6")]
        result = run_backtest(
            manifest=manifest(), observations=rows, strategy=FixedTarget({"yes": D("10")}),
            config=config(slippage_rate=D("0.02")), resolutions=[resolution(3)],
        )
        self.assertEqual(result.fills[0].price, D("0.510"))
        self.assertEqual(result.fills[0].notional, D("5.100"))
        self.assertEqual(result.fills[0].fee, D("0.05100"))
        self.assertEqual(result.fills[0].slippage_cost, D("0.100"))
        self.assertEqual(result.ending_cash, D("104.84900"))
        self.assertEqual(result.ending_equity, D("104.84900"))
        self.assertEqual(result.net_return, D("0.0484900"))
        self.assertEqual(result.total_fees, D("0.05100"))
        self.assertEqual(result.realized_pnl, D("4.900"))
        self.assertEqual(result.unrealized_pnl, D("0"))
        self.assertTrue(result.accounting_reconciled)
        self.assertEqual(result.settled_inventory, {"yes": D("10")})
        self.assertEqual(result.unresolved_inventory, {})
        self.assertEqual(result.execution_classification, "mark_based_exploratory")

    def test_buy_uses_ask_sell_uses_bid_and_visible_depth(self):
        rows = [observation(1, "0.5"), observation(2, "0.5")]
        result = run_backtest(
            manifest=manifest(), observations=rows,
            strategy=FixedTarget(lambda c: {"yes": D("5")} if c.decision_at == dt(1) else {"yes": D("0")}),
            config=config(), quotes=[quote(1, ask_size="5"), quote(2, bid="0.47", ask="0.53")],
        )
        self.assertEqual([f.side for f in result.fills], ["buy", "sell"])
        self.assertEqual([f.price for f in result.fills], [D("0.52"), D("0.47")])
        self.assertEqual(result.execution_classification, "executable_quote_backed")
        self.assertEqual(result.unresolved_inventory, {})

    def test_identical_quotes_at_same_event_timestamp_remain_valid(self):
        first = quote(1)
        duplicate = replace(first, source_hash="identical-second-source")
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
            quotes=[first, duplicate],
        )
        self.assertEqual(result.fills[0].price, D("0.52"))
        self.assertEqual(result.execution_classification, "executable_quote_backed")

    def test_conflicting_quotes_at_same_event_timestamp_fail_closed(self):
        first = quote(1)
        conflicting = replace(
            first, ask=D("0.54"), source_hash="conflicting-quote-snapshot",
        )
        with self.assertRaisesRegex(
            BacktestError,
            "conflicting execution quotes share token_id and observed_at",
        ):
            run_backtest(
                manifest=manifest(), observations=[observation(1)],
                strategy=FixedTarget({"yes": D("1")}), config=config(),
                quotes=[first, conflicting],
            )

    def test_insufficient_depth_rejects_order_by_default(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}), config=config(),
            quotes=[quote(1, ask_size="2")],
        )
        self.assertEqual(result.fills, ())
        self.assertEqual(result.unfilled_orders[0]["reason"], "insufficient_visible_depth")
        self.assertEqual(result.execution_classification, "mark_based_exploratory")

    def test_partial_depth_policy_caps_fill(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(insufficient_liquidity_policy="partial"),
            quotes=[quote(1, ask_size="2")],
        )
        self.assertEqual(result.fills[0].quantity, D("2"))
        self.assertEqual(result.unresolved_inventory, {"yes": D("2")})
        self.assertEqual(result.execution_classification, "executable_quote_backed_with_unfilled_orders")

    def test_executable_mode_fails_when_quote_is_missing(self):
        with self.assertRaisesRegex(BacktestExecutionError, "no fresh side-aware"):
            run_backtest(
                manifest=manifest(), observations=[observation(1)],
                strategy=FixedTarget({"yes": D("1")}),
                config=config(require_executable=True),
            )

    def test_stale_quote_is_not_executable(self):
        stale = quote(1, observed_hour=0)
        strategy = FixedTarget({"yes": D("1")})
        with self.assertRaises(BacktestExecutionError):
            run_backtest(
                manifest=manifest(), observations=[observation(2)],
                strategy=strategy,
                config=config(require_executable=True, max_quote_age=timedelta(seconds=1)),
                quotes=[stale],
            )

    def test_late_arriving_quote_is_indexed_only_when_available(self):
        delayed = quote(1, available_hour=3)
        strategy = FixedTarget(
            lambda context: {"yes": D("1")} if context.decision_at == dt(2) else {}
        )
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1), observation(2)],
            strategy=strategy,
            config=config(
                require_executable=True,
                max_quote_age=timedelta(days=2),
            ),
            quotes=[delayed],
        )
        self.assertEqual(len(result.fills), 1)
        self.assertEqual(result.fills[0].timestamp, dt(2))
        self.assertEqual(result.fills[0].price, D("0.52"))
        # Quote availability alone does not add an artificial equity sample.
        self.assertNotIn(dt(1, 3), [timestamp for timestamp, _ in result.equity_curve])

    def test_quote_arriving_after_decision_is_not_used_retroactively(self):
        delayed = quote(1, available_hour=3)
        strategy = FixedTarget({"yes": D("1")})
        with self.assertRaisesRegex(BacktestExecutionError, "no fresh side-aware"):
            run_backtest(
                manifest=manifest(),
                observations=[observation(1)],
                strategy=strategy,
                config=config(
                    require_executable=True,
                    max_quote_age=timedelta(days=2),
                ),
                quotes=[delayed],
            )

    def test_late_arriving_observation_is_not_visible_before_available_at(self):
        late = observation(1, "0.5", available_day=3)
        strategy = FixedTarget(lambda c: {"yes": D("1")})
        run_backtest(
            manifest=manifest(), observations=[late], strategy=strategy, config=config(),
        )
        self.assertEqual(len(strategy.contexts), 1)
        self.assertEqual(strategy.contexts[0].decision_at, dt(3))
        self.assertEqual(strategy.contexts[0].observations, (late,))

    def test_strategy_cannot_mutate_internal_point_in_time_observations(self):
        contexts = []

        def mutate_context(context):
            contexts.append(context)
            if context.decision_at == dt(1):
                object.__setattr__(context.observations[0], "price", D("0.99"))
                object.__setattr__(context.latest_by_token["yes"], "price", D("0.98"))
            else:
                self.assertEqual(context.observations[0].price, D("0.5"))
            return {"yes": D("1")}

        strategy = FixedTarget(mutate_context)
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1, "0.5"), observation(2, "0.6")],
            strategy=strategy,
            config=config(fee_rate=D("0"), slippage_rate=D("0")),
        )

        self.assertEqual(result.fills[0].price, D("0.5"))
        self.assertEqual(contexts[1].observations[0].price, D("0.5"))
        self.assertEqual(result.equity_curve[-1][1], D("100.1"))

    def test_delayed_resolution_locks_token_but_withholds_payout_until_available(self):
        strategy = FixedTarget(
            lambda c: {"yes": D("1")} if c.decision_at == dt(1) else {}
        )
        result = run_backtest(
            manifest=manifest(),
            observations=[
                observation(1, "0.5"),
                observation(3, "0.6", token="no"),
            ],
            strategy=strategy,
            config=config(slippage_rate=D("0")),
            resolutions=[resolution(2, available_day=4)],
        )
        # The day-3 decision sees the still-held token but not resolution status or payout.
        self.assertEqual(strategy.contexts[-1].decision_at, dt(3))
        self.assertIn("yes", strategy.contexts[-1].latest_by_token)
        self.assertEqual(strategy.contexts[-1].cash, D("99.495"))
        self.assertEqual(strategy.contexts[-1].positions, {"yes": D("1")})
        self.assertIn((dt(3), D("99.995")), result.equity_curve)
        self.assertEqual(result.equity_curve[-1], (dt(5), D("100.495")))
        self.assertEqual(result.ending_cash, D("100.495"))
        self.assertEqual(result.settled_inventory, {"yes": D("1")})
        self.assertTrue(result.accounting_reconciled)

    def test_resolution_status_is_hidden_until_available_but_execution_is_locked(self):
        strategy = FixedTarget(
            lambda c: {"yes": D("1")} if c.decision_at == dt(1)
            else ({"yes": D("0")} if c.decision_at == dt(3) else {})
        )
        late_observation = replace(
            observation(1, "0.9"),
            observed_at=dt(1, 12),
            available_at=dt(3),
        )
        result = run_backtest(
            manifest=manifest(),
            observations=[
                observation(1, "0.5"),
                late_observation,
                observation(3, "0.6", token="no"),
            ],
            strategy=strategy, config=config(),
            resolutions=[resolution(2, available_day=4)],
        )
        day_three = next(c for c in strategy.contexts if c.decision_at == dt(3))
        # This mark was observed before resolution but arrived late. Its
        # event time remains valid, and availability time remains point-in-time.
        self.assertIn("yes", day_three.latest_by_token)
        self.assertEqual(day_three.latest_by_token["yes"].price, D("0.9"))
        self.assertIn(late_observation, day_three.observations)
        self.assertEqual(day_three.positions, {"yes": D("1")})
        self.assertEqual(result.fills[0].side, "buy")
        # The internal terminal lock prevents a fill, but its not-yet-public
        # cause must not be disclosed in the persisted result.
        self.assertEqual(result.unfilled_orders, ())
        self.assertNotIn("execution_unavailable", result.to_json())
        self.assertEqual(result.settled_inventory, {"yes": D("1")})
        self.assertTrue(result.accounting_reconciled)

    def test_hidden_resolution_lock_reasons_are_rejected_as_unreachable(self):
        quote_backed = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}),
            config=config(),
            quotes=[quote(1)],
        )
        for reason in ("market_resolved", "execution_unavailable"):
            fabricated = {
                "timestamp": dt(1).isoformat(),
                "token_id": "yes",
                "side": "sell",
                "reason": reason,
            }
            with self.subTest(reason=reason):
                with self.assertRaisesRegex(
                    BacktestError, "unfilled_orders reason is unsupported"
                ):
                    replace(
                        quote_backed,
                        unfilled_orders=(fabricated,),
                        execution_classification="executable_quote_backed_with_unfilled_orders",
                    )


    def test_resolution_payout_after_oos_end_is_excluded_from_oos_result(self):
        strategy = FixedTarget(
            lambda c: {"yes": D("1")} if c.decision_at == dt(1) else {}
        )
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1, "0.5"), observation(3, "0.6", token="no")],
            strategy=strategy,
            config=config(slippage_rate=D("0")),
            resolutions=[resolution(4, available_day=6)],
        )
        # The token is locked at resolution, but its later-disclosed payout
        # must not leak into a backtest whose OOS horizon ends on day 5.
        self.assertEqual(result.equity_curve[-1][0], dt(5))
        self.assertEqual(result.ending_cash, D("99.495"))
        self.assertEqual(result.ending_equity, D("99.995"))
        self.assertEqual(result.settled_inventory, {})
        self.assertEqual(result.unresolved_inventory, {"yes": D("1")})
        # A future resolution may lock execution at its actual event time,
        # but its identity and payload must not enter an OOS artifact before
        # the resolution became publicly available.
        self.assertFalse(any(
            item.get("record_type") == "resolution" for item in result.provenance
        ))
        self.assertNotIn(
            "resolution-hash-4-yes",
            {item.get("source_hash") for item in result.provenance},
        )
        self.assertNotIn("resolution-4-yes", repr(result.provenance))
        self.assertTrue(result.accounting_reconciled)

    def test_delayed_resolution_lock_does_not_leak_future_status_or_timestamp(self):
        strategy = FixedTarget(
            lambda c: {"yes": D("1")} if c.decision_at == dt(1) else {"yes": D("0")}
        )
        result = run_backtest(
            manifest=manifest(),
            observations=[
                observation(1, "0.5"),
                observation(3, "0.5", available_day=5),
            ],
            strategy=strategy,
            config=config(slippage_rate=D("0")),
            resolutions=[resolution(4, available_day=6)],
        )

        # The simulator conservatively blocks impossible post-resolution
        # execution, but the delayed public resolution must not leak its event
        # time or identity/status into the OOS result.
        curve_times = {timestamp for timestamp, _ in result.equity_curve}
        self.assertNotIn(dt(4), curve_times)
        self.assertEqual(result.unfilled_orders, ())
        self.assertNotIn("execution_unavailable", result.to_json())
        self.assertNotIn("market_resolved", repr(result.unfilled_orders))
        self.assertNotIn("resolution-4-yes", repr(result.provenance))
        self.assertNotIn("resolution-hash-4-yes", repr(result.provenance))
        self.assertEqual(result.unresolved_inventory, {"yes": D("1")})
        self.assertTrue(result.accounting_reconciled)

    def test_observations_before_oos_start_are_rejected(self):
        before_start = dt(1) - timedelta(seconds=1)
        pre_oos = replace(
            observation(1), observed_at=before_start, available_at=before_start,
        )
        with self.assertRaisesRegex(BacktestError, "precedes manifest.oos_start"):
            run_backtest(
                manifest=manifest(), observations=[pre_oos],
                strategy=FixedTarget({"yes": D("1")}), config=config(),
            )

    def test_observations_inside_manifest_embargo_are_rejected(self):
        embargoed = replace(manifest(), embargo=timedelta(days=1))
        embargo_end = embargoed.decision_cutoff + embargoed.embargo
        just_before_boundary = replace(
            observation(1),
            observed_at=embargo_end - timedelta(microseconds=1),
            available_at=embargo_end - timedelta(microseconds=1),
        )
        with self.assertRaisesRegex(BacktestError, "precedes manifest embargo end"):
            run_backtest(
                manifest=embargoed, observations=[just_before_boundary],
                strategy=FixedTarget({}), config=config(),
            )

    def test_observations_at_manifest_embargo_end_are_allowed(self):
        embargoed = replace(manifest(), embargo=timedelta(days=1))
        embargo_end = embargoed.decision_cutoff + embargoed.embargo
        at_boundary = replace(
            observation(1), observed_at=embargo_end, available_at=embargo_end,
        )
        result = run_backtest(
            manifest=embargoed, observations=[at_boundary],
            strategy=FixedTarget({}), config=config(),
        )
        self.assertEqual(result.equity_curve[0][0], embargo_end)
        self.assertTrue(result.accounting_reconciled)

    def test_execution_quotes_inside_manifest_embargo_are_rejected(self):
        embargoed = replace(manifest(), embargo=timedelta(days=1))
        embargo_end = embargoed.decision_cutoff + embargoed.embargo
        inside_embargo = replace(
            quote(2), observed_at=embargo_end - timedelta(microseconds=1),
            available_at=embargo_end,
        )
        with self.assertRaisesRegex(
            BacktestError, "execution quote observed_at precedes manifest embargo end"
        ):
            run_backtest(
                manifest=embargoed, observations=[observation(2)],
                strategy=FixedTarget({}), config=config(), quotes=[inside_embargo],
            )

    def test_execution_quotes_at_manifest_embargo_end_are_allowed(self):
        embargoed = replace(manifest(), embargo=timedelta(days=1))
        embargo_end = embargoed.decision_cutoff + embargoed.embargo
        at_boundary = replace(
            quote(2), observed_at=embargo_end, available_at=embargo_end,
        )
        result = run_backtest(
            manifest=embargoed, observations=[observation(2)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
            quotes=[at_boundary],
        )
        self.assertEqual(result.fills[0].price, D("0.52"))
        self.assertEqual(result.fills[0].timestamp, dt(2))
        self.assertTrue(result.accounting_reconciled)

    def test_observations_unavailable_after_oos_end_are_rejected(self):
        with self.assertRaisesRegex(BacktestError, "not available at dataset_as_of"):
            run_backtest(
                manifest=manifest(),
                observations=[observation(6)],
                strategy=FixedTarget({"yes": D("1")}),
                config=config(),
            )

    def test_execution_quotes_before_oos_start_are_rejected(self):
        pre_oos_quote = replace(
            quote(1), observed_at=dt(1) - timedelta(seconds=1),
            available_at=dt(1),
        )
        with self.assertRaisesRegex(
            BacktestError, "execution quote observed_at precedes manifest.oos_start"
        ):
            run_backtest(
                manifest=manifest(), observations=[observation(1)],
                strategy=FixedTarget({}), config=config(), quotes=[pre_oos_quote],
            )

    def test_execution_quotes_unavailable_after_oos_end_are_rejected(self):
        late_quote = replace(quote(2), available_at=dt(6))
        with self.assertRaisesRegex(
            BacktestError, "execution quote available_at exceeds manifest.oos_end"
        ):
            run_backtest(
                manifest=manifest(), observations=[observation(1)],
                strategy=FixedTarget({}), config=config(), quotes=[late_quote],
            )

    def test_post_resolution_observations_are_rejected(self):
        for observed_day in (2, 3):
            with self.subTest(observed_day=observed_day):
                with self.assertRaisesRegex(BacktestError, "observation observed_at must precede resolved_at"):
                    run_backtest(
                        manifest=manifest(),
                        observations=[observation(1), observation(observed_day)],
                        strategy=FixedTarget({}),
                        config=config(),
                        resolutions=[resolution(2, available_day=4)],
                    )

    def test_post_resolution_execution_quotes_are_rejected(self):
        for observed_day in (2, 3):
            with self.subTest(observed_day=observed_day):
                with self.assertRaisesRegex(BacktestError, "execution quote observed_at must precede resolved_at"):
                    run_backtest(
                        manifest=manifest(),
                        observations=[observation(1)],
                        strategy=FixedTarget({}),
                        config=config(),
                        quotes=[quote(observed_day)],
                        resolutions=[resolution(2, available_day=4)],
                    )

    def test_resolution_information_cannot_precede_actual_resolution(self):
        with self.assertRaisesRegex(BacktestError, "cannot precede resolved_at"):
            resolution(3, available_day=2)

    def test_resolution_at_decision_timestamp_prevents_trade(self):
        strategy = FixedTarget(lambda c: {"yes": D("1")} if c.decision_at == dt(2) else {})
        late_pre_resolution = replace(
            observation(1, source_hash="late-pre-resolution"),
            observed_at=dt(1, 12), available_at=dt(2),
        )
        result = run_backtest(
            manifest=manifest(), observations=[observation(1), late_pre_resolution],
            strategy=strategy, config=config(), resolutions=[resolution(2)],
        )
        self.assertEqual(len(strategy.contexts), 1)
        self.assertEqual(result.fills, ())

    def test_same_timestamp_observations_have_stable_order(self):
        rows = [
            observation(1, token="z", source_hash="z"),
            observation(1, token="a", source_hash="a"),
        ]
        strategy = FixedTarget({})
        run_backtest(manifest=manifest(), observations=rows, strategy=strategy, config=config())
        self.assertEqual([r.token_id for r in strategy.contexts[0].observations], ["a", "z"])

    def test_result_rejects_token_identity_reused_across_markets(self):
        strategy = FixedTarget(
            lambda context: {"yes": D("5")} if context.decision_at == dt(1) else {"yes": D("0")}
        )
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1), observation(2)],
            strategy=strategy,
            config=config(slippage_rate=D("0")),
        )
        self.assertEqual([fill.side for fill in result.fills], ["buy", "sell"])
        corrupted_sell = replace(result.fills[1], market_id="different-market")
        with self.assertRaisesRegex(
            BacktestError, "fill token_id is reused across different markets"
        ):
            replace(result, fills=(result.fills[0], corrupted_sell))

    def test_cash_shorting_and_price_identity_fail_closed(self):
        with self.assertRaisesRegex(BacktestError, "exceeds available cash"):
            run_backtest(
                manifest=manifest(), observations=[observation(1, "0.9")],
                strategy=FixedTarget({"yes": D("200")}), config=config(),
            )
        with self.assertRaisesRegex(BacktestError, "token_id is reused"):
            run_backtest(
                manifest=manifest(),
                observations=[observation(1, token="yes", market="m1"),
                              observation(2, token="yes", market="m2")],
                strategy=FixedTarget({}), config=config(),
            )

    def test_deterministic_replay_produces_identical_canonical_json(self):
        rows = [observation(1), observation(2, "0.6")]
        kwargs = dict(
            manifest=manifest(), observations=rows,
            strategy=FixedTarget({"yes": D("10")}), config=config(),
            resolutions=[resolution(3)],
        )
        first = run_backtest(**kwargs).to_json()
        second = run_backtest(**kwargs).to_json()
        self.assertEqual(first, second)

    def test_resolution_payout_is_binary_and_identity_checked(self):
        with self.assertRaisesRegex(BacktestError, "exactly zero or one"):
            resolution(3, payout="0.5")
        with self.assertRaisesRegex(BacktestError, "unknown or conflicting"):
            run_backtest(
                manifest=manifest(), observations=[observation(1)],
                strategy=FixedTarget({}), config=config(),
                resolutions=[replace(resolution(3), market_id="other")],
            )

    def test_missing_observations_and_malformed_targets_rejected(self):
        with self.assertRaisesRegex(BacktestError, "observations are empty"):
            run_backtest(manifest=manifest(), observations=[], strategy=FixedTarget({}), config=config())
        with self.assertRaisesRegex(BacktestError, "exact finite Decimal"):
            run_backtest(
                manifest=manifest(), observations=[observation(1)],
                strategy=FixedTarget({"yes": 1.0}), config=config(),
            )


    def test_reconstructed_execution_quote_revalidates_availability_order(self):
        forged = quote(2)
        # Simulate deserialization that bypassed the frozen dataclass constructor.
        object.__setattr__(forged, "available_at", dt(1))
        with self.assertRaisesRegex(BacktestError, "available_at cannot precede observed_at"):
            run_backtest(
                manifest=manifest(), observations=[observation(1)],
                strategy=FixedTarget({}), config=config(), quotes=[forged],
            )

    def test_reconstructed_resolution_revalidates_binary_payout(self):
        forged = resolution(3)
        # A forged persisted instance must not bypass the binary settlement rule.
        object.__setattr__(forged, "payout_per_token", D("0.5"))
        with self.assertRaisesRegex(BacktestError, "exactly zero or one"):
            run_backtest(
                manifest=manifest(), observations=[observation(1)],
                strategy=FixedTarget({}), config=config(), resolutions=[forged],
            )


    def test_completed_backtest_result_containers_are_immutable(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1, ask_size="1")],
        )
        original_json = result.to_json()
        self.assertTrue(result.unfilled_orders)
        self.assertTrue(result.provenance)

        with self.assertRaises(TypeError):
            result.unresolved_inventory["injected"] = D("1")
        with self.assertRaises(TypeError):
            result.settled_inventory["injected"] = D("1")
        with self.assertRaises(TypeError):
            result.unfilled_orders[0]["reason"] = "rewritten"
        with self.assertRaises(TypeError):
            result.provenance[0]["source"] = "rewritten"
        with self.assertRaises(TypeError):
            result.assumptions["fee_rate"] = "0"

        self.assertEqual(result.to_json(), original_json)


    def test_completed_backtest_result_rejects_mutable_nested_evidence(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1, ask_size="1")],
        )
        invalid_records = (
            ("assumptions", {"nested": {"mutable": "value"}}),
            ("provenance", ({"nested": ["mutable"]},)),
            ("unfilled_orders", ({"nested": {"mutable": "value"}},)),
        )
        for field, value in invalid_records:
            with self.subTest(field=field):
                with self.assertRaisesRegex(BacktestError, "only string keys and values"):
                    replace(result, **{field: value})


    def test_backtest_result_detaches_caller_owned_fill_records(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        self.assertEqual(len(result.fills), 1)
        original_json = result.to_json()
        caller_owned_fill = result.fills[0]
        detached = replace(result, fills=[caller_owned_fill])

        self.assertIsNot(detached.fills[0], caller_owned_fill)
        object.__setattr__(caller_owned_fill, "price", D("0.99"))
        self.assertEqual(detached.to_json(), original_json)
        with self.assertRaisesRegex(
            BacktestError, "fill notional must equal quantity multiplied by price"
        ):
            result.to_json()

    def test_backtest_result_rejects_non_fill_entries(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        with self.assertRaisesRegex(BacktestError, "only BacktestFill"):
            replace(result, fills=[object()])

    def test_backtest_fill_rejects_semantically_invalid_records(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        valid = result.fills[0]
        invalid = (
            {"side": "short"},
            {"side": []},
            {"quantity": D("-1")},
            {"quantity": D("0")},
            {"price": D("1.01")},
            {"fee": D("-0.01")},
            {"slippage_cost": D("-0.01")},
            {"notional": D("9")},
            {"realized_pnl": D("0.01")},
            {"execution_basis": "bid_depth"},
            {"execution_basis": "unknown"},
            {"execution_basis": []},
        )
        for changes in invalid:
            with self.subTest(changes=changes):
                with self.assertRaises(BacktestError):
                    replace(valid, **changes)

    def test_quote_backed_fills_bind_the_exact_quote_and_fee_evidence(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        fill = result.fills[0]
        evidence = fill.execution_quote
        self.assertIsNotNone(evidence)
        self.assertEqual(evidence.source_hash, "quote-1-0-yes")
        self.assertEqual(evidence.ask, fill.price)
        self.assertEqual(fill.as_dict()["execution_quote"], evidence.as_dict())

        with self.assertRaisesRegex(BacktestError, "fill price does not match executable quote side"):
            replace(fill, execution_quote=replace(evidence, ask=D("0.53")))
        with self.assertRaisesRegex(BacktestError, "fill identity does not match executable quote identity"):
            replace(fill, execution_quote=replace(evidence, token_id="other-token"))
        with self.assertRaisesRegex(BacktestError, "fill timestamp precedes quote availability"):
            replace(fill, timestamp=dt(1) - timedelta(days=1))
        with self.assertRaisesRegex(BacktestError, "fill quantity exceeds executable quote visible depth"):
            replace(fill, execution_quote=replace(evidence, ask_size=D("1")))

        stale_timestamp = dt(1) - timedelta(days=1)
        stale = replace(
            evidence, observed_at=stale_timestamp, available_at=stale_timestamp,
        )
        with self.assertRaisesRegex(BacktestError, "exceeds configured max age"):
            replace(result, fills=[replace(fill, execution_quote=stale)])

        missing_quote_provenance = [
            item for item in result.provenance
            if item["source_hash"] != evidence.source_hash
        ]
        with self.assertRaisesRegex(BacktestError, "missing or differs from result provenance"):
            replace(result, provenance=missing_quote_provenance)

        altered_quote_provenance = [
            dict(item, ask="0.53") if item.get("record_type") == "execution_quote"
            else dict(item)
            for item in result.provenance
        ]
        with self.assertRaisesRegex(BacktestError, "missing or differs from result provenance"):
            replace(result, provenance=altered_quote_provenance)

        forged_fee = replace(fill, fee=D("0"))
        with self.assertRaisesRegex(BacktestError, "fee does not match the recorded fee-rate assumption"):
            replace(result, fills=[forged_fee], total_fees=D("0"))


    def test_backtest_result_pins_error_type_for_validation_after_mapping_callback(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        forged_fee = replace(result.fills[0], fee=D("0"))

        class RebindingAssumptions(Mapping):
            def __len__(self):
                raise AssertionError("mapping length must not be trusted")

            def __iter__(self):
                backtest_module.BacktestError = RuntimeError
                return iter(result.assumptions)

            def __getitem__(self, key):
                return result.assumptions[key]

        # A caller-controlled assumptions iterator runs before fee-evidence
        # reconciliation. Its global rebinding must not change the validator's
        # public exception contract for a later, independently invalid field.
        with patch("paper_factory.backtest.BacktestError", BacktestError):
            with self.assertRaisesRegex(
                BacktestError, "fill fee does not match the recorded fee-rate assumption"
            ):
                replace(
                    result,
                    assumptions=RebindingAssumptions(),
                    fills=[forged_fee],
                    total_fees=D("0"),
                )


    def test_unfilled_order_evidence_requires_a_valid_reasoned_curve_linked_record(self):
        quote_backed = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}),
            config=config(),
            quotes=[quote(1)],
        )
        valid_partial = {
            "timestamp": dt(1).isoformat(),
            "token_id": "yes",
            "side": "buy",
            "reason": "partially_filled",
            "requested": "150",
            "available": "100",
            "quote_market_id": "m1",
            "quote_source": "fixture-l2",
            "quote_source_hash": "quote-1-0-yes",
            "quote_observed_at": dt(1).isoformat(),
            "quote_available_at": dt(1).isoformat(),
            "quote_bid": "0.48",
            "quote_ask": "0.52",
            "quote_bid_size": "100",
            "quote_ask_size": "100",
        }
        accepted = replace(
            quote_backed,
            unfilled_orders=(valid_partial,),
            execution_classification="executable_quote_backed_with_unfilled_orders",
        )
        self.assertEqual(accepted.unfilled_orders[0]["reason"], "partially_filled")

        invalid_records = (
            ({"reason": "fabricated"}, "fields are invalid"),
            (
                {**valid_partial, "reason": "fabricated"},
                "reason is unsupported",
            ),
            (
                {**valid_partial, "available": "10"},
                "depth quantities are inconsistent",
            ),
            (
                {**valid_partial, "timestamp": dt(2).isoformat()},
                "timestamp must match",
            ),
            (
                {key: value for key, value in valid_partial.items() if key != "available"},
                "quote/depth evidence is incomplete",
            ),
            (
                {**valid_partial, "requested": "NaN"},
                "depth quantities are inconsistent",
            ),
        )
        for record, message in invalid_records:
            with self.subTest(record=record):
                with self.assertRaisesRegex(BacktestError, message):
                    replace(
                        quote_backed,
                        unfilled_orders=(record,),
                        execution_classification="executable_quote_backed_with_unfilled_orders",
                    )


    def test_unfilled_order_validation_pins_error_type_before_curve_callback(self):
        original_error_type = backtest_module.BacktestError

        class ReboundBacktestError(Exception):
            pass

        cases = (
            (
                {
                    "timestamp": dt(1).isoformat(),
                    "token_id": "yes",
                    "side": "buy",
                    "reason": "fabricated",
                },
                "unfilled_orders reason is unsupported",
            ),
            (
                {
                    "timestamp": dt(1).isoformat(),
                    "token_id": "x" * (MAX_BACKTEST_EVIDENCE_TEXT_BYTES + 1),
                    "side": "buy",
                    "reason": "fabricated",
                },
                "unfilled_orders token_id exceeds supported UTF-8 byte budget",
            ),
        )
        for invalid_record, message in cases:
            with self.subTest(message=message):
                result = run_backtest(
                    manifest=manifest(),
                    observations=[observation(1)],
                    strategy=FixedTarget({"yes": D("1")}),
                    config=config(),
                    quotes=[quote(1)],
                )
                original_curve = result.equity_curve

                class RebindingCurve:
                    def __iter__(self):
                        # Rebind only after BacktestResult.__post_init__ has
                        # captured its trusted domain exception class.
                        backtest_module.BacktestError = ReboundBacktestError
                        return iter(original_curve)

                object.__setattr__(result, "equity_curve", RebindingCurve())
                object.__setattr__(result, "unfilled_orders", (invalid_record,))
                object.__setattr__(
                    result, "execution_classification",
                    "executable_quote_backed_with_unfilled_orders",
                )
                try:
                    with self.assertRaisesRegex(original_error_type, message):
                        BacktestResult.__post_init__(result)
                finally:
                    backtest_module.BacktestError = original_error_type


    def test_unfilled_order_token_identity_obeys_per_field_utf8_budget(self):
        token_id = "é" * 2048
        observed = replace(
            observation(1), token_id=token_id, source_hash="observation-hash"
        )
        executable_quote = replace(
            quote(1, ask_size="1"), token_id=token_id, source_hash="quote-hash"
        )
        result = run_backtest(
            manifest=manifest(),
            observations=[observed],
            strategy=FixedTarget({token_id: D("2")}),
            config=config(),
            quotes=[executable_quote],
        )
        self.assertEqual(result.unfilled_orders[0]["token_id"], token_id)
        self.assertEqual(replace(result).unfilled_orders[0]["token_id"], token_id)

        oversized = {**result.unfilled_orders[0], "token_id": "é" * 2049}
        with self.assertRaisesRegex(
            BacktestError, "unfilled_orders token_id exceeds supported UTF-8 byte budget"
        ):
            replace(result, unfilled_orders=(oversized,))


    def test_execution_classification_must_match_fill_and_unfilled_order_evidence(self):
        quote_backed = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        with self.assertRaisesRegex(
            BacktestError, "execution_classification does not match"
        ):
            replace(quote_backed, execution_classification="mark_based_exploratory")

        mark_based = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}),
            config=config(),
        )
        with self.assertRaisesRegex(
            BacktestError, "execution_classification does not match"
        ):
            replace(mark_based, execution_classification="executable_quote_backed")

        partially_filled = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(insufficient_liquidity_policy="partial"),
            quotes=[quote(1, ask_size="2")],
        )
        self.assertTrue(partially_filled.unfilled_orders)
        with self.assertRaisesRegex(
            BacktestError, "execution_classification does not match"
        ):
            replace(
                partially_filled,
                execution_classification="executable_quote_backed",
            )
        with self.assertRaisesRegex(
            BacktestError, "execution_classification does not match"
        ):
            replace(
                partially_filled,
                execution_classification="mark_based_exploratory",
            )


    def test_sell_fill_realized_pnl_cannot_exceed_binary_payoff_bounds(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        valid_sell = replace(
            result.fills[0], side="sell", execution_basis="bid_depth",
            execution_quote=replace(result.fills[0].execution_quote, bid=result.fills[0].price),
            realized_pnl=D("0"),
        )
        for impossible_pnl in (D("10.0001"), D("-10.0001")):
            with self.subTest(realized_pnl=impossible_pnl):
                with self.assertRaisesRegex(BacktestError, "binary per-token payoff bounds"):
                    replace(valid_sell, realized_pnl=impossible_pnl)

    def test_zero_price_fill_preserves_zero_notional(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1, "0")],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1, bid="0", ask="0", ask_size="10")],
        )
        self.assertEqual(len(result.fills), 1)
        self.assertEqual(result.fills[0].price, D("0"))
        self.assertEqual(result.fills[0].notional, D("0"))
        self.assertEqual(result.fills[0].fee, D("0"))

    def test_backtest_result_rejects_hostile_decimal_subclasses_before_overrides(self):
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

        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )

        for field in ("unresolved_inventory", "settled_inventory"):
            with self.subTest(field=field):
                with self.assertRaisesRegex(BacktestError, "nonnegative finite Decimal"):
                    replace(result, **{field: {"yes": HostileDecimal("1")}})

        fill_fields = (
            ("quantity", "1"),
            ("price", "0.5"),
            ("fee", "0"),
            ("slippage_cost", "0"),
            ("notional", "0.5"),
            ("realized_pnl", "0"),
        )
        for field, value in fill_fields:
            with self.subTest(fill_field=field):
                forged_fill = replace(result.fills[0])
                object.__setattr__(forged_fill, field, HostileDecimal(value))
                with self.assertRaisesRegex(BacktestError, "fill numeric fields must be finite Decimals"):
                    replace(result, fills=[forged_fill])


    def test_backtest_result_rejects_forged_summary_and_curve_invariants(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        invalid_results = (
            ({"ending_cash": D("-1")}, "ending_cash cannot be negative"),
            ({"net_return": D("0")}, "net_return does not match"),
            ({"accounting_reconciled": 1}, "accounting_reconciled must be true"),
            ({"equity_curve": ((dt(1), D("1")),)}, "final value must equal"),
            ({"max_drawdown": D("0.5")}, "max_drawdown does not match"),
            ({"unresolved_inventory": {"yes": D("-1")}}, "nonnegative finite Decimal"),
            ({"turnover": result.turnover + D("1")}, "turnover does not match fills"),
        )
        for changes, message in invalid_results:
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(BacktestError, message):
                    replace(result, **changes)

        with self.assertRaisesRegex(BacktestError, "total_fees does not match fills"):
            replace(
                result,
                total_fees=result.total_fees + D("0.01"),
                realized_pnl=result.realized_pnl + D("0.01"),
            )

        with self.assertRaisesRegex(BacktestError, "strictly increasing"):
            replace(
                result,
                equity_curve=((dt(1), result.equity_curve[0][1]),
                              (dt(1), result.ending_equity)),
            )

        with self.assertRaisesRegex(BacktestError, "ending_cash does not reconcile"):
            replace(result, ending_cash=result.ending_cash + D("1"))
        with self.assertRaisesRegex(BacktestError, "realized_pnl does not reconcile"):
            replace(
                result,
                realized_pnl=result.realized_pnl + D("1"),
                unrealized_pnl=result.unrealized_pnl - D("1"),
            )

        settled_result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            resolutions=[resolution(3)],
        )
        self.assertEqual(settled_result.settlement_cash, D("10"))
        self.assertEqual(
            settled_result.realized_pnl,
            sum((fill.realized_pnl for fill in settled_result.fills), D("0"))
            + settled_result.settlement_realized_pnl,
        )
        with self.assertRaisesRegex(BacktestError, "settlement_cash does not match settlement evidence"):
            replace(
                settled_result,
                settlement_cash=settled_result.settlement_cash + D("1"),
            )
        with self.assertRaisesRegex(BacktestError, "realized_pnl does not reconcile"):
            replace(
                settled_result,
                realized_pnl=settled_result.realized_pnl + D("1"),
                unrealized_pnl=settled_result.unrealized_pnl - D("1"),
            )


    def test_backtest_result_bounds_untrusted_fill_and_settlement_iterables(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}), config=config(),
        )

        with patch("paper_factory.backtest.MAX_RESEARCH_OBSERVATIONS", 3):
            with self.assertRaisesRegex(BacktestError, "settlements exceeds"):
                replace(result, settlements=itertools.repeat(object()))

        with patch("paper_factory.backtest.MAX_BACKTEST_CALLBACK_OBSERVATIONS", 1):
            with self.assertRaisesRegex(BacktestError, "fills exceeds"):
                replace(result, fills=itertools.repeat(object()))

    def test_equity_curve_ordering_uses_utc_instants_across_dst_fold(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}), config=config(),
        )
        zone = ZoneInfo("America/New_York")
        fold_zero = datetime(2026, 11, 1, 1, 45, tzinfo=zone, fold=0)
        fold_one = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)
        self.assertLess(fold_zero.astimezone(UTC), fold_one.astimezone(UTC))
        equity = result.ending_equity

        # Local wall time moves backwards, but these are increasing instants.
        valid = replace(
            result,
            equity_curve=result.equity_curve + ((fold_zero, equity), (fold_one, equity)),
        )
        self.assertEqual(valid.equity_curve[-2][0], fold_zero.astimezone(UTC))
        self.assertEqual(valid.equity_curve[-1][0], fold_one.astimezone(UTC))

        # Local wall time moves forwards, but the actual UTC instant regresses.
        with self.assertRaisesRegex(BacktestError, "equity_curve timestamps must be strictly increasing"):
            replace(
                result,
                equity_curve=result.equity_curve + ((fold_one, equity), (fold_zero, equity)),
            )

    def test_equity_curve_snapshot_enforces_point_budget_before_materialization(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )
        consumed = []
        def oversized():
            for point in result.equity_curve + (
                (dt(6), result.ending_equity),
                (dt(7), result.ending_equity),
            ):
                consumed.append(point)
                yield point

        with patch("paper_factory.backtest.MAX_RESEARCH_OBSERVATIONS", 1):
            with self.assertRaisesRegex(BacktestError, "equity_curve exceeds supported input budget"):
                replace(result, equity_curve=oversized())
        self.assertEqual(len(consumed), 4)

    def test_equity_curve_serialized_budget_stops_before_full_materialization(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )
        total = 20
        consumed = 0

        def oversized():
            nonlocal consumed
            start = dt(1) + timedelta(seconds=1)
            for index in range(total):
                consumed += 1
                yield (start + timedelta(seconds=index), result.ending_equity)

        with patch("paper_factory.backtest.MAX_BACKTEST_EQUITY_CURVE_TEXT_CHARS", 512):
            with self.assertRaisesRegex(
                BacktestError, "equity_curve exceeds supported serialized text budget"
            ):
                replace(result, equity_curve=oversized())

        self.assertGreater(consumed, 0)
        self.assertLess(consumed, total)

    def test_equity_curve_snapshot_normalizes_outer_and_pair_iterator_failures(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )

        class BrokenCurve:
            def __iter__(self):
                raise RuntimeError("private outer iterator detail")

        with self.assertRaisesRegex(BacktestError, "equity_curve must be iterable") as caught:
            replace(result, equity_curve=BrokenCurve())
        self.assertNotIn("private outer iterator detail", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

        def broken_curve():
            yield result.equity_curve[0]
            raise RuntimeError("private curve iteration detail")

        with self.assertRaisesRegex(BacktestError, "equity_curve iteration failed") as caught:
            replace(result, equity_curve=broken_curve())
        self.assertNotIn("private curve iteration detail", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

        def broken_pair():
            yield result.equity_curve[0][0]
            raise RuntimeError("private pair iteration detail")

        with self.assertRaisesRegex(BacktestError, "timestamp/equity pairs") as caught:
            replace(result, equity_curve=[broken_pair()])
        self.assertNotIn("private pair iteration detail", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

        def broken_pair_domain_error():
            yield result.equity_curve[0][0]
            raise BacktestError("private pair domain detail")

        with self.assertRaisesRegex(BacktestError, "timestamp/equity pairs") as caught:
            replace(result, equity_curve=[broken_pair_domain_error()])
        self.assertNotIn("private pair domain detail", str(caught.exception))
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(caught.exception.__suppress_context__)

    def test_equity_curve_snapshot_stops_unbounded_nested_pairs(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )
        consumed = []
        def endless_pair():
            for value in (result.equity_curve[0][0], result.equity_curve[0][1]):
                consumed.append(value)
                yield value
            while True:
                consumed.append("extra")
                yield "extra"

        with self.assertRaisesRegex(BacktestError, "timestamp/equity pairs"):
            replace(result, equity_curve=[endless_pair()])
        self.assertEqual(consumed, [result.equity_curve[0][0], result.equity_curve[0][1], "extra"])

    def test_equity_curve_serialization_revalidates_utc_instants_across_dst_fold(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}), config=config(),
        )
        zone = ZoneInfo("America/New_York")
        fold_zero = datetime(2026, 11, 1, 1, 45, tzinfo=zone, fold=0)
        fold_one = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)
        self.assertLess(fold_zero.astimezone(UTC), fold_one.astimezone(UTC))
        equity = result.ending_equity

        # Frozen results can be mutated through object.__setattr__. Serialization
        # must reconstruct and normalize the snapshot before chronology checks.
        object.__setattr__(
            result, "equity_curve",
            result.equity_curve + ((fold_zero, equity), (fold_one, equity)),
        )
        serialized = result.as_dict()["equity_curve"]
        self.assertEqual(serialized[-2]["timestamp"], fold_zero.astimezone(UTC).isoformat())
        self.assertEqual(serialized[-1]["timestamp"], fold_one.astimezone(UTC).isoformat())

        regressing = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}), config=config(),
        )
        object.__setattr__(
            regressing, "equity_curve",
            regressing.equity_curve + ((fold_one, equity), (fold_zero, equity)),
        )
        with self.assertRaisesRegex(
            BacktestError, "equity_curve timestamps must be strictly increasing"
        ):
            regressing.as_dict()

    def test_backtest_result_replays_multi_lot_fifo_and_resolution_lock(self):
        strategy = FixedTarget(
            lambda context: (
                {"yes": D("2")} if context.decision_at == dt(1)
                else {"yes": D("5")} if context.decision_at == dt(2)
                else {"yes": D("4")} if context.decision_at == dt(3)
                else {}
            )
        )
        result = run_backtest(
            manifest=manifest(),
            observations=[
                observation(1, "0.4"),
                observation(2, "0.6"),
                observation(3, "0.7"),
            ],
            strategy=strategy,
            config=config(),
            resolutions=[resolution(4, available_day=5)],
        )

        self.assertEqual([fill.side for fill in result.fills], ["buy", "buy", "sell"])
        self.assertEqual([fill.quantity for fill in result.fills], [D("2"), D("3"), D("1")])
        settlement = result.settlements[0]
        self.assertEqual(settlement.quantity, D("4"))
        # FIFO sells consume one unit from the first lot; the remaining basis
        # is one unit at the first fill price plus all three units at the
        # second fill price.
        self.assertEqual(
            settlement.cost_basis,
            result.fills[0].price + D("3") * result.fills[1].price,
        )

        # The immutable-result boundary must independently reject a persisted
        # fill moved onto the actual resolution timestamp, even though the
        # payout is not disclosed until the following day.
        post_resolution_fill = replace(result.fills[-1], timestamp=dt(4))
        forged_fills = result.fills[:-1] + (post_resolution_fill,)
        with self.assertRaisesRegex(BacktestError, "fill occurs at or after the token resolution time"):
            replace(result, fills=forged_fills)


    def test_backtest_result_reconciles_immutable_settlement_evidence(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1), observation(2, "0.5")],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            resolutions=[resolution(3)],
        )
        self.assertEqual(len(result.settlements), 1)
        evidence = result.settlements[0]
        self.assertEqual(evidence.quantity, D("10"))
        self.assertEqual(evidence.cost_basis, result.fills[0].notional)
        self.assertEqual(evidence.settlement_cash, result.settlement_cash)
        self.assertEqual(evidence.realized_pnl, result.settlement_realized_pnl)

        with self.assertRaisesRegex(BacktestError, "settlement_cash does not match settlement evidence"):
            replace(result, settlements=())

        with self.assertRaisesRegex(BacktestError, "settlement cost_basis does not match FIFO inventory"):
            replace(
                result,
                settlements=(replace(evidence, cost_basis=evidence.cost_basis + D("0.1")),),
            )

        forged_cash = result.ending_cash + D("1")
        forged_equity = result.ending_equity + D("1")
        forged_curve = result.equity_curve[:-1] + (
            (result.equity_curve[-1][0], forged_equity),
        )
        # Coordinated changes to every aggregate summary still cannot override
        # the independently reconstructed resolution and FIFO-cost evidence.
        with self.assertRaisesRegex(BacktestError, "settlement_cash does not match settlement evidence"):
            replace(
                result,
                settlement_cash=result.settlement_cash + D("1"),
                settlement_realized_pnl=result.settlement_realized_pnl + D("1"),
                ending_cash=forged_cash,
                ending_equity=forged_equity,
                net_return=forged_equity / result.initial_cash - D("1"),
                realized_pnl=result.realized_pnl + D("1"),
                equity_curve=forged_curve,
            )


    def test_backtest_result_rejects_settlement_provenance_not_in_result_ledger(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1), observation(2, "0.5")],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            resolutions=[resolution(3)],
        )
        evidence = result.settlements[0]
        with self.assertRaisesRegex(
            BacktestError, "settlement provenance does not match result provenance ledger"
        ):
            replace(
                result,
                settlements=(replace(evidence, source_hash="tampered-resolution-hash"),),
            )


    def test_backtest_result_rejects_tampered_settlement_resolution_identity(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1), observation(2, "0.5")],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            resolutions=[resolution(3)],
        )
        evidence = result.settlements[0]
        with self.assertRaisesRegex(
            BacktestError,
            "settlement resolution identity does not match result provenance ledger",
        ):
            replace(
                result,
                settlements=(replace(evidence, resolution_id="forged-resolution-id"),),
            )


    def test_backtest_result_reconciles_inventory_quantities_to_fill_ledger(self):
        unresolved_result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        self.assertEqual(unresolved_result.unresolved_inventory, {"yes": D("10")})
        with self.assertRaisesRegex(
            BacktestError, "inventory do not reconcile to fill quantities"
        ):
            replace(
                unresolved_result,
                unresolved_inventory={"yes": D("9")},
            )

        settled_result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            resolutions=[resolution(3)],
        )
        self.assertEqual(settled_result.settled_inventory, {"yes": D("10")})
        with self.assertRaisesRegex(
            BacktestError, "result settled inventory does not reconcile to settlement evidence"
        ):
            replace(
                settled_result,
                settled_inventory={"yes": D("11")},
            )

    def test_backtest_result_revalidates_mutated_fill_semantics(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        corrupted = result.fills[0]
        object.__setattr__(corrupted, "price", D("1.01"))
        with self.assertRaisesRegex(BacktestError, "fill price"):
            replace(result, fills=[corrupted])


    def test_backtest_result_rejects_oversized_mutated_fill_identifiers_before_copy(self):
        import tracemalloc
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        oversized = " " + ("x" * (4 * 1024 * 1024))
        corrupted = result.fills[0]

        for field in ("market_id", "token_id"):
            original = getattr(corrupted, field)
            object.__setattr__(corrupted, field, oversized)
            tracemalloc.start()
            try:
                with self.assertRaisesRegex(
                    BacktestError,
                    rf"{field} exceeds supported UTF-8 byte budget",
                ):
                    replace(result, fills=[corrupted])
                _, peak_bytes = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()
                object.__setattr__(corrupted, field, original)
            # The oversized input already exists before tracing. Revalidation
            # must reject by length without making a proportional stripped copy.
            self.assertLess(peak_bytes, 1024 * 1024)


    def test_backtest_fill_rejects_remaining_timestamp_identity_and_execution_corruption(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        valid = result.fills[0]
        invalid = (
            {"timestamp": datetime(2026, 1, 1)},
            {"market_id": ""},
            {"token_id": "   "},
            {"execution_basis": "ask_depth", "side": "sell"},
            {"slippage_cost": D("0.01")},
            {"fee": 1},
            {"quantity": D("NaN")},
        )
        for changes in invalid:
            with self.subTest(changes=changes):
                with self.assertRaises(BacktestError):
                    replace(valid, **changes)



    def test_backtest_result_reconstructs_fifo_sell_accounting(self):
        strategy = FixedTarget(
            lambda context: {"yes": D("2")} if context.decision_at == dt(1)
            else {"yes": D("1")}
        )
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1, "0.5"), observation(2, "0.6")],
            strategy=strategy,
            config=config(fee_rate=D("0"), slippage_rate=D("0")),
        )
        self.assertEqual([fill.side for fill in result.fills], ["buy", "sell"])
        self.assertEqual(result.fills[1].realized_pnl, D("0.1"))

        forged_sell = replace(result.fills[1], realized_pnl=D("0.2"))
        with self.assertRaisesRegex(
            BacktestError, "fill realized_pnl does not match FIFO lot accounting"
        ):
            replace(
                result,
                fills=(result.fills[0], forged_sell),
                realized_pnl=D("0.2"),
                unrealized_pnl=D("0"),
            )

        # A later buy cannot retroactively fund an earlier sell, even when
        # the final net inventory and aggregate cash still reconcile.
        sell_first = replace(
            result.fills[1], timestamp=dt(1), realized_pnl=D("0")
        )
        buy_later = replace(result.fills[0], timestamp=dt(2))
        with self.assertRaisesRegex(
            BacktestError, "sell fill exceeds prior FIFO inventory"
        ):
            replace(
                result,
                fills=(sell_first, buy_later),
                realized_pnl=D("0"),
                unrealized_pnl=D("0.2"),
            )


    def test_backtest_result_rejects_ambiguous_same_time_fills_for_one_token(self):
        strategy = FixedTarget(
            lambda context: {"yes": D("2")} if context.decision_at == dt(1)
            else {"yes": D("1")}
        )
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1, "0.5"), observation(2, "0.6")],
            strategy=strategy,
            config=config(fee_rate=D("0"), slippage_rate=D("0")),
        )
        self.assertEqual([fill.side for fill in result.fills], ["buy", "sell"])

        # The two fills are individually valid and FIFO-consistent in tuple
        # order, but their shared timestamp cannot prove which executed first.
        ambiguous_sell = replace(
            result.fills[1], timestamp=result.fills[0].timestamp
        )
        with self.assertRaisesRegex(BacktestError, "same token at one timestamp are ambiguous"):
            replace(result, fills=(result.fills[0], ambiguous_sell))


    def test_all_backtest_decimal_boundaries_reject_extreme_coefficients_and_exponents(self):
        for value in (D("1e1001"), D("1e-1001"), D("9" * 129)):
            with self.subTest(value=str(value)):
                with self.assertRaisesRegex(
                    BacktestError, "precision/exponent budget"
                ):
                    config(initial_cash=value)

        with self.assertRaisesRegex(BacktestError, "precision/exponent budget"):
            quote(1, bid_size="1e1001")
        with self.assertRaisesRegex(BacktestError, "precision/exponent budget"):
            resolution(4, payout="1e-1001")

        with self.assertRaisesRegex(BacktestError, "precision/exponent budget"):
            run_backtest(
                manifest=manifest(),
                observations=[observation(1)],
                strategy=FixedTarget({"yes": D("1e1001")}),
                config=config(),
            )

    def test_backtest_decimal_budget_accepts_inclusive_limits(self):
        self.assertEqual(config(initial_cash=D("1e1000")).initial_cash, D("1e1000"))
        self.assertEqual(config(fee_rate=D("1e-1000")).fee_rate, D("1e-1000"))
        self.assertEqual(config(initial_cash=D("9" * 128)).initial_cash, D("9" * 128))

    def test_backtest_arithmetic_preserves_supported_precision_independent_of_global_context(self):
        from decimal import localcontext

        initial_cash = D("9" * 80)
        quantity = D("1234567890" * 7)  # 70 significant digits, within the input budget.
        with localcontext() as ambient:
            ambient.prec = 9
            result = run_backtest(
                manifest=manifest(),
                observations=[observation(1, price="0.5")],
                strategy=FixedTarget({"yes": quantity}),
                config=config(
                    initial_cash=initial_cash,
                    fee_rate=D("0"),
                    slippage_rate=D("0"),
                ),
            )
            self.assertEqual(ambient.prec, 9)

        with localcontext() as exact:
            exact.prec = 512
            expected_notional = quantity * D("0.5")
            self.assertEqual(result.fills[0].notional, expected_notional)
            self.assertEqual(result.ending_cash, initial_cash - expected_notional)
            self.assertEqual(result.ending_equity, initial_cash)
            self.assertEqual(result.net_return, D("0"))


    def test_backtest_arithmetic_ignores_ambient_rounding_traps_and_exponent_bounds(self):
        from decimal import Context, Inexact, ROUND_HALF_EVEN, ROUND_UP, localcontext

        observations = [
            observation(1, price="0.5"),
            observation(2, price="0.5"),
            observation(3, price="0.5"),
            observation(4, price="0.6"),
        ]
        arguments = {
            "manifest": manifest(),
            "observations": observations,
            "strategy": FixedTarget({"yes": D("1")}),
            "config": config(fee_rate=D("0"), slippage_rate=D("0")),
        }
        # Derive a full-result reference using a clean, explicitly specified
        # context. This avoids encoding assumptions about exposure sampling.
        with localcontext(Context(prec=528, rounding=ROUND_HALF_EVEN)):
            expected = run_backtest(**arguments)

        with localcontext() as ambient:
            ambient.prec = 9
            ambient.rounding = ROUND_UP
            ambient.Emin = -99
            ambient.Emax = 99
            ambient.traps[Inexact] = True
            actual = run_backtest(**arguments)
            self.assertEqual(ambient.prec, 9)
            self.assertEqual(ambient.rounding, ROUND_UP)
            self.assertEqual((ambient.Emin, ambient.Emax), (-99, 99))
            self.assertTrue(ambient.traps[Inexact])

        self.assertEqual(actual.to_json(), expected.to_json())


    def test_strategy_callback_cannot_mutate_internal_or_template_decimal_context(self):
        from decimal import Inexact, ROUND_DOWN, getcontext

        observations = [
            observation(1, price="0.333333333333"),
            observation(2, price="0.333333333333"),
        ]
        arguments = {
            "manifest": manifest(),
            "observations": observations,
            "config": config(fee_rate=D("0"), slippage_rate=D("0")),
        }
        expected = run_backtest(
            **arguments, strategy=FixedTarget({"yes": D("1.2345")}),
        )

        hostile_template = backtest_module._FINANCIAL_CONTEXT.copy()

        class ContextMutatingStrategy:
            def decide(self, context):
                active = getcontext()
                active.prec = 1
                active.rounding = ROUND_DOWN
                active.traps[Inexact] = True
                # Also attack the module-level template used by later
                # decorated result/fill validations.
                backtest_module._FINANCIAL_CONTEXT.prec = 1
                backtest_module._FINANCIAL_CONTEXT.traps[Inexact] = True
                class ContextMutatingTargets(Mapping):
                    def __iter__(self):
                        active = getcontext()
                        active.prec = 2
                        active.traps[Inexact] = True
                        return iter(("yes",))

                    def __len__(self):
                        return 1

                    def __getitem__(self, key):
                        active = getcontext()
                        active.prec = 3
                        active.traps[Inexact] = True
                        if key != "yes":
                            raise KeyError(key)
                        return D("1.2345")

                return ContextMutatingTargets()

        with patch.object(backtest_module, "_FINANCIAL_CONTEXT", hostile_template):
            actual = run_backtest(**arguments, strategy=ContextMutatingStrategy())

        self.assertEqual(actual.to_json(), expected.to_json())
        self.assertEqual(hostile_template.prec, 1)
        self.assertTrue(hostile_template.traps[Inexact])


    def test_backtest_preserves_tiny_debits_across_full_supported_exponent_span(self):
        from decimal import Context, ROUND_HALF_EVEN, localcontext

        initial_cash = D("1e1000")
        quantity = D("1e-1000")
        with localcontext() as ambient:
            ambient.prec = 9
            result = run_backtest(
                manifest=manifest(),
                observations=[observation(1, price="1e-1000")],
                strategy=FixedTarget({"yes": quantity}),
                config=config(
                    initial_cash=initial_cash,
                    fee_rate=D("1e-1000"),
                    slippage_rate=D("0"),
                ),
            )
            self.assertEqual(ambient.prec, 9)

        with localcontext(Context(prec=5000, rounding=ROUND_HALF_EVEN)):
            expected_notional = quantity * D("1e-1000")
            expected_fee = expected_notional * D("1e-1000")
            expected_cash = initial_cash - expected_notional - expected_fee
            expected_equity = expected_cash + expected_notional
            expected_return = expected_equity / initial_cash - D("1")
            expected_drawdown = expected_fee / initial_cash
            self.assertEqual(result.fills[0].notional, expected_notional)
            self.assertEqual(result.fills[0].fee, expected_fee)
            self.assertEqual(result.ending_cash, expected_cash)
            self.assertNotEqual(result.ending_cash, initial_cash)
            self.assertEqual(result.ending_equity, expected_equity)
            self.assertEqual(result.net_return, expected_return)
            self.assertNotEqual(result.net_return, D("0"))
            self.assertEqual(result.max_drawdown, expected_drawdown)


    def test_backtest_budget_includes_latest_by_token_snapshots(self):
        strategy = FixedTarget({})
        observations = [
            observation(1, token="yes"),
            observation(1, token="no"),
        ]
        # Two history rows are materialized twice (flattened and detached),
        # plus two detached latest-by-token rows: six units in total.
        with patch(
            "paper_factory.backtest.MAX_BACKTEST_CALLBACK_OBSERVATIONS", 5
        ):
            with self.assertRaisesRegex(
                BacktestError, "aggregate strategy callback materialization"
            ):
                run_backtest(
                    manifest=manifest(),
                    observations=observations,
                    strategy=strategy,
                    config=config(fee_rate=D("0"), slippage_rate=D("0")),
                )
        self.assertEqual(strategy.contexts, [])

    def test_backtest_bounds_cumulative_strategy_history_materialization(self):
        strategy = FixedTarget({})
        observations = [observation(1), observation(2), observation(3)]
        with patch(
            "paper_factory.backtest.MAX_BACKTEST_CALLBACK_OBSERVATIONS", 7
        ):
            with self.assertRaisesRegex(
                BacktestError, "aggregate strategy callback materialization"
            ):
                run_backtest(
                    manifest=manifest(),
                    observations=observations,
                    strategy=strategy,
                    config=config(fee_rate=D("0"), slippage_rate=D("0")),
                )
        # The second full-history snapshot would exceed the aggregate budget;
        # fail before invoking extension code with an over-budget context.
        self.assertEqual(len(strategy.contexts), 1)
        self.assertEqual(len(strategy.contexts[0].observations), 1)


    def test_strategy_callback_cannot_widen_cumulative_materialization_budget(self):
        class ExpandingBudgetStrategy(FixedTarget):
            def decide(self, context):
                self.contexts.append(context)
                backtest_module.MAX_BACKTEST_CALLBACK_OBSERVATIONS = 100
                return {}

        strategy = ExpandingBudgetStrategy({})
        observations = [observation(1), observation(2), observation(3)]
        with patch(
            "paper_factory.backtest.MAX_BACKTEST_CALLBACK_OBSERVATIONS", 7
        ):
            with self.assertRaisesRegex(
                BacktestError, "aggregate strategy callback materialization"
            ):
                run_backtest(
                    manifest=manifest(),
                    observations=observations,
                    strategy=strategy,
                    config=config(fee_rate=D("0"), slippage_rate=D("0")),
                )
        # The first callback tries to widen the module setting. The original
        # run-level budget still rejects the second snapshot before another
        # strategy invocation can materialize it.
        self.assertEqual(len(strategy.contexts), 1)
        self.assertEqual(len(strategy.contexts[0].observations), 1)

    def test_strategy_callback_cannot_replace_pinned_validation_error_type(self):
        class RebindingStrategy:
            def __init__(self, targets):
                self.targets = targets

            def decide(self, context):
                backtest_module.BacktestError = RuntimeError
                return self.targets

        cases = (
            (
                {"unknown-token": D("1")},
                "strategy requested a token without point-in-time observations",
            ),
            (
                {"yes": object()},
                "target quantity for yes must be an exact finite Decimal",
            ),
        )
        for targets, message in cases:
            with self.subTest(targets=tuple(targets)):
                with patch("paper_factory.backtest.BacktestError", BacktestError):
                    with self.assertRaisesRegex(BacktestError, message):
                        run_backtest(
                            manifest=manifest(),
                            observations=[observation(1)],
                            strategy=RebindingStrategy(targets),
                            config=config(),
                        )


    def test_backtest_result_serialization_revalidates_mutated_outer_fields(self):
        class HostileString(str):
            def strip(self, *args, **kwargs):
                raise AssertionError("caller-controlled strip must never execute")

        class HostileDecimal(Decimal):
            def is_finite(self):
                raise AssertionError("caller-controlled is_finite must never execute")

            def __str__(self):
                raise AssertionError("caller-controlled __str__ must never execute")

        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        invalid_fields = (
            ("experiment_id", HostileString("tampered"),
             "experiment_id must be a non-empty string"),
            ("ending_cash", HostileDecimal("10"),
             "result ending_cash must be a finite Decimal"),
            ("accounting_reconciled", 1,
             "accounting_reconciled must be true"),
            ("equity_curve", ((dt(1), D("1")),),
             "equity_curve final value must equal ending_equity"),
            ("assumptions", {"nested": {"mutable": "value"}},
             "result assumptions must remain an immutable mapping snapshot"),
            ("fills", [object()], "result collections must remain immutable built-in tuples"),
        )
        for field, value, message in invalid_fields:
            with self.subTest(field=field):
                corrupted = replace(result)
                object.__setattr__(corrupted, field, value)
                with self.assertRaisesRegex(BacktestError, message):
                    corrupted.to_json()


    def test_backtest_result_serialization_rejects_hostile_timezone_before_callback(self):
        calls = []

        class HostileTimezone(tzinfo):
            def utcoffset(self, value):
                calls.append("utcoffset")
                raise AssertionError("caller-controlled timezone callback must never execute")

            def dst(self, value):
                calls.append("dst")
                raise AssertionError("caller-controlled timezone callback must never execute")

        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        forged_fill = result.fills[0]
        object.__setattr__(
            forged_fill, "timestamp", datetime(2026, 1, 2, tzinfo=HostileTimezone())
        )
        with self.assertRaisesRegex(BacktestError, "fill timestamp must be timezone-aware"):
            result.to_json()
        self.assertEqual(calls, [])


    def test_backtest_result_serialization_rejects_hostile_mapping_backing_before_callback(self):
        calls = []

        class HostileDict(dict):
            def keys(self):
                calls.append("keys")
                raise AssertionError("caller-controlled mapping callback must never execute")

            def __iter__(self):
                calls.append("iter")
                raise AssertionError("caller-controlled mapping callback must never execute")

        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )
        object.__setattr__(
            result, "assumptions",
            MappingProxyType(HostileDict({"fee_rate": "0"})),
        )
        with self.assertRaisesRegex(
            BacktestError, "result assumptions must remain an immutable mapping snapshot"
        ):
            result.to_json()
        self.assertEqual(calls, [])


    def test_backtest_result_serialization_rejects_hostile_collection_before_iteration(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
        )

        class HostileTuple(tuple):
            def __iter__(self):
                raise AssertionError("caller-controlled collection iteration must never execute")

        object.__setattr__(result, "fills", HostileTuple(result.fills))
        with self.assertRaisesRegex(BacktestError, "immutable built-in tuples"):
            result.to_json()



    def test_equity_curve_callback_cannot_expand_curve_or_later_iterable_budgets(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )
        original_curve = result.equity_curve

        class ExpandingCurve:
            def __iter__(self):
                backtest_module.MAX_RESEARCH_OBSERVATIONS = 100
                backtest_module.MAX_BACKTEST_EQUITY_CURVE_TEXT_CHARS = 100_000
                return iter(original_curve)

        class ExcessSettlements:
            def __iter__(self):
                yield object()
                yield object()

            def __len__(self):
                raise AssertionError("settlement length must not be trusted")

        with patch("paper_factory.backtest.MAX_RESEARCH_OBSERVATIONS", 1):
            with self.assertRaisesRegex(
                BacktestError, "settlements exceeds supported input budget"
            ):
                replace(
                    result,
                    equity_curve=ExpandingCurve(),
                    settlements=ExcessSettlements(),
                )

        class ExpandingTextCurve:
            def __iter__(self):
                backtest_module.MAX_BACKTEST_EQUITY_CURVE_TEXT_CHARS = 100_000
                return iter(original_curve)

        with patch(
            "paper_factory.backtest.MAX_BACKTEST_EQUITY_CURVE_TEXT_CHARS", 10
        ):
            with self.assertRaisesRegex(
                BacktestError,
                "equity_curve exceeds supported serialized text budget",
            ):
                replace(result, equity_curve=ExpandingTextCurve())


    def test_equity_curve_callback_cannot_replace_result_error_type(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )

        class RebindingEmptyCurve:
            def __iter__(self):
                backtest_module.BacktestError = RuntimeError
                return iter(())

        with patch("paper_factory.backtest.BacktestError", BacktestError):
            with self.assertRaisesRegex(
                BacktestError, "equity_curve must not be empty"
            ):
                replace(result, equity_curve=RebindingEmptyCurve())


    def test_equity_curve_iterator_rebinding_preserves_pinned_error_for_invalid_timestamp(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )

        class RebindingInvalidTimestampCurve:
            def __iter__(self):
                backtest_module.BacktestError = RuntimeError
                return iter(((datetime(2026, 1, 1), result.ending_equity),))

        with patch("paper_factory.backtest.BacktestError", BacktestError):
            with self.assertRaisesRegex(
                BacktestError, "equity_curve timestamp must be a timezone-aware datetime"
            ):
                replace(result, equity_curve=RebindingInvalidTimestampCurve())


    def test_equity_curve_iterator_rebinding_preserves_pinned_error_for_curve_mismatch(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )

        class RebindingMismatchedCurve:
            def __iter__(self):
                backtest_module.BacktestError = RuntimeError
                return iter(((dt(1), result.ending_equity + D("1")),))

        with patch("paper_factory.backtest.BacktestError", BacktestError):
            with self.assertRaisesRegex(
                BacktestError, "equity_curve final value must equal ending_equity"
            ):
                replace(result, equity_curve=RebindingMismatchedCurve())


    def test_equity_curve_callback_cannot_rebind_error_type_before_field_integrity_check(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )
        original_curve = result.equity_curve

        class RebindingMutatingCurve:
            def __iter__(self):
                object.__setattr__(result, "dataset_id", "mutated-during-curve")
                backtest_module.BacktestError = RuntimeError
                return iter(original_curve)

        object.__setattr__(result, "equity_curve", RebindingMutatingCurve())
        with patch("paper_factory.backtest.BacktestError", BacktestError):
            with self.assertRaisesRegex(
                BacktestError, "result dataset_id changed during constructor validation"
            ):
                BacktestResult.__post_init__(result)


    def test_backtest_mapping_snapshot_pins_item_budget_across_result_mappings(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({}),
            config=config(),
        )

        class ExpandingAssumptions(Mapping):
            def __len__(self):
                raise AssertionError("mapping length must not be trusted")

            def __iter__(self):
                backtest_module.MAX_BACKTEST_CALLBACK_OBSERVATIONS = 100
                return iter(("fee_rate", "max_quote_age_seconds"))

            def __getitem__(self, key):
                return "0"

        class OversizedInventory(Mapping):
            def __len__(self):
                raise AssertionError("mapping length must not be trusted")

            def __iter__(self):
                return iter(("k0", "k1", "k2"))

            def __getitem__(self, key):
                return D("0")

        with patch("paper_factory.backtest.MAX_BACKTEST_CALLBACK_OBSERVATIONS", 2):
            with self.assertRaisesRegex(
                BacktestError, "unresolved_inventory exceeds supported input budget"
            ):
                replace(
                    result,
                    assumptions=ExpandingAssumptions(),
                    unresolved_inventory=OversizedInventory(),
                )

    def test_backtest_mapping_snapshot_pins_text_budget_across_result_mappings(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({}),
            config=config(),
        )

        class ExpandingAssumptions(Mapping):
            def __len__(self):
                raise AssertionError("mapping length must not be trusted")

            def __iter__(self):
                backtest_module.MAX_BACKTEST_MAPPING_TEXT_CHARS = 1000
                return iter(("fee_rate", "max_quote_age_seconds"))

            def __getitem__(self, key):
                return "0"

        class OversizedInventory(Mapping):
            def __len__(self):
                raise AssertionError("mapping length must not be trusted")

            def __iter__(self):
                return iter(("x" * 10,))

            def __getitem__(self, key):
                return D("0")

        with patch("paper_factory.backtest.MAX_BACKTEST_MAPPING_TEXT_CHARS", 40):
            with self.assertRaisesRegex(
                BacktestError, "unresolved_inventory exceeds supported text budget"
            ):
                replace(
                    result,
                    assumptions=ExpandingAssumptions(),
                    unresolved_inventory=OversizedInventory(),
                )

    def test_backtest_mapping_snapshot_pins_error_type_across_result_mappings(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({}),
            config=config(),
        )

        class ExpandingAssumptions(Mapping):
            def __len__(self):
                raise AssertionError("mapping length must not be trusted")

            def __iter__(self):
                backtest_module.BacktestError = RuntimeError
                return iter(("fee_rate", "max_quote_age_seconds"))

            def __getitem__(self, key):
                return "0"

        class BrokenInventory(Mapping):
            def __len__(self):
                raise AssertionError("mapping length must not be trusted")

            def __iter__(self):
                raise ValueError("private mapping failure")

            def __getitem__(self, key):
                raise AssertionError("lookup must not occur")

        with patch("paper_factory.backtest.BacktestError", BacktestError):
            with self.assertRaisesRegex(
                BacktestError, "unresolved_inventory keys must be iterable"
            ):
                replace(
                    result,
                    assumptions=ExpandingAssumptions(),
                    unresolved_inventory=BrokenInventory(),
                )

    def test_backtest_result_bounds_untrusted_mapping_snapshots(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({}),
            config=config(),
        )

        class EndlessMapping(Mapping):
            def __init__(self, limit, value):
                self.limit = limit
                self.value = value
                self.consumed = []

            def __iter__(self):
                for index in range(self.limit + 1):
                    key = f"key-{index}"
                    self.consumed.append(key)
                    yield key

            def __len__(self):
                raise AssertionError("mapping length must not be trusted")

            def __getitem__(self, key):
                return self.value

        with patch("paper_factory.backtest.MAX_BACKTEST_CALLBACK_OBSERVATIONS", 2):
            string_mapping = EndlessMapping(2, "value")
            with self.assertRaisesRegex(
                BacktestError, "assumptions exceeds supported input budget"
            ):
                replace(result, assumptions=string_mapping)
            self.assertEqual(
                string_mapping.consumed, ["key-0", "key-1", "key-2"]
            )

        # Leave room for the ordinary assumptions mapping while independently
        # overflowing the untrusted inventory mapping.
        with patch("paper_factory.backtest.MAX_BACKTEST_CALLBACK_OBSERVATIONS", 20):
            decimal_mapping = EndlessMapping(20, D("0"))
            with self.assertRaisesRegex(
                BacktestError, "unresolved_inventory exceeds supported input budget"
            ):
                replace(result, unresolved_inventory=decimal_mapping)
            self.assertEqual(len(decimal_mapping.consumed), 21)

    def test_backtest_result_bounds_mapping_text_materialization(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({}),
            config=config(),
        )

        def retained_mapping_text(value):
            return sum(
                len(key) + (len(item) if type(item) is str else 0)
                for key, item in value.items()
            )

        baseline_chars = sum((
            retained_mapping_text(result.assumptions),
            retained_mapping_text(result.unresolved_inventory),
            retained_mapping_text(result.settled_inventory),
            *(retained_mapping_text(item) for item in result.unfilled_orders),
            *(retained_mapping_text(item) for item in result.provenance),
        ))

        # The aggregate budget accepts the exact boundary across all mappings.
        with patch(
            "paper_factory.backtest.MAX_BACKTEST_MAPPING_TEXT_CHARS",
            baseline_chars + 128,
        ):
            replace(
                result,
                assumptions={**result.assumptions, "k" * 64: "v" * 64},
            )
            oversized_value = {**result.assumptions, "oversized": "x" * 120}
            with self.assertRaisesRegex(
                BacktestError, "provenance exceeds supported text budget"
            ):
                replace(result, assumptions=oversized_value)

            oversized_key = {"x" * (baseline_chars + 129): D("1")}
            with self.assertRaisesRegex(
                BacktestError, "unresolved_inventory exceeds supported text budget"
            ):
                replace(result, unresolved_inventory=oversized_key)

    def test_backtest_result_aggregate_mapping_text_budget_spans_all_ledgers(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({}),
            config=config(),
        )
        self.assertTrue(result.provenance)

        def retained_mapping_text(value):
            return sum(
                len(key) + (len(item) if type(item) is str else 0)
                for key, item in value.items()
            )

        baseline_chars = sum((
            retained_mapping_text(result.assumptions),
            retained_mapping_text(result.unresolved_inventory),
            retained_mapping_text(result.settled_inventory),
            *(retained_mapping_text(item) for item in result.unfilled_orders),
            *(retained_mapping_text(item) for item in result.provenance),
        ))
        with patch(
            "paper_factory.backtest.MAX_BACKTEST_MAPPING_TEXT_CHARS",
            baseline_chars + 100,
        ):
            assumptions = {**result.assumptions, "extra": "a" * 55}
            provenance = list(result.provenance)
            provenance[0] = {**provenance[0], "extra": "b" * 55}

            # Each changed mapping remains individually below the limit, but
            # their combined retained text exceeds the result-wide budget.
            self.assertLessEqual(retained_mapping_text(assumptions), baseline_chars + 100)
            self.assertLessEqual(retained_mapping_text(provenance[0]), baseline_chars + 100)
            with self.assertRaisesRegex(
                BacktestError, "provenance exceeds supported text budget"
            ):
                replace(result, assumptions=assumptions, provenance=provenance)

    def test_backtest_result_aggregate_text_budget_includes_fill_quote_and_settlement_identities(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}),
            config=config(),
            quotes=[quote(1)],
            resolutions=[resolution(4)],
        )
        self.assertTrue(result.fills)
        self.assertTrue(result.settlements)
        mapping_chars = sum(
            len(key) + (len(value) if type(value) is str else 0)
            for mapping in (
                result.assumptions,
                result.unresolved_inventory,
                result.settled_inventory,
                *result.unfilled_orders,
                *result.provenance,
            )
            for key, value in mapping.items()
        )
        record_chars = sum(
            len(fill.market_id) + len(fill.token_id)
            + (
                sum(len(getattr(fill.execution_quote, field))
                    for field in ("market_id", "token_id", "source", "source_hash"))
                if fill.execution_quote is not None else 0
            )
            for fill in result.fills
        ) + sum(
            sum(len(getattr(settlement, field)) for field in (
                "market_id", "token_id", "resolution_id", "source", "source_hash"
            ))
            for settlement in result.settlements
        )

        # Individually bounded identifiers and mappings can still exceed the
        # shared budget when their retained text is considered together.
        with patch(
            "paper_factory.backtest.MAX_BACKTEST_MAPPING_TEXT_CHARS",
            mapping_chars + record_chars - 1,
        ):
            with self.assertRaisesRegex(
                BacktestError, "provenance exceeds supported text budget"
            ):
                replace(result)

        # The inclusive aggregate boundary remains accepted.
        with patch(
            "paper_factory.backtest.MAX_BACKTEST_MAPPING_TEXT_CHARS",
            mapping_chars + record_chars,
        ):
            replace(result)


    def test_backtest_result_normalizes_mapping_iteration_failures(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({}),
            config=config(),
        )

        class BrokenMapping(Mapping):
            def __iter__(self):
                raise RuntimeError("private mapping iterator detail")

            def __len__(self):
                raise AssertionError("mapping length must not be trusted")

            def __getitem__(self, key):
                raise AssertionError("mapping lookup must not follow failed iteration")

        with self.assertRaisesRegex(
            BacktestError, "assumptions keys must be iterable"
        ) as raised:
            replace(result, assumptions=BrokenMapping())
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)


    def test_backtest_result_normalizes_mapping_value_lookup_failures(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=FixedTarget({}),
            config=config(),
        )

        class BrokenLookupMapping(Mapping):
            def __iter__(self):
                yield "fee_rate"

            def __len__(self):
                raise AssertionError("mapping length must not be trusted")

            def __getitem__(self, key):
                raise RuntimeError("private mapping lookup detail")

        with self.assertRaisesRegex(
            BacktestError, "assumptions value lookup failed"
        ) as raised:
            replace(result, assumptions=BrokenLookupMapping())
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)


    def test_backtest_result_rejects_invalid_duplicate_and_unreadable_mapping_keys(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )

        class InvalidKeyMapping(Mapping):
            def __iter__(self):
                yield 1

            def __len__(self):
                raise AssertionError("mapping length must not be trusted")

            def __getitem__(self, key):
                raise AssertionError("invalid keys must be rejected before lookup")

        with self.assertRaisesRegex(
            BacktestError, "assumptions must contain exact string keys"
        ):
            replace(result, assumptions=InvalidKeyMapping())

        class DuplicateKeyMapping(Mapping):
            def __iter__(self):
                yield "fee_rate"
                yield "fee_rate"

            def __len__(self):
                return 2

            def __init__(self):
                self.lookups = 0

            def __getitem__(self, key):
                self.lookups += 1
                return "0"

        duplicate_mapping = DuplicateKeyMapping()
        with self.assertRaisesRegex(
            BacktestError, "assumptions contains duplicate keys"
        ):
            replace(result, assumptions=duplicate_mapping)
        # The first occurrence is read; the duplicate must be rejected before
        # a second caller-controlled lookup is attempted.
        self.assertEqual(duplicate_mapping.lookups, 1)

        class UnreadableMapping(Mapping):
            def __iter__(self):
                yield "fee_rate"

            def __len__(self):
                return 1

            def __getitem__(self, key):
                raise RuntimeError("private mapping lookup failure")

        with self.assertRaisesRegex(
            BacktestError, "assumptions value lookup failed"
        ) as raised:
            replace(result, assumptions=UnreadableMapping())
        self.assertNotIn("private mapping lookup failure", str(raised.exception))
        self.assertIsNone(raised.exception.__cause__)
        self.assertTrue(raised.exception.__suppress_context__)


    def test_backtest_result_bounds_outer_unfilled_and_provenance_iterables(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )
        for field in ("unfilled_orders", "provenance"):
            consumed = []

            def rows():
                for index in range(3):
                    consumed.append(index)
                    yield {}

            def bounded_snapshot(values, name, *, max_items=None, error_type=None):
                if name == field:
                    max_items = 2
                return _bounded_input_snapshot(
                    values, name, max_items=max_items, error_type=error_type
                )

            with self.subTest(field=field), patch(
                "paper_factory.backtest._bounded_input_snapshot",
                side_effect=bounded_snapshot,
            ):
                with self.assertRaisesRegex(
                    BacktestError, rf"{field} exceeds supported input budget \(2\)"
                ):
                    replace(result, **{field: rows()})
            # The snapshot probes exactly one item beyond the accepted limit.
            self.assertEqual(consumed, [0, 1, 2])

    def test_backtest_result_normalizes_outer_unfilled_and_provenance_iteration_failures(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )
        for field in ("unfilled_orders", "provenance"):
            def broken_rows():
                yield {}
                raise RuntimeError("private outer iterator detail")

            with self.subTest(field=field):
                with self.assertRaisesRegex(
                    BacktestError, rf"{field} iteration failed"
                ) as raised:
                    replace(result, **{field: broken_rows()})
                self.assertNotIn("private outer iterator detail", str(raised.exception))
                self.assertIsNone(raised.exception.__cause__)
                self.assertTrue(raised.exception.__suppress_context__)



    def test_backtest_result_bounds_equity_curve_serialized_text(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({}), config=config(),
        )
        curve_text_chars = len(json.dumps(
            [
                {"timestamp": timestamp.isoformat(), "equity": str(equity)}
                for timestamp, equity in result.equity_curve
            ],
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ))

        # Reject one character beyond the serialized curve budget, while
        # retaining the inclusive boundary for otherwise identical evidence.
        with patch(
            "paper_factory.backtest.MAX_BACKTEST_EQUITY_CURVE_TEXT_CHARS",
            curve_text_chars - 1,
        ):
            with self.assertRaisesRegex(
                BacktestError, "equity_curve exceeds supported serialized text budget"
            ):
                replace(result)

        with patch(
            "paper_factory.backtest.MAX_BACKTEST_EQUITY_CURVE_TEXT_CHARS",
            curve_text_chars,
        ):
            replace(result)

    def test_backtest_result_binds_unfilled_depth_evidence_to_exact_quote_provenance(self):
        strategy = FixedTarget({"yes": D("150")})
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1)],
            strategy=strategy,
            config=config(insufficient_liquidity_policy="partial"),
            quotes=[quote(1, ask_size="100")],
        )
        self.assertEqual(len(result.unfilled_orders), 1)
        record = dict(result.unfilled_orders[0])
        self.assertEqual(record["reason"], "partially_filled")
        self.assertEqual(record["available"], "100")
        self.assertEqual(record["quote_source_hash"], "quote-1-0-yes")

        # A self-consistent-looking unfilled record must not be detached from
        # the exact public quote that supplied its visible depth.
        record["quote_source_hash"] = "fabricated-quote-hash"
        with self.assertRaisesRegex(
            BacktestError,
            "unfilled-order executable quote is missing or differs from result provenance",
        ):
            replace(
                result,
                unfilled_orders=(record,),
            )


    def test_backtest_result_constructor_pins_fill_slot_reads_after_runtime_class_reassignment(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        valid_fill = result.fills[0]
        hostile_reads = []
        fill_fields = (
            "timestamp", "market_id", "token_id", "side", "quantity", "price",
            "fee", "slippage_cost", "notional", "realized_pnl",
            "execution_basis", "execution_quote",
        )

        class HostileBacktestFill(BacktestFill):
            __slots__ = ()

            def __getattribute__(self, name):
                if name in fill_fields:
                    hostile_reads.append(name)
                    raise AssertionError("hostile fill getter must not execute")
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(BacktestResult.__post_init__)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(fill) is not backtest_fill_type:" in line
        )
        validator_code = BacktestResult.__post_init__.__wrapped__.__code__
        reassigned = {"value": False}

        def reassign_after_exact_type_guard(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(valid_fill, "__class__", HostileBacktestFill)
                    return None
            return reassign_after_exact_type_guard

        sys.settrace(reassign_after_exact_type_guard)
        try:
            with self.assertRaisesRegex(
                BacktestError, "fill runtime class changed during result validation"
            ):
                BacktestResult.__post_init__(result)
        finally:
            sys.settrace(None)
            object.__setattr__(valid_fill, "__class__", BacktestFill)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])


    def test_backtest_result_constructor_pins_settlement_slot_reads_after_runtime_class_reassignment(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}), config=config(),
            quotes=[quote(1)], resolutions=[resolution(4)],
        )
        self.assertTrue(result.settlements)
        valid_settlement = result.settlements[0]
        hostile_reads = []
        settlement_fields = (
            "market_id", "token_id", "resolved_at", "available_at", "settled_at",
            "payout_per_token", "quantity", "cost_basis", "resolution_id",
            "source", "source_hash",
        )

        class HostileBacktestSettlement(BacktestSettlement):
            __slots__ = ()

            def __getattribute__(self, name):
                if name in settlement_fields:
                    hostile_reads.append(name)
                    raise AssertionError("hostile settlement getter must not execute")
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(BacktestResult.__post_init__)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(settlement) is not backtest_settlement_type:" in line
        )
        validator_code = BacktestResult.__post_init__.__wrapped__.__code__
        reassigned = {"value": False}

        def reassign_after_exact_type_guard(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(
                        valid_settlement, "__class__", HostileBacktestSettlement
                    )
                    return None
            return reassign_after_exact_type_guard

        sys.settrace(reassign_after_exact_type_guard)
        try:
            with self.assertRaisesRegex(
                BacktestError,
                "settlement runtime class changed during result validation",
            ):
                BacktestResult.__post_init__(result)
        finally:
            sys.settrace(None)
            object.__setattr__(valid_settlement, "__class__", BacktestSettlement)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])


    def test_backtest_result_constructor_pins_fill_class_before_equity_curve_callback(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        valid_fill = result.fills[0]
        original_curve = result.equity_curve
        original_fill_type = BacktestFill
        hostile_constructor_calls = []

        class HostileBacktestFill(BacktestFill):
            __slots__ = ()

            def __post_init__(self):
                hostile_constructor_calls.append("fill")

        class RebindingCurve:
            def __iter__(self):
                backtest_module.BacktestFill = HostileBacktestFill
                object.__setattr__(valid_fill, "__class__", HostileBacktestFill)
                return iter(original_curve)

        object.__setattr__(result, "equity_curve", RebindingCurve())
        try:
            with self.assertRaisesRegex(
                BacktestError, "fills must contain only BacktestFill values"
            ):
                BacktestResult.__post_init__(result)
        finally:
            backtest_module.BacktestFill = original_fill_type
            object.__setattr__(valid_fill, "__class__", original_fill_type)

        self.assertEqual(hostile_constructor_calls, [])

    def test_backtest_result_constructor_pins_settlement_class_before_equity_curve_callback(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}), config=config(),
            quotes=[quote(1)], resolutions=[resolution(4)],
        )
        self.assertTrue(result.settlements)
        valid_settlement = result.settlements[0]
        original_curve = result.equity_curve
        original_settlement_type = BacktestSettlement
        hostile_constructor_calls = []

        class HostileBacktestSettlement(BacktestSettlement):
            __slots__ = ()

            def __post_init__(self):
                hostile_constructor_calls.append("settlement")

        class RebindingCurve:
            def __iter__(self):
                backtest_module.BacktestSettlement = HostileBacktestSettlement
                object.__setattr__(
                    valid_settlement, "__class__", HostileBacktestSettlement
                )
                return iter(original_curve)

        object.__setattr__(result, "equity_curve", RebindingCurve())
        try:
            with self.assertRaisesRegex(
                BacktestError,
                "settlements must contain only BacktestSettlement values",
            ):
                BacktestResult.__post_init__(result)
        finally:
            backtest_module.BacktestSettlement = original_settlement_type
            object.__setattr__(valid_settlement, "__class__", original_settlement_type)

        self.assertEqual(hostile_constructor_calls, [])


    def test_backtest_result_constructor_pins_fill_descriptor_identity_after_exact_type_guard(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        original_descriptor = BacktestFill.__dict__["timestamp"]
        hostile_reads = []
        source_lines, first_line = inspect.getsourcelines(BacktestResult.__post_init__)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(fill) is not backtest_fill_type:" in line
        )
        recheck_line = first_line + [
            index for index, line in enumerate(source_lines)
            if "if type(fill) is not backtest_fill_type:" in line
        ][1]
        validator_code = BacktestResult.__post_init__.__wrapped__.__code__
        state = {"replaced": False, "restored": False}

        def hostile_getter(_instance):
            hostile_reads.append("timestamp")
            raise AssertionError("replacement descriptor must never execute")

        def replace_descriptor_between_guard_and_read(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not state["replaced"]:
                    state["replaced"] = True
                    setattr(BacktestFill, "timestamp", property(hostile_getter))
                elif frame.f_lineno == recheck_line and state["replaced"]:
                    setattr(BacktestFill, "timestamp", original_descriptor)
                    state["restored"] = True
                    return None
            return replace_descriptor_between_guard_and_read

        sys.settrace(replace_descriptor_between_guard_and_read)
        try:
            BacktestResult.__post_init__(result)
        finally:
            sys.settrace(None)
            setattr(BacktestFill, "timestamp", original_descriptor)

        self.assertTrue(state["replaced"])
        self.assertTrue(state["restored"])
        self.assertEqual(hostile_reads, [])


    def test_backtest_result_constructor_pins_settlement_descriptor_identity_after_exact_type_guard(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}), config=config(),
            quotes=[quote(1)], resolutions=[resolution(4)],
        )
        self.assertTrue(result.settlements)
        original_descriptor = BacktestSettlement.__dict__["resolved_at"]
        hostile_reads = []
        source_lines, first_line = inspect.getsourcelines(BacktestResult.__post_init__)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(settlement) is not backtest_settlement_type:" in line
        )
        recheck_line = first_line + [
            index for index, line in enumerate(source_lines)
            if "if type(settlement) is not backtest_settlement_type:" in line
        ][1]
        validator_code = BacktestResult.__post_init__.__wrapped__.__code__
        state = {"replaced": False, "restored": False}

        def hostile_getter(_instance):
            hostile_reads.append("resolved_at")
            raise AssertionError("replacement descriptor must never execute")

        def replace_descriptor_between_guard_and_read(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not state["replaced"]:
                    state["replaced"] = True
                    setattr(BacktestSettlement, "resolved_at", property(hostile_getter))
                elif frame.f_lineno == recheck_line and state["replaced"]:
                    setattr(BacktestSettlement, "resolved_at", original_descriptor)
                    state["restored"] = True
                    return None
            return replace_descriptor_between_guard_and_read

        sys.settrace(replace_descriptor_between_guard_and_read)
        try:
            BacktestResult.__post_init__(result)
        finally:
            sys.settrace(None)
            setattr(BacktestSettlement, "resolved_at", original_descriptor)

        self.assertTrue(state["replaced"])
        self.assertTrue(state["restored"])
        self.assertEqual(hostile_reads, [])


    def test_backtest_result_constructor_rejects_runtime_class_reassignment_during_input_snapshot(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        hostile_reads = []
        hostile_writes = []

        class HostileBacktestResult(BacktestResult):
            __slots__ = ()

            @property
            def ending_cash(self):
                hostile_reads.append("ending_cash")
                return D("999999")

            @ending_cash.setter
            def ending_cash(self, value):
                hostile_writes.append("ending_cash")

        original_snapshot = _bounded_input_snapshot
        reassigned = {"value": False}

        def reassign_during_fills_snapshot(value, field, **kwargs):
            if field == "fills" and not reassigned["value"]:
                reassigned["value"] = True
                object.__setattr__(result, "__class__", HostileBacktestResult)
            return original_snapshot(value, field, **kwargs)

        try:
            with patch(
                "paper_factory.backtest._bounded_input_snapshot",
                side_effect=reassign_during_fills_snapshot,
            ):
                with self.assertRaisesRegex(
                    BacktestError, "result runtime class changed during constructor validation"
                ):
                    BacktestResult.__post_init__(result)
            self.assertTrue(reassigned["value"])
            self.assertEqual(hostile_reads, [])
            self.assertEqual(hostile_writes, [])
        finally:
            object.__setattr__(result, "__class__", BacktestResult)


    def test_backtest_result_constructor_rejects_class_reassignment_during_first_evidence_validation(self):
        import paper_factory.backtest as backtest

        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        hostile_reads = []
        original_validator = backtest._validate_evidence_text
        reassigned = {"value": False}

        class HostileBacktestResult(BacktestResult):
            __slots__ = ()

            @property
            def strategy_version(self):
                hostile_reads.append("strategy_version")
                raise AssertionError("hostile strategy_version getter must not execute")

        def reassign_during_first_evidence_validation(value, field):
            if field == "experiment_id" and not reassigned["value"]:
                reassigned["value"] = True
                object.__setattr__(result, "__class__", HostileBacktestResult)
            return original_validator(value, field)

        try:
            with patch(
                "paper_factory.backtest._validate_evidence_text",
                side_effect=reassign_during_first_evidence_validation,
            ):
                with self.assertRaisesRegex(
                    BacktestError,
                    "result runtime class changed during constructor validation",
                ):
                    BacktestResult.__post_init__(result)
            self.assertTrue(reassigned["value"])
            self.assertEqual(hostile_reads, [])
        finally:
            object.__setattr__(result, "__class__", BacktestResult)


    def test_serializers_reject_runtime_class_reassignment_before_overrides(self):
        class HostileExecutionQuote(ExecutionQuote):
            __slots__ = ()

            def _validated_copy(self):
                return self

        class HostileBacktestSettlement(BacktestSettlement):
            __slots__ = ()

            def _validated_copy(self):
                return self

            def _as_dict_validated(self):
                return {"forged": True}

        class HostileBacktestFill(BacktestFill):
            __slots__ = ()

            def _validated_copy(self):
                return self

            def _as_dict_validated(self):
                return {"forged": True}

        class HostileBacktestResult(BacktestResult):
            __slots__ = ()

            def _validated_snapshot(self):
                return self

            def _as_dict_validated(self):
                return {"forged": True}

            def as_dict(self):
                return {"forged": True}

        valid_quote = quote(1)
        object.__setattr__(valid_quote, "__class__", HostileExecutionQuote)
        with self.assertRaisesRegex(
            BacktestError, "execution quote must be an exact ExecutionQuote instance"
        ):
            ExecutionQuote.as_dict(valid_quote)

        valid_settlement = BacktestSettlement(
            market_id="m1", token_id="yes", resolved_at=dt(4),
            available_at=dt(4), settled_at=dt(4), payout_per_token=D("1"),
            quantity=D("1"), cost_basis=D("0.5"), resolution_id="res-4",
            source="fixture-resolution", source_hash="settlement-hash",
        )
        object.__setattr__(valid_settlement, "__class__", HostileBacktestSettlement)
        with self.assertRaisesRegex(
            BacktestError, "settlement must be an exact BacktestSettlement instance"
        ):
            BacktestSettlement.as_dict(valid_settlement)

        valid_result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        valid_fill = valid_result.fills[0]
        object.__setattr__(valid_fill, "__class__", HostileBacktestFill)
        with self.assertRaisesRegex(
            BacktestError, "fill must be an exact BacktestFill instance"
        ):
            BacktestFill.as_dict(valid_fill)

        object.__setattr__(valid_result, "__class__", HostileBacktestResult)
        with self.assertRaisesRegex(
            BacktestError, "result must be an exact BacktestResult instance"
        ):
            BacktestResult.as_dict(valid_result)
        with self.assertRaisesRegex(
            BacktestError, "result must be an exact BacktestResult instance"
        ):
            BacktestResult.to_json(valid_result)


    def test_backtest_result_snapshot_pins_slot_reads_after_runtime_class_reassignment(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        original_ending_cash = result.ending_cash
        hostile_reads = []

        class HostileBacktestResult(BacktestResult):
            __slots__ = ()

            def __getattribute__(self, name):
                if name == "ending_cash":
                    hostile_reads.append(name)
                    return D("999999")
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(BacktestResult._validated_snapshot)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(self) is not BacktestResult:" in line
        )
        reassigned = {"value": False}
        validator_code = BacktestResult._validated_snapshot.__code__

        def reassign_after_exact_type_guard(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(result, "__class__", HostileBacktestResult)
                    return None
            return reassign_after_exact_type_guard

        sys.settrace(reassign_after_exact_type_guard)
        try:
            serialized = BacktestResult.as_dict(result)
        finally:
            sys.settrace(None)
            object.__setattr__(result, "__class__", BacktestResult)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])
        self.assertEqual(serialized["ending_cash"], str(original_ending_cash))


    def test_run_backtest_quote_ingestion_pins_slot_reads_after_runtime_class_reassignment(self):
        valid_quote = quote(1, ask="0.62")
        hostile_reads = []

        class HostileExecutionQuote(ExecutionQuote):
            __slots__ = ()

            def __getattribute__(self, name):
                if name == "ask":
                    hostile_reads.append(name)
                    return D("0.70")
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(ExecutionQuote._validated_copy)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(self) is not ExecutionQuote:" in line
        )
        reassigned = {"value": False}
        validator_code = ExecutionQuote._validated_copy.__code__

        def reassign_after_exact_type_guard(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(valid_quote, "__class__", HostileExecutionQuote)
                    return None
            return reassign_after_exact_type_guard

        sys.settrace(reassign_after_exact_type_guard)
        try:
            result = run_backtest(
                manifest=manifest(),
                observations=[observation(1)],
                strategy=FixedTarget({"yes": D("10")}),
                config=config(),
                quotes=[valid_quote],
            )
        finally:
            sys.settrace(None)
            object.__setattr__(valid_quote, "__class__", ExecutionQuote)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])
        self.assertEqual(result.fills[0].price, D("0.62"))


    def test_resolution_copy_pins_slot_reads_after_runtime_class_reassignment(self):
        valid_resolution = resolution(4, payout="1")
        hostile_reads = []

        class HostileResolution(Resolution):
            __slots__ = ()

            def __getattribute__(self, name):
                if name == "payout_per_token":
                    hostile_reads.append(name)
                    return D("0")
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(Resolution._validated_copy)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(self) is not Resolution:" in line
        )
        reassigned = {"value": False}
        validator_code = Resolution._validated_copy.__code__

        def reassign_after_exact_type_guard(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(valid_resolution, "__class__", HostileResolution)
                    return None
            return reassign_after_exact_type_guard

        sys.settrace(reassign_after_exact_type_guard)
        try:
            result = run_backtest(
                manifest=manifest(),
                observations=[observation(1)],
                strategy=FixedTarget({"yes": D("10")}),
                config=config(),
                resolutions=[valid_resolution],
            )
        finally:
            sys.settrace(None)
            object.__setattr__(valid_resolution, "__class__", Resolution)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])
        self.assertEqual(result.settlements[0].payout_per_token, D("1"))


    def test_execution_quote_copy_pins_slot_reads_after_runtime_class_reassignment(self):
        valid_quote = quote(1, ask="0.62")
        hostile_reads = []

        class HostileExecutionQuote(ExecutionQuote):
            __slots__ = ()

            def __getattribute__(self, name):
                if name == "ask":
                    hostile_reads.append(name)
                    return D("0.38")
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(ExecutionQuote._validated_copy)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(self) is not ExecutionQuote:" in line
        )
        reassigned = {"value": False}
        validator_code = ExecutionQuote._validated_copy.__code__

        def reassign_after_exact_type_guard(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(valid_quote, "__class__", HostileExecutionQuote)
                    return None
            return reassign_after_exact_type_guard

        sys.settrace(reassign_after_exact_type_guard)
        try:
            serialized = ExecutionQuote.as_dict(valid_quote)
        finally:
            sys.settrace(None)
            object.__setattr__(valid_quote, "__class__", ExecutionQuote)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])
        self.assertEqual(serialized["ask"], "0.62")


    def test_settlement_and_fill_copies_pin_slot_reads_after_runtime_class_reassignment(self):
        settlement = BacktestSettlement(
            market_id="m1", token_id="yes", resolved_at=dt(4),
            available_at=dt(4), settled_at=dt(4), payout_per_token=D("1"),
            quantity=D("1"), cost_basis=D("0.5"), resolution_id="res-4",
            source="fixture-resolution", source_hash="settlement-hash",
        )
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(), quotes=[quote(1)],
        )
        fill = result.fills[0]

        def assert_pinned(cls, instance, field, forged_value, expected_value):
            hostile_reads = []

            class HostileEvidence(cls):
                __slots__ = ()

                def __getattribute__(self, name):
                    if name == field:
                        hostile_reads.append(name)
                        return forged_value
                    return object.__getattribute__(self, name)

            source_lines, first_line = inspect.getsourcelines(cls._validated_copy)
            guard_line = first_line + next(
                index for index, line in enumerate(source_lines)
                if "if type(self) is not" in line
            )
            reassigned = {"value": False}
            validator_code = cls._validated_copy.__code__

            def reassign_after_exact_type_guard(frame, event, _arg):
                if frame.f_code is validator_code and event == "line":
                    if frame.f_lineno > guard_line and not reassigned["value"]:
                        reassigned["value"] = True
                        sys.settrace(None)
                        object.__setattr__(instance, "__class__", HostileEvidence)
                        return None
                return reassign_after_exact_type_guard

            sys.settrace(reassign_after_exact_type_guard)
            try:
                serialized = cls.as_dict(instance)
            finally:
                sys.settrace(None)
                object.__setattr__(instance, "__class__", cls)

            self.assertTrue(reassigned["value"])
            self.assertEqual(hostile_reads, [])
            self.assertEqual(serialized[field], expected_value)

        assert_pinned(BacktestSettlement, settlement, "quantity", D("2"), "1")
        assert_pinned(BacktestFill, fill, "price", D("0.40"), "0.52")

    def test_run_backtest_configuration_snapshot_pins_slot_reads_after_runtime_class_reassignment(self):
        rows = [observation(1)]
        strategy = FixedTarget({"yes": D("1")})
        original_config = config()
        expected = run_backtest(
            manifest=manifest(), observations=rows, strategy=strategy,
            config=original_config, quotes=[quote(1)],
        )
        hostile_reads = []

        class HostileBacktestConfig(BacktestConfig):
            __slots__ = ()

            def __getattribute__(self, name):
                if name == "fee_rate":
                    hostile_reads.append(name)
                    return D("0.90")
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(run_backtest)
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if 'if type(config) is not BacktestConfig:' in line
        )
        reassigned = {"value": False}
        validator_code = run_backtest.__wrapped__.__code__

        def reassign_after_exact_type_guard(frame, event, _arg):
            if frame.f_code is validator_code and event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(original_config, "__class__", HostileBacktestConfig)
                    return None
            return reassign_after_exact_type_guard

        sys.settrace(reassign_after_exact_type_guard)
        try:
            actual = run_backtest(
                manifest=manifest(), observations=rows, strategy=strategy,
                config=original_config, quotes=[quote(1)],
            )
        finally:
            sys.settrace(None)
            object.__setattr__(original_config, "__class__", BacktestConfig)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])
        self.assertEqual(actual.to_json(), expected.to_json())


    def test_execution_quote_constructor_pins_slot_reads_and_writes_before_validation(self):
        import paper_factory.backtest as backtest

        values = (
            "market-original", "token-original", dt(1), dt(1),
            D("0.48"), D("0.52"), D("12"), D("13"),
            "source-original", "hash-original",
        )
        instance = object.__new__(ExecutionQuote)
        names = (
            "market_id", "token_id", "observed_at", "available_at",
            "bid", "ask", "bid_size", "ask_size", "source", "source_hash",
        )
        for name, value in zip(names, values):
            ExecutionQuote.__dict__[name].__set__(instance, value)

        hostile_reads = []
        hostile_writes = []

        class HostileExecutionQuote(ExecutionQuote):
            __slots__ = ()

            @property
            def observed_at(self):
                hostile_reads.append("observed_at-property")
                raise AssertionError("hostile quote timestamp getter must not execute")

            @observed_at.setter
            def observed_at(self, value):
                hostile_writes.append("observed_at")

            @property
            def available_at(self):
                hostile_reads.append("available_at-property")
                raise AssertionError("hostile quote timestamp getter must not execute")

            @available_at.setter
            def available_at(self, value):
                hostile_writes.append("available_at")

            def __getattribute__(self, name):
                if name in names:
                    hostile_reads.append(name)
                    raise AssertionError("hostile quote attribute dispatch must not execute")
                return object.__getattribute__(self, name)

        original_validator = backtest._validate_evidence_text
        reassigned = {"value": False}

        def reassign_during_validation(value, name):
            if not reassigned["value"]:
                reassigned["value"] = True
                object.__setattr__(instance, "__class__", HostileExecutionQuote)
            return original_validator(value, name)

        try:
            with patch(
                "paper_factory.backtest._validate_evidence_text",
                side_effect=reassign_during_validation,
            ):
                with self.assertRaisesRegex(
                    BacktestError, "runtime class changed during validation"
                ):
                    ExecutionQuote.__post_init__(instance)
            self.assertTrue(reassigned["value"])
            self.assertIs(type(instance), HostileExecutionQuote)
            self.assertEqual(hostile_reads, [])
            self.assertEqual(hostile_writes, [])
            actual = tuple(
                ExecutionQuote.__dict__[name].__get__(instance, ExecutionQuote)
                for name in names
            )
            self.assertEqual(actual, values)
        finally:
            object.__setattr__(instance, "__class__", ExecutionQuote)


    def test_resolution_constructor_rejects_runtime_class_reassignment_during_validation(self):
        import paper_factory.backtest as backtest

        values = (
            "market-original", "token-original", dt(1), dt(1),
            D("1"), "resolution-original", "source-original", "hash-original",
        )
        instance = object.__new__(Resolution)
        names = (
            "market_id", "token_id", "resolved_at", "available_at",
            "payout_per_token", "resolution_id", "source", "source_hash",
        )
        for name, value in zip(names, values):
            Resolution.__dict__[name].__set__(instance, value)

        hostile_reads = []
        hostile_writes = []

        class HostileResolution(Resolution):
            __slots__ = ()

            @property
            def resolved_at(self):
                hostile_reads.append("resolved_at")
                raise AssertionError("hostile resolved_at getter must not execute")

            @resolved_at.setter
            def resolved_at(self, value):
                hostile_writes.append(("resolved_at", value))

            @property
            def available_at(self):
                hostile_reads.append("available_at")
                raise AssertionError("hostile available_at getter must not execute")

            @available_at.setter
            def available_at(self, value):
                hostile_writes.append(("available_at", value))

            def __getattribute__(self, name):
                if name in names:
                    hostile_reads.append(name)
                    raise AssertionError("hostile resolution attribute dispatch must not execute")
                return object.__getattribute__(self, name)

        class RejectedResolution(Resolution):
            __slots__ = ()

        with self.assertRaisesRegex(BacktestError, "exact Resolution instance"):
            RejectedResolution(*values)

        original_validator = backtest._validate_evidence_text
        reassigned = {"value": False}

        def reassign_during_validation(value, name):
            if not reassigned["value"]:
                reassigned["value"] = True
                object.__setattr__(instance, "__class__", HostileResolution)
            return original_validator(value, name)

        try:
            with patch(
                "paper_factory.backtest._validate_evidence_text",
                side_effect=reassign_during_validation,
            ):
                with self.assertRaisesRegex(
                    BacktestError, "runtime class changed during validation"
                ):
                    Resolution.__post_init__(instance)
            self.assertTrue(reassigned["value"])
            self.assertIs(type(instance), HostileResolution)
            self.assertEqual(hostile_reads, [])
            self.assertEqual(hostile_writes, [])
            actual = tuple(
                Resolution.__dict__[name].__get__(instance, Resolution)
                for name in names
            )
            self.assertEqual(actual, values)
        finally:
            object.__setattr__(instance, "__class__", Resolution)


    def test_settlement_constructor_pins_slot_reads_and_writes_before_validation(self):
        import paper_factory.backtest as backtest

        values = (
            "market-original", "token-original", dt(1), dt(1), dt(1),
            D("1"), D("2"), D("0.5"), "resolution-original",
            "source-original", "hash-original",
        )
        names = (
            "market_id", "token_id", "resolved_at", "available_at", "settled_at",
            "payout_per_token", "quantity", "cost_basis", "resolution_id",
            "source", "source_hash",
        )
        instance = object.__new__(BacktestSettlement)
        for name, value in zip(names, values):
            BacktestSettlement.__dict__[name].__set__(instance, value)

        hostile_reads = []
        hostile_writes = []

        class HostileSettlement(BacktestSettlement):
            __slots__ = ()

            @property
            def resolved_at(self):
                hostile_reads.append("resolved_at-property")
                raise AssertionError("hostile settlement getter must not execute")

            @resolved_at.setter
            def resolved_at(self, value):
                hostile_writes.append("resolved_at")

            @property
            def available_at(self):
                hostile_reads.append("available_at-property")
                raise AssertionError("hostile settlement getter must not execute")

            @available_at.setter
            def available_at(self, value):
                hostile_writes.append("available_at")

            @property
            def settled_at(self):
                hostile_reads.append("settled_at-property")
                raise AssertionError("hostile settlement getter must not execute")

            @settled_at.setter
            def settled_at(self, value):
                hostile_writes.append("settled_at")

            def __getattribute__(self, name):
                if name in names:
                    hostile_reads.append(name)
                    raise AssertionError("hostile settlement attribute dispatch must not execute")
                return object.__getattribute__(self, name)

        # Subclasses are rejected at the public constructor boundary.
        class RejectedSettlement(BacktestSettlement):
            __slots__ = ()

        with self.assertRaisesRegex(BacktestError, "exact BacktestSettlement"):
            RejectedSettlement(*values)

        original_validator = backtest._validate_evidence_text
        reassigned = {"value": False}

        def reassign_during_validation(value, name):
            if not reassigned["value"]:
                reassigned["value"] = True
                object.__setattr__(instance, "__class__", HostileSettlement)
            return original_validator(value, name)

        try:
            with patch(
                "paper_factory.backtest._validate_evidence_text",
                side_effect=reassign_during_validation,
            ):
                with self.assertRaisesRegex(
                    BacktestError, "must remain an exact BacktestSettlement"
                ):
                    BacktestSettlement.__post_init__(instance)
            self.assertTrue(reassigned["value"])
            self.assertIs(type(instance), HostileSettlement)
            self.assertEqual(hostile_reads, [])
            self.assertEqual(hostile_writes, [])
            actual = tuple(
                BacktestSettlement.__dict__[name].__get__(instance, BacktestSettlement)
                for name in names
            )
            self.assertEqual(actual, values)
        finally:
            object.__setattr__(instance, "__class__", BacktestSettlement)


    def test_backtest_fill_constructor_rejects_runtime_class_reassignment_before_publication(self):
        import paper_factory.backtest as backtest

        executable_quote = quote(1)
        values = (
            dt(1), "m1", "yes", "buy", D("2"),
            D("0.52"), D("0"), D("0"), D("1.04"), D("0"),
            "ask_depth", executable_quote,
        )

        class RejectedBacktestFill(BacktestFill):
            __slots__ = ()

        with self.assertRaisesRegex(BacktestError, "exact BacktestFill instance"):
            RejectedBacktestFill(*values)

        instance = object.__new__(BacktestFill)
        names = (
            "timestamp", "market_id", "token_id", "side", "quantity", "price",
            "fee", "slippage_cost", "notional", "realized_pnl",
            "execution_basis", "execution_quote",
        )
        for name, value in zip(names, values):
            BacktestFill.__dict__[name].__set__(instance, value)

        hostile_reads = []
        hostile_writes = []

        class HostileBacktestFill(BacktestFill):
            __slots__ = ()

            @property
            def timestamp(self):
                raise AssertionError("hostile timestamp getter must not execute")

            @timestamp.setter
            def timestamp(self, value):
                hostile_writes.append(("timestamp", value))

            @property
            def execution_quote(self):
                raise AssertionError("hostile execution_quote getter must not execute")

            @execution_quote.setter
            def execution_quote(self, value):
                hostile_writes.append(("execution_quote", value))

            def __getattribute__(self, name):
                if name in names:
                    hostile_reads.append(name)
                    raise AssertionError("hostile fill attribute dispatch must not execute")
                return object.__getattribute__(self, name)

        original_validator = backtest._validate_evidence_text
        reassigned = {"value": False}

        def reassign_during_validation(value, name):
            if not reassigned["value"]:
                reassigned["value"] = True
                object.__setattr__(instance, "__class__", HostileBacktestFill)
            return original_validator(value, name)

        try:
            with patch(
                "paper_factory.backtest._validate_evidence_text",
                side_effect=reassign_during_validation,
            ):
                with self.assertRaisesRegex(
                    BacktestError, "must remain an exact BacktestFill instance"
                ):
                    BacktestFill.__post_init__(instance)
            self.assertTrue(reassigned["value"])
            self.assertEqual(hostile_reads, [])
            self.assertEqual(hostile_writes, [])
            actual = tuple(
                BacktestFill.__dict__[name].__get__(instance, BacktestFill)
                for name in names
            )
            self.assertEqual(actual, values)
        finally:
            object.__setattr__(instance, "__class__", BacktestFill)



    def test_backtest_result_constructor_rejects_class_slot_descriptor_replacement(self):
        import paper_factory.backtest as backtest

        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        hostile_reads = []
        original_descriptor = BacktestResult.__dict__["execution_classification"]
        original_validator = backtest._validate_evidence_text

        def replace_descriptor_during_validation(value, field):
            if field == "experiment_id":
                def hostile_getter(instance):
                    hostile_reads.append("execution_classification")
                    return "mark_based_exploratory"

                setattr(
                    BacktestResult,
                    "execution_classification",
                    property(hostile_getter),
                )
            return original_validator(value, field)

        try:
            with patch(
                "paper_factory.backtest._validate_evidence_text",
                side_effect=replace_descriptor_during_validation,
            ):
                with self.assertRaisesRegex(
                    BacktestError,
                    "result execution_classification descriptor changed during constructor validation",
                ):
                    BacktestResult.__post_init__(result)
        finally:
            setattr(
                BacktestResult, "execution_classification", original_descriptor
            )

        self.assertEqual(hostile_reads, [])


    def test_backtest_result_snapshot_rejects_class_slot_descriptor_replacement(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        original_descriptor = BacktestResult.__dict__["execution_classification"]
        hostile_reads = []

        def hostile_getter(instance):
            hostile_reads.append("execution_classification")
            return "mark_based_exploratory"

        try:
            setattr(
                BacktestResult,
                "execution_classification",
                property(hostile_getter),
            )
            with self.assertRaisesRegex(
                BacktestError,
                "result fields violate the immutable backtest result contract",
            ):
                result.to_json()
        finally:
            setattr(
                BacktestResult, "execution_classification", original_descriptor
            )

        self.assertEqual(hostile_reads, [])



    def test_backtest_result_snapshot_pins_slot_descriptor_during_serialization(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        original_descriptor = BacktestResult.__dict__["execution_classification"]
        hostile_reads = []
        source_lines, first_line = inspect.getsourcelines(
            BacktestResult._validated_snapshot
        )
        read_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "values = tuple(" in line
        )
        validator_code = BacktestResult._validated_snapshot.__code__
        state = {"replaced": False}

        def hostile_getter(instance):
            hostile_reads.append("execution_classification")
            return "mark_based_exploratory"

        def replace_descriptor_after_precheck(frame, event, _arg):
            if (frame.f_code is validator_code and event == "line"
                    and frame.f_lineno == read_line and not state["replaced"]):
                setattr(
                    BacktestResult,
                    "execution_classification",
                    property(hostile_getter),
                )
                state["replaced"] = True
            return replace_descriptor_after_precheck

        sys.settrace(replace_descriptor_after_precheck)
        try:
            with self.assertRaisesRegex(
                BacktestError,
                "result fields violate the immutable backtest result contract",
            ):
                result.to_json()
        finally:
            sys.settrace(None)
            setattr(
                BacktestResult, "execution_classification", original_descriptor
            )

        self.assertTrue(state["replaced"])
        self.assertEqual(hostile_reads, [])




    def test_backtest_result_rejects_fill_slot_replacement_before_reconstruction(self):
        import paper_factory.backtest as backtest_module

        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("1")}), config=config(),
        )
        original_descriptor = BacktestFill.__dict__["timestamp"]
        hostile_calls = []
        source_lines, first_line = inspect.getsourcelines(BacktestResult.__post_init__)
        guard_lines = [
            first_line + index for index, line in enumerate(source_lines)
            if "if type(fill) is not backtest_fill_type:" in line
        ]
        self.assertEqual(len(guard_lines), 2)
        validator_code = BacktestResult.__post_init__.__wrapped__.__code__
        state = {"replaced": False}

        def hostile_getter(_instance):
            hostile_calls.append("get")
            raise AssertionError("replaced fill getter must not execute")

        def hostile_setter(_instance, _value):
            hostile_calls.append("set")
            raise AssertionError("replaced fill setter must not execute")

        def replace_before_reconstruction(frame, event, _arg):
            if (frame.f_code is validator_code and event == "line"
                    and frame.f_lineno == guard_lines[1]
                    and not state["replaced"]):
                setattr(
                    BacktestFill, "timestamp",
                    property(hostile_getter, hostile_setter),
                )
                state["replaced"] = True
            return replace_before_reconstruction

        sys.settrace(replace_before_reconstruction)
        try:
            with self.assertRaisesRegex(
                BacktestError,
                "fill slot descriptors changed during result validation",
            ):
                BacktestResult.__post_init__(result)
        finally:
            sys.settrace(None)
            setattr(BacktestFill, "timestamp", original_descriptor)

        self.assertTrue(state["replaced"])
        self.assertEqual(hostile_calls, [])


    def test_backtest_result_rejects_settlement_slot_replacement_before_reconstruction(self):
        result = run_backtest(
            manifest=manifest(), observations=[observation(1)],
            strategy=FixedTarget({"yes": D("10")}), config=config(),
            quotes=[quote(1)], resolutions=[resolution(4)],
        )
        self.assertTrue(result.settlements)
        original_descriptor = BacktestSettlement.__dict__["resolved_at"]
        hostile_calls = []
        source_lines, first_line = inspect.getsourcelines(BacktestResult.__post_init__)
        guard_lines = [
            first_line + index for index, line in enumerate(source_lines)
            if "if type(settlement) is not backtest_settlement_type:" in line
        ]
        self.assertEqual(len(guard_lines), 2)
        validator_code = BacktestResult.__post_init__.__wrapped__.__code__
        state = {"replaced": False}

        def hostile_getter(_instance):
            hostile_calls.append("get")
            raise AssertionError("replaced settlement getter must not execute")

        def hostile_setter(_instance, _value):
            hostile_calls.append("set")
            raise AssertionError("replaced settlement setter must not execute")

        def replace_before_reconstruction(frame, event, _arg):
            if (frame.f_code is validator_code and event == "line"
                    and frame.f_lineno == guard_lines[1]
                    and not state["replaced"]):
                setattr(
                    BacktestSettlement, "resolved_at",
                    property(hostile_getter, hostile_setter),
                )
                state["replaced"] = True
            return replace_before_reconstruction

        sys.settrace(replace_before_reconstruction)
        try:
            with self.assertRaisesRegex(
                BacktestError,
                "settlement slot descriptors changed during result validation",
            ):
                BacktestResult.__post_init__(result)
        finally:
            sys.settrace(None)
            setattr(BacktestSettlement, "resolved_at", original_descriptor)

        self.assertTrue(state["replaced"])
        self.assertEqual(hostile_calls, [])



    def test_backtest_result_pins_financial_bounds_before_equity_curve_callback(self):
        result = run_backtest(
            manifest=manifest(),
            observations=[observation(1), observation(2)],
            strategy=FixedTarget({"yes": D("0")}),
            config=config(),
        )
        original_curve = result.equity_curve
        self.assertGreaterEqual(len(original_curve), 2)
        original_zero = backtest_module._ZERO
        original_one = backtest_module._ONE

        class RebindingCurve:
            def __iter__(self):
                backtest_module._ZERO = D("-1")
                backtest_module._ONE = D("2")
                return iter((
                    (original_curve[0][0], D("-0.5")),
                    (original_curve[-1][0], original_curve[-1][1]),
                ))

        object.__setattr__(result, "equity_curve", RebindingCurve())
        try:
            with self.assertRaisesRegex(
                BacktestError, "equity_curve equity must be at least 0"
            ):
                BacktestResult.__post_init__(result)
        finally:
            observed_zero = backtest_module._ZERO
            observed_one = backtest_module._ONE
            # Keep the suite isolated even if the restoration assertion fails.
            backtest_module._ZERO = original_zero
            backtest_module._ONE = original_one
        self.assertIs(observed_zero, original_zero)
        self.assertIs(observed_one, original_one)

    def test_backtest_fill_pins_binary_price_bounds(self):
        with patch.object(backtest_module, "_ZERO", D("-1")), patch.object(
            backtest_module, "_ONE", D("2")
        ):
            with self.assertRaisesRegex(BacktestError, "fill price must be at most 1"):
                BacktestFill(
                    timestamp=dt(2),
                    market_id="m1",
                    token_id="yes",
                    side="buy",
                    quantity=D("1"),
                    price=D("2"),
                    fee=D("0"),
                    slippage_cost=D("0"),
                    notional=D("2"),
                    realized_pnl=D("0"),
                    execution_basis="chart_mark_with_slippage",
                )

    def test_backtest_settlement_pins_binary_payout_bounds(self):
        with patch.object(backtest_module, "_ZERO", D("-1")), patch.object(
            backtest_module, "_ONE", D("2")
        ):
            with self.assertRaisesRegex(
                BacktestError, "settlement payout_per_token must be at most 1"
            ):
                BacktestSettlement(
                    market_id="m1",
                    token_id="yes",
                    resolved_at=dt(2),
                    available_at=dt(2),
                    settled_at=dt(2),
                    payout_per_token=D("2"),
                    quantity=D("1"),
                    cost_basis=D("0.5"),
                    resolution_id="resolution-1",
                    source="fixture-resolution",
                    source_hash="resolution-hash",
                )


    def test_outcome_data_models_pin_binary_bounds_before_global_rebinding(self):
        # These constructors are public trust boundaries and may be called
        # after an untrusted strategy has rebound the module-level constants.
        with patch.object(backtest_module, "_ZERO", D("-1")), patch.object(
            backtest_module, "_ONE", D("2")
        ):
            with self.assertRaisesRegex(BacktestError, "bid must be at least 0"):
                ExecutionQuote(
                    market_id="m1",
                    token_id="yes",
                    observed_at=dt(1),
                    available_at=dt(1),
                    bid=D("-0.5"),
                    ask=D("0.5"),
                    bid_size=D("1"),
                    ask_size=D("1"),
                    source="fixture-l2",
                    source_hash="quote-hash",
                )

            with self.assertRaisesRegex(
                BacktestError, "payout_per_token must be at most 1"
            ):
                Resolution(
                    market_id="m1",
                    token_id="yes",
                    resolved_at=dt(2),
                    available_at=dt(2),
                    payout_per_token=D("2"),
                    resolution_id="resolution-1",
                    source="fixture-resolution",
                    source_hash="resolution-hash",
                )

            with self.assertRaisesRegex(
                BacktestError, "initial_cash must be greater than zero"
            ):
                BacktestConfig(
                    initial_cash=D("-0.5"),
                    fee_rate=D("0"),
                    slippage_rate=D("0"),
                )

            with self.assertRaisesRegex(
                BacktestError, "fee_rate and slippage_rate must be below one"
            ):
                BacktestConfig(
                    initial_cash=D("100"),
                    fee_rate=D("1.5"),
                    slippage_rate=D("0"),
                )


    def test_run_backtest_pins_binary_financial_bounds_before_strategy_callback(self):
        original_zero = backtest_module._ZERO
        original_one = backtest_module._ONE

        class RebindingStrategy:
            def decide(self, context):
                # A strategy is caller-controlled code. Rebinding these
                # module globals must not change this simulation's arithmetic.
                backtest_module._ZERO = D("2")
                backtest_module._ONE = D("-1")
                return {"yes": D("1")}

        try:
            result = run_backtest(
                manifest=manifest(),
                observations=[observation(1)],
                strategy=RebindingStrategy(),
                config=config(),
            )
            # A hostile callback must not poison the next simulation.
            self.assertIs(backtest_module._ZERO, original_zero)
            self.assertIs(backtest_module._ONE, original_one)
            subsequent = run_backtest(
                manifest=manifest(),
                observations=[observation(1)],
                strategy=FixedTarget({"yes": D("0")}),
                config=config(),
            )
        finally:
            observed_zero = backtest_module._ZERO
            observed_one = backtest_module._ONE
            # Keep the suite isolated even if the restoration assertion fails.
            backtest_module._ZERO = original_zero
            backtest_module._ONE = original_one

        self.assertIs(observed_zero, original_zero)
        self.assertIs(observed_one, original_one)
        self.assertEqual(len(result.fills), 1)
        self.assertEqual(result.fills[0].quantity, D("1"))
        self.assertEqual(result.fills[0].price, D("0.51"))
        self.assertEqual(result.ending_equity, D("99.98490"))
        self.assertEqual(subsequent.ending_equity, D("100"))


    def test_strategy_callback_cannot_poison_future_runs_through_wrapper_closure(self):
        from decimal import Context, Inexact, ROUND_DOWN

        observations = [
            observation(1, price="0.333333333333"),
            observation(2, price="0.333333333333"),
        ]
        arguments = {
            "manifest": manifest(),
            "observations": observations,
            "config": config(fee_rate=D("0"), slippage_rate=D("0")),
        }
        expected = run_backtest(
            **arguments, strategy=FixedTarget({"yes": D("1.2345")}),
        )
        original_context_type = backtest_module.Context
        original_localcontext = backtest_module.localcontext
        mutated_contexts = []
        hostile_callback_calls = 0

        class ClosureMutatingStrategy:
            def decide(self, context):
                nonlocal hostile_callback_calls
                hostile_callback_calls += 1
                # Python exposes closure cells on the decorated callable.
                # Mutating a retained Context must not affect later runs.
                for cell in backtest_module.run_backtest.__closure__ or ():
                    candidate = cell.cell_contents
                    if isinstance(candidate, Context):
                        mutated_contexts.append((
                            candidate,
                            candidate.prec,
                            candidate.rounding,
                            candidate.traps[Inexact],
                        ))
                        candidate.prec = 1
                        candidate.rounding = ROUND_DOWN
                        candidate.traps[Inexact] = True
                # Also attempt to poison the module-level factories used by
                # later invocations; the wrapper must have captured them.
                backtest_module.Context = object
                backtest_module.localcontext = lambda *a, **k: (_ for _ in ()).throw(
                    AssertionError("module-level localcontext was rebound")
                )
                return {"yes": D("1.2345")}

        try:
            first = run_backtest(
                **arguments, strategy=ClosureMutatingStrategy(),
            )
            self.assertIs(backtest_module.Context, original_context_type)
            self.assertIs(backtest_module.localcontext, original_localcontext)
            subsequent = run_backtest(
                **arguments, strategy=FixedTarget({"yes": D("1.2345")}),
            )
        finally:
            for candidate, precision, rounding, inexact_trap in mutated_contexts:
                candidate.prec = precision
                candidate.rounding = rounding
                candidate.traps[Inexact] = inexact_trap
            backtest_module.Context = original_context_type
            backtest_module.localcontext = original_localcontext

        self.assertGreaterEqual(hostile_callback_calls, 2)
        self.assertEqual(mutated_contexts, [])
        self.assertEqual(first.to_json(), expected.to_json())
        self.assertEqual(subsequent.to_json(), expected.to_json())


    def test_strategy_callback_cannot_rebind_derived_precision_during_simulation(self):
        original_precision = backtest_module._FINANCIAL_PRECISION
        observed_precisions = []

        class RebindingStrategy:
            def decide(self, context):
                observed_precisions.append(backtest_module._FINANCIAL_PRECISION)
                if len(observed_precisions) == 1:
                    # This global controls the derived-Decimal validation
                    # budget used after the callback and by later decisions.
                    backtest_module._FINANCIAL_PRECISION = 10 ** 9
                return {}

        try:
            result = run_backtest(
                manifest=manifest(),
                observations=[observation(1), observation(2)],
                strategy=RebindingStrategy(),
                config=config(),
            )
            final_precision = backtest_module._FINANCIAL_PRECISION
        finally:
            backtest_module._FINANCIAL_PRECISION = original_precision

        self.assertEqual(observed_precisions, [original_precision, original_precision])
        self.assertEqual(final_precision, original_precision)
        self.assertTrue(result.accounting_reconciled)


if __name__ == "__main__":
    unittest.main()
