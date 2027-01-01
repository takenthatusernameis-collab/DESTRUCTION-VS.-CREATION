import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from paper_factory.gamma_store import GammaDiscoveryStore
from paper_factory.gamma_scan import (run_all_gamma_partitions, run_gamma_partition,
                                       run_gamma_catalogue)
from paper_factory.polymarket import GammaDiscoveryAdapter, GammaDiscoveryError
from paper_factory.public_http import PublicDataTransportError


class FakeGammaClient:
    host = "gamma-api.polymarket.com"
    routes = {"events": "/events/keyset", "markets": "/markets/keyset"}

    def __init__(self, pages):
        self.pages = dict(pages)
        self.calls = []

    def get_json(self, route, params):
        key = (route, params.get("version"), params.get("closed"), params.get("after_cursor"))
        self.calls.append(key)
        if key not in self.pages:
            raise AssertionError(f"unexpected request: {key}")
        return self.pages[key]


def event(event_id):
    return {"id": event_id, "slug": event_id, "markets": []}


def market(market_id):
    return {
        "id": market_id, "version": "v1", "conditionId": "condition-" + market_id,
        "events": [], "outcomes": '["YES","NO"]',
        "clobTokenIds": '["' + market_id + '-yes","' + market_id + '-no"]',
        "active": True, "closed": False, "archived": False,
        "acceptingOrders": True, "enableOrderBook": True,
    }


class GammaScanTests(unittest.TestCase):
    def adapter(self, client):
        return GammaDiscoveryAdapter(
            client, page_size=2,
            clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
        )

    def test_partition_persists_each_page_and_resume_skips_completed_scan(self):
        client = FakeGammaClient({
            ("events", "v1", False, None): {
                "events": [event("e1")], "next_cursor": "cursor-1",
            },
            ("events", "v1", False, "cursor-1"): {
                "events": [event("e2")], "next_cursor": None,
            },
        })
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            result = run_gamma_partition(
                self.adapter(client), store, "events", "v1", closed=False,
            )
            self.assertTrue(result.complete)
            self.assertEqual((result.pages, result.records_seen, result.unique_events), (2, 2, 2))
            again = run_gamma_partition(
                self.adapter(FakeGammaClient({})), store, "events", "v1", closed=False,
            )
            self.assertEqual(again, result)

    def test_failed_next_request_leaves_last_committed_checkpoint_resumable(self):
        class ResetAfterCommittedPage(FakeGammaClient):
            def get_json(self, route, params):
                if params.get("after_cursor") == "cursor-1":
                    raise PublicDataTransportError(
                        "public market-data GET failed: Connection reset by peer"
                    )
                return super().get_json(route, params)

        first_client = ResetAfterCommittedPage({
            ("markets", "v1", True, None): {
                "markets": [market("m1")], "next_cursor": "cursor-1",
            },
        })
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            with self.assertRaisesRegex(GammaDiscoveryError, "Connection reset by peer"):
                run_gamma_partition(
                    self.adapter(first_client), store, "markets", "v1", closed=True,
                )
            checkpoint = store.load_checkpoint(
                "markets", "v1", closed=True, page_size=2,
            )
            self.assertEqual(checkpoint.after_cursor, "cursor-1")
            resumed_client = FakeGammaClient({
                ("markets", "v1", True, "cursor-1"): {
                    "markets": [market("m2")], "next_cursor": None,
                },
            })
            result = run_gamma_partition(
                self.adapter(resumed_client), store, "markets", "v1", closed=True,
            )
            self.assertTrue(result.complete)
            self.assertEqual((result.pages, result.unique_markets, result.unique_tokens), (2, 2, 4))

    def test_all_eight_partitions_are_enumerated(self):
        class EmptyClient(FakeGammaClient):
            def get_json(self, route, params):
                self.calls.append((route, params["version"], params["closed"], None))
                return {route: [], "next_cursor": None}

        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            clients = []
            def factory():
                client = EmptyClient({})
                clients.append(client)
                return self.adapter(client)
            results = run_all_gamma_partitions(factory, store)
            self.assertEqual(len(results), 8)
            self.assertEqual(
                {(r.collection, r.protocol_version, r.closed) for r in results},
                {(c, v, closed) for c in ("events", "markets")
                 for v in ("v1", "v2") for closed in (False, True)},
            )
            self.assertTrue(all(result.complete for result in results))


    def test_catalogue_runner_reconciles_all_partitions_and_reports_page_hashes(self):
        class EmptyClient(FakeGammaClient):
            def get_json(self, route, params):
                self.calls.append((route, params["version"], params["closed"], None))
                return {route: [], "next_cursor": None}

        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            clients = []
            def factory():
                client = EmptyClient({})
                clients.append(client)
                return self.adapter(client)

            report = run_gamma_catalogue(factory, store)
            payload = report.to_dict()
            self.assertTrue(report.complete)
            self.assertTrue(payload["reconciliation"]["complete"])
            self.assertEqual(
                set(payload["legacy_payload_compaction"]),
                {"gamma_pages", "gamma_events", "gamma_markets"},
            )
            self.assertTrue(all(
                item["complete"] for item in payload["legacy_payload_compaction"].values()
            ))
            self.assertEqual(len(payload["partitions"]), 8)
            self.assertEqual(payload["raw_page_hash_count"], 8)
            self.assertTrue(all(len(item["page_hashes"]) == 1
                                for item in payload["partitions"]))
            self.assertEqual(payload["reconciliation"]["conflict_count"], 0)


    def test_ingestion_completion_is_separate_from_rejected_record_acceptance(self):
        class OneRejectedRecordClient(FakeGammaClient):
            def get_json(self, route, params):
                self.calls.append((route, params["version"], params["closed"], None))
                if route == "events" and params["version"] == "v1":
                    return {"events": [{"id": 123}], "next_cursor": None}
                return {route: [], "next_cursor": None}

        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")

            def factory():
                return self.adapter(OneRejectedRecordClient({}))

            report = run_gamma_catalogue(factory, store)
            payload = report.to_dict()
            rejected_partition = next(
                item for item in report.partitions
                if item.collection == "events"
                and item.protocol_version == "v1"
                and item.closed is False
            )

            self.assertTrue(report.ingestion_complete)
            self.assertFalse(report.complete)
            self.assertTrue(rejected_partition.ingestion_complete)
            self.assertFalse(rejected_partition.complete)
            self.assertTrue(payload["ingestion_complete"])
            self.assertFalse(payload["complete"])
            self.assertTrue(payload["reconciliation"]["ingestion_complete"])
            self.assertFalse(payload["reconciliation"]["complete"])
            self.assertEqual(payload["reconciliation"]["rejected_records"], 2)


if __name__ == "__main__":
    unittest.main()
