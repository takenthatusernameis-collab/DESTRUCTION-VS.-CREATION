"""Acquire verified Polymarket outcome-token history into restartable SQLite stores.

This command requires a conflict-free, fully ingested Gamma catalogue and an
explicit token ID found in that catalogue. It performs public GET requests only.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import tempfile
import os
from contextlib import closing
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from .gamma_reconcile import reconcile_gamma_catalogue
from .polymarket_history import ALLOWED_INTERVALS, PriceHistoryQuery
from .polymarket_history_resume import (
    PriceHistoryCheckpointStore,
    ResumablePolymarketPriceHistoryClient,
)
from .polymarket_history_store import PriceHistoryDatasetStore


def verify_catalogue_token(database_path: str | Path, token_id: str) -> dict[str, str]:
    """Fail closed unless the catalogue is complete and token identity is unique."""
    path = Path(database_path).expanduser().resolve()
    if not path.is_file():
        raise ValueError(f"Gamma catalogue database does not exist: {path}")
    # Reconciliation is read-only. Run SQLite checks independently before using it.
    uri = f"file:{quote(str(path), safe='/')}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        foreign = db.execute("PRAGMA foreign_key_check").fetchall()
        if integrity != "ok" or foreign:
            raise ValueError("Gamma catalogue SQLite integrity/foreign-key check failed")
        rows = db.execute(
            """SELECT DISTINCT t.market_id, t.outcome, m.condition_id, m.protocol_version, t.identifier_kind
               FROM gamma_tokens AS t
               JOIN gamma_markets AS m
                 ON m.scan_id=t.scan_id AND m.market_id=t.market_id
               WHERE t.token_id=? AND t.identifier_kind='ctf_token_id'
               ORDER BY t.market_id, t.outcome""",
            (token_id,),
        ).fetchall()
    if len(rows) != 1:
        raise ValueError(
            "token ID must resolve to exactly one market/outcome in the verified catalogue"
        )
    catalogue = reconcile_gamma_catalogue(path)
    if not catalogue.complete or catalogue.conflict_count != 0:
        raise ValueError(
            "Gamma catalogue is not accepted: "
            f"ingestion_complete={catalogue.ingestion_complete}, "
            f"complete={catalogue.complete}, conflicts={catalogue.conflict_count}"
        )
    market_id, outcome, condition_id, protocol_version, identifier_kind = rows[0]
    if not condition_id:
        raise ValueError("verified token market has no condition ID")
    return {
        "token_id": token_id,
        "market_id": market_id,
        "outcome": outcome,
        "condition_id": condition_id,
        "protocol_version": protocol_version,
        "identifier_kind": identifier_kind,
    }


def write_report_atomic(path: str | Path, payload: dict[str, Any]) -> None:
    """Atomically replace a machine-readable coverage report."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False,
                         allow_nan=False) + "\n"
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n", dir=destination.parent,
            prefix=f".{destination.name}.", suffix=".tmp", delete=False,
        ) as handle:
            temporary_name = handle.name
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, destination)
        temporary_name = None
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:
                pass


def build_query(args: argparse.Namespace) -> PriceHistoryQuery:
    modes = (args.interval is not None, args.start is not None, args.as_of is not None)
    if sum(modes) != 1:
        raise ValueError("select exactly one of --interval, --start/--end, or --as-of")
    if (args.start is None) != (args.end is None):
        raise ValueError("--start and --end must be supplied together")
    if args.interval is not None:
        return PriceHistoryQuery(
            token_id=args.token_id, interval=args.interval,
            bucket_seconds=args.bucket_seconds, limit=args.limit,
        )
    if args.start is not None:
        return PriceHistoryQuery(
            token_id=args.token_id, start=args.start, end=args.end,
            bucket_seconds=args.bucket_seconds, limit=args.limit,
        )
    if args.bucket_seconds is not None or args.limit != 10_000:
        raise ValueError("--as-of does not accept --bucket-seconds or a custom --limit")
    return PriceHistoryQuery(token_id=args.token_id, as_of=args.as_of)


