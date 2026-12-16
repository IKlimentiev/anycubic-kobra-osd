#!/usr/bin/env python3
"""Read-only compact OSD for Anycubic Kobra S1 LAN and cloud modes."""

from __future__ import annotations

import argparse
import asyncio
import copy
from collections import deque
from importlib.metadata import PackageNotFoundError, version as package_version
import json
import logging
import math
import os
import queue
import re
import sys
import sysconfig
import threading
import time
import webbrowser
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from camera import CameraStream, build_camera_command, capture_camera_snapshot, read_ppm_frame  # noqa: F401 - compatibility re-exports
from cloud_history import MAX_CLOUD_HISTORY_PAGES, fetch_cloud_files, fetch_completed_cloud_records
from config import (
    CONFIG_KEYS,
    coerce_setting,
    config_from_mapping,
    load_settings,
    normalize_settings,
    save_settings,
    setting_default,
)
from desktop_notifications import DesktopNotifier
from desktop_integration import (
    UnityLauncherProgress,
    desktop_icon_profile,
    printer_icon_name,
)
from desktop_theme import DesktopTheme
from domain import (
    Snapshot,
    ace_details,  # noqa: F401 - compatibility re-export
    ace_data,  # noqa: F401 - compatibility re-export
    ace_statuses,  # noqa: F401 - compatibility re-export
    ace_temperatures,  # noqa: F401 - compatibility re-export
    cloud_ace_boxes,  # noqa: F401 - compatibility re-export
    cloud_snapshot,
    duration,  # noqa: F401 - compatibility re-export
    fan_text,  # noqa: F401 - compatibility re-export
    filament_color,  # noqa: F401 - compatibility re-export
    filament_material,  # noqa: F401 - compatibility re-export
    format_telemetry_details,
    lan_snapshot,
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
from maintenance import maintenance_status, observe_print, record_service, remove_interval, set_interval
from material_usage_import import (
    filter_usage_imports,
    import_usage_csv,
    read_usage_imports,
    summarize_imported_usage,
)
from material_drying import (
    add_profile,
    list_drying_reminders,
    list_profiles,
    remove_drying_reminder,
    record_spool_drying,
    remove_profile,
    set_drying_reminder,
)
from print_history import (
    PrintHistoryStore,
    PrintHistoryTracker,
    PrintRecord,
    export_history_csv,
    filter_history_records,
    read_history_records,
    printer_history_path,
    summarize_history,
    write_history_csv,
    write_history_summary_csv,
)
from printer_files import (
    extract_3mf_preview,
    filter_sort_file_records,
    format_file_catalog,
    inspect_3mf_statistics,
    list_printer_files,
    validate_3mf_structure,
)
from printer_discovery import discover_printers
from support_bundle import create_support_bundle
from spool_catalog import (
    add_spool,
    assign_external_spool,
    assign_spool,
    adjust_spool_weight,
    change_spool_stock,
    find_spool,
    list_spools,
    spool_assignment_snapshot,
    spool_events,
    unassign_external_spool,
    unassign_spool,
    write_labels_html,
)
from spool_inventory import set_spool_baseline, spool_summary
from telemetry import CloudMonitor, Monitor, ReconnectBackoff, configure_runtime  # noqa: F401 - compatibility re-export
from ui_tokens import GridRect, OSD, ThemePalette
from window_platform import is_wayland_session, move_window, request_keep_above
from worker_runtime import WorkerController


LOGGER = logging.getLogger(__name__)
_DESKTOP_IDENTITY_CONFIGURED = False
_AUTO_LAUNCHER_PROGRESS = object()


def configure_desktop_identity(glib: Any, icon_model: str = "kobra-s1") -> None:
    """Set the freedesktop application ID before GTK creates its first window."""
    global _DESKTOP_IDENTITY_CONFIGURED
    if _DESKTOP_IDENTITY_CONFIGURED:
        return
    profile = desktop_icon_profile(icon_model)
    glib.set_prgname(profile.application_id)
    glib.set_application_name(profile.application_name)
    _DESKTOP_IDENTITY_CONFIGURED = True


try:
    APP_VERSION = package_version("kobra-s1-osd")
except PackageNotFoundError:
    APP_VERSION = "0.1.0"


TOKEN_HELP_URL = "https://github.com/Nino6689/hass-anycubic/blob/main/tools/README.md"
SLICER_TOKEN_PATTERN = re.compile(r"eyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
MAX_SLICER_LOG_BYTES = 4 * 1024 * 1024


def redact_message(message: Any, *secrets: str | None) -> str:
    """Return bounded diagnostic text with configured secrets removed."""
    result = str(message) or "Unknown error"
    result = SLICER_TOKEN_PATTERN.sub("<redacted>", result)
    for secret in secrets:
        if secret:
            result = result.replace(secret, "<redacted>")
    return result[:240]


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
#kobra-osd, #kobra-settings, #kobra-notice, #kobra-controls,
.kobra-window {
    background-color: #111820;
    color: #f3f5f7;
}
#kobra-controls .dialog-vbox,
#kobra-controls .dialog-action-area {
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
configure_runtime(Snapshot, lan_snapshot, cloud_snapshot, redact_message)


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
        self.window.connect("delete-event", lambda *_args: self.close())
        self.window.connect("key-press-event", self._key_press)
        self._vars: dict[str, Any] = {
            "mode": owner.args.mode,
            "cloud_auth_mode": owner.args.cloud_auth_mode,
            "cloud_region": owner.args.cloud_region,
            "language": owner.args.language,
            "log_level": owner.args.log_level,
            "fullscreen": bool(owner.args.fullscreen),
            "camera": bool(owner.args.camera),
            "save_window_position": bool(getattr(owner.args, "save_window_position", True)),
            "camera_quality": getattr(owner.args, "camera_quality", "high"),
            "history_retention_days": str(getattr(owner.args, "history_retention_days", 180)),
        }
        self._entries: dict[str, Any] = {}
        self._combos: dict[str, Any] = {}
        self._lan_visibility: list[Any] = []
        self._cloud_visibility: list[Any] = []
        self._advanced_visibility: list[Any] = []
        self._mode_buttons: dict[str, Any] = {}
        self._updating_mode = False
        self._advanced_open = False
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
            content_width = self.WIDTH - 2 * self.G.OUTER - 2 * self.G.SETTINGS_MARGIN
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
        low_spool_threshold = self._entry("spool_low_threshold_grams", self.owner.args.spool_low_threshold_grams)
        row = self._row(body, row, self.text["spool_low_threshold"], low_spool_threshold, self._advanced_visibility)

        checks = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=self.G.CONTROL_GAP)
        fullscreen_check = self.Gtk.CheckButton(label=self.text["fullscreen"])
        fullscreen_check.set_active(bool(self.owner.args.fullscreen))
        fullscreen_check.get_style_context().add_class("kobra-check")
        camera_check = self.Gtk.CheckButton(label=self.text["camera"])
        camera_check.set_active(bool(self.owner.args.camera))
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

        actions = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=self.G.CONTROL_GAP)
        actions.set_margin_start(self.G.SETTINGS_MARGIN)
        actions.set_margin_end(self.G.SETTINGS_MARGIN)
        actions.set_margin_top(self.G.ACTION_TOP)
        actions.set_margin_bottom(self.G.ACTION_BOTTOM)
        cancel = self.Gtk.Button(label=self.text["cancel"])
        cancel.get_style_context().add_class("kobra-secondary")
        cancel.connect("clicked", lambda *_args: self.close())
        save = self.Gtk.Button(label=self.text["save"])
        save.get_style_context().add_class("kobra-primary")
        save.connect("clicked", lambda *_args: self._save())
        actions.pack_end(save, False, False, 0)
        actions.pack_end(cancel, False, False, 0)
        surface.pack_end(actions, False, False, 0)

    def _select_mode(self, mode: str) -> None:
        if self._updating_mode:
            return
        self._updating_mode = True
        try:
            self._vars["mode"] = mode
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
        self._check_camera.set_sensitive(lan)
        if not lan:
            self._check_camera.set_active(False)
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

    def _place(self) -> None:
        mode = self._vars.get("mode", "lan")
        height = (
            self.G.SETTINGS_HEIGHTS[2]
            if mode == "cloud"
            else self.G.SETTINGS_HEIGHTS[1]
            if self._advanced_open
            else self.G.SETTINGS_HEIGHTS[0]
        )
        self.window.set_default_size(self.WIDTH, height)
        self.window.resize(self.WIDTH, height)
        self.window.set_size_request(self.WIDTH, height)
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
            "camera": self._check_camera.get_active() if mode == "lan" else False,
            "save_window_position": self._check_save_window_position.get_active(),
            "camera_quality": self._combos["camera_quality"].get_active_id() or "high",
            "notifications": self._check_notifications.get_active(),
            "language": self._combos["language"].get_active_id() or "ru",
            "log_level": self._combos["log_level"].get_active_id() or "INFO",
            "history_retention_days": int(self._combos["history_retention_days"].get_active_id() or "180"),
            "spool_low_threshold_grams": spool_low_threshold_grams,
        }
        try:
            values = normalize_settings(values, strict=True)
        except ValueError as exc:
            self._notice(self.text["notice_check"], str(exc), "warning")
            return
        self.owner.apply_settings(values)
        self.close()

    def close(self) -> bool:
        if self.owner.settings_window is self.window:
            self.owner.settings_window = None
            self.owner._set_keep_above(self.owner.window, True)
        self.window.destroy()
        return True


class GtkTelemetryDetails:
    """Scrollable, read-only diagnostics view for the compact HUD."""

    def __init__(self, owner: "GtkOSD") -> None:
        self.owner = owner
        self.Gtk = owner.Gtk
        self.GLib = owner.GLib
        self.window = self.Gtk.Window(type=self.Gtk.WindowType.TOPLEVEL)
        self.window.set_name("kobra-details-window")
        self.window.get_style_context().add_class("kobra-window")
        self.window.set_title(owner.labels["details_title"])
        self.window.set_default_size(560, 650)
        self.window.set_resizable(True)
        self.window.set_transient_for(owner.window)
        owner._set_keep_above(self.window, True)
        self.window.connect("destroy", self._destroyed)
        self.window.connect("key-press-event", self._key_press)
        owner.details_window = self.window

        root = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=0)
        root.set_border_width(16)
        header = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        title = self.Gtk.Label(label=owner.labels["details_title"], xalign=0)
        title.get_style_context().add_class("kobra-title")
        header.pack_start(title, True, True, 0)
        close = self.Gtk.Button(label=owner.labels["details_close"])
        close.get_style_context().add_class("kobra-link")
        close.connect("clicked", lambda *_args: self.window.destroy())
        header.pack_end(close, False, False, 0)
        root.pack_start(header, False, False, 0)

        separator = self.Gtk.Separator(orientation=self.Gtk.Orientation.HORIZONTAL)
        root.pack_start(separator, False, False, 12)
        scrolled = self.Gtk.ScrolledWindow()
        scrolled.set_policy(self.Gtk.PolicyType.AUTOMATIC, self.Gtk.PolicyType.AUTOMATIC)
        self.text = self.Gtk.Label(xalign=0, yalign=0)
        self.text.set_selectable(True)
        self.text.set_line_wrap(True)
        self.text.set_line_wrap_mode(owner.Pango.WrapMode.WORD_CHAR)
        self.text.set_max_width_chars(90)
        self.text.get_style_context().add_class("kobra-detail-text")
        charts = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=6)
        self.thermal_chart = self.Gtk.DrawingArea()
        self.thermal_chart.set_size_request(-1, 152)
        self.thermal_chart.connect("draw", lambda area, cr: owner._draw_live_chart(area, cr, "thermal"))
        self.thermal_chart.get_accessible().set_name(owner.labels["live_thermal"])
        self.progress_chart = self.Gtk.DrawingArea()
        self.progress_chart.set_size_request(-1, 86)
        self.progress_chart.connect("draw", lambda area, cr: owner._draw_live_chart(area, cr, "progress"))
        self.progress_chart.get_accessible().set_name(owner.labels["live_progress"])
        charts.pack_start(self.thermal_chart, False, False, 0)
        charts.pack_start(self.progress_chart, False, False, 0)
        self.chart_summary = self.Gtk.Label(xalign=0)
        self.chart_summary.set_line_wrap(True)
        self.chart_summary.set_line_wrap_mode(owner.Pango.WrapMode.WORD_CHAR)
        self.chart_summary.set_selectable(True)
        self.chart_summary.get_style_context().add_class("kobra-muted")
        charts.pack_start(self.chart_summary, False, False, 0)
        root.pack_start(charts, False, False, 0)
        scrolled.add(self.text)
        root.pack_start(scrolled, True, True, 0)
        self.window.add(root)
        self.refresh()
        self.window.show_all()
        self._timer = self.GLib.timeout_add(500, self.refresh)

    def _destroyed(self, *_args: Any) -> None:
        self.owner.details_window = None
        self._timer = None

    def _key_press(self, _widget: Any, event: Any) -> bool:
        if event.keyval == self.owner.Gdk.KEY_Escape:
            self.window.destroy()
            return True
        return False

    def refresh(self) -> bool:
        if self.owner._closing or self.owner.details_window is None:
            return False
        thermal_summary, progress_summary = self.owner._live_chart_summaries()
        self.thermal_chart.get_accessible().set_description(thermal_summary)
        self.progress_chart.get_accessible().set_description(progress_summary)
        self.chart_summary.set_text(f"{thermal_summary}\n{progress_summary}")
        self.text.set_text(
            format_telemetry_details(
                self.owner.snapshot,
                self.owner.labels,
                status_text=self.owner._display_status(self.owner.snapshot.status),
                phase_text=self.owner._display_phase(self.owner.snapshot.phase),
                duration_formatter=self.owner._display_duration,
                report_interval_seconds=self.owner.args.poll,
                camera_diagnostics=self.owner._camera_diagnostics_text(),
            )
        )
        self.thermal_chart.queue_draw()
        self.progress_chart.queue_draw()
        return True


