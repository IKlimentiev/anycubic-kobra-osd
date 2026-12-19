"""Private SQLite helpers for local application data."""

from __future__ import annotations

import json
import math
import sqlite3
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from typing import Any


SPOOL_STORAGE_SCHEMA_VERSION = 2
SPOOL_DOCUMENT_VERSION = 1
MAX_SPOOL_SLOTS = 2000
MAX_CATALOG_SPOOLS = 5000
MAX_CATALOG_ASSIGNMENTS = 10_000
MAX_SPOOL_EVENTS = 1000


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


def create_spool_schema(connection: sqlite3.Connection) -> None:
    """Create or migrate the normalized spool tables in the current transaction."""
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    connection.execute("CREATE TABLE IF NOT EXISTS store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    connection.execute(
        "CREATE TABLE IF NOT EXISTS spool_inventory_slots (slot_key TEXT PRIMARY KEY, payload TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS spool_catalog_spools (spool_id TEXT PRIMARY KEY, payload TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS spool_assignments (assignment_key TEXT PRIMARY KEY, payload TEXT NOT NULL)"
    )
    connection.execute(
        "CREATE TABLE IF NOT EXISTS spool_events ("
        "event_id INTEGER PRIMARY KEY, spool_id TEXT NOT NULL, occurred_at TEXT NOT NULL, "
        "event_type TEXT NOT NULL, payload TEXT NOT NULL)"
    )
    connection.execute("CREATE INDEX IF NOT EXISTS spool_events_spool_id ON spool_events(spool_id, event_id DESC)")
    connection.execute("CREATE INDEX IF NOT EXISTS spool_events_occurred_at ON spool_events(occurred_at)")

    version_row = connection.execute(
        "SELECT value FROM store_meta WHERE key = 'spool_storage_schema_version'"
    ).fetchone()
    if version_row is not None and version_row[0] == str(SPOOL_STORAGE_SCHEMA_VERSION):
        return
    if version_row is not None and version_row[0] not in {"1", str(SPOOL_STORAGE_SCHEMA_VERSION)}:
        raise sqlite3.DatabaseError("spool ledger database has an unsupported schema version")

    # Version 1 stored both complete JSON documents in this table. Import them
    # atomically before dropping the legacy table; a failed migration rolls back.
    if "documents" in tables:
        columns = {row[1] for row in connection.execute("PRAGMA table_info(documents)").fetchall()}
        if not {"key", "payload"}.issubset(columns):
            raise sqlite3.DatabaseError("legacy spool documents table has an unsupported schema")
        for key, raw in connection.execute("SELECT key, payload FROM documents").fetchall():
            if key not in {"inventory", "catalog"}:
                raise sqlite3.DatabaseError(f"legacy spool database contains an unknown document: {key}")
            try:
                payload = json.loads(raw)
            except (TypeError, json.JSONDecodeError) as exc:
                raise sqlite3.DatabaseError(f"legacy {key} document is not valid JSON") from exc
            try:
                _write_spool_document(connection, key, payload)
            except ValueError as exc:
                raise sqlite3.DatabaseError(f"legacy {key} document has an unsupported schema") from exc
        connection.execute("DROP TABLE documents")

    connection.execute(
        "INSERT INTO store_meta(key, value) VALUES('spool_storage_schema_version', ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (str(SPOOL_STORAGE_SCHEMA_VERSION),),
    )


def _has_current_spool_schema(connection: sqlite3.Connection) -> bool:
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()}
    required_tables = {
        "store_meta",
        "spool_inventory_slots",
        "spool_catalog_spools",
        "spool_assignments",
        "spool_events",
    }
    if not required_tables.issubset(tables):
        return False
    version = connection.execute("SELECT value FROM store_meta WHERE key = 'spool_storage_schema_version'").fetchone()
    if version is None or version[0] != str(SPOOL_STORAGE_SCHEMA_VERSION):
        return False
    indexes = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
    return {"spool_events_spool_id", "spool_events_occurred_at"}.issubset(indexes)


