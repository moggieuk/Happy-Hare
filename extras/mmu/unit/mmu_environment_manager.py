# -*- coding: utf-8 -*-
# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Manager class to implement MMU heater control and basic filament drying functionality
#
# Two setups are supported:
#  1. The more normal shared enclosure with single heater and environment sensor. In this case
#     'filament_heater' and 'environment_sensor' properties should be set. Direct heater or
#     drying lifecycle control is possible.
#  2. Where each MMU gate has a separate heater/environment sensor (e.g. EMU design). Here it
#     is possible to specify which gates to dry. The list of heaters and environment sensors
#     should be set with the 'filament_heaters' and 'environment_sensors' properties.
#     Further, in this mode a basic "power management" is implemented which limits the number
#     of simultaneous heaters to that defined by the 'max_concurrent_heaters' property.
#     Individual control of per-gate heaters and lifecycle is possible by specifying gates of
#     interest.
#
# Venting: every 'heater_vent_interval' minutes while drying the vent is opened for
# 'heater_vent_duration' seconds. Opening moves the unit's vent servo(s) ('vent_servo' or per-gate
# 'vent_servos', only the heated gates' servos with per-gate heaters), optionally forces the managed
# fan(s) on ('heater_vent_run_fan', restoring their mode on close) and calls 'heater_vent_macro' (if
# set) with UNIT=<unit> OPEN=1, plus GATES=<heated gates> with per-gate heaters. Closing does the
# reverse with OPEN=0. Vent servos are also closed at startup and when drying stops.
#
# Pause: with 'heater_pause_temp' set (0 or above) the drying heater(s) are turned off (0) or lowered
# to that temperature while the print is paused, and the drying temperature is restored on resume.
# The drying timer keeps running. -1 (default) keeps drying through a pause.
#
# Rotation of empty gates (ROTATE=1): needs an eSpooler or a gear that turns the spool. IMPORTANT:
# the filament must be removed from the MMU inlet and its end fastened to the spool. A shared heater
# rotates every empty gate being dried; with per-gate heaters the GATES parameter names them.
# Loaded gates don't need this: see ROTATE=2 below.
#
# Rotation of loaded gates (ROTATE=2): needs a type-B MMU (VirtualSelector) with a calibrated
# bowden whose gear always grips the filament ('filament_always_gripped: 1', as on most type-B
# designs). While the toolhead is empty and no print is running, the loaded gates being dried are
# rotated one at a time. A gate is loaded part way into the bowden ('heater_rotate_distance' at a
# time, every 'heater_rotate_interval' minutes), which pulls its spool round, until it has been fed
# half the bowden length. It is then unloaded back to its gate with a normal unload (the eSpooler or
# the gear rewinds the spool) and the next loaded gate starts, looping until the cycle ends. Empty
# gates are still rotated as for ROTATE=1 if the unit can turn an empty spool, though a gear-turned
# empty spool waits while a loaded gate is in the bowden, since turning it selects its gate. When
# the cycle ends the gate being fed is unloaded and the gate selected before is selected again. A
# print start stops the rotation of loaded gates for the rest of the cycle, and so does a tool change
# or unload while a gate is in the bowden. The gate being fed is unloaded first. A gate of unknown
# status is tried like a loaded one. Each step runs as a command, so it waits for any command running
# now. Before a gate is picked up the live switches must show the shared path clear, and the pickup is
# MMU_CHECK_GATE's: only a lane shown to be empty is marked empty and skipped. Any other failure (a jam,
# say) leaves the gate and filament position unknown and stops the rotation of loaded gates, though
# drying carries on.
#
# Implements printer variables:
#   drying_state   [{string} : list indexed by gate with values:
#                                DRYING_STATE_ACTIVE    'active'    actively drying
#                                DRYING_STATE_QUEUED    'queued'    waiting to start
#                                DRYING_STATE_COMPLETE  'complete'  completed drying
#                                DRYING_STATE_CANCELLED 'cancelled' cycle was canceled prematurely
#                                DRYING_STATUS_NONE     ''          not part of the current cycle
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#

import logging

# Happy Hare imports
from ..mmu_constants    import *
from ..mmu_utils        import MmuError, MmuGateHomingMiss
from .mmu_fan_manager   import FAN_ON

VENT_SERVO_LEAD_TIME = 0.100 # Seconds ahead of the mcu clock to schedule a vent servo move

ENV_CHECK_INTERVAL = 30 # How often to check heater and environment sensors (seconds)

# Experimental gear driven spool rotation while printing (heater_rotate_in_print)
ROTATE_SEGMENT_TIME  = 0.3   # Max seconds of motion queued per move so a step flush never waits long
ROTATE_SEGMENT_LEAD  = 0.2   # Queue the next move this long before the previous one ends
ROTATE_DISABLE_DELAY = 0.5   # Wait after the last move before turning the gear off again

# Environment sensor chips with humidity
ENV_SENSOR_CHIPS = ["bme280", "htu21d", "sht3x", "lm75", "aht10"]

# MMU_HEATER ROTATE= modes
ROTATE_EMPTY  = 1 # Rotate empty gates (filament end fastened to the spool)
ROTATE_LOADED = 2 # Also rotate loaded gates by feeding them part way into the bowden (type-B, gripping gear)

DRY_ROTATE_GCODE = "__MMU_DRY_ROTATE"


