# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Opt-in, bounded capture of source events and the state needed to replay them.
#
# Capture runs on the printer thread. Readers receive detached copies. No printer
# objects, simulator coordinates or per-stepper samples enter the recording.
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
import collections
import copy
import logging
import math
import time

from ..mmu_constants import FILAMENT_POS_UNLOADED

SETTLE_DELAY = .25  # Quiet time after the last event before state that settled late is read


def plain(value):
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {str(key): plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(item) for item in value]
    return value


def changes(previous, current, path=()):
    """Leaf replacements with explicit removals; None remains a valid value."""
    result = []
    for key in sorted(previous.keys() | current.keys()):
        child = (*path, key)
        if key not in current:
            result.append(dict(path=list(child), remove=True))
        elif key not in previous:
            result.append(dict(path=list(child), value=current[key]))
        elif previous[key] == current[key]:
            continue  # Most of the state is unchanged at any one event
        elif isinstance(previous[key], dict) and isinstance(current[key], dict):
            result.extend(changes(previous[key], current[key], child))
        else:
            result.append(dict(path=list(child), value=current[key]))
    return result


def display_hex(color):
    """Hex for the Happy Hare Console: six digits, then two of alpha if translucent; grey when the colour is unset"""
    from ..mmu_utils import MmuColorUtils
    return MmuColorUtils.color_to_rgb_hex(color, '808182')


def display_color(color):
    return display_hex(color)[:6]


def apply_changes(state, delta):
    for change in delta:
        target = state
        for key in change['path'][:-1]:
            target = target.setdefault(key, {})
        key = change['path'][-1]
        if change.get('remove'):
            target.pop(key, None)
        else:
            target[key] = copy.deepcopy(change['value'])


def merge(target, source):
    """Deep-merge source into target in place."""
    for key, value in source.items():
        if isinstance(value, dict) and isinstance(target.get(key), dict):
            merge(target[key], value)
        else:
            target[key] = copy.deepcopy(value)
    return target


