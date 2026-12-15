"""User-entered spool baselines and conservative usage estimates."""

from __future__ import annotations

import json
import hashlib
import math
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from local_store import read_document, write_document
from print_history import PrintRecord, usage_grams


INVENTORY_VERSION = 1
LOW_SPOOL_GRAMS = 50.0


def inventory_path() -> Path:
    if os.name == "nt":
        base = Path(os.getenv("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.getenv("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "kobra-osd" / "spool-ledger.sqlite3"


def read_inventory(path: Path | None = None) -> dict[str, dict[str, Any]]:
    source = path or inventory_path()
    if source.suffix.lower() in {".sqlite3", ".db"}:
        payload = read_document(source, "inventory")
        if payload is None:
            legacy = source.with_name("spool-inventory.json")
            try:
                payload = json.loads(legacy.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return {}
    else:
        try:
            payload = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
    if not isinstance(payload, dict) or payload.get("version") != INVENTORY_VERSION:
        return {}
    entries = payload.get("slots")
    if not isinstance(entries, dict):
        return {}
    entries = {
        str(key): value
        for key, value in entries.items()
        if isinstance(value, dict)
        and isinstance(value.get("remaining_grams"), (int, float))
        and isinstance(value.get("baseline_at"), str)
    }
    if source.suffix.lower() in {".sqlite3", ".db"} and read_document(source, "inventory") is None:
        write_document(source, "inventory", {"version": INVENTORY_VERSION, "slots": entries})
    return entries


def _printer_scope(printer_key: str) -> str:
    if not printer_key.strip():
        return "default"
    return hashlib.sha256(printer_key.strip().encode("utf-8")).hexdigest()[:12]


def set_spool_baseline(
    unit: int,
    slot: int,
    remaining_grams: float,
    *,
    printer_key: str = "",
    density_g_cm3: float | None = None,
    diameter_mm: float = 1.75,
    spool_id: str | None = None,
    path: Path | None = None,
) -> None:
    if not 1 <= unit <= 8 or not 1 <= slot <= 4:
        raise ValueError("ACE unit must be 1..8 and slot must be 1..4")
    if not 0 <= remaining_grams <= 10_000:
        raise ValueError("remaining spool weight must be between 0 and 10000 grams")
    if density_g_cm3 is not None and not 0.8 <= density_g_cm3 <= 2.0:
        raise ValueError("filament density must be between 0.8 and 2.0 g/cm3")
    if not 1.5 <= diameter_mm <= 2.0:
        raise ValueError("filament diameter must be between 1.5 and 2.0 mm")
    destination = path or inventory_path()
    entries = read_inventory(destination)
    scope = _printer_scope(printer_key)
    key = f"{scope}:{unit}:{slot}"
    existing_spool_id = entries.get(key, {}).get("spool_id")
    entries[key] = {
        "printer_scope": scope,
        "unit": unit,
        "slot": slot,
        "remaining_grams": round(float(remaining_grams), 1),
        "density_g_cm3": density_g_cm3,
        "diameter_mm": diameter_mm,
        "baseline_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    spool_id = spool_id or existing_spool_id
    if spool_id:
        entries[key]["spool_id"] = spool_id
    _write_inventory(destination, entries)


def remove_spool_baseline(
    unit: int, slot: int, *, printer_key: str = "", path: Path | None = None
) -> None:
    """Remove a slot baseline when its physical spool is no longer assigned."""
    if not 1 <= unit <= 8 or not 1 <= slot <= 4:
        raise ValueError("ACE unit must be 1..8 and slot must be 1..4")
    destination = path or inventory_path()
    entries = read_inventory(destination)
    key = f"{_printer_scope(printer_key)}:{unit}:{slot}"
    if key not in entries:
        return
    entries.pop(key)
    _write_inventory(destination, entries)


def _write_inventory(destination: Path, entries: dict[str, dict[str, Any]]) -> None:
    """Atomically persist slot baselines with owner-only permissions."""
    payload = {"version": INVENTORY_VERSION, "slots": entries}
    if destination.suffix.lower() in {".sqlite3", ".db"}:
        write_document(destination, "inventory", payload)
        return
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        destination.parent.chmod(0o700)
    except OSError:
        pass
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent, prefix=".spools-", suffix=".tmp", delete=False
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


def spool_summary(
    records: tuple[PrintRecord, ...],
    entries: dict[str, dict[str, Any]] | None = None,
    *,
    printer_key: str = "",
    low_threshold_grams: float = LOW_SPOOL_GRAMS,
) -> tuple[dict[str, Any], ...]:
    inventory = entries if entries is not None else read_inventory()
    try:
        low_threshold_grams = float(low_threshold_grams)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("low spool threshold must be a number") from exc
    if not math.isfinite(low_threshold_grams) or not 0 <= low_threshold_grams <= 10_000:
        raise ValueError("low spool threshold must be between 0 and 10000 grams")
    scope = _printer_scope(printer_key)
    summary: list[dict[str, Any]] = []
    for key, item in sorted(inventory.items()):
        item_scope = str(item.get("printer_scope") or ("default" if key.count(":") == 1 else ""))
        if item_scope != scope:
            continue
        try:
            baseline = datetime.fromisoformat(item["baseline_at"])
            if baseline.tzinfo is None:
                baseline = baseline.replace(tzinfo=UTC)
            remaining = float(item["remaining_grams"])
            unit, slot = int(item["unit"]), int(item["slot"])
            density = float(item["density_g_cm3"]) if item.get("density_g_cm3") is not None else None
            diameter = float(item.get("diameter_mm", 1.75))
            if density is not None and not 0.8 <= density <= 2.0:
                continue
            if not 1.5 <= diameter <= 2.0:
                continue
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        used = 0.0
        known_records = 0
        unknown_records = 0
        direct_gram_records = 0
        converted_length_records = 0
        usage_sources: set[str] = set()
        for record in records:
            if len(record.feed_locations) > 1:
                location = f"ace:{unit}:{slot}"
                if location in record.feed_locations:
                    unknown_records += 1
                continue
            if record.feed_unit != unit or record.feed_slot != slot:
                continue
            if record.material_usage_source:
                usage_sources.add(record.material_usage_source)
            try:
                completed = datetime.fromisoformat(record.completed_at)
                if completed.tzinfo is None:
                    completed = completed.replace(tzinfo=UTC)
            except ValueError:
                continue
            if completed <= baseline:
                continue
            start_observed = getattr(record, "start_observed", None)
            if start_observed is False:
                unknown_records += 1
                continue
            started_at = str(getattr(record, "started_at", "") or "")
            if started_at:
                try:
                    started = datetime.fromisoformat(started_at)
                    if started.tzinfo is None:
                        started = started.replace(tzinfo=UTC)
                except ValueError:
                    unknown_records += 1
                    continue
                if started <= baseline:
                    unknown_records += 1
                    continue
            grams = usage_grams(
                record.material_usage,
                record.material_usage_unit,
                density_g_cm3=density,
                diameter_mm=diameter,
            )
            if grams is None:
                unknown_records += 1
                continue
            used += grams
            known_records += 1
            if record.material_usage_unit.lower() in {"mm", "мм"}:
                converted_length_records += 1
            else:
                direct_gram_records += 1
        estimated = max(0.0, remaining - used)
        calculation = (
            "mixed"
            if direct_gram_records and converted_length_records
            else "reported_grams"
            if direct_gram_records
            else "length_to_grams"
            if converted_length_records
            else "unknown"
        )
        summary.append(
            {
                "ace_unit": unit,
                "slot": slot,
                "baseline_grams": remaining,
                "reported_usage_grams": round(used, 1),
                "estimated_remaining_grams": round(estimated, 1),
                "known_usage_records": known_records,
                "unknown_usage_records": unknown_records,
                "direct_gram_records": direct_gram_records,
                "converted_length_records": converted_length_records,
                "usage_sources": tuple(sorted(usage_sources)),
                "usage_calculation": calculation,
                "density_g_cm3": density,
                "diameter_mm": diameter,
                "low": low_threshold_grams > 0 and estimated <= low_threshold_grams,
                "spool_id": item.get("spool_id"),
            }
        )
    return tuple(summary)
