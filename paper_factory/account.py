"""Deterministic single-currency linear-derivative paper-account projection.

This projection is intentionally NOT a spot-accounting engine and does not
perform FX conversion. It models linear derivatives where opening notional
changes exposure but does not exchange principal cash; realized P&L, fees and
funding affect cash. Other product types require separately validated models.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from .ledger import AppendOnlyLedger, LedgerEvent
from .decimal_safety import financial_precision, is_supported_decimal


class AccountIntegrityError(RuntimeError):
    """Raised when ledger events cannot safely produce an account state."""


_ZERO = Decimal("0")
_ONE = Decimal("1")


def _decimal(value: object, field_name: str, *, must_be_positive: bool = False) -> Decimal:
    if type(value) is not str:
        raise AccountIntegrityError(f"{field_name} must be a decimal string")
    try:
        parsed = Decimal(value)
    except InvalidOperation as exc:
        raise AccountIntegrityError(f"{field_name} is not a valid decimal") from exc
    if not parsed.is_finite():
        raise AccountIntegrityError(f"{field_name} must be finite")
    if not is_supported_decimal(parsed):
        raise AccountIntegrityError(
            f"{field_name} exceeds supported Decimal resource bounds"
        )
    if must_be_positive and parsed <= _ZERO:
        raise AccountIntegrityError(f"{field_name} must be greater than zero")
    return parsed


def _required_text(payload: dict, key: str) -> str:
    value = payload.get(key)
    if type(value) is not str or not value.strip():
        raise AccountIntegrityError(f"{key} must be a non-empty string")
    return value


@dataclass(slots=True)
class Position:
    instrument: str
    signed_quantity: Decimal = _ZERO
    average_entry_price: Decimal = _ZERO
    mark_price: Decimal | None = None
    multiplier: Decimal = _ONE
    quote_currency: str = ""
    realized_pnl: Decimal = _ZERO
    fees: Decimal = _ZERO
    funding: Decimal = _ZERO

    @property
    @financial_precision
    def unrealized_pnl(self) -> Decimal:
        if self.signed_quantity == _ZERO:
            return _ZERO
        if self.mark_price is None:
            raise AccountIntegrityError(
                f"cannot value unrealized P&L for unmarked position: {self.instrument}"
            )
        return self.signed_quantity * (self.mark_price - self.average_entry_price) * self.multiplier

    @property
    @financial_precision
    def marked_notional(self) -> Decimal:
        if self.signed_quantity == _ZERO:
            return _ZERO
        if self.mark_price is None:
            raise AccountIntegrityError(
                f"cannot value notional for unmarked position: {self.instrument}"
            )
        return self.signed_quantity * self.mark_price * self.multiplier

    @property
    @financial_precision
    def gross_notional(self) -> Decimal:
        return abs(self.marked_notional)


@dataclass(slots=True)
class PaperAccountProjection:
    """Replay validated ledger events into a linear-derivative account state.

    Supported event types:
      * paper_account_initialized: {"initial_capital": decimal string,
        "account_currency": str}
      * paper_capital_movement: {"amount": signed decimal string}
      * paper_fill: instrument, side, quantity, price, fee, multiplier,
        quote_currency
      * funding_payment: {"instrument": str, "amount": signed decimal string}
      * mark_price: instrument, price, multiplier, quote_currency

    All instrument quote currencies must equal the account currency. Fill
    events represent linear derivative exposure, not spot asset purchases.
    Verify the ledger hash chain before constructing this projection.
    """

    account_id: str
    account_currency: str
    cash: Decimal = _ZERO
    initial_capital: Decimal = _ZERO
    account_initialized: bool = False
    positions: dict[str, Position] = field(default_factory=dict)
    _last_sequence: int = field(default=0, init=False, repr=False)
    _last_event_hash: str = field(default="0" * 64, init=False, repr=False)
    _processed_events: int = field(default=0, init=False, repr=False)

    def __post_init__(self) -> None:
        if type(self.account_id) is not str or not self.account_id.strip():
            raise ValueError("account_id must be a non-empty string")
        if type(self.account_currency) is not str or not self.account_currency.strip():
            raise ValueError("account_currency must be a non-empty string")
        self.account_currency = self.account_currency.upper()

    @classmethod
    def from_ledger(
        cls, account_id: str, account_currency: str, ledger: AppendOnlyLedger
    ) -> "PaperAccountProjection":
        """Verify the complete ledger chain before replaying one account."""
        if type(ledger) is not AppendOnlyLedger:
            raise AccountIntegrityError(
                "account replay requires an exact AppendOnlyLedger"
            )
        with ledger.verified_event_stream(account_id) as (events, final_sequence, final_hash):
            projection = cls(account_id=account_id, account_currency=account_currency)
            for event in events:
                projection._apply_verified_event(event)
            projection._last_sequence = final_sequence
            projection._last_event_hash = final_hash
            return projection

    def _currency(self, payload: dict) -> str:
        currency = _required_text(payload, "quote_currency").upper()
        if currency != self.account_currency:
            raise AccountIntegrityError(
                f"unsupported currency conversion: {currency} != {self.account_currency}"
            )
        return currency

    @staticmethod
    def _snapshot_verified_event(event: LedgerEvent) -> tuple:
        """Verify and detach every event field before applying accounting effects.

        LedgerEvent is frozen, but its payload graph is mutable. Hashing that
        graph and then applying the caller-owned dictionary leaves a check/use
        race in which the projected values need not be the values whose digest
        was verified. Read the defining slot descriptors and apply a detached
        parse of the canonical JSON that was actually hashed.
        """
        if type(event) is not LedgerEvent:
            raise AccountIntegrityError("account projection requires exact LedgerEvent records")
        try:
            # Bypass instance attribute dispatch after the exact-type guard.
            sequence = LedgerEvent.sequence.__get__(event, LedgerEvent)
            event_id = LedgerEvent.event_id.__get__(event, LedgerEvent)
            account_id = LedgerEvent.account_id.__get__(event, LedgerEvent)
            event_type = LedgerEvent.event_type.__get__(event, LedgerEvent)
            occurred_at = LedgerEvent.occurred_at.__get__(event, LedgerEvent)
            payload = LedgerEvent.payload.__get__(event, LedgerEvent)
            previous_hash = LedgerEvent.previous_hash.__get__(event, LedgerEvent)
            event_hash = LedgerEvent.event_hash.__get__(event, LedgerEvent)
            # A compatible __class__ replacement can race the initial guard.
            # Slot reads above avoid hostile attribute dispatch; reject the
            # changed runtime type before accepting the captured event.
            if type(event) is not LedgerEvent:
                raise AccountIntegrityError(
                    "ledger event runtime class changed during integrity validation"
                )
            if type(sequence) is not int or sequence < 1:
                raise AccountIntegrityError("ledger event sequence must be a positive integer")
            for field_name, value in (
                ("event_id", event_id),
                ("account_id", account_id),
                ("event_type", event_type),
                ("occurred_at", occurred_at),
                ("previous_hash", previous_hash),
                ("event_hash", event_hash),
            ):
                if type(value) is not str:
                    raise ValueError(f"ledger event {field_name} must be an exact string")
            AppendOnlyLedger._validate_event_metadata(
                event_id, account_id, event_type, occurred_at
            )
            payload_json = AppendOnlyLedger._canonical_payload(payload)
            # This detached exact-built-in graph, not event.payload, is the
            # object subsequently consumed by the projection.
            verified_payload = json.loads(payload_json)
            expected_hash = AppendOnlyLedger._hash_event(
                sequence,
                event_id,
                account_id,
                event_type,
                occurred_at,
                payload_json,
                previous_hash,
            )
        except (AttributeError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise AccountIntegrityError(
                "ledger event cannot be integrity-validated"
            ) from exc
        if expected_hash != event_hash:
            raise AccountIntegrityError("ledger event digest mismatch")
        return (
            sequence, event_id, account_id, event_type, occurred_at,
            verified_payload, previous_hash, event_hash,
        )

    @staticmethod
    def _verify_event_digest(event: LedgerEvent) -> None:
        """Compatibility validator for callers that need validation only."""
        PaperAccountProjection._snapshot_verified_event(event)

    def apply(self, event: LedgerEvent) -> None:
        """Apply one event while enforcing global sequence and hash continuity."""
        self._apply(event, chain_verified=False)

    def _apply_verified_event(self, event: LedgerEvent) -> None:
        """Apply a row from the ledger's already-verified account-filtered stream."""
        self._apply(event, chain_verified=True)

    @financial_precision
    def _apply(self, event: LedgerEvent, *, chain_verified: bool) -> None:
        (
            sequence, _event_id, account_id, event_type, _occurred_at,
            payload, previous_hash, event_hash,
        ) = self._snapshot_verified_event(event)
        if not chain_verified:
            if sequence != self._last_sequence + 1:
                raise AccountIntegrityError(
                    "ledger events must form a contiguous global sequence"
                )
            if previous_hash != self._last_event_hash:
                raise AccountIntegrityError("ledger event hash chain mismatch")
            if account_id != self.account_id:
                self._last_sequence = sequence
                self._last_event_hash = event_hash
                return
        elif account_id != self.account_id:
            raise AccountIntegrityError(
                "verified account stream returned an invalid account event"
            )

        if event_type == "paper_account_initialized":
            if self.account_initialized:
                raise AccountIntegrityError("paper account may be initialized only once")
            currency = _required_text(payload, "account_currency").upper()
            if currency != self.account_currency:
                raise AccountIntegrityError("initial account currency does not match configured currency")
            initial_capital = _decimal(
                payload.get("initial_capital"), "initial_capital", must_be_positive=True
            )
            if self.cash != _ZERO or self.positions:
                raise AccountIntegrityError("account initialization must precede all accounting events")
            self.initial_capital = initial_capital
            self.cash = initial_capital
            self.account_initialized = True

        elif event_type == "paper_capital_movement":
            self._require_initialized()
            amount = _decimal(payload.get("amount"), "amount")
            if amount == _ZERO:
                raise AccountIntegrityError("capital movement cannot be zero")
            if self.cash + amount < _ZERO:
                raise AccountIntegrityError("capital withdrawal would make cash negative")
            self.cash += amount

        elif event_type == "paper_fill":
            self._require_initialized()
            instrument = _required_text(payload, "instrument")
            side = _required_text(payload, "side").lower()
            if side not in ("buy", "sell"):
                raise AccountIntegrityError("side must be 'buy' or 'sell'")
            quantity = _decimal(payload.get("quantity"), "quantity", must_be_positive=True)
            price = _decimal(payload.get("price"), "price", must_be_positive=True)
            fee = _decimal(payload.get("fee"), "fee")
            if fee < _ZERO:
                raise AccountIntegrityError("fee cannot be negative")
            multiplier = _decimal(payload.get("multiplier"), "multiplier", must_be_positive=True)
            currency = self._currency(payload)

            position = self.positions.get(instrument)
            if position is None:
                position = Position(
                    instrument=instrument,
                    multiplier=multiplier,
                    quote_currency=currency,
                )
                self.positions[instrument] = position
            elif position.multiplier != multiplier or position.quote_currency != currency:
                raise AccountIntegrityError("instrument multiplier or currency changed without migration")

            trade_signed_quantity = quantity if side == "buy" else -quantity
            old_quantity = position.signed_quantity
            if old_quantity == _ZERO or (old_quantity > _ZERO) == (trade_signed_quantity > _ZERO):
                new_abs = abs(old_quantity) + quantity
                position.average_entry_price = (
                    (abs(old_quantity) * position.average_entry_price + quantity * price) / new_abs
                )
                position.signed_quantity = old_quantity + trade_signed_quantity
            else:
                closing_quantity = min(abs(old_quantity), quantity)
                direction = _ONE if old_quantity > _ZERO else -_ONE
                realized = (
                    closing_quantity * (price - position.average_entry_price) * direction * multiplier
                )
                position.realized_pnl += realized
                self.cash += realized
                remaining_old = abs(old_quantity) - closing_quantity
                remaining_trade = quantity - closing_quantity
                if remaining_old > _ZERO:
                    position.signed_quantity = direction * remaining_old
                elif remaining_trade > _ZERO:
                    new_direction = _ONE if trade_signed_quantity > _ZERO else -_ONE
                    position.signed_quantity = new_direction * remaining_trade
                    position.average_entry_price = price
                else:
                    position.signed_quantity = _ZERO
                    position.average_entry_price = _ZERO

            position.fees += fee
            self.cash -= fee
            # A fill changes exposure. Require a later mark event before this
            # position contributes to equity or exposure snapshots; never carry
            # a pre-fill mark across a close/reopen or position-size change.
            position.mark_price = None

        elif event_type == "funding_payment":
            self._require_initialized()
            instrument = _required_text(payload, "instrument")
            amount = _decimal(payload.get("amount"), "amount")
            position = self.positions.get(instrument)
            if position is None or position.signed_quantity == _ZERO:
                raise AccountIntegrityError("funding event references no open position")
            position.funding += amount
            self.cash += amount

        elif event_type == "mark_price":
            instrument = _required_text(payload, "instrument")
            price = _decimal(payload.get("price"), "price", must_be_positive=True)
            multiplier = _decimal(payload.get("multiplier"), "multiplier", must_be_positive=True)
            currency = self._currency(payload)
            position = self.positions.get(instrument)
            if position is not None:
                if position.multiplier != multiplier or position.quote_currency != currency:
                    raise AccountIntegrityError("mark metadata does not match the position")
                position.mark_price = price

        else:
            raise AccountIntegrityError(f"unsupported account event type: {event_type}")

        if not chain_verified:
            self._last_sequence = sequence
            self._last_event_hash = event_hash
        self._processed_events += 1

    def _require_initialized(self) -> None:
        if not self.account_initialized:
            raise AccountIntegrityError("paper account must be explicitly initialized before accounting activity")

    @property
    def unpriced_positions(self) -> tuple[str, ...]:
        return tuple(sorted(
            instrument
            for instrument, position in self.positions.items()
            if position.signed_quantity != _ZERO and position.mark_price is None
        ))

    @property
    def mark_coverage_complete(self) -> bool:
        return not self.unpriced_positions

    @property
    @financial_precision
    def unrealized_pnl(self) -> Decimal:
        if not self.mark_coverage_complete:
            raise AccountIntegrityError(
                "cannot calculate account unrealized P&L without marks for: "
                + ", ".join(self.unpriced_positions)
            )
        return sum((position.unrealized_pnl for position in self.positions.values()), _ZERO)

    @property
    @financial_precision
    def realized_pnl(self) -> Decimal:
        return sum((position.realized_pnl for position in self.positions.values()), _ZERO)

    @property
    @financial_precision
    def fees(self) -> Decimal:
        return sum((position.fees for position in self.positions.values()), _ZERO)

    @property
    @financial_precision
    def funding(self) -> Decimal:
        return sum((position.funding for position in self.positions.values()), _ZERO)

    @property
    @financial_precision
    def equity(self) -> Decimal:
        return self.cash + self.unrealized_pnl

    @property
    @financial_precision
    def gross_notional(self) -> Decimal:
        if not self.mark_coverage_complete:
            raise AccountIntegrityError(
                "cannot calculate gross exposure without marks for: "
                + ", ".join(self.unpriced_positions)
            )
        return sum((position.gross_notional for position in self.positions.values()), _ZERO)

    @property
    @financial_precision
    def net_notional(self) -> Decimal:
        if not self.mark_coverage_complete:
            raise AccountIntegrityError(
                "cannot calculate net exposure without marks for: "
                + ", ".join(self.unpriced_positions)
            )
        return sum((position.marked_notional for position in self.positions.values()), _ZERO)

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
            "funding": str(self.funding),
            "equity": str(self.equity) if marks_complete else None,
            "gross_notional": str(self.gross_notional) if marks_complete else None,
            "net_notional": str(self.net_notional) if marks_complete else None,
            "mark_coverage_complete": marks_complete,
            "unpriced_positions": list(self.unpriced_positions),
            "processed_events": self._processed_events,
            "positions": {
                instrument: {
                    "signed_quantity": str(position.signed_quantity),
                    "average_entry_price": str(position.average_entry_price),
                    "mark_price": None if position.mark_price is None else str(position.mark_price),
                    "realized_pnl": str(position.realized_pnl),
                    "unrealized_pnl": None if position.mark_price is None else str(position.unrealized_pnl),
                    "fees": str(position.fees),
                    "funding": str(position.funding),
                }
                for instrument, position in sorted(self.positions.items())
                if position.signed_quantity != _ZERO
            },
        }
