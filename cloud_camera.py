"""Optional Cloud WebRTC media bridge for the existing GTK PPM preview path.

Cloud signalling credentials and offer/answer messages are deliberately
provided by a caller. The installed Anycubic Cloud API does not expose a
confirmed camera-signalling contract, so this module only consumes a
WebRTC-compatible video track and never opens a Cloud camera session itself.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any, Protocol


PREVIEW_WIDTH = 460
PREVIEW_HEIGHT = 259
MAX_MEDIA_PIXELS = 1920 * 1080


class VideoTrack(Protocol):
    """Minimal subset implemented by ``aiortc.MediaStreamTrack``."""

    async def recv(self) -> Any: ...

    def stop(self) -> None: ...


class CloudCameraStream:
    """Convert an injected WebRTC video track to the GTK preview's PPM frames."""

    def __init__(self, track: VideoTrack, publish: Callable[[bytes], None]) -> None:
        self.track = track
        self.publish = publish

    async def run(self, stop_event: asyncio.Event) -> None:
        """Forward frames until stopped; cancellation also releases the track."""
        receive: asyncio.Task[Any] | None = None
        stopping: asyncio.Task[bool] | None = None
        try:
            while not stop_event.is_set():
                receive = asyncio.create_task(self.track.recv())
                stopping = asyncio.create_task(stop_event.wait())
                done, pending = await asyncio.wait(
                    (receive, stopping),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for task in pending:
                    task.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
                if stopping in done:
                    return
                self._publish_frame(receive.result())
                receive = None
                stopping = None
        finally:
            remaining = [task for task in (receive, stopping) if task is not None and not task.done()]
            for task in remaining:
                task.cancel()
            if remaining:
                await asyncio.gather(*remaining, return_exceptions=True)
            self.track.stop()

    def _publish_frame(self, frame: Any) -> None:
        width, height = getattr(frame, "width", 0), getattr(frame, "height", 0)
        if width <= 0 or height <= 0 or width * height > MAX_MEDIA_PIXELS:
            raise ValueError("Cloud camera frame exceeds the media size limit")
        resized = frame.reformat(width=PREVIEW_WIDTH, height=PREVIEW_HEIGHT, format="rgb24")
        payload = resized.to_ndarray(format="rgb24")
        expected = PREVIEW_WIDTH * PREVIEW_HEIGHT * 3
        if getattr(payload, "shape", None) != (PREVIEW_HEIGHT, PREVIEW_WIDTH, 3):
            raise ValueError("Cloud camera returned an unexpected RGB frame shape")
        data = payload.tobytes()
        if len(data) != expected:
            raise ValueError("Cloud camera returned an incomplete RGB frame")
        self.publish(f"P6\n{PREVIEW_WIDTH} {PREVIEW_HEIGHT}\n255\n".encode() + data)
