import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from paper_factory.polymarket import GammaDiscoveryAdapter
from paper_factory.gamma_store import GammaDiscoveryStore, GammaStoreError


class FakeGammaClient:
    host = "gamma-api.polymarket.com"
    routes = {"events": "/events/keyset", "markets": "/markets/keyset"}

    def __init__(self, pages):
        self.pages = dict(pages)

    def get_json(self, route, params):
        key = (route, params.get("version"), params.get("closed"), params.get("after_cursor"))
        return self.pages[key]


def sample_market(market_id="m1"):
    return {
        "id": market_id, "version": "v1", "conditionId": "condition-" + market_id,
        "events": [{"id": "event-1"}],
        "outcomes": '["YES","NO"]', "clobTokenIds": '["token-' + market_id + '-yes","token-' + market_id + '-no"]',
        "active": True, "closed": False, "archived": False,
        "acceptingOrders": True, "enableOrderBook": True,
    }


class GammaStoreTests(unittest.TestCase):
    def _page(self, client):
        adapter = GammaDiscoveryAdapter(
            client, page_size=2,
            clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
        )
        return next(adapter.iter_keyset("markets", "v1", closed=False))

    def test_atomic_page_storage_and_checkpoint_resume(self):
        page = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": "cursor-1",
            },
        }))
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            store.save_page(page)
            self.assertEqual(store.counts("markets", "v1", closed=False, page_size=2),
                             {"pages": 1, "events": 0, "markets": 1, "tokens": 2})
            restored = store.load_checkpoint("markets", "v1", closed=False, page_size=2)
            self.assertEqual(restored.to_json(), page.checkpoint.to_json())

            second = FakeGammaClient({
                ("markets", "v1", False, "cursor-1"): {
                    "markets": [sample_market("m2")], "next_cursor": None,
                },
            })
            resumed = GammaDiscoveryAdapter(
                second, page_size=2,
                clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
            )
            next_page = next(resumed.iter_keyset(
                "markets", "v1", closed=False, checkpoint=restored
            ))
            store.save_page(next_page)
            self.assertEqual(store.counts("markets", "v1", closed=False, page_size=2),
                             {"pages": 2, "events": 0, "markets": 2, "tokens": 4})
            self.assertTrue(store.load_checkpoint(
                "markets", "v1", closed=False, page_size=2
            ).complete)

    def test_rejects_skipped_cursor_and_rolls_back_page(self):
        first = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": "expected",
            },
        }))
        second = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market("m2")], "next_cursor": None,
            },
        }))
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            store.save_page(first)
            with self.assertRaisesRegex(GammaStoreError, "does not continue"):
                store.save_page(second)
            self.assertEqual(store.counts("markets", "v1", closed=False, page_size=2)["pages"], 1)
            checkpoint = store.load_checkpoint("markets", "v1", closed=False, page_size=2)
            self.assertEqual(checkpoint.after_cursor, "expected")

    def test_rejects_tampered_raw_page_without_writing(self):
        page = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": None,
            },
        }))
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            from dataclasses import replace
            with self.assertRaisesRegex(GammaStoreError, "hashes do not agree"):
                store.save_page(replace(page, raw_json='{"markets":[]}'))
            self.assertEqual(store.counts("markets", "v1", closed=False, page_size=2)["pages"], 0)
            bad_receipt = replace(page.receipt, next_cursor="unrelated-cursor")
            with self.assertRaisesRegex(GammaStoreError, "counters or cursor"):
                store.save_page(replace(page, receipt=bad_receipt))


if __name__ == "__main__":
    unittest.main()
