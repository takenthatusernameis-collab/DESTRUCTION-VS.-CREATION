"""Create a stable, independently checkable SQLite snapshot for Gamma artifacts."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote


class GammaSnapshotError(RuntimeError):
    """Raised when a consistent and verified Gamma snapshot cannot be produced."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _sidecar_sizes(source: Path) -> dict[str, int | None]:
    result = {}
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(source) + suffix)
        result[suffix or "database"] = candidate.stat().st_size if candidate.exists() else None
    return result


def _sidecar_metadata(source: Path) -> dict[str, tuple[int, int] | None]:
    """Capture size and mtime for DB/WAL/SHM to detect same-size mutations."""
    result = {}
    for suffix in ("", "-wal", "-shm"):
        candidate = Path(str(source) + suffix)
        if candidate.exists():
            stat = candidate.stat()
            result[suffix or "database"] = (stat.st_size, stat.st_mtime_ns)
        else:
            result[suffix or "database"] = None
    return result


def _source_component_manifest(source: Path) -> list[dict]:
    """Hash each source DB/WAL/SHM component and detect mutation while reading."""
    components = []
    for suffix in ("", "-wal", "-shm"):
        path = Path(str(source) + suffix)
        name = path.name
        if not path.exists():
            components.append({"name": name, "bytes": 0, "sha256": None, "mtime_ns": None})
            continue
        before = path.stat()
        digest = _sha256(path)
        after = path.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise GammaSnapshotError(f"source component changed while hashing: {name}")
        components.append({
            "name": name,
            "bytes": after.st_size,
            "sha256": digest,
            "mtime_ns": after.st_mtime_ns,
        })
    return components


def _atomic_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=path.parent,
            prefix=f".{path.name}.", suffix=".tmp", delete=False,
        ) as handle:
            temporary = Path(handle.name)
            json.dump(payload, handle, sort_keys=True, indent=2, allow_nan=False)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def export_gamma_snapshot(
    source_database: str | Path,
    snapshot_path: str | Path,
    manifest_path: str | Path,
) -> dict:
    """Back up a quiescent source DB through SQLite's backup API and verify it.

    The source is opened read-only. SQLite's backup API reads the consistent
    database view, including committed WAL content, without copying ephemeral
    -wal/-shm files. The source sidecar sizes are sampled before and after;
    any concurrent source change aborts publication.
    """
    source = Path(source_database).resolve()
    snapshot = Path(snapshot_path).resolve()
    manifest = Path(manifest_path).resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Gamma source database does not exist: {source}")
    if source == snapshot or source == manifest or snapshot == manifest:
        raise GammaSnapshotError("source, snapshot and manifest paths must be distinct")

    snapshot.parent.mkdir(parents=True, exist_ok=True)
    manifest.parent.mkdir(parents=True, exist_ok=True)
    if snapshot.exists() or manifest.exists():
        raise GammaSnapshotError("snapshot and manifest destinations must not already exist")
    fd, temp_name = tempfile.mkstemp(prefix=f".{snapshot.name}.", suffix=".tmp", dir=snapshot.parent)
    os.close(fd)
    temporary = Path(temp_name)
    published = False
    started = datetime.now(timezone.utc)
    try:
        source_uri = "file:" + quote(source.as_posix(), safe="/:") + "?mode=ro"
        with closing(sqlite3.connect(source_uri, uri=True, timeout=30)) as src:
            src.execute("PRAGMA query_only=ON")
            before = _sidecar_sizes(source)
            metadata_before = _sidecar_metadata(source)
            with closing(sqlite3.connect(temporary, timeout=30)) as dst:
                src.backup(dst, pages=2048, sleep=0.05)
                integrity = [row[0] for row in dst.execute("PRAGMA integrity_check")]
                foreign_key_violations = [tuple(row) for row in dst.execute("PRAGMA foreign_key_check")]
                page_count = dst.execute("PRAGMA page_count").fetchone()[0]
                page_size = dst.execute("PRAGMA page_size").fetchone()[0]
                schema_version = dst.execute("PRAGMA schema_version").fetchone()[0]
                sqlite_version = sqlite3.sqlite_version
                dst.commit()
                destination_journal_mode = dst.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
                if destination_journal_mode.lower() != "delete":
                    raise GammaSnapshotError(
                        f"snapshot journal mode did not become DELETE: {destination_journal_mode}"
                    )

        snapshot_sidecars = _sidecar_sizes(snapshot)
        if snapshot_sidecars["-wal"] is not None or snapshot_sidecars["-shm"] is not None:
            raise GammaSnapshotError(
                f"standalone snapshot retained WAL/SHM sidecars: {snapshot_sidecars}"
            )
        after = _sidecar_sizes(source)
        metadata_after = _sidecar_metadata(source)
        if before != after or metadata_before != metadata_after:
            raise GammaSnapshotError(
                "source database or WAL/SHM sidecars changed during backup: "
                f"sizes_before={before}, sizes_after={after}, "
                f"metadata_before={metadata_before}, metadata_after={metadata_after}"
            )
        source_components = _source_component_manifest(source)
        hashed_sizes = {
            item["name"]: item["bytes"] for item in source_components
        }
        expected_sizes = {
            source.name: after["database"] or 0,
            source.name + "-wal": after["-wal"] or 0,
            source.name + "-shm": after["-shm"] or 0,
        }
        if hashed_sizes != expected_sizes:
            raise GammaSnapshotError(
                f"source components changed between size sampling and hashing: "
                f"expected={expected_sizes}, hashed={hashed_sizes}"
            )
        if integrity != ["ok"]:
            raise GammaSnapshotError(f"snapshot integrity_check failed: {integrity[:10]}")
        if foreign_key_violations:
            raise GammaSnapshotError(
                f"snapshot foreign_key_check found {len(foreign_key_violations)} violations"
            )
        with temporary.open("rb+") as handle:
            os.fsync(handle.fileno())
        snapshot_sha256 = _sha256(temporary)
        snapshot_bytes = temporary.stat().st_size
        os.replace(temporary, snapshot)
        published = True
        completed = datetime.now(timezone.utc)
        payload = {
            "schema_version": 1,
            "kind": "sqlite-backup-api-snapshot",
            "source_database": source.name,
            "source_sidecar_sizes_before": before,
            "source_sidecar_sizes_after": after,
            "source_components": source_components,
            "source_total_bytes": sum(item["bytes"] for item in source_components),
            "snapshot_file": snapshot.name,
            "snapshot_bytes": snapshot_bytes,
            "snapshot_sha256": snapshot_sha256,
            "snapshot_created_at": completed.isoformat(),
            "backup_started_at": started.isoformat(),
            "backup_duration_ms": round((completed - started).total_seconds() * 1000, 3),
            "sqlite_version": sqlite_version,
            "page_count": page_count,
            "page_size": page_size,
            "schema_version": schema_version,
            "snapshot_journal_mode": destination_journal_mode,
            "snapshot_sidecar_sizes": snapshot_sidecars,
            "integrity_check": integrity,
            "foreign_key_violation_count": len(foreign_key_violations),
            "source_changed_during_backup": False,
            "catalogue_acceptance": "NOT_ESTABLISHED_BY_SNAPSHOT_EXPORT",
        }
        _atomic_json(manifest, payload)
        return payload
    except Exception:
        if published:
            snapshot.unlink(missing_ok=True)
        temporary.unlink(missing_ok=True)
        raise
    finally:
        temporary.unlink(missing_ok=True)
