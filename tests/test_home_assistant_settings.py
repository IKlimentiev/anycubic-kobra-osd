from __future__ import annotations

import json

import pytest

import config
from config import coerce_setting, load_settings, normalize_settings, save_settings


@pytest.mark.parametrize("host", ["mqtt.example.test", "192.0.2.8", "::1", "[2001:db8::1]"])
def test_mqtt_host_accepts_hostnames_and_ip_addresses(host):
    assert coerce_setting("ha_mqtt_host", host)


@pytest.mark.parametrize("host", ["mqtt://broker.local", "user@broker", "bad host", "broker:1883", "../broker"])
def test_mqtt_host_rejects_urls_credentials_paths_and_embedded_ports(host):
    with pytest.raises(ValueError):
        coerce_setting("ha_mqtt_host", host)


def test_enabled_mqtt_requires_host_and_complete_credentials():
    with pytest.raises(ValueError, match="host is required"):
        normalize_settings({"ha_mqtt_enabled": True}, strict=True)
    with pytest.raises(ValueError, match="username is required"):
        normalize_settings(
            {"ha_mqtt_enabled": True, "ha_mqtt_host": "broker.local", "ha_mqtt_password": "secret"}, strict=True
        )
    assert normalize_settings({"ha_mqtt_enabled": True})["ha_mqtt_enabled"] is False


def test_mqtt_password_is_saved_only_to_secret_service(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    stored: dict[str, str] = {}
    monkeypatch.setattr(config, "config_path", lambda: path)
    monkeypatch.setattr(
        config, "_save_secret", lambda service, secret: stored.__setitem__(service, secret or "") or True
    )
    monkeypatch.setattr(
        config,
        "_load_secret",
        lambda service: stored.get(service) or None,
    )

    save_settings(
        {
            "ha_mqtt_enabled": True,
            "ha_mqtt_host": "broker.local",
            "ha_mqtt_port": 8883,
            "ha_mqtt_username": "osd",
            "ha_mqtt_password": " sensitive-password ",
            "ha_mqtt_tls": True,
        }
    )

    content = path.read_text(encoding="utf-8")
    assert "sensitive-password" not in content
    assert "ha_mqtt_password" not in json.loads(content)
    assert stored[config.HA_MQTT_SECRET_SERVICE] == " sensitive-password "
    assert load_settings()["ha_mqtt_password"] == " sensitive-password "


def test_mqtt_password_in_hand_edited_settings_file_is_ignored(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps({"version": 1, "ha_mqtt_host": "broker.local", "ha_mqtt_password": "file-secret"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "config_path", lambda: path)
    monkeypatch.setattr(config, "_load_secret", lambda _service: None)

    assert "ha_mqtt_password" not in load_settings()
