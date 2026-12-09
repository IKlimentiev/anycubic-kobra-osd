# Contributing

Contributions are welcome. Before opening a pull request, check the existing
issues and describe the problem or proposed change clearly.

## Development setup

The project targets Python 3.13 and Linux with GTK 3/PyGObject. Create an
environment and install the development and GUI dependencies:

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

The OSD is read-only. Changes must not send commands that move, heat, calibrate,
or otherwise control a printer unless the project scope is explicitly changed.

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

---

# Участие в проекте

Предложения и исправления приветствуются. Перед pull request проверьте
существующие issues и ясно опишите проблему или предлагаемое изменение.

## Настройка разработки

Проект рассчитан на Python 3.13 и Linux с GTK 3/PyGObject. Создайте окружение
и установите зависимости разработки и GUI:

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

OSD работает только на чтение. Изменения не должны отправлять команды движения,
нагрева, калибровки или иного управления принтером, если область проекта явно
не будет изменена.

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
