"""
server/db/base.py – Abstract database client interface.

All database backends (Postgres, etc.) must implement this contract.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import List, Tuple


class DBClient(ABC):
    """Minimal synchronous interface used by the data-analysis tool layer."""

    @abstractmethod
    def execute(self, sql: str, max_rows: int = 100) -> str:
        """
        Run one or more SQL statements and return the result as a
        human-readable string (headers + rows).
        """
        ...

    @abstractmethod
    def close(self) -> None:
        """Release the underlying connection."""
        ...

    def __enter__(self) -> "DBClient":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()
