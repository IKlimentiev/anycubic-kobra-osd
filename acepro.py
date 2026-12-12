"""Read-only ACEPRO filament path telemetry over Moonraker HTTP."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FilamentPath:
    position: str = "unknown"
    rdm: bool | None = None
    nozzle: bool | None = None
    available: bool = False


_POSITIONS = {
    "bowden": "hub",
    "splitter": "hub",
    "toolhead": "toolhead",
    "nozzle": "extruder",
}


def _bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        value = value.strip().lower()
        if value in {"true", "on", "triggered", "1"}:
            return True
        if value in {"false", "off", "open", "0"}:
            return False
    return None


def parse_acepro_status(payload: Any) -> FilamentPath:
    """Normalize common ACEPRO and Moonraker object-query response shapes."""
    if not isinstance(payload, dict):
        return FilamentPath()
    root = payload.get("result", payload)
    if not isinstance(root, dict):
        return FilamentPath()

    def find(key: str) -> Any:
        pending = [root]
        while pending:
            current = pending.pop()
            if not isinstance(current, dict):
                continue
            if key in current:
                return current[key]
            for value in current.values():
                if isinstance(value, dict):
                    pending.append(value)
                elif isinstance(value, list):
                    pending.extend(item for item in value if isinstance(item, dict))
        return None

    raw_position = find("ace_filament_pos")
    position = _POSITIONS.get(str(raw_position).strip().lower(), "unknown")
    rdm_sensor = find("filament_runout_rdm")
    nozzle_sensor = find("filament_runout_nozzle")
    rdm = _bool(rdm_sensor.get("filament_detected")) if isinstance(rdm_sensor, dict) else None
    nozzle = _bool(nozzle_sensor.get("filament_detected")) if isinstance(nozzle_sensor, dict) else None
    # A sensor pair is more direct evidence than a cached position variable.
    if nozzle is True:
        position = "extruder"
    elif rdm is True:
        position = "hub"
    elif nozzle is False and rdm is False:
        position = "ace"
    available = position != "unknown" or rdm is not None or nozzle is not None
    return FilamentPath(position=position, rdm=rdm, nozzle=nozzle, available=available)
