from __future__ import annotations

import json
from types import SimpleNamespace

from home_assistant_mqtt import (
    DISCOVERY_PREFIX,
    HomeAssistantMqttPublisher,
    discovery_messages,
    normalized_state,
    paho_available,
    stable_device_id,
)


class FakeClient:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.published: list[tuple[str, str, int, bool]] = []
        self.will = None
        self.credentials = None
        self.tls = False
        self.connected_to = None
        self.started = False
        self.disconnected = False
        self.stopped = False

    def will_set(self, topic, payload, *, qos, retain):
        self.will = (topic, payload, qos, retain)

    def reconnect_delay_set(self, **kwargs):
        self.reconnect_delay = kwargs

    def username_pw_set(self, username, password):
        self.credentials = (username, password)

    def tls_set(self, **kwargs):
        self.tls = kwargs

    def connect_async(self, host, port, *, keepalive):
        self.connected_to = (host, port, keepalive)

    def loop_start(self):
        self.started = True

    def loop_stop(self):
        self.stopped = True

    def disconnect(self):
        self.disconnected = True

    def publish(self, topic, payload, *, qos, retain):
        self.published.append((topic, str(payload), qos, retain))

    def connect_callback(self, reason_code=0):
        self.on_connect(self, None, None, reason_code, None)


def _publisher(**overrides):
    client = FakeClient()
    args = {
        "host": "ha-broker.local",
        "port": 1883,
        "device_id": stable_device_id("lan:192.0.2.17"),
        "client_factory": lambda **kwargs: client,
    }
    args.update(overrides)
    return HomeAssistantMqttPublisher(**args), client


def _snapshot(**overrides):
    values = {
        "connected": True,
        "status": "Печать",
        "phase": "printing",
        "progress": 37.5,
        "nozzle": "214°C",
        "nozzle_target": "220°C",
        "bed": "61.2°C",
        "bed_target": "60°C",
        "job": "private-job-name.gcode",
        "ip": "192.0.2.17",
        "raw_status": "private raw printer payload",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_stable_device_id_is_opaque_and_repeatable():
    first = stable_device_id("lan:192.0.2.17")
    assert first == stable_device_id("lan:192.0.2.17")
    assert first != stable_device_id("lan:192.0.2.18")
    assert "192.0.2.17" not in first


def test_discovery_uses_unique_ids_availability_and_no_command_topics():
    device_id = stable_device_id("cloud:42")
    messages = discovery_messages(device_id)
    assert len(messages) == 6
    assert all(topic.startswith(f"{DISCOVERY_PREFIX}/sensor/") and topic.endswith("/config") for topic, _ in messages)
    payloads = [json.loads(payload) for _, payload in messages]
    assert len({payload["unique_id"] for payload in payloads}) == 6
    assert all(payload["availability_topic"].endswith("/availability") for payload in payloads)
    assert all("command_topic" not in payload and "subscribe_topic" not in payload for payload in payloads)
    assert {payload["device"]["identifiers"][0] for payload in payloads} == {device_id}


def test_normalized_state_only_contains_allowlisted_bounded_values():
    values = normalized_state(_snapshot(progress=float("inf"), nozzle="401°C", bed="-1°C", job="secret-project"))
    assert values == {
        "status": "printing",
        "progress": None,
        "nozzle": "401",
        "nozzle_target": "220",
        "bed": None,
        "bed_target": "60",
    }


def test_connect_publishes_retained_discovery_and_fresh_state_without_private_fields():
    publisher, client = _publisher(username="ha-user", password="ha-secret", tls=True)
    publisher.publish_snapshot(_snapshot())
    client.connect_callback()

    assert client.connected_to == ("ha-broker.local", 1883, 30)
    assert client.credentials == ("ha-user", "ha-secret")
    assert client.tls["cert_reqs"] is not None
    assert client.will == (publisher.availability_topic, "offline", 1, True)
    assert all(retain and qos == 1 for _, _, qos, retain in client.published)
    assert sum(topic.endswith("/config") for topic, *_ in client.published) == 6
    states = {topic.rsplit("/", 1)[-1]: payload for topic, payload, *_ in client.published}
    assert states["status"] == "printing"
    assert states["progress"] == "37.5"
    assert states["nozzle"] == "214"
    assert states["availability"] == "online"
    serialized = "\n".join(payload for _, payload, *_ in client.published)
    assert "private-job-name" not in serialized
    assert "private raw" not in serialized
    assert "192.0.2.17" not in serialized
    assert "ha-secret" not in serialized
    assert not any("/set" in topic or "command" in topic for topic, *_ in client.published)
    publisher.close()


def test_default_client_uses_supported_paho_callback_api_v2(monkeypatch):
    import paho.mqtt.client as mqtt

    client = FakeClient()
    received = {}

    def factory(**kwargs):
        received.update(kwargs)
        return client

    monkeypatch.setattr(mqtt, "Client", factory)
    publisher = HomeAssistantMqttPublisher(
        host="ha-broker.local",
        port=1883,
        device_id=stable_device_id("lan:192.0.2.19"),
    )

    assert received["callback_api_version"] == mqtt.CallbackAPIVersion.VERSION2
    assert len(received["client_id"]) <= 23
    publisher.close()


def test_unsupported_paho_callback_api_is_treated_as_unavailable(monkeypatch):
    import paho.mqtt.client as mqtt

    monkeypatch.setattr(mqtt, "CallbackAPIVersion", None)

    assert paho_available() is False


def test_reconnect_republishes_discovery_and_latest_state():
    publisher, client = _publisher()
    publisher.publish_snapshot(_snapshot())
    client.connect_callback()
    initial_configs = sum(topic.endswith("/config") for topic, *_ in client.published)
    initial_count = len(client.published)

    client.connect_callback()

    assert sum(topic.endswith("/config") for topic, *_ in client.published) == initial_configs * 2
    assert len(client.published) > initial_count
    assert client.published[-1][0] == publisher.availability_topic
    assert client.published[-1][1] == "online"
    publisher.close()


def test_stale_snapshot_and_clean_shutdown_mark_device_unavailable():
    publisher, client = _publisher()
    publisher.publish_snapshot(_snapshot())
    client.connect_callback()
    publisher.set_fresh(False)
    assert client.published[-1][:2] == (publisher.availability_topic, "offline")

    publisher.close()
    assert client.published[-1][:2] == (publisher.availability_topic, "offline")
    assert client.disconnected and client.stopped


def test_disabling_publisher_clears_retained_discovery_and_availability():
    publisher, client = _publisher()
    client.connect_callback()
    publisher.close(remove_discovery=True)

    cleared = [(topic, payload) for topic, payload, *_ in client.published if payload == ""]
    assert len(cleared) == 7
    assert sum(topic.endswith("/config") for topic, _ in cleared) == 6
    assert (publisher.availability_topic, "") in cleared
