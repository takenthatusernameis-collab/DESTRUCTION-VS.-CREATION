import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from paper_factory.backtest import BacktestConfig, Resolution
from paper_factory.research import HistoricalObservation
from paper_factory.walk_forward import (
    ImmutableExperimentStore, WalkForwardError, WalkForwardFold,
    WalkForwardProtocol, run_walk_forward,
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
    def test_training_callback_never_receives_oos_and_fold_reconciles(self):
        seen = []
        def fit(training, fold):
            seen.append((training, fold))
            self.assertTrue(all(row.observed_at <= fold.training_cutoff for row in training))
            return FixedStrategy()

        result = run_walk_forward(
            protocol=protocol(),
            observations=[obs(1), obs(2, "0.5")],
            strategy_factory=fit,
            resolutions=[Resolution("m1", "yes", dt(3), D("1"), "r1", "fixture", "resolution-1")],
        )
        self.assertEqual(len(seen), 1)
        self.assertEqual([x.observed_at for x in seen[0][0]], [dt(1)])
        fold = result.folds[0]
        self.assertEqual(fold.training_observations, 1)
        self.assertEqual(fold.oos_observations, 1)
        self.assertEqual(result.execution_classification, "mark_based_exploratory")
        self.assertFalse(result.promotion_eligible)
        self.assertEqual(result.compounded_oos_return, D("0.00484900"))
        self.assertEqual(result.mean_fold_return, D("0.00484900"))
        self.assertTrue(fold.as_dict()["backtest"]["accounting_reconciled"])

    def test_late_arrival_is_not_used_for_training_or_before_availability(self):
        late_training = obs(1, available_day=2)
        fit_rows = []
        result = run_walk_forward(
            protocol=protocol(),
            observations=[late_training, obs(2)],
            strategy_factory=lambda rows, fold: (fit_rows.extend(rows) or FixedStrategy()),
        )
        self.assertEqual(fit_rows, [])
        self.assertEqual(result.folds[0].training_observations, 0)  # fail-closed below
