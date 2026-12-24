"""Persistent and environment-backed configuration for Anycubic OSD."""

from __future__ import annotations

import json
import getpass
import ipaddress
import logging
import os
import re
import sys
from dataclasses import dataclass, field, fields
from decimal import Decimal, InvalidOperation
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
    cloud_camera: bool = False
    notifications: bool = True
    ntfy_enabled: bool = False
    ntfy_server_url: str = "https://ntfy.sh"
    ntfy_topic: str = ""
    ntfy_token: str = field(default="", repr=False)
    ntfy_include_job_name: bool = False
    ha_mqtt_enabled: bool = False
    ha_mqtt_host: str = ""
    ha_mqtt_port: int = 1883
    ha_mqtt_username: str = ""
    ha_mqtt_password: str = field(default="", repr=False)
    ha_mqtt_tls: bool = False
    ha_energy_enabled: bool = False
    ha_energy_url: str = ""
    ha_energy_entity_id: str = ""
    ha_energy_token: str = field(default="", repr=False)
    ha_energy_rate: str = ""
    ha_energy_currency: str = ""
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
NTFY_SECRET_SERVICE = "kobra-osd-ntfy"
HA_MQTT_SECRET_SERVICE = "kobra-osd-home-assistant-mqtt"
HA_ENERGY_SECRET_SERVICE = "kobra-osd-home-assistant-energy"
NTFY_TOPIC_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,64}\Z")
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
    "cloud_camera": "KOBRA_CLOUD_CAMERA",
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
    if key in {
        "ip",
        "cloud_token",
        "ntfy_token",
        "ha_mqtt_host",
        "ha_mqtt_username",
        "ha_mqtt_password",
        "ha_energy_entity_id",
        "ha_energy_token",
        "camera_url",
        "geometry",
        "cloud_printer_name",
    }:
        raw_text = "" if value is None else str(value)
        result = raw_text if key == "ha_mqtt_password" else raw_text.strip()
        if key == "ntfy_token" and (len(result) > 512 or any(ord(char) < 32 or ord(char) == 127 for char in result)):
            raise ValueError("invalid ntfy access token")
        if key == "geometry" and not GEOMETRY_PATTERN.fullmatch(result):
            raise ValueError(f"invalid geometry: {result!r}")
        if key == "ha_mqtt_host" and result:
            if len(result) > 253 or any(char.isspace() or ord(char) < 32 for char in result):
                raise ValueError("invalid MQTT broker host")
            host = result[1:-1] if result.startswith("[") and result.endswith("]") else result
            if ":" in host:
                try:
                    result = ipaddress.IPv6Address(host).compressed
                except ipaddress.AddressValueError as exc:
                    raise ValueError("MQTT broker host must be a hostname or IP address") from exc
            else:
                if any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-." for char in host):
                    raise ValueError("MQTT broker host must be a hostname or IP address")
                labels = host.rstrip(".").split(".")
                if not host or any(
                    not label or len(label) > 63 or label.startswith("-") or label.endswith("-") for label in labels
                ):
                    raise ValueError("MQTT broker host must be a hostname or IP address")
                result = host.rstrip(".")
        if key == "ha_mqtt_username" and (
            len(result) > 128 or any(ord(char) < 32 or ord(char) == 127 for char in result)
        ):
            raise ValueError("invalid MQTT username")
        if key == "ha_mqtt_password" and (len(result) > 1024 or "\x00" in result):
            raise ValueError("invalid MQTT password")
        if key == "ha_energy_entity_id" and result and not re.fullmatch(r"sensor\.[a-z0-9_]+", result, re.ASCII):
            raise ValueError("energy entity must be a Home Assistant sensor ID")
        if key == "ha_energy_token" and (
            len(result) > 8192 or any(ord(char) < 32 or ord(char) == 127 for char in result)
        ):
            raise ValueError("invalid Home Assistant access token")
        if key == "camera_url" and result:
            parsed = urlparse(result)
            if parsed.scheme not in CAMERA_SCHEMES or not parsed.netloc:
                raise ValueError("invalid camera URL")
        return result or (None if key == "cloud_printer_name" else "")
    if key == "ha_energy_url":
        result = "" if value is None else str(value).strip().rstrip("/")
        parsed = urlparse(result)
        if result and (
            len(result) > 256
            or parsed.scheme not in {"http", "https"}
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or any(char.isspace() or ord(char) < 32 for char in result)
        ):
            raise ValueError("Home Assistant URL must be HTTP(S), without credentials or query values")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("invalid Home Assistant URL port") from exc
        return result
    if key == "ha_energy_rate":
        result = "" if value is None else str(value).strip().replace(",", ".")
        if not result:
            return ""
        try:
            amount = Decimal(result)
        except InvalidOperation as exc:
            raise ValueError("energy rate must be a non-negative decimal amount") from exc
        if (
            not amount.is_finite()
            or amount < 0
            or amount > Decimal("1000000")
            or amount != amount.quantize(Decimal("0.000001"))
        ):
            raise ValueError("energy rate must be between 0 and 1000000 with up to 6 decimals")
        return format(amount.normalize(), "f")
    if key == "ha_energy_currency":
        result = "" if value is None else str(value).strip().upper()
        if result and not re.fullmatch(r"[A-Z]{3}", result, re.ASCII):
            raise ValueError("currency must be a three-letter code such as RUB or EUR")
        return result
    if key == "ntfy_server_url":
        result = "" if value is None else str(value).strip().rstrip("/")
        parsed = urlparse(result)
        if (
            len(result) > 256
            or parsed.scheme != "https"
            or not parsed.hostname
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
            or any(ord(char) < 32 for char in result)
        ):
            raise ValueError("ntfy server must be an HTTPS URL without embedded credentials or query values")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("invalid ntfy server port") from exc
        return result
    if key == "ntfy_topic":
        result = "" if value is None else str(value).strip()
        if result and not NTFY_TOPIC_PATTERN.fullmatch(result):
            raise ValueError("ntfy topic must use 1–64 letters, digits, underscores, or hyphens")
        return result
    if key == "cloud_printer_id":
        if value is None or str(value).strip() == "":
            return None
        return _int_value(value, minimum=1)
    if key == "opacity":
        return _float_value(value, minimum=0.25, maximum=1.0)
    if key == "poll":
        return _int_value(value, minimum=1, maximum=3600)
    if key == "ha_mqtt_port":
        return _int_value(value, minimum=1, maximum=65535)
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
        "cloud_camera",
        "notifications",
        "ntfy_enabled",
        "ntfy_include_job_name",
        "ha_mqtt_enabled",
        "ha_mqtt_tls",
        "ha_energy_enabled",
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
    invalid_ntfy_settings = False
    invalid_ha_mqtt_settings = False
    invalid_ha_energy_settings = False
    for key in CONFIG_KEYS:
        if key not in values:
            continue
        try:
            normalized[key] = coerce_setting(key, values[key])
        except (KeyError, TypeError, ValueError) as exc:
            if strict:
                raise ValueError(f"invalid setting {key}: {exc}") from exc
            LOGGER.warning("Ignoring invalid setting %s", key)
            invalid_ntfy_settings |= key in {"ntfy_server_url", "ntfy_topic", "ntfy_token"}
            invalid_ha_mqtt_settings |= key in {
                "ha_mqtt_host",
                "ha_mqtt_port",
                "ha_mqtt_username",
                "ha_mqtt_password",
            }
            invalid_ha_energy_settings |= key in {
                "ha_energy_url",
                "ha_energy_entity_id",
                "ha_energy_token",
                "ha_energy_rate",
                "ha_energy_currency",
            }
    if normalized.get("ntfy_enabled") and invalid_ntfy_settings:
        if strict:
            raise ValueError("invalid ntfy configuration")
        LOGGER.warning("Disabling ntfy because its configuration is invalid")
        normalized["ntfy_enabled"] = False
    if normalized.get("ntfy_enabled") and not normalized.get("ntfy_topic"):
        if strict:
            raise ValueError("ntfy topic is required when phone notifications are enabled")
        LOGGER.warning("Disabling ntfy because its topic is not configured")
        normalized["ntfy_enabled"] = False
    if normalized.get("ha_mqtt_enabled") and invalid_ha_mqtt_settings:
        if strict:
            raise ValueError("invalid Home Assistant MQTT configuration")
        LOGGER.warning("Disabling Home Assistant MQTT because its configuration is invalid")
        normalized["ha_mqtt_enabled"] = False
    if normalized.get("ha_energy_enabled") and invalid_ha_energy_settings:
        if strict:
            raise ValueError("invalid Home Assistant energy configuration")
        LOGGER.warning("Disabling Home Assistant energy because its configuration is invalid")
        normalized["ha_energy_enabled"] = False
    if normalized.get("ha_energy_enabled") and not all(
        normalized.get(key) for key in ("ha_energy_url", "ha_energy_entity_id", "ha_energy_token")
    ):
        if strict:
            raise ValueError("Home Assistant URL, sensor ID, and access token are required for energy tracking")
        LOGGER.warning("Disabling Home Assistant energy because its endpoint is incomplete")
        normalized["ha_energy_enabled"] = False
    if normalized.get("ha_energy_rate") and not normalized.get("ha_energy_currency"):
        if strict:
            raise ValueError("a currency code is required when an energy rate is set")
        normalized["ha_energy_rate"] = ""
    if normalized.get("ha_energy_currency") and not normalized.get("ha_energy_rate"):
        if strict:
            raise ValueError("an energy rate is required when a currency code is set")
        normalized["ha_energy_currency"] = ""
    if normalized.get("ha_mqtt_enabled") and not normalized.get("ha_mqtt_host"):
        if strict:
            raise ValueError("MQTT broker host is required when Home Assistant MQTT is enabled")
        LOGGER.warning("Disabling Home Assistant MQTT because its broker host is not configured")
        normalized["ha_mqtt_enabled"] = False
    if (
        normalized.get("ha_mqtt_enabled")
        and normalized.get("ha_mqtt_password")
        and not normalized.get("ha_mqtt_username")
    ):
        if strict:
            raise ValueError("MQTT username is required when a password is configured")
        LOGGER.warning("Disabling Home Assistant MQTT because its credentials are incomplete")
        normalized["ha_mqtt_enabled"] = False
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


