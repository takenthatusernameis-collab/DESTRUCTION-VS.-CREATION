"""Independent, read-only acceptance audit for exported Gamma SQLite snapshots.

This audit re-hashes stored raw pages and reconstructs cursor, receipt, rejected
record, checkpoint and typed-identity accounting. It is intentionally separate
from the scanner's write path and never modifies the database.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime
from collections import defaultdict
from contextlib import closing
from pathlib import Path
from typing import Any

from .gamma_reconcile import reconcile_gamma_catalogue
from .gamma_payload import MAX_RAW_JSON_BYTES, decode_payload
from .polymarket import (
    EVENT_PARSER_REVISION,
    EventIdentity,
    GammaCheckpoint,
    GammaDiscoveryError,
    MarketIdentity,
)


EXPECTED_PARTITIONS = {
    (collection, version, closed)
    for collection in ("events", "markets")
    for version in ("v1", "v2")
    for closed in (False, True)
}

# The compressed writer emits only BLOBs strictly smaller than MAX_RAW_JSON_BYTES.
MAX_COMPRESSED_PAYLOAD_BYTES = MAX_RAW_JSON_BYTES - 1

# Diagnostics are untrusted-input surfaces. Bound both the number of emitted
# buckets and the byte length of each reason string in the report.
MAX_REJECTION_REASON_BUCKETS = 50
MAX_REJECTION_REASON_BYTES = 192
# Bound diagnostic aggregation separately from the 50 MB raw-payload ceiling.
# Larger untrusted reasons remain counted as rejections but are omitted from
# diagnostic buckets/samples before SQLite returns their TEXT to Python.
MAX_REJECTION_REASON_SOURCE_BYTES = 4_096
# 43 Unicode code points are at most 172 UTF-8 bytes; the 20-byte
# suffix (ellipsis, separator and 16-hex digest) keeps labels within 192 bytes.
MAX_REJECTION_REASON_PREFIX_CHARS = (MAX_REJECTION_REASON_BYTES - 20) // 4
MAX_REJECTION_SAMPLES = 5


class GammaAuditError(RuntimeError):
    """Raised when a database cannot be independently audited."""


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False,
    )


def _sha256_text(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _is_int(value: Any, *, minimum: int = 0) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= minimum


def _table_names(db: sqlite3.Connection) -> set[str]:
    return {
        str(row[0]) for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )
    }


def _audit_partition(
    db: sqlite3.Connection, scan: sqlite3.Row
) -> dict[str, Any]:
    errors: list[str] = []
    raw_collection = scan["collection"]
    raw_version = scan["protocol_version"]
    raw_closed = scan["closed"]
    raw_page_size = scan["page_size"]
    raw_scan_id = scan["scan_id"]
    raw_parser_revision = scan["parser_revision"] if "parser_revision" in scan.keys() else 1

    if type(raw_collection) is not str or raw_collection not in {"events", "markets"}:
        errors.append("gamma_scans collection must be an exact supported string")
    if type(raw_version) is not str or raw_version not in {"v1", "v2"}:
        errors.append("gamma_scans protocol_version must be an exact supported string")
    if type(raw_closed) is not int or raw_closed not in (0, 1):
        errors.append("gamma_scans closed must be the integer 0 or 1")
    if type(raw_page_size) is not int or raw_page_size <= 0:
        errors.append("gamma_scans page_size must be a positive exact integer")
    if type(raw_scan_id) is not str:
        errors.append("gamma_scans scan_id must be an exact string")
    if type(raw_parser_revision) is not int or raw_parser_revision < 1:
        errors.append("gamma_scans parser_revision must be a positive exact integer")

    collection = raw_collection if type(raw_collection) is str else ""
    version = raw_version if type(raw_version) is str else ""
    closed = raw_closed == 1 if type(raw_closed) is int and raw_closed in (0, 1) else False
    page_size = raw_page_size if type(raw_page_size) is int and raw_page_size > 0 else 0
    scan_id = raw_scan_id if type(raw_scan_id) is str else ""
    parser_revision = raw_parser_revision if type(raw_parser_revision) is int and raw_parser_revision > 0 else 0
    expected_parser_revision = EVENT_PARSER_REVISION if collection == "events" else 1
    if parser_revision and parser_revision < expected_parser_revision:
        errors.append(
            f"event parser revision is obsolete: stored={parser_revision}, current={expected_parser_revision}"
            if collection == "events" else
            f"parser revision is obsolete: stored={parser_revision}, current={expected_parser_revision}"
        )
    expected_scan_id = f"{collection}:{version}:closed={int(closed)}:limit={page_size}"
    endpoint = f"/{collection}/keyset"
    result: dict[str, Any] = {
        "scan_id": scan_id,
        "collection": collection,
        "protocol_version": version,
        "closed": closed,
        "page_size": page_size,
        "parser_revision": parser_revision,
        "complete": False,
        "pages": 0,
        "records_seen": 0,
        "duplicate_records": 0,
        "rejected_records": 0,
        "rejection_reason_counts": [],
        "rejection_samples": [],
        "rejection_samples_omitted": 0,
        "unique_events": 0,
        "unique_markets": 0,
        "unique_tokens": 0,
        "errors": errors,
    }

    try:
        checkpoint = GammaCheckpoint.from_json(str(scan["checkpoint_json"]))
    except (GammaDiscoveryError, TypeError, ValueError) as exc:
        errors.append(f"checkpoint invalid: {type(exc).__name__}: {exc}")
        return result

    if scan_id != expected_scan_id:
        errors.append("gamma_scans primary key does not match its partition filters and page size")
    if (
        checkpoint.collection != collection
        or checkpoint.protocol_version != version
        or checkpoint.closed != closed
        or checkpoint.page_size != page_size
    ):
        errors.append("checkpoint identity does not match gamma_scans row")

    page_count = int(db.execute(
        "SELECT COUNT(*) FROM gamma_pages WHERE scan_id=?", (scan_id,)
    ).fetchone()[0])
    page_columns = {
        row["name"] for row in db.execute("PRAGMA table_info(gamma_pages)")
    }
    page_payload_column = (
        "raw_json_zlib" if "raw_json_zlib" in page_columns else "NULL"
    )
    # Inspect payload lengths in SQLite and return payload bytes only when they
    # are within the codec's writer-enforced ceiling. Selecting an oversized
    # BLOB and rejecting it later in decode_payload() would already have
    # materialized the hostile allocation in the Python process.
    pages = db.execute(
        f"""SELECT page_number, request_cursor, next_cursor,
                  CASE WHEN raw_json IS NULL
                            OR length(CAST(raw_json AS BLOB)) <= ?
                       THEN raw_json ELSE NULL END AS raw_json,
                  CASE WHEN {page_payload_column} IS NULL
                            OR (typeof({page_payload_column})='blob'
                                AND length({page_payload_column}) <= ?)
                       THEN {page_payload_column} ELSE NULL END AS raw_json_zlib,
                  length(CAST(raw_json AS BLOB)) AS raw_json_bytes,
                  length({page_payload_column}) AS raw_json_zlib_bytes,
                  typeof({page_payload_column}) AS raw_json_zlib_type,
                  raw_sha256, receipt_json, retrieved_at
           FROM gamma_pages WHERE scan_id=? ORDER BY page_number""",
        (MAX_RAW_JSON_BYTES, MAX_COMPRESSED_PAYLOAD_BYTES, scan_id),
    )
    result["pages"] = page_count
    if page_count == 0:
        errors.append("partition has no persisted source pages")

    reason_totals = db.execute(
        """SELECT COUNT(*) AS records
           FROM gamma_rejected_records
           WHERE scan_id=? AND typeof(reason)='text'""",
        (scan_id,),
    ).fetchone()
    # Do not GROUP BY untrusted reasons or materialize source-sized diagnostic
    # values. Stream rows in stable source order, returning the full reason only
    # when its UTF-8 byte length is within the much smaller diagnostic ceiling.
    # Larger reasons remain included in rejection accounting, but are omitted
    # from diagnostic buckets before SQLite returns their TEXT to Python.
    reason_rows = db.execute(
        """SELECT CASE
                     WHEN length(CAST(reason AS BLOB)) <= ? THEN reason
                     ELSE NULL
                   END AS reason_full,
                  length(CAST(reason AS BLOB)) AS reason_bytes
           FROM gamma_rejected_records
           WHERE scan_id=? AND typeof(reason)='text'
           ORDER BY page_number, item_index""",
        (MAX_REJECTION_REASON_SOURCE_BYTES, scan_id),
    )
    reason_buckets: dict[str, dict[str, Any]] = {}
    reason_records_omitted = 0
    oversized_reason_records = 0
    for row in reason_rows:
        full_reason = row["reason_full"]
        if type(full_reason) is not str:
            reason_records_omitted += 1
            oversized_reason_records += 1
            continue
        reason_digest = hashlib.sha256(full_reason.encode("utf-8")).hexdigest()
        prefix = full_reason[:MAX_REJECTION_REASON_PREFIX_CHARS]
        truncated = len(full_reason) > len(prefix)
        current = reason_buckets.get(reason_digest)
        if current is not None:
            current["count"] += 1
            continue
        if len(reason_buckets) >= MAX_REJECTION_REASON_BUCKETS:
            reason_records_omitted += 1
            continue
        bucket = len(reason_buckets)
        display_reason = (
            prefix + "...#" + reason_digest[:16] if truncated else full_reason
        )
        reason_buckets[reason_digest] = {
            "bucket": bucket,
            "reason": display_reason,
            "reason_hash": reason_digest,
            "count": 1,
            "truncated": truncated,
        }

    reason_counts = sorted(
        reason_buckets.values(),
        key=lambda item: (-item["count"], item["bucket"]),
    )
    result["rejection_reason_aggregation"] = "sha256-bounded-reason-first-50"
    result["rejection_reason_source_byte_limit"] = MAX_REJECTION_REASON_SOURCE_BYTES
    result["rejection_reason_counts"] = reason_counts
    result["rejection_reason_buckets_omitted"] = reason_records_omitted
    result["rejection_reason_buckets_omitted_is_upper_bound"] = True
    result["rejection_reason_records_omitted"] = reason_records_omitted
    result["rejection_reason_oversized_records"] = oversized_reason_records
    result["rejection_reason_records_total"] = int(reason_totals["records"])

    sample_rows = db.execute(
        """SELECT page_number, item_index,
                  CASE WHEN typeof(raw_json)='text'
                             AND length(CAST(raw_json AS BLOB)) <= ?
                       THEN raw_json ELSE NULL END AS raw_json,
                  typeof(raw_json) AS raw_json_type,
                  length(CAST(raw_json AS BLOB)) AS raw_json_bytes,
                  CASE WHEN length(CAST(reason AS BLOB)) <= ?
                       THEN reason ELSE NULL END AS reason_full,
                  length(CAST(reason AS BLOB)) AS reason_bytes
           FROM gamma_rejected_records
           WHERE scan_id=? AND typeof(reason)='text'
           ORDER BY page_number, item_index LIMIT ?""",
        (
            MAX_RAW_JSON_BYTES,
            MAX_REJECTION_REASON_SOURCE_BYTES,
            scan_id,
            MAX_REJECTION_SAMPLES,
        ),
    )
    rejection_samples = []
    for row in sample_rows:
        full_reason = row["reason_full"]
        if type(full_reason) is str:
            reason_digest = hashlib.sha256(full_reason.encode("utf-8")).hexdigest()
            prefix = full_reason[:MAX_REJECTION_REASON_PREFIX_CHARS]
            truncated = len(full_reason) > len(prefix)
            reason = (
                prefix + "...#" + reason_digest[:16] if truncated else full_reason
            )
        else:
            reason_digest = None
            truncated = True
            reason = "oversized reason omitted"
        raw_json = row["raw_json"]
        rejection_samples.append({
            "page_number": row["page_number"] if type(row["page_number"]) is int else None,
            "item_index": row["item_index"] if type(row["item_index"]) is int else None,
            "reason": reason,
            "reason_hash": reason_digest,
            "reason_truncated": truncated,
            "raw_sha256": _sha256_text(raw_json) if type(raw_json) is str else None,
        })

    result["rejection_samples"] = rejection_samples
    result["rejection_samples_omitted"] = max(
        0, int(reason_totals["records"]) - len(rejection_samples)
    )

    # Keep one ordered rejection row pending; only one page's rejected items
    # are materialized while that page is checked against its raw JSON.
    # Stage entity and token indexes before opening the page/rejection cursors.
    # Create disk-backed staging once per audit connection. Reuse the same
    # TEMP tables for all eight partitions; reconfiguring temp_store or dropping
    # a TEMP schema while the connection has active statements can lock SQLite.
    db.execute("""CREATE TEMP TABLE IF NOT EXISTS gamma_audit_seen (
        record_id TEXT PRIMARY KEY,
        raw_sha256 TEXT NOT NULL,
        first_seen_order INTEGER NOT NULL UNIQUE
    ) WITHOUT ROWID""")
    db.execute("""CREATE TEMP TABLE IF NOT EXISTS gamma_audit_expected_tokens (
        market_id TEXT NOT NULL,
        outcome TEXT NOT NULL,
        identifier_kind TEXT NOT NULL,
        identifier_value TEXT NOT NULL,
        token_id TEXT
    )""")
    db.execute("""CREATE UNIQUE INDEX IF NOT EXISTS temp.gamma_audit_expected_tokens_uq
        ON gamma_audit_expected_tokens (
            market_id, outcome, identifier_kind, identifier_value,
            token_id IS NULL, COALESCE(token_id, '')
        )""")
    db.execute("DELETE FROM temp.gamma_audit_seen")
    db.execute("DELETE FROM temp.gamma_audit_expected_tokens")

    # Read only scalar metadata for persisted rejected rows. Returning their
    # raw JSON/reason TEXT directly would materialize attacker-sized values
    # before the audit could reject them. Equality is checked inside SQLite.
    rejected_rows = db.execute(
        """SELECT page_number, item_index,
                  typeof(raw_json) AS raw_json_type,
                  length(CAST(raw_json AS BLOB)) AS raw_json_bytes,
                  typeof(reason) AS reason_type,
                  length(CAST(reason AS BLOB)) AS reason_bytes
           FROM gamma_rejected_records WHERE scan_id=?
           ORDER BY page_number, item_index""",
        (scan_id,),
    )
    pending_rejected = next(iter(rejected_rows), None)

    page_hashes: list[str] = []
    cursor_history: set[str] = set()
    request_cursor: str | None = None
    sum_unique = 0
    sum_duplicates = 0
    sum_rejected = 0
    sum_items = 0
    request_limits: list[int] = []
    attempt_history_seen = False
    previous_request_limit: int | None = None

    for expected_page_number, page in enumerate(pages, start=1):
        raw_page_number = page["page_number"]
        if type(raw_page_number) is not int or raw_page_number < 1:
            errors.append("gamma_pages page_number must be a positive exact integer")
            page_number = expected_page_number
        else:
            page_number = raw_page_number
        if page_number != expected_page_number:
            errors.append(
                f"page sequence gap: expected {expected_page_number}, found {page_number}"
            )

        if page["request_cursor"] != request_cursor:
            errors.append(
                f"page {page_number} request cursor does not continue the prior page"
            )

        compressed_size = page["raw_json_zlib_bytes"]
        if compressed_size is not None and (
            page["raw_json_zlib_type"] != "blob"
            or type(compressed_size) is not int
            or compressed_size > MAX_COMPRESSED_PAYLOAD_BYTES
        ):
            errors.append(
                f"page {page_number} compressed raw JSON is not a bounded "
                f"SQLite BLOB (maximum {MAX_COMPRESSED_PAYLOAD_BYTES} bytes)"
            )
            continue
        raw_text_size = page["raw_json_bytes"]
        if raw_text_size is not None and (
            type(raw_text_size) is not int or raw_text_size > MAX_RAW_JSON_BYTES
        ):
            errors.append(
                f"page {page_number} legacy raw JSON exceeds the "
                f"{MAX_RAW_JSON_BYTES}-byte storage ceiling"
            )
            continue

        try:
            raw_page_text = decode_payload(
                page["raw_json"], page["raw_json_zlib"]
            )
            raw_page = json.loads(raw_page_text)
            canonical = _canonical_json(raw_page)
            if canonical != raw_page_text:
                errors.append(f"page {page_number} raw JSON is not canonical")
            digest = _sha256_text(raw_page_text)
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            errors.append(f"page {page_number} raw JSON invalid: {exc}")
            continue

        page_hashes.append(digest)
        if digest != page["raw_sha256"]:
            errors.append(f"page {page_number} raw SHA-256 mismatch")

        if not isinstance(raw_page, dict):
            errors.append(f"page {page_number} root must be an object")
            continue
        items = raw_page.get(collection)
        if not isinstance(items, list):
            errors.append(f"page {page_number} lacks its {collection} array")
            continue

        next_cursor = raw_page.get("next_cursor")
        if next_cursor != page["next_cursor"]:
            errors.append(f"page {page_number} stored next cursor differs from raw page")
        if next_cursor is not None:
            if not isinstance(next_cursor, str) or not next_cursor.strip():
                errors.append(f"page {page_number} next cursor is malformed")
            elif next_cursor == request_cursor or next_cursor in cursor_history:
                errors.append(f"page {page_number} repeats a keyset cursor")
            else:
                cursor_history.add(next_cursor)

        expected_rejected: dict[int, tuple[str, str]] = {}
        page_unique = 0
        page_duplicates = 0

        for item_index, item in enumerate(items):
            try:
                record = (
                    EventIdentity.from_payload(item, requested_version=version)
                    if collection == "events"
                    else MarketIdentity.from_payload(item, requested_version=version)
                )
                record_id = record.event_id if isinstance(record, EventIdentity) else record.market_id
                record_hash = record.raw_sha256
            except (GammaDiscoveryError, TypeError, ValueError) as exc:
                try:
                    raw_item_json = _canonical_json(item)
                except (TypeError, ValueError) as json_exc:
                    errors.append(f"page {page_number} rejected item {item_index} cannot be canonicalized: {json_exc}")
                    continue
                expected_rejected[item_index] = (
                    raw_item_json, f"{type(exc).__name__}: {exc}"
                )
                continue

            inserted = db.execute(
                """INSERT OR IGNORE INTO temp.gamma_audit_seen
                   (record_id, raw_sha256, first_seen_order)
                   VALUES (?, ?, ?)""",
                (record_id, record_hash, sum_unique + page_unique),
            )
            if inserted.rowcount == 1:
                page_unique += 1
                if isinstance(record, MarketIdentity):
                    for token in record.outcome_tokens:
                        db.execute(
                            """INSERT OR IGNORE INTO temp.gamma_audit_expected_tokens
                               (market_id, outcome, identifier_kind, identifier_value, token_id)
                               VALUES (?, ?, ?, ?, ?)""",
                            (
                                record_id, token.outcome, token.identifier_kind,
                                token.identifier_value, token.token_id,
                            ),
                        )
                continue

            prior = db.execute(
                "SELECT raw_sha256 FROM temp.gamma_audit_seen WHERE record_id=?",
                (record_id,),
            ).fetchone()
            if prior is None:
                errors.append(f"identity staging lost record {record_id}")
                continue
            if prior["raw_sha256"] == record_hash:
                page_duplicates += 1
            else:
                expected_rejected[item_index] = (
                    record.raw_json,
                    f"GammaDiscoveryError: duplicate {collection[:-1]} ID has conflicting raw payload: {record_id}",
                )

        persisted_indexes: set[int] = set()
        while pending_rejected is not None:
            rejected_page = pending_rejected["page_number"]
            if type(rejected_page) is not int or rejected_page < 1:
                errors.append(
                    "gamma_rejected_records page_number must be a positive exact integer"
                )
                pending_rejected = next(iter(rejected_rows), None)
                continue
            if rejected_page < page_number:
                errors.append("rejected records reference pages absent from gamma_pages")
                pending_rejected = next(iter(rejected_rows), None)
                continue
            if rejected_page > page_number:
                break

            item_index = pending_rejected["item_index"]
            if type(item_index) is not int or item_index < 0:
                errors.append(
                    "gamma_rejected_records item_index must be a nonnegative exact integer"
                )
            elif item_index in persisted_indexes:
                errors.append(f"page {page_number} has duplicate rejected item index {item_index}")
            else:
                persisted_indexes.add(item_index)
                if pending_rejected["raw_json_type"] != "text":
                    errors.append("gamma_rejected_records raw_json must be exact text")
                elif (
                    type(pending_rejected["raw_json_bytes"]) is not int
                    or pending_rejected["raw_json_bytes"] > MAX_RAW_JSON_BYTES
                ):
                    errors.append(
                        f"gamma_rejected_records raw_json exceeds the {MAX_RAW_JSON_BYTES}-byte safety ceiling"
                    )
                elif pending_rejected["reason_type"] != "text":
                    errors.append("gamma_rejected_records reason must be exact text")
                elif (
                    type(pending_rejected["reason_bytes"]) is not int
                    or pending_rejected["reason_bytes"] > MAX_RAW_JSON_BYTES
                ):
                    errors.append(
                        f"gamma_rejected_records reason exceeds the {MAX_RAW_JSON_BYTES}-byte safety ceiling"
                    )
                else:
                    expected = expected_rejected.get(item_index)
                    if expected is None:
                        errors.append(
                            f"page {page_number} rejected-record rows do not match raw response validation"
                        )
                    else:
                        matches = db.execute(
                            """SELECT raw_json = ? AS raw_matches,
                                      reason = ? AS reason_matches
                               FROM gamma_rejected_records
                               WHERE scan_id=? AND page_number=? AND item_index=?""",
                            (expected[0], expected[1], scan_id, rejected_page, item_index),
                        ).fetchone()
                        if matches is None or not matches["raw_matches"] or not matches["reason_matches"]:
                            errors.append(
                                f"page {page_number} rejected-record row {item_index} does not match raw response validation"
                            )
            pending_rejected = next(iter(rejected_rows), None)

        if persisted_indexes != set(expected_rejected):
            errors.append(f"page {page_number} rejected-record rows do not match raw response validation")

        page_rejected = len(expected_rejected)
        page_items = len(items)
        sum_unique += page_unique
        sum_duplicates += page_duplicates
        sum_rejected += page_rejected
        sum_items += page_items

        try:
            receipt_text = str(page["receipt_json"])
            receipt = json.loads(receipt_text)
            if not isinstance(receipt, dict):
                errors.append(f"page {page_number} receipt root must be an object")
                request_cursor = next_cursor
                continue
            if _canonical_json(receipt) != receipt_text:
                errors.append(f"page {page_number} receipt JSON is not canonical")
            if type(receipt.get("closed")) is not bool:
                errors.append(f"page {page_number} receipt closed must be a JSON boolean")
            if type(receipt.get("scan_complete")) is not bool:
                errors.append(f"page {page_number} receipt scan_complete must be a JSON boolean")
            for counter_name in ("item_count", "unique_count", "duplicate_count", "rejected_count"):
                if not _is_int(receipt.get(counter_name), minimum=0):
                    errors.append(f"page {page_number} receipt {counter_name} must be a nonnegative JSON integer")
            retrieved_at = receipt.get("retrieved_at")
            try:
                parsed_retrieved_at = datetime.fromisoformat(retrieved_at) if isinstance(retrieved_at, str) else None
            except ValueError:
                parsed_retrieved_at = None
            if parsed_retrieved_at is None or parsed_retrieved_at.tzinfo is None or parsed_retrieved_at.utcoffset() is None:
                errors.append(f"page {page_number} receipt retrieved_at must be timezone-aware ISO-8601")
            expected_receipt = {
                "source_host": "gamma-api.polymarket.com",
                "endpoint": endpoint,
                "protocol_version": version,
                "closed": closed,
                "request_cursor": page["request_cursor"],
                "next_cursor": page["next_cursor"],
                "retrieved_at": page["retrieved_at"],
                "page_sha256": digest,
                "item_count": page_items,
                "unique_count": page_unique,
                "duplicate_count": page_duplicates,
                "rejected_count": page_rejected,
                "scan_complete": next_cursor is None,
            }
            if "parser_revision" in receipt or parser_revision > 1:
                expected_receipt["parser_revision"] = parser_revision
            for key, value in expected_receipt.items():
                if receipt.get(key) != value:
                    errors.append(f"page {page_number} receipt field {key} mismatch")
            request_limit = receipt.get("request_limit")
            request_limit_valid = _is_int(request_limit, minimum=1) and request_limit <= page_size
            if not request_limit_valid:
                errors.append(f"page {page_number} request_limit is invalid")
            else:
                request_limits.append(request_limit)
                if page_items > request_limit:
                    errors.append(f"page {page_number} item_count exceeds request_limit")

            if request_limit_valid:
                attempts = receipt.get("request_attempts")
                size_failures = receipt.get("size_limit_failures")
                if attempts is None and size_failures is None:
                    # Legacy receipts predate attempt-history telemetry. Preserve
                    # compatibility, but do not permit gaps after telemetry starts.
                    if attempt_history_seen:
                        errors.append(
                            f"page {page_number} request attempt history is missing after telemetry began"
                        )
                elif attempts is None or size_failures is None:
                    attempt_history_seen = True
                    errors.append(
                        f"page {page_number} request attempt history fields must be supplied together"
                    )
                else:
                    attempt_history_seen = True
                    if (not isinstance(attempts, list) or not attempts
                            or any(not _is_int(value, minimum=1) or value > page_size
                                   for value in attempts)):
                        errors.append(
                            f"page {page_number} request_attempts must be a nonempty array of bounded positive JSON integers"
                        )
                    else:
                        if attempts[-1] != request_limit:
                            errors.append(
                                f"page {page_number} final request attempt differs from request_limit"
                            )
                        if previous_request_limit is not None and attempts[0] != previous_request_limit:
                            errors.append(
                                f"page {page_number} first request attempt does not continue the prior effective limit"
                            )
                        if any(current != max(1, previous // 2)
                               for previous, current in zip(attempts, attempts[1:])):
                            errors.append(
                                f"page {page_number} adaptive request attempts do not follow safe halving"
                            )
                    if (not _is_int(size_failures, minimum=0)
                            or (isinstance(attempts, list)
                                and size_failures != len(attempts) - 1)):
                        errors.append(
                            f"page {page_number} size_limit_failures does not reconcile with request_attempts"
                        )
                previous_request_limit = request_limit
            if page_items != page_unique + page_duplicates + page_rejected:
                errors.append(f"page {page_number} receipt counters do not reconcile")
        except (TypeError, ValueError, AttributeError, json.JSONDecodeError) as exc:
            errors.append(f"page {page_number} receipt invalid: {exc}")

        request_cursor = next_cursor

    while pending_rejected is not None:
        rejected_page = pending_rejected["page_number"]
        if type(rejected_page) is not int or rejected_page < 1:
            errors.append(
                "gamma_rejected_records page_number must be a positive exact integer"
            )
        else:
            errors.append("rejected records reference pages absent from gamma_pages")
        pending_rejected = next(iter(rejected_rows), None)
    if page_count != checkpoint.pages_completed:
        errors.append("gamma_pages count differs from checkpoint pages_completed")
    seen_count = int(db.execute(
        "SELECT COUNT(*) FROM temp.gamma_audit_seen"
    ).fetchone()[0])
    if checkpoint.compact_storage:
        # Compact schema-v4 heads intentionally externalize page hashes, cursor
        # history and identity fingerprints into normalized SQLite ledgers.
        if checkpoint.seen_fingerprints or checkpoint.page_hashes or checkpoint.cursor_history:
            errors.append("compact checkpoint unexpectedly contains inline history arrays")
    else:
        if tuple(page_hashes) != checkpoint.page_hashes:
            errors.append("ordered raw page hashes differ from checkpoint")
        if tuple(sorted(cursor_history)) != checkpoint.cursor_history:
            errors.append("page cursor chain differs from checkpoint cursor_history")
        if len(checkpoint.seen_fingerprints) != seen_count:
            errors.append("recomputed record ID/SHA-256 fingerprint count differs from checkpoint")
        else:
            reconstructed = db.execute(
                "SELECT record_id, raw_sha256 FROM temp.gamma_audit_seen ORDER BY first_seen_order"
            )
            if any(
                (row["record_id"], row["raw_sha256"]) != pair
                for row, pair in zip(reconstructed, checkpoint.seen_fingerprints)
            ):
                errors.append("recomputed record ID/SHA-256 fingerprints differ from checkpoint")
    if request_cursor != checkpoint.after_cursor:
        errors.append("final page cursor differs from checkpoint after_cursor")
    if request_limits:
        if request_limits[-1] != checkpoint.effective_page_size:
            errors.append("final page request_limit differs from checkpoint effective_page_size")
        if any(later > earlier for earlier, later in zip(request_limits, request_limits[1:])):
            errors.append("page request_limit increased after an adaptive reduction")
    if sum_unique != checkpoint.records_seen or seen_count != checkpoint.records_seen:
        errors.append("unique page record count differs from checkpoint records_seen")
    if sum_duplicates != checkpoint.duplicate_records:
        errors.append("duplicate page count differs from checkpoint duplicate_records")
    if sum_rejected != checkpoint.rejected_records:
        errors.append("rejected page count differs from checkpoint rejected_records")
    if sum_items != sum_unique + sum_duplicates + sum_rejected:
        errors.append("raw page item totals do not reconcile")
    if not checkpoint.complete or request_cursor is not None:
        errors.append("partition has not reached a null completion cursor")
    if checkpoint.rejected_records != 0:
        errors.append("partition contains rejected records and is not acceptable")

    if collection == "events":
        observed_count = int(db.execute(
            "SELECT COUNT(*) FROM gamma_events WHERE scan_id=?", (scan_id,)
        ).fetchone()[0])
        mismatch_count = int(db.execute(
            """SELECT COUNT(*) FROM gamma_events AS actual
               LEFT JOIN temp.gamma_audit_seen AS expected
                 ON expected.record_id=actual.event_id
               WHERE actual.scan_id=?
                 AND (expected.record_id IS NULL OR expected.raw_sha256 != actual.raw_sha256)""",
            (scan_id,),
        ).fetchone()[0]) + int(db.execute(
            """SELECT COUNT(*) FROM temp.gamma_audit_seen AS expected
               WHERE NOT EXISTS (
                   SELECT 1 FROM gamma_events AS actual
                   WHERE actual.scan_id=? AND actual.event_id=expected.record_id
               )""",
            (scan_id,),
        ).fetchone()[0])
        identity_rows_match = mismatch_count == 0 and observed_count == seen_count
        event_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(gamma_events)")
        }
        event_payload_column = (
            "raw_json_zlib" if "raw_json_zlib" in event_columns else "NULL"
        )
        rows = db.execute(
            f"""SELECT event_id,
                       CASE WHEN raw_json IS NULL
                                 OR length(CAST(raw_json AS BLOB)) <= ?
                            THEN raw_json ELSE NULL END AS raw_json,
                       CASE WHEN {event_payload_column} IS NULL
                                 OR (typeof({event_payload_column})='blob'
                                     AND length({event_payload_column}) <= ?)
                            THEN {event_payload_column} ELSE NULL END AS raw_json_zlib,
                       length(CAST(raw_json AS BLOB)) AS raw_json_bytes,
                       length({event_payload_column}) AS raw_json_zlib_bytes,
                       typeof({event_payload_column}) AS raw_json_zlib_type,
                       raw_sha256
                FROM gamma_events WHERE scan_id=? ORDER BY event_id""",
            (MAX_RAW_JSON_BYTES, MAX_COMPRESSED_PAYLOAD_BYTES, scan_id),
        )
        for row in rows:
            event_id = str(row["event_id"])
            raw_text_size = row["raw_json_bytes"]
            if type(raw_text_size) is not int or raw_text_size > MAX_RAW_JSON_BYTES:
                errors.append(
                    f"event {event_id} raw JSON exceeds the {MAX_RAW_JSON_BYTES}-byte storage ceiling"
                )
                identity_rows_match = False
                continue
            compressed_size = row["raw_json_zlib_bytes"]
            if compressed_size is not None and (
                row["raw_json_zlib_type"] != "blob"
                or type(compressed_size) is not int
                or compressed_size > MAX_COMPRESSED_PAYLOAD_BYTES
            ):
                errors.append(
                    f"event {event_id} compressed raw JSON is not a bounded SQLite BLOB "
                    f"(maximum {MAX_COMPRESSED_PAYLOAD_BYTES} bytes)"
                )
                identity_rows_match = False
                continue
            try:
                raw_json = decode_payload(row["raw_json"], row["raw_json_zlib"])
            except (TypeError, ValueError) as exc:
                errors.append(f"event {event_id} stored raw payload is invalid: {exc}")
                identity_rows_match = False
                continue
            digest = _sha256_text(raw_json)
            if digest != row["raw_sha256"]:
                errors.append(f"event {event_id} stored raw SHA-256 mismatch")
                identity_rows_match = False
            try:
                payload = json.loads(raw_json)
                if _canonical_json(payload) != raw_json or payload.get("id") != event_id:
                    errors.append(f"event {event_id} stored raw record identity/canonical form mismatch")
                    identity_rows_match = False
            except (TypeError, ValueError, json.JSONDecodeError):
                errors.append(f"event {event_id} stored raw JSON is invalid")
                identity_rows_match = False
        if not identity_rows_match:
            errors.append("persisted event identity rows differ from accepted raw page records")
        result["unique_events"] = observed_count
    else:
        observed_market_count = int(db.execute(
            "SELECT COUNT(*) FROM gamma_markets WHERE scan_id=?", (scan_id,)
        ).fetchone()[0])
        mismatch_count = int(db.execute(
            """SELECT COUNT(*) FROM gamma_markets AS actual
               LEFT JOIN temp.gamma_audit_seen AS expected
                 ON expected.record_id=actual.market_id
               WHERE actual.scan_id=?
                 AND (expected.record_id IS NULL OR expected.raw_sha256 != actual.raw_sha256)""",
            (scan_id,),
        ).fetchone()[0]) + int(db.execute(
            """SELECT COUNT(*) FROM temp.gamma_audit_seen AS expected
               WHERE NOT EXISTS (
                   SELECT 1 FROM gamma_markets AS actual
                   WHERE actual.scan_id=? AND actual.market_id=expected.record_id
               )""",
            (scan_id,),
        ).fetchone()[0])
        identity_rows_match = mismatch_count == 0 and observed_market_count == seen_count
        market_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(gamma_markets)")
        }
        market_payload_column = (
            "raw_json_zlib" if "raw_json_zlib" in market_columns else "NULL"
        )
        rows = db.execute(
            f"""SELECT market_id, protocol_version, condition_id,
                       CASE WHEN raw_json IS NULL
                                 OR length(CAST(raw_json AS BLOB)) <= ?
                            THEN raw_json ELSE NULL END AS raw_json,
                       CASE WHEN {market_payload_column} IS NULL
                                 OR (typeof({market_payload_column})='blob'
                                     AND length({market_payload_column}) <= ?)
                            THEN {market_payload_column} ELSE NULL END AS raw_json_zlib,
                       length(CAST(raw_json AS BLOB)) AS raw_json_bytes,
                       length({market_payload_column}) AS raw_json_zlib_bytes,
                       typeof({market_payload_column}) AS raw_json_zlib_type,
                       raw_sha256
                FROM gamma_markets WHERE scan_id=? ORDER BY market_id""",
            (MAX_RAW_JSON_BYTES, MAX_COMPRESSED_PAYLOAD_BYTES, scan_id),
        )
        for row in rows:
            market_id = str(row["market_id"])
            raw_text_size = row["raw_json_bytes"]
            if type(raw_text_size) is not int or raw_text_size > MAX_RAW_JSON_BYTES:
                errors.append(
                    f"market {market_id} raw JSON exceeds the {MAX_RAW_JSON_BYTES}-byte storage ceiling"
                )
                identity_rows_match = False
                continue
            compressed_size = row["raw_json_zlib_bytes"]
            if compressed_size is not None and (
                row["raw_json_zlib_type"] != "blob"
                or type(compressed_size) is not int
                or compressed_size > MAX_COMPRESSED_PAYLOAD_BYTES
            ):
                errors.append(
                    f"market {market_id} compressed raw JSON is not a bounded SQLite BLOB "
                    f"(maximum {MAX_COMPRESSED_PAYLOAD_BYTES} bytes)"
                )
                identity_rows_match = False
                continue
            try:
                raw_json = decode_payload(row["raw_json"], row["raw_json_zlib"])
            except (TypeError, ValueError) as exc:
                errors.append(f"market {market_id} stored raw payload is invalid: {exc}")
                identity_rows_match = False
                continue
            digest = _sha256_text(raw_json)
            if digest != row["raw_sha256"]:
                errors.append(f"market {market_id} stored raw SHA-256 mismatch")
                identity_rows_match = False
            try:
                parsed = MarketIdentity.from_payload(
                    json.loads(raw_json), requested_version=version
                )
                if (
                    parsed.raw_json != raw_json
                    or parsed.market_id != market_id
                    or row["protocol_version"] != parsed.protocol_version
                    or row["condition_id"] != parsed.condition_id
                ):
                    errors.append(f"market {market_id} stored raw identity/canonical form mismatch")
                    identity_rows_match = False
            except (GammaDiscoveryError, TypeError, ValueError, json.JSONDecodeError) as exc:
                errors.append(f"market {market_id} stored record invalid: {exc}")
                identity_rows_match = False
        if not identity_rows_match:
            errors.append("persisted market identity rows differ from accepted raw page records")

        observed_token_count = int(db.execute(
            "SELECT COUNT(*) FROM gamma_tokens WHERE scan_id=?", (scan_id,)
        ).fetchone()[0])
        expected_token_count = int(db.execute(
            "SELECT COUNT(*) FROM temp.gamma_audit_expected_tokens"
        ).fetchone()[0])
        token_mismatch_count = int(db.execute(
            """SELECT COUNT(*) FROM gamma_tokens AS actual
               WHERE actual.scan_id=? AND NOT EXISTS (
                   SELECT 1 FROM temp.gamma_audit_expected_tokens AS expected
                   WHERE expected.market_id=actual.market_id
                     AND expected.outcome=actual.outcome
                     AND expected.identifier_kind=actual.identifier_kind
                     AND expected.identifier_value=actual.identifier_value
                     AND expected.token_id IS actual.token_id
               )""",
            (scan_id,),
        ).fetchone()[0]) + int(db.execute(
            """SELECT COUNT(*) FROM temp.gamma_audit_expected_tokens AS expected
               WHERE NOT EXISTS (
                   SELECT 1 FROM gamma_tokens AS actual
                   WHERE actual.scan_id=? AND actual.market_id=expected.market_id
                     AND actual.outcome=expected.outcome
                     AND actual.identifier_kind=expected.identifier_kind
                     AND actual.identifier_value=expected.identifier_value
                     AND actual.token_id IS expected.token_id
               )""",
            (scan_id,),
        ).fetchone()[0])
        if token_mismatch_count != 0 or observed_token_count != expected_token_count:
            errors.append("persisted typed outcome-token rows differ from market records")
        result["unique_markets"] = observed_market_count
        result["unique_tokens"] = observed_token_count

    result["records_seen"] = checkpoint.records_seen
    result["duplicate_records"] = checkpoint.duplicate_records
    result["rejected_records"] = checkpoint.rejected_records
    result["complete"] = not errors
    return result


def audit_gamma_database(
    database_path: str | Path,
    *,
    manifest_path: str | Path | None = None,
) -> dict[str, Any]:
    """Independently verify snapshot, SQLite, all eight partitions and reconciliation."""
    path = Path(database_path).resolve()
    errors: list[str] = []
    if not path.is_file() or path.stat().st_size <= 0:
        raise GammaAuditError("database is missing or empty")

    sidecars = [
        str(Path(str(path) + suffix))
        for suffix in ("-wal", "-shm")
        if Path(str(path) + suffix).exists()
    ]
    standalone = not sidecars
    journal_mode = None
    integrity: list[str] = []
    foreign_keys: list[list[Any]] = []
    partitions: list[dict[str, Any]] = []
    partition_errors: list[str] = []
    reconciliation: dict[str, Any] | None = None
    manifest_verified: bool | None = None

    if manifest_path is None:
        manifest_verified = False
        errors.append("matching standalone snapshot manifest is required for catalogue acceptance")
    else:
        try:
            from .gamma_snapshot import verify_existing_snapshot
            verified = verify_existing_snapshot(path, manifest_path)
            manifest_verified = True
            if verified["sqlite"]["journal_mode"] != "delete":
                errors.append("manifest-verified snapshot is not in DELETE journal mode")
        except Exception as exc:
            manifest_verified = False
            errors.append(f"snapshot manifest verification failed: {type(exc).__name__}: {exc}")

    try:
        uri = path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=30)) as db:
            db.row_factory = sqlite3.Row
            # SQLite only permits temp_store changes before a transaction or
            # TEMP objects exist. Configure disk-backed audit staging once,
            # before any reads can open cursors or partition staging begins.
            db.execute("PRAGMA temp_store=FILE")
            db.execute("PRAGMA temp.cache_size=-8192")
            journal_mode = str(db.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            integrity = [str(row[0]) for row in db.execute("PRAGMA integrity_check")]
            foreign_keys = [list(row) for row in db.execute("PRAGMA foreign_key_check")]
            required_tables = {
                "gamma_scans", "gamma_pages", "gamma_events", "gamma_markets",
                "gamma_tokens", "gamma_rejected_records",
            }
            missing_tables = required_tables - _table_names(db)
            if missing_tables:
                errors.append("missing required tables: " + ", ".join(sorted(missing_tables)))
            else:
                scan_columns = {
                    row["name"] for row in db.execute("PRAGMA table_info(gamma_scans)")
                }
                parser_revision_expression = (
                    "parser_revision" if "parser_revision" in scan_columns
                    else "1 AS parser_revision"
                )
                scans = db.execute(
                    f"""SELECT scan_id, collection, protocol_version, closed,
                               page_size, {parser_revision_expression}, checkpoint_json
                        FROM gamma_scans ORDER BY collection, protocol_version, closed, page_size"""
                ).fetchall()
                scan_groups: dict[tuple[str, str, bool], list[sqlite3.Row]] = defaultdict(list)
                unexpected: list[str] = []
                for scan in scans:
                    key = (str(scan["collection"]), str(scan["protocol_version"]), bool(scan["closed"]))
                    if key not in EXPECTED_PARTITIONS:
                        unexpected.append(str(scan["scan_id"]))
                    else:
                        scan_groups[key].append(scan)
                if unexpected:
                    errors.append("unexpected scan partitions: " + ", ".join(sorted(unexpected)))

                for key in sorted(EXPECTED_PARTITIONS):
                    grouped = scan_groups.get(key, [])
                    if not grouped:
                        partition_errors.append(f"missing partition: {key}")
                        continue
                    if len(grouped) != 1:
                        partition_errors.append(f"ambiguous partition has {len(grouped)} scan IDs: {key}")
                        continue
                    partition = _audit_partition(db, grouped[0])
                    partitions.append(partition)
                    for problem in partition["errors"]:
                        partition_errors.append(f"{key}: {problem}")
                if set(scan_groups) != EXPECTED_PARTITIONS:
                    errors.append("persisted scan set does not equal the expected eight partitions")
    except sqlite3.Error as exc:
        raise GammaAuditError(f"database cannot be opened read-only: {exc}") from exc

    if not standalone:
        errors.append("snapshot has WAL/SHM sidecars and is not independently standalone")
    if journal_mode != "delete":
        errors.append(f"journal mode is not DELETE: {journal_mode!r}")
    if integrity != ["ok"]:
        errors.append("PRAGMA integrity_check did not return exactly ['ok']")
    if foreign_keys:
        errors.append(f"PRAGMA foreign_key_check found {len(foreign_keys)} violations")

    errors.extend(partition_errors)

    try:
        reconciliation = reconcile_gamma_catalogue(path).to_dict()
    except Exception as exc:
        errors.append(f"cross-partition reconciliation failed: {type(exc).__name__}: {exc}")
    if reconciliation is not None:
        if not reconciliation.get("ingestion_complete"):
            errors.append("cross-partition reconciliation reports ingestion_complete=false")
        if not reconciliation.get("complete") or reconciliation.get("conflict_count") != 0:
            errors.append("cross-partition reconciliation is not conflict-free and complete")
        if reconciliation.get("events", 0) <= 0 or reconciliation.get("markets", 0) <= 0:
            errors.append("catalogue has no verified events or markets")

    result = {
        "schema_version": 1,
        "database_path": str(path),
        "database_bytes": path.stat().st_size,
        "standalone": standalone,
        "sidecars": sidecars,
        "journal_mode": journal_mode,
        "integrity_check": integrity,
        "foreign_key_violations": foreign_keys,
        "manifest_verified": manifest_verified,
        "partitions_expected": 8,
        "partitions_verified": sum(bool(item["complete"]) for item in partitions),
        "partitions": partitions,
        "reconciliation": reconciliation,
        "accepted": not errors,
        "errors": errors,
    }
    return result


def _write_report_atomic(path: str | Path, payload: dict[str, Any]) -> None:
    """Atomically publish a machine-readable audit report."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(
        payload, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False
    ) + "\n"
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n",
            dir=destination.parent, prefix=f".{destination.name}.",
            suffix=".tmp", delete=False,
        ) as handle:
            temporary_name = handle.name
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, destination)
        temporary_name = None
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only independent integrity, provenance and eight-partition Gamma catalogue audit."
    )
    parser.add_argument("--database", required=True, help="Standalone Gamma snapshot SQLite path")
    parser.add_argument("--manifest", required=True, help="Required matching standalone snapshot manifest JSON path")
    parser.add_argument("--report", help="Optional path for an atomically written full audit report JSON")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        result = audit_gamma_database(args.database, manifest_path=args.manifest)
    except Exception as exc:
        result = {
            "schema_version": 1,
            "accepted": False,
            "errors": [f"{type(exc).__name__}: {exc}"],
        }
        try:
            if args.report:
                _write_report_atomic(args.report, result)
        except Exception as report_exc:
            print(json.dumps({
                "accepted": False,
                "error": f"audit failed: {type(exc).__name__}: {exc}; report write failed: {type(report_exc).__name__}: {report_exc}",
            }, sort_keys=True))
            return 2
        print(json.dumps({
            "accepted": False,
            "error": f"{type(exc).__name__}: {exc}",
            "report_path": args.report,
        }, sort_keys=True))
        return 2

    try:
        if args.report:
            _write_report_atomic(args.report, result)
    except Exception as exc:
        print(json.dumps({
            "accepted": False,
            "error": f"audit report write failed: {type(exc).__name__}: {exc}",
        }, sort_keys=True))
        return 2

    if args.report:
        print(json.dumps({
            "accepted": result["accepted"],
            "partitions_verified": result["partitions_verified"],
            "partitions_expected": result["partitions_expected"],
            "error_count": len(result["errors"]),
            "report_path": str(args.report),
        }, sort_keys=True))
    else:
        print(json.dumps(result, sort_keys=True, ensure_ascii=False, allow_nan=False))
    return 0 if result["accepted"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
