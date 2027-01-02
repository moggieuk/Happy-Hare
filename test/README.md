# Happy Hare test harness

**What it is:** a fake Klipper and a fake Moonraker, good enough that the *real* Happy
Hare code runs inside them. You can load a config, boot the MMU, push filament through
gates, present RFID tags and talk to Spoolman — on your laptop, with no printer, no
Klipper installed, and no hardware.

**Why it exists:** the NFC/RFID → Spoolman feature and its LED work were built across five
sessions and, per their own handoff notes, had *never been executed* — only checked for
syntax. Running it for the first time found seven real bugs. That is what this is for.

It has since grown well past NFC. Tool changes, gate homing (both kinds), endless spool and
runout now run here too — see the coverage map in §2 for what is and isn't covered.

**Who this is for:** you're comfortable with Happy Hare and Klipper concepts but new to
Python. Python-specific things are explained as they come up.

---

## 1. Running the tests

From the repo root:

```bash
make test
```

That is the whole setup. On a fresh clone the first run takes a few extra seconds to build
itself an environment, then goes straight into the tests.

<details>
<summary>What that first run is doing, and how to steer it</summary>

The tests need two libraries Happy Hare itself doesn't (`greenlet`, `jinja2`), so they run
in a **virtualenv** — a private Python install that lives in the repo directory but is
*not* part of the git repo, and is never installed onto a printer. `make test` creates it
at `venv/` and installs `test/requirements.txt` into it if it isn't already there.

**On a printer there is usually nothing to create.** Klipper's own `~/klippy-env` already
contains greenlet and Jinja2 — it requires both — which is the whole of
`test/requirements.txt`, so `make test` and `make console` use it directly and say so. That
matters most on Debian/Raspberry Pi OS, where `ensurepip` ships in the separate
`python3-venv` package and `python3 -m venv` would otherwise produce a venv with no pip.
Point `KLIPPY_ENV=` elsewhere if yours is not at `~/klippy-env`, or at a path that does not
exist to force the venv route.

