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

from .decimal_safety import financial_precision
from .ledger import LedgerEvent

_GENESIS = "0" * 64
# Keep the independent auditor's accepted decimal envelope aligned with the
# production paper-account projection; replay arithmetic uses the same bounded
# local precision but remains an independently implemented calculation.
_MAX_DECIMAL_TEXT_LENGTH = 128
_MAX_DECIMAL_EXPONENT = 1000
_REQUIRED_COLUMNS = {
    "sequence", "event_id", "account_id", "event_type", "occurred_at",
    "payload_json", "previous_hash", "event_hash",
}
_REQUIRED_TRIGGER_SQL = {
    "ledger_events_reject_update": (
        "create trigger ledger_events_reject_update before update on ledger_events "
        "begin select raise(abort, 'ledger_events is append-only'); end"
    ),
    "ledger_events_reject_delete": (
        "create trigger ledger_events_reject_delete before delete on ledger_events "
        "begin select raise(abort, 'ledger_events is append-only'); end"
    ),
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


def _audit_text(payload: dict[str, Any], key: str) -> str:
    value = payload.get(key)
    if type(value) is not str or not value.strip():
        raise PolymarketAuditError(f"{key} must be a non-empty built-in string")
    return value.strip()


def _audit_decimal(payload: dict[str, Any], key: str) -> Decimal:
    value = payload.get(key)
    if type(value) is not str:
        raise PolymarketAuditError(f"{key} must be an exact decimal string")
    if len(value) > _MAX_DECIMAL_TEXT_LENGTH:
        raise PolymarketAuditError(
            f"{key} exceeds the supported decimal representation length"
        )
    try:
        result = Decimal(value)
    except Exception as exc:
        raise PolymarketAuditError(f"{key} is not a valid decimal") from exc
    if not result.is_finite():
        raise PolymarketAuditError(f"{key} must be finite")
    exponent = result.as_tuple().exponent
    if (
        type(exponent) is not int
        or abs(exponent) > _MAX_DECIMAL_EXPONENT
        or (
            not result.is_zero()
            and abs(result.adjusted()) > _MAX_DECIMAL_EXPONENT
        )
    ):
        raise PolymarketAuditError(
            f"{key} is outside the supported decimal exponent range"
        )
    return result


@financial_precision
def _independent_account_snapshot(
    account_id: str,
    account_currency: str,
    events: list[LedgerEvent],
) -> dict[str, Any]:
    """Second, audit-only account replay; deliberately does not call production projection."""
    zero = Decimal("0")
    one = Decimal("1")
    currency = account_currency.upper()
    initialized = False
    initial_capital = zero
    cash = zero
    positions: dict[str, dict[str, Any]] = {}
    token_identity: dict[str, tuple[str, str]] = {}
    outcome_token: dict[tuple[str, str], str] = {}
    resolved: set[str] = set()
    market_resolution_ids: dict[str, str] = {}
    market_winning_tokens: dict[str, str] = {}
    processed = 0

    def check_identity(market_id: str, token_id: str, outcome: str) -> None:
        identity = (market_id, outcome)
        previous = token_identity.get(token_id)
        if previous is not None and previous != identity:
            raise PolymarketAuditError("token identifier was reused for a different market/outcome")
        previous_token = outcome_token.get(identity)
        if previous_token is not None and previous_token != token_id:
            raise PolymarketAuditError("market/outcome mapping changed token identifier")

    def record_identity(market_id: str, token_id: str, outcome: str) -> None:
        token_identity[token_id] = (market_id, outcome)
        outcome_token[(market_id, outcome)] = token_id

    for event in events:
        # Resolution evidence belongs to the market globally. Inspect every
        # account's settlement before the account-specific financial replay.
        if event.event_type == "polymarket_token_settlement":
            global_payload = event.payload
            if type(global_payload) is not dict:
                raise PolymarketAuditError("ledger settlement payload must be an object")
            global_market_id = _audit_text(global_payload, "market_id")
            global_token_id = _audit_text(global_payload, "token_id")
            _audit_text(global_payload, "outcome")
            global_resolution_id = _audit_text(global_payload, "resolution_id")
            global_payout = _audit_decimal(global_payload, "payout_per_token")
            if global_payout not in {zero, one}:
                raise PolymarketAuditError("resolved outcome-token payout must be zero or one")
            prior_resolution_id = market_resolution_ids.get(global_market_id)
            if prior_resolution_id is not None and prior_resolution_id != global_resolution_id:
                raise PolymarketAuditError("market settlement resolution_id changed")
            prior_winner = market_winning_tokens.get(global_market_id)
            if global_payout == one and prior_winner is not None and prior_winner != global_token_id:
                raise PolymarketAuditError("market has multiple winning outcome tokens")
            market_resolution_ids.setdefault(global_market_id, global_resolution_id)
            if global_payout == one:
                market_winning_tokens.setdefault(global_market_id, global_token_id)

        if event.account_id != account_id:
            continue
        payload = event.payload
        if type(payload) is not dict:
            raise PolymarketAuditError("account event payload must be an object")

        if event.event_type == "polymarket_paper_account_initialized":
            if initialized or cash != zero or positions:
                raise PolymarketAuditError("account initialization is duplicated or not first")
            supplied_currency = _audit_text(payload, "account_currency").upper()
            if supplied_currency != currency:
                raise PolymarketAuditError("account initialization currency mismatch")
            capital = _audit_decimal(payload, "initial_capital")
            if capital <= zero:
                raise PolymarketAuditError("initial capital must be positive")
            initial_capital = capital
            cash = capital
            initialized = True

        elif event.event_type == "polymarket_token_fill":
            if not initialized:
                raise PolymarketAuditError("account fill precedes initialization")
            market_id = _audit_text(payload, "market_id")
            token_id = _audit_text(payload, "token_id")
            outcome = _audit_text(payload, "outcome")
            side = _audit_text(payload, "side").lower()
            if side not in {"buy", "sell"}:
                raise PolymarketAuditError("fill side must be buy or sell")
            quantity = _audit_decimal(payload, "quantity")
            price = _audit_decimal(payload, "price")
            fee = _audit_decimal(payload, "fee")
            fee_currency = _audit_text(payload, "fee_currency").upper()
            if quantity <= zero or fee < zero or not zero <= price <= one:
                raise PolymarketAuditError("fill quantity, price or fee is outside valid bounds")
            if fee_currency != currency:
                raise PolymarketAuditError("fill fee currency does not match account currency")
            check_identity(market_id, token_id, outcome)
            if token_id in resolved:
                raise PolymarketAuditError("cannot trade an outcome token after settlement")
            position = positions.get(token_id)
            if position is not None and (
                position["market_id"] != market_id or position["outcome"] != outcome
            ):
                raise PolymarketAuditError("fill identity conflicts with existing position")
            if position is None:
                position = {
                    "market_id": market_id, "outcome": outcome, "quantity": zero,
                    "average_entry_price": zero, "mark_price": None, "mark_basis": None,
                    "realized_pnl": zero, "fees": zero, "settled_quantity": zero,
                    "settlement_payout": None, "resolution_id": None,
                }
                positions[token_id] = position

            if side == "buy":
                debit = quantity * price + fee
                if cash < debit:
                    raise PolymarketAuditError("buy fill exceeds available paper cash")
                old_quantity = position["quantity"]
                new_quantity = old_quantity + quantity
                old_cost = old_quantity * position["average_entry_price"]
                position["average_entry_price"] = (old_cost + quantity * price) / new_quantity
                position["quantity"] = new_quantity
                cash -= debit
            else:
                if position["quantity"] < quantity:
                    raise PolymarketAuditError("sell fill exceeds long outcome-token inventory")
                proceeds = quantity * price - fee
                if cash + proceeds < zero:
                    raise PolymarketAuditError("sell fee would make paper cash negative")
                position["realized_pnl"] += quantity * (
                    price - position["average_entry_price"]
                )
                position["quantity"] -= quantity
                cash += proceeds
                if position["quantity"] == zero:
                    position["average_entry_price"] = zero
            position["fees"] += fee
            position["mark_price"] = None
            position["mark_basis"] = None
            record_identity(market_id, token_id, outcome)

        elif event.event_type == "polymarket_token_mark":
            if not initialized:
                raise PolymarketAuditError("account mark precedes initialization")
            market_id = _audit_text(payload, "market_id")
            token_id = _audit_text(payload, "token_id")
            outcome = _audit_text(payload, "outcome")
            mark = _audit_decimal(payload, "mark_price")
            basis = _audit_text(payload, "mark_basis").lower()
            if not zero <= mark <= one or basis not in {"best_bid", "midpoint", "last_trade"}:
                raise PolymarketAuditError("mark price or mark basis is invalid")
            check_identity(market_id, token_id, outcome)
            position = positions.get(token_id)
            if position is None or position["quantity"] <= zero or token_id in resolved:
                raise PolymarketAuditError("mark references no open, unsettled inventory")
            position["mark_price"] = mark
            position["mark_basis"] = basis
            record_identity(market_id, token_id, outcome)

        elif event.event_type == "polymarket_token_settlement":
            if not initialized:
                raise PolymarketAuditError("account settlement precedes initialization")
            market_id = _audit_text(payload, "market_id")
            token_id = _audit_text(payload, "token_id")
            outcome = _audit_text(payload, "outcome")
            resolution_id = _audit_text(payload, "resolution_id")
            payout = _audit_decimal(payload, "payout_per_token")
            if payout not in {zero, one}:
                raise PolymarketAuditError("resolved outcome-token payout must be zero or one")
            check_identity(market_id, token_id, outcome)
            prior_resolution_id = market_resolution_ids.get(market_id)
            if prior_resolution_id is not None and prior_resolution_id != resolution_id:
                raise PolymarketAuditError("market settlement resolution_id changed")
            prior_winner = market_winning_tokens.get(market_id)
            if payout == one and prior_winner is not None and prior_winner != token_id:
                raise PolymarketAuditError("market has multiple winning outcome tokens")
            position = positions.get(token_id)
            if position is None or position["quantity"] <= zero or token_id in resolved:
                raise PolymarketAuditError("settlement references no open, unsettled inventory")
            quantity = position["quantity"]
            cash += quantity * payout
            position["realized_pnl"] += quantity * (
                payout - position["average_entry_price"]
            )
            position["settled_quantity"] += quantity
            position["settlement_payout"] = payout
            position["resolution_id"] = resolution_id
            position["quantity"] = zero
            position["average_entry_price"] = zero
            position["mark_price"] = None
            position["mark_basis"] = None
            resolved.add(token_id)
            record_identity(market_id, token_id, outcome)
            market_resolution_ids.setdefault(market_id, resolution_id)
            if payout == one:
                market_winning_tokens.setdefault(market_id, token_id)
        else:
            raise PolymarketAuditError(
                f"unsupported account event type: {event.event_type}"
            )
        processed += 1

    if not initialized:
        raise PolymarketAuditError("paper account has no initialization event")

    unmarked = sorted(
        token_id for token_id, position in positions.items()
        if position["quantity"] > zero and position["mark_price"] is None
    )
    marks_complete = not unmarked
    market_value = (
        sum(
            (position["quantity"] * position["mark_price"]
             for position in positions.values() if position["quantity"] > zero),
            zero,
        ) if marks_complete else None
    )
    unrealized = (
        sum(
            (position["quantity"] * (
                position["mark_price"] - position["average_entry_price"]
            ) for position in positions.values() if position["quantity"] > zero),
            zero,
        ) if marks_complete else None
    )
    realized = sum((p["realized_pnl"] for p in positions.values()), zero)
    fees = sum((p["fees"] for p in positions.values()), zero)
    equity = cash + market_value if marks_complete else None

    rendered_positions = {}
    for token_id, position in sorted(positions.items()):
        quantity = position["quantity"]
        mark = position["mark_price"]
        avg = position["average_entry_price"]
        rendered_positions[token_id] = {
            "market_id": position["market_id"],
            "outcome": position["outcome"],
            "quantity": str(quantity),
            "average_entry_price": str(avg),
            "cost_basis": str(quantity * avg),
            "mark_price": None if mark is None else str(mark),
            "mark_basis": position["mark_basis"],
            "market_value": str(quantity * mark) if mark is not None else None,
            "unrealized_pnl": str(quantity * (mark - avg)) if mark is not None else None,
            "realized_pnl": str(position["realized_pnl"]),
            "fees": str(position["fees"]),
            "settled_quantity": str(position["settled_quantity"]),
            "settlement_payout": (
                None if position["settlement_payout"] is None
                else str(position["settlement_payout"])
            ),
            "resolution_id": position["resolution_id"],
        }

    return {
        "account_id": account_id,
        "account_currency": currency,
        "account_initialized": True,
        "initial_capital": str(initial_capital),
        "cash": str(cash),
        "realized_pnl": str(realized),
        "unrealized_pnl": None if unrealized is None else str(unrealized),
        "fees": str(fees),
        "market_value": None if market_value is None else str(market_value),
        "equity": None if equity is None else str(equity),
        "net_pnl": None if equity is None else str(equity - initial_capital),
        "mark_coverage_complete": marks_complete,
        "unmarked_tokens": unmarked,
        "processed_events": processed,
        "positions": rendered_positions,
    }


def _canonical_snapshot(value: Any) -> str:
    def validate(item: Any, path: str) -> None:
        kind = type(item)
        if kind is float or kind is Decimal:
            raise PolymarketAuditError(f"{path} contains a non-canonical numeric value")
        if kind is dict:
            for key, child in dict.items(item):
                if type(key) is not str:
                    raise PolymarketAuditError(f"{path} contains a non-string key")
                validate(child, f"{path}.{key}")
        elif kind is list:
            for index, child in enumerate(item):
                validate(child, f"{path}[{index}]")
        elif kind not in (str, int, bool, type(None)):
            raise PolymarketAuditError(f"{path} contains an unsupported value")
    if type(value) is not dict:
        raise PolymarketAuditError("expected account snapshot must be an object")
    validate(value, "account_snapshot")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def audit_polymarket_database(
    database_path: str | Path,
    *,
    account_id: str,
    account_currency: str,
    expected_database_sha256: str,
    expected_final_sequence: int,
    expected_final_hash: str,
    expected_account_snapshot: dict[str, Any],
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
    sidecars = (Path(str(path) + "-wal"), Path(str(path) + "-shm"))
    if any(item.exists() for item in sidecars):
        raise PolymarketAuditError(
            "database must be a standalone snapshot without WAL/SHM sidecars"
        )

    uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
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
        if any(
            trigger_sql.get(name) != expected_sql
            for name, expected_sql in _REQUIRED_TRIGGER_SQL.items()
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

    independent_snapshot = _independent_account_snapshot(
        account_id, account_currency, events,
    )
    if _canonical_snapshot(independent_snapshot) != _canonical_snapshot(
        expected_account_snapshot
    ):
        raise PolymarketAuditError(
            "independently reconstructed account does not match the primary-run snapshot"
        )

    # Re-hash after the read-only audit to detect a concurrent snapshot mutation
    # between the initial digest check and the final database read.
    if _sha256_file(path) != actual_sha256 or any(item.exists() for item in sidecars):
        raise PolymarketAuditError("database snapshot changed during independent reconciliation")

    return PolymarketAuditReport(
        account_id=account_id,
        account_currency=account_currency.upper(),
        database_sha256=actual_sha256,
        sqlite_integrity="ok",
        foreign_key_violations=0,
        event_count=len(events),
        final_sequence=actual_final_sequence,
        final_hash=actual_final_hash,
        account_snapshot=independent_snapshot,
    )
