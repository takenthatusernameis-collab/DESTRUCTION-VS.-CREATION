"""Run a resumable, public-read-only Polymarket Gamma catalogue scan."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any, Callable

from .gamma_export import export_gamma_snapshot
from .gamma_scan import run_gamma_catalogue
from .gamma_store import GammaDiscoveryStore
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


def build_gamma_adapter(*, page_size: int, timeout_seconds: int) -> GammaDiscoveryAdapter:
    """Build the public Gamma adapter with an explicit bounded page-size limit."""
    client = PublicJsonClient(
        base_url=GAMMA_BASE_URL,
        routes=GAMMA_ROUTES,
        timeout_seconds=timeout_seconds,
        max_response_bytes=GAMMA_MAX_RESPONSE_BYTES,
    )
    return GammaDiscoveryAdapter(client, page_size=page_size)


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Resume and reconcile all eight public Polymarket Gamma discovery partitions."
    )
    parser.add_argument("--database", default="runtime/polymarket-gamma.sqlite")
    parser.add_argument("--report", default="runtime/polymarket-gamma-report.json")
    parser.add_argument("--page-size", type=int, default=100)
    parser.add_argument("--timeout", type=int, default=20)
    parser.add_argument(
        "--snapshot-only", action="store_true",
        help="create and verify a standalone SQLite backup-API snapshot without network access",
    )
    parser.add_argument("--snapshot", default="runtime/polymarket-gamma-snapshot.sqlite")
    parser.add_argument("--manifest", default="runtime/polymarket-gamma-snapshot-manifest.json")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.page_size <= 0:
        print("--page-size must be positive", file=sys.stderr)
        return 2
    if not 1 <= args.timeout <= 120:
        print("--timeout must be between 1 and 120 seconds", file=sys.stderr)
        return 2

    if args.snapshot_only:
        try:
            manifest = export_gamma_snapshot(args.database, args.snapshot, args.manifest)
        except Exception as exc:
            print(
                f"Gamma SQLite snapshot export failed: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )
            return 1
        print(json.dumps({
            "snapshot": manifest["snapshot_file"],
            "snapshot_bytes": manifest["snapshot_bytes"],
            "snapshot_sha256": manifest["snapshot_sha256"],
            "integrity_check": manifest["integrity_check"],
            "foreign_key_violation_count": manifest["foreign_key_violation_count"],
            "catalogue_acceptance": manifest["catalogue_acceptance"],
        }, sort_keys=True))
        return 0

    def adapter_factory() -> GammaDiscoveryAdapter:
        return build_gamma_adapter(
            page_size=args.page_size,
            timeout_seconds=args.timeout,
        )

    try:
        payload = run_and_write_report(
            adapter_factory, args.database, args.report
        )
    except Exception as exc:
        # The SQLite checkpoint remains the restart source. Do not overwrite a
        # previous successful report with a partial or failed scan.
        print(
            f"Gamma scan incomplete; committed pages remain resumable: "
            f"{type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1

    report = payload["report"]
    print(json.dumps({
        "complete": report["complete"],
        "partitions": len(report["partitions"]),
        "raw_page_hash_count": report["raw_page_hash_count"],
        "report_path": str(args.report),
    }, sort_keys=True))
    return 0 if report["complete"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
