# Repository Guidelines

## Project Structure & Module Organization

This is a flat Python 3.13 application for monitoring Anycubic printers on Linux with GTK 3. `kobra_osd.py` builds the OSD, `cli.py` provides command-line entry points, and modules such as `telemetry.py`, `printer_session.py`, and `cloud_*.py` handle printer data and runtime services. Tests and sample fixtures live in `tests/`; icons, screenshots, and packaging helpers are in `icons/`, `screenshots/`, and `scripts/`. Follow `VISUAL_STYLE.md` for UI tokens and layout rules, and update compatibility or telemetry documentation when printer evidence changes.

## Build, Test, and Development Commands

Create a virtual environment and install development plus GTK dependencies with `python3 -m venv .venv` and `.venv/bin/pip install -e '.[dev,gui]'`. Run the project checks before submitting:

```bash
.venv/bin/ruff format --check .
.venv/bin/ruff check .
.venv/bin/python -m pytest -q
bash scripts/build-wheel.sh
```

GTK smoke checks need a display; on headless Linux use `xvfb-run -a .venv/bin/python -m pytest -q tests/test_gtk_smoke.py`.

## Coding Style & Naming

Use Python 3.13 syntax, four-space indentation, `snake_case` for modules/functions, and `PascalCase` for classes. Ruff targets Python 3.13 with a 120-character line length. Keep user-facing text in `localization.py` and shared UI colors and spacing in `ui_tokens.py`; avoid one-off styling values when a shared token fits.

## Testing Guidelines

Add or update focused pytest cases in `tests/test_<area>.py`; keep fixtures sanitized and deterministic. Cover both Russian and English strings when changing visible text. For GTK changes, run the real GTK smoke test and inspect rendered states in both locales for clipping, spacing, and contrast. Automated checks must not send commands to a printer.

## Commits and Pull Requests

Use concise English commit subjects with an imperative action and object, such as `Fix Cloud printer selection`. Keep pull requests focused and describe user impact, implementation, and checks performed. Include screenshots for visible UI changes when possible, and state which checks could not run. Remove tokens, serial numbers, printer names, and network addresses from logs or fixtures before sharing them.
