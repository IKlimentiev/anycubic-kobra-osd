"""Pure domain model and telemetry payload normalizers."""

from __future__ import annotations

import queue
import re
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from itertools import islice
from typing import Any


__all__ = [
    "AceStatus",
    "AceBoxDetail",
    "AceSlotDetail",
    "DeviceError",
    "ReportFieldObservation",
    "Snapshot",
    "TelemetryEvent",
    "ace_data",
    "ace_details",
    "ace_statuses",
    "ace_temperatures",
    "cloud_ace_boxes",
    "cloud_snapshot",
    "duration",
    "fan_text",
    "filament_color",
    "filament_color_group",
    "filament_material",
    "format_telemetry_details",
    "report_event",
    "lan_snapshot",
    "lan_status",
    "number",
    "pick",
    "progress_value",
    "printer_reason",
    "put_latest",
    "temp",
    "temp_pair",
]


@dataclass(frozen=True)
class AceStatus:
    """Displayable state for one ACE box.

    ``anycubic-lan`` exposes drying as a small nested report rather than a
    single status string. Keeping the normalized values together lets both
    frontends render the same compact state without knowing protocol fields.
    """

    state: str = "ready"
    remaining: str = "—"
    target: str = "—"
    duration: str = "—"
    humidity: str = "—"
    raw_status: str = ""


@dataclass(frozen=True)
class AceSlotDetail:
    """Complete normalized information for one ACE slot."""

    index: int | None = None
    material: str = "—"
    color: tuple[int, int, int] | None = None
    color_group: tuple[tuple[int, int, int], ...] = ()
    sku: str = "—"
    status: int | None = None
    edit_status: int | None = None
    present: bool | None = None
    loaded: bool | None = None
    remaining: str = "—"


@dataclass(frozen=True)
class AceBoxDetail:
    """Complete normalized information for one ACE unit."""

    index: int = 1
    box_id: int | None = None
    model_id: int | None = None
    status: int | None = None
    auto_feed: bool | None = None
    loaded_slot: int | None = None
    temperature: str = "—"
    humidity: str = "—"
    drying: AceStatus = AceStatus()
    feed_status: str = ""
    slots: tuple[AceSlotDetail, ...] = ()


@dataclass(frozen=True)
class DeviceError:
    """An error reported by the printer or the cloud model."""

    kind: str = ""
    code: int | None = None
    message: str = ""


@dataclass(frozen=True)
class TelemetryEvent:
    """One meaningful raw protocol event retained for diagnostics/UI details."""

    source: str = "lan"
    kind: str = ""
    action: str = ""
    state: str = ""
    code: int | None = None
    message: str = ""
    timestamp: int | None = None
    phase: str = ""
    job_state: str = ""
    filament_step: bool = False
    feed_source: str = ""
    feed_slot: int | None = None
    feed_box: int | None = None
    feed_unit: int | None = None
    message_id: str = ""
    topic: str = ""
    payload_keys: tuple[str, ...] = ()
    payload_schema: tuple[tuple[str, str], ...] = ()
    received_at: float = 0.0

    @property
    def is_error(self) -> bool:
        return self.code is not None and self.code not in (0, 200)

    @property
    def meaningful(self) -> bool:
        return _event_is_meaningful(self)


@dataclass(frozen=True)
class ReportFieldObservation:
    """Bounded, value-free observation of a field in a printer report."""

    kind: str = ""
    action: str = ""
    field: str = ""
    value_type: str = ""
    count: int = 0
    last_seen_at: float = 0.0


@dataclass
class Snapshot:
    connected: bool = False
    status: str = "Подключение…"
    phase: str = ""
    raw_status: str = ""
    raw_phase: str = ""
    status_code: int | None = None
    terminal_reason: str = ""
    status_message: str = ""
    job: str = "—"
    progress: float | None = None
    remaining: str = "—"
    layers: str = "—"
    nozzle: str = "—"
    nozzle_target: str = "—"
    bed: str = "—"
    bed_target: str = "—"
    chamber: str = "—"
    chamber_target: str = "—"
    chamber_available: bool | None = None
    print_time: str = "—"
    supplies_usage: str = "—"
    supplies_usage_unit: str = ""
    fan: str = "—"
    aux_fan: str = "—"
    box_fan: str = "—"
    speed: str = "—"
    speed_mode_raw: int | None = None
    speed_percent: str = "—"
    download_progress: float | None = None
    completion: str = "—"
    task_id: str = "—"
    project_type: str = "—"
    local_task: str = "—"
    last_job: str = "—"
    camera_state: str = "—"
    camera_available: bool | None = None
    camera_url: str = "—"
    signal_strength: str = "—"
    printer_name: str = "—"
    model: str = "—"
    firmware: str = "—"
    ip: str = "—"
    position: str = "—"
    light: str = "—"
    lights: tuple[str, ...] = ()
    peripherals: tuple[str, ...] = ()
    capabilities: tuple[str, ...] = ()
    capability_flags: tuple[str, ...] = ()
    ai_status: str = "—"
    ai_type: str = "—"
    ai_count: str = "—"
    ai_notice_type: str = "—"
    ai_sensitivity_level: str = "—"
    channel_no: int | None = None
    channel_loaded_slots: tuple[int | None, ...] = ()
    filament_color: tuple[int, int, int] | None = None
    filament_material: str = "—"
    ace_temperatures: tuple[str, ...] = ()
    ace_boxes: tuple[tuple[str, str, tuple[tuple[int, int, int] | None, ...], int | None], ...] = ()
    ace_statuses: tuple[AceStatus, ...] = ()
    ace_details: tuple[AceBoxDetail, ...] = ()
    filament_path: Any = None
    device_errors: tuple[DeviceError, ...] = ()
    last_event: TelemetryEvent | None = None
    event_history: tuple[TelemetryEvent, ...] = ()
    report_received_at: tuple[tuple[str, float], ...] = ()
    report_fields: tuple[ReportFieldObservation, ...] = ()
    external_filament: str = "—"
    external_filament_details: tuple[str, ...] = ()
    error_code: int | None = None
    error_message: str = ""
    error: str = ""


def put_latest(target: queue.Queue[Any], value: Any) -> None:
    """Keep only the newest UI update so a slow redraw cannot build a backlog."""
    try:
        target.put_nowait(value)
        return
    except queue.Full:
        pass
    try:
        target.get_nowait()
    except queue.Empty:
        return
    try:
        target.put_nowait(value)
    except queue.Full:
        pass


def pick(obj: Any, *names: str, default: Any = None) -> Any:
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


def printer_display_name(snapshot: Any, fallback: str = "ANYCUBIC") -> str:
    """Return a safe model label for generic Anycubic printer UI surfaces."""
    for field in ("model", "printer_name"):
        value = _safe_string(pick(snapshot, field), "").strip()
        if value and value not in {"—", "-"}:
            return value
    return fallback


def temp(value: Any) -> str:
    result = number(value)
    return f"{result:.0f}°C" if result is not None else "—"


def temp_pair(current: Any, target: Any) -> str:
    current_text = current if isinstance(current, str) else temp(current)
    target_text = target if isinstance(target, str) else temp(target)
    if current_text == "—":
        return "—"
    target_is_off = target_text in ("0", "0°C") or (number(target) is not None and number(target) <= 0)
    if target_text == "—" or target_text == current_text or target_is_off:
        return current_text
    return f"{current_text}/{target_text}"


