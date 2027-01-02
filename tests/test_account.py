import tempfile
import unittest
import inspect
import sys
from unittest import mock
from decimal import Decimal, localcontext
from pathlib import Path

from paper_factory.account import AccountIntegrityError, PaperAccountProjection
from paper_factory.ledger import AppendOnlyLedger, LedgerEvent


class PaperAccountProjectionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.ledger = AppendOnlyLedger(Path(self.temp_dir.name) / "account.sqlite3")
        self.counter = 0

    def tearDown(self):
        self.temp_dir.cleanup()

    def add(self, event_type, payload):
        self.counter += 1
        return self.ledger.append(
            event_id=f"event-{self.counter}",
            account_id="paper-1",
            event_type=event_type,
            payload=payload,
        )

    def projection(self):
        self.assertTrue(self.ledger.verify_integrity())
        return PaperAccountProjection.from_ledger("paper-1", "USDT", self.ledger)

    def test_from_ledger_rejects_untrusted_ledger_substitutes(self):
        class UntrustedLedger:
            def verified_event_stream(self, account_id):
                raise AssertionError("untrusted stream must never be opened")

        with self.assertRaisesRegex(
            AccountIntegrityError, "exact AppendOnlyLedger"
        ):
            PaperAccountProjection.from_ledger(
                "paper-1", "USDT", UntrustedLedger()
            )

    def test_from_ledger_subclass_cannot_override_authenticated_stream(self):
        with self.assertRaisesRegex(TypeError, "does not support subclassing"):
            class HostileLedger(AppendOnlyLedger):
                def __init__(self, database_path):
                    pass

                def verified_event_stream(self, account_id=None):
                    raise AssertionError("subclass verification override must never run")

        self.assertTrue(self.ledger.verify_integrity())
        projection = PaperAccountProjection.from_ledger(
            "paper-1", "USDT", self.ledger
        )
        self.assertEqual(projection.account_id, "paper-1")

    def test_ledger_instance_cannot_shadow_authenticated_stream_or_connection(self):
        for method_name in ("verified_event_stream", "_connect"):
            with self.subTest(method=method_name):
                with self.assertRaises(AttributeError):
                    setattr(self.ledger, method_name, lambda *args, **kwargs: None)

        self.add(
            "paper_account_initialized",
            {"initial_capital": "1000", "account_currency": "USDT"},
        )
        self.assertTrue(self.projection().account_initialized)

    def test_account_replay_and_snapshot_ignore_ambient_decimal_context(self):
        self.add("paper_account_initialized", {"initial_capital": "1000", "account_currency": "USDT"})
        self.add("paper_fill", {
            "instrument": "X", "side": "buy", "quantity": "2", "price": "100",
            "fee": "0.1", "multiplier": "1", "quote_currency": "USDT",
        })
        self.add("paper_fill", {
            "instrument": "X", "side": "buy", "quantity": "1", "price": "101",
            "fee": "0.2", "multiplier": "1", "quote_currency": "USDT",
        })
        self.add("paper_fill", {
            "instrument": "X", "side": "sell", "quantity": "1", "price": "102",
            "fee": "0.3", "multiplier": "1", "quote_currency": "USDT",
        })
        self.add("mark_price", {
            "instrument": "X", "price": "104", "multiplier": "1", "quote_currency": "USDT",
        })

        with localcontext() as context:
            context.prec = 2
            low_precision_snapshot = self.projection().snapshot()
            self.assertEqual(context.prec, 2, "account arithmetic must restore caller context")
        with localcontext() as context:
            context.prec = 50
            normal_precision_snapshot = self.projection().snapshot()
            self.assertEqual(context.prec, 50, "account arithmetic must restore caller context")

        self.assertEqual(low_precision_snapshot, normal_precision_snapshot)
        self.assertGreater(
            Decimal(low_precision_snapshot["positions"]["X"]["average_entry_price"]),
            Decimal("100.3"),
        )

    def test_account_rejects_decimals_outside_shared_resource_bounds(self):
        cases = (
            ("initial_capital", "paper_account_initialized", {"initial_capital": "1e1001", "account_currency": "USDT"}, False),
            ("amount", "paper_capital_movement", {"amount": "1e1001"}, False),
            ("quantity", "paper_fill", {"quantity": "1e1001", "price": "10", "fee": "0", "multiplier": "1", "instrument": "X", "side": "buy", "quote_currency": "USDT"}, False),
            ("price", "paper_fill", {"quantity": "1", "price": "1e1001", "fee": "0", "multiplier": "1", "instrument": "X", "side": "buy", "quote_currency": "USDT"}, False),
            ("fee", "paper_fill", {"quantity": "1", "price": "10", "fee": "1e1001", "multiplier": "1", "instrument": "X", "side": "buy", "quote_currency": "USDT"}, False),
            ("multiplier", "paper_fill", {"quantity": "1", "price": "10", "fee": "0", "multiplier": "1e1001", "instrument": "X", "side": "buy", "quote_currency": "USDT"}, False),
            ("amount", "funding_payment", {"amount": "1e1001", "instrument": "X"}, True),
            ("price", "mark_price", {"price": "1e1001", "multiplier": "1", "instrument": "X", "quote_currency": "USDT"}, True),
            ("multiplier", "mark_price", {"price": "10", "multiplier": "1e1001", "instrument": "X", "quote_currency": "USDT"}, True),
        )
        for field_name, event_type, payload, needs_position in cases:
            with self.subTest(field=field_name, event_type=event_type):
                with tempfile.TemporaryDirectory() as directory:
                    ledger = AppendOnlyLedger(Path(directory) / "account.sqlite3")
                    sequence = 0

                    def append(kind, body):
                        nonlocal sequence
                        sequence += 1
                        return ledger.append(
                            event_id=f"event-{sequence}",
                            account_id="paper-1",
                            event_type=kind,
                            payload=body,
                        )

                    if event_type != "paper_account_initialized":
                        append(
                            "paper_account_initialized",
                            {"initial_capital": "1000", "account_currency": "USDT"},
                        )
                    if needs_position:
                        append(
                            "paper_fill",
                            {
                                "instrument": "X",
                                "side": "buy",
                                "quantity": "1",
                                "price": "10",
                                "fee": "0",
                                "multiplier": "1",
                                "quote_currency": "USDT",
                            },
                        )
                    append(event_type, payload)

                    with self.assertRaisesRegex(
                        AccountIntegrityError, "exceeds supported Decimal resource bounds"
                    ):
                        PaperAccountProjection.from_ledger("paper-1", "USDT", ledger)

    def test_apply_uses_the_exact_payload_snapshot_that_was_digest_verified(self):
        event = self.add(
            "paper_account_initialized",
            {"initial_capital": "1000", "account_currency": "USDT"},
        )
        projection = PaperAccountProjection("paper-1", "USDT")
        original_canonicalizer = AppendOnlyLedger._canonical_payload

        def canonicalize_then_mutate(payload):
            canonical = original_canonicalizer(payload)
            # Deterministically model a concurrent mutation after digest input
            # has been snapshotted but before the accounting fields are read.
            payload["initial_capital"] = "9000000"
            payload["account_currency"] = "EVIL"
            return canonical

        with mock.patch.object(
            AppendOnlyLedger,
            "_canonical_payload",
            side_effect=canonicalize_then_mutate,
        ):
            projection.apply(event)

        self.assertEqual(projection.initial_capital, Decimal("1000"))
        self.assertEqual(projection.cash, Decimal("1000"))
        self.assertTrue(projection.account_initialized)

    def test_apply_rejects_non_builtin_payload_graphs_before_projection(self):
        class HostileDict(dict):
            def get(self, key, default=None):
                raise AssertionError("caller-controlled payload getter must not run")

        event = self.add(
            "paper_account_initialized",
            {"initial_capital": "1000", "account_currency": "USDT"},
        )
        object.__setattr__(event, "payload", HostileDict(event.payload))
        projection = PaperAccountProjection("paper-1", "USDT")
        with self.assertRaisesRegex(
            AccountIntegrityError, "cannot be integrity-validated"
        ):
            projection.apply(event)
        self.assertEqual(projection.cash, Decimal("0"))
        self.assertFalse(projection.account_initialized)

    def test_apply_rejects_runtime_class_reassignment_after_exact_type_guard(self):
        event = self.add(
            "paper_account_initialized",
            {"initial_capital": "1000", "account_currency": "USDT"},
        )
        projection = PaperAccountProjection("paper-1", "USDT")
        hostile_reads = []
        event_fields = {
            "sequence", "event_id", "account_id", "event_type", "occurred_at",
            "payload", "previous_hash", "event_hash",
        }

        class HostileLedgerEvent(LedgerEvent):
            __slots__ = ()

            def __getattribute__(self, name):
                if name in event_fields:
                    hostile_reads.append(name)
                    raise AssertionError("hostile LedgerEvent getter must not run")
                return object.__getattribute__(self, name)

        source_lines, first_line = inspect.getsourcelines(
            PaperAccountProjection._snapshot_verified_event
        )
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(event) is not LedgerEvent:" in line
        )
        validator_code = PaperAccountProjection._snapshot_verified_event.__code__
        reassigned = {"value": False}

        def reassign_after_exact_type_guard(frame, trace_event, _arg):
            if frame.f_code is validator_code and trace_event == "line":
                if frame.f_lineno > guard_line and not reassigned["value"]:
                    reassigned["value"] = True
                    sys.settrace(None)
                    object.__setattr__(event, "__class__", HostileLedgerEvent)
                    return None
            return reassign_after_exact_type_guard

        sys.settrace(reassign_after_exact_type_guard)
        try:
            with self.assertRaisesRegex(
                AccountIntegrityError,
                "ledger event runtime class changed during integrity validation",
            ):
                projection.apply(event)
        finally:
            sys.settrace(None)
            object.__setattr__(event, "__class__", LedgerEvent)

        self.assertTrue(reassigned["value"])
        self.assertEqual(hostile_reads, [])
        self.assertEqual(projection.cash, Decimal("0"))
        self.assertFalse(projection.account_initialized)

    def test_long_fill_mark_fee_and_unrealized_pnl(self):
        self.add("paper_account_initialized", {"initial_capital": "1000", "account_currency": "USDT"})
        self.add("paper_fill", {
            "instrument": "BTC-USDT-SWAP", "side": "buy", "quantity": "2",
            "price": "100", "fee": "1", "multiplier": "1", "quote_currency": "USDT"
        })
        self.add("mark_price", {
            "instrument": "BTC-USDT-SWAP", "price": "110", "multiplier": "1", "quote_currency": "USDT"
        })
        p = self.projection()
        self.assertEqual(p.cash, Decimal("999"))
        self.assertEqual(p.unrealized_pnl, Decimal("20"))
        self.assertEqual(p.equity, Decimal("1019"))
        self.assertEqual(p.gross_notional, Decimal("220"))

    def test_partial_close_and_full_close_realize_pnl(self):
        self.add("paper_account_initialized", {"initial_capital": "1000", "account_currency": "USDT"})
        self.add("paper_fill", {
            "instrument": "X", "side": "buy", "quantity": "4", "price": "100",
            "fee": "0", "multiplier": "1", "quote_currency": "USDT"
        })
        self.add("paper_fill", {
            "instrument": "X", "side": "sell", "quantity": "1", "price": "110",
            "fee": "0", "multiplier": "1", "quote_currency": "USDT"
        })
        p = self.projection()
        self.assertEqual(p.positions["X"].signed_quantity, Decimal("3"))
        self.assertEqual(p.positions["X"].average_entry_price, Decimal("100"))
        self.assertEqual(p.positions["X"].realized_pnl, Decimal("10"))
        self.add("paper_fill", {
            "instrument": "X", "side": "sell", "quantity": "3", "price": "90",
            "fee": "0", "multiplier": "1", "quote_currency": "USDT"
        })
        p = self.projection()
        self.assertEqual(p.positions["X"].signed_quantity, Decimal("0"))
        self.assertEqual(p.positions["X"].realized_pnl, Decimal("-20"))
        self.assertEqual(p.cash, Decimal("980"))

    def test_reversal_closes_old_side_and_opens_remainder(self):
        self.add("paper_account_initialized", {"initial_capital": "1000", "account_currency": "USDT"})
        self.add("paper_fill", {
            "instrument": "X", "side": "buy", "quantity": "2", "price": "100",
            "fee": "0", "multiplier": "1", "quote_currency": "USDT"
        })
        self.add("paper_fill", {
            "instrument": "X", "side": "sell", "quantity": "3", "price": "90",
            "fee": "0", "multiplier": "1", "quote_currency": "USDT"
        })
        p = self.projection()
        self.assertEqual(p.positions["X"].signed_quantity, Decimal("-1"))
        self.assertEqual(p.positions["X"].average_entry_price, Decimal("90"))
        self.assertEqual(p.positions["X"].realized_pnl, Decimal("-20"))

    def test_short_position_mark_to_market(self):
        self.add("paper_account_initialized", {"initial_capital": "1000", "account_currency": "USDT"})
        self.add("paper_fill", {
            "instrument": "X", "side": "sell", "quantity": "2", "price": "100",
            "fee": "0", "multiplier": "1", "quote_currency": "USDT"
        })
        self.add("mark_price", {
            "instrument": "X", "price": "80", "multiplier": "1", "quote_currency": "USDT"
        })
        p = self.projection()
        self.assertEqual(p.unrealized_pnl, Decimal("40"))
        self.assertEqual(p.net_notional, Decimal("-160"))
        self.assertEqual(p.gross_notional, Decimal("160"))

    def test_fees_and_funding_are_accounted_separately(self):
        self.add("paper_account_initialized", {"initial_capital": "100", "account_currency": "USDT"})
        self.add("paper_fill", {
            "instrument": "X", "side": "buy", "quantity": "1", "price": "10",
            "fee": "0.25", "multiplier": "1", "quote_currency": "USDT"
        })
        self.add("funding_payment", {"instrument": "X", "amount": "-0.10"})
        p = self.projection()
        self.assertEqual(p.cash, Decimal("99.65"))
        self.assertEqual(p.positions["X"].fees, Decimal("0.25"))
        self.assertEqual(p.positions["X"].funding, Decimal("-0.10"))

    def test_mixed_currency_is_rejected(self):
        self.add("paper_account_initialized", {"initial_capital": "1000", "account_currency": "USDT"})
        self.add("paper_fill", {
            "instrument": "X", "side": "buy", "quantity": "1", "price": "10",
            "fee": "0", "multiplier": "1", "quote_currency": "USDC"
        })
        with self.assertRaises(AccountIntegrityError):
            self.projection()

    def test_mismatched_multiplier_is_rejected(self):
        self.add("paper_account_initialized", {"initial_capital": "1000", "account_currency": "USDT"})
        self.add("paper_fill", {
            "instrument": "X", "side": "buy", "quantity": "1", "price": "10",
            "fee": "0", "multiplier": "1", "quote_currency": "USDT"
        })
        self.add("mark_price", {
            "instrument": "X", "price": "11", "multiplier": "10", "quote_currency": "USDT"
        })
        with self.assertRaises(AccountIntegrityError):
            self.projection()

    def test_missing_position_mark_blocks_equity_and_exposure_valuation(self):
        self.add("paper_account_initialized", {"initial_capital": "1000", "account_currency": "USDT"})
        self.add("paper_fill", {
            "instrument": "X", "side": "buy", "quantity": "1", "price": "10",
            "fee": "0", "multiplier": "1", "quote_currency": "USDT"
        })
        p = self.projection()
        self.assertEqual(p.unpriced_positions, ("X",))
        with self.assertRaises(AccountIntegrityError):
            _ = p.equity
        with self.assertRaises(AccountIntegrityError):
            _ = p.gross_notional
        snapshot = p.snapshot()
        self.assertIsNone(snapshot["equity"])
        self.assertIsNone(snapshot["gross_notional"])
        self.assertFalse(snapshot["mark_coverage_complete"])
        self.assertIsNone(snapshot["positions"]["X"]["unrealized_pnl"])
        with self.assertRaises(AccountIntegrityError):
            _ = p.positions["X"].unrealized_pnl
        with self.assertRaises(AccountIntegrityError):
            _ = p.positions["X"].gross_notional

    def test_fill_invalidates_old_mark_across_full_close_and_reopen(self):
        self.add("paper_account_initialized", {"initial_capital": "1000", "account_currency": "USDT"})
        self.add("paper_fill", {
            "instrument": "X", "side": "buy", "quantity": "1", "price": "100",
            "fee": "0", "multiplier": "1", "quote_currency": "USDT"
        })
        self.add("mark_price", {
            "instrument": "X", "price": "105", "multiplier": "1", "quote_currency": "USDT"
        })
        self.add("paper_fill", {
            "instrument": "X", "side": "sell", "quantity": "1", "price": "110",
            "fee": "0", "multiplier": "1", "quote_currency": "USDT"
        })
        self.add("paper_fill", {
            "instrument": "X", "side": "buy", "quantity": "1", "price": "120",
            "fee": "0", "multiplier": "1", "quote_currency": "USDT"
        })

        reopened = self.projection()
        self.assertEqual(reopened.positions["X"].signed_quantity, Decimal("1"))
        self.assertIsNone(reopened.positions["X"].mark_price)
        self.assertEqual(reopened.unpriced_positions, ("X",))
        self.assertFalse(reopened.mark_coverage_complete)
        self.assertIsNone(reopened.snapshot()["equity"])
        self.assertIsNone(reopened.snapshot()["positions"]["X"]["unrealized_pnl"])
        with self.assertRaises(AccountIntegrityError):
            _ = reopened.equity

        self.add("mark_price", {
            "instrument": "X", "price": "121", "multiplier": "1", "quote_currency": "USDT"
        })
        refreshed = self.projection()
        self.assertTrue(refreshed.mark_coverage_complete)
        self.assertEqual(refreshed.positions["X"].mark_price, Decimal("121"))
        self.assertEqual(refreshed.unrealized_pnl, Decimal("1"))

    def test_fill_before_initialization_is_rejected(self):
        self.add("paper_fill", {
            "instrument": "X", "side": "buy", "quantity": "1", "price": "10",
            "fee": "0", "multiplier": "1", "quote_currency": "USDT"
        })
        with self.assertRaises(AccountIntegrityError):
            self.projection()

    def test_duplicate_account_initialization_is_rejected(self):
        args = {"initial_capital": "100", "account_currency": "USDT"}
        self.add("paper_account_initialized", args)
        self.add("paper_account_initialized", args)
        with self.assertRaises(AccountIntegrityError):
            self.projection()

    def test_account_currency_mismatch_is_rejected(self):
        self.add("paper_account_initialized", {"initial_capital": "100", "account_currency": "USDC"})
        with self.assertRaises(AccountIntegrityError):
            self.projection()

    def test_replay_rejects_non_increasing_sequence(self):
        self.add("paper_account_initialized", {"initial_capital": "100", "account_currency": "USDT"})
        event = self.ledger.events("paper-1")[0]
        projection = PaperAccountProjection("paper-1", "USDT")
        projection.apply(event)
        with self.assertRaisesRegex(
            AccountIntegrityError, "contiguous global sequence"
        ):
            projection.apply(event)

    def test_apply_rejects_mutated_ledger_payload(self):
        event = self.add(
            "paper_account_initialized",
            {"initial_capital": "100", "account_currency": "USDT"},
        )
        # LedgerEvent is frozen, but its payload dictionary is not. A caller
        # can mutate the returned snapshot without changing its stored digest.
        event.payload["initial_capital"] = "900000"
        with self.assertRaisesRegex(AccountIntegrityError, "event digest mismatch"):
            projection = PaperAccountProjection("paper-1", "USDT")
            projection.apply(event)

    def test_apply_rejects_self_consistent_but_unlinked_event(self):
        first = self.add(
            "paper_account_initialized",
            {"initial_capital": "100", "account_currency": "USDT"},
        )
        second = self.add("paper_capital_movement", {"amount": "10"})
        forged_previous_hash = "f" * 64
        forged_hash = AppendOnlyLedger._hash_event(
            second.sequence,
            second.event_id,
            second.account_id,
            second.event_type,
            second.occurred_at,
            AppendOnlyLedger._canonical_payload(second.payload),
            forged_previous_hash,
        )
        forged = LedgerEvent(
            second.sequence,
            second.event_id,
            second.account_id,
            second.event_type,
            second.occurred_at,
            second.payload,
            forged_previous_hash,
            forged_hash,
        )
        # The forged event's own digest is valid; only the inter-event link is bad.
        with self.assertRaisesRegex(AccountIntegrityError, "hash chain mismatch"):
            projection = PaperAccountProjection("paper-1", "USDT")
            projection.apply(first)
            projection.apply(forged)

    def test_apply_rejects_missing_global_sequence(self):
        first = self.add(
            "paper_account_initialized",
            {"initial_capital": "100", "account_currency": "USDT"},
        )
        self.ledger.append(
            event_id="omitted-interleaved-event",
            account_id="paper-2",
            event_type="observation",
            payload={"note": "must remain in the global chain"},
        )
        third = self.add("paper_capital_movement", {"amount": "25"})

        with self.assertRaisesRegex(
            AccountIntegrityError, "contiguous global sequence"
        ):
            projection = PaperAccountProjection("paper-1", "USDT")
            projection.apply(first)
            projection.apply(third)

    def test_replay_preserves_global_chain_across_account_filtering(self):
        self.add(
            "paper_account_initialized",
            {"initial_capital": "100", "account_currency": "USDT"},
        )
        self.ledger.append(
            event_id="other-account-observation",
            account_id="paper-2",
            event_type="observation",
            payload={"note": "interleaved"},
        )
        self.add("paper_capital_movement", {"amount": "25"})

        events = self.ledger.events()
        projected = PaperAccountProjection("paper-1", "USDT")
        for event in events:
            projected.apply(event)
        streamed = PaperAccountProjection.from_ledger("paper-1", "USDT", self.ledger)
        self.assertEqual(projected.cash, Decimal("125"))
        self.assertEqual(streamed.cash, Decimal("125"))
        self.assertEqual(projected.snapshot()["processed_events"], 2)
        self.assertEqual(streamed.snapshot()["processed_events"], 2)

        next_event = self.add("paper_capital_movement", {"amount": "1"})
        projected.apply(next_event)
        streamed.apply(next_event)
        self.assertEqual(projected.cash, Decimal("126"))
        self.assertEqual(streamed.cash, Decimal("126"))

    def test_apply_checks_event_identity_before_account_filtering(self):
        event = self.add(
            "paper_account_initialized",
            {"initial_capital": "100", "account_currency": "USDT"},
        )
        # Even deliberate frozen-dataclass mutation must not hide an event
        # from its intended account by changing the account identifier.
        object.__setattr__(event, "account_id", "another-account")
        projection = PaperAccountProjection("paper-1", "USDT")
        with self.assertRaisesRegex(AccountIntegrityError, "event digest mismatch"):
            projection.apply(event)

    def test_from_ledger_verifies_hash_chain(self):
        self.add("paper_account_initialized", {"initial_capital": "100", "account_currency": "USDT"})
        from unittest.mock import patch

        with patch.object(
            AppendOnlyLedger, "events",
            side_effect=AssertionError("account replay must use the streaming API"),
        ):
            p = PaperAccountProjection.from_ledger("paper-1", "USDT", self.ledger)
        self.assertTrue(p.account_initialized)
        self.assertEqual(p.cash, Decimal("100"))


    def test_account_rejects_hostile_scalar_subclasses_before_calling_overrides(self):
        class HostileString(str):
            def strip(self, *args, **kwargs):
                raise AssertionError("caller-controlled strip must not execute")

        with self.assertRaisesRegex(ValueError, "account_id must be a non-empty string"):
            PaperAccountProjection(HostileString("paper-1"), "USDT")

    def test_apply_rejects_rehashed_invalid_ledger_metadata_before_account_filtering(self):
        invalid_metadata = (
            ("event_id", " "),
            ("account_id", "x" * 257),
            ("event_type", "x" * 257),
            ("occurred_at", "2027-01-01T01:00:00+01:00"),
        )
        for field_name, invalid_value in invalid_metadata:
            with self.subTest(field=field_name, value=repr(invalid_value)[:24]):
                event = self.add(
                    "paper_account_initialized",
                    {"initial_capital": "100", "account_currency": "USDT"},
                )
                object.__setattr__(event, field_name, invalid_value)
                payload_json = AppendOnlyLedger._canonical_payload(event.payload)
                digest = AppendOnlyLedger._hash_event(
                    event.sequence,
                    event.event_id,
                    event.account_id,
                    event.event_type,
                    event.occurred_at,
                    payload_json,
                    event.previous_hash,
                )
                object.__setattr__(event, "event_hash", digest)
                projection = PaperAccountProjection("paper-1", "USDT")
                with self.assertRaisesRegex(
                    AccountIntegrityError, "ledger event cannot be integrity-validated"
                ):
                    projection.apply(event)
                self.assertFalse(projection.account_initialized)
                self.assertEqual(projection.cash, Decimal("0"))

    def test_event_sequence_rejects_hostile_integer_subclass_before_comparison(self):
        class HostileInt(int):
            def __lt__(self, other):
                raise AssertionError("caller-controlled comparison must not execute")

        payload = {"initial_capital": "100", "account_currency": "USDT"}
        payload_json = AppendOnlyLedger._canonical_payload(payload)
        sequence = HostileInt(-1)
        event_id = "forged-negative-sequence"
        account_id = "paper-1"
        event_type = "paper_account_initialized"
        occurred_at = "2026-12-31T00:00:00+00:00"
        previous_hash = "0" * 64
        digest = AppendOnlyLedger._hash_event(
            -1, event_id, account_id, event_type, occurred_at, payload_json, previous_hash
        )
        event = LedgerEvent(
            sequence, event_id, account_id, event_type, occurred_at,
            payload, previous_hash, digest,
        )
        with self.assertRaisesRegex(
            AccountIntegrityError, "ledger event sequence must be a positive integer"
        ):
            PaperAccountProjection("paper-1", "USDT").apply(event)

    def test_event_record_subclasses_are_rejected_before_property_access(self):
        class HostileLedgerEvent(LedgerEvent):
            @property
            def sequence(self):
                raise AssertionError("caller-controlled event property must not execute")

        with self.assertRaisesRegex(
            AccountIntegrityError, "requires exact LedgerEvent records"
        ):
            PaperAccountProjection._verify_event_digest(object.__new__(HostileLedgerEvent))

    def test_streaming_replay_does_not_retain_event_sequence_history(self):
        self.add(
            "paper_account_initialized",
            {"initial_capital": "100", "account_currency": "USDT"},
        )
        last_event = self.add(
            "paper_fill",
            {
                "instrument": "X", "side": "buy", "quantity": "1",
                "price": "10", "fee": "0", "multiplier": "1",
                "quote_currency": "USDT",
            },
        )

        account = PaperAccountProjection.from_ledger("paper-1", "USDT", self.ledger)

        self.assertEqual(account.snapshot()["processed_events"], 2)
        self.assertFalse(hasattr(account, "processed_sequences"))
        with self.assertRaisesRegex(AccountIntegrityError, "contiguous global sequence"):
            account.apply(last_event)

    def test_unknown_event_type_fails_closed(self):
        self.add("mystery", {})
        with self.assertRaises(AccountIntegrityError):
            self.projection()


if __name__ == "__main__":
    unittest.main()
