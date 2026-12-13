from __future__ import annotations

import unittest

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


if __name__ == "__main__":
    unittest.main()
