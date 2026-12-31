from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from paper_factory.ledger import AppendOnlyLedger
from paper_factory.polymarket_audit import (
    PolymarketAuditError,
    audit_polymarket_database,
)
from paper_factory.polymarket_account import PolymarketPaperAccountProjection


ACCOUNT = "forward-paper-test"
CURRENCY = "USD"
GENESIS = "0" * 64


def append_test_account(path: Path):
    ledger = AppendOnlyLedger(path)
    ledger.append(
        event_id="init-1",
        account_id=ACCOUNT,
        event_type="polymarket_paper_account_initialized",
        payload={"initial_capital": "1000", "account_currency": CURRENCY},
        occurred_at=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
    )
    ledger.append(
        event_id="fill-1",
        account_id=ACCOUNT,
        event_type="polymarket_token_fill",
        payload={
            "market_id": "market-1",
            "token_id": "token-yes",
            "outcome": "Yes",
            "side": "buy",
            "quantity": "10",
            "price": "0.40",
            "fee": "0.10",
            "fee_currency": CURRENCY,
        },
        occurred_at=datetime(2026, 12, 31, 12, 1, tzinfo=timezone.utc),
    )
    ledger.append(
        event_id="mark-1",
        account_id=ACCOUNT,
        event_type="polymarket_token_mark",
        payload={
            "market_id": "market-1",
            "token_id": "token-yes",
            "outcome": "Yes",
            "mark_price": "0.45",
            "mark_basis": "best_bid",
        },
        occurred_at=datetime(2026, 12, 31, 12, 2, tzinfo=timezone.utc),
    )
    events = ledger.events()
    projection = PolymarketPaperAccountProjection.from_ledger(
        ACCOUNT, CURRENCY, ledger,
    )
    return events[-1].sequence, events[-1].event_hash, projection.snapshot()


def snapshot_database(source: Path, destination: Path):
    src = sqlite3.connect(source)
    dst = sqlite3.connect(destination)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class PolymarketAuditTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        source = self.root / "writer.sqlite"
        self.snapshot = self.root / "paper-snapshot.sqlite"
        self.sequence, self.final_hash, self.expected_snapshot = append_test_account(source)
        snapshot_database(source, self.snapshot)
        self.database_hash = file_hash(self.snapshot)

    def tearDown(self):
        self.temp.cleanup()

    def audit(self, path=None, **overrides):
        args = {
            "account_id": ACCOUNT,
            "account_currency": CURRENCY,
            "expected_database_sha256": self.database_hash,
            "expected_final_sequence": self.sequence,
            "expected_final_hash": self.final_hash,
            "expected_account_snapshot": self.expected_snapshot,
        }
        args.update(overrides)
        return audit_polymarket_database(path or self.snapshot, **args)

    def test_independently_reconciles_complete_snapshot(self):
        report = self.audit()
        self.assertEqual(report.sqlite_integrity, "ok")
        self.assertEqual(report.foreign_key_violations, 0)
        self.assertEqual(report.event_count, 3)
        self.assertEqual(report.final_sequence, 3)
        self.assertEqual(report.account_snapshot["cash"], "995.90")
        self.assertEqual(report.account_snapshot["market_value"], "4.50")
        self.assertEqual(report.account_snapshot["equity"], "1000.40")
        self.assertEqual(report.account_snapshot["fees"], "0.10")

    def test_rejects_primary_snapshot_mismatch(self):
        changed = dict(self.expected_snapshot)
        changed["cash"] = "999999"
        with self.assertRaisesRegex(PolymarketAuditError, "does not match the primary-run snapshot"):
            self.audit(expected_account_snapshot=changed)

    def test_rejects_database_hash_mismatch(self):
        with self.assertRaisesRegex(PolymarketAuditError, "SHA-256"):
            self.audit(expected_database_sha256="0" * 64)

    def test_rejects_truncated_valid_prefix_against_external_anchor(self):
        source = self.root / "truncated-source.sqlite"
        ledger = AppendOnlyLedger(source)
        ledger.append(
            event_id="init-only",
            account_id=ACCOUNT,
            event_type="polymarket_paper_account_initialized",
            payload={"initial_capital": "1000", "account_currency": CURRENCY},
            occurred_at=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
        )
        truncated = self.root / "truncated.sqlite"
        snapshot_database(source, truncated)
        with self.assertRaisesRegex(PolymarketAuditError, "truncated or differs"):
            self.audit(
                truncated,
                expected_database_sha256=file_hash(truncated),
            )

    def test_rejects_missing_append_only_guard(self):
        path = self.root / "unguarded.sqlite"
        snapshot_database(self.snapshot, path)
        connection = sqlite3.connect(path)
        try:
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.commit()
        finally:
            connection.close()
        with self.assertRaisesRegex(PolymarketAuditError, "guards are missing"):
            self.audit(path, expected_database_sha256=file_hash(path))

    def test_rejects_tampered_payload_even_when_manifest_hash_is_updated(self):
        path = self.root / "tampered.sqlite"
        snapshot_database(self.snapshot, path)
        connection = sqlite3.connect(path)
        try:
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute(
                "UPDATE ledger_events SET payload_json = ? WHERE sequence = 2",
                ('{"fee":"0.10","fee_currency":"USD","market_id":"market-1",'
                 '"outcome":"Yes","price":"0.41","quantity":"10","side":"buy",'
                 '"token_id":"token-yes"}',),
            )
            connection.execute(
                "CREATE TRIGGER ledger_events_reject_update "
                "BEFORE UPDATE ON ledger_events BEGIN "
                "SELECT RAISE(ABORT, 'ledger_events is append-only'); END"
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaisesRegex(PolymarketAuditError, "digest mismatch"):
            self.audit(path, expected_database_sha256=file_hash(path))

    def test_rejects_noop_trigger_with_expected_name(self):
        path = self.root / "weakened-guard.sqlite"
        snapshot_database(self.snapshot, path)
        connection = sqlite3.connect(path)
        try:
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute(
                "CREATE TRIGGER ledger_events_reject_update "
                "BEFORE UPDATE ON ledger_events BEGIN SELECT 1; END"
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaisesRegex(PolymarketAuditError, "missing or weakened"):
            self.audit(path, expected_database_sha256=file_hash(path))

    def test_audit_does_not_mutate_snapshot(self):
        before = file_hash(self.snapshot)
        self.audit()
        self.assertEqual(file_hash(self.snapshot), before)

    def test_rejects_uninitialized_account(self):
        path = self.root / "empty-ledger.sqlite"
        ledger = AppendOnlyLedger(path)
        events = ledger.events()
        self.assertEqual(events, [])
        empty_snapshot = self.root / "empty-snapshot.sqlite"
        snapshot_database(path, empty_snapshot)
        with self.assertRaisesRegex(PolymarketAuditError, "no initialization event"):
            self.audit(
                empty_snapshot,
                expected_database_sha256=file_hash(empty_snapshot),
                expected_final_sequence=0,
                expected_final_hash=GENESIS,
                expected_account_snapshot={},
            )


if __name__ == "__main__":
    unittest.main()
