from __future__ import annotations

import asyncio
import sys
import threading
import time
import types
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from errors import AuthenticationError, NetworkError
from kobra_osd import CloudMonitor, Monitor
from domain import Snapshot, lan_snapshot
from observability import RuntimeMetrics
from telemetry import _apply_ace_color_groups, _remember_ace_color_groups


class FakeSession:
    def __init__(self) -> None:
        self.closed = False
        self.get_urls: list[str] = []

    async def __aenter__(self) -> "FakeSession":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def close(self) -> None:
        self.closed = True

    def get(self, url: str):
        self.get_urls.append(url)
        return FakeResponse()


class FakeResponse:
    status = 404

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def json(self, **_kwargs: object) -> dict:
        return {}


class FakeLanClient:
    def __init__(self, _info: object):
        self.state_listener = None
        self.connection_listener = None
        self.disconnected = False

    def add_state_listener(self, listener):
        self.state_listener = listener

    def add_connection_listener(self, listener):
        self.connection_listener = listener

    async def connect(self):
        self.connection_listener(True)

    async def query_all(self):
        self.state_listener({"printer_state": "free"})

    async def disconnect(self):
        self.disconnected = True


class TelemetryContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_acepro_path_reuses_a_caller_owned_session(self):
        session = FakeSession()
        monitor = Monitor("192.168.1.50", 60, lambda _snapshot: None, threading.Event())

        with patch("telemetry.aiohttp.ClientSession", side_effect=AssertionError("session should be reused")):
            await monitor._acepro_path(session)
            await monitor._acepro_path(session)

        self.assertEqual(
            session.get_urls,
            [
                "http://192.168.1.50:7125/server/ace/status",
                "http://192.168.1.50:7125/server/ace/status",
            ],
        )
        self.assertFalse(session.closed)

    async def test_lan_monitor_publishes_connection_and_normalized_state(self):
        stop_event = threading.Event()
        published = []
        client = None

        def publish(snapshot):
            published.append(snapshot)
            if snapshot.status == "Готов":
                stop_event.set()

        def make_client(info):
            nonlocal client
            client = FakeLanClient(info)
            return client

        monitor = Monitor("192.168.1.50", 60, publish, stop_event, RuntimeMetrics())
        with (
            patch("telemetry.aiohttp.ClientSession", return_value=FakeSession()),
            patch("telemetry.handshake", new=AsyncMock(return_value=SimpleNamespace())),
            patch("telemetry.AnycubicLanClient", side_effect=make_client),
        ):
            await asyncio.wait_for(monitor.run(), timeout=1)

        self.assertEqual([snapshot.status for snapshot in published], ["Онлайн", "Готов"])
        self.assertIsNotNone(client)
        self.assertTrue(client.disconnected)
        self.assertIsNone(monitor.last_error)

    async def test_lan_camera_capture_starts_after_connect_and_reconnect(self):
        async def run_monitor(reconnect: bool) -> tuple[list[tuple[str, str, dict]], threading.Event]:
            stop_event = threading.Event()
            camera_ready = threading.Event()
            commands: list[tuple[str, str, dict]] = []

            class CameraClient(FakeLanClient):
                async def connect(self):
                    return None

                async def send_command(self, kind, action, payload):
                    commands.append((str(kind), action, payload))

                async def query_all(self):
                    self.state_listener({"printer_state": "free"})
                    if reconnect:
                        self.connection_listener(True)
                        await asyncio.sleep(0)
                    stop_event.set()

            monitor = Monitor(
                "192.168.1.50",
                60,
                lambda _snapshot: None,
                stop_event,
                start_camera=True,
                camera_ready=camera_ready,
            )
            with (
                patch("telemetry.aiohttp.ClientSession", return_value=FakeSession()),
                patch("telemetry.handshake", new=AsyncMock(return_value=SimpleNamespace())),
                patch("telemetry.AnycubicLanClient", CameraClient),
                patch.object(Monitor, "_acepro_path", new=AsyncMock(return_value=SimpleNamespace())),
            ):
                await asyncio.wait_for(monitor.run(), timeout=1)
            return commands, camera_ready

        initial_commands, initial_ready = await run_monitor(reconnect=False)
        reconnect_commands, reconnect_ready = await run_monitor(reconnect=True)

        expected = ("video", "startCapture", {})
        self.assertEqual(initial_commands, [expected])
        self.assertEqual(reconnect_commands, [expected, expected])
        self.assertTrue(initial_ready.is_set())
        self.assertTrue(reconnect_ready.is_set())

    async def test_lan_monitor_classifies_connection_failure_and_retries(self):
        stop_event = threading.Event()
        published = []
        metrics = RuntimeMetrics()

        def publish(snapshot):
            published.append(snapshot)
            stop_event.set()

        monitor = Monitor("192.168.1.50", 60, publish, stop_event, metrics)
        with (
            patch("telemetry.aiohttp.ClientSession", return_value=FakeSession()),
            patch("telemetry.handshake", new=AsyncMock(side_effect=OSError("offline"))),
        ):
            await asyncio.wait_for(monitor.run(), timeout=1)

        self.assertEqual(published[0].status, "Нет связи")
        self.assertIsInstance(monitor.last_error, NetworkError)
        self.assertEqual(metrics.snapshot().errors, 1)
        self.assertEqual(metrics.snapshot().reconnects, 1)

    async def test_lan_monitor_recovers_after_a_transient_handshake_failure(self):
        stop_event = threading.Event()
        published = []
        metrics = RuntimeMetrics()

        def publish(snapshot):
            published.append(snapshot)
            if snapshot.status == "Готов":
                stop_event.set()

        monitor = Monitor("192.168.1.50", 60, publish, stop_event, metrics)
        with (
            patch("telemetry.aiohttp.ClientSession", return_value=FakeSession()),
            patch(
                "telemetry.handshake",
                new=AsyncMock(side_effect=[OSError("temporary offline"), SimpleNamespace()]),
            ),
            patch("telemetry.AnycubicLanClient", FakeLanClient),
            patch("telemetry.ReconnectBackoff.next_delay", return_value=0),
        ):
            await asyncio.wait_for(monitor.run(), timeout=1)

        self.assertEqual([snapshot.status for snapshot in published], ["Нет связи", "Онлайн", "Готов"])
        self.assertIsNone(monitor.last_error)
        self.assertEqual(metrics.snapshot().errors, 1)
        self.assertEqual(metrics.snapshot().reconnects, 1)

    async def test_lan_monitor_recovers_after_an_established_connection_drops(self):
        stop_event = threading.Event()
        published = []
        metrics = RuntimeMetrics()
        clients = []

        class FlakyClient(FakeLanClient):
            async def query_all(self):
                if len(clients) == 1:
                    raise OSError("connection reset")
                self.state_listener({"printer_state": "free"})
                stop_event.set()

        def make_client(info):
            client = FlakyClient(info)
            clients.append(client)
            return client

        monitor = Monitor("192.168.1.50", 60, published.append, stop_event, metrics)
        with (
            patch("telemetry.aiohttp.ClientSession", return_value=FakeSession()),
            patch("telemetry.handshake", new=AsyncMock(side_effect=[SimpleNamespace(), SimpleNamespace()])),
            patch("telemetry.AnycubicLanClient", side_effect=make_client),
            patch.object(Monitor, "_acepro_path", new=AsyncMock(return_value=SimpleNamespace())),
            patch("telemetry.ReconnectBackoff.next_delay", return_value=0),
        ):
            await asyncio.wait_for(monitor.run(), timeout=1)

        self.assertEqual(len(clients), 2)
        self.assertTrue(all(client.disconnected for client in clients))
        self.assertEqual(
            [snapshot.status for snapshot in published],
            ["Онлайн", "Нет связи", "Онлайн", "Готов"],
        )
        self.assertEqual(metrics.snapshot().reconnects, 1)

    async def test_cloud_monitor_exposes_authentication_failure_without_token(self):
        stop_event = threading.Event()
        published = []
        metrics = RuntimeMetrics()

        class FakeCloudAPI:
            def __init__(self, **_kwargs):
                pass

            async def check_api_tokens(self):
                raise RuntimeError("invalid token secret-token")

        cloud_module = types.ModuleType("anycubic_cloud_api")
        cloud_module.AnycubicAuthMode = SimpleNamespace(WEB="web", SLICER="slicer", ANDROID="android")
        cloud_module.AnycubicMQTTAPI = FakeCloudAPI

        def publish(snapshot):
            published.append(snapshot)
            stop_event.set()

        monitor = CloudMonitor(
            token="secret-token",
            auth_mode="web",
            region="international",
            printer_id=None,
            printer_name=None,
            poll=60,
            publish=publish,
            stop_event=stop_event,
            metrics=metrics,
        )
        with (
            patch.dict(sys.modules, {"anycubic_cloud_api": cloud_module}),
            patch("telemetry.aiohttp.ClientSession", return_value=FakeSession()),
        ):
            await asyncio.wait_for(monitor.run(), timeout=1)

        self.assertEqual(published[0].status, "Нет связи")
        self.assertNotIn("secret-token", published[0].error)
        self.assertIsInstance(monitor.last_error, AuthenticationError)
        self.assertNotIn("secret-token", str(monitor.last_error))
        self.assertEqual(metrics.snapshot().errors, 1)

    async def test_cloud_monitor_passes_auth_region_and_selects_printer(self):
        stop_event = threading.Event()
        published = []
        api_kwargs = {}

        class FakePrinter:
            id = "42"
            name = "Kobra S1"

            async def update_info_from_api(self, *, with_project):
                self.with_project = with_project
                stop_event.set()

        printer = FakePrinter()

        class FakeCloudAPI:
            def __init__(self, **kwargs):
                api_kwargs.update(kwargs)

            async def check_api_tokens(self):
                return True

            async def list_my_printers(self, *, ignore_init_errors):
                self.ignore_init_errors = ignore_init_errors
                return [printer]

        cloud_module = types.ModuleType("anycubic_cloud_api")
        cloud_module.AnycubicAuthMode = SimpleNamespace(WEB="web", SLICER="slicer", ANDROID="android")
        cloud_module.AnycubicMQTTAPI = FakeCloudAPI

        monitor = CloudMonitor(
            token="token",
            auth_mode="slicer",
            region="china",
            printer_id=42,
            printer_name=None,
            poll=60,
            publish=published.append,
            stop_event=stop_event,
        )
        with (
            patch.dict(sys.modules, {"anycubic_cloud_api": cloud_module}),
            patch("telemetry.aiohttp.ClientSession", return_value=FakeSession()),
            patch("telemetry._cloud_snapshot", side_effect=lambda _printer: Snapshot(status="Готов")),
        ):
            await asyncio.wait_for(monitor.run(), timeout=1)

        self.assertEqual(api_kwargs["auth_mode"], "slicer")
        self.assertEqual(api_kwargs["region"], "china")
        self.assertTrue(published)
        self.assertIsNone(monitor.last_error)

    async def test_cloud_api_polling_continues_after_mqtt_connect_failure(self):
        stop_event = threading.Event()
        published = []
        api_kwargs = {}

        async def inline_to_thread(function, /, *args, **kwargs):
            # The fake MQTT methods are non-blocking; keep this contract test
            # independent of the host's default executor implementation.
            return function(*args, **kwargs)

        class FakePrinter:
            id = 42
            name = "Kobra S1"

            def __init__(self):
                self.updates = 0

            async def update_info_from_api(self, *, with_project):
                self.updates += 1
                self.with_project = with_project
                api_kwargs["mqtt_callback_printer_update"]()
                if self.updates >= 3:
                    stop_event.set()

        printer = FakePrinter()

        class FakeCloudAPI:
            def __init__(self, **kwargs):
                api_kwargs.update(kwargs)
                self.anycubic_auth = SimpleNamespace(supports_mqtt_login=True)

            async def check_api_tokens(self):
                return True

            async def list_my_printers(self, *, ignore_init_errors):
                return [printer]

            def mqtt_add_subscribed_printer(self, _printer):
                return None

            def connect_mqtt(self):
                raise OSError("temporary MQTT failure")

            def disconnect_mqtt(self):
                return None

        cloud_module = types.ModuleType("anycubic_cloud_api")
        cloud_module.AnycubicAuthMode = SimpleNamespace(WEB="web", SLICER="slicer", ANDROID="android")
        cloud_module.AnycubicMQTTAPI = FakeCloudAPI
        monitor = CloudMonitor(
            token="token",
            auth_mode="web",
            region="international",
            printer_id=None,
            printer_name=None,
            poll=0.01,
            publish=published.append,
            stop_event=stop_event,
        )

        with (
            patch.dict(sys.modules, {"anycubic_cloud_api": cloud_module}),
            patch("telemetry.aiohttp.ClientSession", return_value=FakeSession()),
            patch("telemetry._cloud_snapshot", side_effect=lambda _printer: Snapshot(status="Готов")),
            patch("telemetry.asyncio.to_thread", new=inline_to_thread),
        ):
            await asyncio.wait_for(monitor.run(), timeout=1)

        self.assertGreaterEqual(printer.updates, 3)
        self.assertTrue(published)
        self.assertTrue(api_kwargs["mqtt_callback_printer_update"])


