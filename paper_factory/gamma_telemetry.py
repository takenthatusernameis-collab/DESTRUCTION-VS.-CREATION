"""Durable, bounded phase telemetry for Gamma snapshot/export operations."""
from __future__ import annotations

import argparse
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_ALLOWED_PHASES = {
    "snapshot_preflight",
    "snapshot_backup",
    "snapshot_in_place_fallback",
    "snapshot_integrity_check",
    "source_component_hashing",
    "snapshot_hashing",
    "manifest_publication",
    "cache_save",
    "artifact_upload",
}
_ALLOWED_EVENTS = {"start", "complete", "failure"}


def record_phase_event(
    path: str | Path,
    phase: str,
    event: str,
    *,
    started_at_ns: int | None = None,
    outcome: str | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    """Append one bounded JSONL event and fsync it before returning."""
    if phase not in _ALLOWED_PHASES:
        raise ValueError(f"unsupported telemetry phase: {phase}")
    if event not in _ALLOWED_EVENTS:
        raise ValueError(f"unsupported telemetry event: {event}")
    now_ns = time.monotonic_ns()
    payload: dict[str, Any] = {
        "schema_version": 1,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "phase": phase,
        "event": event,
    }
    if started_at_ns is not None:
        if isinstance(started_at_ns, bool) or not isinstance(started_at_ns, int) or started_at_ns <= 0:
            raise ValueError("started_at_ns must be a positive integer")
        payload["started_at_ns"] = started_at_ns
        payload["elapsed_ms"] = round(max(0, now_ns - started_at_ns) / 1_000_000, 3)
    if outcome is not None:
        payload["outcome"] = str(outcome)[:80]
    if detail is not None:
        payload["detail"] = str(detail)[:240]
    encoded = (json.dumps(payload, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(destination, os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o600)
    try:
        original_size = os.fstat(fd).st_size
        try:
            written = os.write(fd, encoded)
            if written != len(encoded):
                raise OSError("short write while appending phase telemetry")
            os.fsync(fd)
        except OSError:
            # Preserve earlier durable events if a short/failed append occurs.
            try:
                os.ftruncate(fd, original_size)
                os.fsync(fd)
            except OSError as rollback_error:
                raise OSError(
                    "phase telemetry append failed and partial-record rollback failed"
                ) from rollback_error
            raise
    finally:
        os.close(fd)
    return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Append one durable Gamma phase telemetry event.")
    parser.add_argument("--path", required=True)
    parser.add_argument("--phase", required=True, choices=sorted(_ALLOWED_PHASES))
    parser.add_argument("--event", required=True, choices=sorted(_ALLOWED_EVENTS))
    parser.add_argument("--started-at-ns", type=int)
    parser.add_argument("--outcome")
    parser.add_argument("--detail")
    args = parser.parse_args(argv)
    record_phase_event(
        args.path, args.phase, args.event,
        started_at_ns=args.started_at_ns, outcome=args.outcome, detail=args.detail,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
