# Telemetry coverage

This document records what the installed Anycubic libraries expose and where
the OSD keeps it. It is intentionally based on the public typed models, not
on guessed MQTT field names.

The current environment uses:

- `anycubic-lan 0.1.3`
- `anycubic-cloud-api 0.4.38`

## Data flow

```text
LAN MQTT report
  -> anycubic-lan Report / Envelope
  -> merged PrinterState
  -> Snapshot + TelemetryEvent history
  -> compact HUD / detail window

Cloud API + MQTT
  -> AnycubicPrinter + AnycubicProject
  -> Snapshot
  -> compact HUD / detail window
```

LAN raw reports are observed before the library merges them. This preserves
short-lived events such as filament feeding and nozzle purging, which are not
stored as persistent fields in `PrinterState`.

## Work plan and result

1. Inventory the installed library dataclasses and report kinds. Done: the
   audit uses `anycubic-lan 0.1.3` schemas and a live read-only query.
2. Compare each library field with `Snapshot`, event history, compact HUD and
   detail view. Done: the matrix below records retained, displayed and
   intentionally omitted data.
3. Close high-value normalization gaps. Done: chamber availability, raw speed
   mode, previous job, camera URL/availability, all lights, peripheral
   dataclass values, AI fields, channel hints, capability flags and external
   holder values are now retained for details.
4. Repeat the live audit and run tests/screenshots. Done: 19 live callbacks,
   69 tests, lint/compile checks and a populated GTK3 detail-window capture.

## Status matrix

| Source | Values | OSD result |
| --- | --- | --- |
| LAN numeric print status | `1` printing, `2` complete, `3` cancelled, `4` downloading, `5` checking, `6` preheating, `7` slicing, `9` levelling | Localized status and phase |
| LAN job state | printing, paused, pausing, resuming, stopping, finished, failed, cancelled and firmware-specific strings | Localized status; known phase or preserved raw value |
| LAN print event | feeding, unfeeding, nozzle purging, progress/update, command refusal | `TelemetryEvent`, event history, detail view |
| Cloud project status | Same numeric family plus `levelling` and firmware text states | Localized status and phase |
| ACE drying | status, target temperature, duration, remaining time, humidity | ACE state line and full detail view |
| ACE feed | source, slot, unit/box where available | ACE state and raw event details |
| Printer errors | report kind, code, message | Error line and detail view |

Unknown statuses are not converted to `Готов`/`READY` when the printer is
busy. The raw value remains available in the detail view and debug log.

## LAN fields

`PrinterState` is richer than the compact HUD. The current mapping is:

| Library field | Normalized result | Compact HUD | Detail view | Note |
| --- | --- | --- | --- | --- |
| name/model/IP/firmware | yes | identity | yes | retained and displayed |
| `printer_state`, job state, `print_status_raw` | yes | status | raw + localized | unknown values stay raw |
| current `Job` filename/task/progress/layers/time/material | yes | main metrics | yes | `name` is shown compactly, full filename retained |
| `Job.local_task` and `last_job` | yes | no | yes | added after audit |
| `speed_mode_raw` / derived speed preset | yes | preset | preset + raw | LAN has no speed percentage field |
| nozzle/bed/chamber temperatures | yes | nozzle/bed | all | chamber is `—` when `has_chamber` is false |
| fans | yes | main fan | all | auxiliary and box values retained |
| axis position | yes | no | yes | may be absent until axis report |
| `camera_url`, camera presence | yes | camera state | URL + availability | URL is not drawn on the compact HUD |
| all lights | yes | selected light | all lights | selected controllable light remains compact value |
| peripherals | yes | partial indicator | all values | handles the library dataclass, not only mappings |
| feature flags | true values + all flags | true values | all flags | false values are now visible in details |
| AI settings | status + all scalar/list fields | status | all fields | raw protocol values are preserved |
| ACE boxes/slots/drying/feed | yes | bounded summary | all units/slots | compact HUD remains intentionally bounded |
| `channel_no`, loaded-slot hints | yes | active color | channel + slots | supports active-filament audit |
| external filament holder | key summary + key/value details | summary | values | raw mapping is normalized, not hidden |
| errors | yes | error indicator | code/message | library stores open errors by report kind |
| meaningful event envelope | typed fields + payload keys | latest state | latest/history | raw payload values are not copied into the UI |

The following are not LAN-library fields and therefore remain `—` in LAN
mode: download percentage, signal strength and a separate camera streaming
state. They are cloud/API concepts, not losses in the LAN adapter.