Git ignores `venv/` (Python's `venv` module writes an ignore rule into it), so it will
never show up in `git status` or a commit.

The tests are not its only tenant. On a system whose Python refuses to install anything
outside a virtualenv (PEP 668 "externally managed" — Homebrew, Debian Bookworm), and where
Klipper's own `klippy-env` isn't there to be used instead, the installer needs it too — it
cannot render a config without `jinja2`. So `./install.sh`, and equally a bare `make build`,
`make verify_pickle` or any other goal that runs the builder, will create this venv and use
it. Those install only `installer/requirements.txt`, tracked by its own stamp file, so the
two sets never invalidate each other and the installer never pays for `greenlet`.

`make variables` prints which interpreter each half settled on, if you ever wonder.

It is only built once. Later runs reuse it and go straight to the tests; editing
`test/requirements.txt` reinstalls automatically. Some knobs:

```bash
make venv                       # build the venv, don't run anything
make clean_venv                 # throw it away (`make clean` deliberately does not)
make VENV=/somewhere/else test  # put the venv somewhere other than ./venv
make KLIPPY_ENV=/nonexistent test  # ignore klipper's env, build the venv instead
make NO_VENV=1 test             # don't use a venv at all (see below)
make PY=/usr/bin/python3 test   # ditto, against a named interpreter
make JOBS=1 test                # run test files serially (the default is 4 workers)
```

If venv creation fails, the error says what to do — on Debian/Ubuntu it is usually
`sudo apt install python3-venv`.

`NO_VENV=1` runs the tests against whatever `python` is already on your PATH, and expects
you to have `greenlet` and `jinja2` installed there yourself. **You almost certainly don't
want it.** It exists for the two cases where a venv is the wrong tool: CI, which already
runs in a throwaway environment with the dependencies installed, and a machine where
`python -m venv` doesn't work at all and can't be made to.

In particular, it is *not* the way to test against a different Python version — that still
needs the dependencies installed for that interpreter, which is exactly what a venv is for.
Point the venv at the other interpreter instead:

```bash
make BOOTSTRAP_PY=python3.9 VENV=venv39 test
```

</details>

`make test` offers everything — currently **1,339 tests in 47 files, about 45–65s** on a
warm laptop with the default four workers.
Expect to see:

```
OK
```

Anything reporting `FAILED (failures=…)` or `(errors=…)` is a genuine problem.

The file picker is still useful when you want an even tighter edit/test loop.

### Running less than everything

`make test` opens a picker first. Everything starts ticked, so pressing Enter runs the whole
suite exactly as it always did — but untick the expensive files and you get a focused run:

```
Happy Hare tests - 1339 tests in 47 files        times from last run (~ = reference, never run locally)

   1 [x] installer.test_build           3     1.9s
   2 [x] installer.test_htlf            2     0.7s
   …
  20 [x] test_mmu_console             205      31s
   …
  31 [x] test_mmu_nfc                  29     1.5s
   …
  47 [x] test_mmu_toolchange           30     1.3s

  selected: 47 files - 1339 tests - ~60s last time

  [Enter] run    1 3 5-8 toggle    a all    n none    v invert
  +TEXT / -TEXT tick by name    p previous selection    s sort by time    q quit
>
```

The right-hand column is how long each file took **on your machine, last run**, and it is the
column to look at when deciding what to drop, because the cost is wildly uneven. From a real
full run: `test_mmu_console` took 31 s for 205 tests, `test_mmu_config` 20 s for 35, and
`test_mmu_profiles` 7.7 s for 43, while several files — including
`test_mmu_tag_parser`'s 36 tests — came in under a tenth of a second. A handful of the 47
files account for most of the run. The times fill in after your first run, `s` sorts by them,
and the footer estimates what the current selection will cost.

Never run the suite on this machine at all? The picker still isn't guessing: `test/benchmark.json`
ships a checked-in reference measurement, so every file you haven't personally timed yet shows
that number instead, marked with a trailing `~` (header and footer say so too, e.g. "reference
times only - never run locally"). Run any file for real and its row switches to your own number
immediately — reference and local times can be mixed in the same screen, one row at a time.

Two things to know about the numbers. They cover each file's **class fixtures** as well as its
tests, which is where nearly all the time actually is — `setUpClass` building a printer, not
the assertions. Test files run in isolated Python processes so fake-Klipper imports and global
state cannot leak between files; up to four processes run concurrently. The footer estimates
elapsed time by scheduling the selected per-file times across those workers, rather than simply
adding them together. `JOBS=1` is useful for serial debugging; four is deliberately both the
default and maximum for Raspberry Pi hardware.

Worker output is captured per file. Passing files get one progress line; a failing file gets a
labelled block containing its complete standard `unittest` traceback and failure summary. Output
from another worker cannot appear inside that block.

The run order is not the picker's order. Files start **slowest first**, by the same times the
picker shows, so no long file is left running alone after the other workers go idle. A file's
line is printed when it **finishes**, so lines arrive in finishing order and `[n/N]` counts
finished files — it is not the file's number in the picker. The cost is a quiet start: nothing
prints until the quickest of the first four (slowest) files is done, ~40 s on an M1 laptop and
much longer on a Pi. Starting in picker order would print sooner but finish later.

Typing `n` then `+nfc` then Enter runs just the NFC files. `p` recalls the last selection you
narrowed to — a full run doesn't overwrite it, so you can alternate between a focused loop
and a full check without retyping. `q` quits without running anything, and exits non-zero on
purpose so `make test && git commit` can't sail past it — you will see make print
`*** [test] Error 1` after a quit, which is expected.

The picker is skipped, and everything runs, whenever it can't work or you didn't ask for it:

```bash
make ALL=1 test                 # no picker, run everything
make LAST=1 test                # no picker, re-run the last selection
make UT='test_mmu_nfc*.py' test # no picker, filename pattern (as before)
make test | tee log             # no picker — not a terminal, so it just runs
make test ARGS='-k homing'      # extra unittest flags, picker still opens
```

A file that fails to import also skips the picker: it can't be listed, so the run goes ahead
and fails loudly rather than quietly leaving it out.

The picker only deals in whole files. For one class or one test, go straight to the runner —
`-m unittest` means "run Python's built-in test runner", and the argument is a **dotted module
path**, so `test/test_mmu_leds.py` becomes `test.test_mmu_leds`:

```bash
# one file
./venv/bin/python -m unittest test.test_mmu_leds

# one class within a file
./venv/bin/python -m unittest test.test_mmu_leds.TestPendingOverlay

# one single test
./venv/bin/python -m unittest test.test_mmu_leds.TestPendingOverlay.test_cancel_clears_the_overlay

# -v prints each test name and its docstring as it runs
./venv/bin/python -m unittest -v test.test_mmu_motion
```

Keep *suite* runs on `make` too: it is what puts the vendored kconfiglib fork
(`installer/lib/kconfiglib`) on `PYTHONPATH`, and a bare
`./venv/bin/python -m test.select` run fails to import the installer-half
modules (`test_menuconfig`, anything importing `installer.build`) - import
errors that read like test failures. The direct calls above are fine as long
as the file stays out of that half.

Your selection and the timings live in `.mmu_test_state` at the repo root. It's gitignored,
and deleting it just means the picker falls all the way back to `test/benchmark.json` — the
checked-in reference numbers described above, regenerated by hand from an occasional full run
(see that file's own comment) rather than from the more variable CI runner timings.

---

## 1a. The interactive console

Everything the tests drive, driven by hand instead — Mainsail's console pane, against the
simulation:

```bash
make console
```

At an interactive terminal this first presents the available simulator profiles; press
Enter for the default `ercf_vvd`, or choose by number or name. Skip the picker by supplying
the profile explicitly:

```bash
make console ARGS='--profile boxturtle'
```

```
> MMU_CHANGE_TOOL TOOL=1
Tool change requested: T1
...
------------------------------------------------------------------------
T1   gate 1    LOADED IN NOZZLE           868.0mm  Idle
  print=initialized  SYNCED  t=+2.51s  realtime=x1
  mmu_entry_1=1  mmu_exit_1=1  filament_compression=0  filament_tension=0  ...
            nfc pre ent exit/gate shex enc extr comp nozl
   gate 0    ..  ..  ..     ..     ..   ..     ..     ..     -100.0
  *gate 1    ##  ##  ##     ##     ##   ##     ##     ##     +768.0
------------------------------------------------------------------------
```

Anything not starting with `/` is sent to the MMU as G-code. `/help` lists the
meta-commands, `MMU_HELP` lists Happy Hare's, and every HH command takes `HELP=1`.

The prompt is a bare `> ` — the tool, the gate and the paused state are all on the first
line of the status section, so repeating them would only cost columns.

The status section is separated from the log window by a **heavy rule**.

When something scribbles on the terminal, **`/redraw`** puts it all back: it clears the
screen, re-reserves the pinned band, redraws the status section, repaints the log from the
scrollback, and resets autowrap and the cursor. `/clear` does exactly the same but throws
the log away instead of repainting it. The meta-commands, as `/help` groups them:

| Command | Does |
|---|---|
| **Filament** | |
| `/insert GATE` | push a filament into the gate as a user would: the entry sensor fires and Happy Hare reacts (it preloads the gate if set to). A spool recorded as used up (0g) is replaced by one of a random weight, unless Spoolman keeps its weight |
| `/remove GATE` | pull the filament out of the gate; Happy Hare sees it go |
| `/runout GATE` | the spool runs out: the filament ends just past the gate sensor |
| `/place GATE POS\|out` | move the filament tip to POS mm along the path, or take it away, **without** Happy Hare noticing — for setting up a state it does not know about. `-40` is just inside the gate |
| `/filament` | where each gate's filament tip and tail are |
| **Spool identification** | |
| `/tag [UID [GATE\|UNIT]]` | present an NFC tag, addressed as `MMU_NFC` addresses one. A **gate** puts it on that gate's filament; a **unit** holds it on that unit's shared reader (`off` takes it away). Bare `/tag` lists the readers and the UIDs the fake Spoolman knows |
| `/td1 [TD [RRGGBB]] [GATE\|SERIAL]` | hold filament measuring TD in front of a TD-1 scanner; `off` takes it away, no argument reports what each one sees. An in-path scanner reads the filament loaded past it by itself (the gate's color, a TD from how light it is, each within 5% as a real measurement would be), and `MMU_TD1 READ=1` reports it; presenting overrides that until `off` |
| **Hardware** | |
| `/sensor NAME on\|off\|auto\|enable\|disable` | `on/off` drives the switch through its real button callback and holds it there, as a stuck switch would be, until `auto` lets it follow the filament again (`/insert`, `/remove` and `/place` release a gate's own sensors); `enable/disable` flips `sensor_enabled` so Happy Hare treats it as **not fitted** |
| `/selector [POS\|gate N\|home\|end] [UNIT=n]` | show where the selector carriage is, or move it as you would by hand |
| `/feed [GATE] [GEAR=ratio] [EXTRUDER=ratio] \| off` | make the gear or the extruder feed more or less than commanded while synced: a dragging spool, a tangle (`GEAR=0`), a clog (`EXTRUDER=0`) — see [below](#playing-a-print-job--print-job) |
| `/buffer [NAME] [RANGE=mm] [MAXRANGE=mm] [SPRING=none\|tension\|neutral\|compression] [HYSTERESIS=mm]` | show or change a sync-feedback buffer by object name (omit NAME when there is one); the Happy Hare Console follows the change. `HYSTERESIS` is how far inside its threshold a physical switch lets go, as a real one does: none unless set, so that a switch releases where it closed, and not settable on a proportional buffer, whose sensor decides it. The line `/buffer` prints gives the value in effect |
| `/encoder [NAME] [RESOLUTION=mm] …` | show or change an encoder's runtime numeric settings; `/encoder NAME` lists them |
| **Printing** | |
| `/print start\|end` | act as a print in progress (or finished), so an MMU error pauses it |
| `/print job [FILE]` | play a whole G-code print job — the built-in one, or FILE — see below |
| `/print job test [KEY=value ...]` | generate and play a test job for this machine: `TOOLCHANGES=` `LENGTH=` `END=ok\|clog\|tangle` `WANDER=` `SEED=` — see below |
| `/print resume\|cancel` | continue a job held by a pause, or abandon it |
| **Clock** | |
| `/advance [N]` | jump the virtual clock forward N seconds (default 1) |
| `/live [on\|off]` | run the clock while you sit at the prompt; **on by default** at a terminal, off is the reproducible mode |
| `/realtime [FACTOR]` (`/pace`) | how much of each move's time to wait for in real time (speed) — see below |
| `/timestamp [on\|off]` | stamp MMU output with the virtual clock; **on by default** at a terminal |
| **Inspect** | |
| `/vars [mmu\|machine\|file]` | `get_status()` of the `mmu` object, the `mmu_machine` object, or both; `file` is the saved `mmu_vars.cfg` |
| `/log [N]` | the path to `mmu.log` and its last N lines |
| `/errors` | every error message this session |
| `/web` | where the web API is and how to point Mainsail or Fluidd at it |
| **Screen and session** | |
| `/header [GROUPS]` | choose which header groups show, or `all` / `off` |
| `/scroll [N]`, `/s` | scroll back through the log (see below) |
| `/redraw` | repaint the whole screen, log and all — the way back from a corrupted display |
| `/clear` | as `/redraw`, but empty the log rather than repaint it |
| `/reset` | rebuild the selected profile in the same state as a fresh simulator start |
| `/help [NAME]`, `/h` | the list above, or one command in full |
| `/quit`, `/q` | exit (also Ctrl-D) |

The simulator only has commands for what G-code cannot do. Heat the extruder with
`M109 S240`, see the sensors with `MMU_SENSORS`, and set how much Happy Hare narrates with
`MMU_TEST_CONFIG log_level=N`.

### Multi-unit

Multi-unit configs work, and `ercf_vvd` — **the console default** — is one: a real two-unit
machine, ERCF 1.1sb (9 gates, `LinearServoSelector`, encoder) plus ViViD 1.0 (4 gates,
`IndexedSelector`), 13 gates in total. Its `unit0` also carries a shared NFC reader and an
off-path TD-1, so the bench gesture works out of the box on both: `/tag <uid> unit0`
or `/td1 <td>`, then `MMU_PRELOAD GATE=n` and the pending data lands on that gate. Only unit1's
gates have per-gate NFC readers, so `/tag <uid> <gate>` is for gates 9-12.
The two optional scanners are split across the units on purpose, one topology each —
unit0 has the off-path TD-1 and the common NFC reader, unit1 a single in-path TD-1 in its
shared bowden (`td1_devices` is one serial repeated, so all four of its gates see it) and
per-gate NFC readers in pairs. You can also point `--profile` at a multi-unit install
directory. Either way the harness builds every unit, with gates numbered contiguously across
them (here `unit0` 0-8, `unit1` 9-12). Sensors
are qualified per unit (`unit0:mmu_shared_exit`), so the header keeps the prefix and `/sensor`
needs the qualified name — a bare name that matches more than one unit is rejected rather
than silently resolved. The filament view groups gates under their unit, and the LED view
shows every unit rather than only the selected one.

**The clock is virtual.** At a terminal it is also **live**: it runs at wall speed while you
sit at the prompt, so timers fire on their own — the 8-second boot LED rainbow finishes, the
20-second pending-spool timeout expires, and on an NFC machine the poll loop keeps turning
without being asked. `/advance N` jumps it forward by N seconds whether live or not.

`/live off` freezes it, which is the **reproducible** mode: with the clock stopped the same
commands always produce the same transcript however long you took over them, which is what
you want when you are pinning down a specific sequence. `--no-live` starts that way. Live is
off automatically for `--script` and anything that is not a terminal, so command files stay
deterministic.

<details>
<summary>How the live clock works, and why it is a signal rather than a thread</summary>

A `setitimer` handler, armed only around `input()` and disarmed for the whole of a dispatch.

Not a background thread, and that is not a preference: the reactor is greenlet-based —
which is what gives it Klipper-faithful `pause()` and completion semantics — and greenlets
belong to the thread that created them. Pumping the reactor from a worker thread fails
outright with `greenlet.error: Cannot switch to a different thread`. A signal handler runs
on the **main** thread, so the greenlets stay consistent, and it does fire while blocked
inside readline's `input()`.

Arming only around `input()` is what keeps a tick out of a dispatch, where `advance()`
asserts on re-entry and where the scrollback tee could be caught halfway through
reassembling a line. Output produced by a tick is printed above the prompt and the prompt is
then rebuilt from `readline.get_line_buffer()`, so a tick landing while you are mid-command
cannot eat what you have typed.

The tick fires every `LIVE_INTERVAL` = **0.125 s** and advances by the *real* time measured
since the last one, not by that constant — so the interval sets how often the header is
repainted, not how fast the clock runs. Reducing it from 0.5 s increases display refreshes
from two to eight per second without increasing LED frame calculations: at `frame_rate: 24`
the display now samples every third frame instead of every twelfth.

`make test` does not run this console timer or repaint the display. LED effects still
calculate frames at their configured rate, but only as tests advance virtual time; there
is no wall-clock wait between frames. The faster console refresh adds no test overhead.
Keeping the configured effect rate in tests preserves animation and timer behavior.

The clock itself costs under **1% of one core**: measured on `ercf_vvd`, `advance(60)` is
8.6 ms of CPU per virtual second, and live mode spends that over a real second. (It was
7.7 ms before unit0 gained its entry/status/logo segments — 16 more LEDs to animate.)
Catching up is the expensive direction — an hour compressed into one call is ~30 s of CPU —
which is why a tick is capped at a few seconds rather than jumping to "now" after the
machine has slept.

`/advance` is sliced for the same reason. One `advance()` call has an iteration cap and the
LED effects animate at 24 fps, so on the default profile a single call dies partway through
the seventh virtual minute — `/advance 600` used to stop at 444 s and raise. The counter
resets per call, so the span is fed in 60-second slices; timers fire in the same order.

</details>

`/timestamp` shows that clock, dimmed, against each MMU reply — the time the simulator
started plus however far the reactor has been advanced since, so `/advance 3725` really does
move it an hour and two minutes while however long you spent reading moves it not at all.
Seconds are shown because the virtual clock usually moves in fractions of one: at minute
resolution a whole session reads as a single instant. Only the first line of a reply is
stamped; the rest are indented to line up under it:

```
> MMU_SENSORS
22:45:16 filament_compression  --> Open
         filament_tension      --> TRIGGERED
         mmu_entry_0           --> Open
> /advance 3725
> MMU_SENSORS
23:47:21 filament_compression  --> Open
```

Useful flags — `make console ARGS='...'`:

```bash
--profile boxturtle            # skip the startup picker; or tradrack, emu, encoder, ...
                               # non-interactive default: ercf_vvd, a real 2-unit machine
--profile /path/to/config      # your own installed config - see below
--header machine,sensors,filament,selector,gates,leds   # or 'all' / 'off'
--inline-header                # reprint above each prompt instead of pinning it
--scrollback 5000              # lines kept for /scroll; 0 disables it
--no-live                      # freeze the clock (default: live at a terminal)
--no-timestamp                 # no clock in the output (default: on at a terminal)
--color 256|truecolor|16|auto  # color depth (see below)
--log-dir /tmp                 # where mmu.log goes; --no-log to discard it
--trace 4                      # full Happy Hare narration
--no-preload                   # leave every gate empty
--no-calibrate                 # boot cold: no seeded calibration, no homing, no preload
--no-prime                     # leave the gate map blank instead of filling it in
--seed N                       # seed for the primed gate map (default: new each start, printed; 0 with --script)
--no-moonraker                 # don't attach the fake Moonraker/Spoolman
--serve [PORT]                 # choose the web API's port (default 7125, or the next free port); on by default at a terminal
--serve-host ADDRESS          # listening address (default 127.0.0.1)
--no-serve                     # don't serve the web API for Mainsail/Fluidd
--realtime FACTOR              # share of each move's time waited for: 0=instant, 0.1=x10, 1=real time (default)
--wall / --no-wall             # whether to wait in real time at all (default: interactive only)
--no-sim-time                  # moves take no simulated time either (the test suite's fast path)
--script FILE                  # run non-interactively (this is how it is tested)
```

Startup shows Happy Hare's **real bootup output** — the welcome banner and the unit summary
— because `cmd_MMU_BOOTUP` runs here exactly as it does on a printer. Calibration is seeded
*inside* `boot()`, before bootup runs, so a default session boots clean; `--no-calibrate`
boots the machine cold and the calibration warnings then appear for real.

Two more things happen at startup that a printer does for itself and a frozen clock does not:

- **The gate map is primed** — every gate gets a vendor, material, color and temperature, so
  the gate table and the LED `filament_color` effect have something to show instead of
  `Unknown | 200C | Unknown`. An interactive session picks a new seed each start and prints
  it; `--seed N` repeats a spread, a `--script` run uses seed 0, and `--no-prime` gives none.
  With a seed (so not under `--script` unless `--seed` is given), the machine is also left as
  a used one is found: a spool with no weight left has no filament at its gate and reads
  EMPTY, and one or two other gates read UNKNOWN until `MMU_CHECK_GATE` looks.
- **`effect_initialized` is waited out.** It is a unit-wide 8s state flash from bootup, and
  while it holds a unit *every* transient flash is dropped (`mmu_led_manager.py:473`) — so an
  NFC read acknowledgment, for one, silently does nothing. `boot()` stops the clock 2.5s in, so
  without `Session.settle_leds()` an interactive session would never leave that window.
- **A fake Moonraker + Spoolman is attached**, seeded to agree with the primed gate map (gate
  N's tag UID is `BADCAFE<NNN>`). The `MmuServer` inside it is *real*, so the round trip
  exercises the actual contract both ways. Without it every call Happy Hare makes to Moonraker
  goes unanswered and an NFC read ends in *"Automatic assignment of id timed out"* 20s later —
  which is what `--no-moonraker` gives you, and what a printer with Moonraker down looks like.

### Watching an operation happen — `/realtime`

A move always takes its full simulated time: a 10s bowden move advances the virtual clock 10s,
so timers, sensor delays, LED effects and the timestamps in the log are those of a real machine.
Each move's duration is already known — `MmuStepper._submit_move` computes the real trapezoid —
so this is HH's own arithmetic, not an invented number.

`/realtime FACTOR` (or its alias `/pace`) sets how much of that time is waited for in real time:
`1` is real time (the default), `0.1` ten times as fast, `0` instant. The simulated time is the
same at every setting. The `machine` header carries it as a speed next to the clock:
`realtime=x1`, `realtime=x10`, `realtime=instant`.

`--no-sim-time` turns the simulated time off as well: an `MMU_LOAD` finishes without the
virtual clock moving at all, and nothing time-driven is observable. It is what most of the test
suite runs with, and the header then has no `realtime=` field.

The pacer advances the reactor, which **runs timers** (a `pause()` would only jump the clock,
see `reactor._sys_pause`). That is the whole point.

An operation a sensor starts, such as the preload after an insert, runs inside a reactor
callback, where the clock cannot be advanced. Its moves wait for their time there, as they do
on a printer, and the console runs the clock on until they are done
(`Console._finish_event_moves`). Tests that set pacing through the harness do not ask for this,
so their event-started moves still take no time.

What an event starts also **queues behind a command that is still running**, as it does on
Klipper's G-code mutex: filament pushed into a gate in the middle of a tool change is preloaded
once the tool change has finished, not from inside it.

**Virtual time is free** — advancing the clock 11 seconds costs milliseconds. The wait is what
takes real time, and it happens at an interactive prompt and never in a script, a pipe or the
test suite (`--wall` / `--no-wall` to force it either way). With no wait, each move is a single
advance of the clock.

A paced move is **walked, not jumped** — sliced at `PACE_TICK` (50ms)
of the time it is watched for, with the filament model,
the clock, the pinned-header repaint and the sleep all advancing together. One `advance()`
followed by one `sleep()` would freeze for the whole move: no LED frames, no repaint, no
intermediate position. A single 13-gate load produces ~240 updates, and the totals stay exact —
paced and unpaced end with the filament in the same place.

Every kind of move is paced, not just the plain ones: homing moves never reach
`trapq_append`, so until `pace_move()` became reusable an unload spent all of its seconds
inside the one bowden move while every home-to-sensor step happened in the same instant.

**Tip forming and purging get a flat `Session.MACRO_DURATION` (4s)** rather than a
distance/speed figure. Their bodies never run here, and what the harness models of tip forming
is only its *net* retraction — but the real macros spend their time ramming, cooling, dipping
and wiping over that span, so dividing the net distance by any one of the macro's own speeds
badly understates it (`unloading_speed_start` put the whole retract at 0.5s). A round number is
the honest answer for work that is deliberately not modelled.

**In the interactive simulator those bodies do run**, along with the cut and purge macros,
and there every toolhead move (`G0`-`G3`, the move back from a parked position) and `G4`
dwell takes the time its own speed gives it: the longer of the XYZ and extruder distances
over the feedrate, acceleration aside, with the extruder fed along as it goes. So a purge
lasts as long as its `G1 E` moves say, not a round number. The dwells Happy Hare itself asks
for (a servo settling, the encoder catching up) take their time too, and so do heaters: a
hotend heats at 12°C a second and cools at 4°C, any other heater at 0.5°C and 0.1°C, so
`M109` and `TEMPERATURE_WAIT` wait as long as that takes and a heater that is turned off
cools as the clock runs. A command that pauses (waiting on a TD-1, letting a sensor
settle) runs the clock through the pause, so timers fire during it. Moves issued from inside a
reactor callback are still immediate, and a `/print` job times its own moves in batches
instead of one by one. The unit-test harness does none of this.

Note the log still arrives in **blocks**, because Happy Hare only logs at operation-step
boundaries, not continuously. The header is what moves during a long move.

**One known consequence.** On `boxturtle` and `emu` — the shipped profiles with per-gate entry
sensors *and* `gate_autoload` — pacing makes them **preload twice**, and a subsequent load log a
spurious `Operation not possible. Filament is loaded`.

A *preload* is the operation that crosses the entry sensor (a load does not — the filament is
already past it), so it raises an insert event, and with `gate_autoload` set HH answers by
starting another preload. Happy Hare has the guard for exactly this
(`wrap_suspend_insert_events`, whose docstring describes it word for word) but applies it only on
the NFC-scan path. Unpaced it never surfaced, because the entry sensor's `event_delay` defers the
insert by 0.5s and no virtual time ever passed. Everything still completes correctly.

`/timestamp on` is what makes the pacing legible: output is stamped with the virtual clock as
of **when Happy Hare produced the line**, not when it was printed — `_drain()` runs after a
command returns, so stamping there gave every line of a load the same end-of-command reading.

```
> /realtime 1
> MMU_LOAD
23:05:41 Loading filament...
23:05:41 [T9] ███◉█┈┈┈┈┈┈┈┈┈ ...  ▷▷▷    0.0mm
23:05:49 [T9] ███◉██████████ ...  ▷▷▷  680.0mm      <- the bowden move took 8s
23:05:53 [T9] ███◉██████████ ... LOADED 801.8mm
```

The **starting state of the gates is set before bootup too**, as a printer that was used
yesterday has it: `Session.seed_loaded_gates()` places each gate's filament where a preload
leaves it (`gate_preload_parking_distance` from the preload endstop) and persists
`mmu_state_gate_status` before `klippy:ready`. Bootup then checks the persisted map against
the sensors exactly as it does on a printer, and nothing is preloaded afterwards. With
`--seed` the persisted map is a used machine's: a spent spool's gate is empty (and has no
filament), and one or two stocked gates are unknown. Bootup resolves an unknown gate whose
exit sensor sees the filament; on a unit with nothing to see it (ERCF), it stays unknown
until `MMU_CHECK_GATE`. `--no-preload` and `--no-calibrate` skip it, so a cold start is
still a cold start.

Lines the **console itself** adds are dimmed and prefixed `#`, so there is never a question
about which of them came off the MMU:

```
(")_(") Happy Hare v4.0.0 Ready...          <- Happy Hare, exactly as on a printer
Unit : ------------- unit0 -------------
...
# Happy Hare console  profile=ercf_vvd  gates=13     <- the simulator
# All 13 gates preloaded, extruder at 220 C.
# Log: /tmp/mmu.log
```

`#` and not `!`: `!! …` is already a command that raised and `?? …` one that does not
exist, so a lone `!` would read as a quieter error rather than as a note.


### Playing a print job — `/print job`

`/print job` plays a print from start to finish: Happy Hare's standard start sequence, the
toolchanges, and its standard end. It is the quickest way to see what a whole print does to
the console and to `mmu.log`:

```text
> /print job
# Print job print_job.gcode: 118 lines, molded to 13 gates, then processed by the Happy Hare preprocessor (PrusaSlicer)
Happy Hare initialized ready for print (no filament preloaded)
--------- Slicer MMU Tool Summary ---------
...
# Print job print_job.gcode complete: 86 lines, 43.0mm extruded, 3 toolchanges, 36s
# Ignored (not simulated): G28 x1, M140 x2, M190 x1
```

With no FILE it plays the **built-in job**, [support/print_job.gcode](support/print_job.gcode):
three short layers and three toolchanges, T0 → T1 → T2 → T0, between
`MMU_START_SETUP`/`MMU_START_CHECK`/`MMU_START_LOAD_INITIAL_TOOL` and `MMU_END`. It is
**molded to the loaded profile** before it plays — its tool numbers are folded onto the gates
that exist and its slicer metadata comes from the gate map, exactly `num_gates` long — so it
is an end-to-end test that should run clean on any profile. When it doesn't, the profile or
the harness has a problem worth looking at.

A job's printing costs virtual time only, whatever `/realtime` says: minutes of printing are
over in an instant. So that a front end can show what holds only while printing (FlowGuard
watching, the flow rate), each stretch of printing, twenty or more moves on end, is shown for
**four seconds of real time** where somebody is watching. A script or a pipe waits for nothing,
as with every other move, and neither does `/realtime 0`.

**`/print job test`** generates a job for the loaded machine instead of reading one, to
exercise sync feedback and FlowGuard (and the Happy Hare Console's FlowGuard graph) on any MMU
type. It has the same start and end sequence as the built-in job, and is shaped by options:

| Option | Default | |
|---|---|---|
| `TOOLCHANGES=n` | 2 | toolchanges after the initial load, through the gates in turn |
| `LENGTH=mm` | 300 | filament printed after each load, in 5mm moves |
| `END=ok\|clog\|tangle` | ok | how it ends: cleanly, or in a fault the print carries on into |
| `WANDER=%` | 2 | how far the gear's feed strays from the extruder's, either way |
| `SEED=n` | the session's `--seed` | repeats the same wander |

While it prints, the gear feeds up to `WANDER` % more or less than the extruder takes, changing
every 25mm, so the bowden gains and loses tension as a real one does and sync feedback has
something to correct. `END=tangle` then stops the gear feeding and `END=clog` the extruder,
and the print carries on for up to 1500mm for something to pause it: FlowGuard on a machine
with a sync-feedback buffer, the encoder's clog detection on one without.

```text
> /print job test END=tangle
# Print job test_job.gcode: 1120 lines, generated for 4 gates (TOOLCHANGES=2 LENGTH=300 END=tangle WANDER=2 SEED=0), then processed by the Happy Hare preprocessor (PrusaSlicer)
...
A tangle: the print should be paused within the next 1500mm
!! FlowGuard detected a tangle.
Reason for trip: Tension stuck after 505.00 mm motion and 40.40 mm relief (triggering parameter: flowguard_max_relief)
...
# Print job test_job.gcode held at line 671 (the machine paused): G1 X190 Y150 E5 F1800
# The job has set gate 2 GEAR=0 EXTRUDER=1: /feed off ends it
# Fix it, RESUME (or MMU_UNLOCK then RESUME), then /print resume - or /print cancel
```

Clear the fault with `/feed off` before `RESUME`, and `/print resume` prints the rest. A job
that completes instead says the fault went unnoticed, which is the answer for that
configuration: nothing on it was watching (a unit whose gear is not synced in print, an
encoder with `flowguard_encoder_mode: 0`, a clog on a buffer with only a tension switch). A
gate with neither a buffer nor an encoder refuses `END=clog|tangle` outright.

**`/feed`** is what the job uses, and works by hand too. `/feed GEAR=0.97` makes the selected
gate's gear feed 97% of a synced move (a spool that drags), `GEAR=1.03` over-feed, `GEAR=0` a
tangle and `EXTRUDER=0` a clogged nozzle; `/feed` shows what is set and `/feed off` ends it.
The difference goes into the buffer, or into the few mm of slack an unbuffered bowden has, and
an encoder sees what the gear really fed. A gate with a feed set also obeys its gear's
rotation distance — the gate's calibrated one is taken as true — so the correction sync
feedback makes really does bring the buffer back. Without one, a synced move feeds exactly
what is commanded at both ends and the buffer never moves in print.

**A job file may hold simulator steps**: `/sensor NAME on|off|auto` and `/feed ...` lines do
what the meta-commands do, part way through the print. They are checked before the print
starts, and whatever they did is undone when the job completes, fails or is cancelled — but
not while it is held by a pause.

**Any other file plays as written.** It is prepared the way Moonraker prepares an upload:
- a file carrying `; processed by HappyHare` plays unchanged;
- anything else goes through Happy Hare's real preprocessor (`components/mmu_server.py`), which
  fills the `!placeholders!` and turns `T<n>` into `MMU_CHANGE_TOOL … NEXT_POS`. Metadata the
  slicer footer doesn't provide is filled from the gates the file's tools map to;
- a file with no recognised slicer header is played unprocessed, as Moonraker would leave it.

A file is never molded, so one that needs five tools on a four-gate MMU fails inside Happy
Hare, as it would on a printer.

What is simulated:

- **The print lifecycle.** `print_stats` and `idle_timeout` move as `virtual_sdcard` would
  move them, so Happy Hare's automatic job start/end detection runs for real.
- **The idle timeout.** Outside a job, any command leaves `idle_timeout` Ready with the
  timeout counting from then, and a held job is Ready too. When it expires (on the live
  clock or `/advance`) the extruder heater goes off and the state returns to Idle. The
  unit-test harness does none of this: there the state only moves when a test sets it.
- **Macro bodies.** Configured `T<n>` macros run their real Jinja in both consoles
  and during jobs, delegating to `MMU_CHANGE_TOOL`. `MMU_START_SETUP`, `MMU_START_CHECK`,
  `MMU_START_LOAD_INITIAL_TOOL` and `MMU_END` are additionally enabled during jobs.
  Park macros retain their modeled effects; cut and tip-forming macros run their real bodies.
- **Extrusion.** `G0`–`G3` E, in absolute (`M82`) or relative (`M83`, or anything after `G91`)
  mode, with `G92` re-basing, go through the fake `gcode_move` to the toolhead and so into the
  filament model and the encoder while the gate is synced. XYZ only costs time.
- **The extruder heater.** `M104`/`M109` (and `SET_HEATER_TEMPERATURE`/`TEMPERATURE_WAIT`) set
  the target, and a wait arrives at it once the heater has had the time to get there. The
  `machine` header shows `nozzle=temp/target`.
  Other heaters are ignored.
- **Time.** Each move costs distance ÷ feedrate, `G4` costs its dwell, and the clock advances
  in half-second slices as the job plays, so timers fire across the print. Nothing sleeps, so
  even a long real print plays in seconds.

Anything else the harness doesn't know — bed and chamber heaters, `G28`, `EXCLUDE_OBJECT_*`,
`M73`, your own `PRINT_START` — is ignored and counted in the closing summary. If your slicer
start G-code calls Happy Hare's start macros from inside your own `PRINT_START`, that macro
doesn't exist here: call the `MMU_START_*` lines directly, as the built-in job does.

**A pause holds the job.** When the machine pauses, the job stops at that line and says so. Fix
what went wrong, `RESUME` (or `MMU_UNLOCK` then `RESUME`), and `/print resume` carries on from
the next line; `/print cancel` abandons it. Ctrl-C holds a job the same way. As in a real SD
print, a command that fails ends the job in `error`, and a `CANCEL_PRINT` in the file ends it
`cancelled`; neither can be resumed. A `T<n>` for a tool the MMU doesn't have also ends it in
`error`, where Klipper would only reply "Unknown command" and print on. `/print job` works in `--script` too, which makes a
reproducible run:

```bash
echo '/print job' > /tmp/job.txt
make console ARGS='--profile boxturtle --script /tmp/job.txt'
```

### Happy Hare Console

`make console` also serves the Happy Hare Console on the same local web API: open
`http://127.0.0.1:7125/sim/console/`, or the address printed in the console banner.
`--no-serve` disables both it and the web API. It is a repository of its own,
[Happy-Hare-Console](https://github.com/moggieuk/Happy-Hare-Console), that the simulator only hosts. Clone it beside this checkout and build it
(`make -C ../Happy-Hare-Console build`, which needs Node.js and makes `../Happy-Hare-Console/dist`), or set
`HH_CONSOLE_DIR` to the built folder of a checkout elsewhere; without it the address explains what to do. The telemetry it replays is
described in `extras/mmu/telemetry/README.md`. Tests: `make test UT=test_mmu_console_support.py`,
plus the console, web API and telemetry suites.

### Driving a real Mainsail or Fluidd — the web API

At a terminal, the console also serves a Moonraker-compatible API on `http://127.0.0.1:7125`
(if that port cannot be opened, a warning is printed and the console continues without the server), so an
unmodified Mainsail (or Fluidd) can connect to the simulator: the MMU panel shows live state,
the console shows everything Happy Hare says, and `RESUME`, `UNLOCK` and anything else typed
or clicked in the UI runs in the session as if typed at the prompt. The banner says where it
is, and `/web` repeats it with the commands to connect:

```text
Web API (for Mainsail/Fluidd): host 127.0.0.1  port 7125  (http://127.0.0.1:7125)
```

It is a development and documentation aid for seeing what the web UIs really do with Happy
Hare, such as the pause dialog; it is not a Moonraker clone. A method the UI asks for that is
not served gets a JSON-RPC error, and `http://127.0.0.1:7125/sim/unsupported` lists them.
`--no-serve` turns it off, and `--serve PORT` picks the port. When the default port is in use
(a real Moonraker on the same machine, say) the next free one is used and the banner warns;
a port named with `--serve` is never changed. Scripts and tests never start
it unless `--serve` is given, so they cannot fight over the port.

Spoolman is served to the page as Moonraker serves it: `server.spoolman.proxy` reaches the
fake Spoolman, whose spools carry what a real one sends (initial, remaining and used weight,
the lengths, the filament's weight and diameter), so a UI shows each spool's percentage. The
active spool is read and set with `server.spoolman.get_spool_id` and `post_spool_id`; the
spool Happy Hare activates on a load is the active spool, and the page is told when it changes.

Point Mainsail at it by running its dev server with that address, from a Mainsail checkout:

```bash
VUE_APP_HOSTNAME=127.0.0.1 VUE_APP_PORT=7125 npx vite serve
```

or, for a built Mainsail or Fluidd, add a printer at `127.0.0.1:7125` in its connection
dialog.

For a browser on another machine on your LAN, bind to the simulator computer's LAN address:

```bash
make console ARGS='--serve-host 192.168.0.157'
```

Use that address and port 7125 in Mainsail. `--serve-host 0.0.0.0` listens on all IPv4
interfaces; remote clients still use the simulator computer's LAN address. The default
remains localhost only. The simulator API has no authentication, so use LAN access only
on a trusted network. The bridge refuses requests whose `Origin` is a page from another site, and
whose `Host` is not this machine (DNS rebinding), so a web page you happen to visit cannot drive the
simulator; pages served from localhost, or from the address given to `--serve-host`, can. The Happy Hare Console
and Mainsail can connect simultaneously.

To see the pause dialog, pretend a print is running and make something fail:

```text
/print start
/runout 1
MMU_CHANGE_TOOL TOOL=1
```

Happy Hare sends the dialog as `// action:prompt_*` host command lines, which reach the UI
as Klipper would send them and are kept out of the console text.

Requests are only served between keystrokes, from the same idle tick as `/live`, so it needs a
terminal. Everything lives in `test/hh/webui_bridge.py`, which is standard library only.

### The log

Happy Hare writes its own `mmu.log`, and the console keeps it at **`/tmp/mmu.log`**, replaced
fresh on every run. It is live, so the useful thing is to watch it in a second window:

```bash
tail -f /tmp/mmu.log
```

`/log [N]` prints the path and the last N lines without leaving the prompt. `--log-dir DIR`
moves it, `--no-log` leaves it in the session temp dir to be discarded on exit. Raise the
detail with `MMU_TEST_CONFIG log_level=4`.

The harness on its own still writes the log into a temp directory it deletes on `close()`,
which is right for tests; `session(..., log_dir=...)` is what keeps it. Note that
`MmuLogger` binds to the process-global `logging.getLogger('mmu')`, so the **first** session
to boot in a process fixes the log path for all of them — one session per process, which is
how the console runs.

### If a warning shows up on a pink background

Run `make console ARGS='--color 16'`. Happy Hare's console messages carry HTML colors which
the console translates to ANSI, and 24-bit `ESC[38;2;R;G;Bm` is **not** safely ignored by a
terminal that lacks truecolor — the channels get read as separate SGR codes. HH's warning
color is `#FF69B4`, whose green channel is `0x69` = 105, and SGR 105 means *bright magenta
background*. So the warning arrives on a pink background.

`--color` defaults to `auto`, which only uses truecolor when `$COLORTERM` says `truecolor`
or `24bit` and otherwise emits 256-color (`38;5;N`). `--color 16` is the belt-and-braces
option: it emits nothing but plain `30-37`/`90-97`, which no terminal can misread.

The header is **pinned to the top of the terminal** while output scrolls beneath it, and it
is redrawn after every command and every `/advance`. There is nothing to poll and no
refresh thread — since the clock is frozen at the prompt, state cannot change while you
are typing. `/header GROUPS` switches groups live, `/header all` turns every group on, and
`/header off` hides it *and* releases the pinned band. `all` and `off` work on the
`--header` flag too — both go through the same parser. On a pipe or with `--inline-header`
it falls back to reprinting above each prompt.

### Reading the LED rows

```
  led unit0 exit     ██ ██ ██ ██ ██ ██ ██ ██ ██  [gate_status]
  led unit0 entry    ██ ██ ██ ██ ██ ██ ██ ██ ██  [filament_color]
  led unit0 status   ████████  [filament_color]
  led unit0 logo     ██████  [(0.0, 0.0, 0.3)]
  led unit1 exit     ██████████████ ██████████████ ██████████████ ██████████████  [gate_status]
```

One block per **physical** LED, in that LED's own color: `██` lit, `▓▓` lit but too dim to
show honestly, `··` off (grey). The LEDs of one gate run together and the gates are separated
by a space, so ViViD's seven-per-gate strip reads as four groups rather than 28
undifferentiated cells — and fits in 100 columns, which the ungrouped 117-column version did
not. `[...]` is the segment's effect from `led_manager.effect_state`; `[?]` means nothing has
painted it yet.

`▓▓` is not a third state, just an honest one. `black_light` is `(0.01, 0, 0.02)` — what an
idle `status` segment under `filament_color` shows, and what any black filament shows — and
that paints to xterm 16, i.e. pure black, *less* visible than the grey used for off. Anything
below 25% is therefore painted at 25% with its hue kept, and the lighter glyph is what tells
you the brightness on screen is a floor rather than a reading.

A lit LED used to be `##`, which was a problem rather than a shorthand: the glyph was painted
in the LED's color, and a white or grey LED — `mmu_breathing_white_fast` on `selecting`,
`mmu_sparkle` on `complete`, `white_light` for an uncolored gate under `filament_color` — came
out indistinguishable from ordinary text, because the terminal's default foreground *is* white.
A block in the same color still reads as a block.

All four segments are shown. `ercf_vvd`'s unit0 configures every one of them (9 exit, 9 entry,
4 status, 3 logo) precisely so every effect path has somewhere to land. Note `define_on` in
`config/base/mmu.cfg` restricts most effects to `exit`/`gates`/`status`: only
`mmu_breathing_red_slow`, `mmu_red_strobe` and `mmu_green_strobe_fast` can run on `logo`. That
restriction is deliberate — it caps how many effect instances get pre-computed, which grows
with gate count — so widen it in your own config, not in the shipped template.

### Scrolling back

Pinning costs you the terminal's own scrollback. The header is pinned with a DECSTBM scroll
region, and a terminal only saves a row when it scrolls off the top of the **full screen** —
rows that scroll out of a *region* are discarded. So the scrollbar and Cmd-Up show the
session up to the moment the header was installed and nothing after it.

The console therefore keeps its own copy of every line it printed — which is also what
`/redraw` repaints from — and **`/s`** (or `/scroll`) opens a viewer over it, header still
pinned:

```
  ...the log, scrolled back...
 scrollback  15-40 of 66 (26 back)   up/down  pgup/pgdn  home/end   q to return
```

Inside the viewer, `q`/Esc/Enter returns you to the prompt and these scroll:

| Keys | |
|---|---|
| Up/Down, or `j`/`k` | a line |
| `b`/`f`, space, Ctrl-B/Ctrl-F, or Shift-Up/Shift-Down | a page |
| Ctrl-U/Ctrl-D | half a page, as in vi |
| `g`/`G` | oldest / newest |
| PgUp/PgDn | a page — *if your terminal lets them through*, see below |

It is **modal on purpose**: it runs between `input()` calls, so readline is not active and
plain Up/Down keep meaning *previous command* at the prompt, which is the whole reason not
to bind the arrows to scrolling instead.

Only the keyboard is modal. **The simulator keeps running while you scroll**: the viewer runs
the prompt's idle tick itself between keys, so the live clock moves and the web UI is still
answered. Whatever that prints is added to the end of the log rather than written across
the pane: a view at the end follows it, and a view scrolled back stays on the rows you are
reading (the "N back" in the status bar grows).

**PgUp may never reach the console at all.** Terminal.app and iTerm2 keep fn-Up/PgUp for
their own window scrollback, and a key the emulator swallows cannot be seen by any program
running in it — that is why the letter keys are listed first and appear in the status bar.
If fn-Up scrolls your terminal window instead of the log, that is the emulator, not the
console, and the window it scrolls is showing the session from *before* the header was
pinned (see above for why).

`/scroll N` opens N rows back. `--scrollback 0` turns the buffer off; `/clear` empties it
along with the log.

#### Shift-Up, and why it only works on some machines

Where readline permits it, **Shift-Up** and **PgUp** open the viewer too, and whatever you
had half-typed is not lost: the binding is a readline macro bracketed with ctrl-a/ctrl-e, so
your text comes back with one press of Up afterwards.

That only holds on **GNU readline** — Linux, and therefore the printers. On **libedit**,
which is what Python's `readline` module is on macOS, a key binding cannot do this at all:
libedit delivers only the *first character* of a macro immediately and holds the rest until
the next input event. A one-character macro fires at once; `/scroll` puts a lone `/` on the
line and stops, and the remainder is then flushed into whatever you type next — turning your
next command into `/scroll MMU_STATUS`. There is no readline API, in either flavour, to bind
a key straight to Python.

So the console checks the backend and simply does not bind the keys on libedit, rather than
installing one that corrupts the next line. `/s` is the two-keystroke stand-in, and the
startup banner says which of the two you have. `/header off` remains the escape hatch: it
drops the pinned band and gives you the terminal's own scrollback back.

### Running against your own installed config

`--profile` takes a path as well as a profile name, so the console can run the config the
installer actually produced — hand edits included:

```bash
./install.sh -z -t                                       # writes /tmp/mmu_test
make console ARGS='--profile /tmp/mmu_test/printer_data/config'
```

Point it at the `printer_data/config` directory (its `printer.cfg` gives the authoritative
`[include mmu/...]` set and order) or straight at the `mmu/` directory. `mmu_vars.cfg` is
skipped and `[save_variables]` is redirected into a scratch copy, so the console never
writes to your install.

Pick your real hardware in `menuconfig` when the installer offers it. A default config
generated non-interactively (`make KCONFIG_CONFIG=... olddefconfig`) does *not* boot: it
leaves the gate-0 gear pins empty and fails with `Invalid pin description ''`.

### Three things that will look like bugs

1. **Most macro bodies do not run.** The fake `gcode_macro` records a call and normally never
   renders the body, so `T1`, the print start/end and the park/cut sequences produce
   **silence**. Use `MMU_CHANGE_TOOL TOOL=1`. The console notices a bare `T<n>` and says so.
   The console executes the reference purge macros as individual G1 moves.
   `MMU_COLD_PULL` is another exception: the console runs its body, heater waits included,
   so the complete maintenance workflow can be exercised. `/print job`
   is the other: while a job plays, `T<n>` and the print start/end macros run for real.
2. **A physical selector must be calibrated and homed before it can select a gate.** The
   console does that for you at startup (`boot(calibrate=True, pre_bootup=...)`);
   in a test, call `hh.boot(calibrate=True)`, or `hh.boot()` then `hh.calibrate()`, then
   `MMU_HOME UNIT=<n>`. Skip it and every selection fails with *"Selector is not calibrated"*.
   Calibration is **seeded** by default for speed, but `MMU_CALIBRATE_*` genuinely
   works — see § "Physical selectors" below.
   A real printer usually skips the homing because it restores the position it saved at
   shutdown; a harness session starts with no vars file, so there is nothing to restore. To
   model the printer instead, pass `boot(calibrate=True, selected_gate=<n>,
   selector_last_pos=True)` — see `seed_selection` / `seed_selector_last_pos`.
3. **Pause is sticky.** After a failed operation the MMU sits paused and later commands
   refuse. The prompt shows `PAUSED`; recover with `MMU_UNLOCK` / `MMU_RECOVER`.

One known limitation: commands are dispatched at top level, exactly as the tests do, so a
`ReactorCompletion.wait()` returns immediately instead of waiting. Dispatching inside the
reactor fixes that in theory but breaks `MMU_PRELOAD` in practice (every gate ends up
`EMPTY`), so the proven path wins — see the comment on `_dispatch()` in
[console.py](console.py) for the measurements.

---

## 1b. The filament-display sweep

```
make filament_display
make filament_display ARGS='-k UNKNOWN'
```

Renders `get_filament_position_string()` (the `[T0] ■◉■■◉■┈┈┈...` status line) across
every sensor/position/`gate_homing_endstop` combination — thousands of them, in
milliseconds — so a change to that method can be eyeballed everywhere at once instead
of one console prompt at a time. `filament_display.py` wraps a plain-data
`FilamentDisplayState` in a duck-typed stand-in for `self` and calls the *real*
`MmuController.get_filament_position_string` directly, so there's no copy of its logic
to keep in sync — only the stand-in's attribute names need updating if that method ever
touches something new on `self`.

Not part of `make test`: this repo's discovery pattern is `*`, not unittest's default
`test*.py`, so a `test_*.py`-style name alone wouldn't keep this out — `make test` would
sweep it in and print its whole render matrix as test output. Instead
`filament_display_review.py` defines a `load_tests(loader, tests, pattern)` hook, which
unittest's loader always consults in place of collecting `TestCase` subclasses; it
returns an empty suite unless `HH_FILAMENT_DISPLAY_REVIEW` is set, which only the
`filament_display` Makefile target does. It's a manual/visual review aid (most of it
renders combinations for a human to read, not asserts against them), not a correctness
suite that should gate CI — run it on demand when touching the status line.

`make UT='filament_display_review.py' test` won't work for this reason (same empty
suite, no env var set) — `make filament_display` is the only entry point.

---

## 2. What is where

```
test/
  test_mmu_*.py             the tests themselves — this is what you read and write
  select.py                 the file picker `make test` opens (§1)
  console.py                the interactive console (§1a)
  filament_display.py       duck-typed adapter for get_filament_position_string() (§1b)
  filament_display_review.py  the bulk sweep, run via `make filament_display` (§1b)
  hh/                       the harness: the fake Klipper and fake Moonraker
  hh/klippy_root/           41 stand-in modules that pretend to be Klipper's own code
  installer/                installer refresh, parser and menuconfig tests
```

The test files, grouped by what they're about:

| File | Tests | Covers |
|---|---:|---|
| **Foundation** | | |
| `test_mmu_import.py` | 12 | Happy Hare imports at all outside Klipper; repo-wide syntax check |
| `test_mmu_config.py` | 35 | the real shipped `config/` templates render correctly |
| `test_mmu_reactor.py` | 24 | the fake reactor itself (see §3) |
| `test_mmu_bootup.py` | 36 | config load → `klippy:connect` → `klippy:ready` → `mmu:bootup` |
| `test_mmu_profiles.py` | 43 | the same checks across the bootable machine profiles |
| `test_mmu_adc_compat.py` | 14 | the Klipper-version ADC compatibility shim |
| `test_mmu_buttons_compat.py` | 1 | switch sensors on Klipper without `register_debounce_button` |
| `test_mmu_hall_endstop.py` | 6 | the hall-effect `[mmu_toolhead]` endstop booting on ADC pins and following their readings |
| `test_mmu_qidi_plus4.py` | 14 | the QIDI Box on a Plus4 toolhead: load homing on the hall sensor, one shared Hall sensor across two MMU units, unload parking, the cut before the extruder and its check against the measured hall sensor position, two load/cut/unload cycles on every gate, `MMU_MOTORS_OFF` then homing (#1532), the double-press cut |
| **Filament handling** | | |
| `test_mmu_motion.py` | 56 | loading, parking, preloading filament |
| `test_mmu_toolchange.py` | 30 | `MMU_CHANGE_TOOL`, load and unload end to end |
| `test_mmu_confirm_loaded.py` | 20 | the in-print "loaded" sensor check after a toolchange or RESUME, and where it must not fire |
| `test_mmu_pressure_advance.py` | 7 | pressure advance zeroed and restored around tip forming and purging; the already-0 debug note |
| `test_mmu_encoder.py` | 36 | gate homing by encoder motion instead of by switch |
| `test_mmu_bowden_chunk.py` | 10 | opt-in chunked fast bowden move: a jam stops the load or unload within a chunk; off by default |
| `test_mmu_extruder_load.py` | 8 | the encoder check on the final load to the nozzle, and skipping its shortfall test once a buffer has confirmed extruder grip |
| `test_mmu_flowguard.py` | 11 | encoder FlowGuard on an encoder shared by two units: arming, handover on toolchange, pause/resume, runout |
| `test_mmu_endless_spool.py` | 18 | runout detection, clog-vs-runout, gate remapping |
| **NFC and Spoolman** | | |
| `test_mmu_nfc.py` | 29 | NFC readers are configured and instantiated |
| `test_mmu_nfc_scan.py` | 54 | `MMU_NFC_SCAN`, the preload NFC compound endstop, the homing presence probe |
| `test_mmu_nfc_i2c.py` | 20 | software (bit-banged) i2c for PN532/PN7160, bus-collision validation |
| `test_mmu_nfc_probe.py` | 47 | the non-blocking presence probe, driver-level (real RC522 over a scripted bus) |
| `test_mmu_nfc_uart.py` | 80 | PN532 over HSU/UART: the byte-stream framer, the probe invariants, the `interface` option |
| `test_mmu_compound_endstop.py` | 16 | which child stopped a first-wins compound home (pure logic) |
| `test_mmu_tag_parser.py` | 36 | RFID tag decoding (pure logic, no fakes at all) |
| `test_mmu_moonraker.py` | 61 | the Moonraker half: Spoolman lookups, auto-create |
| `test_mmu_roundtrip.py` | 54 | Klipper and Moonraker talking to each other |
| **Presentation** | | |
| `test_mmu_leds.py` | 34 | LED effects, flashes, the pending overlay |
| `test_mmu_console.py` | 211 | the interactive console of §1a — rendering, command dispatch |
| `test_mmu_print_job.py` | 29 | `/print job` end to end, molding the built-in job, and the fake G-code it needs: parsing, extrusion modes, the extruder heater |
| `test_mmu_webui_bridge.py` | 16 | the Moonraker-compatible web API the console serves: handshake, status, gcode, the pause dialog reaching a UI, and refusing cross-site pages, oversized bodies and unmasked frames |
| `test_mmu_simulator_telemetry.py` | 7 | the simulator's telemetry capture, real macros and the bridge |
| `test_mmu_console_support.py` | 13 | the Happy Hare Console's hosting by the simulator: parameter editor, serving the Console's checkout, profile restart and upload |
| `test_mmu_live_status.py` | 14 | the status objects the Happy Hare Console subscribes to |
| `test_mmu_movement_telemetry.py` | 20 | movement start/outcome pairs, toolchange start/end markers, and the replay state around them |
| `test_mmu_gcode_telemetry.py` | 24 | G1 extrusion and MMU command scopes |
| `test_mmu_selector_telemetry.py` | 6 | selector motion, servo and homing records |
| `test_mmu_telemetry_capture.py` | 49 | replay state, state deltas, the rolling baseline, the settle read after the last event, the read when a command ends |
| `test_mmu_telemetry_stream.py` | 26 | acknowledged delivery, folding acknowledged records, resend after a lost ack, replacing a failed capture, the recording mode |
| `test_mmu_telemetry_api.py` | 18 | the Klipper webhook adapter and the Moonraker component together, including Klipper-driven recording |
| `test_mmu_telemetry_store.py` | 12 | Moonraker-side history, on and one-toolchange recording |
| `test_mmu_dev_test.py` | 25 | every `_MMU_TEST` developer probe — breadth, not depth |

Counts as the picker reports them.

### Coverage map

Green is not the same as covered. Roughly where things stand:

| Area | State | Notes |
|---|---|---|
| Config rendering and load | **solid** | real templates and the bootable shipped machine/unit profiles |
| Bootup sequence | **solid** | including the error sentinel that stops bootup faking success |
| Tag decoding, Spoolman round trip | **solid** | including auto-create and the miss cache |
| Load / unload / tool change | **good** | the happy path and its common failures |
| Gate homing — switch and encoder | **good** | both branches of `_home_to_gate` |
| Preload and insert handling | **good** | |
| Endless spool and runout | **good** | including the clog-vs-runout decision |
| LEDs | **good** | effects and overlays; not the neopixel protocol |
| Sync feedback / buffer sensors | **partial** | EMU's analog sensor boots; the tension logic has a known bug |
| Selector homing and selection | **good** | `LinearSelector`, `LinearServoSelector`, `LinearMultiGearSelector`, `RotarySelector`, `IndexedSelector`, `ServoSelector`, and `VirtualSelector` are booted or exercised — `test_mmu_selector.py`. `MacroSelector` direct-mode dispatch is covered without executing a user macro |
| Calibration | **partial** | seeded by default for speed, but `MMU_CALIBRATE_SELECTOR` (manual and `AUTO=1`) and `MMU_CALIBRATE_BOWDEN` run for real — `test_mmu_selector.py` |
| Developer commands (`_MMU_TEST`) | **partial** | every option is run and must not raise — `test_mmu_dev_test.py`. What the stress probes *provoke* is step-generation timing the harness does not model |
| Espooler | **partial** | only spool-weight power scaling and its gate-map weights — `test_mmu_espooler.py` |
| FlowGuard | **none** | |
| Multi-unit machines | **good** | `ercf_vvd` renders, boots and loads on both units |
| Klipper motion and timing | **none** | out of scope by design — see §9 |

Blunter version: of Happy Hare's **69 user-facing `MMU_*` commands, tests drive 14**. Those
14 are the ones a print depends on, and the internal `_MMU_*` sequence macros run
underneath them — but most administrative and calibration commands have never been called
here. A green suite says the operational core works, not that the command set does.

---

## 3. How the fakes work

You mostly won't touch these, but knowing the shape helps when something behaves oddly.

**The fake `klippy` tree.** Happy Hare installs by symlinking `extras/**.py` into
`<klipper>/klippy/extras/`, and its imports only resolve in that shape. So the harness
builds that exact layout in a temp directory — Happy Hare's real files symlinked
alongside 41 stand-in modules (`mcu.py`, `toolhead.py`, `pins.py`, and so on). Happy Hare
cannot tell the difference.

**The reactor and virtual time.** Klipper's "reactor" is its scheduler: it runs timers and
callbacks. The real one uses the wall clock. Ours uses a **fake clock you control**:

```python
hh.reactor.advance(20.0)     # 20 seconds pass instantly
```

This matters because Happy Hare is full of long timers — a 20-second pending-spool
timeout, a 5-second warning window, a 2.5-second boot delay. Real waiting would make the
suite unusable. `advance()` runs every timer that falls due, in order.

**The filament model.** Two numbers per gate: where the filament's leading edge (the *tip*)
is and where its trailing end (the *tail*) is, in millimeters, measured so that `0` is the
gate's sensor. Filament occupies everything between them, so a switch reads "triggered"
when it sits inside that span. When Happy Hare commands a move, the harness works out which
sensor trips first and how far the filament actually gets. Default layout:

```
spool ... entry(-150) ... park(-100) ... gate/exit(0) ... encoder(+20) ... extruder(+700)
```

The tail is normally infinitely far back — a spool is attached, so anything behind the tip
is filament. `fil.exhaust(gate)` gives it a real end, which is what a runout physically
*is*. Without that, every simulated runout looks like a clog to Happy Hare because the gate
sensor never releases.

**A motor moves only the filament it holds:** the gear while the filament spans it, the extruder
while it spans the extruder gears, a synced move while it spans either. So a runout whose end
has passed the gear can only be pushed back by the extruder, and no further than the extruder's
own grip lasts (about `toolhead_extruder_to_nozzle`). Where the gear is:

- `mmu_gear` in the profile's `filament_layout`, if it has one;
- else, on a unit with a gear on every gate, just inside the entry switch: such a unit ejects
  by backing the tip out to that switch;
- else, on a unit whose one gear serves every gate through a selector, just behind the parked tip.

These are assumptions, not measurements, and on several profiles they put the gate sensors
further from the gear than an extruder reaches. Two placements give a runout that can be
recovered: `fil.exhaust_at_entry(gate)` (the end has passed the entry switch but not the gear)
and `hh.exhaust_within_reach(gate, at)` (the end is past the gear, on a machine whose gear is
near enough). A filament offered at the gate short of the gear is fed onto it by a forward move,
as the person loading it would. `fil.enforce_grip(enable=False)` turns the rule off for a test
of the model's own arithmetic; `fil.enforce_grip(gear=position)` moves the gear. See
`test_mmu_runout_grip.py`.

**The bypass** has a filament of its own, which only the extruder and toolhead sensors see.
Nothing at the MMU feeds it, so the model holds it up to the extruder gears, as a hand would,
whenever a move feeds it: `MMU_LOAD` with the bypass selected works with no placement, and
`/sensor extruder on` starts a bypass autoload. After an unload it stays at the extruder
sensor ("pull the filament out") until `/sensor extruder off` or another gate's filament moves.

The encoder is not a switch: it reports *motion*, so what matters is how much of a move
happened while filament covered the wheel. That is `fil.travel_over()`, and the harness
turns it into real pulses so Happy Hare's own counter callback does the accumulating.

Sync-feedback buffers also have physical travel. Tension-sprung buffers rest squeezed,
compression-sprung buffers rest expanded, and neutral buffers rest at the midpoint.
Filament advances freely until it contacts the stationary extruder gears. Further gear
feed expands the buffer; contact alone does not mean the extruder has gripped the filament.
Reversing takes up stored compression before withdrawing the tip. The compression switch lies at
`(buffer_maxrange + buffer_range) / 2` of physical travel, and tension at
`(buffer_maxrange - buffer_range) / 2`. Gear-only and extruder-only moves change that
stored travel in opposite directions, so a paced console load visibly passes through tension,
neutral and compression. Once filament is gripped by the extruder, gear-only moves
keep its downstream tip stationary and change buffer travel instead. Travel is bounded by
`buffer_maxrange`; additional displacement is retained as unabsorbed compression or tension,
so reversal takes up that excess before the buffer leaves its stop. Equal gear/extruder
movement leaves the buffer unchanged. Simulated physical buffer switches release where they close unless `/buffer HYSTERESIS=mm` gives them hysteresis;
proportional buffers retain their configured virtual-switch thresholds. The Happy Hare Console shows travel and any unabsorbed displacement
in millimeters, not force. Without a modeled buffer, relative displacement is reported but
no Bowden spring is simulated. The inline piston rests at the configured spring position
when empty. Switch readings
constrain its displayed position, while proportional buffers use the actual analog reading
within the sensor range and modeled displacement beyond it. Analog sensor injection remains
available through the existing simulator controls. Both rectangles are transparent so the
filament remains visible.

**Hall filament width sensors.** QIDI printers read filament at the extruder with an
analog hall-effect sensor on two ADC pins, which Happy Hare turns into an extruder or toolhead
endstop (`MmuHallEndstop`). The model drives it like any other sensor at its position, but by
feeding *both* pins: the readings a 1.75mm filament (or no filament) would give, worked out
from the sensor's own `hall_cal_dia*`/`hall_raw_dia*` calibration. The sensor smooths its
diameter over successive readings, so the harness keeps feeding until the state flips, as a
real one does over a few report intervals. `qidi_plus4` is the profile that has one.

**The fake Moonraker** provides a working in-memory Spoolman — not a mock. When Happy Hare
auto-creates a spool, a spool really is created, and the next scan of that tag really
resolves to it. That round trip *is* the thing under test.

---

## 4. Writing a test

Python note: a test is a method whose name starts with `test_`, inside a class inheriting
`unittest.TestCase`. `setUp` runs before each test, `tearDown` after. Assertions are
methods: `self.assertEqual(a, b)`, `self.assertTrue(x)`, `self.assertIsNone(x)`.

A minimal test:

```python
import unittest
from test.hh import session

class TestMyThing(unittest.TestCase):
    def setUp(self):
        self.hh = session('boxturtle')   # pick a machine profile
        self.hh.boot()                   # config load -> connect -> ready -> bootup
        self.assertEqual(self.hh.errors, [])

    def tearDown(self):
        self.hh.close()                  # always; it cleans up threads and temp files

    def test_gate_starts_empty(self):
        self.assertEqual(self.hh.mmu.gate_status[0], 0)
```

`self.hh.mmu` is the **real** `MmuController`. Anything you could inspect on a live
printer, you can inspect here.

### Things you'll commonly do

```python
# run a gcode command exactly as a user would
hh.run_gcode('MMU_PRELOAD GATE=1')

# put filament somewhere (quietly — see §5)
hh.place_filament(0)                       # at the park position
hh.place_filament(0, position=-40.0)       # somewhere specific

# drive a sensor through its real callback path
hh.sensor('mmu_entry_0').set(True)
hh.sensor('mmu_entry_0').present           # what Happy Hare currently believes

# run the spool out (see §5.6) — the filament keeps its tip, but loses its tail
hh.filament().exhaust(0)

# jam it: the tip can't pass 700 (or retract past `behind=`); the gear slips, so an
# encoder stops counting and a homing move past the jam never triggers. unjam() clears it
hh.filament().jam(0, ahead=700.)

# move time forward
hh.reactor.advance(5.0)

# check nothing went wrong
self.assertEqual(hh.errors, [])
```

### Choosing a profile

A profile is a set of menuconfig choices; the harness renders the **real shipped
templates** from them, so a broken template shows up as a test failure.

| Profile | What it gives you |
|---|---|
| `boxturtle2_ercf` | three units on one toolhead: two BoxTurtle 1.0 (4 gates each, `VirtualSelector`) and an ERCF 1.1sb (8 gates, `LinearServoSelector`, encoder) — 16 gates, for the scrolling unit rack |
| `ercf_quattrobox` | multi-unit, mixed selector types with a shared downstream buffer and independent gate encoders |
| `ercf_mmu_cutter` | a single ERCF 1.1sb (8 gates, encoder) with a servo cutter at the MMU run as the post-unload extension, and no tip forming or toolhead cutter |
| `ercf_vvd` | **the console default.** A multi-unit profile and a transcription of a real machine: ERCF 1.1sb (9 gates, `LinearServoSelector`, encoder) + ViViD 1.0 (4 gates, `IndexedSelector`), 13 gates. Also the one with a sparse per-gate device list, a filament heater, and full LED coverage: unit0 wires all four segments (9 exit on an external chain, 9 entry, 4 status, 3 logo) while unit1 has 28 exit LEDs over 4 gates |
| `boxturtle` | 4 gates, no NFC — the default for most tests |
| `tradrack` | a physical (servo) selector, single unit, no encoder — the simplest physical-selector case |
| `tradrack_encoder` | TradRack with a Binky encoder 31mm after the shared exit, shared-exit homing and −48mm parking |
| `chameleon` | 3D Chameleon: the only `RotarySelector`, and the only machine with no servo — one gear motor reversed on half the gates, and "release" means driving the carriage to the opposing gate's offset |
| `pico_mmu` | PicoMMU's `ServoSelector`; deliberately boots uncalibrated because its gate angles depend on the physical cam build |
| `mmx` | MMX's `ServoSelector` with its vendor gate-angle order; also used for a full load/unload selector test |
| `night_owl` | Night Owl at 2 gates on the OwlFC-Mini, with a shared PN532 reader, a bowden TD-1, and an enclosure heater with an AHT2X temperature and humidity sensor |
| `night_owl_fan` | `night_owl` plus a managed fan following the environment sensor. Not a practical machine: it is there to show how a UI copes with a small unit that reports everything |
| `qidi` | QIDI Box at its shipped defaults: fixed board, shared hub endstop, tension buffer, dryer, and the Q2 toolhead with its cutter |
| `qidi_plus4` | QIDI Box on a Plus4: the Plus4 toolhead preset at its defaults, so a hall-sensor extruder entry, a cutter before the extruder and the hub's motion sensor as the encoder (no buffer). The hall sensor sits where it was measured on a real Plus4, 24mm above the gears |
| `quattrobox_v2` | QuattroBox v2 on its Chameleon X5 board: eject buttons, Binky encoder, PSF-style proportional buffer, heater on two 3950 thermistors, two BME280s, and a shared PN532 reader and bowden TD-1 |
| `emu` | 5 gates; with `quattrobox_v2`, the shipped profiles with an analog buffer sensor |
| `encoder` | BoxTurtle plus an encoder, homing to it instead of to the gate switch |
| `nfc_single` | one common NFC reader |
| `nfc_per_gate` | one reader per gate |
| `nfc_per_gate_sparse` | per-gate readers with gate 2 switched off at the menuconfig toggle, its reader name deliberately left behind — the sparse per-gate list on a single unit |
| `nfc_pn532_uart` | one common PN532 over HSU/UART — the only host-serial reader |
| `nfc_spoolman` | per-gate NFC + Spoolman enabled + auto-create |

There are more `nfc_*` profiles than these — one per reader type and transport
(`nfc_pn5180`, `nfc_pn532`, `nfc_pn532_sw_i2c`, `nfc_pn532_uart_per_gate`, ...). They
exist because each renders a *different* set of config keys, which is where template
bugs hide. `test/hh/profiles.py` is the list, with a comment on each explaining what it
catches.

### Physical selectors, and what "calibrated" means here

`test/hh/selector.py` models where a unit's selector endstops sit — a **separate axis** from
the filament path, which is one scalar per gate and has no carriage. Two **endstop** geometries,
because the shipped families disagree: the `LinearSelector` family (ERCF, Tradrack) has one home
switch and reaches gates by plain moves to calibrated offsets, while `IndexedSelector` (ViViD)
has no home switch at all and one index switch per gate, visited in `selector_gate_order`.
`LinearMultiGearSelector` shares the linear geometry but uses one gear drive per gate and still
has to home its physical selector axis. `RotarySelector` (3D Chameleon) shares the first
geometry but not its meaning: with no servo,
the carriage position *is* the grip — a released gate parks at another gate's offset
(`selector_release_gates`), so gate → position is not a bijection.

**The carriage is tracked**, in `SelectorAxis.carriage`, the same way `filament.py` tracks the
filament — because the two meanings of "position" have to be kept apart. `MmuGenericRail.home()`
rebases the axis to `forcepos` immediately before every homing move, so the stepper coordinate
says nothing about where the carriage physically is. In the fake `MCU_stepper`:

| | effect |
|---|---|
| `set_position()` | redefines the coordinate frame; **mcu-preserving**, as in real Klipper |
| `harness_note_motion()` | real travel; moves the mcu step count |

Motion reaches the axis from exactly two places — the fake `HomingMove` and
`Session._on_manual_move`. Both must call `advance()`; a plain move that is not observed leaves
the carriage on the home switch through the retract inside `rail.home()`, and the second homing
move then measures zero.

**Calibration is seeded by default, but not fake.** `Session.calibrate()` writes selector
offsets, bowden length, gear rotation distance and encoder resolution using HH's own published
formulas and the harness's own filament geometry, so no numbers are invented. It is a shortcut,
not a substitute: `MMU_CALIBRATE_SELECTOR` (manual and `AUTO=1`) measures real travel and is
covered by `TestSelectorCalibration`. To drive the real flow, boot uncalibrated
(`hh.boot()` with no `calibrate=`, or `make console ARGS='--no-calibrate'`) and place the
carriage where the procedure expects it — `axis.place(mm)` in a test, `/selector` in the console.

`boot(calibrate=True)` seeds *before* `klippy:ready`, so Happy Hare's own `handle_ready` loads
the variables and the "not found in mmu_vars.cfg" warnings never fire. Called after ready, as
tests do, `calibrate()` applies the values in memory instead. A bare `boot()` seeds nothing,
because uncalibrated is a real state HH has to cope with and tests assert it.

**Tip forming is the one macro with an effect.** Bodies do not run (see §"Three things that
will look like bugs"), but HH measures how far the extruder moved during `_MMU_FORM_TIP` and
refuses the unload if the answer is zero — so on a machine with an encoder a no-op tip form
reads as a jam. `printer.harness_macro_effects` maps a macro alias to a callable; the one
registered effect retracts the extruder and moves the filament model together, by a distance
read from the machine's own `_MMU_FORM_TIP_VARS`.

The first five profiles above are shipped machine types. `encoder` is derived — BoxTurtle with menuconfig
options flipped. That is only safe when the resulting config renders *complete*: enabling a
feature outside the starter that ships it can leave dependent parameters blank, producing a
machine that boots but behaves like nothing real. Render it and read the section before
trusting it; an earlier attempt to bolt a proportional buffer onto BoxTurtle had to be
reverted for exactly this reason.

For NFC reads, add `virtual_nfc=True` so readers return tags from the filament model:

```python
hh = session('nfc_per_gate', virtual_nfc=True)
hh.boot()
hh.filament().attach_tag(0, '04A1B2C3')     # gate 0's filament carries this tag
```

### Testing both halves together

```python
from test.hh.roundtrip import RoundTrip

with RoundTrip(profile='nfc_spoolman') as rt:
    rt.present_tag('DEADBEEF', gate=None, material='PETG', min_temp=230, max_temp=250)
    # Klipper asked Moonraker, Moonraker created a spool and called back
    self.assertEqual(rt.mmu.pending_spool_id, rt.db.created_spools[0])
```

`present_tag()` injects at the exact point a real reader hands off, so no hardware is
involved. `RoundTrip` pumps messages between the two sides until everything settles.

---

## 5. Six things that will bite you

These are all real behaviors, learned by getting them wrong.

**1. Placing filament is an event.** Covering the entry switch is an *insert*, and Happy
Hare responds by preloading that gate. `place_filament()` suppresses that by default so
you can set up a scenario. Pass `quiet=False` when you actually want to test insert
handling.

**2. LED tests must wait ~12 seconds first.** `effect_initialized` (the rainbow) is a
unit-wide timed effect lasting 8 seconds from boot, and a flash requested while it holds
the unit is *dropped*. Without `hh.reactor.advance(12.0)` you're measuring the rainbow.

**3. `effect_state` doesn't show the pending overlay.** It records the *underlying*
configured effect — that's deliberate. Check the overlay with
`led_manager._pending_overlay_effect(unit, 'exit')` instead.

**4. `spoolman_led_segment: gate_status` is not a segment name.** It means "the segments
showing per-gate availability", i.e. `exit` and `entry`. Passing `'gate_status'` where a
segment name is expected silently returns `None`.

**5. Geometry is constrained by Happy Hare, not free.** The entry switch must sit between
the park position and the gate sensor, so a parked filament leaves it clear — Happy Hare
marks a gate `GATE_UNKNOWN` if preload finishes with it still covered. Also: a preload can
only realistically start with filament *already past* the entry switch, because that's
what a user's push produces.

**6. A runout needs `fil.exhaust(gate)`, not just an empty gate.** Moving filament away
isn't a runout — the spool is still attached, so the gate sensor stays covered and Happy
Hare correctly calls it a clog. `exhaust()` gives the filament a real trailing end. Getting
this wrong makes Happy Hare look broken when it is being right about an impossible machine.

---

## 6. Skips and expected failures

```
OK
```

**`expected failures`** are known bugs, written as tests of what *should* happen and
marked `@unittest.expectedFailure`. They're **self-healing**: Python reports an
unexpected success as a *failure*, so the moment someone fixes the bug the suite goes red
and tells you to delete the marker. If a test you didn't touch suddenly fails that way,
you probably fixed something — check, then remove the marker and its comment.

There are currently no skips or expected failures. `test/installer/test_build.py` now
exercises a same-version v4.00 refresh baseline; future version migrations should add
focused before/after fixtures alongside it.

---

## 7. Debugging a failing test

**Read the assertion first.** Most have a message explaining what the code is supposed to
do and why.

**Ask Happy Hare what it did.** Turn on its own trace logging:

```python
hh.mmu.p.log_level = 3          # 3 = trace
hh.run_gcode('MMU_PRELOAD GATE=0')
for line in hh.console:
    print(line)
```

This prints Happy Hare's real internal narration — every move, every homing result, every
decision. It is by far the fastest way to see what actually happened. There's also a full
log file at `hh.tmpdir + '/mmu.log'`.

**Ask the model what moved:**

```python
print(hh.filament().history)
# [(0, 100.0, 'homing -> mmu_exit_0'), (0, -100.0, 'move')]
#  gate, millimeters, why
print(hh.filament().describe(0))
# gate 0 tip=-100.0 mmu_entry_0=0 mmu_exit_0=0 mmu_shared_exit=0 filament_compression=0
```

**Check what got sent where:**

```python
hh.gcode.executed        # every gcode command run
hh.errors                # anything Happy Hare reported as an error
hh.webhooks.calls        # calls Klipper made to Moonraker
hh.pins.types_by_pin()   # which pin was set up as what
```

**If a test hangs or times out**, it's usually the reactor waiting on something that never
happens. `advance()` has a watchdog that fails with the list of pending timers rather than
hanging forever.

---

## 8. Working on Happy Hare with this

A reasonable loop:

1. Run the file closest to your change first — it's seconds, not a minute. `make test`, `n`,
   `+`the file's name, Enter; after that `make LAST=1 test` repeats it with no picker.
2. Change the code.
3. Re-run that file, then `make test` + Enter (everything) before committing.
4. Add a test for what you changed. If you fixed a bug, the test should fail before your
   fix and pass after — check that, or you don't know it's testing anything.

**When you find a bug you're not fixing now**, write it as an `@unittest.expectedFailure`
describing the correct behavior, with a comment explaining the cause. It documents the
problem, proves it's real, and cleans itself up when fixed.

**Prefer driving real commands** (`hh.run_gcode('MMU_PRELOAD GATE=1')`) over calling
internal methods. Internals skip the command wrapper that sets up state, which has already
caused confusing failures.

---

## 9. What this does *not* cover

Worth knowing so you don't over-trust a green run. The coverage map in §2 has the
per-area picture; these are the structural limits behind it.

- **No real motion.** No acceleration, step generation or timing. The harness tests
  Happy Hare's *sequencing*, not Klipper's motion planner. Timing bugs, "timer too close",
  and step-generation issues are invisible here.
- **No real hardware protocol.** The RC522 init sequence is exercised, but tag *reads* are
  faked at the driver level. The PN532 and PN7160 I²C drivers aren't covered at all.
- **Proprietary tag formats are untested.** Bambu, Creality, QIDI and Anycubic parsing
  needs captured dumps from real spools — synthesizing them would only prove the test
  agrees with itself.
- **Encoder and gear calibration are seeded, never measured.** `MMU_CALIBRATE_ENCODER` and
  `MMU_CALIBRATE_GEAR` would only re-derive the numbers the harness generates its moves
  from, so they would confirm arithmetic rather than test anything.
- **Macros load but mostly don't run.** The shipped `config/macros/*.cfg` are read
  verbatim so sequences can find them, but a test that asserts on macro *behavior* would
  be testing Klipper's Jinja, not Happy Hare.
- **The fakes could be wrong.** They're written against real Klipper's behavior, but
  where they diverge, a test can pass while the real thing fails.

Green means "Happy Hare's logic does what we think" — not "this will work on a printer".
It is still the difference between finding a bug in ten seconds on a laptop and finding it
mid-print.
