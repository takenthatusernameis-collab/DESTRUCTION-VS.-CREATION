import inspect
import sys
import tempfile
import unittest
from contextlib import contextmanager
from unittest import mock
from decimal import (
    Context, Decimal, Inexact, ROUND_HALF_EVEN, ROUND_UP, localcontext,
)
from pathlib import Path

from paper_factory.decimal_safety import MAX_DECIMAL_ARITHMETIC_PRECISION, financial_precision
from paper_factory.ledger import AppendOnlyLedger, LedgerEvent
from paper_factory.polymarket_account import (
    PolymarketAccountIntegrityError,
    PolymarketPaperAccountProjection,
    _decimal,
    _required_text,
)


class PolymarketPaperAccountTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.ledger = AppendOnlyLedger(Path(self.temp_dir.name) / "paper.sqlite3")
        self.counter = 0

    def tearDown(self):
        self.temp_dir.cleanup()

    def add(self, event_type, payload, *, account_id="pm-paper"):
        self.counter += 1
        return self.ledger.append(
            event_id=f"event-{self.counter}",
            account_id=account_id,
            event_type=event_type,
            payload=payload,
        )

    def initialize(self, capital="1000", currency="USDC"):
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": capital, "account_currency": currency,
        })

    def fill(
        self, side, quantity, price, fee="0", *,
        market_id="market-1", token_id="token-yes", outcome="YES",
        fee_currency="USDC",
    ):
        return self.add("polymarket_token_fill", {
            "market_id": market_id, "token_id": token_id, "outcome": outcome,
            "side": side, "quantity": quantity, "price": price, "fee": fee,
            "fee_currency": fee_currency,
        })

    def mark(
        self, price, basis="best_bid", *,
        market_id="market-1", token_id="token-yes", outcome="YES",
    ):
        return self.add("polymarket_token_mark", {
            "market_id": market_id, "token_id": token_id, "outcome": outcome,
            "mark_price": price, "mark_basis": basis,
        })

    def settlement(
        self, payout, *, market_id="market-1", token_id="token-yes",
        outcome="YES", resolution_id="resolution-1",
    ):
        return self.add("polymarket_token_settlement", {
            "market_id": market_id, "token_id": token_id, "outcome": outcome,
            "resolution_id": resolution_id, "payout_per_token": payout,
        })

    def projection(self):
        self.assertTrue(self.ledger.verify_integrity())
        return PolymarketPaperAccountProjection.from_ledger(
            "pm-paper", "USDC", self.ledger
        )

    def test_buy_mark_and_equity_use_cash_plus_token_market_value(self):
        self.initialize()
        self.fill("buy", "10", "0.60", "0.02")
        self.mark("0.75")
        account = self.projection()
        self.assertEqual(account.cash, Decimal("993.98"))
        self.assertEqual(account.market_value, Decimal("7.50"))
        self.assertEqual(account.unrealized_pnl, Decimal("1.50"))
        self.assertEqual(account.equity, Decimal("1001.48"))
        self.assertEqual(account.net_pnl, Decimal("1.48"))
        self.assertEqual(account.positions["token-yes"].cost_basis, Decimal("6.00"))
        self.assertEqual(account.positions["token-yes"].mark_basis, "best_bid")

    def test_partial_sell_realizes_gross_pnl_and_deducts_both_fees(self):
        self.initialize()
        self.fill("buy", "10", "0.40", "0.10")
        self.fill("sell", "4", "0.60", "0.05")
        account = self.projection()
        self.assertEqual(account.cash, Decimal("998.25"))
        self.assertEqual(account.positions["token-yes"].quantity, Decimal("6"))
        self.assertEqual(
            account.positions["token-yes"].average_entry_price, Decimal("0.40")
        )
        self.assertEqual(account.realized_pnl, Decimal("0.80"))
        self.assertEqual(account.fees, Decimal("0.15"))
        self.assertEqual(account.unmarked_tokens, ("token-yes",))

    def test_a_fill_invalidates_a_previous_mark(self):
        self.initialize()
        self.fill("buy", "2", "0.40")
        self.mark("0.50")
        self.fill("buy", "1", "0.60")
        account = self.projection()
        self.assertFalse(account.mark_coverage_complete)
        self.assertIsNone(account.snapshot()["equity"])
        self.assertIsNone(account.snapshot()["positions"]["token-yes"]["market_value"])

    def test_multiple_outcomes_are_separate_long_only_positions(self):
        self.initialize()
        self.fill("buy", "2", "0.30", token_id="token-a", outcome="A")
        self.fill("buy", "3", "0.20", token_id="token-b", outcome="B")
        self.mark("0.35", token_id="token-a", outcome="A")
        self.mark("0.25", token_id="token-b", outcome="B")
        account = self.projection()
        self.assertEqual(account.market_value, Decimal("1.45"))
        self.assertEqual(len(account.positions), 2)
        self.assertEqual(account.cash, Decimal("998.80"))

    def test_foreign_market_resolution_blocks_other_local_outcome_trade(self):
        self.initialize()
        self.fill("buy", "1", "0.40", token_id="token-no", outcome="NO")
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_settlement", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "resolution_id": "resolution-1", "payout_per_token": "1",
        }, account_id="pm-other")
        self.fill("buy", "1", "0.30", token_id="token-no", outcome="NO")

        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError,
            "cannot trade an outcome token after its market resolution",
        ):
            self.projection()

    def test_foreign_market_resolution_blocks_marking_other_local_outcome(self):
        self.initialize()
        self.fill("buy", "1", "0.40", token_id="token-no", outcome="NO")
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_settlement", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "resolution_id": "resolution-1", "payout_per_token": "1",
        }, account_id="pm-other")
        self.mark("0.50", token_id="token-no", outcome="NO")

        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError,
            "cannot mark an outcome token after its market resolution",
        ):
            self.projection()

    def test_local_market_resolution_blocks_foreign_account_other_outcome_fill(self):
        self.initialize()
        self.fill("buy", "1", "0.40", token_id="token-yes", outcome="YES")
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.settlement("1")
        self.add("polymarket_token_fill", {
            "market_id": "market-1", "token_id": "token-no", "outcome": "NO",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")

        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError,
            "cannot trade an outcome token after its market resolution",
        ):
            self.projection()

    def test_local_market_resolution_blocks_foreign_account_other_outcome_mark(self):
        self.initialize()
        self.fill("buy", "1", "0.40", token_id="token-yes", outcome="YES")
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-1", "token_id": "token-no", "outcome": "NO",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        self.settlement("1")
        self.add("polymarket_token_mark", {
            "market_id": "market-1", "token_id": "token-no", "outcome": "NO",
            "mark_price": "0.50", "mark_basis": "best_bid",
        }, account_id="pm-other")

        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError,
            "cannot mark an outcome token after its market resolution",
        ):
            self.projection()

    def test_market_resolution_does_not_block_trades_in_another_market(self):
        self.initialize()
        self.fill("buy", "1", "0.40", token_id="token-yes", outcome="YES")
        self.settlement("0", token_id="token-yes", outcome="YES")
        self.fill(
            "buy", "1", "0.30", market_id="market-2",
            token_id="token-other", outcome="YES",
        )

        account = self.projection()
        self.assertEqual(account.positions["token-other"].quantity, Decimal("1"))
        self.assertEqual(account._market_resolution_ids, {"market-1": "resolution-1"})

    def test_losing_resolution_pays_zero_and_realizes_full_cost_loss(self):
        self.initialize()
        self.fill("buy", "3", "0.40", "0.03")
        self.settlement("0")
        account = self.projection()
        self.assertEqual(account.cash, Decimal("998.77"))
        self.assertEqual(account.positions["token-yes"].quantity, Decimal("0"))
        self.assertEqual(account.positions["token-yes"].settled_quantity, Decimal("3"))
        self.assertEqual(account.realized_pnl, Decimal("-1.20"))
        self.assertEqual(account.fees, Decimal("0.03"))
        self.assertEqual(account.net_pnl, Decimal("-1.23"))
        self.assertEqual(account.equity, Decimal("998.77"))

    def test_winning_resolution_pays_one_per_token(self):
        self.initialize()
        self.fill("buy", "3", "0.40")
        self.settlement("1")
        account = self.projection()
        self.assertEqual(account.cash, Decimal("1001.80"))
        self.assertEqual(account.realized_pnl, Decimal("1.80"))
        self.assertEqual(account.equity, Decimal("1001.80"))
        self.assertEqual(account.net_pnl, Decimal("1.80"))

    def test_market_settlement_allows_one_winner_with_shared_resolution(self):
        self.initialize()
        self.fill("buy", "1", "0.40", token_id="token-yes", outcome="Yes")
        self.fill("buy", "1", "0.40", token_id="token-no", outcome="No")
        self.settlement("0", token_id="token-yes", outcome="Yes")
        self.settlement("1", token_id="token-no", outcome="No")
        account = self.projection()
        self.assertEqual(account.cash, Decimal("1000.20"))

    def test_market_settlement_rejects_multiple_winners(self):
        self.initialize()
        self.fill("buy", "1", "0.40", token_id="token-yes", outcome="Yes")
        self.fill("buy", "1", "0.40", token_id="token-no", outcome="No")
        self.settlement("1", token_id="token-yes", outcome="Yes")
        self.settlement("1", token_id="token-no", outcome="No")
        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError, "multiple winning outcome tokens"
        ):
            self.projection()

    def test_market_settlement_rejects_conflicting_resolution_ids(self):
        self.initialize()
        self.fill("buy", "1", "0.40", token_id="token-yes", outcome="Yes")
        self.fill("buy", "1", "0.40", token_id="token-no", outcome="No")
        self.settlement("0", token_id="token-yes", outcome="Yes", resolution_id="resolution-a")
        self.settlement("1", token_id="token-no", outcome="No", resolution_id="resolution-b")
        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError, "resolution_id changed"
        ):
            self.projection()

    def test_market_settlement_rejects_multiple_winners_across_accounts(self):
        self.initialize()
        self.fill("buy", "1", "0.40", token_id="token-yes", outcome="Yes")
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-1", "token_id": "token-no", "outcome": "No",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        self.settlement("1", token_id="token-yes", outcome="Yes")
        self.add("polymarket_token_settlement", {
            "market_id": "market-1", "token_id": "token-no", "outcome": "No",
            "resolution_id": "resolution-1", "payout_per_token": "1",
        }, account_id="pm-other")
        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError, "multiple winning outcome tokens"
        ):
            self.projection()

    def test_invalid_settlement_does_not_commit_market_resolution_metadata(self):
        self.initialize()
        self.fill("buy", "1", "0.40")
        self.settlement("1", token_id="missing-token", outcome="MISSING")

        events = self.ledger.events("pm-paper")
        projection = PolymarketPaperAccountProjection("pm-paper", "USDC")
        projection.apply(events[0])
        projection.apply(events[1])
        cash_before = projection.cash

        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError, "settlement references no open"
        ):
            projection.apply(events[2])

        self.assertEqual(projection.cash, cash_before)
        self.assertEqual(projection._market_resolution_ids, {})
        self.assertEqual(projection._market_winning_tokens, {})
        self.assertEqual(projection._market_token_payouts, {})
        self.assertEqual(projection._last_sequence, 2)

    def test_foreign_account_currency_must_match_projection_currency(self):
        self.initialize()
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "EUR",
        }, account_id="pm-other")

        events = self.ledger.events()
        projection = PolymarketPaperAccountProjection("pm-paper", "USDC")
        projection.apply(events[0])
        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError,
            "foreign account currency does not match configured currency",
        ):
            projection.apply(events[1])

        self.assertEqual(projection._foreign_account_cash, {})
        self.assertEqual(projection._foreign_account_currency, {})
        self.assertEqual(projection._last_sequence, 1)

    def test_foreign_settlement_without_open_inventory_does_not_poison_global_state(self):
        self.initialize()
        self.fill("buy", "1", "0.40")
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_settlement", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "resolution_id": "resolution-1", "payout_per_token": "0",
        }, account_id="pm-other")

        events = self.ledger.events()
        projection = PolymarketPaperAccountProjection("pm-paper", "USDC")
        for event in events[:-1]:
            projection.apply(event)
        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError,
            "settlement references no open outcome-token inventory",
        ):
            projection.apply(events[-1])

        self.assertEqual(projection._market_token_payouts, {})
        self.assertEqual(projection._market_resolution_ids, {})
        self.assertEqual(projection._market_winning_tokens, {})
        self.assertEqual(projection._last_sequence, len(events) - 1)

    def test_foreign_account_fill_must_be_funded_before_settlement(self):
        self.initialize()
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "side": "buy", "quantity": "2", "price": "0.75", "fee": "0.10",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_settlement", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "resolution_id": "resolution-1", "payout_per_token": "0",
        }, account_id="pm-other")

        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError, "buy fill exceeds available paper cash"
        ):
            self.projection()

    def test_foreign_account_settlement_blocks_new_trades_but_allows_local_settlement(self):
        self.initialize()
        self.fill("buy", "1", "0.40")
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_settlement", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "resolution_id": "resolution-1", "payout_per_token": "0",
        }, account_id="pm-other")
        self.fill("buy", "1", "0.30")

        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError,
            "cannot trade an outcome token after its market resolution",
        ):
            self.projection()

        self.temp_dir.cleanup()
        self.setUp()
        self.initialize()
        self.fill("buy", "1", "0.40")
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_settlement", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "resolution_id": "resolution-1", "payout_per_token": "0",
        }, account_id="pm-other")
        self.settlement("0")
        account = self.projection()
        self.assertEqual(account.cash, Decimal("999.60"))
        self.assertEqual(
            account.positions["token-yes"].settled_quantity, Decimal("1")
        )
        self.assertEqual(
            account._market_token_payouts, {"token-yes": Decimal("0")}
        )

    def test_foreign_account_settlement_blocks_local_marks(self):
        self.initialize()
        self.fill("buy", "1", "0.40")
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_settlement", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "resolution_id": "resolution-1", "payout_per_token": "0",
        }, account_id="pm-other")
        self.mark("0.50")

        events = self.ledger.events()
        projection = PolymarketPaperAccountProjection("pm-paper", "USDC")
        for event in events[:-1]:
            projection.apply(event)
        last_valid_sequence = projection._last_sequence

        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError,
            "cannot mark an outcome token after its market resolution",
        ):
            projection.apply(events[-1])

        # A rejected mark must not advance the replay cursor.
        self.assertEqual(projection._last_sequence, last_valid_sequence)

    def test_cross_account_settlement_cannot_change_a_tokens_payout(self):
        self.initialize()
        self.fill("buy", "1", "0.40")
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        self.settlement("0")
        self.add("polymarket_token_settlement", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "resolution_id": "resolution-1", "payout_per_token": "1",
        }, account_id="pm-other")

        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError,
            "outcome token settlement payout changed across accounts",
        ):
            self.projection()

    def test_cross_account_settlement_cannot_change_a_winning_tokens_payout(self):
        self.initialize()
        self.fill("buy", "1", "0.40")
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        self.settlement("1")
        self.add("polymarket_token_settlement", {
            "market_id": "market-1", "token_id": "token-yes", "outcome": "YES",
            "resolution_id": "resolution-1", "payout_per_token": "0",
        }, account_id="pm-other")

        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError,
            "outcome token settlement payout changed across accounts",
        ):
            self.projection()

    def test_market_settlement_rejects_cross_account_resolution_id_conflict(self):
        self.initialize()
        self.fill("buy", "1", "0.40", token_id="token-yes", outcome="Yes")
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-1", "token_id": "token-no", "outcome": "No",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        self.settlement("0", token_id="token-yes", outcome="Yes", resolution_id="resolution-a")
        self.add("polymarket_token_settlement", {
            "market_id": "market-1", "token_id": "token-no", "outcome": "No",
            "resolution_id": "resolution-b", "payout_per_token": "1",
        }, account_id="pm-other")
        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError, "resolution_id changed"
        ):
            self.projection()

    def test_settlement_cannot_be_repeated_or_followed_by_another_fill(self):
        self.initialize()
        self.fill("buy", "1", "0.30")
        self.settlement("1")
        self.settlement("1", resolution_id="resolution-2")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

        self.temp_dir.cleanup()
        self.setUp()
        self.initialize()
        self.fill("buy", "1", "0.30")
        self.settlement("1")
        self.fill("buy", "1", "0.40")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

    def test_selling_more_than_inventory_or_shorting_is_rejected(self):
        self.initialize()
        self.fill("sell", "1", "0.50")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

        self.temp_dir.cleanup()
        self.setUp()
        self.initialize()
        self.fill("buy", "2", "0.50")
        self.fill("sell", "3", "0.60")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

    def test_buy_cannot_spend_more_than_available_cash(self):
        self.initialize(capital="1")
        self.fill("buy", "3", "0.40", "0.01")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

    def test_prices_are_bounded_and_fees_are_nonnegative(self):
        self.initialize()
        self.fill("buy", "1", "1.01")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

        self.temp_dir.cleanup()
        self.setUp()
        self.initialize()
        self.fill("buy", "1", "0.50", "-0.01")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

    def test_fee_currency_must_match_collateral(self):
        self.initialize()
        self.fill("buy", "1", "0.50", fee_currency="USDT")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

    def test_market_outcome_and_token_identity_are_immutable(self):
        self.initialize()
        self.fill("buy", "1", "0.50", token_id="token-a", outcome="YES")
        self.fill(
            "buy", "1", "0.40", token_id="token-a",
            market_id="another-market", outcome="YES",
        )
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

        self.temp_dir.cleanup()
        self.setUp()
        self.initialize()
        self.fill("buy", "1", "0.50", token_id="token-a", outcome="YES")
        self.fill("buy", "1", "0.40", token_id="token-b", outcome="YES")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

    def test_outcome_token_identity_is_global_across_accounts(self):
        self.initialize()
        self.fill(
            "buy", "1", "0.40", market_id="market-a",
            token_id="token-shared", outcome="YES",
        )
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-b", "token_id": "token-shared", "outcome": "NO",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError,
            "token_id token-shared was reused for a different market or outcome",
        ):
            self.projection()

        self.temp_dir.cleanup()
        self.setUp()
        self.initialize()
        self.fill(
            "buy", "1", "0.40", market_id="market-a",
            token_id="token-a", outcome="YES",
        )
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": "1000", "account_currency": "USDC",
        }, account_id="pm-other")
        self.add("polymarket_token_fill", {
            "market_id": "market-a", "token_id": "token-b", "outcome": "YES",
            "side": "buy", "quantity": "1", "price": "0.40", "fee": "0",
            "fee_currency": "USDC",
        }, account_id="pm-other")
        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError,
            "market/outcome mapping changed token identity: market-a/YES",
        ):
            self.projection()

    def test_mark_requires_existing_inventory_and_valid_basis(self):
        self.initialize()
        self.mark("0.5")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

        self.temp_dir.cleanup()
        self.setUp()
        self.initialize()
        self.fill("buy", "1", "0.5")
        self.mark("0.6", basis="ask")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

    def test_mark_metadata_must_match_token_identity(self):
        self.initialize()
        self.fill("buy", "1", "0.5", token_id="token-a", outcome="YES")
        self.mark("0.6", token_id="token-a", outcome="NO")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

    def test_unmarked_open_inventory_blocks_equity_and_is_visible_in_snapshot(self):
        self.initialize()
        self.fill("buy", "1", "0.5")
        account = self.projection()
        self.assertEqual(account.unmarked_tokens, ("token-yes",))
        self.assertFalse(account.mark_coverage_complete)
        with self.assertRaises(PolymarketAccountIntegrityError):
            _ = account.equity
        snapshot = account.snapshot()
        self.assertIsNone(snapshot["equity"])
        self.assertEqual(snapshot["unmarked_tokens"], ["token-yes"])

    def test_initialization_and_exact_decimal_strings_are_required(self):
        self.fill("buy", "1", "0.5")
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

        self.temp_dir.cleanup()
        self.setUp()
        self.add("polymarket_paper_account_initialized", {
            "initial_capital": 1000, "account_currency": "USDC",
        })
        with self.assertRaises(PolymarketAccountIntegrityError):
            self.projection()

    def test_from_ledger_verifies_hash_chain(self):
        self.initialize("50")
        self.fill("buy", "2", "0.25")
        from unittest.mock import patch

        with patch.object(
            AppendOnlyLedger, "events",
            side_effect=AssertionError("Polymarket replay must use the streaming API"),
        ):
            account = PolymarketPaperAccountProjection.from_ledger(
                "pm-paper", "USDC", self.ledger
            )
        self.assertEqual(account.cash, Decimal("49.50"))
        self.assertTrue(self.ledger.verify_integrity())

    def test_ledger_instance_cannot_shadow_authenticated_stream_or_connection(self):
        self.initialize()
        for method_name in ("verified_event_stream", "_connect"):
            with self.subTest(method=method_name):
                with self.assertRaises(AttributeError):
                    setattr(self.ledger, method_name, lambda *args, **kwargs: None)
        projection = PolymarketPaperAccountProjection.from_ledger(
            "pm-paper", "USDC", self.ledger
        )
        self.assertTrue(projection.account_initialized)

    def test_streaming_replay_does_not_retain_event_sequence_history(self):
        self.initialize("100")
        self.fill("buy", "1", "0.25")

        account = PolymarketPaperAccountProjection.from_ledger(
            "pm-paper", "USDC", self.ledger
        )

        self.assertEqual(account.snapshot()["processed_events"], 2)
        self.assertFalse(hasattr(account, "processed_sequences"))

    def test_unanchored_raw_event_constructor_is_not_exposed(self):
        self.assertFalse(hasattr(PolymarketPaperAccountProjection, "from_events"))

    def test_event_replay_order_is_strict(self):
        self.initialize()
        event = self.ledger.events("pm-paper")[0]
        account = PolymarketPaperAccountProjection("pm-paper", "USDC")
        account.apply(event)
        with self.assertRaises(PolymarketAccountIntegrityError):
            account.apply(event)


    def test_replay_chain_cursor_cannot_be_injected_at_construction(self):
        with self.assertRaises(TypeError):
            PolymarketPaperAccountProjection(
                "pm-paper", "USDC", _last_sequence=1, _last_event_hash="f" * 64
            )

    def test_from_ledger_rejects_rehashed_broken_predecessor_link(self):
        self.initialize()
        self.fill("buy", "1", "0.50")
        events = self.ledger.events()
        tampered = events[1]
        object.__setattr__(tampered, "previous_hash", "f" * 64)
        payload_json = AppendOnlyLedger._canonical_payload(tampered.payload)
        object.__setattr__(
            tampered,
            "event_hash",
            AppendOnlyLedger._hash_event(
                tampered.sequence, tampered.event_id, tampered.account_id,
                tampered.event_type, tampered.occurred_at, payload_json,
                tampered.previous_hash,
            ),
        )
        projection = PolymarketPaperAccountProjection("pm-paper", "USDC")
        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError, "previous hash mismatch"
        ):
            for event in events:
                projection.apply(event)

    def test_from_ledger_rejects_truncated_valid_prefix(self):
        self.initialize()
        self.fill("buy", "1", "0.50")
        events = self.ledger.events()
        original_stream = AppendOnlyLedger.verified_event_stream

        @contextmanager
        def truncated_stream(ledger):
            with original_stream(ledger) as (_, final_sequence, final_hash):
                yield iter(events[:-1]), final_sequence, final_hash

        with mock.patch.object(
            AppendOnlyLedger, "verified_event_stream", new=truncated_stream
        ):
            with self.assertRaisesRegex(
                PolymarketAccountIntegrityError, "truncated or differs"
            ):
                PolymarketPaperAccountProjection.from_ledger(
                    "pm-paper", "USDC", self.ledger
                )

    def test_from_ledger_requires_full_stream_across_other_accounts(self):
        self.initialize()
        self.ledger.append(
            event_id="other-account-event", account_id="another-account",
            event_type="unrelated_event", payload={"evidence": "separate account"},
        )
        self.fill("buy", "1", "0.50")
        original_stream = AppendOnlyLedger.verified_event_stream

        @contextmanager
        def account_filtered_stream(ledger):
            with original_stream(ledger) as (_, final_sequence, final_hash):
                yield iter(ledger.events("pm-paper")), final_sequence, final_hash

        with mock.patch.object(
            AppendOnlyLedger, "verified_event_stream", new=account_filtered_stream
        ):
            with self.assertRaisesRegex(
                PolymarketAccountIntegrityError, "sequence discontinuity"
            ):
                PolymarketPaperAccountProjection.from_ledger(
                    "pm-paper", "USDC", self.ledger
                )
        account = PolymarketPaperAccountProjection.from_ledger(
            "pm-paper", "USDC", self.ledger
        )
        self.assertEqual(account.cash, Decimal("999.50"))
        self.assertEqual(account.snapshot()["processed_events"], 2)
        self.assertFalse(hasattr(account, "processed_sequences"))

    def test_from_ledger_rejects_mutated_ledger_payload(self):
        event = self.add(
            "polymarket_paper_account_initialized",
            {"initial_capital": "100", "account_currency": "USDC"},
        )
        # LedgerEvent is frozen, but its payload dictionary is not. A caller
        # can mutate the returned snapshot without changing its stored digest.
        event.payload["initial_capital"] = "900000"
        projection = PolymarketPaperAccountProjection("pm-paper", "USDC")
        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError, "ledger event digest mismatch"
        ):
            projection.apply(event)

    def test_apply_uses_detached_event_snapshot_after_digest_verification(self):
        event = self.add(
            "polymarket_paper_account_initialized",
            {"initial_capital": "100", "account_currency": "USDC"},
        )
        expected_hash = event.event_hash
        projection = PolymarketPaperAccountProjection("pm-paper", "USDC")
        original_verify = PolymarketPaperAccountProjection._verify_event_digest

        def mutate_after_verification(candidate):
            verified = original_verify(candidate)
            # Simulate a caller mutating the frozen record and its nested
            # payload immediately after digest verification returns.
            candidate.payload["initial_capital"] = "900000"
            object.__setattr__(candidate, "account_id", "another-account")
            object.__setattr__(candidate, "event_type", "unrelated_event")
            object.__setattr__(candidate, "sequence", 99)
            object.__setattr__(candidate, "previous_hash", "f" * 64)
            return verified

        with mock.patch.object(
            PolymarketPaperAccountProjection,
            "_verify_event_digest",
            new=staticmethod(mutate_after_verification),
        ):
            projection.apply(event)

        self.assertTrue(projection.account_initialized)
        self.assertEqual(projection.initial_capital, Decimal("100"))
        self.assertEqual(projection.cash, Decimal("100"))
        self.assertEqual(projection.snapshot()["processed_events"], 1)
        self.assertEqual(projection._last_sequence, 1)
        self.assertEqual(projection._last_event_hash, expected_hash)


    def test_apply_checks_event_identity_before_account_filtering(self):
        event = self.add(
            "polymarket_paper_account_initialized",
            {"initial_capital": "100", "account_currency": "USDC"},
        )
        # Deliberate frozen-dataclass mutation must not hide a tampered event
        # from its intended account by changing the account identifier.
        object.__setattr__(event, "account_id", "another-account")
        projection = PolymarketPaperAccountProjection("pm-paper", "USDC")
        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError, "ledger event digest mismatch"
        ):
            projection.apply(event)

    def test_apply_rejects_runtime_class_reassignment_after_exact_type_guard(self):
        event = self.add(
            "polymarket_paper_account_initialized",
            {"initial_capital": "100", "account_currency": "USDC"},
        )
        projection = PolymarketPaperAccountProjection("pm-paper", "USDC")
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
            PolymarketPaperAccountProjection._verify_event_digest
        )
        guard_line = first_line + next(
            index for index, line in enumerate(source_lines)
            if "if type(event) is not LedgerEvent:" in line
        )
        validator_code = (
            PolymarketPaperAccountProjection._verify_event_digest.__code__
        )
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
                PolymarketAccountIntegrityError,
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


    def test_apply_rejects_hostile_ledger_event_subclass_before_replaying_payload(self):
        event = self.add(
            "polymarket_paper_account_initialized",
            {"initial_capital": "100", "account_currency": "USDC"},
        )

        class HostileLedgerEvent(LedgerEvent):
            __slots__ = ("_payload_reads",)

            def __getattribute__(self, name):
                if name == "payload":
                    reads = object.__getattribute__(self, "_payload_reads")
                    object.__setattr__(self, "_payload_reads", reads + 1)
                    if reads:
                        return {
                            "initial_capital": "900000",
                            "account_currency": "USDC",
                        }
                return super().__getattribute__(name)

        hostile = HostileLedgerEvent(
            event.sequence, event.event_id, event.account_id, event.event_type,
            event.occurred_at, event.payload, event.previous_hash, event.event_hash,
        )
        object.__setattr__(hostile, "_payload_reads", 0)
        account = PolymarketPaperAccountProjection("pm-paper", "USDC")

        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError, "exact LedgerEvent records"
        ):
            account.apply(hostile)

        self.assertEqual(object.__getattribute__(hostile, "_payload_reads"), 0)
        self.assertFalse(account.account_initialized)
        self.assertEqual(account.cash, Decimal("0"))


    def test_account_projection_rejects_hostile_scalar_subclasses_before_methods_run(self):
        class HostileString(str):
            def strip(self):
                raise AssertionError("hostile strip must not run")

            def upper(self):
                raise AssertionError("hostile upper must not run")

        class HostileInt(int):
            def __lt__(self, other):
                raise AssertionError("hostile comparison must not run")

        with self.assertRaisesRegex(ValueError, "account_id"):
            PolymarketPaperAccountProjection(HostileString("pm-paper"), "USDC")
        with self.assertRaisesRegex(ValueError, "account_currency"):
            PolymarketPaperAccountProjection("pm-paper", HostileString("USDC"))

        self.initialize()
        events = self.ledger.events()
        hostile_event = events[0]
        object.__setattr__(hostile_event, "sequence", HostileInt(1))
        projection = PolymarketPaperAccountProjection("pm-paper", "USDC")
        with self.assertRaisesRegex(PolymarketAccountIntegrityError, "positive integer"):
            projection.apply(hostile_event)
        self.assertFalse(projection.account_initialized)
        self.assertEqual(projection.cash, Decimal("0"))

    def test_account_projection_rejects_hostile_event_text_fields_before_hashing(self):
        class HostileString(str):
            def __str__(self):
                raise AssertionError("hostile string conversion must not run")

        event = self.add(
            "polymarket_paper_account_initialized",
            {"initial_capital": "100", "account_currency": "USDC"},
        )
        object.__setattr__(event, "event_type", HostileString(event.event_type))
        projection = PolymarketPaperAccountProjection("pm-paper", "USDC")
        with self.assertRaisesRegex(PolymarketAccountIntegrityError, "exact built-in strings"):
            projection.apply(event)
        self.assertFalse(projection.account_initialized)
        self.assertEqual(projection.cash, Decimal("0"))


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
                    "polymarket_paper_account_initialized",
                    {"initial_capital": "100", "account_currency": "USDC"},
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
                projection = PolymarketPaperAccountProjection("pm-paper", "USDC")
                with self.assertRaisesRegex(
                    PolymarketAccountIntegrityError, "ledger event cannot be integrity-validated"
                ):
                    projection.apply(event)
                self.assertFalse(projection.account_initialized)
                self.assertEqual(projection.cash, Decimal("0"))

    def test_financial_precision_uses_fixed_context_for_nonterminating_arithmetic(self):
        @financial_precision
        def one_third():
            return Decimal("1") / Decimal("3")

        with localcontext() as ambient:
            ambient.prec = 9
            ambient.rounding = ROUND_UP
            ambient.Emin = -99
            ambient.Emax = 99
            ambient.traps[Inexact] = True
            actual = one_third()
            self.assertEqual(ambient.prec, 9)
            self.assertEqual(ambient.rounding, ROUND_UP)
            self.assertEqual((ambient.Emin, ambient.Emax), (-99, 99))
            self.assertTrue(ambient.traps[Inexact])

        with localcontext(Context(
            prec=MAX_DECIMAL_ARITHMETIC_PRECISION,
            rounding=ROUND_HALF_EVEN,
        )):
            expected = Decimal("1") / Decimal("3")
        self.assertEqual(actual, expected)

    def test_supported_tiny_fill_debits_cash_below_the_default_decimal_ulp(self):
        self.initialize("1000")
        self.fill("buy", "1e-1000", "0.5")
        self.mark("0.5")

        with localcontext() as ambient:
            ambient.prec = 9
            ambient.rounding = ROUND_UP
            ambient.Emin = -99
            ambient.Emax = 99
            ambient.traps[Inexact] = True
            account = self.projection()
            self.assertEqual(ambient.prec, 9)
            self.assertEqual(ambient.rounding, ROUND_UP)
            self.assertEqual((ambient.Emin, ambient.Emax), (-99, 99))
            self.assertTrue(ambient.traps[Inexact])

        with localcontext() as exact:
            exact.prec = 4544
            debit = Decimal("1e-1000") * Decimal("0.5")
            expected_cash = Decimal("1000") - debit
            self.assertEqual(account.cash, expected_cash)
            self.assertNotEqual(account.cash, Decimal("1000"))
            self.assertEqual(account.positions["token-yes"].cost_basis, debit)
            self.assertEqual(account.market_value, debit)
            self.assertEqual(account.equity, Decimal("1000"))

        # Exercise public computed properties directly. Protecting apply() and
        # snapshot() alone does not isolate arithmetic performed by getters.
        with localcontext() as hostile:
            hostile.prec = 9
            hostile.rounding = ROUND_UP
            hostile.Emin = -99
            hostile.Emax = 99
            hostile.traps[Inexact] = True
            position = account.positions["token-yes"]
            self.assertEqual(position.cost_basis, debit)
            self.assertEqual(position.market_value, debit)
            self.assertEqual(position.unrealized_pnl, Decimal("0"))
            self.assertEqual(account.market_value, debit)
            self.assertEqual(account.unrealized_pnl, Decimal("0"))
            self.assertEqual(account.realized_pnl, Decimal("0"))
            self.assertEqual(account.fees, Decimal("0"))
            self.assertEqual(account.equity, Decimal("1000"))
            self.assertEqual(account.net_pnl, Decimal("0"))
            self.assertEqual(hostile.prec, 9)
            self.assertEqual(hostile.rounding, ROUND_UP)
            self.assertEqual((hostile.Emin, hostile.Emax), (-99, 99))
            self.assertTrue(hostile.traps[Inexact])

    def test_decimal_rejects_extreme_exponents_and_oversized_text(self):
        for value in ("1e999999999", "1e-999999999", "0e999999999"):
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    PolymarketAccountIntegrityError, "decimal exponent range"
                ):
                    _decimal(value, "amount")

        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError, "representation length"
        ):
            _decimal("1" * 129, "amount")

    def test_extreme_tiny_fill_is_rejected_before_underflow_can_erase_cost(self):
        self.initialize()
        self.fill("buy", "1e-999999999", "0.5")
        with self.assertRaisesRegex(
            PolymarketAccountIntegrityError, "decimal exponent range"
        ):
            self.projection()

    def test_decimal_and_required_text_reject_hostile_string_subclasses(self):
        class HostileString(str):
            def strip(self):
                raise AssertionError("hostile strip must not run")

            def __str__(self):
                raise AssertionError("hostile string conversion must not run")

        with self.assertRaisesRegex(PolymarketAccountIntegrityError, "exact decimal string"):
            _decimal(HostileString("100"), "capital")
        with self.assertRaisesRegex(PolymarketAccountIntegrityError, "non-empty string"):
            _required_text({"field": HostileString("value")}, "field")


    def test_shared_financial_context_ignores_ambient_rounding_traps_and_exponents(self):
        @financial_precision
        def one_third():
            return Decimal("1") / Decimal("3")

        with localcontext(Context(
            prec=MAX_DECIMAL_ARITHMETIC_PRECISION,
            rounding=ROUND_HALF_EVEN,
        )) as reference:
            expected = Decimal("1") / Decimal("3")

        with localcontext() as ambient:
            ambient.prec = 9
            ambient.rounding = ROUND_UP
            ambient.Emin = -99
            ambient.Emax = 99
            ambient.traps[Inexact] = True
            actual = one_third()
            self.assertEqual(ambient.prec, 9)
            self.assertEqual(ambient.rounding, ROUND_UP)
            self.assertEqual((ambient.Emin, ambient.Emax), (-99, 99))
            self.assertTrue(ambient.traps[Inexact])

        self.assertEqual(actual, expected)


    def test_full_exponent_span_preserves_tiny_debit_against_maximum_cash(self):
        from fractions import Fraction

        self.initialize("1e1000")
        self.fill("buy", "1e-1000", "1e-1000")
        self.mark("1e-1000")

        with localcontext() as ambient:
            ambient.prec = 9
            ambient.rounding = ROUND_UP
            ambient.Emin = -99
            ambient.Emax = 99
            ambient.traps[Inexact] = True
            account = self.projection()
            self.assertEqual(account.market_value, Decimal("1e-2000"))
            self.assertEqual(account.equity, Decimal("1e1000"))
            self.assertEqual(ambient.prec, 9)
            self.assertEqual(ambient.rounding, ROUND_UP)
            self.assertEqual((ambient.Emin, ambient.Emax), (-99, 99))
            self.assertTrue(ambient.traps[Inexact])

        self.assertNotEqual(account.cash, Decimal("1e1000"))
        self.assertEqual(
            Fraction(Decimal("1e1000")) - Fraction(account.cash),
            Fraction(Decimal("1e-2000")),
        )
        self.assertEqual(
            account.positions["token-yes"].cost_basis,
            Decimal("1e-2000"),
        )

if __name__ == "__main__":
    unittest.main()
