#!/usr/bin/env python3
"""Read-only compact OSD for Anycubic Kobra S1 LAN and cloud modes."""

from __future__ import annotations

import argparse
from collections import deque
from dataclasses import replace
from importlib.metadata import PackageNotFoundError, version as package_version
import logging
import math
import os
import queue
import re
import sqlite3
import sys
import sysconfig
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from camera import CameraStream, build_camera_command, capture_camera_snapshot, read_ppm_frame  # noqa: F401 - compatibility re-exports
from alert_rules import AlertNotice, AlertRuleEngine, alert_policy, preview_alert_rules
from config import (
    CONFIG_KEYS,
    load_settings,
    normalize_settings,
    save_settings,
)
from data_archive import ArchiveError, create_archive, inspect_archive, restore_archive
from desktop_notifications import DesktopNotifier
from desktop_integration import (
    UnityLauncherProgress,
    desktop_icon_profile,
    printer_icon_name,
)
from desktop_theme import DesktopTheme
from eta_estimator import EtaEstimate, ProgressEtaEstimator
from domain import (
    Snapshot,
    ace_details,  # noqa: F401 - compatibility re-export
    ace_data,  # noqa: F401 - compatibility re-export
    ace_statuses,  # noqa: F401 - compatibility re-export
    ace_temperatures,  # noqa: F401 - compatibility re-export
    cloud_ace_boxes,  # noqa: F401 - compatibility re-export
    cloud_snapshot,  # noqa: F401 - compatibility re-export
    duration,  # noqa: F401 - compatibility re-export
    fan_text,  # noqa: F401 - compatibility re-export
    filament_color,  # noqa: F401 - compatibility re-export
    filament_material,  # noqa: F401 - compatibility re-export
    format_telemetry_details,  # noqa: F401 - compatibility re-export
    lan_snapshot,  # noqa: F401 - compatibility re-export
    lan_status,  # noqa: F401 - compatibility re-export
    number,  # noqa: F401 - compatibility re-export
    pick,  # noqa: F401 - compatibility re-export
    progress_value,  # noqa: F401 - compatibility re-export
    printer_reason,
    put_latest,
    printer_display_name,
    temp,  # noqa: F401 - compatibility re-export
    temp_pair,
)
from localization import UI_TEXT, settings_text
from gtk_record_views import GtkPrintHistory, GtkSpoolCatalog, GtkTelemetryDetails
from gtk_timelapse import GtkTimelapseLibrary
from home_assistant_mqtt import HomeAssistantMqttPublisher, paho_available, stable_device_id
from home_assistant_energy import (
    EnergyResult,
    HomeAssistantEnergyMonitor,
    config_from_values as home_assistant_energy_config,
)
from maintenance import maintenance_status, observe_print
from material_drying import (
    list_drying_reminders,
)
from ntfy_push import NtfyPublisher
from print_history import (
    PrintHistoryStore,
    PrintHistoryTracker,
    PrintRecord,
)
from print_session_recorder import PrintSessionRecorder, printer_storage_scope, timeline_printer_scope
from print_annotations import PrintAnnotationStore, annotation_database_path, attachment_root
from printer_session import PrinterSession
from printer_profiles import load_saved_printer_profiles, save_named_printer_profile, save_saved_printer_profiles
from redaction import SLICER_TOKEN_PATTERN, redact_message  # noqa: F401 - compatibility re-export
from spool_catalog import (
    annotate_material_cost,
    list_spools,
    spool_assignment_snapshot,
)
from telemetry import CloudMonitor, Monitor, ReconnectBackoff  # noqa: F401 - compatibility re-export
from telemetry_timeline import (
    TelemetryTimelineStore,
    TelemetryTimelineTracker,
    read_completed_timelines,
    timeline_path as default_timeline_path,
)
from timelapse import TimelapseManager
from ui_tokens import GridRect, OSD, ThemePalette
from window_platform import is_wayland_session, move_window, request_keep_above
from telemetry_runtime import configure_telemetry_runtime


LOGGER = logging.getLogger(__name__)
_DESKTOP_IDENTITY_CONFIGURED = False
_AUTO_LAUNCHER_PROGRESS = object()


def configure_desktop_identity(glib: Any, icon_model: str = "kobra-s1", gdk: Any | None = None) -> None:
    """Set the freedesktop application ID before GTK creates its first window."""
    global _DESKTOP_IDENTITY_CONFIGURED
    profile = desktop_icon_profile(icon_model)
    if not _DESKTOP_IDENTITY_CONFIGURED:
        glib.set_prgname(profile.application_id)
        glib.set_application_name(profile.application_name)
        _DESKTOP_IDENTITY_CONFIGURED = True
    if gdk is not None:
        set_program_class = getattr(gdk, "set_program_class", None)
        if callable(set_program_class):
            set_program_class(profile.wmclass_class)


try:
    APP_VERSION = package_version("kobra-s1-osd")
except PackageNotFoundError:
    APP_VERSION = "0.1.0"


TOKEN_HELP_URL = "https://github.com/Nino6689/hass-anycubic/blob/main/tools/README.md"
MAX_SLICER_LOG_BYTES = 4 * 1024 * 1024


