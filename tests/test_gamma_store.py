import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from paper_factory.polymarket import GammaCheckpoint, GammaDiscoveryAdapter, GammaDiscoveryError
from paper_factory.gamma_store import GammaDiscoveryStore, GammaStoreError
from paper_factory.gamma_payload import (
    _exceeds_utf8_byte_limit, decode_payload, encode_payload,
)
from paper_factory.public_http import PublicResponseSizeLimitError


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

    def test_compact_encoder_does_not_traverse_normalized_history_arrays(self):
        class ExplodingHistory:
            def __iter__(self):
                raise AssertionError("normalized history must not be traversed per page")

            def __len__(self):
                raise AssertionError("normalized history must not be measured per page")

            def __bool__(self):
                raise AssertionError("normalized history must not be inspected per page")

        history = ExplodingHistory()
        checkpoint = GammaCheckpoint(
            collection="markets",
            protocol_version="v1",
            closed=False,
            page_size=2,
            pages_completed=1,
            records_seen=1,
            seen_fingerprints=history,
            page_hashes=history,
            cursor_history=history,
            effective_page_size=2,
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            encoded = store._encode_checkpoint_head(checkpoint)
        restored = GammaCheckpoint.from_json(encoded)
        self.assertTrue(restored.compact_storage)
        self.assertEqual(restored.pages_completed, 1)
        self.assertEqual(restored.records_seen, 1)
        self.assertEqual(restored.seen_fingerprints, ())
        self.assertEqual(restored.page_hashes, ())
        self.assertEqual(restored.cursor_history, ())

    def test_compact_encoder_still_validates_scalar_checkpoint_fields(self):
        checkpoint = GammaCheckpoint(
            collection="markets",
            protocol_version="v1",
            closed=False,
            page_size=0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            with self.assertRaisesRegex(
                GammaStoreError, "checkpoint page_size must be a positive exact integer"
            ):
                store._encode_checkpoint_head(checkpoint)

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
                             {"pages": 1, "events": 0, "markets": 1, "tokens": 2, "rejected_records": 0})
            restored = store.load_checkpoint("markets", "v1", closed=False, page_size=2)
            self.assertFalse(restored.compact_storage)
            self.assertFalse(page.checkpoint.compact_storage)
            self.assertEqual(restored.pages_completed, page.checkpoint.pages_completed)
            self.assertEqual(restored.records_seen, page.checkpoint.records_seen)
            self.assertEqual(restored.page_hashes, (page.receipt.page_sha256,))
            summary = store.progress_summary(page_size=2)
            self.assertEqual(summary["partition_count"], 8)
            self.assertEqual(summary["started_partition_count"], 1)
            self.assertFalse(summary["checkpoint_claimed_ingestion_complete"])
            self.assertFalse(summary["ingestion_complete_verified"])
            self.assertFalse(summary["conflict_free_complete"])
            self.assertEqual(summary["checkpoint_rejected_records_total"], 0)
            self.assertFalse(summary["checkpoint_claimed_rejection_free"])
            self.assertFalse(summary["catalogue_acceptance_verified"])
            self.assertIn("persisted rejection-ledger reconciliation",
                          summary["checkpoint_validation_scope"])
            market_partition = next(
                item for item in summary["partitions"]
                if item["collection"] == "markets"
                and item["protocol_version"] == "v1"
                and item["closed"] is False
            )
            self.assertTrue(market_partition["checkpoint_json_valid"])
            self.assertTrue(market_partition["checkpoint_summary_valid"])
            self.assertIsNotNone(market_partition["checkpoint_schema_version"])
            self.assertEqual(market_partition["pages_completed"], 1)
            self.assertEqual(market_partition["page_hash_count"], 1)
            self.assertIsNotNone(market_partition["current_cursor_sha256"])
            self.assertNotIn("cursor-1", json.dumps(summary))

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
                             {"pages": 2, "events": 0, "markets": 2, "tokens": 4, "rejected_records": 0})
            self.assertTrue(store.load_checkpoint(
                "markets", "v1", closed=False, page_size=2
            ).complete)

    def test_adaptive_request_limit_is_audited_and_checkpoint_resumes(self):
        class SizeLimitedClient(FakeGammaClient):
            def __init__(self, pages):
                super().__init__(pages)
                self.calls = []

            def get_json(self, route, params):
                self.calls.append(dict(params))
                if params["limit"] > 25:
                    raise PublicResponseSizeLimitError("decompressed response too large")
                return super().get_json(route, params)

        clock = lambda: datetime(2026, 12, 23, tzinfo=timezone.utc)
        first_client = SizeLimitedClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market("m1")],
                "next_cursor": "cursor-1",
            },
        })
        progress_events = []
        first_adapter = GammaDiscoveryAdapter(
            first_client, page_size=100, clock=clock,
            progress_callback=progress_events.append,
        )

        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            first_page = next(first_adapter.iter_keyset(
                "markets", "v1", closed=False, on_page=store.save_page,
                on_checkpoint=store.save_checkpoint,
            ))
            self.assertEqual(first_client.calls and
                             [call["limit"] for call in first_client.calls],
                             [100, 50, 25])
            self.assertEqual(first_page.receipt.request_limit, 25)
            self.assertEqual(first_page.checkpoint.page_size, 100)
            checkpoint_after_page = store.load_checkpoint(
                "markets", "v1", closed=False, page_size=100
            )
            self.assertEqual(checkpoint_after_page.effective_page_size, 25)

            import sqlite3
            db = sqlite3.connect(Path(tmp) / "gamma.sqlite")
            try:
                receipt = json.loads(db.execute(
                    "SELECT receipt_json FROM gamma_pages"
                ).fetchone()[0])
            finally:
                db.close()
            self.assertEqual(receipt["request_limit"], 25)
            self.assertEqual(receipt["request_attempts"], [100, 50, 25])
            self.assertEqual(receipt["size_limit_failures"], 2)
            page_event = next(
                event for event in progress_events if event["event"] == "page_processed"
            )
            metrics = page_event["persistence_metrics"]
            self.assertEqual(
                set(metrics),
                {"checkpoint_serialization_ms", "checkpoint_json_bytes",
                 "receipt_serialization_ms", "receipt_json_bytes", "sqlite_transaction_ms",
                 "payload_compression_ms", "raw_payload_bytes",
                 "stored_payload_bytes", "payload_compression_ratio"},
            )
            self.assertTrue(all(isinstance(value, (int, float)) and value >= 0
                                for value in metrics.values()))
            self.assertGreaterEqual(page_event["page_processing_ms"], 0)
            self.assertGreaterEqual(page_event["persistence_callback_ms"], 0)

            checkpoint = store.load_checkpoint(
                "markets", "v1", closed=False, page_size=100
            )
            resumed_client = SizeLimitedClient({
                ("markets", "v1", False, "cursor-1"): {
                    "markets": [sample_market("m2")],
                    "next_cursor": None,
                },
            })
            resumed_adapter = GammaDiscoveryAdapter(
                resumed_client, page_size=100, clock=clock
            )
            second_page = next(resumed_adapter.iter_keyset(
                "markets", "v1", closed=False,
                checkpoint=checkpoint, on_page=store.save_page,
            ))
            self.assertEqual(
                [call["limit"] for call in resumed_client.calls],
                [25],
            )
            self.assertEqual(resumed_client.calls[-1]["after_cursor"], "cursor-1")
            self.assertEqual(second_page.receipt.request_limit, 25)
            self.assertTrue(second_page.checkpoint.complete)
            self.assertEqual(
                store.counts("markets", "v1", closed=False, page_size=100)["markets"],
                2,
            )

    def test_compact_restore_reclassifies_legacy_event_parser_rows_atomically(self):
        raw_event = {
            "id": "event-with-partial-market-summary",
            "markets": [{"id": "embedded-market-without-version"}],
        }
        adapter = GammaDiscoveryAdapter(
            FakeGammaClient({
                ("events", "v1", False, None): {
                    "events": [raw_event], "next_cursor": None,
                },
            }),
            page_size=2,
            clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
        )
        # Compact mode requires an explicit page-persistence callback;
        # this fixture persists the page immediately below to emulate the
        # previous parser's durable state.
        page = next(adapter.iter_keyset(
            "events", "v1", closed=False, compact_checkpoint_storage=True,
            on_page=lambda _: None,
        ))

        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            store.save_page(page)
            scan_id = store.scan_id("events", "v1", False, 2)
            original_page_hash = page.receipt.page_sha256
            rejected_raw = json.dumps(
                raw_event, sort_keys=True, separators=(",", ":"),
                ensure_ascii=False, allow_nan=False,
            )
            with closing(sqlite3.connect(database)) as db, db:
                row = db.execute(
                    "SELECT checkpoint_json FROM gamma_scans WHERE scan_id=?",
                    (scan_id,),
                ).fetchone()
                legacy_head = json.loads(row[0])
                legacy_head["records_seen"] = 0
                legacy_head["rejected_records"] = 1
                db.execute(
                    """UPDATE gamma_scans SET parser_revision=1, checkpoint_json=?
                       WHERE scan_id=?""",
                    (json.dumps(legacy_head, sort_keys=True, separators=(",", ":")), scan_id),
                )
                receipt_row = db.execute(
                    "SELECT receipt_json FROM gamma_pages WHERE scan_id=? AND page_number=1",
                    (scan_id,),
                ).fetchone()
                legacy_receipt = json.loads(receipt_row[0])
                legacy_receipt.update({
                    "parser_revision": 1, "unique_count": 0,
                    "duplicate_count": 0, "rejected_count": 1,
                })
                db.execute(
                    "UPDATE gamma_pages SET receipt_json=? WHERE scan_id=? AND page_number=1",
                    (json.dumps(legacy_receipt, sort_keys=True, separators=(",", ":")), scan_id),
                )
                db.execute("DELETE FROM gamma_events WHERE scan_id=?", (scan_id,))
                db.execute(
                    """INSERT OR REPLACE INTO gamma_rejected_records
                       (scan_id,page_number,item_index,raw_json,reason)
                       VALUES(?,1,0,?,?)""",
                    (
                        scan_id, rejected_raw,
                        "GammaDiscoveryError: old parser required nested market version",
                    ),
                )

            restored = store.load_checkpoint(
                "events", "v1", closed=False, page_size=2
            )
            self.assertTrue(restored.complete)
            self.assertEqual(
                (restored.records_seen, restored.duplicate_records, restored.rejected_records),
                (0, 0, 1),
            )
            self.assertEqual(restored.page_hashes, (original_page_hash,))
            with closing(sqlite3.connect(database)) as db:
                scan = db.execute(
                    "SELECT parser_revision, checkpoint_json FROM gamma_scans WHERE scan_id=?",
                    (scan_id,),
                ).fetchone()
                receipt = json.loads(db.execute(
                    "SELECT receipt_json FROM gamma_pages WHERE scan_id=? AND page_number=1",
                    (scan_id,),
                ).fetchone()[0])
                history = db.execute(
                    """SELECT from_revision, to_revision, page_count,
                              previous_records_seen, previous_rejected_records,
                              current_records_seen, current_rejected_records,
                              raw_page_hash_chain_sha256
                       FROM gamma_parser_revision_history WHERE scan_id=?""",
                    (scan_id,),
                ).fetchone()
                prior_receipt = json.loads(db.execute(
                    """SELECT receipt_json FROM gamma_parser_receipt_history
                       WHERE scan_id=? AND from_revision=1 AND page_number=1""",
                    (scan_id,),
                ).fetchone()[0])
                prior_rejection = db.execute(
                    """SELECT raw_json, reason FROM gamma_parser_rejection_history
                       WHERE scan_id=? AND from_revision=1 AND page_number=1 AND item_index=0""",
                    (scan_id,),
                ).fetchone()
                raw_page_hash = db.execute(
                    "SELECT raw_sha256 FROM gamma_pages WHERE scan_id=? AND page_number=1",
                    (scan_id,),
                ).fetchone()[0]
            self.assertEqual(scan[0], 2)
            self.assertEqual(json.loads(scan[1])["records_seen"], 0)
            self.assertEqual(json.loads(scan[1])["rejected_records"], 1)
            self.assertEqual(receipt["parser_revision"], 2)
            self.assertEqual((receipt["unique_count"], receipt["rejected_count"]), (0, 1))
            self.assertEqual(prior_receipt["rejected_count"], 1)
            self.assertEqual(prior_rejection[0], rejected_raw)
            self.assertIn("old parser", prior_rejection[1])
            self.assertEqual(tuple(history[:7]), (1, 2, 1, 0, 1, 0, 1))
            self.assertEqual(len(history[7]), 64)
            self.assertEqual(raw_page_hash, original_page_hash)

            # A second restore is idempotent and does not add another migration.
            again = store.load_checkpoint("events", "v1", closed=False, page_size=2)
            self.assertEqual((again.records_seen, again.rejected_records), (0, 1))
            with closing(sqlite3.connect(database)) as db:
                self.assertEqual(
                    db.execute(
                        "SELECT COUNT(*) FROM gamma_parser_revision_history WHERE scan_id=?",
                        (scan_id,),
                    ).fetchone()[0],
                    1,
                )

    def test_persists_rejected_raw_items_and_validation_reasons(self):
        client = FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [
                    sample_market("valid"),
                    {"id": "broken", "version": "v1", "outcomes": '["YES"]',
                     "clobTokenIds": '["duplicate","duplicate"]'},
                ],
                "next_cursor": "cursor-next",
            },
        })
        page = self._page(client)
        # _page reads the first page from the supplied client and retains both
        # the valid identity and the malformed raw record.
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            store.save_page(page)
            counts = store.counts("markets", "v1", closed=False, page_size=2)
            self.assertEqual(counts["markets"], 1)
            self.assertEqual(counts["rejected_records"], 1)
            checkpoint = store.load_checkpoint(
                "markets", "v1", closed=False, page_size=2
            )
            self.assertEqual(checkpoint.rejected_records, 1)
            resumed_client = FakeGammaClient({
                ("markets", "v1", False, "cursor-next"): {
                    "markets": [sample_market("after-restart")],
                    "next_cursor": None,
                },
            })
            resumed_adapter = GammaDiscoveryAdapter(
                resumed_client, page_size=2,
                clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
            )
            resumed_page = next(resumed_adapter.iter_keyset(
                "markets", "v1", closed=False, checkpoint=checkpoint
            ))
            store.save_page(resumed_page)
            self.assertEqual(resumed_page.checkpoint.rejected_records, 1)
            self.assertTrue(resumed_page.checkpoint.complete)
            counts = store.counts("markets", "v1", closed=False, page_size=2)
            self.assertEqual(counts["markets"], 2)
            self.assertEqual(counts["rejected_records"], 1)
            import sqlite3
            db = sqlite3.connect(Path(tmp) / "gamma.sqlite")
            try:
                row = db.execute(
                    "SELECT raw_json, reason FROM gamma_rejected_records"
                ).fetchone()
            finally:
                db.close()
            self.assertEqual(json.loads(row[0])["id"], "broken")
            self.assertIn("duplicate", row[1])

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


    def test_save_page_rejects_hostile_mutated_checkpoint_history_before_callbacks(self):
        page = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": None,
            },
        }))

        class ExplodingHistory:
            def __bool__(self):
                raise AssertionError("hostile history truthiness must not execute")

            def __getitem__(self, _index):
                raise AssertionError("hostile history indexing must not execute")

        object.__setattr__(page.checkpoint, "page_hashes", ExplodingHistory())
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            with self.assertRaisesRegex(GammaStoreError, "page_hashes must be an exact tuple"):
                store.save_page(page)
            self.assertEqual(
                store.counts("markets", "v1", closed=False, page_size=2)["pages"], 0
            )

    def test_save_checkpoint_rejects_hostile_compact_history_before_truthiness(self):
        checkpoint = GammaCheckpoint(
            collection="markets", protocol_version="v1", closed=False, page_size=2,
            compact_storage=True,
        )

        class ExplodingHistory:
            def __bool__(self):
                raise AssertionError("hostile compact history truthiness must not execute")

        object.__setattr__(checkpoint, "seen_fingerprints", ExplodingHistory())
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            with self.assertRaisesRegex(
                GammaStoreError, "history containers must be exact tuples"
            ):
                store.save_checkpoint(checkpoint)
            self.assertIsNone(
                store.load_checkpoint("markets", "v1", closed=False, page_size=2)
            )

    def test_save_page_rejects_hostile_mutated_checkpoint_scalar_before_comparison(self):
        page = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": None,
            },
        }))

        class HostileInt(int):
            def __le__(self, _other):
                raise AssertionError("hostile scalar comparison must not execute")

        object.__setattr__(page.checkpoint, "page_size", HostileInt(2))
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            with self.assertRaisesRegex(GammaStoreError, "page_size must be a positive exact integer"):
                store.save_page(page)
            self.assertEqual(
                store.counts("markets", "v1", closed=False, page_size=2)["pages"], 0
            )

    def test_rejects_mutated_identity_hash_before_persisting_page(self):
        page = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": None,
            },
        }))
        object.__setattr__(page.records[0], "raw_sha256", "0" * 64)
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            with self.assertRaisesRegex(
                GammaStoreError, "fields do not match its canonical raw payload"
            ):
                store.save_page(page)
            counts = store.counts("markets", "v1", closed=False, page_size=2)
            self.assertEqual(counts["pages"], 0)
            self.assertEqual(counts["markets"], 0)

    def test_rejects_mutated_identity_semantics_before_persisting_page(self):
        page = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": None,
            },
        }))
        # Frozen dataclasses are not a trust boundary: object.__setattr__ and
        # deserialization can still produce internally inconsistent records.
        object.__setattr__(page.records[0], "outcome_tokens", ())
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            with self.assertRaisesRegex(
                GammaStoreError, "fields do not match its canonical raw payload"
            ):
                store.save_page(page)
            counts = store.counts("markets", "v1", closed=False, page_size=2)
            self.assertEqual(counts["pages"], 0)
            self.assertEqual(counts["markets"], 0)

    def test_compact_checkpoint_head_is_persisted_and_reconstructed(self):
        page = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": "cursor-1",
            },
        }))
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            store.save_page(page)
            db = sqlite3.connect(database)
            try:
                encoded = db.execute("SELECT checkpoint_json FROM gamma_scans").fetchone()[0]
            finally:
                db.close()
            head = json.loads(encoded)
            self.assertEqual(head["schema_version"], 4)
            self.assertEqual(head["storage_format"], "normalized")
            self.assertNotIn("page_hashes", head)
            self.assertNotIn("seen_fingerprints", head)
            self.assertNotIn("cursor_history", head)
            self.assertLess(len(encoded.encode("utf-8")), 512)
            restored = store.load_checkpoint("markets", "v1", closed=False, page_size=2)
            self.assertFalse(restored.compact_storage)
            self.assertFalse(page.checkpoint.compact_storage)
            self.assertEqual(page.checkpoint.page_hashes, (page.receipt.page_sha256,))
            self.assertEqual(
                page.checkpoint.seen_fingerprints,
                ((page.records[0].market_id, page.records[0].raw_sha256),),
            )
            self.assertEqual(page.checkpoint.cursor_history, ("cursor-1",))
            self.assertEqual(restored.pages_completed, page.checkpoint.pages_completed)
            self.assertEqual(restored.records_seen, page.checkpoint.records_seen)
            self.assertEqual(restored.page_hashes, (page.receipt.page_sha256,))
            self.assertEqual(len(restored.seen_fingerprints), page.checkpoint.records_seen)

    def test_adapter_emits_compact_scalar_checkpoints_without_copying_history(self):
        page_count = 3000
        pages = {}
        for index in range(page_count):
            cursor = None if index == 0 else f"cursor-{index - 1}"
            pages[("events", "v1", False, cursor)] = {
                "events": [{"id": f"event-{index}", "markets": []}],
                "next_cursor": f"cursor-{index}" if index + 1 < page_count else None,
            }
        adapter = GammaDiscoveryAdapter(
            FakeGammaClient(pages),
            page_size=1,
            clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
        )
        scanned = 0
        for page in adapter.iter_keyset("events", "v1", closed=False, on_page=lambda _page: None, compact_checkpoint_storage=True):
            scanned += 1
            self.assertTrue(page.checkpoint.compact_storage)
            self.assertEqual(page.checkpoint.seen_fingerprints, ())
            self.assertEqual(page.checkpoint.page_hashes, ())
            self.assertEqual(page.checkpoint.cursor_history, ())
            self.assertEqual(page.checkpoint.pages_completed, scanned)
        self.assertEqual(scanned, page_count)

    def test_compact_restore_rejects_malformed_receipt_counter_before_comparison(self):
        page = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": None,
            },
        }))
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            store.save_page(page)
            with sqlite3.connect(database) as db:
                encoded = db.execute(
                    "SELECT receipt_json FROM gamma_pages"
                ).fetchone()[0]
                receipt = json.loads(encoded)
                receipt["item_count"] = "1"
                tampered = json.dumps(
                    receipt, sort_keys=True, separators=(",", ":")
                )
                db.execute(
                    "UPDATE gamma_pages SET receipt_json=?", (tampered,)
                )
            with self.assertRaisesRegex(
                GammaStoreError, "receipt item_count is invalid"
            ):
                store.load_checkpoint(
                    "markets", "v1", closed=False, page_size=2
                )

    def test_compact_restore_rejects_repeated_cursor(self):
        pages = {
            ("events", "v1", False, None): {
                "events": [{"id": "event-1", "markets": []}],
                "next_cursor": "cursor-1",
            },
            ("events", "v1", False, "cursor-1"): {
                "events": [{"id": "event-2", "markets": []}],
                "next_cursor": None,
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            adapter = GammaDiscoveryAdapter(
                FakeGammaClient(pages),
                page_size=1,
                clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
            )
            list(adapter.iter_keyset(
                "events", "v1", closed=False, on_page=store.save_page
            ))
            db = sqlite3.connect(database)
            try:
                raw_page = json.loads(db.execute(
                    "SELECT raw_json FROM gamma_pages WHERE page_number=2"
                ).fetchone()[0])
                raw_page["next_cursor"] = "cursor-1"
                raw_json = json.dumps(
                    raw_page, sort_keys=True, separators=(",", ":"),
                    ensure_ascii=False, allow_nan=False,
                )
                digest = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
                receipt = json.loads(db.execute(
                    "SELECT receipt_json FROM gamma_pages WHERE page_number=2"
                ).fetchone()[0])
                receipt["next_cursor"] = "cursor-1"
                receipt["page_sha256"] = digest
                receipt["scan_complete"] = False
                db.execute(
                    """UPDATE gamma_pages
                       SET next_cursor=?, raw_json=?, raw_sha256=?, receipt_json=?
                       WHERE page_number=2""",
                    ("cursor-1", raw_json, digest, json.dumps(
                        receipt, sort_keys=True, separators=(",", ":")
                    )),
                )
                head = json.loads(db.execute(
                    "SELECT checkpoint_json FROM gamma_scans"
                ).fetchone()[0])
                head["after_cursor"] = "cursor-1"
                head["complete"] = False
                db.execute(
                    "UPDATE gamma_scans SET checkpoint_json=?",
                    (json.dumps(head, sort_keys=True, separators=(",", ":")),),
                )
                db.commit()
            finally:
                db.close()
            with self.assertRaisesRegex(GammaStoreError, "cursor repeats"):
                store.load_checkpoint(
                    "events", "v1", closed=False, page_size=1
                )

    def test_thousands_of_pages_persist_and_restore_with_compact_heads(self):
        page_count = 3000
        pages = {}
        for index in range(page_count):
            cursor = None if index == 0 else f"cursor-{index - 1}"
            pages[("events", "v1", False, cursor)] = {
                "events": [{"id": f"event-{index}", "markets": []}],
                "next_cursor": f"cursor-{index}" if index + 1 < page_count else None,
            }
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            adapter = GammaDiscoveryAdapter(
                FakeGammaClient(pages),
                page_size=1,
                clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
            )
            page_metrics = []

            def persist(page):
                page_metrics.append(store.save_page(page))

            scanned = sum(
                1 for _ in adapter.iter_keyset(
                    "events", "v1", closed=False, on_page=persist
                )
            )
            self.assertEqual(scanned, page_count)
            self.assertEqual(len(page_metrics), page_count)
            checkpoint_sizes = [
                metric["checkpoint_json_bytes"] for metric in page_metrics
            ]
            self.assertTrue(all(0 < size < 512 for size in checkpoint_sizes))
            self.assertLessEqual(sum(checkpoint_sizes), page_count * 512)
            self.assertLessEqual(
                max(checkpoint_sizes) - min(checkpoint_sizes), 32
            )
            restored = store.load_checkpoint(
                "events", "v1", closed=False, page_size=1
            )
            self.assertTrue(restored.complete)
            self.assertEqual(restored.pages_completed, page_count)
            self.assertEqual(restored.records_seen, page_count)
            self.assertEqual(len(restored.page_hashes), page_count)
            self.assertEqual(len(restored.cursor_history), page_count - 1)

    def test_compact_restore_streams_sqlite_ledgers_without_fetchall(self):
        page_count = 64
        pages = {}
        for index in range(page_count):
            cursor = None if index == 0 else f"cursor-{index - 1}"
            pages[("events", "v1", False, cursor)] = {
                "events": [{"id": f"event-{index}", "markets": []}, {}],
                "next_cursor": f"cursor-{index}" if index + 1 < page_count else None,
            }
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            adapter = GammaDiscoveryAdapter(
                FakeGammaClient(pages),
                page_size=2,
                clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
            )
            self.assertEqual(sum(
                1 for _ in adapter.iter_keyset(
                    "events", "v1", closed=False, on_page=store.save_page
                )
            ), page_count)

            original_connect = store._connect

            class NoFetchAllCursor:
                def __init__(self, cursor):
                    self.cursor = cursor

                def __iter__(self):
                    return self

                def __next__(self):
                    return next(self.cursor)

                def fetchone(self):
                    return self.cursor.fetchone()

                def fetchall(self):
                    raise AssertionError("compact restore must stream SQLite rows, not fetchall()")

                def __getattr__(self, name):
                    return getattr(self.cursor, name)

            class NoFetchAllConnection:
                def __init__(self, connection):
                    self.connection = connection

                def execute(self, *args, **kwargs):
                    return NoFetchAllCursor(self.connection.execute(*args, **kwargs))

                def close(self):
                    self.connection.close()

                def __getattr__(self, name):
                    return getattr(self.connection, name)

            store._connect = lambda: NoFetchAllConnection(original_connect())
            try:
                restored = store.load_checkpoint(
                    "events", "v1", closed=False, page_size=2
                )
            finally:
                store._connect = original_connect

            self.assertTrue(restored.complete)
            self.assertEqual(restored.pages_completed, page_count)
            self.assertEqual(restored.records_seen, page_count)
            self.assertEqual(len(restored.seen_fingerprints), page_count)
            self.assertEqual(restored.rejected_records, page_count)

    def test_compact_checkpoint_serialized_size_does_not_scale_with_history(self):
        digest = "a" * 64
        small = GammaCheckpoint(
            collection="events", protocol_version="v1", closed=False, page_size=100,
            after_cursor="cursor-0", pages_completed=1, records_seen=1,
            seen_fingerprints=(("event-0", digest),), page_hashes=(digest,),
            cursor_history=("cursor-0",),
        )
        large = GammaCheckpoint(
            collection="events", protocol_version="v1", closed=False, page_size=100,
            after_cursor="cursor-2998", pages_completed=3000, records_seen=3000,
            seen_fingerprints=tuple(("event-" + str(i), digest) for i in range(3000)),
            page_hashes=tuple(digest for _ in range(3000)),
            cursor_history=tuple("cursor-" + str(i) for i in range(2999)),
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            small_json = store._encode_checkpoint_head(small)
            large_json = store._encode_checkpoint_head(large)
        self.assertLess(len(large_json.encode("utf-8")), 512)
        self.assertLessEqual(len(large_json) - len(small_json), 16)
        self.assertEqual(json.loads(large_json)["schema_version"], 4)

    def test_compact_restore_rejects_receipt_partition_tampering(self):
        page = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": "cursor-1",
            },
        }))
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            store.save_page(page)
            db = sqlite3.connect(database)
            try:
                receipt = json.loads(db.execute("SELECT receipt_json FROM gamma_pages").fetchone()[0])
                receipt["protocol_version"] = "v2"
                db.execute(
                    "UPDATE gamma_pages SET receipt_json=?",
                    (json.dumps(receipt, sort_keys=True, separators=(",", ":")),),
                )
                db.commit()
            finally:
                db.close()
            with self.assertRaisesRegex(GammaStoreError, "partition identity mismatch"):
                store.load_checkpoint("markets", "v1", closed=False, page_size=2)

    def test_compact_restore_rejects_identity_payload_hash_tampering(self):
        page = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": "cursor-1",
            },
        }))
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            store.save_page(page)
            db = sqlite3.connect(database)
            try:
                db.execute(
                    "UPDATE gamma_markets SET raw_json=?",
                    (json.dumps(sample_market("tampered"), sort_keys=True, separators=(",", ":")),),
                )
                db.commit()
            finally:
                db.close()
            with self.assertRaisesRegex(GammaStoreError, "compact checkpoint identity hash mismatch: m1"):
                store.load_checkpoint("markets", "v1", closed=False, page_size=2)

    def test_compact_restore_rejects_rehashed_raw_page_detached_from_identity_ledger(self):
        page = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": "cursor-1",
            },
        }))
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            store.save_page(page)
            db = sqlite3.connect(database)
            try:
                raw_page = json.loads(db.execute(
                    "SELECT raw_json FROM gamma_pages WHERE page_number=1"
                ).fetchone()[0])
                # Keep the market ID and schema valid, but alter the source
                # payload after the normalized identity row has been stored.
                raw_page["markets"][0]["conditionId"] = "coordinated-tamper"
                raw_json = json.dumps(
                    raw_page, sort_keys=True, separators=(",", ":"),
                    ensure_ascii=False, allow_nan=False,
                )
                digest = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
                receipt = json.loads(db.execute(
                    "SELECT receipt_json FROM gamma_pages WHERE page_number=1"
                ).fetchone()[0])
                receipt["page_sha256"] = digest
                db.execute(
                    """UPDATE gamma_pages
                       SET raw_json=?, raw_sha256=?, receipt_json=?
                       WHERE page_number=1""",
                    (raw_json, digest, json.dumps(
                        receipt, sort_keys=True, separators=(",", ":")
                    )),
                )
                db.commit()
            finally:
                db.close()
            with self.assertRaisesRegex(
                GammaStoreError, "raw pages do not reconcile with normalized identity ledger"
            ):
                store.load_checkpoint(
                    "markets", "v1", closed=False, page_size=2
                )

    def test_compact_restore_rejects_effective_limit_mismatch(self):
        adapter = GammaDiscoveryAdapter(
            FakeGammaClient({
                ("markets", "v1", False, None): {
                    "markets": [sample_market()], "next_cursor": "cursor-1",
                },
            }),
            page_size=4,
            clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
        )
        page = next(adapter.iter_keyset("markets", "v1", closed=False))
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            store.save_page(page)
            db = sqlite3.connect(database)
            try:
                head = json.loads(db.execute(
                    "SELECT checkpoint_json FROM gamma_scans"
                ).fetchone()[0])
                # 3 is not reachable from the last successful limit 4 by safe halving.
                head["effective_page_size"] = 3
                db.execute(
                    "UPDATE gamma_scans SET checkpoint_json=?",
                    (json.dumps(head, sort_keys=True, separators=(",", ":")),),
                )
                db.commit()
            finally:
                db.close()
            with self.assertRaisesRegex(GammaStoreError, "safe persisted reduction"):
                store.load_checkpoint("markets", "v1", closed=False, page_size=4)

    def test_compact_restore_rejects_page_limit_discontinuity(self):
        client = FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market("m1")], "next_cursor": "cursor-1",
            },
            ("markets", "v1", False, "cursor-1"): {
                "markets": [sample_market("m2")], "next_cursor": None,
            },
        })
        adapter = GammaDiscoveryAdapter(
            client, page_size=100,
            clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
        )
        pages = list(adapter.iter_keyset("markets", "v1", closed=False))
        self.assertEqual(len(pages), 2)
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            for page in pages:
                store.save_page(page)
            db = sqlite3.connect(database)
            try:
                receipt = json.loads(db.execute(
                    "SELECT receipt_json FROM gamma_pages WHERE page_number=2"
                ).fetchone()[0])
                receipt["request_limit"] = 75
                receipt["request_attempts"] = [75]
                receipt["size_limit_failures"] = 0
                db.execute(
                    "UPDATE gamma_pages SET receipt_json=? WHERE page_number=2",
                    (json.dumps(receipt, sort_keys=True, separators=(",", ":")),),
                )
                head = json.loads(db.execute(
                    "SELECT checkpoint_json FROM gamma_scans"
                ).fetchone()[0])
                head["effective_page_size"] = 75
                db.execute(
                    "UPDATE gamma_scans SET checkpoint_json=?",
                    (json.dumps(head, sort_keys=True, separators=(",", ":")),),
                )
                db.commit()
            finally:
                db.close()
            with self.assertRaisesRegex(GammaStoreError, "safe halving from prior effective limit"):
                store.load_checkpoint("markets", "v1", closed=False, page_size=100)



    def test_compact_restore_rejects_cross_page_effective_limit_increase(self):
        class SizeLimitedClient(FakeGammaClient):
            def get_json(self, route, params):
                if params["limit"] > 2:
                    raise PublicResponseSizeLimitError("decompressed response too large")
                return super().get_json(route, params)

        clock = lambda: datetime(2026, 12, 23, tzinfo=timezone.utc)
        first_adapter = GammaDiscoveryAdapter(
            SizeLimitedClient({
                ("markets", "v1", False, None): {
                    "markets": [sample_market("m1")], "next_cursor": "cursor-1",
                },
            }),
            page_size=4,
            clock=clock,
        )
        first = next(first_adapter.iter_keyset("markets", "v1", closed=False))
        self.assertEqual(first.receipt.request_attempts, (4, 2))
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            store.save_page(first)
            checkpoint = store.load_checkpoint(
                "markets", "v1", closed=False, page_size=4
            )
            second_adapter = GammaDiscoveryAdapter(
                FakeGammaClient({
                    ("markets", "v1", False, "cursor-1"): {
                        "markets": [sample_market("m2")], "next_cursor": None,
                    },
                }),
                page_size=4,
                clock=clock,
            )
            second = next(second_adapter.iter_keyset(
                "markets", "v1", closed=False, checkpoint=checkpoint
            ))
            store.save_page(second)
            db = sqlite3.connect(database)
            try:
                receipt = json.loads(db.execute(
                    "SELECT receipt_json FROM gamma_pages WHERE page_number=2"
                ).fetchone()[0])
                receipt["request_limit"] = 4
                receipt["request_attempts"] = [4]
                receipt["size_limit_failures"] = 0
                db.execute(
                    "UPDATE gamma_pages SET receipt_json=? WHERE page_number=2",
                    (json.dumps(receipt, sort_keys=True, separators=(",", ":")),),
                )
                head = json.loads(db.execute(
                    "SELECT checkpoint_json FROM gamma_scans"
                ).fetchone()[0])
                head["effective_page_size"] = 4
                db.execute(
                    "UPDATE gamma_scans SET checkpoint_json=?",
                    (json.dumps(head, sort_keys=True, separators=(",", ":")),),
                )
                db.commit()
            finally:
                db.close()
            with self.assertRaisesRegex(GammaStoreError, "safe halving from prior effective limit"):
                store.load_checkpoint("markets", "v1", closed=False, page_size=4)

    def test_compact_restore_accepts_persisted_safe_halving_between_pages(self):
        first = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market("m1")], "next_cursor": "cursor-1",
            },
        }))
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            store.save_page(first)
            checkpoint = store.load_checkpoint(
                "markets", "v1", closed=False, page_size=2
            )
            reduced = replace(checkpoint, effective_page_size=1)
            store.save_checkpoint(reduced)
            resumed = store.load_checkpoint(
                "markets", "v1", closed=False, page_size=2
            )
            self.assertEqual(resumed.effective_page_size, 1)
            second_adapter = GammaDiscoveryAdapter(
                FakeGammaClient({
                    ("markets", "v1", False, "cursor-1"): {
                        "markets": [sample_market("m2")], "next_cursor": None,
                    },
                }),
                page_size=2,
                clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
            )
            second = next(second_adapter.iter_keyset(
                "markets", "v1", closed=False, checkpoint=resumed
            ))
            self.assertEqual(second.receipt.request_attempts, (1,))
            store.save_page(second)
            final = store.load_checkpoint(
                "markets", "v1", closed=False, page_size=2
            )
            self.assertTrue(final.complete)
            self.assertEqual(final.effective_page_size, 1)

    def test_legacy_receipts_without_attempt_history_remain_compact_resumable(self):
        first = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market("m1")], "next_cursor": "cursor-1",
            },
        }))
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            store.save_page(first)
            legacy_checkpoint = store.load_checkpoint(
                "markets", "v1", closed=False, page_size=2
            )
            db = sqlite3.connect(database)
            try:
                receipt = json.loads(db.execute(
                    "SELECT receipt_json FROM gamma_pages WHERE page_number=1"
                ).fetchone()[0])
                receipt.pop("request_attempts", None)
                receipt.pop("size_limit_failures", None)
                db.execute(
                    "UPDATE gamma_pages SET receipt_json=? WHERE page_number=1",
                    (json.dumps(receipt, sort_keys=True, separators=(",", ":")),),
                )
                # Simulate the legacy full JSON checkpoint accompanying those pages.
                db.execute(
                    "UPDATE gamma_scans SET checkpoint_json=?",
                    (legacy_checkpoint.to_json(),),
                )
                db.commit()
            finally:
                db.close()
            legacy = store.load_checkpoint(
                "markets", "v1", closed=False, page_size=2
            )
            self.assertFalse(legacy.compact_storage)
            second_adapter = GammaDiscoveryAdapter(
                FakeGammaClient({
                    ("markets", "v1", False, "cursor-1"): {
                        "markets": [sample_market("m2")], "next_cursor": None,
                    },
                }),
                page_size=2,
                clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
            )
            second = next(second_adapter.iter_keyset(
                "markets", "v1", closed=False, checkpoint=legacy
            ))
            store.save_page(second)
            restored = store.load_checkpoint(
                "markets", "v1", closed=False, page_size=2
            )
            self.assertTrue(restored.complete)
            self.assertEqual(restored.pages_completed, 2)
            self.assertEqual(len(restored.page_hashes), 2)

    def test_legacy_full_checkpoint_resumes_then_compacts_on_next_page(self):
        first = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market("m1")], "next_cursor": "cursor-1",
            },
        }))
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            store.save_page(first)
            legacy_checkpoint = store.load_checkpoint(
                "markets", "v1", closed=False, page_size=2
            )
            db = sqlite3.connect(database)
            try:
                db.execute(
                    "UPDATE gamma_scans SET checkpoint_json=?",
                    (legacy_checkpoint.to_json(),),
                )
                db.commit()
            finally:
                db.close()
            restored = store.load_checkpoint("markets", "v1", closed=False, page_size=2)
            self.assertFalse(restored.compact_storage)
            second_adapter = GammaDiscoveryAdapter(
                FakeGammaClient({
                    ("markets", "v1", False, "cursor-1"): {
                        "markets": [sample_market("m2")], "next_cursor": None,
                    },
                }),
                page_size=2,
                clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
            )
            second = next(second_adapter.iter_keyset(
                "markets", "v1", closed=False, checkpoint=restored
            ))
            store.save_page(second)
            db = sqlite3.connect(database)
            try:
                head = json.loads(db.execute(
                    "SELECT checkpoint_json FROM gamma_scans"
                ).fetchone()[0])
            finally:
                db.close()
            self.assertEqual(head["schema_version"], 4)
            self.assertTrue(store.load_checkpoint(
                "markets", "v1", closed=False, page_size=2
            ).complete)

    def test_save_page_accepts_compact_head_with_receipt_provenance(self):
        page = self._page(FakeGammaClient({
            ("markets", "v1", False, None): {
                "markets": [sample_market()], "next_cursor": None,
            },
        }))
        compact = replace(
            page.checkpoint, seen_fingerprints=(), page_hashes=(),
            cursor_history=(), compact_storage=True,
        )
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            store.save_page(replace(page, checkpoint=compact))
            self.assertEqual(
                store.counts("markets", "v1", closed=False, page_size=2)["pages"], 1
            )
            restored = store.load_checkpoint(
                "markets", "v1", closed=False, page_size=2
            )
            self.assertEqual(restored.records_seen, 1)
            self.assertTrue(restored.complete)


    def test_checkpoint_subclasses_are_rejected_before_overridden_methods(self):
        class ForgedCheckpoint(GammaCheckpoint):
            def validate(self):
                raise AssertionError("hostile validate must not execute")

            def to_json(self):
                raise AssertionError("hostile serialization must not execute")

        forged = ForgedCheckpoint("markets", "v1", False, 2)
        with tempfile.TemporaryDirectory() as tmp:
            store = GammaDiscoveryStore(Path(tmp) / "gamma.sqlite")
            with self.assertRaisesRegex(GammaStoreError, "wrong type"):
                store._encode_checkpoint_head(forged)
            with self.assertRaisesRegex(GammaStoreError, "wrong type"):
                store.save_checkpoint(forged)

            page = self._page(FakeGammaClient({
                ("markets", "v1", False, None): {
                    "markets": [sample_market()], "next_cursor": None,
                },
            }))
            with self.assertRaisesRegex(GammaStoreError, "wrong type"):
                store.save_page(replace(page, checkpoint=forged))

        adapter = GammaDiscoveryAdapter(
            FakeGammaClient({
                ("markets", "v1", False, None): {
                    "markets": [sample_market()], "next_cursor": None,
                },
            }),
            page_size=2,
            clock=lambda: datetime(2026, 12, 23, tzinfo=timezone.utc),
        )
        with self.assertRaisesRegex(GammaDiscoveryError, "wrong type"):
            next(adapter.iter_keyset(
                "markets", "v1", closed=False, checkpoint=forged
            ))


