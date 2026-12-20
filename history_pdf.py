"""Optional, local and privacy-bounded PDF reports for print history."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from print_history import PrintRecord, summarize_history
from reporting import write_private_report


_TEXT = {
    "ru": {
        "title": "Kobra S1 OSD - отчет истории печати",
        "created": "Создан локально",
        "records": "Печати",
        "period": "Период завершения, UTC",
        "outcomes": "Исходы заданий",
        "completed": "Успешно",
        "cancelled": "Отменено",
        "failed": "Ошибка",
        "interrupted": "Прервано",
        "coverage": "Покрытие данных",
        "duration": "Длительность известна",
        "grams": "Расход, г",
        "millimeters": "Расход, мм",
        "unknown": "Неизвестно",
        "unattributed": "Н/а",
        "missing_values": "Пропуски остаются неизвестными, а не превращаются в ноль.",
        "costs": "Оценки стоимости по валютам",
        "energy": "Электроэнергия",
        "material_cost": "Материал",
        "jobs": "Выбранные задания",
        "date": "Завершено (UTC)",
        "date_short": "Дата (UTC)",
        "energy_coverage": "Измеренная энергия, кВт·ч",
        "outcome": "Исход",
        "job": "Задание",
        "material": "Материал",
        "usage": "Расход",
        "duration_col": "Время",
        "source": "Источник",
        "printer_source": "Принтер",
        "cloud_source": "Cloud",
        "materials": "Расход по материалу",
        "slicer": "Оценки слайсера (не факт расхода)",
        "slicer_source": "Источник: встроенная статистика слайсера; не сопоставлена катушке",
        "plate": "Пластина",
        "file": "Файл",
        "time_estimate": "Время, оценка",
        "weight_estimate": "Масса, g, оценка",
        "length_estimate": "Длина, mm, оценка",
        "spool_events": "Журнал связанных физических катушек",
        "spool": "Катушка",
        "action": "Событие",
        "amount": "Изменение, g",
        "remaining": "Остаток, g",
        "no_records": "Для выбранных фильтров нет записей.",
        "no_events": "Для катушек выбранных заданий нет сохраненных событий.",
        "no_estimates": "Оценки локальных 3MF не выбраны.",
        "page": "Страница",
    },
    "en": {
        "title": "Kobra S1 OSD - print history report",
        "created": "Created locally",
        "records": "Prints",
        "period": "Completion period, UTC",
        "outcomes": "Job outcomes",
        "completed": "Completed",
        "cancelled": "Cancelled",
        "failed": "Failed",
        "interrupted": "Interrupted",
        "coverage": "Data coverage",
        "duration": "Known duration",
        "grams": "Usage, g",
        "millimeters": "Usage, mm",
        "unknown": "Unknown",
        "unattributed": "Unattr.",
        "missing_values": "Missing source values remain unknown and are not changed to zero.",
        "costs": "Cost estimates by currency",
        "energy": "Electricity",
        "material_cost": "Material",
        "jobs": "Selected jobs",
        "date": "Completed (UTC)",
        "date_short": "Date (UTC)",
        "energy_coverage": "Measured energy, kWh",
        "outcome": "Outcome",
        "job": "Job",
        "material": "Material",
        "usage": "Usage",
        "duration_col": "Duration",
        "source": "Source",
        "printer_source": "Printer",
        "cloud_source": "Cloud",
        "materials": "Usage by material",
        "slicer": "Slicer estimates (not actual usage)",
        "slicer_source": "Source: slicer metadata; not matched to a spool",
        "plate": "Plate",
        "file": "File",
        "time_estimate": "Time, estimate",
        "weight_estimate": "Weight, g, estimate",
        "length_estimate": "Length, mm, estimate",
        "spool_events": "Related physical spool ledger",
        "spool": "Spool",
        "action": "Event",
        "amount": "Change, g",
        "remaining": "Remaining, g",
        "no_records": "No records match the selected filters.",
        "no_events": "No saved events exist for spools in the selected jobs.",
        "no_estimates": "No sliced 3MF estimates were selected.",
        "page": "Page",
    },
}


def export_history_pdf(
    destination: Path,
    records: tuple[PrintRecord, ...],
    *,
    language: str = "ru",
    spool_events: Sequence[Mapping[str, Any]] = (),
    project_estimates: Sequence[Mapping[str, Any]] = (),
) -> Path:
    """Create a private multipage PDF without exposing printer addresses or IDs."""
    labels = _TEXT.get(language, _TEXT["ru"])

    def write(temporary: Path) -> None:
        from matplotlib.backends.backend_pdf import PdfPages
        from matplotlib.figure import Figure

        summary = summarize_history(records)
        metadata = {"Title": labels["title"], "Author": "Kobra S1 OSD", "Subject": "Local print history"}
        with PdfPages(temporary, metadata=metadata) as document:
            page_number = [0]
            _summary_page(document, Figure, summary, labels, page_number)
            _records_pages(document, Figure, records, labels, page_number)
            _materials_pages(document, Figure, summary, labels, page_number)
            if spool_events:
                _spool_pages(document, Figure, spool_events, labels, page_number)
            if project_estimates:
                _projects_pages(document, Figure, project_estimates, labels, page_number)

    return write_private_report(destination, ".pdf", write)


def _new_page(Figure: Any) -> tuple[Any, Any]:
    figure = Figure(figsize=(8.27, 11.69), facecolor="white")
    axis = figure.subplots()
    axis.set_axis_off()
    return figure, axis


def _header(axis: Any, title: str, *, subtitle: str = "") -> None:
    axis.text(0.06, 0.96, title, transform=axis.transAxes, fontsize=18, weight="bold", color="#172b3a", va="top")
    if subtitle:
        axis.text(0.06, 0.91, subtitle, transform=axis.transAxes, fontsize=9, color="#52616b", va="top")


def _save_page(document: Any, figure: Any, labels: Mapping[str, str], page_number: list[int]) -> None:
    page_number[0] += 1
    figure.text(0.94, 0.035, f"{labels['page']} {page_number[0]}", ha="right", fontsize=7, color="#52616b")
    document.savefig(figure)


def _summary_page(
    document: Any, Figure: Any, summary: Mapping[str, Any], labels: Mapping[str, str], page_number: list[int]
) -> None:
    figure, axis = _new_page(Figure)
    count = int(summary.get("record_count", 0))
    date_range = summary.get("completed_at_utc", {})
    subtitle = f"{labels['created']}: {datetime.now().astimezone().strftime('%Y-%m-%d %H:%M %Z')}"
    _header(axis, labels["title"], subtitle=subtitle)
    axis.text(0.06, 0.84, f"{labels['records']}: {count}", transform=axis.transAxes, fontsize=12, weight="bold")
    oldest = str(date_range.get("oldest") or "-")[:10]
    newest = str(date_range.get("newest") or "-")[:10]
    axis.text(
        0.06,
        0.80,
        f"{labels['period']}: {oldest} - {newest}",
        transform=axis.transAxes,
        fontsize=8,
        color="#52616b",
    )
    axis.text(0.06, 0.73, labels["outcomes"], transform=axis.transAxes, fontsize=12, weight="bold")
    outcome_keys = ("completed", "cancelled", "failed", "interrupted")
    outcomes = summary.get("outcomes", {})
    position = axis.get_position()
    chart = figure.add_axes(
        (
            position.x0 + 0.08 * position.width,
            position.y0 + 0.47 * position.height,
            0.84 * position.width,
            0.20 * position.height,
        )
    )
    from matplotlib.ticker import MaxNLocator

    values = [int(outcomes.get(key, 0)) for key in outcome_keys]
    chart.bar([labels[key] for key in outcome_keys], values, color=("#21865b", "#c98a18", "#b94b4b", "#63727d"))
    chart.set_ylim(0, max(1, max(values, default=0) * 1.18))
    chart.yaxis.set_major_locator(MaxNLocator(integer=True))
    chart.set_ylabel(labels["records"], fontsize=8)
    chart.tick_params(axis="x", labelsize=8, length=0)
    chart.tick_params(axis="y", labelsize=8)
    for spine in chart.spines.values():
        spine.set_visible(False)
    chart.grid(axis="y", color="#e7edf0", linewidth=0.7)
    chart.set_axisbelow(True)
    coverage = summary.get("data_coverage", {})
    total = int(coverage.get("total_records", 0))
    lines = (
        f"{labels['duration']}: {coverage.get('duration_records', 0)}/{total}",
        f"{labels['grams']}: {coverage.get('usage_in_grams_records', 0)}/{total}",
        f"{labels['millimeters']}: {coverage.get('usage_in_millimeters_records', 0)}/{total}",
        f"{labels['energy_coverage']}: {summary.get('costs', {}).get('measured_energy', {}).get('known_records', 0)}/{total}",
        labels["missing_values"],
    )
    axis.text(0.06, 0.43, labels["coverage"], transform=axis.transAxes, fontsize=12, weight="bold")
    axis.text(0.08, 0.39, "\n".join(lines), transform=axis.transAxes, fontsize=9, va="top", linespacing=1.7)
    axis.text(0.06, 0.20, labels["costs"], transform=axis.transAxes, fontsize=12, weight="bold")
    cost_summary = summary.get("costs", {})
    cost_lines: list[str] = []
    for source_key, title_key in (("electricity_estimates", "energy"), ("material_estimates", "material_cost")):
        costs = cost_summary.get(source_key, {}).get("totals_by_currency", {})
        if costs:
            values_text = ", ".join(f"{amount} {code}" for code, amount in sorted(costs.items()))
            cost_lines.append(f"{labels[title_key]}: {values_text}")
    if not cost_lines:
        cost_lines.append(labels["unknown"])
    axis.text(0.08, 0.16, "\n".join(cost_lines), transform=axis.transAxes, fontsize=9, va="top", linespacing=1.7)
    _save_page(document, figure, labels, page_number)


def _table_pages(
    document: Any,
    Figure: Any,
    *,
    title: str,
    subtitle: str,
    columns: Sequence[str],
    rows: Sequence[Sequence[str]],
    empty_message: str,
    page_number: list[int],
    page_label: str,
    page_size: int = 18,
    font_size: int = 7,
    widths: Sequence[float] | None = None,
) -> None:
    batches = [rows[offset : offset + page_size] for offset in range(0, len(rows), page_size)] or [()]
    for offset, batch in enumerate(batches):
        figure, axis = _new_page(Figure)
        suffix = (
            f"{offset * page_size + 1}-{offset * page_size + len(batch)} / {len(rows)}"
            if len(rows) > page_size and batch
            else ""
        )
        _header(axis, title, subtitle=" - ".join(value for value in (subtitle, suffix) if value))
        if not batch:
            axis.text(0.06, 0.85, empty_message, transform=axis.transAxes, fontsize=10)
        else:
            table_height = min(0.68, max(0.18, (len(batch) + 1) * 0.038))
            table = axis.table(
                cellText=batch,
                colLabels=columns,
                colWidths=widths,
                cellLoc="left",
                colLoc="left",
                bbox=(0.05, 0.82 - table_height, 0.90, table_height),
            )
            table.auto_set_font_size(False)
            table.set_fontsize(font_size)
            for (row, _column), cell in table.get_celld().items():
                cell.set_edgecolor("#e1e7eb")
                if row == 0:
                    cell.set_facecolor("#eaf0f3")
                    cell.set_text_props(weight="bold", color="#172b3a")
                else:
                    cell.set_facecolor("#ffffff" if row % 2 else "#f7f9fa")
                    cell.set_text_props(color="#263744")
        _save_page(document, figure, {"page": page_label}, page_number)


def _records_pages(
    document: Any, Figure: Any, records: tuple[PrintRecord, ...], labels: Mapping[str, str], page_number: list[int]
) -> None:
    def usage_text(record: PrintRecord) -> str:
        value = record.material_usage.strip()
        if value in {"", "—"}:
            return "-"
        unit = record.material_usage_unit.strip()
        if unit and value.casefold().endswith(unit.casefold()):
            return value
        return f"{value} {unit}".strip()

    rows = [
        (
            record.completed_at[:10],
            labels.get(record.outcome, record.outcome),
            record.job[:28],
            record.material[:24],
            usage_text(record),
            record.print_time[:18],
            labels.get(f"{record.record_source}_source", record.record_source),
        )
        for record in records
    ]
    _table_pages(
        document,
        Figure,
        title=labels["jobs"],
        subtitle="",
        columns=(
            labels["date_short"],
            labels["outcome"],
            labels["job"],
            labels["material"],
            labels["usage"],
            labels["duration_col"],
            labels["source"],
        ),
        rows=rows,
        empty_message=labels["no_records"],
        page_number=page_number,
        page_label=labels["page"],
        widths=(0.13, 0.10, 0.19, 0.14, 0.12, 0.12, 0.10),
    )


def _materials_pages(
    document: Any, Figure: Any, summary: Mapping[str, Any], labels: Mapping[str, str], page_number: list[int]
) -> None:
    materials = summary.get("materials", {})
    rows = [
        (
            name[:40],
            str(values.get("records", 0)),
            f"{values['usage_grams']:.1f} g" if values.get("usage_grams") is not None else "-",
            f"{values['usage_mm']:.1f} mm" if values.get("usage_mm") is not None else "-",
            str(values.get("unattributed_records", 0)),
        )
        for name, values in materials.items()
    ]
    coverage = summary.get("data_coverage", {})
    total = int(coverage.get("total_records", 0))
    _table_pages(
        document,
        Figure,
        title=labels["materials"],
        subtitle=labels["missing_values"],
        columns=(labels["material"], labels["records"], labels["grams"], labels["millimeters"], labels["unattributed"]),
        rows=rows,
        empty_message=f"{labels['unknown']}: 0/{total}",
        page_number=page_number,
        page_label=labels["page"],
        widths=(0.30, 0.12, 0.18, 0.20, 0.10),
    )


def _spool_pages(
    document: Any,
    Figure: Any,
    events: Sequence[Mapping[str, Any]],
    labels: Mapping[str, str],
    page_number: list[int],
) -> None:
    rows = [
        (
            str(item.get("at", ""))[:19],
            str(item.get("spool", ""))[:36],
            str(item.get("action", ""))[:28],
            str(item.get("amount_grams", "")),
            str(item.get("remaining_grams", "")),
        )
        for item in events[:300]
    ]
    _table_pages(
        document,
        Figure,
        title=labels["spool_events"],
        subtitle="",
        columns=(labels["date"], labels["spool"], labels["action"], labels["amount"], labels["remaining"]),
        rows=rows,
        empty_message=labels["no_events"],
        page_number=page_number,
        page_label=labels["page"],
        widths=(0.21, 0.25, 0.19, 0.12, 0.13),
    )


def _projects_pages(
    document: Any,
    Figure: Any,
    projects: Sequence[Mapping[str, Any]],
    labels: Mapping[str, str],
    page_number: list[int],
) -> None:
    rows: list[tuple[str, ...]] = []
    for project in projects:
        filename = Path(str(project.get("file", ""))).name[:44]
        plates = project.get("plates", ())
        for plate in plates if isinstance(plates, Sequence) else ():
            if not isinstance(plate, Mapping):
                continue
            estimates = plate.get("estimates", {})
            if not isinstance(estimates, Mapping):
                continue
            seconds = estimates.get("print_time_seconds")
            time_text = f"{int(seconds)} s" if isinstance(seconds, (int, float)) else "-"
            weight = estimates.get("filament_weight_grams")
            weight_text = f"{weight:g}" if isinstance(weight, (int, float)) else "-"
            filaments = estimates.get("filaments", ())
            length_values = (
                [
                    item.get("length_mm")
                    for item in filaments
                    if isinstance(item, Mapping) and item.get("length_mm") is not None
                ]
                if isinstance(filaments, Sequence)
                else []
            )
            length_text = f"{sum(length_values):g}" if length_values else "-"
            rows.append((filename, str(plate.get("plate", "")), time_text, weight_text, length_text))
    _table_pages(
        document,
        Figure,
        title=labels["slicer"],
        subtitle=labels["slicer_source"],
        columns=(
            labels["file"],
            labels["plate"],
            labels["time_estimate"],
            labels["weight_estimate"],
            labels["length_estimate"],
        ),
        rows=rows[:256],
        empty_message=labels["no_estimates"],
        page_number=page_number,
        page_label=labels["page"],
        widths=(0.35, 0.10, 0.18, 0.17, 0.10),
    )
