"""Fleet status is a sanitized projection of independent per-printer OSD state."""

from __future__ import annotations

from types import SimpleNamespace

from gtk_fleet_overview import profile_card_state
from printer_profiles import RuntimePrinterProfile


def test_fleet_card_uses_only_its_profile_and_redacts_connection_secrets():
    args = SimpleNamespace(mode="cloud", cloud_printer_id=42, cloud_token="cloud-secret")
    profile = RuntimePrinterProfile("profile-42", "Cloud workshop", args)
    snapshot = SimpleNamespace(
        status="Печать",
        job="Gear cover",
        progress=64.0,
        connected=True,
        error_message="token cloud-secret failed",
        error_code=None,
    )
    app = SimpleNamespace(
        snapshot=snapshot,
        args=args,
        _last_snapshot_at=98.0,
        _closing=False,
        _snapshot_is_fresh=lambda now: now - 98.0 < 10,
        _display_status=lambda value: f"localized:{value}",
    )

    state = profile_card_state(profile, app, now=100.0)

    assert state["profile_id"] == "profile-42"
    assert state["identity"] == "Cloud · ID 42"
    assert state["status"] == "localized:Печать"
    assert state["job"] == "Gear cover"
    assert state["progress"] == 64
    assert state["age"] == 2
    assert state["fresh"]
    assert "cloud-secret" not in state["error"]
    assert "<redacted>" in state["error"]


def test_fleet_card_preserves_missing_progress_and_marks_stale_data():
    args = SimpleNamespace(mode="lan", ip="192.0.2.10", cloud_token="")
    profile = RuntimePrinterProfile("lan:192.0.2.10", "Workshop", args)
    app = SimpleNamespace(
        snapshot=SimpleNamespace(status="Нет связи", job="—", progress=None, connected=False),
        args=args,
        _last_snapshot_at=70.0,
        _closing=False,
        _snapshot_is_fresh=lambda _now: False,
        _display_status=lambda value: value,
    )

    state = profile_card_state(profile, app, now=100.0)

    assert state["identity"] == "LAN · 192.0.2.10"
    assert state["progress"] is None
    assert state["age"] == 30
    assert not state["fresh"]
