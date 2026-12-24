from __future__ import annotations

import asyncio
from concurrent.futures import Future
import subprocess
import sys
import threading
import time
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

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


def test_profile_collector_delegates_control_to_existing_monitor() -> None:
    calls: list[tuple[str, dict[str, int]]] = []

    class _CommandMonitor:
        def command(self, action: str, **options: int) -> Future[str]:
            calls.append((action, options))
            future: Future[str] = Future()
            future.set_result("accepted")
            return future

    collector = object.__new__(ProfileCollector)
    collector.args = Namespace(mode="lan")
    collector.session = SimpleNamespace(monitor=_CommandMonitor())
    collector._write_lock = threading.RLock()
    collector._latest = Snapshot(connected=True, phase="printing")
    collector._latest_received_monotonic = time.monotonic()
    collector._latest_generation = 1
    collector._last_command_generation = None
    collector._printer_command_lock = threading.Lock()

    assert collector._handle_printer_command("pause", {}) == "accepted"
    assert calls == [("pause", {})]


def _command_collector(monitor) -> ProfileCollector:
    collector = object.__new__(ProfileCollector)
    collector.args = Namespace(mode="lan", poll=1)
    collector.session = SimpleNamespace(monitor=monitor)
    collector._write_lock = threading.RLock()
    collector._latest = Snapshot(connected=True, phase="printing")
    collector._latest_received_monotonic = time.monotonic()
    collector._latest_generation = 1
    collector._last_command_generation = None
    collector._printer_command_lock = threading.Lock()
    return collector


def test_profile_collector_refuses_commands_without_connected_fresh_snapshot() -> None:
    calls: list[tuple[str, dict[str, int]]] = []

    class _CommandMonitor:
        def command(self, action: str, **options: int) -> Future[str]:
            calls.append((action, options))
            future: Future[str] = Future()
            future.set_result("accepted")
            return future

    collector = _command_collector(_CommandMonitor())
    collector._latest_received_monotonic = time.monotonic() - 11
    try:
        collector._handle_printer_command("pause", {})
    except RuntimeError as exc:
        assert "stale" in str(exc)
    else:
        raise AssertionError("collector accepted a command from a stale snapshot")
    assert calls == []

    collector._latest_received_monotonic = time.monotonic()
    collector._latest = Snapshot(connected=False, phase="printing")
    try:
        collector._handle_printer_command("pause", {})
    except RuntimeError as exc:
        assert "unavailable" in str(exc)
    else:
        raise AssertionError("collector accepted a command while disconnected")
    assert calls == []


def test_profile_collector_requires_new_snapshot_before_followup_command() -> None:
    calls: list[str] = []

    class _CommandMonitor:
        def command(self, action: str, **_options: int) -> Future[str]:
            calls.append(action)
            future: Future[str] = Future()
            future.set_result("accepted")
            return future

    collector = _command_collector(_CommandMonitor())
    assert collector._handle_printer_command("pause", {}) == "accepted"
    try:
        collector._handle_printer_command("pause", {})
    except RuntimeError as exc:
        assert "new printer status" in str(exc)
    else:
        raise AssertionError("collector accepted a second command without newer telemetry")
    assert calls == ["pause"]

    with collector._write_lock:
        collector._latest_generation += 1
        collector._latest_received_monotonic = time.monotonic()
    assert collector._handle_printer_command("pause", {}) == "accepted"
    assert calls == ["pause", "pause"]


def test_profile_collector_serializes_concurrent_printer_commands() -> None:
    requested = threading.Event()
    pending: Future[str] = Future()

    class _CommandMonitor:
        def command(self, _action: str, **_options: int) -> Future[str]:
            requested.set()
            return pending

    collector = _command_collector(_CommandMonitor())
    result: list[str] = []
    worker = threading.Thread(target=lambda: result.append(collector._handle_printer_command("pause", {})))
    worker.start()
    assert requested.wait(timeout=1)
    try:
        collector._handle_printer_command("pause", {})
    except RuntimeError as exc:
        assert "Another printer command is pending" in str(exc)
    else:
        raise AssertionError("collector allowed concurrent printer commands")
    pending.set_result("accepted")
    worker.join(timeout=1)
    assert not worker.is_alive()
    assert result == ["accepted"]
