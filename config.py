"""Persistent and environment-backed configuration for Anycubic OSD."""

from __future__ import annotations

import json
import getpass
import logging
import os
import re
import sys
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlparse


LOGGER = logging.getLogger(__name__)
SETTINGS_VERSION = 1
# Keep accepting the compact ``520x470`` form used by older installations;
# window backends add a safe default position when coordinates are absent.
GEOMETRY_PATTERN = re.compile(r"\d+x\d+(?:[+-]\d+){0,2}")
CAMERA_SCHEMES = {"http", "https", "rtsp"}


@dataclass
class AppConfig:
    mode: str = "lan"
    ip: str = ""
    cloud_token: str = ""
    cloud_auth_mode: str = "web"
    cloud_region: str = "international"
    cloud_printer_id: int | None = None
    cloud_printer_name: str | None = None
    camera_url: str = ""
    camera_quality: str = "high"
    camera_timelapse_interval_seconds: int = 10
    camera_timelapse_max_mb: int = 512
    geometry: str = "520x470+20+20"
    opacity: float = 0.94
    poll: int = 15
    save_window_position: bool = True
    fullscreen: bool = False
    camera: bool = False
    notifications: bool = True
    notify_job_events: bool = True
    notify_long_pause: bool = True
    notify_stale_telemetry: bool = True
    notify_temperature_deviation: bool = False
    alert_pause_minutes: int = 10
    alert_stale_seconds: int = 90
    alert_temperature_delta_c: float = 10.0
    alert_temperature_minutes: int = 5
    alert_cooldown_minutes: int = 30
    history_retention_days: int = 180
    telemetry_retention_days: int = 30
    telemetry_max_mb: int = 32
    spool_low_threshold_grams: float = 50.0
    language: str = "ru"
    log_level: str = "INFO"


CONFIG_KEYS = tuple(field.name for field in fields(AppConfig))
CONFIG_DEFAULTS = AppConfig()
SECRET_SERVICE = "kobra-osd"
ENVIRONMENT_KEYS = {
    "mode": "KOBRA_MODE",
    "ip": "KOBRA_IP",
    "cloud_token": "ANYCUBIC_CLOUD_TOKEN",
    "cloud_auth_mode": "ANYCUBIC_CLOUD_AUTH_MODE",
    "cloud_region": "ANYCUBIC_CLOUD_REGION",
    "cloud_printer_id": "ANYCUBIC_CLOUD_PRINTER_ID",
    "cloud_printer_name": "ANYCUBIC_CLOUD_PRINTER_NAME",
    "camera_url": "KOBRA_CAMERA_URL",
    "camera_quality": "KOBRA_CAMERA_QUALITY",
    "camera_timelapse_interval_seconds": "KOBRA_TIMELAPSE_INTERVAL_SECONDS",
    "camera_timelapse_max_mb": "KOBRA_TIMELAPSE_MAX_MB",
    "geometry": "KOBRA_GEOMETRY",
    "opacity": "KOBRA_OPACITY",
    "poll": "KOBRA_POLL",
    "save_window_position": "KOBRA_SAVE_WINDOW_POSITION",
    "fullscreen": "KOBRA_FULLSCREEN",
    "camera": "KOBRA_CAMERA",
    "notifications": "KOBRA_NOTIFICATIONS",
    "notify_job_events": "KOBRA_NOTIFY_JOB_EVENTS",
    "notify_long_pause": "KOBRA_NOTIFY_LONG_PAUSE",
    "notify_stale_telemetry": "KOBRA_NOTIFY_STALE_TELEMETRY",
    "notify_temperature_deviation": "KOBRA_NOTIFY_TEMPERATURE_DEVIATION",
    "alert_pause_minutes": "KOBRA_ALERT_PAUSE_MINUTES",
    "alert_stale_seconds": "KOBRA_ALERT_STALE_SECONDS",
    "alert_temperature_delta_c": "KOBRA_ALERT_TEMPERATURE_DELTA_C",
    "alert_temperature_minutes": "KOBRA_ALERT_TEMPERATURE_MINUTES",
    "alert_cooldown_minutes": "KOBRA_ALERT_COOLDOWN_MINUTES",
    "telemetry_retention_days": "KOBRA_TELEMETRY_RETENTION_DAYS",
    "telemetry_max_mb": "KOBRA_TELEMETRY_MAX_MB",
    "spool_low_threshold_grams": "KOBRA_SPOOL_LOW_THRESHOLD_GRAMS",
    "language": "KOBRA_LANGUAGE",
    "log_level": "KOBRA_LOG_LEVEL",
}
CHOICES = {
    "mode": {"lan", "cloud"},
    "cloud_auth_mode": {"web", "slicer", "android"},
    "cloud_region": {"international", "china"},
    "camera_quality": {"economy", "balanced", "high"},
    "language": {"ru", "en"},
    "log_level": {"DEBUG", "INFO", "WARNING", "ERROR"},
}


