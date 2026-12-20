# Архитектура Kobra S1 OSD

## Текущий runtime

```text
cli.py: parse arguments, run non-GUI actions, assemble runtime profiles
  ├── printer_profiles.py: owner-private saved profiles and one isolated Namespace per device
  ├── GtkFleetOverview: read-only GTK status cards for saved connections
  └── GtkOSD (one frontend/window per profile)
        ├── PrinterSession
        │     └── WorkerController
        │           ├── telemetry.Monitor / telemetry.CloudMonitor
        │           │     └── domain.Snapshot → очередь GTK
        │           └── CameraStream → PPM-кадр → очередь GTK
        ├── PrintHistoryTracker → PrintHistoryStore (локальная SQLite)
        ├── PrintAnnotationStore → print-annotations.sqlite3 + print-attachments/
        └── TelemetryTimelineTracker → telemetry-timeline.sqlite3

CLI actions: cloud_history.py, support_bundle.py, printer_discovery.py,
             printer_files.py / Lib3MF validator, spool and maintenance tools
```

GTK — единственный frontend приложения.

## Background collector

```text
kobra-osd-collector (systemd --user, no GTK imports)
  ├── one PrinterSession per configured profile
  │     └── telemetry.Monitor / telemetry.CloudMonitor
  ├── PrintSessionRecorder
  │     ├── PrintHistoryStore → print-history*.sqlite3
  │     └── TelemetryTimelineStore → telemetry-timeline.sqlite3
  └── CollectorSnapshotServer → owner-private Unix socket

GtkOSD --backend=auto|service → CollectorSnapshotMonitor → normalized Snapshot
```

The collector is the only printer connection owner when installed. The GUI
connects to its owner-private socket and does not write service-owned checkpoints or
timeline samples. Without a running collector, the GUI uses its existing direct
mode and holds the same per-profile process lock; this prevents a service and a
standalone window from connecting to the printer at once. The service persists
the existing normalized print records and sparse active-print timeline. It does
not retain unfiltered MQTT payloads or accept general printer commands. The
collector does not stream video; when GTK has the camera setting enabled, IPC
allows only its camera-start request, and GTK opens the LAN video stream itself.
Printer controls remain unavailable in service mode. Socket messages are
versioned JSON snapshots and the narrow camera request under the owner's runtime
directory, protected by directory and socket permissions.

Границы, которые уже зафиксированы кодом:

- `config.py` отвечает за нормализацию, приоритеты и безопасное сохранение;
- `print_history.py` хранит наблюдаемые OSD переходы и явно импортированные
  Cloud-записи в owner-only SQLite: уникальный `record_id`, индексированное
  UTC-время сортировки, outcome, printer и source; добавление обновляет только
  одну строку, retention и лимит 500 применяются SQL-запросами. Старый JSON
  импортируется один раз и остаётся резервной копией. Источник, единицы расхода
  и последний наблюдавшийся ACE-слот сохраняются отдельно; адреса, токены и
  сырые сетевые payload не сохраняются. Активная сессия раз в 30 секунд
  сохраняется как checkpoint с хэшированным task identity и минимальным
  последним состоянием. После запуска он сверяется только со свежим подключённым
  снимком: стабильный ID продолжает сессию, совпавший terminal state восстанавливает
  исход, idle или смена задания дают явную запись `interrupted`. У этой записи нет
  финального расхода и физического spool ID; имя файла не используется как
  доказательство совпадения после рестарта;
- `print_annotations.py` хранит личные заметки и теги отдельно от телеметрии,
  а JPEG/PNG-копии — в owner-private каталоге. Ключ включает хэш области
  принтера и `record_id`; ограничены число фото, размер файла и общий объём.
  Истечение/очистка истории удаляет относящиеся к ней заметки и вложения;
- `telemetry_timeline.py` записывает нормализованную точку примерно раз в
  30 секунд активной подключённой печати в отдельную owner-only SQLite-базу.
  Ключи принтера и задания хэшируются, IP и task ID не сохраняются. Значения,
  которых не было в снимке, остаются `NULL`; единица расхода не конвертируется.
  Срок хранения и размер задаются отдельно от итоговой истории (по умолчанию
  30 дней и 32 МБ; максимум 100 000 точек). GTK связывает ряд с итоговой
  записью после завершения, показывает покрытие и пики, а разрыв более 45 секунд
  разрывает график. Job key сохраняется в checkpoint истории, поэтому наблюдение
  продолжается тем же рядом после перезапуска, а неполный ряд может получить
  outcome `interrupted`. База включена в проверяемый архив истории;
