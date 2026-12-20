"""Optional editable XLSX analytics built from local history snapshots."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from print_history import PrintRecord, summarize_history
from reporting import write_private_report


_TEXT = {
    "ru": {
        "overview": "Обзор",
        "jobs": "Задания",
        "materials": "Материалы",
        "spools": "Катушки",
        "slicer": "Оценки слайсера",
        "title": "Локальная аналитика истории печати",
        "section": "Раздел",
        "metric": "Показатель",
        "value": "Значение",
        "records": "Записей",
        "history": "История",
        "prints": "печати",
        "unit": "Единица",
        "source": "Источник",
        "outcome": "Исход",
        "completed": "Успешно",
        "cancelled": "Отменено",
        "failed": "Ошибка",
        "interrupted": "Прервано",
        "count": "Количество печатей",
        "week": "Неделя UTC",
        "weekly_count": "Печатей за неделю",
        "weekly_interval": "Число печатей по неделям",
        "coverage": "Покрытие",
        "cost": "Оценка стоимости",
        "energy": "Измеренная энергия",
        "duration": "Известная длительность",
        "unknown": "Неизвестно",
        "date": "Завершено UTC",
        "job": "Задание",
        "printer": "Модель принтера",
        "printer_source": "Принтер",
        "cloud_source": "Cloud",
        "material": "Материал",
        "usage": "Расход",
        "usage_source": "Источник расхода",
        "print_time": "Время печати",
        "record_source": "Источник записи",
        "energy_kwh": "Энергия, кВт·ч",
        "electricity_cost": "Электричество, оценка",
        "electricity_currency": "Валюта электричества",
        "material_cost": "Материал, оценка",
        "material_currency": "Валюта материала",
        "grams": "Расход, г",
        "grams_records": "Записей с граммами",
        "millimeters": "Расход, мм",
        "millimeter_records": "Записей с миллиметрами",
        "unattributed": "Без атрибуции",
        "at": "Дата события UTC",
        "spool": "Катушка",
        "action": "Событие",
        "amount": "Изменение, г",
        "remaining": "Остаток, г",
        "file": "Файл слайсера",
        "plate": "Пластина",
        "time_estimate": "Время, оценка, s",
        "weight_estimate": "Масса, оценка, g",
        "length_estimate": "Длина, оценка, mm",
        "estimate_source": "Источник оценки",
        "slicer_source": "статистика слайсера; не фактический расход",
    },
    "en": {
        "overview": "Overview",
        "jobs": "Jobs",
        "materials": "Materials",
        "spools": "Spools",
        "slicer": "Slicer estimates",
        "title": "Local print history analytics",
        "section": "Section",
        "metric": "Metric",
        "value": "Value",
        "records": "Records",
        "history": "History",
        "prints": "prints",
        "unit": "Unit",
        "source": "Source",
        "outcome": "Outcome",
        "completed": "Completed",
        "cancelled": "Cancelled",
        "failed": "Failed",
        "interrupted": "Interrupted",
        "count": "Print count",
        "week": "UTC week",
        "weekly_count": "Prints per week",
        "weekly_interval": "Prints by week",
        "coverage": "Coverage",
        "cost": "Cost estimate",
        "energy": "Measured energy",
        "duration": "Known duration",
        "unknown": "Unknown",
        "date": "Completed UTC",
        "job": "Job",
        "printer": "Printer model",
        "printer_source": "Printer",
        "cloud_source": "Cloud",
        "material": "Material",
        "usage": "Usage",
        "usage_source": "Usage source",
        "print_time": "Print duration",
        "record_source": "Record source",
        "energy_kwh": "Energy, kWh",
        "electricity_cost": "Electricity estimate",
        "electricity_currency": "Electricity currency",
        "material_cost": "Material estimate",
        "material_currency": "Material currency",
        "grams": "Usage, g",
        "grams_records": "Records with grams",
        "millimeters": "Usage, mm",
        "millimeter_records": "Records with millimeters",
        "unattributed": "Unattributed",
        "at": "Event time UTC",
        "spool": "Spool",
        "action": "Event",
        "amount": "Change, g",
        "remaining": "Remaining, g",
        "file": "Slicer file",
        "plate": "Plate",
        "time_estimate": "Time estimate, s",
        "weight_estimate": "Weight estimate, g",
        "length_estimate": "Length estimate, mm",
        "estimate_source": "Estimate source",
        "slicer_source": "slicer statistics; not actual usage",
    },
}


def export_history_xlsx(
    destination: Path,
    records: tuple[PrintRecord, ...],
    *,
    language: str = "ru",
    spool_events: Sequence[Mapping[str, Any]] = (),
    project_estimates: Sequence[Mapping[str, Any]] = (),
) -> Path:
    """Create a new, editable workbook without formulas or printer identifiers."""
    labels = _TEXT.get(language, _TEXT["ru"])

    def write(temporary: Path) -> None:
        import xlsxwriter

        workbook = xlsxwriter.Workbook(
            str(temporary),
            {"strings_to_formulas": False, "strings_to_urls": False, "strings_to_numbers": False},
        )
        try:
            _overview_sheet(workbook, labels, records, summarize_history(records))
            _jobs_sheet(workbook, labels, records)
            _materials_sheet(workbook, labels, summarize_history(records))
            _spools_sheet(workbook, labels, spool_events)
            if project_estimates:
                _projects_sheet(workbook, labels, project_estimates)
        finally:
            workbook.close()

    return write_private_report(destination, ".xlsx", write)


def _formats(workbook: Any) -> dict[str, Any]:
    return {
        "title": workbook.add_format({"bold": True, "font_size": 16, "font_color": "#172b3a"}),
        "header": workbook.add_format({"bold": True, "font_color": "#172b3a", "bg_color": "#eaf0f3", "border": 1}),
        "number": workbook.add_format({"num_format": "0.00"}),
        "integer": workbook.add_format({"num_format": "0"}),
        "note": workbook.add_format({"italic": True, "font_color": "#52616b", "text_wrap": True}),
    }


def _sheet_table(
    worksheet: Any,
    *,
    row: int,
    headers: Sequence[str],
    rows: Sequence[Sequence[Any]],
    widths: Sequence[float] | None = None,
) -> None:
    worksheet.set_landscape()
    worksheet.fit_to_pages(1, 0)
    worksheet.set_margins(0.25, 0.25, 0.45, 0.45)
    worksheet.freeze_panes(row + 1, 0)
    if widths:
        for column, width in enumerate(widths):
            worksheet.set_column(column, column, width)
    if not rows:
        worksheet.write_row(row, 0, headers)
        worksheet.autofilter(row, 0, row, len(headers) - 1)
        return
    worksheet.add_table(
        row,
        0,
        row + len(rows),
        len(headers) - 1,
        {
            "style": "Table Style Medium 2",
            "columns": [{"header": header} for header in headers],
            "data": [list(values) for values in rows],
        },
    )


def _overview_sheet(
    workbook: Any, labels: Mapping[str, str], records: tuple[PrintRecord, ...], summary: Mapping[str, Any]
) -> None:
    worksheet = workbook.add_worksheet(labels["overview"])
    formats = _formats(workbook)
    worksheet.write(0, 0, labels["title"], formats["title"])
    worksheet.set_column("A:A", 20)
    worksheet.set_column("B:B", 32)
    worksheet.set_column("C:C", 20)
    worksheet.set_column("D:E", 16)
    worksheet.write_row(2, 0, (labels["outcome"], labels["count"]), formats["header"])
    outcomes = summary.get("outcomes", {})
    chart_start = 3
    outcome_keys = ("completed", "cancelled", "failed", "interrupted")
    for offset, key in enumerate(outcome_keys):
        worksheet.write_row(chart_start + offset, 0, (labels[key], int(outcomes.get(key, 0))))

    chart = workbook.add_chart({"type": "column"})
    chart.add_series(
        {
            "name": labels["count"],
            "categories": [labels["overview"], chart_start, 0, chart_start + len(outcome_keys) - 1, 0],
            "values": [labels["overview"], chart_start, 1, chart_start + len(outcome_keys) - 1, 1],
            "fill": {"color": "#21865b"},
            "border": {"none": True},
            "data_labels": {"value": True},
        }
    )
    chart.set_title({"name": labels["outcome"]})
    chart.set_legend({"none": True})
    chart.set_y_axis({"major_gridlines": {"visible": False}, "min": 0, "major_unit": 1})
    chart.set_size({"width": 500, "height": 250})
    worksheet.insert_chart("D3", chart)

    coverage = summary.get("data_coverage", {})
    duration = summary.get("print_duration", {})
    cost_summary = summary.get("costs", {})
    rows: list[tuple[Any, ...]] = [
        (labels["history"], labels["count"], len(records), len(records), labels["prints"], labels["history"]),
        (
            labels["coverage"],
            labels["duration"],
            duration.get("known_total_seconds"),
            duration.get("known_records", 0),
            "s",
            labels["print_time"],
        ),
        (
            labels["coverage"],
            labels["grams"],
            None,
            coverage.get("usage_in_grams_records", 0),
            "g",
            labels["usage_source"],
        ),
        (
            labels["coverage"],
            labels["millimeters"],
            None,
            coverage.get("usage_in_millimeters_records", 0),
            "mm",
            labels["usage_source"],
        ),
        (
            labels["coverage"],
            labels["unknown"],
            None,
            max(0, len(records) - coverage.get("reported_usage_records", 0)),
            labels["prints"],
            labels["unknown"],
        ),
        (
            labels["energy"],
            labels["energy"],
            _decimal_or_none(cost_summary.get("measured_energy", {}).get("total_kwh")),
            cost_summary.get("measured_energy", {}).get("known_records", 0),
            "kWh",
            labels["energy"],
        ),
    ]
    for key, title in (("electricity_estimates", "electricity_cost"), ("material_estimates", "material_cost")):
        for currency, amount in cost_summary.get(key, {}).get("totals_by_currency", {}).items():
            rows.append(
                (
                    labels["cost"],
                    labels[title],
                    _decimal_or_none(amount),
                    cost_summary.get(key, {}).get("known_records", 0),
                    currency,
                    labels["cost"],
                )
            )
    interval_rows = _weekly_rows(records)
    if interval_rows:
        worksheet.add_table(
            9,
            0,
            9 + len(interval_rows),
            1,
            {
                "style": "Table Style Medium 2",
                "columns": [{"header": labels["week"]}, {"header": labels["weekly_count"]}],
                "data": [list(values) for values in interval_rows],
            },
        )
        interval_chart = workbook.add_chart({"type": "column"})
        interval_chart.add_series(
            {
                "name": labels["weekly_count"],
                "categories": [labels["overview"], 10, 0, 9 + len(interval_rows), 0],
                "values": [labels["overview"], 10, 1, 9 + len(interval_rows), 1],
                "fill": {"color": "#21865b"},
                "border": {"none": True},
                "data_labels": {"value": True},
            }
        )
        interval_chart.set_title({"name": labels["weekly_interval"]})
        interval_chart.set_legend({"none": True})
        interval_chart.set_y_axis({"major_gridlines": {"visible": False}, "min": 0, "major_unit": 1})
        interval_chart.set_size({"width": 600, "height": 280})
        worksheet.insert_chart("D20", interval_chart)
        table_row = max(38, 12 + len(interval_rows))
    else:
        table_row = 10
    _sheet_table(
        worksheet,
        row=table_row,
        headers=(
            labels["section"],
            labels["metric"],
            labels["value"],
            labels["records"],
            labels["unit"],
            labels["source"],
        ),
        rows=rows,
        widths=(20, 29, 19, 12, 14, 34),
    )
    worksheet.fit_to_pages(1, 1)
    worksheet.write(table_row - 1, 0, labels["coverage"], formats["header"])


def _jobs_sheet(workbook: Any, labels: Mapping[str, str], records: tuple[PrintRecord, ...]) -> None:
    worksheet = workbook.add_worksheet(labels["jobs"])
    columns = (
        labels["date"],
        labels["outcome"],
        labels["job"],
        labels["printer"],
        labels["material"],
        labels["usage"],
        labels["unit"],
        labels["usage_source"],
        labels["print_time"],
        labels["record_source"],
        labels["energy_kwh"],
        labels["electricity_cost"],
        labels["electricity_currency"],
        labels["material_cost"],
        labels["material_currency"],
    )
    rows = [
        (
            record.completed_at,
            labels.get(record.outcome, record.outcome),
            record.job,
            record.printer,
            record.material,
            _usage_number(record.material_usage, record.material_usage_unit),
            record.material_usage_unit,
            record.material_usage_source,
            record.print_time,
            labels.get(f"{record.record_source}_source", record.record_source),
            _decimal_or_none(record.measured_energy_kwh),
            _decimal_or_none(record.electricity_cost),
            record.electricity_currency,
            _decimal_or_none(record.material_cost),
            record.material_currency,
        )
        for record in records
    ]
    _sheet_table(
        worksheet,
        row=0,
        headers=columns,
        rows=rows,
        widths=(24, 16, 34, 20, 18, 14, 12, 20, 18, 16, 15, 20, 18, 18, 16),
    )


def _materials_sheet(workbook: Any, labels: Mapping[str, str], summary: Mapping[str, Any]) -> None:
    worksheet = workbook.add_worksheet(labels["materials"])
    headers = (
        labels["material"],
        labels["records"],
        labels["grams"],
        labels["grams_records"],
        labels["millimeters"],
        labels["millimeter_records"],
        labels["unattributed"],
    )
    rows = [
        (
            material,
            values.get("records", 0),
            values.get("usage_grams"),
            values.get("usage_records", 0),
            values.get("usage_mm"),
            values.get("usage_mm_records", 0),
            values.get("unattributed_records", 0),
        )
        for material, values in summary.get("materials", {}).items()
    ]
    _sheet_table(worksheet, row=0, headers=headers, rows=rows, widths=(28, 12, 16, 18, 16, 22, 18))


def _spools_sheet(workbook: Any, labels: Mapping[str, str], events: Sequence[Mapping[str, Any]]) -> None:
    worksheet = workbook.add_worksheet(labels["spools"])
    headers = (labels["spool"], labels["at"], labels["action"], labels["amount"], labels["remaining"])
    rows = [
        (
            str(item.get("spool", "")),
            str(item.get("at", "")),
            str(item.get("action", "")),
            _decimal_or_none(item.get("amount_grams")),
            _decimal_or_none(item.get("remaining_grams")),
        )
        for item in events[:300]
    ]
    _sheet_table(worksheet, row=0, headers=headers, rows=rows, widths=(28, 26, 28, 18, 18))


def _projects_sheet(workbook: Any, labels: Mapping[str, str], projects: Sequence[Mapping[str, Any]]) -> None:
    worksheet = workbook.add_worksheet(labels["slicer"])
    headers = (
        labels["file"],
        labels["plate"],
        labels["time_estimate"],
        labels["weight_estimate"],
        labels["length_estimate"],
        labels["estimate_source"],
    )
    rows: list[tuple[Any, ...]] = []
    for project in projects:
        filename = Path(str(project.get("file", ""))).name
        plates = project.get("plates", ())
        for plate in plates if isinstance(plates, Sequence) else ():
            if not isinstance(plate, Mapping):
                continue
            estimates = plate.get("estimates", {})
            if not isinstance(estimates, Mapping):
                continue
            filaments = estimates.get("filaments", ())
            lengths = (
                [
                    item.get("length_mm")
                    for item in filaments
                    if isinstance(item, Mapping) and item.get("length_mm") is not None
                ]
                if isinstance(filaments, Sequence)
                else []
            )
            rows.append(
                (
                    filename,
                    plate.get("plate"),
                    estimates.get("print_time_seconds"),
                    estimates.get("filament_weight_grams"),
                    sum(lengths) if lengths else None,
                    labels["slicer_source"],
                )
            )
    _sheet_table(worksheet, row=0, headers=headers, rows=rows[:256], widths=(38, 12, 20, 20, 22, 38))


def _decimal_or_none(value: Any) -> float | None:
    if value in {None, ""}:
        return None
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return None


def _usage_number(value: str, unit: str) -> float | str:
    normalized_unit = unit.strip().casefold()
    if normalized_unit not in {"g", "gram", "grams", "г", "гр", "mm", "мм"}:
        return value
    match = re.fullmatch(r"\s*([+-]?\d+(?:[.,]\d+)?)(?:\s*([a-zA-Zа-яА-Я]+))?\s*", value)
    if match is None:
        return value
    suffix = match.group(2)
    if suffix and suffix.casefold() not in {normalized_unit, "gram", "grams", "гр"}:
        return value
    parsed = _decimal_or_none(match.group(1).replace(",", "."))
    return parsed if parsed is not None else value


def _weekly_rows(records: Sequence[PrintRecord]) -> list[tuple[str, int]]:
    counts: dict[tuple[int, int], int] = {}
    dates: list[datetime] = []
    for record in records:
        try:
            completed = datetime.fromisoformat(record.completed_at.replace("Z", "+00:00"))
        except (AttributeError, ValueError):
            continue
        if completed.tzinfo is None:
            completed = completed.replace(tzinfo=UTC)
        completed = completed.astimezone(UTC)
        iso = completed.isocalendar()
        key = (iso.year, iso.week)
        counts[key] = counts.get(key, 0) + 1
        dates.append(completed)
    if not counts:
        return []
    latest = max(dates).date()
    latest_monday = latest - timedelta(days=latest.weekday())
    weeks = []
    for offset in range(11, -1, -1):
        monday = latest_monday - timedelta(weeks=offset)
        iso = monday.isocalendar()
        key = (iso.year, iso.week)
        weeks.append((f"{iso.year}-W{iso.week:02d}", counts.get(key, 0)))
    return weeks
