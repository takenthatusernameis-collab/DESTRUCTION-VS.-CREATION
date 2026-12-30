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
import hashlib
import json
import math
import os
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


class SnapshotRecoveryError(RegistryStoreError):
    """The SQLite commit succeeded but the JSON snapshot could not be refreshed."""


@dataclass(frozen=True)
class RegistryWriteResult:
    registry: dict[str, Any]
    version: str
    replayed: bool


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

    SCHEMA_VERSION = 1
    MAX_BUSY_TIMEOUT_MILLISECONDS = 2_147_483_647

    def __init__(
        self,
        database_path: str | os.PathLike[str],
        snapshot_path: str | os.PathLike[str],
        *,
        timeout_seconds: float = 30.0,
    ) -> None:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)):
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
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = %d" % self._busy_timeout_milliseconds)
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA synchronous = FULL")
        return connection

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            # Reject unknown database versions before changing journal mode or
            # creating tables. A newer schema must remain untouched by an older
            # client that cannot safely interpret or migrate it.
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, self.SCHEMA_VERSION):
                raise RegistryStoreError(f"unsupported store schema version: {version}")
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS registry_state (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    schema_version INTEGER NOT NULL,
                    payload BLOB NOT NULL,
                    version TEXT NOT NULL CHECK (length(version) = 64)
                );
                CREATE TABLE IF NOT EXISTS registry_operations (
                    operation_id TEXT PRIMARY KEY,
                    request_hash TEXT NOT NULL CHECK (length(request_hash) = 64),
                    result_payload BLOB NOT NULL,
                    result_version TEXT NOT NULL CHECK (length(result_version) = 64),
                    committed_at_utc TEXT NOT NULL
                );
                """
            )
            connection.execute(f"PRAGMA user_version = {self.SCHEMA_VERSION}")
            integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
            if integrity != "ok":
                raise RegistryStoreError(f"SQLite integrity check failed: {integrity}")
        finally:
            connection.close()

    @staticmethod
    def _decode(payload: bytes) -> dict[str, Any]:
        try:
            registry = json.loads(payload.decode("utf-8"))
            validate_registry(registry)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
            raise RegistryStoreError("stored registry payload is invalid") from exc
        return registry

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
            try:
                directory_fd = os.open(self.snapshot_path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                # Some platforms do not support fsync on directory handles.
                pass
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
            row = connection.execute(
                "SELECT schema_version, payload, version FROM registry_state WHERE singleton = 1"
            ).fetchone()
            if row is None:
                if seed_registry is None:
                    raise RegistryNotInitializedError("initial registry seed is required")
                payload = canonical_registry_bytes(seed_registry)
                version = hashlib.sha256(payload).hexdigest()
                connection.execute(
                    "INSERT INTO registry_state(singleton, schema_version, payload, version) "
                    "VALUES (1, ?, ?, ?)",
                    (self.SCHEMA_VERSION, payload, version),
                )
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
        if not isinstance(operation_id, str) or not operation_id.strip() or len(operation_id) > 128:
            raise ValueError("operation_id must be a non-empty string of at most 128 characters")
        if (
            not isinstance(expected_version, str)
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
            prior = connection.execute(
                "SELECT request_hash, result_payload, result_version "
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
                if hashlib.sha256(payload).hexdigest() != version:
                    raise RegistryStoreError("operation receipt payload/hash mismatch")
                self._decode(payload)
                replayed = True
            else:
                current = connection.execute(
                    "SELECT schema_version, payload, version FROM registry_state WHERE singleton = 1"
                ).fetchone()
                if current is None:
                    raise RegistryNotInitializedError("call load(seed_registry) before apply")
                if current["schema_version"] != self.SCHEMA_VERSION:
                    raise RegistryStoreError(
                        f"unsupported registry state schema version: {current['schema_version']}"
                    )
                current_payload = bytes(current["payload"])
                current_version = hashlib.sha256(current_payload).hexdigest()
                if current_version != current["version"]:
                    raise RegistryStoreError("stored registry version/hash mismatch")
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
                committed_at = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                connection.execute(
                    "INSERT INTO registry_operations "
                    "(operation_id, request_hash, result_payload, result_version, committed_at_utc) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (operation_id, request_hash, candidate_payload, candidate_version, committed_at),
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
            for field in ("updated_at_utc", "last_progress_at_utc"):
                previous_time = datetime.fromisoformat(before[field][:-1] + "+00:00")
                proposed_time = datetime.fromisoformat(after[field][:-1] + "+00:00")
                if proposed_time < previous_time:
                    raise RegistryStoreError(f"{field} cannot move backwards for {project_id}")
            old_status, new_status = before["status"], after["status"]
            if old_status != new_status:
                from .project_registry import ALLOWED_TRANSITIONS
                if new_status not in ALLOWED_TRANSITIONS[old_status]:
                    raise RegistryStoreError(
                        f"invalid lifecycle transition for {project_id}: {old_status} -> {new_status}"
                    )
