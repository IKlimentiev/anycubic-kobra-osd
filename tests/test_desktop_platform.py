from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from desktop_integration import APPLICATION_ID, UnityLauncherProgress
from desktop_notifications import DesktopNotifier
from kobra_osd import configure_desktop_identity
from window_platform import is_wayland_session, move_window, request_keep_above


class DesktopPlatformTests(unittest.TestCase):
    def test_desktop_identity_sets_the_process_level_x11_class(self):
        calls = []
        glib = SimpleNamespace(
            set_prgname=lambda value: calls.append(("prgname", value)),
            set_application_name=lambda value: calls.append(("appname", value)),
        )
        gdk = SimpleNamespace(set_program_class=lambda value: calls.append(("program_class", value)))

        with patch("kobra_osd._DESKTOP_IDENTITY_CONFIGURED", False):
            configure_desktop_identity(glib, "kobra-x", gdk)

        self.assertEqual(
            calls,
            [
                ("prgname", "io.github.kobra_s1_osd-kobra-x"),
                ("appname", "Kobra X OSD"),
                ("program_class", "KobraXOSD"),
            ],
        )

    def test_unity_launcher_entry_uses_shared_app_id_and_deduplicates_updates(self):
        connection = Mock()

        class FakeGLib:
            @staticmethod
            def Variant(signature, value):
                return signature, value

        progress = UnityLauncherProgress(connection, FakeGLib)
        self.assertTrue(progress.set_progress(42))
        self.assertTrue(progress.set_progress(42))
        connection.emit_signal.assert_called_once()
        args = connection.emit_signal.call_args.args
        self.assertEqual(
            args[:4], (None, "/com/canonical/unity/launcherentry", "com.canonical.Unity.LauncherEntry", "Update")
        )
        self.assertEqual(args[4][0], "(sa{sv})")
        app_uri, properties = args[4][1]
        self.assertEqual(app_uri, f"application://{APPLICATION_ID}.desktop")
        self.assertEqual(properties["progress"], ("d", 0.42))
        self.assertEqual(properties["progress-visible"], ("b", True))

        self.assertTrue(progress.set_progress(None))
        hidden_args = connection.emit_signal.call_args.args
        self.assertEqual(hidden_args[4][1][1]["progress-visible"], ("b", False))
        self.assertNotIn("progress", hidden_args[4][1][1])

    def test_unity_launcher_hides_ambiguous_progress_from_multiple_windows(self):
        connection = Mock()

        class FakeGLib:
            @staticmethod
            def Variant(signature, value):
                return signature, value

        progress = UnityLauncherProgress(connection, FakeGLib)
        first_window = object()
        second_window = object()
        progress.set_progress(25, owner=first_window)
        progress.set_progress(70, owner=second_window)
        hidden = connection.emit_signal.call_args.args[4][1][1]
        self.assertEqual(hidden["progress-visible"], ("b", False))
        self.assertNotIn("progress", hidden)

        progress.set_progress(None, owner=second_window)
        restored = connection.emit_signal.call_args.args[4][1][1]
        self.assertEqual(restored["progress"], ("d", 0.25))
        self.assertEqual(restored["progress-visible"], ("b", True))

    def test_detects_wayland_without_assuming_desktop_shell(self):
        self.assertTrue(is_wayland_session(SimpleNamespace(get_name=lambda: "wayland-0")))
        self.assertFalse(is_wayland_session(SimpleNamespace(get_name=lambda: ":0")))
        self.assertFalse(is_wayland_session(None))

    def test_wayland_compositor_controls_position_and_stacking(self):
        window = Mock()
        self.assertFalse(move_window(window, 10, 20, wayland=True))
        self.assertFalse(request_keep_above(window, True, wayland=True))
        window.move.assert_not_called()
        window.set_keep_above.assert_not_called()

    def test_x11_window_manager_requests_are_forwarded(self):
        window = Mock()
        self.assertTrue(move_window(window, 10, 20, wayland=False))
        self.assertTrue(request_keep_above(window, True, wayland=False))
        window.move.assert_called_once_with(10, 20)
        window.set_keep_above.assert_called_once_with(True)

    def test_notification_uses_session_service_and_bounds_content(self):
        notifier = DesktopNotifier()
        connection = Mock()
        gio = SimpleNamespace(DBusCallFlags=SimpleNamespace(NONE=0))
        variants = []

        class FakeGLib:
            @staticmethod
            def Variant(signature, value):
                result = (signature, value)
                variants.append(result)
                return result

        notifier._connection = connection
        notifier._gio = gio
        notifier._glib = FakeGLib
        self.assertTrue(notifier.notify("T" * 140, "B" * 600, urgent=True))
        args = connection.call.call_args.args
        self.assertEqual(
            args[:4],
            (
                "org.freedesktop.Notifications",
                "/org/freedesktop/Notifications",
                "org.freedesktop.Notifications",
                "Notify",
            ),
        )
        self.assertEqual(variants[-1][0], "(susssasa{sv}i)")
        self.assertEqual(len(variants[-1][1][3]), 128)
        self.assertEqual(len(variants[-1][1][4]), 512)
        self.assertEqual(variants[-1][1][6]["urgency"], ("y", 2))


if __name__ == "__main__":
    unittest.main()
