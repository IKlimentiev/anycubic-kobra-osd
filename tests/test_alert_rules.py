from __future__ import annotations

from types import SimpleNamespace

from alert_rules import AlertPolicy, AlertRuleEngine, alert_policy, preview_alert_rules


def _snapshot(**values: object) -> SimpleNamespace:
    state = {
        "connected": True,
        "job": "benchy.3mf",
        "task_id": "task-1",
        "phase": "printing",
        "raw_phase": "printing",
        "nozzle": "220 °C",
        "nozzle_target": "220 °C",
        "bed": "60 °C",
        "bed_target": "60 °C",
    }
    state.update(values)
    return SimpleNamespace(**state)


def test_long_pause_waits_for_threshold_and_respects_cooldown():
    engine = AlertRuleEngine()
    policy = AlertPolicy(pause_after_seconds=600, cooldown_seconds=1800)
    paused = _snapshot(phase="paused", raw_phase="paused")

    assert engine.evaluate(paused, policy=policy, now=100, stale_age_seconds=0) == ()
    assert engine.evaluate(paused, policy=policy, now=699, stale_age_seconds=0) == ()
    first = engine.evaluate(paused, policy=policy, now=700, stale_age_seconds=0)
    assert [notice.rule for notice in first] == ["long_pause"]
    assert first[0].job == "benchy.3mf"
    assert engine.evaluate(paused, policy=policy, now=2400, stale_age_seconds=0) == ()
    second = engine.evaluate(paused, policy=policy, now=2500, stale_age_seconds=0)
    assert [notice.rule for notice in second] == ["long_pause"]


def test_reconnect_does_not_reset_a_sent_cooldown():
    engine = AlertRuleEngine()
    policy = AlertPolicy(stale_after_seconds=90, cooldown_seconds=600)
    connected = _snapshot()
    disconnected = _snapshot(connected=False)

    first = engine.evaluate(connected, policy=policy, now=100, stale_age_seconds=90)
    assert [notice.rule for notice in first] == ["stale_telemetry"]
    assert engine.evaluate(disconnected, policy=policy, now=120, stale_age_seconds=None) == ()
    assert engine.evaluate(connected, policy=policy, now=130, stale_age_seconds=90) == ()
    again = engine.evaluate(connected, policy=policy, now=701, stale_age_seconds=90)
    assert [notice.rule for notice in again] == ["stale_telemetry"]


def test_stale_snapshot_does_not_support_pause_or_temperature_claims():
    engine = AlertRuleEngine()
    policy = AlertPolicy(
        temperature_deviation=True,
        pause_after_seconds=1,
        stale_after_seconds=90,
        temperature_after_seconds=1,
    )
    stale = _snapshot(phase="paused", raw_phase="paused", nozzle="180 °C", nozzle_target="220 °C")

    assert engine.evaluate(stale, policy=policy, now=0, stale_age_seconds=0) == ()
    notices = engine.evaluate(stale, policy=policy, now=120, stale_age_seconds=120)
    assert [notice.rule for notice in notices] == ["stale_telemetry"]


def test_temperature_alert_requires_known_target_and_sustained_active_print():
    engine = AlertRuleEngine()
    policy = AlertPolicy(
        temperature_deviation=True,
        temperature_delta_c=15,
        temperature_after_seconds=300,
        cooldown_seconds=900,
    )
    missing = _snapshot(nozzle="—", nozzle_target="220 °C")
    preheating = _snapshot(phase="preheating", nozzle="180 °C", nozzle_target="220 °C")
    paused = _snapshot(phase="paused", nozzle="180 °C", nozzle_target="220 °C")
    deviating = _snapshot(nozzle="180 °C", nozzle_target="220 °C", bed="55 °C", bed_target="60 °C")

    assert engine.evaluate(missing, policy=policy, now=0, stale_age_seconds=0) == ()
    assert engine.evaluate(preheating, policy=policy, now=0, stale_age_seconds=0) == ()
    assert engine.evaluate(paused, policy=policy, now=0, stale_age_seconds=0) == ()
    assert engine.evaluate(deviating, policy=policy, now=10, stale_age_seconds=0) == ()
    assert engine.evaluate(deviating, policy=policy, now=309, stale_age_seconds=0) == ()
    notice = engine.evaluate(deviating, policy=policy, now=310, stale_age_seconds=0)
    assert len(notice) == 1
    assert notice[0].rule == "temperature_deviation"
    assert (notice[0].source, notice[0].actual, notice[0].target) == ("nozzle", 180, 220)
    assert engine.evaluate(deviating, policy=policy, now=400, stale_age_seconds=0) == ()


def test_alert_conditions_reset_when_recovered_or_job_changes():
    engine = AlertRuleEngine()
    policy = AlertPolicy(long_pause=True, pause_after_seconds=60, cooldown_seconds=600)
    paused = _snapshot(phase="paused", raw_phase="paused")
    resumed = _snapshot(phase="printing", raw_phase="printing")
    assert engine.evaluate(paused, policy=policy, now=0, stale_age_seconds=0) == ()
    assert engine.evaluate(resumed, policy=policy, now=30, stale_age_seconds=0) == ()
    assert engine.evaluate(paused, policy=policy, now=31, stale_age_seconds=0) == ()
    different = _snapshot(task_id="task-2", job="different.3mf", phase="paused", raw_phase="paused")
    assert engine.evaluate(different, policy=policy, now=92, stale_age_seconds=0) == ()
    assert engine.evaluate(different, policy=policy, now=152, stale_age_seconds=0)[0].job == "different.3mf"


def test_policy_builds_from_settings_and_preview_lists_only_enabled_rules():
    policy = alert_policy(
        {
            "notify_job_events": False,
            "notify_long_pause": True,
            "notify_stale_telemetry": False,
            "notify_temperature_deviation": True,
            "alert_pause_minutes": 15,
            "alert_stale_seconds": 120,
            "alert_temperature_delta_c": 12,
            "alert_temperature_minutes": 3,
            "alert_cooldown_minutes": 45,
        }
    )
    labels = {
        "alert_preview_job_events": "job events",
        "alert_preview_long_pause": "pause {minutes}",
        "alert_preview_stale": "stale {seconds}",
        "alert_preview_temperature": "temp {delta}/{minutes}",
        "alert_preview_low_spool": "low {grams}",
        "alert_preview_none": "none",
        "alert_preview_cooldown": "cooldown {minutes}",
    }
    preview = preview_alert_rules(policy, labels, low_spool_grams=50)
    assert preview == ("pause 15", "temp 12.0/3", "low 50", "cooldown 45")