class GammaTypedIdentityMigrationTests(unittest.TestCase):
    def test_legacy_token_rows_migrate_transactionally_to_ctf_kind(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.sqlite"
            db = sqlite3.connect(path)
            db.executescript("""
                CREATE TABLE gamma_scans(scan_id TEXT PRIMARY KEY, collection TEXT,
                    protocol_version TEXT, closed INTEGER, page_size INTEGER,
                    checkpoint_json TEXT, updated_at TEXT);
                CREATE TABLE gamma_markets(scan_id TEXT, market_id TEXT,
                    protocol_version TEXT, condition_id TEXT, raw_json TEXT,
                    raw_sha256 TEXT, PRIMARY KEY(scan_id,market_id));
                CREATE TABLE gamma_tokens(scan_id TEXT NOT NULL, market_id TEXT NOT NULL,
                    outcome TEXT NOT NULL, token_id TEXT NOT NULL,
                    PRIMARY KEY(scan_id,market_id,outcome), UNIQUE(scan_id,token_id));
                INSERT INTO gamma_markets VALUES('markets:v1:closed=0:limit=2',
                    'm1','v1','condition','{}','hash');
                INSERT INTO gamma_tokens VALUES('markets:v1:closed=0:limit=2',
                    'm1','Yes','legacy-token');
            """)
            db.commit()
            db.close()
            GammaDiscoveryStore(path)
            with closing(sqlite3.connect(path)) as migrated:
                columns = {row[1] for row in migrated.execute("PRAGMA table_info(gamma_tokens)")}
                row = migrated.execute("""SELECT identifier_kind,identifier_value,token_id
                    FROM gamma_tokens WHERE market_id='m1'""").fetchone()
            self.assertIn("identifier_kind", columns)
            self.assertEqual(row, ("ctf_token_id", "legacy-token", "legacy-token"))


    def test_legacy_migration_failure_rolls_back_table_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy-invalid.sqlite"
            db = sqlite3.connect(path)
            db.execute("PRAGMA foreign_keys = ON")
            db.executescript("""
                CREATE TABLE gamma_scans(scan_id TEXT PRIMARY KEY, collection TEXT,
                    protocol_version TEXT, closed INTEGER, page_size INTEGER,
                    checkpoint_json TEXT, updated_at TEXT);
                CREATE TABLE gamma_markets(scan_id TEXT, market_id TEXT,
                    protocol_version TEXT, condition_id TEXT, raw_json TEXT,
                    raw_sha256 TEXT, PRIMARY KEY(scan_id,market_id));
                CREATE TABLE gamma_tokens(scan_id TEXT NOT NULL, market_id TEXT NOT NULL,
                    outcome TEXT NOT NULL, token_id TEXT NOT NULL,
                    PRIMARY KEY(scan_id,market_id,outcome), UNIQUE(scan_id,token_id));
                INSERT INTO gamma_tokens VALUES('missing-scan','missing-market','Yes','orphan-token');
            """)
            db.commit()
            db.close()

            with self.assertRaises(sqlite3.IntegrityError):
                GammaDiscoveryStore(path)

            with closing(sqlite3.connect(path)) as after:
                columns = {row[1] for row in after.execute("PRAGMA table_info(gamma_tokens)")}
                row = after.execute("SELECT scan_id,market_id,outcome,token_id FROM gamma_tokens").fetchone()
                legacy_table = after.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='gamma_tokens_legacy'"
                ).fetchone()
                integrity = after.execute("PRAGMA integrity_check").fetchone()[0]
            self.assertNotIn("identifier_kind", columns)
            self.assertEqual(row, ("missing-scan", "missing-market", "Yes", "orphan-token"))
            self.assertIsNone(legacy_table)
            self.assertEqual(integrity, "ok")



