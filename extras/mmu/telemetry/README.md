# Happy Hare movement telemetry

## Overview

Motion telemetry records what the MMU does (filament moves, selector and servo moves, extruder moves, state changes) so the
web app (for example the Happy Hare Console) can replay it live or from a saved file. Three parts cooperate: Klipper produces the records, Moonraker
relays and stores them, and the web app displays them.

```
Klipper:   moves / selectors / G1 / state events -> capture (baseline + deltas) -> 0.25 s batches
               |                                                     ^ ack
Moonraker: shared upstream -> 128-record window -> browsers (WebSocket)  +  recorder -> JSONL files
               |                                                     ^ ack
Web app:   replay -> animated steps (live)   |   load a saved JSONL (offline)
```

### Klipper (Happy Hare): produces the events and the replay state

**Event sources.** Each emits a record only while someone is listening, so there is no cost when nothing is subscribed.
- filament moves, as start and outcome pairs
- selector stepper and servo moves
- G1 extrusion inside MMU commands and macros
- toolhead moves (G1 and G0 with X, Y or Z) inside MMU commands and macros
- state events: filament position, gate change, espooler start and stop, cut and release marks from the macros, configuration changes
- `toolchange` and `toolchange_end`, which bracket the load, unload and change-tool commands
- the sync-feedback controller's updates while a unit with a buffer is printing (see Sync feedback and FlowGuard below)

**Capture.** When a consumer subscribes, Klipper starts a capture.
- It holds a baseline of the full replay state plus ordered records.
- At every event it reads the state, diffs it against the last read, and writes a `state_delta` before the event record.
- It reads once more 0.25 s after the last event (never in the middle of a move). This catches values that settle late, such as the selector grip.
- It reads after every `SET_GCODE_VARIABLE`, so a macro variable it holds is recorded where it changes.
- It reads when the outermost MMU command ends, so a command that changes state without an event (a saved calibration, a sensor switched off, the MMU enabled) is recorded as it finishes. This read also compares the tunable parameters, which no other read does.
- A move already under way when the capture starts has no start record, so its outcome is not recorded either: only the state it leaves.
- The sync controller's records are the exception to the state read: they are appended as they are, with no read, no diff and nothing to settle after them. There are about two a second while printing.
- It keeps only records its consumers have not acknowledged. A 256-record cap bounds a consumer that stops acknowledging.

**Delivery.**
- A 0.25 s timer sends one batch at a time to each subscriber.
- A batch is resent after 5 s without an acknowledgement.
- A failed capture is replaced and the consumer gets a fresh baseline.