def _load_secret(service: str) -> str | None:
    keyring = _keyring_module()
    if keyring is None:
        return None
    try:
        return keyring.get_password(service, getpass.getuser()) or None
    except Exception as exc:  # backend availability varies between desktop sessions
        LOGGER.debug("Secret Service unavailable (%s)", type(exc).__name__)
        return None


def _save_secret(service: str, token: str | None) -> bool:
    keyring = _keyring_module()
    if keyring is None:
        return not token
    try:
        username = getpass.getuser()
        if token:
            keyring.set_password(service, username, token)
        else:
            try:
                keyring.delete_password(service, username)
            except Exception:
                pass
        return True
    except Exception as exc:  # Secret Service availability varies between desktop sessions
        LOGGER.debug("Secret Service unavailable (%s)", type(exc).__name__)
        return False


def _load_secret_settings(settings: dict[str, Any]) -> dict[str, Any]:
    # Never accept an ntfy token from settings.json, including manually edited files.
    settings.pop("ntfy_token", None)
    # Broker passwords are never accepted from settings.json, even if hand edited.
    settings.pop("ha_mqtt_password", None)
    # A Home Assistant REST access token is never read from settings.json.
    settings.pop("ha_energy_token", None)
    if not settings.get("cloud_token"):
        token = _load_secret(SECRET_SERVICE)
        if token:
            settings["cloud_token"] = token
    token = _load_secret(NTFY_SECRET_SERVICE)
    if token:
        settings["ntfy_token"] = token
    password = _load_secret(HA_MQTT_SECRET_SERVICE)
    if password:
        settings["ha_mqtt_password"] = password
    token = _load_secret(HA_ENERGY_SECRET_SERVICE)
    if token:
        settings["ha_energy_token"] = token
    return settings


