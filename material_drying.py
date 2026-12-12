"""Private catalogue of user-supplied filament drying profiles."""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any


PROFILE_VERSION = 1
MAX_PROFILE_FILE_BYTES = 2 * 1024 * 1024
MAX_PROFILES = 1000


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
