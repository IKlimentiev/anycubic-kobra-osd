"""Read-only MQTT discovery publisher for normalized Anycubic telemetry."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import re
import ssl
import threading
from collections.abc import Callable
from typing import Any

from domain import progress_value


LOGGER = logging.getLogger(__name__)
DISCOVERY_PREFIX = "homeassistant"
STATE_PREFIX = "kobra_osd"
AVAILABLE_PAYLOAD = "online"
UNAVAILABLE_PAYLOAD = "offline"

_SENSORS: dict[str, dict[str, str]] = {
    "status": {"name": "Print status", "icon": "mdi:printer-3d"},
    "progress": {
        "name": "Print progress",
        "icon": "mdi:progress-clock",
        "unit_of_measurement": "%",
        "state_class": "measurement",
    },
    "nozzle": {
        "name": "Nozzle temperature",
        "icon": "mdi:printer-3d-nozzle-heat",
        "device_class": "temperature",
        "unit_of_measurement": "°C",
        "state_class": "measurement",
    },
    "nozzle_target": {
        "name": "Nozzle target temperature",
        "icon": "mdi:printer-3d-nozzle-heat",
        "device_class": "temperature",
        "unit_of_measurement": "°C",
        "state_class": "measurement",
    },
    "bed": {
        "name": "Bed temperature",
        "icon": "mdi:radiator",
        "device_class": "temperature",
        "unit_of_measurement": "°C",
        "state_class": "measurement",
    },
    "bed_target": {
        "name": "Bed target temperature",
        "icon": "mdi:radiator",
        "device_class": "temperature",
        "unit_of_measurement": "°C",
        "state_class": "measurement",
    },
}
_NUMBER_PREFIX = re.compile(r"^\s*(-?(?:\d+(?:\.\d*)?|\.\d+))")
_PHASES = {
    "printing": "printing",
    "paused": "paused",
    "finished": "completed",
    "cancelled": "cancelled",
    "failed": "failed",
    "downloading": "preparing",
    "checking": "preparing",
    "preheating": "preparing",
    "slicing": "preparing",
    "bed_leveling": "preparing",
    "flow_calibration": "preparing",
    "preparing": "preparing",
    "heating": "preparing",
    "homing": "preparing",
    "calibrating": "preparing",
    "feeding": "preparing",
    "unfeeding": "preparing",
    "nozzle_purging": "preparing",
    "drying": "preparing",
}
_STATUS_WORDS = {
    "Печать": "printing",
    "Пауза": "paused",
    "Завершено": "completed",
    "Отменено": "cancelled",
    "Ошибка": "failed",
    "Занят": "preparing",
    "Готов": "idle",
    "Офлайн": "offline",
    "Printing": "printing",
    "Paused": "paused",
    "Completed": "completed",
    "Cancelled": "cancelled",
    "Error": "failed",
    "Busy": "preparing",
    "Ready": "idle",
    "Offline": "offline",
}


def stable_device_id(identity: str) -> str:
    """Return a stable opaque ID without publishing the printer address."""
    digest = hashlib.sha256(str(identity or "unknown").encode("utf-8", errors="replace")).hexdigest()[:20]
    # Keep MQTT 3.1.1 client IDs within the widely supported 23-character limit.
    return f"ko_{digest}"


def _number(value: Any, *, maximum: float) -> str | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, str):
        match = _NUMBER_PREFIX.match(value)
        if match is None:
            return None
        value = match.group(1)
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or not 0 <= number <= maximum:
        return None
    return str(int(number)) if number.is_integer() else f"{number:.2f}".rstrip("0").rstrip(".")


def normalized_state(snapshot: Any) -> dict[str, str | None]:
    """Extract the deliberately small, normalized set sent to the broker."""
    phase = str(getattr(snapshot, "phase", "") or "").strip().lower()
    status_text = str(getattr(snapshot, "status", "") or "").strip()
    status = _PHASES.get(phase) or _STATUS_WORDS.get(status_text) or "unknown"
    raw_progress = getattr(snapshot, "progress", None)
    try:
        finite_progress = (
            math.isfinite(float(raw_progress))
            if raw_progress is not None and not isinstance(raw_progress, bool)
            else False
        )
    except (TypeError, ValueError, OverflowError):
        finite_progress = False
    progress = progress_value(raw_progress) if finite_progress else None
    return {
        "status": status,
        "progress": _number(progress, maximum=100),
        "nozzle": _number(getattr(snapshot, "nozzle", None), maximum=500),
        "nozzle_target": _number(getattr(snapshot, "nozzle_target", None), maximum=500),
        "bed": _number(getattr(snapshot, "bed", None), maximum=500),
        "bed_target": _number(getattr(snapshot, "bed_target", None), maximum=500),
    }


def discovery_messages(device_id: str) -> tuple[tuple[str, str], ...]:
    """Build retained HA sensor configs; no command or subscription topics exist."""
    availability_topic = f"{STATE_PREFIX}/{device_id}/availability"
    device = {
        "identifiers": [device_id],
        "name": "Anycubic printer",
        "manufacturer": "Anycubic",
        "model": "3D printer monitor",
    }
    messages = []
    for key, metadata in _SENSORS.items():
        config: dict[str, Any] = {
            "name": metadata["name"],
            "unique_id": f"{device_id}_{key}",
            "state_topic": f"{STATE_PREFIX}/{device_id}/{key}",
            "availability_topic": availability_topic,
            "payload_available": AVAILABLE_PAYLOAD,
            "payload_not_available": UNAVAILABLE_PAYLOAD,
            "device": device,
        }
        config.update({field: value for field, value in metadata.items() if field != "name"})
        topic = f"{DISCOVERY_PREFIX}/sensor/{device_id}/{key}/config"
        messages.append((topic, json.dumps(config, ensure_ascii=False, separators=(",", ":"))))
    return tuple(messages)


def paho_available() -> bool:
    """Check the supported Paho callback API without importing it at app startup."""
    try:
        import paho.mqtt.client as mqtt
    except ImportError:
        return False
    return bool(getattr(getattr(mqtt, "CallbackAPIVersion", None), "VERSION2", None))


class HomeAssistantMqttPublisher:
    """Publish retained Home Assistant discovery and read-only state snapshots."""

    def __init__(
        self,
        *,
        host: str,
        port: int,
        username: str = "",
        password: str = "",
        tls: bool = False,
        device_id: str,
        client_factory: Callable[..., Any] | None = None,
    ) -> None:
        self.device_id = device_id
        self.availability_topic = f"{STATE_PREFIX}/{device_id}/availability"
        self._lock = threading.RLock()
        self._client: Any = None
        self._connected = False
        self._fresh = False
        self._latest_state: dict[str, str | None] | None = None
        self._closed = False

        if client_factory is None:
            import paho.mqtt.client as mqtt

            def paho_client_factory(**kwargs: Any) -> Any:
                return mqtt.Client(**kwargs)

            client_factory = paho_client_factory
            callback_api_version = mqtt.CallbackAPIVersion.VERSION2
        else:
            # Injected clients keep tests independent from optional runtime imports.
            callback_api_version = None

        client_kwargs: dict[str, Any] = {
            "client_id": device_id,
        }
        if callback_api_version is not None:
            client_kwargs["callback_api_version"] = callback_api_version
        client = client_factory(**client_kwargs)
        self._client = client
        client.on_connect = self._on_connect
        client.on_disconnect = self._on_disconnect
        client.will_set(self.availability_topic, UNAVAILABLE_PAYLOAD, qos=1, retain=True)
        client.reconnect_delay_set(min_delay=1, max_delay=60)
        if username or password:
            client.username_pw_set(username or None, password or None)
        if tls:
            client.tls_set(cert_reqs=ssl.CERT_REQUIRED)
        client.connect_async(host, int(port), keepalive=30)
        client.loop_start()

    def publish_snapshot(self, snapshot: Any) -> None:
        """Cache and publish the normalized values from a fresh printer snapshot."""
        state = normalized_state(snapshot)
        with self._lock:
            if self._closed:
                return
            self._latest_state = state
            self._fresh = True
            if self._connected:
                self._publish_state_locked()

    def set_fresh(self, fresh: bool) -> None:
        """Mark telemetry stale/available without repeatedly sending the same state."""
        with self._lock:
            if self._closed:
                return
            new_fresh = bool(fresh and self._latest_state is not None)
            if new_fresh == self._fresh:
                return
            self._fresh = new_fresh
            if self._connected:
                if new_fresh:
                    self._publish_state_locked()
                else:
                    self._publish_availability_locked(UNAVAILABLE_PAYLOAD)

    def close(self, *, remove_discovery: bool = False) -> None:
        """Stop the network thread; optionally remove this device's HA entities."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            client = self._client
            if self._connected:
                self._publish_availability_locked(UNAVAILABLE_PAYLOAD)
                if remove_discovery:
                    for topic, _payload in discovery_messages(self.device_id):
                        self._safe_publish_locked(topic, "", retain=True)
                    self._safe_publish_locked(self.availability_topic, "", retain=True)
        if client is not None:
            try:
                client.disconnect()
            except Exception as exc:  # an unavailable broker must not prevent app shutdown
                LOGGER.debug("Home Assistant MQTT disconnect failed (%s)", type(exc).__name__)
            try:
                client.loop_stop()
            except Exception as exc:
                LOGGER.debug("Home Assistant MQTT loop stop failed (%s)", type(exc).__name__)

    def _on_connect(self, _client: Any, _userdata: Any, _flags: Any, reason_code: Any, _properties: Any) -> None:
        failure = getattr(reason_code, "is_failure", None)
        if failure is None:
            try:
                failure = int(reason_code) != 0
            except (TypeError, ValueError):
                failure = False
        with self._lock:
            if self._closed:
                return
            if failure:
                self._connected = False
                return
            self._connected = True
            # Retained configs are re-offered after every broker restart/reconnect.
            self._publish_availability_locked(UNAVAILABLE_PAYLOAD)
            for topic, payload in discovery_messages(self.device_id):
                self._safe_publish_locked(topic, payload, retain=True)
            if self._fresh and self._latest_state is not None:
                self._publish_state_locked()

    def _on_disconnect(
        self, _client: Any, _userdata: Any, _disconnect_flags: Any, _reason_code: Any, _properties: Any
    ) -> None:
        with self._lock:
            self._connected = False

    def _publish_state_locked(self) -> None:
        if self._latest_state is None:
            return
        for key, value in self._latest_state.items():
            topic = f"{STATE_PREFIX}/{self.device_id}/{key}"
            self._safe_publish_locked(topic, value or "", retain=True)
        self._publish_availability_locked(AVAILABLE_PAYLOAD)

    def _publish_availability_locked(self, payload: str) -> None:
        self._safe_publish_locked(self.availability_topic, payload, retain=True)

    def _safe_publish_locked(self, topic: str, payload: str, *, retain: bool) -> None:
        try:
            self._client.publish(topic, payload, qos=1, retain=retain)
        except Exception as exc:  # publication errors are isolated from the GTK loop
            LOGGER.debug("Home Assistant MQTT publish failed (%s)", type(exc).__name__)