def load_settings() -> dict[str, Any]:
    path = config_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _load_secret_settings({})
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
    # Load Secret Service values before cross-field validation. Some opt-in
    # integrations require their token to be present in the in-memory config.
    return normalize_settings(_load_secret_settings(dict(migrated)))


def save_settings(values: Mapping[str, Any]) -> None:
    path = config_path()
    normalized = normalize_settings(values, strict=True)
    if "cloud_token" in normalized:
        if _save_secret(SECRET_SERVICE, normalized["cloud_token"]):
            normalized.pop("cloud_token", None)
    if "ntfy_token" in normalized:
        token = normalized.pop("ntfy_token")
        if token and not _save_secret(NTFY_SECRET_SERVICE, token):
            raise ValueError("ntfy token could not be stored in Secret Service")
        if not token:
            _save_secret(NTFY_SECRET_SERVICE, None)
    if "ha_mqtt_password" in normalized:
        password = normalized.pop("ha_mqtt_password")
        if password and not _save_secret(HA_MQTT_SECRET_SERVICE, password):
            raise ValueError("Home Assistant MQTT password could not be stored in Secret Service")
        if not password:
            _save_secret(HA_MQTT_SECRET_SERVICE, None)
    if "ha_energy_token" in normalized:
        token = normalized.pop("ha_energy_token")
        if token and not _save_secret(HA_ENERGY_SECRET_SERVICE, token):
            raise ValueError("Home Assistant energy token could not be stored in Secret Service")
        if not token:
            _save_secret(HA_ENERGY_SECRET_SERVICE, None)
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
