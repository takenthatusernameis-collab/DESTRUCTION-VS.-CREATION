"""Venue-neutral, read-only market-data contracts and validation.

A venue-specific adapter must normalize its payloads into these models. This
module deliberately does not choose a venue or infer product semantics.
"""
from __future__ import annotations

import re
from threading import Lock
from types import MappingProxyType
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Protocol, Sequence
from zoneinfo import ZoneInfo

from .decimal_safety import MAX_DECIMAL_TEXT_LENGTH, is_supported_decimal


class MarketDataError(RuntimeError):
    """Raised when market data cannot safely support a decision."""


MAX_MARKET_DATA_ITEMS = 100_000
# Context-local state does not propagate to newly-created threads. Adapter code is
# untrusted, so guard reentrancy per gateway across all threads in this process.
_ACTIVE_MARKET_DATA_GATEWAYS: set[int] = set()
_ACTIVE_MARKET_DATA_GATEWAYS_LOCK = Lock()


def _parse_decimal(
    value: Decimal | str,
    name: str,
    _decimal_type=Decimal,
    _invalid_operation=InvalidOperation,
    _max_text_length=MAX_DECIMAL_TEXT_LENGTH,
    _error_type=MarketDataError,
) -> Decimal:
    """Parse a built-in decimal input without unbounded text or arithmetic cost.

    Defaults pin every non-builtin dependency before an adapter callback can
    replace module globals used by later validation.
    """
    if type(value) not in (_decimal_type, str):
        raise _error_type(f"{name} must be an exact built-in Decimal or decimal string")
    if type(value) is str and len(value) > _max_text_length:
        raise _error_type(f"{name} exceeds supported decimal text length")
    try:
        return value if type(value) is _decimal_type else _decimal_type(value)
    except (_invalid_operation, TypeError) as exc:
        raise _error_type(f"{name} must be an exact decimal") from exc


def _positive_decimal(
    value: Decimal | str,
    name: str,
    _parse_decimal_fn=_parse_decimal,
    _is_supported_decimal_fn=is_supported_decimal,
    _error_type=MarketDataError,
) -> Decimal:
    parsed = _parse_decimal_fn(value, name)
    if not parsed.is_finite():
        raise _error_type(f"{name} must be finite and greater than zero")
    if not _is_supported_decimal_fn(parsed):
        raise _error_type(
            f"{name} exceeds supported decimal precision/exponent budget"
        )
    if parsed <= 0:
        raise _error_type(f"{name} must be finite and greater than zero")
    return parsed


def _aware(
    value: datetime,
    name: str,
    _datetime_type=datetime,
    _timezone_type=timezone,
    _zone_info_type=ZoneInfo,
    _error_type=MarketDataError,
) -> datetime:
    if type(value) is not _datetime_type or type(value.tzinfo) not in (
        _timezone_type, _zone_info_type
    ):
        raise _error_type(
            f"{name} must be a timezone-aware built-in datetime with a standard timezone"
        )
    if value.utcoffset() is None:
        raise _error_type(f"{name} must be timezone-aware")
    return value.astimezone(_timezone_type.utc)


_FIXED_INTERVAL = re.compile(r"([1-9][0-9]*)(s|m|h|d|w)\Z")
_INTERVAL_SECONDS = {
    "s": 1,
    "m": 60,
    "h": 60 * 60,
    "d": 24 * 60 * 60,
    "w": 7 * 24 * 60 * 60,
}


def _fixed_interval_duration(interval: str) -> timedelta:
    """Parse a canonical fixed-duration interval (for example, 5m or 1h).

    Calendar intervals such as 1M are deliberately unsupported because their
    duration varies. A venue adapter must normalize interval labels before
    calling the gateway; silently skipping completeness checks is unsafe.
    """
    if type(interval) is not str:
        raise MarketDataError("candle interval must be a canonical built-in fixed-duration string")
    match = _FIXED_INTERVAL.fullmatch(interval)
    if match is None:
        raise MarketDataError(
            f"unsupported candle interval {interval!r}; use a fixed interval such as 1m, 5m, 1h, 1d or 1w"
        )
    count = int(match.group(1))
    unit = match.group(2)
    return timedelta(seconds=count * _INTERVAL_SECONDS[unit])


