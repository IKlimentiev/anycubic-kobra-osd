# Технический аудит и backlog

Документ фиксирует состояние спринтов и отделяет проверки, которые можно
выполнить в checkout, от проверок, требующих реального рабочего стола или
принтера.

## Выполнено

### Sprint 0 — визуальный контракт

- [x] GTK-настройки получили явные читаемые размеры шрифтов 10–16 pt.
- [x] Общая палитра и геометрия вынесены в [VISUAL_STYLE.md](VISUAL_STYLE.md).
- [x] Сетка HUD получила машинный audit: границы, интервалы и отсутствие
  перекрытий проверяются тестом, включая защиту от новых overlapping blocks.
- [x] RU и EN-словарь настроек проверяется на полноту и отсутствие смешения
  языков.

### Sprint 1 — границы runtime

- [x] Snapshot и нормализаторы отделены от GTK/Tk.
- [x] LAN, Cloud и камера вынесены в отдельные адаптеры.
- [x] Worker generation инвалидирует устаревшие callback-и при reconnect или
  закрытии окна.
- [x] Настройки нормализуются, мигрируются и сохраняются атомарно с правами
  владельца.
- [x] Cloud-токен убран из CLI и очищается из диагностических сообщений.

### Sprint 2 — транспорт и эксплуатация

- [x] LAN contract-тесты покрывают handshake, publish состояния, disconnect и
  reconnect после сетевой ошибки.
- [x] Cloud contract-тест покрывает отказ токена без вывода секрета.
- [x] Ошибки транспорта классифицируются, сохраняются в `last_error` и
  попадают в bounded runtime metrics.
- [x] Добавлены contract-тесты systemd unit и списка модулей wheel.
- [x] CI запускает ruff, pytest, GTK smoke под Xvfb и сборку wheel.

## Следующие спринты

### Sprint 3 — acceptance на целевом окружении (P0)

- [x] Запустить GTK smoke в доступной X11/Cinnamon-сессии и проверить RU/EN
  screenshots: размеры текста, отступы, статусы, настройки, camera layout.
- [x] Проверить `systemctl --user enable --now` в пользовательской Cinnamon
  сессии и корректную остановку по SIGINT.
- [x] Выполнить live LAN-проверку на Kobra S1: handshake, состояние печати,
  ACE и реальный camera preview.
- [ ] Отдельно проверить обрыв сети и восстановление.
- [ ] При наличии Cloud-доступа отдельно проверить auth mode/region и выбор
  принтера по ID и имени.

### Sprint 4 — типизация и наблюдаемость (P1)

- [ ] Добавить pyright или mypy в dev extra после фиксации stubs для
  `anycubic-lan`, `anycubic-cloud-api` и PyGObject.
- [x] Вывести в debug-лог только агрегированные metrics без токенов и payload.
- [x] Добавить UI-индикатор причины stale data, не раскрывая сетевые секреты.

### Sprint 5 — камера и release hardening (P1)

- [x] Добавить fixture-тесты нескольких PPM-кадров, обрыва stdout и bounded
  PPM-заголовка.
- [x] Добавить reproducible installer user-systemd unit и CLI `--version` для
  контроля установленной версии.
- [x] Проверить импорт и `APP_VERSION` из wheel в чистом target-каталоге без
  исходников checkout.
- [x] Проверить реальные версии ffmpeg на целевой машине и нагрузку bounded
  очереди при 10 fps.
- [x] Собрать release checklist: wheel, clean install, user unit, rollback и
  сохранение настроек.

### Sprint 6 — полная телеметрия LAN/Cloud (P0)

- [x] Добавить read-only `scripts/telemetry_audit.py`: версия библиотеки,
  schema, redacted live state, callback completeness и Snapshot comparison.
- [x] Закрыть потери high-value LAN-полей: `has_chamber`, raw speed mode,
  previous/local job, camera URL, lights, peripherals, AI, channel hints,
  capability flags и значения external filament.
- [x] Зафиксировать намеренно отброшенные данные: upload URL и raw payload
  values; сохраняются безопасные envelope metadata и payload field names.
- [x] Составить матрицу покрытия источников в `TELEMETRY_COVERAGE.md`.
- [x] Сохранять meaningful raw LAN events до merge в `PrinterState`.
- [x] Добавить bounded history, unknown report visibility и коды ошибок
  принтера.
- [x] Расширить Snapshot данными chamber, fan, position, capabilities,
  firmware, status code, download progress и task metadata.
- [x] Сохранить полную ACE-модель: drying, feed, humidity, SKU, slot status,
  edit status и consumables.
- [x] Развести complete/cancelled/stopped/failed и неизвестные firmware phases.
- [x] Добавить GTK/Tk detail view по клику на статус или клавише `D`.
- [x] Добавить RU/EN labels, protocol fixtures и normalizer tests.
- [x] Выполнить пассивный live capture LAN без команд управления принтером.

