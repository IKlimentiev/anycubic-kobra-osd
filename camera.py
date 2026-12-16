"""Camera process and bounded PPM decoding for the local printer stream."""

from __future__ import annotations

import logging
import os
import queue
import signal
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse
from typing import Any, Callable

from errors import CameraError
from observability import RuntimeMetrics


LOGGER = logging.getLogger(__name__)
CAMERA_WIDTH = 460
CAMERA_HEIGHT = 259
DEFAULT_CAMERA_QUALITY = "high"
CAMERA_QUALITY_MODES = {
    "economy": (640, 360, 10),
    "balanced": (1280, 720, 15),
    "high": (1920, 1080, 30),
}
MAX_CAMERA_PIXELS = 1920 * 1080
MAX_PPM_TOKEN_BYTES = 64
MAX_PPM_COMMENT_BYTES = 1024
MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
CAMERA_FRAME_START_TIMEOUT = 15.0
CAMERA_FRAME_STALL_TIMEOUT = 3.0
CAMERA_RECONNECT_DELAY = 2.0


def capture_camera_snapshot(url: str, destination: Path, *, timeout: float = 15.0) -> None:
    """Save one bounded PNG frame from the configured local camera stream."""
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https", "rtsp", "rtmp"} or not parsed.netloc:
        raise ValueError("camera URL must use HTTP, HTTPS, RTSP, or RTMP")
    if timeout <= 0:
        raise ValueError("snapshot timeout must be positive")
    destination = destination.expanduser()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, prefix=f".{destination.stem}-", suffix=".png", delete=False
        ) as stream:
            temp_path = Path(stream.name)
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-i",
            url,
            "-frames:v",
            "1",
            "-vf",
            f"scale={CAMERA_WIDTH}:{CAMERA_HEIGHT}:force_original_aspect_ratio=decrease:flags=lanczos,pad={CAMERA_WIDTH}:{CAMERA_HEIGHT}:(ow-iw)/2:(oh-ih)/2:color=black",
            "-fs",
            str(MAX_SNAPSHOT_BYTES),
            "-f",
            "image2",
            "-vcodec",
            "png",
            str(temp_path),
        ]
        subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=True,
        )
        data_size = temp_path.stat().st_size
        if not 8 <= data_size <= MAX_SNAPSHOT_BYTES or temp_path.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
            raise RuntimeError("ffmpeg did not produce a valid bounded PNG frame")
        try:
            temp_path.chmod(0o600)
        except OSError:
            pass
        temp_path.replace(destination)
        temp_path = None
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


def build_camera_command(url: str, quality: str = DEFAULT_CAMERA_QUALITY) -> list[str]:
    """Build a bounded ffmpeg command for one preview quality ceiling."""
    try:
        width, height, max_fps = CAMERA_QUALITY_MODES[quality]
    except KeyError as exc:
        raise ValueError(f"unsupported camera quality: {quality!r}") from exc
    # Keep a tiny tolerance below the mathematical interval: rounding 1/15
    # to six decimals gives 0.066667, which skips every other eligible frame
    # on a 30 FPS source and silently reduces the balanced profile to 10 FPS.
    frame_interval = f"{1 / max_fps - 1e-9:.9f}".rstrip("0").rstrip(".")
    video_filter = (
        f"select='isnan(prev_selected_t)+gte(t-prev_selected_t,{frame_interval})',"
        f"scale=w='min(iw,{width})':h='min(ih,{height})':"
        "force_original_aspect_ratio=decrease:flags=lanczos"
    )
    return [
        "ffmpeg",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-i",
        url,
        "-vf",
        video_filter,
        "-fps_mode",
        "passthrough",
        "-f",
        "image2pipe",
        "-vcodec",
        "ppm",
        "-",
    ]


def _read_ppm_token(stream: Any) -> bytes | None:
    """Read one PPM header token, including headers containing comments."""
    token = bytearray()
    consumed = 0
    while True:
        byte = stream.read(1)
        if not byte:
            return None
        consumed += len(byte)
        if consumed > MAX_PPM_TOKEN_BYTES:
            raise ValueError("camera PPM header token is too long")
        if byte.isspace():
            continue
        if byte == b"#":
            comment = stream.readline(MAX_PPM_COMMENT_BYTES + 1)
            if len(comment) > MAX_PPM_COMMENT_BYTES:
                raise ValueError("camera PPM comment is too long")
            consumed += len(comment)
            if consumed > MAX_PPM_COMMENT_BYTES:
                raise ValueError("camera PPM header is too long")
            continue
        break
    while byte and not byte.isspace():
        if len(token) >= MAX_PPM_TOKEN_BYTES:
            raise ValueError("camera PPM header token is too long")
        token.extend(byte)
        byte = stream.read(1)
    return bytes(token)