def duration(value: Any) -> str:
    if value is None:
        return "—"
    try:
        # anycubic-lan exposes remain_time in minutes (the printer protocol's unit).
        seconds = max(0, int(float(value) * 60))
    except (TypeError, ValueError):
        return str(value)
    return str(timedelta(seconds=seconds)).replace(" days, ", "д ")


def number(value: Any, default: float | None = None) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if result == result else default


def progress_value(value: Any) -> float | None:
    result = number(value)
    if result is None:
        return None
    # Sub-unit floats are normalized fractions. At exactly 1, keep integers as
    # one percent (the LAN printer reports this during early print setup) while
    # treating a float 1.0 as a full fraction from APIs that use 0..1 values.
    if 0 <= result < 1 or (result == 1 and isinstance(value, float)):
        result *= 100
    return max(0, min(100, result))


def fan_text(value: Any) -> str:
    result = number(value)
    if result is None:
        return "—"
    return f"{max(0, min(100, result)):.0f}%"


def level_text(value: Any) -> str:
    result = number(value)
    return f"{result:.0f}" if result is not None else "—"


def loaded_slot(box: Any) -> int | None:
    """Return the explicitly selected ACE slot without guessing from status."""
    raw_slot = pick(box, "loaded_slot_raw")
    if raw_slot is not None:
        try:
            slot = int(raw_slot)
        except (TypeError, ValueError):
            return None
        return slot if slot >= 0 else None
    slot = pick(box, "loaded_slot")
    try:
        slot = int(slot)
    except (TypeError, ValueError):
        return None
    return slot if slot >= 0 else None


def _active_filament_slot(
    boxes: Any, channel_no: Any = None, channel_loaded_slots: Any = None
) -> tuple[Any, Any] | None:
    """Return the active ACE box and slot using the same selection for all fields."""
    candidates = list(boxes or ())
    if channel_no is not None and channel_loaded_slots:
        try:
            channel_slot = int(channel_no) - 1
            candidates = [
                box for box, loaded_slot in zip(candidates, channel_loaded_slots) if loaded_slot == channel_slot
            ] or candidates
        except (TypeError, ValueError):
            pass
    for box in candidates:
        slot = loaded_slot(box)
        if slot is None:
            continue
        try:
            selected = list(pick(box, "slots", default=()) or ())[slot]
            return box, selected
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            continue
    return None


def filament_color(boxes: Any, channel_no: Any = None, channel_loaded_slots: Any = None) -> tuple[int, int, int] | None:
    """Return the RGB color of the filament currently feeding the printer."""
    active = _active_filament_slot(boxes, channel_no, channel_loaded_slots)
    if active is None:
        return None
    raw_color = pick(active[1], "color")
    if not isinstance(raw_color, (tuple, list)) or len(raw_color) != 3:
        return None
    try:
        values = tuple(int(channel) for channel in raw_color)
    except (TypeError, ValueError):
        return None
    return values if all(0 <= channel <= 255 for channel in values) else None


def filament_material(boxes: Any, channel_no: Any = None, channel_loaded_slots: Any = None) -> str:
    """Return the material name of the filament currently feeding the printer."""
    active = _active_filament_slot(boxes, channel_no, channel_loaded_slots)
    if active is None:
        return "—"
    return str(pick(active[1], "material", "type", default="—") or "—")


def ace_temperatures(boxes: Any) -> tuple[str, ...]:
    """Return displayed temperatures for the available ACE boxes."""
    return tuple(temp(pick(box, "temp")) for box in list(boxes or ())[:2])


def _percent(value: Any) -> str:
    result = number(value)
    return f"{result:.0f}%" if result is not None else "—"