### Sprint 7 — актуализация репозитория (P0)

- [x] Сверить команды документации и CI с реально поддерживаемым pytest CLI;
  удалён несуществующий флаг `--no-skips`.
- [x] Зафиксировать минимальную совместимую версию `anycubic-lan 0.1.3` в
  metadata и requirements.
- [x] Исключить `__pycache__` и bytecode из wheel после тестового прогона.
- [x] Добавить clean wheel builder, чтобы повторная локальная сборка не
  переиспользовала старый `build/lib`.
- [x] Исправить архитектурное описание модулей и уточнить, что наблюдаемый
  шрифт Cinnamon не является обязательной зависимостью.
- [x] Добавить контрактные проверки для локализации, CI-команд и packaging.
- [x] Уточнить systemd checklist: `systemd-analyze` проверяет копию example с
  обычным суффиксом `.service`.

### Sprint 8 — история печати (P1)

- [x] Добавить ограниченное локальное хранилище завершённых заданий с правами
  только владельца.
- [x] Записывать завершение, отмену или ошибку только после наблюдаемого
  активного задания, с именем, длительностью, расходом материала и прогрессом.
- [x] Добавить GTK-окно истории, сводку последней печати, значок часов и
  клавишу `H`.
- [x] Добавить выбор срока хранения и подтверждение перед очисткой истории.
- [x] Добавить локальный CSV-экспорт истории с owner-only правами файла.
- [x] Добавить JSON-сводку исходов и распознаваемой длительности печати.
- [x] Проверить RU/EN screenshots окна истории на временной записи, не меняя
  пользовательские данные.
- [ ] Проверить завершение, отмену и ошибку на целевом принтере в подходящее
  безопасное окно.

### Sprint 9 — дополнительные данные и функции (P1)

- [x] Добавить read-only LAN-команду списка локальных файлов `file/listLocal`.
- [x] Добавить извлечение PNG-миниатюры из локального sliced `.3mf`.
- [x] Добавить причины печатных событий для трёх известных кодов; неизвестные
  коды и сообщения принтера остаются без изменений.
- [x] Добавить системные уведомления о старте, паузе, возобновлении и исходе
  печати через freedesktop Notifications D-Bus.
- [x] Сгруппировать явные граммовые значения истории по материалу и ACE/слоту;
  сохранять LAN-расход как миллиметры, если плотность не задана.
- [x] Добавить ручной вес катушки и списание по граммам либо по длине с
  введённой плотностью и диаметром филамента.
- [x] Добавить сохранение одного кадра LAN-камеры в PNG.
- [x] Добавить отдельные окна LAN-мониторинга и историю для дополнительных
  принтеров.
- [ ] Проверить список файлов и уведомления на Kobra S1: устройство было
  недоступно из sandbox-сети, а локальный MQTT принимает одного клиента.
- [ ] Проверить RU/EN компоновку истории и нескольких окон в реальной
  Cinnamon/X11-сессии.

## Границы текущей доказательной базы

### Переносимость Linux desktop

- [x] Удалить Cinnamon из активного runtime и описать GTK3 как базовый Linux UI.
- [x] Перейти с `notify-send` на стандартный freedesktop Notifications D-Bus.
- [x] Добавить общий `.desktop`-ярлык, установку в меню и XDG autostart.
- [x] Не вызывать абсолютное перемещение/keep-above через GDK Wayland backend.
- [ ] Проверить Cinnamon, GNOME, KDE Plasma и XFCE на X11 и Wayland; текущая
  среда не предоставляет GUI-сессию для этой матрицы.
- [ ] Проверить установку ярлыка и уведомления на двух разных дистрибутивах.

Проект нацелен на Linux desktop с GTK3. Wayland-композитор может ограничивать
позицию и stacking; это зависит от среды. Windows/macOS пока не являются
поддерживаемыми целями. Python 3.13 требуется upstream-пакетом
`anycubic-lan`; у части дистрибутивов GTK/PyGObject поставляется только под
другую системную версию Python. Следующим шагом упаковки нужно проверить
Flatpak или другой комплект runtime, включающий согласованные Python, GTK3 и
PyGObject, прежде чем заявлять широкую переносимость установки.

Локальный checkout подтверждает unit/integration-контракты, lint и синтаксис:
последний прогон дал 91 passed и 1 GTK smoke skip, так как GTK не
инициализировался в pytest-процессе. 2026-12-09 отдельный запуск в доступной
X11-сессии дал реальные screenshots RU (camera layout) и EN (compact layout).
В тот же день выполнен пассивный LAN capture: принтер уже печатал, поэтому
физический network-failure recovery не проверялся. Cloud auth по-прежнему
требует токен и целевое окружение; контрактное восстановление после transient
handshake failure покрыто тестом.
