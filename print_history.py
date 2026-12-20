"""Private local print history and a small cross-source completion tracker."""

from __future__ import annotations

import csv
from contextlib import closing
import hashlib
import io
import json
import logging
import math
import os
import re
import sys
import sqlite3
import tempfile
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, TextIO

from local_store import connect


LOGGER = logging.getLogger(__name__)
HISTORY_VERSION = 1
HISTORY_DB_SCHEMA_VERSION = 2
MAX_RECORDS = 500
SESSION_CHECKPOINT_KEY = "active_print_session_v1"
SESSION_CHECKPOINT_INTERVAL_SECONDS = 30
ACTIVE_PHASES = {
    "printing",
    "paused",
    "downloading",
    "checking",
    "preheating",
    "slicing",
    "bed_leveling",
    "flow_calibration",
    "preparing",
    "heating",
    "homing",
    "calibrating",
}
TERMINAL_OUTCOMES = {
    "finished": "completed",
    "finish": "completed",
    "complete": "completed",
    "completed": "completed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "stopped": "cancelled",
    "stoped": "cancelled",
    "failed": "failed",
}
MISSING = {"", "—", "-", "none", "null"}
DURATION_PATTERN = re.compile(r"(?:(\d+)\s+(?:days?|д)\s*,?\s*)?(\d+):([0-5]\d):([0-5]\d)$", re.IGNORECASE)
GRAMS_PATTERN = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*(?:g|grams?|г|гр)\s*$", re.IGNORECASE)
MILLIMETERS_PATTERN = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*(?:mm|мм)\s*$", re.IGNORECASE)
NUMBER_PATTERN = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*$")


def normalize_session_checkpoint(value: Any) -> dict[str, Any] | None:
    """Validate the minimal private checkpoint without retaining transport identifiers."""
    if not isinstance(value, dict) or set(value) != {
        "version",
        "session_id",
        "identity_hash",
        "timeline_job_key",
        "job",
        "printer",
        "started_at",
        "last_seen_at",
        "start_observed",
        "phase",
        "progress",
        "print_time",
        "material",
        "feed_locations",
    }:
        return None
    session_id = value.get("session_id")
    identity_hash = value.get("identity_hash")
    timeline_job_key = value.get("timeline_job_key")
    if (
        value.get("version") != 1
        or not isinstance(session_id, str)
        or not re.fullmatch(r"[0-9a-f]{32}", session_id)
        or not isinstance(identity_hash, str)
        or (identity_hash and not re.fullmatch(r"[0-9a-f]{64}", identity_hash))
        or not isinstance(timeline_job_key, str)
        or (timeline_job_key and not re.fullmatch(r"[0-9a-f]{64}", timeline_job_key))
        or not isinstance(value.get("start_observed"), bool)
    ):
        return None
    started_at = _clean(value.get("started_at"), 40)
    last_seen_at = _clean(value.get("last_seen_at"), 40)
    try:
        started = datetime.fromisoformat(started_at)
        seen = datetime.fromisoformat(last_seen_at)
    except ValueError:
        return None
    if started.tzinfo is None or seen.tzinfo is None:
        return None
    raw_progress = value.get("progress")
    try:
        progress = float(raw_progress) if raw_progress is not None else None
    except (TypeError, ValueError, OverflowError):
        progress = None
    if progress is not None and (not math.isfinite(progress) or not 0 <= progress <= 100):
        progress = None
    feed_locations = _feed_locations(value.get("feed_locations"))
    return {
        "version": 1,
        "session_id": session_id,
        "identity_hash": identity_hash,
        "timeline_job_key": timeline_job_key,
        "job": _clean(value.get("job"), 240) or "—",
        "printer": _clean(value.get("printer"), 100) or "—",
        "started_at": started_at,
        "last_seen_at": last_seen_at,
        "start_observed": value["start_observed"],
        "phase": _clean(value.get("phase"), 48),
        "progress": progress,
        "print_time": _clean(value.get("print_time"), 48) or "—",
        "material": _clean(value.get("material"), 80) or "—",
        "feed_locations": list(feed_locations),
    }


def usage_grams(
    value: str, unit: str = "", *, density_g_cm3: float | None = None, diameter_mm: float = 1.75
) -> float | None:
    """Parse grams or convert a millimetre reading using entered filament density."""
    match = GRAMS_PATTERN.fullmatch(value)
    if match:
        return float(match.group(1).replace(",", "."))
    if unit.lower() in {"g", "gram", "grams", "г", "гр"} and (match := NUMBER_PATTERN.fullmatch(value)):
        return float(match.group(1).replace(",", "."))
    length = MILLIMETERS_PATTERN.fullmatch(value) or NUMBER_PATTERN.fullmatch(value)
    if unit.lower() in {"mm", "мм"} and density_g_cm3 is not None and length:
        match = length
        length_mm = float(match.group(1).replace(",", "."))
        return length_mm * math.pi * (diameter_mm / 2) ** 2 * density_g_cm3 / 1000
    return None


