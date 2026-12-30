"""Atomic SQLite persistence for resumable Polymarket Gamma scans.

The store persists each raw page, parsed identities, provenance receipt and
next checkpoint in one transaction. It is a catalogue store, not an order or
account ledger.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any
from contextlib import closing
from pathlib import Path

from .polymarket import (
    EventIdentity, GammaDiscoveryError, GammaScanPage, MarketIdentity,
)


class GammaStoreError(RuntimeError):
    """Raised when a Gamma page cannot be committed without data loss."""


class GammaDiscoveryStore:
    """Durable, idempotent storage for one or more Gamma keyset scans."""

    def __init__(self, database_path: str | Path, *, read_only: bool = False):
        self.database_path = Path(database_path)
        self.read_only = bool(read_only)
        if self.read_only:
            if not self.database_path.is_file():
                raise GammaStoreError("read-only catalogue database does not exist")
        else:
            self.database_path.parent.mkdir(parents=True, exist_ok=True)
            self._initialize()

    def _connect(self) -> sqlite3.Connection:
        if self.read_only:
            # URI mode=ro prevents accidental database/schema creation in
            # forensic summary paths. SQLite still reads a valid WAL snapshot.
            uri = self.database_path.resolve().as_uri() + "?mode=ro"
            connection = sqlite3.connect(
                uri, uri=True, timeout=30, isolation_level=None
            )
        else:
            connection = sqlite3.connect(
                self.database_path, timeout=30, isolation_level=None
            )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _connect_readonly(self) -> sqlite3.Connection:
        """Open an existing catalogue DB without schema/WAL initialization or writes."""
        if not self.database_path.is_file():
            raise FileNotFoundError(f"Gamma checkpoint database does not exist: {self.database_path}")
        connection = sqlite3.connect(
            f"{self.database_path.resolve().as_uri()}?mode=ro",
            uri=True, timeout=30, isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA query_only = ON")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = FULL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS gamma_scans (
                    scan_id TEXT PRIMARY KEY,
                    collection TEXT NOT NULL CHECK(collection IN ('events','markets')),
                    protocol_version TEXT NOT NULL CHECK(protocol_version IN ('v1','v2')),
                    closed INTEGER NOT NULL CHECK(closed IN (0,1)),
                    page_size INTEGER NOT NULL CHECK(page_size > 0),
                    checkpoint_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS gamma_pages (
                    scan_id TEXT NOT NULL REFERENCES gamma_scans(scan_id),
                    page_number INTEGER NOT NULL CHECK(page_number > 0),
                    request_cursor TEXT,
                    next_cursor TEXT,
                    raw_json TEXT NOT NULL,
                    raw_sha256 TEXT NOT NULL,
                    receipt_json TEXT NOT NULL,
                    retrieved_at TEXT NOT NULL,
                    PRIMARY KEY(scan_id, page_number),
                    UNIQUE(scan_id, raw_sha256)
                );
                CREATE TABLE IF NOT EXISTS gamma_events (
                    scan_id TEXT NOT NULL REFERENCES gamma_scans(scan_id),
                    event_id TEXT NOT NULL,
                    raw_json TEXT NOT NULL,
                    raw_sha256 TEXT NOT NULL,
                    PRIMARY KEY(scan_id, event_id)
                );
                CREATE TABLE IF NOT EXISTS gamma_markets (
                    scan_id TEXT NOT NULL REFERENCES gamma_scans(scan_id),
                    market_id TEXT NOT NULL,
                    protocol_version TEXT NOT NULL,
                    condition_id TEXT,
                    raw_json TEXT NOT NULL,
                    raw_sha256 TEXT NOT NULL,
                    PRIMARY KEY(scan_id, market_id)
                );
                CREATE TABLE IF NOT EXISTS gamma_rejected_records (
                    scan_id TEXT NOT NULL REFERENCES gamma_scans(scan_id),
                    page_number INTEGER NOT NULL,
                    item_index INTEGER NOT NULL,
                    raw_json TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    PRIMARY KEY(scan_id, page_number, item_index),
                    FOREIGN KEY(scan_id, page_number)
                        REFERENCES gamma_pages(scan_id, page_number)
                );
                CREATE TABLE IF NOT EXISTS gamma_market_events (
                    scan_id TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    PRIMARY KEY(scan_id, market_id, event_id),
                    FOREIGN KEY(scan_id, market_id)
                        REFERENCES gamma_markets(scan_id, market_id),
                    FOREIGN KEY(scan_id, event_id)
                        REFERENCES gamma_events(scan_id, event_id)
                );
                CREATE TABLE IF NOT EXISTS gamma_tokens (
                    scan_id TEXT NOT NULL,
                    market_id TEXT NOT NULL,
                    outcome TEXT NOT NULL,
                    identifier_kind TEXT NOT NULL CHECK(identifier_kind IN ('ctf_token_id','protocol_v2_position_id')),
                    identifier_value TEXT NOT NULL,
                    token_id TEXT,
                    PRIMARY KEY(scan_id, market_id, outcome),
                    UNIQUE(scan_id, identifier_kind, identifier_value),
                    FOREIGN KEY(scan_id, market_id)
                        REFERENCES gamma_markets(scan_id, market_id)
                );
            """)
            # Additive, transactional migration for pre-typed catalogue databases.
            columns = {row["name"] for row in db.execute("PRAGMA table_info(gamma_tokens)")}
            if "identifier_kind" not in columns:
                try:
                    db.execute("BEGIN IMMEDIATE")
                    db.execute("ALTER TABLE gamma_tokens RENAME TO gamma_tokens_legacy")
                    db.execute("""CREATE TABLE gamma_tokens (
                        scan_id TEXT NOT NULL, market_id TEXT NOT NULL, outcome TEXT NOT NULL,
                        identifier_kind TEXT NOT NULL CHECK(identifier_kind IN ('ctf_token_id','protocol_v2_position_id')),
                        identifier_value TEXT NOT NULL, token_id TEXT,
                        PRIMARY KEY(scan_id, market_id, outcome),
                        UNIQUE(scan_id, identifier_kind, identifier_value),
                        FOREIGN KEY(scan_id, market_id) REFERENCES gamma_markets(scan_id, market_id)
                    )""")
                    db.execute("""INSERT INTO gamma_tokens
                        (scan_id,market_id,outcome,identifier_kind,identifier_value,token_id)
                        SELECT scan_id,market_id,outcome,'ctf_token_id',token_id,token_id
                        FROM gamma_tokens_legacy""")
                    db.execute("DROP TABLE gamma_tokens_legacy")
                    db.execute("COMMIT")
                except Exception:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise

    @staticmethod
    def scan_id(collection: str, protocol_version: str, closed: bool,
                 page_size: int) -> str:
        if collection not in {"events", "markets"} or protocol_version not in {"v1", "v2"}:
            raise GammaStoreError("invalid scan collection or protocol version")
        if type(closed) is not bool or isinstance(page_size, bool) or not isinstance(page_size, int) or page_size <= 0:
            raise GammaStoreError("invalid scan filter or page size")
        return f"{collection}:{protocol_version}:closed={int(closed)}:limit={page_size}"

    @staticmethod
    def _canonical_hash(raw_json: str) -> str:
        try:
            value = json.loads(raw_json)
            canonical = json.dumps(value, sort_keys=True, separators=(",", ":"),
                                   ensure_ascii=False, allow_nan=False)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise GammaStoreError("page raw_json is not valid canonical JSON") from exc
        if canonical != raw_json:
            raise GammaStoreError("page raw_json is not canonical")
        return hashlib.sha256(raw_json.encode("utf-8")).hexdigest()

    def load_checkpoint(self, collection: str, protocol_version: str,
                        *, closed: bool, page_size: int):
        """Return the persisted GammaCheckpoint, or None before the first page."""
        from .polymarket import GammaCheckpoint
        scan_id = self.scan_id(collection, protocol_version, closed, page_size)
        with closing(self._connect()) as db:
            row = db.execute(
                "SELECT checkpoint_json FROM gamma_scans WHERE scan_id = ?",
                (scan_id,),
            ).fetchone()
        return GammaCheckpoint.from_json(row["checkpoint_json"]) if row else None

    def save_checkpoint(self, checkpoint) -> None:
        """Persist a reduced request limit without advancing the scan cursor.

        This checkpoint is deliberately allowed to change only the effective
        page size. Page counters, hashes, fingerprints and cursor state must
        remain identical to the last durable state.
        """
        from .polymarket import GammaCheckpoint
        if not isinstance(checkpoint, GammaCheckpoint):
            raise GammaStoreError("adaptive checkpoint has the wrong type")
        try:
            checkpoint.validate()
            encoded = checkpoint.to_json()
        except GammaDiscoveryError as exc:
            raise GammaStoreError(str(exc)) from exc

        scan_id = self.scan_id(
            checkpoint.collection, checkpoint.protocol_version,
            checkpoint.closed, checkpoint.page_size,
        )
        updated_at = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
                current = db.execute(
                    "SELECT checkpoint_json FROM gamma_scans WHERE scan_id = ?",
                    (scan_id,),
                ).fetchone()
                if current is None:
                    if (checkpoint.pages_completed != 0
                            or checkpoint.records_seen != 0
                            or checkpoint.duplicate_records != 0
                            or checkpoint.rejected_records != 0
                            or checkpoint.after_cursor is not None
                            or checkpoint.seen_fingerprints
                            or checkpoint.page_hashes
                            or checkpoint.cursor_history
                            or checkpoint.complete):
                        raise GammaStoreError(
                            "initial adaptive checkpoint cannot contain scan progress"
                        )
                    db.execute(
                        """INSERT INTO gamma_scans
                        (scan_id, collection, protocol_version, closed, page_size,
                         checkpoint_json, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)""",
                        (scan_id, checkpoint.collection, checkpoint.protocol_version,
                         int(checkpoint.closed), checkpoint.page_size, encoded, updated_at),
                    )
                else:
                    prior = GammaCheckpoint.from_json(current["checkpoint_json"])
                    same_progress = (
                        prior.collection == checkpoint.collection
                        and prior.protocol_version == checkpoint.protocol_version
                        and prior.closed == checkpoint.closed
                        and prior.page_size == checkpoint.page_size
                        and prior.after_cursor == checkpoint.after_cursor
                        and prior.pages_completed == checkpoint.pages_completed
                        and prior.records_seen == checkpoint.records_seen
                        and prior.duplicate_records == checkpoint.duplicate_records
                        and prior.rejected_records == checkpoint.rejected_records
                        and prior.seen_fingerprints == checkpoint.seen_fingerprints
                        and prior.page_hashes == checkpoint.page_hashes
                        and prior.cursor_history == checkpoint.cursor_history
                        and prior.complete == checkpoint.complete
                    )
                    prior_limit = prior.effective_page_size or prior.page_size
                    next_limit = checkpoint.effective_page_size or checkpoint.page_size
                    if prior.complete or not same_progress:
                        raise GammaStoreError(
                            "adaptive checkpoint must preserve the durable cursor and scan progress"
                        )
                    if next_limit >= prior_limit:
                        raise GammaStoreError(
                            "adaptive checkpoint may only lower the effective page size"
                        )
                    db.execute(
                        "UPDATE gamma_scans SET checkpoint_json = ?, updated_at = ? WHERE scan_id = ?",
                        (encoded, updated_at, scan_id),
                    )
                db.execute("COMMIT")
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def save_page(self, page: GammaScanPage) -> dict[str, float]:
        """Atomically persist one page and return bounded serialization/write timings."""
        receipt = page.receipt
        checkpoint = page.checkpoint
        try:
            checkpoint.validate()
            digest = self._canonical_hash(page.raw_json)
        except (GammaDiscoveryError, GammaStoreError) as exc:
            raise GammaStoreError(str(exc)) from exc
        if (receipt.page_sha256 != digest or not checkpoint.page_hashes
                or checkpoint.page_hashes[-1] != digest):
            raise GammaStoreError("page, receipt and checkpoint hashes do not agree")
        if (receipt.next_cursor != checkpoint.after_cursor
                or checkpoint.pages_completed < 1
                or receipt.item_count != receipt.unique_count + receipt.duplicate_count + receipt.rejected_count
                or receipt.unique_count != len(page.records)
                or receipt.rejected_count != len(page.rejected_records)):
            raise GammaStoreError("page receipt counters or cursor do not match the checkpoint")
        if (isinstance(receipt.request_limit, bool)
                or not isinstance(receipt.request_limit, int)
                or receipt.request_limit < 1
                or receipt.request_limit > checkpoint.page_size
                or receipt.item_count > receipt.request_limit):
            raise GammaStoreError("page receipt request_limit is inconsistent with the scan")
        attempts = receipt.request_attempts
        if (not isinstance(attempts, tuple) or not attempts
                or any(isinstance(value, bool) or not isinstance(value, int) or value < 1
                       or value > checkpoint.page_size for value in attempts)
                or attempts[-1] != receipt.request_limit
                or isinstance(receipt.size_limit_failures, bool)
                or not isinstance(receipt.size_limit_failures, int)
                or receipt.size_limit_failures < 0
                or receipt.size_limit_failures != len(attempts) - 1):
            raise GammaStoreError("page receipt request-attempt history is inconsistent")
        if any(current != max(1, previous // 2)
               for previous, current in zip(attempts, attempts[1:])):
            raise GammaStoreError("page receipt adaptive limits do not follow safe halving")
        if (receipt.source_host != "gamma-api.polymarket.com"
                or receipt.endpoint not in {"/events/keyset", "/markets/keyset"}
                or receipt.protocol_version != checkpoint.protocol_version
                or receipt.closed != checkpoint.closed
                or receipt.endpoint != f"/{checkpoint.collection}/keyset"
                or receipt.scan_complete != checkpoint.complete):
            raise GammaStoreError("page receipt does not match the scan checkpoint")
        expected_types = EventIdentity if checkpoint.collection == "events" else MarketIdentity
        if any(not isinstance(record, expected_types) for record in page.records):
            raise GammaStoreError("page contains records from the wrong collection")
        scan_id = self.scan_id(
            checkpoint.collection, checkpoint.protocol_version,
            checkpoint.closed, checkpoint.page_size,
        )
        page_number = checkpoint.pages_completed
        checkpoint_started = time.perf_counter_ns()
        checkpoint_json = checkpoint.to_json()
        checkpoint_serialization_ms = round(
            (time.perf_counter_ns() - checkpoint_started) / 1_000_000, 3
        )
        receipt_started = time.perf_counter_ns()
        receipt_json = json.dumps({
            "source_host": receipt.source_host, "endpoint": receipt.endpoint,
            "protocol_version": receipt.protocol_version, "closed": receipt.closed,
            "request_cursor": receipt.request_cursor, "next_cursor": receipt.next_cursor,
            "retrieved_at": receipt.retrieved_at, "page_sha256": receipt.page_sha256,
            "request_limit": receipt.request_limit,
            "item_count": receipt.item_count, "unique_count": receipt.unique_count,
            "duplicate_count": receipt.duplicate_count, "rejected_count": receipt.rejected_count,
            "scan_complete": receipt.scan_complete,
            "request_attempts": list(receipt.request_attempts),
            "size_limit_failures": receipt.size_limit_failures,
        }, sort_keys=True, separators=(",", ":"))
        receipt_serialization_ms = round(
            (time.perf_counter_ns() - receipt_started) / 1_000_000, 3
        )

        with closing(self._connect()) as db:
            transaction_started = time.perf_counter_ns()
            try:
                db.execute("BEGIN IMMEDIATE")
                current = db.execute(
                    "SELECT checkpoint_json FROM gamma_scans WHERE scan_id = ?",
                    (scan_id,),
                ).fetchone()
                if current is None:
                    if page_number != 1 or receipt.request_cursor is not None:
                        raise GammaStoreError("first persisted page must start at the initial cursor")
                else:
                    from .polymarket import GammaCheckpoint
                    prior = GammaCheckpoint.from_json(current["checkpoint_json"])
                    if prior.complete:
                        raise GammaStoreError("cannot append a page to a completed scan")
                    if (prior.pages_completed + 1 != page_number
                            or prior.after_cursor != receipt.request_cursor):
                        raise GammaStoreError("page does not continue the persisted cursor checkpoint")
                db.execute(
                    """INSERT INTO gamma_scans
                    (scan_id, collection, protocol_version, closed, page_size, checkpoint_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(scan_id) DO UPDATE SET
                    checkpoint_json=excluded.checkpoint_json, updated_at=excluded.updated_at""",
                    (scan_id, checkpoint.collection, checkpoint.protocol_version,
                     int(checkpoint.closed), checkpoint.page_size, checkpoint_json,
                     receipt.retrieved_at),
                )
                db.execute(
                    """INSERT INTO gamma_pages
                    (scan_id, page_number, request_cursor, next_cursor, raw_json,
                     raw_sha256, receipt_json, retrieved_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                    (scan_id, page_number, receipt.request_cursor, receipt.next_cursor,
                     page.raw_json, digest, receipt_json, receipt.retrieved_at),
                )
                for rejected in page.rejected_records:
                    db.execute(
                        """INSERT INTO gamma_rejected_records
                        (scan_id, page_number, item_index, raw_json, reason)
                        VALUES (?, ?, ?, ?, ?)""",
                        (scan_id, page_number, rejected.item_index,
                         rejected.raw_json, rejected.reason),
                    )
                for record in page.records:
                    if isinstance(record, EventIdentity):
                        old = db.execute(
                            "SELECT raw_sha256 FROM gamma_events WHERE scan_id=? AND event_id=?",
                            (scan_id, record.event_id),
                        ).fetchone()
                        if old and old["raw_sha256"] != record.raw_sha256:
                            raise GammaStoreError(f"conflicting event identity: {record.event_id}")
                        db.execute(
                            "INSERT OR IGNORE INTO gamma_events VALUES (?, ?, ?, ?)",
                            (scan_id, record.event_id, record.raw_json, record.raw_sha256),
                        )
                    else:
                        old = db.execute(
                            "SELECT raw_sha256 FROM gamma_markets WHERE scan_id=? AND market_id=?",
                            (scan_id, record.market_id),
                        ).fetchone()
                        if old and old["raw_sha256"] != record.raw_sha256:
                            raise GammaStoreError(f"conflicting market identity: {record.market_id}")
                        db.execute(
                            """INSERT OR IGNORE INTO gamma_markets
                            VALUES (?, ?, ?, ?, ?, ?)""",
                            (scan_id, record.market_id, record.protocol_version,
                             record.condition_id, record.raw_json, record.raw_sha256),
                        )
                        for event_id in record.event_ids:
                            if db.execute(
                                "SELECT 1 FROM gamma_events WHERE scan_id=? AND event_id=?",
                                (scan_id, event_id),
                            ).fetchone() is not None:
                                db.execute(
                                    "INSERT OR IGNORE INTO gamma_market_events VALUES (?, ?, ?)",
                                    (scan_id, record.market_id, event_id),
                                )
                        for token in record.outcome_tokens:
                            db.execute(
                                """INSERT OR IGNORE INTO gamma_tokens
                                (scan_id,market_id,outcome,identifier_kind,identifier_value,token_id)
                                VALUES (?, ?, ?, ?, ?, ?)""",
                                (scan_id, record.market_id, token.outcome,
                                 token.identifier_kind, token.identifier_value, token.token_id),
                            )
                db.execute("COMMIT")
                sqlite_transaction_ms = round(
                    (time.perf_counter_ns() - transaction_started) / 1_000_000, 3
                )
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
        return {
            "checkpoint_serialization_ms": checkpoint_serialization_ms,
            "checkpoint_json_bytes": len(checkpoint_json.encode("utf-8")),
            "receipt_serialization_ms": receipt_serialization_ms,
            "receipt_json_bytes": len(receipt_json.encode("utf-8")),
            "sqlite_transaction_ms": sqlite_transaction_ms,
        }


    def progress_summary(self, *, page_size: int = 100) -> dict[str, Any]:
        """Return a fast, read-only checkpoint summary without materializing identity/hash arrays."""
        if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size <= 0:
            raise ValueError("page_size must be a positive integer")

        def is_nonnegative_int(value: Any) -> bool:
            return isinstance(value, int) and not isinstance(value, bool) and value >= 0

        with closing(self._connect_readonly()) as db:
            scans = {
                row["scan_id"]: row
                for row in db.execute(
                    """
                    SELECT
                        scan_id,
                        updated_at,
                        json_valid(checkpoint_json) AS json_valid,
                        CASE WHEN json_valid(checkpoint_json) THEN
                            json_extract(
                                checkpoint_json,
                                '$.schema_version',
                                '$.collection',
                                '$.protocol_version',
                                '$.closed',
                                '$.page_size',
                                '$.effective_page_size',
                                '$.after_cursor',
                                '$.pages_completed',
                                '$.records_seen',
                                '$.duplicate_records',
                                '$.rejected_records',
                                '$.complete'
                            )
                        END AS checkpoint_fields_json,
                        CASE WHEN json_valid(checkpoint_json)
                             THEN json_array_length(checkpoint_json, '$.page_hashes') END
                             AS page_hash_count
                    FROM gamma_scans
                    """
                ).fetchall()
            }

        partitions = []
        for collection in ("events", "markets"):
            for version in ("v1", "v2"):
                for closed in (False, True):
                    scan_id = self.scan_id(collection, version, closed, page_size)
                    row = scans.get(scan_id)
                    item = {
                        "scan_id": scan_id,
                        "collection": collection,
                        "protocol_version": version,
                        "closed": closed,
                        "status": "not_started",
                        "checkpoint_present": False,
                        "checkpoint_json_valid": False,
                        "checkpoint_summary_valid": False,
                        "checkpoint_complete": False,
                        "checkpoint_schema_version": None,
                        "page_size": page_size,
                        "effective_page_size": page_size,
                        "pages_completed": 0,
                        "page_hash_count": 0,
                        "records_seen": 0,
                        "duplicate_records": 0,
                        "rejected_records": 0,
                        "current_cursor_sha256": None,
                        "updated_at": None,
                    }
                    if row is not None:
                        item["checkpoint_present"] = True
                        if not row["json_valid"]:
                            item["status"] = "invalid_checkpoint_json"
                        else:
                            fields = json.loads(row["checkpoint_fields_json"])
                            (
                                schema_version, stored_collection, stored_version,
                                stored_closed, stored_page_size, effective_page_size,
                                cursor, pages_completed, records_seen, duplicates,
                                rejected, complete_value,
                            ) = fields
                            item["checkpoint_json_valid"] = True
                            scalar_fields_valid = (
                                is_nonnegative_int(schema_version) and schema_version > 0
                                and isinstance(stored_collection, str)
                                and isinstance(stored_version, str)
                                and isinstance(stored_closed, (int, bool))
                                and stored_closed in (0, 1)
                                and is_nonnegative_int(stored_page_size) and stored_page_size > 0
                                and (
                                    effective_page_size is None
                                    or (
                                        is_nonnegative_int(effective_page_size)
                                        and effective_page_size > 0
                                    )
                                )
                                and (cursor is None or isinstance(cursor, str))
                                and is_nonnegative_int(pages_completed)
                                and is_nonnegative_int(row["page_hash_count"])
                                and row["page_hash_count"] == pages_completed
                                and is_nonnegative_int(records_seen)
                                and is_nonnegative_int(duplicates)
                                and is_nonnegative_int(rejected)
                                and isinstance(complete_value, (int, bool))
                                and complete_value in (0, 1)
                            )
                            if not scalar_fields_valid:
                                item["status"] = "invalid_checkpoint_fields"
                            else:
                                identity_matches = (
                                    stored_collection == collection
                                    and stored_version == version
                                    and bool(stored_closed) == closed
                                    and stored_page_size == page_size
                                )
                                if not identity_matches:
                                    item["status"] = "checkpoint_identity_mismatch"
                                else:
                                    complete = bool(complete_value)
                                    rejected = int(rejected or 0)
                                    item.update({
                                    "status": (
                                        "complete_with_rejections" if complete and rejected
                                        else "complete" if complete else "in_progress"
                                    ),
                                    "checkpoint_summary_valid": True,
                                    "checkpoint_complete": complete,
                                    "checkpoint_schema_version": schema_version,
                                    "page_size": int(stored_page_size),
                                    "effective_page_size": int(
                                        effective_page_size or stored_page_size
                                    ),
                                    "pages_completed": int(pages_completed or 0),
                                    "page_hash_count": int(row["page_hash_count"] or 0),
                                    "records_seen": int(records_seen or 0),
                                    "duplicate_records": int(duplicates or 0),
                                    "rejected_records": rejected,
                                    "current_cursor_sha256": (
                                        hashlib.sha256(cursor.encode("utf-8")).hexdigest()
                                        if cursor is not None else None
                                    ),
                                    "updated_at": row["updated_at"],
                                    })
                    partitions.append(item)

        present_count = sum(item["checkpoint_present"] for item in partitions)
        started = sum(item["checkpoint_summary_valid"] for item in partitions)
        invalid_count = sum(
            item["status"] in (
                "invalid_checkpoint_json", "invalid_checkpoint_fields",
                "checkpoint_identity_mismatch",
            )
            for item in partitions
        )
        complete_count = sum(item["checkpoint_complete"] for item in partitions)
        rejected_total = sum(item["rejected_records"] for item in partitions)
        return {
            "schema_version": 1,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "source": "gamma-api.polymarket.com",
            "database_path": str(self.database_path),
            "database_available": True,
            "progress_only": True,
            "checkpoint_validation_scope": (
                "JSON syntax, scalar fields and partition identity only; not full checkpoint, "
                "page-hash/cursor-chain or persisted rejection-ledger reconciliation, "
                "or cross-partition identity audit"
            ),
            "partition_count": len(partitions),
            "present_partition_count": present_count,
            "started_partition_count": started,
            "invalid_checkpoint_count": invalid_count,
            "checkpoint_complete_partition_count": complete_count,
            "checkpoint_rejected_records_total": rejected_total,
            "checkpoint_claimed_ingestion_complete": (
                len(partitions) == 8 and complete_count == 8
            ),
            "ingestion_complete_verified": False,
            "checkpoint_claimed_rejection_free": (
                len(partitions) == 8 and complete_count == 8 and rejected_total == 0
            ),
            "conflict_free_complete": False,
            "catalogue_acceptance_verified": False,
            "partitions": partitions,
        }

    def counts(self, collection: str, protocol_version: str, *,
               closed: bool, page_size: int) -> dict[str, int]:
        """Return persisted page/event/market/token counts for a scan."""
        scan_id = self.scan_id(collection, protocol_version, closed, page_size)
        with closing(self._connect()) as db:
            result = {}
            for name, table in (
                ("pages", "gamma_pages"), ("events", "gamma_events"),
                ("rejected_records", "gamma_rejected_records"),
                ("markets", "gamma_markets"), ("tokens", "gamma_tokens"),
            ):
                row = db.execute(
                    f"SELECT COUNT(*) AS n FROM {table} WHERE scan_id = ?", (scan_id,)
                ).fetchone()
                result[name] = int(row["n"])
            return result
