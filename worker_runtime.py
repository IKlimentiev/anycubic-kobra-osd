"""Lifecycle management for network and camera workers."""

from __future__ import annotations

import logging
import threading
import time
from argparse import Namespace
from enum import Enum, auto
from typing import Any, Callable, Protocol

from observability import RuntimeMetrics

LOGGER = logging.getLogger(__name__)


class WorkerState(Enum):
    """Observable lifecycle states for one monitor/camera generation."""

    CREATED = auto()
    STARTING = auto()
    WAITING_CONFIG = auto()
    RUNNING = auto()
    STOPPING = auto()
    STOPPED = auto()
    FAILED = auto()


class MonitorWorker(Protocol):
    """Minimal monitor contract owned by the lifecycle controller."""

    async def run(self) -> None: ...


class CameraWorker(Protocol):
    """Minimal camera contract owned by the lifecycle controller."""

    def run(self) -> None: ...

    def stop(self) -> None: ...


class WorkerController:
    """Own one generation of monitor/camera workers.

    A controller invalidates its callbacks before stopping.  If a network
    operation takes longer than the graceful join timeout, an old worker can
    finish later without injecting stale data into the new UI generation.
    """

    def __init__(
        self,
        args: Namespace,
        monitor_factory: Callable[[threading.Event, Callable[[Any], None]], MonitorWorker],
        camera_factory: Callable[[threading.Event, Callable[[bytes], None]], CameraWorker],
        publish: Callable[[Any], None],
        publish_camera: Callable[[bytes], None],
        missing_snapshot: Callable[[str], Any],
    ) -> None:
        self.args = args
        self.monitor_factory = monitor_factory
        self.camera_factory = camera_factory
        self._publish_target = publish
        self._publish_camera_target = publish_camera
        self._missing_snapshot = missing_snapshot
        self.stop_event = threading.Event()
        self.monitor: MonitorWorker | None = None
        self.camera: CameraWorker | None = None
        self.monitor_thread: threading.Thread | None = None
        self.camera_thread: threading.Thread | None = None
        self._accept_updates = True
        self._generation = 0
        self._state = WorkerState.CREATED
        self._lock = threading.RLock()
        self.metrics = RuntimeMetrics()

    @property
    def state(self) -> WorkerState:
        with self._lock:
            return self._state

    @property
    def running(self) -> bool:
        return self.state in {WorkerState.STARTING, WorkerState.RUNNING}

    def _set_state(self, state: WorkerState) -> None:
        with self._lock:
            self._state = state

    def _publish(self, generation: int, value: Any) -> None:
        if self._accept_updates and generation == self._generation:
            self.metrics.record_update()
            self._publish_target(value)

    def _publish_camera(self, generation: int, value: bytes) -> None:
        if self._accept_updates and generation == self._generation:
            self.metrics.record_camera_frame()
            self._publish_camera_target(value)

    def start(self) -> bool:
        with self._lock:
            if self._state in {WorkerState.STARTING, WorkerState.RUNNING, WorkerState.WAITING_CONFIG}:
                return False
            self._generation += 1
            generation = self._generation
            self._state = WorkerState.STARTING
        self.stop_event = threading.Event()
        self._accept_updates = True
        self.metrics.reset()
        service_backend = str(getattr(self.args, "backend", "direct")) == "service"
        if not service_backend and self.args.mode == "lan" and not self.args.ip:
            self._publish_target(self._missing_snapshot("missing_ip"))
            self._set_state(WorkerState.WAITING_CONFIG)
            return False
        if not service_backend and self.args.mode == "cloud" and not self.args.cloud_token:
            self._publish_target(self._missing_snapshot("missing_cloud_token"))
            self._set_state(WorkerState.WAITING_CONFIG)
            return False

        def publish(value: Any) -> None:
            self._publish(generation, value)

        def publish_camera(value: bytes) -> None:
            self._publish_camera(generation, value)

        try:
            self.monitor = self.monitor_factory(self.stop_event, publish)
            if hasattr(self.monitor, "metrics"):
                self.monitor.metrics = self.metrics
            # The collector IPC carries telemetry and a camera-start request,
            # but it does not relay camera frames. Read the LAN FLV stream in
            # the GUI even when telemetry comes from the collector. Cloud
            # video still needs the direct authenticated Cloud monitor.
            if self.args.camera and (
                self.args.mode == "lan" or (self.args.mode == "cloud" and not service_backend)
            ):
                self.camera = self.camera_factory(self.stop_event, publish_camera)
                if hasattr(self.camera, "metrics"):
                    self.camera.metrics = self.metrics
        except Exception:
            self._accept_updates = False
            self.stop_event.set()
            self.metrics.record_error("worker factory failed")
            self.monitor = None
            self.camera = None
            self._set_state(WorkerState.FAILED)
            LOGGER.exception("Cannot create printer workers")
            return False
        self.monitor_thread = threading.Thread(
            target=self._run_monitor,
            name="kobra-monitor",
            daemon=True,
        )
        self.monitor_thread.start()
        if self.camera is not None:
            self.camera_thread = threading.Thread(
                target=self.camera.run,
                name="kobra-camera",
                daemon=True,
            )
            self.camera_thread.start()
        with self._lock:
            if self._state is WorkerState.STARTING:
                self._state = WorkerState.RUNNING
        return True

    def _run_monitor(self) -> None:
        import asyncio

        monitor = self.monitor
        if monitor is None:
            return
        try:
            asyncio.run(monitor.run())
        except Exception:
            if not self.stop_event.is_set():
                self._set_state(WorkerState.FAILED)
                self.metrics.record_error("monitor worker stopped unexpectedly")
                self.stop_event.set()
                LOGGER.exception("Monitor worker stopped unexpectedly")
        finally:
            if not self.stop_event.is_set():
                self.stop_event.set()
                self.metrics.record_error("monitor worker exited unexpectedly")
                with self._lock:
                    if self._state in {WorkerState.STARTING, WorkerState.RUNNING}:
                        self._state = WorkerState.FAILED
                LOGGER.error("Monitor worker exited unexpectedly")

    def stop(self, timeout: float = 10.0) -> bool:
        with self._lock:
            if self._state in {WorkerState.CREATED, WorkerState.STOPPED}:
                self._state = WorkerState.STOPPED
                return True
            self._state = WorkerState.STOPPING
            self._generation += 1
        self._accept_updates = False
        self.stop_event.set()
        if self.monitor is not None:
            stop = getattr(self.monitor, "stop", None)
            if callable(stop):
                try:
                    stop()
                except Exception:
                    LOGGER.debug("Monitor stop hook failed", exc_info=True)
        if self.camera is not None:
            try:
                self.camera.stop()
            except Exception:
                LOGGER.debug("Camera stop hook failed", exc_info=True)
        deadline = time.monotonic() + timeout
        threads = [thread for thread in (self.monitor_thread, self.camera_thread) if thread is not None]
        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            if thread is not threading.current_thread():
                thread.join(remaining)
        alive = [thread.name for thread in threads if thread.is_alive()]
        if alive:
            LOGGER.warning("Workers did not stop before timeout: %s", ", ".join(alive))
        fields = self.metrics.debug_fields()
        LOGGER.debug(
            "Worker metrics: updates=%d camera_frames=%d camera_drops=%d errors=%d reconnects=%d",
            fields["updates"],
            fields["camera_frames"],
            fields["camera_drops"],
            fields["errors"],
            fields["reconnects"],
        )
        self.monitor = None
        self.camera = None
        self.monitor_thread = None
        self.camera_thread = None
        self._set_state(WorkerState.STOPPED if not alive else WorkerState.FAILED)
        return not alive
