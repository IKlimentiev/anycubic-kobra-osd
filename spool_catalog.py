"""Private local catalogue of physical filament spools and printable labels."""

from __future__ import annotations

import hashlib
import html
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from datetime import UTC, datetime
from dataclasses import replace
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from local_store import read_document, write_document
from print_history import PrintRecord, usage_grams
from spool_inventory import (
    inventory_path,
    read_inventory,
    remove_spool_baseline,
    set_spool_baseline,
    spool_summary,
)


CATALOG_VERSION = 1
MAX_MINIMUMS = 500
SPOOL_NAMESPACE = uuid.UUID("dd3a83c9-4c12-4e16-b8e8-2959524a5a8e")
QR_PREFIX = "KOBRA-SPOOL:1:"


def catalog_path() -> Path:
    """Return the per-user spool catalogue path."""
    return inventory_path()


def _scope(printer_key: str) -> str:
    if not printer_key.strip():
        return "default"
    return hashlib.sha256(printer_key.strip().encode("utf-8")).hexdigest()[:12]


def _timestamp() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def _read_payload(path: Path | None = None) -> dict[str, Any]:
    source = path or catalog_path()
    if source.suffix.lower() in {".sqlite3", ".db"}:
        payload = read_document(source, "catalog")
        if payload is None:
            legacy = source.with_name("spool-catalog.json")
            try:
                payload = json.loads(legacy.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return {"version": CATALOG_VERSION, "spools": {}, "assignments": {}, "events": [], "minimums": []}
    else:
        try:
            payload = json.loads(source.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {"version": CATALOG_VERSION, "spools": {}, "assignments": {}, "events": [], "minimums": []}
    if not isinstance(payload, dict) or payload.get("version") != CATALOG_VERSION:
        return {"version": CATALOG_VERSION, "spools": {}, "assignments": {}, "events": [], "minimums": []}
    spools = payload.get("spools")
    assignments = payload.get("assignments")
    events = payload.get("events")
    minimums = payload.get("minimums")
    normalized = {
        "version": CATALOG_VERSION,
        "spools": spools if isinstance(spools, dict) else {},
        "assignments": assignments if isinstance(assignments, dict) else {},
        "events": events if isinstance(events, list) else [],
        "minimums": minimums if isinstance(minimums, list) else [],
    }
    if source.suffix.lower() in {".sqlite3", ".db"} and read_document(source, "catalog") is None:
        write_document(source, "catalog", normalized)
    return normalized


def _category_text(value: str, *, label: str) -> str:
    result = " ".join(str(value).split())
    if not result or len(result) > 80 or any(ord(char) < 32 or ord(char) == 127 for char in result):
        raise ValueError(f"{label} must contain 1–80 printable characters")
    return result


def _category_key(material: str, color: str) -> tuple[str, str]:
    return (" ".join(material.split()).casefold(), " ".join(color.split()).casefold())


def list_material_minimums(*, path: Path | None = None) -> tuple[dict[str, Any], ...]:
    """Return canonical user-defined minimum stock levels in grams."""
    payload = _read_payload(path)
    values: dict[tuple[str, str], dict[str, Any]] = {}
    for item in payload["minimums"][:MAX_MINIMUMS]:
        if not isinstance(item, dict):
            continue
        try:
            material = _category_text(item.get("material", ""), label="material")
            color = _category_text(item.get("color", ""), label="color")
            amount = Decimal(str(item.get("minimum_grams", "")))
        except (ValueError, InvalidOperation):
            continue
        if (
            not amount.is_finite()
            or amount < 0
            or amount > Decimal("100000")
            or amount != amount.quantize(Decimal("0.1"))
        ):
            continue
        values[_category_key(material, color)] = {
            "material": material,
            "color": color,
            "minimum_grams": float(amount),
        }
    return tuple(values[key] for key in sorted(values))


def set_material_minimum(
    material: str,
    color: str,
    minimum_grams: float,
    *,
    path: Path | None = None,
) -> tuple[dict[str, Any], ...]:
    """Set a category minimum; zero removes the threshold."""
    material = _category_text(material, label="material")
    color = _category_text(color, label="color")
    try:
        amount = Decimal(str(minimum_grams))
    except InvalidOperation as exc:
        raise ValueError("minimum stock must be between 0 and 100000 grams") from exc
    if not amount.is_finite() or amount < 0 or amount > Decimal("100000"):
        raise ValueError("minimum stock must be between 0 and 100000 grams")
    if amount != amount.quantize(Decimal("0.1")):
        raise ValueError("minimum stock supports at most one decimal place")
    payload = _read_payload(path)
    key = _category_key(material, color)
    minimums = {_category_key(item["material"], item["color"]): item for item in list_material_minimums(path=path)}
    if amount == 0:
        minimums.pop(key, None)
    else:
        minimums[key] = {"material": material, "color": color, "minimum_grams": float(amount)}
    payload["minimums"] = [minimums[item] for item in sorted(minimums)]
    if len(payload["minimums"]) > MAX_MINIMUMS:
        raise ValueError(f"at most {MAX_MINIMUMS} material/color minimums are supported")
    _write_payload(payload, path)
    return list_material_minimums(path=path)


def _write_payload(payload: dict[str, Any], path: Path | None = None) -> None:
    destination = path or catalog_path()
    if destination.suffix.lower() in {".sqlite3", ".db"}:
        write_document(destination, "catalog", payload)
        return
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        destination.parent.chmod(0o700)
    except OSError:
        pass
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=destination.parent, prefix=".spool-catalog-", suffix=".tmp", delete=False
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


def _valid_spool_id(value: str) -> str:
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError) as exc:
        raise ValueError("spool ID must be a UUID") from exc


def _label_code(spool_id: str) -> str:
    return f"S-{spool_id.replace('-', '')[:8].upper()}"


def _price_fields(price: str | float | None, currency: str) -> tuple[str | None, str | None]:
    code = currency.strip().upper()
    if price is None or str(price).strip() == "":
        if code:
            raise ValueError("currency requires a purchase price")
        return None, None
    if not code or not re.fullmatch(r"[A-Z]{3}", code, flags=re.ASCII):
        raise ValueError("currency must be a three-letter code such as RUB or EUR")
    try:
        amount = Decimal(str(price).replace(",", "."))
    except InvalidOperation as exc:
        raise ValueError("purchase price must be a non-negative amount with up to two decimals") from exc
    if not amount.is_finite() or amount < 0 or amount > Decimal("1000000000"):
        raise ValueError("purchase price must be between 0 and 1000000000")
    if amount != amount.quantize(Decimal("0.01")):
        raise ValueError("purchase price supports at most two decimal places")
    return format(amount.quantize(Decimal("0.01")), ".2f"), code


def _legacy_spools(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Expose prior slot baselines as unknown physical spools without losing them."""
    slots = read_inventory()
    result: dict[str, dict[str, Any]] = {}
    for key, entry in slots.items():
        try:
            spool_id = str(uuid.uuid5(SPOOL_NAMESPACE, f"legacy:{key}"))
            if spool_id in payload["spools"]:
                continue
            scope = str(entry.get("printer_scope") or "default")
            result[spool_id] = {
                "id": spool_id,
                "label_code": _label_code(spool_id),
                "material": "",
                "color": "",
                "manufacturer": "",
                "sku": "",
                "diameter_mm": float(entry.get("diameter_mm", 1.75)),
                "density_g_cm3": entry.get("density_g_cm3"),
                "remaining_grams": float(entry["remaining_grams"]),
                "created_at": str(entry["baseline_at"]),
                "notes": "",
                "legacy_location": {
                    "printer_scope": scope,
                    "unit": int(entry["unit"]),
                    "slot": int(entry["slot"]),
                },
                "legacy": True,
            }
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    return result


def list_spools(
    *,
    path: Path | None = None,
    records: tuple[PrintRecord, ...] = (),
    printer_key: str = "",
    low_threshold_grams: float = 50.0,
) -> tuple[dict[str, Any], ...]:
    """List catalogue entries and safely expose legacy slot estimates."""
    payload = _read_payload(path)
    spools = dict(payload["spools"])
    spools.update(_legacy_spools(payload))
    assignments = payload["assignments"]
    result = []
    summaries = spool_summary(records, printer_key=printer_key, low_threshold_grams=low_threshold_grams)
    consumption = _spool_consumption(records, spools)
    for spool_id, value in spools.items():
        if not isinstance(value, dict):
            continue
        item = dict(value)
        item["id"] = str(item.get("id") or spool_id)
        item["label_code"] = str(item.get("label_code") or _label_code(item["id"]))
        assigned = next(
            (
                dict(location)
                for location in assignments.values()
                if isinstance(location, dict) and location.get("spool_id") == spool_id
            ),
            None,
        )
        legacy_location = item.get("legacy_location")
        if assigned is None and legacy_location:
            legacy_scope = str(legacy_location.get("printer_scope") or "default")
            legacy_unit, legacy_slot = int(legacy_location["unit"]), int(legacy_location["slot"])
            old_key = f"{legacy_scope}:{legacy_unit}:{legacy_slot}"
            old_entry = read_inventory().get(old_key)
            if old_entry is None or old_entry.get("spool_id") not in {None, spool_id}:
                legacy_location = None
        item["location"] = assigned or legacy_location
        item["remaining_source"] = (
            "external_untracked"
            if item["location"] and item["location"].get("feeder") == "external"
            else "last_saved"
            if item["location"]
            else "manual"
        )
        if (
            item["location"]
            and item["location"].get("feeder") != "external"
            and item["location"].get("printer_scope") == _scope(printer_key)
        ):
            estimate = next(
                (
                    summary
                    for summary in summaries
                    if summary["ace_unit"] == item["location"].get("unit")
                    and summary["slot"] == item["location"].get("slot")
                ),
                None,
            )
            if estimate and estimate.get("spool_id") in {None, item["id"]}:
                item["remaining_grams"] = estimate["estimated_remaining_grams"]
                item["remaining_source"] = "estimate"
                item["known_usage_records"] = estimate["known_usage_records"]
                item["unknown_usage_records"] = estimate["unknown_usage_records"]
        item["estimated_remaining_value"] = None
        item["value_currency"] = None
        usage = consumption.get(item["id"], {})
        item["history_usage_grams"] = usage.get("usage_grams")
        item["history_known_usage_records"] = usage.get("known_records", 0)
        item["history_unknown_usage_records"] = usage.get("unknown_records", 0)
        item["history_usage_calculation"] = usage.get("calculation", "unknown")
        item["history_usage_source"] = "stable_assignment_at_observed_print_start_and_end" if usage else "unknown"
        item["estimated_consumption_cost"] = None
        item["consumption_cost_currency"] = None
        price = item.get("purchase_price")
        currency = item.get("currency")
        full_weight = item.get("full_filament_grams")
        if price is not None and currency and full_weight:
            try:
                full_mass = Decimal(str(full_weight))
                amount = Decimal(str(price))
                remaining_mass = Decimal(str(item.get("remaining_grams", 0)))
                if (
                    full_mass > 0
                    and amount.is_finite()
                    and remaining_mass.is_finite()
                    and re.fullmatch(r"[A-Z]{3}", str(currency), flags=re.ASCII)
                ):
                    value = amount * remaining_mass / full_mass
                    item["estimated_remaining_value"] = format(
                        value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f"
                    )
                    item["value_currency"] = str(currency)
                    consumed_mass = Decimal(str(usage.get("usage_grams") or 0))
                    if usage.get("known_records", 0) and consumed_mass.is_finite():
                        cost = amount * consumed_mass / full_mass
                        item["estimated_consumption_cost"] = format(
                            cost.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), ".2f"
                        )
                        item["consumption_cost_currency"] = str(currency)
            except (InvalidOperation, TypeError, ValueError, ZeroDivisionError):
                pass
        result.append(item)
    result.sort(key=lambda item: (str(item.get("material", "")).casefold(), item["label_code"]))
    return tuple(result)


def _spool_consumption(records: tuple[PrintRecord, ...], spools: dict[str, Any]) -> dict[str, dict[str, Any]]:
    usage: dict[str, dict[str, Any]] = {}
    for record in records:
        assignments = dict(record.feed_spool_ids)
        if record.start_observed is not True:
            continue
        if len(record.feed_locations) != 1:
            for spool_id in assignments.values():
                aggregate = usage.setdefault(
                    spool_id,
                    {"usage_grams": 0.0, "known_records": 0, "unknown_records": 0, "direct": 0, "converted": 0},
                )
                aggregate["unknown_records"] += 1
            continue
        location = record.feed_locations[0]
        spool_id = assignments.get(location)
        if not spool_id or location == "external":
            continue
        spool = spools.get(spool_id)
        if not isinstance(spool, dict):
            continue
        aggregate = usage.setdefault(
            spool_id,
            {"usage_grams": 0.0, "known_records": 0, "unknown_records": 0, "direct": 0, "converted": 0},
        )
        try:
            density = float(spool["density_g_cm3"]) if spool.get("density_g_cm3") is not None else None
            diameter = float(spool.get("diameter_mm", 1.75))
            grams = usage_grams(
                record.material_usage,
                record.material_usage_unit,
                density_g_cm3=density,
                diameter_mm=diameter,
            )
        except (TypeError, ValueError, OverflowError):
            grams = None
        if grams is None:
            aggregate["unknown_records"] += 1
        else:
            aggregate["usage_grams"] += grams
            aggregate["known_records"] += 1
            if record.material_usage_unit.lower() in {"mm", "мм"}:
                aggregate["converted"] += 1
            else:
                aggregate["direct"] += 1
    for aggregate in usage.values():
        aggregate["calculation"] = (
            "mixed"
            if aggregate["direct"] and aggregate["converted"]
            else "reported_grams"
            if aggregate["direct"]
            else "length_to_grams"
            if aggregate["converted"]
            else "unknown"
        )
        if aggregate["known_records"]:
            aggregate["usage_grams"] = round(aggregate["usage_grams"], 1)
        else:
            aggregate["usage_grams"] = None
    return usage


def spool_assignment_snapshot(*, printer_key: str = "", path: Path | None = None) -> dict[str, tuple[str, str]]:
    """Return current physical spool assignments and their start timestamps."""
    scope = _scope(printer_key)
    payload = _read_payload(path)
    result: dict[str, tuple[str, str]] = {}
    for location in payload["assignments"].values():
        if not isinstance(location, dict) or location.get("printer_scope") != scope:
            continue
        spool_id = str(location.get("spool_id") or "")
        assigned_at = str(location.get("assigned_at") or "")
        if not spool_id or not assigned_at:
            continue
        if location.get("feeder") == "external":
            key = "external"
        else:
            try:
                key = f"ace:{int(location['unit'])}:{int(location['slot'])}"
            except (KeyError, TypeError, ValueError):
                continue
        result[key] = (spool_id, assigned_at)
    return result


def add_spool(
    material: str,
    color: str,
    *,
    remaining_grams: float,
    diameter_mm: float = 1.75,
    density_g_cm3: float | None = None,
    manufacturer: str = "",
    sku: str = "",
    notes: str = "",
    full_filament_grams: float | None = None,
    empty_spool_grams: float | None = None,
    purchase_price: str | float | None = None,
    currency: str = "",
    path: Path | None = None,
) -> dict[str, Any]:
    """Create a uniquely identified spool record."""
    material, color = material.strip(), color.strip()
    if not material or not color:
        raise ValueError("material and color are required")
    if not 0 <= remaining_grams <= 10_000:
        raise ValueError("remaining weight must be between 0 and 10000 grams")
    if not 1.5 <= diameter_mm <= 2.0:
        raise ValueError("filament diameter must be between 1.5 and 2.0 mm")
    if density_g_cm3 is not None and not 0.8 <= density_g_cm3 <= 2.0:
        raise ValueError("filament density must be between 0.8 and 2.0 g/cm3")
    for label, amount in (("full filament weight", full_filament_grams), ("empty spool weight", empty_spool_grams)):
        if amount is not None and not 0 <= amount <= 10_000:
            raise ValueError(f"{label} must be between 0 and 10000 grams")
    if full_filament_grams is not None and remaining_grams > full_filament_grams:
        raise ValueError("remaining weight cannot exceed full filament weight")
    price_text, currency_code = _price_fields(purchase_price, currency)
    payload = _read_payload(path)
    payload["spools"].update(_legacy_spools(payload))
    label_codes = {str(item.get("label_code")) for item in payload["spools"].values() if isinstance(item, dict)}
    spool_id = str(uuid.uuid4())
    while _label_code(spool_id) in label_codes:
        spool_id = str(uuid.uuid4())
    spool = {
        "id": spool_id,
        "label_code": _label_code(spool_id),
        "material": material[:80],
        "color": color[:80],
        "manufacturer": manufacturer.strip()[:100],
        "sku": sku.strip()[:100],
        "diameter_mm": float(diameter_mm),
        "density_g_cm3": float(density_g_cm3) if density_g_cm3 is not None else None,
        "full_filament_grams": float(full_filament_grams) if full_filament_grams is not None else None,
        "empty_spool_grams": float(empty_spool_grams) if empty_spool_grams is not None else None,
        "purchase_price": price_text,
        "currency": currency_code,
        "remaining_grams": round(float(remaining_grams), 1),
        "created_at": _timestamp(),
        "notes": notes.strip()[:500],
    }
    payload["spools"][spool_id] = spool
    _write_payload(payload, path)
    return spool


def find_spool(identifier: str, *, path: Path | None = None) -> dict[str, Any]:
    """Resolve a UUID, short label code, or scanned QR payload."""
    value = identifier.strip()
    if value.startswith(QR_PREFIX):
        value = value[len(QR_PREFIX) :]
    for spool in list_spools(path=path):
        if value.casefold() in {str(spool["id"]).casefold(), str(spool["label_code"]).casefold()}:
            return spool
    raise ValueError("spool ID not found")


def annotate_material_cost(record: PrintRecord, *, path: Path | None = None) -> PrintRecord:
    """Snapshot a material estimate only for one stable, priced physical spool."""
    if record.material_cost and record.material_currency:
        return record
    if record.start_observed is not True or len(record.feed_locations) != 1:
        return record
    location = record.feed_locations[0]
    if location == "external":
        return record
    assignments = dict(record.feed_spool_ids)
    spool_id = assignments.get(location)
    if not spool_id or len(assignments) != 1:
        return record
    spool = _read_payload(path)["spools"].get(spool_id)
    if not isinstance(spool, dict):
        return record
    try:
        full_weight = Decimal(str(spool["full_filament_grams"]))
        purchase_price = Decimal(str(spool["purchase_price"]))
        density = float(spool["density_g_cm3"]) if spool.get("density_g_cm3") is not None else None
        diameter = float(spool.get("diameter_mm", 1.75))
        currency = str(spool.get("currency") or "")
        grams = usage_grams(
            record.material_usage,
            record.material_usage_unit,
            density_g_cm3=density,
            diameter_mm=diameter,
        )
    except (KeyError, InvalidOperation, TypeError, ValueError, OverflowError):
        return record
    if (
        not full_weight.is_finite()
        or full_weight <= 0
        or not purchase_price.is_finite()
        or purchase_price < 0
        or grams is None
        or not math.isfinite(grams)
        or grams < 0
        or not re.fullmatch(r"[A-Z]{3}", currency, flags=re.ASCII)
    ):
        return record
    amount = (purchase_price * Decimal(str(grams)) / full_weight).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return replace(record, material_cost=format(amount, ".2f"), material_currency=currency)


def _assignment_key(printer_key: str, unit: int, slot: int) -> str:
    return f"{_scope(printer_key)}:{unit}:{slot}"


def _external_key(printer_key: str) -> str:
    return f"{_scope(printer_key)}:external"


def assign_spool(
    spool_id: str,
    unit: int,
    slot: int,
    records: tuple[PrintRecord, ...],
    *,
    printer_key: str = "",
    path: Path | None = None,
) -> dict[str, Any]:
    """Assign a physical spool to a feeder and start a fresh remaining-weight baseline."""
    spool = find_spool(spool_id, path=path)
    if not 1 <= unit <= 8 or not 1 <= slot <= 4:
        raise ValueError("ACE unit must be 1..8 and slot must be 1..4")
    payload = _read_payload(path)
    payload["spools"].update(_legacy_spools(payload))
    scope, key = _scope(printer_key), _assignment_key(printer_key, unit, slot)
    target_spool_id = spool["id"]
    if any(
        location.get("spool_id") == target_spool_id and location.get("printer_scope") != scope
        for location in payload["assignments"].values()
        if isinstance(location, dict)
    ):
        raise ValueError("unassign this spool from its current printer before moving it to another printer")
    slot_current = next(
        (
            item
            for item in spool_summary(records, printer_key=printer_key)
            if item["ace_unit"] == unit and item["slot"] == slot
        ),
        None,
    )
    if slot_current:
        legacy_id = str(uuid.uuid5(SPOOL_NAMESPACE, f"legacy:{scope}:{unit}:{slot}"))
        current_id = str(slot_current.get("spool_id") or legacy_id)
        if current_id in payload["spools"]:
            payload["spools"][current_id]["remaining_grams"] = slot_current["estimated_remaining_grams"]
    # Freeze the old spool's estimate before detaching its baseline.
    old = payload["assignments"].get(key)
    if isinstance(old, dict):
        old_id = old.get("spool_id")
        current = next(
            (item for item in spool_summary(records, printer_key=printer_key) if item["spool_id"] == old_id), None
        )
        if current and old_id in payload["spools"]:
            payload["spools"][old_id]["remaining_grams"] = current["estimated_remaining_grams"]
        remove_spool_baseline(unit, slot, printer_key=printer_key)
        payload["assignments"].pop(key, None)
        payload["events"].append(
            {
                "at": _timestamp(),
                "spool_id": old_id,
                "action": "unassigned",
                "printer_scope": scope,
                "unit": unit,
                "slot": slot,
            }
        )
    # A spool can occupy only one feeder. Detaching elsewhere also freezes its estimate.
    for assigned_key, location in list(payload["assignments"].items()):
        if location.get("spool_id") != target_spool_id:
            continue
        if location.get("feeder") != "external":
            prior_unit, prior_slot = int(location["unit"]), int(location["slot"])
            current = next(
                (
                    item
                    for item in spool_summary(records, printer_key=printer_key)
                    if item["spool_id"] == target_spool_id
                ),
                None,
            )
            if current:
                payload["spools"][target_spool_id]["remaining_grams"] = current["estimated_remaining_grams"]
            remove_spool_baseline(prior_unit, prior_slot, printer_key=printer_key)
        else:
            prior_unit = prior_slot = None
        payload["events"].append(
            {
                "at": _timestamp(),
                "spool_id": target_spool_id,
                "action": "unassigned",
                "printer_scope": scope,
                "feeder": location.get("feeder", "ace"),
                "unit": prior_unit,
                "slot": prior_slot,
            }
        )
        payload["assignments"].pop(assigned_key, None)
    spool = payload["spools"][target_spool_id]
    set_spool_baseline(
        unit,
        slot,
        float(spool.get("remaining_grams", 0)),
        printer_key=printer_key,
        density_g_cm3=spool.get("density_g_cm3"),
        diameter_mm=float(spool.get("diameter_mm", 1.75)),
        spool_id=target_spool_id,
    )
    payload["assignments"][key] = {
        "spool_id": target_spool_id,
        "printer_scope": scope,
        "unit": unit,
        "slot": slot,
        "assigned_at": _timestamp(),
    }
    payload["events"].append(
        {
            "at": _timestamp(),
            "spool_id": target_spool_id,
            "action": "assigned",
            "printer_scope": scope,
            "unit": unit,
            "slot": slot,
        }
    )
    payload["events"] = payload["events"][-1000:]
    _write_payload(payload, path)
    return {**spool, "location": dict(payload["assignments"][key])}


def assign_external_spool(
    spool_id: str,
    records: tuple[PrintRecord, ...],
    *,
    printer_key: str = "",
    path: Path | None = None,
) -> dict[str, Any]:
    """Assign a spool to the external holder; usage stays manual until reported by a source."""
    spool = find_spool(spool_id, path=path)
    payload = _read_payload(path)
    payload["spools"].update(_legacy_spools(payload))
    target_spool_id = spool["id"]
    scope, key = _scope(printer_key), _external_key(printer_key)
    if any(
        location.get("spool_id") == target_spool_id and location.get("printer_scope") != scope
        for location in payload["assignments"].values()
        if isinstance(location, dict)
    ):
        raise ValueError("unassign this spool from its current printer before moving it to another printer")
    old = payload["assignments"].get(key)
    if isinstance(old, dict):
        old_id = old.get("spool_id")
        if old.get("feeder") != "external":
            current = next(
                (item for item in spool_summary(records, printer_key=printer_key) if item["spool_id"] == old_id), None
            )
            if current and old_id in payload["spools"]:
                payload["spools"][old_id]["remaining_grams"] = current["estimated_remaining_grams"]
            remove_spool_baseline(int(old["unit"]), int(old["slot"]), printer_key=printer_key)
        payload["assignments"].pop(key, None)
        if old_id != target_spool_id:
            payload["events"].append(
                {
                    "at": _timestamp(),
                    "spool_id": old_id,
                    "action": "unassigned",
                    "printer_scope": scope,
                    "feeder": "external",
                }
            )
    for assigned_key, location in list(payload["assignments"].items()):
        if location.get("spool_id") != target_spool_id:
            continue
        if location.get("feeder") != "external":
            prior_unit, prior_slot = int(location["unit"]), int(location["slot"])
            current = next(
                (
                    item
                    for item in spool_summary(records, printer_key=printer_key)
                    if item["spool_id"] == target_spool_id
                ),
                None,
            )
            if current:
                payload["spools"][target_spool_id]["remaining_grams"] = current["estimated_remaining_grams"]
            remove_spool_baseline(prior_unit, prior_slot, printer_key=printer_key)
            payload["events"].append(
                {
                    "at": _timestamp(),
                    "spool_id": target_spool_id,
                    "action": "unassigned",
                    "printer_scope": scope,
                    "unit": prior_unit,
                    "slot": prior_slot,
                }
            )
        payload["assignments"].pop(assigned_key, None)
    assignment = {
        "spool_id": target_spool_id,
        "printer_scope": scope,
        "feeder": "external",
        "assigned_at": _timestamp(),
    }
    payload["assignments"][key] = assignment
    payload["events"].append(
        {
            "at": _timestamp(),
            "spool_id": target_spool_id,
            "action": "assigned",
            "printer_scope": scope,
            "feeder": "external",
        }
    )
    payload["events"] = payload["events"][-1000:]
    _write_payload(payload, path)
    return {**payload["spools"][target_spool_id], "location": assignment}


def unassign_external_spool(*, printer_key: str = "", path: Path | None = None) -> dict[str, Any] | None:
    """Remove the external-holder assignment without claiming an automatic usage estimate."""
    payload = _read_payload(path)
    key = _external_key(printer_key)
    assignment = payload["assignments"].pop(key, None)
    if not isinstance(assignment, dict):
        return None
    spool_id = assignment.get("spool_id")
    payload["events"].append(
        {
            "at": _timestamp(),
            "spool_id": spool_id,
            "action": "unassigned",
            "printer_scope": _scope(printer_key),
            "feeder": "external",
        }
    )
    payload["events"] = payload["events"][-1000:]
    _write_payload(payload, path)
    return payload["spools"].get(spool_id)


def adjust_spool_weight(
    identifier: str,
    remaining_grams: float,
    *,
    reason: str = "",
    printer_key: str = "",
    path: Path | None = None,
) -> dict[str, Any]:
    """Record a manual weighing/correction and reset an assigned ACE baseline."""
    if not 0 <= remaining_grams <= 10_000:
        raise ValueError("remaining weight must be between 0 and 10000 grams")
    payload = _read_payload(path)
    payload["spools"].update(_legacy_spools(payload))
    spool = find_spool(identifier, path=path)
    spool_id = spool["id"]
    spool = payload["spools"][spool_id]
    full_weight = spool.get("full_filament_grams")
    if full_weight is not None and remaining_grams > float(full_weight):
        raise ValueError("remaining weight cannot exceed full filament weight")
    location = next(
        (item for item in payload["assignments"].values() if item.get("spool_id") == spool_id),
        spool.get("legacy_location"),
    )
    if location and location.get("printer_scope") != _scope(printer_key):
        raise ValueError("select the printer where this spool is currently assigned")
    previous = float(spool.get("remaining_grams", remaining_grams))
    spool["remaining_grams"] = round(float(remaining_grams), 1)
    spool["remaining_updated_at"] = _timestamp()
    spool["remaining_source"] = "manual"
    if location and location.get("feeder") != "external" and location.get("unit") and location.get("slot"):
        set_spool_baseline(
            int(location["unit"]),
            int(location["slot"]),
            remaining_grams,
            printer_key=printer_key,
            density_g_cm3=spool.get("density_g_cm3"),
            diameter_mm=float(spool.get("diameter_mm", 1.75)),
            spool_id=spool_id,
        )
    payload["events"].append(
        {
            "at": _timestamp(),
            "spool_id": spool_id,
            "action": "weight_adjusted",
            "previous_grams": round(previous, 1),
            "remaining_grams": round(float(remaining_grams), 1),
            "reason": reason.strip()[:240],
            "printer_scope": _scope(printer_key) if location else None,
        }
    )
    payload["events"] = payload["events"][-1000:]
    _write_payload(payload, path)
    return spool


def change_spool_stock(
    identifier: str,
    grams: float,
    *,
    receive: bool,
    reason: str = "",
    printer_key: str = "",
    path: Path | None = None,
) -> dict[str, Any]:
    """Record a manual filament receipt or use operation in grams."""
    if not 0 < grams <= 10_000:
        raise ValueError("stock change must be between 0 and 10000 grams")
    payload = _read_payload(path)
    payload["spools"].update(_legacy_spools(payload))
    spool_id = find_spool(identifier, path=path)["id"]
    spool = payload["spools"][spool_id]
    location = next(
        (item for item in payload["assignments"].values() if item.get("spool_id") == spool_id),
        spool.get("legacy_location"),
    )
    if location and location.get("printer_scope") != _scope(printer_key):
        raise ValueError("select the printer where this spool is currently assigned")
    previous = float(spool.get("remaining_grams", 0))
    remaining = previous + grams if receive else previous - grams
    if remaining < 0:
        raise ValueError("stock use cannot exceed the recorded remaining weight")
    full_weight = spool.get("full_filament_grams")
    if full_weight is not None and remaining > float(full_weight):
        raise ValueError("stock receipt cannot exceed full filament weight")
    spool["remaining_grams"] = round(remaining, 1)
    spool["remaining_updated_at"] = _timestamp()
    spool["remaining_source"] = "manual"
    if location and location.get("feeder") != "external" and location.get("unit") and location.get("slot"):
        set_spool_baseline(
            int(location["unit"]),
            int(location["slot"]),
            remaining,
            printer_key=printer_key,
            density_g_cm3=spool.get("density_g_cm3"),
            diameter_mm=float(spool.get("diameter_mm", 1.75)),
            spool_id=spool_id,
        )
    payload["events"].append(
        {
            "at": _timestamp(),
            "spool_id": spool_id,
            "action": "stock_received" if receive else "stock_used",
            "amount_grams": round(float(grams), 1),
            "previous_grams": round(previous, 1),
            "remaining_grams": round(remaining, 1),
            "reason": reason.strip()[:240],
            "printer_scope": _scope(printer_key) if location else None,
        }
    )
    payload["events"] = payload["events"][-1000:]
    _write_payload(payload, path)
    return spool


def spool_events(identifier: str, *, path: Path | None = None) -> tuple[dict[str, Any], ...]:
    """Return the bounded local movement and weight-adjustment log for a spool."""
    spool_id = find_spool(identifier, path=path)["id"]
    payload = _read_payload(path)
    return tuple(event for event in payload["events"] if isinstance(event, dict) and event.get("spool_id") == spool_id)


def unassign_spool(
    unit: int,
    slot: int,
    records: tuple[PrintRecord, ...],
    *,
    printer_key: str = "",
    path: Path | None = None,
) -> dict[str, Any] | None:
    """Detach a spool from an ACE slot while retaining its current estimate."""
    if not 1 <= unit <= 8 or not 1 <= slot <= 4:
        raise ValueError("ACE unit must be 1..8 and slot must be 1..4")
    payload = _read_payload(path)
    key = _assignment_key(printer_key, unit, slot)
    assignment = payload["assignments"].pop(key, None)
    if not isinstance(assignment, dict):
        return None
    spool_id = assignment.get("spool_id")
    current = next(
        (item for item in spool_summary(records, printer_key=printer_key) if item["spool_id"] == spool_id), None
    )
    if current and spool_id in payload["spools"]:
        payload["spools"][spool_id]["remaining_grams"] = current["estimated_remaining_grams"]
    remove_spool_baseline(unit, slot, printer_key=printer_key)
    payload["events"].append(
        {
            "at": _timestamp(),
            "spool_id": spool_id,
            "action": "unassigned",
            "printer_scope": _scope(printer_key),
            "unit": unit,
            "slot": slot,
        }
    )
    payload["events"] = payload["events"][-1000:]
    _write_payload(payload, path)
    return payload["spools"].get(spool_id)


def label_payload(spool: dict[str, Any]) -> str:
    """Return the non-secret QR payload for a spool."""
    return QR_PREFIX + _valid_spool_id(str(spool["id"]))


def _label_svg(spool: dict[str, Any]) -> str:
    payload = label_payload(spool)
    try:
        import segno
    except ImportError:
        encoder = shutil.which("qrencode")
        if not encoder:
            raise ImportError("install the project dependencies or install qrencode to generate QR labels")
        try:
            result = subprocess.run(
                [encoder, "-t", "SVG", "-o", "-", "-s", "3", "-m", "2"],
                input=payload.encode("utf-8"),
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            raise ValueError("QR encoder failed to create the label") from exc
        qr_svg = result.stdout.decode("utf-8")
    else:
        from io import StringIO

        qr = segno.make(payload, error="m")
        stream = StringIO()
        qr.save(stream, kind="svg", scale=3, border=2, xmldecl=False, nl=False)
        qr_svg = stream.getvalue()
    qr_svg = qr_svg.replace('width="', 'width="20mm" data-qr-width="', 1)
    qr_svg = qr_svg.replace('height="', 'height="20mm" data-qr-height="', 1)
    code = html.escape(str(spool.get("label_code", _label_code(str(spool["id"])))), quote=True)
    material = html.escape(str(spool.get("material") or "Unknown material"), quote=True)
    color = html.escape(str(spool.get("color") or "Unknown color"), quote=True)
    return (
        '<article class="label"><div class="qr">' + qr_svg + '</div><div class="text">'
        f"<strong>{code}</strong><span>{material}</span><span>{color}</span></div></article>"
    )


def write_labels_html(identifiers: tuple[str, ...], destination: Path, *, path: Path | None = None) -> None:
    """Create a printable A4 HTML sheet with 50 × 30 mm labels and inline QR codes."""
    if not identifiers:
        raise ValueError("provide at least one spool ID")
    spools = [find_spool(identifier, path=path) for identifier in identifiers]
    labels = "\n".join(_label_svg(spool) for spool in spools)
    document = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Spool labels</title>
<style>
@page {{ size: A4; margin: 10mm; }}
* {{ box-sizing: border-box; }}
body {{ margin: 0; font: 9pt sans-serif; color: #111; }}
.sheet {{ display: grid; grid-template-columns: repeat(3, 50mm); grid-auto-rows: 30mm; gap: 2mm; }}
.label {{ width: 50mm; height: 30mm; display: flex; align-items: center; gap: 1.5mm; padding: 2mm; overflow: hidden; break-inside: avoid; }}
.qr, .qr svg {{ width: 20mm; height: 20mm; flex: 0 0 20mm; }}
.text {{ min-width: 0; display: flex; flex-direction: column; gap: 1mm; overflow-wrap: anywhere; }}
.text strong {{ font-size: 11pt; }} .text span {{ font-size: 8pt; }}
@media screen {{ body {{ background: #e7e9ed; padding: 10mm; }} .sheet {{ background: white; width: max-content; padding: 5mm; }} .label {{ outline: 0.2mm dashed #aaa; }} }}
</style></head><body><main class="sheet">{labels}</main></body></html>"""
    destination = destination.expanduser()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temp_path = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), 0o600)
            except (AttributeError, OSError):
                pass
            stream.write(document)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, destination)
        temp_path = None
        try:
            destination.chmod(0o600)
        except OSError:
            pass
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