- `eta_estimator.py` вычисляет отдельный диапазон времени по свежим точкам
  прогресса: требует устойчивых сегментов, исключает подготовку, паузы и смену
  слоя из скорости, сбрасывается при новом задании/длинном разрыве и скрывает
  число при резком изменении скорости или отсутствии прогресса. Read-only
  replay завершённых F02-хронологий выдаёт только агрегированные покрытие и
  ошибки, не имена заданий или идентификаторы; принтерскую ETA он не заменяет;
- `cloud_history.py` по отдельной CLI-команде читает завершённые проекты и
  список Cloud-файлов через optional Cloud API. Данные проходят allowlist,
  Cloud job IDs задают стабильную дедупликацию, slicer estimates не становятся
  фактическим расходом;
- `local_store.py` централизует owner-only SQLite-коннекты и транзакционные
  записи катушек. База `spool-ledger.sqlite3` хранит слоты, катушки, назначения
  и события отдельными индексированными строками; изменения применяются
  транзакционными upsert/delete, журнал событий ограничен 1000 строками.
  Предыдущая таблица JSON-документов мигрируется при первом доступе, а старые
  JSON-файлы остаются и импортируются автоматически;
- `spoolman_import.py` выполняет ограниченный read-only GET Spoolman в worker
  thread. Совпадение использует SHA-256 отпечаток URL сервера и внешний spool
  ID; снимок остатка/цены хранит timestamp и provenance отдельно от ручного
  остатка, цены и журнала расхода локальной катушки. Импорт не отправляет API
  записи и не влияет на доступность локального каталога при сетевой ошибке;
- `home_assistant_mqtt.py` публикует только нормализованные status/progress/
  temperatures в отдельный MQTT-брокер. Уникальный ID устройства не раскрывает
  LAN IP; retained discovery повторяется после reconnect, LWT и таймер свежести
  обновляют availability. Клиент не подписывается на топики и не создаёт команд;
  пароль хранится только в Secret Service, а Paho загружается по optional extra;
- `printer_files.py` выполняет отдельный read-only LAN-запрос локального
  каталога, извлекает миниатюры и оценки только из локально доступного sliced
  `.3mf`, а Lib3MF загружает только при явном CLI-запросе валидации;
- `printer_discovery.py` использует optional `zeroconf` только для
  опубликованных mDNS/DNS-SD service records; он не сканирует подсеть и не
  подключается к найденным кандидатам;
- `support_bundle.py` собирает архив из allowlist диагностических полей без
  токенов, адресов, серийных номеров, истории и сетевых payload;
- `desktop_notifications.py` отправляет уведомления через freedesktop D-Bus и
  не требует Cinnamon или `notify-send`;
- `alert_rules.py` оценивает устойчивые pause/stale/temperature условия по
  нормализованному Snapshot, принимает только свежую телеметрию для паузы и
  температуры и ограничивает повторы cooldown; модуль не выполняет I/O и не
  отправляет команды принтеру, а GTK-слой локализует и отправляет уведомления;
- `desktop_theme.py` читает `color-scheme`, `accent-color` и `contrast` из XDG
  Desktop Portal, а фон и текст — из активной GTK3-темы; следит за изменениями
  темы во время работы и использует встроенную палитру как резерв;
- `window_platform.py` отделяет запросы позиционирования и stacking для X11 от
  поведения Wayland-композитора;
- `domain_models.py` содержит Snapshot и общие записи телеметрии/ACE, а
  `domain.py` — чистые LAN/Cloud payload normalizers;
- `domain.py` сохраняет детальную фазу печати и нормализует ACE Pro drying/feed
  telemetry в локализуемые состояния для обоих frontends;
- `telemetry.py` наблюдает LAN reports до merge в `PrinterState`, сохраняет
  meaningful events, ошибки и bounded history для detail view; coverage matrix
  находится в `TELEMETRY_COVERAGE.md`;
- `localization.py` содержит отдельные словари RU/EN для HUD и настроек;
- `tests/test_localization_contracts.py` проверяет совпадение ключей и полей
  форматирования RU/EN, не связывая словари с GUI;
- `ui_tokens.py` содержит визуальные токены и аудит сетки;
- `gtk_record_views.py` содержит независимые окна телеметрии, истории печати и
  каталога катушек; `kobra_osd.py` сохраняет их публичные реэкспорты;
- `camera.py` изолирует ffmpeg lifecycle и bounded PPM decoder; отдельный
  reader thread передаёт кадры через очередь ёмкостью один кадр, а трёхсекундный
  deadline останавливает и перезапускает зависший процесс;
- `camera.py` также может сохранить один ограниченный PNG-кадр по запросу;
- `timelapse.py` принимает PPM-кадры неблокирующей ограниченной очередью,
  сжимает их в JPEG до приватного staging-каталога вне истории, следит за
  квотой и свободным местом, останавливается после обрыва камеры и финализирует
  MP4 через уже установленный `ffmpeg`; при запуске чистит артефакты только
  завершившихся процессов. `gtk_timelapse.py` открывает и удаляет
  готовые файлы без связи с принтерским transport;
