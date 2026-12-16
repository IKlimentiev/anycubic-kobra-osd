from __future__ import annotations

import io
import threading
import time
import unittest
from unittest.mock import patch

from camera import CameraStream


class BlockingStream:
    def __init__(self) -> None:
        self.closed = threading.Event()

    def read(self, _size: int = -1) -> bytes:
        self.closed.wait()
        return b""

    def readline(self, _size: int = -1) -> bytes:
        self.closed.wait()
        return b""

    def close(self) -> None:
        self.closed.set()


class DeferredPPMStream:
    def __init__(self, release_frame: threading.Event) -> None:
        self.payload = io.BytesIO(b"P6\n1 1\n255\n\x10\x20\x30")
        self.release_frame = release_frame
        self.closed = threading.Event()

    def read(self, size: int = -1) -> bytes:
        if not self.release_frame.wait(timeout=1):
            if self.closed.is_set():
                return b""
            return b""
        data = self.payload.read(size)
        if data:
            return data
        self.closed.wait()
        return b""

    def readline(self, size: int = -1) -> bytes:
        if not self.release_frame.wait(timeout=1):
            if self.closed.is_set():
                return b""
            return b""
        data = self.payload.readline(size)
        if data:
            return data
        self.closed.wait()
        return b""

    def close(self) -> None:
        self.closed.set()
        self.release_frame.set()


class CameraStreamTests(unittest.TestCase):
    def test_stalled_frame_reader_terminates_and_restarts_the_process(self):
        stop_event = threading.Event()
        stdout = BlockingStream()

        class FakeProcess:
            pid = 1234

            def __init__(self, process_stdout: BlockingStream) -> None:
                self.finished = False
                self.stdout = process_stdout

            def poll(self) -> int | None:
                return 0 if self.finished else None

            def wait(self, timeout: float | None = None) -> int:
                self.finished = True
                self.stdout.close()
                return 0

        calls = 0

        def start_process(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                stop_event.set()
            return FakeProcess(BlockingStream() if calls > 1 else stdout)

        stream = CameraStream("http://printer:18088/flv", lambda _frame: None, stop_event)

        with (
            patch("camera.CAMERA_FRAME_START_TIMEOUT", 0.02),
            patch("camera.CAMERA_FRAME_STALL_TIMEOUT", 0.02),
            patch("camera.CAMERA_RECONNECT_DELAY", 0),
            patch("camera.subprocess.Popen", side_effect=start_process),
            patch("camera.os.killpg"),
        ):
            stream.run()

        self.assertEqual(str(stream.last_error), "camera frame stalled")
        self.assertEqual(calls, 2)
        self.assertTrue(stdout.closed.is_set())
        self.assertTrue(stop_event.is_set())

    def test_delayed_first_frame_uses_startup_timeout_before_stall_timeout(self):
        stop_event = threading.Event()
        release_frame = threading.Event()
        frame_stream = DeferredPPMStream(release_frame)
        frames = []

        class FakeProcess:
            pid = 1234

            def __init__(self, process_stdout: DeferredPPMStream) -> None:
                self.finished = False
                self.stdout = process_stdout

            def poll(self) -> int | None:
                return 0 if self.finished else None

            def wait(self, timeout: float | None = None) -> int:
                self.finished = True
                self.stdout.close()
                return 0

        calls = 0
        first_process_started = threading.Event()

        def start_process(*_args, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                first_process_started.set()
                return FakeProcess(frame_stream)
            stop_event.set()
            return FakeProcess(DeferredPPMStream(threading.Event()))

        stream = CameraStream("http://printer:18088/flv", frames.append, stop_event)

        with (
            patch("camera.CAMERA_FRAME_START_TIMEOUT", 0.5),
            patch("camera.CAMERA_FRAME_STALL_TIMEOUT", 0.02),
            patch("camera.CAMERA_RECONNECT_DELAY", 0),
            patch("camera.subprocess.Popen", side_effect=start_process),
            patch("camera.os.killpg"),
        ):
            worker = threading.Thread(target=stream.run)
            worker.start()
            self.assertTrue(first_process_started.wait(timeout=1))
            time.sleep(0.08)
            release_frame.set()
            worker.join(timeout=2)

        self.assertFalse(worker.is_alive())
        self.assertEqual(frames, [b"P6\n1 1\n255\n\x10\x20\x30"])
        self.assertEqual(calls, 2)
        self.assertTrue(stop_event.is_set())


if __name__ == "__main__":
    unittest.main()
