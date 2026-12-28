import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from paper_factory.gamma_export import (
    GammaSnapshotError,
    export_gamma_snapshot,
)


class GammaSnapshotExportTests(unittest.TestCase):
    def test_backup_api_snapshot_contains_committed_wal_data_and_manifest_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            snapshot = root / "export" / "catalogue.sqlite"
            manifest = root / "export" / "manifest.json"
            writer = sqlite3.connect(source)
            try:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("CREATE TABLE sample (id INTEGER PRIMARY KEY, value TEXT)")
                writer.commit()
                writer.execute("INSERT INTO sample(value) VALUES ('committed-in-wal')")
                writer.commit()
                self.assertTrue(Path(str(source) + "-wal").exists())
                result = export_gamma_snapshot(source, snapshot, manifest)
            finally:
                writer.close()

            with sqlite3.connect(snapshot) as copied:
                rows = copied.execute("SELECT value FROM sample").fetchall()
                self.assertEqual(copied.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(copied.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(rows, [("committed-in-wal",)])
            saved = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(saved, result)
            self.assertEqual(saved["snapshot_sha256"], result["snapshot_sha256"])
            self.assertEqual(saved["integrity_check"], ["ok"])
            self.assertEqual(saved["foreign_key_violation_count"], 0)
            self.assertEqual(saved["catalogue_acceptance"], "NOT_ESTABLISHED_BY_SNAPSHOT_EXPORT")
            self.assertFalse(Path(str(snapshot) + "-wal").exists())
            self.assertFalse(Path(str(snapshot) + "-shm").exists())

    def test_missing_source_fails_without_creating_snapshot_or_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "missing.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            with self.assertRaises(FileNotFoundError):
                export_gamma_snapshot(source, snapshot, manifest)
            self.assertFalse(snapshot.exists())
            self.assertFalse(manifest.exists())

    def test_path_aliases_are_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            source = Path(tmp) / "source.sqlite"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE sample (id INTEGER)")
            with self.assertRaises(GammaSnapshotError):
                export_gamma_snapshot(source, source, Path(tmp) / "manifest.json")

    def test_snapshot_is_independent_of_later_source_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE sample (value TEXT)")
                db.execute("INSERT INTO sample VALUES ('before')")
            snapshot = root / "snapshot.sqlite"
            export_gamma_snapshot(source, snapshot, root / "manifest.json")
            with sqlite3.connect(source) as db:
                db.execute("INSERT INTO sample VALUES ('after')")
            with sqlite3.connect(snapshot) as db:
                self.assertEqual(db.execute("SELECT value FROM sample").fetchall(), [("before",)])


if __name__ == "__main__":
    unittest.main()