def _int_value(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _bool_value(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    return None


def _color_value(value: Any) -> tuple[int, int, int] | None:
    if not isinstance(value, (tuple, list)) or len(value) != 3:
        return None
    try:
        channels = tuple(int(channel) for channel in value)
    except (TypeError, ValueError):
        return None
    return channels if all(0 <= channel <= 255 for channel in channels) else None


def filament_color_group(value: Any) -> tuple[tuple[int, int, int], ...]:
    """Normalize Anycubic's RGBA color list to displayable RGB swatches."""
    if not isinstance(value, (tuple, list)):
        return ()
    colors = []
    for raw_color in value:
        if not isinstance(raw_color, (tuple, list)) or len(raw_color) not in (3, 4):
            continue
        color = _color_value(raw_color[:3])
        if color is not None:
            colors.append(color)
    return tuple(colors)


def _feed_payload(box: Any) -> Any:
    return pick(box, "feed_status", "box_info_object.feed_status", default=None)


def _feed_text(value: Any) -> str:
    if isinstance(value, Mapping):
        parts = [str(value.get(key)) for key in ("type", "current_status", "status") if value.get(key) is not None]
        return "/".join(parts)
    return str(value or "")


def ace_statuses(boxes: Any) -> tuple[AceStatus, ...]:
    """Normalize ACE activity, drying progress and humidity for the HUD.

    ACE Pro reports ``drying_status.status`` as a boolean-like number. The
    protocol does not define a richer drying enum, so every non-zero value is
    intentionally represented as the localized ``drying`` state. Feeding
    reports are kept as a second known transient state when present.
    """
    result: list[AceStatus] = []
    for box in list(boxes or ())[:2]:
        drying = pick(box, "drying", "drying_status")
        drying_active = pick(drying, "is_drying", default=None)
        if drying_active is None:
            drying_active = number(pick(drying, "status"), default=0) not in (None, 0)

        feed_value = _feed_payload(box)
        feed_status = _feed_text(feed_value).lower()
        if drying_active:
            state = "drying"
        elif "unfeed" in feed_status:
            state = "unfeeding"
        elif "feed" in feed_status:
            state = "feeding"
        else:
            state = "ready"

        result.append(
            AceStatus(
                state=state,
                remaining=duration(pick(drying, "remain_time", "remaining_time")),
                target=temp(pick(drying, "target_temp", "target_temperature")),
                duration=duration(pick(drying, "duration", "total_duration")),
                humidity=_percent(pick(drying, "humidity", default=pick(box, "humidity", default=None))),
                raw_status=str(pick(drying, "status", "raw_status_code", default="") or ""),
            )
        )
    return tuple(result)


def ace_details(boxes: Any) -> tuple[AceBoxDetail, ...]:
    """Normalize all ACE units and all slots for the details view."""
    result: list[AceBoxDetail] = []
    for box_index, box in enumerate(list(boxes or ()), start=1):
        drying = pick(box, "drying", "drying_status")
        drying_status = AceStatus(
            state="drying"
            if pick(drying, "is_drying", default=False)
            or number(pick(drying, "status", "raw_status_code"), default=0) not in (None, 0)
            else "ready",
            remaining=duration(pick(drying, "remain_time", "remaining_time")),
            target=temp(pick(drying, "target_temp", "target_temperature")),
            duration=duration(pick(drying, "duration", "total_duration")),
            humidity=_percent(pick(drying, "humidity", default=pick(box, "humidity", default=None))),
            raw_status=str(pick(drying, "status", "raw_status_code", default="") or ""),
        )
        feed_value = _feed_payload(box)
        feed_text = _feed_text(feed_value)
        if feed_text:
            lower_feed = feed_text.lower()
            if "unfeed" in lower_feed or "retract" in lower_feed:
                feed_text = f"unfeeding ({feed_text})"
            elif "feed" in lower_feed or "loading" in lower_feed:
                feed_text = f"feeding ({feed_text})"
        slot_details: list[AceSlotDetail] = []
        for slot in list(pick(box, "slots", default=()) or ()):
            edit_status = _int_value(pick(slot, "edit_status"))
            present = _bool_value(pick(slot, "spool_present"))
            if present is None and edit_status is not None:
                present = edit_status != 2
            status = _int_value(pick(slot, "status"))
            loaded = _bool_value(pick(slot, "spool_loaded"))
            if loaded is None and status is not None:
                loaded = status == 5
            slot_details.append(
                AceSlotDetail(
                    index=_int_value(pick(slot, "index", "slot_index")),
                    material=str(pick(slot, "material", "material_type", "type", default="—") or "—"),
                    color=_color_value(pick(slot, "color", "color_data")),
                    color_group=filament_color_group(pick(slot, "color_group", default=())),
                    sku=str(pick(slot, "sku", default="—") or "—"),
                    status=status,
                    edit_status=edit_status,
                    present=present,
                    loaded=loaded,
                    remaining=_percent(pick(slot, "consumables_percent", "remaining_percent", default=None)),
                )
            )
        result.append(
            AceBoxDetail(
                index=box_index,
                box_id=_int_value(pick(box, "id", "box_id", "box_info_object.box_id")),
                model_id=_int_value(pick(box, "model_id", "box_info_object.model_id")),
                status=_int_value(pick(box, "status", "box_info_object.status")),
                auto_feed=_bool_value(pick(box, "auto_feed", "box_info_object.auto_feed")),
                loaded_slot=loaded_slot(box),
                temperature=temp(pick(box, "temp", "current_temperature")),
                humidity=_percent(pick(box, "humidity", "box_info_object.humidity")),
                drying=drying_status,
                feed_status=feed_text,
                slots=tuple(slot_details),
            )
        )
    return tuple(result)


def ace_data(boxes: Any) -> tuple[tuple[str, str, tuple[tuple[int, int, int] | None, ...], int | None], ...]:
    """Return compact display data for up to two ACE boxes."""
    result = []
    for box_index, box in enumerate(list(boxes or ())[:2], start=1):
        slots = list(pick(box, "slots", default=()) or ())[:4]
        loaded_slot_index = loaded_slot(box)
        material = "—"
        if loaded_slot_index is not None and 0 <= loaded_slot_index < len(slots):
            material = str(pick(slots[loaded_slot_index], "material", "type", default="—") or "—")
        colors = []
        for slot in slots:
            raw_color = pick(slot, "color")
            if isinstance(raw_color, (tuple, list)) and len(raw_color) == 3:
                try:
                    values = tuple(int(channel) for channel in raw_color)
                    colors.append(values if all(0 <= channel <= 255 for channel in values) else None)
                except (TypeError, ValueError):
                    colors.append(None)
            else:
                colors.append(None)
        result.append((f"A{box_index}", material, tuple(colors), loaded_slot_index))
    return tuple(result)


def cloud_ace_boxes(printer: Any) -> tuple[dict[str, Any], ...]:
    """Convert anycubic-cloud-api ACE objects to the LAN-shaped view model."""
    result = []
    for box in list(pick(printer, "multi_color_box", default=()) or ()):
        slots = []
        for slot_index, slot in enumerate(list(pick(box, "slots", default=()) or ())):
            slots.append(
                {
                    "index": pick(slot, "index", "slot_index", default=slot_index),
                    "material": pick(slot, "material_type", "material", "type", default="—"),
                    "color": pick(slot, "color", default=None),
                    "color_group": pick(slot, "color_group", default=()),
                    "spool_loaded": pick(slot, "spool_loaded", default=False),
                    "sku": pick(slot, "sku", default="—"),
                    "status": pick(slot, "status", default=None),
                    "edit_status": pick(slot, "edit_status", default=None),
                    "spool_present": pick(slot, "spool_present", default=None),
                    "consumables_percent": pick(slot, "consumables_percent", default=None),
                }
            )
        raw_temperature = pick(box, "current_temperature", "temp", default=None)
        # The cloud REST response uses 0 when live ACE telemetry is absent.
        temperature = None if number(raw_temperature, default=0) == 0 else raw_temperature
        result.append(
            {
                "id": pick(box, "box_id", "id", default=None),
                "model_id": pick(box, "model_id", default=None),
                "status": pick(box, "status", default=None),
                "auto_feed": pick(box, "auto_feed", default=None),
                "loaded_slot": pick(box, "loaded_slot", default=-1),
                "temp": temperature,
                "humidity": pick(box, "humidity", default=None),
                "drying": pick(box, "drying_status", "drying", default=None),
                "feed_status": pick(box, "feed_status", "box_info_object.feed_status", default=None),
                "slots": slots,
            }
        )
    return tuple(result)


_PRINT_STATUS_PHASES = {
    4: "downloading",
    5: "checking",
    6: "preheating",
    7: "slicing",
    9: "bed_leveling",
}

_PHASE_ALIASES = {
    "printing": "printing",
    "print": "printing",
    "paused": "paused",
    "pause": "paused",
    "pausing": "paused",
    "resuming": "printing",
    "resumed": "printing",
    "finished": "finished",
    "finish": "finished",
    "complete": "finished",
    "completed": "finished",
    "failed": "failed",
    "cancelled": "cancelled",
    "canceled": "cancelled",
    "stopped": "cancelled",
    "stoped": "cancelled",
    "downloading": "downloading",
    "checking": "checking",
    "preheating": "preheating",
    "slicing": "slicing",
    "levelling": "bed_leveling",
    "leveling": "bed_leveling",
    "bed_leveling": "bed_leveling",
    "bedleveling": "bed_leveling",
    "bed_level": "bed_leveling",
    "auto_leveling": "bed_leveling",
    "mesh_leveling": "bed_leveling",
    "bed_leveling_calibration": "bed_leveling",
    "bed_calibration": "bed_leveling",
    "flow_calibration": "flow_calibration",
    "flowcalibration": "flow_calibration",
    "calibrating_flow": "flow_calibration",
    "calibratingflow": "flow_calibration",
    "flow_calibrating": "flow_calibration",
    "preparing": "preparing",
    "heating": "heating",
    "homing": "homing",
    "calibrating": "calibrating",
    "calibration": "calibrating",
    "auto_calibration": "calibrating",
    "resonance_calibration": "calibrating",
    "vibration_calibration": "calibrating",
    "input_shaping": "calibrating",
    "extfilbox_filament_feeding": "feeding",
    "ace_filament_feeding": "feeding",
    "filament_feeding": "feeding",
    "filament_loading": "feeding",
    "load_filament": "feeding",
    "feeding": "feeding",
    "filament_unfeeding": "unfeeding",
    "extfilbox_filament_unfeeding": "unfeeding",
    "filament_unloading": "unfeeding",
    "unload_filament": "unfeeding",
    "unfeeding": "unfeeding",
    "nozzle_purging": "nozzle_purging",
    "purging": "nozzle_purging",
    "nozzle_wiping": "nozzle_purging",
    "drying": "drying",
}

_NON_DETAIL_PHASES = {"", "printing", "paused", "finished", "cancelled", "failed"}
_ACTIVE_DETAIL_PHASES = {
    "downloading",
    "checking",
    "preheating",
    "slicing",
    "bed_leveling",
    "flow_calibration",
    "preparing",
    "heating",
    "homing",
    "calibrating",
    "feeding",
    "unfeeding",
    "nozzle_purging",
    "drying",
}


def _status_text(value: Any) -> str:
    """Return a normalized status word from strings and enum values."""
    name = getattr(value, "name", None)
    text = str(name if name is not None else value or "").strip().lower()
    return text.replace("-", "_").replace(" ", "_")


def _phase_from_value(value: Any) -> str:
    return _PHASE_ALIASES.get(_status_text(value), "")


_SCHEMA_KEY = re.compile(r"[A-Za-z0-9_-]{1,48}\Z")


def _payload_schema(payload: Any) -> tuple[tuple[str, str], ...]:
    """Describe bounded payload structure without retaining any field values."""
    fields: dict[str, set[str]] = {}
    node_budget = 96

    def value_type(value: Any) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "boolean"
        if isinstance(value, int):
            return "integer"
        if isinstance(value, float):
            return "number"
        if isinstance(value, str):
            return "string"
        if isinstance(value, Mapping):
            return "object"
        if isinstance(value, (tuple, list)):
            return "array"
        return "other"

    def visit(value: Any, path: str = "", depth: int = 0) -> None:
        nonlocal node_budget
        if node_budget <= 0 or depth > 7:
            return
        kind = value_type(value)
        if path:
            fields.setdefault(path, set()).add(kind)
            node_budget -= 1
        if depth >= 7:
            return
        if isinstance(value, Mapping):
            for key, child in islice(value.items(), 32):
                safe_key = str(key)
                if not _SCHEMA_KEY.fullmatch(safe_key):
                    continue
                child_path = f"{path}.{safe_key}" if path else safe_key
                visit(child, child_path, depth + 1)
        elif isinstance(value, (tuple, list)):
            # Inspect only two item shapes. Values themselves never leave this scope.
            for child in value[:2]:
                child_path = f"{path}[]" if path else "[]"
                visit(child, child_path, depth + 1)

    if isinstance(payload, (Mapping, tuple, list)):
        visit(payload)
    return tuple((field, value_type) for field in sorted(fields) for value_type in sorted(fields[field]))


def report_event(report: Any) -> TelemetryEvent:
    """Convert an anycubic-lan report into a safe, UI-friendly event."""
    envelope = pick(report, "envelope")
    envelope_state = str(pick(envelope, "state", default="") or "")
    job_state = str(pick(report, "job_state", default="") or "")
    feed = pick(report, "feed")
    feed_source = str(pick(feed, "source", default="") or "")
    payload = pick(envelope, "data", default={})
    payload_keys = (
        tuple(key for raw_key in islice(payload.keys(), 32) if (key := str(raw_key)) and _SCHEMA_KEY.fullmatch(key))
        if isinstance(payload, Mapping)
        else ()
    )
    event = TelemetryEvent(
        kind=str(pick(envelope, "kind", default=pick(report, "kind", default="")) or ""),
        action=str(pick(envelope, "action", default="") or ""),
        state=envelope_state,
        code=_int_value(pick(envelope, "code")),
        message=str(pick(envelope, "msg", default="") or ""),
        timestamp=_int_value(pick(envelope, "timestamp")),
        phase=_phase_from_value(job_state or envelope_state),
        job_state=job_state,
        filament_step=bool(pick(report, "is_filament_step", default=False)),
        feed_source=feed_source,
        feed_slot=_int_value(pick(feed, "slot")),
        feed_box=_int_value(pick(feed, "box")),
        feed_unit=_int_value(pick(feed, "unit_no")),
        message_id=_safe_string(pick(envelope, "msgid"), ""),
        topic=_safe_string(pick(envelope, "topic"), ""),
        payload_keys=payload_keys,
        payload_schema=_payload_schema(payload),
    )
    return event


def _event_is_meaningful(event: TelemetryEvent) -> bool:
    """Ignore routine query acknowledgements while retaining real events."""
    if event.is_error or event.kind not in {
        "info",
        "tempature",
        "fan",
        "light",
        "multiColorBox",
        "print",
        "aiSettings",
        "peripherie",
        "axis",
        "extfilbox",
    }:
        return True
    if event.kind == "print":
        return bool(
            event.phase
            or event.job_state
            or event.filament_step
            or event.feed_source
            or event.action not in ("", "query")
        )
    if event.kind == "multiColorBox":
        return event.action not in ("", "query", "getInfo") or bool(event.phase)
    return event.action not in ("", "query") and event.state not in ("", "success", "done")


def _event_with_meaning(event: TelemetryEvent) -> TelemetryEvent | None:
    return event if _event_is_meaningful(event) else None


def device_errors(state: Any) -> tuple[DeviceError, ...]:
    errors = pick(state, "errors", default={}) or {}
    if not isinstance(errors, Mapping):
        return ()
    result: list[DeviceError] = []
    for kind, value in errors.items():
        result.append(
            DeviceError(
                kind=str(kind),
                code=_int_value(pick(value, "code")),
                message=str(pick(value, "message", default="") or ""),
            )
        )
    return tuple(result)


def _mapping_keys(value: Any, *, truthy_only: bool = False) -> tuple[str, ...]:
    if not isinstance(value, Mapping):
        return ()
    return tuple(str(key) for key, item in value.items() if not truthy_only or bool(item))


def _mapping_flags(value: Any) -> tuple[str, ...]:
    if not isinstance(value, Mapping):
        return ()
    return tuple(f"{key}={str(item).lower()}" for key, item in value.items() if item is not None)


def _peripheral_text(value: Any) -> tuple[str, ...]:
    if isinstance(value, Mapping):
        return tuple(f"{key}={str(item).lower()}" for key, item in value.items() if item is not None)
    return tuple(
        f"{name}={str(item).lower()}"
        for name in ("camera", "ace", "usb_disk")
        if (item := pick(value, name)) is not None
    )


def _position_text(value: Any) -> str:
    if value is None:
        return "—"
    parts = []
    for axis in ("x", "y", "z"):
        coordinate = number(pick(value, axis))
        if coordinate is not None:
            parts.append(f"{axis.upper()}{coordinate:.1f}")
    return " · ".join(parts) if parts else "—"


def _light_text(value: Any) -> str:
    if value is None:
        return "—"
    on = pick(value, "on", "status")
    brightness = number(pick(value, "brightness"))
    if on is None and brightness is None:
        return "—"
    state = "on" if bool(on) else "off"
    return f"{state} {brightness:.0f}%" if brightness is not None else state


def _lights_text(value: Any) -> tuple[str, ...]:
    result = []
    for light in list(value or ()):
        text = _light_text(light)
        if text == "—":
            continue
        light_type = pick(light, "type")
        result.append(f"type={light_type} {text}" if light_type is not None else text)
    return tuple(result)


def _external_text(value: Any) -> str:
    if not isinstance(value, Mapping):
        return "—"
    keys = tuple(str(key) for key in value.keys())
    return ", ".join(keys) if keys else "—"


def _external_details(value: Any) -> tuple[str, ...]:
    if not isinstance(value, Mapping):
        return ()
    return tuple(f"{key}={str(item)}" for key, item in value.items())


def _tuple_text(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, (tuple, list)):
        return ", ".join(str(item) for item in value) if value else "—"
    return str(value)


def _availability(value: Any, fallback: bool | None = None) -> bool | None:
    if isinstance(value, bool):
        return value
    return fallback


def printer_phase(state: Any, job: Any = None, event: TelemetryEvent | None = None) -> str:
    """Return a localized-key-independent detailed printer phase.

    The LAN library keeps both the numeric ``print_status`` and the raw
    ``print.state``. Prefer a recognized firmware-specific state word for
    calibration steps, then use the documented numeric project phases.
    """
    if event is not None and event.phase not in _NON_DETAIL_PHASES:
        return event.phase
    # Firmware-specific ``print.state`` is more precise than the generic
    # numeric project status (for example, flow calibration may still report
    # the broader levelling code).
    for value in (pick(job, "state"),):
        phase = _phase_from_value(value)
        if phase not in _NON_DETAIL_PHASES:
            return phase
    raw_code = pick(job, "print_status_raw")
    try:
        phase = _PRINT_STATUS_PHASES.get(int(raw_code), "")
    except (TypeError, ValueError):
        phase = ""
    if phase:
        return phase
    for value in (pick(job, "print_status"), pick(state, "printer_state", "status", "state")):
        phase = _phase_from_value(value)
        if phase not in _NON_DETAIL_PHASES:
            return phase
    return ""


def cloud_status(printer: Any, project: Any) -> str:
    """Map cloud project state to the status vocabulary used by the HUD."""
    raw_status = str(pick(project, "print_status", default="") or "").lower()
    raw_code = _int_value(pick(project, "raw_print_status"))
    if raw_code == 2:
        return "Завершено"
    if raw_code == 3:
        return "Отменено"
    if _phase_from_value(raw_status) in _ACTIVE_DETAIL_PHASES:
        return "Занят"
    status = {
        "printing": "Печать",
        "paused": "Пауза",
        "finished": "Завершено",
        "cancelled": "Отменено",
        "canceled": "Отменено",
        "stopped": "Отменено",
        "stoped": "Отменено",
        "failed": "Ошибка",
        "downloading": "Занят",
        "checking": "Занят",
        "preheating": "Занят",
        "slicing": "Занят",
        "levelling": "Занят",
        "busy": "Занят",
    }.get(raw_status)
    if status:
        return status
    if pick(printer, "is_busy", default=False):
        return "Занят"
    if pick(printer, "printer_online", default=False):
        return "Готов"
    return "Офлайн"


def lan_status(state: Any, job: Any = None, event: TelemetryEvent | None = None) -> str:
    """Map the printer's LAN state to the status vocabulary used by the HUD."""
    phase = printer_phase(state, job, event)
    if phase in _ACTIVE_DETAIL_PHASES:
        return "Занят"
    raw_code = _int_value(pick(job, "print_status_raw"))
    if raw_code == 2:
        return "Завершено"
    if raw_code == 3:
        return "Отменено"
    raw_status = str(
        pick(job, "state", default=pick(state, "printer_state", "status", "state", default="Готов")) or "Готов"
    ).lower()
    mapped = {
        "printing": "Печать",
        "print": "Печать",
        "busy": "Занят",
        "preparing": "Занят",
        "preheating": "Занят",
        "heating": "Занят",
        "calibrating": "Занят",
        "homing": "Занят",
        "paused": "Пауза",
        "pause": "Пауза",
        "resuming": "Печать",
        "resumed": "Печать",
        "stopping": "Занят",
        "finish": "Завершено",
        "finished": "Завершено",
        "cancelled": "Отменено",
        "canceled": "Отменено",
        "stopped": "Отменено",
        "stoped": "Отменено",
        "complete": "Завершено",
        "completed": "Завершено",
        "failed": "Ошибка",
        "error": "Ошибка",
        "free": "Готов",
        "ready": "Готов",
        "standby": "Готов",
        "idle": "Готов",
    }.get(raw_status)
    if mapped:
        return mapped
    # A firmware-specific job state must not make a busy printer look ready
    # while its detailed phase map is being expanded.
    printer_state = _status_text(pick(state, "printer_state", "status", "state"))
    return "Занят" if printer_state == "busy" else "Готов"


def _safe_string(value: Any, default: str = "—") -> str:
    return str(value) if value not in (None, "") else default


def _usage_unit(value: Any) -> str:
    """Return a unit only when the source includes one explicitly."""
    if not isinstance(value, str):
        return ""
    text = value.strip().lower()
    if text.endswith((" g", " gram", " grams", " г", " гр")):
        return "g"
    if text.endswith((" mm", " мм")):
        return "mm"
    return ""


def _error_tuple_from_cloud(printer: Any) -> tuple[DeviceError, ...]:
    code = _int_value(pick(printer, "latest_error_code"))
    message = _safe_string(pick(printer, "latest_error_message", "latest_error_description"), "")
    return (DeviceError(kind="cloud", code=code, message=message),) if code is not None else ()


def _cloud_capabilities(printer: Any) -> tuple[str, ...]:
    features = pick(printer, "features", default={})
    if isinstance(features, Mapping):
        return _mapping_keys(features, truthy_only=True)
    names = (
        "supports_function_multi_color_box",
        "supports_function_ai_detection",
        "supports_function_auto_leveler",
        "supports_function_vibration_compensation",
        "supports_function_time_lapse",
        "has_controllable_light",
    )
    return tuple(name for name in names if pick(printer, name, default=False))


def cloud_snapshot(printer: Any) -> Snapshot:
    """Build the common Snapshot from an anycubic-cloud-api printer object."""
    project = pick(printer, "latest_project")
    ace_boxes = cloud_ace_boxes(printer)
    current_layer = pick(project, "print_current_layer")
    total_layer = pick(project, "print_total_layers")
    speed_mode = pick(project, "print_speed_mode_string", default=None)
    speed = str(speed_mode).upper() if speed_mode else "—"
    phase = _phase_from_value(pick(project, "print_status"))
    raw_status = _safe_string(pick(project, "print_status"), "")
    raw_phase = raw_status
    status_code = _int_value(pick(project, "raw_print_status"))
    error_items = _error_tuple_from_cloud(printer)
    box_details = ace_details(ace_boxes)
    peripherals = _peripheral_text(pick(printer, "connected_peripherals", default={}))
    light = _light_text(
        {
            "on": pick(printer, "light_is_on"),
            "brightness": pick(printer, "light_brightness_pct"),
        }
    )
    chamber_value = number(pick(printer, "chamber_temperature"))
    camera_push_state = pick(printer, "camera_push_state")
    error = error_items[-1] if error_items else None
    cloud_event = (
        TelemetryEvent(
            source="cloud",
            kind="project",
            state=raw_status,
            phase=phase,
            code=error.code if error else None,
            message=error.message if error else "",
        )
        if raw_status
        else None
    )
    return Snapshot(
        connected=True,
        status=cloud_status(printer, project),
        phase="" if phase in _NON_DETAIL_PHASES else phase,
        raw_status=raw_status,
        raw_phase=raw_phase,
        status_code=status_code,
        terminal_reason=raw_status if raw_status in {"finished", "failed", "cancelled", "canceled"} else "",
        status_message=_safe_string(pick(project, "print_status_message"), ""),
        job=str(pick(project, "name", default="—") or "—"),
        progress=progress_value(pick(project, "progress_percentage")),
        remaining=duration(pick(project, "print_time_remaining_minutes")),
        layers=f"{current_layer}/{total_layer}" if current_layer is not None and total_layer is not None else "—",
        nozzle=temp(pick(printer, "curr_nozzle_temp")),
        nozzle_target=temp(pick(printer, "latest_project_target_nozzle_temp")),
        bed=temp(pick(printer, "curr_hotbed_temp")),
        bed_target=temp(pick(printer, "latest_project_target_hotbed_temp")),
        chamber=temp(pick(printer, "chamber_temperature")),
        chamber_target=temp(pick(printer, "target_chamber_temperature")),
        chamber_available=_availability(
            pick(printer, "has_chamber"),
            fallback=None if chamber_value is None else chamber_value != 0,
        ),
        print_time=duration(pick(project, "print_time_elapsed_minutes")),
        supplies_usage=str(pick(project, "print_supplies_usage", default="—") or "—"),
        supplies_usage_unit=_usage_unit(pick(project, "print_supplies_usage")),
        fan=fan_text(pick(project, "fan_speed_pct", default=pick(printer, "fan_speed_pct"))),
        aux_fan=fan_text(pick(project, "aux_fan_speed_pct", default=pick(printer, "aux_fan_speed_pct"))),
        box_fan=level_text(pick(project, "box_fan_level", default=pick(printer, "box_fan_level"))),
        speed=speed,
        speed_mode_raw=_int_value(pick(project, "print_speed_mode", "print_speed_mode_raw")),
        speed_percent=fan_text(pick(project, "print_speed_pct", default=pick(printer, "print_speed_pct"))),
        download_progress=progress_value(pick(project, "download_progress_percentage")),
        completion=_safe_string(pick(project, "print_approximate_completion_time")),
        task_id=_safe_string(pick(project, "taskid", "id")),
        project_type=_safe_string(pick(project, "project_type")),
        camera_state=_safe_string(pick(printer, "camera_push_state", "camera_is_streaming")),
        camera_available=_availability(
            pick(printer, "camera_is_streaming"),
            fallback=True if camera_push_state not in (None, "") else None,
        ),
        signal_strength=fan_text(pick(project, "signal_strength")),
        printer_name=_safe_string(pick(printer, "name", "machine_name")),
        model=_safe_string(pick(printer, "model", "machine_name")),
        firmware=_safe_string(pick(printer, "local_firmware_version", "fw_version")),
        position=_position_text(pick(printer, "axis_position")),
        light=light,
        lights=(light,) if light != "—" else (),
        peripherals=peripherals,
        capabilities=_cloud_capabilities(printer),
        capability_flags=_mapping_flags(pick(printer, "features", default={})),
        ai_status=_safe_string(pick(printer, "ai_detection_enabled")),
        filament_color=filament_color(ace_boxes),
        filament_material=filament_material(ace_boxes),
        ace_temperatures=ace_temperatures(ace_boxes),
        ace_boxes=ace_data(ace_boxes),
        ace_statuses=ace_statuses(ace_boxes),
        ace_details=box_details,
        device_errors=error_items,
        error_code=error.code if error else None,
        error_message=error.message if error else "",
        last_event=cloud_event,
        event_history=(cloud_event,) if cloud_event is not None else (),
        external_filament=_external_text(pick(printer, "external_shelves")),
    )


def lan_snapshot(
    state: Any,
    event: TelemetryEvent | None = None,
    event_history: tuple[TelemetryEvent, ...] = (),
) -> Snapshot:
    """Normalize one LAN telemetry payload into the common snapshot model."""
    current_job = pick(state, "job", "print")
    display_job = current_job or pick(state, "last_job")
    progress = progress_value(pick(display_job, "progress", "percent", default=pick(state, "progress")))
    current_layer = pick(display_job, "current_layer", "layer", default=pick(state, "current_layer"))
    total_layer = pick(display_job, "total_layers", "layers", default=pick(state, "total_layers"))
    speed_mode = pick(state, "speed_mode")
    speed = pick(speed_mode, "name", default=None)
    ace_boxes = pick(state, "ace_boxes", default=()) or ()
    raw_status = _safe_string(pick(current_job, "state", default=pick(state, "printer_state", default="")), "")
    raw_phase = event.state if event is not None and event.state else raw_status
    status_code = _int_value(pick(current_job, "print_status_raw"))
    errors = device_errors(state)
    last_error = errors[-1] if errors else None
    printer_light = pick(state, "light", default=None)
    lights = _lights_text(pick(state, "lights", default=()))
    if not lights and printer_light is not None:
        lights = (_light_text(printer_light),)
    peripherals = _peripheral_text(pick(state, "peripherals"))
    feature_map = pick(state, "features", default={})
    features = _mapping_keys(feature_map, truthy_only=True)
    capability_flags = _mapping_flags(feature_map)
    ai_settings = pick(state, "ai_settings")
    chamber_value = number(pick(state, "temperatures.chamber"))
    chamber_available = _availability(
        pick(state, "has_chamber"),
        fallback=None if chamber_value is None else chamber_value != 0,
    )
    camera_url = _safe_string(pick(state, "camera_url"))
    camera_available = _availability(
        pick(state, "has_camera"),
        fallback=True if camera_url != "—" else None,
    )
    external_filament = pick(state, "external_filament_box")
    current_chamber = temp(pick(state, "temperatures.chamber")) if chamber_available is not False else "—"
    target_chamber = temp(pick(state, "temperatures.chamber_target")) if chamber_available is not False else "—"
    last_job = pick(state, "last_job")
    channel_loaded_slots = pick(state, "channel_loaded_slots", default=()) or ()
    return Snapshot(
        connected=True,
        status=lan_status(state, current_job, event),
        phase=printer_phase(state, current_job, event),
        raw_status=raw_status,
        raw_phase=raw_phase,
        status_code=status_code,
        terminal_reason=raw_status
        if raw_status in {"finished", "failed", "cancelled", "canceled", "stopped", "stoped"}
        else "",
        status_message=event.message if event is not None else "",
        job=str(pick(display_job, "name", "file_name", "filename", default="—")),
        progress=progress,
        remaining=duration(pick(display_job, "remaining", "remain_time", "time_remaining")),
        layers=f"{current_layer}/{total_layer}" if current_layer is not None and total_layer is not None else "—",
        nozzle=temp(pick(state, "temperatures.nozzle", "nozzle_temperature", "nozzle")),
        nozzle_target=temp(pick(state, "temperatures.nozzle_target", "nozzle_target_temperature")),
        bed=temp(pick(state, "temperatures.bed", "bed_temperature", "bed")),
        bed_target=temp(pick(state, "temperatures.bed_target", "bed_target_temperature")),
        chamber=current_chamber,
        chamber_target=target_chamber,
        chamber_available=chamber_available,
        print_time=duration(pick(display_job, "print_time", "elapsed_time", "time_elapsed")),
        supplies_usage=str(pick(display_job, "supplies_usage", "material_used", default="—")),
        supplies_usage_unit=("mm" if pick(display_job, "supplies_usage", "material_used") is not None else ""),
        fan=fan_text(pick(state, "fans.fan_speed_pct", "fan_speed_pct")),
        aux_fan=fan_text(pick(state, "fans.aux_fan_speed_pct", "aux_fan_speed_pct")),
        box_fan=level_text(pick(state, "fans.box_fan_level", "box_fan_level")),
        speed=speed.upper() if isinstance(speed, str) else "—",
        speed_mode_raw=_int_value(pick(state, "speed_mode_raw")),
        speed_percent=fan_text(pick(state, "print_speed_pct", default=None)),
        download_progress=progress_value(pick(current_job, "download_progress")),
        task_id=_safe_string(pick(current_job, "task_id")),
        project_type=_safe_string(pick(current_job, "project_type")),
        local_task=_safe_string(pick(current_job, "local_task")),
        last_job=_safe_string(pick(last_job, "name", "file_name", "filename")),
        camera_state=_safe_string(pick(state, "camera_state")),
        camera_available=camera_available,
        camera_url=camera_url,
        signal_strength=_safe_string(pick(state, "signal_strength")),
        printer_name=_safe_string(pick(state, "printer_name")),
        model=_safe_string(pick(state, "model")),
        firmware=_safe_string(pick(state, "firmware_version")),
        ip=_safe_string(pick(state, "ip")),
        position=_position_text(pick(state, "position")),
        light=_light_text(printer_light),
        lights=lights,
        peripherals=peripherals,
        capabilities=features,
        capability_flags=capability_flags,
        ai_status=_safe_string(pick(ai_settings, "status")),
        ai_type=_safe_string(pick(ai_settings, "type")),
        ai_count=_safe_string(pick(ai_settings, "count")),
        ai_notice_type=_tuple_text(pick(ai_settings, "notice_type")),
        ai_sensitivity_level=_tuple_text(pick(ai_settings, "sensitivity_level")),
        channel_no=_int_value(pick(state, "channel_no")),
        channel_loaded_slots=tuple(_int_value(item) for item in channel_loaded_slots),
        filament_color=filament_color(ace_boxes, pick(state, "channel_no"), pick(state, "channel_loaded_slots")),
        filament_material=filament_material(ace_boxes, pick(state, "channel_no"), pick(state, "channel_loaded_slots")),
        ace_temperatures=ace_temperatures(ace_boxes),
        ace_boxes=ace_data(ace_boxes),
        ace_statuses=ace_statuses(ace_boxes),
        ace_details=ace_details(ace_boxes),
        device_errors=errors,
        error_code=last_error.code if last_error else None,
        error_message=last_error.message if last_error else "",
        last_event=event,
        event_history=event_history,
        external_filament=_external_text(external_filament),
        external_filament_details=_external_details(external_filament),
    )


def _telemetry_event_summary(event: TelemetryEvent, labels: Mapping[str, str]) -> str:
    if event.feed_source or event.filament_step or event.feed_slot is not None:
        parts = [labels.get("event_filament_feed", "Filament feed")]
        source = event.feed_source.strip().lower()
        if source in {"ace", "multi_color_box", "multicolorbox"}:
            parts.append(labels.get("event_source_ace", "ACE"))
        elif source in {"external", "extfilbox", "external_filament"}:
            parts.append(labels.get("event_source_external", "external holder"))
        elif event.feed_source:
            parts.append(event.feed_source[:48])
        if event.feed_unit is not None:
            parts.append(f"{labels.get('event_unit', 'unit')} {event.feed_unit}")
        elif event.feed_box is not None:
            parts.append(f"{labels.get('event_box', 'box')} {event.feed_box}")
        if event.feed_slot is not None:
            parts.append(f"{labels.get('event_slot', 'slot')} {event.feed_slot}")
    else:
        report_key = {
            "info": "report_info",
            "tempature": "report_temperature",
            "fan": "report_fan",
            "light": "report_light",
            "multiColorBox": "report_ace",
            "print": "report_print",
            "aiSettings": "report_ai",
            "peripherie": "report_peripherals",
            "axis": "report_axis",
            "extfilbox": "report_external_filament",
            "cloud": "report_cloud",
            "unknown": "report_unknown",
        }.get(event.kind)
        event_name = labels.get(report_key, event.kind) if report_key else event.kind
        raw = event.phase or event.job_state or event.state or event.action or "—"
        phase = labels.get(f"phase_{raw}", raw)
        parts = [labels.get("event_error", "Error") if event.is_error else event_name, phase]
    if event.code is not None:
        parts.append(f"[{event.code}]")
    return " · ".join(parts)


def format_telemetry_details(
    snapshot: Snapshot,
    labels: Mapping[str, str],
    *,
    status_text: str,
    phase_text: str,
    duration_formatter: Callable[[str], str] | None = None,
    report_interval_seconds: int | float = 5,
    camera_diagnostics: str = "",
) -> str:
    """Build the localized detail window text for both frontends."""
    format_duration = duration_formatter or (lambda value: value)
    if snapshot.camera_available is True:
        camera_text = labels.get("details_available", "available")
    elif snapshot.camera_available is False:
        camera_text = labels.get("details_unavailable", "unavailable")
    else:
        camera_text = snapshot.camera_state
    lines = [
        f"{labels.get('details_status', 'Status')}: {status_text}",
        f"{labels.get('details_phase', 'Phase')}: {phase_text or '—'}",
        f"{labels.get('details_raw', 'Raw')}: {snapshot.raw_phase or snapshot.raw_status or '—'}"
        + (f" [{snapshot.status_code}]" if snapshot.status_code is not None else ""),
        f"{labels.get('details_status_message', 'Status message')}: {snapshot.status_message or '—'}",
        f"{labels.get('details_job', 'Job')}: {snapshot.job}",
        f"{labels.get('details_printer', 'Printer')}: {snapshot.printer_name}",
        f"{labels.get('details_model', 'Model')}: {snapshot.model}",
        f"{labels.get('details_firmware', 'Firmware')}: {snapshot.firmware}",
        f"{labels.get('details_ip', 'IP')}: {snapshot.ip}",
        f"{labels.get('details_thermal', 'Thermal')}: {snapshot.nozzle} / {snapshot.bed} / {snapshot.chamber}",
        f"{labels.get('details_fan_model', 'Model cooling fan')}: {snapshot.fan}",
        f"{labels.get('details_fan_aux', 'Auxiliary fan')}: {snapshot.aux_fan}",
        f"{labels.get('details_fan_filter', 'Filter / exhaust fan')}: {snapshot.box_fan}",
        f"{labels.get('details_speed', 'Speed')}: {snapshot.speed} / {snapshot.speed_percent}"
        + (f" [{snapshot.speed_mode_raw}]" if snapshot.speed_mode_raw is not None else ""),
        f"{labels.get('details_download', 'Download')}: {snapshot.download_progress if snapshot.download_progress is not None else '—'}",
        f"{labels.get('details_completion', 'Completion')}: {snapshot.completion}",
        f"{labels.get('details_task', 'Task')}: {snapshot.task_id} / {snapshot.project_type}",
        f"{labels.get('details_local_task', 'Local task')}: {snapshot.local_task}",
        f"{labels.get('details_last_job', 'Last job')}: {snapshot.last_job}",
        f"{labels.get('details_camera', 'Camera')}: {camera_text}",
        f"{labels.get('details_camera_url', 'Camera URL')}: {snapshot.camera_url}",
        f"{labels.get('details_signal', 'Signal')}: {snapshot.signal_strength}",
        f"{labels.get('details_position', 'Position')}: {snapshot.position}",
        f"{labels.get('details_light', 'Light')}: {snapshot.light}",
        f"{labels.get('details_lights', 'Lights')}: {', '.join(snapshot.lights) or '—'}",
        f"{labels.get('details_peripherals', 'Peripherals')}: {', '.join(snapshot.peripherals) or '—'}",
        f"{labels.get('details_capabilities', 'Capabilities')}: {', '.join(snapshot.capabilities) or '—'}",
        f"{labels.get('details_capability_flags', 'Capability flags')}: {', '.join(snapshot.capability_flags) or '—'}",
        f"{labels.get('details_ai', 'AI')}: {snapshot.ai_status}",
        f"{labels.get('details_ai_fields', 'AI fields')}: {snapshot.ai_type} / {snapshot.ai_count} / {snapshot.ai_notice_type} / {snapshot.ai_sensitivity_level}",
        f"{labels.get('details_channel', 'Channel')}: {snapshot.channel_no if snapshot.channel_no is not None else '—'} / {', '.join(str(item) for item in snapshot.channel_loaded_slots) or '—'}",
    ]
    if snapshot.report_received_at:
        now = time.monotonic()
        stale_limit = max(10.0, float(report_interval_seconds) * 2)
        seconds_suffix = labels.get("seconds_short", "s")
        lines.append(f"{labels.get('details_report_freshness', 'Report updates')}")
        for kind, last_seen_at in sorted(snapshot.report_received_at, key=lambda item: item[1], reverse=True):
            age = max(0, int(now - last_seen_at))
            report_key = {
                "info": "report_info",
                "tempature": "report_temperature",
                "fan": "report_fan",
                "light": "report_light",
                "multiColorBox": "report_ace",
                "print": "report_print",
                "aiSettings": "report_ai",
                "peripherie": "report_peripherals",
                "axis": "report_axis",
                "extfilbox": "report_external_filament",
                "cloud": "report_cloud",
                "unknown": "report_unknown",
            }.get(kind)
            report_name = labels.get(report_key, kind) if report_key else kind
            state_key = "details_report_stale" if age > stale_limit else "details_report_fresh"
            state_text = labels.get(state_key, "stale" if age > stale_limit else "recent")
            lines.append(f"  {report_name}: {age}{seconds_suffix} · {state_text}")
    if snapshot.report_fields:
        lines.append(f"{labels.get('details_report_schema', 'Observed report fields (names and types only)')}")
        now = time.monotonic()
        seconds_suffix = labels.get("seconds_short", "s")
        observations = sorted(snapshot.report_fields, key=lambda item: item.last_seen_at, reverse=True)
        displayed: list[ReportFieldObservation] = []
        per_kind: dict[str, int] = {}
        for observation in observations:
            if per_kind.get(observation.kind, 0) >= 4:
                continue
            displayed.append(observation)
            per_kind[observation.kind] = per_kind.get(observation.kind, 0) + 1
            if len(displayed) >= 32:
                break
        if len(displayed) < 32:
            displayed_keys = {(item.kind, item.action, item.field, item.value_type) for item in displayed}
            for observation in observations:
                key = (observation.kind, observation.action, observation.field, observation.value_type)
                if key in displayed_keys:
                    continue
                displayed.append(observation)
                displayed_keys.add(key)
                if len(displayed) >= 32:
                    break
        for observation in displayed:
            age = max(0, int(now - observation.last_seen_at))
            prefix = f"{observation.kind}/{observation.action}: " if observation.action else f"{observation.kind}: "
            lines.append(
                f"  {prefix}{observation.field} · {observation.value_type} · ×{observation.count} · {age}{seconds_suffix}"
            )
    if camera_diagnostics:
        lines.append(f"{labels.get('details_camera_diagnostics', 'Camera diagnostics')}:")
        lines.extend(f"  {line}" for line in camera_diagnostics.splitlines() if line)
    reason = printer_reason(snapshot, labels)
    if reason:
        lines.insert(4, f"{labels.get('details_pause_reason', 'Pause / error reason')}: {reason}")
    if snapshot.device_errors:
        lines.append(f"{labels.get('details_errors', 'Errors')}:")
        for item in snapshot.device_errors:
            code = f" [{item.code}]" if item.code is not None else ""
            lines.append(f"  {item.kind}{code}: {item.message or '—'}")
    if snapshot.external_filament != "—":
        lines.append(f"{labels.get('details_external', 'External filament')}: {snapshot.external_filament}")
        if snapshot.external_filament_details:
            lines.append(f"  {', '.join(snapshot.external_filament_details)}")
    if snapshot.ace_details:
        lines.append(f"{labels.get('details_ace', 'ACE')}:")
        for box in snapshot.ace_details:
            drying = box.drying
            drying_text = drying.state
            if drying.state == "drying":
                drying_text = " · ".join(
                    part
                    for part in (
                        drying_text,
                        drying.target,
                        format_duration(drying.remaining),
                        drying.duration,
                        drying.humidity,
                    )
                    if part != "—"
                )
            lines.append(
                f"  A{box.index}: {box.temperature}, {box.humidity}, {drying_text}"
                + (f", {box.feed_status}" if box.feed_status else "")
            )
            for slot in box.slots:
                flags = []
                if slot.loaded:
                    flags.append(labels.get("details_loaded", "loaded"))
                if slot.present is False:
                    flags.append(labels.get("details_empty", "empty"))
                lines.append(
                    f"    {slot.index if slot.index is not None else '?'}: {slot.material}"
                    f" / {slot.sku} / {', '.join(flags) or '—'} / {slot.remaining}"
                )
    if snapshot.last_event is not None:
        event = snapshot.last_event
        lines.append(f"{labels.get('details_last_event', 'Last event')}:")
        lines.append(f"  {_telemetry_event_summary(event, labels)}")
        if event.message:
            lines.append(f"  {event.message}")
        if event.payload_keys:
            lines.append(f"  {labels.get('details_event_payload', 'Event fields')}: {', '.join(event.payload_keys)}")
    if snapshot.event_history:
        lines.append(f"{labels.get('details_history', 'Recent events')}:")
        for event in snapshot.event_history[-8:]:
            lines.append(f"  {_telemetry_event_summary(event, labels)}")
    return "\n".join(lines)


def printer_reason(snapshot: Snapshot, labels: Mapping[str, str]) -> str:
    """Explain captured printer reason codes without guessing unknown ones."""
    code = snapshot.error_code
    message = snapshot.error_message
    if code is None and not message and snapshot.device_errors:
        code = snapshot.device_errors[-1].code
        message = snapshot.device_errors[-1].message
    if code is None and not message:
        return ""
    known = {
        10401: "reason_user_paused",
        10601: "reason_user_stopped",
        # 11518 was captured on a Kobra 3; keep its label provisional for S1.
        11518: "reason_filament_stuck",
    }
    if code in known:
        return labels.get(known[code], message or str(code))
    if message:
        return message
    return str(code) if code is not None else ""
