"""Deterministic historical simulation for long-only Polymarket outcome tokens.

This engine consumes caller-supplied, provenance-bearing observations. It does
not fetch data, infer historical order-book depth, submit orders, or create
paper-account events. Chart-price executions are explicitly exploratory.
"""
from __future__ import annotations

import gc
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import (
    Context, Decimal, DivisionByZero, InvalidOperation, Overflow,
    ROUND_HALF_EVEN, localcontext,
)
from functools import wraps
from types import MappingProxyType
from typing import Mapping, Protocol, Sequence

from .research import (
    MAX_RESEARCH_OBSERVATIONS, HistoricalObservation, ResearchValidationError,
    _utc_instant, validate_manifest, validate_observations,
)
from .decimal_safety import (
    MAX_DECIMAL_COEFFICIENT_DIGITS, MAX_DECIMAL_EXPONENT, is_supported_decimal,
)


def _validate_unfilled_order_evidence(
    record: Mapping[str, str], curve_timestamps: set[str], max_quote_age_seconds: Decimal,
    *, error_type=None, zero_value=None, one_value=None,
) -> None:
    """Validate the bounded, serialized shape of one unfilled-order evidence row."""
    # The caller pins this before consuming caller-owned iterables. Do not
    # resolve the mutable module global after those callbacks have run.
    error_type = BacktestError if error_type is None else error_type
    zero_value = _ZERO if zero_value is None else zero_value
    one_value = _ONE if one_value is None else one_value
    required = {"timestamp", "token_id", "side", "reason"}
    depth_fields = {"requested", "available"}
    quote_fields = {
        "quote_market_id", "quote_source", "quote_source_hash", "quote_observed_at",
        "quote_available_at", "quote_bid", "quote_ask",
        "quote_bid_size", "quote_ask_size",
    }
    keys = set(record)
    if not required.issubset(keys) or not keys.issubset(required | depth_fields | quote_fields):
        raise error_type("unfilled_orders record fields are invalid")
    if keys.intersection(quote_fields) and not quote_fields.issubset(keys):
        raise error_type("unfilled_orders quote evidence is incomplete")
    _validate_evidence_text(record["token_id"], "unfilled_orders token_id", error_type=error_type)
    if record["side"] not in {"buy", "sell"}:
        raise error_type("unfilled_orders side is invalid")
    try:
        timestamp = datetime.fromisoformat(record["timestamp"])
    except (TypeError, ValueError):
        raise error_type("unfilled_orders timestamp is invalid") from None
    if (timestamp.tzinfo is None or timestamp.utcoffset() is None
            or timestamp.isoformat() != record["timestamp"]
            or record["timestamp"] not in curve_timestamps):
        raise error_type(
            "unfilled_orders timestamp must match a timezone-aware equity-curve instant"
        )

    reason = record["reason"]
    depth_reasons = {"insufficient_visible_depth", "partially_filled"}
    quote_reasons = depth_reasons | {"zero_visible_depth"}
    if reason in quote_reasons:
        expected = required | quote_fields
        if reason in depth_reasons:
            expected |= depth_fields
        if keys != expected:
            raise error_type("unfilled_orders quote/depth evidence is incomplete")
        _validate_evidence_text(record["quote_market_id"], "unfilled_orders quote_market_id", error_type=error_type)
        _validate_evidence_text(record["quote_source"], "unfilled_orders quote_source", error_type=error_type)
        _validate_evidence_text(record["quote_source_hash"], "unfilled_orders quote_source_hash", error_type=error_type)
        try:
            observed_at = datetime.fromisoformat(record["quote_observed_at"])
            available_at = datetime.fromisoformat(record["quote_available_at"])
            bid = Decimal(record["quote_bid"])
            ask = Decimal(record["quote_ask"])
            bid_size = Decimal(record["quote_bid_size"])
            ask_size = Decimal(record["quote_ask_size"])
        except (TypeError, ValueError, InvalidOperation):
            raise error_type("unfilled_orders executable quote evidence is invalid") from None
        if (observed_at.tzinfo is None or observed_at.utcoffset() is None
                or available_at.tzinfo is None or available_at.utcoffset() is None
                or observed_at.isoformat() != record["quote_observed_at"]
                or available_at.isoformat() != record["quote_available_at"]
                or observed_at > available_at or available_at > timestamp
                or Decimal(
                    (timestamp - observed_at).days * 86_400_000_000
                    + (timestamp - observed_at).seconds * 1_000_000
                    + (timestamp - observed_at).microseconds
                ) > max_quote_age_seconds * Decimal(1_000_000)):
            raise error_type("unfilled_orders quote timestamps are inconsistent")
        if (any(not is_supported_decimal(value) for value in (bid, ask, bid_size, ask_size))
                or not zero_value <= bid <= ask <= one_value
                or bid_size < zero_value or ask_size < zero_value):
            raise error_type("unfilled_orders quote prices or sizes are inconsistent")
        visible_depth = ask_size if record["side"] == "buy" else bid_size
        if reason == "zero_visible_depth":
            if visible_depth != zero_value or "requested" in keys:
                raise error_type("unfilled_orders zero-depth evidence is inconsistent")
        else:
            try:
                requested = Decimal(record["requested"])
                available = Decimal(record["available"])
            except (TypeError, ValueError, InvalidOperation):
                raise error_type("unfilled_orders depth quantities are invalid") from None
            if (not is_supported_decimal(requested) or not is_supported_decimal(available)
                    or requested <= zero_value or available <= zero_value or available >= requested
                    or available != visible_depth):
                raise error_type("unfilled_orders depth quantities are inconsistent")
    else:
        raise error_type("unfilled_orders reason is unsupported")


def _bounded_input_snapshot(
    values, name: str, *, max_items: int | None = None, error_type=None
):
    """Snapshot an untrusted iterable with one-row overflow detection."""
    # Pin the error class and default limit before invoking iterator callbacks.
    if error_type is None:
        error_type = BacktestError
    if max_items is None:
        max_items = MAX_RESEARCH_OBSERVATIONS
    try:
        iterator = iter(values)
    except Exception:
        raise error_type(f"{name} must be iterable") from None
    rows = []
    while len(rows) <= max_items:
        try:
            rows.append(next(iterator))
        except StopIteration:
            return tuple(rows)
        except Exception:
            raise error_type(f"{name} iteration failed") from None
    raise error_type(f"{name} exceeds supported input budget ({max_items})")

def _bounded_mapping_snapshot(
    values, name: str, *, aggregate_text_budget=None,
    max_items=None, max_text_chars=None, error_type=None,
):
    """Snapshot untrusted mapping keys/values under pinned per-map and result-wide budgets."""
    # Mapping iteration and lookup are caller-controlled callbacks. Pin every
    # mutable policy binding before invoking any of them, including the error
    # type used to normalize failures.
    error_type = BacktestError if error_type is None else error_type
    max_items = MAX_BACKTEST_CALLBACK_OBSERVATIONS if max_items is None else max_items
    max_text_chars = (
        MAX_BACKTEST_MAPPING_TEXT_CHARS if max_text_chars is None else max_text_chars
    )

    if not isinstance(values, Mapping):
        raise error_type(f"{name} must be a mapping")
    try:
        iterator = iter(values)
    except Exception:
        raise error_type(f"{name} keys must be iterable") from None
    rows = []
    seen = set()
    text_chars = 0
    aggregate_text_chars = (
        aggregate_text_budget[0] if aggregate_text_budget is not None else 0
    )

    def account_text(value: str) -> None:
        nonlocal text_chars, aggregate_text_chars
        size = len(value)
        text_chars += size
        aggregate_text_chars += size
        if (text_chars > max_text_chars
                or aggregate_text_chars > max_text_chars):
            raise error_type(
                f"{name} exceeds supported text budget "
                f"({max_text_chars} characters)"
            )
        if aggregate_text_budget is not None:
            aggregate_text_budget[0] = aggregate_text_chars
        # JSON serialization uses ensure_ascii=False. Reject lone surrogates
        # at the snapshot boundary instead of allowing an unencodable result
        # to escape and fail later during UTF-8 persistence.
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:
            raise error_type(f"{name} must contain valid UTF-8 text") from None

    while len(rows) <= max_items:
        try:
            key = next(iterator)
        except StopIteration:
            return tuple(rows)
        except Exception:
            raise error_type(f"{name} key iteration failed") from None
        if len(rows) == max_items:
            raise error_type(
                f"{name} exceeds supported input budget ({max_items})"
            )
        if type(key) is not str:
            raise error_type(f"{name} must contain exact string keys")
        if key in seen:
            raise error_type(f"{name} contains duplicate keys")
        account_text(key)
        seen.add(key)
        try:
            item = values[key]
        except Exception:
            raise error_type(f"{name} value lookup failed") from None
        if type(item) is str:
            account_text(item)
        rows.append((key, item))
    return tuple(rows)

def _bounded_equity_curve_snapshot(
    values, *, max_items=None, max_text_chars=None, error_type=None, zero_value=None
):
    """Stream-validate curve rows and enforce the serialized-text budget."""
    # Pin all mutable policy bindings before invoking the caller-owned iterator.
    if error_type is None:
        error_type = BacktestError
    zero_value = _ZERO if zero_value is None else zero_value
    if max_items is None:
        max_items = 2 * MAX_RESEARCH_OBSERVATIONS + 1
    if max_text_chars is None:
        max_text_chars = MAX_BACKTEST_EQUITY_CURVE_TEXT_CHARS
    try:
        iterator = iter(values)
    except Exception:
        raise error_type("equity_curve must be iterable") from None

    snapshot = []
    curve_text_chars = 2  # JSON array brackets
    while len(snapshot) <= max_items:
        try:
            point = next(iterator)
        except StopIteration:
            return tuple(snapshot)
        except Exception:
            raise error_type("equity_curve iteration failed") from None
        if len(snapshot) == max_items:
            raise error_type(
                "equity_curve exceeds supported input budget "
                f"({max_items})"
            )

        try:
            pair = iter(point)
            timestamp = next(pair)
            equity = next(pair)
            try:
                next(pair)
            except StopIteration:
                pass
            else:
                raise error_type(
                    "equity_curve entries must be timestamp/equity pairs"
                )
        except Exception:
            raise error_type(
                "equity_curve entries must be timestamp/equity pairs"
            ) from None

        # The previous implementation first copied the complete caller iterable
        # and only then checked its serialized size in BacktestResult.__post_init__.
        # Validate the bounded scalar types and account for their canonical JSON
        # representation before retaining each row, so an over-budget generator
        # cannot force an oversized intermediate tuple into memory.
        _aware(timestamp, "equity_curve timestamp", error_type=error_type)
        normalized_timestamp = _utc_instant(timestamp)
        _derived_decimal(equity, "equity_curve equity", minimum=zero_value, error_type=error_type)
        if snapshot:
            curve_text_chars += 1  # comma between JSON array elements
        curve_text_chars += (
            _BACKTEST_EQUITY_CURVE_JSON_ROW_OVERHEAD
            + len(normalized_timestamp.isoformat())
            + len(str(equity))
        )
        if curve_text_chars > max_text_chars:
            raise error_type(
                "equity_curve exceeds supported serialized text budget "
                f"({max_text_chars} characters)"
            )
        snapshot.append((timestamp, equity))

    raise error_type(
        "equity_curve exceeds supported input budget "
        f"({max_items})"
    )


_ZERO = Decimal("0")
_ONE = Decimal("1")
# Raw positive quantities may reach 1e±1000; outcome prices and fee/slippage
# rates are bounded to [0, 1] and may be as small as 1e-1000. Exact cash
# reconciliation can therefore align a 1e1000 balance with 1e-3000 costs
# (4,000 places). Four input coefficients cover chained products, and the
# bounded observation × visible-token count contributes at most ten carry
# digits. One isolated context preserves the entire derived accounting span.
_MAX_FILL_AGGREGATION_DIGITS = len(str(MAX_RESEARCH_OBSERVATIONS ** 2)) - 1
_FINANCIAL_PRECISION = (
    MAX_DECIMAL_COEFFICIENT_DIGITS * 4
    + MAX_DECIMAL_EXPONENT * 4
    + _MAX_FILL_AGGREGATION_DIGITS
    + 16
)


# Bound aggregate strategy-history materialization across the entire run. The
# input row limit alone does not bound repeated full-history callbacks.
MAX_BACKTEST_CALLBACK_OBSERVATIONS = 1_000_000

