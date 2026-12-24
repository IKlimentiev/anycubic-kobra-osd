"""Read-only compact OSD for Anycubic Kobra S1 LAN and cloud modes."""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime
import importlib.util
import json
import logging
import sys
import threading
from importlib.metadata import PackageNotFoundError, version as package_version
from pathlib import Path
from typing import Any, Callable

from camera import capture_camera_snapshot
from collector_ipc import collector_socket_path
from cloud_history import MAX_CLOUD_HISTORY_PAGES, fetch_cloud_files, fetch_completed_cloud_records
from config import CONFIG_DEFAULTS, CONFIG_KEYS, coerce_setting, config_from_mapping, load_settings, setting_default
from data_archive import ArchiveError, create_archive, inspect_archive, restore_archive
from domain import pick
from eta_estimator import replay_completed_timelines
from history_pdf import export_history_pdf
from history_xlsx import export_history_xlsx
from maintenance import maintenance_status, record_service, remove_interval, set_interval
from material_drying import (
    add_profile,
    list_drying_reminders,
    list_profiles,
    remove_drying_reminder,
    record_spool_drying,
    remove_profile,
    set_drying_reminder,
)
from material_usage_import import filter_usage_imports, import_usage_csv, read_usage_imports, summarize_imported_usage
from print_history import (
    PrintHistoryStore,
    PrintRecord,
    export_history_csv,
    filter_history_records,
    printer_history_path,
    read_history_records,
    summarize_history,
    write_history_csv,
    write_history_summary_csv,
)
from printer_discovery import discover_printers
from printer_files import (
    extract_3mf_preview,
    filter_sort_file_records,
    format_file_catalog,
    inspect_3mf_statistics,
    list_printer_files,
    validate_3mf_structure,
)
from printer_profiles import (
    build_runtime_profiles,
    load_saved_printer_profiles,
    remove_saved_printer_profile,
    save_saved_printer_profiles,
)
from redaction import redact_message
from spool_catalog import (
    add_spool,
    adjust_spool_weight,
    assign_external_spool,
    assign_spool,
    change_spool_stock,
    find_spool,
    list_spools,
    spool_events,
    unassign_external_spool,
    unassign_spool,
    write_labels_html,
)
from reporting import spool_event_rows
from spool_inventory import set_spool_baseline, spool_summary
from support_bundle import create_support_bundle
from telemetry import CloudMonitor
from telemetry_timeline import read_completed_timelines, timeline_path as default_timeline_path

try:
    APP_VERSION = package_version("kobra-s1-osd")
except PackageNotFoundError:
    APP_VERSION = "0.1.0"

LOGGER = logging.getLogger(__name__)


