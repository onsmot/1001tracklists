"""Shared SQLite database context and generic base repository.

Provides thread-safe parameterized query helpers and JSON model persistence
reused by every concrete repository in :mod:`backend.storage` (DRY & DIP).
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypeVar
from collections.abc import Callable, Iterator, Sequence

logger = logging.getLogger("store")

T = TypeVar("T")


@dataclass
class DatabaseContext:
    """Shared SQLite connection, re-entrant lock, and runtime data directory paths.

    Attributes:
        conn: Open SQLite connection configured in WAL mode.
        lock: Re-entrant lock serializing database writes and reads safely.
        data_dir: Root persistent data directory (e.g. ``/app/data``).
        db_path: Full path to ``setcast.db``.
        youtube_cookies_path: Path where Netscape YouTube cookies are materialized.
        mixcloud_cookies_path: Path where Netscape Mixcloud cookies are materialized.
        tx_depth: Nesting depth of active ``transaction()`` blocks.
    """

    conn: sqlite3.Connection
    lock: threading.RLock
    data_dir: Path
    db_path: Path
    youtube_cookies_path: Path
    mixcloud_cookies_path: Path
    tx_depth: int = 0

    def commit_if_outer(self) -> None:
        """Commit immediately unless inside an enclosing ``transaction()`` block."""
        if self.tx_depth == 0:
            self.conn.commit()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Run multiple repository writes inside one atomic SQLite transaction."""
        with self.lock:
            is_outer = self.tx_depth == 0
            if is_outer:
                self.conn.execute("BEGIN")
            self.tx_depth += 1
            try:
                yield
            except BaseException:
                self.tx_depth -= 1
                if is_outer:
                    self.conn.rollback()
                raise
            else:
                self.tx_depth -= 1
                if is_outer:
                    self.conn.commit()


class BaseRepository:
    """Thread-safe base class offering reusable parameterized SQLite helpers.

    All concrete repositories inherit from ``BaseRepository`` instead of
    duplicating locking, JSON encoding/decoding, or CRUD boilerplate.
    """

    def __init__(self, ctx: DatabaseContext) -> None:
        self.ctx = ctx

    def execute_commit(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        """Execute a parameterized write statement and commit atomically."""
        with self.ctx.lock:
            cur = self.ctx.conn.execute(sql, tuple(params))
            self.ctx.commit_if_outer()
            return cur

    def fetch_one(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Row | None:
        """Execute a parameterized query and return the first row or ``None``."""
        with self.ctx.lock:
            return self.ctx.conn.execute(sql, tuple(params)).fetchone()

    def fetch_all(self, sql: str, params: Sequence[Any] = ()) -> list[sqlite3.Row]:
        """Execute a parameterized query and return all matching rows."""
        with self.ctx.lock:
            return self.ctx.conn.execute(sql, tuple(params)).fetchall()

    def get_setting_raw(self, key: str) -> str | None:
        """Fetch a raw string value from the ``settings`` key-value table."""
        row = self.fetch_one("SELECT value FROM settings WHERE key = ? LIMIT 1", (key,))
        return str(row["value"]) if row else None

    def set_setting_raw(self, key: str, value: str) -> None:
        """Upsert a raw string value into the ``settings`` key-value table."""
        self.execute_commit(
            "INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
            (key, value),
        )

    def delete_setting(self, key: str) -> None:
        """Delete a key from the ``settings`` key-value table."""
        self.execute_commit("DELETE FROM settings WHERE key = ?", (key,))

    def get_setting_json(self, key: str) -> Any:
        """Fetch and JSON-decode a value from ``settings``, returning ``None`` if absent/invalid."""
        raw = self.get_setting_raw(key)
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except Exception as exc:
            logger.warning("Corrupt JSON in settings key=%s: %s", key, exc)
            return None

    def set_setting_json(self, key: str, value: Any) -> None:
        """JSON-encode and upsert a value into ``settings``."""
        self.set_setting_raw(key, json.dumps(value, ensure_ascii=False))

    def get_json_model(
        self,
        table: str,
        pk_col: str,
        pk_value: str,
        factory: Callable[[dict[str, Any]], T],
    ) -> T | None:
        """Fetch a single JSON-serialized dataclass model from ``table`` by primary key."""
        row = self.fetch_one(
            f"SELECT data FROM {table} WHERE {pk_col} = ? LIMIT 1", (pk_value,)
        )
        if not row:
            return None
        try:
            raw = json.loads(row["data"])
            return factory(raw) if isinstance(raw, dict) else None
        except Exception as exc:
            logger.warning(
                "Corrupt JSON model table=%s %s=%s: %s", table, pk_col, pk_value, exc
            )
            return None

    def delete_by_key(self, table: str, pk_col: str, pk_value: str) -> None:
        """Delete a single row by primary key from ``table``."""
        self.execute_commit(f"DELETE FROM {table} WHERE {pk_col} = ?", (pk_value,))
