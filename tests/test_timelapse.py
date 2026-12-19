from __future__ import annotations

import errno
import os
from pathlib import Path
import subprocess
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import shutil

from timelapse import TimelapseManager


FRAME = b"P6\n2 2\n255\n" + bytes(range(12))


class TimelapseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / "timelapses"

    def tearDown(self) -> None:
        self.temp.cleanup()

    @staticmethod
    def fake_ffmpeg(command, **_kwargs) -> None:
        output = Path(command[-1])
        if output.suffix == ".jpg":
            output.write_bytes(b"\xff\xd8synthetic jpeg\xff\xd9")
        else:
            output.write_bytes(b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00")

    def manager(self, **kwargs) -> TimelapseManager:
        return TimelapseManager(self.root, min_free_bytes=0, runner=self.fake_ffmpeg, **kwargs)

    def wait_state(self, manager: TimelapseManager, expected: str) -> None:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if manager.status().state == expected:
                return
            time.sleep(0.01)
        self.fail(f"timelapse did not reach {expected!r}: {manager.status()!r}")

    def wait_frames(self, manager: TimelapseManager, expected: int) -> None:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if manager.status().frames >= expected:
                return
            time.sleep(0.01)
        self.fail(f"timelapse did not save {expected} frames: {manager.status()!r}")

    def test_explicit_arm_captures_interval_and_finalizes_only_matching_print(self):
        manager = self.manager(interval_seconds=10)
        self.assertTrue(manager.arm())
        manager.observe(active=True, session_id="print-1", job="First layer test")
        self.assertEqual(manager.status().state, "recording")
        self.assertTrue(manager.offer_frame(FRAME, now=0))
        self.wait_frames(manager, 1)
        self.assertFalse(manager.offer_frame(FRAME, now=9.9))
        self.assertTrue(manager.offer_frame(FRAME, now=10))

        manager.observe(
            active=False,
            completed_record=SimpleNamespace(record_id="e927ac8f5a544fe195c0", outcome="completed"),
        )
        self.wait_state(manager, "complete")
        videos = manager.videos()
        self.assertEqual(len(videos), 1)
        self.assertTrue(videos[0].name.endswith(".mp4"))
        self.assertEqual(manager.status().frames, 2)
        self.assertEqual(tuple(manager.staging_root.iterdir()), ())
        manager.close()

    def test_interrupted_print_finalizes_partial_video_and_disarms(self):
        manager = self.manager()
        manager.arm(session_id="print-2", job="Interrupted")
        self.assertTrue(manager.offer_frame(FRAME, now=0))
        manager.observe(
            active=False,
            completed_record=SimpleNamespace(record_id="session-print-2", outcome="interrupted"),
        )
        self.wait_state(manager, "interrupted")
        self.assertEqual(len(manager.videos()), 1)
        self.assertTrue(manager.arm())
        manager.disarm()
        manager.close()

    def test_camera_outage_finishes_current_video_without_hanging(self):
        manager = self.manager()
        manager.arm(session_id="print-3", job="Outage")
        self.assertTrue(manager.offer_frame(FRAME, now=1))
        manager.tick(now=1 + 45)
        self.wait_state(manager, "camera_outage")
        self.assertEqual(len(manager.videos()), 1)
        manager.close()

    def test_camera_outage_before_first_frame_releases_the_armed_capture(self):
        manager = self.manager(clock=lambda: 0.0)
        manager.arm(session_id="print-no-first-frame", job="No frame")
        manager.tick(now=45)
        self.wait_state(manager, "camera_outage")
        self.assertEqual(manager.videos(), ())
        self.assertEqual(tuple(manager.staging_root.iterdir()), ())
        manager.close()

    def test_disk_space_and_storage_caps_stop_capture(self):
        manager = self.manager()
        manager.arm(session_id="print-4", job="Disk")
        with patch("timelapse.shutil.disk_usage", return_value=SimpleNamespace(free=1)):
            self.assertFalse(manager.offer_frame(FRAME, now=0))
        self.wait_state(manager, "disk_full")
        self.assertEqual(manager.videos(), ())
        manager.close()

        other = self.manager()
        other.arm(session_id="print-5", job="Quota")
        with patch.object(other, "_stored_bytes", return_value=other.max_bytes + 1):
            self.assertFalse(other.offer_frame(FRAME, now=0))
        self.wait_state(other, "limit")
        self.assertEqual(other.videos(), ())
        other.close()

    def test_write_time_enospc_is_reported_as_disk_full(self):
        manager = self.manager()
        manager.arm(session_id="print-enospc", job="Write failure")
        original_open = Path.open

        def fail_ppm_open(path: Path, *args, **kwargs):
            if path.suffix == ".jpg":
                raise OSError(errno.ENOSPC, "disk full")
            return original_open(path, *args, **kwargs)

        with patch.object(Path, "open", fail_ppm_open):
            self.assertTrue(manager.offer_frame(FRAME, now=0))
            self.wait_state(manager, "disk_full")
        self.assertEqual(manager.videos(), ())
        manager.close()

    def test_restart_cleanup_removes_only_stale_capture_artifacts(self):
        manager = self.manager()
        stale = manager.staging_root / "capture-999999999-abandoned"
        stale.mkdir()
        (stale / "frame-00000000.jpg").write_bytes(b"\xff\xd8stale\xff\xd9")
        stale_partial = self.root / ".timelapse-p999999999-old.partial.mp4"
        stale_partial.write_bytes(b"partial")
        active = manager.staging_root / f"capture-{os.getpid()}-other-window"
        active.mkdir()
        (active / "frame-00000000.jpg").write_bytes(b"\xff\xd8active\xff\xd9")
        active_partial = self.root / f".timelapse-p{os.getpid()}-other-window.partial.mp4"
        active_partial.write_bytes(b"active partial")
        keep = self.root / "timelapse-20261219-test-abcdef12.mp4"
        keep.write_bytes(b"\x00\x00\x00\x18ftypisom")
        manager.close()

        restarted = self.manager()
        self.assertFalse(stale.exists())
        self.assertFalse(stale_partial.exists())
        self.assertTrue(active.exists())
        self.assertTrue(active_partial.exists())
        self.assertTrue(keep.exists())
        restarted.close()

    def test_library_delete_rejects_traversal_and_deletes_selected_video(self):
        manager = self.manager()
        video = self.root / "timelapse-20261219-test-abcdef12.mp4"
        video.write_bytes(b"video")
        self.assertFalse(manager.delete_video("../timelapse-20261219-test-abcdef12.mp4"))
        self.assertTrue(manager.delete_video(video.name))
        self.assertFalse(video.exists())
        manager.close()

    def test_close_cleans_unfinished_frames(self):
        manager = self.manager()
        manager.arm(session_id="print-close", job="Closing")
        self.assertTrue(manager.offer_frame(FRAME, now=0))
        manager.close()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and tuple(manager.staging_root.iterdir()):
            time.sleep(0.01)
        self.assertEqual(tuple(manager.staging_root.iterdir()), ())
        self.assertEqual(manager.videos(), ())

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is optional in the test environment")
    def test_ffmpeg_output_is_a_probeable_mp4(self):
        manager = TimelapseManager(self.root, interval_seconds=5, min_free_bytes=0)
        manager.arm(session_id="print-real-ffmpeg", job="Real MP4")
        for index, moment in enumerate((0, 5, 10), start=1):
            self.assertTrue(manager.offer_frame(FRAME, now=moment))
            self.wait_frames(manager, index)
        manager.disarm()
        self.wait_state(manager, "stopped")
        output = self.root / manager.status().video_name
        self.assertEqual(output.read_bytes()[4:8], b"ftyp")
        probe = shutil.which("ffprobe")
        if probe:
            result = subprocess.run(
                [probe, "-v", "error", "-show_entries", "format=format_name", "-of", "default=nw=1:nk=1", str(output)],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertIn("mp4", result.stdout)
        ffmpeg = shutil.which("ffmpeg")
        if ffmpeg:
            subprocess.run(
                [ffmpeg, "-v", "error", "-i", str(output), "-f", "null", "-"],
                check=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        manager.close()

    @unittest.skipUnless(shutil.which("ffmpeg"), "ffmpeg is optional in the test environment")
    def test_full_hd_frames_are_compressed_before_staging(self):
        manager = TimelapseManager(self.root, min_free_bytes=0)
        frame = b"P6\n1920 1080\n255\n" + bytes((45, 115, 190)) * (1920 * 1080)
        manager.arm(session_id="print-full-hd", job="Full HD")
        self.assertTrue(manager.offer_frame(frame, now=0))
        self.wait_frames(manager, 1)
        staged_frames = tuple(manager.staging_root.glob("capture-*/frame-*.jpg"))
        self.assertEqual(len(staged_frames), 1)
        self.assertLess(staged_frames[0].stat().st_size, len(frame) // 10)
        manager.close()


if __name__ == "__main__":
    unittest.main()
