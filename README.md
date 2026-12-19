# Anycubic OSD

[Русский](#русский) · [English](#english)

## Русский

**Компактный монитор Anycubic FDM-принтеров для Linux с GTK 3.** Он получает
телеметрию по LAN или через Anycubic Cloud и показывает ход печати,
температуры, ACE и локальную историю заданий. Управляющие команды отправляются
только по явному действию пользователя. Основная модель проекта — Kobra S1; поддержка
других моделей зависит от совместимости их протокола и полей телеметрии.
Проект распространяется по лицензии [MIT](LICENSE): использование,
изменение и распространение разрешены при сохранении уведомления о лицензии.

[English](#english)

## Скриншоты

Снимки интерфейса сделаны в GTK3. Основные окна OSD показаны в состоянии
ожидания подключения; записи истории — демонстрационные.

| OSD — русский | OSD — English |
| --- | --- |
| ![Русский экран мониторинга](screenshots/osd-ru.png) | ![English monitoring screen](screenshots/osd-en.png) |

| История печати — русский | Print history — English |
| --- | --- |
| ![Русская история печати](screenshots/history-ru.png) | ![English print history](screenshots/history-en.png) |

## Возможности

- LAN-телеметрия и Anycubic Cloud с MQTT-обновлениями, если они доступны для
  выбранного типа токена; API polling остаётся резервом;
- прогресс, ETA, имя файла, слои, температура сопла и стола, скорость и материал;
- состояние ACE и слотов филамента, если эти данные передаёт принтер;
- путь филамента ACEPRO через RDM и датчик головки, если ACEPRO доступен по
  Moonraker на порту 7125;
- локальное окно истории с результатом, длительностью и расходом материала;
- явный read-only импорт завершённых заданий и список файлов Anycubic Cloud;
- управление через Cloud API по свежему статусу принтера;
- каталог физических катушек с уникальными ID, привязкой к ACE/внешней подаче и
  печатными QR-этикетками;
- локальное превью камеры по LAN через `ffmpeg`;
- русский и английский интерфейс, прозрачное окно; положение и stacking
  зависят от display protocol и композитора;
- безопасное локальное хранение настроек и токена;
- SQLite-журнал истории и катушек с автоматическим переносом старых JSON-файлов;
- сбор sanitized архива диагностики и пассивное обнаружение DNS-SD;
- проверка структуры локального 3MF через optional Lib3MF.

Подготовительные фазы печати (разогрев, проверка, нарезка, выравнивание стола
и калибровка потока) выводятся отдельной строкой, а для ACE Pro отображаются
сушка, целевая температура, оставшееся время и влажность, если их отдаёт
принтер. Нажатие на статус или клавишу `D` открывает подробную телеметрию:
raw-фазы, ошибки принтера, chamber/fan/position, capabilities, полные данные
ACE и последние protocol events. Матрица покрытия источников находится в
[TELEMETRY_COVERAGE.md](TELEMETRY_COVERAGE.md).
Совместимость по моделям Anycubic и ограничения подтверждений описаны в
[PRINTER_COMPATIBILITY.md](PRINTER_COMPATIBILITY.md).

Визуальные токены и правила компоновки описаны в [VISUAL_STYLE.md](VISUAL_STYLE.md).
Цвета автоматически адаптируются к схеме XDG Desktop Portal и активной GTK3-теме;
для Cinnamon, GNOME и KDE/Qt схема рабочего стола доступна через установленный
portal-backend, если он предоставляет соответствующие настройки. Без портала
используются цвета GTK, затем встроенная палитра.
Границы runtime и lifecycle описаны в [ARCHITECTURE.md](ARCHITECTURE.md).
Правила разработки и отправки изменений находятся в [CONTRIBUTING.md](CONTRIBUTING.md).
Статус технического аудита — в [TECHNICAL_BACKLOG.md](TECHNICAL_BACKLOG.md),
проверки переноса и релиза — в [RELEASE_CHECKLIST.md](RELEASE_CHECKLIST.md).

> История появляется только для задания, активное состояние которого OSD успел
> увидеть. Задания, прошедшие целиком при закрытом приложении, не записываются.

## Требования

- Python 3.13+ (требование `anycubic-lan`);
- GTK 3 и PyGObject из системных пакетов дистрибутива Linux;
- для LAN: принтер с совместимым Anycubic LAN-протоколом и компьютер в одной
  сети; подтверждённая и предполагаемая совместимость перечислена в
  [матрице моделей](PRINTER_COMPATIBILITY.md);
- для cloud: токен Anycubic Cloud из уже выполненного входа в Anycubic Slicer
  Next, веб-версии или приложения.

На Manjaro GTK-зависимость устанавливается отдельно от виртуального окружения:

```bash
sudo pacman -S gtk3 python-gobject
```

На Debian/Ubuntu это обычно `sudo apt install gir1.2-gtk-3.0 python3-gi`.
Приложение использует GTK3/Pango для окна и системный PyGObject, даже если
сетевые зависимости установлены в `.venv`. Сейчас поддерживается Linux desktop;
Windows и macOS пока не являются целевыми платформами.
Версия PyGObject должна соответствовать версии Python, запускающей приложение;
если системный Python GTK bindings отличается от Python 3.13+, используйте
совместимое окружение или устанавливайте GUI extra (`.[gui]`) вместе с
системными GTK development libraries.
Облачный режим ставится отдельно как `.[cloud]`, пассивный поиск — как
`.[discovery]`, а проверка структуры 3MF — как `.[3mf]`.
Дополнительные библиотеки не входят в базовый набор: `discovery` использует
python-zeroconf под LGPL-2.1-or-later, `3mf` — Lib3MF под BSD-3-Clause; Cloud
extra отдельно содержит зависимость GPL-3.0-or-later.

## Запуск

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/python kobra_osd.py --ip 192.168.1.50
```

После установки доступна та же команда через entrypoint:

```bash
.venv/bin/kobra-osd --ip 192.168.1.50
```

В LAN-режиме OSD дополнительно выполняет только GET-запрос к
`http://<IP-принтера>:7125/server/ace/status`. Если установлен компонент
Moonraker из ACEPRO, верхняя линия блока ACE показывает положение филамента по
ACEPRO и датчикам RDM/головки. Если endpoint недоступен или датчиков нет,
положение остаётся неизвестным; базовая телеметрия Anycubic продолжает работать.
OSD не вызывает ACEPRO-команды и не меняет состояние принтера.

Без ACEPRO штатный блок показывает выбранный слот ACE, а при активной операции —
подачу или выгрузку. Эти сведения не подтверждают прохождение филамента через
хаб или экструдер: такие узлы подписаны как неизвестные и не продвигаются по
таймеру.

В окне подробностей телеметрии доступны графики температуры сопла/стола и
прогресса печати за текущий запуск приложения. Буфер ограничен 240 наблюдениями
(до 40 минут при штатном интервале); он не сохраняется на диск. Целевые
температуры показаны пунктиром, а отсутствие показаний оставляет разрывы.

Для локального GTK smoke-теста в CI или Xvfb установите дополнительную группу
`.venv/bin/pip install -e '.[dev,gui]'`. В обычной графической сессии Linux
достаточно системных GTK3/PyGObject пакетов.

Если нужен только runtime без инструментов разработки, используйте
`.venv/bin/pip install -r requirements.txt`.
Для Cloud установите дополнительный пакет `.venv/bin/pip install '.[cloud]'`
или `pip install -r requirements-cloud.txt`. Extra включает
`anycubic-cloud-api` под GPL-3.0-or-later; он не устанавливается базовой
командой.

Дополнительный extra `.[cloud-camera]` устанавливает aiortc/PyAV для разработки
медиамоста WebRTC. `cloud_camera.py` принимает SDP offer, возвращает SDP answer
вызывающему signalling адаптеру и передаёт полученные кадры в общий GTK preview.
Установленный Anycubic Cloud SDK не предоставляет camera signalling. Отдельная
community-интеграция реверс-инжинирила Agora по трафику Slicer и сообщает, что
последняя сессия забирает camera credentials. Это приложение не вызывает этот
недокументированный API; её GPL-3 реализацию нельзя включить в проект под MIT.
Локальный WebRTC мост остаётся изолированным прототипом.

Для запуска из меню приложений после установки выполните
`bash scripts/install-desktop-entry.sh`. Установщик добавляет отдельные ярлыки
Kobra S1 OSD, Kobra X OSD и Anycubic FDM OSD, чтобы панель могла показывать
значок выбранной модели. Выбирайте ярлык, соответствующий принтеру; при запуске
из командной строки тот же профиль задаётся через `--icon-model=kobra-s1`,
`--icon-model=kobra-x` или `--icon-model=anycubic`. Окна `--additional-ip`
остаются в группе выбранного профиля. Удалите три `.desktop` файла с ID
`io.github.kobra_s1_osd`, `io.github.kobra_s1_osd-kobra-x` и
`io.github.kobra_s1_osd-anycubic`, чтобы убрать ярлыки. Их ID помогают GNOME и
Plasma сопоставлять окна с ярлыками в Wayland.
Для автозапуска при входе в сессию используйте
`bash scripts/install-desktop-entry.sh --autostart`; ярлык будет записан в
`$XDG_CONFIG_HOME/autostart/io.github.kobra_s1_osd.desktop` (обычно
`~/.config/autostart/io.github.kobra_s1_osd.desktop`). Удалите этот файл, чтобы отключить
автозапуск.

Панель Cinnamon получает процент через libxapp; Plasma и некоторые панели и
доки (включая GNOME Dash-to-Dock) получают его через Unity LauncherEntry по
D-Bus. В обычной оболочке GNOME без расширения процент на значке не
поддерживается. Все варианты остаются необязательными: окно и мониторинг
работают и без этих API.

В X11 приложение запрашивает координаты и положение поверх окон. В Wayland
эти решения принадлежат композитору: он может выбрать положение сам, а режим
поверх окон нужно включить в настройках окна/композитора, если такая функция
доступна. Перетащить OSD можно за верхнюю область.

### Настройки в интерфейсе

Если запустить OSD без обязательных параметров, окно всё равно откроется. Нажмите
шестерёнку в его заголовке: там можно выбрать LAN или Cloud и сохранить все
параметры подключения и отображения. После кнопки «Сохранить и подключить» OSD
перезапустит мониторинг с новыми настройками.

Настройки сохраняются в `~/.config/kobra-osd/settings.json` на Linux (на Windows
и macOS используется системный каталог настроек). Файл создаётся с правами
только для владельца; токен в форме замаскирован и не выводится в лог.

После сохранения это становится постоянным профилем OSD: следующий запуск
командой `.venv/bin/python kobra_osd.py` автоматически использует последний
адрес принтера и остальные параметры. Кнопка «Отмена» конфигурацию не меняет.
Параметры командной строки и переменные окружения имеют приоритет только для
текущего запуска и не перезаписывают сохранённый профиль. Автосохранение
позиции окна обновляет только геометрию.

В **Дополнительно → Личные данные** можно создать закрытый ZIP-архив или
восстановить выбранные разделы. Перед записью приложение проверяет архив и
показывает, какие файлы будут заменены или удалены; затем сохраняет локальный
снимок для отката и закрывает OSD, чтобы восстановленные хранилища открылись
при следующем запуске. Архив включает настройки, историю печати и отдельный
журнал импортированного расхода материалов, каталог и журнал катушек, профили
и напоминания сушки, обслуживание. Cloud-токены не
экспортируются; URL камеры с учётными данными или секретными параметрами
очищается. Файлы архива и отката имеют права `0600` в закрытых каталогах `0700`.

Тот же сценарий доступен через CLI:

```bash
.venv/bin/python kobra_osd.py --backup-data ~/kobra-osd-backup.zip
.venv/bin/python kobra_osd.py --inspect-backup ~/kobra-osd-backup.zip
.venv/bin/python kobra_osd.py --restore-data ~/kobra-osd-backup.zip
```

В интерактивном терминале восстановление просит ввести `RESTORE`. Для
автоматического запуска укажите `--restore-confirm`; ограничить набор данных
можно параметром `--restore-components settings,history`. ZIP без манифеста
принимается только в прежнем плоском JSON-формате (`settings.json`,
`print-history.json`, `spool-inventory.json`, `spool-catalog.json` и JSON-файлы
сушки/обслуживания) и мигрируется при восстановлении. Неизвестные имена и пути
отклоняются.

### История печати

Нажмите значок часов в шапке OSD или клавишу `H`, чтобы открыть последние
завершённые задания и сводку последней печати. Для каждой записи сохраняются
имя задания, результат, дата завершения, длительность, материал, сообщённый
принтером расход с единицами, LAN/Cloud-источник и модель принтера. Запись появляется, если OSD наблюдал
активное задание и его завершение; задания, целиком прошедшие при закрытом
приложении, в историю не попадут.
Вверху окна также отображаются дневные графики за последние 14 дней: исходы
заданий, средняя длительность и расход. Граммы и миллиметры показаны раздельно;
подписи указывают количество известных и отсутствующих значений. Задания без
даты не попадают в дневные столбцы.
События печати и потеря или восстановление связи с принтером выводятся через
стандартный freedesktop Notifications D-Bus service, если он доступен в
графической сессии Linux. Механизм не привязан к конкретной оболочке рабочего
стола и работает с LAN- и Cloud-телеметрией. Уведомления можно отключить в
расширенных настройках или флагом `--no-notifications`.

История хранится отдельно от настроек в
`~/.local/share/kobra-osd/print-history.sqlite3` с доступом только владельцу.
Старый `print-history.json` переносится при первом чтении и остаётся резервной
копией. Каталог катушек и остатки ACE также хранятся в
`spool-ledger.sqlite3`; исходные `spool-catalog.json` и `spool-inventory.json`
не удаляются при переносе.
Срок хранения настраивается в «Настройки → Дополнительно» (30, 90, 180 или
365 дней либо без автоматической очистки). В окне истории можно удалить все
записи после подтверждения. Сетевые payload, токены и адрес принтера в историю
не сохраняются.
Локальный ID физической катушки добавляется только если OSD наблюдал начало
печати и назначение катушки не менялось до её завершения.

Экспортируйте записи в CSV без запуска окна OSD:

```bash
.venv/bin/kobra-osd --export-history print-history.csv
```

Без имени файла CSV выводится в `stdout`, например для передачи в другую
команду: `.venv/bin/kobra-osd --export-history > print-history.csv`. При
указании имени приложение создаёт файл с правами только для владельца; для
перенаправления `stdout` права задаются настройкой `umask` оболочки.

Чтобы получить машинно-читаемые счётчики результатов и длительности, выведите
JSON-сводку:

```bash
.venv/bin/kobra-osd --history-summary
```

Для плоской CSV-сводки с явными единицами и источником используйте
`.venv/bin/kobra-osd --history-summary --history-summary-format csv`.

К сводке и CSV можно применить включительные даты завершения, результат,
точное название материала, записанную модель принтера и часть имени задания.

```bash
.venv/bin/kobra-osd --history-summary --history-since 2026-01-01 --history-until 2026-01-31 --history-outcome completed
.venv/bin/kobra-osd --export-history january.csv --history-material PLA
```

Импортируйте расход по материалам из отдельного источника измерений или
сообщений принтера в локальный журнал:

```bash
.venv/bin/kobra-osd --import-material-usage material-usage.csv
```

Обязательные столбцы CSV: `completed_at_utc,job,material,usage,unit,source_type,source`;
`printer` необязателен. Дата должна содержать часовой пояс, единица — `g` или
`mm`, тип источника — `measured` или `reported`; описание источника обязательно.
Строки проверяются, а повторно импортированные дубликаты пропускаются. Сводка
показывает этот журнал отдельно: он не изменяет историю принтера, оценки
слайсера или остатки катушек. Не импортируйте плановый расход слайсера как
измеренный или сообщённый принтером.

JSON также показывает покрытие истории: сколько записей содержит материал,
распознанную длительность, сообщённый расход и расход, выраженный в граммах.
Сводка и экспорт также различают задания, записанные OSD при наблюдении
принтера, и импортированные завершённые задания Cloud.
Сводка и CSV группируют распознанные граммы и миллиметры отдельно по материалу
и месту подачи; пустые значения остаются пустыми, когда измерения нет. Суммарный
расход multi-feeder задания не распределяется по материалам или слотам.
Импортированные значения находятся в JSON в `imported_material_usage`, а в CSV —
в отдельной секции с типом и описанием источника для каждого материала.

Длительность суммируется только для записей в распознаваемом формате;
неизвестные значения учитываются отдельно. Расход группируется только для
значений, явно переданных в граммах; неизвестные единицы не переводятся и не
суммируются. Запись истории сохраняет исходное значение расхода, единицу и
режим LAN/Cloud. Сводка катушек отдельно указывает прямые граммовые значения,
перевод миллиметров в граммы, смешанный или неизвестный способ расчёта. Если
событие загрузки указывает ACE и слот, история также
показывает, из какого слота подавался материал. Это учёт использования по
слоту, а не физическое взвешивание катушки. LAN-протокол сообщает длину
выдавленного филамента в миллиметрах, поэтому этот расход не выдаётся за граммы.
Если в задании наблюдалась подача из нескольких мест, история сохраняет все
слоты, но общий расход не делит между ними: остаток каждой катушки остаётся
неизвестным для этого задания вместо списания всей длины с последнего слота.

Для просмотра файлов локального хранилища принтера остановите OSD и выполните
read-only запрос (LAN Mode):

```bash
.venv/bin/kobra-osd --list-files --ip 192.168.1.50
```

Список можно фильтровать по части имени и сортировать по имени, размеру,
времени или номеру пластины. У неизвестных полей сохраняется `null`; при
сортировке по метаданным такие строки остаются в конце:

```bash
.venv/bin/kobra-osd --list-files --ip 192.168.1.50 --files-search vase --files-sort time --files-descending
```

Список файлов аккаунта Anycubic Cloud можно прочитать отдельно. Установите
Cloud extra и задайте токен через Secret Service, сохранённый профиль или
`ANYCUBIC_CLOUD_TOKEN`:

```bash
.venv/bin/kobra-osd --mode cloud --list-cloud-files
.venv/bin/kobra-osd --mode cloud --sync-cloud-history
```

Cloud-файлы выводятся отдельно от памяти принтера; ответ ограничен безопасными
полями имени, размера и slicer metadata, без URL и приватного payload. Синхронизация
добавляет завершённые задания выбранного Cloud-принтера с дедупликацией по ID
принтера и проекта. Для Cloud-записей неизвестные длительность, материал и
фактический расход остаются неизвестными; slicer-оценки не импортируются как
измеренный расход. Импорт ограничен 25 страницами за один запуск.

Принтер принимает одно LAN MQTT-подключение за раз, поэтому запрос каталога не
следует запускать одновременно с окном OSD. Для локального sliced `.3mf` можно
сохранить встроенную миниатюру в PNG:

```bash
.venv/bin/kobra-osd --extract-preview model.gcode.3mf
```

Если sliced 3MF содержит экспортированную slicer-ом
`Metadata/plate_N.statistics.json`, можно прочитать оценки времени и расхода
по plate:

```bash
.venv/bin/kobra-osd --inspect-3mf model.gcode.3mf
```

Это только оценки слайсера, не фактические показания принтера. В файле могут
отсутствовать эти данные; тогда список `plates` пуст. ID филамента из slicer
не сопоставляется автоматически с материалом или слотом ACE. Сейчас читается
только версия statistics schema `1`; неизвестная версия остаётся без данных.

Для дополнительной проверки структуры установите optional extra и запустите:

```bash
.venv/bin/pip install -e '.[3mf]'
.venv/bin/kobra-osd --validate-3mf model.gcode.3mf
```

Lib3MF не требуется для обычного запуска или чтения превью и статистики.

Кнопка управления в заголовке (или клавиша `C`) отправляет Pause,
Resume, Stop, Finish подачи из ACE Pro, подсветку, целевую температуру сопла и
стола и режим скорости печати через текущее LAN MQTT или Cloud API-соединение.
В Cloud-режиме панель доступна только при свежем статусе. Stop, Finish
и изменение температуры требуют подтверждения. Температура ограничена 0–300°C
для сопла и 0–110°C для стола. Скорость доступна только во время печати.
Команды ACE Finish и смены режима скорости описаны сообществом; их поведение
зависит от прошивки. OSD не запускает печать и не отправляет G-code.

Один кадр локальной камеры можно сохранить отдельно (используется настроенный
URL камеры; нужен `ffmpeg`):

```bash
.venv/bin/kobra-osd --camera-snapshot snapshot.png --camera-url 'http://192.168.1.50:18088/?action=stream'
```

Несколько принтеров в LAN-режиме можно наблюдать отдельными окнами. Дополнительный
IP разрешается указать несколько раз; для каждого устройства ведётся отдельная
история:

```bash
.venv/bin/kobra-osd --ip 192.168.1.50 --additional-ip 192.168.1.51
```

Введите вес оставшегося пластика без пустой катушки. Для LAN-печати укажите
плотность материала с упаковки или техпаспорта: OSD переведёт сообщённую длину
из миллиметров в оценку граммов. Без плотности длина будет сохранена, но остаток
не уменьшится. Для источников с явными граммами плотность не нужна:

```bash
.venv/bin/kobra-osd --spool-set 1 2 640 --ip 192.168.1.50 --spool-density 1.24
.venv/bin/kobra-osd --spool-summary --ip 192.168.1.50
```

После замены катушки задайте её новый остаток той же командой. Для печатей,
где слот или расход не был передан, оценка не уменьшается. Формула использует
диаметр, по умолчанию 1.75 мм; его можно задать флагом `--filament-diameter`.
Текущая LAN-модель сообщает один суммарный `supplies_usage`, не расход по
материалам. Печать с несколькими наблюдавшимися подачами остаётся неизвестной
для каждой затронутой катушки. Расход задания, уже шедшего при подключении
OSD, не списывается автоматически: начало такой печати не подтверждено
наблюдением перехода из простоя.

Чтобы различать катушки одного цвета, заведите каждую отдельно. Каталог хранит
уникальный ID, материал, цвет, производителя, артикул, остаток, диаметр и
плотность:

```bash
.venv/bin/kobra-osd --spool-add PLA черный --spool-remaining 820 --spool-full 1000 --spool-density 1.24
.venv/bin/kobra-osd --spool-add PETG серый --spool-remaining 1000 --spool-full 1000 --spool-price 1890 --spool-currency RUB
.venv/bin/kobra-osd --spool-list
```

Цена хранится вместе с трёхбуквенным кодом валюты (`RUB`, `EUR`, `USD` и т. п.).
Если известна масса филамента полной катушки, каталог показывает оценочную
стоимость оставшегося материала пропорционально массе; валюты между собой не
конвертируются. Без полной массы цена сохраняется, но оценка остатка не
рассчитывается. Каталог также показывает оценочную стоимость распознанного
расхода из заданий, когда OSD наблюдал начало печати и одна и та же катушка
оставалась назначенной на подачу в начале и конце задания. Миллиметры
пересчитываются только при заданной плотности. Неизвестный и multi-feeder
расход не оценивается, а внешний держатель остаётся ручным; валюта покупки
сохраняется без конвертации. Оценка расхода видна в GTK-каталоге и `--spool-list`.

Порог уведомления о малом остатке настраивается в «Настройки → Расширенные
настройки»; по умолчанию это 50 г. Уведомление с пометкой «расчётный остаток»
показывается один раз при переходе ниже порога и повторяется только после
пополнения выше порога и нового снижения. Уведомляются только назначенные ACE-
катушки с расчётным остатком; ручные и внешние остатки не трактуются как оценка.
Порог `0` отключает это уведомление. Для разового запуска есть
`--spool-low-threshold-grams 75`.

## Профили сушки филамента

Справочник хранит только введённые пользователем режимы с обязательным
источником (например, этикетка или datasheet). OSD не подставляет типовые
значения и не управляет сушилкой. Календарное напоминание можно отдельно
настроить для каждой катушки:

```bash
.venv/bin/kobra-osd --drying-profile-add MATERIAL TEMP_C HOURS "SOURCE" --drying-profile-brand BRAND --drying-profile-sku SKU
.venv/bin/kobra-osd --drying-profile-list
.venv/bin/kobra-osd --drying-profile-remove UUID
```

Замените поля-примеры данными своего материала и источника. Каталог сохраняется
отдельно в пользовательской папке данных с правами только для владельца.

Задайте собственный интервал в днях и зафиксируйте сушку, чтобы запустить
календарный отсчёт. До первой записи сушки уведомление не назначается:

```bash
.venv/bin/kobra-osd --drying-reminder-set S-12AB34CD DAYS
.venv/bin/kobra-osd --drying-record S-12AB34CD
.venv/bin/kobra-osd --drying-reminder-list
.venv/bin/kobra-osd --drying-reminder-remove S-12AB34CD
```

Напоминание означает только наступление заданной даты; влажность филамента не
измеряется и автоматически не выводится.

## Напоминания об обслуживании

Задайте собственный интервал печати для компонента, посмотрите покрытие
локальной истории и зафиксируйте обслуживание после выполнения работы:

```bash
.venv/bin/kobra-osd --maintenance-set COMPONENT HOURS --ip PRINTER_IP
.venv/bin/kobra-osd --maintenance-list --ip PRINTER_IP
.venv/bin/kobra-osd --maintenance-done COMPONENT --ip PRINTER_IP
.venv/bin/kobra-osd --maintenance-remove COMPONENT --ip PRINTER_IP
```

Добавление интервала запускает новый отсчёт, но не означает, что компонент уже
обслужен. Учитываются только задания, старт которых OSD наблюдал и для которых
распознана сообщённая длительность. Печать при выключенном OSD не попадает в
счётчик; это не lifetime-счётчик принтера. Записи с неизвестными значениями
показываются отдельно. Интервалы не выводятся из температуры или кодов ошибок.

Команда выведет короткий код и полный UUID. Сформируйте HTML-лист этикеток
формата 50 × 30 мм; в QR находится только локальный ID, а рядом напечатаны код,
материал и цвет:

```bash
.venv/bin/kobra-osd --spool-labels labels.html S-12AB34CD S-56EF78AB
```

Откройте HTML в браузере и печатайте в масштабе 100% на совместимой бумаге
этикеток. ID можно ввести вручную или передать с USB-сканера QR, работающего в
режиме клавиатуры. Для интерактивного сканирования запустите:

```bash
.venv/bin/kobra-osd --spool-assign-prompt 1 2 --ip 192.168.1.50
```

Тот же каталог доступен в GTK: откройте историю печати и нажмите «Катушки».
В окне можно добавить запись, сканировать ID в поле, выбрать слот ACE,
назначить внешнюю подачу, скорректировать взвешенный остаток и сохранить
этикетку для печати, записать поступление и ручное списание материала. Для
оценочного остатка окно показывает число учтённых и неизвестных записей расхода.
Полоса запаса отображается только при известном полном весе филамента и
остатке. Расчётный, последний сохранённый и ручной остаток подписываются
отдельно; низкий запас и нулевая катушка имеют разные цвета и текст. В сводке
истории полоса также скрывается, если неизвестна вместимость катушки.

Можно также передать код прямо в команде. Снятие катушки со слота:

```bash
.venv/bin/kobra-osd --spool-assign S-12AB34CD 1 2 --ip 192.168.1.50
.venv/bin/kobra-osd --spool-unassign 1 2 --ip 192.168.1.50
```

Можно передать и полный UUID или считанный QR-текст вместо короткого кода.
Перенос между принтерами сначала требует снять катушку с прежнего принтера,
чтобы её оценка остатка была сохранена для правильной истории. Старые ручные
оценки по ACE/слотам остаются доступны как катушки с неизвестным материалом.
Для внешнего держателя:

```bash
.venv/bin/kobra-osd --spool-assign-external-prompt --ip 192.168.1.50
.venv/bin/kobra-osd --spool-unassign-external --ip 192.168.1.50
```

Для внешнего держателя остаток пока остаётся ручным: история не содержит
достоверной связи его расхода с конкретной физической катушкой.
После взвешивания можно скорректировать остаток и записать причину в локальный
журнал:

```bash
.venv/bin/kobra-osd --spool-set-weight S-12AB34CD 640 --spool-reason "взвешено"
.venv/bin/kobra-osd --spool-ledger S-12AB34CD
.venv/bin/kobra-osd --spool-stock-in S-12AB34CD 250 --spool-reason "добавил остаток"
.venv/bin/kobra-osd --spool-stock-out S-12AB34CD 80 --spool-reason "ручная продувка"
```

Если катушка назначена LAN-принтеру, укажите тот же IP через `--ip`. В GTK
используется принтер, выбранный текущим окном.

Поддерживаются переменные окружения `KOBRA_MODE`, `KOBRA_IP`,
`KOBRA_GEOMETRY`, `KOBRA_OPACITY`, `KOBRA_POLL`, `KOBRA_SAVE_WINDOW_POSITION`,
`KOBRA_FULLSCREEN`,
`KOBRA_CAMERA`, `KOBRA_CAMERA_URL`, `KOBRA_LANGUAGE`, `KOBRA_LOG_LEVEL` и
`KOBRA_SPOOL_LOW_THRESHOLD_GRAMS`. Для Cloud используются
`ANYCUBIC_CLOUD_TOKEN`, `ANYCUBIC_CLOUD_AUTH_MODE`, `ANYCUBIC_CLOUD_REGION`,
`ANYCUBIC_CLOUD_PRINTER_ID` и `ANYCUBIC_CLOUD_PRINTER_NAME`.

При установленном extra `secrets` (`.venv/bin/pip install -e '.[secrets]'`) токен
сохраняется в системном Secret Service/libsecret, а не в JSON. Если хранилище
недоступно, используется файл `settings.json` с правами `0600`.

Токен берётся после входа в Anycubic Slicer Next: `Settings -> Account`. Для
старых Windows-сборок Slicer его можно найти в поле
`anycubic_cloud.access_token` файла `%APPDATA%\AnycubicSlicerNext\AnycubicSlicerNext.conf`.
В новых сборках этот раздел может быть зашифрован — тогда используйте кнопку
«Где взять токен» и подсказку в окне настроек.

На Linux актуальные версии Slicer Next могут писать расшифрованный JWT в
`~/.config/AnycubicSlicerNext/log/debug_*.log`, даже если конфигурация уже
зашифрована. Поэтому в окне OSD есть кнопка `из Slicer`: войдите в Slicer Next,
дождитесь его подключения к Cloud и нажмите её. OSD читает только локальные
логи, подставляет найденный токен в замаскированное поле и не отправляет его
самостоятельно.

По умолчанию используется LAN-режим. Для облака токен передаётся через
переменную окружения, чтобы он не попадал в историю shell и список процессов:
Перед запуском установите Cloud extra командой `.venv/bin/pip install '.[cloud]'`;
он содержит GPL-3.0-or-later зависимость и не входит в базовую установку.

```bash
export ANYCUBIC_CLOUD_TOKEN='вставьте_токен_сюда'
.venv/bin/python kobra_osd.py --mode cloud
```

Параметра `--cloud-token` намеренно нет: токен не должен попадать в историю
командной строки или список процессов. Используйте переменную окружения,
Secret Service или поле настроек.

Если в аккаунте несколько принтеров, выберите нужный по ID или имени:

```bash
export ANYCUBIC_CLOUD_PRINTER_ID=123456
.venv/bin/python kobra_osd.py --mode cloud
```

Для токена из Anycubic Slicer Next укажите режим `slicer`. Если этот тип
токена поддерживает MQTT, OSD использует MQTT-события и периодический polling
как резерв:

```bash
.venv/bin/python kobra_osd.py --mode cloud --cloud-auth-mode slicer
```

Поддерживается регион `international` (по умолчанию) и `china`:

```bash
.venv/bin/python kobra_osd.py --mode cloud --cloud-region china
```

Cloud-режим получает телеметрию через MQTT с периодическим polling fallback,
если выбранный тип токена поддерживает MQTT. Панель управления доступна при
свежем статусе и использует Cloud API для паузы, продолжения, остановки, света,
температур, скорости и Finish подачи ACE. Остановка, ACE Finish и изменение
температуры требуют подтверждения. Поддержка этих Cloud-команд зависит от
аккаунта, модели и прошивки; проверьте её на своём принтере. OSD не запускает
печать и не отправляет G-code. Локальная камера остаётся LAN-функцией:
`--camera` вместе с `--mode cloud` отклоняется.

Для этого принтера:

```bash
.venv/bin/python kobra_osd.py --ip 192.168.50.114
```

Для Kobra S1 поддерживается штатная прошивка; Rinkhals не требуется. Степень
поддержки других моделей описана в [матрице совместимости](PRINTER_COMPATIBILITY.md).

IP можно задать через `KOBRA_IP`. URL камеры можно переопределить через
`KOBRA_CAMERA_URL` или `--camera-url`; по умолчанию используется
`http://PRINTER_IP:18088/flv`. Для окна на втором мониторе удобно сначала
узнать координаты монитора средствами ОС, затем указать, например:

Качество превью настраивается в окне настроек или через `--camera-quality`:
`economy` ограничивает обработку до 640×360/10 FPS, `balanced` — до
1280×720/15 FPS, `high` (по умолчанию) — до 1920×1080/30 FPS. Это верхние
пределы OSD: меньший кадр или FPS исходного потока не увеличиваются. Плашка в
углу видео показывает размер декодированного кадра и фактическую частоту
обновления превью.

```bash
.venv/bin/python kobra_osd.py --ip 192.168.1.50 --geometry 520x470+2560+40
```

Английская версия интерфейса:

```bash
.venv/bin/python kobra_osd.py --ip 192.168.1.50 --language en
```

Полезные параметры:

- `--mode lan|cloud` — источник телеметрии;
- `--cloud-auth-mode web|slicer|android` — тип облачного токена;
- `--cloud-region international|china` — регион облачной учётной записи;
- `--cloud-printer-id ID` или `--cloud-printer-name NAME` — выбор принтера в облаке;
- `--geometry WIDTHxHEIGHT+X+Y` — размер и положение;
- `--save-window-position` / `--no-save-window-position` — сохранять ли координаты после перемещения окна (по умолчанию включено; X11);
- `--opacity 0.94` — прозрачность от 0.25 до 1.0; значение по умолчанию для
  новых настроек;
- `--fullscreen` — полноэкранный режим на текущем мониторе;
- `--poll 15` — интервал опроса в секундах;
- `--log-level INFO` — уровень диагностического лога (`DEBUG`, `INFO`, `WARNING`, `ERROR`);
- `--language ru` — язык интерфейса: `ru` или `en`;
- `--version` — показать версию установленного приложения;
- `--camera` — показать превью локальной камеры (нужен `ffmpeg`); `V` скрывает/показывает его;
- `H` — открыть историю печати;
- `Esc` — закрыть OSD.

OSD ничего не записывает в принтер. Для Cloud-режима токен сохраняется только
локально — в Secret Service или, если оно недоступно, в защищённом файле
настроек; MQTT-учётные данные отдельно не сохраняются.

При закрытии OSD корректно останавливает мониторинг и процесс `ffmpeg`. При
временном обрыве связи с камерой превью автоматически переподключается.
Превью уменьшается до 460×259 и выводится с частотой до 15 кадров/с; для
уменьшения используется фильтр Lanczos. Фактическое разрешение и частота кадров
ограничены исходным потоком камеры.

С камерой используется вертикальный макет 520×780, чтобы превью и ACE-блок
размещались под телеметрией:

```bash
.venv/bin/python kobra_osd.py --ip 192.168.50.114 --camera --geometry 520x780+2560+40
```

Для локальной проверки без подключения к принтеру:

```bash
.venv/bin/python -m pytest -q
```

Быстрые проверки исходников:

```bash
.venv/bin/python -m py_compile config.py worker_runtime.py kobra_osd.py
.venv/bin/ruff check .
.venv/bin/python -m pytest -q tests/test_gtk_smoke.py
bash scripts/build-wheel.sh
```

GTK smoke-тест в CI запускается под Xvfb, поэтому PyGObject и окно реально
создаются. Локальный запуск без дисплея может быть пропущен автоматически. Для
ручной проверки используйте `xvfb-run -a .venv/bin/python -m pytest -q
tests/test_gtk_smoke.py`.

### Автозапуск в Linux

Файл `kobra-osd.service.example` можно скопировать в
`~/.config/systemd/user/kobra-osd.service`; скрипт установки подставит путь к
текущему checkout автоматически. Сервис использует сохранённые в GUI настройки,
если они не переопределены environment-файлом:

```bash
bash scripts/install-user-service.sh
```

Скрипт проверяет `.venv`, подставляет абсолютный путь проекта, перечитывает
unit и включает его в пользовательской сессии. После ручной установки или
изменения unit выполните:

```bash
systemctl --user daemon-reload
systemctl --user enable --now kobra-osd.service
```

Для cloud-автозапуска создайте `~/.config/kobra-osd/environment` с правами
`0600`, содержащий `KOBRA_MODE=cloud` и `ANYCUBIC_CLOUD_TOKEN`; этот файл
подключается примером unit автоматически. В него также можно добавить
`KOBRA_IP` или другие переменные окружения для принудительного переопределения
профиля GUI.

## Диагностика

Соберите минимальный архив диагностики для передачи вместе с описанием ошибки:

```bash
.venv/bin/kobra-osd --support-bundle support.zip
```

В архив попадают версии приложения, Python и поддерживаемых библиотек, а также
проверенные значения нескольких настроек интерфейса. Токены, IP-адреса, URL
камеры, серийные номера, история и сетевые payload не включаются. Файл
создаётся с правами только для владельца. Без аргумента ZIP создаётся в текущей
папке с временной меткой в имени.

Пассивно найдите устройства, которые рекламируют себя в локальной сети через
mDNS/DNS-SD:

```bash
.venv/bin/pip install -e '.[discovery]'
.venv/bin/kobra-osd --discover-printers 5
```

Результат содержит только не проверенные кандидаты из опубликованных service
records. Команда не сканирует подсеть и не подключается к принтеру. Устройство,
которое не объявляет mDNS/DNS-SD сервис, найдено не будет.

- `Нет связи` — проверьте LAN Mode, адрес принтера и доступность сети; обычно
  OSD не требует ручной настройки MQTT-портов, библиотека выполняет handshake
  сама.
- Камера не появляется — установите `ffmpeg` и проверьте адрес
  `http://PRINTER_IP:18088/flv`. При включённом превью OSD сама запускает
  видеопоток принтера и пытается переподключиться при обрыве.
- Если окно не видно поверх игры, используйте `--fullscreen` или отключите
  эксклюзивный fullscreen в приложении; оконный режим обычно работает лучше.
- Для подробностей запускайте приложение из терминала: ошибки подключения и
  камеры пишутся в стандартный лог. Для расширенного вывода используйте
  `--log-level DEBUG`.

---

## English

**A compact monitor for Anycubic FDM printers on Linux with GTK 3.** It reads
printer telemetry over LAN or Anycubic Cloud and shows print progress,
temperatures, ACE status, and a local print history. Printer controls send
commands only after an explicit user action. Kobra S1 is the project's primary model; support for other
models depends on protocol and telemetry compatibility. The project is released
under the [MIT License](LICENSE), which permits use, modification, and
redistribution while retaining the copyright and license notice.

[Русский](#русский)

## Screenshots

The GTK3 screenshots below show the OSD waiting for a printer connection. Print
history entries are demonstration data.

| OSD — English | OSD — русский |
| --- | --- |
| ![English monitoring screen](screenshots/osd-en.png) | ![Русский экран мониторинга](screenshots/osd-ru.png) |

| Print history — English | История печати — русский |
| --- | --- |
| ![English print history](screenshots/history-en.png) | ![Русская история печати](screenshots/history-ru.png) |

## Features

- LAN telemetry and Anycubic Cloud telemetry with MQTT updates when the selected
  authentication mode supports them; API polling remains the fallback;
- print progress, ETA, job name, layers, nozzle and bed temperatures, speed, and material;
- ACE status and filament slots when reported by the printer;
- optional ACEPRO filament path from Moonraker, using its saved filament position
  and configured RDM/toolhead sensors;
- local print history with result, duration, and material usage, plus an
  explicit read-only Cloud history import;
- Cloud account file listing and guarded Cloud printer controls;
- a physical spool catalogue with unique IDs, ACE/external-feed assignments,
  and printable QR labels;
- LAN camera preview through `ffmpeg`;
- Russian and English UI with a transparent window; placement and stacking
  depend on the display protocol and compositor;
- local settings and token storage with restrictive file permissions;
- a SQLite history and spool ledger with automatic import from earlier JSON files;
- sanitized support archives and passive DNS-SD discovery;
- optional Lib3MF validation for local 3MF files.

Click the status or press `D` to inspect detailed telemetry, printer errors,
ACE data, and recent protocol events. The camera is available in LAN mode only.
Cloud mode uses MQTT updates when the selected token type supports MQTT login;
otherwise it keeps API polling. A periodic API refresh remains active as a
fallback while MQTT is connected.
See [the printer compatibility matrix](PRINTER_COMPATIBILITY.md) for the
evidence level and limitations for models beyond the Kobra S1.

In LAN mode, OSD also makes a read-only GET request to
`http://<printer-IP>:7125/server/ace/status`. When ACEPRO's Moonraker component
is installed, the ACE card shows filament progression through ACE, RDM, and the
toolhead. Missing endpoint or sensor data is displayed as unknown. OSD does not
call ACEPRO commands or change printer state.

## Requirements

- Python 3.13 or newer (required by `anycubic-lan`);
- GTK 3 and PyGObject;
- a LAN printer using a compatible Anycubic protocol, or an Anycubic Cloud
  token from a signed-in Slicer Next, web, or mobile session; model coverage is
  documented in the [compatibility matrix](PRINTER_COMPATIBILITY.md);
- `ffmpeg` for the camera preview.

Linux desktop is the currently supported platform. Windows and macOS are not
supported targets yet.
PyGObject must match the Python interpreter running the app. If a distribution
only packages GTK bindings for a different system Python, use a compatible
environment or install the `gui` extra with the system GTK development
libraries.
The optional `discovery` extra uses python-zeroconf (LGPL-2.1-or-later), and
the `3mf` extra uses Lib3MF (BSD-3-Clause). The separate `cloud` extra includes
a GPL-3.0-or-later dependency.

On Debian or Ubuntu, install GTK bindings with:

```bash
sudo apt install gir1.2-gtk-3.0 python3-gi ffmpeg
```

On Manjaro:

```bash
sudo pacman -S gtk3 python-gobject ffmpeg
```

## Install and run

```bash
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/kobra-osd --ip 192.168.1.50
```

To add the launcher to the desktop applications menu, run
`bash scripts/install-desktop-entry.sh`. The installer adds separate Kobra S1,
Kobra X, and Anycubic FDM launchers so the taskbar can show the chosen model's
icon. Choose the launcher matching the printer; from the command line, use
`--icon-model=kobra-s1`, `--icon-model=kobra-x`, or `--icon-model=anycubic`.
Windows opened through `--additional-ip` stay in the selected profile group.
Remove the three `.desktop` files named
`io.github.kobra_s1_osd`, `io.github.kobra_s1_osd-kobra-x`, and
`io.github.kobra_s1_osd-anycubic` to remove the launchers. Their separate IDs
let GNOME and Plasma associate windows with the matching launcher on Wayland.
To start the app automatically when logging in, run
`bash scripts/install-desktop-entry.sh --autostart`; it writes to
`$XDG_CONFIG_HOME/autostart/io.github.kobra_s1_osd.desktop` (usually
`~/.config/autostart/io.github.kobra_s1_osd.desktop`). Remove that file to disable
autostart.

Cinnamon receives print progress through libxapp. Plasma and some docks,
including GNOME Dash-to-Dock, receive it through the Unity LauncherEntry D-Bus
protocol. GNOME Shell without a dock extension has no standard launcher
progress display. The app and printer monitor continue to work when these
optional APIs are unavailable.

On X11 the app requests its saved position and an above-windows state. On
Wayland the compositor controls placement and stacking; enable always-on-top in
its window settings when available. Drag the OSD by its top area to reposition
it.

For development tools and the GTK smoke-test dependency:

```bash
.venv/bin/pip install -e '.[dev,gui]'
```

CI installs the hash-checked dependency set from `requirements-ci.lock`. Update
it after changing project dependencies or extras in `pyproject.toml`:

```bash
.venv/bin/pip-compile --allow-unsafe --generate-hashes --strip-extras \
  --extra=dev --extra=gui --extra=cloud --extra=cloud-camera \
  --output-file=requirements-ci.lock pyproject.toml
```

The settings window can save the connection profile. For Cloud mode, set the
token through the UI, Secret Service, or an environment variable; do not pass it
as a command-line argument. Install the optional Cloud extra first with
`.venv/bin/pip install '.[cloud]'`; it includes a GPL-3.0-or-later dependency
and is not part of the base install.

```bash
export ANYCUBIC_CLOUD_TOKEN='your-token'
.venv/bin/kobra-osd --mode cloud
```

With that Cloud profile, list account files or synchronize completed jobs:

```bash
.venv/bin/kobra-osd --mode cloud --list-cloud-files
.venv/bin/kobra-osd --mode cloud --sync-cloud-history
```

Cloud files are listed separately from printer storage. Output includes only
filenames, sizes, and allowlisted slicer metadata, with URLs and raw payloads
omitted. History sync deduplicates by stable printer and project IDs and is
bounded to 25 pages per run. It preserves Cloud provenance and original
creation/completion times. Duration, material, and measured usage remain
unknown when not verified by the project API; slicer estimates are not imported
as measured usage.

Useful shortcuts: `D` opens telemetry details, `H` opens print history, `V`
toggles the camera preview, and `Esc` closes the OSD.

## Print history and privacy

History is stored locally in `~/.local/share/kobra-osd/print-history.sqlite3` on
Linux. Each job is a keyed SQLite row; time, outcome, printer, and source have
indexes. Adds use a record-ID upsert, while retention and the 500-record cap run
in SQL. The former `print-history.json` is imported once and kept as a backup.
Spool records and ACE baselines share `spool-ledger.sqlite3` as separate slot,
spool, assignment, and event rows; the event log is capped at 1,000 entries.
Previous document-table databases and former `spool-catalog.json` and
`spool-inventory.json` files migrate on access and their source files remain.
It records a job only when the OSD observes both an active print and its
terminal state, so jobs completed while the app is closed are not added. The
history window also shows daily charts for the latest 14 days: job outcomes,
average duration, and material usage. Grams and millimeters use separate charts;
each chart shows known and missing record counts with missing percentages.
Undated jobs are excluded from daily bars. The history window can clear saved
entries, and retention can be configured in
Settings. Print lifecycle events and printer connection loss or recovery appear
through the standard freedesktop Notifications D-Bus service when available in
the Linux desktop session. The mechanism is not tied to a specific desktop
shell and works with LAN and Cloud telemetry. Disable notifications in Advanced
Settings or with `--no-notifications`. Printer IPs, tokens, and raw network
payloads are not stored in the history file.
The local physical spool ID is retained only when OSD observed the print start
and the spool assignment stayed unchanged through completion.

Export the records to CSV without opening the OSD window:

```bash
.venv/bin/kobra-osd --export-history print-history.csv
```

When no filename is provided, CSV is written to standard output, for example:
`.venv/bin/kobra-osd --export-history > print-history.csv`. When a filename is
provided, the app creates it with owner-only permissions; redirected output
uses the shell's `umask` settings.

For machine-readable outcome and duration counts, print a JSON summary:

```bash
.venv/bin/kobra-osd --history-summary
```

For a flat CSV summary with explicit units and source labels, use
`.venv/bin/kobra-osd --history-summary --history-summary-format csv`.

Apply inclusive completion dates, an outcome, an exact material name, the
recorded printer model, or part of a job name to either summary or CSV export:

```bash
.venv/bin/kobra-osd --history-summary --history-since 2026-01-01 --history-until 2026-01-31 --history-outcome completed
.venv/bin/kobra-osd --export-history january.csv --history-material PLA
```

Import per-material consumption from a separate measured or printer-reported
source into its own local ledger:

```bash
.venv/bin/kobra-osd --import-material-usage material-usage.csv
```

Required CSV columns are `completed_at_utc,job,material,usage,unit,source_type,source`;
`printer` is optional. Timestamps need a timezone, units are `g` or `mm`, and
`source_type` must be `measured` or `reported`. Every row needs a source
description. The importer validates rows and ignores duplicates when a file is
re-imported. Imported totals appear in a separate history-summary section and
never modify printer history, slicer estimates, or spool balances. Do not import
planned slicer consumption as measured or printer-reported usage.

The JSON summary also reports coverage: records with a material, recognized
duration, reported usage, and usage expressible in grams or millimeters. The
summary and CSV keep gram and millimeter totals separate by material and feeder;
missing measurements stay blank. Job-wide usage from multi-feeder prints is not
assigned to a material or slot.
Summaries and exports also separate OSD-observed records from imported Cloud
completions.
JSON includes imported data under `imported_material_usage`, grouped by source
type and description for each material. CSV uses a separate
`imported_material_usage` section with the same provenance.

Durations are totaled only when they use a recognized format; unknown values
are counted separately. If no duration is recognized, the JSON total is `null`
and the CSV total is blank instead of `0`. Each history record keeps the
reported usage value, unit, and LAN/Cloud source. The spool summary labels usage
as reported grams, converted from filament length, mixed, or unknown; length is
converted only when density and diameter are available. The LAN protocol
reports extruded filament length in millimetres, not grams. If a filament-feed
event names an ACE and slot, history records that slot. This
tracks reported usage by slot, not the physical weight of a spool.
When a print uses multiple observed feeder locations, history keeps all of them
but does not divide the job-wide usage between slots. Spool estimates treat that
job's usage as unknown for each affected spool instead of charging the entire
length to the last observed slot.

Stop the OSD before listing files in the printer's local storage:

```bash
.venv/bin/kobra-osd --list-files --ip 192.168.1.50
```

Filter filenames by substring and sort by name, size, timestamp, or plate
number. Unknown metadata stays `null` and remains at the end when sorting by
that field:

```bash
.venv/bin/kobra-osd --list-files --ip 192.168.1.50 --files-search vase --files-sort time --files-descending
```

The printer accepts one LAN MQTT client at a time, so do not run the catalog
query beside the OSD window. A sliced `.3mf` file already on this computer can
have its embedded preview extracted to PNG:

```bash
.venv/bin/kobra-osd --extract-preview model.gcode.3mf
```

If the sliced 3MF contains slicer-exported `Metadata/plate_N.statistics.json`,
read its estimated time and filament usage by plate:

```bash
.venv/bin/kobra-osd --inspect-3mf model.gcode.3mf
```

These are slicer estimates, not readings from the printer. The metadata may be
absent, in which case `plates` is empty. Slicer filament IDs are not mapped to
material names or ACE slots. Only statistics schema version `1` is read;
unknown versions remain unavailable.

Optional structural validation uses Lib3MF:

```bash
.venv/bin/pip install -e '.[3mf]'
.venv/bin/kobra-osd --validate-3mf model.gcode.3mf
```

The `3mf` extra is not needed for the base application.

The controls icon in the header (or `C`) sends Pause, Resume,
Stop, ACE Pro feed Finish, light commands, nozzle and bed target temperatures,
and the print speed mode over the existing LAN MQTT or Cloud API connection.
Cloud controls are enabled only while a fresh status snapshot is available.
Stop, Finish,
and temperature changes require confirmation. Temperature inputs are bounded
to 0–300°C for the nozzle and 0–110°C for the bed; speed mode is available only
while printing. ACE Finish and speed mode use community documented commands,
whose behavior may depend on firmware. The OSD does not start prints or send
G-code.

Save one frame from the local camera using its configured URL (requires
`ffmpeg`):

```bash
.venv/bin/kobra-osd --camera-snapshot snapshot.png --camera-url 'http://192.168.1.50:18088/?action=stream'
```

Monitor multiple LAN printers in separate windows. Repeat `--additional-ip` for
each extra device; each printer gets a separate history file:

```bash
.venv/bin/kobra-osd --ip 192.168.1.50 --additional-ip 192.168.1.51
```

Enter the remaining filament weight without the empty spool. For LAN prints,
provide the material density from its packaging or data sheet; the OSD converts
the reported millimetres to an estimated weight. Without density it preserves
the length reading but does not reduce the estimate. Explicit gram readings do
not need density:

```bash
.venv/bin/kobra-osd --spool-set 1 2 640 --ip 192.168.1.50 --spool-density 1.24
.venv/bin/kobra-osd --spool-summary --ip 192.168.1.50
```

Reset the baseline after replacing a spool. Prints without a reported feed slot
or recognized usage unit do not change the estimate. Conversion uses 1.75 mm
filament by default; override it with `--filament-diameter` if needed.
The current LAN model reports one aggregate `supplies_usage` value, not usage
per material. Prints with multiple observed feed locations remain unknown for
each affected spool. Usage from a print already active when OSD connects is not
deducted automatically because its start was not observed from an idle state.

Create a separate catalogue entry for each spool, including spools with the
same color. The local record can include material, color, manufacturer, SKU,
remaining/full filament weight, density, and diameter:

```bash
.venv/bin/kobra-osd --spool-add PLA black --spool-remaining 820 --spool-full 1000 --spool-density 1.24
.venv/bin/kobra-osd --spool-add PETG gray --spool-remaining 1000 --spool-full 1000 --spool-price 24.90 --spool-currency EUR
.venv/bin/kobra-osd --spool-list
```

Store the purchase price with a three-letter currency code (`RUB`, `EUR`,
`USD`, etc.). When the full filament weight is known, the catalogue estimates
the remaining material value in the same currency, proportional to its weight;
it never converts between currencies. If full weight is missing, the purchase
price is retained but no remainder value is calculated. Print consumption
costs are estimated for recognized history usage only when OSD observed the
print start and the same physical spool assignment remained in place through
completion. Millimeter usage is converted only with entered density. Unknown
and multi-feeder usage is not priced, and external-holder usage remains manual.
The estimated cost appears in the GTK catalogue and `--spool-list`; purchase
currency is preserved and never converted.

Set the low-remainder alert threshold in Settings → Advanced settings; it
defaults to 50 g. The notification says the remainder is estimated, appears
once when an assigned ACE spool drops below the threshold, and repeats only
after the remainder rises above it and drops again. Manual and external-holder
remainders are not treated as estimates. Set the threshold to `0` to disable
the alert, or pass `--spool-low-threshold-grams 75` for a one-run override.

## Filament drying profiles

The catalogue stores only user-entered schedules with a required source, such
as a package label or datasheet. The OSD does not fill in generic values or
control a dryer. A calendar reminder can be configured separately per spool:

```bash
.venv/bin/kobra-osd --drying-profile-add MATERIAL TEMP_C HOURS "SOURCE" --drying-profile-brand BRAND --drying-profile-sku SKU
.venv/bin/kobra-osd --drying-profile-list
.venv/bin/kobra-osd --drying-profile-remove UUID
```

Replace the example fields with values for your material and its source. The
catalogue is stored separately in the user's data directory with owner-only
permissions.

Set a user-chosen interval in days and record a drying event to start the
calendar. A reminder is not scheduled before the first drying record:

```bash
.venv/bin/kobra-osd --drying-reminder-set S-12AB34CD DAYS
.venv/bin/kobra-osd --drying-record S-12AB34CD
.venv/bin/kobra-osd --drying-reminder-list
.venv/bin/kobra-osd --drying-reminder-remove S-12AB34CD
```

The reminder only marks the user-set date; filament moisture is not measured or
inferred.

## Maintenance reminders

Set a user-chosen print-hour interval for a component, inspect local history
coverage, and record service after doing the work:

```bash
.venv/bin/kobra-osd --maintenance-set COMPONENT HOURS --ip PRINTER_IP
.venv/bin/kobra-osd --maintenance-list --ip PRINTER_IP
.venv/bin/kobra-osd --maintenance-done COMPONENT --ip PRINTER_IP
.venv/bin/kobra-osd --maintenance-remove COMPONENT --ip PRINTER_IP
```

Adding an interval starts tracking; it does not claim the component was already
serviced. Only jobs whose start OSD observed and whose reported duration it
recognized contribute. Prints while OSD is off are absent, so this is not a
printer lifetime counter. Unknown records are shown separately. Intervals are
not inferred from temperature or error codes.

The command prints a short code and full UUID. Generate a printable HTML sheet
of 50 × 30 mm labels; each QR contains only the local spool ID, with its code,
material, and color printed beside it:

```bash
.venv/bin/kobra-osd --spool-labels labels.html S-12AB34CD S-56EF78AB
```

Open the HTML file in a browser and print at 100% on compatible label stock.
Enter an ID manually or scan it with a USB QR reader in keyboard mode. For an
interactive scan, run:

```bash
.venv/bin/kobra-osd --spool-assign-prompt 1 2 --ip 192.168.1.50
```

The GTK catalogue is also available from the print-history window with the
“Spools” button. It can add records, receive a scanned ID, assign an ACE slot
or the external holder, correct a weighed remainder, record stock received or
used manually, and save a label for printing. Estimated remainders show the
counts of known and unknown usage records. A remainder bar appears only when the
full filament weight and remaining weight are known. Estimated, saved, and manual
values are labeled separately; low and empty spools use distinct colors and
text. History-summary bars are omitted when spool capacity is unknown.

You can also pass the code directly. Remove a spool from an ACE slot with:

```bash
.venv/bin/kobra-osd --spool-assign S-12AB34CD 1 2 --ip 192.168.1.50
.venv/bin/kobra-osd --spool-unassign 1 2 --ip 192.168.1.50
```

The assignment command also accepts the full UUID or scanned QR text. Before
moving a spool between printers, unassign it from the previous printer so its
remaining-weight estimate can be saved against the correct history. Existing
ACE/slot baselines remain available as spools with unknown material.

Assign a spool to the external holder using the interactive scanner prompt, or
remove that assignment:

```bash
.venv/bin/kobra-osd --spool-assign-external-prompt --ip 192.168.1.50
.venv/bin/kobra-osd --spool-unassign-external --ip 192.168.1.50
```

The external-holder remainder stays a manual value for now because print
history does not reliably tie its usage to a physical spool.
After weighing a spool, record its corrected remainder and the reason in the
local ledger:

```bash
.venv/bin/kobra-osd --spool-set-weight S-12AB34CD 640 --spool-reason "weighed"
.venv/bin/kobra-osd --spool-ledger S-12AB34CD
.venv/bin/kobra-osd --spool-stock-in S-12AB34CD 250 --spool-reason "added leftover"
.venv/bin/kobra-osd --spool-stock-out S-12AB34CD 80 --spool-reason "manual purge"
```

If the spool is assigned to a LAN printer, pass the same printer IP with
`--ip`. The GTK window uses the printer selected in that OSD instance.

Cloud tokens are kept in Secret Service when available, otherwise in the
protected settings file. Camera streaming is local to the printer LAN.
The UI follows XDG Desktop Portal appearance settings and active GTK3 theme
colors. When available, Cinnamon, GNOME, and KDE portal backends expose the
desktop color scheme, accent, and contrast preference. Qt palettes are not
available as a cross-process API, so the app uses the shared portal and GTK
settings without adding a Qt dependency.

## Project notes

Create a sanitized support bundle with `.venv/bin/kobra-osd --support-bundle
support.zip`. It includes app/runtime and package versions plus an allowlist of
display preferences; it excludes tokens, addresses, camera URLs, printer IDs,
history, and network payloads. The archive is created with owner-only
permissions.

Optional LAN discovery uses DNS-SD records only:

```bash
.venv/bin/pip install -e '.[discovery]'
.venv/bin/kobra-osd --discover-printers 5
```

The output is a list of unverified candidates; the command does not scan the
subnet or connect to discovered devices. Printers that advertise no mDNS/DNS-SD
service cannot be found this way.

- [Architecture](ARCHITECTURE.md)
- [Telemetry coverage](TELEMETRY_COVERAGE.md)
- [Visual style](VISUAL_STYLE.md)
- [Contributing](CONTRIBUTING.md)
- [MIT License](LICENSE)
- [Technical backlog](TECHNICAL_BACKLOG.md)
- [Release checklist](RELEASE_CHECKLIST.md)

The project supports stock Kobra S1 firmware; Rinkhals is not required. See the
[compatibility matrix](PRINTER_COMPATIBILITY.md) for the evidence level for
other models.
Cloud authentication variants, Cloud printer selection, and camera operation
should be checked against the target environment before relying on them.
