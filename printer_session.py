"""Per-printer monitor and camera lifecycle, independent of GTK widgets."""

from __future__ import annotations

import threading
from argparse import Namespace
from typing import Any, Callable

from camera import CameraStream
from cloud_camera import CloudCameraWorker
from collector_ipc import CollectorSnapshotMonitor, collector_socket_path
from collector_lock import CollectorLock
from domain import Snapshot
from observability import RuntimeMetrics
from telemetry import CloudMonitor, Monitor
from worker_runtime import WorkerController, WorkerState


class PrinterSession:
    """Own one printer profile's monitor generation and optional camera worker."""

    def __init__(
        self,
        args: Namespace,
        publish: Callable[[Snapshot], None],
        publish_camera: Callable[[bytes], None],
        missing_snapshot: Callable[[str], Snapshot],
        *,
        monitor_factory: Callable[[threading.Event, Callable[[Snapshot], None]], Any] | None = None,
        camera_factory: Callable[[threading.Event, Callable[[bytes], None]], Any] | None = None,
        acquire_collector_lock: bool = True,
    ) -> None:
        self.args = args
        self._camera_ready = threading.Event()
        self._publish = publish
        self._missing_snapshot = missing_snapshot
        self._backend = str(getattr(args, "backend", "legacy"))
        self._collector_lock = (
            CollectorLock(str(getattr(args, "profile_id", "") or self._default_profile_id(args)))
            if self._backend == "direct" and acquire_collector_lock
            else None
        )
        created_monitor: dict[str, Any] = {}

        def make_monitor(stop_event: threading.Event, callback: Callable[[Snapshot], None]) -> Any:
            if monitor_factory is not None:
                monitor = monitor_factory(stop_event, callback)
                created_monitor["monitor"] = monitor
                return monitor
            if self._backend == "service":
                profile_id = str(getattr(args, "profile_id", "") or self._default_profile_id(args))
                monitor = CollectorSnapshotMonitor(
                    collector_socket_path(profile_id),
                    callback,
                    stop_event,
                    camera_enabled=bool(getattr(args, "camera", False)) and args.mode == "lan",
                    camera_ready=self._camera_ready,
                )
            elif args.mode == "cloud":
                monitor = CloudMonitor(
                    token=args.cloud_token,
                    auth_mode=args.cloud_auth_mode,
                    region=args.cloud_region,
                    printer_id=args.cloud_printer_id,
                    printer_name=args.cloud_printer_name,
                    poll=args.poll,
                    publish=callback,
                    stop_event=stop_event,
                )
            else:
                monitor = Monitor(
                    args.ip,
                    args.poll,
                    callback,
                    stop_event,
                    start_camera=bool(args.camera),
                    camera_ready=self._camera_ready,
                )
            created_monitor["monitor"] = monitor
            return monitor

        def make_camera(stop_event: threading.Event, callback: Callable[[bytes], None]) -> Any:
            if camera_factory is not None:
                return camera_factory(stop_event, callback)
            if args.mode == "cloud":
                monitor = created_monitor.get("monitor")
                if not isinstance(monitor, CloudMonitor):
                    raise RuntimeError("Cloud camera requires the direct Cloud monitor")
                return CloudCameraWorker(monitor.request_camera_credentials, callback, stop_event)
            url = getattr(args, "camera_url", "") or f"http://{args.ip}:18088/flv"
            return CameraStream(
                url,
                callback,
                stop_event,
                getattr(args, "camera_quality", "high"),
                ready_event=self._camera_ready,
            )

        self._workers = WorkerController(
            args,
            make_monitor,
            make_camera,
            publish,
            publish_camera,
            missing_snapshot,
        )

    @staticmethod
    def _default_profile_id(args: Namespace) -> str:
        if getattr(args, "mode", "lan") == "cloud":
            return f"cloud:{getattr(args, 'cloud_printer_id', None) or getattr(args, 'cloud_printer_name', '')}"
        return f"lan:{getattr(args, 'ip', '')}"

    @property
    def monitor(self) -> Any:
        return self._workers.monitor

    @property
    def camera(self) -> Any:
        return self._workers.camera

    @property
    def metrics(self) -> RuntimeMetrics:
        return self._workers.metrics

    @property
    def state(self) -> WorkerState:
        return self._workers.state

    @property
    def running(self) -> bool:
        return self._workers.running

    def start(self) -> bool:
        if self._collector_lock is not None and not self._collector_lock.acquire():
            self._publish(self._missing_snapshot("collector_already_running"))
            return False
        return self._workers.start()

    def stop(self, *, timeout: float = 10.0) -> bool:
        stopped = self._workers.stop(timeout=timeout)
        if stopped and self._collector_lock is not None:
            self._collector_lock.release()
        return stopped

    def record_camera_drop(self) -> None:
        self._workers.metrics.record_camera_drop()

    def record_camera_error(self) -> None:
        self._workers.metrics.record_camera_error()
