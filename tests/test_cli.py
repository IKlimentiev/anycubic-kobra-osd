"""CLI/bootstrap stays independent from GTK widget implementation."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import cli
from printer_profiles import save_named_printer_profile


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
    monkeypatch.setattr(cli, "load_saved_printer_profiles", lambda: ())
    monkeypatch.setattr(cli, "collector_socket_path", lambda _profile_id: Path("missing-collector.sock"))
    windows = []

    class FakeGtk:
        def main(self):
            self.called = True

    def frontend_factory(args, *, history_path, launcher_progress, start_hidden=False, fleet_managed=False):
        window = SimpleNamespace(
            args=args,
            history_path=history_path,
            launcher_progress=launcher_progress,
            start_hidden=start_hidden,
            fleet_managed=fleet_managed,
            close=Mock(),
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
    assert [window.args.backend for window in windows] == ["direct", "direct"]
    assert windows[0].Gtk.called


def test_cli_auto_selects_running_collector_and_preserves_service_camera(monkeypatch, tmp_path):
    monkeypatch.setattr(sys, "argv", ["kobra-osd", "--ip", "192.0.2.31", "--camera"])
    monkeypatch.setattr(cli, "load_settings", lambda: {})
    monkeypatch.setattr(cli, "load_saved_printer_profiles", lambda: ())
    path = tmp_path / "collector.sock"
    path.touch()
    monkeypatch.setattr(cli, "collector_socket_path", lambda _profile_id: path)
    windows = []

    def frontend_factory(args, **_kwargs):
        window = SimpleNamespace(args=args, close=Mock())
        window.Gtk = SimpleNamespace(main=lambda: None)
        windows.append(window)
        return window

    cli.main(**_dependencies(frontend_factory))

    assert len(windows) == 1
    assert windows[0].args.backend == "service"
    assert windows[0].args.camera is True


def test_read_only_cli_action_does_not_load_gtk_frontend(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["kobra-osd", "--eta-replay"])
    monkeypatch.setattr(cli, "load_settings", lambda: {})
    monkeypatch.setattr(cli, "read_completed_timelines", lambda _path: ())
    monkeypatch.setattr(cli, "default_timeline_path", lambda: Path("unused.sqlite3"))
    monkeypatch.setitem(sys.modules, "kobra_osd", None)

    cli.main(read_timelines=lambda _path: ())

    assert '"completed_jobs": 0' in capsys.readouterr().out


def test_cli_closes_already_created_frontends_if_later_profile_fails(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["kobra-osd", "--ip", "192.0.2.10", "--additional-ip", "192.0.2.11"])
    monkeypatch.setattr(cli, "load_settings", lambda: {})
    monkeypatch.setattr(cli, "load_saved_printer_profiles", lambda: ())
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


def test_saved_lan_and_cloud_profiles_start_as_isolated_hidden_frontends(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["kobra-osd"])
    monkeypatch.setattr(cli, "load_settings", lambda: {"cloud_token": "private-token"})
    lan_profiles = save_named_printer_profile((), "Workshop LAN", {"mode": "lan", "ip": "192.0.2.10", "poll": 5})
    lan_profiles = save_named_printer_profile(
        lan_profiles, "Office LAN", {"mode": "lan", "ip": "192.0.2.11", "poll": 10}
    )
    saved_profiles = save_named_printer_profile(
        lan_profiles,
        "Cloud printer",
        {"mode": "cloud", "cloud_printer_id": 42, "cloud_printer_name": "Cloud workshop", "poll": 20},
    )
    monkeypatch.setattr(cli, "load_saved_printer_profiles", lambda: saved_profiles)
    apps = []
    dashboard_calls = []

    class FakeGtk:
        def main(self):
            self.called = True

    def frontend_factory(args, **kwargs):
        app = SimpleNamespace(args=args, Gtk=FakeGtk(), close=Mock(), **kwargs)
        apps.append(app)
        return app

    def overview_factory(profiles, frontends, **kwargs):
        dashboard_calls.append((profiles, frontends, kwargs))
        return SimpleNamespace(close=Mock())

    cli.main(**_dependencies(frontend_factory), overview_factory=overview_factory)

    profiles, frontends, options = dashboard_calls[0]
    assert len(profiles) == len(frontends) == 3
    assert [profile.args.mode for profile in profiles] == ["lan", "lan", "cloud"]
    assert [profile.args.poll for profile in profiles] == [5, 10, 20]
    assert all(app.start_hidden and app.fleet_managed for app in apps)
    assert all(profile.args.cloud_token == "private-token" for profile in profiles)
    assert options["language"] == "ru"
    assert apps[0].Gtk.called


def test_demo_uses_isolated_defaults_without_loading_saved_printer_settings(monkeypatch):
    import gtk_demo

    monkeypatch.setattr(sys, "argv", ["kobra-osd", "--demo"])
    monkeypatch.setattr(cli, "load_settings", lambda: (_ for _ in ()).throw(AssertionError("settings loaded")))
    monkeypatch.setattr(
        cli,
        "load_saved_printer_profiles",
        lambda: (_ for _ in ()).throw(AssertionError("printer profiles loaded")),
    )
    captured = []
    monkeypatch.setattr(gtk_demo, "run_demo", captured.append)

    cli.main()

    assert len(captured) == 1
    assert captured[0].demo is True
    assert captured[0].mode == "lan"
    assert captured[0].ip == ""
