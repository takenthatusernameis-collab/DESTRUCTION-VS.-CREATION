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
            self.assertEqual(saved["source_components"], result["source_components"])
            component_bytes = [item["bytes"] for item in saved["source_components"]]
            sidecar_sizes = saved["source_sidecar_sizes_after"]
            self.assertEqual(
                component_bytes,
                [sidecar_sizes["database"] or 0, sidecar_sizes["-wal"] or 0, sidecar_sizes["-shm"] or 0],
            )
            self.assertEqual(len(saved["source_components"]), 3)
            self.assertRegex(saved["source_components"][0]["sha256"], r"^[0-9a-f]{64}$")
            self.assertRegex(saved["snapshot_sha256"], r"^[0-9a-f]{64}$")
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


    def test_same_size_source_mutation_during_backup_aborts(self):
        from unittest.mock import patch
        import paper_factory.gamma_export as exporter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE sample (value TEXT)")
                db.execute("INSERT INTO sample VALUES ('stable')")
            original = exporter._sidecar_metadata
            first = original(source)
            changed = dict(first)
            size, mtime = changed["database"]
            changed["database"] = (size, mtime + 1)
            with patch.object(
                exporter, "_sidecar_metadata", side_effect=[first, changed]
            ):
                with self.assertRaisesRegex(GammaSnapshotError, "changed during backup"):
                    export_gamma_snapshot(
                        source, root / "snapshot.sqlite", root / "manifest.json"
                    )
            self.assertFalse((root / "snapshot.sqlite").exists())
            self.assertFalse((root / "manifest.json").exists())

    def test_source_sidecar_change_aborts_and_removes_partial_snapshot(self):
        from unittest.mock import patch
        import paper_factory.gamma_export as exporter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE sample (value TEXT)")
                db.execute("INSERT INTO sample VALUES ('stable')")
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            original = exporter._sidecar_sizes
            calls = {"count": 0}

            def changing_sizes(path):
                sizes = original(path)
                # The exporter also inspects the destination snapshot's sidecars.
                # Simulate a source mutation only for the source database; do not
                # accidentally inject a WAL into the independent destination.
                if Path(path).resolve() == source.resolve():
                    calls["count"] += 1
                    if calls["count"] >= 2:
                        sizes = dict(sizes)
                        sizes["-wal"] = 123
                return sizes

            with patch.object(exporter, "_sidecar_sizes", side_effect=changing_sizes):
                with self.assertRaisesRegex(GammaSnapshotError, "changed during backup"):
                    export_gamma_snapshot(source, snapshot, manifest)
            self.assertFalse(snapshot.exists())
            self.assertFalse(manifest.exists())

    def test_corrupt_source_fails_without_publishing_partial_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "corrupt.sqlite"
            source.write_bytes(b"not a sqlite database")
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            with self.assertRaises(sqlite3.DatabaseError):
                export_gamma_snapshot(source, snapshot, manifest)
            self.assertFalse(snapshot.exists())
            self.assertFalse(manifest.exists())

    def test_workflow_artifact_uses_snapshot_not_live_database_sidecars(self):
        workflow = (Path(__file__).parents[1] / ".github" / "workflows" / "gamma-ingestion.yml").read_text()
        artifact_section = workflow.split("name: Preserve stable SQLite snapshot and reports", 1)[1]
        artifact_section = artifact_section.split("retention-days:", 1)[0]
        self.assertIn("runtime/polymarket-gamma-snapshot.sqlite", artifact_section)
        self.assertIn("runtime/polymarket-gamma-snapshot-manifest.json", artifact_section)
        self.assertNotIn("polymarket-gamma.sqlite*", artifact_section)
        self.assertIn("path: runtime/polymarket-gamma.sqlite*", workflow)
        self.assertIn("--snapshot-only", workflow)


if __name__ == "__main__":
    unittest.main()
