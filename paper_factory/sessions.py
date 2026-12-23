"""Durable, exactly-once Creation/Destruction session assignment."""

from __future__ import annotations

import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Literal

Orientation = Literal["creation", "destruction"]
RandBelow = Callable[[int], int]


@dataclass(frozen=True, slots=True)
class SessionAssignment:
    session_id: str
    created_at: str
    draw: int
    orientation: Orientation


class SessionStore:
    """Persist one random draw per session; retries reuse the stored draw.

    Production uses secrets.randbelow for a uniform draw. Tests can inject a
    deterministic randbelow callable. SQLite's write lock makes concurrent
    attempts for the same session idempotent across processes.
    """

    def __init__(self, database_path: str | Path, randbelow: RandBelow = secrets.randbelow):
        self.database_path = Path(database_path)
        self.randbelow = randbelow
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.database_path, timeout=30, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout = 30000")
        connection.execute("PRAGMA foreign_keys = ON")
        return connection

    def _initialize(self) -> None:
        with closing(self._connect()) as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute("PRAGMA synchronous = FULL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS sessions (
                    session_id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    draw INTEGER NOT NULL CHECK (draw BETWEEN 1 AND 3),
                    orientation TEXT NOT NULL CHECK (
                        (draw = 1 AND orientation = 'creation') OR
                        (draw IN (2, 3) AND orientation = 'destruction')
                    )
                )
                """
            )

    @staticmethod
    def _utc_timestamp(value: datetime | None) -> str:
        timestamp = value or datetime.now(timezone.utc)
        if timestamp.tzinfo is None or timestamp.utcoffset() is None:
            raise ValueError("created_at must be timezone-aware")
        return timestamp.astimezone(timezone.utc).isoformat(timespec="microseconds")

    @staticmethod
    def _to_assignment(row: sqlite3.Row) -> SessionAssignment:
        return SessionAssignment(
            session_id=row["session_id"],
            created_at=row["created_at"],
            draw=int(row["draw"]),
            orientation=row["orientation"],
        )

    def assign(self, session_id: str, created_at: datetime | None = None) -> SessionAssignment:
        """Return the persisted assignment, creating it once if absent."""
        if not isinstance(session_id, str) or not session_id.strip():
            raise ValueError("session_id must be a non-empty string")

        with closing(self._connect()) as connection:
            connection.execute("BEGIN IMMEDIATE")
            existing = connection.execute(
                "SELECT session_id, created_at, draw, orientation FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            if existing is not None:
                connection.execute("COMMIT")
                return self._to_assignment(existing)

            # randbelow(3) is uniform over 0, 1, 2; convert to the specified 1..3 draw.
            raw = self.randbelow(3)
            if isinstance(raw, bool) or not isinstance(raw, int) or raw not in (0, 1, 2):
                connection.execute("ROLLBACK")
                raise RuntimeError("random source must return an integer in [0, 2]")
            draw = raw + 1
            orientation: Orientation = "creation" if draw == 1 else "destruction"
            timestamp = self._utc_timestamp(created_at)

            connection.execute(
                "INSERT INTO sessions(session_id, created_at, draw, orientation) VALUES (?, ?, ?, ?)",
                (session_id, timestamp, draw, orientation),
            )
            connection.execute("COMMIT")
            return SessionAssignment(session_id, timestamp, draw, orientation)

    def get(self, session_id: str) -> SessionAssignment | None:
        with closing(self._connect()) as connection:
            row = connection.execute(
                "SELECT session_id, created_at, draw, orientation FROM sessions WHERE session_id = ?",
                (session_id,),
            ).fetchone()
            return self._to_assignment(row) if row is not None else None
