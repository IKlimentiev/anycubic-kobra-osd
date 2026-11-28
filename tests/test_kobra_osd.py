import unittest

from kobra_osd import OSD, UI_TEXT, ace_data, duration, fan_text, filament_color, pick, progress_value, temp, temp_pair


class FormattingTests(unittest.TestCase):
    def test_pick_supports_objects_and_dicts(self):
        self.assertEqual(pick({"printer": {"state": "idle"}}, "printer.state"), "idle")
        self.assertEqual(pick(None, "state", default="—"), "—")

    def test_progress_accepts_fraction_or_percentage_and_clamps(self):
        self.assertEqual(progress_value(0.42), 42)
        self.assertEqual(progress_value(42), 42)
        self.assertEqual(progress_value(140), 100)
        self.assertIsNone(progress_value("bad"))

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

    def test_ace_data_keeps_material_colors_and_loaded_slot(self):
        boxes = [{
            "loaded_slot": 1,
            "slots": [
                {"material": "PLA", "color": [255, 0, 0]},
                {"material": "PETG", "color": [10, 20, 30]},
            ],
        }]
        self.assertEqual(ace_data(boxes), (("A1", "PETG", ((255, 0, 0), (10, 20, 30)), 1),))

    def test_job_name_is_shortened_without_losing_extension(self):
        self.assertEqual(OSD._fit_job("short.gcode"), "short.gcode")
        value = OSD._fit_job("a" * 40 + ".gcode")
        self.assertEqual(len(value), 44)
        self.assertTrue(value.endswith(".gcode"))

    def test_active_filament_color_is_read_from_loaded_slot(self):
        boxes = [
            {"loaded_slot": 0, "slots": [{"material": "PLA", "color": [12, 34, 56]}]},
        ]
        self.assertEqual(filament_color(boxes), (12, 34, 56))
        self.assertIsNone(filament_color([{"loaded_slot": 0, "slots": [{"color": [300, 0, 0]}]}]))

    def test_channel_hint_selects_the_printing_filament(self):
        boxes = [
            {"loaded_slot": 0, "slots": [{"color": [255, 0, 0]}]},
            {"loaded_slot": 1, "slots": [{"color": [0, 0, 0]}, {"color": [0, 0, 255]}]},
        ]
        self.assertEqual(filament_color(boxes, channel_no=2, channel_loaded_slots=(0, 1)), (0, 0, 255))

    def test_visual_labels_and_values_are_compact(self):
        self.assertEqual(UI_TEXT["ru"]["printing"], "ПЕЧАТЬ")
        self.assertEqual(UI_TEXT["en"]["printing"], "PRINTING")
        self.assertNotEqual(UI_TEXT["ru"]["color"], UI_TEXT["en"]["color"])


if __name__ == "__main__":
    unittest.main()
