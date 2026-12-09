# Архитектура Kobra S1 OSD

## Текущий runtime

```text
GtkOSD
  └── WorkerController
        ├── telemetry.Monitor / telemetry.CloudMonitor
        │     └── domain.Snapshot → очередь GTK
  └── CameraStream
              └── PPM-кадр → очередь GTK
  └── PrintHistoryTracker → PrintHistoryStore (локальный JSON)
  └── spool_inventory.py (локальные оценки катушек по ACE-слоту)
  └── printer_files.py (разовый read-only LAN-каталог и локальные 3MF превью)
```

GTK является активным frontend. `legacy_tk.py` оставлен только для обратной
совместимости и не используется обычным запуском.

Границы, которые уже зафиксированы кодом:

- `config.py` отвечает за нормализацию, приоритеты и безопасное сохранение;
- `print_history.py` записывает только наблюдаемые переходы активной печати в
  отдельный owner-only файл истории с ограничением срока хранения и числа
  записей; хранит явные единицы расхода и последний наблюдавшийся ACE-слот;
  адреса, токены и сырые сетевые payload не сохраняются;
- `spool_inventory.py` хранит введённый владельцем остаток филамента отдельно
  от истории и списывает расход только при известном слоте и единице;
- `printer_files.py` выполняет отдельный read-only LAN-запрос локального
  каталога и извлекает миниатюры только из локально доступного sliced `.3mf`;
- `desktop_notifications.py` отправляет уведомления через freedesktop D-Bus и
  не требует Cinnamon или `notify-send`;
- `window_platform.py` отделяет запросы позиционирования и stacking для X11 от
  поведения Wayland-композитора;
- `domain.py` содержит Snapshot и чистые LAN/Cloud payload normalizers;
- `domain.py` сохраняет детальную фазу печати и нормализует ACE Pro drying/feed
  telemetry в локализуемые состояния для обоих frontends;
- `telemetry.py` наблюдает LAN reports до merge в `PrinterState`, сохраняет
  meaningful events, ошибки и bounded history для detail view; coverage matrix
  находится в `TELEMETRY_COVERAGE.md`;
- `localization.py` содержит отдельные словари RU/EN для HUD и настроек;
- `ui_tokens.py` содержит визуальные токены и аудит сетки;
- `camera.py` изолирует ffmpeg lifecycle и bounded PPM decoder;
- `camera.py` также может сохранить один ограниченный PNG-кадр по запросу;
- `window_platform.py` отделяет X11-запросы координат/stacking от поведения
  Wayland-композитора;
- позиционирование и запрос keep-above применяются в X11; в Wayland размещением
  и порядком окон управляет композитор;
- `telemetry.py` изолирует LAN/Cloud transport, reconnect backoff и не знает о
  GTK/Tk; ошибки наружу выходят как `NetworkError`, `AuthenticationError`,
  `DependencyError` или `PayloadError`, а последний сбой доступен через
  `last_error`;
- `observability.py` содержит bounded thread-safe counters для lifecycle и
  reconnect diagnostics;
- `worker_runtime.py` владеет поколением worker’ов, их состояниями и
  инвалидизацией устаревших callback’ов;
- `legacy_tk.py` содержит весь compatibility Tk frontend и загружается лениво;
- `kobra_osd.py` содержит GTK frontend и application bootstrap, а также
  re-export-ы для старых импортов. Domain normalizers находятся в `domain.py`;
  legacy Tk имена доступны через lazy compatibility exports.

## Lifecycle

```text
CREATED → STARTING → RUNNING
              │          │
              ├→ WAITING_CONFIG
              ├→ FAILED
              └────────→ STOPPING → STOPPED
```

Каждый запуск получает generation id. После `stop()` callback старого запуска
не может записать данные в новое UI-состояние, даже если сетевой запрос или
внешний процесс завершился позже.

## Проверки

- unit tests: `python -m pytest -q`;
- реальный GTK smoke: `xvfb-run -a python -m pytest -q tests/test_gtk_smoke.py`;
- форматирование и lint: `ruff format --check .`, `ruff check .`;
- пакетная проверка: `bash scripts/build-wheel.sh` (скрипт удаляет только
  сгенерированные `build/`, `dist/` и `*.egg-info` этого checkout перед сборкой);
- transport contracts: `python -m pytest -q tests/test_telemetry.py`;
- systemd contract: скопировать example в файл с расширением `.service`,
  заменить путь проекта и выполнить `systemd-analyze verify <unit>.service`.
- release smoke: установить wheel в чистый target-каталог с `--no-deps` и
  импортировать `kobra_osd` вместе с проверкой `APP_VERSION`.
