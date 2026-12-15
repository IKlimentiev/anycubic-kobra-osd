# Contributing

Contributions are welcome. Before opening a pull request, check the existing
issues and describe the problem or proposed change clearly.

## Development setup

The project targets Python 3.13 and Linux with GTK 3/PyGObject. Create an
environment and install the development and GUI dependencies:

On Debian/Ubuntu, first install the GTK build dependencies:

```bash
sudo apt-get install build-essential gobject-introspection \
  libgirepository-2.0-dev libcairo2-dev libgtk-3-dev pkg-config \
  gir1.2-gtk-3.0
```

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev,gui]'
```

Run the local checks before submitting changes:

```bash
.venv/bin/ruff format --check .
.venv/bin/ruff check .
.venv/bin/python -m pytest -q
bash scripts/build-wheel.sh
```

The GTK smoke test needs a display. On headless Linux, run it under Xvfb:

```bash
xvfb-run -a .venv/bin/python -m pytest -q tests/test_gtk_smoke.py
```

## Changes to printer support

Keep library-documented support, parser-derived expectations, and hardware
observations distinct. Update `PRINTER_COMPATIBILITY.md` and
`TELEMETRY_COVERAGE.md` when evidence or field coverage changes. Remove tokens,
serial numbers, printer names, IP addresses, and other identifying details from
logs and protocol samples before attaching them to an issue.

Telemetry and inventory features must remain read-only. The explicitly scoped
LAN controls in the GTK controls dialog may pause, resume, or stop a print,
finish an ACE filament feed, change the printer light, set target temperatures,
and select a print speed mode. Keep these controls limited to documented or
clearly identified community commands, require confirmation for consequential
changes, and never send a printer command during automated checks.

## Pull requests and commit messages

Keep pull requests focused and explain the user-visible effect, implementation,
and checks performed. Include screenshots for visible UI changes when possible.
Report checks that could not run and the reason.

Write commit subjects in English, with a clear action and object, for example:

- `Add printer compatibility matrix`
- `Fix Cloud printer selection`
- `Document Linux desktop setup`

Avoid vague subjects such as `sync`, `update`, or `fixes`.
Dependabot may open dependency update pull requests weekly; review their
compatibility and CI results before merging.

## Releases

Set the project version in `pyproject.toml` using `X.Y.Z`, then push the matching
tag `vX.Y.Z`. The release workflow checks the match, builds a wheel, and opens a
draft GitHub Release. Review the wheel and release notes before publishing the
draft. Cloud support is an optional extra and is not bundled into the wheel.

---

# Участие в проекте

Предложения и исправления приветствуются. Перед pull request проверьте
существующие issues и ясно опишите проблему или предлагаемое изменение.

## Настройка разработки

Проект рассчитан на Python 3.13 и Linux с GTK 3/PyGObject. Создайте окружение
и установите зависимости разработки и GUI:

В Debian/Ubuntu сначала установите системные зависимости для сборки GTK bindings:

```bash
sudo apt-get install build-essential gobject-introspection \
  libgirepository-2.0-dev libcairo2-dev libgtk-3-dev pkg-config \
  gir1.2-gtk-3.0
```

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev,gui]'
```

Перед отправкой изменений выполните локальные проверки:

```bash
.venv/bin/ruff format --check .
.venv/bin/ruff check .
.venv/bin/python -m pytest -q
bash scripts/build-wheel.sh
```

Для GTK smoke-теста нужен дисплей. В headless Linux используйте Xvfb:

```bash
xvfb-run -a .venv/bin/python -m pytest -q tests/test_gtk_smoke.py
```

## Изменения поддержки принтеров

Разделяйте поддержку, описанную библиотекой, ожидания по парсеру и наблюдения
на реальном устройстве. Обновляйте `PRINTER_COMPATIBILITY.md` и
`TELEMETRY_COVERAGE.md`, если меняются доказательства или покрытие полей.
Перед публикацией логов и протокольных примеров удаляйте токены, серийные
номера, имена принтеров, IP-адреса и другие идентифицирующие данные.

Телеметрия и складские функции должны оставаться только на чтение. Явно
обозначенное управление по LAN в диалоге GTK может ставить печать на паузу,
продолжать или останавливать её, завершать подачу филамента ACE, переключать
подсветку, задавать целевые температуры и выбирать режим скорости. Используйте
только документированные или явно обозначенные community-команды, запрашивайте
подтверждение для значимых изменений и никогда не отправляйте команды принтеру
во время автоматических проверок.

## Pull request и сообщения коммитов

Держите pull request сфокусированным; объясняйте эффект для пользователя,
реализацию и выполненные проверки. Для изменений интерфейса по возможности
добавляйте скриншоты. Указывайте проверки, которые не удалось выполнить, и
причину.

Пишите сообщения коммитов на английском: действие и объект должны быть понятны
из одной строки. Например: `Add printer compatibility matrix` или
`Fix Cloud printer selection`. Не используйте расплывчатые сообщения вроде
`sync`, `update` или `fixes`.
Dependabot может каждую неделю открыть pull request с обновлением зависимостей;
перед объединением проверьте совместимость и результаты CI.

## Выпуск wheel

Задайте версию `X.Y.Z` в `pyproject.toml` и отправьте совпадающий тег
`vX.Y.Z`. Workflow проверит соответствие версий, соберёт wheel и создаст
черновик GitHub Release. Проверьте wheel и release notes перед публикацией
черновика. Cloud support — дополнительный пакет и в wheel не включается.
