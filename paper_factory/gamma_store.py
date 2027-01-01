"""Atomic SQLite persistence for resumable Polymarket Gamma scans.

The store persists each raw page, parsed identities, provenance receipt and
next checkpoint in one transaction. It is a catalogue store, not an order or
account ledger.
"""
from __future__ import annotations

import hashlib
from dataclasses import replace
import json
import sqlite3
import time
from datetime import datetime, timezone
from typing import Any
from contextlib import closing
from pathlib import Path

from .polymarket import (
    EVENT_PARSER_REVISION, EventIdentity, GammaDiscoveryError, GammaScanPage,
    MarketIdentity,
)
from .gamma_payload import MAX_RAW_JSON_BYTES, decode_payload, encode_payload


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
                    parser_revision INTEGER NOT NULL DEFAULT 1 CHECK(parser_revision > 0),
                    checkpoint_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS gamma_pages (
                    scan_id TEXT NOT NULL REFERENCES gamma_scans(scan_id),
                    page_number INTEGER NOT NULL CHECK(page_number > 0),
                    request_cursor TEXT,
                    next_cursor TEXT,
                    raw_json TEXT NOT NULL,
                    raw_json_zlib BLOB,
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
                    raw_json_zlib BLOB,
                    raw_sha256 TEXT NOT NULL,
                    PRIMARY KEY(scan_id, event_id)
                );
                CREATE TABLE IF NOT EXISTS gamma_markets (
                    scan_id TEXT NOT NULL REFERENCES gamma_scans(scan_id),
                    market_id TEXT NOT NULL,
                    protocol_version TEXT NOT NULL,
                    condition_id TEXT,
                    raw_json TEXT NOT NULL,
                    raw_json_zlib BLOB,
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
                CREATE TABLE IF NOT EXISTS gamma_parser_revision_history (
                    scan_id TEXT NOT NULL, from_revision INTEGER NOT NULL,
                    to_revision INTEGER NOT NULL, migrated_at TEXT NOT NULL,
                    previous_checkpoint_json TEXT NOT NULL, page_count INTEGER NOT NULL,
                    previous_records_seen INTEGER NOT NULL, previous_duplicate_records INTEGER NOT NULL,
                    previous_rejected_records INTEGER NOT NULL, current_records_seen INTEGER NOT NULL,
                    current_duplicate_records INTEGER NOT NULL, current_rejected_records INTEGER NOT NULL,
                    raw_page_hash_chain_sha256 TEXT NOT NULL,
                    PRIMARY KEY(scan_id, from_revision, to_revision)
                );
                CREATE TABLE IF NOT EXISTS gamma_parser_receipt_history (
                    scan_id TEXT NOT NULL, from_revision INTEGER NOT NULL,
                    page_number INTEGER NOT NULL, receipt_json TEXT NOT NULL,
                    PRIMARY KEY(scan_id, from_revision, page_number)
                );
                CREATE TABLE IF NOT EXISTS gamma_parser_rejection_history (
                    scan_id TEXT NOT NULL, from_revision INTEGER NOT NULL,
                    page_number INTEGER NOT NULL, item_index INTEGER NOT NULL,
                    raw_json TEXT NOT NULL, reason TEXT NOT NULL,
                    PRIMARY KEY(scan_id, from_revision, page_number, item_index)
                );
                CREATE TABLE IF NOT EXISTS gamma_payload_migrations (
                    table_name TEXT PRIMARY KEY CHECK(
                        table_name IN ('gamma_pages','gamma_events','gamma_markets')
                    ),
                    cutoff_rowid INTEGER NOT NULL CHECK(cutoff_rowid >= 0),
                    last_rowid INTEGER NOT NULL CHECK(last_rowid >= 0),
                    rows_examined INTEGER NOT NULL DEFAULT 0 CHECK(rows_examined >= 0),
                    rows_compressed INTEGER NOT NULL DEFAULT 0 CHECK(rows_compressed >= 0),
                    raw_bytes INTEGER NOT NULL DEFAULT 0 CHECK(raw_bytes >= 0),
                    stored_bytes INTEGER NOT NULL DEFAULT 0 CHECK(stored_bytes >= 0),
                    complete INTEGER NOT NULL DEFAULT 0 CHECK(complete IN (0,1)),
                    updated_at TEXT NOT NULL
                );
            """)
            # Additive parser revision: existing rows are revision 1 and must be
            # replayed from immutable raw pages before using newer Event semantics.
            scan_columns = {
                row["name"] for row in db.execute("PRAGMA table_info(gamma_scans)")
            }
            if "parser_revision" not in scan_columns:
                db.execute(
                    "ALTER TABLE gamma_scans ADD COLUMN parser_revision INTEGER NOT NULL DEFAULT 1"
                )
            # Additive nullable columns preserve every legacy TEXT payload. New rows
            # store compressed JSON in the BLOB and leave the TEXT field empty.
            for table in ("gamma_pages", "gamma_events", "gamma_markets"):
                columns = {
                    row["name"] for row in db.execute(f"PRAGMA table_info({table})")
                }
                if "raw_json_zlib" not in columns:
                    db.execute(f"ALTER TABLE {table} ADD COLUMN raw_json_zlib BLOB")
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
    def _parser_revision(collection: str) -> int:
        if collection == "events":
            return EVENT_PARSER_REVISION
        if collection == "markets":
            return 1
        raise GammaStoreError("invalid collection for parser revision")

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

    @staticmethod
    def _validate_checkpoint_scalar_types(checkpoint) -> None:
        """Reject hostile scalar subclasses before comparisons or serialization."""
        if type(checkpoint.collection) is not str:
            raise GammaStoreError("checkpoint collection must be an exact string")
        if type(checkpoint.protocol_version) is not str:
            raise GammaStoreError("checkpoint protocol_version must be an exact string")
        if type(checkpoint.closed) is not bool or type(checkpoint.complete) is not bool:
            raise GammaStoreError("checkpoint boolean fields must be exact booleans")
        if type(checkpoint.compact_storage) is not bool:
            raise GammaStoreError("checkpoint compact_storage must be an exact boolean")
        if type(checkpoint.page_size) is not int or checkpoint.page_size <= 0:
            raise GammaStoreError("checkpoint page_size must be a positive exact integer")
        for value, name in (
            (checkpoint.pages_completed, "pages_completed"),
            (checkpoint.records_seen, "records_seen"),
            (checkpoint.duplicate_records, "duplicate_records"),
            (checkpoint.rejected_records, "rejected_records"),
        ):
            if type(value) is not int or value < 0:
                raise GammaStoreError(f"checkpoint {name} must be a nonnegative exact integer")
        if checkpoint.after_cursor is not None and type(checkpoint.after_cursor) is not str:
            raise GammaStoreError("checkpoint after_cursor must be an exact string or None")
        if (checkpoint.effective_page_size is not None
                and type(checkpoint.effective_page_size) is not int):
            raise GammaStoreError("checkpoint effective_page_size must be an exact integer or None")

    def _encode_checkpoint_head(self, checkpoint) -> str:
        from .polymarket import GammaCheckpoint
        if type(checkpoint) is not GammaCheckpoint:
            raise GammaStoreError("checkpoint has the wrong type")
        self._validate_checkpoint_scalar_types(checkpoint)
        try:
            # The full history arrays are deliberately normalized into the
            # page/identity ledgers. Revalidating every historical ID, page
            # hash and cursor here would traverse the entire scan on every
            # page write (quadratic cumulative work). Validate only the scalar
            # checkpoint head at this boundary; save_page separately verifies
            # the current page and scalar continuity, while compact restore
            # replays and validates the complete normalized history.
            compact = replace(
                checkpoint, seen_fingerprints=(), page_hashes=(),
                cursor_history=(), compact_storage=True,
            )
            compact.validate()
            return compact.to_json()
        except GammaDiscoveryError as exc:
            raise GammaStoreError(str(exc)) from exc

    def _restore_compact_checkpoint(self, db: sqlite3.Connection, scan_id: str, head):
        """Rebuild the in-memory checkpoint while keeping catalogue payload staging disk-backed."""
        from .polymarket import GammaCheckpoint

        # Compact restore must not materialize every raw page and normalized
        # identity payload in Python at once. SQLite's file-backed TEMP tables
        # provide an independently reconciled staging area for expected rows.
        scan_meta = db.execute(
            "SELECT collection, parser_revision, checkpoint_json FROM gamma_scans WHERE scan_id=?",
            (scan_id,),
        ).fetchone()
        if scan_meta is None:
            raise GammaStoreError("compact checkpoint scan row disappeared")
        stored_parser_revision = scan_meta["parser_revision"] if "parser_revision" in scan_meta.keys() else 1
        if type(stored_parser_revision) is not int or stored_parser_revision < 1:
            raise GammaStoreError("persisted parser revision is invalid")
        target_parser_revision = self._parser_revision(str(scan_meta["collection"]))
        if stored_parser_revision > target_parser_revision:
            raise GammaStoreError("checkpoint parser revision is newer than supported revision")
        reclassify_parser_rows = stored_parser_revision < target_parser_revision
        if reclassify_parser_rows and head.collection != "events":
            raise GammaStoreError("unsupported obsolete parser revision for non-event partition")
        db.execute("PRAGMA temp_store=FILE")
        if int(db.execute("PRAGMA temp_store").fetchone()[0]) != 1:
            raise GammaStoreError("file-backed temporary staging is unavailable")
        db.execute("""
            CREATE TEMP TABLE gamma_restore_expected_identities (
                record_id TEXT PRIMARY KEY,
                raw_json TEXT NOT NULL,
                raw_sha256 TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TEMP TABLE gamma_restore_expected_rejections (
                page_number INTEGER NOT NULL,
                item_index INTEGER NOT NULL,
                raw_json TEXT NOT NULL,
                reason TEXT NOT NULL,
                PRIMARY KEY (page_number, item_index)
            )
        """)
        db.execute("""
            CREATE TEMP TABLE gamma_restore_page_reclassification (
                page_number INTEGER PRIMARY KEY,
                receipt_json TEXT NOT NULL,
                unique_count INTEGER NOT NULL,
                duplicate_count INTEGER NOT NULL,
                rejected_count INTEGER NOT NULL
            )
        """)

        page_count = int(db.execute(
            "SELECT COUNT(*) FROM gamma_pages WHERE scan_id=?", (scan_id,)
        ).fetchone()[0])
        if page_count != head.pages_completed:
            raise GammaStoreError("compact checkpoint page count differs from normalized page ledger")

        page_query = """SELECT page_number, request_cursor, next_cursor, raw_json,
                               raw_json_zlib, raw_sha256, receipt_json, retrieved_at
                        FROM gamma_pages WHERE scan_id=? ORDER BY page_number"""
        page_hashes: list[str] = []
        cursor_history: list[str] = []
        cursor_history_set: set[str] = set()
        duplicate_total = 0
        rejected_total = 0
        expected_cursor = None
        last_complete = False
        last_request_limit = head.page_size
        previous_request_limit = head.page_size

        for expected_page, page in enumerate(db.execute(page_query, (scan_id,)), start=1):
            if page["page_number"] != expected_page:
                raise GammaStoreError("compact checkpoint page sequence is not contiguous")
            if page["request_cursor"] != expected_cursor:
                raise GammaStoreError("compact checkpoint cursor chain does not continue")
            try:
                page_raw_text = decode_payload(
                    page["raw_json"], page["raw_json_zlib"]
                )
                digest = self._canonical_hash(page_raw_text)
            except (TypeError, ValueError, GammaStoreError) as exc:
                raise GammaStoreError(
                    f"compact checkpoint raw page {expected_page} payload is invalid"
                ) from exc
            if digest != page["raw_sha256"]:
                raise GammaStoreError(f"compact checkpoint page {expected_page} hash mismatch")
            try:
                receipt_text = str(page["receipt_json"])
                receipt = json.loads(receipt_text)
                canonical_receipt = json.dumps(
                    receipt, sort_keys=True, separators=(",", ":")
                )
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise GammaStoreError(f"compact checkpoint page {expected_page} receipt is invalid") from exc
            if not isinstance(receipt, dict) or canonical_receipt != receipt_text:
                raise GammaStoreError(f"compact checkpoint page {expected_page} receipt is not canonical")
            receipt_revision = receipt.get("parser_revision", stored_parser_revision)
            if type(receipt_revision) is not int or receipt_revision != stored_parser_revision:
                raise GammaStoreError("compact checkpoint page parser revision differs from scan revision")
            if (
                receipt.get("source_host") != "gamma-api.polymarket.com"
                or receipt.get("endpoint") != f"/{head.collection}/keyset"
                or receipt.get("protocol_version") != head.protocol_version
                or receipt.get("closed") is not head.closed
            ):
                raise GammaStoreError(
                    f"compact checkpoint page {expected_page} receipt partition identity mismatch"
                )
            request_limit = receipt.get("request_limit")
            has_attempts = "request_attempts" in receipt
            has_failures = "size_limit_failures" in receipt
            if not has_attempts and not has_failures:
                attempts, failures = [request_limit], 0
            elif has_attempts and has_failures:
                attempts = receipt.get("request_attempts")
                failures = receipt.get("size_limit_failures")
            else:
                raise GammaStoreError(
                    f"compact checkpoint page {expected_page} has unpaired request-attempt telemetry"
                )
            if (
                isinstance(request_limit, bool) or not isinstance(request_limit, int)
                or not 1 <= request_limit <= head.page_size
                or not isinstance(attempts, list) or not attempts
                or any(isinstance(value, bool) or not isinstance(value, int)
                       or not 1 <= value <= head.page_size for value in attempts)
                or attempts[-1] != request_limit
                or isinstance(failures, bool) or not isinstance(failures, int)
                or failures != len(attempts) - 1
                or any(current != max(1, previous // 2)
                       for previous, current in zip(attempts, attempts[1:]))
            ):
                raise GammaStoreError(
                    f"compact checkpoint page {expected_page} request-limit history is invalid"
                )
            expected_first_limit = previous_request_limit
            while expected_first_limit > attempts[0] and expected_first_limit > 1:
                expected_first_limit = max(1, expected_first_limit // 2)
            if attempts[0] != expected_first_limit:
                raise GammaStoreError(
                    f"compact checkpoint page {expected_page} request attempts do not follow safe halving from prior effective limit"
                )
            for key in ("duplicate_count", "rejected_count", "unique_count", "item_count"):
                value = receipt.get(key)
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise GammaStoreError(f"compact checkpoint page {expected_page} receipt {key} is invalid")
            previous_request_limit = request_limit
            if receipt["item_count"] > request_limit:
                raise GammaStoreError(
                    f"compact checkpoint page {expected_page} item count exceeds request limit"
                )
            if (receipt.get("page_sha256") != digest
                    or receipt.get("request_cursor") != page["request_cursor"]
                    or receipt.get("next_cursor") != page["next_cursor"]
                    or receipt.get("retrieved_at") != page["retrieved_at"]):
                raise GammaStoreError(f"compact checkpoint page {expected_page} receipt provenance mismatch")
            next_cursor = page["next_cursor"]
            if receipt.get("scan_complete") is not (next_cursor is None):
                raise GammaStoreError(f"compact checkpoint page {expected_page} completion flag mismatch")
            if next_cursor is not None:
                if not isinstance(next_cursor, str) or not next_cursor.strip():
                    raise GammaStoreError(f"compact checkpoint page {expected_page} cursor is malformed")
                if next_cursor == expected_cursor or next_cursor in cursor_history_set:
                    raise GammaStoreError(f"compact checkpoint page {expected_page} cursor repeats")
                cursor_history.append(next_cursor)
                cursor_history_set.add(next_cursor)
            if receipt["item_count"] != (
                receipt["unique_count"] + receipt["duplicate_count"] + receipt["rejected_count"]
            ):
                raise GammaStoreError(f"compact checkpoint page {expected_page} receipt counters do not reconcile")
            page_hashes.append(digest)
            last_request_limit = request_limit
            previous_request_limit = request_limit
            duplicate_total += receipt["duplicate_count"]
            rejected_total += receipt["rejected_count"]
            expected_cursor = next_cursor
            last_complete = bool(receipt["scan_complete"])

        if expected_cursor != head.after_cursor:
            raise GammaStoreError("compact checkpoint cursor differs from normalized page ledger")
        if page_count and last_complete != head.complete:
            raise GammaStoreError("compact checkpoint completion differs from final page receipt")
        if not page_count and (head.complete or head.after_cursor is not None):
            raise GammaStoreError("empty compact checkpoint cannot be complete or have a cursor")
        if duplicate_total != head.duplicate_records:
            raise GammaStoreError("compact checkpoint duplicate count differs from page receipts")
        expected_effective_limit = (
            head.page_size if head.effective_page_size is None else head.effective_page_size
        )
        expected_persisted_limit = last_request_limit
        while expected_persisted_limit > expected_effective_limit and expected_persisted_limit > 1:
            expected_persisted_limit = max(1, expected_persisted_limit // 2)
        if expected_persisted_limit != expected_effective_limit:
            raise GammaStoreError(
                "compact checkpoint effective page size is not a safe persisted reduction from final page receipt"
            )

        # Re-parse one raw page at a time. Expected identity/rejection evidence
        # is staged in SQLite rather than retained as Python dictionaries/lists.
        seen_pages = db.execute(page_query, (scan_id,))
        for page_number, page in enumerate(seen_pages, start=1):
            try:
                page_raw_text = decode_payload(
                    page["raw_json"], page["raw_json_zlib"]
                )
                raw_page = json.loads(page_raw_text)
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise GammaStoreError(
                    f"compact checkpoint raw page {page_number} is invalid"
                ) from exc
            if (not isinstance(raw_page, dict)
                    or not isinstance(raw_page.get(head.collection), list)
                    or raw_page.get("next_cursor") != page["next_cursor"]):
                raise GammaStoreError(
                    f"compact checkpoint raw page {page_number} shape/cursor differs from page ledger"
                )
            items = raw_page[head.collection]
            receipt = json.loads(str(page["receipt_json"]))
            if len(items) != receipt["item_count"]:
                raise GammaStoreError(
                    f"compact checkpoint raw page {page_number} item count differs from receipt"
                )
            page_unique = page_duplicates = page_rejected = 0
            for item_index, item in enumerate(items):
                try:
                    record = (
                        EventIdentity.from_payload(item, requested_version=head.protocol_version)
                        if head.collection == "events"
                        else MarketIdentity.from_payload(item, requested_version=head.protocol_version)
                    )
                except (GammaDiscoveryError, TypeError, ValueError) as exc:
                    try:
                        item_json = json.dumps(
                            item, sort_keys=True, separators=(",", ":"),
                            ensure_ascii=False, allow_nan=False,
                        )
                    except (TypeError, ValueError) as encode_exc:
                        raise GammaStoreError(
                            f"compact checkpoint raw page {page_number} item {item_index} cannot be canonicalized"
                        ) from encode_exc
                    db.execute(
                        """INSERT INTO temp.gamma_restore_expected_rejections
                           (page_number, item_index, raw_json, reason) VALUES (?, ?, ?, ?)""",
                        (page_number, item_index, item_json, f"{type(exc).__name__}: {exc}"),
                    )
                    page_rejected += 1
                    continue
                record_id = (
                    record.event_id if isinstance(record, EventIdentity)
                    else record.market_id
                )
                inserted = db.execute(
                    """INSERT INTO temp.gamma_restore_expected_identities
                       (record_id, raw_json, raw_sha256) VALUES (?, ?, ?)
                       ON CONFLICT(record_id) DO NOTHING""",
                    (record_id, record.raw_json, record.raw_sha256),
                )
                if inserted.rowcount == 1:
                    page_unique += 1
                    continue
                prior = db.execute(
                    "SELECT raw_sha256 FROM temp.gamma_restore_expected_identities WHERE record_id=?",
                    (record_id,),
                ).fetchone()
                if prior is None:
                    raise GammaStoreError(
                        f"compact checkpoint identity staging lost record: {record_id}"
                    )
                if prior["raw_sha256"] == record.raw_sha256:
                    page_duplicates += 1
                else:
                    db.execute(
                        """INSERT INTO temp.gamma_restore_expected_rejections
                           (page_number, item_index, raw_json, reason) VALUES (?, ?, ?, ?)""",
                        (
                            page_number, item_index, record.raw_json,
                            f"GammaDiscoveryError: duplicate {head.collection[:-1]} ID "
                            f"has conflicting raw payload: {record_id}",
                        ),
                    )
                    page_rejected += 1
            if reclassify_parser_rows:
                updated_receipt = dict(receipt)
                updated_receipt.update({
                    "parser_revision": target_parser_revision,
                    "unique_count": page_unique,
                    "duplicate_count": page_duplicates,
                    "rejected_count": page_rejected,
                })
                updated_receipt_text = json.dumps(
                    updated_receipt, sort_keys=True, separators=(",", ":"),
                    ensure_ascii=False, allow_nan=False,
                )
                db.execute(
                    """INSERT INTO temp.gamma_restore_page_reclassification
                       (page_number, receipt_json, unique_count, duplicate_count, rejected_count)
                       VALUES (?, ?, ?, ?, ?)""",
                    (page_number, updated_receipt_text, page_unique,
                     page_duplicates, page_rejected),
                )
            elif (
                page_unique != receipt["unique_count"]
                or page_duplicates != receipt["duplicate_count"]
                or page_rejected != receipt["rejected_count"]
            ):
                raise GammaStoreError(
                    f"compact checkpoint raw page {page_number} records do not reconcile with receipt"
                )

        if reclassify_parser_rows:
            if rejected_total != head.rejected_records:
                raise GammaStoreError("obsolete parser rejection receipts differ from checkpoint")
            new_unique_total = int(db.execute(
                "SELECT COALESCE(SUM(unique_count),0) FROM temp.gamma_restore_page_reclassification"
            ).fetchone()[0])
            new_duplicate_total = int(db.execute(
                "SELECT COALESCE(SUM(duplicate_count),0) FROM temp.gamma_restore_page_reclassification"
            ).fetchone()[0])
            new_rejected_total = int(db.execute(
                "SELECT COALESCE(SUM(rejected_count),0) FROM temp.gamma_restore_page_reclassification"
            ).fetchone()[0])
            old_event_count = int(db.execute(
                "SELECT COUNT(*) FROM gamma_events WHERE scan_id=?", (scan_id,)
            ).fetchone()[0])
            old_rejected_count = int(db.execute(
                "SELECT COUNT(*) FROM gamma_rejected_records WHERE scan_id=?", (scan_id,)
            ).fetchone()[0])
            if old_event_count != head.records_seen or old_rejected_count != head.rejected_records:
                raise GammaStoreError("old parser counters differ from normalized rows")
            removed_old_identity = db.execute(
                """SELECT event_id FROM gamma_events WHERE scan_id=?
                   EXCEPT SELECT record_id FROM temp.gamma_restore_expected_identities LIMIT 1""",
                (scan_id,),
            ).fetchone()
            changed_old_identity = db.execute(
                """SELECT actual.event_id FROM gamma_events AS actual
                   JOIN temp.gamma_restore_expected_identities AS expected
                     ON expected.record_id=actual.event_id
                   WHERE actual.scan_id=? AND actual.raw_sha256 != expected.raw_sha256 LIMIT 1""",
                (scan_id,),
            ).fetchone()
            if removed_old_identity is not None or changed_old_identity is not None:
                raise GammaStoreError("new parser would remove or alter an accepted event identity")

            hash_chain = hashlib.sha256()
            for digest in page_hashes:
                hash_chain.update(digest.encode("ascii"))
                hash_chain.update(b"\n")
            migrated_at = datetime.now(timezone.utc).isoformat()
            db.execute("BEGIN IMMEDIATE")
            try:
                db.execute(
                    """INSERT INTO gamma_parser_receipt_history
                       (scan_id, from_revision, page_number, receipt_json)
                       SELECT scan_id, ?, page_number, receipt_json FROM gamma_pages WHERE scan_id=?""",
                    (stored_parser_revision, scan_id),
                )
                db.execute(
                    """INSERT INTO gamma_parser_rejection_history
                       (scan_id, from_revision, page_number, item_index, raw_json, reason)
                       SELECT scan_id, ?, page_number, item_index, raw_json, reason
                       FROM gamma_rejected_records WHERE scan_id=?""",
                    (stored_parser_revision, scan_id),
                )
                db.execute(
                    """INSERT INTO gamma_parser_revision_history
                       (scan_id, from_revision, to_revision, migrated_at,
                        previous_checkpoint_json, page_count,
                        previous_records_seen, previous_duplicate_records, previous_rejected_records,
                        current_records_seen, current_duplicate_records, current_rejected_records,
                        raw_page_hash_chain_sha256)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        scan_id, stored_parser_revision, target_parser_revision,
                        migrated_at, str(scan_meta["checkpoint_json"]), page_count,
                        head.records_seen, head.duplicate_records, head.rejected_records,
                        new_unique_total, new_duplicate_total, new_rejected_total,
                        hash_chain.hexdigest(),
                    ),
                )
                new_events = db.execute(
                    """SELECT expected.record_id, expected.raw_json, expected.raw_sha256
                       FROM temp.gamma_restore_expected_identities AS expected
                       LEFT JOIN gamma_events AS actual
                         ON actual.scan_id=? AND actual.event_id=expected.record_id
                       WHERE actual.event_id IS NULL ORDER BY expected.record_id""",
                    (scan_id,),
                )
                for event_row in new_events:
                    stored_json, compressed_json = encode_payload(event_row["raw_json"])
                    db.execute(
                        """INSERT INTO gamma_events
                           (scan_id,event_id,raw_json,raw_json_zlib,raw_sha256)
                           VALUES(?,?,?,?,?)""",
                        (scan_id, event_row["record_id"], stored_json,
                         compressed_json, event_row["raw_sha256"]),
                    )
                db.execute("DELETE FROM gamma_rejected_records WHERE scan_id=?", (scan_id,))
                db.execute(
                    """INSERT INTO gamma_rejected_records
                       (scan_id,page_number,item_index,raw_json,reason)
                       SELECT ?,page_number,item_index,raw_json,reason
                       FROM temp.gamma_restore_expected_rejections""",
                    (scan_id,),
                )
                db.execute(
                    """UPDATE gamma_pages
                       SET receipt_json=(
                           SELECT receipt_json FROM temp.gamma_restore_page_reclassification AS r
                           WHERE r.page_number=gamma_pages.page_number
                       )
                       WHERE scan_id=? AND EXISTS(
                           SELECT 1 FROM temp.gamma_restore_page_reclassification AS r
                           WHERE r.page_number=gamma_pages.page_number
                       )""",
                    (scan_id,),
                )
                head = replace(
                    head, records_seen=new_unique_total,
                    duplicate_records=new_duplicate_total,
                    rejected_records=new_rejected_total,
                    seen_fingerprints=(), page_hashes=(), cursor_history=(),
                    compact_storage=True,
                )
                db.execute(
                    """UPDATE gamma_scans SET parser_revision=?, checkpoint_json=?, updated_at=?
                       WHERE scan_id=?""",
                    (target_parser_revision, self._encode_checkpoint_head(head), migrated_at, scan_id),
                )
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            duplicate_total = new_duplicate_total
            rejected_total = new_rejected_total

        expected_rejection_count = int(db.execute(
            "SELECT COUNT(*) FROM temp.gamma_restore_expected_rejections"
        ).fetchone()[0])
        actual_rejection_count = int(db.execute(
            "SELECT COUNT(*) FROM gamma_rejected_records WHERE scan_id=?", (scan_id,)
        ).fetchone()[0])
        missing_rejection = db.execute(
            """SELECT page_number, item_index, raw_json, reason
               FROM temp.gamma_restore_expected_rejections
               EXCEPT
               SELECT page_number, item_index, raw_json, reason
               FROM gamma_rejected_records WHERE scan_id=?
               LIMIT 1""",
            (scan_id,),
        ).fetchone()
        extra_rejection = db.execute(
            """SELECT page_number, item_index, raw_json, reason
               FROM gamma_rejected_records WHERE scan_id=?
               EXCEPT
               SELECT page_number, item_index, raw_json, reason
               FROM temp.gamma_restore_expected_rejections
               LIMIT 1""",
            (scan_id,),
        ).fetchone()
        if (expected_rejection_count != actual_rejection_count
                or missing_rejection is not None or extra_rejection is not None):
            raise GammaStoreError(
                "compact checkpoint raw pages do not reconcile with normalized rejection ledger"
            )

        if head.collection == "events":
            identity_table, identity_column = "gamma_events", "event_id"
        else:
            identity_table, identity_column = "gamma_markets", "market_id"
        actual_identity_count = int(db.execute(
            f"SELECT COUNT(*) FROM {identity_table} WHERE scan_id=?", (scan_id,)
        ).fetchone()[0])
        expected_identity_count = int(db.execute(
            "SELECT COUNT(*) FROM temp.gamma_restore_expected_identities"
        ).fetchone()[0])
        missing_identity = db.execute(
            f"""SELECT record_id FROM temp.gamma_restore_expected_identities
                EXCEPT SELECT {identity_column} FROM {identity_table} WHERE scan_id=?
                LIMIT 1""",
            (scan_id,),
        ).fetchone()
        extra_identity = db.execute(
            f"""SELECT {identity_column} FROM {identity_table} WHERE scan_id=?
                EXCEPT SELECT record_id FROM temp.gamma_restore_expected_identities
                LIMIT 1""",
            (scan_id,),
        ).fetchone()
        identity_mismatch = db.execute(
            f"""SELECT actual.{identity_column}
                FROM {identity_table} AS actual
                JOIN temp.gamma_restore_expected_identities AS expected
                  ON expected.record_id = actual.{identity_column}
                WHERE actual.scan_id=?
                  AND actual.raw_sha256 != expected.raw_sha256
                LIMIT 1""",
            (scan_id,),
        ).fetchone()
        if (actual_identity_count != expected_identity_count
                or missing_identity is not None or extra_identity is not None
                or identity_mismatch is not None):
            raise GammaStoreError(
                "compact checkpoint raw pages do not reconcile with normalized identity ledger"
            )

        fingerprints_list = []
        identity_rows = db.execute(
            f"""SELECT {identity_column} AS record_id, raw_json, raw_json_zlib, raw_sha256
                FROM {identity_table} WHERE scan_id=? ORDER BY {identity_column}""",
            (scan_id,),
        )
        for row in identity_rows:
            try:
                raw_text = decode_payload(row["raw_json"], row["raw_json_zlib"])
                identity_digest = self._canonical_hash(raw_text)
            except (TypeError, ValueError, GammaStoreError) as exc:
                raise GammaStoreError(
                    f"compact checkpoint identity payload is invalid: {row['record_id']}"
                ) from exc
            if identity_digest != row["raw_sha256"]:
                raise GammaStoreError(
                    f"compact checkpoint identity hash mismatch: {row['record_id']}"
                )
            # A set-wise SQL comparison above has already tied this row to
            # the independently reconstructed raw-page identity evidence.
            try:
                identity_payload = json.loads(raw_text)
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise GammaStoreError(
                    f"compact checkpoint identity payload is invalid: {row['record_id']}"
                ) from exc
            if not isinstance(identity_payload, dict) or identity_payload.get("id") != row["record_id"]:
                raise GammaStoreError(
                    f"compact checkpoint identity key mismatch: {row['record_id']}"
                )
            if head.collection == "markets" and identity_payload.get("version") != head.protocol_version:
                raise GammaStoreError(
                    f"compact checkpoint market protocol mismatch: {row['record_id']}"
                )
            fingerprints_list.append((str(row["record_id"]), identity_digest))
        fingerprints = tuple(fingerprints_list)
        if len(fingerprints) != head.records_seen:
            raise GammaStoreError("compact checkpoint record count differs from normalized identity ledger")
        persisted_rejected = db.execute(
            "SELECT COUNT(*) AS n FROM gamma_rejected_records WHERE scan_id=?",
            (scan_id,),
        ).fetchone()["n"]
        if int(persisted_rejected) != head.rejected_records or rejected_total != head.rejected_records:
            raise GammaStoreError("compact checkpoint rejected count differs from normalized rejection ledger")

        restored = GammaCheckpoint(
            collection=head.collection,
            protocol_version=head.protocol_version,
            closed=head.closed,
            page_size=head.page_size,
            after_cursor=head.after_cursor,
            pages_completed=head.pages_completed,
            records_seen=head.records_seen,
            duplicate_records=head.duplicate_records,
            seen_fingerprints=fingerprints,
            page_hashes=tuple(page_hashes),
            cursor_history=tuple(sorted(cursor_history)),
            complete=head.complete,
            rejected_records=head.rejected_records,
            effective_page_size=head.effective_page_size,
        )
        try:
            restored.validate()
        except GammaDiscoveryError as exc:
            raise GammaStoreError(f"normalized checkpoint reconstruction failed: {exc}") from exc
        if reclassify_parser_rows:
            # Do not publish the new parser revision until every ordinary
            # checkpoint, receipt, cursor, identity and rejection check passed.
            # If any check above fails, the caller's connection close rolls back
            # the open transaction and the legacy revision remains resumable.
            if not db.in_transaction:
                raise GammaStoreError("parser revision promotion lost its atomic transaction")
            db.execute("COMMIT")
        return restored

    def load_checkpoint(self, collection: str, protocol_version: str,
                        *, closed: bool, page_size: int):
        """Return a fully reconstructed checkpoint, reclassifying obsolete Event derivations."""
        from .polymarket import GammaCheckpoint
        scan_id = self.scan_id(collection, protocol_version, closed, page_size)
        with closing(self._connect()) as db:
            row = db.execute(
                """SELECT collection, protocol_version, closed, page_size,
                          parser_revision, checkpoint_json
                   FROM gamma_scans WHERE scan_id = ?""",
                (scan_id,),
            ).fetchone()
            if row is None:
                return None
            if (row["collection"], row["protocol_version"], bool(row["closed"]), row["page_size"]) != (
                collection, protocol_version, closed, page_size
            ):
                raise GammaStoreError("persisted scan identity differs from requested checkpoint")
            checkpoint = GammaCheckpoint.from_json(row["checkpoint_json"])
            if (checkpoint.collection, checkpoint.protocol_version, checkpoint.closed, checkpoint.page_size) != (
                collection, protocol_version, closed, page_size
            ):
                raise GammaStoreError("checkpoint identity differs from requested partition")
            stored_revision = row["parser_revision"] if "parser_revision" in row.keys() else 1
            target_revision = self._parser_revision(collection)
            if type(stored_revision) is not int or stored_revision > target_revision:
                raise GammaStoreError("persisted parser revision is invalid or newer than this code")
            if checkpoint.compact_storage or stored_revision < target_revision:
                return self._restore_compact_checkpoint(db, scan_id, checkpoint)
            return checkpoint

    def save_checkpoint(self, checkpoint) -> None:
        """Persist a reduced request limit without advancing durable scan progress."""
        from .polymarket import GammaCheckpoint
        if type(checkpoint) is not GammaCheckpoint:
            raise GammaStoreError("adaptive checkpoint has the wrong type")
        self._validate_checkpoint_scalar_types(checkpoint)
        history_fields = (
            checkpoint.seen_fingerprints, checkpoint.page_hashes, checkpoint.cursor_history
        )
        if any(type(value) is not tuple for value in history_fields):
            raise GammaStoreError("checkpoint history containers must be exact tuples")
        if checkpoint.compact_storage:
            if any(len(value) != 0 for value in history_fields):
                raise GammaStoreError("compact checkpoint history arrays must be empty")
        else:
            if any(
                type(pair) is not tuple or len(pair) != 2
                or type(pair[0]) is not str or type(pair[1]) is not str
                for pair in checkpoint.seen_fingerprints
            ):
                raise GammaStoreError("checkpoint fingerprints must contain exact string pairs")
            if any(type(value) is not str for value in checkpoint.page_hashes + checkpoint.cursor_history):
                raise GammaStoreError("checkpoint hashes and cursors must be exact strings")
            try:
                checkpoint.validate()
            except GammaDiscoveryError as exc:
                raise GammaStoreError(str(exc)) from exc
        encoded = self._encode_checkpoint_head(checkpoint)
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
                         parser_revision, checkpoint_json, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (scan_id, checkpoint.collection, checkpoint.protocol_version,
                         int(checkpoint.closed), checkpoint.page_size,
                         self._parser_revision(checkpoint.collection), encoded, updated_at),
                    )
                else:
                    prior = GammaCheckpoint.from_json(current["checkpoint_json"])
                    if prior.compact_storage and not checkpoint.compact_storage:
                        prior = self._restore_compact_checkpoint(db, scan_id, prior)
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
                        and prior.complete == checkpoint.complete
                    )
                    if not checkpoint.compact_storage:
                        same_progress = same_progress and (
                            prior.seen_fingerprints == checkpoint.seen_fingerprints
                            and prior.page_hashes == checkpoint.page_hashes
                            and prior.cursor_history == checkpoint.cursor_history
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
                        "UPDATE gamma_scans SET parser_revision=?, checkpoint_json = ?, updated_at = ? WHERE scan_id = ?",
                        (self._parser_revision(checkpoint.collection), encoded, updated_at, scan_id),
                    )
                db.execute("COMMIT")
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def save_page(self, page: GammaScanPage) -> dict[str, float]:
        """Atomically persist one page and its compact scalar checkpoint head."""
        from .polymarket import (
            GammaCheckpoint, GammaPageReceipt, GammaRejectedRecord, GammaScanPage,
        )
        if type(page) is not GammaScanPage:
            raise GammaStoreError("page has the wrong type")
        receipt = page.receipt
        checkpoint = page.checkpoint
        if type(receipt) is not GammaPageReceipt:
            raise GammaStoreError("page receipt has the wrong type")
        if type(checkpoint) is not GammaCheckpoint:
            raise GammaStoreError("page checkpoint has the wrong type")
        self._validate_checkpoint_scalar_types(checkpoint)
        if (type(page.raw_json) is not str or type(page.records) is not tuple
                or type(page.rejected_records) is not tuple):
            raise GammaStoreError("page payload and record collections must use exact built-in types")
        if any(
            type(item) is not GammaRejectedRecord
            or type(item.item_index) is not int or item.item_index < 0
            or type(item.raw_json) is not str or type(item.reason) is not str
            for item in page.rejected_records
        ):
            raise GammaStoreError("page rejected-record evidence has invalid exact types")
        if (type(receipt.source_host) is not str or type(receipt.endpoint) is not str
                or type(receipt.protocol_version) is not str or type(receipt.retrieved_at) is not str
                or type(receipt.page_sha256) is not str
                or type(receipt.closed) is not bool or type(receipt.scan_complete) is not bool
                or (receipt.request_cursor is not None and type(receipt.request_cursor) is not str)
                or (receipt.next_cursor is not None and type(receipt.next_cursor) is not str)
                or any(type(value) is not int for value in (
                    receipt.request_limit, receipt.item_count, receipt.unique_count,
                    receipt.duplicate_count, receipt.rejected_count, receipt.size_limit_failures,
                ))
                or type(receipt.request_attempts) is not tuple
                or any(type(value) is not int for value in receipt.request_attempts)):
            raise GammaStoreError("page receipt fields must use exact built-in types")
        if not checkpoint.compact_storage:
            if type(checkpoint.page_hashes) is not tuple:
                raise GammaStoreError("checkpoint page_hashes must be an exact tuple")
            if (not checkpoint.page_hashes
                    or type(checkpoint.page_hashes[-1]) is not str):
                raise GammaStoreError("checkpoint page hash history is malformed")
        try:
            digest = self._canonical_hash(page.raw_json)
        except GammaStoreError as exc:
            raise GammaStoreError(str(exc)) from exc
        if receipt.page_sha256 != digest or (
            not checkpoint.compact_storage
            and (not checkpoint.page_hashes or checkpoint.page_hashes[-1] != digest)
        ):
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
        for record in page.records:
            if type(record) is not expected_types:
                raise GammaStoreError("page contains records from the wrong collection")
            try:
                payload = json.loads(record.raw_json)
                validated_record = expected_types.from_payload(
                    payload, requested_version=checkpoint.protocol_version
                )
            except (GammaDiscoveryError, TypeError, ValueError, json.JSONDecodeError) as exc:
                raise GammaStoreError(
                    "page record failed identity revalidation at the persistence boundary"
                ) from exc
            if validated_record != record:
                raise GammaStoreError(
                    "page record fields do not match its canonical raw payload"
                )
        scan_id = self.scan_id(
            checkpoint.collection, checkpoint.protocol_version,
            checkpoint.closed, checkpoint.page_size,
        )
        page_number = checkpoint.pages_completed
        checkpoint_started = time.perf_counter_ns()
        checkpoint_json = self._encode_checkpoint_head(checkpoint)
        checkpoint_serialization_ms = round(
            (time.perf_counter_ns() - checkpoint_started) / 1_000_000, 3
        )
        receipt_started = time.perf_counter_ns()
        parser_revision = self._parser_revision(checkpoint.collection)
        receipt_json = json.dumps({
            "parser_revision": parser_revision,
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

        payload_compression_started = time.perf_counter_ns()
        try:
            stored_page_json, compressed_page_json = encode_payload(page.raw_json)
            stored_record_payloads = []
            for record in page.records:
                stored_record_json, compressed_record_json = encode_payload(record.raw_json)
                stored_record_payloads.append(
                    (record, stored_record_json, compressed_record_json)
                )
        except (TypeError, ValueError) as exc:
            raise GammaStoreError(f"Gamma payload compression failed: {exc}") from exc
        payload_compression_ms = round(
            (time.perf_counter_ns() - payload_compression_started) / 1_000_000, 3
        )
        raw_payload_bytes = len(page.raw_json.encode("utf-8")) + sum(
            len(record.raw_json.encode("utf-8")) for record in page.records
        )
        stored_payload_bytes = (
            len(compressed_page_json) if compressed_page_json is not None
            else len(stored_page_json.encode("utf-8"))
        ) + sum(
            len(compressed) if compressed is not None else len(stored.encode("utf-8"))
            for _, stored, compressed in stored_record_payloads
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
                    prior_pages = prior_records = prior_duplicates = prior_rejected = 0
                    prior_cursor = None
                    prior_complete = False
                else:
                    prior = GammaCheckpoint.from_json(current["checkpoint_json"])
                    prior_pages = prior.pages_completed
                    prior_records = prior.records_seen
                    prior_duplicates = prior.duplicate_records
                    prior_rejected = prior.rejected_records
                    prior_cursor = prior.after_cursor
                    prior_complete = prior.complete
                if prior_complete:
                    raise GammaStoreError("cannot append a page to a completed scan")
                if page_number != prior_pages + 1 or receipt.request_cursor != prior_cursor:
                    if current is None:
                        raise GammaStoreError("first persisted page must start at the initial cursor")
                    raise GammaStoreError("page does not continue the persisted cursor checkpoint")
                if (checkpoint.records_seen != prior_records + receipt.unique_count
                        or checkpoint.duplicate_records != prior_duplicates + receipt.duplicate_count
                        or checkpoint.rejected_records != prior_rejected + receipt.rejected_count
                        or checkpoint.pages_completed != prior_pages + 1
                        or checkpoint.after_cursor != receipt.next_cursor
                        or checkpoint.complete != receipt.scan_complete
                        or (checkpoint.effective_page_size or checkpoint.page_size) != receipt.request_limit):
                    raise GammaStoreError("page checkpoint counters do not continue the persisted scalar head")

                db.execute(
                    """INSERT INTO gamma_scans
                    (scan_id, collection, protocol_version, closed, page_size,
                     parser_revision, checkpoint_json, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(scan_id) DO UPDATE SET
                    parser_revision=excluded.parser_revision,
                    checkpoint_json=excluded.checkpoint_json, updated_at=excluded.updated_at""",
                    (scan_id, checkpoint.collection, checkpoint.protocol_version,
                     int(checkpoint.closed), checkpoint.page_size, parser_revision,
                     checkpoint_json, receipt.retrieved_at),
                )
                db.execute(
                    """INSERT INTO gamma_pages
                    (scan_id, page_number, request_cursor, next_cursor, raw_json,
                     raw_json_zlib, raw_sha256, receipt_json, retrieved_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (scan_id, page_number, receipt.request_cursor, receipt.next_cursor,
                     stored_page_json, compressed_page_json, digest, receipt_json,
                     receipt.retrieved_at),
                )
                for rejected in page.rejected_records:
                    db.execute(
                        """INSERT INTO gamma_rejected_records
                        (scan_id, page_number, item_index, raw_json, reason)
                        VALUES (?, ?, ?, ?, ?)""",
                        (scan_id, page_number, rejected.item_index,
                         rejected.raw_json, rejected.reason),
                    )
                for record, stored_record_json, compressed_record_json in stored_record_payloads:
                    if isinstance(record, EventIdentity):
                        old = db.execute(
                            "SELECT raw_sha256 FROM gamma_events WHERE scan_id=? AND event_id=?",
                            (scan_id, record.event_id),
                        ).fetchone()
                        if old:
                            if old["raw_sha256"] != record.raw_sha256:
                                raise GammaStoreError(f"conflicting event identity: {record.event_id}")
                            raise GammaStoreError(f"page repeats persisted event identity: {record.event_id}")
                        db.execute(
                            """INSERT INTO gamma_events
                            (scan_id, event_id, raw_json, raw_json_zlib, raw_sha256)
                            VALUES (?, ?, ?, ?, ?)""",
                            (scan_id, record.event_id, stored_record_json,
                             compressed_record_json, record.raw_sha256),
                        )
                    else:
                        old = db.execute(
                            "SELECT raw_sha256 FROM gamma_markets WHERE scan_id=? AND market_id=?",
                            (scan_id, record.market_id),
                        ).fetchone()
                        if old:
                            if old["raw_sha256"] != record.raw_sha256:
                                raise GammaStoreError(f"conflicting market identity: {record.market_id}")
                            raise GammaStoreError(f"page repeats persisted market identity: {record.market_id}")
                        db.execute(
                            """INSERT INTO gamma_markets
                            (scan_id, market_id, protocol_version, condition_id,
                             raw_json, raw_json_zlib, raw_sha256)
                            VALUES (?, ?, ?, ?, ?, ?, ?)""",
                            (scan_id, record.market_id, record.protocol_version,
                             record.condition_id, stored_record_json,
                             compressed_record_json, record.raw_sha256),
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
            "payload_compression_ms": payload_compression_ms,
            "raw_payload_bytes": raw_payload_bytes,
            "stored_payload_bytes": stored_payload_bytes,
            "payload_compression_ratio": (
                round(stored_payload_bytes / raw_payload_bytes, 6)
                if raw_payload_bytes else 1.0
            ),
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
                                '$.storage_format',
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
                             AS page_hash_count,
                        (SELECT COUNT(*) FROM gamma_pages p
                         WHERE p.scan_id = gamma_scans.scan_id) AS persisted_page_count,
                        CASE WHEN collection = 'events' THEN
                            (SELECT COUNT(*) FROM gamma_events e
                             WHERE e.scan_id = gamma_scans.scan_id)
                        ELSE
                            (SELECT COUNT(*) FROM gamma_markets m
                             WHERE m.scan_id = gamma_scans.scan_id)
                        END AS persisted_record_count,
                        (SELECT COALESCE(SUM(
                            CASE WHEN json_valid(p.receipt_json)
                                      AND json_type(p.receipt_json, '$.duplicate_count') = 'integer'
                                 THEN json_extract(p.receipt_json, '$.duplicate_count')
                                 ELSE -1 END
                        ), 0) FROM gamma_pages p
                         WHERE p.scan_id = gamma_scans.scan_id) AS persisted_duplicate_count,
                        (SELECT COUNT(*) FROM gamma_rejected_records r
                         WHERE r.scan_id = gamma_scans.scan_id) AS persisted_rejected_count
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
                                schema_version, storage_format, stored_collection, stored_version,
                                stored_closed, stored_page_size, effective_page_size,
                                cursor, pages_completed, records_seen, duplicates,
                                rejected, complete_value,
                            ) = fields
                            item["checkpoint_json_valid"] = True
                            persisted_page_count = int(row["persisted_page_count"])
                            page_hash_count = (
                                persisted_page_count if schema_version == 4
                                else row["page_hash_count"]
                            )
                            storage_format_valid = (
                                storage_format == "normalized" if schema_version == 4
                                else storage_format is None
                            )
                            persisted_record_count = int(row["persisted_record_count"])
                            persisted_duplicate_count = int(row["persisted_duplicate_count"])
                            persisted_rejected_count = int(row["persisted_rejected_count"])
                            scalar_fields_valid = (
                                storage_format_valid
                                and is_nonnegative_int(schema_version) and schema_version > 0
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
                                and is_nonnegative_int(page_hash_count)
                                and page_hash_count == pages_completed
                                and persisted_page_count == pages_completed
                                and is_nonnegative_int(records_seen)
                                and persisted_record_count == records_seen
                                and is_nonnegative_int(duplicates)
                                and persisted_duplicate_count == duplicates
                                and is_nonnegative_int(rejected)
                                and persisted_rejected_count == rejected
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
                                    "page_hash_count": int(page_hash_count or 0),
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

    def _checkpoint_payload_wal(self, db: sqlite3.Connection) -> int:
        """Truncate the WAL after a committed payload batch; return its high-water bytes."""
        wal_path = Path(f"{self.database_path}-wal")
        try:
            wal_bytes = wal_path.stat().st_size
        except FileNotFoundError:
            wal_bytes = 0

        cursor = db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        result = cursor.fetchone()
        cursor.close()
        if (
            result is None or len(result) != 3
            or int(result[0]) != 0
            or int(result[1]) != int(result[2])
        ):
            raise GammaStoreError(
                f"legacy payload WAL checkpoint was busy or incomplete: {result!r}"
            )
        return int(wal_bytes)

    def compact_legacy_payloads(
        self, *, max_batch_raw_bytes: int = 8 * 1024 * 1024,
    ) -> dict[str, dict[str, Any]]:
        """Compress existing legacy TEXT payloads in place using resumable WAL-safe batches.

        A fixed per-table rowid high-water mark makes the migration resumable and
        ensures small/incompressible rows are examined once rather than revisited
        forever. Each batch commits row updates and its progress marker atomically,
        then truncates the WAL before another batch begins. No table copy, VACUUM,
        or database-sized temporary file is created.
        """
        if self.read_only:
            raise GammaStoreError("legacy payload compaction requires a writable catalogue")
        if (
            type(max_batch_raw_bytes) is not int
            or not 1 <= max_batch_raw_bytes <= MAX_RAW_JSON_BYTES
        ):
            raise GammaStoreError(
                f"max_batch_raw_bytes must be an exact integer from 1 to {MAX_RAW_JSON_BYTES}"
            )

        tables = ("gamma_pages", "gamma_events", "gamma_markets")
        summaries: dict[str, dict[str, Any]] = {}
        with closing(self._connect()) as db:
            journal_cursor = db.execute("PRAGMA journal_mode")
            journal_mode = str(journal_cursor.fetchone()[0]).lower()
            journal_cursor.close()
            if journal_mode != "wal":
                raise GammaStoreError(
                    f"legacy payload compaction requires WAL journal mode, found {journal_mode!r}"
                )

            pragma_cursor = db.execute("PRAGMA synchronous=FULL")
            pragma_cursor.close()
            pragma_cursor = db.execute("PRAGMA wal_autocheckpoint=0")
            pragma_cursor.close()

            for table in tables:
                wal_high_water_bytes = 0
                # These names are a fixed internal allowlist, not caller input.
                db.execute("BEGIN IMMEDIATE")
                try:
                    max_cursor = db.execute(
                        f"SELECT COALESCE(MAX(rowid),0) FROM {table}"
                    )
                    max_rowid = int(max_cursor.fetchone()[0])
                    max_cursor.close()
                    marker_cursor = db.execute(
                        """SELECT cutoff_rowid, last_rowid, complete
                           FROM gamma_payload_migrations WHERE table_name=?""",
                        (table,),
                    )
                    marker = marker_cursor.fetchone()
                    marker_cursor.close()
                    if marker is None:
                        db.execute(
                            """INSERT INTO gamma_payload_migrations
                               (table_name, cutoff_rowid, last_rowid, updated_at)
                               VALUES (?, ?, 0, ?)""",
                            (table, max_rowid, datetime.now(timezone.utc).isoformat()),
                        )
                    elif max_rowid > int(marker["cutoff_rowid"]):
                        # Current writes also use encode_payload. Extending the
                        # cutoff includes any later rows without revisiting those
                        # already processed by the persistent rowid high-water mark.
                        db.execute(
                            """UPDATE gamma_payload_migrations
                               SET cutoff_rowid=?, complete=0, updated_at=?
                               WHERE table_name=?""",
                            (max_rowid, datetime.now(timezone.utc).isoformat(), table),
                        )
                    db.execute("COMMIT")
                except Exception:
                    if db.in_transaction:
                        db.execute("ROLLBACK")
                    raise
                wal_high_water_bytes = max(
                    wal_high_water_bytes, self._checkpoint_payload_wal(db)
                )

                while True:
                    marker_cursor = db.execute(
                        """SELECT cutoff_rowid, last_rowid, rows_examined,
                                  rows_compressed, raw_bytes, stored_bytes, complete
                           FROM gamma_payload_migrations WHERE table_name=?""",
                        (table,),
                    )
                    marker = marker_cursor.fetchone()
                    marker_cursor.close()
                    if marker is None:
                        raise GammaStoreError(
                            f"payload migration marker disappeared for {table}"
                        )
                    if bool(marker["complete"]):
                        break

                    cutoff_rowid = int(marker["cutoff_rowid"])
                    scan_rowid = int(marker["last_rowid"])
                    batch: list[dict[str, Any]] = []
                    batch_raw_bytes = 0
                    batch_last_rowid = scan_rowid

                    while True:
                        row_cursor = db.execute(
                            f"""SELECT rowid, raw_json, raw_sha256
                                FROM {table}
                                WHERE rowid>? AND rowid<=? AND raw_json_zlib IS NULL
                                ORDER BY rowid LIMIT 1""",
                            (batch_last_rowid, cutoff_rowid),
                        )
                        row = row_cursor.fetchone()
                        row_cursor.close()
                        if row is None:
                            break

                        raw_json = row["raw_json"]
                        if type(raw_json) is not str:
                            raise GammaStoreError(
                                f"legacy {table} rowid={row['rowid']} raw_json is not exact TEXT"
                            )
                        raw_bytes = len(raw_json.encode("utf-8"))
                        if raw_bytes > MAX_RAW_JSON_BYTES:
                            raise GammaStoreError(
                                f"legacy {table} rowid={row['rowid']} exceeds the 50 MB payload ceiling"
                            )
                        if batch and batch_raw_bytes + raw_bytes > max_batch_raw_bytes:
                            # Do not advance past this row; the next batch fetches it.
                            break

                        digest = self._canonical_hash(raw_json)
                        if digest != row["raw_sha256"]:
                            raise GammaStoreError(
                                f"legacy {table} rowid={row['rowid']} SHA-256 mismatch"
                            )
                        try:
                            stored_json, compressed_json = encode_payload(raw_json)
                        except (TypeError, ValueError) as exc:
                            raise GammaStoreError(
                                f"legacy {table} rowid={row['rowid']} compression failed: {exc}"
                            ) from exc
                        stored_bytes = (
                            len(compressed_json) if compressed_json is not None
                            else raw_bytes
                        )
                        batch.append({
                            "rowid": int(row["rowid"]),
                            "raw_json": raw_json,
                            "raw_sha256": digest,
                            "stored_json": stored_json,
                            "compressed_json": compressed_json,
                            "raw_bytes": raw_bytes,
                            "stored_bytes": stored_bytes,
                        })
                        batch_raw_bytes += raw_bytes
                        batch_last_rowid = int(row["rowid"])
                        if batch_raw_bytes >= max_batch_raw_bytes:
                            break

                    if not batch:
                        db.execute("BEGIN IMMEDIATE")
                        try:
                            db.execute(
                                """UPDATE gamma_payload_migrations
                                   SET complete=1, updated_at=? WHERE table_name=?""",
                                (datetime.now(timezone.utc).isoformat(), table),
                            )
                            db.execute("COMMIT")
                        except Exception:
                            if db.in_transaction:
                                db.execute("ROLLBACK")
                            raise
                        wal_high_water_bytes = max(
                            wal_high_water_bytes, self._checkpoint_payload_wal(db)
                        )
                        break

                    compressed_count = sum(
                        entry["compressed_json"] is not None for entry in batch
                    )
                    batch_stored_bytes = sum(entry["stored_bytes"] for entry in batch)
                    db.execute("BEGIN IMMEDIATE")
                    try:
                        for entry in batch:
                            if entry["compressed_json"] is None:
                                # Small or incompressible TEXT remains unchanged,
                                # but is still verified and advanced past once.
                                verify_cursor = db.execute(
                                    f"""SELECT 1 FROM {table}
                                        WHERE rowid=? AND raw_json=? AND raw_sha256=?
                                          AND raw_json_zlib IS NULL""",
                                    (entry["rowid"], entry["raw_json"], entry["raw_sha256"]),
                                )
                                unchanged = verify_cursor.fetchone()
                                verify_cursor.close()
                                if unchanged is None:
                                    raise GammaStoreError(
                                        f"legacy {table} rowid={entry['rowid']} changed during compaction"
                                    )
                                continue

                            update_cursor = db.execute(
                                f"""UPDATE {table}
                                    SET raw_json=?, raw_json_zlib=?
                                    WHERE rowid=? AND raw_json=? AND raw_sha256=?
                                      AND raw_json_zlib IS NULL""",
                                (
                                    entry["stored_json"], entry["compressed_json"],
                                    entry["rowid"], entry["raw_json"], entry["raw_sha256"],
                                ),
                            )
                            changed = update_cursor.rowcount
                            update_cursor.close()
                            if changed != 1:
                                raise GammaStoreError(
                                    f"legacy {table} rowid={entry['rowid']} changed during compaction"
                                )

                        db.execute(
                            """UPDATE gamma_payload_migrations
                               SET last_rowid=?,
                                   rows_examined=rows_examined+?,
                                   rows_compressed=rows_compressed+?,
                                   raw_bytes=raw_bytes+?,
                                   stored_bytes=stored_bytes+?,
                                   complete=0, updated_at=?
                               WHERE table_name=?""",
                            (
                                batch_last_rowid, len(batch), compressed_count,
                                batch_raw_bytes, batch_stored_bytes,
                                datetime.now(timezone.utc).isoformat(), table,
                            ),
                        )
                        db.execute("COMMIT")
                    except Exception:
                        if db.in_transaction:
                            db.execute("ROLLBACK")
                        raise
                    wal_high_water_bytes = max(
                        wal_high_water_bytes, self._checkpoint_payload_wal(db)
                    )

                summary_cursor = db.execute(
                    """SELECT cutoff_rowid, last_rowid, rows_examined,
                              rows_compressed, raw_bytes, stored_bytes, complete
                       FROM gamma_payload_migrations WHERE table_name=?""",
                    (table,),
                )
                summary = summary_cursor.fetchone()
                summary_cursor.close()
                summaries[table] = {
                    "cutoff_rowid": int(summary["cutoff_rowid"]),
                    "last_rowid": int(summary["last_rowid"]),
                    "rows_examined": int(summary["rows_examined"]),
                    "rows_compressed": int(summary["rows_compressed"]),
                    "raw_bytes": int(summary["raw_bytes"]),
                    "stored_bytes": int(summary["stored_bytes"]),
                    "wal_high_water_bytes": wal_high_water_bytes,
                    "complete": bool(summary["complete"]),
                }

        return summaries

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