@dataclass(frozen=True, slots=True)
class Instrument:
    instrument_id: str
    product_type: str
    base_currency: str
    quote_currency: str
    status: str
    contract_multiplier: Decimal

    def validate(
        self,
        _positive_decimal_fn=_positive_decimal,
        _error_type=MarketDataError,
    ) -> None:
        for name, value in (
            ("instrument_id", self.instrument_id),
            ("product_type", self.product_type),
            ("base_currency", self.base_currency),
            ("quote_currency", self.quote_currency),
            ("status", self.status),
        ):
            if type(value) is not str or not value.strip():
                raise _error_type(f"{name} must be a non-empty built-in string")
        _positive_decimal_fn(self.contract_multiplier, "contract_multiplier")


@dataclass(frozen=True, slots=True)
class Quote:
    instrument_id: str
    bid: Decimal
    ask: Decimal
    observed_at: datetime
    source_timestamp: str = ""

    def validate(
        self,
        *,
        now: datetime,
        max_age_seconds: int,
        _positive_decimal_fn=_positive_decimal,
        _aware_fn=_aware,
        _error_type=MarketDataError,
    ) -> None:
        if type(self.instrument_id) is not str or not self.instrument_id.strip():
            raise _error_type("quote instrument_id must be a non-empty string")
        if type(self.source_timestamp) is not str:
            raise _error_type("quote source_timestamp must be a built-in string")
        if type(max_age_seconds) is not int or max_age_seconds <= 0:
            raise _error_type("max_age_seconds must be a positive built-in integer")
        bid = _positive_decimal_fn(self.bid, "bid")
        ask = _positive_decimal_fn(self.ask, "ask")
        if ask < bid:
            raise _error_type("quote ask cannot be below bid")
        observed = _aware_fn(self.observed_at, "quote observed_at")
        current = _aware_fn(now, "validation now")
        if observed > current:
            raise _error_type("future-dated quote rejected")
        age = (current - observed).total_seconds()
        if max_age_seconds <= 0 or age > max_age_seconds:
            raise _error_type(f"stale quote rejected: age={age:.3f}s limit={max_age_seconds}s")


@dataclass(frozen=True, slots=True)
class Candle:
    instrument_id: str
    interval: str
    opened_at: datetime
    closed_at: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal

    def validate(
        self,
        *,
        now: datetime,
        allow_unclosed: bool = False,
        _aware_fn=_aware,
        _positive_decimal_fn=_positive_decimal,
        _parse_decimal_fn=_parse_decimal,
        _is_supported_decimal_fn=is_supported_decimal,
        _error_type=MarketDataError,
    ) -> None:
        if (
            type(self.instrument_id) is not str
            or not self.instrument_id.strip()
            or type(self.interval) is not str
            or not self.interval.strip()
        ):
            raise _error_type(
                "candle instrument_id and interval must be non-empty strings"
            )
        opened = _aware_fn(self.opened_at, "candle opened_at")
        closed = _aware_fn(self.closed_at, "candle closed_at")
        current = _aware_fn(now, "validation now")
        if closed <= opened:
            raise _error_type("candle close time must be after open time")
        if opened > current or closed > current:
            if not (allow_unclosed and opened <= current):
                raise _error_type("future or unfinished candle rejected")
        o = _positive_decimal_fn(self.open, "open")
        h = _positive_decimal_fn(self.high, "high")
        l = _positive_decimal_fn(self.low, "low")
        c = _positive_decimal_fn(self.close, "close")
        volume = _parse_decimal_fn(self.volume, "volume")
        if not volume.is_finite():
            raise _error_type("volume must be finite and nonnegative")
        if not _is_supported_decimal_fn(volume):
            raise _error_type(
                "volume exceeds supported decimal precision/exponent budget"
            )
        if volume < 0:
            raise _error_type("volume must be finite and nonnegative")
        if h < max(o, c, l) or l > min(o, c, h):
            raise _error_type("OHLC invariants violated")


_MARKET_DATA_FIELDS = {
    Instrument: (
        "instrument_id", "product_type", "base_currency", "quote_currency",
        "status", "contract_multiplier",
    ),
    Quote: (
        "instrument_id", "bid", "ask", "observed_at", "source_timestamp",
    ),
    Candle: (
        "instrument_id", "interval", "opened_at", "closed_at", "open",
        "high", "low", "close", "volume",
    ),
}



# Pin the original dataclass slot descriptors before any adapter callback can
# run. A mutable class dictionary is not a trusted source of field accessors.
_MARKET_DATA_SLOT_DESCRIPTORS = MappingProxyType({
    record_type: tuple(
        (name, record_type.__dict__[name]) for name in field_names
    )
    for record_type, field_names in _MARKET_DATA_FIELDS.items()
})

