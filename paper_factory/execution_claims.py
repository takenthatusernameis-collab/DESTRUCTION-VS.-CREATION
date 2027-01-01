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
from threading import Lock
from typing import Any, Mapping
from .identity_registry import IdentityWeakKeyDictionary, IdentityWeakSet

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
        (
            execution_id,
            project_id,
            owner_role,
            status,
            started_at_utc,
            lease_expires_at_utc,
            last_heartbeat_at_utc,
            completed_at_utc,
            recovered_from_execution_id,
            evidence_refs,
        ) = _trusted_execution_record_fields(self)
        try:
            for name, value in (
                ("execution_id", execution_id),
                ("project_id", project_id),
                ("owner_role", owner_role),
            ):
                _require_text(value, name, non_empty=True)
            if recovered_from_execution_id is not None:
                _require_text(
                    recovered_from_execution_id,
                    "recovered_from_execution_id",
                    non_empty=True,
                )
        except ValueError:
            raise ExecutionClaimError(
                "execution record identifiers are invalid"
            ) from None
        if type(status) is not str or status not in {
            "ACTIVE", "COMPLETED", "FAILED", "BLOCKED", "EXPIRED"
        }:
            raise ExecutionClaimError("execution record status is invalid")
        try:
            started = _timestamp(started_at_utc, "started_at_utc")
            expires = _timestamp(lease_expires_at_utc, "lease_expires_at_utc")
            heartbeat = _timestamp(
                last_heartbeat_at_utc, "last_heartbeat_at_utc"
            )
            completed = (
                None if completed_at_utc is None
                else _timestamp(completed_at_utc, "completed_at_utc")
            )
        except (TypeError, ValueError, OverflowError):
            raise ExecutionClaimError(
                "execution record timestamps are invalid"
            ) from None
        if not started <= heartbeat < expires:
            raise ExecutionClaimError(
                "execution record start, heartbeat and lease timestamps are inconsistent"
            )
        if (status == "ACTIVE") != (completed is None):
            raise ExecutionClaimError(
                "execution record terminal status and completion timestamp are inconsistent"
            )
        if completed is not None:
            if completed < heartbeat:
                raise ExecutionClaimError(
                    "execution record completion precedes its last heartbeat"
                )
            if status == "EXPIRED":
                if completed < expires:
                    raise ExecutionClaimError(
                        "expired execution completion precedes lease expiry"
                    )
            elif completed >= expires:
                raise ExecutionClaimError(
                    "terminal execution completion must precede lease expiry"
                )
        if recovered_from_execution_id is not None:
            if recovered_from_execution_id == execution_id:
                raise ExecutionClaimError(
                    "execution record cannot recover from itself"
                )
        if type(evidence_refs) is not tuple or any(
            type(item) is not str or not item.strip()
            for item in evidence_refs
        ):
            raise ExecutionClaimError(
                "execution record evidence references must be a tuple of non-empty strings"
            )
        if len(set(evidence_refs)) != len(evidence_refs):
            raise ExecutionClaimError(
                "execution record evidence references must be unique"
            )
        if status == "ACTIVE" and evidence_refs:
            raise ExecutionClaimError(
                "active execution record cannot contain terminal evidence references"
            )
        if status == "COMPLETED" and not evidence_refs:
            raise ExecutionClaimError(
                "completed execution record requires evidence references"
            )


def _trusted_execution_record_fields(
    record: ExecutionRecord,
) -> tuple[object, ...]:
    """Snapshot record state without dispatching through a reassigned runtime class.

    ExecutionRecord is intentionally a regular dataclass with an instance dict.
    A concurrent object.__setattr__(record, "__class__", HostileLayout) after an
    exact-type check can otherwise redirect subsequent field reads through a
    hostile __getattribute__. Pin the original class's built-in __dict__
    descriptor and copy its exact dict before validating any field.
    """
    if type(record) is not ExecutionRecord:
        raise ExecutionClaimError(
            "execution record must be an exact ExecutionRecord"
        )
    try:
        state = ExecutionRecord.__dict__["__dict__"].__get__(
            record, ExecutionRecord
        )
    except (AttributeError, TypeError):
        raise ExecutionClaimError(
            "execution record state is unavailable"
        ) from None
    if type(state) is not dict:
        raise ExecutionClaimError("execution record state is invalid")
    snapshot = dict.copy(state)
    names = (
        "execution_id",
        "project_id",
        "owner_role",
        "status",
        "started_at_utc",
        "lease_expires_at_utc",
        "last_heartbeat_at_utc",
        "completed_at_utc",
        "recovered_from_execution_id",
        "evidence_refs",
    )
    try:
        return tuple(dict.__getitem__(snapshot, name) for name in names)
    except KeyError:
        raise ExecutionClaimError(
            "execution record state is incomplete"
        ) from None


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


# Keep constructor-selected identity/configuration outside the instance so
# re-entrant or concurrent __init__ calls cannot redirect an active claim ledger.
_EXECUTION_LEDGER_CONFIGS: IdentityWeakKeyDictionary[object, tuple[Path, float, int]] = IdentityWeakKeyDictionary()
_EXECUTION_LEDGER_INITIALIZING: IdentityWeakSet[object] = IdentityWeakSet()
_EXECUTION_LEDGER_IDENTITY_LOCK = Lock()