class MmuEnvironmentManager:

    def __init__(self, config, mmu_unit, params):
        self.config = config
        self.mmu_unit = mmu_unit                # This physical MMU unit
        self.mmu_machine = mmu_unit.mmu_machine # Entire Logical combined MMU
        self.p = params                         # mmu_unit_parameters
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()

        # Listen of important mmu events
        self.printer.register_event_handler("mmu:enabled", self._handle_mmu_enabled)
        self.printer.register_event_handler("mmu:disabled", self._handle_mmu_disabled)
        self.printer.register_event_handler("mmu:espooler_burst_done", self._handle_espooler_burst_done)
        self.printer.register_event_handler("mmu:printing", self._handle_printing)

        self._periodic_timer = self.reactor.register_timer(self._check_mmu_environment)

        # Gear rotation while printing lives outside reinit() so a running move is always finished off
        self._bg_rotate_timer = self.reactor.register_timer(self._bg_rotate_event)
        self._bg_rotate_gates = []  # Gates still to rotate
        self._bg_rotate_cur = None  # Gate being rotated: dict(gate, stepper, remaining, end_time)

        # Vent state lives outside reinit() so a parameter change can't forget an open vent
        self._vent_close_timer = self.reactor.register_timer(self._vent_close_event)
        self._vent_is_open = False
        self._vent_gates = []        # Gates whose servos were opened (all gates if not per-gate)
        self._vent_fan_restore = []  # (gate or None, mode) pairs to restore when the vent closes

        self.reinit()

        # Register event handlers
        self.printer.register_event_handler('klippy:connect', self._handle_connect)
        self.printer.register_event_handler('klippy:ready', self._handle_ready)


    def reinit(self):
        self._drying_temp = None      # Requested drying temperature
        self._drying_temp_cap = None  # Lowest max temp of filament held in a shared enclosure
        self._drying_cap_reason = None
        self._drying_humidity_target = None
        self._drying_start_time = self._drying_end_time = None
        self._drying_gates = []
        self._drying_vent_interval = None
        self._pause_heat = None       # heater_pause_temp the drying heat is held to while paused, None if not
        self._pause_heat_gates = {}   # Same but per heater as last applied (gate, None for a shared heater)

        # Per-gate drying state (multi-heater mode)
        # gate -> dict(state, start_time, end_time, temp, humidity_target, done_reason, last_temp, last_humidity)
        self._gate_drying = {}    # Contains details required for managing drying for scheduled gates

        # Drying state indexed by local gate
        self._drying_state = [DRYING_STATE_NONE] * self.mmu_unit.num_gates

        self._drying_queue = []   # Queued gates awaiting heater capacity (FIFO)
        self._vent_timer = None

        # Optional auto spool rotation (eSpooler)
        self._rotate_timer = None
        self._rotate_enabled = False
        self._rotate_print_warned = False
        self.spools_to_rotate = [] # Queue of spools that we are rotating (one at a time)

        # Rotation of loaded gates, each in turn fed part way into the bowden (ROTATE=2)
        self._rotate_loaded = False
        self._walk_gate = None          # Gate fed into the bowden now, None if none
        self._walk_fed = 0.             # How far that gate has been fed (mm)
        self._walk_last_gate = None     # Gate fed last, so the next one starts after it
        self._walk_restore = None       # (tool, gate) selected before the first gate was fed
        self._walk_step_queued = False  # A rotation step is waiting to run
        self._walk_stopped = None       # Why rotation of loaded gates stopped early, None if it didn't
        self.rotation_cycle = 0         # Reject commands still waiting on the previous cycle
        self._walk_idle_noted = False   # Said this cycle that no loaded gate can be rotated


    def _handle_connect(self):
        self.mmu = self.mmu_machine.mmu_controller


    def _handle_ready(self):
        # Close vent servos in case Klipper restarted while a vent was open
        if self.mmu_unit.has_vent_servo():
            self.reactor.register_callback(
                lambda eventtime: self._move_vent_servos(self._vent_servo_names(), self.p.heater_vent_close_angle))


    #
    # Mmu Heater manager public access...
    #


    def prepare_drying_cycle(self, gates, timer=None, temp=None, humidity=None,
                             vent_interval=None, rotate=False, rotate_interval=None):
        """
        Configure manager state for a new drying cycle.

        Returns:
          per_gate_plan, warnings, info
        """
        warnings = []
        info = []

        if self.is_drying():
            raise MmuError("MMU already in filament drying cycle. Stop current cycle first")

        # A gate the last cycle fed into the bowden whose queued unload hasn't run yet
        self.finish_loaded_rotation()

        per_gate_plan = self._get_drying_plan(gates)

        if timer is not None and self.has_per_gate_heaters():
            for gate in gates:
                per_gate_plan[gate]['timer'] = timer

        if temp is not None:
            for gate in gates:
                rec_temp = per_gate_plan[gate]['temp']
                material = per_gate_plan[gate]['material']
                if temp > rec_temp:
                    if material:
                        warnings.append(
                            "Warning: Gate %d drying temperature %.1f°C is greater than that recommended for %s (%.1f°C)"
                            % (gate, temp, material, rec_temp)
                        )
                    else:
                        warnings.append(
                            "Warning: Gate %d has unknown filament type. Cannot validate temperature %.1f°C"
                            % (gate, temp)
                        )
                per_gate_plan[gate]['temp'] = temp

        else:
            # Seed from the gates themselves, not from the defaults: seeding
            # `lowest` with heater_default_dry_temp caps the result at that
            # default, so a per-gate recommendation above it (e.g. 60C for PETG
            # with a 45C default) could never be reached. Same for `longest`.
            gate_temps = [per_gate_plan[gate]['temp'] for gate in gates]
            gate_timers = [per_gate_plan[gate]['timer'] for gate in gates]

            lowest = min(gate_temps) if gate_temps else self.mmu_unit.p.heater_default_dry_temp
            longest = max(gate_timers) if gate_timers else self.mmu_unit.p.heater_default_dry_time

            if not self.has_per_gate_heaters():
                temp = lowest
                if timer is None:
                    timer = longest
                    info_word = "longest"
                else:
                    info_word = "specified"

                info.append(
                    "Defaulting to lowest drying temperature of %.1f°C for %s drying time given filaments types currently in MMU"
                    % (temp, info_word)
                )

        if humidity is not None:
            no_humidity = []
            for gate in (gates if self.has_per_gate_heaters() else [None]):
                sensor = self._environment_sensor(gate)
                if sensor and sensor not in no_humidity and self._get_environment_status(gate)[1] is None:
                    no_humidity.append(sensor)
            for sensor in no_humidity:
                warnings.append(
                    "Warning: %s reports no humidity reading, so drying runs for its full time and the %.1f%% humidity goal is ignored"
                    % (sensor, humidity)
                )

        self._drying_time = timer or self.mmu_unit.p.heater_default_dry_time
        self._drying_temp = temp or self.mmu_unit.p.heater_default_dry_temp
        self._drying_temp_cap = None
        if self._lower_drying_cap():
            info.append(self._drying_cap_message())
        self._drying_humidity_target = humidity
        self._drying_start_time = self.reactor.monotonic()
        self._drying_end_time = self._drying_start_time + self._drying_time * 60
        self._drying_gates = list(gates)
        self._drying_vent_interval = vent_interval
        self._drying_rotate_interval = rotate_interval or self.mmu_unit.p.heater_rotate_interval

        self.spools_to_rotate = []
        self._rotate_enabled = bool(rotate)
        self.rotation_cycle += 1
        self._walk_step_queued = False
        self._rotate_loaded = rotate == ROTATE_LOADED
        self._walk_last_gate = None
        self._walk_stopped = None
        self._walk_idle_noted = False
        self._rotate_print_warned = False
        self._rotate_timer = self._drying_rotate_interval * 60.0 if self._rotate_enabled else None

        return per_gate_plan, warnings, info


    def start_drying_cycle(self, gates, timer=None, temp=None, humidity=None,
                           vent_interval=None, rotate=False, rotate_interval=None):
        per_gate_plan, warnings, info = self.prepare_drying_cycle(
            gates, timer=timer, temp=temp, humidity=humidity,
            vent_interval=vent_interval, rotate=rotate,
            rotate_interval=rotate_interval,
        )
        self._start_drying_cycle(per_gate_plan)
        return warnings, info


    def stop_or_cancel(self, gates=None):
        """
        Stop heater/drying. In per-gate mode with gates, cancels only those gates.
        Returns a short result string for the command to log.
        """
        if self.has_per_gate_heaters():
            gates = list(gates or self.mmu_unit.gate_range())

            if self.is_drying():
                cancelled = self._cancel_gates(gates, reason="cancelled")

                if self._all_selected_gates_done():
                    self._stop_drying_cycle(
                        "Drying cycle stopped (all selected gates cancelled)",
                        reset_state=True,
                    )
                elif self._walk_gate_finished():
                    self._queue_loaded_rotation()

                if cancelled:
                    return "Cancelled drying for gates: %s" % ",".join(map(str, gates))
                return "No matching active/queued gates to cancel"

            for gate in gates:
                self._heater_off(gate=gate)
            return "Selected gate heaters turned off"

        if self.is_drying():
            self._stop_drying_cycle(reset_state=True)
            return "Cancelled drying cycle"

        self._heater_off()
        return "Heater turned off"


    def _all_selected_gates_done(self):
        for gate in self._drying_gates:
            gd = self._gate_drying.get(gate)
            if not gd or gd.get('state') not in [DRYING_STATE_COMPLETE, DRYING_STATE_CANCELLED]:
                return False
        return True


    def has_per_gate_heaters(self):
        """
        Returns whether this MMU configuration has a separate heater for each gate
        and corresponding environment sensor per gate.
        """
        return bool(self.mmu_unit.filament_heaters and self.mmu_unit.environment_sensors)


    def get_heater_snapshot(self):
        """
        Return current heater status for command/status reporting.
        """
        if self.has_per_gate_heaters():
            heaters_on = []
            heaters_off = []

            for gate in self.mmu_unit.gate_range():
                cur_temp, cur_target = self._get_heater_status(gate)
                if cur_target is None:
                    continue

                if cur_target != 0:
                    heaters_on.append({
                        'gate': gate,
                        'temperature': cur_temp,
                        'target': cur_target,
                    })
                else:
                    heaters_off.append(gate)

            return {
                'per_gate': True,
                'heaters_on': heaters_on,
                'heaters_off': heaters_off,
            }

        cur_temp, cur_target = self._get_heater_status()
        return {
            'per_gate': False,
            'temperature': cur_temp,
            'target': cur_target,
        }


    def get_drying_snapshot(self):
        """
        Return current drying status for command/status reporting.
        """
        now = self.reactor.monotonic()

        snapshot = {
            'is_drying': self.is_drying(),
            'per_gate': self.has_per_gate_heaters(),
            'gates': list(self._drying_gates),
            'time': self._drying_time,
            'temp': self._drying_target(),
            'temp_cap': self._drying_temp_cap,
            'pause_temp': self._pause_heat,
            'humidity_target': self._drying_humidity_target,
            'remaining': max(0, self._drying_end_time - now) if self._drying_end_time is not None else None,
            'vent_timer': self._vent_timer,
            'vent_interval': self._drying_vent_interval,
            'rotate_enabled': self._rotate_enabled,
            'rotate_timer': self._rotate_timer,
            'rotate_interval': self._drying_rotate_interval,
            'rotate_loaded': self._rotate_loaded,
            'rotate_gate': self._walk_gate,
            'rotate_fed': self._walk_fed,
            'rotate_length': self._walk_length(self._walk_gate) if self._walk_gate is not None else None,
            'rotate_stopped': self._walk_stopped,
        }

        if self.has_per_gate_heaters():
            gate_drying = []
            for gate in self._drying_gates:
                gd = self._gate_drying.get(gate, {})
                item = dict(gd)
                item['gate'] = gate

                end_time = gd.get('end_time')
                if end_time is not None and gd.get('state') == DRYING_STATE_ACTIVE:
                    item['remaining'] = max(0, end_time - now)
                else:
                    item['remaining'] = None

                gate_drying.append(item)

            snapshot['gate_drying'] = gate_drying

        else:
            cur_temp, cur_humidity = self._get_environment_status()
            heater_temp, heater_target = self._get_heater_status()

            snapshot['environment_temp'] = cur_temp
            snapshot['environment_humidity'] = cur_humidity
            snapshot['heater_temp'] = heater_temp
            snapshot['heater_target'] = heater_target

        return snapshot


    def set_heater_target(self, temp, gates=None):
        """
        Raw heater control. Updates drying state if selected gates are part of
        an active drying cycle.
        """
        if not self.has_per_gate_heaters():
            if self.is_drying():
                self._drying_temp = temp
                self._lower_drying_cap()
                if self._drying_target() < temp:
                    self.mmu.log_info(self._drying_cap_message())
                self._drying_heat(self._drying_target())
                return
            self._heater_on(temp)
            return

        gates = list(gates or [])

        if len(gates) > self.mmu_unit.max_concurrent_heaters:
            raise MmuError("Exceeded max concurrent heaters")

        for gate in gates:
            gd = self._gate_drying.get(gate)

            if self.is_drying() and gd is not None:
                gd['temp'] = temp
                if gd.get('state') == DRYING_STATE_QUEUED:
                    continue
                # Only a gate still drying follows the pause, a finished one is raw control as before
                if gd.get('state') == DRYING_STATE_ACTIVE:
                    self._drying_heat(temp, gate=gate)
                    continue

            self._heater_on(temp, gate=gate)


    def is_drying(self):
        """
        Returns whether the MMU heater is currently in drying cycle
        """
        return any(s in [DRYING_STATE_ACTIVE, DRYING_STATE_QUEUED]
           for s in self._drying_state)


    def has_heater(self):
        if self.has_per_gate_heaters():
            return any(self.mmu_unit.filament_heaters) # At least one heater configured
        return self.mmu_unit.filament_heater != ''


    def has_env_sensor(self):
        if self.has_per_gate_heaters():
            return any(self.mmu_unit.environment_sensors)
        return self.mmu_unit.environment_sensor != ''


    def _get_active_gates(self):
        """
        Return list of active gates from per-gate drying states
        """
        return [self.mmu_unit.logical_gate(i) for i, s in enumerate(self._drying_state) if s == DRYING_STATE_ACTIVE]


    def get_status(self, eventtime=None):
        """
        Structured status for client consumption.
        We don't duplicate temperature or humidity data here but expect the client to read configuration
        and look up appropriate heater and environment sensor objects directly
        """
        # Times are reactor monotonic, the clock of the 'eventtime' clients get with each status:
        # remaining = end_time - eventtime. They only change when the cycle itself changes (the
        # temperature is changed or capped, or a queued gate starts) so reading status does not
        # push an update. With a heater per gate the cycle spans the gates: 'temp' and 'time' are
        # the highest of them, 'start_time' the earliest start and 'end_time' the latest end of the gates still drying, which
        # is None while a queued gate has not started because its end is not yet known.
        drying = None
        if self.is_drying():
            if self.has_per_gate_heaters():
                gds = list(self._gate_drying.values())
                starts = [gd['start_time'] for gd in gds if gd.get('start_time') is not None]
                ends = [gd['end_time'] for gd in gds
                        if gd.get('state') == DRYING_STATE_ACTIVE and gd.get('end_time') is not None]
                queued = any(gd.get('state') == DRYING_STATE_QUEUED for gd in gds)
                drying = {
                    'temp': max((gd['temp'] for gd in gds), default=None),
                    'time': max((gd['timer'] for gd in gds), default=None),
                    'humidity_target': self._drying_humidity_target,
                    'start_time': min(starts, default=None),
                    'end_time': None if queued or not ends else max(ends),
                }
            else:
                drying = {
                    'temp': self._drying_target(),
                    'time': self._drying_time,
                    'humidity_target': self._drying_humidity_target,
                    'start_time': self._drying_start_time,
                    'end_time': self._drying_end_time,
                }
            drying['rotate'] = self._rotate_enabled
            drying['rotate_loaded'] = self._rotate_loaded
            drying['rotate_gate'] = self._walk_gate # Loaded gate fed into the bowden now, else None
        return {
            'drying_state': self._drying_state,
            'drying': drying,
        }


    #
    # Internal implementation --------------------------------------------------
    #

    def _handle_mmu_disabled(self):
        """
        Event indicating that the MMU unit was disabled
        """
        self._stop_drying_cycle(reset_state=True)
        self._heater_off()
        self.spools_to_rotate = []


    def _handle_mmu_enabled(self):
        """
        Event indicating that the MMU unit was enabled
        """
        self.reactor.update_timer(self._periodic_timer, self.reactor.NEVER)
        self.reinit()


    # Both of these run from the environment timer. A gate this unit doesn't own has no slot here,
    # and a negative index would quietly read or overwrite the last gate's state instead

    def _local_slot(self, gate):
        # -1 for a gate this unit doesn't own, so the callers' existing bounds checks reject it
        return self.mmu_unit.local_gate(gate) if self.mmu_unit.owns_gate(gate) else -1


    def _state_get(self, gate):
        """
        Get drying state for a global (logical) gate.
        """
        if not self.mmu_unit.owns_gate(gate):
            return DRYING_STATE_NONE
        return self._drying_state[self.mmu_unit.local_gate(gate)]


    def _state_set(self, gate, state):
        """
        Set drying state for a global (logical) gate.
        """
        if not self.mmu_unit.owns_gate(gate):
            return
        self._drying_state[self.mmu_unit.local_gate(gate)] = state


    def _check_mmu_environment(self, eventtime):
        """
        Reactor callback to periodically check drying status and to rationalize state
        """
        if not self.is_drying():
            return self.reactor.NEVER

        now = self.reactor.monotonic()

        # Per-gate drying mode
        if self.has_per_gate_heaters():
            # Update active gates: check completion / humidity threshold
            completed_any = False
            for gate in list(self._get_active_gates()):
                gd = self._gate_drying.get(gate)
                if not gd or gd.get('state') != DRYING_STATE_ACTIVE:
                    continue

                # Read environment sensor
                cur_temp, cur_humidity = self._get_environment_status(gate=gate)
                gd['last_temp'] = cur_temp
                gd['last_humidity'] = cur_humidity

                # Cycle complete (per gate)
                if gd.get('end_time') is not None and (gd['end_time'] - now) <= 0:
                    self._heater_off(gate=gate)
                    gd['state'] = DRYING_STATE_COMPLETE
                    gd['done_reason'] = 'timer complete'
                    completed_any = True
                    try:
                        self._state_set(gate, DRYING_STATE_COMPLETE)
                    except Exception:
                        pass
                    continue

                # Humidity goal reached (per gate)
                if cur_humidity is not None and cur_humidity <= self._drying_humidity_target:
                    self._heater_off(gate=gate)
                    gd['state'] = DRYING_STATE_COMPLETE
                    gd['done_reason'] = 'humidity goal reached'
                    completed_any = True
                    try:
                        self._state_set(gate, DRYING_STATE_COMPLETE)
                    except Exception:
                        pass
                    continue

            # If any heater slots freed, start next queued gates
            if completed_any:
                self._start_next_queued_gates(now)

            # If all gates done, stop overall drying cycle
            all_done = True
            for gate in self._drying_gates:
                gd = self._gate_drying.get(gate)
                if not gd or gd.get('state') not in [DRYING_STATE_COMPLETE, DRYING_STATE_CANCELLED]:
                    all_done = False
                    break
            if all_done:
                self._stop_drying_cycle("Drying cycle complete (all gates)", reset_state=False)
                return self.reactor.NEVER

        else: # Single heater mode

            # Cycle complete?
            if (self._drying_end_time - now) <= 0:
                cur_temp, cur_humidity = self._get_environment_status()
                for gate in self.mmu_unit.gate_range():
                    try:
                        if self._state_get(gate) == DRYING_STATE_ACTIVE:
                            self._state_set(gate, DRYING_STATE_COMPLETE)
                    except Exception:
                        pass

                if cur_humidity is not None:
                    msg = "Drying cycle complete. Final humidity: %.1f%%" % cur_humidity
                else:
                    msg = "Drying cycle complete. Final humidity: unknown"
                self._stop_drying_cycle(msg, reset_state=False)

                return self.reactor.NEVER

            # Humidity goal reached?
            cur_temp, cur_humidity = self._get_environment_status()
            if cur_humidity is not None and cur_humidity <= self._drying_humidity_target:
                for gate in self.mmu_unit.gate_range():
                    try:
                        if self._state_get(gate) == DRYING_STATE_ACTIVE:
                            self._state_set(gate, DRYING_STATE_COMPLETE)
                    except Exception:
                        pass
                self._stop_drying_cycle("Drying cycle terminated because humidity goal %.1f%% reached" % self._drying_humidity_target, reset_state=False)
                return self.reactor.NEVER

            # Filament may have been loaded since the last check
            if self._lower_drying_cap():
                self.mmu.log_info(self._drying_cap_message())
                self._drying_heat(self._drying_target())

        # Lower or restore the drying heat if the print was paused or resumed. After the completion
        # checks so a cycle ending on this check is not briefly heated again
        self._check_pause_heat()

        # Run periodic venting
        if self._vent_timer is not None:
            self._vent_timer -= ENV_CHECK_INTERVAL

            if self._vent_timer < 0:
                self._vent_open()

                # Reset countdown regardless (prevents hammering if the macro is undefined or failing)
                self._vent_timer = self._drying_vent_interval * 60.0 if self._drying_vent_interval else None

        # Run periodic spool rotation (eSpooler)
        if self._rotate_timer is not None and self._rotate_enabled:
            self._rotate_timer -= ENV_CHECK_INTERVAL

            if self._rotate_timer < 0:
                # Gear-driven empty spools share the selector with loaded gates. Decide which
                # are empty inside the queued command, after any pending preload has finished.
                if self.can_rotate_empty_spools() and not (self._rotate_loaded and self.mmu_unit.gear_rotates_spool):
                    self._rotate_empty_spools()

                # Loaded gates are moved by a queued command so the move never cuts into another
                if self._rotate_loaded:
                    self._queue_loaded_rotation()

                self._rotate_timer = self._drying_rotate_interval * 60.0 # To seconds

        # Park a finished gate promptly even if the next rotation is minutes away.
        if self._walk_gate_finished():
            self._queue_loaded_rotation()

        # Reschedule
        return eventtime + ENV_CHECK_INTERVAL


    def _start_drying_cycle(self, per_gate_plan=None):
        if self.is_drying():
            return

        self.mmu.log_debug("MmuEnvironmentManager: Filament drying started")

        # Reset state at the beginning of a new cycle
        self._drying_state = [DRYING_STATE_NONE] * self.mmu_unit.num_gates

        # Vent timer countdown (seconds). 0/None disables venting.
        if self._drying_vent_interval:
            self._vent_timer = self._drying_vent_interval * 60.0 # To seconds
        else:
            self._vent_timer = None

        # Turn on heater or heaters depending on mode
        self._pause_heat = None
        self._pause_heat_gates = {}
        if not self.has_per_gate_heaters():
            # Single heater mode
            for gate in self.mmu_unit.gate_range():
                try:
                    self._state_set(gate, DRYING_STATE_ACTIVE)
                except Exception:
                    pass
            self._drying_heat(self._drying_target())

        else:
            # Multi heater mode: Initialize per-gate state and start as many as possible
            self._gate_drying = {}
            self._drying_queue = []
            self._drying_state = [DRYING_STATE_NONE] * self.mmu_unit.num_gates

            if per_gate_plan is None:
                per_gate_plan = self._get_drying_plan(self._drying_gates)

            # Queue all selected gates; we'll start up to max_concurrent_heaters
            for gate in self._drying_gates:
                plan = per_gate_plan.get(gate, {})
                gtemp = plan.get('temp', self.mmu_unit.p.heater_default_dry_temp)
                gtime = plan.get('timer', self.mmu_unit.p.heater_default_dry_time)
                material = plan.get('material', "unknown")

                self._gate_drying[gate] = {
                    'state': DRYING_STATE_QUEUED,
                    'start_time': None,
                    'end_time': None,
                    'material': material,
                    'temp': gtemp,
                    'timer': gtime,
                    'humidity_target': self._drying_humidity_target,
                    'done_reason': None,
                    'last_temp': None,
                    'last_humidity': None,
                }
                self._drying_queue.append(gate)
                try:
                    self._state_set(gate, DRYING_STATE_QUEUED)
                except Exception:
                    pass

            # Turn heater on if possible else queue
            self._start_next_queued_gates(self.reactor.monotonic())

        # Enable
        self.reactor.update_timer(self._periodic_timer, self.reactor.NOW)


    def _start_next_queued_gates(self, now):
        """
        Start queued gates up to max concurrent heaters.
        In this setup ensure the maximum drying time is applied per gate
        meaning the total drying time for all gates might be longer.
        """
        max_h = self.mmu_unit.max_concurrent_heaters
        if max_h <= 0:
            max_h = 1

        while len(self._get_active_gates()) < max_h and self._drying_queue:
            gate = self._drying_queue.pop(0)
            gd = self._gate_drying.get(gate)
            if not gd or gd.get('state') != DRYING_STATE_QUEUED:
                continue

            # Use per-gate time (from material) else user forced timer or default time
            per_gate_minutes = gd.get('timer', None)
            if per_gate_minutes is None:
                per_gate_minutes = int(self._drying_time)

            gd['start_time'] = now
            gd['end_time'] = now + (int(per_gate_minutes) * 60)
            gd['state'] = DRYING_STATE_ACTIVE
            gd['done_reason'] = None

            try:
                self._state_set(gate, DRYING_STATE_ACTIVE)
            except Exception:
                pass

            # Read environment sensor
            cur_temp, cur_humidity = self._get_environment_status(gate=gate)
            gd['last_temp'] = cur_temp
            gd['last_humidity'] = cur_humidity

            self._drying_heat(gd.get('temp'), gate=gate)


    def _pause_temp(self):
        """
        Drying heater target while the print is paused (heater_pause_temp), else None to keep drying
        """
        pause_temp = self.mmu_unit.p.heater_pause_temp
        if pause_temp < 0 or not self.mmu.is_paused():
            return None
        return pause_temp


    def _drying_heat(self, temp, gate=None):
        """
        Set a drying heater, turned off or lowered while the print is paused
        """
        pause_temp = self._pause_temp()
        self._note_pause_heat(pause_temp)
        self._pause_heat_gates[gate] = pause_temp
        if pause_temp is not None and temp is not None:
            if pause_temp == 0:
                self._heater_off(gate=gate)
                return
            temp = min(temp, pause_temp)
        self._heater_on(temp, gate=gate)


    def _note_pause_heat(self, pause_temp):
        """
        Record the pause temperature the drying heat is held to (None if not held) and log a change
        """
        if pause_temp == self._pause_heat:
            return
        self._pause_heat = pause_temp
        if pause_temp == 0:
            self.mmu.log_info("Print paused: drying heater turned off until resume")
        elif pause_temp is not None:
            self.mmu.log_info("Print paused: drying heater limited to %.1f°C until resume" % pause_temp)
        elif self.mmu.is_paused():
            self.mmu.log_info("heater_pause_temp disabled: drying heater restored")
        else:
            self.mmu.log_info("Print resumed: drying heater restored")


    def _check_pause_heat(self):
        """
        Lower or turn off the drying heat when the print pauses and restore it on resume
        """
        pause_temp = self._pause_temp()
        self._note_pause_heat(pause_temp)
        # Each heater is checked on its own as a command may already have set some of them
        if self.has_per_gate_heaters():
            for gate in list(self._get_active_gates()):
                gd = self._gate_drying.get(gate)
                if gd and self._pause_heat_gates.get(gate) != pause_temp:
                    self._drying_heat(gd.get('temp'), gate=gate)
        elif self._pause_heat_gates.get(None) != pause_temp:
            self._drying_heat(self._drying_target())


    def _drying_target(self):
        """
        Effective drying temperature: the requested one, never above the enclosure cap
        """
        if self._drying_temp is None or self._drying_temp_cap is None:
            return self._drying_temp
        return min(self._drying_temp, self._drying_temp_cap)


    def _enclosure_cap(self):
        """
        A shared heater warms every spool in the enclosure, not just those selected for drying.
        Returns (max_temp, gate, material) of the most temperature sensitive filament held in a gate
        """
        cap = None
        for gate in self.mmu_unit.gate_range():
            if self.mmu.gate_status[gate] == GATE_EMPTY:
                continue
            material, temp, _ = self._material_drying_data(gate)
            if cap is None or temp < cap[0]:
                cap = (temp, gate, material)
        return cap


    def _lower_drying_cap(self):
        """
        Single heater: lower the cap for filament now held in the enclosure. It is never raised again
        during the cycle. Returns True if the effective drying temperature dropped
        """
        if self.has_per_gate_heaters():
            return False
        cap = self._enclosure_cap()
        if cap is None or (self._drying_temp_cap is not None and cap[0] >= self._drying_temp_cap):
            return False
        before = self._drying_target()
        temp, gate, material = cap
        self._drying_temp_cap = temp
        self._drying_cap_reason = "the maximum for %s in gate %d sharing the heater" % (material or "unknown filament", gate)
        return self._drying_target() < before


    def _drying_cap_message(self):
        return "Drying temperature limited to %.1f°C, %s" % (self._drying_temp_cap, self._drying_cap_reason)


    def _stop_drying_cycle(self, msg="Filament drying stopped", reset_state=True):
        if self.is_drying() or self._drying_end_time is not None:
            self.mmu.log_info(msg)
            self._vent_close()
            self.reactor.update_timer(self._periodic_timer, self.reactor.NEVER)

            # Turn off all heaters in either mode
            if self.has_per_gate_heaters():
                for gate in list(self._get_active_gates()):
                    self._heater_off(gate=gate)
                # Best effort: also turn off any configured heaters for selected gates
                for gate in self._drying_gates:
                    self._heater_off(gate=gate)
            else:
                self._heater_off()

            self._drying_queue = []

            if reset_state:
                self._drying_gates = []
                self._gate_drying = {}
                self._drying_state = [DRYING_STATE_NONE] * self.mmu_unit.num_gates

            # Stop rotation (a gear move in flight finishes, then its gear is turned off)
            self._rotate_timer = None
            self._rotate_enabled = False
            self.spools_to_rotate = []
            self._bg_rotate_gates = []

            # Unload a loaded gate fed into the bowden and restore the selection. Queued, as this
            # may be running from the environment timer rather than a command
            self._rotate_loaded = False
            if self._walk_gate is not None or self._walk_restore is not None:
                self._queue_loaded_rotation(finish=True)


    #
    # Venting
    #

    def _vent_target_gates(self):
        # The heated gates with per-gate heaters, otherwise the whole unit
        if self.has_per_gate_heaters():
            return list(self._get_active_gates())
        return self.mmu_unit.gate_range()


    def _vent_servo_names(self, gates=None):
        if self.mmu_unit.vent_servo:
            return [self.mmu_unit.vent_servo]
        names = []
        for gate in (self.mmu_unit.gate_range() if gates is None else gates):
            if self.mmu_unit.owns_gate(gate) and self.mmu_unit.vent_servos:
                name = self.mmu_unit.vent_servos[self.mmu_unit.local_gate(gate)]
                if name:
                    names.append(name)
        return names


    def _move_vent_servos(self, names, angle):
        # Scheduled from the mcu clock so the move doesn't wait behind queued toolhead moves
        duration = self.p.heater_vent_servo_duration or None # 0 keeps the servo driven
        for name in names:
            servo = self.printer.lookup_object(name, None)
            if servo is None:
                continue
            print_time = servo.get_mcu().estimated_print_time(self.reactor.monotonic()) + VENT_SERVO_LEAD_TIME
            servo.set_position(angle=angle, duration=duration, print_time=print_time)


    def _vent_fans_on(self, gates):
        fan_manager = self.mmu_unit.fan_manager
        if not fan_manager.has_fans():
            return []
        modes = fan_manager.get_status()['modes']
        restore = []
        if not fan_manager.has_per_gate_fans():
            if modes and modes[0] is not None:
                restore.append((None, modes[0]))
                fan_manager.set_mode(FAN_ON)
        else:
            for gate in gates:
                mode = modes[self.mmu_unit.local_gate(gate)] if self.mmu_unit.owns_gate(gate) else None
                if mode is not None:
                    restore.append((gate, mode))
                    fan_manager.set_mode(FAN_ON, [gate])
        return restore


    def _vent_macro(self, open_vent, gates):
        macro = self.p.heater_vent_macro
        if not macro:
            return
        cmd = "%s UNIT=%s OPEN=%d" % (macro, self.mmu_unit.name, 1 if open_vent else 0)
        if self.has_per_gate_heaters():
            cmd += " GATES=%s" % ",".join(map(str, gates))
        self.mmu.log_debug("MmuEnvironmentManager: Running heater vent macro '%s'" % cmd)
        self.mmu.wrap_gcode_command(cmd, exception=False) # Will report errors without exception


    def _vent_servo_detail(self, servos, angle):
        if not servos:
            return "no vent servo"
        return "vent servo%s to angle %g" % ("s" if len(servos) > 1 else "", angle)


    def _vent_open(self):
        reopen = self._vent_is_open
        if not reopen:
            self._vent_gates = self._vent_target_gates()
        gates = self._vent_gates
        servos = self._vent_servo_names(gates)
        fan_manager = self.mmu_unit.fan_manager

        if not reopen:
            self._vent_fan_restore = self._vent_fans_on(gates) if self.p.heater_vent_run_fan else []

        details = [self._vent_servo_detail(servos, self.p.heater_vent_open_angle)]
        if reopen and self._vent_fan_restore:
            details.append("managed fan stays on")
        elif self._vent_fan_restore and fan_manager.has_per_gate_fans():
            details.append("managed fans on for gates %s" % ", ".join(str(g) for g, _ in self._vent_fan_restore))
        elif self._vent_fan_restore:
            details.append("managed fan on")
        elif fan_manager.has_fans() and not self.p.heater_vent_run_fan:
            details.append("managed fan not used as heater_vent_run_fan is 0")
        if self.p.heater_vent_macro:
            details.append("calling %s" % self.p.heater_vent_macro)
        what = (" to dry filaments in gates %s" % ", ".join(map(str, gates))) if self.has_per_gate_heaters() else ""
        self.mmu.log_info("Opening MMU vent on %s%s for %gs (%s)..." % (
            self.mmu_unit.name, what, self.p.heater_vent_duration, ", ".join(details)))

        self._move_vent_servos(servos, self.p.heater_vent_open_angle)
        self._vent_is_open = True
        self._vent_macro(True, gates)
        self.reactor.update_timer(self._vent_close_timer, self.reactor.monotonic() + self.p.heater_vent_duration)


    def _vent_close(self):
        if not self._vent_is_open:
            return
        self.reactor.update_timer(self._vent_close_timer, self.reactor.NEVER)
        gates = self._vent_gates
        servos = self._vent_servo_names(gates)

        details = [self._vent_servo_detail(servos, self.p.heater_vent_close_angle)]
        if self._vent_fan_restore:
            details.append("managed fan%s restored" % ("s" if len(self._vent_fan_restore) > 1 else ""))
        if self.p.heater_vent_macro:
            details.append("calling %s" % self.p.heater_vent_macro)
        self.mmu.log_info("Closing MMU vent on %s (%s)..." % (self.mmu_unit.name, ", ".join(details)))

        self._move_vent_servos(servos, self.p.heater_vent_close_angle)
        fan_manager = self.mmu_unit.fan_manager
        for gate, mode in self._vent_fan_restore:
            fan_manager.set_mode(mode, None if gate is None else [gate])
        self._vent_is_open = False
        self._vent_gates = []
        self._vent_fan_restore = []
        self._vent_macro(False, gates)


    def _vent_close_event(self, eventtime):
        self._vent_close()
        return self.reactor.NEVER


    def _cancel_gates(self, gates, reason="cancelled"):
        """
        Cancel drying for the given gates in multi-heater mode.
        - If gate is active: turn off its heater, mark done, remove from active list.
        - If gate is queued: remove from pending queue, mark done.
        - If gate is unknown: ignore.
        Returns number of gates actually cancelled.
        """
        cancelled = 0
        now = self.reactor.monotonic()

        for gate in list(gates):
            gd = self._gate_drying.get(gate)

            # If we don't have state for it, it might not be part of this cycle
            if gd is None:
                continue

            state = gd.get('state')

            if state == DRYING_STATE_ACTIVE:
                # Turn off heater and mark done
                self._heater_off(gate=gate)
                gd['state'] = DRYING_STATE_CANCELLED
                gd['done_reason'] = reason
                gd['end_time'] = now
                self._state_set(gate, DRYING_STATE_CANCELLED)
                cancelled += 1

            elif state == DRYING_STATE_QUEUED:
                # Remove from pending queue and mark done
                try:
                    while gate in self._drying_queue:
                        self._drying_queue.remove(gate)
                except Exception:
                    pass
                gd['state'] = DRYING_STATE_CANCELLED
                gd['done_reason'] = reason
                gd['end_time'] = now
                self._state_set(gate, DRYING_STATE_CANCELLED)
                cancelled += 1

            elif state == DRYING_STATE_COMPLETE:
                # Already done; no-op
                pass

        # After cancellations, if we freed heater slots start next queued gates
        if self.has_per_gate_heaters():
            self._start_next_queued_gates(now)

        return cancelled


    def _heater_on(self, temp, gate=None):
        """
        Turn MMU heater on.
        """
        if not self.has_per_gate_heaters():
            self.mmu.log_debug("MmuEnvironmentManager: Heater %s set to target temp of %.1f°C" % (self.mmu_unit.filament_heater, temp))
            hname = self._heater_name(self.mmu_unit.filament_heater)
            self.mmu.run_gcode_script("SET_HEATER_TEMPERATURE HEATER=%s TARGET=%.1f" % (hname, temp))
            return

        heaters = self.mmu_unit.filament_heaters
        lgate = self._local_slot(gate)
        if lgate < 0 or lgate >= len(heaters) or not heaters[lgate]:
            self.mmu.log_warning("MmuEnvironmentManager: No heater configured for gate %d" % gate)
            return

        hname = self._heater_name(heaters[lgate])
        self.mmu.log_debug("MmuEnvironmentManager: Gate %d heater %s set to target temp of %.1f°C" % (gate, hname, temp))
        self.mmu.run_gcode_script("SET_HEATER_TEMPERATURE HEATER=%s TARGET=%.1f" % (hname, temp))


    def _heater_off(self, gate=None):
        """
        Turn MMU heater off. If gate=None then turn off all heaters
        """
        if not self.has_per_gate_heaters() and self.mmu_unit.filament_heater:
            self.mmu.log_debug("MmuEnvironmentManager: Heater %s turned off" % self.mmu_unit.filament_heater)
            hname = self._heater_name(self.mmu_unit.filament_heater)
            self.mmu.run_gcode_script("SET_HEATER_TEMPERATURE HEATER=%s TARGET=0" % hname)
            return

        if gate is None:
            # Turn off all known heaters (best effort)
            self.mmu.log_debug("MmuEnvironmentManager: All gate heaters turned off")
            heaters = self.mmu_unit.filament_heaters
            for i in range(len(heaters)):
                if heaters[i]:
                    hname = self._heater_name(heaters[i])
                    self.mmu.run_gcode_script("SET_HEATER_TEMPERATURE HEATER=%s TARGET=0" % hname)
            return

        heaters = self.mmu_unit.filament_heaters
        lgate = self._local_slot(gate)
        if lgate < 0 or lgate >= len(heaters) or not heaters[lgate]:
            return
        _,target = self._get_heater_status(gate)
        if target:
            hname = self._heater_name(heaters[lgate])
            self.mmu.log_debug("MmuEnvironmentManager: Gate %d heater %s turned off" % (gate, hname))
            self.mmu.run_gcode_script("SET_HEATER_TEMPERATURE HEATER=%s TARGET=0" % hname)


    def _heater_name(self, heater_obj_name):
        """
        Return just the simple heater name from the heater object name
        """
        return heater_obj_name.split(None, 1)[1].strip()


    def _get_heater_status(self, gate=None):
        """
        Return tuple of temperature and target temperature from heater
        either the single heater or the per-gate heater
        Returns (None, None) if heater is not configured / not found.
        """
        if gate is None:
            heater_name = self.mmu_unit.filament_heater
        else:
            heaters = self.mmu_unit.filament_heaters
            lgate = self._local_slot(gate)
            if lgate < 0 or lgate >= len(heaters) or not heaters[lgate]:
                return (None, None)
            heater_name = heaters[lgate]

        obj = self.printer.lookup_object(heater_name, None)
        if obj is None:
            return (None, None)

        status = obj.get_status(0)
        return (status.get('temperature'), status.get('target'))


    def _environment_sensor(self, gate=None):
        """
        Return the environment sensor object name for the unit or for a gate ('' if none)
        """
        if gate is None:
            return self.mmu_unit.environment_sensor
        sensors = self.mmu_unit.environment_sensors
        lgate = self._local_slot(gate)
        if lgate < 0 or lgate >= len(sensors):
            return ''
        return sensors[lgate]


    def _get_environment_status(self, gate=None):
        """
        Return tuple of temperature and humidity from environment sensor.
        Note that some configured sensors may only offer temperature
        """
        sensor = self._environment_sensor(gate)
        if not sensor:
            return None, None

        obj = self.printer.lookup_object(sensor, None)
        if obj is None:
            return None, None

        status = obj.get_status(0)
        temperature = status.get('temperature')

        # See if chip supports humidity (we hope so)
        humidity = None
        p = sensor.split()
        s_name = p[1] if len(p) > 1 else None
        if s_name:
            for chip in ENV_SENSOR_CHIPS:
                obj = self.printer.lookup_object("%s %s" % (chip, s_name), None)
                if obj:
                    chip_status = obj.get_status(0)
                    humidity = chip_status.get('humidity')
                    # Klipper zeroes both readings on a failed read and before the first one
                    if not humidity and not chip_status.get('temperature'):
                        humidity = None
                    break

        return (temperature, humidity)


    #
    # Rotation of loaded gates (ROTATE=2)
    #

    def can_rotate_empty_spools(self):
        """
        Can a spool with no filament in its gate be turned? Needs an eSpooler or a gear that turns the spool
        """
        return self.mmu_unit.has_espooler() or self.mmu_unit.gear_rotates_spool


    def loaded_rotation_unavailable(self):
        """
        Why loaded gates can't be rotated by feeding them part way into the bowden, or None if they can.
        It is a normal partial load and unload, so a type-B gear that always grips the filament is
        enough (the same test that lets an idle type-B gear be turned off between moves)
        """
        from ..mmu_unit import SELECTOR_VIRTUAL # Deferred: mmu_unit imports this module
        u = self.mmu_unit
        if u.selector_type != SELECTOR_VIRTUAL:
            return "it needs a type-B MMU (a gear per gate and no selector)"
        if not u.filament_always_gripped:
            return "its gear does not always grip the filament (filament_always_gripped is 0)"
        if not u.require_bowden_move:
            return "it needs a bowden between the MMU and the extruder"
        if u.calibrator.get_bowden_length(u.first_gate) <= 0:
            return "the bowden length is not calibrated"
        return None


    def _walk_length(self, gate):
        """
        How far a loaded gate is fed into the bowden before it is unloaded again: half the bowden
        """
        return max(0., self.mmu_unit.calibrator.get_bowden_length(gate) / 2.)


    def _walk_owns_filament(self):
        """
        Is the gate being fed still selected and in the bowden, where it was left?
        """
        return self.mmu.gate_selected == self._walk_gate and self.mmu.filament_pos == FILAMENT_POS_IN_BOWDEN


    def _walk_blocked(self, starting):
        """
        Why a loaded gate can't be moved now (it is tried again next interval), or None if it can
        """
        if not self.mmu.is_enabled:
            return "the MMU is disabled"
        if self.mmu.is_in_print():
            return "a print is running"
        if self.mmu.action != ACTION_IDLE:
            return "the MMU is busy"
        if starting and self.mmu.filament_pos != FILAMENT_POS_UNLOADED:
            return "the toolhead is not empty"
        return None


    def _walk_gate_finished(self):
        return (self._rotate_loaded and self._walk_gate is not None
                and self.has_per_gate_heaters() and self._state_get(self._walk_gate) != DRYING_STATE_ACTIVE)


    def _next_walk_gate(self):
        """
        The loaded gate to feed next: the first after the last one fed, looping round. A gate of
        unknown status (often '?' after a restart) is tried too: _walk_start() skips it if it is
        shown to be empty
        """
        gates = self._get_active_gates() if self.has_per_gate_heaters() else self._drying_gates
        loaded = sorted(
            g for g in gates
            if self.mmu.gate_status[g] in (GATE_AVAILABLE, GATE_AVAILABLE_FROM_BUFFER, GATE_UNKNOWN)
            and self._walk_length(g) > 0
        )
        if not loaded:
            return None
        last = self._walk_last_gate
        later = [g for g in loaded if last is None or g > last]
        return later[0] if later else loaded[0]


    def _queue_loaded_rotation(self, finish=False):
        """
        Run the next rotation step (or the finish) as a command, queued behind any command running now.
        run_script() takes the G-code mutex, so the step waits for a command that holds it, even one
        paused part way through a move. run_gcode_script() would run it at once inside that command
        """
        if not finish:
            if self._walk_step_queued:
                return
            self._walk_step_queued = True
        cmd = "%s UNIT=%s CYCLE=%d%s" % (
            DRY_ROTATE_GCODE, self.mmu_unit.name, self.rotation_cycle, " FINISH=1" if finish else "")

        def run(eventtime):
            try:
                self.mmu.gcode.run_script(cmd)
            except Exception:
                logging.exception("MmuEnvironmentManager: Error running '%s'" % cmd)
        self.reactor.register_callback(run)


    def run_loaded_rotation(self):
        """
        One rotation step (from __MMU_DRY_ROTATE): start feeding the next loaded gate into the bowden,
        or feed the gate being rotated another 'heater_rotate_distance'. A gate fed half the bowden
        length is unloaded again so the next loaded gate can start
        """
        # Keep the step pending while moves yield to the reactor. In particular, a timer
        # tick during parking must not queue a second step for the same finished gate.
        try:
            if not (self.is_drying() and self._rotate_loaded):
                return

            if self._walk_gate is not None and not self._walk_owns_filament():
                self.mmu.log_info("Gate %d was moved by another operation, so drying rotation moves on to the next loaded gate" % self._walk_gate)
                self._walk_last_gate, self._walk_gate, self._walk_fed = self._walk_gate, None, 0.

            # Empty gates turned by their gear (selecting each), only while no loaded gate is in the bowden
            if self.mmu_unit.gear_rotates_spool and self._walk_gate is None:
                self._rotate_empty_spools()
                # The cycle can expire during the last gear move, before any gate is out.
                if not self._rotate_loaded:
                    return

            reason = self._walk_blocked(starting=self._walk_gate is None)
            if reason:
                self.mmu.log_debug("MmuEnvironmentManager: Not rotating loaded gates on %s: %s" % (self.mmu_unit.name, reason))
                return

            if self._walk_gate is None:
                gate = self._next_walk_gate()
                if gate is None:
                    if not self._walk_idle_noted:
                        self._walk_idle_noted = True
                        self.mmu.log_info("No loaded gate to rotate among the gates being dried on %s" % self.mmu_unit.name)
                    return
                self._walk_start(gate)
            elif self._walk_gate_finished():
                self._walk_unload()
            else:
                self._walk_feed()

            if self._walk_gate is not None and self._walk_fed >= self._walk_length(self._walk_gate) - 0.01:
                self._walk_unload()

        except MmuError as e:
            gate = self._walk_gate
            self._walk_gate, self._walk_fed = None, 0.
            self._stop_loaded_rotation("moving gate %s failed" % gate)
            self.mmu.log_error("Drying rotation of gate %s failed: %s\nDrying continues. Check the gate and run MMU_RECOVER if needed" % (gate, str(e)))
        finally:
            self._walk_step_queued = False


    def _walk_start(self, gate):
        """
        Select a loaded gate and load it the first 'heater_rotate_distance' into the bowden.
        Nothing is selected while the shared path is occupied: an error. The pickup is MMU_CHECK_GATE's,
        not a tool change's, which marks any gate it can't pick up empty: only a lane shown to be empty
        (by its entry switch, or a pickup in which nothing moved and no switch can see) is marked empty
        and skipped. Any other failure, a jam say, leaves the gate and filament position unknown and is
        an error
        """
        self._walk_gate, self._walk_fed = gate, 0. # Named by an error
        reason = self._walk_path_occupied(gate)
        if reason:
            raise MmuError("%s, though the MMU is recorded as unloaded. Clear it with MMU_UNLOAD, or MMU_RECOVER" % reason)
        if self.mmu.gate_occupancy(gate) == OCCUPANCY_EMPTY:
            self.mmu.gate_maps.set_gate_status(gate, GATE_EMPTY)
            self._walk_skip_empty(gate)
            return

        if self._walk_restore is None:
            self._walk_restore = (self.mmu.tool_selected, self.mmu.gate_selected)
        length = self._walk_length(gate)
        step = min(self.mmu_unit.p.heater_rotate_distance, length)
        self.mmu.log_info("Rotating spool in gate %d for drying: loading %.0fmm of %.0fmm into the bowden..." % (gate, step, length))
        self.mmu.select_gate(gate)
        try:
            with self.mmu.wrap_action(ACTION_LOADING):
                overshoot = self.mmu._load_gate(mark_empty_on_failure=False)
        except MmuGateHomingMiss:
            self._walk_skip_empty(gate) # Already marked empty by the pickup
            return
        # Homed at the gate, where the load carries on. An encoder pickup can overshoot the gate,
        # which counts toward the first step as it does in a full load
        self.mmu.load_sequence(bowden_move=max(0., step - overshoot), skip_extruder=True)
        self._walk_fed = step
        self._walk_rest_gear()


    def _walk_path_occupied(self, gate):
        """
        What fills the path a loaded gate is fed along, or None if it is clear. Read from the live
        switches, not the recorded filament position, which can be wrong (filament pushed in by hand,
        say). As MMU_CHECK_GATE does, and before select_gate(): the encoder test reads the gate selected now
        """
        sm = self.mmu.sensor_manager
        toolhead = sm.get_qualified_endstop_name(SENSOR_TOOLHEAD, mmu_unit=self.mmu_unit)
        if sm.check_event_sensor(toolhead, gate) is True:
            return "Filament is at the toolhead sensor"
        for endstop in SHARED_GATE_ENDSTOPS:
            if self.mmu._shared_gate_path_occupied(endstop, gate):
                return "Filament is in the shared path at '%s'" % endstop
        return None


    def _walk_skip_empty(self, gate):
        self.mmu.log_info("Gate %d has no filament, so drying rotation skips it" % gate)
        self._walk_last_gate, self._walk_gate, self._walk_fed = gate, None, 0.


    def _walk_feed(self):
        """
        Feed the gate being rotated another 'heater_rotate_distance' into the bowden
        """
        gate = self._walk_gate
        length = self._walk_length(gate)
        step = min(self.mmu_unit.p.heater_rotate_distance, length - self._walk_fed)
        if step <= 0:
            return
        self.mmu.log_info("Rotating spool in gate %d for drying: feeding %.0fmm more (%.0f of %.0fmm in the bowden)..." % (gate, step, self._walk_fed + step, length))
        self.mmu.set_filament_direction(DIRECTION_LOAD)
        # heater_rotate_speed 0 = the default gear speed
        self.mmu.move_filament("Rotating spool for drying", step, speed=self.mmu_unit.p.heater_rotate_speed or None, motor="gear", wait=True)
        self._walk_fed += step
        self._walk_rest_gear()


    def _walk_rest_gear(self):
        # The gear grips the filament anyway, so don't keep it energized and heating up between steps
        self.mmu.movequeue_wait()
        self.mmu.disable_idle_gear_stepper(self._walk_gate)


    def _walk_unload(self):
        """
        Unload the gate being rotated back to its gate (the eSpooler, or the gear, rewinds the spool)
        """
        gate, fed = self._walk_gate, self._walk_fed
        self.mmu.log_info("Rotating spool in gate %d for drying: unloading it from the bowden..." % gate)
        self.mmu.unload_sequence(bowden_move=fed)
        self._walk_last_gate, self._walk_gate, self._walk_fed = gate, None, 0.


    def _stop_loaded_rotation(self, reason):
        if self._rotate_loaded:
            self._rotate_loaded = False
            self._walk_stopped = reason
            self.mmu.log_info("Rotation of loaded gates on %s stopped for the rest of the drying cycle: %s" % (self.mmu_unit.name, reason))


    def finish_loaded_rotation(self):
        """
        End of the drying cycle (from __MMU_DRY_ROTATE FINISH=1): unload the gate fed into the bowden,
        if there is one, and select again what was selected before rotation started
        """
        gate, fed, restore = self._walk_gate, self._walk_fed, self._walk_restore
        self._walk_gate, self._walk_fed, self._walk_restore = None, 0., None
        if gate is None and restore is None:
            return

        if not self.mmu.is_enabled:
            if gate is not None:
                self.mmu.log_warning("Gate %d was left part way into the bowden by drying rotation because the MMU is disabled. Unload it (MMU_UNLOAD) once the MMU is enabled" % gate)
            return

        try:
            if gate is not None:
                if self.mmu.gate_selected == gate and self.mmu.filament_pos == FILAMENT_POS_IN_BOWDEN:
                    self.mmu.log_info("Drying finished: unloading gate %d from the bowden..." % gate)
                    self.mmu.unload_sequence(bowden_move=fed)
                else:
                    self.mmu.log_debug("MmuEnvironmentManager: Gate %d was moved by another operation, so it is not unloaded" % gate)

            # A print selects what it needs
            if restore is not None and not self.mmu.is_in_print() and self.mmu.filament_pos == FILAMENT_POS_UNLOADED:
                tool, prev_gate = restore
                if prev_gate == TOOL_GATE_BYPASS:
                    self.mmu.select_bypass()
                elif tool >= 0 and self.mmu.ttg_map[tool] == prev_gate:
                    self.mmu.select_tool(tool)
                elif prev_gate >= 0:
                    self.mmu.select_gate(prev_gate)

        except MmuError as e:
            self.mmu.log_error("Unable to unload gate %s after drying rotation: %s\nCheck the gate and run MMU_RECOVER if needed" % (gate, str(e)))


    def release_loaded_rotation(self, reason):
        """
        An unload was requested (tool change or MMU_UNLOAD). If a loaded gate is out in the bowden, it
        is unloaded now, so the unload starts from a parked gate, and rotation of loaded gates stops for
        the rest of the cycle. With no gate out nothing stops: emptying the toolhead is what lets
        rotation start. Runs inside that command, so errors are left to it to handle
        """
        self._walk_restore = None # The command selects what it needs, and the walk restores what it finds next
        gate, fed = self._walk_gate, self._walk_fed
        if gate is None:
            return
        self._walk_gate, self._walk_fed = None, 0.
        self._stop_loaded_rotation(reason)
        if self.mmu.gate_selected == gate and self.mmu.filament_pos == FILAMENT_POS_IN_BOWDEN:
            self.mmu.log_info("Unloading gate %d from the bowden, where drying rotation left it..." % gate)
            self.mmu.unload_sequence(bowden_move=fed)


    def _handle_printing(self, eventtime):
        """
        A print started: rotation of loaded gates stops, and a gate fed into the bowden is unloaded
        """
        if self._rotate_loaded:
            self._stop_loaded_rotation("a print started")
        if self._walk_gate is not None:
            self._queue_loaded_rotation(finish=True)


    def _can_rotate_empty_gate(self, gate):
        return (self._rotate_enabled and self.mmu.gate_status[gate] == GATE_EMPTY
                and self._state_get(gate) == DRYING_STATE_ACTIVE)


    def _rotate_empty_spools(self):
        candidates = self._get_active_gates() if self.has_per_gate_heaters() else self.mmu_unit.gate_range()
        gates = [g for g in candidates if self.mmu.gate_status[g] == GATE_EMPTY]
        if gates:
            self._rotate_spools_in_gates(gates)


    def _rotate_spools_in_gates(self, gates):
        """
        Rotation of empty spools, by eSpooler or by a gear that turns the spool.
        Move the spools in the retract direction a small distance, 90 degrees is perfect.
        Callers check can_rotate_empty_spools() first: without a gear that turns the spool this
        assumes an eSpooler
        """
        if self.mmu_unit.gear_rotates_spool and self.mmu.is_in_print():
            self._rotate_gears_in_print(gates)
            return

        self.mmu.log_info("Rotating spools in gates: %s..." % ",".join(map(str, gates)))
        if not self.mmu_unit.gear_rotates_spool:
            self.spools_to_rotate = list(gates)
            # Initiate rotation of first spool -- they are moved in sequence for aesthetics and to avoid possibility of overload
            self._rotate_spool(self.spools_to_rotate[0])
            return

        # Special case VVD design because of unique spool rotation using shared gear stepper coupled to gate selection
        if not self.mmu.is_in_print():
            prev_gate_selected = self.mmu.gate_selected
            for gate in gates:
                # A previous gear move can yield to the reactor.
                if not self._can_rotate_empty_gate(gate):
                    continue
                self.mmu.select_gate(gate)
                # heater_rotate_speed 0 = the default gear speed
                _,_,_,_ = self.mmu.move_filament("Rotating spool for drying", -self.mmu_unit.p.heater_rotate_distance,
                                                 speed=self.mmu_unit.p.heater_rotate_speed or None, motor="gear", wait=True)
            self.mmu.select_gate(prev_gate_selected)


    def can_rotate_while_printing(self):
        """
        Gear driven rotation while printing needs a gear per gate that can move without the toolhead
        """
        u = self.mmu_unit
        return u.multigear and u.drives[0].mmu_gear_stepper.can_background_move()


    def _rotate_gears_in_print(self, gates):
        """
        Experimental, opt-in (heater_rotate_in_print): rotate idle gears in the background, one short
        move at a time, so the print isn't stalled. Otherwise drying carries on without rotation
        """
        if not (self.mmu_unit.p.heater_rotate_in_print and self.can_rotate_while_printing()):
            if not self._rotate_print_warned:
                self._rotate_print_warned = True
                if self.can_rotate_while_printing():
                    reason = "set heater_rotate_in_print to enable it (experimental)"
                else:
                    reason = "it needs a gear per gate and a recent Klipper or Kalico"
                self.mmu.log_warning("Spool rotation is skipped while printing on %s: %s" % (self.mmu_unit.name, reason))
            return

        if self.mmu.is_paused() or self._bg_rotate_cur is not None or self._bg_rotate_gates:
            return

        self.mmu.log_info("Rotating spools in gates: %s (while printing)..." % ",".join(map(str, gates)))
        self._bg_rotate_gates = list(gates)
        self.reactor.update_timer(self._bg_rotate_timer, self.reactor.NOW)


    def _bg_rotate_event(self, eventtime):
        # An exception escaping a reactor timer would shut down the printer mid-print
        try:
            return self._bg_rotate_step(eventtime)
        except Exception as e:
            logging.exception("MmuEnvironmentManager: Spool rotation while printing failed")
            self.mmu.log_warning("Spool rotation while printing stopped: %s" % str(e))
            self._bg_rotate_gates = []
            cur, self._bg_rotate_cur = self._bg_rotate_cur, None
            if cur is not None:
                try:
                    self._bg_rotate_disable(cur)
                except Exception:
                    logging.exception("MmuEnvironmentManager: Unable to disable gear after spool rotation")
            return self.reactor.NEVER


    def _bg_rotate_step(self, eventtime):
        est_print_time = self.printer.lookup_object('mcu').estimated_print_time(eventtime)

        cur = self._bg_rotate_cur
        if cur is not None and (cur['remaining'] <= 0. or not self._bg_can_rotate(cur['gate'], cur['stepper'], cur['end_time'])):
            # Done (or abandoned): turn the gear off once its last move has finished
            wait = cur['end_time'] + ROTATE_DISABLE_DELAY - est_print_time
            if wait > 0.001:
                return eventtime + wait
            self._bg_rotate_disable(cur)
            cur = self._bg_rotate_cur = None

        while cur is None and self._bg_rotate_gates:
            gate = self._bg_rotate_gates.pop(0)
            stepper = self.mmu_unit.drive_obj(gate).mmu_gear_stepper
            if self._bg_can_rotate(gate, stepper, None, est_print_time):
                cur = self._bg_rotate_cur = dict(gate=gate, stepper=stepper,
                                                remaining=self.mmu_unit.p.heater_rotate_distance, end_time=None)
        if cur is None:
            return self.reactor.NEVER

        # Each move is a short one
        speed = self.mmu_unit.p.heater_rotate_speed or self.mmu_unit.p.gear_short_move_speed
        accel = self.mmu_unit.p.gear_short_move_accel
        dist = min(cur['remaining'], self._bg_segment_distance(speed, accel))
        stepper = cur['stepper']
        cur['end_time'] = stepper.do_background_move(stepper.commanded_pos - dist, speed, accel)
        cur['remaining'] -= dist

        if cur['remaining'] > 0.:
            return eventtime + max(0., cur['end_time'] - est_print_time - ROTATE_SEGMENT_LEAD)
        return eventtime + max(0., cur['end_time'] - est_print_time) + ROTATE_DISABLE_DELAY


    def _bg_can_rotate(self, gate, stepper, end_time, est_print_time=None):
        if not (self.is_drying() and self._rotate_enabled and self.mmu_unit.p.heater_rotate_in_print):
            return False
        if not self.mmu.is_in_print() or self.mmu.is_paused():
            return False
        if gate == self.mmu.gate_selected or self.mmu.gate_status[gate] != GATE_EMPTY:
            return False
        if self.mmu_unit.drive_obj(gate).is_synced_to_extruder() or not stepper.is_standalone_manual():
            return False
        if end_time is None:
            # Not while a foreground move is still queued for this gear
            return stepper.next_cmd_time <= est_print_time + ROTATE_SEGMENT_LEAD
        return stepper.next_cmd_time == end_time # Nothing else has moved it since


    def _bg_rotate_disable(self, cur):
        # Leave the gear alone if it is in use or has been moved since
        gate, stepper, end_time = cur['gate'], cur['stepper'], cur['end_time']
        if end_time is None or gate == self.mmu.gate_selected or stepper.next_cmd_time != end_time:
            return
        if self.mmu_unit.drive_obj(gate).is_synced_to_extruder():
            return
        stepper.do_background_disable()


    @staticmethod
    def _bg_segment_distance(speed, accel):
        # Longest accelerate/cruise/decelerate move that takes no more than ROTATE_SEGMENT_TIME
        t = ROTATE_SEGMENT_TIME
        if t >= 2. * speed / accel:
            return speed * (t - speed / accel)
        return accel * (t / 2.) ** 2


    def _rotate_spool(self, gate):
        """
        Send event to  cause a small rewind action to rotate the spool in gate
        """
        power = self.mmu_unit.p.espooler_rewind_burst_power
        duration = self.mmu_unit.p.espooler_rewind_burst_duration
        self.printer.send_event("mmu:espooler_burst", gate, power / 100., duration, ESPOOLER_REWIND)


    def _handle_espooler_burst_done(self, gate):
        """
        Event indicating that a spool rotation completed
        """
        if gate in self.spools_to_rotate:
            self.spools_to_rotate.remove(gate)
            # A preload or per-gate cancellation can complete during the previous burst.
            while self.spools_to_rotate:
                if self._can_rotate_empty_gate(self.spools_to_rotate[0]):
                    self._rotate_spool(self.spools_to_rotate[0])
                    break
                self.spools_to_rotate.pop(0)


    def _get_drying_plan(self, gates):
        """
        For the given gates, look up each gate's material to find drying data (temp/time).
        Returns dict indexed by gate:
          plan[gate] = { 'temp': recommended_temp, 'timer': recommended_time, ... }

        If a material is not found in self.mmu.p.drying_data, use defaults.
        """
        plan = {}
        for gate in gates:
            material, temp, duration = self._material_drying_data(gate)
            plan[gate] = {
                'material': material,
                'temp': temp,
                'timer': duration,
            }
        return plan


    def _material_drying_data(self, gate):
        """
        Returns (material, max_temp, drying_time) for the filament in gate, using defaults if not in drying_data
        """
        material = self.mmu.gate_material[gate]
        key = str(material).upper()
        temp, duration = self.mmu.p.drying_data.get(key, (self.mmu_unit.p.heater_default_dry_temp, self.mmu_unit.p.heater_default_dry_time))
        return material, float(min(self.mmu_unit.p.heater_max_temp, temp)), int(duration)
