"""Append-only, hash-chained event ledger for paper-account state."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any, Iterator
from zoneinfo import ZoneInfo
from .identity_registry import IdentityWeakKeyDictionary, IdentityWeakSet

_GENESIS = "0" * 64

# Keep the constructor-selected path outside the instance so even object-level
# attribute primitives cannot redirect an authenticated ledger to another file.
_LEDGER_DATABASE_PATHS: IdentityWeakKeyDictionary[object, Path] = IdentityWeakKeyDictionary()
_LEDGER_INITIALIZING: IdentityWeakSet[object] = IdentityWeakSet()
_LEDGER_IDENTITY_LOCK = Lock()

# Bound untrusted event payloads before expensive JSON serialization.
MAX_LEDGER_PAYLOAD_BYTES = 1024 * 1024
MAX_LEDGER_PAYLOAD_NODES = 100_000
MAX_LEDGER_PAYLOAD_DEPTH = 64
MAX_LEDGER_IDENTIFIER_BYTES = 256


class LedgerIntegrityError(RuntimeError):
    """Raised when event history is inconsistent or an event id is reused."""


@dataclass(frozen=True, slots=True)
class LedgerEvent:
    sequence: int
    event_id: str
    account_id: str
    event_type: str
    occurred_at: str
    payload: dict[str, Any]
    previous_hash: str
    event_hash: str


class AppendOnlyLedger:
    """SQLite event store with idempotent appends and hash-chain checks.

    The ledger intentionally does not implement portfolio accounting yet.
    Typed financial event schemas and deterministic projections must be added
    and tested before this foundation can represent an operational account.
    """

    # No instance dictionary or writable storage-path slot: the identity lives
    # in a private identity-keyed weak registry and cannot be changed through object APIs.
    __slots__ = ("__weakref__",)

    def __init_subclass__(cls, **kwargs: Any) -> None:
        # The public contract is exact-class only; subclasses could replace
        # properties or methods even when base identity reads are guarded.
        raise TypeError("AppendOnlyLedger does not support subclassing")

    @property
    def database_path(self) -> Path:
        """Return the constructor-selected SQLite path for this ledger."""
        # Enforce the exact-class identity contract before exposing registry state.
        if type(self) is not AppendOnlyLedger:
            raise TypeError("AppendOnlyLedger does not support subclassing")
        with _LEDGER_IDENTITY_LOCK:
            # Recheck after acquiring the lock: a concurrent __class__
            # reassignment while this lookup waited must not pass the guard.
            if type(self) is not AppendOnlyLedger:
                raise TypeError("AppendOnlyLedger does not support subclassing")
            try:
                return _LEDGER_DATABASE_PATHS[self]
            except KeyError as exc:
                raise LedgerIntegrityError(
                    "ledger storage identity is not initialized"
                ) from exc

    def __init__(self, database_path: str | Path):
        # IdentityWeakKeyDictionary and IdentityWeakSet use object identity only.
        # Keep this ledger's identity registry strictly instance-based.
        if type(self) is not AppendOnlyLedger:
            raise TypeError("AppendOnlyLedger does not support subclassing")

        # Reserve this exact instance before any path conversion or filesystem
        # operation. This prevents re-entrant PathLike callbacks and concurrent
        # constructor calls from replacing its storage identity.
        with _LEDGER_IDENTITY_LOCK:
            # Recheck after lock acquisition: __class__ may have changed while
            # this constructor waited, and identity registration is a trust boundary.
            if type(self) is not AppendOnlyLedger:
                raise TypeError("AppendOnlyLedger does not support subclassing")
            if self in _LEDGER_DATABASE_PATHS or self in _LEDGER_INITIALIZING:
                raise LedgerIntegrityError("ledger storage identity is already initialized")
            _LEDGER_INITIALIZING.add(self)

        try:
            # Only accept inert built-in path representations. A custom
            # __fspath__ implementation could otherwise re-enter __init__.
            if type(database_path) not in (str, type(Path())):
                raise TypeError("database_path must be a built-in str or pathlib.Path")
            path = Path(database_path)
            with _LEDGER_IDENTITY_LOCK:
                _LEDGER_DATABASE_PATHS[self] = path
            path.parent.mkdir(parents=True, exist_ok=True)
            AppendOnlyLedger._initialize(self)
        except BaseException:
            with _LEDGER_IDENTITY_LOCK:
                _LEDGER_DATABASE_PATHS.pop(self, None)
            raise
        finally:
            with _LEDGER_IDENTITY_LOCK:
                _LEDGER_INITIALIZING.discard(self)

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            AppendOnlyLedger.database_path.fget(self), timeout=30, isolation_level=None
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 30000")
            connection.execute("PRAGMA foreign_keys = ON")
            # REPLACE normally suppresses delete-trigger execution unless recursive
            # triggers are enabled on this connection. Keep that escape hatch closed.
            connection.execute("PRAGMA recursive_triggers = ON")
            return connection
        except BaseException:
            # The caller cannot enter its closing() context until this method
            # returns. Release the native handle here if connection setup fails,
            # while preserving the original setup exception.
            try:
                connection.close()
            except sqlite3.Error:
                pass
            raise

    @staticmethod
    def _preflight_existing_schema(connection: sqlite3.Connection) -> None:
        """Reject an incompatible ledger object before changing database journal mode."""
        existing = connection.execute(
            "SELECT type, sql FROM sqlite_master WHERE name = 'ledger_events' COLLATE NOCASE"
        ).fetchone()
        if existing is None:
            return
        if existing["type"] != "table":
            raise LedgerIntegrityError("ledger_events object is not a table")

        columns = {
            row["name"]: row for row in connection.execute("PRAGMA table_xinfo(ledger_events)")
        }
        expected = {
            "sequence": ("INTEGER", 0, 1),
            "event_id": ("TEXT", 1, 0),
            "account_id": ("TEXT", 1, 0),
            "event_type": ("TEXT", 1, 0),
            "occurred_at": ("TEXT", 1, 0),
            "payload_json": ("TEXT", 1, 0),
            "previous_hash": ("TEXT", 1, 0),
            "event_hash": ("TEXT", 1, 0),
        }
        if set(columns) != set(expected) or any(
            (
                columns[name]["type"].upper(),
                columns[name]["notnull"],
                columns[name]["pk"],
            ) != shape
            for name, shape in expected.items()
        ):
            raise LedgerIntegrityError("ledger_events schema is incomplete or invalid")

        unique_index_columns: list[tuple[str | None, ...] | None] = []
        for index in connection.execute("PRAGMA index_list(ledger_events)"):
            if not index["unique"]:
                continue
            if index["partial"]:
                unique_index_columns.append(None)
                continue
            indexed_columns = tuple(
                row["name"] for row in connection.execute(
                    "SELECT name FROM pragma_index_info(?)", (index["name"],)
                )
            )
            unique_index_columns.append(indexed_columns)

        required_unique_indexes = {("event_id",), ("event_hash",)}
        observed_unique_indexes = set(unique_index_columns)
        if not required_unique_indexes.issubset(observed_unique_indexes):
            raise LedgerIntegrityError("ledger_events uniqueness constraints are incomplete")
        if (
            len(unique_index_columns) != len(required_unique_indexes)
            or observed_unique_indexes != required_unique_indexes
        ):
            raise LedgerIntegrityError("ledger_events has unexpected unique indexes")

        # Column/index metadata does not expose every SQLite table semantic.
        # In particular, COLLATE NOCASE on account_id changes filtered-read
        # isolation without changing table_xinfo or the uniqueness inventory.
        # Require the canonical DDL after preserving the more specific legacy
        # diagnostics above.
        expected_sql = " ".join(
            """
            CREATE TABLE ledger_events (
                sequence INTEGER PRIMARY KEY,
                event_id TEXT NOT NULL UNIQUE,
                account_id TEXT NOT NULL,
                event_type TEXT NOT NULL,
                occurred_at TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                previous_hash TEXT NOT NULL,
                event_hash TEXT NOT NULL UNIQUE
            )
            """.split()
        ).casefold()
        actual_sql = " ".join((existing["sql"] or "").split()).casefold()
        if actual_sql != expected_sql:
            raise LedgerIntegrityError("ledger_events table definition is not canonical")

    @staticmethod
    def _verify_protection_triggers(
        connection: sqlite3.Connection, *, allow_missing: bool = False
    ) -> None:
        """Reject same-name triggers whose SQL no longer enforces append-only writes."""
        expected = {
            "ledger_events_reject_update": (
                "CREATE TRIGGER ledger_events_reject_update BEFORE UPDATE ON ledger_events "
                "BEGIN SELECT RAISE(ABORT, 'ledger_events is append-only'); END"
            ),
            "ledger_events_reject_delete": (
                "CREATE TRIGGER ledger_events_reject_delete BEFORE DELETE ON ledger_events "
                "BEGIN SELECT RAISE(ABORT, 'ledger_events is append-only'); END"
            ),
        }
        actual = {
            row["name"]: " ".join(row["sql"].split()).casefold()
            for row in connection.execute(
                "SELECT name, sql FROM sqlite_master "
                "WHERE type = 'trigger' AND tbl_name = 'ledger_events' COLLATE NOCASE"
            )
        }
        missing = sorted(set(expected) - set(actual))
        if missing and not allow_missing:
            raise LedgerIntegrityError(
                "append-only protection triggers are missing: " + ", ".join(missing)
            )
        unexpected = sorted(set(actual) - set(expected))
        if unexpected:
            raise LedgerIntegrityError(
                "unexpected trigger attached to ledger_events: " + ", ".join(unexpected)
            )
        for name, definition in expected.items():
            if name not in actual:
                continue
            if actual[name] != " ".join(definition.split()).casefold():
                raise LedgerIntegrityError(
                    f"append-only protection trigger definition is invalid: {name}"
                )

    @staticmethod
    def _enable_wal(connection: sqlite3.Connection) -> None:
        mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if type(mode) is not str or mode.lower() != "wal":
            raise LedgerIntegrityError("ledger SQLite WAL mode could not be enabled")

    def _initialize(self) -> None:
        with closing(AppendOnlyLedger._connect(self)) as connection:
            connection.execute("PRAGMA synchronous = FULL")
            # Reserve the writer before reading schema. This prevents a competing
            # schema writer from changing the objects between preflight and WAL.
            connection.execute("BEGIN IMMEDIATE")
            locking_mode = connection.execute(
                "PRAGMA locking_mode = EXCLUSIVE"
            ).fetchone()[0]
            if type(locking_mode) is not str or locking_mode.lower() != "exclusive":
                raise LedgerIntegrityError(
                    "ledger SQLite exclusive initialization lock unavailable"
                )
            AppendOnlyLedger._preflight_existing_schema(connection)
            AppendOnlyLedger._verify_protection_triggers(connection, allow_missing=True)
            journal_mode = connection.execute(
                "PRAGMA journal_mode"
            ).fetchone()[0]
            if type(journal_mode) is not str:
                raise LedgerIntegrityError("ledger SQLite journal mode is invalid")
            if journal_mode.lower() == "wal":
                # Keep the existing WAL write transaction open through bootstrap.
                AppendOnlyLedger._enable_wal(connection)
            else:
                # BEGIN IMMEDIATE holds only RESERVED in rollback-journal mode.
                # A no-op user_version write forces EXCLUSIVE; exclusive locking
                # mode retains that file lock across COMMIT and WAL conversion.
                user_version = connection.execute(
                    "PRAGMA user_version"
                ).fetchone()[0]
                connection.execute(f"PRAGMA user_version = {user_version}")
                connection.commit()
                AppendOnlyLedger._enable_wal(connection)
                connection.execute("BEGIN IMMEDIATE")

            # Revalidate under the post-transition write transaction before DDL.
            AppendOnlyLedger._preflight_existing_schema(connection)
            AppendOnlyLedger._verify_protection_triggers(connection, allow_missing=True)
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS ledger_events (
                    sequence INTEGER PRIMARY KEY,
                    event_id TEXT NOT NULL UNIQUE,
                    account_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    previous_hash TEXT NOT NULL,
                    event_hash TEXT NOT NULL UNIQUE
                )
                """
            )
            # Install guards on every open so existing databases are upgraded
            # without rewriting their event history.
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS ledger_events_reject_update
                BEFORE UPDATE ON ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END
                """
            )
            connection.execute(
                """
                CREATE TRIGGER IF NOT EXISTS ledger_events_reject_delete
                BEFORE DELETE ON ledger_events
                BEGIN
                    SELECT RAISE(ABORT, 'ledger_events is append-only');
                END
                """
            )
            AppendOnlyLedger._verify_protection_triggers(connection)
            connection.commit()

    @staticmethod
    def _timestamp(value: datetime | None) -> str:
        if value is not None and type(value) is not datetime:
            raise ValueError("occurred_at must be an exact datetime")
        timestamp = value if value is not None else datetime.now(timezone.utc)
        # An exact datetime can still carry caller-defined tzinfo. Reject it
        # before invoking utcoffset()/astimezone() callbacks at the ledger boundary.
        if type(timestamp.tzinfo) not in (timezone, ZoneInfo) or timestamp.utcoffset() is None:
            raise ValueError("occurred_at must use a trusted timezone-aware datetime")
        return timestamp.astimezone(timezone.utc).isoformat(timespec="microseconds")

    @staticmethod
    def _validate_persisted_timestamp(value: str) -> None:
        """Require the exact UTC timestamp representation emitted by _timestamp()."""
        try:
            parsed = datetime.fromisoformat(value)
            if AppendOnlyLedger._timestamp(parsed) != value:
                raise ValueError("timestamp is not in canonical UTC form")
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("occurred_at must be a canonical UTC timestamp") from exc

    @staticmethod
    def _validate_event_metadata(
        event_id: str, account_id: str, event_type: str, occurred_at: str
    ) -> None:
        """Apply the ledger's persisted identity and timestamp contract to event snapshots."""
        for field_name, value in (
            ("event_id", event_id),
            ("account_id", account_id),
            ("event_type", event_type),
        ):
            if type(value) is not str:
                raise ValueError(f"{field_name} must be an exact built-in string")
            # Bound character count before UTF-8 allocation, then enforce the
            # actual byte contract for multibyte identifiers.
            if len(value) > MAX_LEDGER_IDENTIFIER_BYTES:
                raise ValueError(
                    f"{field_name} exceeds supported UTF-8 byte budget "
                    f"({MAX_LEDGER_IDENTIFIER_BYTES})"
                )
            try:
                encoded_size = len(value.encode("utf-8"))
            except UnicodeEncodeError:
                raise ValueError(f"{field_name} must contain valid UTF-8 text") from None
            if encoded_size > MAX_LEDGER_IDENTIFIER_BYTES:
                raise ValueError(
                    f"{field_name} exceeds supported UTF-8 byte budget "
                    f"({MAX_LEDGER_IDENTIFIER_BYTES})"
                )
            if not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")

        if type(occurred_at) is not str:
            raise ValueError("occurred_at must be an exact built-in string")
        AppendOnlyLedger._validate_persisted_timestamp(occurred_at)

    @staticmethod
    def _canonical_payload(payload: dict[str, Any]) -> str:
        if type(payload) is not dict:
            raise TypeError("payload must be an exact built-in dictionary")

        # Snapshot caller-owned containers while validating them. A preflight
        # over the caller's mutable graph followed by json.dumps(payload) leaves
        # a check/use gap: another thread can grow or deepen that graph after
        # the budgets pass but before serialization allocates the JSON string.
        # Build a detached exact-built-in tree and serialize only that tree.
        estimated_bytes = 0
        visited_nodes = 1  # root payload object
        snapshot: dict[str, Any] = {}
        stack: list[tuple[Any, Any, int]] = [(payload, snapshot, 0)]

        def account_string(value: str) -> int:
            if len(value) > MAX_LEDGER_PAYLOAD_BYTES:
                raise ValueError(
                    "payload exceeds supported serialized byte budget "
                    f"({MAX_LEDGER_PAYLOAD_BYTES})"
                )
            try:
                encoded_size = len(value.encode("utf-8"))
            except UnicodeEncodeError:
                raise ValueError("payload must contain valid UTF-8 text") from None
            escaped_size = encoded_size + 2  # JSON string quotes
            for character in value:
                codepoint = ord(character)
                if codepoint in (34, 92):  # quote or backslash
                    escaped_size += 1
                elif codepoint < 0x20:
                    escaped_size += 1 if codepoint in (8, 9, 10, 12, 13) else 5
            return escaped_size

        def snapshot_child(value: Any, depth: int) -> Any:
            nonlocal estimated_bytes
            if depth > MAX_LEDGER_PAYLOAD_DEPTH:
                raise ValueError(
                    "payload exceeds supported nesting depth "
                    f"({MAX_LEDGER_PAYLOAD_DEPTH})"
                )
            value_type = type(value)
            if value_type is dict:
                child_snapshot: dict[str, Any] = {}
                stack.append((value, child_snapshot, depth))
                return child_snapshot
            if value_type is list or value_type is tuple:
                child_snapshot_list: list[Any] = []
                stack.append((value, child_snapshot_list, depth))
                return child_snapshot_list
            if value_type is str:
                estimated_bytes += account_string(value)
                return value
            if value_type is int:
                bits = value.bit_length()
                digits = 1 if bits == 0 else (bits * 30_103 + 99_999) // 100_000
                estimated_bytes += digits + (1 if value < 0 else 0)
                return value
            if value_type is bool:
                estimated_bytes += 4 if value else 5
                return value
            if value_type is type(None):
                estimated_bytes += 4
                return None
            if value_type is float:
                raise ValueError(
                    "payload contains a binary float; store exact financial values as decimal strings"
                )
            raise ValueError(
                "payload contains an unsupported value; use exact built-in JSON types"
            )

        while stack:
            value, target, depth = stack.pop()
            if depth > MAX_LEDGER_PAYLOAD_DEPTH:
                raise ValueError(
                    "payload exceeds supported nesting depth "
                    f"({MAX_LEDGER_PAYLOAD_DEPTH})"
                )
            value_type = type(value)
            if value_type is dict:
                estimated_bytes += 2  # braces
                try:
                    for index, (key, child) in enumerate(dict.items(value)):
                        visited_nodes += 2  # object key and child value
                        if visited_nodes > MAX_LEDGER_PAYLOAD_NODES:
                            raise ValueError(
                                "payload exceeds supported node budget "
                                f"({MAX_LEDGER_PAYLOAD_NODES})"
                            )
                        if type(key) is not str:
                            raise ValueError("payload contains a non-string JSON object key")
                        estimated_bytes += account_string(key) + 1  # key and colon
                        if index:
                            estimated_bytes += 1  # comma
                        target[key] = snapshot_child(child, depth + 1)
                        if estimated_bytes > MAX_LEDGER_PAYLOAD_BYTES:
                            raise ValueError(
                                "payload exceeds supported serialized byte budget "
                                f"({MAX_LEDGER_PAYLOAD_BYTES})"
                            )
                except RuntimeError:
                    # A size-changing concurrent dict mutation invalidates the
                    # traversal. Fail closed rather than serialize a partial view.
                    raise ValueError("payload changed during validation") from None
            elif value_type is list or value_type is tuple:
                estimated_bytes += 2  # brackets
                iterator = (
                    list.__iter__(value) if value_type is list
                    else tuple.__iter__(value)
                )
                for index, child in enumerate(iterator):
                    visited_nodes += 1
                    if visited_nodes > MAX_LEDGER_PAYLOAD_NODES:
                        raise ValueError(
                            "payload exceeds supported node budget "
                            f"({MAX_LEDGER_PAYLOAD_NODES})"
                        )
                    if index:
                        estimated_bytes += 1  # comma
                    target.append(snapshot_child(child, depth + 1))
                    if estimated_bytes > MAX_LEDGER_PAYLOAD_BYTES:
                        raise ValueError(
                            "payload exceeds supported serialized byte budget "
                            f"({MAX_LEDGER_PAYLOAD_BYTES})"
                        )
            else:
                raise ValueError("payload snapshot contains an unsupported container")

            if estimated_bytes > MAX_LEDGER_PAYLOAD_BYTES:
                raise ValueError(
                    "payload exceeds supported serialized byte budget "
                    f"({MAX_LEDGER_PAYLOAD_BYTES})"
                )

        try:
            canonical = json.dumps(
                snapshot,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
        except (TypeError, ValueError) as exc:
            raise ValueError(f"payload must contain finite JSON values: {exc}") from exc
        if len(canonical.encode("utf-8")) > MAX_LEDGER_PAYLOAD_BYTES:
            raise ValueError(
                "payload exceeds supported serialized byte budget "
                f"({MAX_LEDGER_PAYLOAD_BYTES})"
            )
        return canonical

    @staticmethod
    def _preflight_persisted_payload_json(raw: str) -> None:
        """Bound persisted JSON before json.loads can allocate or recurse."""
        if type(raw) is not str:
            raise ValueError("persisted payload must be text")
        if len(raw) > MAX_LEDGER_PAYLOAD_BYTES:
            raise ValueError(
                "payload exceeds supported serialized byte budget "
                f"({MAX_LEDGER_PAYLOAD_BYTES})"
            )
        try:
            if len(raw.encode("utf-8")) > MAX_LEDGER_PAYLOAD_BYTES:
                raise ValueError(
                    "payload exceeds supported serialized byte budget "
                    f"({MAX_LEDGER_PAYLOAD_BYTES})"
                )
        except UnicodeEncodeError:
            raise ValueError("persisted payload must contain valid UTF-8 text") from None

        # Match _canonical_payload(): the root object is depth zero.
        depth = -1
        nodes = 0
        in_string = False
        escaped = False
        previous = None
        for character in raw:
            if in_string:
                if escaped:
                    escaped = False
                elif ord(character) == 92:
                    escaped = True
                elif character == '"':
                    in_string = False
                continue

            if character == '"':
                nodes += 1  # count both object keys and string values
                if previous in (":", ",", "[") and depth + 1 > MAX_LEDGER_PAYLOAD_DEPTH:
                    raise ValueError(
                        "payload exceeds supported nesting depth "
                        f"({MAX_LEDGER_PAYLOAD_DEPTH})"
                    )
                in_string = True
            elif character in "{[":
                if previous in (None, ":", ",", "["):
                    nodes += 1
                depth += 1
                if depth > MAX_LEDGER_PAYLOAD_DEPTH:
                    raise ValueError(
                        "payload exceeds supported nesting depth "
                        f"({MAX_LEDGER_PAYLOAD_DEPTH})"
                    )
            elif character in "}]":
                depth -= 1
            elif character in "-0123456789tfn" and previous in (None, ":", ",", "["):
                nodes += 1
                if depth + 1 > MAX_LEDGER_PAYLOAD_DEPTH:
                    raise ValueError(
                        "payload exceeds supported nesting depth "
                        f"({MAX_LEDGER_PAYLOAD_DEPTH})"
                    )

            if nodes > MAX_LEDGER_PAYLOAD_NODES:
                raise ValueError(
                    "payload exceeds supported node budget "
                    f"({MAX_LEDGER_PAYLOAD_NODES})"
                )
            if not character.isspace():
                previous = character

    @staticmethod
    def _hash_event(
        sequence: int,
        event_id: str,
        account_id: str,
        event_type: str,
        occurred_at: str,
        payload_json: str,
        previous_hash: str,
    ) -> str:
        canonical = json.dumps(
            {
                "sequence": sequence,
                "event_id": event_id,
                "account_id": account_id,
                "event_type": event_type,
                "occurred_at": occurred_at,
                "payload_json": payload_json,
                "previous_hash": previous_hash,
            },
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @staticmethod
    def _to_event(row: sqlite3.Row) -> LedgerEvent:
        return LedgerEvent(
            sequence=int(row["sequence"]),
            event_id=row["event_id"],
            account_id=row["account_id"],
            event_type=row["event_type"],
            occurred_at=row["occurred_at"],
            payload=json.loads(row["payload_json"]),
            previous_hash=row["previous_hash"],
            event_hash=row["event_hash"],
        )

    def append(
        self,
        *,
        event_id: str,
        account_id: str,
        event_type: str,
        payload: dict[str, Any],
        occurred_at: datetime | None = None,
    ) -> LedgerEvent:
        """Append an event; same-id/same-content retries return the original."""
        # Reject a compatible runtime-class replacement before invoking any
        # instance-dispatched validator. The connection factory repeats this
        # check at the SQLite boundary to close reassignment races after entry.
        if type(self) is not AppendOnlyLedger:
            raise TypeError("AppendOnlyLedger does not support subclassing")
        for field_name, value in (
            ("event_id", event_id),
            ("account_id", account_id),
            ("event_type", event_type),
        ):
            if type(value) is not str or not value.strip():
                raise ValueError(f"{field_name} must be a non-empty string")
            try:
                encoded_size = len(value.encode("utf-8"))
            except UnicodeEncodeError:
                raise ValueError(f"{field_name} must contain valid UTF-8 text") from None
            if encoded_size > MAX_LEDGER_IDENTIFIER_BYTES:
                raise ValueError(
                    f"{field_name} exceeds supported UTF-8 byte budget "
                    f"({MAX_LEDGER_IDENTIFIER_BYTES})"
                )

        payload_json = AppendOnlyLedger._canonical_payload(payload)
        # An explicitly supplied event time is part of the idempotency identity.
        # An omitted time on retry means "replay the original event", not "now".
        requested_timestamp = AppendOnlyLedger._timestamp(occurred_at) if occurred_at is not None else None
        with closing(AppendOnlyLedger._connect(self)) as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT * FROM ledger_events WHERE event_id = ?", (event_id,)
            ).fetchone()
            if existing is not None:
                same_content = (
                    existing["account_id"] == account_id
                    and existing["event_type"] == event_type
                    and existing["payload_json"] == payload_json
                    and (
                        requested_timestamp is None
                        or existing["occurred_at"] == requested_timestamp
                    )
                )
                AppendOnlyLedger._verify_integrity_connection(connection)
                connection.execute("COMMIT")
                if not same_content:
                    raise LedgerIntegrityError(
                        "event_id was already used with different account, type, payload or timestamp"
                    )
                return AppendOnlyLedger._to_event(existing)

            # A new append must not extend a history that was modified offline
            # or by a privileged writer after the SQL append-only guards ran.
            AppendOnlyLedger._verify_integrity_connection(connection)
            last = connection.execute(
                "SELECT sequence, event_hash FROM ledger_events ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            sequence = int(last["sequence"]) + 1 if last is not None else 1
            previous_hash = last["event_hash"] if last is not None else _GENESIS
            timestamp = requested_timestamp or AppendOnlyLedger._timestamp(None)
            event_hash = AppendOnlyLedger._hash_event(
                sequence, event_id, account_id, event_type, timestamp, payload_json, previous_hash
            )
            connection.execute(
                """
                INSERT INTO ledger_events(
                    sequence, event_id, account_id, event_type, occurred_at,
                    payload_json, previous_hash, event_hash
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sequence, event_id, account_id, event_type, timestamp,
                 payload_json, previous_hash, event_hash),
            )
            # SQLite AFTER INSERT triggers execute before this transaction commits.
            # Bind the durable row to the exact candidate, not merely a
            # self-consistent digest: a trigger could replace both payload and
            # hash and otherwise make the tampered event appear valid.
            persisted = connection.execute(
                """
                SELECT sequence, event_id, account_id, event_type, occurred_at,
                       payload_json, previous_hash, event_hash
                FROM ledger_events WHERE event_id = ?
                """,
                (event_id,),
            ).fetchone()
            expected_row = (
                sequence, event_id, account_id, event_type, timestamp,
                payload_json, previous_hash, event_hash,
            )
            if persisted is None:
                raise LedgerIntegrityError("ledger event disappeared during append")
            persisted_row = tuple(persisted[name] for name in (
                "sequence", "event_id", "account_id", "event_type", "occurred_at",
                "payload_json", "previous_hash", "event_hash",
            ))
            if persisted_row != expected_row:
                raise LedgerIntegrityError("ledger event changed during append")
            calculated_hash = AppendOnlyLedger._hash_event(
                persisted["sequence"], persisted["event_id"], persisted["account_id"],
                persisted["event_type"], persisted["occurred_at"], persisted["payload_json"],
                persisted["previous_hash"],
            )
            if calculated_hash != persisted["event_hash"]:
                raise LedgerIntegrityError("ledger event hash mismatch after append")
            # Other AFTER INSERT triggers can create additional rows as side effects.
            # The pre-insert chain was contiguous, so the post-trigger row count
            # must equal the candidate sequence before the transaction can commit.
            persisted_count = connection.execute(
                "SELECT COUNT(*) FROM ledger_events"
            ).fetchone()[0]
            if persisted_count != sequence:
                raise LedgerIntegrityError("ledger append produced unexpected additional rows")
            # Also authenticate the complete post-trigger chain before commit.
            AppendOnlyLedger._verify_integrity_connection(connection)
            connection.execute("COMMIT")

        return LedgerEvent(
            sequence, event_id, account_id, event_type, timestamp,
            json.loads(payload_json), previous_hash, event_hash
        )

    @contextmanager
    def verified_event_stream(
        self, account_id: str | None = None
    ) -> Iterator[tuple[Iterator[LedgerEvent], int, str]]:
        """Yield verified events and their terminal anchor from one SQLite snapshot.

        The complete hash chain is authenticated before replay begins. Rows are
        then decoded incrementally while the same read transaction remains open,
        avoiding a second in-memory copy of every event and payload during account
        projection. The terminal anchor is read from that same snapshot.
        """
        with closing(AppendOnlyLedger._connect(self)) as connection:
            connection.execute("BEGIN")
            AppendOnlyLedger._verify_integrity_connection(connection)
            anchor = connection.execute(
                "SELECT sequence, event_hash FROM ledger_events "
                "ORDER BY sequence DESC LIMIT 1"
            ).fetchone()
            final_sequence = anchor["sequence"] if anchor is not None else 0
            final_hash = anchor["event_hash"] if anchor is not None else _GENESIS
            if account_id is None:
                cursor = connection.execute(
                    "SELECT * FROM ledger_events ORDER BY sequence"
                )
            else:
                cursor = connection.execute(
                    "SELECT * FROM ledger_events WHERE account_id = ? ORDER BY sequence",
                    (account_id,),
                )

            def stream() -> Iterator[LedgerEvent]:
                for row in cursor:
                    yield AppendOnlyLedger._to_event(row)

            yield stream(), final_sequence, final_hash

    def events(self, account_id: str | None = None) -> list[LedgerEvent]:
        with closing(AppendOnlyLedger._connect(self)) as connection:
            # Authenticate the complete ledger and its append-only guards on the
            # same read snapshot as the returned rows. A filtered read must not
            # hide corruption elsewhere in the global hash chain.
            connection.execute("BEGIN")
            AppendOnlyLedger._verify_integrity_connection(connection)
            if account_id is None:
                rows = connection.execute(
                    "SELECT * FROM ledger_events ORDER BY sequence"
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT * FROM ledger_events WHERE account_id = ? ORDER BY sequence",
                    (account_id,),
                ).fetchall()
            return [AppendOnlyLedger._to_event(row) for row in rows]

    @classmethod
    def _verify_integrity_connection(cls, connection: sqlite3.Connection) -> bool:
        """Verify schema, append-only guards and the complete hash chain on one snapshot."""
        # Revalidate structural constraints on every integrity boundary: a privileged
        # offline schema replacement can preserve rows and trigger names while
        # silently removing the uniqueness guarantees checked only at open time.
        cls._preflight_existing_schema(connection)
        cls._verify_protection_triggers(connection)

        expected_sequence = 1
        expected_previous_hash = _GENESIS
        # Iterate the SQLite cursor directly. Integrity checks must remain
        # linear in history length, but retaining every row and payload at once
        # makes append/verification memory grow with the lifetime of the ledger.
        for row in connection.execute(
            "SELECT * FROM ledger_events ORDER BY sequence"
        ):
            # The INTEGER PRIMARY KEY is a rowid alias and SQLite enforces
            # integer storage for it. Keep the integrity boundary explicit
            # rather than coercing an unexpected driver value into the hash.
            if type(row["sequence"]) is not int:
                raise LedgerIntegrityError(
                    f"invalid sequence storage type at row {expected_sequence}"
                )
            for field_name in (
                "event_id", "account_id", "event_type", "occurred_at",
                "payload_json", "previous_hash", "event_hash",
            ):
                if type(row[field_name]) is not str:
                    raise LedgerIntegrityError(
                        f"invalid {field_name} storage type at row {expected_sequence}"
                    )
            for field_name in ("event_id", "account_id", "event_type"):
                value = row[field_name]
                if not value.strip():
                    raise LedgerIntegrityError(
                        f"invalid {field_name} value at sequence {expected_sequence}"
                    )
                try:
                    identifier_size = len(value.encode("utf-8"))
                except UnicodeEncodeError as exc:
                    raise LedgerIntegrityError(
                        f"invalid {field_name} UTF-8 at sequence {expected_sequence}"
                    ) from exc
                if identifier_size > MAX_LEDGER_IDENTIFIER_BYTES:
                    raise LedgerIntegrityError(
                        f"invalid {field_name} value at sequence {expected_sequence}: "
                        "exceeds supported UTF-8 byte budget "
                        f"({MAX_LEDGER_IDENTIFIER_BYTES})"
                    )
            try:
                cls._validate_persisted_timestamp(row["occurred_at"])
            except ValueError as exc:
                raise LedgerIntegrityError(
                    f"invalid occurred_at at sequence {expected_sequence}: {exc}"
                ) from exc
            sequence = row["sequence"]
            if sequence != expected_sequence:
                raise LedgerIntegrityError(
                    f"sequence gap: expected {expected_sequence}, found {sequence}"
                )
            if row["previous_hash"] != expected_previous_hash:
                raise LedgerIntegrityError(f"broken hash link at sequence {sequence}")
            # A matching digest authenticates bytes, not the payload's domain
            # shape. Validate persisted JSON through the same canonical contract
            # used by append() before exposing it as a LedgerEvent.
            try:
                cls._preflight_persisted_payload_json(row["payload_json"])
                payload = json.loads(row["payload_json"])
                canonical_payload = cls._canonical_payload(payload)
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise LedgerIntegrityError(
                    f"invalid ledger payload at sequence {sequence}: {exc}"
                ) from exc
            if canonical_payload != row["payload_json"]:
                raise LedgerIntegrityError(
                    f"non-canonical ledger payload at sequence {sequence}"
                )
            calculated = cls._hash_event(
                sequence,
                row["event_id"],
                row["account_id"],
                row["event_type"],
                row["occurred_at"],
                row["payload_json"],
                row["previous_hash"],
            )
            if calculated != row["event_hash"]:
                raise LedgerIntegrityError(f"event digest mismatch at sequence {sequence}")
            expected_sequence += 1
            expected_previous_hash = calculated
        return True

    def verify_integrity(self) -> bool:
        """Verify schema, guards and the hash chain on one consistent read snapshot."""
        with closing(AppendOnlyLedger._connect(self)) as connection:
            # Keep schema, trigger and event checks in one SQLite snapshot. Without
            # an explicit read transaction, each SELECT in autocommit mode can see
            # a different database state if an offline writer replaces the schema
            # between the preflight and the hash-chain query.
            connection.execute("BEGIN")
            return AppendOnlyLedger._verify_integrity_connection(connection)