class ExecutionLedger:
    """SQLite ledger with one global active claim by default and append-only events.

    Every public mutation is transactional and has an idempotent operation ID.
    Registry selection remains read-only; callers must pass the exact validated
    registry snapshot/version when claiming a task.
    """

    def __init_subclass__(cls, **kwargs: Any) -> None:
        # The public contract is exact-class only; subclasses could replace
        # properties or methods even when base identity reads are guarded.
        raise TypeError("ExecutionLedger does not support subclassing")

    SCHEMA_VERSION = 1
    ACTIVE = "ACTIVE"
    TERMINAL = frozenset({"COMPLETED", "FAILED", "BLOCKED", "EXPIRED"})

    @property
    def database_path(self) -> Path:
        # Enforce the exact-class identity contract before exposing registry state.
        if type(self) is not ExecutionLedger:
            raise TypeError("ExecutionLedger does not support subclassing")
        with _EXECUTION_LEDGER_IDENTITY_LOCK:
            # Recheck after lock acquisition so a waiting lookup cannot expose
            # identity/configuration through a reassigned runtime class.
            if type(self) is not ExecutionLedger:
                raise TypeError("ExecutionLedger does not support subclassing")
            try:
                return _EXECUTION_LEDGER_CONFIGS[self][0]
            except KeyError as exc:
                raise ExecutionClaimError(
                    "execution-ledger storage identity is not initialized"
                ) from exc

    @property
    def timeout_seconds(self) -> float:
        if type(self) is not ExecutionLedger:
            raise TypeError("ExecutionLedger does not support subclassing")
        with _EXECUTION_LEDGER_IDENTITY_LOCK:
            # Recheck after lock acquisition so a waiting lookup cannot expose
            # identity/configuration through a reassigned runtime class.
            if type(self) is not ExecutionLedger:
                raise TypeError("ExecutionLedger does not support subclassing")
            try:
                return _EXECUTION_LEDGER_CONFIGS[self][1]
            except KeyError as exc:
                raise ExecutionClaimError(
                    "execution-ledger storage identity is not initialized"
                ) from exc

    @property
    def max_active_tasks(self) -> int:
        if type(self) is not ExecutionLedger:
            raise TypeError("ExecutionLedger does not support subclassing")
        with _EXECUTION_LEDGER_IDENTITY_LOCK:
            # Recheck after lock acquisition so a waiting lookup cannot expose
            # identity/configuration through a reassigned runtime class.
            if type(self) is not ExecutionLedger:
                raise TypeError("ExecutionLedger does not support subclassing")
            try:
                return _EXECUTION_LEDGER_CONFIGS[self][2]
            except KeyError as exc:
                raise ExecutionClaimError(
                    "execution-ledger storage identity is not initialized"
                ) from exc

    def __init__(
        self,
        database_path: str | os.PathLike[str],
        *,
        timeout_seconds: float = 30.0,
        max_active_tasks: int = 1,
    ) -> None:
        # IdentityWeakKeyDictionary and IdentityWeakSet use object identity only.
        # Keep this ledger's identity registry strictly instance-based.
        if type(self) is not ExecutionLedger:
            raise TypeError("ExecutionLedger does not support subclassing")

        # Validate inert scalar options, then reserve the exact instance before
        # path conversion or filesystem work can execute caller-controlled code.
        if (
            type(timeout_seconds) not in (int, float)
            or not math.isfinite(timeout_seconds)
            or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a finite positive number")
        if type(max_active_tasks) is not int or max_active_tasks < 1:
            raise ValueError("max_active_tasks must be a positive integer")
        with _EXECUTION_LEDGER_IDENTITY_LOCK:
            # Recheck after lock acquisition: __class__ may have changed while
            # this constructor waited, and identity registration is a trust boundary.
            if type(self) is not ExecutionLedger:
                raise TypeError("ExecutionLedger does not support subclassing")
            if self in _EXECUTION_LEDGER_CONFIGS or self in _EXECUTION_LEDGER_INITIALIZING:
                raise ExecutionClaimError(
                    "execution-ledger storage identity is already initialized"
                )
            _EXECUTION_LEDGER_INITIALIZING.add(self)

        try:
            # Custom PathLike.__fspath__ callbacks could re-enter this constructor
            # or redirect storage; accept only inert built-in path representations.
            if type(database_path) not in (str, type(Path())):
                raise TypeError("database_path must be a built-in str or pathlib.Path")
            path = Path(database_path)
            with _EXECUTION_LEDGER_IDENTITY_LOCK:
                _EXECUTION_LEDGER_CONFIGS[self] = (
                    path, float(timeout_seconds), max_active_tasks
                )
            path.parent.mkdir(parents=True, exist_ok=True)
            ExecutionLedger._initialize(self)
        except BaseException:
            with _EXECUTION_LEDGER_IDENTITY_LOCK:
                _EXECUTION_LEDGER_CONFIGS.pop(self, None)
            raise
        finally:
            with _EXECUTION_LEDGER_IDENTITY_LOCK:
                _EXECUTION_LEDGER_INITIALIZING.discard(self)

    def _connect(self) -> sqlite3.Connection:
        database_path = ExecutionLedger.database_path.fget(self)
        timeout_seconds = ExecutionLedger.timeout_seconds.fget(self)
        connection = sqlite3.connect(
            database_path,
            timeout=timeout_seconds,
            isolation_level=None,
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = %d" % int(timeout_seconds * 1000))
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA synchronous = FULL")
            return connection
        except BaseException:
            # sqlite3.connect() has allocated a native handle, but no caller
            # receives it when connection setup fails. Release it here without
            # masking the original setup exception.
            try:
                connection.close()
            except sqlite3.Error:
                pass
            raise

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
        # Read all identity-backed configuration before opening the native handle.
        # If a concurrent class reassignment occurs, the exact-class property
        # rejects it without leaving a connection outside the cleanup block.
        max_active_tasks = ExecutionLedger.max_active_tasks.fget(self)
        connection = ExecutionLedger._connect(self)
        try:
            # Reserve the writer before reading schema. This serializes
            # concurrent initializers without shared-lock upgrade deadlocks.
            connection.execute("BEGIN IMMEDIATE")
            locking_mode = connection.execute(
                "PRAGMA locking_mode = EXCLUSIVE"
            ).fetchone()[0]
            if type(locking_mode) is not str or locking_mode.lower() != "exclusive":
                raise ExecutionClaimError(
                    "execution-ledger exclusive initialization lock unavailable"
                )
            # Validate every owned object and foreign-key invariant while the
            # writer reservation excludes competing schema writers.
            ExecutionLedger._preflight_execution_metadata(connection)
            ExecutionLedger._preflight_ledger_tables(connection)
            ExecutionLedger._preflight_protection_triggers(connection)
            ExecutionLedger._preflight_active_execution_index(connection)
            ExecutionLedger._preflight_event_lookup_indexes(connection)
            ExecutionLedger._preflight_execution_origin_index(connection)
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ExecutionClaimError(
                    "execution ledger SQLite foreign-key check failed"
                )
            journal_mode = connection.execute(
                "PRAGMA journal_mode"
            ).fetchone()[0]
            if type(journal_mode) is not str:
                raise ExecutionClaimError(
                    "execution-ledger SQLite journal mode is invalid"
                )
            if journal_mode.lower() == "wal":
                # In WAL mode BEGIN IMMEDIATE already serializes writers.
                # Keep this same transaction open through bootstrap; journal
                # mode is already correct and no commit-to-WAL gap exists.
                ExecutionLedger._enable_wal(connection)
            else:
                # In rollback-journal mode BEGIN IMMEDIATE holds only RESERVED.
                # Rewriting the existing user_version value (owned by
                # ProjectRegistryStore) is a semantic no-op that forces the
                # EXCLUSIVE lock needed across COMMIT and WAL conversion.
                shared_user_version = connection.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                connection.execute(
                    f"PRAGMA user_version = {shared_user_version}"
                )
                connection.commit()
                ExecutionLedger._enable_wal(connection)
                connection.execute("BEGIN IMMEDIATE")
            # Keep this ledger's schema version separate from PRAGMA user_version,
            # which is owned by ProjectRegistryStore in the shared database.
            connection.execute("""
                CREATE TABLE IF NOT EXISTS execution_meta (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    schema_version INTEGER NOT NULL
                )
            """)
            meta = connection.execute(
                "SELECT schema_version FROM execution_meta WHERE singleton = 1"
            ).fetchone()
            if meta is None:
                connection.execute(
                    "INSERT OR IGNORE INTO execution_meta(singleton, schema_version) VALUES (1, ?)",
                    (ExecutionLedger.SCHEMA_VERSION,),
                )
                meta = connection.execute(
                    "SELECT schema_version FROM execution_meta WHERE singleton = 1"
                ).fetchone()
            if meta is None:
                raise ExecutionClaimError("execution-ledger metadata initialization failed")
            if meta["schema_version"] != ExecutionLedger.SCHEMA_VERSION:
                raise ExecutionClaimError(
                    f"unsupported execution-ledger schema version: {meta['schema_version']}"
                )

            connection.execute("""
                CREATE TABLE IF NOT EXISTS executions (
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
                )
            """)
            connection.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS one_active_execution_per_project
                    ON executions(project_id) WHERE status = 'ACTIVE'
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS execution_config (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    max_active_tasks INTEGER NOT NULL CHECK (max_active_tasks >= 1)
                )
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS execution_events (
                    sequence INTEGER PRIMARY KEY AUTOINCREMENT,
                    execution_id TEXT NOT NULL REFERENCES executions(execution_id),
                    operation_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at_utc TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )
            """)
            # Current-projection validation performs bounded lookups by execution.
            # Without these indexes, latest/predecessor/recovery receipt queries scan
            # the append-only event history on every heartbeat or read.
            connection.execute("""
                CREATE INDEX IF NOT EXISTS execution_events_by_execution_sequence
                    ON execution_events(execution_id, sequence)
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS execution_events_by_execution_type_sequence
                    ON execution_events(execution_id, event_type, sequence)
            """)
            connection.execute("""
                CREATE INDEX IF NOT EXISTS execution_events_by_execution_operation_type
                    ON execution_events(execution_id, operation_id, event_type)
            """)
            connection.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS one_execution_origin_event
                    ON execution_events(execution_id)
                    WHERE event_type IN ('CLAIMED', 'RECOVERED')
            """)
            connection.execute("""
                CREATE TABLE IF NOT EXISTS execution_operations (
                    operation_id TEXT PRIMARY KEY,
                    request_hash TEXT NOT NULL CHECK(length(request_hash) = 64),
                    execution_id TEXT NOT NULL REFERENCES executions(execution_id),
                    result_json TEXT NOT NULL
                )
            """)
            connection.execute("""
                CREATE TRIGGER IF NOT EXISTS execution_events_no_update
                    BEFORE UPDATE ON execution_events
                    BEGIN SELECT RAISE(ABORT, 'execution events are append-only'); END
            """)
            connection.execute("""
                CREATE TRIGGER IF NOT EXISTS execution_events_no_delete
                    BEFORE DELETE ON execution_events
                    BEGIN SELECT RAISE(ABORT, 'execution events are append-only'); END
            """)
            connection.execute("""
                CREATE TRIGGER IF NOT EXISTS execution_operations_no_update
                    BEFORE UPDATE ON execution_operations
                    BEGIN SELECT RAISE(ABORT, 'execution operation receipts are immutable'); END
            """)
            connection.execute("""
                CREATE TRIGGER IF NOT EXISTS execution_operations_no_delete
                    BEFORE DELETE ON execution_operations
                    BEGIN SELECT RAISE(ABORT, 'execution operation receipts are immutable'); END
            """)
            connection.execute(
                "INSERT OR IGNORE INTO execution_config(singleton, max_active_tasks) VALUES (1, ?)",
                (max_active_tasks,),
            )
            configured_limit = connection.execute(
                "SELECT max_active_tasks FROM execution_config WHERE singleton = 1"
            ).fetchone()[0]
            if configured_limit != max_active_tasks:
                raise ExecutionClaimError(
                    f"ledger active-task limit is already configured as {configured_limit}"
                )
            if connection.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ExecutionClaimError("execution ledger SQLite integrity check failed")
            if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise ExecutionClaimError("execution ledger SQLite foreign-key check failed")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _evidence_refs(raw: str) -> tuple[str, ...]:
        try:
            values = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            raise ExecutionClaimError(
                "execution evidence references are invalid JSON"
            ) from None
        if type(values) is not list:
            raise ExecutionClaimError(
                "execution evidence references must be a JSON array"
            )
        try:
            return tuple(values)
        except Exception:
            raise ExecutionClaimError(
                "execution evidence references are invalid"
            ) from None

    @staticmethod
    def _record(row: sqlite3.Row) -> ExecutionRecord:
        return ExecutionRecord(
            execution_id=row["execution_id"],
            project_id=row["project_id"],
            owner_role=row["owner_role"],
            status=row["status"],
            started_at_utc=row["started_at_utc"],
            lease_expires_at_utc=row["lease_expires_at_utc"],
            last_heartbeat_at_utc=row["last_heartbeat_at_utc"],
            completed_at_utc=row["completed_at_utc"],
            recovered_from_execution_id=row["recovered_from_execution_id"],
            evidence_refs=ExecutionLedger._evidence_refs(row["evidence_refs_json"]),
        )

    @staticmethod
    def _record_from_receipt(
        result_json: str, *, expected_execution_id: str | None = None,
    ) -> ExecutionRecord:
        def reject_duplicate_keys(pairs):
            payload = {}
            for key, value in pairs:
                if key in payload:
                    raise ExecutionClaimError(
                        "operation receipt payload contains duplicate JSON keys"
                    )
                payload[key] = value
            return payload

        try:
            row = json.loads(result_json, object_pairs_hook=reject_duplicate_keys)
            if type(row) is not dict:
                raise ExecutionClaimError(
                    "operation receipt payload must be a JSON object"
                )
            # Receipts are written with _json(); requiring the exact canonical
            # representation prevents alternate/ambiguous encodings from
            # crossing the immutable persistence boundary.
            if _json(row) != result_json:
                raise ExecutionClaimError(
                    "operation receipt payload is not canonical JSON"
                )
            evidence_refs = ExecutionLedger._evidence_refs(
                row["evidence_refs_json"]
            )
            record = ExecutionRecord(
                execution_id=row["execution_id"],
                project_id=row["project_id"],
                owner_role=row["owner_role"],
                status=row["status"],
                started_at_utc=row["started_at_utc"],
                lease_expires_at_utc=row["lease_expires_at_utc"],
                last_heartbeat_at_utc=row["last_heartbeat_at_utc"],
                completed_at_utc=row["completed_at_utc"],
                recovered_from_execution_id=row["recovered_from_execution_id"],
                evidence_refs=evidence_refs,
            )
            if (
                expected_execution_id is not None
                and record.execution_id != expected_execution_id
            ):
                raise ExecutionClaimError(
                    "operation receipt execution identity mismatch"
                )
            return record
        except ExecutionClaimError:
            raise
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ExecutionClaimError("operation receipt payload is invalid") from exc

    def _replay_or_conflict(
        self, connection: sqlite3.Connection, operation_id: str, request_hash: str
    ) -> ExecutionRecord | None:
        prior = connection.execute(
            "SELECT request_hash, execution_id, result_json "
            "FROM execution_operations WHERE operation_id = ?",
            (operation_id,),
        ).fetchone()
        if prior is None:
            return None
        if prior["request_hash"] != request_hash:
            raise ClaimOperationConflictError(
                "operation_id was already used with a different request"
            )
        # The receipt's denormalized identity must agree with the FK identity
        # column. Otherwise a corrupted JSON payload could replay a different
        # execution while retaining a valid operation ID and request hash.
        return ExecutionLedger._record_from_receipt(
            prior["result_json"], expected_execution_id=prior["execution_id"]
        )

    @staticmethod
    def _validate_operation(operation_id: str) -> None:
        _require_text(operation_id, "operation_id", non_empty=True)
        if len(operation_id) > 128:
            raise ValueError("operation_id must be non-empty and at most 128 characters")

    @staticmethod
    def _lease_seconds(value: int) -> None:
        if type(value) is not int or not 1 <= value <= 86400:
            raise ValueError("lease_seconds must be an integer from 1 to 86400")

    def _append(
        self, connection: sqlite3.Connection, execution_id: str, operation_id: str,
        event_type: str, at_utc: str, payload: Mapping[str, Any],
    ) -> None:
        connection.execute(
            "INSERT INTO execution_events "
            "(execution_id, operation_id, event_type, occurred_at_utc, payload_json) "
            "VALUES (?, ?, ?, ?, ?)",
            (execution_id, operation_id, event_type, at_utc, _json(dict(payload))),
        )

    def _receipt(
        self, connection: sqlite3.Connection, operation_id: str,
        request_hash: str, execution_id: str,
    ) -> None:
        row = connection.execute(
            "SELECT * FROM executions WHERE execution_id = ?", (execution_id,)
        ).fetchone()
        connection.execute(
            "INSERT INTO execution_operations(operation_id, request_hash, execution_id, result_json) "
            "VALUES (?, ?, ?, ?)",
            (operation_id, request_hash, execution_id, _json(dict(row))),
        )

    def claim(
        self,
        registry: Mapping[str, Any],
        *,
        expected_registry_version: str,
        project_id: str,
        operation_id: str,
        owner_role: str,
        now_utc: str,
        lease_seconds: int = 300,
    ) -> ExecutionRecord:
        """Atomically claim an eligible task against the exact registry snapshot."""
        if type(self) is not ExecutionLedger:
            raise TypeError("ExecutionLedger does not support subclassing")
        ExecutionLedger._validate_operation(operation_id)
        ExecutionLedger._lease_seconds(lease_seconds)
        _require_text(expected_registry_version, "expected_registry_version", non_empty=True)
        _require_text(project_id, "project_id", non_empty=True)
        _require_text(owner_role, "owner_role", non_empty=True)
        now = _timestamp(now_utc, "now_utc")
        validate_registry(registry)
        actual_version = registry_version(registry)
        if expected_registry_version != actual_version:
            raise ClaimConflictError("registry version is stale or does not match supplied snapshot")
        request = {
            "kind": "claim", "registry_version": actual_version, "project_id": project_id,
            "owner_role": owner_role, "now_utc": now_utc,
            "lease_seconds": lease_seconds, "max_active_tasks": ExecutionLedger.max_active_tasks.fget(self),
        }
        request_hash = hashlib.sha256(_json(request).encode("utf-8")).hexdigest()
        execution_id = uuid.uuid4().hex
        expires = _format(now + timedelta(seconds=lease_seconds))
        connection = ExecutionLedger._connect(self)
        try:
            connection.execute("BEGIN IMMEDIATE")
            replay = ExecutionLedger._replay_or_conflict(self, connection, operation_id, request_hash)
            if replay is not None:
                connection.commit()
                return replay
            # The canonical registry tables must share this SQLite database.
            # BEGIN IMMEDIATE serializes this read with registry-store writers,
            # so the version/lifecycle check and claim commit share one lock.
            try:
                current = connection.execute(
                    "SELECT schema_version, payload, version FROM registry_state WHERE singleton = 1"
                ).fetchone()
            except sqlite3.OperationalError as exc:
                raise ClaimConflictError(
                    "execution ledger must share the canonical ProjectRegistryStore database"
                ) from exc
            if current is None or current["schema_version"] != ProjectRegistryStore.SCHEMA_VERSION:
                raise ClaimConflictError("canonical project registry is not initialized")
            current_payload = bytes(current["payload"])
            current_hash = hashlib.sha256(current_payload).hexdigest()
            if current_hash != current["version"] or current_hash != expected_registry_version:
                raise ClaimConflictError("canonical registry version changed before claim")
            try:
                canonical_registry = json.loads(current_payload.decode("utf-8"))
                validate_registry(canonical_registry)
            except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
                raise ClaimConflictError("canonical registry payload is invalid") from exc
            if now < _timestamp(canonical_registry["generated_at_utc"], "generated_at_utc"):
                raise ClaimTransitionError("claim timestamp precedes canonical registry generation")
            projects = {p["project_id"]: p for p in canonical_registry["projects"]}
            project = projects.get(project_id)
            if project is None:
                raise ClaimTransitionError("selected project does not exist")
            if project["status"] not in {"READY", "ACTIVE"}:
                raise ClaimTransitionError("only READY or ACTIVE projects may be claimed")
            if any(projects[d]["status"] != "COMPLETED" for d in project["dependencies"]):
                raise ClaimTransitionError("project dependencies are not all completed")
            active = connection.execute(
                "SELECT COUNT(*) FROM executions WHERE status = 'ACTIVE'"
            ).fetchone()[0]
            if active >= ExecutionLedger.max_active_tasks.fget(self):
                raise ClaimConflictError("global active-task limit has been reached")
            try:
                connection.execute(
                    "INSERT INTO executions VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, NULL, NULL, '[]')",
                    (execution_id, project_id, owner_role, now_utc, expires, now_utc),
                )
            except sqlite3.IntegrityError as exc:
                raise ClaimConflictError("project already has an active execution") from exc
            ExecutionLedger._append(self, connection, execution_id, operation_id, "CLAIMED", now_utc, request)
            ExecutionLedger._receipt(self, connection, operation_id, request_hash, execution_id)
            receipt = connection.execute(
                "SELECT execution_id, result_json FROM execution_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            result_record = ExecutionLedger._record_from_receipt(
                receipt["result_json"], expected_execution_id=receipt["execution_id"]
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return result_record

    def heartbeat(
        self, execution_id: str, *, operation_id: str, now_utc: str,
        lease_seconds: int = 300, progress: str = "",
    ) -> ExecutionRecord:
        if type(self) is not ExecutionLedger:
            raise TypeError("ExecutionLedger does not support subclassing")
        ExecutionLedger._validate_operation(operation_id)
        ExecutionLedger._lease_seconds(lease_seconds)
        _require_text(execution_id, "execution_id", non_empty=True)
        _require_text(progress, "progress")
        now = _timestamp(now_utc, "now_utc")
        request = {"kind": "heartbeat", "execution_id": execution_id,
                   "now_utc": now_utc, "lease_seconds": lease_seconds, "progress": progress}
        return ExecutionLedger._transition(self, 
            execution_id, operation_id, request, now_utc, "HEARTBEAT",
            lambda row: (ExecutionLedger.ACTIVE, _format(now + timedelta(seconds=lease_seconds)), now_utc, None, None),
            require_unexpired=True,
        )

    def finish(
        self, execution_id: str, *, operation_id: str, status: str,
        now_utc: str, evidence_refs: tuple[str, ...] | list[str] = (),
        reason: str = "",
    ) -> ExecutionRecord:
        if type(self) is not ExecutionLedger:
            raise TypeError("ExecutionLedger does not support subclassing")
        ExecutionLedger._validate_operation(operation_id)
        _require_text(execution_id, "execution_id", non_empty=True)
        _require_text(status, "status")
        if status not in {"COMPLETED", "FAILED", "BLOCKED"}:
            raise ValueError("status must be COMPLETED, FAILED or BLOCKED")
        _require_text(reason, "reason")
        if status in {"FAILED", "BLOCKED"} and not reason.strip():
            raise ValueError(f"{status} requires a non-empty reason")
        if type(evidence_refs) not in (tuple, list):
            raise ValueError("evidence_refs must contain non-empty built-in strings")
        # Snapshot caller-owned mutable input once. The request hash/event and
        # the later projection update must describe the same immutable evidence.
        evidence_snapshot = tuple(evidence_refs)
        if not all(
            type(item) is str and item.strip() for item in evidence_snapshot
        ):
            raise ValueError("evidence_refs must contain non-empty built-in strings")
        if status == "COMPLETED" and not evidence_snapshot:
            raise ValueError("COMPLETED requires at least one evidence reference")
        if len(set(evidence_snapshot)) != len(evidence_snapshot):
            raise ValueError("evidence_refs must be unique")
        _timestamp(now_utc, "now_utc")
        request = {"kind": "finish", "execution_id": execution_id, "status": status,
                   "now_utc": now_utc, "evidence_refs": list(evidence_snapshot), "reason": reason}
        return ExecutionLedger._transition(self,
            execution_id, operation_id, request, now_utc, status,
            lambda row: (status, row["lease_expires_at_utc"], row["last_heartbeat_at_utc"],
                         now_utc, _json(list(evidence_snapshot))),
            require_unexpired=True,
        )

    def _transition(
        self, execution_id: str, operation_id: str, request: Mapping[str, Any],
        now_utc: str, event_type: str, values: Any, *, require_unexpired: bool = False,
    ) -> ExecutionRecord:
        if type(self) is not ExecutionLedger:
            raise TypeError("ExecutionLedger does not support subclassing")
        request_hash = hashlib.sha256(_json(dict(request)).encode("utf-8")).hexdigest()
        connection = ExecutionLedger._connect(self)
        try:
            connection.execute("BEGIN IMMEDIATE")
            replay = ExecutionLedger._replay_or_conflict(self, connection, operation_id, request_hash)
            if replay is not None:
                connection.commit()
                return replay
            row = connection.execute(
                "SELECT * FROM executions WHERE execution_id = ?", (execution_id,)
            ).fetchone()
            if row is None:
                raise KeyError(execution_id)
            ExecutionLedger._validated_current_record(self, connection, row)
            if row["status"] != ExecutionLedger.ACTIVE:
                raise ClaimTransitionError("only ACTIVE executions may transition")
            now = _timestamp(now_utc, "now_utc")
            if require_unexpired and now >= _timestamp(row["lease_expires_at_utc"], "lease_expires_at_utc"):
                raise ClaimTransitionError("expired lease must be recovered, not completed")
            status, expires, heartbeat, completed, evidence = values(row)
            if now < _timestamp(row["started_at_utc"], "started_at_utc"):
                raise ClaimTransitionError("transition timestamp precedes execution start")
            if now < _timestamp(row["last_heartbeat_at_utc"], "last_heartbeat_at_utc"):
                raise ClaimTransitionError("transition timestamp cannot precede the last heartbeat")
            connection.execute(
                "UPDATE executions SET status=?, lease_expires_at_utc=?, "
                "last_heartbeat_at_utc=?, completed_at_utc=?, evidence_refs_json=? "
                "WHERE execution_id=?",
                (status, expires, heartbeat, completed, evidence or row["evidence_refs_json"], execution_id),
            )
            ExecutionLedger._append(self, connection, execution_id, operation_id, event_type, now_utc, request)
            ExecutionLedger._receipt(self, connection, operation_id, request_hash, execution_id)
            receipt = connection.execute(
                "SELECT execution_id, result_json FROM execution_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            result_record = ExecutionLedger._record_from_receipt(
                receipt["result_json"], expected_execution_id=receipt["execution_id"]
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return result_record

    def recover(
        self, execution_id: str, *, operation_id: str, owner_role: str,
        now_utc: str, lease_seconds: int = 300, reason: str,
    ) -> ExecutionRecord:
        """Expire an overdue attempt and create a linked new attempt atomically."""
        if type(self) is not ExecutionLedger:
            raise TypeError("ExecutionLedger does not support subclassing")
        ExecutionLedger._validate_operation(operation_id)
        ExecutionLedger._lease_seconds(lease_seconds)
        _require_text(execution_id, "execution_id", non_empty=True)
        _require_text(owner_role, "owner_role", non_empty=True)
        _require_text(reason, "recovery reason", non_empty=True)
        now = _timestamp(now_utc, "now_utc")
        request = {"kind": "recover", "execution_id": execution_id, "owner_role": owner_role,
                   "now_utc": now_utc, "lease_seconds": lease_seconds, "reason": reason}
        request_hash = hashlib.sha256(_json(request).encode("utf-8")).hexdigest()
        new_id = uuid.uuid4().hex
        connection = ExecutionLedger._connect(self)
        try:
            connection.execute("BEGIN IMMEDIATE")
            replay = ExecutionLedger._replay_or_conflict(self, connection, operation_id, request_hash)
            if replay is not None:
                connection.commit()
                return replay
            old = connection.execute(
                "SELECT * FROM executions WHERE execution_id = ?", (execution_id,)
            ).fetchone()
            if old is None:
                raise KeyError(execution_id)
            ExecutionLedger._validated_current_record(self, connection, old)
            if old["status"] != ExecutionLedger.ACTIVE:
                raise ClaimTransitionError("only an ACTIVE execution can be recovered")
            if now < _timestamp(old["lease_expires_at_utc"], "lease_expires_at_utc"):
                raise ClaimTransitionError("lease has not expired")

            # Recovery creates a new attempt, so it must revalidate the task
            # against the current canonical registry under this same writer
            # lock. A project may have become BLOCKED (or lost a completed
            # dependency) after the original claim was issued.
            try:
                current = connection.execute(
                    "SELECT schema_version, payload, version FROM registry_state WHERE singleton = 1"
                ).fetchone()
            except sqlite3.OperationalError as exc:
                raise ClaimConflictError(
                    "execution ledger must share the canonical ProjectRegistryStore database"
                ) from exc
            if current is None or current["schema_version"] != ProjectRegistryStore.SCHEMA_VERSION:
                raise ClaimConflictError("canonical project registry is not initialized")
            current_payload = bytes(current["payload"])
            current_hash = hashlib.sha256(current_payload).hexdigest()
            if current_hash != current["version"]:
                raise ClaimConflictError("canonical registry version/hash mismatch")
            try:
                canonical_registry = json.loads(current_payload.decode("utf-8"))
                validate_registry(canonical_registry)
            except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
                raise ClaimConflictError("canonical registry payload is invalid") from exc
            if now < _timestamp(canonical_registry["generated_at_utc"], "generated_at_utc"):
                raise ClaimTransitionError(
                    "recovery timestamp precedes canonical registry generation"
                )
            projects = {p["project_id"]: p for p in canonical_registry["projects"]}
            project = projects.get(old["project_id"])
            if project is None:
                raise ClaimTransitionError("recovered project no longer exists")
            if project["status"] not in {"READY", "ACTIVE"}:
                raise ClaimTransitionError("recovered project is no longer eligible")
            if any(projects[d]["status"] != "COMPLETED" for d in project["dependencies"]):
                raise ClaimTransitionError("recovered project dependencies are not all completed")

            connection.execute(
                "UPDATE executions SET status='EXPIRED', completed_at_utc=? WHERE execution_id=?",
                (now_utc, execution_id),
            )
            ExecutionLedger._append(self, connection, execution_id, operation_id, "EXPIRED_FOR_RECOVERY",
                         now_utc, {"reason": reason, "recovered_as": new_id})
            expires = _format(now + timedelta(seconds=lease_seconds))
            connection.execute(
                "INSERT INTO executions VALUES (?, ?, ?, 'ACTIVE', ?, ?, ?, NULL, ?, '[]')",
                (new_id, old["project_id"], owner_role, now_utc, expires, now_utc, execution_id),
            )
            ExecutionLedger._append(self, 
                connection, new_id, operation_id, "RECOVERED", now_utc,
                {
                    "reason": reason,
                    "recovered_from": execution_id,
                    "lease_seconds": lease_seconds,
                },
            )
            ExecutionLedger._receipt(self, connection, operation_id, request_hash, new_id)
            receipt = connection.execute(
                "SELECT execution_id, result_json FROM execution_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            result_record = ExecutionLedger._record_from_receipt(
                receipt["result_json"], expected_execution_id=receipt["execution_id"]
            )
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        return result_record

    def _validate_recovery_origin(
        self, connection: sqlite3.Connection, record: ExecutionRecord
    ) -> None:
        """Validate a recovered execution's original event/receipt pair."""
        if record.recovered_from_execution_id is None:
            return
        recovery = connection.execute(
            "SELECT sequence, operation_id, event_type, occurred_at_utc, payload_json "
            "FROM execution_events WHERE execution_id = ? AND event_type = 'RECOVERED' "
            "ORDER BY sequence LIMIT 1",
            (record.execution_id,),
        ).fetchone()
        if recovery is None:
            raise ExecutionClaimError(
                "recovered execution has no immutable recovery event"
            )
        preceding_event = connection.execute(
            "SELECT 1 FROM execution_events "
            "WHERE execution_id = ? AND sequence < ? LIMIT 1",
            (record.execution_id, recovery["sequence"]),
        ).fetchone()
        if preceding_event is not None:
            raise ExecutionClaimError(
                "recovered execution has events before its recovery origin"
            )
        recovery_payload = ExecutionLedger._validated_event_payload(
            recovery, record.execution_id
        )
        ExecutionLedger._validate_event_receipt_binding(
            connection, recovery, record.execution_id, recovery_payload
        )

    def _validated_current_record(
        self, connection: sqlite3.Connection, row: sqlite3.Row
    ) -> ExecutionRecord:
        """Bind the mutable execution projection to its immutable event/receipt tail."""
        record = ExecutionLedger._record(row)
        latest = connection.execute(
            "SELECT sequence, operation_id, event_type, occurred_at_utc, payload_json "
            "FROM execution_events WHERE execution_id = ? ORDER BY sequence DESC LIMIT 1",
            (record.execution_id,),
        ).fetchone()
        if latest is None:
            raise ExecutionClaimError("execution record has no immutable event history")
        payload = ExecutionLedger._validated_event_payload(latest, record.execution_id)
        event_type = latest["event_type"]
        event_time = latest["occurred_at_utc"]

        if event_type == "EXPIRED_FOR_RECOVERY":
            # Recovery's idempotency receipt belongs to the replacement attempt.
            # Bind the expired row to its preceding receipt, then verify the paired
            # RECOVERED event and receipt before accepting this derived terminal state.
            previous = connection.execute(
                "SELECT sequence, operation_id, event_type, occurred_at_utc, payload_json "
                "FROM execution_events WHERE execution_id = ? AND sequence < ? "
                "ORDER BY sequence DESC LIMIT 1",
                (record.execution_id, latest["sequence"]),
            ).fetchone()
            if previous is None:
                raise ExecutionClaimError("recovered execution has no prior event receipt")
            previous_payload = ExecutionLedger._validated_event_payload(
                previous, record.execution_id
            )
            ExecutionLedger._validate_event_receipt_binding(
                connection, previous, record.execution_id, previous_payload
            )
            prior_receipt = connection.execute(
                "SELECT execution_id, result_json FROM execution_operations WHERE operation_id = ?",
                (previous["operation_id"],),
            ).fetchone()
            if prior_receipt is None or prior_receipt["execution_id"] != record.execution_id:
                raise ExecutionClaimError("prior execution event receipt is missing or misbound")
            prior_record = ExecutionLedger._record_from_receipt(
                prior_receipt["result_json"], expected_execution_id=record.execution_id
            )
            if prior_record.status != ExecutionLedger.ACTIVE:
                raise ExecutionClaimError("recovery predecessor receipt is not active")
            expected_expired = ExecutionRecord(
                execution_id=prior_record.execution_id,
                project_id=prior_record.project_id,
                owner_role=prior_record.owner_role,
                status="EXPIRED",
                started_at_utc=prior_record.started_at_utc,
                lease_expires_at_utc=prior_record.lease_expires_at_utc,
                last_heartbeat_at_utc=prior_record.last_heartbeat_at_utc,
                completed_at_utc=event_time,
                recovered_from_execution_id=prior_record.recovered_from_execution_id,
                evidence_refs=prior_record.evidence_refs,
            )
            if expected_expired != record:
                raise ExecutionClaimError("expired execution projection does not match its event receipt")
            replacement_id = payload["recovered_as"]
            paired = connection.execute(
                "SELECT sequence, operation_id, event_type, occurred_at_utc, payload_json "
                "FROM execution_events WHERE execution_id = ? AND operation_id = ? "
                "AND event_type = 'RECOVERED'",
                (replacement_id, latest["operation_id"]),
            ).fetchone()
            if paired is None or paired["occurred_at_utc"] != event_time:
                raise ExecutionClaimError("execution recovery event pair is missing or inconsistent")
            paired_payload = ExecutionLedger._validated_event_payload(paired, replacement_id)
            if (
                paired_payload["recovered_from"] != record.execution_id
                or paired_payload["reason"] != payload["reason"]
            ):
                raise ExecutionClaimError("execution recovery event pair is inconsistent")
            replacement_receipt = connection.execute(
                "SELECT request_hash, execution_id, result_json "
                "FROM execution_operations WHERE operation_id = ?",
                (latest["operation_id"],),
            ).fetchone()
            if replacement_receipt is None or replacement_receipt["execution_id"] != replacement_id:
                raise ExecutionClaimError("recovery operation receipt is missing or misbound")
            replacement_record = ExecutionLedger._record_from_receipt(
                replacement_receipt["result_json"], expected_execution_id=replacement_id
            )
            if replacement_record.project_id != prior_record.project_id:
                raise ExecutionClaimError(
                    "recovery receipt project identity does not match predecessor"
                )
            expected_replacement_expiry = _format(
                _timestamp(event_time, "event occurred_at_utc")
                + timedelta(seconds=paired_payload["lease_seconds"])
            )
            if (
                replacement_record.status != ExecutionLedger.ACTIVE
                or replacement_record.recovered_from_execution_id != record.execution_id
                or replacement_record.started_at_utc != event_time
                or replacement_record.last_heartbeat_at_utc != event_time
                or replacement_record.lease_expires_at_utc != expected_replacement_expiry
            ):
                raise ExecutionClaimError("recovery operation receipt does not match its event")
            recovery_request = {
                "kind": "recover",
                "execution_id": record.execution_id,
                "owner_role": replacement_record.owner_role,
                "now_utc": event_time,
                "lease_seconds": paired_payload["lease_seconds"],
                "reason": paired_payload["reason"],
            }
            expected_recovery_hash = hashlib.sha256(
                _json(recovery_request).encode("utf-8")
            ).hexdigest()
            if replacement_receipt["request_hash"] != expected_recovery_hash:
                raise ExecutionClaimError(
                    "execution event request hash does not match its immutable operation receipt"
                )
            # This expired execution may itself be a recovered replacement.
            # Validate its origin before the EXPIRED_FOR_RECOVERY early return.
            ExecutionLedger._validate_recovery_origin(self, connection, record)
            return record

        receipt = connection.execute(
            "SELECT execution_id, result_json FROM execution_operations WHERE operation_id = ?",
            (latest["operation_id"],),
        ).fetchone()
        if receipt is None or receipt["execution_id"] != record.execution_id:
            raise ExecutionClaimError("latest execution event receipt is missing or misbound")
        receipt_record = ExecutionLedger._record_from_receipt(
            receipt["result_json"], expected_execution_id=record.execution_id
        )
        if receipt_record != record:
            raise ExecutionClaimError("execution projection does not match its immutable receipt")

        expected_status = {
            "CLAIMED": "ACTIVE",
            "HEARTBEAT": "ACTIVE",
            "RECOVERED": "ACTIVE",
            "COMPLETED": "COMPLETED",
            "FAILED": "FAILED",
            "BLOCKED": "BLOCKED",
        }.get(event_type)
        if expected_status is None or record.status != expected_status:
            raise ExecutionClaimError("execution projection status does not match its latest event")
        if event_type == "CLAIMED":
            expected_lease_expiry = _format(
                _timestamp(event_time, "event occurred_at_utc")
                + timedelta(seconds=payload["lease_seconds"])
            )
            if (
                payload["project_id"] != record.project_id
                or payload["owner_role"] != record.owner_role
                or record.started_at_utc != event_time
                or record.last_heartbeat_at_utc != event_time
                or record.lease_expires_at_utc != expected_lease_expiry
                or record.completed_at_utc is not None
                or record.recovered_from_execution_id is not None
                or record.evidence_refs
            ):
                raise ExecutionClaimError("execution claim event does not match its projection")
        elif event_type == "HEARTBEAT":
            expected_lease_expiry = _format(
                _timestamp(event_time, "event occurred_at_utc")
                + timedelta(seconds=payload["lease_seconds"])
            )
            if (
                record.last_heartbeat_at_utc != event_time
                or record.lease_expires_at_utc != expected_lease_expiry
            ):
                raise ExecutionClaimError(
                    "execution heartbeat lease expiry does not match its immutable event"
                )
        elif event_type == "RECOVERED":
            expected_lease_expiry = _format(
                _timestamp(event_time, "event occurred_at_utc")
                + timedelta(seconds=payload["lease_seconds"])
            )
            if (
                payload["recovered_from"] != record.recovered_from_execution_id
                or record.started_at_utc != event_time
                or record.last_heartbeat_at_utc != event_time
                or record.lease_expires_at_utc != expected_lease_expiry
            ):
                raise ExecutionClaimError(
                    "execution recovery lease expiry does not match its immutable event"
                )
            # Preserve the local projection diagnostics above, then validate the
            # paired expiry event and predecessor's immutable operation receipt.
            ExecutionLedger._validate_event_receipt_binding(
                connection, latest, record.execution_id, payload
            )
        elif (
            record.completed_at_utc != event_time
            or record.evidence_refs != tuple(payload["evidence_refs"])
        ):
            raise ExecutionClaimError("execution terminal event does not match its projection")
        # Preserve the latest event's specific projection diagnostics before
        # validating the earlier recovery event. A later HEARTBEAT must not hide
        # tampering in the original RECOVERED event, but its own lease mismatch
        # should retain the established error classification.
        if (
            record.recovered_from_execution_id is not None
            and event_type != "RECOVERED"
        ):
            ExecutionLedger._validate_recovery_origin(self, connection, record)

        if event_type not in {"RECOVERED", "EXPIRED_FOR_RECOVERY"}:
            # Preserve event-specific projection diagnostics before checking
            # the latest event's immutable request and predecessor transition.
            ExecutionLedger._validate_event_receipt_binding(
                connection, latest, record.execution_id, payload
            )
        return record

    def get(self, execution_id: str) -> ExecutionRecord:
        if type(self) is not ExecutionLedger:
            raise TypeError("ExecutionLedger does not support subclassing")
        _require_text(execution_id, "execution_id", non_empty=True)
        connection = ExecutionLedger._connect(self)
        try:
            connection.execute("BEGIN")
            row = connection.execute(
                "SELECT * FROM executions WHERE execution_id = ?", (execution_id,)
            ).fetchone()
            if row is None:
                raise KeyError(execution_id)
            return ExecutionLedger._validated_current_record(self, connection, row)
        finally:
            connection.close()

    @staticmethod
    def _validated_event_payload(row: sqlite3.Row, execution_id: str) -> dict[str, Any]:
        """Fail closed when persisted append-only event evidence is malformed."""
        sequence = row["sequence"]
        operation_id = row["operation_id"]
        event_type = row["event_type"]
        occurred_at = row["occurred_at_utc"]
        raw_payload = row["payload_json"]
        if type(sequence) is not int or sequence < 1:
            raise ExecutionClaimError("execution event sequence is invalid")
        if (
            type(operation_id) is not str
            or not operation_id.strip()
            or len(operation_id) > 128
        ):
            raise ExecutionClaimError("execution event operation identifier is invalid")
        event_types = {
            "CLAIMED", "HEARTBEAT", "COMPLETED", "FAILED", "BLOCKED",
            "EXPIRED_FOR_RECOVERY", "RECOVERED",
        }
        if type(event_type) is not str or event_type not in event_types:
            raise ExecutionClaimError("execution event type is invalid")
        try:
            _timestamp(occurred_at, "event occurred_at_utc")
        except (TypeError, ValueError, OverflowError):
            raise ExecutionClaimError("execution event timestamp is invalid") from None
        if type(raw_payload) is not str:
            raise ExecutionClaimError("execution event payload is invalid")
        try:
            payload = json.loads(raw_payload)
        except (TypeError, ValueError, json.JSONDecodeError):
            raise ExecutionClaimError("execution event payload is invalid JSON") from None
        # Canonical round-tripping rejects duplicate keys, non-canonical encodings
        # and payloads that were not produced by this ledger's immutable writer.
        if type(payload) is not dict or _json(payload) != raw_payload:
            raise ExecutionClaimError(
                "execution event payload must be a canonical JSON object"
            )

        def require_keys(expected: set[str]) -> None:
            if set(payload) != expected:
                raise ExecutionClaimError("execution event payload fields are invalid")

        def require_text(name: str, *, non_empty: bool = True) -> str:
            value = payload.get(name)
            if type(value) is not str or (non_empty and not value.strip()):
                raise ExecutionClaimError(
                    f"execution event payload field {name} is invalid"
                )
            return value

        def require_time_binding() -> None:
            value = require_text("now_utc")
            if value != occurred_at:
                raise ExecutionClaimError(
                    "execution event payload timestamp does not match event timestamp"
                )
            try:
                _timestamp(value, "event payload now_utc")
            except (TypeError, ValueError, OverflowError):
                raise ExecutionClaimError(
                    "execution event payload timestamp is invalid"
                ) from None

        def require_lease() -> None:
            value = payload.get("lease_seconds")
            if type(value) is not int or not 1 <= value <= 86400:
                raise ExecutionClaimError("execution event lease duration is invalid")

        if event_type == "CLAIMED":
            require_keys({
                "kind", "registry_version", "project_id", "owner_role",
                "now_utc", "lease_seconds", "max_active_tasks",
            })
            if payload["kind"] != "claim":
                raise ExecutionClaimError("execution claim event kind is invalid")
            version = require_text("registry_version")
            if len(version) != 64 or any(c not in "0123456789abcdef" for c in version):
                raise ExecutionClaimError("execution claim registry version is invalid")
            require_text("project_id")
            require_text("owner_role")
            require_time_binding()
            require_lease()
            maximum = payload["max_active_tasks"]
            if type(maximum) is not int or maximum < 1:
                raise ExecutionClaimError("execution claim task limit is invalid")
        elif event_type == "HEARTBEAT":
            require_keys({
                "kind", "execution_id", "now_utc", "lease_seconds", "progress",
            })
            if payload["kind"] != "heartbeat" or payload["execution_id"] != execution_id:
                raise ExecutionClaimError("execution heartbeat identity is invalid")
            require_time_binding()
            require_lease()
            require_text("progress", non_empty=False)
        elif event_type in {"COMPLETED", "FAILED", "BLOCKED"}:
            require_keys({
                "kind", "execution_id", "status", "now_utc",
                "evidence_refs", "reason",
            })
            if (
                payload["kind"] != "finish"
                or payload["execution_id"] != execution_id
                or payload["status"] != event_type
            ):
                raise ExecutionClaimError("execution terminal event identity is invalid")
            require_time_binding()
            evidence = payload["evidence_refs"]
            if (
                type(evidence) is not list
                or any(type(item) is not str or not item.strip() for item in evidence)
                or len(set(evidence)) != len(evidence)
                or (event_type == "COMPLETED" and not evidence)
            ):
                raise ExecutionClaimError("execution terminal event evidence is invalid")
            reason = require_text("reason", non_empty=False)
            if event_type in {"FAILED", "BLOCKED"} and not reason.strip():
                raise ExecutionClaimError("execution terminal event reason is invalid")
        elif event_type == "EXPIRED_FOR_RECOVERY":
            require_keys({"reason", "recovered_as"})
            require_text("reason")
            if require_text("recovered_as") == execution_id:
                raise ExecutionClaimError("execution recovery event identity is invalid")
        else:
            require_keys({"reason", "recovered_from", "lease_seconds"})
            require_text("reason")
            if require_text("recovered_from") == execution_id:
                raise ExecutionClaimError("execution recovery event identity is invalid")
            require_lease()
        return payload

    @staticmethod
    def _validate_event_receipt_binding(
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        execution_id: str,
        payload: dict[str, Any],
        *,
        validate_predecessor_origin: bool = True,
    ) -> None:
        """Bind an event to its immutable receipt with bounded predecessor validation."""
        event_type = row["event_type"]
        event_time = _timestamp(row["occurred_at_utc"], "event occurred_at_utc")
        receipt = connection.execute(
            "SELECT request_hash, execution_id, result_json "
            "FROM execution_operations WHERE operation_id = ?",
            (row["operation_id"],),
        ).fetchone()
        if receipt is None:
            raise ExecutionClaimError(
                "execution event has no immutable operation receipt"
            )

        if event_type in {"EXPIRED_FOR_RECOVERY", "RECOVERED"}:
            if event_type == "EXPIRED_FOR_RECOVERY":
                previous_execution_id = execution_id
                replacement_execution_id = payload["recovered_as"]
                reason = payload["reason"]
                paired_type = "RECOVERED"
                paired_execution_id = replacement_execution_id
            else:
                replacement_execution_id = execution_id
                previous_execution_id = payload["recovered_from"]
                reason = payload["reason"]
                paired_type = "EXPIRED_FOR_RECOVERY"
                paired_execution_id = previous_execution_id

            paired = connection.execute(
                "SELECT sequence, operation_id, event_type, occurred_at_utc, payload_json "
                "FROM execution_events WHERE execution_id = ? AND operation_id = ? "
                "AND event_type = ?",
                (paired_execution_id, row["operation_id"], paired_type),
            ).fetchone()
            if paired is None or paired["occurred_at_utc"] != row["occurred_at_utc"]:
                raise ExecutionClaimError(
                    "execution recovery event pair is missing or inconsistent"
                )
            paired_payload = ExecutionLedger._validated_event_payload(
                paired, paired_execution_id
            )
            if event_type == "EXPIRED_FOR_RECOVERY":
                pair_matches = (
                    paired_payload["recovered_from"] == previous_execution_id
                    and paired_payload["reason"] == reason
                )
            else:
                pair_matches = (
                    paired_payload["recovered_as"] == replacement_execution_id
                    and paired_payload["reason"] == reason
                )
            if not pair_matches:
                raise ExecutionClaimError(
                    "execution recovery event pair is inconsistent"
                )
            if receipt["execution_id"] != replacement_execution_id:
                raise ExecutionClaimError(
                    "execution recovery receipt is missing or misbound"
                )
            result = ExecutionLedger._record_from_receipt(
                receipt["result_json"],
                expected_execution_id=replacement_execution_id,
            )
            expired_event = row if event_type == "EXPIRED_FOR_RECOVERY" else paired
            predecessor = connection.execute(
                "SELECT sequence, operation_id, event_type, occurred_at_utc, payload_json "
                "FROM execution_events WHERE execution_id = ? "
                "AND sequence < ? ORDER BY sequence DESC LIMIT 1",
                (previous_execution_id, expired_event["sequence"]),
            ).fetchone()
            if predecessor is None:
                raise ExecutionClaimError(
                    "execution recovery has no predecessor event receipt"
                )
            predecessor_payload = ExecutionLedger._validated_event_payload(
                predecessor, previous_execution_id
            )
            if event_time < _timestamp(
                predecessor["occurred_at_utc"], "predecessor event occurred_at_utc"
            ):
                raise ExecutionClaimError(
                    "execution event timestamps are not chronological"
                )
            if validate_predecessor_origin:
                # The predecessor's own recovery origin is checked one level
                # deep. Recursing through every prior recovery makes ordinary
                # current-record reads proportional to the entire retry chain.
                ExecutionLedger._validate_event_receipt_binding(
                    connection,
                    predecessor,
                    previous_execution_id,
                    predecessor_payload,
                    validate_predecessor_origin=False,
                )
            predecessor_receipt = connection.execute(
                "SELECT execution_id, result_json FROM execution_operations "
                "WHERE operation_id = ?",
                (predecessor["operation_id"],),
            ).fetchone()
            if (
                predecessor_receipt is None
                or predecessor_receipt["execution_id"] != previous_execution_id
            ):
                raise ExecutionClaimError(
                    "execution recovery predecessor receipt is missing or misbound"
                )
            predecessor_record = ExecutionLedger._record_from_receipt(
                predecessor_receipt["result_json"],
                expected_execution_id=previous_execution_id,
            )
            if predecessor_record.status != "ACTIVE":
                raise ExecutionClaimError(
                    "execution recovery predecessor receipt is not active"
                )
            if result.project_id != predecessor_record.project_id:
                raise ExecutionClaimError(
                    "recovery receipt project identity does not match predecessor"
                )
            if (
                result.status != "ACTIVE"
                or result.recovered_from_execution_id != previous_execution_id
                or result.started_at_utc != row["occurred_at_utc"]
                or result.last_heartbeat_at_utc != row["occurred_at_utc"]
            ):
                raise ExecutionClaimError(
                    "execution recovery receipt does not match its event pair"
                )
            lease_delta = (
                _timestamp(result.lease_expires_at_utc, "lease_expires_at_utc")
                - event_time
            )
            if lease_delta.microseconds != 0:
                raise ExecutionClaimError(
                    "execution recovery receipt lease does not match its event"
                )
            lease_seconds = int(lease_delta.total_seconds())
            if not 1 <= lease_seconds <= 86400:
                raise ExecutionClaimError(
                    "execution recovery receipt lease does not match its event"
                )
            if (
                event_type == "RECOVERED"
                and payload["lease_seconds"] != lease_seconds
            ) or (
                event_type == "EXPIRED_FOR_RECOVERY"
                and paired_payload["lease_seconds"] != lease_seconds
            ):
                raise ExecutionClaimError(
                    "execution recovery event lease does not match its receipt"
                )
            request = {
                "kind": "recover",
                "execution_id": previous_execution_id,
                "owner_role": result.owner_role,
                "now_utc": row["occurred_at_utc"],
                "lease_seconds": lease_seconds,
                "reason": reason,
            }
            expected_hash = hashlib.sha256(_json(request).encode("utf-8")).hexdigest()
            if receipt["request_hash"] != expected_hash:
                raise ExecutionClaimError(
                    "execution event request hash does not match its immutable operation receipt"
                )
            return

        if receipt["execution_id"] != execution_id:
            raise ExecutionClaimError(
                "execution event receipt is missing or misbound"
            )
        request = payload
        expected_hash = hashlib.sha256(_json(dict(request)).encode("utf-8")).hexdigest()
        if receipt["request_hash"] != expected_hash:
            raise ExecutionClaimError(
                "execution event request hash does not match its immutable operation receipt"
            )
        result = ExecutionLedger._record_from_receipt(
            receipt["result_json"], expected_execution_id=execution_id
        )
        if event_type in {"HEARTBEAT", "COMPLETED", "FAILED", "BLOCKED"}:
            previous = connection.execute(
                "SELECT sequence, operation_id, event_type, occurred_at_utc, payload_json "
                "FROM execution_events WHERE execution_id = ? AND sequence < ? "
                "ORDER BY sequence DESC LIMIT 1",
                (execution_id, row["sequence"]),
            ).fetchone()
            if previous is None:
                raise ExecutionClaimError(
                    "execution transition event has no predecessor receipt"
                )
            if event_time < _timestamp(
                previous["occurred_at_utc"], "predecessor event occurred_at_utc"
            ):
                raise ExecutionClaimError(
                    "execution event timestamps are not chronological"
                )
            previous_payload = ExecutionLedger._validated_event_payload(
                previous, execution_id
            )
            previous_receipt = connection.execute(
                "SELECT request_hash, execution_id, result_json FROM execution_operations "
                "WHERE operation_id = ?",
                (previous["operation_id"],),
            ).fetchone()
            if (
                previous_receipt is None
                or previous_receipt["execution_id"] != execution_id
            ):
                raise ExecutionClaimError(
                    "execution transition predecessor receipt is missing or misbound"
                )
            if previous["event_type"] not in {"RECOVERED", "EXPIRED_FOR_RECOVERY"}:
                expected_previous_hash = hashlib.sha256(
                    _json(dict(previous_payload)).encode("utf-8")
                ).hexdigest()
                if previous_receipt["request_hash"] != expected_previous_hash:
                    raise ExecutionClaimError(
                        "execution event request hash does not match its immutable operation receipt"
                    )
            prior = ExecutionLedger._record_from_receipt(
                previous_receipt["result_json"],
                expected_execution_id=execution_id,
            )
            # A transition may change only the fields its event type owns.
            # In particular, a valid-looking historical heartbeat receipt must
            # not rewrite the execution's project or owner while later receipts
            # and the current projection remain unchanged.
            preserves_identity_and_history = (
                prior.status == "ACTIVE"
                and result.project_id == prior.project_id
                and result.owner_role == prior.owner_role
                and result.started_at_utc == prior.started_at_utc
                and result.recovered_from_execution_id
                == prior.recovered_from_execution_id
            )
            preserves_active_history = (
                event_type != "HEARTBEAT"
                or (
                    result.completed_at_utc == prior.completed_at_utc
                    and result.evidence_refs == prior.evidence_refs
                )
            )
            preserves_lease_for_terminal = (
                event_type == "HEARTBEAT"
                or (
                    result.lease_expires_at_utc == prior.lease_expires_at_utc
                    and result.last_heartbeat_at_utc
                    == prior.last_heartbeat_at_utc
                )
            )
            if (
                not preserves_identity_and_history
                or not preserves_active_history
                or not preserves_lease_for_terminal
            ):
                raise ExecutionClaimError(
                    "execution event receipt does not preserve prior execution state"
                )
        if event_type == "CLAIMED":
            expected_expiry = _format(
                event_time + timedelta(seconds=payload["lease_seconds"])
            )
            matches = (
                result.status == "ACTIVE"
                and result.project_id == payload["project_id"]
                and result.owner_role == payload["owner_role"]
                and result.started_at_utc == row["occurred_at_utc"]
                and result.last_heartbeat_at_utc == row["occurred_at_utc"]
                and result.lease_expires_at_utc == expected_expiry
                and result.completed_at_utc is None
                and result.recovered_from_execution_id is None
                and not result.evidence_refs
            )
        elif event_type == "HEARTBEAT":
            expected_expiry = _format(
                event_time + timedelta(seconds=payload["lease_seconds"])
            )
            matches = (
                result.status == "ACTIVE"
                and result.last_heartbeat_at_utc == row["occurred_at_utc"]
                and result.lease_expires_at_utc == expected_expiry
            )
        else:
            matches = (
                result.status == event_type
                and result.completed_at_utc == row["occurred_at_utc"]
                and result.evidence_refs == tuple(payload["evidence_refs"])
            )
        if not matches:
            raise ExecutionClaimError(
                "execution event does not match its immutable operation receipt"
            )

    def events(self, execution_id: str) -> list[dict[str, Any]]:
        if type(self) is not ExecutionLedger:
            raise TypeError("ExecutionLedger does not support subclassing")
        _require_text(execution_id, "execution_id", non_empty=True)
        connection = ExecutionLedger._connect(self)
        try:
            # Keep the event list, current projection and receipt-tail check on
            # one SQLite read snapshot while concurrent writers may commit.
            connection.execute("BEGIN")
            rows = connection.execute(
                "SELECT sequence, operation_id, event_type, occurred_at_utc, payload_json "
                "FROM execution_events WHERE execution_id=? ORDER BY sequence",
                (execution_id,),
            ).fetchall()
            result = []
            receipt_rows = []
            seen_operations: set[str] = set()
            previous_sequence = 0
            previous_event_time: datetime | None = None
            for row in rows:
                payload = ExecutionLedger._validated_event_payload(row, execution_id)
                if row["sequence"] <= previous_sequence:
                    raise ExecutionClaimError("execution event sequence is not increasing")
                if row["operation_id"] in seen_operations:
                    raise ExecutionClaimError("execution event operation IDs are not unique")
                event_time = _timestamp(row["occurred_at_utc"], "event occurred_at_utc")
                if previous_event_time is not None and event_time < previous_event_time:
                    raise ExecutionClaimError("execution event timestamps are not chronological")
                previous_sequence = row["sequence"]
                previous_event_time = event_time
                seen_operations.add(row["operation_id"])
                receipt_rows.append((row, payload))
                result.append({
                    "sequence": row["sequence"], "operation_id": row["operation_id"],
                    "event_type": row["event_type"], "occurred_at_utc": row["occurred_at_utc"],
                    "payload": payload,
                })
            # Complete structural and chronology validation before receipt
            # reconciliation so established diagnostics remain deterministic.
            for row, payload in receipt_rows:
                ExecutionLedger._validate_event_receipt_binding(connection, row, execution_id, payload)
            orphaned_receipt = connection.execute(
                "SELECT operation_id FROM execution_operations AS receipt "
                "WHERE receipt.execution_id = ? AND NOT EXISTS ("
                "SELECT 1 FROM execution_events AS event "
                "WHERE event.operation_id = receipt.operation_id "
                "AND event.execution_id = receipt.execution_id) LIMIT 1",
                (execution_id,),
            ).fetchone()
            if orphaned_receipt is not None:
                raise ExecutionClaimError(
                    "execution operation receipt has no matching event"
                )
            current = connection.execute(
                "SELECT * FROM executions WHERE execution_id = ?", (execution_id,)
            ).fetchone()
            if current is None:
                raise KeyError(execution_id)
            ExecutionLedger._validated_current_record(self, connection, current)
            return result
        finally:
            connection.close()
