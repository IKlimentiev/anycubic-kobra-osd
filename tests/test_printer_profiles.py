"""Per-printer profile construction keeps mutable config isolated."""

from __future__ import annotations

from dataclasses import asdict
import json
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from config import AppConfig
from printer_profiles import (
    build_runtime_profiles,
    load_saved_printer_profiles,
    save_named_printer_profile,
    save_saved_printer_profiles,
)
from print_history import printer_history_path
from spool_catalog import add_spool, assign_spool, spool_assignment_snapshot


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


def test_saved_profiles_keep_credentials_out_of_atomic_private_store(tmp_path):
    path = tmp_path / "config" / "printer-profiles.json"
    settings = asdict(AppConfig(mode="lan", ip="192.0.2.10", cloud_token="must-not-be-saved"))
    settings.pop("cloud_token")
    settings = {key: value for key, value in settings.items() if not key.startswith(("ha_mqtt_", "ha_energy_"))}
    profiles = save_named_printer_profile((), "Workshop", settings)

    save_saved_printer_profiles(profiles, path)
    persisted = path.read_text(encoding="utf-8")
    loaded = load_saved_printer_profiles(path)

    assert loaded == profiles
    assert "must-not-be-saved" not in persisted
    assert "cloud_token" not in json.loads(persisted)["profiles"][0]["settings"]
    assert not any(key.startswith("ha_mqtt_") for key in json.loads(persisted)["profiles"][0]["settings"])
    assert not any(key.startswith("ha_energy_") for key in json.loads(persisted)["profiles"][0]["settings"])
    assert os.stat(path).st_mode & 0o777 == 0o600
    assert os.stat(path.parent).st_mode & 0o777 == 0o700


def test_saved_profile_drops_credentials_embedded_in_camera_url():
    settings = {"mode": "lan", "ip": "192.0.2.10", "camera_url": "https://camera.test/live?token=secret"}

    (profile,) = save_named_printer_profile((), "Camera", settings)

    assert profile.settings["camera_url"] == ""


def test_saving_same_connection_updates_name_without_changing_explicit_id():
    settings = asdict(AppConfig(mode="cloud", cloud_printer_id=42, cloud_printer_name="Workshop"))
    settings.pop("cloud_token")
    settings = {key: value for key, value in settings.items() if not key.startswith(("ha_mqtt_", "ha_energy_"))}
    first = save_named_printer_profile((), "Main printer", settings)
    updated = save_named_printer_profile(first, "Workshop", settings)

    assert len(updated) == 1
    assert updated[0].profile_id == first[0].profile_id
    assert updated[0].name == "Workshop"


def test_saved_profiles_reject_secret_fields_and_cloud_without_explicit_printer_id():
    with pytest.raises(ValueError, match="private profile settings"):
        save_named_printer_profile((), "Secret", {"mode": "lan", "ip": "192.0.2.10", "cloud_token": "secret"})
    with pytest.raises(ValueError, match="explicit printer ID"):
        save_named_printer_profile((), "Cloud", {"mode": "cloud"})
    with pytest.raises(ValueError, match="private profile settings"):
        save_named_printer_profile((), "MQTT secret", {"mode": "lan", "ip": "192.0.2.10", "ha_mqtt_password": "secret"})
    with pytest.raises(ValueError, match="private profile settings"):
        save_named_printer_profile(
            (), "Energy secret", {"mode": "lan", "ip": "192.0.2.10", "ha_energy_token": "secret"}
        )


def test_runtime_profiles_overlay_saved_lan_and_cloud_settings_independently():
    lan = save_named_printer_profile((), "LAN printer", {"mode": "lan", "ip": "192.0.2.10", "poll": 5})[0]
    cloud = save_named_printer_profile(
        (lan,),
        "Cloud printer",
        {"mode": "cloud", "cloud_printer_id": 42, "cloud_printer_name": "Workshop", "poll": 20},
    )[1]
    args = SimpleNamespace(mode="lan", ip="192.0.2.10", cloud_token="shared-secret", geometry="520x470+20+20")

    runtimes = build_runtime_profiles(args, saved_profiles=(lan, cloud))

    assert [profile.profile_id for profile in runtimes] == [lan.profile_id, cloud.profile_id]
    assert [profile.args.mode for profile in runtimes] == ["lan", "cloud"]
    assert [profile.args.poll for profile in runtimes] == [5, 20]
    assert [profile.args.cloud_token for profile in runtimes] == ["shared-secret", "shared-secret"]
    assert runtimes[0].args is not runtimes[1].args
    assert runtimes[0].args.fleet_primary
    assert not runtimes[1].args.fleet_primary
    assert runtimes[0].history_path is None
    assert runtimes[1].history_path == printer_history_path("cloud:42")


def test_saved_profile_matching_current_device_keeps_default_history_when_not_first():
    cloud = save_named_printer_profile(
        (),
        "Cloud printer",
        {"mode": "cloud", "cloud_printer_id": 42, "cloud_printer_name": "Workshop"},
    )[0]
    lan = save_named_printer_profile((cloud,), "LAN printer", {"mode": "lan", "ip": "192.0.2.10"})[1]
    args = SimpleNamespace(mode="lan", ip="192.0.2.10", cloud_token="shared-secret", geometry="520x470+20+20")

    runtimes = build_runtime_profiles(args, saved_profiles=(cloud, lan))

    assert runtimes[1].profile_id == lan.profile_id
    assert runtimes[1].history_path is None


def test_spool_assignments_are_scoped_to_lan_and_cloud_profile_identities(tmp_path):
    path = tmp_path / "spool-ledger.sqlite3"
    lan_spool = add_spool("PLA", "black", remaining_grams=500, path=path)
    cloud_spool = add_spool("PETG", "gray", remaining_grams=700, path=path)

    with patch("spool_catalog.set_spool_baseline"):
        assign_spool(lan_spool["id"], 1, 1, (), printer_key="192.0.2.10", path=path)
        assign_spool(cloud_spool["id"], 1, 1, (), printer_key="cloud:42", path=path)

    assert spool_assignment_snapshot(printer_key="192.0.2.10", path=path)["ace:1:1"][0] == lan_spool["id"]
    assert spool_assignment_snapshot(printer_key="cloud:42", path=path)["ace:1:1"][0] == cloud_spool["id"]