- `ntfy_push.py` отправляет выбранные события через `aiohttp` из отдельной
  фоновой очереди с ограничением частоты и без повторов; HTTPS обязателен,
  токен хранится в Secret Service, а имя задания передаётся только по выбору;
- `cloud_camera.py` принимает внешнее SDP offer, создаёт aiortc peer connection,
  возвращает SDP answer вызывающему signalling адаптеру и выдаёт ограниченные
  PPM-кадры через GTK callback-контракт. Модуль не открывает Cloud camera
  session и не хранит credentials; Cloud signalling transport остаётся
  внешним. Для этого выделен optional `cloud-camera` extra с aiortc/PyAV;
- `window_platform.py` отделяет X11-запросы координат/stacking от поведения
  Wayland-композитора;
- позиционирование и запрос keep-above применяются в X11; в Wayland размещением
  и порядком окон управляет композитор;
- `telemetry.py` изолирует LAN/Cloud transport, reconnect backoff и не знает о
  UI; ошибки наружу выходят как `NetworkError`, `AuthenticationError`,
  `DependencyError` или `PayloadError`, а последний сбой доступен через
  `last_error`; Cloud применяет MQTT callbacks при поддерживаемом типе токена,
  сохраняя API polling как начальную загрузку и резервное обновление. Cloud
  controls отправляются только через текущую свежую сессию; speed mode требует
  явной поддержки выбранного Cloud project;
- `observability.py` содержит bounded thread-safe counters для lifecycle и
  reconnect diagnostics;
- `worker_runtime.py` владеет поколением worker’ов, их состояниями и
  инвалидизацией устаревших callback’ов;
- `print_session_recorder.py` owns shared active-print checkpoint recovery and
  sparse timeline logic for GTK and the background collector;
- `collector_service.py` starts the headless per-profile telemetry runtime;
  `collector_ipc.py` exposes latest normalized snapshots and the camera-start
  request over a private local socket, and `collector_lock.py` prevents duplicate
  direct printer clients;
- `telemetry_runtime.py` registers shared domain normalizers without importing
  GTK, keeping the collector entry point usable on headless Linux;
- `printer_session.py` владеет одним `WorkerController`, readiness локальной
  камеры и метриками конкретного профиля; остановка сессии инвалидирует её
  callback’и и не затрагивает соседние окна;
- `printer_profiles.py` хранит именованные LAN/Cloud подключения в отдельном
  owner-private JSON без Cloud-токенов, выдаёт стабильные локальные profile IDs,
  независимые runtime Namespace-ы и пути истории для каждого устройства;
- `gtk_fleet_overview.py` проецирует независимые снимки устройств в общий
  read-only статусный экран. Карточка открывает только соответствующее окно
  OSD; групповых команд нет. Каталог катушек и напоминания обслуживания
  используют отдельную область хранения LAN IP или Cloud printer ID;
- `data_archive.py` включает файл профилей в раздел настроек резервной копии и
  проверяет его схему при восстановлении; заметки и фото относятся к отдельному
  компоненту `annotations`, который архивируется только по явному выбору.
  Токены остаются в общих настройках и не попадают в архив как часть профиля;
- `cli.py` содержит parser, командные действия и bootstrap. Console entry point
  запускает read-only CLI без импорта frontend; GTK-зависимости загружаются
  лениво только для запуска окон;
- `kobra_osd.py` содержит GTK frontend и сохраняет прежний script entry point и
  совместимые импорты parser/helper-функций. Он не хранит глобальное состояние
  флота. Domain normalizers находятся в `domain.py` и `domain_models.py`;
- `redaction.py` централизует удаление credentials из диагностических ошибок.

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
- типизация базовых domain records: `mypy`;
- property tests и локальное покрытие: `python -m pytest --cov`;
- пакетная проверка: `bash scripts/build-wheel.sh` (скрипт удаляет только
  сгенерированные `build/`, `dist/` и `*.egg-info` этого checkout перед сборкой);
- CI устанавливает хешированный набор зависимостей из `requirements-ci.lock`,
  собранный из extras `dev`, `gui`, `cloud`, `cloud-camera` и `home-assistant`
  в `pyproject.toml`;
  после этого ставит checkout editable без повторного разрешения зависимостей;
- transport contracts: `python -m pytest -q tests/test_telemetry.py`;
- systemd contract: скопировать example в файл с расширением `.service`,
  заменить путь проекта и выполнить `systemd-analyze verify <unit>.service`.
- release smoke: установить wheel в чистый target-каталог с `--no-deps` и
  импортировать `kobra_osd` вместе с проверкой `APP_VERSION`.
