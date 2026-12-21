# Коммерческая готовность и release checklist

Checklist отделяет локальную разработку от проверки коммерческой сборки и
целевого окружения. Команды запускаются из корня checkout и используют
`./.venv/bin/python`. Полный suite, lint и dependency audit прошли локально;
GitHub-hosted test matrix для текущего push тоже прошла.

**Статус:** проект пока не готов к широкой коммерческой публикации. Не
подтверждены hosted transfer release wheel, установка на чистой целевой машине,
полная Orca-приёмка, матрица реальных desktop-тем и коммерческие условия
поддержки, приватности, целевых дистрибутивов и Cloud extra. Условные
интеграции Cloud не нужно рекламировать, если первая поддерживаемая поставка
ограничена LAN Kobra S1.

## Подтверждено в текущем checkout

- [x] `py_compile` всех runtime-модулей.
- [x] Полный текущий suite с hash-pinned lock на Python 3.13.18 и 3.14.10 —
  по 331 passed, 32 subtests passed, покрытие выбранных модулей 73%; GTK smoke
  прошёл без skip. Прогоны вывели 15 и 14 предупреждений `ResourceWarning` о
  незакрытых SQLite соединениях при завершении тестов.
- [x] `python -m pytest -q tests/test_gtk_smoke.py` на текущем коде — 2 passed;
  отдельный X11 smoke подтвердил `WM_CLASS` Kobra X как
  `io.github.kobra_s1_osd-kobra-x` / `KobraXOSD`.
- [x] `./.venv/bin/ruff format --check .`, `./.venv/bin/ruff check .`,
  `mypy`, `pip check`, `pip-audit --skip-editable` и `git diff --check`;
  известных уязвимостей не найдено.
- [x] Python 3.13.18/3.14.10 матрица прошла локально с тем же hash-pinned
  `requirements-ci.lock`. Более ранний прогон workflow через `act` использовал
  Ubuntu 24.04.
