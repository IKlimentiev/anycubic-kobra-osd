"""User-configured maintenance reminders from locally observed print history."""

from __future__ import annotations

import hashlib
import json
import math
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from print_history import PrintRecord, summarize_history


MAINTENANCE_VERSION = 1
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_COMPONENTS = 256
MAX_EVENTS = 1000


def maintenance_path() -> Path:
    if os.name == "nt":
        base = Path(os.getenv("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.getenv("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "kobra-osd" / "maintenance.json"


def _scope(printer_key: str) -> str:
    if not printer_key.strip():
        return "default"
    return hashlib.sha256(printer_key.strip().encode("utf-8")).hexdigest()[:12]


def _read(path: Path | None = None) -> dict[str, Any]:
    source = path or maintenance_path()
    try:
        if source.stat().st_size > MAX_FILE_BYTES:
            return {"version": MAINTENANCE_VERSION, "printers": {}}
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": MAINTENANCE_VERSION, "printers": {}}
    if not isinstance(payload, dict) or payload.get("version") != MAINTENANCE_VERSION:
        return {"version": MAINTENANCE_VERSION, "printers": {}}
    printers = payload.get("printers")
    if not isinstance(printers, dict):
        printers = {}
    return {"version": MAINTENANCE_VERSION, "printers": printers}


def _write(payload: dict[str, Any], path: Path | None = None) -> None:
    destination = path or maintenance_path()
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        destination.parent.chmod(0o700)
    except OSError:
        pass
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent, prefix=".maintenance-", suffix=".tmp", delete=False
        ) as stream:
            temp_path = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), 0o600)
            except (AttributeError, OSError):
                try:
                    temp_path.chmod(0o600)
                except OSError:
                    pass
            json.dump(payload, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, destination)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _component(value: str) -> tuple[str, str]:
    label = " ".join(value.split())
    if not label or len(label) > 80:
        raise ValueError("component name must contain 1..80 characters")
    return label.casefold(), label


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _printer_components(payload: dict[str, Any], printer_key: str) -> dict[str, Any]:
    printers = payload["printers"]
    key = _scope(printer_key)
    printer = printers.get(key)
    if not isinstance(printer, dict):
        printer = {}
        printers[key] = printer
    components = printer.get("components")
    if not isinstance(components, dict):
        components = {}
        printer["components"] = components
    return components


def set_interval(
    component: str, interval_hours: float, *, printer_key: str = "", path: Path | None = None
) -> dict[str, Any]:
    key, label = _component(component)
    if (
        isinstance(interval_hours, bool)
        or not isinstance(interval_hours, (int, float))
        or not math.isfinite(interval_hours)
        or not 0 < interval_hours <= 100_000
    ):
        raise ValueError("maintenance interval must be greater than 0 and at most 100000 hours")
    payload = _read(path)
    components = _printer_components(payload, printer_key)
    if key not in components and len(components) >= MAX_COMPONENTS:
        raise ValueError(f"maintenance schedule is limited to {MAX_COMPONENTS} components per printer")
    existing = components.get(key)
    if not isinstance(existing, dict):
        existing = _new_counter(_now())
    existing.update(
        {
            "component": label,
            "interval_hours": round(float(interval_hours), 2),
            "observed_print_seconds": int(existing.get("observed_print_seconds", 0)),
            "known_duration_records": int(existing.get("known_duration_records", 0)),
            "unknown_duration_records": int(existing.get("unknown_duration_records", 0)),
            "record_ids": list(existing.get("record_ids", []))[-MAX_EVENTS:],
            "service_events": list(existing.get("service_events", []))[-MAX_EVENTS:],
        }
    )
    components[key] = existing
    _write(payload, path)
    return dict(existing, key=key)


def record_service(component: str, *, printer_key: str = "", path: Path | None = None) -> dict[str, Any]:
    key, _label = _component(component)
    payload = _read(path)
    components = _printer_components(payload, printer_key)
    schedule = components.get(key)
    if not isinstance(schedule, dict):
        raise ValueError("set a maintenance interval before recording service")
    stamp = _now()
    events = schedule.get("service_events")
    if not isinstance(events, list):
        events = []
    events.append(stamp)
    schedule.update(_new_counter(stamp))
    schedule["service_events"] = events[-MAX_EVENTS:]
    components[key] = schedule
    _write(payload, path)
    return dict(schedule, key=key)


