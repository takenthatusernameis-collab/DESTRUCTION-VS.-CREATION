"""Leakage-resistant contracts for historical research and OOS promotion.

This module deliberately does not fetch or fabricate market observations. It
validates caller-supplied, provenance-bearing observations and enforces a
chronological holdout boundary before a candidate can be considered for
forward paper testing.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Iterable, Sequence


class ResearchValidationError(ValueError):
    """Raised when a research dataset or experiment violates its contract."""


@dataclass(frozen=True, slots=True)
class HistoricalObservation:
    market_id: str
    token_id: str
    observed_at: datetime
    available_at: datetime
    price: Decimal
    source: str
    source_hash: str
    resolved: bool = False

    def __post_init__(self) -> None:
        if not self.market_id.strip() or not self.token_id.strip():
            raise ResearchValidationError("market_id and token_id are required")
        for field_name, value in (("observed_at", self.observed_at), ("available_at", self.available_at)):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ResearchValidationError(f"{field_name} must be timezone-aware")
        if self.available_at < self.observed_at:
            raise ResearchValidationError("available_at cannot precede observed_at")
        if not self.price.is_finite() or not Decimal("0") <= self.price <= Decimal("1"):
            raise ResearchValidationError("outcome-token price must be finite and within [0, 1]")
        if not self.source.strip() or not self.source_hash.strip():
            raise ResearchValidationError("source and source_hash provenance are required")


@dataclass(frozen=True, slots=True)
class ExperimentManifest:
    experiment_id: str
    hypothesis: str
    strategy_version: str
    dataset_id: str
    decision_cutoff: datetime
    oos_start: datetime
    oos_end: datetime
    embargo: timedelta = timedelta(0)
    fee_rate: Decimal = Decimal("0")
    slippage_rate: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        for name in ("experiment_id", "hypothesis", "strategy_version", "dataset_id"):
            if not getattr(self, name).strip():
                raise ResearchValidationError(f"{name} is required")
        for name, value in (("decision_cutoff", self.decision_cutoff), ("oos_start", self.oos_start), ("oos_end", self.oos_end)):
            if value.tzinfo is None or value.utcoffset() is None:
                raise ResearchValidationError(f"{name} must be timezone-aware")
        if self.oos_start <= self.decision_cutoff:
            raise ResearchValidationError("OOS must begin strictly after the training cutoff")
        if self.oos_end <= self.oos_start:
            raise ResearchValidationError("OOS end must be after OOS start")
        if self.embargo < timedelta(0):
            raise ResearchValidationError("embargo cannot be negative")
        for name, value in (("fee_rate", self.fee_rate), ("slippage_rate", self.slippage_rate)):
            if not value.is_finite() or not Decimal("0") <= value < Decimal("1"):
                raise ResearchValidationError(f"{name} must be finite and in [0, 1)")


@dataclass(frozen=True, slots=True)
class ResearchSplit:
    training: tuple[HistoricalObservation, ...]
    out_of_sample: tuple[HistoricalObservation, ...]


def validate_observations(
    observations: Iterable[HistoricalObservation], *, dataset_as_of: datetime
) -> tuple[HistoricalObservation, ...]:
    """Validate chronology, identity uniqueness and point-in-time availability."""
    if dataset_as_of.tzinfo is None or dataset_as_of.utcoffset() is None:
        raise ResearchValidationError("dataset_as_of must be timezone-aware")
    rows = tuple(observations)
    if not rows:
        raise ResearchValidationError("dataset is empty")
    keys: set[tuple[str, str, datetime]] = set()
    previous: datetime | None = None
    for row in rows:
        key = (row.market_id, row.token_id, row.observed_at)
        if key in keys:
            raise ResearchValidationError("duplicate market/token observation timestamp")
        keys.add(key)
        if row.available_at > dataset_as_of:
            raise ResearchValidationError("observation was not available at dataset_as_of")
        if previous is not None and row.observed_at < previous:
            raise ResearchValidationError("observations must be chronologically ordered")
        previous = row.observed_at
    return rows


def chronological_split(
    observations: Sequence[HistoricalObservation], manifest: ExperimentManifest
) -> ResearchSplit:
    """Create non-overlapping train/OOS partitions with an explicit embargo.

    Training rows must be observed no later than decision_cutoff and already
    available at that cutoff. OOS rows must be observed inside [oos_start,
    oos_end] and available no later than their own observation timestamp.
    """
    rows = validate_observations(observations, dataset_as_of=manifest.oos_end)
    embargo_start = manifest.decision_cutoff + manifest.embargo
    training = tuple(
        row for row in rows
        if row.observed_at <= manifest.decision_cutoff
        and row.available_at <= manifest.decision_cutoff
    )
    oos = tuple(
        row for row in rows
        if row.observed_at >= manifest.oos_start
        and row.observed_at <= manifest.oos_end
        and row.observed_at >= embargo_start
        and row.available_at <= row.observed_at
    )
    if not training:
        raise ResearchValidationError("no point-in-time eligible training observations")
    if not oos:
        raise ResearchValidationError("no strictly unseen OOS observations")
    if max(row.observed_at for row in training) >= min(row.observed_at for row in oos):
        raise ResearchValidationError("training and OOS periods overlap")
    return ResearchSplit(training=training, out_of_sample=oos)


@dataclass(frozen=True, slots=True)
class PromotionEvidence:
    """Evidence required before a strategy may enter forward paper testing."""
    manifest_id: str
    training_complete: bool
    oos_complete: bool
    costs_included: bool
    leakage_checks_passed: bool
    robustness_checks_passed: bool
    multiple_testing_accounted_for: bool
    oos_observations: int
    oos_net_return: Decimal
    oos_max_drawdown: Decimal

    def eligible_for_forward_testing(self) -> bool:
        return all((
            bool(self.manifest_id.strip()),
            self.training_complete,
            self.oos_complete,
            self.costs_included,
            self.leakage_checks_passed,
            self.robustness_checks_passed,
            self.multiple_testing_accounted_for,
            self.oos_observations > 0,
            self.oos_net_return.is_finite(),
            self.oos_max_drawdown.is_finite(),
            self.oos_net_return > Decimal("0"),
            Decimal("0") <= self.oos_max_drawdown <= Decimal("1"),
        ))
