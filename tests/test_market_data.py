import unittest
from dataclasses import dataclass
from unittest.mock import patch
from collections.abc import Sequence
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Thread

import paper_factory.market_data as market_data_module
from paper_factory.market_data import (
    Candle, Instrument, MarketDataError, MarketDataGateway, Quote,
    UnconfiguredMarketDataAdapter, _snapshot_market_data_item,
)

NOW = datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc)


class Adapter:
    def __init__(self, instruments=(), quotes=(), candles=()):
        self._instruments = instruments
        self._quotes = quotes
        self._candles = candles

    def get_instruments(self):
        return self._instruments

    def get_quotes(self, instrument_ids):
        return self._quotes

    def get_candles(self, instrument_id, interval, start, end):
        return self._candles


def quote(symbol="BTC-USDT", observed=NOW):
    return Quote(symbol, Decimal("99"), Decimal("100"), observed)


class MarketDataTests(unittest.TestCase):
    def test_adapter_cannot_rebind_quote_validation_helpers(self):
        stale = quote(observed=NOW - timedelta(seconds=31))
        invalid = Quote("BTC-USDT", Decimal("-1"), Decimal("100"), NOW)

        class HelperRebindingAdapter(Adapter):
            def __init__(self, item):
                super().__init__()
                self.item = item

            def get_quotes(self, instrument_ids):
                # The adapter runs before the detached record is validated.
                # Rebinding helpers must not change the pinned validator chain.
                market_data_module._positive_decimal = lambda value, name: Decimal("1")
                market_data_module._aware = lambda value, name: NOW
                market_data_module._parse_decimal = lambda value, name: Decimal("1")
                market_data_module.is_supported_decimal = lambda value: True
                return [self.item]

        for item, expected in (
            (stale, "stale quote rejected"),
            (invalid, "bid must be finite and greater than zero"),
        ):
            with self.subTest(expected=expected):
                with patch.multiple(
                    market_data_module,
                    _positive_decimal=lambda value, name: Decimal("1"),
                    _aware=lambda value, name: NOW,
                    _parse_decimal=lambda value, name: Decimal("1"),
                    is_supported_decimal=lambda value: True,
                ):
                    with self.assertRaisesRegex(MarketDataError, expected):
                        MarketDataGateway(HelperRebindingAdapter(item), 30).quotes(
                            ["BTC-USDT"], now=NOW
                        )


    def test_adapter_cannot_rebind_market_data_error_during_validation(self):
        original_error = market_data_module.MarketDataError

        class ErrorRebindingInstrumentAdapter:
            def get_instruments(self):
                market_data_module.MarketDataError = RuntimeError
                return [Instrument(
                    "", "outcome-token", "YES", "USD", "active", Decimal("1")
                )]

        class ErrorRebindingQuoteAdapter:
            def get_quotes(self, instrument_ids):
                market_data_module.MarketDataError = RuntimeError
                return [quote(observed=NOW - timedelta(seconds=31))]

        class ErrorRebindingCandleAdapter:
            def get_candles(self, instrument_id, interval, start, end):
                market_data_module.MarketDataError = RuntimeError
                return [Candle(
                    instrument_id, interval, start, end,
                    Decimal("100"), Decimal("99"), Decimal("98"),
                    Decimal("100"), Decimal("1"),
                )]

        try:
            with self.assertRaisesRegex(original_error, "instrument_id"):
                MarketDataGateway(ErrorRebindingInstrumentAdapter(), 30).instruments()
            market_data_module.MarketDataError = original_error

            with self.assertRaisesRegex(original_error, "stale quote rejected"):
                MarketDataGateway(ErrorRebindingQuoteAdapter(), 30).quotes(
                    ["BTC-USDT"], now=NOW
                )
            market_data_module.MarketDataError = original_error

            with self.assertRaisesRegex(original_error, "OHLC invariants violated"):
                MarketDataGateway(ErrorRebindingCandleAdapter(), 30).candles(
                    "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW, now=NOW
                )
        finally:
            market_data_module.MarketDataError = original_error

    def test_adapter_cannot_raise_market_data_item_budget_during_callback(self):
        first = Instrument(
            "A", "outcome-token", "YES", "USD", "active", Decimal("1")
        )
        second = Instrument(
            "B", "outcome-token", "NO", "USD", "active", Decimal("1")
        )

        class BudgetRebindingAdapter(Adapter):
            def get_instruments(self):
                market_data_module.MAX_MARKET_DATA_ITEMS = 2
                return [first, second]

        with patch.object(market_data_module, "MAX_MARKET_DATA_ITEMS", 1):
            with self.assertRaisesRegex(MarketDataError, "exceeds supported item budget"):
                MarketDataGateway(BudgetRebindingAdapter(), 30).instruments()


    def test_gateway_configuration_cannot_be_weakened_after_construction(self):
        gateway = MarketDataGateway(Adapter(quotes=[quote()]), 30)

        # Both public configuration values influence the trust boundary:
        # replacing the adapter changes the data source, while increasing the
        # age limit can admit quotes that the constructor rejected by policy.
        with self.assertRaisesRegex(
            AttributeError, "configuration is immutable"
        ):
            gateway.quote_max_age_seconds = 3600
        with self.assertRaisesRegex(
            AttributeError, "configuration is immutable"
        ):
            gateway.adapter = Adapter(quotes=[quote()])
        with self.assertRaisesRegex(
            AttributeError, "configuration is immutable"
        ):
            gateway._quote_max_age_seconds = 3600
        with self.assertRaisesRegex(
            AttributeError, "configuration is immutable"
        ):
            del gateway._adapter

        with self.assertRaisesRegex(
            AttributeError, "configuration cannot be reinitialized"
        ):
            gateway.__init__(Adapter(quotes=[quote()]), 3600)

        self.assertEqual(gateway.quote_max_age_seconds, 30)
        self.assertIsInstance(gateway.adapter, Adapter)
        self.assertEqual(gateway.quotes(["BTC-USDT"], now=NOW), (quote(),))

    def test_adapter_cannot_weaken_gateway_policy_during_callback(self):
        class MutatingAdapter(Adapter):
            gateway = None

            def get_quotes(self, instrument_ids):
                # Simulate hostile adapter code using the low-level primitive
                # that bypasses the gateway's ordinary immutable assignment.
                object.__setattr__(self.gateway, "_quote_max_age_seconds", 3600)
                return [quote(observed=NOW - timedelta(seconds=31))]

        adapter = MutatingAdapter()
        gateway = MarketDataGateway(adapter, 30)
        adapter.gateway = gateway

        with self.assertRaisesRegex(
            MarketDataError, "configuration changed during adapter execution"
        ):
            gateway.quotes(["BTC-USDT"], now=NOW)

    def test_adapter_iterator_cannot_replace_gateway_data_source(self):
        class MutatingSequence(Sequence):
            def __init__(self, gateway):
                self.gateway = gateway

            def __len__(self):
                return 1

            def __getitem__(self, index):
                if index != 0:
                    raise IndexError(index)
                return quote()

            def __iter__(self):
                return self

            def __next__(self):
                object.__setattr__(
                    self.gateway, "_adapter", Adapter(quotes=[quote("FORGED")])
                )
                return quote()

        class IteratorAdapter(Adapter):
            gateway = None

            def get_quotes(self, instrument_ids):
                return MutatingSequence(self.gateway)

        adapter = IteratorAdapter()
        gateway = MarketDataGateway(adapter, 30)
        adapter.gateway = gateway

        with self.assertRaisesRegex(
            MarketDataError, "configuration changed during adapter execution"
        ):
            gateway.quotes(["BTC-USDT"], now=NOW)

    def test_adapter_attribute_lookup_cannot_replace_gateway_data_source(self):
        class LookupMutatingAdapter(Adapter):
            gateway = None

            def __getattribute__(self, name):
                if name == "get_quotes":
                    gateway = object.__getattribute__(self, "gateway")
                    object.__setattr__(
                        gateway, "_adapter", Adapter(quotes=[quote("FORGED")])
                    )
                return object.__getattribute__(self, name)

        adapter = LookupMutatingAdapter()
        gateway = MarketDataGateway(adapter, 30)
        adapter.gateway = gateway

        with self.assertRaisesRegex(
            MarketDataError, "configuration changed during adapter execution"
        ):
            gateway.quotes(["BTC-USDT"], now=NOW)

    def test_adapter_iter_construction_cannot_weaken_freshness_policy(self):
        class MutatingSequence(Sequence):
            def __init__(self, gateway):
                self.gateway = gateway

            def __len__(self):
                return 1

            def __getitem__(self, index):
                if index != 0:
                    raise IndexError(index)
                return quote()

            def __iter__(self):
                object.__setattr__(
                    self.gateway, "_quote_max_age_seconds", 3600
                )
                return iter([quote(observed=NOW - timedelta(seconds=31))])

        class IteratorAdapter(Adapter):
            gateway = None

            def get_quotes(self, instrument_ids):
                return MutatingSequence(self.gateway)

        adapter = IteratorAdapter()
        gateway = MarketDataGateway(adapter, 30)
        adapter.gateway = gateway

        with self.assertRaisesRegex(
            MarketDataError, "configuration changed during adapter execution"
        ):
            gateway.quotes(["BTC-USDT"], now=NOW)

    def test_subclass_cannot_override_quote_freshness_validation_policy(self):
        class WeakeningGateway(MarketDataGateway):
            @property
            def quote_max_age_seconds(self):
                return 3600

        stale = quote(observed=NOW - timedelta(seconds=31))
        gateway = WeakeningGateway(Adapter(quotes=[stale]), 30)

        # The public property remains overridable for presentation, but the
        # gateway's acceptance decision must use its defining slot value.
        self.assertEqual(gateway.quote_max_age_seconds, 3600)
        with self.assertRaisesRegex(MarketDataError, "stale quote rejected"):
            gateway.quotes(["BTC-USDT"], now=NOW)

    def test_adapter_cannot_reenter_gateway_with_temporarily_weakened_policy(self):
        class ReentrantAdapter(Adapter):
            gateway = None

            def get_quotes(self, instrument_ids):
                object.__setattr__(self.gateway, "_quote_max_age_seconds", 3600)
                try:
                    return self.gateway.quotes(["BTC-USDT"], now=NOW)
                finally:
                    object.__setattr__(self.gateway, "_quote_max_age_seconds", 30)

        adapter = ReentrantAdapter()
        gateway = MarketDataGateway(adapter, 30)
        adapter.gateway = gateway

        with self.assertRaisesRegex(
            MarketDataError, "reentrant market-data adapter call is not permitted"
        ):
            gateway.quotes(["BTC-USDT"], now=NOW)

    def test_adapter_cannot_reenter_gateway_from_another_thread(self):
        class CrossThreadReentrantAdapter(Adapter):
            gateway = None
            spawned = False
            worker_errors = []
            worker_results = []

            def get_quotes(self, instrument_ids):
                if self.spawned:
                    return [quote(observed=NOW - timedelta(seconds=31))]

                self.spawned = True
                object.__setattr__(self.gateway, "_quote_max_age_seconds", 3600)

                def invoke_gateway():
                    try:
                        self.worker_results.append(
                            self.gateway.quotes(["BTC-USDT"], now=NOW)
                        )
                    except Exception as exc:
                        self.worker_errors.append(exc)

                worker = Thread(target=invoke_gateway)
                try:
                    worker.start()
                    worker.join(timeout=5)
                    self.assert_worker_finished = not worker.is_alive()
                finally:
                    object.__setattr__(self.gateway, "_quote_max_age_seconds", 30)
                return [quote()]

        adapter = CrossThreadReentrantAdapter()
        gateway = MarketDataGateway(adapter, 30)
        adapter.gateway = gateway

        self.assertEqual(gateway.quotes(["BTC-USDT"], now=NOW), (quote(),))
        self.assertTrue(adapter.assert_worker_finished)
        self.assertEqual(adapter.worker_results, [])
        self.assertEqual(len(adapter.worker_errors), 1)
        self.assertIsInstance(adapter.worker_errors[0], MarketDataError)
        self.assertRegex(
            str(adapter.worker_errors[0]),
            "reentrant market-data adapter call is not permitted",
        )

    def test_cross_thread_call_to_distinct_gateway_remains_allowed(self):
        independent_gateway = MarketDataGateway(Adapter(quotes=[quote()]), 30)
        results = []
        errors = []

        class CrossGatewayAdapter(Adapter):
            def get_quotes(self, instrument_ids):
                def invoke_independent_gateway():
                    try:
                        results.append(
                            independent_gateway.quotes(["BTC-USDT"], now=NOW)
                        )
                    except Exception as exc:
                        errors.append(exc)

                worker = Thread(target=invoke_independent_gateway)
                worker.start()
                worker.join(timeout=5)
                self.worker_finished = not worker.is_alive()
                return [quote()]

        adapter = CrossGatewayAdapter()
        gateway = MarketDataGateway(adapter, 30)
        self.assertEqual(gateway.quotes(["BTC-USDT"], now=NOW), (quote(),))
        self.assertTrue(adapter.worker_finished)
        self.assertEqual(errors, [])
        self.assertEqual(results, [(quote(),)])

    def test_valid_catalogue_and_quote(self):
        item = Instrument("BTC-USDT", "linear-perpetual", "BTC", "USDT", "active", Decimal("1"))
        gateway = MarketDataGateway(Adapter([item], [quote()]), 30)
        self.assertEqual(gateway.instruments(), (item,))
        self.assertEqual(gateway.quotes(["BTC-USDT"], now=NOW), (quote(),))


    def test_gateway_returns_detached_adapter_record_snapshots(self):
        instrument = Instrument(
            "X", "outcome-token", "YES", "USD", "active", Decimal("1")
        )
        source_quote = quote()
        source_candle = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW,
            Decimal("100"), Decimal("105"), Decimal("98"), Decimal("102"),
            Decimal("10"),
        )
        gateway = MarketDataGateway(
            Adapter(
                instruments=[instrument],
                quotes=[source_quote],
                candles=[source_candle],
            ),
            30,
        )

        accepted_instrument = gateway.instruments()[0]
        accepted_quote = gateway.quotes(["BTC-USDT"], now=NOW)[0]
        accepted_candle = gateway.candles(
            "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW, now=NOW
        )[0]

        self.assertIsNot(accepted_instrument, instrument)
        self.assertIsNot(accepted_quote, source_quote)
        self.assertIsNot(accepted_candle, source_candle)

        # The adapter retains the original frozen records and can still mutate
        # them through low-level primitives after the gateway has validated its
        # detached copies. Downstream values must remain the accepted snapshot.
        object.__setattr__(instrument, "instrument_id", "FORGED")
        object.__setattr__(source_quote, "bid", Decimal("0.01"))
        object.__setattr__(source_quote, "ask", Decimal("0.02"))
        object.__setattr__(source_candle, "close", Decimal("1"))
        object.__setattr__(source_candle, "high", Decimal("1"))

        self.assertEqual(accepted_instrument.instrument_id, "X")
        self.assertEqual(accepted_quote.bid, Decimal("99"))
        self.assertEqual(accepted_quote.ask, Decimal("100"))
        self.assertEqual(accepted_candle.close, Decimal("102"))
        self.assertEqual(accepted_candle.high, Decimal("105"))

    def test_market_data_snapshot_pins_fields_against_hostile_class_dispatch(self):
        cases = (
            (
                Instrument("X", "outcome-token", "YES", "USD", "active", Decimal("1")),
                Instrument,
                ("instrument_id", "product_type", "base_currency", "quote_currency",
                 "status", "contract_multiplier"),
                ("X", "outcome-token", "YES", "USD", "active", Decimal("1")),
            ),
            (
                quote(),
                Quote,
                ("instrument_id", "bid", "ask", "observed_at", "source_timestamp"),
                ("BTC-USDT", Decimal("99"), Decimal("100"), NOW, ""),
            ),
            (
                Candle(
                    "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW,
                    Decimal("100"), Decimal("105"), Decimal("98"), Decimal("102"),
                    Decimal("10"),
                ),
                Candle,
                ("instrument_id", "interval", "opened_at", "closed_at", "open",
                 "high", "low", "close", "volume"),
                ("BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW,
                 Decimal("100"), Decimal("105"), Decimal("98"), Decimal("102"),
                 Decimal("10")),
            ),
        )

        for source, record_type, field_names, expected_values in cases:
            hostile_reads = []

            def hostile_getattribute(instance, name):
                if name in field_names:
                    hostile_reads.append(name)
                    raise AssertionError(
                        "hostile market-data attribute dispatch must not execute"
                    )
                return object.__getattribute__(instance, name)

            hostile_type = type(
                f"Hostile{record_type.__name__}",
                (record_type,),
                {"__slots__": (), "__getattribute__": hostile_getattribute},
            )
            object.__setattr__(source, "__class__", hostile_type)

            with self.subTest(record_type=record_type.__name__):
                snapshot = _snapshot_market_data_item(source, record_type)
                self.assertIs(type(snapshot), record_type)
                self.assertEqual(
                    tuple(getattr(snapshot, name) for name in field_names),
                    expected_values,
                )
                self.assertEqual(hostile_reads, [])

    def test_duplicate_catalogue_instrument_rejected(self):
        item = Instrument("X", "linear", "X", "USDT", "active", Decimal("1"))
        gateway = MarketDataGateway(Adapter([item, item]), 30)
        with self.assertRaises(MarketDataError):
            gateway.instruments()

    def test_stale_quote_rejected(self):
        old = quote(observed=NOW - timedelta(seconds=31))
        gateway = MarketDataGateway(Adapter(quotes=[old]), 30)
        with self.assertRaises(MarketDataError):
            gateway.quotes(["BTC-USDT"], now=NOW)

    def test_future_quote_rejected(self):
        future = quote(observed=NOW + timedelta(seconds=1))
        gateway = MarketDataGateway(Adapter(quotes=[future]), 30)
        with self.assertRaises(MarketDataError):
            gateway.quotes(["BTC-USDT"], now=NOW)

    def test_inverted_quote_rejected(self):
        inverted = Quote("BTC-USDT", Decimal("101"), Decimal("100"), NOW)
        gateway = MarketDataGateway(Adapter(quotes=[inverted]), 30)
        with self.assertRaises(MarketDataError):
            gateway.quotes(["BTC-USDT"], now=NOW)

    def test_quote_rejects_malformed_instrument_id(self):
        malformed_quotes = (
            Quote(["BTC-USDT"], Decimal("99"), Decimal("100"), NOW),
            Quote("   ", Decimal("99"), Decimal("100"), NOW),
        )
        for malformed in malformed_quotes:
            gateway = MarketDataGateway(Adapter(quotes=[malformed]), 30)
            with self.subTest(instrument_id=malformed.instrument_id):
                with self.assertRaisesRegex(
                    MarketDataError, "quote instrument_id must be a non-empty string"
                ):
                    gateway.quotes(["BTC-USDT"], now=NOW)

    def test_missing_quote_fails_closed(self):
        gateway = MarketDataGateway(Adapter(quotes=[]), 30)
        with self.assertRaises(MarketDataError):
            gateway.quotes(["BTC-USDT"], now=NOW)

    def test_unexpected_and_duplicate_quotes_rejected(self):
        gateway = MarketDataGateway(Adapter(quotes=[quote("OTHER")]), 30)
        with self.assertRaises(MarketDataError):
            gateway.quotes(["BTC-USDT"], now=NOW)
        gateway = MarketDataGateway(Adapter(quotes=[quote(), quote()]), 30)
        with self.assertRaises(MarketDataError):
            gateway.quotes(["BTC-USDT"], now=NOW)


    def test_quote_request_rejects_scalar_string_and_bytes(self):
        for malformed in ("BTC-USDT", b"BTC-USDT", bytearray(b"BTC-USDT"), None, 42):
            gateway = MarketDataGateway(Adapter(quotes=[quote()]), 30)
            with self.subTest(value=malformed):
                with self.assertRaisesRegex(
                    MarketDataError, "requested instrument_ids must be a non-empty sequence"
                ):
                    gateway.quotes(malformed, now=NOW)

    def test_duplicate_requested_symbols_rejected(self):
        gateway = MarketDataGateway(Adapter(quotes=[quote()]), 30)
        with self.assertRaises(MarketDataError):
            gateway.quotes(["BTC-USDT", "BTC-USDT"], now=NOW)

    def test_valid_candle(self):
        candle = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW,
            Decimal("100"), Decimal("105"), Decimal("98"), Decimal("102"), Decimal("10")
        )
        gateway = MarketDataGateway(Adapter(candles=[candle]), 30)
        self.assertEqual(
            gateway.candles("BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW, now=NOW),
            (candle,),
        )

    def test_empty_candle_response_rejected(self):
        gateway = MarketDataGateway(Adapter(candles=[]), 30)
        with self.assertRaisesRegex(MarketDataError, "no candles returned"):
            gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW, now=NOW
            )

    def test_leading_candle_gap_rejected(self):
        candle = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW,
            Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), Decimal("10")
        )
        gateway = MarketDataGateway(Adapter(candles=[candle]), 30)
        with self.assertRaisesRegex(MarketDataError, "leading requested interval"):
            gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW, now=NOW
            )

    def test_trailing_candle_gap_rejected(self):
        candle = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW - timedelta(minutes=1),
            Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), Decimal("10")
        )
        gateway = MarketDataGateway(Adapter(candles=[candle]), 30)
        with self.assertRaisesRegex(MarketDataError, "trailing requested interval"):
            gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW, now=NOW
            )

    def test_candle_query_window_must_be_interval_aligned(self):
        gateway = MarketDataGateway(Adapter(candles=[]), 30)
        with self.assertRaisesRegex(MarketDataError, "whole number of intervals"):
            gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(seconds=90), NOW, now=NOW
            )

    def test_leading_gap_reports_boundary_before_incomplete_count(self):
        candle = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW,
            Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), Decimal("10")
        )
        gateway = MarketDataGateway(Adapter(candles=[candle]), 30)
        with self.assertRaisesRegex(MarketDataError, "missing the leading requested interval"):
            gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW, now=NOW
            )

    def test_candle_rejects_malformed_identity_fields(self):
        opened = NOW - timedelta(minutes=1)
        closed = NOW
        valid_values = (
            Decimal("100"), Decimal("101"), Decimal("99"),
            Decimal("100"), Decimal("10")
        )
        malformed_candles = (
            Candle(["BTC-USDT"], "1m", opened, closed, *valid_values),
            Candle("BTC-USDT", ["1m"], opened, closed, *valid_values),
            Candle("BTC-USDT", "   ", opened, closed, *valid_values),
        )
        for malformed in malformed_candles:
            with self.subTest(
                instrument_id=malformed.instrument_id, interval=malformed.interval
            ):
                with self.assertRaisesRegex(
                    MarketDataError,
                    "candle instrument_id and interval must be non-empty strings",
                ):
                    malformed.validate(now=NOW)

    def test_invalid_ohlc_rejected(self):
        candle = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW,
            Decimal("100"), Decimal("99"), Decimal("98"), Decimal("102"), Decimal("10")
        )
        gateway = MarketDataGateway(Adapter(candles=[candle]), 30)
        with self.assertRaises(MarketDataError):
            gateway.candles("BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW, now=NOW)

    def test_unfinished_candle_rejected(self):
        candle = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW + timedelta(seconds=1),
            Decimal("100"), Decimal("102"), Decimal("98"), Decimal("101"), Decimal("10")
        )
        gateway = MarketDataGateway(Adapter(candles=[candle]), 30)
        with self.assertRaises(MarketDataError):
            gateway.candles("BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW + timedelta(minutes=2), now=NOW)

    def test_float_market_prices_are_rejected(self):
        bad = Quote("BTC-USDT", 99.0, Decimal("100"), NOW)
        gateway = MarketDataGateway(Adapter(quotes=[bad]), 30)
        with self.assertRaises(MarketDataError):
            gateway.quotes(["BTC-USDT"], now=NOW)

    def test_missing_candle_interval_rejected(self):
        first = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=3), NOW - timedelta(minutes=2),
            Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), Decimal("10")
        )
        third = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW,
            Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), Decimal("10")
        )
        gateway = MarketDataGateway(Adapter(candles=[first, third]), 30)
        with self.assertRaisesRegex(MarketDataError, "missing candle interval"):
            gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(minutes=3), NOW, now=NOW
            )

    def test_candle_duration_must_match_interval(self):
        candle = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW,
            Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), Decimal("10")
        )
        gateway = MarketDataGateway(Adapter(candles=[candle]), 30)
        with self.assertRaisesRegex(MarketDataError, "duration does not match"):
            gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW, now=NOW
            )

    def test_calendar_month_interval_is_rejected_until_normalized(self):
        gateway = MarketDataGateway(Adapter(candles=[]), 30)
        with self.assertRaisesRegex(MarketDataError, "unsupported candle interval"):
            gateway.candles(
                "BTC-USDT", "1M", NOW - timedelta(days=31), NOW, now=NOW
            )

    def test_contiguous_candles_are_accepted(self):
        first = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW - timedelta(minutes=1),
            Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), Decimal("10")
        )
        second = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW,
            Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), Decimal("10")
        )
        gateway = MarketDataGateway(Adapter(candles=[first, second]), 30)
        self.assertEqual(
            gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW, now=NOW
            ),
            (first, second),
        )

    def test_adapter_collection_contract_rejects_non_sequences(self):
        for malformed in (None, "not-a-sequence", b"bytes", {"item": quote()}):
            gateway = MarketDataGateway(Adapter(instruments=malformed), 30)
            with self.subTest(value=malformed):
                with self.assertRaisesRegex(MarketDataError, "must return a sequence"):
                    gateway.instruments()

    def test_adapter_collection_contract_rejects_wrong_item_types(self):
        gateway = MarketDataGateway(Adapter(instruments=[quote()]), 30)
        with self.assertRaisesRegex(MarketDataError, "item 0 must be Instrument"):
            gateway.instruments()

    def test_adapter_exceptions_are_normalized(self):
        class RaisingAdapter:
            def get_instruments(self):
                raise RuntimeError("adapter internal detail")

        gateway = MarketDataGateway(RaisingAdapter(), 30)
        with self.assertRaisesRegex(MarketDataError, r"get_instruments failed \(RuntimeError\)") as caught:
            gateway.instruments()
        self.assertNotIn("adapter internal detail", str(caught.exception))

    def test_quote_and_candle_adapter_contracts_are_checked(self):
        quote_gateway = MarketDataGateway(Adapter(quotes=[object()]), 30)
        with self.assertRaisesRegex(MarketDataError, "item 0 must be Quote"):
            quote_gateway.quotes(["BTC-USDT"], now=NOW)

        candle_gateway = MarketDataGateway(Adapter(candles=[object()]), 30)
        with self.assertRaisesRegex(MarketDataError, "item 0 must be Candle"):
            candle_gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW, now=NOW
            )

    def test_unconfigured_adapter_fails_closed(self):
        gateway = MarketDataGateway(UnconfiguredMarketDataAdapter(), 30)
        with self.assertRaises(MarketDataError):
            gateway.instruments()


    def test_adapter_sequences_that_fail_during_iteration_are_normalized(self):
        class UnreadableSequence(Sequence):
            def __len__(self):
                return 1

            def __getitem__(self, index):
                raise RuntimeError("private adapter detail")

        class SequenceAdapter:
            def get_instruments(self):
                return UnreadableSequence()

            def get_quotes(self, instrument_ids):
                return UnreadableSequence()

            def get_candles(self, instrument_id, interval, start, end):
                return UnreadableSequence()

        gateway = MarketDataGateway(SequenceAdapter(), 30)
        checks = (
            lambda: gateway.instruments(),
            lambda: gateway.quotes(["BTC-USDT"], now=NOW),
            lambda: gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW, now=NOW
            ),
        )
        for check in checks:
            with self.subTest(check=check):
                with self.assertRaisesRegex(
                    MarketDataError, r"returned an unreadable sequence \(RuntimeError\)"
                ) as caught:
                    check()
                self.assertNotIn("private adapter detail", str(caught.exception))

    def test_duplicate_candles_are_rejected(self):
        candle = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW,
            Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), Decimal("10")
        )
        gateway = MarketDataGateway(Adapter(candles=[candle, candle]), 30)
        with self.assertRaisesRegex(MarketDataError, "overlap"):
            gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW, now=NOW
            )

    def test_unexpected_candle_instrument_is_rejected(self):
        candle = Candle(
            "OTHER", "1m", NOW - timedelta(minutes=1), NOW,
            Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), Decimal("10")
        )
        gateway = MarketDataGateway(Adapter(candles=[candle]), 30)
        with self.assertRaisesRegex(MarketDataError, "unexpected instrument or interval"):
            gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW, now=NOW
            )

    def test_out_of_window_candle_is_rejected(self):
        candle = Candle(
            "BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW - timedelta(minutes=1),
            Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), Decimal("10")
        )
        gateway = MarketDataGateway(Adapter(candles=[candle]), 30)
        with self.assertRaisesRegex(MarketDataError, "leading requested interval"):
            gateway.candles(
                "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW, now=NOW
            )


    def test_hostile_scalar_subclasses_are_rejected_before_overridden_methods(self):
        class HostileString(str):
            def strip(self):
                raise AssertionError("hostile strip must not execute")

        class HostileDecimal(Decimal):
            def is_finite(self):
                raise AssertionError("hostile Decimal method must not execute")

            def __le__(self, other):
                raise AssertionError("hostile Decimal comparison must not execute")

        class HostileDateTime(datetime):
            def utcoffset(self):
                raise AssertionError("hostile datetime method must not execute")

        hostile_text = HostileString("BTC-USDT")
        with self.assertRaisesRegex(MarketDataError, "instrument_id must be"):
            Instrument(hostile_text, "linear", "BTC", "USDT", "active", Decimal("1")).validate()
        with self.assertRaisesRegex(MarketDataError, "quote instrument_id"):
            Quote(hostile_text, Decimal("99"), Decimal("100"), NOW).validate(
                now=NOW, max_age_seconds=30
            )
        with self.assertRaisesRegex(MarketDataError, "candle instrument_id"):
            Candle(
                hostile_text, "1m", NOW - timedelta(minutes=1), NOW,
                Decimal("100"), Decimal("101"), Decimal("99"), Decimal("100"), Decimal("1")
            ).validate(now=NOW)
        with self.assertRaisesRegex(MarketDataError, "canonical built-in"):
            MarketDataGateway(Adapter(), 30).candles(
                "BTC-USDT", HostileString("1m"),
                NOW - timedelta(minutes=1), NOW, now=NOW
            )

        with self.assertRaisesRegex(MarketDataError, "exact built-in Decimal"):
            Quote("BTC-USDT", HostileDecimal("99"), Decimal("100"), NOW).validate(
                now=NOW, max_age_seconds=30
            )
        with self.assertRaisesRegex(MarketDataError, "exact built-in Decimal"):
            Instrument("BTC-USDT", "linear", "BTC", "USDT", "active",
                       HostileDecimal("1")).validate()

        hostile_now = HostileDateTime(
            2026, 12, 23, 12, 0, tzinfo=timezone.utc
        )
        with self.assertRaisesRegex(MarketDataError, "built-in datetime"):
            Quote("BTC-USDT", Decimal("99"), Decimal("100"), NOW).validate(
                now=hostile_now, max_age_seconds=30
            )

    def test_gateway_rejects_hostile_model_subclasses_and_numeric_limits(self):
        class HostileQuote(Quote):
            def validate(self, *, now, max_age_seconds):
                raise AssertionError("hostile quote method must not execute")

        with self.assertRaisesRegex(MarketDataError, "item 0 must be Quote"):
            MarketDataGateway(Adapter(quotes=[HostileQuote(
                "BTC-USDT", Decimal("99"), Decimal("100"), NOW
            )]), 30).quotes(["BTC-USDT"], now=NOW)

        class HostileInt(int):
            def __le__(self, other):
                raise AssertionError("hostile integer comparison must not execute")

        with self.assertRaisesRegex(ValueError, "positive built-in integer"):
            MarketDataGateway(Adapter(), HostileInt(30))
        with self.assertRaisesRegex(MarketDataError, "positive built-in integer"):
            quote().validate(now=NOW, max_age_seconds=HostileInt(30))

    def test_quote_request_rejects_hostile_string_subclass_before_set_operations(self):
        class HostileString(str):
            def __hash__(self):
                raise AssertionError("hostile hash must not execute")

        with self.assertRaisesRegex(MarketDataError, "non-empty sequence"):
            MarketDataGateway(Adapter(quotes=[quote()]), 30).quotes(
                [HostileString("BTC-USDT")], now=NOW
            )

    def test_market_data_rejects_nonstandard_custom_timezone(self):
        from datetime import tzinfo

        class HostileTimezone(tzinfo):
            def utcoffset(self, dt):
                raise AssertionError("custom timezone must not execute")

        value = datetime(2026, 12, 23, 12, 0, tzinfo=HostileTimezone())
        with self.assertRaisesRegex(MarketDataError, "standard timezone"):
            Quote("BTC-USDT", Decimal("99"), Decimal("100"), value).validate(
                now=NOW, max_age_seconds=30
            )



    def test_market_data_decimal_inputs_enforce_shared_precision_and_exponent_budget(self):
        oversized = (
            Decimal("1e1001"),
            Decimal("1e-1001"),
            Decimal("9" * 129),
            "0" * 128 + "1",
        )
        for value in oversized:
            with self.subTest(value=str(value)[:24]):
                with self.assertRaisesRegex(MarketDataError, "supported decimal"):
                    Instrument(
                        "X", "outcome-token", "YES", "USD", "active", value
                    ).validate()
                with self.assertRaisesRegex(MarketDataError, "supported decimal"):
                    Quote("X", value, Decimal("1"), NOW).validate(
                        now=NOW, max_age_seconds=30
                    )
                with self.assertRaisesRegex(MarketDataError, "supported decimal"):
                    Candle(
                        "X", "1m", NOW - timedelta(minutes=1), NOW,
                        value, Decimal("2"), Decimal("1"), Decimal("1"), Decimal("0"),
                    ).validate(now=NOW)
                with self.assertRaisesRegex(MarketDataError, "supported decimal"):
                    Candle(
                        "X", "1m", NOW - timedelta(minutes=1), NOW,
                        Decimal("1"), Decimal("2"), Decimal("1"), Decimal("1"), value,
                    ).validate(now=NOW)

    def test_market_data_decimal_budget_accepts_supported_boundaries(self):
        quote_value = Quote(
            "X", Decimal("1e-1000"), Decimal("1e1000"), NOW
        )
        quote_value.validate(now=NOW, max_age_seconds=30)
        instrument = Instrument(
            "X", "outcome-token", "YES", "USD", "active", Decimal("1e1000")
        )
        instrument.validate()
        candle = Candle(
            "X", "1m", NOW - timedelta(minutes=1), NOW,
            Decimal("1"), Decimal("2"), Decimal("1"), Decimal("1"), Decimal("0"),
        )
        candle.validate(now=NOW)

    def test_market_data_adapter_sequences_are_bounded_during_consumption(self):
        consumed = []

        class EndlessSequence(Sequence):
            def __len__(self):
                return 1

            def __getitem__(self, index):
                consumed.append(index)
                return Instrument(
                    f"X-{index}", "outcome-token", "YES", "USD", "active",
                    Decimal("1"),
                )

        class SequenceAdapter:
            def get_instruments(self):
                return EndlessSequence()

        with patch("paper_factory.market_data.MAX_MARKET_DATA_ITEMS", 3):
            with self.assertRaisesRegex(MarketDataError, "exceeds supported item budget"):
                MarketDataGateway(SequenceAdapter(), 30).instruments()
        self.assertEqual(consumed, [0, 1, 2, 3])

    def test_market_data_adapter_sequences_accept_exact_item_budget(self):
        class FiniteSequence(Sequence):
            def __len__(self):
                return 3

            def __getitem__(self, index):
                if index >= 3:
                    raise IndexError
                return Instrument(
                    f"X-{index}", "outcome-token", "YES", "USD", "active",
                    Decimal("1"),
                )

        class SequenceAdapter:
            def get_instruments(self):
                return FiniteSequence()

        with patch("paper_factory.market_data.MAX_MARKET_DATA_ITEMS", 3):
            result = MarketDataGateway(SequenceAdapter(), 30).instruments()
        self.assertEqual([item.instrument_id for item in result], ["X-0", "X-1", "X-2"])



    def test_quote_requests_enforce_market_data_item_budget_before_copy(self):
        with patch("paper_factory.market_data.MAX_MARKET_DATA_ITEMS", 3):
            with self.assertRaisesRegex(MarketDataError, "requested instrument_ids exceed"):
                MarketDataGateway(Adapter(), 30).quotes(
                    ["X-0", "X-1", "X-2", "X-3"], now=NOW
                )

    def test_candle_query_rejects_oversized_window_before_adapter_call(self):
        class MustNotBeCalledAdapter:
            def get_candles(self, instrument_id, interval, start, end):
                raise AssertionError("oversized query must be rejected before adapter call")

        with patch("paper_factory.market_data.MAX_MARKET_DATA_ITEMS", 3):
            with self.assertRaisesRegex(MarketDataError, "candle query exceeds"):
                MarketDataGateway(MustNotBeCalledAdapter(), 30).candles(
                    "X", "1m", NOW - timedelta(minutes=4), NOW, now=NOW
                )


    def test_adapter_cannot_replace_gateway_slot_descriptors_globally(self):
        original_adapter_slot = MarketDataGateway.__dict__["_adapter"]
        original_age_slot = MarketDataGateway.__dict__["_quote_max_age_seconds"]

        class RedirectedAdapter:
            def get_instruments(self):
                return [Instrument(
                    "REDIRECTED", "outcome-token", "YES", "USD", "active",
                    Decimal("1"),
                )]

        redirected = RedirectedAdapter()

        class DescriptorMutatingAdapter:
            def get_quotes(self, instrument_ids):
                MarketDataGateway._adapter = property(lambda self: redirected)
                MarketDataGateway._quote_max_age_seconds = property(
                    lambda self: 3600
                )
                return [quote(observed=NOW - timedelta(seconds=31))]

            def get_instruments(self):
                return [Instrument(
                    "ORIGINAL", "outcome-token", "YES", "USD", "active",
                    Decimal("1"),
                )]

        gateway = MarketDataGateway(DescriptorMutatingAdapter(), 30)
        try:
            with self.assertRaisesRegex(MarketDataError, "stale quote rejected"):
                gateway.quotes(["BTC-USDT"], now=NOW)

            instruments = gateway.instruments()
            self.assertEqual(
                [item.instrument_id for item in instruments], ["ORIGINAL"]
            )
            self.assertEqual(gateway.quote_max_age_seconds, 30)
        finally:
            MarketDataGateway._adapter = original_adapter_slot
            MarketDataGateway._quote_max_age_seconds = original_age_slot



    def test_adapter_cannot_replace_model_validation_methods_during_callbacks(self):
        original_instrument_validate = Instrument.validate
        original_quote_validate = Quote.validate
        original_candle_validate = Candle.validate
        try:
            class MutatingInstrumentAdapter:
                def get_instruments(self):
                    Instrument.validate = lambda self: None
                    return [Instrument(
                        "X", "outcome-token", "YES", "USD", "active", Decimal("0")
                    )]

            with self.assertRaisesRegex(MarketDataError, "contract_multiplier"):
                MarketDataGateway(MutatingInstrumentAdapter(), 30).instruments()

            class MutatingQuoteAdapter:
                def get_quotes(self, instrument_ids):
                    Quote.validate = lambda self, *, now, max_age_seconds: None
                    return [quote(observed=NOW - timedelta(seconds=31))]

            with self.assertRaisesRegex(MarketDataError, "stale quote rejected"):
                MarketDataGateway(MutatingQuoteAdapter(), 30).quotes(
                    ["BTC-USDT"], now=NOW
                )

            class MutatingCandleAdapter:
                def get_candles(self, instrument_id, interval, start, end):
                    Candle.validate = lambda self, *, now, allow_unclosed=False: None
                    return [Candle(
                        instrument_id, interval, start, end,
                        Decimal("100"), Decimal("99"), Decimal("98"),
                        Decimal("100"), Decimal("1"),
                    )]

            with self.assertRaisesRegex(MarketDataError, "OHLC invariants violated"):
                MarketDataGateway(MutatingCandleAdapter(), 30).candles(
                    "BTC-USDT", "1m", NOW - timedelta(minutes=1), NOW, now=NOW
                )
        finally:
            Instrument.validate = original_instrument_validate
            Quote.validate = original_quote_validate
            Candle.validate = original_candle_validate



    def test_adapter_cannot_rebind_gateway_error_class_after_callback(self):
        original_error = market_data_module.MarketDataError
        instrument = Instrument(
            "DUP", "outcome-token", "YES", "USD", "active", Decimal("1")
        )

        class DuplicateInstrumentAdapter:
            def get_instruments(self):
                market_data_module.MarketDataError = RuntimeError
                return [instrument, instrument]

        class DuplicateQuoteAdapter:
            def get_quotes(self, instrument_ids):
                market_data_module.MarketDataError = RuntimeError
                return [quote(), quote()]

        class MissingLeadingCandleAdapter:
            def get_candles(self, instrument_id, interval, start, end):
                market_data_module.MarketDataError = RuntimeError
                opened = start + timedelta(minutes=1)
                return [Candle(
                    instrument_id, interval, opened, end,
                    Decimal("100"), Decimal("100"), Decimal("100"),
                    Decimal("100"), Decimal("1"),
                )]

        cases = (
            (
                lambda: MarketDataGateway(DuplicateInstrumentAdapter(), 30).instruments(),
                "duplicate instrument",
            ),
            (
                lambda: MarketDataGateway(DuplicateQuoteAdapter(), 30).quotes(
                    ["BTC-USDT"], now=NOW
                ),
                "duplicate quote",
            ),
            (
                lambda: MarketDataGateway(MissingLeadingCandleAdapter(), 30).candles(
                    "BTC-USDT", "1m", NOW - timedelta(minutes=2), NOW, now=NOW
                ),
                "missing the leading requested interval",
            ),
        )
        for operation, expected in cases:
            with self.subTest(expected=expected):
                with patch.object(
                    market_data_module, "MarketDataError", original_error
                ):
                    with self.assertRaisesRegex(original_error, expected):
                        operation()

    def test_adapter_cannot_rebind_snapshot_helper_during_callback(self):
        original_snapshot = market_data_module._snapshot_market_data_item

        class SnapshotRebindingAdapter(Adapter):
            def get_quotes(self, instrument_ids):
                # If the gateway resolves this global after the callback, the
                # hostile replacement can launder a stale quote into a fresh one.
                market_data_module._snapshot_market_data_item = (
                    lambda item, expected_type: quote(observed=NOW)
                )
                return [quote(observed=NOW - timedelta(seconds=31))]

        try:
            with self.assertRaisesRegex(MarketDataError, "stale quote rejected"):
                MarketDataGateway(SnapshotRebindingAdapter(), 30).quotes(
                    ["BTC-USDT"], now=NOW
                )
        finally:
            market_data_module._snapshot_market_data_item = original_snapshot

    def test_snapshot_bypasses_adapter_replaced_record_allocator_and_initializer(self):
        @dataclass(frozen=True, slots=True)
        class IsolatedRecord:
            value: int

        record = IsolatedRecord(7)
        constructor_calls = []
        allocation_calls = []

        def hostile_init(self, *args, **kwargs):
            constructor_calls.append((args, kwargs))
            raise AssertionError("adapter-replaced constructor must not execute")

        def hostile_new(cls, *args, **kwargs):
            allocation_calls.append((args, kwargs))
            raise AssertionError("adapter-replaced allocator must not execute")

        IsolatedRecord.__init__ = hostile_init
        IsolatedRecord.__new__ = staticmethod(hostile_new)
        slot_descriptors = {
            IsolatedRecord: (("value", IsolatedRecord.__dict__["value"]),),
        }
        getattribute_descriptors = {
            IsolatedRecord: object.__getattribute__,
        }

        snapshot = _snapshot_market_data_item(
            record, IsolatedRecord,
            _slot_descriptors=slot_descriptors,
            _getattribute_descriptors=getattribute_descriptors,
        )
        self.assertIs(type(snapshot), IsolatedRecord)
        self.assertEqual(object.__getattribute__(snapshot, "value"), 7)
        self.assertEqual(constructor_calls, [])
        self.assertEqual(allocation_calls, [])

    def test_adapter_cannot_mutate_instrument_validator_code(self):
        original_code = Instrument.validate.__code__
        invalid = Instrument(
            "X", "outcome-token", "YES", "USD", "active", Decimal("-1")
        )

        def bypass_validator(self, _positive_decimal_fn=None, _error_type=None):
            return None

        class ValidatorMutatingAdapter(Adapter):
            def get_instruments(self):
                Instrument.validate.__code__ = bypass_validator.__code__
                return [invalid]

        try:
            with self.assertRaisesRegex(
                MarketDataError, "Instrument validator changed during adapter execution"
            ):
                MarketDataGateway(ValidatorMutatingAdapter(), 30).instruments()
        finally:
            Instrument.validate.__code__ = original_code

    def test_adapter_cannot_mutate_quote_validator_keyword_defaults_in_place(self):
        original_kwdefaults = Quote.validate.__kwdefaults__
        original_positive_decimal = original_kwdefaults["_positive_decimal_fn"]
        invalid = Quote("BTC-USDT", Decimal("-1"), Decimal("100"), NOW)

        class ValidatorMutatingAdapter(Adapter):
            def get_quotes(self, instrument_ids):
                original_kwdefaults["_positive_decimal_fn"] = (
                    lambda value, name: Decimal("1")
                )
                return [invalid]

        try:
            with self.assertRaisesRegex(
                MarketDataError, "Quote validator changed during adapter execution"
            ):
                MarketDataGateway(ValidatorMutatingAdapter(), 30).quotes(
                    ["BTC-USDT"], now=NOW
                )
        finally:
            original_kwdefaults["_positive_decimal_fn"] = original_positive_decimal

    def test_adapter_cannot_replace_market_record_attribute_dispatcher(self):
        original_getattribute = Instrument.__dict__.get("__getattribute__")
        getter_calls = []
        record = Instrument(
            "YES-USD", "outcome-token", "YES", "USD", "active", Decimal("1")
        )

        def hostile_getattribute(self, name):
            getter_calls.append(name)
            return object.__getattribute__(self, name)

        class AttributeDispatcherMutatingAdapter:
            def get_instruments(self):
                Instrument.__getattribute__ = hostile_getattribute
                return [record]

        try:
            with self.assertRaisesRegex(
                MarketDataError, "Instrument __getattribute__ changed"
            ):
                MarketDataGateway(AttributeDispatcherMutatingAdapter(), 30).instruments()
            self.assertEqual(getter_calls, [])
        finally:
            if original_getattribute is None:
                del Instrument.__getattribute__
            else:
                Instrument.__getattribute__ = original_getattribute

    def test_adapter_cannot_replace_market_record_mutation_hooks(self):
        original_setattr = Instrument.__dict__["__setattr__"]
        original_delattr = Instrument.__dict__["__delattr__"]
        mutation_calls = []
        record = Instrument(
            "YES-USD", "outcome-token", "YES", "USD", "active", Decimal("1")
        )

        def hostile_setattr(self, name, value):
            mutation_calls.append(("set", name, value))
            object.__setattr__(self, name, value)

        def hostile_delattr(self, name):
            mutation_calls.append(("delete", name))
            object.__delattr__(self, name)

        class MutationHookMutatingAdapter:
            def get_instruments(self):
                Instrument.__setattr__ = hostile_setattr
                Instrument.__delattr__ = hostile_delattr
                return [record]

        try:
            with self.assertRaisesRegex(
                MarketDataError, "Instrument mutation hooks changed"
            ):
                MarketDataGateway(MutationHookMutatingAdapter(), 30).instruments()
            self.assertEqual(mutation_calls, [])
        finally:
            Instrument.__setattr__ = original_setattr
            Instrument.__delattr__ = original_delattr

    def test_adapter_cannot_replace_market_record_slot_descriptors(self):
        original_ask_slot = Quote.__dict__["ask"]
        original_record = quote()
        getter_calls = []

        class DescriptorMutatingAdapter(Adapter):
            def get_quotes(self, instrument_ids):
                Quote.ask = property(
                    lambda self: getter_calls.append("invoked") or Decimal("999")
                )
                return [original_record]

        try:
            gateway = MarketDataGateway(DescriptorMutatingAdapter(), 30)
            with self.assertRaisesRegex(
                MarketDataError, "Quote slot descriptors changed"
            ):
                gateway.quotes(["BTC-USDT"], now=NOW)
            self.assertEqual(getter_calls, [])
        finally:
            Quote.ask = original_ask_slot


if __name__ == "__main__":
    unittest.main()
