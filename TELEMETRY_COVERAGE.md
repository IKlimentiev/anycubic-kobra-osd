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
  -> Snapshot + TelemetryEvent history + report freshness/schema summary
  -> compact HUD / detail window

Cloud API + MQTT
  -> AnycubicPrinter + AnycubicProject
  -> Snapshot + last successful API update time
  -> headless collector -> SQLite history/timeline -> private local IPC
  -> compact HUD / detail window
```

`kobra-osd-collector` can own this data flow without loading GTK. It uses the
same `telemetry.Monitor`/`CloudMonitor`, domain normalizers, print-session
checkpoint and timeline stores as the GUI. A GUI started while its profile
socket exists subscribes to snapshots; if its camera setting is enabled, it can
request camera activation and open the LAN video stream independently. Direct
GUI mode and service mode share a per-profile process lock so they cannot create
two telemetry connections.

The durable process history remains normalized: print outcomes, crash-recovery
checkpoints and a sparse sample about every 30 seconds during active connected
prints. The sample retains the fields listed in the timeline schema below;
short-lived LAN events and raw report values remain bounded in-memory evidence,
not an unbounded payload archive. Unknown and absent fields stay unknown.

## Background-collection protocol audit

The headless service deliberately reuses `anycubic-lan` instead of opening a
second MQTT connection or adding another protocol dependency. The library's
[protocol notes](https://github.com/Nino6689/anycubic-lan/blob/main/docs/PROTOCOL.md)
describe a subscribe-plus-query flow: the printer does not continuously publish
all state without requests. They also record that `print_speed_pct` may arrive
only inside a `print` start/update report. The existing monitor already queries
the reports and observes those envelopes before state merge, and the normalized
speed percentage is retained only for the matching task. Consequently, this
backend change moves ownership and persistence; it does not claim that every
unmapped protocol value is now captured.

LAN raw reports are observed before the library merges them. This preserves
short-lived events such as filament feeding and nozzle purging, which are not
stored as persistent fields in `PrinterState`.

## Gradient and camera end-to-end checks

Repeated code-and-fixture audit on 2026-12-14 (no live printer query):

| Received value | Ingest and normalization | What the user sees | Guard against data loss |
| --- | --- | --- | --- |
| LAN ACE slot `color_group` | `_ObservedLanClient` parses the raw report before the LAN library; `telemetry._remember_ace_color_groups` caches by physical box ID and slot index; `domain.lan_snapshot` builds `ace_details`; `_apply_ace_color_groups` overlays raw palettes | GTK ACE cells render interpolated color stops; detail text lists slot/material/status metadata | A partial report updates only fields it contains. Missing, null, and malformed palettes preserve the last valid value; only explicit `[]` clears that slot. |
| Cloud ACE slot `color_group` | `domain.cloud_ace_boxes` carries the field into `ace_details`; `filament_color_group` validates and converts RGB/RGBA stops | Same GTK ACE gradient renderer | Unit coverage verifies the Cloud adapter and normalized stops. |
| Camera quality selection | Settings/CLI value -> `CAMERA_QUALITY_MODES` -> FFmpeg width/height and frame-interval filter -> bounded PPM decoder | Badge reads dimensions from decoded PPM frames, then shows the actual recent frame-update rate | Automated checks compare all three mode caps with RU/EN labels; local FFmpeg smoke checks effective dimensions/FPS and no upscaling. |

The compact GTK HUD can draw up to four ACE units and four slots per unit.
The text detail view retains every normalized unit and slot but lists filament
metadata rather than swatch colors. When the legacy fallback summary is used
without `ace_details`, only its single RGB color is available to draw.
In Cloud mode, firmware metadata can report more ACE units than the detailed
telemetry list. The OSD keeps those additional units visible with unknown slot
data and without assigning a physical ID or inventing filament state.

The video badge reports the dimensions of frames received and decoded by the
OSD, before they are scaled to fit the preview. Its FPS is calculated from
recent decoded/displayed frame timestamps; it is not the camera's advertised
or raw-stream FPS. The two-frame queue keeps the newest frames, so a slow
source or UI can report a lower value than the selected profile's ceiling.
The profile labels and FFmpeg filter are ceilings, not promises about the
camera source. The camera API does not expose a separately verified nominal
source FPS in this path.

The telemetry detail window lists the last-seen age for each LAN report kind
and the last successful Cloud API update. A report kind is marked stale after
twice the configured poll interval, with a 10-second minimum. This is a
per-report freshness signal; it does not claim that every optional field in a
partial report was present.

The compact HUD adds a short amber freshness warning only after an observed
`info` or `tempature` report goes stale; when ACE data is present, a stale
`multiColorBox` report also raises it. Unseen report kinds do not trigger this
warning, and Cloud freshness remains covered by the overall snapshot age.

LAN report field names and primitive/container types are summarized in memory
for the current connection only. The bounded schema view counts observations
and their latest time, but never stores raw values, full MQTT payloads, upload
URLs or credentials. It retains up to 256 distinct field/type combinations,
samples only the first two items of nested arrays, and applies fixed depth and
node limits. The details window shows a recent, per-report-kind selection for
review alongside the coverage matrix without pretending every field is new or
unmapped. One explicitly allowlisted value is retained separately: numeric
`data.settings.print_speed_pct` from a LAN `print` start/update report is
attached to the active job's in-memory snapshot when its task ID matches. It
is cleared on a new start, a terminal/idle state or a different task ID; no
raw payload is copied. Cloud mode has no equivalent raw LAN envelope; it
reports the last API update time only.

The detail view makes recent ACE feed events explicit, including the reported
source, unit/box and slot when those fields are available. Printer-specific
reason codes remain mapped only when supported by observed evidence; unknown
codes and firmware states remain visible as received.

The compact HUD shows a reported feed event near the ACE cards for at most 10
seconds, using its received time rather than an unverified printer timestamp.
Pause reasons reuse the existing evidence-backed reason mapping. Unknown codes
remain raw. A camera that stops delivering frames after startup gets an
in-preview warning after 3 seconds; this is based on the last frame accepted
by the UI, not a measured source or network failure.

Camera diagnostics in the detail view include the last displayed-frame age,
frames handed to the UI, frames replaced in its bounded latest-frame queue,
decoder/stream errors and camera process restarts. Queue replacements are not
source packet-loss measurements. End-to-end camera latency cannot be measured
because the current stream path does not expose a verified source timestamp.

### Passive LAN capture on 2026-12-14

A read-only 8-second run of the application monitor received 44 merged state
updates across eight report kinds (`info`, `tempature`, `fan`, `light`,
`multiColorBox`, `aiSettings`, `peripherie`, `axis`). No print-state event was
active during this capture, so it did not validate pause/resume or feed
transitions. The nested ACE schema included `color`, `color_group`, material
type, SKU, slot status/edit status, consumables percentage, drying fields and
feed-status fields. The normalized `Snapshot` contained corresponding ACE
details, gradients, remaining percentages, thermal/fan values, capabilities,
position, lights and AI fields. No raw field values were written to the audit
summary, and no printer control commands or camera stream were used.

The synthetic FFmpeg run exposed and fixed a real rate mismatch: formatting
the 15 FPS interval to six decimal places rounded it up, so a 30 FPS test
source yielded 10 FPS. The filter now applies a nanosecond-scale margin below
the mathematical interval. A 2-second local test source measured 10, 15 and 30 FPS
for the three profiles; the 1280×720 source stayed at that size in `high`,
and a separate 320×240 source stayed 320×240. These are local FFmpeg results,
not measurements from the printer camera.

Regression coverage now includes reordered ACE boxes, one-slot updates,
missing and malformed palette fields, and explicit clears. Existing Cloud
palette coverage verifies the other adapter path. These checks use synthetic
payloads and a local test pattern; this audit did not read the physical
printer or its camera.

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
| current `Job` filename/progress/layers/time | yes | job, progress, remaining, layers, print-time hint | job text + progress chart | `name` is shortened visually; full filename stays in `Snapshot` |
| `Job.local_task` and `last_job` | yes | no | yes | added after audit |
| `Job.supplies_usage` | yes | no live metric | print history | LAN value is aggregate millimetres; conversion to grams requires known spool density and diameter |
| `speed_mode_raw` / derived speed preset | yes | preset | preset + raw | A separate percentage is read only from `print` start/update `data.settings.print_speed_pct`; it is shown for the matching current job. |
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
state. They are cloud/API concepts, not losses in the LAN adapter. The
percentage from a print settings report is transient: if the printer does not
send a start/update report with that setting during the observed job, the OSD
leaves it unknown.

The file-upload URL is deliberately redacted and not exposed by the OSD. Raw
MQTT envelope `data` values are also intentionally not persisted in the UI:
the event keeps safe envelope metadata and payload field names, while typed
state fields and the single allowlisted print percentage carry supported
values. This avoids leaking credentials or large protocol payloads while
making coverage gaps auditable. The upstream protocol notes that this
percentage appears only on `print` start/update reports; it has not yet been
captured from this physical printer in this run. See the [LAN protocol
notes](https://github.com/Nino6689/anycubic-lan/blob/main/docs/PROTOCOL.md#72-commands).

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
Cloud `print_supplies_usage` is retained in the normalized snapshot and print
history. Its unit remains unknown unless the API provides one; the UI does
not invent a live usage unit.

When Cloud firmware metadata reports more ACE units than detailed telemetry,
the monitor sends one `MULTI_COLOR_BOX_GET_INFO` request after MQTT subscription
is ready. The printer reports ACE slots over MQTT; this request does not alter
print state. Missing details remain unknown if the report does not arrive.

## Known limits

- The library does not expose a public report-listener API, so the application
  uses a small compatible observer around the LAN client's internal message
  handler. It does not publish commands or alter the merge behavior.
- Firmware-specific phase strings remain open-ended. Unknown values are
  retained and should be added to the alias table only after live evidence.
- Report freshness and the raw field/type inventory are session-local. A raw
  field's presence does not by itself establish its meaning or whether it is
  represented elsewhere in the normalized Snapshot.
- The camera FPS is the decoded/displayed rate. Queue replacement counts only
  frames superseded in the OSD's two-frame queue; it does not count camera or
  network packet loss.
- The compact GTK ACE drawing shows at most four units and four slots per
  unit; the detail model keeps every unit and slot returned by the library.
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
- Cloud project/file details are already read through the installed Cloud API
  adapter and read-only `--list-cloud-files`. Cloud/slicer G-code metadata can
  include estimated time and per-material usage, but these are planned values,
  not measurements from the active print. Local `.3mf` inspection has the same
  provenance boundary and does not change inventory or print history.
- Klipper/Moonraker objects may add motion, heater, fan and print-stat fields
  only when a Moonraker server is already exposed by the printer. The current
  optional `:7125` integration reads ACEPRO status; availability of general
  Moonraker objects on this Kobra S1 has not been confirmed. A firmware mod is
  not installed for this telemetry audit.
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