class CloudControlTests(unittest.IsolatedAsyncioTestCase):
    def make_monitor(self, *, printer, api, status_age=0.0):
        monitor = CloudMonitor(
            token="secret-token",
            auth_mode="web",
            region="international",
            printer_id=42,
            printer_name=None,
            poll=15,
            publish=lambda _snapshot: None,
            stop_event=threading.Event(),
        )
        monitor._loop = asyncio.get_running_loop()
        monitor._api = api
        monitor._printer = printer
        monitor._latest_snapshot = SimpleNamespace(ace_details=())
        monitor._last_status_received_at = time.monotonic() - status_age
        return monitor

    async def test_cloud_commands_require_fresh_status_and_use_existing_api(self):
        project = SimpleNamespace(print_in_progress=True, print_is_paused=False)
        printer = SimpleNamespace(latest_project=project, set_light=AsyncMock(return_value=None))
        api = SimpleNamespace(pause_print=AsyncMock(return_value="paused"))
        monitor = self.make_monitor(printer=printer, api=api)

        self.assertEqual(
            await monitor._send_command("pause", box_id=None, slot_index=None, target_temp=None, speed_mode=None),
            "paused",
        )
        self.assertEqual(
            await monitor._send_command("light_on", box_id=None, slot_index=None, target_temp=None, speed_mode=None),
            "Cloud command accepted",
        )
        api.pause_print.assert_awaited_once_with(printer, project=project)
        printer.set_light.assert_awaited_once_with(True)

    async def test_cloud_commands_reject_stale_status_before_calling_api(self):
        printer = SimpleNamespace(latest_project=SimpleNamespace(print_in_progress=True, print_is_paused=False))
        api = SimpleNamespace(pause_print=AsyncMock())
        monitor = self.make_monitor(printer=printer, api=api, status_age=31)

        self.assertFalse(monitor.controls_available)
        with self.assertRaisesRegex(RuntimeError, "stale"):
            await monitor._send_command("pause", box_id=None, slot_index=None, target_temp=None, speed_mode=None)
        api.pause_print.assert_not_awaited()

    async def test_cloud_commands_bound_temperature_and_verify_loaded_ace_slot(self):
        printer = SimpleNamespace(
            latest_project=SimpleNamespace(print_in_progress=True, print_is_paused=False),
            set_target_temperature=AsyncMock(return_value="temperature-set"),
            multi_color_box_feed_filament=AsyncMock(return_value="feed-finished"),
        )
        api = SimpleNamespace()
        monitor = self.make_monitor(printer=printer, api=api)
        monitor._latest_snapshot = SimpleNamespace(
            ace_details=(SimpleNamespace(box_id=2, loaded_slot=1),),
        )

        with self.assertRaisesRegex(RuntimeError, "between 0 and 300"):
            await monitor._send_command(
                "set_nozzle_temp", box_id=None, slot_index=None, target_temp=301, speed_mode=None
            )
        with self.assertRaisesRegex(RuntimeError, "currently loaded"):
            await monitor._send_command("ace_finish", box_id=2, slot_index=0, target_temp=None, speed_mode=None)
        self.assertEqual(
            await monitor._send_command("ace_finish", box_id=2, slot_index=1, target_temp=None, speed_mode=None),
            "feed-finished",
        )
        printer.set_target_temperature.assert_not_awaited()
        printer.multi_color_box_feed_filament.assert_awaited_once_with(slot_index=1, box_id=2, finish=True)

    async def test_cloud_speed_mode_requires_model_advertisement(self):
        project = SimpleNamespace(
            print_in_progress=True,
            print_is_paused=False,
            available_print_speed_modes=[SimpleNamespace(mode=2)],
        )
        printer = SimpleNamespace(
            latest_project=project,
            change_print_setting_speed_mode=AsyncMock(return_value="mode-set"),
        )
        monitor = self.make_monitor(printer=printer, api=SimpleNamespace())

        self.assertTrue(monitor.supports_speed_mode(2))
        self.assertFalse(monitor.supports_speed_mode(3))
        with self.assertRaisesRegex(RuntimeError, "does not report support"):
            await monitor._send_command("set_speed_mode", box_id=None, slot_index=None, target_temp=None, speed_mode=3)
        self.assertEqual(
            await monitor._send_command("set_speed_mode", box_id=None, slot_index=None, target_temp=None, speed_mode=2),
            "mode-set",
        )
        printer.change_print_setting_speed_mode.assert_awaited_once_with(2)


