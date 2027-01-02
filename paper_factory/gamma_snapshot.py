"""Create a standalone, verified SQLite snapshot of a completed Gamma scan.

This module is transport/export infrastructure only. A valid snapshot does not
mean that the Gamma catalogue is complete or accepted.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from datetime import datetime, timezone
from contextlib import closing
from pathlib import Path
from typing import Any

from .gamma_telemetry import record_phase_event


class GammaSnapshotError(RuntimeError):
    """Raised when a stable, independently inspectable snapshot cannot be made."""


def _record_phase_event_best_effort(
    path: str | Path,
    phase: str,
    event: str,
    **kwargs: Any,
) -> None:
    """Record diagnostic telemetry without changing the primary operation outcome."""
    try:
        record_phase_event(path, phase, event, **kwargs)
    except Exception as exc:
        # Telemetry is intentionally non-authoritative. Report degraded
        # observability, but never abort or roll back a valid snapshot because
        # a diagnostic append failed.
        try:
            print(
                "Gamma phase telemetry degraded: "
                f"phase={phase} event={event} error={type(exc).__name__}",
                file=sys.stderr,
            )
        except Exception:
            # Even a broken diagnostic stream must not replace the primary result.
            pass


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()

def _sha256_descriptor(fd: int) -> str:
    """Hash bytes from an already-open file descriptor without reopening its path."""
    digest = hashlib.sha256()
    os.lseek(fd, 0, os.SEEK_SET)
    while True:
        chunk = os.read(fd, 8 * 1024 * 1024)
        if not chunk:
            break
        digest.update(chunk)
    return digest.hexdigest()


def _data_version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA data_version").fetchone()[0])


def _backup_database(source: sqlite3.Connection, destination: sqlite3.Connection) -> None:
    """Copy a stable SQLite database using the online backup API."""
    source.backup(destination, pages=8192, sleep=0.01)


def _source_components(database: Path) -> list[Path]:
    return [
        database,
        Path(str(database) + "-wal"),
        Path(str(database) + "-shm"),
    ]


def _component_metadata(database: Path) -> dict[str, tuple[int, int] | None]:
    """Capture one complete DB/WAL/SHM presence-size-mtime state vector."""
    metadata: dict[str, tuple[int, int] | None] = {}
    for component in _source_components(database):
        try:
            stat = component.stat()
        except FileNotFoundError:
            metadata[component.name] = None
        else:
            metadata[component.name] = (stat.st_size, stat.st_mtime_ns)
    return metadata


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n",
            dir=path.parent, prefix=f".{path.name}.", suffix=".tmp",
            delete=False,
        ) as handle:
            temporary = handle.name
            json.dump(payload, handle, sort_keys=True, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except FileNotFoundError:
                pass


def _create_in_place_snapshot_after_disk_full(
    source_path: Path,
    snapshot: Path,
    manifest: Path,
    telemetry_path: str | Path | None,
) -> dict[str, Any]:
    """Publish a quiescent source DB as a standalone snapshot without copying it.

    This is a narrowly scoped low-space recovery path. It is used only after
    SQLite's backup API fails with SQLITE_FULL and the scanner process has
    already terminated. WAL content is checkpointed into the source DB, the
    journal is switched to DELETE, and a same-filesystem hard link publishes
    the immutable snapshot name without allocating a second database-sized file.
    """
    if snapshot.exists() or snapshot.is_symlink() or manifest.exists() or manifest.is_symlink():
        raise GammaSnapshotError("in-place snapshot destinations must not already exist")

    phase = "snapshot_in_place_fallback"
    started_ns = time.monotonic_ns()
    if telemetry_path is not None:
        _record_phase_event_best_effort(telemetry_path, phase, "start")

    temporary_path: Path | None = None
    published = False
    source_ro: sqlite3.Connection | None = None
    try:
        # The scanner has exited before this CLI is invoked. Open the source
        # read/write only to checkpoint committed WAL frames and remove sidecars.
        with closing(sqlite3.connect(str(source_path), timeout=30)) as source_rw, source_rw:
            source_rw.execute("PRAGMA busy_timeout = 30000")
            journal_mode = str(
                source_rw.execute("PRAGMA journal_mode").fetchone()[0]
            ).lower()
            if journal_mode == "wal":
                checkpoint = tuple(
                    source_rw.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                )
                if len(checkpoint) != 3 or checkpoint[0] != 0 or checkpoint[1] != checkpoint[2]:
                    raise GammaSnapshotError(
                        f"in-place snapshot WAL checkpoint was incomplete: {checkpoint!r}"
                    )
            journal_mode = str(
                source_rw.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
            ).lower()
            if journal_mode != "delete":
                raise GammaSnapshotError(
                    f"in-place snapshot could not switch source to DELETE journal mode: {journal_mode!r}"
                )
            source_rw.commit()
            # Observe the source before the integrity scan. Reusing that scan
            # for the hard-link alias is safe only if no other connection commits
            # from before validation through final hashing and publication.
            source_ro = sqlite3.connect(
                source_path.as_uri() + "?mode=ro", uri=True, timeout=30
            )
            source_ro.execute("PRAGMA busy_timeout = 30000")
            # Hold a rollback-journal read lock through publication. A final
            # data_version comparison alone leaves a race before os.replace().
            source_ro.execute("BEGIN")
            source_ro.execute("SELECT rootpage FROM sqlite_master LIMIT 1").fetchone()
            version_before = _data_version(source_ro)
            integrity_rows = [
                str(row[0]) for row in source_rw.execute("PRAGMA integrity_check")
            ]
            foreign_key_violations = [
                list(row) for row in source_rw.execute("PRAGMA foreign_key_check")
            ]
            page_count = int(source_rw.execute("PRAGMA page_count").fetchone()[0])
            page_size = int(source_rw.execute("PRAGMA page_size").fetchone()[0])
            schema_version = int(source_rw.execute("PRAGMA schema_version").fetchone()[0])
        if integrity_rows != ["ok"]:
            raise GammaSnapshotError(
                f"in-place source integrity_check failed: {integrity_rows[:10]}"
            )
        if foreign_key_violations:
            raise GammaSnapshotError(
                f"in-place source foreign_key_check found {len(foreign_key_violations)} violations"
            )

        source_metadata = _component_metadata(source_path)
        if source_metadata[source_path.name] is None:
            raise GammaSnapshotError("source database disappeared after in-place checkpoint")
        if source_metadata[Path(str(source_path) + "-wal").name] is not None:
            raise GammaSnapshotError("WAL sidecar remains after in-place checkpoint")
        if source_metadata[Path(str(source_path) + "-shm").name] is not None:
            raise GammaSnapshotError("SHM sidecar remains after in-place checkpoint")

        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{snapshot.name}.", suffix=".tmp", dir=snapshot.parent
        )
        os.close(fd)
        temporary_path = Path(temporary_name)
        temporary_path.unlink()
        # A hard link is atomic and consumes directory metadata, not a second
        # database-sized allocation. If the filesystem disallows hard links,
        # fail closed rather than silently falling back to a space-consuming copy.
        os.link(source_path, temporary_path)

        # The snapshot is a hard link to the already integrity-checked source.
        # Verify inode identity and read only SQLite header metadata here: running
        # integrity_check again would scan every page a second time without adding
        # independent evidence about a distinct copy (there is no distinct copy).
        source_stat = source_path.stat()
        snapshot_stat = temporary_path.stat()
        if (source_stat.st_dev, source_stat.st_ino) != (snapshot_stat.st_dev, snapshot_stat.st_ino):
            raise GammaSnapshotError("in-place snapshot is not the same verified source inode")
        with closing(sqlite3.connect(temporary_path.as_uri() + "?mode=ro", uri=True, timeout=30)) as linked:
            snapshot_sqlite = {
                "journal_mode": str(linked.execute("PRAGMA journal_mode").fetchone()[0]).lower(),
                "integrity_check": integrity_rows,
                "foreign_key_violations": foreign_key_violations,
                "page_count": int(linked.execute("PRAGMA page_count").fetchone()[0]),
                "page_size": int(linked.execute("PRAGMA page_size").fetchone()[0]),
                "schema_version": int(linked.execute("PRAGMA schema_version").fetchone()[0]),
            }
        if snapshot_sqlite["journal_mode"] != "delete":
            raise GammaSnapshotError("in-place snapshot journal mode changed after hard-link publication")
        if (
            snapshot_sqlite["page_count"],
            snapshot_sqlite["page_size"],
            snapshot_sqlite["schema_version"],
        ) != (page_count, page_size, schema_version):
            raise GammaSnapshotError("in-place snapshot metadata changed after hard-link publication")

        source_files: list[dict[str, Any]] = []
        for component in _source_components(source_path):
            expected = source_metadata[component.name]
            if expected is None:
                source_files.append({
                    "name": component.name,
                    "present": False,
                    "bytes": 0,
                    "mtime_ns": None,
                    "sha256": None,
                })
                continue
            if component == source_path:
                # Hash the exact inode published by the hard link, not a path
                # that may be replaced between the earlier inode check and
                # this read. Keep the descriptor open through the final path
                # identity check so same-size/same-mtime replacement is caught.
                linked_stat = temporary_path.stat()
                source_fd = os.open(component, os.O_RDONLY)
                try:
                    stat_before = os.fstat(source_fd)
                    if (stat_before.st_dev, stat_before.st_ino) != (
                        linked_stat.st_dev, linked_stat.st_ino
                    ):
                        raise GammaSnapshotError(
                            "source pathname no longer identifies hard-linked snapshot inode"
                        )
                    component_hash = _sha256_descriptor(source_fd)
                    stat_after = os.fstat(source_fd)
                    path_after = component.stat()
                    if (path_after.st_dev, path_after.st_ino) != (
                        stat_after.st_dev, stat_after.st_ino
                    ):
                        raise GammaSnapshotError(
                            "source pathname changed while in-place snapshot was hashed"
                        )
                finally:
                    os.close(source_fd)
            else:
                stat_before = component.stat()
                component_hash = _sha256(component)
                stat_after = component.stat()
            observed_before = (stat_before.st_size, stat_before.st_mtime_ns)
            observed_after = (stat_after.st_size, stat_after.st_mtime_ns)
            if observed_before != observed_after or expected != observed_after:
                raise GammaSnapshotError(
                    f"source component changed during in-place snapshot hashing: {component.name}"
                )
            source_files.append({
                "name": component.name,
                "present": True,
                "bytes": stat_after.st_size,
                "mtime_ns": stat_after.st_mtime_ns,
                "sha256": component_hash,
            })

        snapshot_bytes = temporary_path.stat().st_size
        # The hard-linked snapshot and source are the same immutable inode. Reuse
        # the source DB digest instead of reading the same multi-GB file twice.
        source_db_entry = next(item for item in source_files if item["name"] == source_path.name)
        snapshot_hash = source_db_entry["sha256"]
        if source_ro is None or _data_version(source_ro) != version_before:
            raise GammaSnapshotError("source changed while in-place snapshot hashes were recorded")
        if _component_metadata(source_path) != source_metadata:
            raise GammaSnapshotError("source component set changed before in-place manifest publication")
        source_path_stat = source_path.stat()
        snapshot_path_stat = temporary_path.stat()
        if (source_path_stat.st_dev, source_path_stat.st_ino) != (
            snapshot_path_stat.st_dev, snapshot_path_stat.st_ino
        ):
            raise GammaSnapshotError(
                "source pathname no longer identifies hard-linked snapshot inode"
            )
        # Keep the read transaction open until the hard-link name and its
        # manifest are atomically published. In DELETE journal mode this
        # prevents a concurrent writer from committing after the final check.
        os.replace(temporary_path, snapshot)
        published = True
        payload: dict[str, Any] = {
            "schema_version": 1,
            "purpose": "standalone_gamma_checkpoint_transport",
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "source": {
                "path": str(source_path),
                "components": source_files,
                "total_bytes": sum(item["bytes"] for item in source_files),
            },
            "snapshot": {
                "path": str(snapshot),
                "bytes": snapshot_bytes,
                "sha256": snapshot_hash,
                "standalone": True,
                "journal_mode": snapshot_sqlite["journal_mode"],
                "page_count": page_count,
                "page_size": page_size,
                "schema_version": schema_version,
            },
            "verification": {
                "sqlite_integrity_check": integrity_rows,
                "foreign_key_violations": foreign_key_violations,
                "source_data_version_stable": True,
                "snapshot_sidecars_absent": True,
                "snapshot_created_by_hard_link": True,
            },
            "catalogue_acceptance": "not_assessed",
        }
        _atomic_json(manifest, payload)
        source_ro.close()
        source_ro = None
        if telemetry_path is not None:
            _record_phase_event_best_effort(
                telemetry_path, phase, "complete",
                started_at_ns=started_ns, outcome="success",
            )
        return payload
    except Exception as exc:
        if telemetry_path is not None:
            _record_phase_event_best_effort(
                telemetry_path, phase, "failure",
                started_at_ns=started_ns,
                outcome=type(exc).__name__,
                detail=str(exc),
            )
        if published:
            manifest.unlink(missing_ok=True)
            snapshot.unlink(missing_ok=True)
        raise
    finally:
        if source_ro is not None:
            source_ro.close()
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


def create_verified_snapshot(
    database_path: str | Path,
    snapshot_path: str | Path,
    manifest_path: str | Path,
    telemetry_path: str | Path | None = None,
) -> dict[str, Any]:
    """Back up a quiescent SQLite source and verify the standalone destination.

    The caller must run this after the scanner process has terminated. The
    source is opened read-only; SQLite's backup API includes committed WAL
    content in the consistent destination without copying live sidecars.
    """
    source_path = Path(database_path).resolve()
    snapshot = Path(snapshot_path).resolve()
    manifest = Path(manifest_path).resolve()
    preflight_started_ns = time.monotonic_ns()
    if telemetry_path is not None:
        _record_phase_event_best_effort(telemetry_path, "snapshot_preflight", "start")
    use_in_place_fallback = False
    try:
        if not source_path.is_file() or source_path.stat().st_size == 0:
            raise GammaSnapshotError("source database is missing or empty")
        if len({source_path, snapshot, manifest}) != 3:
            raise GammaSnapshotError("source, snapshot and manifest paths must be distinct")
        if snapshot.exists() or snapshot.is_symlink() or manifest.exists() or manifest.is_symlink():
            raise GammaSnapshotError("snapshot and manifest destinations must not already exist")
        if snapshot.parent != manifest.parent:
            raise GammaSnapshotError("snapshot and manifest must share a directory")
        snapshot.parent.mkdir(parents=True, exist_ok=True)

        # Avoid spending hours copying a database when the runner cannot hold
        # both source and destination. The in-place path is safe only on the
        # same filesystem and runs after the scanner has exited.
        source_stat = source_path.stat()
        source_wal = Path(str(source_path) + "-wal")
        estimated_snapshot_bytes = source_stat.st_size
        if source_wal.is_file():
            estimated_snapshot_bytes += source_wal.stat().st_size
        reserve_bytes = max(256 * 1024 * 1024, estimated_snapshot_bytes // 20)
        same_filesystem = source_stat.st_dev == snapshot.parent.stat().st_dev
        free_bytes = shutil.disk_usage(snapshot.parent).free
        use_in_place_fallback = same_filesystem and free_bytes < estimated_snapshot_bytes + reserve_bytes

        if not use_in_place_fallback:
            fd, temporary_snapshot = tempfile.mkstemp(
                prefix=f".{snapshot.name}.", suffix=".tmp", dir=snapshot.parent
            )
            os.close(fd)
            temporary_path = Path(temporary_snapshot)
    except Exception as exc:
        if telemetry_path is not None:
            _record_phase_event_best_effort(
                    telemetry_path, "snapshot_preflight", "failure",
                    started_at_ns=preflight_started_ns,
                    outcome=type(exc).__name__, detail=str(exc),
                )
        raise
    else:
        if telemetry_path is not None:
            _record_phase_event_best_effort(
                telemetry_path, "snapshot_preflight", "complete",
                started_at_ns=preflight_started_ns,
                outcome="in_place_low_space" if use_in_place_fallback else "success",
            )
    if use_in_place_fallback:
        return _create_in_place_snapshot_after_disk_full(
            source_path, snapshot, manifest, telemetry_path
        )

    source: sqlite3.Connection | None = None
    destination: sqlite3.Connection | None = None
    published = False
    active_phase: str | None = None
    active_phase_started_ns: int | None = None

    def begin_phase(name: str) -> None:
        nonlocal active_phase, active_phase_started_ns
        active_phase = name
        active_phase_started_ns = time.monotonic_ns()
        if telemetry_path is not None:
            _record_phase_event_best_effort(telemetry_path, name, "start")

    def finish_phase() -> None:
        nonlocal active_phase, active_phase_started_ns
        if telemetry_path is not None and active_phase is not None and active_phase_started_ns is not None:
            _record_phase_event_best_effort(
                telemetry_path, active_phase, "complete",
                started_at_ns=active_phase_started_ns, outcome="success",
            )
        active_phase = None
        active_phase_started_ns = None

    try:
        source_uri = source_path.as_uri() + "?mode=ro"
        source = sqlite3.connect(source_uri, uri=True, timeout=30)
        source.execute("PRAGMA busy_timeout = 30000")
        version_before = _data_version(source)

        destination = sqlite3.connect(str(temporary_path), timeout=30)
        begin_phase("snapshot_backup")
        _backup_database(source, destination)
        destination.commit()
        finish_phase()

        begin_phase("snapshot_integrity_check")
        integrity_rows = [
            str(row[0]) for row in destination.execute("PRAGMA integrity_check")
        ]
        foreign_key_violations = [
            list(row) for row in destination.execute("PRAGMA foreign_key_check")
        ]
        if integrity_rows != ["ok"]:
            raise GammaSnapshotError(
                f"snapshot integrity_check failed: {integrity_rows[:10]}"
            )
        if foreign_key_violations:
            raise GammaSnapshotError(
                f"snapshot foreign_key_check found {len(foreign_key_violations)} violations"
            )

        finish_phase()
        version_after_backup = _data_version(source)
        if version_after_backup != version_before:
            raise GammaSnapshotError(
                "source changed during backup; refusing to publish an unstable snapshot"
            )

        # The backup copies the source database's journal-mode header. A WAL-mode
        # source can therefore leave the destination in WAL mode even though it
        # was newly created. Normalize the destination before closing it so the
        # published snapshot is a single self-contained SQLite file.
        journal_mode = str(
            destination.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
        ).lower()
        if journal_mode != "delete":
            raise GammaSnapshotError(
                f"snapshot journal mode is not standalone: {journal_mode!r}"
            )
        destination.commit()
        snapshot_page_count = int(destination.execute("PRAGMA page_count").fetchone()[0])
        snapshot_page_size = int(destination.execute("PRAGMA page_size").fetchone()[0])
        snapshot_schema_version = int(destination.execute("PRAGMA schema_version").fetchone()[0])
        destination.close()
        destination = None

        # Capture the source component metadata immediately after backup. Later
        # per-file hash checks must reconcile to this exact sample, not merely
        # compare a file to itself before/after hashing (which misses drift that
        # occurs in the gap between the backup and the hash pass).
        source_metadata_after_backup = _component_metadata(source_path)
        if source_metadata_after_backup[source_path.name] is None:
            raise GammaSnapshotError("source database disappeared after backup")

        # Keep the same read-only source connection open while hashing its
        # component files; data_version detects commits by another connection.
        # A standalone backup must not depend on transient WAL/SHM sidecars.
        if any(Path(str(temporary_path) + suffix).exists() for suffix in ("-wal", "-shm")):
            raise GammaSnapshotError("snapshot unexpectedly depends on WAL/SHM sidecars")
        reopened = sqlite3.connect(temporary_path.as_uri() + "?mode=ro", uri=True, timeout=30)
        try:
            reopened_journal_mode = str(reopened.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            reopened_pages = int(reopened.execute("PRAGMA page_count").fetchone()[0])
            reopened_page_size = int(reopened.execute("PRAGMA page_size").fetchone()[0])
            reopened_schema_version = int(reopened.execute("PRAGMA schema_version").fetchone()[0])
            reopened_integrity_rows = [str(row[0]) for row in reopened.execute("PRAGMA integrity_check")]
            reopened_foreign_key_violations = [list(row) for row in reopened.execute("PRAGMA foreign_key_check")]
        finally:
            reopened.close()
        if reopened_integrity_rows != ["ok"] or reopened_integrity_rows != integrity_rows:
            raise GammaSnapshotError("snapshot integrity check changed after destination close")
        if reopened_foreign_key_violations:
            raise GammaSnapshotError("snapshot foreign key check failed after destination close")
        if reopened_journal_mode != "delete":
            raise GammaSnapshotError(f"reopened snapshot journal mode is not DELETE: {reopened_journal_mode!r}")
        if (reopened_pages, reopened_page_size, reopened_schema_version) != (
            snapshot_page_count, snapshot_page_size, snapshot_schema_version
        ):
            raise GammaSnapshotError("snapshot metadata changed after destination close")

        begin_phase("source_component_hashing")
        source_files: list[dict[str, Any]] = []
        for component in _source_components(source_path):
            expected_metadata = source_metadata_after_backup[component.name]
            try:
                stat_before = component.stat()
            except FileNotFoundError:
                if expected_metadata is not None:
                    raise GammaSnapshotError(
                        f"source component disappeared after backup before hashing: {component.name}"
                    )
                source_files.append({
                    "name": component.name,
                    "present": False,
                    "bytes": 0,
                    "mtime_ns": None,
                    "sha256": None,
                })
                continue

            if expected_metadata is None:
                raise GammaSnapshotError(
                    f"source component appeared after backup before hashing: {component.name}"
                )
            component_hash = _sha256(component)
            try:
                stat_after = component.stat()
            except FileNotFoundError as exc:
                raise GammaSnapshotError(
                    f"source component disappeared while hashing: {component.name}"
                ) from exc
            observed_before = (stat_before.st_size, stat_before.st_mtime_ns)
            observed_after = (stat_after.st_size, stat_after.st_mtime_ns)
            if observed_before != observed_after:
                raise GammaSnapshotError(
                    f"source component changed while hashing: {component.name}"
                )
            if expected_metadata != observed_after:
                raise GammaSnapshotError(
                    f"source component changed after backup before hashing: {component.name}"
                )
            source_files.append({
                "name": component.name,
                "present": True,
                "bytes": stat_after.st_size,
                "mtime_ns": stat_after.st_mtime_ns,
                "sha256": component_hash,
            })

        finish_phase()
        begin_phase("snapshot_hashing")
        with temporary_path.open("rb") as handle:
            os.fsync(handle.fileno())
        snapshot_bytes = temporary_path.stat().st_size
        snapshot_hash = _sha256(temporary_path)

        # Reconcile the complete source DB/WAL/SHM presence-size-mtime vector
        # after hashing the snapshot, immediately before publication.
        finish_phase()
        final_source_metadata = _component_metadata(source_path)
        if final_source_metadata != source_metadata_after_backup:
            raise GammaSnapshotError(
                "source component set changed after hashing the snapshot before manifest publication"
            )

        # Re-check the same connection after all hashing; data_version detects
        # another SQLite connection committing during snapshot hashing.
        if _data_version(source) != version_after_backup:
            raise GammaSnapshotError(
                "source changed while snapshot and component hashes were being recorded"
            )
        source.close()
        source = None

        # No pre-existing destinations are permitted; remove only a manifest
        # created by an interrupted older implementation, then publish atomically.
        # If manifest publication then fails, consumers fail closed rather than
        # pairing the new database with metadata for an older snapshot.
        begin_phase("manifest_publication")
        manifest.unlink(missing_ok=True)
        os.replace(temporary_path, snapshot)
        published = True

        payload: dict[str, Any] = {
            "schema_version": 1,
            "purpose": "standalone_gamma_checkpoint_transport",
            "created_at_utc": datetime.now(timezone.utc).isoformat(),
            "source": {
                "path": str(source_path),
                "components": source_files,
                "total_bytes": sum(item["bytes"] for item in source_files),
            },
            "snapshot": {
                "path": str(snapshot),
                "bytes": snapshot_bytes,
                "sha256": snapshot_hash,
                "standalone": True,
                "journal_mode": reopened_journal_mode,
                "page_count": snapshot_page_count,
                "page_size": snapshot_page_size,
                "schema_version": snapshot_schema_version,
            },
            "verification": {
                "sqlite_integrity_check": integrity_rows,
                "foreign_key_violations": foreign_key_violations,
                "source_data_version_stable": True,
                "snapshot_sidecars_absent": True,
            },
            "catalogue_acceptance": "not_assessed",
        }
        _atomic_json(manifest, payload)
        finish_phase()
        return payload
    except (sqlite3.Error, OSError) as exc:
        if telemetry_path is not None and active_phase is not None and active_phase_started_ns is not None:
            _record_phase_event_best_effort(
                    telemetry_path, active_phase, "failure",
                    started_at_ns=active_phase_started_ns,
                    outcome=type(exc).__name__, detail=str(exc),
                )
        if published:
            manifest.unlink(missing_ok=True)
            snapshot.unlink(missing_ok=True)
        if (
            active_phase == "snapshot_backup"
            and isinstance(exc, sqlite3.OperationalError)
            and "disk is full" in str(exc).lower()
        ):
            if destination is not None:
                destination.close()
                destination = None
            if source is not None:
                source.close()
                source = None
            for suffix in ("", "-wal", "-shm", "-journal"):
                Path(str(temporary_path) + suffix).unlink(missing_ok=True)
            return _create_in_place_snapshot_after_disk_full(
                source_path, snapshot, manifest, telemetry_path
            )
        raise GammaSnapshotError(f"snapshot/export failed: {type(exc).__name__}: {exc}") from exc
    except Exception as exc:
        if telemetry_path is not None and active_phase is not None and active_phase_started_ns is not None:
            _record_phase_event_best_effort(
                    telemetry_path, active_phase, "failure",
                    started_at_ns=active_phase_started_ns,
                    outcome=type(exc).__name__, detail=str(exc),
                )
        if published:
            manifest.unlink(missing_ok=True)
            snapshot.unlink(missing_ok=True)
        raise
    finally:
        if destination is not None:
            destination.close()
        if source is not None:
            source.close()
        if not published:
            for suffix in ("", "-wal", "-shm", "-journal"):
                try:
                    Path(str(temporary_path) + suffix).unlink()
                except FileNotFoundError:
                    pass


def _verify_sqlite_snapshot(path: Path) -> dict[str, Any]:
    """Reopen a standalone snapshot read-only and independently verify SQLite invariants."""
    if not path.is_file() or path.stat().st_size <= 0:
        raise GammaSnapshotError("snapshot file is missing or empty")
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm")):
        raise GammaSnapshotError("snapshot is not standalone: WAL/SHM sidecar exists")
    try:
        connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=30)
        try:
            journal_mode = str(connection.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            integrity = [str(row[0]) for row in connection.execute("PRAGMA integrity_check")]
            foreign_keys = [list(row) for row in connection.execute("PRAGMA foreign_key_check")]
            page_count = int(connection.execute("PRAGMA page_count").fetchone()[0])
            page_size = int(connection.execute("PRAGMA page_size").fetchone()[0])
            schema_version = int(connection.execute("PRAGMA schema_version").fetchone()[0])
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise GammaSnapshotError(f"snapshot cannot be reopened read-only: {exc}") from exc
    if journal_mode != "delete":
        raise GammaSnapshotError(f"snapshot journal mode is not DELETE: {journal_mode!r}")
    if integrity != ["ok"]:
        raise GammaSnapshotError(f"snapshot integrity_check failed: {integrity[:10]}")
    if foreign_keys:
        raise GammaSnapshotError(f"snapshot foreign_key_check found {len(foreign_keys)} violations")
    if any(Path(str(path) + suffix).exists() for suffix in ("-wal", "-shm")):
        raise GammaSnapshotError("snapshot acquired a WAL/SHM sidecar during verification")
    return {
        "journal_mode": journal_mode,
        "integrity_check": integrity,
        "foreign_key_violations": foreign_keys,
        "page_count": page_count,
        "page_size": page_size,
        "schema_version": schema_version,
    }


def verify_existing_snapshot(snapshot_path: str | Path, manifest_path: str | Path) -> dict[str, Any]:
    """Verify cached snapshot bytes, provenance manifest, and SQLite contents."""
    snapshot = Path(snapshot_path).resolve()
    manifest = Path(manifest_path).resolve()
    if not snapshot.is_file() or not manifest.is_file():
        raise GammaSnapshotError("snapshot and matching manifest must both exist")
    try:
        payload = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise GammaSnapshotError(f"snapshot manifest is unreadable: {exc}") from exc
    if payload.get("schema_version") != 1 or payload.get("purpose") != "standalone_gamma_checkpoint_transport":
        raise GammaSnapshotError("snapshot manifest schema or purpose is unsupported")
    if payload.get("catalogue_acceptance") != "not_assessed":
        raise GammaSnapshotError("snapshot manifest must leave catalogue acceptance unassessed")

    snapshot_info = payload.get("snapshot")
    if not isinstance(snapshot_info, dict) or snapshot_info.get("standalone") is not True:
        raise GammaSnapshotError("snapshot manifest does not declare a standalone snapshot")
    if Path(str(snapshot_info.get("path", ""))).name != snapshot.name:
        raise GammaSnapshotError("snapshot filename does not match its manifest")
    expected_bytes = snapshot_info.get("bytes")
    expected_hash = snapshot_info.get("sha256")
    if isinstance(expected_bytes, bool) or not isinstance(expected_bytes, int) or expected_bytes <= 0:
        raise GammaSnapshotError("snapshot manifest byte count is invalid")
    if not isinstance(expected_hash, str) or re.fullmatch(r"[0-9a-f]{64}", expected_hash) is None:
        raise GammaSnapshotError("snapshot manifest SHA-256 is invalid")
    if snapshot.stat().st_size != expected_bytes:
        raise GammaSnapshotError("snapshot byte count does not match its manifest")
    if _sha256(snapshot) != expected_hash:
        raise GammaSnapshotError("snapshot SHA-256 does not match its manifest")

    source = payload.get("source")
    if not isinstance(source, dict) or not isinstance(source.get("path"), str) or not source["path"]:
        raise GammaSnapshotError("snapshot source path is invalid")
    components = source.get("components")
    source_name = Path(source["path"]).name
    expected_names = {source_name, source_name + "-wal", source_name + "-shm"}
    if not isinstance(components, list) or len(components) != 3:
        raise GammaSnapshotError("snapshot manifest must record all three source components")
    names = {item.get("name") for item in components if isinstance(item, dict)}
    if names != expected_names or len(names) != 3:
        raise GammaSnapshotError("snapshot source component names are incomplete or duplicated")
    total_bytes = 0
    for item in components:
        if not isinstance(item, dict) or type(item.get("present")) is not bool:
            raise GammaSnapshotError("snapshot source component presence is invalid")
        size = item.get("bytes")
        mtime_ns = item.get("mtime_ns")
        digest = item.get("sha256")
        if item["present"]:
            if isinstance(size, bool) or not isinstance(size, int) or size < 0:
                raise GammaSnapshotError("present source component byte count is invalid")
            if isinstance(mtime_ns, bool) or not isinstance(mtime_ns, int) or mtime_ns < 0:
                raise GammaSnapshotError("present source component mtime_ns is invalid")
            if not isinstance(digest, str) or re.fullmatch(r"[0-9a-f]{64}", digest) is None:
                raise GammaSnapshotError("present source component SHA-256 is invalid")
        elif size != 0 or mtime_ns is not None or digest is not None:
            raise GammaSnapshotError("absent source component metadata is inconsistent")
        total_bytes += size
    if total_bytes != source.get("total_bytes"):
        raise GammaSnapshotError("source component total byte count is inconsistent")

    verification = payload.get("verification")
    if not isinstance(verification, dict):
        raise GammaSnapshotError("snapshot verification manifest is missing")
    if verification.get("sqlite_integrity_check") != ["ok"]:
        raise GammaSnapshotError("manifest does not record a passing integrity_check")
    if verification.get("foreign_key_violations") != []:
        raise GammaSnapshotError("manifest does not record an empty foreign_key_check")
    if verification.get("source_data_version_stable") is not True:
        raise GammaSnapshotError("manifest does not establish stable source data_version")
    if verification.get("snapshot_sidecars_absent") is not True:
        raise GammaSnapshotError("manifest does not establish snapshot sidecar absence")

    actual_sqlite = _verify_sqlite_snapshot(snapshot)
    for key in ("journal_mode", "page_count", "page_size", "schema_version"):
        if snapshot_info.get(key) != actual_sqlite[key]:
            raise GammaSnapshotError(f"snapshot {key} does not match its manifest")
    if snapshot_info.get("journal_mode") != "delete":
        raise GammaSnapshotError("manifest snapshot journal mode must be DELETE")
    return {"manifest": payload, "sqlite": actual_sqlite, "bytes": expected_bytes, "sha256": expected_hash}


def restore_verified_snapshot(snapshot_path: str | Path, manifest_path: str | Path, database_path: str | Path) -> dict[str, Any]:
    """Verify and stage a snapshot before replacing the scanner database.

    The scanner must not have an open connection to the target database. Existing
    DB/WAL/SHM files are copied to rollback files before replacement.
    """
    snapshot = Path(snapshot_path).resolve()
    manifest = Path(manifest_path).resolve()
    database = Path(database_path).resolve()
    if len({snapshot, manifest, database}) != 3:
        raise GammaSnapshotError("restore database, snapshot and manifest paths must be distinct")
    verified = verify_existing_snapshot(snapshot, manifest)
    database.parent.mkdir(parents=True, exist_ok=True)

    fd, staged_name = tempfile.mkstemp(prefix=f".{database.name}.restore.", suffix=".tmp", dir=database.parent)
    os.close(fd)
    staged = Path(staged_name)
    backups: list[tuple[Path, Path]] = []
    installed = False
    try:
        with snapshot.open("rb") as source_handle, staged.open("wb") as target_handle:
            shutil.copyfileobj(source_handle, target_handle, length=8 * 1024 * 1024)
            target_handle.flush()
            os.fsync(target_handle.fileno())
        if staged.stat().st_size != verified["bytes"] or _sha256(staged) != verified["sha256"]:
            raise GammaSnapshotError("staged restore copy does not match the verified snapshot")
        staged_sqlite = _verify_sqlite_snapshot(staged)
        if staged_sqlite != verified["sqlite"]:
            raise GammaSnapshotError("staged restore SQLite metadata differs from verified snapshot")

        for suffix in ("", "-wal", "-shm", "-journal"):
            original = Path(str(database) + suffix)
            if not original.exists():
                continue
            fd, backup_name = tempfile.mkstemp(prefix=f".{original.name}.rollback.", suffix=".bak", dir=database.parent)
            os.close(fd)
            backup = Path(backup_name)
            try:
                shutil.copy2(original, backup)
                with backup.open("rb") as handle:
                    os.fsync(handle.fileno())
            except Exception:
                backup.unlink(missing_ok=True)
                raise
            backups.append((original, backup))

        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(database) + suffix).unlink(missing_ok=True)
        os.replace(staged, database)
        installed = True

        if _sha256(database) != verified["sha256"]:
            raise GammaSnapshotError("installed scanner database hash differs from verified snapshot")
        installed_sqlite = _verify_sqlite_snapshot(database)
        if installed_sqlite != verified["sqlite"]:
            raise GammaSnapshotError("installed scanner database failed independent SQLite verification")

        for _, backup in backups:
            backup.unlink(missing_ok=True)
        backups.clear()
        return {
            "database": str(database),
            "bytes": verified["bytes"],
            "sha256": verified["sha256"],
            "restored": True,
            "rollback_copies_created": True,
        }
    except Exception:
        if installed:
            database.unlink(missing_ok=True)
        for original, backup in reversed(backups):
            if backup.exists():
                os.replace(backup, original)
        raise
    finally:
        staged.unlink(missing_ok=True)
        for _, backup in backups:
            backup.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create, verify, or restore a standalone Gamma SQLite snapshot."
    )
    parser.add_argument("--database", default="runtime/polymarket-gamma.sqlite")
    parser.add_argument("--snapshot", default="runtime/polymarket-gamma-snapshot.sqlite")
    parser.add_argument("--manifest", default="runtime/polymarket-gamma-snapshot-manifest.json")
    parser.add_argument("--telemetry", help="append durable phase events to this JSONL file")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--verify-existing", action="store_true")
    modes.add_argument("--restore-existing", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.restore_existing:
            result = restore_verified_snapshot(args.snapshot, args.manifest, args.database)
            summary = {"restored": result["restored"], "database_bytes": result["bytes"], "database_sha256": result["sha256"]}
        elif args.verify_existing:
            result = verify_existing_snapshot(args.snapshot, args.manifest)
            summary = {"verified": True, "snapshot_bytes": result["bytes"], "snapshot_sha256": result["sha256"], "journal_mode": result["sqlite"]["journal_mode"]}
        else:
            result = create_verified_snapshot(args.database, args.snapshot, args.manifest, args.telemetry)
            summary = {
                "snapshot_bytes": result["snapshot"]["bytes"],
                "snapshot_sha256": result["snapshot"]["sha256"],
                "integrity_check": result["verification"]["sqlite_integrity_check"],
                "foreign_key_violation_count": len(result["verification"]["foreign_key_violations"]),
                "catalogue_acceptance": result["catalogue_acceptance"],
            }
    except GammaSnapshotError as exc:
        print(f"Gamma snapshot operation failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
