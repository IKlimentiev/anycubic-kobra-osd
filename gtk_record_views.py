"""GTK views for telemetry details, print history, and spool inventory."""

from __future__ import annotations

import logging
import math
import re
import sqlite3
import threading
import time
import webbrowser
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from domain import format_telemetry_details
from print_annotations import MAX_PHOTO_BYTES, MAX_PHOTOS_PER_RECORD, validate_photo_data
from print_history import PrintRecord, export_history_csv, filter_history_records, summarize_history
from printer_files import inspect_3mf_statistics
from spool_catalog import (
    add_spool,
    adjust_spool_weight,
    assign_external_spool,
    assign_spool,
    change_spool_stock,
    find_spool,
    list_spools,
    list_material_minimums,
    set_material_minimum,
    unassign_external_spool,
    unassign_spool,
    write_labels_html,
)
from spool_inventory import spool_summary
from spool_shopping import build_shopping_list, export_shopping_csv, project_estimate_rows
from spoolman_import import apply_spoolman_import, fetch_spoolman_spools
from telemetry_timeline import split_series, timeline_statistics

LOGGER = logging.getLogger(__name__)


class GtkTelemetryDetails:
    """Scrollable, read-only diagnostics view for the compact HUD."""

    def __init__(self, owner: Any) -> None:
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
        self.thermal_chart.set_has_tooltip(True)
        self.thermal_chart.connect("query-tooltip", self._chart_tooltip, "thermal")
        self.thermal_chart.get_accessible().set_name(owner.labels["live_thermal"])
        self.progress_chart = self.Gtk.DrawingArea()
        self.progress_chart.set_size_request(-1, 102)
        self.progress_chart.connect("draw", lambda area, cr: owner._draw_live_chart(area, cr, "progress"))
        self.progress_chart.set_has_tooltip(True)
        self.progress_chart.connect("query-tooltip", self._chart_tooltip, "progress")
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

    def _chart_tooltip(
        self,
        area: Any,
        x: float,
        y: float,
        keyboard_tooltip: bool,
        tooltip: Any,
        chart_kind: str,
    ) -> bool:
        thermal_summary, progress_summary = self.owner._live_chart_summaries()
        if keyboard_tooltip:
            tooltip.set_text(thermal_summary if chart_kind == "thermal" else progress_summary)
            return True

        now = time.monotonic()
        window_seconds = 40 * 60
        window_start = now - window_seconds
        samples = tuple(sample for sample in self.owner._live_samples if sample[0] >= window_start)
        if not samples:
            return False
        left, right = (
            (54.0, max(60.0, area.get_allocated_width() - 10.0))
            if chart_kind == "thermal"
            else (
                40.0,
                max(45.0, area.get_allocated_width() - 10.0),
            )
        )
        target_time = window_start + max(0.0, min(1.0, (x - left) / max(1.0, right - left))) * window_seconds
        sample = min(samples, key=lambda item: abs(item[0] - target_time))
        try:
            poll_interval = max(1.0, float(getattr(self.owner.args, "poll", 15) or 15))
        except (AttributeError, TypeError, ValueError):
            poll_interval = 15.0
        tooltip_radius = max(15.0, min(self.owner._live_chart_gap_seconds() / 2.0, poll_interval * 1.5))
        if abs(sample[0] - target_time) > tooltip_radius:
            return False
        age_seconds = max(0.0, now - sample[0])
        sample_time = (
            self.owner.labels["live_chart_now"]
            if age_seconds < 30
            else self.owner.labels["live_chart_time_ago"].format(minutes=max(1, round(age_seconds / 60)))
        )
        if chart_kind == "thermal":
            track_top, track_bottom, track_gap = 22.0, area.get_allocated_height() - 21.0, 6.0
            track_height = (track_bottom - track_top - track_gap) / len(self.owner.LIVE_THERMAL_TRACKS)
            track_index = 0 if y < track_top + track_height + track_gap / 2 else 1
            name_key, _maximum, lines = self.owner.LIVE_THERMAL_TRACKS[track_index]
            current, target = sample[lines[0][0]], sample[lines[1][0]]
            if current is None and target is None:
                return False
            tooltip.set_text(
                self.owner.labels["live_chart_tooltip_temperature"].format(
                    name=self.owner.labels[name_key],
                    time=sample_time,
                    current=f"{current:g} °C" if current is not None else self.owner.labels["live_summary_missing"],
                    target=f"{target:g} °C" if target is not None else self.owner.labels["live_summary_missing"],
                )
            )
            return True

        progress = sample[5]
        if progress is None:
            return False
        phase = self.owner.labels["live_summary_missing"]
        if len(sample) > 6 and sample[6]:
            phase = self.owner.labels.get(f"phase_{sample[6]}", phase)
        tooltip.set_text(
            self.owner.labels["live_chart_tooltip_progress"].format(
                time=sample_time,
                progress=f"{progress:g}%",
                phase=phase,
            )
        )
        return True


