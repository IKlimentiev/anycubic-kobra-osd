"""CLI/bootstrap stays independent from GTK widget implementation."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import cli


def _gtk_loader():
    return object(), object(), object(), object(), object(), object()


def _dependencies(frontend_factory):
    return {
        "frontend_factory": frontend_factory,
        "gtk_loader": _gtk_loader,
        "setup_desktop_identity": lambda *_args: None,
        "icon_profile": lambda _model: SimpleNamespace(application_id="app.id"),
        "launcher_connect": lambda *_args: "shared-launcher",
    }


def test_cli_builds_separate_profiles_and_frontends(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "kobra-osd",
            "--ip",
            "192.0.2.10",
            "--additional-ip",
            "192.0.2.11",
            "--additional-ip",
            "192.0.2.11",
        ],
    )
    monkeypatch.setattr(cli, "load_settings", lambda: {})
    windows = []

    class FakeGtk:
        def main(self):
            self.called = True

    def frontend_factory(args, *, history_path, launcher_progress):
        window = SimpleNamespace(
            args=args, history_path=history_path, launcher_progress=launcher_progress, close=Mock()
        )
        window.Gtk = FakeGtk()
        windows.append(window)
        return window

    cli.main(**_dependencies(frontend_factory))

    assert len(windows) == 2
    assert [window.args.ip for window in windows] == ["192.0.2.10", "192.0.2.11"]
    assert windows[0].args is not windows[1].args
    assert windows[0].history_path is None
    assert windows[1].history_path is not None
    assert windows[1].launcher_progress == "shared-launcher"
    assert windows[0].Gtk.called


def test_read_only_cli_action_does_not_load_gtk_frontend(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["kobra-osd", "--eta-replay"])
    monkeypatch.setattr(cli, "load_settings", lambda: {})
    monkeypatch.setattr(cli, "read_completed_timelines", lambda _path: ())
    monkeypatch.setattr(cli, "default_timeline_path", lambda: Path("unused.sqlite3"))
    monkeypatch.setitem(sys.modules, "kobra_osd", None)

    cli.main()

    assert '"completed_jobs": 0' in capsys.readouterr().out


def test_cli_closes_already_created_frontends_if_later_profile_fails(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["kobra-osd", "--ip", "192.0.2.10", "--additional-ip", "192.0.2.11"])
    monkeypatch.setattr(cli, "load_settings", lambda: {})
    close = Mock()
    created = SimpleNamespace(close=close)

    def frontend_factory(_args, **_kwargs):
        if close.called:
            raise AssertionError("the first window was closed before construction of the second")
        if getattr(frontend_factory, "called", False):
            raise RuntimeError("second frontend failed")
        frontend_factory.called = True
        return created

    frontend_factory.called = False
    try:
        cli.main(**_dependencies(frontend_factory))
    except RuntimeError as exc:
        assert str(exc) == "second frontend failed"
    else:
        raise AssertionError("frontend construction failure was swallowed")

    close.assert_called_once_with()
