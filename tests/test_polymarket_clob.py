from __future__ import annotations

import json
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.request import Request

from paper_factory.polymarket_clob import (
    PolymarketClobClient,
    PolymarketClobError,
    parse_order_book,
)


NOW = datetime(2026, 12, 31, 12, 0, 0, tzinfo=timezone.utc)
ASSET = "12345678901234567890"


def book_payload(**changes):
    payload = {
        "market": "0xcondition",
        "asset_id": ASSET,
        "timestamp": str(int(NOW.timestamp())),
        "hash": "source-book-hash",
        "bids": [
            {"price": "0.49", "size": "20"},
            {"price": "0.48", "size": "30"},
        ],
        "asks": [
            {"price": "0.51", "size": "10"},
            {"price": "0.52", "size": "25"},
        ],
        "min_order_size": "5",
        "tick_size": "0.01",
        "neg_risk": False,
        "last_trade_price": "0.50",
    }
    payload.update(changes)
    return payload


class FakeResponse:
    status = 200
    headers = {"Content-Type": "application/json", "Content-Encoding": "identity"}

    def __init__(self, body: bytes, url: str):
        self.body = body
        self.url = url

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def geturl(self):
        return self.url

    def read(self, size=-1):
        return self.body if size < 0 else self.body[:size]


