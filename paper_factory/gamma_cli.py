"""Run a resumable, public-read-only Polymarket Gamma catalogue scan."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from datetime import datetime, timezone
from typing import Any, Callable

from .gamma_scan import run_gamma_catalogue
from .gamma_store import (
    LEGACY_PAYLOAD_COMPACTION_MAX_SECONDS,
    GammaDiscoveryStore,
    GammaStoreError,
)
from .polymarket import GammaDiscoveryAdapter
from .public_http import PublicJsonClient

GAMMA_BASE_URL = "https://gamma-api.polymarket.com"
GAMMA_ROUTES = {
    "events": "/events/keyset",
    "markets": "/markets/keyset",
}

# Gamma keyset event pages embed nested markets and can exceed the generic
# 2 MB response default. Keep a strict 50 MB compressed/decompressed ceiling.
GAMMA_MAX_RESPONSE_BYTES = 50_000_000
GAMMA_LEGACY_PAYLOAD_COMPACTION_SECONDS = LEGACY_PAYLOAD_COMPACTION_MAX_SECONDS


def build_gamma_adapter(
    *, page_size: int, timeout_seconds: int,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> GammaDiscoveryAdapter:
    """Build the bounded public adapter with optional structured telemetry."""
    client = PublicJsonClient(
        base_url=GAMMA_BASE_URL,
        routes=GAMMA_ROUTES,
        timeout_seconds=timeout_seconds,
        max_response_bytes=GAMMA_MAX_RESPONSE_BYTES,
        observer=progress_callback,
    )
    return GammaDiscoveryAdapter(
        client, page_size=page_size, progress_callback=progress_callback,
    )


def write_report_atomic(path: str | Path, payload: dict[str, Any]) -> None:
    """Replace a JSON report atomically; never expose a partially written file."""
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    encoded = json.dumps(
        payload, sort_keys=True, indent=2, ensure_ascii=False, allow_nan=False
    ) + "\n"
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", newline="\n",
            dir=destination.parent, prefix=f".{destination.name}.",
            suffix=".tmp", delete=False,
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


def run_and_write_report(
    adapter_factory: Callable[[], GammaDiscoveryAdapter],
    database_path: str | Path,
    report_path: str | Path,
) -> dict[str, Any]:
    """Run/resume all eight partitions and persist only a completed scan report."""
    store = GammaDiscoveryStore(database_path)
    compaction = store.compact_legacy_payloads(
        max_seconds=GAMMA_LEGACY_PAYLOAD_COMPACTION_SECONDS,
    )
    print(json.dumps({
        "event": "legacy_payload_compaction",
        **compaction,
    }, sort_keys=True, separators=(",", ":"), allow_nan=False),
          file=sys.stderr, flush=True))
    if not compaction["complete"]:
        raise GammaStoreError(
            "legacy Gamma payload compaction did not complete within its bounded "
            "budget; scan withheld and durable progress retained"
        )
    catalogue = run_gamma_catalogue(adapter_factory, store)
    payload = {
        "schema_version": 1,
        "venue": "polymarket",
        "source": "gamma-api.polymarket.com",
        "access": "public-read-only",
        "database_path": str(database_path),
        "report": catalogue.to_dict(),
    }
    write_report_atomic(report_path, payload)
    return payload


def write_progress_summary(
    database_path: str | Path, progress_report_path: str | Path,
    *, page_size: int = 100,
) -> dict[str, Any]:
    """Write an atomic read-only summary of all durable partition checkpoints."""
    database = Path(database_path)
    if not database.is_file():
        raise FileNotFoundError(
            f"Gamma checkpoint database does not exist: {database}; "
            "summary-only mode will not create or initialize it"
        )
    # The explicit read-only constructor uses SQLite URI mode=ro and never
    # initializes schema, changes journal mode, or creates a missing database.
    store = GammaDiscoveryStore(database, read_only=True)
    payload = store.progress_summary(page_size=page_size)
    write_report_atomic(progress_report_path, payload)
    return payload


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Resume and reconcile all eight public Polymarket Gamma discovery partitions."
    )
    parser.add_argument("--database", default="runtime/polymarket-gamma.sqlite")
    parser.add_argument("--report", default="runtime/polymarket-gamma-report.json")
    parser.add_argument("--progress-report", default="runtime/polymarket-gamma-progress.json")
    parser.add_argument("--summary-only", action="store_true",
                        help="write the current durable checkpoint summary without making network requests")
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--timeout", type=int, default=20)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.page_size <= 0:
        print("--page-size must be positive", file=sys.stderr)
        return 2
    if not 1 <= args.timeout <= 120:
        print("--timeout must be between 1 and 120 seconds", file=sys.stderr)
        return 2

    if args.summary_only:
        try:
            summary = write_progress_summary(
                args.database, args.progress_report, page_size=args.page_size,
            )
        except Exception as exc:
            print(f"Gamma progress summary failed: {type(exc).__name__}: {exc}",
                  file=sys.stderr)
            return 1
        print(json.dumps({
            "partition_count": summary["partition_count"],
            "started_partition_count": summary["started_partition_count"],
            "checkpoint_complete_partition_count": summary["checkpoint_complete_partition_count"],
            "checkpoint_claimed_ingestion_complete": summary["checkpoint_claimed_ingestion_complete"],
            "ingestion_complete_verified": summary["ingestion_complete_verified"],
            "progress_report_path": str(args.progress_report),
        }, sort_keys=True))
        return 0

    def emit_progress(event: dict[str, Any]) -> None:
        # One bounded JSON object per line; cursors are fingerprinted upstream.
        print(json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False),
              file=sys.stderr, flush=True)

    def adapter_factory() -> GammaDiscoveryAdapter:
        return build_gamma_adapter(
            page_size=args.page_size,
            timeout_seconds=args.timeout,
            progress_callback=emit_progress,
        )

    try:
        payload = run_and_write_report(
            adapter_factory, args.database, args.report
        )
    except Exception as exc:
        # Preserve a summary even when the scan fails; the SQLite checkpoint
        # remains the restart source and the success report is left untouched.
        try:
            write_progress_summary(
                args.database, args.progress_report, page_size=args.page_size,
            )
        except Exception as summary_exc:
            print(
                f"Gamma progress summary failed: {type(summary_exc).__name__}: {summary_exc}",
                file=sys.stderr,
            )
        print(
            f"Gamma scan incomplete; committed pages remain resumable: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1

    try:
        summary = write_progress_summary(
            args.database, args.progress_report, page_size=args.page_size,
        )
    except Exception as exc:
        print(f"Gamma progress summary failed: {type(exc).__name__}: {exc}",
              file=sys.stderr)
        return 1

    report = payload["report"]
    print(json.dumps({
        "complete": report["complete"],
        "partitions": len(report["partitions"]),
        "raw_page_hash_count": report["raw_page_hash_count"],
        "report_path": str(args.report),
        "progress_report_path": str(args.progress_report),
        "checkpoint_complete_partitions": summary["checkpoint_complete_partition_count"],
    }, sort_keys=True))
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