class GtkTelemetryTimeline:
    """Localized, read-only print timeline with explicit gaps and missing data."""

    def __init__(self, owner: Any, record: PrintRecord):
        self.owner = owner
        self.record_id = record.record_id
        self.Gtk = owner.Gtk
        self.timeline = owner.telemetry_store.for_record(record.record_id)
        self.window = self.Gtk.Window(type=self.Gtk.WindowType.TOPLEVEL)
        self.window.set_name("kobra-telemetry-timeline")
        self.window.get_style_context().add_class("kobra-window")
        self.window.set_title(owner.labels["timeline_title"])
        self.window.set_default_size(760, 650)
        self.window.set_size_request(640, 420)
        self.window.set_resizable(True)
        self.window.set_transient_for(owner.window)
        self.window.set_position(self.Gtk.WindowPosition.CENTER)
        owner._set_keep_above(self.window, True)
        self.window.connect("destroy", self._destroyed)
        self.window.connect("key-press-event", self._key_press)
        owner.timeline_window = self

        root = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=10)
        root.set_border_width(16)
        header = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        title = self.Gtk.Label(label=record.job, xalign=0)
        title.set_ellipsize(owner.Pango.EllipsizeMode.END)
        title.set_hexpand(True)
        title.get_style_context().add_class("kobra-title")
        header.pack_start(title, True, True, 0)
        close = self.Gtk.Button(label=owner.labels["timeline_close"])
        close.get_style_context().add_class("kobra-link")
        close.connect("clicked", lambda *_args: self.window.destroy())
        header.pack_end(close, False, False, 0)
        root.pack_start(header, False, False, 0)

        body = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=10)
        self.summary = self.Gtk.Label(xalign=0, yalign=0)
        self.summary.set_line_wrap(True)
        self.summary.set_line_wrap_mode(owner.Pango.WrapMode.WORD_CHAR)
        self.summary.set_selectable(True)
        self.summary.get_style_context().add_class("kobra-detail-text")
        body.pack_start(self.summary, False, False, 0)
        temperature_title = self.Gtk.Label(label=owner.labels["timeline_temperature_chart"], xalign=0)
        temperature_title.get_style_context().add_class("kobra-section")
        body.pack_start(temperature_title, False, False, 0)
        self.temperature_chart = self._chart("timeline_temperature_chart", 230)
        progress_title = self.Gtk.Label(label=owner.labels["timeline_progress_chart"], xalign=0)
        progress_title.get_style_context().add_class("kobra-section")
        body.pack_start(progress_title, False, False, 0)
        self.progress_chart = self._chart("timeline_progress_chart", 145)
        body.pack_start(self.temperature_chart, False, False, 0)
        body.pack_start(self.progress_chart, False, False, 0)
        scrolled = self.Gtk.ScrolledWindow()
        scrolled.set_policy(self.Gtk.PolicyType.NEVER, self.Gtk.PolicyType.AUTOMATIC)
        scrolled.set_shadow_type(self.Gtk.ShadowType.NONE)
        scrolled.set_propagate_natural_height(False)
        scrolled.add(body)
        root.pack_start(scrolled, True, True, 0)
        self.window.add(root)
        self._refresh_summary(record)
        self.window.show_all()

    def _chart(self, accessible_key: str, height: int) -> Any:
        area = self.Gtk.DrawingArea()
        area.set_size_request(-1, height)
        area.set_name(f"kobra-{accessible_key.replace('_', '-')}")
        area.get_accessible().set_name(self.owner.labels[accessible_key])
        area.connect("draw", self._draw_chart, accessible_key)
        area.get_accessible().set_description(self.summary.get_text() if hasattr(self, "summary") else "")
        return area

    def _refresh_summary(self, record: PrintRecord) -> None:
        labels = self.owner.labels
        if self.timeline is None or not self.timeline.samples:
            self.summary.set_text(labels["timeline_no_data"])
            for area in (self.temperature_chart, self.progress_chart):
                area.get_accessible().set_description(labels["timeline_no_data"])
            return
        stats = timeline_statistics(self.timeline)
        job = self.timeline.job
        started = self._format_time(job.started_at)
        ended = self._format_time(job.ended_at or record.completed_at)
        outcome = labels[f"history_{record.outcome}"]
        timestamp_label = labels["timeline_last_seen"] if record.outcome == "interrupted" else labels["timeline_ended"]
        coverage = stats["coverage"]
        peaks = stats["peaks"]
        lines = [
            f"{labels['history_result']}: {outcome} · {labels['timeline_started']}: {started} · "
            f"{timestamp_label}: {ended}",
            labels["timeline_summary"].format(samples=stats["sample_count"], gaps=stats["gap_count"]),
        ]
        if stats["paused_samples"]:
            lines.append(labels["timeline_pauses"].format(count=stats["paused_samples"]))
        lines.extend(
            (
                labels["timeline_coverage"].format(
                    nozzle=coverage["nozzle"],
                    bed=coverage["bed"],
                    chamber=coverage["chamber"],
                    progress=coverage["progress"],
                ),
                labels["timeline_peaks"].format(
                    nozzle=self._format_number(peaks["nozzle"]),
                    bed=self._format_number(peaks["bed"]),
                    chamber=self._format_number(peaks["chamber"]),
                ),
            )
        )
        if stats["ace_temperature_peak"] is not None or stats["ace_humidity_peak"] is not None:
            lines.append(
                labels["timeline_conditions"].format(
                    temperature=self._format_number(stats["ace_temperature_peak"]),
                    humidity=self._format_number(stats["ace_humidity_peak"]),
                )
            )
        if stats["last_material_usage"] is not None:
            lines.append(
                labels["timeline_usage"].format(
                    value=self._format_number(stats["last_material_usage"]),
                    unit=stats["last_material_usage_unit"] or "—",
                )
            )
        self.summary.set_text("\n".join(lines))
        for area in (self.temperature_chart, self.progress_chart):
            area.get_accessible().set_description("\n".join(lines))

    @staticmethod
    def _format_number(value: float | None) -> str:
        return "—" if value is None else f"{value:.1f}".rstrip("0").rstrip(".")

    @staticmethod
    def _format_time(value: str | None) -> str:
        if not value:
            return "—"
        try:
            return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M")
        except ValueError:
            return value

    def _draw_chart(self, area: Any, cr: Any, chart_key: str) -> bool:
        width, height = area.get_allocated_width(), area.get_allocated_height()
        self.owner._set_source(cr, self.owner.PANEL)
        cr.rectangle(0, 0, width, height)
        cr.fill()
        if self.timeline is None or not self.timeline.samples:
            self._draw_text(cr, self.owner.labels["timeline_no_data"], 10, max(18, height / 2))
            return False
        temperature = chart_key == "timeline_temperature_chart"
        fields = (
            (
                ("nozzle", "ACCENT", False),
                ("nozzle_target", "ACCENT_LABEL", True),
                ("bed", "GREEN", False),
                ("bed_target", "GREEN", True),
                ("chamber", "AMBER", False),
                ("chamber_target", "AMBER", True),
            )
            if temperature
            else (("progress", "GREEN", False),)
        )
        available = [
            (field, token, dashed, split_series(self.timeline.samples, field)) for field, token, dashed in fields
        ]
        values = [
            value for _field, _token, _dashed, segments in available for segment in segments for _, value in segment
        ]
        if not values:
            self._draw_text(cr, self.owner.labels["timeline_no_data"], 10, max(18, height / 2))
            return False
        timestamps = [
            datetime.fromisoformat(sample.observed_at).astimezone(UTC)
            for sample in self.timeline.samples
            if sample.observed_at
        ]
        start = min(timestamps)
        finish = max(timestamps)
        span = max(1.0, (finish - start).total_seconds())
        left, right, top, bottom = 48.0, max(60.0, width - 18.0), 32.0, height - 32.0
        value_min, value_max = (0.0, 100.0) if not temperature else (min(values), max(values))
        if temperature:
            padding = max(5.0, (value_max - value_min) * 0.12)
            value_min, value_max = max(0.0, value_min - padding), value_max + padding
        if value_max <= value_min:
            value_max = value_min + 1.0
        self.owner._set_source(cr, self.owner.BORDER)
        cr.set_line_width(1)
        for index in range(5):
            fraction = index / 4
            y = bottom - fraction * (bottom - top)
            cr.move_to(left, y)
            cr.line_to(right, y)
            cr.stroke()
            value = value_min + fraction * (value_max - value_min)
            self._draw_text(cr, f"{value:.0f}", 4, y - 7, size=8, muted=True)
        self.owner._set_source(cr, self.owner.MUTED)
        for index in range(3):
            fraction = index / 2
            x = left + fraction * (right - left)
            timestamp = start + timedelta(seconds=span * fraction)
            self._draw_text(
                cr,
                timestamp.astimezone().strftime("%m-%d %H:%M"),
                min(right - 40, max(left + 40, x)),
                height - 23,
                size=8,
                muted=True,
                centered=True,
            )
        for field, token, dashed, segments in available:
            self.owner._set_source(cr, getattr(self.owner, token))
            cr.set_line_width(1.8 if not dashed else 1.2)
            cr.set_dash([4, 3] if dashed else [])
            for segment in segments:
                if not segment:
                    continue
                if len(segment) == 1:
                    timestamp, value = segment[0]
                    x = left + (timestamp - start).total_seconds() / span * (right - left)
                    y = bottom - (value - value_min) / (value_max - value_min) * (bottom - top)
                    cr.arc(x, y, 2.4, 0, 2 * math.pi)
                    cr.fill()
                    continue
                for index, (timestamp, value) in enumerate(segment):
                    x = left + (timestamp - start).total_seconds() / span * (right - left)
                    y = bottom - (value - value_min) / (value_max - value_min) * (bottom - top)
                    if index == 0:
                        cr.move_to(x, y)
                    else:
                        cr.line_to(x, y)
                cr.stroke()
            cr.set_dash([])
        legend_x = left
        for field, token, dashed in fields:
            self.owner._set_source(cr, getattr(self.owner, token))
            cr.set_line_width(1.6)
            cr.set_dash([3, 2] if dashed else [])
            cr.move_to(legend_x, 10)
            cr.line_to(legend_x + 12, 10)
            cr.stroke()
            cr.set_dash([])
            label = self.owner.labels[f"timeline_{field}"]
            self._draw_text(cr, label, legend_x + 17, 4, size=8, muted=True)
            layout = self.window.create_pango_layout(label)
            layout.set_font_description(self.owner.Pango.FontDescription("Sans 8"))
            label_width, _label_height = layout.get_pixel_size()
            legend_x += 25 + label_width
        return False

    def _draw_text(
        self,
        cr: Any,
        text: str,
        x: float,
        y: float,
        *,
        size: int = 9,
        muted: bool = False,
        centered: bool = False,
    ) -> None:
        layout = self.window.create_pango_layout(str(text))
        layout.set_font_description(self.owner.Pango.FontDescription(f"Sans {size}"))
        if centered:
            text_width, _text_height = layout.get_pixel_size()
            x -= text_width / 2
        self.owner._set_source(cr, self.owner.MUTED if muted else self.owner.TEXT)
        cr.move_to(x, y)
        self.owner.PangoCairo.show_layout(cr, layout)

    def _key_press(self, _widget: Any, event: Any) -> bool:
        if event.keyval == self.owner.Gdk.KEY_Escape:
            self.window.destroy()
            return True
        return False

    def _destroyed(self, *_args: Any) -> None:
        if self.owner.timeline_window is self:
            self.owner.timeline_window = None


