from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from desktop_notifications import DesktopNotifier
from window_platform import is_wayland_session, move_window, request_keep_above


class DesktopPlatformTests(unittest.TestCase):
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
