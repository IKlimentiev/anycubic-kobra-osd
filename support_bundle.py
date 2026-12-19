"""Create a small support archive containing only explicitly safe diagnostics."""

from __future__ import annotations

import importlib.metadata
import json
import os
import platform
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from config import config_path


try:
    APP_VERSION = importlib.metadata.version("kobra-s1-osd")
except importlib.metadata.PackageNotFoundError:
    APP_VERSION = "0.1.0"
SAFE_SETTINGS = (
    "mode",
    "language",
    "poll",
    "camera",
    "camera_quality",
    "notifications",
    "fullscreen",
    "ha_mqtt_enabled",
    "ha_energy_enabled",
)
SAFE_CHOICES = {
    "mode": {"lan", "cloud"},
    "language": {"ru", "en"},
    "camera_quality": {"economy", "balanced", "high"},
}
SAFE_BOOLEANS = {"camera", "notifications", "fullscreen", "ha_mqtt_enabled", "ha_energy_enabled"}
PACKAGES = (
    "kobra-s1-osd",
    "aiohttp",
    "anycubic-lan",
    "anycubic-cloud-api",
    "PyGObject",
    "zeroconf",
    "lib3mf",
    "paho-mqtt",
)


def support_manifest(settings: dict[str, object] | None = None) -> dict[str, object]:
    """Return diagnostics with an allowlist that excludes credentials and endpoints."""
    stored = settings
    if stored is None:
        try:
            raw = json.loads(config_path().read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raw = {}
        stored = raw if isinstance(raw, dict) else {}
    selected: dict[str, object] = {}
    for key in SAFE_SETTINGS:
        value = stored.get(key)
        if key in SAFE_CHOICES and isinstance(value, str) and value in SAFE_CHOICES[key]:
            selected[key] = value
        elif key in SAFE_BOOLEANS and isinstance(value, bool):
            selected[key] = value
        elif key == "poll" and isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 3600:
            selected[key] = value
    package_versions: dict[str, str | None] = {}
    for package in PACKAGES:
        try:
            package_versions[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            package_versions[package] = None
    return {
        "format_version": 1,
        "created_at_utc": datetime.now(UTC).isoformat(timespec="seconds"),
        "application": {"name": "kobra-s1-osd", "version": APP_VERSION},
        "runtime": {
            "python": platform.python_version(),
            "implementation": platform.python_implementation(),
            "platform": platform.system(),
            "platform_release": platform.release(),
            "architecture": platform.machine(),
        },
        "packages": package_versions,
        "settings": selected,
        "privacy": {
            "contains_connection_addresses": False,
            "contains_tokens": False,
            "contains_printer_identifiers": False,
            "contains_history_or_network_payloads": False,
        },
    }


def create_support_bundle(destination: Path, settings: dict[str, object] | None = None) -> Path:
    """Write a 0600 ZIP archive with only the sanitized manifest."""
    output = destination.expanduser()
    output.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=output.parent, prefix=f".{output.name}-", suffix=".tmp", delete=False
        ) as stream:
            temp_path = Path(stream.name)
            try:
                os.fchmod(stream.fileno(), 0o600)
            except (AttributeError, OSError):
                pass
        with ZipFile(temp_path, "w", compression=ZIP_DEFLATED) as archive:
            payload = json.dumps(support_manifest(settings), ensure_ascii=False, indent=2) + "\n"
            archive.writestr("diagnostics.json", payload)
        try:
            temp_path.chmod(0o600)
        except OSError:
            pass
        os.replace(temp_path, output)
        temp_path = None
        try:
            output.chmod(0o600)
        except OSError:
            pass
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return output
