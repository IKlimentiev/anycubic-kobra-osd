from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from print_history import PrintRecord
from spool_inventory import read_inventory, set_spool_baseline, spool_summary


class SpoolInventoryTests(unittest.TestCase):
    def test_usage_after_baseline_reduces_estimate_and_unknown_usage_does_not(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.json"
            set_spool_baseline(1, 2, 100, path=path)
            baseline = datetime.now(UTC) - timedelta(minutes=1)
            records = (
                PrintRecord(
                    "a",
                    "one",
                    "completed",
                    (baseline + timedelta(seconds=1)).isoformat(),
                    "—",
                    "PLA",
                    "17 g",
                    "S1",
                    100,
                    1,
                    2,
                ),
                PrintRecord(
                    "b",
                    "two",
                    "completed",
                    (baseline + timedelta(seconds=2)).isoformat(),
                    "—",
                    "PLA",
                    "unknown",
                    "S1",
                    100,
                    1,
                    2,
                ),
            )
            # Move the baseline behind the records to exercise subtraction.
            entries = {
                "1:2": {
                    "unit": 1,
                    "slot": 2,
                    "remaining_grams": 100,
                    "baseline_at": (baseline - timedelta(seconds=1)).isoformat(),
                }
            }
            result = spool_summary(records, entries)
            self.assertEqual(result[0]["estimated_remaining_grams"], 83.0)
            self.assertEqual(result[0]["unknown_usage_records"], 1)
            self.assertFalse(result[0]["low"])

    def test_rejects_out_of_range_slot_and_weight(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.json"
            with self.assertRaises(ValueError):
                set_spool_baseline(1, 5, 100, path=path)
            with self.assertRaises(ValueError):
                set_spool_baseline(1, 2, -1, path=path)

    def test_inventory_is_scoped_to_printer_without_storing_raw_ip(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.json"
            set_spool_baseline(1, 2, 200, printer_key="192.168.1.50", path=path)
            entries = read_inventory(path)
            encoded = path.read_text(encoding="utf-8")
            self.assertNotIn("192.168.1.50", encoded)
            self.assertEqual(len(spool_summary((), entries, printer_key="192.168.1.50")), 1)
            self.assertEqual(spool_summary((), entries, printer_key="192.168.1.51"), ())

    def test_lan_millimetres_convert_only_with_user_entered_density(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.json"
            set_spool_baseline(1, 2, 100, density_g_cm3=1.24, path=path)
            record = PrintRecord(
                "a",
                "part",
                "completed",
                (datetime.now(UTC) + timedelta(seconds=2)).isoformat(),
                "—",
                "PLA",
                "10000",
                "S1",
                100,
                1,
                2,
                "mm",
            )
            entries = read_inventory(path)
            baseline = datetime.now(UTC) - timedelta(minutes=1)
            entries["default:1:2"]["baseline_at"] = baseline.isoformat()
            result = spool_summary((record,), entries)[0]
            self.assertAlmostEqual(result["reported_usage_grams"], 29.8, places=1)
            self.assertAlmostEqual(result["estimated_remaining_grams"], 70.2, places=1)

    def test_lan_length_without_density_is_preserved_as_unknown_usage(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "inventory.json"
            set_spool_baseline(1, 2, 100, path=path)
            entries = read_inventory(path)
            baseline = datetime.now(UTC) - timedelta(minutes=1)
            entries["default:1:2"]["baseline_at"] = baseline.isoformat()
            record = PrintRecord(
                "a",
                "part",
                "completed",
                (baseline + timedelta(seconds=1)).isoformat(),
                "—",
                "PLA",
                "10000",
                "S1",
                100,
                1,
                2,
                "mm",
            )
            result = spool_summary((record,), entries)[0]
            self.assertEqual(result["estimated_remaining_grams"], 100)
            self.assertEqual(result["unknown_usage_records"], 1)


if __name__ == "__main__":
    unittest.main()
