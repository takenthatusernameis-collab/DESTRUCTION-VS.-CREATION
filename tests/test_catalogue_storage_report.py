import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from io import StringIO

from paper_factory.catalogue_storage_report import (
    CatalogueStorageReportError,
    inspect_catalogue_storage,
    main,
)


class CatalogueStorageReportTests(unittest.TestCase):
    def make_database(self, root: Path) -> Path:
        path = root / "catalogue.sqlite"
        with sqlite3.connect(path) as db:
            db.executescript("""
                CREATE TABLE gamma_scans (scan_id TEXT PRIMARY KEY);
                CREATE TABLE gamma_pages (
                    scan_id TEXT, raw_json TEXT, receipt_json TEXT
                );
                CREATE TABLE gamma_events (
                    scan_id TEXT, event_id TEXT, raw_json TEXT
                );
                CREATE TABLE gamma_markets (
                    scan_id TEXT, market_id TEXT, raw_json TEXT
                );
                CREATE TABLE gamma_rejected_records (
                    scan_id TEXT, raw_json TEXT
                );
                PRAGMA user_version = 7;
            """)
            db.execute("INSERT INTO gamma_scans VALUES ('events:v1:closed=0:limit=100')")
            raw = '{"id":"record-1","payload":"same canonical payload"}'
            db.execute(
                "INSERT INTO gamma_pages VALUES (?, ?, ?)",
                ("scan", '{"events":[' + raw + ']}', '{"item_count":1}'),
            )
            db.execute(
                "INSERT INTO gamma_events VALUES (?, ?, ?)",
                ("scan", "record-1", raw),
            )
            db.execute(
                "INSERT INTO gamma_markets VALUES (?, ?, ?)",
                ("scan", "market-1", '{"id":"market-1"}'),
            )
            db.execute(
                "INSERT INTO gamma_rejected_records VALUES (?, ?)",
                ("scan", '{"id":"rejected"}'),
            )
        return path

    def test_reports_payload_attribution_and_sqlite_allocation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.make_database(Path(tmp))
            report = inspect_catalogue_storage(path)
            raw_page = '{"events":[{"id":"record-1","payload":"same canonical payload"}]}'
            event = '{"id":"record-1","payload":"same canonical payload"}'
            market = '{"id":"market-1"}'
            self.assertEqual(
                report["payload_attribution"]["raw_page_payload_bytes"],
                len(raw_page.encode("utf-8")),
            )
            self.assertEqual(
                report["payload_attribution"]["accepted_identity_payload_bytes"],
                len(event.encode("utf-8")) + len(market.encode("utf-8")),
            )
            self.assertEqual(report["tables"]["gamma_events"]["rows"], 1)
            self.assertEqual(report["database"]["user_version"], 7)
            self.assertGreater(report["database"]["allocated_page_bytes"], 0)
            if report["physical_bytes_by_table"] is not None:
                self.assertIsInstance(report["physical_bytes_by_table"], dict)
            self.assertTrue(report["scope"]["read_only"])
            self.assertFalse(report["scope"]["catalogue_acceptance_assessed"])

    def test_read_only_inspection_does_not_change_database_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.make_database(Path(tmp))
            before = hashlib.sha256(path.read_bytes()).hexdigest()
            inspect_catalogue_storage(path)
            after = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(after, before)

    def test_reports_live_wal_and_shm_sidecar_sizes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.make_database(Path(tmp))
            writer = sqlite3.connect(path)
            try:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute(
                    "INSERT INTO gamma_events VALUES (?, ?, ?)",
                    ("scan", "wal-record", '{"id":"wal-record"}'),
                )
                writer.commit()
                report = inspect_catalogue_storage(path)
                self.assertGreater(report["database"]["wal_bytes"], 0)
                self.assertGreater(report["database"]["shm_bytes"], 0)
            finally:
                writer.close()

    def test_missing_catalogue_schema_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "unrelated.sqlite"
            with sqlite3.connect(path) as db:
                db.execute("CREATE TABLE unrelated (value TEXT)")
            with self.assertRaisesRegex(
                CatalogueStorageReportError, "missing required catalogue tables"
            ):
                inspect_catalogue_storage(path)

    def test_cli_emits_json_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = self.make_database(Path(tmp))
            output = StringIO()
            with patch("sys.stdout", output):
                self.assertEqual(main(["--database", str(path)]), 0)
            self.assertTrue(json.loads(output.getvalue())["scope"]["read_only"])


if __name__ == "__main__":
    unittest.main()
