"""Small real-widget GTK smoke checks for CI/Xvfb and desktop validation."""

from __future__ import annotations

import os
import unittest
from types import SimpleNamespace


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

    def test_osd_and_settings_construct_in_both_languages(self):
        if not os.environ.get("DISPLAY"):
            self.skipTest("GTK smoke requires a display or Xvfb")
        try:
            from kobra_osd import GtkOSD, GtkSettingsDialog, load_gtk_modules

            Gtk, *_ = load_gtk_modules()
            initialized, _argv = Gtk.init_check()
            if not initialized:
                self.skipTest("GTK could not initialize the configured display")
        except (ImportError, ModuleNotFoundError, RuntimeError) as exc:
            self.skipTest(f"GTK runtime is unavailable: {exc}")

        for language, expected in (("ru", "Сохранить и подключить"), ("en", "Save and connect")):
            app = GtkOSD(self._args(language))
            settings = GtkSettingsDialog(app)
            self.assertEqual(settings.text["save"], expected)
            self.assertTrue(settings._mode_buttons["lan"].get_active())
            self.assertFalse(settings._mode_buttons["cloud"].get_active())
            settings._mode_buttons["cloud"].clicked()
            self.assertEqual(settings._vars["mode"], "cloud")
            self.assertTrue(settings._mode_buttons["cloud"].get_active())
            settings._mode_buttons["lan"].clicked()
            self.assertEqual(settings._vars["mode"], "lan")
            settings.close()
            app.close()


if __name__ == "__main__":
    unittest.main()
