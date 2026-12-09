from __future__ import annotations

import base64
import asyncio
import json
import tempfile
import unittest
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from camera import capture_camera_snapshot
from printer_files import extract_3mf_preview, format_file_catalog, parse_file_records


class PrinterFileTests(unittest.TestCase):
    def test_parse_file_records_bounds_and_normalizes_metadata(self):
        records = parse_file_records(
            {
                "data": {
                    "records": [
                        {"filename": "part.gcode.3mf", "size": "4096", "timestamp": 10, "plate_number": 1},
                        {"filename": "  ", "size": -3},
                        None,
                    ]
                }
            }
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0].filename, "part.gcode.3mf")
        self.assertEqual(records[0].size_bytes, 4096)
        self.assertEqual(json.loads(format_file_catalog(records))[0]["plate_number"], 1)

    def test_list_printer_files_publishes_only_read_only_catalog_query(self):
        from printer_files import list_printer_files

        connection = SimpleNamespace(model_id=20025, device_id="device")

        class FakeSession:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return None

        class FakeMqtt:
            rc = 0

            def __init__(self):
                self.owner = None
                self.payload = None

            def publish(self, topic, payload, qos):
                self.payload = json.loads(payload)
                self.owner._handle_message(
                    topic.replace("/web/", "/printer/public/"),
                    json.dumps(
                        {
                            "type": "file",
                            "action": "listLocal",
                            "state": "done",
                            "code": 200,
                            "data": {"records": [{"filename": "cube.gcode.3mf", "size": 10}]},
                        }
                    ).encode(),
                )
                return SimpleNamespace(rc=0)

        class FakeClient:
            def __init__(self, _connection):
                self._mqtt = FakeMqtt()
                self._mqtt.owner = self
                self._handle_message = lambda *_args: None
                self.disconnected = False

            async def connect(self):
                return None

            async def disconnect(self):
                self.disconnected = True

        client = None

        def make_client(info):
            nonlocal client
            client = FakeClient(info)
            return client

        with (
            patch("printer_files.aiohttp.ClientSession", return_value=FakeSession()),
            patch("printer_files.handshake", new=unittest.mock.AsyncMock(return_value=connection)),
            patch("printer_files.AnycubicLanClient", side_effect=make_client),
        ):
            files = asyncio.run(list_printer_files("192.168.1.50"))

        self.assertEqual(files[0].filename, "cube.gcode.3mf")
        self.assertEqual(client._mqtt.payload["type"], "file")
        self.assertEqual(client._mqtt.payload["action"], "listLocal")
        self.assertEqual(client._mqtt.payload["data"]["path"], "/")
        self.assertTrue(client.disconnected)

    def test_extracts_embedded_base64_gcode_thumbnail(self):
        png = b"\x89PNG\r\n\x1a\n" + b"small-image-data"
        encoded = base64.b64encode(png).decode("ascii")
        gcode = (
            "; HEADER_BLOCK_END\n; thumbnail begin 230x110 24\n"
            + "\n".join("; " + encoded[index : index + 78] for index in range(0, len(encoded), 78))
            + "\n; thumbnail end\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "model.gcode.3mf"
            destination = Path(directory) / "model.png"
            with zipfile.ZipFile(source, "w") as archive:
                archive.writestr("Metadata/plate_1.gcode", gcode)
            self.assertTrue(extract_3mf_preview(source, destination))
            self.assertEqual(destination.read_bytes(), png)

    def test_rejects_missing_or_invalid_thumbnail(self):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "model.gcode.3mf"
            destination = Path(directory) / "model.png"
            with zipfile.ZipFile(source, "w") as archive:
                archive.writestr("Metadata/plate_1.gcode", "; no thumbnail\n")
            self.assertFalse(extract_3mf_preview(source, destination))
            self.assertFalse(destination.exists())

    def test_camera_snapshot_uses_bounded_command_and_atomic_png(self):
        png = b"\x89PNG\r\n\x1a\n" + b"image"
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "snapshot.png"

            def fake_run(command, **_kwargs):
                Path(command[-1]).write_bytes(png)

            with patch("camera.subprocess.run", side_effect=fake_run) as run:
                capture_camera_snapshot("http://127.0.0.1:18088/camera", destination)
            self.assertEqual(destination.read_bytes(), png)
            self.assertIn("8388608", run.call_args.args[0])

    def test_camera_snapshot_rejects_non_network_url(self):
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaises(ValueError):
                capture_camera_snapshot("file:///tmp/camera.flv", Path(directory) / "x.png")


if __name__ == "__main__":
    unittest.main()
