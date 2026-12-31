"""Read-only attribution of SQLite catalogue storage growth.

This diagnostic measures logical payload bytes, SQLite page allocation, and
database sidecar sizes. It is deliberately separate from ingestion and audit:
it never changes the database and never claims catalogue acceptance.
"""
from __future__ import annotations

import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from typing import Any


class CatalogueStorageReportError(RuntimeError):
    """Raised when a database cannot be inspected without mutation."""


_PAYLOAD_COLUMNS = {
    "gamma_pages": ("raw_json", "receipt_json"),
    "gamma_events": ("raw_json",),
    "gamma_markets": ("raw_json",),
    "gamma_rejected_records": ("raw_json",),
}


def inspect_catalogue_storage(database_path: str | Path) -> dict[str, Any]:
    """Return read-only logical/physical storage measurements for a Gamma DB."""
    path = Path(database_path)
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise CatalogueStorageReportError(
            f"database path is unavailable: {path}"
        ) from exc
    if not resolved.is_file():
        raise CatalogueStorageReportError("database path is not a regular file")

    sidecars = {
        suffix: Path(f"{resolved}{suffix}")
        for suffix in ("-wal", "-shm")
    }
    sidecar_bytes = {
        suffix: (candidate.stat().st_size if candidate.is_file() else 0)
        for suffix, candidate in sidecars.items()
    }
    uri = resolved.as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(
            uri, uri=True, timeout=5, isolation_level=None
        )
        with closing(connection) as db:
            db.execute("PRAGMA query_only = ON")
            db.execute("PRAGMA busy_timeout = 5000")
            journal_mode = str(db.execute("PRAGMA journal_mode").fetchone()[0])
            page_size = int(db.execute("PRAGMA page_size").fetchone()[0])
            page_count = int(db.execute("PRAGMA page_count").fetchone()[0])
            freelist_count = int(db.execute("PRAGMA freelist_count").fetchone()[0])
            user_version = int(db.execute("PRAGMA user_version").fetchone()[0])
            tables = {
                str(row[0])
                for row in db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            required = {"gamma_scans", "gamma_pages", "gamma_events",
                        "gamma_markets", "gamma_rejected_records"}
            missing = sorted(required - tables)
            if missing:
                raise CatalogueStorageReportError(
                    "database is missing required catalogue tables: "
                    + ", ".join(missing)
                )

            logical_bytes: dict[str, dict[str, int]] = {}
            row_counts: dict[str, int] = {}
            for table, columns in _PAYLOAD_COLUMNS.items():
                count = int(db.execute(
                    f"SELECT COUNT(*) FROM {table}"
                ).fetchone()[0])
                row_counts[table] = count
                logical_bytes[table] = {}
                for column in columns:
                    value = db.execute(
                        f"SELECT COALESCE(SUM(length(CAST({column} AS BLOB))), 0) "
                        f"FROM {table}"
                    ).fetchone()[0]
                    logical_bytes[table][column] = int(value or 0)

            physical_bytes: dict[str, int] | None
            dbstat_unavailable_reason: str | None = None
            try:
                physical_bytes = {
                    str(row[0]): int(row[1])
                    for row in db.execute(
                        "SELECT name, SUM(pgsize) FROM dbstat GROUP BY name"
                    )
                }
            except sqlite3.OperationalError as exc:
                physical_bytes = None
                dbstat_unavailable_reason = str(exc)

    except CatalogueStorageReportError:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise CatalogueStorageReportError(
            f"read-only SQLite inspection failed: {exc}"
        ) from exc

    page_payload_bytes = logical_bytes["gamma_pages"]["raw_json"]
    identity_payload_bytes = (
        logical_bytes["gamma_events"]["raw_json"]
        + logical_bytes["gamma_markets"]["raw_json"]
    )
    logical_total = sum(
        sum(columns.values()) for columns in logical_bytes.values()
    )
    return {
        "database": {
            "path": str(resolved),
            "file_bytes": resolved.stat().st_size,
            "wal_bytes": sidecar_bytes["-wal"],
            "shm_bytes": sidecar_bytes["-shm"],
            "journal_mode": journal_mode,
            "page_size": page_size,
            "page_count": page_count,
            "freelist_count": freelist_count,
            "allocated_page_bytes": page_size * page_count,
            "user_version": user_version,
        },
        "tables": {
            table: {
                "rows": row_counts[table],
                "logical_payload_bytes": logical_bytes[table],
            }
            for table in sorted(_PAYLOAD_COLUMNS)
        },
        "payload_attribution": {
            "raw_page_payload_bytes": page_payload_bytes,
            "accepted_identity_payload_bytes": identity_payload_bytes,
            "rejected_payload_bytes": logical_bytes["gamma_rejected_records"]["raw_json"],
            "receipt_payload_bytes": logical_bytes["gamma_pages"]["receipt_json"],
            "logical_payload_bytes_total": logical_total,
            "accepted_identity_to_page_payload_ratio": (
                identity_payload_bytes / page_payload_bytes
                if page_payload_bytes else None
            ),
        },
        "physical_bytes_by_table": physical_bytes,
        "dbstat_unavailable_reason": dbstat_unavailable_reason,
        "sidecars": sidecar_bytes,
        "scope": {
            "read_only": True,
            "catalogue_acceptance_assessed": False,
            "logical_payload_bytes_are_physical_allocation": False,
            "notes": [
                "Payload byte totals measure stored column values, not SQLite page allocation.",
                "dbstat reports allocated table/index pages only when the SQLite build exposes it.",
                "WAL and SHM sizes are filesystem observations at inspection time.",
                "This report does not run integrity, foreign-key, provenance, or completeness audits.",
            ],
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Measure SQLite catalogue payload and sidecar storage without writes."
    )
    parser.add_argument("--database", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        report = inspect_catalogue_storage(args.database)
    except CatalogueStorageReportError as exc:
        parser.exit(2, f"catalogue storage report failed: {exc}\n")
    print(json.dumps(report, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
