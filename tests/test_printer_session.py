"""Per-profile monitor and camera lifecycle isolation tests."""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from printer_session import PrinterSession
from worker_runtime import WorkerState


def _args(ip: str) -> SimpleNamespace:
    return SimpleNamespace(mode="lan", ip=ip, cloud_token="", camera=True)


class _FakeMonitor:
    def __init__(self, stop_event: threading.Event, publish):
        self.stop_event = stop_event
        self.publish = publish

    async def run(self):
        while not self.stop_event.is_set():
            await asyncio.sleep(0.005)

    def stop(self):
        self.stop_event.set()


class _FakeCamera:
    def __init__(self, stop_event: threading.Event, publish, started: threading.Event, stopped: threading.Event):
        self.stop_event = stop_event
        self.publish = publish
        self.started = started
        self.stopped = stopped

    def run(self):
        self.started.set()
        self.stop_event.wait()
        self.stopped.set()

    def stop(self):
        self.stop_event.set()
        self.stopped.set()


def _session(
    ip: str, updates: list[object], frames: list[bytes], camera_events: tuple[threading.Event, threading.Event]
):
    camera_started, camera_stopped = camera_events
    return PrinterSession(
        _args(ip),
        updates.append,
        frames.append,
        lambda error: error,
        monitor_factory=lambda event, publish: _FakeMonitor(event, publish),
        camera_factory=lambda event, publish: _FakeCamera(event, publish, camera_started, camera_stopped),
    )


def test_switching_profile_stops_only_its_workers_and_invalidates_old_callbacks():
    first_updates: list[object] = []
    second_updates: list[object] = []
    first_frames: list[bytes] = []
    second_frames: list[bytes] = []
    first_camera_started, first_camera_stopped = threading.Event(), threading.Event()
    second_camera_started, second_camera_stopped = threading.Event(), threading.Event()
    first = _session(
        "192.0.2.10",
        first_updates,
        first_frames,
        (first_camera_started, first_camera_stopped),
    )
    second = _session(
        "192.0.2.11",
        second_updates,
        second_frames,
        (second_camera_started, second_camera_stopped),
    )

    assert first.start()
    assert second.start()
    assert first_camera_started.wait(0.2)
    assert second_camera_started.wait(0.2)
    first_monitor = first.monitor
    first_camera = first.camera
    second_monitor = second.monitor
    second_camera = second.camera
    first_monitor.publish("first-before-switch")
    first_camera.publish(b"first-frame")
    second_monitor.publish("second-stays-live")
    assert first_updates == ["first-before-switch"]
    assert first_frames == [b"first-frame"]
    assert second_updates == ["second-stays-live"]

    assert first.stop(timeout=1)
    assert first_camera_stopped.is_set()
    assert first.state is WorkerState.STOPPED
    first_monitor.publish("late-first-update")
    first_camera.publish(b"late-first-frame")
    second_monitor.publish("second-after-switch")
    second_camera.publish(b"second-frame")

    assert first_updates == ["first-before-switch"]
    assert first_frames == [b"first-frame"]
    assert second_updates == ["second-stays-live", "second-after-switch"]
    assert second_frames == [b"second-frame"]
    assert second.running
    assert second.stop(timeout=1)
    assert second_camera_stopped.is_set()


def test_two_lan_profiles_and_one_cloud_profile_keep_events_and_workers_isolated():
    specifications = (
        SimpleNamespace(mode="lan", ip="192.0.2.10", cloud_token="", camera=False),
        SimpleNamespace(mode="lan", ip="192.0.2.11", cloud_token="", camera=False),
        SimpleNamespace(
            mode="cloud",
            ip="",
            cloud_token="test-cloud-token",
            cloud_printer_id=42,
            cloud_printer_name="Workshop",
            cloud_auth_mode="web",
            cloud_region="international",
            poll=5,
            camera=False,
        ),
    )
    updates: list[list[str]] = [[], [], []]
    sessions = []
    for args, target in zip(specifications, updates):
        session = PrinterSession(
            args,
            target.append,
            lambda _frame: None,
            lambda error: error,
            monitor_factory=lambda event, publish: _FakeMonitor(event, publish),
        )
        sessions.append(session)

    assert all(session.start() for session in sessions)
    monitors = [session.monitor for session in sessions]
    for monitor, marker in zip(monitors, ("lan-one", "lan-two", "cloud")):
        monitor.publish(marker)
    assert updates == [["lan-one"], ["lan-two"], ["cloud"]]
    assert sessions[0].stop(timeout=1)

    monitors[0].publish("closed-lan")
    monitors[1].publish("still-lan")
    monitors[2].publish("still-cloud")
    assert updates == [["lan-one"], ["lan-two", "still-lan"], ["cloud", "still-cloud"]]
    assert sessions[1].running and sessions[2].running
    assert sessions[1].stop(timeout=1)
    assert sessions[2].stop(timeout=1)


def test_direct_sessions_for_same_profile_cannot_open_two_monitor_workers(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path / "runtime"))
    updates: list[object] = []
    args = SimpleNamespace(
        mode="lan",
        ip="192.0.2.20",
        cloud_token="",
        camera=False,
        backend="direct",
        profile_id="shared-profile",
    )
    options = {
        "monitor_factory": lambda event, publish: _FakeMonitor(event, publish),
        "camera_factory": lambda event, publish: _FakeCamera(event, publish, threading.Event(), threading.Event()),
    }
    first = PrinterSession(args, updates.append, lambda _frame: None, lambda error: error, **options)
    second = PrinterSession(args, updates.append, lambda _frame: None, lambda error: error, **options)

    assert first.start()
    assert not second.start()
    assert updates == ["collector_already_running"]
    assert first.stop(timeout=1)
    assert second.start()
    assert second.stop(timeout=1)


def test_service_client_does_not_require_printer_credentials_in_gui_process():
    args = SimpleNamespace(mode="cloud", ip="", cloud_token="", camera=False, backend="service")
    updates: list[object] = []
    session = PrinterSession(
        args,
        updates.append,
        lambda _frame: None,
        lambda error: error,
        monitor_factory=lambda event, publish: _FakeMonitor(event, publish),
    )

    assert session.start()
    session.monitor.publish("service-connected")
    assert updates == ["service-connected"]
    assert session.stop(timeout=1)


def test_service_client_keeps_local_lan_camera_worker_available():
    args = SimpleNamespace(
        mode="lan",
        ip="192.0.2.21",
        cloud_token="",
        camera=True,
        backend="service",
    )
    camera_started, camera_stopped = threading.Event(), threading.Event()
    session = PrinterSession(
        args,
        lambda _snapshot: None,
        lambda _frame: None,
        lambda error: error,
        monitor_factory=lambda event, publish: _FakeMonitor(event, publish),
        camera_factory=lambda event, publish: _FakeCamera(event, publish, camera_started, camera_stopped),
    )

    assert session.start()
    session._camera_ready.set()
    assert camera_started.wait(0.2)
    assert session.camera is not None
    assert session.stop(timeout=1)
    assert camera_stopped.is_set()
