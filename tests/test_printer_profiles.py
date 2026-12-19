"""Per-printer profile construction keeps mutable config isolated."""

from __future__ import annotations

from types import SimpleNamespace

from printer_profiles import build_runtime_profiles
from print_history import printer_history_path


def test_lan_profiles_are_deduplicated_isolated_and_keep_separate_history_paths():
    args = SimpleNamespace(
        mode="lan",
        ip="192.0.2.10",
        geometry="520x470+20+20",
        additional_ip=["192.0.2.11", "192.0.2.11", "192.0.2.12"],
        recent_profiles=["primary"],
        language="ru",
    )
    profiles = build_runtime_profiles(args, tuple(args.additional_ip))

    assert len(profiles) == 3
    assert len({profile.profile_id for profile in profiles}) == 3
    assert [profile.args.ip for profile in profiles] == ["192.0.2.10", "192.0.2.11", "192.0.2.12"]
    assert profiles[0].args is not profiles[1].args
    assert args.geometry == "520x470+20+20"
    assert profiles[0].args.multi_printer
    assert profiles[1].args.geometry == "520x470+560+44"
    assert profiles[2].args.geometry == "520x470+1100+68"
    assert profiles[0].history_path is None
    assert profiles[1].history_path == printer_history_path("192.0.2.11")
    profiles[1].args.language = "en"
    assert profiles[0].args.language == "ru"
    profiles[1].args.recent_profiles.append("secondary")
    assert profiles[0].args.recent_profiles == ["primary"]


def test_cloud_profile_identity_does_not_expose_token():
    args = SimpleNamespace(
        mode="cloud",
        cloud_printer_id=42,
        cloud_printer_name="Workshop printer",
        cloud_token="private-token",
        geometry="520x470+20+20",
    )
    (profile,) = build_runtime_profiles(args)
    assert profile.profile_id == "cloud:42"
    assert profile.name == "Workshop printer"
    assert "private-token" not in profile.profile_id
