"""Private catalogue of user-supplied filament drying profiles."""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any


PROFILE_VERSION = 1
MAX_PROFILE_FILE_BYTES = 2 * 1024 * 1024
MAX_PROFILES = 1000
REMINDER_VERSION = 1
MAX_REMINDERS = 1000


def profile_path() -> Path:
    if os.name == "nt":
        base = Path(os.getenv("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.getenv("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "kobra-osd" / "filament-drying-profiles.json"


def _read(path: Path | None = None) -> dict[str, dict[str, Any]]:
    source = path or profile_path()
    try:
        if source.stat().st_size > MAX_PROFILE_FILE_BYTES:
            return {}
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != PROFILE_VERSION:
        return {}
    profiles = payload.get("profiles")
    if not isinstance(profiles, dict):
        return {}
    return {str(key): value for key, value in list(profiles.items())[:MAX_PROFILES] if isinstance(value, dict)}


def _write(profiles: dict[str, dict[str, Any]], path: Path | None = None) -> None:
    destination = path or profile_path()
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        destination.parent.chmod(0o700)
    except OSError:
        pass
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent, prefix=".drying-profiles-", suffix=".tmp", delete=False
        ) as stream:
            temp_path = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), 0o600)
            except (AttributeError, OSError):
                try:
                    temp_path.chmod(0o600)
                except OSError:
                    pass
            json.dump({"version": PROFILE_VERSION, "profiles": profiles}, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, destination)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def list_profiles(*, path: Path | None = None) -> tuple[dict[str, Any], ...]:
    profiles = _read(path)
    return tuple(
        sorted(
            (dict(value, id=key) for key, value in profiles.items()),
            key=lambda item: (
                str(item.get("material", "")).casefold(),
                str(item.get("manufacturer", "")).casefold(),
                str(item.get("sku", "")).casefold(),
                str(item.get("id", "")),
            ),
        )
    )


def add_profile(
    material: str,
    temperature_c: float,
    duration_hours: float,
    *,
    source: str,
    manufacturer: str = "",
    sku: str = "",
    notes: str = "",
    path: Path | None = None,
) -> dict[str, Any]:
    material = material.strip()
    source = source.strip()
    if not material or not source:
        raise ValueError("material and source are required")
    if (
        isinstance(temperature_c, bool)
        or not isinstance(temperature_c, (int, float))
        or not math.isfinite(temperature_c)
        or not 1 <= temperature_c <= 500
    ):
        raise ValueError("drying temperature must be between 1 and 500 C")
    if (
        isinstance(duration_hours, bool)
        or not isinstance(duration_hours, (int, float))
        or not math.isfinite(duration_hours)
        or not 0 < duration_hours <= 1000
    ):
        raise ValueError("drying duration must be greater than 0 and at most 1000 hours")
    identifier = str(uuid.uuid4())
    profile = {
        "id": identifier,
        "material": material[:80],
        "manufacturer": manufacturer.strip()[:100],
        "sku": sku.strip()[:100],
        "temperature_c": round(float(temperature_c), 1),
        "duration_hours": round(float(duration_hours), 2),
        "source": source[:500],
        "notes": notes.strip()[:500],
        "created_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    profiles = _read(path)
    if len(profiles) >= MAX_PROFILES:
        raise ValueError(f"drying profile catalogue is limited to {MAX_PROFILES} entries")
    profiles[identifier] = {key: value for key, value in profile.items() if key != "id"}
    _write(profiles, path)
    return profile


def remove_profile(identifier: str, *, path: Path | None = None) -> dict[str, Any]:
    try:
        key = str(uuid.UUID(identifier.strip()))
    except (ValueError, AttributeError) as exc:
        raise ValueError("profile ID must be a UUID") from exc
    profiles = _read(path)
    removed = profiles.pop(key, None)
    if removed is None:
        raise ValueError("drying profile not found")
    _write(profiles, path)
    return dict(removed, id=key)


def reminder_path() -> Path:
    return profile_path().with_name("filament-drying-reminders.json")


def _read_reminders(path: Path | None = None) -> dict[str, dict[str, Any]]:
    source = path or reminder_path()
    try:
        if source.stat().st_size > MAX_PROFILE_FILE_BYTES:
            return {}
        payload = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    if not isinstance(payload, dict) or payload.get("version") != REMINDER_VERSION:
        return {}
    reminders = payload.get("spools")
    if not isinstance(reminders, dict):
        return {}
    return {str(key): value for key, value in list(reminders.items())[:MAX_REMINDERS] if isinstance(value, dict)}


def _write_reminders(reminders: dict[str, dict[str, Any]], path: Path | None = None) -> None:
    destination = path or reminder_path()
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        destination.parent.chmod(0o700)
    except OSError:
        pass
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent, prefix=".drying-reminders-", suffix=".tmp", delete=False
        ) as stream:
            temp_path = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), 0o600)
            except (AttributeError, OSError):
                try:
                    temp_path.chmod(0o600)
                except OSError:
                    pass
            json.dump({"version": REMINDER_VERSION, "spools": reminders}, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, destination)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def _spool_uuid(identifier: str) -> str:
    try:
        return str(uuid.UUID(identifier.strip()))
    except (ValueError, AttributeError) as exc:
        raise ValueError("spool ID must be a UUID") from exc


