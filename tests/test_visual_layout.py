from __future__ import annotations

import unittest
from types import SimpleNamespace

from kobra_osd import GtkOSD
from ui_tokens import LayoutGrid


class VisualLayoutTests(unittest.TestCase):
    def test_four_ace_camera_canvas_is_scrolled_inside_workarea(self):
        self.assertEqual(LayoutGrid.viewport_height(1069, 780, 1080), 1040)

    def test_shorter_canvas_keeps_its_natural_size(self):
        self.assertEqual(LayoutGrid.viewport_height(885, 780, 1080), 885)

    def test_oversized_saved_geometry_is_clamped_to_workarea(self):
        self.assertEqual(LayoutGrid.viewport_height(470, 1200, 768), 728)

    def test_tiny_workarea_never_produces_a_negative_viewport(self):
        self.assertEqual(LayoutGrid.viewport_height(470, 470, 24), 1)

    def test_ace_activity_label_has_a_dedicated_footer_below_each_unit_card(self):
        app = object.__new__(GtkOSD)
        app.args = SimpleNamespace(camera=False)
        app._camera_visible = False
        app._feed_activity = lambda: ""
        app._calibration_spool_activity = lambda: "Калибрует подачу: ACE 1 · слот 2 · PLA"

        for path_available in (False, True):
            with self.subTest(path_available=path_available):
                app.snapshot = SimpleNamespace(
                    ace_details=(object(),),
                    ace_boxes=(),
                    filament_path=SimpleNamespace(available=path_available),
                )
                ace = app._display_layout()[0]
                unit_top = LayoutGrid.ACE_UNIT_WITH_PATH_OFFSET if path_available else LayoutGrid.ACE_UNIT_INSET_TOP
                unit_bottom = ace.y + unit_top + LayoutGrid.ACE_UNIT_CARD_HEIGHT
                activity_top = ace.bottom - 17

                self.assertGreaterEqual(activity_top - unit_bottom, 12)


if __name__ == "__main__":
    unittest.main()
