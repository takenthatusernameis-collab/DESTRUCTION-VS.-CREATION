"""Public-read-only Polymarket CLOB order-book acquisition and validation.

This module reads the official public GET /book endpoint only. It never
constructs, signs, or submits orders. A validated book is an observation,
not a promise that liquidity will remain available when a paper order is
simulated.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from .public_http import PublicJsonClient

CLOB_BASE_URL = "https://clob.polymarket.com"
ORDER_BOOK_ROUTE = "/book"
_MAX_CLOCK_SKEW = timedelta(seconds=5)


class PolymarketClobError(ValueError):
    """Raised when a public CLOB order book is missing or unsafe."""


def _text(value: Any, name: str) -> str:
    if type(value) is not str or not value.strip():
        raise PolymarketClobError(f"{name} must be a non-empty built-in string")
    return value.strip()


def _decimal(value: Any, name: str, *, positive: bool = False) -> Decimal:
    if type(value) not in (str, int, Decimal):
        raise PolymarketClobError(f"{name} must retain exact decimal precision")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise PolymarketClobError(f"{name} is not a valid decimal") from exc
    if not result.is_finite():
        raise PolymarketClobError(f"{name} must be finite")
    if positive and result <= 0:
        raise PolymarketClobError(f"{name} must be greater than zero")
    return result


def _timestamp(value: Any) -> datetime:
    if type(value) is int:
        epoch = value
    elif type(value) is str and value.isascii() and value.isdecimal():
        epoch = int(value)
    else:
        raise PolymarketClobError("book timestamp must be epoch seconds as an integer or digit string")
    if epoch <= 0:
        raise PolymarketClobError("book timestamp must be positive")
    try:
        return datetime.fromtimestamp(epoch, tz=timezone.utc)
    except (OverflowError, OSError, ValueError) as exc:
        raise PolymarketClobError("book timestamp is outside the supported range") from exc


def _canonical(value: Any) -> Any:
    """Type-tag JSON values so decimal literals cannot collide with strings."""
    if value is None:
        return ["null"]
    if type(value) is bool:
        return ["boolean", value]
    if type(value) is str:
        return ["string", value]
    if type(value) is int:
        return ["integer", str(value)]
    if type(value) is Decimal:
        return ["decimal", str(value)]
    if type(value) is list:
        return ["array", [_canonical(item) for item in value]]
    if type(value) is dict:
        if any(type(key) is not str for key in value):
            raise PolymarketClobError("book response object keys must be built-in strings")
        return ["object", [[key, _canonical(value[key])] for key in sorted(value)]]
    raise PolymarketClobError("book response contains an unsupported JSON value")


@dataclass(frozen=True, slots=True)
class BookLevel:
    price: Decimal
    size: Decimal


@dataclass(frozen=True, slots=True)
class PolymarketOrderBook:
    market_id: str
    asset_id: str
    source_timestamp: datetime
    retrieved_at: datetime
    source_hash: str
    response_sha256: str
    bids: tuple[BookLevel, ...]
    asks: tuple[BookLevel, ...]
    minimum_order_size: Decimal
    tick_size: Decimal
    negative_risk: bool
    last_trade_price: Decimal | None

    @property
    def best_bid(self) -> Decimal | None:
        return self.bids[0].price if self.bids else None

    @property
    def best_ask(self) -> Decimal | None:
        return self.asks[0].price if self.asks else None

    @property
    def spread(self) -> Decimal | None:
        if self.best_bid is None or self.best_ask is None:
            return None
        return self.best_ask - self.best_bid

    @property
    def age_seconds(self) -> Decimal:
        return Decimal(str((self.retrieved_at - self.source_timestamp).total_seconds()))


def _levels(value: Any, name: str, *, descending: bool) -> tuple[BookLevel, ...]:
    if type(value) is not list:
        raise PolymarketClobError(f"{name} must be an array")
    result: list[BookLevel] = []
    seen: set[Decimal] = set()
    for index, row in enumerate(value):
        if type(row) is not dict:
            raise PolymarketClobError(f"{name}[{index}] must be an object")
        price = _decimal(row.get("price"), f"{name}[{index}].price")
        size = _decimal(row.get("size"), f"{name}[{index}].size", positive=True)
        if not Decimal("0") < price < Decimal("1"):
            raise PolymarketClobError(f"{name}[{index}].price must be strictly between zero and one")
        if price in seen:
            raise PolymarketClobError(f"{name} contains duplicate price levels")
        seen.add(price)
        if result:
            prior = result[-1].price
            if (descending and price >= prior) or (not descending and price <= prior):
                raise PolymarketClobError(f"{name} price levels are not in canonical order")
        result.append(BookLevel(price, size))
    return tuple(result)


def parse_order_book(
    payload: Any,
    *,
    expected_asset_id: str,
    retrieved_at: datetime,
    max_age_seconds: int,
) -> PolymarketOrderBook:
    """Validate identity, exact values, chronology and basic book consistency."""
    expected_asset_id = _text(expected_asset_id, "expected_asset_id")
    if type(retrieved_at) is not datetime or retrieved_at.tzinfo is not timezone.utc:
        # Normalize only standard UTC datetimes; custom tzinfo implementations
        # are not trusted at this financial-data boundary.
        if (type(retrieved_at) is not datetime or retrieved_at.tzinfo is None
                or type(retrieved_at.tzinfo) is not timezone
                or retrieved_at.utcoffset() != timedelta(0)):
            raise PolymarketClobError("retrieved_at must use the standard UTC timezone")
    if type(max_age_seconds) is not int or max_age_seconds <= 0:
        raise PolymarketClobError("max_age_seconds must be a positive built-in integer")
    if type(payload) is not dict:
        raise PolymarketClobError("order book response must be an object")

    market_id = _text(payload.get("market"), "market")
    asset_id = _text(payload.get("asset_id"), "asset_id")
    if asset_id != expected_asset_id:
        raise PolymarketClobError("order book asset_id does not match the requested outcome asset")
    source_timestamp = _timestamp(payload.get("timestamp"))
    now = retrieved_at.astimezone(timezone.utc)
    age = now - source_timestamp
    if age < -_MAX_CLOCK_SKEW:
        raise PolymarketClobError("order book timestamp is too far in the future")
    if age > timedelta(seconds=max_age_seconds):
        raise PolymarketClobError("order book is stale")

    source_hash = _text(payload.get("hash"), "hash")
    bids = _levels(payload.get("bids"), "bids", descending=True)
    asks = _levels(payload.get("asks"), "asks", descending=False)
    if bids and asks and bids[0].price >= asks[0].price:
        raise PolymarketClobError("order book is crossed or locked")
    minimum_order_size = _decimal(payload.get("min_order_size"), "min_order_size", positive=True)
    tick_size = _decimal(payload.get("tick_size"), "tick_size", positive=True)
    if tick_size > Decimal("1"):
        raise PolymarketClobError("tick_size cannot exceed one")

    for side_name, levels in (("bids", bids), ("asks", asks)):
        for index, level in enumerate(levels):
            if level.price % tick_size != 0:
                raise PolymarketClobError(
                    f"{side_name}[{index}].price must be a multiple of tick_size"
                )
    negative_risk = payload.get("neg_risk")
    if type(negative_risk) is not bool:
        raise PolymarketClobError("neg_risk must be a built-in boolean")
    last_trade_raw = payload.get("last_trade_price")
    last_trade_price = None if last_trade_raw is None else _decimal(
        last_trade_raw, "last_trade_price"
    )
    if last_trade_price is not None and not Decimal("0") <= last_trade_price <= Decimal("1"):
        raise PolymarketClobError("last_trade_price must be between zero and one")

    digest = hashlib.sha256(
        json.dumps(_canonical(payload), separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    return PolymarketOrderBook(
        market_id=market_id,
        asset_id=asset_id,
        source_timestamp=source_timestamp,
        retrieved_at=now,
        source_hash=source_hash,
        response_sha256=digest,
        bids=bids,
        asks=asks,
        minimum_order_size=minimum_order_size,
        tick_size=tick_size,
        negative_risk=negative_risk,
        last_trade_price=last_trade_price,
    )


class PolymarketClobClient:
    """Read-only client for the official public CLOB order-book endpoint."""

    def __init__(
        self,
        *,
        timeout_seconds: int = 10,
        max_response_bytes: int = 2_000_000,
        opener: Callable | None = None,
    ):
        if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 120:
            raise ValueError("timeout_seconds must be a built-in integer between 1 and 120")
        if type(max_response_bytes) is not int or not 1_024 <= max_response_bytes <= 50_000_000:
            raise ValueError("max_response_bytes must be a built-in integer between 1024 and 50000000")
        self._http = PublicJsonClient(
            base_url=CLOB_BASE_URL,
            routes={"book": ORDER_BOOK_ROUTE},
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
            opener=opener,
            json_parse_float=Decimal,
        )

    def get_order_book(
        self,
        asset_id: str,
        *,
        now: datetime | None = None,
        max_age_seconds: int = 15,
    ) -> PolymarketOrderBook:
        asset_id = _text(asset_id, "asset_id")
        retrieved_at = now if now is not None else datetime.now(timezone.utc)
        payload = self._http.get_json("book", {"token_id": asset_id})
        return parse_order_book(
            payload,
            expected_asset_id=asset_id,
            retrieved_at=retrieved_at,
            max_age_seconds=max_age_seconds,
        )