- [x] GitHub-hosted `checks` для `ff0e33c`: Python 3.13 и 3.14 jobs успешны
  ([run 50649129127](https://github.com/IKlimentiev/anycubic-kobra-osd/actions/runs/50649129127)).
- [ ] Подтвердить release `upload-artifact`/`download-artifact` при запуске
  workflow по versioned tag. `act` local artifact server не принимает поле
  `mime_type` pinned action; релизный тег не отправлялся.
- [ ] Проверить авто-палитру реальными GTK-снимками в Cinnamon, GNOME и KDE:
  светлая/тёмная схемы, изменение темы во время работы, portal backend включён
  и недоступен. Эта матрица смены тем не подтверждена.
- [x] Реальный GTK/X11 error-state проверен в RU и EN; приложение явно показывает
  недоступность тестового адреса. Использован зарезервированный `192.0.2.1`, к
  физическому принтеру команды не отправлялись.
- [x] Проверка скопированного в `.service` unit с подставленным абсолютным
  путём checkout через `systemd-analyze verify` и `bash -n
  scripts/install-user-service.sh`.
- [x] `bash scripts/build-wheel.sh` — clean wheel build без повторного
  использования старого `build/lib`.
- [x] wheel установлен в чистый `/tmp`-target с `--no-deps`; импорт вне checkout вернул `APP_VERSION=0.1.0`.
- [x] Wheel из чистого коммита `f097b37` собран в `/tmp`; CLI-модули, включая
  `maintenance.py` и `material_drying.py`, вошли в архив, а `METADATA` содержит
  `anycubic-cloud-api` только для `extra == "cloud"`.
- [x] Wheel из чистого коммита `5cd3426` собран в `/tmp`; в архив вошёл
  `material_usage_import.py`, Cloud-зависимость осталась только в optional extra.
- [x] Wheel из чистого коммита `3d51192` собран в `/tmp`; в архив вошёл
  `material_usage_import.py` с отдельной сводкой provenance по источникам.
- [x] Wheel 0.1.0 текущего checkout собран из изолированной копии в `/tmp`,
  установлен в отдельный target и CLI `--help` проверен из-за пределов checkout.
  `history_pdf.py`, `history_xlsx.py` и `reporting.py` вошли в wheel; Matplotlib и
  XlsxWriter остались только extras `reports` и `xlsx`, без базовых требований.
- [x] Новые PDF отчёты RU/EN визуально проверены после рендеринга; XLSX книги
  RU/EN открыты в LibreOffice, обзорная страница вписывается в одну страницу по
  высоте. Экспортные команды проверены в suite.
- [x] GTK smoke и реальные RU/EN screenshots в X11: компактный OSD `520×470`, камера `520×780`, настройки `640×480`.
- [x] Живой LAN/camera smoke на Kobra S1: handshake, печать, температуры, ACE и JPEG preview.
- [x] user-systemd: `active/running` после установки и `inactive/dead`, `Result=success`, `ExecMainStatus=0` после SIGINT.
- [x] Freedesktop desktop entry uses the installed launcher and is independent
  of Cinnamon; session notifications use the standard Notifications D-Bus API.
- [x] ffmpeg на целевой машине: версия `n9.0.2`; camera pipeline использует `fps=10`, масштаб `460×259`, bounded queue размера 2.

## Перед установкой на новой машине

1. Установить системные GTK3/PyGObject и `ffmpeg`.
2. Создать `.venv`, установить `.[dev]` (для GTK smoke также `.[gui]`).
   Для Cloud установить `.[cloud]` отдельно: extra подтягивает
   `anycubic-cloud-api` под GPL-3.0-or-later; перед распространением такой
   комбинированной сборки требуется отдельная проверка лицензионных условий.
3. Проверить LAN Mode, IP и команду `./.venv/bin/python kobra_osd.py --ip PRINTER_IP`.
4. Для меню приложений выполнить `bash scripts/install-desktop-entry.sh`;
   для автозапуска добавить `--autostart`.
   При необходимости выполнить `bash scripts/install-user-service.sh` в
   активной графической сессии и проверить `systemctl --user status kobra-osd.service`.
5. В Wayland проверить размещение и stacking средствами текущего композитора;
   OSD не может установить глобальные координаты или always-on-top сам.
6. Сохранить rollback: предыдущий wheel/checkout и файл
   `~/.config/kobra-osd/settings.json`; unit можно отключить командой
   `systemctl --user disable --now kobra-osd.service`.

## Выпуск wheel

1. Обновить версию `X.Y.Z` в `pyproject.toml` и отправить тег `vX.Y.Z`.
2. Проверить черновой GitHub Release: workflow сверяет тег с версией и
   прикладывает собранный wheel.
3. Проверить содержимое wheel и release notes, затем вручную опубликовать
   черновик. Cloud extra в wheel не включён.

## Внешние и целевые проверки

- [ ] Если заявляется Cloud-совместимость: проверить auth mode/region и выбор
  принтера с действующим Cloud-токеном.
  Read-only auth/listing запрос 2026-12-15 завершился timeout через 30 секунд;
  список принтеров не получен.
- [ ] Физический обрыв LAN и восстановление на том же принтере: не выполняется
  автоматически, чтобы не вмешиваться в текущую печать; transport recovery
  покрыт отдельным контрактным тестом.
- [ ] Проверить на Kobra S1 завершение, отмену и ошибку задания, список файлов и
  системные уведомления в безопасном окне; действующий LAN/camera smoke уже
  подтверждён отдельно.
- [ ] Если заявляются Cloud-события: проверить реальные поля с токеном и
  обезличенными payload-примерами.
- [ ] Проверить клавиатурную навигацию и произносимые подписи с Orca; экранный
  диктор в текущем окружении не установлен.
- [ ] Установить собранный wheel на чистую целевую Debian/Ubuntu desktop-машину,
  проверить GTK/PyGObject, ffmpeg, desktop entry, user service и rollback.

## Условия коммерческой публикации

- [ ] Зафиксировать поддерживаемые дистрибутивы, desktop-среды, архитектуры и
  рекомендуемый способ установки; проверить их на чистых системах.
- [ ] Решить, поставляется ли GPL-3.0-or-later `anycubic-cloud-api` вместе с
  продуктом, отдельно как optional extra или не включается в коммерческий
  дистрибутив; подтвердить лицензионные обязанности для выбранного варианта.
- [ ] Опубликовать адрес security disclosure и канал поддержки; добавить
  пользовательскую информацию о сборе и хранении данных, локальных резервных
  копиях и включаемых пользователем внешних интеграциях. Не обещать уровень
  поддержки или приватности, пока условия не утверждены владельцем продукта.
