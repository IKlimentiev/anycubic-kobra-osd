from __future__ import annotations

import asyncio
import subprocess
import sys
import threading
import time
from argparse import Namespace
from pathlib import Path

from domain_models import Snapshot
from printer_profiles import RuntimePrinterProfile
from print_history import PrintHistoryStore
from collector_service import ProfileCollector


class _OneSnapshotMonitor:
    def __init__(self, stop_event: threading.Event, publish):
        self.stop_event = stop_event
        self.publish = publish

    async def run(self) -> None:
        self.publish(
            Snapshot(
                connected=True,
                status="Печать",
                phase="printing",
                job="headless.gcode.3mf",
                task_id="service-task-1",
                ip="192.0.2.14",
                progress=5,
                nozzle="210°C",
                nozzle_target="220°C",
                bed="60°C",
                bed_target="60°C",
                supplies_usage="3.2",
                supplies_usage_unit="mm",
            )
        )
        while not self.stop_event.is_set():
            await asyncio.sleep(0.01)


def test_headless_profile_collector_writes_checkpoint_and_exposes_private_socket(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    history_path = tmp_path / "data" / "print-history.sqlite3"
    args = Namespace(
        mode="lan",
        ip="192.0.2.14",
        cloud_token="",
        camera=False,
        poll=1,
        history_retention_days=180,
        telemetry_retention_days=30,
        telemetry_max_mb=32,
        profile_id="test-profile",
    )
    profile = RuntimePrinterProfile("test-profile", "Test printer", args, history_path, True)
    collector = ProfileCollector(profile, monitor_factory=lambda stop, publish: _OneSnapshotMonitor(stop, publish))

    collector.start()
    try:
        for _ in range(40):
            checkpoint = collector.history_store.active_session_checkpoint()
            if checkpoint is not None and collector.server.path.exists():
                break
            time.sleep(0.025)
        else:
            raise AssertionError("headless collector did not persist its active print")
        assert checkpoint is not None
        assert "192.0.2.14" not in str(checkpoint)
        assert collector.server.path.stat().st_mode & 0o777 == 0o600
    finally:
        collector.stop()

    assert PrintHistoryStore(path=history_path, retention_days=180).active_session_checkpoint() is not None


def test_headless_service_import_does_not_load_gtk_frontend() -> None:
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import collector_service; assert 'kobra_osd' not in sys.modules",
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
