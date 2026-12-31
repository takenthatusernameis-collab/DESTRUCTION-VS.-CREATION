"""Page-committed, restartable Polymarket Data API v2 history acquisition.

The checkpoint store is separate from the immutable completed-dataset registry.
Each page and its opaque next cursor are committed in one SQLite transaction;
an interrupted request therefore resumes from the last committed page.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from .polymarket_history import (
    PriceHistoryCoverage, PriceHistoryError, PriceHistoryPoint,
    PriceHistoryQuery, PolymarketPriceHistoryClient, _canonical_hash, _parse_point,
)
from .polymarket_history_store import PriceHistoryDatasetStore


class PriceHistoryCheckpointError(RuntimeError):
    """Raised when a checkpoint cannot be resumed without ambiguity."""


def _trusted_aware_datetime(value: object) -> bool:
    """Check timestamp type/timezone before invoking any timezone callbacks."""
    if type(value) is not datetime:
        return False
    if type(value.tzinfo) not in (timezone, ZoneInfo):
        return False
    return value.utcoffset() is not None


@dataclass(frozen=True, slots=True)
class ResumablePriceHistoryResult:
    dataset_id: str
    points: tuple[PriceHistoryPoint, ...]
    coverage: PriceHistoryCoverage
    timestamp_gaps: tuple[tuple[int, int], ...]


class PriceHistoryCheckpointStore:
    """Atomic SQLite page checkpoint store keyed by immutable query identity."""

    def __init__(self, database_path: str | Path):
        self.database_path = Path(database_path)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.execute("PRAGMA synchronous = FULL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS history_runs (
                    run_id TEXT PRIMARY KEY,
                    token_id TEXT NOT NULL,
                    query_json TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('running','complete')),
                    next_cursor TEXT,
                    cursor_chain_json TEXT NOT NULL,
                    page_count INTEGER NOT NULL DEFAULT 0,
                    point_count INTEGER NOT NULL DEFAULT 0,
                    first_timestamp INTEGER,
                    last_timestamp INTEGER,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS history_pages (
                    run_id TEXT NOT NULL REFERENCES history_runs(run_id),
                    page_index INTEGER NOT NULL CHECK(page_index >= 0),
                    cursor_in TEXT,
                    cursor_out TEXT,
                    response_sha256 TEXT NOT NULL,
                    retrieved_at TEXT NOT NULL,
                    row_count INTEGER NOT NULL CHECK(row_count >= 0),
                    PRIMARY KEY(run_id, page_index)
                );
                CREATE TABLE IF NOT EXISTS history_points (
                    run_id TEXT NOT NULL REFERENCES history_runs(run_id),
                    timestamp INTEGER NOT NULL CHECK(timestamp > 0),
                    price TEXT NOT NULL,
                    resolution_seconds INTEGER NOT NULL CHECK(resolution_seconds > 0),
                    retrieved_at TEXT NOT NULL,
                    response_sha256 TEXT NOT NULL,
                    page_index INTEGER NOT NULL CHECK(page_index >= 0),
                    PRIMARY KEY(run_id, timestamp),
                    FOREIGN KEY(run_id, page_index)
                        REFERENCES history_pages(run_id, page_index)
                        DEFERRABLE INITIALLY DEFERRED
                );
            """)

    def _connect(self):
        db = sqlite3.connect(self.database_path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA busy_timeout = 30000")
        db.execute("PRAGMA foreign_keys = ON")
        return db

    @staticmethod
    def _validated_query(query: PriceHistoryQuery) -> PriceHistoryQuery:
        """Reconstruct caller-supplied frozen queries at persistence trust boundaries."""
        if type(query) is not PriceHistoryQuery:
            raise PriceHistoryCheckpointError("query must be an exact validated PriceHistoryQuery")
        try:
            return PriceHistoryQuery(
                token_id=query.token_id, interval=query.interval, start=query.start,
                end=query.end, as_of=query.as_of, bucket_seconds=query.bucket_seconds,
                limit=query.limit,
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise PriceHistoryCheckpointError("query failed trust-boundary validation") from exc

    @staticmethod
    def _identity(query: PriceHistoryQuery) -> tuple[str, str]:
        query = PriceHistoryCheckpointStore._validated_query(query)
        query_json = json.dumps(query.params(), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(query_json.encode("utf-8")).hexdigest(), query_json

    def _ensure_run(self, query: PriceHistoryQuery) -> str:
        query = self._validated_query(query)
        run_id, query_json = self._identity(query)
        with closing(self._connect()) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT query_json FROM history_runs WHERE run_id=?", (run_id,)).fetchone()
            if row is not None and row["query_json"] != query_json:
                db.execute("ROLLBACK")
                raise PriceHistoryCheckpointError("query identity collision")
            if row is None:
                db.execute(
                    "INSERT INTO history_runs(run_id,token_id,query_json,status,cursor_chain_json,updated_at) "
                    "VALUES(?,?,?,'running','[]',?)",
                    (run_id, query.token_id, query_json, datetime.now(timezone.utc).isoformat()),
                )
            db.execute("COMMIT")
        return run_id

    def snapshot(self, query: PriceHistoryQuery) -> dict[str, Any]:
        query = self._validated_query(query)
        run_id = self._ensure_run(query)
        with closing(self._connect()) as db:
            run = db.execute("SELECT * FROM history_runs WHERE run_id=?", (run_id,)).fetchone()
            pages = db.execute(
                "SELECT * FROM history_pages WHERE run_id=? ORDER BY page_index", (run_id,)
            ).fetchall()
            points = db.execute(
                "SELECT * FROM history_points WHERE run_id=? ORDER BY timestamp", (run_id,)
            ).fetchall()
        try:
            cursor_chain = json.loads(run["cursor_chain_json"])
            if (not isinstance(cursor_chain, list)
                    or any(not isinstance(cursor, str) or not cursor for cursor in cursor_chain)
                    or len(set(cursor_chain)) != len(cursor_chain)):
                raise ValueError("invalid cursor chain")
            if (run["status"] not in {"running", "complete"}
                    or type(run["page_count"]) is not int or run["page_count"] != len(pages)):
                raise ValueError("checkpoint status/page count mismatch")
            if type(run["point_count"]) is not int or run["point_count"] != len(points):
                raise ValueError("point count mismatch")
            if run["token_id"] != query.token_id:
                raise ValueError("token identity mismatch")

            restored_pages = []
            expected_chain = []
            page_row_counts = [0] * len(pages)
            previous_cursor = None
            for index, page in enumerate(pages):
                digest = page["response_sha256"]
                retrieved = datetime.fromisoformat(page["retrieved_at"])
                if (type(page["page_index"]) is not int or page["page_index"] != index
                        or type(page["row_count"]) is not int or page["row_count"] < 0
                        or not isinstance(digest, str) or len(digest) != 64
                        or any(char not in "0123456789abcdef" for char in digest)
                        or retrieved.tzinfo is None or retrieved.utcoffset() is None
                        or page["cursor_in"] != previous_cursor
                        or (page["cursor_out"] is not None
                            and (not isinstance(page["cursor_out"], str) or not page["cursor_out"]))):
                    raise ValueError("invalid page provenance or cursor continuity")
                if page["cursor_out"] is not None:
                    if page["cursor_out"] in expected_chain:
                        raise ValueError("cursor loop in persisted pages")
                    expected_chain.append(page["cursor_out"])
                previous_cursor = page["cursor_out"]
                restored_pages.append(dict(page))

            if (tuple(expected_chain) != tuple(cursor_chain)
                    or run["next_cursor"] != previous_cursor
                    or (run["status"] == "complete" and (not pages or previous_cursor is not None))
                    or (run["status"] == "running" and pages and previous_cursor is None)):
                raise ValueError("checkpoint cursor/status mismatch")

            restored_points = []
            previous_timestamp = None
            previous_page_index = -1
            for row in points:
                page_index = row["page_index"]
                if type(page_index) is not int or not 0 <= page_index < len(pages):
                    raise ValueError("point references an unknown page")
                page = pages[page_index]
                timestamp = row["timestamp"]
                resolution = row["resolution_seconds"]
                if (type(timestamp) is not int or timestamp <= 0
                        or type(resolution) is not int or resolution <= 0
                        or not isinstance(row["price"], str)
                        or not isinstance(row["response_sha256"], str)
                        or row["response_sha256"] != page["response_sha256"]
                        or row["retrieved_at"] != page["retrieved_at"]
                        or page_index < previous_page_index
                        or (previous_timestamp is not None and timestamp <= previous_timestamp)):
                    raise ValueError("invalid restored point identity, order or page provenance")
                price = Decimal(row["price"])
                retrieved = datetime.fromisoformat(row["retrieved_at"])
                if (not price.is_finite() or not Decimal("0") <= price <= Decimal("1")
                        or retrieved.tzinfo is None or retrieved.utcoffset() is None
                        or timestamp > int(retrieved.timestamp())
                        or (query.start is not None and timestamp < query.start)
                        or (query.end is not None and timestamp >= query.end)
                        or (query.as_of is not None and timestamp > query.as_of)):
                    raise ValueError("restored point violates price, time or query bounds")
                restored_points.append(PriceHistoryPoint(
                    query.token_id, timestamp, price, resolution, retrieved,
                    row["response_sha256"], page_index,
                ))
                page_row_counts[page_index] += 1
                previous_timestamp = timestamp
                previous_page_index = page_index

            if any(page["row_count"] != count for page, count in zip(pages, page_row_counts)):
                raise ValueError("page point count mismatch")
            first = restored_points[0].timestamp if restored_points else None
            last = restored_points[-1].timestamp if restored_points else None
            if (run["first_timestamp"] != first or run["last_timestamp"] != last
                    or (not pages and (run["next_cursor"] is not None or cursor_chain))):
                raise ValueError("checkpoint timestamp/count summary mismatch")
        except (ValueError, TypeError, KeyError, InvalidOperation, OverflowError) as exc:
            raise PriceHistoryCheckpointError(
                "persisted history checkpoint failed semantic integrity validation"
            ) from exc
        return {
            "run_id": run_id,
            "status": run["status"],
            "next_cursor": run["next_cursor"],
            "cursor_chain": tuple(cursor_chain),
            "page_count": run["page_count"],
            "point_count": run["point_count"],
            "first_timestamp": run["first_timestamp"],
            "last_timestamp": run["last_timestamp"],
            "pages": tuple(restored_pages),
            "points": tuple(restored_points),
        }

    def append_page(
        self, query: PriceHistoryQuery, *, page_index: int, cursor_in: str | None,
        cursor_out: str | None, response_sha256: str, retrieved_at: datetime,
        points: tuple[PriceHistoryPoint, ...],
    ) -> bool:
        """Atomically persist one page and its continuation cursor.

        Returns False only for an exact retry of an already committed page.
        """
        query = self._validated_query(query)
        if (type(page_index) is not int or page_index < 0
                or type(response_sha256) is not str
                or len(response_sha256) != 64
                or any(c not in "0123456789abcdef" for c in response_sha256)
                or not _trusted_aware_datetime(retrieved_at)
                or (cursor_in is not None and (type(cursor_in) is not str or not cursor_in))
                or (cursor_out is not None and (type(cursor_out) is not str or not cursor_out))):
            raise PriceHistoryCheckpointError("invalid page provenance")
        if type(points) not in (tuple, list):
            raise PriceHistoryCheckpointError("page observations must be a tuple or list")
        page_points = tuple(points)
        for point in page_points:
            if (type(point) is not PriceHistoryPoint
                    or type(point.token_id) is not str or not point.token_id.strip()
                    or type(point.timestamp) is not int or point.timestamp <= 0
                    or type(point.price) is not Decimal or not point.price.is_finite()
                    or not Decimal("0") <= point.price <= Decimal("1")
                    or type(point.resolution_seconds) is not int or point.resolution_seconds <= 0
                    or not _trusted_aware_datetime(point.retrieved_at)
                    or point.retrieved_at.isoformat() != retrieved_at.isoformat()
                    or type(point.response_sha256) is not str
                    or len(point.response_sha256) != 64
                    or any(c not in "0123456789abcdef" for c in point.response_sha256)
                    or type(point.page_index) is not int or point.page_index < 0
                    or point.token_id != query.token_id
                    or point.page_index != page_index
                    or point.response_sha256 != response_sha256
                    or point.timestamp > int(retrieved_at.timestamp())
                    or (query.start is not None and point.timestamp < query.start)
                    or (query.end is not None and point.timestamp >= query.end)
                    or (query.as_of is not None and point.timestamp > query.as_of)):
                raise PriceHistoryCheckpointError(
                    "page observations violate identity/provenance/schema"
                )
        run_id = self._ensure_run(query)
        with closing(self._connect()) as db:
            try:
                db.execute("BEGIN IMMEDIATE")
                run = db.execute("SELECT * FROM history_runs WHERE run_id=?", (run_id,)).fetchone()
                existing = db.execute(
                    "SELECT * FROM history_pages WHERE run_id=? AND page_index=?",
                    (run_id, page_index),
                ).fetchone()
                if existing is not None:
                    stored = db.execute(
                        "SELECT timestamp,price,resolution_seconds,retrieved_at,response_sha256,page_index "
                        "FROM history_points WHERE run_id=? AND page_index=? ORDER BY timestamp",
                        (run_id, page_index),
                    ).fetchall()
                    expected = [(p.timestamp,str(p.price),p.resolution_seconds,p.retrieved_at.isoformat(),
                                 p.response_sha256,p.page_index) for p in page_points]
                    actual = [tuple(row) for row in stored]
                    same = (
                        existing["cursor_in"] == cursor_in
                        and existing["cursor_out"] == cursor_out
                        and existing["response_sha256"] == response_sha256
                        and existing["retrieved_at"] == retrieved_at.isoformat()
                        and actual == expected
                    )
                    if not same:
                        raise PriceHistoryCheckpointError("conflicting retry for committed page")
                    db.execute("COMMIT")
                    return False
                if run["status"] != "running" or page_index != run["page_count"]:
                    raise PriceHistoryCheckpointError("page index/status does not match checkpoint")
                if cursor_in != run["next_cursor"]:
                    raise PriceHistoryCheckpointError("page cursor does not continue the checkpoint")
                chain = json.loads(run["cursor_chain_json"])
                if cursor_out is not None and cursor_out in chain:
                    raise PriceHistoryCheckpointError("cursor loop detected across restart")
                previous = run["last_timestamp"]
                seen = set()
                for point in page_points:
                    if (point.timestamp in seen
                            or (previous is not None and point.timestamp <= previous)):
                        raise PriceHistoryCheckpointError("page observations violate identity/provenance/order")
                    seen.add(point.timestamp)
                    previous = point.timestamp
                db.execute(
                    "INSERT INTO history_pages VALUES(?,?,?,?,?,?,?)",
                    (run_id,page_index,cursor_in,cursor_out,response_sha256,
                     retrieved_at.isoformat(),len(points)),
                )
                db.executemany(
                    "INSERT INTO history_points VALUES(?,?,?,?,?,?,?)",
                    [(run_id,p.timestamp,str(p.price),p.resolution_seconds,p.retrieved_at.isoformat(),
                      p.response_sha256,p.page_index) for p in page_points],
                )
                if cursor_out is not None:
                    chain.append(cursor_out)
                count = run["point_count"] + len(page_points)
                first = run["first_timestamp"]
                if first is None and page_points:
                    first = page_points[0].timestamp
                last = page_points[-1].timestamp if page_points else run["last_timestamp"]
                db.execute(
                    "UPDATE history_runs SET status=?,next_cursor=?,cursor_chain_json=?,page_count=?,"
                    "point_count=?,first_timestamp=?,last_timestamp=?,updated_at=? WHERE run_id=?",
                    ("complete" if cursor_out is None else "running",cursor_out,
                     json.dumps(chain,separators=(",",":")),page_index+1,count,first,last,
                     datetime.now(timezone.utc).isoformat(),run_id),
                )
                db.execute("COMMIT")
                return True
            except Exception:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise

    def integrity_check(self) -> str:
        with closing(self._connect()) as db:
            result = db.execute("PRAGMA integrity_check").fetchone()[0]
            foreign = db.execute("PRAGMA foreign_key_check").fetchall()
        if result != "ok" or foreign:
            raise PriceHistoryCheckpointError("checkpoint database integrity check failed")
        return result


class ResumablePolymarketPriceHistoryClient:
    """Resume a token history scan from its last atomically committed page."""

    def __init__(self, *, checkpoint_store: PriceHistoryCheckpointStore,
                 dataset_store: PriceHistoryDatasetStore, timeout_seconds: int = 10,
                 max_response_bytes: int = 50_000_000, opener=None):
        self.checkpoints = checkpoint_store
        self.datasets = dataset_store
        self.client = PolymarketPriceHistoryClient(
            timeout_seconds=timeout_seconds, max_response_bytes=max_response_bytes, opener=opener
        )

    def fetch_to_store(self, query: PriceHistoryQuery) -> ResumablePriceHistoryResult:
        state = self.checkpoints.snapshot(query)
        while state["status"] == "running":
            cursor_in = state["next_cursor"]
            payload = self.client._http.get_json("price_history", query.params(cursor_in))
            if not isinstance(payload, dict) or "data" not in payload:
                raise PriceHistoryError("v2 response must contain the data envelope")
            data = payload["data"]
            if data is None:
                data = []
            if not isinstance(data, list):
                raise PriceHistoryError("price-history data must be an array or null")
            digest = _canonical_hash(payload)
            retrieved_at = datetime.now(timezone.utc)
            page_index = state["page_count"]
            parsed = []
            previous = state["last_timestamp"]
            for raw in data:
                point = _parse_point(raw, token_id=query.token_id, retrieved_at=retrieved_at,
                                     response_hash=digest, page_index=page_index)
                if previous is not None and point.timestamp <= previous:
                    raise PriceHistoryError("duplicate or out-of-order timestamp across resumed pages")
                if point.timestamp > int(retrieved_at.timestamp()):
                    raise PriceHistoryError("future-dated price-history point rejected")
                if query.start is not None and point.timestamp < query.start:
                    raise PriceHistoryError("price-history point precedes requested start boundary")
                if query.end is not None and point.timestamp >= query.end:
                    raise PriceHistoryError("price-history point reaches/exceeds exclusive end boundary")
                if query.as_of is not None and point.timestamp > query.as_of:
                    raise PriceHistoryError("price-history point exceeds requested as_of boundary")
                parsed.append(point)
                previous = point.timestamp
            pagination = payload.get("pagination")
            if not isinstance(pagination, dict):
                if query.as_of is not None:
                    cursor_out = None
                else:
                    raise PriceHistoryError("paginated v2 response must contain pagination metadata")
            else:
                cursor_out = pagination.get("next_cursor")
                if cursor_out is not None and (not isinstance(cursor_out, str) or not cursor_out):
                    raise PriceHistoryError("next_cursor must be a non-empty opaque string or null")
            if cursor_out is not None and cursor_out in state["cursor_chain"]:
                raise PriceHistoryError("price-history cursor loop detected across restart")
            self.checkpoints.append_page(
                query,page_index=page_index,cursor_in=cursor_in,cursor_out=cursor_out,
                response_sha256=digest,retrieved_at=retrieved_at,points=tuple(parsed),
            )
            state = self.checkpoints.snapshot(query)

        points = state["points"]
        if not points:
            raise PriceHistoryError("price-history query returned no observations")
        pages = state["pages"]
        requested_window = (
            f"interval:{query.interval}" if query.interval is not None else
            f"start:{query.start};end:{query.end}" if query.start is not None else
            f"as_of:{query.as_of}"
        )
        coverage = PriceHistoryCoverage(
            token_id=query.token_id,requested_window=requested_window,
            pages=state["page_count"],point_count=len(points),
            first_timestamp=points[0].timestamp,last_timestamp=points[-1].timestamp,
            terminal_cursor_reached=True,
            response_hashes=tuple(p["response_sha256"] for p in pages),
            cursor_chain=state["cursor_chain"],
            request_parameters=tuple(sorted((k,str(v)) for k,v in query.params().items())),
        )
        dataset_id = self.datasets.save(points,coverage)
        gaps = ()
        if query.bucket_seconds is not None:
            gaps = tuple(
                (left.timestamp + query.bucket_seconds, right.timestamp)
                for left,right in zip(points,points[1:])
                if right.timestamp - left.timestamp > query.bucket_seconds
            )
        return ResumablePriceHistoryResult(dataset_id,points,coverage,gaps)
