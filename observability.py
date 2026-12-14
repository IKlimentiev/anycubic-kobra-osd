"""Small in-process runtime metrics used by worker lifecycle diagnostics."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any


__all__ = ["MetricsSnapshot", "RuntimeMetrics"]


@dataclass(frozen=True)
class MetricsSnapshot:
    """Immutable diagnostic view that is safe to expose to a UI or log."""

    started_at: float | None
    last_update_at: float | None
    last_camera_frame_at: float | None
    last_error_at: float | None
    updates: int
    camera_frames: int
    errors: int
    dropped_camera_frames: int
    reconnects: int
    camera_errors: int
    camera_reconnects: int
    last_error: str


class RuntimeMetrics:
    """Thread-safe counters for one worker generation.

    Metrics are deliberately local and bounded. They are diagnostics, not a
    second state store, so the UI can keep using Snapshot as its source of
    truth without introducing a logging or telemetry dependency.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._started_at = time.monotonic()
            self._last_update_at: float | None = None
            self._last_camera_frame_at: float | None = None
            self._last_error_at: float | None = None
            self._updates = 0
            self._camera_frames = 0
            self._errors = 0
            self._dropped_camera_frames = 0
            self._reconnects = 0
            self._camera_errors = 0
            self._camera_reconnects = 0
            self._last_error = ""

    def record_update(self) -> None:
        with self._lock:
            self._updates += 1
            self._last_update_at = time.monotonic()

    def record_camera_frame(self) -> None:
        with self._lock:
            self._camera_frames += 1
            self._last_camera_frame_at = time.monotonic()

    def record_camera_drop(self) -> None:
        with self._lock:
            self._dropped_camera_frames += 1

    def record_camera_error(self) -> None:
        with self._lock:
            self._camera_errors += 1

    def record_camera_reconnect(self) -> None:
        with self._lock:
            self._camera_reconnects += 1

    def record_reconnect(self) -> None:
        with self._lock:
            self._reconnects += 1

    def record_error(self, error: Any) -> None:
        with self._lock:
            self._errors += 1
            self._last_error_at = time.monotonic()
            self._last_error = str(error)[:240]

    def snapshot(self) -> MetricsSnapshot:
        with self._lock:
            return MetricsSnapshot(
                started_at=self._started_at,
                last_update_at=self._last_update_at,
                last_camera_frame_at=self._last_camera_frame_at,
                last_error_at=self._last_error_at,
                updates=self._updates,
                camera_frames=self._camera_frames,
                errors=self._errors,
                dropped_camera_frames=self._dropped_camera_frames,
                reconnects=self._reconnects,
                camera_errors=self._camera_errors,
                camera_reconnects=self._camera_reconnects,
                last_error=self._last_error,
            )

    def debug_fields(self) -> dict[str, int]:
        """Return aggregate counters safe for debug logs.

        Error text is intentionally excluded: callers can log these fields
        without risking filenames, addresses, tokens, or remote payload data.
        """
        snapshot = self.snapshot()
        return {
            "updates": snapshot.updates,
            "camera_frames": snapshot.camera_frames,
            "camera_drops": snapshot.dropped_camera_frames,
            "errors": snapshot.errors,
            "reconnects": snapshot.reconnects,
        }
