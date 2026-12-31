"""Deterministic cash and outcome-token accounting for Polymarket paper simulation.

This projection is deliberately separate from the linear-derivatives account.
It models long-only contingent outcome-token inventory, collateral cash, fees,
conservative marks supplied by a separately validated market-data layer, and
binary resolution settlement. It does not submit orders or establish that a
market-data mark is fresh, executable, or sufficiently deep.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Iterable

from .decimal_safety import financial_precision
from .ledger import AppendOnlyLedger, LedgerEvent


class PolymarketAccountIntegrityError(RuntimeError):
    """Raised when events cannot safely produce a Polymarket paper account."""


_ZERO = Decimal("0")
_ONE = Decimal("1")
_MARK_BASES = {"best_bid", "midpoint", "last_trade"}


# Bound untrusted ledger decimal text and exponent range before arithmetic.
# The ±1000 adjusted-exponent envelope is deliberately much wider than any
# plausible paper-account amount while keeping products far inside Decimal's
# default context range (including the product of two smallest accepted values).
_MAX_DECIMAL_TEXT_LENGTH = 128
_MAX_DECIMAL_EXPONENT = 1000


def _decimal(value: object, field_name: str) -> Decimal:
    if type(value) is not str:
        raise PolymarketAccountIntegrityError(
            f"{field_name} must be an exact decimal string"
        )
    if len(value) > _MAX_DECIMAL_TEXT_LENGTH:
        raise PolymarketAccountIntegrityError(
            f"{field_name} exceeds the supported decimal representation length"
        )
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise PolymarketAccountIntegrityError(
            f"{field_name} is not a valid decimal"
        ) from exc
    if not parsed.is_finite():
        raise PolymarketAccountIntegrityError(f"{field_name} must be finite")
    exponent = parsed.as_tuple().exponent
    if (
        type(exponent) is not int
        or abs(exponent) > _MAX_DECIMAL_EXPONENT
        or (
            not parsed.is_zero()
            and abs(parsed.adjusted()) > _MAX_DECIMAL_EXPONENT
        )
    ):
        raise PolymarketAccountIntegrityError(
            f"{field_name} is outside the supported decimal exponent range"
        )
    return parsed


def _required_text(payload: dict, key: str) -> str:
    value = payload.get(key)
    if type(value) is not str or not value.strip():
        raise PolymarketAccountIntegrityError(
            f"{key} must be a non-empty string"
        )
    return value.strip()


def _positive(value: Decimal, field_name: str) -> Decimal:
    if value <= _ZERO:
        raise PolymarketAccountIntegrityError(
            f"{field_name} must be greater than zero"
        )
    return value


def _token_price(value: Decimal, field_name: str) -> Decimal:
    if value < _ZERO or value > _ONE:
        raise PolymarketAccountIntegrityError(
            f"{field_name} must be between zero and one inclusive"
        )
    return value


@dataclass(slots=True)
class OutcomeTokenPosition:
    market_id: str
    token_id: str
    outcome: str
    quantity: Decimal = _ZERO
    average_entry_price: Decimal = _ZERO
    mark_price: Decimal | None = None
    mark_basis: str | None = None
    realized_pnl: Decimal = _ZERO
    fees: Decimal = _ZERO
    settled_quantity: Decimal = _ZERO
    settlement_payout: Decimal | None = None
    resolution_id: str | None = None

    @property
    @financial_precision
    def cost_basis -> Decimal:
        return self.quantity * self.average_entry_price

    @property
    @financial_precision
    def market_value -> Decimal:
        if self.quantity == _ZERO:
            return _ZERO
        if self.mark_price is None:
            raise PolymarketAccountIntegrityError(
                f"cannot value unmarked outcome token: {self.token_id}"
            )
        return self.quantity * self.mark_price

    @property
    @financial_precision
    def unrealized_pnl -> Decimal:
        if self.quantity == _ZERO:
            return _ZERO
        if self.mark_price is None:
            raise PolymarketAccountIntegrityError(
                f"cannot calculate unrealized P&L for unmarked token: {self.token_id}"
            )
        return self.quantity * (self.mark_price - self.average_entry_price)


@dataclass(slots=True)
class PolymarketPaperAccountProjection:
    """Replay Polymarket-specific paper events into cash and token inventory.

    Supported events:
      * polymarket_paper_account_initialized:
        {"initial_capital": decimal string, "account_currency": str}
      * polymarket_token_fill:
        market_id, token_id, outcome, side (buy/sell), quantity, price, fee,
        fee_currency. Buys debit cash; sells are limited to existing inventory.
      * polymarket_token_mark:
        market_id, token_id, outcome, mark_price, mark_basis.
      * polymarket_token_settlement:
        market_id, token_id, outcome, resolution_id, payout_per_token (0 or 1).

    A fill's fee is an explicit simulated collateral-currency amount. Prices
    and resolution payouts are bounded to [0, 1]. No leverage, borrowing,
    short inventory, FX conversion, or derivative mechanics are supported.

    Marks are inputs, not evidence of liquidity. The caller must validate
    market status, timestamps, order-book depth and valuation methodology
    before using them. A best-bid mark is more conservative for a long token
    than midpoint or last trade, but even a best bid does not prove that the
    full position can be liquidated at that price.
    """

    account_id: str
    account_currency: str
    cash: Decimal = _ZERO
    initial_capital: Decimal = _ZERO
    account_initialized: bool = False
    positions: dict[str, OutcomeTokenPosition] = field(default_factory=dict)
    processed_sequences: list[int] = field(default_factory=list)
    _last_sequence: int = field(default=0, init=False, repr=False)
    _last_event_hash: str = field(default="0" * 64, init=False, repr=False)
    _token_identity: dict[str, tuple[str, str]] = field(default_factory=dict)
    _outcome_token: dict[tuple[str, str], str] = field(default_factory=dict)
    _resolved_tokens: set[str] = field(default_factory=set)

    def __post_init__(self) -> None:
        if type(self.account_id) is not str or not self.account_id.strip():
            raise ValueError("account_id must be a non-empty string")
        if (
            type(self.account_currency) is not str
            or not self.account_currency.strip()
        ):
            raise ValueError("account_currency must be a non-empty string")
        self.account_currency = self.account_currency.upper()

    @classmethod
    def from_events(
        cls,
        account_id: str,
        account_currency: str,
        events: Iterable[LedgerEvent],
        *,
        expected_final_sequence: int,
        expected_final_hash: str,
    ) -> "PolymarketPaperAccountProjection":
        """Replay and verify the complete global ledger stream.

        The terminal sequence/hash anchor is required because a valid prefix
        is otherwise indistinguishable from a complete stream. Callers must
        obtain that anchor independently from trusted ledger metadata, not
        derive it from the supplied iterable; this check proves consistency
        with the anchor, not the anchor's authenticity. Account-filtered event
        lists are insufficient because their sequence numbers and predecessor
        hashes may contain gaps caused by other accounts.
        """
        if (
            type(expected_final_sequence) is not int
            or expected_final_sequence < 0
        ):
            raise PolymarketAccountIntegrityError(
                "expected final ledger sequence must be a non-negative integer"
            )
        if (
            type(expected_final_hash) is not str
            or len(expected_final_hash) != 64
            or any(character not in "0123456789abcdef" for character in expected_final_hash)
        ):
            raise PolymarketAccountIntegrityError(
                "expected final ledger hash must be a lowercase SHA-256 digest"
            )
        projection = cls(account_id=account_id, account_currency=account_currency)
        for event in events:
            projection.apply(event)
        if (
            projection._last_sequence != expected_final_sequence
            or projection._last_event_hash != expected_final_hash
        ):
            raise PolymarketAccountIntegrityError(
                "ledger stream is truncated or does not match its terminal anchor: "
                f"expected sequence {expected_final_sequence}, "
                f"found {projection._last_sequence}"
            )
        return projection

    @classmethod
    def from_ledger(
        cls,
        account_id: str,
        account_currency: str,
        ledger,
    ) -> "PolymarketPaperAccountProjection":
        """Verify the entire hash chain before replaying this account."""
        ledger.verify_integrity()
        events = ledger.events()
        final_event = events[-1] if events else None
        return cls.from_events(
            account_id,
            account_currency,
            events,
            expected_final_sequence=final_event.sequence if final_event else 0,
            expected_final_hash=final_event.event_hash if final_event else "0" * 64,
        )

    def _require_initialized(self) -> None:
        if not self.account_initialized:
            raise PolymarketAccountIntegrityError(
                "paper account must be explicitly initialized before accounting activity"
            )

    def _check_identity(
        self, market_id: str, token_id: str, outcome: str
    ) -> None:
        identity = (market_id, outcome)
        prior_identity = self._token_identity.get(token_id)
        if prior_identity is not None and prior_identity != identity:
            raise PolymarketAccountIntegrityError(
                f"token_id {token_id} was reused for a different market or outcome"
            )
        prior_token = self._outcome_token.get(identity)
        if prior_token is not None and prior_token != token_id:
            raise PolymarketAccountIntegrityError(
                f"market/outcome mapping changed token identity: {market_id}/{outcome}"
            )

    def _record_identity(
        self, market_id: str, token_id: str, outcome: str
    ) -> None:
        self._token_identity[token_id] = (market_id, outcome)
        self._outcome_token[(market_id, outcome)] = token_id

    @staticmethod
    def _verify_event_digest(event: LedgerEvent) -> None:
        """Reject caller-mutated or malformed event snapshots before projection."""
        if type(event) is not LedgerEvent:
            raise PolymarketAccountIntegrityError(
                "Polymarket account projection requires exact LedgerEvent records"
            )
        if (
            type(event.sequence) is not int
            or event.sequence < 1
        ):
            raise PolymarketAccountIntegrityError(
                "ledger event sequence must be a positive integer"
            )
        if any(type(value) is not str for value in (
            event.event_id, event.account_id, event.event_type,
            event.occurred_at, event.previous_hash, event.event_hash,
        )):
            raise PolymarketAccountIntegrityError(
                "ledger event text fields must be exact built-in strings"
            )
        try:
            payload_json = AppendOnlyLedger._canonical_payload(event.payload)
            expected_hash = AppendOnlyLedger._hash_event(
                event.sequence,
                event.event_id,
                event.account_id,
                event.event_type,
                event.occurred_at,
                payload_json,
                event.previous_hash,
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise PolymarketAccountIntegrityError(
                "ledger event cannot be integrity-validated"
            ) from exc
        if expected_hash != event.event_hash:
            raise PolymarketAccountIntegrityError("ledger event digest mismatch")

    @financial_precision
    def apply(self, event: LedgerEvent) -> None:
        self._verify_event_digest(event)
        expected_sequence = self._last_sequence + 1
        if event.sequence != expected_sequence:
            raise PolymarketAccountIntegrityError(
                f"ledger sequence discontinuity: expected {expected_sequence}, "
                f"found {event.sequence}"
            )
        if event.previous_hash != self._last_event_hash:
            raise PolymarketAccountIntegrityError(
                f"ledger previous hash mismatch at sequence {event.sequence}"
            )
        if event.account_id != self.account_id:
            self._last_sequence = event.sequence
            self._last_event_hash = event.event_hash
            return
        payload = event.payload
        if type(payload) is not dict:
            raise PolymarketAccountIntegrityError(
                "ledger event payload must be an object"
            )

        if event.event_type == "polymarket_paper_account_initialized":
            if self.account_initialized:
                raise PolymarketAccountIntegrityError(
                    "paper account may be initialized only once"
                )
            currency = _required_text(payload, "account_currency").upper()
            if currency != self.account_currency:
                raise PolymarketAccountIntegrityError(
                    "initial account currency does not match configured currency"
                )
            capital = _positive(
                _decimal(payload.get("initial_capital"), "initial_capital"),
                "initial_capital",
            )
            if self.cash != _ZERO or self.positions:
                raise PolymarketAccountIntegrityError(
                    "account initialization must precede all accounting events"
                )
            self.initial_capital = capital
            self.cash = capital
            self.account_initialized = True

        elif event.event_type == "polymarket_token_fill":
            self._require_initialized()
            market_id = _required_text(payload, "market_id")
            token_id = _required_text(payload, "token_id")
            outcome = _required_text(payload, "outcome")
            side = _required_text(payload, "side").lower()
            if side not in {"buy", "sell"}:
                raise PolymarketAccountIntegrityError(
                    "side must be 'buy' or 'sell'"
                )
            quantity = _positive(
                _decimal(payload.get("quantity"), "quantity"), "quantity"
            )
            price = _token_price(
                _decimal(payload.get("price"), "price"), "price"
            )
            fee = _decimal(payload.get("fee"), "fee")
            if fee < _ZERO:
                raise PolymarketAccountIntegrityError("fee cannot be negative")
            fee_currency = _required_text(payload, "fee_currency").upper()
            if fee_currency != self.account_currency:
                raise PolymarketAccountIntegrityError(
                    "fee currency does not match account collateral currency"
                )
            self._check_identity(market_id, token_id, outcome)
            if token_id in self._resolved_tokens:
                raise PolymarketAccountIntegrityError(
                    "cannot trade an outcome token after its settlement"
                )

            position = self.positions.get(token_id)
            if position is not None and (
                position.market_id != market_id or position.outcome != outcome
            ):
                raise PolymarketAccountIntegrityError(
                    "fill identity does not match the existing token position"
                )

            if side == "buy":
                total_debit = quantity * price + fee
                if self.cash < total_debit:
                    raise PolymarketAccountIntegrityError(
                        "buy fill exceeds available paper cash"
                    )
                if position is None:
                    position = OutcomeTokenPosition(
                        market_id=market_id,
                        token_id=token_id,
                        outcome=outcome,
                    )
                    self.positions[token_id] = position
                new_quantity = position.quantity + quantity
                old_cost = position.quantity * position.average_entry_price
                position.average_entry_price = (
                    old_cost + quantity * price
                ) / new_quantity
                position.quantity = new_quantity
                self.cash -= total_debit

            else:
                if position is None or position.quantity < quantity:
                    raise PolymarketAccountIntegrityError(
                        "sell fill exceeds the available long token inventory; shorting is disabled"
                    )
                new_cash = self.cash + quantity * price - fee
                if new_cash < _ZERO:
                    raise PolymarketAccountIntegrityError(
                        "sell fee would make paper cash negative"
                    )
                position.realized_pnl += (
                    quantity * (price - position.average_entry_price)
                )
                position.quantity -= quantity
                self.cash = new_cash
                if position.quantity == _ZERO:
                    position.average_entry_price = _ZERO

            position.fees += fee
            # A trade changes inventory; never carry a mark across a fill.
            position.mark_price = None
            position.mark_basis = None
            self._record_identity(market_id, token_id, outcome)

        elif event.event_type == "polymarket_token_mark":
            self._require_initialized()
            market_id = _required_text(payload, "market_id")
            token_id = _required_text(payload, "token_id")
            outcome = _required_text(payload, "outcome")
            mark_price = _token_price(
                _decimal(payload.get("mark_price"), "mark_price"),
                "mark_price",
            )
            mark_basis = _required_text(payload, "mark_basis").lower()
            if mark_basis not in _MARK_BASES:
                raise PolymarketAccountIntegrityError(
                    "mark_basis must be best_bid, midpoint, or last_trade"
                )
            self._check_identity(market_id, token_id, outcome)
            position = self.positions.get(token_id)
            if position is None or position.quantity <= _ZERO:
                raise PolymarketAccountIntegrityError(
                    "mark references no open outcome-token inventory"
                )
            if token_id in self._resolved_tokens:
                raise PolymarketAccountIntegrityError(
                    "cannot mark an outcome token after its settlement"
                )
            self._record_identity(market_id, token_id, outcome)
            position.mark_price = mark_price
            position.mark_basis = mark_basis

        elif event.event_type == "polymarket_token_settlement":
            self._require_initialized()
            market_id = _required_text(payload, "market_id")
            token_id = _required_text(payload, "token_id")
            outcome = _required_text(payload, "outcome")
            resolution_id = _required_text(payload, "resolution_id")
            payout = _token_price(
                _decimal(payload.get("payout_per_token"), "payout_per_token"),
                "payout_per_token",
            )
            if payout not in {_ZERO, _ONE}:
                raise PolymarketAccountIntegrityError(
                    "resolved outcome-token payout must be exactly zero or one"
                )
            self._check_identity(market_id, token_id, outcome)
            position = self.positions.get(token_id)
            if position is None or position.quantity <= _ZERO:
                raise PolymarketAccountIntegrityError(
                    "settlement references no open outcome-token inventory"
                )
            if token_id in self._resolved_tokens:
                raise PolymarketAccountIntegrityError(
                    "outcome token has already been settled"
                )
            settled_quantity = position.quantity
            self.cash += settled_quantity * payout
            position.realized_pnl += (
                settled_quantity * (payout - position.average_entry_price)
            )
            position.settled_quantity += settled_quantity
            position.settlement_payout = payout
            position.resolution_id = resolution_id
            position.quantity = _ZERO
            position.average_entry_price = _ZERO
            position.mark_price = None
            position.mark_basis = None
            self._record_identity(market_id, token_id, outcome)
            self._resolved_tokens.add(token_id)

        else:
            raise PolymarketAccountIntegrityError(
                f"unsupported Polymarket account event type: {event.event_type}"
            )

        self.processed_sequences.append(event.sequence)
        self._last_sequence = event.sequence
        self._last_event_hash = event.event_hash

    @property
    def unmarked_tokens(self) -> tuple[str, ...]:
        return tuple(sorted(
            token_id
            for token_id, position in self.positions.items()
            if position.quantity > _ZERO and position.mark_price is None
        ))

    @property
    def mark_coverage_complete(self) -> bool:
        return not self.unmarked_tokens

    @property
    @financial_precision
    def market_value -> Decimal:
        if not self.mark_coverage_complete:
            raise PolymarketAccountIntegrityError(
                "cannot value token inventory without marks for: "
                + ", ".join(self.unmarked_tokens)
            )
        return sum(
            (position.market_value for position in self.positions.values()),
            _ZERO,
        )

    @property
    @financial_precision
    def unrealized_pnl -> Decimal:
        if not self.mark_coverage_complete:
            raise PolymarketAccountIntegrityError(
                "cannot calculate unrealized P&L without marks for: "
                + ", ".join(self.unmarked_tokens)
            )
        return sum(
            (position.unrealized_pnl for position in self.positions.values()),
            _ZERO,
        )

    @property
    @financial_precision
    def realized_pnl -> Decimal:
        return sum(
            (position.realized_pnl for position in self.positions.values()),
            _ZERO,
        )

    @property
    @financial_precision
    def fees -> Decimal:
        return sum(
            (position.fees for position in self.positions.values()),
            _ZERO,
        )

    @property
    @financial_precision
    def equity -> Decimal:
        return self.cash + self.market_value

    @property
    @financial_precision
    def net_pnl -> Decimal:
        """Net account P&L after all fees; requires complete marks."""
        return self.equity - self.initial_capital

    @financial_precision
    def snapshot(self) -> dict[str, str | int | bool | None | dict | list]:
        marks_complete = self.mark_coverage_complete
        return {
            "account_id": self.account_id,
            "account_currency": self.account_currency,
            "account_initialized": self.account_initialized,
            "initial_capital": str(self.initial_capital),
            "cash": str(self.cash),
            "realized_pnl": str(self.realized_pnl),
            "unrealized_pnl": str(self.unrealized_pnl) if marks_complete else None,
            "fees": str(self.fees),
            "market_value": str(self.market_value) if marks_complete else None,
            "equity": str(self.equity) if marks_complete else None,
            "net_pnl": str(self.net_pnl) if marks_complete else None,
            "mark_coverage_complete": marks_complete,
            "unmarked_tokens": list(self.unmarked_tokens),
            "processed_events": len(self.processed_sequences),
            "positions": {
                token_id: {
                    "market_id": position.market_id,
                    "outcome": position.outcome,
                    "quantity": str(position.quantity),
                    "average_entry_price": str(position.average_entry_price),
                    "cost_basis": str(position.cost_basis),
                    "mark_price": (
                        None if position.mark_price is None else str(position.mark_price)
                    ),
                    "mark_basis": position.mark_basis,
                    "market_value": (
                        str(position.market_value)
                        if position.mark_price is not None else None
                    ),
                    "unrealized_pnl": (
                        str(position.unrealized_pnl)
                        if position.mark_price is not None else None
                    ),
                    "realized_pnl": str(position.realized_pnl),
                    "fees": str(position.fees),
                    "settled_quantity": str(position.settled_quantity),
                    "settlement_payout": (
                        None if position.settlement_payout is None
                        else str(position.settlement_payout)
                    ),
                    "resolution_id": position.resolution_id,
                }
                for token_id, position in sorted(self.positions.items())
            },
        }
