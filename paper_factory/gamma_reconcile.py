"""Cross-partition reconciliation for the durable Polymarket Gamma catalogue.

The eight discovery partitions are intentionally stored independently. This
module joins their persisted identities without rewriting source observations
or assuming that mutable market metadata must be byte-identical across scans.
"""
from __future__ import annotations

import json
import sqlite3
from collections import defaultdict
from contextlib import closing
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


@dataclass(frozen=True, slots=True)
class CatalogueReconciliation:
    partitions_expected: int
    partitions_complete: int
    events: int
    markets: int
    outcome_tokens: int
    event_market_links: int
    orphan_event_market_references: tuple[str, ...]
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
                + len(self.orphan_event_market_references))

    @property
    def complete(self) -> bool:
        """Whether ingestion completed and cross-partition identity checks are clean."""
        return self.ingestion_complete and self.conflict_count == 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self) | {
            "ingestion_complete": self.ingestion_complete,
            "complete": self.complete,
            "conflict_count": self.conflict_count,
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

    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        scans = db.execute(
            """SELECT collection, protocol_version, closed, page_size,
                      checkpoint_json
               FROM gamma_scans
               ORDER BY collection, protocol_version, closed"""
        ).fetchall()
        event_rows = db.execute(
            "SELECT event_id, raw_json FROM gamma_events ORDER BY scan_id, event_id"
        ).fetchall()
        market_rows = db.execute(
            """SELECT market_id, protocol_version, condition_id, raw_json
               FROM gamma_markets ORDER BY scan_id, market_id"""
        ).fetchall()

    complete_keys = {
        (row["collection"], row["protocol_version"], bool(row["closed"]))
        for row in scans
        if _checkpoint_complete(row["checkpoint_json"])
    }
    expected_keys = {
        (collection, version, closed)
        for collection in ("events", "markets")
        for version in ("v1", "v2")
        for closed in (False, True)
    }

    events: dict[str, tuple[str | None, str | None]] = {}
    event_market_refs: dict[str, set[str]] = defaultdict(set)
    event_conflicts: set[str] = set()
    event_observations = 0
    for row in event_rows:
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

    markets: dict[str, tuple[str | None, tuple[tuple[str, str], ...]]] = {}
    market_conflicts: set[str] = set()
    market_event_refs: dict[str, set[str]] = defaultdict(set)
    condition_to_markets: dict[str, set[str]] = defaultdict(set)
    token_to_identities: dict[str, set[tuple[str, str]]] = defaultdict(set)
    market_observations = 0
    for row in market_rows:
        market_observations += 1
        payload = json.loads(row["raw_json"])
        market_id = row["market_id"]
        condition_id = row["condition_id"]
        token_map = _tokens_from_payload(payload)
        identity = (condition_id, token_map)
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
        for outcome, token_id in token_map:
            token_to_identities[token_id].add((market_id, outcome))

    condition_conflicts = {
        f"{condition_id}: {','.join(sorted(market_ids))}"
        for condition_id, market_ids in condition_to_markets.items()
        if len(market_ids) > 1
    }
    token_conflicts = {
        f"{token_id}: {','.join(f'{market}/{outcome}' for market, outcome in sorted(identities))}"
        for token_id, identities in token_to_identities.items()
        if len(identities) > 1
    }

    orphan_refs: set[str] = set()
    for event_id, market_ids in event_market_refs.items():
        for market_id in market_ids:
            if market_id not in markets:
                orphan_refs.add(f"event:{event_id}->market:{market_id}")
    for market_id, event_ids in market_event_refs.items():
        for event_id in event_ids:
            if event_id not in events:
                orphan_refs.add(f"market:{market_id}->event:{event_id}")

    return CatalogueReconciliation(
        partitions_expected=len(expected_keys),
        partitions_complete=len(complete_keys & expected_keys),
        events=len(events),
        markets=len(markets),
        outcome_tokens=len(token_to_identities),
        event_market_links=sum(
            len(event_ids & set(events))
            for event_ids in market_event_refs.values()
        ),
        orphan_event_market_references=tuple(sorted(orphan_refs)),
        event_identity_conflicts=tuple(sorted(event_conflicts)),
        market_condition_conflicts=tuple(sorted(condition_conflicts)),
        market_identity_conflicts=tuple(sorted(market_conflicts)),
        token_identity_conflicts=tuple(sorted(token_conflicts)),
        duplicate_event_observations=max(0, event_observations - len(events)),
        duplicate_market_observations=max(0, market_observations - len(markets)),
    )


def _checkpoint_complete(value: str) -> bool:
    try:
        checkpoint = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return False
    return (isinstance(checkpoint, dict) and checkpoint.get("complete") is True
            and checkpoint.get("rejected_records", 0) == 0)


def _tokens_from_payload(payload: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """Decode legacy paired arrays and V2 outcome-keyed token mappings.

    Malformed V2 mappings raise ValueError rather than silently disappearing
    from catalogue counts. A mapping must contain a non-empty outcome label
    and a token_id/tokenId for every outcome, with globally unique token IDs.
    """
    outcomes = payload.get("outcomes")
    if isinstance(outcomes, dict):
        if not outcomes:
            raise ValueError("V2 outcome-token mapping must not be empty")
        pairs: list[tuple[str, str]] = []
        for label, details in outcomes.items():
            if not isinstance(label, str) or not label.strip():
                raise ValueError("V2 outcome mapping contains an invalid outcome label")
            if not isinstance(details, dict):
                raise ValueError(f"V2 outcome {label!r} details must be an object")
            token_id = details.get("token_id", details.get("tokenId"))
            if not isinstance(token_id, str) or not token_id.strip():
                raise ValueError(f"V2 outcome {label!r} has no valid token ID")
            pairs.append((label, token_id))
        token_ids = [token_id for _, token_id in pairs]
        if len(token_ids) != len(set(token_ids)):
            raise ValueError("V2 outcome mapping contains duplicate token IDs")
        return tuple(sorted(pairs))

    token_ids = payload.get("clobTokenIds", payload.get("clob_token_ids"))
    if isinstance(outcomes, str):
        try:
            outcomes = json.loads(outcomes)
        except json.JSONDecodeError:
            return ()
    if isinstance(token_ids, str):
        try:
            token_ids = json.loads(token_ids)
        except json.JSONDecodeError:
            return ()
    if not isinstance(outcomes, list) or not isinstance(token_ids, list):
        return ()
    if len(outcomes) != len(token_ids):
        return ()
    if not all(isinstance(x, str) and x for x in outcomes + token_ids):
        return ()
    return tuple(sorted(zip(outcomes, token_ids)))