class RawAceColorTests(unittest.TestCase):
    def test_raw_lan_palette_survives_parser_and_clears_when_slot_becomes_solid(self):
        from anycubic_lan import parse_message

        cache = {}
        raw_message = {
            "type": "multi_color_box",
            "action": "report",
            "state": "success",
            "data": {
                "multi_color_box": [
                    {
                        "id": 7,
                        "slots": [
                            {
                                "index": 0,
                                "color": [25, 70, 180],
                                "color_group": [[25, 70, 180, 255], [210, 45, 80, 255], [250, 190, 40, 255]],
                            }
                        ],
                    }
                ]
            },
        }
        _remember_ace_color_groups(cache, parse_message(raw_message))
        snapshot = lan_snapshot(
            {"ace_boxes": [{"id": 7, "loaded_slot": 0, "slots": [{"index": 0, "color": [25, 70, 180]}]}]}
        )
        colored = _apply_ace_color_groups(snapshot, cache)
        self.assertEqual(
            colored.ace_details[0].slots[0].color_group,
            ((25, 70, 180), (210, 45, 80), (250, 190, 40)),
        )

        raw_message["data"]["multi_color_box"][0]["slots"][0]["color_group"] = []
        _remember_ace_color_groups(cache, parse_message(raw_message))
        solid = _apply_ace_color_groups(snapshot, cache)
        self.assertEqual(solid.ace_details[0].slots[0].color_group, ())

    def test_partial_and_malformed_reports_preserve_palettes_by_box_and_slot(self):
        from anycubic_lan import parse_message

        def remember(cache, slots):
            report = parse_message(
                {
                    "type": "multi_color_box",
                    "action": "report",
                    "state": "success",
                    "data": {"multi_color_box": [{"id": 7, "slots": slots}]},
                }
            )
            _remember_ace_color_groups(cache, report)

        first = [[25, 70, 180, 255], [210, 45, 80, 255], [250, 190, 40, 255]]
        second = [[10, 160, 50, 255], [40, 90, 210, 255]]
        updated = [[140, 30, 200, 255], [250, 220, 30, 255]]
        cache = {}
        remember(cache, [{"index": 0, "color_group": first}, {"index": 1, "color_group": second}])

        # A state fragment with no palette is not a request to clear it.
        remember(cache, [{"index": 0, "color": [25, 70, 180]}])
        # A malformed non-empty palette must not replace the last valid one.
        remember(cache, [{"index": 0, "color_group": ["not-an-rgb-color"]}])

        snapshot = lan_snapshot(
            {
                "ace_boxes": [
                    {"id": 8, "slots": [{"index": 0}]},
                    {"id": 7, "slots": [{"index": 0}, {"index": 1}]},
                ]
            }
        )
        colored = _apply_ace_color_groups(snapshot, cache)
        self.assertEqual(colored.ace_details[1].slots[0].color_group, ((25, 70, 180), (210, 45, 80), (250, 190, 40)))
        self.assertEqual(colored.ace_details[1].slots[1].color_group, ((10, 160, 50), (40, 90, 210)))

        remember(cache, [{"index": 0, "color_group": updated}])
        updated_snapshot = _apply_ace_color_groups(snapshot, cache)
        self.assertEqual(updated_snapshot.ace_details[1].slots[0].color_group, ((140, 30, 200), (250, 220, 30)))
        self.assertEqual(updated_snapshot.ace_details[1].slots[1].color_group, ((10, 160, 50), (40, 90, 210)))

        # Only an explicit empty list clears that slot; its neighbour survives.
        remember(cache, [{"index": 0, "color_group": []}])
        cleared_snapshot = _apply_ace_color_groups(snapshot, cache)
        self.assertEqual(cleared_snapshot.ace_details[1].slots[0].color_group, ())
        self.assertEqual(cleared_snapshot.ace_details[1].slots[1].color_group, ((10, 160, 50), (40, 90, 210)))


if __name__ == "__main__":
    unittest.main()
