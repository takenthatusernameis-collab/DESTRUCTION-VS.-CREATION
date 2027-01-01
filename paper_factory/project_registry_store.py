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
from threading import Lock
from typing import Any, Mapping

from .identity_registry import IdentityWeakKeyDictionary, IdentityWeakSet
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


# Bind each store instance to its constructor-selected files and timeout. These
# values must not be redirectable through attribute mutation or a second
# __init__ call after the store has become the durable registry boundary.
_PROJECT_REGISTRY_STORE_CONFIGS: IdentityWeakKeyDictionary[
    object, tuple[Path, Path, int, float]
] = IdentityWeakKeyDictionary()
_PROJECT_REGISTRY_STORE_INITIALIZING: IdentityWeakSet[object] = IdentityWeakSet()
_PROJECT_REGISTRY_STORE_IDENTITY_LOCK = Lock()


def _project_registry_store_config(
    store: object,
) -> tuple[Path, Path, int, float]:
    with _PROJECT_REGISTRY_STORE_IDENTITY_LOCK:
        # Recheck after acquiring the lock: a concurrent __class__ reassignment
        # while this lookup waited must not pass the exact-class guard.
        if type(store) is not ProjectRegistryStore:
            raise TypeError("ProjectRegistryStore does not support subclassing")
        try:
            return _PROJECT_REGISTRY_STORE_CONFIGS[store]
        except KeyError as exc:
            raise RegistryStoreError(
                "ProjectRegistryStore storage identity is not initialized"
            ) from exc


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
        payload, version, replayed = _trusted_registry_write_result_fields(self)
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
        return RegistryWriteResult._validated_state(self)[0]

    @property
    def version(self) -> str:
        return RegistryWriteResult._validated_state(self)[1]

    @property
    def replayed(self) -> bool:
        return RegistryWriteResult._validated_state(self)[2]


