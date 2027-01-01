"""Read-only Polymarket Gamma identity and keyset-discovery contracts.

This module discovers event and market metadata only. It does not retrieve
CLOB books, value positions, submit orders or authorize paper exposure.
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timezone
import time
from typing import Any

from .public_http import PublicResponseSizeLimitError


class GammaDiscoveryError(ValueError):
    """Raised when a Gamma response or resumable scan state is unsafe."""


# Increment when the accepted Event payload schema changes. The durable store
# uses this revision to rebuild only derived rows from immutable raw pages.
EVENT_PARSER_REVISION = 2


def _identifier(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise GammaDiscoveryError(f"{name} must be a non-empty string")
    return value


def _optional_text(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise GammaDiscoveryError(f"{name} must be a string or null")
    return value


def _optional_bool(payload: Mapping[str, Any], key: str) -> bool | None:
    value = payload.get(key)
    if value is None:
        return None
    if type(value) is not bool:
        raise GammaDiscoveryError(f"{key} must be a boolean or null")
    return value


def _canonical_json(value: Any) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"),
                          ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise GammaDiscoveryError("Gamma response is not canonical JSON data") from exc


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _string_array(value: Any, name: str) -> tuple[str, ...]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise GammaDiscoveryError(f"{name} is not a valid JSON array") from exc
    if not isinstance(value, list):
        raise GammaDiscoveryError(f"{name} must be an array or a JSON-encoded array")
    result = tuple(_identifier(item, f"{name}[{index}]")
                   for index, item in enumerate(value))
    if len(set(result)) != len(result):
        raise GammaDiscoveryError(f"{name} contains duplicate values")
    return result


@dataclass(frozen=True, slots=True)
class OutcomeTokenIdentity:
    outcome: str
    identifier_kind: str
    identifier_value: str

    @property
    def token_id(self) -> str | None:
        """CTF-only compatibility accessor; V2 position IDs are never token IDs."""
        return self.identifier_value if self.identifier_kind == "ctf_token_id" else None


@dataclass(frozen=True, slots=True)
class EventIdentity:
    event_id: str
    slug: str | None
    title: str | None
    market_ids: tuple[str, ...]
    raw_json: str
    raw_sha256: str

    @classmethod
    def from_payload(cls, payload: Any, *, requested_version: str) -> "EventIdentity":
        if not isinstance(payload, Mapping):
            raise GammaDiscoveryError("Gamma event must be an object")
        event_id = _identifier(payload.get("id"), "event.id")
        raw_json = _canonical_json(payload)
        markets = payload.get("markets", [])
        if not isinstance(markets, list):
            raise GammaDiscoveryError("event.markets must be an array")
        if requested_version not in {"v1", "v2"}:
            raise GammaDiscoveryError("requested_version must be v1 or v2")
        market_ids_list = []
        for index, item in enumerate(markets):
            if not isinstance(item, Mapping):
                raise GammaDiscoveryError("event.markets entries must be objects")
            # Embedded event markets are authoritative identity-bearing records,
            # not trusted references: apply the same protocol and outcome-token
            # validation used for /markets/keyset records.
            market = MarketIdentity.from_payload(
                item, requested_version=requested_version
            )
            market_ids_list.append(market.market_id)
        market_ids = tuple(market_ids_list)
        if len(set(market_ids)) != len(market_ids):
            raise GammaDiscoveryError("event.markets contains duplicate market IDs")
        return cls(
            event_id, _optional_text(payload.get("slug"), "event.slug"),
            _optional_text(payload.get("title"), "event.title"),
            market_ids, raw_json, _sha256(raw_json),
        )


def _outcome_tokens(payload: Mapping[str, Any], protocol_version: str) -> tuple[OutcomeTokenIdentity, ...]:
    if protocol_version not in {"v1", "v2"}:
        raise GammaDiscoveryError("unsupported market protocol version")
    kind = "ctf_token_id" if protocol_version == "v1" else "protocol_v2_position_id"
    field = "tokenId" if protocol_version == "v1" else "positionId"
    array_field = "clobTokenIds" if protocol_version == "v1" else "positionIds"
    outcomes = payload.get("outcomes")
    ids_value = payload.get(array_field)
    if isinstance(outcomes, Mapping):
        normalized_labels = [str(label).casefold() for label in outcomes]
        if set(normalized_labels) != {"yes", "no"} or len(normalized_labels) != 2:
            raise GammaDiscoveryError(
                "named market outcomes must contain exactly one YES and one NO member"
            )
        result = []
        for label, details in outcomes.items():
            _identifier(label, "market.outcomes key")
            if not isinstance(details, Mapping):
                raise GammaDiscoveryError("market outcome detail must be an object")
            value = details.get(field, details.get("token_id" if protocol_version == "v1" else "position_id"))
            result.append(OutcomeTokenIdentity(label, kind, _identifier(value, f"outcome {label} {field}")))
        values = [item.identifier_value for item in result]
        if len(values) != len(set(values)):
            raise GammaDiscoveryError(f"market outcome mapping contains duplicate {field} values")
        if ids_value is not None:
            array_ids = _string_array(ids_value, f"market.{array_field}")
            if len(array_ids) != len(result) or array_ids != tuple(values):
                raise GammaDiscoveryError(
                    f"market outcome mapping conflicts with market.{array_field} ordering or values"
                )
        return tuple(result)
    if outcomes is None and ids_value is None:
        return ()
    if outcomes is None or ids_value is None:
        raise GammaDiscoveryError(f"market outcomes and {array_field} must be supplied together")
    labels = _string_array(outcomes, "market.outcomes")
    ids = _string_array(ids_value, f"market.{array_field}")
    if len(labels) != len(ids):
        raise GammaDiscoveryError(f"market outcomes and {array_field} have different lengths")
    if len({label.casefold() for label in labels}) != len(labels):
        raise GammaDiscoveryError("market outcomes contain duplicate labels")
    return tuple(OutcomeTokenIdentity(label, kind, value) for label, value in zip(labels, ids))


@dataclass(frozen=True, slots=True)
class MarketIdentity:
    market_id: str
    protocol_version: str
    slug: str | None
    question: str | None
    condition_id: str | None
    event_ids: tuple[str, ...]
    outcome_tokens: tuple[OutcomeTokenIdentity, ...]
    active: bool | None
    closed: bool | None
    archived: bool | None
    accepting_orders: bool | None
    enable_order_book: bool | None
    resolution_status: str | None
    uma_resolution_status: str | None
    raw_json: str
    raw_sha256: str

    @property
    def token_mapping_complete(self) -> bool:
        return bool(self.outcome_tokens)

    @classmethod
    def from_payload(cls, payload: Any, *, requested_version: str) -> "MarketIdentity":
        if not isinstance(payload, Mapping):
            raise GammaDiscoveryError("Gamma market must be an object")
        if requested_version not in {"v1", "v2"}:
            raise GammaDiscoveryError("requested_version must be v1 or v2")
        market_id = _identifier(payload.get("id"), "market.id")
        actual_version = payload.get("version")
        # A query filter cannot stand in for per-record identity evidence.
        # Missing or null version must fail closed rather than inherit the
        # requested partition and silently type an ambiguous record.
        version = _identifier(actual_version, "market.version")
        if version != requested_version or version not in {"v1", "v2"}:
            raise GammaDiscoveryError("market protocol version does not match the keyset query")
        events = payload.get("events", [])
        if not isinstance(events, list):
            raise GammaDiscoveryError("market.events must be an array")
        event_ids = []
        for index, event in enumerate(events):
            event_id = event.get("id") if isinstance(event, Mapping) else event
            event_ids.append(_identifier(event_id, f"market.events[{index}].id"))
        if len(set(event_ids)) != len(event_ids):
            raise GammaDiscoveryError("market.events contains duplicate event IDs")
        condition_id = _optional_text(
            payload.get("conditionId", payload.get("condition_id")), "market.conditionId"
        )
        raw_json = _canonical_json(payload)
        return cls(
            market_id=market_id, protocol_version=version,
            slug=_optional_text(payload.get("slug"), "market.slug"),
            question=_optional_text(payload.get("question"), "market.question"),
            condition_id=condition_id, event_ids=tuple(event_ids),
            outcome_tokens=_outcome_tokens(payload, version),
            active=_optional_bool(payload, "active"),
            closed=_optional_bool(payload, "closed"),
            archived=_optional_bool(payload, "archived"),
            accepting_orders=_optional_bool(payload, "acceptingOrders"),
            enable_order_book=_optional_bool(payload, "enableOrderBook"),
            resolution_status=_optional_text(payload.get("resolutionStatus"), "market.resolutionStatus"),
            uma_resolution_status=_optional_text(payload.get("umaResolutionStatus"), "market.umaResolutionStatus"),
            raw_json=raw_json, raw_sha256=_sha256(raw_json),
        )


@dataclass(frozen=True, slots=True)
class GammaCheckpoint:
    collection: str
    protocol_version: str
    closed: bool
    page_size: int
    after_cursor: str | None = None
    pages_completed: int = 0
    records_seen: int = 0
    duplicate_records: int = 0
    seen_fingerprints: tuple[tuple[str, str], ...] = ()
    page_hashes: tuple[str, ...] = ()
    cursor_history: tuple[str, ...] = ()
    complete: bool = False
    rejected_records: int = 0
    # The last successful request limit is durable and may be lower than the
    # stable scan page_size after an oversized-response retry.
    effective_page_size: int | None = None
    # Compact heads store scalar progress only. The normalized page and
    # identity ledgers are authoritative for reconstructing these arrays.
    compact_storage: bool = False

    def validate(self) -> None:
        if self.collection not in {"events", "markets"} or self.protocol_version not in {"v1", "v2"}:
            raise GammaDiscoveryError("checkpoint collection or protocol version is invalid")
        if type(self.closed) is not bool or type(self.complete) is not bool:
            raise GammaDiscoveryError("checkpoint boolean fields are malformed")
        if type(self.compact_storage) is not bool:
            raise GammaDiscoveryError("checkpoint compact_storage must be a boolean")
        if isinstance(self.page_size, bool) or not isinstance(self.page_size, int) or self.page_size <= 0:
            raise GammaDiscoveryError("checkpoint page_size must be a positive integer")
        effective_page_size = self.page_size if self.effective_page_size is None else self.effective_page_size
        if (isinstance(effective_page_size, bool)
                or not isinstance(effective_page_size, int)
                or not 1 <= effective_page_size <= self.page_size):
            raise GammaDiscoveryError("checkpoint effective_page_size must be between 1 and page_size")
        for value, name in ((self.pages_completed, "pages_completed"),
                            (self.records_seen, "records_seen"),
                            (self.duplicate_records, "duplicate_records"),
                            (self.rejected_records, "rejected_records")):
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise GammaDiscoveryError(f"checkpoint {name} must be a nonnegative integer")
        if self.after_cursor is not None:
            _identifier(self.after_cursor, "checkpoint.after_cursor")
        if self.compact_storage:
            if self.seen_fingerprints or self.page_hashes or self.cursor_history:
                raise GammaDiscoveryError("compact checkpoint must omit normalized history arrays")
        else:
            ids = set()
            for pair in self.seen_fingerprints:
                if not isinstance(pair, tuple) or len(pair) != 2:
                    raise GammaDiscoveryError("checkpoint fingerprints must be pairs")
                record_id, digest = pair
                _identifier(record_id, "checkpoint record ID")
                if not isinstance(digest, str) or len(digest) != 64:
                    raise GammaDiscoveryError("checkpoint record hash must be SHA-256")
                if record_id in ids:
                    raise GammaDiscoveryError("checkpoint contains duplicate record IDs")
                ids.add(record_id)
            if any(not isinstance(digest, str) or len(digest) != 64 for digest in self.page_hashes):
                raise GammaDiscoveryError("checkpoint page hash must be SHA-256")
            for item in self.cursor_history:
                _identifier(item, "checkpoint cursor history item")
            if len(set(self.cursor_history)) != len(self.cursor_history):
                raise GammaDiscoveryError("checkpoint cursor history contains duplicates")
            if self.records_seen != len(self.seen_fingerprints) or self.pages_completed != len(self.page_hashes):
                raise GammaDiscoveryError("checkpoint counters do not match stored hashes")
        if self.complete and self.after_cursor is not None:
            raise GammaDiscoveryError("completed checkpoint cannot contain an after_cursor")

    def to_json(self) -> str:
        self.validate()
        if self.compact_storage:
            return _canonical_json({
                "schema_version": 4, "storage_format": "normalized",
                "collection": self.collection,
                "protocol_version": self.protocol_version, "closed": self.closed,
                "page_size": self.page_size, "after_cursor": self.after_cursor,
                "pages_completed": self.pages_completed, "records_seen": self.records_seen,
                "duplicate_records": self.duplicate_records,
                "complete": self.complete, "rejected_records": self.rejected_records,
                "effective_page_size": self.page_size if self.effective_page_size is None else self.effective_page_size,
            })
        return _canonical_json({
            "schema_version": 3, "collection": self.collection,
            "protocol_version": self.protocol_version, "closed": self.closed,
            "page_size": self.page_size, "after_cursor": self.after_cursor,
            "pages_completed": self.pages_completed, "records_seen": self.records_seen,
            "duplicate_records": self.duplicate_records,
            "seen_fingerprints": [list(x) for x in self.seen_fingerprints],
            "page_hashes": list(self.page_hashes), "cursor_history": list(self.cursor_history),
            "complete": self.complete, "rejected_records": self.rejected_records,
            "effective_page_size": self.page_size if self.effective_page_size is None else self.effective_page_size,
        })

    @classmethod
    def from_json(cls, value: str) -> "GammaCheckpoint":
        try:
            raw = json.loads(value)
        except (TypeError, json.JSONDecodeError) as exc:
            raise GammaDiscoveryError("checkpoint is not valid JSON") from exc
        expected = {
            "schema_version", "collection", "protocol_version", "closed", "page_size",
            "after_cursor", "pages_completed", "records_seen", "duplicate_records",
            "seen_fingerprints", "page_hashes", "cursor_history", "complete",
        }
        expected_v2 = expected | {"rejected_records"}
        expected_v3 = expected_v2 | {"effective_page_size"}
        expected_v4 = {
            "schema_version", "storage_format", "collection", "protocol_version",
            "closed", "page_size", "after_cursor", "pages_completed", "records_seen",
            "duplicate_records", "complete", "rejected_records", "effective_page_size",
        }
        if not isinstance(raw, dict) or type(raw.get("schema_version")) is not int:
            raise GammaDiscoveryError("checkpoint schema is invalid or unsupported")
        version = raw["schema_version"]
        if version == 4:
            if set(raw) != expected_v4 or raw.get("storage_format") != "normalized":
                raise GammaDiscoveryError("compact checkpoint schema is invalid or unsupported")
            try:
                result = cls(
                    collection=raw["collection"], protocol_version=raw["protocol_version"],
                    closed=raw["closed"], page_size=raw["page_size"],
                    after_cursor=raw["after_cursor"], pages_completed=raw["pages_completed"],
                    records_seen=raw["records_seen"], duplicate_records=raw["duplicate_records"],
                    complete=raw["complete"], rejected_records=raw["rejected_records"],
                    effective_page_size=raw["effective_page_size"], compact_storage=True,
                )
            except (TypeError, ValueError) as exc:
                raise GammaDiscoveryError("compact checkpoint values are malformed") from exc
            result.validate()
            return result
        if (set(raw) not in (expected, expected_v2, expected_v3)
                or version not in (1, 2, 3)
                or (version == 1 and set(raw) != expected)
                or (version == 2 and set(raw) != expected_v2)
                or (version == 3 and set(raw) != expected_v3)):
            raise GammaDiscoveryError("checkpoint schema is invalid or unsupported")
        try:
            result = cls(
                collection=raw["collection"], protocol_version=raw["protocol_version"],
                closed=raw["closed"], page_size=raw["page_size"],
                after_cursor=raw["after_cursor"], pages_completed=raw["pages_completed"],
                records_seen=raw["records_seen"], duplicate_records=raw["duplicate_records"],
                seen_fingerprints=tuple(tuple(x) for x in raw["seen_fingerprints"]),
                page_hashes=tuple(raw["page_hashes"]), cursor_history=tuple(raw["cursor_history"]),
                complete=raw["complete"], rejected_records=raw.get("rejected_records", 0),
                effective_page_size=raw.get("effective_page_size", raw["page_size"]),
            )
        except (TypeError, ValueError) as exc:
            raise GammaDiscoveryError("checkpoint values are malformed") from exc
        result.validate()
        return result


@dataclass(frozen=True, slots=True)
class GammaPageReceipt:
    source_host: str
    endpoint: str
    protocol_version: str
    closed: bool
    request_cursor: str | None
    next_cursor: str | None
    retrieved_at: str
    page_sha256: str
    request_limit: int
    item_count: int
    unique_count: int
    duplicate_count: int
    rejected_count: int
    scan_complete: bool
    request_attempts: tuple[int, ...] = ()
    size_limit_failures: int = 0


@dataclass(frozen=True, slots=True)
class GammaRejectedRecord:
    """One malformed raw catalogue item retained with page-local provenance."""
    item_index: int
    raw_json: str
    reason: str


@dataclass(frozen=True, slots=True)
class GammaScanPage:
    records: tuple[EventIdentity | MarketIdentity, ...]
    receipt: GammaPageReceipt
    checkpoint: GammaCheckpoint
    raw_json: str
    rejected_records: tuple[GammaRejectedRecord, ...] = ()


class GammaDiscoveryAdapter:
    """Page the official Gamma keyset endpoints using the GET-only public client.

    The caller owns durable storage. The on_page callback receives each raw
    page, parsed records, provenance receipt and next checkpoint together so
    records and checkpoint can be committed atomically by the caller.
    """

    ROUTES = {"events": "/events/keyset", "markets": "/markets/keyset"}

    def __init__(self, client: Any, *, page_size: int = 100,
                 clock: Callable[[], datetime] | None = None,
                 progress_callback: Callable[[dict[str, Any]], None] | None = None):
        if getattr(client, "host", None) != "gamma-api.polymarket.com":
            raise ValueError("Gamma client must target gamma-api.polymarket.com")
        routes = getattr(client, "routes", None)
        if not isinstance(routes, Mapping):
            raise ValueError("Gamma client must expose an explicit route allowlist")
        for key, path in self.ROUTES.items():
            if routes.get(key) != path:
                raise ValueError(f"Gamma route {key} must be explicitly allowlisted as {path}")
        if isinstance(page_size, bool) or not isinstance(page_size, int) or page_size <= 0:
            raise ValueError("page_size must be a positive integer")
        self.client, self.page_size = client, page_size
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.progress_callback = progress_callback

    def _emit_progress(self, event: dict[str, Any]) -> None:
        if self.progress_callback is None:
            return
        try:
            self.progress_callback(event)
        except Exception:
            # Progress reporting must never change cursor or persistence semantics.
            pass

    @staticmethod
    def _cursor_fingerprint(cursor: str | None) -> str | None:
        return _sha256(cursor) if cursor is not None else None

    def iter_keyset(self, collection: str, protocol_version: str, *,
                    closed: bool, checkpoint: GammaCheckpoint | None = None,
                    on_page: Callable[[GammaScanPage], Any] | None = None,
                    on_checkpoint: Callable[[GammaCheckpoint], None] | None = None,
                    compact_checkpoint_storage: bool = False) -> Iterator[GammaScanPage]:
        if collection not in self.ROUTES or protocol_version not in {"v1", "v2"}:
            raise ValueError("collection must be events/markets and version must be v1/v2")
        if type(closed) is not bool:
            raise ValueError("closed must be explicitly true or false")
        if checkpoint is not None and type(checkpoint) is not GammaCheckpoint:
            raise GammaDiscoveryError("checkpoint has the wrong type")
        if type(compact_checkpoint_storage) is not bool:
            raise GammaDiscoveryError("compact_checkpoint_storage must be a boolean")
        if compact_checkpoint_storage and on_page is None:
            raise GammaDiscoveryError(
                "compact checkpoint storage requires a page persistence callback"
            )
        state = checkpoint if checkpoint is not None else GammaCheckpoint(
            collection, protocol_version, closed, self.page_size
        )
        state.validate()
        if state.compact_storage:
            raise GammaDiscoveryError(
                "compact checkpoint heads must be restored through GammaDiscoveryStore.load_checkpoint"
            )
        if (state.collection, state.protocol_version, state.closed, state.page_size) != (
            collection, protocol_version, closed, self.page_size
        ):
            raise GammaDiscoveryError("checkpoint does not match this collection/version/filter/page size")
        if state.complete:
            self._emit_progress({
                "event": "partition_skipped_complete",
                "collection": collection,
                "protocol_version": protocol_version,
                "closed": closed,
                "pages": state.pages_completed,
                "page_hash_count": len(state.page_hashes),
                "records": state.records_seen,
                "duplicates": state.duplicate_records,
                "rejected": state.rejected_records,
                "effective_page_size": state.effective_page_size or self.page_size,
                "current_cursor_sha256": self._cursor_fingerprint(state.after_cursor),
                "checkpoint_complete": state.complete,
                "complete_with_rejections": state.complete and state.rejected_records > 0,
                "complete": state.complete and state.rejected_records == 0,
            })
            return

        partition_started = time.perf_counter()
        starting_pages = state.pages_completed
        starting_records = state.records_seen

        def emit_partition_failure(reason: str, error_class: str,
                                   cursor_value: str | None) -> None:
            self._emit_progress({
                "event": "partition_failed",
                "collection": collection,
                "protocol_version": protocol_version,
                "closed": closed,
                "reason": reason,
                "error_class": error_class,
                "pages": state.pages_completed,
                "pages_processed_this_run": state.pages_completed - starting_pages,
                "records": state.records_seen,
                "records_processed_this_run": state.records_seen - starting_records,
                "duplicates": state.duplicate_records,
                "rejected": state.rejected_records,
                "effective_page_size": state.effective_page_size or self.page_size,
                "current_cursor_sha256": self._cursor_fingerprint(cursor_value),
                "elapsed_seconds": round(time.perf_counter() - partition_started, 3),
                "failed_at": datetime.now(timezone.utc).isoformat(),
                "complete": False,
            })

        self._emit_progress({
            "event": "partition_start",
            "collection": collection,
            "protocol_version": protocol_version,
            "closed": closed,
            "page_size": self.page_size,
            "effective_page_size": state.effective_page_size or self.page_size,
            "starting_pages": state.pages_completed,
            "starting_page_hash_count": state.pages_completed,
            "starting_records": state.records_seen,
            "starting_duplicates": state.duplicate_records,
            "starting_rejected": state.rejected_records,
            "starting_cursor_sha256": self._cursor_fingerprint(state.after_cursor),
            "started_at": datetime.now(timezone.utc).isoformat(),
        })

        seen = dict(state.seen_fingerprints)
        cursor_history = set(state.cursor_history)
        page_hashes = [] if compact_checkpoint_storage else list(state.page_hashes)
        cursor = state.after_cursor
        effective_page_size = state.effective_page_size or self.page_size
        while True:
            request_cursor = cursor
            # Keep the durable scan identity/page_size stable while allowing
            # individual oversized pages to be retried with a smaller limit.
            # The opaque keyset cursor is reused unchanged for every retry.
            attempted_limits: list[int] = []
            size_limit_failures = 0
            while True:
                attempted_limits.append(effective_page_size)
                params: dict[str, Any] = {
                    "limit": effective_page_size,
                    "version": protocol_version,
                    "closed": closed,
                }
                if cursor is not None:
                    params["after_cursor"] = cursor
                try:
                    raw_page = self.client.get_json(collection, params)
                    break
                except PublicResponseSizeLimitError as exc:
                    size_limit_failures += 1
                    if effective_page_size <= 1:
                        emit_partition_failure(
                            "response_size_limit_at_minimum_page_size",
                            type(exc).__name__, request_cursor,
                        )
                        self._emit_progress({
                            "event": "request_failed",
                            "collection": collection,
                            "protocol_version": protocol_version,
                            "closed": closed,
                            "cursor_sha256": self._cursor_fingerprint(request_cursor),
                            "attempted_limit": effective_page_size,
                            "error_class": type(exc).__name__,
                            "compressed_bytes": getattr(exc, "compressed_bytes", None),
                            "decompressed_bytes": getattr(exc, "decompressed_bytes", None),
                            "compressed_bytes_complete": getattr(exc, "compressed_bytes_complete", None),
                            "decompressed_bytes_complete": getattr(exc, "decompressed_bytes_complete", None),
                            "reason": "response_size_limit_at_minimum_page_size",
                        })
                        raise GammaDiscoveryError(
                            f"Gamma {collection} keyset page exceeds the configured "
                            f"response-size limit even at limit=1: {exc}"
                        ) from exc
                    previous_limit = effective_page_size
                    effective_page_size = max(1, effective_page_size // 2)
                    self._emit_progress({
                        "event": "request_retry",
                        "collection": collection,
                        "protocol_version": protocol_version,
                        "closed": closed,
                        "cursor_sha256": self._cursor_fingerprint(request_cursor),
                        "attempted_limit": previous_limit,
                        "next_limit": effective_page_size,
                        "size_limit_failure_number": size_limit_failures,
                        "error_class": type(exc).__name__,
                        "compressed_bytes": getattr(exc, "compressed_bytes", None),
                        "decompressed_bytes": getattr(exc, "decompressed_bytes", None),
                        "compressed_bytes_complete": getattr(exc, "compressed_bytes_complete", None),
                        "decompressed_bytes_complete": getattr(exc, "decompressed_bytes_complete", None),
                    })
                    # Persist the reduced limit without advancing the cursor,
                    # so cancellation/restart does not repeat oversized reads.
                    updated_state = replace(state, effective_page_size=effective_page_size)
                    if on_checkpoint is not None:
                        try:
                            on_checkpoint(updated_state)
                        except Exception as checkpoint_exc:
                            emit_partition_failure(
                                "adaptive_checkpoint_persistence_failed",
                                type(checkpoint_exc).__name__, request_cursor,
                            )
                            raise GammaDiscoveryError(
                                "Gamma adaptive checkpoint persistence callback failed"
                            ) from checkpoint_exc
                    state = updated_state
                except Exception as exc:
                    emit_partition_failure(
                        "request_failed", type(exc).__name__, request_cursor,
                    )
                    self._emit_progress({
                        "event": "request_failed",
                        "collection": collection,
                        "protocol_version": protocol_version,
                        "closed": closed,
                        "cursor_sha256": self._cursor_fingerprint(request_cursor),
                        "attempted_limit": effective_page_size,
                        "error_class": type(exc).__name__,
                    })
                    raise GammaDiscoveryError(
                        f"Gamma {collection} keyset request failed: "
                        f"{type(exc).__name__}: {exc}"
                    ) from exc
            if not isinstance(raw_page, Mapping):
                emit_partition_failure("response_not_object", "GammaDiscoveryError", request_cursor)
                raise GammaDiscoveryError("Gamma keyset response must be an object")
            items = raw_page.get(collection)
            if not isinstance(items, list):
                emit_partition_failure("response_items_not_array", "GammaDiscoveryError", request_cursor)
                raise GammaDiscoveryError(f"Gamma keyset response must contain a {collection} array")
            next_cursor = raw_page.get("next_cursor")
            if next_cursor is not None:
                _identifier(next_cursor, "next_cursor")
                if next_cursor == request_cursor or next_cursor in cursor_history:
                    emit_partition_failure("repeated_cursor", "GammaDiscoveryError", request_cursor)
                    raise GammaDiscoveryError("Gamma keyset cursor repeated; scan halted to prevent looping")

            page_processing_started = time.perf_counter()
            records, rejected, duplicate_count = [], [], 0
            for item_index, item in enumerate(items):
                try:
                    record = (EventIdentity.from_payload(item, requested_version=protocol_version)
                              if collection == "events"
                              else MarketIdentity.from_payload(item, requested_version=protocol_version))
                except (GammaDiscoveryError, TypeError, ValueError) as exc:
                    rejected.append(GammaRejectedRecord(
                        item_index=item_index, raw_json=_canonical_json(item),
                        reason=f"{type(exc).__name__}: {exc}",
                    ))
                    continue
                record_id = record.event_id if isinstance(record, EventIdentity) else record.market_id
                old_hash = seen.get(record_id)
                if old_hash is not None:
                    if old_hash != record.raw_sha256:
                        rejected.append(GammaRejectedRecord(
                            item_index=item_index,
                            raw_json=record.raw_json,
                            reason=(f"GammaDiscoveryError: duplicate {collection[:-1]} ID "
                                    f"has conflicting raw payload: {record_id}"),
                        ))
                        continue
                    duplicate_count += 1
                    continue
                seen[record_id] = record.raw_sha256
                records.append(record)

            raw_json = _canonical_json(raw_page)
            page_hash = _sha256(raw_json)
            retrieved_at = self.clock()
            if not isinstance(retrieved_at, datetime) or retrieved_at.tzinfo is None or retrieved_at.utcoffset() is None:
                emit_partition_failure("invalid_retrieval_clock", "GammaDiscoveryError", request_cursor)
                raise GammaDiscoveryError("retrieval clock must return a timezone-aware datetime")
            retrieved_at = retrieved_at.astimezone(timezone.utc).isoformat()
            complete = next_cursor is None
            if next_cursor is not None:
                cursor_history.add(next_cursor)
            if compact_checkpoint_storage:
                new_state = GammaCheckpoint(
                    collection, protocol_version, closed, self.page_size, next_cursor,
                    state.pages_completed + 1, len(seen), state.duplicate_records + duplicate_count,
                    complete=complete,
                    rejected_records=state.rejected_records + len(rejected),
                    effective_page_size=effective_page_size,
                    compact_storage=True,
                )
            else:
                page_hashes.append(page_hash)
                new_state = GammaCheckpoint(
                    collection, protocol_version, closed, self.page_size, next_cursor,
                    state.pages_completed + 1, len(seen), state.duplicate_records + duplicate_count,
                    seen_fingerprints=tuple(sorted(seen.items())),
                    page_hashes=tuple(page_hashes),
                    cursor_history=tuple(sorted(cursor_history)),
                    complete=complete,
                    rejected_records=state.rejected_records + len(rejected),
                    effective_page_size=effective_page_size,
                )
            receipt = GammaPageReceipt(
                source_host="gamma-api.polymarket.com",
                endpoint=self.ROUTES[collection],
                protocol_version=protocol_version,
                closed=closed,
                request_cursor=request_cursor,
                next_cursor=next_cursor,
                retrieved_at=retrieved_at,
                page_sha256=page_hash,
                request_limit=effective_page_size,
                item_count=len(items),
                unique_count=len(records),
                duplicate_count=duplicate_count,
                rejected_count=len(rejected),
                scan_complete=complete,
                request_attempts=tuple(attempted_limits),
                size_limit_failures=size_limit_failures,
            )
            scanned = GammaScanPage(tuple(records), receipt, new_state, raw_json, tuple(rejected))
            page_processing_ms = round(
                (time.perf_counter() - page_processing_started) * 1000, 3
            )
            persistence_callback_ms = None
            persistence_metrics = {}
            if on_page is not None:
                persistence_started = time.perf_counter()
                try:
                    callback_result = on_page(scanned)
                    if isinstance(callback_result, Mapping):
                        persistence_metrics = dict(callback_result)
                except Exception as exc:
                    emit_partition_failure(
                        "page_persistence_callback_failed", type(exc).__name__, request_cursor,
                    )
                    raise GammaDiscoveryError("Gamma page/checkpoint persistence callback failed") from exc
                persistence_callback_ms = round(
                    (time.perf_counter() - persistence_started) * 1000, 3
                )
            elapsed_seconds = max(time.perf_counter() - partition_started, 1e-9)
            self._emit_progress({
                "event": "page_processed",
                "collection": collection,
                "protocol_version": protocol_version,
                "closed": closed,
                "page_number": new_state.pages_completed,
                "requested_cursor_sha256": self._cursor_fingerprint(request_cursor),
                "next_cursor_sha256": self._cursor_fingerprint(next_cursor),
                "cursor_advanced": next_cursor != request_cursor,
                "effective_request_limit": effective_page_size,
                "request_attempts": attempted_limits,
                "size_limit_failures": size_limit_failures,
                "page_processing_ms": page_processing_ms,
                "persistence_callback_ms": persistence_callback_ms,
                "persistence_metrics": persistence_metrics,
                "response_items": len(items),
                "unique_records_this_page": len(records),
                "duplicates_this_page": duplicate_count,
                "rejected_this_page": len(rejected),
                "cumulative_pages": new_state.pages_completed,
                "cumulative_unique_records": new_state.records_seen,
                "cumulative_duplicates": new_state.duplicate_records,
                "cumulative_rejected": new_state.rejected_records,
                "pages_processed_this_run": new_state.pages_completed - starting_pages,
                "records_processed_this_run": new_state.records_seen - starting_records,
                "pages_per_minute": round(
                    (new_state.pages_completed - starting_pages) / elapsed_seconds * 60, 3
                ),
                "records_per_minute": round(
                    (new_state.records_seen - starting_records) / elapsed_seconds * 60, 3
                ),
                "elapsed_seconds": round(elapsed_seconds, 3),
                "page_callback_completed": on_page is not None,
                "checkpoint_complete": new_state.complete,
                "complete_with_rejections": new_state.complete and new_state.rejected_records > 0,
                "complete": new_state.complete and new_state.rejected_records == 0,
            })
            yield scanned
            if complete:
                self._emit_progress({
                    "event": "partition_complete",
                    "collection": collection,
                    "protocol_version": protocol_version,
                    "closed": closed,
                    "pages": new_state.pages_completed,
                    "page_hash_count": new_state.pages_completed,
                    "records": new_state.records_seen,
                    "duplicates": new_state.duplicate_records,
                    "rejected": new_state.rejected_records,
                    "effective_page_size": new_state.effective_page_size or self.page_size,
                    "current_cursor_sha256": self._cursor_fingerprint(new_state.after_cursor),
                    "checkpoint_complete": new_state.complete,
                    "complete_with_rejections": new_state.complete and new_state.rejected_records > 0,
                    "elapsed_seconds": round(time.perf_counter() - partition_started, 3),
                    "pages_processed_this_run": new_state.pages_completed - starting_pages,
                    "records_processed_this_run": new_state.records_seen - starting_records,
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "complete": new_state.complete and new_state.rejected_records == 0,
                })
                return
            state, cursor = new_state, next_cursor