# Adapter callbacks can replace a dataclass constructor or its attribute
# dispatcher. Snapshot construction must not execute either replacement.
_OBJECT_NEW = object.__new__
_OBJECT_GETATTRIBUTE = object.__getattribute__
_MARKET_DATA_GETATTRIBUTE = MappingProxyType({
    record_type: record_type.__dict__.get("__getattribute__", _OBJECT_GETATTRIBUTE)
    for record_type in _MARKET_DATA_FIELDS
})
_MARKET_DATA_MUTATION_HOOKS = MappingProxyType({
    record_type: tuple(
        (name, record_type.__dict__[name]) for name in ("__setattr__", "__delattr__")
    )
    for record_type in _MARKET_DATA_FIELDS
})
# Pin validator function identity and executable state before adapter callbacks.
_MARKET_DATA_VALIDATORS = MappingProxyType({
    record_type: (
        record_type.validate,
        record_type.validate.__code__,
        record_type.validate.__defaults__,
        record_type.validate.__kwdefaults__,
        tuple((name, value) for name, value in (record_type.validate.__kwdefaults__ or {}).items()),
    )
    for record_type in _MARKET_DATA_FIELDS
})

def _assert_market_data_validator(
    record_type, validator,
    _validators=_MARKET_DATA_VALIDATORS,
    _error_type=MarketDataError,
    _dict_type=dict,
    _dict_getitem=dict.__getitem__,
    _type=type,
):
    """Fail closed if adapter code mutates a captured validator in place."""
    expected = _validators.get(record_type)
    if (
        expected is None
        or validator is not expected[0]
        or record_type.__dict__.get("validate") is not validator
        or validator.__code__ is not expected[1]
        or validator.__defaults__ is not expected[2]
        or validator.__kwdefaults__ is not expected[3]
    ):
        raise _error_type(
            f"{record_type.__name__} validator changed during adapter execution"
        )
    current_kwdefaults = validator.__kwdefaults__
    if current_kwdefaults is not None:
        if _type(current_kwdefaults) is not _dict_type or len(current_kwdefaults) != len(expected[4]):
            raise _error_type(
                f"{record_type.__name__} validator changed during adapter execution"
            )
        for name, value in expected[4]:
            try:
                current_value = _dict_getitem(current_kwdefaults, name)
            except KeyError:
                raise _error_type(
                    f"{record_type.__name__} validator changed during adapter execution"
                ) from None
            if current_value is not value:
                raise _error_type(
                    f"{record_type.__name__} validator changed during adapter execution"
                )



def _snapshot_market_data_item(
    item: object, expected_type: type,
    _slot_descriptors=_MARKET_DATA_SLOT_DESCRIPTORS,
    _getattribute_descriptors=_MARKET_DATA_GETATTRIBUTE,
    _mutation_hooks=_MARKET_DATA_MUTATION_HOOKS,
    _object_new=_OBJECT_NEW,
    _object_getattribute=_OBJECT_GETATTRIBUTE,
    _error_type=MarketDataError,
):
    """Detach adapter-owned records without invoking mutable class hooks.

    Frozen dataclasses can still be changed with object.__setattr__, and an
    adapter may retain a reference after returning it. Read the defining class's
    original slot descriptors, reject a replaced attribute dispatcher, then
    allocate and populate the detached record without calling its (mutable)
    __new__ or __init__ hooks.
    """
    # Subclass instances are intentionally accepted here: the original base
    # slot descriptors safely read their storage without invoking subclass
    # attribute dispatch. The gateway itself separately requires exact types.
    field_descriptors = _slot_descriptors.get(expected_type)
    if field_descriptors is None:
        raise _error_type("unsupported market-data record type")
    expected_getattribute = _getattribute_descriptors.get(expected_type)
    if (
        expected_getattribute is None
        or expected_type.__dict__.get("__getattribute__", _object_getattribute)
        is not expected_getattribute
    ):
        raise _error_type(
            f"{expected_type.__name__} __getattribute__ changed during adapter execution"
        )
    # Frozen dataclasses rely on class-level mutation hooks as well as slots.
    # An adapter can replace these hooks after returning its original record;
    # reject that change so the detached snapshot remains immutable downstream.
    expected_mutation_hooks = _mutation_hooks.get(expected_type)
    if (
        expected_mutation_hooks is None
        or any(
            expected_type.__dict__.get(name) is not descriptor
            for name, descriptor in expected_mutation_hooks
        )
    ):
        raise _error_type(
            f"{expected_type.__name__} mutation hooks changed during adapter execution"
        )
    # Fail closed if adapter code replaced a record class's slot descriptor.
    # Do this before invoking any replacement property/getter, and read only
    # through the descriptors captured from the original class definition.
    if any(
        expected_type.__dict__.get(name) is not descriptor
        for name, descriptor in field_descriptors
    ):
        raise _error_type(
            f"{expected_type.__name__} slot descriptors changed during adapter execution"
        )
    try:
        values = tuple(
            descriptor.__get__(item, expected_type)
            for _, descriptor in field_descriptors
        )
        # Calling expected_type(*values) would execute adapter-replaced
        # __new__/__init__. Direct allocation plus the original slot writers
        # preserves the exact record layout without invoking class hooks.
        snapshot = _object_new(expected_type)
        for (_, descriptor), value in zip(field_descriptors, values):
            descriptor.__set__(snapshot, value)
        return snapshot
    except Exception as exc:
        raise _error_type(
            f"market-data adapter {expected_type.__name__} item could not be snapshotted "
            f"({type(exc).__name__})"
        ) from None