def _trusted_registry_write_result_fields(
    result: RegistryWriteResult,
) -> tuple[object, object, object]:
    """Snapshot receipt state without dispatching through a reassigned class."""
    if type(result) is not RegistryWriteResult:
        raise RegistryStoreError(
            "registry receipt must be an exact RegistryWriteResult"
        )
    try:
        state = RegistryWriteResult.__dict__["__dict__"].__get__(
            result, RegistryWriteResult
        )
    except (AttributeError, TypeError):
        raise RegistryStoreError("registry receipt state is unavailable") from None
    if type(state) is not dict:
        raise RegistryStoreError("registry receipt state is invalid")
    snapshot = dict.copy(state)
    try:
        return tuple(
            dict.__getitem__(snapshot, name)
            for name in ("_registry_payload", "_version", "_replayed")
        )
    except KeyError:
        raise RegistryStoreError("registry receipt state is incomplete") from None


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

    def __init_subclass__(cls, **kwargs: Any) -> None:
        raise TypeError("ProjectRegistryStore does not support subclassing")

    @property
    def database_path(self) -> Path:
        return _project_registry_store_config(self)[0]

    @property
    def snapshot_path(self) -> Path:
        return _project_registry_store_config(self)[1]

    @property
    def _busy_timeout_milliseconds(self) -> int:
        return _project_registry_store_config(self)[2]

    @property
    def timeout_seconds(self) -> float:
        return _project_registry_store_config(self)[3]

    def __init__(
        self,
        database_path: str | os.PathLike[str],
        snapshot_path: str | os.PathLike[str],
        *,
        timeout_seconds: float = 30.0,
    ) -> None:
        if type(self) is not ProjectRegistryStore:
            raise TypeError("ProjectRegistryStore does not support subclassing")
        with _PROJECT_REGISTRY_STORE_IDENTITY_LOCK:
            if type(self) is not ProjectRegistryStore:
                raise TypeError("ProjectRegistryStore does not support subclassing")
            if self in _PROJECT_REGISTRY_STORE_CONFIGS or self in _PROJECT_REGISTRY_STORE_INITIALIZING:
                raise RegistryStoreError(
                    "ProjectRegistryStore storage identity is already initialized or initializing"
                )
            _PROJECT_REGISTRY_STORE_INITIALIZING.add(self)

        try:
            if type(timeout_seconds) not in (int, float):
                raise ValueError("timeout_seconds must be a finite positive number")
            try:
                timeout_milliseconds = float(timeout_seconds) * 1000.0
            except (OverflowError, ValueError) as exc:
                raise ValueError(
                    "timeout_seconds must fit SQLite's busy_timeout range"
                ) from exc
            if (
                not math.isfinite(timeout_milliseconds)
                or timeout_milliseconds < 1
                or timeout_milliseconds > ProjectRegistryStore.MAX_BUSY_TIMEOUT_MILLISECONDS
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
            busy_timeout_milliseconds = int(round(timeout_milliseconds))
            if busy_timeout_milliseconds > ProjectRegistryStore.MAX_BUSY_TIMEOUT_MILLISECONDS:
                raise ValueError("timeout_seconds exceeds SQLite's busy_timeout range")
            normalized_timeout_seconds = busy_timeout_milliseconds / 1000.0

            # PathLike.__fspath__ may execute caller code. Reserve the instance
            # before conversion, then recheck its exact class before publishing
            # the constructor-selected identity.
            if type(self) is not ProjectRegistryStore:
                raise TypeError("ProjectRegistryStore does not support subclassing")
            with _PROJECT_REGISTRY_STORE_IDENTITY_LOCK:
                if type(self) is not ProjectRegistryStore:
                    raise TypeError("ProjectRegistryStore does not support subclassing")
                _PROJECT_REGISTRY_STORE_CONFIGS[self] = (
                    database_file,
                    snapshot_file,
                    busy_timeout_milliseconds,
                    normalized_timeout_seconds,
                )

            database_file.parent.mkdir(parents=True, exist_ok=True)
            snapshot_file.parent.mkdir(parents=True, exist_ok=True)
            ProjectRegistryStore._initialize(self)
        except BaseException:
            with _PROJECT_REGISTRY_STORE_IDENTITY_LOCK:
                _PROJECT_REGISTRY_STORE_CONFIGS.pop(self, None)
            raise
        finally:
            with _PROJECT_REGISTRY_STORE_IDENTITY_LOCK:
                _PROJECT_REGISTRY_STORE_INITIALIZING.discard(self)

    def _connect(self) -> sqlite3.Connection:
        # Resolve the constructor-pinned configuration before entering the
        # SQLite factory. A concurrent runtime-class reassignment during that
        # call must not redirect later attribute reads on this store.
        database_path, _, busy_timeout_milliseconds, timeout_seconds = (
            _project_registry_store_config(self)
        )
        connection = sqlite3.connect(
            database_path, timeout=timeout_seconds, isolation_level=None
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = %d" % busy_timeout_milliseconds)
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
        connection = ProjectRegistryStore._connect(self)
        try:
            # Reserve the writer before reading schema. This serializes
            # concurrent initializers without shared-lock upgrade deadlocks.
            connection.execute("BEGIN IMMEDIATE")
            locking_mode = connection.execute(
                "PRAGMA locking_mode = EXCLUSIVE"
            ).fetchone()[0]
            if type(locking_mode) is not str or locking_mode.lower() != "exclusive":
                raise RegistryStoreError(
                    "registry exclusive initialization lock unavailable"
                )
            # Validate the owned schema and trigger inventory while the
            # writer reservation excludes competing schema writers.
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, ProjectRegistryStore.SCHEMA_VERSION):
                raise RegistryStoreError(f"unsupported store schema version: {version}")
            ProjectRegistryStore._validate_existing_schema(connection, version)
            ProjectRegistryStore._validate_registry_trigger_inventory(connection)
            journal_mode = connection.execute(
                "PRAGMA journal_mode"
            ).fetchone()[0]
            if type(journal_mode) is not str:
                raise RegistryStoreError("registry SQLite journal mode is invalid")
            if journal_mode.lower() == "wal":
                # In WAL mode BEGIN IMMEDIATE already serializes writers.
                # Keep this transaction open through bootstrap.
                ProjectRegistryStore._enable_wal(connection)
            else:
                # In rollback-journal mode BEGIN IMMEDIATE holds only RESERVED.
                # Rewriting the exact user_version value forces EXCLUSIVE
                # locking without changing the registry schema version.
                connection.execute(f"PRAGMA user_version = {version}")
                connection.commit()
                ProjectRegistryStore._enable_wal(connection)
                connection.execute("BEGIN IMMEDIATE")
            # Repeat the trigger inventory while holding the SQLite write lock.
            # Otherwise a concurrent schema writer can add a trigger after the
            # initial pre-WAL check and before this transaction begins.
            ProjectRegistryStore._validate_registry_trigger_inventory(connection)
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1, 2, ProjectRegistryStore.SCHEMA_VERSION):
                raise RegistryStoreError(f"unsupported store schema version: {version}")
            existing = ProjectRegistryStore._validate_existing_schema(connection, version)
            if version == 1:
                # Preserve legacy receipts but mark them explicitly unverifiable
                # against their original expected version: v1 did not persist it.
                # All new v2 receipts bind the request hash to that stored version.
                connection.execute(
                    "ALTER TABLE registry_operations ADD COLUMN expected_version TEXT"
                )
                connection.execute(
                    "ALTER TABLE registry_operations ADD COLUMN "
                    "request_schema_version INTEGER NOT NULL DEFAULT 1"
                )
                state = connection.execute(
                    "SELECT schema_version FROM registry_state WHERE singleton = 1"
                ).fetchone()
                if state is not None and state["schema_version"] != 1:
                    raise RegistryStoreError(
                        f"unsupported registry state schema version: {state['schema_version']}"
                    )
                connection.execute(
                    "UPDATE registry_state SET schema_version = 2 WHERE singleton = 1"
                )
                existing = ProjectRegistryStore._validate_existing_schema(
                    connection, ProjectRegistryStore.SCHEMA_VERSION
                )
            for name, statement in ProjectRegistryStore._REGISTRY_SCHEMA_SQL.items():
                if name not in existing:
                    connection.execute(statement)
            # Schema v3 anchors the registry's current head even before the
            # first user CAS operation. Older stores are anchored transactionally
            # at their verified migration boundary; legacy receipt history is
            # retained unchanged and the anchor becomes the predecessor for all
            # subsequent v2 receipts.
            if version in (0, 1, 2):
                state = connection.execute(
                    "SELECT schema_version, payload, version FROM registry_state WHERE singleton = 1"
                ).fetchone()
                operation_count = connection.execute(
                    "SELECT COUNT(*) FROM registry_operations"
                ).fetchone()[0]
                if state is None:
                    if operation_count:
                        raise RegistryStoreError(
                            "registry state is missing while operation receipts remain; refusing migration"
                        )
                else:
                    if state["schema_version"] not in (1, 2, ProjectRegistryStore.SCHEMA_VERSION):
                        raise RegistryStoreError(
                            f"unsupported registry state schema version: {state['schema_version']}"
                        )
                    payload = bytes(state["payload"])
                    if hashlib.sha256(payload).hexdigest() != state["version"]:
                        raise RegistryStoreError("stored registry version/hash mismatch")
                    ProjectRegistryStore._decode(payload)
                    ProjectRegistryStore._operation_ledger_digest(connection)
                    ProjectRegistryStore._validate_operation_ledger_state(
                        connection, state, require_anchor=False
                    )
                    anchor = connection.execute(
                        "SELECT operation_id FROM registry_operations WHERE operation_id = ?",
                        (ProjectRegistryStore.GENESIS_OPERATION_ID,),
                    ).fetchone()
                    if anchor is None:
                        previous = connection.execute(
                            "SELECT result_version FROM registry_operations ORDER BY rowid DESC LIMIT 1"
                        ).fetchone()
                        ProjectRegistryStore._insert_genesis_receipt(
                            connection,
                            payload,
                            state["version"],
                            expected_version=previous["result_version"] if previous else None,
                        )
                    connection.execute(
                        "UPDATE registry_state SET schema_version = ? WHERE singleton = 1",
                        (ProjectRegistryStore.SCHEMA_VERSION,),
                    )
                    migrated_state = connection.execute(
                        "SELECT schema_version, payload, version FROM registry_state WHERE singleton = 1"
                    ).fetchone()
                    ProjectRegistryStore._operation_ledger_digest(connection)
                    ProjectRegistryStore._validate_operation_ledger_state(connection, migrated_state)
            connection.execute(f"PRAGMA user_version = {ProjectRegistryStore.SCHEMA_VERSION}")
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RegistryStoreError(f"SQLite integrity check failed: {integrity}")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _decode(payload: bytes) -> dict[str, Any]:
        try:
            registry = json.loads(payload.decode("utf-8"))
            validate_registry(registry)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise RegistryStoreError("stored registry payload is invalid") from exc
        if canonical_registry_bytes(registry) != payload:
            raise RegistryStoreError("stored registry payload is not canonical JSON")
        return registry

    @staticmethod
    def _validate_operation_commit_timestamp(committed_at: Any) -> None:
        # Match the canonical registry timestamp profile before parsing.
        # datetime.fromisoformat() accepts broader ISO-8601 forms (including a
        # space separator and comma fractions) that are not our persisted
        # RFC 3339 UTC receipt contract.
        if (
            type(committed_at) is not str
            or _RFC3339_UTC_TIMESTAMP_RE.fullmatch(committed_at) is None
        ):
            raise RegistryStoreError("operation receipt commit timestamp is malformed")
        try:
            committed_time = datetime.fromisoformat(
                committed_at[:-1] + "+00:00"
            )
        except ValueError as exc:
            raise RegistryStoreError(
                "operation receipt commit timestamp is malformed"
            ) from exc
        if committed_time.utcoffset() is None or committed_time.utcoffset().total_seconds() != 0:
            raise RegistryStoreError("operation receipt commit timestamp is not UTC")

    @staticmethod
    def _operation_ledger_digest(
        connection: sqlite3.Connection, *, exclude_operation_id: str | None = None
    ) -> str:
        """Validate and hash receipts incrementally without materializing the ledger."""
        if exclude_operation_id is None:
            rows = connection.execute(
                "SELECT operation_id, request_hash, result_payload, result_version, "
                "committed_at_utc, expected_version, request_schema_version "
                "FROM registry_operations ORDER BY rowid"
            )
        else:
            rows = connection.execute(
                "SELECT operation_id, request_hash, result_payload, result_version, "
                "committed_at_utc, expected_version, request_schema_version "
                "FROM registry_operations WHERE operation_id != ? ORDER BY rowid",
                (exclude_operation_id,),
            )
        digest = hashlib.sha256()
        previous_result_version: str | None = None
        for row in rows:
            (
                operation_id, request_hash, result_payload, result_version,
                committed_at, expected_version, request_schema_version,
            ) = row
            if type(operation_id) is not str or not operation_id.strip() or len(operation_id) > 128:
                raise RegistryStoreError("operation receipt identity is malformed")
            if (
                type(request_hash) is not str
                or len(request_hash) != 64
                or any(character not in "0123456789abcdef" for character in request_hash)
            ):
                raise RegistryStoreError("operation receipt request hash is malformed")
            if type(result_payload) is not bytes:
                raise RegistryStoreError("operation receipt payload is malformed")
            if (
                type(result_version) is not str
                or len(result_version) != 64
                or any(character not in "0123456789abcdef" for character in result_version)
                or hashlib.sha256(result_payload).hexdigest() != result_version
            ):
                raise RegistryStoreError("operation receipt payload/hash mismatch")
            ProjectRegistryStore._decode(result_payload)
            ProjectRegistryStore._validate_operation_commit_timestamp(committed_at)
            if type(request_schema_version) is not int or request_schema_version not in (0, 1, 2):
                raise RegistryStoreError("operation receipt request schema version is malformed")
            if request_schema_version == 0:
                if operation_id != ProjectRegistryStore.GENESIS_OPERATION_ID:
                    raise RegistryStoreError("registry genesis receipt identity is malformed")
                if expected_version != previous_result_version:
                    raise RegistryStoreError("registry genesis receipt does not anchor the prior registry version")
                if previous_result_version is not None and result_version != previous_result_version:
                    raise RegistryStoreError("registry genesis receipt does not preserve the prior registry head")
                expected_request_hash = hashlib.sha256(
                    b"registry-genesis\0" + result_payload
                ).hexdigest()
                if request_hash != expected_request_hash:
                    raise RegistryStoreError("registry genesis receipt payload binding is invalid")
            elif request_schema_version == 1:
                if operation_id == ProjectRegistryStore.GENESIS_OPERATION_ID or expected_version is not None:
                    raise RegistryStoreError("legacy operation receipt has an unexpected request binding")
            else:
                if operation_id == ProjectRegistryStore.GENESIS_OPERATION_ID:
                    raise RegistryStoreError("operation receipt uses a reserved registry identity")
                if (
                    type(expected_version) is not str
                    or len(expected_version) != 64
                    or any(character not in "0123456789abcdef" for character in expected_version)
                ):
                    raise RegistryStoreError("operation receipt expected version is malformed")
                if (
                    previous_result_version is not None
                    and expected_version != previous_result_version
                ):
                    raise RegistryStoreError(
                        "operation receipt expected version does not continue the prior receipt result"
                    )
                expected_request_hash = hashlib.sha256(
                    expected_version.encode("ascii") + bytes((0,)) + result_payload
                ).hexdigest()
                if request_hash != expected_request_hash:
                    raise RegistryStoreError(
                        "operation receipt request hash does not match its expected version and result"
                    )
            for value in row:
                encoded = (
                    value.encode("utf-8") if type(value) is str
                    else bytes((255,)) if value is None
                    else value.to_bytes(8, "big", signed=False) if type(value) is int
                    else value
                )
                digest.update(len(encoded).to_bytes(8, "big"))
                digest.update(encoded)
            previous_result_version = result_version
        return digest.hexdigest()

    @staticmethod
    def _insert_genesis_receipt(
        connection: sqlite3.Connection,
        payload: bytes,
        version: str,
        *,
        expected_version: str | None,
    ) -> None:
        """Persist a reserved, content-bound anchor for the current registry head."""
        request_hash = hashlib.sha256(b"registry-genesis\0" + payload).hexdigest()
        committed_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        connection.execute(
            "INSERT INTO registry_operations "
            "(operation_id, request_hash, result_payload, result_version, "
            "committed_at_utc, expected_version, request_schema_version) "
            "VALUES (?, ?, ?, ?, ?, ?, 0)",
            (
                ProjectRegistryStore.GENESIS_OPERATION_ID,
                request_hash,
                payload,
                version,
                committed_at,
                expected_version,
            ),
        )

    @staticmethod
    def _validate_operation_ledger_state(
        connection: sqlite3.Connection,
        state: sqlite3.Row | None,
        *,
        require_anchor: bool = True,
    ) -> None:
        """Keep the mutable registry head attached to the validated receipt tail."""
        latest = connection.execute(
            "SELECT result_version FROM registry_operations ORDER BY rowid DESC LIMIT 1"
        ).fetchone()
        anchors = connection.execute(
            "SELECT COUNT(*) FROM registry_operations WHERE operation_id = ?",
            (ProjectRegistryStore.GENESIS_OPERATION_ID,),
        ).fetchone()[0]
        if state is None:
            if latest is not None or anchors:
                raise RegistryStoreError(
                    "registry state is missing while operation receipts remain; refusing to reseed"
                )
            return
        if require_anchor and anchors != 1:
            raise RegistryStoreError(
                "registry initialization anchor is missing or duplicated"
            )
        if latest is not None and latest["result_version"] != state["version"]:
            raise RegistryStoreError(
                "registry state does not match the latest operation receipt"
            )

    def _atomic_snapshot(self, payload: bytes) -> None:
        self.snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=f".{self.snapshot_path.name}.", suffix=".tmp",
            dir=self.snapshot_path.parent,
        )
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary_name, self.snapshot_path)
            unsupported_directory_fsync_errors = {
                errno.EINVAL,
                getattr(errno, "ENOSYS", errno.EINVAL),
                getattr(errno, "ENOTSUP", errno.EINVAL),
                getattr(errno, "EOPNOTSUPP", errno.EINVAL),
            }
            try:
                directory_fd = os.open(self.snapshot_path.parent, os.O_RDONLY)
            except OSError as exc:
                # Windows does not provide the POSIX directory-handle fsync
                # contract and may reject opening a directory through os.open.
                # On POSIX, every directory-open failure is material and must
                # remain visible; unsupported-fsync errors apply only after open.
                if not (os.name == "nt" and exc.errno in {errno.EACCES, errno.EPERM}):
                    raise
            else:
                try:
                    try:
                        os.fsync(directory_fd)
                    except OSError as exc:
                        if exc.errno not in unsupported_directory_fsync_errors:
                            raise
                finally:
                    os.close(directory_fd)
        finally:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass

    def _refresh_snapshot(self, payload: bytes) -> None:
        try:
            self._atomic_snapshot(payload)
        except OSError as exc:
            raise SnapshotRecoveryError(
                "registry transaction is durable in SQLite; JSON snapshot needs recovery"
            ) from exc

    def _refresh_current_snapshot(self) -> tuple[bytes, str]:
        """Refresh from the latest committed state while serializing all writers."""
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect()
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                "SELECT schema_version, payload, version FROM registry_state WHERE singleton = 1"
            ).fetchone()
            if row is None:
                raise RegistryNotInitializedError("registry state is not initialized")
            if row["schema_version"] != self.SCHEMA_VERSION:
                raise RegistryStoreError(
                    f"unsupported registry state schema version: {row['schema_version']}"
                )
            # A self-consistent payload hash is not sufficient: the current
            # projection must still be the head authenticated by the durable
            # operation-receipt chain before it can replace the recovery snapshot.
            self._operation_ledger_digest(connection)
            self._validate_operation_ledger_state(connection, row)
            payload, version = bytes(row["payload"]), row["version"]
            if hashlib.sha256(payload).hexdigest() != version:
                raise RegistryStoreError("stored registry version/hash mismatch")
            self._decode(payload)
            self._refresh_snapshot(payload)
            connection.commit()
            return payload, version
        except Exception as exc:
            if connection is not None:
                try:
                    connection.rollback()
                except sqlite3.Error:
                    pass
            if isinstance(exc, (SnapshotRecoveryError, RegistryStoreError)):
                raise
            if isinstance(exc, sqlite3.Error):
                raise SnapshotRecoveryError(
                    "registry state is committed in SQLite; snapshot refresh could not "
                    "acquire/read the writer-locked state; retry the same operation ID "
                    "or call load() to recover"
                ) from exc
            raise
        finally:
            if connection is not None:
                connection.close()

    def load(
        self, seed_registry: Mapping[str, Any] | None = None
    ) -> RegistryWriteResult:
        """Load current state, initialize once from an explicit seed, and repair snapshot."""
        connection = self._connect()
        seeded = False
        try:
            connection.execute("BEGIN IMMEDIATE")
            # A valid registry row is not sufficient if its idempotency history
            # is already corrupt. Fail closed before exposing or repairing state.
            self._operation_ledger_digest(connection)
            row = connection.execute(
                "SELECT schema_version, payload, version FROM registry_state WHERE singleton = 1"
            ).fetchone()
            if row is None:
                if seed_registry is None:
                    raise RegistryNotInitializedError("initial registry seed is required")
                # Operation receipts are durable evidence of a previously
                # initialized registry. Re-seeding beside them would create a
                # new state history while leaving old idempotency keys replayable.
                prior_operations = connection.execute(
                    "SELECT COUNT(*) FROM registry_operations"
                ).fetchone()[0]
                if prior_operations:
                    raise RegistryStoreError(
                        "registry state is missing while operation receipts remain; "
                        "refusing to reseed"
                    )
                payload = canonical_registry_bytes(seed_registry)
                version = hashlib.sha256(payload).hexdigest()
                connection.execute(
                    "INSERT INTO registry_state(singleton, schema_version, payload, version) "
                    "VALUES (1, ?, ?, ?)",
                    (self.SCHEMA_VERSION, payload, version),
                )
                # SQLite triggers execute inside this transaction. Verify that
                # initialization persisted the exact requested seed before the
                # seed becomes durable or can be used to refresh the snapshot.
                persisted = connection.execute(
                    "SELECT schema_version, payload, version FROM registry_state "
                    "WHERE singleton = 1"
                ).fetchone()
                if (
                    persisted is None
                    or persisted["schema_version"] != self.SCHEMA_VERSION
                    or bytes(persisted["payload"]) != payload
                    or persisted["version"] != version
                    or hashlib.sha256(bytes(persisted["payload"])).hexdigest() != version
                ):
                    raise RegistryStoreError(
                        "registry state changed during seed initialization"
                    )
                self._decode(bytes(persisted["payload"]))
                # The initial seed is itself durable provenance: without an
                # anchor, a valid but substituted state/hash pair is
                # indistinguishable from the original seed before the first CAS.
                self._insert_genesis_receipt(
                    connection, payload, version, expected_version=None
                )
                seeded_operations = connection.execute(
                    "SELECT COUNT(*) FROM registry_operations"
                ).fetchone()[0]
                genesis = connection.execute(
                    "SELECT result_payload, result_version FROM registry_operations "
                    "WHERE operation_id = ?",
                    (self.GENESIS_OPERATION_ID,),
                ).fetchone()
                if (
                    seeded_operations != 1
                    or genesis is None
                    or bytes(genesis["result_payload"]) != payload
                    or genesis["result_version"] != version
                ):
                    raise RegistryStoreError(
                        "operation receipts appeared during registry seed initialization; "
                        "refusing to seed"
                    )
                self._operation_ledger_digest(connection)
                self._validate_operation_ledger_state(connection, persisted)
                seeded = True
            else:
                if row["schema_version"] != self.SCHEMA_VERSION:
                    raise RegistryStoreError(
                        f"unsupported registry state schema version: {row['schema_version']}"
                    )
                payload, version = bytes(row["payload"]), row["version"]
                if hashlib.sha256(payload).hexdigest() != version:
                    raise RegistryStoreError("stored registry version/hash mismatch")
                self._decode(payload)
                self._validate_operation_ledger_state(connection, row)
            if seeded:
                # The initial SQLite state must be durable before snapshot I/O.
                # Otherwise a snapshot failure rolls back the seed and leaves
                # nothing for a later load() to recover.
                connection.commit()
            else:
                # Keep the SQLite writer lock until the recoverable snapshot is
                # refreshed, so an older writer cannot overwrite a newer snapshot.
                self._refresh_snapshot(payload)
                connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()
        if seeded:
            # Refresh from the committed source of truth under the store's
            # serialized recovery path. A failure is recoverable by a later load().
            payload, version = self._refresh_current_snapshot()
        return RegistryWriteResult(self._decode(payload), version, False)

    def apply(
        self,
        candidate_registry: Mapping[str, Any],
        *,
        expected_version: str,
        operation_id: str,
    ) -> RegistryWriteResult:
        """CAS-write one validated candidate; safely replay the same operation ID."""
        if type(operation_id) is not str or not operation_id.strip() or len(operation_id) > 128:
            raise ValueError("operation_id must be a non-empty string of at most 128 characters")
        if operation_id == self.GENESIS_OPERATION_ID:
            raise ValueError("operation_id is reserved for the registry initialization anchor")
        if (
            type(expected_version) is not str
            or len(expected_version) != 64
            or any(character not in "0123456789abcdef" for character in expected_version)
        ):
            raise ValueError("expected_version must be a lowercase SHA-256 hex digest")
        try:
            candidate_payload = canonical_registry_bytes(candidate_registry)
        except (KeyError, TypeError, ValueError) as exc:
            raise RegistryStoreError("candidate registry failed validation") from exc
        request_hash = hashlib.sha256(
            expected_version.encode("ascii") + b"\0" + candidate_payload
        ).hexdigest()
        candidate_version = hashlib.sha256(candidate_payload).hexdigest()

        connection = self._connect()
        replayed = False
        try:
            connection.execute("BEGIN IMMEDIATE")
            # Validate the complete pre-existing receipt ledger even for an
            # idempotent replay, before either replaying or extending history.
            prior_receipts_digest = self._operation_ledger_digest(connection)
            current = connection.execute(
                "SELECT schema_version, payload, version FROM registry_state WHERE singleton = 1"
            ).fetchone()
            if current is None:
                self._validate_operation_ledger_state(connection, current)
                current_payload = None
                current_version = None
            else:
                if current["schema_version"] != self.SCHEMA_VERSION:
                    raise RegistryStoreError(
                        f"unsupported registry state schema version: {current['schema_version']}"
                    )
                current_payload = bytes(current["payload"])
                current_version = hashlib.sha256(current_payload).hexdigest()
                if current_version != current["version"]:
                    raise RegistryStoreError("stored registry version/hash mismatch")
                self._decode(current_payload)
                self._validate_operation_ledger_state(connection, current)
            prior = connection.execute(
                "SELECT request_hash, result_payload, result_version, "
                "expected_version, request_schema_version "
                "FROM registry_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if prior is not None:
                if prior["request_hash"] != request_hash:
                    raise OperationIdentityConflictError(
                        "operation_id was already committed with a different request"
                    )
                payload = bytes(prior["result_payload"])
                version = prior["result_version"]
                if payload != candidate_payload or version != candidate_version:
                    raise RegistryStoreError(
                        "operation receipt result does not match the requested candidate"
                    )
                if hashlib.sha256(payload).hexdigest() != version:
                    raise RegistryStoreError("operation receipt payload/hash mismatch")
                self._decode(payload)
                replayed = True
            else:
                if current is None:
                    raise RegistryNotInitializedError("call load(seed_registry) before apply")
                if current_version != expected_version:
                    raise RegistryConflictError(
                        f"stale registry version: expected {expected_version}, current {current_version}"
                    )
                # Validate the candidate and every transition against the exact
                # current registry before the transaction can commit.
                current_registry = self._decode(current_payload)
                candidate = self._decode(candidate_payload)
                current_generated = datetime.fromisoformat(
                    current_registry["generated_at_utc"][:-1] + "+00:00"
                )
                candidate_generated = datetime.fromisoformat(
                    candidate["generated_at_utc"][:-1] + "+00:00"
                )
                if candidate_generated < current_generated:
                    raise RegistryStoreError(
                        "registry generated_at_utc cannot move backwards"
                    )
                self._validate_identity_continuity(current_registry, candidate)
                connection.execute(
                    "UPDATE registry_state SET payload = ?, version = ? WHERE singleton = 1",
                    (candidate_payload, candidate_version),
                )
                # The receipt chain is ordered by SQLite rowid. Capture the
                # current tail so an AFTER INSERT trigger cannot move the new
                # receipt ahead of its predecessor and commit a broken chain.
                prior_receipt_tail = connection.execute(
                    "SELECT rowid FROM registry_operations ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
                if prior_receipt_tail is None:
                    raise RegistryStoreError(
                        "registry operation ledger has no receipt tail"
                    )
                committed_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                connection.execute(
                    "INSERT INTO registry_operations "
                    "(operation_id, request_hash, result_payload, result_version, "
                    "committed_at_utc, expected_version, request_schema_version) "
                    "VALUES (?, ?, ?, ?, ?, ?, 2)",
                    (
                        operation_id, request_hash, candidate_payload, candidate_version,
                        committed_at, expected_version,
                    ),
                )

                # SQLite triggers and other schema-level side effects execute
                # inside this transaction. Verify both durable records before
                # COMMIT so a trigger cannot silently detach the CAS state from
                # its idempotency receipt.
                persisted = connection.execute(
                    "SELECT schema_version, payload, version FROM registry_state "
                    "WHERE singleton = 1"
                ).fetchone()
                if (
                    persisted is None
                    or persisted["schema_version"] != self.SCHEMA_VERSION
                    or bytes(persisted["payload"]) != candidate_payload
                    or persisted["version"] != candidate_version
                    or hashlib.sha256(bytes(persisted["payload"])).hexdigest()
                    != persisted["version"]
                ):
                    raise RegistryStoreError(
                        "registry state changed during write; refusing commit"
                    )
                self._decode(bytes(persisted["payload"]))

                receipt = connection.execute(
                    "SELECT rowid, request_hash, result_payload, result_version, committed_at_utc, "
                    "expected_version, request_schema_version "
                    "FROM registry_operations WHERE operation_id = ?",
                    (operation_id,),
                ).fetchone()
                if (
                    receipt is None
                    or receipt["rowid"] <= prior_receipt_tail["rowid"]
                    or receipt["request_hash"] != request_hash
                    or bytes(receipt["result_payload"]) != candidate_payload
                    or receipt["result_version"] != candidate_version
                    or receipt["expected_version"] != expected_version
                    or receipt["request_schema_version"] != 2
                    or hashlib.sha256(bytes(receipt["result_payload"])).hexdigest()
                    != receipt["result_version"]
                ):
                    raise RegistryStoreError(
                        "operation receipt changed during write; refusing commit"
                    )
                self._decode(bytes(receipt["result_payload"]))
                # Validate the new receipt's timestamp as well as its payload.
                # The prior-ledger digest intentionally excludes this row so a
                # trigger must not be able to commit a malformed timestamp here.
                self._validate_operation_commit_timestamp(receipt["committed_at_utc"])
                if (
                    self._operation_ledger_digest(
                        connection, exclude_operation_id=operation_id
                    ) != prior_receipts_digest
                ):
                    raise RegistryStoreError(
                        "prior operation receipts changed during write; refusing commit"
                    )
                payload, version = candidate_payload, candidate_version
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

        # Refresh after the durable operation transaction. This helper takes a
        # fresh SQLite write lock and reads the latest committed state, so a
        # slower earlier writer can never overwrite a newer snapshot.
        self._refresh_current_snapshot()
        return RegistryWriteResult(self._decode(payload), version, replayed)

    @staticmethod
    def _validate_identity_continuity(
        current: Mapping[str, Any], candidate: Mapping[str, Any]
    ) -> None:
        previous = {item["project_id"]: item for item in current["projects"]}
        proposed = {item["project_id"]: item for item in candidate["projects"]}
        if not set(previous).issubset(proposed):
            raise RegistryStoreError("existing project IDs are immutable and cannot be removed")
        new_project_ids = set(proposed) - set(previous)
        for project_id in new_project_ids:
            if proposed[project_id]["status"] != "PROPOSED":
                raise RegistryStoreError(
                    f"new projects must start in PROPOSED status: {project_id}"
                )
        for project_id, before in previous.items():
            after = proposed[project_id]
            if after["created_at_utc"] != before["created_at_utc"]:
                raise RegistryStoreError(f"project creation identity changed: {project_id}")
            previous_updated = datetime.fromisoformat(
                before["updated_at_utc"][:-1] + "+00:00"
            )
            proposed_updated = datetime.fromisoformat(
                after["updated_at_utc"][:-1] + "+00:00"
            )
            previous_progress = datetime.fromisoformat(
                before["last_progress_at_utc"][:-1] + "+00:00"
            )
            proposed_progress = datetime.fromisoformat(
                after["last_progress_at_utc"][:-1] + "+00:00"
            )
            if proposed_updated < previous_updated:
                raise RegistryStoreError(
                    f"updated_at_utc cannot move backwards for {project_id}"
                )
            if proposed_progress < previous_progress:
                raise RegistryStoreError(
                    f"last_progress_at_utc cannot move backwards for {project_id}"
                )
            if (
                any(
                    after[field] != before[field]
                    for field in before
                    if field != "updated_at_utc"
                )
                and proposed_updated <= previous_updated
            ):
                raise RegistryStoreError(
                    f"updated_at_utc must advance when project fields change: {project_id}"
                )
            old_status, new_status = before["status"], after["status"]
            if old_status != new_status:
                from .project_registry import ALLOWED_TRANSITIONS
                if new_status not in ALLOWED_TRANSITIONS[old_status]:
                    raise RegistryStoreError(
                        f"invalid lifecycle transition for {project_id}: {old_status} -> {new_status}"
                    )
