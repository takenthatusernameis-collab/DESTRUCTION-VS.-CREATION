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

from .gamma_payload import (
    MAX_RAW_JSON_BYTES, PAYLOAD_MAGIC, register_sqlite_raw_json_function,
)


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
                + len(self.orphan_event_market_references)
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
        }


def _assert_bounded_payload_table(
    db: sqlite3.Connection, table: str, columns: set[str]
) -> None:
    """Reject invalid/oversized payload representations using SQLite metadata only."""
    if "raw_json_zlib" in columns:
        invalid_count = int(db.execute(
            f"""SELECT COUNT(*) FROM {table}
                WHERE NOT (
                    (raw_json_zlib IS NULL
                     AND raw_json IS NOT NULL
                     AND typeof(raw_json)='text'
                     AND length(CAST(raw_json AS BLOB)) BETWEEN 1 AND ?)
                    OR
                    (raw_json_zlib IS NOT NULL
                     AND raw_json=''
                     AND typeof(raw_json_zlib)='blob'
                     AND length(raw_json_zlib) > ?
                     AND length(raw_json_zlib) < ?)
                )""",
            (MAX_RAW_JSON_BYTES, len(PAYLOAD_MAGIC), MAX_RAW_JSON_BYTES),
        ).fetchone()[0])
    else:
        invalid_count = int(db.execute(
            f"""SELECT COUNT(*) FROM {table}
                WHERE raw_json IS NULL
                   OR typeof(raw_json)!='text'
                   OR length(CAST(raw_json AS BLOB)) < 1
                   OR length(CAST(raw_json AS BLOB)) > ?""",
            (MAX_RAW_JSON_BYTES,),
        ).fetchone()[0])
    if invalid_count:
        raise ValueError(
            f"{table} contains {invalid_count} invalid or oversized raw payload representation(s)"
        )