def history_path() -> Path:
    """Return the per-user data path without mixing history into settings."""
    if os.name == "nt":
        base = Path(os.getenv("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.getenv("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "kobra-osd" / "print-history.sqlite3"


def printer_history_path(printer_key: str) -> Path:
    """Return a stable private history file name without exposing the IP."""
    digest = hashlib.sha256(printer_key.strip().encode("utf-8")).hexdigest()[:12]
    return history_path().with_name(f"print-history-{digest}.sqlite3")


def _clean(value: Any, limit: int = 240) -> str:
    text = " ".join(str(value or "").split())
    return text[:limit]


def read_history_records(path: Path | None = None) -> tuple["PrintRecord", ...]:
    """Read private JSON/SQLite records and migrate the prior JSON store on first access."""
    source = path or history_path()
    if source.suffix.lower() in {".sqlite3", ".db"}:
        return _read_history_database(source)
    return _parse_history_json(source)


def _parse_history_json(source: Path) -> tuple["PrintRecord", ...]:
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ()
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.warning("Cannot read print history: %s", exc)
        return ()
    if not isinstance(payload, dict) or payload.get("version") != HISTORY_VERSION:
        LOGGER.warning("Ignoring unsupported print history file")
        return ()
    raw_records = payload.get("records", ())
    if not isinstance(raw_records, list):
        LOGGER.warning("Ignoring print history with invalid records list")
        return ()
    records = [PrintRecord.from_mapping(item) for item in raw_records]
    valid = [item for item in records if item is not None]
    valid.sort(key=_record_sort_value, reverse=True)
    return tuple(valid[:MAX_RECORDS])


def _read_history_database(source: Path) -> tuple["PrintRecord", ...]:
    legacy = source.with_suffix(".json")
    try:
        with closing(connect(source)) as connection, connection:
            connection.execute("BEGIN IMMEDIATE")
            _ensure_history_schema(connection)
            imported = connection.execute(
                "SELECT value FROM store_meta WHERE key = 'legacy_history_imported'"
            ).fetchone()
            if imported is None and legacy.exists():
                records = _parse_history_json(legacy)
                for record in records:
                    _insert_history_record(connection, record)
                connection.execute("INSERT INTO store_meta(key, value) VALUES('legacy_history_imported', '1')")
            rows = connection.execute(
                "SELECT payload FROM print_history ORDER BY completed_at_sort DESC, record_id DESC LIMIT ?",
                (MAX_RECORDS,),
            ).fetchall()
    except (OSError, sqlite3.DatabaseError) as exc:
        LOGGER.warning("Cannot read print history database: %s", exc)
        return ()
    records: list[PrintRecord | None] = []
    for row in rows:
        try:
            records.append(PrintRecord.from_mapping(json.loads(row[0])))
        except (TypeError, json.JSONDecodeError):
            continue
    valid = [item for item in records if item is not None]
    valid.sort(key=_record_sort_value, reverse=True)
    return tuple(valid[:MAX_RECORDS])


def _record_sort_value(record: "PrintRecord") -> str:
    completed = datetime.fromisoformat(record.completed_at)
    if completed.tzinfo is None:
        completed = completed.replace(tzinfo=UTC)
    return _timestamp_sort_value(completed)


def _timestamp_sort_value(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="microseconds")


def _ensure_history_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS print_history ("
        "record_id TEXT PRIMARY KEY, completed_at TEXT NOT NULL, payload TEXT NOT NULL)"
    )
    connection.execute("CREATE TABLE IF NOT EXISTS store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    schema_version = connection.execute("SELECT value FROM store_meta WHERE key = 'history_schema_version'").fetchone()
    if schema_version is not None and schema_version[0] not in {"1", str(HISTORY_DB_SCHEMA_VERSION)}:
        raise sqlite3.DatabaseError("print history database has an unsupported schema version")
    columns = {row[1] for row in connection.execute("PRAGMA table_info(print_history)").fetchall()}
    additions = {
        "completed_at_sort": "TEXT NOT NULL DEFAULT ''",
        "outcome": "TEXT NOT NULL DEFAULT ''",
        "printer": "TEXT NOT NULL DEFAULT ''",
        "record_source": "TEXT NOT NULL DEFAULT ''",
        "source_record_id": "TEXT NOT NULL DEFAULT ''",
    }
    for name, declaration in additions.items():
        if name not in columns:
            connection.execute(f"ALTER TABLE print_history ADD COLUMN {name} {declaration}")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS print_history_completed_at_sort ON print_history(completed_at_sort DESC)"
    )
    connection.execute("CREATE INDEX IF NOT EXISTS print_history_outcome ON print_history(outcome)")
    connection.execute("CREATE INDEX IF NOT EXISTS print_history_printer ON print_history(printer)")
    connection.execute(
        "CREATE INDEX IF NOT EXISTS print_history_source ON print_history(record_source, source_record_id)"
    )
    rows = connection.execute(
        "SELECT record_id, completed_at, payload FROM print_history WHERE completed_at_sort = ''"
    ).fetchall()
    for record_id, completed_at, payload in rows:
        try:
            record = PrintRecord.from_mapping(json.loads(payload))
            sort_value = _record_sort_value(record) if record is not None else ""
            outcome = record.outcome if record is not None else ""
            printer = record.printer if record is not None else ""
            record_source = record.record_source if record is not None else ""
            source_record_id = record.source_record_id if record is not None else ""
        except (TypeError, ValueError, json.JSONDecodeError):
            sort_value = ""
            outcome = printer = record_source = source_record_id = ""
        connection.execute(
            "UPDATE print_history SET completed_at_sort = ?, outcome = ?, printer = ?, "
            "record_source = ?, source_record_id = ? WHERE record_id = ?",
            (sort_value, outcome, printer, record_source, source_record_id, record_id),
        )
    schema_version = connection.execute("SELECT value FROM store_meta WHERE key = 'history_schema_version'").fetchone()
    if schema_version is None or schema_version[0] != str(HISTORY_DB_SCHEMA_VERSION):
        connection.execute(
            "INSERT INTO store_meta(key, value) VALUES('history_schema_version', ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (str(HISTORY_DB_SCHEMA_VERSION),),
        )


def _insert_history_record(connection: sqlite3.Connection, record: "PrintRecord") -> None:
    connection.execute(
        "INSERT INTO print_history(record_id, completed_at, completed_at_sort, outcome, printer, record_source, "
        "source_record_id, payload) VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(record_id) DO UPDATE SET completed_at = excluded.completed_at, "
        "completed_at_sort = excluded.completed_at_sort, outcome = excluded.outcome, printer = excluded.printer, "
        "record_source = excluded.record_source, source_record_id = excluded.source_record_id, payload = excluded.payload",
        (
            record.record_id,
            record.completed_at,
            _record_sort_value(record),
            record.outcome,
            record.printer,
            record.record_source,
            record.source_record_id,
            json.dumps(asdict(record), ensure_ascii=False, separators=(",", ":")),
        ),
    )


def _prune_history_connection(connection: sqlite3.Connection, *, retention_days: int) -> None:
    connection.execute("DELETE FROM print_history WHERE completed_at_sort = ''")
    if retention_days > 0:
        cutoff = _timestamp_sort_value(datetime.now(UTC) - timedelta(days=retention_days))
        connection.execute("DELETE FROM print_history WHERE completed_at_sort < ?", (cutoff,))
    connection.execute(
        "DELETE FROM print_history WHERE record_id IN ("
        "SELECT record_id FROM print_history ORDER BY completed_at_sort DESC, record_id DESC LIMIT -1 OFFSET ?) ",
        (MAX_RECORDS,),
    )


def _write_history_database(path: Path, records: list["PrintRecord"]) -> None:
    """Synchronize explicit callers without dropping/rebuilding the history table."""
    with closing(connect(path)) as connection, connection:
        _ensure_history_schema(connection)
        identifiers = {item.record_id for item in records}
        if identifiers:
            placeholders = ",".join("?" for _ in identifiers)
            connection.execute(f"DELETE FROM print_history WHERE record_id NOT IN ({placeholders})", tuple(identifiers))
        else:
            connection.execute("DELETE FROM print_history")
        for item in records:
            _insert_history_record(connection, item)


def write_history_csv(records: tuple["PrintRecord", ...], stream: TextIO) -> None:
    """Write UTF-8 CSV without record IDs or connection details; retain verified local spool links."""
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(
        (
            "completed_at_utc",
            "started_at_utc",
            "start_observed",
            "outcome",
            "record_source",
            "job",
            "print_time",
            "material",
            "material_usage",
            "material_usage_unit",
            "material_usage_source",
            "feed_unit",
            "feed_slot",
            "feed_locations",
            "feed_spool_ids",
            "measured_energy_kwh",
            "electricity_cost",
            "electricity_currency",
            "material_cost",
            "material_currency",
            "unknown_cost_parts",
            "printer",
            "progress",
        )
    )
    for record in records:
        writer.writerow(
            (
                record.completed_at,
                record.started_at or "",
                "" if record.start_observed is None else str(record.start_observed).lower(),
                record.outcome,
                record.record_source,
                record.job,
                record.print_time,
                record.material,
                record.material_usage,
                record.material_usage_unit,
                record.material_usage_source,
                record.feed_unit if record.feed_unit is not None else "",
                record.feed_slot if record.feed_slot is not None else "",
                ";".join(record.feed_locations),
                ";".join(f"{location}={spool_id}" for location, spool_id in record.feed_spool_ids),
                record.measured_energy_kwh,
                record.electricity_cost,
                record.electricity_currency,
                record.material_cost,
                record.material_currency,
                ";".join(
                    component
                    for component, known in (
                        ("electricity", bool(record.electricity_cost and record.electricity_currency)),
                        ("material", bool(record.material_cost and record.material_currency)),
                    )
                    if not known
                ),
                record.printer,
                "" if record.progress is None else f"{record.progress:g}",
            )
        )


def summarize_history(records: tuple["PrintRecord", ...]) -> dict[str, Any]:
    """Return deterministic aggregate counts and only parseable duration totals."""
    outcomes = {name: 0 for name in ("completed", "cancelled", "failed", "interrupted")}
    durations: list[int] = []
    timestamps: list[datetime] = []
    materials: dict[str, dict[str, Any]] = {}
    feeders: dict[str, dict[str, Any]] = {}
    spools: dict[str, dict[str, Any]] = {}
    record_sources = {"printer": 0, "cloud": 0}
    multi_feeder_records = 0
    raw_usage_records = 0
    gram_usage_records = 0
    millimeter_usage_records = 0
    energy_kwh_total = Decimal("0")
    energy_kwh_records = 0
    electricity_costs: dict[str, Decimal] = {}
    electricity_cost_records = 0
    material_costs: dict[str, Decimal] = {}
    material_cost_records = 0
    for record in records:
        outcomes[record.outcome] += 1
        if record.record_source in record_sources:
            record_sources[record.record_source] += 1
        measured_energy = _bounded_decimal_text(record.measured_energy_kwh)
        if measured_energy:
            energy_kwh_total += Decimal(measured_energy)
            energy_kwh_records += 1
        for amount_text, currency, totals, count_name in (
            (record.electricity_cost, record.electricity_currency, electricity_costs, "electricity"),
            (record.material_cost, record.material_currency, material_costs, "material"),
        ):
            amount = _bounded_decimal_text(amount_text)
            code = _currency_code(currency)
            if amount and code:
                totals[code] = totals.get(code, Decimal("0")) + Decimal(amount)
                if count_name == "electricity":
                    electricity_cost_records += 1
                else:
                    material_cost_records += 1
        if len(record.feed_locations) > 1:
            multi_feeder_records += 1
        material = record.material.strip()
        if record.material_usage.strip() not in MISSING:
            raw_usage_records += 1
        amount, unit = _reported_usage(record.material_usage, record.material_usage_unit)
        if unit == "g":
            gram_usage_records += 1
        elif unit == "mm":
            millimeter_usage_records += 1
        ambiguous_feeders = len(record.feed_locations) > 1
        if material and material not in {"—", "-"}:
            aggregate = materials.setdefault(
                material,
                {
                    "records": 0,
                    "usage_records": 0,
                    "usage_grams": 0.0,
                    "usage_mm_records": 0,
                    "usage_mm": 0.0,
                    "unattributed_records": 0,
                },
            )
            aggregate["records"] += 1
            if ambiguous_feeders:
                aggregate["unattributed_records"] += 1
            elif unit == "g":
                aggregate["usage_records"] += 1
                aggregate["usage_grams"] += amount
            elif unit == "mm":
                aggregate["usage_mm_records"] += 1
                aggregate["usage_mm"] += amount
        feeder_key = _single_feeder_key(record)
        if feeder_key and not ambiguous_feeders and unit in {"g", "mm"}:
            slot_total = feeders.setdefault(
                feeder_key,
                {"records": 0, "usage_records": 0, "usage_grams": 0.0, "usage_mm_records": 0, "usage_mm": 0.0},
            )
            slot_total["records"] += 1
            if unit == "g":
                slot_total["usage_records"] += 1
                slot_total["usage_grams"] += amount
            else:
                slot_total["usage_mm_records"] += 1
                slot_total["usage_mm"] += amount
        for location, spool_id in record.feed_spool_ids:
            spool_total = spools.setdefault(
                spool_id,
                {
                    "records": 0,
                    "usage_records": 0,
                    "usage_grams": 0.0,
                    "usage_mm_records": 0,
                    "usage_mm": 0.0,
                    "unattributed_records": 0,
                },
            )
            spool_total["records"] += 1
            if ambiguous_feeders or record.start_observed is not True or record.feed_locations != (location,):
                spool_total["unattributed_records"] += 1
            elif unit == "g":
                spool_total["usage_records"] += 1
                spool_total["usage_grams"] += amount
            elif unit == "mm":
                spool_total["usage_mm_records"] += 1
                spool_total["usage_mm"] += amount
            else:
                spool_total["unattributed_records"] += 1
        match = DURATION_PATTERN.fullmatch(record.print_time.strip())
        if match and record.outcome != "interrupted":
            days, hours, minutes, seconds = match.groups()
            durations.append(int(days or 0) * 86400 + int(hours) * 3600 + int(minutes) * 60 + int(seconds))
        try:
            timestamp = datetime.fromisoformat(record.completed_at)
            if timestamp.tzinfo is None:
                timestamp = timestamp.replace(tzinfo=UTC)
            timestamps.append(timestamp.astimezone(UTC))
        except ValueError:
            continue
    return {
        "record_count": len(records),
        "outcomes": outcomes,
        "record_sources": record_sources,
        "completed_at_utc": {
            "oldest": min(timestamps).isoformat(timespec="seconds") if timestamps else None,
            "newest": max(timestamps).isoformat(timespec="seconds") if timestamps else None,
        },
        "print_duration": {
            "known_records": len(durations),
            "unknown_records": len(records) - len(durations),
            "known_total_seconds": sum(durations) if durations else None,
        },
        "data_coverage": {
            "material_records": sum(1 for record in records if record.material.strip().casefold() not in MISSING),
            "duration_records": len(durations),
            "reported_usage_records": raw_usage_records,
            "usage_in_grams_records": gram_usage_records,
            "usage_in_millimeters_records": millimeter_usage_records,
            "total_records": len(records),
        },
        "materials": _finalize_usage_groups({key: materials[key] for key in sorted(materials, key=str.casefold)}),
        "feeders": _finalize_usage_groups({key: feeders[key] for key in sorted(feeders)}),
        "spools": _finalize_usage_groups({key: spools[key] for key in sorted(spools)}),
        "multi_feeder_records": multi_feeder_records,
        "costs": {
            "measured_energy": {
                "known_records": energy_kwh_records,
                "unknown_records": len(records) - energy_kwh_records,
                "total_kwh": _bounded_decimal_text(energy_kwh_total),
            },
            "electricity_estimates": {
                "known_records": electricity_cost_records,
                "unknown_records": len(records) - electricity_cost_records,
                "totals_by_currency": {
                    code: format(amount.quantize(Decimal("0.01")), ".2f")
                    for code, amount in sorted(electricity_costs.items())
                },
            },
            "material_estimates": {
                "known_records": material_cost_records,
                "unknown_records": len(records) - material_cost_records,
                "totals_by_currency": {
                    code: format(amount.quantize(Decimal("0.01")), ".2f")
                    for code, amount in sorted(material_costs.items())
                },
            },
        },
    }


def _reported_usage(value: str, unit: str) -> tuple[float | None, str]:
    """Return a raw supported quantity and its explicit unit without conversion."""
    grams = usage_grams(value, unit)
    if grams is not None:
        return grams, "g"
    if unit.lower() in {"mm", "мм"} and (match := MILLIMETERS_PATTERN.fullmatch(value)):
        return float(match.group(1).replace(",", ".")), "mm"
    if unit.lower() in {"mm", "мм"} and (match := NUMBER_PATTERN.fullmatch(value)):
        return float(match.group(1).replace(",", ".")), "mm"
    return None, ""


def _single_feeder_key(record: "PrintRecord") -> str:
    if len(record.feed_locations) == 1:
        location = record.feed_locations[0]
        match = re.fullmatch(r"ace:(\d+):(\d+)", location)
        if match:
            return f"ACE {match.group(1)} · slot {match.group(2)}"
        return "External holder" if location == "external" else ""
    if not record.feed_locations and record.feed_unit is not None and record.feed_slot is not None:
        return f"ACE {record.feed_unit} · slot {record.feed_slot}"
    return ""


def _finalize_usage_groups(groups: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    finalized: dict[str, dict[str, Any]] = {}
    for name, values in groups.items():
        item = dict(values)
        if not item.get("usage_records", 0):
            item["usage_grams"] = None
        if not item.get("usage_mm_records", 0):
            item["usage_mm"] = None
        finalized[name] = item
    return finalized


def write_history_summary_csv(
    summary: dict[str, Any], stream: TextIO, imported_usage: dict[str, Any] | None = None
) -> None:
    """Write summary metrics as a flat CSV with explicit units and provenance."""
    writer = csv.writer(stream, lineterminator="\n")
    writer.writerow(("section", "name", "records", "value", "unit", "source"))
    total = summary.get("record_count", 0)
    writer.writerow(("summary", "total", total, total, "prints", "local print history"))
    date_range = summary.get("completed_at_utc", {})
    writer.writerow(("summary", "oldest_completion", "", date_range.get("oldest") or "", "UTC", "local print history"))
    writer.writerow(("summary", "newest_completion", "", date_range.get("newest") or "", "UTC", "local print history"))
    for outcome, count in sorted(summary.get("outcomes", {}).items()):
        writer.writerow(("outcomes", outcome, count, count, "prints", "local print history"))
    for source, count in sorted(summary.get("record_sources", {}).items()):
        writer.writerow(("sources", source, count, count, "prints", f"{source} history records"))
    duration = summary.get("print_duration", {})
    writer.writerow(
        (
            "duration",
            "known_total",
            duration.get("known_records", 0),
            duration.get("known_total_seconds"),
            "seconds",
            "parsed from recorded print_time",
        )
    )
    unknown_durations = duration.get("unknown_records", 0)
    writer.writerow(("duration", "unknown", unknown_durations, unknown_durations, "prints", "local print history"))
    coverage = summary.get("data_coverage", {})
    for key, label in (
        ("material_records", "material"),
        ("duration_records", "duration"),
        ("reported_usage_records", "reported_usage"),
        ("usage_in_grams_records", "usage_in_grams"),
        ("usage_in_millimeters_records", "usage_in_millimeters"),
    ):
        count = coverage.get(key, 0)
        writer.writerow(("coverage", label, count, count, "prints", "local print history"))
    unknown_usage = max(
        0,
        summary.get("record_count", 0)
        - coverage.get("usage_in_grams_records", 0)
        - coverage.get("usage_in_millimeters_records", 0),
    )
    writer.writerow(("coverage", "unknown_usage", unknown_usage, unknown_usage, "prints", "local print history"))
    for section in ("materials", "feeders", "spools"):
        for name, values in sorted(summary.get(section, {}).items(), key=lambda item: item[0].casefold()):
            gram_records = values.get("usage_records", 0)
            writer.writerow(
                (
                    section,
                    name,
                    gram_records,
                    values.get("usage_grams", 0) if gram_records else "",
                    "grams",
                    "reported printer usage",
                )
            )
            if values.get("unattributed_records", 0):
                count = values["unattributed_records"]
                writer.writerow(
                    (
                        section,
                        f"{name} (unattributed multi-feeder usage)",
                        count,
                        count,
                        "prints",
                        "reported usage not allocated across feed locations",
                    )
                )
            millimeter_records = values.get("usage_mm_records", 0)
            writer.writerow(
                (
                    section,
                    name,
                    millimeter_records,
                    values.get("usage_mm", 0) if millimeter_records else "",
                    "millimeters",
                    "reported printer usage",
                )
            )
    writer.writerow(
        (
            "coverage",
            "multi_feeder_records",
            summary.get("multi_feeder_records", 0),
            summary.get("multi_feeder_records", 0),
            "prints",
            "local print history",
        )
    )
    costs = summary.get("costs", {})
    energy = costs.get("measured_energy", {})
    writer.writerow(
        (
            "costs",
            "measured_energy_total",
            energy.get("known_records", 0),
            energy.get("total_kwh") or "",
            "kWh",
            "two observed Home Assistant cumulative readings per print",
        )
    )
    writer.writerow(
        (
            "costs",
            "unknown_energy",
            energy.get("unknown_records", total),
            energy.get("unknown_records", total),
            "prints",
            "missing, reset, changed, or recovered boundary reading",
        )
    )
    for section, key in (("electricity_estimates", "electricity"), ("material_estimates", "material")):
        component = costs.get(section, {})
        writer.writerow(
            (
                "costs",
                f"unknown_{key}_cost",
                component.get("unknown_records", total),
                component.get("unknown_records", total),
                "prints",
                "cost unavailable; no currency conversion",
            )
        )
        for currency, amount in sorted(component.get("totals_by_currency", {}).items()):
            writer.writerow(
                ("costs", f"{key}_estimate", component.get("known_records", 0), amount, currency, "local print history")
            )
    if imported_usage:
        for material, values in sorted(
            imported_usage.get("materials", {}).items(), key=lambda item: item[0].casefold()
        ):
            for source in values.get("sources", ()):
                for key, unit, count_key in (
                    ("usage_g", "grams", "usage_g_records"),
                    ("usage_mm", "millimeters", "usage_mm_records"),
                ):
                    count = source.get(count_key, 0)
                    writer.writerow(
                        (
                            "imported_material_usage",
                            material,
                            count,
                            source.get(key) if count else "",
                            unit,
                            f"user-attributed {source['source_type']} import: {source['source']}",
                        )
                    )


def filter_history_records(
    records: tuple["PrintRecord", ...],
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    outcome: str = "",
    material: str = "",
    printer: str = "",
    job: str = "",
) -> tuple["PrintRecord", ...]:
    """Filter records by inclusive completion range and exact categorical values."""
    selected: list[PrintRecord] = []
    for record in records:
        try:
            completed = datetime.fromisoformat(record.completed_at)
            if completed.tzinfo is None:
                completed = completed.replace(tzinfo=UTC)
            completed = completed.astimezone(UTC)
        except ValueError:
            continue
        if since is not None and completed < since:
            continue
        if until is not None and completed > until:
            continue
        if outcome and record.outcome.casefold() != outcome.casefold():
            continue
        if material and record.material.casefold() != material.casefold():
            continue
        if printer and record.printer.casefold() != printer.casefold():
            continue
        if job and job.casefold() not in record.job.casefold():
            continue
        selected.append(record)
    return tuple(selected)


def export_history_csv(destination: Path, records: tuple["PrintRecord", ...]) -> None:
    """Atomically export history to a new owner-only CSV file."""
    content = io.StringIO(newline="")
    write_history_csv(records, content)
    destination = destination.expanduser()
    protected_paths = {history_path().resolve(), history_path().with_suffix(".json").resolve()}
    if destination.resolve() in protected_paths:
        raise ValueError("CSV destination cannot replace the print history file")
    temporary_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary_path = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), 0o600)
            except (AttributeError, OSError):
                try:
                    temporary_path.chmod(0o600)
                except OSError:
                    pass
            stream.write(content.getvalue())
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, destination)
        temporary_path = None
        try:
            destination.chmod(0o600)
        except OSError:
            pass
        try:
            directory_fd = os.open(destination.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError:
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


@dataclass(frozen=True)
class PrintRecord:
    record_id: str
    job: str
    outcome: str
    completed_at: str
    print_time: str = "—"
    material: str = "—"
    material_usage: str = "—"
    printer: str = "—"
    progress: float | None = None
    feed_unit: int | None = None
    feed_slot: int | None = None
    material_usage_unit: str = ""
    material_usage_source: str = ""
    feed_locations: tuple[str, ...] = ()
    start_observed: bool | None = None
    started_at: str = ""
    feed_spool_ids: tuple[tuple[str, str], ...] = ()
    record_source: str = "printer"
    source_record_id: str = ""
    source_created_at: str = ""
    source_finished_at: str = ""
    measured_energy_kwh: str = ""
    electricity_cost: str = ""
    electricity_currency: str = ""
    material_cost: str = ""
    material_currency: str = ""
    energy_tracking_enabled: bool = False

    @classmethod
    def from_mapping(cls, value: Any) -> "PrintRecord | None":
        if not isinstance(value, dict):
            return None
        try:
            raw_progress = value.get("progress")
            progress = float(raw_progress) if raw_progress is not None else None
            if progress is not None and not math.isfinite(progress):
                progress = None
            record = cls(
                record_id=_clean(value.get("record_id"), 80),
                job=_clean(value.get("job"), 240) or "—",
                outcome=_clean(value.get("outcome"), 24),
                completed_at=_clean(value.get("completed_at"), 40),
                started_at=_clean(value.get("started_at"), 40),
                print_time=_clean(value.get("print_time"), 48) or "—",
                material=_clean(value.get("material"), 80) or "—",
                material_usage=_clean(value.get("material_usage"), 80) or "—",
                material_usage_unit=_clean(value.get("material_usage_unit"), 8).lower(),
                material_usage_source=_clean(value.get("material_usage_source"), 16).lower(),
                printer=_clean(value.get("printer"), 100) or "—",
                progress=progress,
                feed_unit=_bounded_optional_int(value.get("feed_unit")),
                feed_slot=_bounded_optional_int(value.get("feed_slot")),
                feed_locations=_feed_locations(value.get("feed_locations")),
                feed_spool_ids=_feed_spool_ids(value.get("feed_spool_ids")),
                start_observed=(value.get("start_observed") if isinstance(value.get("start_observed"), bool) else None),
                record_source=(
                    _clean(value.get("record_source"), 16).lower()
                    if _clean(value.get("record_source"), 16).lower() in {"printer", "cloud"}
                    else "printer"
                ),
                source_record_id=_clean(value.get("source_record_id"), 80),
                source_created_at=_clean(value.get("source_created_at"), 80),
                source_finished_at=_clean(value.get("source_finished_at"), 80),
                measured_energy_kwh=_bounded_decimal_text(value.get("measured_energy_kwh")),
                electricity_cost=_bounded_decimal_text(value.get("electricity_cost"), places=2),
                electricity_currency=_currency_code(value.get("electricity_currency")),
                material_cost=_bounded_decimal_text(value.get("material_cost"), places=2),
                material_currency=_currency_code(value.get("material_currency")),
                energy_tracking_enabled=(
                    value.get("energy_tracking_enabled")
                    if isinstance(value.get("energy_tracking_enabled"), bool)
                    else False
                ),
            )
            datetime.fromisoformat(record.completed_at)
            if record.started_at:
                datetime.fromisoformat(record.started_at)
            if not record.record_id or record.outcome not in {"completed", "cancelled", "failed", "interrupted"}:
                return None
            if record.progress is not None:
                object.__setattr__(record, "progress", max(0.0, min(100.0, record.progress)))
            return record
        except (KeyError, TypeError, ValueError, OverflowError):
            return None


class PrintHistoryStore:
    """Read and atomically update bounded owner-only SQLite or explicit JSON history."""

    def __init__(self, path: Path | None = None, retention_days: int = 180):
        self.path = path or history_path()
        self.retention_days = retention_days
        self._records = self._read()
        try:
            if self.path.exists():
                self.path.chmod(0o600)
                self.path.parent.chmod(0o700)
        except OSError:
            pass
        if self._is_database():
            self._prune_database()
            self._records = self._read()
        elif self._prune():
            self._write()

    @property
    def records(self) -> tuple[PrintRecord, ...]:
        return tuple(self._records)

    def reload(self) -> tuple[PrintRecord, ...]:
        """Refresh the in-memory view after another local process writes history."""
        self._records = self._read()
        return tuple(self._records)

    def active_session_checkpoint(self) -> dict[str, Any] | None:
        """Load a validated active-job checkpoint from the SQLite history store."""
        if not self._is_database() or not self.path.exists():
            return None
        try:
            with closing(connect(self.path)) as connection, connection:
                _ensure_history_schema(connection)
                row = connection.execute(
                    "SELECT value FROM store_meta WHERE key = ?", (SESSION_CHECKPOINT_KEY,)
                ).fetchone()
            value = json.loads(row[0]) if row is not None else None
        except (OSError, sqlite3.DatabaseError, json.JSONDecodeError) as exc:
            LOGGER.warning("Cannot read active print checkpoint: %s", type(exc).__name__)
            return None
        return normalize_session_checkpoint(value)

    def save_session_update(self, record: PrintRecord | None, checkpoint: dict[str, Any] | None) -> None:
        """Commit one observed record and its replacement checkpoint atomically."""
        normalized = normalize_session_checkpoint(checkpoint) if checkpoint is not None else None
        if checkpoint is not None and normalized is None:
            raise ValueError("active print checkpoint is invalid")
        if not self._is_database():
            if record is not None:
                self.add(record)
            return
        with closing(connect(self.path)) as connection, connection:
            _ensure_history_schema(connection)
            if record is not None:
                _insert_history_record(connection, record)
            if normalized is None:
                connection.execute("DELETE FROM store_meta WHERE key = ?", (SESSION_CHECKPOINT_KEY,))
            else:
                connection.execute(
                    "INSERT INTO store_meta(key, value) VALUES(?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (
                        SESSION_CHECKPOINT_KEY,
                        json.dumps(normalized, ensure_ascii=False, separators=(",", ":")),
                    ),
                )
            if record is not None:
                _prune_history_connection(connection, retention_days=self.retention_days)
        if record is not None:
            self._records = self._read()
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def add(self, record: PrintRecord) -> None:
        if self._is_database():
            with closing(connect(self.path)) as connection, connection:
                _ensure_history_schema(connection)
                _insert_history_record(connection, record)
                _prune_history_connection(connection, retention_days=self.retention_days)
            self._records = self._read()
            return
        self._records = [record, *[item for item in self._records if item.record_id != record.record_id]]
        self._records = self._records[:MAX_RECORDS]
        self._prune()
        self._write()

    def clear(self) -> None:
        if self._is_database():
            with closing(connect(self.path)) as connection, connection:
                _ensure_history_schema(connection)
                connection.execute("DELETE FROM print_history")
            self._records = []
            return
        self._records = []
        self._write()

    def set_retention(self, days: int) -> None:
        self.retention_days = days
        if self._is_database():
            self._prune_database()
            self._records = self._read()
            return
        if self._prune():
            self._write()

    def _is_database(self) -> bool:
        return self.path.suffix.lower() in {".sqlite3", ".db"}

    def _prune_database(self) -> bool:
        with closing(connect(self.path)) as connection, connection:
            _ensure_history_schema(connection)
            before = connection.execute("SELECT COUNT(*) FROM print_history").fetchone()[0]
            _prune_history_connection(connection, retention_days=self.retention_days)
            after = connection.execute("SELECT COUNT(*) FROM print_history").fetchone()[0]
        return before != after

    def _read(self) -> list[PrintRecord]:
        return list(read_history_records(self.path))

    def _prune(self) -> bool:
        before = len(self._records)
        if self.retention_days > 0:
            cutoff = datetime.now(UTC) - timedelta(days=self.retention_days)
            retained = []
            for record in self._records:
                try:
                    completed = datetime.fromisoformat(record.completed_at)
                    if completed.tzinfo is None:
                        completed = completed.replace(tzinfo=UTC)
                except ValueError:
                    continue
                if completed >= cutoff:
                    retained.append(record)
            self._records = retained
        self._records = self._records[:MAX_RECORDS]
        return before != len(self._records)

    def _write(self) -> None:
        if self._is_database():
            _write_history_database(self.path, self._records)
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            self.path.parent.chmod(0o700)
        except OSError:
            pass
        payload = {"version": HISTORY_VERSION, "records": [asdict(item) for item in self._records]}
        temporary = self.path.with_suffix(".tmp")
        encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        with temporary.open("wb") as stream:
            stream.write(encoded)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        temporary.replace(self.path)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass
        try:
            directory_fd = os.open(self.path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError:
            directory_fd = None
        if directory_fd is not None:
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)