class GammaLegacyPayloadCompactionTests(unittest.TestCase):
    def test_compaction_marks_nonbeneficial_rows_complete_without_reprocessing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.sqlite"
            store = GammaDiscoveryStore(path)
            scan_id = "events:v1:closed=0:limit=2"
            raw_json = json.dumps({"payload": "x" * 4096},
                                  sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
            with closing(sqlite3.connect(path)) as db:
                db.execute(
                    """INSERT INTO gamma_scans
                       (scan_id, collection, protocol_version, closed, page_size,
                        parser_revision, checkpoint_json, updated_at)
                       VALUES (?, 'events', 'v1', 0, 2, 1, '{}', '2027-01-01T00:00:00Z')""",
                    (scan_id,),
                )
                db.execute(
                    """INSERT INTO gamma_events
                       (scan_id, event_id, raw_json, raw_sha256)
                       VALUES (?, 'event-1', ?, ?)""",
                    (scan_id, raw_json, digest),
                )
                db.commit()

            with patch("paper_factory.gamma_store.encode_payload",
                       return_value=(raw_json, None)) as encoder:
                first = store.compact_legacy_payloads(max_seconds=30, batch_rows=1)
                self.assertTrue(first["complete"], first)
                self.assertEqual(first["rows_compressed"], 0)
                self.assertEqual(encoder.call_count, 1)
                second = store.compact_legacy_payloads(max_seconds=30, batch_rows=1)
                self.assertTrue(second["complete"], second)
                self.assertEqual(second["rows_scanned"], 0)
                self.assertEqual(encoder.call_count, 1)

            with closing(sqlite3.connect(path)) as db:
                row = db.execute(
                    "SELECT raw_json, raw_json_zlib FROM gamma_events WHERE scan_id=?",
                    (scan_id,),
                ).fetchone()
                self.assertEqual(row, (raw_json, None))

    def test_compaction_preflights_utf8_byte_limit_before_encoding_legacy_text(self):
        import tracemalloc

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "oversized-legacy.sqlite"
            store = GammaDiscoveryStore(path)
            scan_id = "events:v1:closed=0:limit=2"
            raw_json = json.dumps({"payload": "€" * 100}, ensure_ascii=False,
                                  sort_keys=True, separators=(",", ":"))
            digest = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
            with closing(sqlite3.connect(path)) as db:
                db.execute(
                    """INSERT INTO gamma_scans
                       (scan_id, collection, protocol_version, closed, page_size,
                        parser_revision, checkpoint_json, updated_at)
                       VALUES (?, 'events', 'v1', 0, 2, 1, '{}', '2027-01-01T00:00:00Z')""",
                    (scan_id,),
                )
                db.execute(
                    """INSERT INTO gamma_events
                       (scan_id, event_id, raw_json, raw_sha256)
                       VALUES (?, 'event-1', ?, ?)""",
                    (scan_id, raw_json, digest),
                )
                db.commit()

            measured = {}
            def measured_preflight(value, limit):
                tracemalloc.start()
                try:
                    rejected = _exceeds_utf8_byte_limit(value, limit)
                    _current, peak = tracemalloc.get_traced_memory()
                    measured["peak_bytes"] = peak
                finally:
                    tracemalloc.stop()
                return rejected

            with patch("paper_factory.gamma_store.MAX_RAW_JSON_BYTES", 256):
                with patch(
                    "paper_factory.gamma_store._exceeds_utf8_byte_limit",
                    side_effect=measured_preflight,
                ) as preflight:
                    with self.assertRaisesRegex(
                        GammaStoreError, "legacy payload exceeds the 50 MB safety ceiling"
                    ):
                        store.compact_legacy_payloads(max_seconds=30, batch_rows=1)
                    preflight.assert_called_once_with(raw_json, 256)
                    self.assertLess(measured["peak_bytes"], 1024 * 1024)
                    self.assertGreater(len(raw_json), 0)
                    self.assertLess(len(raw_json), 256)
                    self.assertGreater(len(raw_json.encode("utf-8")), 256)

            with closing(sqlite3.connect(path)) as db:
                progress = db.execute(
                    """SELECT last_rowid, complete FROM gamma_payload_compaction
                       WHERE table_name='gamma_events'"""
                ).fetchone()
                row = db.execute(
                    "SELECT raw_json, raw_json_zlib FROM gamma_events WHERE scan_id=?",
                    (scan_id,),
                ).fetchone()
                self.assertEqual(progress, (0, 0))
                self.assertEqual(row, (raw_json, None))

    def test_compaction_rejects_legacy_hash_mismatch_before_mutating_payload(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.sqlite"
            store = GammaDiscoveryStore(path)
            scan_id = "events:v1:closed=0:limit=2"
            raw_json = json.dumps({"payload": "x" * 4096},
                                  sort_keys=True, separators=(",", ":"))
            with closing(sqlite3.connect(path)) as db:
                db.execute(
                    """INSERT INTO gamma_scans
                       (scan_id, collection, protocol_version, closed, page_size,
                        parser_revision, checkpoint_json, updated_at)
                       VALUES (?, 'events', 'v1', 0, 2, 1, '{}', '2027-01-01T00:00:00Z')""",
                    (scan_id,),
                )
                db.execute(
                    """INSERT INTO gamma_events
                       (scan_id, event_id, raw_json, raw_sha256)
                       VALUES (?, 'event-1', ?, ?)""",
                    (scan_id, raw_json, "0" * 64),
                )
                db.commit()

            with self.assertRaisesRegex(GammaStoreError, "SHA-256 mismatch"):
                store.compact_legacy_payloads(max_seconds=30, batch_rows=1)

            with closing(sqlite3.connect(path)) as db:
                progress = db.execute(
                    """SELECT last_rowid, complete FROM gamma_payload_compaction
                       WHERE table_name='gamma_events'"""
                ).fetchone()
                row = db.execute(
                    "SELECT raw_json, raw_json_zlib FROM gamma_events WHERE scan_id=?",
                    (scan_id,),
                ).fetchone()
                self.assertEqual(progress, (0, 0))
                self.assertEqual(row, (raw_json, None))

    def test_compaction_is_bounded_restart_safe_and_preserves_all_payload_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "legacy.sqlite"
            store = GammaDiscoveryStore(path)
            scan_id = "events:v1:closed=0:limit=2"
            payloads = {
                "gamma_pages": [
                    json.dumps({"page": 1, "payload": "a" * 4096},
                               sort_keys=True, separators=(",", ":")),
                    json.dumps({"page": 2, "payload": "b" * 4096},
                               sort_keys=True, separators=(",", ":")),
                ],
                "gamma_events": [
                    json.dumps({"id": "event-1", "payload": "c" * 4096},
                               sort_keys=True, separators=(",", ":")),
                ],
                "gamma_markets": [
                    json.dumps({"id": "market-1", "payload": "d" * 4096},
                               sort_keys=True, separators=(",", ":")),
                ],
            }
            rowids = {}
            with closing(sqlite3.connect(path)) as db:
                db.execute(
                    """INSERT INTO gamma_scans
                       (scan_id, collection, protocol_version, closed, page_size,
                        parser_revision, checkpoint_json, updated_at)
                       VALUES (?, 'events', 'v1', 0, 2, 1, '{}', '2027-01-01T00:00:00Z')""",
                    (scan_id,),
                )
                for table, values in payloads.items():
                    ids = []
                    for index, raw_json in enumerate(values):
                        digest = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()
                        if table == "gamma_pages":
                            db.execute(
                                """INSERT INTO gamma_pages
                                   (scan_id, page_number, request_cursor, next_cursor,
                                    raw_json, raw_sha256, receipt_json, retrieved_at)
                                   VALUES (?, ?, ?, ?, ?, ?, '{}', '2027-01-01T00:00:00Z')""",
                                (scan_id, index + 1, None if index == 0 else "cursor-1",
                                 "cursor-1" if index == 0 else None, raw_json, digest),
                            )
                            rowid = db.execute(
                                "SELECT rowid FROM gamma_pages WHERE scan_id=? AND page_number=?",
                                (scan_id, index + 1),
                            ).fetchone()[0]
                        elif table == "gamma_events":
                            db.execute(
                                """INSERT INTO gamma_events
                                   (scan_id, event_id, raw_json, raw_sha256)
                                   VALUES (?, 'event-1', ?, ?)""",
                                (scan_id, raw_json, digest),
                            )
                            rowid = db.execute(
                                "SELECT rowid FROM gamma_events WHERE scan_id=? AND event_id='event-1'",
                                (scan_id,),
                            ).fetchone()[0]
                        else:
                            db.execute(
                                """INSERT INTO gamma_markets
                                   (scan_id, market_id, protocol_version, condition_id,
                                    raw_json, raw_sha256)
                                   VALUES (?, 'market-1', 'v1', NULL, ?, ?)""",
                                (scan_id, raw_json, digest),
                            )
                            rowid = db.execute(
                                "SELECT rowid FROM gamma_markets WHERE scan_id=? AND market_id='market-1'",
                                (scan_id,),
                            ).fetchone()[0]
                        ids.append(rowid)
                    rowids[table] = ids
                db.commit()

            real_encoder = encode_payload

            def interrupt_on_second_page(raw_json):
                if raw_json == payloads["gamma_pages"][1]:
                    raise RuntimeError("simulated process interruption")
                return real_encoder(raw_json)

            with patch("paper_factory.gamma_store.encode_payload",
                       side_effect=interrupt_on_second_page):
                with self.assertRaisesRegex(RuntimeError, "simulated process interruption"):
                    store.compact_legacy_payloads(
                        max_seconds=30, batch_bytes=1, batch_rows=1,
                    )

            with closing(sqlite3.connect(path)) as db:
                progress = db.execute(
                    """SELECT last_rowid, complete FROM gamma_payload_compaction
                       WHERE table_name='gamma_pages'"""
                ).fetchone()
                self.assertEqual(progress, (rowids["gamma_pages"][0], 0))
                first = db.execute(
                    """SELECT raw_json, raw_json_zlib, raw_sha256 FROM gamma_pages
                       WHERE scan_id=? AND page_number=1""",
                    (scan_id,),
                ).fetchone()
                second = db.execute(
                    """SELECT raw_json, raw_json_zlib, raw_sha256 FROM gamma_pages
                       WHERE scan_id=? AND page_number=2""",
                    (scan_id,),
                ).fetchone()
                self.assertEqual(first[0], "")
                self.assertIsNotNone(first[1])
                self.assertEqual(second[0], payloads["gamma_pages"][1])
                self.assertIsNone(second[1])

            # Reopening the writable store is the restart boundary. The saved
            # cursor resumes at page 2 and then processes events and markets.
            resumed = GammaDiscoveryStore(path)
            result = resumed.compact_legacy_payloads(
                max_seconds=30, batch_bytes=1, batch_rows=1,
            )
            self.assertTrue(result["complete"], result)
            self.assertEqual(result["tables_completed"], 3)

            with closing(sqlite3.connect(path)) as db:
                for table, values in payloads.items():
                    if table == "gamma_pages":
                        rows = db.execute(
                            """SELECT raw_json, raw_json_zlib, raw_sha256 FROM gamma_pages
                               WHERE scan_id=? ORDER BY page_number""",
                            (scan_id,),
                        ).fetchall()
                    elif table == "gamma_events":
                        rows = db.execute(
                            """SELECT raw_json, raw_json_zlib, raw_sha256 FROM gamma_events
                               WHERE scan_id=?""",
                            (scan_id,),
                        ).fetchall()
                    else:
                        rows = db.execute(
                            """SELECT raw_json, raw_json_zlib, raw_sha256 FROM gamma_markets
                               WHERE scan_id=?""",
                            (scan_id,),
                        ).fetchall()
                    self.assertEqual(len(rows), len(values))
                    for row, expected in zip(rows, values):
                        self.assertEqual(row[0], "")
                        self.assertEqual(decode_payload(row[0], row[1]), expected)
                        self.assertEqual(
                            row[2], hashlib.sha256(expected.encode("utf-8")).hexdigest()
                        )
                self.assertTrue(all(
                    row[1] == 1 for row in db.execute(
                        "SELECT table_name, complete FROM gamma_payload_compaction"
                    ).fetchall()
                ))




    def test_compaction_does_not_materialize_compressed_blobs(self):
        import gc
        import random
        import string
        import tracemalloc

        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            scan_id = "events:v1:closed=0:limit=100"
            rng = random.Random(12345)
            payload = "".join(
                rng.choices(string.ascii_letters + string.digits, k=600_000)
            )
            raw_json = json.dumps({"payload": payload}, separators=(",", ":"))
            stored_json, compressed = encode_payload(raw_json)
            self.assertEqual(stored_json, "")
            self.assertIsNotNone(compressed)
            self.assertGreater(len(compressed) * 32, 8 * 1024 * 1024)
            digest = hashlib.sha256(raw_json.encode("utf-8")).hexdigest()

            with closing(sqlite3.connect(database)) as db, db:
                db.execute(
                    """INSERT INTO gamma_scans
                       (scan_id, collection, protocol_version, closed, page_size,
                        parser_revision, checkpoint_json, updated_at)
                       VALUES (?, 'events', 'v1', 0, 100, 2, '{}', '2027-01-01T00:00:00Z')""",
                    (scan_id,),
                )
                db.executemany(
                    """INSERT INTO gamma_events
                       (scan_id, event_id, raw_json, raw_json_zlib, raw_sha256)
                       VALUES (?, ?, '', ?, ?)""",
                    [
                        (scan_id, f"event-{index}", compressed, digest)
                        for index in range(32)
                    ],
                )

            del payload, raw_json, stored_json, compressed
            gc.collect()
            tracemalloc.start()
            try:
                result = store.compact_legacy_payloads(
                    max_seconds=30, batch_bytes=4 * 1024 * 1024, batch_rows=32,
                )
                _current, peak = tracemalloc.get_traced_memory()
            finally:
                tracemalloc.stop()

            self.assertTrue(result["complete"], result)
            self.assertEqual(result["rows_scanned"], 32)
            self.assertLess(peak, 8 * 1024 * 1024)

    def test_compaction_rejects_empty_legacy_payload_even_with_matching_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            store = GammaDiscoveryStore(database)
            scan_id = "events:v1:closed=0:limit=100"
            with closing(sqlite3.connect(database)) as db, db:
                db.execute(
                    """INSERT INTO gamma_scans
                       (scan_id, collection, protocol_version, closed, page_size,
                        parser_revision, checkpoint_json, updated_at)
                       VALUES (?, 'events', 'v1', 0, 100, 2, '{}', '2027-01-01T00:00:00Z')""",
                    (scan_id,),
                )
                db.execute(
                    """INSERT INTO gamma_events
                       (scan_id, event_id, raw_json, raw_json_zlib, raw_sha256)
                       VALUES (?, 'empty-event', '', NULL, ?)""",
                    (scan_id, hashlib.sha256(b"").hexdigest()),
                )

            with self.assertRaisesRegex(GammaStoreError, "must not be empty"):
                store.compact_legacy_payloads(max_seconds=30)


if __name__ == "__main__":
    unittest.main()