def read_ppm_frame(stream: Any) -> bytes | None:
    """Read a bounded binary PPM frame and return a normalized PPM payload."""
    magic = _read_ppm_token(stream)
    if magic is None:
        return None
    if magic != b"P6":
        raise ValueError(f"unexpected camera format: {magic!r}")
    width_token = _read_ppm_token(stream)
    height_token = _read_ppm_token(stream)
    maximum_token = _read_ppm_token(stream)
    if not width_token or not height_token or not maximum_token:
        return None
    width = int(width_token)
    height = int(height_token)
    maximum = int(maximum_token)
    if width <= 0 or height <= 0 or width * height > MAX_CAMERA_PIXELS:
        raise ValueError(f"camera frame is too large: {width}x{height}")
    if maximum != 255:
        raise ValueError(f"unsupported camera color depth: {maximum}")
    expected = width * height * 3
    payload = stream.read(expected)
    if len(payload) != expected:
        return None
    return b"P6\n" + f"{width} {height}\n255\n".encode() + payload


class CameraStream:
    """Decode the printer's local FLV camera stream into PPM frames."""

    def __init__(
        self,
        url: str,
        publish: Callable[[bytes], None],
        stop_event: threading.Event,
        quality: str = DEFAULT_CAMERA_QUALITY,
        ready_event: threading.Event | None = None,
    ):
        self.url = url
        self.publish = publish
        self.stop_event = stop_event
        self.quality = quality
        self.ready_event = ready_event
        self.process: subprocess.Popen[bytes] | None = None
        self.last_error: CameraError | None = None
        self.metrics: RuntimeMetrics | None = None
        self._process_lock = threading.Lock()

    @staticmethod
    def _offer_latest(frames: queue.Queue[bytes | CameraError], value: bytes | CameraError) -> None:
        """Keep at most one frame so a slow UI cannot build camera latency."""
        try:
            frames.put_nowait(value)
            return
        except queue.Full:
            pass
        try:
            frames.get_nowait()
        except queue.Empty:
            pass
        try:
            frames.put_nowait(value)
        except queue.Full:
            pass

    @classmethod
    def _read_frames(
        cls,
        stdout: Any,
        frames: queue.Queue[bytes | CameraError],
        stop_event: threading.Event,
        reader_done: threading.Event,
    ) -> None:
        try:
            while not stop_event.is_set():
                frame = read_ppm_frame(stdout)
                if frame is None:
                    if not stop_event.is_set():
                        cls._offer_latest(frames, CameraError("camera stream ended"))
                    return
                cls._offer_latest(frames, frame)
        except (CameraError, OSError, ValueError) as exc:
            if not stop_event.is_set():
                cls._offer_latest(frames, CameraError(str(exc)))
        finally:
            reader_done.set()

    def run(self) -> None:
        command = build_camera_command(self.url, self.quality)
        if self.ready_event is not None:
            while not self.stop_event.is_set() and not self.ready_event.wait(0.25):
                pass
        started_once = False
        while not self.stop_event.is_set():
            reader: threading.Thread | None = None
            try:
                process = subprocess.Popen(
                    command,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    start_new_session=os.name != "nt",
                )
                with self._process_lock:
                    self.process = process
                if started_once and self.metrics is not None:
                    self.metrics.record_camera_reconnect()
                started_once = True
                stdout = process.stdout
                if stdout is None:
                    raise CameraError("ffmpeg stdout unavailable")
                frames: queue.Queue[bytes | CameraError] = queue.Queue(maxsize=1)
                reader_done = threading.Event()
                reader = threading.Thread(
                    target=self._read_frames,
                    args=(stdout, frames, self.stop_event, reader_done),
                    name="camera-frame-reader",
                    daemon=True,
                )
                reader.start()
                # The printer may take several seconds to send the first keyframe.
                # Keep the shorter timeout for stalls after video has started.
                deadline = time.monotonic() + CAMERA_FRAME_START_TIMEOUT
                while not self.stop_event.is_set():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise CameraError("camera frame stalled")
                    try:
                        frame = frames.get(timeout=min(0.25, remaining))
                    except queue.Empty:
                        if reader_done.is_set():
                            raise CameraError("camera stream ended")
                        continue
                    if isinstance(frame, CameraError):
                        raise frame
                    self.publish(frame)
                    self.last_error = None
                    deadline = time.monotonic() + CAMERA_FRAME_STALL_TIMEOUT
            except (CameraError, OSError, ValueError) as exc:
                self.last_error = CameraError(str(exc))
                if self.metrics is not None:
                    self.metrics.record_error(self.last_error)
                    self.metrics.record_camera_error()
                LOGGER.warning("Camera stream failed: %s", self.last_error)
            finally:
                self._terminate_process()
                if reader is not None:
                    reader.join(timeout=1)
            self.stop_event.wait(CAMERA_RECONNECT_DELAY)

    def _terminate_process(self) -> None:
        with self._process_lock:
            process = self.process
            self.process = None
        if process is not None and process.poll() is None:
            if os.name != "nt":
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            else:
                process.terminate()
            try:
                process.wait(timeout=1)
            except subprocess.TimeoutExpired:
                if os.name != "nt":
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                else:
                    process.kill()
        stdout = getattr(process, "stdout", None)
        if stdout is not None:
            try:
                stdout.close()
            except OSError:
                pass

    def stop(self) -> None:
        self.stop_event.set()
        self._terminate_process()