def set_drying_reminder(identifier: str, interval_days: float, *, path: Path | None = None) -> dict[str, Any]:
    spool_id = _spool_uuid(identifier)
    if (
        isinstance(interval_days, bool)
        or not isinstance(interval_days, (int, float))
        or not math.isfinite(interval_days)
        or not 0 < interval_days <= 3650
    ):
        raise ValueError("drying reminder interval must be greater than 0 and at most 3650 days")
    reminders = _read_reminders(path)
    if spool_id not in reminders and len(reminders) >= MAX_REMINDERS:
        raise ValueError(f"drying reminders are limited to {MAX_REMINDERS} spools")
    current = reminders.get(spool_id, {})
    record = {
        **current,
        "interval_days": round(float(interval_days), 2),
    }
    reminders[spool_id] = record
    _write_reminders(reminders, path)
    return dict(record, spool_id=spool_id)


def record_spool_drying(identifier: str, *, path: Path | None = None) -> dict[str, Any]:
    spool_id = _spool_uuid(identifier)
    reminders = _read_reminders(path)
    record = reminders.get(spool_id)
    if record is None:
        raise ValueError("set a drying reminder interval before recording a drying event")
    record["last_dried_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    reminders[spool_id] = record
    _write_reminders(reminders, path)
    return dict(record, spool_id=spool_id)


def remove_drying_reminder(identifier: str, *, path: Path | None = None) -> dict[str, Any]:
    spool_id = _spool_uuid(identifier)
    reminders = _read_reminders(path)
    removed = reminders.pop(spool_id, None)
    if removed is None:
        raise ValueError("drying reminder not found")
    _write_reminders(reminders, path)
    return dict(removed, spool_id=spool_id)


def list_drying_reminders(
    spools: tuple[dict[str, Any], ...], *, now: datetime | None = None, path: Path | None = None
) -> tuple[dict[str, Any], ...]:
    reminders = _read_reminders(path)
    spool_by_id = {str(item.get("id") or ""): item for item in spools}
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    current = current.astimezone(UTC)
    result: list[dict[str, Any]] = []
    for spool_id, value in reminders.items():
        spool = spool_by_id.get(spool_id, {})
        raw_interval = value.get("interval_days")
        if (
            isinstance(raw_interval, bool)
            or not isinstance(raw_interval, (int, float))
            or not math.isfinite(raw_interval)
            or not 0 < raw_interval <= 3650
        ):
            continue
        last_dried = value.get("last_dried_at")
        try:
            last_dried_at = datetime.fromisoformat(last_dried) if isinstance(last_dried, str) else None
        except ValueError:
            last_dried_at = None
        if last_dried_at is not None:
            if last_dried_at.tzinfo is None:
                last_dried_at = last_dried_at.replace(tzinfo=UTC)
            last_dried_at = last_dried_at.astimezone(UTC)
        interval = float(raw_interval)
        try:
            due_at = last_dried_at + timedelta(days=interval) if last_dried_at is not None else None
        except OverflowError:
            continue
        due = due_at is not None and current >= due_at
        result.append(
            {
                "spool_id": spool_id,
                "label_code": str(spool.get("label_code") or ""),
                "material": str(spool.get("material") or ""),
                "manufacturer": str(spool.get("manufacturer") or ""),
                "sku": str(spool.get("sku") or ""),
                "interval_days": interval,
                "last_dried_at": last_dried_at.isoformat(timespec="seconds") if last_dried_at else None,
                "due_at": due_at.isoformat(timespec="seconds") if due_at else None,
                "days_overdue": round(max(0.0, (current - due_at).total_seconds() / 86400), 2) if due else 0.0,
                "status": "due" if due else "tracking" if last_dried_at else "waiting_for_first_drying",
            }
        )
    result.sort(key=lambda item: (item["status"] != "due", str(item["material"]).casefold(), item["spool_id"]))
    return tuple(result)
