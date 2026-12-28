"""Create a standalone, verified SQLite snapshot of a completed Gamma scan.

This module is transport/export infrastructure only. A valid snapshot does not
mean that the Gamma catalogue is complete or accepted.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class GammaSnapshotError(RuntimeError):
    """Raised when a stable, independently inspectable snapshot cannot be made."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(8 * 1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _data_version(connection: sqlite3.Connection) -> int:
    return int(connection.execute("PRAGMA data_version").fetchone()[0])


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


def create_verified_snapshot(
    database_path: str | Path,
    snapshot_path: str | Path,
    manifest_path: str | Path,
) -> dict[str, Any]:
    """Back up a quiescent SQLite source and verify the standalone destination.

    The caller must run this after the scanner process has terminated. The
    source is opened read-only; SQLite's backup API includes committed WAL
    content in the consistent destination without copying live sidecars.
    """
    source_path = Path(database_path).resolve()
    snapshot = Path(snapshot_path).resolve()
    manifest = Path(manifest_path).resolve()
    if not source_path.is_file() or source_path.stat().st_size == 0:
        raise GammaSnapshotError("source database is missing or empty")
    if len({source_path, snapshot, manifest}) != 3:
        raise GammaSnapshotError("source, snapshot and manifest paths must be distinct")
    if snapshot.parent != manifest.parent:
        raise GammaSnapshotError("snapshot and manifest must share a directory")
    snapshot.parent.mkdir(parents=True, exist_ok=True)

    fd, temporary_snapshot = tempfile.mkstemp(
        prefix=f".{snapshot.name}.", suffix=".tmp", dir=snapshot.parent
    )
    os.close(fd)
    temporary_path = Path(temporary_snapshot)
    source: sqlite3.Connection | None = None
    destination: sqlite3.Connection | None = None
    published = False
    try:
        source_uri = source_path.as_uri() + "?mode=ro"
        source = sqlite3.connect(source_uri, uri=True, timeout=30)
        source.execute("PRAGMA busy_timeout = 30000")
        version_before = _data_version(source)

        destination = sqlite3.connect(str(temporary_path), timeout=30)
        source.backup(destination, pages=8192, sleep=0.01)
        destination.commit()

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
        destination.close()
        destination = None

        # Capture the source component metadata immediately after backup. Later
        # per-file hash checks must reconcile to this exact sample, not merely
        # compare a file to itself before/after hashing (which misses drift that
        # occurs in the gap between the backup and the hash pass).
        source_metadata_after_backup = _component_metadata(source_path)

        # Keep the same read-only source connection open while hashing its
        # component files; data_version detects commits by another connection.
        # A standalone backup must not depend on transient WAL/SHM sidecars.
        if Path(str(temporary_path) + "-wal").exists() or Path(
            str(temporary_path) + "-shm"
        ).exists():
            raise GammaSnapshotError("snapshot unexpectedly depends on WAL/SHM sidecars")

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
                    "bytes": 0,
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
                "bytes": stat_after.st_size,
                "sha256": component_hash,
            })

        # Reconcile the entire DB/WAL/SHM presence-size-mtime vector after all
        # component hashes and immediately before publishing the manifest.
        final_source_metadata = _component_metadata(source_path)
        if final_source_metadata != source_metadata_after_backup:
            raise GammaSnapshotError(
                "source component set changed after hashing before manifest publication"
            )

        # Re-check the same connection: data_version is connection-relative.
        if _data_version(source) != version_after_backup:
            raise GammaSnapshotError(
                "source changed while its component hashes were being recorded"
            )
        source.close()
        source = None

        with temporary_path.open("rb") as handle:
            os.fsync(handle.fileno())
        snapshot_bytes = temporary_path.stat().st_size
        snapshot_hash = _sha256(temporary_path)

        # Remove a stale manifest before publishing a replacement snapshot.
        # If manifest publication then fails, consumers fail closed rather than
        # pairing the new database with metadata for an older snapshot.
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
        return payload
    except (sqlite3.Error, OSError) as exc:
        if published:
            manifest.unlink(missing_ok=True)
            snapshot.unlink(missing_ok=True)
        raise GammaSnapshotError(f"snapshot/export failed: {type(exc).__name__}: {exc}") from exc
    except Exception:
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
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Create and verify a standalone Gamma SQLite backup snapshot."
    )
    parser.add_argument("--database", default="runtime/polymarket-gamma.sqlite")
    parser.add_argument(
        "--snapshot", default="runtime/polymarket-gamma-snapshot.sqlite"
    )
    parser.add_argument(
        "--manifest", default="runtime/polymarket-gamma-snapshot-manifest.json"
    )
    args = parser.parse_args(argv)
    try:
        result = create_verified_snapshot(args.database, args.snapshot, args.manifest)
    except GammaSnapshotError as exc:
        print(f"Gamma snapshot not published: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({
        "snapshot_bytes": result["snapshot"]["bytes"],
        "snapshot_sha256": result["snapshot"]["sha256"],
        "integrity_check": result["verification"]["sqlite_integrity_check"],
        "foreign_key_violation_count": len(
            result["verification"]["foreign_key_violations"]
        ),
        "catalogue_acceptance": result["catalogue_acceptance"],
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
