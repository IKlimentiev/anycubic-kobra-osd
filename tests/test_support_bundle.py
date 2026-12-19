from __future__ import annotations

from support_bundle import support_manifest


def test_support_manifest_reports_mqtt_feature_without_broker_details():
    manifest = support_manifest(
        {
            "ha_mqtt_enabled": True,
            "ha_mqtt_host": "private-broker.local",
            "ha_mqtt_port": 8883,
            "ha_mqtt_username": "private-user",
            "ha_mqtt_password": "private-password",
            "ha_energy_enabled": True,
            "ha_energy_url": "private-ha.local",
            "ha_energy_entity_id": "sensor.private_meter",
            "ha_energy_token": "private-energy-token",
        }
    )

    assert manifest["settings"] == {"ha_mqtt_enabled": True, "ha_energy_enabled": True}
    assert manifest["packages"]["paho-mqtt"]
    assert manifest["privacy"]["contains_connection_addresses"] is False
    assert manifest["privacy"]["contains_tokens"] is False
