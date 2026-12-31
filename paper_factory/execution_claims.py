"""Durable, single-flight execution claims for repository task orchestration.

This module persists claims only. It never launches agents, processes, workflows,
market requests, paper orders, or external automation.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import os
import re
from pathlib import Path
import sqlite3
import uuid
from typing import Any, Mapping

from .project_registry import validate_registry
from .project_registry_store import ProjectRegistryStore, registry_version


class ExecutionClaimError(RuntimeError):
    """Base class for execution-claim failures."""


class ClaimConflictError(ExecutionClaimError):
    """A task or execution slot is already claimed, or the registry is stale."""


class ClaimOperationConflictError(ExecutionClaimError):
    """An operation ID was reused with a different payload."""


class ClaimTransitionError(ExecutionClaimError):
    """The requested execution transition is invalid."""


@dataclass(frozen=True)
class ExecutionRecord:
    execution_id: str
    project_id: str
    owner_role: str
    status: str
    started_at_utc: str
    lease_expires_at_utc: str
    last_heartbeat_at_utc: str
    completed_at_utc: str | None
    recovered_from_execution_id: str | None
    evidence_refs: tuple[str, ...]

    def __post_init__(self) -> None:
        """Fail closed when persisted execution evidence is malformed or corrupted."""
        try:
            for name in ("execution_id", "project_id", "owner_role"):
                _require_text(getattr(self, name), name, non_empty=True)
            if self.recovered_from_execution_id is not None:
                _require_text(
                    self.recovered_from_execution_id,
                    "recovered_from_execution_id",
                    non_empty=True,
                )
        except ValueError:
            raise ExecutionClaimError(
                "execution record identifiers are invalid"
            ) from None
        if type(self.status) is not str or self.status not in {
            "ACTIVE", "COMPLETED", "FAILED", "BLOCKED", "EXPIRED"
        }:
            raise ExecutionClaimError("execution record status is invalid")
        try:
            started = _timestamp(self.started_at_utc, "started_at_utc")
            expires = _timestamp(self.lease_expires_at_utc, "lease_expires_at_utc")
            heartbeat = _timestamp(
                self.last_heartbeat_at_utc, "last_heartbeat_at_utc"
            )
            completed = (
                None if self.completed_at_utc is None
                else _timestamp(self.completed_at_utc, "completed_at_utc")
            )
        except (TypeError, ValueError, OverflowError):
            raise ExecutionClaimError(
                "execution record timestamps are invalid"
            ) from None
        if not started <= heartbeat < expires:
            raise ExecutionClaimError(
                "execution record start, heartbeat and lease timestamps are inconsistent"
            )
        if (self.status == "ACTIVE") != (completed is None):
            raise ExecutionClaimError(
                "execution record terminal status and completion timestamp are inconsistent"
            )
        if completed is not None:
            if completed < heartbeat:
                raise ExecutionClaimError(
                    "execution record completion precedes its last heartbeat"
                )
            if self.status == "EXPIRED":
                if completed < expires:
                    raise ExecutionClaimError(
                        "expired execution completion precedes lease expiry"
                    )
            elif completed >= expires:
                raise ExecutionClaimError(
                    "terminal execution completion must precede lease expiry"
                )
        if self.recovered_from_execution_id is not None:
            if self.recovered_from_execution_id == self.execution_id:
                raise ExecutionClaimError(
                    "execution record cannot recover from itself"
                )
        if type(self.evidence_refs) is not tuple or any(
            type(item) is not str or not item.strip()
            for item in self.evidence_refs
        ):
            raise ExecutionClaimError(
                "execution record evidence references must be a tuple of non-empty strings"
            )
        if len(set(self.evidence_refs)) != len(self.evidence_refs):
            raise ExecutionClaimError(
                "execution record evidence references must be unique"
            )
        if self.status == "ACTIVE" and self.evidence_refs:
            raise ExecutionClaimError(
                "active execution record cannot contain terminal evidence references"
            )
        if self.status == "COMPLETED" and not self.evidence_refs:
            raise ExecutionClaimError(
                "completed execution record requires evidence references"
            )


def _require_text(value: Any, field: str, *, non_empty: bool = False) -> str:
    """Reject caller-controlled str subclasses before invoking string methods."""
    if type(value) is not str or (non_empty and not value.strip()):
        qualifier = "a non-empty built-in string" if non_empty else "a built-in string"
        raise ValueError(f"{field} must be {qualifier}")
    return value


_RFC3339_UTC_TIMESTAMP_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z"
)


def _timestamp(value: str, field: str) -> datetime:
    if type(value) is not str or _RFC3339_UTC_TIMESTAMP_RE.fullmatch(value) is None:
        raise ValueError(
            f"{field} must be an RFC3339 UTC timestamp with seconds and a Z suffix"
        )
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise ValueError(f"{field} must be a valid RFC 3339 timestamp") from exc
    if parsed.utcoffset() != timedelta(0):
        raise ValueError(f"{field} must be normalized to UTC")
    return parsed


def _format(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class ExecutionLedger:
    """SQLite ledger with one global active claim by default and append-only events.

    Every public mutation is transactional and has an idempotent operation ID.
    Registry selection remains read-only; callers must pass the exact validated
    registry snapshot/version when claiming a task.
    """

    SCHEMA_VERSION = 1
    ACTIVE = "ACTIVE"
    TERMINAL = frozenset({"COMPLETED", "FAILED", "BLOCKED", "EXPIRED"})

    def __init__(
        self,
        database_path: str | os.PathLike[str],
        *,
        timeout_seconds: float = 30.0,
        max_active_tasks: int = 1,
    ) -> None:
        if (
            type(timeout_seconds) not in (int, float)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a finite positive number")
        if type(max_active_tasks) is not int or max_active_tasks < 1:
            raise ValueError("max_active_tasks must be a positive integer")
        self.max_active_tasks = max_active_tasks
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.timeout_seconds = timeout_seconds
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path, timeout=self.timeout_seconds, isolation_level=None
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = %d" % int(self.timeout_seconds * 1000))
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    @staticmethod
    def _preflight_ledger_tables(connection: sqlite3.Connection) -> None:
        """Reject malformed existing ledger tables before changing shared WAL mode."""
        expected = {
            "executions": """CREATE TABLE executions (
                execution_id TEXT PRIMARY KEY,
                project_id TEXT NOT NULL,
                owner_role TEXT NOT NULL,
                status TEXT NOT NULL CHECK (status IN
                    ('ACTIVE','COMPLETED','FAILED','BLOCKED','EXPIRED')),
                started_at_utc TEXT NOT NULL,
                lease_expires_at_utc TEXT NOT NULL,
                last_heartbeat_at_utc TEXT NOT NULL,
                completed_at_utc TEXT,
                recovered_from_execution_id TEXT REFERENCES executions(execution_id),
                evidence_refs_json TEXT NOT NULL
            )""",
            "execution_config": """CREATE TABLE execution_config (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                max_active_tasks INTEGER NOT NULL CHECK (max_active_tasks >= 1)
            )""",
            "execution_events": """CREATE TABLE execution_events (
                sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                execution_id TEXT NOT NULL REFERENCES executions(execution_id),
                operation_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                occurred_at_utc TEXT NOT NULL,
                payload_json TEXT NOT NULL
            )""",
            "execution_operations": """CREATE TABLE execution_operations (
                operation_id TEXT PRIMARY KEY,
                request_hash TEXT NOT NULL CHECK(length(request_hash) = 64),
                execution_id TEXT NOT NULL REFERENCES executions(execution_id),
                result_json TEXT NOT NULL
            )""",
        }
        for name, definition in expected.items():
            row = connection.execute(
                "SELECT type, sql FROM sqlite_master WHERE name = ? COLLATE NOCASE",
                (name,),
            ).fetchone()
            if row is None:
                # Missing tables are created by the normal transactional bootstrap.
                continue
            actual_sql = " ".join((row["sql"] or "").split()).casefold()
            expected_sql = " ".join(definition.split()).casefold()
            if row["type"] != "table" or actual_sql != expected_sql:
                raise ExecutionClaimError(
                    f"execution-ledger table is invalid: {name}"
                )

    @staticmethod
    def _preflight_protection_triggers(connection: sqlite3.Connection) -> None:
        """Reject same-name triggers that no longer enforce immutable history."""
        expected = {
            "execution_events_no_update": (
                "execution_events",
                "CREATE TRIGGER execution_events_no_update BEFORE UPDATE ON execution_events "
                "BEGIN SELECT RAISE(ABORT, 'execution events are append-only'); END",
            ),
            "execution_events_no_delete": (
                "execution_events",
                "CREATE TRIGGER execution_events_no_delete BEFORE DELETE ON execution_events "
                "BEGIN SELECT RAISE(ABORT, 'execution events are append-only'); END",
            ),
            "execution_operations_no_update": (
                "execution_operations",
                "CREATE TRIGGER execution_operations_no_update BEFORE UPDATE ON execution_operations "
                "BEGIN SELECT RAISE(ABORT, 'execution operation receipts are immutable'); END",
            ),
            "execution_operations_no_delete": (
                "execution_operations",
                "CREATE TRIGGER execution_operations_no_delete BEFORE DELETE ON execution_operations "
                "BEGIN SELECT RAISE(ABORT, 'execution operation receipts are immutable'); END",
            ),
        }
        for name, (table_name, definition) in expected.items():
            rows = connection.execute(
                "SELECT name, tbl_name, sql FROM sqlite_master "
                "WHERE type = 'trigger' AND name = ? COLLATE NOCASE",
                (name,),
            ).fetchall()
            if len(rows) > 1:
                raise ExecutionClaimError(
                    f"execution-ledger protection trigger is ambiguous: {name}"
                )
            if not rows:
                # Missing guards are installed by the normal bootstrap below.
                continue
            row = rows[0]
            actual_sql = " ".join((row["sql"] or "").split()).casefold()
            expected_sql = " ".join(definition.split()).casefold()
            if (
                row["tbl_name"].casefold() != table_name.casefold()
                or actual_sql != expected_sql
            ):
                raise ExecutionClaimError(
                    f"execution-ledger protection trigger is invalid: {name}"
                )

        # IF NOT EXISTS only protects the four named guards above. An additional
        # trigger can still run arbitrary writes during ledger mutations (including
        # forged event/receipt insertion), so the owned tables must have an exact
        # trigger inventory before the shared database is switched to WAL.
        expected_names = {name.casefold() for name in expected}
        unexpected = connection.execute(
            """
            SELECT name, tbl_name FROM sqlite_master
            WHERE type = 'trigger'
              AND tbl_name COLLATE NOCASE IN (
                  'execution_meta', 'executions', 'execution_config',
                  'execution_events', 'execution_operations'
              )
            """
        ).fetchall()
        for row in unexpected:
            if row["name"].casefold() not in expected_names:
                raise ExecutionClaimError(
                    f"unexpected execution-ledger trigger: {row['name']}"
                )

    @staticmethod
    def _preflight_active_execution_index(connection: sqlite3.Connection) -> None:
        """Reject a same-name index that no longer enforces one active execution."""
        name = "one_active_execution_per_project"
        rows = connection.execute(
            "SELECT name, tbl_name, sql FROM sqlite_master "
            "WHERE type = 'index' AND name = ? COLLATE NOCASE",
            (name,),
        ).fetchall()
        if len(rows) > 1:
            raise ExecutionClaimError(
                f"execution-ledger protection index is ambiguous: {name}"
            )
        if not rows:
            # Missing indexes are restored by the normal bootstrap below.
            return
        row = rows[0]
        actual_sql = " ".join((row["sql"] or "").split()).casefold()
        expected_sql = (
            "create unique index one_active_execution_per_project "
            "on executions(project_id) where status = 'active'"
        )
        if (
            row["tbl_name"].casefold() != "executions"
            or actual_sql != expected_sql
        ):
            raise ExecutionClaimError(
                f"execution-ledger protection index is invalid: {name}"
            )

    @staticmethod
    def _preflight_execution_origin_index(connection: sqlite3.Connection) -> None:
        """Require one immutable CLAIMED or RECOVERED origin per execution."""
        table = connection.execute(
            "SELECT type FROM sqlite_master WHERE name = 'execution_events' COLLATE NOCASE"
        ).fetchone()
        if table is None:
            # First-time bootstrap creates the event table and its index below.
            return
        duplicate = connection.execute(
            """
            SELECT execution_id FROM execution_events
            WHERE event_type IN ('CLAIMED', 'RECOVERED')
            GROUP BY execution_id HAVING COUNT(*) > 1 LIMIT 1
            """
        ).fetchone()
        if duplicate is not None:
            raise ExecutionClaimError(
                "execution ledger contains multiple origin events"
            )

        name = "one_execution_origin_event"
        rows = connection.execute(
            "SELECT tbl_name, sql FROM sqlite_master "
            "WHERE type = 'index' AND name = ? COLLATE NOCASE",
            (name,),
        ).fetchall()
        if len(rows) > 1:
            raise ExecutionClaimError(
                f"execution-ledger protection index is ambiguous: {name}"
            )
        if not rows:
            # Missing indexes are restored by the normal bootstrap below.
            return
        row = rows[0]
        actual_sql = " ".join((row["sql"] or "").split()).casefold()
        expected_sql = (
            "create unique index one_execution_origin_event "
            "on execution_events(execution_id) "
            "where event_type in ('claimed', 'recovered')"
        )
        if row["tbl_name"].casefold() != "execution_events" or actual_sql != expected_sql:
            raise ExecutionClaimError(
                f"execution-ledger protection index is invalid: {name}"
            )

    @staticmethod
    def _preflight_event_lookup_indexes(connection: sqlite3.Connection) -> None:
        """Reject replaced lookup indexes that would restore unbounded history scans."""
        expected = {
            "execution_events_by_execution_sequence": (
                "execution_events",
                "CREATE INDEX execution_events_by_execution_sequence "
                "ON execution_events(execution_id, sequence)",
            ),
            "execution_events_by_execution_type_sequence": (
                "execution_events",
                "CREATE INDEX execution_events_by_execution_type_sequence "
                "ON execution_events(execution_id, event_type, sequence)",
            ),
            "execution_events_by_execution_operation_type": (
                "execution_events",
                "CREATE INDEX execution_events_by_execution_operation_type "
                "ON execution_events(execution_id, operation_id, event_type)",
            ),
        }
        for name, (table_name, definition) in expected.items():
            rows = connection.execute(
                "SELECT tbl_name, sql FROM sqlite_master "
                "WHERE type = 'index' AND name = ? COLLATE NOCASE",
                (name,),
            ).fetchall()
            if len(rows) > 1:
                raise ExecutionClaimError(
                    f"execution-ledger lookup index is ambiguous: {name}"
                )
            if not rows:
                # Missing indexes are recreated by the normal bootstrap below.
                continue
            row = rows[0]
            actual_sql = " ".join((row["sql"] or "").split()).casefold()
            expected_sql = " ".join(definition.split()).casefold()
            if (
                row["tbl_name"].casefold() != table_name.casefold()
                or actual_sql != expected_sql
            ):
                raise ExecutionClaimError(
                    f"execution-ledger lookup index is invalid: {name}"
                )

    @staticmethod
    def _preflight_execution_metadata(connection: sqlite3.Connection) -> None:
        """Reject a malformed existing metadata table before ledger initialization."""
        metadata_object = connection.execute(
            "SELECT type FROM sqlite_master WHERE name = 'execution_meta' COLLATE NOCASE"
        ).fetchone()
        if metadata_object is not None:
            if metadata_object["type"] != "table":
                raise ExecutionClaimError(
                    "execution-ledger metadata object is not a table"
                )
            metadata_info = {
                row["name"]: row
                for row in connection.execute("PRAGMA table_info(execution_meta)")
            }
            metadata_definition = connection.execute(
                "SELECT sql FROM sqlite_master "
                "WHERE type = 'table' AND name = 'execution_meta' COLLATE NOCASE"
            ).fetchone()
            singleton_column = metadata_info.get("singleton")
            version_column = metadata_info.get("schema_version")
            if (
                set(metadata_info) != {"singleton", "schema_version"}
                or singleton_column is None
                or singleton_column["type"].upper() != "INTEGER"
                or singleton_column["pk"] != 1
                or metadata_definition is None
                or type(metadata_definition["sql"]) is not str
                or re.fullmatch(
                    r"\s*CREATE\s+TABLE\s+execution_meta\s*\(\s*singleton\s+INTEGER\s+PRIMARY\s+KEY\s+CHECK\s*\(\s*singleton\s*=\s*1\s*\)\s*,\s*schema_version\s+INTEGER\s+NOT\s+NULL\s*\)\s*",
                    metadata_definition["sql"],
                    re.IGNORECASE,
                ) is None
                or version_column is None
                or version_column["type"].upper() != "INTEGER"
                or version_column["notnull"] != 1
                or version_column["pk"] != 0
            ):
                raise ExecutionClaimError(
                    "execution-ledger metadata schema is incomplete or invalid"
                )
            metadata_rows = connection.execute(
                "SELECT singleton, schema_version FROM execution_meta"
            ).fetchall()
            if len(metadata_rows) > 1 or any(
                row["singleton"] != 1 for row in metadata_rows
            ):
                raise ExecutionClaimError(
                    "execution-ledger metadata rows are invalid"
                )
            existing_meta = metadata_rows[0] if metadata_rows else None
            if (
                existing_meta is not None
                and existing_meta["schema_version"] != ExecutionLedger.SCHEMA_VERSION
            ):
                raise ExecutionClaimError(
                    "unsupported execution-ledger schema version: "
                    f"{existing_meta['schema_version']}"
                )

    @staticmethod
    def _enable_wal(connection: sqlite3.Connection) -> None:
        mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if type(mode) is not str or mode.lower() != "wal":
            raise ExecutionClaimError(
                "execution-ledger SQLite WAL mode could not be enabled"
            )

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            # Choose EXCLUSIVE before any schema read. If concurrent first-time
            # initializers both preflight first, they can deadlock upgrading
            # shared read locks; acquiring the exclusive transaction first
            # serializes them through SQLite's configured busy timeout.
            locking_mode = connection.execute(
                "PRAGMA locking_mode = EXCLUSIVE"
            ).fetchone()[0]
            if type(locking_mode) is not str or locking_mode.lower() != "exclusive":
                raise ExecutionClaimError(
                    "execution-ledger exclusive initialization lock unavailable"
                )
            connection.execute("BEGIN EXCLUSIVE")
            # All owned-schema, trigger, index and foreign-key checks now run
            # under the exclusive lock, before any journal-mode mutation.
            self._preflight_execution_metadata(connection)
            self._preflight_ledger_tables(connection)
            self._preflight_protection_triggers(connection)
            self._preflight_active_execution_index(connection)
            self._preflight_event_lookup_indexes(connection)
            self._preflight_execution_origin_index(connection)
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ExecutionClaimError(
                    "execution ledger SQLite foreign-key check failed"
                )
            # EXCLUSIVE locking mode retains the file lock across COMMIT, closing
            # the otherwise writable gap before the journal-mode transition.
            connection.commit()
            self._enable_wal(connection)
            connection.execute("BEGIN IMMEDIATE")

