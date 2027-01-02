"""Leakage-resistant walk-forward OOS evaluation and immutable result storage.

Strategies are fitted only on each fold's point-in-time training rows. OOS rows,
quotes and resolutions are passed to the backtest engine only after the fold
boundary is frozen. This module never fetches data or creates paper positions.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Callable, Mapping, Sequence

from .backtest import BacktestConfig, BacktestError, BacktestFill, BacktestResult, BacktestSettlement, ExecutionQuote, Resolution, run_backtest
from .research import (
    MAX_RESEARCH_OBSERVATIONS, ExperimentManifest, HistoricalObservation,
    ResearchValidationError, _utc_instant, validate_observations,
)
from .decimal_safety import financial_precision, is_supported_decimal


class WalkForwardError(ValueError):
    """Raised when a walk-forward protocol cannot be evaluated safely."""


_WALK_FORWARD_ERROR = WalkForwardError


_WALK_FORWARD_FOLD_FIELDS = (
    "fold_id", "training_cutoff", "oos_start", "oos_end", "embargo",
)
_WALK_FORWARD_PROTOCOL_FIELDS = (
    "experiment_id", "hypothesis", "dataset_id", "strategy_family", "folds",
    "initial_cash", "fee_rate", "slippage_rate", "min_training_observations",
    "min_oos_observations", "max_quote_age", "require_executable",
    "insufficient_liquidity_policy", "hypotheses_tested",
)

_WALK_FORWARD_EVALUATION_FIELDS = (
    "fold_id", "training_observations", "oos_observations",
    "training_max_observed_at", "training_max_available_at",
    "oos_min_observed_at", "oos_max_observed_at",
    "oos_late_arrivals", "result_json",
)
_WALK_FORWARD_RESULT_FIELDS = (
    "experiment_id", "protocol_sha256", "folds", "hypotheses_tested",
    "compounded_oos_return", "mean_fold_return",
    "execution_classification", "promotion_eligible",
)


def _pinned_slot_descriptor(
    record_type, field_name, _registry=None, _error_type=_WALK_FORWARD_ERROR,
):
    """Resolve only import-time slot descriptors and the original error class."""
    if WalkForwardError is not _error_type:
        raise _error_type("walk-forward error class changed")
    if _WALK_FORWARD_RECORD_SLOT_DESCRIPTORS is not _registry:
        raise _error_type("walk-forward slot descriptor registry changed")
    descriptors = _registry.get(record_type)
    descriptor = descriptors.get(field_name) if descriptors is not None else None
    if descriptor is None or record_type.__dict__.get(field_name) is not descriptor:
        raise _error_type(f"{record_type.__name__} slot descriptors changed")
    return descriptor


def _pinned_slot_values(
    instance, record_type, field_names,
    _descriptor=_pinned_slot_descriptor, _error_type=_WALK_FORWARD_ERROR,
):
    """Read immutable record fields through module-pinned defining descriptors.

    Exact-type checks alone are not sufficient: a callback can replace a class
    slot descriptor before result validation. Pin descriptors at import time,
    reject replacement before invoking any getter, and bypass subclass
    __getattribute__ dispatch when reading the original evidence.
    """
    descriptors = tuple(
        _descriptor(record_type, name) for name in field_names
    )
    try:
        return tuple(
            descriptor.__get__(instance, record_type) for descriptor in descriptors
        )
    except Exception:
        raise _error_type(
            f"{record_type.__name__} fields violate the frozen walk-forward contract"
        ) from None


# Python's minimum enabled int-to-decimal conversion limit is 640 digits.
# Keep every serialized hypothesis count below that interpreter-independent cap.
MAX_WALK_FORWARD_HYPOTHESES = 10 ** 640 - 1


def _strict_canonical_json_object(raw: object, field: str) -> dict:
    """Parse an immutable evidence object without accepting duplicate JSON keys."""
    if type(raw) is not str:
        raise WalkForwardError(f"{field} is not valid JSON")

    def reject_duplicate_keys(pairs):
        payload = {}
        for key, value in pairs:
            if key in payload:
                raise WalkForwardError(f"{field} contains duplicate JSON object keys")
            payload[key] = value
        return payload

    try:
        payload = json.loads(raw, object_pairs_hook=reject_duplicate_keys)
    except WalkForwardError:
        raise
    except (TypeError, ValueError) as exc:
        raise WalkForwardError(f"{field} is not valid JSON") from exc
    if type(payload) is not dict:
        raise WalkForwardError(f"{field} must be a JSON object")
    return payload


@financial_precision
def _aggregate_fold_returns(values: Sequence[Decimal]) -> tuple[Decimal, Decimal]:
    """Aggregate fold returns under the repository's fixed financial context.

    Walk-forward summaries are persisted and later independently reconciled;
    their values must not depend on the caller's ambient Decimal precision or
    rounding mode.
    """
    if not values:
        raise WalkForwardError("at least one fold return is required")
    compounded_factor = Decimal(1)
    for value in values:
        compounded_factor *= Decimal(1) + value
    mean_return = sum(values, Decimal(0)) / Decimal(len(values))
    return compounded_factor - Decimal(1), mean_return


def _bounded_input_snapshot(values, name: str):
    """Snapshot untrusted iterables under a budget pinned before callbacks."""
    # __iter__ and __next__ are caller-controlled callbacks. Capture both the
    # resource ceiling and domain error class before invoking either so an
    # iterable cannot widen its own consumption budget mid-snapshot.
    max_rows = MAX_RESEARCH_OBSERVATIONS
    error_type = WalkForwardError
    try:
        iterator = iter(values)
    except Exception:
        raise error_type(f"{name} must be iterable") from None
    rows = []
    while len(rows) <= max_rows:
        try:
            rows.append(next(iterator))
        except StopIteration:
            return tuple(rows)
        except Exception:
            raise error_type(f"{name} iteration failed") from None
    raise error_type(
        f"{name} exceeds supported input budget ({max_rows})"
    )


@dataclass(frozen=True, slots=True)
class WalkForwardFold:
    fold_id: str
    training_cutoff: datetime
    oos_start: datetime
    oos_end: datetime
    embargo: timedelta = timedelta(0)

    def __post_init__(self):
        # Pin every constructor input before validation. A frozen/slotted
        # instance can still be reassigned to a compatible subclass while
        # __post_init__ is running; subsequent reads must not dispatch through
        # that subclass's __getattribute__.
        values = _pinned_slot_values(self, WalkForwardFold, _WALK_FORWARD_FOLD_FIELDS)
        fold_id, training_cutoff, oos_start, oos_end, embargo = values
        if type(fold_id) is not str or not fold_id.strip():
            raise WalkForwardError("fold_id must be non-empty")
        for name, value in (
            ("training_cutoff", training_cutoff),
            ("oos_start", oos_start),
            ("oos_end", oos_end),
        ):
            if not _trusted_aware_datetime(value):
                raise WalkForwardError(
                    f"{name} must be timezone-aware with a trusted timezone"
                )
            object.__setattr__(self, name, _utc_instant(value))
        if oos_start <= training_cutoff or oos_end <= oos_start:
            raise WalkForwardError("fold windows must be strictly chronological")
        if type(embargo) is not timedelta or embargo < timedelta(0):
            raise WalkForwardError("embargo must be a nonnegative timedelta")
        if oos_start < training_cutoff + embargo:
            raise WalkForwardError("OOS begins inside the required embargo")


@dataclass(frozen=True, slots=True)
class WalkForwardProtocol:
    experiment_id: str
    hypothesis: str
    dataset_id: str
    strategy_family: str
    folds: tuple[WalkForwardFold, ...]
    initial_cash: Decimal
    fee_rate: Decimal
    slippage_rate: Decimal
    min_training_observations: int = 1
    min_oos_observations: int = 1
    max_quote_age: timedelta = timedelta(minutes=5)
    require_executable: bool = False
    insufficient_liquidity_policy: str = "reject"
    hypotheses_tested: int = 1

    def __post_init__(self):
        if type(self) is not WalkForwardProtocol:
            raise WalkForwardError("protocol must be an exact WalkForwardProtocol instance")
        # Snapshot every constructor field through the defining slot
        # descriptors before validating any caller-controlled value. Keep
        # using these locals so runtime-class reassignment cannot redirect
        # later reads through a hostile subclass.
        protocol_values = _protocol_slot_values(self)
        (
            experiment_id, hypothesis, dataset_id, strategy_family, supplied_folds,
            initial_cash, fee_rate, slippage_rate, min_training_observations,
            min_oos_observations, max_quote_age, require_executable,
            insufficient_liquidity_policy, hypotheses_tested,
        ) = protocol_values

        # A frozen dataclass does not freeze a caller-owned list. Snapshot the
        # iterable before validation and hashing so later mutation cannot
        # silently change the experiment protocol.
        # Fold iteration is caller-controlled. Pin both independent limits before
        # invoking it so a generator cannot widen later scalar validation either.
        max_observations = MAX_RESEARCH_OBSERVATIONS
        max_hypotheses = MAX_WALK_FORWARD_HYPOTHESES
        original_folds = supplied_folds
        supplied_folds = _bounded_input_snapshot(original_folds, "folds")
        if (
            type(self) is not WalkForwardProtocol
            or _WALK_FORWARD_PROTOCOL_FOLDS_SLOT.__get__(
                self, WalkForwardProtocol
            ) is not original_folds
        ):
            raise WalkForwardError(
                "protocol changed during folds snapshot"
            )
        _protocol_slot_values(self)
        if any(type(fold) is not WalkForwardFold for fold in supplied_folds):
            raise WalkForwardError("folds must contain only exact WalkForwardFold values")
        # Exact dataclass instances can still be mutated with object.__setattr__
        # after their own constructor has run. Reconstruct each nested fold
        # from its pinned fields before using IDs or timestamps.
        frozen_folds = tuple(
            WalkForwardFold(*_pinned_slot_values(
                fold, WalkForwardFold, _WALK_FORWARD_FOLD_FIELDS
            ))
            for fold in supplied_folds
        )
        _WALK_FORWARD_PROTOCOL_FOLDS_SLOT.__set__(self, frozen_folds)
        for name, value in (
            ("experiment_id", experiment_id), ("hypothesis", hypothesis),
            ("dataset_id", dataset_id), ("strategy_family", strategy_family),
        ):
            if type(value) is not str or not value.strip():
                raise WalkForwardError(f"{name} must be non-empty")
        if not frozen_folds:
            raise WalkForwardError("at least one fold is required")
        if len({f.fold_id for f in frozen_folds}) != len(frozen_folds):
            raise WalkForwardError("fold IDs must be unique")
        ordered = tuple(sorted(frozen_folds, key=lambda f: f.oos_start))
        if ordered != frozen_folds:
            raise WalkForwardError("folds must be ordered by OOS start")
        for previous, current in zip(ordered, ordered[1:]):
            if current.oos_start <= previous.oos_end:
                raise WalkForwardError("OOS folds overlap")
        if type(initial_cash) is not Decimal or not initial_cash.is_finite() or initial_cash <= 0:
            raise WalkForwardError("initial_cash must be a positive exact Decimal")
        for name, value in (("fee_rate", fee_rate), ("slippage_rate", slippage_rate)):
            if type(value) is not Decimal or not value.is_finite() or not Decimal(0) <= value < Decimal(1):
                raise WalkForwardError(f"{name} must be an exact Decimal in [0, 1)")
        for name, value in (
            ("min_training_observations", min_training_observations),
            ("min_oos_observations", min_oos_observations),
            ("hypotheses_tested", hypotheses_tested),
        ):
            if type(value) is not int or value < 1:
                raise WalkForwardError(f"{name} must be a positive integer")
            maximum = (
                max_hypotheses if name == "hypotheses_tested"
                else max_observations
            )
            if value > maximum:
                budget = "hypothesis-family" if name == "hypotheses_tested" else "observation"
                raise WalkForwardError(f"{name} exceeds the supported {budget} budget")
        if type(max_quote_age) is not timedelta or max_quote_age < timedelta(0):
            raise WalkForwardError("max_quote_age must be nonnegative")
        if type(require_executable) is not bool:
            raise WalkForwardError("require_executable must be boolean")
        if (type(insufficient_liquidity_policy) is not str
                or insufficient_liquidity_policy not in {"reject", "partial"}):
            raise WalkForwardError("insufficient_liquidity_policy must be reject or partial")
        if (
            type(self) is not WalkForwardProtocol
            or _WALK_FORWARD_PROTOCOL_FOLDS_SLOT.__get__(
                self, WalkForwardProtocol
            ) is not frozen_folds
        ):
            raise WalkForwardError("protocol changed during construction")


_WALK_FORWARD_PROTOCOL_FOLDS_SLOT = WalkForwardProtocol.__dict__["folds"]
_WALK_FORWARD_PROTOCOL_SLOT_DESCRIPTORS = tuple(
    (name, WalkForwardProtocol.__dict__[name])
    for name in _WALK_FORWARD_PROTOCOL_FIELDS
)


def _protocol_slot_values(protocol: WalkForwardProtocol) -> tuple:
    """Read protocol fields through module-pinned descriptors and fail closed on replacement."""
    # The caller's exact-type guard is deliberately performed before any
    # callback-capable operation. If the instance's runtime class is reassigned
    # afterwards, the pinned defining-class descriptors remain the only safe
    # way to read its original slots; do not dispatch through its new class.
    if any(
        WalkForwardProtocol.__dict__.get(name) is not descriptor
        for name, descriptor in _WALK_FORWARD_PROTOCOL_SLOT_DESCRIPTORS
    ):
        raise WalkForwardError("protocol slot descriptors changed")
    try:
        return tuple(
            descriptor.__get__(protocol, WalkForwardProtocol)
            for _, descriptor in _WALK_FORWARD_PROTOCOL_SLOT_DESCRIPTORS
        )
    except Exception:
        raise WalkForwardError(
            "protocol fields violate the frozen walk-forward contract"
        ) from None


def _validated_protocol(protocol: WalkForwardProtocol) -> WalkForwardProtocol:
    """Reconstruct the complete frozen protocol at each execution/persistence boundary.

    Frozen dataclasses are shallow and can be altered after construction (or
    reconstructed from untrusted serialized state). Revalidate both the outer
    protocol and every nested fold before using its dates or hashing its identity.
    """
    if type(protocol) is not WalkForwardProtocol:
        raise WalkForwardError("protocol must be a WalkForwardProtocol instance")
    try:
        protocol_values = _protocol_slot_values(protocol)
        protocol_fields = dict(zip(_WALK_FORWARD_PROTOCOL_FIELDS, protocol_values))
        raw_folds = _bounded_input_snapshot(protocol_fields["folds"], "protocol folds")
        if any(type(fold) is not WalkForwardFold for fold in raw_folds):
            raise WalkForwardError("protocol folds must contain only WalkForwardFold instances")
        folds = tuple(
            WalkForwardFold(*_pinned_slot_values(
                fold, WalkForwardFold, _WALK_FORWARD_FOLD_FIELDS
            ))
            for fold in raw_folds
        )
        protocol_fields["folds"] = folds
        return WalkForwardProtocol(**protocol_fields)
    except WalkForwardError:
        raise
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise WalkForwardError("protocol fields violate the frozen walk-forward contract") from exc


def _trusted_aware_datetime(value: object) -> bool:
    """Accept only exact datetimes backed by non-overridable standard timezones.

    A datetime subclass check alone is insufficient: an exact datetime can
    carry a caller-defined tzinfo whose utcoffset() executes arbitrary code.
    """
    return (
        type(value) is datetime
        and type(value.tzinfo) in (timezone, ZoneInfo)
        and value.utcoffset() is not None
    )


def _stamp(value: datetime) -> str:
    return value.isoformat()


def protocol_dict(protocol: WalkForwardProtocol) -> dict:
    values = dict(zip(
        _WALK_FORWARD_PROTOCOL_FIELDS, _protocol_slot_values(protocol)
    ))
    return {
        "schema_version": 2, "experiment_id": values["experiment_id"],
        "hypothesis": values["hypothesis"], "dataset_id": values["dataset_id"],
        "strategy_family": values["strategy_family"],
        "folds": [{
            "fold_id": f.fold_id, "training_cutoff": _stamp(f.training_cutoff),
            "oos_start": _stamp(f.oos_start), "oos_end": _stamp(f.oos_end),
            "embargo_seconds": str(Decimal(str(f.embargo.total_seconds()))),
        } for f in values["folds"]],
        "initial_cash": str(values["initial_cash"]), "fee_rate": str(values["fee_rate"]),
        "slippage_rate": str(values["slippage_rate"]),
        "min_training_observations": values["min_training_observations"],
        "min_oos_observations": values["min_oos_observations"],
        "max_quote_age_seconds": str(Decimal(str(values["max_quote_age"].total_seconds()))),
        "require_executable": values["require_executable"],
        "insufficient_liquidity_policy": values["insufficient_liquidity_policy"],
        "hypotheses_tested": values["hypotheses_tested"],
    }


@dataclass(frozen=True, slots=True)
class FoldEvaluation:
    fold_id: str
    training_observations: int
    oos_observations: int
    training_max_observed_at: datetime
    training_max_available_at: datetime
    oos_min_observed_at: datetime
    oos_max_observed_at: datetime
    oos_late_arrivals: int
    result_json: str

    def _validated_copy(
        self, _slot_values=_pinned_slot_values
    ) -> "FoldEvaluation":
        if type(self) is not FoldEvaluation:
            raise WalkForwardError("result folds must contain only FoldEvaluation values")
        # Pin slotted fields through the defining class immediately after the
        # exact-type guard; runtime-class reassignment cannot redirect reads.
        values = _slot_values(
            self, FoldEvaluation, _WALK_FORWARD_EVALUATION_FIELDS
        )
        (
            fold_id, training_observations, oos_observations,
            training_max_observed_at, training_max_available_at,
            oos_min_observed_at, oos_max_observed_at,
            oos_late_arrivals, result_json,
        ) = values
        if type(fold_id) is not str or not fold_id.strip():
            raise WalkForwardError("result fold_id must be non-empty")
        for name, value in (
            ("training_observations", training_observations),
            ("oos_observations", oos_observations),
            ("oos_late_arrivals", oos_late_arrivals),
        ):
            if type(value) is not int or not 0 <= value <= MAX_RESEARCH_OBSERVATIONS:
                raise WalkForwardError(
                    f"result {name} must be a nonnegative integer within the observation budget"
                )
        if oos_late_arrivals > oos_observations:
            raise WalkForwardError("result late-arrival count exceeds OOS observations")
        for stamp in (
            training_max_observed_at, training_max_available_at,
            oos_min_observed_at, oos_max_observed_at,
        ):
            if not _trusted_aware_datetime(stamp):
                raise WalkForwardError(
                    "result timestamps must be timezone-aware with a trusted timezone"
                )
        training_max_observed_at = _utc_instant(training_max_observed_at)
        training_max_available_at = _utc_instant(training_max_available_at)
        oos_min_observed_at = _utc_instant(oos_min_observed_at)
        oos_max_observed_at = _utc_instant(oos_max_observed_at)
        if training_max_available_at < training_max_observed_at:
            raise WalkForwardError("training availability precedes observations")
        if oos_max_observed_at < oos_min_observed_at:
            raise WalkForwardError("OOS summary timestamps are reversed")
        return FoldEvaluation(
            fold_id=fold_id,
            training_observations=training_observations,
            oos_observations=oos_observations,
            training_max_observed_at=training_max_observed_at,
            training_max_available_at=training_max_available_at,
            oos_min_observed_at=oos_min_observed_at,
            oos_max_observed_at=oos_max_observed_at,
            oos_late_arrivals=oos_late_arrivals,
            result_json=result_json,
        )

    def as_dict(self) -> dict:
        # Revalidate at serialization too: frozen instances can be altered with
        # object.__setattr__ after construction.
        evaluation = FoldEvaluation._validated_copy(self)
        return {
            "fold_id": evaluation.fold_id, "training_observations": evaluation.training_observations,
            "oos_observations": evaluation.oos_observations,
            "training_max_observed_at": _stamp(evaluation.training_max_observed_at),
            "training_max_available_at": _stamp(evaluation.training_max_available_at),
            "oos_min_observed_at": _stamp(evaluation.oos_min_observed_at),
            "oos_max_observed_at": _stamp(evaluation.oos_max_observed_at),
            "oos_late_arrivals": evaluation.oos_late_arrivals,
            "backtest": _strict_canonical_json_object(evaluation.result_json, "backtest result"),
        }


@dataclass(frozen=True, slots=True)
class WalkForwardResult:
    experiment_id: str
    protocol_sha256: str
    folds: tuple[FoldEvaluation, ...]
    hypotheses_tested: int
    compounded_oos_return: Decimal
    mean_fold_return: Decimal
    execution_classification: str
    promotion_eligible: bool = False

    def __post_init__(
        self, _slot_descriptor=_pinned_slot_descriptor,
        _slot_values=_pinned_slot_values,
    ) -> None:
        """Snapshot caller-owned fold sequences at the immutable result boundary."""
        if type(self) is not WalkForwardResult:
            raise WalkForwardError("result must be an exact WalkForwardResult instance")
        folds_slot = _slot_descriptor(WalkForwardResult, "folds")
        supplied_folds = folds_slot.__get__(self, WalkForwardResult)
        folds = _bounded_input_snapshot(supplied_folds, "result folds")
        # Iterating caller-owned fold input is an untrusted callback boundary.
        # It must not be able to replace the outer field or runtime class before
        # the constructor publishes its detached snapshot.
        if type(self) is not WalkForwardResult:
            raise WalkForwardError(
                "result runtime class changed during constructor validation"
            )
        if folds_slot.__get__(self, WalkForwardResult) is not supplied_folds:
            raise WalkForwardError(
                "result folds changed during constructor validation"
            )
        if any(type(fold) is not FoldEvaluation for fold in folds):
            raise WalkForwardError("result folds must contain only FoldEvaluation values")
        # Pin the defining FoldEvaluation slot descriptors immediately after
        # the exact-type guard. object.__getattribute__ still performs subclass
        # descriptor lookup, so a runtime-class reassignment could otherwise
        # execute a hostile property while this constructor snapshots the fold.
        fold_fields = (
            "fold_id", "training_observations", "oos_observations",
            "training_max_observed_at", "training_max_available_at",
            "oos_min_observed_at", "oos_max_observed_at",
            "oos_late_arrivals", "result_json",
        )
        frozen_folds = []
        for fold in folds:
            values = _slot_values(fold, FoldEvaluation, fold_fields)
            snapshot = object.__new__(FoldEvaluation)
            for name, value in zip(fold_fields, values):
                _slot_descriptor(FoldEvaluation, name).__set__(snapshot, value)
            frozen_folds.append(snapshot)
        folds_slot.__set__(self, tuple(frozen_folds))

    def _validated_copy(
        self, _slot_values=_pinned_slot_values
    ) -> "WalkForwardResult":
        """Revalidate a pinned immutable result snapshot before serialization."""
        if type(self) is not WalkForwardResult:
            raise WalkForwardError("result must be a WalkForwardResult instance")
        values = _slot_values(
            self, WalkForwardResult, _WALK_FORWARD_RESULT_FIELDS
        )
        (
            experiment_id, digest, folds, hypotheses_tested,
            compounded_oos_return, mean_fold_return,
            execution_classification, promotion_eligible,
        ) = values
        if type(experiment_id) is not str or not experiment_id.strip():
            raise WalkForwardError("result experiment_id must be a non-empty built-in string")
        if (
            type(digest) is not str or len(digest) != 64
            or any(character not in "0123456789abcdef" for character in digest)
        ):
            raise WalkForwardError("result protocol_sha256 must be a lowercase SHA-256 digest")
        if type(hypotheses_tested) is not int or hypotheses_tested < 1:
            raise WalkForwardError("result hypotheses_tested must be a positive built-in integer")
        if hypotheses_tested > MAX_WALK_FORWARD_HYPOTHESES:
            raise WalkForwardError(
                "result hypotheses_tested exceeds the supported hypothesis-family budget"
            )
        for name, value in (
            ("compounded_oos_return", compounded_oos_return),
            ("mean_fold_return", mean_fold_return),
        ):
            if not is_supported_decimal(value):
                raise WalkForwardError(
                    f"result {name} must be a finite exact Decimal within the precision/exponent budget"
                )
        if (
            type(execution_classification) is not str
            or not execution_classification.strip()
        ):
            raise WalkForwardError(
                "result execution_classification must be a non-empty built-in string"
            )
        if promotion_eligible is not False:
            raise WalkForwardError("walk-forward results cannot assert promotion eligibility")
        if (
            type(folds) is not tuple or not folds
            or len(folds) > MAX_RESEARCH_OBSERVATIONS
            or any(type(fold) is not FoldEvaluation for fold in folds)
        ):
            raise WalkForwardError("result folds must be a non-empty bounded tuple of FoldEvaluation values")
        return WalkForwardResult(
            experiment_id=experiment_id,
            protocol_sha256=digest,
            folds=folds,
            hypotheses_tested=hypotheses_tested,
            compounded_oos_return=compounded_oos_return,
            mean_fold_return=mean_fold_return,
            execution_classification=execution_classification,
            promotion_eligible=False,
        )

    def as_dict(self) -> dict:
        result = WalkForwardResult._validated_copy(self)
        return {
            "schema_version": 1, "experiment_id": result.experiment_id,
            "protocol_sha256": result.protocol_sha256,
            "hypotheses_tested": result.hypotheses_tested,
            "folds": [f.as_dict() for f in result.folds],
            "compounded_oos_return": str(result.compounded_oos_return),
            "mean_fold_return": str(result.mean_fold_return),
            "execution_classification": result.execution_classification,
            "promotion_eligible": False,
            "promotion_note": "Walk-forward mechanics do not establish empirical eligibility; independent review and genuine-data evidence are required.",
        }

    def to_json(self) -> str:
        return json.dumps(self.as_dict(), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# Every immutable record that crosses or is validated after strategy callbacks
# uses a descriptor registry captured before any caller-controlled code runs.
_WALK_FORWARD_RECORD_SLOT_DESCRIPTORS = MappingProxyType({
    WalkForwardFold: MappingProxyType({
        name: WalkForwardFold.__dict__[name] for name in _WALK_FORWARD_FOLD_FIELDS
    }),
    WalkForwardProtocol: MappingProxyType({
        name: WalkForwardProtocol.__dict__[name] for name in _WALK_FORWARD_PROTOCOL_FIELDS
    }),
    FoldEvaluation: MappingProxyType({
        name: FoldEvaluation.__dict__[name] for name in _WALK_FORWARD_EVALUATION_FIELDS
    }),
    WalkForwardResult: MappingProxyType({
        name: WalkForwardResult.__dict__[name] for name in _WALK_FORWARD_RESULT_FIELDS
    }),
})

# The descriptor helper is defined before the record classes so other methods
# can capture its function object. Bind its completed immutable registry only
# after all record descriptors exist.
_pinned_slot_descriptor.__defaults__ = (
    _WALK_FORWARD_RECORD_SLOT_DESCRIPTORS, _WALK_FORWARD_ERROR,
)


def run_walk_forward(
    *, protocol: WalkForwardProtocol,
    observations: Sequence[HistoricalObservation],
    strategy_factory: Callable[[tuple[HistoricalObservation, ...], WalkForwardFold], object],
    backtest_config: BacktestConfig | None = None,
    quotes: Sequence[ExecutionQuote] = (),
    resolutions: Sequence[Resolution] = (),
) -> WalkForwardResult:
    """Fit each strategy on training-only rows, then evaluate its unseen OOS fold."""
    # Pin helper identities, their default tuples, and the domain error before
    # untrusted strategy code can mutate module or function-level bindings.
    pinned_slot_values = _pinned_slot_values
    pinned_slot_descriptor = _pinned_slot_descriptor
    pinned_slot_values_defaults = pinned_slot_values.__defaults__
    pinned_slot_descriptor_defaults = pinned_slot_descriptor.__defaults__
    pinned_error = _WALK_FORWARD_ERROR
    protocol = _validated_protocol(protocol)
    (
        experiment_id, hypothesis, dataset_id, strategy_family, protocol_folds,
        initial_cash, fee_rate, slippage_rate, min_training_observations,
        min_oos_observations, max_quote_age, require_executable,
        insufficient_liquidity_policy, hypotheses_tested,
    ) = _protocol_slot_values(protocol)
    supplied_rows = _bounded_input_snapshot(observations, "observations")
    if not supplied_rows:
        raise WalkForwardError("dataset is empty")
    if any(type(row) is not HistoricalObservation for row in supplied_rows):
        raise WalkForwardError(
            "observations must contain HistoricalObservation instances"
        )
    # Frozen observation instances can be deliberately mutated after their
    # constructor ran. Validate availability timestamps before max() compares
    # them: cross-timezone datetime comparison may invoke tzinfo.utcoffset().
    if any(not _trusted_aware_datetime(row.available_at) for row in supplied_rows):
        raise WalkForwardError(
            "observation availability timestamps must use a trusted timezone"
        )
    try:
        rows = validate_observations(
            supplied_rows,
            dataset_as_of=max(_utc_instant(row.available_at) for row in supplied_rows),
        )
    except ResearchValidationError as exc:
        raise WalkForwardError(str(exc)) from exc
    # Reject caller-defined subclasses before truthiness or attribute access.
    # A frozen BacktestConfig is not a trust boundary: subclasses can override
    # __bool__ / __getattribute__ and execute arbitrary code while assumptions
    # are being compared. The backtest engine itself accepts only the exact
    # built-in configuration type, so enforce the same contract here.
    if backtest_config is not None and type(backtest_config) is not BacktestConfig:
        raise WalkForwardError(
            "backtest_config must be an exact BacktestConfig instance"
        )
    config = backtest_config if backtest_config is not None else BacktestConfig(
        initial_cash=initial_cash, fee_rate=fee_rate,
        slippage_rate=slippage_rate, max_quote_age=max_quote_age,
        require_executable=require_executable,
        insufficient_liquidity_policy=insufficient_liquidity_policy,
    )
    if (
        config.initial_cash, config.fee_rate, config.slippage_rate,
        config.max_quote_age, config.require_executable,
        config.insufficient_liquidity_policy,
    ) != (
        initial_cash, fee_rate, slippage_rate,
        max_quote_age, require_executable,
        insufficient_liquidity_policy,
    ):
        raise WalkForwardError("backtest config assumptions must match frozen protocol")
    # Strategy callbacks are untrusted extension code and may retain references
    # to the caller's mutable inputs. Snapshot every execution input before the
    # first callback so later folds cannot observe callback-side mutations.
    config = BacktestConfig(
        initial_cash=initial_cash, fee_rate=fee_rate,
        slippage_rate=slippage_rate, max_quote_age=max_quote_age,
        require_executable=require_executable,
        insufficient_liquidity_policy=insufficient_liquidity_policy,
    )
    try:
        supplied_quotes = _bounded_input_snapshot(quotes, "execution quotes")
        supplied_resolutions = _bounded_input_snapshot(resolutions, "resolutions")
        if any(type(item) is not ExecutionQuote for item in supplied_quotes):
            raise WalkForwardError("execution quotes must contain only exact ExecutionQuote instances")
        if any(type(item) is not Resolution for item in supplied_resolutions):
            raise WalkForwardError("resolutions must contain only exact Resolution instances")
        quote_rows = tuple(ExecutionQuote(
            market_id=item.market_id, token_id=item.token_id,
            observed_at=item.observed_at, available_at=item.available_at,
            bid=item.bid, ask=item.ask, bid_size=item.bid_size,
            ask_size=item.ask_size, source=item.source, source_hash=item.source_hash,
        ) for item in supplied_quotes)
        resolution_rows = tuple(Resolution(
            market_id=item.market_id, token_id=item.token_id,
            resolved_at=item.resolved_at, available_at=item.available_at,
            payout_per_token=item.payout_per_token, resolution_id=item.resolution_id,
            source=item.source, source_hash=item.source_hash,
        ) for item in supplied_resolutions)
    except WalkForwardError:
        raise
    except (AttributeError, TypeError, ValueError, OverflowError) as exc:
        raise WalkForwardError("execution inputs violate their validated contracts") from exc

    token_identity: dict[str, str] = {}
    for row in rows:
        previous_market = token_identity.setdefault(row.token_id, row.market_id)
        if previous_market != row.market_id:
            raise WalkForwardError("token_id is reused across different markets")
    resolution_by_token: dict[str, Resolution] = {}
    for item in resolution_rows:
        if item.token_id in resolution_by_token:
            raise WalkForwardError("duplicate resolution token in walk-forward inputs")
        if token_identity.get(item.token_id) != item.market_id:
            raise WalkForwardError("resolution has an unknown or conflicting token identity")
        resolution_by_token[item.token_id] = item

    # A current resolved flag is safe only when a matching, validated
    # resolution record supplies the event and information timestamps.
    if any(row.resolved and row.token_id not in resolution_by_token for row in rows):
        raise WalkForwardError(
            "resolved observations lack point-in-time resolution availability; "
            "refusing survivorship-biased sample exclusion"
        )
    # HistoricalObservation.resolved is a present-day status flag, not a
    # point-in-time feature. The validated Resolution records above are the
    # sole source of resolution chronology and availability. Strip the
    # snapshot flag before any strategy callback or backtest can observe it;
    # otherwise a pre-resolution row can disclose a future outcome even when
    # its matching resolution is not public until after the fold decision.
    if any(row.resolved for row in rows):
        rows = tuple(HistoricalObservation(
            market_id=row.market_id,
            token_id=row.token_id,
            observed_at=row.observed_at,
            available_at=row.available_at,
            price=row.price,
            source=row.source,
            source_hash=row.source_hash,
            resolved=False,
        ) for row in rows)

    def is_pre_resolution(token_id: str, observed_at) -> bool:
        resolution = resolution_by_token.get(token_id)
        return resolution is None or observed_at < resolution.resolved_at

    evaluations = []
    returns = []
    classifications = set()
    for fold in protocol_folds:
        training = tuple(
            r for r in rows
            if r.observed_at <= fold.training_cutoff
            and r.available_at <= fold.training_cutoff
            and is_pre_resolution(r.token_id, r.observed_at)
        )
        embargo_end = fold.training_cutoff + fold.embargo
        oos = tuple(
            r for r in rows
            if fold.oos_start <= r.observed_at <= fold.oos_end
            and r.observed_at >= embargo_end
            and r.available_at <= fold.oos_end
            and is_pre_resolution(r.token_id, r.observed_at)
        )
        if len(training) < min_training_observations:
            raise WalkForwardError(f"fold {fold.fold_id}: insufficient training observations after excluding post-resolution rows")
        if len(oos) < min_oos_observations:
            raise WalkForwardError(f"fold {fold.fold_id}: insufficient OOS observations after excluding post-resolution rows")
        if max(r.observed_at for r in training) >= min(r.observed_at for r in oos):
            raise WalkForwardError(f"fold {fold.fold_id}: train/OOS overlap")
        if max(r.available_at for r in training) > fold.training_cutoff:
            raise WalkForwardError(f"fold {fold.fold_id}: training availability leakage")
        # Strategy code is an untrusted extension boundary. Frozen observation
        # dataclasses can still be altered with object.__setattr__; never expose
        # the validated rows reused by later folds to the fitting callback.
        callback_training = tuple(
            HistoricalObservation(
                market_id=row.market_id,
                token_id=row.token_id,
                observed_at=row.observed_at,
                available_at=row.available_at,
                price=row.price,
                source=row.source,
                source_hash=row.source_hash,
                resolved=row.resolved,
            )
            for row in training
        )
        # Give user strategy code a detached fold value for the same reason.
        callback_fold = WalkForwardFold(
            fold_id=fold.fold_id,
            training_cutoff=fold.training_cutoff,
            oos_start=fold.oos_start,
            oos_end=fold.oos_end,
            embargo=fold.embargo,
        )
        # No OOS rows, quotes or resolutions are passed to the fitting callback.
        strategy = strategy_factory(callback_training, callback_fold)
        if WalkForwardError is not pinned_error or _WALK_FORWARD_ERROR is not pinned_error:
            raise pinned_error("walk-forward error class changed")
        if (
            _pinned_slot_values is not pinned_slot_values
            or _pinned_slot_descriptor is not pinned_slot_descriptor
            or pinned_slot_values.__defaults__ is not pinned_slot_values_defaults
            or pinned_slot_descriptor.__defaults__ is not pinned_slot_descriptor_defaults
        ):
            raise pinned_error("walk-forward slot helper bindings changed")
        if strategy is None or not callable(getattr(strategy, "decide", None)):
            raise WalkForwardError(f"fold {fold.fold_id}: strategy factory returned no strategy")
        token_ids = {r.token_id for r in oos}
        fold_quotes = tuple(
            q for q in quote_rows
            if q.token_id in token_ids
            and fold.oos_start <= q.observed_at <= fold.oos_end
            and q.available_at <= fold.oos_end
            and is_pre_resolution(q.token_id, q.observed_at)
        )
        # Pass actual resolution times through the OOS horizon for internal
        # execution locking, even when the resolution record/payout arrives
        # later. run_backtest separately gates status and settlement by
        # available_at, so the strategy cannot observe the delayed resolution.
        fold_resolutions = tuple(
            item for item in resolution_rows
            if item.token_id in token_ids and item.resolved_at <= fold.oos_end
        )
        manifest = ExperimentManifest(
            experiment_id=f"{experiment_id}:{fold.fold_id}",
            hypothesis=hypothesis, strategy_version=strategy_family,
            dataset_id=dataset_id, decision_cutoff=fold.training_cutoff,
            oos_start=fold.oos_start, oos_end=fold.oos_end, embargo=fold.embargo,
            fee_rate=fee_rate, slippage_rate=slippage_rate,
        )
        result = run_backtest(
            manifest=manifest, observations=oos, strategy=strategy, config=config,
            quotes=fold_quotes, resolutions=fold_resolutions,
        )
        if WalkForwardError is not pinned_error or _WALK_FORWARD_ERROR is not pinned_error:
            raise pinned_error("walk-forward error class changed")
        if (
            _pinned_slot_values is not pinned_slot_values
            or _pinned_slot_descriptor is not pinned_slot_descriptor
            or pinned_slot_values.__defaults__ is not pinned_slot_values_defaults
            or pinned_slot_descriptor.__defaults__ is not pinned_slot_descriptor_defaults
        ):
            raise pinned_error("walk-forward slot helper bindings changed")
        evaluations.append(FoldEvaluation(
            fold_id=fold.fold_id, training_observations=len(training), oos_observations=len(oos),
            training_max_observed_at=max(r.observed_at for r in training),
            training_max_available_at=max(r.available_at for r in training),
            oos_min_observed_at=min(r.observed_at for r in oos),
            oos_max_observed_at=max(r.observed_at for r in oos),
            oos_late_arrivals=sum(r.available_at > r.observed_at for r in oos),
            result_json=result.to_json(),
        ))
        returns.append(result.net_return)
        classifications.add(result.execution_classification)
    compounded_return, mean_return = _aggregate_fold_returns(returns)
    canonical_protocol = json.dumps(protocol_dict(protocol), sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical_protocol.encode("utf-8")).hexdigest()
    classification = next(iter(classifications)) if len(classifications) == 1 else "mixed_execution_evidence"
    return WalkForwardResult(
        experiment_id=experiment_id, protocol_sha256=digest,
        folds=tuple(evaluations), hypotheses_tested=hypotheses_tested,
        compounded_oos_return=compounded_return, mean_fold_return=mean_return,
        execution_classification=classification, promotion_eligible=False,
    )


def _validate_result_for_protocol(
    protocol: WalkForwardProtocol, result: WalkForwardResult,
    _slot_values=_pinned_slot_values,
    _slot_descriptor=_pinned_slot_descriptor,
) -> WalkForwardResult:
    """Reject incomplete or internally inconsistent results before persistence.

    Pin the outer result and nested fold slots before validation. A caller can
    reassign either frozen record's runtime class concurrently; validation and
    persistence must operate only on detached exact-class snapshots.
    """
    if type(result) is not WalkForwardResult:
        raise WalkForwardError("result must be a WalkForwardResult instance")
    result_fields = (
        "experiment_id", "protocol_sha256", "folds", "hypotheses_tested",
        "compounded_oos_return", "mean_fold_return",
        "execution_classification", "promotion_eligible",
    )
    (
        experiment_id, protocol_sha256, folds, hypotheses_tested,
        compounded_oos_return, mean_fold_return,
        execution_classification, promotion_eligible,
    ) = _slot_values(result, WalkForwardResult, result_fields)
    if (
        type(experiment_id) is not str
        or type(protocol_sha256) is not str
        or type(hypotheses_tested) is not int
        or type(execution_classification) is not str
        or type(folds) is not tuple
        or any(type(fold) is not FoldEvaluation for fold in folds)
    ):
        raise WalkForwardError("result fields must use validated built-in types")
    if hypotheses_tested != protocol.hypotheses_tested:
        raise WalkForwardError("result hypothesis count does not match the frozen protocol")
    if promotion_eligible is not False:
        raise WalkForwardError("walk-forward results cannot assert promotion eligibility")

    fold_fields = (
        "fold_id", "training_observations", "oos_observations",
        "training_max_observed_at", "training_max_available_at",
        "oos_min_observed_at", "oos_max_observed_at",
        "oos_late_arrivals", "result_json",
    )
    fold_values = tuple(
        _slot_values(fold, FoldEvaluation, fold_fields)
        for fold in folds
    )
    if any(type(values[0]) is not str for values in fold_values):
        raise WalkForwardError("result fold IDs must be built-in strings")
    expected_ids = tuple(fold.fold_id for fold in protocol.folds)
    actual_ids = tuple(values[0] for values in fold_values)
    if actual_ids != expected_ids:
        raise WalkForwardError("result must contain every protocol fold exactly once and in order")

    # Detach each fold after preserving the established structural diagnostics.
    # All fields below are validated from the pinned local tuples, never by
    # dispatching through the caller-owned fold objects again.
    frozen_folds = []
    for values in fold_values:
        frozen = object.__new__(FoldEvaluation)
        for name, value in zip(fold_fields, values):
            _slot_descriptor(FoldEvaluation, name).__set__(frozen, value)
        frozen_folds.append(frozen)

    snapshot = object.__new__(WalkForwardResult)
    snapshot_values = (
        experiment_id, protocol_sha256, tuple(frozen_folds), hypotheses_tested,
        compounded_oos_return, mean_fold_return,
        execution_classification, promotion_eligible,
    )
    for name, value in zip(result_fields, snapshot_values):
        _slot_descriptor(WalkForwardResult, name).__set__(snapshot, value)
    # Reuse the canonical result validator on the detached instance. This
    # preserves the established scalar/bounds diagnostics while ensuring no
    # validation or persistence path returns to caller-owned state.
    result = WalkForwardResult._validated_copy(snapshot)

    returns: list[Decimal] = []
    classifications: set[str] = set()
    for spec, evaluation in zip(protocol.folds, result.folds):
        for name in ("training_observations", "oos_observations", "oos_late_arrivals"):
            value = getattr(evaluation, name)
            if type(value) is not int or value < 0:
                raise WalkForwardError(f"fold {spec.fold_id}: {name} must be a nonnegative integer")
        if (evaluation.training_observations < protocol.min_training_observations
                or evaluation.oos_observations < protocol.min_oos_observations):
            raise WalkForwardError(f"fold {spec.fold_id}: result is below frozen observation minima")
        if evaluation.oos_late_arrivals > evaluation.oos_observations:
            raise WalkForwardError(f"fold {spec.fold_id}: late-arrival count exceeds OOS observations")
        stamps = (
            evaluation.training_max_observed_at, evaluation.training_max_available_at,
            evaluation.oos_min_observed_at, evaluation.oos_max_observed_at,
        )
        for stamp in stamps:
            if not _trusted_aware_datetime(stamp):
                raise WalkForwardError(
                    f"fold {spec.fold_id}: result timestamps must be timezone-aware with a trusted timezone"
                )
        if evaluation.training_max_available_at < evaluation.training_max_observed_at:
            raise WalkForwardError(f"fold {spec.fold_id}: training availability precedes observations")
        if (evaluation.training_max_observed_at > spec.training_cutoff
                or evaluation.training_max_available_at > spec.training_cutoff):
            raise WalkForwardError(f"fold {spec.fold_id}: training summary crosses its cutoff")
        if (evaluation.training_max_observed_at >= evaluation.oos_min_observed_at
                or evaluation.oos_min_observed_at < spec.oos_start
                or evaluation.oos_min_observed_at < spec.training_cutoff + spec.embargo
                or evaluation.oos_max_observed_at < evaluation.oos_min_observed_at
                or evaluation.oos_max_observed_at > spec.oos_end):
            raise WalkForwardError(f"fold {spec.fold_id}: OOS summary violates frozen fold boundaries")
        try:
            backtest = _strict_canonical_json_object(
                evaluation.result_json, "backtest result"
            )
        except WalkForwardError as exc:
            raise WalkForwardError(f"fold {spec.fold_id}: {exc}") from exc
        if (backtest.get("experiment_id") != f"{protocol.experiment_id}:{spec.fold_id}"
                or backtest.get("dataset_id") != protocol.dataset_id
                or backtest.get("strategy_version") != protocol.strategy_family):
            raise WalkForwardError(f"fold {spec.fold_id}: backtest identity does not match the protocol")
        expected_assumptions = {
            "initial_cash": str(protocol.initial_cash),
            "fee_rate": str(protocol.fee_rate),
            "slippage_rate": str(protocol.slippage_rate),
            "max_quote_age_seconds": str(
                Decimal(str(protocol.max_quote_age.total_seconds()))
            ),
            "insufficient_liquidity_policy": protocol.insufficient_liquidity_policy,
            "require_executable": str(protocol.require_executable).lower(),
        }
        assumptions = backtest.get("assumptions")
        if (
            type(assumptions) is not dict
            or any(
                type(assumptions.get(name)) is not str
                or assumptions.get(name) != expected
                for name, expected in expected_assumptions.items()
            )
        ):
            raise WalkForwardError(
                f"fold {spec.fold_id}: backtest assumptions do not match frozen protocol"
            )
        if backtest.get("accounting_reconciled") is not True:
            raise WalkForwardError(f"fold {spec.fold_id}: backtest accounting is not reconciled")
        raw_return = backtest.get("net_return")
        if not isinstance(raw_return, str):
            raise WalkForwardError(f"fold {spec.fold_id}: backtest net_return must be a Decimal string")
        try:
            fold_return = Decimal(raw_return)
        except (ArithmeticError, ValueError) as exc:
            raise WalkForwardError(f"fold {spec.fold_id}: backtest net_return is invalid") from exc
        if not fold_return.is_finite() or fold_return < Decimal(-1):
            raise WalkForwardError(f"fold {spec.fold_id}: backtest net_return is outside valid bounds")
        classification = backtest.get("execution_classification")
        if not isinstance(classification, str) or not classification.strip():
            raise WalkForwardError(f"fold {spec.fold_id}: execution classification is missing")
        returns.append(fold_return)
        classifications.add(classification)
    expected_compounded, expected_mean = _aggregate_fold_returns(returns)
    for name, actual, expected in (
        ("compounded_oos_return", result.compounded_oos_return, expected_compounded),
        ("mean_fold_return", result.mean_fold_return, expected_mean),
    ):
        if type(actual) is not Decimal or not actual.is_finite() or actual != expected:
            raise WalkForwardError(f"result {name} does not reconcile to its fold backtests")
    expected_classification = (
        next(iter(classifications)) if len(classifications) == 1
        else "mixed_execution_evidence"
    )
    if result.execution_classification != expected_classification:
        raise WalkForwardError("result execution classification does not reconcile to its folds")
    return result

class ImmutableExperimentStore:
    """SQLite registry: identical retries are no-ops; conflicting retries fail."""
    def __init__(self, path: str | Path):
        self.path = str(path)
        with self._connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS experiments (
                experiment_id TEXT PRIMARY KEY, protocol_sha256 TEXT NOT NULL,
                protocol_json TEXT NOT NULL, result_json TEXT NOT NULL)""")

    @contextmanager
    def _connect(self):
        """Yield a transaction-scoped connection and always close it."""
        db = sqlite3.connect(self.path, timeout=30)
        try:
            db.execute("PRAGMA foreign_keys=ON")
            with db:
                yield db
        finally:
            db.close()

    def save(self, protocol: WalkForwardProtocol, result: WalkForwardResult) -> bool:
        protocol = _validated_protocol(protocol)
        result = _validate_result_for_protocol(protocol, result)
        if result.experiment_id != protocol.experiment_id:
            raise WalkForwardError("result/protocol experiment identity mismatch")
        pjson = json.dumps(protocol_dict(protocol), sort_keys=True, separators=(",", ":"))
        rjson = result.to_json()
        digest = hashlib.sha256(pjson.encode("utf-8")).hexdigest()
        if digest != result.protocol_sha256:
            raise WalkForwardError("result does not match the frozen protocol")
        # Saving is a trust boundary just like loading. The outer walk-forward
        # summary reconciles fold returns and identities, but it does not prove
        # the nested fill, inventory, settlement and equity-ledger invariants.
        # Reconstruct each nested result through the same strict decoder used
        # on load before allowing any bytes into the immutable experiment store.
        for evaluation in result.folds:
            try:
                nested_payload = _strict_canonical_json_object(
                    evaluation.result_json, "nested backtest result"
                )
                self._decode_backtest(nested_payload)
            except WalkForwardError as exc:
                raise WalkForwardError(
                    f"fold {evaluation.fold_id}: nested backtest violates its validated contract: {exc}"
                ) from exc
            except (TypeError, ValueError) as exc:
                raise WalkForwardError(
                    f"fold {evaluation.fold_id}: nested backtest is not valid JSON"
                ) from exc
        with self._connect() as db:
            # Serialize the read/compare/write sequence. Without an immediate
            # writer reservation, concurrent identical retries can both observe
            # an absent row and race at INSERT, turning an idempotent retry into
            # a uniqueness/lock error.
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute(
                "SELECT protocol_sha256, protocol_json, result_json FROM experiments WHERE experiment_id=?",
                (protocol.experiment_id,),
            ).fetchone()
            if existing:
                if existing == (digest, pjson, rjson):
                    return False
                raise WalkForwardError("immutable experiment conflict: existing result differs")
            db.execute("INSERT INTO experiments VALUES (?, ?, ?, ?)",
                       (protocol.experiment_id, digest, pjson, rjson))
        return True

    @staticmethod
    def _canonical_json(value: object, *, ensure_ascii: bool = True) -> str:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=ensure_ascii)

    @staticmethod
    def _parse_timestamp(value: object, field: str) -> datetime:
        if not isinstance(value, str):
            raise WalkForwardError(f"stored {field} must be an ISO timestamp")
        try:
            parsed = datetime.fromisoformat(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise WalkForwardError(f"stored {field} is invalid") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise WalkForwardError(f"stored {field} must be timezone-aware")
        return parsed

    @staticmethod
    def _parse_duration(value: object, field: str) -> timedelta:
        if not isinstance(value, str):
            raise WalkForwardError(f"stored {field} must be a decimal string")
        try:
            seconds = Decimal(value)
        except (ArithmeticError, ValueError) as exc:
            raise WalkForwardError(f"stored {field} is invalid") from exc
        if not seconds.is_finite() or seconds < 0:
            raise WalkForwardError(f"stored {field} must be finite and nonnegative")
        micros = seconds * Decimal(1_000_000)
        if micros != micros.to_integral_value():
            raise WalkForwardError(f"stored {field} exceeds timedelta precision")
        return timedelta(microseconds=int(micros))

    @classmethod
    def _decode_protocol(cls, payload: object) -> WalkForwardProtocol:
        expected = {
            "schema_version", "experiment_id", "hypothesis", "dataset_id",
            "strategy_family", "folds", "initial_cash", "fee_rate",
            "slippage_rate", "min_training_observations", "min_oos_observations",
            "max_quote_age_seconds", "require_executable",
            "insufficient_liquidity_policy", "hypotheses_tested",
        }
        if not isinstance(payload, dict) or set(payload) != expected or payload.get("schema_version") != 2:
            raise WalkForwardError("stored protocol schema is malformed")
        raw_folds = payload["folds"]
        if not isinstance(raw_folds, list):
            raise WalkForwardError("stored protocol folds must be a list")
        folds = []
        for raw in raw_folds:
            fields = {"fold_id", "training_cutoff", "oos_start", "oos_end", "embargo_seconds"}
            if not isinstance(raw, dict) or set(raw) != fields:
                raise WalkForwardError("stored protocol fold schema is malformed")
            folds.append(WalkForwardFold(
                fold_id=raw["fold_id"],
                training_cutoff=cls._parse_timestamp(raw["training_cutoff"], "training_cutoff"),
                oos_start=cls._parse_timestamp(raw["oos_start"], "oos_start"),
                oos_end=cls._parse_timestamp(raw["oos_end"], "oos_end"),
                embargo=cls._parse_duration(raw["embargo_seconds"], "embargo_seconds"),
            ))
        try:
            protocol = _validated_protocol(WalkForwardProtocol(
                experiment_id=payload["experiment_id"], hypothesis=payload["hypothesis"],
                dataset_id=payload["dataset_id"], strategy_family=payload["strategy_family"],
                folds=tuple(folds), initial_cash=Decimal(payload["initial_cash"]),
                fee_rate=Decimal(payload["fee_rate"]), slippage_rate=Decimal(payload["slippage_rate"]),
                min_training_observations=payload["min_training_observations"],
                min_oos_observations=payload["min_oos_observations"],
                max_quote_age=cls._parse_duration(payload["max_quote_age_seconds"], "max_quote_age_seconds"),
                require_executable=payload["require_executable"],
                insufficient_liquidity_policy=payload["insufficient_liquidity_policy"],
                hypotheses_tested=payload["hypotheses_tested"],
            ))
        except WalkForwardError:
            raise
        except (ArithmeticError, TypeError, ValueError, OverflowError) as exc:
            raise WalkForwardError("stored protocol violates its frozen contract") from exc
        if protocol_dict(protocol) != payload:
            raise WalkForwardError("stored protocol is not in canonical schema form")
        return protocol

    @classmethod
    def _decode_backtest(cls, payload: object) -> BacktestResult:
        """Reconstruct and fully revalidate a persisted nested backtest result."""
        legacy_expected = {
            "schema_version", "experiment_id", "strategy_version", "dataset_id",
            "initial_cash", "ending_cash", "ending_equity", "net_return",
            "realized_pnl", "unrealized_pnl", "accounting_reconciled",
            "max_drawdown", "turnover", "total_fees", "total_slippage_cost",
            "maximum_exposure", "average_exposure", "fills", "equity_curve",
            "unresolved_inventory", "settled_inventory", "unfilled_orders",
            "execution_classification", "provenance", "assumptions",
        }
        settlement_fields = {"settlement_cash", "settlement_realized_pnl"}
        transitional_fields = legacy_expected | settlement_fields
        current_fields = transitional_fields | {"settlements"}
        schema_version = payload.get("schema_version") if isinstance(payload, dict) else None
        payload_fields = set(payload) if isinstance(payload, dict) else set()
        if (
            not isinstance(payload, dict)
            or type(schema_version) is not int
            or schema_version not in {1, 2, 3, 4}
            or (schema_version == 1 and not any(
                payload_fields == allowed
                for allowed in (legacy_expected, transitional_fields, current_fields)
            ))
            or (schema_version == 2 and not any(
                payload_fields == allowed
                for allowed in (transitional_fields, current_fields)
            ))
            or (schema_version in {3, 4} and payload_fields != current_fields)
        ):
            raise WalkForwardError("stored nested backtest schema is malformed")

        def decimal_field(value: object, field: str) -> Decimal:
            if not isinstance(value, str):
                raise WalkForwardError(f"stored backtest {field} must be a Decimal string")
            try:
                parsed = Decimal(value)
            except (ArithmeticError, ValueError) as exc:
                raise WalkForwardError(f"stored backtest {field} is invalid") from exc
            if not parsed.is_finite():
                raise WalkForwardError(f"stored backtest {field} must be finite")
            return parsed

        def decimal_mapping(value: object, field: str) -> dict[str, Decimal]:
            if not isinstance(value, dict) or any(type(key) is not str for key in value):
                raise WalkForwardError(f"stored backtest {field} must be a string-keyed object")
            return {key: decimal_field(item, f"{field}.{key}") for key, item in value.items()}

        def string_mappings(value: object, field: str) -> tuple[dict[str, str], ...]:
            if not isinstance(value, list):
                raise WalkForwardError(f"stored backtest {field} must be a list")
            if any(not isinstance(item, dict)
                   or any(type(key) is not str or type(entry) is not str
                          for key, entry in item.items())
                   for item in value):
                raise WalkForwardError(f"stored backtest {field} entries must be string mappings")
            return tuple(dict(item) for item in value)

        raw_fills = payload["fills"]
        if not isinstance(raw_fills, list):
            raise WalkForwardError("stored backtest fills must be a list")
        fills = []
        fill_fields = {
            "timestamp", "market_id", "token_id", "side", "quantity", "price",
            "fee", "slippage_cost", "notional", "realized_pnl", "execution_basis",
        }
        quote_fields = {
            "market_id", "token_id", "observed_at", "available_at", "bid", "ask",
            "bid_size", "ask_size", "source", "source_hash",
        }
        for raw in raw_fills:
            expected_fill_fields = (
                fill_fields | {"execution_quote"} if schema_version >= 4 else fill_fields
            )
            if not isinstance(raw, dict) or set(raw) != expected_fill_fields:
                raise WalkForwardError("stored backtest fill schema is malformed")
            raw_quote = raw.get("execution_quote") if schema_version >= 4 else None
            if raw_quote is None:
                execution_quote = None
            else:
                if not isinstance(raw_quote, dict) or set(raw_quote) != quote_fields:
                    raise WalkForwardError("stored executable quote schema is malformed")
                try:
                    execution_quote = ExecutionQuote(
                        market_id=raw_quote["market_id"],
                        token_id=raw_quote["token_id"],
                        observed_at=cls._parse_timestamp(
                            raw_quote["observed_at"], "quote observed_at"
                        ),
                        available_at=cls._parse_timestamp(
                            raw_quote["available_at"], "quote available_at"
                        ),
                        bid=decimal_field(raw_quote["bid"], "quote bid"),
                        ask=decimal_field(raw_quote["ask"], "quote ask"),
                        bid_size=decimal_field(raw_quote["bid_size"], "quote bid_size"),
                        ask_size=decimal_field(raw_quote["ask_size"], "quote ask_size"),
                        source=raw_quote["source"],
                        source_hash=raw_quote["source_hash"],
                    )
                except BacktestError as exc:
                    raise WalkForwardError(
                        f"stored executable quote evidence is invalid: {exc}"
                    ) from exc
            try:
                fills.append(BacktestFill(
                    timestamp=cls._parse_timestamp(raw["timestamp"], "fill timestamp"),
                    market_id=raw["market_id"], token_id=raw["token_id"],
                    side=raw["side"],
                    quantity=decimal_field(raw["quantity"], "fill quantity"),
                    price=decimal_field(raw["price"], "fill price"),
                    fee=decimal_field(raw["fee"], "fill fee"),
                    slippage_cost=decimal_field(raw["slippage_cost"], "fill slippage_cost"),
                    notional=decimal_field(raw["notional"], "fill notional"),
                    realized_pnl=decimal_field(raw["realized_pnl"], "fill realized_pnl"),
                    execution_basis=raw["execution_basis"],
                    execution_quote=execution_quote,
                ))
            except BacktestError as exc:
                raise WalkForwardError(f"stored backtest fill evidence is invalid: {exc}") from exc

        initial_cash = decimal_field(payload["initial_cash"], "initial_cash")
        ending_cash = decimal_field(payload["ending_cash"], "ending_cash")
        realized_pnl = decimal_field(payload["realized_pnl"], "realized_pnl")
        total_fees = decimal_field(payload["total_fees"], "total_fees")
        settled_inventory = decimal_mapping(payload["settled_inventory"], "settled_inventory")
        has_settlement_fields = settlement_fields.issubset(payload_fields)
        has_settlement_records = "settlements" in payload_fields
        if not has_settlement_fields:
            settlement_cash = Decimal("0")
            settlement_realized_pnl = Decimal("0")
        else:
            settlement_cash = decimal_field(payload["settlement_cash"], "settlement_cash")
            settlement_realized_pnl = decimal_field(
                payload["settlement_realized_pnl"], "settlement_realized_pnl"
            )

        if has_settlement_records:
            raw_settlements = payload["settlements"]
            if not isinstance(raw_settlements, list):
                raise WalkForwardError("stored backtest settlements must be a list")
            settlement_record_fields = {
                "market_id", "token_id", "resolved_at", "available_at", "settled_at",
                "payout_per_token", "quantity", "cost_basis", "resolution_id",
                "source", "source_hash",
            }
            settlements = []
            for raw in raw_settlements:
                if not isinstance(raw, dict) or set(raw) != settlement_record_fields:
                    raise WalkForwardError("stored backtest settlement schema is malformed")
                try:
                    settlements.append(BacktestSettlement(
                        market_id=raw["market_id"],
                        token_id=raw["token_id"],
                        resolved_at=cls._parse_timestamp(raw["resolved_at"], "settlement resolved_at"),
                        available_at=cls._parse_timestamp(raw["available_at"], "settlement available_at"),
                        settled_at=cls._parse_timestamp(raw["settled_at"], "settlement settled_at"),
                        payout_per_token=decimal_field(raw["payout_per_token"], "settlement payout_per_token"),
                        quantity=decimal_field(raw["quantity"], "settlement quantity"),
                        cost_basis=decimal_field(raw["cost_basis"], "settlement cost_basis"),
                        resolution_id=raw["resolution_id"],
                        source=raw["source"],
                        source_hash=raw["source_hash"],
                    ))
                except BacktestError as exc:
                    raise WalkForwardError(f"stored settlement evidence is invalid: {exc}") from exc
        else:
            settlements = []
            # Older result schemas retained only aggregate settlement totals.
            # Such totals cannot be independently verified against a resolution
            # or FIFO cost basis, so preserve only genuinely unsettled history.
            if (
                any(quantity > Decimal("0") for quantity in settled_inventory.values())
                or settlement_cash != Decimal("0")
                or settlement_realized_pnl != Decimal("0")
            ):
                raise WalkForwardError(
                    "legacy nested backtest with settlement activity lacks settlement ledger evidence"
                )

        raw_curve = payload["equity_curve"]
        if not isinstance(raw_curve, list):
            raise WalkForwardError("stored backtest equity_curve must be a list")
        curve = []
        for point in raw_curve:
            if not isinstance(point, dict) or set(point) != {"timestamp", "equity"}:
                raise WalkForwardError("stored backtest equity-curve point schema is malformed")
            curve.append((
                cls._parse_timestamp(point["timestamp"], "equity-curve timestamp"),
                decimal_field(point["equity"], "equity-curve equity"),
            ))

        try:
            result = BacktestResult(
                experiment_id=payload["experiment_id"],
                strategy_version=payload["strategy_version"],
                dataset_id=payload["dataset_id"],
                initial_cash=initial_cash,
                ending_cash=ending_cash,
                ending_equity=decimal_field(payload["ending_equity"], "ending_equity"),
                net_return=decimal_field(payload["net_return"], "net_return"),
                realized_pnl=realized_pnl,
                unrealized_pnl=decimal_field(payload["unrealized_pnl"], "unrealized_pnl"),
                settlement_cash=settlement_cash,
                settlement_realized_pnl=settlement_realized_pnl,
                accounting_reconciled=payload["accounting_reconciled"],
                max_drawdown=decimal_field(payload["max_drawdown"], "max_drawdown"),
                turnover=decimal_field(payload["turnover"], "turnover"),
                total_fees=decimal_field(payload["total_fees"], "total_fees"),
                total_slippage_cost=decimal_field(payload["total_slippage_cost"], "total_slippage_cost"),
                maximum_exposure=decimal_field(payload["maximum_exposure"], "maximum_exposure"),
                average_exposure=decimal_field(payload["average_exposure"], "average_exposure"),
                fills=tuple(fills), equity_curve=tuple(curve),
                unresolved_inventory=decimal_mapping(payload["unresolved_inventory"], "unresolved_inventory"),
                settled_inventory=settled_inventory,
                settlements=tuple(settlements),
                unfilled_orders=string_mappings(payload["unfilled_orders"], "unfilled_orders"),
                execution_classification=payload["execution_classification"],
                provenance=string_mappings(payload["provenance"], "provenance"),
                assumptions=payload["assumptions"],
            )
        except BacktestError as exc:
            raise WalkForwardError(f"stored nested backtest violates accounting invariants: {exc}") from exc
        except (TypeError, ValueError, ArithmeticError, OverflowError) as exc:
            raise WalkForwardError("stored nested backtest fields are malformed") from exc
        normalized_payload = dict(payload)
        normalized_payload.update(result.as_dict())
        if result.to_json() != cls._canonical_json(normalized_payload, ensure_ascii=False):
            raise WalkForwardError("stored nested backtest is not in canonical schema form")
        return result

    @classmethod
    def _decode_result(cls, payload: object, protocol: WalkForwardProtocol) -> WalkForwardResult:
        expected = {
            "schema_version", "experiment_id", "protocol_sha256", "hypotheses_tested",
            "folds", "compounded_oos_return", "mean_fold_return",
            "execution_classification", "promotion_eligible", "promotion_note",
        }
        if not isinstance(payload, dict) or set(payload) != expected or payload.get("schema_version") != 1:
            raise WalkForwardError("stored result schema is malformed")
        if payload.get("promotion_note") != (
            "Walk-forward mechanics do not establish empirical eligibility; independent review and genuine-data evidence are required."
        ):
            raise WalkForwardError("stored result promotion note is not canonical")
        raw_folds = payload["folds"]
        if not isinstance(raw_folds, list):
            raise WalkForwardError("stored result folds must be a list")
        evaluations = []
        normalized_folds = []
        for raw in raw_folds:
            fields = {
                "fold_id", "training_observations", "oos_observations",
                "training_max_observed_at", "training_max_available_at",
                "oos_min_observed_at", "oos_max_observed_at",
                "oos_late_arrivals", "backtest",
            }
            if not isinstance(raw, dict) or set(raw) != fields or not isinstance(raw["backtest"], dict):
                raise WalkForwardError("stored fold result schema is malformed")
            try:
                backtest = cls._decode_backtest(raw["backtest"])
            except BacktestError as exc:
                raise WalkForwardError(f"stored nested backtest violates accounting invariants: {exc}") from exc
            normalized_fold = dict(raw)
            normalized_fold["backtest"] = backtest.as_dict()
            normalized_folds.append(normalized_fold)
            evaluations.append(FoldEvaluation(
                fold_id=raw["fold_id"],
                training_observations=raw["training_observations"],
                oos_observations=raw["oos_observations"],
                training_max_observed_at=cls._parse_timestamp(raw["training_max_observed_at"], "training_max_observed_at"),
                training_max_available_at=cls._parse_timestamp(raw["training_max_available_at"], "training_max_available_at"),
                oos_min_observed_at=cls._parse_timestamp(raw["oos_min_observed_at"], "oos_min_observed_at"),
                oos_max_observed_at=cls._parse_timestamp(raw["oos_max_observed_at"], "oos_max_observed_at"),
                oos_late_arrivals=raw["oos_late_arrivals"],
                result_json=backtest.to_json(),
            ))
        try:
            result = WalkForwardResult(
                experiment_id=payload["experiment_id"],
                protocol_sha256=payload["protocol_sha256"],
                folds=tuple(evaluations),
                hypotheses_tested=payload["hypotheses_tested"],
                compounded_oos_return=Decimal(payload["compounded_oos_return"]),
                mean_fold_return=Decimal(payload["mean_fold_return"]),
                execution_classification=payload["execution_classification"],
                promotion_eligible=payload["promotion_eligible"],
            )
        except (ArithmeticError, TypeError, ValueError, OverflowError) as exc:
            raise WalkForwardError("stored result fields are malformed") from exc
        _validate_result_for_protocol(protocol, result)
        normalized_payload = dict(payload)
        normalized_payload["folds"] = normalized_folds
        if result.to_json() != cls._canonical_json(normalized_payload, ensure_ascii=False):
            raise WalkForwardError("stored result is not in canonical schema form")
        return result

    def _validated_stored_row(self, experiment_id: str, row):
        if row is None:
            return None
        stored_digest, protocol_json, result_json = row
        try:
            protocol_payload = json.loads(protocol_json)
            result_payload = json.loads(result_json)
        except (TypeError, ValueError) as exc:
            raise WalkForwardError("stored experiment JSON is malformed") from exc
        if self._canonical_json(protocol_payload) != protocol_json:
            raise WalkForwardError("stored protocol JSON is not canonical")
        digest = hashlib.sha256(protocol_json.encode("utf-8")).hexdigest()
        if stored_digest != digest:
            raise WalkForwardError("stored protocol digest column does not match protocol JSON")
        protocol = self._decode_protocol(protocol_payload)
        if protocol.experiment_id != experiment_id:
            raise WalkForwardError("stored protocol experiment identity mismatch")
        if self._canonical_json(result_payload, ensure_ascii=False) != result_json:
            raise WalkForwardError("stored result JSON is not canonical")
        result = self._decode_result(result_payload, protocol)
        if result.protocol_sha256 != digest:
            raise WalkForwardError("stored result protocol digest mismatch")
        if result.experiment_id != experiment_id:
            raise WalkForwardError("stored result experiment identity mismatch")
        return {"protocol": protocol_dict(protocol), "result": result.as_dict()}

    def load(self, experiment_id: str) -> dict | None:
        if type(experiment_id) is not str or not experiment_id.strip():
            raise WalkForwardError("experiment_id must be a non-empty string")
        with self._connect() as db:
            row = db.execute(
                "SELECT protocol_sha256, protocol_json, result_json FROM experiments WHERE experiment_id=?",
                (experiment_id,),
            ).fetchone()
        return self._validated_stored_row(experiment_id, row)

    def integrity_check(self) -> bool:
        try:
            with self._connect() as db:
                if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                    return False
                rows = db.execute(
                    "SELECT experiment_id, protocol_sha256, protocol_json, result_json FROM experiments ORDER BY experiment_id"
                ).fetchall()
            for experiment_id, stored_digest, protocol_json, result_json in rows:
                self._validated_stored_row(
                    experiment_id, (stored_digest, protocol_json, result_json)
                )
            return True
        except (sqlite3.Error, WalkForwardError, TypeError, ValueError):
            return False
