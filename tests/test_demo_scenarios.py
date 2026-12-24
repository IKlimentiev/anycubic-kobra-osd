"""Deterministic checks for the isolated interactive demo."""

from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

from demo_scenarios import DemoPlayback, SCENARIOS, demo_snapshot
from gtk_demo import DemoOSD
from kobra_osd import GtkOSD


class FakeClock:
    def __init__(self) -> None:
        self.value = 0.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


class FakeGLib:
    def __init__(self) -> None:
        self.timeout_calls: list[tuple[int, object]] = []
        self.removed_sources: list[int] = []

    def timeout_add(self, interval: int, callback: object) -> int:
        self.timeout_calls.append((interval, callback))
        return len(self.timeout_calls)

    def source_remove(self, source_id: int) -> None:
        self.removed_sources.append(source_id)


class DemoScenarioTests(unittest.TestCase):
    def test_scenario_catalog_is_unique_and_each_scenario_builds_a_snapshot(self):
        keys = [scenario.key for scenario in SCENARIOS]
        self.assertEqual(len(keys), 28)
        self.assertEqual(len(set(keys)), len(keys))
        for scenario in SCENARIOS:
            with self.subTest(scenario=scenario.key):
                snapshot = demo_snapshot(scenario.key, now=1000.0, started_at=1000.0)
                self.assertEqual(snapshot.phase, scenario.phase)
                self.assertEqual(snapshot.connected, scenario.key != "offline")

    def test_ambiguous_terminal_and_multi_ace_states_keep_their_meaning(self):
        awaiting_finish = demo_snapshot("awaiting_finish", now=1000.0, started_at=1000.0)
        finished_retract = demo_snapshot("finished_retract", now=1000.0, started_at=1000.0)
        unknown_feed = demo_snapshot("unknown_feed", now=1000.0, started_at=1000.0)
        multi_ace = demo_snapshot("multi_ace", now=1000.0, started_at=1000.0)

        self.assertEqual(awaiting_finish.progress, 100.0)
        self.assertEqual(awaiting_finish.phase, "printing")
        self.assertEqual(finished_retract.status, "Завершено")
        self.assertEqual(finished_retract.last_event.phase, "unfeeding")
        self.assertIsNone(unknown_feed.ace_details[0].loaded_slot)
        self.assertIsNone(unknown_feed.last_event.feed_slot)
        self.assertEqual(len(multi_ace.ace_details), 2)

    def test_stale_scenario_marks_all_critical_reports_old(self):
        snapshot = demo_snapshot("stale", now=1000.0, started_at=1000.0)
        self.assertEqual(snapshot.speed, "")
        self.assertEqual(
            dict(snapshot.report_received_at),
            {"info": 910.0, "tempature": 910.0, "multiColorBox": 910.0},
        )


class DemoPlaybackTests(unittest.TestCase):
    def test_pause_freezes_demo_time_and_resume_continues_from_there(self):
        clock = FakeClock()
        playback = DemoPlayback(clock)
        clock.advance(2.0)
        self.assertFalse(playback.tick())
        self.assertEqual(playback.now, 1002.0)

        playback.set_playing(False)
        clock.advance(30.0)
        self.assertFalse(playback.tick())
        self.assertEqual(playback.now, 1002.0)
        self.assertEqual(playback.index, 4)

        playback.set_playing(True)
        clock.advance(1.0)
        self.assertFalse(playback.tick())
        self.assertEqual(playback.now, 1003.0)

    def test_speed_and_large_tick_advance_the_expected_number_of_scenarios(self):
        clock = FakeClock()
        playback = DemoPlayback(clock)
        playback.set_speed(2.0)
        clock.advance(12.0)
        self.assertTrue(playback.tick())
        self.assertEqual(playback.index, 8)
        self.assertEqual(playback.started_at, 1024.0)
        self.assertEqual(playback.now, 1024.0)

    def test_step_wraps_in_both_directions_and_pauses(self):
        clock = FakeClock()
        playback = DemoPlayback(clock)
        playback.select(0)
        playback.step(-1)
        self.assertEqual(playback.scenario.key, "offline")
        self.assertFalse(playback.playing)
        playback.step(1)
        self.assertEqual(playback.scenario.key, "idle")
        self.assertFalse(playback.playing)

    def test_invalid_scenario_and_speed_are_rejected(self):
        playback = DemoPlayback(FakeClock())
        for index in (-1, len(SCENARIOS)):
            with self.subTest(index=index), self.assertRaises(ValueError):
                playback.select(index)
        with self.assertRaises(ValueError):
            playback.set_speed(1.5)


class DemoTimerTests(unittest.TestCase):
    def _demo(self, *, animations_enabled: bool, playing: bool = True, source_id: int | None = None):
        demo = object.__new__(DemoOSD)
        demo.GLib = FakeGLib()
        demo._demo_source = source_id
        demo._closing = False
        demo.playback = SimpleNamespace(playing=playing)
        demo._animations_enabled = lambda: animations_enabled
        return demo

    def test_animation_disabled_demo_uses_slow_accessible_tick(self):
        demo = self._demo(animations_enabled=False)
        DemoOSD._schedule_demo(demo)
        self.assertEqual(demo.GLib.timeout_calls[0][0], 250)

    def test_animation_enabled_demo_uses_activity_frame_tick(self):
        demo = self._demo(animations_enabled=True)
        DemoOSD._schedule_demo(demo)
        self.assertEqual(demo.GLib.timeout_calls[0][0], DemoOSD.ACTIVITY_FRAME_MS)

    def test_paused_or_closing_demo_removes_timer_without_rescheduling(self):
        for playing, closing in ((False, False), (True, True)):
            with self.subTest(playing=playing, closing=closing):
                demo = self._demo(animations_enabled=True, playing=playing, source_id=17)
                demo._closing = closing
                DemoOSD._schedule_demo(demo)
                self.assertEqual(demo.GLib.removed_sources, [17])
                self.assertEqual(demo.GLib.timeout_calls, [])
                self.assertIsNone(demo._demo_source)


class DemoIsolationTests(unittest.TestCase):
    def test_demo_does_not_start_live_workers_or_production_timers(self):
        demo = object.__new__(DemoOSD)
        with (
            patch.object(GtkOSD, "_start_workers", side_effect=AssertionError("live worker started")),
            patch.object(GtkOSD, "_install_timers", side_effect=AssertionError("production timer installed")),
        ):
            DemoOSD._start_workers(demo)
            DemoOSD._install_timers(demo)

    def test_demo_action_sender_only_shows_a_local_preview(self):
        demo = object.__new__(DemoOSD)
        demo.demo_text = {"action_preview": "Demo: no command was sent"}
        preview: list[tuple[str, str]] = []
        demo._set_inline_status = lambda message, tone: preview.append((message, tone))
        demo._inline_mode = "temperature"
        demo._inline_confirmation = "pending"
        demo._inline_row_signature = "nozzle"
        demo._update_accessible_controls = lambda: None
        demo.area = SimpleNamespace(queue_draw=lambda: None)

        with patch.object(GtkOSD, "_send_inline_command", side_effect=AssertionError("printer command sent")):
            DemoOSD._send_inline_command(demo, "set_nozzle_temp", {"target": 220})

        self.assertEqual(preview, [("Demo: no command was sent", "MUTED")])
        self.assertIsNone(demo._inline_mode)
        self.assertIsNone(demo._inline_confirmation)
        self.assertIsNone(demo._inline_row_signature)


if __name__ == "__main__":
    unittest.main()
