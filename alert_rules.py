"""Local, read-only alert rules for confirmed normalized printer state."""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Any


@dataclass(frozen=True)
class AlertPolicy:
    job_events: bool = True
    long_pause: bool = True
    stale_telemetry: bool = True
    temperature_deviation: bool = False
    pause_after_seconds: int = 600
    stale_after_seconds: int = 90
    temperature_delta_c: float = 10.0
    temperature_after_seconds: int = 300
    cooldown_seconds: int = 1800


@dataclass(frozen=True)
class AlertNotice:
    rule: str
    job: str
    source: str = ""
    actual: float | None = None
    target: float | None = None
    threshold: float = 0.0
    duration_seconds: int = 0


@dataclass
class _ConditionState:
    signature: str
    since: float


def _text(snapshot: Any, name: str) -> str:
    value = getattr(snapshot, name, "")
    if not isinstance(value, (str, int, float)):
        return ""
    result = " ".join(str(value).split())
    return "" if result.casefold() in {"", "—", "-", "none", "null", "n/a"} else result


def _finite_measurement(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    text = _text_value(value)
    match = re.fullmatch(r"\s*(-?\d+(?:[.,]\d+)?)\s*(?:°?\s*C)?\s*", text, re.IGNORECASE)
    if match is None:
        return None
    try:
        result = float(match.group(1).replace(",", "."))
    except (ValueError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _text_value(value: Any) -> str:
    return value if isinstance(value, str) else str(value)


def alert_policy(values: Any) -> AlertPolicy:
    """Build a validated policy from AppConfig-like settings or a mapping."""

    def get(name: str, fallback: Any) -> Any:
        return values.get(name, fallback) if isinstance(values, dict) else getattr(values, name, fallback)

    return AlertPolicy(
        job_events=bool(get("notify_job_events", True)),
        long_pause=bool(get("notify_long_pause", True)),
        stale_telemetry=bool(get("notify_stale_telemetry", True)),
        temperature_deviation=bool(get("notify_temperature_deviation", False)),
        pause_after_seconds=int(get("alert_pause_minutes", 10)) * 60,
        stale_after_seconds=int(get("alert_stale_seconds", 90)),
        temperature_delta_c=float(get("alert_temperature_delta_c", 10.0)),
        temperature_after_seconds=int(get("alert_temperature_minutes", 5)) * 60,
        cooldown_seconds=int(get("alert_cooldown_minutes", 30)) * 60,
    )


def preview_alert_rules(policy: AlertPolicy, labels: dict[str, str], *, low_spool_grams: float) -> tuple[str, ...]:
    """Describe enabled rules and thresholds without dispatching a notification."""
    result = []
    if policy.job_events:
        result.append(labels["alert_preview_job_events"])
    if policy.long_pause:
        result.append(labels["alert_preview_long_pause"].format(minutes=policy.pause_after_seconds // 60))
    if policy.stale_telemetry:
        result.append(labels["alert_preview_stale"].format(seconds=policy.stale_after_seconds))
    if policy.temperature_deviation:
        result.append(
            labels["alert_preview_temperature"].format(
                delta=policy.temperature_delta_c,
                minutes=policy.temperature_after_seconds // 60,
            )
        )
    if low_spool_grams > 0:
        result.append(labels["alert_preview_low_spool"].format(grams=low_spool_grams))
    if not result:
        result.append(labels["alert_preview_none"])
    result.append(labels["alert_preview_cooldown"].format(minutes=policy.cooldown_seconds // 60))
    return tuple(result)


class AlertRuleEngine:
    """Track sustained conditions and emit at most one alert per cooldown window."""

    def __init__(self) -> None:
        self._states: dict[str, _ConditionState] = {}
        self._last_fired: dict[str, tuple[str, float]] = {}

    def reset(self) -> None:
        self._states.clear()
        self._last_fired.clear()

    def clear_conditions(self) -> None:
        self._states.clear()

    @staticmethod
    def _signature(snapshot: Any) -> str:
        return _text(snapshot, "task_id") or _text(snapshot, "job") or "printer"

    def _condition(
        self,
        key: str,
        *,
        active: bool,
        signature: str,
        now: float,
        duration_seconds: int,
        cooldown_seconds: int,
    ) -> bool:
        if not active:
            self._states.pop(key, None)
            return False
        state = self._states.get(key)
        if state is None or state.signature != signature:
            state = _ConditionState(signature=signature, since=now)
            self._states[key] = state
        if now - state.since < duration_seconds:
            return False
        last_signature, last_fired = self._last_fired.get(key, ("", float("-inf")))
        if last_signature == signature and now - last_fired < cooldown_seconds:
            return False
        self._last_fired[key] = (signature, now)
        return True

    def evaluate(
        self,
        snapshot: Any,
        *,
        policy: AlertPolicy,
        now: float,
        stale_age_seconds: float | None,
    ) -> tuple[AlertNotice, ...]:
        if snapshot is None or not bool(getattr(snapshot, "connected", False)):
            self.clear_conditions()
            return ()
        job = _text(snapshot, "job") or "—"
        signature = self._signature(snapshot)
        phase = (_text(snapshot, "phase") or _text(snapshot, "raw_phase")).casefold().replace(" ", "_")
        telemetry_fresh = (
            stale_age_seconds is not None
            and math.isfinite(stale_age_seconds)
            and stale_age_seconds < policy.stale_after_seconds
        )
        notices: list[AlertNotice] = []

        if self._condition(
            "pause",
            active=policy.long_pause and phase == "paused" and telemetry_fresh,
            signature=signature,
            now=now,
            duration_seconds=policy.pause_after_seconds,
            cooldown_seconds=policy.cooldown_seconds,
        ):
            notices.append(
                AlertNotice(
                    "long_pause",
                    job,
                    threshold=policy.pause_after_seconds / 60,
                    duration_seconds=policy.pause_after_seconds,
                )
            )

        stale_active = (
            policy.stale_telemetry
            and stale_age_seconds is not None
            and math.isfinite(stale_age_seconds)
            and stale_age_seconds >= policy.stale_after_seconds
        )
        if self._condition(
            "stale",
            active=stale_active,
            signature=signature,
            now=now,
            duration_seconds=0,
            cooldown_seconds=policy.cooldown_seconds,
        ):
            notices.append(
                AlertNotice(
                    "stale_telemetry",
                    job,
                    threshold=policy.stale_after_seconds,
                    duration_seconds=policy.stale_after_seconds,
                )
            )

        active_print = telemetry_fresh and phase == "printing" and bool(_text(snapshot, "job"))
        deviations = []
        for source, actual_name, target_name in (
            ("nozzle", "nozzle", "nozzle_target"),
            ("bed", "bed", "bed_target"),
        ):
            actual = _finite_measurement(getattr(snapshot, actual_name, None))
            target = _finite_measurement(getattr(snapshot, target_name, None))
            if actual is None or target is None or target <= 0:
                continue
            delta = abs(actual - target)
            if delta >= policy.temperature_delta_c:
                deviations.append((delta, source, actual, target))
        deviation = max(deviations, default=None)
        deviation_active = policy.temperature_deviation and active_print and deviation is not None
        if (
            self._condition(
                "temperature",
                active=deviation_active,
                signature=signature,
                now=now,
                duration_seconds=policy.temperature_after_seconds,
                cooldown_seconds=policy.cooldown_seconds,
            )
            and deviation is not None
        ):
            delta, source, actual, target = deviation
            notices.append(
                AlertNotice(
                    "temperature_deviation",
                    job,
                    source=source,
                    actual=actual,
                    target=target,
                    threshold=delta,
                    duration_seconds=policy.temperature_after_seconds,
                )
            )
        return tuple(notices)