class PolymarketClobTests(unittest.TestCase):
    def parse(self, payload=None, **kwargs):
        return parse_order_book(
            book_payload() if payload is None else payload,
            expected_asset_id=ASSET,
            retrieved_at=NOW,
            max_age_seconds=15,
            **kwargs,
        )

    def test_parses_exact_order_book_and_provenance(self):
        result = self.parse()
        self.assertEqual(result.best_bid, Decimal("0.49"))
        self.assertEqual(result.best_ask, Decimal("0.51"))
        self.assertEqual(result.spread, Decimal("0.02"))
        self.assertEqual(result.bids[1].size, Decimal("30"))
        self.assertEqual(result.minimum_order_size, Decimal("5"))
        self.assertEqual(result.tick_size, Decimal("0.01"))
        self.assertEqual(result.response_sha256, self.parse().response_sha256)
        self.assertEqual(result.age_seconds, Decimal("0"))

    def test_accepts_empty_side_but_does_not_invent_liquidity(self):
        result = self.parse(book_payload(bids=[]))
        self.assertIsNone(result.best_bid)
        self.assertIsNone(result.spread)
        self.assertEqual(result.asks[0].price, Decimal("0.51"))

    def test_rejects_wrong_asset_identity(self):
        with self.assertRaisesRegex(PolymarketClobError, "does not match"):
            self.parse(book_payload(asset_id="other"))

    def test_rejects_stale_book(self):
        payload = book_payload(timestamp=str(int((NOW - timedelta(seconds=16)).timestamp())))
        with self.assertRaisesRegex(PolymarketClobError, "stale"):
            self.parse(payload)

    def test_rejects_future_timestamp_beyond_clock_skew(self):
        payload = book_payload(timestamp=str(int((NOW + timedelta(seconds=6)).timestamp())))
        with self.assertRaisesRegex(PolymarketClobError, "future"):
            self.parse(payload)

    def test_allows_small_future_clock_skew(self):
        payload = book_payload(timestamp=str(int((NOW + timedelta(seconds=5)).timestamp())))
        self.assertEqual(self.parse(payload).age_seconds, Decimal("-5.0"))

    def test_rejects_crossed_or_locked_book(self):
        payload = book_payload(
            bids=[{"price": "0.51", "size": "1"}],
            asks=[{"price": "0.51", "size": "1"}],
        )
        with self.assertRaisesRegex(PolymarketClobError, "crossed or locked"):
            self.parse(payload)

    def test_rejects_unsorted_bids(self):
        payload = book_payload(bids=[
            {"price": "0.48", "size": "1"},
            {"price": "0.49", "size": "1"},
        ])
        with self.assertRaisesRegex(PolymarketClobError, "canonical order"):
            self.parse(payload)

    def test_rejects_duplicate_price_levels(self):
        payload = book_payload(bids=[
            {"price": "0.49", "size": "1"},
            {"price": "0.49", "size": "2"},
        ])
        with self.assertRaisesRegex(PolymarketClobError, "duplicate"):
            self.parse(payload)

    def test_rejects_float_prices_to_preserve_exactness(self):
        payload = book_payload(bids=[{"price": 0.49, "size": "1"}])
        with self.assertRaisesRegex(PolymarketClobError, "exact decimal"):
            self.parse(payload)

    def test_rejects_nonpositive_sizes_and_invalid_prices(self):
        for level in (
            {"price": "0.49", "size": "0"},
            {"price": "1.01", "size": "1"},
            {"price": "-0.01", "size": "1"},
        ):
            with self.subTest(level=level):
                with self.assertRaises(PolymarketClobError):
                    self.parse(book_payload(bids=[level]))

    def test_rejects_prices_that_violate_declared_tick_size(self):
        for changes in (
            {"bids": [{"price": "0.455", "size": "20"}]},
            {"asks": [{"price": "0.515", "size": "10"}]},
            {
                "tick_size": "0.025",
                "bids": [{"price": "0.49", "size": "20"}],
            },
        ):
            with self.subTest(changes=changes):
                with self.assertRaisesRegex(PolymarketClobError, "multiple of tick_size"):
                    self.parse(book_payload(**changes))

    def test_accepts_exact_decimal_multiple_of_non_power_tick(self):
        payload = book_payload(
            bids=[{"price": "0.475", "size": "20"}],
            asks=[{"price": "0.525", "size": "10"}],
            tick_size="0.025",
        )
        result = self.parse(payload)
        self.assertEqual(result.best_bid, Decimal("0.475"))
        self.assertEqual(result.best_ask, Decimal("0.525"))

    def test_rejects_invalid_book_metadata(self):
        for changes in (
            {"min_order_size": "0"},
            {"tick_size": "0"},
            {"tick_size": "1.01"},
            {"neg_risk": 0},
            {"hash": ""},
            {"market": ""},
            {"timestamp": "not-an-epoch"},
        ):
            with self.subTest(changes=changes):
                with self.assertRaises(PolymarketClobError):
                    self.parse(book_payload(**changes))

    def test_rejects_unreasonable_age_limit_and_asset(self):
        with self.assertRaisesRegex(PolymarketClobError, "positive built-in integer"):
            parse_order_book(
                book_payload(), expected_asset_id=ASSET,
                retrieved_at=NOW, max_age_seconds=True,
            )
        with self.assertRaises(PolymarketClobError):
            parse_order_book(
                book_payload(), expected_asset_id=" ",
                retrieved_at=NOW, max_age_seconds=15,
            )

    def test_client_uses_only_public_get_book_route(self):
        captured = {}

        def opener(request: Request, timeout: int):
            captured["method"] = request.get_method()
            captured["url"] = request.full_url
            captured["timeout"] = timeout
            body = json.dumps(book_payload()).encode("utf-8")
            return FakeResponse(body, request.full_url.split("?", 1)[0])

        client = PolymarketClobClient(timeout_seconds=7, opener=opener)
        result = client.get_order_book(ASSET, now=NOW)
        self.assertEqual(captured["method"], "GET")
        self.assertEqual(captured["url"], f"https://clob.polymarket.com/book?token_id={ASSET}")
        self.assertEqual(captured["timeout"], 7)
        self.assertEqual(result.asset_id, ASSET)

    def test_client_rejects_boolean_transport_limits(self):
        with self.assertRaisesRegex(ValueError, "timeout_seconds"):
            PolymarketClobClient(timeout_seconds=True)
        with self.assertRaisesRegex(ValueError, "max_response_bytes"):
            PolymarketClobClient(max_response_bytes=True)

    def test_parser_rejects_non_datetime_retrieval_time(self):
        with self.assertRaisesRegex(PolymarketClobError, "standard UTC timezone"):
            parse_order_book(
                book_payload(), expected_asset_id=ASSET,
                retrieved_at=False, max_age_seconds=15,
            )

    def test_client_rejects_unconfigured_asset_response(self):
        def opener(request: Request, timeout: int):
            payload = book_payload(asset_id="different")
            return FakeResponse(json.dumps(payload).encode(), request.full_url.split("?", 1)[0])

        with self.assertRaisesRegex(PolymarketClobError, "does not match"):
            PolymarketClobClient(opener=opener).get_order_book(ASSET, now=NOW)


if __name__ == "__main__":
    unittest.main()
