from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from queue import Queue
from types import SimpleNamespace

import pytest

from home_assistant_energy import (
    EnergyReading,
    HomeAssistantEnergyConfig,
    HomeAssistantEnergyMonitor,
    _NoRedirect,
    calculate_energy_result,
    config_from_values,
    fetch_energy_state,
    parse_energy_state,
)


def _config(**overrides):
    values = {
        "base_url": "https://ha.example.test",
        "entity_id": "sensor.printer_energy_total",
        "token": "very-private-token",
        "rate": "0.42",
        "currency": "EUR",
    }
    values.update(overrides)
    return HomeAssistantEnergyConfig(**values)


def _state(value, **attributes):
    normalized = {"unit_of_measurement": "kWh", "state_class": "total_increasing"}
    normalized.update(attributes)
    return {
        "entity_id": "sensor.printer_energy_total",
        "state": value,
        "attributes": normalized,
        "last_reported": datetime.now(UTC).isoformat(),
        "last_updated": datetime.now(UTC).isoformat(),
    }


def test_state_parser_accepts_only_named_cumulative_kwh_values():
    reading = parse_energy_state(_state("124.375"), expected_entity_id="sensor.printer_energy_total")
    assert reading.value_kwh == Decimal("124.375")
    assert reading.reset_marker == ""
    assert reading.reported_at is not None

    with pytest.raises(ValueError):
        parse_energy_state(_state("124", unit_of_measurement="MWh"), expected_entity_id="sensor.printer_energy_total")
    with pytest.raises(ValueError):
        parse_energy_state(_state("124", state_class="measurement"), expected_entity_id="sensor.printer_energy_total")
    with pytest.raises(ValueError):
        parse_energy_state(_state("unknown"), expected_entity_id="sensor.printer_energy_total")
    with pytest.raises(ValueError):
        parse_energy_state(_state("1"), expected_entity_id="sensor.other_meter")
    now = datetime.now(UTC)
    stale = _state("124")
    stale["last_reported"] = (now - timedelta(seconds=121)).isoformat()
    with pytest.raises(ValueError, match="stale"):
        parse_energy_state(stale, expected_entity_id="sensor.printer_energy_total", now=now)


def test_energy_delta_requires_two_monotonic_same_entity_observations_and_stable_tariff():
    start = _config()
    start_reading = EnergyReading(Decimal("120.100"), "2026-12-01T00:00:00+00:00")
    end_reading = EnergyReading(Decimal("120.600"), "2026-12-01T00:00:00+00:00")
    result = calculate_energy_result("session", "record", start, start_reading, start, end_reading)
    assert (result.energy_kwh, result.energy_cost, result.energy_currency) == ("0.5", "0.21", "EUR")

    changed_currency = calculate_energy_result(
        "session", "record", start, start_reading, _config(currency="RUB"), end_reading
    )
    assert changed_currency.energy_kwh == "0.5"
    assert changed_currency.energy_cost == changed_currency.energy_currency == ""
    reset = calculate_energy_result(
        "session",
        "record",
        start,
        start_reading,
        start,
        EnergyReading(Decimal("120.7"), "2026-12-02T00:00:00+00:00"),
    )
    decreased = calculate_energy_result(
        "session", "record", start, start_reading, start, EnergyReading(Decimal("119"), start_reading.reset_marker)
    )
    missing = calculate_energy_result("session", "record", start, None, start, end_reading)
    assert reset.energy_kwh == ""
    assert decreased.energy_kwh == ""
    assert missing.energy_kwh == ""


def test_energy_read_uses_one_bounded_get_with_bearer_header_and_no_redirects(monkeypatch):
    requests = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, limit):
            assert limit > 100
            return json.dumps(_state("10.25")).encode()

    class Opener:
        def open(self, request, *, timeout):
            requests.append((request, timeout))
            return Response()

    monkeypatch.setattr("home_assistant_energy.build_opener", lambda handler: (requests.append(handler) or Opener()))
    reading = fetch_energy_state(_config())
    request, timeout = requests[1]
    assert reading.value_kwh == Decimal("10.25")
    assert request.get_method() == "GET"
    assert request.full_url == "https://ha.example.test/api/states/sensor.printer_energy_total"
    assert request.get_header("Authorization") == "Bearer very-private-token"
    assert timeout == 5
    assert requests[0].__class__ is _NoRedirect


def test_async_monitor_emits_a_session_bound_result_without_blocking_callers():
    values = iter(
        (
            EnergyReading(Decimal("25"), ""),
            EnergyReading(Decimal("27"), ""),
        )
    )
    results: Queue = Queue()
    monitor = HomeAssistantEnergyMonitor(results, reader=lambda _config: next(values))
    try:
        monitor.begin("session", _config())
        monitor.finish("session", "record", _config())
        result = results.get(timeout=2)
    finally:
        monitor.close()
    assert result.session_id == "session"
    assert result.record_id == "record"
    assert result.energy_kwh == "2"
    assert result.energy_cost == "0.84"


def test_energy_config_hides_token_from_repr_and_requires_opt_in():
    values = SimpleNamespace(
        ha_energy_enabled=True,
        ha_energy_url="https://ha.example.test",
        ha_energy_entity_id="sensor.printer_energy_total",
        ha_energy_token="private-token",
        ha_energy_rate="0.5",
        ha_energy_currency="RUB",
    )
    config = config_from_values(values)
    assert config is not None
    assert "private-token" not in repr(config)
    values.ha_energy_enabled = False
    assert config_from_values(values) is None
