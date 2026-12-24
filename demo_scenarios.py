"""Synthetic, deterministic OSD scenarios. No settings, storage, or network I/O."""

from __future__ import annotations

from dataclasses import dataclass, replace
import time
from typing import Callable

from domain_models import AceBoxDetail, AceSlotDetail, AceStatus, Snapshot, TelemetryEvent


@dataclass(frozen=True)
class DemoScenario:
    key: str
    ru: str
    en: str
    phase: str

    def title(self, language: str) -> str:
        return self.ru if language == "ru" else self.en


SCENARIOS = (
    DemoScenario("idle", "Готов к печати", "Ready to print", ""),
    DemoScenario("downloading", "Загрузка файла", "Downloading a file", "downloading"),
    DemoScenario("checking", "Проверка задания", "Checking a job", "checking"),
    DemoScenario("slicing", "Нарезка модели", "Slicing a model", "slicing"),
    DemoScenario("preparing", "Подготовка", "Preparation", "preparing"),
    DemoScenario("preheating", "Предварительный нагрев", "Preheating", "preheating"),
    DemoScenario("heating", "Нагрев сопла и стола", "Heating nozzle and bed", "heating"),
    DemoScenario("homing", "Поиск нулевой позиции", "Homing", "homing"),
    DemoScenario("bed_leveling", "Выравнивание стола", "Bed leveling", "bed_leveling"),
    DemoScenario("flow_calibration", "Калибровка потока", "Flow calibration", "flow_calibration"),
    DemoScenario("calibrating", "Калибровка", "Calibration", "calibrating"),
    DemoScenario("printing", "Печать · один ACE", "Printing · one ACE", "printing"),
    DemoScenario("multi_ace", "Печать · несколько ACE", "Printing · multiple ACE units", "printing"),
    DemoScenario("feeding", "Extrude · известный слот", "Extrude · known slot", "feeding"),
    DemoScenario("unknown_feed", "Extrude · слот неизвестен", "Extrude · unknown slot", "feeding"),
    DemoScenario("unfeeding", "Retract · известный слот", "Retract · known slot", "unfeeding"),
    DemoScenario("nozzle_purging", "Продувка сопла", "Nozzle purge", "nozzle_purging"),
    DemoScenario("paused", "Пауза", "Paused", "paused"),
    DemoScenario("awaiting_finish", "100% · без подтверждения завершения", "100% · awaiting finish", "printing"),
    DemoScenario("finished_retract", "Завершено · Retract продолжается", "Finished · Retract continues", "finished"),
    DemoScenario("finished", "Завершено", "Finished", "finished"),
    DemoScenario("cancelled", "Отменено", "Cancelled", "cancelled"),
    DemoScenario("failed", "Ошибка печати", "Print failure", "failed"),
    DemoScenario("cooling", "Остывание", "Cooling", ""),
    DemoScenario("drying", "Сушка филамента", "Filament drying", "drying"),
    DemoScenario("unknown", "Неизвестные значения", "Unknown values", "unknown"),
    DemoScenario("stale", "Устаревшая телеметрия", "Stale telemetry", "printing"),
    DemoScenario("offline", "Потеря связи", "Connection lost", ""),
)


