"""Public-only Polymarket Data API v2 historical outcome-token prices.

This adapter records chart-price observations and retrieval provenance. These
marks are not executable quotes or historical order-book depth, and they do
not establish when the observation was first available to a strategy.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from .public_http import PublicJsonClient, PublicDataTransportError

DATA_API_BASE_URL = "https://data-api.polymarket.com"
PRICE_HISTORY_ROUTE = "/v2/prices-history"
MAX_PAGE_SIZE = 10_000
MAX_WINDOW_SECONDS = 15 * 24 * 60 * 60
ALLOWED_INTERVALS = frozenset({"max", "all", "1m", "1w", "1d", "6h", "1h"})


class PriceHistoryError(ValueError):
    """Raised when a Data API v2 price-history request or response is invalid."""


@dataclass(frozen=True, slots=True)
class PriceHistoryQuery:
    token_id: str
    interval: str | None = None
    start: int | None = None
    end: int | None = None
    as_of: int | None = None
    bucket_seconds: int | None = None
    limit: int = MAX_PAGE_SIZE

    def __post_init__(self) -> None:
        if not isinstance(self.token_id, str) or not self.token_id.strip():
            raise PriceHistoryError("token_id must be a non-empty outcome-token identifier")
        if sum(value is not None for value in (self.interval, self.start, self.as_of)) != 1:
            raise PriceHistoryError("provide exactly one of interval, start, or as_of")
        if self.interval is not None and (
            not isinstance(self.interval, str) or self.interval not in ALLOWED_INTERVALS
        ):
            raise PriceHistoryError("unsupported price-history interval")
        if self.end is not None and self.start is None:
            raise PriceHistoryError("end requires start")
        for name, value in (("start", self.start), ("end", self.end), ("as_of", self.as_of)):
            if value is not None and (type(value) is not int or value <= 0):
                raise PriceHistoryError(f"{name} must be a positive epoch-seconds integer")
        if self.start is not None:
            until = self.end if self.end is not None else int(datetime.now(timezone.utc).timestamp())
            if until < self.start or until - self.start > MAX_WINDOW_SECONDS:
                raise PriceHistoryError("explicit price-history windows must span at most 15 days")
        if self.as_of is not None and (self.bucket_seconds is not None or self.limit != MAX_PAGE_SIZE):
            raise PriceHistoryError("as_of forbids bucket_seconds and explicit page size")
        if self.bucket_seconds is not None:
            minimum = 600 if self.interval in {"max", "all", "1m"} else 300 if self.interval == "1w" else 60
            if type(self.bucket_seconds) is not int or not minimum <= self.bucket_seconds <= 86_400:
                raise PriceHistoryError(f"bucket_seconds must be between {minimum} and 86400")
        if type(self.limit) is not int or not 1 <= self.limit <= MAX_PAGE_SIZE:
            raise PriceHistoryError("limit must be an integer between 1 and 10000")

    def params(self, cursor: str | None = None) -> dict[str, str | int]:
        result: dict[str, str | int] = {"token_id": self.token_id}
        for key in ("interval", "start", "end", "as_of", "bucket_seconds"):
            value = getattr(self, key)
            if value is not None:
                result[key] = value
        if self.as_of is None:
            result["limit"] = self.limit
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor:
                raise PriceHistoryError("cursor must be a non-empty opaque string")
            result["cursor"] = cursor
        return result


@dataclass(frozen=True, slots=True)
class PriceHistoryPoint:
    token_id: str
    timestamp: int
    price: Decimal
    resolution_seconds: int
    retrieved_at: datetime
    response_sha256: str
    page_index: int

    @property
    def observed_at(self) -> datetime:
        return datetime.fromtimestamp(self.timestamp, tz=timezone.utc)


@dataclass(frozen=True, slots=True)
class PriceHistoryCoverage:
    token_id: str
    requested_window: str
    pages: int
    point_count: int
    first_timestamp: int | None
    last_timestamp: int | None
    terminal_cursor_reached: bool
    response_hashes: tuple[str, ...]
    cursor_chain: tuple[str, ...]
    request_parameters: tuple[tuple[str, str], ...]


def _canonical_hash(payload: Any) -> str:
    """Hash a deterministic, type-preserving representation of a parsed JSON page.

    Decimal values originate from JSON numeric literals. Tagging every node avoids
    conflating those numbers with JSON strings (or other scalar/container types)
    while keeping object-key ordering deterministic.
    """
    def canonical(value: Any) -> Any:
        if value is None:
            return ["null"]
        if isinstance(value, bool):
            return ["boolean", value]
        if isinstance(value, Decimal):
            return ["decimal", str(value)]
        if isinstance(value, int):
            return ["integer", str(value)]
        if isinstance(value, float):
            return ["float", repr(value)]
        if isinstance(value, str):
            return ["string", value]
        if isinstance(value, list):
            return ["array", [canonical(item) for item in value]]
        if isinstance(value, dict):
            if any(not isinstance(key, str) for key in value):
                raise TypeError("JSON object keys must be strings")
            return ["object", [[key, canonical(value[key])] for key in sorted(value)]]
        raise TypeError(f"unsupported value in price-history response: {type(value).__name__}")

    encoded = json.dumps(
        canonical(payload), separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _parse_point(row: Any, *, token_id: str, retrieved_at: datetime,
                 response_hash: str, page_index: int) -> PriceHistoryPoint:
    if not isinstance(row, dict):
        raise PriceHistoryError("price-history data entries must be objects")
    timestamp = row.get("timestamp")
    resolution = row.get("resolution_seconds")
    price_raw = row.get("price")
    if type(timestamp) is not int or timestamp <= 0:
        raise PriceHistoryError("price-history timestamp must be positive epoch seconds")
    if type(resolution) is not int or resolution <= 0:
        raise PriceHistoryError("resolution_seconds must be a positive integer")
    if isinstance(price_raw, bool) or isinstance(price_raw, float) or not isinstance(price_raw, (str, int, Decimal)):
        raise PriceHistoryError("price must retain exact JSON decimal precision")
    try:
        price = Decimal(str(price_raw))
    except InvalidOperation as exc:
        raise PriceHistoryError("price is not a valid decimal") from exc
    if not price.is_finite() or not Decimal("0") <= price <= Decimal("1"):
        raise PriceHistoryError("outcome-token price must be finite and within [0, 1]")
    return PriceHistoryPoint(token_id, timestamp, price, resolution, retrieved_at, response_hash, page_index)


class PolymarketPriceHistoryClient:
    """Cursor-safe, read-only client for Data API v2 /v2/prices-history."""

    def __init__(self, *, timeout_seconds: int = 10, max_response_bytes: int = 50_000_000,
                 opener: Callable | None = None):
        self._http = PublicJsonClient(
            base_url=DATA_API_BASE_URL,
            routes={"price_history": PRICE_HISTORY_ROUTE},
            timeout_seconds=timeout_seconds,
            max_response_bytes=max_response_bytes,
            opener=opener,
            # Preserve the JSON number's original decimal digits before Decimal
            # accounting; the default float decoder would round long prices.
            json_parse_float=Decimal,
        )

    def fetch_all(self, query: PriceHistoryQuery) -> tuple[tuple[PriceHistoryPoint, ...], PriceHistoryCoverage]:
        cursor: str | None = None
        seen_cursors: set[str] = set()
        points: list[PriceHistoryPoint] = []
        hashes: list[str] = []
        cursor_chain: list[str] = []
        page_count = 0
        previous_timestamp: int | None = None
        seen_timestamps: set[int] = set()

        while True:
            payload = self._http.get_json("price_history", query.params(cursor))
            if not isinstance(payload, dict) or "data" not in payload:
                raise PriceHistoryError("v2 response must contain the data envelope")
            data = payload["data"]
            if data is None:
                data = []
            if not isinstance(data, list):
                raise PriceHistoryError("price-history data must be an array or null")
            response_hash = _canonical_hash(payload)
            hashes.append(response_hash)
            retrieved_at = datetime.now(timezone.utc)
            for raw_point in data:
                point = _parse_point(raw_point, token_id=query.token_id,
                                     retrieved_at=retrieved_at, response_hash=response_hash,
                                     page_index=page_count)
                if point.timestamp in seen_timestamps:
                    raise PriceHistoryError("duplicate price-history timestamp across pages")
                if previous_timestamp is not None and point.timestamp <= previous_timestamp:
                    raise PriceHistoryError("price-history points must be strictly oldest-first")
                if point.timestamp > int(retrieved_at.timestamp()):
                    raise PriceHistoryError("future-dated price-history point rejected")
                if query.start is not None and point.timestamp < query.start:
                    raise PriceHistoryError("price-history point precedes requested start boundary")
                if query.end is not None and point.timestamp >= query.end:
                    raise PriceHistoryError("price-history point reaches/exceeds exclusive end boundary")
                if query.as_of is not None and point.timestamp > query.as_of:
                    raise PriceHistoryError("price-history point exceeds requested as_of boundary")
                seen_timestamps.add(point.timestamp)
                previous_timestamp = point.timestamp
                points.append(point)

            page_count += 1
            pagination = payload.get("pagination")
            if not isinstance(pagination, dict):
                # Point-in-time reads are non-paginated in the official SDK contract.
                if query.as_of is not None:
                    next_cursor = None
                else:
                    raise PriceHistoryError("paginated v2 response must contain pagination metadata")
            else:
                next_cursor = pagination.get("next_cursor")
                if next_cursor is not None and (not isinstance(next_cursor, str) or not next_cursor):
                    raise PriceHistoryError("next_cursor must be a non-empty opaque string or null")
            if next_cursor is None:
                break
            if next_cursor in seen_cursors:
                raise PriceHistoryError("price-history cursor loop detected")
            seen_cursors.add(next_cursor)
            cursor_chain.append(next_cursor)
            cursor = next_cursor

        if not points:
            raise PriceHistoryError("price-history query returned no observations")
        requested_window = (
            f"interval:{query.interval}" if query.interval is not None else
            f"start:{query.start};end:{query.end}" if query.start is not None else
            f"as_of:{query.as_of}"
        )
        coverage = PriceHistoryCoverage(
            token_id=query.token_id, requested_window=requested_window, pages=page_count,
            point_count=len(points), first_timestamp=points[0].timestamp,
            last_timestamp=points[-1].timestamp, terminal_cursor_reached=True,
            response_hashes=tuple(hashes), cursor_chain=tuple(cursor_chain),
            request_parameters=tuple(sorted((key, str(value)) for key, value in query.params().items())),
        )
        return tuple(points), coverage