def config_path() -> Path:
    """Return the platform-specific settings path."""
    if os.name == "nt":
        base = Path(os.getenv("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.getenv("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "kobra-osd" / "settings.json"


def _bool_value(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"invalid boolean: {value!r}")


def _int_value(value: Any, *, minimum: int | None = None, maximum: int | None = None) -> int:
    if isinstance(value, bool):
        raise ValueError(f"invalid integer: {value!r}")
    result = int(str(value).strip())
    if minimum is not None and result < minimum:
        raise ValueError(f"value must be >= {minimum}")
    if maximum is not None and result > maximum:
        raise ValueError(f"value must be <= {maximum}")
    return result


def _float_value(value: Any, *, minimum: float, maximum: float) -> float:
    result = float(str(value).strip())
    if not minimum <= result <= maximum:
        raise ValueError(f"value must be between {minimum} and {maximum}")
    return result


def coerce_setting(key: str, value: Any) -> Any:
    """Convert one setting to its canonical type or raise ValueError."""
    if key in CHOICES:
        result = str(value).strip()
        if result not in CHOICES[key]:
            raise ValueError(f"unsupported {key}: {result!r}")
        return result
    if key in {"ip", "cloud_token", "camera_url", "geometry", "cloud_printer_name"}:
        result = "" if value is None else str(value).strip()
        if key == "geometry" and not GEOMETRY_PATTERN.fullmatch(result):
            raise ValueError(f"invalid geometry: {result!r}")
        if key == "camera_url" and result:
            parsed = urlparse(result)
            if parsed.scheme not in CAMERA_SCHEMES or not parsed.netloc:
                raise ValueError("invalid camera URL")
        return result or (None if key == "cloud_printer_name" else "")
    if key == "cloud_printer_id":
        if value is None or str(value).strip() == "":
            return None
        return _int_value(value, minimum=1)
    if key == "opacity":
        return _float_value(value, minimum=0.25, maximum=1.0)
    if key == "poll":
        return _int_value(value, minimum=1, maximum=3600)
    if key == "history_retention_days":
        result = _int_value(value, minimum=0, maximum=3650)
        if result not in {0, 30, 90, 180, 365}:
            raise ValueError("history retention must be 0, 30, 90, 180, or 365 days")
        return result
    if key == "telemetry_retention_days":
        result = _int_value(value, minimum=0, maximum=3650)
        if result not in {0, 7, 30, 90, 365}:
            raise ValueError("telemetry retention must be 0, 7, 30, 90, or 365 days")
        return result
    if key == "telemetry_max_mb":
        result = _int_value(value, minimum=8, maximum=64)
        if result not in {8, 16, 32, 64}:
            raise ValueError("telemetry storage limit must be 8, 16, 32, or 64 MB")
        return result
    if key == "camera_timelapse_interval_seconds":
        interval = _int_value(value, minimum=5, maximum=60)
        if interval not in {5, 10, 20, 30, 60}:
            raise ValueError("timelapse interval must be 5, 10, 20, 30, or 60 seconds")
        return interval
    if key == "camera_timelapse_max_mb":
        storage_limit = _int_value(value, minimum=256, maximum=2048)
        if storage_limit not in {256, 512, 1024, 2048}:
            raise ValueError("timelapse storage limit must be 256, 512, 1024, or 2048 MB")
        return storage_limit
    if key == "alert_pause_minutes":
        result = _int_value(value, minimum=1, maximum=120)
        if result not in {5, 10, 15, 30, 60, 120}:
            raise ValueError("long pause threshold must be 5, 10, 15, 30, 60, or 120 minutes")
        return result
    if key == "alert_stale_seconds":
        result = _int_value(value, minimum=15, maximum=600)
        if result not in {30, 60, 90, 120, 300, 600}:
            raise ValueError("stale telemetry threshold must be 30, 60, 90, 120, 300, or 600 seconds")
        return result
    if key == "alert_temperature_delta_c":
        return _float_value(value, minimum=1.0, maximum=50.0)
    if key == "alert_temperature_minutes":
        result = _int_value(value, minimum=1, maximum=30)
        if result not in {1, 2, 3, 5, 10, 15, 30}:
            raise ValueError("temperature deviation duration must be 1, 2, 3, 5, 10, 15, or 30 minutes")
        return result
    if key == "alert_cooldown_minutes":
        result = _int_value(value, minimum=5, maximum=180)
        if result not in {5, 10, 15, 30, 45, 60, 120, 180}:
            raise ValueError("alert cooldown must be 5, 10, 15, 30, 45, 60, 120, or 180 minutes")
        return result
    if key == "spool_low_threshold_grams":
        return _float_value(value, minimum=0.0, maximum=10_000.0)
    if key in {
        "fullscreen",
        "camera",
        "notifications",
        "notify_job_events",
        "notify_long_pause",
        "notify_stale_telemetry",
        "notify_temperature_deviation",
        "save_window_position",
    }:
        return _bool_value(value)
    raise KeyError(key)


def normalize_settings(values: Mapping[str, Any], *, strict: bool = False) -> dict[str, Any]:
    """Return known settings with canonical types.

    Invalid saved values are ignored with a warning so one hand-edited field
    cannot prevent the UI from starting.  Callers saving user input can use
    ``strict=True`` to surface a validation error immediately.
    """
    normalized: dict[str, Any] = {}
    for key in CONFIG_KEYS:
        if key not in values:
            continue
        try:
            normalized[key] = coerce_setting(key, values[key])
        except (KeyError, TypeError, ValueError) as exc:
            if strict:
                raise ValueError(f"invalid setting {key}: {exc}") from exc
            LOGGER.warning("Ignoring invalid setting %s", key)
    return normalized


def _migrate_v0_to_v1(data: Mapping[str, Any]) -> dict[str, Any]:
    """Convert the unversioned settings format to schema version 1."""
    return {key: value for key, value in data.items() if key != "version"}


SETTINGS_MIGRATIONS = {0: _migrate_v0_to_v1}


def migrate_settings(data: Mapping[str, Any]) -> dict[str, Any]:
    """Validate the persisted schema version before normalizing its values.

    Files without a version are the original settings format and remain
    supported.  A newer file is ignored rather than silently being rewritten
    with fields that an older application does not understand.
    """
    raw_version = data.get("version", 0)
    try:
        version = int(raw_version)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"invalid settings version: {raw_version!r}") from exc
    if version < 0:
        raise ValueError(f"settings version cannot be negative: {version}")
    if version > SETTINGS_VERSION:
        raise ValueError(f"settings version {version} is newer than {SETTINGS_VERSION}")
    migrated: Mapping[str, Any] = data
    while version < SETTINGS_VERSION:
        migration = SETTINGS_MIGRATIONS.get(version)
        if migration is None:
            raise ValueError(f"no migration exists from settings version {version}")
        migrated = migration(migrated)
        version += 1
    return {key: value for key, value in migrated.items() if key != "version"}


def _keyring_module() -> Any | None:
    """Load optional Secret Service integration without making it mandatory."""
    try:
        import keyring  # type: ignore
    except ImportError:
        return None
    return keyring


def _load_cloud_token() -> str | None:
    keyring = _keyring_module()
    if keyring is None:
        return None
    try:
        return keyring.get_password(SECRET_SERVICE, getpass.getuser()) or None
    except Exception as exc:  # backend availability varies between desktop sessions
        LOGGER.debug("Secret Service unavailable (%s)", type(exc).__name__)
        return None


def _save_cloud_token(token: str | None) -> bool:
    keyring = _keyring_module()
    if keyring is None:
        return False
    try:
        username = getpass.getuser()
        if token:
            keyring.set_password(SECRET_SERVICE, username, token)
        else:
            try:
                keyring.delete_password(SECRET_SERVICE, username)
            except Exception:
                pass
        return True
    except Exception as exc:  # fallback to the protected settings file
        LOGGER.debug("Secret Service unavailable (%s)", type(exc).__name__)
        return False


def load_settings() -> dict[str, Any]:
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.warning("Cannot read settings file %s: %s", path, exc)
        return {}
    if not isinstance(data, dict):
        LOGGER.warning("Ignoring non-object settings file %s", path)
        return {}
    try:
        migrated = migrate_settings(data)
    except ValueError as exc:
        LOGGER.warning("Ignoring unsupported settings file %s: %s", path, exc)
        return {}
    normalized = normalize_settings(migrated)
    if not normalized.get("cloud_token"):
        token = _load_cloud_token()
        if token:
            normalized["cloud_token"] = token
    return normalized


def save_settings(values: Mapping[str, Any]) -> None:
    path = config_path()
    normalized = normalize_settings(values, strict=True)
    if "cloud_token" in normalized and _save_cloud_token(normalized["cloud_token"]):
        normalized.pop("cloud_token", None)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        path.parent.chmod(0o700)
    except OSError:
        pass
    data = {"version": SETTINGS_VERSION, **normalized}
    temporary = path.with_suffix(".tmp")
    encoded = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    with temporary.open("wb") as stream:
        stream.write(encoded)
        stream.flush()
        os.fsync(stream.fileno())
    try:
        temporary.chmod(0o600)
    except OSError:
        pass
    temporary.replace(path)
    try:
        directory_fd = os.open(path.parent, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        directory_fd = None
    if directory_fd is not None:
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def environment_value(key: str) -> Any:
    variable = ENVIRONMENT_KEYS.get(key)
    return os.getenv(variable) if variable else None


def setting_default(key: str, stored: Mapping[str, Any]) -> Any:
    """Resolve environment > saved settings > application default."""
    raw_environment = environment_value(key)
    if raw_environment is not None:
        try:
            return coerce_setting(key, raw_environment)
        except (TypeError, ValueError):
            LOGGER.warning("Ignoring invalid %s value", ENVIRONMENT_KEYS[key])
    if key in stored:
        return stored[key]
    return getattr(CONFIG_DEFAULTS, key)


def config_from_mapping(values: Mapping[str, Any]) -> AppConfig:
    normalized = normalize_settings(values, strict=True)
    merged = {key: getattr(CONFIG_DEFAULTS, key) for key in CONFIG_KEYS}
    merged.update(normalized)
    return AppConfig(**merged)