The file-upload URL is deliberately redacted and not exposed by the OSD. Raw
MQTT envelope `data` values are also intentionally not persisted in the UI:
the event keeps safe envelope metadata and payload field names, while typed
state fields carry the supported values. This avoids leaking credentials or
large protocol payloads while making coverage gaps auditable.

## Live read-only audit

Command used on 2026-11-29:

```text
.venv/bin/python scripts/telemetry_audit.py --ip 192.168.50.114 --timeout 10
```

The audit kept the MQTT connection open after the first usable response and
received 19 merged-state callbacks. The most complete state had score 16 and
contained:

- active job `1129-2013-Air_fryer_knob-Body_plate(01)_PETG_0.12_46m24s.gcode.3mf`,
  raw state `printing`, numeric status `1`, progress `34%`, layer `47/209`,
  and a previous completed job;
- two ACE boxes with 8 slots, PETG/PLA Matte materials, RGB colors and an
  active slot in the first box;
- AI settings, camera URL, all three peripherals, XYZ position and one light;
- no chamber sensor (`has_chamber=false`), no external holder payload and no
  active `channel_no` in that sampling window.

The OSD therefore displays status/phase, job, temperatures, fans, speed,
camera availability, peripherals, capabilities, ACE summary and details. It
does not invent a chamber temperature, speed percentage, download progress,
signal strength or active filament channel when the library did not report
one. The full redacted evidence is written outside the repository by the
audit command so credentials and upload URLs are not committed.

### Refresh on 2026-12-09

A second passive audit on the same printer received a usable `PrinterState`
with `anycubic-lan 0.1.3`. The printer was actively printing: state `busy`, job
phase `printing`, progress 38%, layer 68/211, and 25 minutes remaining. Both
ACE boxes were present, and `has_chamber` remained false. The selected state
had coverage score 16. The job name and raw report payload are omitted here.

Because a print was active, this session did not interrupt the LAN connection
to test physical recovery. The refreshed capture confirms passive telemetry
only; it does not change the separate target-environment gates in
`TECHNICAL_BACKLOG.md` and `RELEASE_CHECKLIST.md`.

The compact HUD deliberately shows only the highest-value subset. The detail
window is opened by clicking the status pill or pressing `D`.

## Cloud fields

Cloud normalization keeps the corresponding printer and project data where
the API exposes it:

- project status, raw status code, status message and download progress;
- progress, layers, elapsed/remaining time and completion estimate;
- task/project metadata, speed mode and speed percentage;
- printer name, model, firmware, chamber and fan values;
- camera, signal, peripheral, capability and light state;
- Cloud error code/message;
- ACE temperature, humidity, drying, feed and full slot metadata.

Some LAN-only fields are legitimately unavailable in Cloud mode, especially
the local IP, local camera stream URL, live axis position before an explicit
axis request, and raw local MQTT envelopes.

## Known limits

- The library does not expose a public report-listener API, so the application
  uses a small compatible observer around the LAN client's internal message
  handler. It does not publish commands or alter the merge behavior.
- Firmware-specific phase strings remain open-ended. Unknown values are
  retained and should be added to the alias table only after live evidence.
- The compact ACE drawing shows at most two units and four slots per unit;
  the detail model keeps every unit and slot returned by the library.
- Active calibration/drying operations are not started automatically during
  tests. They require a deliberate live-printer test because they change
  printer state.

## Add-on data functions

- LAN file metadata is queried with the observed `file/listLocal` request. It
  is available as `--list-files`; the printer must be in LAN Mode. This uses a
  separate MQTT connection, so close the OSD before querying because only one
  LAN client is accepted at a time.
- The file-list reply contains names, sizes, timestamps and plate numbers. The
  protocol evidence does not establish a safe file-download operation, so the
  OSD does not fetch files or remote previews. It can extract an embedded PNG
  preview from a sliced `.3mf` already on the computer.
- Captured reason codes are mapped only for 10401 (user pause), 10601 (user
  stop), and 11518 (filament stuck). The last was observed on a Kobra 3 in
  community hardware reports and is not yet revalidated on this Kobra S1.
  Other codes and printer messages remain visible as received.
- Print history stores the last observed ACE unit/slot feeding event. The LAN
  protocol reports `supplies_usage` in millimetres; it is converted to grams
  only for a spool with user-entered material density and filament diameter.
  Explicit gram values can be used without conversion. Cloud values without a
  unit suffix remain unknown. User-entered spool baselines are local, keyed to
  a one-way printer-IP hash, and must be reset after replacing a spool.
- `--camera-snapshot` requests one frame from the configured local stream and
  writes a bounded PNG. It does not record continuous video.
- `--additional-ip` starts a GTK window and telemetry worker for each extra
  LAN printer. Additional-device histories are separate; the primary device
  retains the existing default history file.
