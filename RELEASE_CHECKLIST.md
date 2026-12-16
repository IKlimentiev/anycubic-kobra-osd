# Release checklist

Короткий checklist перед переносом Kobra S1 OSD на другую машину. Команды
запускаются из корня checkout и используют `./.venv/bin/python`. Текущие
автоматические проверки запускались локально через `act`; hosted GitHub jobs
ещё не запускались.

## Подтверждено в текущем checkout

- [x] `py_compile` всех runtime-модулей.
- [x] Полный текущий suite с hash-pinned lock на Python 3.13.18 и 3.14.4 —
  по 144 passed, 5 subtests passed, покрытие 72%; GTK smoke прошёл без skip и
  warnings на доступном X11 display.
- [x] `python -m pytest -q tests/test_gtk_smoke.py` на текущем коде — 2 passed;
  отдельный X11 smoke подтвердил `WM_CLASS` Kobra X как
  `io.github.kobra_s1_osd-kobra-x` / `KobraXOSD`.
- [x] `./.venv/bin/ruff format --check .`, `./.venv/bin/ruff check .` и
  `git diff --check`.
- [x] `pip check`, `mypy` для трёх типизированных модулей и
  `pip-audit --skip-editable`; известных уязвимостей в установленных зависимостях
  не найдено.
- [x] Текущая Python 3.13.18/3.14.4 матрица прошла локально с тем же lock-файлом;
  более ранний прогон workflow через `act` использовал Ubuntu 24.04.
- [ ] Запустить hosted GitHub CI и подтвердить upload-artifact после push.
  Текущий artifact server `act` не принимает поле `mime_type` pinned action,
  поэтому локальный запуск release job остановился на загрузке артефакта.
- [ ] Проверить авто-палитру реальными GTK-снимками в Cinnamon, GNOME и KDE:
  светлая/тёмная схемы, изменение темы во время работы, portal backend включён
  и недоступен. GTK3 `init_check()` ранее не открыл текущий display; до этой
  матрицы цветовая приёмка остаётся неподтверждённой.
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
- [x] Wheel 0.1.0 из текущего checkout собран через `scripts/build-wheel.sh`,
  установлен в чистый `/tmp`-target и проверен вне checkout; в архив вошёл
  `cloud_history.py`, CLI вернул версию `0.1.0`, а Cloud SDK остался в metadata
  только как optional extra `cloud`.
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

## Требует отдельного целевого доступа

- [ ] Cloud auth mode/region и выбор принтера: нужен действующий Cloud-токен.
  Read-only auth/listing запрос 2026-12-15 завершился timeout через 30 секунд;
  список принтеров не получен.
- [ ] Физический обрыв LAN и восстановление на том же принтере: не выполняется
  автоматически, чтобы не вмешиваться в текущую печать; transport recovery
  покрыт отдельным контрактным тестом.
- [ ] Проверка реальных Cloud-событий и полей: нужны токен и обезличенные
  payload-примеры.