class GtkPrintHistory:
    """Scrollable local print log with a summary and explicit clear action."""

    CHART_DAYS = 14

    def __init__(self, owner: "GtkOSD"):
        self.owner = owner
        self.Gtk = owner.Gtk
        self.window = self.Gtk.Window(type=self.Gtk.WindowType.TOPLEVEL)
        self.window.set_name("kobra-history")
        self.window.get_style_context().add_class("kobra-window")
        self.window.set_title(owner.labels["history_title"])
        self.window.set_default_size(700, 560)
        self.window.set_resizable(True)
        self.window.set_transient_for(owner.window)
        owner._set_keep_above(self.window, True)
        self.window.connect("destroy", self._destroyed)
        self.window.connect("key-press-event", self._key_press)
        owner.history_window = self

        root = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=12)
        root.set_border_width(16)
        header = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        title = self.Gtk.Label(label=owner.labels["history_title"], xalign=0)
        title.get_style_context().add_class("kobra-title")
        header.pack_start(title, True, True, 0)
        self.close_button = self.Gtk.Button(label=owner.labels["history_close"])
        self.close_button.get_style_context().add_class("kobra-link")
        self.close_button.connect("clicked", lambda *_args: self.window.destroy())
        header.pack_end(self.close_button, False, False, 0)
        root.pack_start(header, False, False, 0)

        summary = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=8)
        summary.set_name("kobra-history-summary")
        summary.get_style_context().add_class("kobra-panel")
        summary.get_style_context().add_class("kobra-history-summary")
        heading = self.Gtk.Label(label=owner.labels["history_latest"], xalign=0)
        heading.get_style_context().add_class("kobra-section")
        summary.pack_start(heading, False, False, 0)
        self.summary_text = self.Gtk.Label(xalign=0, yalign=0)
        self.summary_text.set_line_wrap(True)
        self.summary_text.set_line_wrap_mode(owner.Pango.WrapMode.WORD_CHAR)
        self.summary_text.set_width_chars(58)
        self.summary_text.set_max_width_chars(58)
        self.summary_text.set_hexpand(True)
        self.summary_text.get_style_context().add_class("kobra-detail-text")
        summary.pack_start(self.summary_text, False, False, 0)
        self.statistics_text = self.Gtk.Label(xalign=0)
        self.statistics_text.set_line_wrap(True)
        self.statistics_text.set_line_wrap_mode(owner.Pango.WrapMode.WORD_CHAR)
        self.statistics_text.set_width_chars(58)
        self.statistics_text.set_max_width_chars(58)
        self.statistics_text.set_hexpand(True)
        self.statistics_text.get_style_context().add_class("kobra-muted")
        summary.pack_start(self.statistics_text, False, False, 0)
        self._history_spools: list[tuple[str, float, float | None]] = []
        self.history_spool_area = self.Gtk.DrawingArea()
        self.history_spool_area.set_size_request(-1, 24)
        self.history_spool_area.connect("draw", self._draw_history_spools)
        summary.pack_start(self.history_spool_area, False, False, 0)
        self.chart_expander = self.Gtk.Expander(label=owner.labels["history_analytics"])
        self.chart_expander.set_expanded(False)
        chart_content = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=6)
        self.chart = self.Gtk.DrawingArea()
        self.chart.set_size_request(-1, 232)
        self.chart.connect("draw", self._draw_history)
        self.chart.get_accessible().set_name(owner.labels["history_analytics"])
        chart_content.pack_start(self.chart, False, False, 0)
        self.chart_text_summary = self.Gtk.Label(xalign=0, yalign=0)
        self.chart_text_summary.set_line_wrap(True)
        self.chart_text_summary.set_line_wrap_mode(owner.Pango.WrapMode.WORD_CHAR)
        self.chart_text_summary.set_selectable(True)
        self.chart_text_summary.get_style_context().add_class("kobra-muted")
        chart_content.pack_start(self.chart_text_summary, False, False, 0)
        self.chart_expander.add(chart_content)
        summary.pack_start(self.chart_expander, False, False, 0)
        self._layout_has_records: bool | None = None
        root.pack_start(summary, False, False, 0)

        self.listbox = self.Gtk.ListBox()
        self.listbox.set_name("kobra-history-list")
        self.listbox.set_selection_mode(self.Gtk.SelectionMode.NONE)
        self.listbox.set_activate_on_single_click(False)
        scrolled = self.Gtk.ScrolledWindow()
        scrolled.set_name("kobra-history-scrolled")
        scrolled.set_policy(self.Gtk.PolicyType.NEVER, self.Gtk.PolicyType.AUTOMATIC)
        scrolled.set_shadow_type(self.Gtk.ShadowType.NONE)
        scrolled.add(self.listbox)
        scrolled.set_no_show_all(True)
        self.history_scrolled = scrolled
        root.pack_start(scrolled, True, True, 0)

        actions = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        self.manage_spools_button = self.Gtk.Button(label=owner.labels["spool_manage"])
        self.manage_spools_button.get_style_context().add_class("kobra-secondary")
        self.manage_spools_button.connect("clicked", owner.open_spools)
        actions.pack_start(self.manage_spools_button, False, False, 0)
        self.clear_button = self.Gtk.Button(label=owner.labels["history_clear"])
        self.clear_button.get_style_context().add_class("kobra-secondary")
        self.clear_button.set_no_show_all(True)
        self.clear_button.connect("clicked", self._confirm_clear)
        actions.pack_start(self.clear_button, False, False, 0)
        root.pack_end(actions, False, False, 0)
        self.window.add(root)
        self.refresh()
        self.window.show_all()
        self._timer = None

    def present(self) -> None:
        self.window.present()

    def destroy(self) -> None:
        self.window.destroy()

    def _destroyed(self, *_args: Any) -> None:
        self.owner.history_window = None
        self._timer = None

    def _key_press(self, _widget: Any, event: Any) -> bool:
        if event.keyval == self.owner.Gdk.KEY_Escape:
            self.window.destroy()
            return True
        return False

    def _format_record(self, record: PrintRecord) -> str:
        labels = self.owner.labels
        result = labels[f"history_{record.outcome}"]
        try:
            completed = datetime.fromisoformat(record.completed_at).astimezone().strftime("%Y-%m-%d %H:%M")
        except ValueError:
            completed = record.completed_at
        usage = record.material_usage
        if record.material_usage_unit and not usage.lower().endswith(record.material_usage_unit.lower()):
            usage = f"{usage} {record.material_usage_unit}".strip()
        if len(record.feed_locations) > 1:
            feeder_parts = []
            for location in record.feed_locations:
                if location == "external":
                    feeder_parts.append(self.owner.labels["details_external"])
                elif location.startswith("ace:"):
                    _, unit, slot = location.split(":", maxsplit=2)
                    feeder_parts.append(f"ACE {unit} · {self.owner.labels['history_feed_slot'].lower()} {slot}")
            feeder = ", ".join(feeder_parts) or "—"
        else:
            feeder = (
                f"ACE {record.feed_unit} · {self.owner.labels['history_feed_slot'].lower()} {record.feed_slot}"
                if record.feed_unit is not None and record.feed_slot is not None
                else "—"
            )
        if record.material_usage_source:
            usage = f"{usage} · {labels['history_usage_source']}: {record.material_usage_source.upper()}"
        progress = f"{record.progress:.0f}%" if record.progress is not None else "—"
        source = labels[f"history_source_{record.record_source}"]
        return "\n".join(
            (
                f"{labels['history_job']}: {record.job}",
                f"{labels['history_result']}: {result} · {completed} · {progress} · "
                f"{labels['history_source']}: {source}",
                f"{labels['history_duration']}: {self.owner._display_duration(record.print_time)}",
                f"{labels['history_material']}: {record.material} · {labels['history_usage']}: {usage}",
                f"{labels['history_feed_slot']}: {feeder}",
                f"{labels['history_printer']}: {record.printer}",
            )
        )

    def _format_summary(self, record: PrintRecord) -> str:
        labels = self.owner.labels
        outcome = labels[f"history_{record.outcome}"]
        try:
            completed = datetime.fromisoformat(record.completed_at).astimezone().strftime("%Y-%m-%d %H:%M")
        except ValueError:
            completed = record.completed_at
        return f"{record.job}\n{labels['history_result']}: {outcome} · {completed}"

    @staticmethod
    def _duration_seconds(value: str) -> int | None:
        match = re.fullmatch(r"(?:(\d+)\s+(?:days?|д)\s*,?\s*)?(\d+):([0-5]\d):([0-5]\d)", value.strip(), re.I)
        if match is None:
            return None
        days, hours, minutes, seconds = match.groups()
        return int(days or 0) * 86400 + int(hours) * 3600 + int(minutes) * 60 + int(seconds)

    def _format_chart_accessible_summary(self, records: list[PrintRecord]) -> str:
        parsed: list[tuple[PrintRecord, datetime.date | None, int | None, float | None, str | None]] = []
        for record in records:
            try:
                day = datetime.fromisoformat(record.completed_at).astimezone().date()
            except ValueError:
                day = None
            duration_seconds = self._duration_seconds(record.print_time)
            usage_match = re.search(r"\d+(?:\.\d+)?", record.material_usage)
            usage = float(usage_match.group()) if usage_match else None
            unit = record.material_usage_unit.lower()
            if unit not in {"g", "mm"}:
                unit = None
            parsed.append((record, day, duration_seconds, usage if unit else None, unit))
        dated_days = [item[1] for item in parsed if item[1] is not None]
        if not dated_days:
            return self.owner.labels["history_chart_empty"]

        days = self._chart_days(max(dated_days))
        undated_count = sum(item[1] is None for item in parsed)
        lines = [
            self.owner.labels["history_chart_accessible_header"].format(
                start=days[0].isoformat(),
                end=days[-1].isoformat(),
                undated=undated_count,
            )
        ]
        for day in days:
            subset = [item for item in parsed if item[1] == day]
            if not subset:
                lines.append(self.owner.labels["history_chart_accessible_empty_day"].format(date=day.isoformat()))
                continue
            completed = sum(item[0].outcome == "completed" for item in subset)
            cancelled = sum(item[0].outcome == "cancelled" for item in subset)
            failed = sum(item[0].outcome == "failed" for item in subset)
            other = len(subset) - completed - cancelled - failed
            duration_values = [item[2] for item in subset if item[2] is not None]
            grams = [item[3] for item in subset if item[3] is not None and item[4] == "g"]
            millimeters = [item[3] for item in subset if item[3] is not None and item[4] == "mm"]
            lines.append(
                self.owner.labels["history_chart_accessible_day"].format(
                    date=day.isoformat(),
                    jobs=len(subset),
                    completed=completed,
                    cancelled=cancelled,
                    failed=failed,
                    other=other,
                    duration=(
                        f"{sum(duration_values) / len(duration_values) / 60:.1f} "
                        f"{self.owner.labels['history_chart_minute_unit']}"
                        if duration_values
                        else "—"
                    ),
                    duration_coverage=f"{len(duration_values)}/{len(subset)}",
                    grams=(f"{sum(grams):.1f} g" if grams else "—"),
                    grams_coverage=f"{len(grams)}/{len(subset)}",
                    millimeters=(f"{sum(millimeters):.1f} mm" if millimeters else "—"),
                    millimeters_coverage=f"{len(millimeters)}/{len(subset)}",
                )
            )
        return "\n".join(lines)

    def _sync_window_height(self, has_records: bool) -> None:
        if self._layout_has_records == has_records:
            return
        self._layout_has_records = has_records
        history_height = 560 if has_records else 340
        self.window.set_default_size(700, history_height)
        self.window.resize(700, history_height)

    def refresh(self) -> bool:
        if self.owner._closing or self.owner.history_window is not self:
            return False
        records = self.owner.history_store.records
        self.clear_button.set_sensitive(bool(records))
        self.clear_button.set_visible(bool(records))
        self.history_scrolled.set_visible(bool(records))
        dated_records = 0
        for record in records:
            try:
                datetime.fromisoformat(record.completed_at)
            except ValueError:
                continue
            dated_records += 1
        self._sync_window_height(bool(records))
        self.chart.set_size_request(-1, 232 if dated_records else 72)
        chart_summary = self._format_chart_accessible_summary(records)
        self.chart_text_summary.set_text(chart_summary)
        self.chart.get_accessible().set_description(chart_summary.splitlines()[0])
        self.summary_text.set_text(self._format_summary(records[0]) if records else self.owner.labels["history_empty"])
        statistics = summarize_history(records)
        top_materials = sorted(
            statistics["materials"].items(), key=lambda item: (-item[1]["records"], item[0].casefold())
        )[:3]
        material_summary = (
            ", ".join(
                f"{name} {values['usage_grams']:.1f} g" if values["usage_records"] else name
                for name, values in top_materials
            )
            or self.owner.labels["history_no_usage"]
        )
        summary_text = self.owner.labels["history_statistics"].format(
            count=statistics["record_count"], materials=material_summary
        )
        spools = spool_summary(
            records,
            printer_key=self.owner.args.ip,
            low_threshold_grams=self.owner.args.spool_low_threshold_grams,
        )
        if spools:
            spool_lines = [
                f"ACE {item['ace_unit']} · {item['slot']}: {self.owner.labels['history_spool_estimated']} "
                f"{item['estimated_remaining_grams']:.1f} g"
                + (f" · {self.owner.labels['history_spool_low']}" if item["low"] else "")
                for item in spools
            ]
            summary_text += "\n" + " · ".join(spool_lines)
        catalogue = list_spools(
            records=records,
            printer_key=self.owner.args.ip,
            low_threshold_grams=self.owner.args.spool_low_threshold_grams,
        )
        self._history_spools = []
        for summary_item in spools:
            location = (summary_item["ace_unit"], summary_item["slot"])
            spool_item = next(
                (
                    item
                    for item in catalogue
                    if (item.get("location") or {}).get("unit") == location[0]
                    and (item.get("location") or {}).get("slot") == location[1]
                ),
                None,
            )
            full = spool_item.get("full_filament_grams") if spool_item else None
            try:
                full_value = (
                    float(full) if full is not None and math.isfinite(float(full)) and float(full) > 0 else None
                )
            except (TypeError, ValueError):
                full_value = None
            self._history_spools.append(
                (
                    f"ACE {location[0]} · {location[1]}",
                    float(summary_item["estimated_remaining_grams"]),
                    full_value,
                )
            )
        self.history_spool_area.set_size_request(-1, len(self._history_spools) * 22)
        self.history_spool_area.queue_draw()
        self.statistics_text.set_text(summary_text if records else "")
        self.chart.queue_draw()
        for child in self.listbox.get_children():
            self.listbox.remove(child)
        for record in records:
            row = self.Gtk.ListBoxRow()
            card = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=4)
            card.get_style_context().add_class("kobra-panel")
            card.get_style_context().add_class("kobra-history-record")
            label = self.Gtk.Label(label=self._format_record(record), xalign=0, yalign=0)
            label.set_line_wrap(True)
            label.set_line_wrap_mode(self.owner.Pango.WrapMode.WORD_CHAR)
            label.set_width_chars(58)
            label.set_max_width_chars(58)
            label.set_hexpand(True)
            label.get_style_context().add_class("kobra-detail-text")
            card.pack_start(label, False, False, 0)
            row.add(card)
            self.listbox.add(row)
        self.listbox.show_all()
        return True

    def _draw_history_spools(self, area: Any, cr: Any) -> bool:
        width = area.get_allocated_width()
        self.owner._set_source(cr, self.owner.PANEL)
        cr.rectangle(0, 0, width, area.get_allocated_height())
        cr.fill()
        if not self._history_spools:
            return False
        for index, (name, remaining, full) in enumerate(self._history_spools):
            y = index * 22 + 4
            suffix = (
                f"{self.owner.labels['history_spool_estimated']} {remaining:.0f} g · {remaining / full * 100:.0f}%"
                if full is not None
                else f"{remaining:.0f} g · {self.owner.labels['history_spool_capacity_unknown']}"
            )
            self._history_chart_text(area, cr, f"{name} · {suffix}", 4, y, size=8)
            if full is None:
                continue
            fraction = min(1.0, max(0.0, remaining / full))
            bar_x, bar_y, bar_width, bar_height = 260, y + 1, max(4, width - 276), 7
            self.owner._set_source(cr, self.owner.TRACK)
            cr.rectangle(bar_x, bar_y, bar_width, bar_height)
            cr.fill()
            threshold = self.owner.args.spool_low_threshold_grams
            color = (
                self.owner.RED
                if remaining <= 0
                else self.owner.AMBER
                if threshold > 0 and remaining <= threshold
                else self.owner.GREEN
            )
            self.owner._set_source(cr, color)
            cr.rectangle(bar_x, bar_y, bar_width * fraction, bar_height)
            cr.fill()
        return False

    def _draw_history(self, area: Any, cr: Any) -> bool:
        width, height = area.get_allocated_width(), area.get_allocated_height()
        cr.set_source_rgba(*self.owner._hex_rgba(self.owner.PANEL))
        cr.rectangle(0, 0, width, height)
        cr.fill()
        records = self.owner.history_store.records
        parsed: list[tuple[PrintRecord, datetime.date | None, int | None, float | None, str | None]] = []
        for record in records:
            try:
                day = datetime.fromisoformat(record.completed_at).astimezone().date()
            except ValueError:
                day = None
            seconds = self._duration_seconds(record.print_time)
            usage_match = re.search(r"\d+(?:\.\d+)?", record.material_usage)
            usage = float(usage_match.group()) if usage_match else None
            unit = record.material_usage_unit.lower()
            if unit not in {"g", "mm"}:
                unit = None
            parsed.append((record, day, seconds, usage if unit else None, unit))
        dated = [item[1] for item in parsed if item[1] is not None]
        if not dated:
            self._history_chart_text(area, cr, self.owner.labels["history_chart_empty"], 10, height / 2)
            return False
        last_day = max(dated)
        days = self._chart_days(last_day)
        chart_period = {"start": days[0].isoformat(), "end": days[-1].isoformat()}
        plot_left, plot_right = 122, width - 18
        row_height = 56
        sections = (
            ("history_chart_jobs", 0),
            ("history_chart_duration", 1),
            ("history_chart_grams", 2),
            ("history_chart_mm", 3),
        )
        colors = (self.owner.GREEN, self.owner.AMBER, self.owner.RED)
        for row, (title_key, section) in enumerate(sections):
            y0 = row * row_height
            subset = [item for item in parsed if item[1] in days]
            if section == 0:
                known = len(subset)
                unknown = sum(item[1] is None for item in parsed)
                missing = f"{unknown} ({unknown * 100 / max(1, len(parsed)):.0f}%)"
                title = self.owner.labels[title_key].format(known=known, unknown=missing, **chart_period)
                maxima = max(1, max((sum(1 for item in subset if item[1] == day) for day in days), default=0))
            elif section == 1:
                valid = [item for item in subset if item[2] is not None]
                unknown = len(subset) - len(valid)
                missing = f"{unknown} ({unknown * 100 / max(1, len(subset)):.0f}%)"
                title = self.owner.labels[title_key].format(known=len(valid), unknown=missing, **chart_period)
                max_seconds = max((item[2] or 0 for item in valid), default=0)
                maxima = max(1, math.ceil(max_seconds / 60))
            else:
                target_unit = "g" if section == 2 else "mm"
                valid = [item for item in subset if item[3] is not None and item[4] == target_unit]
                unknown_usage = sum(item[3] is None for item in subset)
                missing = f"{unknown_usage} ({unknown_usage * 100 / max(1, len(subset)):.0f}%)"
                title = self.owner.labels[title_key].format(known=len(valid), unknown=missing, **chart_period)
                maxima = max(1, max((sum(item[3] or 0 for item in valid if item[1] == day) for day in days), default=0))
            self._history_chart_text(area, cr, title, 4, y0 + 5, size=8)
            chart_top, chart_bottom = y0 + 22, y0 + row_height - 12
            self.owner._set_source(cr, self.owner.BORDER)
            cr.set_line_width(0.7)
            for grid_y in (chart_top, (chart_top + chart_bottom) / 2, chart_bottom):
                cr.move_to(plot_left, grid_y)
                cr.line_to(plot_right, grid_y)
            cr.stroke()
            max_label = f"{maxima:g}"
            self._history_chart_text(area, cr, max_label, 82, chart_top, size=8)
            self._history_chart_text(area, cr, "0", 98, chart_bottom - 8, size=8)
            step = (plot_right - plot_left) / len(days)
            bar_width = max(2, step * 0.62)
            for index, day in enumerate(days):
                x = plot_left + (index + 0.5) * step
                if section == 0:
                    base = chart_bottom
                    for color, outcome in zip(colors, ("completed", "cancelled", "failed")):
                        value = sum(1 for item in subset if item[1] == day and item[0].outcome == outcome)
                        bar_height = (chart_bottom - chart_top) * value / maxima
                        self.owner._set_source(cr, color)
                        cr.rectangle(x - bar_width / 2, base - bar_height, bar_width, bar_height)
                        cr.fill()
                        base -= bar_height
                elif section == 1:
                    values = [item[2] for item in subset if item[1] == day and item[2] is not None]
                    if values:
                        value = sum(values) / len(values)
                        bar_height = (chart_bottom - chart_top) * (value / 60) / maxima
                        self.owner._set_source(cr, self.owner.ACCENT)
                        cr.rectangle(x - bar_width / 2, chart_bottom - bar_height, bar_width, bar_height)
                        cr.fill()
                else:
                    target_unit = "g" if section == 2 else "mm"
                    value = sum(item[3] or 0 for item in subset if item[1] == day and item[4] == target_unit)
                    if value:
                        bar_height = (chart_bottom - chart_top) * value / maxima
                        self.owner._set_source(cr, self.owner.ACCENT if section == 2 else self.owner.MUTED)
                        cr.rectangle(x - bar_width / 2, chart_bottom - bar_height, bar_width, bar_height)
                        cr.fill()
                if index % 2 == 0:
                    self._history_chart_text(
                        area, cr, day.strftime("%m-%d"), x, chart_bottom + 1, size=8, centered=True
                    )
        return False

    @classmethod
    def _chart_days(cls, last_day: datetime.date) -> list[datetime.date]:
        return [last_day - timedelta(days=cls.CHART_DAYS - 1 - index) for index in range(cls.CHART_DAYS)]

    def _history_chart_text(
        self, area: Any, cr: Any, text: str, x: float, y: float, *, size: int = 8, centered: bool = False
    ) -> None:
        layout = area.create_pango_layout(str(text))
        layout.set_font_description(self.owner.Pango.FontDescription(f"Sans {size}"))
        if centered:
            text_width, _ = layout.get_pixel_size()
            x -= text_width / 2
        self.owner._set_source(cr, self.owner.TEXT if size > 6 else self.owner.MUTED)
        cr.move_to(x, y)
        self.owner.PangoCairo.show_layout(cr, layout)

    def _confirm_clear(self, *_args: Any) -> None:
        dialog = self.Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            message_type=self.Gtk.MessageType.QUESTION,
            buttons=self.Gtk.ButtonsType.NONE,
            text=self.owner.labels["history_clear_title"],
        )
        dialog.format_secondary_text(self.owner.labels["history_clear_confirm"])
        dialog.add_button(self.owner.labels["history_close"], self.Gtk.ResponseType.CANCEL)
        dialog.add_button(self.owner.labels["history_clear_yes"], self.Gtk.ResponseType.ACCEPT)
        response = dialog.run()
        dialog.destroy()
        if response == self.Gtk.ResponseType.ACCEPT:
            try:
                self.owner.history_store.clear()
            except OSError as exc:
                LOGGER.warning("Cannot clear print history: %s", exc)
            self.refresh()


