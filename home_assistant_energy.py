"""Read-only, session-bound Home Assistant energy measurements."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
import logging
from queue import Queue
import re
import threading
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import HTTPRedirectHandler, Request, build_opener

LOGGER = logging.getLogger(__name__)
HTTP_TIMEOUT_SECONDS = 5
MAX_RESPONSE_BYTES = 64 * 1024
MAX_SENSOR_REPORT_AGE_SECONDS = 120
MAX_SENSOR_CLOCK_SKEW_SECONDS = 30
ENTITY_ID_PATTERN = re.compile(r"sensor\.[a-z0-9_]+\Z", re.ASCII)


@dataclass(frozen=True)
class HomeAssistantEnergyConfig:
    base_url: str
    entity_id: str
    token: str = field(repr=False)
    rate: str = ""
    currency: str = ""


@dataclass(frozen=True)
class EnergyReading:
    value_kwh: Decimal
    reset_marker: str
    reported_at: datetime | None = None


@dataclass(frozen=True)
class EnergyResult:
    session_id: str
    record_id: str
    energy_kwh: str = ""
    energy_cost: str = ""
    energy_currency: str = ""


def config_from_values(values: Any) -> HomeAssistantEnergyConfig | None:
    """Return an enabled endpoint snapshot without exposing its token in reprs."""
    if not bool(getattr(values, "ha_energy_enabled", False)):
        return None
    base_url = str(getattr(values, "ha_energy_url", "") or "").rstrip("/")
    entity_id = str(getattr(values, "ha_energy_entity_id", "") or "")
    token = str(getattr(values, "ha_energy_token", "") or "")
    if not base_url or not entity_id or not token:
        return None
    return HomeAssistantEnergyConfig(
        base_url=base_url,
        entity_id=entity_id,
        token=token,
        rate=str(getattr(values, "ha_energy_rate", "") or ""),
        currency=str(getattr(values, "ha_energy_currency", "") or ""),
    )


def parse_energy_state(payload: Any, *, expected_entity_id: str, now: datetime | None = None) -> EnergyReading:
    """Accept only one named, cumulative kWh sensor with a finite state."""
    if not isinstance(payload, dict) or payload.get("entity_id") != expected_entity_id:
        raise ValueError("unexpected Home Assistant entity state")
    attributes = payload.get("attributes")
    if not isinstance(attributes, dict):
        raise ValueError("Home Assistant entity has no attributes")
    if str(attributes.get("unit_of_measurement", "")).strip() != "kWh":
        raise ValueError("Home Assistant energy sensor unit must be kWh")
    if str(attributes.get("state_class", "")).strip() != "total_increasing":
        raise ValueError("Home Assistant energy sensor must use total_increasing")
    raw_state = payload.get("state")
    if isinstance(raw_state, bool) or raw_state is None:
        raise ValueError("Home Assistant energy state is not numeric")
    try:
        value = Decimal(str(raw_state).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError("Home Assistant energy state is not numeric") from exc
    if not value.is_finite() or value < 0 or value > Decimal("1000000000000"):
        raise ValueError("Home Assistant energy state is outside the supported range")
    reset_marker = str(attributes.get("last_reset") or "").strip()
    if len(reset_marker) > 80:
        raise ValueError("Home Assistant reset marker is invalid")
    try:
        reported_at = datetime.fromisoformat(str(payload.get("last_reported", "")))
    except ValueError as exc:
        raise ValueError("Home Assistant energy sensor has no report timestamp") from exc
    if reported_at.tzinfo is None:
        raise ValueError("Home Assistant report timestamp must include a timezone")
    observed_at = now or datetime.now(UTC)
    if observed_at.tzinfo is None:
        observed_at = observed_at.replace(tzinfo=UTC)
    age = (observed_at.astimezone(UTC) - reported_at.astimezone(UTC)).total_seconds()
    if age < -MAX_SENSOR_CLOCK_SKEW_SECONDS or age > MAX_SENSOR_REPORT_AGE_SECONDS:
        raise ValueError("Home Assistant energy sensor reading is stale")
    return EnergyReading(value, reset_marker, reported_at.astimezone(UTC))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(
        self, _request: Any, _fp: Any, _code: int, _message: str, _headers: Any, _new_url: str
    ) -> None:
        return None


def fetch_energy_state(config: HomeAssistantEnergyConfig) -> EnergyReading:
    """Perform one bounded GET; never follow redirects carrying a bearer token."""
    if not ENTITY_ID_PATTERN.fullmatch(config.entity_id):
        raise ValueError("invalid Home Assistant sensor entity ID")
    url = f"{config.base_url}/api/states/{quote(config.entity_id, safe='.')}"
    request = Request(
        url,
        headers={"Authorization": f"Bearer {config.token}", "Accept": "application/json"},
        method="GET",
    )
    opener = build_opener(_NoRedirect())
    try:
        with opener.open(request, timeout=HTTP_TIMEOUT_SECONDS) as response:
            if response.status != 200:
                raise ValueError("Home Assistant returned an unexpected status")
            body = response.read(MAX_RESPONSE_BYTES + 1)
    except (HTTPError, URLError, TimeoutError, OSError) as exc:
        LOGGER.debug("Home Assistant energy read failed (%s)", type(exc).__name__)
        raise ValueError("Home Assistant energy state is unavailable") from None
    if len(body) > MAX_RESPONSE_BYTES:
        raise ValueError("Home Assistant energy response is too large")
    try:
        payload = json.loads(body)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("Home Assistant energy response is invalid JSON") from exc
    return parse_energy_state(payload, expected_entity_id=config.entity_id)


def _decimal_text(value: Decimal) -> str:
    return format(value.normalize(), "f")


def calculate_energy_result(
    session_id: str,
    record_id: str,
    start_config: HomeAssistantEnergyConfig | None,
    start_reading: EnergyReading | None,
    end_config: HomeAssistantEnergyConfig | None,
    end_reading: EnergyReading | None,
) -> EnergyResult:
    """Compute only a monotonic same-entity delta; costs require a stable tariff."""
    if (
        start_config is None
        or end_config is None
        or start_reading is None
        or end_reading is None
        or start_config.base_url != end_config.base_url
        or start_config.entity_id != end_config.entity_id
        or (start_reading.reset_marker or end_reading.reset_marker)
        and start_reading.reset_marker != end_reading.reset_marker
        or start_reading.reported_at is not None
        and end_reading.reported_at is not None
        and end_reading.reported_at < start_reading.reported_at
        or end_reading.value_kwh < start_reading.value_kwh
    ):
        return EnergyResult(session_id, record_id)
    delta = end_reading.value_kwh - start_reading.value_kwh
    energy_text = _decimal_text(delta)
    if start_config.rate != end_config.rate or start_config.currency != end_config.currency:
        return EnergyResult(session_id, record_id, energy_text)
    if not start_config.rate or not start_config.currency:
        return EnergyResult(session_id, record_id, energy_text)
    try:
        rate = Decimal(start_config.rate)
    except InvalidOperation:
        return EnergyResult(session_id, record_id, energy_text)
    if not rate.is_finite() or rate < 0 or not re.fullmatch(r"[A-Z]{3}", start_config.currency, re.ASCII):
        return EnergyResult(session_id, record_id, energy_text)
    cost = (delta * rate).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return EnergyResult(session_id, record_id, energy_text, format(cost, ".2f"), start_config.currency)


class HomeAssistantEnergyMonitor:
    """Serialize start/end REST reads away from printer and GTK event threads."""

    def __init__(
        self,
        results: Any,
        *,
        reader: Callable[[HomeAssistantEnergyConfig], EnergyReading] = fetch_energy_state,
    ) -> None:
        self._results = results
        self._reader = reader
        self._commands: Queue[tuple[str, str, str, HomeAssistantEnergyConfig | None] | None] = Queue()
        self._thread = threading.Thread(target=self._run, name="home-assistant-energy", daemon=True)
        self._thread.start()

    def begin(self, session_id: str, config: HomeAssistantEnergyConfig) -> None:
        self._commands.put(("begin", session_id, "", config))

    def finish(self, session_id: str, record_id: str, config: HomeAssistantEnergyConfig | None) -> None:
        self._commands.put(("finish", session_id, record_id, config))

    def cancel(self, session_id: str) -> None:
        self._commands.put(("cancel", session_id, "", None))

    def close(self) -> None:
        self._commands.put(None)
        self._thread.join(timeout=HTTP_TIMEOUT_SECONDS + 1)

    def _run(self) -> None:
        starts: dict[str, tuple[HomeAssistantEnergyConfig, EnergyReading | None]] = {}
        while True:
            command = self._commands.get()
            if command is None:
                return
            action, session_id, record_id, config = command
            if action == "cancel":
                starts.pop(session_id, None)
                continue
            if action == "begin":
                if config is None:
                    continue
                try:
                    reading = self._reader(config)
                except (OSError, ValueError, TimeoutError) as exc:
                    LOGGER.debug("Home Assistant energy start read failed (%s)", type(exc).__name__)
                    reading = None
                starts[session_id] = (config, reading)
                if len(starts) > 4:
                    starts.pop(next(iter(starts)))
                continue
            start = starts.pop(session_id, None)
            end_reading = None
            if config is not None:
                try:
                    end_reading = self._reader(config)
                except (OSError, ValueError, TimeoutError) as exc:
                    LOGGER.debug("Home Assistant energy end read failed (%s)", type(exc).__name__)
            start_config, start_reading = start if start is not None else (None, None)
            result = calculate_energy_result(
                session_id,
                record_id,
                start_config,
                start_reading,
                config,
                end_reading,
            )
            self._results.put(result)
