import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from paper_factory import gamma_snapshot as snapshot_module
from paper_factory.gamma_snapshot import (
    GammaSnapshotError,
    create_verified_snapshot,
    restore_verified_snapshot,
)


class GammaSnapshotTests(unittest.TestCase):
    def test_preflight_includes_wal_bytes_before_selecting_hard_link_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            db = sqlite3.connect(source)
            db.execute("PRAGMA journal_mode=WAL")
            db.execute("PRAGMA wal_autocheckpoint=0")
            db.execute("CREATE TABLE sample (payload BLOB NOT NULL)")
            db.executemany(
                "INSERT INTO sample VALUES (?)",
                [(b"x" * 4096,) for _ in range(128)],
            )
            db.commit()

            wal = Path(str(source) + "-wal")
            self.assertTrue(wal.is_file())
            wal_bytes = wal.stat().st_size
            source_bytes = source.stat().st_size
            self.assertGreater(wal_bytes, 64 * 1024)

            # Without the WAL bytes, free space appears sufficient for the
            # 256 MiB reserve. Including the WAL correctly selects hard-link
            # finalization before a second database-sized backup is allocated.
            free_bytes = source_bytes + 256 * 1024 * 1024 + 64 * 1024
            try:
                with (
                    mock.patch(
                        "paper_factory.gamma_snapshot.shutil.disk_usage",
                        return_value=mock.Mock(free=free_bytes),
                    ),
                    mock.patch(
                        "paper_factory.gamma_snapshot._backup_database",
                        side_effect=AssertionError("backup copy must not be attempted"),
                    ) as backup,
                    mock.patch(
                        "paper_factory.gamma_snapshot._create_in_place_snapshot_after_disk_full",
                        return_value={"selected": "in_place"},
                    ) as in_place,
                ):
                    result = create_verified_snapshot(source, snapshot, manifest)

                backup.assert_not_called()
                in_place.assert_called_once_with(
                    source.resolve(), snapshot.resolve(), manifest.resolve(), None
                )
                self.assertEqual(result, {"selected": "in_place"})
            finally:
                db.close()

    def test_preflight_low_space_uses_in_place_snapshot_without_backup_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value TEXT NOT NULL)")
                db.executemany(
                    "INSERT INTO sample VALUES (?)",
                    [(f"row-{index}",) for index in range(50)],
                )

            with (
                mock.patch(
                    "paper_factory.gamma_snapshot.shutil.disk_usage",
                    return_value=mock.Mock(free=0),
                ),
                mock.patch(
                    "paper_factory.gamma_snapshot._backup_database",
                    side_effect=AssertionError("backup copy must not be attempted"),
                ) as backup,
                mock.patch(
                    "paper_factory.gamma_snapshot._sha256_descriptor",
                    wraps=snapshot_module._sha256_descriptor,
                ) as hash_file,
            ):
                result = create_verified_snapshot(source, snapshot, manifest)

            backup.assert_not_called()
            self.assertEqual(hash_file.call_count, 1)
            self.assertIsInstance(hash_file.call_args.args[0], int)
            self.assertTrue(result["verification"]["snapshot_created_by_hard_link"])
            self.assertEqual(os.stat(source).st_ino, os.stat(snapshot).st_ino)
            verified = snapshot_module.verify_existing_snapshot(snapshot, manifest)
            self.assertEqual(verified["sqlite"]["integrity_check"], ["ok"])
            self.assertEqual(verified["sqlite"]["foreign_key_violations"], [])
            with closing(sqlite3.connect(snapshot)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sample").fetchone()[0], 50)

    def test_low_space_snapshot_rejects_same_size_same_mtime_source_path_replacement(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            replacement = root / "replacement.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            for path, value in ((source, "before"), (replacement, "after!")):
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("CREATE TABLE sample (value TEXT NOT NULL)")
                    db.execute("INSERT INTO sample VALUES (?)", (value,))

            original_stat = source.stat()
            replacement_stat = replacement.stat()
            self.assertEqual(original_stat.st_size, replacement_stat.st_size)
            os.utime(
                replacement,
                ns=(replacement_stat.st_atime_ns, original_stat.st_mtime_ns),
            )
            self.assertEqual(source.stat().st_mtime_ns, replacement.stat().st_mtime_ns)

            original_hash = snapshot_module._sha256_descriptor
            replaced = {"done": False}

            def replace_path_after_descriptor_open(fd):
                if not replaced["done"]:
                    # The snapshot hard link and open descriptor still refer
                    # to the validated inode; only the source pathname moves.
                    os.replace(replacement, source)
                    replaced["done"] = True
                return original_hash(fd)

            with (
                mock.patch(
                    "paper_factory.gamma_snapshot.shutil.disk_usage",
                    return_value=mock.Mock(free=0),
                ),
                mock.patch(
                    "paper_factory.gamma_snapshot._sha256_descriptor",
                    side_effect=replace_path_after_descriptor_open,
                ),
            ):
                with self.assertRaisesRegex(
                    GammaSnapshotError,
                    "source path before publication no longer identifies the validated source inode",
                ):
                    create_verified_snapshot(source, snapshot, manifest)

            self.assertTrue(replaced["done"])
            self.assertFalse(snapshot.exists())
            self.assertFalse(manifest.exists())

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

            telemetry = root / "phases.jsonl"
            result = create_verified_snapshot(source, snapshot, manifest, telemetry)
            with closing(sqlite3.connect(snapshot)) as copied, copied:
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
            phase_events = [json.loads(line) for line in telemetry.read_text(encoding="utf-8").splitlines()]
            completed = [item["phase"] for item in phase_events if item["event"] == "complete"]
            self.assertEqual(completed, [
                "snapshot_preflight",
                "snapshot_backup",
                "snapshot_integrity_check",
                "source_component_hashing",
                "snapshot_hashing",
                "manifest_publication",
            ])
            self.assertTrue(all(item["elapsed_ms"] >= 0 for item in phase_events if "elapsed_ms" in item))

    def test_disk_full_backup_uses_in_place_hard_link_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value TEXT NOT NULL)")
                db.executemany(
                    "INSERT INTO sample VALUES (?)",
                    [(f"payload-{index}-" + "x" * 2048,) for index in range(20)],
                )

            telemetry = root / "phases.jsonl"
            with mock.patch(
                "paper_factory.gamma_snapshot._backup_database",
                side_effect=sqlite3.OperationalError("database or disk is full"),
            ):
                result = create_verified_snapshot(source, snapshot, manifest, telemetry)

            verified = snapshot_module.verify_existing_snapshot(snapshot, manifest)
            self.assertTrue(result["snapshot"]["standalone"])
            self.assertEqual(verified["sqlite"]["integrity_check"], ["ok"])
            self.assertEqual(verified["sqlite"]["foreign_key_violations"], [])
            self.assertEqual(os.stat(source).st_ino, os.stat(snapshot).st_ino)
            self.assertFalse(Path(str(snapshot) + "-wal").exists())
            self.assertFalse(Path(str(snapshot) + "-shm").exists())
            with closing(sqlite3.connect(snapshot)) as copied:
                self.assertEqual(
                    copied.execute("SELECT COUNT(*) FROM sample").fetchone()[0],
                    20,
                )
            events = [
                json.loads(line)
                for line in telemetry.read_text(encoding="utf-8").splitlines()
            ]
            self.assertTrue(any(
                item["phase"] == "snapshot_in_place_fallback"
                and item["event"] == "complete"
                for item in events
            ))
            self.assertEqual(
                json.loads(manifest.read_text(encoding="utf-8"))["verification"][
                    "snapshot_created_by_hard_link"
                ],
                True,
            )

    def test_disk_full_fallback_blocks_writer_until_manifest_publication(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value INTEGER NOT NULL)")
                db.execute("INSERT INTO sample VALUES (1)")

            original_replace = os.replace
            writer_was_blocked = False

            def attempt_writer_before_snapshot_publish(src, dst):
                nonlocal writer_was_blocked
                if Path(dst) == snapshot:
                    with closing(sqlite3.connect(source, timeout=0)) as writer:
                        writer.execute("INSERT INTO sample VALUES (2)")
                        try:
                            writer.commit()
                        except sqlite3.OperationalError as exc:
                            self.assertIn("locked", str(exc).lower())
                            writer.rollback()
                            writer_was_blocked = True
                        else:
                            self.fail("concurrent writer committed before snapshot publication")
                return original_replace(src, dst)

            with (
                mock.patch(
                    "paper_factory.gamma_snapshot._backup_database",
                    side_effect=sqlite3.OperationalError("database or disk is full"),
                ),
                mock.patch.object(
                    snapshot_module.os, "replace",
                    side_effect=attempt_writer_before_snapshot_publish,
                ),
            ):
                result = create_verified_snapshot(source, snapshot, manifest)

            self.assertTrue(writer_was_blocked)
            self.assertTrue(snapshot.is_file())
            self.assertTrue(manifest.is_file())
            self.assertTrue(result["verification"]["source_data_version_stable"])
            with closing(sqlite3.connect(snapshot)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sample").fetchone()[0], 1)
            verified = snapshot_module.verify_existing_snapshot(snapshot, manifest)
            self.assertEqual(verified["sqlite"]["integrity_check"], ["ok"])

    def test_disk_full_fallback_blocks_writer_after_integrity_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value INTEGER NOT NULL)")
                db.execute("INSERT INTO sample VALUES (1)")

            writer_was_blocked = False
            original_metadata = snapshot_module._component_metadata

            def attempt_writer_after_integrity_metadata(database):
                nonlocal writer_was_blocked
                metadata = original_metadata(database)
                if database == source and not writer_was_blocked:
                    # The read transaction must already pin the validated
                    # database before component metadata is sampled. A writer
                    # may begin, but it must not commit before publication.
                    with closing(sqlite3.connect(source, timeout=0)) as writer:
                        writer.execute("INSERT INTO sample VALUES (2)")
                        try:
                            writer.commit()
                        except sqlite3.OperationalError as exc:
                            self.assertIn("locked", str(exc).lower())
                            writer.rollback()
                            writer_was_blocked = True
                        else:
                            self.fail("concurrent writer committed after integrity validation")
                return metadata

            with (
                mock.patch(
                    "paper_factory.gamma_snapshot._backup_database",
                    side_effect=sqlite3.OperationalError("database or disk is full"),
                ),
                mock.patch.object(
                    snapshot_module,
                    "_component_metadata",
                    side_effect=attempt_writer_after_integrity_metadata,
                ),
            ):
                result = create_verified_snapshot(source, snapshot, manifest)

            self.assertTrue(writer_was_blocked)
            self.assertTrue(snapshot.is_file())
            self.assertTrue(manifest.is_file())
            self.assertTrue(result["verification"]["source_data_version_stable"])
            with closing(sqlite3.connect(snapshot)) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM sample").fetchone()[0], 1)
            verified = snapshot_module.verify_existing_snapshot(snapshot, manifest)
            self.assertEqual(verified["sqlite"]["integrity_check"], ["ok"])

    def test_non_disk_full_backup_error_does_not_mutate_source_or_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value INTEGER NOT NULL)")
                db.execute("INSERT INTO sample VALUES (7)")
            original_hash = hashlib.sha256(source.read_bytes()).hexdigest()

            with mock.patch(
                "paper_factory.gamma_snapshot._backup_database",
                side_effect=sqlite3.OperationalError("simulated backup I/O failure"),
            ):
                with self.assertRaisesRegex(GammaSnapshotError, "snapshot/export failed"):
                    create_verified_snapshot(source, snapshot, manifest)

            self.assertEqual(
                hashlib.sha256(source.read_bytes()).hexdigest(),
                original_hash,
            )
            self.assertFalse(snapshot.exists())
            self.assertFalse(manifest.exists())
            with closing(sqlite3.connect(source)) as db:
                self.assertEqual(
                    db.execute("SELECT value FROM sample").fetchone()[0],
                    7,
                )

    def test_disk_full_fallback_checkpoints_orphaned_wal_before_hard_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            # Simulate the scanner process being terminated after a committed
            # WAL transaction: the OS closes its handles without SQLite's
            # normal last-connection checkpoint/sidecar cleanup.
            script = (
                "import os, sqlite3, sys; "
                "db = sqlite3.connect(sys.argv[1]); "
                "db.execute('PRAGMA journal_mode=WAL'); "
                "db.execute('CREATE TABLE sample (value TEXT NOT NULL)'); "
                "db.execute(\"INSERT INTO sample VALUES ('committed-in-wal')\"); "
                "db.commit(); os._exit(0)"
            )
            subprocess.run([sys.executable, "-c", script, str(source)], check=True)
            self.assertTrue(Path(str(source) + "-wal").exists())
            self.assertTrue(Path(str(source) + "-shm").exists())

            with mock.patch(
                "paper_factory.gamma_snapshot._backup_database",
                side_effect=sqlite3.OperationalError("database or disk is full"),
            ):
                result = create_verified_snapshot(source, snapshot, manifest)

            verified = snapshot_module.verify_existing_snapshot(snapshot, manifest)
            self.assertTrue(result["verification"]["snapshot_created_by_hard_link"])
            self.assertEqual(verified["sqlite"]["integrity_check"], ["ok"])
            self.assertEqual(verified["sqlite"]["foreign_key_violations"], [])
            self.assertEqual(os.stat(source).st_ino, os.stat(snapshot).st_ino)
            self.assertFalse(Path(str(source) + "-wal").exists())
            self.assertFalse(Path(str(source) + "-shm").exists())
            with closing(sqlite3.connect(snapshot)) as copied:
                self.assertEqual(
                    copied.execute("SELECT value FROM sample").fetchall(),
                    [("committed-in-wal",)],
                )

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
            with closing(sqlite3.connect(source)) as db, db:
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
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value INTEGER)")
            with self.assertRaisesRegex(GammaSnapshotError, "paths must be distinct"):
                create_verified_snapshot(source, source, root / "manifest.json")

    def test_manifest_failure_does_not_leave_stale_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value INTEGER)")
                db.execute("INSERT INTO sample VALUES (1)")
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
            with closing(sqlite3.connect(source)) as db, db:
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
            with closing(sqlite3.connect(source)) as db, db:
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
            with closing(sqlite3.connect(source)) as db, db:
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



    def test_snapshot_is_independent_of_later_source_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value TEXT)")
                db.execute("INSERT INTO sample VALUES ('before')")
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            create_verified_snapshot(source, snapshot, manifest)
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("INSERT INTO sample VALUES ('after')")
            with closing(sqlite3.connect(snapshot)) as db, db:
                self.assertEqual(db.execute("SELECT value FROM sample").fetchall(), [("before",)])

    def test_manifest_records_presence_size_mtime_and_hash_for_all_components(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value INTEGER)")
                db.execute("INSERT INTO sample VALUES (1)")
            result = create_verified_snapshot(source, root / "snapshot.sqlite", root / "manifest.json")
            components = result["source"]["components"]
            self.assertEqual(len(components), 3)
            by_name = {item["name"]: item for item in components}
            self.assertEqual(set(by_name), {source.name, source.name + "-wal", source.name + "-shm"})
            self.assertTrue(by_name[source.name]["present"])
            self.assertGreater(by_name[source.name]["bytes"], 0)
            self.assertIsInstance(by_name[source.name]["mtime_ns"], int)
            self.assertRegex(by_name[source.name]["sha256"], r"^[0-9a-f]{64}$")
            for suffix in ("-wal", "-shm"):
                item = by_name[source.name + suffix]
                self.assertIsInstance(item["present"], bool)
                if not item["present"]:
                    self.assertEqual(item["bytes"], 0)
                    self.assertIsNone(item["mtime_ns"])
                    self.assertIsNone(item["sha256"])

    def test_existing_destination_is_rejected_without_overwriting_old_outputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value INTEGER)")
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            snapshot.write_bytes(b"old-snapshot")
            manifest.write_text('{"old": true}', encoding="utf-8")
            with self.assertRaisesRegex(GammaSnapshotError, "destinations must not already exist"):
                create_verified_snapshot(source, snapshot, manifest)
            self.assertEqual(snapshot.read_bytes(), b"old-snapshot")
            self.assertEqual(json.loads(manifest.read_text(encoding="utf-8")), {"old": True})

    def test_valid_cached_snapshot_restores_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            writer = sqlite3.connect(source)
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("CREATE TABLE sample (value TEXT)")
            writer.execute("INSERT INTO sample VALUES ('checkpoint')")
            writer.commit()
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            create_verified_snapshot(source, snapshot, manifest)
            writer.close()
            target = root / "runtime" / "polymarket-gamma.sqlite"
            target.parent.mkdir()
            with closing(sqlite3.connect(target)) as db, db:
                db.execute("CREATE TABLE legacy (value TEXT)")
                db.execute("INSERT INTO legacy VALUES ('old')")
            result = restore_verified_snapshot(snapshot, manifest, target)
            self.assertTrue(result["restored"])
            with closing(sqlite3.connect(target)) as db, db:
                self.assertEqual(db.execute("SELECT value FROM sample").fetchall(), [("checkpoint",)])
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
            self.assertFalse(Path(str(target) + "-wal").exists())
            self.assertFalse(Path(str(target) + "-shm").exists())
            self.assertFalse(Path(str(target) + "-journal").exists())

    def test_tampered_snapshot_is_rejected_without_touching_existing_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value TEXT)")
                db.execute("INSERT INTO sample VALUES ('valid')")
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            create_verified_snapshot(source, snapshot, manifest)
            with snapshot.open("ab") as handle:
                handle.write(b"tamper")
            target = root / "target.sqlite"
            with closing(sqlite3.connect(target)) as db, db:
                db.execute("CREATE TABLE legacy (value TEXT)")
                db.execute("INSERT INTO legacy VALUES ('preserve')")
            with self.assertRaisesRegex(GammaSnapshotError, "byte count does not match"):
                restore_verified_snapshot(snapshot, manifest, target)
            with closing(sqlite3.connect(target)) as db, db:
                self.assertEqual(db.execute("SELECT value FROM legacy").fetchall(), [("preserve",)])

    def test_missing_manifest_is_rejected_without_touching_existing_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value INTEGER)")
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            create_verified_snapshot(source, snapshot, manifest)
            manifest.unlink()
            target = root / "target.sqlite"
            with closing(sqlite3.connect(target)) as db, db:
                db.execute("CREATE TABLE legacy (value TEXT)")
                db.execute("INSERT INTO legacy VALUES ('preserve')")
            with self.assertRaisesRegex(GammaSnapshotError, "must both exist"):
                restore_verified_snapshot(snapshot, manifest, target)
            with closing(sqlite3.connect(target)) as db, db:
                self.assertEqual(db.execute("SELECT value FROM legacy").fetchall(), [("preserve",)])

    def test_restore_failure_rolls_back_original_database(self):
        from unittest import mock
        import paper_factory.gamma_snapshot as exporter
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value TEXT)")
                db.execute("INSERT INTO sample VALUES ('new')")
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            create_verified_snapshot(source, snapshot, manifest)
            target = root / "target.sqlite"
            with closing(sqlite3.connect(target)) as db, db:
                db.execute("CREATE TABLE legacy (value TEXT)")
                db.execute("INSERT INTO legacy VALUES ('old')")
            original_verify = exporter._verify_sqlite_snapshot
            calls = {"count": 0}
            def fail_after_install(path):
                calls["count"] += 1
                result = original_verify(path)
                if calls["count"] == 3:
                    raise GammaSnapshotError("simulated post-install verification failure")
                return result
            with mock.patch.object(exporter, "_verify_sqlite_snapshot", side_effect=fail_after_install):
                with self.assertRaisesRegex(GammaSnapshotError, "simulated post-install"):
                    restore_verified_snapshot(snapshot, manifest, target)
            with closing(sqlite3.connect(target)) as db, db:
                self.assertEqual(db.execute("SELECT value FROM legacy").fetchall(), [("old",)])



    def test_source_component_change_during_snapshot_hash_aborts_before_manifest(self):
        import paper_factory.gamma_snapshot as exporter
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value TEXT)")
                db.execute("INSERT INTO sample VALUES ('stable')")
            original_hash = exporter._sha256
            mutated = {"done": False}
            def hash_then_mutate(path):
                result = original_hash(path)
                if Path(path).name.startswith(".snapshot.sqlite.") and not mutated["done"]:
                    stat = source.stat()
                    os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000))
                    mutated["done"] = True
                return result
            with mock.patch.object(exporter, "_sha256", side_effect=hash_then_mutate):
                with self.assertRaisesRegex(
                    GammaSnapshotError,
                    "source component set changed after hashing the snapshot",
                ):
                    create_verified_snapshot(source, root / "snapshot.sqlite", root / "manifest.json")
            self.assertTrue(mutated["done"])
            self.assertFalse((root / "snapshot.sqlite").exists())
            self.assertFalse((root / "manifest.json").exists())


    def test_preflight_failure_is_recorded_and_telemetry_error_does_not_mask_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            telemetry = root / "phases.jsonl"
            with mock.patch(
                "paper_factory.gamma_snapshot.record_phase_event",
                side_effect=[None, OSError("telemetry disk full")],
            ):
                with self.assertRaisesRegex(GammaSnapshotError, "source database is missing or empty"):
                    create_verified_snapshot(
                        root / "missing.sqlite",
                        root / "snapshot.sqlite",
                        root / "manifest.json",
                        telemetry,
                    )
            self.assertFalse((root / "snapshot.sqlite").exists())
            self.assertFalse((root / "manifest.json").exists())


    def _assert_snapshot_succeeds_when_telemetry_fails(self, failed_phase, failed_event):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value INTEGER)")
                db.execute("INSERT INTO sample VALUES (1)")
            telemetry = root / "phases.jsonl"
            original_writer = snapshot_module.record_phase_event

            def fail_one_event(path, phase, event, **kwargs):
                if (phase, event) == (failed_phase, failed_event):
                    raise OSError("telemetry disk full")
                return original_writer(path, phase, event, **kwargs)

            with mock.patch(
                "paper_factory.gamma_snapshot.record_phase_event",
                side_effect=fail_one_event,
            ):
                result = create_verified_snapshot(
                    source, root / "snapshot.sqlite", root / "manifest.json", telemetry
                )

            self.assertTrue((root / "snapshot.sqlite").is_file())
            self.assertTrue((root / "manifest.json").is_file())
            self.assertTrue(result["snapshot"]["standalone"])
            self.assertEqual(result["verification"]["sqlite_integrity_check"], ["ok"])

    def test_preflight_start_telemetry_failure_does_not_abort_snapshot(self):
        self._assert_snapshot_succeeds_when_telemetry_fails(
            "snapshot_preflight", "start"
        )

    def test_preflight_completion_telemetry_failure_does_not_abort_snapshot(self):
        self._assert_snapshot_succeeds_when_telemetry_fails(
            "snapshot_preflight", "complete"
        )

    def test_phase_start_telemetry_failure_does_not_abort_snapshot(self):
        self._assert_snapshot_succeeds_when_telemetry_fails(
            "snapshot_backup", "start"
        )

    def test_phase_completion_telemetry_failure_does_not_abort_snapshot(self):
        self._assert_snapshot_succeeds_when_telemetry_fails(
            "snapshot_backup", "complete"
        )

    def test_simultaneous_primary_and_telemetry_failures_preserve_primary_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            with closing(sqlite3.connect(source)) as db, db:
                db.execute("CREATE TABLE sample (value INTEGER)")
                db.execute("INSERT INTO sample VALUES (1)")
            telemetry = root / "phases.jsonl"
            with (
                mock.patch(
                    "paper_factory.gamma_snapshot.record_phase_event",
                    side_effect=OSError("telemetry disk full"),
                ),
                mock.patch(
                    "paper_factory.gamma_snapshot._data_version",
                    side_effect=sqlite3.DatabaseError("primary database failure"),
                ),
            ):
                with self.assertRaisesRegex(
                    GammaSnapshotError,
                    "snapshot/export failed: DatabaseError: primary database failure",
                ):
                    create_verified_snapshot(
                        source, root / "snapshot.sqlite", root / "manifest.json", telemetry
                    )
            self.assertFalse((root / "snapshot.sqlite").exists())
            self.assertFalse((root / "manifest.json").exists())
            self.assertEqual(list(root.glob(".snapshot.sqlite.*.tmp")), [])


    def test_in_place_snapshot_rejects_same_size_same_mtime_source_path_replacement(self):
        import paper_factory.gamma_snapshot as exporter

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            replacement = root / "replacement.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"

            for path, value in ((source, "before"), (replacement, "after!")):
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("CREATE TABLE sample (value TEXT)")
                    db.execute("INSERT INTO sample VALUES (?)", (value,))

            original_stat = source.stat()
            replacement_stat = replacement.stat()
            self.assertEqual(original_stat.st_size, replacement_stat.st_size)
            os.utime(
                replacement,
                ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns),
            )
            real_open = os.open
            replaced = {"done": False}

            def replace_path_before_open(path, flags, *args, **kwargs):
                if (
                    Path(path).parent == root
                    and Path(path).name.startswith(".snapshot.sqlite.")
                    and Path(path).exists()
                    and Path(path).stat().st_size == original_stat.st_size
                    and not replaced["done"]
                ):
                    # Replace the source only after os.link has pinned the
                    # validated inode under the temporary snapshot name.
                    os.replace(replacement, source)
                    replaced["done"] = True
                return real_open(path, flags, *args, **kwargs)

            with (
                mock.patch.object(
                    exporter, "_backup_database",
                    side_effect=sqlite3.OperationalError("database or disk is full"),
                ),
                mock.patch.object(exporter.os, "open", side_effect=replace_path_before_open),
            ):
                with self.assertRaisesRegex(
                    GammaSnapshotError,
                    "source path after hard link no longer identifies the validated source inode",
                ):
                    create_verified_snapshot(source, snapshot, manifest)

            self.assertTrue(replaced["done"])
            self.assertEqual(source.stat().st_size, original_stat.st_size)
            self.assertEqual(source.stat().st_mtime_ns, original_stat.st_mtime_ns)
            self.assertFalse(snapshot.exists())
            self.assertFalse(manifest.exists())
            self.assertEqual(list(root.glob(".snapshot.sqlite.*.tmp")), [])

    def test_in_place_snapshot_rejects_source_replacement_between_sqlite_opens(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            replacement = root / "replacement.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            for path, value in ((source, "original"), (replacement, "replaced")):
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("CREATE TABLE sample (value TEXT NOT NULL)")
                    db.execute("INSERT INTO sample VALUES (?)", (value,))
            original_stat = source.stat()
            replacement_stat = replacement.stat()
            self.assertEqual(original_stat.st_size, replacement_stat.st_size)
            with closing(sqlite3.connect(source)) as left, closing(
                sqlite3.connect(replacement)
            ) as right:
                for pragma in ("page_count", "page_size", "schema_version"):
                    self.assertEqual(
                        left.execute(f"PRAGMA {pragma}").fetchone(),
                        right.execute(f"PRAGMA {pragma}").fetchone(),
                    )
            os.utime(replacement, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

            real_connect = sqlite3.connect
            calls = 0

            def replace_before_read_only_open(*args, **kwargs):
                nonlocal calls
                calls += 1
                if calls == 4:
                    os.replace(replacement, source)
                return real_connect(*args, **kwargs)

            with (
                mock.patch(
                    "paper_factory.gamma_snapshot._backup_database",
                    side_effect=sqlite3.OperationalError("database or disk is full"),
                ),
                mock.patch.object(
                    snapshot_module.sqlite3, "connect",
                    side_effect=replace_before_read_only_open,
                ),
            ):
                with self.assertRaisesRegex(
                    GammaSnapshotError, "read-only SQLite connection"
                ):
                    create_verified_snapshot(source, snapshot, manifest)

            self.assertFalse(snapshot.exists())
            self.assertFalse(manifest.exists())
            self.assertEqual(calls, 4)

    def test_in_place_snapshot_rejects_replacement_before_hard_link(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source.sqlite"
            replacement = root / "replacement.sqlite"
            snapshot = root / "snapshot.sqlite"
            manifest = root / "manifest.json"
            for path, value in ((source, "original"), (replacement, "replaced")):
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("CREATE TABLE sample (value TEXT NOT NULL)")
                    db.execute("INSERT INTO sample VALUES (?)", (value,))
            original_stat = source.stat()
            replacement_stat = replacement.stat()
            self.assertEqual(original_stat.st_size, replacement_stat.st_size)
            os.utime(replacement, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))

            real_link = os.link

            def replace_before_link(src, dst, *args, **kwargs):
                os.replace(replacement, source)
                return real_link(src, dst, *args, **kwargs)

            with (
                mock.patch(
                    "paper_factory.gamma_snapshot._backup_database",
                    side_effect=sqlite3.OperationalError("database or disk is full"),
                ),
                mock.patch.object(
                    snapshot_module.os, "link", side_effect=replace_before_link
                ),
            ):
                with self.assertRaisesRegex(
                    GammaSnapshotError, "hard-linked snapshot inode differs"
                ):
                    create_verified_snapshot(source, snapshot, manifest)

            self.assertFalse(snapshot.exists())
            self.assertFalse(manifest.exists())
            self.assertEqual(list(root.glob(".snapshot.sqlite.*.tmp")), [])

if __name__ == "__main__":
    unittest.main()
