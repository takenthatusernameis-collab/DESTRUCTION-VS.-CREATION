import json
import sqlite3
import tempfile
import unittest
from unittest import mock

from _gamma_streaming_test_helpers import NoFetchAllConnection
from pathlib import Path

from paper_factory.gamma_store import GammaDiscoveryStore
from paper_factory.gamma_reconcile import (
    _tokens_from_payload,
    reconcile_gamma_catalogue,
)


class GammaReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "gamma.sqlite"
        GammaDiscoveryStore(self.path)
        self.db = sqlite3.connect(self.path)
        self.addCleanup(self.db.close)
        self.db.execute("PRAGMA foreign_keys = ON")
        for collection in ("events", "markets"):
            for version in ("v1", "v2"):
                for closed in (0, 1):
                    scan_id = f"{collection}:{version}:closed={closed}:limit=2"
                    checkpoint = json.dumps({"complete": True})
                    self.db.execute(
                        """INSERT INTO gamma_scans
                        (scan_id, collection, protocol_version, closed, page_size,
                         checkpoint_json, updated_at)
                        VALUES (?, ?, ?, ?, 2, ?, '2026-12-23T00:00:00+00:00')""",
                        (scan_id, collection, version, closed, checkpoint),
                    )
        self.db.commit()

    def add_event(self, scan_closed, event_id="e1", markets=None, slug="event"):
        scan_id = f"events:v1:closed={scan_closed}:limit=2"
        payload = {"id": event_id, "slug": slug, "title": "Event",
                   "markets": [{"id": x} for x in (markets or [])]}
        self.db.execute(
            """INSERT INTO gamma_events
            (scan_id, event_id, raw_json, raw_json_zlib, raw_sha256)
            VALUES (?, ?, ?, NULL, ?)""",
            (scan_id, event_id, json.dumps(payload), "a" * 64),
        )

    def add_market(self, scan_closed, market_id="m1", condition="c1",
                   events=None, token="t1"):
        scan_id = f"markets:v1:closed={scan_closed}:limit=2"
        payload = {
            "id": market_id, "conditionId": condition,
            "events": [{"id": x} for x in (events or [])],
            "outcomes": '["YES","NO"]',
            "clobTokenIds": json.dumps([token, token + "-no"]),
        }
        self.db.execute(
            """INSERT INTO gamma_markets
            (scan_id, market_id, protocol_version, condition_id, raw_json, raw_json_zlib, raw_sha256)
            VALUES (?, ?, 'v1', ?, ?, NULL, ?)""",
            (scan_id, market_id, condition, json.dumps(payload), "b" * 64),
        )
        for outcome, identifier_kind, identifier_value in _tokens_from_payload(payload, "v1"):
            self.db.execute(
                "INSERT INTO gamma_tokens VALUES (?, ?, ?, ?, ?, ?)",
                (
                    scan_id, market_id, outcome, identifier_kind, identifier_value,
                    identifier_value if identifier_kind == "ctf_token_id" else None,
                ),
            )

    def test_reconciliation_streams_event_and_market_rows(self):
        self.add_event(0, markets=["m1"])
        self.add_market(0, events=["e1"])
        self.db.commit()

        real_connect = sqlite3.connect
        def guarded_connect(*args, **kwargs):
            return NoFetchAllConnection(
                real_connect(*args, **kwargs),
                guarded_tables=("gamma_events", "gamma_markets"),
            )

        with mock.patch(
            "paper_factory.gamma_reconcile.sqlite3.connect",
            side_effect=guarded_connect,
        ):
            result = reconcile_gamma_catalogue(self.path)

        self.assertTrue(result.ingestion_complete)
        self.assertEqual(result.events, 1)
        self.assertEqual(result.markets, 1)

    def test_reconciliation_preflights_oversized_payloads_before_decode(self):
        oversized_blob = b"GPZ1" + (b"x" * 20)
        for table in ("gamma_events", "gamma_markets"):
            with self.subTest(table=table):
                self.db.execute("DELETE FROM gamma_events")
                self.db.execute("DELETE FROM gamma_markets")
                if table == "gamma_events":
                    self.db.execute(
                        """INSERT INTO gamma_events
                           (scan_id, event_id, raw_json, raw_json_zlib, raw_sha256)
                           VALUES ('events:v1:closed=0:limit=2','oversized','',?,?)""",
                        (oversized_blob, "a" * 64),
                    )
                else:
                    self.db.execute(
                        """INSERT INTO gamma_markets
                           (scan_id, market_id, protocol_version, condition_id,
                            raw_json, raw_json_zlib, raw_sha256)
                           VALUES ('markets:v1:closed=0:limit=2','oversized','v1','c1','',?,?)""",
                        (oversized_blob, "b" * 64),
                    )
                self.db.commit()
                with (
                    mock.patch("paper_factory.gamma_reconcile.MAX_RAW_JSON_BYTES", 16),
                    mock.patch(
                        "paper_factory.gamma_payload.decode_payload",
                        side_effect=AssertionError("oversized BLOB reached the Python decoder"),
                    ),
                ):
                    with self.assertRaisesRegex(ValueError, f"{table} contains"):
                        reconcile_gamma_catalogue(self.path)

    def test_reconciles_cross_partition_links_and_duplicate_observations(self):
        self.add_event(0, markets=["m1"])
        self.add_event(1, markets=["m1"])
        self.add_market(0, events=["e1"])
        self.add_market(1, events=["e1"])
        self.db.commit()

        result = reconcile_gamma_catalogue(self.path)
        self.assertTrue(result.ingestion_complete)
        self.assertTrue(result.complete)
        self.assertTrue(result.to_dict()["ingestion_complete"])
        self.assertTrue(result.to_dict()["complete"])
        self.assertEqual((result.partitions_expected, result.partitions_complete), (8, 8))
        self.assertEqual((result.events, result.markets, result.outcome_tokens), (1, 1, 2))
        self.assertEqual(result.event_market_links, 1)
        self.assertEqual(result.orphan_event_market_references, ())
        self.assertEqual(result.duplicate_event_observations, 1)
        self.assertEqual(result.duplicate_market_observations, 1)
        self.assertEqual(result.conflict_count, 0)

    def test_detects_market_token_and_orphan_reference_conflicts(self):
        self.add_event(0, markets=["m1", "missing"])
        self.add_market(0, events=["unknown"])
        self.add_market(1, condition="different-condition", token="t2")
        self.add_market(1, market_id="m2", condition="c2", token="t1")
        self.db.commit()

        result = reconcile_gamma_catalogue(self.path)
        self.assertIn("m1", result.market_identity_conflicts)
        self.assertTrue(result.token_identity_conflicts)
        self.assertIn("event:e1->market:missing", result.orphan_event_market_references)
        self.assertIn("market:m1->event:unknown", result.orphan_event_market_references)
        self.assertTrue(result.ingestion_complete)
        self.assertGreater(result.conflict_count, 0)
        self.assertFalse(result.complete)
        self.assertTrue(result.to_dict()["ingestion_complete"])
        self.assertFalse(result.to_dict()["complete"])

    def test_malformed_rejection_count_fails_closed(self):
        scan_id = "events:v1:closed=0:limit=2"
        self.db.execute(
            "UPDATE gamma_scans SET checkpoint_json=? WHERE scan_id=?",
            (json.dumps({"complete": True, "rejected_records": "unknown"}), scan_id),
        )
        self.db.commit()

        result = reconcile_gamma_catalogue(self.path)
        self.assertTrue(result.ingestion_complete)
        self.assertFalse(result.complete)
        self.assertEqual(result.partitions_complete, 8)
        self.assertEqual(len(result.rejection_count_conflicts), 1)

    def test_persisted_rejection_rows_are_authoritative(self):
        scan_id = "events:v1:closed=0:limit=2"
        self.db.execute(
            """INSERT INTO gamma_pages
            (scan_id, page_number, request_cursor, next_cursor, raw_json,
             raw_json_zlib, raw_sha256, receipt_json, retrieved_at)
            VALUES (?, 1, NULL, NULL, '{}', NULL, ?, '{}', '2026-12-23T00:00:00+00:00')""",
            (scan_id, "a" * 64),
        )
        self.db.execute(
            """INSERT INTO gamma_rejected_records
            VALUES (?, 1, 0, '{"id":123}', 'invalid event id')""",
            (scan_id,),
        )
        self.db.commit()

        result = reconcile_gamma_catalogue(self.path)
        self.assertTrue(result.ingestion_complete)
        self.assertEqual(result.rejected_records, 1)
        self.assertEqual(len(result.rejection_count_conflicts), 1)
        self.assertFalse(result.complete)

    def test_checkpoint_rejection_counter_cannot_hide_missing_ledger_rows(self):
        scan_id = "events:v1:closed=0:limit=2"
        self.db.execute(
            "UPDATE gamma_scans SET checkpoint_json=? WHERE scan_id=?",
            (json.dumps({"complete": True, "rejected_records": 1}), scan_id),
        )
        self.db.commit()

        result = reconcile_gamma_catalogue(self.path)
        self.assertTrue(result.ingestion_complete)
        self.assertEqual(result.rejected_records, 0)
        self.assertEqual(len(result.rejection_count_conflicts), 1)
        self.assertFalse(result.complete)

    def test_incomplete_partition_is_not_reported_complete(self):
        self.db.execute(
            "UPDATE gamma_scans SET checkpoint_json=? WHERE scan_id=?",
            (json.dumps({"complete": False}), "markets:v2:closed=1:limit=2"),
        )
        self.db.commit()
        result = reconcile_gamma_catalogue(self.path)
        self.assertFalse(result.complete)
        self.assertEqual(result.partitions_complete, 7)

    def test_decodes_v2_outcome_keyed_token_mapping(self):
        payload = {
            "outcomes": {
                "YES": {"token_id": "token-yes"},
                "NO": {"tokenId": "token-no"},
            }
        }
        self.assertEqual(
            _tokens_from_payload(payload),
            (("NO", "ctf_token_id", "token-no"), ("YES", "ctf_token_id", "token-yes")),
        )

    def test_rejects_malformed_v2_outcome_mapping(self):
        malformed = [
            {"outcomes": {"YES": "token-yes"}},
            {"outcomes": {"YES": {"token_id": ""}}},
            {"outcomes": {"YES": {"token_id": "token-yes"}, "NO": {"token_id": "token-yes"}}},
            {"outcomes": {}},
        ]
        for payload in malformed:
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    _tokens_from_payload(payload)

    def test_decodes_official_v2_position_ids_without_token_coercion(self):
        payload = {
            "version": "v2", "outcomes": '["Yes","No"]',
            "positionIds": ["position-yes", "position-no"],
            "clobTokenIds": None,
        }
        self.assertEqual(
            _tokens_from_payload(payload, "v2"),
            (("Yes", "protocol_v2_position_id", "position-yes"),
             ("No", "protocol_v2_position_id", "position-no")),
        )

    def test_v2_missing_position_id_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "positionId"):
            _tokens_from_payload({"version": "v2", "outcomes": {
                "Yes": {"tokenId": "wrong-kind"}
            }}, "v2")

    def test_same_opaque_value_in_different_protocol_kinds_is_not_collision(self):
        v1 = {"id": "ctf-m", "conditionId": "ctf-c", "outcomes": '["Yes"]',
              "clobTokenIds": '["shared-value"]'}
        v2 = {"id": "v2-m", "conditionId": "v2-c", "version": "v2",
              "outcomes": '["Yes"]', "positionIds": ["shared-value"]}
        self.db.execute("""INSERT INTO gamma_markets
            (scan_id, market_id, protocol_version, condition_id, raw_json, raw_json_zlib, raw_sha256)
            VALUES ('markets:v1:closed=0:limit=2','ctf-m','v1','ctf-c',?,NULL,?)""",
            (json.dumps(v1), "f"*64))
        for outcome, kind, value in _tokens_from_payload(v1, "v1"):
            self.db.execute(
                "INSERT INTO gamma_tokens VALUES (?, ?, ?, ?, ?, ?)",
                ("markets:v1:closed=0:limit=2", "ctf-m", outcome, kind, value, value),
            )
        self.db.execute("""INSERT INTO gamma_markets
            (scan_id, market_id, protocol_version, condition_id, raw_json, raw_json_zlib, raw_sha256)
            VALUES ('markets:v2:closed=0:limit=2','v2-m','v2','v2-c',?,NULL,?)""",
            (json.dumps(v2), "g"*64))
        for outcome, kind, value in _tokens_from_payload(v2, "v2"):
            self.db.execute(
                "INSERT INTO gamma_tokens VALUES (?, ?, ?, ?, ?, ?)",
                ("markets:v2:closed=0:limit=2", "v2-m", outcome, kind, value, None),
            )
        self.db.commit()
        result = reconcile_gamma_catalogue(self.path)
        self.assertEqual(result.token_identity_conflicts, ())
        self.assertTrue(result.complete)

    def test_reconciles_v2_tokens_and_detects_duplicate_token_identity(self):
        scan_id = "markets:v2:closed=0:limit=2"
        other_scan_id = "markets:v2:closed=1:limit=2"
        payload = {
            "id": "v2-market",
            "conditionId": "v2-condition",
            "events": [{"id": "v2-event"}],
            "outcomes": {
                "UP": {"positionId": "shared-position", "tokenId": None},
                "DOWN": {"positionId": "down-position", "tokenId": None},
            },
        }
        self.db.execute(
            """INSERT INTO gamma_events
            (scan_id, event_id, raw_json, raw_json_zlib, raw_sha256)
            VALUES (?, ?, ?, NULL, ?)""",
            ("events:v2:closed=0:limit=2", "v2-event",
             json.dumps({"id": "v2-event", "slug": "v2", "title": "V2", "markets": []}),
             "c" * 64),
        )
        self.db.execute(
            """INSERT INTO gamma_markets
            (scan_id, market_id, protocol_version, condition_id, raw_json, raw_json_zlib, raw_sha256)
            VALUES (?, ?, 'v2', ?, ?, NULL, ?)""",
            (scan_id, "v2-market", "v2-condition", json.dumps(payload), "d" * 64),
        )
        for outcome, kind, value in _tokens_from_payload(payload, "v2"):
            self.db.execute(
                "INSERT INTO gamma_tokens VALUES (?, ?, ?, ?, ?, ?)",
                (scan_id, "v2-market", outcome, kind, value, None),
            )
        other = dict(payload, id="other-market", conditionId="other-condition",
                     outcomes={"YES": {"positionId": "shared-position", "tokenId": None}})
        self.db.execute(
            """INSERT INTO gamma_markets
            (scan_id, market_id, protocol_version, condition_id, raw_json, raw_json_zlib, raw_sha256)
            VALUES (?, ?, 'v2', ?, ?, NULL, ?)""",
            (other_scan_id, "other-market", "other-condition", json.dumps(other), "e" * 64),
        )
        for outcome, kind, value in _tokens_from_payload(other, "v2"):
            self.db.execute(
                "INSERT INTO gamma_tokens VALUES (?, ?, ?, ?, ?, ?)",
                (other_scan_id, "other-market", outcome, kind, value, None),
            )
        self.db.commit()

        result = reconcile_gamma_catalogue(self.path)
        self.assertEqual(result.outcome_tokens, 2)
        self.assertTrue(any("protocol_v2_position_id/shared-position" in item for item in result.token_identity_conflicts))
        self.assertFalse(result.complete)


if __name__ == "__main__":
    unittest.main()
