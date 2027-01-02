"""Cross-partition reconciliation for the durable Polymarket Gamma catalogue.

The eight discovery partitions are intentionally stored independently. This
module joins their persisted identities without rewriting source observations
or assuming that mutable market metadata must be byte-identical across scans.
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
import heapq
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


ORPHAN_REFERENCE_SAMPLE_LIMIT = 100


def _sample_orphan_reference(heap: list[tuple[tuple[int, ...], str]], value: str) -> None:
    """Retain the lexicographically smallest bounded sample of orphan references."""
    # Negated code points turn heapq's min-heap into a max-heap by text order.
    # The -1 terminator preserves normal prefix ordering ("a" before "aa").
    key = tuple(-ord(char) for char in value) + (-1,)
    entry = (key, value)
    if len(heap) < ORPHAN_REFERENCE_SAMPLE_LIMIT:
        heapq.heappush(heap, entry)
    elif key > heap[0][0]:
        heapq.heapreplace(heap, entry)


@dataclass(frozen=True, slots=True)
class CatalogueReconciliation:
    partitions_expected: int
    partitions_complete: int
    rejected_records: int
    rejection_count_conflicts: tuple[str, ...]
    events: int
    markets: int
    outcome_tokens: int
    event_market_links: int
    orphan_event_market_references: tuple[str, ...]
    orphan_event_market_reference_count: int
    event_identity_conflicts: tuple[str, ...]
    market_condition_conflicts: tuple[str, ...]
    market_identity_conflicts: tuple[str, ...]
    token_identity_conflicts: tuple[str, ...]
    duplicate_event_observations: int
    duplicate_market_observations: int

    @property
    def ingestion_complete(self) -> bool:
        """Whether every expected discovery partition reached its completion cursor."""
        return (self.partitions_expected > 0
                and self.partitions_complete == self.partitions_expected)

    @property
    def conflict_count(self) -> int:
        return (len(self.event_identity_conflicts)
                + len(self.market_condition_conflicts)
                + len(self.market_identity_conflicts)
                + len(self.token_identity_conflicts)
                + self.orphan_event_market_reference_count
                + len(self.rejection_count_conflicts))

    @property
    def complete(self) -> bool:
        """Whether ingestion completed and cross-partition identity checks are clean."""
        return (self.ingestion_complete and self.rejected_records == 0
                and self.conflict_count == 0)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {
            "ingestion_complete": self.ingestion_complete,
            "complete": self.complete,
            "conflict_count": self.conflict_count,
            "orphan_event_market_references_truncated": (
                self.orphan_event_market_reference_count
                > len(self.orphan_event_market_references)
            ),
        }


def reconcile_gamma_catalogue(database_path: str | Path) -> CatalogueReconciliation:
    """Reconcile all eight scans by canonical event/market/token IDs.

    The report distinguishes full partition ingestion from a catalogue that
    is safe to accept: any identity conflict or orphan relationship blocks
    the complete state while remaining visible in diagnostic fields. Mutable
    fields such as active/closed flags and raw payload hashes are not identity
    keys. This function never mutates the database.
    """
    path = Path(database_path)
    if not path.exists():
        raise FileNotFoundError(path)

    # Reconciliation is a diagnostic read path. Open SQLite explicitly in
    # read-only mode so auditing cannot create or alter catalogue state.
    events: dict[str, tuple[str | None, str | None]] = {}
    event_market_refs: dict[str, set[str]] = defaultdict(set)
    event_conflicts: set[str] = set()
    event_observations = 0
    markets: dict[str, tuple[str, str | None, tuple[tuple[str, str, str], ...]]] = {}
    market_conflicts: set[str] = set()
    market_event_refs: dict[str, set[str]] = defaultdict(set)
    condition_to_markets: dict[str, set[str]] = defaultdict(set)
    token_to_identities: dict[str, set[tuple[str, str]]] = defaultdict(set)
    market_observations = 0

    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        scans = db.execute(
            """SELECT scan_id, collection, protocol_version, closed, page_size,
                      checkpoint_json
               FROM gamma_scans
               ORDER BY collection, protocol_version, closed"""
        ).fetchall()
        rejected_rows = db.execute(
            """SELECT scan_id, COUNT(*) AS rejected_count
               FROM gamma_rejected_records GROUP BY scan_id"""
        ).fetchall()

        rejected_by_scan = {
            row["scan_id"]: row["rejected_count"] for row in rejected_rows
        }
        rejected_records = sum(rejected_by_scan.values())
        rejection_count_conflicts = set()
        for row in scans:
            checkpoint_count = _checkpoint_rejected_count(row["checkpoint_json"])
            persisted_count = rejected_by_scan.get(row["scan_id"], 0)
            if checkpoint_count is None or checkpoint_count != persisted_count:
                checkpoint_label = "invalid" if checkpoint_count is None else str(checkpoint_count)
                rejection_count_conflicts.add(
                    f'{row["scan_id"]}:checkpoint={checkpoint_label},persisted={persisted_count}'
                )
        complete_keys = {
            (row["collection"], row["protocol_version"], bool(row["closed"]))
            for row in scans
            if _checkpoint_ingestion_complete(row["checkpoint_json"])
        }
        expected_keys = {
            (collection, version, closed)
            for collection in ("events", "markets")
            for version in ("v1", "v2")
            for closed in (False, True)
        }

        # Stream raw payloads while the read-only connection remains open.
        # Keeping every event/market row in a list duplicates the catalogue's
        # multi-gigabyte JSON representation in process memory.
        for row in db.execute(
            "SELECT event_id, raw_json FROM gamma_events ORDER BY scan_id, event_id"
        ):
            event_observations += 1
            payload = json.loads(row["raw_json"])
            event_id = row["event_id"]
            identity = (payload.get("slug"), payload.get("title"))
            prior = events.get(event_id)
            if prior is not None and prior != identity:
                event_conflicts.add(event_id)
            else:
                events[event_id] = identity
            for market in payload.get("markets", []):
                if isinstance(market, dict) and isinstance(market.get("id"), str):
                    event_market_refs[event_id].add(market["id"])

        for row in db.execute(
            """SELECT market_id, protocol_version, condition_id, raw_json
               FROM gamma_markets ORDER BY scan_id, market_id"""
        ):
            market_observations += 1
            payload = json.loads(row["raw_json"])
            market_id = row["market_id"]
            condition_id = row["condition_id"]
            token_map = _tokens_from_payload(payload, row["protocol_version"])
            identity = (row["protocol_version"], condition_id, token_map)
            prior = markets.get(market_id)
            if prior is not None and prior != identity:
                market_conflicts.add(market_id)
            else:
                markets[market_id] = identity
            if condition_id:
                condition_to_markets[condition_id].add(market_id)
            for event in payload.get("events", []):
                event_id = event.get("id") if isinstance(event, dict) else event
                if isinstance(event_id, str) and event_id:
                    market_event_refs[market_id].add(event_id)
            for outcome, identifier_kind, identifier_value in token_map:
                token_to_identities[(identifier_kind, identifier_value)].add((market_id, outcome))

    condition_conflicts = {
        f"{condition_id}: {','.join(sorted(market_ids))}"
        for condition_id, market_ids in condition_to_markets.items()
        if len(market_ids) > 1
    }
    token_conflicts = {
        f"{identifier_kind}/{identifier_value}: {','.join(f'{market}/{outcome}' for market, outcome in sorted(identities))}"
        for (identifier_kind, identifier_value), identities in token_to_identities.items()
        if len(identities) > 1
    }

    # Count every unique directional relationship, but keep only a bounded,
    # deterministic diagnostic sample. Large partial catalogues can contain
    # millions of orphans; serializing them all needlessly creates huge reports.
    orphan_reference_count = 0
    orphan_sample_heap: list[tuple[tuple[int, ...], str]] = []
    for event_id, market_ids in event_market_refs.items():
        for market_id in market_ids:
            if market_id not in markets:
                orphan_reference_count += 1
                _sample_orphan_reference(
                    orphan_sample_heap, f"event:{event_id}->market:{market_id}"
                )
    for market_id, event_ids in market_event_refs.items():
        for event_id in event_ids:
            if event_id not in events:
                orphan_reference_count += 1
                _sample_orphan_reference(
                    orphan_sample_heap, f"market:{market_id}->event:{event_id}"
                )

    known_event_ids = set(events)

    return CatalogueReconciliation(
        partitions_expected=len(expected_keys),
        partitions_complete=len(complete_keys & expected_keys),
        rejected_records=rejected_records,
        rejection_count_conflicts=tuple(sorted(rejection_count_conflicts)),
        events=len(events),
        markets=len(markets),
        outcome_tokens=len(token_to_identities),
        event_market_links=sum(
            len(event_ids & known_event_ids)
            for event_ids in market_event_refs.values()
        ),
        orphan_event_market_references=tuple(sorted(
            value for _key, value in orphan_sample_heap
        )),
        orphan_event_market_reference_count=orphan_reference_count,
        event_identity_conflicts=tuple(sorted(event_conflicts)),
        market_condition_conflicts=tuple(sorted(condition_conflicts)),
        market_identity_conflicts=tuple(sorted(market_conflicts)),
        token_identity_conflicts=tuple(sorted(token_conflicts)),
        duplicate_event_observations=max(0, event_observations - len(events)),
        duplicate_market_observations=max(0, market_observations - len(markets)),
    )


def _checkpoint_ingestion_complete(value: str) -> bool:
    try:
        checkpoint = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return False
    # Cursor completion is independent of acceptance counters. A malformed
    # rejection count is reported as a reconciliation conflict below; it must
    # not rewrite a terminal ingestion state as incomplete.
    return isinstance(checkpoint, dict) and checkpoint.get("complete") is True


def _checkpoint_rejected_count(value: str) -> int | None:
    try:
        checkpoint = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return None
    if not isinstance(checkpoint, dict):
        return None
    rejected = checkpoint.get("rejected_records", 0)
    # Older valid checkpoints predate this field; all present values must be
    # nonnegative integers. Malformed evidence must never default to zero.
    return rejected if type(rejected) is int and rejected >= 0 else None


def _tokens_from_payload(payload: dict[str, Any], protocol_version: str | None = None) -> tuple[tuple[str, str, str], ...]:
    """Decode protocol-typed outcome identities; never relabel V2 positions as CTF tokens."""
    version = protocol_version or payload.get("version") or "v1"
    if version not in {"v1", "v2"}:
        raise ValueError("unsupported market protocol version")
    kind = "ctf_token_id" if version == "v1" else "protocol_v2_position_id"
    detail_field = "tokenId" if version == "v1" else "positionId"
    array_field = "clobTokenIds" if version == "v1" else "positionIds"
    outcomes = payload.get("outcomes")
    ids_value = payload.get(array_field)
    if isinstance(outcomes, dict):
        if not outcomes:
            raise ValueError("outcome identity mapping must not be empty")
        pairs = []
        for label, details in outcomes.items():
            if not isinstance(label, str) or not label.strip():
                raise ValueError("outcome mapping contains an invalid label")
            if not isinstance(details, dict):
                raise ValueError(f"outcome {label!r} details must be an object")
            value = details.get(detail_field, details.get("token_id" if version == "v1" else "position_id"))
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"outcome {label!r} has no valid {detail_field}")
            pairs.append((label, kind, value))
        values = [value for _, _, value in pairs]
        if len(values) != len(set(values)):
            raise ValueError(f"outcome mapping contains duplicate {detail_field} values")
        if ids_value is not None:
            if isinstance(ids_value, str):
                ids_value = json.loads(ids_value)
            if not isinstance(ids_value, list) or len(ids_value) != len(pairs):
                raise ValueError(f"{array_field} conflicts with outcome mapping length")
            if tuple(ids_value) != tuple(value for _, _, value in pairs):
                raise ValueError(f"{array_field} conflicts with outcome mapping order or values")
        return tuple(sorted(pairs))
    if outcomes is None and ids_value is None:
        return ()
    if outcomes is None or ids_value is None:
        raise ValueError(f"outcomes and {array_field} must be supplied together")
    if isinstance(outcomes, str):
        outcomes = json.loads(outcomes)
    if isinstance(ids_value, str):
        ids_value = json.loads(ids_value)
    if not isinstance(outcomes, list) or not isinstance(ids_value, list):
        raise ValueError(f"outcomes and {array_field} must be arrays")
    if len(outcomes) != len(ids_value):
        raise ValueError(f"outcomes and {array_field} have different lengths")
    pairs = []
    for label, value in zip(outcomes, ids_value):
        if not isinstance(label, str) or not label.strip() or not isinstance(value, str) or not value.strip():
            raise ValueError("outcome labels and identifiers must be non-empty strings")
        pairs.append((label, kind, value))
    if len({label.casefold() for label, _, _ in pairs}) != len(pairs):
        raise ValueError("outcome labels contain duplicates")
    if len({value for _, _, value in pairs}) != len(pairs):
        raise ValueError(f"{array_field} contains duplicate identifiers")
    return tuple(pairs)