def anycubic_slicer_log_dir() -> Path:
    """Return the platform-specific Anycubic Slicer Next log directory."""
    if os.name == "nt":
        base = Path(os.getenv("APPDATA") or (Path.home() / "AppData" / "Roaming"))
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = Path(os.getenv("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    return base / "AnycubicSlicerNext" / "log"


def find_slicer_token() -> str | None:
    """Find a JWT emitted by Slicer Next without contacting any remote service."""
    log_dir = anycubic_slicer_log_dir()
    try:
        log_files = sorted(log_dir.glob("*.log"), key=lambda path: path.stat().st_mtime, reverse=True)
    except OSError:
        return None
    for log_file in log_files:
        try:
            with log_file.open("rb") as stream:
                stream.seek(0, os.SEEK_END)
                start = max(0, stream.tell() - MAX_SLICER_LOG_BYTES)
                stream.seek(start)
                text = stream.read().decode("utf-8", errors="ignore")
            matches = SLICER_TOKEN_PATTERN.findall(text)
        except OSError:
            continue
        if matches:
            return max(matches, key=len)
    return None


_GTK_CSS_TEMPLATE = """
#kobra-osd, #kobra-settings, #kobra-notice,
.kobra-window {
    background-color: #111820;
    color: #f3f5f7;
}
#kobra-osd {
    background-color: transparent;
}
.kobra-main-scroll, .kobra-main-scroll viewport, .kobra-main-canvas {
    background-color: transparent;
    border: 0;
}
.kobra-accessible-hit {
    background-color: transparent;
    background-image: none;
    border: 1px solid transparent;
    box-shadow: none;
    padding: 0;
}
.kobra-accessible-hit:hover {
    background-color: __ACCENT_HOVER_RGBA__;
}
.kobra-accessible-hit:focus {
    background-color: __ACCENT_FOCUS_RGBA__;
    border: 2px solid __ACCENT_LABEL__;
    box-shadow: 0 0 0 2px #1a232e;
}
#kobra-history-list, #kobra-history-list row, #kobra-history-scrolled {
    background-color: #111820;
    border: 0;
}
#kobra-spool-list, #kobra-spool-list row, #kobra-spool-scrolled {
    background-color: #111820;
    border: 0;
}
.kobra-history-summary {
    padding: 14px;
}
.kobra-empty-state {
    background-color: #1a232e;
    color: #bdc7d3;
    border: 1px solid #445467;
    border-radius: 12px;
    padding: 14px;
}
.kobra-card {
    background-color: #1a232e;
    border: 1px solid #445467;
    border-radius: 12px;
    padding: 12px;
}
.kobra-danger-text {
    color: #f29aa4;
}
.kobra-panel {
    background-color: #1a232e;
    border: 1px solid #445467;
    border-radius: 18px;
}
.kobra-history-record, .kobra-spool-card {
    border-radius: 12px;
    padding: 12px;
}
.kobra-spool-progress trough {
    min-height: 10px;
    background-color: #354454;
    border-radius: 5px;
}
.kobra-spool-progress progress {
    background-color: #92d8a9;
    border-radius: 5px;
}
.kobra-spool-progress.kobra-spool-low progress {
    background-color: #f2c578;
}
.kobra-spool-progress.kobra-spool-empty progress {
    background-color: #f29aa4;
}
.kobra-title {
    color: #f3f5f7;
    font-weight: bold;
    font-size: 16pt;
}
.kobra-header-label, .kobra-section {
    color: __ACCENT_LABEL__;
    font-weight: bold;
}
.kobra-header-label {
    font-size: 11pt;
}
.kobra-section {
    font-size: 10pt;
}
.kobra-muted {
    color: #bdc7d3;
    font-size: 10pt;
}
.kobra-detail-text {
    color: #f3f5f7;
    font-family: sans-serif;
    font-size: 10pt;
}
.kobra-form-label {
    color: #f3f5f7;
    font-size: 11pt;
}
.kobra-entry, .kobra-combo, .kobra-help {
    background-color: #242f3b;
    color: #f3f5f7;
    border: 1px solid #445467;
    border-radius: 12px;
    font-size: 11pt;
}
.kobra-help {
    padding: 8px 12px;
}
.kobra-combo,
.kobra-combo button,
.kobra-combo button:hover,
.kobra-combo button:active,
.kobra-combo button:focus {
    background-color: #242f3b;
    background-image: none;
    box-shadow: none;
    color: #f3f5f7;
    border: 1px solid #445467;
    border-radius: 12px;
}
.kobra-combo arrow {
    color: __ACCENT_LABEL__;
}
.kobra-entry:focus, .kobra-combo:focus {
    border-color: __ACCENT_LABEL__;
}
.kobra-primary {
    background-color: #77cbd3;
    color: __ACCENT_TEXT__;
    background-image: none;
    box-shadow: none;
    border: 0;
    border-radius: 12px;
    padding: 7px 12px;
    font-weight: bold;
    font-size: 11pt;
}
.kobra-secondary, .kobra-mode, .kobra-advanced, .kobra-link,
.kobra-check {
    background-color: #242f3b;
    color: #f3f5f7;
    border: 1px solid #445467;
    background-image: none;
    box-shadow: none;
    border-radius: 12px;
    padding: 7px 12px;
    font-size: 11pt;
}
.kobra-danger {
    background-color: __SURFACE_ERROR__;
    color: #f29aa4;
    border: 1px solid __BORDER_ERROR__;
    background-image: none;
    box-shadow: none;
    border-radius: 12px;
    padding: 7px 12px;
    font-weight: bold;
    font-size: 11pt;
}
.kobra-warning {
    background-color: __SURFACE_WARNING__;
    color: #f2c578;
    border: 1px solid __BORDER_WARNING__;
    background-image: none;
    box-shadow: none;
    border-radius: 12px;
    padding: 7px 12px;
    font-weight: bold;
    font-size: 11pt;
}
.kobra-osd-action {
    padding: 3px 8px;
    border-radius: 8px;
    font-size: 9pt;
    min-height: 28px;
}
.kobra-card-action {
    background-color: #354454;
    color: #f3f5f7;
    border: 1px solid #526578;
    background-image: none;
    box-shadow: none;
    border-radius: 7px;
    padding: 0;
    min-width: 22px;
    min-height: 22px;
    font-size: 9pt;
    font-weight: bold;
}
.kobra-card-action:disabled {
    background-color: #1a232e;
    color: __DISABLED_TEXT__;
    border-color: #354454;
}
.kobra-inline-label {
    color: #f3f5f7;
    font-size: 9pt;
}
.kobra-primary:disabled,
.kobra-secondary:disabled,
.kobra-warning:disabled,
.kobra-danger:disabled {
    background-color: #1a232e;
    color: __DISABLED_TEXT__;
    border: 1px solid #354454;
    background-image: none;
    box-shadow: none;
}
.kobra-mode:checked {
    background-color: #77cbd3;
    color: __ACCENT_TEXT__;
}
.kobra-notice-warning {
    color: #f29aa4;
}
.kobra-notice-info {
    color: #92d8a9;
}
.kobra-check {
    color: #f3f5f7;
}
"""


def gtk_css_for_palette(palette: ThemePalette) -> str:
    replacements = {
        "#111820": palette.BG,
        "#1a232e": palette.PANEL,
        "#242f3b": palette.CARD,
        "#354454": palette.TRACK,
        "#445467": palette.BORDER,
        "#f3f5f7": palette.TEXT,
        "#bdc7d3": palette.MUTED,
        "#77cbd3": palette.ACCENT,
        "#92d8a9": palette.GREEN,
        "#f2c578": palette.AMBER,
        "#f29aa4": palette.RED,
        "#251c20": palette.SURFACE_ERROR,
        "#121921": palette.CARD,
        "#F4F6F8": palette.TEXT,
        "__ACCENT_TEXT__": palette.ACCENT_TEXT,
        "__ACCENT_LABEL__": palette.ACCENT_LABEL,
        "__ACCENT_HOVER_RGBA__": palette.ACCENT_HOVER_RGBA,
        "__ACCENT_FOCUS_RGBA__": palette.ACCENT_FOCUS_RGBA,
        "__SURFACE_WARNING__": palette.SURFACE_WARNING,
        "__SURFACE_ERROR__": palette.SURFACE_ERROR,
        "__BORDER_WARNING__": palette.BORDER_WARNING,
        "__BORDER_ERROR__": palette.BORDER_ERROR,
        "__DISABLED_TEXT__": palette.DISABLED_TEXT,
    }
    pattern = "|".join(re.escape(token) for token in replacements)
    return re.sub(pattern, lambda match: replacements[match.group(0)], _GTK_CSS_TEMPLATE)


# Keep the legacy module-level CSS export resolved to the built-in palette.
# Runtime installations use gtk_css_for_palette() for the detected scheme.
GTK_CSS = gtk_css_for_palette(ThemePalette.builtin())


def load_gtk_modules() -> tuple[Any, Any, Any, Any, Any, Any]:
    """Load GTK3 from the system even when the app runs inside a venv."""
    try:
        import gi
    except ImportError:
        candidates = {
            Path("/usr/lib/python3/dist-packages"),
            Path(sysconfig.get_path("platlib", vars={"base": "/usr", "platbase": "/usr"})),
        }
        for candidate in candidates:
            if candidate.exists() and str(candidate) not in sys.path:
                sys.path.append(str(candidate))
        try:
            import gi
        except ImportError as exc:
            raise RuntimeError("PyGObject/GTK3 is not installed") from exc
    try:
        gi.require_version("Gtk", "3.0")
        gi.require_version("Gdk", "3.0")
        gi.require_version("GdkPixbuf", "2.0")
        gi.require_version("Pango", "1.0")
        gi.require_version("PangoCairo", "1.0")
        from gi.repository import Gdk, GdkPixbuf, GLib, Gtk, Pango, PangoCairo
    except (ImportError, ValueError) as exc:
        raise RuntimeError("GTK3/PyGObject could not be loaded") from exc
    return Gtk, Gdk, GdkPixbuf, GLib, Pango, PangoCairo


def load_xapp_module() -> Any | None:
    """Load libxapp's optional taskbar progress integration when available."""
    try:
        import gi

        gi.require_version("XApp", "1.0")
        from gi.repository import XApp
    except (ImportError, ValueError):
        return None
    return XApp if callable(getattr(XApp, "set_window_progress", None)) else None


# The transport module stays UI-independent, while the public helpers and
# Snapshot remain importable from kobra_osd for existing integrations.
configure_telemetry_runtime()


class GtkSettingsDialog:
    """GTK3 settings form using the same palette as the custom OSD surface."""

    G = OSD.GRID
    WIDTH = G.SETTINGS_WIDTH

    def __init__(self, owner: "GtkOSD"):
        self.owner = owner
        self.Gtk = owner.Gtk
        self.Gdk = owner.Gdk
        self.GLib = owner.GLib
        self.text = settings_text(owner.args.language)
        self.window = self.Gtk.Window(type=self.Gtk.WindowType.TOPLEVEL)
        owner.settings_window = self.window
        self.window.set_name("kobra-settings")
        self.window.get_style_context().add_class("kobra-window")
        self.window.set_title(self.text["window_title"])
        self.window.set_decorated(False)
        self.window.set_resizable(False)
        self.window.set_modal(True)
        self.window.set_transient_for(owner.window)
        owner._set_keep_above(self.window, True)
        self.window.connect("delete-event", self._delete_event)
        self.window.connect("key-press-event", self._key_press)
        self._vars: dict[str, Any] = {
            "mode": owner.args.mode,
            "cloud_auth_mode": owner.args.cloud_auth_mode,
            "cloud_region": owner.args.cloud_region,
            "language": owner.args.language,
            "log_level": owner.args.log_level,
            "fullscreen": bool(owner.args.fullscreen),
            "camera": bool(getattr(owner.args, "lan_camera", owner.args.camera if owner.args.mode == "lan" else False)),
            "cloud_camera": bool(
                getattr(owner.args, "cloud_camera", owner.args.camera if owner.args.mode == "cloud" else False)
            ),
            "save_window_position": bool(getattr(owner.args, "save_window_position", True)),
            "camera_quality": getattr(owner.args, "camera_quality", "high"),
            "camera_timelapse_interval_seconds": str(getattr(owner.args, "camera_timelapse_interval_seconds", 10)),
            "camera_timelapse_max_mb": str(getattr(owner.args, "camera_timelapse_max_mb", 512)),
            "ntfy_enabled": bool(getattr(owner.args, "ntfy_enabled", False)),
            "ntfy_server_url": str(getattr(owner.args, "ntfy_server_url", "https://ntfy.sh")),
            "ntfy_topic": str(getattr(owner.args, "ntfy_topic", "")),
            "ntfy_include_job_name": bool(getattr(owner.args, "ntfy_include_job_name", False)),
            "ha_mqtt_enabled": bool(getattr(owner.args, "ha_mqtt_enabled", False)),
            "ha_mqtt_host": str(getattr(owner.args, "ha_mqtt_host", "")),
            "ha_mqtt_port": str(getattr(owner.args, "ha_mqtt_port", 1883)),
            "ha_mqtt_username": str(getattr(owner.args, "ha_mqtt_username", "")),
            "ha_mqtt_tls": bool(getattr(owner.args, "ha_mqtt_tls", False)),
            "ha_energy_enabled": bool(getattr(owner.args, "ha_energy_enabled", False)),
            "ha_energy_url": str(getattr(owner.args, "ha_energy_url", "")),
            "ha_energy_entity_id": str(getattr(owner.args, "ha_energy_entity_id", "")),
            "ha_energy_rate": str(getattr(owner.args, "ha_energy_rate", "")),
            "ha_energy_currency": str(getattr(owner.args, "ha_energy_currency", "")),
            "history_retention_days": str(getattr(owner.args, "history_retention_days", 180)),
            "telemetry_retention_days": str(getattr(owner.args, "telemetry_retention_days", 30)),
            "telemetry_max_mb": str(getattr(owner.args, "telemetry_max_mb", 32)),
            "alert_pause_minutes": str(getattr(owner.args, "alert_pause_minutes", 10)),
            "alert_stale_seconds": str(getattr(owner.args, "alert_stale_seconds", 90)),
            "alert_temperature_delta_c": str(float(getattr(owner.args, "alert_temperature_delta_c", 10.0))),
            "alert_temperature_minutes": str(getattr(owner.args, "alert_temperature_minutes", 5)),
            "alert_cooldown_minutes": str(getattr(owner.args, "alert_cooldown_minutes", 30)),
        }
        self._entries: dict[str, Any] = {}
        self._combos: dict[str, Any] = {}
        self._alert_checks: dict[str, Any] = {}
        self._ntfy_config_widgets: list[Any] = []
        self._ha_mqtt_config_widgets: list[Any] = []
        self._ha_energy_config_widgets: list[Any] = []
        self._lan_visibility: list[Any] = []
        self._cloud_visibility: list[Any] = []
        self._advanced_visibility: list[Any] = []
        self._mode_buttons: dict[str, Any] = {}
        self._updating_mode = False
        self._advanced_open = False
        self._profile_name_entry: Any = None
        self._body_scroll: Any = None
        self._build()
        self._update_mode()
        self._set_advanced(False)
        self._place()
        self.window.show_all()
        self._update_mode()
        self._set_advanced(False)
        self._place()
        self.window.present()

    def _key_press(self, _widget: Any, event: Any) -> bool:
        if event.keyval == self.Gdk.KEY_Escape:
            self.close()
            return True
        return False

    def _label(self, text: str, *, muted: bool = False) -> Any:
        label = self.Gtk.Label(label=text, xalign=0)
        label.get_style_context().add_class("kobra-muted" if muted else "kobra-form-label")
        if muted:
            # Keep GTK's two 1 px X11 edge pixels inside the 640 px form width.
            content_width = self.WIDTH - 2 * self.G.OUTER - 2 * self.G.SETTINGS_MARGIN - 2
            label.set_line_wrap(True)
            label.set_max_width_chars(max(1, content_width // 14))
            label.set_size_request(content_width, -1)
        if not muted:
            label.set_halign(self.Gtk.Align.START)
        return label

    def _entry(self, key: str, value: Any, *, password: bool = False) -> Any:
        entry = self.Gtk.Entry()
        entry.set_text("" if value is None else str(value))
        entry.set_hexpand(True)
        # Keep the requested width below the fixed settings form width; entries
        # still expand to use the available control column.
        entry.set_width_chars(20)
        entry.get_style_context().add_class("kobra-entry")
        if password:
            entry.set_visibility(False)
        self._entries[key] = entry
        return entry

    def _combo(self, key: str, values: tuple[tuple[str, str], ...]) -> Any:
        combo = self.Gtk.ComboBoxText()
        combo.set_hexpand(False)
        combo.get_style_context().add_class("kobra-combo")
        for value, label in values:
            combo.append(value, label)
        combo.set_active_id(self._vars[key])
        self._combos[key] = combo
        return combo

    def _section(self, grid: Any, row: int, text: str) -> int:
        label = self.Gtk.Label(label=text, xalign=0)
        label.get_style_context().add_class("kobra-section")
        grid.attach(label, 0, row, 2, 1)
        row += 1
        separator = self.Gtk.Separator(orientation=self.Gtk.Orientation.HORIZONTAL)
        grid.attach(separator, 0, row, 2, 1)
        return row + 1

    def _row(self, grid: Any, row: int, label_text: str, control: Any, group: list[Any] | None = None) -> int:
        label = self.Gtk.Label(label=label_text, xalign=0)
        label.get_style_context().add_class("kobra-form-label")
        label.set_line_wrap(True)
        label.set_width_chars(max(1, self.G.FORM_LABEL_WIDTH // 18))
        # GtkLabel caps natural width in characters; match the 180 px column
        # at the current 11 pt form scale, then let the explicit width request
        # keep short labels aligned with long ones.
        label.set_max_width_chars(max(1, self.G.FORM_LABEL_WIDTH // 18))
        label.set_size_request(self.G.FORM_LABEL_WIDTH, -1)
        label.set_mnemonic_widget(control)
        grid.attach(label, 0, row, 1, 1)
        grid.attach(control, 1, row, 1, 1)
        if group is not None:
            group.extend((label, control))
        return row + 1

    def _build(self) -> None:
        surface = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=0)
        surface.set_name("kobra-settings-surface")
        surface.get_style_context().add_class("kobra-panel")
        surface.set_margin_top(self.G.OUTER)
        surface.set_margin_bottom(self.G.OUTER)
        surface.set_margin_start(self.G.OUTER)
        surface.set_margin_end(self.G.OUTER)
        self.window.add(surface)

        header = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=self.G.CONTROL_GAP)
        header.set_margin_top(self.G.OUTER)
        header.set_margin_start(self.G.SETTINGS_MARGIN)
        header.set_margin_end(self.G.SETTINGS_MARGIN)
        header.set_margin_bottom(self.G.OUTER)
        icon = self.Gtk.Label(label="▣")
        icon.get_style_context().add_class("kobra-header-label")
        header.pack_start(icon, False, False, 0)
        brand = self.Gtk.Label(label="Kobra S1", xalign=0)
        brand.get_style_context().add_class("kobra-header-label")
        header.pack_start(brand, False, False, 0)
        header_end = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=self.G.CONTROL_GAP)
        header.pack_end(header_end, False, False, 0)
        header_title = self.Gtk.Label(label=self.text["header"])
        header_title.get_style_context().add_class("kobra-header-label")
        header_end.pack_start(header_title, False, False, 0)
        close_button = self.Gtk.Button(label="×")
        close_button.get_style_context().add_class("kobra-link")
        close_button.set_tooltip_text(self.text["close"])
        close_button.get_accessible().set_name(self.text["close"])
        close_button.connect("clicked", lambda *_args: self.close())
        header_end.pack_start(close_button, False, False, 0)
        surface.pack_start(header, False, False, 0)

        body_view = self.Gtk.ScrolledWindow()
        body_view.set_policy(self.Gtk.PolicyType.NEVER, self.Gtk.PolicyType.NEVER)
        body_view.set_shadow_type(self.Gtk.ShadowType.NONE)
        body_view.set_hexpand(True)
        body_view.set_vexpand(True)
        body_view.set_propagate_natural_height(False)
        self._body_scroll = body_view
        surface.pack_start(body_view, True, True, 0)

        body = self.Gtk.Grid()
        body.set_column_spacing(self.G.FORM_COLUMN_GAP)
        body.set_row_spacing(self.G.FORM_ROW_GAP)
        body.set_column_homogeneous(False)
        body.set_margin_top(self.G.FORM_ROW_GAP)
        body.set_margin_bottom(self.G.FORM_ROW_GAP)
        body.set_margin_start(self.G.SETTINGS_MARGIN)
        body.set_margin_end(self.G.SETTINGS_MARGIN)
        body_view.add(body)

        title = self.Gtk.Label(label=self.text["connection"], xalign=0)
        title.get_style_context().add_class("kobra-title")
        body.attach(title, 0, 0, 2, 1)
        subtitle = self._label(self.text["subtitle"], muted=True)
        body.attach(subtitle, 0, 1, 2, 1)
        row = 2
        profile_actions = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=self.G.CONTROL_GAP)
        save_profile_button = self.Gtk.Button(label=self.text["profile_save"])
        save_profile_button.get_style_context().add_class("kobra-secondary")
        save_profile_button.connect("clicked", self._save_profile)
        profile_actions.pack_start(save_profile_button, False, False, 0)
        overview_button = self.Gtk.Button(label=self.text["profile_open_overview"])
        overview_button.get_style_context().add_class("kobra-link")
        overview_button.connect("clicked", self._open_profile_overview)
        profile_actions.pack_start(overview_button, False, False, 0)
        body.attach(profile_actions, 0, row, 2, 1)
        row += 1
        row = self._section(body, row, self.text["source"])

        mode_box = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=self.G.CONTROL_GAP)
        for value in ("lan", "cloud"):
            text = self.text[f"mode_{value}"]
            button = self.Gtk.ToggleButton(label=text)
            button.get_style_context().add_class("kobra-mode")
            button.connect("clicked", lambda _button, selected=value: self._select_mode(selected))
            mode_box.pack_start(button, False, False, 0)
            self._mode_buttons[value] = button
        row = self._row(body, row, self.text["mode"], mode_box)

        ip_entry = self._entry("ip", self.owner.args.ip)
        row = self._row(body, row, self.text["ip"], ip_entry, self._lan_visibility)

        token_entry = self._entry("cloud_token", self.owner.args.cloud_token, password=True)
        # Keep the compound token row inside the canonical 640 px form:
        # entry + visibility toggle + import action must not widen the window.
        token_entry.set_width_chars(12)
        token_actions = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=self.G.CONTROL_GAP)
        token_actions.pack_start(token_entry, True, True, 0)
        show_token = self.Gtk.CheckButton(label=self.text["show"])
        show_token.get_style_context().add_class("kobra-check")
        show_token.connect("toggled", lambda button: token_entry.set_visibility(button.get_active()))
        token_actions.pack_start(show_token, False, False, 0)
        import_button = self.Gtk.Button(label=self.text["import"])
        import_button.get_style_context().add_class("kobra-link")
        import_button.connect("clicked", lambda *_args: self._import_slicer_token())
        token_actions.pack_start(import_button, False, False, 0)
        token_row_widgets: list[Any] = []
        token_row_widgets.extend((token_entry, token_actions))
        row = self._row(body, row, self.text["token"], token_actions, self._cloud_visibility)
        self._cloud_visibility.append(token_entry)
        token_actions.set_tooltip_text(self.text["token_hint"])

        auth_combo = self._combo(
            "cloud_auth_mode",
            (
                ("web", self.text["auth_web"]),
                ("slicer", self.text["auth_slicer"]),
                ("android", self.text["auth_android"]),
            ),
        )
        row = self._row(body, row, self.text["token_type"], auth_combo, self._cloud_visibility)
        region_combo = self._combo(
            "cloud_region",
            (
                ("international", self.text["region_international"]),
                ("china", self.text["region_china"]),
            ),
        )
        row = self._row(body, row, self.text["region"], region_combo, self._cloud_visibility)
        printer_id = self._entry("cloud_printer_id", self.owner.args.cloud_printer_id)
        row = self._row(body, row, self.text["printer_id"], printer_id, self._cloud_visibility)
        printer_name = self._entry("cloud_printer_name", self.owner.args.cloud_printer_name)
        row = self._row(body, row, self.text["printer_name"], printer_name, self._cloud_visibility)

        help_box = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=self.G.CONTROL_GAP)
        help_box.get_style_context().add_class("kobra-help")
        help_text = self.Gtk.Label(
            label=self.text["token_help"],
            xalign=0,
        )
        help_text.set_line_wrap(True)
        help_text.set_max_width_chars(34)
        help_text.set_width_chars(28)
        help_text.set_hexpand(True)
        help_text.get_style_context().add_class("kobra-muted")
        help_box.pack_start(help_text, True, True, 0)
        help_button = self.Gtk.Button(label=self.text["token_help_button"])
        help_button.get_style_context().add_class("kobra-link")
        help_button.connect("clicked", lambda *_args: self._open_token_help())
        help_box.pack_end(help_button, False, False, 0)
        body.attach(help_box, 0, row, 2, 1)
        self._cloud_visibility.append(help_box)
        row += 1

        row = self._section(body, row, self.text["display"])
        poll_entry = self._entry("poll", self.owner.args.poll)
        row = self._row(body, row, self.text["poll"], poll_entry)
        opacity_entry = self._entry("opacity", self.owner.args.opacity)
        row = self._row(body, row, self.text["opacity"], opacity_entry)
        camera_quality = self._combo(
            "camera_quality",
            tuple((quality, self.text[f"camera_quality_{quality}"]) for quality in ("economy", "balanced", "high")),
        )
        row = self._row(body, row, self.text["camera_quality"], camera_quality, self._lan_visibility)
        timelapse_interval = self._combo(
            "camera_timelapse_interval_seconds",
            tuple((str(seconds), self.text[f"timelapse_interval_{seconds}"]) for seconds in (5, 10, 20, 30, 60)),
        )
        row = self._row(body, row, self.text["timelapse_interval"], timelapse_interval, self._lan_visibility)
        timelapse_limit = self._combo(
            "camera_timelapse_max_mb",
            tuple((str(size), self.text[f"timelapse_limit_{size}_mb"]) for size in (256, 512, 1024, 2048)),
        )
        row = self._row(body, row, self.text["timelapse_limit"], timelapse_limit, self._lan_visibility)

        self._advanced_button = self.Gtk.Button(label=f"{self.text['advanced']}  ▸")
        self._advanced_button.get_style_context().add_class("kobra-advanced")
        self._advanced_button.set_halign(self.Gtk.Align.START)
        self._advanced_button.connect("clicked", lambda *_args: self._set_advanced(not self._advanced_open))
        body.attach(self._advanced_button, 0, row, 2, 1)
        row += 1

        geometry_entry = self._entry("geometry", self.owner.args.geometry)
        row = self._row(body, row, self.text["geometry"], geometry_entry, self._advanced_visibility)
        language_combo = self._combo("language", (("ru", self.text["language_ru"]), ("en", self.text["language_en"])))
        row = self._row(body, row, self.text["language"], language_combo, self._advanced_visibility)
        log_combo = self._combo(
            "log_level",
            (
                ("DEBUG", self.text["log_debug"]),
                ("INFO", self.text["log_info"]),
                ("WARNING", self.text["log_warning"]),
                ("ERROR", self.text["log_error"]),
            ),
        )
        row = self._row(body, row, self.text["log_level"], log_combo, self._advanced_visibility)
        retention_combo = self._combo(
            "history_retention_days",
            (
                ("30", self.text["retention_30"]),
                ("90", self.text["retention_90"]),
                ("180", self.text["retention_180"]),
                ("365", self.text["retention_365"]),
                ("0", self.text["retention_forever"]),
            ),
        )
        row = self._row(body, row, self.text["history_retention"], retention_combo, self._advanced_visibility)
        telemetry_retention = self._combo(
            "telemetry_retention_days",
            tuple(
                (str(days), self.text["retention_forever"] if days == 0 else self.text[f"retention_{days}"])
                for days in (7, 30, 90, 365, 0)
            ),
        )
        row = self._row(body, row, self.text["telemetry_retention"], telemetry_retention, self._advanced_visibility)
        telemetry_limit = self._combo(
            "telemetry_max_mb",
            tuple((str(size), self.text[f"telemetry_limit_{size}_mb"]) for size in (8, 16, 32, 64)),
        )
        row = self._row(body, row, self.text["telemetry_limit"], telemetry_limit, self._advanced_visibility)
        low_spool_threshold = self._entry("spool_low_threshold_grams", self.owner.args.spool_low_threshold_grams)
        row = self._row(body, row, self.text["spool_low_threshold"], low_spool_threshold, self._advanced_visibility)

        checks = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=self.G.CONTROL_GAP)
        fullscreen_check = self.Gtk.CheckButton(label=self.text["fullscreen"])
        fullscreen_check.set_active(bool(self.owner.args.fullscreen))
        fullscreen_check.get_style_context().add_class("kobra-check")
        camera_check = self.Gtk.CheckButton(label=self.text["camera"])
        camera_check.set_active(bool(self.owner.args.camera))
        camera_check.set_tooltip_text(self.text["cloud_camera_session_hint"])
        camera_check.get_style_context().add_class("kobra-check")
        notifications_check = self.Gtk.CheckButton(label=self.text["notifications"])
        notifications_check.set_active(bool(self.owner.args.notifications))
        notifications_check.get_style_context().add_class("kobra-check")
        save_position_check = self.Gtk.CheckButton(label=self.text["save_window_position"])
        save_position_check.set_active(bool(getattr(self.owner.args, "save_window_position", True)))
        save_position_check.set_tooltip_text(self.text["save_window_position_hint"])
        save_position_check.get_style_context().add_class("kobra-check")
        checks.pack_start(fullscreen_check, False, False, 0)
        checks.pack_start(camera_check, False, False, 0)
        checks.pack_start(notifications_check, False, False, 0)
        checks.pack_start(save_position_check, False, False, 0)
        self._check_fullscreen = fullscreen_check
        self._check_camera = camera_check
        self._check_notifications = notifications_check
        self._check_save_window_position = save_position_check
        self._advanced_visibility.append(checks)
        body.attach(checks, 0, row, 2, 1)
        row += 1

        alerts_heading = self.Gtk.Label(label=self.text["alerts_section"], xalign=0)
        alerts_heading.get_style_context().add_class("kobra-section")
        alerts_separator = self.Gtk.Separator(orientation=self.Gtk.Orientation.HORIZONTAL)
        self._advanced_visibility.extend((alerts_heading, alerts_separator))
        body.attach(alerts_heading, 0, row, 2, 1)
        row += 1
        body.attach(alerts_separator, 0, row, 2, 1)
        row += 1
        alert_checks = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=self.G.CONTROL_GAP)
        for key in (
            "notify_job_events",
            "notify_long_pause",
            "notify_stale_telemetry",
            "notify_temperature_deviation",
        ):
            check = self.Gtk.CheckButton(label=self.text[key])
            check.set_active(bool(getattr(self.owner.args, key, key != "notify_temperature_deviation")))
            check.get_style_context().add_class("kobra-check")
            self._alert_checks[key] = check
            alert_checks.pack_start(check, False, False, 0)
        self._advanced_visibility.append(alert_checks)
        body.attach(alert_checks, 0, row, 2, 1)
        row += 1
        pause_combo = self._combo(
            "alert_pause_minutes",
            tuple((str(value), f"{value} {self.text['minutes_short']}") for value in (5, 10, 15, 30, 60, 120)),
        )
        row = self._row(body, row, self.text["alert_pause_threshold"], pause_combo, self._advanced_visibility)
        stale_combo = self._combo(
            "alert_stale_seconds",
            tuple((str(value), f"{value} {self.text['seconds_short']}") for value in (30, 60, 90, 120, 300, 600)),
        )
        row = self._row(body, row, self.text["alert_stale_threshold"], stale_combo, self._advanced_visibility)
        delta_values = (5, 10, 15, 20, 25, 30)
        configured_delta = float(self._vars["alert_temperature_delta_c"])
        if configured_delta not in delta_values:
            delta_values = tuple(sorted((*delta_values, configured_delta)))
        delta_combo = self._combo(
            "alert_temperature_delta_c",
            tuple((str(float(value)), f"{value:g} °C") for value in delta_values),
        )
        row = self._row(body, row, self.text["alert_temperature_delta"], delta_combo, self._advanced_visibility)
        temperature_duration = self._combo(
            "alert_temperature_minutes",
            tuple((str(value), f"{value} {self.text['minutes_short']}") for value in (1, 2, 3, 5, 10, 15, 30)),
        )
        row = self._row(
            body, row, self.text["alert_temperature_duration"], temperature_duration, self._advanced_visibility
        )
        cooldown_combo = self._combo(
            "alert_cooldown_minutes",
            tuple((str(value), f"{value} {self.text['minutes_short']}") for value in (5, 10, 15, 30, 45, 60, 120, 180)),
        )
        row = self._row(body, row, self.text["alert_cooldown"], cooldown_combo, self._advanced_visibility)
        preview_button = self.Gtk.Button(label=self.text["alert_preview"])
        preview_button.get_style_context().add_class("kobra-secondary")
        preview_button.connect("clicked", self._preview_alert_rules)
        self._advanced_visibility.append(preview_button)
        body.attach(preview_button, 1, row, 1, 1)
        row += 1

        ntfy_heading = self.Gtk.Label(label=self.text["ntfy_section"], xalign=0)
        ntfy_heading.set_name("kobra-ntfy-section")
        ntfy_heading.get_style_context().add_class("kobra-section")
        self._ntfy_heading = ntfy_heading
        ntfy_separator = self.Gtk.Separator(orientation=self.Gtk.Orientation.HORIZONTAL)
        self._advanced_visibility.extend((ntfy_heading, ntfy_separator))
        body.attach(ntfy_heading, 0, row, 2, 1)
        row += 1
        body.attach(ntfy_separator, 0, row, 2, 1)
        row += 1
        ntfy_enabled = self.Gtk.CheckButton(label=self.text["ntfy_enable"])
        ntfy_enabled.set_active(self._vars["ntfy_enabled"])
        ntfy_enabled.get_style_context().add_class("kobra-check")
        ntfy_enabled.connect("toggled", self._update_ntfy_sensitivity)
        self._check_ntfy_enabled = ntfy_enabled
        self._advanced_visibility.append(ntfy_enabled)
        body.attach(ntfy_enabled, 0, row, 2, 1)
        row += 1
        ntfy_server = self._entry("ntfy_server_url", self._vars["ntfy_server_url"])
        row = self._row(body, row, self.text["ntfy_server"], ntfy_server, self._advanced_visibility)
        ntfy_topic = self._entry("ntfy_topic", self._vars["ntfy_topic"])
        row = self._row(body, row, self.text["ntfy_topic"], ntfy_topic, self._advanced_visibility)
        ntfy_token = self._entry("ntfy_token", "", password=True)
        ntfy_token.set_placeholder_text(self.text["ntfy_token_hint"])
        row = self._row(body, row, self.text["ntfy_token"], ntfy_token, self._advanced_visibility)
        ntfy_include_name = self.Gtk.CheckButton(label=self.text["ntfy_include_job_name"])
        ntfy_include_name.set_active(self._vars["ntfy_include_job_name"])
        ntfy_include_name.get_style_context().add_class("kobra-check")
        ntfy_clear_token = self.Gtk.CheckButton(label=self.text["ntfy_clear_token"])
        ntfy_clear_token.get_style_context().add_class("kobra-check")
        ntfy_clear_token.connect("toggled", self._update_ntfy_sensitivity)
        self._check_ntfy_include_name = ntfy_include_name
        self._check_ntfy_clear_token = ntfy_clear_token
        ntfy_options = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=self.G.CONTROL_GAP)
        ntfy_options.pack_start(ntfy_include_name, False, False, 0)
        ntfy_options.pack_start(ntfy_clear_token, False, False, 0)
        self._ntfy_config_widgets = [ntfy_server, ntfy_topic, ntfy_token, ntfy_include_name, ntfy_clear_token]
        self._advanced_visibility.append(ntfy_options)
        body.attach(ntfy_options, 1, row, 1, 1)
        row += 1
        ntfy_hint = self._label(self.text["ntfy_hint"], muted=True)
        self._advanced_visibility.append(ntfy_hint)
        body.attach(ntfy_hint, 0, row, 2, 1)
        self._update_ntfy_sensitivity()
        row += 1

        ha_mqtt_heading = self.Gtk.Label(label=self.text["ha_mqtt_section"], xalign=0)
        ha_mqtt_heading.get_style_context().add_class("kobra-section")
        self._advanced_visibility.append(ha_mqtt_heading)
        body.attach(ha_mqtt_heading, 0, row, 2, 1)
        row += 1
        ha_mqtt_separator = self.Gtk.Separator(orientation=self.Gtk.Orientation.HORIZONTAL)
        self._advanced_visibility.append(ha_mqtt_separator)
        body.attach(ha_mqtt_separator, 0, row, 2, 1)
        row += 1
        ha_mqtt_enabled = self.Gtk.CheckButton(label=self.text["ha_mqtt_enable"])
        ha_mqtt_enabled.set_active(self._vars["ha_mqtt_enabled"])
        ha_mqtt_enabled.get_style_context().add_class("kobra-check")
        ha_mqtt_enabled.connect("toggled", self._update_ha_mqtt_sensitivity)
        self._check_ha_mqtt_enabled = ha_mqtt_enabled
        self._advanced_visibility.append(ha_mqtt_enabled)
        body.attach(ha_mqtt_enabled, 0, row, 2, 1)
        row += 1
        ha_mqtt_host = self._entry("ha_mqtt_host", self._vars["ha_mqtt_host"])
        row = self._row(body, row, self.text["ha_mqtt_host"], ha_mqtt_host, self._advanced_visibility)
        ha_mqtt_port = self._entry("ha_mqtt_port", self._vars["ha_mqtt_port"])
        row = self._row(body, row, self.text["ha_mqtt_port"], ha_mqtt_port, self._advanced_visibility)
        ha_mqtt_username = self._entry("ha_mqtt_username", self._vars["ha_mqtt_username"])
        row = self._row(body, row, self.text["ha_mqtt_username"], ha_mqtt_username, self._advanced_visibility)
        ha_mqtt_password = self._entry("ha_mqtt_password", "", password=True)
        ha_mqtt_password.set_placeholder_text(self.text["ha_mqtt_password_hint"])
        row = self._row(body, row, self.text["ha_mqtt_password"], ha_mqtt_password, self._advanced_visibility)
        ha_mqtt_tls = self.Gtk.CheckButton(label=self.text["ha_mqtt_tls"])
        ha_mqtt_tls.set_active(self._vars["ha_mqtt_tls"])
        ha_mqtt_tls.get_style_context().add_class("kobra-check")
        ha_mqtt_clear_password = self.Gtk.CheckButton(label=self.text["ha_mqtt_clear_password"])
        ha_mqtt_clear_password.get_style_context().add_class("kobra-check")
        ha_mqtt_clear_password.connect("toggled", self._update_ha_mqtt_sensitivity)
        self._check_ha_mqtt_tls = ha_mqtt_tls
        self._check_ha_mqtt_clear_password = ha_mqtt_clear_password
        ha_mqtt_options = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=self.G.CONTROL_GAP)
        ha_mqtt_options.pack_start(ha_mqtt_tls, False, False, 0)
        ha_mqtt_options.pack_start(ha_mqtt_clear_password, False, False, 0)
        self._ha_mqtt_config_widgets = [ha_mqtt_host, ha_mqtt_port, ha_mqtt_username, ha_mqtt_password, ha_mqtt_tls]
        self._advanced_visibility.append(ha_mqtt_options)
        body.attach(ha_mqtt_options, 1, row, 1, 1)
        row += 1
        ha_mqtt_hint = self._label(self.text["ha_mqtt_hint"], muted=True)
        self._advanced_visibility.append(ha_mqtt_hint)
        body.attach(ha_mqtt_hint, 0, row, 2, 1)
        self._update_ha_mqtt_sensitivity()
        row += 1

        ha_energy_heading = self.Gtk.Label(label=self.text["ha_energy_section"], xalign=0)
        ha_energy_heading.get_style_context().add_class("kobra-section")
        self._advanced_visibility.append(ha_energy_heading)
        body.attach(ha_energy_heading, 0, row, 2, 1)
        row += 1
        ha_energy_separator = self.Gtk.Separator(orientation=self.Gtk.Orientation.HORIZONTAL)
        self._advanced_visibility.append(ha_energy_separator)
        body.attach(ha_energy_separator, 0, row, 2, 1)
        row += 1
        ha_energy_enabled = self.Gtk.CheckButton(label=self.text["ha_energy_enable"])
        ha_energy_enabled.set_active(self._vars["ha_energy_enabled"])
        ha_energy_enabled.get_style_context().add_class("kobra-check")
        ha_energy_enabled.connect("toggled", self._update_ha_energy_sensitivity)
        self._check_ha_energy_enabled = ha_energy_enabled
        self._advanced_visibility.append(ha_energy_enabled)
        body.attach(ha_energy_enabled, 0, row, 2, 1)
        row += 1
        ha_energy_url = self._entry("ha_energy_url", self._vars["ha_energy_url"])
        row = self._row(body, row, self.text["ha_energy_url"], ha_energy_url, self._advanced_visibility)
        ha_energy_entity_id = self._entry("ha_energy_entity_id", self._vars["ha_energy_entity_id"])
        row = self._row(body, row, self.text["ha_energy_entity"], ha_energy_entity_id, self._advanced_visibility)
        ha_energy_token = self._entry("ha_energy_token", "", password=True)
        ha_energy_token.set_placeholder_text(self.text["ha_energy_token_hint"])
        row = self._row(body, row, self.text["ha_energy_token"], ha_energy_token, self._advanced_visibility)
        ha_energy_rate = self._entry("ha_energy_rate", self._vars["ha_energy_rate"])
        row = self._row(body, row, self.text["ha_energy_rate"], ha_energy_rate, self._advanced_visibility)
        ha_energy_currency = self._entry("ha_energy_currency", self._vars["ha_energy_currency"])
        row = self._row(body, row, self.text["ha_energy_currency"], ha_energy_currency, self._advanced_visibility)
        ha_energy_clear_token = self.Gtk.CheckButton(label=self.text["ha_energy_clear_token"])
        ha_energy_clear_token.get_style_context().add_class("kobra-check")
        ha_energy_clear_token.connect("toggled", self._update_ha_energy_sensitivity)
        self._check_ha_energy_clear_token = ha_energy_clear_token
        ha_energy_options = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=self.G.CONTROL_GAP)
        ha_energy_options.pack_start(ha_energy_clear_token, False, False, 0)
        self._ha_energy_config_widgets = [
            ha_energy_url,
            ha_energy_entity_id,
            ha_energy_token,
            ha_energy_rate,
            ha_energy_currency,
        ]
        self._advanced_visibility.append(ha_energy_options)
        body.attach(ha_energy_options, 1, row, 1, 1)
        row += 1
        ha_energy_hint = self._label(self.text["ha_energy_hint"], muted=True)
        self._advanced_visibility.append(ha_energy_hint)
        body.attach(ha_energy_hint, 0, row, 2, 1)
        self._update_ha_energy_sensitivity()
        row += 1

        data_heading = self.Gtk.Label(label=self.text["data_section"], xalign=0)
        data_heading.get_style_context().add_class("kobra-section")
        self._advanced_visibility.append(data_heading)
        body.attach(data_heading, 0, row, 2, 1)
        row += 1
        data_separator = self.Gtk.Separator(orientation=self.Gtk.Orientation.HORIZONTAL)
        self._advanced_visibility.append(data_separator)
        body.attach(data_separator, 0, row, 2, 1)
        row += 1
        data_actions = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=self.G.CONTROL_GAP)
        backup_button = self.Gtk.Button(label=self.text["data_backup"])
        backup_button.get_style_context().add_class("kobra-secondary")
        backup_button.connect("clicked", self._create_data_backup)
        restore_button = self.Gtk.Button(label=self.text["data_restore"])
        restore_button.get_style_context().add_class("kobra-secondary")
        restore_button.connect("clicked", self._restore_data_backup)
        data_actions.pack_start(backup_button, True, True, 0)
        data_actions.pack_start(restore_button, True, True, 0)
        self._advanced_visibility.extend((data_actions, backup_button, restore_button))
        body.attach(data_actions, 0, row, 2, 1)
        row += 1
        data_hint = self._label(self.text["data_hint"], muted=True)
        self._advanced_visibility.append(data_hint)
        body.attach(data_hint, 0, row, 2, 1)

        actions = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=self.G.CONTROL_GAP)
        actions.set_margin_start(self.G.SETTINGS_MARGIN)
        actions.set_margin_end(self.G.SETTINGS_MARGIN)
        actions.set_margin_top(self.G.ACTION_TOP)
        actions.set_margin_bottom(self.G.ACTION_BOTTOM)
        demo = self.Gtk.Button(label=UI_TEXT[self.owner.language]["demo_open"])
        demo.get_style_context().add_class("kobra-secondary")
        demo.connect("clicked", self.owner.open_demo)
        actions.pack_start(demo, False, False, 0)
        cancel = self.Gtk.Button(label=self.text["cancel"])
        cancel.get_style_context().add_class("kobra-secondary")
        cancel.connect("clicked", lambda *_args: self.close())
        save = self.Gtk.Button(label=self.text["save"])
        save.get_style_context().add_class("kobra-primary")
        save.connect("clicked", lambda *_args: self._save())
        actions.pack_end(save, False, False, 0)
        actions.pack_end(cancel, False, False, 0)
        surface.pack_end(actions, False, False, 0)

    def _create_data_backup(self, *_args: Any) -> None:
        dialog = self.Gtk.FileChooserDialog(
            title=self.text["data_save_title"],
            transient_for=self.window,
            action=self.Gtk.FileChooserAction.SAVE,
        )
        dialog.add_buttons(
            self.text["cancel"],
            self.Gtk.ResponseType.CANCEL,
            self.text["data_backup"],
            self.Gtk.ResponseType.ACCEPT,
        )
        file_filter = self.Gtk.FileFilter()
        file_filter.set_name(self.text["data_zip_filter"])
        file_filter.add_mime_type("application/zip")
        file_filter.add_pattern("*.zip")
        dialog.add_filter(file_filter)
        dialog.set_do_overwrite_confirmation(True)
        dialog.set_current_name(f"kobra-osd-backup-{datetime.now().astimezone():%Y-%m-%d}.zip")
        include_annotations = self.Gtk.CheckButton(label=self.text["data_include_annotations"])
        include_annotations.set_active(False)
        include_annotations.get_accessible().set_name(self.text["data_include_annotations"])
        dialog.set_extra_widget(include_annotations)
        destination = None
        error_message = None
        try:
            if dialog.run() == self.Gtk.ResponseType.ACCEPT:
                filename = dialog.get_filename()
                if filename:
                    destination = create_archive(Path(filename), include_annotations=include_annotations.get_active())
        except (ArchiveError, OSError) as exc:
            error_message = str(exc)
        finally:
            dialog.destroy()
        if error_message is not None:
            self._notice(self.text["data_error_title"], error_message, "warning")
            return
        if destination is not None:
            self._notice(
                self.text["data_saved_title"],
                self.text["data_saved_body"].format(path=destination),
                "info",
            )

    def _restore_data_backup(self, *_args: Any) -> None:
        dialog = self.Gtk.FileChooserDialog(
            title=self.text["data_restore_title"],
            transient_for=self.window,
            action=self.Gtk.FileChooserAction.OPEN,
        )
        dialog.add_buttons(
            self.text["cancel"],
            self.Gtk.ResponseType.CANCEL,
            self.text["data_restore"],
            self.Gtk.ResponseType.ACCEPT,
        )
        file_filter = self.Gtk.FileFilter()
        file_filter.set_name(self.text["data_zip_filter"])
        file_filter.add_mime_type("application/zip")
        file_filter.add_pattern("*.zip")
        dialog.add_filter(file_filter)
        filename = None
        try:
            if dialog.run() == self.Gtk.ResponseType.ACCEPT:
                filename = dialog.get_filename()
        finally:
            dialog.destroy()
        if not filename:
            return
        archive_path = Path(filename)
        try:
            inspection = inspect_archive(archive_path)
        except (ArchiveError, OSError) as exc:
            self._notice(self.text["data_error_title"], str(exc), "warning")
            return

        review, selections = self._build_restore_review(inspection)
        response = review.run()
        selected = tuple(key for key, check in selections.items() if check.get_active())
        review.destroy()
        if response != self.Gtk.ResponseType.ACCEPT or not selected:
            return

        self.owner._stop_workers()
        try:
            result = restore_archive(archive_path, components=selected)
        except (ArchiveError, OSError) as exc:
            self.owner._start_workers()
            self._notice(self.text["data_error_title"], str(exc), "warning")
            return

        completion = self.Gtk.MessageDialog(
            transient_for=self.window,
            flags=self.Gtk.DialogFlags.MODAL,
            message_type=self.Gtk.MessageType.INFO,
            buttons=self.Gtk.ButtonsType.CLOSE,
            text=self.text["data_restore_complete_title"],
        )
        completion.set_name("kobra-data-restore-complete")
        completion.get_style_context().add_class("kobra-window")
        completion.get_widget_for_response(self.Gtk.ResponseType.CLOSE).get_style_context().add_class("kobra-secondary")
        completion.format_secondary_text(self.text["data_restore_complete_body"].format(path=result.rollback_snapshot))
        completion.run()
        completion.destroy()
        self.owner.close()

    def _build_restore_review(self, inspection: Any) -> tuple[Any, dict[str, Any]]:
        review = self.Gtk.Dialog(
            title=self.text["data_restore_title"],
            transient_for=self.window,
            flags=self.Gtk.DialogFlags.MODAL,
        )
        review.set_name("kobra-data-restore")
        review.get_style_context().add_class("kobra-window")
        review.set_decorated(False)
        review.set_resizable(True)
        review.set_default_size(600, 440)
        review.add_buttons(
            self.text["cancel"],
            self.Gtk.ResponseType.CANCEL,
            self.text["data_restore_apply"],
            self.Gtk.ResponseType.ACCEPT,
        )
        review.get_widget_for_response(self.Gtk.ResponseType.CANCEL).get_style_context().add_class("kobra-secondary")
        review.get_widget_for_response(self.Gtk.ResponseType.ACCEPT).get_style_context().add_class("kobra-primary")
        content = review.get_content_area()
        content.set_border_width(16)
        content.set_spacing(8)
        content.get_style_context().add_class("kobra-panel")
        title = self.Gtk.Label(label=self.text["data_restore_title"], xalign=0)
        title.get_style_context().add_class("kobra-title")
        content.pack_start(title, False, False, 0)
        intro = self.Gtk.Label(label=self.text["data_restore_intro"], xalign=0)
        intro.set_line_wrap(True)
        intro.get_style_context().add_class("kobra-muted")
        content.pack_start(intro, False, False, 0)
        selections: dict[str, Any] = {}
        for component in inspection.components:
            name = self.text[f"data_component_{component.key}"]
            file_count = component.file_count
            files = (
                f"{file_count} file" + ("" if file_count == 1 else "s")
                if self.owner.language == "en"
                else str(file_count)
            )
            label = self.text["data_restore_component"].format(
                name=name,
                files=files,
                size=component.size_bytes,
                replace=component.replace_count,
                remove=component.remove_count,
            )
            check = self.Gtk.CheckButton(label=label)
            check.set_active(True)
            check.get_style_context().add_class("kobra-check")
            check_label = check.get_child()
            if check_label is not None and hasattr(check_label, "set_line_wrap"):
                check_label.set_line_wrap(True)
                check_label.set_max_width_chars(72)
            check.get_accessible().set_name(name)
            content.pack_start(check, False, False, 0)
            selections[component.key] = check
        content.show_all()
        apply_button = review.get_widget_for_response(self.Gtk.ResponseType.ACCEPT)

        def update_apply_button(*_ignored: Any) -> None:
            apply_button.set_sensitive(any(check.get_active() for check in selections.values()))

        for check in selections.values():
            check.connect("toggled", update_apply_button)
        return review, selections

    def _select_mode(self, mode: str) -> None:
        if self._updating_mode:
            return
        self._updating_mode = True
        try:
            previous_mode = self._vars["mode"]
            if previous_mode == "lan":
                self._vars["camera"] = self._check_camera.get_active()
            else:
                self._vars["cloud_camera"] = self._check_camera.get_active()
            self._vars["mode"] = mode
            if previous_mode != mode:
                selected = self._vars["camera"] if mode == "lan" else self._vars["cloud_camera"]
                self._check_camera.set_active(bool(selected))
            for value, button in self._mode_buttons.items():
                button.set_active(value == mode)
            self._update_mode_inner()
            if self._advanced_open:
                self.GLib.timeout_add(50, self._scroll_advanced_into_view)
        finally:
            self._updating_mode = False

    def _update_mode(self) -> None:
        if self._updating_mode:
            return
        self._updating_mode = True
        try:
            self._update_mode_inner()
        finally:
            self._updating_mode = False

    def _update_mode_inner(self) -> None:
        lan = self._vars["mode"] == "lan"
        for value, button in self._mode_buttons.items():
            button.set_active(value == self._vars["mode"])
        for widget in self._lan_visibility:
            widget.set_visible(lan)
        for widget in self._cloud_visibility:
            widget.set_visible(not lan)
        self._check_camera.set_sensitive(str(getattr(self.owner.args, "backend", "direct")) != "service")
        self._check_camera.set_tooltip_text(self.text["cloud_camera_session_hint"] if not lan else None)
        if self._body_scroll is not None:
            self._body_scroll.set_policy(
                self.Gtk.PolicyType.NEVER,
                self.Gtk.PolicyType.AUTOMATIC if not lan or self._advanced_open else self.Gtk.PolicyType.NEVER,
            )
            if lan:
                self._body_scroll.get_vadjustment().set_value(0)
        self._place()

    def _set_advanced(self, open_state: bool) -> None:
        self._advanced_open = open_state
        for widget in self._advanced_visibility:
            widget.set_visible(open_state)
        if hasattr(self, "_advanced_button"):
            self._advanced_button.set_label(f"{self.text['advanced']}  {'▾' if open_state else '▸'}")
        if self._body_scroll is not None:
            lan = self._vars["mode"] == "lan"
            self._body_scroll.set_policy(
                self.Gtk.PolicyType.NEVER,
                self.Gtk.PolicyType.AUTOMATIC if open_state or not lan else self.Gtk.PolicyType.NEVER,
            )
        self._place()
        if open_state:
            self.GLib.timeout_add(50, self._scroll_advanced_into_view)

    def _scroll_advanced_into_view(self) -> bool:
        """Reveal the newly opened technical rows without covering actions."""
        if self._body_scroll is None or not self._advanced_open:
            return False
        adjustment = self._body_scroll.get_vadjustment()
        maximum = max(adjustment.get_lower(), adjustment.get_upper() - adjustment.get_page_size())
        adjustment.set_value(maximum)
        return False

    def _update_ntfy_sensitivity(self, *_args: Any) -> None:
        enabled = bool(getattr(self, "_check_ntfy_enabled", None) and self._check_ntfy_enabled.get_active())
        clear_token = bool(getattr(self, "_check_ntfy_clear_token", None) and self._check_ntfy_clear_token.get_active())
        for widget in self._ntfy_config_widgets:
            widget.set_sensitive(enabled)
        self._entries["ntfy_token"].set_sensitive(enabled and not clear_token)

    def _update_ha_mqtt_sensitivity(self, *_args: Any) -> None:
        enabled = bool(getattr(self, "_check_ha_mqtt_enabled", None) and self._check_ha_mqtt_enabled.get_active())
        clear_password = bool(
            getattr(self, "_check_ha_mqtt_clear_password", None) and self._check_ha_mqtt_clear_password.get_active()
        )
        for widget in self._ha_mqtt_config_widgets:
            widget.set_sensitive(enabled)
        self._entries["ha_mqtt_password"].set_sensitive(enabled and not clear_password)

    def _update_ha_energy_sensitivity(self, *_args: Any) -> None:
        enabled = bool(getattr(self, "_check_ha_energy_enabled", None) and self._check_ha_energy_enabled.get_active())
        clear_token = bool(
            getattr(self, "_check_ha_energy_clear_token", None) and self._check_ha_energy_clear_token.get_active()
        )
        for widget in self._ha_energy_config_widgets:
            widget.set_sensitive(enabled)
        self._entries["ha_energy_token"].set_sensitive(enabled and not clear_token)

    def _place(self) -> None:
        mode = self._vars.get("mode", "lan")
        height = (
            self.G.SETTINGS_HEIGHTS[2]
            if mode == "cloud"
            else self.G.SETTINGS_HEIGHTS[1]
            if self._advanced_open
            else self.G.SETTINGS_HEIGHTS[0]
        )
        # GTK's undecorated X11 surface includes a 1 px shadow on each side;
        # leave those pixels outside the 640 px settings-form contract.
        window_width = self.WIDTH - 2
        self.window.set_default_size(window_width, height)
        self.window.resize(window_width, height)
        self.window.set_size_request(window_width, height)
        if self.owner.window.get_window() is not None:
            ox, oy = self.owner.window.get_position()
            display = self.Gdk.Display.get_default()
            monitor = display.get_monitor_at_window(self.owner.window.get_window()) if display is not None else None
            monitor = monitor or (display.get_primary_monitor() if display is not None else None)
            monitor_geometry = monitor.get_geometry() if monitor is not None else self.Gdk.Rectangle()
            x = max(
                monitor_geometry.x + 20,
                min(ox + self.owner.WIDTH + 20, monitor_geometry.x + monitor_geometry.width - self.WIDTH - 20),
            )
            y = max(monitor_geometry.y + 20, min(oy, monitor_geometry.y + monitor_geometry.height - height - 20))
            move_window(self.window, x, y, wayland=self.owner._wayland_session)

    def _open_token_help(self) -> None:
        try:
            webbrowser.open(TOKEN_HELP_URL, new=2)
        except Exception as exc:
            LOGGER.warning("Cannot open token help URL: %s", exc)

    def _import_slicer_token(self) -> None:
        token = find_slicer_token()
        if not token:
            self._notice(
                self.text["notice_token_missing"],
                self.text["notice_token_missing_text"],
                "warning",
            )
            return
        self._entries["cloud_token"].set_text(token)
        self._vars["cloud_auth_mode"] = "slicer"
        self._combos["cloud_auth_mode"].set_active_id("slicer")
        self._select_mode("cloud")
        self._notice(
            self.text["notice_token_found"],
            self.text["notice_token_found_text"],
            "info",
        )

    def _notice(self, title: str, text: str, tone: str) -> None:
        dialog = self.Gtk.Window(type=self.Gtk.WindowType.TOPLEVEL)
        dialog.set_name("kobra-notice")
        dialog.get_style_context().add_class("kobra-window")
        dialog.set_decorated(False)
        dialog.set_resizable(False)
        dialog.set_modal(True)
        dialog.set_transient_for(self.window)
        self.owner._set_keep_above(dialog, True)
        dialog.set_default_size(*self.G.NOTICE_SIZE)
        surface = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=self.G.CONTROL_GAP)
        surface.get_style_context().add_class("kobra-panel")
        surface.set_margin_top(self.G.OUTER)
        surface.set_margin_bottom(self.G.OUTER)
        surface.set_margin_start(self.G.OUTER)
        surface.set_margin_end(self.G.OUTER)
        dialog.add(surface)
        heading = self.Gtk.Label(label=title, xalign=0)
        heading.get_style_context().add_class("kobra-section")
        heading.get_style_context().add_class(f"kobra-notice-{tone}")
        surface.pack_start(heading, False, False, self.G.NOTICE_PADDING)
        message = self.Gtk.Label(label=text, xalign=0)
        message.set_line_wrap(True)
        message.set_max_width_chars(58)
        message.get_style_context().add_class("kobra-muted")
        surface.pack_start(message, True, True, self.G.NOTICE_PADDING)
        button = self.Gtk.Button(label=self.text["close"])
        button.get_style_context().add_class("kobra-primary")
        button.connect("clicked", lambda *_args: dialog.destroy())
        surface.pack_end(button, False, False, self.G.NOTICE_PADDING)
        dialog.connect(
            "key-press-event", lambda _widget, event: dialog.destroy() if event.keyval == self.Gdk.KEY_Escape else False
        )
        dialog.show_all()
        if not self.owner._wayland_session:
            parent_x, parent_y = self.window.get_position()
            move_window(dialog, parent_x + 90, parent_y + 100, wayland=False)
        dialog.present()

    def _preview_alert_rules(self, *_args: Any) -> None:
        values = {key: button.get_active() for key, button in self._alert_checks.items()}
        values.update(
            alert_pause_minutes=int(self._combos["alert_pause_minutes"].get_active_id() or "10"),
            alert_stale_seconds=int(self._combos["alert_stale_seconds"].get_active_id() or "90"),
            alert_temperature_delta_c=float(self._combos["alert_temperature_delta_c"].get_active_id() or "10"),
            alert_temperature_minutes=int(self._combos["alert_temperature_minutes"].get_active_id() or "5"),
            alert_cooldown_minutes=int(self._combos["alert_cooldown_minutes"].get_active_id() or "30"),
        )
        enabled = self._check_notifications.get_active()
        if not enabled:
            values.update(
                notify_job_events=False,
                notify_long_pause=False,
                notify_stale_telemetry=False,
                notify_temperature_deviation=False,
            )
        try:
            low_spool = float(self._entries["spool_low_threshold_grams"].get_text().strip().replace(",", "."))
        except ValueError:
            self._notice(self.text["notice_check"], self.text["notice_numbers"], "warning")
            return
        policy = alert_policy(values)
        details = preview_alert_rules(policy, self.text, low_spool_grams=max(0.0, low_spool) if enabled else 0.0)
        self._notice(self.text["alert_preview_title"], "\n".join(f"• {line}" for line in details), "info")

    def _open_profile_overview(self, *_args: Any) -> None:
        overview = getattr(self.owner, "_fleet_overview", None)
        if overview is None:
            self._notice(self.text["profile_open_overview"], self.text["profile_saved"], "info")
            return
        overview.present()

    def _save_profile(self, *_args: Any) -> None:
        dialog = self.Gtk.Dialog(title=self.text["profile_name_prompt"], transient_for=self.window)
        dialog.add_button(self.text["cancel"], self.Gtk.ResponseType.CANCEL)
        dialog.add_button(self.text["profile_save"], self.Gtk.ResponseType.OK)
        entry = self.Gtk.Entry()
        entry.set_text(str(getattr(self.owner.args, "profile_name", "") or ""))
        entry.set_activates_default(True)
        dialog.set_default_response(self.Gtk.ResponseType.OK)
        dialog.get_content_area().pack_start(entry, True, True, self.G.NOTICE_PADDING)
        dialog.show_all()
        response = dialog.run()
        name = entry.get_text().strip()
        dialog.destroy()
        if response != self.Gtk.ResponseType.OK:
            return
        try:
            poll = int(self._entries["poll"].get_text().strip())
            opacity = float(self._entries["opacity"].get_text().strip())
            low_spool_threshold = float(self._entries["spool_low_threshold_grams"].get_text().strip().replace(",", "."))
        except ValueError:
            self._notice(self.text["notice_check"], self.text["notice_numbers"], "warning")
            return
        profile_only_keys = {
            "cloud_token",
            "ntfy_enabled",
            "ntfy_server_url",
            "ntfy_topic",
            "ntfy_token",
            "ntfy_include_job_name",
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
        values = {key: getattr(self.owner.args, key) for key in CONFIG_KEYS if key not in profile_only_keys}
        values.update(
            mode=self._vars["mode"],
            ip=self._entries["ip"].get_text().strip(),
            cloud_auth_mode=self._combos["cloud_auth_mode"].get_active_id() or "web",
            cloud_region=self._combos["cloud_region"].get_active_id() or "international",
            cloud_printer_name=self._entries["cloud_printer_name"].get_text().strip() or None,
            camera_url=str(getattr(self.owner.args, "camera_url", "")),
            poll=poll,
            opacity=opacity,
            geometry=self._entries["geometry"].get_text().strip() or "520x470+20+20",
            camera=self._check_camera.get_active() if self._vars["mode"] == "lan" else bool(self._vars["camera"]),
            cloud_camera=(
                self._check_camera.get_active() if self._vars["mode"] == "cloud" else bool(self._vars["cloud_camera"])
            ),
            camera_quality=self._combos["camera_quality"].get_active_id() or "high",
            fullscreen=self._check_fullscreen.get_active(),
            save_window_position=self._check_save_window_position.get_active(),
            notifications=self._check_notifications.get_active(),
            language=self._combos["language"].get_active_id() or "ru",
            log_level=self._combos["log_level"].get_active_id() or "INFO",
            history_retention_days=int(self._combos["history_retention_days"].get_active_id() or "180"),
            telemetry_retention_days=int(self._combos["telemetry_retention_days"].get_active_id() or "30"),
            telemetry_max_mb=int(self._combos["telemetry_max_mb"].get_active_id() or "32"),
            spool_low_threshold_grams=low_spool_threshold,
        )
        printer_id_text = self._entries["cloud_printer_id"].get_text().strip()
        try:
            values["cloud_printer_id"] = int(printer_id_text) if printer_id_text else None
            for key in (
                "notify_job_events",
                "notify_long_pause",
                "notify_stale_telemetry",
                "notify_temperature_deviation",
            ):
                values[key] = self._alert_checks[key].get_active()
            for key in (
                "alert_pause_minutes",
                "alert_stale_seconds",
                "alert_temperature_delta_c",
                "alert_temperature_minutes",
                "alert_cooldown_minutes",
            ):
                raw = self._combos[key].get_active_id()
                values[key] = float(raw) if key == "alert_temperature_delta_c" else int(raw)
            if values["mode"] == "cloud" and not values["cloud_printer_id"]:
                raise ValueError(self.text["profile_invalid"])
            token = self._entries["cloud_token"].get_text().strip()
            if values["mode"] == "cloud" and not token:
                self._notice(self.text["notice_token"], self.text["notice_token_required"], "warning")
                return
            profiles = load_saved_printer_profiles()
            updated = save_named_printer_profile(profiles, name, values)
            if values["mode"] == "cloud" and token:
                stored_settings = load_settings()
                stored_settings["cloud_token"] = token
                save_settings(stored_settings)
            save_saved_printer_profiles(updated)
        except (ValueError, OSError) as exc:
            self._notice(
                self.text["notice_check"],
                self.text["profile_error"].format(message=str(exc)),
                "warning",
            )
            return
        self._notice(self.text["profile_name_prompt"], self.text["profile_saved"], "info")

    def _save(self) -> None:
        mode = self._vars["mode"]
        ip = self._entries["ip"].get_text().strip()
        token = self._entries["cloud_token"].get_text().strip()
        try:
            poll = int(self._entries["poll"].get_text().strip())
            opacity = float(self._entries["opacity"].get_text().strip())
            spool_low_threshold_grams = float(
                self._entries["spool_low_threshold_grams"].get_text().strip().replace(",", ".")
            )
        except ValueError:
            self._notice(self.text["notice_check"], self.text["notice_numbers"], "warning")
            return
        if mode == "lan" and not ip:
            self._notice(self.text["notice_printer"], self.text["notice_ip"], "warning")
            return
        if mode == "cloud" and not token:
            self._notice(self.text["notice_token"], self.text["notice_token_required"], "warning")
            return
        if poll < 1 or not 0.25 <= opacity <= 1:
            self._notice(
                self.text["notice_check"],
                self.text["notice_range"],
                "warning",
            )
            return
        printer_id_text = self._entries["cloud_printer_id"].get_text().strip()
        try:
            printer_id = int(printer_id_text) if printer_id_text else None
        except ValueError:
            self._notice(
                self.text["notice_check"],
                self.text["notice_id"],
                "warning",
            )
            return
        values = {
            "mode": mode,
            "ip": ip,
            "cloud_token": token,
            "cloud_auth_mode": self._combos["cloud_auth_mode"].get_active_id() or "web",
            "cloud_region": self._combos["cloud_region"].get_active_id() or "international",
            "cloud_printer_id": printer_id,
            "cloud_printer_name": self._entries["cloud_printer_name"].get_text().strip() or None,
            "geometry": self._entries["geometry"].get_text().strip() or "520x470+20+20",
            "opacity": opacity,
            "poll": poll,
            "fullscreen": self._check_fullscreen.get_active(),
            "camera": self._check_camera.get_active() if mode == "lan" else bool(self._vars["camera"]),
            "cloud_camera": (self._check_camera.get_active() if mode == "cloud" else bool(self._vars["cloud_camera"])),
            "save_window_position": self._check_save_window_position.get_active(),
            "camera_quality": self._combos["camera_quality"].get_active_id() or "high",
            "camera_timelapse_interval_seconds": int(
                self._combos["camera_timelapse_interval_seconds"].get_active_id() or "10"
            ),
            "camera_timelapse_max_mb": int(self._combos["camera_timelapse_max_mb"].get_active_id() or "512"),
            "ntfy_enabled": self._check_ntfy_enabled.get_active(),
            "ntfy_server_url": self._entries["ntfy_server_url"].get_text().strip(),
            "ntfy_topic": self._entries["ntfy_topic"].get_text().strip(),
            "ntfy_token": (
                ""
                if self._check_ntfy_clear_token.get_active()
                else self._entries["ntfy_token"].get_text().strip() or str(getattr(self.owner.args, "ntfy_token", ""))
            ),
            "ntfy_include_job_name": self._check_ntfy_include_name.get_active(),
            "ha_mqtt_enabled": self._check_ha_mqtt_enabled.get_active(),
            "ha_mqtt_host": self._entries["ha_mqtt_host"].get_text().strip(),
            "ha_mqtt_port": self._entries["ha_mqtt_port"].get_text().strip(),
            "ha_mqtt_username": self._entries["ha_mqtt_username"].get_text().strip(),
            "ha_mqtt_password": (
                ""
                if self._check_ha_mqtt_clear_password.get_active()
                else self._entries["ha_mqtt_password"].get_text()
                or str(getattr(self.owner.args, "ha_mqtt_password", ""))
            ),
            "ha_mqtt_tls": self._check_ha_mqtt_tls.get_active(),
            "ha_energy_enabled": self._check_ha_energy_enabled.get_active(),
            "ha_energy_url": self._entries["ha_energy_url"].get_text().strip(),
            "ha_energy_entity_id": self._entries["ha_energy_entity_id"].get_text().strip(),
            "ha_energy_token": (
                ""
                if self._check_ha_energy_clear_token.get_active()
                else self._entries["ha_energy_token"].get_text().strip()
                or str(getattr(self.owner.args, "ha_energy_token", ""))
            ),
            "ha_energy_rate": self._entries["ha_energy_rate"].get_text().strip(),
            "ha_energy_currency": self._entries["ha_energy_currency"].get_text().strip(),
            "notifications": self._check_notifications.get_active(),
            "notify_job_events": self._alert_checks["notify_job_events"].get_active(),
            "notify_long_pause": self._alert_checks["notify_long_pause"].get_active(),
            "notify_stale_telemetry": self._alert_checks["notify_stale_telemetry"].get_active(),
            "notify_temperature_deviation": self._alert_checks["notify_temperature_deviation"].get_active(),
            "alert_pause_minutes": int(self._combos["alert_pause_minutes"].get_active_id() or "10"),
            "alert_stale_seconds": int(self._combos["alert_stale_seconds"].get_active_id() or "90"),
            "alert_temperature_delta_c": float(self._combos["alert_temperature_delta_c"].get_active_id() or "10"),
            "alert_temperature_minutes": int(self._combos["alert_temperature_minutes"].get_active_id() or "5"),
            "alert_cooldown_minutes": int(self._combos["alert_cooldown_minutes"].get_active_id() or "30"),
            "language": self._combos["language"].get_active_id() or "ru",
            "log_level": self._combos["log_level"].get_active_id() or "INFO",
            "history_retention_days": int(self._combos["history_retention_days"].get_active_id() or "180"),
            "telemetry_retention_days": int(self._combos["telemetry_retention_days"].get_active_id() or "30"),
            "telemetry_max_mb": int(self._combos["telemetry_max_mb"].get_active_id() or "32"),
            "spool_low_threshold_grams": spool_low_threshold_grams,
        }
        try:
            values = normalize_settings(values, strict=True)
        except ValueError as exc:
            self._notice(self.text["notice_check"], str(exc), "warning")
            return
        try:
            self.owner.apply_settings(values)
        except (OSError, ValueError) as exc:
            error_text = str(exc).lower()
            message = (
                self.text["ntfy_secret_error"]
                if "ntfy" in error_text
                else self.text["ha_mqtt_secret_error"]
                if "home assistant mqtt password" in error_text
                else self.text["ha_mqtt_dependency_error"]
                if "paho-mqtt" in error_text
                else self.text["ha_energy_secret_error"]
                if "home assistant energy token" in error_text
                else str(exc)
            )
            self._notice(self.text["notice_check"], message, "warning")
            return
        self.close()

    def close(self) -> bool:
        if self.owner.settings_window is self.window:
            self.owner.settings_window = None
            self.owner._set_keep_above(self.owner.window, True)
        self.window.destroy()
        return True

    def _delete_event(self, *_args: Any) -> bool:
        return self.close()


def _gradient_color_samples(
    colors: tuple[tuple[int, int, int], ...], samples_per_transition: int
) -> tuple[tuple[int, int, int], ...]:
    """Interpolate evenly spaced RGB stops into a raster-friendly smooth gradient."""
    if len(colors) < 2:
        return colors
    steps = max(1, samples_per_transition)
    samples = []
    for start, end in zip(colors, colors[1:]):
        for index in range(steps):
            fraction = index / steps
            samples.append(tuple(round(a + (b - a) * fraction) for a, b in zip(start, end)))
    samples.append(colors[-1])
    return tuple(samples)


class GtkOSD:
    """GTK3 frontend for the shared printer telemetry backend."""

    WIDTH = 520
    COMPACT_HEIGHT = OSD.COMPACT_HEIGHT
    CAMERA_HEIGHT = 780
    CAMERA_STALL_SECONDS = 3.0
    FEED_ACTIVITY_SECONDS = 10.0
    ACTIVITY_FRAME_MS = 90
    ACTIVITY_DASH_SPEED = 8.0
    ONE_SHOT_VISUAL_SECONDS = 0.72
    ACTIVE_VISUAL_PHASES = frozenset(
        {
            "printing",
            "paused",
            "finished",
            "failed",
            "cancelled",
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
            "drying",
            "feeding",
            "unfeeding",
            "nozzle_purging",
        }
    )
    ONE_SHOT_VISUAL_PHASES = frozenset({"finished", "failed", "cancelled"})
    THERMAL_ACTIVITY_THRESHOLD_C = 4.0
    LIVE_THERMAL_TRACKS = (
        ("live_nozzle", 300.0, ((1, "ACCENT", False), (2, "ACCENT", True))),
        ("live_bed", 120.0, ((3, "AMBER", False), (4, "AMBER", True))),
    )
    LIVE_PHASE_COLORS = {
        "printing": "GREEN",
        "finished": "GREEN",
        "paused": "AMBER",
        "cancelled": "AMBER",
        "failed": "RED",
        "feeding": "AMBER",
        "unfeeding": "AMBER",
        "nozzle_purging": "AMBER",
        "drying": "AMBER",
        "downloading": "ACCENT",
        "checking": "ACCENT",
        "preheating": "ACCENT",
        "slicing": "ACCENT",
        "bed_leveling": "ACCENT",
        "flow_calibration": "ACCENT",
        "preparing": "ACCENT",
        "heating": "ACCENT",
        "homing": "ACCENT",
        "calibrating": "ACCENT",
    }
    _instances = 0
    BG = OSD.BG
    PANEL = OSD.PANEL
    CARD = OSD.CARD
    TRACK = OSD.TRACK
    PROGRESS_FILL = OSD.PROGRESS_FILL
    BORDER = OSD.BORDER
    TEXT = OSD.TEXT
    MUTED = OSD.MUTED
    ACCENT = OSD.ACCENT
    ACCENT_LABEL = OSD.ACCENT_LABEL
    GREEN = OSD.GREEN
    AMBER = OSD.AMBER
    RED = OSD.RED
    PANEL_RADIUS = OSD.PANEL_RADIUS
    CARD_RADIUS = OSD.CARD_RADIUS
    PILL_RADIUS = OSD.PILL_RADIUS
    G = OSD.GRID

    def __init__(
        self,
        args: argparse.Namespace,
        *,
        history_path: Path | None = None,
        telemetry_path: Path | None = None,
        annotation_path: Path | None = None,
        attachment_dir: Path | None = None,
        timelapse_dir: Path | None = None,
        launcher_progress: Any = _AUTO_LAUNCHER_PROGRESS,
        start_hidden: bool = False,
        fleet_managed: bool = False,
    ):
        self.Gtk, self.Gdk, self.GdkPixbuf, self.GLib, self.Pango, self.PangoCairo = load_gtk_modules()
        self._icon_profile = desktop_icon_profile(getattr(args, "icon_model", "kobra-s1"))
        configure_desktop_identity(self.GLib, getattr(args, "icon_model", "kobra-s1"))
        self._xapp = load_xapp_module()
        self._unity_launcher = (
            UnityLauncherProgress.connect(self.GLib, self._icon_profile.application_id)
            if launcher_progress is _AUTO_LAUNCHER_PROGRESS
            else launcher_progress
        )
        self._taskbar_progress_value: int | None = None
        self.args = args
        self._ntfy_publisher = self._create_ntfy_publisher(args)
        self._ha_mqtt_publisher = self._create_home_assistant_mqtt_publisher(args)
        self._timelapse_directory = timelapse_dir
        self._fleet_managed = fleet_managed
        self._fleet_overview: Any = None
        self.language = args.language
        self.labels = UI_TEXT[self.language]
        self.palette = ThemePalette.builtin()
        self._apply_theme_palette(self.palette)
        self._desktop_theme = DesktopTheme(self.Gtk, self.GLib, self._apply_theme_palette)
        self._apply_theme_palette(self._desktop_theme.palette)
        self._install_css()
        display = self.Gdk.Display.get_default()
        self._wayland_session = is_wayland_session(display)
        self.window = self.Gtk.Window(type=self.Gtk.WindowType.TOPLEVEL)
        self.window.set_name("kobra-osd")
        self._window_icon_name = ""
        self.window.get_style_context().add_class("kobra-window")
        initial_title = getattr(args, "profile_name", "") or getattr(args, "ip", "")
        if getattr(args, "multi_printer", False) or getattr(args, "profile_saved", False):
            self.window.set_title(f"Anycubic OSD · {initial_title}")
        else:
            self.window.set_title("Anycubic OSD")
        self.window.set_decorated(False)
        self.window.set_resizable(False)
        self.window.set_app_paintable(True)
        self._set_keep_above(self.window, True)
        self.window.set_property("opacity", args.opacity)
        # Keep the OSD available in task lists on different desktop shells.
        self.window.set_type_hint(self.Gdk.WindowTypeHint.NORMAL)
        self.window.set_skip_taskbar_hint(False)
        self.window.set_skip_pager_hint(False)
        screen = self.Gdk.Screen.get_default()
        if screen is not None:
            visual = screen.get_rgba_visual()
            if visual is not None:
                self.window.set_visual(visual)
        self._session: PrinterSession | None = None
        self.settings_window: Any = None
        self.details_window: Any = None
        self.history_window: Any = None
        self.timeline_window: Any = None
        self.timelapse_window: Any = None
        self.spools_window: Any = None
        self._closing = False
        self._command_in_flight = False
        self._window_position_tracking = False
        self._window_position_save_source: int | None = None
        self._pending_window_position: tuple[int, int] | None = None
        self._updates: queue.Queue[Snapshot] = queue.Queue(maxsize=1)
        self._history_updates: queue.SimpleQueue[tuple[PrintRecord | None, dict[str, Any] | None]] = queue.SimpleQueue()
        self._energy_updates: queue.SimpleQueue[EnergyResult] = queue.SimpleQueue()
        self._energy_capture_sessions: set[str] = set()
        self._ha_energy_monitor = HomeAssistantEnergyMonitor(self._energy_updates)
        self._timeline_updates: queue.SimpleQueue[Any] = queue.SimpleQueue()
        self._notification_updates: queue.SimpleQueue[tuple[str, str, str]] = queue.SimpleQueue()
        self._alert_rule_engine = AlertRuleEngine()
        self._low_spool_last_fired: dict[str, float] = {}
        self._last_low_spool_check_at: float | None = None
        self._maintenance_notified: set[str] = set()
        self._last_maintenance_check_at: float | None = None
        self._drying_reminder_notified: set[str] = set()
        self._last_drying_reminder_check_at: float | None = None
        self._activity_animation_source: int | None = None
        self._visual_phase_signature: tuple[Any, ...] | None = None
        self._visual_phase_started_at = 0.0
        self._desktop_notifier = DesktopNotifier()
        self._history_lock = threading.Lock()
        self._service_history_revision: int | None = None
        self._last_notified_event: tuple[Any, ...] | None = None
        self._notification_connection_state: bool | None = None
        self._notification_ever_connected = False
        self._camera_frames: queue.Queue[bytes] = queue.Queue(maxsize=2)
        self._camera_pixbuf: Any = None
        self._camera_pixbuf_offset = (0, 0)
        self._camera_resolution: tuple[int, int] | None = None
        self._camera_frame_times: deque[float] = deque(maxlen=60)
        self._last_camera_badge_refresh = 0.0
        self._camera_visible = True
        self._last_snapshot_at: float | None = None
        self._eta_estimator = ProgressEtaEstimator()
        self._eta_display = EtaEstimate()
        self._live_samples: deque[
            tuple[float, float | None, float | None, float | None, float | None, float | None, str]
        ] = deque(maxlen=240)
        self._last_live_sample_at: float | None = None
        self.snapshot = Snapshot()
        self._set_printer_icon(self.snapshot)
        self._window_requested_height = self.CAMERA_HEIGHT if args.camera else self.COMPACT_HEIGHT
        self._area_height = self._display_layout()[-1]
        self._viewport_height = 0
        self.history_store = PrintHistoryStore(
            path=history_path, retention_days=getattr(args, "history_retention_days", 180)
        )
        self.telemetry_store = TelemetryTimelineStore(
            path=telemetry_path
            or (
                history_path.parent / "telemetry-timeline.sqlite3"
                if history_path is not None
                else default_timeline_path()
            ),
            retention_days=getattr(args, "telemetry_retention_days", 30),
            max_mb=getattr(args, "telemetry_max_mb", 32),
        )
        self.annotation_store = PrintAnnotationStore(
            self._printer_storage_scope(),
            path=annotation_path
            or (
                history_path.parent / "print-annotations.sqlite3"
                if history_path is not None
                else annotation_database_path()
            ),
            photos_dir=attachment_dir
            or (history_path.parent / "print-attachments" if history_path is not None else attachment_root()),
        )
        self.annotation_store.prune(record.record_id for record in self.history_store.records)
        self.history_tracker = PrintHistoryTracker(
            assignment_provider=lambda: spool_assignment_snapshot(printer_key=printer_storage_scope(self.args)),
            checkpoint=self.history_store.active_session_checkpoint(),
        )
        self.timelapse_manager = None
        if getattr(args, "mode", "lan") == "lan" and bool(getattr(args, "camera", False)):
            try:
                self.timelapse_manager = TimelapseManager(
                    timelapse_dir,
                    interval_seconds=int(getattr(args, "camera_timelapse_interval_seconds", 10)),
                    max_mb=int(getattr(args, "camera_timelapse_max_mb", 512)),
                )
            except OSError as exc:
                LOGGER.warning("Cannot initialize local timelapse storage (%s)", type(exc).__name__)
        self.timeline_tracker = TelemetryTimelineTracker()
        self.print_session_recorder = PrintSessionRecorder(self.history_tracker, self.timeline_tracker)
        self.area = self.Gtk.DrawingArea()
        self.area.set_size_request(self.WIDTH, self._area_height)
        self.area.set_can_focus(True)
        self._area_tooltip = ""
        self._set_area_tooltip(
            f"{self.labels['details_hint']} · {self.labels['history_hint']} · {self.labels['controls_hint']}"
        )
        self.area.add_events(
            self.Gdk.EventMask.BUTTON_PRESS_MASK
            | self.Gdk.EventMask.POINTER_MOTION_MASK
            | self.Gdk.EventMask.KEY_PRESS_MASK
        )
        self.area.connect("draw", self._draw)
        self.area.connect("button-press-event", self._button_press)
        self.area.connect("motion-notify-event", self._motion)
        self.area.connect("key-press-event", self._key_press)
        self.area.get_accessible().set_name(self.labels["dashboard_accessible"])
        self.canvas = self.Gtk.Overlay()
        self.canvas.set_name("kobra-main-canvas")
        self.canvas.add(self.area)
        self.accessible_layer = self.Gtk.Fixed()
        self.canvas.add_overlay(self.accessible_layer)
        self._accessible_controls: dict[str, Any] = {}
        self._inline_mode: str | None = None
        self._inline_confirmation: tuple[str, dict[str, Any]] | None = None
        self._inline_status_message = ""
        self._inline_status_color = "MUTED"
        self._inline_row_signature: tuple[Any, ...] | None = None
        self._inline_temp_value: Any = None
        self._create_accessible_controls()
        self.content_scroll = self.Gtk.ScrolledWindow()
        self.content_scroll.set_name("kobra-main-scroll")
        self.content_scroll.get_style_context().add_class("kobra-main-scroll")
        self.content_scroll.set_policy(self.Gtk.PolicyType.NEVER, self.Gtk.PolicyType.AUTOMATIC)
        self.content_scroll.set_shadow_type(self.Gtk.ShadowType.NONE)
        self.content_scroll.set_overlay_scrolling(True)
        self.content_scroll.set_propagate_natural_height(False)
        self.content_scroll.add(self.canvas)
        self.window.add(self.content_scroll)
        self.window.connect("delete-event", lambda *_args: self.close())
        self.window.connect("configure-event", self._on_window_configure)
        self.window.add_events(self.Gdk.EventMask.BUTTON_PRESS_MASK)
        self.window.connect("button-press-event", self._header_drag_press)
        self.window.connect("key-press-event", self._key_press)
        self._apply_window_geometry()
        self.window.show_all()
        if start_hidden:
            self.window.hide()
        self.GLib.timeout_add(700, self._enable_window_position_tracking)
        self._update_accessible_summary()
        self._position_accessible_controls()
        self.area.grab_focus()
        self._install_timers()
        self._start_workers()
        self._check_low_spool_notifications(force=True)
        GtkOSD._instances += 1

    def _install_css(self) -> None:
        provider = self.Gtk.CssProvider()
        provider.load_from_data(gtk_css_for_palette(self.palette).encode("utf-8"))
        self._css_provider = provider
        screen = self.Gdk.Screen.get_default()
        if screen is not None:
            self.Gtk.StyleContext.add_provider_for_screen(
                screen, provider, self.Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION
            )

    def _set_printer_icon(self, snapshot: Snapshot) -> None:
        icon_name = printer_icon_name(snapshot, fallback=self._icon_profile.icon_name)
        if icon_name == self._window_icon_name:
            return
        icon_file = f"{icon_name}.svg"
        icon_paths = (
            Path(__file__).resolve().parent / "icons" / icon_file,
            Path(sys.prefix) / "share" / "icons" / "hicolor" / "scalable" / "apps" / icon_file,
        )
        pixbuf = None
        for path in icon_paths:
            if not path.is_file():
                continue
            try:
                pixbuf = self.GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), 128, 128, True)
            except Exception as exc:  # noqa: BLE001 - custom icons must not prevent startup
                LOGGER.debug("Cannot load printer icon %s: %s", icon_name, type(exc).__name__)
            if pixbuf is not None:
                break
        if pixbuf is not None:
            self.window.set_icon(pixbuf)
        else:
            self.window.set_icon_name(icon_name)
        self._window_icon_name = icon_name

    def _apply_theme_palette(self, palette: ThemePalette) -> None:
        self.palette = palette
        OSD.apply_palette(palette)
        for name in (
            "BG",
            "PANEL",
            "CARD",
            "TRACK",
            "PROGRESS_FILL",
            "BORDER",
            "TEXT",
            "MUTED",
            "ACCENT",
            "ACCENT_LABEL",
            "GREEN",
            "AMBER",
            "RED",
            "PANEL_RADIUS",
            "CARD_RADIUS",
            "PILL_RADIUS",
        ):
            setattr(self, name, getattr(palette, name, getattr(OSD, name)))
        self.PROGRESS_TEXT = palette.PROGRESS_TEXT
        provider = getattr(self, "_css_provider", None)
        if provider is not None:
            provider.load_from_data(gtk_css_for_palette(palette).encode("utf-8"))
        gtk = getattr(self, "Gtk", None)
        if gtk is not None and hasattr(gtk.Window, "list_toplevels"):
            for window in gtk.Window.list_toplevels():
                try:
                    window.queue_draw()
                except (AttributeError, RuntimeError):
                    continue
        LOGGER.debug(
            "Applied desktop color scheme (%s, theme=%s, dark=%s)",
            palette.source,
            palette.theme_name or "unspecified",
            palette.dark,
        )

    def _install_timers(self) -> None:
        # Refresh the bounded camera queue often enough for the 30 FPS profile.
        self.GLib.timeout_add(33 if self.args.camera else 100, self._drain_updates)
        self.GLib.timeout_add(1000, self._tick_draw)
        self.GLib.timeout_add(1500, self._keep_on_top)

    def _clock(self) -> float:
        """Use one clock for freshness and motion; demos override it locally."""
        return time.monotonic()

    def _snapshot_is_fresh(self, now: float | None = None) -> bool:
        received_at = getattr(self, "_last_snapshot_at", None)
        if received_at is None or not getattr(getattr(self, "snapshot", None), "connected", False):
            return False
        try:
            poll_interval = float(getattr(self.args, "poll", 5))
        except (AttributeError, TypeError, ValueError):
            poll_interval = 5.0
        stale_after = max(10.0, poll_interval * 2)
        current_time = self._clock() if now is None else now
        return current_time - received_at <= stale_after

    def _activity_snapshot_is_terminal(self) -> bool:
        snapshot = getattr(self, "snapshot", None)
        if snapshot is None:
            return True
        return bool(
            getattr(snapshot, "connected", True) is False
            or getattr(snapshot, "phase", "") in {"paused", "finished", "cancelled", "failed"}
            or getattr(snapshot, "status", "")
            in {"Нет связи", "Связь потеряна", "Офлайн", "Пауза", "Завершено", "Отменено", "Ошибка"}
            or getattr(snapshot, "error_message", "")
            or getattr(snapshot, "error_code", None) is not None
            or getattr(snapshot, "error", "")
        )

    def _snapshot_allows_feed_activity(self, activity_phase: str) -> bool:
        if not self._activity_snapshot_is_terminal():
            return True
        snapshot = getattr(self, "snapshot", None)
        status = str(getattr(snapshot, "status", "") or "")
        phase = str(getattr(snapshot, "phase", "") or "")
        finished = phase == "finished" or (
            phase not in {"paused", "cancelled", "failed"}
            and status in {"Завершено", "Finished", "Completed", "Complete"}
        )
        cancelled_or_failed = phase in {"cancelled", "failed"} or status in {
            "Отменено",
            "Cancelled",
            "Canceled",
            "Ошибка",
            "Error",
        }
        has_error = bool(
            getattr(snapshot, "error_message", "")
            or getattr(snapshot, "error_code", None) is not None
            or getattr(snapshot, "error", "")
        )
        # A fresh ACE Retract may outlast the print's finished report. No other
        # terminal state keeps filament activity visible.
        return bool(
            activity_phase == "unfeeding"
            and finished
            and not cancelled_or_failed
            and not has_error
            and getattr(snapshot, "connected", True) is not False
        )

    def _fresh_feed_event_phase(self, now: float | None = None) -> str:
        snapshot = getattr(self, "snapshot", None)
        event = getattr(snapshot, "last_event", None)
        current_time = self._clock() if now is None else now
        if (
            event is None
            or event.received_at <= 0
            or current_time - event.received_at > self.FEED_ACTIVITY_SECONDS
            or event.kind not in {"print", "multiColorBox", "extfilbox"}
        ):
            return ""
        if event.phase not in {"feeding", "unfeeding", "nozzle_purging"}:
            return ""
        return event.phase if self._snapshot_allows_feed_activity(event.phase) else ""

    def _animations_enabled(self) -> bool:
        gtk = getattr(self, "Gtk", None)
        if gtk is None:
            return True
        try:
            settings = gtk.Settings.get_default()
            return True if settings is None else bool(settings.get_property("gtk-enable-animations"))
        except (AttributeError, TypeError, RuntimeError):
            return True

    def _fresh_visual_phase(self) -> str:
        if not self._snapshot_is_fresh():
            return ""
        event_phase = self._fresh_feed_event_phase()
        if event_phase:
            return event_phase
        snapshot = self.snapshot
        phase = str(getattr(self.snapshot, "phase", "") or "")
        status = str(getattr(snapshot, "status", "") or "").strip().lower()
        has_error = bool(
            getattr(snapshot, "error_message", "")
            or getattr(snapshot, "error_code", None) is not None
            or getattr(snapshot, "error", "")
            or status in {"ошибка", "ошибка печати", "error", "failed", "failure"}
        )
        if has_error:
            return "failed"
        if phase in self.ACTIVE_VISUAL_PHASES:
            return phase
        return {
            "печать": "printing",
            "printing": "printing",
            "пауза": "paused",
            "paused": "paused",
            "завершено": "finished",
            "finished": "finished",
            "completed": "finished",
            "complete": "finished",
            "отменено": "cancelled",
            "cancelled": "cancelled",
            "canceled": "cancelled",
            "stopped": "cancelled",
        }.get(status, "")

    def _visual_phase_elapsed(self, phase: str, now: float | None = None) -> float:
        snapshot = getattr(self, "snapshot", None)
        signature = (
            phase,
            getattr(snapshot, "status", ""),
            getattr(snapshot, "job", ""),
            getattr(snapshot, "task_id", ""),
            getattr(snapshot, "error_code", None),
            getattr(snapshot, "error_message", ""),
        )
        current_time = self._clock() if now is None else now
        if signature != getattr(self, "_visual_phase_signature", None):
            self._visual_phase_signature = signature
            self._visual_phase_started_at = current_time
        return max(0.0, current_time - getattr(self, "_visual_phase_started_at", current_time))

    def _thermal_activity_directions(self) -> dict[str, str]:
        if not self._snapshot_is_fresh() or self._activity_snapshot_is_terminal():
            return {}
        directions = {}
        for name, actual_raw, target_raw in (
            ("nozzle", self.snapshot.nozzle, self.snapshot.nozzle_target),
            ("bed", self.snapshot.bed, self.snapshot.bed_target),
        ):
            actual = self._chart_number(actual_raw)
            target = self._chart_number(target_raw)
            if actual is None or target is None:
                continue
            if target > 0 and actual < target - self.THERMAL_ACTIVITY_THRESHOLD_C:
                directions[name] = "heating"
            elif actual > max(35.0, target + self.THERMAL_ACTIVITY_THRESHOLD_C):
                directions[name] = "cooling"
        return directions

    def _activity_animation_required(self) -> bool:
        if not self._animations_enabled():
            return False
        visual_phase = self._fresh_visual_phase()
        if visual_phase:
            if visual_phase not in self.ONE_SHOT_VISUAL_PHASES:
                return True
            return self._visual_phase_elapsed(visual_phase) < self.ONE_SHOT_VISUAL_SECONDS
        if self._thermal_activity_directions():
            return True
        if self._ace_activity_markers():
            return True
        if self._fresh_feed_event_phase() == "nozzle_purging":
            return True
        if not self._snapshot_is_fresh():
            return False
        return any(
            getattr(getattr(box, "drying", None), "state", "") == "drying"
            for box in (getattr(self.snapshot, "ace_details", ()) or ())
        )

    def _sync_activity_animation(self) -> None:
        if self._activity_animation_source is None and self._activity_animation_required():
            self._activity_animation_source = self.GLib.timeout_add(self.ACTIVITY_FRAME_MS, self._animate_activity)

    def _animate_activity(self) -> bool:
        if self._closing:
            self._activity_animation_source = None
            return False
        if not self._activity_animation_required():
            # One-shot terminal icons settle into a complete static symbol.
            self.area.queue_draw()
            self._activity_animation_source = None
            return False
        self.area.queue_draw()
        return True

    def _draw_phase_activity_icon(self, cr: Any, x: float, y: float, phase: str) -> None:
        """Draw one phase-specific animation in the live status pill."""
        center_x, center_y = x, y
        enabled = self._animations_enabled()
        elapsed = self._visual_phase_elapsed(phase)
        cycle = self._clock() if enabled else 0.0
        color = self.GREEN if phase in {"printing", "finished"} else self.AMBER
        if phase == "failed":
            color = self.RED
        elif phase in {"downloading", "checking", "slicing", "preparing", "heating", "preheating", "drying"}:
            color = self.ACCENT if phase not in {"heating", "preheating", "drying"} else self.AMBER
        elif phase in {"bed_leveling", "flow_calibration", "calibrating", "homing"}:
            color = self.AMBER

        if phase in {"heating", "preheating", "drying"}:
            self._draw_thermal_activity_icon(cr, center_x, center_y, "heating")
            return

        cr.save()
        self._set_source(cr, color)
        cr.set_line_width(1.25)

        if phase == "printing":
            position = (cycle * 7.0) % 10.0 - 5.0
            cr.new_path()
            cr.move_to(center_x - 5, center_y + 4)
            cr.line_to(center_x + 5, center_y + 4)
            cr.move_to(center_x - 4, center_y - 4)
            cr.line_to(center_x + 4, center_y - 4)
            cr.move_to(center_x + position, center_y - 3.5)
            cr.line_to(center_x + position, center_y + 2.5)
            cr.stroke()
            cr.arc(center_x + position, center_y + 3.2, 0.9, 0, math.tau)
            cr.fill()
        elif phase == "paused":
            pulse = 0.3 + 0.7 * (0.5 + 0.5 * math.sin(cycle * math.tau / 1.8)) if enabled else 1.0
            red, green, blue, _alpha = self._hex_rgba(color)
            cr.set_source_rgba(red, green, blue, pulse)
            for offset in (-2.2, 2.2):
                self._rounded_path(cr, center_x + offset - 1.1, center_y - 4.5, 2.2, 9, 1)
                cr.fill()
        elif phase in {"finished", "failed"}:
            progress = min(1.0, elapsed / self.ONE_SHOT_VISUAL_SECONDS) if enabled else 1.0
            if phase == "finished":
                first = min(1.0, progress / 0.38)
                second = max(0.0, min(1.0, (progress - 0.38) / 0.62))
                cr.new_path()
                cr.move_to(center_x - 4.5, center_y)
                cr.line_to(center_x - 4.5 + first * 3.0, center_y + first * 3.0)
                if second > 0:
                    cr.move_to(center_x - 1.5, center_y + 3)
                    cr.line_to(center_x - 1.5 + second * 6.5, center_y + 3 - second * 7.0)
                cr.stroke()
            else:
                first = min(1.0, progress / 0.5)
                second = max(0.0, min(1.0, (progress - 0.5) / 0.5))
                cr.new_path()
                cr.move_to(center_x - 3.5, center_y - 3.5)
                cr.line_to(center_x - 3.5 + first * 7.0, center_y - 3.5 + first * 7.0)
                if second > 0:
                    cr.move_to(center_x + 3.5, center_y - 3.5)
                    cr.line_to(center_x + 3.5 - second * 7.0, center_y - 3.5 + second * 7.0)
                cr.stroke()
        elif phase == "cancelled":
            progress = min(1.0, elapsed / self.ONE_SHOT_VISUAL_SECONDS) if enabled else 1.0
            cr.arc(center_x, center_y, 4.5, 0, math.tau)
            cr.stroke()
            cr.new_path()
            cr.move_to(center_x - 3.5, center_y + 3.5)
            cr.line_to(center_x - 3.5 + 7.0 * progress, center_y + 3.5 - 7.0 * progress)
            cr.stroke()
        elif phase == "downloading":
            position = (cycle * 8.0) % 8.0 - 4.0
            cr.new_path()
            cr.move_to(center_x - 4.5, center_y - 3.5)
            cr.line_to(center_x + 4.5, center_y - 3.5)
            cr.move_to(center_x, center_y - 2)
            cr.line_to(center_x, center_y + 4)
            cr.move_to(center_x - 2.2, center_y + 1.5)
            cr.line_to(center_x, center_y + 4)
            cr.line_to(center_x + 2.2, center_y + 1.5)
            cr.stroke()
            cr.arc(center_x + position, center_y - 3.5, 0.8, 0, math.tau)
            cr.fill()
        elif phase == "checking":
            sweep = math.sin(cycle * math.tau / 1.4) * 2.0 if enabled else 0.0
            cr.arc(center_x - 1, center_y - 1, 3.4, 0, math.tau)
            cr.move_to(center_x + 1.5, center_y + 1.5)
            cr.line_to(center_x + 5, center_y + 5)
            cr.stroke()
            cr.new_path()
            cr.move_to(center_x - 3.5, center_y + sweep)
            cr.line_to(center_x + 2, center_y + sweep)
            cr.stroke()
            cr.arc(center_x - 1 + sweep, center_y - 1, 0.9, 0, math.tau)
            cr.fill()
        elif phase == "slicing":
            scan = math.sin(cycle * math.tau / 1.6) * 3.0 if enabled else 0.0
            for index in range(3):
                row_y = center_y - 3 + index * 3
                cr.move_to(center_x - 4, row_y)
                cr.line_to(center_x + 4, row_y)
            cr.stroke()
            cr.new_path()
            cr.move_to(center_x + scan, center_y - 4.5)
            cr.line_to(center_x + scan, center_y + 4.5)
            cr.stroke()
        elif phase == "bed_leveling":
            scan = (cycle * 5.0) % 8.0 - 4.0 if enabled else 0.0
            cr.rectangle(center_x - 4.5, center_y - 4.5, 9, 9)
            for offset in (-1.5, 1.5):
                cr.move_to(center_x + offset, center_y - 4.5)
                cr.line_to(center_x + offset, center_y + 4.5)
                cr.move_to(center_x - 4.5, center_y + offset)
                cr.line_to(center_x + 4.5, center_y + offset)
            cr.stroke()
            cr.new_path()
            cr.move_to(center_x - 4.5, center_y + scan)
            cr.line_to(center_x + 4.5, center_y + scan)
            cr.stroke()
        elif phase == "flow_calibration":
            position = math.sin(cycle * math.tau / 1.2) * 4.0 if enabled else 0.0
            cr.move_to(center_x - 5, center_y)
            cr.line_to(center_x + 5, center_y)
            cr.move_to(center_x, center_y - 4.5)
            cr.line_to(center_x, center_y + 4.5)
            cr.stroke()
            cr.arc(center_x + position, center_y, 1.5, 0, math.tau)
            cr.fill()
        elif phase == "preparing":
            for index in range(3):
                pulse = 0.5 + 0.5 * math.sin(cycle * math.tau / 1.2 - index * 0.8) if enabled else 0.5
                cr.arc(center_x + (index - 1) * 4, center_y, 0.8 + pulse, 0, math.tau)
                cr.fill()
        elif phase == "homing":
            position = (cycle * 5.0) % 4.0 if enabled else 2.0
            left = center_x - 4.5 + position
            right = center_x + 4.5 - position
            cr.move_to(left, center_y)
            cr.line_to(center_x - 1.5, center_y)
            cr.line_to(center_x - 3, center_y - 1.5)
            cr.move_to(center_x - 1.5, center_y)
            cr.line_to(center_x - 3, center_y + 1.5)
            cr.move_to(right, center_y)
            cr.line_to(center_x + 1.5, center_y)
            cr.line_to(center_x + 3, center_y - 1.5)
            cr.move_to(center_x + 1.5, center_y)
            cr.line_to(center_x + 3, center_y + 1.5)
            cr.stroke()
        elif phase == "calibrating":
            angle = cycle * math.tau / 2.4 if enabled else 0.0
            cr.arc(center_x, center_y, 4, 0, math.tau)
            cr.stroke()
            for index in range(4):
                spoke = angle + index * math.pi / 2
                cr.move_to(center_x + math.cos(spoke) * 1.5, center_y + math.sin(spoke) * 1.5)
                cr.line_to(center_x + math.cos(spoke) * 5, center_y + math.sin(spoke) * 5)
            cr.stroke()
        elif phase in {"feeding", "unfeeding"}:
            direction = -1 if phase == "feeding" else 1
            travel = (cycle * 6.0) % 6.0 if enabled else 3.0
            cr.move_to(center_x, center_y - direction * 4.5)
            cr.line_to(center_x, center_y + direction * 4.5)
            cr.move_to(center_x - 2.2, center_y + direction * 2.2)
            cr.line_to(center_x, center_y + direction * 4.5)
            cr.line_to(center_x + 2.2, center_y + direction * 2.2)
            cr.stroke()
            for offset in (0.0, 2.0, 4.0):
                position = (travel + offset) % 6.0
                particle_y = center_y + direction * (position - 3.0)
                cr.arc(center_x, particle_y, 0.8, 0, math.tau)
                cr.fill()
        elif phase == "nozzle_purging":
            pulse = (cycle * 1.4) % 5.0 if enabled else 2.5
            cr.new_path()
            cr.move_to(center_x - 4, center_y - 3.5)
            cr.line_to(center_x + 4, center_y - 3.5)
            cr.line_to(center_x + 2, center_y + 0.5)
            cr.line_to(center_x - 2, center_y + 0.5)
            cr.close_path()
            cr.stroke()
            cr.arc(center_x, center_y + 2.5, 0.7 + pulse * 0.24, 0, math.tau)
            cr.fill()
        else:
            angle = cycle * math.tau / 1.6
            cr.arc(center_x, center_y, 4.5, angle, angle + math.pi * 1.35)
            cr.stroke()

        cr.restore()

    def _draw_scaled_phase_activity_icon(self, cr: Any, x: float, y: float, phase: str, scale: float = 1.0) -> None:
        """Draw a phase mark at a readable scale without changing the status pill."""
        cr.save()
        cr.translate(x, y)
        cr.scale(scale, scale)
        self._draw_phase_activity_icon(cr, 0, 0, phase)
        cr.restore()

    def _draw_thermal_activity_icon(self, cr: Any, x: float, y: float, direction: str) -> None:
        """Show moving heat waves while a fresh heater target is changing."""
        active = self._animations_enabled()
        phase = self._clock() * math.tau / 1.8 if active else 0.0
        flow = -1 if direction == "heating" else 1
        color = self.AMBER if direction == "heating" else self.ACCENT
        cr.save()
        self._set_source(cr, color)
        cr.set_line_width(1.45)
        for column in range(3):
            base_x = x + (column - 1) * 4.0
            cr.new_path()
            cr.move_to(base_x, y - flow * 6)
            for step in range(1, 7):
                vertical = step * 2 * flow
                horizontal = math.sin(phase + column * 0.8 - step * 0.8) * 1.4
                cr.line_to(base_x + horizontal, y - flow * 6 + vertical)
            cr.stroke()
        cr.restore()

    def _draw_thermal_indicator(
        self,
        cr: Any,
        rect: Any,
        actual_raw: Any,
        target_raw: Any,
        heater: str,
        direction: str,
    ) -> None:
        actual = self._chart_number(actual_raw)
        target = self._chart_number(target_raw)
        if actual is None:
            return
        center_x = rect.right - 34
        center_y = rect.y + self.G.CARD_VALUE_TOP + 8
        color = self.AMBER if heater == "bed" else self.ACCENT
        if target is not None and target > 0:
            ratio = max(0.0, min(1.0, actual / target))
            cr.save()
            self._set_source(cr, self.BORDER)
            cr.set_line_width(1.2)
            self._rounded_path(cr, center_x - 3, center_y - 10, 6, 15, 3)
            cr.stroke()
            cr.arc(center_x, center_y + 6, 4, 0, math.tau)
            cr.stroke()
            if ratio > 0:
                self._set_source(cr, color)
                fill_height = 11 * ratio
                cr.rectangle(center_x - 1, center_y + 3 - fill_height, 2, fill_height)
                cr.fill()
                cr.arc(center_x, center_y + 6, 2.3, 0, math.tau)
                cr.fill()
            cr.restore()
        if direction:
            self._draw_thermal_activity_icon(cr, center_x + 16, center_y, direction)

    def _activity_dash_offset(self, phase: str, now: float | None = None) -> float:
        if not self._animations_enabled():
            return 0.0
        event = getattr(getattr(self, "snapshot", None), "last_event", None)
        started_at = event.received_at if event is not None else 0.0
        if phase == "flow_calibration":
            started_at = getattr(self, "_last_snapshot_at", None) or started_at
        current_time = self._clock() if now is None else now
        elapsed = max(0.0, current_time - started_at)
        speed = self.ACTIVITY_DASH_SPEED * (0.4 if phase == "flow_calibration" else 1.0)
        direction = -1 if phase == "unfeeding" else 1
        return (elapsed * speed * direction) % 5.0

    def _tick_draw(self) -> bool:
        if self._closing:
            return False
        if self.timelapse_manager is not None:
            self.timelapse_manager.tick()
        self._update_accessible_controls()
        self._eta_display = self._eta_estimator.estimate(
            self.snapshot,
            now=self._clock(),
            fresh=self._snapshot_is_fresh(),
            poll_interval=getattr(self.args, "poll", 15),
        )
        self._update_accessible_summary()
        self._sync_taskbar_progress()
        self._sync_display_size()
        self._sync_activity_animation()
        self.area.queue_draw()
        return True

    def _sync_taskbar_progress(self) -> None:
        """Publish fresh print progress through any available desktop adapter."""
        if self._xapp is None and self._unity_launcher is None:
            return

        desired: int | None = None
        snapshot = self.snapshot
        if snapshot.connected and self._last_snapshot_at is not None:
            stale_after = max(10.0, float(self.args.poll) * 2)
            if self._clock() - self._last_snapshot_at <= stale_after:
                phase = (snapshot.phase or "").strip().lower().replace("-", "_").replace(" ", "_")
                if not phase:
                    for raw_phase in (snapshot.raw_phase, snapshot.raw_status):
                        phase = (raw_phase or "").strip().lower().replace("-", "_").replace(" ", "_")
                        phase = {
                            "print": "printing",
                            "resuming": "printing",
                            "resumed": "printing",
                            "pause": "paused",
                            "pausing": "paused",
                        }.get(phase, phase)
                        if phase in {"printing", "paused"}:
                            break
                if phase in {"printing", "paused"}:
                    progress = progress_value(snapshot.progress)
                    if progress is not None:
                        desired = int(round(progress))

        if self._xapp is not None:
            # libxapp treats zero as a request to remove the progress indicator.
            applied = desired or 0
            if applied != self._taskbar_progress_value:
                try:
                    self._xapp.set_window_progress(self.window, applied)
                except Exception as exc:  # noqa: BLE001 - optional integration must not break the OSD
                    LOGGER.warning("Cannot update Cinnamon taskbar progress: %s", type(exc).__name__)
                    self._xapp = None
                    self._taskbar_progress_value = None
                else:
                    self._taskbar_progress_value = applied
        if self._unity_launcher is not None:
            self._unity_launcher.set_progress(desired, owner=self)

    def _workarea_height(self) -> int:
        display = self.Gdk.Display.get_default()
        if display is not None and hasattr(display, "get_monitor"):
            window_handle = self.window.get_window()
            monitor = display.get_monitor_at_window(window_handle) if window_handle is not None else None
            if monitor is None and display.get_n_monitors() > 0:
                monitor = display.get_monitor(0)
            if monitor is not None:
                return int(monitor.get_workarea().height)
        screen = self.Gdk.Screen.get_default()
        if screen is None:
            return self.Gtk.Window.get_default_size(self.window)[1] or self.CAMERA_HEIGHT
        monitor = screen.get_primary_monitor()
        window_handle = self.window.get_window()
        if window_handle is not None:
            monitor = screen.get_monitor_at_window(window_handle)
        if monitor < 0:
            return screen.get_height()
        try:
            workarea = screen.get_monitor_workarea(monitor)
        except AttributeError:
            workarea = screen.get_monitor_geometry(monitor)
        return int(workarea.height)

    def _create_accessible_controls(self) -> None:
        controls = (
            ("history", self.labels["history_hint"], self.G.HISTORY_HIT, self.open_history),
            ("settings", self.labels["settings_hint"], self.G.SETTINGS_HIT, self.open_settings),
            ("details", self.labels["details_hint"], self.G.STATUS, self.open_details),
            ("close", self.labels["close_hint"], self.G.CLOSE_HIT, self._request_close),
        )
        for key, label, rect, callback in controls:
            self._add_accessible_control(key, label, rect, callback)
        self._inline_action_box = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        self._inline_action_box.set_size_request(self.G.ACTIONS.width, self.G.ACTIONS.height)
        self.accessible_layer.put(self._inline_action_box, self.G.ACTIONS.x, self.G.ACTIONS.y)
        self._inline_card_buttons: dict[str, Any] = {}
        for key, label_key, rect, symbol, mode in (
            ("nozzle", "control_edit_nozzle", self.G.NOZZLE_EDIT_HIT, "±", "temperature:nozzle"),
            ("bed", "control_edit_bed", self.G.BED_EDIT_HIT, "±", "temperature:bed"),
            ("speed", "control_edit_speed", self.G.SPEED_EDIT_HIT, "▾", "speed"),
        ):
            button = self.Gtk.Button(label=symbol)
            button.set_name(f"kobra-inline-edit-{key}")
            button.get_style_context().add_class("kobra-card-action")
            button.set_tooltip_text(self.labels[label_key])
            button.get_accessible().set_name(self.labels[label_key])
            button.set_size_request(rect.width, rect.height)
            button.connect("clicked", self._open_inline_editor, mode)
            self.accessible_layer.put(button, rect.x, rect.y)
            self._inline_card_buttons[key] = button
        camera_rect = GridRect(self.G.CONTENT_X, self.G.CAMERA_HINT_Y, 200, 20)
        self._camera_accessible_button = self._add_accessible_control(
            "camera", self.labels["camera_hide"], camera_rect, lambda *_args: self._toggle_camera_visibility()
        )
        self._timelapse_accessible_button = self._add_accessible_control(
            "timelapse",
            self.labels["timelapse_button_idle"],
            GridRect(self.G.CONTENT_X + 210, self.G.CAMERA_HINT_Y, 175, 20),
            lambda *_args: self._toggle_timelapse(),
        )
        self._timelapse_files_accessible_button = self._add_accessible_control(
            "timelapse-files",
            self.labels["timelapse_library_title"],
            GridRect(self.G.CONTENT_X + 390, self.G.CAMERA_HINT_Y, 90, 20),
            lambda *_args: self.open_timelapse_library(),
        )
        self._accessible_focus_order = [
            self._accessible_controls[key] for key in ("history", "settings", "details", "close")
        ]
        self._accessible_focus_order.extend(self._inline_card_buttons.values())
        self._accessible_focus_order.extend(
            (self._camera_accessible_button, self._timelapse_accessible_button, self._timelapse_files_accessible_button)
        )
        self._update_accessible_controls()

    def _add_accessible_control(self, key: str, label: str, rect: GridRect, callback: Callable[..., Any]) -> Any:
        button = self.Gtk.Button()
        button.set_name(f"kobra-accessible-{key}")
        button.get_style_context().add_class("kobra-accessible-hit")
        button.set_relief(self.Gtk.ReliefStyle.NONE)
        button.set_tooltip_text(label)
        button.get_accessible().set_name(label)
        button.set_size_request(rect.width, rect.height)
        button.connect("clicked", callback)
        self.accessible_layer.put(button, rect.x, rect.y)
        self._accessible_controls[key] = button
        return button

    def _position_accessible_controls(self) -> None:
        ace, _panel, _camera, camera_hint_y, _height = self._display_layout()
        self.accessible_layer.set_size_request(self.WIDTH, self._area_height)
        for key, rect in (
            ("history", self.G.HISTORY_HIT),
            ("settings", self.G.SETTINGS_HIT),
            ("details", self.G.STATUS),
            ("close", self.G.CLOSE_HIT),
            ("camera", GridRect(self.G.CONTENT_X, camera_hint_y, 200, 20)),
            ("timelapse", GridRect(self.G.CONTENT_X + 210, camera_hint_y, 175, 20)),
            ("timelapse-files", GridRect(self.G.CONTENT_X + 390, camera_hint_y, 90, 20)),
        ):
            button = self._accessible_controls[key]
            button.set_size_request(rect.width, rect.height)
            self.accessible_layer.move(button, rect.x, rect.y)
        actions, _status = self._inline_control_rects(ace)
        self._inline_action_box.set_size_request(actions.width, actions.height)
        self.accessible_layer.move(self._inline_action_box, actions.x, actions.y)
        for key, rect in (
            ("nozzle", self.G.NOZZLE_EDIT_HIT),
            ("bed", self.G.BED_EDIT_HIT),
            ("speed", self.G.SPEED_EDIT_HIT),
        ):
            button = self._inline_card_buttons[key]
            button.set_size_request(rect.width, rect.height)
            self.accessible_layer.move(button, rect.x, rect.y)

    def _update_accessible_controls(self) -> None:
        for key, label_key in (
            ("history", "history_hint"),
            ("settings", "settings_hint"),
            ("details", "details_hint"),
            ("close", "close_hint"),
        ):
            button = self._accessible_controls[key]
            label = self.labels["hide_osd_hint"] if key == "close" and self._fleet_managed else self.labels[label_key]
            button.set_tooltip_text(label)
            button.get_accessible().set_name(label)
        connection_available = self._can_send_printer_command()
        speed_available = (
            connection_available and self._control_print_state(self.snapshot) == "printing" and self._task_id_known()
        )
        for key, label_key in (
            ("nozzle", "control_edit_nozzle"),
            ("bed", "control_edit_bed"),
            ("speed", "control_edit_speed"),
        ):
            button = self._inline_card_buttons[key]
            label = self.labels[label_key]
            button.set_tooltip_text(
                label
                if (speed_available if key == "speed" else connection_available)
                else self._control_unavailable_message()
            )
            button.get_accessible().set_name(label)
            button.set_sensitive(speed_available if key == "speed" else connection_available)
        self._refresh_inline_action_row()
        camera_label = self.labels["camera_hide" if self._camera_visible else "camera_show"]
        self._camera_accessible_button.set_tooltip_text(camera_label)
        self._camera_accessible_button.get_accessible().set_name(camera_label)
        camera_visible = bool(self.args.camera)
        self._camera_accessible_button.set_no_show_all(not camera_visible)
        self._camera_accessible_button.set_visible(camera_visible)
        manager = self.timelapse_manager
        timelapse_available = bool(
            manager is not None and getattr(self.args, "mode", "lan") == "lan" and getattr(self.args, "camera", False)
        )
        status = manager.status() if timelapse_available and manager is not None else None
        label = self._timelapse_label(status) if status is not None else self.labels["timelapse_button_idle"]
        for button, accessible_label in (
            (self._timelapse_accessible_button, label),
            (self._timelapse_files_accessible_button, self.labels["timelapse_library_title"]),
        ):
            button.set_tooltip_text(accessible_label)
            button.get_accessible().set_name(accessible_label)
            button.set_no_show_all(not timelapse_available)
            button.set_visible(timelapse_available)
        dynamic_buttons = list(self._inline_action_box.get_children())
        self._accessible_focus_order = [
            *dynamic_buttons,
            *self._inline_card_buttons.values(),
            *[self._accessible_controls[key] for key in ("history", "settings", "details", "close")],
            *(
                [
                    self._camera_accessible_button,
                    self._timelapse_accessible_button,
                    self._timelapse_files_accessible_button,
                ]
                if timelapse_available or camera_visible
                else []
            ),
        ]

    def _inline_control_rects(self, ace: GridRect | None = None) -> tuple[GridRect, GridRect]:
        if ace is None:
            ace = self._display_layout()[0]
        action_y = max(self.G.ACTIONS.y, ace.bottom + self.G.CARD_GAP)
        actions = GridRect(self.G.ACTIONS.x, action_y, self.G.ACTIONS.width, self.G.ACTIONS.height)
        status = GridRect(
            self.G.ACTION_STATUS.x,
            action_y + (self.G.ACTION_STATUS.y - self.G.ACTIONS.y),
            self.G.ACTION_STATUS.width,
            self.G.ACTION_STATUS.height,
        )
        return actions, status

    @staticmethod
    def _control_print_state(snapshot: Any) -> str:
        """Return only a printer state that is explicit enough to gate commands."""

        def normalize(value: Any) -> str:
            return str(value or "").strip().lower().replace("-", "_").replace(" ", "_")

        phase_values = tuple(normalize(getattr(snapshot, name, "")) for name in ("phase", "raw_phase", "raw_status"))
        status_value = normalize(getattr(snapshot, "status", ""))
        if status_value in {"ошибка", "ошибка_печати", "error", "failed", "failure"} or any(
            value in {"failed", "failure", "error", "errored"} for value in phase_values
        ):
            return "failed"
        known = {
            "printing": "printing",
            "print": "printing",
            "Печать".lower(): "printing",
            "paused": "paused",
            "pause": "paused",
            "пауза": "paused",
            "finished": "finished",
            "completed": "finished",
            "complete": "finished",
            "завершено": "finished",
            "cancelled": "cancelled",
            "canceled": "cancelled",
            "отменено": "cancelled",
        }
        reported = {known[value] for value in phase_values if value in known}
        if len(reported) == 1:
            state = next(iter(reported))
            if state == "printing" and (
                getattr(snapshot, "error_message", "") or getattr(snapshot, "error_code", None) is not None
            ):
                return "printing_error"
            return state
        if len(reported) > 1:
            return "unknown"
        # A localized visible status is a sufficient fallback only when the
        # protocol phase fields are genuinely absent, never when they disagree.
        if not any(phase_values):
            state = known.get(status_value, "unknown")
            if state == "printing" and (
                getattr(snapshot, "error_message", "") or getattr(snapshot, "error_code", None) is not None
            ):
                return "printing_error"
            if state == "unknown" and (
                getattr(snapshot, "error_message", "") or getattr(snapshot, "error_code", None) is not None
            ):
                return "failed"
            return state
        if getattr(snapshot, "error_message", "") or getattr(snapshot, "error_code", None) is not None:
            return "failed"
        return "unknown"

    def _task_id_known(self) -> bool:
        return str(getattr(self.snapshot, "task_id", "") or "").strip() not in {"", "—", "-"}

    def _can_send_printer_command(self) -> bool:
        if self._command_in_flight or not self._snapshot_is_fresh():
            return False
        monitor = self._monitor
        if monitor is None:
            return False
        if getattr(self.args, "mode", "lan") == "cloud":
            return bool(getattr(monitor, "controls_available", False) and self.snapshot.connected)
        if str(getattr(self.args, "backend", "direct")) == "service":
            return bool(getattr(monitor, "controls_available", False) and self.snapshot.connected)
        client = getattr(monitor, "_client", None)
        return bool(client is not None and getattr(client, "is_connected", False))

    def _control_unavailable_message(self) -> str:
        if not self._snapshot_is_fresh():
            return self.labels["control_unavailable"]
        monitor = self._monitor
        if (
            getattr(self.args, "mode", "lan") == "lan"
            and str(getattr(self.args, "backend", "direct")) == "service"
            and not bool(getattr(monitor, "controls_available", False))
        ):
            return self.labels["control_service_unavailable"]
        return self.labels["control_unavailable"]

    def _active_ace_feed_target(self) -> dict[str, int] | None:
        if not self._snapshot_is_fresh():
            return None
        activities = [
            (box, slot_index)
            for box, phase, slot_index in self._fresh_ace_box_activities()
            if phase == "feeding" and getattr(box, "box_id", None) is not None
        ]
        if len(activities) == 1:
            box, slot_index = activities[0]
        elif activities:
            return None
        else:
            event = getattr(self.snapshot, "last_event", None)
            if event is None or self._fresh_feed_event_phase() != "feeding":
                return None
            source = str(getattr(event, "feed_source", "") or "").strip().lower().replace("-", "_")
            box = self._feed_event_ace_box(event, source)
            try:
                slot_index = int(getattr(event, "feed_slot", None))
            except (TypeError, ValueError, OverflowError):
                return None
            if box is None or not 0 <= slot_index < 4:
                return None
        if getattr(box, "box_id", None) is None:
            return None
        try:
            return {"box_id": int(box.box_id), "slot_index": int(slot_index)}
        except (TypeError, ValueError, OverflowError):
            return None

    def _light_toggle_action(self) -> str | None:
        state = str(getattr(self.snapshot, "light", "") or "").strip().lower()
        if state.startswith("on"):
            return "light_off"
        if state.startswith("off"):
            return "light_on"
        return None

    def _speed_mode_supported(self, mode: int) -> bool:
        if getattr(self.args, "mode", "lan") != "cloud":
            return mode in {1, 2, 3}
        monitor = self._monitor
        try:
            return bool(monitor and monitor.supports_speed_mode(mode))
        except (AttributeError, RuntimeError, TypeError, ValueError):
            return False

    def _inline_action_specs(self) -> list[dict[str, Any]]:
        def action(key: str, label_key: str, style: str, enabled: bool = True) -> dict[str, Any]:
            return {"key": key, "label": self.labels[label_key], "style": style, "enabled": enabled}

        if self._inline_confirmation is not None:
            command, _options = self._inline_confirmation
            label_key = {
                "stop": "control_stop_short",
                "ace_finish": "control_finish_ace",
                "set_nozzle_temp": "control_apply",
                "set_bed_temp": "control_apply",
            }[command]
            return [
                action("cancel", "control_cancel", "kobra-secondary"),
                action("confirm", label_key, "kobra-danger" if command == "stop" else "kobra-warning"),
            ]

        if self._inline_mode == "speed":
            labels = ((1, "silent"), (2, "standard"), (3, "sport"))
            specs = [
                action(
                    f"speed-mode-{mode}",
                    label_key,
                    "kobra-primary" if self.snapshot.speed_mode_raw == mode else "kobra-secondary",
                    self._can_send_printer_command()
                    and self._control_print_state(self.snapshot) == "printing"
                    and self._task_id_known()
                    and self._speed_mode_supported(mode),
                )
                for mode, label_key in labels
            ]
            specs.append(action("cancel", "control_cancel", "kobra-secondary"))
            return specs

        if self._inline_mode is not None:
            return []

        available = self._can_send_printer_command()
        fresh = self._snapshot_is_fresh()
        state = self._control_print_state(self.snapshot)
        specs: list[dict[str, Any]] = []
        if not fresh:
            specs.extend(
                (
                    action("settings", "action_connection", "kobra-secondary"),
                    action("details", "action_details", "kobra-secondary"),
                )
            )
        elif state == "failed":
            specs.append(action("details", "action_details", "kobra-secondary"))
        elif state in {"printing", "printing_error"}:
            specs.extend(
                (
                    action("pause", "control_pause", "kobra-primary", available),
                    action("stop", "control_stop_short", "kobra-danger", available),
                )
            )
            if state == "printing_error":
                specs.append(action("details", "action_details", "kobra-secondary"))
        elif state == "paused":
            specs.extend(
                (
                    action("resume", "control_resume", "kobra-primary", available),
                    action("stop", "control_stop_short", "kobra-danger", available),
                )
            )
        elif self._active_ace_feed_target() is not None:
            specs.append(action("ace_finish", "control_finish_ace", "kobra-warning", available))
        else:
            specs.append(action("details", "action_details", "kobra-secondary"))

        light_action = self._light_toggle_action() if fresh and available else None
        if light_action is not None and len(specs) < 3:
            label_key = "control_light_off" if light_action == "light_off" else "control_light_on"
            specs.append(action("light-toggle", label_key, "kobra-secondary", True))
        if not specs:
            specs.append(action("none", "control_no_actions", "kobra-secondary", False))
        return specs

    def _on_inline_action(self, _button: Any, key: str) -> None:
        if key == "none":
            return
        if key == "details":
            self.open_details()
            return
        if key == "settings":
            self.open_settings()
            return
        if key == "cancel":
            self._inline_confirmation = None
            self._inline_mode = None
            self._inline_status_message = ""
            self._inline_row_signature = None
            self._update_accessible_controls()
            self.area.queue_draw()
            return
        if key == "confirm":
            self._confirm_inline_command()
            return
        if key.startswith("speed-mode-"):
            self._send_inline_command("set_speed_mode", {"speed_mode": int(key.rsplit("-", 1)[1])})
            return
        if key == "pause" or key == "resume" or key == "light-toggle":
            action = self._light_toggle_action() if key == "light-toggle" else key
            if action is not None:
                self._send_inline_command(action, {})
            return
        if key in {"stop", "ace_finish"}:
            options = self._active_ace_feed_target() or {} if key == "ace_finish" else {}
            self._request_inline_confirmation(key, options)

    def _open_inline_editor(self, _button: Any, mode: str) -> None:
        if not self._can_send_printer_command():
            self._set_inline_status(self.labels["control_unavailable"], "RED")
            return
        if mode == "speed" and (self._control_print_state(self.snapshot) != "printing" or not self._task_id_known()):
            self._set_inline_status(self.labels["control_unavailable"], "RED")
            return
        self._inline_mode = mode
        self._inline_confirmation = None
        self._inline_status_message = ""
        self._inline_row_signature = None
        self._update_accessible_controls()
        self.area.queue_draw()

    def _build_inline_temperature_editor(self) -> None:
        mode = self._inline_mode or "temperature:nozzle"
        heater = mode.split(":", 1)[1]
        nozzle = heater == "nozzle"
        title_key = "control_nozzle_short" if nozzle else "control_bed_short"
        target = self.snapshot.nozzle_target if nozzle else self.snapshot.bed_target
        match = re.search(r"-?\d+(?:\.\d+)?", str(target or ""))
        initial = float(match.group()) if match else 0.0
        upper = 300 if nozzle else 110
        title = self.Gtk.Label(label=self.labels[title_key])
        title.get_style_context().add_class("kobra-inline-label")
        self._inline_action_box.pack_start(title, False, False, 0)
        value = self.Gtk.SpinButton.new_with_range(0, upper, 1)
        value.set_numeric(True)
        value.set_digits(0)
        value.set_value(min(upper, max(0, initial)))
        value.set_width_chars(4)
        value.set_tooltip_text(self.labels["control_confirm_temperature"])
        value.get_accessible().set_name(self.labels["control_nozzle_target" if nozzle else "control_bed_target"])
        value.get_style_context().add_class("kobra-entry")
        self._inline_temp_value = value
        self._inline_action_box.pack_start(value, False, False, 0)
        unit = self.Gtk.Label(label="°C")
        unit.get_style_context().add_class("kobra-inline-label")
        self._inline_action_box.pack_start(unit, False, False, 0)
        apply = self.Gtk.Button(label=self.labels["control_apply"])
        apply.get_style_context().add_class("kobra-osd-action")
        apply.get_style_context().add_class("kobra-warning")
        apply.connect("clicked", self._apply_inline_temperature)
        self._inline_action_box.pack_start(apply, True, True, 0)
        cancel = self.Gtk.Button(label=self.labels["control_cancel"])
        cancel.get_style_context().add_class("kobra-osd-action")
        cancel.get_style_context().add_class("kobra-secondary")
        cancel.connect("clicked", self._on_inline_action, "cancel")
        self._inline_action_box.pack_start(cancel, True, True, 0)
        self._inline_action_box.show_all()

    def _apply_inline_temperature(self, _button: Any) -> None:
        if self._inline_temp_value is None:
            return
        heater = (self._inline_mode or "temperature:nozzle").split(":", 1)[1]
        action = "set_nozzle_temp" if heater == "nozzle" else "set_bed_temp"
        self._request_inline_confirmation(action, {"target_temp": self._inline_temp_value.get_value_as_int()})

    def _request_inline_confirmation(self, action: str, options: dict[str, Any]) -> None:
        if not self._inline_command_allowed(action, options):
            self._set_inline_status(self.labels["control_unavailable"], "RED")
            self._inline_mode = None
            self._inline_confirmation = None
            self._inline_row_signature = None
        else:
            self._inline_confirmation = (action, options)
            self._inline_mode = "confirm"
            prompt_key = {
                "stop": "control_confirm_stop",
                "ace_finish": "control_confirm_finish",
                "set_nozzle_temp": "control_confirm_temperature_inline",
                "set_bed_temp": "control_confirm_temperature_inline",
            }[action]
            self._set_inline_status(self.labels[prompt_key], "AMBER")
            self._inline_row_signature = None
        self._update_accessible_controls()
        self.area.queue_draw()

    def _confirm_inline_command(self) -> None:
        pending = self._inline_confirmation
        self._inline_confirmation = None
        self._inline_mode = None
        self._inline_row_signature = None
        if pending is None:
            return
        action, options = pending
        self._send_inline_command(action, options)

    def _inline_command_allowed(self, action: str, options: dict[str, Any]) -> bool:
        if not self._can_send_printer_command():
            return False
        state = self._control_print_state(self.snapshot)
        if action == "pause":
            return state in {"printing", "printing_error"}
        if action == "resume":
            return state == "paused"
        if action == "stop":
            return state in {"printing", "printing_error", "paused"}
        if action == "ace_finish":
            return options == self._active_ace_feed_target()
        if action in {"light_on", "light_off"}:
            return action == self._light_toggle_action()
        if action in {"set_nozzle_temp", "set_bed_temp"}:
            try:
                maximum = 300 if action == "set_nozzle_temp" else 110
                return 0 <= int(options.get("target_temp", -1)) <= maximum
            except (TypeError, ValueError, OverflowError):
                return False
        if action == "set_speed_mode":
            try:
                mode = int(options.get("speed_mode", 0))
            except (TypeError, ValueError, OverflowError):
                return False
            return bool(state == "printing" and self._task_id_known() and self._speed_mode_supported(mode))
        return False

    def _send_inline_command(self, action: str, options: dict[str, Any]) -> None:
        if self._command_in_flight:
            return
        if not self._inline_command_allowed(action, options):
            self._set_inline_status(self.labels["control_unavailable"], "RED")
            self._inline_mode = None
            self._inline_confirmation = None
            self._inline_row_signature = None
            self._update_accessible_controls()
            self.area.queue_draw()
            return
        monitor = self._monitor
        self._command_in_flight = True
        try:
            if monitor is None:
                raise RuntimeError(self.labels["control_unavailable"])
            future = monitor.command(action, **options)
        except Exception as exc:
            self._command_in_flight = False
            self._set_inline_status(f"{self.labels['control_error']}: {exc}", "RED")
            self._inline_mode = None
            self._inline_row_signature = None
            self._update_accessible_controls()
            self.area.queue_draw()
            return
        self._set_inline_status(self.labels["control_sending"], "AMBER")
        self._inline_mode = None
        self._inline_row_signature = None
        self._update_accessible_controls()
        self.area.queue_draw()

        def poll() -> bool:
            if not future.done():
                return not self._closing
            try:
                future.result()
                self._set_inline_status(self.labels["control_sent"], "GREEN")
            except Exception as exc:
                self._set_inline_status(f"{self.labels['control_error']}: {exc}", "RED")
            finally:
                self._command_in_flight = False
                self._update_accessible_controls()
            self.area.queue_draw()
            return False

        self.GLib.timeout_add(100, poll)

    def _set_inline_status(self, message: str, color: str) -> None:
        self._inline_status_message = str(message or "")
        self._inline_status_color = color if color in {"GREEN", "AMBER", "RED", "MUTED"} else "MUTED"
        if hasattr(self, "area"):
            self._update_accessible_summary()

    def _refresh_inline_action_row(self) -> None:
        if self._inline_confirmation is not None:
            action, options = self._inline_confirmation
            if not self._inline_command_allowed(action, options):
                self._inline_confirmation = None
                self._inline_mode = None
                self._inline_status_message = self.labels["control_unavailable"]
                self._inline_status_color = "RED"
                self._inline_row_signature = None
        if self._inline_confirmation is None and self._inline_mode is not None:
            if not self._can_send_printer_command() or (
                self._inline_mode == "speed"
                and (self._control_print_state(self.snapshot) != "printing" or not self._task_id_known())
            ):
                self._inline_mode = None
                self._inline_temp_value = None
                self._inline_status_message = self.labels["control_unavailable"]
                self._inline_status_color = "RED"
                self._inline_row_signature = None
        if self._inline_mode and self._inline_mode.startswith("temperature:"):
            signature = (self._inline_mode, self._snapshot_is_fresh())
            if signature == self._inline_row_signature:
                return
            for child in self._inline_action_box.get_children():
                self._inline_action_box.remove(child)
            self._build_inline_temperature_editor()
            self._inline_row_signature = signature
            return
        specs = self._inline_action_specs()
        signature = tuple((item["key"], item["label"], item["style"], item["enabled"]) for item in specs)
        if signature == self._inline_row_signature:
            return
        for child in self._inline_action_box.get_children():
            self._inline_action_box.remove(child)
        for spec in specs:
            button = self.Gtk.Button(label=spec["label"])
            button.set_name(f"kobra-inline-action-{spec['key']}")
            button.get_style_context().add_class("kobra-osd-action")
            button.get_style_context().add_class(spec["style"])
            button.set_tooltip_text(spec["label"])
            button.get_accessible().set_name(spec["label"])
            button.set_hexpand(True)
            button.set_size_request(-1, self.G.ACTIONS.height)
            button.set_sensitive(spec["enabled"])
            button.connect("clicked", self._on_inline_action, spec["key"])
            self._inline_action_box.pack_start(button, True, True, 0)
        self._inline_action_box.show_all()
        self._inline_row_signature = signature

    def _timelapse_label(self, status: Any) -> str:
        state = str(getattr(status, "state", "idle"))
        if state == "recording":
            return self.labels["timelapse_button_recording"].format(frames=getattr(status, "frames", 0))
        return self.labels.get(f"timelapse_button_{state}", self.labels["timelapse_button_idle"])

    def _toggle_timelapse(self, *_args: Any) -> None:
        manager = self.timelapse_manager
        if manager is None:
            return
        state = manager.status().state
        if state in {"armed", "recording"}:
            manager.disarm()
        else:
            with self._history_lock:
                session_id = self.history_tracker.active_session_id
                active = PrintHistoryTracker._is_active(self.snapshot)
                job = str(self.snapshot.job or "")
            manager.arm(session_id=session_id if active else "", job=job if active else "")
        self._update_accessible_controls()
        self.area.queue_draw()

    def open_timelapse_library(self, *_args: Any) -> None:
        if self.timelapse_manager is None:
            return
        if self.timelapse_window is not None:
            self.timelapse_window.present()
            return
        GtkTimelapseLibrary(self, self.timelapse_manager)

    def _update_accessible_summary(self) -> None:
        accessible = self.area.get_accessible()
        accessible.set_name(self.labels["dashboard_accessible"])
        parts = [self._display_status(self.snapshot.status)]
        job = str(self.snapshot.job or "").strip()
        if job and job not in {"—", "-"}:
            parts.append(job)
        progress = progress_value(self.snapshot.progress)
        if progress is not None:
            parts.append(f"{self.labels['live_progress']}: {progress:.0f}%")
        eta_summary = self._eta_subline()
        if eta_summary:
            parts.append(eta_summary)
        pause_reason = self._pause_reason(self.snapshot)
        if pause_reason:
            parts.append(pause_reason)
        if self._critical_telemetry_stale():
            parts.append(self.labels["telemetry_partial_stale"])
        if self._inline_status_message:
            parts.append(self._inline_status_message)
        if self._camera_stream_stalled():
            parts.append(self.labels["camera_stalled"])
        ace_activity = self._feed_activity() or self._calibration_spool_activity()
        if ace_activity:
            parts.append(ace_activity)
        for label_key, value in (
            ("remaining", self.snapshot.remaining),
            ("nozzle", self.snapshot.nozzle),
            ("bed", self.snapshot.bed),
        ):
            text = str(value or "").strip()
            if text and text not in {"—", "-"}:
                parts.append(f"{self.labels[label_key]}: {text}")
        for index, box in enumerate((self.snapshot.ace_details or ())[: self.G.ACE_MAX_UNITS], start=1):
            slot = getattr(box, "loaded_slot", None)
            unit = self.labels["ace_pro_unit"].format(unit=index)
            if slot is not None:
                parts.append(f"{unit}: {self.labels['ace_path_slot'].format(slot=slot + 1)}")
            drying = getattr(box, "drying", None)
            if self._snapshot_is_fresh() and getattr(drying, "state", "") == "drying":
                parts.append(f"{unit}: {self._display_ace_status(drying)}")
        accessible.set_description(". ".join(parts))

    def _toggle_camera_visibility(self) -> None:
        self._camera_visible = not self._camera_visible
        self._update_accessible_controls()
        self._sync_display_size()
        self.area.queue_draw()

    def _apply_window_geometry(self) -> None:
        if self.args.fullscreen:
            self._window_requested_height = self._workarea_height()
            self._sync_display_size()
            self.window.fullscreen()
            return
        geometry = self.args.geometry
        try:
            match = re.fullmatch(r"(\d+)x(\d+)([+-]\d+)([+-]\d+)", geometry)
            if match:
                _width, height, x, y = match.groups()
                minimum_height = self.CAMERA_HEIGHT if self.args.camera else self.COMPACT_HEIGHT
                self._window_requested_height = max(int(height), minimum_height)
                self._sync_display_size()
                move_window(self.window, int(x), int(y), wayland=self._wayland_session)
                return
        except (TypeError, ValueError):
            LOGGER.warning("Invalid window geometry: %s", geometry)
        self._window_requested_height = self.CAMERA_HEIGHT if self.args.camera else self.COMPACT_HEIGHT
        self._sync_display_size()
        move_window(self.window, 20, 20, wayland=self._wayland_session)

    def _enable_window_position_tracking(self) -> bool:
        if not self._closing:
            self._window_position_tracking = True
        return False

    def _on_window_configure(self, _window: Any, event: Any) -> bool:
        if (
            not self._window_position_tracking
            or self._closing
            or self._wayland_session
            or self.args.fullscreen
            or not getattr(self.args, "save_window_position", True)
        ):
            return False
        position = (int(event.x), int(event.y))
        geometry = getattr(self.args, "geometry", "")
        match = re.fullmatch(r"\d+x\d+([+-]\d+)([+-]\d+)", geometry)
        if match and tuple(map(int, match.groups())) == position:
            self._pending_window_position = None
            if self._window_position_save_source is not None:
                self.GLib.source_remove(self._window_position_save_source)
                self._window_position_save_source = None
            return False
        self._pending_window_position = position
        if self._window_position_save_source is not None:
            self.GLib.source_remove(self._window_position_save_source)
        self._window_position_save_source = self.GLib.timeout_add(350, self._persist_window_position)
        return False

    def _persist_window_position(self) -> bool:
        self._window_position_save_source = None
        position = self._pending_window_position
        self._pending_window_position = None
        if (
            position is None
            or self._closing
            or self._wayland_session
            or self.args.fullscreen
            or not getattr(self.args, "save_window_position", True)
        ):
            return False
        x, y = position
        geometry = getattr(self.args, "geometry", "")
        match = re.fullmatch(r"(\d+x\d+)(?:[+-]\d+){0,2}", geometry)
        size = match.group(1) if match else f"{self.WIDTH}x{self._window_requested_height}"
        self.args.geometry = f"{size}{x:+d}{y:+d}"
        try:
            settings = load_settings()
            settings["geometry"] = self.args.geometry
            save_settings(settings)
        except (OSError, ValueError) as exc:
            LOGGER.warning("Cannot save window position: %s", exc)
        return False

    def _display_layout(self) -> tuple[GridRect, GridRect, GridRect, int, int]:
        """Return the unified window, ACE and camera geometry for this snapshot."""
        details = getattr(self.snapshot, "ace_details", ()) or ()
        boxes = getattr(self.snapshot, "ace_boxes", ()) or ()
        unit_count = min(self.G.ACE_MAX_UNITS, len(details) if details else len(boxes))
        path_available = bool(getattr(getattr(self.snapshot, "filament_path", None), "available", False))
        ace_height = max(self.G.ACE.height, self.G.ace_height(unit_count, path_available))
        ace_activity = self._feed_activity() or self._calibration_spool_activity()
        if (unit_count or path_available) and ace_activity:
            ace_height += 20
        ace = GridRect(self.G.ACE.x, self.G.ACE.y, self.G.ACE.width, ace_height)
        action_y = max(self.G.ACTIONS.y, ace.bottom + self.G.CARD_GAP)
        action_status_bottom = action_y + (self.G.ACTION_STATUS.y - self.G.ACTIONS.y) + self.G.ACTION_STATUS.height
        panel_bottom = max(self.G.PANEL.bottom, action_status_bottom + self.G.CARD_GAP // 2)
        hint_y = max(self.G.CAMERA_HINT_Y, panel_bottom + self.G.CAMERA_SECTION_GAP)
        camera_visible = bool(self.args.camera and self._camera_visible)
        camera = GridRect(
            self.G.CAMERA.x,
            hint_y + self.G.CAMERA_HINT_TO_IMAGE,
            self.G.CAMERA.width,
            self.G.CAMERA.height if camera_visible else 0,
        )
        if camera_visible:
            height = max(
                self.CAMERA_HEIGHT,
                camera.bottom + self.G.CAMERA_BOTTOM_INSET + self.G.OUTER,
            )
        elif self.args.camera:
            height = max(self.COMPACT_HEIGHT, hint_y + 20 + self.G.OUTER * 2)
        else:
            height = max(self.COMPACT_HEIGHT, panel_bottom + self.G.OUTER)
        panel = GridRect(
            self.G.PANEL.x,
            self.G.PANEL.y,
            self.G.PANEL.width,
            max(self.G.PANEL.height, height - self.G.OUTER * 2),
        )
        return ace, panel, camera, hint_y, height

    def _sync_display_size(self) -> None:
        height = self._display_layout()[-1]
        workarea_height = self._workarea_height()
        viewport_height = self.G.viewport_height(height, self._window_requested_height, workarea_height)
        if self.args.fullscreen:
            viewport_height = max(1, workarea_height)
        if height == self._area_height and viewport_height == self._viewport_height:
            return
        self._area_height = height
        self._viewport_height = viewport_height
        self.area.set_size_request(self.WIDTH, height)
        self.canvas.set_size_request(self.WIDTH, height)
        self.accessible_layer.set_size_request(self.WIDTH, height)
        self.content_scroll.set_size_request(self.WIDTH, viewport_height)
        if not self.args.fullscreen:
            self.window.set_default_size(self.WIDTH, viewport_height)
            self.window.resize(self.WIDTH, viewport_height)
        self._position_accessible_controls()

    def _set_keep_above(self, window: Any, enabled: bool) -> None:
        """Ask X11 window managers for stacking; Wayland compositors own it."""
        request_keep_above(window, enabled, wayland=self._wayland_session)

    @property
    def _monitor(self) -> Any:
        return self._session.monitor if self._session is not None else None

    @property
    def camera(self) -> Any:
        return self._session.camera if self._session is not None else None

    def _start_workers(self) -> None:
        if self._session is not None:
            self._stop_workers()
        self._camera_frame_times.clear()
        self._camera_resolution = None
        self._camera_pixbuf = None
        while True:
            try:
                self._camera_frames.get_nowait()
            except queue.Empty:
                break
        self._session = PrinterSession(
            self.args,
            self.update,
            self.update_camera,
            lambda error: Snapshot(status="Нет связи", error=error),
        )
        self._session.start()

    def _stop_workers(self) -> None:
        session = self._session
        if session is not None:
            session.stop()
        self._session = None

    def update(self, snapshot: Snapshot) -> None:
        event = snapshot.last_event
        service_backend = str(getattr(self.args, "backend", "direct")) == "service"
        with self._history_lock:
            previous_energy_session = self.history_tracker.active_session_id
            printer_scope = timeline_printer_scope(self.args, snapshot)
            recorder = getattr(self, "print_session_recorder", None)
            if recorder is None:
                recorder = PrintSessionRecorder(self.history_tracker, getattr(self, "timeline_tracker", None))
                self.print_session_recorder = recorder
            session_update = recorder.observe(
                snapshot,
                usage_source=self.args.mode,
                identity_scope=printer_scope,
                printer_scope=printer_scope,
            )
            completed_print = session_update.completed_record
            energy_start_session = self.history_tracker.take_energy_start_transition()
            capture_sessions = getattr(self, "_energy_capture_sessions", set())
            energy_monitor = getattr(self, "_ha_energy_monitor", None)
            if completed_print is not None and previous_energy_session in capture_sessions:
                self._energy_capture_sessions.discard(previous_energy_session)
                completed_print = replace(completed_print, energy_tracking_enabled=True)
                if energy_monitor is not None:
                    if completed_print.outcome == "interrupted":
                        energy_monitor.cancel(previous_energy_session)
                    else:
                        energy_monitor.finish(
                            previous_energy_session,
                            completed_print.record_id,
                            home_assistant_energy_config(self.args),
                        )
            energy_config = home_assistant_energy_config(self.args)
            if (
                not service_backend
                and energy_start_session
                and energy_config is not None
                and energy_monitor is not None
            ):
                self._energy_capture_sessions.add(energy_start_session)
                energy_monitor.begin(energy_start_session, energy_config)
            timelapse_manager = getattr(self, "timelapse_manager", None)
            if timelapse_manager is not None:
                timelapse_manager.observe(
                    active=PrintHistoryTracker._is_active(snapshot),
                    session_id=self.history_tracker.active_session_id,
                    job=str(snapshot.job or ""),
                    completed_record=completed_print,
                )
            connected = bool(snapshot.connected)
            previous_connection_state = getattr(self, "_notification_connection_state", None)
            initial_connection = connected and previous_connection_state is not True
            self._notification_connection_state = connected
            notifications_enabled = bool(getattr(self.args, "notifications", False))
            any_notifications_enabled = notifications_enabled or bool(getattr(self.args, "ntfy_enabled", False))
            notification_phases = {"printing", "paused", "finished", "cancelled", "failed"}
            snapshot_baseline = False
            current_phase = ""
            if initial_connection:
                current_phase = (snapshot.phase or snapshot.raw_phase or "").strip().lower()
                current_phase = current_phase.replace("-", "_").replace(" ", "_")
                if current_phase in notification_phases:
                    current_job_id = snapshot.task_id if snapshot.task_id != "—" else snapshot.job
                    self._last_notified_event = (current_job_id, current_phase)
                    snapshot_baseline = True
            if connected:
                if previous_connection_state is not None and not previous_connection_state:
                    phase = "connection_restored" if self._notification_ever_connected else "connected"
                    if any_notifications_enabled:
                        self._notification_updates.put((phase, self.labels[f"notification_{phase}_body"], ""))
                self._notification_ever_connected = True
            elif previous_connection_state:
                if any_notifications_enabled:
                    self._notification_updates.put(
                        (
                            "connection_lost",
                            self.labels["notification_connection_lost_body"],
                            "",
                        )
                    )
            if (
                any_notifications_enabled
                and bool(getattr(self.args, "notify_job_events", True))
                and event is not None
                and event.kind in {"print", "project"}
                and event.meaningful
            ):
                signature = (
                    snapshot.task_id if snapshot.task_id != "—" else snapshot.job,
                    event.phase or event.job_state.lower(),
                )
                phase = event.phase or event.job_state.lower()
                if initial_connection and phase in notification_phases:
                    # The first connected snapshot is a baseline. The printer may
                    # have started this job before the OSD subscribed to reports.
                    if not snapshot_baseline:
                        self._last_notified_event = signature
                elif signature != self._last_notified_event and phase in notification_phases:
                    previous_phase = self._last_notified_event[1] if self._last_notified_event else ""
                    self._last_notified_event = signature
                    notification_phase = "resumed" if phase == "printing" and previous_phase == "paused" else phase
                    self._notification_updates.put(
                        (notification_phase, snapshot.job, event.message or snapshot.error_message)
                    )
        history_updates = getattr(self, "_history_updates", None)
        if (
            not service_backend
            and history_updates is not None
            and (completed_print is not None or session_update.checkpoint_update)
        ):
            history_updates.put((completed_print, session_update.checkpoint))
        if not service_backend:
            for timeline_update in session_update.timeline_updates:
                self._timeline_updates.put(timeline_update)
        put_latest(self._updates, snapshot)

    def _timeline_printer_scope(self, snapshot: Snapshot) -> str:
        return timeline_printer_scope(self.args, snapshot)

    def _printer_storage_scope(self) -> str:
        return printer_storage_scope(self.args)

    def _request_close(self, *_args: Any) -> None:
        if self._fleet_managed:
            self.window.hide()
            return
        self.close()

    def _delete_event(self, *_args: Any) -> bool:
        self._request_close()
        return True

    def update_camera(self, frame: bytes) -> None:
        if self.timelapse_manager is not None:
            self.timelapse_manager.offer_frame(frame)
        try:
            self._camera_frames.put_nowait(frame)
        except queue.Full:
            if self._session is not None:
                self._session.record_camera_drop()
            try:
                self._camera_frames.get_nowait()
                self._camera_frames.put_nowait(frame)
            except queue.Empty:
                pass

    def _drain_updates(self) -> bool:
        changed = False
        history_changed = False
        self._check_low_spool_notifications()
        self._check_maintenance_notifications()
        self._check_drying_reminder_notifications()
        while True:
            try:
                phase, job, message = self._notification_updates.get_nowait()
            except queue.Empty:
                break
            self._show_print_notification(phase, job, message)
        while True:
            try:
                completed_print, checkpoint = self._history_updates.get_nowait()
            except queue.Empty:
                break
            try:
                if completed_print is not None:
                    completed_print = annotate_material_cost(completed_print)
                self.history_store.save_session_update(completed_print, checkpoint)
                history_changed = history_changed or completed_print is not None
            except (OSError, sqlite3.DatabaseError, ValueError) as exc:
                LOGGER.warning("Cannot save print session state: %s", type(exc).__name__)
                continue
            if completed_print is not None:
                try:
                    self.annotation_store.prune(record.record_id for record in self.history_store.records)
                except (OSError, sqlite3.DatabaseError, ValueError) as exc:
                    LOGGER.warning("Cannot prune expired print annotations: %s", type(exc).__name__)
            if completed_print is not None and completed_print.outcome != "interrupted":
                try:
                    observe_print(completed_print, printer_key=self._printer_storage_scope())
                except (OSError, ValueError, TypeError) as exc:
                    LOGGER.warning("Cannot update maintenance counters: %s", type(exc).__name__)
        energy_updates = getattr(self, "_energy_updates", None)
        if energy_updates is not None:
            while True:
                try:
                    energy_update = energy_updates.get_nowait()
                except queue.Empty:
                    break
                existing = next(
                    (record for record in self.history_store.records if record.record_id == energy_update.record_id),
                    None,
                )
                if existing is None:
                    continue
                updated = replace(
                    existing,
                    measured_energy_kwh=energy_update.energy_kwh,
                    electricity_cost=energy_update.energy_cost,
                    electricity_currency=energy_update.energy_currency,
                )
                try:
                    self.history_store.add(updated)
                    history_changed = True
                    history_window = self.history_window
                    if history_window is not None:
                        history_window.refresh()
                except (OSError, sqlite3.DatabaseError, ValueError) as exc:
                    LOGGER.warning("Cannot save Home Assistant energy measurement: %s", type(exc).__name__)
        while True:
            try:
                timeline_update = self._timeline_updates.get_nowait()
            except queue.Empty:
                break
            self.telemetry_store.save(timeline_update)
        if history_changed:
            self._check_maintenance_notifications(force=True)
        latest = None
        try:
            while True:
                latest = self._updates.get_nowait()
        except queue.Empty:
            pass
        if latest is not None:
            changed = True
            self.snapshot = latest
            if str(getattr(self.args, "backend", "direct")) == "service":
                revision = int(getattr(latest, "collector_history_revision", 0) or 0)
                if self._service_history_revision != revision:
                    self._service_history_revision = revision
                    try:
                        self.history_store.reload()
                        self.annotation_store.prune(record.record_id for record in self.history_store.records)
                        history_changed = True
                    except (OSError, sqlite3.DatabaseError, ValueError) as exc:
                        LOGGER.warning("Cannot refresh service-owned print history: %s", type(exc).__name__)
            self._set_printer_icon(latest)
            self._sync_display_size()
            self._update_accessible_controls()
            sample_time = self._clock()
            if self._last_live_sample_at is None or sample_time - self._last_live_sample_at >= 10:
                self._live_samples.append(
                    (
                        sample_time,
                        self._chart_number(latest.nozzle),
                        self._chart_number(latest.nozzle_target),
                        self._chart_number(latest.bed),
                        self._chart_number(latest.bed_target),
                        progress_value(latest.progress),
                        str(getattr(latest, "phase", "") or ""),
                    )
                )
                self._last_live_sample_at = sample_time
            model_name = printer_display_name(latest, "")
            profile_name = str(getattr(self.args, "profile_name", "") or "")
            if getattr(self.args, "multi_printer", False) or getattr(self.args, "profile_saved", False):
                title = f"{profile_name} · {model_name}" if profile_name and model_name else profile_name or model_name
            else:
                title = model_name or "Anycubic OSD"
            self.window.set_title(title)
            if latest.connected and (
                latest.job != "—"
                or latest.nozzle != "—"
                or latest.bed != "—"
                or latest.ace_boxes
                or progress_value(latest.progress) is not None
            ):
                self._last_snapshot_at = sample_time
            self._eta_estimator.observe(
                latest,
                now=sample_time,
                fresh=self._snapshot_is_fresh(sample_time),
                poll_interval=getattr(self.args, "poll", 15),
            )
            self._eta_display = self._eta_estimator.estimate(
                latest,
                now=sample_time,
                fresh=self._snapshot_is_fresh(sample_time),
                poll_interval=getattr(self.args, "poll", 15),
            )
            self._update_accessible_summary()
            self._sync_taskbar_progress()
            self._sync_activity_animation()
        self._check_alert_rule_notifications()
        if history_changed and self.history_window is not None:
            self.history_window.refresh()
        if history_changed:
            self._check_low_spool_notifications(force=True)
        latest_frame = None
        try:
            while True:
                latest_frame = self._camera_frames.get_nowait()
        except queue.Empty:
            pass
        if latest_frame is not None:
            changed = True
            try:
                loader = self.GdkPixbuf.PixbufLoader.new_with_type("pnm")
                loader.write(latest_frame)
                loader.close()
                pixbuf = loader.get_pixbuf()
                if pixbuf is not None:
                    source_width = pixbuf.get_width()
                    source_height = pixbuf.get_height()
                    self._camera_resolution = (source_width, source_height)
                    scale = min(self.G.CAMERA.width / source_width, self.G.CAMERA.height / source_height)
                    display_width = max(1, round(source_width * scale))
                    display_height = max(1, round(source_height * scale))
                    if (display_width, display_height) == (source_width, source_height):
                        self._camera_pixbuf = pixbuf.copy()
                    else:
                        self._camera_pixbuf = pixbuf.scale_simple(
                            display_width,
                            display_height,
                            self.GdkPixbuf.InterpType.HYPER,
                        )
                    self._camera_pixbuf_offset = (
                        (self.G.CAMERA.width - display_width) // 2,
                        (self.G.CAMERA.height - display_height) // 2,
                    )
                    self._camera_frame_times.append(self._clock())
            except Exception as exc:
                if self._session is not None:
                    self._session.record_camera_error()
                LOGGER.debug("Cannot decode camera frame: %s", exc)
        badge_refresh_time = self._clock()
        if (
            self.args.camera
            and self._camera_resolution is not None
            and badge_refresh_time - self._last_camera_badge_refresh >= 0.5
        ):
            changed = True
            self._last_camera_badge_refresh = badge_refresh_time
        if changed:
            self.area.queue_draw()
        ha_mqtt_publisher = getattr(self, "_ha_mqtt_publisher", None)
        if ha_mqtt_publisher is not None:
            is_fresh = self._snapshot_is_fresh()
            if latest is not None and is_fresh:
                ha_mqtt_publisher.publish_snapshot(self.snapshot)
            else:
                ha_mqtt_publisher.set_fresh(is_fresh)
        return not self._closing

    def _keep_on_top(self) -> bool:
        if self._closing:
            return False
        if self._fleet_managed and not self.window.get_visible():
            return True
        try:
            if self.settings_window is not None:
                self._set_keep_above(self.window, False)
                self._set_keep_above(self.settings_window, True)
                self.settings_window.present()
            elif self.history_window is not None:
                self._set_keep_above(self.window, False)
                self._set_keep_above(self.history_window.window, True)
                self.history_window.present()
            else:
                self._set_keep_above(self.window, True)
                self.window.present()
        except Exception:
            pass
        return True

    def _show_print_notification(self, phase: str, job: str, message: str) -> None:
        title = self.labels.get(f"notification_{phase}")
        if not title:
            return
        body = job if job and job != "—" else self.labels["details_title"]
        if message:
            body += f" · {message[:160]}"
        if getattr(self.args, "notifications", False):
            self._desktop_notifier.notify(title, body, urgent=phase == "failed")
        publisher = getattr(self, "_ntfy_publisher", None)
        if publisher is not None and getattr(self.args, "ntfy_enabled", False):
            event_setting = {
                "printing": "notify_job_events",
                "paused": "notify_job_events",
                "resumed": "notify_job_events",
                "finished": "notify_job_events",
                "cancelled": "notify_job_events",
                "failed": "notify_job_events",
                "long_pause": "notify_long_pause",
                "stale_telemetry": "notify_stale_telemetry",
                "temperature_deviation": "notify_temperature_deviation",
            }.get(phase)
            if event_setting and getattr(self.args, event_setting, False):
                publisher.enqueue(phase, title, job=job)

    def _check_alert_rule_notifications(self) -> None:
        if getattr(self, "_closing", False):
            return
        engine = getattr(self, "_alert_rule_engine", None)
        if engine is None:
            return
        if not getattr(self.args, "notifications", False) and not getattr(self.args, "ntfy_enabled", False):
            engine.clear_conditions()
            return
        now = self._clock()
        received_at = getattr(self, "_last_snapshot_at", None)
        stale_age = None if received_at is None else max(0.0, now - received_at)
        policy = alert_policy(self.args)
        notices = engine.evaluate(
            getattr(self, "snapshot", None),
            policy=policy,
            now=now,
            stale_age_seconds=stale_age,
        )
        for notice in notices:
            body = self._alert_notice_body(notice)
            if body:
                self._notification_updates.put((notice.rule, body, ""))

    def _alert_notice_body(self, notice: AlertNotice) -> str:
        if notice.rule == "long_pause":
            return self.labels["notification_long_pause_body"].format(job=notice.job, minutes=int(notice.threshold))
        if notice.rule == "stale_telemetry":
            return self.labels["notification_stale_telemetry_body"].format(
                job=notice.job, seconds=int(notice.threshold)
            )
        if notice.rule == "temperature_deviation" and notice.actual is not None and notice.target is not None:
            return self.labels["notification_temperature_deviation_body"].format(
                job=notice.job,
                source=self.labels[f"alert_source_{notice.source}"],
                actual=notice.actual,
                target=notice.target,
                delta=notice.threshold,
                minutes=max(1, round(notice.duration_seconds / 60)),
            )
        return ""

    def _check_low_spool_notifications(self, *, force: bool = False) -> None:
        if self._closing or not getattr(self.args, "notifications", False):
            return
        checked_at = self._clock()
        if not force and self._last_low_spool_check_at is not None and checked_at - self._last_low_spool_check_at < 30:
            return
        self._last_low_spool_check_at = checked_at
        threshold = float(getattr(self.args, "spool_low_threshold_grams", 50.0))
        if threshold <= 0:
            return
        try:
            spools = list_spools(
                records=self.history_store.records,
                printer_key=self._printer_storage_scope(),
                low_threshold_grams=threshold,
            )
        except (OSError, ValueError, TypeError) as exc:
            LOGGER.debug("Cannot check estimated spool levels: %s", type(exc).__name__)
            return
        low_spool_ids = {
            str(item.get("id") or "")
            for item in spools
            if item.get("remaining_source") == "estimate" and item.get("low")
        }
        cooldown = int(getattr(self.args, "alert_cooldown_minutes", 30)) * 60
        for spool in spools:
            spool_id = str(spool.get("id") or "")
            if not spool_id or spool.get("remaining_source") != "estimate" or not spool.get("low"):
                continue
            last_fired = self._low_spool_last_fired.get(spool_id, float("-inf"))
            if checked_at - last_fired < cooldown:
                continue
            title = self.labels["notification_spool_low"]
            name = spool.get("label_code") or spool.get("material") or self.labels["spool_title"]
            body = self.labels["notification_spool_low_body"].format(
                spool=name,
                grams=float(spool.get("remaining_grams", 0)),
            )
            try:
                self._desktop_notifier.notify(title, body, urgent=False)
                self._low_spool_last_fired[spool_id] = checked_at
            except Exception as exc:
                LOGGER.debug("Cannot send low spool notification: %s", type(exc).__name__)
        expired_before = checked_at - max(cooldown * 2, 3600)
        self._low_spool_last_fired = {
            spool_id: fired_at
            for spool_id, fired_at in self._low_spool_last_fired.items()
            if fired_at >= expired_before or spool_id in low_spool_ids
        }

    def _check_maintenance_notifications(self, *, force: bool = False) -> None:
        if self._closing or not getattr(self.args, "notifications", False):
            self._maintenance_notified.clear()
            return
        checked_at = self._clock()
        if (
            not force
            and self._last_maintenance_check_at is not None
            and checked_at - self._last_maintenance_check_at < 30
        ):
            return
        self._last_maintenance_check_at = checked_at
        try:
            schedules = maintenance_status(printer_key=self._printer_storage_scope())
        except (OSError, ValueError, TypeError) as exc:
            LOGGER.debug("Cannot check maintenance reminders: %s", type(exc).__name__)
            return
        due_components = {str(item.get("component") or "") for item in schedules if item.get("status") == "due"}
        already_notified = self._maintenance_notified & due_components
        for item in schedules:
            component = str(item.get("component") or "")
            if not component or item.get("status") != "due" or component in already_notified:
                continue
            title = self.labels["notification_maintenance_due"]
            body = self.labels["notification_maintenance_due_body"].format(
                component=component,
                hours=float(item.get("observed_print_hours") or 0),
                interval=float(item.get("interval_hours") or 0),
                unknown=int(item.get("unknown_duration_records") or 0),
            )
            self._desktop_notifier.notify(title, body, urgent=False)
            already_notified.add(component)
        self._maintenance_notified = already_notified

    def _check_drying_reminder_notifications(self, *, force: bool = False) -> None:
        if self._closing or not getattr(self.args, "notifications", False):
            self._drying_reminder_notified.clear()
            return
        if not getattr(self.args, "fleet_primary", True):
            return
        checked_at = self._clock()
        if (
            not force
            and self._last_drying_reminder_check_at is not None
            and checked_at - self._last_drying_reminder_check_at < 30
        ):
            return
        self._last_drying_reminder_check_at = checked_at
        try:
            reminders = list_drying_reminders(list_spools())
        except (OSError, ValueError, TypeError) as exc:
            LOGGER.debug("Cannot check filament drying reminders: %s", type(exc).__name__)
            return
        due_ids = {str(item.get("spool_id") or "") for item in reminders if item.get("status") == "due"}
        already_notified = self._drying_reminder_notified & due_ids
        for item in reminders:
            spool_id = str(item.get("spool_id") or "")
            if not spool_id or item.get("status") != "due" or spool_id in already_notified:
                continue
            title = self.labels["notification_drying_due"]
            name = item.get("label_code") or item.get("material") or self.labels["spool_title"]
            body = self.labels["notification_drying_due_body"].format(
                spool=name,
                days=float(item.get("days_overdue") or 0),
            )
            self._desktop_notifier.notify(title, body, urgent=False)
            already_notified.add(spool_id)
        self._drying_reminder_notified = already_notified

    @staticmethod
    def _hex_rgba(color: str) -> tuple[float, float, float, float]:
        color = color.lstrip("#")
        return tuple(int(color[index : index + 2], 16) / 255 for index in (0, 2, 4)) + (1.0,)  # type: ignore[return-value]

    @staticmethod
    def _chart_number(value: Any) -> float | None:
        match = re.search(r"-?\d+(?:\.\d+)?", str(value))
        return float(match.group()) if match else None

    def _live_chart_summaries(self) -> tuple[str, str]:
        window_start = self._clock() - 40 * 60
        samples = tuple(sample for sample in self._live_samples if sample[0] >= window_start)
        missing = self.labels["live_summary_missing"]
        temperature_rows = []
        for label_key, _maximum, lines in self.LIVE_THERMAL_TRACKS:
            actual_column, target_column = lines[0][0], lines[1][0]
            actual_values = [sample[actual_column] for sample in samples if sample[actual_column] is not None]
            target_values = [sample[target_column] for sample in samples if sample[target_column] is not None]
            current = f"{actual_values[-1]:g} °C" if actual_values else missing
            target = f"{target_values[-1]:g} °C" if target_values else missing
            value_range = f"{min(actual_values):g}–{max(actual_values):g} °C" if actual_values else missing
            temperature_rows.append(
                self.labels["live_temp_summary"].format(
                    name=self.labels[label_key],
                    current=current,
                    target=target,
                    range=value_range,
                )
            )
        progress_values = [sample[5] for sample in samples if sample[5] is not None]
        phases = list(
            dict.fromkeys(
                phase_label
                for sample in samples
                if len(sample) > 6 and sample[6]
                if (phase_label := self._display_phase(sample[6]))
            )
        )
        progress = self.labels["live_progress_summary"].format(
            current=f"{progress_values[-1]:g}%" if progress_values else missing,
            range=f"{min(progress_values):g}–{max(progress_values):g}%" if progress_values else missing,
            phases=", ".join(phases) if phases else missing,
        )
        gap_seconds = self._live_chart_gap_seconds()
        gap_count = sum(right[0] - left[0] > gap_seconds for left, right in zip(samples, samples[1:]))
        quality = self.labels["live_chart_gaps"].format(
            samples=len(samples),
            seconds=round(gap_seconds),
            gaps=gap_count,
        )
        return "\n".join((*temperature_rows, quality)), progress

    def _live_chart_gap_seconds(self) -> float:
        try:
            poll_interval = max(1.0, float(getattr(self.args, "poll", 15) or 15))
        except (TypeError, ValueError):
            poll_interval = 15.0
        return max(45.0, poll_interval * 3.0)

    def _draw_live_chart(self, area: Any, cr: Any, kind: str) -> bool:
        width, height = area.get_allocated_width(), area.get_allocated_height()
        cr.set_source_rgba(*self._hex_rgba(self.PANEL))
        cr.rectangle(0, 0, width, height)
        cr.fill()
        samples = tuple(self._live_samples)
        window_seconds = 40 * 60
        now = self._clock()
        window_start = now - window_seconds
        samples = tuple(sample for sample in samples if sample[0] >= window_start)

        def chart_font(size: int) -> Any:
            try:
                description = area.get_style_context().get_font(self.Gtk.StateFlags.NORMAL).copy()
                description.set_size(size * self.Pango.SCALE)
                return description
            except (AttributeError, TypeError, RuntimeError):
                return self.Pango.FontDescription(f"Sans {size}")

        def draw_label(text: str, x: float, y: float, *, size: int = 8, color: str | None = None) -> None:
            layout = area.create_pango_layout(text)
            layout.set_font_description(chart_font(size))
            self._set_source(cr, color or self.TEXT)
            cr.move_to(x, y)
            self.PangoCairo.show_layout(cr, layout)

        def draw_right_label(text: str, right: float, y: float, *, size: int = 8, color: str | None = None) -> None:
            layout = area.create_pango_layout(text)
            layout.set_font_description(chart_font(size))
            text_width, _ = layout.get_pixel_size()
            self._set_source(cr, color or self.TEXT)
            cr.move_to(max(4, right - text_width), y)
            self.PangoCairo.show_layout(cr, layout)

        def draw_time_labels(left: float, right: float, y: float) -> None:
            draw_label(self.labels["live_chart_start"], left, y, size=8, color=self.MUTED)
            now_layout = area.create_pango_layout(self.labels["live_chart_now"])
            now_layout.set_font_description(chart_font(8))
            text_width, _ = now_layout.get_pixel_size()
            self._set_source(cr, self.MUTED)
            cr.move_to(right - text_width, y)
            self.PangoCairo.show_layout(cr, now_layout)

        gap_seconds = self._live_chart_gap_seconds()

        def draw_series(column: int, color: str, dashed: bool, top: float, bottom: float, maximum: float) -> None:
            cr.new_path()
            cr.set_dash((3, 3) if dashed else ())
            self._set_source(cr, color)
            cr.set_line_width(1.5 if not dashed else 1)
            started = False
            previous_time: float | None = None
            for sample in samples:
                sample_time = sample[0]
                if previous_time is not None and sample_time - previous_time > gap_seconds:
                    started = False
                previous_time = sample_time
                value = sample[column]
                if value is None:
                    started = False
                    continue
                x_fraction = min(1.0, max(0.0, (sample[0] - window_start) / window_seconds))
                x = left + (right - left) * x_fraction
                y = bottom - (bottom - top) * min(maximum, max(0.0, value)) / maximum
                if started:
                    cr.line_to(x, y)
                else:
                    cr.move_to(x, y)
                    started = True
            cr.stroke()

        if kind == "thermal":
            draw_label(self.labels["live_thermal_title"], 8, 4, size=9)
            actual_label = area.create_pango_layout(self.labels["live_chart_actual"])
            target_label = area.create_pango_layout(self.labels["live_chart_target"])
            actual_label.set_font_description(chart_font(8))
            target_label.set_font_description(chart_font(8))
            actual_width, _ = actual_label.get_pixel_size()
            target_width, _ = target_label.get_pixel_size()
            legend_width = 16 + 5 + actual_width + 12 + 16 + 5 + target_width
            legend_x = max(8, width - legend_width - 8)
            self._set_source(cr, self.TEXT)
            cr.set_line_width(1.5)
            cr.move_to(legend_x, 9)
            cr.line_to(legend_x + 14, 9)
            cr.stroke()
            draw_label(self.labels["live_chart_actual"], legend_x + 19, 4, size=8, color=self.MUTED)
            target_x = legend_x + 16 + 5 + actual_width + 12
            self._set_source(cr, self.TEXT)
            cr.set_dash((3, 2))
            cr.set_line_width(1)
            cr.move_to(target_x, 9)
            cr.line_to(target_x + 14, 9)
            cr.stroke()
            cr.set_dash(())
            draw_label(self.labels["live_chart_target"], target_x + 19, 4, size=8, color=self.MUTED)
            left, right = 54, max(60, width - 10)
            track_top, track_bottom, track_gap = 22, height - 21, 6
            track_height = (track_bottom - track_top - track_gap) / len(self.LIVE_THERMAL_TRACKS)
            value_columns = tuple(lines[0][0] for _label, _maximum, lines in self.LIVE_THERMAL_TRACKS)
            observed = sum(any(sample[column] is not None for column in value_columns) for sample in samples)
            for index, (label_key, maximum, lines) in enumerate(self.LIVE_THERMAL_TRACKS):
                row_top = track_top + index * (track_height + track_gap)
                plot_top, plot_bottom = row_top + 12, row_top + track_height - 3
                draw_label(self.labels[label_key], 5, row_top, size=8)
                actual_values = [sample[lines[0][0]] for sample in samples if sample[lines[0][0]] is not None]
                target_values = [sample[lines[1][0]] for sample in samples if sample[lines[1][0]] is not None]
                current = f"{actual_values[-1]:g}°C" if actual_values else self.labels["live_summary_missing"]
                target = f"{target_values[-1]:g}°C" if target_values else self.labels["live_summary_missing"]
                draw_right_label(
                    self.labels["live_chart_current_target"].format(current=current, target=target),
                    width - 8,
                    row_top,
                    size=8,
                    color=self.MUTED,
                )
                draw_label(f"{maximum:g}°C", 5, row_top + 12, size=8, color=self.MUTED)
                draw_label("0", 29, plot_bottom - 8, size=8, color=self.MUTED)
                self._set_source(cr, self.BORDER)
                cr.set_line_width(0.7)
                for grid_y in (plot_top, (plot_top + plot_bottom) / 2, plot_bottom):
                    cr.move_to(left, grid_y)
                    cr.line_to(right, grid_y)
                cr.stroke()
                for column, color_key, dashed in lines:
                    draw_series(column, getattr(self, color_key), dashed, plot_top, plot_bottom, maximum)
            draw_time_labels(left, right, height - 12)
            if observed < 2:
                draw_label(
                    self.labels["live_chart_insufficient"],
                    left + 8,
                    (track_top + track_bottom) / 2,
                    size=8,
                    color=self.MUTED,
                )
        else:
            draw_label(self.labels["live_progress"], 8, 4, size=9)
            latest_progress = next((sample[5] for sample in reversed(samples) if sample[5] is not None), None)
            draw_right_label(
                f"{latest_progress:g}%" if latest_progress is not None else self.labels["live_summary_missing"],
                width - 8,
                4,
                size=9,
                color=self.MUTED,
            )
            left, right, top, bottom = 40, max(45, width - 10), 36, height - 20
            phase_top, phase_height = 15.0, 15.0
            draw_label(self.labels["live_phase"], 4, phase_top, size=8, color=self.MUTED)
            poll_interval = max(1.0, float(getattr(self.args, "poll", 15) or 15))
            phase_segments: list[tuple[float, float, str, str]] = []
            for index, sample in enumerate(samples):
                if len(sample) <= 6 or not sample[6]:
                    continue
                phase = sample[6]
                phase_label = self.labels.get(f"phase_{phase}", "")
                phase_color = self.LIVE_PHASE_COLORS.get(phase)
                if not phase_label or not phase_color:
                    continue
                segment_start = sample[0]
                next_time = samples[index + 1][0] if index + 1 < len(samples) else now
                if next_time - segment_start > gap_seconds:
                    segment_end = segment_start + min(gap_seconds, poll_interval * 1.5)
                else:
                    segment_end = next_time
                segment_end = min(now, segment_end)
                if segment_end <= segment_start:
                    continue
                if (
                    phase_segments
                    and phase_segments[-1][2:] == (phase_label, phase_color)
                    and abs(phase_segments[-1][1] - segment_start) < 0.001
                ):
                    previous = phase_segments[-1]
                    phase_segments[-1] = (previous[0], segment_end, phase_label, phase_color)
                else:
                    phase_segments.append((segment_start, segment_end, phase_label, phase_color))
            for segment_start, segment_end, phase_label, phase_color in phase_segments:
                x_start = left + (right - left) * max(0.0, (segment_start - window_start) / window_seconds)
                x_end = left + (right - left) * max(0.0, (segment_end - window_start) / window_seconds)
                segment_width = max(1.0, x_end - x_start)
                self._set_source(cr, self.CARD)
                cr.rectangle(x_start, phase_top, segment_width, phase_height)
                cr.fill()
                self._set_source(cr, getattr(self, phase_color))
                cr.rectangle(x_start, phase_top, segment_width, 3)
                cr.fill()
                label_layout = area.create_pango_layout(phase_label)
                label_layout.set_font_description(chart_font(8))
                label_width, _ = label_layout.get_pixel_size()
                if segment_width >= label_width + 8:
                    draw_label(
                        phase_label,
                        x_start + (segment_width - label_width) / 2,
                        phase_top + 2,
                        size=8,
                        color=self.MUTED,
                    )
            self._set_source(cr, self.BORDER)
            cr.set_line_width(0.7)
            for grid_y in (top, (top + bottom) / 2, bottom):
                cr.move_to(left, grid_y)
                cr.line_to(right, grid_y)
            cr.stroke()
            draw_label("100", 4, top, size=8, color=self.MUTED)
            draw_label("0", 23, bottom - 8, size=8, color=self.MUTED)
            observed = sum(sample[5] is not None for sample in samples)
            draw_series(5, self.GREEN, False, top, bottom, 100.0)
            draw_time_labels(left, right, height - 12)
            if observed < 2:
                draw_label(
                    self.labels["live_chart_insufficient"],
                    left + 8,
                    (top + bottom) / 2,
                    size=8,
                    color=self.MUTED,
                )
        cr.set_dash(())
        return False

    @classmethod
    def _set_source(cls, cr: Any, color: str) -> None:
        cr.set_source_rgba(*cls._hex_rgba(color))

    @staticmethod
    def _rounded_path(cr: Any, x: float, y: float, width: float, height: float, radius: float) -> None:
        radius = min(radius, width / 2, height / 2)
        cr.new_sub_path()
        cr.arc(x + width - radius, y + radius, radius, -math.pi / 2, 0)
        cr.arc(x + width - radius, y + height - radius, radius, 0, math.pi / 2)
        cr.arc(x + radius, y + height - radius, radius, math.pi / 2, math.pi)
        cr.arc(x + radius, y + radius, radius, math.pi, 3 * math.pi / 2)
        cr.close_path()

    def _rounded_box(
        self,
        cr: Any,
        x: float,
        y: float,
        width: float,
        height: float,
        fill: str,
        outline: str | None = None,
        radius: float = 7,
        outline_width: float = 1,
    ) -> None:
        self._rounded_path(cr, x, y, width, height, radius)
        self._set_source(cr, fill)
        cr.fill_preserve()
        if outline:
            self._set_source(cr, outline)
            cr.set_line_width(outline_width)
            cr.stroke()
        else:
            cr.new_path()

    def _palette_box(
        self,
        cr: Any,
        x: float,
        y: float,
        width: float,
        height: float,
        colors: tuple[tuple[int, int, int], ...],
        radius: float,
    ) -> None:
        """Paint a smooth ACE multicolor gradient clipped to the rounded swatch."""
        if not colors:
            return
        cr.save()
        self._rounded_path(cr, x, y, width, height, radius)
        cr.clip()
        samples_per_transition = max(1, math.ceil(width * 2 / (len(colors) - 1)))
        samples = _gradient_color_samples(colors, samples_per_transition)
        band_width = width / len(samples)
        for index, color in enumerate(samples):
            self._set_source(cr, self._filament_surface(color))
            cr.rectangle(x + index * band_width, y, band_width + 0.5, height)
            cr.fill()
        cr.restore()

    def _stroke_rounded_box(
        self,
        cr: Any,
        x: float,
        y: float,
        width: float,
        height: float,
        color: str,
        radius: float,
        line_width: float,
        dashed: bool = False,
        dash_offset: float = 0.0,
    ) -> None:
        if dashed:
            cr.save()
        self._rounded_path(cr, x, y, width, height, radius)
        self._set_source(cr, color)
        cr.set_line_width(line_width)
        if dashed:
            cr.set_dash((3, 2), dash_offset)
        cr.stroke()
        if dashed:
            cr.restore()

    def _draw_ace_activity_marker(self, cr: Any, x: float, y: float, phase: str) -> None:
        """Draw an operation-specific badge beside an active spool."""
        if phase not in {"feeding", "unfeeding", "nozzle_purging", "flow_calibration"}:
            return
        badge = 14
        self._rounded_box(cr, x, y, badge, badge, self.PANEL, self.AMBER, radius=5)
        center_x = x + badge / 2
        center_y = y + badge / 2
        if phase == "flow_calibration":
            cr.save()
            self._set_source(cr, self.AMBER)
            cr.set_line_width(1.2)
            cr.arc(center_x, center_y, 3.2, 0, math.tau)
            cr.move_to(center_x - 5, center_y)
            cr.line_to(center_x - 2, center_y)
            cr.move_to(center_x + 2, center_y)
            cr.line_to(center_x + 5, center_y)
            cr.move_to(center_x, center_y - 5)
            cr.line_to(center_x, center_y - 2)
            cr.move_to(center_x, center_y + 2)
            cr.line_to(center_x, center_y + 5)
            cr.stroke()
            cr.restore()
            return
        if phase == "nozzle_purging":
            cr.save()
            self._set_source(cr, self.AMBER)
            cr.set_line_width(1.3)
            cr.new_path()
            cr.move_to(center_x - 3.5, center_y - 4)
            cr.line_to(center_x + 3.5, center_y - 4)
            cr.line_to(center_x + 1.8, center_y)
            cr.line_to(center_x - 1.8, center_y)
            cr.close_path()
            cr.stroke()
            cr.arc(center_x, center_y + 3, 1.2, 0, math.tau)
            cr.stroke()
            cr.restore()
            return
        direction = -1 if phase == "feeding" else 1
        tip_y = center_y + direction * 3
        stem_y = center_y - direction * 3
        cr.save()
        self._set_source(cr, self.AMBER)
        cr.set_line_width(1.5)
        cr.new_path()
        cr.move_to(center_x, stem_y)
        cr.line_to(center_x, tip_y)
        cr.move_to(center_x - 2.5, tip_y - direction * 2.5)
        cr.line_to(center_x, tip_y)
        cr.line_to(center_x + 2.5, tip_y - direction * 2.5)
        cr.stroke()
        cr.restore()

    def _draw_nozzle_activity(self, cr: Any, x: float, y: float) -> None:
        """Pulse a small nozzle mark while a fresh purge event is active."""
        pulse = 0.5 + 0.5 * math.sin(self._clock() * math.tau / 1.4) if self._animations_enabled() else 0.5
        cr.save()
        self._set_source(cr, self.AMBER)
        cr.set_line_width(1.3)
        cr.new_path()
        cr.move_to(x - 5, y - 3)
        cr.line_to(x + 5, y - 3)
        cr.move_to(x - 3, y - 3)
        cr.line_to(x - 1.5, y + 1)
        cr.line_to(x + 1.5, y + 1)
        cr.line_to(x + 3, y - 3)
        cr.stroke()
        cr.arc(x, y + 4, 1.2 + pulse * 1.4, 0, math.tau)
        cr.fill()
        cr.restore()

    def _draw_ace_drying_icon(self, cr: Any, x: float, y: float) -> None:
        """Draw restrained rising heat waves for an ACE drying cycle."""
        phase = self._clock() * math.tau / 2.2 if self._animations_enabled() else 0.0
        cr.save()
        self._set_source(cr, self.AMBER)
        cr.set_line_width(1.1)
        for column in range(3):
            cr.new_path()
            base_x = x + (column - 1) * 3
            cr.move_to(base_x, y + 5)
            for step in range(1, 5):
                vertical = step * 2.2
                horizontal = math.sin(phase + column * 0.7 + step * 0.8) * 0.9
                cr.line_to(base_x + horizontal, y + 5 - vertical)
            cr.stroke()
        cr.restore()

    def _text(
        self,
        cr: Any,
        text: str,
        x: float,
        y: float,
        size: int,
        color: str,
        *,
        bold: bool = False,
        anchor: str = "nw",
        width: int | None = None,
        align_center: bool = False,
        ellipsize_mode: Any | None = None,
    ) -> None:
        layout = self.area.create_pango_layout(str(text))
        description = layout.get_font_description()
        if description is None:
            description = self.Pango.FontDescription()
        else:
            description = description.copy()
        description.set_size(size * self.Pango.SCALE)
        description.set_weight(self.Pango.Weight.BOLD if bold else self.Pango.Weight.NORMAL)
        layout.set_font_description(description)
        if width is not None:
            layout.set_width(width * self.Pango.SCALE)
            layout.set_ellipsize(self.Pango.EllipsizeMode.END if ellipsize_mode is None else ellipsize_mode)
            if align_center:
                layout.set_alignment(self.Pango.Alignment.CENTER)
        pixel_width, pixel_height = layout.get_pixel_size()
        if anchor in ("center", "e", "ne"):
            x -= pixel_width / (2 if anchor == "center" else 1)
        if anchor in ("center", "e"):
            y -= pixel_height / 2
        elif anchor == "s":
            y -= pixel_height
        self._set_source(cr, color)
        cr.move_to(x, y)
        self.PangoCairo.show_layout(cr, layout)

    def _draw_progress_label(self, cr: Any, text: str, bar: Any, progress_width: float) -> None:
        label_x, label_y = self.G.PROGRESS_LABEL_CENTER
        if progress_width > 0:
            cr.save()
            cr.rectangle(bar.x, bar.y, min(progress_width, bar.width), bar.height)
            cr.clip()
            self._text(
                cr,
                text,
                label_x,
                label_y,
                22,
                self.PROGRESS_TEXT,
                bold=True,
                anchor="center",
            )
            cr.restore()

        track_x = bar.x + max(0, min(progress_width, bar.width))
        track_width = max(0, bar.x + bar.width - track_x)
        if track_width > 0:
            cr.save()
            cr.rectangle(track_x, bar.y, track_width, bar.height)
            cr.clip()
            self._text(
                cr,
                text,
                label_x,
                label_y,
                22,
                self.TEXT,
                bold=True,
                anchor="center",
            )
            cr.restore()

    def _eta_subline(self) -> str:
        estimate = getattr(self, "_eta_display", EtaEstimate())
        if (
            estimate.expected_seconds is not None
            and estimate.minimum_seconds is not None
            and estimate.maximum_seconds is not None
        ):
            minimum = self._display_duration(duration(estimate.minimum_seconds / 60))
            maximum = self._display_duration(duration(estimate.maximum_seconds / 60))
            if estimate.state == "paused":
                return self.labels["eta_paused_range"].format(minimum=minimum, maximum=maximum)
            key = "eta_osd_range_low" if estimate.confidence == "low" else "eta_osd_range"
            return self.labels[key].format(minimum=minimum, maximum=maximum)
        return ""

    def _eta_metric_card(self, printer_remaining: Any) -> tuple[str, str]:
        estimate = getattr(self, "_eta_display", EtaEstimate())
        if estimate.expected_seconds is None or estimate.minimum_seconds is None or estimate.maximum_seconds is None:
            return self.labels["remaining"], self._display_duration(printer_remaining)
        minimum = self._display_duration(duration(estimate.minimum_seconds / 60))
        maximum = self._display_duration(duration(estimate.maximum_seconds / 60))
        label = self.labels["remaining_osd"]
        value = self.labels["eta_metric_range_low" if estimate.confidence == "low" else "eta_metric_range"]
        return label, value.format(minimum=minimum, maximum=maximum)

    def _draw_printer_icon(self, cr: Any, x: float, y: float) -> None:
        self._rounded_box(cr, x - 10, y - 10, 20, 20, self.CARD, self.BORDER, 10)
        self._set_source(cr, self.ACCENT)
        cr.rectangle(x - 6, y - 3, 12, 9)
        cr.fill()
        self._set_source(cr, self.PANEL)
        cr.rectangle(x - 4, y - 7, 8, 5)
        cr.fill_preserve()
        self._set_source(cr, self.ACCENT)
        cr.set_line_width(1)
        cr.stroke()
        self._set_source(cr, self.PANEL)
        cr.rectangle(x - 3, y + 1, 6, 1)
        cr.fill()
        self._set_source(cr, self.GREEN)
        cr.arc(x + 4, y + 5, 1.5, 0, math.tau)
        cr.fill()

    def _draw_history_icon(self, cr: Any, x: float, y: float) -> None:
        """Draw a clock face for the print-history action."""
        self._set_source(cr, self.MUTED)
        cr.set_line_width(1.4)
        cr.new_path()
        cr.arc(x, y, 6, 0, math.tau)
        cr.stroke()
        cr.new_path()
        cr.move_to(x, y - 3)
        cr.line_to(x, y)
        cr.line_to(x + 2.5, y + 1.5)
        cr.stroke()

    def _draw_controls_icon(self, cr: Any, x: float, y: float) -> None:
        """Draw familiar sliders for printer controls."""
        self._set_source(cr, self.MUTED)
        cr.set_line_width(1.4)
        for offset, knob in ((-5, -2), (0, 3), (5, -1)):
            cr.new_path()
            cr.move_to(x - 6, y + offset)
            cr.line_to(x + 6, y + offset)
            cr.stroke()
            cr.new_path()
            cr.arc(x + knob, y + offset, 1.8, 0, math.tau)
            cr.stroke()

    def _draw_settings_icon(self, cr: Any, x: float, y: float) -> None:
        """Draw a compact settings gear with consistent Cairo strokes."""
        self._set_source(cr, self.MUTED)
        cr.set_line_width(1.4)
        for angle in range(0, 360, 45):
            radians = math.radians(angle)
            cr.new_path()
            cr.move_to(x + 4.2 * math.cos(radians), y + 4.2 * math.sin(radians))
            cr.line_to(x + 6.5 * math.cos(radians), y + 6.5 * math.sin(radians))
            cr.stroke()
        cr.new_path()
        cr.arc(x, y, 4.3, 0, math.tau)
        cr.stroke()
        cr.new_path()
        cr.arc(x, y, 1.8, 0, math.tau)
        cr.stroke()

    def _draw_speed_icon(self, cr: Any, x: float, y: float) -> None:
        """Draw a compact speedometer that remains legible at HUD scale."""
        self._set_source(cr, self.MUTED)
        cr.set_line_width(1.4)
        cr.new_path()
        cr.arc(x, y + 2, 7, math.pi, math.tau)
        cr.move_to(x - 7, y + 2)
        cr.line_to(x + 7, y + 2)
        cr.stroke()
        for angle in (math.pi + 0.45, 1.5 * math.pi, math.tau - 0.45):
            inner_x = x + 5.4 * math.cos(angle)
            inner_y = y + 2 + 5.4 * math.sin(angle)
            outer_x = x + 7.0 * math.cos(angle)
            outer_y = y + 2 + 7.0 * math.sin(angle)
            cr.move_to(inner_x, inner_y)
            cr.line_to(outer_x, outer_y)
        cr.stroke()
        self._set_source(cr, self.ACCENT)
        cr.set_line_width(1.6)
        cr.move_to(x, y + 2)
        cr.line_to(x + 4.5, y - 2.5)
        cr.stroke()
        cr.arc(x, y + 2, 1.3, 0, math.tau)
        cr.fill()

    def _status_color(self, status: str) -> str:
        lowered = status.lower()
        if any(
            token in lowered
            for token in (
                "печат",
                "онлайн",
                "готов",
                "заверш",
                "print",
                "ready",
                "finish",
                "complete",
            )
        ):
            return self.GREEN
        if any(token in lowered for token in ("пауз", "занят", "отмен", "paused", "busy", "cancel")):
            return self.AMBER
        if any(token in lowered for token in ("связ", "нет", "офлайн", "ошиб", "error", "failed", "offline")):
            return self.RED
        return self.ACCENT_LABEL

    def _display_status(self, status: str) -> str:
        labels = {
            "Подключение…": "connecting",
            "Онлайн": "online",
            "Связь потеряна": "no_connection",
            "Нет связи": "no_connection",
            "Печать": "printing",
            "Завершено": "finished",
            "Отменено": "cancelled",
            "Пауза": "paused",
            "Занят": "busy",
            "Ошибка": "error",
            "Офлайн": "offline",
            "Готов": "ready",
        }
        return self.labels[labels[status]] if status in labels else self.labels["busy"]

    def _display_phase(self, phase: str) -> str:
        """Translate a normalized telemetry phase without leaking raw English."""
        return self.labels.get(f"phase_{phase}", "") if phase else ""

    def _display_ace_status(self, status: Any) -> str:
        """Build a compact localized ACE state line for one box."""
        state = getattr(status, "state", "ready")
        label = self.labels.get(f"ace_{state}", self.labels.get(f"phase_{state}", ""))
        if not label:
            return ""
        if state == "ready":
            return label
        parts = [label]
        target = getattr(status, "target", "—")
        remaining = getattr(status, "remaining", "—")
        humidity = getattr(status, "humidity", "—")
        if target != "—":
            parts.append(target)
        if remaining != "—":
            parts.append(self._display_duration(remaining))
        if state == "drying" and humidity != "—":
            parts.append(humidity)
        return " · ".join(parts)

    def _display_speed(self, speed: str) -> str:
        labels = {"SILENT": "silent", "STANDARD": "standard", "SPORT": "sport"}
        return self.labels[labels[speed]] if speed in labels else "—"

    def _display_duration(self, value: str) -> str:
        """Use a language-neutral compact day suffix in the HUD."""
        if self.language == "en":
            return value.replace("д ", "d ").replace(" days, ", "d ")
        return value.replace(" days, ", "д ")

    def _display_error(self, snapshot: Snapshot) -> str:
        if snapshot.status in ("Нет связи", "Связь потеряна"):
            error_keys = {
                "missing_ip": "missing_ip",
                "missing_cloud_token": "missing_cloud_token",
            }
            key = error_keys.get(snapshot.error or "")
            return self.labels[key] if key else self.labels["connection_error"]
        if snapshot.error_message or snapshot.error_code is not None:
            code = f" [{snapshot.error_code}]" if snapshot.error_code is not None else ""
            reason = printer_reason(snapshot, self.labels)
            if reason == str(snapshot.error_code):
                reason = ""
            reason = reason or snapshot.error_message or "—"
            return f"{self.labels['error']}{code}: {reason}"
        return ""

    def _pause_reason(self, snapshot: Snapshot) -> str:
        if snapshot.status != "Пауза":
            return ""
        reason = printer_reason(snapshot, self.labels)
        if not reason:
            return ""
        if reason in {self.labels["reason_user_paused"], self.labels["reason_user_stopped"]}:
            return reason
        return f"{self.labels['reason_prefix']}: {reason}"

    def _job_header(self, snapshot: Snapshot) -> tuple[str, str]:
        """Return a plain-language title and hint for the first dashboard row."""
        job = str(snapshot.job or "").strip()
        has_job = bool(job and job != "—")
        status = snapshot.status
        if status in ("Нет связи", "Связь потеряна", "Офлайн"):
            title = OSD._fit_job(job) if has_job else self.labels["disconnected_title"]
            return title, self.labels["disconnected_hint"]
        if status == "Подключение…":
            title = OSD._fit_job(job) if has_job else self.labels["connecting_title"]
            return title, self.labels["connecting_hint"]
        if snapshot.error_message or snapshot.error_code is not None:
            title = OSD._fit_job(job) if has_job else self.labels["error"]
            return title, self._display_error(snapshot) or self.labels["error"]
        if has_job:
            parts = []
            phase_text = self._display_phase(snapshot.phase)
            pause_reason = self._pause_reason(snapshot)
            if phase_text and not pause_reason:
                parts.append(phase_text)
            if pause_reason:
                parts.append(pause_reason)
            if not (snapshot.ace_details or snapshot.ace_boxes):
                feed_activity = self._feed_activity()
                if feed_activity:
                    parts.append(feed_activity)
            print_time = self._display_duration(snapshot.print_time)
            if print_time != "—":
                parts.append(f"{self.labels['print_time']}: {print_time}")
            return OSD._fit_job(job), " · ".join(parts) or self.labels["active_hint"]

        if status in ("Печать", "Пауза", "Занят"):
            pause_reason = self._pause_reason(snapshot)
            phase_text = self._display_phase(snapshot.phase) or self.labels["active_hint"]
            parts = [] if pause_reason else [phase_text]
            if pause_reason:
                parts.append(pause_reason)
            if not (snapshot.ace_details or snapshot.ace_boxes):
                feed_activity = self._feed_activity()
                if feed_activity:
                    parts.append(feed_activity)
            return self.labels["active_title"], " · ".join(parts)
        if status == "Завершено":
            return self.labels["finished_title"], self.labels["finished_hint"]
        if status == "Отменено":
            return self.labels["cancelled_title"], self.labels["cancelled_hint"]
        if not (snapshot.ace_details or snapshot.ace_boxes):
            feed_activity = self._feed_activity()
            if feed_activity:
                return self.labels["active_title"], feed_activity
        return self.labels["idle_title"], self.labels["idle_hint"]

    def _set_area_tooltip(self, tooltip: str) -> None:
        if tooltip != self._area_tooltip:
            self._area_tooltip = tooltip
            self.area.set_tooltip_text(tooltip)

    def _update_freshness(self) -> tuple[str, str]:
        reason = ""
        if self.snapshot.status in ("Нет связи", "Связь потеряна"):
            reason = self.labels["stale_connection"]
        elif self.snapshot.error_message or self.snapshot.error_code is not None:
            reason = self.labels["stale_printer"]
        elif self.snapshot.status == "Подключение…":
            reason = self.labels["stale_waiting"]
        if self._last_snapshot_at is None:
            suffix = f" · {reason}" if reason else ""
            return f"{self.labels['freshness']}: —{suffix}", self.MUTED
        now = self._clock()
        age = max(0, int(now - self._last_snapshot_at))
        suffix = "с" if self.language == "ru" else "s"
        fresh_limit = max(5, self.args.poll)
        stale_limit = max(10, self.args.poll * 2)
        color = self.GREEN if age <= fresh_limit else self.AMBER if age <= stale_limit else self.RED
        partial_stale = self._critical_telemetry_stale(now) and color != self.RED and not reason
        if partial_stale and color == self.GREEN:
            color = self.AMBER
        reason_suffix = f" · {reason}" if reason and color != self.GREEN else ""
        stale_suffix = f" · {self.labels['telemetry_partial_stale']}" if partial_stale else ""
        return f"{self.labels['freshness']}: {age}{suffix}{reason_suffix}{stale_suffix}", color

    def _critical_telemetry_stale(self, now: float | None = None) -> bool:
        if self.args.mode != "lan" or self._last_snapshot_at is None:
            return False
        received = dict(self.snapshot.report_received_at)
        critical_kinds = {"info", "tempature"}
        if self.snapshot.ace_details or self.snapshot.ace_boxes:
            critical_kinds.add("multiColorBox")
        stale_limit = max(10.0, float(self.args.poll) * 2)
        current_time = self._clock() if now is None else now
        return any(kind in received and current_time - received[kind] > stale_limit for kind in critical_kinds)

    def _fresh_ace_box_activities(self) -> tuple[tuple[Any, str, int], ...]:
        current_time = self._clock()
        activities = []
        for box in tuple(getattr(self.snapshot, "ace_details", ()) or ())[: self.G.ACE_MAX_UNITS]:
            phase = str(getattr(box, "feed_phase", "") or "")
            received_at = getattr(box, "feed_activity_received_at", 0.0)
            try:
                received_at = float(received_at)
                slot_index = int(getattr(box, "feed_slot", -1))
            except (TypeError, ValueError, OverflowError):
                continue
            if (
                phase not in {"feeding", "unfeeding"}
                or received_at <= 0
                or current_time - received_at > self.FEED_ACTIVITY_SECONDS
                or not 0 <= slot_index < 4
                or not self._snapshot_allows_feed_activity(phase)
            ):
                continue
            activities.append((box, phase, slot_index))
        return tuple(activities)

    def _feed_event_ace_box(self, event: Any, source: str) -> Any | None:
        """Resolve an event to an ACE box only from matching reported identity."""
        if source not in {"", "ace", "multi_color_box", "multicolorbox", "current_filament"}:
            return None
        if not source and event.feed_unit is None:
            return None
        boxes = tuple(self.snapshot.ace_details or ())[: self.G.ACE_MAX_UNITS]
        by_id = None
        if event.feed_box is not None:
            matches = [box for box in boxes if getattr(box, "box_id", None) == event.feed_box]
            if len(matches) != 1:
                return None
            by_id = matches[0]
        by_unit = None
        if event.feed_unit is not None:
            matches = []
            for fallback, box in enumerate(boxes, start=1):
                try:
                    unit = int(getattr(box, "index", fallback))
                except (TypeError, ValueError, OverflowError):
                    continue
                if unit == event.feed_unit:
                    matches.append(box)
            if len(matches) != 1:
                return None
            by_unit = matches[0]
        if by_id is not None and by_unit is not None and by_id is not by_unit:
            return None
        return by_id or by_unit

    def _feed_activity(self) -> str:
        ace_activities = self._fresh_ace_box_activities()
        if ace_activities:
            lines = []
            for box, phase, slot_index in ace_activities:
                try:
                    unit = int(getattr(box, "index", 0))
                except (TypeError, ValueError, OverflowError):
                    continue
                parts = [self.labels["event_extrude" if phase == "feeding" else "event_retract"]]
                parts.extend((f"ACE {unit}", f"{self.labels['event_slot']} {slot_index + 1}"))
                slot = next(
                    (item for item in (getattr(box, "slots", ()) or ()) if getattr(item, "index", None) == slot_index),
                    None,
                )
                material = str(getattr(slot, "material", "") or "").strip() if slot is not None else ""
                if material not in {"", "—", "-"}:
                    parts.append(material)
                lines.append(" · ".join(parts))
            if lines:
                return " / ".join(lines)

        event = self.snapshot.last_event
        if event is None or event.received_at <= 0 or self._clock() - event.received_at > self.FEED_ACTIVITY_SECONDS:
            return ""
        phases = {"feeding", "unfeeding", "nozzle_purging"}
        source = event.feed_source.strip().lower().replace("-", "_")
        known_sources = {
            "ace",
            "multi_color_box",
            "multicolorbox",
            "external",
            "extfilbox",
            "external_filament",
            "current_filament",
        }
        has_feed_signal = (
            event.filament_step or bool(event.feed_source) or event.feed_slot is not None or event.phase in phases
        )
        if event.kind not in {"print", "multiColorBox", "extfilbox"} or not has_feed_signal:
            return ""
        if event.phase in phases and self._fresh_feed_event_phase() != event.phase:
            return ""
        if source and source not in known_sources:
            return ""

        raw_state = str(event.state or "").strip().lower().replace("-", "_").replace(" ", "_")
        operation_label = {
            "extrude": "event_extrude",
            "extruding": "event_extrude",
            "filament_extrude": "event_extrude",
            "filament_extruding": "event_extrude",
            "ace_filament_feeding": "event_extrude",
            "extfilbox_filament_feeding": "event_extrude",
            "retract": "event_retract",
            "retracting": "event_retract",
            "filament_retract": "event_retract",
            "filament_retracting": "event_retract",
            "filament_unfeeding": "event_retract",
            "ace_filament_unfeeding": "event_retract",
            "ace_filament_retracting": "event_retract",
            "extfilbox_filament_unfeeding": "event_retract",
            "nozzle_purging": "event_nozzle_purge",
            "purging": "event_nozzle_purge",
            "nozzle_wiping": "event_nozzle_purge",
        }.get(raw_state)
        phase = (
            self.labels[operation_label]
            if operation_label
            else self._display_phase(event.phase)
            if event.phase in phases
            else self.labels["event_filament_feed"]
        )
        parts = [phase]
        box = self._feed_event_ace_box(event, source)
        unit = getattr(box, "index", None) if box is not None else None
        slot_index = event.feed_slot
        marker_spools = self._ace_activity_markers() if slot_index is None else {}
        if len(marker_spools) == 1:
            (marker_unit, marker_slot), _marker_phase = next(iter(marker_spools.items()))
            if box is None:
                for fallback, item in enumerate(self.snapshot.ace_details or (), start=1):
                    try:
                        item_unit = int(getattr(item, "index", fallback))
                    except (TypeError, ValueError, OverflowError):
                        continue
                    if item_unit == marker_unit:
                        box = item
                        break
            unit = marker_unit
            slot_index = marker_slot
        display_source = "ace" if not source and marker_spools else source
        if display_source in {"ace", "multi_color_box", "multicolorbox", "current_filament"}:
            parts.append(f"ACE {unit}" if unit is not None else self.labels["event_source_ace"])
        elif display_source in {"external", "extfilbox", "external_filament"}:
            parts.append(self.labels["event_source_external"])
        elif unit is not None:
            parts.append(f"{self.labels['event_unit']} {unit}")
        if slot_index is not None:
            parts.append(f"{self.labels['event_slot']} {slot_index + 1}")
            material = self._feed_event_material(event, display_source, box=box, slot_index=slot_index)
            if material:
                parts.append(material)
        return " · ".join(parts)

    def _ace_activity_markers(self) -> dict[tuple[int, int], str]:
        """Return ACE slots with a fresh, unambiguous filament activity."""
        boxes = tuple(self.snapshot.ace_details or ())[: self.G.ACE_MAX_UNITS]
        if not boxes:
            return {}

        activity_markers = {}
        for box, phase, slot_index in self._fresh_ace_box_activities():
            try:
                unit = int(getattr(box, "index", 0))
            except (TypeError, ValueError, OverflowError):
                continue
            if unit > 0:
                activity_markers[(unit, slot_index)] = phase

        event = self.snapshot.last_event
        event_is_fresh = self._fresh_feed_event_phase() != ""

        def box_unit(box: Any, fallback: int) -> int:
            try:
                return int(getattr(box, "index", fallback))
            except (TypeError, ValueError, OverflowError):
                return fallback

        raw_state = ""
        if event is not None:
            raw_state = str(event.state or event.job_state or "").strip().lower().replace("-", "_").replace(" ", "_")
        is_explicit_extrude = raw_state in {
            "extrude",
            "extruding",
            "filament_extrude",
            "filament_extruding",
            "ace_filament_feeding",
            "extfilbox_filament_feeding",
        }

        if event is not None and event_is_fresh and event.phase in {"feeding", "unfeeding", "nozzle_purging"}:
            source = str(event.feed_source or "").strip().lower().replace("-", "_")
            if source in {"external", "extfilbox", "external_filament", "printer_feeder"}:
                return activity_markers

            target_box = self._feed_event_ace_box(event, source)
            if target_box is None and source in {"ace", "multi_color_box", "multicolorbox"}:
                if len(boxes) == 1 and event.feed_unit is None and event.feed_box is None:
                    target_box = boxes[0]
            elif target_box is None and not source and len(boxes) == 1:
                target_box = boxes[0]

            if event.feed_slot is not None:
                if target_box is None or not 0 <= event.feed_slot < 4:
                    return activity_markers
                return {**activity_markers, (box_unit(target_box, 1), event.feed_slot): event.phase}

            # Unfeed and purge reports usually omit the slot. Use the selected
            # slot only when the event scopes an ACE unit or one slot is active.
            def selected_slot(box: Any) -> int | None:
                try:
                    slot = int(getattr(box, "loaded_slot", -1))
                except (TypeError, ValueError, OverflowError):
                    return None
                return slot if 0 <= slot < 4 else None

            if event.phase in {"unfeeding", "nozzle_purging"} or is_explicit_extrude:
                if target_box is not None:
                    slot = selected_slot(target_box)
                    if slot is not None:
                        return {**activity_markers, (box_unit(target_box, 1), slot): event.phase}
                    return activity_markers
                candidates = [
                    (box_unit(box, fallback), slot)
                    for fallback, box in enumerate(boxes, start=1)
                    if (slot := selected_slot(box)) is not None
                ]
                if len(candidates) == 1:
                    unit, slot = candidates[0]
                    return {**activity_markers, (unit, slot): event.phase}
            return activity_markers

        if (
            self.snapshot.phase != "flow_calibration"
            or not self._snapshot_is_fresh()
            or self._activity_snapshot_is_terminal()
        ):
            return activity_markers
        active_slots: list[tuple[int, int]] = []
        unresolved_slot = False
        for fallback, box in enumerate(boxes, start=1):
            try:
                slot_index = int(getattr(box, "loaded_slot", -1))
            except (TypeError, ValueError, OverflowError):
                continue
            if slot_index < 0:
                continue
            if slot_index >= 4:
                unresolved_slot = True
                continue
            unit = box_unit(box, fallback)
            if not any(getattr(slot, "index", None) == slot_index for slot in (getattr(box, "slots", ()) or ())):
                unresolved_slot = True
                continue
            active_slots.append((unit, slot_index))
        if unresolved_slot or len(active_slots) != 1:
            return activity_markers
        unit, slot = active_slots[0]
        return {**activity_markers, (unit, slot): "flow_calibration"}

    def _feed_event_material(
        self,
        event: Any,
        source: str,
        *,
        box: Any | None = None,
        slot_index: int | None = None,
    ) -> str:
        """Resolve an explicitly reported ACE feed to its known slot material."""
        box = box or self._feed_event_ace_box(event, source)
        if box is None:
            return ""
        slot = next(
            (
                item
                for item in (getattr(box, "slots", ()) or ())
                if getattr(item, "index", None) == (event.feed_slot if slot_index is None else slot_index)
            ),
            None,
        )
        material = str(getattr(slot, "material", "") or "").strip() if slot is not None else ""
        return material if material not in {"", "—", "-"} else ""

    def _calibration_spool_activity(self) -> str:
        """Name the spool used by flow calibration only when one ACE slot is explicit."""
        if (
            self.snapshot.phase != "flow_calibration"
            or not self._snapshot_is_fresh()
            or self._activity_snapshot_is_terminal()
        ):
            return ""
        active: list[tuple[Any, Any, int]] = []
        unresolved_active_slot = False
        for fallback_index, box in enumerate(self.snapshot.ace_details or (), start=1):
            try:
                slot_index = int(getattr(box, "loaded_slot", -1))
            except (TypeError, ValueError, OverflowError):
                continue
            if slot_index < 0:
                continue
            slot = next(
                (item for item in (getattr(box, "slots", ()) or ()) if getattr(item, "index", None) == slot_index),
                None,
            )
            if slot is None:
                unresolved_active_slot = True
                continue
            try:
                unit = int(getattr(box, "index", fallback_index))
            except (TypeError, ValueError, OverflowError):
                unit = fallback_index
            active.append((box, slot, unit))
        if unresolved_active_slot or len(active) != 1:
            return ""
        _box, slot, unit = active[0]
        try:
            slot_number = int(getattr(slot, "index", -1)) + 1
        except (TypeError, ValueError, OverflowError):
            return ""
        if slot_number <= 0:
            return ""
        parts = [f"ACE {unit}", f"{self.labels['event_slot']} {slot_number}"]
        material = str(getattr(slot, "material", "") or "").strip()
        if material not in {"", "—", "-"}:
            parts.append(material)
        return f"{self.labels['calibration_spool']}: " + " · ".join(parts)

    def _camera_stream_stalled(self, now: float | None = None) -> bool:
        if not self.args.camera or not self._camera_frame_times:
            return False
        current_time = self._clock() if now is None else now
        return current_time - self._camera_frame_times[-1] > self.CAMERA_STALL_SECONDS

    def _filament_surface(self, color: tuple[int, int, int] | None) -> str:
        return OSD._filament_surface(color)

    def _surface_text(self, surface: str) -> str:
        return OSD._surface_text(surface)

    def _slot_outline(self, color: tuple[int, int, int] | None) -> str:
        return OSD._slot_outline(color)

    def _draw(self, _area: Any, cr: Any) -> bool:
        snapshot = self.snapshot
        feed_activity = self._feed_activity()
        ace_activity_markers = self._ace_activity_markers()
        ace, panel, camera, camera_hint_y, height = self._display_layout()
        cr.save()
        # cairo.OPERATOR_CLEAR is 0; use it directly because PyCairo is optional
        # in the application venv even though GTK exposes Cairo contexts.
        cr.set_operator(0)
        cr.paint()
        cr.restore()
        self._rounded_box(cr, panel.x, panel.y, panel.width, panel.height, self.PANEL, self.BORDER, self.PANEL_RADIUS)
        self._draw_printer_icon(cr, 30, self.G.HEADER_CENTER_Y)
        printer_name = printer_display_name(self.snapshot, "Kobra S1")
        name_width_limit = self.G.MODE_BADGE.x - self.G.HEADER_BRAND_X - self.G.MODE_BADGE_GAP
        name_layout = self.area.create_pango_layout(printer_name)
        name_font = name_layout.get_font_description()
        if name_font is None:
            name_font = self.Pango.FontDescription()
        else:
            name_font = name_font.copy()
        name_font.set_size(12 * self.Pango.SCALE)
        name_font.set_weight(self.Pango.Weight.BOLD)
        name_layout.set_font_description(name_font)
        measured_name_width = name_layout.get_pixel_size()[0]
        visible_name_width = min(measured_name_width, name_width_limit)
        self._text(
            cr,
            printer_name,
            self.G.HEADER_BRAND_X,
            23,
            12,
            self.TEXT,
            bold=True,
            width=name_width_limit,
        )
        mode = "cloud" if self.args.mode == "cloud" else "lan"
        mode_badge = self.G.MODE_BADGE
        mode_badge_x = min(
            mode_badge.x,
            math.ceil((self.G.HEADER_BRAND_X + visible_name_width + self.G.MODE_BADGE_GAP) / self.G.UNIT) * self.G.UNIT,
        )
        self._rounded_box(
            cr,
            mode_badge_x,
            mode_badge.y,
            mode_badge.width,
            mode_badge.height,
            self.palette.SURFACE_ACCENT,
            self.BORDER,
            self.PILL_RADIUS,
        )
        self._text(
            cr,
            self.labels[f"mode_indicator_{mode}"],
            mode_badge_x + mode_badge.width / 2,
            mode_badge.y + mode_badge.height / 2,
            8,
            self.ACCENT_LABEL,
            bold=True,
            anchor="center",
        )
        self._draw_history_icon(cr, 306, self.G.HEADER_CENTER_Y)
        self._draw_settings_icon(cr, 350, self.G.HEADER_CENTER_Y)
        self._text(cr, "×", 490, self.G.HEADER_CENTER_Y, 14, self.MUTED, anchor="center")

        has_error = bool(snapshot.error_message or snapshot.error_code is not None)
        status_text = self.labels["error"] if has_error else self._display_status(snapshot.status)
        status_color = self.RED if has_error else self._status_color(snapshot.status)
        status_surface = OSD._status_surface(status_color)
        status = self.G.STATUS
        self._rounded_box(
            cr, status.x, status.y, status.width, status.height, status_surface, status_color, self.PILL_RADIUS
        )
        visual_phase = self._fresh_visual_phase()
        if visual_phase:
            self._draw_scaled_phase_activity_icon(cr, status.x + 12, self.G.STATUS_CENTER[1], visual_phase, scale=1.25)
        self._text(cr, status_text, *self.G.STATUS_CENTER, 9, status_color, bold=True, anchor="center")
        job_title, job_hint = self._job_header(snapshot)
        self._text(
            cr,
            job_title,
            *self.G.JOB,
            14,
            self.TEXT,
            bold=True,
            width=450,
            ellipsize_mode=self.Pango.EllipsizeMode.MIDDLE,
        )
        partial_stale = self._critical_telemetry_stale()
        self._text(cr, job_hint, *self.G.META, 10, self.MUTED, width=260 if partial_stale else 306)
        freshness, freshness_color = self._update_freshness()
        self._text(cr, freshness, *self.G.FRESHNESS, 9, freshness_color, anchor="ne")

        progress_bar = self.G.PROGRESS_BAR
        progress_radius = self.CARD_RADIUS
        self._rounded_box(
            cr,
            progress_bar.x,
            progress_bar.y,
            progress_bar.width,
            progress_bar.height,
            self.TRACK,
            radius=progress_radius,
        )
        show_progress = snapshot.status in ("Печать", "Пауза", "Занят", "Завершено", "Отменено")
        has_progress = show_progress and snapshot.progress is not None
        progress_text = f"{snapshot.progress:.0f}%" if has_progress else "—"
        if has_progress:
            progress = max(0, min(100, snapshot.progress)) / 100
            progress_width = progress_bar.width * progress
            if progress_width > 0:
                cr.save()
                self._rounded_path(
                    cr,
                    progress_bar.x,
                    progress_bar.y,
                    progress_bar.width,
                    progress_bar.height,
                    progress_radius,
                )
                cr.clip()
                self._set_source(cr, self.PROGRESS_FILL)
                cr.rectangle(progress_bar.x, progress_bar.y, progress_width, progress_bar.height)
                cr.fill()
                cr.restore()
        if has_progress:
            self._draw_progress_label(cr, progress_text, progress_bar, progress_width)
        else:
            progress_center_x = progress_bar.x + progress_bar.width / 2
            progress_center_y = progress_bar.y + progress_bar.height / 2
            if visual_phase:
                self._draw_scaled_phase_activity_icon(
                    cr,
                    progress_center_x - 17,
                    progress_center_y,
                    visual_phase,
                    scale=1.8,
                )
                progress_label_x = progress_center_x + 17
            else:
                progress_label_x = progress_center_x
            self._text(
                cr,
                progress_text,
                progress_label_x,
                progress_center_y,
                18,
                self.MUTED,
                anchor="center",
            )

        remaining_label, remaining_value = self._eta_metric_card(snapshot.remaining)
        metric_cards = (
            (self.G.METRIC_CARDS[0], remaining_label, remaining_value),
            (self.G.METRIC_CARDS[1], self.labels["layers"], snapshot.layers),
            (self.G.METRIC_CARDS[2], self.labels["nozzle_label"], temp_pair(snapshot.nozzle, snapshot.nozzle_target)),
            (self.G.METRIC_CARDS[3], self.labels["bed_label"], temp_pair(snapshot.bed, snapshot.bed_target)),
        )
        nozzle_activity_phase = self._fresh_feed_event_phase()
        thermal_directions = self._thermal_activity_directions()
        for card_index, (rect, label, value) in enumerate(metric_cards):
            self._rounded_box(cr, rect.x, rect.y, rect.width, rect.height, self.CARD, radius=self.CARD_RADIUS)
            self._text(
                cr,
                label,
                rect.x + self.G.CARD_TEXT_INSET_X,
                rect.y + self.G.CARD_LABEL_TOP,
                10,
                self.MUTED,
                bold=True,
                width=rect.width - self.G.CARD_TEXT_INSET_X * 2,
            )
            if card_index == 2 and nozzle_activity_phase == "nozzle_purging":
                self._draw_nozzle_activity(cr, rect.right - 42, rect.y + 14)
            self._text(
                cr,
                value,
                rect.x + self.G.CARD_TEXT_INSET_X,
                rect.y + self.G.CARD_VALUE_TOP,
                12,
                self.TEXT,
                bold=True,
                width=rect.width - self.G.CARD_TEXT_INSET_X * 2 - (30 if card_index in {2, 3} else 0),
            )
            if self._snapshot_is_fresh() and card_index in {2, 3}:
                heater = "nozzle" if card_index == 2 else "bed"
                actual = snapshot.nozzle if heater == "nozzle" else snapshot.bed
                target = snapshot.nozzle_target if heater == "nozzle" else snapshot.bed_target
                self._draw_thermal_indicator(cr, rect, actual, target, heater, thermal_directions.get(heater, ""))

        bottom_cards = (
            (self.G.BOTTOM_CARDS[0], self.labels["fan_model"], snapshot.fan),
            (self.G.BOTTOM_CARDS[1], self.labels["aux_fan"], snapshot.aux_fan),
            (self.G.BOTTOM_CARDS[2], self.labels["speed"], self._display_speed(snapshot.speed)),
        )
        for rect, label, value in bottom_cards:
            self._rounded_box(cr, rect.x, rect.y, rect.width, rect.height, self.CARD, radius=self.CARD_RADIUS)
            self._text(
                cr,
                label,
                rect.x + self.G.CARD_TEXT_INSET_X,
                rect.y + self.G.CARD_LABEL_TOP,
                9,
                self.MUTED,
                bold=True,
                width=rect.width - self.G.CARD_TEXT_INSET_X * 2,
            )
            self._text(
                cr,
                value,
                rect.x + self.G.CARD_TEXT_INSET_X,
                rect.y + self.G.CARD_VALUE_TOP,
                12,
                self.TEXT,
                bold=True,
                width=(
                    self.G.speed_value_width()
                    if rect is self.G.BOTTOM_CARDS[2]
                    else rect.width - self.G.CARD_TEXT_INSET_X * 2
                ),
            )
        path = snapshot.filament_path
        path_available = bool(getattr(path, "available", False))
        ace_units: list[
            tuple[
                str,
                list[tuple[int, tuple[int, int, int] | None, tuple[tuple[int, int, int], ...], bool, str, str]],
                str,
                str,
            ]
        ] = []
        if snapshot.ace_details:
            for unit_number, box in enumerate(snapshot.ace_details[: self.G.ACE_MAX_UNITS], start=1):
                loaded_slot = getattr(box, "loaded_slot", None)
                raw_slots = list(getattr(box, "slots", ()) or ())[:4]
                slots: list[
                    tuple[int, tuple[int, int, int] | None, tuple[tuple[int, int, int], ...], bool, str, str]
                ] = []
                try:
                    activity_unit = int(getattr(box, "index", unit_number))
                except (TypeError, ValueError, OverflowError):
                    activity_unit = unit_number
                for slot_number, slot in enumerate(raw_slots, start=1):
                    # Slot-level `loaded` can be true for multiple spools;
                    # only the ACE box's loaded_slot identifies the selection.
                    loaded = slot_number - 1 == loaded_slot
                    present = getattr(slot, "present", None)
                    color = getattr(slot, "color", None)
                    color_group = tuple(getattr(slot, "color_group", ()) or ())
                    material = str(getattr(slot, "material", "—") or "—").strip()
                    has_data = color is not None or bool(color_group) or material not in ("", "—", "-")
                    activity_phase = ace_activity_markers.get((activity_unit, slot_number - 1), "")
                    if present is False and not loaded:
                        continue
                    if present is None and not has_data and not loaded and not activity_phase:
                        continue
                    slots.append(
                        (
                            slot_number,
                            color,
                            color_group,
                            loaded,
                            material if material not in ("", "—", "-") else "",
                            activity_phase,
                        )
                    )
                all_absent = bool(raw_slots) and all(getattr(slot, "present", None) is False for slot in raw_slots)
                empty_label = self.labels["ace_no_spools"] if all_absent else self.labels["ace_slots_unavailable"]
                drying = getattr(box, "drying", None)
                drying_text = (
                    self._display_ace_status(drying)
                    if self._snapshot_is_fresh() and getattr(drying, "state", "") == "drying"
                    else ""
                )
                ace_units.append(
                    (self.labels["ace_pro_unit"].format(unit=unit_number), slots, empty_label, drying_text)
                )
        else:
            for unit_number, (_name, material, colors, loaded_slot) in enumerate(
                snapshot.ace_boxes[: self.G.ACE_MAX_UNITS], start=1
            ):
                material_label = str(material or "").strip()
                if material_label in ("—", "-"):
                    material_label = ""
                slots = [
                    (
                        slot_number,
                        color,
                        (),
                        slot_number - 1 == loaded_slot,
                        material_label if slot_number - 1 == loaded_slot else "",
                        ace_activity_markers.get((unit_number, slot_number - 1), ""),
                    )
                    for slot_number, color in enumerate(colors[:4], start=1)
                    if color is not None
                    or slot_number - 1 == loaded_slot
                    or ace_activity_markers.get((unit_number, slot_number - 1), "")
                ]
                ace_units.append(
                    (
                        self.labels["ace_pro_unit"].format(unit=unit_number),
                        slots,
                        self.labels["ace_slots_unavailable"],
                        "",
                    )
                )

        if ace_units or path_available:
            self._rounded_box(cr, ace.x, ace.y, ace.width, ace.height, self.CARD, radius=self.CARD_RADIUS)

        if path_available:
            path_position = getattr(path, "position", "unknown")
            path_label = {
                "ace": self.labels["ace"],
                "hub": self.labels["ace_path_hub"],
                "toolhead": self.labels["ace_path_extruder"],
                "extruder": self.labels["ace_path_extruder"],
            }.get(path_position, self.labels["ace_path_unknown"])
            self._text(
                cr,
                f"{self.labels['ace_path_short']}: {path_label}",
                ace.x + self.G.CARD_TEXT_INSET_X,
                ace.y + self.G.ACE_PATH_LABEL_OFFSET,
                9,
                self.MUTED,
                bold=True,
                width=ace.width - self.G.CARD_TEXT_INSET_X * 2,
            )

        if ace_units:
            unit_height = self.G.ACE_UNIT_CARD_HEIGHT
            for unit_index, (unit_title, slots, empty_label, drying_text) in enumerate(ace_units):
                unit_width = ace.width - self.G.ACE_UNIT_INSET_X * 2
                unit_x = ace.x + self.G.ACE_UNIT_INSET_X
                unit_y = (
                    ace.y
                    + (self.G.ACE_UNIT_WITH_PATH_OFFSET if path_available else self.G.ACE_UNIT_INSET_TOP)
                    + unit_index * (unit_height + self.G.ACE_UNIT_GAP)
                )
                self._rounded_box(
                    cr,
                    unit_x,
                    unit_y,
                    unit_width,
                    unit_height,
                    self.PANEL,
                    self.BORDER,
                    self.CARD_RADIUS,
                )
                self._text(
                    cr,
                    unit_title,
                    unit_x + self.G.CARD_TEXT_INSET_X,
                    unit_y + self.G.CARD_LABEL_TOP,
                    9,
                    self.TEXT,
                    bold=True,
                    width=145 if drying_text else unit_width - self.G.CARD_TEXT_INSET_X * 2,
                )
                if drying_text:
                    status_right = unit_x + unit_width - self.G.CARD_TEXT_INSET_X - 16
                    self._text(cr, drying_text, status_right, unit_y + self.G.CARD_LABEL_TOP, 8, self.AMBER, anchor="e")
                    self._draw_ace_drying_icon(cr, unit_x + unit_width - 12, unit_y + self.G.CARD_LABEL_TOP + 6)

                slot_width = self.G.ACE_SLOT_WIDTH
                slot_gap = self.G.ACE_SLOT_GAP
                visible_width = slot_width * len(slots) + slot_gap * max(0, len(slots) - 1)
                slot_area_width = unit_width - self.G.ACE_UNIT_INSET_X * 2
                slot_x = unit_x + self.G.ACE_UNIT_INSET_X + max(0, (slot_area_width - visible_width) / 2)
                slot_y = unit_y + self.G.ACE_UNIT_SLOTS_OFFSET
                if not slots:
                    self._text(
                        cr,
                        empty_label,
                        unit_x + unit_width / 2,
                        slot_y + self.G.ACE_SLOT_SIZE / 2,
                        8,
                        self.MUTED,
                        anchor="center",
                    )
                    continue

                for slot_number, color, color_group, loaded, material, activity_phase in slots:
                    surface_color = color or (color_group[0] if color_group else None)
                    fill = self._filament_surface(surface_color) if surface_color is not None else self.CARD
                    gradient = len(color_group) > 1
                    if gradient:
                        self._palette_box(cr, slot_x, slot_y, slot_width, self.G.ACE_SLOT_SIZE, color_group, 8)
                    else:
                        self._rounded_box(cr, slot_x, slot_y, slot_width, self.G.ACE_SLOT_SIZE, fill, radius=8)
                    if loaded:
                        self._stroke_rounded_box(
                            cr,
                            slot_x,
                            slot_y,
                            slot_width,
                            self.G.ACE_SLOT_SIZE,
                            self.PANEL,
                            8,
                            self.G.ACE_ACTIVE_HALO_WIDTH,
                        )
                        self._stroke_rounded_box(
                            cr,
                            slot_x,
                            slot_y,
                            slot_width,
                            self.G.ACE_SLOT_SIZE,
                            self.GREEN,
                            8,
                            self.G.ACE_ACTIVE_OUTLINE_WIDTH,
                        )
                        cr.new_path()
                        filament_x = slot_x + slot_width - self.G.ACE_FILAMENT_EDGE_INSET_X
                        cr.move_to(filament_x, slot_y)
                        cr.line_to(filament_x, unit_y + self.G.ACE_FILAMENT_TOP_INSET)
                        self._set_source(cr, self.GREEN)
                        cr.set_line_width(self.G.ACE_FILAMENT_LINE_WIDTH)
                        cr.stroke()
                    else:
                        self._stroke_rounded_box(
                            cr,
                            slot_x,
                            slot_y,
                            slot_width,
                            self.G.ACE_SLOT_SIZE,
                            self.BORDER,
                            8,
                            1,
                        )
                    if activity_phase:
                        dash_offset = self._activity_dash_offset(activity_phase)
                        self._stroke_rounded_box(
                            cr,
                            slot_x - 3,
                            slot_y - 3,
                            slot_width + 6,
                            self.G.ACE_SLOT_SIZE + 6,
                            self.AMBER,
                            10,
                            2,
                            dashed=True,
                            dash_offset=dash_offset,
                        )
                        self._draw_ace_activity_marker(cr, slot_x + 6, slot_y + 6, activity_phase)
                    contrast_color = color_group[len(color_group) // 2] if gradient else surface_color
                    number_color = (
                        self._surface_text(self._filament_surface(contrast_color))
                        if contrast_color is not None
                        else self.MUTED
                    )
                    self._text(
                        cr,
                        str(slot_number),
                        slot_x + slot_width / 2,
                        slot_y + 13,
                        9,
                        number_color,
                        bold=True,
                        anchor="center",
                    )
                    if material:
                        self._text(
                            cr,
                            material,
                            slot_x + 4,
                            slot_y + self.G.ACE_SLOT_MATERIAL_OFFSET,
                            self.G.ACE_SLOT_MATERIAL_SIZE,
                            number_color,
                            anchor="nw",
                            width=slot_width - 8,
                            align_center=True,
                        )
                    slot_x += slot_width + slot_gap
        ace_activity = feed_activity or self._calibration_spool_activity()
        if ace_activity and (ace_units or path_available):
            self._text(
                cr,
                ace_activity,
                ace.x + self.G.CARD_TEXT_INSET_X,
                ace.bottom - 17,
                8,
                self.AMBER,
                bold=True,
                width=ace.width - self.G.CARD_TEXT_INSET_X * 2,
            )
        actions, action_status = self._inline_control_rects(ace)
        self._rounded_box(
            cr,
            actions.x,
            actions.y,
            actions.width,
            actions.height,
            self.CARD,
            radius=self.CARD_RADIUS,
        )
        if self._inline_status_message:
            self._text(
                cr,
                self._inline_status_message,
                action_status.x,
                action_status.y,
                9,
                getattr(self, self._inline_status_color, self.MUTED),
                width=action_status.width,
                ellipsize_mode=self.Pango.EllipsizeMode.END,
            )
        if self.args.camera:
            camera_error = bool(self.camera is not None and self.camera.last_error is not None)
            hint = (
                self.labels["camera_error"]
                if camera_error
                else (
                    self.labels["camera_hide"] if self._camera_pixbuf is not None else self.labels["camera_connecting"]
                )
            )
            hint_color = self.RED if camera_error else self.MUTED
            if not self._camera_visible:
                hint = self.labels["camera_show"]
                hint_color = self.MUTED
            self._text(cr, hint, self.G.CONTENT_X, camera_hint_y, 8, hint_color, bold=True)
            if self.timelapse_manager is not None and getattr(self.args, "mode", "lan") == "lan":
                timelapse_status = self.timelapse_manager.status()
                state = timelapse_status.state
                if state == "recording":
                    label = self.labels["timelapse_button_recording"].format(frames=timelapse_status.frames)
                else:
                    label = self.labels.get(f"timelapse_button_{state}", self.labels["timelapse_button_idle"])
                if state in {"armed", "recording", "finalizing"}:
                    label_color = self.AMBER
                elif state == "complete":
                    label_color = self.GREEN
                elif state in {"interrupted", "camera_outage", "limit", "disk_full", "error"}:
                    label_color = self.RED
                else:
                    label_color = self.MUTED
                self._text(
                    cr,
                    label,
                    self.G.CONTENT_X + 210,
                    camera_hint_y,
                    8,
                    label_color,
                    bold=True,
                    width=165,
                )
                files_label = self.labels["timelapse_files_button"].format(count=len(self.timelapse_manager.videos()))
                self._text(
                    cr,
                    files_label,
                    self.G.CONTENT_X + 390,
                    camera_hint_y,
                    8,
                    self.MUTED,
                    bold=True,
                    width=90,
                )
            if self._camera_visible:
                cr.save()
                self._rounded_path(cr, camera.x, camera.y, camera.width, camera.height, self.CARD_RADIUS)
                cr.clip()
                self._set_source(cr, "#000000")
                cr.paint()
                if self._camera_pixbuf is not None:
                    offset_x, offset_y = self._camera_pixbuf_offset
                    self.Gdk.cairo_set_source_pixbuf(
                        cr,
                        self._camera_pixbuf,
                        camera.x + offset_x,
                        camera.y + offset_y,
                    )
                    cr.paint()
                cr.restore()
                if self._camera_stream_stalled():
                    warning_width = 190
                    warning_height = 23
                    warning_x = camera.x + 8
                    warning_y = camera.y + 8
                    self._rounded_box(
                        cr,
                        warning_x,
                        warning_y,
                        warning_width,
                        warning_height,
                        self.palette.SURFACE_ERROR,
                        self.RED,
                        5,
                    )
                    self._text(
                        cr,
                        self.labels["camera_stalled"],
                        warning_x + 7,
                        warning_y + 5,
                        8,
                        self.RED,
                        bold=True,
                        width=warning_width - 14,
                    )
                if self._camera_resolution is not None:
                    width, height = self._camera_resolution
                    fps = self._camera_display_fps()
                    fps_text = f"{fps} FPS" if fps is not None else "— FPS"
                    badge = f"{width}×{height} · {fps_text}"
                    badge_width = 144
                    badge_height = 23
                    badge_x = camera.right - badge_width - 8
                    badge_y = camera.y + 8
                    self._rounded_box(cr, badge_x, badge_y, badge_width, badge_height, self.CARD, radius=5)
                    self._text(cr, badge, badge_x + 7, badge_y + 5, 9, self.TEXT, bold=True)
                self._rounded_path(cr, camera.x, camera.y, camera.width, camera.height, self.CARD_RADIUS)
                self._set_source(cr, self.BORDER)
                cr.set_line_width(1)
                cr.stroke()
        return False

    def _camera_display_fps(self) -> int | None:
        now = self._clock()
        recent = [sample for sample in self._camera_frame_times if now - sample <= 1.5]
        if len(recent) < 2 or recent[-1] <= recent[0]:
            return None
        return round((len(recent) - 1) / (recent[-1] - recent[0]))

    def _camera_diagnostics_text(self) -> str:
        if not self.args.camera:
            return ""
        metrics = self._session.metrics.snapshot() if self._session is not None else None
        if metrics is None:
            queued_frames = queue_replacements = reconnects = camera_errors = 0
        else:
            queued_frames = metrics.camera_frames
            queue_replacements = metrics.dropped_camera_frames
            reconnects = getattr(metrics, "camera_reconnects", 0)
            camera_errors = getattr(metrics, "camera_errors", 0)
        seconds = self.labels.get("seconds_short", "s")
        if not self._camera_frame_times:
            frame_state = self.labels["camera_no_frame"]
        else:
            age = max(0, int(self._clock() - self._camera_frame_times[-1]))
            key = "camera_frame_stale" if age > 3 else "camera_frame_recent"
            frame_state = self.labels[key].format(age=age, seconds=seconds)
        resolution = "—"
        if self._camera_resolution is not None:
            resolution = f"{self._camera_resolution[0]}×{self._camera_resolution[1]}"
        fps = self._camera_display_fps()
        values = (
            self.labels["camera_stat_resolution"].format(value=resolution),
            self.labels["camera_stat_fps"].format(value=fps if fps is not None else "—"),
            self.labels["camera_stat_frame_age"].format(value=frame_state),
            self.labels["camera_stat_frames"].format(value=queued_frames),
            self.labels["camera_stat_queue_replacements"].format(value=queue_replacements),
            self.labels["camera_stat_reconnects"].format(value=reconnects),
            self.labels["camera_stat_errors"].format(value=camera_errors),
            self.labels["camera_stat_latency_unknown"],
        )
        return "\n".join(values)

    def _button_press(self, _widget: Any, event: Any) -> bool:
        if event.button != 1:
            return False
        if self.G.SETTINGS_HIT.contains(event.x, event.y):
            self.open_settings()
            return True
        if self.G.HISTORY_HIT.contains(event.x, event.y):
            self.open_history()
            return True
        if self.G.CLOSE_HIT.contains(event.x, event.y):
            self.close()
            return True
        if self.G.STATUS.contains(event.x, event.y):
            self.open_details()
            return True
        if event.y < self.G.HEADER_DRAG_HEIGHT:
            self.window.begin_move_drag(event.button, int(event.x_root), int(event.y_root), event.time)
            return True
        return False

    def _header_drag_press(self, _widget: Any, event: Any) -> bool:
        if event.button != 1 or event.y >= self.G.HEADER_DRAG_HEIGHT:
            return False
        self.window.begin_move_drag(event.button, int(event.x_root), int(event.y_root), event.time)
        return True

    def _motion(self, _widget: Any, event: Any) -> bool:
        hand = (
            self.G.SETTINGS_HIT.contains(event.x, event.y)
            or self.G.HISTORY_HIT.contains(event.x, event.y)
            or self.G.CLOSE_HIT.contains(event.x, event.y)
            or self.G.STATUS.contains(event.x, event.y)
        )
        cursor_name = "hand2" if hand else "default"
        cursor = self.Gdk.Cursor.new_from_name(self.Gdk.Display.get_default(), cursor_name)
        self.area.get_window().set_cursor(cursor)
        tooltip_key = (
            "settings_hint"
            if self.G.SETTINGS_HIT.contains(event.x, event.y)
            else "history_hint"
            if self.G.HISTORY_HIT.contains(event.x, event.y)
            else "close_hint"
            if self.G.CLOSE_HIT.contains(event.x, event.y)
            else "details_hint"
            if self.G.STATUS.contains(event.x, event.y)
            else None
        )
        if tooltip_key is None:
            tooltip = f"{self.labels['details_hint']} · {self.labels['history_hint']} · {self.labels['controls_hint']}"
        else:
            tooltip = self.labels[tooltip_key]
        self._set_area_tooltip(tooltip)
        return False

    def _key_press(self, _widget: Any, event: Any) -> bool:
        if event.keyval in (self.Gdk.KEY_Tab, getattr(self.Gdk, "KEY_ISO_Left_Tab", self.Gdk.KEY_Tab)):
            reverse = bool(event.state & self.Gdk.ModifierType.SHIFT_MASK) or event.keyval == getattr(
                self.Gdk, "KEY_ISO_Left_Tab", self.Gdk.KEY_Tab
            )
            focus_order = [
                button for button in self._accessible_focus_order if button.get_visible() and button.get_sensitive()
            ]
            if focus_order:
                current = self.window.get_focus()
                try:
                    current_index = focus_order.index(current)
                except ValueError:
                    current_index = 0 if reverse else -1
                step = -1 if reverse else 1
                focus_order[(current_index + step) % len(focus_order)].grab_focus()
            return True
        if event.keyval == self.Gdk.KEY_Escape:
            self.close()
            return True
        if event.keyval in (self.Gdk.KEY_v, self.Gdk.KEY_V) and self.args.camera:
            self._toggle_camera_visibility()
            return True
        if event.keyval in (self.Gdk.KEY_Page_Down, self.Gdk.KEY_Page_Up):
            adjustment = self.content_scroll.get_vadjustment()
            direction = 1 if event.keyval == self.Gdk.KEY_Page_Down else -1
            page = max(self.G.CARD_GAP, adjustment.get_page_size() - self.G.CARD_GAP)
            target = min(
                max(adjustment.get_lower(), adjustment.get_value() + direction * page),
                max(adjustment.get_lower(), adjustment.get_upper() - adjustment.get_page_size()),
            )
            adjustment.set_value(target)
            return True
        if event.keyval in (self.Gdk.KEY_d, self.Gdk.KEY_D):
            self.open_details()
            return True
        if event.keyval in (self.Gdk.KEY_h, self.Gdk.KEY_H):
            self.open_history()
            return True
        if event.keyval in (self.Gdk.KEY_c, self.Gdk.KEY_C):
            self.open_controls()
            return True
        return False

    def open_settings(self, *_args: Any) -> None:
        if self.settings_window is not None:
            self.settings_window.present()
            return
        GtkSettingsDialog(self)

    def open_demo(self, *_args: Any) -> None:
        from gtk_demo import DemoOSD

        demo = getattr(self, "_demo_window", None)
        if demo is not None and not demo._closing:
            demo.window.present()
            return
        x, y = self.window.get_position()
        self._demo_window = DemoOSD(
            language=self.language,
            geometry=f"520x{self.COMPACT_HEIGHT}{x:+d}{y:+d}",
            fleet_managed=self._fleet_managed,
        )

    def open_details(self, *_args: Any) -> None:
        if self.details_window is not None:
            self.details_window.present()
            return
        GtkTelemetryDetails(self)

    def open_history(self, *_args: Any) -> None:
        if self.history_window is not None:
            self.history_window.present()
            return
        GtkPrintHistory(self)

    def open_controls(self, *_args: Any) -> None:
        """Focus the contextual actions already shown in the main OSD."""
        for button in self._inline_action_box.get_children():
            if button.get_visible() and button.get_sensitive():
                button.grab_focus()
                return
        self.area.grab_focus()

    def open_spools(self, *_args: Any) -> None:
        if self.spools_window is not None:
            self.spools_window.present()
            return
        GtkSpoolCatalog(self)

    @staticmethod
    def _create_ntfy_publisher(args: argparse.Namespace) -> NtfyPublisher | None:
        if not bool(getattr(args, "ntfy_enabled", False)):
            return None
        try:
            return NtfyPublisher(
                str(getattr(args, "ntfy_server_url", "https://ntfy.sh")),
                str(getattr(args, "ntfy_topic", "")),
                token=str(getattr(args, "ntfy_token", "")),
                include_job_name=bool(getattr(args, "ntfy_include_job_name", False)),
            )
        except ValueError as exc:
            LOGGER.warning("Cannot configure ntfy publisher (%s)", type(exc).__name__)
            return None

    def _home_assistant_device_id(self) -> str:
        mode = str(getattr(self.args, "mode", "lan"))
        if mode == "cloud":
            identity = getattr(self.args, "cloud_printer_id", None) or getattr(self.args, "profile_id", "cloud")
        else:
            identity = getattr(self.args, "profile_id", "") or getattr(self.args, "ip", "") or "lan"
        return stable_device_id(f"{mode}:{identity}")

    def _create_home_assistant_mqtt_publisher(self, args: argparse.Namespace) -> HomeAssistantMqttPublisher | None:
        if not bool(getattr(args, "ha_mqtt_enabled", False)):
            return None
        if not paho_available():
            LOGGER.warning("Home Assistant MQTT is enabled but paho-mqtt is not installed")
            return None
        device_id = self._home_assistant_device_id()
        try:
            return HomeAssistantMqttPublisher(
                host=str(getattr(args, "ha_mqtt_host", "")),
                port=int(getattr(args, "ha_mqtt_port", 1883)),
                username=str(getattr(args, "ha_mqtt_username", "")),
                password=str(getattr(args, "ha_mqtt_password", "")),
                tls=bool(getattr(args, "ha_mqtt_tls", False)),
                device_id=device_id,
            )
        except (ImportError, OSError, TypeError, ValueError) as exc:
            LOGGER.warning("Cannot configure Home Assistant MQTT publisher (%s)", type(exc).__name__)
            return None

    def apply_settings(self, values: dict[str, Any]) -> None:
        # Persist first so Secret Service failures cannot leave the live OSD half-reconfigured.
        if values.get("ha_mqtt_enabled", getattr(self.args, "ha_mqtt_enabled", False)) and not paho_available():
            raise ValueError("Install the optional paho-mqtt dependency with .[home-assistant]")
        save_settings(values)
        if not values.get("ha_energy_enabled", getattr(self.args, "ha_energy_enabled", False)):
            for session_id in tuple(self._energy_capture_sessions):
                self._ha_energy_monitor.cancel(session_id)
            self._energy_capture_sessions.clear()
        self._stop_workers()
        self.args.lan_camera = bool(values.get("camera", getattr(self.args, "lan_camera", False)))
        self.args.cloud_camera = bool(values.get("cloud_camera", getattr(self.args, "cloud_camera", False)))
        self.args.camera = (
            self.args.cloud_camera if values.get("mode", self.args.mode) == "cloud" else self.args.lan_camera
        )
        old_ha_mqtt_publisher = self._ha_mqtt_publisher
        old_ha_mqtt_device_id = getattr(old_ha_mqtt_publisher, "device_id", None)
        for key, value in values.items():
            if key not in {"camera", "cloud_camera"}:
                setattr(self.args, key, value)
        new_ha_mqtt_device_id = self._home_assistant_device_id()
        if old_ha_mqtt_publisher is not None:
            remove_old_device = (
                not bool(getattr(self.args, "ha_mqtt_enabled", False)) or old_ha_mqtt_device_id != new_ha_mqtt_device_id
            )
            old_ha_mqtt_publisher.close(remove_discovery=remove_old_device)
        self._ha_mqtt_publisher = self._create_home_assistant_mqtt_publisher(self.args)
        old_publisher = self._ntfy_publisher
        self._ntfy_publisher = self._create_ntfy_publisher(self.args)
        if old_publisher is not None:
            old_publisher.close()
        if (
            self.timelapse_manager is None
            and getattr(self.args, "mode", "lan") == "lan"
            and bool(getattr(self.args, "camera", False))
        ):
            try:
                self.timelapse_manager = TimelapseManager(
                    self._timelapse_directory,
                    interval_seconds=self.args.camera_timelapse_interval_seconds,
                    max_mb=self.args.camera_timelapse_max_mb,
                )
            except OSError as exc:
                LOGGER.warning("Cannot initialize local timelapse storage (%s)", type(exc).__name__)
        elif self.timelapse_manager is not None and not bool(getattr(self.args, "camera", False)):
            self.timelapse_manager.disarm()
        self.language = self.args.language
        self.labels = UI_TEXT[self.language]
        self._update_accessible_controls()
        self._update_accessible_summary()
        logging.getLogger().setLevel(getattr(logging, self.args.log_level))
        self.history_store.set_retention(self.args.history_retention_days)
        self.annotation_store.prune(record.record_id for record in self.history_store.records)
        self.telemetry_store.set_limits(
            retention_days=self.args.telemetry_retention_days,
            max_mb=self.args.telemetry_max_mb,
        )
        if self.timelapse_manager is not None:
            self.timelapse_manager.reconfigure(
                interval_seconds=self.args.camera_timelapse_interval_seconds,
                max_mb=self.args.camera_timelapse_max_mb,
            )
        self.window.set_property("opacity", self.args.opacity)
        self._area_height = -1
        self._sync_display_size()
        if self.args.fullscreen:
            self.window.fullscreen()
        else:
            self.window.unfullscreen()
            self._apply_window_geometry()
        self._last_snapshot_at = None
        self._eta_estimator.reset()
        self._eta_display = EtaEstimate()
        if hasattr(self, "_alert_rule_engine"):
            self._alert_rule_engine.clear_conditions()
        notification_updates = getattr(self, "_notification_updates", None)
        if notification_updates is not None:
            while True:
                try:
                    notification_updates.get_nowait()
                except queue.Empty:
                    break
        self._start_workers()
        self._check_low_spool_notifications(force=True)
        self.area.queue_draw()

    def close(self) -> None:
        if self._closing:
            return
        if self._activity_animation_source is not None:
            self.GLib.source_remove(self._activity_animation_source)
            self._activity_animation_source = None
        if self._window_position_save_source is not None:
            self.GLib.source_remove(self._window_position_save_source)
            self._window_position_save_source = None
        if self._pending_window_position is not None:
            self._persist_window_position()
        self._closing = True
        if self._xapp is not None:
            try:
                self._xapp.set_window_progress(self.window, 0)
            except Exception as exc:  # noqa: BLE001 - closing must not depend on the optional integration
                LOGGER.debug("Cannot clear Cinnamon taskbar progress: %s", type(exc).__name__)
        if self._unity_launcher is not None:
            self._unity_launcher.set_progress(None, owner=self)
        if self.settings_window is not None:
            self.settings_window.destroy()
            self.settings_window = None
        if self.details_window is not None:
            self.details_window.destroy()
            self.details_window = None
        if self.history_window is not None:
            self.history_window.destroy()
            self.history_window = None
        if self.timeline_window is not None:
            self.timeline_window.destroy()
            self.timeline_window = None
        if self.spools_window is not None:
            self.spools_window.destroy()
            self.spools_window = None
        if self.timelapse_window is not None:
            self.timelapse_window.destroy()
            self.timelapse_window = None
        self._stop_workers()
        self._ha_energy_monitor.close()
        if self.timelapse_manager is not None:
            self.timelapse_manager.close()
        if self._ntfy_publisher is not None:
            self._ntfy_publisher.close()
        if self._ha_mqtt_publisher is not None:
            self._ha_mqtt_publisher.close()
        self._desktop_theme.close()
        self.window.destroy()
        GtkOSD._instances = max(0, GtkOSD._instances - 1)
        main_level = getattr(self.Gtk, "main_level", lambda: 0)
        if main_level() > 0 and GtkOSD._instances == 0 and not self._fleet_managed:
            self.Gtk.main_quit()


def main() -> None:
    """Preserve the historical script/entry-point API while delegating bootstrap."""
    from cli import main as run_cli

    run_cli(
        read_timelines=read_completed_timelines,
        timeline_path=default_timeline_path,
        frontend_factory=GtkOSD,
        gtk_loader=load_gtk_modules,
        setup_desktop_identity=configure_desktop_identity,
        icon_profile=desktop_icon_profile,
        launcher_connect=UnityLauncherProgress.connect,
    )


def build_parser(stored: dict[str, Any] | None = None) -> argparse.ArgumentParser:
    """Keep the old import path while parser construction lives in cli.py."""
    from cli import build_parser as make_parser

    return make_parser(stored)


if __name__ == "__main__":
    main()
