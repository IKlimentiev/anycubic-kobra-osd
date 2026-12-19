from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from cloud_history import (
    cloud_file_to_record,
    cloud_project_to_record,
    fetch_cloud_files,
    fetch_completed_cloud_records,
)
from print_history import PrintHistoryStore, summarize_history


class CloudHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_completed_cloud_record_keeps_source_ids_and_times_without_slicer_usage(self):
        printer = SimpleNamespace(id=42, name="Kobra S1")
        project = SimpleNamespace(
            id=81,
            printer_id="42",
            raw_print_status=2,
            name="bracket.3mf",
            created_timestamp=1_797_000_000,
            finished_timestamp=1_797_003_600,
            slice_total_filament_used=124.5,
        )

        record = cloud_project_to_record(project, printer)

        self.assertIsNotNone(record)
        self.assertEqual(record.record_id, "cloud:42:81")
        self.assertEqual(record.record_source, "cloud")
        self.assertEqual(record.source_record_id, "81")
        self.assertEqual(record.source_created_at, "1797000000")
        self.assertEqual(record.source_finished_at, "1797003600")
        self.assertTrue(record.completed_at.endswith("+00:00"))
        self.assertEqual(record.material_usage, "—")
        self.assertEqual(record.print_time, "—")
        self.assertFalse(record.start_observed)

    async def test_unknown_or_other_printer_projects_are_not_imported(self):
        printer = SimpleNamespace(id=42, name="Kobra S1")
        common = {
            "id": 81,
            "printer_id": 42,
            "name": "job",
            "created_timestamp": 1_797_000_000,
            "finished_timestamp": 1_797_003_600,
        }
        self.assertIsNone(cloud_project_to_record(SimpleNamespace(**common, raw_print_status=3), printer))
        self.assertIsNone(
            cloud_project_to_record(SimpleNamespace(**{**common, "printer_id": 7}, raw_print_status=2), printer)
        )
        self.assertIsNone(
            cloud_project_to_record(
                SimpleNamespace(**{**common, "finished_timestamp": None}, raw_print_status=2), printer
            )
        )

    async def test_cloud_file_output_excludes_urls_and_unknown_payload_fields(self):
        cloud_file = SimpleNamespace(
            old_filename="model.3mf",
            size=2048,
            estimate=3600,
            material_name="PLA",
            layer_height="0.2",
            supplies_usage=42.5,
            dimensions={"x": 10, "y": 20, "z": 30},
            data_object={"thumbnail": "https://private.invalid/image", "token": "secret"},
        )
        record = cloud_file_to_record(cloud_file)

        self.assertEqual(record.filename, "model.3mf")
        self.assertEqual(record.size_bytes, 2048)
        self.assertEqual(record.dimensions_mm, (10.0, 20.0, 30.0))
        public = record.as_public_dict()
        self.assertEqual(public["source"], "cloud")
        self.assertEqual(public["estimated_filament_source"], "slicer")
        self.assertNotIn("thumbnail", public)
        self.assertNotIn("token", public)
        self.assertNotIn("url", public)

    async def test_cloud_history_fetch_deduplicates_project_ids_for_selected_printer(self):
        api_module = types.ModuleType("anycubic_cloud_api")
        api_module.AnycubicPrintStatus = SimpleNamespace(Complete=2)
        project = SimpleNamespace(
            id=81,
            printer_id=42,
            raw_print_status=2,
            name="job",
            created_timestamp=1_797_000_000,
            finished_timestamp=1_797_003_600,
        )

        class FakeAPI:
            async def list_all_projects(self, *, page, print_status):
                self.last_args = (page, print_status)
                return [project, project] if page == 1 else []

        with patch.dict(sys.modules, {"anycubic_cloud_api": api_module}):
            records = await fetch_completed_cloud_records(FakeAPI(), SimpleNamespace(id=42, name="Kobra S1"))

        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].record_id, "cloud:42:81")

    async def test_cloud_files_fetch_uses_read_only_list_api(self):
        cloud_file = SimpleNamespace(
            id=1,
            old_filename="cube.3mf",
            size=10,
            estimate=None,
            material_name=None,
            layer_height=None,
            supplies_usage=None,
            dimensions=None,
            data_object={},
        )
        duplicate_name = SimpleNamespace(
            id=2,
            old_filename="cube.3mf",
            size=20,
            estimate=None,
            material_name=None,
            layer_height=None,
            supplies_usage=None,
            dimensions=None,
            data_object={},
        )

        class FakeAPI:
            def __init__(self):
                self.calls = []

            async def get_user_cloud_files(self, *, page, limit):
                self.calls.append((page, limit))
                return [cloud_file, duplicate_name] if page == 1 else [cloud_file] if page == 2 else []

        api = FakeAPI()
        files = await fetch_cloud_files(api)

        self.assertEqual([item.filename for item in files], ["cube.3mf", "cube.3mf"])
        self.assertEqual([item.source_id for item in files], ["1", "2"])
        self.assertNotIn("source_id", files[0].as_public_dict())
        self.assertEqual(api.calls[0][0], 1)
        self.assertGreater(api.calls[0][1], 0)

    async def test_cloud_history_provenance_survives_private_store_and_summary(self):
        printer = SimpleNamespace(id=42, name="Kobra S1")
        project = SimpleNamespace(
            id=81,
            printer_id=42,
            raw_print_status=2,
            name="job",
            created_timestamp=1_797_000_000,
            finished_timestamp=1_797_003_600,
        )
        record = cloud_project_to_record(project, printer)
        self.assertIsNotNone(record)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history.sqlite3"
            store = PrintHistoryStore(path=path, retention_days=0)
            store.add(record)
            store.add(record)
            reloaded = PrintHistoryStore(path=path, retention_days=0).records

        self.assertEqual(len(reloaded), 1)
        self.assertEqual(reloaded[0].record_source, "cloud")
        self.assertEqual(reloaded[0].source_created_at, "1797000000")
        self.assertEqual(summarize_history(reloaded)["record_sources"], {"printer": 0, "cloud": 1})


if __name__ == "__main__":
    unittest.main()
