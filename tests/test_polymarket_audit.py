from __future__ import annotations

import hashlib
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from decimal import Decimal, Inexact, ROUND_UP, localcontext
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

    def test_independent_audit_rejects_cross_account_market_settlement_conflicts(self):
        scenarios = (
            ("multiple-winners", ("resolution-1", "1", "resolution-1", "1"),
             "multiple winning outcome tokens"),
            ("different-resolution-ids", ("resolution-a", "0", "resolution-b", "1"),
             "resolution_id changed"),
        )
        for suffix, settlements, expected_error in scenarios:
            with self.subTest(scenario=suffix):
                source = self.root / f"cross-account-{suffix}-writer.sqlite"
                snapshot = self.root / f"cross-account-{suffix}-snapshot.sqlite"
                ledger = AppendOnlyLedger(source)
                base = datetime(2026, 12, 31, 14, 0, tzinfo=timezone.utc)

                def append(event_id, account_id, event_type, payload, minute):
                    ledger.append(
                        event_id=event_id, account_id=account_id, event_type=event_type,
                        payload=payload, occurred_at=base.replace(minute=minute),
                    )

                append("a-init", ACCOUNT, "polymarket_paper_account_initialized", {
                    "initial_capital": "1000", "account_currency": CURRENCY,
                }, 0)
                append("b-init", "paper-other", "polymarket_paper_account_initialized", {
                    "initial_capital": "1000", "account_currency": CURRENCY,
                }, 1)
                for account_id, token_id, outcome, minute in (
                    (ACCOUNT, "token-yes", "Yes", 2),
                    ("paper-other", "token-no", "No", 3),
                ):
                    append(f"buy-{token_id}", account_id, "polymarket_token_fill", {
                        "market_id": "market-cross", "token_id": token_id,
                        "outcome": outcome, "side": "buy", "quantity": "1",
                        "price": "0.40", "fee": "0", "fee_currency": CURRENCY,
                    }, minute)
                append("settle-yes", ACCOUNT, "polymarket_token_settlement", {
                    "market_id": "market-cross", "token_id": "token-yes",
                    "outcome": "Yes", "resolution_id": settlements[0],
                    "payout_per_token": settlements[1],
                }, 4)
                append("settle-no", "paper-other", "polymarket_token_settlement", {
                    "market_id": "market-cross", "token_id": "token-no",
                    "outcome": "No", "resolution_id": settlements[2],
                    "payout_per_token": settlements[3],
                }, 5)
                events = ledger.events()
                snapshot_database(source, snapshot)
                with self.assertRaisesRegex(PolymarketAuditError, expected_error):
                    self.audit(
                        path=snapshot,
                        expected_database_sha256=file_hash(snapshot),
                        expected_final_sequence=events[-1].sequence,
                        expected_final_hash=events[-1].event_hash,
                    )

    def test_independent_replay_preserves_sub_ulp_cash_debits(self):
        source = self.root / "tiny-writer.sqlite"
        snapshot = self.root / "tiny-snapshot.sqlite"
        ledger = AppendOnlyLedger(source)
        ledger.append(
            event_id="tiny-init", account_id=ACCOUNT,
            event_type="polymarket_paper_account_initialized",
            payload={"initial_capital": "1000", "account_currency": CURRENCY},
            occurred_at=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
        )
        ledger.append(
            event_id="tiny-fill", account_id=ACCOUNT,
            event_type="polymarket_token_fill",
            payload={
                "market_id": "market-1", "token_id": "token-tiny",
                "outcome": "Yes", "side": "buy", "quantity": "1e-1000",
                "price": "0.5", "fee": "0", "fee_currency": CURRENCY,
            },
            occurred_at=datetime(2026, 12, 31, 12, 1, tzinfo=timezone.utc),
        )
        ledger.append(
            event_id="tiny-mark", account_id=ACCOUNT,
            event_type="polymarket_token_mark",
            payload={
                "market_id": "market-1", "token_id": "token-tiny",
                "outcome": "Yes", "mark_price": "0.5", "mark_basis": "best_bid",
            },
            occurred_at=datetime(2026, 12, 31, 12, 2, tzinfo=timezone.utc),
        )
        events = ledger.events()
        projection = PolymarketPaperAccountProjection.from_ledger(
            ACCOUNT, CURRENCY, ledger,
        )
        expected_snapshot = projection.snapshot()
        snapshot_database(source, snapshot)
        digest = file_hash(snapshot)

        with localcontext() as ambient:
            ambient.prec = 9
            ambient.rounding = ROUND_UP
            ambient.Emin = -99
            ambient.Emax = 99
            ambient.traps[Inexact] = True
            report = audit_polymarket_database(
                snapshot,
                account_id=ACCOUNT,
                account_currency=CURRENCY,
                expected_database_sha256=digest,
                expected_final_sequence=events[-1].sequence,
                expected_final_hash=events[-1].event_hash,
                expected_account_snapshot=expected_snapshot,
            )
            self.assertEqual(ambient.prec, 9)
            self.assertEqual(ambient.rounding, ROUND_UP)
            self.assertEqual((ambient.Emin, ambient.Emax), (-99, 99))
            self.assertTrue(ambient.traps[Inexact])

        self.assertEqual(report.account_snapshot, expected_snapshot)
        self.assertNotEqual(report.account_snapshot["cash"], "1000")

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

    def test_rejects_conditionally_disabled_update_guard(self):
        path = self.root / "conditional-update-guard.sqlite"
        snapshot_database(self.snapshot, path)
        connection = sqlite3.connect(path)
        try:
            connection.execute("DROP TRIGGER ledger_events_reject_update")
            connection.execute(
                "CREATE TRIGGER ledger_events_reject_update "
                "BEFORE UPDATE ON ledger_events WHEN 0 BEGIN "
                "SELECT RAISE(ABORT, 'ledger_events is append-only'); END"
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaisesRegex(PolymarketAuditError, "missing or weakened"):
            self.audit(path, expected_database_sha256=file_hash(path))

    def test_rejects_conditionally_disabled_delete_guard(self):
        path = self.root / "conditional-delete-guard.sqlite"
        snapshot_database(self.snapshot, path)
        connection = sqlite3.connect(path)
        try:
            connection.execute("DROP TRIGGER ledger_events_reject_delete")
            connection.execute(
                "CREATE TRIGGER ledger_events_reject_delete "
                "BEFORE DELETE ON ledger_events WHEN 0 BEGIN "
                "SELECT RAISE(ABORT, 'ledger_events is append-only'); END"
            )
            connection.commit()
        finally:
            connection.close()
        with self.assertRaisesRegex(PolymarketAuditError, "missing or weakened"):
            self.audit(path, expected_database_sha256=file_hash(path))

    def test_rejects_wal_or_shm_sidecars(self):
        sidecar = Path(str(self.snapshot) + "-wal")
        sidecar.write_bytes(b"")
        with self.assertRaisesRegex(PolymarketAuditError, "without WAL/SHM sidecars"):
            self.audit()

    def test_independent_replay_matches_sell_and_resolution_settlement(self):
        source = self.root / "settlement-writer.sqlite"
        ledger = AppendOnlyLedger(source)
        base = datetime(2026, 12, 31, 13, 0, tzinfo=timezone.utc)

        def append(event_id, event_type, payload, minute):
            ledger.append(
                event_id=event_id, account_id=ACCOUNT, event_type=event_type,
                payload=payload, occurred_at=base.replace(minute=minute),
            )

        append("settle-init", "polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": CURRENCY,
        }, 0)
        append("settle-buy", "polymarket_token_fill", {
            "market_id": "market-2", "token_id": "token-no", "outcome": "No",
            "side": "buy", "quantity": "10", "price": "0.40",
            "fee": "0.10", "fee_currency": CURRENCY,
        }, 1)
        append("settle-sell", "polymarket_token_fill", {
            "market_id": "market-2", "token_id": "token-no", "outcome": "No",
            "side": "sell", "quantity": "2", "price": "0.50",
            "fee": "0.02", "fee_currency": CURRENCY,
        }, 2)
        append("settle-resolve", "polymarket_token_settlement", {
            "market_id": "market-2", "token_id": "token-no", "outcome": "No",
            "resolution_id": "resolution-2", "payout_per_token": "1",
        }, 3)

        events = ledger.events()
        primary = PolymarketPaperAccountProjection.from_ledger(
            ACCOUNT, CURRENCY, ledger,
        )
        snapshot = self.root / "settlement-snapshot.sqlite"
        snapshot_database(source, snapshot)
        report = audit_polymarket_database(
            snapshot,
            account_id=ACCOUNT,
            account_currency=CURRENCY,
            expected_database_sha256=file_hash(snapshot),
            expected_final_sequence=events[-1].sequence,
            expected_final_hash=events[-1].event_hash,
            expected_account_snapshot=primary.snapshot(),
        )
        position = report.account_snapshot["positions"]["token-no"]
        self.assertEqual(report.account_snapshot["cash"], "1004.88")
        self.assertEqual(report.account_snapshot["realized_pnl"], "5.00")
        self.assertEqual(report.account_snapshot["net_pnl"], "4.88")
        self.assertEqual(position["settled_quantity"], "8")
        self.assertEqual(position["settlement_payout"], "1")
        self.assertEqual(position["resolution_id"], "resolution-2")

    def test_independent_audit_rejects_conflicting_market_settlements(self):
        scenarios = (
            (
                "multiple-winners",
                ("resolution-1", "1", "resolution-1", "1"),
                "multiple winning outcome tokens",
            ),
            (
                "different-resolution-ids",
                ("resolution-1", "0", "resolution-2", "1"),
                "resolution_id changed",
            ),
        )
        for suffix, settlements, expected_error in scenarios:
            with self.subTest(scenario=suffix):
                source = self.root / f"{suffix}-writer.sqlite"
                ledger = AppendOnlyLedger(source)
                base = datetime(2026, 12, 31, 14, 0, tzinfo=timezone.utc)

                def append(event_id, event_type, payload, minute):
                    ledger.append(
                        event_id=event_id, account_id=ACCOUNT, event_type=event_type,
                        payload=payload, occurred_at=base.replace(minute=minute),
                    )

                append("init", "polymarket_paper_account_initialized", {
                    "initial_capital": "1000", "account_currency": CURRENCY,
                }, 0)
                for token_id, outcome, minute in (
                    ("token-yes", "Yes", 1), ("token-no", "No", 2),
                ):
                    append(f"buy-{token_id}", "polymarket_token_fill", {
                        "market_id": "market-3", "token_id": token_id,
                        "outcome": outcome, "side": "buy", "quantity": "1",
                        "price": "0.40", "fee": "0", "fee_currency": CURRENCY,
                    }, minute)
                append("settle-yes", "polymarket_token_settlement", {
                    "market_id": "market-3", "token_id": "token-yes",
                    "outcome": "Yes", "resolution_id": settlements[0],
                    "payout_per_token": settlements[1],
                }, 3)
                append("settle-no", "polymarket_token_settlement", {
                    "market_id": "market-3", "token_id": "token-no",
                    "outcome": "No", "resolution_id": settlements[2],
                    "payout_per_token": settlements[3],
                }, 4)
                events = ledger.events()
                snapshot = self.root / f"{suffix}-snapshot.sqlite"
                snapshot_database(source, snapshot)
                with self.assertRaisesRegex(PolymarketAuditError, expected_error):
                    audit_polymarket_database(
                        snapshot,
                        account_id=ACCOUNT,
                        account_currency=CURRENCY,
                        expected_database_sha256=file_hash(snapshot),
                        expected_final_sequence=events[-1].sequence,
                        expected_final_hash=events[-1].event_hash,
                        expected_account_snapshot={},
                    )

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


    def test_audit_rejects_unbounded_decimal_inputs_before_arithmetic(self):
        invalid_quantities = (
            "1e999999999",
            "1e-999999999",
            "0e999999999",
            "1" * 129,
        )
        for index, quantity in enumerate(invalid_quantities):
            with self.subTest(quantity=quantity[:32]):
                source = self.root / f"unbounded-{index}-writer.sqlite"
                ledger = AppendOnlyLedger(source)
                ledger.append(
                    event_id="init",
                    account_id=ACCOUNT,
                    event_type="polymarket_paper_account_initialized",
                    payload={
                        "initial_capital": "1000",
                        "account_currency": CURRENCY,
                    },
                )
                ledger.append(
                    event_id="fill",
                    account_id=ACCOUNT,
                    event_type="polymarket_token_fill",
                    payload={
                        "market_id": "market-unbounded",
                        "token_id": "token-unbounded",
                        "outcome": "Yes",
                        "side": "buy",
                        "quantity": quantity,
                        "price": "0.5",
                        "fee": "0",
                        "fee_currency": CURRENCY,
                    },
                )
                events = ledger.events()
                snapshot = self.root / f"unbounded-{index}-snapshot.sqlite"
                snapshot_database(source, snapshot)
                with self.assertRaisesRegex(
                    PolymarketAuditError, "supported decimal"
                ):
                    audit_polymarket_database(
                        snapshot,
                        account_id=ACCOUNT,
                        account_currency=CURRENCY,
                        expected_database_sha256=file_hash(snapshot),
                        expected_final_sequence=events[-1].sequence,
                        expected_final_hash=events[-1].event_hash,
                        expected_account_snapshot={},
                    )



    def test_independent_replay_preserves_full_exponent_span_tiny_debit(self):
        from fractions import Fraction

        source = self.root / "full-span-writer.sqlite"
        snapshot = self.root / "full-span-snapshot.sqlite"
        ledger = AppendOnlyLedger(source)
        ledger.append(
            event_id="full-span-init", account_id=ACCOUNT,
            event_type="polymarket_paper_account_initialized",
            payload={"initial_capital": "1e1000", "account_currency": CURRENCY},
            occurred_at=datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc),
        )
        ledger.append(
            event_id="full-span-fill", account_id=ACCOUNT,
            event_type="polymarket_token_fill",
            payload={
                "market_id": "market-full-span", "token_id": "token-full-span",
                "outcome": "Yes", "side": "buy", "quantity": "1e-1000",
                "price": "1e-1000", "fee": "0", "fee_currency": CURRENCY,
            },
            occurred_at=datetime(2026, 12, 31, 12, 1, tzinfo=timezone.utc),
        )
        ledger.append(
            event_id="full-span-mark", account_id=ACCOUNT,
            event_type="polymarket_token_mark",
            payload={
                "market_id": "market-full-span", "token_id": "token-full-span",
                "outcome": "Yes", "mark_price": "1e-1000", "mark_basis": "best_bid",
            },
            occurred_at=datetime(2026, 12, 31, 12, 2, tzinfo=timezone.utc),
        )
        events = ledger.events()
        expected = PolymarketPaperAccountProjection.from_ledger(
            ACCOUNT, CURRENCY, ledger,
        ).snapshot()
        snapshot_database(source, snapshot)

        with localcontext() as ambient:
            ambient.prec = 9
            ambient.rounding = ROUND_UP
            ambient.Emin = -99
            ambient.Emax = 99
            ambient.traps[Inexact] = True
            report = audit_polymarket_database(
                snapshot,
                account_id=ACCOUNT,
                account_currency=CURRENCY,
                expected_database_sha256=file_hash(snapshot),
                expected_final_sequence=events[-1].sequence,
                expected_final_hash=events[-1].event_hash,
                expected_account_snapshot=expected,
            )
            self.assertEqual(ambient.prec, 9)
            self.assertEqual(ambient.rounding, ROUND_UP)
            self.assertEqual((ambient.Emin, ambient.Emax), (-99, 99))
            self.assertTrue(ambient.traps[Inexact])

        cash = Decimal(report.account_snapshot["cash"])
        self.assertNotEqual(cash, Decimal("1e1000"))
        self.assertEqual(
            Fraction(Decimal("1e1000")) - Fraction(cash),
            Fraction(Decimal("1e-2000")),
        )
        self.assertEqual(
            Decimal(report.account_snapshot["positions"]["token-full-span"]["cost_basis"]),
            Decimal("1e-2000"),
        )

if __name__ == "__main__":
    unittest.main()
