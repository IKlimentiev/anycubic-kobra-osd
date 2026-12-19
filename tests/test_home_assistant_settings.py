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


def test_energy_settings_validate_read_only_endpoint_and_currency_pair():
    settings = {
        "ha_energy_enabled": True,
        "ha_energy_url": "http://homeassistant.local:8123/",
        "ha_energy_entity_id": "sensor.printer_energy_total",
        "ha_energy_token": "secret-token",
        "ha_energy_rate": "0,325",
        "ha_energy_currency": "rub",
    }
    assert normalize_settings(settings, strict=True) == {
        "ha_energy_enabled": True,
        "ha_energy_url": "http://homeassistant.local:8123",
        "ha_energy_entity_id": "sensor.printer_energy_total",
        "ha_energy_token": "secret-token",
        "ha_energy_rate": "0.325",
        "ha_energy_currency": "RUB",
    }
    with pytest.raises(ValueError, match="URL, sensor ID, and access token"):
        normalize_settings({"ha_energy_enabled": True}, strict=True)
    with pytest.raises(ValueError, match="currency code is required"):
        normalize_settings({"ha_energy_rate": "0.4"}, strict=True)


@pytest.mark.parametrize(
    "key,value",
    [
        ("ha_energy_url", "https://user:password@ha.local"),
        ("ha_energy_url", "https://ha.local/api?token=secret"),
        ("ha_energy_entity_id", "switch.printer"),
        ("ha_energy_currency", "USDX"),
        ("ha_energy_rate", "-0.1"),
    ],
)
def test_energy_settings_reject_credentials_query_non_sensor_and_invalid_tariffs(key, value):
    with pytest.raises(ValueError):
        coerce_setting(key, value)


def test_energy_token_is_secret_service_only_and_loaded_before_validation(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    stored: dict[str, str] = {}
    monkeypatch.setattr(config, "config_path", lambda: path)
    monkeypatch.setattr(
        config, "_save_secret", lambda service, secret: stored.__setitem__(service, secret or "") or True
    )
    monkeypatch.setattr(config, "_load_secret", lambda service: stored.get(service) or None)

    save_settings(
        {
            "ha_energy_enabled": True,
            "ha_energy_url": "https://ha.example.test",
            "ha_energy_entity_id": "sensor.printer_energy_total",
            "ha_energy_token": " private-energy-token ",
            "ha_energy_rate": "0.42",
            "ha_energy_currency": "EUR",
        }
    )

    saved = path.read_text(encoding="utf-8")
    assert "private-energy-token" not in saved
    assert "ha_energy_token" not in json.loads(saved)
    assert stored[config.HA_ENERGY_SECRET_SERVICE] == "private-energy-token"
    loaded = load_settings()
    assert loaded["ha_energy_enabled"] is True
    assert loaded["ha_energy_token"] == "private-energy-token"


def test_energy_token_in_hand_edited_json_is_never_used(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    path.write_text(
        json.dumps(
            {
                "version": 1,
                "ha_energy_enabled": True,
                "ha_energy_url": "https://ha.example.test",
                "ha_energy_entity_id": "sensor.printer_energy_total",
                "ha_energy_token": "file-secret",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "config_path", lambda: path)
    monkeypatch.setattr(config, "_load_secret", lambda _service: None)

    loaded = load_settings()
    assert loaded["ha_energy_enabled"] is False
    assert "ha_energy_token" not in loaded