# Bound the total text retained from untrusted result-map keys and string values.
MAX_BACKTEST_MAPPING_TEXT_CHARS = 8 * 1024 * 1024
# Bound text emitted by the equity-curve JSON array before materialization.
MAX_BACKTEST_EQUITY_CURVE_TEXT_CHARS = 8 * 1024 * 1024
_BACKTEST_EQUITY_CURVE_JSON_ROW_OVERHEAD = len('{"equity":"","timestamp":""}')

# Bound each untrusted scalar identifier/source field retained in backtest evidence.
MAX_BACKTEST_EVIDENCE_TEXT_BYTES = 4096


def _validate_evidence_text(value: object, field_name: str, *, error_type=None) -> str:
    """Require bounded, UTF-8-serializable text for persisted evidence fields."""
    error_type = BacktestError if error_type is None else error_type
    if type(value) is not str:
        raise error_type(f"{field_name} must be a non-empty string")
    # Check length before strip() or encode(), either of which can copy a huge string.
    # Any string with more code points than the byte ceiling must exceed it.
    if len(value) > MAX_BACKTEST_EVIDENCE_TEXT_BYTES:
        raise error_type(
            f"{field_name} exceeds supported UTF-8 byte budget "
            f"({MAX_BACKTEST_EVIDENCE_TEXT_BYTES})"
        )
    if not value.strip():
        raise error_type(f"{field_name} must be a non-empty string")
    try:
        encoded_size = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        raise error_type(f"{field_name} must be valid UTF-8 text") from None
    if encoded_size > MAX_BACKTEST_EVIDENCE_TEXT_BYTES:
        raise error_type(
            f"{field_name} exceeds supported UTF-8 byte budget "
            f"({MAX_BACKTEST_EVIDENCE_TEXT_BYTES})"
        )
    return value



_FINANCIAL_CONTEXT = Context(
    prec=_FINANCIAL_PRECISION,
    rounding=ROUND_HALF_EVEN,
    Emin=-999_999,
    Emax=999_999,
    capitals=1,
    clamp=0,
    traps=[InvalidOperation, DivisionByZero, Overflow],
)


def _financial_precision(function):
    # Capture immutable policy values rather than a mutable Context object.
    # An untrusted callback can inspect this wrapper's __closure__ and mutate
    # any Context instance retained there, poisoning subsequent invocations.
    context_type = Context
    localcontext_factory = localcontext
    financial_context_policy = (
        _FINANCIAL_CONTEXT.prec,
        _FINANCIAL_CONTEXT.rounding,
        _FINANCIAL_CONTEXT.Emin,
        _FINANCIAL_CONTEXT.Emax,
        _FINANCIAL_CONTEXT.capitals,
        _FINANCIAL_CONTEXT.clamp,
        tuple(_FINANCIAL_CONTEXT.traps.items()),
    )
    zero_value = _ZERO
    one_value = _ONE
    financial_precision = _FINANCIAL_PRECISION

    @wraps(function)
    def wrapped(*args, **kwargs):
        global _ZERO, _ONE, Context, localcontext, _FINANCIAL_PRECISION
        # A previous hostile callback may have left these module bindings
        # poisoned. Reset before execution and again after any callback runs.
        _ZERO = zero_value
        _ONE = one_value
        Context = context_type
        localcontext = localcontext_factory
        _FINANCIAL_PRECISION = financial_precision
        try:
            # Build a fresh context per invocation. No mutable Context object
            # survives in the wrapper closure for a callback to poison.
            financial_context = context_type(
                prec=financial_context_policy[0],
                rounding=financial_context_policy[1],
                Emin=financial_context_policy[2],
                Emax=financial_context_policy[3],
                capitals=financial_context_policy[4],
                clamp=financial_context_policy[5],
                traps=dict(financial_context_policy[6]),
            )
            with localcontext_factory(financial_context):
                return function(*args, **kwargs)
        finally:
            _ZERO = zero_value
            _ONE = one_value
            Context = context_type
            localcontext = localcontext_factory
            _FINANCIAL_PRECISION = financial_precision
    return wrapped


class BacktestError(ValueError):
    """Raised when a backtest cannot be evaluated without unsafe assumptions."""


class BacktestExecutionError(BacktestError):
    """Raised when the requested execution-evidence standard is unavailable."""


def _snapshot_strategy_targets(
    targets: Mapping[str, Decimal],
    visible_latest: Mapping[str, HistoricalObservation],
    *, error_type=None,
) -> tuple[tuple[str, Decimal], ...]:
    """Bound and detach untrusted strategy output before sorting or execution."""
    # The strategy callback may rebind module globals; preserve the run's
    # original validation exception across all output snapshot failures.
    error_type = BacktestError if error_type is None else error_type
    if not isinstance(targets, Mapping):
        raise error_type("strategy.decide must return a token_id to Decimal mapping")
    try:
        iterator = iter(targets)
    except Exception:
        raise error_type("strategy target mapping keys must be iterable") from None

    pairs: list[tuple[str, Decimal]] = []
    seen: set[str] = set()
    maximum = len(visible_latest)
    while len(pairs) <= maximum:
        try:
            token_id = next(iterator)
        except StopIteration:
            break
        except Exception:
            raise error_type("strategy target mapping iteration failed") from None
        if len(pairs) == maximum:
            raise error_type("strategy target mapping exceeds visible token budget")
        if type(token_id) is not str:
            raise error_type("strategy target token IDs must be strings")
        if token_id not in visible_latest:
            raise error_type("strategy requested a token without point-in-time observations")
        if token_id in seen:
            raise error_type("strategy target mapping contains duplicate token IDs")
        seen.add(token_id)
        try:
            value = targets[token_id]
        except Exception:
            raise error_type("strategy target mapping lookup failed") from None
        pairs.append((token_id, value))
    return tuple(sorted(pairs, key=lambda item: item[0]))


def _trusted_aware_datetime(value: object) -> bool:
    """Reject caller-defined tzinfo before invoking any timezone callbacks."""
    return (
        type(value) is datetime
        and type(value.tzinfo) in (timezone, ZoneInfo)
        and value.utcoffset() is not None
    )


def _aware(value: datetime, field_name: str, *, error_type=None) -> None:
    error_type = BacktestError if error_type is None else error_type
    if not _trusted_aware_datetime(value):
        raise error_type(f"{field_name} must be a timezone-aware datetime")


