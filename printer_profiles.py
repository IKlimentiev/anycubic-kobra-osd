"""Saved printer profiles and isolated runtime profile construction."""

from __future__ import annotations

import copy
from dataclasses import asdict, dataclass
import json
import logging
import os
from argparse import Namespace
from pathlib import Path
import re
from typing import Any, Mapping
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID, uuid4

from config import CONFIG_KEYS, config_from_mapping, config_path
from print_history import printer_history_path

LOGGER = logging.getLogger(__name__)
PROFILE_LIMIT = 16
PROFILE_VERSION = 1
PROFILE_NAME_LIMIT = 48
PROFILE_GLOBAL_SETTINGS = {
    "ha_mqtt_enabled",
    "ha_mqtt_host",
    "ha_mqtt_port",
    "ha_mqtt_username",
    "ha_mqtt_password",
    "ha_mqtt_tls",
    "ha_energy_enabled",
    "ha_energy_url",
    "ha_energy_entity_id",
    "ha_energy_token",
    "ha_energy_rate",
    "ha_energy_currency",
}
PROFILE_SETTINGS_KEYS = frozenset(CONFIG_KEYS) - {"cloud_token", *PROFILE_GLOBAL_SETTINGS}


@dataclass(frozen=True)
class SavedPrinterProfile:
    """A named connection profile. Credentials are deliberately stored elsewhere."""

    profile_id: str
    name: str
    settings: dict[str, Any]

    def as_dict(self) -> dict[str, Any]:
        return {"profile_id": self.profile_id, "name": self.name, "settings": copy.deepcopy(self.settings)}


@dataclass(frozen=True)
class RuntimePrinterProfile:
    """One independent GTK/session configuration for a selected printer."""

    profile_id: str
    name: str
    args: Namespace
    history_path: Path | None = None
    is_saved: bool = False


def printer_profiles_path() -> Path:
    """Return the owner-private settings path for named printer profiles."""
    return config_path().with_name("printer-profiles.json")


