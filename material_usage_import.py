"""Import user-attributed per-material usage without modifying printer history."""

from __future__ import annotations

import csv
import hashlib
import json
import math
import os
import sys
import tempfile
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

MAX_IMPORT_ROWS = 500
MAX_IMPORT_BYTES = 2_000_000
IMPORT_VERSION = 1
REQUIRED_COLUMNS = {
    "completed_at_utc",
    "job",
    "material",
    "usage",
    "unit",
    "source_type",
    "source",
}


def usage_import_path() -> Path:
    """Return the separate local ledger path."""
    if os.name == "nt":
        base = Path(os.getenv("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.getenv("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "kobra-osd" / "material-usage-imports.json"


def read_usage_imports(path: Path | None = None) -> tuple[dict[str, Any], ...]:
    source = path or usage_import_path()
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return ()
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read imported usage ledger: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("version") != IMPORT_VERSION:
        raise ValueError("unsupported imported usage ledger")
    records = payload.get("records")
    if not isinstance(records, list) or len(records) > MAX_IMPORT_ROWS:
        raise ValueError("invalid imported usage ledger")
    try:
        source.chmod(0o600)
        source.parent.chmod(0o700)
    except OSError:
        pass
    return tuple(record for record in records if isinstance(record, dict))


def import_usage_csv(source: Path, destination: Path | None = None) -> dict[str, int]:
    """Validate and append an attributed CSV; identical rows are idempotent."""
    source = source.expanduser()
    if source.stat().st_size > MAX_IMPORT_BYTES:
        raise ValueError("CSV exceeds the 2 MB import limit")
    with source.open("r", encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream)
        if reader.fieldnames is None or not REQUIRED_COLUMNS.issubset(set(reader.fieldnames)):
            missing = sorted(REQUIRED_COLUMNS - set(reader.fieldnames or ()))
            raise ValueError(f"CSV is missing required columns: {', '.join(missing)}")
        incoming: list[dict[str, Any]] = []
        for line, row in enumerate(reader, start=2):
            if line > MAX_IMPORT_ROWS + 1:
                raise ValueError(f"CSV exceeds the {MAX_IMPORT_ROWS} row import limit")
            incoming.append(_normalize_row(row, line))
    if not incoming:
        raise ValueError("CSV contains no usage rows")

    target = destination or usage_import_path()
    existing = list(read_usage_imports(target))
    seen = {record.get("record_id") for record in existing}
    added = 0
    for record in incoming:
        if record["record_id"] in seen:
            continue
        existing.append(record)
        seen.add(record["record_id"])
        added += 1
    if len(existing) > MAX_IMPORT_ROWS:
        raise ValueError(f"import would exceed the {MAX_IMPORT_ROWS} stored row limit")
    _write_records(target, existing)
    return {"read": len(incoming), "added": added, "duplicates": len(incoming) - added}


def _normalize_row(row: dict[str, str | None], line: int) -> dict[str, Any]:
    def field(name: str, limit: int = 240) -> str:
        value = " ".join((row.get(name) or "").split())
        if not value:
            raise ValueError(f"CSV line {line}: {name} is required")
        if len(value) > limit:
            raise ValueError(f"CSV line {line}: {name} exceeds {limit} characters")
        return value

    timestamp_text = field("completed_at_utc", 40)
    try:
        timestamp = datetime.fromisoformat(timestamp_text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"CSV line {line}: invalid completed_at_utc") from exc
    if timestamp.tzinfo is None:
        raise ValueError(f"CSV line {line}: completed_at_utc must include a timezone")
    unit = field("unit", 8).casefold()
    if unit in {"grams", "gram", "г", "гр"}:
        unit = "g"
    elif unit in {"millimeters", "millimeter", "мм"}:
        unit = "mm"
    if unit not in {"g", "mm"}:
        raise ValueError(f"CSV line {line}: unit must be g or mm")
    source_type = field("source_type", 16).casefold()
    if source_type not in {"measured", "reported"}:
        raise ValueError(f"CSV line {line}: source_type must be measured or reported")
    raw_amount = field("usage", 32).replace(",", ".")
    try:
        amount = Decimal(raw_amount)
    except InvalidOperation as exc:
        raise ValueError(f"CSV line {line}: usage must be a positive number") from exc
    if not amount.is_finite() or amount <= 0 or not math.isfinite(float(amount)):
        raise ValueError(f"CSV line {line}: usage must be a positive finite number")
    normalized = {
        "completed_at_utc": timestamp.astimezone(UTC).isoformat(timespec="seconds"),
        "job": field("job"),
        "material": field("material", 80),
        "usage": format(amount.normalize(), "f"),
        "unit": unit,
        "source_type": source_type,
        "source": field("source"),
        "printer": " ".join((row.get("printer") or "").split())[:100],
    }
    key = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    normalized["record_id"] = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return normalized


def _write_records(path: Path, records: list[dict[str, Any]]) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as stream:
            temporary = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), 0o600)
            except (AttributeError, OSError):
                pass
            json.dump({"version": IMPORT_VERSION, "records": records}, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        temporary = None
        try:
            path.chmod(0o600)
        except OSError:
            pass
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def filter_usage_imports(
    records: tuple[dict[str, Any], ...],
    *,
    since: datetime | None = None,
    until: datetime | None = None,
    material: str = "",
    printer: str = "",
    job: str = "",
) -> tuple[dict[str, Any], ...]:
    selected: list[dict[str, Any]] = []
    for record in records:
        try:
            completed = datetime.fromisoformat(str(record["completed_at_utc"]))
            amount = Decimal(str(record["usage"]))
            if (
                completed.tzinfo is None
                or not amount.is_finite()
                or amount <= 0
                or not math.isfinite(float(amount))
                or record.get("unit") not in {"g", "mm"}
                or record.get("source_type") not in {"measured", "reported"}
                or not str(record.get("material", "")).strip()
                or not str(record.get("source", "")).strip()
            ):
                continue
        except (KeyError, TypeError, ValueError, InvalidOperation):
            continue
        if since and completed < since:
            continue
        if until and completed > until:
            continue
        if material and str(record.get("material", "")).casefold() != material.casefold():
            continue
        if printer and str(record.get("printer", "")).casefold() != printer.casefold():
            continue
        if job and job.casefold() not in str(record.get("job", "")).casefold():
            continue
        selected.append(record)
    return tuple(selected)


def summarize_imported_usage(records: tuple[dict[str, Any], ...]) -> dict[str, Any]:
    materials: dict[str, dict[str, Any]] = {}
    for record in records:
        name = str(record["material"])
        item = materials.setdefault(
            name,
            {
                "records": 0,
                "usage_g": 0.0,
                "usage_mm": 0.0,
                "usage_g_records": 0,
                "usage_mm_records": 0,
                "sources": {},
            },
        )
        unit = str(record["unit"])
        source_type = str(record["source_type"])
        source = str(record["source"])
        source_key = (source_type, source)
        source_item = item["sources"].setdefault(
            source_key,
            {
                "source_type": source_type,
                "source": source,
                "records": 0,
                "usage_g": 0.0,
                "usage_mm": 0.0,
                "usage_g_records": 0,
                "usage_mm_records": 0,
            },
        )
        item["records"] += 1
        source_item["records"] += 1
        key = "usage_g" if unit == "g" else "usage_mm"
        count_key = "usage_g_records" if unit == "g" else "usage_mm_records"
        item[key] += float(record["usage"])
        item[count_key] += 1
        source_item[key] += float(record["usage"])
        source_item[count_key] += 1
    for item in materials.values():
        for values in (item, *item["sources"].values()):
            if not values["usage_g_records"]:
                values["usage_g"] = None
            else:
                values["usage_g"] = round(values["usage_g"], 3)
            if not values["usage_mm_records"]:
                values["usage_mm"] = None
            else:
                values["usage_mm"] = round(values["usage_mm"], 3)
        item["sources"] = [
            item["sources"][key] for key in sorted(item["sources"], key=lambda value: (value[0], value[1].casefold()))
        ]
    return {
        "record_count": len(records),
        "materials": materials,
        "source_types": {
            kind: sum(record["source_type"] == kind for record in records) for kind in ("measured", "reported")
        },
    }
