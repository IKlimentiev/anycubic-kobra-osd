"""Typed domain records shared by LAN, Cloud, storage, and the GTK frontend."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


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
    feed_phase: str = ""
    feed_slot: int | None = None
    feed_activity_received_at: float = 0.0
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
    job_task_id: str = ""
    reported_speed_percent: float | None = None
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
    collector_history_revision: int = 0
