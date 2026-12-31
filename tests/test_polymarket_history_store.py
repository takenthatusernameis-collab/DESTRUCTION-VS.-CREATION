import hashlib
from contextlib import closing
import json
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from paper_factory.polymarket_history import (
    PriceHistoryCoverage, PriceHistoryPoint,
)
from paper_factory.polymarket_history_store import (
    PriceHistoryDatasetStore, PriceHistoryStoreError,
)


class PriceHistoryDatasetStoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "history.sqlite"
        self.store = PriceHistoryDatasetStore(self.path)
        self.retrieved = datetime(2026, 12, 26, tzinfo=timezone.utc)
        self.hashes = ("a" * 64, "b" * 64)
        self.points = (
            PriceHistoryPoint("token-1", 100, Decimal("0.4"), 60,
                              self.retrieved, self.hashes[0], 0),
            PriceHistoryPoint("token-1", 200, Decimal("0.6"), 60,
                              self.retrieved, self.hashes[1], 1),
        )
        self.coverage = PriceHistoryCoverage(
            token_id="token-1", requested_window="interval:1d", pages=2,
            point_count=2, first_timestamp=100, last_timestamp=200,
            terminal_cursor_reached=True, response_hashes=self.hashes,
            cursor_chain=("opaque-next",),
            request_parameters=(("interval", "1d"), ("limit", "10000"),
                                ("token_id", "token-1")),
        )

    def _rewrite_manifest_with_new_identity(self, dataset_id, manifest):
        manifest_json = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
        replacement_id = hashlib.sha256(manifest_json.encode("utf-8")).hexdigest()
        with closing(self.store._connect()) as db, db:
            db.execute("PRAGMA defer_foreign_keys = ON")
            db.execute("BEGIN")
            db.execute(
                "UPDATE price_observations SET dataset_id=? WHERE dataset_id=?",
                (replacement_id, dataset_id),
            )
            db.execute(
                "UPDATE price_datasets SET dataset_id=?, manifest_json=? WHERE dataset_id=?",
                (replacement_id, manifest_json, dataset_id),
            )
            db.execute("COMMIT")
        return replacement_id

    def test_saves_manifest_and_observations_with_provenance(self):
        dataset_id = self.store.save(self.points, self.coverage)
        manifest = self.store.load_manifest(dataset_id)
        rows = self.store.load_points(dataset_id)
        self.assertEqual(manifest["response_hashes"], list(self.hashes))
        self.assertEqual(manifest["cursor_chain"], ["opaque-next"])
        self.assertEqual([row["timestamp"] for row in rows], [100, 200])
        self.assertEqual(rows[1]["response_sha256"], self.hashes[1])
        self.assertEqual(self.store.integrity_check(), "ok")

    def test_identical_retry_is_idempotent(self):
        first = self.store.save(self.points, self.coverage)
        second = self.store.save(self.points, self.coverage)
        self.assertEqual(first, second)
        self.assertEqual(len(self.store.load_points(first)), 2)

    def test_rejects_incomplete_coverage(self):
        incomplete = PriceHistoryCoverage(
            token_id="token-1", requested_window="interval:1d", pages=2,
            point_count=2, first_timestamp=100, last_timestamp=200,
            terminal_cursor_reached=False, response_hashes=self.hashes,
            cursor_chain=("opaque-next",),
            request_parameters=(("interval", "1d"),),
        )
        with self.assertRaisesRegex(PriceHistoryStoreError, "incomplete"):
            self.store.save(self.points, incomplete)

    def test_rejects_wrong_count_duplicate_and_bad_provenance(self):
        with self.assertRaisesRegex(PriceHistoryStoreError, "point count"):
            self.store.save(self.points[:1], self.coverage)
        duplicate = (self.points[0], self.points[0])
        with self.assertRaisesRegex(PriceHistoryStoreError, "identity or provenance"):
            self.store.save(duplicate, self.coverage)
        bad_hash = (PriceHistoryPoint(
            "token-1", 100, Decimal("0.4"), 60, self.retrieved,
            "c" * 64, 0), self.points[1])
        with self.assertRaisesRegex(PriceHistoryStoreError, "identity or provenance"):
            self.store.save(bad_hash, self.coverage)

    def test_save_rejects_page_hash_mismatch(self):
        relabelled = PriceHistoryPoint(
            "token-1", 100, Decimal("0.4"), 60,
            self.retrieved, self.hashes[0], 1,
        )
        with self.assertRaisesRegex(PriceHistoryStoreError, "identity or provenance"):
            self.store.save((relabelled, self.points[1]), self.coverage)
        self.assertEqual(self.store.integrity_check(), "ok")
        self.assertEqual(self.store.load_points("missing"), ())

    def test_save_rejects_mutated_observation_scalars_at_trust_boundary(self):
        malformed = (
            {"timestamp": True},
            {"timestamp": 100.0},
            {"timestamp": "not-an-epoch"},
            {"timestamp": 0},
            {"resolution_seconds": True},
            {"resolution_seconds": 0},
            {"resolution_seconds": -1},
            {"page_index": True},
            {"response_sha256": "A" * 64},
            {"retrieved_at": datetime(2026, 12, 26)},
        )
        for fields in malformed:
            with self.subTest(fields=fields):
                malformed_point = PriceHistoryPoint(
                    "token-1", 100, Decimal("0.4"), 60,
                    self.retrieved, self.hashes[0], 0,
                )
                points = (malformed_point, self.points[1])
                for name, value in fields.items():
                    object.__setattr__(malformed_point, name, value)
                with self.assertRaisesRegex(PriceHistoryStoreError, "identity or provenance"):
                    self.store.save(points, self.coverage)
                self.assertEqual(self.store.integrity_check(), "ok")
                self.assertEqual(self.store.load_points("missing"), ())

    def test_save_rejects_mutated_coverage_at_trust_boundary(self):
        malformed = (
            {"token_id": ""},
            {"requested_window": ""},
            {"pages": True},
            {"pages": 0},
            {"point_count": True},
            {"first_timestamp": True},
            {"last_timestamp": 0},
            {"last_timestamp": 99},
            {"terminal_cursor_reached": 1},
            {"response_hashes": list(self.hashes)},
            {"cursor_chain": ["opaque-next"]},
            {"cursor_chain": (["unhashable-cursor"],)},
            {"request_parameters": list(self.coverage.request_parameters)},
            {"request_parameters": (("interval", "1d"), ("interval", "1w"))},
            {"request_parameters": (("interval", "1d"),)},
            {"request_parameters": (("interval", "1d"), ("token_id", "other-token"))},
        )
        for fields in malformed:
            with self.subTest(fields=fields):
                coverage = PriceHistoryCoverage(
                    token_id="token-1", requested_window="interval:1d", pages=2,
                    point_count=2, first_timestamp=100, last_timestamp=200,
                    terminal_cursor_reached=True, response_hashes=self.hashes,
                    cursor_chain=("opaque-next",),
                    request_parameters=(("interval", "1d"), ("limit", "10000"),
                                        ("token_id", "token-1")),
                )
                for name, value in fields.items():
                    object.__setattr__(coverage, name, value)
                with self.assertRaises(PriceHistoryStoreError):
                    self.store.save(self.points, coverage)
                self.assertEqual(self.store.integrity_check(), "ok")

    def test_rejects_out_of_order_observations(self):
        with self.assertRaisesRegex(PriceHistoryStoreError, "chronological"):
            self.store.save(tuple(reversed(self.points)), self.coverage)

    def test_load_points_rejects_in_range_price_tampering(self):
        dataset_id = self.store.save(self.points, self.coverage)
        with closing(self.store._connect()) as db, db:
            db.execute(
                "UPDATE price_observations SET price=? WHERE dataset_id=? AND timestamp=?",
                ("0.9", dataset_id, 100),
            )
        with self.assertRaisesRegex(PriceHistoryStoreError, "semantic integrity"):
            self.store.load_points(dataset_id)
        with self.assertRaisesRegex(PriceHistoryStoreError, "semantic integrity"):
            self.store.integrity_check()

    def test_load_manifest_rejects_manifest_tampering(self):
        dataset_id = self.store.save(self.points, self.coverage)
        with closing(self.store._connect()) as db, db:
            row = db.execute(
                "SELECT manifest_json FROM price_datasets WHERE dataset_id=?",
                (dataset_id,),
            ).fetchone()
            manifest = json.loads(row["manifest_json"])
            manifest["last_timestamp"] = 201
            db.execute(
                "UPDATE price_datasets SET manifest_json=? WHERE dataset_id=?",
                (json.dumps(manifest, sort_keys=True, separators=(",", ":")), dataset_id),
            )
        with self.assertRaisesRegex(PriceHistoryStoreError, "semantic integrity"):
            self.store.load_manifest(dataset_id)

    def test_load_manifest_rejects_missing_required_coverage_metadata(self):
        dataset_id = self.store.save(self.points, self.coverage)
        with closing(self.store._connect()) as db, db:
            row = db.execute(
                "SELECT manifest_json FROM price_datasets WHERE dataset_id=?",
                (dataset_id,),
            ).fetchone()
        manifest = json.loads(row["manifest_json"])
        del manifest["requested_window"]
        replacement_id = self._rewrite_manifest_with_new_identity(dataset_id, manifest)
        with self.assertRaisesRegex(PriceHistoryStoreError, "semantic integrity"):
            self.store.load_manifest(replacement_id)
        with self.assertRaisesRegex(PriceHistoryStoreError, "semantic integrity"):
            self.store.integrity_check()

    def test_load_manifest_rejects_null_observation_digest(self):
        dataset_id = self.store.save(self.points, self.coverage)
        with closing(self.store._connect()) as db, db:
            row = db.execute(
                "SELECT manifest_json FROM price_datasets WHERE dataset_id=?",
                (dataset_id,),
            ).fetchone()
        manifest = json.loads(row["manifest_json"])
        manifest["observations_sha256"] = None
        replacement_id = self._rewrite_manifest_with_new_identity(dataset_id, manifest)
        with self.assertRaisesRegex(PriceHistoryStoreError, "semantic integrity"):
            self.store.load_points(replacement_id)
        with self.assertRaisesRegex(PriceHistoryStoreError, "semantic integrity"):
            self.store.integrity_check()

    def test_save_rejects_request_parameters_outside_query_contract(self):
        invalid_parameters = (
            (("interval", "1d"), ("mystery", "x"), ("token_id", "token-1")),
            (("interval", "1d"), ("start", "100"), ("token_id", "token-1")),
            (("as_of", "200"), ("limit", "10"), ("token_id", "token-1")),
            (("interval", "1d"), ("limit", "10001"), ("token_id", "token-1")),
            (("interval", "1d"), ("bucket_seconds", "30"), ("token_id", "token-1")),
            (("interval", "1d"), ("token_id", "token-1")),
        )
        for parameters in invalid_parameters:
            with self.subTest(parameters=parameters):
                coverage = PriceHistoryCoverage(
                    token_id="token-1", requested_window="interval:1d", pages=2,
                    point_count=2, first_timestamp=100, last_timestamp=200,
                    terminal_cursor_reached=True, response_hashes=self.hashes,
                    cursor_chain=("opaque-next",), request_parameters=parameters,
                )
                with self.assertRaises(PriceHistoryStoreError):
                    self.store.save(self.points, coverage)
        mismatched_window = PriceHistoryCoverage(
            token_id="token-1", requested_window="interval:1w", pages=2,
            point_count=2, first_timestamp=100, last_timestamp=200,
            terminal_cursor_reached=True, response_hashes=self.hashes,
            cursor_chain=("opaque-next",),
            request_parameters=(("interval", "1d"), ("limit", "10000"),
                                ("token_id", "token-1")),
        )
        with self.assertRaises(PriceHistoryStoreError):
            self.store.save(self.points, mismatched_window)
        self.assertEqual(self.store.integrity_check(), "ok")

    def test_load_rejects_rehashed_manifest_with_invalid_request_contract(self):
        dataset_id = self.store.save(self.points, self.coverage)
        with closing(self.store._connect()) as db, db:
            row = db.execute(
                "SELECT manifest_json FROM price_datasets WHERE dataset_id=?",
                (dataset_id,),
            ).fetchone()
        manifest = json.loads(row["manifest_json"])
        manifest["request_parameters"] = [
            ["interval", "1d"], ["unknown_parameter", "x"], ["token_id", "token-1"]
        ]
        replacement_id = self._rewrite_manifest_with_new_identity(dataset_id, manifest)
        with self.assertRaisesRegex(PriceHistoryStoreError, "semantic integrity"):
            self.store.load_manifest(replacement_id)
        with self.assertRaisesRegex(PriceHistoryStoreError, "semantic integrity"):
            self.store.integrity_check()

    def test_restart_reopens_durable_database(self):
        dataset_id = self.store.save(self.points, self.coverage)
        reopened = PriceHistoryDatasetStore(self.path)
        self.assertEqual(reopened.load_manifest(dataset_id)["point_count"], 2)
        self.assertEqual(len(reopened.load_points(dataset_id)), 2)
        self.assertEqual(reopened.integrity_check(), "ok")


if __name__ == "__main__":
    unittest.main()