def _encoded(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _decode_rows(rows: list[tuple[str, str]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, raw in rows:
        try:
            result[key] = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as exc:
            raise sqlite3.DatabaseError("normalized spool row contains invalid JSON") from exc
    return result


def _replace_keyed_rows(
    connection: sqlite3.Connection,
    table: str,
    key_column: str,
    values: dict[str, Any],
) -> None:
    existing = _decode_rows(connection.execute(f"SELECT {key_column}, payload FROM {table}").fetchall())
    for key in existing.keys() - values.keys():
        connection.execute(f"DELETE FROM {table} WHERE {key_column} = ?", (key,))
    for key, value in values.items():
        encoded = _encoded(value)
        if existing.get(key) == value:
            continue
        connection.execute(
            f"INSERT INTO {table}({key_column}, payload) VALUES(?, ?) "
            f"ON CONFLICT({key_column}) DO UPDATE SET payload = excluded.payload",
            (key, encoded),
        )


def _set_meta(connection: sqlite3.Connection, key: str, value: str) -> None:
    connection.execute(
        "INSERT INTO store_meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def _write_spool_events(connection: sqlite3.Connection, events: list[dict[str, Any]]) -> None:
    current_rows = connection.execute("SELECT event_id, payload FROM spool_events ORDER BY event_id").fetchall()
    current = _decode_rows([(str(event_id), raw) for event_id, raw in current_rows])
    current_events = [current[str(event_id)] for event_id, _raw in current_rows if str(event_id) in current]
    overlap = 0
    for size in range(min(len(current_events), len(events)), 0, -1):
        if current_events[-size:] == events[:size]:
            overlap = size
            break
    removed_count = len(current_events) - overlap
    if removed_count:
        connection.execute(
            "DELETE FROM spool_events WHERE event_id <= ?",
            (current_rows[removed_count - 1][0],),
        )
    additions = events[overlap:]
    for event in additions:
        connection.execute(
            "INSERT INTO spool_events(spool_id, occurred_at, event_type, payload) VALUES(?, ?, ?, ?)",
            (
                str(event.get("spool_id") or ""),
                str(event.get("at") or ""),
                str(event.get("action") or ""),
                _encoded(event),
            ),
        )


def _validate_spool_document(key: str, payload: Any) -> dict[str, Any]:
    if (
        not isinstance(payload, dict)
        or type(payload.get("version")) is not int
        or payload["version"] != SPOOL_DOCUMENT_VERSION
    ):
        raise ValueError(f"{key} document has an unsupported schema")
    if key == "inventory":
        slots = payload.get("slots")
        if not isinstance(slots, dict) or len(slots) > MAX_SPOOL_SLOTS:
            raise ValueError("inventory document has invalid slots")
        if any(not isinstance(slot_key, str) or not isinstance(value, dict) for slot_key, value in slots.items()):
            raise ValueError("inventory document contains an invalid slot")
        return {"version": payload["version"], "slots": slots}
    spools, assignments, events = payload.get("spools"), payload.get("assignments"), payload.get("events")
    minimums = payload.get("minimums", [])
    if (
        not isinstance(spools, dict)
        or not isinstance(assignments, dict)
        or not isinstance(events, list)
        or len(spools) > MAX_CATALOG_SPOOLS
        or len(assignments) > MAX_CATALOG_ASSIGNMENTS
        or len(events) > MAX_SPOOL_EVENTS
        or not isinstance(minimums, list)
        or len(minimums) > 500
        or any(not isinstance(item, dict) for item in spools.values())
        or any(not isinstance(item, dict) for item in assignments.values())
        or any(not isinstance(item, dict) for item in events)
        or any(
            not isinstance(item, dict)
            or set(item) != {"material", "color", "minimum_grams"}
            or not isinstance(item.get("material"), str)
            or not isinstance(item.get("color"), str)
            or not item["material"].strip()
            or not item["color"].strip()
            or len(item["material"]) > 80
            or len(item["color"]) > 80
            or any(ord(char) < 32 or ord(char) == 127 for char in item["material"] + item["color"])
            or not isinstance(item.get("minimum_grams"), (int, float))
            or isinstance(item.get("minimum_grams"), bool)
            or not 0 < item["minimum_grams"] <= 100000
            or (isinstance(item["minimum_grams"], float) and not math.isfinite(item["minimum_grams"]))
            or Decimal(str(item["minimum_grams"])) != Decimal(str(item["minimum_grams"])).quantize(Decimal("0.1"))
            for item in minimums
        )
    ):
        raise ValueError("catalog document exceeds its supported limits or has invalid rows")
    return {
        "version": payload["version"],
        "spools": spools,
        "assignments": assignments,
        "events": events,
        "minimums": minimums,
    }


def _write_spool_document(connection: sqlite3.Connection, key: str, payload: Any) -> None:
    if key not in {"inventory", "catalog"}:
        raise ValueError(f"unsupported spool document: {key}")
    normalized = _validate_spool_document(key, payload)
    if key == "inventory":
        _replace_keyed_rows(connection, "spool_inventory_slots", "slot_key", normalized["slots"])
        _set_meta(connection, "inventory_version", str(normalized["version"]))
        return
    spools = normalized["spools"]
    assignments = normalized["assignments"]
    if any(not isinstance(key, str) for key in spools) or any(not isinstance(key, str) for key in assignments):
        raise ValueError("catalog keys must be text")
    _replace_keyed_rows(connection, "spool_catalog_spools", "spool_id", spools)
    _replace_keyed_rows(connection, "spool_assignments", "assignment_key", assignments)
    _write_spool_events(connection, normalized["events"])
    _set_meta(connection, "catalog_minimums", _encoded(normalized["minimums"]))
    _set_meta(connection, "catalog_version", str(normalized["version"]))


def _read_spool_document(connection: sqlite3.Connection, key: str) -> dict[str, Any] | None:
    if key == "inventory":
        version = connection.execute("SELECT value FROM store_meta WHERE key = 'inventory_version'").fetchone()
        if version is None:
            return None
        try:
            document_version = int(version[0])
        except ValueError as exc:
            raise sqlite3.DatabaseError("inventory document has an invalid version") from exc
        slots = _decode_rows(connection.execute("SELECT slot_key, payload FROM spool_inventory_slots").fetchall())
        return {"version": document_version, "slots": slots}
    if key == "catalog":
        version = connection.execute("SELECT value FROM store_meta WHERE key = 'catalog_version'").fetchone()
        if version is None:
            return None
        try:
            document_version = int(version[0])
        except ValueError as exc:
            raise sqlite3.DatabaseError("catalog document has an invalid version") from exc
        spools = _decode_rows(connection.execute("SELECT spool_id, payload FROM spool_catalog_spools").fetchall())
        assignments = _decode_rows(
            connection.execute("SELECT assignment_key, payload FROM spool_assignments").fetchall()
        )
        try:
            events = [
                event
                for (_event_id, raw) in connection.execute(
                    "SELECT event_id, payload FROM spool_events ORDER BY event_id"
                )
                for event in [json.loads(raw)]
                if isinstance(event, dict)
            ]
        except json.JSONDecodeError as exc:
            raise sqlite3.DatabaseError("normalized spool event contains invalid JSON") from exc
        minimums_row = connection.execute("SELECT value FROM store_meta WHERE key = 'catalog_minimums'").fetchone()
        try:
            minimums = json.loads(minimums_row[0]) if minimums_row else []
        except json.JSONDecodeError as exc:
            raise sqlite3.DatabaseError("normalized spool minimums contain invalid JSON") from exc
        try:
            return _validate_spool_document(
                "catalog",
                {
                    "version": document_version,
                    "spools": spools,
                    "assignments": assignments,
                    "events": events,
                    "minimums": minimums,
                },
            )
        except ValueError as exc:
            raise sqlite3.DatabaseError("normalized spool catalogue has an invalid schema") from exc
    return None


def read_document(path: Path, key: str) -> Any | None:
    """Read a normalized spool ledger, migrating the former JSON documents atomically."""
    with closing(connect(path)) as connection, connection:
        if not _has_current_spool_schema(connection):
            connection.execute("BEGIN IMMEDIATE")
            create_spool_schema(connection)
        return _read_spool_document(connection, key)


def write_document(path: Path, key: str, payload: Any) -> None:
    """Apply keyed spool changes and event deltas in one durable SQLite transaction."""
    with closing(connect(path)) as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        create_spool_schema(connection)
        _write_spool_document(connection, key, payload)