def _decimal(value: object, field_name: str, *, minimum: Decimal | None = None,
             maximum: Decimal | None = None, error_type=None) -> Decimal:
    # Pin the validation exception before inspecting any callback-controlled value.
    error_type = BacktestError if error_type is None else error_type
    if not is_supported_decimal(value):
        raise error_type(
            f"{field_name} must be an exact finite Decimal within the precision/exponent budget"
        )
    if minimum is not None and value < minimum:
        raise error_type(f"{field_name} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise error_type(f"{field_name} must be at most {maximum}")
    return value


def _derived_decimal(value: object, field_name: str, *,
                     minimum: Decimal | None = None,
                     maximum: Decimal | None = None, error_type=None) -> Decimal:
    """Bound arithmetic outputs separately from raw caller-supplied Decimal inputs."""
    error_type = BacktestError if error_type is None else error_type
    if type(value) is not Decimal or not value.is_finite():
        raise error_type(f"{field_name} must be a finite Decimal")
    _sign, digits, exponent = value.as_tuple()
    exponent_limit = max(MAX_DECIMAL_EXPONENT * 4, _FINANCIAL_PRECISION)
    if (type(exponent) is not int
            or len(digits) > _FINANCIAL_PRECISION
            or abs(exponent) > exponent_limit
            or (not value.is_zero() and abs(value.adjusted()) > exponent_limit)):
        raise error_type(f"{field_name} exceeds the derived Decimal budget")
    if minimum is not None and value < minimum:
        raise error_type(f"{field_name} must be at least {minimum}")
    if maximum is not None and value > maximum:
        raise error_type(f"{field_name} must be at most {maximum}")
    return value


@dataclass(frozen=True, slots=True)
class ExecutionQuote:
    """Caller-supplied side-aware quote with explicit visible size and provenance."""
    market_id: str
    token_id: str
    observed_at: datetime
    available_at: datetime
    bid: Decimal
    ask: Decimal
    bid_size: Decimal
    ask_size: Decimal
    source: str
    source_hash: str

    def __post_init__(self, *, zero_value=_ZERO, one_value=_ONE) -> None:
        # Remember the entry class so a callback cannot replace it before the
        # normalized fields are published. Subclasses remain constructible for
        # downstream trust-boundary rejection, but their fields are never read
        # or written through dynamically dispatched instance access.
        original_type = type(self)
        # Capture every constructor input through the defining slot descriptors
        # before validation invokes any helper or user-observable callback. A
        # frozen slotted instance can still be reassigned to a compatible
        # hostile subclass with object.__setattr__(instance, "__class__", ...).
        try:
            values = tuple(
                ExecutionQuote.__dict__[name].__get__(self, ExecutionQuote)
                for name in (
                    "market_id", "token_id", "observed_at", "available_at",
                    "bid", "ask", "bid_size", "ask_size", "source", "source_hash",
                )
            )
        except Exception:
            raise BacktestError("execution quote fields violate the evidence contract") from None
        (
            market_id, token_id, observed_at, available_at,
            bid, ask, bid_size, ask_size, source, source_hash,
        ) = values

        for name, value in (
            ("market_id", market_id), ("token_id", token_id),
            ("source", source), ("source_hash", source_hash),
        ):
            _validate_evidence_text(value, name)
        _aware(observed_at, "quote observed_at")
        _aware(available_at, "quote available_at")
        observed_at = _utc_instant(observed_at)
        available_at = _utc_instant(available_at)
        if available_at < observed_at:
            raise BacktestError("quote available_at cannot precede observed_at")
        _decimal(bid, "bid", minimum=zero_value, maximum=one_value)
        _decimal(ask, "ask", minimum=zero_value, maximum=one_value)
        _decimal(bid_size, "bid_size", minimum=zero_value)
        _decimal(ask_size, "ask_size", minimum=zero_value)
        if bid > ask:
            raise BacktestError("quote bid cannot exceed ask")
        # Validation helpers may invoke caller-controlled callbacks. Reject
        # a runtime-class change before publishing normalized constructor state.
        if type(self) is not original_type:
            raise BacktestError(
                "execution quote runtime class changed during validation"
            )
        # Publish normalized values through the defining slots, never through
        # object.__setattr__, which can dispatch to hostile subclass descriptors.
        ExecutionQuote.__dict__["observed_at"].__set__(self, observed_at)
        ExecutionQuote.__dict__["available_at"].__set__(self, available_at)

    def _validated_copy(self) -> "ExecutionQuote":
        if type(self) is not ExecutionQuote:
            raise BacktestError("execution quote must be an exact ExecutionQuote instance")
        try:
            # Pin every field read to the defining dataclass's slot descriptors.
            # A concurrent object.__setattr__(quote, "__class__", ...) after the
            # exact-type guard must not redirect these reads through hostile
            # subclass __getattribute__ implementations.
            values = tuple(
                ExecutionQuote.__dict__[name].__get__(self, ExecutionQuote)
                for name in (
                    "market_id", "token_id", "observed_at", "available_at",
                    "bid", "ask", "bid_size", "ask_size", "source", "source_hash",
                )
            )
            return ExecutionQuote(*values)
        except BacktestError:
            raise
        except Exception:
            raise BacktestError("execution quote fields violate the evidence contract") from None

    def as_dict(self) -> dict[str, str]:
        quote = ExecutionQuote._validated_copy(self)
        return {
            "market_id": quote.market_id, "token_id": quote.token_id,
            "observed_at": quote.observed_at.isoformat(),
            "available_at": quote.available_at.isoformat(),
            "bid": str(quote.bid), "ask": str(quote.ask),
            "bid_size": str(quote.bid_size), "ask_size": str(quote.ask_size),
            "source": quote.source, "source_hash": quote.source_hash,
        }


@dataclass(frozen=True, slots=True)
class Resolution:
    """Verified terminal payout with separate event and information timestamps."""
    market_id: str
    token_id: str
    resolved_at: datetime
    available_at: datetime
    payout_per_token: Decimal
    resolution_id: str
    source: str
    source_hash: str

    def __post_init__(self, *, zero_value=_ZERO, one_value=_ONE) -> None:
        # Resolution subclasses are rejected at the constructor boundary, just
        # as they are at the simulation boundary. Read the exact slot values
        # once so later validation never dispatches through a mutable runtime
        # class or a hostile __getattribute__ implementation.
        if type(self) is not Resolution:
            raise BacktestError("resolution must be an exact Resolution instance")
        try:
            values = tuple(
                Resolution.__dict__[name].__get__(self, Resolution)
                for name in (
                    "market_id", "token_id", "resolved_at", "available_at",
                    "payout_per_token", "resolution_id", "source", "source_hash",
                )
            )
        except Exception:
            raise BacktestError(
                "resolution fields violate the immutable resolution evidence contract"
            ) from None
        (
            market_id, token_id, resolved_at, available_at,
            payout_per_token, resolution_id, source, source_hash,
        ) = values
        for name, value in (
            ("market_id", market_id), ("token_id", token_id),
            ("resolution_id", resolution_id), ("source", source),
            ("source_hash", source_hash),
        ):
            _validate_evidence_text(value, name)
        _aware(resolved_at, "resolved_at")
        _aware(available_at, "resolution available_at")
        resolved_at = _utc_instant(resolved_at)
        available_at = _utc_instant(available_at)
        if available_at < resolved_at:
            raise BacktestError("resolution available_at cannot precede resolved_at")
        _decimal(payout_per_token, "payout_per_token", minimum=zero_value, maximum=one_value)
        if payout_per_token not in {zero_value, one_value}:
            raise BacktestError("resolved outcome-token payout must be exactly zero or one")
        # Pinned writes avoid hostile descriptor dispatch, but the object must
        # not escape construction after a validation callback changes its class.
        if type(self) is not Resolution:
            raise BacktestError(
                "resolution runtime class changed during validation"
            )
        # Publish only through the defining slots, never subclass descriptors.
        Resolution.__dict__["resolved_at"].__set__(self, resolved_at)
        Resolution.__dict__["available_at"].__set__(self, available_at)

    def _validated_copy(self) -> "Resolution":
        if type(self) is not Resolution:
            raise BacktestError("resolution must be an exact Resolution instance")
        try:
            # Pin every field to the defining dataclass's slot descriptors.
            # A runtime-class reassignment after the exact-type guard must not
            # redirect evidence reads through a hostile subclass.
            values = tuple(
                Resolution.__dict__[name].__get__(self, Resolution)
                for name in (
                    "market_id", "token_id", "resolved_at", "available_at",
                    "payout_per_token", "resolution_id", "source", "source_hash",
                )
            )
            return Resolution(*values)
        except BacktestError:
            raise
        except Exception:
            raise BacktestError(
                "resolution fields violate the immutable resolution evidence contract"
            ) from None


@dataclass(frozen=True, slots=True)
class BacktestSettlement:
    """Immutable resolution and FIFO-cost evidence for one settled token."""

    market_id: str
    token_id: str
    resolved_at: datetime
    available_at: datetime
    settled_at: datetime
    payout_per_token: Decimal
    quantity: Decimal
    cost_basis: Decimal
    resolution_id: str
    source: str
    source_hash: str

    def __post_init__(self, *, zero_value=_ZERO, one_value=_ONE) -> None:
        # Match the exact-type contract enforced by _validated_copy. Capture
        # every constructor field through the defining slot descriptors before
        # validation can invoke callbacks or a hostile runtime-class reassignment.
        if type(self) is not BacktestSettlement:
            raise BacktestError(
                "settlement must be an exact BacktestSettlement instance"
            )
        names = (
            "market_id", "token_id", "resolved_at", "available_at", "settled_at",
            "payout_per_token", "quantity", "cost_basis", "resolution_id",
            "source", "source_hash",
        )
        try:
            values = tuple(
                BacktestSettlement.__dict__[name].__get__(self, BacktestSettlement)
                for name in names
            )
        except Exception:
            raise BacktestError(
                "settlement fields violate the immutable settlement evidence contract"
            ) from None
        (
            market_id, token_id, resolved_at, available_at, settled_at,
            payout_per_token, quantity, cost_basis, resolution_id, source,
            source_hash,
        ) = values
        for name, value in (
            ("market_id", market_id), ("token_id", token_id),
            ("resolution_id", resolution_id), ("source", source),
            ("source_hash", source_hash),
        ):
            _validate_evidence_text(value, name)
        timestamps = []
        for name, value in (
            ("resolved_at", resolved_at), ("available_at", available_at),
            ("settled_at", settled_at),
        ):
            _aware(value, name)
            timestamps.append(_utc_instant(value))
        resolved_at, available_at, settled_at = timestamps
        if available_at < resolved_at:
            raise BacktestError("settlement available_at cannot precede resolved_at")
        if settled_at != available_at:
            raise BacktestError("settlement must be recorded when its evidence becomes available")
        _decimal(quantity, "settlement quantity", minimum=zero_value)
        _decimal(payout_per_token, "settlement payout_per_token", minimum=zero_value, maximum=one_value)
        if payout_per_token not in {zero_value, one_value}:
            raise BacktestError("settlement payout must be exactly zero or one")
        _derived_decimal(cost_basis, "settlement cost_basis", minimum=zero_value, maximum=quantity)
        # Validation helpers may invoke caller-controlled callbacks. Reject a
        # runtime-class change before publishing normalized constructor state;
        # pinned descriptors prevent dispatch but do not preserve exact type.
        if type(self) is not BacktestSettlement:
            raise BacktestError(
                "settlement must remain an exact BacktestSettlement instance"
            )
        # Pin writes to the defining slots too: validation helpers may trigger
        # runtime-class reassignment, so object.__setattr__ could dispatch to
        # hostile subclass data descriptors after the checks above.
        for name, value in (
            ("resolved_at", resolved_at), ("available_at", available_at),
            ("settled_at", settled_at),
        ):
            BacktestSettlement.__dict__[name].__set__(self, value)

    @property
    @_financial_precision
    def settlement_cash(self) -> Decimal:
        return self.quantity * self.payout_per_token

    @property
    @_financial_precision
    def realized_pnl(self) -> Decimal:
        return self.settlement_cash - self.cost_basis

    def _validated_copy(self) -> "BacktestSettlement":
        if type(self) is not BacktestSettlement:
            raise BacktestError("settlement must be an exact BacktestSettlement instance")
        try:
            values = tuple(
                BacktestSettlement.__dict__[name].__get__(self, BacktestSettlement)
                for name in (
                    "market_id", "token_id", "resolved_at", "available_at",
                    "settled_at", "payout_per_token", "quantity", "cost_basis",
                    "resolution_id", "source", "source_hash",
                )
            )
            return BacktestSettlement(*values)
        except BacktestError:
            raise
        except Exception:
            raise BacktestError(
                "settlement fields violate the immutable settlement evidence contract"
            ) from None

    def as_dict(self) -> dict:
        snapshot = BacktestSettlement._validated_copy(self)
        return BacktestSettlement._as_dict_validated(snapshot)

    def _as_dict_validated(self) -> dict:
        return {
            "market_id": self.market_id,
            "token_id": self.token_id,
            "resolved_at": self.resolved_at.isoformat(),
            "available_at": self.available_at.isoformat(),
            "settled_at": self.settled_at.isoformat(),
            "payout_per_token": str(self.payout_per_token),
            "quantity": str(self.quantity),
            "cost_basis": str(self.cost_basis),
            "resolution_id": self.resolution_id,
            "source": self.source,
            "source_hash": self.source_hash,
        }


@dataclass(frozen=True, slots=True)
class BacktestConfig:
    initial_cash: Decimal
    fee_rate: Decimal
    slippage_rate: Decimal
    max_quote_age: timedelta = timedelta(minutes=5)
    insufficient_liquidity_policy: str = "reject"
    require_executable: bool = False

    def __post_init__(self, *, zero_value=_ZERO, one_value=_ONE) -> None:
        _decimal(self.initial_cash, "initial_cash")
        if self.initial_cash <= zero_value:
            raise BacktestError("initial_cash must be greater than zero")
        _decimal(self.fee_rate, "fee_rate", minimum=zero_value)
        _decimal(self.slippage_rate, "slippage_rate", minimum=zero_value)
        if self.fee_rate >= one_value or self.slippage_rate >= one_value:
            raise BacktestError("fee_rate and slippage_rate must be below one")
        if type(self.max_quote_age) is not timedelta or self.max_quote_age < timedelta(0):
            raise BacktestError("max_quote_age must be a nonnegative timedelta")
        if (type(self.insufficient_liquidity_policy) is not str
                or self.insufficient_liquidity_policy not in {"reject", "partial"}):
            raise BacktestError("insufficient_liquidity_policy must be reject or partial")
        if type(self.require_executable) is not bool:
            raise BacktestError("require_executable must be a boolean")


@dataclass(frozen=True, slots=True)
class StrategyContext:
    decision_at: datetime
    observations: tuple[HistoricalObservation, ...]
    latest_by_token: Mapping[str, HistoricalObservation]
    positions: Mapping[str, Decimal]
    cash: Decimal


class TargetQuantityStrategy(Protocol):
    """A pure strategy returns desired long token quantities at each decision."""
    def decide(self, context: StrategyContext) -> Mapping[str, Decimal]:
        ...


@dataclass(frozen=True, slots=True)
class BacktestFill:
    timestamp: datetime
    market_id: str
    token_id: str
    side: str
    quantity: Decimal
    price: Decimal
    fee: Decimal
    slippage_cost: Decimal
    notional: Decimal
    realized_pnl: Decimal
    execution_basis: str
    execution_quote: ExecutionQuote | None = None

    @_financial_precision
    def __post_init__(self, *, zero_value=_ZERO, one_value=_ONE) -> None:
        # The downstream copy boundary accepts only exact BacktestFill values;
        # enforce the same invariant before reading or publishing constructor data.
        if type(self) is not BacktestFill:
            raise BacktestError("fill must be an exact BacktestFill instance")
        # Pin every constructor input through the defining slot descriptors
        # before validation invokes helpers that may run callbacks. A frozen,
        # slotted instance can still be reassigned to a compatible subclass
        # with object.__setattr__(instance, "__class__", ...).
        try:
            values = tuple(
                BacktestFill.__dict__[name].__get__(self, BacktestFill)
                for name in (
                    "timestamp", "market_id", "token_id", "side", "quantity",
                    "price", "fee", "slippage_cost", "notional", "realized_pnl",
                    "execution_basis", "execution_quote",
                )
            )
        except Exception:
            raise BacktestError(
                "fill fields violate the immutable execution evidence contract"
            ) from None
        (
            timestamp, market_id, token_id, side, quantity, price, fee,
            slippage_cost, notional, realized_pnl, execution_basis, execution_quote,
        ) = values

        _aware(timestamp, "fill timestamp")
        timestamp = _utc_instant(timestamp)
        for name, value in (("market_id", market_id), ("token_id", token_id)):
            _validate_evidence_text(value, name)
        if type(side) is not str or side not in {"buy", "sell"}:
            raise BacktestError("fill side must be buy or sell")
        _decimal(quantity, "fill quantity", minimum=zero_value)
        if quantity == zero_value:
            raise BacktestError("fill quantity must be greater than zero")
        _decimal(price, "fill price", minimum=zero_value, maximum=one_value)
        _derived_decimal(fee, "fill fee", minimum=zero_value)
        _derived_decimal(slippage_cost, "fill slippage_cost", minimum=zero_value)
        _derived_decimal(notional, "fill notional", minimum=zero_value)
        if notional != quantity * price:
            raise BacktestError("fill notional must equal quantity multiplied by price")
        _derived_decimal(realized_pnl, "fill realized_pnl")
        if abs(realized_pnl) > quantity:
            raise BacktestError("fill realized_pnl must be within the binary per-token payoff bounds")
        if side == "buy" and realized_pnl != zero_value:
            raise BacktestError("buy fills cannot realize P&L")
        if (type(execution_basis) is not str
                or execution_basis not in {"ask_depth", "bid_depth", "chart_mark_with_slippage"}):
            raise BacktestError("unsupported fill execution_basis")
        if ((execution_basis == "ask_depth" and side != "buy")
                or (execution_basis == "bid_depth" and side != "sell")):
            raise BacktestError("quote-backed execution_basis must match fill side")
        if execution_basis != "chart_mark_with_slippage" and slippage_cost != zero_value:
            raise BacktestError("quote-backed fills cannot include modeled slippage")
        validated_execution_quote = None
        if execution_basis == "chart_mark_with_slippage":
            if execution_quote is not None:
                raise BacktestError("chart-mark fills cannot carry executable quote evidence")
        else:
            if type(execution_quote) is not ExecutionQuote:
                raise BacktestError("quote-backed fills require an exact executable quote snapshot")
            quote = execution_quote._validated_copy()
            if (quote.market_id, quote.token_id) != (market_id, token_id):
                raise BacktestError("fill identity does not match executable quote identity")
            if timestamp < quote.available_at:
                raise BacktestError("fill timestamp precedes quote availability")
            expected_price = quote.ask if side == "buy" else quote.bid
            visible_depth = quote.ask_size if side == "buy" else quote.bid_size
            if price != expected_price:
                raise BacktestError("fill price does not match executable quote side")
            if quantity > visible_depth:
                raise BacktestError("fill quantity exceeds executable quote visible depth")
            validated_execution_quote = quote

        # Nested quote validation can invoke callbacks too. Do not publish even
        # normalized slots until the fill is still the exact trusted runtime type.
        if type(self) is not BacktestFill:
            raise BacktestError("fill must remain an exact BacktestFill instance")
        if validated_execution_quote is not None:
            BacktestFill.__dict__["execution_quote"].__set__(
                self, validated_execution_quote
            )
        BacktestFill.__dict__["timestamp"].__set__(self, timestamp)

    def _validated_copy(self) -> "BacktestFill":
        if type(self) is not BacktestFill:
            raise BacktestError("fill must be an exact BacktestFill instance")
        try:
            values = tuple(
                BacktestFill.__dict__[name].__get__(self, BacktestFill)
                for name in (
                    "timestamp", "market_id", "token_id", "side", "quantity",
                    "price", "fee", "slippage_cost", "notional", "realized_pnl",
                    "execution_basis", "execution_quote",
                )
            )
            return BacktestFill(*values)
        except BacktestError:
            raise
        except Exception:
            raise BacktestError(
                "fill fields violate the immutable execution evidence contract"
            ) from None

    def as_dict(self) -> dict[str, object]:
        snapshot = BacktestFill._validated_copy(self)
        return BacktestFill._as_dict_validated(snapshot)

    def _as_dict_validated(self) -> dict[str, object]:
        return {
            "timestamp": self.timestamp.isoformat(),
            "market_id": self.market_id,
            "token_id": self.token_id,
            "side": self.side,
            "quantity": str(self.quantity),
            "price": str(self.price),
            "fee": str(self.fee),
            "slippage_cost": str(self.slippage_cost),
            "notional": str(self.notional),
            "realized_pnl": str(self.realized_pnl),
            "execution_basis": self.execution_basis,
            "execution_quote": (
                self.execution_quote.as_dict() if self.execution_quote is not None else None
            ),
        }


# Capture the defining member descriptors once at import time. BacktestResult
# snapshots caller-owned fill/settlement evidence only through these immutable
# references, so replacing a class attribute after its exact-type guard cannot
# redirect a slot read through a hostile property.
_BACKTEST_FILL_RESULT_SLOT_DESCRIPTORS = tuple(
    (name, BacktestFill.__dict__[name])
    for name in (
        "timestamp", "market_id", "token_id", "side", "quantity", "price",
        "fee", "slippage_cost", "notional", "realized_pnl",
        "execution_basis", "execution_quote",
    )
)
_BACKTEST_SETTLEMENT_RESULT_SLOT_DESCRIPTORS = tuple(
    (name, BacktestSettlement.__dict__[name])
    for name in (
        "market_id", "token_id", "resolved_at", "available_at", "settled_at",
        "payout_per_token", "quantity", "cost_basis", "resolution_id",
        "source", "source_hash",
    )
)


@dataclass(frozen=True, slots=True)
class BacktestResult:
    @_financial_precision
    def __post_init__(self, *, zero_value=_ZERO, one_value=_ONE) -> None:
        """Validate summary accounting and freeze every caller-owned result container."""
        backtest_result_type = BacktestResult
        if type(self) is not backtest_result_type:
            raise BacktestError("result must be an exact BacktestResult instance")

        # Pin result-wide mapping resource policy before any caller-owned
        # iterable, mapping, or timestamp implementation can execute.
        mapping_item_limit = MAX_BACKTEST_CALLBACK_OBSERVATIONS
        mapping_text_limit = MAX_BACKTEST_MAPPING_TEXT_CHARS
        mapping_error_type = BacktestError
        # Definition-time defaults pin these bounds before dataclass construction.
        # Capture result-slot descriptors before any caller-owned callback.
        result_slot_descriptors = _BACKTEST_RESULT_SLOT_DESCRIPTORS
        result_slot_descriptor_map = dict(result_slot_descriptors)
        # Capture evidence classes before any caller-owned callback can rebind module globals.
        backtest_fill_type = BacktestFill
        backtest_settlement_type = BacktestSettlement
        # Bind the import-time descriptor registries before any caller-owned callback.
        fill_slot_descriptors = _BACKTEST_FILL_RESULT_SLOT_DESCRIPTORS
        settlement_slot_descriptors = _BACKTEST_SETTLEMENT_RESULT_SLOT_DESCRIPTORS
        research_observation_limit = MAX_RESEARCH_OBSERVATIONS
        equity_curve_text_limit = MAX_BACKTEST_EQUITY_CURVE_TEXT_CHARS

        # Pin every constructor field before caller-owned iterables, mappings,
        # or timestamp implementations can execute. A runtime-class check alone
        # misses same-class field replacement during validation (for example, a
        # fills iterator changing dataset_id after its initial validation).
        pinned_result_fields = {
            name: result_slot_descriptor_map[name].__get__(self, backtest_result_type)
            for name in (
                "experiment_id",
                "strategy_version",
                "dataset_id",
                "initial_cash",
                "ending_cash",
                "ending_equity",
                "net_return",
                "realized_pnl",
                "unrealized_pnl",
                "accounting_reconciled",
                "max_drawdown",
                "turnover",
                "total_fees",
                "total_slippage_cost",
                "maximum_exposure",
                "average_exposure",
                "fills",
                "equity_curve",
                "unresolved_inventory",
                "settled_inventory",
                "settlement_cash",
                "settlement_realized_pnl",
                "unfilled_orders",
                "execution_classification",
                "provenance",
                "assumptions",
                "settlements",
            )
        }

        def ensure_exact_result() -> None:
            if type(self) is not backtest_result_type:
                raise mapping_error_type(
                    "result runtime class changed during constructor validation"
                )
            for name, expected in pinned_result_fields.items():
                descriptor = result_slot_descriptor_map[name]
                if backtest_result_type.__dict__.get(name) is not descriptor:
                    raise mapping_error_type(
                        f"result {name} descriptor changed during constructor validation"
                    )
                current = descriptor.__get__(self, backtest_result_type)
                if current is not expected:
                    raise mapping_error_type(
                        f"result {name} changed during constructor validation"
                    )

        def set_result_field(name: str, value) -> None:
            # Keep the pin synchronized only for the constructor's own
            # normalization writes; caller-driven replacement remains rejected.
            result_slot_descriptor_map[name].__set__(self, value)
            pinned_result_fields[name] = value

        for name in ("experiment_id", "strategy_version", "dataset_id"):
            _validate_evidence_text(getattr(self, name), name)
            # Evidence validation is a caller-controlled seam. Recheck before
            # the next dynamic field read can dispatch through a hostile class.
            ensure_exact_result()

        decimal_fields = (
            "initial_cash", "ending_cash", "ending_equity", "net_return",
            "realized_pnl", "unrealized_pnl", "settlement_cash",
            "settlement_realized_pnl", "max_drawdown", "turnover",
            "total_fees", "total_slippage_cost", "maximum_exposure",
            "average_exposure",
        )
        for name in decimal_fields:
            validator = _decimal if name == "initial_cash" else _derived_decimal
            validator(getattr(self, name), f"result {name}")
        if self.initial_cash <= zero_value:
            raise mapping_error_type("result initial_cash must be greater than zero")
        for name in (
            "ending_cash", "ending_equity", "settlement_cash", "turnover", "total_fees",
            "total_slippage_cost", "maximum_exposure", "average_exposure",
        ):
            if getattr(self, name) < zero_value:
                raise mapping_error_type(f"result {name} cannot be negative")
        if not zero_value <= self.max_drawdown <= one_value:
            raise mapping_error_type("result max_drawdown must be between zero and one")
        if self.average_exposure > self.maximum_exposure:
            raise mapping_error_type("result average_exposure cannot exceed maximum_exposure")
        if type(self.accounting_reconciled) is not bool or not self.accounting_reconciled:
            raise mapping_error_type("result accounting_reconciled must be true")
        if type(self.execution_classification) is not str or self.execution_classification not in {
            "mark_based_exploratory", "executable_quote_backed",
            "executable_quote_backed_with_unfilled_orders",
        }:
            raise mapping_error_type("result execution_classification is unsupported")

        # Prefer the more specific ledger reconciliations below before the
        # aggregate equity identity, so tampering is reported at its source.
        expected_return = self.ending_equity / self.initial_cash - one_value
        if self.net_return != expected_return:
            raise mapping_error_type("result net_return does not match ending_equity and initial_cash")

        curve = _bounded_equity_curve_snapshot(
            self.equity_curve,
            max_items=2 * research_observation_limit + 1,
            max_text_chars=equity_curve_text_limit,
            error_type=mapping_error_type,
            zero_value=zero_value,
        )
        ensure_exact_result()
        if not curve:
            raise mapping_error_type("equity_curve must not be empty")
        normalized_curve = []
        previous_timestamp = None
        # Include the JSON array brackets, object keys/quotes and row separators.
        curve_text_chars = 2
        peak = self.initial_cash
        expected_drawdown = zero_value
        for point in curve:
            if len(point) != 2:
                raise mapping_error_type("equity_curve entries must be timestamp/equity pairs")
            timestamp, equity = point
            _aware(timestamp, "equity_curve timestamp")
            ensure_exact_result()
            # ZoneInfo datetimes sharing one timezone object compare by wall
            # time and ignore fold during a DST rollback. Canonicalize every
            # validated instant before chronology checks and persistence.
            timestamp = _utc_instant(timestamp)
            ensure_exact_result()
            _derived_decimal(equity, "equity_curve equity", minimum=zero_value)
            if previous_timestamp is not None and timestamp <= previous_timestamp:
                raise mapping_error_type("equity_curve timestamps must be strictly increasing")
            previous_timestamp = timestamp
            normalized_curve.append((timestamp, equity))
            if len(normalized_curve) > 1:
                curve_text_chars += 1  # comma between JSON array elements
            curve_text_chars += (
                _BACKTEST_EQUITY_CURVE_JSON_ROW_OVERHEAD
                + len(timestamp.isoformat()) + len(str(equity))
            )
            if curve_text_chars > equity_curve_text_limit:
                raise mapping_error_type(
                    "equity_curve exceeds supported serialized text budget "
                    f"({equity_curve_text_limit} characters)"
                )
            peak = max(peak, equity)
            if peak > zero_value:
                expected_drawdown = max(expected_drawdown, (peak - equity) / peak)
        curve = tuple(normalized_curve)
        if curve[-1][1] != self.ending_equity:
            raise mapping_error_type("equity_curve final value must equal ending_equity")
        if self.max_drawdown != expected_drawdown:
            raise mapping_error_type("result max_drawdown does not match equity_curve")

        # One aggregate budget covers all text retained by this result:
        # mapping keys/values and per-record fill, quote and settlement identities.
        # Per-field byte limits alone still permit a million 4 KiB identities.
        mapping_text_budget = [0]

        def account_result_text(value: str, field: str) -> None:
            if type(value) is not str:
                raise mapping_error_type(f"{field} must be an exact string")
            mapping_text_budget[0] += len(value)
            if mapping_text_budget[0] > mapping_text_limit:
                raise mapping_error_type(
                    f"{field} exceeds supported result text budget "
                    f"({mapping_text_limit} characters)"
                )

        def freeze_string_mapping(value: Mapping[str, str], field: str):
            snapshot = {}
            entries = _bounded_mapping_snapshot(
                value, field, aggregate_text_budget=mapping_text_budget,
                max_items=mapping_item_limit, max_text_chars=mapping_text_limit,
                error_type=mapping_error_type,
            )
            ensure_exact_result()
            for key, item in entries:
                if type(item) is not str:
                    raise mapping_error_type(f"{field} must contain only string keys and values")
                snapshot[key] = item
            return MappingProxyType(snapshot)

        def freeze_decimal_mapping(value: Mapping[str, Decimal], field: str):
            snapshot = {}
            entries = _bounded_mapping_snapshot(
                value, field, aggregate_text_budget=mapping_text_budget,
                max_items=mapping_item_limit, max_text_chars=mapping_text_limit,
                error_type=mapping_error_type,
            )
            ensure_exact_result()
            for key, item in entries:
                if (type(item) is not Decimal or not item.is_finite()
                        or item < zero_value):
                    raise mapping_error_type(
                        f"{field} must contain string keys and nonnegative finite Decimal values"
                    )
                snapshot[key] = item
            return MappingProxyType(snapshot)

        supplied_fills = _bounded_input_snapshot(
            self.fills,
            "fills",
            max_items=mapping_item_limit,
            error_type=mapping_error_type,
        )
        ensure_exact_result()
        fill_snapshots = []
        for fill in supplied_fills:
            if type(fill) is not backtest_fill_type:
                raise mapping_error_type("fills must contain only BacktestFill values")
            # Pin reads to the defining slots: the exact-type check above
            # is not atomic with Python attribute lookup, and a concurrent
            # __class__ replacement could otherwise dispatch hostile getters.
            try:
                fill_values = tuple(
                    descriptor.__get__(fill, backtest_fill_type)
                    for _name, descriptor in fill_slot_descriptors
                )
            except Exception:
                raise mapping_error_type(
                    "fill fields do not satisfy the immutable result schema"
                ) from None
            if type(fill) is not backtest_fill_type:
                raise mapping_error_type(
                    "fill runtime class changed during result validation"
                )
            # The captured descriptors make the evidence reads safe, but the
            # dataclass constructor below assigns through the class attributes.
            # Reject a class-level replacement before that constructor can
            # dispatch to a hostile property setter or __post_init__ getter.
            if any(
                backtest_fill_type.__dict__.get(name) is not descriptor
                for name, descriptor in fill_slot_descriptors
            ):
                raise mapping_error_type(
                    "fill slot descriptors changed during result validation"
                )
            (
                timestamp, market_id, token_id, side, quantity, price, fee,
                slippage_cost, notional, realized_pnl, execution_basis,
                execution_quote,
            ) = fill_values
            if not _trusted_aware_datetime(timestamp):
                raise mapping_error_type("fill timestamp must be timezone-aware")
            # BacktestFill reconstruction below performs bounded UTF-8 identity
            # validation before any whitespace scan or copy. Do not call strip()
            # on these untrusted, potentially mutated frozen-dataclass fields.
            if any(type(value) is not Decimal or not value.is_finite()
                   for value in (quantity, price, fee, slippage_cost, notional, realized_pnl)):
                raise mapping_error_type("fill numeric fields must be finite Decimals")
            validated_fill = backtest_fill_type(
                timestamp=timestamp, market_id=market_id, token_id=token_id,
                side=side, quantity=quantity, price=price, fee=fee,
                slippage_cost=slippage_cost, notional=notional,
                realized_pnl=realized_pnl, execution_basis=execution_basis,
                execution_quote=execution_quote,
            )
            ensure_exact_result()
            account_result_text(validated_fill.market_id, "fills")
            account_result_text(validated_fill.token_id, "fills")
            if validated_fill.execution_quote is not None:
                for field in ("market_id", "token_id", "source", "source_hash"):
                    account_result_text(
                        getattr(validated_fill.execution_quote, field),
                        "fill execution_quote",
                    )
            fill_snapshots.append(validated_fill)
        set_result_field("fills", tuple(fill_snapshots))
        assumptions_snapshot = freeze_string_mapping(self.assumptions, "assumptions")
        ensure_exact_result()
        try:
            fee_rate = Decimal(assumptions_snapshot["fee_rate"])
            max_quote_age_seconds = Decimal(assumptions_snapshot["max_quote_age_seconds"])
        except (KeyError, TypeError, ValueError, InvalidOperation):
            raise mapping_error_type("result assumptions lack valid fee and quote-age parameters") from None
        if (not fee_rate.is_finite() or not zero_value <= fee_rate < one_value
                or not max_quote_age_seconds.is_finite() or max_quote_age_seconds < zero_value):
            raise mapping_error_type("result fee and quote-age assumptions are outside supported bounds")
        for fill in fill_snapshots:
            if fill.fee != fill.notional * fee_rate:
                # The assumptions mapping above is caller-controlled and may
                # rebind the module-level exception class during iteration.
                raise mapping_error_type(
                    "fill fee does not match the recorded fee-rate assumption"
                )
            quote = fill.execution_quote
            if quote is not None:
                quote_age_seconds = Decimal(str((fill.timestamp - quote.observed_at).total_seconds()))
                if quote_age_seconds < zero_value or quote_age_seconds > max_quote_age_seconds:
                    raise mapping_error_type("fill executable quote exceeds configured max age")
        supplied_settlements = _bounded_input_snapshot(
            self.settlements, "settlements",
            max_items=research_observation_limit,
            error_type=mapping_error_type,
        )
        ensure_exact_result()
        settlement_snapshots = []
        for settlement in supplied_settlements:
            if type(settlement) is not backtest_settlement_type:
                raise mapping_error_type("settlements must contain only BacktestSettlement values")
            try:
                settlement_values = tuple(
                    descriptor.__get__(settlement, backtest_settlement_type)
                    for _name, descriptor in settlement_slot_descriptors
                )
            except Exception:
                raise mapping_error_type(
                    "settlement fields do not satisfy the immutable result schema"
                ) from None
            if type(settlement) is not backtest_settlement_type:
                raise mapping_error_type(
                    "settlement runtime class changed during result validation"
                )
            # As with fills, descriptor-pinned reads do not make the generated
            # dataclass constructor safe if a class slot was replaced meanwhile.
            if any(
                backtest_settlement_type.__dict__.get(name) is not descriptor
                for name, descriptor in settlement_slot_descriptors
            ):
                raise mapping_error_type(
                    "settlement slot descriptors changed during result validation"
                )
            validated_settlement = backtest_settlement_type(*settlement_values)
            ensure_exact_result()
            for field in ("market_id", "token_id", "resolution_id", "source", "source_hash"):
                account_result_text(getattr(validated_settlement, field), "settlements")
            settlement_snapshots.append(validated_settlement)
        settlement_snapshots.sort(key=lambda item: (item.settled_at, item.token_id))
        set_result_field("settlements", tuple(settlement_snapshots))
        if tuple(sorted(fill_snapshots, key=lambda fill: fill.timestamp)) != tuple(fill_snapshots):
            raise mapping_error_type("fills must be chronologically ordered")

        # A timestamp is the only persisted ordering key for fills. Two fills
        # for one token at the same instant have no independently verifiable
        # execution order, so FIFO reconstruction could depend on tuple order.
        # The engine emits at most one aggregate fill per token per decision
        # timestamp; reject ambiguous persisted or caller-constructed ledgers.
        fill_events: set[tuple[str, datetime]] = set()
        for fill in fill_snapshots:
            event_key = (fill.token_id, fill.timestamp)
            if event_key in fill_events:
                raise mapping_error_type(
                    "multiple fills for the same token at one timestamp are ambiguous"
                )
            fill_events.add(event_key)

        unresolved_inventory = freeze_decimal_mapping(
            self.unresolved_inventory, "unresolved_inventory"
        )
        ensure_exact_result()
        settled_inventory = freeze_decimal_mapping(
            self.settled_inventory, "settled_inventory"
        )
        ensure_exact_result()
        token_markets: dict[str, str] = {}
        for fill in fill_snapshots:
            previous_market = token_markets.setdefault(fill.token_id, fill.market_id)
            if previous_market != fill.market_id:
                raise mapping_error_type(
                    "fill token_id is reused across different markets"
                )

        curve_timestamps = {point[0] for point in curve}
        settlement_by_token: dict[str, BacktestSettlement] = {}
        for settlement in settlement_snapshots:
            if settlement.token_id in settlement_by_token:
                raise mapping_error_type("duplicate token settlement evidence")
            previous_market = token_markets.get(settlement.token_id)
            if previous_market is not None and previous_market != settlement.market_id:
                raise mapping_error_type("settlement token identity conflicts with fills")
            if settlement.settled_at not in curve_timestamps:
                raise mapping_error_type("settlement timestamps must be represented in equity_curve")
            settlement_by_token[settlement.token_id] = settlement

        # Replay fills and settlement evidence together. Resolution locks take
        # effect at resolved_at, while cash/inventory settlement occurs only
        # when the resolution becomes available. This preserves the engine's
        # no-lookahead boundary and makes FIFO cost basis independently auditable.
        ledger_events = []
        for settlement in settlement_snapshots:
            ledger_events.append((settlement.resolved_at, 0, settlement.token_id, "lock", settlement))
            ledger_events.append((settlement.settled_at, 1, settlement.token_id, "settle", settlement))
        for fill in fill_snapshots:
            ledger_events.append((fill.timestamp, 2, fill.token_id, "fill", fill))

        fifo_lots: dict[str, list[list[Decimal]]] = {}
        locked_tokens: set[str] = set()
        settled_tokens: set[str] = set()
        evidenced_settled_inventory: dict[str, Decimal] = {}
        settlement_cash_from_evidence = zero_value
        settlement_realized_from_evidence = zero_value

        for _, _, token_id, event_type, record in sorted(
            ledger_events, key=lambda event: (event[0], event[1], event[2])
        ):
            if event_type == "lock":
                locked_tokens.add(token_id)
                continue
            if event_type == "settle":
                if token_id in settled_tokens:
                    raise mapping_error_type("duplicate token settlement evidence")
                token_lots = fifo_lots.get(token_id, [])
                expected_quantity = sum((quantity for quantity, _ in token_lots), zero_value)
                expected_cost_basis = sum(
                    (quantity * price for quantity, price in token_lots), zero_value
                )
                if record.quantity != expected_quantity:
                    raise mapping_error_type("settlement quantity does not match FIFO inventory")
                if record.cost_basis != expected_cost_basis:
                    raise mapping_error_type("settlement cost_basis does not match FIFO inventory")
                if expected_quantity > zero_value:
                    evidenced_settled_inventory[token_id] = expected_quantity
                settlement_cash_from_evidence += record.settlement_cash
                settlement_realized_from_evidence += record.realized_pnl
                fifo_lots[token_id] = []
                settled_tokens.add(token_id)
                continue

            fill = record
            if token_id in locked_tokens or token_id in settled_tokens:
                raise mapping_error_type("fill occurs at or after the token resolution time")
            token_lots = fifo_lots.setdefault(token_id, [])
            if fill.side == "buy":
                token_lots.append([fill.quantity, fill.price])
                continue
            remaining = fill.quantity
            realized_from_lots = zero_value
            remaining_lots: list[list[Decimal]] = []
            for lot_quantity, lot_price in token_lots:
                consumed = min(lot_quantity, remaining)
                if consumed > zero_value:
                    realized_from_lots += consumed * (fill.price - lot_price)
                    remaining -= consumed
                if lot_quantity > consumed:
                    remaining_lots.append([lot_quantity - consumed, lot_price])
            if remaining != zero_value:
                raise mapping_error_type("sell fill exceeds prior FIFO inventory")
            if fill.realized_pnl != realized_from_lots:
                raise mapping_error_type("fill realized_pnl does not match FIFO lot accounting")
            fifo_lots[token_id] = remaining_lots

        # Check the terminal-event lock before requiring fill timestamps
        # to appear in the visible curve: a forged post-resolution fill must
        # fail for its actual safety violation, not a secondary curve mismatch.
        if any(fill.timestamp not in curve_timestamps for fill in fill_snapshots):
            raise mapping_error_type("fill timestamps must be represented in equity_curve")

        if self.settlement_cash != settlement_cash_from_evidence:
            raise mapping_error_type("result settlement_cash does not match settlement evidence")
        if self.settlement_realized_pnl != settlement_realized_from_evidence:
            raise mapping_error_type("result settlement_realized_pnl does not match settlement evidence")

        def positive_entries(values: Mapping[str, Decimal]) -> dict[str, Decimal]:
            return {key: value for key, value in values.items() if value > zero_value}

        expected_unresolved = {
            token_id: sum((quantity for quantity, _ in token_lots), zero_value)
            for token_id, token_lots in fifo_lots.items()
            if sum((quantity for quantity, _ in token_lots), zero_value) > zero_value
        }
        if positive_entries(unresolved_inventory) != expected_unresolved:
            raise mapping_error_type("result unresolved and settled inventory do not reconcile to fill quantities or FIFO lots")
        if positive_entries(settled_inventory) != evidenced_settled_inventory:
            raise mapping_error_type("result settled inventory does not reconcile to settlement evidence; unresolved and settled inventory do not reconcile to fill quantities")

        if sum((fill.fee for fill in fill_snapshots), zero_value) != self.total_fees:
            raise mapping_error_type("result total_fees does not match fills")
        if sum((fill.slippage_cost for fill in fill_snapshots), zero_value) != self.total_slippage_cost:
            raise mapping_error_type("result total_slippage_cost does not match fills")
        if sum((fill.notional for fill in fill_snapshots), zero_value) != self.turnover:
            raise mapping_error_type("result turnover does not match fills")
        if self.ending_cash != (
            self.initial_cash
            + sum((fill.notional if fill.side == "sell" else -fill.notional
                   for fill in fill_snapshots), zero_value)
            - self.total_fees
            + settlement_cash_from_evidence
        ):
            raise mapping_error_type("result ending_cash does not reconcile to fills and settlements")
        if self.realized_pnl != (
            sum((fill.realized_pnl for fill in fill_snapshots), zero_value)
            + settlement_realized_from_evidence
        ):
            raise mapping_error_type("result realized_pnl does not reconcile to fills and settlements")

        reconciliation_difference = (
            self.ending_equity - self.initial_cash
            - (self.realized_pnl + self.unrealized_pnl - self.total_fees)
        )
        if reconciliation_difference != zero_value:
            raise mapping_error_type("result summary accounting does not reconcile")
        # The outer evidence ledgers are caller-owned iterables too. Bound
        # them before freezing individual mappings; tuple(generator) here
        # would otherwise permit an unbounded iterator to exhaust memory.
        supplied_unfilled_orders = _bounded_input_snapshot(
            self.unfilled_orders,
            "unfilled_orders",
            max_items=mapping_item_limit,
            error_type=mapping_error_type,
        )
        ensure_exact_result()
        supplied_provenance = _bounded_input_snapshot(
            self.provenance,
            "provenance",
            max_items=mapping_item_limit,
            error_type=mapping_error_type,
        )
        ensure_exact_result()
        set_result_field("equity_curve", curve)
        set_result_field("unresolved_inventory", unresolved_inventory)
        set_result_field("settled_inventory", settled_inventory)
        unfilled_snapshots = tuple(
            freeze_string_mapping(item, "unfilled_orders")
            for item in supplied_unfilled_orders
        )
        ensure_exact_result()
        curve_timestamps = {timestamp.isoformat() for timestamp, _ in curve}
        for record in unfilled_snapshots:
            _validate_unfilled_order_evidence(
                record, curve_timestamps, max_quote_age_seconds,
                error_type=mapping_error_type,
                zero_value=zero_value,
                one_value=one_value,
            )
            ensure_exact_result()
        set_result_field("unfilled_orders", unfilled_snapshots)
        all_fills_quote_backed = bool(fill_snapshots) and all(
            fill.execution_quote is not None for fill in fill_snapshots
        )
        expected_execution_classification = (
            "executable_quote_backed_with_unfilled_orders"
            if all_fills_quote_backed and supplied_unfilled_orders
            else "executable_quote_backed"
            if all_fills_quote_backed
            else "mark_based_exploratory"
        )
        if self.execution_classification != expected_execution_classification:
            raise mapping_error_type(
                "result execution_classification does not match fill and unfilled-order evidence"
            )
        provenance_snapshots = tuple(
            freeze_string_mapping(item, "provenance")
            for item in supplied_provenance
        )
        ensure_exact_result()
        provenance_pairs = {
            (item.get("source"), item.get("source_hash"))
            for item in provenance_snapshots
        }
        if any(
            (settlement.source, settlement.source_hash) not in provenance_pairs
            for settlement in settlement_snapshots
        ):
            raise mapping_error_type(
                "settlement provenance does not match result provenance ledger"
            )
        resolution_provenance = {
            (
                item.get("source"), item.get("source_hash"), item.get("market_id"),
                item.get("token_id"), item.get("resolution_id"), item.get("resolved_at"),
                item.get("available_at"), item.get("payout_per_token"),
            )
            for item in provenance_snapshots
            if item.get("record_type") == "resolution"
        }
        if any(
            (
                settlement.source, settlement.source_hash, settlement.market_id,
                settlement.token_id, settlement.resolution_id,
                settlement.resolved_at.isoformat(), settlement.available_at.isoformat(),
                str(settlement.payout_per_token),
            ) not in resolution_provenance
            for settlement in settlement_snapshots
        ):
            raise mapping_error_type(
                "settlement resolution identity does not match result provenance ledger"
            )
        quote_provenance = {
            (
                item.get("source"), item.get("source_hash"), item.get("market_id"),
                item.get("token_id"), item.get("observed_at"), item.get("available_at"),
                item.get("bid"), item.get("ask"), item.get("bid_size"), item.get("ask_size"),
            )
            for item in provenance_snapshots
            if item.get("record_type") == "execution_quote"
        }
        for fill in fill_snapshots:
            quote = fill.execution_quote
            if quote is not None and (
                quote.source, quote.source_hash, quote.market_id, quote.token_id,
                quote.observed_at.isoformat(), quote.available_at.isoformat(),
                str(quote.bid), str(quote.ask), str(quote.bid_size), str(quote.ask_size),
            ) not in quote_provenance:
                raise mapping_error_type("fill executable quote is missing or differs from result provenance")
        for record in unfilled_snapshots:
            if record["reason"] in {"zero_visible_depth", "insufficient_visible_depth", "partially_filled"}:
                quote_identity = (
                    record["quote_source"], record["quote_source_hash"],
                    record["quote_market_id"], record["token_id"],
                    record["quote_observed_at"], record["quote_available_at"],
                    record["quote_bid"], record["quote_ask"],
                    record["quote_bid_size"], record["quote_ask_size"],
                )
                if quote_identity not in quote_provenance:
                    raise mapping_error_type(
                        "unfilled-order executable quote is missing or differs from result provenance"
                    )
        ensure_exact_result()
        set_result_field("provenance", provenance_snapshots)
        set_result_field("assumptions", assumptions_snapshot)
        set_result_field("settlements", tuple(settlement_snapshots))

    experiment_id: str
    strategy_version: str
    dataset_id: str
    initial_cash: Decimal
    ending_cash: Decimal
    ending_equity: Decimal
    net_return: Decimal
    realized_pnl: Decimal
    unrealized_pnl: Decimal
    accounting_reconciled: bool
    max_drawdown: Decimal
    turnover: Decimal
    total_fees: Decimal
    total_slippage_cost: Decimal
    maximum_exposure: Decimal
    average_exposure: Decimal
    fills: tuple[BacktestFill, ...]
    equity_curve: tuple[tuple[datetime, Decimal], ...]
    unresolved_inventory: Mapping[str, Decimal]
    settled_inventory: Mapping[str, Decimal]
    settlement_cash: Decimal
    settlement_realized_pnl: Decimal
    unfilled_orders: tuple[Mapping[str, str], ...]
    execution_classification: str
    provenance: tuple[Mapping[str, str], ...]
    assumptions: Mapping[str, str]
    settlements: tuple[BacktestSettlement, ...] = ()

    def _validated_snapshot(self) -> "BacktestResult":
        """Reconstruct the complete immutable result before serialization.

        Frozen dataclasses can still be altered with object.__setattr__ after
        construction. Serialization is a trust boundary: do not let mutated
        summary fields or evidence containers bypass the accounting checks
        performed by __post_init__.
        """
        if type(self) is not BacktestResult:
            raise BacktestError("result must be an exact BacktestResult instance")

        # Pin every field to the defining dataclass's slot descriptor immediately
        # after the exact-type guard. Frozen slotted instances can be reassigned
        # to layout-compatible subclasses with object.__setattr__; subsequent
        # reads through self/getattr would then dispatch to hostile overrides.
        try:
            # Use the import-time descriptor registry, not a mutable class
            # dictionary lookup. Serialization is also a trust boundary: a
            # class-level property replacement must never receive a slot read.
            result_slot_descriptors = _BACKTEST_RESULT_SLOT_DESCRIPTORS
            if any(
                BacktestResult.__dict__.get(name) is not descriptor
                for name, descriptor in result_slot_descriptors
            ):
                raise BacktestError("result slot descriptors changed before serialization")
            values = tuple(
                descriptor.__get__(self, BacktestResult)
                for _name, descriptor in result_slot_descriptors
            )
            if any(
                BacktestResult.__dict__.get(name) is not descriptor
                for name, descriptor in result_slot_descriptors
            ):
                raise BacktestError("result slot descriptors changed during serialization")
        except Exception:
            raise BacktestError(
                "result fields violate the immutable backtest result contract"
            ) from None
        fields = dict(zip(
            (
                "experiment_id",
                "strategy_version",
                "dataset_id",
                "initial_cash",
                "ending_cash",
                "ending_equity",
                "net_return",
                "realized_pnl",
                "unrealized_pnl",
                "accounting_reconciled",
                "max_drawdown",
                "turnover",
                "total_fees",
                "total_slippage_cost",
                "maximum_exposure",
                "average_exposure",
                "fills",
                "equity_curve",
                "unresolved_inventory",
                "settled_inventory",
                "settlement_cash",
                "settlement_realized_pnl",
                "unfilled_orders",
                "execution_classification",
                "provenance",
                "assumptions",
                "settlements"
            ),
            values,
        ))

        # Validate container types before reconstructing anything. Calling
        # tuple(), dict(), or iter() on a caller-replaced frozen field could
        # execute an overridden method before the constructor gets a chance
        # to reject the corrupted evidence.
        tuple_fields = (
            "fills", "equity_curve", "settlements", "unfilled_orders", "provenance",
        )
        if any(type(fields[name]) is not tuple for name in tuple_fields):
            raise BacktestError("result collections must remain immutable built-in tuples")
        if any(type(point) is not tuple or len(point) != 2 for point in fields["equity_curve"]):
            raise BacktestError(
                "result equity_curve must contain immutable timestamp/equity pairs"
            )
        if any(type(fill) is not BacktestFill for fill in fields["fills"]):
            raise BacktestError("result fills must contain only BacktestFill values")
        if any(type(item) is not BacktestSettlement for item in fields["settlements"]):
            raise BacktestError("result settlements must contain only BacktestSettlement values")

        mapping_proxy_type = type(MappingProxyType({}))

        def has_builtin_mapping_backing(value) -> bool:
            if type(value) is not mapping_proxy_type:
                return False
            # MappingProxyType can wrap a dict subclass whose keys()/iteration
            # methods are caller-controlled. Inspect its direct referent before
            # passing it to dict() in the constructor.
            referents = gc.get_referents(value)
            return len(referents) == 1 and type(referents[0]) is dict

        for name in ("unresolved_inventory", "settled_inventory", "assumptions"):
            if not has_builtin_mapping_backing(fields[name]):
                raise BacktestError(
                    f"result {name} must remain an immutable mapping snapshot"
                )
        for name in ("unfilled_orders", "provenance"):
            if any(not has_builtin_mapping_backing(item) for item in fields[name]):
                raise BacktestError(
                    f"result {name} entries must remain immutable mapping snapshots"
                )

        try:
            return BacktestResult(**fields)
        except BacktestError:
            raise
        except Exception:
            raise BacktestError(
                "result fields violate the immutable backtest result contract"
            ) from None

    def as_dict(self) -> dict:
        """Serialize only a freshly reconstructed, fully validated snapshot."""
        snapshot = BacktestResult._validated_snapshot(self)
        return BacktestResult._as_dict_validated(snapshot)

    def _as_dict_validated(self) -> dict:
        return {
            "schema_version": 4,
            "experiment_id": self.experiment_id,
            "strategy_version": self.strategy_version,
            "dataset_id": self.dataset_id,
            "initial_cash": str(self.initial_cash),
            "ending_cash": str(self.ending_cash),
            "ending_equity": str(self.ending_equity),
            "net_return": str(self.net_return),
            "realized_pnl": str(self.realized_pnl),
            "unrealized_pnl": str(self.unrealized_pnl),
            "accounting_reconciled": self.accounting_reconciled,
            "max_drawdown": str(self.max_drawdown),
            "turnover": str(self.turnover),
            "total_fees": str(self.total_fees),
            "total_slippage_cost": str(self.total_slippage_cost),
            "maximum_exposure": str(self.maximum_exposure),
            "average_exposure": str(self.average_exposure),
            "fills": [fill.as_dict() for fill in self.fills],
            "equity_curve": [
                {"timestamp": stamp.isoformat(), "equity": str(value)}
                for stamp, value in self.equity_curve
            ],
            "unresolved_inventory": {k: str(v) for k, v in sorted(self.unresolved_inventory.items())},
            "settled_inventory": {k: str(v) for k, v in sorted(self.settled_inventory.items())},
            "settlement_cash": str(self.settlement_cash),
            "settlement_realized_pnl": str(self.settlement_realized_pnl),
            "settlements": [item.as_dict() for item in self.settlements],
            "unfilled_orders": [dict(item) for item in self.unfilled_orders],
            "execution_classification": self.execution_classification,
            "provenance": [dict(item) for item in self.provenance],
            "assumptions": dict(sorted(self.assumptions.items())),
        }

    def to_json(self) -> str:
        """Canonical deterministic JSON; contains no wall-clock/run-generated fields."""
        return json.dumps(
            BacktestResult.as_dict(self),
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )


# Immutable references to every BacktestResult slot descriptor. The constructor
# verifies the class still exposes these exact descriptors after each caller-owned
# callback, then reads/writes through the captured objects rather than a mutable
# class-dictionary lookup.
_BACKTEST_RESULT_SLOT_DESCRIPTORS = tuple(
    (name, BacktestResult.__dict__[name])
    for name in (
        "experiment_id",
        "strategy_version",
        "dataset_id",
        "initial_cash",
        "ending_cash",
        "ending_equity",
        "net_return",
        "realized_pnl",
        "unrealized_pnl",
        "accounting_reconciled",
        "max_drawdown",
        "turnover",
        "total_fees",
        "total_slippage_cost",
        "maximum_exposure",
        "average_exposure",
        "fills",
        "equity_curve",
        "unresolved_inventory",
        "settled_inventory",
        "settlement_cash",
        "settlement_realized_pnl",
        "unfilled_orders",
        "execution_classification",
        "provenance",
        "assumptions",
        "settlements",
    )
)


@_financial_precision
def run_backtest(
    *,
    manifest,
    observations: Sequence[HistoricalObservation],
    strategy: TargetQuantityStrategy,
    config: BacktestConfig,
    quotes: Sequence[ExecutionQuote] = (),
    resolutions: Sequence[Resolution] = (),
) -> BacktestResult:
    """Run a deterministic long-only simulation on validated caller data.

    Decisions occur only when new observations become available. At a shared
    timestamp, resolutions are applied before strategy decisions. The strategy
    receives only rows observed and available by that timestamp. The
    simulation is bounded by manifest.oos_end; resolution payouts disclosed
    after the OOS horizon are not credited to that OOS result. Missing
    executable quotes either fail closed (require_executable=True) or use
    clearly classified chart-mark execution with configured slippage.
    """
    global _FINANCIAL_PRECISION
    # Strategy implementations are untrusted callbacks. Pin the aggregate
    # materialization ceiling, derived-value precision budget and error type
    # before any caller-controlled validation or strategy code can mutate
    # module-level bindings.
    financial_precision = _FINANCIAL_PRECISION
    max_callback_observations = MAX_BACKTEST_CALLBACK_OBSERVATIONS
    backtest_error_type = BacktestError
    zero_value = _ZERO
    one_value = _ONE

    # Revalidate caller-supplied configuration at the simulation boundary.
    # Frozen dataclasses can be reconstructed from persistence or deliberately
    # mutated with object.__setattr__, bypassing __post_init__.
    if type(config) is not BacktestConfig:
        raise BacktestError("config must be a BacktestConfig instance")
    try:
        # Pin fields to the defining dataclass's slot descriptors immediately
        # after the exact-type guard. A compatible runtime-class reassignment
        # must not redirect configuration reads through hostile subclass
        # __getattribute__ implementations.
        config_values = tuple(
            BacktestConfig.__dict__[name].__get__(config, BacktestConfig)
            for name in (
                "initial_cash", "fee_rate", "slippage_rate", "max_quote_age",
                "insufficient_liquidity_policy", "require_executable",
            )
        )
        config = BacktestConfig(*config_values)
    except BacktestError:
        raise
    except Exception:
        raise BacktestError("config fields must satisfy BacktestConfig validation") from None

    try:
        manifest = validate_manifest(manifest)
    except ResearchValidationError as exc:
        raise BacktestError(str(exc)) from exc
    rows = _bounded_input_snapshot(observations, "observations")
    if not rows:
        raise BacktestError("observations are empty")
    decision_cutoff = manifest.decision_cutoff
    embargo_end = decision_cutoff + manifest.embargo
    try:
        rows = validate_observations(rows, dataset_as_of=manifest.oos_end)
    except ResearchValidationError as exc:
        raise BacktestError(str(exc)) from exc
    if any(row.observed_at < manifest.oos_start for row in rows):
        raise BacktestError("observation observed_at precedes manifest.oos_start")
    if any(row.observed_at < embargo_end for row in rows):
        raise BacktestError("observation observed_at precedes manifest embargo end")

    token_identity: dict[str, str] = {}
    for row in rows:
        if row.resolved:
            raise BacktestError("resolved observations cannot be used as pre-resolution marks")
        previous_market = token_identity.setdefault(row.token_id, row.market_id)
        if previous_market != row.market_id:
            raise BacktestError("token_id is reused across different markets")

    # Re-run constructor validation at the trust boundary. Frozen dataclasses
    # can still be reconstructed from untrusted persistence or deliberately
    # mutated with object.__setattr__; constructor-time checks alone are not a
    # durable guarantee that supplied execution evidence is valid.
    quote_rows_list = []
    for quote in _bounded_input_snapshot(quotes, "execution quotes"):
        if type(quote) is not ExecutionQuote:
            raise BacktestError("execution quotes must be exact ExecutionQuote instances")
        quote_rows_list.append(ExecutionQuote._validated_copy(quote))
    quote_rows = tuple(quote_rows_list)
    for quote in quote_rows:
        if quote.observed_at < manifest.oos_start:
            raise BacktestError("execution quote observed_at precedes manifest.oos_start")
        if quote.observed_at < embargo_end:
            raise BacktestError("execution quote observed_at precedes manifest embargo end")
        if quote.available_at > manifest.oos_end:
            raise BacktestError("execution quote available_at exceeds manifest.oos_end")
    quote_snapshots: dict[tuple[str, datetime], tuple[Decimal, Decimal, Decimal, Decimal]] = {}
    for quote in quote_rows:
        if quote.token_id not in token_identity or token_identity[quote.token_id] != quote.market_id:
            raise BacktestError("execution quote has an unknown or conflicting token identity")
        event_key = (quote.token_id, quote.observed_at)
        snapshot = (quote.bid, quote.ask, quote.bid_size, quote.ask_size)
        previous = quote_snapshots.setdefault(event_key, snapshot)
        if previous != snapshot:
            raise BacktestError(
                "conflicting execution quotes share token_id and observed_at"
            )
    quote_rows = tuple(sorted(
        quote_rows,
        key=lambda q: (q.token_id, q.observed_at, q.available_at, q.source_hash),
    ))

    resolution_rows_list = []
    for item in _bounded_input_snapshot(resolutions, "resolutions"):
        if type(item) is not Resolution:
            raise BacktestError("resolutions must be exact Resolution instances")
        resolution_rows_list.append(Resolution._validated_copy(item))
    resolution_rows = tuple(resolution_rows_list)
    resolved_ids: set[str] = set()
    for item in resolution_rows:
        if item.token_id not in token_identity or token_identity[item.token_id] != item.market_id:
            raise BacktestError("resolution has an unknown or conflicting token identity")
        if item.token_id in resolved_ids:
            raise BacktestError("duplicate token resolution")
        resolved_ids.add(item.token_id)
    resolution_rows = tuple(sorted(
        resolution_rows, key=lambda r: (r.available_at, r.resolved_at, r.token_id)
    ))
    resolution_by_token = {item.token_id: item for item in resolution_rows}

    # Index once by event time instead of rescanning every input at every
    # timeline point. The previous loop was O((N + R) × T).
    rows_by_available_at: dict[datetime, list[HistoricalObservation]] = {}
    for row in rows:
        rows_by_available_at.setdefault(row.available_at, []).append(row)
    resolutions_by_resolved_at: dict[datetime, list[Resolution]] = {}
    resolutions_by_available_at: dict[datetime, list[Resolution]] = {}
    for item in resolution_rows:
        resolutions_by_resolved_at.setdefault(item.resolved_at, []).append(item)
        resolutions_by_available_at.setdefault(item.available_at, []).append(item)

    for row in rows:
        resolution = resolution_by_token.get(row.token_id)
        if resolution is not None and row.observed_at >= resolution.resolved_at:
            raise BacktestError("observation observed_at must precede resolved_at")
    for quote in quote_rows:
        resolution = resolution_by_token.get(quote.token_id)
        if resolution is not None and quote.observed_at >= resolution.resolved_at:
            raise BacktestError("execution quote observed_at must precede resolved_at")

    # Resolution event times are retained internally as execution locks,
    # but only publicly available events may create observable result timestamps.
    visible_timeline = (
        set(rows_by_available_at)
        | set(resolutions_by_available_at)
        | {manifest.oos_end}
    )
    timeline = sorted(
        timestamp for timestamp in (
            set(rows_by_available_at)
            | set(resolutions_by_resolved_at)
            | set(resolutions_by_available_at)
            | {manifest.oos_end}
        )
        if timestamp <= manifest.oos_end
    )
    # Quotes are consumed in availability order; keep the latest eligible
    # observation per token so each fill does not rescan the entire quote set.
    quotes_by_available_at = tuple(sorted(
        quote_rows,
        key=lambda q: (q.available_at, q.token_id, q.observed_at, q.source_hash),
    ))
    quote_cursor = 0
    latest_quote_by_token: dict[str, ExecutionQuote] = {}
    latest: dict[str, HistoricalObservation] = {}
    visible_history_by_token: dict[str, list[HistoricalObservation]] = {}
    visible_history_count = 0
    visible_latest_count = 0
    callback_observation_work = 0
    positions: dict[str, Decimal] = {}
    lots: dict[str, list[tuple[Decimal, Decimal]]] = {}
    cash = config.initial_cash
    realized_total = zero_value
    fees = zero_value
    slippage_total = zero_value
    turnover = zero_value
    fills: list[BacktestFill] = []
    curve: list[tuple[datetime, Decimal]] = []
    unfilled: list[Mapping[str, str]] = []
    settled: dict[str, Decimal] = {}
    settlement_records: list[BacktestSettlement] = []
    settlement_cash_total = zero_value
    settlement_realized_total = zero_value
    resolution_known: set[str] = set()
    trading_locked: set[str] = set()
    exposure_values: list[Decimal] = []
    all_quote_fills = True
    any_fill = False

    def best_quote(token_id: str, timestamp: datetime) -> ExecutionQuote | None:
        quote = latest_quote_by_token.get(token_id)
        if quote is None or timestamp - quote.observed_at > config.max_quote_age:
            return None
        return quote

    def execute(token_id: str, target: Decimal, timestamp: datetime,
                observation: HistoricalObservation) -> None:
        nonlocal cash, realized_total, fees, slippage_total, turnover, any_fill, all_quote_fills
        current = positions.get(token_id, zero_value)
        delta = target - current
        if delta == zero_value:
            return
        if token_id in trading_locked:
            # Preserve the internal terminal-event execution lock, but do not
            # serialize a rejection marker: the resolution is not public yet.
            return
        side = "buy" if delta > zero_value else "sell"
        requested = abs(delta)
        quote = best_quote(token_id, timestamp)
        if quote is not None:
            price = quote.ask if side == "buy" else quote.bid
            depth = quote.ask_size if side == "buy" else quote.bid_size
            basis = "ask_depth" if side == "buy" else "bid_depth"
            quote_evidence = {
                "quote_market_id": quote.market_id,
                "quote_source": quote.source,
                "quote_source_hash": quote.source_hash,
                "quote_observed_at": quote.observed_at.isoformat(),
                "quote_available_at": quote.available_at.isoformat(),
                "quote_bid": str(quote.bid),
                "quote_ask": str(quote.ask),
                "quote_bid_size": str(quote.bid_size),
                "quote_ask_size": str(quote.ask_size),
            }
            if depth <= zero_value:
                unfilled.append({
                    "timestamp": timestamp.isoformat(), "token_id": token_id,
                    "side": side, "reason": "zero_visible_depth", **quote_evidence,
                })
                return
            if requested > depth:
                if config.insufficient_liquidity_policy == "reject":
                    unfilled.append({
                        "timestamp": timestamp.isoformat(), "token_id": token_id,
                        "side": side, "reason": "insufficient_visible_depth",
                        "requested": str(requested), "available": str(depth),
                        **quote_evidence,
                    })
                    return
                unfilled.append({
                    "timestamp": timestamp.isoformat(), "token_id": token_id,
                    "side": side, "reason": "partially_filled",
                    "requested": str(requested), "available": str(depth),
                    **quote_evidence,
                })
                requested = depth
            fill_price = price
            slip_cost = zero_value
        else:
            if config.require_executable:
                raise BacktestExecutionError(
                    f"no fresh side-aware executable quote for {token_id} at {timestamp.isoformat()}"
                )
            fill_price = (
                observation.price * (one_value + config.slippage_rate)
                if side == "buy"
                else observation.price * (one_value - config.slippage_rate)
            )
            if not zero_value <= fill_price <= one_value:
                raise BacktestExecutionError("mark-based slippage produces a price outside [0, 1]")
            basis = "chart_mark_with_slippage"
            slip_cost = requested * abs(fill_price - observation.price)
            all_quote_fills = False

        notional = requested * fill_price
        fee = notional * config.fee_rate
        realized_trade_pnl = zero_value
        if side == "buy":
            debit = notional + fee
            if debit > cash:
                raise BacktestError("buy target exceeds available cash after fees")
            positions[token_id] = current + requested
            lots.setdefault(token_id, []).append((requested, fill_price))
            cash -= debit
            realized_trade_pnl = zero_value
        else:
            if requested > current:
                raise BacktestError("sell target exceeds long inventory; shorting is disabled")
            remaining_to_sell = requested
            remaining_lots: list[tuple[Decimal, Decimal]] = []
            for lot_quantity, lot_price in lots.get(token_id, []):
                consumed = min(lot_quantity, remaining_to_sell)
                realized_trade_pnl += consumed * (fill_price - lot_price)
                remaining_to_sell -= consumed
                if lot_quantity > consumed:
                    remaining_lots.append((lot_quantity - consumed, lot_price))
            if remaining_to_sell != zero_value:
                raise BacktestError("inventory lot ledger does not reconcile to token quantity")
            lots[token_id] = remaining_lots
            realized_total += realized_trade_pnl
            proceeds = notional - fee
            positions[token_id] = current - requested
            cash += proceeds
        fees += fee
        slippage_total += slip_cost
        turnover += notional
        any_fill = True
        fills.append(BacktestFill(
            timestamp, observation.market_id, token_id, side, requested,
            fill_price, fee, slip_cost, notional, realized_trade_pnl, basis,
            execution_quote=quote if basis in {"ask_depth", "bid_depth"} else None,
        ))

    for timestamp in timeline:
        # Advance only quotes that have become public by this decision time.
        while (quote_cursor < len(quotes_by_available_at)
               and quotes_by_available_at[quote_cursor].available_at <= timestamp):
            candidate = quotes_by_available_at[quote_cursor]
            previous_quote = latest_quote_by_token.get(candidate.token_id)
            if previous_quote is None or (
                candidate.observed_at, candidate.available_at, candidate.source_hash
            ) > (
                previous_quote.observed_at, previous_quote.available_at,
                previous_quote.source_hash
            ):
                latest_quote_by_token[candidate.token_id] = candidate
            quote_cursor += 1

        # Enforce the actual terminal time for execution, but do not reveal
        # resolution status to the strategy until the record is available.
        trading_locked.update(
            item.token_id for item in resolutions_by_resolved_at.get(timestamp, ())
        )
        for item in resolutions_by_available_at.get(timestamp, ()):
            resolution_known.add(item.token_id)
            removed_history = visible_history_by_token.pop(item.token_id, ())
            visible_history_count -= len(removed_history)
            if item.token_id in latest:
                visible_latest_count -= 1
            quantity = positions.get(item.token_id, zero_value)
            settlement_lots = lots.get(item.token_id, [])
            settlement_cost_basis = sum(
                (lot_quantity * lot_price for lot_quantity, lot_price in settlement_lots),
                zero_value,
            )
            settlement_cash = quantity * item.payout_per_token
            settlement_pnl = settlement_cash - settlement_cost_basis
            cash += settlement_cash
            settlement_cash_total += settlement_cash
            realized_total += settlement_pnl
            settlement_realized_total += settlement_pnl
            settlement_records.append(BacktestSettlement(
                market_id=item.market_id,
                token_id=item.token_id,
                resolved_at=item.resolved_at,
                available_at=item.available_at,
                settled_at=timestamp,
                payout_per_token=item.payout_per_token,
                quantity=quantity,
                cost_basis=settlement_cost_basis,
                resolution_id=item.resolution_id,
                source=item.source,
                source_hash=item.source_hash,
            ))
            if quantity > zero_value:
                lots[item.token_id] = []
                settled[item.token_id] = settled.get(item.token_id, zero_value) + quantity
                positions[item.token_id] = zero_value

        newly_available = rows_by_available_at.get(timestamp, ())
        active_new_rows = False
        for row in newly_available:
            if row.token_id in resolution_known:
                continue
            previous = latest.get(row.token_id)
            if previous is None:
                latest[row.token_id] = row
                visible_latest_count += 1
            elif (row.observed_at, row.available_at, row.source_hash) > (
                previous.observed_at, previous.available_at, previous.source_hash
            ):
                latest[row.token_id] = row
            visible_history_by_token.setdefault(row.token_id, []).append(row)
            visible_history_count += 1
            active_new_rows = True

        if active_new_rows:
            # Count every observation-shaped materialization before allocating
            # callback snapshots: the flattened history references, detached
            # history objects, and detached latest-by-token objects.
            callback_observation_work += (
                visible_history_count * 2 + visible_latest_count
            )
            if callback_observation_work > max_callback_observations:
                raise backtest_error_type(
                    "aggregate strategy callback materialization exceeds supported observation budget "
                    f"({max_callback_observations})"
                )
            visible_history = tuple(sorted(
                (row for token_rows in visible_history_by_token.values()
                 for row in token_rows),
                key=lambda row: (row.observed_at, row.market_id, row.token_id, row.source_hash),
            ))
            visible_latest = {
                token_id: row for token_id, row in latest.items()
                if token_id not in resolution_known
            }
            # Strategy callbacks are untrusted extension code. Frozen observation
            # dataclasses can still be altered with object.__setattr__, so never
            # expose the internal rows used for later decisions, execution or marks.
            callback_history = tuple(
                HistoricalObservation(
                    market_id=row.market_id, token_id=row.token_id,
                    observed_at=row.observed_at, available_at=row.available_at,
                    price=row.price, source=row.source, source_hash=row.source_hash,
                    resolved=row.resolved,
                )
                for row in visible_history
            )
            callback_latest = {
                token_id: HistoricalObservation(
                    market_id=row.market_id, token_id=row.token_id,
                    observed_at=row.observed_at, available_at=row.available_at,
                    price=row.price, source=row.source, source_hash=row.source_hash,
                    resolved=row.resolved,
                )
                for token_id, row in visible_latest.items()
            }
            context = StrategyContext(
                decision_at=timestamp,
                observations=callback_history,
                latest_by_token=dict(sorted(callback_latest.items())),
                positions=dict(sorted((k, v) for k, v in positions.items() if v > zero_value)),
                cash=cash,
            )
            # Strategy code is an untrusted extension callback. Isolate
            # its Decimal context mutations so they cannot affect subsequent
            # internal cash, fee, inventory or settlement arithmetic.
            with localcontext():
                try:
                    targets = strategy.decide(context)
                    strategy_targets = _snapshot_strategy_targets(
                        targets, visible_latest, error_type=backtest_error_type
                    )
                finally:
                    # Strategy and returned-mapping callbacks execute arbitrary
                    # caller code. Restore the derived Decimal budget before
                    # internal fills, settlements and result validation use it.
                    _FINANCIAL_PRECISION = financial_precision
            for token_id, raw_target in strategy_targets:
                target = _decimal(
                    raw_target, f"target quantity for {token_id}",
                    minimum=zero_value, error_type=backtest_error_type,
                )
                execute(token_id, target, timestamp, visible_latest[token_id])

        marked_value = zero_value
        for token_id, quantity in positions.items():
            if quantity <= zero_value:
                continue
            mark = latest.get(token_id)
            if mark is None:
                raise BacktestError(f"open inventory has no point-in-time mark: {token_id}")
            marked_value += quantity * mark.price
        equity = cash + marked_value
        if timestamp in visible_timeline:
            curve.append((timestamp, equity))
            exposure_values.append(marked_value)

    ending_equity = curve[-1][1] if curve else cash
    peak = config.initial_cash
    max_drawdown = zero_value
    for _, equity in curve:
        peak = max(peak, equity)
        if peak > zero_value:
            max_drawdown = max(max_drawdown, (peak - equity) / peak)
    net_return = ending_equity / config.initial_cash - one_value
    unrealized_total = sum(
        (lot_quantity * (latest[token_id].price - lot_price)
         for token_id, token_lots in lots.items()
         for lot_quantity, lot_price in token_lots
         if lot_quantity > zero_value),
        zero_value,
    )
    reconciliation_difference = (
        ending_equity - config.initial_cash
        - (realized_total + unrealized_total - fees)
    )
    if reconciliation_difference != zero_value:
        raise BacktestError(
            "cash, inventory, realized/unrealized P&L and fee reconciliation failed: "
            + str(reconciliation_difference)
        )
    unresolved = {k: v for k, v in sorted(positions.items()) if v > zero_value}
    maximum_exposure = max(exposure_values, default=zero_value)
    average_exposure = (
        sum(exposure_values, zero_value) / Decimal(len(exposure_values))
        if exposure_values else zero_value
    )
    classification = (
        ("executable_quote_backed_with_unfilled_orders" if unfilled else "executable_quote_backed")
        if any_fill and all_quote_fills
        else "mark_based_exploratory"
    )
    provenance = {
        ("observation", row.source, row.source_hash, None)
        for row in rows
    } | {
        (
            "execution_quote", quote.source, quote.source_hash,
            (
                quote.market_id, quote.token_id, quote.observed_at.isoformat(),
                quote.available_at.isoformat(), str(quote.bid), str(quote.ask),
                str(quote.bid_size), str(quote.ask_size),
            ),
        )
        for quote in quote_rows
    } | {
        (
            "resolution", item.source, item.source_hash,
            (
                item.market_id, item.token_id, item.resolution_id,
                item.resolved_at.isoformat(), item.available_at.isoformat(),
                str(item.payout_per_token),
            ),
        )
        for item in resolution_rows
        if item.available_at <= manifest.oos_end
    }
    return BacktestResult(
        experiment_id=manifest.experiment_id,
        strategy_version=manifest.strategy_version,
        dataset_id=manifest.dataset_id,
        initial_cash=config.initial_cash,
        ending_cash=cash,
        ending_equity=ending_equity,
        net_return=net_return,
        realized_pnl=realized_total,
        unrealized_pnl=unrealized_total,
        accounting_reconciled=True,
        max_drawdown=max_drawdown,
        turnover=turnover,
        total_fees=fees,
        total_slippage_cost=slippage_total,
        maximum_exposure=maximum_exposure,
        average_exposure=average_exposure,
        fills=tuple(fills),
        equity_curve=tuple(curve),
        unresolved_inventory=unresolved,
        settled_inventory=dict(sorted(settled.items())),
        settlement_cash=settlement_cash_total,
        settlement_realized_pnl=settlement_realized_total,
        settlements=tuple(settlement_records),
        unfilled_orders=tuple(unfilled),
        execution_classification=classification,
        provenance=tuple(
            (
                (
                    {"source": src, "source_hash": digest}
                    if record_type == "observation"
                    else {
                        "record_type": record_type,
                        "source": src,
                        "source_hash": digest,
                        **(
                            {
                                "market_id": evidence[0], "token_id": evidence[1],
                                "observed_at": evidence[2], "available_at": evidence[3],
                                "bid": evidence[4], "ask": evidence[5],
                                "bid_size": evidence[6], "ask_size": evidence[7],
                            }
                            if record_type == "execution_quote"
                            else {
                                "market_id": evidence[0], "token_id": evidence[1],
                                "resolution_id": evidence[2], "resolved_at": evidence[3],
                                "available_at": evidence[4], "payout_per_token": evidence[5],
                            }
                        ),
                    }
                )
            )
            for record_type, src, digest, evidence in sorted(
                provenance, key=lambda item: (item[0], item[1], item[2], repr(item[3]))
            )
        ),
        assumptions={
            "initial_cash": str(config.initial_cash),
            "fee_rate": str(config.fee_rate),
            "slippage_rate": str(config.slippage_rate),
            "max_quote_age_seconds": str(Decimal(str(config.max_quote_age.total_seconds()))),
            "insufficient_liquidity_policy": config.insufficient_liquidity_policy,
            "require_executable": str(config.require_executable).lower(),
            "mark_execution": "chart mark adjusted by configured slippage; exploratory only",
            "quote_execution": "buy at ask / sell at bid, capped by supplied visible size",
            "resolution": "caller-supplied exact 0/1 payout; settlement before same-time decisions",
        },
    )
