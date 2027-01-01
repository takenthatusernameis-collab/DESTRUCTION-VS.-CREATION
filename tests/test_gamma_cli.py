import json
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from paper_factory.gamma_cli import (
    GAMMA_LEGACY_PAYLOAD_COMPACTION_SECONDS,
    GAMMA_MAX_RESPONSE_BYTES,
    build_gamma_adapter,
    run_and_write_report,
    write_report_atomic,
)
from paper_factory.gamma_store import GammaStoreError


class FakeCatalogue:
    def to_dict(self):
        return {
            "complete": True,
            "partitions": [{"complete": True} for _ in range(8)],
            "raw_page_hash_count": 8,
        }


class FakeStore:
    def __init__(self, path):
        self.database_path = Path(path)

    def compact_legacy_payloads(self, *, max_seconds):
        self.max_seconds = max_seconds
        return {"complete": True, "tables_completed": 3, "rows_scanned": 0,
                "rows_compressed": 0, "bytes_scanned": 0, "bytes_saved": 0,
                "elapsed_seconds": 0.0}


class GammaCliTests(unittest.TestCase):
    def test_atomic_report_replaces_existing_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "nested" / "report.json"
            path.parent.mkdir()
            path.write_text('{"old": true}\n', encoding="utf-8")
            write_report_atomic(path, {"complete": True, "count": 8})
            self.assertEqual(
                json.loads(path.read_text(encoding="utf-8")),
                {"complete": True, "count": 8},
            )
            self.assertEqual(
                [item.name for item in path.parent.iterdir()], ["report.json"]
            )

    def test_gamma_adapter_uses_explicit_bounded_large_page_limit(self):
        import paper_factory.gamma_cli as cli

        captured = {}

        class RecordingPublicClient:
            host = "gamma-api.polymarket.com"
            routes = cli.GAMMA_ROUTES

            def __init__(self, **kwargs):
                captured.update(kwargs)

        original_client = cli.PublicJsonClient
        try:
            cli.PublicJsonClient = RecordingPublicClient
            adapter = build_gamma_adapter(page_size=100, timeout_seconds=20)
        finally:
            cli.PublicJsonClient = original_client

        self.assertEqual(adapter.page_size, 100)
        self.assertEqual(captured["base_url"], "https://gamma-api.polymarket.com")
        self.assertEqual(captured["timeout_seconds"], 20)
        self.assertEqual(captured["max_response_bytes"], GAMMA_MAX_RESPONSE_BYTES)
        self.assertEqual(GAMMA_MAX_RESPONSE_BYTES, 50_000_000)

    def test_run_writes_report_only_after_catalogue_returns(self):
        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "catalogue.sqlite"
            report = Path(tmp) / "report.json"
            calls = []

            def factory():
                calls.append(True)
                return object()

            # Exercise the report boundary without network access or a real DB.
            import paper_factory.gamma_cli as cli
            original_store = cli.GammaDiscoveryStore
            original_runner = cli.run_gamma_catalogue
            try:
                cli.GammaDiscoveryStore = lambda path: FakeStore(path)
                cli.run_gamma_catalogue = lambda adapter_factory, store: FakeCatalogue()
                payload = run_and_write_report(factory, database, report)
            finally:
                cli.GammaDiscoveryStore = original_store
                cli.run_gamma_catalogue = original_runner

            self.assertTrue(payload["report"]["complete"])
            self.assertEqual(GAMMA_LEGACY_PAYLOAD_COMPACTION_SECONDS, 45 * 60)
            self.assertTrue(report.exists())
            self.assertEqual(json.loads(report.read_text())["access"], "public-read-only")

    def test_run_withholds_network_scan_when_legacy_compaction_budget_is_incomplete(self):
        import paper_factory.gamma_cli as cli

        class IncompleteStore(FakeStore):
            def compact_legacy_payloads(self, *, max_seconds):
                self.max_seconds = max_seconds
                return {
                    "complete": False, "tables_completed": 1, "rows_scanned": 100,
                    "rows_compressed": 90, "bytes_scanned": 4096,
                    "bytes_saved": 2048, "elapsed_seconds": float(max_seconds),
                }

        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "catalogue.sqlite"
            report = Path(tmp) / "report.json"
            original_store = cli.GammaDiscoveryStore
            original_runner = cli.run_gamma_catalogue
            try:
                cli.GammaDiscoveryStore = lambda path: IncompleteStore(path)
                cli.run_gamma_catalogue = lambda *args: self.fail(
                    "network scan must not start before legacy payload compaction completes"
                )
                with self.assertRaisesRegex(
                    GammaStoreError, "compaction did not complete"
                ):
                    run_and_write_report(lambda: object(), database, report)
            finally:
                cli.GammaDiscoveryStore = original_store
                cli.run_gamma_catalogue = original_runner
            self.assertFalse(report.exists())

    def test_summary_only_mode_writes_eight_partition_checkpoint_report(self):
        from paper_factory.gamma_cli import main

        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "runtime" / "gamma.sqlite"
            progress = Path(tmp) / "runtime" / "progress.json"
            from paper_factory.gamma_store import GammaDiscoveryStore
            GammaDiscoveryStore(database)  # Existing initialized source DB.
            result = main([
                "--database", str(database),
                "--progress-report", str(progress),
                "--summary-only",
            ])
            self.assertEqual(result, 0)
            summary = json.loads(progress.read_text(encoding="utf-8"))
            self.assertEqual(summary["partition_count"], 8)
            self.assertEqual(summary["present_partition_count"], 0)
            self.assertEqual(summary["started_partition_count"], 0)
            self.assertEqual(summary["invalid_checkpoint_count"], 0)
            self.assertEqual(summary["checkpoint_complete_partition_count"], 0)
            self.assertFalse(summary["checkpoint_claimed_ingestion_complete"])
            self.assertFalse(summary["ingestion_complete_verified"])
            self.assertFalse(summary["conflict_free_complete"])
            self.assertFalse(summary["catalogue_acceptance_verified"])
            self.assertTrue(all(item["status"] == "not_started"
                                for item in summary["partitions"]))

    def test_summary_existing_database_uses_read_only_connection(self):
        from paper_factory.gamma_cli import write_progress_summary
        from paper_factory.gamma_store import GammaDiscoveryStore

        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "catalogue.sqlite"
            progress = Path(tmp) / "progress.json"
            GammaDiscoveryStore(database)  # initialize the real schema
            before = database.stat().st_mtime_ns
            summary = write_progress_summary(database, progress)
            after = database.stat().st_mtime_ns

            self.assertTrue(summary["database_available"])
            self.assertEqual(before, after)
            self.assertTrue(database.is_file())
            self.assertTrue(progress.is_file())

    def test_summary_only_missing_database_fails_without_creating_source_or_report(self):
        from paper_factory.gamma_cli import main

        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "missing" / "gamma.sqlite"
            progress = Path(tmp) / "progress.json"
            result = main([
                "--database", str(database), "--progress-report", str(progress),
                "--summary-only",
            ])
            self.assertEqual(result, 1)
            self.assertFalse(database.exists())
            self.assertFalse(database.parent.exists())
            self.assertFalse(progress.exists())

    def test_summary_only_corrupt_database_fails_without_modifying_it(self):
        from paper_factory.gamma_cli import main

        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "gamma.sqlite"
            corrupt_bytes = b"not a sqlite database\\x00\\xff"
            database.write_bytes(corrupt_bytes)
            progress = Path(tmp) / "progress.json"
            result = main([
                "--database", str(database), "--progress-report", str(progress),
                "--summary-only",
            ])
            self.assertEqual(result, 1)
            self.assertEqual(database.read_bytes(), corrupt_bytes)
            self.assertFalse(progress.exists())


    def test_summary_existing_database_is_opened_with_sqlite_read_only_mode(self):
        from paper_factory.gamma_cli import write_progress_summary
        from paper_factory.gamma_store import GammaDiscoveryStore
        import sqlite3

        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "catalogue.sqlite"
            progress = Path(tmp) / "progress.json"
            GammaDiscoveryStore(database)
            before = database.stat().st_mtime_ns

            summary = write_progress_summary(database, progress)
            after = database.stat().st_mtime_ns
            self.assertEqual(before, after)
            self.assertEqual(summary["partition_count"], 8)
            self.assertFalse(summary["catalogue_acceptance_verified"])

            read_only_store = GammaDiscoveryStore(database, read_only=True)
            with closing(read_only_store._connect()) as connection:
                with self.assertRaises(sqlite3.OperationalError):
                    connection.execute("CREATE TABLE forbidden_write (id INTEGER)")

if __name__ == "__main__":
    unittest.main()
