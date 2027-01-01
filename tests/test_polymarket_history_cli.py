import json
import sqlite3
from contextlib import closing
import tempfile
import unittest
from argparse import Namespace
from pathlib import Path

from paper_factory.gamma_store import GammaDiscoveryStore
from paper_factory.polymarket_history_cli import (
    build_query, verify_catalogue_token, write_report_atomic,
)
from paper_factory.polymarket_history import PriceHistoryError


class HistoryCliTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.catalogue = self.root / "gamma.sqlite"
        GammaDiscoveryStore(self.catalogue)
        with closing(sqlite3.connect(self.catalogue)) as db, db:
            for collection in ("events", "markets"):
                for version in ("v1", "v2"):
                    for closed in (0, 1):
                        scan_id = f"{collection}:{version}:closed={closed}:limit=100"
                        checkpoint = json.dumps({
                            "schema_version": 3, "collection": collection,
                            "protocol_version": version, "closed": bool(closed),
                            "page_size": 100, "after_cursor": None,
                            "pages_completed": 1, "records_seen": 1,
                            "duplicate_records": 0, "seen_fingerprints": [["x", "0"*64]],
                            "page_hashes": ["0"*64], "cursor_history": [],
                            "complete": True, "rejected_records": 0,
                            "effective_page_size": 100,
                        }, separators=(",", ":"))
                        db.execute(
                            "INSERT INTO gamma_scans (scan_id, collection, protocol_version, closed, page_size, checkpoint_json, updated_at) VALUES(?,?,?,?,?,?,?)",
                            (scan_id, collection, version, closed, 100, checkpoint, "now"),
                        )
            market = {
                "id": "market-1", "version": "v1", "conditionId": "condition-1",
                "events": [{"id": "event-1"}],
                "outcomes": ["Yes", "No"], "clobTokenIds": ["token-1", "token-2"],
            }
            event = {"id": "event-1", "slug": "event", "title": "Event",
                     "markets": [{"id": "market-1"}]}
            db.execute("""INSERT INTO gamma_events
                (scan_id,event_id,raw_json,raw_json_zlib,raw_sha256)
                VALUES(?,?,?,NULL,?)""",
                       ("events:v1:closed=0:limit=100", "event-1",
                        json.dumps(event, sort_keys=True, separators=(",", ":")), "1"*64))
            raw = json.dumps(market, sort_keys=True, separators=(",", ":"))
            db.execute("""INSERT INTO gamma_markets
                (scan_id,market_id,protocol_version,condition_id,raw_json,raw_json_zlib,raw_sha256)
                VALUES(?,?,?,?,?,NULL,?)""",
                       ("markets:v1:closed=0:limit=100", "market-1", "v1",
                        "condition-1", raw, "2"*64))
            db.executemany("""INSERT INTO gamma_tokens
                (scan_id,market_id,outcome,identifier_kind,identifier_value,token_id)
                VALUES(?,?,?,?,?,?)""", [
                ("markets:v1:closed=0:limit=100", "market-1", "Yes", "ctf_token_id", "token-1", "token-1"),
                ("markets:v1:closed=0:limit=100", "market-1", "No", "ctf_token_id", "token-2", "token-2"),
            ])
            db.commit()

    def test_requires_complete_catalogue_and_unique_token_mapping(self):
        identity = verify_catalogue_token(self.catalogue, "token-1")
        self.assertEqual(identity, {
            "token_id": "token-1", "market_id": "market-1",
            "outcome": "Yes", "condition_id": "condition-1",
            "protocol_version": "v1", "identifier_kind": "ctf_token_id",
        })
        with self.assertRaisesRegex(ValueError, "exactly one"):
            verify_catalogue_token(self.catalogue, "unknown-token")

    def test_v2_position_id_is_not_accepted_as_history_token_id(self):
        with closing(sqlite3.connect(self.catalogue)) as db, db:
            db.execute("""INSERT INTO gamma_markets
                (scan_id,market_id,protocol_version,condition_id,raw_json,raw_json_zlib,raw_sha256)
                VALUES(?,?,?,?,?,NULL,?)""", (
                "markets:v2:closed=0:limit=100", "v2-market", "v2", "v2-condition",
                json.dumps({"id":"v2-market","version":"v2","conditionId":"v2-condition",
                           "outcomes":["Yes"],"positionIds":["position-77"]}), "3"*64))
            db.execute("""INSERT INTO gamma_tokens
                (scan_id,market_id,outcome,identifier_kind,identifier_value,token_id)
                VALUES(?,?,?,?,?,NULL)""", (
                "markets:v2:closed=0:limit=100", "v2-market", "Yes",
                "protocol_v2_position_id", "position-77"))
        with self.assertRaisesRegex(ValueError, "exactly one"):
            verify_catalogue_token(self.catalogue, "position-77")

    def test_incomplete_catalogue_fails_closed(self):
        with closing(sqlite3.connect(self.catalogue)) as db, db:
            db.execute("UPDATE gamma_scans SET checkpoint_json='{}' WHERE scan_id=?",
                       ("markets:v2:closed=1:limit=100",))
        with self.assertRaisesRegex(ValueError, "not accepted"):
            verify_catalogue_token(self.catalogue, "token-1")

    def test_query_requires_one_supported_mode_and_valid_bounds(self):
        args = Namespace(token_id="token-1", interval="1d", start=None, end=None,
                         as_of=None, bucket_seconds=3600, limit=100)
        self.assertEqual(build_query(args).interval, "1d")
        args.interval = None
        args.start, args.end = 100, 200
        args.as_of = None
        self.assertEqual(build_query(args).start, 100)
        args.start, args.end = 100, 100 + 16 * 86400
        with self.assertRaises(PriceHistoryError):
            build_query(args)

    def test_report_is_valid_json_and_atomically_replaced(self):
        path = self.root / "coverage.json"
        write_report_atomic(path, {"complete": True, "points": 2})
        self.assertEqual(json.loads(path.read_text()), {"complete": True, "points": 2})


if __name__ == "__main__":
    unittest.main()