def reconcile_gamma_catalogue(database_path: str | Path) -> CatalogueReconciliation:
    """Reconcile the eight catalogue partitions with SQL-backed bounded aggregation.

    Raw event and market payloads remain on disk. Cross-partition identities,
    typed tokens, link references, conflicts and orphan checks are computed by
    SQLite aggregates instead of retaining every entity and relationship in
    Python dictionaries.
    """
    path = Path(database_path)
    if not path.exists():
        raise FileNotFoundError(path)

    uri = path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        register_sqlite_raw_json_function(db)
        event_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(gamma_events)")
        }
        market_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(gamma_markets)")
        }
        # The SQL scalar receives BLOBs only after these metadata-only checks.
        # Without preflight, sqlite3 would materialize an oversized BLOB before
        # decode_payload() could reject it, bypassing the memory safety ceiling.
        _assert_bounded_payload_table(db, "gamma_events", event_columns)
        _assert_bounded_payload_table(db, "gamma_markets", market_columns)
        event_raw_json_sql = (
            "gamma_raw_json(raw_json, raw_json_zlib)"
            if "raw_json_zlib" in event_columns else "raw_json"
        )
        event_raw_json_e_sql = (
            "gamma_raw_json(e.raw_json, e.raw_json_zlib)"
            if "raw_json_zlib" in event_columns else "e.raw_json"
        )
        market_raw_json_m_sql = (
            "gamma_raw_json(m.raw_json, m.raw_json_zlib)"
            if "raw_json_zlib" in market_columns else "m.raw_json"
        )
        # Keep SQLite's intermediate GROUP BY / DISTINCT work out of Python
        # memory. The source database remains explicitly read-only.
        db.execute("PRAGMA temp_store=FILE")
        db.execute("PRAGMA cache_size=-8192")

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

        event_observations = int(
            db.execute("SELECT COUNT(*) FROM gamma_events").fetchone()[0]
        )
        events_count = int(
            db.execute("SELECT COUNT(DISTINCT event_id) FROM gamma_events").fetchone()[0]
        )
        event_identity_conflicts = tuple(
            row["event_id"]
            for row in db.execute(
                f"""SELECT event_id
                   FROM (
                       SELECT event_id,
                              json_array(
                                  json_extract({event_raw_json_sql}, '$.slug'),
                                  json_extract({event_raw_json_sql}, '$.title')
                              ) AS identity
                       FROM gamma_events
                   )
                   GROUP BY event_id
                   HAVING COUNT(DISTINCT identity) > 1
                   ORDER BY event_id"""
            )
        )

        market_observations = int(
            db.execute("SELECT COUNT(*) FROM gamma_markets").fetchone()[0]
        )
        markets_count = int(
            db.execute("SELECT COUNT(DISTINCT market_id) FROM gamma_markets").fetchone()[0]
        )
        market_identity_conflicts = tuple(
            row["market_id"]
            for row in db.execute(
                """WITH market_signatures AS (
                       SELECT m.market_id,
                              json_array(
                                  m.protocol_version,
                                  m.condition_id,
                                  COALESCE((
                                      SELECT json_group_array(
                                          json_array(
                                              ordered_tokens.outcome,
                                              ordered_tokens.identifier_kind,
                                              ordered_tokens.identifier_value
                                          )
                                      )
                                      FROM (
                                          SELECT outcome, identifier_kind, identifier_value
                                          FROM gamma_tokens
                                          WHERE scan_id=m.scan_id AND market_id=m.market_id
                                          ORDER BY outcome
                                      ) AS ordered_tokens
                                  ), '[]')
                              ) AS identity
                       FROM gamma_markets AS m
                   )
                   SELECT market_id
                   FROM market_signatures
                   GROUP BY market_id
                   HAVING COUNT(DISTINCT identity) > 1
                   ORDER BY market_id"""
            )
        )

        condition_conflicts = tuple(
            f"{row['condition_id']}: {row['market_ids']}"
            for row in db.execute(
                """SELECT condition_id, group_concat(market_id, ',') AS market_ids
                   FROM (
                       SELECT DISTINCT condition_id, market_id
                       FROM gamma_markets
                       WHERE condition_id IS NOT NULL AND condition_id != ''
                       ORDER BY condition_id, market_id
                   )
                   GROUP BY condition_id
                   HAVING COUNT(*) > 1
                   ORDER BY condition_id"""
            )
        )

        token_conflicts_list = []
        for row in db.execute(
            """SELECT identifier_kind, identifier_value,
                      json_group_array(json_array(market_id, outcome)) AS identities
               FROM (
                   SELECT DISTINCT identifier_kind, identifier_value, market_id, outcome
                   FROM gamma_tokens
                   ORDER BY identifier_kind, identifier_value, market_id, outcome
               )
               GROUP BY identifier_kind, identifier_value
               HAVING COUNT(*) > 1
               ORDER BY identifier_kind, identifier_value"""
        ):
            identities = json.loads(row["identities"])
            rendered = ", ".join(f"{market}/{outcome}" for market, outcome in identities)
            token_conflicts_list.append(
                f"{row['identifier_kind']}/{row['identifier_value']}: {rendered}"
            )
        token_identity_conflicts = tuple(token_conflicts_list)

        orphan_refs: set[str] = set()
        # Event payloads embed referenced market objects. Check their IDs
        # against the distinct market identity ledger without materializing
        # the reference graph in Python.
        for row in db.execute(
            f"""SELECT DISTINCT e.event_id, json_extract(ref.value, '$.id') AS market_id
               FROM gamma_events AS e,
                    json_each({event_raw_json_e_sql}, '$.markets') AS ref
               WHERE json_type(ref.value, '$.id')='text'
                 AND json_extract(ref.value, '$.id') != ''
                 AND NOT EXISTS (
                     SELECT 1 FROM gamma_markets AS m
                     WHERE m.market_id=json_extract(ref.value, '$.id')
                 )
               ORDER BY e.event_id, market_id"""
        ):
            orphan_refs.add(f"event:{row['event_id']}->market:{row['market_id']}")

        # Market payloads embed event references. Use the value itself for
        # string references and $.id for object references.
        for row in db.execute(
            f"""SELECT DISTINCT m.market_id,
                      CASE
                        WHEN json_type(ref.value)='object'
                          THEN json_extract(ref.value, '$.id')
                        ELSE ref.value
                      END AS event_id
               FROM gamma_markets AS m,
                    json_each({market_raw_json_m_sql}, '$.events') AS ref
               WHERE (
                    (json_type(ref.value)='object'
                     AND json_type(ref.value, '$.id')='text')
                    OR json_type(ref.value)='text'
               )
                 AND CASE
                        WHEN json_type(ref.value)='object'
                          THEN json_extract(ref.value, '$.id')
                        ELSE ref.value
                     END != ''
                 AND NOT EXISTS (
                     SELECT 1 FROM gamma_events AS e
                     WHERE e.event_id=CASE
                        WHEN json_type(ref.value)='object'
                          THEN json_extract(ref.value, '$.id')
                        ELSE ref.value
                     END
                 )
               ORDER BY m.market_id, event_id"""
        ):
            orphan_refs.add(f"market:{row['market_id']}->event:{row['event_id']}")

        # Count distinct, valid market-to-event links (the same semantics as
        # the prior in-memory set union across protocol partitions).
        event_market_links = int(
            db.execute(
                f"""SELECT COUNT(*) FROM (
                       SELECT DISTINCT m.market_id,
                              CASE
                                WHEN json_type(ref.value)='object'
                                  THEN json_extract(ref.value, '$.id')
                                ELSE ref.value
                              END AS event_id
                       FROM gamma_markets AS m,
                            json_each({market_raw_json_m_sql}, '$.events') AS ref
                       WHERE (
                            (json_type(ref.value)='object'
                             AND json_type(ref.value, '$.id')='text')
                            OR json_type(ref.value)='text'
                       )
                         AND EXISTS (
                             SELECT 1 FROM gamma_events AS e
                             WHERE e.event_id=CASE
                                WHEN json_type(ref.value)='object'
                                  THEN json_extract(ref.value, '$.id')
                                ELSE ref.value
                             END
                         )
                   )"""
            ).fetchone()[0]
        )

        outcome_tokens = int(
            db.execute(
                """SELECT COUNT(*) FROM (
                       SELECT DISTINCT identifier_kind, identifier_value
                       FROM gamma_tokens
                   )"""
            ).fetchone()[0]
        )

    return CatalogueReconciliation(
        partitions_expected=len(expected_keys),
        partitions_complete=len(complete_keys & expected_keys),
        rejected_records=rejected_records,
        rejection_count_conflicts=tuple(sorted(rejection_count_conflicts)),
        events=events_count,
        markets=markets_count,
        outcome_tokens=outcome_tokens,
        event_market_links=event_market_links,
        orphan_event_market_references=tuple(sorted(orphan_refs)),
        event_identity_conflicts=event_identity_conflicts,
        market_condition_conflicts=condition_conflicts,
        market_identity_conflicts=market_identity_conflicts,
        token_identity_conflicts=token_identity_conflicts,
        duplicate_event_observations=max(0, event_observations - events_count),
        duplicate_market_observations=max(0, market_observations - markets_count),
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

