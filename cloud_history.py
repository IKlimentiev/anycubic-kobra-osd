"""Read-only Cloud project and file views with explicit provenance."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from typing import Any

from print_history import PrintRecord


MAX_CLOUD_HISTORY_PAGES = 25
MAX_CLOUD_FILE_PAGES = 20
CLOUD_PAGE_SIZE = 50


@dataclass(frozen=True)
class CloudFile:
    filename: str
    source_id: str = ""
    size_bytes: int | None = None
    estimated_seconds: float | None = None
    material: str = ""
    layer_height: str = ""
    estimated_filament_mm: float | None = None
    dimensions_mm: tuple[float | None, float | None, float | None] | None = None

    def as_public_dict(self) -> dict[str, Any]:
        """Return only allowlisted metadata; never expose URLs, tokens, or API payloads."""
        value = asdict(self)
        value.pop("source_id", None)
        value["source"] = "cloud"
        value["estimated_filament_source"] = "slicer"
        return value


def _value(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        value = obj
        for part in name.split("."):
            value = value.get(part) if isinstance(value, dict) else getattr(value, part, None)
            if value is None:
                break
        if value is not None:
            return value
    return default


def _safe_text(value: Any, limit: int = 240) -> str:
    if not isinstance(value, (str, int, float)):
        return ""
    return " ".join(str(value).split())[:limit]


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        result = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result >= 0 and result < float("inf") else None


def _utc_timestamp(value: Any) -> tuple[str, str] | None:
    """Return normalized ISO time and the untouched source representation."""
    if value is None or isinstance(value, bool):
        return None
    raw = _safe_text(value, 80)
    try:
        if isinstance(value, (int, float)) or raw.isdecimal():
            timestamp = float(value)
            # Millisecond Unix timestamps are common in event payloads.
            if timestamp > 100_000_000_000:
                timestamp /= 1000
            parsed = datetime.fromtimestamp(timestamp, UTC)
        else:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            parsed = parsed.astimezone(UTC)
    except (OSError, OverflowError, TypeError, ValueError):
        return None
    return parsed.isoformat(timespec="seconds"), raw


def cloud_project_to_record(project: Any, printer: Any) -> PrintRecord | None:
    """Convert a confirmed Cloud completion without importing slicer estimates as usage."""
    status = _value(project, "raw_print_status")
    try:
        status_value = int(status)
    except (TypeError, ValueError, OverflowError):
        return None
    # AnycubicPrintStatus.Complete is 2 in the installed SDK. Other statuses
    # are deliberately omitted because the API does not distinguish every
    # cancellation/failure outcome consistently across models.
    if status_value != 2:
        return None

    project_id = _value(project, "id")
    printer_id = _value(project, "printer_id", default=_value(printer, "id"))
    if project_id is None or printer_id is None:
        return None
    if str(_value(project, "printer_id", default=printer_id)) != str(_value(printer, "id", default=printer_id)):
        return None

    finished = _utc_timestamp(_value(project, "finished_timestamp"))
    if finished is None:
        return None
    created = _utc_timestamp(_value(project, "created_timestamp"))
    name = _safe_text(_value(project, "name", default="Cloud print")) or "Cloud print"
    printer_name = _safe_text(_value(printer, "name", "model", default="Anycubic printer")) or "Anycubic printer"
    return PrintRecord(
        record_id=f"cloud:{printer_id}:{project_id}"[:80],
        job=name,
        outcome="completed",
        completed_at=finished[0],
        started_at="",
        print_time="—",
        material="—",
        material_usage="—",
        material_usage_source="",
        printer=printer_name,
        progress=100.0,
        start_observed=False,
        record_source="cloud",
        source_record_id=_safe_text(project_id, 80),
        source_created_at=created[1] if created else "",
        source_finished_at=finished[1],
    )


def cloud_file_to_record(cloud_file: Any) -> CloudFile | None:
    """Extract safe, useful Cloud file metadata while dropping opaque payload fields."""
    metadata = _value(cloud_file, "data_object", default={})
    if not isinstance(metadata, dict):
        metadata = {}
    filename = _safe_text(_value(cloud_file, "old_filename", default=metadata.get("name")))
    if not filename:
        return None
    size = _value(cloud_file, "size")
    try:
        size_bytes = max(0, int(size)) if size is not None else None
    except (TypeError, ValueError, OverflowError):
        size_bytes = None
    dimensions = _value(cloud_file, "dimensions", default=metadata.get("dimensions"))
    safe_dimensions: tuple[float | None, float | None, float | None] | None = None
    if isinstance(dimensions, (tuple, list)):
        values = tuple(_finite_number(item) for item in dimensions[:3])
        safe_dimensions = (values + (None, None, None))[:3]  # type: ignore[assignment]
    elif isinstance(dimensions, dict):
        safe_dimensions = tuple(_finite_number(dimensions.get(axis)) for axis in ("x", "y", "z"))  # type: ignore[assignment]
    return CloudFile(
        source_id=_safe_text(_value(cloud_file, "id", default=metadata.get("id")), 80),
        filename=filename,
        size_bytes=size_bytes,
        estimated_seconds=_finite_number(_value(cloud_file, "estimate", default=metadata.get("estimate_seconds"))),
        material=_safe_text(_value(cloud_file, "material_name", default=metadata.get("material")), 80),
        layer_height=_safe_text(_value(cloud_file, "layer_height", default=metadata.get("layer_height")), 40),
        estimated_filament_mm=_finite_number(_value(cloud_file, "supplies_usage", default=metadata.get("filament_mm"))),
        dimensions_mm=safe_dimensions,
    )


async def fetch_completed_cloud_records(api: Any, printer: Any) -> tuple[PrintRecord, ...]:
    """Fetch bounded pages of completed projects for one selected printer."""
    from anycubic_cloud_api import AnycubicPrintStatus

    records: dict[str, PrintRecord] = {}
    for page in range(1, MAX_CLOUD_HISTORY_PAGES + 1):
        projects = await api.list_all_projects(page=page, print_status=AnycubicPrintStatus.Complete)
        if not projects:
            break
        for project in projects:
            record = cloud_project_to_record(project, printer)
            if record is not None:
                records[record.record_id] = record
    return tuple(sorted(records.values(), key=lambda item: item.completed_at, reverse=True))


async def fetch_cloud_files(api: Any) -> tuple[CloudFile, ...]:
    """Fetch a bounded read-only Cloud file listing with safe metadata only."""
    files: dict[str, CloudFile] = {}
    for page in range(1, MAX_CLOUD_FILE_PAGES + 1):
        batch = await api.get_user_cloud_files(page=page, limit=CLOUD_PAGE_SIZE)
        if not batch:
            break
        for index, item in enumerate(batch):
            record = cloud_file_to_record(item)
            if record is not None:
                stable_key = record.source_id or f"page:{page}:index:{index}"
                files[stable_key] = record
        if len(batch) < CLOUD_PAGE_SIZE:
            break
    return tuple(sorted(files.values(), key=lambda item: item.filename.casefold()))
