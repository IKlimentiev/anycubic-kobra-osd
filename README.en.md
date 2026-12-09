# Anycubic OSD

**A compact monitor for Anycubic FDM printers on Linux with GTK 3.** It reads
printer telemetry over LAN or Anycubic Cloud and shows print progress,
temperatures, ACE status, and a local print history. The app sends no printer
control commands. Kobra S1 is the project's primary model; support for other
models depends on protocol and telemetry compatibility.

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
- Russian and English UI with a transparent window; placement and stacking
  depend on the display protocol and compositor;
- local settings and token storage with restrictive file permissions.

Click the status or press `D` to inspect detailed telemetry, printer errors,
ACE data, and recent protocol events. The camera is available in LAN mode only.
Cloud telemetry currently uses API polling.
See [the printer compatibility matrix](PRINTER_COMPATIBILITY.md) for the
evidence level and limitations for models beyond the Kobra S1.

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
`bash scripts/install-desktop-entry.sh`. Remove
`$XDG_DATA_HOME/applications/kobra-s1-osd.desktop` (usually
`~/.local/share/applications/kobra-s1-osd.desktop`) to uninstall the launcher.
This uses the standard Linux desktop entry and does not require Cinnamon.
To start the app automatically when logging in, run
`bash scripts/install-desktop-entry.sh --autostart`; it writes to
`$XDG_CONFIG_HOME/autostart/kobra-s1-osd.desktop` (usually
`~/.config/autostart/kobra-s1-osd.desktop`). Remove that file to disable
autostart.

On X11 the app requests its saved position and an above-windows state. On
Wayland the compositor controls placement and stacking; enable always-on-top in
its window settings when available. Drag the OSD by its top area to reposition
it.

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
Settings. Print lifecycle events appear through the freedesktop Notifications
D-Bus service when available in the desktop session. Disable them in Advanced
Settings or with `--no-notifications`. Printer IPs, tokens, and raw network
payloads are not stored in the history file.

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
are counted separately. Usage is grouped only when its unit is known. The LAN
protocol reports extruded filament length in millimetres, not grams. If a
filament-feed event names an ACE and slot, history records that slot. This
tracks reported usage by slot, not the physical weight of a spool.

Stop the OSD before listing files in the printer's local storage:

```bash
.venv/bin/kobra-osd --list-files --ip 192.168.1.50
```

The printer accepts one LAN MQTT client at a time, so do not run the catalog
query beside the OSD window. A sliced `.3mf` file already on this computer can
have its embedded preview extracted to PNG:

```bash
.venv/bin/kobra-osd --extract-preview model.gcode.3mf
```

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

Cloud tokens are kept in Secret Service when available, otherwise in the
protected settings file. Camera streaming is local to the printer LAN.

## Project notes

- [Architecture](ARCHITECTURE.md)
- [Telemetry coverage](TELEMETRY_COVERAGE.md)
- [Visual style](VISUAL_STYLE.md)
- [Technical backlog](TECHNICAL_BACKLOG.md)
- [Release checklist](RELEASE_CHECKLIST.md)

The project supports stock Kobra S1 firmware; Rinkhals is not required. See the
[compatibility matrix](PRINTER_COMPATIBILITY.md) for the evidence level for
other models.
Cloud authentication variants, Cloud printer selection, and camera operation
should be checked against the target environment before relying on them.
