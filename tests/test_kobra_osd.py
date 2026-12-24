import unittest
import asyncio
import io
import json
import queue
import threading
from datetime import date, datetime, timedelta
import time
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import patch

from config import config_from_mapping, load_settings, migrate_settings, save_settings, setting_default
from camera import CAMERA_QUALITY_MODES, CameraStream
from localization import SETTINGS_TEXT
from kobra_osd import (
    GTK_CSS,
    GtkOSD,
    GtkPrintHistory,
    GtkTelemetryDetails,
    OSD,
    UI_TEXT,
    ReconnectBackoff,
    CloudMonitor,
    Snapshot,
    build_camera_command,
    ace_data,
    ace_details,
    ace_statuses,
    ace_temperatures,
    cloud_snapshot,
    build_parser,
    duration,
    fan_text,
    find_slicer_token,
    filament_color,
    filament_material,
    format_telemetry_details,
    gtk_css_for_palette,
    _gradient_color_samples,
    lan_status,
    lan_snapshot,
    pick,
    printer_display_name,
    progress_value,
    put_latest,
    redact_message,
    read_ppm_frame,
    temp,
    temp_pair,
)
from domain import DeviceError, TelemetryEvent, filament_color_group, report_event
from eta_estimator import EtaEstimate
from worker_runtime import WorkerController, WorkerState
from observability import RuntimeMetrics
from ui_tokens import ThemePalette