def run_ingestion(
    args: argparse.Namespace, *, opener: Callable | None = None,
) -> dict[str, Any]:
    identity = verify_catalogue_token(args.gamma_database, args.token_id)
    query = build_query(args)
    checkpoints = PriceHistoryCheckpointStore(args.checkpoint_database)
    datasets = PriceHistoryDatasetStore(args.dataset_database)
    client = ResumablePolymarketPriceHistoryClient(
        checkpoint_store=checkpoints, dataset_store=datasets,
        timeout_seconds=args.timeout, opener=opener,
    )
    result = client.fetch_to_store(query)
    checkpoints.integrity_check()
    datasets.integrity_check()
    return {
        "schema_version": 1,
        "venue": "polymarket",
        "source": "data-api.polymarket.com/v2/prices-history",
        "access": "public-read-only",
        "data_semantics": "historical chart-price marks; not executable quotes or order-book depth",
        "point_in_time_warning": "retrieval provenance does not establish historical availability time",
        "catalogue_token_identity": identity,
        "query": {
            "token_id": query.token_id, "interval": query.interval,
            "start": query.start, "end": query.end, "as_of": query.as_of,
            "bucket_seconds": query.bucket_seconds, "limit": query.limit,
        },
        "dataset_id": result.dataset_id,
        "coverage": {
            "requested_window": result.coverage.requested_window,
            "pages": result.coverage.pages,
            "point_count": result.coverage.point_count,
            "first_timestamp": result.coverage.first_timestamp,
            "last_timestamp": result.coverage.last_timestamp,
            "terminal_cursor_reached": result.coverage.terminal_cursor_reached,
            "cursor_chain": list(result.coverage.cursor_chain),
            "response_sha256": list(result.coverage.response_hashes),
            "request_parameters": dict(result.coverage.request_parameters),
            "timestamp_gaps": [list(gap) for gap in result.timestamp_gaps],
            "gap_diagnostics": (
                "adjacent returned timestamps exceed requested bucket width"
                if query.bucket_seconds is not None else "not assessed: no bucket width supplied"
            ),
        },
        "integrity": {
            "checkpoint_sqlite": checkpoints.integrity_check(),
            "dataset_sqlite": datasets.integrity_check(),
        },
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Acquire public Polymarket price history for a token verified in a complete Gamma catalogue."
    )
    parser.add_argument("--gamma-database", required=True)
    parser.add_argument("--token-id", required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--interval", choices=sorted(ALLOWED_INTERVALS))
    mode.add_argument("--start", type=int, help="inclusive epoch seconds; requires --end")
    mode.add_argument("--as-of", type=int, help="point-in-time epoch seconds")
    parser.add_argument("--end", type=int, help="exclusive epoch seconds; requires --start")
    parser.add_argument("--bucket-seconds", type=int)
    parser.add_argument("--limit", type=int, default=10_000)
    parser.add_argument("--checkpoint-database", default="runtime/polymarket-history-checkpoints.sqlite")
    parser.add_argument("--dataset-database", default="runtime/polymarket-history-datasets.sqlite")
    parser.add_argument("--report", default="runtime/polymarket-history-coverage.json")
    parser.add_argument("--timeout", type=int, default=10)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if not 1 <= args.timeout <= 120:
            raise ValueError("--timeout must be between 1 and 120 seconds")
        payload = run_ingestion(args)
        write_report_atomic(args.report, payload)
    except Exception as exc:
        print(f"Historical ingestion blocked or incomplete: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 1
    print(json.dumps({
        "dataset_id": payload["dataset_id"],
        "token_id": args.token_id,
        "pages": payload["coverage"]["pages"],
        "points": payload["coverage"]["point_count"],
        "report": str(args.report),
    }, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
