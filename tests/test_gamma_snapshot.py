import hashlib
import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from paper_factory.gamma_snapshot import (
    GammaSnapshotError,
    create_verified_snapshot,
)


class GammaSnapshotTests(unittest.TestCase):
    def test_backup_includes_committed_wal_and_manifest_hashes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            db = sqlite3.connect(source)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE sample (value TEXT NOT NULL)")
            db.execute("INSERT INTO sample VALUES ('committed-in-wal')")
            db.commit()
            self.assertTrue(Path(str(source) + "-wal").exists())

            result = create_verified_snapshot(source, snapshot, manifest)
            with sqlite3.connect(snapshot) as copied:
                journal_mode = copied.execute("PRAGMA journal_mode").fetchone()[0]
                rows = copied.execute("SELECT value FROM sample").fetchall()
            db.close()

            self.assertEqual(journal_mode.lower(), "delete")

            self.assertEqual(rows, [("committed-in-wal",)])
            self.assertEqual(result["verification"]["sqlite_integrity_check"], ["ok"])
            self.assertEqual(result["verification"]["foreign_key_violations"], [])
            self.assertTrue(result["snapshot"]["standalone"])
            self.assertFalse(Path(str(snapshot) + "-wal").exists())
            self.assertFalse(Path(str(snapshot) + "-shm").exists())
            self.assertEqual(
                result["snapshot"]["sha256"],
                hashlib.sha256(snapshot.read_bytes()).hexdigest(),
            )
            saved = json.loads(manifest.read_text(encoding="utf-8"))
            self.assertEqual(saved["snapshot"]["sha256"], result["snapshot"]["sha256"])
            self.assertEqual(saved["catalogue_acceptance"], "not_assessed")

    def test_missing_source_fails_without_publishing_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            with self.assertRaisesRegex(GammaSnapshotError, "missing or empty"):
                create_verified_snapshot(root / "missing.sqlite", snapshot, manifest)
            self.assertFalse(snapshot.exists())
            self.assertFalse(manifest.exists())

    def test_corrupt_source_fails_without_publishing_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            source.write_bytes(b"not a sqlite database")
            with self.assertRaises(GammaSnapshotError):
                create_verified_snapshot(source, root / "snapshot.sqlite", root / "manifest.json")
            self.assertFalse((root / "snapshot.sqlite").exists())

    def test_source_data_version_change_aborts_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE sample (value INTEGER)")
                db.execute("INSERT INTO sample VALUES (1)")
            with mock.patch(
                "paper_factory.gamma_snapshot._data_version", side_effect=[1, 2]
            ):
                with self.assertRaisesRegex(GammaSnapshotError, "source changed"):
                    create_verified_snapshot(
                        source, root / "snapshot.sqlite", root / "manifest.json"
                    )
            self.assertFalse((root / "snapshot.sqlite").exists())
            self.assertFalse((root / "manifest.json").exists())

    def test_distinct_paths_are_required(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE sample (value INTEGER)")
            with self.assertRaisesRegex(GammaSnapshotError, "paths must be distinct"):
                create_verified_snapshot(source, source, root / "manifest.json")

    def test_manifest_failure_does_not_leave_stale_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE sample (value INTEGER)")
                db.execute("INSERT INTO sample VALUES (1)")
            manifest.write_text('{"stale": true}', encoding="utf-8")
            with mock.patch(
                "paper_factory.gamma_snapshot._atomic_json",
                side_effect=OSError("simulated manifest write failure"),
            ):
                with self.assertRaises(GammaSnapshotError):
                    create_verified_snapshot(source, snapshot, manifest)
            self.assertFalse(snapshot.exists())
            self.assertFalse(manifest.exists())

    def test_source_change_during_component_hashing_aborts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE sample (value INTEGER)")
                db.execute("INSERT INTO sample VALUES (1)")
            with mock.patch(
                "paper_factory.gamma_snapshot._data_version", side_effect=[1, 1, 2]
            ):
                with self.assertRaisesRegex(GammaSnapshotError, "component hashes"):
                    create_verified_snapshot(
                        source, root / "snapshot.sqlite", root / "manifest.json"
                    )
            self.assertFalse((root / "snapshot.sqlite").exists())
            self.assertFalse((root / "manifest.json").exists())

    def test_disappearing_wal_sidecar_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            db = sqlite3.connect(source)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("CREATE TABLE sample (value INTEGER)")
            db.execute("INSERT INTO sample VALUES (1)")
            db.commit()
            self.assertTrue(Path(str(source) + "-wal").exists())

            def missing_wal(path):
                if path.name.endswith("-wal"):
                    raise FileNotFoundError("simulated WAL sidecar disappearance")
                return "0" * 64

            with mock.patch(
                "paper_factory.gamma_snapshot._sha256", side_effect=missing_wal
            ):
                with self.assertRaises(GammaSnapshotError):
                    create_verified_snapshot(
                        source, root / "snapshot.sqlite", root / "manifest.json"
                    )
            db.close()
            self.assertFalse((root / "snapshot.sqlite").exists())
            self.assertFalse((root / "manifest.json").exists())


    def test_same_size_source_component_mtime_drift_between_sample_and_hash_aborts(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            writer = sqlite3.connect(source)
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE sample (value INTEGER)")
            writer.execute("INSERT INTO sample VALUES (1)")
            writer.commit()
            wal = Path(str(source) + "-wal")
            self.assertTrue(wal.exists())

            original_components = __import__(
                "paper_factory.gamma_snapshot", fromlist=["_source_components"]
            )._source_components
            calls = {"count": 0}

            def drift_after_metadata_sample(database):
                calls["count"] += 1
                components = original_components(database)
                if calls["count"] == 2 and wal.exists():
                    stat = wal.stat()
                    # Preserve byte size but change mtime in the gap between the
                    # post-backup metadata sample and the component hash pass.
                    os.utime(wal, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
                return components

            with mock.patch(
                "paper_factory.gamma_snapshot._source_components",
                side_effect=drift_after_metadata_sample,
            ):
                with self.assertRaisesRegex(
                    GammaSnapshotError, "changed after backup before hashing"
                ):
                    create_verified_snapshot(
                        source, root / "snapshot.sqlite", root / "manifest.json"
                    )
            writer.close()
            self.assertFalse((root / "snapshot.sqlite").exists())
            self.assertFalse((root / "manifest.json").exists())


    def test_sampled_present_wal_disappearing_before_manifest_fails_closed(self):
        import paper_factory.gamma_snapshot as exporter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            writer = sqlite3.connect(source)
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE sample (value INTEGER)")
            writer.execute("INSERT INTO sample VALUES (1)")
            writer.commit()
            wal = Path(str(source) + "-wal")
            self.assertTrue(wal.exists())
            initial = exporter._component_metadata(source)
            final = dict(initial)
            final[wal.name] = None
            with mock.patch.object(
                exporter, "_component_metadata", side_effect=[initial, final]
            ):
                with self.assertRaisesRegex(
                    GammaSnapshotError, "component set changed after hashing"
                ):
                    create_verified_snapshot(
                        source, root / "snapshot.sqlite", root / "manifest.json"
                    )
            writer.close()
            self.assertFalse((root / "snapshot.sqlite").exists())
            self.assertFalse((root / "manifest.json").exists())

    def test_sampled_absent_wal_appearing_before_manifest_fails_closed(self):
        import paper_factory.gamma_snapshot as exporter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE sample (value INTEGER)")
                db.execute("INSERT INTO sample VALUES (1)")
            initial = exporter._component_metadata(source)
            final = dict(initial)
            final[Path(str(source) + "-wal").name] = (0, 1)
            with mock.patch.object(
                exporter, "_component_metadata", side_effect=[initial, final]
            ):
                with self.assertRaisesRegex(
                    GammaSnapshotError, "component set changed after hashing"
                ):
                    create_verified_snapshot(
                        source, root / "snapshot.sqlite", root / "manifest.json"
                    )
            self.assertFalse((root / "snapshot.sqlite").exists())
            self.assertFalse((root / "manifest.json").exists())

    def test_same_size_mtime_drift_after_hash_before_manifest_fails_closed(self):
        import paper_factory.gamma_snapshot as exporter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with sqlite3.connect(source) as db:
                db.execute("CREATE TABLE sample (value INTEGER)")
                db.execute("INSERT INTO sample VALUES (1)")
            initial = exporter._component_metadata(source)
            final = dict(initial)
            name = source.name
            size, mtime_ns = final[name]
            final[name] = (size, mtime_ns + 1)
            with mock.patch.object(
                exporter, "_component_metadata", side_effect=[initial, final]
            ):
                with self.assertRaisesRegex(
                    GammaSnapshotError, "component set changed after hashing"
                ):
                    create_verified_snapshot(
                        source, root / "snapshot.sqlite", root / "manifest.json"
                    )
            self.assertFalse((root / "snapshot.sqlite").exists())
            self.assertFalse((root / "manifest.json").exists())


if __name__ == "__main__":
    unittest.main()