class FormattingTests(unittest.TestCase):
    def test_inline_command_ignores_duplicate_click_while_one_is_pending(self):
        frontend = SimpleNamespace(_command_in_flight=True)

        GtkOSD._send_inline_command(frontend, "pause", {})

    def test_inline_action_state_requires_an_explicit_unambiguous_phase(self):
        cases = (
            (Snapshot(status="Печать", phase="printing"), "printing"),
            (Snapshot(status="Пауза", phase="paused"), "paused"),
            (Snapshot(status="PRINTING"), "printing"),
            (Snapshot(status="Занят", phase="unknown"), "unknown"),
            (Snapshot(status="Печать", phase="printing", error_message="printer fault"), "printing_error"),
            (Snapshot(status="Ошибка", phase="failed"), "failed"),
            (Snapshot(status="Завершено", phase="finished"), "finished"),
        )
        for snapshot, expected in cases:
            with self.subTest(snapshot=snapshot):
                self.assertEqual(GtkOSD._control_print_state(snapshot), expected)

    def test_live_chart_text_alternative_reports_ranges_and_targets(self):
        app = object.__new__(GtkOSD)
        app.labels = UI_TEXT["en"]
        app.args = SimpleNamespace(poll=15)
        now = time.monotonic()
        app._live_samples = [
            (now - 30, 200.0, 210.0, 60.0, 65.0, 20.0),
            (now - 10, 220.0, 230.0, 70.0, 75.0, 35.0),
        ]

        thermal, progress = app._live_chart_summaries()

        self.assertIn("Nozzle: latest 220 °C; target 230 °C; range over 40 min 200–220 °C", thermal)
        self.assertIn("Bed: latest 70 °C; target 75 °C; range over 40 min 60–70 °C", thermal)
        self.assertIn("Samples: 2 · data gaps longer than 45 s: 0", thermal)
        self.assertIn("Print progress: latest 35%; range over 40 min 20–35%", progress)

    def test_live_chart_text_alternative_reports_missing_intervals(self):
        app = object.__new__(GtkOSD)
        app.labels = UI_TEXT["en"]
        app.args = SimpleNamespace(poll=15)
        now = time.monotonic()
        app._live_samples = [
            (now - 100, 200.0, 210.0, 60.0, 65.0, 20.0),
            (now - 20, 220.0, 230.0, 70.0, 75.0, 35.0),
        ]

        thermal, _progress = app._live_chart_summaries()

        self.assertIn("data gaps longer than 45 s: 1", thermal)

    def test_live_chart_tooltip_uses_observed_values_and_skips_gaps(self):
        app = object.__new__(GtkOSD)
        app.labels = UI_TEXT["en"]
        app.args = SimpleNamespace(poll=15)
        now = time.monotonic()
        app._live_samples = [
            (now - 100, 200.0, 210.0, 60.0, 65.0, 20.0, "printing"),
            (now - 10, 220.0, 230.0, 70.0, 75.0, 35.0, "printing"),
        ]
        view = object.__new__(GtkTelemetryDetails)
        view.owner = app
        area = SimpleNamespace(get_allocated_width=lambda: 528, get_allocated_height=lambda: 152)
        tooltip = SimpleNamespace(text="", set_text=lambda text: setattr(tooltip, "text", text))

        shown = view._chart_tooltip(area, 518, 40, False, tooltip, "thermal")
        self.assertTrue(shown)
        self.assertIn("Nozzle · now: 220 °C; target 230 °C", tooltip.text)
        progress_shown = view._chart_tooltip(area, 518, 50, False, tooltip, "progress")
        self.assertTrue(progress_shown)
        self.assertIn("Print progress · now: 35%; stage: Printing", tooltip.text)

        in_gap = view._chart_tooltip(area, 507, 40, False, tooltip, "thermal")
        self.assertFalse(in_gap)

    def test_eta_warmup_message_is_hidden_and_numeric_range_moves_to_eta_card(self):
        app = object.__new__(GtkOSD)
        app.labels = UI_TEXT["ru"]
        app._display_duration = lambda value: value
        app._eta_display = EtaEstimate(state="preparing")

        self.assertEqual(app._eta_subline(), "")
        self.assertEqual(app._eta_metric_card("00:45:00"), ("Осталось · принтер", "00:45:00"))

        app._eta_display = EtaEstimate(
            state="low_confidence",
            expected_seconds=1800,
            minimum_seconds=1200,
            maximum_seconds=2400,
            confidence="low",
        )
        self.assertEqual(app._eta_metric_card("00:45:00"), ("Осталось · OSD", "≈0:20:00–0:40:00"))

    def test_progress_percentage_keeps_one_size_and_center(self):
        app = object.__new__(GtkOSD)
        app.G = SimpleNamespace(PROGRESS_LABEL_CENTER=(260, 134))
        app.PROGRESS_TEXT = "#000000"
        app.TEXT = "#ffffff"
        drawn = []
        app._text = lambda _cr, *args, **kwargs: drawn.append((args, kwargs))
        cr = SimpleNamespace(save=lambda: None, rectangle=lambda *_args: None, clip=lambda: None, restore=lambda: None)
        bar = SimpleNamespace(x=0, y=112, width=460, height=44)

        app._draw_progress_label(cr, "52%", bar, 239.2)

        self.assertEqual(len(drawn), 2)
        for args, kwargs in drawn:
            self.assertEqual(args[:4], ("52%", 260, 134, 22))
            self.assertEqual(kwargs["anchor"], "center")

    def test_history_chart_text_alternative_lists_daily_units_and_coverage(self):
        history = object.__new__(GtkPrintHistory)
        history.owner = SimpleNamespace(labels=UI_TEXT["en"])
        history._chart_period_days = GtkPrintHistory.CHART_DAYS
        records = [
            SimpleNamespace(
                completed_at="2026-12-15T12:00:00+00:00",
                print_time="00:10:00",
                material_usage="12 g",
                material_usage_unit="g",
                outcome="completed",
            ),
            SimpleNamespace(
                completed_at="2026-12-15T14:00:00+00:00",
                print_time="unknown",
                material_usage="—",
                material_usage_unit="",
                outcome="failed",
            ),
            SimpleNamespace(
                completed_at="undated",
                print_time="00:01:00",
                material_usage="1 mm",
                material_usage_unit="mm",
                outcome="completed",
            ),
        ]

        summary = history._format_chart_accessible_summary(records)

        self.assertIn("Undated records: 1", summary)
        self.assertIn("2026-12-15: 2 prints", summary)
        self.assertIn("average duration 10.0 min (1/2 known)", summary)
        self.assertIn("usage 12.0 g (1/2 known), — (0/2 known)", summary)

    def test_history_poll_preserves_user_window_size_until_data_state_changes(self):
        class FakeWindow:
            def __init__(self):
                self.default_sizes = []
                self.resized = []

            def set_default_size(self, width, height):
                self.default_sizes.append((width, height))

            def resize(self, width, height):
                self.resized.append((width, height))

        history = object.__new__(GtkPrintHistory)
        history.window = FakeWindow()
        history._layout_has_records = None

        history._sync_window_height(True)
        history._sync_window_height(True)
        history._sync_window_height(False)

        self.assertEqual(history.window.default_sizes, [(700, 560), (700, 340)])
        self.assertEqual(history.window.resized, [(700, 560), (700, 340)])

    def test_live_thermal_chart_maps_heater_color_and_dashes_to_series(self):
        self.assertEqual(
            GtkOSD.LIVE_THERMAL_TRACKS,
            (
                ("live_nozzle", 300.0, ((1, "ACCENT", False), (2, "ACCENT", True))),
                ("live_bed", 120.0, ((3, "AMBER", False), (4, "AMBER", True))),
            ),
        )

    def test_history_chart_period_is_fourteen_days_ending_at_latest_record(self):
        dates = GtkPrintHistory._chart_days(date(2026, 12, 15))
        self.assertEqual(len(dates), 14)
        self.assertEqual(dates[0].isoformat(), "2026-12-02")
        self.assertEqual(dates[-1].isoformat(), "2026-12-15")
        for language in ("ru", "en"):
            title = UI_TEXT[language]["history_chart_jobs"].format(
                start=dates[0].isoformat(),
                end=dates[-1].isoformat(),
                known=2,
                unknown="0 (0%)",
            )
            chart_header = UI_TEXT[language]["history_chart_accessible_header"].format(
                start=dates[0].isoformat(), end=dates[-1].isoformat(), undated=0
            )
            self.assertIn("2", title)
            self.assertIn(dates[0].isoformat(), chart_header)
            self.assertIn(dates[-1].isoformat(), chart_header)
            self.assertNotIn("Last 14 days", title)

    def test_history_chart_long_periods_use_equal_week_buckets(self):
        thirty = GtkPrintHistory._chart_buckets(date(2026, 12, 15), 30)
        self.assertEqual(len(thirty), 5)
        self.assertEqual((thirty[0][0].isoformat(), thirty[0][1].isoformat()), ("2026-11-16", "2026-11-22"))
        self.assertEqual((thirty[-1][0].isoformat(), thirty[-1][1].isoformat()), ("2026-12-14", "2026-12-15"))
        self.assertEqual(sum((end - start).days + 1 for start, end in thirty), 30)

        ninety = GtkPrintHistory._chart_buckets(date(2026, 12, 15), 90)
        self.assertEqual(len(ninety), 14)
        self.assertEqual((ninety[0][0].isoformat(), ninety[0][1].isoformat()), ("2026-09-17", "2026-09-20"))
        self.assertEqual((ninety[-1][0].isoformat(), ninety[-1][1].isoformat()), ("2026-12-14", "2026-12-15"))
        self.assertEqual(sum((end - start).days + 1 for start, end in ninety), 90)
        self.assertTrue(all(left[1] + timedelta(days=1) == right[0] for left, right in zip(ninety, ninety[1:])))

        start, end, previous_start, previous_end = GtkPrintHistory._chart_window(date(2026, 12, 15), 30)
        self.assertEqual((start.isoformat(), end.isoformat()), ("2026-11-16", "2026-12-15"))
        self.assertEqual((previous_start.isoformat(), previous_end.isoformat()), ("2026-10-17", "2026-11-15"))
        self.assertEqual((end - start).days, (previous_end - previous_start).days)

    def test_history_chart_comparison_keeps_units_and_missing_coverage_separate(self):
        history = object.__new__(GtkPrintHistory)
        history.owner = SimpleNamespace(labels=UI_TEXT["en"])
        history._chart_period_days = 30

        def chart_record(day, duration, usage, unit, outcome="completed"):
            return SimpleNamespace(
                completed_at=f"{day}T12:00:00+00:00",
                print_time=duration,
                material_usage=usage,
                material_usage_unit=unit,
                outcome=outcome,
            )

        records = [
            chart_record("2026-11-16", "00:10:00", "15 g", "g"),
            chart_record("2026-12-14", "unknown", "100 mm", "mm"),
            chart_record("2026-12-15", "00:20:00", "—", "", outcome="failed"),
            chart_record("2026-11-15", "00:10:00", "30 g", "g"),
            chart_record("2026-11-14", "00:10:00", "—", ""),
            chart_record("2026-10-16", "00:40:00", "500 g", "g"),
        ]

        summary = history._format_chart_accessible_summary(records)

        self.assertIn("Current period 2026-11-16–2026-12-15: 3 records", summary)
        self.assertIn("Previous equal period 2026-10-17–2026-11-15: 2 records", summary)
        self.assertIn("Average duration: 15.0 min; coverage 2/3", summary)
        self.assertIn("Usage in grams: 15.0 g; coverage 1/3", summary)
        self.assertIn("Usage in millimeters: 100.0 mm; coverage 1/3", summary)
        self.assertIn("Average duration: 10.0 min; coverage 2/2", summary)
        self.assertIn("Usage in grams: 30.0 g; coverage 1/2", summary)
        self.assertIn("prints +50.0%", summary)
        self.assertIn("duration +50.0%", summary)
        self.assertIn("grams -50.0%", summary)
        self.assertNotIn("millimeters +", summary)
        self.assertNotIn("500.0 g", summary)

        zero_denominator_records = [
            chart_record("2026-12-15", "00:10:00", "10 g", "g"),
            chart_record("2026-11-15", "00:10:00", "0 g", "g"),
        ]
        zero_denominator_summary = history._format_chart_accessible_summary(zero_denominator_records)
        self.assertNotIn("grams +", zero_denominator_summary)

    def test_history_chart_completion_date_uses_local_calendar_day(self):
        history = object.__new__(GtkPrintHistory)
        record = SimpleNamespace(
            completed_at="2026-12-16T00:30:00+12:00",
            print_time="00:10:00",
            material_usage="—",
            material_usage_unit="",
        )

        parsed = history._parse_chart_records([record])

        expected = datetime.fromisoformat(record.completed_at).astimezone().date()
        self.assertEqual(parsed[0][1], expected)

    def test_printer_display_name_prefers_model_and_handles_unknown_identity(self):
        self.assertEqual(printer_display_name(SimpleNamespace(model="Kobra X")), "Kobra X")
        self.assertEqual(
            printer_display_name(SimpleNamespace(model="—", printer_name="Workshop Printer")), "Workshop Printer"
        )
        self.assertEqual(printer_display_name(SimpleNamespace(model="—", printer_name="—")), "ANYCUBIC")

    def test_pick_supports_objects_and_dicts(self):
        self.assertEqual(pick({"printer": {"state": "idle"}}, "printer.state"), "idle")
        self.assertEqual(pick(None, "state", default="—"), "—")

    def test_progress_accepts_fraction_or_percentage_and_clamps(self):
        self.assertEqual(progress_value(0.42), 42)
        self.assertEqual(progress_value(1), 1)
        self.assertEqual(progress_value(1.0), 100)
        self.assertEqual(progress_value(42), 42)
        self.assertEqual(progress_value(140), 100)
        self.assertIsNone(progress_value("bad"))

    def test_numeric_normalizers_fail_closed_on_unrepresentable_values(self):
        self.assertIsNone(progress_value(10**1000))
        self.assertEqual(filament_color_group([(float("inf"), 0, 0), (255, 0, 0)]), ((255, 0, 0),))

    def test_formatting_handles_bad_values(self):
        self.assertEqual(temp(None), "—")
        self.assertEqual(temp("200"), "200°C")
        self.assertEqual(temp("nan"), "—")
        self.assertEqual(fan_text("75"), "75%")
        self.assertEqual(fan_text("150"), "100%")
        self.assertEqual(fan_text("bad"), "—")
        self.assertEqual(duration(2), "0:02:00")
        self.assertEqual(temp_pair(230, 230), "230°C")
        self.assertEqual(temp_pair(180, 230), "180°C/230°C")
        self.assertEqual(temp_pair(52, 0), "52°C")

    def test_ace_data_keeps_material_colors_and_loaded_slot(self):
        boxes = [
            {
                "loaded_slot": 1,
                "slots": [
                    {"material": "PLA", "color": [255, 0, 0]},
                    {"material": "PETG", "color": [10, 20, 30]},
                ],
            }
        ]
        self.assertEqual(ace_data(boxes), (("A1", "PETG", ((255, 0, 0), (10, 20, 30)), 1),))

    def test_job_name_is_bounded_before_font_aware_fitting_without_losing_extension(self):
        self.assertEqual(OSD._fit_job("short.gcode"), "short.gcode")
        value = OSD._fit_job("a" * 200 + ".gcode")
        self.assertEqual(len(value), 128)
        self.assertTrue(value.endswith(".gcode"))

    def test_active_filament_color_is_read_from_loaded_slot(self):
        boxes = [
            {"loaded_slot": 0, "slots": [{"material": "PLA", "color": [12, 34, 56]}]},
        ]
        self.assertEqual(filament_color(boxes), (12, 34, 56))
        self.assertIsNone(filament_color([{"loaded_slot": 0, "slots": [{"color": [300, 0, 0]}]}]))

    def test_explicit_empty_loaded_slot_does_not_fallback_to_first_slot(self):
        boxes = [
            {
                "loaded_slot_raw": -1,
                "loaded_slot": 0,
                "slots": [{"material": "PETG", "color": [33, 39, 33]}],
            },
            {
                "loaded_slot_raw": 3,
                "slots": [
                    {"color": [0, 156, 189]},
                    {"color": [0, 187, 49]},
                    {"color": [255, 106, 20]},
                    {"material": "PETG", "color": [175, 175, 175]},
                ],
            },
        ]
        self.assertEqual(filament_color(boxes), (175, 175, 175))
        self.assertEqual(filament_material(boxes), "PETG")
        self.assertEqual(ace_data(boxes)[0][3], None)
        self.assertEqual(ace_data(boxes)[1][3], 3)

    def test_ace_temperatures_are_formatted_for_the_hud(self):
        boxes = [{"temp": 29}, {"temp": 31.4}, {"temp": None}]
        self.assertEqual(ace_temperatures(boxes), ("29°C", "31°C"))

    def test_ace_drying_status_keeps_protocol_details(self):
        boxes = [
            {
                "temp": 42,
                "humidity": 24,
                "drying_status": {
                    "status": 1,
                    "target_temp": 55,
                    "remain_time": 30,
                    "humidity": 20,
                },
            },
            {"drying_status": {"status": 0}},
        ]
        statuses = ace_statuses(boxes)
        self.assertEqual(statuses[0].state, "drying")
        self.assertEqual(statuses[0].remaining, "0:30:00")
        self.assertEqual(statuses[0].target, "55°C")
        self.assertEqual(statuses[0].humidity, "20%")
        self.assertEqual(statuses[1].state, "ready")

    def test_ace_details_keep_full_slot_and_drying_metadata(self):
        details = ace_details(
            [
                {
                    "id": 7,
                    "model_id": 40002,
                    "auto_feed": True,
                    "temp": 42,
                    "humidity": 24,
                    "drying_status": {
                        "status": 1,
                        "target_temp": 55,
                        "duration": 120,
                        "remain_time": 30,
                    },
                    "slots": [
                        {
                            "index": 0,
                            "material": "PLA",
                            "color": [1, 2, 3],
                            "sku": "PLA-RED",
                            "status": 5,
                            "edit_status": 0,
                            "consumables_percent": 64,
                        }
                    ],
                }
            ]
        )
        self.assertEqual(details[0].box_id, 7)
        self.assertEqual(details[0].model_id, 40002)
        self.assertEqual(details[0].drying.duration, "2:00:00")
        self.assertEqual(details[0].slots[0].sku, "PLA-RED")
        self.assertTrue(details[0].slots[0].loaded)
        self.assertEqual(details[0].slots[0].remaining, "64%")

    def test_ace_details_preserve_multi_color_spool_palette(self):
        details = ace_details(
            [
                {
                    "slots": [
                        {
                            "color": [25, 70, 180],
                            "color_group": [[25, 70, 180, 255], [210, 45, 80, 255], [250, 190, 40, 255]],
                        }
                    ]
                }
            ]
        )

        self.assertEqual(
            details[0].slots[0].color_group,
            ((25, 70, 180), (210, 45, 80), (250, 190, 40)),
        )

    def test_gradient_color_samples_interpolate_between_every_color_stop(self):
        samples = _gradient_color_samples(((0, 0, 0), (255, 255, 255), (255, 0, 0)), 4)

        self.assertEqual(len(samples), 9)
        self.assertEqual(samples[0], (0, 0, 0))
        self.assertEqual(samples[2], (128, 128, 128))
        self.assertEqual(samples[4], (255, 255, 255))
        self.assertEqual(samples[6], (255, 128, 128))
        self.assertEqual(samples[-1], (255, 0, 0))

    def test_report_event_keeps_transient_protocol_state_and_feed(self):
        from anycubic_lan import parse_message

        report = parse_message(
            {
                "type": "print",
                "action": "start",
                "state": "ace_filament_feeding",
                "timestamp": 123,
                "data": {"channel_no": 2, "unit_no": 1},
            }
        )
        event = report_event(report)
        self.assertEqual(event.kind, "print")
        self.assertEqual(event.state, "ace_filament_feeding")
        self.assertEqual(event.phase, "feeding")
        self.assertTrue(event.filament_step)
        self.assertEqual(event.feed_slot, 1)
        self.assertEqual(event.feed_unit, 1)
        self.assertTrue(event.meaningful)

        for state, phase in (("Extrude", "feeding"), ("Retract", "unfeeding")):
            with self.subTest(state=state):
                normalized = report_event(parse_message({"type": "print", "action": "start", "state": state}))
                self.assertEqual(normalized.phase, phase)

    def test_feed_activity_uses_human_slot_number_and_slot_material(self):
        app = object.__new__(GtkOSD)
        app.labels = UI_TEXT["ru"]
        app.snapshot = SimpleNamespace(
            ace_details=(
                SimpleNamespace(
                    index=1,
                    box_id=0,
                    loaded_slot=1,
                    slots=(
                        SimpleNamespace(index=0, material="PLA"),
                        SimpleNamespace(index=1, material="PETG"),
                    ),
                ),
            ),
            last_event=TelemetryEvent(
                kind="print",
                phase="feeding",
                filament_step=True,
                feed_source="ace",
                feed_slot=1,
                feed_unit=1,
                received_at=time.monotonic(),
            ),
        )

        self.assertEqual(app._feed_activity(), "Загрузка филамента · ACE 1 · слот 2 · PETG")
        details = format_telemetry_details(
            Snapshot(last_event=app.snapshot.last_event),
            UI_TEXT["ru"],
            status_text="Занят",
            phase_text="Загрузка филамента",
        )
        self.assertIn("Подача филамента · ACE 1 · слот 2", details)

    def test_feed_activity_names_extrude_retract_and_purge_as_distinct_operations(self):
        app = object.__new__(GtkOSD)
        app.labels = UI_TEXT["ru"]
        app.snapshot = SimpleNamespace(
            phase="preparing",
            ace_details=(),
            last_event=TelemetryEvent(
                kind="print",
                state="Extrude",
                phase="feeding",
                feed_source="external",
                received_at=time.monotonic(),
            ),
        )

        self.assertIn("Экструдирует филамент", app._feed_activity())
        app.snapshot.last_event = TelemetryEvent(
            kind="print",
            state="Retract",
            phase="unfeeding",
            feed_source="external",
            received_at=time.monotonic(),
        )
        self.assertIn("Втягивает филамент", app._feed_activity())
        app.snapshot.last_event = TelemetryEvent(
            kind="print",
            state="nozzle_purging",
            phase="nozzle_purging",
            feed_source="external",
            received_at=time.monotonic(),
        )
        self.assertIn("Продувка сопла", app._feed_activity())

    def test_ace_activity_marks_other_spool_during_loading(self):
        app = object.__new__(GtkOSD)
        app.snapshot = SimpleNamespace(
            phase="preparing",
            ace_details=(
                SimpleNamespace(
                    index=1, box_id=0, loaded_slot=2, slots=tuple(SimpleNamespace(index=i) for i in range(4))
                ),
            ),
            last_event=TelemetryEvent(
                kind="print",
                phase="feeding",
                feed_source="ace",
                feed_unit=1,
                feed_slot=0,
                received_at=time.monotonic(),
            ),
        )

        self.assertEqual(app._ace_activity_markers(), {(1, 0): "feeding"})
        self.assertNotIn((1, 2), app._ace_activity_markers())

        app.snapshot.last_event = TelemetryEvent(
            kind="print",
            state="Extrude",
            phase="feeding",
            feed_source="ace",
            feed_unit=1,
            received_at=time.monotonic(),
        )
        self.assertEqual(app._ace_activity_markers(), {(1, 2): "feeding"})

    def test_ace_retract_marker_uses_only_an_unambiguous_selected_slot(self):
        app = object.__new__(GtkOSD)
        app.snapshot = SimpleNamespace(
            phase="preparing",
            ace_details=(
                SimpleNamespace(index=1, loaded_slot=3, slots=()),
                SimpleNamespace(index=2, loaded_slot=None, slots=()),
            ),
            last_event=TelemetryEvent(
                kind="print",
                phase="unfeeding",
                received_at=time.monotonic(),
            ),
        )

        self.assertEqual(app._ace_activity_markers(), {(1, 3): "unfeeding"})

        app.snapshot.ace_details += (SimpleNamespace(index=2, loaded_slot=1, slots=()),)
        self.assertEqual(app._ace_activity_markers(), {})

    def test_ace_calibration_marker_requires_one_resolved_spool(self):
        app = object.__new__(GtkOSD)
        app.args = SimpleNamespace(poll=5)
        app._last_snapshot_at = time.monotonic()
        app.snapshot = SimpleNamespace(
            connected=True,
            phase="flow_calibration",
            ace_details=(
                SimpleNamespace(index=1, loaded_slot=1, slots=(SimpleNamespace(index=1),)),
                SimpleNamespace(index=2, loaded_slot=None, slots=()),
            ),
            last_event=None,
        )

        self.assertEqual(app._ace_activity_markers(), {(1, 1): "flow_calibration"})

        app.snapshot.ace_details += (SimpleNamespace(index=2, loaded_slot=0, slots=(SimpleNamespace(index=0),)),)
        self.assertEqual(app._ace_activity_markers(), {})

    def test_stale_flow_calibration_does_not_keep_marking_a_spool(self):
        app = object.__new__(GtkOSD)
        app.args = SimpleNamespace(poll=5)
        app._last_snapshot_at = time.monotonic() - 11
        app.labels = UI_TEXT["ru"]
        app.snapshot = SimpleNamespace(
            connected=True,
            phase="flow_calibration",
            ace_details=(
                SimpleNamespace(
                    index=1,
                    loaded_slot=0,
                    slots=(SimpleNamespace(index=0, material="PLA"),),
                ),
            ),
            last_event=None,
        )

        self.assertEqual(app._ace_activity_markers(), {})
        self.assertEqual(app._calibration_spool_activity(), "")
        self.assertFalse(app._activity_animation_required())

    def test_feed_activity_stops_after_disconnect_pause_completion_or_error(self):
        app = object.__new__(GtkOSD)
        app.labels = UI_TEXT["ru"]
        event = TelemetryEvent(
            kind="print",
            state="Extrude",
            phase="feeding",
            feed_source="ace",
            feed_unit=1,
            feed_slot=0,
            received_at=time.monotonic(),
        )
        stopped_states = (
            {"connected": False, "status": "Связь потеряна", "phase": "preparing"},
            {"connected": True, "status": "Пауза", "phase": "printing"},
            {"connected": True, "status": "Завершено", "phase": "finished"},
            {"connected": True, "status": "Ошибка", "phase": "preparing", "error_code": 1001},
        )

        for state in stopped_states:
            with self.subTest(state=state):
                app.snapshot = SimpleNamespace(ace_details=(), last_event=event, **state)
                self.assertEqual(app._fresh_feed_event_phase(), "")
                self.assertEqual(app._feed_activity(), "")

    def test_pause_or_error_does_not_mark_a_calibration_spool(self):
        app = object.__new__(GtkOSD)
        app.args = SimpleNamespace(poll=5)
        app._last_snapshot_at = time.monotonic()
        app.labels = UI_TEXT["ru"]
        for status in ("Пауза", "Ошибка"):
            with self.subTest(status=status):
                app.snapshot = SimpleNamespace(
                    connected=True,
                    status=status,
                    phase="flow_calibration",
                    ace_details=(
                        SimpleNamespace(
                            index=1,
                            loaded_slot=0,
                            slots=(SimpleNamespace(index=0, material="PLA"),),
                        ),
                    ),
                    last_event=None,
                )
                self.assertEqual(app._ace_activity_markers(), {})
                self.assertEqual(app._calibration_spool_activity(), "")

    def test_activity_dash_pattern_moves_in_opposite_directions_for_feed_and_retract(self):
        app = object.__new__(GtkOSD)
        app.snapshot = SimpleNamespace(last_event=TelemetryEvent(received_at=100))

        feeding = app._activity_dash_offset("feeding", now=102)
        retracting = app._activity_dash_offset("unfeeding", now=102)

        self.assertAlmostEqual((feeding + retracting) % 5.0, 0.0)

    def test_custom_activity_animation_respects_gtk_animation_setting(self):
        app = object.__new__(GtkOSD)
        settings = SimpleNamespace(get_property=lambda name: False if name == "gtk-enable-animations" else True)
        app.Gtk = SimpleNamespace(Settings=SimpleNamespace(get_default=lambda: settings))

        self.assertFalse(app._activity_animation_required())
        self.assertEqual(app._activity_dash_offset("feeding", now=102), 0.0)

    def test_ace_activity_does_not_mark_external_or_stale_feed(self):
        app = object.__new__(GtkOSD)
        app.snapshot = SimpleNamespace(
            phase="preparing",
            ace_details=(SimpleNamespace(index=1, loaded_slot=0, slots=(SimpleNamespace(index=0),)),),
            last_event=TelemetryEvent(
                kind="print",
                phase="feeding",
                feed_source="external",
                feed_slot=0,
                received_at=time.monotonic(),
            ),
        )

        self.assertEqual(app._ace_activity_markers(), {})
        app.snapshot.last_event = TelemetryEvent(
            kind="print",
            phase="feeding",
            feed_source="ace",
            feed_unit=1,
            feed_slot=0,
            received_at=time.monotonic() - GtkOSD.FEED_ACTIVITY_SECONDS - 1,
        )
        self.assertEqual(app._ace_activity_markers(), {})

    def test_flow_calibration_names_spool_only_for_one_explicit_loaded_slot(self):
        app = object.__new__(GtkOSD)
        app.args = SimpleNamespace(poll=5)
        app._last_snapshot_at = time.monotonic()
        app.labels = UI_TEXT["ru"]
        app.snapshot = SimpleNamespace(
            connected=True,
            phase="flow_calibration",
            ace_details=(
                SimpleNamespace(
                    index=1,
                    loaded_slot=1,
                    slots=(SimpleNamespace(index=1, material="PETG"),),
                ),
            ),
        )

        self.assertEqual(app._calibration_spool_activity(), "Калибрует подачу: ACE 1 · слот 2 · PETG")

        app.snapshot.ace_details += (
            SimpleNamespace(
                index=2,
                loaded_slot=0,
                slots=(SimpleNamespace(index=0, material="PLA"),),
            ),
        )
        self.assertEqual(app._calibration_spool_activity(), "")

    def test_protocol_fixture_covers_statuses_events_ace_and_errors(self):
        fixture = json.loads((Path(__file__).parent / "fixtures" / "telemetry_cases.json").read_text())
        from anycubic_lan import parse_message

        for raw in fixture["raw_events"]:
            event = report_event(parse_message(raw))
            self.assertTrue(event.meaningful)
        drying = ace_details([fixture["ace_drying"]])[0]
        self.assertEqual(drying.drying.state, "drying")
        self.assertEqual(drying.slots[0].sku, "PLA-RED")
        self.assertEqual(set(fixture["numeric_print_statuses"]), {"1", "2", "3", "4", "5", "6", "7", "9"})

    def test_report_event_retains_safe_envelope_coverage(self):
        from anycubic_lan import parse_message

        event = report_event(
            parse_message(
                {
                    "type": "print",
                    "action": "update",
                    "state": "updated",
                    "msgid": "m1",
                    "data": {"channel_no": 2},
                },
                "anycubic/anycubicCloud/v1/printer/public/20025/device/print",
            )
        )
        self.assertEqual(event.message_id, "m1")
        self.assertTrue(event.topic.endswith("/print"))
        self.assertEqual(event.payload_keys, ("channel_no",))

    def test_detail_text_includes_device_errors_and_event_history(self):
        snapshot = Snapshot(
            status="Ошибка",
            phase="flow_calibration",
            job="job.gcode",
            device_errors=(DeviceError("print", 501, "calibration failed"),),
            last_event=TelemetryEvent(kind="print", state="flow_calibration", phase="flow_calibration"),
            event_history=(TelemetryEvent(kind="print", state="flow_calibration"),),
        )
        text = format_telemetry_details(
            snapshot,
            {
                "details_status": "Status",
                "details_phase": "Phase",
                "details_raw": "Raw",
                "details_job": "Job",
                "details_errors": "Errors",
                "details_last_event": "Last event",
                "details_history": "History",
            },
            status_text="ERROR",
            phase_text="FLOW CALIBRATION",
        )
        self.assertIn("calibration failed", text)
        self.assertIn("flow_calibration", text)

    def test_channel_hint_selects_the_printing_filament(self):
        boxes = [
            {"loaded_slot": 0, "slots": [{"color": [255, 0, 0]}]},
            {"loaded_slot": 1, "slots": [{"color": [0, 0, 0]}, {"color": [0, 0, 255]}]},
        ]
        self.assertEqual(filament_color(boxes, channel_no=2, channel_loaded_slots=(0, 1)), (0, 0, 255))

    def test_cloud_snapshot_normalizes_an_alternate_anycubic_model(self):
        printer = SimpleNamespace(
            name="Workshop Printer",
            model="Kobra X",
            latest_project=SimpleNamespace(
                print_status="printing",
                name="sample.gcode",
                progress_percentage=25,
                print_time_remaining_minutes=30,
            ),
            multi_color_box=[],
            curr_nozzle_temp=205,
            curr_hotbed_temp=60,
            printer_online=True,
            is_busy=True,
        )

        snapshot = cloud_snapshot(printer)

        self.assertEqual(snapshot.model, "Kobra X")
        self.assertEqual(snapshot.printer_name, "Workshop Printer")
        self.assertEqual(snapshot.job, "sample.gcode")
        self.assertEqual(snapshot.progress, 25)

    def test_cloud_snapshot_maps_project_and_ace_data(self):
        project = SimpleNamespace(
            print_status="printing",
            name="cloud-job.gcode",
            progress_percentage=42,
            print_time_remaining_minutes=12,
            print_current_layer=3,
            print_total_layers=10,
            print_time_elapsed_minutes=5,
            print_supplies_usage=18,
            fan_speed_pct=80,
            print_speed_mode_string="Standard",
        )
        ace = SimpleNamespace(
            current_temperature=30,
            loaded_slot=1,
            slots=[
                SimpleNamespace(
                    material_type="PLA",
                    color=[255, 0, 0],
                    color_group=[[255, 0, 0, 255], [0, 200, 220, 255]],
                ),
                SimpleNamespace(material_type="PETG", color=[120, 120, 120]),
            ],
        )
        printer = SimpleNamespace(
            latest_project=project,
            multi_color_box=[ace],
            curr_nozzle_temp=230,
            latest_project_target_nozzle_temp=240,
            curr_hotbed_temp=75,
            latest_project_target_hotbed_temp=80,
            fan_speed_pct=70,
            printer_online=True,
            is_busy=True,
        )
        snapshot = cloud_snapshot(printer)
        self.assertEqual(snapshot.status, "Печать")
        self.assertEqual(snapshot.job, "cloud-job.gcode")
        self.assertEqual(snapshot.progress, 42)
        self.assertEqual(snapshot.layers, "3/10")
        self.assertEqual(snapshot.remaining, "0:12:00")
        self.assertEqual(snapshot.print_time, "0:05:00")
        self.assertEqual(snapshot.filament_color, (120, 120, 120))
        self.assertEqual(snapshot.filament_material, "PETG")
        self.assertEqual(snapshot.ace_temperatures, ("30°C",))
        self.assertEqual(snapshot.ace_details[0].slots[0].color_group, ((255, 0, 0), (0, 200, 220)))
        self.assertEqual(snapshot.speed, "STANDARD")

    def test_cloud_snapshot_does_not_show_missing_ace_temperature_as_zero(self):
        printer = SimpleNamespace(
            latest_project=None,
            multi_color_box=[SimpleNamespace(current_temperature=0, loaded_slot=-1, slots=[])],
            curr_nozzle_temp=0,
            latest_project_target_nozzle_temp=None,
            curr_hotbed_temp=0,
            latest_project_target_hotbed_temp=None,
            fan_speed_pct=0,
            printer_online=False,
            is_busy=False,
        )
        snapshot = cloud_snapshot(printer)
        self.assertEqual(snapshot.status, "Офлайн")
        self.assertEqual(snapshot.ace_temperatures, ("—",))

    def test_cloud_snapshot_keeps_phase_and_ace_drying(self):
        printer = SimpleNamespace(
            latest_project=SimpleNamespace(print_status="levelling"),
            multi_color_box=[
                SimpleNamespace(
                    current_temperature=40,
                    loaded_slot=-1,
                    slots=[],
                    drying_status=SimpleNamespace(status=1, target_temp=50, remain_time=15, humidity=18),
                )
            ],
            printer_online=True,
            is_busy=True,
        )
        snapshot = cloud_snapshot(printer)
        self.assertEqual(snapshot.status, "Занят")
        self.assertEqual(snapshot.phase, "bed_leveling")
        self.assertEqual(snapshot.ace_statuses[0].state, "drying")

    def test_cloud_snapshot_keeps_extended_printer_data(self):
        snapshot = cloud_snapshot(
            SimpleNamespace(
                latest_project=SimpleNamespace(print_status="cancelled", raw_print_status=3),
                multi_color_box=[],
                printer_online=True,
                is_busy=False,
                name="Kobra",
                machine_name="Kobra S1",
                local_firmware_version="1.2.3",
                chamber_temperature=31,
                target_chamber_temperature=35,
                aux_fan_speed_pct=40,
                box_fan_level=2,
                axis_position=SimpleNamespace(x=1, y=2, z=3),
                connected_peripherals={"camera": True, "ace": True},
                latest_error_code=501,
                latest_error_message="bad flow",
            )
        )
        self.assertEqual(snapshot.status, "Отменено")
        self.assertEqual(snapshot.chamber, "31°C")
        self.assertEqual(snapshot.aux_fan, "40%")
        self.assertEqual(snapshot.position, "X1.0 · Y2.0 · Z3.0")
        self.assertIn("camera=true", snapshot.peripherals)
        self.assertEqual(snapshot.error_code, 501)
        self.assertEqual(snapshot.error_message, "bad flow")

    def test_lan_free_state_is_ready_after_finished_job(self):
        state = SimpleNamespace(printer_state="free")
        job = SimpleNamespace(state="finished")
        self.assertEqual(lan_status(state), "Готов")
        self.assertEqual(lan_status(state, job), "Завершено")

    def test_lan_unknown_state_does_not_look_busy(self):
        self.assertEqual(lan_status(SimpleNamespace(printer_state="new_firmware_state")), "Готов")

    def test_lan_unknown_job_state_keeps_busy_printer_busy(self):
        self.assertEqual(
            lan_status(
                SimpleNamespace(printer_state="busy"),
                SimpleNamespace(state="new_firmware_calibration"),
            ),
            "Занят",
        )

    def test_lan_snapshot_normalizes_an_alternate_anycubic_model(self):
        snapshot = lan_snapshot(
            SimpleNamespace(
                printer_state="busy",
                printer_name="Workshop Printer",
                model="Kobra X",
                job=SimpleNamespace(state="printing", filename="sample.gcode", progress=0.25),
                temperatures=SimpleNamespace(nozzle=205, bed=60),
                ace_boxes=[],
            )
        )

        self.assertEqual(snapshot.model, "Kobra X")
        self.assertEqual(snapshot.printer_name, "Workshop Printer")
        self.assertEqual(snapshot.job, "sample.gcode")
        self.assertEqual(snapshot.progress, 25)
        self.assertEqual(snapshot.nozzle, "205°C")

    def test_lan_snapshot_keeps_extended_state_and_errors(self):
        snapshot = lan_snapshot(
            SimpleNamespace(
                printer_state="busy",
                printer_name="Kobra",
                model="Kobra S1",
                firmware_version="1.2.3",
                ip="192.168.1.20",
                job=SimpleNamespace(state="cancelled", print_status_raw=3, filename="x.gcode", supplies_usage=120),
                temperatures=SimpleNamespace(
                    nozzle=220, nozzle_target=230, bed=60, bed_target=65, chamber=31, chamber_target=35
                ),
                fans=SimpleNamespace(fan_speed_pct=50, aux_fan_speed_pct=20, box_fan_level=3),
                position=SimpleNamespace(x=4, y=5, z=6),
                peripherals=SimpleNamespace(camera=True, ace=True, usb_disk=False),
                features={"auto_leveler": True},
                errors={"print": SimpleNamespace(code=501, message="bad flow")},
                ace_boxes=[],
            )
        )
        self.assertEqual(snapshot.status, "Отменено")
        self.assertEqual(snapshot.chamber, "31°C")
        self.assertEqual(snapshot.box_fan, "3")
        self.assertEqual(snapshot.position, "X4.0 · Y5.0 · Z6.0")
        self.assertEqual(snapshot.error_code, 501)
        self.assertEqual(snapshot.error_message, "bad flow")
        self.assertEqual(snapshot.supplies_usage, "120")
        self.assertEqual(snapshot.supplies_usage_unit, "mm")

    def test_lan_print_status_exposes_documented_preparation_phase(self):
        snapshot = lan_snapshot(
            SimpleNamespace(
                printer_state="busy",
                job=SimpleNamespace(print_status_raw=9, state="printing"),
                ace_boxes=[],
            )
        )
        self.assertEqual(snapshot.status, "Занят")
        self.assertEqual(snapshot.phase, "bed_leveling")

    def test_lan_flow_calibration_state_is_not_downgraded_to_ready(self):
        snapshot = lan_snapshot(
            SimpleNamespace(
                printer_state="busy",
                job=SimpleNamespace(state="flow calibration"),
                ace_boxes=[],
            )
        )
        self.assertEqual(snapshot.status, "Занят")
        self.assertEqual(snapshot.phase, "flow_calibration")

    def test_lan_snapshot_normalizes_nested_payload(self):
        snapshot = lan_snapshot(
            {
                "printer_state": "printing",
                "temperatures": {"nozzle": 205, "nozzle_target": 210, "bed": 60, "bed_target": 60},
                "fans": {"fan_speed_pct": 70},
                "speed_mode": {"name": "sport"},
                "ace_boxes": [],
                "job": {
                    "file_name": "cube.gcode",
                    "progress": 0.42,
                    "current_layer": 4,
                    "total_layers": 10,
                    "remain_time": 3,
                },
            }
        )
        self.assertEqual(snapshot.status, "Печать")
        self.assertEqual(snapshot.progress, 42)
        self.assertEqual(snapshot.layers, "4/10")
        self.assertEqual(snapshot.nozzle, "205°C")
        self.assertEqual(snapshot.speed, "SPORT")

    def test_lan_snapshot_retains_library_fields_that_details_need(self):
        snapshot = lan_snapshot(
            SimpleNamespace(
                printer_state="busy",
                job=SimpleNamespace(
                    state="auto_leveling",
                    filename="current.gcode.3mf",
                    local_task="local-42",
                    print_status_raw=9,
                ),
                last_job=SimpleNamespace(filename="previous.gcode.3mf"),
                temperatures=SimpleNamespace(chamber=31, chamber_target=35),
                fans=SimpleNamespace(),
                has_chamber=False,
                speed_mode_raw=2,
                camera_url="http://printer/flv",
                has_camera=True,
                peripherals=SimpleNamespace(camera=True, ace=True, usb_disk=False),
                lights=[SimpleNamespace(type=2, on=True, brightness=80)],
                features={"camera": True, "unsupported": False},
                ai_settings=SimpleNamespace(
                    status=1,
                    type=2,
                    count=3,
                    notice_type=(1, 2),
                    sensitivity_level=(3,),
                ),
                channel_no=2,
                channel_loaded_slots=(0, 1),
                external_filament_box={"status": "loaded", "slot": 2},
                ace_boxes=[],
            )
        )
        self.assertEqual(snapshot.chamber, "—")
        self.assertEqual(snapshot.last_job, "previous.gcode.3mf")
        self.assertEqual(snapshot.local_task, "local-42")
        self.assertEqual(snapshot.speed_mode_raw, 2)
        self.assertEqual(snapshot.camera_url, "http://printer/flv")
        self.assertEqual(snapshot.peripherals, ("camera=true", "ace=true", "usb_disk=false"))
        self.assertIn("unsupported=false", snapshot.capability_flags)
        self.assertEqual(snapshot.ai_notice_type, "1, 2")
        self.assertEqual(snapshot.channel_loaded_slots, (0, 1))
        self.assertEqual(snapshot.external_filament_details, ("status=loaded", "slot=2"))
        self.assertIn("type=2 on 80%", snapshot.lights)

    def test_visual_labels_and_values_are_compact(self):
        self.assertEqual(set(UI_TEXT["ru"]), set(UI_TEXT["en"]))
        self.assertEqual(UI_TEXT["ru"]["printing"], "Печатает")
        self.assertEqual(UI_TEXT["en"]["printing"], "Printing")
        self.assertNotEqual(UI_TEXT["ru"]["color"], UI_TEXT["en"]["color"])
        self.assertNotRegex(" ".join(UI_TEXT["en"].values()), r"[А-Яа-я]")

    def test_settings_localization_is_complete_and_english_is_separate(self):
        self.assertEqual(set(SETTINGS_TEXT["ru"]), set(SETTINGS_TEXT["en"]))
        self.assertNotRegex(" ".join(SETTINGS_TEXT["en"].values()), r"[А-Яа-я]")
        russian_text = " ".join(SETTINGS_TEXT["ru"].values())
        self.assertNotRegex(russian_text, r"\b(?:Settings|Account|International|English|Web|Cloud)\b")
        self.assertNotEqual(SETTINGS_TEXT["ru"]["save"], SETTINGS_TEXT["en"]["save"])
        self.assertEqual(UI_TEXT["ru"]["details_thermal"], "Температура: сопло / стол / термокамера")

    def test_active_hud_layout_passes_grid_audit(self):
        grid = OSD.GRID
        self.assertEqual(grid.audit(), ())
        self.assertEqual(
            grid.METRIC_CARDS[0].right, grid.METRIC_CARDS[1].right - grid.METRIC_CARDS[1].width - grid.CARD_GAP
        )
        self.assertEqual(grid.BOTTOM_CARDS[-1].right, grid.CONTENT_RIGHT)
        self.assertEqual(grid.ACE.right, grid.CONTENT_RIGHT)
        self.assertFalse(grid.is_aligned(grid.CAMERA.height))

    def test_gtk_settings_typography_has_explicit_readable_sizes(self):
        self.assertIn("font-size: 16pt", GTK_CSS)
        self.assertIn("font-size: 11pt", GTK_CSS)
        self.assertIn("font-size: 10pt", GTK_CSS)
        self.assertIn(".kobra-combo button", GTK_CSS)

    def test_documented_status_colors_are_used_as_css_tokens(self):
        palette = ThemePalette.builtin()
        css = gtk_css_for_palette(palette)
        for token in (
            "SURFACE_WARNING",
            "SURFACE_ERROR",
            "BORDER_WARNING",
            "BORDER_ERROR",
            "DISABLED_TEXT",
            "ACCENT_HOVER_RGBA",
            "ACCENT_FOCUS_RGBA",
        ):
            self.assertIn(getattr(palette, token), css)
        self.assertNotIn("__", css)

    def test_terminal_status_colors_match_their_phase_marks(self):
        app = object.__new__(GtkOSD)

        self.assertEqual(app._status_color("Завершено"), app.GREEN)
        self.assertEqual(app._status_color("Finished"), app.GREEN)
        self.assertEqual(app._status_color("Отменено"), app.AMBER)
        self.assertEqual(app._status_color("Cancelled"), app.AMBER)
        self.assertEqual(app._status_color("Ошибка"), app.RED)
        self.assertEqual(app._status_color("Failed"), app.RED)

    def test_slicer_token_can_be_found_in_local_logs(self):
        token = "eyJhbGciOiJSUzI1NiJ9abcdefgh." + ("a" * 30) + "." + ("b" * 30)
        with TemporaryDirectory() as directory:
            path = Path(directory) / "debug_test.log"
            path.write_text("cloud token=" + token + "\n", encoding="utf-8")
            with patch("kobra_osd.anycubic_slicer_log_dir", return_value=Path(directory)):
                self.assertEqual(find_slicer_token(), token)

    def test_settings_round_trip_is_persistent_and_restricted(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            values = {
                "mode": "lan",
                "ip": "192.168.50.114",
                "cloud_token": "secret-token",
                "poll": 15,
                "unexpected": "not persisted",
            }
            with patch("config.config_path", return_value=path):
                save_settings(values)
                self.assertEqual(
                    load_settings(),
                    {
                        "mode": "lan",
                        "ip": "192.168.50.114",
                        "cloud_token": "secret-token",
                        "poll": 15,
                    },
                )
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_invalid_saved_values_are_ignored_and_types_are_normalized(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text('{"poll": "bad", "opacity": "0.5", "fullscreen": "yes"}', encoding="utf-8")
            with patch("config.config_path", return_value=path):
                self.assertEqual(load_settings(), {"opacity": 0.5, "fullscreen": True})

    def test_settings_schema_accepts_legacy_and_rejects_future_versions(self):
        self.assertEqual(migrate_settings({"poll": 10}), {"poll": 10})
        self.assertEqual(migrate_settings({"version": 1, "poll": 10}), {"poll": 10})
        self.assertEqual(migrate_settings({"version": 0, "poll": 10}), {"poll": 10})
        with self.assertRaises(ValueError):
            migrate_settings({"version": 99, "poll": 10})

    def test_settings_validate_camera_transport_url(self):
        self.assertEqual(config_from_mapping({"camera_url": "rtsp://printer/live"}).camera_url, "rtsp://printer/live")
        with self.assertRaises(ValueError):
            config_from_mapping({"camera_url": "file:///tmp/camera"})

    def test_timelapse_settings_have_bounded_defaults_and_environment_overrides(self):
        self.assertEqual(config_from_mapping({}).camera_timelapse_interval_seconds, 10)
        self.assertEqual(config_from_mapping({}).camera_timelapse_max_mb, 512)
        with self.assertRaises(ValueError):
            config_from_mapping({"camera_timelapse_interval_seconds": 7})
        with self.assertRaises(ValueError):
            config_from_mapping({"camera_timelapse_max_mb": 128})
        environment = {
            "KOBRA_TIMELAPSE_INTERVAL_SECONDS": "30",
            "KOBRA_TIMELAPSE_MAX_MB": "1024",
        }
        with patch.dict("os.environ", environment, clear=False):
            args = build_parser({}).parse_args([])
        self.assertEqual(args.camera_timelapse_interval_seconds, 30)
        self.assertEqual(args.camera_timelapse_max_mb, 1024)

    def test_ntfy_settings_require_https_and_topic_when_enabled(self):
        config = config_from_mapping(
            {
                "ntfy_enabled": True,
                "ntfy_server_url": "https://ntfy.example.test/base",
                "ntfy_topic": "private_topic-1",
            }
        )
        self.assertTrue(config.ntfy_enabled)
        self.assertEqual(config.ntfy_server_url, "https://ntfy.example.test/base")
        self.assertFalse(config.ntfy_include_job_name)
        with self.assertRaises(ValueError):
            config_from_mapping({"ntfy_enabled": True, "ntfy_topic": ""})
        with self.assertRaises(ValueError):
            config_from_mapping({"ntfy_server_url": "http://ntfy.example.test", "ntfy_topic": "topic"})
        with self.assertRaises(ValueError):
            config_from_mapping({"ntfy_topic": "topic with spaces"})

    def test_ntfy_token_is_secret_service_only_and_never_falls_back_to_json(self):
        stored = {}
        keyring = SimpleNamespace(
            set_password=lambda service, user, value: stored.update({(service, user): value}),
            get_password=lambda service, user: stored.get((service, user)),
            delete_password=lambda service, user: stored.pop((service, user), None),
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            with patch("config.config_path", return_value=path), patch("config._keyring_module", return_value=keyring):
                save_settings(
                    {
                        "ntfy_enabled": True,
                        "ntfy_server_url": "https://ntfy.example.test",
                        "ntfy_topic": "private_topic",
                        "ntfy_token": "secret-ntfy-token",
                    }
                )
                contents = path.read_text(encoding="utf-8")
                self.assertNotIn("secret-ntfy-token", contents)
                self.assertNotIn("ntfy_token", contents)
                self.assertEqual(load_settings()["ntfy_token"], "secret-ntfy-token")

            with patch("config.config_path", return_value=path), patch("config._keyring_module", return_value=None):
                with self.assertRaisesRegex(ValueError, "Secret Service"):
                    save_settings(
                        {
                            "ntfy_enabled": True,
                            "ntfy_server_url": "https://ntfy.example.test",
                            "ntfy_topic": "private_topic",
                            "ntfy_token": "must-not-be-saved",
                        }
                    )
                self.assertNotIn("must-not-be-saved", path.read_text(encoding="utf-8"))

    def test_invalid_camera_url_is_not_written_to_logs(self):
        secret_url = "file://camera-user:camera-password@printer/live"
        with patch.dict("os.environ", {"KOBRA_CAMERA_URL": secret_url}, clear=False):
            with self.assertLogs("config", level="WARNING") as captured:
                self.assertEqual(setting_default("camera_url", {}), "")
        self.assertNotIn("camera-user", "\n".join(captured.output))
        self.assertNotIn("camera-password", "\n".join(captured.output))

        with TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            path.write_text(json.dumps({"camera_url": secret_url}), encoding="utf-8")
            with patch("config.config_path", return_value=path), self.assertLogs("config", level="WARNING") as captured:
                load_settings()
        self.assertNotIn("camera-user", "\n".join(captured.output))
        self.assertNotIn("camera-password", "\n".join(captured.output))

    def test_environment_value_has_priority_over_saved_value(self):
        with patch.dict("os.environ", {"KOBRA_MODE": "cloud"}, clear=False):
            self.assertEqual(setting_default("mode", {"mode": "lan"}), "cloud")

    def test_environment_overrides_saved_value_with_canonical_type(self):
        with patch.dict("os.environ", {"KOBRA_POLL": "7"}, clear=False):
            self.assertEqual(setting_default("poll", {"poll": 30}), 7)

    def test_alert_settings_use_validated_environment_and_parser_defaults(self):
        environment = {
            "KOBRA_NOTIFY_JOB_EVENTS": "no",
            "KOBRA_ALERT_PAUSE_MINUTES": "15",
            "KOBRA_ALERT_STALE_SECONDS": "120",
            "KOBRA_ALERT_TEMPERATURE_DELTA_C": "12.5",
            "KOBRA_ALERT_TEMPERATURE_MINUTES": "3",
            "KOBRA_ALERT_COOLDOWN_MINUTES": "45",
        }
        with patch.dict("os.environ", environment, clear=False):
            args = build_parser({}).parse_args([])
        self.assertFalse(args.notify_job_events)
        self.assertEqual(args.alert_pause_minutes, 15)
        self.assertEqual(args.alert_stale_seconds, 120)
        self.assertEqual(args.alert_temperature_delta_c, 12.5)
        self.assertEqual(args.alert_temperature_minutes, 3)
        self.assertEqual(args.alert_cooldown_minutes, 45)
        with self.assertRaises(ValueError):
            config_from_mapping({"alert_pause_minutes": 7})

    def test_keyring_keeps_cloud_token_out_of_settings_file(self):
        stored = {}
        keyring = SimpleNamespace(
            set_password=lambda service, user, value: stored.update({(service, user): value}),
            get_password=lambda service, user: stored.get((service, user)),
            delete_password=lambda service, user: stored.pop((service, user), None),
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "settings.json"
            with patch("config.config_path", return_value=path), patch("config._keyring_module", return_value=keyring):
                save_settings({"cloud_token": "secret-token", "poll": 15})
                self.assertNotIn("cloud_token", path.read_text(encoding="utf-8"))
                self.assertEqual(load_settings()["cloud_token"], "secret-token")

    def test_latest_queue_replaces_stale_snapshot(self):
        target = queue.Queue(maxsize=1)
        put_latest(target, "old")
        put_latest(target, "new")
        self.assertEqual(target.get_nowait(), "new")

    def test_reconnect_backoff_is_bounded_and_resets(self):
        backoff = ReconnectBackoff(base=5, maximum=10)
        with patch("telemetry.random.uniform", return_value=0):
            delays = [backoff.next_delay() for _ in range(5)]
            self.assertEqual(delays, [5, 10, 10, 10, 10])
        backoff.reset()
        with patch("telemetry.random.uniform", return_value=0):
            self.assertEqual(backoff.next_delay(), 5)

    def test_ppm_reader_accepts_comments_and_rejects_oversized_frames(self):
        payload = b"P6\n# comment\n2 1\n255\n" + bytes((1, 2, 3, 4, 5, 6))
        self.assertEqual(read_ppm_frame(io.BytesIO(payload)), b"P6\n2 1\n255\n" + bytes((1, 2, 3, 4, 5, 6)))
        oversized = b"P6\n2000 2000\n255\n"
        with self.assertRaises(ValueError):
            read_ppm_frame(io.BytesIO(oversized))

    def test_ppm_reader_handles_multiple_frames_and_truncated_payloads(self):
        frame = b"P6\n1 1\n255\n" + bytes((1, 2, 3))
        stream = io.BytesIO(frame + frame)
        self.assertEqual(read_ppm_frame(stream), frame)
        self.assertEqual(read_ppm_frame(stream), frame)
        self.assertIsNone(read_ppm_frame(io.BytesIO(b"P6\n2 1\n255\n\x00")))

    def test_ppm_reader_rejects_unbounded_header_tokens(self):
        oversized_token = b"P6\n" + b"9" * 65 + b"\n1\n255\n"
        with self.assertRaises(ValueError):
            read_ppm_frame(io.BytesIO(oversized_token))

    def test_camera_command_is_noninteractive_and_bounded(self):
        command = build_camera_command("http://printer:18088/flv", "high")
        self.assertIn("-nostdin", command)
        self.assertIn("0.033333", command[command.index("-vf") + 1])
        self.assertIn("min(iw,1920)", command[command.index("-vf") + 1])
        self.assertIn("min(ih,1080)", command[command.index("-vf") + 1])
        self.assertIn("flags=lanczos", command[command.index("-vf") + 1])
        self.assertEqual(command[command.index("-fps_mode") + 1], "passthrough")
        self.assertEqual(command[command.index("-i") + 1], "http://printer:18088/flv")

    def test_camera_quality_labels_match_all_processing_limits(self):
        for quality, (width, height, fps) in CAMERA_QUALITY_MODES.items():
            command = build_camera_command("http://printer/live", quality)
            video_filter = command[command.index("-vf") + 1]
            interval = float(video_filter.partition("gte(t-prev_selected_t,")[2].partition(")")[0])
            with self.subTest(quality=quality):
                self.assertGreater(interval, 1 / fps - 1e-8)
                self.assertLess(interval, 1 / fps)
                self.assertIn(f"min(iw,{width})", video_filter)
                self.assertIn(f"min(ih,{height})", video_filter)
                for language in ("ru", "en"):
                    label = SETTINGS_TEXT[language][f"camera_quality_{quality}"]
                    self.assertIn(f"{width}×{height}", label)
                    self.assertIn(f"{fps} FPS", label)

    def test_worker_controller_stops_a_monitor_generation(self):
        stopped = threading.Event()

        class FakeMonitor:
            def __init__(self, event):
                self.event = event

            async def run(self):
                while not self.event.is_set():
                    await asyncio.sleep(0.01)
                stopped.set()

        args = SimpleNamespace(mode="lan", ip="192.168.1.2", cloud_token="", camera=False)
        controller = WorkerController(
            args,
            lambda event, _publish: FakeMonitor(event),
            lambda _event, _publish: None,
            lambda _value: None,
            lambda _value: None,
            lambda error: error,
        )
        controller.start()
        self.assertIsNotNone(controller.monitor_thread)
        self.assertTrue(controller.stop(timeout=1))
        self.assertTrue(stopped.wait(0.1))
        self.assertEqual(controller.state, WorkerState.STOPPED)
        self.assertGreaterEqual(controller.metrics.snapshot().updates, 0)

    def test_worker_controller_start_is_idempotent_and_invalidates_old_callbacks(self):
        callbacks = []
        first_update = threading.Event()

        class FakeMonitor:
            def __init__(self, event, publish):
                self.event = event
                self.publish = publish

            async def run(self):
                self.publish("old")
                while not self.event.is_set():
                    await asyncio.sleep(0.01)

        args = SimpleNamespace(mode="lan", ip="192.168.1.2", cloud_token="", camera=False)
        controller = WorkerController(
            args,
            lambda event, publish: FakeMonitor(event, publish),
            lambda _event, _publish: None,
            lambda value: (callbacks.append(value), first_update.set()),
            lambda _value: None,
            lambda error: error,
        )
        self.assertTrue(controller.start())
        self.assertFalse(controller.start())
        self.assertEqual(controller.state, WorkerState.RUNNING)
        self.assertTrue(first_update.wait(0.2))
        old_monitor = controller.monitor
        self.assertTrue(controller.stop(timeout=1))
        old_monitor.publish("stale")
        self.assertEqual(callbacks, ["old"])

    def test_worker_controller_keeps_an_immediate_monitor_failure_state(self):
        class FailingMonitor:
            async def run(self):
                raise RuntimeError("monitor startup failed")

        class ReturningMonitor:
            async def run(self):
                return None

        class ImmediateThread:
            def __init__(self, *, target, **_kwargs):
                self.target = target

            def start(self):
                self.target()

            def is_alive(self):
                return False

        with patch("worker_runtime.threading.Thread", ImmediateThread):
            for monitor_type in (FailingMonitor, ReturningMonitor):
                with self.subTest(monitor=monitor_type.__name__):
                    camera_events = []

                    class FakeCamera:
                        def __init__(self, event):
                            self.event = event

                        def run(self):
                            camera_events.append(self.event.is_set())

                        def stop(self):
                            self.event.set()

                    controller = WorkerController(
                        SimpleNamespace(mode="lan", ip="192.168.1.2", cloud_token="", camera=True),
                        lambda _event, _publish, monitor_type=monitor_type: monitor_type(),
                        lambda event, _publish: FakeCamera(event),
                        lambda _value: None,
                        lambda _value: None,
                        lambda error: error,
                    )
                    self.assertTrue(controller.start())
                    self.assertEqual(controller.state, WorkerState.FAILED)
                    self.assertEqual(camera_events, [True])
                    self.assertEqual(controller.metrics.snapshot().errors, 1)

    def test_worker_controller_reports_factory_failure_without_raising(self):
        args = SimpleNamespace(mode="lan", ip="192.168.1.2", cloud_token="", camera=True)
        controller = WorkerController(
            args,
            lambda _event, _publish: (_ for _ in ()).throw(RuntimeError("monitor factory")),
            lambda _event, _publish: None,
            lambda _value: None,
            lambda _value: None,
            lambda error: error,
        )
        self.assertFalse(controller.start())
        self.assertEqual(controller.state, WorkerState.FAILED)
        self.assertEqual(controller.metrics.snapshot().errors, 1)

    def test_cloud_printer_selection_accepts_string_api_ids(self):
        monitor = CloudMonitor(
            token="token",
            auth_mode="web",
            region="international",
            printer_id=42,
            printer_name=None,
            poll=15,
            publish=lambda _snapshot: None,
            stop_event=threading.Event(),
        )
        selected = monitor._select_printer([{"id": "42", "name": "Kobra"}])
        self.assertEqual(selected["name"], "Kobra")

    def test_cloud_printer_selection_matches_names_case_insensitively(self):
        monitor = CloudMonitor(
            token="token",
            auth_mode="web",
            region="international",
            printer_id=None,
            printer_name="kobra s1",
            poll=15,
            publish=lambda _snapshot: None,
            stop_event=threading.Event(),
        )
        selected = monitor._select_printer([{"id": 7, "name": "Kobra S1"}, {"id": 8, "name": "Other"}])
        self.assertEqual(selected["id"], 7)

    def test_error_diagnostics_redact_secrets_and_have_a_bound(self):
        message = redact_message("prefix secret-token " + ("x" * 300), "secret-token")
        self.assertNotIn("secret-token", message)
        self.assertLessEqual(len(message), 240)
        jwt = "eyJhbGciOiJSUzI1NiJ9abcdefgh." + ("a" * 30) + "." + ("b" * 30)
        self.assertNotIn(jwt, redact_message("token=" + jwt))

    def test_runtime_metrics_are_thread_safe_and_bounded(self):
        metrics = RuntimeMetrics()
        metrics.record_update()
        metrics.record_camera_frame()
        metrics.record_camera_drop()
        metrics.record_reconnect()
        metrics.record_error("x" * 500)
        snapshot = metrics.snapshot()
        self.assertEqual(snapshot.updates, 1)
        self.assertEqual(snapshot.camera_frames, 1)
        self.assertEqual(snapshot.dropped_camera_frames, 1)
        self.assertEqual(snapshot.reconnects, 1)
        self.assertEqual(snapshot.errors, 1)
        self.assertEqual(len(snapshot.last_error), 240)
        self.assertEqual(
            metrics.debug_fields(),
            {"updates": 1, "camera_frames": 1, "camera_drops": 1, "errors": 1, "reconnects": 1},
        )

    def test_camera_stop_terminates_the_process_group(self):
        class FakeProcess:
            pid = 1234

            def poll(self):
                return None

            def wait(self, timeout=None):
                return 0

        stop_event = threading.Event()
        stream = CameraStream("http://printer:18088/flv", lambda _frame: None, stop_event)
        stream.process = FakeProcess()
        with patch("camera.os.killpg") as kill_group:
            stream.stop()
        self.assertTrue(stop_event.is_set())
        kill_group.assert_called_once()
        self.assertIsNone(stream.process)

    def test_camera_missing_ffmpeg_stops_without_raising(self):
        stop_event = threading.Event()

        def missing_ffmpeg(*_args, **_kwargs):
            stop_event.set()
            raise OSError("ffmpeg not found")

        stream = CameraStream("http://printer:18088/flv", lambda _frame: None, stop_event)
        with patch("camera.subprocess.Popen", side_effect=missing_ffmpeg):
            stream.run()
        self.assertTrue(stop_event.is_set())
        self.assertEqual(str(stream.last_error), "ffmpeg not found")

    def test_camera_reports_missing_ffmpeg_stdout(self):
        stop_event = threading.Event()

        class FakeProcess:
            pid = 1234
            stdout = None

            def poll(self):
                return 0

        def missing_stdout(*_args, **_kwargs):
            stop_event.set()
            return FakeProcess()

        stream = CameraStream("http://printer:18088/flv", lambda _frame: None, stop_event)
        with patch("camera.subprocess.Popen", side_effect=missing_stdout):
            stream.run()
        self.assertIsInstance(stream.last_error, Exception)
        self.assertEqual(str(stream.last_error), "ffmpeg stdout unavailable")

    def test_camera_records_truncated_stream_before_reconnect(self):
        stop_event = threading.Event()

        class FakeProcess:
            pid = 1234
            stdout = io.BytesIO(b"P6\n1 1\n255\n\x00")

            def poll(self):
                return None

            def wait(self, timeout=None):
                stop_event.set()
                return 0

        stream = CameraStream("http://printer:18088/flv", lambda _frame: None, stop_event)
        with patch("camera.subprocess.Popen", return_value=FakeProcess()), patch("camera.os.killpg"):
            stream.run()
        self.assertEqual(str(stream.last_error), "camera stream ended")

    def test_cli_does_not_accept_or_expose_cloud_token(self):
        parser = build_parser({"mode": "cloud"})
        self.assertNotIn("--cloud-token", parser.format_help())
        with self.assertRaises(SystemExit):
            parser.parse_args(["--cloud-token", "secret-token"])

    def test_cli_namespace_keeps_non_cli_cloud_token_for_config(self):
        args = build_parser({"cloud_token": "secret-token"}).parse_args([])
        self.assertEqual(args.cloud_token, "secret-token")

    def test_cli_keeps_ntfy_secret_hidden_and_rejects_token_argument(self):
        parser = build_parser({"ntfy_enabled": True, "ntfy_topic": "private_topic", "ntfy_token": "secret-token"})
        args = parser.parse_args([])
        self.assertTrue(args.ntfy_enabled)
        self.assertEqual(args.ntfy_token, "secret-token")
        self.assertNotIn("--ntfy-token", parser.format_help())
        self.assertNotIn("secret-token", parser.format_help())
        with self.assertRaises(SystemExit):
            parser.parse_args(["--ntfy-token", "secret-token"])

    def test_cloud_read_actions_are_explicit_and_do_not_add_token_arguments(self):
        parser = build_parser({"mode": "cloud", "cloud_token": "secret-token"})
        files = parser.parse_args(["--list-cloud-files"])
        history = parser.parse_args(["--sync-cloud-history"])
        self.assertTrue(files.list_cloud_files)
        self.assertTrue(history.sync_cloud_history)
        self.assertNotIn("secret-token", parser.format_help())
        with self.assertRaises(SystemExit):
            parser.parse_args(["--list-cloud-files", "--sync-cloud-history"])

    def test_cli_exposes_application_version(self):
        parser = build_parser({})
        self.assertIn("--version", parser.format_help())
        output = io.StringIO()
        with patch("sys.stdout", output), self.assertRaises(SystemExit) as result:
            parser.parse_args(["--version"])
        self.assertEqual(result.exception.code, 0)
        self.assertRegex(output.getvalue(), r"0\.1\.0")


if __name__ == "__main__":
    unittest.main()