class MarketDataAdapter(Protocol):
    """Venue-specific implementation; methods must be public, read-only calls."""

    def get_instruments(self) -> Sequence[Instrument]: ...

    def get_quotes(self, instrument_ids: Sequence[str]) -> Sequence[Quote]: ...

    def get_candles(
        self, instrument_id: str, interval: str, start: datetime, end: datetime
    ) -> Sequence[Candle]: ...


class UnconfiguredMarketDataAdapter:
    """Fail-closed placeholder used until a venue is explicitly configured."""

    def _blocked(self):
        raise MarketDataError("no market venue/adapter configured; live data is unavailable")

    def get_instruments(self) -> Sequence[Instrument]:
        self._blocked()

    def get_quotes(self, instrument_ids: Sequence[str]) -> Sequence[Quote]:
        self._blocked()

    def get_candles(self, instrument_id: str, interval: str,
                    start: datetime, end: datetime) -> Sequence[Candle]:
        self._blocked()


class MarketDataGateway:
    """Validate normalized adapter output before allowing it downstream.

    The adapter reference and quote-freshness limit are fixed at construction.
    Replacing the public freshness limit after validation would silently weaken
    the stale-quote gate for every subsequent decision.
    """

    __slots__ = ("_adapter", "_quote_max_age_seconds")

    def __init__(self, adapter: MarketDataAdapter, quote_max_age_seconds: int):
        try:
            _GATEWAY_ADAPTER_SLOT.__get__(self, MarketDataGateway)
        except AttributeError:
            pass
        else:
            raise AttributeError("MarketDataGateway configuration cannot be reinitialized")
        if type(quote_max_age_seconds) is not int or quote_max_age_seconds <= 0:
            raise ValueError("quote_max_age_seconds must be a positive built-in integer")
        _GATEWAY_ADAPTER_SLOT.__set__(self, adapter)
        _GATEWAY_QUOTE_MAX_AGE_SLOT.__set__(self, quote_max_age_seconds)

    def __setattr__(self, name, value):
        raise AttributeError("MarketDataGateway configuration is immutable")

    def __delattr__(self, name):
        raise AttributeError("MarketDataGateway configuration is immutable")

    @property
    def adapter(self) -> MarketDataAdapter:
        return _GATEWAY_ADAPTER_SLOT.__get__(self, MarketDataGateway)

    @property
    def quote_max_age_seconds(self) -> int:
        return _GATEWAY_QUOTE_MAX_AGE_SLOT.__get__(self, MarketDataGateway)

    def _adapter_items(self, method_name: str, expected_type: type, *args) -> tuple:
        """Reject reentrant adapter calls before they can observe weakened policy."""
        gateway_id = id(self)
        with _ACTIVE_MARKET_DATA_GATEWAYS_LOCK:
            if gateway_id in _ACTIVE_MARKET_DATA_GATEWAYS:
                raise MarketDataError(
                    "reentrant market-data adapter call is not permitted"
                )
            _ACTIVE_MARKET_DATA_GATEWAYS.add(gateway_id)
        try:
            return self._collect_adapter_items(method_name, expected_type, *args)
        finally:
            with _ACTIVE_MARKET_DATA_GATEWAYS_LOCK:
                _ACTIVE_MARKET_DATA_GATEWAYS.discard(gateway_id)

    def _collect_adapter_items(
        self, method_name: str, expected_type: type, *args
    ) -> tuple:
        """Normalize adapter output and pin trust configuration across callbacks."""
        # Pin the trusted snapshot function before any adapter callback. The
        # adapter can rebind the module global while producing its response.
        snapshot_item = _snapshot_market_data_item
        max_items = MAX_MARKET_DATA_ITEMS
        sequence_type = Sequence
        error_type = MarketDataError
        adapter_descriptor = _GATEWAY_ADAPTER_SLOT
        age_descriptor = _GATEWAY_QUOTE_MAX_AGE_SLOT
        pinned_adapter = adapter_descriptor.__get__(self, MarketDataGateway)
        pinned_age = age_descriptor.__get__(self, MarketDataGateway)

        def assert_configuration() -> None:
            if (
                adapter_descriptor.__get__(self, MarketDataGateway) is not pinned_adapter
                or age_descriptor.__get__(self, MarketDataGateway) is not pinned_age
            ):
                raise error_type(
                    "market-data gateway configuration changed during adapter execution"
                )

        def invoke(callback, *callback_args):
            try:
                value = callback(*callback_args)
            except Exception:
                assert_configuration()
                raise
            assert_configuration()
            return value

        try:
            method = invoke(getattr, pinned_adapter, method_name)
            result = invoke(method, *args)
        except Exception as exc:
            if isinstance(exc, error_type):
                raise
            raise error_type(
                f"market-data adapter {method_name} failed ({type(exc).__name__})"
            ) from exc
        if not isinstance(result, sequence_type) or isinstance(result, (str, bytes, bytearray)):
            raise error_type(
                f"market-data adapter {method_name} must return a sequence"
            )
        try:
            iterator = invoke(iter, result)
        except Exception as exc:
            if isinstance(exc, error_type):
                raise
            raise error_type(
                f"market-data adapter {method_name} returned an unreadable sequence "
                f"({type(exc).__name__})"
            ) from exc
        items_list = []
        while len(items_list) <= max_items:
            try:
                item = invoke(next, iterator)
            except StopIteration:
                break
            except Exception as exc:
                if isinstance(exc, error_type):
                    raise
                raise error_type(
                    f"market-data adapter {method_name} returned an unreadable sequence "
                    f"({type(exc).__name__})"
                ) from exc
            items_list.append(item)
        if len(items_list) > max_items:
            raise error_type(
                f"market-data adapter {method_name} exceeds supported item budget "
                f"({max_items})"
            )
        items = tuple(items_list)
        snapshots = []
        for index, item in enumerate(items):
            if type(item) is not expected_type:
                raise error_type(
                    f"market-data adapter {method_name} item {index} must be "
                    f"{expected_type.__name__}"
                )
            snapshots.append(snapshot_item(item, expected_type))
        return tuple(snapshots)

    def instruments(self) -> tuple[Instrument, ...]:
        error_type = MarketDataError
        # Adapter callbacks can mutate model classes as well as gateway slots.
        # Pin the validator before invoking untrusted adapter code.
        validate_instrument = Instrument.validate
        items = self._adapter_items("get_instruments", Instrument)
        _assert_market_data_validator(Instrument, validate_instrument)
        seen: set[str] = set()
        for item in items:
            validate_instrument(item)
            if item.instrument_id in seen:
                raise error_type(f"duplicate instrument in catalogue: {item.instrument_id}")
            seen.add(item.instrument_id)
        return items

    def quotes(self, instrument_ids: Sequence[str], *, now: datetime) -> tuple[Quote, ...]:
        error_type = MarketDataError
        if (
            type(instrument_ids) not in (list, tuple)
        ):
            raise error_type("requested instrument_ids must be a non-empty sequence")
        if len(instrument_ids) > MAX_MARKET_DATA_ITEMS:
            raise error_type(
                f"requested instrument_ids exceed supported item budget "
                f"({MAX_MARKET_DATA_ITEMS})"
            )
        requested = tuple(instrument_ids)
        if not requested or any(type(item) is not str or not item for item in requested):
            raise error_type("requested instrument_ids must be a non-empty sequence")
        if len(set(requested)) != len(requested):
            raise error_type("requested instrument_ids contain duplicates")
        # Read the defining slot directly and retain this constructor-pinned
        # policy for validation. A subclass may override the public property,
        # and adapter callbacks may race with later reads; neither may weaken
        # the freshness limit applied to this response.
        age_descriptor = _GATEWAY_QUOTE_MAX_AGE_SLOT
        max_age_seconds = age_descriptor.__get__(self, MarketDataGateway)
        validate_quote = Quote.validate
        quotes = self._adapter_items("get_quotes", Quote, requested)
        _assert_market_data_validator(Quote, validate_quote)
        if age_descriptor.__get__(self, MarketDataGateway) is not max_age_seconds:
            raise error_type(
                "market-data gateway quote freshness policy changed before quote validation"
            )
        by_id: dict[str, Quote] = {}
        for quote in quotes:
            validate_quote(quote, now=now, max_age_seconds=max_age_seconds)
            if quote.instrument_id in by_id:
                raise error_type(f"duplicate quote: {quote.instrument_id}")
            if quote.instrument_id not in requested:
                raise error_type(f"unexpected quote instrument: {quote.instrument_id}")
            by_id[quote.instrument_id] = quote
        missing = sorted(set(requested) - set(by_id))
        if missing:
            raise error_type("missing quotes: " + ", ".join(missing))
        return tuple(by_id[item] for item in requested)

    def candles(self, instrument_id: str, interval: str, start: datetime,
                end: datetime, *, now: datetime) -> tuple[Candle, ...]:
        error_type = MarketDataError
        # Pin the timestamp normalizer used both before and after the adapter
        # callback; otherwise a callback can replace it before range checks.
        aware_datetime = _aware
        utc_timezone = timezone
        if type(instrument_id) is not str or not instrument_id.strip():
            raise error_type("candle query instrument_id must be a non-empty built-in string")
        start_utc = aware_datetime(start, "start")
        end_utc = aware_datetime(end, "end")
        if end_utc <= start_utc:
            raise error_type("candle query end must be after start")
        expected_duration = _fixed_interval_duration(interval)
        window_seconds = (end_utc - start_utc).total_seconds()
        interval_seconds = expected_duration.total_seconds()
        if window_seconds % interval_seconds != 0:
            raise error_type(
                "candle query window must contain an exact whole number of intervals"
            )
        expected_count = int(window_seconds // interval_seconds)
        if expected_count > MAX_MARKET_DATA_ITEMS:
            raise error_type(
                f"candle query exceeds supported item budget ({MAX_MARKET_DATA_ITEMS})"
            )
        # Preserve the built-in validator across the adapter callback; a
        # mutable class method must not be able to disable OHLC/time checks.
        validate_candle = Candle.validate
        candles = self._adapter_items("get_candles", Candle, instrument_id, interval, start_utc, end_utc)
        _assert_market_data_validator(Candle, validate_candle)
        if not candles:
            raise error_type("no candles returned for requested time window")
        first_open = aware_datetime(candles[0].opened_at, "first candle opened_at")
        last_close = aware_datetime(candles[-1].closed_at, "last candle closed_at")
        if first_open != start_utc:
            raise error_type("candle response is missing the leading requested interval(s)")
        if last_close != end_utc:
            raise error_type("candle response is missing the trailing requested interval(s)")
        previous_close: datetime | None = None
        for candle in candles:
            if candle.instrument_id != instrument_id or candle.interval != interval:
                raise error_type("adapter returned a candle for an unexpected instrument or interval")
            validate_candle(candle, now=now)
            opened = candle.opened_at.astimezone(utc_timezone.utc)
            closed = candle.closed_at.astimezone(utc_timezone.utc)
            if opened < start_utc or closed > end_utc:
                raise error_type("adapter returned candle outside requested time window")
            if closed - opened != expected_duration:
                raise error_type(
                    f"candle duration does not match interval {interval}: "
                    f"expected {expected_duration}, got {closed - opened}"
                )
            if previous_close is not None:
                if opened < previous_close:
                    raise error_type("candles overlap or are out of chronological order")
                if opened > previous_close:
                    gap = opened - previous_close
                    raise error_type(
                        f"missing candle interval(s) detected between "
                        f"{previous_close.isoformat()} and {opened.isoformat()} "
                        f"(gap={gap})"
                    )
            previous_close = closed
        if len(candles) != expected_count:
            raise error_type(
                f"incomplete candle coverage: expected {expected_count} candles, got {len(candles)}"
            )
        return candles

# Capture the defining slot descriptors once at module initialization. Looking
# them up through MarketDataGateway.__dict__ during a request is unsafe because
# adapter callbacks execute Python code and can replace class attributes,
# including these descriptors, to redirect later reads or widen freshness.
_GATEWAY_ADAPTER_SLOT = MarketDataGateway.__dict__["_adapter"]
_GATEWAY_QUOTE_MAX_AGE_SLOT = MarketDataGateway.__dict__["_quote_max_age_seconds"]