class GtkSpoolCatalog:
    """Local spool catalogue, assignment controls, scanner prompt, and labels."""

    def __init__(self, owner: "GtkOSD"):
        self.owner = owner
        self.Gtk = owner.Gtk
        self.window = self.Gtk.Window(type=self.Gtk.WindowType.TOPLEVEL)
        self.window.set_name("kobra-spool-catalog")
        self.window.get_style_context().add_class("kobra-window")
        self.window.set_title(owner.labels["spool_title"])
        self.window.set_default_size(780, 360)
        self.window.set_resizable(True)
        self.window.set_transient_for(owner.window)
        owner._set_keep_above(self.window, True)
        self.window.connect("destroy", self._destroyed)
        self.window.connect("key-press-event", self._key_press)
        owner.spools_window = self

        root = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=10)
        root.set_border_width(16)
        header = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        title = self.Gtk.Label(label=owner.labels["spool_title"], xalign=0)
        title.get_style_context().add_class("kobra-title")
        header.pack_start(title, True, True, 0)
        close = self.Gtk.Button(label=owner.labels["history_close"])
        close.get_style_context().add_class("kobra-link")
        close.connect("clicked", lambda *_args: self.window.destroy())
        header.pack_end(close, False, False, 0)
        root.pack_start(header, False, False, 0)

        intro = self.Gtk.Label(label=owner.labels["spool_intro"], xalign=0)
        intro.set_line_wrap(True)
        intro.get_style_context().add_class("kobra-muted")
        root.pack_start(intro, False, False, 0)

        scan_row = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        self.id_entry = self.Gtk.Entry()
        self.id_entry.set_placeholder_text(owner.labels["spool_scan"])
        self.id_entry.set_hexpand(True)
        self.id_entry.connect("activate", self._assign_ace)
        scan_row.pack_start(self.id_entry, True, True, 0)
        self.slot_combo = self.Gtk.ComboBoxText()
        for unit in range(1, 9):
            for slot in range(1, 5):
                location = f"{unit}:{slot}"
                self.slot_combo.append(location, owner.labels["spool_location_ace"].format(unit=unit, slot=slot))
        self.slot_combo.set_active_id("1:1")
        scan_row.pack_start(self.slot_combo, False, False, 0)
        root.pack_start(scan_row, False, False, 0)

        actions = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        self._button(actions, "spool_assign", self._assign_ace)
        self._button(actions, "spool_unassign", self._unassign_ace)
        self._button(actions, "spool_assign_external", self._assign_external)
        self._button(actions, "spool_unassign_external", self._unassign_external)
        root.pack_start(actions, False, False, 0)

        catalogue_actions = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        self._button(catalogue_actions, "spool_add", self._add_dialog)
        self._button(catalogue_actions, "spool_adjust", self._adjust_dialog)
        self._button(catalogue_actions, "spool_stock_in", lambda *_args: self._stock_dialog(receive=True))
        self._button(catalogue_actions, "spool_stock_out", lambda *_args: self._stock_dialog(receive=False))
        self._button(catalogue_actions, "spool_label", self._print_label)
        root.pack_start(catalogue_actions, False, False, 0)

        self.listbox = self.Gtk.ListBox()
        self.listbox.set_name("kobra-spool-list")
        self.listbox.set_selection_mode(self.Gtk.SelectionMode.NONE)
        scrolled = self.Gtk.ScrolledWindow()
        scrolled.set_name("kobra-spool-scrolled")
        scrolled.set_policy(self.Gtk.PolicyType.NEVER, self.Gtk.PolicyType.AUTOMATIC)
        scrolled.set_shadow_type(self.Gtk.ShadowType.NONE)
        scrolled.add(self.listbox)
        self.scrolled = scrolled

        self.empty_state = self.Gtk.Label(label=owner.labels["spool_empty_catalog"], xalign=0)
        self.empty_state.set_line_wrap(True)
        self.empty_state.get_style_context().add_class("kobra-empty-state")
        root.pack_start(self.empty_state, False, False, 0)
        root.pack_start(self.scrolled, True, True, 0)

        self.window.add(root)
        self.refresh()
        self.window.show_all()
        self._timer = owner.GLib.timeout_add(3000, self.refresh)

    def _button(self, parent: Any, label_key: str, callback: Callable[..., Any]) -> Any:
        button = self.Gtk.Button(label=self.owner.labels[label_key])
        button.get_style_context().add_class("kobra-secondary")
        button.connect("clicked", callback)
        parent.pack_start(button, False, False, 0)
        return button

    def _destroyed(self, *_args: Any) -> None:
        self.owner.spools_window = None
        self._timer = None

    def _key_press(self, _widget: Any, event: Any) -> bool:
        if event.keyval == self.owner.Gdk.KEY_Escape:
            self.window.destroy()
            return True
        return False

    def present(self) -> None:
        self.window.present()

    def destroy(self) -> None:
        self.window.destroy()

    def _selected_location(self) -> tuple[int, int]:
        active = self.slot_combo.get_active_id()
        if not active:
            raise ValueError(self.owner.labels["spool_choose_slot"])
        return tuple(map(int, active.split(":")))  # type: ignore[return-value]

    def _records(self) -> tuple[PrintRecord, ...]:
        return self.owner.history_store.records

    def _notify(self, message: str, *, error: bool = False) -> None:
        dialog = self.Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            message_type=self.Gtk.MessageType.ERROR if error else self.Gtk.MessageType.INFO,
            buttons=self.Gtk.ButtonsType.OK,
            text=message,
        )
        dialog.run()
        dialog.destroy()

    def _run_action(self, action: Callable[[], Any]) -> None:
        try:
            action()
        except (OSError, ValueError, TypeError) as exc:
            LOGGER.warning("%s: %s", self.owner.labels["spool_error"], type(exc).__name__)
            self._notify(f"{self.owner.labels['spool_error']}: {exc}", error=True)
        self.owner._check_low_spool_notifications(force=True)
        self.refresh()

    def _assign_ace(self, *_args: Any) -> None:
        def action() -> None:
            unit, slot = self._selected_location()
            assign_spool(
                self.id_entry.get_text(),
                unit,
                slot,
                self._records(),
                printer_key=self.owner.args.ip,
            )

        self._run_action(action)

    def _unassign_ace(self, *_args: Any) -> None:
        def action() -> None:
            unit, slot = self._selected_location()
            unassign_spool(unit, slot, self._records(), printer_key=self.owner.args.ip)

        self._run_action(action)

    def _assign_external(self, *_args: Any) -> None:
        self._run_action(
            lambda: assign_external_spool(self.id_entry.get_text(), self._records(), printer_key=self.owner.args.ip)
        )

    def _unassign_external(self, *_args: Any) -> None:
        self._run_action(lambda: unassign_external_spool(printer_key=self.owner.args.ip))

    def _add_dialog(self, *_args: Any) -> None:
        labels = self.owner.labels
        dialog = self.Gtk.Dialog(title=labels["spool_add"], transient_for=self.window, modal=True)
        dialog.add_button(labels["history_close"], self.Gtk.ResponseType.CANCEL)
        dialog.add_button(labels["spool_add"], self.Gtk.ResponseType.ACCEPT)
        content = dialog.get_content_area()
        grid = self.Gtk.Grid()
        grid.set_column_spacing(12)
        grid.set_row_spacing(8)
        grid.set_margin_top(16)
        grid.set_margin_bottom(16)
        grid.set_margin_start(16)
        grid.set_margin_end(16)
        content.pack_start(grid, True, True, 0)
        fields = (
            ("spool_material", "PLA"),
            ("spool_color", ""),
            ("spool_remaining", "1000"),
            ("spool_full", ""),
            ("spool_purchase_price", ""),
            ("spool_currency", ""),
            ("spool_empty", ""),
            ("spool_density", ""),
            ("spool_diameter", "1.75"),
            ("spool_brand", ""),
            ("spool_sku", ""),
            ("spool_notes", ""),
        )
        entries = {}
        for row, (key, default) in enumerate(fields):
            label = self.Gtk.Label(label=labels[key], xalign=0)
            entry = self.Gtk.Entry()
            entry.set_text(default)
            entry.set_hexpand(True)
            grid.attach(label, 0, row, 1, 1)
            grid.attach(entry, 1, row, 1, 1)
            entries[key] = entry
        dialog.show_all()
        response = dialog.run()
        values = {key: entry.get_text().strip() for key, entry in entries.items()}
        dialog.destroy()
        if response != self.Gtk.ResponseType.ACCEPT:
            return

        def optional_float(key: str) -> float | None:
            return float(values[key].replace(",", ".")) if values[key] else None

        def action() -> None:
            spool = add_spool(
                values["spool_material"],
                values["spool_color"],
                remaining_grams=float(values["spool_remaining"].replace(",", ".")),
                full_filament_grams=optional_float("spool_full"),
                empty_spool_grams=optional_float("spool_empty"),
                purchase_price=values["spool_purchase_price"],
                currency=values["spool_currency"],
                density_g_cm3=optional_float("spool_density"),
                diameter_mm=optional_float("spool_diameter") or 1.75,
                manufacturer=values["spool_brand"],
                sku=values["spool_sku"],
                notes=values["spool_notes"],
            )
            self.id_entry.set_text(spool["label_code"])

        self._run_action(action)

    def _print_label(self, *_args: Any) -> None:
        identifier = self.id_entry.get_text().strip()
        if not identifier:
            self._notify(self.owner.labels["spool_scan"], error=True)
            return
        chooser = self.Gtk.FileChooserDialog(
            title=self.owner.labels["spool_label"],
            transient_for=self.window,
            action=self.Gtk.FileChooserAction.SAVE,
            buttons=(),
        )
        chooser.add_button(self.owner.labels["history_close"], self.Gtk.ResponseType.CANCEL)
        chooser.add_button(self.owner.labels["spool_label"], self.Gtk.ResponseType.ACCEPT)
        chooser.set_current_name("spool-label.html")
        response = chooser.run()
        filename = chooser.get_filename() if response == self.Gtk.ResponseType.ACCEPT else None
        chooser.destroy()
        if not filename:
            return

        def action() -> None:
            destination = Path(filename)
            write_labels_html((identifier,), destination)
            webbrowser.open(destination.as_uri())
            self._notify(self.owner.labels["spool_saved_label"])

        self._run_action(action)

    def _stock_dialog(self, *, receive: bool) -> None:
        identifier = self.id_entry.get_text().strip()
        if not identifier:
            self._notify(self.owner.labels["spool_scan"], error=True)
            return
        labels = self.owner.labels
        action_key = "spool_stock_in" if receive else "spool_stock_out"
        dialog = self.Gtk.Dialog(title=labels[action_key], transient_for=self.window, modal=True)
        dialog.add_button(labels["history_close"], self.Gtk.ResponseType.CANCEL)
        dialog.add_button(labels[action_key], self.Gtk.ResponseType.ACCEPT)
        content = dialog.get_content_area()
        grid = self.Gtk.Grid()
        grid.set_column_spacing(12)
        grid.set_row_spacing(8)
        grid.set_margin_top(16)
        grid.set_margin_bottom(16)
        grid.set_margin_start(16)
        grid.set_margin_end(16)
        content.pack_start(grid, True, True, 0)
        amount_label = self.Gtk.Label(label=labels["spool_amount"], xalign=0)
        amount_entry = self.Gtk.Entry()
        reason_label = self.Gtk.Label(label=labels["spool_reason"], xalign=0)
        reason_entry = self.Gtk.Entry()
        grid.attach(amount_label, 0, 0, 1, 1)
        grid.attach(amount_entry, 1, 0, 1, 1)
        grid.attach(reason_label, 0, 1, 1, 1)
        grid.attach(reason_entry, 1, 1, 1, 1)
        dialog.show_all()
        response = dialog.run()
        amount = amount_entry.get_text().strip()
        reason = reason_entry.get_text().strip()
        dialog.destroy()
        if response != self.Gtk.ResponseType.ACCEPT:
            return

        def action() -> None:
            change_spool_stock(
                identifier,
                float(amount.replace(",", ".")),
                receive=receive,
                reason=reason,
                printer_key=self.owner.args.ip,
            )

        self._run_action(action)

    def _adjust_dialog(self, *_args: Any) -> None:
        identifier = self.id_entry.get_text().strip()
        if not identifier:
            self._notify(self.owner.labels["spool_scan"], error=True)
            return
        try:
            spool_id = find_spool(identifier)["id"]
            spool = next(
                item
                for item in list_spools(
                    records=self._records(),
                    printer_key=self.owner.args.ip,
                    low_threshold_grams=self.owner.args.spool_low_threshold_grams,
                )
                if item["id"] == spool_id
            )
        except ValueError as exc:
            self._notify(f"{self.owner.labels['spool_error']}: {exc}", error=True)
            return
        labels = self.owner.labels
        dialog = self.Gtk.Dialog(title=labels["spool_adjust"], transient_for=self.window, modal=True)
        dialog.add_button(labels["history_close"], self.Gtk.ResponseType.CANCEL)
        dialog.add_button(labels["spool_adjust"], self.Gtk.ResponseType.ACCEPT)
        content = dialog.get_content_area()
        grid = self.Gtk.Grid()
        grid.set_column_spacing(12)
        grid.set_row_spacing(8)
        grid.set_margin_top(16)
        grid.set_margin_bottom(16)
        grid.set_margin_start(16)
        grid.set_margin_end(16)
        content.pack_start(grid, True, True, 0)
        for row, (key, value) in enumerate(
            (
                ("spool_remaining", f"{float(spool.get('remaining_grams', 0)):.1f}"),
                ("spool_reason", ""),
            )
        ):
            label = self.Gtk.Label(label=labels[key], xalign=0)
            entry = self.Gtk.Entry()
            entry.set_text(value)
            entry.set_hexpand(True)
            grid.attach(label, 0, row, 1, 1)
            grid.attach(entry, 1, row, 1, 1)
            if row == 0:
                weight_entry = entry
            else:
                reason_entry = entry
        dialog.show_all()
        response = dialog.run()
        weight_text = weight_entry.get_text().strip()
        reason = reason_entry.get_text().strip()
        dialog.destroy()
        if response != self.Gtk.ResponseType.ACCEPT:
            return

        def action() -> None:
            adjust_spool_weight(
                identifier,
                float(weight_text.replace(",", ".")),
                reason=reason,
                printer_key=self.owner.args.ip,
            )

        self._run_action(action)

    def refresh(self) -> bool:
        if self.owner._closing or self.owner.spools_window is not self:
            return False
        for child in self.listbox.get_children():
            self.listbox.remove(child)
        spools = list_spools(
            records=self._records(),
            printer_key=self.owner.args.ip,
            low_threshold_grams=self.owner.args.spool_low_threshold_grams,
        )
        has_spools = bool(spools)
        if getattr(self, "_has_spools", None) != has_spools:
            self._has_spools = has_spools
            height = 640 if has_spools else 360
            self.window.set_default_size(780, height)
            self.window.resize(780, height)
        self.empty_state.set_no_show_all(has_spools)
        self.empty_state.set_visible(not has_spools)
        self.scrolled.set_no_show_all(not has_spools)
        self.scrolled.set_visible(has_spools)
        if not spools:
            self.empty_state.set_text(self.owner.labels["spool_empty_catalog"])
        for item in spools:
            row = self.Gtk.ListBoxRow()
            card = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
            card.get_style_context().add_class("kobra-panel")
            card.get_style_context().add_class("kobra-spool-card")
            details = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=6)
            details.set_hexpand(True)
            label = self.Gtk.Label(xalign=0, yalign=0)
            location = item.get("location") or {}
            if location.get("feeder") == "external":
                location_text = self.owner.labels["spool_location_external"]
                remaining_text = self.owner.labels["spool_manual"]
            elif location.get("unit") and location.get("slot"):
                location_text = self.owner.labels["spool_location_ace"].format(
                    unit=location["unit"], slot=location["slot"]
                )
                remaining_text = (
                    self.owner.labels["spool_estimated"]
                    if item.get("remaining_source") == "estimate"
                    else self.owner.labels["spool_last_saved"]
                    if item.get("remaining_source") == "last_saved"
                    else self.owner.labels["spool_manual"]
                )
            else:
                location_text = self.owner.labels["spool_location_unassigned"]
                remaining_text = self.owner.labels["spool_manual"]
            remaining = item.get("remaining_grams")
            try:
                remaining_value = float(remaining) if remaining is not None else None
            except (TypeError, ValueError):
                remaining_value = None
            remaining_display = (
                f"{remaining_value:.1f} g"
                if remaining_value is not None and math.isfinite(remaining_value)
                else self.owner.labels["spool_remaining_unknown"]
            )
            text = (
                f"{item['label_code']} · {item.get('material') or '—'} · {item.get('color') or '—'}\n"
                f"{remaining_display} · {remaining_text} · {location_text}"
            )
            full = item.get("full_filament_grams")
            try:
                full_value = float(full) if full is not None else None
            except (TypeError, ValueError):
                full_value = None
            valid_bar = (
                remaining_value is not None
                and math.isfinite(remaining_value)
                and full_value is not None
                and math.isfinite(full_value)
                and full_value > 0
                and remaining_value >= 0
            )
            if valid_bar:
                percentage = min(100.0, max(0.0, remaining_value / full_value * 100))
                state_key = (
                    "spool_empty_state"
                    if remaining_value <= 0
                    else "spool_low_state"
                    if (
                        self.owner.args.spool_low_threshold_grams > 0
                        and remaining_value <= self.owner.args.spool_low_threshold_grams
                    )
                    else None
                )
                if state_key:
                    text += f" · {self.owner.labels[state_key]}"
            if item.get("remaining_source") == "estimate":
                text += "\n" + self.owner.labels["spool_usage_coverage"].format(
                    known=item.get("known_usage_records", 0),
                    unknown=item.get("unknown_usage_records", 0),
                )
            if item.get("estimated_remaining_value") is not None:
                text += f"\n{self.owner.labels['spool_value_estimate']}: {item['estimated_remaining_value']} {item['value_currency']}"
            if item.get("estimated_consumption_cost") is not None:
                coverage = self.owner.labels["spool_consumption_coverage"].format(
                    known=item.get("history_known_usage_records", 0),
                    unknown=item.get("history_unknown_usage_records", 0),
                )
                text += (
                    f"\n{self.owner.labels['spool_consumption_cost']}: "
                    f"{item['estimated_consumption_cost']} {item['consumption_cost_currency']} ({coverage})"
                )
            label.set_text(text)
            label.set_line_wrap(True)
            label.set_hexpand(True)
            label.get_style_context().add_class("kobra-detail-text")
            details.pack_start(label, True, True, 0)
            if valid_bar:
                bar = self.Gtk.ProgressBar()
                bar.set_fraction(percentage / 100)
                bar.set_show_text(True)
                bar.set_text(f"{percentage:.0f}%")
                style = bar.get_style_context()
                style.add_class("kobra-spool-progress")
                if remaining_value <= 0:
                    style.add_class("kobra-spool-empty")
                elif state_key == "spool_low_state":
                    style.add_class("kobra-spool-low")
                details.pack_start(bar, False, False, 0)
            card.pack_start(details, True, True, 0)
            use_id = self.Gtk.Button(label="ID")
            use_id.get_style_context().add_class("kobra-link")
            use_id.connect("clicked", lambda _button, code=item["label_code"]: self.id_entry.set_text(code))
            card.pack_end(use_id, False, False, 0)
            row.add(card)
            self.listbox.add(row)
        self.listbox.show_all()
        if has_spools:
            self.scrolled.show_all()
        return True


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
    COMPACT_HEIGHT = 470
    CAMERA_HEIGHT = 780
    CAMERA_STALL_SECONDS = 3.0
    FEED_ACTIVITY_SECONDS = 10.0
    LIVE_THERMAL_TRACKS = (
        ("live_nozzle", 300.0, ((1, "ACCENT", False), (2, "ACCENT", True))),
        ("live_bed", 120.0, ((3, "AMBER", False), (4, "AMBER", True))),
    )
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
        launcher_progress: Any = _AUTO_LAUNCHER_PROGRESS,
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
        if not self._wayland_session and hasattr(self.window, "set_wmclass"):
            self.window.set_wmclass(self._icon_profile.wmclass_name, self._icon_profile.wmclass_class)
        self.window.set_title(f"Anycubic OSD · {args.ip}" if getattr(args, "multi_printer", False) else "Anycubic OSD")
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
        self._stop_event = threading.Event()
        self._monitor: Monitor | CloudMonitor | None = None
        self._monitor_thread: threading.Thread | None = None
        self._camera_thread: threading.Thread | None = None
        self.camera: CameraStream | None = None
        self._workers: WorkerController | None = None
        self.settings_window: Any = None
        self.details_window: Any = None
        self.history_window: Any = None
        self.spools_window: Any = None
        self._closing = False
        self._window_position_tracking = False
        self._window_position_save_source: int | None = None
        self._pending_window_position: tuple[int, int] | None = None
        self._updates: queue.Queue[Snapshot] = queue.Queue(maxsize=1)
        self._history_updates: queue.SimpleQueue[PrintRecord] = queue.SimpleQueue()
        self._notification_updates: queue.SimpleQueue[tuple[str, str, str]] = queue.SimpleQueue()
        self._low_spool_notified: set[str] = set()
        self._last_low_spool_check_at: float | None = None
        self._maintenance_notified: set[str] = set()
        self._last_maintenance_check_at: float | None = None
        self._drying_reminder_notified: set[str] = set()
        self._last_drying_reminder_check_at: float | None = None
        self._desktop_notifier = DesktopNotifier()
        self._history_lock = threading.Lock()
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
        self._live_samples: deque[
            tuple[float, float | None, float | None, float | None, float | None, float | None]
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
        self.history_tracker = PrintHistoryTracker(
            assignment_provider=lambda: spool_assignment_snapshot(printer_key=self.args.ip)
        )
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
        self.GLib.timeout_add(700, self._enable_window_position_tracking)
        self._update_accessible_summary()
        self._position_accessible_controls()
        self.area.grab_focus()
        self._install_timers()
        self._start_workers()
        self._check_low_spool_notifications(force=True)
        type(self)._instances += 1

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

    def _tick_draw(self) -> bool:
        if self._closing:
            return False
        self._sync_taskbar_progress()
        self._sync_display_size()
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
            if time.monotonic() - self._last_snapshot_at <= stale_after:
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
            ("controls", self.labels["controls_hint"], self.G.CONTROLS_HIT, self.open_controls),
            ("history", self.labels["history_hint"], self.G.HISTORY_HIT, self.open_history),
            ("settings", self.labels["settings_hint"], self.G.SETTINGS_HIT, self.open_settings),
            ("details", self.labels["details_hint"], self.G.STATUS, self.open_details),
            ("close", self.labels["close_hint"], self.G.CLOSE_HIT, lambda *_args: self.close()),
        )
        for key, label, rect, callback in controls:
            self._add_accessible_control(key, label, rect, callback)
        camera_rect = GridRect(self.G.CONTENT_X, self.G.CAMERA_HINT_Y, 200, 20)
        self._camera_accessible_button = self._add_accessible_control(
            "camera", self.labels["camera_hide"], camera_rect, lambda *_args: self._toggle_camera_visibility()
        )
        self._accessible_focus_order = [
            self._accessible_controls[key] for key in ("controls", "history", "settings", "details", "close", "camera")
        ]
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
        _ace, _panel, _camera, camera_hint_y, _height = self._display_layout()
        self.accessible_layer.set_size_request(self.WIDTH, self._area_height)
        for key, rect in (
            ("controls", self.G.CONTROLS_HIT),
            ("history", self.G.HISTORY_HIT),
            ("settings", self.G.SETTINGS_HIT),
            ("details", self.G.STATUS),
            ("close", self.G.CLOSE_HIT),
            ("camera", GridRect(self.G.CONTENT_X, camera_hint_y, 200, 20)),
        ):
            button = self._accessible_controls[key]
            button.set_size_request(rect.width, rect.height)
            self.accessible_layer.move(button, rect.x, rect.y)

    def _update_accessible_controls(self) -> None:
        for key, label_key in (
            ("controls", "controls_hint"),
            ("history", "history_hint"),
            ("settings", "settings_hint"),
            ("details", "details_hint"),
            ("close", "close_hint"),
        ):
            button = self._accessible_controls[key]
            label = self.labels[label_key]
            button.set_tooltip_text(label)
            button.get_accessible().set_name(label)
        camera_label = self.labels["camera_hide" if self._camera_visible else "camera_show"]
        self._camera_accessible_button.set_tooltip_text(camera_label)
        self._camera_accessible_button.get_accessible().set_name(camera_label)
        camera_visible = bool(self.args.camera)
        self._camera_accessible_button.set_no_show_all(not camera_visible)
        self._camera_accessible_button.set_visible(camera_visible)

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
        pause_reason = self._pause_reason(self.snapshot)
        if pause_reason:
            parts.append(pause_reason)
        if self._critical_telemetry_stale():
            parts.append(self.labels["telemetry_partial_stale"])
        if self._camera_stream_stalled():
            parts.append(self.labels["camera_stalled"])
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
            if slot is not None:
                unit = self.labels["ace_pro_unit"].format(unit=index)
                parts.append(f"{unit}: {self.labels['ace_path_slot'].format(slot=slot + 1)}")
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
        if (unit_count or path_available) and self._feed_activity():
            ace_height += 20
        ace = GridRect(self.G.ACE.x, self.G.ACE.y, self.G.ACE.width, ace_height)
        hint_y = max(self.G.CAMERA_HINT_Y, ace.bottom + self.G.CAMERA_SECTION_GAP)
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
            panel_bottom = max(self.G.PANEL.bottom, ace.bottom + self.G.CARD_GAP)
            height = max(self.COMPACT_HEIGHT, panel_bottom + self.G.OUTER)
        panel = GridRect(
            self.G.PANEL.x,
            self.G.PANEL.y,
            self.G.PANEL.width,
            height - self.G.OUTER * 2,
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

    def _start_workers(self) -> None:
        self._camera_frame_times.clear()
        self._camera_resolution = None
        self._camera_pixbuf = None
        camera_ready = threading.Event()
        while True:
            try:
                self._camera_frames.get_nowait()
            except queue.Empty:
                break

        def monitor_factory(stop_event: threading.Event, publish: Callable[[Snapshot], None]) -> Monitor | CloudMonitor:
            if self.args.mode == "cloud":
                monitor = CloudMonitor(
                    token=self.args.cloud_token,
                    auth_mode=self.args.cloud_auth_mode,
                    region=self.args.cloud_region,
                    printer_id=self.args.cloud_printer_id,
                    printer_name=self.args.cloud_printer_name,
                    poll=self.args.poll,
                    publish=publish,
                    stop_event=stop_event,
                )
            else:
                monitor = Monitor(
                    self.args.ip,
                    self.args.poll,
                    publish,
                    stop_event,
                    start_camera=bool(self.args.camera),
                    camera_ready=camera_ready,
                )
            self._monitor = monitor
            return monitor

        def camera_factory(stop_event: threading.Event, publish: Callable[[bytes], None]) -> CameraStream:
            url = getattr(self.args, "camera_url", "") or f"http://{self.args.ip}:18088/flv"
            return CameraStream(
                url,
                publish,
                stop_event,
                getattr(self.args, "camera_quality", "high"),
                ready_event=camera_ready,
            )

        self._workers = WorkerController(
            self.args,
            monitor_factory,
            camera_factory,
            self.update,
            self.update_camera,
            lambda error: Snapshot(status="Нет связи", error=error),
        )
        self._workers.start()
        self.camera = self._workers.camera

    def _stop_workers(self) -> None:
        if self._workers is not None:
            self._workers.stop()
            self._workers = None
        self.camera = None

    def update(self, snapshot: Snapshot) -> None:
        event = snapshot.last_event
        with self._history_lock:
            completed_print = self.history_tracker.observe(snapshot, usage_source=self.args.mode)
            connected = bool(snapshot.connected)
            previous_connection_state = getattr(self, "_notification_connection_state", None)
            self._notification_connection_state = connected
            notifications_enabled = bool(getattr(self.args, "notifications", False))
            if connected:
                if previous_connection_state is not None and not previous_connection_state:
                    phase = "connection_restored" if self._notification_ever_connected else "connected"
                    if notifications_enabled:
                        self._notification_updates.put((phase, self.labels[f"notification_{phase}_body"], ""))
                self._notification_ever_connected = True
            elif previous_connection_state:
                if notifications_enabled:
                    self._notification_updates.put(
                        (
                            "connection_lost",
                            self.labels["notification_connection_lost_body"],
                            "",
                        )
                    )
            if notifications_enabled and event is not None and event.kind in {"print", "project"} and event.meaningful:
                signature = (
                    snapshot.task_id if snapshot.task_id != "—" else snapshot.job,
                    event.phase or event.job_state.lower(),
                )
                phase = event.phase or event.job_state.lower()
                if signature != self._last_notified_event and phase in {
                    "printing",
                    "paused",
                    "finished",
                    "cancelled",
                    "failed",
                }:
                    previous_phase = self._last_notified_event[1] if self._last_notified_event else ""
                    self._last_notified_event = signature
                    notification_phase = "resumed" if phase == "printing" and previous_phase == "paused" else phase
                    self._notification_updates.put(
                        (notification_phase, snapshot.job, event.message or snapshot.error_message)
                    )
        if completed_print is not None:
            self._history_updates.put(completed_print)
        put_latest(self._updates, snapshot)

    def update_camera(self, frame: bytes) -> None:
        try:
            self._camera_frames.put_nowait(frame)
        except queue.Full:
            if self._workers is not None:
                self._workers.metrics.record_camera_drop()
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
                completed_print = self._history_updates.get_nowait()
            except queue.Empty:
                break
            try:
                self.history_store.add(completed_print)
                history_changed = True
            except OSError as exc:
                LOGGER.warning("Cannot save print history: %s", exc)
                continue
            try:
                observe_print(completed_print, printer_key=self.args.ip)
            except (OSError, ValueError, TypeError) as exc:
                LOGGER.warning("Cannot update maintenance counters: %s", type(exc).__name__)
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
            self._set_printer_icon(latest)
            self._sync_display_size()
            self._update_accessible_summary()
            sample_time = time.monotonic()
            if self._last_live_sample_at is None or sample_time - self._last_live_sample_at >= 10:
                self._live_samples.append(
                    (
                        sample_time,
                        self._chart_number(latest.nozzle),
                        self._chart_number(latest.nozzle_target),
                        self._chart_number(latest.bed),
                        self._chart_number(latest.bed_target),
                        progress_value(latest.progress),
                    )
                )
                self._last_live_sample_at = sample_time
            model_name = printer_display_name(latest, "")
            title = f"Anycubic OSD · {model_name}" if model_name else "Anycubic OSD"
            if getattr(self.args, "multi_printer", False):
                title += f" · {self.args.ip}"
            self.window.set_title(title)
            if latest.connected and (
                latest.job != "—"
                or latest.nozzle != "—"
                or latest.bed != "—"
                or latest.ace_boxes
                or progress_value(latest.progress) is not None
            ):
                self._last_snapshot_at = time.monotonic()
            self._sync_taskbar_progress()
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
                    self._camera_frame_times.append(time.monotonic())
            except Exception as exc:
                if self._workers is not None:
                    self._workers.metrics.record_camera_error()
                LOGGER.debug("Cannot decode camera frame: %s", exc)
        badge_refresh_time = time.monotonic()
        if (
            self.args.camera
            and self._camera_resolution is not None
            and badge_refresh_time - self._last_camera_badge_refresh >= 0.5
        ):
            changed = True
            self._last_camera_badge_refresh = badge_refresh_time
        if changed:
            self.area.queue_draw()
        return not self._closing

    def _keep_on_top(self) -> bool:
        if self._closing:
            return False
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
        self._desktop_notifier.notify(title, body, urgent=phase == "failed")

    def _check_low_spool_notifications(self, *, force: bool = False) -> None:
        if self._closing or not getattr(self.args, "notifications", False):
            self._low_spool_notified.clear()
            return
        checked_at = time.monotonic()
        if not force and self._last_low_spool_check_at is not None and checked_at - self._last_low_spool_check_at < 30:
            return
        self._last_low_spool_check_at = checked_at
        threshold = float(getattr(self.args, "spool_low_threshold_grams", 50.0))
        if threshold <= 0:
            self._low_spool_notified.clear()
            return
        try:
            spools = list_spools(
                records=self.history_store.records,
                printer_key=self.args.ip,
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
        already_notified = self._low_spool_notified & low_spool_ids
        for spool in spools:
            spool_id = str(spool.get("id") or "")
            if not spool_id or spool.get("remaining_source") != "estimate" or not spool.get("low"):
                continue
            if spool_id in already_notified:
                continue
            title = self.labels["notification_spool_low"]
            name = spool.get("label_code") or spool.get("material") or self.labels["spool_title"]
            body = self.labels["notification_spool_low_body"].format(
                spool=name,
                grams=float(spool.get("remaining_grams", 0)),
            )
            try:
                self._desktop_notifier.notify(title, body, urgent=False)
                already_notified.add(spool_id)
            except Exception as exc:
                LOGGER.debug("Cannot send low spool notification: %s", type(exc).__name__)
        self._low_spool_notified = already_notified

    def _check_maintenance_notifications(self, *, force: bool = False) -> None:
        if self._closing or not getattr(self.args, "notifications", False):
            self._maintenance_notified.clear()
            return
        checked_at = time.monotonic()
        if (
            not force
            and self._last_maintenance_check_at is not None
            and checked_at - self._last_maintenance_check_at < 30
        ):
            return
        self._last_maintenance_check_at = checked_at
        try:
            schedules = maintenance_status(printer_key=self.args.ip)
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
        checked_at = time.monotonic()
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
        window_start = time.monotonic() - 40 * 60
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
        progress = self.labels["live_progress_summary"].format(
            current=f"{progress_values[-1]:g}%" if progress_values else missing,
            range=f"{min(progress_values):g}–{max(progress_values):g}%" if progress_values else missing,
        )
        return "\n".join(temperature_rows), progress

    def _draw_live_chart(self, area: Any, cr: Any, kind: str) -> bool:
        width, height = area.get_allocated_width(), area.get_allocated_height()
        cr.set_source_rgba(*self._hex_rgba(self.PANEL))
        cr.rectangle(0, 0, width, height)
        cr.fill()
        samples = tuple(self._live_samples)
        window_seconds = 40 * 60
        now = time.monotonic()
        window_start = now - window_seconds
        samples = tuple(sample for sample in samples if sample[0] >= window_start)

        def draw_label(text: str, x: float, y: float, *, size: int = 8, color: str | None = None) -> None:
            layout = area.create_pango_layout(text)
            layout.set_font_description(self.Pango.FontDescription(f"Sans {size}"))
            self._set_source(cr, color or self.TEXT)
            cr.move_to(x, y)
            self.PangoCairo.show_layout(cr, layout)

        def draw_time_labels(left: float, right: float, y: float) -> None:
            draw_label(self.labels["live_chart_start"], left, y, size=8, color=self.MUTED)
            now_layout = area.create_pango_layout(self.labels["live_chart_now"])
            now_layout.set_font_description(self.Pango.FontDescription("Sans 8"))
            text_width, _ = now_layout.get_pixel_size()
            self._set_source(cr, self.MUTED)
            cr.move_to(right - text_width, y)
            self.PangoCairo.show_layout(cr, now_layout)

        def draw_series(column: int, color: str, dashed: bool, top: float, bottom: float, maximum: float) -> None:
            cr.new_path()
            cr.set_dash((3, 3) if dashed else ())
            self._set_source(cr, color)
            cr.set_line_width(1.5 if not dashed else 1)
            started = False
            for sample in samples:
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
            draw_label(self.labels["live_thermal"], 8, 4, size=8)
            left, right = 54, max(60, width - 10)
            track_top, track_bottom, track_gap = 22, height - 21, 6
            track_height = (track_bottom - track_top - track_gap) / len(self.LIVE_THERMAL_TRACKS)
            value_columns = tuple(lines[0][0] for _label, _maximum, lines in self.LIVE_THERMAL_TRACKS)
            observed = sum(any(sample[column] is not None for column in value_columns) for sample in samples)
            for index, (label_key, maximum, lines) in enumerate(self.LIVE_THERMAL_TRACKS):
                row_top = track_top + index * (track_height + track_gap)
                plot_top, plot_bottom = row_top + 12, row_top + track_height - 3
                draw_label(self.labels[label_key], 5, row_top, size=8)
                draw_label(f"{maximum:g}", 5, row_top + 12, size=8, color=self.MUTED)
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
            left, right, top, bottom = 40, max(45, width - 10), 25, height - 20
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
    ) -> None:
        self._rounded_path(cr, x, y, width, height, radius)
        self._set_source(cr, color)
        cr.set_line_width(line_width)
        cr.stroke()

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
            layout.set_ellipsize(self.Pango.EllipsizeMode.END)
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
            self._text(cr, text, label_x, label_y, 22, self.PROGRESS_TEXT, bold=True, anchor="center")
            cr.restore()

        track_x = bar.x + max(0, min(progress_width, bar.width))
        track_width = max(0, bar.x + bar.width - track_x)
        if track_width > 0:
            cr.save()
            cr.rectangle(track_x, bar.y, track_width, bar.height)
            cr.clip()
            self._text(cr, text, label_x, label_y, 22, self.TEXT, bold=True, anchor="center")
            cr.restore()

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
        if "печать" in lowered or "онлайн" in lowered or "готов" in lowered:
            return self.GREEN
        if "пауз" in lowered or "занят" in lowered:
            return self.AMBER
        if "связ" in lowered or "нет" in lowered or "офлайн" in lowered or "ошиб" in lowered or "отмен" in lowered:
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
        now = time.monotonic()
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
        current_time = time.monotonic() if now is None else now
        return any(kind in received and current_time - received[kind] > stale_limit for kind in critical_kinds)

    def _feed_activity(self) -> str:
        event = self.snapshot.last_event
        if event is None or event.received_at <= 0 or time.monotonic() - event.received_at > self.FEED_ACTIVITY_SECONDS:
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
        }
        has_feed_signal = (
            event.filament_step or bool(event.feed_source) or event.feed_slot is not None or event.phase in phases
        )
        if event.kind not in {"print", "multiColorBox", "extfilbox"} or not has_feed_signal:
            return ""
        if source and source not in known_sources:
            return ""

        phase = self._display_phase(event.phase) if event.phase in phases else self.labels["event_filament_feed"]
        parts = [phase]
        unit = event.feed_unit if event.feed_unit is not None else event.feed_box
        if source in {"ace", "multi_color_box", "multicolorbox"}:
            parts.append(f"ACE {unit}" if unit is not None else self.labels["event_source_ace"])
        elif source in {"external", "extfilbox", "external_filament"}:
            parts.append(self.labels["event_source_external"])
        elif unit is not None:
            parts.append(f"{self.labels['event_unit']} {unit}")
        if event.feed_slot is not None:
            parts.append(f"{self.labels['event_slot']} {event.feed_slot}")
        return " · ".join(parts)

    def _camera_stream_stalled(self, now: float | None = None) -> bool:
        if not self.args.camera or not self._camera_frame_times:
            return False
        current_time = time.monotonic() if now is None else now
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
        ace, panel, camera, camera_hint_y, height = self._display_layout()
        cr.save()
        # cairo.OPERATOR_CLEAR is 0; use it directly because PyCairo is optional
        # in the application venv even though GTK exposes Cairo contexts.
        cr.set_operator(0)
        cr.paint()
        cr.restore()
        self._rounded_box(cr, panel.x, panel.y, panel.width, panel.height, self.PANEL, self.BORDER, self.PANEL_RADIUS)
        self._draw_printer_icon(cr, 30, self.G.HEADER_CENTER_Y)
        self._text(
            cr,
            printer_display_name(self.snapshot, "Kobra S1"),
            self.G.HEADER_BRAND_X,
            23,
            12,
            self.TEXT,
            bold=True,
            width=205,
        )
        self._draw_history_icon(cr, 306, self.G.HEADER_CENTER_Y)
        self._draw_controls_icon(cr, 262, self.G.HEADER_CENTER_Y)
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
        self._text(cr, status_text, *self.G.STATUS_CENTER, 9, status_color, bold=True, anchor="center")
        job_title, job_hint = self._job_header(snapshot)
        self._text(cr, job_title, *self.G.JOB, 14, self.TEXT, bold=True, width=450)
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
            self._text(
                cr,
                progress_text,
                *self.G.PROGRESS_LABEL_CENTER,
                18,
                self.MUTED,
                anchor="center",
            )

        metric_cards = (
            (self.G.METRIC_CARDS[0], self.labels["remaining"], self._display_duration(snapshot.remaining)),
            (self.G.METRIC_CARDS[1], self.labels["layers"], snapshot.layers),
            (self.G.METRIC_CARDS[2], self.labels["nozzle_label"], temp_pair(snapshot.nozzle, snapshot.nozzle_target)),
            (self.G.METRIC_CARDS[3], self.labels["bed_label"], temp_pair(snapshot.bed, snapshot.bed_target)),
        )
        for rect, label, value in metric_cards:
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
            self._text(
                cr,
                value,
                rect.x + self.G.CARD_TEXT_INSET_X,
                rect.y + self.G.CARD_VALUE_TOP,
                14,
                self.TEXT,
                bold=True,
                width=rect.width - self.G.CARD_TEXT_INSET_X * 2,
            )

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
                14,
                self.TEXT,
                bold=True,
                width=rect.width - self.G.CARD_TEXT_INSET_X * 2,
            )
        speed_card = self.G.BOTTOM_CARDS[2]
        self._draw_speed_icon(cr, speed_card.right - 15, speed_card.y + 27)
        path = snapshot.filament_path
        path_available = bool(getattr(path, "available", False))
        ace_units: list[
            tuple[
                str,
                list[tuple[int, tuple[int, int, int] | None, tuple[tuple[int, int, int], ...], bool, str]],
                str,
            ]
        ] = []
        if snapshot.ace_details:
            for unit_number, box in enumerate(snapshot.ace_details[: self.G.ACE_MAX_UNITS], start=1):
                loaded_slot = getattr(box, "loaded_slot", None)
                raw_slots = list(getattr(box, "slots", ()) or ())[:4]
                slots: list[tuple[int, tuple[int, int, int] | None, tuple[tuple[int, int, int], ...], bool, str]] = []
                for slot_number, slot in enumerate(raw_slots, start=1):
                    # Slot-level `loaded` can be true for multiple spools;
                    # only the ACE box's loaded_slot identifies the selection.
                    loaded = slot_number - 1 == loaded_slot
                    present = getattr(slot, "present", None)
                    color = getattr(slot, "color", None)
                    color_group = tuple(getattr(slot, "color_group", ()) or ())
                    material = str(getattr(slot, "material", "—") or "—").strip()
                    has_data = color is not None or bool(color_group) or material not in ("", "—", "-")
                    if present is False and not loaded:
                        continue
                    if present is None and not has_data and not loaded:
                        continue
                    slots.append(
                        (
                            slot_number,
                            color,
                            color_group,
                            loaded,
                            material if material not in ("", "—", "-") else "",
                        )
                    )
                all_absent = bool(raw_slots) and all(getattr(slot, "present", None) is False for slot in raw_slots)
                empty_label = self.labels["ace_no_spools"] if all_absent else self.labels["ace_slots_unavailable"]
                ace_units.append((self.labels["ace_pro_unit"].format(unit=unit_number), slots, empty_label))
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
                    )
                    for slot_number, color in enumerate(colors[:4], start=1)
                    if color is not None or slot_number - 1 == loaded_slot
                ]
                ace_units.append(
                    (
                        self.labels["ace_pro_unit"].format(unit=unit_number),
                        slots,
                        self.labels["ace_slots_unavailable"],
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
            for unit_index, (unit_title, slots, empty_label) in enumerate(ace_units):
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
                    width=unit_width - self.G.CARD_TEXT_INSET_X * 2,
                )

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

                for slot_number, color, color_group, loaded, material in slots:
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
        if feed_activity and (ace_units or path_available):
            self._text(
                cr,
                feed_activity,
                ace.x + self.G.CARD_TEXT_INSET_X,
                ace.bottom - 17,
                8,
                self.ACCENT_LABEL,
                bold=True,
                width=ace.width - self.G.CARD_TEXT_INSET_X * 2,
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
        now = time.monotonic()
        recent = [sample for sample in self._camera_frame_times if now - sample <= 1.5]
        if len(recent) < 2 or recent[-1] <= recent[0]:
            return None
        return round((len(recent) - 1) / (recent[-1] - recent[0]))

    def _camera_diagnostics_text(self) -> str:
        if not self.args.camera:
            return ""
        metrics = self._workers.metrics.snapshot() if self._workers is not None else None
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
            age = max(0, int(time.monotonic() - self._camera_frame_times[-1]))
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
        if self.G.CONTROLS_HIT.contains(event.x, event.y):
            self.open_controls()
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
            or self.G.CONTROLS_HIT.contains(event.x, event.y)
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
            else "controls_hint"
            if self.G.CONTROLS_HIT.contains(event.x, event.y)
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
        Gtk = self.Gtk
        dialog = Gtk.Dialog(title=self.labels["controls_title"], transient_for=self.window, flags=0)
        dialog.set_name("kobra-controls")
        dialog.get_style_context().add_class("kobra-window")
        dialog.set_default_size(540, -1)
        close_button = dialog.add_button(self.labels["control_close"], Gtk.ResponseType.CLOSE)
        close_button.get_style_context().add_class("kobra-secondary")
        body = dialog.get_content_area()
        body.set_border_width(20)
        body.set_spacing(10)
        title = Gtk.Label(label=self.labels["controls_title"], xalign=0)
        title.get_style_context().add_class("kobra-title")
        body.pack_start(title, False, False, 2)
        status = Gtk.Label(label=self.labels["controls_ready"], xalign=0)
        status.get_style_context().add_class("kobra-muted")
        body.pack_start(status, False, False, 8)

        client = getattr(self._monitor, "_client", None) if self._monitor else None
        if self.args.mode == "cloud":
            connected = bool(
                self._monitor is not None
                and getattr(self._monitor, "controls_available", False)
                and self.snapshot.connected
            )
        else:
            connected = bool(client is not None and client.is_connected)
        status.set_text(self.labels["controls_ready"] if connected else self.labels["control_unavailable"])
        printing = self.snapshot.status in ("Печать", "Занят")
        paused = self.snapshot.status == "Пауза"
        controls: list[tuple[str, str, bool, bool]] = [
            ("control_pause", "pause", connected and printing, False),
            ("control_resume", "resume", connected and paused, False),
            ("control_stop", "stop", connected and (printing or paused or self.snapshot.status == "Занят"), True),
        ]
        ace_target = next(
            (
                (box.box_id, box.loaded_slot)
                for box in self.snapshot.ace_details
                if box.box_id is not None and box.loaded_slot is not None
            ),
            None,
        )
        controls.append(("control_finish_ace", "ace_finish", connected and ace_target is not None, True))
        controls.extend(
            (("control_light_on", "light_on", connected, False), ("control_light_off", "light_off", connected, False))
        )
        for label_key, command, enabled, confirm in controls:
            button = Gtk.Button(label=self.labels[label_key])
            button.get_style_context().add_class(
                "kobra-danger" if command == "stop" else "kobra-warning" if confirm else "kobra-secondary"
            )
            button.set_sensitive(enabled)
            button.set_hexpand(True)
            options = (
                {"box_id": ace_target[0], "slot_index": ace_target[1]} if command == "ace_finish" and ace_target else {}
            )
            button.connect("clicked", self._dispatch_printer_command, command, dialog, status, confirm, options)
            body.pack_start(button, False, False, 0)

        control_grid = Gtk.Grid()
        control_grid.set_column_spacing(0)
        control_grid.set_row_spacing(self.G.FORM_ROW_GAP)
        body.pack_start(control_grid, False, False, 0)

        def target_value(value: str) -> float:
            try:
                return float(value.removesuffix("°C").strip())
            except ValueError:
                return 0

        for row_index, (action, label_key, current, upper) in enumerate(
            (
                ("set_nozzle_temp", "control_nozzle_target", self.snapshot.nozzle_target, 300),
                ("set_bed_temp", "control_bed_target", self.snapshot.bed_target, 110),
            )
        ):
            target_label = Gtk.Label(label=self.labels[label_key], xalign=0)
            target_label.get_style_context().add_class("kobra-form-label")
            target_label.set_halign(Gtk.Align.START)
            target_label.set_margin_end(self.G.FORM_COLUMN_GAP)
            control_grid.attach(target_label, 0, row_index, 1, 1)
            value = Gtk.SpinButton.new_with_range(0, upper, 1)
            value.set_numeric(True)
            value.get_style_context().add_class("kobra-entry")
            value.set_value(min(upper, max(0, target_value(current))))
            value.set_digits(0)
            value.set_margin_end(self.G.FORM_COLUMN_GAP)
            control_grid.attach(value, 1, row_index, 1, 1)
            unit = Gtk.Label(label="°C")
            unit.get_style_context().add_class("kobra-muted")
            unit.set_margin_end(self.G.FORM_COLUMN_GAP)
            control_grid.attach(unit, 2, row_index, 1, 1)
            apply = Gtk.Button(label=self.labels["control_apply"])
            apply.get_style_context().add_class("kobra-warning")
            apply.set_sensitive(connected)
            apply.connect("clicked", self._dispatch_printer_command, action, dialog, status, True, value)
            control_grid.attach(apply, 3, row_index, 1, 1)

        speed_row_index = 2
        speed_label = Gtk.Label(label=self.labels["control_speed_mode"], xalign=0)
        speed_label.get_style_context().add_class("kobra-form-label")
        speed_label.set_halign(Gtk.Align.START)
        speed_label.set_margin_end(self.G.FORM_COLUMN_GAP)
        control_grid.attach(speed_label, 0, speed_row_index, 1, 1)
        speed = Gtk.ComboBoxText()
        speed.get_style_context().add_class("kobra-combo")
        for mode, key in ((1, "silent"), (2, "standard"), (3, "sport")):
            speed.append(str(mode), self.labels[key])
        speed.set_active_id(str(self.snapshot.speed_mode_raw or 2))
        speed.set_margin_end(self.G.FORM_COLUMN_GAP)
        control_grid.attach(speed, 1, speed_row_index, 2, 1)
        apply_speed = Gtk.Button(label=self.labels["control_apply"])
        apply_speed.get_style_context().add_class("kobra-primary")

        def speed_available() -> bool:
            if self.args.mode != "cloud":
                return True
            selected = int(speed.get_active_id() or 0)
            return bool(self._monitor and self._monitor.supports_speed_mode(selected))

        apply_speed.set_sensitive(
            connected and printing and self.snapshot.task_id not in {"", "—"} and speed_available()
        )
        speed.connect(
            "changed",
            lambda combo: apply_speed.set_sensitive(
                connected and printing and self.snapshot.task_id not in {"", "—"} and speed_available()
            ),
        )
        apply_speed.connect("clicked", self._dispatch_printer_command, "set_speed_mode", dialog, status, False, speed)
        control_grid.attach(apply_speed, 3, speed_row_index, 1, 1)
        dialog.connect("response", lambda *_args: dialog.destroy())
        dialog.show_all()

    def _dispatch_printer_command(
        self, _button: Any, action: str, dialog: Any, status: Any, confirm: bool, value: Any
    ) -> None:
        if confirm:
            label = {
                "stop": "control_confirm_stop",
                "ace_finish": "control_confirm_finish",
                "set_nozzle_temp": "control_confirm_temperature",
                "set_bed_temp": "control_confirm_temperature",
            }[action]
            question = self.Gtk.MessageDialog(
                transient_for=dialog,
                modal=True,
                message_type=self.Gtk.MessageType.WARNING,
                buttons=self.Gtk.ButtonsType.CANCEL,
                text=self.labels[label],
            )
            button_label = {
                "stop": "control_stop",
                "ace_finish": "control_finish_ace",
                "set_nozzle_temp": "control_apply",
                "set_bed_temp": "control_apply",
            }[action]
            question.add_button(self.labels[button_label], self.Gtk.ResponseType.ACCEPT)
            accepted = question.run() == self.Gtk.ResponseType.ACCEPT
            question.destroy()
            if not accepted:
                return
        try:
            if self._monitor is None:
                raise RuntimeError(self.labels["control_unavailable"])
            if action == "ace_finish":
                options = value or {}
            elif action in {"set_nozzle_temp", "set_bed_temp"}:
                options = {"target_temp": value.get_value_as_int()}
            elif action == "set_speed_mode":
                options = {"speed_mode": int(value.get_active_id())}
            else:
                options = {}
            future = self._monitor.command(action, **options)
        except Exception as exc:
            status.set_text(f"{self.labels['control_error']}: {exc}")
            return

        def poll() -> bool:
            if not future.done():
                return True
            try:
                future.result()
                status.set_text(self.labels["control_sent"])
            except Exception as exc:
                status.set_text(f"{self.labels['control_error']}: {exc}")
            return False

        self.GLib.timeout_add(100, poll)

    def _show_control_notice(self, message: str) -> None:
        dialog = self.Gtk.MessageDialog(
            transient_for=self.window,
            modal=True,
            message_type=self.Gtk.MessageType.INFO,
            buttons=self.Gtk.ButtonsType.OK,
            text=message,
        )
        dialog.run()
        dialog.destroy()

    def open_spools(self, *_args: Any) -> None:
        if self.spools_window is not None:
            self.spools_window.present()
            return
        GtkSpoolCatalog(self)

    def apply_settings(self, values: dict[str, Any]) -> None:
        self._stop_workers()
        for key, value in values.items():
            setattr(self.args, key, value)
        self.language = self.args.language
        self.labels = UI_TEXT[self.language]
        self._update_accessible_controls()
        self._update_accessible_summary()
        logging.getLogger().setLevel(getattr(logging, self.args.log_level))
        save_settings({key: getattr(self.args, key, None) for key in CONFIG_KEYS})
        self.history_store.set_retention(self.args.history_retention_days)
        self.window.set_property("opacity", self.args.opacity)
        self._area_height = -1
        self._sync_display_size()
        if self.args.fullscreen:
            self.window.fullscreen()
        else:
            self.window.unfullscreen()
            self._apply_window_geometry()
        self._last_snapshot_at = None
        self._start_workers()
        self._check_low_spool_notifications(force=True)
        self.area.queue_draw()

    def close(self) -> None:
        if self._closing:
            return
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
        if self.spools_window is not None:
            self.spools_window.destroy()
            self.spools_window = None
        self._stop_workers()
        self._desktop_theme.close()
        self.window.destroy()
        type(self)._instances = max(0, type(self)._instances - 1)
        main_level = getattr(self.Gtk, "main_level", lambda: 0)
        if main_level() > 0 and type(self)._instances == 0:
            self.Gtk.main_quit()


def build_parser(stored: dict[str, Any] | None = None) -> argparse.ArgumentParser:
    """Build the CLI parser with environment and saved-profile defaults."""
    if stored is None:
        stored = load_settings()

    def default(key: str, fallback: Any) -> Any:
        return setting_default(key, stored) if key in CONFIG_KEYS else fallback

    def low_spool_threshold(value: str) -> float:
        try:
            return coerce_setting("spool_low_threshold_grams", value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    history_actions = parser.add_mutually_exclusive_group()
    history_actions.add_argument(
        "--export-history",
        nargs="?",
        const="-",
        metavar="CSV",
        help="экспортировать локальную историю в CSV; без CSV выводить в stdout",
    )
    history_actions.add_argument(
        "--history-summary", action="store_true", help="вывести JSON-сводку локальной истории и завершить работу"
    )
    history_actions.add_argument(
        "--import-material-usage",
        metavar="CSV",
        help="импортировать отдельные measured/reported per-material usage записи из CSV",
    )
    parser.add_argument(
        "--history-summary-format",
        choices=("json", "csv"),
        default="json",
        help="формат сводки истории (по умолчанию: json)",
    )
    parser.add_argument("--history-since", metavar="DATE", help="включить записи начиная с даты YYYY-MM-DD")
    parser.add_argument("--history-until", metavar="DATE", help="включить записи до даты YYYY-MM-DD включительно")
    parser.add_argument(
        "--history-outcome", choices=("completed", "cancelled", "failed"), help="фильтр результата печати"
    )
    parser.add_argument("--history-material", metavar="NAME", help="фильтр по точному названию материала")
    parser.add_argument("--history-printer", metavar="MODEL", help="фильтр по записанной модели принтера")
    parser.add_argument("--history-job", metavar="TEXT", help="фильтр по части имени задания")
    history_actions.add_argument(
        "--list-files", action="store_true", help="получить read-only список файлов локального хранилища принтера"
    )
    history_actions.add_argument(
        "--list-cloud-files", action="store_true", help="показать read-only список Cloud-файлов и slicer metadata"
    )
    history_actions.add_argument(
        "--sync-cloud-history", action="store_true", help="импортировать завершённые Cloud-задания в локальную историю"
    )
    parser.add_argument("--files-search", metavar="TEXT", help="фильтр имени для --list-files")
    parser.add_argument("--files-sort", choices=("name", "size", "time", "plate"), help="сортировка списка файлов")
    parser.add_argument("--files-descending", action="store_true", help="сортировать список файлов по убыванию")
    history_actions.add_argument(
        "--extract-preview", metavar="3MF", help="извлечь PNG-превью из локального sliced .3mf файла"
    )
    history_actions.add_argument(
        "--inspect-3mf",
        metavar="3MF",
        help="прочитать оценки времени и филамента из statistics metadata локального 3MF",
    )
    history_actions.add_argument(
        "--validate-3mf", metavar="3MF", help="проверить локальную структуру 3MF через optional Lib3MF extra"
    )
    history_actions.add_argument(
        "--support-bundle",
        nargs="?",
        const="auto",
        metavar="ZIP",
        help="создать sanitized архив диагностики без токенов, адресов и истории",
    )
    history_actions.add_argument(
        "--discover-printers",
        nargs="?",
        const=5.0,
        type=float,
        metavar="SECONDS",
        help="пассивно найти DNS-SD объявления Anycubic/Kobra (1..30 секунд)",
    )
    history_actions.add_argument(
        "--spool-set",
        nargs=3,
        metavar=("ACE", "SLOT", "GRAMS"),
        help="задать текущий остаток катушки, например --spool-set 1 2 640",
    )
    history_actions.add_argument(
        "--drying-profile-add",
        nargs=4,
        metavar=("MATERIAL", "TEMP_C", "HOURS", "SOURCE"),
        help="сохранить пользовательский режим сушки из указанного источника",
    )
    history_actions.add_argument(
        "--drying-profile-list", action="store_true", help="показать ручной справочник режимов сушки"
    )
    history_actions.add_argument("--drying-profile-remove", metavar="UUID", help="удалить режим сушки по UUID")
    parser.add_argument("--drying-profile-brand", default="", metavar="BRAND", help="бренд для профиля сушки")
    parser.add_argument("--drying-profile-sku", default="", metavar="SKU", help="SKU для профиля сушки")
    parser.add_argument("--drying-profile-notes", default="", metavar="TEXT", help="заметки к профилю сушки")
    history_actions.add_argument(
        "--drying-reminder-set",
        nargs=2,
        metavar=("SPOOL_ID", "DAYS"),
        help="задать пользовательский календарный интервал напоминания по катушке",
    )
    history_actions.add_argument("--drying-record", metavar="SPOOL_ID", help="записать факт сушки катушки сейчас")
    history_actions.add_argument(
        "--drying-reminder-remove", metavar="SPOOL_ID", help="отменить календарное напоминание по катушке"
    )
    history_actions.add_argument(
        "--drying-reminder-list", action="store_true", help="показать календарные напоминания о сушке"
    )
    history_actions.add_argument(
        "--maintenance-set",
        nargs=2,
        metavar=("COMPONENT", "HOURS"),
        help="задать ручной интервал напоминания по записанным OSD часам печати",
    )
    history_actions.add_argument(
        "--maintenance-done", metavar="COMPONENT", help="записать обслуживание и начать новый локальный отсчёт"
    )
    history_actions.add_argument(
        "--maintenance-remove", metavar="COMPONENT", help="удалить интервал и напоминание обслуживания"
    )
    history_actions.add_argument(
        "--maintenance-list", action="store_true", help="показать ручные интервалы и покрытие истории OSD"
    )
    history_actions.add_argument("--spool-list", action="store_true", help="показать локальный каталог катушек")
    history_actions.add_argument(
        "--spool-ledger", metavar="ID", help="показать журнал перемещений и взвешивания катушки"
    )
    history_actions.add_argument(
        "--spool-add", nargs=2, metavar=("MATERIAL", "COLOR"), help="добавить катушку в локальный каталог"
    )
    history_actions.add_argument(
        "--spool-set-weight", nargs=2, metavar=("ID", "GRAMS"), help="записать взвешенный остаток катушки"
    )
    history_actions.add_argument(
        "--spool-stock-in", nargs=2, metavar=("ID", "GRAMS"), help="записать поступление филамента в граммах"
    )
    history_actions.add_argument(
        "--spool-stock-out", nargs=2, metavar=("ID", "GRAMS"), help="записать ручное списание филамента в граммах"
    )
    parser.add_argument("--spool-reason", default="", metavar="TEXT", help="причина ручной корректировки остатка")
    history_actions.add_argument(
        "--spool-assign", nargs=3, metavar=("ID", "ACE", "SLOT"), help="назначить катушку на слот ACE"
    )
    history_actions.add_argument(
        "--spool-assign-prompt",
        nargs=2,
        metavar=("ACE", "SLOT"),
        help="назначить катушку по ID, введённому вручную или USB-сканером",
    )
    history_actions.add_argument("--spool-assign-external", metavar="ID", help="назначить катушку внешнему держателю")
    history_actions.add_argument(
        "--spool-assign-external-prompt",
        action="store_true",
        help="назначить внешнему держателю катушку, ID которой введён или отсканирован",
    )
    history_actions.add_argument(
        "--spool-unassign-external", action="store_true", help="снять катушку с внешнего держателя"
    )
    history_actions.add_argument(
        "--spool-unassign", nargs=2, metavar=("ACE", "SLOT"), help="снять катушку с указанного слота ACE"
    )
    history_actions.add_argument(
        "--spool-labels", nargs="+", metavar="OUTPUT_OR_ID", help="создать HTML-лист этикеток: FILE.html ID [ID …]"
    )
    parser.add_argument("--spool-remaining", type=float, default=1000.0, metavar="GRAMS", help="остаток новой катушки")
    parser.add_argument("--spool-full", type=float, metavar="GRAMS", help="масса нового филамента на полной катушке")
    parser.add_argument("--spool-price", metavar="AMOUNT", help="цена полной массы филамента, например 24.90")
    parser.add_argument(
        "--spool-currency", default="", metavar="CODE", help="трёхбуквенный код валюты цены, например RUB"
    )
    parser.add_argument("--spool-empty", type=float, metavar="GRAMS", help="масса пустой катушки")
    parser.add_argument("--spool-material-brand", default="", metavar="BRAND", help="производитель филамента")
    parser.add_argument("--spool-sku", default="", metavar="SKU", help="артикул или обозначение катушки")
    parser.add_argument("--spool-notes", default="", metavar="TEXT", help="заметка к новой катушке")
    parser.add_argument(
        "--spool-density",
        type=float,
        metavar="G_CM3",
        help="плотность пластика для перевода расхода LAN из миллиметров в граммы",
    )
    parser.add_argument(
        "--filament-diameter",
        type=float,
        default=1.75,
        metavar="MM",
        help="диаметр филамента для оценки массы (по умолчанию 1.75 mm)",
    )
    history_actions.add_argument(
        "--spool-summary", action="store_true", help="показать оценку остатка по сохранённым расходам в граммах"
    )
    history_actions.add_argument(
        "--camera-snapshot", metavar="PNG", help="сохранить один кадр локальной камеры (нужен ffmpeg и --camera-url)"
    )
    parser.add_argument("--preview-output", metavar="PNG", help="путь для --extract-preview (по умолчанию рядом с 3MF)")
    parser.add_argument("--mode", choices=("lan", "cloud"), default=default("mode", "lan"), help="источник данных")
    parser.add_argument(
        "--icon-model",
        choices=("kobra-s1", "kobra-x", "anycubic"),
        default="kobra-s1",
        help="значок и группа панели для выбранной модели принтера",
    )
    parser.add_argument("--ip", default=default("ip", ""), help="IP принтера для LAN-режима")
    parser.add_argument(
        "--additional-ip",
        action="append",
        default=[],
        metavar="IP",
        help="дополнительный принтер в LAN-режиме; параметр можно повторять",
    )
    parser.add_argument(
        "--cloud-auth-mode",
        choices=("web", "slicer", "android"),
        default=default("cloud_auth_mode", "web"),
        help="тип токена Anycubic Cloud",
    )
    parser.add_argument(
        "--cloud-region",
        choices=("international", "china"),
        default=default("cloud_region", "international"),
        help="регион Anycubic Cloud",
    )
    parser.add_argument(
        "--cloud-printer-id", type=int, default=default("cloud_printer_id", None), help="ID принтера в облаке"
    )
    parser.add_argument(
        "--cloud-printer-name", default=default("cloud_printer_name", None), help="имя принтера в облаке"
    )
    parser.add_argument("--geometry", default=default("geometry", "520x470+20+20"))
    parser.add_argument("--camera-url", default=default("camera_url", ""), help="URL локального видеопотока")
    parser.add_argument(
        "--camera-quality",
        choices=("economy", "balanced", "high"),
        default=default("camera_quality", "high"),
        help="ограничение качества превью: экономичное, сбалансированное или высокое",
    )
    parser.add_argument("--opacity", type=float, default=default("opacity", 0.94))
    parser.add_argument("--poll", type=int, default=default("poll", 15))
    parser.add_argument(
        "--spool-low-threshold-grams",
        type=low_spool_threshold,
        default=default("spool_low_threshold_grams", 50.0),
        help="порог уведомления о расчётном остатке катушки, г; 0 отключает",
    )
    fullscreen = parser.add_mutually_exclusive_group()
    fullscreen.add_argument("--fullscreen", dest="fullscreen", action="store_true")
    fullscreen.add_argument("--no-fullscreen", dest="fullscreen", action="store_false")
    parser.set_defaults(fullscreen=bool(default("fullscreen", False)))
    camera = parser.add_mutually_exclusive_group()
    camera.add_argument(
        "--camera", dest="camera", action="store_true", help="показать локальное превью камеры; нужен ffmpeg"
    )
    camera.add_argument("--no-camera", dest="camera", action="store_false")
    parser.set_defaults(camera=bool(default("camera", False)))
    position_saving = parser.add_mutually_exclusive_group()
    position_saving.add_argument("--save-window-position", dest="save_window_position", action="store_true")
    position_saving.add_argument("--no-save-window-position", dest="save_window_position", action="store_false")
    parser.set_defaults(save_window_position=bool(default("save_window_position", True)))
    notifications = parser.add_mutually_exclusive_group()
    notifications.add_argument("--notifications", dest="notifications", action="store_true")
    notifications.add_argument("--no-notifications", dest="notifications", action="store_false")
    parser.set_defaults(notifications=bool(default("notifications", True)))
    parser.set_defaults(history_retention_days=default("history_retention_days", 180))
    parser.add_argument(
        "--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"), default=default("log_level", "INFO")
    )
    parser.add_argument("--language", choices=("ru", "en"), default=default("language", "ru"), help="язык интерфейса")
    # The token is deliberately not a CLI option: it is loaded from Secret
    # Service/environment by the configuration layer.  Keep it on the
    # namespace so main() can pass the complete CONFIG_KEYS mapping through
    # config_from_mapping().
    parser.set_defaults(cloud_token=default("cloud_token", ""))
    return parser


def main() -> None:
    local_history_requested = any(
        argument
        in {
            "--export-history",
            "--history-summary",
            "--import-material-usage",
            "--extract-preview",
            "--inspect-3mf",
            "--validate-3mf",
            "--support-bundle",
            "--discover-printers",
            "--drying-profile-add",
            "--drying-profile-list",
            "--drying-profile-remove",
            "--drying-reminder-set",
            "--drying-record",
            "--drying-reminder-remove",
            "--drying-reminder-list",
            "--maintenance-set",
            "--maintenance-done",
            "--maintenance-remove",
            "--maintenance-list",
        }
        or argument.startswith(
            (
                "--export-history=",
                "--extract-preview=",
                "--inspect-3mf=",
                "--validate-3mf=",
                "--support-bundle=",
                "--discover-printers=",
                "--import-material-usage=",
                "--drying-profile-remove=",
                "--drying-record=",
                "--drying-reminder-remove=",
                "--maintenance-done=",
                "--maintenance-remove=",
            )
        )
        or argument
        in {
            "--spool-list",
            "--spool-ledger",
            "--spool-add",
            "--spool-set-weight",
            "--spool-stock-in",
            "--spool-stock-out",
            "--spool-assign",
            "--spool-assign-prompt",
            "--spool-assign-external",
            "--spool-assign-external-prompt",
            "--spool-unassign-external",
            "--spool-unassign",
            "--spool-labels",
        }
        or argument.startswith(
            (
                "--spool-list=",
                "--spool-ledger=",
                "--spool-add=",
                "--spool-set-weight=",
                "--spool-stock-in=",
                "--spool-stock-out=",
                "--spool-assign=",
                "--spool-assign-prompt=",
                "--spool-assign-external=",
                "--spool-unassign=",
                "--spool-labels=",
            )
        )
        for argument in sys.argv[1:]
    )
    parser = build_parser(stored={} if local_history_requested else None)
    args = parser.parse_args()
    if (args.files_search or args.files_sort or args.files_descending) and not args.list_files:
        parser.error("--files-* используются вместе с --list-files")
    if args.preview_output and not args.extract_preview:
        parser.error("--preview-output используется вместе с --extract-preview")
    if args.spool_reason and not (args.spool_set_weight or args.spool_stock_in or args.spool_stock_out):
        parser.error("--spool-reason используется вместе с командой корректировки/поступления/списания")
    if (
        any((args.drying_profile_brand, args.drying_profile_sku, args.drying_profile_notes))
        and not args.drying_profile_add
    ):
        parser.error("--drying-profile-brand/sku/notes используются вместе с --drying-profile-add")
    if any(
        (
            args.history_since,
            args.history_until,
            args.history_outcome,
            args.history_material,
            args.history_printer,
            args.history_job,
        )
    ) and not (args.export_history is not None or args.history_summary):
        parser.error("фильтры --history-* используются вместе с --export-history или --history-summary")

    def history_date(value: str | None, *, end: bool = False) -> datetime | None:
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            parser.error(f"неверная дата {value!r}; используйте YYYY-MM-DD или ISO datetime")
        if len(value) == 10:
            parsed = parsed.replace(
                hour=23 if end else 0,
                minute=59 if end else 0,
                second=59 if end else 0,
                microsecond=999999 if end else 0,
            )
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed

    range_start = history_date(args.history_since)
    range_end = history_date(args.history_until, end=True)
    if range_start is not None and range_end is not None and range_start > range_end:
        parser.error("--history-since не может быть позже --history-until")

    def selected_history() -> tuple[PrintRecord, ...]:
        return filter_history_records(
            read_history_records(),
            since=range_start,
            until=range_end,
            outcome=args.history_outcome or "",
            material=args.history_material or "",
            printer=args.history_printer or "",
            job=args.history_job or "",
        )

    def selected_usage_imports() -> tuple[dict[str, Any], ...]:
        try:
            records = read_usage_imports()
        except (OSError, ValueError) as exc:
            parser.error(f"не удалось прочитать импортированный расход: {exc}")
        return filter_usage_imports(
            records,
            since=range_start,
            until=range_end,
            material=args.history_material or "",
            printer=args.history_printer or "",
            job=args.history_job or "",
        )

    if args.import_material_usage:
        try:
            result = import_usage_csv(Path(args.import_material_usage))
        except (OSError, ValueError, UnicodeError) as exc:
            parser.error(f"не удалось импортировать расход по материалам: {exc}")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.export_history is not None:
        records = selected_history()
        if args.export_history == "-":
            write_history_csv(records, sys.stdout)
        else:
            try:
                export_history_csv(Path(args.export_history), records)
            except (OSError, ValueError) as exc:
                parser.error(f"не удалось сохранить CSV: {exc}")
        return
    if args.history_summary:
        summary = summarize_history(selected_history())
        imported_usage = summarize_imported_usage(selected_usage_imports())
        summary["imported_material_usage"] = imported_usage
        if args.history_summary_format == "csv":
            write_history_summary_csv(summary, sys.stdout, imported_usage)
        else:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        return
    if args.drying_profile_add:
        material, temperature, duration, source = args.drying_profile_add
        try:
            profile = add_profile(
                material,
                float(temperature.replace(",", ".")),
                float(duration.replace(",", ".")),
                source=source,
                manufacturer=args.drying_profile_brand,
                sku=args.drying_profile_sku,
                notes=args.drying_profile_notes,
            )
        except (ValueError, OSError, TypeError) as exc:
            parser.error(f"не удалось сохранить профиль сушки: {exc}")
        print(json.dumps(profile, ensure_ascii=False, indent=2))
        return
    if args.drying_profile_list:
        print(json.dumps(list_profiles(), ensure_ascii=False, indent=2))
        return
    if args.drying_profile_remove:
        try:
            removed = remove_profile(args.drying_profile_remove)
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось удалить профиль сушки: {exc}")
        print(json.dumps(removed, ensure_ascii=False, indent=2))
        return
    if args.drying_reminder_set:
        identifier, days = args.drying_reminder_set
        try:
            spool = find_spool(identifier)
            reminder = set_drying_reminder(spool["id"], float(days.replace(",", ".")))
        except (ValueError, OSError, TypeError) as exc:
            parser.error(f"не удалось сохранить напоминание о сушке: {exc}")
        print(json.dumps(reminder, ensure_ascii=False, indent=2))
        return
    if args.drying_record:
        try:
            spool = find_spool(args.drying_record)
            reminder = record_spool_drying(spool["id"])
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось записать сушку катушки: {exc}")
        print(json.dumps(reminder, ensure_ascii=False, indent=2))
        return
    if args.drying_reminder_remove:
        try:
            spool = find_spool(args.drying_reminder_remove)
            reminder = remove_drying_reminder(spool["id"])
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось отменить напоминание о сушке: {exc}")
        print(json.dumps(reminder, ensure_ascii=False, indent=2))
        return
    if args.drying_reminder_list:
        print(json.dumps(list_drying_reminders(list_spools()), ensure_ascii=False, indent=2))
        return
    if args.maintenance_set:
        component, hours = args.maintenance_set
        try:
            schedule = set_interval(
                component,
                float(hours.replace(",", ".")),
                printer_key=args.ip,
            )
        except (ValueError, OSError, TypeError) as exc:
            parser.error(f"не удалось сохранить интервал обслуживания: {exc}")
        print(json.dumps(schedule, ensure_ascii=False, indent=2))
        return
    if args.maintenance_done:
        try:
            schedule = record_service(args.maintenance_done, printer_key=args.ip)
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось записать обслуживание: {exc}")
        print(json.dumps(schedule, ensure_ascii=False, indent=2))
        return
    if args.maintenance_remove:
        try:
            schedule = remove_interval(args.maintenance_remove, printer_key=args.ip)
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось удалить интервал обслуживания: {exc}")
        print(json.dumps(schedule, ensure_ascii=False, indent=2))
        return
    if args.maintenance_list:
        print(
            json.dumps(
                maintenance_status(printer_key=args.ip),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if args.spool_list:
        records = read_history_records(printer_history_path(args.ip)) if args.ip else read_history_records()
        output = list_spools(
            records=records,
            printer_key=args.ip,
            low_threshold_grams=args.spool_low_threshold_grams,
        )
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return
    if args.spool_ledger:
        try:
            print(json.dumps(spool_events(args.spool_ledger), ensure_ascii=False, indent=2))
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось прочитать журнал катушки: {exc}")
        return
    if args.spool_add:
        try:
            spool = add_spool(
                args.spool_add[0],
                args.spool_add[1],
                remaining_grams=args.spool_remaining,
                diameter_mm=args.filament_diameter,
                density_g_cm3=args.spool_density,
                manufacturer=args.spool_material_brand,
                sku=args.spool_sku,
                notes=args.spool_notes,
                full_filament_grams=args.spool_full,
                empty_spool_grams=args.spool_empty,
                purchase_price=args.spool_price,
                currency=args.spool_currency,
            )
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось добавить катушку: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_set_weight:
        try:
            spool_id, grams = args.spool_set_weight
            remaining = float(grams.replace(",", "."))
            spool = adjust_spool_weight(
                spool_id,
                remaining,
                reason=args.spool_reason,
                printer_key=args.ip,
            )
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось скорректировать остаток катушки: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_stock_in or args.spool_stock_out:
        operation = args.spool_stock_in or args.spool_stock_out
        try:
            amount = float(operation[1].replace(",", "."))
            spool = change_spool_stock(
                operation[0],
                amount,
                receive=bool(args.spool_stock_in),
                reason=args.spool_reason,
                printer_key=args.ip,
            )
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось записать операцию с филаментом: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_assign:
        try:
            spool_id, unit_text, slot_text = args.spool_assign
            spool = assign_spool(
                spool_id,
                int(unit_text),
                int(slot_text),
                read_history_records(printer_history_path(args.ip)) if args.ip else read_history_records(),
                printer_key=args.ip,
            )
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось назначить катушку: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_assign_external or args.spool_assign_external_prompt:
        try:
            spool_id = args.spool_assign_external
            if args.spool_assign_external_prompt:
                print("Сканируйте или введите ID катушки для внешнего держателя: ", end="", file=sys.stderr, flush=True)
                spool_id = input().strip()
            if not spool_id:
                raise ValueError("spool ID is empty")
            records = read_history_records(printer_history_path(args.ip)) if args.ip else read_history_records()
            spool = assign_external_spool(spool_id, records, printer_key=args.ip)
        except (ValueError, OSError, EOFError) as exc:
            parser.error(f"не удалось назначить катушку внешнему держателю: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_assign_prompt:
        try:
            unit, slot = map(int, args.spool_assign_prompt)
            print("Сканируйте или введите ID катушки: ", end="", file=sys.stderr, flush=True)
            spool_id = input().strip()
            if not spool_id:
                raise ValueError("spool ID is empty")
            records = read_history_records(printer_history_path(args.ip)) if args.ip else read_history_records()
            spool = assign_spool(spool_id, unit, slot, records, printer_key=args.ip)
        except (ValueError, OSError, EOFError) as exc:
            parser.error(f"не удалось назначить катушку: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_unassign:
        try:
            unit, slot = map(int, args.spool_unassign)
            records = read_history_records(printer_history_path(args.ip)) if args.ip else read_history_records()
            spool = unassign_spool(unit, slot, records, printer_key=args.ip)
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось снять катушку со слота: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_unassign_external:
        try:
            spool = unassign_external_spool(printer_key=args.ip)
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось снять катушку с внешнего держателя: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_labels:
        if len(args.spool_labels) < 2:
            parser.error("--spool-labels требует имя HTML-файла и хотя бы один ID катушки")
        destination, *identifiers = args.spool_labels
        try:
            write_labels_html(tuple(identifiers), Path(destination))
        except (ValueError, OSError, ImportError) as exc:
            parser.error(f"не удалось создать этикетки: {exc}")
        print(str(Path(destination).expanduser()))
        return
    if args.extract_preview:
        source = Path(args.extract_preview).expanduser()
        destination = Path(args.preview_output).expanduser() if args.preview_output else source.with_suffix(".png")
        if not extract_3mf_preview(source, destination):
            parser.error("не удалось найти допустимую PNG-миниатюру в 3MF")
        print(destination)
        return
    if args.inspect_3mf:
        print(json.dumps(inspect_3mf_statistics(Path(args.inspect_3mf).expanduser()), ensure_ascii=False, indent=2))
        return
    if args.validate_3mf:
        print(json.dumps(validate_3mf_structure(Path(args.validate_3mf).expanduser()), ensure_ascii=False, indent=2))
        return
    if args.support_bundle is not None:
        if args.support_bundle == "auto":
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            destination = Path.cwd() / f"kobra-support-{stamp}.zip"
        else:
            destination = Path(args.support_bundle)
        try:
            print(create_support_bundle(destination))
        except (OSError, ValueError) as exc:
            parser.error(f"не удалось создать архив диагностики: {exc}")
        return
    if args.discover_printers is not None:
        try:
            candidates = discover_printers(args.discover_printers)
        except Exception as exc:
            parser.error(f"не удалось обнаружить принтеры ({type(exc).__name__})")
        print(
            json.dumps(
                {
                    "method": "mDNS/DNS-SD only",
                    "candidates_are_verified": False,
                    "printers": [
                        {
                            "name": item.name,
                            "service_type": item.service_type,
                            "addresses": list(item.addresses),
                            "port": item.port,
                        }
                        for item in candidates
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if args.spool_set:
        try:
            unit, slot = int(args.spool_set[0]), int(args.spool_set[1])
            remaining = float(args.spool_set[2].replace(",", "."))
            set_spool_baseline(
                unit,
                slot,
                remaining,
                printer_key=args.ip,
                density_g_cm3=args.spool_density,
                diameter_mm=args.filament_diameter,
            )
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось сохранить остаток катушки: {exc}")
        print(
            json.dumps(
                {
                    "ace_unit": unit,
                    "slot": slot,
                    "remaining_grams": remaining,
                    "density_g_cm3": args.spool_density,
                    "diameter_mm": args.filament_diameter,
                },
                ensure_ascii=False,
            )
        )
        return
    if args.spool_density is not None and not args.spool_set:
        if not args.spool_add:
            parser.error("--spool-density используется вместе с --spool-set или --spool-add")
    if args.spool_remaining != 1000.0 and not args.spool_add:
        parser.error("--spool-remaining используется вместе с --spool-add")
    if (args.spool_full is not None or args.spool_empty is not None) and not args.spool_add:
        parser.error("--spool-full и --spool-empty используются вместе с --spool-add")
    if (args.spool_price is not None or args.spool_currency) and not args.spool_add:
        parser.error("--spool-price и --spool-currency используются вместе с --spool-add")
    if (args.spool_material_brand or args.spool_sku or args.spool_notes) and not args.spool_add:
        parser.error("параметры --spool-material-brand, --spool-sku и --spool-notes используются вместе с --spool-add")
    if args.spool_summary:
        records = read_history_records(printer_history_path(args.ip)) if args.ip else read_history_records()
        print(
            json.dumps(
                spool_summary(
                    records,
                    printer_key=args.ip,
                    low_threshold_grams=args.spool_low_threshold_grams,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if args.camera_snapshot:
        if not args.camera_url:
            parser.error("укажите локальный URL через --camera-url или настройку KOBRA_CAMERA_URL")
        try:
            capture_camera_snapshot(args.camera_url, Path(args.camera_snapshot))
        except Exception as exc:
            parser.error(f"не удалось сохранить кадр камеры: {type(exc).__name__}")
        print(Path(args.camera_snapshot).expanduser())
        return
    try:
        config = config_from_mapping({key: getattr(args, key) for key in CONFIG_KEYS})
        for key in CONFIG_KEYS:
            setattr(args, key, getattr(config, key))
    except (AttributeError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    if args.list_files:
        if args.mode != "lan":
            parser.error("--list-files доступен только в LAN-режиме")
        if not args.ip:
            parser.error("укажите --ip принтера для --list-files")
        try:
            files = asyncio.run(list_printer_files(args.ip, search=args.files_search or ""))
            files = filter_sort_file_records(
                files,
                search=args.files_search or "",
                sort_by=args.files_sort or "name",
                descending=args.files_descending,
            )
            print(format_file_catalog(files))
        except Exception as exc:
            parser.error(f"не удалось получить список файлов принтера: {exc}")
        return
    if args.list_cloud_files or args.sync_cloud_history:
        if args.mode != "cloud":
            parser.error("--list-cloud-files и --sync-cloud-history требуют --mode cloud")
        if not args.cloud_token:
            parser.error("для Cloud-действия настройте Cloud-токен в параметрах подключения")

        async def cloud_read_action() -> tuple[list[dict[str, Any]], str, str]:
            from anycubic_cloud_api import AnycubicAuthMode, AnycubicMQTTAPI

            auth_modes = {
                "web": AnycubicAuthMode.WEB,
                "slicer": AnycubicAuthMode.SLICER,
                "android": AnycubicAuthMode.ANDROID,
            }
            timeout = aiohttp.ClientTimeout(total=30)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                api = AnycubicMQTTAPI(
                    session=session,
                    cookie_jar=aiohttp.CookieJar(),
                    auth_token=args.cloud_token,
                    auth_mode=auth_modes[args.cloud_auth_mode],
                    region=args.cloud_region,
                )
                if not await api.check_api_tokens():
                    raise RuntimeError("Cloud token is invalid or expired")
                if args.list_cloud_files:
                    files = await fetch_cloud_files(api)
                    return [item.as_public_dict() for item in files], "", ""
                printers = await api.list_my_printers(ignore_init_errors=True)
                selector = CloudMonitor(
                    token=args.cloud_token,
                    auth_mode=args.cloud_auth_mode,
                    region=args.cloud_region,
                    printer_id=args.cloud_printer_id,
                    printer_name=args.cloud_printer_name,
                    poll=args.poll,
                    publish=lambda _snapshot: None,
                    stop_event=threading.Event(),
                )
                printer = selector._select_printer(printers)
                records = await fetch_completed_cloud_records(api, printer)
                return [asdict(item) for item in records], str(pick(printer, "name", default="Anycubic printer")), ""

        try:
            from dataclasses import asdict
            import aiohttp

            records, printer_name, _ = asyncio.run(cloud_read_action())
            if args.list_cloud_files:
                print(json.dumps(records, ensure_ascii=False, indent=2))
                return
            store = PrintHistoryStore(retention_days=args.history_retention_days)
            existing_ids = {item.record_id for item in store.records}
            for value in records:
                record = PrintRecord.from_mapping(value)
                if record is not None:
                    store.add(record)
            added = sum(1 for value in records if value.get("record_id") not in existing_ids)
            print(
                json.dumps(
                    {
                        "source": "Anycubic Cloud",
                        "printer": printer_name,
                        "fetched_completed_records": len(records),
                        "added_records": added,
                        "already_present": len(records) - added,
                        "history_page_limit": MAX_CLOUD_HISTORY_PAGES,
                        "coverage": {
                            "cloud_record_ids": "stable printer and project IDs",
                            "start_time": "not exposed by the public project model",
                            "print_duration": "unknown",
                            "material_usage": "unknown; slicer estimates are not imported",
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        except Exception as exc:
            parser.error(f"не удалось выполнить Cloud-действие: {redact_message(exc, args.cloud_token)}")
        return
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    if not 0.25 <= args.opacity <= 1:
        parser.error("--opacity должен быть от 0.25 до 1.0")
    if args.poll < 1:
        parser.error("--poll должен быть не меньше 1 секунды")
    if args.mode == "cloud" and args.camera:
        parser.error("--camera сейчас доступна только в LAN-режиме")
    additional_ips = list(dict.fromkeys(ip.strip() for ip in args.additional_ip if ip.strip()))
    if additional_ips and args.mode != "lan":
        parser.error("--additional-ip доступен только в LAN-режиме")
    if additional_ips and not args.ip:
        parser.error("укажите основной --ip вместе с --additional-ip")
    if args.ip in additional_ips:
        parser.error("--ip и --additional-ip должны указывать разные принтеры")
    args.multi_printer = bool(additional_ips)
    _, _, _, glib, _, _ = load_gtk_modules()
    profile = desktop_icon_profile(args.icon_model)
    configure_desktop_identity(glib, args.icon_model)
    launcher_progress = UnityLauncherProgress.connect(glib, profile.application_id)
    apps = [GtkOSD(args, launcher_progress=launcher_progress)]
    geometry_match = re.fullmatch(r"(\d+x\d+)([+-]\d+)?([+-]\d+)?", args.geometry)
    dimensions = geometry_match.group(1) if geometry_match else "520x470"
    base_x = int(geometry_match.group(2) or "+20") if geometry_match else 20
    base_y = int(geometry_match.group(3) or "+20") if geometry_match else 20
    try:
        for index, ip in enumerate(additional_ips, start=1):
            device_args = copy.copy(args)
            device_args.ip = ip
            device_args.geometry = f"{dimensions}+{base_x + 540 * index}+{base_y + 24 * index}"
            apps.append(
                GtkOSD(
                    device_args,
                    history_path=printer_history_path(ip),
                    launcher_progress=launcher_progress,
                )
            )
    except Exception:
        for app in apps:
            app.close()
        raise
    try:
        apps[0].Gtk.main()
    except KeyboardInterrupt:
        # systemd's user unit intentionally uses SIGINT so workers have a
        # chance to stop their network and ffmpeg loops before exit.
        for app in apps:
            app.close()


if __name__ == "__main__":
    main()
