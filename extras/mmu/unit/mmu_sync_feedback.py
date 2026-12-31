# -*- coding: utf-8 -*-
# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Class to handle sync-feedback and adjustment of gear stepper rotation distance
#       to keep MMU in sync with extruder as well as some filament tension routines.
#       This will always exist even in the absence of a mmu_buffer - flowguard is
#       available with just encoder.
#
# FlowGuard: It also implements protection for all modes/sensor types that will trigger
#            on clog (at extruder) or tangle (at MMU) conditions.
#
# Autotune: An autotuning option can be enabled for dynamic tuning (and persistence) of
#           calibrated MMU gear rotation_distance.
#
# Implements commands:
#   MMU_SYNC_FEEDBACK
#   MMU_FLOWGUARD
#
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
import collections, contextlib, logging, math, time

# Happy Hare imports
from ..mmu_constants      import *
from ..mmu_utils          import MmuError
from .mmu_sync_controller import SyncControllerConfig, SyncController

# Telemetry of the controller: what each update's numbers are, in the order they are given, and how many
# updates are kept in memory for a consumer that asks later (about half an hour of printing)
TELEMETRY_COLUMNS = ('d_mm', 'sensor', 'sensor_ui', 'rd_current', 'rd_tuned', 'rd_target', 'rd_ref', 'x_est', 'c_est',
                     'level', 'max_clog', 'max_tangle', 'relief_headroom', 'active', 'flow_rate', 'rd_correction')
# What a unit with an encoder adds to each update: its clog detection, which costs no update of its own
TELEMETRY_ENCODER_COLUMNS = ('enc_headroom', 'enc_min_headroom', 'enc_detection_length', 'enc_flow_rate', 'enc_active')
TELEMETRY_HISTORY = 3600

def _number(value):
    """A number as telemetry carries it: rounded, and None where it is missing or not finite."""
    if isinstance(value, bool):
        return int(value)
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return round(value, 4)

SF_STATE_NEUTRAL     = 0
SF_STATE_COMPRESSION = 1
SF_STATE_TENSION     = -1


