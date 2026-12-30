"""Immutable SQLite registry for acquired Polymarket price-history datasets.

This stores completed adapter results and their page-level provenance. It does
not claim interrupted HTTP-page resume; that requires a page callback/checkpoint
contract in the acquisition client and remains a separate integration step.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

from .polymarket_history import (
    ALLOWED_INTERVALS, MAX_PAGE_SIZE, MAX_WINDOW_SECONDS,
    PriceHistoryCoverage, PriceHistoryPoint,
)


class PriceHistoryStoreError(RuntimeError):
    """Raised when a historical dataset cannot be stored without ambiguity."""


class PriceHistoryDatasetStore:
    """Atomic, immutable and idempotent storage for completed price-history runs."""

    def __init__(self, database_path: str | Path):
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @staticmethod
    def _validate_request_parameters(parameters, token_id: str, requested_window: str) -> None:
        """Validate persisted request provenance against the Data API v2 query contract."""
        allowed = {
            "token_id", "interval", "start", "end", "as_of",
            "bucket_seconds", "limit",
        }
        if not isinstance(parameters, (list, tuple)):
            raise ValueError("request parameters must be a sequence")
        values = {}
        keys = []
        for item in parameters:
            if (not isinstance(item, (list, tuple)) or len(item) != 2
                    or any(not isinstance(value, str) or not value for value in item)):
                raise ValueError("invalid request parameter entry")
            key, value = item
            if key not in allowed or key in values:
                raise ValueError("unknown or duplicate request parameter")
            values[key] = value
            keys.append(key)
        if keys != sorted(keys) or values.get("token_id") != token_id:
            raise ValueError("request parameter ordering or token identity mismatch")

        selectors = [key for key in ("interval", "start", "as_of") if key in values]
        if len(selectors) != 1:
            raise ValueError("request must contain exactly one window selector")

        def positive_integer(key):
            raw = values.get(key)
            if (not isinstance(raw, str) or not raw.isascii() or not raw.isdecimal()
                    or str(int(raw)) != raw or int(raw) <= 0):
                raise ValueError(f"invalid persisted {key} parameter")
            return int(raw)

        selector = selectors[0]
        if selector == "interval":
            interval = values["interval"]
            if interval not in ALLOWED_INTERVALS or "end" in values:
                raise ValueError("invalid persisted interval request")
            expected_window = f"interval:{interval}"
        elif selector == "start":
            start = positive_integer("start")
            end = positive_integer("end") if "end" in values else None
            if end is not None and (end < start or end - start > MAX_WINDOW_SECONDS):
                raise ValueError("invalid persisted explicit request window")
            expected_window = f"start:{start};end:{end}"
        else:
            as_of = positive_integer("as_of")
            if any(key in values for key in ("end", "bucket_seconds", "limit")):
                raise ValueError("as_of request contains forbidden parameters")
            expected_window = f"as_of:{as_of}"

        if "bucket_seconds" in values:
            bucket = positive_integer("bucket_seconds")
            interval = values.get("interval")
            minimum = (600 if interval in {"max", "all", "1m"}
                       else 300 if interval == "1w" else 60)
            if not minimum <= bucket <= 86_400:
                raise ValueError("invalid persisted bucket_seconds parameter")
        if selector != "as_of" and "limit" not in values:
            raise ValueError("paginated request is missing its explicit page limit")
        if "limit" in values:
            limit = positive_integer("limit")
            if selector == "as_of" or limit > MAX_PAGE_SIZE:
                raise ValueError("invalid persisted page limit")
        if not isinstance(requested_window, str) or requested_window != expected_window:
            raise ValueError("requested window does not match request parameters")

    def _connect(self):
        db = sqlite3.connect(self.database_path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout = 30000")
        db.execute("PRAGMA foreign_keys = ON")
        return db

    def _initialize(self):
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = FULL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS price_datasets (
                    dataset_id TEXT PRIMARY KEY,
                    token_id TEXT NOT NULL,
                    manifest_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS price_observations (
                    dataset_id TEXT NOT NULL REFERENCES price_datasets(dataset_id),
                    timestamp INTEGER NOT NULL CHECK(timestamp > 0),
                    price TEXT NOT NULL,
                    resolution_seconds INTEGER NOT NULL CHECK(resolution_seconds > 0),
                    retrieved_at TEXT NOT NULL,
                    response_sha256 TEXT NOT NULL,
                    page_index INTEGER NOT NULL CHECK(page_index >= 0),
                    PRIMARY KEY(dataset_id, timestamp)
                );
                CREATE INDEX IF NOT EXISTS price_observations_token_time
                    ON price_datasets(token_id, dataset_id);
            """)

    @staticmethod
    def _manifest(coverage: PriceHistoryCoverage) -> dict:
        if not isinstance(coverage, PriceHistoryCoverage):
            raise PriceHistoryStoreError("coverage must be a PriceHistoryCoverage")
        if (not isinstance(coverage.token_id, str) or not coverage.token_id.strip()
                or not isinstance(coverage.requested_window, str) or not coverage.requested_window.strip()
                or type(coverage.pages) is not int or coverage.pages < 1
                or type(coverage.point_count) is not int or coverage.point_count < 1
                or type(coverage.first_timestamp) is not int or coverage.first_timestamp <= 0
                or type(coverage.last_timestamp) is not int or coverage.last_timestamp <= 0
                or coverage.first_timestamp > coverage.last_timestamp
                or type(coverage.terminal_cursor_reached) is not bool
                or not coverage.terminal_cursor_reached
                or not isinstance(coverage.response_hashes, tuple)
                or len(coverage.response_hashes) != coverage.pages
                or not isinstance(coverage.cursor_chain, tuple)
                or len(coverage.cursor_chain) != coverage.pages - 1
                or not isinstance(coverage.request_parameters, tuple)
                or not coverage.request_parameters):
            raise PriceHistoryStoreError("coverage is incomplete or internally inconsistent")
        for digest in coverage.response_hashes:
            if (not isinstance(digest, str) or len(digest) != 64
                    or any(ch not in "0123456789abcdef" for ch in digest)):
                raise PriceHistoryStoreError("invalid response hash in coverage")
        if any(not isinstance(cursor, str) or not cursor for cursor in coverage.cursor_chain):
            raise PriceHistoryStoreError("invalid cursor chain in coverage")
        if len(set(coverage.cursor_chain)) != len(coverage.cursor_chain):
            raise PriceHistoryStoreError("cursor chain contains a repeated cursor")
        parameter_keys = set()
        for item in coverage.request_parameters:
            if (not isinstance(item, tuple) or len(item) != 2
                    or any(not isinstance(value, str) or not value for value in item)
                    or item[0] in parameter_keys):
                raise PriceHistoryStoreError("invalid request parameters in coverage")
            parameter_keys.add(item[0])
        try:
            PriceHistoryDatasetStore._validate_request_parameters(
                coverage.request_parameters, coverage.token_id, coverage.requested_window
            )
        except ValueError as exc:
            raise PriceHistoryStoreError("coverage request parameters are invalid") from exc
        return {
            "token_id": coverage.token_id,
            "requested_window": coverage.requested_window,
            "pages": coverage.pages,
            "point_count": coverage.point_count,
            "first_timestamp": coverage.first_timestamp,
            "last_timestamp": coverage.last_timestamp,
            "terminal_cursor_reached": coverage.terminal_cursor_reached,
            "response_hashes": list(coverage.response_hashes),
            "cursor_chain": list(coverage.cursor_chain),
            "request_parameters": [list(item) for item in coverage.request_parameters],
        }

    def save(self, points: tuple[PriceHistoryPoint, ...],
             coverage: PriceHistoryCoverage) -> str:
        """Commit a complete result atomically; identical retries are no-ops."""
        manifest = self._manifest(coverage)
        if not isinstance(points, tuple) or len(points) != coverage.point_count:
            raise PriceHistoryStoreError("point count does not match coverage")
        timestamps = set()
        for point in points:
            if (not isinstance(point, PriceHistoryPoint)
                    or not isinstance(point.token_id, str) or not point.token_id.strip()
                    or point.token_id != coverage.token_id
                    or type(point.timestamp) is not int or point.timestamp <= 0
                    or point.timestamp in timestamps
                    or not isinstance(point.price, Decimal)
                    or not point.price.is_finite()
                    or not Decimal("0") <= point.price <= Decimal("1")
                    or type(point.resolution_seconds) is not int or point.resolution_seconds <= 0
                    or not isinstance(point.retrieved_at, datetime)
                    or point.retrieved_at.tzinfo is None
                    or point.retrieved_at.utcoffset() is None
                    or not isinstance(point.response_sha256, str)
                    or len(point.response_sha256) != 64
                    or any(ch not in "0123456789abcdef" for ch in point.response_sha256)
                    or type(point.page_index) is not int
                    or not 0 <= point.page_index < coverage.pages
                    or point.response_sha256 not in coverage.response_hashes
                    or point.response_sha256 != coverage.response_hashes[point.page_index]):
                raise PriceHistoryStoreError("observation identity or provenance is invalid")
            timestamps.add(point.timestamp)
        ordered = tuple(sorted(points, key=lambda point: point.timestamp))
        if ordered != points:
            raise PriceHistoryStoreError("observations must be in strict chronological order")
        if (points[0].timestamp != coverage.first_timestamp
                or points[-1].timestamp != coverage.last_timestamp
                or len({point.page_index for point in points}) > coverage.pages):
            raise PriceHistoryStoreError("observation boundaries do not match coverage")

        manifest["observations_sha256"] = self._observations_digest(points)
        manifest_json = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
        dataset_id = hashlib.sha256(manifest_json.encode("utf-8")).hexdigest()
        created_at = datetime.now(timezone.utc).isoformat()
        with closing(self._connect()) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
                existing = db.execute(
                    "SELECT manifest_json FROM price_datasets WHERE dataset_id = ?",
                    (dataset_id,),
                ).fetchone()
                if existing is not None:
                    if existing["manifest_json"] != manifest_json:
                        raise PriceHistoryStoreError("dataset identifier collision")
                    stored = db.execute(
                        "SELECT timestamp, price, resolution_seconds, retrieved_at, "
                        "response_sha256, page_index FROM price_observations "
                        "WHERE dataset_id = ? ORDER BY timestamp",
                        (dataset_id,),
                    ).fetchall()
                    expected = [
                        (p.timestamp, str(p.price), p.resolution_seconds,
                         p.retrieved_at.isoformat(), p.response_sha256, p.page_index)
                        for p in points
                    ]
                    actual = [tuple(row) for row in stored]
                    if actual != expected:
                        raise PriceHistoryStoreError("existing dataset differs from retry")
                    db.execute("COMMIT")
                    return dataset_id

                db.execute(
                    "INSERT INTO price_datasets(dataset_id, token_id, manifest_json, created_at) "
                    "VALUES (?, ?, ?, ?)",
                    (dataset_id, coverage.token_id, manifest_json, created_at),
                )
                db.executemany(
                    "INSERT INTO price_observations "
                    "(dataset_id, timestamp, price, resolution_seconds, retrieved_at, "
                    "response_sha256, page_index) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    [(dataset_id, p.timestamp, str(p.price), p.resolution_seconds,
                      p.retrieved_at.isoformat(), p.response_sha256, p.page_index)
                     for p in points],
                )
                db.execute("COMMIT")
                return dataset_id
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    @staticmethod
    def _observations_digest(records) -> str:
        payload = []
        for record in records:
            if isinstance(record, PriceHistoryPoint):
                values = {
                    "timestamp": record.timestamp,
                    "price": str(record.price),
                    "resolution_seconds": record.resolution_seconds,
                    "retrieved_at": record.retrieved_at.isoformat(),
                    "response_sha256": record.response_sha256,
                    "page_index": record.page_index,
                }
            else:
                values = {key: record[key] for key in (
                    "timestamp", "price", "resolution_seconds", "retrieved_at",
                    "response_sha256", "page_index",
                )}
            payload.append(values)
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _load_validated_dataset(self, dataset_id: str):
        if not isinstance(dataset_id, str) or not dataset_id:
            raise PriceHistoryStoreError("dataset_id must be a non-empty string")
        with closing(self._connect()) as db:
            dataset = db.execute(
                "SELECT token_id, manifest_json FROM price_datasets WHERE dataset_id = ?",
                (dataset_id,),
            ).fetchone()
            if dataset is None:
                return None, ()
            rows = db.execute(
                "SELECT timestamp, price, resolution_seconds, retrieved_at, "
                "response_sha256, page_index FROM price_observations "
                "WHERE dataset_id = ? ORDER BY timestamp",
                (dataset_id,),
            ).fetchall()

        try:
            manifest = json.loads(dataset["manifest_json"])
            if (not isinstance(manifest, dict)
                    or json.dumps(manifest, sort_keys=True, separators=(",", ":"))
                    != dataset["manifest_json"]
                    or hashlib.sha256(dataset["manifest_json"].encode("utf-8")).hexdigest()
                    != dataset_id):
                raise ValueError("manifest encoding or dataset identity mismatch")
            required_manifest_keys = {
                "token_id", "requested_window", "pages", "point_count",
                "first_timestamp", "last_timestamp", "terminal_cursor_reached",
                "response_hashes", "cursor_chain", "request_parameters",
            }
            allowed_manifest_keys = required_manifest_keys | {"observations_sha256"}
            if (not required_manifest_keys.issubset(manifest)
                    or not set(manifest).issubset(allowed_manifest_keys)):
                raise ValueError("manifest fields do not match the persisted dataset schema")
            requested_window = manifest["requested_window"]
            if not isinstance(requested_window, str) or not requested_window.strip():
                raise ValueError("invalid requested price-history window")
            token_id = manifest["token_id"]
            pages = manifest["pages"]
            point_count = manifest["point_count"]
            first_timestamp = manifest["first_timestamp"]
            last_timestamp = manifest["last_timestamp"]
            hashes = manifest["response_hashes"]
            cursors = manifest["cursor_chain"]
            parameters = manifest["request_parameters"]
            if (not isinstance(token_id, str) or not token_id.strip()
                    or token_id != dataset["token_id"]
                    or type(pages) is not int or pages < 1
                    or type(point_count) is not int or point_count < 1
                    or type(first_timestamp) is not int or first_timestamp <= 0
                    or type(last_timestamp) is not int or last_timestamp < first_timestamp
                    or manifest.get("terminal_cursor_reached") is not True
                    or not isinstance(hashes, list) or len(hashes) != pages
                    or any(not isinstance(value, str) or len(value) != 64
                           or any(ch not in "0123456789abcdef" for ch in value)
                           for value in hashes)
                    or not isinstance(cursors, list) or len(cursors) != pages - 1
                    or any(not isinstance(value, str) or not value for value in cursors)
                    or len(set(cursors)) != len(cursors)
                    or not isinstance(parameters, list)):
                raise ValueError("manifest schema or coverage mismatch")
            self._validate_request_parameters(parameters, token_id, requested_window)

            restored = []
            previous_timestamp = None
            for row in rows:
                timestamp = row["timestamp"]
                price_raw = row["price"]
                resolution = row["resolution_seconds"]
                retrieved_raw = row["retrieved_at"]
                digest = row["response_sha256"]
                page_index = row["page_index"]
                if (type(timestamp) is not int or timestamp <= 0
                        or type(resolution) is not int or resolution <= 0
                        or not isinstance(price_raw, str)
                        or type(page_index) is not int or not 0 <= page_index < pages
                        or not isinstance(digest, str) or digest != hashes[page_index]
                        or (previous_timestamp is not None and timestamp <= previous_timestamp)):
                    raise ValueError("invalid persisted observation identity or order")
                price = Decimal(price_raw)
                retrieved = datetime.fromisoformat(retrieved_raw)
                if (not price.is_finite() or not Decimal("0") <= price <= Decimal("1")
                        or retrieved.tzinfo is None or retrieved.utcoffset() is None
                        or timestamp > int(retrieved.timestamp())):
                    raise ValueError("invalid persisted observation value or retrieval time")
                restored.append(dict(row))
                previous_timestamp = timestamp
            if (len(restored) != point_count
                    or not restored
                    or restored[0]["timestamp"] != first_timestamp
                    or restored[-1]["timestamp"] != last_timestamp):
                raise ValueError("persisted observation count or boundary mismatch")
            if "observations_sha256" in manifest:
                expected_digest = manifest["observations_sha256"]
                if (not isinstance(expected_digest, str) or len(expected_digest) != 64
                        or any(ch not in "0123456789abcdef" for ch in expected_digest)
                        or self._observations_digest(restored) != expected_digest):
                    raise ValueError("persisted observation digest mismatch")
        except (ValueError, TypeError, KeyError, InvalidOperation, OverflowError) as exc:
            raise PriceHistoryStoreError(
                "persisted price-history dataset failed semantic integrity validation"
            ) from exc
        return manifest, tuple(restored)

    def load_manifest(self, dataset_id: str) -> dict | None:
        manifest, _ = self._load_validated_dataset(dataset_id)
        return manifest

    def load_points(self, dataset_id: str) -> tuple[dict, ...]:
        _, points = self._load_validated_dataset(dataset_id)
        return points

    def integrity_check(self) -> str:
        with closing(self._connect()) as db:
            result = db.execute("PRAGMA integrity_check").fetchone()[0]
            foreign_key_errors = db.execute("PRAGMA foreign_key_check").fetchall()
            dataset_ids = [row[0] for row in db.execute(
                "SELECT dataset_id FROM price_datasets ORDER BY dataset_id"
            ).fetchall()]
        if result != "ok" or foreign_key_errors:
            raise PriceHistoryStoreError("SQLite integrity or foreign-key check failed")
        for dataset_id in dataset_ids:
            self._load_validated_dataset(dataset_id)
        return result