def build_parser(stored: dict[str, Any] | None = None, *, isolated: bool = False) -> argparse.ArgumentParser:
    """Build the CLI parser with environment and saved-profile defaults."""
    if isolated:
        stored = {}
    elif stored is None:
        stored = load_settings()

    def default(key: str, fallback: Any) -> Any:
        if isolated:
            return getattr(CONFIG_DEFAULTS, key, fallback)
        return setting_default(key, stored) if key in CONFIG_KEYS else fallback

    def low_spool_threshold(value: str) -> float:
        try:
            return coerce_setting("spool_low_threshold_grams", value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from exc

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", action="version", version=f"%(prog)s {APP_VERSION}")
    history_actions = parser.add_mutually_exclusive_group()
    history_actions.add_argument("--demo", action="store_true", help="демонстрация состояний OSD без принтера")
    history_actions.add_argument(
        "--export-history",
        nargs="?",
        const="-",
        metavar="CSV",
        help="экспортировать локальную историю в CSV; без CSV выводить в stdout",
    )
    history_actions.add_argument(
        "--export-report",
        metavar="PDF",
        help="сформировать локальный PDF-отчет по выбранной истории печати",
    )
    history_actions.add_argument(
        "--export-xlsx",
        metavar="XLSX",
        help="сформировать локальную аналитическую книгу XLSX по выбранной истории печати",
    )
    parser.add_argument(
        "--report-3mf",
        action="append",
        metavar="3MF",
        help="добавить оценки пластин из sliced 3MF в PDF/XLSX-отчет; можно повторять",
    )
    history_actions.add_argument(
        "--history-summary", action="store_true", help="вывести JSON-сводку локальной истории и завершить работу"
    )
    history_actions.add_argument(
        "--eta-replay", action="store_true", help="измерить покрытие и ошибку локальной ETA на завершённых заданиях"
    )
    history_actions.add_argument("--backup-data", metavar="ZIP", help="создать ZIP-архив личных данных")
    history_actions.add_argument("--inspect-backup", metavar="ZIP", help="проверить архив и показать изменения")
    history_actions.add_argument("--restore-data", metavar="ZIP", help="восстановить выбранные данные из архива")
    history_actions.add_argument(
        "--import-material-usage",
        metavar="CSV",
        help="импортировать отдельные measured/reported per-material usage записи из CSV",
    )
    parser.add_argument(
        "--history-summary-format",
        choices=("json", "csv"),
        default="json",
        help="формат сводки истории (по умолчанию: json)",
    )
    parser.add_argument("--history-since", metavar="DATE", help="включить записи начиная с даты YYYY-MM-DD")
    parser.add_argument("--history-until", metavar="DATE", help="включить записи до даты YYYY-MM-DD включительно")
    parser.add_argument(
        "--history-outcome", choices=("completed", "cancelled", "failed"), help="фильтр результата печати"
    )
    parser.add_argument("--history-material", metavar="NAME", help="фильтр по точному названию материала")
    parser.add_argument("--history-printer", metavar="MODEL", help="фильтр по записанной модели принтера")
    parser.add_argument("--history-job", metavar="TEXT", help="фильтр по части имени задания")
    parser.add_argument(
        "--restore-components",
        metavar="LIST",
        help="список разделов через запятую: settings,history,spool_ledger,drying_profiles,drying_reminders,maintenance",
    )
    parser.add_argument(
        "--restore-confirm", action="store_true", help="подтвердить восстановление без вопроса в терминале"
    )
    history_actions.add_argument(
        "--list-files", action="store_true", help="получить read-only список файлов локального хранилища принтера"
    )
    history_actions.add_argument(
        "--list-cloud-files", action="store_true", help="показать read-only список Cloud-файлов и slicer metadata"
    )
    history_actions.add_argument(
        "--sync-cloud-history", action="store_true", help="импортировать завершённые Cloud-задания в локальную историю"
    )
    parser.add_argument("--files-search", metavar="TEXT", help="фильтр имени для --list-files")
    parser.add_argument("--files-sort", choices=("name", "size", "time", "plate"), help="сортировка списка файлов")
    parser.add_argument("--files-descending", action="store_true", help="сортировать список файлов по убыванию")
    history_actions.add_argument(
        "--extract-preview", metavar="3MF", help="извлечь PNG-превью из локального sliced .3mf файла"
    )
    history_actions.add_argument(
        "--inspect-3mf",
        metavar="3MF",
        help="прочитать оценки времени и филамента из statistics metadata локального 3MF",
    )
    history_actions.add_argument(
        "--validate-3mf", metavar="3MF", help="проверить локальную структуру 3MF через optional Lib3MF extra"
    )
    history_actions.add_argument(
        "--support-bundle",
        nargs="?",
        const="auto",
        metavar="ZIP",
        help="создать sanitized архив диагностики без токенов, адресов и истории",
    )
    history_actions.add_argument(
        "--discover-printers",
        nargs="?",
        const=5.0,
        type=float,
        metavar="SECONDS",
        help="пассивно найти DNS-SD объявления Anycubic/Kobra (1..30 секунд)",
    )
    history_actions.add_argument(
        "--spool-set",
        nargs=3,
        metavar=("ACE", "SLOT", "GRAMS"),
        help="задать текущий остаток катушки, например --spool-set 1 2 640",
    )
    history_actions.add_argument(
        "--drying-profile-add",
        nargs=4,
        metavar=("MATERIAL", "TEMP_C", "HOURS", "SOURCE"),
        help="сохранить пользовательский режим сушки из указанного источника",
    )
    history_actions.add_argument(
        "--drying-profile-list", action="store_true", help="показать ручной справочник режимов сушки"
    )
    history_actions.add_argument("--drying-profile-remove", metavar="UUID", help="удалить режим сушки по UUID")
    parser.add_argument("--drying-profile-brand", default="", metavar="BRAND", help="бренд для профиля сушки")
    parser.add_argument("--drying-profile-sku", default="", metavar="SKU", help="SKU для профиля сушки")
    parser.add_argument("--drying-profile-notes", default="", metavar="TEXT", help="заметки к профилю сушки")
    history_actions.add_argument(
        "--drying-reminder-set",
        nargs=2,
        metavar=("SPOOL_ID", "DAYS"),
        help="задать пользовательский календарный интервал напоминания по катушке",
    )
    history_actions.add_argument("--drying-record", metavar="SPOOL_ID", help="записать факт сушки катушки сейчас")
    history_actions.add_argument(
        "--drying-reminder-remove", metavar="SPOOL_ID", help="отменить календарное напоминание по катушке"
    )
    history_actions.add_argument(
        "--drying-reminder-list", action="store_true", help="показать календарные напоминания о сушке"
    )
    history_actions.add_argument(
        "--maintenance-set",
        nargs=2,
        metavar=("COMPONENT", "HOURS"),
        help="задать ручной интервал напоминания по записанным OSD часам печати",
    )
    history_actions.add_argument(
        "--maintenance-done", metavar="COMPONENT", help="записать обслуживание и начать новый локальный отсчёт"
    )
    history_actions.add_argument(
        "--maintenance-remove", metavar="COMPONENT", help="удалить интервал и напоминание обслуживания"
    )
    history_actions.add_argument(
        "--maintenance-list", action="store_true", help="показать ручные интервалы и покрытие истории OSD"
    )
    history_actions.add_argument("--spool-list", action="store_true", help="показать локальный каталог катушек")
    history_actions.add_argument(
        "--spool-ledger", metavar="ID", help="показать журнал перемещений и взвешивания катушки"
    )
    history_actions.add_argument(
        "--spool-add", nargs=2, metavar=("MATERIAL", "COLOR"), help="добавить катушку в локальный каталог"
    )
    history_actions.add_argument(
        "--spool-set-weight", nargs=2, metavar=("ID", "GRAMS"), help="записать взвешенный остаток катушки"
    )
    history_actions.add_argument(
        "--spool-stock-in", nargs=2, metavar=("ID", "GRAMS"), help="записать поступление филамента в граммах"
    )
    history_actions.add_argument(
        "--spool-stock-out", nargs=2, metavar=("ID", "GRAMS"), help="записать ручное списание филамента в граммах"
    )
    parser.add_argument("--spool-reason", default="", metavar="TEXT", help="причина ручной корректировки остатка")
    history_actions.add_argument(
        "--spool-assign", nargs=3, metavar=("ID", "ACE", "SLOT"), help="назначить катушку на слот ACE"
    )
    history_actions.add_argument(
        "--spool-assign-prompt",
        nargs=2,
        metavar=("ACE", "SLOT"),
        help="назначить катушку по ID, введённому вручную или USB-сканером",
    )
    history_actions.add_argument("--spool-assign-external", metavar="ID", help="назначить катушку внешнему держателю")
    history_actions.add_argument(
        "--spool-assign-external-prompt",
        action="store_true",
        help="назначить внешнему держателю катушку, ID которой введён или отсканирован",
    )
    history_actions.add_argument(
        "--spool-unassign-external", action="store_true", help="снять катушку с внешнего держателя"
    )
    history_actions.add_argument(
        "--spool-unassign", nargs=2, metavar=("ACE", "SLOT"), help="снять катушку с указанного слота ACE"
    )
    history_actions.add_argument(
        "--spool-labels", nargs="+", metavar="OUTPUT_OR_ID", help="создать HTML-лист этикеток: FILE.html ID [ID …]"
    )
    parser.add_argument("--spool-remaining", type=float, default=1000.0, metavar="GRAMS", help="остаток новой катушки")
    parser.add_argument("--spool-full", type=float, metavar="GRAMS", help="масса нового филамента на полной катушке")
    parser.add_argument("--spool-price", metavar="AMOUNT", help="цена полной массы филамента, например 24.90")
    parser.add_argument(
        "--spool-currency", default="", metavar="CODE", help="трёхбуквенный код валюты цены, например RUB"
    )
    parser.add_argument("--spool-empty", type=float, metavar="GRAMS", help="масса пустой катушки")
    parser.add_argument("--spool-material-brand", default="", metavar="BRAND", help="производитель филамента")
    parser.add_argument("--spool-sku", default="", metavar="SKU", help="артикул или обозначение катушки")
    parser.add_argument("--spool-notes", default="", metavar="TEXT", help="заметка к новой катушке")
    parser.add_argument(
        "--spool-density",
        type=float,
        metavar="G_CM3",
        help="плотность пластика для перевода расхода LAN из миллиметров в граммы",
    )
    parser.add_argument(
        "--filament-diameter",
        type=float,
        default=1.75,
        metavar="MM",
        help="диаметр филамента для оценки массы (по умолчанию 1.75 mm)",
    )
    history_actions.add_argument(
        "--spool-summary", action="store_true", help="показать оценку остатка по сохранённым расходам в граммах"
    )
    history_actions.add_argument(
        "--camera-snapshot", metavar="PNG", help="сохранить один кадр локальной камеры (нужен ffmpeg и --camera-url)"
    )
    parser.add_argument("--preview-output", metavar="PNG", help="путь для --extract-preview (по умолчанию рядом с 3MF)")
    parser.add_argument("--mode", choices=("lan", "cloud"), default=default("mode", "lan"), help="источник данных")
    parser.add_argument(
        "--icon-model",
        choices=("kobra-s1", "kobra-x", "anycubic"),
        default="kobra-s1",
        help="значок и группа панели для выбранной модели принтера",
    )
    parser.add_argument("--ip", default=default("ip", ""), help="IP принтера для LAN-режима")
    parser.add_argument(
        "--additional-ip",
        action="append",
        default=[],
        metavar="IP",
        help="дополнительный принтер в LAN-режиме; параметр можно повторять",
    )
    parser.add_argument(
        "--cloud-auth-mode",
        choices=("web", "slicer", "android"),
        default=default("cloud_auth_mode", "web"),
        help="тип токена Anycubic Cloud",
    )
    parser.add_argument(
        "--cloud-region",
        choices=("international", "china"),
        default=default("cloud_region", "international"),
        help="регион Anycubic Cloud",
    )
    parser.add_argument(
        "--cloud-printer-id", type=int, default=default("cloud_printer_id", None), help="ID принтера в облаке"
    )
    parser.add_argument(
        "--cloud-printer-name", default=default("cloud_printer_name", None), help="имя принтера в облаке"
    )
    parser.add_argument("--geometry", default=default("geometry", "520x470+20+20"))
    parser.add_argument("--camera-url", default=default("camera_url", ""), help="URL локального видеопотока")
    parser.add_argument(
        "--camera-quality",
        choices=("economy", "balanced", "high"),
        default=default("camera_quality", "high"),
        help="ограничение качества превью: экономичное, сбалансированное или высокое",
    )
    parser.add_argument(
        "--timelapse-interval",
        dest="camera_timelapse_interval_seconds",
        type=int,
        choices=(5, 10, 20, 30, 60),
        default=default("camera_timelapse_interval_seconds", 10),
        help="интервал кадров для локального LAN-таймлапса, секунд",
    )
    parser.add_argument(
        "--timelapse-max-mb",
        dest="camera_timelapse_max_mb",
        type=int,
        choices=(256, 512, 1024, 2048),
        default=default("camera_timelapse_max_mb", 512),
        help="общий лимит локальных MP4-таймлапсов, МБ",
    )
    parser.add_argument("--opacity", type=float, default=default("opacity", 0.94))
    parser.add_argument("--poll", type=int, default=default("poll", 15))
    parser.add_argument(
        "--spool-low-threshold-grams",
        type=low_spool_threshold,
        default=default("spool_low_threshold_grams", 50.0),
        help="порог уведомления о расчётном остатке катушки, г; 0 отключает",
    )
    fullscreen = parser.add_mutually_exclusive_group()
    fullscreen.add_argument("--fullscreen", dest="fullscreen", action="store_true")
    fullscreen.add_argument("--no-fullscreen", dest="fullscreen", action="store_false")
    parser.set_defaults(fullscreen=bool(default("fullscreen", False)))
    camera = parser.add_mutually_exclusive_group()
    camera.add_argument(
        "--camera",
        dest="camera",
        action="store_true",
        help="показать камеру: LAN требует ffmpeg, Cloud требует cloud-camera extra",
    )
    camera.add_argument("--no-camera", dest="camera", action="store_false")
    parser.set_defaults(camera=bool(default("camera", False)))
    parser.set_defaults(
        lan_camera=bool(default("camera", False)),
        cloud_camera=bool(default("cloud_camera", False)),
    )
    position_saving = parser.add_mutually_exclusive_group()
    position_saving.add_argument("--save-window-position", dest="save_window_position", action="store_true")
    position_saving.add_argument("--no-save-window-position", dest="save_window_position", action="store_false")
    parser.set_defaults(save_window_position=bool(default("save_window_position", True)))
    notifications = parser.add_mutually_exclusive_group()
    notifications.add_argument("--notifications", dest="notifications", action="store_true")
    notifications.add_argument("--no-notifications", dest="notifications", action="store_false")
    parser.set_defaults(notifications=bool(default("notifications", True)))
    parser.set_defaults(
        notify_job_events=bool(default("notify_job_events", True)),
        notify_long_pause=bool(default("notify_long_pause", True)),
        notify_stale_telemetry=bool(default("notify_stale_telemetry", True)),
        notify_temperature_deviation=bool(default("notify_temperature_deviation", False)),
        alert_pause_minutes=default("alert_pause_minutes", 10),
        alert_stale_seconds=default("alert_stale_seconds", 90),
        alert_temperature_delta_c=default("alert_temperature_delta_c", 10.0),
        alert_temperature_minutes=default("alert_temperature_minutes", 5),
        alert_cooldown_minutes=default("alert_cooldown_minutes", 30),
    )
    parser.set_defaults(
        ntfy_enabled=bool(default("ntfy_enabled", False)),
        ntfy_server_url=default("ntfy_server_url", "https://ntfy.sh"),
        ntfy_topic=default("ntfy_topic", ""),
        ntfy_token=default("ntfy_token", ""),
        ntfy_include_job_name=bool(default("ntfy_include_job_name", False)),
    )
    parser.set_defaults(
        ha_mqtt_enabled=bool(default("ha_mqtt_enabled", False)),
        ha_mqtt_host=default("ha_mqtt_host", ""),
        ha_mqtt_port=default("ha_mqtt_port", 1883),
        ha_mqtt_username=default("ha_mqtt_username", ""),
        ha_mqtt_password=default("ha_mqtt_password", ""),
        ha_mqtt_tls=bool(default("ha_mqtt_tls", False)),
    )
    parser.set_defaults(
        ha_energy_enabled=bool(default("ha_energy_enabled", False)),
        ha_energy_url=default("ha_energy_url", ""),
        ha_energy_entity_id=default("ha_energy_entity_id", ""),
        ha_energy_token=default("ha_energy_token", ""),
        ha_energy_rate=default("ha_energy_rate", ""),
        ha_energy_currency=default("ha_energy_currency", ""),
    )
    parser.set_defaults(history_retention_days=default("history_retention_days", 180))
    parser.set_defaults(telemetry_retention_days=default("telemetry_retention_days", 30))
    parser.set_defaults(telemetry_max_mb=default("telemetry_max_mb", 32))
    parser.add_argument(
        "--log-level", choices=("DEBUG", "INFO", "WARNING", "ERROR"), default=default("log_level", "INFO")
    )
    parser.add_argument("--language", choices=("ru", "en"), default=default("language", "ru"), help="язык интерфейса")
    parser.add_argument(
        "--backend",
        choices=("auto", "direct", "service"),
        default="auto",
        help="источник телеметрии: фоновая служба, прямое подключение или автоматический выбор",
    )
    # The token is deliberately not a CLI option: it is loaded from Secret
    # Service/environment by the configuration layer.  Keep it on the
    # namespace so main() can pass the complete CONFIG_KEYS mapping through
    # config_from_mapping().
    parser.set_defaults(cloud_token=default("cloud_token", ""))
    return parser


def main(
    *,
    read_timelines: Callable[..., Any] = read_completed_timelines,
    timeline_path: Callable[[], Path] = default_timeline_path,
    frontend_factory: Callable[..., Any] | None = None,
    gtk_loader: Callable[[], tuple[Any, ...]] | None = None,
    setup_desktop_identity: Callable[..., None] | None = None,
    icon_profile: Callable[[str], Any] | None = None,
    launcher_connect: Callable[..., Any] | None = None,
    overview_factory: Callable[..., Any] | None = None,
) -> None:
    local_history_requested = any(
        argument
        in {
            "--export-history",
            "--export-report",
            "--export-xlsx",
            "--history-summary",
            "--eta-replay",
            "--backup-data",
            "--inspect-backup",
            "--restore-data",
            "--import-material-usage",
            "--extract-preview",
            "--inspect-3mf",
            "--validate-3mf",
            "--support-bundle",
            "--discover-printers",
            "--drying-profile-add",
            "--drying-profile-list",
            "--drying-profile-remove",
            "--drying-reminder-set",
            "--drying-record",
            "--drying-reminder-remove",
            "--drying-reminder-list",
            "--maintenance-set",
            "--maintenance-done",
            "--maintenance-remove",
            "--maintenance-list",
        }
        or argument.startswith(
            (
                "--export-history=",
                "--export-report=",
                "--export-xlsx=",
                "--backup-data=",
                "--inspect-backup=",
                "--restore-data=",
                "--extract-preview=",
                "--inspect-3mf=",
                "--validate-3mf=",
                "--support-bundle=",
                "--discover-printers=",
                "--import-material-usage=",
                "--drying-profile-remove=",
                "--drying-record=",
                "--drying-reminder-remove=",
                "--maintenance-done=",
                "--maintenance-remove=",
            )
        )
        or argument
        in {
            "--spool-list",
            "--spool-ledger",
            "--spool-add",
            "--spool-set-weight",
            "--spool-stock-in",
            "--spool-stock-out",
            "--spool-assign",
            "--spool-assign-prompt",
            "--spool-assign-external",
            "--spool-assign-external-prompt",
            "--spool-unassign-external",
            "--spool-unassign",
            "--spool-labels",
        }
        or argument.startswith(
            (
                "--spool-list=",
                "--spool-ledger=",
                "--spool-add=",
                "--spool-set-weight=",
                "--spool-stock-in=",
                "--spool-stock-out=",
                "--spool-assign=",
                "--spool-assign-prompt=",
                "--spool-assign-external=",
                "--spool-unassign=",
                "--spool-labels=",
            )
        )
        for argument in sys.argv[1:]
    )
    demo_requested = "--demo" in sys.argv[1:]
    parser = build_parser(stored={} if local_history_requested else None, isolated=demo_requested)
    args = parser.parse_args()
    camera_was_explicit = "--camera" in sys.argv[1:] or "--no-camera" in sys.argv[1:]
    if not camera_was_explicit:
        args.camera = args.cloud_camera if args.mode == "cloud" else args.lan_camera
    if args.demo:
        from gtk_demo import run_demo

        run_demo(args)
        return
    if (args.files_search or args.files_sort or args.files_descending) and not args.list_files:
        parser.error("--files-* используются вместе с --list-files")
    if args.preview_output and not args.extract_preview:
        parser.error("--preview-output используется вместе с --extract-preview")
    if args.spool_reason and not (args.spool_set_weight or args.spool_stock_in or args.spool_stock_out):
        parser.error("--spool-reason используется вместе с командой корректировки/поступления/списания")
    if (
        any((args.drying_profile_brand, args.drying_profile_sku, args.drying_profile_notes))
        and not args.drying_profile_add
    ):
        parser.error("--drying-profile-brand/sku/notes используются вместе с --drying-profile-add")
    if any(
        (
            args.history_since,
            args.history_until,
            args.history_outcome,
            args.history_material,
            args.history_printer,
            args.history_job,
        )
    ) and not (
        args.export_history is not None
        or args.export_report is not None
        or args.export_xlsx is not None
        or args.history_summary
    ):
        parser.error("фильтры --history-* используются вместе с экспортом истории или --history-summary")
    if args.report_3mf and args.export_report is None and args.export_xlsx is None:
        parser.error("--report-3mf используется вместе с --export-report или --export-xlsx")
    if (args.restore_components or args.restore_confirm) and not args.restore_data:
        parser.error("--restore-components и --restore-confirm используются только вместе с --restore-data")

    if args.eta_replay:
        metrics = replay_completed_timelines(read_timelines(timeline_path()))
        print(json.dumps(metrics.as_dict(), ensure_ascii=False, indent=2))
        return

    def archive_preview_json(inspection: Any) -> dict[str, Any]:
        return {
            "format_version": inspection.format_version,
            "created_at": inspection.created_at,
            "components": [
                {
                    "key": item.key,
                    "files": item.file_count,
                    "archive_bytes": item.size_bytes,
                    "replace_existing": item.replace_count,
                    "remove_existing": item.remove_count,
                }
                for item in inspection.components
            ],
        }

    if args.backup_data:
        try:
            archive_path = create_archive(Path(args.backup_data).expanduser())
            print(
                json.dumps(
                    {"archive": str(archive_path), "bytes": archive_path.stat().st_size, "mode": "0600"},
                    ensure_ascii=False,
                    indent=2,
                )
            )
        except (ArchiveError, OSError) as exc:
            parser.error(f"не удалось создать архив личных данных: {exc}")
        return
    if args.inspect_backup:
        try:
            inspection = inspect_archive(Path(args.inspect_backup).expanduser())
        except (ArchiveError, OSError) as exc:
            parser.error(f"архив личных данных не прошёл проверку: {exc}")
        print(json.dumps(archive_preview_json(inspection), ensure_ascii=False, indent=2))
        return
    if args.restore_data:
        try:
            inspection = inspect_archive(Path(args.restore_data).expanduser())
        except (ArchiveError, OSError) as exc:
            parser.error(f"архив личных данных не прошёл проверку: {exc}")
        components = None
        if args.restore_components:
            components = tuple(
                dict.fromkeys(item.strip() for item in args.restore_components.split(",") if item.strip())
            )
            unknown = set(components) - set(inspection.component_keys)
            if unknown:
                parser.error("архив не содержит разделы: " + ", ".join(sorted(unknown)))
        print(json.dumps(archive_preview_json(inspection), ensure_ascii=False, indent=2))
        if not args.restore_confirm:
            if not sys.stdin.isatty():
                parser.error("для восстановления без интерактивного терминала укажите --restore-confirm")
            confirmation = input("Для применения изменений введите RESTORE: ").strip()
            if confirmation != "RESTORE":
                print("Восстановление отменено")
                return
        try:
            result = restore_archive(Path(args.restore_data).expanduser(), components=components)
        except (ArchiveError, OSError) as exc:
            parser.error(f"не удалось восстановить личные данные: {exc}")
        print(
            json.dumps(
                {
                    "restored_components": result.components,
                    "replaced_files": result.replaced_files,
                    "removed_files": result.removed_files,
                    "rollback_snapshot": str(result.rollback_snapshot),
                    "restart_required": True,
                    "cloud_token_restored": False,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return

    def history_date(value: str | None, *, end: bool = False) -> datetime | None:
        if value is None:
            return None
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            parser.error(f"неверная дата {value!r}; используйте YYYY-MM-DD или ISO datetime")
        if len(value) == 10:
            parsed = parsed.replace(
                hour=23 if end else 0,
                minute=59 if end else 0,
                second=59 if end else 0,
                microsecond=999999 if end else 0,
            )
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed

    range_start = history_date(args.history_since)
    range_end = history_date(args.history_until, end=True)
    if range_start is not None and range_end is not None and range_start > range_end:
        parser.error("--history-since не может быть позже --history-until")

    def selected_history() -> tuple[PrintRecord, ...]:
        return filter_history_records(
            read_history_records(),
            since=range_start,
            until=range_end,
            outcome=args.history_outcome or "",
            material=args.history_material or "",
            printer=args.history_printer or "",
            job=args.history_job or "",
        )

    def selected_usage_imports() -> tuple[dict[str, Any], ...]:
        try:
            records = read_usage_imports()
        except (OSError, ValueError) as exc:
            parser.error(f"не удалось прочитать импортированный расход: {exc}")
        return filter_usage_imports(
            records,
            since=range_start,
            until=range_end,
            material=args.history_material or "",
            printer=args.history_printer or "",
            job=args.history_job or "",
        )

    if args.import_material_usage:
        try:
            result = import_usage_csv(Path(args.import_material_usage))
        except (OSError, ValueError, UnicodeError) as exc:
            parser.error(f"не удалось импортировать расход по материалам: {exc}")
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return

    if args.export_history is not None:
        records = selected_history()
        if args.export_history == "-":
            write_history_csv(records, sys.stdout)
        else:
            try:
                export_history_csv(Path(args.export_history), records)
            except (OSError, ValueError) as exc:
                parser.error(f"не удалось сохранить CSV: {exc}")
        return
    if args.export_report is not None:
        records = selected_history()
        try:
            project_estimates = tuple(inspect_3mf_statistics(Path(value)) for value in args.report_3mf or ())
            export_history_pdf(
                Path(args.export_report),
                records,
                language=args.language,
                spool_events=spool_event_rows(records, language=args.language),
                project_estimates=project_estimates,
            )
        except ModuleNotFoundError as exc:
            parser.error(f"PDF-отчет требует optional extra reports: pip install '.[reports]' ({exc.name})")
        except (OSError, ValueError, RuntimeError) as exc:
            parser.error(f"не удалось сформировать PDF-отчет: {exc}")
        return
    if args.export_xlsx is not None:
        records = selected_history()
        try:
            project_estimates = tuple(inspect_3mf_statistics(Path(value)) for value in args.report_3mf or ())
            export_history_xlsx(
                Path(args.export_xlsx),
                records,
                language=args.language,
                spool_events=spool_event_rows(records, language=args.language),
                project_estimates=project_estimates,
            )
        except ModuleNotFoundError as exc:
            parser.error(f"XLSX-экспорт требует optional extra xlsx: pip install '.[xlsx]' ({exc.name})")
        except (OSError, ValueError, RuntimeError) as exc:
            parser.error(f"не удалось сформировать XLSX-книгу: {exc}")
        return
    if args.history_summary:
        summary = summarize_history(selected_history())
        imported_usage = summarize_imported_usage(selected_usage_imports())
        summary["imported_material_usage"] = imported_usage
        if args.history_summary_format == "csv":
            write_history_summary_csv(summary, sys.stdout, imported_usage)
        else:
            print(json.dumps(summary, ensure_ascii=False, indent=2))
        return
    if args.drying_profile_add:
        material, temperature, duration, source = args.drying_profile_add
        try:
            profile = add_profile(
                material,
                float(temperature.replace(",", ".")),
                float(duration.replace(",", ".")),
                source=source,
                manufacturer=args.drying_profile_brand,
                sku=args.drying_profile_sku,
                notes=args.drying_profile_notes,
            )
        except (ValueError, OSError, TypeError) as exc:
            parser.error(f"не удалось сохранить профиль сушки: {exc}")
        print(json.dumps(profile, ensure_ascii=False, indent=2))
        return
    if args.drying_profile_list:
        print(json.dumps(list_profiles(), ensure_ascii=False, indent=2))
        return
    if args.drying_profile_remove:
        try:
            removed = remove_profile(args.drying_profile_remove)
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось удалить профиль сушки: {exc}")
        print(json.dumps(removed, ensure_ascii=False, indent=2))
        return
    if args.drying_reminder_set:
        identifier, days = args.drying_reminder_set
        try:
            spool = find_spool(identifier)
            reminder = set_drying_reminder(spool["id"], float(days.replace(",", ".")))
        except (ValueError, OSError, TypeError) as exc:
            parser.error(f"не удалось сохранить напоминание о сушке: {exc}")
        print(json.dumps(reminder, ensure_ascii=False, indent=2))
        return
    if args.drying_record:
        try:
            spool = find_spool(args.drying_record)
            reminder = record_spool_drying(spool["id"])
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось записать сушку катушки: {exc}")
        print(json.dumps(reminder, ensure_ascii=False, indent=2))
        return
    if args.drying_reminder_remove:
        try:
            spool = find_spool(args.drying_reminder_remove)
            reminder = remove_drying_reminder(spool["id"])
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось отменить напоминание о сушке: {exc}")
        print(json.dumps(reminder, ensure_ascii=False, indent=2))
        return
    if args.drying_reminder_list:
        print(json.dumps(list_drying_reminders(list_spools()), ensure_ascii=False, indent=2))
        return
    if args.maintenance_set:
        component, hours = args.maintenance_set
        try:
            schedule = set_interval(
                component,
                float(hours.replace(",", ".")),
                printer_key=args.ip,
            )
        except (ValueError, OSError, TypeError) as exc:
            parser.error(f"не удалось сохранить интервал обслуживания: {exc}")
        print(json.dumps(schedule, ensure_ascii=False, indent=2))
        return
    if args.maintenance_done:
        try:
            schedule = record_service(args.maintenance_done, printer_key=args.ip)
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось записать обслуживание: {exc}")
        print(json.dumps(schedule, ensure_ascii=False, indent=2))
        return
    if args.maintenance_remove:
        try:
            schedule = remove_interval(args.maintenance_remove, printer_key=args.ip)
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось удалить интервал обслуживания: {exc}")
        print(json.dumps(schedule, ensure_ascii=False, indent=2))
        return
    if args.maintenance_list:
        print(
            json.dumps(
                maintenance_status(printer_key=args.ip),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if args.spool_list:
        records = read_history_records(printer_history_path(args.ip)) if args.ip else read_history_records()
        output = list_spools(
            records=records,
            printer_key=args.ip,
            low_threshold_grams=args.spool_low_threshold_grams,
        )
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return
    if args.spool_ledger:
        try:
            print(json.dumps(spool_events(args.spool_ledger), ensure_ascii=False, indent=2))
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось прочитать журнал катушки: {exc}")
        return
    if args.spool_add:
        try:
            spool = add_spool(
                args.spool_add[0],
                args.spool_add[1],
                remaining_grams=args.spool_remaining,
                diameter_mm=args.filament_diameter,
                density_g_cm3=args.spool_density,
                manufacturer=args.spool_material_brand,
                sku=args.spool_sku,
                notes=args.spool_notes,
                full_filament_grams=args.spool_full,
                empty_spool_grams=args.spool_empty,
                purchase_price=args.spool_price,
                currency=args.spool_currency,
            )
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось добавить катушку: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_set_weight:
        try:
            spool_id, grams = args.spool_set_weight
            remaining = float(grams.replace(",", "."))
            spool = adjust_spool_weight(
                spool_id,
                remaining,
                reason=args.spool_reason,
                printer_key=args.ip,
            )
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось скорректировать остаток катушки: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_stock_in or args.spool_stock_out:
        operation = args.spool_stock_in or args.spool_stock_out
        try:
            amount = float(operation[1].replace(",", "."))
            spool = change_spool_stock(
                operation[0],
                amount,
                receive=bool(args.spool_stock_in),
                reason=args.spool_reason,
                printer_key=args.ip,
            )
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось записать операцию с филаментом: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_assign:
        try:
            spool_id, unit_text, slot_text = args.spool_assign
            spool = assign_spool(
                spool_id,
                int(unit_text),
                int(slot_text),
                read_history_records(printer_history_path(args.ip)) if args.ip else read_history_records(),
                printer_key=args.ip,
            )
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось назначить катушку: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_assign_external or args.spool_assign_external_prompt:
        try:
            spool_id = args.spool_assign_external
            if args.spool_assign_external_prompt:
                print("Сканируйте или введите ID катушки для внешнего держателя: ", end="", file=sys.stderr, flush=True)
                spool_id = input().strip()
            if not spool_id:
                raise ValueError("spool ID is empty")
            records = read_history_records(printer_history_path(args.ip)) if args.ip else read_history_records()
            spool = assign_external_spool(spool_id, records, printer_key=args.ip)
        except (ValueError, OSError, EOFError) as exc:
            parser.error(f"не удалось назначить катушку внешнему держателю: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_assign_prompt:
        try:
            unit, slot = map(int, args.spool_assign_prompt)
            print("Сканируйте или введите ID катушки: ", end="", file=sys.stderr, flush=True)
            spool_id = input().strip()
            if not spool_id:
                raise ValueError("spool ID is empty")
            records = read_history_records(printer_history_path(args.ip)) if args.ip else read_history_records()
            spool = assign_spool(spool_id, unit, slot, records, printer_key=args.ip)
        except (ValueError, OSError, EOFError) as exc:
            parser.error(f"не удалось назначить катушку: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_unassign:
        try:
            unit, slot = map(int, args.spool_unassign)
            records = read_history_records(printer_history_path(args.ip)) if args.ip else read_history_records()
            spool = unassign_spool(unit, slot, records, printer_key=args.ip)
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось снять катушку со слота: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_unassign_external:
        try:
            spool = unassign_external_spool(printer_key=args.ip)
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось снять катушку с внешнего держателя: {exc}")
        print(json.dumps(spool, ensure_ascii=False, indent=2))
        return
    if args.spool_labels:
        if len(args.spool_labels) < 2:
            parser.error("--spool-labels требует имя HTML-файла и хотя бы один ID катушки")
        destination, *identifiers = args.spool_labels
        try:
            write_labels_html(tuple(identifiers), Path(destination))
        except (ValueError, OSError, ImportError) as exc:
            parser.error(f"не удалось создать этикетки: {exc}")
        print(str(Path(destination).expanduser()))
        return
    if args.extract_preview:
        source = Path(args.extract_preview).expanduser()
        destination = Path(args.preview_output).expanduser() if args.preview_output else source.with_suffix(".png")
        if not extract_3mf_preview(source, destination):
            parser.error("не удалось найти допустимую PNG-миниатюру в 3MF")
        print(destination)
        return
    if args.inspect_3mf:
        print(json.dumps(inspect_3mf_statistics(Path(args.inspect_3mf).expanduser()), ensure_ascii=False, indent=2))
        return
    if args.validate_3mf:
        print(json.dumps(validate_3mf_structure(Path(args.validate_3mf).expanduser()), ensure_ascii=False, indent=2))
        return
    if args.support_bundle is not None:
        if args.support_bundle == "auto":
            stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
            destination = Path.cwd() / f"kobra-support-{stamp}.zip"
        else:
            destination = Path(args.support_bundle)
        try:
            print(create_support_bundle(destination))
        except (OSError, ValueError) as exc:
            parser.error(f"не удалось создать архив диагностики: {exc}")
        return
    if args.discover_printers is not None:
        try:
            candidates = discover_printers(args.discover_printers)
        except Exception as exc:
            parser.error(f"не удалось обнаружить принтеры ({type(exc).__name__})")
        print(
            json.dumps(
                {
                    "method": "mDNS/DNS-SD only",
                    "candidates_are_verified": False,
                    "printers": [
                        {
                            "name": item.name,
                            "service_type": item.service_type,
                            "addresses": list(item.addresses),
                            "port": item.port,
                        }
                        for item in candidates
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if args.spool_set:
        try:
            unit, slot = int(args.spool_set[0]), int(args.spool_set[1])
            remaining = float(args.spool_set[2].replace(",", "."))
            set_spool_baseline(
                unit,
                slot,
                remaining,
                printer_key=args.ip,
                density_g_cm3=args.spool_density,
                diameter_mm=args.filament_diameter,
            )
        except (ValueError, OSError) as exc:
            parser.error(f"не удалось сохранить остаток катушки: {exc}")
        print(
            json.dumps(
                {
                    "ace_unit": unit,
                    "slot": slot,
                    "remaining_grams": remaining,
                    "density_g_cm3": args.spool_density,
                    "diameter_mm": args.filament_diameter,
                },
                ensure_ascii=False,
            )
        )
        return
    if args.spool_density is not None and not args.spool_set:
        if not args.spool_add:
            parser.error("--spool-density используется вместе с --spool-set или --spool-add")
    if args.spool_remaining != 1000.0 and not args.spool_add:
        parser.error("--spool-remaining используется вместе с --spool-add")
    if (args.spool_full is not None or args.spool_empty is not None) and not args.spool_add:
        parser.error("--spool-full и --spool-empty используются вместе с --spool-add")
    if (args.spool_price is not None or args.spool_currency) and not args.spool_add:
        parser.error("--spool-price и --spool-currency используются вместе с --spool-add")
    if (args.spool_material_brand or args.spool_sku or args.spool_notes) and not args.spool_add:
        parser.error("параметры --spool-material-brand, --spool-sku и --spool-notes используются вместе с --spool-add")
    if args.spool_summary:
        records = read_history_records(printer_history_path(args.ip)) if args.ip else read_history_records()
        print(
            json.dumps(
                spool_summary(
                    records,
                    printer_key=args.ip,
                    low_threshold_grams=args.spool_low_threshold_grams,
                ),
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    if args.camera_snapshot:
        if not args.camera_url:
            parser.error("укажите локальный URL через --camera-url или настройку KOBRA_CAMERA_URL")
        try:
            capture_camera_snapshot(args.camera_url, Path(args.camera_snapshot))
        except Exception as exc:
            parser.error(f"не удалось сохранить кадр камеры: {type(exc).__name__}")
        print(Path(args.camera_snapshot).expanduser())
        return
    try:
        config = config_from_mapping({key: getattr(args, key) for key in CONFIG_KEYS})
        for key in CONFIG_KEYS:
            setattr(args, key, getattr(config, key))
    except (AttributeError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    if args.list_files:
        if args.mode != "lan":
            parser.error("--list-files доступен только в LAN-режиме")
        if not args.ip:
            parser.error("укажите --ip принтера для --list-files")
        try:
            files = asyncio.run(list_printer_files(args.ip, search=args.files_search or ""))
            files = filter_sort_file_records(
                files,
                search=args.files_search or "",
                sort_by=args.files_sort or "name",
                descending=args.files_descending,
            )
            print(format_file_catalog(files))
        except Exception as exc:
            parser.error(f"не удалось получить список файлов принтера: {exc}")
        return
    if args.list_cloud_files or args.sync_cloud_history:
        if args.mode != "cloud":
            parser.error("--list-cloud-files и --sync-cloud-history требуют --mode cloud")
        if not args.cloud_token:
            parser.error("для Cloud-действия настройте Cloud-токен в параметрах подключения")

        async def cloud_read_action() -> tuple[list[dict[str, Any]], str, str]:
            from anycubic_cloud_api import AnycubicAuthMode, AnycubicMQTTAPI

            auth_modes = {
                "web": AnycubicAuthMode.WEB,
                "slicer": AnycubicAuthMode.SLICER,
                "android": AnycubicAuthMode.ANDROID,
            }
            timeout = aiohttp.ClientTimeout(total=30)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                api = AnycubicMQTTAPI(
                    session=session,
                    cookie_jar=aiohttp.CookieJar(),
                    auth_token=args.cloud_token,
                    auth_mode=auth_modes[args.cloud_auth_mode],
                    region=args.cloud_region,
                )
                if not await api.check_api_tokens():
                    raise RuntimeError("Cloud token is invalid or expired")
                if args.list_cloud_files:
                    files = await fetch_cloud_files(api)
                    return [item.as_public_dict() for item in files], "", ""
                printers = await api.list_my_printers(ignore_init_errors=True)
                selector = CloudMonitor(
                    token=args.cloud_token,
                    auth_mode=args.cloud_auth_mode,
                    region=args.cloud_region,
                    printer_id=args.cloud_printer_id,
                    printer_name=args.cloud_printer_name,
                    poll=args.poll,
                    publish=lambda _snapshot: None,
                    stop_event=threading.Event(),
                )
                printer = selector._select_printer(printers)
                records = await fetch_completed_cloud_records(api, printer)
                return [asdict(item) for item in records], str(pick(printer, "name", default="Anycubic printer")), ""

        try:
            from dataclasses import asdict
            import aiohttp

            records, printer_name, _ = asyncio.run(cloud_read_action())
            if args.list_cloud_files:
                print(json.dumps(records, ensure_ascii=False, indent=2))
                return
            store = PrintHistoryStore(retention_days=args.history_retention_days)
            existing_ids = {item.record_id for item in store.records}
            for value in records:
                record = PrintRecord.from_mapping(value)
                if record is not None:
                    store.add(record)
            added = sum(1 for value in records if value.get("record_id") not in existing_ids)
            print(
                json.dumps(
                    {
                        "source": "Anycubic Cloud",
                        "printer": printer_name,
                        "fetched_completed_records": len(records),
                        "added_records": added,
                        "already_present": len(records) - added,
                        "history_page_limit": MAX_CLOUD_HISTORY_PAGES,
                        "coverage": {
                            "cloud_record_ids": "stable printer and project IDs",
                            "start_time": "not exposed by the public project model",
                            "print_duration": "unknown",
                            "material_usage": "unknown; slicer estimates are not imported",
                        },
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
        except Exception as exc:
            parser.error(f"не удалось выполнить Cloud-действие: {redact_message(exc, args.cloud_token)}")
        return
    logging.basicConfig(level=getattr(logging, args.log_level), format="%(asctime)s %(levelname)s %(message)s")
    if not 0.25 <= args.opacity <= 1:
        parser.error("--opacity должен быть от 0.25 до 1.0")
    if args.poll < 1:
        parser.error("--poll должен быть не меньше 1 секунды")
    additional_ips = list(dict.fromkeys(ip.strip() for ip in args.additional_ip if ip.strip()))
    if additional_ips and args.mode != "lan":
        parser.error("--additional-ip доступен только в LAN-режиме")
    if additional_ips and not args.ip:
        parser.error("укажите основной --ip вместе с --additional-ip")
    if args.ip in additional_ips:
        parser.error("--ip и --additional-ip должны указывать разные принтеры")
    if any(
        item is None for item in (frontend_factory, gtk_loader, setup_desktop_identity, icon_profile, launcher_connect)
    ):
        from desktop_integration import UnityLauncherProgress, desktop_icon_profile
        from kobra_osd import GtkOSD, configure_desktop_identity, load_gtk_modules

        frontend_factory = frontend_factory or GtkOSD
        gtk_loader = gtk_loader or load_gtk_modules
        setup_desktop_identity = setup_desktop_identity or configure_desktop_identity
        icon_profile = icon_profile or desktop_icon_profile
        launcher_connect = launcher_connect or UnityLauncherProgress.connect
    saved_profiles = load_saved_printer_profiles()
    profiles = build_runtime_profiles(args, tuple(additional_ips), saved_profiles)
    for profile in profiles:
        if args.backend == "auto":
            profile.args.backend = "service" if collector_socket_path(profile.profile_id).exists() else "direct"
        else:
            profile.args.backend = args.backend
    if args.mode == "cloud" and args.camera:
        required_camera_modules = ("anycubic_cloud_api", "anycubic_cloud_client", "aiortc")
        if any(importlib.util.find_spec(module) is None for module in required_camera_modules):
            parser.error("Cloud-видео требует установку extra: pip install 'kobra-s1-osd[cloud,cloud-camera]'")
    if args.mode == "cloud" and args.camera and any(profile.args.backend == "service" for profile in profiles):
        parser.error("Cloud-камера требует --backend direct; collector пока не передаёт Cloud-видеопоток в OSD")
    _, gdk, _, glib, _, _ = gtk_loader()
    app_profile = icon_profile(args.icon_model)
    setup_desktop_identity(glib, args.icon_model, gdk)
    launcher_progress = launcher_connect(glib, app_profile.application_id)
    apps = []
    try:
        for profile in profiles:
            apps.append(
                frontend_factory(
                    profile.args,
                    history_path=profile.history_path,
                    launcher_progress=launcher_progress,
                    start_hidden=profile.is_saved,
                    fleet_managed=bool(saved_profiles),
                )
            )
    except Exception:
        for app in apps:
            app.close()
        raise
    overview = None
    if saved_profiles:
        if overview_factory is None:
            from gtk_fleet_overview import GtkFleetOverview

            overview_factory = GtkFleetOverview

        def remove_saved_profile(profile_id: str) -> None:
            nonlocal saved_profiles
            updated_profiles = remove_saved_printer_profile(saved_profiles, profile_id)
            save_saved_printer_profiles(updated_profiles)
            saved_profiles = updated_profiles

        try:
            overview = overview_factory(
                profiles,
                apps,
                language=args.language,
                remove_profile=remove_saved_profile,
            )
        except Exception:
            for app in apps:
                app.close()
            raise
    try:
        apps[0].Gtk.main()
    except KeyboardInterrupt:
        # systemd's user unit intentionally uses SIGINT so workers have a
        # chance to stop their network and ffmpeg loops before exit.
        for app in apps:
            app.close()
        if overview is not None:
            overview.close()


if __name__ == "__main__":
    main()
