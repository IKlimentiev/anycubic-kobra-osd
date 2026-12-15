"""Small private SQLite helpers for local application data."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any


def connect(path: Path) -> sqlite3.Connection:
    """Open a private SQLite database with durable, single-file journaling."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    connection = sqlite3.connect(path, timeout=10)
    try:
        path.chmod(0o600)
    except OSError:
        pass
    connection.execute("PRAGMA journal_mode=DELETE")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("PRAGMA busy_timeout=10000")
    return connection


def read_document(path: Path, key: str) -> Any | None:
    """Read a JSON document stored transactionally in the shared local DB."""
    with closing(connect(path)) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS documents (key TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        row = connection.execute("SELECT payload FROM documents WHERE key = ?", (key,)).fetchone()
    if row is None:
        return None
    try:
        return json.loads(row[0])
    except (TypeError, json.JSONDecodeError):
        return None


def write_document(path: Path, key: str, payload: Any) -> None:
    """Atomically replace a JSON document in the shared local DB."""
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    with closing(connect(path)) as connection, connection:
        connection.execute("CREATE TABLE IF NOT EXISTS documents (key TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        connection.execute(
            "INSERT INTO documents(key, payload) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET payload=excluded.payload",
            (key, encoded),
        )
