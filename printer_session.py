"""Per-printer monitor and camera lifecycle, independent of GTK widgets."""

from __future__ import annotations

import threading
from argparse import Namespace
from typing import Any, Callable

from camera import CameraStream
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
    ) -> None:
        self.args = args
        self._camera_ready = threading.Event()

        def make_monitor(stop_event: threading.Event, callback: Callable[[Snapshot], None]) -> Any:
            if monitor_factory is not None:
                return monitor_factory(stop_event, callback)
            if args.mode == "cloud":
                return CloudMonitor(
                    token=args.cloud_token,
                    auth_mode=args.cloud_auth_mode,
                    region=args.cloud_region,
                    printer_id=args.cloud_printer_id,
                    printer_name=args.cloud_printer_name,
                    poll=args.poll,
                    publish=callback,
                    stop_event=stop_event,
                )
            return Monitor(
                args.ip,
                args.poll,
                callback,
                stop_event,
                start_camera=bool(args.camera),
                camera_ready=self._camera_ready,
            )

        def make_camera(stop_event: threading.Event, callback: Callable[[bytes], None]) -> Any:
            if camera_factory is not None:
                return camera_factory(stop_event, callback)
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
        return self._workers.start()

    def stop(self, *, timeout: float = 10.0) -> bool:
        return self._workers.stop(timeout=timeout)

    def record_camera_drop(self) -> None:
        self._workers.metrics.record_camera_drop()

    def record_camera_error(self) -> None:
        self._workers.metrics.record_camera_error()
