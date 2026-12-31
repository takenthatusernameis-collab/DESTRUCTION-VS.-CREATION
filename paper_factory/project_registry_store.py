"""Conflict-safe durable storage for the project lifecycle registry.

SQLite is the transactional source of truth. The checked-in JSON registry is a
recoverable snapshot, not a concurrency primitive. Every write is guarded by
an expected content hash and an immutable operation ID. The lifecycle module
remains independent and read-only; callers must explicitly submit a validated
candidate to this store.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import hashlib
import json
import math
import os
import re
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Mapping

from .project_registry import validate_registry


class RegistryStoreError(RuntimeError):
    """Base class for durable registry store failures."""


class RegistryConflictError(RegistryStoreError):
    """The expected registry version is stale."""


class OperationIdentityConflictError(RegistryStoreError):
    """An operation ID was reused with a different request payload."""


class RegistryNotInitializedError(RegistryStoreError):
    """The store has no initial registry and no seed was supplied."""


_RFC3339_UTC_TIMESTAMP_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z"
)


class SnapshotRecoveryError(RegistryStoreError):
    """The SQLite commit succeeded but the JSON snapshot could not be refreshed."""


@dataclass(frozen=True, init=False)
class RegistryWriteResult:
    """Immutable receipt whose public views revalidate their shared integrity binding."""

    _registry_payload: bytes
    _version: str
    _replayed: bool

    def __init__(self, registry: Mapping[str, Any], version: str, replayed: bool) -> None:
        # A frozen dataclass does not prevent deliberate object.__setattr__ calls.
        # Keep the canonical bytes and validate the complete receipt again at
        # every public read boundary, not only while constructing the object.
        payload = canonical_registry_bytes(registry)
        if (
            type(version) is not str
            or len(version) != 64
            or any(character not in "0123456789abcdef" for character in version)
            or hashlib.sha256(payload).hexdigest() != version
        ):
            raise RegistryStoreError(
                "registry receipt version must match the canonical registry payload"
            )
        if type(replayed) is not bool:
            raise RegistryStoreError("registry receipt replayed flag must be a boolean")
        object.__setattr__(self, "_registry_payload", payload)
        object.__setattr__(self, "_version", version)
        object.__setattr__(self, "_replayed", replayed)

    def _validated_state(self) -> tuple[dict[str, Any], str, bool]:
        payload = self._registry_payload
        version = self._version
        replayed = self._replayed
        if type(payload) is not bytes:
            raise RegistryStoreError("registry receipt payload has an invalid type")
        if (
            type(version) is not str
            or len(version) != 64
            or any(character not in "0123456789abcdef" for character in version)
        ):
            raise RegistryStoreError("registry receipt version is invalid")
        if type(replayed) is not bool:
            raise RegistryStoreError("registry receipt replayed flag is invalid")
        if hashlib.sha256(payload).hexdigest() != version:
            raise RegistryStoreError("registry receipt payload/hash mismatch")
        try:
            registry = json.loads(payload.decode("utf-8"))
            canonical = canonical_registry_bytes(registry)
        except (UnicodeDecodeError, json.JSONDecodeError, RegistryStoreError) as exc:
            raise RegistryStoreError("registry receipt payload is invalid") from exc
        if canonical != payload:
            raise RegistryStoreError("registry receipt payload is not canonical")
        return registry, version, replayed

    @property
    def registry(self) -> dict[str, Any]:
        return self._validated_state()[0]

    @property
    def version(self) -> str:
        return self._validated_state()[1]

    @property
    def replayed(self) -> bool:
        return self._validated_state()[2]


def canonical_registry_bytes(registry: Mapping[str, Any]) -> bytes:
    """Return deterministic UTF-8 bytes after validating the complete registry."""
    try:
        validate_registry(registry)
    except (TypeError, ValueError) as exc:
        raise RegistryStoreError("candidate registry is invalid") from exc
    return (json.dumps(
        registry, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ) + "\n").encode("utf-8")


def registry_version(registry: Mapping[str, Any]) -> str:
    return hashlib.sha256(canonical_registry_bytes(registry)).hexdigest()


class ProjectRegistryStore:
    """SQLite-backed CAS store with an atomically refreshed JSON snapshot.

    The SQLite transaction atomically commits the new registry version and its
    operation receipt. A crash before commit rolls back both. A crash after
    commit but before the caller receives acknowledgement is recovered by
    retrying the same operation ID. The JSON snapshot is repaired from SQLite
    on the next load/retry and is never used to arbitrate concurrent writers.
    """

    SCHEMA_VERSION = 3
    GENESIS_OPERATION_ID = "__registry_genesis__"
    MAX_BUSY_TIMEOUT_MILLISECONDS = 2_147_483_647

    def __init__(
        self,
        database_path: str | os.PathLike[str],
        snapshot_path: str | os.PathLike[str],
        *,
        timeout_seconds: float = 30.0,
    ) -> None:
        if type(timeout_seconds) not in (int, float):
            raise ValueError("timeout_seconds must be a finite positive number")
        try:
            timeout_milliseconds = float(timeout_seconds) * 1000.0
        except (OverflowError, ValueError) as exc:
            raise ValueError("timeout_seconds must fit SQLite's busy_timeout range") from exc
        if (
            not math.isfinite(timeout_milliseconds)
            or timeout_milliseconds < 1
            or timeout_milliseconds > self.MAX_BUSY_TIMEOUT_MILLISECONDS
        ):
            raise ValueError(
                "timeout_seconds must be at least 0.001 seconds and fit SQLite's busy_timeout range"
            )
        database_file = Path(database_path)
        snapshot_file = Path(snapshot_path)
        try:
            same_file = database_file.resolve(strict=False) == snapshot_file.resolve(strict=False)
            if not same_file and database_file.exists() and snapshot_file.exists():
                same_file = os.path.samefile(database_file, snapshot_file)
        except OSError as exc:
            raise ValueError(
                "database_path and snapshot_path could not be safely distinguished"
            ) from exc
        if same_file:
            raise ValueError("database_path and snapshot_path must refer to different files")
        self.database_path = database_file
        self.snapshot_path = snapshot_file
        self._busy_timeout_milliseconds = int(round(timeout_milliseconds))
        if self._busy_timeout_milliseconds > self.MAX_BUSY_TIMEOUT_MILLISECONDS:
            raise ValueError("timeout_seconds exceeds SQLite's busy_timeout range")
        self.timeout_seconds = self._busy_timeout_milliseconds / 1000.0
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self.database_path, timeout=self.timeout_seconds, isolation_level=None
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = %d" % self._busy_timeout_milliseconds)
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA synchronous = FULL")
            return connection
        except BaseException:
            # sqlite3.connect() has already allocated a native handle. If any
            # connection setup step fails, the caller never receives it and
            # cannot close it; release it here without masking the setup error.
            try:
                connection.close()
            except sqlite3.Error:
                pass
            raise

    _LEGACY_REGISTRY_OPERATIONS_SCHEMA_SQL = """
        CREATE TABLE registry_operations (
            operation_id TEXT PRIMARY KEY,
            request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
            result_payload BLOB NOT NULL,
            result_version TEXT NOT NULL CHECK (length(result_version) = 64),
            committed_at_utc TEXT NOT NULL
        )
    """

    _REGISTRY_SCHEMA_SQL = {
        "registry_state": """
            CREATE TABLE registry_state (
                singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                schema_version INTEGER NOT NULL,
                payload BLOB NOT NULL,
                version TEXT NOT NULL CHECK (length(version) = 64)
            )
        """,
        "registry_operations": """
            CREATE TABLE registry_operations (
                operation_id TEXT PRIMARY KEY,
                request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
                result_payload BLOB NOT NULL,
                result_version TEXT NOT NULL CHECK (length(result_version) = 64),
                committed_at_utc TEXT NOT NULL,
                expected_version TEXT,
                request_schema_version INTEGER NOT NULL DEFAULT 1
            )
        """,
    }

    @staticmethod
    def _normalized_schema_sql(sql: str) -> str:
        # SQLite's ALTER TABLE appends columns with formatting that differs
        # from CREATE TABLE; normalize punctuation spacing, not SQL structure.
        return " ".join(sql.split()).casefold().replace(" ,", ",").replace(" )", ")")

    @classmethod
    def _validate_existing_schema(cls, connection: sqlite3.Connection, version: int) -> set[str]:
        expected = set(cls._REGISTRY_SCHEMA_SQL)
        rows = connection.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE name COLLATE NOCASE IN (?, ?)",
            tuple(sorted(expected)),
        ).fetchall()
        found: dict[str, str] = {}
        for row in rows:
            name = row["name"]
            if row["type"] != "table" or not isinstance(row["sql"], str):
                raise RegistryStoreError(
                    f"registry schema object {name!r} is not the expected table"
                )
            # SQLite identifiers are ASCII case-insensitive by default. Keep
            # discovered keys canonical so the completeness check cannot miss
            # a case-variant object that SQLite will treat as the same table.
            found[name.casefold()] = row["sql"]
        for name, actual_sql in found.items():
            expected_sql = (
                cls._LEGACY_REGISTRY_OPERATIONS_SCHEMA_SQL
                if version == 1 and name == "registry_operations"
                else cls._REGISTRY_SCHEMA_SQL[name]
            )
            if cls._normalized_schema_sql(actual_sql) != cls._normalized_schema_sql(expected_sql):
                raise RegistryStoreError(
                    f"registry table schema mismatch for {name!r}; refusing implicit migration"
                )
        missing = expected - set(found)
        if version in (1, 2, cls.SCHEMA_VERSION) and missing:
            raise RegistryStoreError(
                "versioned registry schema is incomplete; missing tables: "
                + ", ".join(sorted(missing))
            )
        return set(found)

    @classmethod
    def _validate_registry_trigger_inventory(cls, connection: sqlite3.Connection) -> None:
        """Reject unreviewed triggers that can mutate registry-owned state or receipts."""
        tables = tuple(sorted(cls._REGISTRY_SCHEMA_SQL))
        rows = connection.execute(
            "SELECT name, tbl_name FROM sqlite_master "
            "WHERE type = 'trigger' AND tbl_name COLLATE NOCASE IN (?, ?) "
            "ORDER BY name COLLATE NOCASE",
            tables,
        ).fetchall()
        if rows:
            details = ", ".join(
                f"{row['name']} on {row['tbl_name']}" for row in rows
            )
            raise RegistryStoreError(
                "unexpected triggers on registry-owned tables: " + details
            )

    @staticmethod
    def _enable_wal(connection: sqlite3.Connection) -> None:
        mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if type(mode) is not str or mode.lower() != "wal":
            raise RegistryStoreError(
                "registry SQLite WAL mode could not be enabled"
            )

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            # Acquire EXCLUSIVE before reading schema. Concurrent initializers
            # must not each hold a shared preflight lock while upgrading it.
            locking_mode = connection.execute(
                "PRAGMA locking_mode = EXCLUSIVE"
            ).fetchone()[0]
            if type(locking_mode) is not str or locking_mode.lower() != "exclusive":
                raise RegistryStoreError(
                    "registry exclusive initialization lock unavailable"
                )
            connection.execute("BEGIN EXCLUSIVE")
            # Validate the complete owned schema and trigger inventory while the
            # exclusive transaction excludes competing schema writers.
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, self.SCHEMA_VERSION):
                raise RegistryStoreError(f"unsupported store schema version: {version}")
            self._validate_existing_schema(connection, version)
            self._validate_registry_trigger_inventory(connection)
            # Retain the exclusive file lock across COMMIT and WAL conversion.
            connection.commit()
            self._enable_wal(connection)
            # DDL and user_version move together in the bootstrap transaction.
            connection.execute("BEGIN IMMEDIATE")

