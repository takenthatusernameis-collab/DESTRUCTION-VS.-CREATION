"""Independent read-only reconciliation of a Polymarket paper-account snapshot.

The auditor opens an immutable SQLite snapshot in read-only mode, verifies
SQLite integrity and append-only guards, independently recomputes every
ledger digest, checks a separately supplied terminal anchor and then rebuilds
the account from the complete global event stream. It never mutates the file.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .ledger import LedgerEvent
from .polymarket_account import (
    PolymarketAccountIntegrityError,
    PolymarketPaperAccountProjection,
)

_GENESIS = "0" * 64
_REQUIRED_COLUMNS = {
    "sequence", "event_id", "account_id", "event_type", "occurred_at",
    "payload_json", "previous_hash", "event_hash",
}
_REQUIRED_TRIGGERS = {
    "ledger_events_reject_update",
    "ledger_events_reject_delete",
}


class PolymarketAuditError(RuntimeError):
    """Raised when an account snapshot cannot be independently reconciled."""


@dataclass(frozen=True, slots=True)
class PolymarketAuditReport:
    account_id: str
    account_currency: str
    database_sha256: str
    sqlite_integrity: str
    foreign_key_violations: int
    event_count: int
    final_sequence: int
    final_hash: str
    account_snapshot: dict[str, Any]


def _canonical_payload(payload: Any) -> str:
    if type(payload) is not dict:
        raise PolymarketAuditError("ledger payload must be a JSON object")

    def validate(value: Any, path: str) -> None:
        kind = type(value)
        if kind is float or kind is Decimal:
            raise PolymarketAuditError(
                f"{path} contains a non-canonical numeric value; financial values must be strings"
            )
        if kind is dict:
            for key, child in dict.items(value):
                if type(key) is not str:
                    raise PolymarketAuditError(f"{path} contains a non-string key")
                validate(child, f"{path}.{key}")
        elif kind is list:
            for index, child in enumerate(value):
                validate(child, f"{path}[{index}]")
        elif kind not in (str, int, bool, type(None)):
            raise PolymarketAuditError(f"{path} contains an unsupported JSON value")

    validate(payload, "payload")
    return json.dumps(
        payload, sort_keys=True, separators=(",", ":"),
        ensure_ascii=False, allow_nan=False,
    )


def _event_digest(
    sequence: int,
    event_id: str,
    account_id: str,
    event_type: str,
    occurred_at: str,
    payload_json: str,
    previous_hash: str,
) -> str:
    # Deliberately separate implementation from AppendOnlyLedger._hash_event.
    material = {
        "sequence": sequence,
        "event_id": event_id,
        "account_id": account_id,
        "event_type": event_type,
        "occurred_at": occurred_at,
        "payload_json": payload_json,
        "previous_hash": previous_hash,
    }
    encoded = json.dumps(
        material, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _aware_timestamp(value: str) -> None:
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError) as exc:
        raise PolymarketAuditError("ledger event timestamp is not ISO-8601") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise PolymarketAuditError("ledger event timestamp must include a UTC offset")


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as stream:
            while True:
                block = stream.read(1024 * 1024)
                if not block:
                    break
                digest.update(block)
    except OSError as exc:
        raise PolymarketAuditError(f"cannot read database snapshot: {exc}") from exc
    return digest.hexdigest()


def audit_polymarket_database(
    database_path: str | Path,
    *,
    account_id: str,
    account_currency: str,
    expected_database_sha256: str,
    expected_final_sequence: int,
    expected_final_hash: str,
) -> PolymarketAuditReport:
    """Verify an immutable snapshot against an external manifest and replay it.

    The expected SHA-256 and terminal sequence/hash must come from the primary
    run's separately preserved manifest. A valid hash chain alone cannot prove
    that a database was not truncated to an earlier valid prefix.
    """
    if type(account_id) is not str or not account_id.strip():
        raise PolymarketAuditError("account_id must be a non-empty built-in string")
    if type(account_currency) is not str or not account_currency.strip():
        raise PolymarketAuditError("account_currency must be a non-empty built-in string")
    if (
        type(expected_database_sha256) is not str
        or len(expected_database_sha256) != 64
        or any(char not in "0123456789abcdef" for char in expected_database_sha256)
    ):
        raise PolymarketAuditError("expected database SHA-256 must be lowercase hexadecimal")
    if type(expected_final_sequence) is not int or expected_final_sequence < 0:
        raise PolymarketAuditError("expected final sequence must be a nonnegative built-in integer")
    if (
        type(expected_final_hash) is not str
        or len(expected_final_hash) != 64
        or any(char not in "0123456789abcdef" for char in expected_final_hash)
    ):
        raise PolymarketAuditError("expected final hash must be lowercase hexadecimal")

    path = Path(database_path)
    if not path.is_file():
        raise PolymarketAuditError("database snapshot does not exist")
    actual_sha256 = _sha256_file(path)
    if actual_sha256 != expected_database_sha256:
        raise PolymarketAuditError("database snapshot SHA-256 does not match the external manifest")

    uri = path.resolve().as_uri() + "?mode=ro"
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        integrity_rows = connection.execute("PRAGMA integrity_check").fetchall()
        integrity_values = [row[0] for row in integrity_rows]
        if integrity_values != ["ok"]:
            raise PolymarketAuditError(
                "SQLite integrity_check failed: " + "; ".join(str(item) for item in integrity_values[:20])
            )
        foreign_key_rows = connection.execute("PRAGMA foreign_key_check").fetchall()
        if foreign_key_rows:
            raise PolymarketAuditError(
                f"SQLite foreign_key_check found {len(foreign_key_rows)} violation(s)"
            )
        columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(ledger_events)")
        }
        if columns != _REQUIRED_COLUMNS:
            raise PolymarketAuditError("ledger_events schema does not match the audited contract")
        trigger_sql = {
            row["name"]: " ".join((row["sql"] or "").casefold().split())
            for row in connection.execute(
                "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name='ledger_events'"
            )
        }
        update_guard = trigger_sql.get("ledger_events_reject_update", "")
        delete_guard = trigger_sql.get("ledger_events_reject_delete", "")
        if (
            "before update on ledger_events" not in update_guard
            or "raise(abort, 'ledger_events is append-only')" not in update_guard
            or "before delete on ledger_events" not in delete_guard
            or "raise(abort, 'ledger_events is append-only')" not in delete_guard
        ):
            raise PolymarketAuditError(
                "append-only ledger update/delete guards are missing or weakened"
            )

        rows = connection.execute(
            "SELECT sequence,event_id,account_id,event_type,occurred_at,payload_json,"
            "previous_hash,event_hash FROM ledger_events ORDER BY sequence"
        ).fetchall()
    except sqlite3.Error as exc:
        raise PolymarketAuditError(f"read-only SQLite audit failed: {exc}") from exc
    finally:
        if "connection" in locals():
            connection.close()

    events: list[LedgerEvent] = []
    previous_hash = _GENESIS
    seen_event_ids: set[str] = set()
    seen_hashes: set[str] = set()
    for expected_sequence, row in enumerate(rows, start=1):
        sequence = row["sequence"]
        if type(sequence) is not int or sequence != expected_sequence:
            raise PolymarketAuditError(
                f"ledger sequence discontinuity: expected {expected_sequence}, found {sequence}"
            )
        text_fields = (
            row["event_id"], row["account_id"], row["event_type"],
            row["occurred_at"], row["previous_hash"], row["event_hash"],
            row["payload_json"],
        )
        if any(type(value) is not str or not value for value in text_fields):
            raise PolymarketAuditError(f"ledger row {sequence} contains an invalid text field")
        if row["event_id"] in seen_event_ids or row["event_hash"] in seen_hashes:
            raise PolymarketAuditError(f"ledger row {sequence} repeats an event identity or digest")
        seen_event_ids.add(row["event_id"])
        seen_hashes.add(row["event_hash"])
        if row["previous_hash"] != previous_hash:
            raise PolymarketAuditError(f"ledger predecessor hash mismatch at sequence {sequence}")
        _aware_timestamp(row["occurred_at"])
        try:
            payload = json.loads(row["payload_json"])
            canonical = _canonical_payload(payload)
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            if isinstance(exc, PolymarketAuditError):
                raise
            raise PolymarketAuditError(f"ledger payload at sequence {sequence} is invalid") from exc
        if canonical != row["payload_json"]:
            raise PolymarketAuditError(f"ledger payload at sequence {sequence} is not canonical")
        calculated_hash = _event_digest(
            sequence, row["event_id"], row["account_id"], row["event_type"],
            row["occurred_at"], canonical, previous_hash,
        )
        if calculated_hash != row["event_hash"]:
            raise PolymarketAuditError(f"ledger event digest mismatch at sequence {sequence}")
        previous_hash = calculated_hash
        events.append(LedgerEvent(
            sequence=sequence,
            event_id=row["event_id"],
            account_id=row["account_id"],
            event_type=row["event_type"],
            occurred_at=row["occurred_at"],
            payload=payload,
            previous_hash=row["previous_hash"],
            event_hash=row["event_hash"],
        ))

    actual_final_sequence = len(events)
    actual_final_hash = previous_hash
    if (
        actual_final_sequence != expected_final_sequence
        or actual_final_hash != expected_final_hash
    ):
        raise PolymarketAuditError(
            "ledger is truncated or differs from the external terminal anchor: "
            f"expected ({expected_final_sequence}, {expected_final_hash}), "
            f"found ({actual_final_sequence}, {actual_final_hash})"
        )

    try:
        projection = PolymarketPaperAccountProjection.from_events(
            account_id,
            account_currency,
            events,
            expected_final_sequence=expected_final_sequence,
            expected_final_hash=expected_final_hash,
        )
    except PolymarketAccountIntegrityError as exc:
        raise PolymarketAuditError(f"independent account projection failed: {exc}") from exc
    if not projection.account_initialized:
        raise PolymarketAuditError("paper account has no initialization event")

    return PolymarketAuditReport(
        account_id=account_id,
        account_currency=account_currency.upper(),
        database_sha256=actual_sha256,
        sqlite_integrity="ok",
        foreign_key_violations=0,
        event_count=len(events),
        final_sequence=actual_final_sequence,
        final_hash=actual_final_hash,
        account_snapshot=projection.snapshot(),
    )
