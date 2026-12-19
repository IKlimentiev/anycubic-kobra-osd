"""Bounded local LAN-camera timelapse capture and MP4 finalization."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any


DEFAULT_INTERVAL_SECONDS = 10
ALLOWED_INTERVAL_SECONDS = (5, 10, 20, 30, 60)
DEFAULT_MAX_MB = 512
ALLOWED_MAX_MB = (256, 512, 1024, 2048)
MIN_FREE_BYTES = 128 * 1024 * 1024
MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_STORED_FRAME_BYTES = 8 * 1024 * 1024
VIDEO_FPS = 10
CAMERA_OUTAGE_TIMEOUT_SECONDS = 45
FINALIZE_TIMEOUT_SECONDS = 180
_SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9_-]{1,80}\Z")
_VIDEO_NAME_PATTERN = re.compile(r"timelapse-[A-Za-z0-9_-]{1,120}\.mp4\Z")


@dataclass(frozen=True)
class TimelapseVideo:
    """One finalized local timelapse file."""

    name: str
    size_bytes: int
    modified_at: float


@dataclass(frozen=True)
class TimelapseStatus:
    """A UI-safe snapshot of the recorder state."""

    state: str
    job: str = ""
    frames: int = 0
    video_name: str = ""


@dataclass
class _Capture:
    session_id: str
    job: str
    staging: Path
    output: Path
    pending: queue.Queue[bytes]
    started_at: float
    thread: threading.Thread | None = None
    finishing: bool = False
    aborted: bool = False
    reserved_bytes: int = 0
    frame_count: int = 0
    frame_bytes: int = 0
    last_sample_at: float | None = None
    last_camera_frame_at: float | None = None
    stop_state: str = "complete"


def default_timelapse_directory() -> Path:
    """Return the XDG data location for user-owned timelapse videos."""
    base = Path(os.getenv("XDG_DATA_HOME") or (Path.home() / ".local" / "share"))
    return base / "kobra-osd" / "timelapses"


class TimelapseManager:
    """Keep one explicitly armed LAN print capture, with bounded local storage."""

    def __init__(
        self,
        root: Path | None = None,
        *,
        interval_seconds: int = DEFAULT_INTERVAL_SECONDS,
        max_mb: int = DEFAULT_MAX_MB,
        min_free_bytes: int = MIN_FREE_BYTES,
        clock: Any = time.monotonic,
        runner: Any = subprocess.run,
    ) -> None:
        if interval_seconds not in ALLOWED_INTERVAL_SECONDS:
            raise ValueError("unsupported timelapse interval")
        if max_mb not in ALLOWED_MAX_MB:
            raise ValueError("unsupported timelapse storage limit")
        if min_free_bytes < 0:
            raise ValueError("minimum free space cannot be negative")
        self.root = Path(root) if root is not None else default_timelapse_directory()
        self.staging_root = self.root / ".staging"
        self.interval_seconds = interval_seconds
        self.max_bytes = max_mb * 1024 * 1024
        self.min_free_bytes = min_free_bytes
        self._clock = clock
        self._runner = runner
        self._lock = threading.RLock()
        self._armed = False
        self._capture: _Capture | None = None
        self._state = "idle"
        self._job = ""
        self._frames = 0
        self._video_name = ""
        self._closed = False
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.staging_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self._restrict_permissions(self.root)
        self._restrict_permissions(self.staging_root)
        self._remove_stale_staging()

    @staticmethod
    def _restrict_permissions(path: Path) -> None:
        if os.name != "nt":
            try:
                path.chmod(0o700)
            except OSError:
                pass

    @staticmethod
    def _safe_job_slug(job: str) -> str:
        slug = re.sub(r"[^A-Za-z0-9_-]+", "-", job.strip()).strip("-_")[:48]
        return slug or "print"

    def _remove_stale_staging(self) -> None:
        """Drop only app-owned capture directories left by an interrupted process."""
        try:
            for entry in self.staging_root.iterdir():
                match = re.fullmatch(r"capture-(\d+)-[A-Za-z0-9_-]+", entry.name)
                if match is None or entry.is_symlink():
                    continue
                if entry.is_dir() and not self._process_is_running(int(match.group(1))):
                    shutil.rmtree(entry)
        except OSError:
            # A stale cache should not prevent the monitor window from opening.
            pass
        try:
            for entry in self.root.iterdir():
                match = re.fullmatch(r"\.timelapse-p(\d+)-[A-Za-z0-9_-]+\.partial\.mp4", entry.name)
                if match is not None and not self._process_is_running(int(match.group(1))):
                    if entry.is_file() and not entry.is_symlink():
                        entry.unlink(missing_ok=True)
        except OSError:
            pass

    @staticmethod
    def _process_is_running(pid: int) -> bool:
        if pid <= 0:
            return False
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError as exc:
            return exc.errno == errno.EPERM
        return True

    def _partial_output_path(self, capture: _Capture) -> Path:
        return self.root / f".timelapse-p{os.getpid()}-{capture.output.stem}.partial.mp4"

    def _stored_bytes(self) -> int:
        total = 0
        try:
            for entry in self.root.iterdir():
                is_video = entry.suffix == ".mp4" or (
                    entry.name.startswith(".timelapse-") and entry.name.endswith(".partial.mp4")
                )
                if is_video and entry.is_file() and not entry.is_symlink():
                    try:
                        total += entry.stat().st_size
                    except OSError:
                        continue
            for capture_dir in self.staging_root.iterdir():
                if not capture_dir.name.startswith("capture-") or capture_dir.is_symlink() or not capture_dir.is_dir():
                    continue
                for entry in capture_dir.glob("frame-*.jpg"):
                    if not entry.is_file() or entry.is_symlink():
                        continue
                    try:
                        total += entry.stat().st_size
                    except OSError:
                        continue
        except OSError:
            return self.max_bytes
        return total

    def _can_use_storage(
        self,
        additional_bytes: int,
        *,
        disk_reserve_bytes: int | None = None,
        replacing_bytes: int = 0,
    ) -> str | None:
        if self._stored_bytes() - replacing_bytes + additional_bytes > self.max_bytes:
            return "limit"
        try:
            reserve = additional_bytes if disk_reserve_bytes is None else disk_reserve_bytes
            if shutil.disk_usage(self.root).free - reserve < self.min_free_bytes:
                return "disk_full"
        except OSError:
            return "disk_full"
        return None

    def arm(self, *, session_id: str = "", job: str = "") -> bool:
        """Arm capture for the current or next observed active print."""
        with self._lock:
            if self._closed or self._armed or self._capture is not None:
                return False
            if self._can_use_storage(0) is not None:
                self._state = self._can_use_storage(0) or "error"
                self._armed = False
                return False
            self._armed = True
            self._state = "armed"
            if session_id:
                self._start_capture(session_id, job)
            return self._state in {"armed", "recording"}

    def disarm(self) -> bool:
        """Stop an armed or active capture, finalizing any frames already saved."""
        with self._lock:
            if not self._armed and self._capture is None:
                return False
            self._armed = False
            if self._capture is not None:
                self._request_finish(self._capture, "stopped")
            else:
                self._state = "idle"
                self._job = ""
            return True

    def observe(
        self,
        *,
        active: bool,
        session_id: str = "",
        job: str = "",
        completed_record: Any | None = None,
    ) -> None:
        """Bind an armed capture to one observed print and stop on its outcome."""
        with self._lock:
            capture = self._capture
            if completed_record is not None and capture is not None:
                self._armed = False
                outcome = str(getattr(completed_record, "outcome", "interrupted"))
                self._request_finish(capture, "complete" if outcome == "completed" else "interrupted")
                return
            if not active or not session_id:
                return
            if capture is not None:
                if capture.session_id != session_id:
                    self._armed = False
                    self._request_finish(capture, "interrupted")
                return
            if self._armed:
                self._start_capture(session_id, job)

    def _start_capture(self, session_id: str, job: str) -> None:
        if not _SESSION_ID_PATTERN.fullmatch(session_id):
            self._armed = False
            self._state = "error"
            return
        if self._can_use_storage(0) is not None:
            self._armed = False
            self._state = self._can_use_storage(0) or "error"
            return
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        slug = self._safe_job_slug(job)
        unique = uuid.uuid4().hex[:8]
        output = self.root / f"timelapse-{stamp}-{slug}-{unique}.mp4"
        try:
            staging = Path(tempfile.mkdtemp(prefix=f"capture-{os.getpid()}-", dir=self.staging_root))
            self._restrict_permissions(staging)
        except OSError:
            self._armed = False
            self._state = "error"
            return
        capture = _Capture(
            session_id,
            str(job or ""),
            staging,
            output,
            queue.Queue(maxsize=1),
            self._clock(),
        )
        self._capture = capture
        self._state = "recording"
        self._job = capture.job
        self._frames = 0
        self._video_name = ""
        capture.thread = threading.Thread(target=self._writer, args=(capture,), name="timelapse-writer", daemon=True)
        capture.thread.start()

    def offer_frame(self, frame: bytes, *, now: float | None = None) -> bool:
        """Queue at most one eligible frame without blocking the camera worker."""
        moment = self._clock() if now is None else now
        if not isinstance(frame, bytes) or not frame.startswith(b"P6\n") or len(frame) > MAX_FRAME_BYTES:
            return False
        with self._lock:
            capture = self._capture
            if capture is None or capture.finishing or capture.aborted:
                return False
            capture.last_camera_frame_at = moment
            if capture.last_sample_at is not None and moment - capture.last_sample_at < self.interval_seconds:
                return False
            failure = self._can_use_storage(0, disk_reserve_bytes=MAX_STORED_FRAME_BYTES)
            if failure is not None:
                self._armed = False
                self._request_finish(capture, failure)
                return False
            try:
                capture.pending.put_nowait(frame)
            except queue.Full:
                return False
            capture.reserved_bytes += len(frame)
            capture.last_sample_at = moment
            return True

    def tick(self, *, now: float | None = None) -> None:
        """Finish a capture after an extended camera outage."""
        moment = self._clock() if now is None else now
        with self._lock:
            capture = self._capture
            if capture is None or capture.finishing:
                return
            last_camera_activity = (
                capture.started_at if capture.last_camera_frame_at is None else capture.last_camera_frame_at
            )
            if moment - last_camera_activity >= CAMERA_OUTAGE_TIMEOUT_SECONDS:
                self._armed = False
                self._request_finish(capture, "camera_outage")

    def _request_finish(self, capture: _Capture, state: str) -> None:
        if capture.finishing or capture.aborted:
            return
        capture.finishing = True
        capture.stop_state = state
        self._state = "finalizing"

    def _writer(self, capture: _Capture) -> None:
        try:
            while True:
                try:
                    frame = capture.pending.get(timeout=0.1)
                except queue.Empty:
                    with self._lock:
                        if capture.aborted or (capture.finishing and capture.pending.empty()):
                            break
                    continue
                with self._lock:
                    if capture.aborted:
                        capture.reserved_bytes = max(0, capture.reserved_bytes - len(frame))
                        continue
                    index = capture.frame_count
                frame_path = capture.staging / f"frame-{index:08d}.jpg"
                self._encode_frame(frame, frame_path)
                frame_size = frame_path.stat().st_size
                if frame_size < 4 or frame_size > MAX_STORED_FRAME_BYTES:
                    raise ValueError("ffmpeg did not produce a bounded JPEG frame")
                with frame_path.open("rb") as stream:
                    signature = stream.read(2)
                    stream.seek(-2, os.SEEK_END)
                    ending = stream.read(2)
                if signature != b"\xff\xd8" or ending != b"\xff\xd9":
                    raise ValueError("ffmpeg did not produce a JPEG frame")
                failure = self._can_use_storage(0, disk_reserve_bytes=0)
                if failure is not None:
                    frame_path.unlink(missing_ok=True)
                    self._finish_after_frame_failure(capture, failure)
                    with self._lock:
                        capture.reserved_bytes = max(0, capture.reserved_bytes - len(frame))
                    continue
                if os.name != "nt":
                    try:
                        frame_path.chmod(0o600)
                    except OSError:
                        pass
                with self._lock:
                    capture.reserved_bytes = max(0, capture.reserved_bytes - len(frame))
                    capture.frame_count += 1
                    capture.frame_bytes += frame_size
                    self._frames = capture.frame_count
            with self._lock:
                should_abort = capture.aborted
            if should_abort or capture.frame_count == 0:
                self._remove_capture_files(capture)
                empty_state = "stopped" if should_abort else capture.stop_state if capture.finishing else "error"
                self._set_terminal(capture, empty_state, "")
                return
            self._finalize(capture)
        except OSError as exc:
            self._partial_output_path(capture).unlink(missing_ok=True)
            self._remove_capture_files(capture)
            self._set_terminal(capture, "disk_full" if exc.errno == errno.ENOSPC else "error", "")
        except (subprocess.SubprocessError, ValueError):
            self._partial_output_path(capture).unlink(missing_ok=True)
            self._remove_capture_files(capture)
            self._set_terminal(capture, "error", "")

    def _encode_frame(self, frame: bytes, destination: Path) -> None:
        self._runner(
            [
                "ffmpeg",
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-y",
                "-f",
                "image2pipe",
                "-vcodec",
                "ppm",
                "-i",
                "pipe:0",
                "-frames:v",
                "1",
                "-q:v",
                "4",
                "-f",
                "image2",
                str(destination),
            ],
            input=frame,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
            check=True,
        )

    def _finish_after_frame_failure(self, capture: _Capture, state: str) -> None:
        with self._lock:
            capture.finishing = True
            capture.stop_state = state
            self._armed = False
            self._state = "finalizing"
            while True:
                try:
                    pending = capture.pending.get_nowait()
                except queue.Empty:
                    break
                capture.reserved_bytes = max(0, capture.reserved_bytes - len(pending))

    def _finalize(self, capture: _Capture) -> None:
        temporary_output = self._partial_output_path(capture)
        command = [
            "ffmpeg",
            "-hide_banner",
            "-loglevel",
            "error",
            "-nostdin",
            "-y",
            "-framerate",
            str(VIDEO_FPS),
            "-start_number",
            "0",
            "-i",
            str(capture.staging / "frame-%08d.jpg"),
            "-an",
            "-c:v",
            "mpeg4",
            "-q:v",
            "4",
            "-pix_fmt",
            "yuv420p",
            "-movflags",
            "+faststart",
            str(temporary_output),
        ]
        self._runner(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=FINALIZE_TIMEOUT_SECONDS,
            check=True,
        )
        if not temporary_output.is_file() or temporary_output.stat().st_size < 16:
            raise ValueError("ffmpeg did not produce an MP4 file")
        with temporary_output.open("rb") as stream:
            header = stream.read(8)
        if header[4:8] != b"ftyp":
            raise ValueError("ffmpeg did not produce an MP4 file")
        failure = self._can_use_storage(0, disk_reserve_bytes=0, replacing_bytes=capture.frame_bytes)
        if failure is not None:
            temporary_output.unlink(missing_ok=True)
            self._remove_capture_files(capture)
            self._set_terminal(capture, failure, "")
            return
        temporary_output.replace(capture.output)
        if os.name != "nt":
            try:
                capture.output.chmod(0o600)
            except OSError:
                pass
        self._remove_capture_files(capture)
        self._set_terminal(capture, capture.stop_state, capture.output.name)

    @staticmethod
    def _remove_capture_files(capture: _Capture) -> None:
        try:
            shutil.rmtree(capture.staging)
        except OSError:
            pass

    def _set_terminal(self, capture: _Capture, state: str, video_name: str) -> None:
        with self._lock:
            if self._capture is capture:
                self._capture = None
                self._state = state
                self._video_name = video_name
                self._job = capture.job
                self._frames = capture.frame_count

    def status(self) -> TimelapseStatus:
        with self._lock:
            return TimelapseStatus(self._state, self._job, self._frames, self._video_name)

    def reconfigure(self, *, interval_seconds: int, max_mb: int) -> None:
        """Apply saved limits while keeping any current print capture alive."""
        if interval_seconds not in ALLOWED_INTERVAL_SECONDS:
            raise ValueError("unsupported timelapse interval")
        if max_mb not in ALLOWED_MAX_MB:
            raise ValueError("unsupported timelapse storage limit")
        with self._lock:
            self.interval_seconds = interval_seconds
            self.max_bytes = max_mb * 1024 * 1024

    def videos(self) -> tuple[TimelapseVideo, ...]:
        result = []
        try:
            entries = tuple(self.root.iterdir())
        except OSError:
            return ()
        for entry in entries:
            if not _VIDEO_NAME_PATTERN.fullmatch(entry.name) or entry.is_symlink() or not entry.is_file():
                continue
            try:
                stat = entry.stat()
            except OSError:
                continue
            result.append(TimelapseVideo(entry.name, stat.st_size, stat.st_mtime))
        return tuple(sorted(result, key=lambda video: video.modified_at, reverse=True))

    def delete_video(self, name: str) -> bool:
        """Delete one finalized video selected from the app-owned library."""
        if not _VIDEO_NAME_PATTERN.fullmatch(name):
            return False
        path = self.root / name
        with self._lock:
            try:
                if path.is_symlink() or not path.is_file() or path.parent.resolve() != self.root.resolve():
                    return False
                path.unlink()
            except OSError:
                return False
            if self._video_name == name:
                self._video_name = ""
            return True

    def close(self, *, timeout: float = 2.0) -> None:
        """Abort any in-progress capture and release its bounded writer thread."""
        with self._lock:
            self._closed = True
            self._armed = False
            capture = self._capture
            if capture is not None:
                capture.aborted = True
                capture.finishing = True
        if capture is not None and capture.thread is not None:
            capture.thread.join(timeout=max(0.0, timeout))
        if capture is not None and (capture.thread is None or not capture.thread.is_alive()):
            self._remove_capture_files(capture)
            self._set_terminal(capture, "stopped", "")
