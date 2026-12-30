import json
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from paper_factory.polymarket_history import (
    PriceHistoryError,
    PriceHistoryQuery,
    PolymarketPriceHistoryClient,
    _canonical_hash,
    _parse_point,
)


class Headers(dict):
    pass


class Response:
    def __init__(self, payload, url):
        self.body = json.dumps(payload).encode()
        self.url = url
        self.headers = Headers({"Content-Type": "application/json"})

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def geturl(self):
        return self.url

    def read(self, size=-1):
        return self.body[:size]


class SequenceOpener:
    def __init__(self, pages):
        self.pages = list(pages)
        self.requests = []

    def __call__(self, request, timeout):
        self.requests.append(request)
        payload = self.pages.pop(0)
        return Response(payload, request.full_url)


def point(timestamp, price="0.5"):
    return {"timestamp": timestamp, "price": price, "resolution_seconds": 60}


class PriceHistoryQueryTests(unittest.TestCase):
    def test_requires_exactly_one_window_selector(self):
        for kwargs in ({}, {"interval": "1d", "start": 1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(PriceHistoryError):
                PriceHistoryQuery("123", **kwargs)

    def test_rejects_v1_parameters_and_invalid_intervals_by_construction(self):
        with self.assertRaises(PriceHistoryError):
            PriceHistoryQuery("123", interval="1h", bucket_seconds=30)
        with self.assertRaises(PriceHistoryError):
            PriceHistoryQuery("123", interval="1h", limit=10_001)

    def test_explicit_window_is_limited_to_fifteen_days(self):
        with self.assertRaisesRegex(PriceHistoryError, "15 days"):
            PriceHistoryQuery("123", start=1, end=1 + 15 * 86400 + 1)

    def test_rejects_non_string_and_unhashable_interval_values(self):
        for interval in (["1d"], {"interval": "1d"}, 1):
            with self.subTest(interval=interval), self.assertRaisesRegex(
                PriceHistoryError, "unsupported price-history interval"
            ):
                PriceHistoryQuery("123", interval=interval)

    def test_cursor_is_passed_unchanged_and_v1_offset_is_never_used(self):
        query = PriceHistoryQuery("123", interval="1d")
        params = query.params("opaque+/cursor==")
        self.assertEqual(params["cursor"], "opaque+/cursor==")
        self.assertNotIn("offset", params)
        self.assertNotIn("market", params)
        self.assertNotIn("fidelity", params)


class PriceHistoryClientTests(unittest.TestCase):
    def test_provenance_hash_distinguishes_json_numbers_from_strings(self):
        numeric = {"data": [{"price": Decimal("0.1")}]}
        textual = {"data": [{"price": "0.1"}]}
        integer = {"data": [{"price": 1}]}
        decimal_integer = {"data": [{"price": Decimal("1")}]}
        self.assertNotEqual(_canonical_hash(numeric), _canonical_hash(textual))
        self.assertNotEqual(_canonical_hash(integer), _canonical_hash(decimal_integer))

    def test_float_price_is_rejected_at_parser_trust_boundary(self):
        with self.assertRaisesRegex(PriceHistoryError, "exact JSON decimal precision"):
            _parse_point(
                {"timestamp": 100, "price": 0.1, "resolution_seconds": 60},
                token_id="123",
                retrieved_at=datetime(2026, 12, 30, tzinfo=timezone.utc),
                response_hash="a" * 64,
                page_index=0,
            )

    def test_numeric_json_prices_preserve_all_decimal_digits(self):
        class RawResponse:
            def __init__(self, body, url):
                self.body = body
                self.url = url
                self.headers = Headers({"Content-Type": "application/json"})
            def __enter__(self): return self
            def __exit__(self, *_): return False
            def geturl(self): return self.url
            def read(self, size=-1): return self.body[:size]

        class RawOpener:
            def __call__(self, request, timeout):
                return RawResponse(
                    b'{"data":[{"timestamp":100,"price":0.12345678901234567890123456789,'
                    b'"resolution_seconds":60}],"pagination":{"next_cursor":null}}',
                    request.full_url,
                )

        rows, _ = PolymarketPriceHistoryClient(opener=RawOpener()).fetch_all(
            PriceHistoryQuery("123", interval="1d")
        )
        self.assertEqual(
            rows[0].price, Decimal("0.12345678901234567890123456789")
        )

    def test_fetches_all_cursor_pages_and_records_page_provenance(self):
        opener = SequenceOpener([
            {"data": [point(100, "0.4")], "pagination": {"next_cursor": "opaque-cursor"}},
            {"data": [point(200, "0.6")], "pagination": {"next_cursor": None}},
        ])
        client = PolymarketPriceHistoryClient(opener=opener)
        rows, coverage = client.fetch_all(PriceHistoryQuery("123", interval="1d"))
        self.assertEqual([row.timestamp for row in rows], [100, 200])
        self.assertEqual(coverage.pages, 2)
        self.assertEqual(coverage.point_count, 2)
        self.assertTrue(coverage.terminal_cursor_reached)
        self.assertEqual(len(set(coverage.response_hashes)), 2)
        self.assertEqual(coverage.cursor_chain, ("opaque-cursor",))
        self.assertIn(("token_id", "123"), coverage.request_parameters)
        self.assertIn(("interval", "1d"), coverage.request_parameters)
        second_query = parse_qs(urlsplit(opener.requests[1].full_url).query)
        self.assertEqual(second_query["cursor"], ["opaque-cursor"])
        self.assertNotIn("offset", second_query)

    def test_rejects_duplicate_timestamps_across_pages(self):
        opener = SequenceOpener([
            {"data": [point(100)], "pagination": {"next_cursor": "next"}},
            {"data": [point(100)], "pagination": {"next_cursor": None}},
        ])
        with self.assertRaisesRegex(PriceHistoryError, "duplicate"):
            PolymarketPriceHistoryClient(opener=opener).fetch_all(
                PriceHistoryQuery("123", interval="1d")
            )

    def test_rejects_cursor_loop(self):
        opener = SequenceOpener([
            {"data": [point(100)], "pagination": {"next_cursor": "same"}},
            {"data": [point(200)], "pagination": {"next_cursor": "same"}},
        ])
        with self.assertRaisesRegex(PriceHistoryError, "loop"):
            PolymarketPriceHistoryClient(opener=opener).fetch_all(
                PriceHistoryQuery("123", interval="1d")
            )

    def test_rejects_malformed_envelope_and_price(self):
        malformed = SequenceOpener([{"history": [point(100)]}])
        with self.assertRaisesRegex(PriceHistoryError, "data envelope"):
            PolymarketPriceHistoryClient(opener=malformed).fetch_all(
                PriceHistoryQuery("123", interval="1d")
            )
        invalid_price = SequenceOpener([
            {"data": [point(100, "1.01")], "pagination": {"next_cursor": None}}
        ])
        with self.assertRaisesRegex(PriceHistoryError, "\\[0, 1\\]"):
            PolymarketPriceHistoryClient(opener=invalid_price).fetch_all(
                PriceHistoryQuery("123", interval="1d")
            )

    def test_rejects_future_or_out_of_order_points(self):
        from datetime import datetime, timezone
        future = int(datetime.now(timezone.utc).timestamp()) + 3600
        opener = SequenceOpener([
            {"data": [point(future)], "pagination": {"next_cursor": None}}
        ])
        with self.assertRaisesRegex(PriceHistoryError, "future-dated"):
            PolymarketPriceHistoryClient(opener=opener).fetch_all(
                PriceHistoryQuery("123", interval="1d")
            )

    def test_rejects_points_outside_explicit_window(self):
        before_start = SequenceOpener([
            {"data": [point(99)], "pagination": {"next_cursor": None}}
        ])
        with self.assertRaisesRegex(PriceHistoryError, "precedes requested start"):
            PolymarketPriceHistoryClient(opener=before_start).fetch_all(
                PriceHistoryQuery("123", start=100, end=200)
            )
        at_exclusive_end = SequenceOpener([
            {"data": [point(200)], "pagination": {"next_cursor": None}}
        ])
        with self.assertRaisesRegex(PriceHistoryError, "exclusive end"):
            PolymarketPriceHistoryClient(opener=at_exclusive_end).fetch_all(
                PriceHistoryQuery("123", start=100, end=200)
            )

    def test_empty_history_is_not_reported_as_coverage(self):
        opener = SequenceOpener([
            {"data": [], "pagination": {"next_cursor": None}}
        ])
        with self.assertRaisesRegex(PriceHistoryError, "no observations"):
            PolymarketPriceHistoryClient(opener=opener).fetch_all(
                PriceHistoryQuery("123", interval="1d")
            )


if __name__ == "__main__":
    unittest.main()
