import hashlib
import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from paper_factory.gamma_audit import (
    MAX_REJECTION_REASON_BUCKETS,
    MAX_REJECTION_REASON_BYTES,
    MAX_REJECTION_REASON_PREFIX_CHARS,
    MAX_REJECTION_SAMPLES,
    _audit_partition,
    audit_gamma_database,
)
from _gamma_streaming_test_helpers import NoFetchAllConnection
from paper_factory.gamma_scan import run_gamma_catalogue
from paper_factory.gamma_snapshot import create_verified_snapshot
from paper_factory.gamma_store import GammaDiscoveryStore
from paper_factory.polymarket import GammaDiscoveryAdapter


def embedded_event_market_record(version="v1"):
    identifier_field = "tokenId" if version == "v1" else "positionId"
    identifiers = ("token-yes", "token-no") if version == "v1" else ("position-yes", "position-no")
    return {
        "id": "market-1",
        "version": version,
        "conditionId": "condition-1",
        "outcomes": {
            "YES": {identifier_field: identifiers[0]},
            "NO": {identifier_field: identifiers[1]},
        },
    }


def event_record(version="v1"):
    return {
        "id": "event-1",
        "slug": "event-1",
        "title": "Synthetic audit event",
        "markets": [embedded_event_market_record(version)],
    }


def market_record(version="v1"):
    base = {
        "id": "market-1",
        "version": version,
        "conditionId": "condition-1",
        "events": [{"id": "event-1"}],
        "active": True,
        "closed": False,
        "archived": False,
        "acceptingOrders": True,
        "enableOrderBook": True,
    }
    if version == "v1":
        base.update({
            "outcomes": '["YES","NO"]',
            "clobTokenIds": '["token-yes","token-no"]',
        })
    else:
        base.update({
            "outcomes": '["YES","NO"]',
            "positionIds": '["position-yes","position-no"]',
        })
    return base


class FixtureGammaClient:
    host = "gamma-api.polymarket.com"
    routes = {"events": "/events/keyset", "markets": "/markets/keyset"}

    def __init__(self, responses):
        self.responses = responses

    def get_json(self, route, params):
        key = (route, params["version"], params["closed"])
        return self.responses[key]


def make_snapshot(
    root: Path, mutation=None, *, responses_override=None,
    allow_rejections=False, page_size=100,
):
    database = root / "source.sqlite"
    responses = {}
    for collection in ("events", "markets"):
        for version in ("v1", "v2"):
            for closed in (False, True):
                records = []
                if not closed and version == "v1" and collection == "events":
                    records = [event_record(version)]
                if not closed and version == "v1" and collection == "markets":
                    records = [market_record("v1")]
                responses[(collection, version, closed)] = {
                    collection: records,
                    "next_cursor": None,
                }
    if responses_override:
        responses.update(responses_override)

    clock = lambda: datetime(2026, 12, 28, tzinfo=timezone.utc)
    def adapter_factory():
        return GammaDiscoveryAdapter(FixtureGammaClient(responses), page_size=page_size, clock=clock)

    store = GammaDiscoveryStore(database)
    report = run_gamma_catalogue(adapter_factory, store)
    if allow_rejections:
        if not report.ingestion_complete:
            raise AssertionError("synthetic catalogue must finish all eight partitions")
    elif not report.complete:
        raise AssertionError("synthetic eight-partition catalogue must reconcile")
    if mutation is not None:
        with closing(sqlite3.connect(database)) as db, db:
            db.row_factory = sqlite3.Row
            mutation(db)
    snapshot = root / "polymarket-gamma-snapshot.sqlite"
    manifest = root / "polymarket-gamma-snapshot-manifest.json"
    create_verified_snapshot(database, snapshot, manifest)
    return snapshot, manifest