class MmuSyncFeedback:

    def __init__(self, config, mmu_unit, params):
        self.config = config
        self.mmu_unit = mmu_unit                # This physical MMU unit
        self.mmu_machine = mmu_unit.mmu_machine # Entire Logical combined MMU
        self.p = params                         # mmu_unit_parameters
        self.printer = config.get_printer()

        self.estimated_state = float(SF_STATE_NEUTRAL)
        self.active = False           # Sync-feedback actively operating?
        self.flowguard_active = False # FlowGuard armed in sync-feedback controller or just using encoder
        self.ctrl = None
        self.flow_rate = 100.         # Estimated % flowrate (calc only for proportional sensors)
        self.flow_rate_calibrated = 100. # Same estimate against the calibrated rd instead of the autotuned one
        self.rd_correction = 0.       # % deviation of tuned rd from the rd the gate started with
        self._rd_start = None         # Calibrated rd the controller was last hard reset with
        self._moved_since_reset = False # Has FlowGuard watched extruder movement since the controller's last reset?

        # Telemetry: the controller's last updates as (time, gate, numbers, marks, reset, first), kept
        # whether or not anything is listening, and the reset the next update is the first after
        self._telemetry_history = collections.deque(maxlen=TELEMETRY_HISTORY)
        self._telemetry_reset = None
        self._telemetry_reset_pending = False
        self._telemetry_flowguard_active = False
        self._telemetry_encoder_watching = False # Recording the encoder of a unit that has no buffer
        self._telemetry_encoder_gate = None      # The gate it was last recorded for: another begins a run
        self._telemetry_encoder_waiting = False  # Armed before the print is printing: recorded from when it is
        self._telemetry_encoder_hold = False     # A runout the encoder raised is being judged: see the scope
        self._telemetry_encoder_held = None      # The disarming update that is held for it: (movement, encoder's numbers)
        self.flowguard_trip = None    # What paused the print, {'trigger', 'reason'}, held for status until it resumes

        # Coalescing state for deferred gear rd updates: keep only the latest
        # target with a single in-flight lookahead callback (all on reactor greenlet)
        self._pending_rd = None
        self._rd_cb_scheduled = False

        # Fractional dead-band so sub-0.3% EKF chatter doesn't schedule an update
        # every tick. Gated against the last committed rd, so sustained drift still
        # accumulates and crosses the band (controller envelope clamp bounds excursions)
        self._last_scheduled_rd = None
        self._rd_deadband_frac = 0.003

        # Event handlers
        self.printer.register_event_handler('klippy:connect', self.handle_connect)
        self.printer.register_event_handler('mmu:initialized', self.handle_mmu_initialized)

        # Initial flowguard status (when using sync-feedback controller)
        self.flowguard_status = {'trigger': '', 'reason': '', 'level': 0.0, 'max_clog': 0.0, 'max_tangle': 0.0, 'active': False, 'enabled': False}

        # Tangle prevention - gear current boost on high tension (spool resistance).
        # 'requested' is the hysteresis intent, 'boosted' is what actually reached the driver;
        # they differ whenever a change is deferred, refused or superseded
        self._tangle_prevention_active    = False # Armed (only while filament monitoring is active, not during load/unload)
        self._tangle_prevention_requested = False
        self._tangle_prevention_boosted   = False
        self._tangle_prevention_gate      = None  # Gate whose stepper is boosted
        self._pending_tangle              = None  # Latest coalesced (gate, percent, boost, msg)
        self._tangle_cb_scheduled         = False


    def reinit(self):
        self._tangle_prevention_active    = False
        self._tangle_prevention_requested = False
        self._tangle_prevention_boosted   = False
        self._tangle_prevention_gate      = None
        self._pending_tangle              = None
        self._tangle_cb_scheduled         = False


    def handle_connect(self):
        self.mmu = self.mmu_machine.mmu_controller # Shared MMU controller class

        if self.mmu_unit.has_buffer():
            # Setup events for managing motor synchronization
            self.printer.register_event_handler("mmu:synced", self._handle_mmu_synced)
            self.printer.register_event_handler("mmu:unsynced", self._handle_mmu_unsynced)
            self.printer.register_event_handler("mmu:sync_feedback", self._handle_sync_feedback)
            self.printer.register_event_handler("mmu:gate_selected", self._handle_gate_selected)
        # After the encoder's own handler (registered when it was made), which is what makes it active
        self.printer.register_event_handler("mmu:printing", self._handle_printing)


    def handle_mmu_initialized(self):
        if self.mmu_unit.has_buffer():
            self._init_controller()
        # Said once, whichever unit's section sets it
        config = self.p._config
        present = config.get_prefix_options('sync_feedback_debug_log') if hasattr(config, 'get_prefix_options') else ()
        if present and not getattr(self.mmu, '_debug_log_warned', False):
            self.mmu._debug_log_warned = True
            self.mmu.log_warning(
                "Warning: 'sync_feedback_debug_log' is deprecated and does nothing. The sync-feedback controller is now "
                "recorded with the motion telemetry (MMU_TELEMETRY MODE=on) and graphed by the Happy Hare Console. "
                "Re-run install.sh to remove it from your configuration")


    def _handle_printing(self, eventtime=None):
        """
        On transition into the printing state: if a gate is already synced/active (so no sync
        transition will reset the controller), rebase the correction on the rd calibrated now
        (may have been autotune-saved last print). A print that FlowGuard paused is under way
        again, or a new one has begun, so what tripped is no longer reported
        """
        self.flowguard_trip = None
        if not self.mmu_unit.has_buffer():
            self._telemetry_encoder_printing()
            return

        if self.active and self.ctrl is not None:
            self._rd_start = self.mmu_unit.calibrator.get_gear_rd()
            rd_tuned = self.ctrl.autotune.get_tuned_rd()
            self.rd_correction = round((rd_tuned - self._rd_start) / self._rd_start * 100., 2)


    def is_enabled(self):
        """
        This is whether the user has enabled the sync-feedback feature (the "big" switch)
        """
        return self.p.sync_feedback_enabled


    def is_active(self):
        """
        Returns whether the sync-feedback is currently active (when synced)
        """
        return self.active


    def get_sync_feedback_string(self, state=None, detail=False):
        if not self.mmu_unit.has_buffer():
            return "unavailable"

        if state is None:
            buffer = self.mmu_unit.buffer
            sensor = buffer.proportional_sensor
            if sensor is not None and sensor.runout_helper.sensor_enabled:
                # Report the buffer's hysteresis state, independent of controller mode
                # and whether either derived switch is enabled. Control keeps the raw value.
                state = sensor.get_virtual_sensor_state()
            else:
                # Status can be requested for an inactive unit; read its own buffer.
                def switch_state(sensor):
                    if sensor is not None and sensor.runout_helper.sensor_enabled:
                        return bool(sensor.runout_helper.filament_present)
                    return None
                tension = switch_state(buffer.tension_sensor)
                compression = switch_state(buffer.compression_sensor)
                state = 0 if tension == compression else 1 if compression else -1 if tension else 0
        if (self.mmu.is_enabled and self.p.sync_feedback_enabled and self.active) or detail:
            return 'compressed' if state > 0 else 'tension' if state < 0 else 'neutral'
        elif self.mmu.is_enabled and self.p.sync_feedback_enabled:
            return "inactive"
        return "disabled"


    def activate_flowguard(self, eventtime):
        u = self.mmu_unit
        msg = None

        if u.has_buffer() and self.p.flowguard_enabled and not self.flowguard_active:
            self.flowguard_active = True
            # This resets controller with last good autotuned RD, resets Flowguard then resumes Autotune.
            # Only while the gear is synced: with nothing loaded there is nothing to start. It is a new
            # run (and said as a reset) only if FlowGuard has watched the extruder move since the last
            # one: what a load extrudes before FlowGuard is turned on (its purge) is part of that load
            if self.active:
                self._reset_controller(eventtime, hard_reset=False, announce=self._moved_since_reset)
            self.ctrl.autotune.resume()
            msg = "FlowGuard monitoring activated and Autotune resumed"

        # With an encoder per gate only the selected gate's wheel is watched: disarm the others
        # first, which also invalidates any event they had queued
        for encoder in u.encoders:
            if encoder is not u.encoder and encoder.active_mmu_unit is u and encoder.is_flowguard_enabled():
                encoder.disable_flowguard()

        # Enable encoder based Flowguard, taking over a shared encoder armed by another unit
        if u.has_encoder() and (not u.encoder.is_flowguard_enabled() or u.encoder.active_mmu_unit is not u):
            # Encoder monitoring may be off while buffer FlowGuard still activates.
            if u.encoder.enable_flowguard(u):
                self.flowguard_active = True
                msg = msg or "FlowGuard monitoring with encoder activated"
                self._telemetry_encoder_armed()

        if msg:
            self.mmu.log_info(msg)
        self._telemetry_flowguard()


    def deactivate_flowguard(self, eventtime):
        u = self.mmu_unit
        msg = None

        if u.has_buffer() and self.p.flowguard_enabled and self.flowguard_active:
            self.flowguard_active = False
            self.ctrl.autotune.pause()
            msg = "FlowGuard monitoring deactivated and Autotune paused"

        # Disable encoder based Flowguard. Only the unit that armed an encoder may disarm it
        if u.has_encoder():
            for encoder in u.encoders:
                if encoder is not u.encoder and encoder.active_mmu_unit is u and encoder.is_flowguard_enabled():
                    encoder.disable_flowguard()
            if u.encoder.active_mmu_unit is not u:
                self.flowguard_active = False
            elif u.encoder.is_flowguard_enabled():
                if not u.encoder.disable_flowguard():
                    self._telemetry_encoder_disarmed()
                    self._telemetry_flowguard()
                    return # Must be in off mode
                self.flowguard_active = False
                msg = msg or "FlowGuard monitoring with encoder deactivated"
            # Whatever disarmed it: a change of flowguard_encoder_mode to off does so with no call here
            self._telemetry_encoder_disarmed()

        if msg:
            self.mmu.log_info(msg)
        self._telemetry_flowguard()


    # Tangle prevention: boost gear current on high tension (spool resistance) to pull filament
    # before a tangle develops. Parallels FlowGuard, armed/disarmed with filament monitoring so
    # it never interferes with load/unload moves

    def activate_tangle_prevention(self, eventtime):
        # Arm only with a proportional sensor present (filament monitoring enabled)
        if self.p.tangle_prevention_enabled and self.mmu.sensor_manager.has_sensor(SENSOR_PROPORTIONAL):
            self._tangle_prevention_active = True
            self.mmu.log_debug("Tangle Prevention: Armed")


    def deactivate_tangle_prevention(self, eventtime):
        # Disarm and restore boosted current (filament monitoring disabled)
        if self._tangle_prevention_active:
            self._tangle_prevention_active = False
            self.mmu.log_debug("Tangle Prevention: Disarmed")
        self._invalidate_tangle_prevention("disarmed")


    def _reset_tangle_prevention(self, eventtime=None):
        # Disarm and restore boosted current on unsync
        self._tangle_prevention_active = False
        self._invalidate_tangle_prevention("reset")


    def _invalidate_tangle_prevention(self, reason):
        """
        Drop any deferred change and put the boosted stepper back. Dropping first matters: a queued
        boost must not land after the restore. The restore itself stays synchronous because a
        deferred one could arrive after an unrelated operation legitimately raised that stepper.
        """
        self._pending_tangle = None
        self._tangle_prevention_requested = False

        if self._tangle_prevention_boosted:
            gate = self._tangle_prevention_gate
            self._tangle_prevention_boosted = False
            self._tangle_prevention_gate = None
            restore_percent = self.p.sync_gear_current
            self.mmu.log_debug("Tangle Prevention: Restoring gear current to %d%%" % restore_percent)
            self.mmu._adjust_gear_current(gate=gate, percent=restore_percent,
                                          reason="tangle prevention %s" % reason, restore=True)


    def _schedule_tangle_current(self, gate, percent, boost, msg):
        # Coalesce to the latest intent behind a single callback
        self._pending_tangle = (gate, percent, boost, msg)
        if self._tangle_cb_scheduled: return
        self._tangle_cb_scheduled = True
        self.mmu.reactor.register_callback(self._apply_pending_tangle)


    def _apply_pending_tangle(self, eventtime):
        """
        Apply the deferred current change against the gate captured when it was decided, not
        whatever is selected now. Re-validated here because the selection and the armed state can
        both move while this sits queued.
        """
        pending, self._pending_tangle = self._pending_tangle, None
        self._tangle_cb_scheduled = False
        if pending is None: return

        gate, percent, boost, msg = pending
        if not (self.mmu.is_enabled and self.active and self._tangle_prevention_active):
            self._tangle_prevention_requested = self._tangle_prevention_boosted
            return

        self.mmu.log_info(msg) # Logged on apply so we never announce a change that got refused
        self.mmu._adjust_gear_current(gate=gate, percent=percent, restore=not boost,
                                      reason="for tangle prevention" if boost else "tangle prevention release")

        if self.mmu.gear_run_current(gate) == percent:
            self._tangle_prevention_boosted = boost
            self._tangle_prevention_gate = gate if boost else None
        else:
            # Refused, so realign intent with reality and let the next tick retry
            self._tangle_prevention_requested = self._tangle_prevention_boosted


    def _check_tangle_prevention(self, eventtime):
        """
        Boost gear current to 100% when tension exceeds threshold (gear struggling to pull from
        spool), restore to sync_gear_current once it eases below release. Hysteresis (separate
        trigger/release) prevents thrashing. This is tangle prevention, not clog detection
        """
        if not (self.p.tangle_prevention_enabled and self._tangle_prevention_active): return

        # Tension is the negative half of the sensor range; work with abs value
        tension_level = -self._get_sensor_state()

        if not self._tangle_prevention_requested:
            if tension_level >= self.p.tangle_prevention_threshold:
                self._tangle_prevention_requested = True
                msg = "Tangle Prevention: High tension detected (%.0f%%), boosting gear current to 100%%" % (tension_level * 100.)
                # Defer the current change to its own greenlet so SET_TMC_CURRENT's
                # get_last_move_time() doesn't flush the lookahead here (risking a move stall)
                self._schedule_tangle_current(self.mmu.gate_selected, 100, True, msg)
        else:
            if tension_level <= self.p.tangle_prevention_release:
                self._tangle_prevention_requested = False
                restore_percent = self.p.sync_gear_current
                gate = self._tangle_prevention_gate
                if gate is None: gate = self.mmu.gate_selected
                msg = "Tangle Prevention: Tension eased (%.0f%%), restoring gear current to %d%%" % (tension_level * 100., restore_percent)
                self._schedule_tangle_current(gate, restore_percent, False, msg)


    def adjust_filament_tension(self, use_gear_motor=True, max_move=None, target=0.0):
        """
        Relax the filament tension, preferring proportional control if available else sync-feedback sensor switches.
        By default uses gear stepper to achieve the result but optionally can use just extruder stepper for
        extruder entry check using compression sensor 'max_move' is advisory maximum travel distance
        'target' is the sync-feedback state to settle at, default 0.0 (neutral). A non-neutral target is
        used to park the buffer at its spring rest position and requires a proportional sensor
        Returns distance of the correction move and whether operation was successful (or None if not performed)
        """
        if not self.mmu_unit.has_buffer(): return 0.0, None

        has_tension, has_compression, has_proportional = self.get_active_sensors()
        max_move = max_move or self.mmu_unit.buffer.buffer_maxrange

        if has_proportional:
            return self._adjust_filament_tension_proportional(target=target) # Doesn't yet support extruder stepper or max_move parameter

        if target:
            # Non-neutral targets are not implemented for switch sensors.
            self.mmu.log_debug("Tension target %.2f ignored: only supported with a proportional sensor" % target)
            return 0., None

        if has_tension or has_compression:
            return self._adjust_filament_tension_switch(use_gear_motor=use_gear_motor, max_move=max_move)

        # All sensors must be disabled...
        return 0.0, None


    def get_active_sensors(self):
        """
        Returns tuple of active sync-feedback sensors
        """
        sm = self.mmu.sensor_manager
        has_tension      = sm.has_sensor(SENSOR_TENSION)
        has_compression  = sm.has_sensor(SENSOR_COMPRESSION)
        has_proportional = sm.has_sensor(SENSOR_PROPORTIONAL)
        return has_tension, has_compression, has_proportional


    def get_status(self, eventtime=None):
        status = {
            'sync_feedback_state': None,
            'sync_feedback_enabled': None,
            'sync_feedback_bias_raw': None,
            'sync_feedback_bias_modelled': None,
            'sync_feedback_flow_rate': None,
            'sync_feedback_flow_rate_calibrated': None,
            'sync_feedback_rd_correction': None,
            'flowguard': None,
            'tangle_prevention': None,
        }

        # Buffer controlled sync feedback
        if self.mmu_unit.has_buffer() and self.ctrl:
            flowguard_status = dict(self.flowguard_status)
            flowguard_status.update({
                'active': self.flowguard_active,
                'enabled': bool(self.p.flowguard_enabled),
            })
            # The controller forgets a trip at its next update. A front end goes on showing what
            # paused the print for as long as it is paused, and that comes first: a trigger the
            # controller reports during the pause paused nothing. 'source' says which detector
            # tripped, 'buffer' or 'encoder', and is empty while nothing has
            flowguard_status['source'] = 'buffer' if flowguard_status.get('trigger') else ''
            if self.flowguard_trip and self._trip_held():
                flowguard_status.update(self.flowguard_trip)
            if self.mmu_unit.has_encoder():
                flowguard_status['encoder_mode'] = self.p.flowguard_encoder_mode
            status.update({
                'sync_feedback_state': self.get_sync_feedback_string(),
                'sync_feedback_enabled': self.is_enabled(),
                'sync_feedback_bias_raw': round(self._get_sync_bias_raw(), 2),
                'sync_feedback_bias_modelled': round(self._get_sync_bias_modelled(), 2),
                'sync_feedback_flow_rate': self.flow_rate,
                'sync_feedback_flow_rate_calibrated': self.flow_rate_calibrated,
                'sync_feedback_rd_correction': self.rd_correction,
                'flowguard': flowguard_status,
                'tangle_prevention': {
                    'enabled': bool(self.p.tangle_prevention_enabled),
                    'active': self._tangle_prevention_active,
                    'boosted': self._tangle_prevention_boosted,
                    'threshold': self.p.tangle_prevention_threshold,
                    'release': self.p.tangle_prevention_release,
                },
            })

        # Encoder flowguard only
        elif self.mmu_unit.has_encoder():
            flowguard_status = {
                'active': self.flowguard_active,
                'enabled': self.p.flowguard_enabled,
                'encoder_mode': self.p.flowguard_encoder_mode,
                'trigger': '',
                'reason': '',
                'source': '',
            }
            # The encoder's clog, held as a buffer's trip is
            if self.flowguard_trip and self._trip_held():
                flowguard_status.update(self.flowguard_trip)
            status.update({'flowguard': flowguard_status})

        return status


    #
    # Internal implementation --------------------------------------------------
    #

    def _trip_held(self):
        """True from a FlowGuard trip until the print it paused is resumed or over. 'printing' is
        the moment between the trip and the pause it raises: a resume clears the trip itself."""
        return self.mmu.psm.print_state in ('printing', 'pause_locked', 'paused')


    def _invalidate_rd_scheduler(self):
        """
        Drop scheduler memory after the stepper rd was snapped outside _schedule_rd_update
        (unsync, controller reset, gate change). Clearing _last_scheduled_rd makes the
        dead-band fire on the next tick to re-cohere model and stepper; clearing _pending_rd
        makes any in-flight lookahead callback early-exit. _rd_cb_scheduled is left to drain.
        """
        self._last_scheduled_rd = None
        self._pending_rd = None


    def _handle_mmu_synced(self, eventtime=None):
        """
        Event indicating that gear stepper is now synced with extruder
        """
        # Ignore event if not for this unit
        if not self.mmu_unit.manages_gate(self.mmu.gate_selected): return

        if not self.mmu.is_enabled: return
        if eventtime is None: eventtime = self.mmu.reactor.monotonic()

        msg = "MmuSyncFeedback: Synced MMU to extruder%s" % (" (sync feedback activated)" if self.p.sync_feedback_enabled else "")
        if self.mmu_unit.filament_always_gripped:
            self.mmu.log_debug(msg)
        else:
            self.mmu.log_info(msg)

        if self.active: return

        # Enable sync feedback
        self.active = True
        self.new_autotuned_rd = None

        # Throw away current autotune info and reset rd
        self._reset_controller(eventtime)

        # Turn on extruder movement events
        self.mmu_unit.extruder_monitor().register_callback(self._handle_extruder_movement, self.p.sync_feedback_extrude_threshold)


    def _handle_mmu_unsynced(self, eventtime=None):
        """
        Event indicating that gear stepper has been unsynced from extruder
        """
        # Ignore event if not for this unit
        if not self.mmu_unit.manages_gate(self.mmu.gate_selected): return

        # Ahead of the early return below: a boosted stepper has to come back down even when the
        # feature was switched off while it was boosted, or it stays high for the rest of the print
        self._invalidate_tangle_prevention("unsynced")

        # The feature may have been switched off while the gear was synced: the gear unsyncing still
        # ends what was active, or a later reset would be taken for one of a synced gear
        if not (self.mmu.is_enabled and self.active): return
        if eventtime is None: eventtime = self.mmu.reactor.monotonic()

        msg = "MmuSyncFeedback: Unsynced MMU from extruder%s" % (" (sync feedback deactivated)" if self.p.sync_feedback_enabled else "")
        if self.mmu_unit.filament_always_gripped:
            self.mmu.log_debug(msg)
        else:
            self.mmu.log_info(msg)

        self.save_autotuned_rd()

        # Deactivate sync feedback
        self.active = False

        # Reset tangle prevention state and restore current if boosted
        self._reset_tangle_prevention(eventtime)

        # Restore default (last tuned) rotation distance in case it wasn't "autotune-saved" above.
        # This snaps rd outside the scheduler so invalidate its memory
        self.mmu_unit.calibrator.restore_gear_rd()
        self._invalidate_rd_scheduler()

        # Optional but let's turn off extruder movement events
        self.mmu_unit.extruder_monitor().remove_callback(self._handle_extruder_movement)


    def save_autotuned_rd(self):
        if not (self.mmu.is_enabled and self.p.sync_feedback_enabled and self.active): return
        if not self.mmu_unit.manages_gate(self.mmu.gate_selected): return
        if self.new_autotuned_rd is not None:
            self.mmu_unit.calibrator.note_rd_telemetry(self.mmu.gate_selected, self.new_autotuned_rd)
            self.new_autotuned_rd = None


    def _handle_gate_selected(self, gate, prev_gate):
        """
        On gate swap the calibrator snaps the stepper to the new gate's calibrated rd
        outside the scheduler (incl. type-B swaps that keep sync active), so invalidate.
        Log handle is left to the controller's reset()/_init_log() to close+reopen.
        """
        if not self.mmu_unit.has_buffer(): return
        self._invalidate_rd_scheduler()
        self.rd_correction = 0.
        self._rd_start = None # Until the controller is reset for the new gate

        # Usually a no-op because the unsync ahead of the gate change already restored, but it
        # covers the paths where that handler bails early (feature toggled off mid-boost)
        self._invalidate_tangle_prevention("gate change")


    def _handle_extruder_movement(self, eventtime, move):
        """
        Event call when extruder has moved more than threshold. This also allows for
        periodic rotation_distance adjustment, autotune and flowguard checking.

        Keeps the ExtruderMonitor timer body short by capturing the coherent
        (move, state) pair and deferring the heavy EKF/FlowGuard/rd work to _do_update().
        """
        if not (self.mmu.is_enabled and self.p.sync_feedback_enabled and self.active): return
        if eventtime is None: eventtime = self.mmu.reactor.monotonic()

        self.mmu.log_trace("MmuSyncFeedback: Extruder movement event, move=%.1f" % move)

        # Read sensor state now so (move, state) stays coherent if the deferred update lags
        state = self._get_sensor_state()
        self.mmu.reactor.register_callback(
            lambda pt, et=eventtime, m=move, s=state: self._do_update(et, m, s))


    def _do_update(self, eventtime, move, state):
        """
        Deferred worker for _handle_extruder_movement. Re-checks gating since state
        may have changed between scheduling and execution (e.g. unsync or reset)
        """
        if not (self.mmu.is_enabled and self.p.sync_feedback_enabled and self.active): return
        if self.ctrl is None: return
        status = self.ctrl.update(eventtime, move, state)
        self._process_status(eventtime, status)


    def _schedule_rd_update(self, rd):
        """
        Defer a gear stepper rd change to the printer toolhead's lookahead queue so it
        lands between moves rather than mutating step_dist on an actively-stepping stepper.
        Coalesces to the latest target with a single outstanding callback; fires
        synchronously when the lookahead queue is empty (responsive when not printing)
        """
        self._pending_rd = rd
        if self._rd_cb_scheduled:
            return
        self._rd_cb_scheduled = True
        try:
            self.mmu.toolhead.register_lookahead_callback(self._apply_pending_rd)
        except Exception:
            # Toolhead refused the callback; apply directly to keep model and stepper synced
            self._rd_cb_scheduled = False
            target = self._pending_rd
            self._pending_rd = None
            if target is not None:
                self.mmu_unit.calibrator.apply_gear_rd(target)


    def _apply_pending_rd(self, print_time):
        """
        Lookahead callback that mutates the stepper's rd, sequenced with extruder
        motion. Consumes the latest coalesced target.
        """
        target = self._pending_rd
        self._pending_rd = None
        self._rd_cb_scheduled = False
        if target is None:
            return
        # Skip if sync-feedback was turned off since scheduling (unsync restores rd itself)
        if not (self.mmu.is_enabled and self.active):
            return
        self.mmu_unit.calibrator.apply_gear_rd(target)


    def _handle_sync_feedback(self, eventtime, state):
        """
        Event call when sync-feedback discrete state changes.
        'state' should be -1 (tension), 0 (neutral), 1 (compressed)
        or can be a proportional float value between -1.0 and 1.0
        """
        # Ignore event if not for this unit
        if not self.mmu_unit.manages_gate(self.mmu.gate_selected): return

        if not (self.mmu.is_enabled and self.p.sync_feedback_enabled and self.active): return
        if eventtime is None: eventtime = self.mmu.reactor.monotonic()

        msg = "MmuSyncFeedback: Sync state changed to %s" % (self.get_sync_feedback_string(state))
        if self.mmu_unit.filament_always_gripped:
            self.mmu.log_debug(msg)
        else:
            self.mmu.log_info(msg)

        move = self.mmu_unit.extruder_monitor().get_and_reset_accumulated(self._handle_extruder_movement)
        status = self.ctrl.update(eventtime, move, state)
        self._process_status(eventtime, status)


    def _process_status(self, eventtime, status):
        """
        Common logic to process the rotation distance recommendations of the sync controller
        """
        output = status['output']
        if self.flowguard_active and status.get('input', {}).get('d_mm'):
            self._moved_since_reset = True

        # Handle estimated sensor position
        self.estimated_state = output['sensor_ui']

        # Handle flowguard trip
        self.flowguard_status = dict(output['flowguard'])
        self.flowguard_status['enabled'] = bool(self.p.flowguard_enabled)
        f_trigger = self.flowguard_status.get('trigger', None)
        f_reason = self.flowguard_status.get('reason', "")
        # Worked out before anything is recorded, so that an update recorded as a trip (below, ahead
        # of the pause) carries the flow rate and correction of its own rotation distances
        rd_current, rd_tuned = output['rd_current'], output['rd_tuned']
        # Proportional sensor (with autotune) allows for estimation of flow rate!
        if self.mmu.sensor_manager.has_sensor(SENSOR_PROPORTIONAL):
            # if rd_current > rd_true then flowrate must be reduced
            self.flow_rate = round(min(1.0, (rd_tuned / rd_current)) * 100., 2)
            # Autotune adopts a slip that is already there when it settles (first minutes after
            # sync) as gear calibration, and the value above then reads 100. Against the calibrated
            # rd the slip stays visible from the start, at the price of any calibration error.
            # Not capped: above 100 the gear feeds less than calibrated (gear slip, spool drag)
            if self._rd_start:
                self.flow_rate_calibrated = round((self._rd_start / rd_current) * 100., 2)

        if self._rd_start:
            self.rd_correction = round((rd_tuned - self._rd_start) / self._rd_start * 100., 2)

        # As it was for this update: a trip turns FlowGuard off
        watching = bool(self.flowguard_active and self.flowguard_status.get('active'))
        recorded = False
        if f_trigger:
            if self.p.flowguard_enabled and self.flowguard_active:
                self.mmu.log_error("FlowGuard detected a %s.\nReason for trip: %s" % (f_trigger, f_reason))
                # Recorded before it is acted on: the pause that follows may not return until the
                # print is resumed, and the update that tripped is the one a graph most needs
                self._telemetry_update(status, watching, tripped=True)
                recorded = True

                # Pick most appropriate sensor to assign event to (primarily for optics)
                has_tension, has_compression, has_proportional = self.get_active_sensors()

                if has_proportional:
                    sensor_key = SENSOR_PROPORTIONAL
                elif has_compression and not has_tension:
                    sensor_key = SENSOR_COMPRESSION
                elif has_tension and not has_compression:
                    sensor_key = SENSOR_TENSION
                elif f_trigger == "clog":
                    sensor_key = SENSOR_COMPRESSION
                else: # "tangle"
                    sensor_key = SENSOR_TENSION
                sm = self.mmu.sensor_manager
                sensor = sm.get_sensor_obj(sensor_key)

                if sensor is not None and sensor.runout_helper.sensor_enabled:
                    self.mmu.flowguard_trip_reason = f_reason
                    self.flowguard_trip = {'trigger': f_trigger, 'reason': f_reason, 'source': 'buffer'}
                    sensor.runout_helper.note_clog_tangle(f_trigger)
                elif sensor is not None:
                    self.mmu.log_debug(
                        "FlowGuard %s trigger on '%s' suppressed: sensor is disabled" % (f_trigger, sensor_key))
                self.deactivate_flowguard(eventtime)
            else:
                self.mmu.log_debug("FlowGuard detected a %s, but handling is disabled.\nReason for trip: %s" % (f_trigger, f_reason))
                self.ctrl.flowguard.reset() # Prevent repetitive messages

        # Handle new autotune suggestions
        autotune = output['autotune']
        rd = autotune.get('rd', None)
        note = autotune.get('note', None)
        save = autotune.get('save', None)
        if rd is not None:
            msg = "MmuSyncFeedback: Autotune suggested new operational reference rd: %.4f\n%s" % (rd, note)
            if save:
                self.new_autotuned_rd = rd # Only persist confident suggestions
            self.mmu.log_debug(msg)

        # Update gear stepper rd, subject to a fractional dead-band against the last
        # committed rd. Drops sub-0.3% EKF chatter; sustained drift still accumulates
        # and crosses the band, and the controller's envelope clamp bounds both sides.
        rd_current, rd_prev, rd_tuned = output['rd_current'], output['rd_prev'], output['rd_tuned']
        if rd_current != rd_prev:
            # Controller model moved; whether it reaches the stepper is gated below
            self.mmu.log_debug("MmuSyncFeedback: Recalculated rotation distance for gate %d from %.4f to %.4f" % (self.mmu.gate_selected, rd_prev, rd_current))
            last = self._last_scheduled_rd
            # First tick after activation/reset (last is None): always schedule
            if last is None or last == 0.0 or abs(rd_current - last) / abs(last) > self._rd_deadband_frac:
                # Dead-band fired: log accumulated delta since last commit (what crossed the band)
                if last is None or last == 0.0:
                    self.mmu.log_debug("MmuSyncFeedback: Altered rotation distance for gate %d to %.4f (initial)" % (self.mmu.gate_selected, rd_current))
                else:
                    delta = rd_current - last
                    frac_pct = abs(delta) / abs(last) * 100.0
                    self.mmu.log_debug("MmuSyncFeedback: Altered rotation distance for gate %d from %.4f to %.4f (delta %+.4f, %.2f%%)" % (self.mmu.gate_selected, last, rd_current, delta, frac_pct))
                self._last_scheduled_rd = rd_current
                self._schedule_rd_update(rd_current) # Defer to lookahead callback (lands between moves)

        # Tangle prevention: boost gear current on high tension (spool resistance)
        self._check_tangle_prevention(eventtime)

        if not recorded:
            self._telemetry_update(status, watching)


    def _reset_controller(self, eventtime, hard_reset=True, announce=True):
        """
        hard_reset: Completely reset sync-feedback: throw away autotune info, reset rd to
                    last calibrated value. Typically called when handling sync but also can
                    be explicitly called but MMU_SYNC_FEEDBACK command
        soft_reset: Rebase sync-feedback to last autotuned value. Typically called when
                    resuming flowguard (after some activity we want to exclude from tuning)
        announce:   Record the reset in telemetry as the start of a new run. False where the
                    controller only re-reads the sensor within the run it is already in
        """
        # Allow dynamic changing of effective "sensor type" based on currently enabled sensors
        self.ctrl.cfg.sensor_type = self._get_sensor_type()

        # Reset controller with initial rd and sensor reading (will also reset flowguard and autotune on hard_reset)
        starting_state = self._get_sensor_state()
        self.estimated_state = starting_state
        if hard_reset:
            rd_start = self.mmu_unit.calibrator.get_gear_rd()
            self._rd_start = rd_start
        else:
            rd_start = self.ctrl.autotune.get_rec_rd()
        # Fresh controller state: invalidate so a stale queued lookahead callback
        # can't apply an out-of-date target after activation
        self._invalidate_rd_scheduler()
        status = self.ctrl.reset(eventtime, rd_start, starting_state, hard_reset=hard_reset)
        if announce:
            self._telemetry_note_reset(rd_start, hard_reset)
        self._process_status(eventtime, status) # May adjust rotation_distance
        self._moved_since_reset = False


    # Telemetry of the controller. Each update is kept in memory as a row of numbers, which costs no
    # JSON, no file and no read of the MMU's state, and is put in the motion telemetry stream only
    # while something is listening to it (see telemetry/README.md)

    def _telemetry_note_reset(self, rd_start, hard_reset):
        """The controller has been reset: the update that follows is the first after it."""
        cfg = self.ctrl.cfg
        self._telemetry_reset = dict(
            unit=self.mmu_unit.name, gate=self.mmu.gate_selected, tool=self.mmu.tool_selected, hard=bool(hard_reset),
            columns=self._telemetry_columns(), rd_start=_number(rd_start), sensor_type=cfg.sensor_type,
            twolevel_active=bool(self.ctrl.twolevel_active), buffer_range_mm=_number(cfg.buffer_range_mm),
            buffer_max_range_mm=_number(cfg.buffer_max_range_mm), flowguard_max_relief=_number(cfg.flowguard_relief_mm))
        if self.mmu_unit.has_encoder():
            self._telemetry_reset['encoder'] = self._telemetry_encoder_header()
        self._telemetry_reset_pending = True
        telemetry = self.mmu.movement_telemetry
        if telemetry.listeners:
            telemetry.sync_feedback('sync_feedback_reset', self.mmu.reactor.monotonic(), **self._telemetry_reset)


    def _telemetry_update(self, status, watching, tripped=False):
        """Keep one update of the controller, and send it to whoever is listening. `watching` is
        whether FlowGuard was active for it, and `tripped` whether it is being acted on as a trip:
        a trigger that FlowGuard is not handling is not one."""
        output, given = status['output'], status.get('input', {})
        flowguard, autotune = output['flowguard'], output['autotune']
        numbers = [_number(value) for value in (
            given.get('d_mm'), given.get('sensor'), output.get('sensor_ui'), output.get('rd_current'),
            output.get('rd_tuned'), output.get('rd_target'), output.get('rd_ref'), output.get('x_est'),
            output.get('c_est'), flowguard.get('level'), flowguard.get('max_clog'), flowguard.get('max_tangle'),
            flowguard.get('relief_headroom'), watching,
            self.flow_rate, self.rd_correction)] + self._telemetry_encoder()
        marks = None
        if autotune.get('rd') is not None:
            marks = dict(autotune=dict(rd=_number(autotune['rd']), note=str(autotune.get('note') or ''),
                                       save=bool(autotune.get('save'))))
        if output.get('rd_note'):
            marks = dict(marks or {}, rd_note=str(output['rd_note']))
        if tripped and flowguard.get('trigger'):
            marks = dict(marks or {}, trigger=str(flowguard['trigger']), reason=str(flowguard.get('reason') or ''))
        now = self.mmu.reactor.monotonic()
        gate = self.mmu.gate_selected
        self._telemetry_history.append((now, gate, numbers, marks, self._telemetry_reset, self._telemetry_reset_pending))
        self._telemetry_reset_pending = False
        telemetry = self.mmu.movement_telemetry
        if telemetry.listeners:
            telemetry.sync_feedback('sync_feedback', now, unit=self.mmu_unit.name, gate=gate, v=numbers, **(marks or {}))


    def _telemetry_columns(self):
        """What an update's numbers are, in order: the controller's, then the encoder's where the unit has
        one. A unit with an encoder and no buffer has no controller: its updates are the extruder's
        movement and the encoder's numbers."""
        u = self.mmu_unit
        own = list(TELEMETRY_COLUMNS) if u.has_buffer() or not u.has_encoder() else ['d_mm']
        return own + (list(TELEMETRY_ENCODER_COLUMNS) if u.has_encoder() else [])


    def _telemetry_encoder_header(self):
        encoder = self.mmu_unit.encoder
        return dict(name=encoder.name, desired_headroom=_number(encoder.desired_headroom),
                    detection_mode=int(self.p.flowguard_encoder_mode))


    # A unit with an encoder and no buffer has no controller whose updates could carry the encoder's
    # clog detection, so it makes updates of its own: on the same extruder movement event the
    # controller is updated on, and so no more often, and only while its detection is armed

    def telemetry_print_started(self):
        """A print began: its first arming begins a run, whichever gate the last print ended on."""
        self._telemetry_encoder_gate = None


    def telemetry_encoder_changed(self):
        """The encoder's detection was armed or disarmed where this unit was not asked to (a change of
        flowguard_encoder_mode goes to the encoder): the recording follows it."""
        u = self.mmu_unit
        if u.has_buffer() or not u.has_encoder():
            return
        if u.encoder.active_mmu_unit is u and u.encoder.is_flowguard_enabled():
            if not (self._telemetry_encoder_watching or self._telemetry_encoder_waiting):
                self._telemetry_encoder_armed()
        else:
            self._telemetry_encoder_disarmed()


    def _telemetry_encoder_armed(self):
        """The encoder's detection was armed for the selected gate: a reset says what the updates
        are, `hard` where the gate is another than it last watched, and one update says how it starts.
        A print arms it before it is printing, and the encoder detects nothing until then, so that
        waits for the print: its first update then says the detection is active, as it is."""
        u = self.mmu_unit
        if u.has_buffer() or not u.has_encoder():
            return
        self._telemetry_encoder_release()
        if self._telemetry_encoder_watching:
            if self.mmu.gate_selected == self._telemetry_encoder_gate:
                return
            # Another gate with detection still armed (an encoder per gate): what follows is another
            # wheel's, so the run ends here, with no last update, which would be read from the new one
            self._telemetry_encoder_disarmed(update=False)
        if not u.encoder.active:
            self._telemetry_encoder_waiting = True
            return
        self._telemetry_encoder_waiting = False
        gate = self.mmu.gate_selected
        self._telemetry_reset = dict(
            unit=u.name, gate=gate, tool=self.mmu.tool_selected, hard=gate != self._telemetry_encoder_gate,
            columns=self._telemetry_columns(), encoder=self._telemetry_encoder_header())
        self._telemetry_encoder_gate = gate
        self._telemetry_reset_pending = True
        telemetry = self.mmu.movement_telemetry
        if telemetry.listeners:
            telemetry.sync_feedback('sync_feedback_reset', self.mmu.reactor.monotonic(), **self._telemetry_reset)
        self._telemetry_encoder_update(0.)
        self._telemetry_encoder_watching = True
        u.extruder_monitor().register_callback(self._handle_encoder_movement, self.p.sync_feedback_extrude_threshold)


    def _telemetry_encoder_disarmed(self, update=True):
        """The encoder's detection was disarmed: no more updates, after one that says so with the
        movement since the last."""
        self._telemetry_encoder_waiting = False
        if not self._telemetry_encoder_watching:
            return
        self._telemetry_encoder_watching = False
        monitor = self.mmu_unit.extruder_monitor()
        try:
            moved = monitor.get_and_reset_accumulated(self._handle_encoder_movement)
        except KeyError:
            moved = 0.
        monitor.remove_callback(self._handle_encoder_movement)
        if update and self._telemetry_encoder_hold:
            # With the encoder's numbers as they are now: it may be armed again before this is made
            self._telemetry_encoder_held = (moved, self._telemetry_encoder())
        elif update:
            self._telemetry_encoder_update(moved)


    @contextlib.contextmanager
    def telemetry_encoder_trip_scope(self, expected):
        """A runout is being handled, raised by the encoder where `expected`. The handler disarms the
        encoder before it knows what the runout is, and the update that says so is held until the trip
        is marked, so that the trip comes first, of an encoder that is still said to be watching. It is
        made at the latest when the encoder is armed again or the handler is done."""
        self._telemetry_encoder_hold = bool(expected)
        try:
            yield
        finally:
            self._telemetry_encoder_release()


    def _telemetry_encoder_release(self):
        """The disarming update that was held, if there is one, is made now."""
        self._telemetry_encoder_hold = False
        held, self._telemetry_encoder_held = self._telemetry_encoder_held, None
        if held is not None:
            self._telemetry_encoder_update(held[0], None, held[1])


    def _telemetry_encoder_printing(self):
        """The print is printing: what was armed before it is recorded from now."""
        u = self.mmu_unit
        if self._telemetry_encoder_waiting and u.has_encoder():
            if u.encoder.active_mmu_unit is u and u.encoder.is_flowguard_enabled():
                self._telemetry_encoder_armed()
            else:
                self._telemetry_encoder_waiting = False


    def _handle_encoder_movement(self, eventtime, move):
        if self._telemetry_encoder_watching:
            self._telemetry_encoder_update(move)


    def _telemetry_encoder_update(self, move, marks=None, encoder=None):
        numbers = [_number(move)] + (self._telemetry_encoder() if encoder is None else encoder)
        now = self.mmu.reactor.monotonic()
        gate = self.mmu.gate_selected
        self._telemetry_history.append((now, gate, numbers, marks, self._telemetry_reset, self._telemetry_reset_pending))
        self._telemetry_reset_pending = False
        telemetry = self.mmu.movement_telemetry
        if telemetry.listeners:
            telemetry.sync_feedback('sync_feedback', now, unit=self.mmu_unit.name, gate=gate, v=numbers, **(marks or {}))


    def _telemetry_encoder(self):
        """The encoder's clog detection now, for a unit that has one: read here, when the controller
        updates, and never from the encoder's own timer, so it adds no update to the stream. An encoder
        that is another unit's for now (a shared one) says nothing of this unit."""
        u = self.mmu_unit
        if not u.has_encoder():
            return []
        encoder = u.encoder
        if encoder.active_mmu_unit is not u:
            return [None, None, None, None, 0]
        return [_number(value) for value in encoder.get_telemetry()]


    def telemetry_encoder_trip(self, trigger, reason):
        """The encoder's clog detection fired, and what it was judged to be: marked on an update of its
        own, since the controller makes none for it. The controller's numbers are those of its last
        update, with no movement. Each detector is said as it was when the encoder tripped, as on an
        update the controller trips on: the handler that calls this has turned FlowGuard off by then,
        and the encoder, which was watching or it could not have fired, would say that it is not. An
        encoder with no buffer makes an update of its own when it is disarmed: the handler holds that
        (`telemetry_encoder_trip_scope`), the trip carries its movement, and it follows the trip.
        A clog is also held for status, as a buffer's trip is, with the detector it was. A runout is
        not: it is no trip of FlowGuard's, and the print may carry on from another gate."""
        if not self.mmu_unit.has_encoder():
            return
        if trigger == 'clog':
            self.flowguard_trip = {'trigger': str(trigger), 'reason': str(reason), 'source': 'encoder'}
        if not self._telemetry_history:
            return
        marks = dict(trigger=str(trigger), reason=str(reason), source='encoder')
        encoder = self._telemetry_encoder()
        if encoder[0] is not None:
            encoder[-1] = 1
        if not self.mmu_unit.has_buffer():
            held, self._telemetry_encoder_held = self._telemetry_encoder_held, None
            self._telemetry_encoder_update(held[0] if held else 0., marks, encoder)
            if held:
                self._telemetry_encoder_update(0., None, held[1])
            return
        numbers = list(self._telemetry_history[-1][2])
        numbers[TELEMETRY_COLUMNS.index('d_mm')] = 0.
        numbers[len(TELEMETRY_COLUMNS):] = encoder
        now = self.mmu.reactor.monotonic()
        gate = self.mmu.gate_selected
        self._telemetry_history.append((now, gate, numbers, marks, self._telemetry_reset, self._telemetry_reset_pending))
        self._telemetry_reset_pending = False
        telemetry = self.mmu.movement_telemetry
        if telemetry.listeners:
            telemetry.sync_feedback('sync_feedback', now, unit=self.mmu_unit.name, gate=gate, v=numbers, **marks)


    def _telemetry_flowguard(self):
        """FlowGuard was turned on or off: said between updates, which each say it too."""
        changed = self.flowguard_active != self._telemetry_flowguard_active
        self._telemetry_flowguard_active = self.flowguard_active
        telemetry = self.mmu.movement_telemetry
        if changed and telemetry.listeners and self.mmu_unit.has_buffer():
            telemetry.sync_feedback('flowguard', self.mmu.reactor.monotonic(), unit=self.mmu_unit.name,
                                    gate=self.mmu.gate_selected, active=bool(self.flowguard_active))


    def telemetry_history(self, skip=0, described=True):
        """The updates kept, less the newest `skip` of them, for a telemetry consumer that was not
        listening when they were made: rows of [time, gate, numbers...], the resets among them by the
        row each came before (the first row's too, so its run is described), and the marks by row.
        The skipped updates reach the consumer as records. Unless `described`, no reset record goes
        ahead of the first of them, so the reset it runs under is given here, at the row after the
        last, where these rows do not already say it. None if there is nothing to say."""
        rows, resets, marks = [], [], []
        kept = len(self._telemetry_history) - skip
        for timestamp, gate, numbers, mark, reset, first in self._telemetry_history:
            if len(rows) >= kept:
                if not described and reset is not None and (first or not rows):
                    resets.append(dict(reset, row=len(rows)))
                break
            if reset is not None and (first or not rows):
                resets.append(dict(reset, row=len(rows)))
            if mark:
                marks.append(dict(mark, row=len(rows)))
            rows.append([timestamp, gate] + numbers)
        if not rows and not resets:
            return None
        return dict(unit=self.mmu_unit.name, columns=self._telemetry_columns(), rows=rows, resets=resets, marks=marks)


    def _init_controller(self):
        """
        The controller logic is in a completely standalone module for simulation
        and debugging purposes so instantiate it here with current config
        Returns: the SyncController object
        """
        rd_start = self.mmu_unit.calibrator.get_gear_rd(self.mmu_unit.first_gate) # Any RD is ok for startup
        cfg = SyncControllerConfig(
            buffer_range_mm = self.mmu_unit.buffer.buffer_range,
            buffer_max_range_mm = self.mmu_unit.buffer.buffer_maxrange,
            sensor_type = self._get_sensor_type(),
            use_twolevel_for_type_p = self.p.sync_feedback_force_twolevel,
            rd_start = rd_start,
            rd_twolevel_speed_multiplier = self.p.sync_feedback_speed_multiplier / 100.,
            rd_twolevel_boost_multiplier = self.p.sync_feedback_boost_multiplier / 100.,
            flowguard_relief_mm = self.p.flowguard_max_relief,
        )
        # EKF "extreme" threshold tracks the analog sensor trigger point (type-P only)
        if self.mmu_unit.buffer.proportional_sensor:
            cfg.flowguard_extreme_threshold = self.mmu_unit.buffer.proportional_sensor.analog_sensor_threshold
        self.ctrl = SyncController(cfg)
        return self.ctrl


    def apply_flowguard_tuning(self):
        """
        Push live FlowGuard tuning to a running controller so MMU_TEST_CONFIG
        changes take effect immediately without a controller reset.
        """
        if not self.mmu_unit.has_buffer() or self.ctrl is None: return
        self.ctrl.cfg.flowguard_relief_mm = self.p.flowguard_max_relief


    def apply_twolevel_tuning(self):
        """
        Push live twolevel speed/boost multipliers to a running controller so
        MMU_TEST_CONFIG changes take effect immediately without a controller reset.
        """
        if not self.mmu_unit.has_buffer() or self.ctrl is None: return
        self.ctrl.cfg.rd_twolevel_speed_multiplier = self.p.sync_feedback_speed_multiplier / 100.
        self.ctrl.cfg.rd_twolevel_boost_multiplier = self.p.sync_feedback_boost_multiplier / 100.
        self.ctrl.apply_twolevel_tuning()


    def apply_extrude_threshold(self):
        """
        Re-register the extruder movement callback so a changed
        sync_feedback_extrude_threshold takes effect immediately while active.
        """
        if not self.mmu_unit.has_buffer() or not self.active: return
        self.mmu_unit.extruder_monitor().register_callback(self._handle_extruder_movement, self.p.sync_feedback_extrude_threshold)


    def config_flowguard_feature(self, enable):
        if not self.mmu_unit.has_buffer(): return
        if enable:
            self.mmu.log_info("FlowGuard monitoring feature %senabled" % ("already " if self.p.flowguard_enabled else ""))
            if not self.p.flowguard_enabled:
                self.p.flowguard_enabled = True
                if self.ctrl:
                    self.ctrl.flowguard.reset()
        else:
            self.mmu.log_info("FlowGuard monitoring feature %sdisabled" % ("already " if not self.p.flowguard_enabled else ""))
            self.p.flowguard_enabled = False


    def _get_sync_bias_raw(self):
        return float(self._get_sensor_state())


    def _get_sync_bias_modelled(self):
        if self.mmu.is_enabled and self.p.sync_feedback_enabled and self.active and self.mmu.is_printing():
            # This is a better representation for UI when the controller is active
            return self.estimated_state
        else:
            # Otherwise return the real state
            return float(self._get_sensor_state())


    def _get_sensor_state(self, use_virtual_threshold=False):
        """
        Get current tension state based on current sensor feedback.
        Arg 'use_virtual_threshold' forces a discrete {-1, 0, 1) output even from proportional sensor
        Returns float in range [-1.0 .. 1.0] for proportional, {-1, 0, 1) for switch
        """
        sm = self.mmu.sensor_manager
        has_proportional   = sm.has_sensor(SENSOR_PROPORTIONAL)
        if has_proportional and not use_virtual_threshold:
            sensor = sm.get_sensor_obj(SENSOR_PROPORTIONAL)
            return sensor.get_status(0).get('value', 0.)

        tension_active     = sm.check_sensor(SENSOR_TENSION)
        compression_active = sm.check_sensor(SENSOR_COMPRESSION)

        if tension_active == compression_active:
            ss = SF_STATE_NEUTRAL
        elif compression_active:
            ss = SF_STATE_COMPRESSION
        elif tension_active:
            ss = SF_STATE_TENSION
        else:
            ss = SF_STATE_NEUTRAL
        return ss


    def _get_sensor_type(self):
        """
        Return symbolic sensor type based on current active sensors
          "P" => proportional z ∈ [-1, +1]; enables EKF
          "D" => discrete dual-switch z ∈ {-1,0,+1}; Optional EKF
          "CO" => compression-only switch z ∈ {0,+1}
          "TO" => tension_only switch z ∈ {-1,0}
        """
        has_tension, has_compression, has_proportional = self.get_active_sensors()
        return (
            "P" if has_proportional
            else "D" if has_compression and has_tension
            else "CO" if has_compression
            else "TO" if has_tension
            else "Unknown"
        )


    def _adjust_filament_tension_switch(self, use_gear_motor=True, max_move=None):
        """
        Helper to relax filament tension using the sync-feedback buffer. This can be performed either with the
        gear motor (default) or extruder motor (which is also good as an extruder loading check)
        Returns distance moved and whether operation was successful and neutral was found (or None if not performed)
        """
        fhomed = None
        actual = 0.

        state = self._get_sensor_state()
        if state == SF_STATE_NEUTRAL:
            return actual, True

        has_tension, has_compression, _ = self.get_active_sensors()
        if not (has_tension or has_compression):
            self.mmu.log_debug("No active sync feedback sensors; cannot adjust filament tension")
            return actual, fhomed

        max_move = max_move or self.mmu_unit.buffer.buffer_maxrange
        self.mmu.log_debug("Monitoring extruder entrance transition for up to %.1fmm..." % max_move)

        motor = "gear" if use_gear_motor else "extruder"
        speed = min(self.mmu_unit.p.gear_homing_speed, self.mmu.p.extruder_homing_speed) # Keep this tension adjustment slow

        # Determine direction based on state and motor type
        # Note that if buffer_range is 0, it implies
        # special case where neutral point overlaps both sensors
        if state == SF_STATE_COMPRESSION:
            self.mmu.log_debug("Relaxing filament compression")
            direction = -1 if use_gear_motor else 1

            if self.mmu_unit.buffer.buffer_range == 0:
                msg = "Homing to tension sensor"
                sensor = SENSOR_TENSION
                homing_dir = 1
            elif has_compression:
                msg = "Reverse homing off compression sensor"
                sensor = SENSOR_COMPRESSION
                homing_dir = -1
            else:
                msg = "Homing to tension sensor"
                sensor = SENSOR_TENSION
                homing_dir = 1

        else:
            # Tension state
            self.mmu.log_debug("Relaxing filament tension")
            direction = 1 if use_gear_motor else -1

            if self.mmu_unit.buffer.buffer_range == 0:
                msg = "Homing to compression sensor"
                sensor = SENSOR_COMPRESSION
                homing_dir = 1
            elif has_tension:
                msg = "Reverse homing off tension sensor"
                sensor = SENSOR_TENSION
                homing_dir = -1
            else:
                msg = "Homing to compression sensor"
                sensor = SENSOR_COMPRESSION
                homing_dir = 1

        actual,fhomed,_,_ = self.mmu.move_filament(
            msg,
            max_move * direction,
            speed=speed,
            motor=motor,
            homing_move=homing_dir,
            endstop_name=sensor,
        )

        if fhomed and self.mmu_unit.buffer.buffer_range != 0:
            if use_gear_motor:
                # Move just a little more to find perfect neutral spot between sensors
                _,_,_,_ = self.mmu.move_filament("Centering sync feedback buffer", (self.mmu_unit.buffer.buffer_range * direction) / 2.)
        else:
            self.mmu.log_debug("Failed to reach neutral filament tension after moving %.1fmm" % max_move)

        return actual, fhomed


    def _adjust_filament_tension_proportional(self, target=0.0):
        """
        Helper to relax filament tension using the proportional sync-feedback buffer.
        'target' is the sensor state to settle at, default 0.0 (neutral).
        Returns: actual distance moved (mm), success bool
        """

        # nudge_mm:     per-move adjustment distance in mm (small feed or retract)
        # neutral_band: absolute value of proportional sensor reading considered "neutral".
        #               This can be loosely interpreted as a % over the max range of detection of the sensor.
        #               For example for a sensor with 14mm range, a 0.15 tolerance is approx 1.4mm either side of centre.
        # settle_time:  delay between moves to allow sensor feedback to update
        # timeout_s:    hard stop to avoid hanging if the sensor never clears
        neutral_band = 0.1
        settle_time  = 0.1
        timeout_s    = 10.0

        # Wait for all moves to clear
        self.mmu.movequeue_wait()

        # sanity-check parameters before doing anything
        # neutral band needs to have a non zero and non trivial value. Enforce 5% (0.05)
        # as the lower limit of acceptable neutral band tolerance.
        if neutral_band < 0.05:
            neutral_band = 0.05

        # Rail targets accept readings at or beyond the arrival threshold.
        target = max(-1.0, min(1.0, float(target)))
        at_rail = abs(target) >= 1.0 - neutral_band

        def arrived(state):
            if at_rail:
                return state <= target + neutral_band if target < 0. else state >= target - neutral_band
            return abs(state - target) <= neutral_band

        arrival_word = "neutral" if not target else "on target"
        if target:
            self.mmu.log_debug("Proportional adjust: targeting %.2f rather than neutral" % target)

        # maxrange is full end-to-end sensor span; use half as the per-side budget from neutral to either end
        maxrange_span_mm = float(self.mmu_unit.buffer.buffer_maxrange)
        if maxrange_span_mm <= 0.0:
            self.mmu.log_debug("Proportional adjust skipped: buffer maxrange <= 0")
            return 0., False
        per_side_budget_mm = 0.5 * maxrange_span_mm
        nudge_mm = per_side_budget_mm * neutral_band

        # Cap total nudge iterations to stay within the overall sensor range
        max_steps = int(math.ceil(maxrange_span_mm / nudge_mm))

        moved_total_mm   = 0.0  # total net distance moved during this adjustment
        moved_nudges_mm  = 0.0  # sum of all nudge moves
        moved_initial_mm = 0.0  # size of the initial proportional move (if any)
        steps            = 0    # total moves performed
        t_start          = self.mmu.reactor.monotonic()

        # --- Initial proportional correction ---
        # Negative sensor state = tension -> feed filament. positive sensor state = compression -> retract filament
        prop_state = self._get_sensor_state() # [-1..+1], 0 ≈ neutral
        if not arrived(prop_state):
            # Initial move distance as a proportion to how off centre we are based on the sensor readings.
            # this will get the sensor close but likely will need a few fine adjustments (nudges) to get it
            # within the centre range depending on how large the bowden tube slack is.
            initial_move_mm = -(prop_state - target) * per_side_budget_mm
            if abs(initial_move_mm) >= nudge_mm:
                self.mmu.move_filament(
                    "Proportional initial adjust - extruder load",
                    initial_move_mm, motor="gear", wait=True
                )
                moved_total_mm += initial_move_mm
                moved_initial_mm = initial_move_mm
                steps += 1
                try:
                    self.mmu.reactor.pause(settle_time)
                except Exception:
                    time.sleep(settle_time)

        # --- Check proportional sensor state after initial move and return if within neutral deadband ---
        prop_state = self._get_sensor_state()
        if arrived(prop_state):
            self.mmu.log_info(
                "Proportional adjust: %s after initial "
                "(nudge=%.2fmm, initial=%.2fmm, nudges=%.2fmm, total=%.2fmm, steps=%d, final_state=%.3f, success=yes)" %
                (arrival_word, nudge_mm, moved_initial_mm, moved_nudges_mm, moved_total_mm, steps, prop_state)
            )
            return moved_total_mm, True

        # --- Fine adjustment loop (nudges) ---
        while abs(moved_total_mm) < maxrange_span_mm and steps < max_steps:
            prop_state = self._get_sensor_state()
            # timeout safety: avoid hanging if the sensor never clears
            if (self.mmu.reactor.monotonic() - t_start) > timeout_s:
                self.mmu.log_info(
                    "Proportional adjust: timed out "
                    "(nudge=%.2fmm, initial=%.2fmm, nudges=%.2fmm, total=%.2fmm, steps=%d, final_state=%.3f)" %
                    (nudge_mm, moved_initial_mm, moved_nudges_mm, moved_total_mm, steps, prop_state)
                )
                return moved_total_mm, False

            if arrived(prop_state):
                # confirm neutral after a short wait
                try:
                    self.mmu.reactor.pause(settle_time)
                except Exception:
                    time.sleep(settle_time)
                prop_state = self._get_sensor_state()
                if arrived(prop_state):
                    break

            # Direction: below target -> feed forward; above target -> retract
            nudge_move_mm = nudge_mm if prop_state < target else -nudge_mm
            # don't exceed the end to end sensor span (maxrange_span_mm). Serves as "ultimate" failsafe.
            if abs(moved_total_mm + nudge_move_mm) >= maxrange_span_mm:
                self.mmu.log_info(
                    "Proportional adjust: aborted (exceeded buffer) "
                    "(nudge=%.2fmm, initial=%.2fmm, nudges=%.2fmm, total=%.2fmm, steps=%d, final_state=%.3f)" %
                    (nudge_mm, moved_initial_mm, moved_nudges_mm, moved_total_mm, steps, prop_state)
                )
                return moved_total_mm, False

            self.mmu.move_filament(
                "Proportional adjust - extruder load",
                nudge_move_mm, motor="gear", wait=True
            )
            moved_total_mm  += nudge_move_mm
            moved_nudges_mm += nudge_move_mm
            steps           += 1
            try:
                self.mmu.reactor.pause(settle_time)
            except Exception:
                time.sleep(settle_time)

        # Final check
        final_state = self._get_sensor_state()
        success = arrived(final_state)
        self.mmu.log_info(
            "Proportional adjust: complete "
            "(nudge=%.2fmm, initial=%.2fmm, nudges=%.2fmm, total=%.2fmm, steps=%d, final_state=%.3f, success=%s)" %
            (nudge_mm, moved_initial_mm, moved_nudges_mm, moved_total_mm, steps, final_state, "yes" if success else "no")
        )
        return moved_total_mm, success