class GtkPrintHistory:
    """Scrollable local print log with a summary and explicit clear action."""

    CHART_DAYS = 14
    CHART_PERIODS = (14, 30, 90)

    def __init__(self, owner: Any):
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
        self.chart_expander = self.Gtk.Expander(
            label=owner.labels["history_analytics_period"].format(days=self.CHART_DAYS)
        )
        self.chart_expander.set_expanded(False)
        chart_content = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=6)
        self.chart = self.Gtk.DrawingArea()
        self.chart.set_size_request(-1, 232)
        self.chart.connect("draw", self._draw_history)
        self.chart.set_has_tooltip(True)
        self.chart.connect("query-tooltip", self._history_chart_tooltip)
        self.chart.get_accessible().set_name(owner.labels["history_analytics_period"].format(days=self.CHART_DAYS))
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

        self._chart_selection: tuple[datetime.date, datetime.date] | None = None
        self._chart_period_days = self.CHART_DAYS
        self._updating_filters = False
        self._filtered_records: tuple[PrintRecord, ...] = ()
        filters = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=6)
        self.filters_expander = self.Gtk.Expander(label=owner.labels["history_filters"])
        self.filters_expander.set_expanded(False)
        filter_grid = self.Gtk.Grid(column_spacing=8, row_spacing=6)
        period_label = self.Gtk.Label(label=owner.labels["history_period"], xalign=0)
        self.since_entry = self.Gtk.Entry()
        self.since_entry.set_placeholder_text(owner.labels["history_date_format"])
        self.since_entry.set_width_chars(12)
        self.since_entry.get_accessible().set_name(owner.labels["history_since"])
        until_label = self.Gtk.Label(label=owner.labels["history_to"], xalign=0)
        self.until_entry = self.Gtk.Entry()
        self.until_entry.set_placeholder_text(owner.labels["history_date_format"])
        self.until_entry.set_width_chars(12)
        self.until_entry.get_accessible().set_name(owner.labels["history_until"])
        filter_grid.attach(period_label, 0, 0, 1, 1)
        filter_grid.attach(self.since_entry, 1, 0, 1, 1)
        filter_grid.attach(until_label, 2, 0, 1, 1)
        filter_grid.attach(self.until_entry, 3, 0, 1, 1)

        outcome_label = self.Gtk.Label(label=owner.labels["history_result"], xalign=0)
        self.outcome_combo = self.Gtk.ComboBoxText()
        self.outcome_combo.append("", owner.labels["history_any_outcome"])
        for outcome in ("completed", "cancelled", "failed", "interrupted"):
            self.outcome_combo.append(outcome, owner.labels[f"history_{outcome}"])
        self.outcome_combo.set_active(0)
        self.outcome_combo.get_accessible().set_name(owner.labels["history_result"])
        material_label = self.Gtk.Label(label=owner.labels["history_material"], xalign=0)
        self.material_combo = self.Gtk.ComboBoxText()
        self.material_combo.append("", owner.labels["history_any_material"])
        self.material_combo.set_active(0)
        self.material_combo.get_accessible().set_name(owner.labels["history_material"])
        filter_grid.attach(outcome_label, 0, 1, 1, 1)
        filter_grid.attach(self.outcome_combo, 1, 1, 1, 1)
        filter_grid.attach(material_label, 2, 1, 1, 1)
        filter_grid.attach(self.material_combo, 3, 1, 1, 1)

        search_label = self.Gtk.Label(label=owner.labels["history_job"], xalign=0)
        self.job_entry = self.Gtk.SearchEntry()
        self.job_entry.set_placeholder_text(owner.labels["history_job_search"])
        self.job_entry.set_hexpand(True)
        self.job_entry.get_accessible().set_name(owner.labels["history_job_search"])
        filter_grid.attach(search_label, 0, 2, 1, 1)
        filter_grid.attach(self.job_entry, 1, 2, 3, 1)
        self.filters_expander.add(filter_grid)
        filters.pack_start(self.filters_expander, False, False, 0)

        self.chart_day_combo = self.Gtk.ComboBoxText()
        self.chart_day_combo.get_accessible().set_name(owner.labels["history_chart_pick_interval"])
        self.chart_day_combo.set_tooltip_text(owner.labels["history_chart_pick_interval"])
        day_row = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        period_label = self.Gtk.Label(label=owner.labels["history_chart_period_label"], xalign=0)
        self.chart_period_combo = self.Gtk.ComboBoxText()
        for days in self.CHART_PERIODS:
            self.chart_period_combo.append(str(days), owner.labels["history_chart_period_days"].format(days=days))
        self.chart_period_combo.set_active_id(str(self.CHART_DAYS))
        self.chart_period_combo.get_accessible().set_name(owner.labels["history_chart_period_label"])
        day_row.pack_start(period_label, False, False, 0)
        day_row.pack_start(self.chart_period_combo, False, False, 0)
        interval_label = self.Gtk.Label(label=owner.labels["history_chart_pick_interval"], xalign=0)
        day_row.pack_start(interval_label, False, False, 0)
        day_row.pack_start(self.chart_day_combo, False, False, 0)
        chart_content.pack_start(day_row, False, False, 0)
        self.chart.add_events(self.owner.Gdk.EventMask.BUTTON_PRESS_MASK)
        self.chart.connect("button-press-event", self._history_chart_button_press)

        self.filter_count = self.Gtk.Label(xalign=0)
        self.filter_count.get_style_context().add_class("kobra-muted")
        filters.pack_start(self.filter_count, False, False, 0)
        root.pack_start(filters, False, False, 0)

        for widget, signal in (
            (self.since_entry, "changed"),
            (self.until_entry, "changed"),
            (self.outcome_combo, "changed"),
            (self.material_combo, "changed"),
            (self.job_entry, "search-changed"),
        ):
            widget.connect(signal, self._filter_changed)
        self.chart_day_combo.connect("changed", self._chart_day_changed)
        self.chart_period_combo.connect("changed", self._chart_period_changed)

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
        self.export_button = self.Gtk.Button(label=owner.labels["history_export_selected"])
        self.export_button.get_style_context().add_class("kobra-secondary")
        self.export_button.connect("clicked", self._export_filtered)
        actions.pack_start(self.export_button, False, False, 0)
        self.reset_filters_button = self.Gtk.Button(label=owner.labels["history_reset_filters"])
        self.reset_filters_button.get_style_context().add_class("kobra-secondary")
        self.reset_filters_button.connect("clicked", self._reset_filters)
        actions.pack_start(self.reset_filters_button, False, False, 0)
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

    def _filter_changed(self, widget: Any, *_args: Any) -> None:
        if not self._updating_filters:
            if widget in (self.since_entry, self.until_entry):
                self._chart_selection = None
                self._updating_filters = True
                self.chart_day_combo.set_active(0)
                self._updating_filters = False
            self.refresh()

    def _chart_period_changed(self, combo: Any) -> None:
        if self._updating_filters:
            return
        try:
            self._chart_period_days = int(combo.get_active_id() or self.CHART_DAYS)
        except ValueError:
            self._chart_period_days = self.CHART_DAYS
        self._chart_selection = None
        self._updating_filters = True
        self.since_entry.set_text("")
        self.until_entry.set_text("")
        self.chart_day_combo.set_active(0)
        self._updating_filters = False
        self.refresh()

    def _chart_day_changed(self, combo: Any) -> None:
        if self._updating_filters:
            return
        interval_text = combo.get_active_id()
        if not interval_text or interval_text == "all":
            self._chart_selection = None
            self._updating_filters = True
            self.since_entry.set_text("")
            self.until_entry.set_text("")
            self._updating_filters = False
            self.refresh()
            return
        try:
            start_text, end_text = interval_text.split("/", maxsplit=1)
            start = datetime.fromisoformat(start_text).date()
            end = datetime.fromisoformat(end_text).date()
        except (ValueError, TypeError):
            return
        self._chart_selection = (start, end)
        self._updating_filters = True
        self.since_entry.set_text(start.isoformat())
        self.until_entry.set_text(end.isoformat())
        self._updating_filters = False
        self.filters_expander.set_expanded(True)
        self.refresh()

    def _history_chart_button_press(self, area: Any, event: Any) -> bool:
        if event.button != 1:
            return False
        width = area.get_allocated_width()
        plot_left, plot_right = 122, width - 18
        if not plot_left <= event.x < plot_right:
            return False
        parsed = self._parse_chart_records(self.owner.history_store.records)
        dated = [item[1] for item in parsed if item[1] is not None]
        if not dated:
            return False
        buckets = self._chart_buckets(max(dated), self._chart_period_days)
        step = (plot_right - plot_left) / len(buckets)
        index = int((event.x - plot_left) / step)
        if not 0 <= index < len(buckets):
            return False
        start, end = buckets[index]
        self.chart_day_combo.set_active_id(f"{start.isoformat()}/{end.isoformat()}")
        return True

    @staticmethod
    def _local_date_boundary(value: str, *, end: bool) -> datetime | None:
        if not value.strip():
            return None
        day = datetime.strptime(value.strip(), "%Y-%m-%d").date()
        boundary = datetime.combine(day, datetime.max.time() if end else datetime.min.time()).astimezone()
        return boundary.astimezone(datetime.now().astimezone().tzinfo)

    def _selected_records(self, records: tuple[PrintRecord, ...]) -> tuple[PrintRecord, ...] | None:
        try:
            since = self._local_date_boundary(self.since_entry.get_text(), end=False)
            until = self._local_date_boundary(self.until_entry.get_text(), end=True)
        except ValueError:
            self.filter_count.set_text(self.owner.labels["history_filter_invalid_date"])
            return None
        if since is not None and until is not None and since > until:
            self.filter_count.set_text(self.owner.labels["history_filter_invalid_range"])
            return None
        selected = filter_history_records(
            records,
            since=since,
            until=until,
            outcome=self.outcome_combo.get_active_id() or "",
            material=self.material_combo.get_active_id() or "",
            job=self.job_entry.get_text().strip(),
        )
        return selected

    def _reset_filters(self, *_args: Any) -> None:
        self._chart_selection = None
        self._updating_filters = True
        self.since_entry.set_text("")
        self.until_entry.set_text("")
        self.outcome_combo.set_active(0)
        self.material_combo.set_active(0)
        self.job_entry.set_text("")
        self.chart_day_combo.set_active(0)
        self._updating_filters = False
        self.refresh()

    def _export_filtered(self, *_args: Any) -> None:
        records = self._selected_records(self.owner.history_store.records)
        if records is None:
            return
        dialog = self.Gtk.FileChooserDialog(
            title=self.owner.labels["history_export_title"],
            transient_for=self.window,
            action=self.Gtk.FileChooserAction.SAVE,
        )
        dialog.add_buttons(
            self.owner.labels["history_close"],
            self.Gtk.ResponseType.CANCEL,
            self.owner.labels["history_export_selected"],
            self.Gtk.ResponseType.ACCEPT,
        )
        dialog.set_do_overwrite_confirmation(True)
        dialog.set_current_name(f"print-history-{datetime.now().astimezone():%Y-%m-%d}.csv")
        try:
            if dialog.run() == self.Gtk.ResponseType.ACCEPT:
                filename = dialog.get_filename()
                if filename:
                    export_history_csv(Path(filename), records)
                    self.filter_count.set_text(self.owner.labels["history_export_complete"].format(count=len(records)))
        except (OSError, ValueError) as exc:
            LOGGER.warning("Cannot export filtered print history: %s", type(exc).__name__)
            self.filter_count.set_text(self.owner.labels["history_export_failed"])
        finally:
            dialog.destroy()

    def _key_press(self, _widget: Any, event: Any) -> bool:
        if event.keyval == self.owner.Gdk.KEY_Escape:
            self.window.destroy()
            return True
        return False

    def _format_record(self, record: PrintRecord) -> str:
        labels = self.owner.labels
        result = labels[f"history_{record.outcome}"]
        timestamp_label = (
            labels["history_interrupted_at"] if record.outcome == "interrupted" else labels["history_completed_at"]
        )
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
        measured_energy = (
            f"{record.measured_energy_kwh} kWh" if record.measured_energy_kwh else labels["history_unknown"]
        )
        electricity_cost = (
            f"{record.electricity_cost} {record.electricity_currency}"
            if record.electricity_cost and record.electricity_currency
            else labels["history_unknown"]
        )
        material_cost = (
            f"{record.material_cost} {record.material_currency}"
            if record.material_cost and record.material_currency
            else labels["history_unknown"]
        )
        unknown_parts = []
        if not record.electricity_cost or not record.electricity_currency:
            unknown_parts.append(labels["history_electricity_cost"])
        if not record.material_cost or not record.material_currency:
            unknown_parts.append(labels["history_material_cost"])
        return "\n".join(
            (
                f"{labels['history_job']}: {record.job}",
                f"{labels['history_result']}: {result} · {timestamp_label}: {completed} · {progress} · "
                f"{labels['history_source']}: {source}",
                f"{labels['history_duration']}: {self.owner._display_duration(record.print_time)}",
                f"{labels['history_material']}: {record.material} · {labels['history_usage']}: {usage}",
                f"{labels['history_energy']}: {measured_energy} · {labels['history_electricity_cost']}: {electricity_cost}",
                f"{labels['history_material_cost']}: {material_cost} · {labels['history_unknown_costs']}: "
                f"{', '.join(unknown_parts) or labels['history_unknown']}",
                f"{labels['history_feed_slot']}: {feeder}",
                f"{labels['history_printer']}: {record.printer}",
            )
        )

    def _format_summary(self, record: PrintRecord) -> str:
        labels = self.owner.labels
        outcome = labels[f"history_{record.outcome}"]
        timestamp_label = (
            labels["history_interrupted_at"] if record.outcome == "interrupted" else labels["history_completed_at"]
        )
        try:
            completed = datetime.fromisoformat(record.completed_at).astimezone().strftime("%Y-%m-%d %H:%M")
        except ValueError:
            completed = record.completed_at
        return f"{record.job}\n{labels['history_result']}: {outcome} · {timestamp_label}: {completed}"

    @staticmethod
    def _duration_seconds(value: str) -> int | None:
        match = re.fullmatch(r"(?:(\d+)\s+(?:days?|д)\s*,?\s*)?(\d+):([0-5]\d):([0-5]\d)", value.strip(), re.I)
        if match is None:
            return None
        days, hours, minutes, seconds = match.groups()
        return int(days or 0) * 86400 + int(hours) * 3600 + int(minutes) * 60 + int(seconds)

    def _parse_chart_records(
        self, records: list[PrintRecord]
    ) -> list[tuple[PrintRecord, datetime.date | None, int | None, float | None, str | None]]:
        parsed = []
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
        return parsed

    def _format_chart_accessible_summary(self, records: list[PrintRecord]) -> str:
        parsed = self._parse_chart_records(records)
        dated_days = [item[1] for item in parsed if item[1] is not None]
        if not dated_days:
            return self.owner.labels["history_chart_empty"]

        period_days = self._chart_period_days
        start, end, previous_start, previous_end = self._chart_window(max(dated_days), period_days)
        buckets = self._chart_buckets(max(dated_days), period_days)
        undated_count = sum(item[1] is None for item in parsed)
        lines = [
            self.owner.labels["history_chart_accessible_header"].format(
                start=start.isoformat(),
                end=end.isoformat(),
                undated=undated_count,
            )
        ]
        for bucket_start, bucket_end in buckets:
            subset = [item for item in parsed if item[1] is not None and bucket_start <= item[1] <= bucket_end]
            bucket_label = self._chart_bucket_label(bucket_start, bucket_end)
            if not subset:
                lines.append(self.owner.labels["history_chart_accessible_empty_day"].format(date=bucket_label))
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
                    date=bucket_label,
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
        lines.extend(self._format_period_comparison(parsed, start, end, previous_start, previous_end))
        return "\n".join(lines)

    @classmethod
    def _chart_window(
        cls, last_day: datetime.date, period_days: int
    ) -> tuple[datetime.date, datetime.date, datetime.date, datetime.date]:
        end = last_day
        start = end - timedelta(days=period_days - 1)
        previous_end = start - timedelta(days=1)
        previous_start = previous_end - timedelta(days=period_days - 1)
        return start, end, previous_start, previous_end

    @classmethod
    def _chart_buckets(cls, last_day: datetime.date, period_days: int) -> list[tuple[datetime.date, datetime.date]]:
        start, end, _previous_start, _previous_end = cls._chart_window(last_day, period_days)
        buckets = []
        bucket_start = start
        while bucket_start <= end:
            if period_days == cls.CHART_DAYS:
                bucket_end = bucket_start
            else:
                days_until_sunday = 6 - bucket_start.weekday()
                bucket_end = min(end, bucket_start + timedelta(days=days_until_sunday))
            buckets.append((bucket_start, bucket_end))
            bucket_start = bucket_end + timedelta(days=1)
        return buckets

    @staticmethod
    def _chart_bucket_label(start: datetime.date, end: datetime.date) -> str:
        if start == end:
            return start.isoformat()
        return f"{start.isoformat()}–{end.isoformat()}"

    def _period_metrics(
        self,
        parsed: list[tuple[PrintRecord, datetime.date | None, int | None, float | None, str | None]],
        start: datetime.date,
        end: datetime.date,
    ) -> dict[str, Any]:
        subset = [item for item in parsed if item[1] is not None and start <= item[1] <= end]
        durations = [item[2] for item in subset if item[2] is not None]
        grams = [item[3] for item in subset if item[3] is not None and item[4] == "g"]
        millimeters = [item[3] for item in subset if item[3] is not None and item[4] == "mm"]
        return {
            "records": len(subset),
            "duration_count": len(durations),
            "duration_average": sum(durations) / len(durations) if durations else None,
            "grams_count": len(grams),
            "grams_total": sum(grams) if grams else None,
            "mm_count": len(millimeters),
            "mm_total": sum(millimeters) if millimeters else None,
        }

    def _format_period_comparison(
        self,
        parsed: list[tuple[PrintRecord, datetime.date | None, int | None, float | None, str | None]],
        start: datetime.date,
        end: datetime.date,
        previous_start: datetime.date,
        previous_end: datetime.date,
    ) -> list[str]:
        labels = self.owner.labels
        current = self._period_metrics(parsed, start, end)
        previous = self._period_metrics(parsed, previous_start, previous_end)
        lines = []
        for period, heading_key, period_start, period_end in (
            (current, "history_chart_comparison_current", start, end),
            (previous, "history_chart_comparison_previous", previous_start, previous_end),
        ):
            lines.append(
                labels[heading_key].format(
                    start=period_start.isoformat(),
                    end=period_end.isoformat(),
                    records=period["records"],
                )
            )
            metric_lines = []
            for name, value_key, count_key, unit in (
                (labels["history_chart_comparison_duration"], "duration_average", "duration_count", " min"),
                (labels["history_chart_comparison_grams"], "grams_total", "grams_count", " g"),
                (labels["history_chart_comparison_mm"], "mm_total", "mm_count", " mm"),
            ):
                value = period[value_key]
                formatted = (
                    f"{value / 60:.1f}{unit}"
                    if value_key == "duration_average" and value is not None
                    else (f"{value:.1f}{unit}" if value is not None else "—")
                )
                metric_lines.append(
                    labels["history_chart_comparison_metric"].format(
                        name=name,
                        value=formatted,
                        known=period[count_key],
                        total=period["records"],
                    )
                )
            lines.append(" · ".join(metric_lines))

        changes = []
        for name_key, value_key, count_key in (
            ("history_chart_change_jobs", "records", None),
            ("history_chart_change_duration", "duration_average", "duration_count"),
            ("history_chart_change_grams", "grams_total", "grams_count"),
            ("history_chart_change_mm", "mm_total", "mm_count"),
        ):
            current_value = current[value_key]
            previous_value = previous[value_key]
            if count_key is not None and (current[count_key] == 0 or previous[count_key] == 0):
                continue
            if current_value is None or previous_value is None or previous_value <= 0:
                continue
            percent = (current_value - previous_value) * 100 / previous_value
            changes.append(labels[name_key].format(change=f"{percent:+.1f}%"))
        if changes:
            lines.append(labels["history_chart_comparison_change"].format(items=" · ".join(changes)))
        return lines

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
        all_records = tuple(self.owner.history_store.records)
        current_material = self.material_combo.get_active_id() or ""
        parsed_all = self._parse_chart_records(list(all_records))
        dated_chart = sorted({item[1] for item in parsed_all if item[1] is not None})
        chart_days = self._chart_buckets(dated_chart[-1], self._chart_period_days) if dated_chart else []
        self.chart_expander.set_label(
            self.owner.labels["history_analytics_period"].format(days=self._chart_period_days)
        )
        self.chart.get_accessible().set_name(
            self.owner.labels["history_analytics_period"].format(days=self._chart_period_days)
        )
        self._updating_filters = True
        self.material_combo.remove_all()
        self.material_combo.append("", self.owner.labels["history_any_material"])
        for material in sorted(
            {record.material for record in all_records if record.material.strip()}, key=str.casefold
        ):
            self.material_combo.append(material, material)
        self.material_combo.set_active_id(
            current_material if current_material in {r.material for r in all_records} else ""
        )
        self.chart_day_combo.remove_all()
        self.chart_day_combo.append("all", self.owner.labels["history_chart_all_days"])
        for start, end in chart_days:
            bucket_id = f"{start.isoformat()}/{end.isoformat()}"
            self.chart_day_combo.append(bucket_id, self._chart_bucket_label(start, end))
        selected_chart_interval = (
            f"{self._chart_selection[0].isoformat()}/{self._chart_selection[1].isoformat()}"
            if self._chart_selection in chart_days
            else "all"
        )
        self.chart_day_combo.set_active_id(selected_chart_interval)
        self._updating_filters = False

        selected = self._selected_records(all_records)
        records = selected or ()
        self._filtered_records = records
        annotations = self.owner.annotation_store.get_many(record.record_id for record in records)
        timeline_record_ids = self.owner.telemetry_store.sampled_record_ids(record.record_id for record in records)
        if selected is not None:
            self.filter_count.set_text(
                self.owner.labels["history_filter_count"].format(count=len(records), total=len(all_records))
            )
        self.clear_button.set_sensitive(bool(all_records))
        self.clear_button.set_visible(bool(all_records))
        self.export_button.set_sensitive(bool(records))
        self.reset_filters_button.set_sensitive(
            bool(
                self.since_entry.get_text().strip()
                or self.until_entry.get_text().strip()
                or self.outcome_combo.get_active_id()
                or self.material_combo.get_active_id()
                or self.job_entry.get_text().strip()
                or self._chart_selection
            )
        )
        self.history_scrolled.set_visible(bool(all_records))
        dated_records = 0
        for record in all_records:
            try:
                datetime.fromisoformat(record.completed_at)
            except ValueError:
                continue
            dated_records += 1
        self._sync_window_height(bool(all_records))
        self.chart.set_size_request(-1, 232 if dated_records else 72)
        chart_summary = self._format_chart_accessible_summary(list(all_records))
        comparison_summary = self.owner.labels["history_chart_empty"]
        if dated_chart:
            comparison_start, comparison_end, previous_start, previous_end = self._chart_window(
                dated_chart[-1], self._chart_period_days
            )
            comparison_summary = "\n".join(
                self._format_period_comparison(
                    parsed_all, comparison_start, comparison_end, previous_start, previous_end
                )
            )
        self.chart_text_summary.set_text(comparison_summary)
        self.chart.get_accessible().set_description(chart_summary)
        self.summary_text.set_text(
            self._format_summary(records[0])
            if records
            else self.filter_count.get_text()
            if selected is None
            else self.owner.labels["history_filter_no_matches"]
            if all_records
            else self.owner.labels["history_empty"]
        )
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
            all_records,
            printer_key=self.owner._printer_storage_scope(),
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
            records=all_records,
            printer_key=self.owner._printer_storage_scope(),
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
            annotation = annotations.get(record.record_id)
            if annotation is not None and (annotation.note or annotation.tags or annotation.photos):
                parts = []
                if annotation.note:
                    note = annotation.note
                    parts.append(note[:180] + ("…" if len(note) > 180 else ""))
                if annotation.tags:
                    parts.append(" · ".join(f"#{tag}" for tag in annotation.tags))
                if annotation.photos:
                    photo_count_key = (
                        "history_journal_photo_count_one"
                        if len(annotation.photos) == 1
                        else "history_journal_photo_count_many"
                    )
                    parts.append(self.owner.labels[photo_count_key].format(count=len(annotation.photos)))
                owner_note = self.Gtk.Label(label=" · ".join(parts), xalign=0, yalign=0)
                owner_note.set_line_wrap(True)
                owner_note.set_line_wrap_mode(self.owner.Pango.WrapMode.WORD_CHAR)
                owner_note.get_style_context().add_class("kobra-muted")
                card.pack_start(owner_note, False, False, 0)
            journal_button = self.Gtk.Button(label=self.owner.labels["history_journal_edit"])
            journal_button.set_halign(self.Gtk.Align.START)
            journal_button.get_style_context().add_class("kobra-secondary")
            journal_button.connect("clicked", self._edit_annotation, record)
            card.pack_start(journal_button, False, False, 0)
            if record.record_id in timeline_record_ids:
                timeline_button = self.Gtk.Button(label=self.owner.labels["history_timeline_open"])
                timeline_button.set_halign(self.Gtk.Align.START)
                timeline_button.get_style_context().add_class("kobra-secondary")
                timeline_button.connect("clicked", self._open_timeline, record)
                card.pack_start(timeline_button, False, False, 0)
            row.add(card)
            self.listbox.add(row)
        if all_records and selected is not None and not records:
            row = self.Gtk.ListBoxRow()
            label = self.Gtk.Label(label=self.owner.labels["history_filter_no_matches"], xalign=0)
            label.set_line_wrap(True)
            label.set_line_wrap_mode(self.owner.Pango.WrapMode.WORD_CHAR)
            label.get_style_context().add_class("kobra-muted")
            row.add(label)
            self.listbox.add(row)
        self.listbox.show_all()
        return True

    def _open_timeline(self, _button: Any, record: PrintRecord) -> None:
        existing = self.owner.timeline_window
        if existing is not None and existing.record_id == record.record_id:
            existing.window.present()
            return
        if existing is not None:
            existing.window.destroy()
        GtkTelemetryTimeline(self.owner, record)

    def _edit_annotation(self, _button: Any, record: PrintRecord) -> None:
        existing = self.owner.annotation_store.get(record.record_id)
        dialog = self.Gtk.Dialog(
            title=self.owner.labels["history_journal_title"],
            transient_for=self.window,
            modal=True,
        )
        dialog.set_default_size(620, 560)
        dialog.add_button(self.owner.labels["history_close"], self.Gtk.ResponseType.CANCEL)
        dialog.add_button(self.owner.labels["history_journal_save"], self.Gtk.ResponseType.OK)
        add_photo_response = 1001
        dialog.add_button(self.owner.labels["history_journal_add_photo"], add_photo_response)
        content = dialog.get_content_area()
        content.set_spacing(8)
        content.set_border_width(14)

        title = self.Gtk.Label(label=record.job, xalign=0)
        title.set_line_wrap(True)
        title.get_style_context().add_class("kobra-section")
        content.pack_start(title, False, False, 0)
        note_label = self.Gtk.Label(label=self.owner.labels["history_journal_note"], xalign=0)
        content.pack_start(note_label, False, False, 0)
        note_view = self.Gtk.TextView()
        note_view.set_wrap_mode(self.owner.Gtk.WrapMode.WORD_CHAR)
        note_view.get_buffer().set_text(existing.note)
        note_scroll = self.Gtk.ScrolledWindow()
        note_scroll.set_policy(self.Gtk.PolicyType.NEVER, self.Gtk.PolicyType.AUTOMATIC)
        note_scroll.set_size_request(-1, 120)
        note_scroll.add(note_view)
        content.pack_start(note_scroll, True, True, 0)
        tags_label = self.Gtk.Label(label=self.owner.labels["history_journal_tags"], xalign=0)
        content.pack_start(tags_label, False, False, 0)
        tags_entry = self.Gtk.Entry()
        tags_entry.set_text(", ".join(existing.tags))
        tags_entry.set_placeholder_text(self.owner.labels["history_journal_tags_hint"])
        content.pack_start(tags_entry, False, False, 0)

        photo_count_label = self.Gtk.Label(xalign=0)
        photo_count_label.get_style_context().add_class("kobra-muted")
        content.pack_start(photo_count_label, False, False, 0)
        photo_scroll = self.Gtk.ScrolledWindow()
        photo_scroll.set_policy(self.Gtk.PolicyType.NEVER, self.Gtk.PolicyType.AUTOMATIC)
        photo_scroll.set_size_request(-1, 190)
        photo_box = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=6)
        photo_scroll.add(photo_box)
        content.pack_start(photo_scroll, False, True, 0)
        status = self.Gtk.Label(xalign=0)
        status.set_line_wrap(True)
        status.get_style_context().add_class("kobra-muted")
        content.pack_start(status, False, False, 0)

        pending_add: list[Path] = []
        pending_remove: set[str] = set()

        def display_photo(path: Path | None, label: str, remove: Callable[[], None]) -> Any:
            row = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
            image = self.Gtk.Image()
            try:
                if path is None:
                    raise ValueError("unsafe photo path")
                pixbuf = self.owner.GdkPixbuf.Pixbuf.new_from_file_at_scale(str(path), 112, 80, True)
                image.set_from_pixbuf(pixbuf)
            except Exception:
                image.set_from_icon_name("image-x-generic", self.Gtk.IconSize.DIALOG)
            image.get_accessible().set_name(label)
            image.set_size_request(112, 80)
            row.pack_start(image, False, False, 0)
            name = self.Gtk.Label(label=label, xalign=0)
            name.set_ellipsize(self.owner.Pango.EllipsizeMode.MIDDLE)
            name.set_hexpand(True)
            row.pack_start(name, True, True, 0)
            remove_button = self.Gtk.Button(label=self.owner.labels["history_journal_remove_photo"])
            remove_button.get_style_context().add_class("kobra-link")
            remove_button.get_accessible().set_name(self.owner.labels["history_journal_remove_photo"])
            remove_button.connect("clicked", lambda *_args: remove())
            row.pack_end(remove_button, False, False, 0)
            return row

        def render_photos() -> None:
            for child in photo_box.get_children():
                photo_box.remove(child)
            for photo in existing.photos:
                if photo.attachment_id in pending_remove:
                    continue
                try:
                    photo_path = self.owner.annotation_store.photo_path(photo.relative_path)
                except ValueError:
                    photo_path = None
                photo_box.pack_start(
                    display_photo(
                        photo_path,
                        photo.display_name,
                        lambda attachment_id=photo.attachment_id: (
                            pending_remove.add(attachment_id),
                            render_photos(),
                        ),
                    ),
                    False,
                    False,
                    0,
                )
            for source in pending_add:
                photo_box.pack_start(
                    display_photo(
                        source,
                        source.name,
                        lambda target=source: (pending_add.remove(target), render_photos()),
                    ),
                    False,
                    False,
                    0,
                )
            count = len(existing.photos) - len(pending_remove) + len(pending_add)
            photo_count_label.set_text(
                self.owner.labels["history_journal_photo_limit"].format(count=count, maximum=MAX_PHOTOS_PER_RECORD)
            )
            photo_box.show_all()

        render_photos()
        dialog.show_all()
        while True:
            response = dialog.run()
            if response == add_photo_response:
                chooser = self.Gtk.FileChooserDialog(
                    title=self.owner.labels["history_journal_add_photo"],
                    transient_for=dialog,
                    action=self.Gtk.FileChooserAction.OPEN,
                )
                chooser.add_buttons(
                    self.owner.labels["history_close"],
                    self.Gtk.ResponseType.CANCEL,
                    self.owner.labels["history_journal_add_photo"],
                    self.Gtk.ResponseType.ACCEPT,
                )
                chooser.set_select_multiple(True)
                image_filter = self.Gtk.FileFilter()
                image_filter.set_name(self.owner.labels["history_journal_image_filter"])
                image_filter.add_mime_type("image/jpeg")
                image_filter.add_mime_type("image/png")
                chooser.add_filter(image_filter)
                try:
                    if chooser.run() == self.Gtk.ResponseType.ACCEPT:
                        for filename in chooser.get_filenames():
                            source = Path(filename)
                            with source.open("rb") as stream:
                                image_data = stream.read(MAX_PHOTO_BYTES + 1)
                            validate_photo_data(image_data)
                            try:
                                self.owner.GdkPixbuf.Pixbuf.new_from_file_at_scale(str(source), 112, 80, True)
                            except Exception as exc:
                                raise ValueError("photo cannot be decoded") from exc
                            count = len(existing.photos) - len(pending_remove) + len(pending_add)
                            if count >= MAX_PHOTOS_PER_RECORD:
                                raise ValueError(
                                    self.owner.labels["history_journal_photo_limit"].format(
                                        count=count, maximum=MAX_PHOTOS_PER_RECORD
                                    )
                                )
                            pending_add.append(source)
                        status.set_text("")
                        render_photos()
                except (OSError, sqlite3.Error, ValueError) as exc:
                    status.set_text(self.owner.labels["history_journal_error"].format(message=str(exc)))
                finally:
                    chooser.destroy()
                dialog.show_all()
                continue
            if response == self.Gtk.ResponseType.OK:
                start, end = note_view.get_buffer().get_bounds()
                note = note_view.get_buffer().get_text(start, end, True)
                try:
                    self.owner.annotation_store.update(
                        record.record_id,
                        note=note,
                        tags=tags_entry.get_text(),
                        add_photos=pending_add,
                        remove_attachment_ids=pending_remove,
                    )
                except (OSError, sqlite3.Error, ValueError) as exc:
                    status.set_text(self.owner.labels["history_journal_error"].format(message=str(exc)))
                    dialog.show_all()
                    continue
                self.refresh()
            break
        dialog.destroy()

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
        parsed = self._parse_chart_records(self.owner.history_store.records)
        dated = [item[1] for item in parsed if item[1] is not None]
        if not dated:
            self._history_chart_text(area, cr, self.owner.labels["history_chart_empty"], 10, height / 2)
            return False
        last_day = max(dated)
        period_days = self._chart_period_days
        start, end, _previous_start, _previous_end = self._chart_window(last_day, period_days)
        buckets = self._chart_buckets(last_day, period_days)
        period_records = [item for item in parsed if item[1] is not None and start <= item[1] <= end]
        chart_period = {"start": start.isoformat(), "end": end.isoformat()}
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
            subset = period_records
            if section == 0:
                known = len(subset)
                unknown = sum(item[1] is None for item in parsed)
                missing = f"{unknown} ({unknown * 100 / max(1, len(parsed)):.0f}%)"
                title = self.owner.labels[title_key].format(known=known, unknown=missing, **chart_period)
                maxima = max(
                    1,
                    max(
                        (
                            sum(1 for item in subset if bucket_start <= item[1] <= bucket_end)
                            for bucket_start, bucket_end in buckets
                        ),
                        default=0,
                    ),
                )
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
                maxima = max(
                    1,
                    max(
                        (
                            sum(
                                item[3]
                                for item in valid
                                if bucket_start <= item[1] <= bucket_end and item[4] == target_unit
                            )
                            for bucket_start, bucket_end in buckets
                        ),
                        default=0,
                    ),
                )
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
            step = (plot_right - plot_left) / len(buckets)
            bar_width = max(2, step * 0.62)
            for index, (bucket_start, bucket_end) in enumerate(buckets):
                x = plot_left + (index + 0.5) * step
                if (bucket_start, bucket_end) == self._chart_selection:
                    red, green, blue, _alpha = self.owner._hex_rgba(self.owner.ACCENT)
                    cr.set_source_rgba(red, green, blue, 0.12)
                    cr.rectangle(x - step / 2, y0, step, row_height)
                    cr.fill()
                if section == 0:
                    base = chart_bottom
                    for color, outcome in zip(colors, ("completed", "cancelled", "failed")):
                        value = sum(
                            1 for item in subset if bucket_start <= item[1] <= bucket_end and item[0].outcome == outcome
                        )
                        bar_height = (chart_bottom - chart_top) * value / maxima
                        self.owner._set_source(cr, color)
                        cr.rectangle(x - bar_width / 2, base - bar_height, bar_width, bar_height)
                        cr.fill()
                        base -= bar_height
                elif section == 1:
                    values = [
                        item[2] for item in subset if bucket_start <= item[1] <= bucket_end and item[2] is not None
                    ]
                    if values:
                        value = sum(values) / len(values)
                        bar_height = (chart_bottom - chart_top) * (value / 60) / maxima
                        self.owner._set_source(cr, self.owner.ACCENT)
                        cr.rectangle(x - bar_width / 2, chart_bottom - bar_height, bar_width, bar_height)
                        cr.fill()
                else:
                    target_unit = "g" if section == 2 else "mm"
                    values = [
                        item[3]
                        for item in subset
                        if bucket_start <= item[1] <= bucket_end and item[3] is not None and item[4] == target_unit
                    ]
                    if values:
                        value = sum(values)
                        bar_height = (chart_bottom - chart_top) * value / maxima
                        self.owner._set_source(cr, self.owner.ACCENT if section == 2 else self.owner.MUTED)
                        cr.rectangle(x - bar_width / 2, chart_bottom - bar_height, bar_width, bar_height)
                        cr.fill()
                label_every = 1 if len(buckets) <= 5 else 2
                if index % label_every == 0:
                    self._history_chart_text(
                        area,
                        cr,
                        bucket_start.strftime("%m-%d"),
                        x,
                        chart_bottom + 1,
                        size=8,
                        centered=True,
                    )
        return False

    def _history_chart_tooltip(self, area: Any, x: int, y: int, keyboard_mode: bool, tooltip: Any) -> bool:
        if keyboard_mode:
            return False
        width = area.get_allocated_width()
        plot_left, plot_right = 122, width - 18
        if plot_right <= plot_left:
            return False
        row_height = 56
        row = int(y // row_height)
        row_top = row * row_height
        chart_top, chart_bottom = row_top + 22, row_top + row_height - 12
        if row not in range(4) or not chart_top <= y <= chart_bottom or not plot_left <= x < plot_right:
            return False

        parsed = self._parse_chart_records(self.owner.history_store.records)
        dated = [item[1] for item in parsed if item[1] is not None]
        if not dated:
            return False
        buckets = self._chart_buckets(max(dated), self._chart_period_days)
        step = (plot_right - plot_left) / len(buckets)
        bucket_index = min(len(buckets) - 1, int((x - plot_left) / step))
        start, end = buckets[bucket_index]
        bucket_label = self._chart_bucket_label(start, end)
        subset = [item for item in parsed if item[1] is not None and start <= item[1] <= end]

        if row == 0:
            counts = {
                outcome: sum(item[0].outcome == outcome for item in subset)
                for outcome in ("completed", "cancelled", "failed")
            }
            text = self.owner.labels["history_chart_tooltip_jobs"].format(
                date=bucket_label,
                jobs=len(subset),
                completed=counts["completed"],
                cancelled=counts["cancelled"],
                failed=counts["failed"],
            )
        elif row == 1:
            values = [item[2] for item in subset if item[2] is not None]
            average = (
                f"{sum(values) / len(values) / 60:.1f} {self.owner.labels['history_chart_minute_unit']}"
                if values
                else "—"
            )
            text = self.owner.labels["history_chart_tooltip_duration"].format(
                date=bucket_label, value=average, known=len(values), total=len(subset)
            )
        else:
            unit = "g" if row == 2 else "mm"
            values = [item[3] for item in subset if item[3] is not None and item[4] == unit]
            value = f"{sum(values):.1f}" if values else "—"
            key = "history_chart_tooltip_grams" if row == 2 else "history_chart_tooltip_mm"
            text = self.owner.labels[key].format(date=bucket_label, value=value, known=len(values), total=len(subset))

        tooltip.set_text(text)
        return True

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
                self.owner.telemetry_store.clear()
                self.owner.annotation_store.prune(())
            except (OSError, sqlite3.Error, ValueError) as exc:
                LOGGER.warning("Cannot clear print history: %s", exc)
            self.refresh()


class GtkSpoolCatalog:
    """Local spool catalogue, assignment controls, scanner prompt, and labels."""

    def __init__(self, owner: Any):
        self.owner = owner
        self.Gtk = owner.Gtk
        self.shopping_window: GtkSpoolShopping | None = None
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
        self.spoolman_button = self._button(catalogue_actions, "spoolman_action", self._spoolman_dialog)
        root.pack_start(catalogue_actions, False, False, 0)

        shopping_actions = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        self.shopping_button = self._button(shopping_actions, "spool_shopping", self._open_shopping)
        root.pack_start(shopping_actions, False, False, 0)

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
        if self.shopping_window is not None:
            self.shopping_window.destroy()
            self.shopping_window = None
        self.owner.spools_window = None
        self._timer = None

    def _key_press(self, _widget: Any, event: Any) -> bool:
        if event.keyval == self.owner.Gdk.KEY_Escape:
            self.window.destroy()
            return True
        return False

    def _open_shopping(self, *_args: Any) -> None:
        if self.shopping_window is not None:
            self.shopping_window.present()
        else:
            GtkSpoolShopping(self)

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
                printer_key=self.owner._printer_storage_scope(),
            )

        self._run_action(action)

    def _unassign_ace(self, *_args: Any) -> None:
        def action() -> None:
            unit, slot = self._selected_location()
            unassign_spool(unit, slot, self._records(), printer_key=self.owner._printer_storage_scope())

        self._run_action(action)

    def _assign_external(self, *_args: Any) -> None:
        self._run_action(
            lambda: assign_external_spool(
                self.id_entry.get_text(), self._records(), printer_key=self.owner._printer_storage_scope()
            )
        )

    def _unassign_external(self, *_args: Any) -> None:
        self._run_action(lambda: unassign_external_spool(printer_key=self.owner._printer_storage_scope()))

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

    def _spoolman_dialog(self, *_args: Any) -> None:
        labels = self.owner.labels
        dialog = self.Gtk.Dialog(title=labels["spoolman_dialog_title"], transient_for=self.window, modal=True)
        dialog.add_button(labels["history_close"], self.Gtk.ResponseType.CANCEL)
        dialog.add_button(labels["spoolman_action"], self.Gtk.ResponseType.ACCEPT)
        dialog.set_default_size(560, 360)
        content = dialog.get_content_area()
        content.set_spacing(10)
        content.set_border_width(16)
        hint = self.Gtk.Label(label=labels["spoolman_hint"], xalign=0)
        hint.set_line_wrap(True)
        content.pack_start(hint, False, False, 0)
        grid = self.Gtk.Grid(column_spacing=10, row_spacing=8)
        fields = (
            ("spoolman_server", "http://spoolman.local:7912"),
            ("spoolman_remote_id", ""),
            ("spoolman_local_id", ""),
            ("spoolman_currency", ""),
        )
        entries: dict[str, Any] = {}
        for row, (key, placeholder) in enumerate(fields):
            label = self.Gtk.Label(label=labels[key], xalign=0)
            entry = self.Gtk.Entry()
            entry.set_placeholder_text(placeholder)
            entry.set_hexpand(True)
            grid.attach(label, 0, row, 1, 1)
            grid.attach(entry, 1, row, 1, 1)
            entries[key] = entry
        content.pack_start(grid, False, False, 0)
        dialog.show_all()
        response = dialog.run()
        values = {key: entry.get_text().strip() for key, entry in entries.items()}
        dialog.destroy()
        if response != self.Gtk.ResponseType.ACCEPT:
            return
        if values["spoolman_local_id"] and not values["spoolman_remote_id"]:
            self._notify(labels["spoolman_mapping_requires_id"], error=True)
            return
        progress = self.Gtk.MessageDialog(
            transient_for=self.window,
            modal=False,
            message_type=self.Gtk.MessageType.INFO,
            buttons=self.Gtk.ButtonsType.NONE,
            text=labels["spoolman_busy"],
        )
        progress.show_all()
        self.spoolman_button.set_sensitive(False)

        def worker() -> None:
            try:
                remote = fetch_spoolman_spools(values["spoolman_server"])
                result = apply_spoolman_import(
                    remote,
                    values["spoolman_server"],
                    currency=values["spoolman_currency"],
                    remote_id=values["spoolman_remote_id"],
                    local_spool_id=values["spoolman_local_id"],
                )
                error = ""
            except Exception as exc:
                LOGGER.info("Spoolman import failed (%s)", type(exc).__name__)
                result = None
                error = str(exc)
            self.owner.GLib.idle_add(self._spoolman_finished, progress, result, error)

        threading.Thread(target=worker, name="kobra-spoolman-import", daemon=True).start()

    def _spoolman_finished(self, progress: Any, result: dict[str, Any] | None, error: str) -> bool:
        if self.owner._closing or self.owner.spools_window is not self:
            return False
        progress.destroy()
        self.spoolman_button.set_sensitive(True)
        if error or result is None:
            self._notify(f"{self.owner.labels['spoolman_failed']}: {error}", error=True)
            return False
        labels = self.owner.labels
        message = labels["spoolman_result"].format(
            created=result["created"],
            refreshed=result["refreshed"],
            archived=result["skipped_archived"],
            conflicts=len(result["conflicts"]),
            discrepancies=len(result["discrepancies"]),
        )
        for item in result["discrepancies"]:
            if item["kind"] == "price":
                message += "\n" + labels["spoolman_price_discrepancy"].format(
                    local=item["local_price"], external=item["external_price"], currency=item["currency"]
                )
            else:
                message += "\n" + labels["spoolman_discrepancy"].format(
                    local=item["local_remaining_grams"], external=item["external_remaining_grams"]
                )
        for conflict in result["conflicts"]:
            message += f"\n{conflict}"
        self._notify(message)
        self.owner._check_low_spool_notifications(force=True)
        self.refresh()
        return False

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
                printer_key=self.owner._printer_storage_scope(),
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
                    printer_key=self.owner._printer_storage_scope(),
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
                printer_key=self.owner._printer_storage_scope(),
            )

        self._run_action(action)

    def refresh(self) -> bool:
        if self.owner._closing or self.owner.spools_window is not self:
            return False
        for child in self.listbox.get_children():
            self.listbox.remove(child)
        spools = list_spools(
            records=self._records(),
            printer_key=self.owner._printer_storage_scope(),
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
            external_snapshot = item.get("external_snapshot")
            if isinstance(external_snapshot, dict):
                external_remaining = external_snapshot.get("remaining_grams")
                try:
                    external_value = float(external_remaining) if external_remaining is not None else None
                except (TypeError, ValueError, OverflowError):
                    external_value = None
                external_display = f"{external_value:.1f} g" if external_value is not None else "—"
                external_initial = external_snapshot.get("initial_grams")
                try:
                    initial_value = float(external_initial) if external_initial is not None else None
                except (TypeError, ValueError, OverflowError):
                    initial_value = None
                initial_display = f"{initial_value:.1f} g" if initial_value is not None else "—"
                text += "\n" + self.owner.labels["spoolman_snapshot"].format(
                    spool_id=external_snapshot.get("external_id", "?"),
                    remaining=external_display,
                    initial=initial_display,
                    observed=external_snapshot.get("observed_at", ""),
                )
                external_price = external_snapshot.get("price_amount")
                if external_price is not None:
                    external_currency = (
                        external_snapshot.get("price_currency") or self.owner.labels["spoolman_currency_unknown"]
                    )
                    text += f"\n{self.owner.labels['spoolman_price']}: {external_price} {external_currency}"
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


class GtkSpoolShopping:
    """Editable material minima with conservative inventory and slicer estimates."""

    def __init__(self, catalogue: GtkSpoolCatalog):
        self.catalogue = catalogue
        self.owner = catalogue.owner
        self.Gtk = self.owner.Gtk
        self.project_statistics: dict[str, Any] | None = None
        self.window = self.Gtk.Window(type=self.Gtk.WindowType.TOPLEVEL)
        self.window.set_name("kobra-spool-shopping-list")
        self.window.get_style_context().add_class("kobra-window")
        self.window.set_title(self.owner.labels["spool_shopping_title"])
        self.window.set_default_size(780, 700)
        self.window.set_size_request(600, 440)
        self.window.set_resizable(True)
        self.window.set_transient_for(catalogue.window)
        self.owner._set_keep_above(self.window, True)
        self.window.connect("destroy", self._destroyed)
        self.window.connect("key-press-event", self._key_press)
        catalogue.shopping_window = self

        root = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=8)
        root.set_border_width(16)
        header = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        title = self.Gtk.Label(label=self.owner.labels["spool_shopping_title"], xalign=0)
        title.get_style_context().add_class("kobra-title")
        header.pack_start(title, True, True, 0)
        close = self.Gtk.Button(label=self.owner.labels["history_close"])
        close.get_style_context().add_class("kobra-link")
        close.connect("clicked", lambda *_args: self.window.destroy())
        header.pack_end(close, False, False, 0)
        root.pack_start(header, False, False, 0)

        intro = self.Gtk.Label(label=self.owner.labels["spool_shopping_intro"], xalign=0)
        intro.set_line_wrap(True)
        intro.get_style_context().add_class("kobra-muted")
        root.pack_start(intro, False, False, 0)

        editor = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=6)
        editor.get_style_context().add_class("kobra-panel")
        grid = self.Gtk.Grid(column_spacing=8, row_spacing=6)
        self.material_entry = self.Gtk.Entry()
        self.material_entry.set_width_chars(16)
        self.color_entry = self.Gtk.Entry()
        self.color_entry.set_width_chars(16)
        self.minimum_entry = self.Gtk.Entry()
        self.minimum_entry.set_width_chars(12)
        for column, key in enumerate(("spool_material", "spool_color", "spool_shopping_minimum")):
            field_label = self.Gtk.Label(label=self.owner.labels[key], xalign=0)
            field_label.get_style_context().add_class("kobra-muted")
            grid.attach(field_label, column, 0, 1, 1)
        grid.attach(self.material_entry, 0, 1, 1, 1)
        grid.attach(self.color_entry, 1, 1, 1, 1)
        grid.attach(self.minimum_entry, 2, 1, 1, 1)
        save = self.Gtk.Button(label=self.owner.labels["spool_shopping_minimum_save"])
        save.get_style_context().add_class("kobra-secondary")
        save.connect("clicked", self._save_minimum)
        self.minimum_save_button = save
        grid.attach(save, 3, 1, 1, 1)
        editor.pack_start(grid, False, False, 0)
        hint = self.Gtk.Label(label=self.owner.labels["spool_shopping_minimum_hint"], xalign=0)
        hint.set_line_wrap(True)
        hint.get_style_context().add_class("kobra-muted")
        editor.pack_start(hint, False, False, 0)
        self.status = self.Gtk.Label(xalign=0)
        self.status.set_line_wrap(True)
        self.status.get_style_context().add_class("kobra-muted")
        editor.pack_start(self.status, False, False, 0)
        root.pack_start(editor, False, False, 0)

        project_box = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=6)
        project_actions = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        choose_project = self.Gtk.Button(label=self.owner.labels["spool_shopping_choose_3mf"])
        choose_project.get_style_context().add_class("kobra-secondary")
        choose_project.connect("clicked", self._choose_project)
        project_actions.pack_start(choose_project, False, False, 0)
        clear_project = self.Gtk.Button(label=self.owner.labels["spool_shopping_clear_3mf"])
        clear_project.get_style_context().add_class("kobra-link")
        clear_project.connect("clicked", self._clear_project)
        project_actions.pack_start(clear_project, False, False, 0)
        self.plate_combo = self.Gtk.ComboBoxText()
        self.plate_combo.set_name("kobra-shopping-plate")
        self.plate_combo.append("", self.owner.labels["spool_shopping_no_plate"])
        self.plate_combo.set_active_id("")
        self.plate_combo.set_sensitive(False)
        self.plate_combo.connect("changed", self._refresh_estimate)
        project_actions.pack_end(self.plate_combo, False, False, 0)
        project_box.pack_start(project_actions, False, False, 0)
        self.project_summary = self.Gtk.Label(xalign=0)
        self.project_summary.set_line_wrap(True)
        self.project_summary.get_style_context().add_class("kobra-muted")
        project_box.pack_start(self.project_summary, False, False, 0)
        self.estimate_list = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=2)
        project_box.pack_start(self.estimate_list, False, False, 0)
        root.pack_start(project_box, False, False, 0)

        self.listbox = self.Gtk.ListBox()
        self.listbox.set_selection_mode(self.Gtk.SelectionMode.NONE)
        self.empty_state = self.Gtk.Label(label=self.owner.labels["spool_shopping_empty"], xalign=0)
        self.empty_state.set_line_wrap(True)
        self.empty_state.get_style_context().add_class("kobra-empty-state")
        root.pack_start(self.empty_state, False, False, 0)
        scrolled = self.Gtk.ScrolledWindow()
        scrolled.set_policy(self.Gtk.PolicyType.NEVER, self.Gtk.PolicyType.AUTOMATIC)
        scrolled.set_shadow_type(self.Gtk.ShadowType.NONE)
        scrolled.add(self.listbox)
        root.pack_start(scrolled, True, True, 0)

        actions = self.Gtk.Box(orientation=self.Gtk.Orientation.HORIZONTAL, spacing=8)
        export_button = self.Gtk.Button(label=self.owner.labels["spool_shopping_export"])
        export_button.get_style_context().add_class("kobra-primary")
        export_button.connect("clicked", self._export)
        actions.pack_end(export_button, False, False, 0)
        root.pack_end(actions, False, False, 0)

        self.window.add(root)
        self._shopping_rows: tuple[dict[str, Any], ...] = ()
        self._estimate_rows: tuple[dict[str, Any], ...] = ()
        self.refresh()
        self.window.show_all()
        self._timer = self.owner.GLib.timeout_add(3000, self.refresh)

    def _destroyed(self, *_args: Any) -> None:
        if self.catalogue.shopping_window is self:
            self.catalogue.shopping_window = None
        timer = getattr(self, "_timer", None)
        if timer is not None:
            self.owner.GLib.source_remove(timer)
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

    def _save_minimum(self, *_args: Any) -> None:
        labels = self.owner.labels
        try:
            material = self.material_entry.get_text().strip()
            color = self.color_entry.get_text().strip()
            amount = float(self.minimum_entry.get_text().strip().replace(",", "."))
            set_material_minimum(material, color, amount)
        except (ValueError, TypeError, OverflowError) as exc:
            LOGGER.info("Cannot save spool minimum (%s)", type(exc).__name__)
            self.status.set_text(labels["spool_shopping_save_error"])
            return
        self.status.set_text(labels["spool_shopping_minimum_saved"])
        self.refresh()
        self.catalogue.refresh()

    def _choose_project(self, *_args: Any) -> None:
        dialog = self.Gtk.FileChooserDialog(
            title=self.owner.labels["spool_shopping_choose_3mf"],
            transient_for=self.window,
            action=self.Gtk.FileChooserAction.OPEN,
        )
        dialog.add_buttons(
            self.owner.labels["history_close"],
            self.Gtk.ResponseType.CANCEL,
            self.owner.labels["spool_shopping_choose_3mf"],
            self.Gtk.ResponseType.ACCEPT,
        )
        file_filter = self.Gtk.FileFilter()
        file_filter.set_name("3MF")
        file_filter.add_pattern("*.3mf")
        file_filter.add_pattern("*.3MF")
        dialog.add_filter(file_filter)
        response = dialog.run()
        filename = dialog.get_filename() if response == self.Gtk.ResponseType.ACCEPT else None
        dialog.destroy()
        if not filename:
            return
        statistics = inspect_3mf_statistics(Path(filename))
        plates = statistics.get("plates", ())
        if not plates:
            self.project_statistics = None
            self._set_plate_options(())
            self._estimate_rows = ()
            for child in self.estimate_list.get_children():
                self.estimate_list.remove(child)
            self.project_summary.set_text(self.owner.labels["spool_shopping_project_missing"])
            return
        self.project_statistics = statistics
        self._set_plate_options(plates)
        self.project_summary.set_text(self.owner.labels["spool_shopping_project_none"])
        self._refresh_estimate()

    def _set_plate_options(self, plates: Any) -> None:
        self.plate_combo.remove_all()
        self.plate_combo.append("", self.owner.labels["spool_shopping_no_plate"])
        for plate in plates:
            number = plate.get("plate")
            if isinstance(number, int):
                self.plate_combo.append(str(number), f"{self.owner.labels['spool_shopping_plate']} {number}")
        self.plate_combo.set_active_id("")
        self.plate_combo.set_sensitive(bool(plates))

    def _clear_project(self, *_args: Any) -> None:
        self.project_statistics = None
        self._set_plate_options(())
        self._refresh_estimate()

    def _refresh_estimate(self, *_args: Any) -> None:
        for child in self.estimate_list.get_children():
            self.estimate_list.remove(child)
        active_plate = self.plate_combo.get_active_id()
        plate_number = int(active_plate) if active_plate else None
        self._estimate_rows = (
            project_estimate_rows(self.project_statistics, plate_number)
            if self.project_statistics is not None and plate_number is not None
            else ()
        )
        if self.project_statistics is None:
            self.project_summary.set_text(self.owner.labels["spool_shopping_project_none"])
        elif plate_number is None:
            self.project_summary.set_text(self.owner.labels["spool_shopping_project_none"])
        elif not self._estimate_rows:
            self.project_summary.set_text(self.owner.labels["spool_shopping_project_missing"])
        else:
            self.project_summary.set_text(
                self.owner.labels["spool_shopping_project_ready"].format(
                    file=self.project_statistics.get("file", ""), plate=plate_number
                )
            )
            for estimate in self._estimate_rows:
                estimate_label = (
                    self.owner.labels["spool_shopping_plate_total"]
                    if estimate.get("scope") == "plate_total"
                    else self.owner.labels["spool_shopping_filament"]
                )
                label = self.Gtk.Label(
                    label=estimate_label.format(
                        id=estimate.get("filament_id"),
                        quantity=estimate["quantity"],
                        unit=estimate["unit"],
                    ),
                    xalign=0,
                )
                label.set_line_wrap(True)
                label.get_style_context().add_class("kobra-detail-text")
                self.estimate_list.pack_start(label, False, False, 0)
            self.estimate_list.show_all()

    def _format_shopping_row(self, item: dict[str, Any]) -> str:
        labels = self.owner.labels
        lines = [
            f"{item['material']} · {item['color']}",
            labels["spool_shopping_stock_line"].format(known=item["known_stock_grams"], minimum=item["minimum_grams"]),
        ]
        if item["remaining_sources"]:
            source_labels = {
                "estimate": labels["spool_estimated"],
                "last_saved": labels["spool_last_saved"],
                "manual": labels["spool_manual"],
                "external_untracked": labels["spool_shopping_source_external"],
            }
            sources = [
                source_labels.get(source, labels["spool_shopping_source_unknown"])
                for source in item["remaining_sources"]
            ]
            lines.append(labels["spool_shopping_sources"].format(sources=", ".join(sources)))
        if item["status"] == "met":
            lines.append(labels["spool_shopping_met"])
        elif item["status"] == "short":
            lines.append(labels["spool_shopping_short"].format(grams=item["shortage_grams"]))
        else:
            lines.append(
                labels["spool_shopping_unknown"].format(
                    grams=item["known_gap_grams"], count=item["unknown_spool_count"]
                )
            )
        for reference in item["price_references"]:
            lines.append(
                labels["spool_shopping_price"].format(
                    currency=reference["currency"],
                    total=reference["estimated_total"],
                    packs=reference["package_count"],
                    package=reference["package_grams"],
                )
            )
        if item["price_references"]:
            lines.append(labels["spool_shopping_price_note"])
        return "\n".join(lines)

    def refresh(self) -> bool:
        if self.owner._closing or self.catalogue.shopping_window is not self:
            return False
        spools = list_spools(
            records=self.owner.history_store.records,
            printer_key=self.owner._printer_storage_scope(),
            low_threshold_grams=self.owner.args.spool_low_threshold_grams,
        )
        self._shopping_rows = build_shopping_list(spools, list_material_minimums())
        for child in self.listbox.get_children():
            self.listbox.remove(child)
        for item in self._shopping_rows:
            row = self.Gtk.ListBoxRow()
            card = self.Gtk.Box(orientation=self.Gtk.Orientation.VERTICAL, spacing=4)
            card.get_style_context().add_class("kobra-panel")
            card.get_style_context().add_class("kobra-spool-card")
            label = self.Gtk.Label(label=self._format_shopping_row(item), xalign=0, yalign=0)
            label.set_line_wrap(True)
            label.set_line_wrap_mode(self.owner.Pango.WrapMode.WORD_CHAR)
            label.set_selectable(True)
            label.get_style_context().add_class("kobra-detail-text")
            card.pack_start(label, False, False, 0)
            row.add(card)
            self.listbox.add(row)
        self.empty_state.set_visible(not self._shopping_rows)
        self.empty_state.set_no_show_all(bool(self._shopping_rows))
        self.listbox.set_visible(bool(self._shopping_rows))
        self.listbox.set_no_show_all(not bool(self._shopping_rows))
        self.listbox.show_all()
        return True

    def _export(self, *_args: Any) -> None:
        dialog = self.Gtk.FileChooserDialog(
            title=self.owner.labels["spool_shopping_export_title"],
            transient_for=self.window,
            action=self.Gtk.FileChooserAction.SAVE,
        )
        dialog.add_buttons(
            self.owner.labels["history_close"],
            self.Gtk.ResponseType.CANCEL,
            self.owner.labels["spool_shopping_export"],
            self.Gtk.ResponseType.ACCEPT,
        )
        dialog.set_do_overwrite_confirmation(True)
        dialog.set_current_name("filament-shopping-list.csv")
        response = dialog.run()
        filename = dialog.get_filename() if response == self.Gtk.ResponseType.ACCEPT else None
        dialog.destroy()
        if not filename:
            return
        try:
            export_shopping_csv(Path(filename), self._shopping_rows, self._estimate_rows)
            self.status.set_text(self.owner.labels["spool_shopping_export_done"])
        except (OSError, ValueError, TypeError) as exc:
            LOGGER.warning("Cannot export filament shopping list (%s)", type(exc).__name__)
            self.status.set_text(self.owner.labels["spool_shopping_export_failed"])
        return True