class ReplayState:
    """
    Read a small allowlist directly, avoiding the broad mmu.get_status scan.
    Tunable parameter sets are read by static(): once at the start, then only when a command ends.
    Runtime edits made through the parameter sets arrive as config_changed events.
    """
    # Gate map attributes shown for a spool, beside the status, colour and weights read above
    GATE_MAP_ATTRIBUTES = ('gate_filament_name', 'gate_material', 'gate_vendor', 'gate_temperature',
                           'gate_spool_id', 'gate_speed_override', 'gate_spool_rfid', 'gate_td1_color', 'ttg_map',
                           'endless_spool_groups')
    GATE_FLOAT_ATTRIBUTES = ('gate_td', 'gate_initial_weight', 'gate_remaining_weight')
    MACRO_VARIABLES = ('blade_pos', 'cutter_before_extruder', 'retract_length', 'pushback_length', 'rip_length',
                       'cooling_tube_position', 'cooling_tube_length', 'cut_length')
    # Where the toolhead is sent during MMU commands, and what parking has saved
    POSITION_VARIABLES = {
        '_MMU_SEQUENCE_VARS': ('park_toolchange', 'park_runout', 'park_pause', 'park_cancel', 'park_complete',
                               'pre_unload_position', 'post_form_tip_position', 'pre_load_position', 'min_toolchange_z'),
        '_MMU_CUT_TIP_VARS': ('pin_loc_xy', 'pin_loc_compressed_xy', 'pin_park_dist', 'cutting_axis', 'safe_margin_xy'),
        '_BLOBIFIER_VARS': ('purge_x', 'y_offset', 'tray_top', 'purge_start', 'brush_start', 'brush_width',
                            'brush_y_offset', 'brush_clearance_x', 'brush_top', 'enable_shaker', 'shaker_pos_x',
                            'shaker_arm_z'),
    }
    PARK_VARIABLES = ('saved_xyz', 'saved_pos', 'next_xy', 'next_pos', 'toolchange_z')

    def __init__(self, mmu):
        self.mmu = mmu

    def sync_feedback_history(self, pending, described=()):
        """What each unit's sync controller did, kept by the unit in memory (mmu_sync_feedback.py), less
        the newest updates that are still to be sent as records: `pending` counts those by unit name,
        and `described` names the units whose first such update has its reset record ahead of it."""
        histories = (unit.sync_feedback.telemetry_history(pending.get(unit.name, 0), unit.name in described)
                     for unit in self.mmu.mmu_machine.units if getattr(unit, 'sync_feedback', None) is not None)
        return [history for history in histories if history]

    @staticmethod
    def select(obj, names):
        return {name: getattr(obj, name) for name in names if hasattr(obj, name)}

    @staticmethod
    def values(*sets):
        return {spec.name: getattr(params, spec.name) for params in sets
                for spec in params._SPECS if hasattr(params, spec.name)}

    def parameter_sets(self):
        """(params, state path) for every tunable set; the set's config section names its events."""
        mmu = self.mmu
        machine = ('printer', 'mmu_machine')
        sets = [(mmu.p, machine + ('parameters',))]
        for unit in mmu.mmu_machine.units:
            unit_path = machine + ('units', unit.name)
            sets.append((unit.p, unit_path + ('parameters',)))
            sets.append((unit.selector.p, unit_path + ('parameters',)))
            sets.append((unit.toolhead_wrapper.p, unit_path + ('toolhead', 'parameters')))
        return sets

    def mmu_cutter(self):
        """The post-unload cutter, referenced to the gate homing endstop."""
        if not self.mmu.has_mmu_cutter:
            return None
        macro = self.mmu.printer.lookup_object('gcode_macro _MMU_SERVO_CUTTER_VARS', None)
        variables = macro.variables if macro else {}
        return dict(blade_pos=variables.get('blade_pos'), cut_length=variables.get('cut_length'))

    def scopes(self):
        """Config section name -> state paths holding that section's parameters."""
        scopes = {}
        for params, path in self.parameter_sets():
            if params.scope():
                scopes.setdefault(params.scope(), []).append(list(path))
        return scopes

    def static(self):
        """Tunable parameter sets."""
        state = {}
        grouped = {}
        for params, path in self.parameter_sets():
            grouped.setdefault(path, []).append(params)
        for path, sets in grouped.items():
            target = state
            for key in path[:-1]:
                target = target.setdefault(key, {})
            target[path[-1]] = self.values(*sets)
        return plain(state)

    def __call__(self):
        mmu = self.mmu
        now = mmu.reactor.monotonic()
        manager = mmu.sensor_manager
        sensors = manager.get_sensor_states(all_sensors=True)
        active = {id(sensor) for _, sensor in manager.get_sensor_states().values()}
        units = {}

        def encoder_state(encoder):
            return plain(dict(name=encoder.name, distance=encoder.get_distance(), status=encoder.get_status(now),
                parameters=self.select(encoder, ('resolution', 'desired_headroom',
                    'average_samples', 'calibration_length', 'no_movement_samples', 'flowrate_samples'))))

        for unit in mmu.mmu_machine.units:
            encoder = unit.encoder
            buffer = unit.buffer
            unit_sensors = {id(sensor) for _, sensor in
                            manager.get_sensor_states(unit=unit.unit_index).values()}
            units[unit.name] = dict(
                gates=list(unit.gate_range()), selector_type=unit.selector_type,
                has_per_gate_heaters=any(unit.filament_heaters),
                filament_always_gripped=bool(unit.filament_always_gripped),
                toolhead=dict(name=unit.toolhead_wrapper.name, display_name=unit.toolhead_wrapper.display_name),
                nfc_reader=unit.nfc_reader or None, has_bypass=bool(unit.has_bypass()),
                td1_device=unit.td1_device or None, td1_devices=plain(unit.td1_devices) or None,
                bowden_lengths=plain({str(g): unit.calibrator.get_bowden_length(g) for g in unit.gate_range()}),
                sensors=[name for name, (_, sensor) in sensors.items() if id(sensor) in unit_sensors],
                extruder=plain(dict(name=unit.extruder_wrapper.name,
                              retracted_length=unit.extruder_wrapper.retracted_length,
                              target_temperature=mmu.printer.lookup_object(unit.extruder_wrapper.name).get_heater().target_temp,
                              nozzle_diameter=getattr(mmu.printer.lookup_object(unit.extruder_wrapper.name), 'nozzle_diameter', None),
                              **unit.extruder_wrapper.get_status(now))),
                encoder=None if encoder is None else encoder_state(encoder),
                # Only with an encoder per gate: every wheel, by name
                **({'encoders': {e.name: dict(encoder_state(e), gates=[g for g in unit.gate_range() if unit.encoder_for(g) is e])
                                 for e in unit.encoders}} if len(unit.encoders) > 1 else {}),
                buffer=None if buffer is None else plain(dict(
                    name=buffer.name, **self.select(buffer, ('buffer_range', 'buffer_maxrange', 'buffer_spring_state')),
                    proportional=buffer.proportional_sensor is not None,
                    value=None if buffer.proportional_sensor is None else buffer.proportional_sensor.get_status(now)['value'])))
        for unit in mmu.mmu_machine.units:
            spooler = unit.espooler
            if spooler is None:
                continue
            operations = {}
            for gate in unit.gate_range():
                direction, power = spooler.get_operation(gate)
                output = spooler.output_power(direction, power)
                operations[str(gate)] = dict(direction=direction if output else 'stopped', output_power=output)
            units[unit.name]['espooler'] = dict(name=spooler.name, operations=operations)
        for unit in units.values():
            extruder = unit['extruder']
            extruder['filament_remaining_color'] = display_color(extruder['filament_remaining_color'])
        macro_name = mmu._macro_name(mmu.p.form_tip_macro)
        macros = {}
        names = [macro_name, macro_name + '_VARS'] + (['_MMU_SERVO_CUTTER_VARS'] if mmu.has_mmu_cutter else [])
        for name in names:
            obj = mmu.printer.lookup_object('gcode_macro ' + name, None)
            if obj is not None:
                macros[name] = {key: obj.variables[key] for key in self.MACRO_VARIABLES if key in obj.variables}
        for name, keys in self.POSITION_VARIABLES.items():
            obj = mmu.printer.lookup_object('gcode_macro ' + name, None)
            if obj is not None:
                macros.setdefault(name, {}).update({key: obj.variables[key] for key in keys if key in obj.variables})
        # Recorded as _MMU_PARK whichever macro parks: park_macro, when it replaces _MMU_PARK, holds these
        for name in ('_MMU_PARK', mmu._macro_name(mmu.p.park_macro)):
            obj = mmu.printer.lookup_object('gcode_macro ' + name, None)
            if obj is not None:
                macros.setdefault('_MMU_PARK', {}).update(
                    {key: obj.variables[key] for key in self.PARK_VARIABLES if key in obj.variables})
        travel = mmu.printer.lookup_object('toolhead').get_kinematics().get_status(now)
        drive = mmu.drive()
        colors = [display_hex(c) for c in mmu.gate_color]
        # Built from fresh lists of numbers and names; only values read from elsewhere are copied by plain()
        return dict(printer=dict(
            # Klipper's own build volume, for a recording read without the printer
            toolhead=plain(dict(axis_minimum=list(travel['axis_minimum'])[:3], axis_maximum=list(travel['axis_maximum'])[:3],
                                homed_axes=travel['homed_axes'])),
            mmu=dict(unit=mmu.mmu_unit().name, tool=mmu.tool_selected, gate=mmu.gate_selected,
                     filament_pos=mmu.filament_pos, filament_direction=mmu.filament_direction,
                     # The print under way, for a recording that begins part-way through one
                     print_state=mmu.psm.print_state,
                     print_file=getattr(mmu.print_stats, 'filename', None) or '',
                     filament_position=plain(round(drive.get_filament_position(), 2)),
                     selector=plain(mmu.selector().get_status(now)),
                     pending_spool_id=mmu.pending_spool_id, pending_spool_id_timeout=mmu.pending_spool_id_timeout,
                     pending_nfc_tag=mmu.pending_nfc_tag_status(), bypass_filament=plain(dict(mmu.bypass_filament)),
                     td1=mmu.td1.get_status()['td1'],
                     pending_td1=plain(mmu.pending_td1_status()),
                     sync_mode=drive.get_sync_mode(), gate_status=list(mmu.gate_status), gate_color=[c[:6] for c in colors],
                     gate_color_alpha=[c[6:8] for c in colors],
                     **{name: plain(getattr(mmu, name)) for name in self.GATE_FLOAT_ATTRIBUTES},
                     **{name: list(getattr(mmu, name)) for name in self.GATE_MAP_ATTRIBUTES},
                     active_sensors=[name for name, (_, sensor) in sensors.items() if id(sensor) in active],
                     sensors={name: dict(triggered=value, enabled=bool(sensor.runout_helper.sensor_enabled))
                              for name, (value, sensor) in sensors.items()},
                     drive_motors={kind: [motor.get_name() for motor in owner.get_steppers()]
                                   for kind, owner in (('gear', drive.mmu_gear_stepper), ('extruder', drive.mmu_extruder_stepper))}),
            mmu_machine=dict(num_gates=mmu.num_gates, units=units, form_tip_macro=macro_name, mmu_cutter=plain(self.mmu_cutter()),
                             purge_macro=mmu._macro_name(mmu.p.purge_macro))),
            macros=plain(macros))


