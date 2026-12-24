"""Small real-widget GTK smoke checks for CI/Xvfb and desktop validation."""

from __future__ import annotations

import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from domain import AceBoxDetail, Snapshot, TelemetryEvent
from localization import UI_TEXT
from print_history import PrintRecord


class GtkSmokeTests(unittest.TestCase):
    def _args(self, language: str) -> SimpleNamespace:
        return SimpleNamespace(
            mode="lan",
            ip="",
            cloud_token="",
            cloud_auth_mode="web",
            cloud_region="international",
            cloud_printer_id=None,
            cloud_printer_name=None,
            camera_url="",
            geometry="520x470+20+20",
            opacity=0.84,
            poll=15,
            spool_low_threshold_grams=50.0,
            fullscreen=False,
            camera=False,
            notifications=True,
            language=language,
            log_level="INFO",
        )

    def test_contextual_printer_actions_follow_confirmed_live_states(self):
        if not os.environ.get("DISPLAY"):
            self.skipTest("GTK smoke requires a display or Xvfb")
        try:
            from kobra_osd import GtkOSD, load_gtk_modules

            Gtk, *_ = load_gtk_modules()
            initialized, _argv = Gtk.init_check()
            if not initialized:
                self.skipTest("GTK could not initialize the configured display")
        except (ImportError, ModuleNotFoundError, RuntimeError) as exc:
            self.skipTest(f"GTK runtime is unavailable: {exc}")

        with TemporaryDirectory() as directory, patch.object(GtkOSD, "_start_workers", lambda _self: None):
            app = GtkOSD(self._args("en"), history_path=Path(directory) / "history.sqlite3")
            client = SimpleNamespace(is_connected=True)
            app._session = SimpleNamespace(monitor=SimpleNamespace(_client=client), stop=lambda: None)

            def labels() -> list[str]:
                return [button.get_accessible().get_name() for button in app._inline_action_box.get_children()]

            app.snapshot = Snapshot(connected=True, status="PRINTING", phase="printing", task_id="task-1")
            app._last_snapshot_at = time.monotonic()
            app._update_accessible_controls()
            self.assertEqual(labels(), ["Pause", "Stop"])
            self.assertTrue(all(button.get_sensitive() for button in app._inline_action_box.get_children()))

            app.snapshot = Snapshot(
                connected=True,
                status="PRINTING",
                phase="printing",
                task_id="task-1",
                error_message="heater warning",
            )
            app._update_accessible_controls()
            self.assertEqual(labels(), ["Pause", "Stop", "Details"])

            app.snapshot = Snapshot(connected=True, status="Paused", phase="paused", task_id="task-1")
            app._update_accessible_controls()
            self.assertEqual(labels(), ["Resume", "Stop"])

            app.snapshot = Snapshot(connected=True, status="Busy", phase="unknown", task_id="task-1")
            app._update_accessible_controls()
            self.assertEqual(labels(), ["Details"])

            app.snapshot = Snapshot(
                connected=True,
                status="Busy",
                phase="feeding",
                ace_details=(
                    AceBoxDetail(
                        index=1, box_id=0, feed_phase="feeding", feed_slot=1, feed_activity_received_at=time.monotonic()
                    ),
                ),
            )
            app._update_accessible_controls()
            self.assertEqual(labels(), ["Finish ACE feed"])

            app.snapshot = Snapshot(
                connected=True,
                status="Busy",
                phase="feeding",
                ace_details=(AceBoxDetail(index=1, box_id=0),),
                last_event=TelemetryEvent(
                    kind="multiColorBox",
                    phase="feeding",
                    feed_source="ace",
                    feed_box=0,
                    feed_slot=1,
                    received_at=time.monotonic(),
                ),
            )
            app._update_accessible_controls()
            self.assertEqual(labels(), ["Finish ACE feed"])

            app.snapshot = Snapshot(
                connected=True,
                status="Busy",
                phase="feeding",
                ace_details=(
                    AceBoxDetail(
                        index=1,
                        box_id=None,
                        feed_phase="feeding",
                        feed_slot=1,
                        feed_activity_received_at=time.monotonic(),
                    ),
                ),
            )
            app._update_accessible_controls()
            self.assertEqual(labels(), ["Details"])

            app.snapshot = Snapshot(connected=True, status="PRINTING", phase="printing", task_id="task-1")
            app._last_snapshot_at = time.monotonic() - 60
            app._update_accessible_controls()
            self.assertEqual(labels(), ["Connection settings", "Details"])

            app._last_snapshot_at = time.monotonic()
            client.is_connected = False
            app._update_accessible_controls()
            self.assertEqual(labels(), ["Pause", "Stop"])
            self.assertFalse(any(button.get_sensitive() for button in app._inline_action_box.get_children()))
            app.close()

    def test_osd_and_settings_construct_in_both_languages(self):
        if not os.environ.get("DISPLAY"):
            self.skipTest("GTK smoke requires a display or Xvfb")
        try:
            from kobra_osd import GtkOSD, GtkPrintHistory, GtkSettingsDialog, load_gtk_modules
            from eta_estimator import EtaEstimate

            Gtk, *_ = load_gtk_modules()
            initialized, _argv = Gtk.init_check()
            if not initialized:
                self.skipTest("GTK could not initialize the configured display")
        except (ImportError, ModuleNotFoundError, RuntimeError) as exc:
            self.skipTest(f"GTK runtime is unavailable: {exc}")

        for language, expected in (("ru", "Сохранить и подключить"), ("en", "Save and connect")):
            with TemporaryDirectory() as directory, patch.object(GtkOSD, "_start_workers", lambda _self: None):
                app = GtkOSD(self._args(language), history_path=Path(directory) / "history.json")
                app._eta_display = EtaEstimate(
                    state="low_confidence",
                    expected_seconds=1800,
                    minimum_seconds=1200,
                    maximum_seconds=2400,
                    confidence="low",
                )
                eta_text = UI_TEXT[language]["eta_osd_range_low"].format(minimum="0:20:00", maximum="0:40:00")
                self.assertEqual(app._eta_subline(), eta_text)
                app._update_accessible_summary()
                self.assertIn(eta_text, app.area.get_accessible().get_description())
                self.assertEqual(app.area.get_accessible().get_name(), UI_TEXT[language]["dashboard_accessible"])
                self.assertTrue(app._accessible_controls["settings"].get_can_focus())
                self.assertEqual(
                    app._accessible_controls["settings"].get_accessible().get_name(), UI_TEXT[language]["settings_hint"]
                )
                settings = GtkSettingsDialog(app)
                self.assertEqual(settings.text["save"], expected)
                self.assertEqual(settings._combos["camera_timelapse_interval_seconds"].get_active_id(), "10")
                self.assertEqual(settings._combos["camera_timelapse_max_mb"].get_active_id(), "512")
                self.assertFalse(settings._check_ntfy_enabled.get_active())
                self.assertEqual(settings._entries["ntfy_server_url"].get_text(), "https://ntfy.sh")
                self.assertEqual(settings._entries["ntfy_topic"].get_text(), "")
                self.assertEqual(settings._entries["ntfy_token"].get_text(), "")
                self.assertFalse(settings._check_ha_mqtt_enabled.get_active())
                self.assertEqual(settings._entries["ha_mqtt_host"].get_text(), "")
                self.assertEqual(settings._entries["ha_mqtt_port"].get_text(), "1883")
                self.assertEqual(settings._entries["ha_mqtt_password"].get_text(), "")
                self.assertFalse(settings._check_ha_energy_enabled.get_active())
                self.assertEqual(settings._entries["ha_energy_url"].get_text(), "")
                self.assertEqual(settings._entries["ha_energy_entity_id"].get_text(), "")
                self.assertEqual(settings._entries["ha_energy_token"].get_text(), "")
                settings._set_advanced(True)
                self.assertTrue(settings._check_ntfy_enabled.get_visible())
                self.assertTrue(settings._check_ha_mqtt_enabled.get_visible())
                self.assertTrue(settings._check_ha_energy_enabled.get_visible())
                self.assertTrue(settings._mode_buttons["lan"].get_active())
                self.assertFalse(settings._mode_buttons["cloud"].get_active())
                previews = []
                settings._notice = lambda title, message, tone: previews.append((title, message, tone))
                settings._preview_alert_rules()
                self.assertEqual(previews[0][0], settings.text["alert_preview_title"])
                self.assertIn(settings.text["alert_preview_job_events"], previews[0][1])
                self.assertIn(settings.text["alert_preview_cooldown"].format(minutes=30), previews[0][1])
                settings._mode_buttons["cloud"].clicked()
                self.assertEqual(settings._vars["mode"], "cloud")
                self.assertTrue(settings._mode_buttons["cloud"].get_active())
                settings._mode_buttons["lan"].clicked()
                self.assertEqual(settings._vars["mode"], "lan")
                settings.close()
                app.history_store.add(
                    PrintRecord(
                        record_id="gtk-journal-fixture",
                        job="Owner journal fixture",
                        outcome="completed",
                        completed_at="2026-12-19T10:00:00+00:00",
                    )
                )
                app.annotation_store.update("gtk-journal-fixture", note="Clean surface", tags="PLA, repeat")
                history = GtkPrintHistory(app)
                self.assertFalse(history.chart_expander.get_expanded())
                self.assertEqual(history.chart_day_combo.get_active_id(), "all")
                history.chart_period_combo.set_active_id("30")
                self.assertEqual(history.chart_day_combo.get_active_id(), "all")
                self.assertEqual(history.since_entry.get_text(), "")
                self.assertEqual(history.until_entry.get_text(), "")
                self.assertEqual(
                    history.chart_expander.get_label(), UI_TEXT[language]["history_analytics_period"].format(days=30)
                )
                self.assertEqual(
                    history.chart.get_accessible().get_name(),
                    UI_TEXT[language]["history_analytics_period"].format(days=30),
                )
                parsed_history = history._parse_chart_records(app.history_store.records)
                latest_day = max(item[1] for item in parsed_history if item[1] is not None)
                first_bucket = GtkPrintHistory._chart_buckets(latest_day, 30)[0]
                history.chart_day_combo.set_active_id(f"{first_bucket[0].isoformat()}/{first_bucket[1].isoformat()}")
                self.assertEqual(history.since_entry.get_text(), first_bucket[0].isoformat())
                self.assertEqual(history.until_entry.get_text(), first_bucket[1].isoformat())
                history._reset_filters()
                self.assertEqual(history.chart_day_combo.get_active_id(), "all")
                history.chart_period_combo.set_active_id("90")
                row = history.listbox.get_children()[0]
                card = row.get_child()
                journal_button = next(
                    child for child in card.get_children() if isinstance(child, Gtk.Button) and child.get_label()
                )
                self.assertEqual(journal_button.get_label(), UI_TEXT[language]["history_journal_edit"])
                self.assertTrue(
                    any(
                        isinstance(child, Gtk.Label) and "Clean surface" in child.get_text()
                        for child in card.get_children()
                    )
                )
                history.chart_expander.set_expanded(True)
                self.assertTrue(history.chart_expander.get_expanded())
                history.window.destroy()
                app.close()

    def test_four_ace_dashboard_fits_workarea_and_has_accessible_actions(self):
        if not os.environ.get("DISPLAY"):
            self.skipTest("GTK smoke requires a display or Xvfb")
        try:
            from kobra_osd import GtkOSD, load_gtk_modules

            Gtk, *_ = load_gtk_modules()
            initialized, _argv = Gtk.init_check()
            if not initialized:
                self.skipTest("GTK could not initialize the configured display")
        except (ImportError, ModuleNotFoundError, RuntimeError) as exc:
            self.skipTest(f"GTK runtime is unavailable: {exc}")

        with TemporaryDirectory() as directory, patch.object(GtkOSD, "_start_workers", lambda _self: None):
            args = self._args("en")
            args.camera = True
            app = GtkOSD(
                args,
                history_path=Path(directory) / "history.sqlite3",
                timelapse_dir=Path(directory) / "timelapses",
            )
            app.snapshot = Snapshot(
                connected=True,
                status="PRINTING",
                job="Four ACE fixture",
                progress=45,
                remaining="01:23:45",
                nozzle="220°C",
                bed="60°C",
                ace_details=tuple(
                    AceBoxDetail(index=index, box_id=index, loaded_slot=2 if index == 1 else None, slots=())
                    for index in range(1, 5)
                ),
            )
            app._workarea_height = lambda: 768
            app._sync_display_size()
            app._update_accessible_summary()
            self.assertEqual(app._area_height, 1159)
            self.assertEqual(app._viewport_height, 728)
            self.assertGreater(app._area_height, app._viewport_height)
            self.assertEqual(app.area.get_accessible().get_name(), UI_TEXT["en"]["dashboard_accessible"])
            description = app.area.get_accessible().get_description()
            self.assertIn("45%", description)
            self.assertIn("ACE PRO 1", description)
            self.assertIn("Slot 3 selected", description)
            self.assertTrue(app._accessible_controls["history"].get_can_focus())
            self.assertTrue(app._timelapse_accessible_button.get_visible())
            self.assertNotIn("controls", app._accessible_controls)
            inline_buttons = app._inline_action_box.get_children()
            self.assertEqual(
                [button.get_accessible().get_name() for button in inline_buttons],
                [UI_TEXT["en"]["action_connection"], UI_TEXT["en"]["action_details"]],
            )
            app._timelapse_accessible_button.clicked()
            self.assertEqual(app.timelapse_manager.status().state, "armed")
            self.assertEqual(
                app._timelapse_accessible_button.get_accessible().get_name(),
                UI_TEXT["en"]["timelapse_button_armed"],
            )
            app._timelapse_accessible_button.clicked()
            self.assertEqual(app.timelapse_manager.status().state, "idle")
            tab_event = SimpleNamespace(keyval=app.Gdk.KEY_Tab, state=0)
            app._key_press(app.window, tab_event)
            self.assertIs(app.window.get_focus(), inline_buttons[0])
            app._key_press(app.window, tab_event)
            self.assertIs(app.window.get_focus(), inline_buttons[1])
            reverse_tab = SimpleNamespace(
                keyval=app.Gdk.KEY_Tab,
                state=app.Gdk.ModifierType.SHIFT_MASK,
            )
            app._key_press(app.window, reverse_tab)
            self.assertIs(app.window.get_focus(), inline_buttons[0])

            visible_area_height = app._area_height
            app._camera_accessible_button.clicked()
            self.assertLess(app._area_height, visible_area_height)
            self.assertGreater(app._area_height, 804)
            self.assertEqual(app._camera_accessible_button.get_accessible().get_name(), UI_TEXT["en"]["camera_show"])
            app.close()

    def test_long_job_names_and_synthetic_camera_frames_in_both_languages(self):
        if not os.environ.get("DISPLAY"):
            self.skipTest("GTK smoke requires a display or Xvfb")
        try:
            from kobra_osd import GtkOSD, load_gtk_modules

            Gtk, *_ = load_gtk_modules()
            initialized, _argv = Gtk.init_check()
            if not initialized:
                self.skipTest("GTK could not initialize the configured display")
        except (ImportError, ModuleNotFoundError, RuntimeError) as exc:
            self.skipTest(f"GTK runtime is unavailable: {exc}")

        fixtures = (
            ("ru", "ОченьДлинноеИмяЗадания_сохраняющее_понятное_начало_и_суффикс.gcode"),
            ("en", "AnExtremelyLongPrintJobNameThatKeepsTheUsefulStartAndFileSuffix.gcode"),
        )
        frame = b"P6\n16 9\n255\n" + bytes((180, 90, 45)) * (16 * 9)
        with patch.object(GtkOSD, "_start_workers", lambda _self: None):
            for language, job in fixtures:
                with self.subTest(language=language), TemporaryDirectory() as directory:
                    args = self._args(language)
                    args.camera = True
                    args.notifications = False
                    app = GtkOSD(
                        args,
                        history_path=Path(directory) / "history.json",
                        launcher_progress=None,
                        timelapse_dir=Path(directory) / "timelapses",
                    )
                    app.snapshot = Snapshot(
                        connected=True,
                        status="Печать" if language == "ru" else "PRINTING",
                        job=job,
                        progress=45,
                        remaining="01:23:45",
                        nozzle="220°C",
                        bed="60°C",
                    )
                    app._update_accessible_summary()
                    title, _hint = app._job_header(app.snapshot)
                    self.assertEqual(title, job)
                    self.assertIn(job, app.area.get_accessible().get_description())

                    app.update_camera(frame)
                    app._drain_updates()
                    self.assertEqual(app._camera_resolution, (16, 9))
                    self.assertEqual((app._camera_pixbuf.get_width(), app._camera_pixbuf.get_height()), (460, 259))
                    self.assertEqual(app._camera_pixbuf_offset, (0, 0))
                    app.close()

    def test_spool_shopping_window_renders_separate_stock_and_project_estimates(self):
        if not os.environ.get("DISPLAY"):
            self.skipTest("GTK smoke requires a display or Xvfb")
        try:
            from gtk_record_views import GtkSpoolCatalog
            from kobra_osd import GtkOSD, load_gtk_modules

            Gtk, *_ = load_gtk_modules()
            initialized, _argv = Gtk.init_check()
            if not initialized:
                self.skipTest("GTK could not initialize the configured display")
        except (ImportError, ModuleNotFoundError, RuntimeError) as exc:
            self.skipTest(f"GTK runtime is unavailable: {exc}")

        spool = {
            "id": "fixture-spool",
            "label_code": "S-FIXTURE",
            "material": "PLA",
            "color": "Blue",
            "remaining_grams": 400.0,
            "remaining_source": "estimate",
            "full_filament_grams": 1000.0,
            "purchase_price": "20.00",
            "currency": "EUR",
        }
        for language in ("ru", "en"):
            with (
                TemporaryDirectory() as directory,
                patch.object(GtkOSD, "_start_workers", lambda _self: None),
                patch("kobra_osd.list_spools", return_value=()),
                patch("gtk_record_views.list_spools", return_value=(spool,)),
                patch("spool_catalog.catalog_path", return_value=Path(directory) / "spool-ledger.sqlite3"),
            ):
                app = GtkOSD(self._args(language), history_path=Path(directory) / "history.sqlite3")
                catalogue = GtkSpoolCatalog(app)
                self.assertIsNone(catalogue.shopping_window)
                catalogue.shopping_button.clicked()
                shopping = catalogue.shopping_window
                self.assertIsNotNone(shopping)
                self.assertTrue(shopping.empty_state.get_visible())
                shopping.material_entry.set_text("PLA")
                shopping.color_entry.set_text("Blue")
                shopping.minimum_entry.set_text("1000")
                shopping.minimum_save_button.clicked()
                self.assertEqual(shopping.status.get_text(), UI_TEXT[language]["spool_shopping_minimum_saved"])
                self.assertEqual(len(shopping._shopping_rows), 1)
                self.assertFalse(shopping.empty_state.get_visible())
                formatted = shopping._format_shopping_row(shopping._shopping_rows[0])
                self.assertIn(UI_TEXT[language]["spool_shopping_short"].format(grams=600.0), formatted)
                self.assertIn(UI_TEXT[language]["spool_shopping_price_note"], formatted)
                self.assertIn(UI_TEXT[language]["spool_estimated"], formatted)
                self.assertTrue(shopping.window.get_visible())
                self.assertFalse(shopping.empty_state.get_visible())
                self.assertEqual(shopping.plate_combo.get_active_id(), "")
                shopping.project_statistics = {
                    "file": "fixture.gcode.3mf",
                    "plates": [
                        {
                            "plate": 1,
                            "estimate_source": "slicer statistics metadata",
                            "estimates": {
                                "filaments": [{"id": 1, "weight_grams": 12.5, "length_mm": 3456}],
                            },
                        }
                    ],
                }
                shopping._set_plate_options(shopping.project_statistics["plates"])
                shopping.plate_combo.set_active_id("1")
                self.assertEqual(len(shopping._estimate_rows), 2)
                self.assertEqual(
                    [row["unit"] for row in shopping._estimate_rows],
                    ["g", "mm"],
                )
                rendered_estimates = "\n".join(child.get_text() for child in shopping.estimate_list.get_children())
                self.assertIn("12.5 g", rendered_estimates)
                self.assertIn("3456.0 mm", rendered_estimates)
                self.assertEqual(
                    shopping.project_summary.get_text(),
                    UI_TEXT[language]["spool_shopping_project_ready"].format(file="fixture.gcode.3mf", plate=1),
                )
                with patch("gtk_record_views.list_material_minimums", return_value=()):
                    shopping.refresh()
                self.assertTrue(shopping.empty_state.get_visible())
                self.assertFalse(shopping.listbox.get_visible())
                app.close()

    def test_saved_profile_overview_builds_localized_cards_without_exposing_worker_windows(self):
        if not os.environ.get("DISPLAY"):
            self.skipTest("GTK smoke requires a display or Xvfb")
        try:
            from gtk_fleet_overview import GtkFleetOverview
            from kobra_osd import GtkOSD, load_gtk_modules
            from printer_profiles import RuntimePrinterProfile

            Gtk, *_ = load_gtk_modules()
            initialized, _argv = Gtk.init_check()
            if not initialized:
                self.skipTest("GTK could not initialize the configured display")
        except (ImportError, ModuleNotFoundError, RuntimeError) as exc:
            self.skipTest(f"GTK runtime is unavailable: {exc}")

        for language in ("ru", "en"):
            with self.subTest(language=language), TemporaryDirectory() as directory:
                args = self._args(language)
                args.ip = "192.0.2.10"
                args.profile_id = "profile-workshop"
                args.profile_name = "Workshop"
                args.profile_saved = True
                args.fleet_primary = True
                args.notifications = False
                profile = RuntimePrinterProfile(args.profile_id, args.profile_name, args, is_saved=True)
                with patch.object(GtkOSD, "_start_workers", lambda _self: None):
                    app = GtkOSD(
                        args,
                        history_path=Path(directory) / "history.sqlite3",
                        launcher_progress=None,
                        start_hidden=True,
                        fleet_managed=True,
                    )
                    app.snapshot = Snapshot(
                        connected=True,
                        status="PRINTING",
                        job="Fleet fixture",
                        progress=45.0,
                    )
                    app._last_snapshot_at = time.monotonic()
                    overview = GtkFleetOverview((profile,), [app], language=language)
                    self.assertTrue(overview.window.get_visible())
                    self.assertFalse(app.window.get_visible())
                    self.assertEqual(overview._cards[0]["profile"].name, "Workshop")
                    self.assertEqual(overview._cards[0]["job"].get_text(), "Fleet fixture")
                    self.assertEqual(overview._cards[0]["progress"].get_text(), "45%")
                    self.assertTrue(overview._cards[0]["detail"].get_text())
                    overview._open_osd(app)
                    self.assertTrue(app.window.get_visible())
                    app._request_close()
                    self.assertFalse(app.window.get_visible())
                    self.assertFalse(app._closing)
                    overview.close()
                    self.assertTrue(app._closing)


if __name__ == "__main__":
    unittest.main()
