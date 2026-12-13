from __future__ import annotations

import unittest
import queue
import threading
from types import SimpleNamespace

from domain import Snapshot, TelemetryEvent, format_telemetry_details
from kobra_osd import build_parser
from localization import UI_TEXT
from print_history import printer_history_path
from print_history import PrintRecord, PrintHistoryTracker, summarize_history


def record(material: str, usage: str, unit: int | None, slot: int | None) -> PrintRecord:
    return PrintRecord(
        record_id=f"{material}-{usage}-{unit}-{slot}",
        job="part.gcode.3mf",
        outcome="completed",
        completed_at="2026-12-09T12:00:00+00:00",
        material=material,
        material_usage=usage,
        feed_unit=unit,
        feed_slot=slot,
    )


class HistoryAnalyticsTests(unittest.TestCase):
    def test_totals_only_usage_reported_as_grams_and_groups_slots(self):
        result = summarize_history(
            (
                record("PLA", "12.5 g", 1, 2),
                record("PLA", "7g", 1, 2),
                record("PETG", "0.2 kg", 2, 1),
                record("ABS", "22", 1, 1),
            )
        )
        self.assertEqual(result["materials"]["PLA"]["usage_grams"], 19.5)
        self.assertEqual(result["materials"]["PETG"]["usage_records"], 0)
        self.assertEqual(result["materials"]["ABS"]["usage_records"], 0)
        self.assertEqual(result["feeders"]["ACE 1 · slot 2"]["usage_grams"], 19.5)

    def test_tracker_retains_last_observed_ace_feed_slot(self):
        tracker = PrintHistoryTracker()
        active = SimpleNamespace(
            phase="printing",
            raw_status="printing",
            raw_phase="printing",
            status="Печать",
            job="part.gcode.3mf",
            task_id="42",
            ip="192.168.1.50",
            progress=60,
            print_time="00:10:00",
            filament_material="PLA",
            supplies_usage="12 g",
            model="Kobra S1",
            event_history=(SimpleNamespace(feed_source="ace", feed_unit=1, feed_box=1, feed_slot=2),),
        )
        self.assertIsNone(tracker.observe(active))
        finished = SimpleNamespace(
            phase="finished",
            raw_status="finished",
            raw_phase="finished",
            status="Завершено",
            job="part.gcode.3mf",
            task_id="42",
            ip="192.168.1.50",
            progress=100,
            print_time="00:10:00",
            filament_material="PLA",
            supplies_usage="12 g",
            model="Kobra S1",
            event_history=(),
        )
        saved = tracker.observe(finished)
        self.assertIsNotNone(saved)
        self.assertEqual((saved.feed_unit, saved.feed_slot), (1, 2))

    def test_known_pause_reason_is_localized_and_unknown_code_is_preserved(self):
        snapshot = Snapshot(status="Пауза", phase="paused", error_code=11518)
        text = format_telemetry_details(snapshot, UI_TEXT["ru"], status_text="Пауза", phase_text="Пауза")
        self.assertIn("застревание филамента", text)
        unknown = Snapshot(status="Пауза", phase="paused", error_code=19999, error_message="unmapped reason")
        text = format_telemetry_details(unknown, UI_TEXT["en"], status_text="Paused", phase_text="Paused")
        self.assertIn("unmapped reason", text)

    def test_additional_printer_ips_are_repeatable_and_histories_do_not_expose_ip(self):
        args = build_parser(stored={}).parse_args(
            [
                "--ip",
                "192.168.1.50",
                "--additional-ip",
                "192.168.1.51",
                "--additional-ip",
                "192.168.1.52",
                "--no-notifications",
            ]
        )
        self.assertEqual(args.additional_ip, ["192.168.1.51", "192.168.1.52"])
        self.assertFalse(args.notifications)
        path = printer_history_path("192.168.1.51")
        self.assertNotIn("192.168.1.51", str(path))
        self.assertNotEqual(path, printer_history_path("192.168.1.52"))

    def test_print_notifications_dedupe_updates_and_announce_resume(self):
        app = object.__new__(__import__("kobra_osd").GtkOSD)
        app.args = SimpleNamespace(mode="lan", notifications=True)
        app._history_lock = threading.Lock()
        app.history_tracker = PrintHistoryTracker()
        app._last_notified_event = None
        app._notification_updates = queue.SimpleQueue()
        app._updates = queue.Queue(maxsize=1)

        def snapshot(phase: str, action: str) -> Snapshot:
            return Snapshot(
                phase=phase,
                raw_phase=phase,
                raw_status=phase,
                job="part.gcode.3mf",
                task_id="42",
                last_event=TelemetryEvent(kind="print", action=action, phase=phase, job_state=phase),
            )

        app.update(snapshot("printing", "start"))
        app.update(snapshot("printing", "update"))
        app.update(snapshot("paused", "update"))
        app.update(snapshot("printing", "update"))
        notifications = []
        while True:
            try:
                notifications.append(app._notification_updates.get_nowait())
            except queue.Empty:
                break
        self.assertEqual([item[0] for item in notifications], ["printing", "paused", "resumed"])


if __name__ == "__main__":
    unittest.main()