class GammaAuditTests(unittest.TestCase):
    def test_complete_standalone_snapshot_passes_independent_eight_partition_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp))
            digest_before = hashlib.sha256(snapshot.read_bytes()).hexdigest()
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            digest_after = hashlib.sha256(snapshot.read_bytes()).hexdigest()
            self.assertEqual(digest_after, digest_before)
            self.assertTrue(result["accepted"], result["errors"])
            self.assertTrue(result["manifest_verified"])
            self.assertEqual(result["partitions_expected"], 8)
            self.assertEqual(result["partitions_verified"], 8)
            self.assertEqual(result["reconciliation"]["events"], 1)
            self.assertEqual(result["reconciliation"]["markets"], 1)
            self.assertEqual(result["integrity_check"], ["ok"])
            self.assertEqual(result["foreign_key_violations"], [])

    def test_complete_snapshot_audits_compressed_pages_and_identity_rows(self):
        event = event_record("v1")
        event["description"] = "repeated-event-description-" * 300
        market = market_record("v1")
        market["description"] = "repeated-market-description-" * 300
        responses_override = {
            ("events", "v1", False): {"events": [event], "next_cursor": None},
            ("markets", "v1", False): {"markets": [market], "next_cursor": None},
        }
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(
                Path(tmp), responses_override=responses_override,
            )
            with closing(sqlite3.connect(snapshot)) as db:
                compressed_counts = {
                    table: db.execute(
                        f"SELECT COUNT(*) FROM {table} WHERE raw_json_zlib IS NOT NULL"
                    ).fetchone()[0]
                    for table in ("gamma_pages", "gamma_events", "gamma_markets")
                }
            self.assertTrue(all(count > 0 for count in compressed_counts.values()),
                            compressed_counts)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertTrue(result["accepted"], result["errors"])
            self.assertEqual(result["partitions_verified"], 8)
            self.assertEqual(result["integrity_check"], ["ok"])
            self.assertEqual(result["foreign_key_violations"], [])

    def test_audit_rejects_oversized_compressed_page_before_loading_blob(self):
        event = event_record("v1")
        event["description"] = "repeated-event-description-" * 300
        responses_override = {
            ("events", "v1", False): {"events": [event], "next_cursor": None},
        }

        def inject_oversized_blob(db):
            row = db.execute(
                """SELECT scan_id, page_number FROM gamma_pages
                   WHERE raw_json_zlib IS NOT NULL LIMIT 1"""
            ).fetchone()
            if row is None:
                raise AssertionError("fixture did not produce a compressed page")
            db.execute(
                """UPDATE gamma_pages
                   SET raw_json='', raw_json_zlib=zeroblob(513)
                   WHERE scan_id=? AND page_number=?""",
                (row[0], row[1]),
            )

        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(
                Path(tmp), mutation=inject_oversized_blob,
                responses_override=responses_override,
            )

            from paper_factory.gamma_payload import decode_payload as decode
            decoded_compressed_sizes = []

            def observe_decode(raw_json, compressed_payload):
                if compressed_payload is not None:
                    decoded_compressed_sizes.append(memoryview(compressed_payload).nbytes)
                    self.assertLessEqual(decoded_compressed_sizes[-1], 512)
                return decode(raw_json, compressed_payload)

            with (
                patch("paper_factory.gamma_audit.MAX_COMPRESSED_PAYLOAD_BYTES", 512),
                patch("paper_factory.gamma_audit.decode_payload", side_effect=observe_decode),
            ):
                result = audit_gamma_database(snapshot, manifest_path=manifest)

        partition = next(
            item for item in result["partitions"]
            if item["collection"] == "events"
            and item["protocol_version"] == "v1"
            and item["closed"] is False
        )
        self.assertFalse(result["accepted"])
        self.assertTrue(any(
            "compressed raw JSON is not a bounded SQLite BLOB" in error
            for error in partition["errors"]
        ), partition["errors"])
        # The oversized SQLite BLOB is rejected using SQL length metadata; it
        # never crosses the SQLite/Python boundary or reaches the decoder.
        self.assertNotIn(513, decoded_compressed_sizes)

    def test_audit_rejects_oversized_identity_text_before_loading_it(self):
        def inject_oversized_text(db):
            event = db.execute(
                "SELECT scan_id,event_id FROM gamma_events ORDER BY event_id LIMIT 1"
            ).fetchone()
            market = db.execute(
                "SELECT scan_id,market_id FROM gamma_markets ORDER BY market_id LIMIT 1"
            ).fetchone()
            db.execute(
                """UPDATE gamma_events SET raw_json=?,raw_json_zlib=NULL
                   WHERE scan_id=? AND event_id=?""",
                ("x" * 513, event["scan_id"], event["event_id"]),
            )
            db.execute(
                """UPDATE gamma_markets SET raw_json=?,raw_json_zlib=NULL
                   WHERE scan_id=? AND market_id=?""",
                ("x" * 513, market["scan_id"], market["market_id"]),
            )

        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutation=inject_oversized_text)
            from paper_factory.gamma_payload import decode_payload as decode
            observed_text_sizes = []

            def observe_decode(raw_json, compressed_payload):
                if type(raw_json) is str:
                    observed_text_sizes.append(len(raw_json.encode("utf-8")))
                    self.assertLessEqual(observed_text_sizes[-1], 512)
                return decode(raw_json, compressed_payload)

            with (
                patch("paper_factory.gamma_audit.MAX_RAW_JSON_BYTES", 512),
                patch("paper_factory.gamma_audit.decode_payload", side_effect=observe_decode),
            ):
                result = audit_gamma_database(snapshot, manifest_path=manifest)

        self.assertFalse(result["accepted"])
        all_errors = [error for part in result["partitions"] for error in part["errors"]]
        self.assertTrue(any("event event-1 raw JSON exceeds" in error for error in all_errors),
                        all_errors)
        self.assertTrue(any("market market-1 raw JSON exceeds" in error for error in all_errors),
                        all_errors)
        # Oversized identity TEXT is rejected using SQLite byte-length metadata.
        self.assertLessEqual(max(observed_text_sizes, default=0), 512)

    def test_audit_rejects_oversized_identity_blob_before_loading_it(self):
        def inject_oversized_blob(db):
            event = db.execute(
                "SELECT scan_id,event_id FROM gamma_events ORDER BY event_id LIMIT 1"
            ).fetchone()
            market = db.execute(
                "SELECT scan_id,market_id FROM gamma_markets ORDER BY market_id LIMIT 1"
            ).fetchone()
            db.execute(
                """UPDATE gamma_events SET raw_json='',raw_json_zlib=zeroblob(513)
                   WHERE scan_id=? AND event_id=?""",
                (event["scan_id"], event["event_id"]),
            )
            db.execute(
                """UPDATE gamma_markets SET raw_json='',raw_json_zlib=zeroblob(513)
                   WHERE scan_id=? AND market_id=?""",
                (market["scan_id"], market["market_id"]),
            )

        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutation=inject_oversized_blob)
            from paper_factory.gamma_payload import decode_payload as decode
            observed_blob_sizes = []

            def observe_decode(raw_json, compressed_payload):
                if compressed_payload is not None:
                    observed_blob_sizes.append(memoryview(compressed_payload).nbytes)
                    self.assertLessEqual(observed_blob_sizes[-1], 512)
                return decode(raw_json, compressed_payload)

            with (
                patch("paper_factory.gamma_audit.MAX_COMPRESSED_PAYLOAD_BYTES", 512),
                patch("paper_factory.gamma_audit.decode_payload", side_effect=observe_decode),
            ):
                result = audit_gamma_database(snapshot, manifest_path=manifest)

        self.assertFalse(result["accepted"])
        all_errors = [error for part in result["partitions"] for error in part["errors"]]
        self.assertTrue(any(
            "event event-1 compressed raw JSON is not a bounded SQLite BLOB" in error
            for error in all_errors
        ), all_errors)
        self.assertTrue(any(
            "market market-1 compressed raw JSON is not a bounded SQLite BLOB" in error
            for error in all_errors
        ), all_errors)
        # Oversized identity BLOBs never cross the SQLite/Python boundary.
        self.assertLessEqual(max(observed_blob_sizes, default=0), 512)

    def test_audit_rejects_event_partitions_from_obsolete_parser_revision(self):
        def mark_obsolete(db):
            db.execute(
                """UPDATE gamma_scans SET parser_revision=1
                   WHERE collection='events' AND protocol_version='v1' AND closed=0"""
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutation=mark_obsolete)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            partition = next(
                item for item in result["partitions"]
                if item["collection"] == "events"
                and item["protocol_version"] == "v1"
                and item["closed"] is False
            )
            self.assertEqual(partition["parser_revision"], 1)
            self.assertTrue(any("event parser revision is obsolete" in error
                                for error in partition["errors"]))

    def test_partition_audit_stages_large_identity_sets_in_sqlite_temp_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp))
            del manifest
            uri = snapshot.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                scan = connection.execute(
                    """SELECT scan_id, collection, protocol_version, closed,
                              page_size, parser_revision, checkpoint_json
                       FROM gamma_scans
                       WHERE collection='markets' AND protocol_version='v1' AND closed=0"""
                ).fetchone()
                guarded = NoFetchAllConnection(connection)
                partition = _audit_partition(guarded, scan)
                expected_identity_count = guarded.execute(
                    "SELECT COUNT(*) FROM temp.gamma_audit_seen"
                ).fetchone()[0]
                expected_token_count = guarded.execute(
                    "SELECT COUNT(*) FROM temp.gamma_audit_expected_tokens"
                ).fetchone()[0]

            self.assertTrue(partition["complete"], partition["errors"])
            self.assertEqual(expected_identity_count, 1)
            self.assertEqual(expected_token_count, 2)
            self.assertEqual(partition["unique_markets"], 1)
            self.assertEqual(partition["unique_tokens"], 2)

    def test_partition_audit_streams_large_sqlite_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp))
            del manifest  # Partition-level verification deliberately tests row streaming.
            uri = snapshot.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as connection:
                connection.row_factory = sqlite3.Row
                scan = connection.execute(
                    """SELECT scan_id, collection, protocol_version, closed,
                              page_size, parser_revision, checkpoint_json
                       FROM gamma_scans
                       WHERE collection='events' AND protocol_version='v1' AND closed=0"""
                ).fetchone()
                guarded = NoFetchAllConnection(connection)
                partition = _audit_partition(guarded, scan)

            self.assertTrue(partition["complete"], partition["errors"])
            self.assertEqual(partition["pages"], 1)
            self.assertEqual(partition["unique_events"], 1)

    def test_rejection_reason_diagnostics_are_reported_without_raw_payload(self):
        responses_override = {
            ("events", "v1", False): {
                "events": [{"id": 123, "title": "invalid numeric event ID"}],
                "next_cursor": None,
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(
                Path(tmp),
                responses_override=responses_override,
                allow_rejections=True,
            )
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            partition = next(
                item for item in result["partitions"]
                if item["collection"] == "events"
                and item["protocol_version"] == "v1"
                and item["closed"] is False
            )

            self.assertFalse(result["accepted"])
            self.assertEqual(partition["rejected_records"], 1)
            self.assertEqual(
                sum(item["count"] for item in partition["rejection_reason_counts"]),
                1,
            )
            self.assertIn("event.id", partition["rejection_reason_counts"][0]["reason"])
            self.assertEqual(len(partition["rejection_samples"]), 1)
            sample = partition["rejection_samples"][0]
            self.assertEqual((sample["page_number"], sample["item_index"]), (1, 0))
            self.assertEqual(len(sample["raw_sha256"]), 64)
            self.assertNotIn("raw_json", sample)
            self.assertEqual(partition["rejection_samples_omitted"], 0)

    def test_rejection_diagnostics_bound_high_cardinality_and_long_untrusted_reasons(self):
        unique_reasons = MAX_REJECTION_REASON_BUCKETS + 10
        records = []
        for index in range(unique_reasons):
            event_id = f"event-{index:03d}-" + ("x" * 512)
            records.append({
                "id": event_id,
                "slug": f"event-{index:03d}",
                "title": "first observation",
            })
            records.append({
                "id": event_id,
                "slug": f"event-{index:03d}",
                "title": "conflicting second observation",
            })
        responses_override = {
            ("events", "v1", False): {
                "events": records,
                "next_cursor": None,
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(
                Path(tmp),
                responses_override=responses_override,
                allow_rejections=True,
                page_size=len(records) + 1,
            )
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            partition = next(
                item for item in result["partitions"]
                if item["collection"] == "events"
                and item["protocol_version"] == "v1"
                and item["closed"] is False
            )

        self.assertFalse(result["accepted"])
        self.assertEqual(partition["rejected_records"], unique_reasons)
        self.assertLessEqual(
            len(partition["rejection_reason_counts"]),
            MAX_REJECTION_REASON_BUCKETS,
        )
        self.assertTrue(all(
            len(item["reason"].encode("utf-8")) <= MAX_REJECTION_REASON_BYTES
            for item in partition["rejection_reason_counts"]
        ))
        self.assertTrue(all(
            item["truncated"]
            for item in partition["rejection_reason_counts"]
        ))
        self.assertEqual(
            sum(item["count"] for item in partition["rejection_reason_counts"])
            + partition["rejection_reason_records_omitted"],
            unique_reasons,
        )
        self.assertTrue(all(
            0 <= item["bucket"] < MAX_REJECTION_REASON_BUCKETS
            for item in partition["rejection_reason_counts"]
        ))
        self.assertEqual(
            len({item["bucket"] for item in partition["rejection_reason_counts"]}),
            len(partition["rejection_reason_counts"]),
        )
        self.assertEqual(
            partition["rejection_reason_aggregation"], "sha256-bounded-reason-first-50"
        )
        self.assertEqual(partition["rejection_reason_buckets_omitted"], 10)
        self.assertTrue(partition["rejection_reason_buckets_omitted_is_upper_bound"])
        self.assertEqual(partition["rejection_reason_records_omitted"], 10)
        self.assertEqual(
            partition["rejection_reason_records_total"], unique_reasons
        )
        self.assertLessEqual(
            len(partition["rejection_samples"]), MAX_REJECTION_SAMPLES
        )
        self.assertEqual(len(partition["rejection_samples"]), MAX_REJECTION_SAMPLES)
        self.assertTrue(all(
            len(sample["reason"].encode("utf-8")) <= MAX_REJECTION_REASON_BYTES
            for sample in partition["rejection_samples"]
        ))
        self.assertTrue(all(
            sample["reason_truncated"]
            for sample in partition["rejection_samples"]
        ))
        self.assertEqual(
            partition["rejection_samples_omitted"],
            unique_reasons - MAX_REJECTION_SAMPLES,
        )
        self.assertTrue(all("raw_json" not in sample for sample in partition["rejection_samples"]))

    def test_rejection_reason_diagnostics_bound_utf8_bytes_for_multibyte_ids(self):
        # The diagnostic cap is in UTF-8 bytes, not Python/SQLite characters.
        # A long multibyte ID reaches the duplicate-conflict reason without
        # changing the raw rejected payload or acceptance semantics.
        event_id = "event-" + ("😀" * 300)
        responses_override = {
            ("events", "v1", False): {
                "events": [
                    {"id": event_id, "slug": "first", "title": "first observation"},
                    {"id": event_id, "slug": "second", "title": "conflicting observation"},
                ],
                "next_cursor": None,
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(
                Path(tmp),
                responses_override=responses_override,
                allow_rejections=True,
            )
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            partition = next(
                item for item in result["partitions"]
                if item["collection"] == "events"
                and item["protocol_version"] == "v1"
                and item["closed"] is False
            )

        self.assertFalse(result["accepted"])
        self.assertEqual(partition["rejected_records"], 1)
        self.assertEqual(
            sum(item["count"] for item in partition["rejection_reason_counts"]),
            1,
        )
        self.assertTrue(all(
            len(item["reason"].encode("utf-8")) <= MAX_REJECTION_REASON_BYTES
            for item in partition["rejection_reason_counts"]
        ))
        self.assertTrue(all(
            len(item["reason"].encode("utf-8")) <= MAX_REJECTION_REASON_BYTES
            for item in partition["rejection_samples"]
        ))

    def test_rejection_bucket_truncation_disambiguates_same_prefix_in_both_orders(self):
        prefix = "r" * MAX_REJECTION_REASON_PREFIX_CHARS
        scan_id = "events:v2:closed=1:limit=100"
        cases = (
            (prefix, prefix + "tail"),
            (prefix + "tail", prefix),
        )
        for first_reason, second_reason in cases:
            with self.subTest(first_reason_is_truncated=first_reason != prefix):
                def inject(db):
                    db.executemany(
                        """INSERT INTO gamma_rejected_records
                           (scan_id, page_number, item_index, raw_json, reason)
                           VALUES (?, 1, ?, '{}', ?)""",
                        (
                            (scan_id, 0, first_reason),
                            (scan_id, 1, second_reason),
                        ),
                    )

                with tempfile.TemporaryDirectory() as tmp:
                    snapshot, manifest = make_snapshot(Path(tmp), mutation=inject)
                    result = audit_gamma_database(snapshot, manifest_path=manifest)
                    partition = next(
                        item for item in result["partitions"]
                        if item["scan_id"] == scan_id
                    )

                self.assertFalse(result["accepted"])
                buckets = partition["rejection_reason_counts"]
                self.assertEqual(len(buckets), 2)
                self.assertEqual([item["count"] for item in buckets], [1, 1])
                self.assertEqual(len({item["reason_hash"] for item in buckets}), 2)
                self.assertEqual(
                    {item["reason"] for item in buckets},
                    {
                        prefix,
                        prefix + "...#" + hashlib.sha256(
                            (prefix + "tail").encode("utf-8")
                        ).hexdigest()[:16],
                    },
                )
                self.assertEqual(
                    [sample["reason_truncated"] for sample in partition["rejection_samples"]],
                    [first_reason != prefix, second_reason != prefix],
                )

    def test_oversized_persisted_rejection_reason_is_not_materialized(self):
        scan_id = "events:v1:closed=0:limit=100"
        first = event_record()
        conflict = {**first, "title": "conflicting duplicate observation"}
        responses_override = {
            ("events", "v1", False): {
                "events": [first, conflict], "next_cursor": None,
            }
        }

        def inject(db):
            rejected = db.execute(
                """SELECT page_number, item_index FROM gamma_rejected_records
                   WHERE scan_id=?""",
                (scan_id,),
            ).fetchone()
            self.assertIsNotNone(rejected)
            db.execute(
                """UPDATE gamma_rejected_records SET reason=?
                   WHERE scan_id=? AND page_number=? AND item_index=?""",
                ("x" * 513, scan_id, rejected["page_number"], rejected["item_index"]),
            )

        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(
                Path(tmp),
                responses_override=responses_override,
                allow_rejections=True,
                mutation=inject,
            )
            with patch("paper_factory.gamma_audit.MAX_REJECTION_REASON_SOURCE_BYTES", 512):
                result = audit_gamma_database(snapshot, manifest_path=manifest)
            partition = next(
                item for item in result["partitions"]
                if item["scan_id"] == scan_id
            )

        self.assertFalse(result["accepted"])
        self.assertEqual(partition["rejection_reason_source_byte_limit"], 512)
        self.assertEqual(partition["rejected_records"], 1)
        self.assertEqual(partition["rejection_reason_records_total"], 1)
        self.assertEqual(partition["rejection_reason_records_omitted"], 1)
        self.assertEqual(partition["rejection_reason_oversized_records"], 1)
        self.assertEqual(partition["rejection_reason_counts"], [])
        self.assertEqual(len(partition["rejection_samples"]), 1)
        sample = partition["rejection_samples"][0]
        self.assertEqual(sample["reason"], "oversized reason omitted")
        self.assertIsNone(sample["reason_hash"])
        self.assertTrue(sample["reason_truncated"])

    def test_non_boolean_closed_partition_value_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp))
            with closing(sqlite3.connect(snapshot)) as db, db:
                # Simulate a legacy/corrupted schema without the writer-side CHECK.
                db.execute("PRAGMA writable_schema=ON")
                db.execute(
                    """UPDATE sqlite_master
                       SET sql=replace(sql, 'closed INTEGER NOT NULL CHECK(closed IN (0,1))',
                                          'closed INTEGER NOT NULL')
                       WHERE type='table' AND name='gamma_scans'"""
                )
                db.execute("PRAGMA writable_schema=OFF")
                version = db.execute("PRAGMA schema_version").fetchone()[0]
                db.execute(f"PRAGMA schema_version={int(version) + 1}")

            # Reopen so SQLite reparses the altered schema before injecting the row.
            with closing(sqlite3.connect(snapshot)) as db, db:
                db.execute(
                    "UPDATE gamma_scans SET closed=2 WHERE scan_id=?",
                    ("events:v1:closed=1:limit=100",),
                )

            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any(
                "closed must be the integer 0 or 1" in error
                for partition in result["partitions"]
                for error in partition["errors"]
            ))

    def test_non_integral_partition_page_size_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp))
            with closing(sqlite3.connect(snapshot)) as db, db:
                # SQLite INTEGER affinity permits a REAL value when CHECKs allow it.
                db.execute(
                    "UPDATE gamma_scans SET page_size=100.5 WHERE scan_id=?",
                    ("events:v1:closed=0:limit=100",),
                )

            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any(
                "page_size must be a positive exact integer" in error
                for partition in result["partitions"]
                for error in partition["errors"]
            ))

    def test_persisted_page_number_must_be_an_exact_integer(self):
        def mutate(db):
            db.execute(
                "UPDATE gamma_pages SET page_number=1.5 WHERE scan_id=?",
                ("events:v1:closed=0:limit=100",),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any(
                "gamma_pages page_number must be a positive exact integer" in error
                for partition in result["partitions"]
                for error in partition["errors"]
            ))

    def test_persisted_rejected_record_page_number_must_be_an_exact_integer(self):
        def mutate(db):
            scan_id = "events:v1:closed=0:limit=100"
            # Keep the composite foreign key valid while injecting a REAL
            # coordinate into both sides of the page/rejection relationship.
            db.execute(
                "UPDATE gamma_pages SET page_number=1.5 WHERE scan_id=? AND page_number=1",
                (scan_id,),
            )
            db.execute(
                "INSERT INTO gamma_rejected_records "
                "(scan_id, page_number, item_index, raw_json, reason) "
                "VALUES (?, ?, ?, ?, ?)",
                (scan_id, 1.5, 0, "{}", "corrupt fixture row"),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any(
                "gamma_rejected_records page_number must be a positive exact integer" in error
                for partition in result["partitions"]
                for error in partition["errors"]
            ), result["errors"])

    def test_persisted_rejected_record_scalars_are_not_coerced(self):
        cases = [
            ("item_index", 0.5, "gamma_rejected_records item_index"),
            ("raw_json", sqlite3.Binary(b"{}"), "gamma_rejected_records raw_json"),
            ("reason", sqlite3.Binary(b"invalid"), "gamma_rejected_records reason"),
        ]
        for field, value, expected_error in cases:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                def mutate(db):
                    columns = {
                        "page_number": 1,
                        "item_index": 0,
                        "raw_json": "{}",
                        "reason": "corrupt fixture row",
                    }
                    columns[field] = value
                    db.execute(
                        "INSERT INTO gamma_rejected_records "
                        "(scan_id, page_number, item_index, raw_json, reason) "
                        "VALUES (?, ?, ?, ?, ?)",
                        ("events:v1:closed=0:limit=100", columns["page_number"],
                         columns["item_index"], columns["raw_json"], columns["reason"]),
                    )
                snapshot, manifest = make_snapshot(Path(tmp), mutate)
                result = audit_gamma_database(snapshot, manifest_path=manifest)
                self.assertFalse(result["accepted"])
                self.assertTrue(any(
                    expected_error in error
                    for partition in result["partitions"]
                    for error in partition["errors"]
                ), result["errors"])

    def test_oversized_persisted_rejection_text_is_rejected_before_materialization(self):
        responses_override = {
            ("events", "v1", False): {
                "events": [{"slug": "missing-event-id"}],
                "next_cursor": None,
            }
        }
        scan_id = "events:v1:closed=0:limit=100"
        for field in ("raw_json", "reason"):
            with self.subTest(field=field), tempfile.TemporaryDirectory() as tmp:
                ceiling_holder = []

                def inject_oversized_rejection(db):
                    page_ceiling = db.execute(
                        "SELECT MAX(length(CAST(raw_json AS BLOB))) FROM gamma_pages"
                    ).fetchone()[0]
                    ceiling = max(1024, int(page_ceiling or 0)) + 1
                    ceiling_holder.append(ceiling)
                    cursor = db.execute(
                        f"UPDATE gamma_rejected_records SET {field}=? WHERE scan_id=?",
                        ("x" * (ceiling + 1), scan_id),
                    )
                    self.assertEqual(cursor.rowcount, 1)

                snapshot, manifest = make_snapshot(
                    Path(tmp),
                    mutation=inject_oversized_rejection,
                    responses_override=responses_override,
                    allow_rejections=True,
                )

                with patch(
                    "paper_factory.gamma_audit.MAX_RAW_JSON_BYTES",
                    ceiling_holder[0],
                ):
                    result = audit_gamma_database(snapshot, manifest_path=manifest)

                self.assertFalse(result["accepted"])
                self.assertTrue(any(
                    f"gamma_rejected_records {field} exceeds" in error
                    for partition in result["partitions"]
                    for error in partition["errors"]
                ), result["errors"])


    def test_page_hash_tampering_is_rejected_even_when_reconciliation_looks_complete(self):
        def mutate(db):
            db.execute(
                "UPDATE gamma_pages SET raw_sha256=? WHERE scan_id=?",
                ("0" * 64, "events:v1:closed=0:limit=100"),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any("raw SHA-256 mismatch" in error for error in result["errors"]))
            self.assertTrue(result["reconciliation"]["complete"])

    def test_receipt_cursor_tampering_is_rejected(self):
        def mutate(db):
            db.execute(
                "UPDATE gamma_pages SET next_cursor='tampered' WHERE scan_id=?",
                ("events:v1:closed=0:limit=100",),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any("next cursor" in error or "receipt field next_cursor" in error
                                for error in result["errors"]))

    def test_adaptive_request_attempt_history_is_independently_validated(self):
        mutations = [
            (
                "invalid safe-halving sequence",
                lambda payload: payload.update({
                    "request_attempts": [100, 40, 25],
                    "size_limit_failures": 2,
                }),
                ("safe-halving", "final request attempt"),
            ),
            (
                "failure count mismatch",
                lambda payload: payload.update({
                    "request_attempts": [100],
                    "size_limit_failures": 1,
                }),
                ("size_limit_failures does not reconcile",),
            ),
            (
                "unpaired telemetry fields",
                lambda payload: payload.pop("request_attempts"),
                ("fields must be supplied together",),
            ),
        ]
        for label, change, expected_errors in mutations:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                def mutate(db):
                    scan_id = "events:v1:closed=0:limit=100"
                    row = db.execute(
                        "SELECT receipt_json FROM gamma_pages WHERE scan_id=?",
                        (scan_id,),
                    ).fetchone()
                    payload = json.loads(row[0])
                    change(payload)
                    db.execute(
                        "UPDATE gamma_pages SET receipt_json=? WHERE scan_id=?",
                        (json.dumps(payload, sort_keys=True, separators=(",", ":")), scan_id),
                    )
                snapshot, manifest = make_snapshot(Path(tmp), mutate)
                result = audit_gamma_database(snapshot, manifest_path=manifest)
                self.assertFalse(result["accepted"])
                self.assertTrue(
                    any(any(expected in error for expected in expected_errors)
                        for error in result["errors"]),
                    result["errors"],
                )

    def test_legacy_receipts_without_attempt_history_remain_auditable(self):
        def mutate(db):
            scan_id = "events:v1:closed=0:limit=100"
            row = db.execute(
                "SELECT receipt_json FROM gamma_pages WHERE scan_id=?",
                (scan_id,),
            ).fetchone()
            payload = json.loads(row[0])
            payload.pop("request_attempts", None)
            payload.pop("size_limit_failures", None)
            db.execute(
                "UPDATE gamma_pages SET receipt_json=? WHERE scan_id=?",
                (json.dumps(payload, sort_keys=True, separators=(",", ":")), scan_id),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertTrue(result["accepted"], result["errors"])

    def test_incomplete_partition_is_rejected(self):
        def mutate(db):
            row = db.execute(
                "SELECT checkpoint_json FROM gamma_scans WHERE scan_id=?",
                ("markets:v2:closed=1:limit=100",),
            ).fetchone()
            payload = json.loads(row[0])
            payload["complete"] = False
            db.execute(
                "UPDATE gamma_scans SET checkpoint_json=? WHERE scan_id=?",
                (json.dumps(payload, sort_keys=True, separators=(",", ":")),
                 "markets:v2:closed=1:limit=100"),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertLess(result["partitions_verified"], 8)
            self.assertTrue(any("null completion cursor" in error for error in result["errors"]))

    def test_missing_partition_is_rejected(self):
        def mutate(db):
            db.execute("PRAGMA foreign_keys=OFF")
            scan_id = "events:v2:closed=1:limit=100"
            db.execute("DELETE FROM gamma_pages WHERE scan_id=?", (scan_id,))
            db.execute("DELETE FROM gamma_scans WHERE scan_id=?", (scan_id,))
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertLess(result["partitions_verified"], 8)
            self.assertTrue(any("missing partition" in error for error in result["errors"]))

    def test_non_standalone_wal_database_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot, manifest = make_snapshot(root)
            with closing(sqlite3.connect(snapshot)) as db:
                db.execute("PRAGMA journal_mode=WAL")
            result = audit_gamma_database(snapshot, manifest_path=None)
            self.assertFalse(result["accepted"])
            self.assertNotEqual(result["journal_mode"], "delete")

    def test_manifest_tampering_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp))
            with snapshot.open("ab") as handle:
                handle.write(b"tamper")
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertFalse(result["manifest_verified"])
            self.assertTrue(any("manifest verification failed" in error for error in result["errors"]))


    def test_record_fingerprint_checkpoint_tampering_is_rejected(self):
        def mutate(db):
            scan_id = "events:v1:closed=0:limit=100"
            row = db.execute(
                "SELECT checkpoint_json FROM gamma_scans WHERE scan_id=?", (scan_id,)
            ).fetchone()
            payload = json.loads(row[0])
            # Schema-v4 compact heads contain scalar counters only. Tampering
            # with records_seen must disagree with independently parsed pages.
            payload["records_seen"] += 1
            db.execute(
                "UPDATE gamma_scans SET checkpoint_json=? WHERE scan_id=?",
                (json.dumps(payload, sort_keys=True, separators=(",", ":")), scan_id),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any("records_seen" in error
                                for error in result["errors"]))

    def test_partition_primary_key_tampering_is_rejected(self):
        def mutate(db):
            # The v2/closed market partition has no child rows in the fixture,
            # so this changes only its parent key and isolates the key invariant.
            old_id = "events:v2:closed=1:limit=100"
            new_id = "corrupted-partition-key"
            # Move the page child first, then its parent, with foreign-key
            # enforcement off on this test connection; the final snapshot
            # still has a valid FK graph but a non-canonical scan primary key.
            db.execute(
                "UPDATE gamma_pages SET scan_id=? WHERE scan_id=?",
                (new_id, old_id),
            )
            db.execute(
                "UPDATE gamma_scans SET scan_id=? WHERE scan_id=?",
                (new_id, old_id),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any("primary key does not match" in error
                                for error in result["errors"]))


    def test_missing_manifest_blocks_even_otherwise_valid_catalogue(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp))
            result = audit_gamma_database(snapshot, manifest_path=None)
            self.assertFalse(result["accepted"])
            self.assertIs(result["manifest_verified"], False)
            self.assertEqual(result["partitions_verified"], 8)
            self.assertTrue(any("manifest is required" in error for error in result["errors"]))

    def test_cli_writes_machine_readable_report_and_returns_acceptance_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp))
            report = Path(tmp) / "audit-report.json"
            from paper_factory.gamma_audit import main
            exit_code = main([
                "--database", str(snapshot),
                "--manifest", str(manifest),
                "--report", str(report),
            ])
            self.assertEqual(exit_code, 0)
            payload = json.loads(report.read_text(encoding="utf-8"))
            self.assertTrue(payload["accepted"])
            self.assertEqual(payload["partitions_verified"], 8)


    def test_receipt_boolean_fields_must_be_json_booleans(self):
        def mutate(db):
            scan_id = "events:v1:closed=0:limit=100"
            row = db.execute(
                "SELECT receipt_json FROM gamma_pages WHERE scan_id=?", (scan_id,)
            ).fetchone()
            payload = json.loads(row[0])
            payload["scan_complete"] = 1
            db.execute(
                "UPDATE gamma_pages SET receipt_json=? WHERE scan_id=?",
                (json.dumps(payload, sort_keys=True, separators=(",", ":")), scan_id),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any("scan_complete must be a JSON boolean" in error
                                for error in result["errors"]))

    def test_receipt_counters_must_be_json_integers_not_booleans(self):
        def mutate(db):
            scan_id = "events:v1:closed=0:limit=100"
            row = db.execute(
                "SELECT receipt_json FROM gamma_pages WHERE scan_id=?", (scan_id,)
            ).fetchone()
            payload = json.loads(row[0])
            payload["item_count"] = True
            db.execute(
                "UPDATE gamma_pages SET receipt_json=? WHERE scan_id=?",
                (json.dumps(payload, sort_keys=True, separators=(",", ":")), scan_id),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any("item_count must be a nonnegative JSON integer" in error
                                for error in result["errors"]))

    def test_receipt_retrieved_at_must_be_timezone_aware(self):
        def mutate(db):
            scan_id = "events:v1:closed=0:limit=100"
            row = db.execute(
                "SELECT receipt_json FROM gamma_pages WHERE scan_id=?", (scan_id,)
            ).fetchone()
            payload = json.loads(row[0])
            payload["retrieved_at"] = "2026-12-28T00:00:00"
            db.execute(
                "UPDATE gamma_pages SET receipt_json=? WHERE scan_id=?",
                (json.dumps(payload, sort_keys=True, separators=(",", ":")), scan_id),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any("retrieved_at must be timezone-aware" in error
                                for error in result["errors"]))

    def test_receipt_closed_must_be_json_boolean(self):
        def mutate(db):
            scan_id = "events:v1:closed=0:limit=100"
            row = db.execute(
                "SELECT receipt_json FROM gamma_pages WHERE scan_id=?", (scan_id,)
            ).fetchone()
            payload = json.loads(row[0])
            payload["closed"] = 0
            db.execute(
                "UPDATE gamma_pages SET receipt_json=? WHERE scan_id=?",
                (json.dumps(payload, sort_keys=True, separators=(",", ":")), scan_id),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any("closed must be a JSON boolean" in error
                                for error in result["errors"]))

    def test_persisted_event_record_must_match_raw_page_identity(self):
        def mutate(db):
            scan_id = "events:v1:closed=0:limit=100"
            replacement = json.dumps({
                "id": "event-1",
                "slug": "tampered-slug",
                "title": "Tampered event",
                "markets": [{"id": "market-1"}],
            }, sort_keys=True, separators=(",", ":"))
            db.execute(
                "UPDATE gamma_events SET raw_json=? WHERE scan_id=?",
                (replacement, scan_id),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any("event event-1 stored raw SHA-256 mismatch" in error
                                for error in result["errors"]))
            self.assertTrue(any("persisted event identity rows differ" in error
                                for error in result["errors"]))

    def test_persisted_typed_token_rows_must_match_raw_market_pages(self):
        def mutate(db):
            scan_id = "markets:v1:closed=0:limit=100"
            db.execute(
                "UPDATE gamma_tokens SET identifier_value=? WHERE scan_id=? AND outcome=?",
                ("tampered-token", scan_id, "YES"),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any("persisted typed outcome-token rows differ" in error
                                for error in result["errors"]))
            self.assertTrue(result["reconciliation"]["complete"])

    def test_completed_checkpoint_without_any_source_page_is_rejected(self):
        def mutate(db):
            scan_id = "events:v2:closed=1:limit=100"
            row = db.execute(
                "SELECT checkpoint_json FROM gamma_scans WHERE scan_id=?",
                (scan_id,),
            ).fetchone()
            checkpoint = json.loads(row[0])
            # Preserve the exact schema-v4 compact-head field set; the
            # absence of page rows must be diagnosed as missing source evidence.
            for field in ("seen_fingerprints", "page_hashes", "cursor_history"):
                checkpoint.pop(field, None)
            checkpoint.update({
                "after_cursor": None,
                "pages_completed": 0,
                "records_seen": 0,
                "duplicate_records": 0,
                "complete": True,
                "rejected_records": 0,
                "effective_page_size": 100,
            })
            db.execute("DELETE FROM gamma_pages WHERE scan_id=?", (scan_id,))
            db.execute(
                "UPDATE gamma_scans SET checkpoint_json=? WHERE scan_id=?",
                (json.dumps(checkpoint, sort_keys=True, separators=(",", ":")), scan_id),
            )

        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            partition = next(
                item for item in result["partitions"]
                if item["scan_id"] == "events:v2:closed=1:limit=100"
            )
            self.assertIn("partition has no persisted source pages", partition["errors"])


    def test_cli_writes_failure_report_when_primary_artifact_is_missing(self):
        from paper_factory.gamma_audit import main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            report = root / "audit-report.json"
            exit_code = main([
                "--database", str(root / "missing.sqlite"),
                "--manifest", str(root / "missing-manifest.json"),
                "--report", str(report),
            ])
            self.assertEqual(exit_code, 2)
            payload = json.loads(report.read_text(encoding="utf-8"))
            self.assertFalse(payload["accepted"])
            self.assertTrue(payload["errors"])

    def test_failed_audit_preserves_primary_snapshot_and_manifest(self):
        from paper_factory.gamma_audit import main

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot, manifest = make_snapshot(root)
            snapshot_before = snapshot.read_bytes()
            manifest_before = manifest.read_bytes()
            report = root / "audit-report.json"

            # A corrupted manifest must produce a failed report without changing
            # either immutable primary artifact input.
            manifest.write_text("{", encoding="utf-8")
            corrupted_manifest = manifest.read_bytes()
            exit_code = main([
                "--database", str(snapshot),
                "--manifest", str(manifest),
                "--report", str(report),
            ])
            self.assertEqual(exit_code, 1)
            payload = json.loads(report.read_text(encoding="utf-8"))
            self.assertFalse(payload["accepted"])
            self.assertTrue(any("manifest" in error.lower() for error in payload["errors"]))
            self.assertEqual(snapshot.read_bytes(), snapshot_before)
            self.assertEqual(manifest.read_bytes(), corrupted_manifest)



    def test_valid_adaptive_attempt_history_is_accepted(self):
        def mutate(db):
            scan_id = "events:v1:closed=0:limit=100"
            row = db.execute(
                "SELECT receipt_json FROM gamma_pages WHERE scan_id=?", (scan_id,)
            ).fetchone()
            receipt = json.loads(row[0])
            receipt["request_limit"] = 25
            receipt["request_attempts"] = [100, 50, 25]
            receipt["size_limit_failures"] = 2
            db.execute(
                "UPDATE gamma_pages SET receipt_json=? WHERE scan_id=?",
                (json.dumps(receipt, sort_keys=True, separators=(",", ":")), scan_id),
            )

            row = db.execute(
                "SELECT checkpoint_json FROM gamma_scans WHERE scan_id=?", (scan_id,)
            ).fetchone()
            checkpoint = json.loads(row[0])
            checkpoint["effective_page_size"] = 25
            db.execute(
                "UPDATE gamma_scans SET checkpoint_json=? WHERE scan_id=?",
                (json.dumps(checkpoint, sort_keys=True, separators=(",", ":")), scan_id),
            )

        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertTrue(result["accepted"], result["errors"])

    def test_receipt_adaptive_attempt_history_must_follow_safe_halving(self):
        def mutate(db):
            scan_id = "events:v1:closed=0:limit=100"
            row = db.execute(
                "SELECT receipt_json FROM gamma_pages WHERE scan_id=?", (scan_id,)
            ).fetchone()
            payload = json.loads(row[0])
            payload["request_attempts"] = [100, 40, 25]
            payload["size_limit_failures"] = 2
            payload["request_limit"] = 25
            db.execute(
                "UPDATE gamma_pages SET receipt_json=? WHERE scan_id=?",
                (json.dumps(payload, sort_keys=True, separators=(",", ":")), scan_id),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any("do not follow safe halving" in error
                                for error in result["partitions"][0]["errors"]))

    def test_receipt_attempt_history_fields_must_be_paired(self):
        def mutate(db):
            scan_id = "events:v1:closed=0:limit=100"
            row = db.execute(
                "SELECT receipt_json FROM gamma_pages WHERE scan_id=?", (scan_id,)
            ).fetchone()
            payload = json.loads(row[0])
            payload.pop("size_limit_failures", None)
            db.execute(
                "UPDATE gamma_pages SET receipt_json=? WHERE scan_id=?",
                (json.dumps(payload, sort_keys=True, separators=(",", ":")), scan_id),
            )
        with tempfile.TemporaryDirectory() as tmp:
            snapshot, manifest = make_snapshot(Path(tmp), mutate)
            result = audit_gamma_database(snapshot, manifest_path=manifest)
            self.assertFalse(result["accepted"])
            self.assertTrue(any("fields must be supplied together" in error
                                for error in result["partitions"][0]["errors"]))


if __name__ == "__main__":
    unittest.main()