def remove_interval(component: str, *, printer_key: str = "", path: Path | None = None) -> dict[str, Any]:
    key, _label = _component(component)
    payload = _read(path)
    components = _printer_components(payload, printer_key)
    removed = components.pop(key, None)
    if removed is None:
        raise ValueError("maintenance schedule not found")
    _write(payload, path)
    return dict(removed, key=key)


def _parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _new_counter(stamp: str) -> dict[str, Any]:
    return {
        "tracking_since": stamp,
        "observed_print_seconds": 0,
        "known_duration_records": 0,
        "unknown_duration_records": 0,
        "record_ids": [],
        "service_events": [],
    }


def observe_print(record: PrintRecord, *, printer_key: str = "", path: Path | None = None) -> None:
    """Accumulate only jobs whose start and duration OSD could identify."""
    payload = _read(path)
    components = _printer_components(payload, printer_key)
    if not components:
        return
    started = _parse_timestamp(record.started_at)
    completed = _parse_timestamp(record.completed_at)
    for key, schedule in components.items():
        if not isinstance(schedule, dict):
            continue
        tracking_since = _parse_timestamp(schedule.get("tracking_since"))
        if tracking_since is None or completed is None or completed < tracking_since:
            continue
        record_ids = schedule.get("record_ids")
        if not isinstance(record_ids, list):
            record_ids = []
        if record.record_id in record_ids:
            continue
        record_ids.append(record.record_id)
        schedule["record_ids"] = record_ids[-MAX_EVENTS:]
        if record.start_observed is not True or started is None:
            schedule["unknown_duration_records"] = int(schedule.get("unknown_duration_records", 0)) + 1
            continue
        if started < tracking_since:
            continue
        duration = summarize_history((record,))["print_duration"]
        seconds = duration["known_total_seconds"]
        if seconds is None:
            schedule["unknown_duration_records"] = int(schedule.get("unknown_duration_records", 0)) + 1
            continue
        schedule["observed_print_seconds"] = int(schedule.get("observed_print_seconds", 0)) + int(seconds)
        schedule["known_duration_records"] = int(schedule.get("known_duration_records", 0)) + 1
    _write(payload, path)


def maintenance_status(*, printer_key: str = "", path: Path | None = None) -> tuple[dict[str, Any], ...]:
    payload = _read(path)
    printer = payload["printers"].get(_scope(printer_key), {})
    components = printer.get("components", {}) if isinstance(printer, dict) else {}
    if not isinstance(components, dict):
        return ()
    result: list[dict[str, Any]] = []
    for key, schedule in components.items():
        if not isinstance(schedule, dict):
            continue
        tracking_since = _parse_timestamp(schedule.get("tracking_since"))
        interval = schedule.get("interval_hours")
        if tracking_since is None or isinstance(interval, bool) or not isinstance(interval, (int, float)):
            continue
        known_records = int(schedule.get("known_duration_records", 0))
        unknown_records = int(schedule.get("unknown_duration_records", 0))
        known_seconds = int(schedule.get("observed_print_seconds", 0))
        observed_hours = known_seconds / 3600 if known_records else None
        due = observed_hours is not None and observed_hours >= float(interval)
        result.append(
            {
                "component": str(schedule.get("component") or key),
                "interval_hours": float(interval),
                "tracking_since": tracking_since.isoformat(timespec="seconds"),
                "observed_print_hours": round(observed_hours, 2) if observed_hours is not None else None,
                "known_duration_records": known_records,
                "unknown_duration_records": unknown_records,
                "status": "due" if due else "tracking" if known_records or unknown_records else "no_observed_prints",
                "remaining_observed_hours": round(max(0.0, float(interval) - observed_hours), 2)
                if observed_hours is not None
                else None,
                "service_events": schedule.get("service_events", [])[-MAX_EVENTS:],
            }
        )
    result.sort(key=lambda item: str(item["component"]).casefold())
    return tuple(result)