class PrintHistoryTracker:
    """Turn observed active-to-terminal Snapshot transitions into one record."""

    def __init__(
        self,
        assignment_provider: Callable[[], dict[str, tuple[str, str]]] | None = None,
        *,
        checkpoint: dict[str, Any] | None = None,
    ):
        self._active_key: tuple[str, str, str] | None = None
        self._active_snapshot: Any = None
        self._active_feed_locations: set[str] = set()
        self._active_started_at = ""
        self._active_start_observed = False
        self._active_session_id = ""
        self._active_identity_hash = ""
        self._active_timeline_job_key = ""
        self._active_last_seen_at = ""
        self._last_observed_active: bool | None = None
        self._assignment_provider = assignment_provider
        self._active_assignment_snapshot: dict[str, tuple[str, str]] = {}
        self._seen_events: set[tuple[Any, ...]] = set()
        self._pending_checkpoint = normalize_session_checkpoint(checkpoint)
        self._checkpoint_force = False
        self._checkpoint_written_at: float | None = None
        self._timeline_recovery: tuple[str, str, bool] | None = None
        self._energy_start_transition = ""

    @property
    def active_session_id(self) -> str:
        return self._active_session_id

    def take_energy_start_transition(self) -> str:
        """Return the ID of a newly observed session, excluding recovered checkpoints."""
        session_id, self._energy_start_transition = self._energy_start_transition, ""
        return session_id

    def set_timeline_job_key(self, job_key: str) -> None:
        self._active_timeline_job_key = job_key if re.fullmatch(r"[0-9a-f]{64}", job_key or "") else ""

    def take_timeline_recovery(self) -> tuple[str, str, bool] | None:
        recovery, self._timeline_recovery = self._timeline_recovery, None
        return recovery

    def take_checkpoint_update(self, *, monotonic_now: float | None = None) -> tuple[bool, dict[str, Any] | None]:
        """Return a checkpoint write at session start, transition, or at most every 30 seconds."""
        now = time.monotonic() if monotonic_now is None else monotonic_now
        if self._checkpoint_force:
            self._checkpoint_force = False
            self._checkpoint_written_at = now
            return True, self._make_active_checkpoint() if self._active_snapshot is not None else None
        if self._active_snapshot is not None and (
            self._checkpoint_written_at is None
            or now - self._checkpoint_written_at >= SESSION_CHECKPOINT_INTERVAL_SECONDS
        ):
            self._checkpoint_written_at = now
            return True, self._make_active_checkpoint()
        return False, None

    @staticmethod
    def _value(value: Any) -> str:
        text = _clean(value, 240)
        return "" if text.lower() in MISSING else text

    @classmethod
    def _identity(cls, snapshot: Any) -> tuple[str, str, str]:
        task_id = cls._value(getattr(snapshot, "task_id", ""))
        job = cls._value(getattr(snapshot, "job", ""))
        printer = (
            cls._value(getattr(snapshot, "ip", ""))
            or cls._value(getattr(snapshot, "printer_name", ""))
            or cls._value(getattr(snapshot, "model", ""))
        )
        return (printer, task_id if task_id else job, job)

    @classmethod
    def _identity_hash(cls, snapshot: Any, identity_scope: str) -> str:
        task_id = cls._value(getattr(snapshot, "task_id", ""))
        if not task_id:
            return ""
        payload = json.dumps(
            [identity_scope, *cls._identity(snapshot)], ensure_ascii=False, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()

    @classmethod
    def _fresh_reconciliation_state(cls, snapshot: Any) -> bool:
        if not bool(getattr(snapshot, "connected", False)):
            return False
        return bool(
            cls._value(getattr(snapshot, "raw_status", ""))
            or cls._value(getattr(snapshot, "raw_phase", ""))
            or cls._value(getattr(snapshot, "phase", ""))
            or getattr(snapshot, "status_code", None) is not None
        )

    @classmethod
    def _is_active(cls, snapshot: Any) -> bool:
        if not cls._value(getattr(snapshot, "job", "")):
            return False
        phase = cls._value(getattr(snapshot, "phase", "")).lower().replace(" ", "_")
        raw_status = cls._value(getattr(snapshot, "raw_status", "")).lower().replace(" ", "_")
        raw_phase = cls._value(getattr(snapshot, "raw_phase", "")).lower().replace(" ", "_")
        status = cls._value(getattr(snapshot, "status", ""))
        return (
            phase in ACTIVE_PHASES
            or raw_status in ACTIVE_PHASES
            or raw_phase in ACTIVE_PHASES
            or status in {"Печать", "Пауза", "Printing", "Paused"}
        )

    @classmethod
    def _outcome(cls, snapshot: Any) -> str:
        candidates = (
            getattr(snapshot, "terminal_reason", ""),
            getattr(snapshot, "raw_status", ""),
            getattr(snapshot, "raw_phase", ""),
        )
        for value in candidates:
            token = cls._value(value).lower().replace(" ", "_")
            if token in TERMINAL_OUTCOMES:
                return TERMINAL_OUTCOMES[token]
        status = cls._value(getattr(snapshot, "status", ""))
        return {
            "Завершено": "completed",
            "Отменено": "cancelled",
            "Ошибка": "failed",
            "Done": "completed",
            "Cancelled": "cancelled",
            "Error": "failed",
        }.get(status, "")

    @staticmethod
    def _event_fingerprint(event: Any) -> tuple[Any, ...]:
        return tuple(
            getattr(event, field, None)
            for field in (
                "timestamp",
                "message_id",
                "kind",
                "action",
                "state",
                "feed_source",
                "feed_unit",
                "feed_box",
                "feed_slot",
            )
        )

    @classmethod
    def _new_events(cls, snapshot: Any, seen: set[tuple[Any, ...]]) -> tuple[Any, ...]:
        events = list(getattr(snapshot, "event_history", ()) or ())
        last_event = getattr(snapshot, "last_event", None)
        if last_event is not None:
            events.append(last_event)
        added = []
        for event in events:
            fingerprint = cls._event_fingerprint(event)
            if fingerprint in seen:
                continue
            seen.add(fingerprint)
            added.append(event)
        if len(seen) > 1024:
            seen.clear()
            seen.update(cls._event_fingerprint(event) for event in events[-512:])
        return tuple(added)

    @staticmethod
    def _feed_location(event: Any) -> str | None:
        source = str(getattr(event, "feed_source", "") or "").lower()
        if "ext" in source or "external" in source:
            return "external"
        slot = getattr(event, "feed_slot", None)
        unit = getattr(event, "feed_unit", None)
        if unit is None:
            unit = getattr(event, "feed_box", None)
        if source and slot is not None and unit is not None:
            return f"ace:{unit}:{slot}"
        return None

    def _start_active(
        self,
        snapshot: Any,
        *,
        now: datetime,
        identity_scope: str,
        start_observed: bool | None = None,
    ) -> None:
        self._active_key = self._identity(snapshot)
        self._active_feed_locations.clear()
        self._active_started_at = now.astimezone(UTC).isoformat(timespec="seconds")
        self._active_start_observed = self._last_observed_active is False if start_observed is None else start_observed
        self._active_session_id = uuid.uuid4().hex
        self._energy_start_transition = self._active_session_id if self._active_start_observed else ""
        self._active_identity_hash = self._identity_hash(snapshot, identity_scope)
        self._active_timeline_job_key = ""
        self._active_last_seen_at = self._active_started_at
        self._active_assignment_snapshot = self._current_assignments()
        self._active_snapshot = snapshot
        self._last_observed_active = True
        self._checkpoint_force = True

    def _make_active_checkpoint(self) -> dict[str, Any] | None:
        snapshot = self._active_snapshot
        if snapshot is None or not self._active_session_id:
            return None
        raw_progress = getattr(snapshot, "progress", None)
        try:
            progress = float(raw_progress) if raw_progress is not None else None
            if progress is not None and (not math.isfinite(progress) or not 0 <= progress <= 100):
                progress = None
        except (TypeError, ValueError, OverflowError):
            progress = None
        value = {
            "version": 1,
            "session_id": self._active_session_id,
            "identity_hash": self._active_identity_hash,
            "timeline_job_key": self._active_timeline_job_key,
            "job": self._value(getattr(snapshot, "job", "")) or "—",
            "printer": self._value(getattr(snapshot, "printer_name", ""))
            or self._value(getattr(snapshot, "model", ""))
            or "—",
            "started_at": self._active_started_at,
            "last_seen_at": self._active_last_seen_at or self._active_started_at,
            "start_observed": self._active_start_observed,
            "phase": self._value(getattr(snapshot, "phase", "")),
            "progress": progress,
            "print_time": self._value(getattr(snapshot, "print_time", "")) or "—",
            "material": self._value(getattr(snapshot, "filament_material", "")) or "—",
            "feed_locations": sorted(self._active_feed_locations),
        }
        return normalize_session_checkpoint(value)

    def _reset_active(self) -> None:
        self._active_key = None
        self._active_snapshot = None
        self._active_feed_locations.clear()
        self._active_started_at = ""
        self._active_start_observed = False
        self._active_session_id = ""
        self._energy_start_transition = ""
        self._active_identity_hash = ""
        self._active_timeline_job_key = ""
        self._active_last_seen_at = ""
        self._active_assignment_snapshot.clear()
        self._last_observed_active = False

    @classmethod
    def _record_from_checkpoint(
        cls,
        checkpoint: dict[str, Any],
        *,
        outcome: str,
        now: datetime,
        snapshot: Any = None,
        usage_source: str = "",
    ) -> PrintRecord:
        incomplete = outcome == "interrupted"

        def latest(field: str, fallback: str) -> str:
            if snapshot is None:
                return fallback
            return cls._value(getattr(snapshot, field, "")) or fallback

        raw_progress = getattr(snapshot, "progress", None) if snapshot is not None else checkpoint["progress"]
        try:
            progress = float(raw_progress) if raw_progress is not None else None
            if progress is not None and (not math.isfinite(progress) or not 0 <= progress <= 100):
                progress = None
            if progress is None:
                progress = checkpoint["progress"]
        except (TypeError, ValueError, OverflowError):
            progress = checkpoint["progress"]
        feed_locations = tuple(checkpoint["feed_locations"])
        feed_unit = feed_slot = None
        if len(feed_locations) == 1 and feed_locations[0].startswith("ace:"):
            _, unit_text, slot_text = feed_locations[0].split(":", maxsplit=2)
            feed_unit, feed_slot = int(unit_text), int(slot_text)
        return PrintRecord(
            record_id=f"session-{checkpoint['session_id']}",
            job=checkpoint["job"],
            outcome=outcome,
            completed_at=(
                checkpoint["last_seen_at"] if incomplete else now.astimezone(UTC).isoformat(timespec="seconds")
            ),
            started_at=checkpoint["started_at"],
            start_observed=checkpoint["start_observed"],
            print_time="—" if incomplete else latest("print_time", checkpoint["print_time"]),
            material=latest("filament_material", checkpoint["material"]),
            material_usage="—" if incomplete else latest("supplies_usage", "—"),
            material_usage_unit="" if incomplete else latest("supplies_usage_unit", ""),
            material_usage_source="" if incomplete else usage_source,
            printer=checkpoint["printer"],
            progress=progress,
            feed_unit=feed_unit,
            feed_slot=feed_slot,
            feed_locations=feed_locations,
            feed_spool_ids=(),
        )

    def _checkpoint_record(self, now: datetime, *, outcome: str = "interrupted") -> PrintRecord | None:
        checkpoint = self._make_active_checkpoint()
        if checkpoint is None:
            return None
        return self._record_from_checkpoint(checkpoint, outcome=outcome, now=now)

    def _terminal_matches_active(self, snapshot: Any) -> bool:
        if self._active_key is None:
            return False
        job = self._value(getattr(snapshot, "job", ""))
        if not job or job != self._active_key[2]:
            return False
        active_task_id = self._value(getattr(self._active_snapshot, "task_id", ""))
        task_id = self._value(getattr(snapshot, "task_id", ""))
        if active_task_id:
            return task_id == active_task_id
        return not task_id and job == self._active_key[1]

    def observe(
        self,
        snapshot: Any,
        *,
        now: datetime | None = None,
        usage_source: str = "",
        identity_scope: str = "",
    ) -> PrintRecord | None:
        stamp = now or datetime.now(UTC)
        if self._pending_checkpoint is not None:
            if not self._fresh_reconciliation_state(snapshot):
                return None
            checkpoint = self._pending_checkpoint
            self._pending_checkpoint = None
            is_active = self._is_active(snapshot)
            identity_hash = self._identity_hash(snapshot, identity_scope)
            if is_active and checkpoint["identity_hash"] and identity_hash == checkpoint["identity_hash"]:
                self._active_key = self._identity(snapshot)
                self._active_snapshot = snapshot
                self._active_feed_locations.update(checkpoint["feed_locations"])
                self._active_started_at = checkpoint["started_at"]
                self._active_start_observed = checkpoint["start_observed"]
                self._active_session_id = checkpoint["session_id"]
                self._active_identity_hash = checkpoint["identity_hash"]
                self._active_timeline_job_key = checkpoint["timeline_job_key"]
                self._active_last_seen_at = stamp.astimezone(UTC).isoformat(timespec="seconds")
                self._active_assignment_snapshot = {}
                self._last_observed_active = True
                self._checkpoint_force = True
                self._timeline_recovery = (
                    checkpoint["timeline_job_key"],
                    checkpoint["started_at"],
                    True,
                )
                new_events = self._new_events(snapshot, self._seen_events)
                self._active_feed_locations.update(
                    location for event in new_events if (location := self._feed_location(event)) is not None
                )
                return None

            terminal_outcome = self._outcome(snapshot)
            same_terminal_job = (
                terminal_outcome and checkpoint["identity_hash"] and identity_hash == checkpoint["identity_hash"]
            )
            outcome = terminal_outcome if same_terminal_job else "interrupted"
            record = self._record_from_checkpoint(
                checkpoint,
                outcome=outcome,
                now=stamp,
                snapshot=snapshot if same_terminal_job else None,
                usage_source=usage_source,
            )
            self._timeline_recovery = (checkpoint["timeline_job_key"], checkpoint["started_at"], False)
            self._checkpoint_force = True
            self._reset_active()
            self._new_events(snapshot, self._seen_events)
            if is_active:
                self._start_active(snapshot, now=stamp, identity_scope=identity_scope, start_observed=False)
                self._active_feed_locations.update(
                    location
                    for event in self._new_events(snapshot, self._seen_events)
                    if (location := self._feed_location(event)) is not None
                )
            return record

        new_events = self._new_events(snapshot, self._seen_events)
        if self._is_active(snapshot):
            identity = self._identity(snapshot)
            if self._active_key != identity:
                previous_activity_observation = self._last_observed_active
                interrupted = self._checkpoint_record(stamp) if self._active_snapshot is not None else None
                self._reset_active()
                if interrupted is None:
                    self._last_observed_active = previous_activity_observation
                self._start_active(
                    snapshot,
                    now=stamp,
                    identity_scope=identity_scope,
                    start_observed=False if interrupted is not None else None,
                )
                if interrupted is not None:
                    self._active_feed_locations.update(
                        location for event in new_events if (location := self._feed_location(event)) is not None
                    )
                    return interrupted
            self._active_feed_locations.update(
                location for event in new_events if (location := self._feed_location(event)) is not None
            )
            self._active_snapshot = snapshot
            self._active_last_seen_at = stamp.astimezone(UTC).isoformat(timespec="seconds")
            self._last_observed_active = True
            return None

        if self._active_snapshot is None:
            if self._fresh_reconciliation_state(snapshot):
                self._last_observed_active = False
            return None

        outcome = self._outcome(snapshot)
        matches_active = self._terminal_matches_active(snapshot)
        if outcome and matches_active:
            self._active_feed_locations.update(
                location for event in new_events if (location := self._feed_location(event)) is not None
            )
            source = snapshot
        elif outcome or (bool(getattr(snapshot, "connected", False)) and self._fresh_reconciliation_state(snapshot)):
            record = self._checkpoint_record(stamp)
            self._reset_active()
            self._checkpoint_force = True
            return record
        else:
            return None

        raw_progress = getattr(source, "progress", None)
        try:
            progress = float(raw_progress) if raw_progress is not None else None
            if progress is not None and not math.isfinite(progress):
                progress = None
        except (TypeError, ValueError, OverflowError):
            progress = None
        feed = self._last_feed(source) or self._last_feed(self._active_snapshot)
        feed_locations = set(self._active_feed_locations)
        if not feed_locations and feed is not None:
            location = self._feed_location(feed)
            if location:
                feed_locations.add(location)
        sorted_feed_locations = tuple(sorted(feed_locations))
        completed_assignments = self._current_assignments()
        stable_spool_ids = tuple(
            (location, start_assignment[0])
            for location in sorted_feed_locations
            if location != "external"
            and self._active_start_observed
            and location in self._active_assignment_snapshot
            and (start_assignment := self._active_assignment_snapshot[location]) == completed_assignments.get(location)
        )
        single_ace_feed = sorted_feed_locations[0] if len(sorted_feed_locations) == 1 else ""
        if single_ace_feed.startswith("ace:"):
            _, feed_unit_text, feed_slot_text = single_ace_feed.split(":", maxsplit=2)
            feed_unit, feed_slot = int(feed_unit_text), int(feed_slot_text)
        elif not sorted_feed_locations and feed is not None:
            feed_unit = getattr(feed, "feed_unit", None) or getattr(feed, "feed_box", None)
            feed_slot = getattr(feed, "feed_slot", None)
        else:
            feed_unit = feed_slot = None
        record = PrintRecord(
            record_id=uuid.uuid4().hex,
            job=self._value(getattr(source, "job", "")) or "—",
            outcome=outcome,
            completed_at=stamp.astimezone(UTC).isoformat(timespec="seconds"),
            started_at=self._active_started_at,
            start_observed=self._active_start_observed,
            print_time=self._value(getattr(source, "print_time", "")) or "—",
            material=self._value(getattr(source, "filament_material", "")) or "—",
            material_usage=self._value(getattr(source, "supplies_usage", "")) or "—",
            material_usage_unit=self._value(getattr(source, "supplies_usage_unit", "")),
            material_usage_source=usage_source,
            printer=self._value(getattr(source, "model", "")) or "—",
            progress=progress,
            feed_unit=feed_unit,
            feed_slot=feed_slot,
            feed_locations=sorted_feed_locations,
            feed_spool_ids=stable_spool_ids,
        )
        self._reset_active()
        self._checkpoint_force = True
        return record

    def _current_assignments(self) -> dict[str, tuple[str, str]]:
        if self._assignment_provider is None:
            return {}
        try:
            return self._assignment_provider()
        except Exception:
            LOGGER.debug("Could not snapshot spool assignments", exc_info=True)
            return {}

    @staticmethod
    def _last_feed(snapshot: Any) -> Any | None:
        events = getattr(snapshot, "event_history", ()) or ()
        for event in reversed(events):
            source = str(getattr(event, "feed_source", "")).lower()
            if source and getattr(event, "feed_slot", None) is not None:
                return event
        return None


def _bounded_optional_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if 0 <= result <= 100_000 else None


def _bounded_decimal_text(value: Any, *, places: int | None = None) -> str:
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        return ""
    raw = str(value).strip()
    if not raw or len(raw) > 48:
        return ""
    try:
        amount = Decimal(raw)
    except InvalidOperation:
        return ""
    if not amount.is_finite() or amount < 0:
        return ""
    if places is not None:
        scale = Decimal(1).scaleb(-places)
        try:
            rounded = amount.quantize(scale)
        except InvalidOperation:
            return ""
        if rounded != amount:
            return ""
        return format(rounded, f".{places}f")
    return format(amount.normalize(), "f")


def _currency_code(value: Any) -> str:
    code = _clean(value, 3).upper()
    return code if re.fullmatch(r"[A-Z]{3}", code, flags=re.ASCII) else ""


def _feed_locations(value: Any) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    result = set()
    for item in value:
        location = _clean(item, 40).lower()
        if location == "external" or re.fullmatch(r"ace:[0-8]:[0-4]", location):
            result.add(location)
    return tuple(sorted(result))


def _feed_spool_ids(value: Any) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    result: dict[str, str] = {}
    for pair in value:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            continue
        location = _feed_locations((pair[0],))
        spool_id = _clean(pair[1], 40).lower()
        if not location or not re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", spool_id):
            continue
        result[location[0]] = spool_id
    return tuple(sorted(result.items()))
