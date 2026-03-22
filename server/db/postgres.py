"""
server/db/postgres.py – Synchronous PostgreSQL client.

Uses psycopg2 so it can be called from synchronous LangGraph tool nodes
without an event-loop dependency.  A DSN string (or individual keyword
arguments) is passed at construction time.

Example
-------
    from server.db.postgres import PostgresClient

    with PostgresClient(dsn="postgresql://user:pass@localhost:5432/mydb") as db:
        print(db.execute("SELECT * FROM observatories LIMIT 5"))
"""

from __future__ import annotations

from typing import List, Optional

import psycopg2
import psycopg2.extras

from server.db.base import DBClient


class PostgresClient(DBClient):
    """
    Thin psycopg2 wrapper that satisfies the DBClient interface.

    Parameters
    ----------
    dsn:
        Full libpq connection string, e.g.:
        ``"postgresql://user:password@host:5432/database"``
    **kwargs:
        Passed directly to ``psycopg2.connect()`` when *dsn* is not supplied
        (host, port, dbname, user, password, options …).
    """

    def __init__(self, dsn: Optional[str] = None, **kwargs: object) -> None:
        connect_args = {"dsn": dsn} if dsn else kwargs
        self._conn = psycopg2.connect(**connect_args)
        self._conn.autocommit = True

    # ── Public interface ──────────────────────────────────────────────────────

    def execute(self, sql: str, max_rows: int = 100) -> str:
        """
        Execute *sql* and return the result as a formatted string.

        Multiple statements separated by semicolons are executed in sequence.
        Only the result of the last SELECT-like statement is returned.
        Non-SELECT statements (INSERT, UPDATE, CREATE, …) return a row-count
        confirmation instead.
        """
        statements = [s.strip() for s in sql.split(";") if s.strip()]
        last_output = "(no output)"

        with self._conn.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            for stmt in statements:
                cur.execute(stmt)
                if cur.description:  # SELECT-like statement
                    columns = [desc[0] for desc in cur.description]
                    rows = cur.fetchmany(max_rows)
                    last_output = self._format_table(columns, rows, max_rows)
                else:
                    last_output = f"OK — {cur.rowcount} row(s) affected."

        return last_output

    def close(self) -> None:
        """Close the underlying psycopg2 connection."""
        if self._conn and not self._conn.closed:
            self._conn.close()

    # ── Internal helpers ──────────────────────────────────────────────────────

    @staticmethod
    def _format_table(
        columns: List[str],
        rows: List[tuple],
        max_rows: int,
    ) -> str:
        """Render columns + rows as a plain-text table."""
        if not rows:
            return "(0 rows returned)"

        # Determine column widths
        widths = [len(c) for c in columns]
        for row in rows:
            for i, cell in enumerate(row):
                widths[i] = max(widths[i], len(str(cell)))

        sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"
        header = (
            "|" + "|".join(f" {c:<{widths[i]}} " for i, c in enumerate(columns)) + "|"
        )
        body_rows = [
            "|"
            + "|".join(f" {str(cell):<{widths[i]}} " for i, cell in enumerate(row))
            + "|"
            for row in rows
        ]
        note = (
            f"\n({len(rows)} rows"
            + (f", limited to {max_rows}" if len(rows) == max_rows else "")
            + ")"
        )
        return "\n".join([sep, header, sep] + body_rows + [sep]) + note