# The sync controller's own records (mmu_sync_feedback.py): recorded as they are, with no state read
UNLOAD_COMMANDS = ('MMU_UNLOAD', 'MMU_EJECT')  # The toolchange commands that load nothing
SYNC_FEEDBACK_EVENTS = frozenset(('sync_feedback', 'sync_feedback_reset', 'flowguard'))


class TelemetryCapture:
    """Session baseline plus ordered deltas; unchanged state costs no wire bytes.

Create only when a consumer requests capture, after Klipper is ready, and close
when it leaves. State is read at each event, and once more when events have stopped
(SETTLE_DELAY), so a value assigned just after an event is recorded without a polling
timer. The end of a command is an event too, and the only read that includes the tunable
parameter sets. Changes that cancel before the next read are intentionally lost.
The stream folds acknowledged records into a rolling baseline, so only unacknowledged records are
kept; the limit only bounds a consumer that stops acknowledging.
"""
    def __init__(self, mmu, limit=256):
        if limit < 2:
            raise ValueError('Telemetry limit must be at least two records')
        self.telemetry = mmu.movement_telemetry
        self.state_provider = ReplayState(mmu)
        self.record_mode = lambda: 'off'  # The stream says which mode is being recorded
        self.limit = limit
        self.records = collections.deque()
        self.sequence = 0
        self.failed = False  # Set when the source detaches this capture after an error; the stream then replaces it
        self.on_recording_end = None
        # When the clock the records are stamped with read zero, as Unix time: a record's date and time
        # is this plus its timestamp. Worked out once, so that every baseline of the session says the same
        self.clock_epoch = round(time.time() - mmu.reactor.monotonic(), 3)
        # MODE=toolchange records one tool's load, print and unload (see README.md)
        self.command = None  # (toolchange_id, whether it loads) of the command begun while that mode was set
        self.recording = None  # Once begun: whether the command that began it has ended, and whether a print is on
        self.reactor = mmu.reactor
        self.open_moves = set()  # Started but not finished; state is not sampled in the middle of a move
        self.state = copy.deepcopy(self.state_provider())
        # Parameter edits are config_changed events routed by section name; a command's end reads the sets again
        self.scopes = self.state_provider.scopes()
        self.parameters = self.state_provider.static()
        self.baseline = merge(copy.deepcopy(self.state), self.parameters)
        self.baseline_sequence = 0
        self.baseline_time = mmu.reactor.monotonic()
        self.settle_timer = self.reactor.register_timer(self._settle, self.reactor.NEVER)
        self.unsubscribe = self.telemetry.subscribe(self.on_event)

    def close(self):
        if self.settle_timer is not None:
            self.reactor.unregister_timer(self.settle_timer)
            self.settle_timer = None
        self.unsubscribe()

    def _config_delta(self, source):
        value = plain(source['value'])
        return [dict(path=[*path, source['name']], value=value) for path in self.scopes.get(source['scope'], ())]

    def on_event(self, source):
        # The sync controller's records come many a minute while printing and say all there is to say:
        # no state is read for one, and nothing waits to settle after it
        if source['event'] in SYNC_FEEDBACK_EVENTS:
            self._append(source)
            return
        # Every other event, including a configuration change, commits whatever else has changed since the last one
        try:
            current, delta = self._read()
            record, edits = None, []
            if source['event'] == 'config_changed':
                edits = self._config_delta(source)
                apply_changes(self.parameters, edits)
            elif source['event'] == 'command_end':
                parameters = self.state_provider.static()
                edits = changes(self.parameters, parameters)
                self.parameters = parameters
            elif (source['event'] in ('movement_outcome', 'selector_movement_outcome')
                    and source['move_id'] not in self.open_moves):
                pass  # The move began before this capture: its end is recorded as state only
            elif source['event'] not in ('gate_map_changed', 'state_changed'):  # Only the read it prompts is recorded
                record = plain(source)
        except Exception:
            self.failed = True  # The source detaches a listener that raises
            raise
        event = source['event']
        if (delta or edits or record) and self._recording_before(event, source['timestamp']):
            delta = changes(self.state, current)  # Saying that the recording ended recorded what had changed
        self._commit(source['timestamp'], current, delta + edits, record)
        if source['event'] in ('movement_start', 'selector_movement_start'):
            self.open_moves.add(source['move_id'])
        elif source['event'] in ('movement_outcome', 'selector_movement_outcome'):
            self.open_moves.discard(source['move_id'])
        if event != 'state_changed':  # A lone read: nothing follows it that could settle late
            self.reactor.update_timer(self.settle_timer, self.reactor.NEVER if self.open_moves
                                      else self.reactor.monotonic() + SETTLE_DELAY)
        self._recording_after(event, source)

    # MODE=toolchange. Armed, it waits for a load: a command that loads, at the first thing it does with no
    # filament loaded. That is its start in MMU_LOAD, and where the unload is done in a MMU_CHANGE_TOOL that
    # began with a tool loaded. A command that does nothing (a refused one) is no load. It ends when that
    # filament is unloaded again, by whichever command, or when the print ends or a command fails, and is
    # marked in the stream at both ends so that no consumer works them out for itself.

    def _unloaded(self):
        return self.state['printer']['mmu']['filament_pos'] == FILAMENT_POS_UNLOADED

    def _recording_before(self, event, timestamp):
        """Something is about to be recorded: a recording begins, or ends, before it. True if it ended."""
        if self.record_mode() != 'toolchange' or event == 'toolchange_end' or not self._unloaded():
            return False
        ending = self.recording is not None and self.recording['loaded']
        if event != 'toolchange':
            if self.command is None or not self.command[1]:
                return False
            if self.recording is None:
                self.recording = dict(loaded=False, printing=self.state_provider.mmu.is_in_print())
                self._mark_recording('recording_start', timestamp, toolchange_id=self.command[0])
        # Unloaded, and a command is about to load: the next tool's load is not part of it. A filament
        # unloaded by something that is not one of these commands ends it at the next of them
        if ending:
            self._end_recording('unloaded', timestamp)
        return ending

    def _recording_after(self, event, source):
        if event == 'toolchange':
            # A command already running when the mode was set is not one to begin with
            mode = self.record_mode() == 'toolchange'
            self.command = (source['toolchange_id'], source.get('command') not in UNLOAD_COMMANDS) if mode else None
        elif event == 'toolchange_end' and self.command and self.command[0] == source['toolchange_id']:
            self.command = None
            if self.recording is not None:
                if source.get('status') == 'error':
                    self._end_recording('error', source['timestamp'])
                elif self._unloaded():
                    self._end_recording('unloaded', source['timestamp'])
                else:
                    self.recording['loaded'] = True
        self._recording_print(source['timestamp'])

    def _recording_print(self, timestamp):
        """A print that ends with the filament still loaded ends the recording."""
        if self.recording is not None:
            printing = self.state_provider.mmu.is_in_print()
            if self.recording['printing'] and not printing:
                self._end_recording('print_end', timestamp)
            else:
                self.recording['printing'] = printing

    def _mark_recording(self, event, timestamp, **fields):
        mmu = self.state['printer']['mmu']
        self._append(dict(event=event, timestamp=timestamp, tool=mmu['tool'], gate=mmu['gate'], **fields))

    def _end_recording(self, reason, timestamp):
        self.recording = None
        self._mark_recording('recording_end', timestamp, reason=reason)
        if self.on_recording_end:
            self.on_recording_end()  # The mode goes off, and the stream says so next

    def end_recording(self, reason):
        """End, from outside, a recording that this capture did not see begin."""
        self._end_recording(reason, self.reactor.monotonic())

    def mark_record_mode(self, mode):
        """Commit the settled state, then tell the consumers, in order, that recording changed mode."""
        if mode != 'toolchange':
            self.command = self.recording = None
        try:
            current, delta = self._read()
        except Exception:
            self.failed = True
            raise
        self._commit(self.reactor.monotonic(), current, delta, dict(event='record_mode', mode=mode,
                                                                    timestamp=self.reactor.monotonic()))

    def _read(self):
        current = self.state_provider()
        return current, changes(self.state, current)

    def _commit(self, timestamp, current, delta, record=None):
        if delta:
            self._append(dict(event='state_delta', timestamp=timestamp, changes=delta))
            self.state = current
        if record:
            self._append(record)

    def _settle(self, eventtime):
        # Events have stopped: record whatever the last one left behind
        if not self.open_moves:
            try:
                current, delta = self._read()
            except Exception:
                logging.exception('MMU telemetry settle read failed')
                self.failed = True  # A timer must not raise; the stream replaces a failed capture
            else:
                self._commit(eventtime, current, delta)
                self._recording_print(eventtime)
        return self.reactor.NEVER

    def _append(self, record):
        self.sequence += 1
        self.records.append(dict(sequence=self.sequence, **record))
        while len(self.records) > self.limit:  # A consumer has stopped acknowledging
            self.fold_through(self.records[0]['sequence'])

    def fold_through(self, sequence):
        """Fold records up to a sequence into the baseline: nothing at or before it needs replaying."""
        while self.records and self.records[0]['sequence'] <= sequence:
            expired = self.records.popleft()
            if expired['event'] == 'state_delta':
                apply_changes(self.baseline, expired['changes'])
            self.baseline_sequence = expired['sequence']
            self.baseline_time = expired['timestamp']

    def read(self, after=None, limit=None, history="start", detach=True):
        """Records after the cursor; a stale or missing cursor restarts at the baseline.
        history='current' folds everything recorded so far into that baseline instead of replaying it.
        Records are copied unless detach is False: appended records are never modified, so the
        stream, which serializes them at once, shares them. The baseline header is always a copy."""
        reset = after is None or after < self.baseline_sequence or after > self.sequence
        records = []
        if reset:
            # Only the baseline is edited in place (when old records expire), so only it is copied
            header = dict(schema='happy_hare.motion', version=1, event='session',
                          session_id=self.telemetry.session_id,
                          sequence=self.baseline_sequence, timestamp=self.baseline_time,
                          clock_epoch=self.clock_epoch,
                          checkpoint=self.baseline_sequence > 0, state=copy.deepcopy(self.baseline))
            records.append(header)
            if history == 'current':
                for record in self.records:
                    if record['event'] == 'state_delta':
                        apply_changes(header['state'], record['changes'])
                    header.update(sequence=record['sequence'], timestamp=record['timestamp'], checkpoint=True)
            # What the sync controller did up to this baseline: the records after it carry on from there
            # The updates still to be sent are left out of it. Where the reset an update runs under is
            # not among the records ahead of it (it has expired, or nothing was listening), the history
            # says it, or the update would arrive with no columns and no starting configuration
            pending, described = collections.Counter(), set()
            if history != 'current':
                for record in self.records:
                    if record['event'] == 'sync_feedback':
                        pending[record['unit']] += 1
                    elif record['event'] == 'sync_feedback_reset' and not pending[record['unit']]:
                        described.add(record['unit'])
            kept = self.state_provider.sync_feedback_history(pending, described)
            if kept:
                header['sync_feedback_history'] = kept
        if not (reset and history == 'current'):
            pending = [record for record in self.records if reset or record['sequence'] > after]
            records.extend(copy.deepcopy(pending) if detach else pending)
        more = limit is not None and len(records) > limit  # Held back by the limit: the next read follows on
        return dict(schema='happy_hare.motion', version=1, session_id=self.telemetry.session_id,
                    reset=reset, more=more, records=records[:limit] if more else records)
