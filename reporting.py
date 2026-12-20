"""Private atomic output helpers for optional local reports."""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
from typing import Callable

from config import config_path
from print_history import history_path
from spool_inventory import inventory_path
from telemetry_timeline import timeline_path


def write_private_report(destination: Path, extension: str, writer: Callable[[Path], None]) -> Path:
    """Write a report atomically with owner-only permissions."""
    destination = destination.expanduser()
    if destination.suffix.casefold() != extension:
        raise ValueError(f"report destination must use the {extension} extension")
    if destination.is_symlink():
        raise ValueError("report destination cannot be a symbolic link")
    if not destination.parent.is_dir():
        raise ValueError("report destination directory does not exist")
    resolved = destination.resolve(strict=False)
    protected = {
        config_path().resolve(strict=False),
        history_path().resolve(strict=False),
        history_path().with_suffix(".json").resolve(strict=False),
        inventory_path().resolve(strict=False),
        timeline_path().resolve(strict=False),
    }
    if resolved in protected or (
        resolved.parent == history_path().parent.resolve(strict=False) and resolved.name.startswith("print-history-")
    ):
        raise ValueError("report destination cannot replace a private application data file")

    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{destination.name}.", suffix=extension, dir=destination.parent
    )
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        temporary.chmod(0o600)
        writer(temporary)
        with temporary.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(temporary, destination)
        try:
            destination.chmod(0o600)
        except OSError:
            pass
        return destination
    except Exception:
        temporary.unlink(missing_ok=True)
        raise


def spool_event_rows(
    records: tuple[object, ...], *, language: str = "ru", limit: int = 300
) -> tuple[dict[str, str], ...]:
    """Return manual history only for physical spools attributed to these jobs."""
    from spool_catalog import list_spools, spool_events

    spool_ids = {
        spool_id for record in records for _location, spool_id in getattr(record, "feed_spool_ids", ()) if spool_id
    }
    if not spool_ids:
        return ()
    missing = "Без метки" if language == "ru" else "Unlabelled spool"
    spool_labels = {
        str(item.get("id")): " / ".join(
            str(item.get(key, "")).strip() for key in ("material", "color") if str(item.get(key, "")).strip()
        )
        for item in list_spools()
        if str(item.get("id", "")) in spool_ids
    }
    action_labels = {
        "ru": {
            "unassigned": "Снята со слота",
            "assigned": "Назначена на слот",
            "weight_adjusted": "Взвешивание или корректировка",
            "stock_received": "Поступление",
            "stock_used": "Ручное списание",
        },
        "en": {
            "unassigned": "Unassigned from slot",
            "assigned": "Assigned to slot",
            "weight_adjusted": "Weighed or adjusted",
            "stock_received": "Stock received",
            "stock_used": "Manual usage",
        },
    }
    actions = action_labels.get(language, action_labels["ru"])
    selected: list[dict[str, str]] = []
    for spool_id in sorted(spool_ids):
        for event in spool_events(spool_id):
            selected.append(
                {
                    "at": str(event.get("at", ""))[:40],
                    "spool": spool_labels.get(spool_id) or missing,
                    "action": actions.get(str(event.get("action", "")), str(event.get("action", "")))[:80],
                    "amount_grams": str(event.get("amount_grams", ""))[:24],
                    "remaining_grams": str(event.get("remaining_grams", ""))[:24],
                }
            )
    selected.sort(key=lambda item: item["at"])
    return tuple(selected[-max(0, limit) :]) if limit else ()