def demo_snapshot(key: str, *, now: float, started_at: float, language: str = "ru") -> Snapshot:
    """Return a new synthetic snapshot, including explicit ambiguous/stale cases."""
    scenario = next(item for item in SCENARIOS if item.key == key)
    colors = ((102, 194, 165), (240, 178, 86), (142, 169, 220), (220, 130, 172))
    slots = tuple(
        AceSlotDetail(index=i, material="PLA", color=color, present=True, loaded=i == 1)
        for i, color in enumerate(colors)
    )
    box = AceBoxDetail(index=1, box_id=0, loaded_slot=1, temperature="28 °C", slots=slots)
    snapshot = Snapshot(
        connected=True,
        phase=scenario.phase,
        status="Печать" if scenario.phase == "printing" else "Занят",
        job="Демо · корпус редуктора" if language == "ru" else "Demo · gearbox housing",
        model="Kobra S1",
        printer_name="Демонстрация" if language == "ru" else "Demonstration",
        progress=42.0 if scenario.phase in {"printing", "paused"} else None,
        remaining="1:24:00" if scenario.phase == "printing" else "—",
        layers="126 / 300",
        nozzle="210 °C",
        nozzle_target="210 °C",
        bed="60 °C",
        bed_target="60 °C",
        speed="STANDARD",
        speed_percent="100%",
        filament_material="PLA",
        filament_color=colors[1],
        ace_details=(box,),
        task_id="demo-only",
        report_received_at=tuple((kind, now) for kind in ("info", "tempature", "multiColorBox")),
    )
    if key in {"heating", "preheating"}:
        snapshot.nozzle, snapshot.bed = "147 °C", "42 °C"
    if key == "downloading":
        snapshot.download_progress = 37
    if key == "multi_ace":
        snapshot.ace_details = (box, replace(box, index=2, box_id=1, loaded_slot=None))
    if key in {"feeding", "unfeeding", "unknown_feed", "nozzle_purging", "finished_retract"}:
        phase = "unfeeding" if key == "finished_retract" else scenario.phase
        known = key not in {"unknown_feed", "nozzle_purging"}
        snapshot.last_event = TelemetryEvent(
            kind="multiColorBox",
            action="Retract" if phase == "unfeeding" else "Extrude",
            phase=phase,
            feed_source="ace",
            feed_box=0,
            feed_unit=1,
            feed_slot=1 if known else None,
            received_at=started_at,
        )
        snapshot.ace_details = (
            replace(
                box,
                loaded_slot=1 if known else None,
                slots=slots if known else tuple(replace(slot, loaded=None) for slot in slots),
                feed_phase=phase if known else "",
                feed_slot=1 if known else None,
                feed_activity_received_at=started_at if known else 0,
            ),
        )
    if key in {"awaiting_finish", "finished_retract", "finished"}:
        snapshot.progress, snapshot.remaining = 100.0, "—"
    if key in {"finished", "finished_retract", "cancelled", "failed", "paused"}:
        snapshot.status = {"finished": "Завершено", "cancelled": "Отменено", "failed": "Ошибка", "paused": "Пауза"}[
            scenario.phase
        ]
    if key == "failed":
        snapshot.error_message = "Демонстрационная ошибка подачи" if language == "ru" else "Sample filament feed error"
    if key in {"idle", "cooling", "drying"}:
        snapshot.status = "Готов"
        snapshot.job, snapshot.layers = "—", "—"
        snapshot.nozzle_target, snapshot.bed_target = "0 °C", "0 °C"
        snapshot.nozzle, snapshot.bed = ("93 °C", "48 °C") if key == "cooling" else ("26 °C", "25 °C")
    if key == "drying":
        drying = AceStatus(state="drying", remaining="1:42:00", target="50 °C", humidity="—")
        snapshot.ace_details = (replace(box, loaded_slot=None, drying=drying),)
    if key == "unknown":
        snapshot = Snapshot(connected=True, status="Занят", phase="unknown", model="Kobra S1")
    if key == "offline":
        snapshot.connected, snapshot.status = False, "Нет связи"
    if key == "stale":
        snapshot.report_received_at = tuple((kind, now - 90) for kind, _ in snapshot.report_received_at)
        snapshot.speed = ""
    if key in {"unknown", "offline"}:
        snapshot.speed = ""
    return snapshot


class DemoPlayback:
    """A per-window virtual clock; pause freezes motion and event freshness together."""

    SCENE_SECONDS = 6.0
    SPEEDS = (0.5, 1.0, 2.0)

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._wall = clock()
        self.now = 1000.0
        self.started_at = self.now
        self.index = 4
        self.playing = True
        self.speed = 1.0

    @property
    def scenario(self) -> DemoScenario:
        return SCENARIOS[self.index]

    def tick(self) -> bool:
        wall = self._clock()
        elapsed = max(0.0, wall - self._wall)
        self._wall = wall
        if not self.playing:
            return False
        self.now += elapsed * self.speed
        steps = int((self.now - self.started_at) // self.SCENE_SECONDS)
        if steps:
            self.index = (self.index + steps) % len(SCENARIOS)
            self.started_at += steps * self.SCENE_SECONDS
        return bool(steps)

    def select(self, index: int) -> None:
        if not 0 <= index < len(SCENARIOS):
            raise ValueError("unknown demo scenario")
        self.tick()
        self.index = index
        self.started_at = self.now

    def step(self, direction: int) -> None:
        self.set_playing(False)
        self.select((self.index + direction) % len(SCENARIOS))

    def set_playing(self, value: bool) -> None:
        self.tick()
        self.playing = bool(value)

    def set_speed(self, value: float) -> None:
        if value not in self.SPEEDS:
            raise ValueError("unsupported demo speed")
        self.tick()
        self.speed = value
