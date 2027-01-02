"""Leakage-resistant contracts for historical research and OOS promotion.

This module deliberately does not fetch or fabricate market observations. It
validates caller-supplied, provenance-bearing observations and enforces a
chronological holdout boundary before a candidate can be considered for
forward paper testing.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal
from typing import Iterable, Sequence

from .decimal_safety import is_supported_decimal


class ResearchValidationError(ValueError):
    """Raised when a research dataset or experiment violates its contract."""


MAX_RESEARCH_OBSERVATIONS = 100_000

_HISTORICAL_OBSERVATION_FIELDS = (
    "market_id", "token_id", "observed_at", "available_at",
    "price", "source", "source_hash", "resolved",
)
_EXPERIMENT_MANIFEST_FIELDS = (
    "experiment_id", "hypothesis", "strategy_version", "dataset_id",
    "decision_cutoff", "oos_start", "oos_end", "embargo",
    "fee_rate", "slippage_rate",
)
_PROMOTION_EVIDENCE_FIELDS = (
    "manifest_id", "training_complete", "oos_complete", "costs_included",
    "leakage_checks_passed", "robustness_checks_passed",
    "multiple_testing_accounted_for", "oos_observations",
    "oos_net_return", "oos_max_drawdown",
)


def _pinned_slot_values(instance, record_type, field_names):
    """Read exact-record fields through trusted defining-class slot descriptors."""
    try:
        return tuple(
            record_type.__dict__[name].__get__(instance, record_type)
            for name in field_names
        )
    except Exception:
        raise ResearchValidationError(
            f"{record_type.__name__} fields violate the research contract"
        ) from None



def _utc_instant(value: datetime) -> datetime:
    """Canonicalize validated timestamps before equality or ordering checks.

    Python compares datetimes sharing one ZoneInfo object by wall time and
    ignores ``fold`` during a DST rollback, collapsing distinct instants.
    """
    return value.astimezone(timezone.utc)


def _trusted_aware_datetime(value: object) -> bool:
    """Accept only exact datetimes backed by standard, non-overridable timezones.

    An exact datetime may still carry caller-defined tzinfo. Calling its
    utcoffset() before checking the timezone type executes untrusted code.
    """
    return (
        type(value) is datetime
        and type(value.tzinfo) in (timezone, ZoneInfo)
        and value.utcoffset() is not None
    )


def _bounded_observation_snapshot(
    observations: Iterable[HistoricalObservation], name: str
) -> tuple[HistoricalObservation, ...]:
    """Consume at most the configured observation budget plus one sentinel row."""
    try:
        iterator = iter(observations)
    except Exception:
        raise ResearchValidationError(f"{name} must be iterable") from None
    rows: list[HistoricalObservation] = []
    while len(rows) <= MAX_RESEARCH_OBSERVATIONS:
        try:
            rows.append(next(iterator))
        except StopIteration:
            return tuple(rows)
        except Exception:
            raise ResearchValidationError(f"{name} iteration failed") from None
    raise ResearchValidationError(
        f"{name} exceeds supported observation budget ({MAX_RESEARCH_OBSERVATIONS})"
    )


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
        for field_name, value in (
            ("market_id", self.market_id), ("token_id", self.token_id),
            ("source", self.source), ("source_hash", self.source_hash),
        ):
            if type(value) is not str or not value.strip():
                raise ResearchValidationError(f"{field_name} must be a non-empty string")
        for field_name, value in (("observed_at", self.observed_at), ("available_at", self.available_at)):
            if not _trusted_aware_datetime(value):
                raise ResearchValidationError(f"{field_name} must be a timezone-aware datetime")
            object.__setattr__(self, field_name, _utc_instant(value))
        if self.available_at < self.observed_at:
            raise ResearchValidationError("observation availability precedes observation")
        if type(self.resolved) is not bool:
            raise ResearchValidationError("resolved must be a boolean")
        if not is_supported_decimal(self.price):
            raise ResearchValidationError(
                "outcome-token price must be an exact finite Decimal within the precision/exponent budget"
            )
        if not Decimal("0") <= self.price <= Decimal("1"):
            raise ResearchValidationError("outcome-token price must be finite and within [0, 1]")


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
            value = getattr(self, name)
            if type(value) is not str or not value.strip():
                raise ResearchValidationError(f"{name} must be a non-empty string")
        for name, value in (("decision_cutoff", self.decision_cutoff), ("oos_start", self.oos_start), ("oos_end", self.oos_end)):
            if not _trusted_aware_datetime(value):
                raise ResearchValidationError(f"{name} must be a timezone-aware datetime")
            object.__setattr__(self, name, _utc_instant(value))
        if self.oos_start <= self.decision_cutoff:
            raise ResearchValidationError("OOS must begin strictly after the training cutoff")
        if self.oos_end <= self.oos_start:
            raise ResearchValidationError("OOS end must be after OOS start")
        if type(self.embargo) is not timedelta or self.embargo < timedelta(0):
            raise ResearchValidationError("embargo must be a nonnegative timedelta")
        for name, value in (("fee_rate", self.fee_rate), ("slippage_rate", self.slippage_rate)):
            if not is_supported_decimal(value):
                raise ResearchValidationError(
                    f"{name} must be an exact finite Decimal within the precision/exponent budget"
                )
            if not Decimal("0") <= value < Decimal("1"):
                raise ResearchValidationError(f"{name} must be finite and in [0, 1)")


@dataclass(frozen=True, slots=True)
class ResearchSplit:
    """Immutable, detached training and OOS partitions.

    Snapshot both containers and their rows: frozen dataclasses do not protect
    caller-owned lists, nor instances deliberately altered with object.__setattr__.
    """
    training: tuple[HistoricalObservation, ...]
    out_of_sample: tuple[HistoricalObservation, ...]

    def __post_init__(self) -> None:
        for field_name in ("training", "out_of_sample"):
            try:
                supplied = _bounded_observation_snapshot(
                    getattr(self, field_name), field_name
                )
            except TypeError as exc:
                raise ResearchValidationError(
                    f"{field_name} must be an iterable of historical observations"
                ) from exc
            detached: list[HistoricalObservation] = []
            partition_keys: set[tuple[str, str, datetime]] = set()
            for row in supplied:
                if type(row) is not HistoricalObservation:
                    raise ResearchValidationError(
                        f"{field_name} must contain HistoricalObservation instances"
                    )
                try:
                    validated_row = HistoricalObservation(*_pinned_slot_values(
                        row, HistoricalObservation, _HISTORICAL_OBSERVATION_FIELDS
                    ))
                except ResearchValidationError:
                    raise
                except (AttributeError, TypeError, ValueError, OverflowError) as exc:
                    raise ResearchValidationError(
                        f"{field_name} contains an invalid historical observation"
                    ) from exc
                if validated_row.resolved:
                    raise ResearchValidationError(
                        f"{field_name} must not contain resolved observations"
                    )
                key = (
                    validated_row.market_id,
                    validated_row.token_id,
                    validated_row.observed_at,
                )
                if key in partition_keys:
                    raise ResearchValidationError(
                        f"{field_name} contains duplicate observations"
                    )
                partition_keys.add(key)
                detached.append(validated_row)
            if not detached:
                raise ResearchValidationError(f"{field_name} must not be empty")
            previous: datetime | None = None
            for row in detached:
                if previous is not None and row.observed_at < previous:
                    raise ResearchValidationError(
                        f"{field_name} observations must be chronologically ordered"
                    )
                previous = row.observed_at
            object.__setattr__(self, field_name, tuple(detached))

        training = self.training
        out_of_sample = self.out_of_sample
        training_keys = {
            (row.market_id, row.token_id, row.observed_at) for row in training
        }
        oos_keys = {
            (row.market_id, row.token_id, row.observed_at) for row in out_of_sample
        }
        if training_keys.intersection(oos_keys):
            raise ResearchValidationError(
                "training and OOS partitions contain duplicate observations"
            )
        if max(row.observed_at for row in training) >= min(
            row.observed_at for row in out_of_sample
        ):
            raise ResearchValidationError("training and OOS periods overlap")


def validate_manifest(manifest: ExperimentManifest) -> ExperimentManifest:
    """Reconstruct a manifest through its full constructor contract.

    Frozen dataclasses can be deserialized or mutated after construction;
    callers must not treat the original __post_init__ as a trust boundary.
    """
    if type(manifest) is not ExperimentManifest:
        raise ResearchValidationError("manifest must be an ExperimentManifest instance")
    try:
        return ExperimentManifest(*_pinned_slot_values(
            manifest, ExperimentManifest, _EXPERIMENT_MANIFEST_FIELDS
        ))
    except ResearchValidationError:
        raise
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise ResearchValidationError("manifest fields violate the experiment contract") from exc


def validate_observations(
    observations: Iterable[HistoricalObservation], *, dataset_as_of: datetime
) -> tuple[HistoricalObservation, ...]:
    """Reconstruct and validate chronology, identity and point-in-time availability."""
    if not _trusted_aware_datetime(dataset_as_of):
        raise ResearchValidationError("dataset_as_of must be a timezone-aware datetime")
    dataset_as_of = _utc_instant(dataset_as_of)
    try:
        supplied = _bounded_observation_snapshot(observations, "observations")
    except TypeError as exc:
        raise ResearchValidationError("observations must be iterable") from exc
    if not supplied:
        raise ResearchValidationError("dataset is empty")

    rows_list: list[HistoricalObservation] = []
    for row in supplied:
        if type(row) is not HistoricalObservation:
            raise ResearchValidationError(
                "observations must contain HistoricalObservation instances"
            )
        try:
            rows_list.append(HistoricalObservation(*_pinned_slot_values(
                row, HistoricalObservation, _HISTORICAL_OBSERVATION_FIELDS
            )))
        except ResearchValidationError:
            raise
        except (AttributeError, TypeError, ValueError, OverflowError) as exc:
            raise ResearchValidationError(
                "observation fields violate the historical observation contract"
            ) from exc

    rows = tuple(rows_list)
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
    oos_end] and available by the OOS horizon. Resolved rows are excluded from
    both partitions because current resolution status is not point-in-time
    evidence. Silently dropping them would make sample membership depend on
    future-known status and introduce survivorship/selection bias. Without a
    point-in-time resolution-availability timestamp, fail closed instead.
    Consumers must use available_at as the decision time rather than backdating
    delayed observations.
    """
    manifest = validate_manifest(manifest)
    rows = validate_observations(observations, dataset_as_of=manifest.oos_end)
    if any(row.resolved for row in rows):
        raise ResearchValidationError(
            "resolved observations lack point-in-time resolution availability; "
            "refusing survivorship-biased sample exclusion"
        )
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
        # Frozen dataclasses are subclassable. Reject subclasses before reading
        # any fields so caller-overridden attribute access cannot forge a pass.
        if type(self) is not PromotionEvidence:
            return False
        # Pin every field immediately after the exact-type guard. A concurrent
        # runtime-class reassignment must not redirect OOS evidence reads.
        try:
            values = _pinned_slot_values(
                self, PromotionEvidence, _PROMOTION_EVIDENCE_FIELDS
            )
        except ResearchValidationError:
            return False
        (manifest_id, training_complete, oos_complete, costs_included,
         leakage_checks_passed, robustness_checks_passed,
         multiple_testing_accounted_for, oos_observations,
         oos_net_return, oos_max_drawdown) = values
        # Malformed evidence must block promotion rather than leak AttributeError
        # or coerce truthy non-boolean values into a passing gate.
        if type(manifest_id) is not str or not manifest_id.strip():
            return False
        flags = (
            training_complete, oos_complete, costs_included,
            leakage_checks_passed, robustness_checks_passed,
            multiple_testing_accounted_for,
        )
        if any(type(flag) is not bool for flag in flags):
            return False
        if type(oos_observations) is not int:
            return False
        if (not is_supported_decimal(oos_net_return)
                or not is_supported_decimal(oos_max_drawdown)):
            return False
        return all((
            *flags,
            oos_observations > 0,
            oos_net_return > Decimal("0"),
            Decimal("0") <= oos_max_drawdown <= Decimal("1"),
        ))
