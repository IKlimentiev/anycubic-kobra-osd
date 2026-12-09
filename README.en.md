# Kobra S1 OSD

**A compact Anycubic Kobra S1 monitor for Linux and Cinnamon.** It reads printer
telemetry over LAN or Anycubic Cloud and shows print progress, temperatures,
ACE status, and a local print history. The OSD sends no printer control commands.

[Русская версия](README.md)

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

- LAN telemetry and Anycubic Cloud polling;
- print progress, ETA, job name, layers, nozzle and bed temperatures, speed, and material;
- ACE status and filament slots when reported by the printer;
- local print history with result, duration, and material usage;
- LAN camera preview through `ffmpeg`;
- Russian and English UI, with a transparent always-on-top window;
- local settings and token storage with restrictive file permissions.

Click the status or press `D` to inspect detailed telemetry, printer errors,
ACE data, and recent protocol events. The camera is available in LAN mode only.
Cloud telemetry currently uses API polling.

## Requirements

- Python 3.13 or newer;
- GTK 3 and PyGObject;
- an Anycubic Kobra S1 on the same LAN with LAN mode enabled, or an Anycubic
  Cloud token from a signed-in Slicer Next, web, or mobile session;
- `ffmpeg` for the camera preview.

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

For development tools and the GTK smoke-test dependency:

```bash
.venv/bin/pip install -e '.[dev,gui]'
```

The settings window can save the connection profile. For Cloud mode, set the
token through the UI, Secret Service, or an environment variable; do not pass it
as a command-line argument:

```bash
export ANYCUBIC_CLOUD_TOKEN='your-token'
.venv/bin/kobra-osd --mode cloud
```

Useful shortcuts: `D` opens telemetry details, `H` opens print history, `V`
toggles the camera preview, and `Esc` closes the OSD.

## Print history and privacy

History is stored locally in `~/.local/share/kobra-osd/print-history.json` on
Linux. It records a job only when the OSD observes both an active print and its
terminal state, so jobs completed while the app is closed are not added. The
history window can clear saved entries, and retention can be configured in
Settings. Printer IPs, tokens, and raw network payloads are not stored in the
history file.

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

Durations are totaled only when they use a recognized format; unknown values
are counted separately. Material usage is not totaled because printers may
report it in different units.

Cloud tokens are kept in Secret Service when available, otherwise in the
protected settings file. Camera streaming is local to the printer LAN.

## Project notes

- [Architecture](ARCHITECTURE.md)
- [Telemetry coverage](TELEMETRY_COVERAGE.md)
- [Visual style](VISUAL_STYLE.md)
- [Technical backlog](TECHNICAL_BACKLOG.md)
- [Release checklist](RELEASE_CHECKLIST.md)

The project targets the stock Kobra S1 firmware; Rinkhals is not required.
Cloud authentication variants, Cloud printer selection, and camera operation
should be checked against the target environment before relying on them.