def load_saved_printer_profiles(path: Path | None = None) -> tuple[SavedPrinterProfile, ...]:
    """Load named profiles, ignoring an invalid sidecar without blocking OSD startup."""
    source = path or printer_profiles_path()
    try:
        payload = json.loads(source.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or int(payload.get("version", -1)) != PROFILE_VERSION:
            raise ValueError("unsupported profile file version")
        profiles = normalize_saved_profiles(payload.get("profiles"))
    except FileNotFoundError:
        return ()
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        LOGGER.warning("Ignoring invalid printer profile file %s: %s", source, exc)
        return ()
    return profiles


def save_saved_printer_profiles(
    profiles: tuple[SavedPrinterProfile, ...] | list[SavedPrinterProfile], path: Path | None = None
) -> None:
    """Atomically persist profile metadata without any credential fields."""
    normalized = normalize_saved_profiles([profile.as_dict() for profile in profiles])
    destination = path or printer_profiles_path()
    destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        destination.parent.chmod(0o700)
    except OSError:
        pass
    temporary = destination.with_name(destination.name + ".tmp")
    encoded = json.dumps(
        {"version": PROFILE_VERSION, "profiles": [profile.as_dict() for profile in normalized]},
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )
    try:
        with temporary.open("w", encoding="utf-8") as stream:
            stream.write(encoded + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        try:
            temporary.chmod(0o600)
        except OSError:
            pass
        temporary.replace(destination)
        try:
            destination.chmod(0o600)
        except OSError:
            pass
    finally:
        temporary.unlink(missing_ok=True)


def normalize_saved_profiles(values: Any) -> tuple[SavedPrinterProfile, ...]:
    """Validate a profile collection and canonicalize its settings and identities."""
    if not isinstance(values, list):
        raise ValueError("profiles must be a list")
    if len(values) > PROFILE_LIMIT:
        raise ValueError(f"at most {PROFILE_LIMIT} printer profiles can be saved")
    result: list[SavedPrinterProfile] = []
    names: set[str] = set()
    ids: set[str] = set()
    identities: set[tuple[str, str]] = set()
    for raw in values:
        if not isinstance(raw, Mapping):
            raise ValueError("each printer profile must be an object")
        profile_id = str(raw.get("profile_id") or "").strip()
        try:
            profile_id = str(UUID(profile_id))
        except (ValueError, AttributeError) as exc:
            raise ValueError("profile_id must be a UUID") from exc
        name = _profile_name(raw.get("name"))
        settings_value = raw.get("settings")
        if not isinstance(settings_value, Mapping):
            raise ValueError(f"profile {name!r} must contain settings")
        unknown = set(settings_value) - PROFILE_SETTINGS_KEYS
        if unknown:
            raise ValueError(f"unsupported or private profile settings: {', '.join(sorted(unknown))}")
        settings = asdict(config_from_mapping(settings_value))
        settings.pop("cloud_token", None)
        for key in PROFILE_GLOBAL_SETTINGS:
            settings.pop(key, None)
        settings["camera_url"] = _safe_camera_url(settings.get("camera_url", ""))
        identity = _profile_identity(settings)
        folded_name = name.casefold()
        if profile_id in ids:
            raise ValueError("profile IDs must be unique")
        if folded_name in names:
            raise ValueError("profile names must be unique")
        if identity in identities:
            raise ValueError("a printer connection can only have one saved profile")
        ids.add(profile_id)
        names.add(folded_name)
        identities.add(identity)
        result.append(SavedPrinterProfile(profile_id, name, settings))
    return tuple(result)


def save_named_printer_profile(
    profiles: tuple[SavedPrinterProfile, ...] | list[SavedPrinterProfile], name: str, settings: Mapping[str, Any]
) -> tuple[SavedPrinterProfile, ...]:
    """Add or update one connection while retaining its stable profile ID."""
    current = list(normalize_saved_profiles([profile.as_dict() for profile in profiles]))
    unknown = set(settings) - PROFILE_SETTINGS_KEYS
    if unknown:
        raise ValueError(f"unsupported or private profile settings: {', '.join(sorted(unknown))}")
    normalized_settings = asdict(config_from_mapping(settings))
    normalized_settings.pop("cloud_token", None)
    for key in PROFILE_GLOBAL_SETTINGS:
        normalized_settings.pop(key, None)
    normalized_settings["camera_url"] = _safe_camera_url(normalized_settings.get("camera_url", ""))
    identity = _profile_identity(normalized_settings)
    profile_name = _profile_name(name)
    for index, profile in enumerate(current):
        if _profile_identity(profile.settings) == identity:
            current[index] = SavedPrinterProfile(profile.profile_id, profile_name, normalized_settings)
            return normalize_saved_profiles([item.as_dict() for item in current])
    if len(current) >= PROFILE_LIMIT:
        raise ValueError(f"at most {PROFILE_LIMIT} printer profiles can be saved")
    profile_id = str(uuid4())
    current.append(SavedPrinterProfile(profile_id, profile_name, normalized_settings))
    return normalize_saved_profiles([item.as_dict() for item in current])


def remove_saved_printer_profile(
    profiles: tuple[SavedPrinterProfile, ...] | list[SavedPrinterProfile], profile_id: str
) -> tuple[SavedPrinterProfile, ...]:
    """Return profiles without one stable local profile ID."""
    current = normalize_saved_profiles([profile.as_dict() for profile in profiles])
    return tuple(profile for profile in current if profile.profile_id != profile_id)


def build_runtime_profiles(
    args: Namespace,
    additional_ips: tuple[str, ...] = (),
    saved_profiles: tuple[SavedPrinterProfile, ...] = (),
) -> tuple[RuntimePrinterProfile, ...]:
    """Create fresh per-window argument objects without shared mutable config."""
    unique_ips = tuple(dict.fromkeys(ip.strip() for ip in additional_ips if ip and ip.strip()))
    saved = normalize_saved_profiles([profile.as_dict() for profile in saved_profiles]) if saved_profiles else ()
    base = copy.deepcopy(args)
    profiles: list[RuntimePrinterProfile] = []
    if saved:
        for index, profile in enumerate(saved):
            device_args = copy.deepcopy(args)
            for key, value in profile.settings.items():
                setattr(device_args, key, copy.deepcopy(value))
            device_args.multi_printer = len(saved) + len(unique_ips) > 1
            device_args.profile_id = profile.profile_id
            device_args.profile_name = profile.name
            device_args.profile_saved = True
            device_args.fleet_primary = index == 0
            identity = _profile_identity(profile.settings)
            preserve_default_history = identity == _args_identity(args)
            profiles.append(
                RuntimePrinterProfile(
                    profile_id=profile.profile_id,
                    name=profile.name,
                    args=device_args,
                    history_path=None if preserve_default_history else printer_history_path(_history_scope(identity)),
                    is_saved=True,
                )
            )
    else:
        base.multi_printer = bool(unique_ips)
        base.profile_id = _runtime_profile_id(base)
        base.profile_name = _runtime_profile_name(base)
        base.fleet_primary = True
        profiles.append(_profile(base, history_path=None))

    geometry = _geometry_parts(getattr(args, "geometry", ""))
    for index, ip in enumerate(unique_ips, start=1):
        if any(profile.args.mode == "lan" and profile.args.ip == ip for profile in profiles):
            continue
        device_args = copy.deepcopy(args)
        device_args.ip = ip
        device_args.multi_printer = len(saved) + len(unique_ips) > 1
        device_args.profile_id = f"lan:{ip}"
        device_args.profile_name = ip
        device_args.profile_saved = False
        device_args.fleet_primary = False
        device_args.geometry = f"{geometry[0]}+{geometry[1] + 540 * index}+{geometry[2] + 24 * index}"
        profiles.append(
            RuntimePrinterProfile(
                profile_id=device_args.profile_id,
                name=device_args.profile_name,
                args=device_args,
                history_path=printer_history_path(ip),
            )
        )
    if saved and unique_ips:
        for profile in profiles:
            profile.args.multi_printer = len(profiles) > 1
    return tuple(profiles)


def _profile(args: Namespace, *, history_path: Path | None, is_saved: bool = False) -> RuntimePrinterProfile:
    profile_id = str(getattr(args, "profile_id", _runtime_profile_id(args)))
    name = str(getattr(args, "profile_name", _runtime_profile_name(args)))
    args.profile_id = profile_id
    args.profile_name = name
    args.profile_saved = is_saved
    return RuntimePrinterProfile(profile_id, name, args, history_path, is_saved)


def _profile_name(value: Any) -> str:
    name = " ".join(str(value or "").split())
    if not name or len(name) > PROFILE_NAME_LIMIT or any(ord(char) < 32 for char in name):
        raise ValueError(f"profile name must contain 1 to {PROFILE_NAME_LIMIT} visible characters")
    return name


def _safe_camera_url(value: Any) -> str:
    url = str(value or "").strip()
    if not url:
        return ""
    try:
        parts = urlsplit(url)
        query_keys = {key.casefold() for key, _value in parse_qsl(parts.query, keep_blank_values=True)}
    except ValueError:
        return ""
    secret_markers = ("auth", "credential", "key", "pass", "secret", "sig", "token")
    if (
        parts.username
        or parts.password
        or parts.fragment
        or any(marker in key for key in query_keys for marker in secret_markers)
    ):
        return ""
    return url


def _profile_identity(settings: Mapping[str, Any]) -> tuple[str, str]:
    mode = str(settings.get("mode", "lan"))
    if mode == "cloud":
        identity = settings.get("cloud_printer_id")
        if identity is None:
            raise ValueError("Cloud profiles require an explicit printer ID")
        return mode, str(identity)
    identity = str(settings.get("ip", "")).strip()
    if not identity:
        raise ValueError("LAN profiles require a printer address")
    return mode, identity.casefold()


def _args_identity(args: Namespace) -> tuple[str, str]:
    mode = str(getattr(args, "mode", "lan"))
    if mode == "cloud":
        identity = getattr(args, "cloud_printer_id", None)
        return mode, str(identity if identity is not None else getattr(args, "cloud_printer_name", "")).casefold()
    return mode, str(getattr(args, "ip", "")).strip().casefold()


def _history_scope(identity: tuple[str, str]) -> str:
    return f"{identity[0]}:{identity[1]}"


def _runtime_profile_id(args: Namespace) -> str:
    mode = str(getattr(args, "mode", "lan"))
    identity = getattr(args, "cloud_printer_id", None) if mode == "cloud" else getattr(args, "ip", "")
    identity = identity or getattr(args, "cloud_printer_name", None) or "unselected"
    return f"{mode}:{identity}"


def _runtime_profile_name(args: Namespace) -> str:
    mode = str(getattr(args, "mode", "lan"))
    if mode == "cloud":
        return str(
            getattr(args, "cloud_printer_name", None)
            or getattr(args, "cloud_printer_id", None)
            or "Anycubic Cloud printer"
        )
    return str(getattr(args, "ip", "") or "Anycubic printer")


def _geometry_parts(value: Any) -> tuple[str, int, int]:
    match = re.fullmatch(r"(\d+x\d+)([+-]\d+)?([+-]\d+)?", str(value or ""))
    if not match:
        return "520x470", 20, 20
    dimensions, raw_x, raw_y = match.groups()
    return dimensions, int(raw_x or "+20"), int(raw_y or "+20")