**Recording control.**
- The mode lives in Klipper: `off`, `on`, or `toolchange` (record one tool's load, the printing with it and its unload, then stop).
- Klipper decides where a `toolchange` recording begins and ends, and marks both in the stream with `recording_start` and `recording_end`.
- It is set with `MMU_TELEMETRY MODE=...`. With no parameters the command reports the current mode and the default.
- It starts at `default_telemetry_mode` from `mmu.cfg` (also a menuconfig option under Logging, default `off`, hidden from `MMU_TEST_CONFIG`).
- It is exposed as the printer variable `mmu.telemetry_mode`.
- A mode change commits the settled state, then emits a `record_mode` record so consumers act on it at the right point in the stream.
- If Moonraker is not subscribed, Klipper asks it to subscribe (`mmu_telemetry_wake`) and logs a warning if it has not within 5 s.

**File I/O.** Klipper does none.

### Moonraker (`[mmu_telemetry]`): relay, history and files

**Upstream.**
- One subscription to Klipper, shared by all browsers.
- It subscribes only while a browser is connected or a recording is running, and releases it when neither needs it.
- It acknowledges each batch to Klipper and resubscribes if Klipper closes the stream.
- At startup it reads `mmu.telemetry_mode` to resume a recording.

**Browsers.**
- It keeps a window of 512 records of moves and state for late joiners: some ten toolchanges, 1 to 2 MB of memory (an estimate).
- The sync controller's records are counted apart, up to 3600 of them, so that a long print does not push the moves out. One that leaves the window is kept in the checkpoint's `sync_feedback_history`, the last 3600 updates of each unit.
- A browser is sent the sync controller's records only if it subscribes with `sync_feedback: true`. One that does not is sent the rest, numbered as if the others had not been sent, so an older Happy Hare Console sees neither them nor a gap.
- It fans batches out over WebSocket: `server.mmu.telemetry.subscribe`, `ack`, `unsubscribe`, with `notify_mmu_telemetry` pushes. Each browser has one batch in flight.

**Recording.** The recorder follows the in-band `record_mode` records.
- `on` writes a rolling `logs/mmu-telemetry.jsonl` with up to five backups (`.1` to `.5`).
- Each `toolchange` recording is its own file, opened at Klipper's `recording_start` record with the checkpoint in force there. The start record of the command that is loading takes that record's place in the file, so a replay names the toolchange. Klipper follows its `recording_end` with `record_mode` `off`, which closes the file. It takes one of the five slots.
- A file that passes `max_log_size` is rotated in either mode, so a long print with one tool is split. Each piece opens with a checkpoint and replays on its own. The checkpoint is not counted against the size, so a piece holds its checkpoint and then up to `max_log_size` of records: a checkpoint carries what the sync controller did (up to about 0.5 MB), which may be more than a small limit.
- A recording's first checkpoint in `toolchange` mode leaves out what the sync controller did with earlier tools.
- Switching from `on` to `toolchange` closes the continuous file.
- All disk work runs on a worker thread. A write failure stops recording with a warning, and recording can start again afterwards.
- Optional settings in `[mmu_telemetry]`: `max_log_size` (default 10485760 bytes) and `log_backups` (default 5).

### Clients: display only

- A client subscribes to the stream through Moonraker, replays the baseline and the records that follow, and acknowledges each batch.
- It can also read a saved JSONL recording offline: the format is the same.
- Recording is controlled from Klipper. A client can show `mmu.telemetry_mode` and send `MMU_TELEMETRY MODE=...`, but it writes no files of its own.

### In the simulator

The simulator's bridge takes Moonraker's place. It runs the same stream protocol over its own WebSocket, and pumps the capture itself. Recording to files and the Record control do not apply there.

### Reading a recording

- The first record is a `session` baseline: the full replay state at that moment.
- `state_delta` records hold only the changed values (`path` and `value`), and come before the event that observed them.
- Event records say what happened and why (for example `movement_start` and `movement_outcome`, `selector_movement_*`, `filament_pos_changed`, `gate_changed`, `toolchange` and `toolchange_end`).
- Sync mode and retracted length have no events: they arrive only as `state_delta`.
- A `session` record in the middle of a file is a fresh baseline; a consumer restarts its replay there.

## Event subscriptions

`[mmu_telemetry]` is a separate Moonraker component; `mmu_server.py` retains its
Spoolman and file-processing responsibilities. The installer links both components
and adds `[mmu_telemetry]` (with its `max_log_size` and `log_backups` defaults) to `moonraker.conf`. New
installs also list `moonraker` in the update manager's `managed_services`, so an update restarts it; existing
installs keep their value, so restart Moonraker after updating. Existing installations need to rerun
the installer and restart Klipper and Moonraker. No Klipper or Moonraker fork is needed.

A client uses the same protocol with a real printer and the simulator:

* `server.mmu.telemetry.subscribe` returns a first replay batch with a baseline.
* `notify_mmu_telemetry` delivers subsequent batches in `params[0]`.
* `server.mmu.telemetry.ack` accepts `stream_id` and `delivery_id` after the
  consumer has applied the batch. Only one batch per subscriber is outstanding.
* `server.mmu.telemetry.unsubscribe` stops that connection's subscription.

These are authenticated Moonraker WebSocket endpoints, separate from printer
object subscriptions. A client that only needs current status subscribes to printer
objects and uses none of this. Simulator command execution still advances virtual time
without servicing sockets mid-command; recorded events are delivered afterwards.

Klipper's `extras/mmu/telemetry/api.py` exposes `mmu/telemetry/{subscribe,ack,unsubscribe}`.
Moonraker owns one upstream subscription, acknowledges accepted batches, and fans
out its own history to browsers. Browser acknowledgments only control that
browser's delivery; they do not hold up Klipper or another browser. An acknowledgment
means accepted into memory, not that animation or disk writes have completed.

Klipper keeps only records its consumers have not acknowledged: each acknowledgment folds the
acknowledged records into the capture's baseline. A consumer that stops acknowledging is bounded by a
256-record cap, after which it receives a replacement checkpoint with a new stream id. Moonraker
keeps a 128-record window so a browser that joins late sees recent events.

Delivery batches contain up to 128 records. Expired
cursors receive a replacement checkpoint instead of silently skipping records.
The checkpoint includes the parameters and state in force at that point, including
runtime configuration changes. Discarded motion cannot restore inferred geometry.

`server.mmu.telemetry.subscribe` accepts `history: "start"` (default) or
`history: "current"`. Start returns all *available* history, not records already
discarded. Current returns a checkpoint of the present state without retained
events; a client can use it to renew a bounded local history. The simulator
uses the same rules but retains its session capture for diagnostics.

Moonraker subscribes to Klipper only while a browser is connected or a recording is running, and
releases the subscription when neither needs it. The first record is a freshly sampled current state,
not cached startup configuration. It cannot recover events before capture began.
While active, new records are delivered to subscribers at 4 Hz. The printer
thread performs no file I/O and never waits for a browser acknowledgment.

### Recording

Recording is controlled entirely from Klipper; there are no recording options in `moonraker.conf`:

```
MMU_TELEMETRY MODE=on           # record everything until switched off
MMU_TELEMETRY MODE=toolchange    # record the next tool: its load, the printing with it and its unload, then stop
MMU_TELEMETRY MODE=off          # stop
```

`default_telemetry_mode` (`off`, `on` or `toolchange`; menuconfig Logging, `mmu.cfg`, hidden from
`MMU_TEST_CONFIG`) is the mode after a restart. `MMU_TELEMETRY` with no parameters reports the
current mode and the default, which is set only in `mmu.cfg`.

Klipper keeps the mode (it is not saved across a restart) and exposes it as the printer variable
`mmu.telemetry_mode`: that is what a client shows as the recording mode and what a Moonraker that restarts reads at readiness to resume a recording. A mode change also commits the
settled state and emits a `record_mode` record, so Moonraker's recorder acts on it at the right place in the stream. If nobody
is subscribed, Klipper asks Moonraker to subscribe (`mmu_telemetry_wake`). If Moonraker has not started a requested
recording within five seconds (not running, or `[mmu_telemetry]` not loaded) Klipper logs a warning; for a recording that is
the configured default it allows thirty seconds after startup. Repeating the current
mode changes nothing: it does not rotate the log. Moonraker persists the records
and clients only read them.

`toolchange` records one tool's whole life, so a recording begins and ends with no filament loaded:

- It **begins only on a load**: at the start of the next `MMU_LOAD`, or of a `MMU_CHANGE_TOOL` (a `Tn`) with
  nothing loaded; in a `MMU_CHANGE_TOOL` with a tool loaded, where that tool's unload is done. A `MMU_UNLOAD` on
  its own never begins one, and neither does a refused command or one already running when the mode was set:
  the mode stays armed.
- It **ends when that filament is unloaded**, whichever command does it: at the end of a later `MMU_UNLOAD`;
  in a later `MMU_CHANGE_TOOL` where its unload is done, before it loads the next tool; when the print ends
  (complete, cancelled or error) with the filament still loaded; and at the end of a command that fails.
- It also **ends, as an error, if the capture fails** and is replaced while it is under way: what the failed
  capture knew of the recording cannot be relied on, so the recording stops there rather than going on
  incomplete. A mode that was armed with no recording begun stays armed.
- Klipper marks the two ends with `recording_start` and `recording_end` records (the `tool` and `gate` selected
  at that moment, which at the start are not yet those being loaded; the end's `reason` is `unloaded`,
  `print_end` or `error`), and follows the end with `record_mode` `off`. The mode is
  then `off`.

Files live under Moonraker's data directory as `logs/mmu-telemetry.jsonl` with up to five backups
(`.1` to `.5`). Every recording is one slot: `on` starts a new file (rotating the previous
one), and each `toolchange` recording is its own file, starting at the `recording_start` record with the
checkpoint in force at that point. Switching from `on` to `toolchange` closes that file. `on` starts at a
checkpoint of the present state, which may fall inside a move. Size rotation (`max_log_size`
and `log_backups` in `[mmu_telemetry]`) defers until an in-flight movement pair has completed, and applies to
both modes: about eight hours of printing with one tool fills the default 10 MB (an estimate), after which the
recording carries on in a new file that replays on its own.
A single record/checkpoint or movement pair can exceed the size threshold.

Checkpoint and file rotation logic lives in `mmu_telemetry_store.py`; its
`TelemetryWriter` handles the dedicated worker and bounded 64-batch queue.
The Moonraker component handles subscriptions and lifecycle only.
Queue overflow or write failure stops recording and raises a Moonraker warning;
it never blocks motion or silently continues a damaged recording. Recording is
best-effort, not crash-durable: buffered records may be lost if the process exits
abruptly.

Tests: the telemetry stream, adapters, store and WebUI bridge
suites cover checkpoints, edited configuration, rotation, per-client backpressure,
cleanup and reconnects.

## Structured movement telemetry

MMU commands and macros invoked through `wrap_gcode_command` observe
`G1` commands with nonzero extrusion. Outside active printing, console and other
unscoped G1 extrusion is also observed, including while paused. Each produces one movement pair with
`source=mmu_gcode`, resolved E distance, extruder name and calling context.
`label` describes known moves such as final-load retraction; `commandline` retains
the original G1 text. Unannotated moves use that text as their label.
Absolute/relative extrusion, coordinate resets and flow overrides are respected.
During active printing, only the owning MMU execution context is observed;
ordinary print moves, `G0` extrusion, and arc-generated segments are excluded. A permanent
G1 wrapper is installed once at Klipper readiness, retaining the previous handler.
Unscoped printing moves and calls without subscribers immediately delegate without
reading coordinates. Scopes never change command registration, and errors always
clear their ownership state. Unscoped console events have an empty `context`.

These outcomes have `status=submitted`: positions describe accepted commands,
not measured physical completion. Estimated duration excludes acceleration and
queue planning. XYZ is used only to estimate the extrusion rate for coordinated
moves. Inside an MMU command the outcome of such a move also carries its path
as `toolhead` (below). Existing MMU movement operations suppress duplicate G1 events.

### Toolhead moves

Inside an MMU command or a macro invoked through `wrap_gcode_command`, each `G1`
or `G0` that changes X, Y or Z is recorded once, with its path. This is the
path of a park, a tip cut against its pin, a purge and a wipe.

- A move that does not extrude is a `toolhead_move` record with the fields below.
- A move that also extrudes stays one movement: its `movement_outcome` carries the
  path fields as `toolhead`, and no `toolhead_move` is recorded.

| Field | Meaning |
|---|---|
| `from`, `to` | `[x, y, z]` in gcode coordinates, as the macros and their position variables give them |
| `origin` | `[x, y, z]` to add to reach Klipper's toolhead coordinates, which `axis_minimum` and `axis_maximum` are in (a `SET_GCODE_OFFSET` or `G92`) |
| `speed_mm_s`, `acceleration_mm_s2` | The feed rate and acceleration Klipper allows the move: the commanded rate held to `max_velocity`, `max_accel` and, for a move in Z, `max_z_velocity` and `max_z_accel` |
| `estimated_duration_s` | The time from rest to rest at that speed and acceleration. Lookahead carries speed between moves, so a run of moves takes less |
| `command`, `commandline`, `context` | On a `toolhead_move`: `G1` or `G0`, its text, and the commands and macros it was made in |

- `timestamp` is when the move was queued, not when the toolhead arrives.
- Outside an MMU command nothing is recorded and nothing is read: a print's own
  `G1` and `G0` are passed straight to Klipper. `G2` and `G3` are not observed.
- The baseline has what a client needs to draw the path without the printer:
  `printer.toolhead` (`axis_minimum`, `axis_maximum`, `homed_axes`, from Klipper's
  kinematics) and, in `macros`, the position variables of `_MMU_SEQUENCE_VARS`,
  `_MMU_CUT_TIP_VARS`, `_BLOBIFIER_VARS` and `_MMU_PARK` where those macros exist.
  `_MMU_PARK` holds the parking variables of the macro named by `park_macro` when that
  replaces it.
- `macros` also holds, under the tip-forming macro named by `form_tip_macro` and its `_VARS`
  macro, the dimensions a client draws the tip from, each only where the macro defines it:
  `blade_pos`, `cutter_before_extruder`, `retract_length`, `pushback_length`, `rip_length`,
  `cooling_tube_position` and `cooling_tube_length`. `SET_GCODE_VARIABLE` on one of them is a
  `state_delta`, as it is for the position variables.

### Bypass

The bypass is gate and tool `-2`; its loads and unloads are extruder-only moves recorded with that gate.

- `printer.mmu_machine.units.<unit>.has_bypass`: whether the unit shows the bypass as its own (`show_bypass`). At most
  one unit does; the bypass can be selected whether or not any does.
- `printer.mmu.bypass_filament`: what is known of the filament in the bypass (`filament_name`, `material`, `vendor`,
  `color`, `td`, `spool_id`, `temperature`), empty when nothing is. Setting or clearing it is recorded as a
  `state_delta` where it happens.

### When it was recorded, and of which print

Records are stamped with the host's monotonic clock, which says how far apart they are and not when they were. The
session record therefore carries `clock_epoch`: the Unix time at which that clock read zero. A record's date and time
is `clock_epoch` plus its `timestamp`. It is in every session record, so a checkpoint, and each rotated file that
begins with one, says when it was made.

A print is marked where it begins and ends:

- `print_start`: the print state machine has gone to `started` or `printing` with no print under way. `filename` is
  the file Klipper's `print_stats` names, and empty where none is (a print streamed by a host has no file).
- `print_end`: that print is over. `print_state` is what it went to: `complete`, `cancelled`, `error`, or the state
  that otherwise followed (`ready` where `MMU_RESET` cut the print short).

A pause is part of the print it paused, and a pause outside a print begins and ends nothing. The replay state also
holds `printer.mmu.print_state` and `printer.mmu.print_file`, so a recording that begins part-way through a print
says which one.

### Sync feedback and FlowGuard

A unit with a sync-feedback buffer runs a controller that trims the gear's rotation distance and watches for a clog
or a tangle (FlowGuard). Each update of it, about two a second while the gear is synced to the extruder, is kept in
memory as a row of numbers: the last 3600 for each such unit (about half an hour of printing), whether or not
anything is listening. That costs no JSON, no file and no read of the MMU's state. While something is listening,
each is also a record:

- `sync_feedback`: one update. `unit`, `gate`, and `v`, its numbers in this order: `d_mm` (how far the extruder
  moved), `sensor` (the reading given), `sensor_ui` (the controller's estimate of it), `rd_current`, `rd_tuned`,
  `rd_target`, `rd_ref`, `x_est`, `c_est`, FlowGuard's `level`, `max_clog` and `max_tangle`, `relief_headroom` (mm),
  `active` (1 while FlowGuard is watching), `flow_rate` and `rd_correction` (percent). A number that is missing or
  not finite is `null`. Only an update that has them also carries `autotune` (`rd`, `note`, `save`), `rd_note`, and
  FlowGuard's `trigger` and `reason`.
- `sync_feedback_reset`: the controller started again, just before the update that is its first. It is recorded
  only while the gear is synced to the extruder. `hard` is true where it was started afresh (the gear newly synced,
  or `MMU_SYNC_FEEDBACK RESET=1`) and false where it carried on from its autotuned rotation distance (FlowGuard
  resumed after extrusion it had watched). FlowGuard turned on with nothing extruded since the last reset, or only
  what was extruded while it was off (the purge of a load), re-reads the sensor without a record, so what follows
  belongs to the same run. It names the `columns` of `v`, and says `unit`, `gate`, `tool`, `rd_start`,
  `sensor_type`, `twolevel_active`, `buffer_range_mm`, `buffer_max_range_mm` and `flowguard_max_relief`.
- `flowguard`: FlowGuard was turned on or off between updates (`unit`, `gate`, `active`).

A unit that also has an encoder says the encoder's clog detection in the same updates, as five more numbers after
those above: `enc_headroom` (mm of extrusion left before a clog is declared), `enc_min_headroom` (the least that
has been since the detection length was last set), `enc_detection_length` (mm), `enc_flow_rate` (the filament
measured as a fraction of what was asked for) and `enc_active` (1 while its detection is armed). They are read when
the controller updates, never from the encoder's own timer, so the stream has no more updates for it. The reset
then also says `encoder`: its `name`, `desired_headroom` and `detection_mode`. Where the encoder's detection fires,
one update of its own marks it: `trigger` (`clog`, or `runout` where the gate was found empty), `reason` and
`source: encoder`, with the controller's numbers as they last were and no movement. Each detector is said there as it
was when the encoder tripped (`enc_active` 1, `active` as the last update had it), though FlowGuard has been turned
off by the time the update is made. Where the encoder has no buffer beside it, the update that says it was disarmed
(`enc_active` 0) follows the trip and never comes before it. A trip with no `source` is the
sync controller's.

A unit with an encoder and no buffer has no sync controller, and makes these updates itself: `sync_feedback` with
`d_mm` and the five numbers above as its only columns, on the extruder movement event the controller would be
updated on (`sync_feedback_extrude_threshold`), so no more often than a unit with a buffer and not at all while
the extruder is still. They are made only while the encoder's detection is armed. Arming it sends a
`sync_feedback_reset` (`hard` where the gate is another than it last watched, or the print is a new one) and one
update; disarming it, which turning `flowguard_encoder_mode` off also does, sends a last update, which says so
(`enc_active` 0). A print arms it before it is printing, and the encoder detects nothing until then, so the reset
and the first update are sent when the print is printing.

These are not state: none is preceded by a `state_delta`, and a consumer replaying the stream may ignore them. What
was kept before a baseline is in the baseline itself, as the session record's `sync_feedback_history`: for each
unit that has any, `unit`, `columns`, `rows` (each `[timestamp, gate, ...v]`, oldest first), `resets` (the fields
of a reset and the `row` it came before; the first row's is always there, so its run is described) and `marks`
(`row` and the `autotune`, `rd_note`, `trigger`, `reason` and `source` of the rows that had them). The updates still waiting
to be sent as records are left out of it, so a consumer is told each update once.

This replaces the `sync_<gate>.jsonl` files that `sync_feedback_debug_log: 1` had the printer write on every
update, and `make plot_sync`, which drew them: the Happy Hare Console graphs these records, live and from a
recording. `sync_feedback_debug_log` is deprecated. The installer no longer writes it and drops it from a cfg it
upgrades; a cfg that still sets it loads, with one warning at startup, and the option does nothing. It is removed in
the next minor release.

### Toolhead name

- `printer.mmu_machine.units.<unit>.toolhead`: the `name` of the unit's `[mmu_toolhead]` and its `display_name`, the
  toolhead selected in menuconfig, empty when none is.

### TD-1 scanner

- `printer.mmu_machine.units.<unit>.td1_devices`: the scanner serial for each of the unit's gates, in the filament
  path, else `null`. A serial that repeats is one scanner in the shared Bowden; a blank entry is a gate with none.
- `printer.mmu_machine.units.<unit>.td1_device`: the serial of the unit's off-path scanner, else `null`.
- `printer.mmu.gate_td1_color`: the color last measured for each gate (`rrggbb`), blank when there is none.
  `printer.mmu.gate_td` is the TD measured with it.
- `printer.mmu.td1`: Happy Hare's use of each gate's scanner: `enabled`, `auto`, `disabled`, or blank with no scanner.
- `printer.mmu.pending_td1`: the reading an off-path scanner took, held for the gate loaded next: `td`, `color` (`rrggbb`) and `scan_time`, else `null`.

### Shared NFC reader

A tag shown to a unit's shared reader is held for the gate loaded next, until
`spoolman_pending_id_timeout` runs out. The replay state carries it:

- `printer.mmu_machine.units.<unit>.nfc_reader`: the shared reader's name, else `null`.
- `printer.mmu.pending_nfc_tag`: `{uid, unit, deep_read}` while a tag is held, else `null`.
  `unit` is the index of the unit that read it; `deep_read` says the tag's memory was read
  as well as its uid.
- `printer.mmu.pending_spool_id` and `printer.mmu.pending_spool_id_timeout`: the spool
  Spoolman resolved it to (`-1` for none), and when the hold ends, on the clock `timestamp`
  uses and to the nearest second. `null` when nothing is held.

Staging, a Spoolman result, use by a gate and expiry are each recorded as a `state_delta`
where they happen. The same three values are in `printer.mmu` status.

The simulator records physical extruder and synced motor steps for G-code and
MMU moves, independently of filament grip. Coordinate resets and saved-state
restoration do not count as motion. This lets Happy Hare measure real macro
retraction and calculate cut fragments without test-only step-count adjustments.

The stream carries no individual filament or stepper samples.

Simulator macros that use simplified effects still produce modeled movement;
individual G1 events require an executed macro body. The console executes the
parking, position save and restore, and Blobifier bodies, so the toolhead's path is
recorded, and the
reference purge, `_MMU_CUT_TIP`, and `_MMU_FORM_TIP` bodies and their helpers, so
extrusion, retraction, push-back, and cooling moves are recorded individually with
G1 trace pills. The real cut motion helper emits `_MMU_SEND_TELEMETRY EVENT="cut"`
after blade contact and `_MMU_SEND_TELEMETRY EVENT="release"` after withdrawing the
blade. These commands only add ordered telemetry annotations: no motion, waits,
or MMU state changes. Without subscribers they return without emitting a record.
The existing `_MMU_EVENT EVENT="filament_cut"` still handles operational counting.

Both a printer and the simulator emit the same `cut` and `release` records with
unit, gate, cutter identity, and configured blade position. The simulator consumes
CUT to shorten its modeled filament; a client can hold the blade through the rip
until RELEASE. It no longer identifies cutter contact from coordinates or speed. The
general unit-test harness retains its simplified macro effects.

The servo cutter at the MMU (`SERVO_CUTTER_ACTION`, run as the post-unload extension)
emits `_MMU_SEND_TELEMETRY EVENT="cut" CUTTER="mmu"` before each closing of the servo and
`EVENT="release"` after it, once per cut attempt. These records have `cutter: mmu` and no
blade position. When a post-unload cutter is
configured the baseline holds `mmu_machine.mmu_cutter.blade_pos`, the signed distance from the
gate homing endstop to the blade (positive toward the toolhead), and `mmu_machine.mmu_cutter.cut_length`, the
length fed past the blade to be cut off; otherwise `mmu_cutter` is null. The cutter's
`_MMU_SERVO_CUTTER_VARS` are then listed in `macros`, as the tip-forming macro's variables are.

Happy Hare emits structured records directly in `move_filament()`, after
resolving speed/acceleration and gate overrides.
The stream is independent of the selected log level.
TRACE (3) is the highest console and file log level. A saved level 4 still loads
and logs as trace. File logging still accepts -1 to disable it. Low-level
pin timing and drive-sync decisions use TRACE; motion details use telemetry.

Selector commands emit `selector_movement_start` / `selector_movement_outcome`
pairs with unit, selector type, actuator and move ID. Stepper records include
resolved speed/acceleration, requested and actual travel, and homing results.
Rail homing is one compound operation including retract/rehome, with trigger
travel separate from its rebased final position. Servo records include requested
angle or pulse width and duration; their outcome means submitted, not measured
mechanical completion. Errors are recorded before being propagated. Selector
travel is not filament movement.

Record on a printer with `MMU_TELEMETRY` as described above. Source callbacks remain available via
`mmu.movement_telemetry.subscribe(callback)`; callbacks must not block the printer
thread. A failing callback is detached and logged without aborting motion.

Every record has `schema: happy_hare.motion`, `version: 1`, `session_id`,
`sequence`, `move_id`, `event` and a reactor-monotonic `timestamp` in seconds.
Pair records by session and move ID, not by adjacent lines:

- `movement_start`: source/label, unit/gate, motor mode and stepper names,
  signed requested distance (`requested_mm`), resolved feed speed (`speed_mm_s`),
  acceleration (`acceleration_mm_s2`, null for toolhead-managed acceleration),
  drive position/reference, homing endstop/trigger state, wait flag and sensor
  observations. Speed is a commanded setpoint, not instantaneous measured speed.
- `movement_outcome`: controller-reported `actual_mm`, end drive position,
  `homed`, encoder-measured travel and discrepancy, sensor observations,
  `elapsed_s`, error and status. Status distinguishes `submitted` from
  `completed` (homing or drained queue), `not_homed`, `error` and `incomplete`.
  Exceptional exits always close an emitted start; unavailable results are null.
  Rejected requests that never reach movement dispatch do not emit a start.

The console emits a `filament_pos_snapshot` after boot. Movement starts/outcomes
also include `filament_pos` and its readable name, so recording mid-session still
establishes the logical starting state. `filament_pos_changed` records previous
and new states (including silent changes), unit and gate; repeated assignments
are suppressed. This is Happy Hare's discrete progress state, not a millimeter
coordinate. The millimeter coordinate is `printer.mmu.filament_position` in the
replay state: the drive's filament position, as the status variable of the same
name reports it.

A client can build the machine description from state Klipper already publishes:

- `configfile.settings` for startup configuration: units, gates, selector type,
  toolhead, encoder and buffer, and every parameter section.
- `mmu.config_changes`, a dictionary of values changed since startup by
  `MMU_TEST_CONFIG`, keyed by config section then parameter. It is empty until
  something is edited, and overrides the startup value.
- `save_variables` for calibration such as bowden lengths.
- `mmu.sensors` for the active sensors (short names),
  plus the existing `mmu_extruder`, `mmu_encoder` and proportional sensor objects.

Status alone is approximate: it has no inactive-sensor state and reports nothing between the start and end of a move.
Telemetry carries those. In telemetry the same edits arrive as `state_delta`
records, produced from a `config_changed` event emitted where the parameter changes,
so recordings are replayable without a printer. The session baseline holds each full
parameter set once; it is not re-read per event, only when a command ends.

Buffers and encoders are simulator objects whose settings are not `MMU_TEST_CONFIG` parameters,
so they are edited from the simulator console instead of a client. `/buffer [NAME] [RANGE=mm]
[MAXRANGE=mm] [SPRING=none|tension|neutral|compression]` changes a buffer (and rebuilds its
physical model, keeping the filament where it is); `/encoder [NAME] [RESOLUTION=mm] ...` changes an
encoder's runtime numeric settings, never pins or MCU sampling. NAME is the object's own name,
which can differ from its unit and may be shared; it can be omitted when there is only one. With
no values the command prints the current ones. Each edit emits one `sim_settings_changed` event, so
the change is committed to the telemetry stream at once; a client sees it when it next connects. Restart
restores the profile defaults.
Each selector movement (the stepper moving the carriage, the servo changing grip, rail homing) is a
`selector_movement_start` and `selector_movement_outcome` pair with its own `move_id`. Configuration changes
are included in telemetry.

Sensor observations are full name-to-state maps at movement start and outcome:
true means triggered, false means clear, null means disabled. Absent sensors are
not listed. These are controller observations, not timestamped transitions inside
a move.

The final standalone-load G1 is annotated **Final load retraction**, without a
separate notification. The persisted per-extruder `retracted_length` is part of the replay state, so its
changes arrive as `state_delta` records, as do changes to the extruder heater's `target_temperature`
(with the next event; a heater change is not an event of its own). Extrusion totals remain cumulative across releases. Startup snapshots include `filament` context with the
configured residual, persisted per-extruder fragment length and retained color,
the selected gate color and persisted `retracted_length`. Each unit's `extruder` also carries Klipper's
`nozzle_diameter`, `null` where the extruder has none. Missing sensors supply no positional evidence.

State records share the same versioned stream and sequence numbers:

- `gate_changed` records previous/new gates and the selected unit, once per
  change.
- `filament_pos_changed` records the previous/new logical filament state and its
  name.
- Drive sync changes have no event: only the selected gate's drive changes mode, and the previous
  gate's drive is unsynced as the selection moves, so `printer.mmu.sync_mode` in the replay state
  (a `state_delta`) is the whole record.
- `espooler_started` covers continuous operation and bursts, with unit, gate,
  direction, requested/scaled output power and PWM/digital mode. A start while
  running replaces the previous direction/power setting.
- `espooler_stopped` marks the return to zero output, including burst completion
  or cancellation. Arming print assist without motor activity emits neither event.
  Repeated unchanged operations and rejected requests do not emit events.
  Power values are fractions, not percentages. These records describe accepted
  controller commands, not measured spool rotation or physical queue completion.

`toolchange` marks the start of `MMU_CHANGE_TOOL`, `MMU_LOAD`, and
`MMU_UNLOAD`, including the initiating command line and current tool/gate. `toolchange_end`
marks its end on every exit path, with the resulting tool, gate, `filament_pos` and a status of
`completed` or `error` (a raised error, or one the command handled itself and passed to
`handle_mmu_error()`). Both are emitted by the command registration (`toolchange=True`), only for the
outermost command, and nothing is emitted for `HELP=1`. The capture commits the settled state
just before `toolchange_end`, so the segment between the two replays from a known start to the
final state. Both records carry the same `toolchange_id`. Because the pair brackets the whole command,
a refused command (disabled, not calibrated, already loaded) emits an empty pair; recording ignores
it: it opens no file and leaves `toolchange` mode armed for the next load.
State records carry the active `move_id` when emitted inside a started movement,
otherwise null. They do not open or close movement pairs. Espooler records report spool direction and
activity; they are not timed movements. Idle gear stepper
disable messages use TRACE.

`elapsed_s` measures time between source callbacks, including waits and simulator
pacing; it is not a physical motion-duration measurement. Drive travel is not proof
of physical filament movement, and a submitted move is not proof of completion.
Encoder travel is reported separately for that reason. Origin changes are not
filament travel; before/after drive positions share the stated reference.

A client such as the Happy Hare Console consumes these pairs and derives animation snapshots locally. The
console bridge captures source records without wrapping movement methods or
observing simulator geometry. The bridge owns a `TelemetryCapture`.
**Save motion telemetry** now downloads the compact v2 capture as JSONL.
The stream's first `session` record contains the schema, session identity and a baseline of relevant
MMU/machine state, calibration, sensors and toolhead macro dimensions. Later
`state_delta` records contain changed leaves only and precede the source event
that observed them. Paths are arrays of keys; `remove: true` deletes a value,
whereas `value: null` explicitly stores an unknown value. Edits that cancel before
the next read are omitted. State is read at every event and once more 0.25 s after the
last one (never in the middle of an open move), so a value assigned just after an event, such as a
selector's grip, is recorded as a trailing `state_delta` without any polling. A change that
raises no event of its own is captured by the next read, so it is stamped with that read's time.
The end of the outermost MMU command prompts a read too (`command_end`, and `SET_FILAMENT_SENSOR`
on an MMU sensor does the same), so what a command changes without an event is recorded when it
finishes, not at the next unrelated event: `MMU_CALIBRATE_BOWDEN` and `MMU_CALIBRATE_GEAR` changing
bowden lengths, `MMU_TEST_CONFIG CALIBRATED_...`, `MMU_SENSORS ENABLE=`, and `MMU ENABLE=1` forgetting
the gate and tool. That read is the only one after the baseline that reads the tunable parameter sets
again: a parameter a command assigns without a `config_changed` event (`MMU_SYNC_FEEDBACK ENABLE=`,
`MMU_FLOWGUARD ENABLE=`, `MMU_FAN`, the toolhead calibration) is recorded then, and one a command
changes and puts back is not. A command that changes nothing adds no record.
`SET_GCODE_VARIABLE` prompts a read as well, wherever it is sent from, so a macro variable in the
replay state (a park position, the `_MMU_PARK` variables the sequence macros set during a toolchange)
is a `state_delta` at that point in the stream. Its handler is chained once at Klipper readiness, as
the `G1` one is: with no subscriber it tests for one and delegates; with one it costs a state read
(not the parameter sets), and a variable the capture does not hold adds no record.
Other state that changes outside any MMU command and without an event still waits for the next read.
Saving the gate map prompts a read of its own, so an edit made with `MMU_GATE_MAP` (a colour, an
availability) is recorded when it is made. That prompt is not a record: only the `state_delta` is stored.
A new session or expired cursor requires a reset.

`extras/mmu/telemetry/capture.py` owns this capture independently of the
simulator. Create `TelemetryCapture(mmu)` on the printer thread after readiness;
call `close()` when capture ends. Reads return detached copies. Source subscribers receive only
the event fields (`move_id`, `event`, `timestamp` and the event's own); the capture adds the sequence and the session header.

A batch holds at most 128 records. `more: true` marks one that the limit cut short: the rest follows in the
next batch, so a consumer opening the stream can tell when it has all of the history.

History is bounded. When an incremental cursor expires, `reset: true` accompanies
a replacement session baseline with `checkpoint: true`. That baseline restores
printer facts, but discarded movements cannot restore previously inferred purge
or fragment geometry; a consumer must restart its inference at that checkpoint.
Streamed and offline playback use only these captured facts and events. Neither loads
current printer settings to interpret old movement.

Coverage includes `move_filament()`, MMU-owned G1 extrusion, and explicit cutter
hooks, plus selector stepper and servo diagnostics. Simplified modeled macro
effects without source events are not in the stream. The simulator and
real-printer WebSocket transports supply the same capture format.
The legacy simulator HTTP endpoint remains available for capture diagnostics.

Tests: `make test UT=test_mmu_movement_telemetry.py`, plus the capture, stream, API and store suites.
