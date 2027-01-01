"""Test guards that fail if large SQLite tables are materialized with fetchall()."""
from __future__ import annotations


class NoFetchAllCursor:
    def __init__(self, cursor, sql: str, guarded_tables: tuple[str, ...]):
        self._cursor = cursor
        self._sql = " ".join(sql.upper().split())
        self._guarded_tables = guarded_tables

    def fetchall(self):
        for table in self._guarded_tables:
            if table.upper() in self._sql:
                raise AssertionError(
                    f"unbounded fetchall() is forbidden for {table}: {self._sql}"
                )
        return self._cursor.fetchall()

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._cursor)

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchmany(self, size=None):
        return self._cursor.fetchmany() if size is None else self._cursor.fetchmany(size)

    def __getattr__(self, name):
        return getattr(self._cursor, name)


class NoFetchAllConnection:
    """Connection proxy that rejects fetchall() on selected large tables."""

    def __init__(self, connection, guarded_tables=(
        "gamma_pages", "gamma_events", "gamma_markets",
        "gamma_tokens", "gamma_rejected_records",
    )):
        self._connection = connection
        self._guarded_tables = tuple(guarded_tables)

    @property
    def row_factory(self):
        return self._connection.row_factory

    @row_factory.setter
    def row_factory(self, value):
        self._connection.row_factory = value

    def execute(self, sql, parameters=()):
        cursor = self._connection.execute(sql, parameters)
        return NoFetchAllCursor(cursor, sql, self._guarded_tables)

    def __getattr__(self, name):
        return getattr(self._connection, name)
