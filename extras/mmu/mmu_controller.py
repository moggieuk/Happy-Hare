# Happy Hare MMU Software
# Main module
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Main control class for any Klipper based MMU (includes filament gear(extruder) stepper control)
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#

import logging, sys, ast, random, time, contextlib, math, re, traceback

from itertools                  import repeat

# Klipper imports

# Happy Hare imports
from .mmu_constants             import *
from .mmu_logger                import MmuLogger
from .telemetry.movement        import MovementTelemetry
from .telemetry.api             import TelemetryAPI
from .telemetry.gcode           import GcodeExtrusionTelemetry
from .mmu_utils                 import MmuError, MmuColorUtils, is_kalico
from .mmu_sensor_manager        import MmuSensorManager
from .mmu_sensor_utils          import MmuRunoutHelper
from .mmu_led_manager           import MmuLedManager
from .mmu_filament_movement     import MmuFilamentMovement
from .mmu_print_state_machine   import MmuPrintStateMachine
from .mmu_gate_maps             import MmuGateMaps
from .mmu_td1                   import MmuTd1Bridge
from .mmu_nfc_arbiter           import MmuNfcFieldArbiter
from .mmu_dialog                import MmuErrorDialog
from .commands                  import COMMAND_REGISTRY
from .commands.mmu_base_command import *

# Main klipper module
class MmuController(MmuFilamentMovement):

    def __init__(self, config, mmu_machine):
        self.config = config
        self.mmu_machine = mmu_machine
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.movement_telemetry = MovementTelemetry(self.reactor)
        self.telemetry_api = TelemetryAPI(self)
        self.gcode_telemetry = GcodeExtrusionTelemetry(self)
        self.gcode = self.printer.lookup_object('gcode')
        self.gcode_move = self.printer.load_object(config, 'gcode_move')

        self.num_gates = self.mmu_machine.num_gates
        self.toolchange_purge_volume = 0.       # During toolchange, the total calculated purge volume
        self._slicer_purge_volume = 0.          # During toolchange, the slicer contributed part of purge volume
        self._material_purge_volume = 0.        # During toolchange, the material change contributed part of purge volume
        self._purge_residual_length = 0.        # During toolchange, the toolhead residual counted in purge volume
        self._purge_fragment_length = 0.        # During toolchange, the cut fragment counted in purge volume
        self._standalone_sync = False           # Used to indicate synced extruder intention whilst out of print
        self.klipper_idle_timeout = None        # Printer's own [idle_timeout], captured on connect
        self.homing = None                      # Active homing target for status subscribers
        self.hotend_off_time = None             # When the paused extruder's heater goes off, for status subscribers
        self.toolhead = None                    # Printer toolhead, looked up on connect
        self.config_changes = {}                # Runtime changes to configfile values: {section: {name: value}}
        self.bowden_start_pos = None            # If set then we can measure bowden progress
        self.extruder_progress_ref = None       # If set then we can measure extruder progress
        self.extruder_progress_held = None      # Filament end past the extruder gears (mm) when last measured
        self.step_unload_overshoot = 0.         # Handed from _MMU_STEP_UNLOAD_TOOLHEAD to _MMU_STEP_UNLOAD_BOWDEN
        self.step_unload_homing_buffer = 0.     # Handed from _MMU_STEP_UNLOAD_BOWDEN to _MMU_STEP_UNLOAD_GATE
        self.has_blobifier = False              # Post load purging macro (like BLOBIFIER)
        self.has_mmu_cutter = False             # Post unload cutting macro (like EREC)
        self.has_toolhead_cutter = False        # Form tip cutting macro (like _MMU_CUT_TIP)
        self._is_running_test = False           # True while running QA or soak tests
        self._commands_running = 0              # Depth of MMU commands under way
        self._gear_run_current_depth = 0        # Nesting depth of wrap_gear_current(), which locks out changes
        self.p = mmu_machine.params             # Shared Parameters shortcut

        self.kalico = is_kalico(self.printer)

        # Tool speed and extrusion multipliers
        self.tool_speed_multipliers     = [1.0] * self.num_gates # M220 record
        self.tool_extrusion_multipliers = [1.0] * self.num_gates # M221 record


        # Complete setup of other controller components ------------------------------------------------------

        self.logger         = MmuLogger(self)            # Handles console logging and separate file based log
        self.psm            = MmuPrintStateMachine(self) # Manages an augmented printer state machine
        self.led_manager    = MmuLedManager(self)        # Manages leds across all units
        self.sensor_manager = MmuSensorManager(self)     # Manages sensors across all units
        self.gate_maps      = MmuGateMaps(self)          # Gate map / TTG map / EndlessSpool state
        self.td1            = MmuTd1Bridge(self)   # Moonraker transport for every TD-1 scanner
        self.nfc_arbiter    = MmuNfcFieldArbiter(self)   # NFC "noisy neighbor" field arbitration
        self.error_dialog   = MmuErrorDialog(self)       # Pop-up dialog in Mainsail/Fluidd/KlipperScreen when MMU pauses


        # Register GCODE commands ---------------------------------------------------------------------------

        for name, cls in sorted(COMMAND_REGISTRY.items()):
            try:
                cls(self)
            except Exception:
                raise self.config.error(f"Failed to register command class: {name}")


        # Bootup tasks --------------------------------------------------------------------------------------

        # Scheduled as regular gcode command to ensure everything is ready prior to running
        self.gcode.register_command('__MMU_BOOTUP', self.cmd_MMU_BOOTUP, desc = self.cmd_MMU_BOOTUP_help)


        # Apply Klipper hacks -------------------------------------------------------------------------------

        if self.p.update_trsync: # Timer too close mitigation
            try:
                import mcu
                mcu.TRSYNC_TIMEOUT = max(mcu.TRSYNC_TIMEOUT, 0.05)
            except Exception as e:
                self.log_error("Unable to update TRSYNC_TIMEOUT: %s" % str(e))

        if self.p.update_bit_max_time: # Neopixel update error mitigation
            try:
                from extras import neopixel
                neopixel.BIT_MAX_TIME = max(neopixel.BIT_MAX_TIME, 0.000030)
            except Exception as e:
                self.log_error("Unable to update BIT_MAX_TIME: %s" % str(e))

        if self.p.update_aht10_commands: # Command set of AHT10 (on ViViD) for older klipper versions
            try:
                from extras import aht10
                aht10.AHT10_COMMANDS = {
                    'INIT'    :[0xBE, 0x08, 0x00],
                    'MEASURE' :[0xAC, 0x33, 0x00],
                    'RESET'   :[0xBE, 0x08, 0x00]
                }
            except Exception as e:
                self.log_error("Unable to update AHT10_COMMANDS: %s" % str(e))


        # Initialize state and statistics variables
        self.reinit()
        self._reset_statistics()
        self.counters = {}

        # Event handlers
        self.printer.register_event_handler('klippy:connect', self.handle_connect)
        self.printer.register_event_handler('klippy:disconnect', self.handle_disconnect)
        self.printer.register_event_handler('klippy:ready', self.handle_ready)
        self.printer.register_event_handler('mmu:unit_selected', self._handle_unit_selected)
        self.printer.register_event_handler('mmu:gate_selected', self._handle_gate_selected)


    def reinit(self):
        """
        Ensure clean state on initialization and after MMU enable/disable operation
        """
        self.td1.release()
        self.is_enabled = True      # Whether Happy Hare is enabled or not

        self.filament_monitoring_enabled = False
        # Bracket the last suspend window and the last time we started handling a runout. Together
        # these let a delayed runout callback be classified as stale or genuine (see MmuSensorRunoutCommand)
        self.runout_last_enable_time = self.runout_last_disable_time = \
            self.runout_last_handled_time = self.reactor.monotonic()
        self.is_handling_runout = False # True whilst handling a runout
        self.runout_sensor = None       # Kind of sensor that raised the runout being handled (see runout_sensor_kind())
        self.runout_gate = None         # Gate whose filament ran out
        self.runout_past_gear = True    # Whether that runout has left the filament end past the MMU gear
        self.runout_at_toolhead = []    # Extruder entry / toolhead sensors the filament end has been seen to pass
        self.runout_swapping = False    # True while an EndlessSpool swap started by the runout is under way
        self.unload_cut_fragment = 0.   # Tip cut fragment while the gcode unload sequence runs
        self.flowguard_trip_reason = None # Detail of the FlowGuard trip that raised the pending clog/tangle
        self.mmu_errors_handled = 0       # Counts handle_mmu_error() calls: a command that handles its own error raises nothing

        self.unit_selected = None       # Must not stay None, set when initial gate is set or in _load_persisted_state()
        self.tool_selected = self.gate_selected = TOOL_GATE_UNKNOWN
        self.last_preloaded_gate = TOOL_GATE_UNKNOWN # Gate MMU_PRELOAD most recently completed successfully
        self._last_tool = self._next_tool       = TOOL_GATE_UNKNOWN
        self._next_gate = None
        self._last_toolchange = "Unknown"

        self.calibrating = False        # True when calibrating
        self.bypass_filament = {}       # Bypass has no gate-map row so its filament attributes live here
        self.filament_pos = FILAMENT_POS_UNKNOWN
        self.extruder_progress_ref = self.extruder_progress_held = None
        self.filament_direction = DIRECTION_UNKNOWN
        self.action = ACTION_IDLE
        self._old_action = None
        self._clear_saved_toolhead_position()
        self._reset_job_statistics()
        self.form_tip_vars = None       # Current defaults of gcode variables for tip forming macro
        self.gate_maps.clear_slicer_tool_map()

        self.pending_spool_id = -1      # For automatic assignment of spool_id if set perhaps by rfid reader
        self.pending_tag = None         # (uid, metadata) staged from a shared NFC read, applied to the next gate
        self.pending_tag_source = None  # (unit index, deep read) of the staged tag, for status subscribers
        self.pending_spool_id_timeout = None # When (reactor time) whatever is pending is discarded, for status subscribers
        self.pending_measurement = None # TD/color staged from an off-path TD-1 read, applied to the next gate
        self.nfc_lookup_pending = False # A shared NFC reader UID lookup is in flight (guards further shared reads)
        self._nfc_led_unit = None       # mmu_unit that initiated the current NFC read (for the fail flash)
        self.pending_phase = None       # Base pending LED phase: None | 'pending' | 'expiring'

        self.slicer_purge = -1          # Slicer purge volume set by MMU_CHANGE_TOOL
        self.slicer_retraction = -1     # Slicer retraction distance set by MMU_CHANGE_TOOL
        self.slicer_fw_retraction = 0   # Slicer firmware retraction set by MMU_CHANGE_TOOL

        self.saved_toolhead_max_accel = None
        self.num_toolchanges = 0
        self._print_toolchange_done = False # Set once the initial toolchange of a print is complete
        self._residual_restore = None   # Per-extruder targets while inside a load whose purge HH runs

        self.psm.reinit()
        self.mmu_machine.reinit() # Will iterate over all mmu_units


    def handle_connect(self):
        self.toolhead = self.printer.lookup_object('toolhead')
        self.var_manager = self.mmu_machine.var_manager

        # Sanity check that required klipper options are enabled
        self.print_stats = self.printer.lookup_object("print_stats", None)
        if self.print_stats is None:
            self.log_debug("[virtual_sdcard] is not found in config, advanced state control is not possible")
        self.pause_resume = self.printer.lookup_object('pause_resume', None)
        if self.pause_resume is None:
            raise self.config.error("MMU requires [pause_resume] to work, please add it to your config!")

        # Remember user setting of idle_timeout so it can be restored (see default_idle_timeout)
        self.klipper_idle_timeout = self.printer.lookup_object("idle_timeout").idle_timeout

        # Establish existence of Blobifier and filament cutter options
        # TODO: A little bit hacky until a more universal approach is implemented
        sequence_vars_macro = self.printer.lookup_object("gcode_macro _MMU_SEQUENCE_VARS", None)
        if sequence_vars_macro:
            self.has_blobifier = 'blob' in sequence_vars_macro.variables.get('user_post_load_extension', '').lower()   # E.g. "BLOBIFIER" (old method of adding)
            self.has_mmu_cutter = 'cut' in sequence_vars_macro.variables.get('user_post_unload_extension', '').lower() # E.g. "EREC_CUTTER_ACTION"
        self.has_toolhead_cutter = 'cut' in self.p.form_tip_macro.lower()                                              # E.g. "_MMU_CUT_TIP"


    def handle_disconnect(self):
        self.log_debug('Klipper disconnected!')


    def _seed_config_changes(self):
        settings = self.printer.lookup_object('configfile').get_status(0).get('settings', {})
        sets = [self.p]
        for unit in self.mmu_machine.units:
            sets += [unit.p, unit.selector.p, unit.toolhead_wrapper.p]
        changes = {s: dict(v) for s, v in self.config_changes.items()}
        for params in sets:
            for scope, name, value in params.differences_from(settings):
                if not name.startswith('default_gate_') and name not in ('default_ttg_map', 'default_endless_spool_groups'):
                    changes.setdefault(scope, {})[name] = value
        self.config_changes = changes


    def handle_ready(self):
        self.telemetry_api.start(self.p.default_telemetry_mode)

        # Restore state (only if fully calibrated)
        self._load_persisted_state()

        # Clients start from the configfile, so record where load-time fix-ups moved values away from it
        self._seed_config_changes()

        self._load_tigertag_registry()

        # Setup events for managing internal print state machine
        self.psm.register_event_handlers()

        self._setup_hotend_off_timer()
        self._setup_pending_timer()
        self.nfc_lookup_timeout_timer = self.reactor.register_timer(self._nfc_lookup_timeout_handler, self.reactor.NEVER)
        self._pending_warn_timer = self.reactor.register_timer(self._pending_warn_handler, self.reactor.NEVER)
        self._clear_saved_toolhead_position()

        # This is a bit naughty to register commands here but I need to make sure we are the outermost wrapper
        try:
            wrappers = [
                ('PAUSE',        MmuWrapperPauseCommand),
                ('RESUME',       MmuWrapperResumeCommand),
                ('CLEAR_PAUSE',  MmuWrapperClearPauseCommand),
                ('CANCEL_PRINT', MmuWrapperCancelPrintCommand),
            ]

            for name, wrapper_cls in wrappers:
                prev = self.gcode.register_command(name, None)
                if prev is None:
                    self.log_error(f'No existing {name} macro found!')
                    continue

                # Rename existing command
                self.gcode.register_command(f'__{name}', prev)

                # Register replacement
                wrapper_cls(self)

        except Exception as e:
            self.log_error('Error trying to wrap PAUSE/RESUME/CLEAR_PAUSE/CANCEL_PRINT macros: %s' % e)

        # Schedule bootup tasks to run after klipper and hopefully spoolman have settled
        self._schedule_mmu_bootup_tasks(BOOT_DELAY)

        # Send event to allow modules to finalize configuration now everything is loaded
        self.log_debug("MMU Initialization Complete -------------------------------\n")
        self.printer.send_event("mmu:initialized")


    def _load_persisted_state(self):
        self.log_debug("Loading persisted MMU state")

        # Retraction of the toolhead active before the selected gate is restored
        self._set_park_retracted_length(self.mmu_unit().extruder_wrapper.retracted_length)

        # Load last tool
        self._last_tool = self.var_manager.get(VARS_MMU_LAST_TOOL, self._last_tool)

        # Load gate-map / TTG-map / EndlessSpool state
        errors = self.gate_maps.load_persisted_state()

        # Load persisted per-sensor enable/disable state (MMU_SENSORS ENABLE=)
        self.sensor_manager.load_persisted_state()

        # Previous filament position
        self.filament_pos = self.var_manager.get(VARS_MMU_FILAMENT_POS, self.filament_pos)
        self.bypass_filament = self.var_manager.get(VARS_MMU_BYPASS_FILAMENT, self.bypass_filament)

        if len(errors) > 0:
            self.log_warning("Warning: Some persisted state was ignored because it contained errors:\n%s" % '\n'.join(errors))

        swap_stats = self.var_manager.get(VARS_MMU_SWAP_STATISTICS, {})
        counters = self.var_manager.get(VARS_MMU_COUNTERS, {})
        self.counters.update(counters)
        self.statistics.update(swap_stats)

        for gate in range(self.num_gates):
            mmu_unit = self.mmu_unit(gate)

            self.gate_statistics[gate] = dict(EMPTY_GATE_STATS_ENTRY)
            gstats = self.var_manager.get("%s%d" % (VARS_MMU_GATE_STATISTICS_PREFIX, mmu_unit.local_gate(gate)), None, namespace=mmu_unit.name)
            if gstats:
                self.gate_statistics[gate].update(gstats)

        # Safety: If unit_selected is still unknown (None), then pick the first
        if self.unit_selected is None:
            self._set_unit_selected(0)


    def _schedule_mmu_bootup_tasks(self, delay=0.):
        waketime = self.reactor.monotonic() + delay
        self.reactor.register_callback(lambda pt: self.psm.print_event("__MMU_BOOTUP"), waketime)


    def _warn_unload_margin_below_release_allowance(self, u):
        gates = range(u.first_gate, u.first_gate + u.num_gates)
        speed = u.p.virtual_sensor_homing_speed * max(self.gate_speed_override[g] for g in gates) / 100.
        margin = u.p.toolhead_unload_safety_margin
        for name in (SENSOR_EXTRUDER_ENTRY, SENSOR_TOOLHEAD):
            sensor = u.toolhead_wrapper.sensors.get(name)
            if sensor is None:
                continue
            allowance = sensor.release_margin(speed)
            if margin < allowance:
                self.log_warning(
                    f"Warning: {u.name} toolhead_unload_safety_margin ({margin:.1f}mm) is below the "
                    f"{name} sensor release allowance ({allowance:.1f}mm at {speed:.0f}mm/s homing).\n"
                    f"Raise toolhead_unload_safety_margin to at least {math.ceil(allowance)}mm or reverse "
                    f"homing may end before the sensor reports the filament clear."
                )


    cmd_MMU_BOOTUP_help = "Internal commands to complete bootup of MMU"
    def cmd_MMU_BOOTUP(self, gcmd):
        self.log_to_file(gcmd.get_commandline())

        try:
            # Kalico (especially "bleeding edge" users) need reminding of possible incompatibility
            if self.kalico:
                msg = "Warning: You are running on Kalico (Danger-Klipper). Support is not guaranteed!"
                if not self.p.suppress_klipper_warnings:
                    self.log_warning(msg)
                else:
                    self.log_debug(msg)

            # Look for filament_switch_sensors already configured to warn for possible conflicts
            for section in self.config.get_prefix_sections('filament_switch_sensor'):
                # Determine if this is created by HH or user
                fsensor = self.printer.lookup_object(section.get_name())
                if not isinstance(fsensor.runout_helper, MmuRunoutHelper):
                    fsensor_name = section.get_name().split()[1]
                    pause_on_runout = section.getboolean('pause_on_runout', False)
                    pause_on_runout_msg = " and/or pause during prints unintentionally" if pause_on_runout else ""
                    msg = (
                        f"Warning: filament_switch_sensor '{fsensor_name}' found in printer configuration.\n"
                        f"This may interfere with MMU functionality{pause_on_runout_msg}."
                    )
                    if not self.p.suppress_klipper_warnings:
                        if pause_on_runout:
                            self.log_warning(msg)
                        else:
                            self.log_info(msg)
                    else:
                       self.log_debug(msg)

            # A reverse homing move can end before a lagging (hall) sensor reports clear
            for u in self.mmu_machine.units:
                self._warn_unload_margin_below_release_allowance(u)

            # Splash...
            version = "v" + self.mmu_machine.happy_hare_version
            msg = (
                "{1}(\\_/){0}\n"
                "{1}( {0}*,*{1}){0}\n"
                "{1}(\")_(\"){0} "
                "{5}{2}H{0}{3}a{0}{4}p{0}{2}p{0}{3}y{0} "
                "{4}H{0}{2}a{0}{3}r{0}{4}e{0} "
                "{1}" + version + "{0} "
                "{2}R{0}{3}e{0}{4}a{0}{2}d{0}{3}y{0}{1}...{0}{6}"
            )
            self.log_always(msg, color=True)

            for unit in self.mmu_machine.units:
                if unit.selector.has_bypass() and not unit.has_bypass():
                    self.log_info("Bypass position on %s is not used because the bypass belongs to %s" % (
                        unit.name, self.mmu_machine.unit_with_bypass.name))

            # Use per gate sensors to adjust gate map
            self.gate_maps.validate_gate_status()

            try:
                # Can we verify gate selected? If so fix if necessary
                validated_gate = self.gate_maps.validate_gate_selected()
                if validated_gate is not None and validated_gate != self.gate_selected:
                    self.log_info(f"Filament detected in gate {validated_gate}")
                    self._set_gate_selected(validated_gate)

                # Sanity check filament pos based only on non-intrusive tests and recover if necessary
                # A toolhead sensor resting on the cut fragment says nothing about the filament
                reads_fragment = self._toolhead_sensor_reads_fragment()
                if self.gate_selected == TOOL_GATE_BYPASS:
                    self.recover_filament_pos(can_heat=False, silent=True)
                elif (reads_fragment and self.filament_pos == FILAMENT_POS_UNLOADED
                        and not self.sensor_manager.check_any_sensors_in_path(exclude=SENSOR_TOOLHEAD)):
                    self.log_debug("Keeping unloaded state because the cut fragment covers the toolhead sensor")
                elif not reads_fragment and self.sensor_manager.check_all_sensors_after(
                    FILAMENT_POS_END_BOWDEN, self.gate_selected
                ):
                    self.set_filament_pos_state(FILAMENT_POS_LOADED, silent=True)

                elif (
                    (self.filament_pos == FILAMENT_POS_LOADED and
                     not self.sensor_manager.check_any_sensors_after(FILAMENT_POS_END_BOWDEN, self.gate_selected)) or

                    (self.filament_pos == FILAMENT_POS_UNLOADED and
                     self.sensor_manager.check_any_sensors_in_path()) or

                    self.filament_pos not in [FILAMENT_POS_LOADED, FILAMENT_POS_UNLOADED]
                ):
                    self.recover_filament_pos(can_heat=False, message=True, silent=True)

            except Exception as e:
                # This is recoverable so just report errors
                self.log_error(str(e))

            # Autohoming...
            for u in self.mmu_machine.units:

                if not u.calibrator.check_calibrated(CALIBRATED_SELECTOR):
                    self.log_debug(f"Cannot autohome selector for {u.name} because selector is not yet calibrated")
                    continue

                if u.p.startup_home_selector:
                    if self._unit_may_have_filament(u):
                        self.log_warning(f"Skipping autohome of {u.name} because it may have filament loaded (or filament state could not be confirmed)")
                        continue

                    try:
                        self.home_unit(u)

                    except Exception as e:
                        # This is recoverable so just report errors
                        self.log_error(str(e))

            # Make sure the gate is really selected (allows selectors to initialize themselves).
            # Ask the unit that owns the gate: the autohoming loop variable would be whichever
            # unit happened to be last, so an uncalibrated final unit used to veto a reselect
            # on a perfectly good one (and vice versa).
            if self.gate_selected != TOOL_GATE_UNKNOWN and self.mmu_unit(self.gate_selected).calibrator.check_calibrated(CALIBRATED_SELECTOR):
                try:
                    self.log_info(f"Selecting last gate used ({self.selected_gate_string()})...")
                    self.select_gate(self.gate_selected)
                except Exception as e:
                    # This is recoverable so just report errors
                    self.log_error(str(e))

            # Initial state (this will also enable the leds with opening effect)
            self.psm.set_print_state("initialized")

            # TTG map...
            if self.p.startup_reset_ttg_map:
                self.gate_maps.reset_ttg_map()
            self.gate_maps.ensure_ttg_match()

            # Ensure espooler print assist is in correct state if fitted
            self._adjust_espooler_assist()

            # Type-B: disable all idle lane gear steppers after bootup
            self.disable_all_idle_gear_steppers()

            # Initially disable clog/runout detection
            self._disable_filament_monitoring()

            # Sync with spoolman. Delay as long as possible to maximize the chance it is contactable after startup/reboot
            self._spoolman_sync()

            # Sync lane data to Moonraker for slicer integration and cleanup old lanes
            self._moonraker_sync_lane_data()

            # Reset sync state and grip
            self.reset_sync_gear_to_extruder(force_grip=True)
            self.movequeue_wait()

            # Validate the position and pushback of a cutter before the extruder
            if self.cutter_before_extruder():
                blade_pos = float(self.cut_tip_vars()['blade_pos'])
                tetn = self.mmu_unit().toolhead_wrapper.p.toolhead_extruder_to_nozzle
                if blade_pos <= tetn:
                    self.log_error(
                        "Cutter is set as before the extruder but blade_pos %.1fmm isn't greater than "
                        "toolhead_extruder_to_nozzle %.1fmm. Check 'blade_pos' and 'cutter_before_extruder' "
                        "in _MMU_CUT_TIP_VARS" % (blade_pos, tetn)
                    )
                else:
                    self.log_info("Cutter before the extruder: blade_pos %.1fmm (%.1fmm before the extruder gears)" % (blade_pos, blade_pos - tetn))
                error = self.cut_pushback_error()
                if error:
                    self.log_error(error)

            # Status to console...
            if self.p.log_startup_status:
                self.log_always(self._mmu_visual_to_string(), color=True)
                self._display_visual_state()

            # Finally report if any recovery is necessary by user
            self.report_necessary_recovery()

        except Exception as e:
            self.log_assertion(f"Error booting up MMU: {e}", exc_info=sys.exc_info())

        # Broadcast event in case individual modules need delayed initialization
        self.printer.send_event("mmu:bootup")

        # Give macros a chance to initialize if they need to
        self.init_macros()

        # Restart hook
        self.mmu_macro_event(MACRO_EVENT_RESTART)


    # Blobifier requires initialization, so do it once if it is installed.
    def init_macros(self):
        blobifier_vars = self.printer.lookup_object("gcode_macro _BLOBIFIER_VARS", None)
        if blobifier_vars:
            blobifier = self.printer.lookup_object("gcode_macro BLOBIFIER", None)
            if blobifier and not int(blobifier.variables.get('initialized', 0)):
                self.wrap_gcode_command("BLOBIFIER_INIT", exception=None)
        elif self._macro_name(self.p.purge_macro).upper() == MACRO_BLOBIFIER:
            self.log_error(
                "Blobifier is not correctly installed. "
                "Re-run './install.sh -i' and enable Blobifier "
                "or turn off as the 'purge_macro' in mmu.cfg"
            )
            self.p.purge_macro = ""


    def _macro_name(self, command):
        """
        Extract the bare macro name (first token) from a gcode command/macro string
        """
        command = (command or "").replace("''", "").strip()
        return command.split()[0] if command else ""


    @property
    def toolchange_retract(self):
        """
        Retraction length of a toolchange park, as _MMU_SEQUENCE_VARS has it now
        """
        sequence_vars = self.printer.lookup_object("gcode_macro _MMU_SEQUENCE_VARS", None)
        park_toolchange = sequence_vars.variables.get('park_toolchange', 0) if sequence_vars else 0
        return float(park_toolchange[-1] if isinstance(park_toolchange, (list, tuple)) else park_toolchange)


    def _park_state_macro(self):
        """
        The parking macro holding retracted_length: park_macro when it replaces _MMU_PARK, else _MMU_PARK,
        including under a park_macro wrapper that delegates to it
        """
        for name in (self.p.park_macro, "_MMU_PARK"):
            park_macro = self.printer.lookup_object("gcode_macro %s" % name, None)
            if park_macro is not None and 'retracted_length' in park_macro.variables:
                return park_macro
        return None


    def park_retracted_length(self):
        """
        Retraction the parking macro has made that restoring the toolhead position will undo (0 if none)
        """
        park_macro = self._park_state_macro()
        if park_macro is None:
            return 0.
        return float(park_macro.variables.get('retracted_length', 0) or 0)


    def _set_park_retracted_length(self, length):
        """
        Set the working copy of the active toolhead's retraction used by the macros
        """
        park_macro = self._park_state_macro()
        if park_macro is not None:
            park_macro.variables = dict(park_macro.variables, retracted_length=length)


    def _in_print(self):
        """
        Starting, printing or paused, when a load must end with a full nozzle
        """
        return self.is_printing() or self.is_in_print()


    def _retract_after_standalone_load(self):
        """
        Outside a print a load ends with the configured toolchange retraction, left in place to reduce ooze.
        It is the final total, so any retraction the purge or post-load macro left is topped up or undone
        """
        retract = self.toolchange_retract
        length = retract - self.park_retracted_length()
        if abs(length) < 0.01 or not self.toolhead.get_extruder().get_heater().can_extrude:
            self._persist_park_retraction() # Not every load restores the toolhead position afterwards
            return
        sequence_vars = self.printer.lookup_object("gcode_macro _MMU_SEQUENCE_VARS", None)
        speed_var = 'retract_speed' if length > 0 else 'unretract_speed'
        speed = float(sequence_vars.variables.get(speed_var, 30)) if sequence_vars else 30.
        self.log_info("%s %.1fmm to leave %.1fmm retracted" % ("Retracting" if length > 0 else "Un-retracting", abs(length), retract))
        with self.gcode_telemetry.scope('standalone_load_retraction', label='Final load retraction'):
            self.run_gcode_script(
                "SAVE_GCODE_STATE NAME=_MMU_LOAD_RETRACT\n"
                "M83\n"
                "G1 E%.2f F%d\n"
                "RESTORE_GCODE_STATE NAME=_MMU_LOAD_RETRACT" % (-length, speed * 60)
            )
        self._set_park_retracted_length(retract)
        self._persist_park_retraction()


    def _persist_park_retraction(self):
        """
        Record the retraction the macros left with the active toolhead
        """
        self.mmu_unit().extruder_wrapper.set_retracted_length(self.park_retracted_length())


    def cut_tip_vars(self):
        """
        Variables of the tip cutting macro's '<macro>_VARS', or None if it isn't a cutting macro with a blade_pos
        """
        if not self.has_toolhead_cutter:
            return None
        gcode_vars = self.printer.lookup_object("gcode_macro %s_VARS" % self._macro_name(self.p.form_tip_macro), None)
        if gcode_vars is None or 'blade_pos' not in gcode_vars.variables:
            return None
        return gcode_vars.variables


    def runout_sensor_kind(self, sensor):
        """
        The kind of sensor that raised a runout, as named in 'endless_spool_runout_sensors', or None when
        it is not one that can be listed (a forced test, the extruder entry or the toolhead sensor)
        """
        sensor = (sensor or "").lower()
        for kind in (SENSOR_SHARED_EXIT, SENSOR_EXIT_PREFIX, SENSOR_ENTRY_PREFIX, SENSOR_ENCODER):
            if sensor.startswith(kind):
                return kind
        return None


    def runout_gear_lost_filament(self):
        """
        True while handling a runout that left the filament end past the MMU gear, so that only the
        extruder can move it. Only a runout seen by the MMU entry sensor can have the end still before the
        gear, and then only while no sensor after the gear has been seen clear (see runout_note_filament_end())
        """
        return self.is_handling_runout and self.runout_past_gear


    def runout_filament_replaced(self):
        """
        Forget where the filament that ran out was seen, once another has been loaded to the nozzle. The
        runout itself is over only when the print continues ('is_handling_runout', which macros read as
        printer.mmu.runout), but the gear holds the new filament, so its unload is an ordinary one.
        It is kept through the old filament's unload and through a load that fails part way
        """
        self.runout_sensor = self.runout_gate = None
        self.runout_past_gear = False
        self.runout_at_toolhead = []


    def runout_note_filament_end(self):
        """
        Read the sensors after the MMU gear on the path of the gate that ran out, and record the furthest
        the filament end has been seen to reach for this runout: past the gear (runout_past_gear) and as
        far as the toolhead (runout_at_toolhead). A runout's event says where the end was when the sensor
        tripped, and it can move on before it is acted on, so this is read whenever a decision depends on it.

        What is recorded only ever moves on. A retract, such as parking's, can pull the end back over a
        sensor it had cleared, which neither gives the gear its grip back nor makes the end recoverable.

        Returns runout_gear_lost_filament()
        """
        gate = self.runout_gate if self.runout_gate is not None else self.gate_selected
        clear = self.sensor_manager.sensors_clear_after(SENSOR_ENTRY_PREFIX, gate)
        if clear and not self.runout_past_gear:
            self.log_info("Runout left the filament end before the MMU gear but it has since passed: %s" % ", ".join(clear))
            self.runout_past_gear = True
        self.runout_at_toolhead += [
            name for name in clear if name in (SENSOR_EXTRUDER_ENTRY, SENSOR_TOOLHEAD) and name not in self.runout_at_toolhead
        ]
        return self.runout_gear_lost_filament()


    def cutter_before_extruder(self):
        """
        True when '<macro>_VARS' sets cutter_before_extruder, the tip cutting blade being before the extruder.
        The fragment is then pushed past the gears after the cut, leaving the filament end before the extruder
        """
        cut_vars = self.cut_tip_vars()
        return cut_vars is not None and str(cut_vars.get('cutter_before_extruder', False)).lower() == 'true'


    def cut_pushback_length(self, live=False):
        cut_vars = self.cut_tip_vars()
        u = self.mmu_unit()
        toolhead = u.toolhead_wrapper.p
        # As _MMU_CUT_TIP limits it: to the retract left after what is already retracted
        if live:
            retracted = (self.park_retracted_length() + u.extruder_wrapper.filament_cut_fragment
                         + toolhead.toolhead_residual_filament)
        else:
            retracted = toolhead.toolhead_residual_filament + self.toolchange_retract
        effective_retract = float(cut_vars.get('retract_length', 0)) - retracted
        return min(float(cut_vars.get('pushback_length', 0)), effective_retract)


    def cut_fragment_position(self, park_pos, pushback, extruder_only=False):
        """
        Estimated cut end of the fragment after the pushback, in mm from the nozzle

        Args:
            park_pos: Distance of the upstream filament end from the nozzle reported by the cut.
            pushback: cut_pushback_length(live=True) as read before the cut (None without a blade_pos).
            extruder_only: The gear didn't follow the extruder.
        """
        cut_vars = self.cut_tip_vars()
        if cut_vars is None:
            # A macro with no blade_pos: the fragment is taken to lie directly below the filament end
            return park_pos
        if self.cutter_before_extruder():
            if extruder_only:
                # The extruder alone carries the fragment only until its cut end leaves the gears
                return self.mmu_unit().toolhead_wrapper.p.toolhead_extruder_to_nozzle
            return park_pos - pushback
        # The filament end is a rip above the fragment when the pushback starts
        return park_pos - max(pushback, float(cut_vars.get('rip_length', 0)))


    def cut_pushback_error(self, live=False):
        """
        With the blade before the extruder the pushback must carry the cut fragment past the gears,
        else it blocks homing of the next filament. Returns the error message if it can't, else None

        Args:
            live: Use the recorded fragment and actual park retraction, as _MMU_CUT_TIP is about to,
                  rather than the configured residual and toolchange retract.
        """
        cut_vars = self.cut_tip_vars()
        u = self.mmu_unit()
        toolhead = u.toolhead_wrapper.p
        tetn = toolhead.toolhead_extruder_to_nozzle
        blade_pos = float(cut_vars['blade_pos'])
        pushback = self.cut_pushback_length(live)
        required = blade_pos - tetn + CUT_PUSHBACK_CLEARANCE
        if pushback < required:
            return (
                "Cut fragment pushback %.1fmm can't clear the extruder: need >= %.1fmm "
                "(blade_pos %.1f - toolhead_extruder_to_nozzle %.1f + %.1f). "
                "Increase both 'pushback_length' and 'retract_length' in _MMU_CUT_TIP_VARS" % (
                    pushback, required, blade_pos, tetn, CUT_PUSHBACK_CLEARANCE)
            )
        return None


    def call_macro_if_defined(self, macro_name, params="", **kwargs):
        """
        Run a gcode macro only if it is currently defined, otherwise no-op silently.
    
        Args:
            macro_name: Bare macro name to check for and invoke (no parameters).
            params: Optional gcode parameter string appended after macro_name,
                e.g. "ACTION='x' OLD_ACTION='y'".
            **kwargs: Forwarded to wrap_gcode_command() (exception, variables, wait).

        Returns:
            bool: True if the macro was defined and invoked, False if it was skipped
            because the macro isn't configured/registered.
        """
        if not macro_name or self.printer.lookup_object("gcode_macro %s" % macro_name, None) is None:
            return False

        command = ("%s %s" % (macro_name, params)).strip()
        self.wrap_gcode_command(command, **kwargs)
        return True


    def run_gcode_script(self, script):
        """
        Run gcode from a command or from a timer/event. Newer Kalico rejects
        run_script_from_command() unless the gcode mutex is already held
        """
        if self.gcode.get_mutex().test():
            self.gcode.run_script_from_command(script)
        else:
            self.gcode.run_script(script)


    def wrap_gcode_command(self, command, exception=False, variables=None, wait=False):
        """
        Run a gcode command/macro with optional variable overrides, error handling, and blocking.

        Args:
            command: Gcode command/macro string to run. A blank or whitespace-only
                command is treated as "no macro configured" and silently skipped.
            exception: Controls error handling if `command` raises:
                - True: wrap and re-raise as MmuError
                - False (default): log the error and swallow it
                - None: re-raise the original exception unchanged
            variables: Optional dict of gcode_macro variable overrides to apply
                before running the command.
            wait: Whether to block until the move queue drains after running the command.

        Returns:
            None.
        """
        try:
            command = command.replace("''", "").strip()
            if not command:
                return
            macro = command.split()[0]

            if variables:
                gcode_macro = self.printer.lookup_object("gcode_macro %s" % macro, None)
                if gcode_macro:
                    gcode_macro.variables.update(variables)

            self.log_trace("Running macro: %s%s" % (command, " (with override variables)" if variables else ""))

            with self.gcode_telemetry.scope(macro):
                self.run_gcode_script(command)
            if wait:
                self.movequeue_wait()

        except Exception as e:
            if exception is not None:
                if exception:
                    raise MmuError(
                        "Error running %s: %s" % (macro, str(e)),
                        hint="Resolve the cause of the %s error on %s, %s" % (macro, self.gate_name(), HINT_RELOAD)
                    ) from e
                else:
                    self.log_error("Error running %s: %s" % (macro, str(e)))
            else:
                raise


    @contextlib.contextmanager
    def wrap_command(self):
        """An MMU command is running, so the live filament position follows it"""
        self._commands_running += 1
        try:
            yield
        finally:
            self._commands_running -= 1
            if not self._commands_running:
                self.drive().hold_position()
                self.movement_telemetry.command_end()


    @contextlib.contextmanager
    def toolchange_scope(self, gcmd):
        """Mark the start and end of a load, unload, or toolchange for replay navigation and recording."""
        telemetry = self.movement_telemetry
        command = gcmd.get_command()
        telemetry.toolchange_start(command=command, label=gcmd.get_commandline(), tool=self.tool_selected,
                                   gate=self.gate_selected, unit=self.mmu_unit().name)
        status = 'completed'
        handled = self.mmu_errors_handled
        try:
            yield
        except BaseException:
            status = 'error'
            raise
        finally:
            # A command catches its own MmuError and hands it to handle_mmu_error(): it failed all the same
            if self.mmu_errors_handled != handled:
                status = 'error'
            telemetry.toolchange_end(command=command, tool=self.tool_selected, gate=self.gate_selected,
                                     filament_pos=self.filament_pos, status=status)


    def mmu_macro_event(self, event_name, params=""):
        self.call_macro_if_defined(self.p.mmu_event_macro, "EVENT=%s %s" % (event_name, params))



# -----------------------------------------------------------------------------------------------------------
# Per-gate component accessor router.
# All assume current gate unless directly specified.
# These methods are key to multiple mmu-unit support whilst retaining central control logic
# -----------------------------------------------------------------------------------------------------------

    def mmu_unit(self, gate=None):
        if gate is None: gate = self.gate_selected
        mmu_unit = self.mmu_machine.get_mmu_unit_by_gate(gate)

        if mmu_unit is None:
            # Try last known unit
            mmu_unit = self.mmu_machine.get_mmu_unit_by_index(self.unit_selected)

        # Default to first unit
        if mmu_unit is None:
            mmu_unit = self.mmu_machine.get_mmu_unit_by_index(0)

        return mmu_unit


    def drive(self, gate=None):
        if gate is None: gate = self.gate_selected
        return self.mmu_unit(gate).drive_obj(gate)


    def selector(self, gate=None):
        return self.mmu_unit(gate).selector


    def espooler(self, gate=None):
        mmu_unit = self.mmu_unit(gate)
        if mmu_unit:
            return mmu_unit.espooler
        return None


    def has_espooler(self, gate=None):
        return self.espooler(gate) is not None


    def encoder(self, gate=None):
        if gate is None:
            gate = self.gate_selected
        mmu_unit = self.mmu_unit(gate)
        if mmu_unit:
            return mmu_unit.encoder_for(gate)
        return None


    def has_encoder(self, gate=None):
        return self.encoder(gate) is not None


    def can_use_encoder(self, gate=None):
        if gate is None: gate = self.gate_selected
        if gate == TOOL_GATE_BYPASS:
            return False # Bypass filament never passes an encoder
        return self.has_encoder(gate) and self.mmu_unit(gate).p.encoder_move_validation



# -----------------------------------------------------------------------------------------------------------
# AGGREGATED PRINTER VARIABLES FOR "LOGICAL" MMU MACHINE
# -----------------------------------------------------------------------------------------------------------

    # Note: Returning new lists/dicts so that moonraker sees the change
    def get_status(self, eventtime):
        # Bypass has no gate operation even when the current unit has an espooler.
        espooler_operation = self.espooler().get_operation(self.gate_selected) if self.has_espooler() else None
        status = {
            'enabled': self.is_enabled,
            'kalico': int(self.kalico),
            'num_gates': self.num_gates,
            'is_homed': all(unit.selector.is_homed for unit in self.mmu_machine.units),
            'print_state': self.psm.print_state,
            'unit': self.unit_selected,
            'tool': self.tool_selected,
            'gate': self._next_gate if self._next_gate is not None else self.gate_selected,
            'active_filament': self.active_filament,
            'num_toolchanges': self.num_toolchanges,
            'last_tool': self._last_tool,
            'next_tool': self._next_tool,
            'slicer_purge': self.slicer_purge,
            'toolchange_purge_volume': self.toolchange_purge_volume,
            'toolchange_material_purge_volume': self._material_purge_volume,
            'purge_change_min_volume': self.p.purge_change_min_volume,
            'last_toolchange': self._last_toolchange,
            'operation': self.saved_toolhead_operation,
            'filament': "Loaded" if self.filament_pos == FILAMENT_POS_LOADED else
                        "Unloaded" if self.filament_pos == FILAMENT_POS_UNLOADED else
                        "Unknown",
            'filament_position': round(self.drive().get_filament_position(), 2),
            'filament_position_live': round(self.drive().get_filament_position_at(eventtime) if self._commands_running else self.drive().held_position(), 2), # Where the move under way has got to. Follows MMU commands only: it holds where the last one ended
            'homing': None if self.homing is None else dict(self.homing, endstops=list(self.homing['endstops'])),
            'config_changes': self.config_changes,
            'telemetry_mode': self.telemetry_api.stream.record_mode, # off, on or toolchange (MMU_TELEMETRY)
            'filament_pos': self.filament_pos, # State machine position
            'filament_direction': self.filament_direction,
            'pending_spool_id': self.pending_spool_id,
            'pending_spool_id_timeout': self.pending_spool_id_timeout, # When (reactor time) the pending is discarded, else None
            'pending_nfc_tag': self.pending_nfc_tag_status(),
            'pending_td1': self.pending_td1_status(),
            'tool_extrusion_multipliers': self.tool_extrusion_multipliers,
            'tool_speed_multipliers': self.tool_speed_multipliers,
            'action': self._get_action_string(),
            'sync_drive': self.drive().is_synced_to_extruder(),
            'sync_mode': self.drive().get_sync_mode(), # DRIVE_* mode: sync_drive is only the gear following the extruder
            'hotend_off_time': self.hotend_off_time, # When (reactor time) the paused extruder's heater goes off, else None
            'idle_timeout_time': self._idle_timeout_time(eventtime) if self.is_mmu_paused() else None, # When (reactor time) the idle timeout expires while the MMU is paused, else None
            'reason_for_pause': self.psm.reason_for_pause if self.is_mmu_paused() else "",
            'pause_hint': (self.psm.pause_hint or "") if self.is_mmu_paused() else "",
            'spoolman_support': self.p.spoolman_support,
            'bowden_progress': self._get_bowden_progress(), # Simple 0-100%. -1 if not performing bowden move
            'extruder_progress': self._get_extruder_progress(), # Simple 0-100% from extruder gears to nozzle, held between moves. -1 if not known
            'print_start_detection': self.p.print_start_detection, # For Klippain. Not really sure it is necessary
            'encoder': None,

            # DEPRECATED but possibly still used in UI's or by users custom macros
            'espooler_active': espooler_operation[0] if espooler_operation is not None else ESPOOLER_NONE, # DEPRECATED
            'runout': self.is_handling_runout, # DEPRECATED but still used in HH macros (better to use operation)
            'is_paused': self.is_mmu_paused(), # DEPRECATED (better to use print_state)
            'is_locked': self.is_mmu_paused(), # DEPRECATED (alias for is_paused) Still referenced in Mainsail interface
            'is_in_print': self.is_in_print(), # DEPRECATED (use print_state) Still referenced in Mainsail interface
            'has_bypass': True,                # DEPRECATED because not necessary anymore, bypass selection always allowed, unit.has_bypass for display purposes
            'clog_detection': False,           # DEPRECATED
            'clog_detection_enabled': False,   # DEPRECATED
        }

        # Keep these fields present from the first status query so Moonraker can
        # establish stable subscriptions before MMU initialization completes.
        status.update(self.mmu_unit().sync_feedback.get_status(eventtime))

        # Adds status for gate map, ttg map, endless spool, etc
        status.update(self.gate_maps.get_status(eventtime))

        # Per-gate TD-1 policy. Machine-level rather than merged per-unit like espooler
        # because one physical scanner can be shared across units, but the same flat
        # gate-indexed shape
        status.update(self.td1.get_status(eventtime))

        # Adds extruder status (like filament remaining)
        status.update(self.mmu_unit().extruder_wrapper.get_status(eventtime))

        # Add selector status for the active unit
        status['selector'] = self.selector().get_status(eventtime)

        # Add in active sensors
        status['sensors'] = self.sensor_manager.get_status(eventtime)

        if self.has_encoder():
            status['encoder'] = self.encoder().get_status(eventtime)

        # The following variables are historically per-gate so aggregate units...
        def merge_unit_status_list(eventtime, *, attr, key, fill_value):
            out = []
            for unit in self.mmu_machine.units:
                obj = getattr(unit, attr, None)
                if obj is None:
                    out.extend(repeat(fill_value, unit.num_gates))
                else:
                    out.extend(obj.get_status(eventtime)[key])
            return out

        # Merge espooler status and fill in units without espooler
        status["espooler"] = merge_unit_status_list(eventtime, attr="espooler", key="espooler", fill_value=ESPOOLER_NONE)

        # Merge environment status and fill in units without heater
        status["drying_state"] = merge_unit_status_list(eventtime, attr="environment_manager", key="drying_state", fill_value=DRYING_STATE_NONE)

        # Current drying cycle of each unit (None when not drying), in unit order
        status["drying"] = [
            unit.environment_manager.get_status(eventtime)['drying']
            if getattr(unit, 'environment_manager', None) is not None else None
            for unit in self.mmu_machine.units
        ]

        # NFC readers are shared-reader + sparse per-gate (not a flat per-gate list),
        # so report a per-unit dict list. Only present when readers are configured.
        nfc_status = []
        for unit in self.mmu_machine.units:
            mgr = getattr(unit, 'nfc_manager', None)
            if mgr is None:
                continue
            st = mgr.get_status(eventtime)
            if st['shared'] is not None or st['gates']:
                nfc_status.append(st)
        status['nfc'] = nfc_status

        # Managed fan modes, one dict per unit that has managed fans
        status['fans'] = [unit.fan_manager.get_status(eventtime) for unit in self.mmu_machine.units
                          if getattr(unit, 'fan_manager', None) is not None and unit.fan_manager.has_fans()]

        # Development/testing hook
        if hasattr(self, "developer_status_update"):
            status.update(self.developer_status_update)

        return status


# -----------------------------------------------------------------------------------------------------------
# CONSOLE LOGGING AND FORMATTING FUNCTIONS
# -----------------------------------------------------------------------------------------------------------

    # Fun visual display of current filament position
    def _display_visual_state(self):
        if self.p.log_visual and not self.calibrating:
            visual_str = self.get_filament_position_string()
            self.log_always(visual_str, color=True)


    # Fun visual display of current filament position. This closely
    # matches the display in KlipperScreen
    def get_filament_position_string(self):
        bold = self.p.console_show_bold_filament
        color = self.p.console_show_filament_color

        tool = self.tool_selected
        gate = self.gate_selected
        pos = self.filament_pos
        direction = self.filament_direction
        unit = self.mmu_unit()
        gate_homing_endstop = unit.p.gate_homing_endstop
        gate_status = self.gate_status[gate] if gate >= 0 else GATE_UNKNOWN

        # A no-Bowden unit aliases mmu_shared_exit to its extruder-entry sensor so
        # generic gate homing can use it. That is one physical switch, not two
        # landmarks in the visual path.
        gate_sensor_sets = getattr(self.sensor_manager, 'gate_sensors', ())
        selected_gate_sensors = (
            gate_sensor_sets[gate]
            if 0 <= gate < len(gate_sensor_sets)
            else {}
        )
        shared_exit_is_extruder_alias = (
            selected_gate_sensors.get(SENSOR_SHARED_EXIT) is not None
            and selected_gate_sensors.get(SENSOR_SHARED_EXIT)
                is selected_gate_sensors.get(SENSOR_EXTRUDER_ENTRY)
        )

        # UNLOADED normally means parked near the gate. For the aliased no-Bowden
        # topology the dedicated lane itself runs to the extruder sensor, so render
        # the parked filament through that lane and stop before the one real sensor.
        render_pos = (
            FILAMENT_POS_END_BOWDEN
            if (
                pos == FILAMENT_POS_UNLOADED
                and gate_status != GATE_EMPTY
                and shared_exit_is_extruder_alias
            )
            else pos
        )

        status = self.get_status(0)
        has_residual = bool(status['filament_cut_fragment'])
        residual_filament_color = status['filament_remaining_color']

        space         = UI_DOTTED_LINE
        gate_mark     = UI_GATE_MARK
        empty_sensor  = UI_SENSOR_EMPTY
        trig_sensor   = UI_SENSOR_TRIGGERED
        residual_line = UI_LINE_LIGHT_DOUBLE

        if bold:
            home, line, arrow = (
                UI_HOME_BOLD,
                UI_SOLID_SQUARE,
                UI_HOME_BOLD,
            )
        else:
            home, line, arrow = (
                UI_HOME_LIGHT,
                UI_LINE_LIGHT,
                UI_ARROW_FILLED_RIGHT,
            )

        # Placeholder that survives the "no tip beside home" pass below as a
        # literal tip glyph even when a `home` exists elsewhere -- used where the
        # leading edge is genuinely past a home point (encoder-homing overshoot;
        # filament past the nozzle once LOADED).
        TIP_OVERRIDE = "\x00"

        # Helper methods -------

        def past(target_pos):
            # A genuinely empty gate has nothing to show as "already passed"
            if pos <= FILAMENT_POS_UNLOADED and _gate_empty():
                return space
            return arrow if render_pos >= target_pos else space

        def homed_segment(target_pos, label):
            if render_pos > target_pos:
                return arrow + label + arrow
            if render_pos == target_pos:
                return home + label + space
            return space + label + space

        def pad(target_pos, length):
            if render_pos > target_pos:
                return arrow * length
            if render_pos == target_pos:
                left = length - length // 2
                right = length // 2
                return arrow * left + space * right
            return space * length

        def optional_sensor(sensor, target_pos, width=3):
            if self.sensor_manager.has_sensor(sensor):
                marker = trig_sensor if self.sensor_manager.check_sensor(sensor) else empty_sensor
                return homed_segment(target_pos, marker)
            return pad(target_pos, width)

        # Physical order of the gate-area endstops, gate-ward to extruder-ward --
        # decides whether the tip has already passed a sensor once homed via a
        # different, further-along endstop. Anything not in this tuple (shouldn't
        # happen) is treated as furthest-along/already passed.
        GATE_SENSOR_ORDER = (SENSOR_EXIT_PREFIX, SENSOR_SHARED_EXIT, SENSOR_ENCODER, SENSOR_EXTRUDER_ENTRY)

        # encoder/extruder are shared across a unit's gates (and the encoder is a
        # movement latch, not a presence sensor), so a trigger there says nothing
        # about THIS gate. shared_exit is shared hardware too, but it's a
        # real-time switch and only the currently selected gate is ever rendered
        # here, so its reading is real evidence for THIS gate specifically
        # (unlike _gate_empty()'s at-rest presence check below, which excludes it
        # since a stale cross-gate reading is a real risk there).
        PER_GATE_SENSORS = (
            (SENSOR_EXIT_PREFIX,)
            if shared_exit_is_extruder_alias
            else (SENSOR_EXIT_PREFIX, SENSOR_SHARED_EXIT)
        )

        def _furthest_triggered_gate_sensor_index():
            index = -1
            for s in PER_GATE_SENSORS:
                if self.sensor_manager.has_sensor(s) and self.sensor_manager.check_sensor(s):
                    index = max(index, GATE_SENSOR_ORDER.index(s))
            return index

        def _parked_forward_cap():
            # At UNLOADED, absent any trigger, parking convention assumes
            # filament sits as far forward as possible, capped at the nearest
            # point real evidence could contradict: a fitted, clear entry sensor
            # caps it at nothing (matches entry_exit_gap()'s token-sliver rule);
            # otherwise the cap is one short of the nearest fitted
            # GATE_SENSOR_ORDER sensor, whose own reading is never overridden here.
            if self.sensor_manager.check_sensor(SENSOR_ENTRY_PREFIX) is False:
                return -1
            for i, s in enumerate(GATE_SENSOR_ORDER):
                if s == SENSOR_SHARED_EXIT and shared_exit_is_extruder_alias:
                    continue
                if self.sensor_manager.has_sensor(s):
                    return i - 1
            return len(GATE_SENSOR_ORDER) - 1

        def _gate_empty():
            # gate_status can go stale (e.g. a failed home marks a gate EMPTY
            # despite filament still being present) -- a triggered entry/exit
            # sensor always overrides it. Narrower than PER_GATE_SENSORS above:
            # this question stays limited to sensors that can only ever mean
            # THIS gate.
            if gate_status != GATE_EMPTY:
                return False
            if self.sensor_manager.check_sensor(SENSOR_ENTRY_PREFIX) is True:
                return False
            if self.sensor_manager.check_sensor(SENSOR_EXIT_PREFIX) is True:
                return False
            return True

        def _passed_gate_sensor(sensor):
            # UNKNOWN and UNLOADED both carry no positional info, so both rely
            # on real sensor evidence; only UNLOADED additionally falls back to
            # the parked-forward assumption below (a parking-specific
            # convention, meaningless before a position has even been determined).
            if pos in (FILAMENT_POS_UNLOADED, FILAMENT_POS_UNKNOWN):
                # A triggered downstream sensor implies every upstream point
                # was passed too, regardless of this sensor's own reading.
                if _furthest_triggered_gate_sensor_index() > GATE_SENSOR_ORDER.index(sensor):
                    return True
                if pos != FILAMENT_POS_UNLOADED:
                    return False
                return not _gate_empty() and _parked_forward_cap() >= GATE_SENSOR_ORDER.index(sensor)
            if pos > FILAMENT_POS_HOMED_GATE:
                return True
            if pos == FILAMENT_POS_HOMED_GATE:
                try:
                    return GATE_SENSOR_ORDER.index(gate_homing_endstop) > GATE_SENSOR_ORDER.index(sensor)
                except ValueError:
                    return True
            return False

        def _reached_gate_sensor(sensor):
            # Same as _passed_gate_sensor but >= rather than > -- "arrived,
            # maybe not past yet" (decides gate_sensor_gap()'s "just arrived"
            # split vs full fill).
            if pos in (FILAMENT_POS_UNLOADED, FILAMENT_POS_UNKNOWN):
                # A sensor's own fitted, directly-triggered reading is the
                # strongest evidence it's been reached.
                if self.sensor_manager.has_sensor(sensor) and self.sensor_manager.check_sensor(sensor):
                    return True
                if _furthest_triggered_gate_sensor_index() >= GATE_SENSOR_ORDER.index(sensor):
                    return True
                if pos != FILAMENT_POS_UNLOADED:
                    return False
                return not _gate_empty() and _parked_forward_cap() >= GATE_SENSOR_ORDER.index(sensor)
            if pos > FILAMENT_POS_HOMED_GATE:
                return True
            if pos == FILAMENT_POS_HOMED_GATE:
                try:
                    return GATE_SENSOR_ORDER.index(gate_homing_endstop) >= GATE_SENSOR_ORDER.index(sensor)
                except ValueError:
                    return True
            return False

        def _homed_here(sensor):
            return pos == FILAMENT_POS_HOMED_GATE and gate_homing_endstop == sensor

        def _with_home(fill, sensor):
            # Swap fill's last char for `home` when exactly homed at `sensor` now
            if _homed_here(sensor) and fill:
                return fill[:-1] + home
            return fill

        def gate_presence_marker():
            # Filament can be present even when entry hasn't triggered (unfitted,
            # or not yet reached) -- gate_status decides that. Returns `arrow`
            # (not `line`) so the tip-restoration pass below can promote it when
            # it's the furthest-along signal in the whole line; it only stays a
            # plain line when something later is the genuine last arrow.
            if pos <= FILAMENT_POS_UNLOADED and _gate_empty():
                return space
            return arrow

        def entry_marker():
            if self.sensor_manager.has_sensor(SENSOR_ENTRY_PREFIX):
                return trig_sensor if self.sensor_manager.check_sensor(SENSOR_ENTRY_PREFIX) else empty_sensor
            # NOT past(FILAMENT_POS_UNLOADED): its `pos >= target_pos` comparison
            # can never be true for UNKNOWN (below every target, not further
            # along one). gate_presence_marker() has no such comparison and is
            # correct here in every case.
            return gate_presence_marker()

        def gate_sensor_marker(sensor):
            if sensor == SENSOR_SHARED_EXIT and shared_exit_is_extruder_alias:
                return arrow if _passed_gate_sensor(sensor) else space
            # A fitted sensor's own reading is always shown; only an unfitted
            # one falls back to inferring passage from a further-along trigger.
            if self.sensor_manager.has_sensor(sensor):
                return trig_sensor if self.sensor_manager.check_sensor(sensor) else empty_sensor
            return arrow if _passed_gate_sensor(sensor) else space

        def gate_sensor_gap(sensor, width=2):
            if _passed_gate_sensor(sensor):
                return arrow * width
            # Split applies when there's no positional info (UNLOADED/UNKNOWN);
            # HOMED_GATE is a crisp, discrete event, not a partial split.
            if pos in (FILAMENT_POS_UNLOADED, FILAMENT_POS_UNKNOWN) and _reached_gate_sensor(sensor):
                left = width - width // 2
                right = width // 2
                return arrow * left + space * right
            return space * width

        def entry_exit_gap(width=2):
            # entry isn't in GATE_SENSOR_ORDER, so this checks its own reading
            # directly: a token sliver only once entry confirms the tip got that
            # far; UNKNOWN is treated like UNLOADED since neither carries
            # positional info of its own.
            if pos <= FILAMENT_POS_UNLOADED and _gate_empty():
                return space * width
            if pos in (FILAMENT_POS_UNLOADED, FILAMENT_POS_UNKNOWN) and not _reached_gate_sensor(SENSOR_EXIT_PREFIX):
                if self.sensor_manager.check_sensor(SENSOR_ENTRY_PREFIX) is not True:
                    return space * width
                left = width - width // 2
                right = width // 2
                return arrow * left + space * right
            return arrow * width

        def gate_area_segment():
            # presence, entry, then [exit marker, gap] and [shared_exit marker,
            # gap] -- both shown independently, each its own real reading, since a
            # unit can fit both even though only one is the active
            # gate_homing_endstop. 2-char gaps (funded by shrinking bowden fill
            # elsewhere) keep exit/shared_exit/encoder visually distinct. The gap
            # before the active gate_homing_endstop shows `home` when homed.
            encoder_approach = _with_home(gate_sensor_gap(SENSOR_SHARED_EXIT), SENSOR_ENCODER)
            if pos == FILAMENT_POS_UNLOADED and self.has_encoder():
                encoder_approach = encoder_approach[:-1] + space

            return (
                gate_presence_marker()
                + entry_marker()
                + _with_home(entry_exit_gap(), SENSOR_EXIT_PREFIX)
                + gate_sensor_marker(SENSOR_EXIT_PREFIX)
                + _with_home(gate_sensor_gap(SENSOR_EXIT_PREFIX), SENSOR_SHARED_EXIT)
                + gate_sensor_marker(SENSOR_SHARED_EXIT)
                + encoder_approach
            )

        def nozzle_segment():
            if pos >= FILAMENT_POS_LOADED:
                return arrow + home + "Nz" + TIP_OVERRIDE
            if has_residual:
                return residual_line + gate_mark + "Nz"
            return space + gate_mark + "Nz"

        def buffer_segment():
            t_sensor = self.sensor_manager.check_sensor(SENSOR_TENSION)
            c_sensor = self.sensor_manager.check_sensor(SENSOR_COMPRESSION)
            sf_status = self.get_status(0)
            sf_state = sf_status['sync_feedback_state']
            sf_value = sf_status['sync_feedback_bias_modelled']

            sf_char = "?"
            if sf_state == "disabled":
                sf_char = "x"
            if sf_state == "inactive":
                sf_char = " "
            if sf_state == "compressed":
                sf_char = "C"
            if sf_state == "tension":
                sf_char = "T"
            if sf_state == "neutral":
                if self.sensor_manager.has_sensor(SENSOR_PROPORTIONAL) and sf_value is not None:
                    return f"[{f'{sf_value: .1f}'.ljust(5)}]"
                sf_char = "N"

            if c_sensor:
                return f"[ {UI_ARROW_HOLLOW_RIGHT}{sf_char}{UI_ARROW_HOLLOW_LEFT} ]"
            elif t_sensor:
                return f" [{UI_ARROW_HOLLOW_LEFT}{sf_char}{UI_ARROW_HOLLOW_RIGHT}] "
            return f" [ {sf_char} ] "

        def _color_filament(text, rgb_hex, *chars):
            chars = set(chars)
            result = []
            in_markup = False
            rgb_start = '{{%s}}' % rgb_hex
            rgb_end   = '{{}}'

            for ch in text:
                should_markup = ch in chars

                if should_markup and not in_markup:
                    result.append(rgb_start)
                    in_markup = True
                elif not should_markup and in_markup:
                    result.append(rgb_end)
                    in_markup = False

                result.append(ch)

            if in_markup:
                result.append(rgb_end)
            return "".join(result)

        # Impl -------

        if tool >= 0:
            tool_text = f"[T{tool}] "
        elif tool == TOOL_GATE_BYPASS:
            tool_text = "[BYPASS] "
        else:
            tool_text = "[T?] "

        bowden_length = max(1, 16 - len(tool_text))
        bowden_half = bowden_length // 2

        encoder_ref_pos = (
            FILAMENT_POS_START_BOWDEN
            if gate_homing_endstop == SENSOR_ENCODER
            else FILAMENT_POS_IN_BOWDEN
        )
        # Virtually-triggered the instant we're exactly homed via the encoder
        # itself, even before pos reaches encoder_ref_pos (movement vs "this is
        # the endstop we just homed on" are different thresholds)
        encoder_char = (
            UI_ENCODER_VIRTUAL_TRIGGER
            if pos >= encoder_ref_pos or _homed_here(SENSOR_ENCODER)
            else "e"
        )

        # The encoder is a movement-based virtual endstop with no physical
        # trigger point, so homing against it always overshoots slightly --
        # marked with TIP_OVERRIDE right after the encoder glyph.
        encoder_overshoots = self.has_encoder() and _homed_here(SENSOR_ENCODER)

        parts = [
            tool_text,

            gate_area_segment(),

            (
                encoder_char
                + (TIP_OVERRIDE if encoder_overshoots else past(encoder_ref_pos))
                + past(encoder_ref_pos)
                if self.has_encoder()
                else past(encoder_ref_pos) * 3
            ),

            # 2 shorter than nominal -- reclaimed to fund gate_area_segment()'s wider gaps
            past(FILAMENT_POS_IN_BOWDEN) * max(0, bowden_half - 2),

            (
                buffer_segment()
                if self.mmu_unit().has_buffer()
                else pad(FILAMENT_POS_IN_BOWDEN, 7)
            ),

            # 2 shorter than nominal -- same reclaiming as above, plus 1 more to trim overall length
            past(FILAMENT_POS_END_BOWDEN) * max(0, bowden_half - 2),

            optional_sensor(SENSOR_EXTRUDER_ENTRY, FILAMENT_POS_HOMED_ENTRY),

            homed_segment(FILAMENT_POS_HOMED_EXTRUDER, "Ex"),
            past(FILAMENT_POS_EXTRUDER_ENTRY),

            optional_sensor(SENSOR_TOOLHEAD, FILAMENT_POS_HOMED_TS),

            past(FILAMENT_POS_IN_EXTRUDER),
            nozzle_segment(),
        ]

        # Unlike the fill/marker helpers above, the EMPTY/UNLOADED text itself is
        # never second-guessed by a sensor -- gate_status is what the user (or
        # gate-map logic) declared, and that word should be trustworthy on its
        # own even while a sensor's real reading still draws filament above it.
        is_empty = pos == FILAMENT_POS_UNLOADED and gate_status == GATE_EMPTY

        if pos == FILAMENT_POS_LOADED:
            parts.append(" {5}{4}LOADED{0}{6}")
        elif pos == FILAMENT_POS_UNLOADED:
            parts.append(" {5}{4}%s{0}{6}" % ("EMPTY" if is_empty else "UNLOADED"))
        elif pos == FILAMENT_POS_UNKNOWN:
            parts.append(" {5}{4}UNKNOWN{0}{6}")
        elif direction == DIRECTION_LOAD:
            parts.append(" {5}{4}" + UI_ARROW_HOLLOW_RIGHT * 3 + "{0}{6}")
        elif direction == DIRECTION_UNLOAD:
            parts.append(" {5}{4}" + UI_ARROW_HOLLOW_LEFT * 3 + "{0}{6}")

        # A genuinely empty gate has no measurements to report -- neither does a
        # genuinely unknown position, for the same reason: there's nothing
        # meaningful to measure yet.
        if not is_empty and pos != FILAMENT_POS_UNKNOWN:
            encoder_str = (
                " {1}(e:%.1fmm){0}" % self.get_encoder_distance(dwell=None)
                if self.has_encoder() and self.mmu_unit().p.encoder_move_validation and self.gate_selected != TOOL_GATE_BYPASS
                else ""
            )
            parts.append(" {5}%.1fmm{6}%s" % (self.drive().get_filament_position(), encoder_str))

        visual = "".join(parts)

        last_home = visual.rfind(home)
        last_arrow = visual.rfind(arrow)

        visual = visual.replace(arrow, line)

        # Arrow-as-tip only applies "in transit" (no `home` present) -- a `home`
        # marks an exact arrival, so any leftover arrow elsewhere shouldn't also
        # compete for the tip. In bold, home and arrow are the same glyph, so
        # this is equivalent to "never restore", matching bold's all-solid look.
        if last_arrow != -1 and last_home == -1:
            visual = visual[:last_arrow] + arrow + visual[last_arrow + 1:]

        # bold: arrow==home, folds into `line` like every bold tip; thin: arrow
        # is the distinct tip glyph these placeholders should render as
        visual = visual.replace(TIP_OVERRIDE, line if bold else arrow)

        if color and gate >= 0:
            if has_residual:
                rgb_hex = MmuColorUtils.color_to_rgb_hex(residual_filament_color, UNKNOWN_FILAMENT_COLOR)
                visual = _color_filament(visual, rgb_hex, residual_line)
            else:
                visual = visual.replace(residual_line, line)

            rgb_hex = MmuColorUtils.color_to_rgb_hex(self.gate_color[gate], UNKNOWN_FILAMENT_COLOR)
            visual = _color_filament(visual, rgb_hex, line)

            # Must happen after gate_color coloring, else residual_filament_color's
            # own markup above would be overwritten
            visual = visual.replace(residual_line, line)

        return visual


    def _get_action_string(self, action=None):
        if action is None:
            action = self.action

        return ("Idle" if action == ACTION_IDLE else
                "Loading" if action == ACTION_LOADING else
                "Unloading" if action == ACTION_UNLOADING else
                "Loading Ext" if action == ACTION_LOADING_EXTRUDER else
                "Exiting Ext" if action == ACTION_UNLOADING_EXTRUDER else
                "Forming Tip" if action == ACTION_FORMING_TIP else
                "Cutting Tip" if action == ACTION_CUTTING_TIP else
                "Heating" if action == ACTION_HEATING else
                "Checking" if action == ACTION_CHECKING else
                "Homing" if action == ACTION_HOMING else
                "Selecting" if action == ACTION_SELECTING else
                "Cutting Filament" if action == ACTION_CUTTING_FILAMENT else
                "Purging" if action == ACTION_PURGING else
                "Preload" if action == ACTION_PRELOAD else
                "Unknown") # Error case - should not happen


    def _bowden_travel(self, use_encoder):
        if use_encoder:
            return self.get_encoder_distance(dwell=None)
        return self.drive().get_filament_position_at(self.reactor.monotonic())


    def _start_bowden_progress(self, start_pos):
        """
        Begin tracking a bowden move that starts start_pos from the end of the bowden it is leaving.
        The encoder is used only where it validates moves, otherwise filament movement
        """
        use_encoder = self.can_use_encoder()
        self.bowden_start_pos = (self._bowden_travel(use_encoder), start_pos, use_encoder)


    def _get_bowden_progress(self):
        """
        Where the filament is in the calibrated bowden: 0% at the gate homing point, 100% at the extruder entrance
        """
        if self.bowden_start_pos is not None:
            bowden_length = self.mmu_unit().calibrator.get_bowden_length()
            if bowden_length > 0:
                start, start_pos, use_encoder = self.bowden_start_pos
                moved = abs(self._bowden_travel(use_encoder) - start)
                unload = self.filament_direction == DIRECTION_UNLOAD
                if use_encoder and moved > 0 and not unload:
                    moved += self.get_encoder_dead_space() # Travelled before the encoder saw it
                progress = (moved + start_pos) / bowden_length
                if unload:
                    progress = 1 - progress
                return round(max(0, min(100, progress * 100)))
        return -1


    def _set_extruder_progress(self, from_gears=None):
        """
        Fix where the filament end is, as a distance past the extruder gears. Without one the
        filament position is taken to be relative to the nozzle, as it is throughout an unload
        """
        tetn = self.mmu_unit().toolhead_wrapper.p.toolhead_extruder_to_nozzle
        if from_gears is None:
            self.extruder_progress_ref = (-tetn, 0.)
        else:
            self.extruder_progress_ref = (self.drive().get_filament_position_at(self.reactor.monotonic()), from_gears)


    @contextlib.contextmanager
    def wrap_extruder_progress(self, from_gears=None):
        self._set_extruder_progress(from_gears)
        try:
            yield
        finally:
            self.extruder_progress_held = self._extruder_from_gears()
            self.extruder_progress_ref = None


    def _extruder_from_gears(self):
        """
        How far past the extruder gears the filament end is: live during an extruder move, then
        where that move left it until the filament position state changes. Loaded filament
        reaches the nozzle. None if not known
        """
        if self.extruder_progress_ref is not None:
            ref, from_gears = self.extruder_progress_ref
            return from_gears + self.drive().get_filament_position_at(self.reactor.monotonic()) - ref
        if self.extruder_progress_held is None and self.filament_pos == FILAMENT_POS_LOADED:
            return self.mmu_unit().toolhead_wrapper.p.toolhead_extruder_to_nozzle
        return self.extruder_progress_held


    def hold_extruder_progress(self, from_gears):
        """
        Fix where the filament end is known to rest, until the filament position state next changes
        """
        self.extruder_progress_held = from_gears


    def formed_tip_from_gears(self):
        """
        Where the filament end is as tip forming starts: at the nozzle less any park retraction, if not held elsewhere
        """
        from_gears = self._extruder_from_gears()
        if from_gears is None:
            from_gears = self.mmu_unit().toolhead_wrapper.p.toolhead_extruder_to_nozzle
        return from_gears - self.park_retracted_length()


    def _get_extruder_progress(self):
        """
        Where the filament end is in the extruder: 0% at the extruder gears, 100% at the nozzle
        """
        tetn = self.mmu_unit().toolhead_wrapper.p.toolhead_extruder_to_nozzle
        from_gears = self._extruder_from_gears()
        if from_gears is None or tetn <= 0:
            return -1
        return round(max(0, min(100, from_gears / tetn * 100)))


    def _get_filament_char(self, gate, show_letter=False, show_swatch=False, symbol=None):
        """
        Return a gate’s display character (swatch or status letter) based on UI and availability.

        Args:
            show_swatch: Flag to always return the swatch character
            show_letter: Flag to provide letter indication of "from spool" or "from buffer" if not forcing swatch
        """
        show_letter = (
            show_letter and
            self.mmu_unit(gate).has_filament_buffer() and
            not self.has_espooler(gate)
        )
        gate_status = self.gate_status[gate]

        swatch = "*" # Fallback character
        if self.p.console_show_filament_color:
            symbol = symbol or UI_SOLID_SQUARE
            rgb_hex = MmuColorUtils.color_to_rgb_hex(self.gate_color[gate], UNKNOWN_FILAMENT_COLOR)
            swatch = '{{%s}}%s{{}}' % (rgb_hex, symbol)

        if self.endless_spool_enabled and gate == self.p.endless_spool_eject_gate:
            return "W" # Always show waste gate for filament tips if configured
        elif gate_status == GATE_AVAILABLE_FROM_BUFFER:
            return "B" if show_letter and not show_swatch else swatch
        elif gate_status == GATE_AVAILABLE:
            return "S" if show_letter and not show_swatch else swatch
        elif gate_status == GATE_EMPTY:
            return "-" if show_letter or show_swatch else UI_SEPARATOR

        return "?" if show_letter or show_swatch else swatch


    def _mmu_visual_to_string(self):
        """
        Build a multi-line ASCII visualization of units, gates, tools, availability, and selection state.
        """
        divider = UI_SPACE + UI_SEPARATOR + UI_SPACE
        msg_units = "Unit : "
        msg_gates = "Gate : "
        msg_tools = "Tools: "
        msg_avail = "Avail: "
        msg_selct = "Selct: "
        bypass_shown = False

        bypass_has_filament = (
            self.gate_selected == TOOL_GATE_BYPASS and
            self.filament_pos >= FILAMENT_POS_START_BOWDEN
        )
        if bypass_has_filament:
            bypass_fil_swatch = UI_SOLID_SQUARE
            bypass_ext_swatch = UI_SOLID_TRIANGLE
        else:
            bypass_fil_swatch = bypass_ext_swatch = UI_SEPARATOR

        for unit in self.mmu_machine.units:
            show_bypass = unit is self.mmu_machine.unit_with_bypass
            gate_indices = list(range(unit.first_gate, unit.first_gate + unit.num_gates))

            if show_bypass:
                gate_indices.append(TOOL_GATE_BYPASS) # Show on right of unit
                bypass_shown = True

            is_last = unit is self.mmu_machine.units[-1]
            sep = ("|" + divider) if not is_last else "|"
            tool_strings = []
            select_strings = []
            fil_swatch = UI_SEPARATOR
            selct_char = "~" if unit.selector.is_homed else "X"
            for g in gate_indices:

                if g == TOOL_GATE_BYPASS:
                    msg_gates += "|Byp"
                    tool_strings.append(f"| - ")
                    msg_avail += f"| {bypass_fil_swatch} "

                else:
                    msg_gates += "".join("|{:^3}".format(g) if g < 10 else "| {:2}".format(g))

                    fc = self._get_filament_char(g)
                    fcs = self._get_filament_char(g, show_letter=True, show_swatch=True)
                    msg_avail += "".join("|%s%s%s" % (fc, fcs, fc))

                    tool_str = "+".join("T%d" % t for t in range(self.num_gates) if self.ttg_map[t] == g)
                    tool_strings.append(("|%s " % (tool_str if tool_str else " {} ".format(UI_SEPARATOR)))[:4])

                if g == self.gate_selected:
                    if g == TOOL_GATE_BYPASS:
                        ext_swatch = bypass_ext_swatch
                    elif self.gate_status[g] != GATE_EMPTY:
                        ext_swatch = self._get_filament_char(g, symbol=UI_SOLID_TRIANGLE)
                    else:
                        ext_swatch = UI_SEPARATOR
                    select_strings.append(f"|\\{ext_swatch}/|")
                else:
                    select_strings.append(selct_char * 4)

            unit_str = "{0:-^{width}}".format( " " + str(unit.name) + " ", width=len(gate_indices) * 4 + 1)
            msg_units += unit_str + (divider if not is_last else "")
            msg_gates += sep
            msg_avail += sep
            msg_tools += "".join(tool_strings) + sep
            unit_selection = "".join(select_strings)
            if self.gate_selected not in gate_indices:
                unit_selection += selct_char
            msg_selct += unit_selection + (divider if not is_last else "")
            msg_selct = msg_selct.replace("*", fil_swatch)

        if self.gate_selected == TOOL_GATE_BYPASS and not bypass_shown:
            msg_tools += f" {UI_SEPARATOR} |ByP|"
            msg_avail += f" {UI_SEPARATOR} | {bypass_fil_swatch} |"
            msg_selct += f" {UI_SEPARATOR} {UI_SEPARATOR}\\{bypass_ext_swatch}/{UI_SEPARATOR}"

        lines = [msg_units] if len(self.mmu_machine.units) > 1 else []
        lines.extend([msg_gates, msg_tools, msg_avail, msg_selct])
        msg = "\n".join(lines)
        if self.tool_selected != TOOL_GATE_UNKNOWN:
            msg += " " + self.selected_tool_string()
        return msg


# -----------------------------------------------------------------------------------------------------------
# SWAP STATISTIC FUNCTIONS AND REPORTING
# -----------------------------------------------------------------------------------------------------------

    def _sample_stats(self, values):
        mean = stdev = vmin = vmax = 0.
        if values:
            mean = sum(values) / len(values)
            diff2 = [( v - mean )**2 for v in values]
            stdev = math.sqrt( sum(diff2) / max((len(values) - 1), 1))
            vmin = min(values)
            vmax = max(values)
        return {'mean': mean, 'stdev': stdev, 'min': vmin, 'max': vmax, 'range': vmax - vmin}


    def _reset_statistics(self):
        self.statistics = {}
        self.last_statistics = {}
        self.track = {}
        self.gate_statistics = []
        for _ in range(self.num_gates):
            self.gate_statistics.append(dict(EMPTY_GATE_STATS_ENTRY))
        self._reset_job_statistics()


    def _reset_job_statistics(self):
        self.job_statistics = {}


    def _track_time_start(self, name):
        self.track[name] = self.toolhead.get_last_move_time()


    def _track_time_end(self, name):
        if name not in self.track:
            return # Timer not initialized
        self.statistics.setdefault(name, 0)
        self.job_statistics.setdefault(name, 0)
        elapsed = float(self.toolhead.get_last_move_time() - self.track[name])
        self.statistics[name] += elapsed
        self.job_statistics[name] += elapsed
        self.last_statistics[name] = elapsed


    @contextlib.contextmanager
    def _wrap_track_time(self, name):
        self._track_time_start(name)
        try:
            yield self
        finally:
            self._track_time_end(name)


    def _track_swap_completed(self):
        self.statistics.setdefault('total_swaps', 0)
        self.job_statistics.setdefault('total_swaps', 0)
        self.statistics.setdefault('swaps_since_pause', 0)
        self.statistics.setdefault('swaps_since_pause_record', 0)

        self.statistics['swaps_since_pause'] += 1
        self.statistics['swaps_since_pause_record'] = max(self.statistics['swaps_since_pause_record'], self.statistics['swaps_since_pause'])
        self.statistics['total_swaps'] += 1
        self.job_statistics['total_swaps'] += 1


    def _track_pause_start(self):
        self.statistics.setdefault('total_pauses', 0)
        self.job_statistics.setdefault('total_pauses', 0)

        self.statistics['total_pauses'] += 1
        self.job_statistics['total_pauses'] += 1
        self.statistics['swaps_since_pause'] = 0

        self._track_time_start('pause')
        self._track_gate_statistics('pauses', self.gate_selected)


    def _track_pause_end(self):
        self._track_time_end('pause')


    # Per gate tracking
    def _track_gate_statistics(self, key, gate, count=1):
        try:
            if gate >= 0:
                if isinstance(count, float):
                    self.gate_statistics[gate][key] = round(float(self.gate_statistics[gate][key] + count), 3)
                else:
                    self.gate_statistics[gate][key] += count
        except Exception as e:
            self.log_debug("Exception whilst tracking gate stats: %s" % str(e))


    def _seconds_to_short_string(self, seconds):
        if isinstance(seconds, (float, int)) or seconds.isnumeric():
            if seconds < 60:
                # Round to the digits shown below before splitting, so 21.99 becomes 22.0 and not 21.10
                ms = int(round(seconds * 1000, 0))
                seconds = round(ms, -1 if ms < 9995 else -2) / 1000

            s = int(seconds)
            h = s // 3600
            m = (s // 60) % 60
            ms = int(round((seconds * 1000) % 1000, 0))
            s = s % 60

            if h > 0:
                return "{hour}:{min:0>2}:{sec:0>2}".format(hour=h, min=m, sec=s)
            if m > 0:
                return "{min}:{sec:0>2}".format(min=m, sec=s)
            if s >= 10:
                return "{sec}.{tenths}".format(sec=s, tenths=int(round(ms / 100, 0)))
            return "{sec}.{hundreds:0>2}".format(sec=s, hundreds=int(round(ms / 10, 0)))
        return seconds


    def _seconds_to_string(self, seconds):
        result = ""
        hours = int(math.floor(seconds / 3600.))
        if hours >= 1:
            result += "%d hours " % hours
        minutes = int(math.floor(seconds / 60.) % 60)
        if hours >= 1 or minutes >= 1:
            result += "%d minutes " % minutes
        result += "%d seconds" % int((math.floor(seconds) % 60))
        return result


    def _swap_statistics_to_string(self, total=True, detail=False):
        #
        # +-----------+---------------------+----------------------+----------+
        # |  114(46)  |      unloading      |       loading        | complete |
        # |   swaps   | pre  |   -   | post | pre  |   -   | post  |   swap   |
        # +-----------+------+-------+------+------+-------+-------+----------+
        # |   total   | 0:07 | 47:19 | 0:00 | 0:01 | 37:11 | 33:39 |  2:00:38 |
        # |     - avg | 0:00 |  0:24 | 0:00 | 0:00 |  0:19 |  0:17 |     1:03 |
        # | this job  | 0:00 | 10:27 | 0:00 | 0:00 |  8:29 |  8:30 |    28:02 |
        # |     - avg | 0:00 |  0:13 | 0:00 | 0:00 |  0:11 |  0:11 |     0:36 |
        # |      last | 0:00 |  0:12 | 0:00 | 0:00 |  0:10 |  0:14 |     0:39 |
        # +-----------+------+-------+------+------+-------+-------+----------+
        # Time spent paused: ...
        #
        msg = "MMU Statistics:\n"
        lifetime = self.statistics
        job = self.job_statistics
        last = self.last_statistics
        total = self.p.console_always_output_full or total or not self.is_in_print()

        table_column_order = ['pre_unload', 'form_tip', 'unload', 'post_unload', 'pre_load', 'load', 'purge', 'post_load', 'total']
        table_include_columns = self._list_intersection(table_column_order, self.p.console_stat_columns if not detail else table_column_order) # To maintain the correct order and filter incorrect ones

        table_row_options = ['total', 'total_average', 'job', 'job_average', 'last']
        table_include_rows = self._list_intersection(self.p.console_stat_rows, table_row_options) # Keep the user provided order

        # Remove totals from table if not in print and not forcing total
        if not self.p.console_always_output_full and not total:
            if 'total'         in table_include_rows: table_include_rows.remove('total')
            if 'total_average' in table_include_rows: table_include_rows.remove('total_average')
        if not self.is_in_print():
            if 'job'           in table_include_rows: table_include_rows.remove('job')
            if 'job_average'   in table_include_rows: table_include_rows.remove('job_average')

        if len(table_include_rows) > 0:
            # Map the row names (as described in macro_vars) to the proper values. stats is mandatory
            table_rows_map = {
                'total':         {'stats': lifetime, 'name': 'total '},
                'total_average': {'stats': lifetime, 'name': UI_CASCADE + ' avg', 'devide': lifetime.get('total_swaps', 1)},
                'job':           {'stats': job,      'name': 'this job '},
                'job_average':   {'stats': job,      'name': UI_CASCADE + ' avg', 'devide': job.get('total_swaps', 1)},
                'last':          {'stats': last,     'name': 'last'}
            }
            # Map the saved timing values to proper column titles
            table_headers_map = {
                'pre_unload': 'pre',
                'form_tip': 'tip',
                'unload': '-',
                'post_unload': 'post',
                'pre_load': 'pre',
                'load': '-',
                'purge': 'purge',
                'post_load': 'post',
                'total': 'swap'
            }
            # Group the top headers map. Omit the first column, because that'll be filled with the nr. of swaps
            table_extra_headers_map = {
                'unloading': ['pre_unload', 'form_tip', 'unload', 'post_unload'],
                'loading': ['pre_load', 'load', 'purge', 'post_load'],
                'complete': ['total']
            }
            # Extract the table headers that will be used
            table_headers = [table_headers_map[key] for key in table_include_columns]
            # Insert the first column. This is normally empty but will sit below the number of swaps
            table_headers.insert(0, 'swaps')

            # Filter out the top (group) headers ( If none of the unload columns are present, unloading can be removed)
            table_extra_headers = [key for key, values in table_extra_headers_map.items() if self._list_intersection(values, table_include_columns)]

            # Dictionary keys have no predefined order, so re-order them (Lucky the columns are alphabetical)
            table_extra_headers.sort(reverse=True)
            # Include the number of swaps in the top-left corner of the table
            if self.is_in_print():
                if total:
                    table_extra_headers.insert(0, '%d(%d)' % (lifetime.get('total_swaps', 0), job.get('total_swaps', 0)))
                else:
                    table_extra_headers.insert(0, '%d' % (job.get('total_swaps', 0)))
            else:
                table_extra_headers.insert(0, '%d' % (lifetime.get('total_swaps', 0)))

            # Build the table and populate with times
            table = []
            for row in table_include_rows:
                name = table_rows_map[row].get('name', row)
                stats = table_rows_map[row]['stats']
                devide = max(1, table_rows_map[row].get('devide', 1))
                table.append([name])
                table[-1].extend(["-" if key not in stats else self._seconds_to_short_string(stats.get(key, 0) / devide) for key in table_include_columns])

            # Calculate the needed column widths (The +2 is for a margin on both ends)
            column_extra_header_widths = [len(table_extra_header) + 2 for table_extra_header in table_extra_headers]
            column_widths =              [max(len(table_headers[c]), max(len(row[c]) for row in table)) + 2 for c in range(len(table_include_columns) + 1) ]

            # If an 'extra_header' is wider then the sum of the columns beneath it, widen up those columns
            for i, w in enumerate(column_extra_header_widths):
                start = sum(max(1, len(self._list_intersection(table_extra_headers_map.get(table_extra_header, ['']), table_include_columns)))
                    for table_extra_header in table_extra_headers[0:i])
                end = start + max(1, len(self._list_intersection(table_extra_headers_map.get(table_extra_headers[i], ['']), table_include_columns)))
                while (sum(column_widths[start:end]) + (end - start - 1)) < w:
                    for c in range(start, end):
                        column_widths[c] += 1
                column_extra_header_widths[i] = sum(column_widths[start:end]) + (end - start - 1)

            # Build the table header
            msg += UI_BOX_TL + UI_BOX_T.join([UI_BOX_H * width for width in column_extra_header_widths]) + UI_BOX_TR + "\n"
            msg += UI_BOX_V  + UI_BOX_V.join([table_extra_headers[i].center(column_extra_header_widths[i], UI_SEPARATOR)
                for i in range(len(column_extra_header_widths))]) + UI_BOX_V + "\n"
            msg += UI_BOX_V  + UI_BOX_V.join([table_headers[i].center(column_widths[i], UI_SEPARATOR)
                for i in range(len(column_widths))]) + UI_BOX_V + "\n"
            msg += UI_BOX_L  + UI_BOX_M.join([UI_BOX_H * (width) for width in column_widths]) + UI_BOX_R + "\n"

            # Build the table body
            for row in table:
                msg += UI_BOX_V + UI_BOX_V.join([row[i].rjust(column_widths[i] - 1, UI_SEPARATOR) + UI_SEPARATOR
                    for i in range(len(column_widths))]) + UI_BOX_V + "\n"

            # Table footer
            msg += UI_BOX_BL    + UI_BOX_B.join([UI_BOX_H * width for width in column_widths]) + UI_BOX_BR + "\n"

        # Pause data
        if total:
            msg += "\n%s spent paused over %d pauses (All time)" % (self._seconds_to_short_string(lifetime.get('pause', 0)), lifetime.get('total_pauses', 0))
        if self.is_in_print():
            msg += "\n%s spent paused over %d pauses (This job)" % (self._seconds_to_short_string(job.get('pause', 0)), job.get('total_pauses', 0))
            if self.slicer_tool_map['total_toolchanges'] is not None:
                msg += "\n%d / %d toolchanges" % (self.num_toolchanges, self.slicer_tool_map['total_toolchanges'])
            else:
                msg += "\n%d toolchanges" % self.num_toolchanges
        msg += "\nNumber of swaps since last incident: %d (Record: %d)" % (lifetime.get('swaps_since_pause', 0), lifetime.get('swaps_since_pause_record', 0))

        return msg


    def _list_intersection(self, list1, list2):
        result = []
        for item in list1:
            if item in list2:
                result.append(item)
        return result


    def _dump_statistics(self, force_log=False, total=False, job=False, gate=False, detail=False, showcounts=False):
        msg = ""
        if self.p.log_statistics or force_log:
            if job or total:
                msg += self._swap_statistics_to_string(total=total, detail=detail)

            if gate:
                m,d = self._gate_statistics_to_string()
                msg += "\n\n" if msg != "" else ""
                msg += m

                if detail:
                    msg += "\n" if msg != "" else ""
                    msg += d

        if showcounts and self.counters:
            if msg:
                msg += "\n\n"
            msg += "Consumption counters:\n"
            for counter, metric in self.counters.items():
                if metric['limit'] >= 0 and metric['count'] > metric['limit']:
                    msg += "Count %s: %d (above limit %d), Warning: %s" % (counter, metric['count'], metric['limit'], metric.get('warning', ""))
                elif metric['limit'] >= 0:
                    msg += "Count %s: %d (limit %d%s)\n" % (counter, metric['count'], metric['limit'], ", will pause" if metric.get('pause', False) else "")
                else:
                    msg += "Count %s: %d\n" % (counter, metric['count'])

        if msg:
            self.log_always(msg)


    def _gate_statistics_to_string(self):
        msg = "Gate Statistics:\n"
        dbg = ""
        t = self.p.console_gate_stat
        for gate in range(self.num_gates):
            gate_has_encoder = self.can_use_encoder(gate)
            #rounded = {k:round(v,1) if isinstance(v,float) else v for k,v in self.gate_statistics[gate].items()}
            rounded = self.gate_statistics[gate]
            load_slip_percent = (rounded['load_delta'] / rounded['load_distance']) * 100 if rounded['load_distance'] != 0. else 0.
            unload_slip_percent = (rounded['unload_delta'] / rounded['unload_distance']) * 100 if rounded['unload_distance'] != 0. else 0.
            quality = rounded['quality']

            # Give the gate a reliability grading based on "quality" which is based on slippage
            if t == "percentage":
                status = f"{min(100, round(quality * 100, 1))}%" if quality >= 0 else "n/a"
            else:
                ratings = [
                    (0.985, UI_EMOTICONS[1], "Perfect"),
                    (0.965, UI_EMOTICONS[2], "Great"),
                    (0.950, UI_EMOTICONS[3], "Good"),
                    (0.925, UI_EMOTICONS[4], "Marginal"),
                    (0.900, UI_EMOTICONS[5], "Degraded"),
                    (0.850, UI_EMOTICONS[6], "Poor"),
                ]

                if quality < 0:
                    status = UI_EMOTICONS[0] if t == "emoticon" else "n/a"
                else:
                    status = UI_EMOTICONS[7] if t == "emoticon" else "Terrible"
                    for threshold, emoticon, label in ratings:
                        if quality >= threshold:
                            status = emoticon if t == "emoticon" else label
                            break

            msg += f"{gate}:{status}"
            if gate < self.num_gates - 1:
                msg += ", "

            # Raw metrics
            quality_percent = rounded["quality"] * 100.0 if rounded["quality"] >= 0.0 else 0.0
            dbg += f"\nGate {gate}: "

            if gate_has_encoder:
                dbg += (
                    f"Load: {rounded['load_distance']:.1f}mm (slippage: {load_slip_percent:.1f}%)"
                    f"; Unload: {rounded['unload_distance']:.1f}mm (slippage: {unload_slip_percent:.1f}%)"
                )
            else:
                dbg += (
                    f"Load: {rounded['load_distance']:.1f}mm"
                    f"; Unload: {rounded['unload_distance']:.1f}mm"
                )

            dbg += (
                f"; Failures: (load: {rounded['load_failures']} "
                f"unload: {rounded['unload_failures']} "
                f"pauses: {rounded['pauses']})"
                f"; Quality: {quality_percent:.1f}%"
            )

        return msg, dbg


    def _persist_gate_statistics(self):
        for gate in range(self.num_gates):
            mmu_unit = self.mmu_unit(gate)
            self.var_manager.set("%s%d" % (VARS_MMU_GATE_STATISTICS_PREFIX, mmu_unit.local_gate(gate)), self.gate_statistics[gate], namespace=mmu_unit.name)
        self.var_manager.write()


    def _persist_swap_statistics(self):
        self.statistics = {key: round(float(value), 2) if isinstance(value, float) else value for key, value in self.statistics.items()}
        self.var_manager.set(VARS_MMU_SWAP_STATISTICS, self.statistics, write=True)



# -----------------------------------------------------------------------------------------------------------
# GATE MAP / TTG MAP ACCESSOR PROPERTIES
# (gate maps are now in separate module but this keeps accessors intact
# -----------------------------------------------------------------------------------------------------------

    @property
    def default_idle_timeout(self):
        """Idle timeout to restore: the parameter, or Klipper's own [idle_timeout] while it is left at -1"""
        configured = self.p.default_idle_timeout
        return self.klipper_idle_timeout if configured < 0 else configured

    @property
    def gate_status(self):
        return self.gate_maps.gate_status

    @property
    def gate_filament_name(self):
        return self.gate_maps.gate_filament_name

    @property
    def gate_material(self):
        return self.gate_maps.gate_material

    @property
    def gate_vendor(self):
        return self.gate_maps.gate_vendor

    @property
    def gate_color(self):
        return self.gate_maps.gate_color

    @property
    def gate_temperature(self):
        return self.gate_maps.gate_temperature

    @property
    def gate_spool_id(self):
        return self.gate_maps.gate_spool_id

    @property
    def gate_speed_override(self):
        return self.gate_maps.gate_speed_override

    @property
    def gate_spool_rfid(self):
        return self.gate_maps.gate_spool_rfid

    @property
    def gate_remaining_weight(self):
        return self.gate_maps.gate_remaining_weight

    @property
    def gate_initial_weight(self):
        return self.gate_maps.gate_initial_weight

    @property
    def gate_color_rgb(self):
        return self.gate_maps.gate_color_rgb

    @property
    def gate_td(self):
        return self.gate_maps.gate_td

    @property
    def gate_td1_color(self):
        return self.gate_maps.gate_td1_color

    @property
    def endless_spool_enabled(self):
        return self.gate_maps.endless_spool_enabled

    @endless_spool_enabled.setter
    def endless_spool_enabled(self, value):
        self.gate_maps.endless_spool_enabled = value

    @property
    def endless_spool_groups(self):
        return self.gate_maps.endless_spool_groups

    @property
    def slicer_color_rgb(self):
        return self.gate_maps.slicer_color_rgb

    @property
    def ttg_map(self):
        return self.gate_maps.ttg_map

    @property
    def slicer_tool_map(self):
        return self.gate_maps.slicer_tool_map

    @property
    def active_filament(self):
        # The selected gate's filament. Built on read so a gate-map edit is always reflected
        gate = self.gate_selected
        if gate == TOOL_GATE_BYPASS:
            return self.bypass_filament
        if gate < 0:
            return {}
        return {
            'filament_name': self.gate_filament_name[gate],
            'material': self.gate_material[gate],
            'vendor': self.gate_vendor[gate],
            'color': self.gate_color[gate],
            'td': self.gate_td[gate],
            'spool_id': self.gate_spool_id[gate],
            'temperature': self.gate_temperature[gate],
        }


# -----------------------------------------------------------------------------------------------------------
# MMU PRINT STATE MACHINE ACCESSOR METHODS
# (printer state is now in own module but this keeps landing sites intact)
# -----------------------------------------------------------------------------------------------------------

    def is_printing(self, force_in_print=False): # Actively printing and not paused
        return self.psm.is_printing(force_in_print)

    def is_in_print(self, force_in_print=False): # Printing or paused
        return self.psm.is_in_print(force_in_print)

    def is_mmu_paused(self): # The MMU is paused
        return self.psm.is_mmu_paused()

    def is_mmu_paused_and_locked(self): # The MMU is paused (and locked)
        return self.psm.is_mmu_paused_and_locked()

    def is_in_endstate(self):
        return self.psm.is_in_endstate()

    def is_in_standby(self):
        return self.psm.is_in_standby()

    def is_printer_printing(self):
        return self.psm.is_printer_printing()

    def is_printer_paused(self):
        return self.psm.is_printer_paused()

    def is_paused(self):
        return self.psm.is_paused()

    def wakeup(self):
        self.psm.wakeup()

    def print_event(self, command):
        self.psm.print_event(command)

    def set_print_state(self, print_state, call_macro=True):
        self.psm.set_print_state(print_state, call_macro=call_macro)

    def on_print_start(self, pre_start_only=False):
        self._clear_pending() # A pending shared-NFC spool_id must not fire once a print begins
        self.psm.on_print_start(pre_start_only=pre_start_only)

    def fix_started_state(self):
        self.psm.fix_started_state()

    def on_print_end(self, state="complete"):
        self.psm.on_print_end(state=state)


# -----------------------------------------------------------------------------------------------------------
# MMU LOGGER ACCESSOR METHODS
# (logging is now in own module but this keeps landing sites intact)
# -----------------------------------------------------------------------------------------------------------

    def _persist_counters(self):
        self.var_manager.set(VARS_MMU_COUNTERS, self.counters, write=True)

    def log_to_file(self, msg, prefix='> '):
        self.logger.log_to_file(msg, prefix)

    def log_assertion(self, msg, exc_info=None, color=False):
        self.logger.log_assertion(msg, exc_info, color)

    def log_error(self, msg, color=False):
        self.logger.log_error(msg, color)

    def log_warning(self, msg):
        self.logger.log_warning(msg)

    def log_always(self, msg, color=False):
        self.logger.log_always(msg, color)

    def log_info(self, msg, color=False):
        self.logger.log_info(msg, color)

    def log_debug(self, msg):
        self.logger.log_debug(msg)

    def log_trace(self, msg):
        self.logger.log_trace(msg)

    def log_trace_entry(self, msg):
        self.logger.log_trace_entry(msg)

    def log_trace_exit(self, msg):
        self.logger.log_trace_exit(msg)

    def log_enabled(self, level):
        return self.logger.log_enabled(level)


# -----------------------------------------------------------------------------------------------------------
# MMU STATE FUNCTIONS
# -----------------------------------------------------------------------------------------------------------

    def _idle_timeout_time(self, eventtime):
        """
        Expected idle expiry if nothing moves and G-code is free. None unless counting.
        """
        idle_timeout = self.printer.lookup_object("idle_timeout", None)
        if idle_timeout is None or self.toolhead is None or idle_timeout.state != "Ready":
            return None
        if idle_timeout.idle_timeout <= 0.: # Kalico allows disabling the idle timeout
            return None
        print_time, est_print_time, lookahead_empty = self.toolhead.check_busy(eventtime)
        if not lookahead_empty:
            return None
        timer = getattr(idle_timeout, 'timeout_timer', None)
        waketime = getattr(timer, 'waketime', self.reactor.NEVER)
        if waketime == self.reactor.NEVER:
            return None
        # SET_IDLE_TIMEOUT in Ready schedules a full timeout from now, even
        # when the toolhead has already been idle for longer than that timeout.
        # Expiry cannot precede that callback (or a retry while G-code is busy).
        deadline = eventtime + idle_timeout.idle_timeout - max(0., est_print_time - print_time)
        return round(max(waketime, deadline))


    def _setup_hotend_off_timer(self):
        self.hotend_off_timer = self.reactor.register_timer(self._hotend_off_handler, self.reactor.NEVER)


    def set_hotend_off_timer(self, delay=None):
        """
        Turn the paused extruder's heater off after delay seconds, or never if no delay is given
        """
        self.hotend_off_time = None if delay is None else round(self.reactor.monotonic() + delay, 1)
        self.reactor.update_timer(self.hotend_off_timer, self.reactor.NEVER if delay is None else self.hotend_off_time)


    def _hotend_off_handler(self, eventtime):
        self.hotend_off_time = None
        if not self.is_printing():
            self.log_info("Disabled extruder heater")
            self._set_extruder_temperature(0, self.psm.paused_extruder)
        return self.reactor.NEVER


    def set_pending_spool_id(self, next_spool_id):
        """
        Public method for initiating the next spoolman spool id

        Args:
          next_spool_id valid spoolman id, <= 0 to cancel pending
        """
        if next_spool_id > 0:
            self.pending_spool_id = next_spool_id
            # A resolved spool is authoritative over any staged tag metadata, but keep the uid
            # so it can still be recorded on the gate once applied
            self.pending_tag = (self.pending_tag[0], None) if self.pending_tag is not None else None
            self._arm_pending_timer()
            self.log_info(f"Spool ID: Assignment of {next_spool_id} will timeout in {self.p.spoolman_pending_id_timeout} seconds")
            self._pending_led_sync()
        else:
            if self.pending_spool_id > 0:
                self.log_info("Spool ID: Automatic assignment of id cancelled")
            self.pending_spool_id = -1
            # Keep a staged tag or measurement pending (with a fresh timeout window) so it
            # still populates the gate on an unknown-tag result; otherwise disable the
            # timer to prevent reuse. Anything staged renews the window, including a bare
            # uid: too weak to light the overlay, but it must still expire on time rather
            # than stay armed until a restart.
            self._arm_pending_timer(self.pending_staged)
            self._pending_led_sync()


    def nfc_lookup_resolved(self, reread=False):
        """
        Called when an in-flight shared NFC spool lookup completes - via a
        MMU_GATE_MAP NEXT_SPOOLID callback (success, or -1/-2 failure) or the
        safety-net timeout. Releases the guard so the shared reader(s) resume.

        reread=True (recoverable failure, NEXT_SPOOLID=-1) also lets readers
        re-read the same tag immediately; a definitive "unknown tag" (-2) or a
        success passes reread=False so the tag isn't re-scanned.
        """
        self._nfc_set_lookup_pending(False, reread=reread)


    def _nfc_set_lookup_pending(self, pending, reread=False):
        """
        Arm/release the shared NFC lookup guard, broadcasting to every unit's
        NFC manager. Idempotent: a no-op state change fires no event, so a late
        NEXT_SPOOLID arriving after the timeout already resolved is harmless.
        """
        pending = bool(pending)
        if pending == self.nfc_lookup_pending:
            return
        self.nfc_lookup_pending = pending
        if pending:
            self.reactor.update_timer(self.nfc_lookup_timeout_timer, self.reactor.monotonic() + NFC_LOOKUP_TIMEOUT)
            self.printer.send_event("mmu:spoolid_pending")
        else:
            self.reactor.update_timer(self.nfc_lookup_timeout_timer, self.reactor.NEVER)
            self.printer.send_event("mmu:spoolid_not_pending", reread)


    def _nfc_lookup_timeout_handler(self, eventtime):
        self.log_debug("NFC: shared spool lookup timed out without a NEXT_SPOOLID result - releasing guard")
        self._nfc_set_lookup_pending(False, reread=False)
        return self.reactor.NEVER


    def _setup_pending_timer(self):
        self.pending_timer = self.reactor.register_timer(self._pending_timer_handler, self.reactor.NEVER)


    def pending_nfc_tag_status(self):
        """The tag a shared reader has staged, as status subscribers see it, else None."""
        if self.pending_tag is None or self.pending_tag_source is None:
            return None
        unit, deep_read = self.pending_tag_source
        return dict(uid=self.pending_tag[0], unit=unit, deep_read=deep_read)


    def pending_td1_status(self):
        """The reading an off-path TD-1 has staged, as status subscribers see it, else None."""
        staged = self.pending_measurement
        if staged is None:
            return None
        return dict(td=staged['td'], color=staged['color'], scan_time=staged['scan_time'])


    def _arm_pending_timer(self, armed=True):
        """
        Start the pending window afresh, or end it. The deadline is kept for status
        subscribers and any telemetry capture reads the change now.
        """
        deadline = self.reactor.monotonic() + self.p.spoolman_pending_id_timeout if armed else None
        was_armed = self.pending_spool_id_timeout is not None
        self.pending_spool_id_timeout = None if deadline is None else round(deadline)
        self.reactor.update_timer(self.pending_timer, self.reactor.NEVER if deadline is None else deadline)
        if armed or was_armed:
            self.movement_telemetry.state_changed()


    def _pending_timer_handler(self, eventtime):
        self.log_info("Spool ID: Automatic assignment of id timed out")
        self._clear_pending()
        # The tag may still be presented on the shared reader: drop the read dedupe so it
        # can re-trigger a fresh lookup (re-establishing the pending) without having to be
        # removed and re-presented. Deliberately NOT done when a pending is consumed - the
        # just-loaded spool's tag must not immediately create a new pending.
        #
        # NFC only. A tag is read at a distance and is normally lifted away between
        # presentations, so one still in the field means the user is still holding it
        # there. Filament sits in a TD-1 until somebody pulls it out, so re-staging on
        # every timeout would re-arm for ever - it needs a different filament (see
        # MmuTd1Manager.same_filament) or an actual removal.
        for unit in self.mmu_machine.units:
            if unit.nfc_manager is not None:
                unit.nfc_manager.allow_reread()
        return self.reactor.NEVER


    def clear_pending_tag(self):
        """
        Drop what a shared NFC read staged, leaving any other source alone.

        Takes the resolved spool_id with the tag, because that is what resolving the tag
        produced - keeping it would apply a spool to a gate whose RFID was just discarded.
        A spool_id staged by hand has no tag beside it and is therefore left, which is how
        the two are told apart without tracking provenance. Returns whether anything went.
        """
        if self.pending_tag is None:
            return False
        self.pending_tag = None
        self.pending_tag_source = None
        self.pending_spool_id = -1
        self._settle_pending()
        return True


    def clear_pending_measurement(self):
        """
        Drop what an off-path TD-1 read staged, leaving any other source alone.

        Returns whether anything went.
        """
        if self.pending_measurement is None:
            return False
        self.pending_measurement = None
        self._settle_pending()
        return True


    def _settle_pending(self):
        """
        Tidy up after clearing one source of a pending.

        End the pending outright once nothing is left to apply; otherwise leave the
        deadline where it is and just re-sync the overlay. Deliberately not a restart: a
        clear is not a staging, so whatever survives keeps the window it already had.
        """
        if self.pending_staged:
            self._pending_led_sync()
            self.movement_telemetry.state_changed()
        else:
            self._clear_pending()


    def cancel_pending(self):
        """
        Drop everything staged for the next gate - spool_id, tag and measurement.

        For a deliberate user cancel, which is a different thing from a failed lookup: a
        failure keeps a staged tag so it can still populate whichever gate loads next,
        whereas the user has said no. The read dedupe is left alone, so a tag still
        presented to a shared reader does not immediately re-stage itself.
        """
        if self.pending_staged:
            self.log_info("Spool ID: Pending assignment cancelled")
        self._clear_pending()


    def _clear_pending(self):
        """
        Clear any pending spool_id, staged tag and staged measurement together, and
        disable the timeout timer. Keeps the three in lockstep from a single place.
        """
        self.pending_spool_id = -1
        self.pending_tag = None
        self.pending_tag_source = None
        self.pending_measurement = None
        self._arm_pending_timer(False)
        self._pending_led_stop() # End the base pending overlay (phase + warn timer + repaint)


    def _check_pending_filament(self, gate, pending=None):
        """
        Apply a pending shared-NFC result to 'gate'.

        By default consumes the live pending state - used by the entry-sensor insert path,
        which runs before any movement action. Preload passes a (spool_id, tag) tuple it
        grabbed earlier (_grab_pending) so the value survives its own selector/homing moves
        and the generic cancellation in _set_action.

        A resolved Spoolman spool_id takes precedence (Spoolman is the source of truth);
        otherwise, if a staged tag exists (uid, with or without metadata), apply that to the
        gate map directly. Either way the (live) pending state is cleared afterwards.
        """
        spool_id, tag, measured = (
            (self.pending_spool_id, self.pending_tag, self.pending_measurement)
            if pending is None else pending)

        if spool_id > 0 and self.p.spoolman_support != SPOOLMAN_PULL:
            self.log_info("Spool ID: %s automatically assigned to gate %d" % (spool_id, gate))
            self.gate_maps.renew_gate_map() # Ensure webhooks sees get_status() change
            mod_gate_ids = self.gate_maps.assign_spool_id(gate, spool_id)
            if tag is not None:
                self.gate_maps.set_gate_filament_from_tag(gate, rfid=tag[0]) # Also persists
            else:
                self.gate_maps.persist_gate_map(spoolman_sync=False) # Local-only; spoolman sync below

            # Request sync and update of filament attributes from Spoolman
            if self.p.spoolman_support == SPOOLMAN_PUSH:
                self._spoolman_push_gate_map(mod_gate_ids)
            elif self.p.spoolman_support == SPOOLMAN_READONLY:
                self._spoolman_update_filaments(mod_gate_ids)

        elif tag is not None:
            uid, metadata = tag
            self._apply_tag_to_gate(gate, uid, metadata)

        # After the branches above: establishing identity clears measurements, so
        # applying here is what lets one taken beforehand survive. Overwrites an in-path
        # reading too - the user just presented this filament by hand
        if measured is not None:
            try:
                self.mmu_unit(gate).td1_manager.apply(gate, measured)
            except MmuError as ee:
                self.log_warning("TD-1: staged measurement not applied to gate %d: %s"
                                 % (gate, str(ee)))

        self._clear_pending()


# -----------------------------------------------------------------------------------------------------------
# Base spoolman "pending spool_id" LED overlay
#
# Not tied to a reader: any pending spool_id (from a shared NFC lookup OR a manual
# MMU_GATE_MAP NEXT_SPOOLID) shows a pending overlay on the segments selected by the
# machine param spoolman_led_segment (gate_status | status | both), swapping to an
# "expiring" overlay ~PENDING_LED_WARN_WINDOW seconds before the timeout.
# -----------------------------------------------------------------------------------------------------------

    @property
    def pending_staged(self):
        """
        True while anything at all is staged for the next gate, however weak.

        Governs lifetime - the timeout window and what a cancel has to clear. Its
        counterpart pending_active governs only whether the LED overlay is worth showing,
        and is deliberately stricter; don't substitute one for the other.
        """
        return (self.pending_spool_id > 0 or self.pending_tag is not None
                or self.pending_measurement is not None)


    @property
    def pending_active(self):
        """
        True while something worth showing is staged for the next gate.

        Drives the LED overlay only. A resolved spool_id, a tag carrying usable filament
        data, or a TD-1 measurement. A bare uid with neither is deliberately excluded: it
        is bookkeeping that rides along to record the gate's RFID rather than a result the
        user is waiting on. Being excluded here says nothing about how long it lives - the
        pending timeout is keyed on whether anything is staged at all, not on this.
        """
        if self.pending_spool_id > 0 or self.pending_measurement is not None:
            return True
        return (self.pending_tag is not None and isinstance(self.pending_tag[1], dict)
                and bool(self.pending_tag[1].get('material')))


    def _pending_led_sync(self):
        """
        Match the countdown overlay to what is actually staged.

        The single decision point, so the overlay follows the pending lifecycle rather
        than any one source of it - a spool_id, a tag with no resolved spool, or a TD-1
        measurement all light it, and it ends when the last of them goes. Starting again
        while already running is intentional: every staging restarts the timeout, so the
        countdown restarts with it.
        """
        if self.pending_active:
            self._pending_led_start()
        else:
            self._pending_led_stop()


    def _pending_led_start(self):
        self.pending_phase = 'pending'
        # Only repaint immediately when idle: mid-operation (the shared reader still polls
        # during non-print operations) an immediate repaint would stomp the action effect.
        # The phase is set regardless, so the overlay appears at the next default repaint
        # (the return-to-IDLE) if the pending survives that long.
        if self.action == ACTION_IDLE:
            self.led_manager.pending_changed()
        # Schedule the swap to 'expiring'. A non-positive timeout clears immediately (via
        # pending_timer), so there is no window - skip the swap.
        timeout = self.p.spoolman_pending_id_timeout
        if timeout > 0:
            warn = min(PENDING_LED_WARN_WINDOW, timeout / 2.0)
            self.reactor.update_timer(self._pending_warn_timer, self.reactor.monotonic() + (timeout - warn))
        else:
            self.reactor.update_timer(self._pending_warn_timer, self.reactor.NEVER)

    def _pending_led_stop(self):
        if self.pending_phase is None:
            return
        self.pending_phase = None
        self.reactor.update_timer(self._pending_warn_timer, self.reactor.NEVER)
        # Repaint unconditionally: _set_action clears pending BEFORE painting its (often
        # gate-specific) action effect, and this whole-segment default repaint is what
        # removes the overlay from all the other gates first.
        self.led_manager.pending_changed()

    def _pending_warn_handler(self, eventtime):
        if self.pending_phase == 'pending':
            self.pending_phase = 'expiring'
            if self.action == ACTION_IDLE: # Same stomp-avoidance as _pending_led_start
                self.led_manager.pending_changed()
        return self.reactor.NEVER


    def _grab_pending(self):
        """
        Atomically capture and clear the pending spool_id/tag so a long operation
        (preload) owns the result locally - immune to the timeout, the LED countdown, and the
        generic cancellation done in _set_action for non-preload movement. Apply the returned
        value later with _check_pending_filament(gate, pending=...).
        Returns (spool_id, tag, measurement).
        """
        grabbed = (self.pending_spool_id, self.pending_tag, self.pending_measurement)
        self._clear_pending()
        return grabbed


    def _check_pending_bypass(self):
        """
        Bypass analog of _check_pending_filament, called on a successful bypass
        (extruder_only) load. The bypass has no gate-map row, so a resolved pending
        spool_id is activated in Spoolman directly and 'bypass_filament' seeded; the
        filament attributes arrive asynchronously via 'MMU_GATE_MAP BYPASS=1 ...'
        (requested here through the same Moonraker fetch used for real gates).
        Without a spool_id, staged tag metadata populates bypass_filament locally
        (works with spoolman off). Consumes/clears the pending state.
        """
        spool_id, tag, measured = self._grab_pending()
        # No gate-map row, so a measurement rides on bypass_filament. TD only: measured
        # color is a per-gate LED source with no bypass equivalent
        measured_td = measured['td'] if measured else None
        if spool_id > 0 and self.p.spoolman_support != SPOOLMAN_PULL:
            self.log_info("Spool ID: %s activated for bypass load" % spool_id)
            self._spoolman_activate_spool(spool_id)
            # Attributes filled by the async BYPASS=1 callback, which preserves 'td'
            self.set_bypass_filament({'spool_id': spool_id, 'td': measured_td})
            self._spoolman_update_filaments([(TOOL_GATE_BYPASS, spool_id)])
        elif measured_td is not None and tag is None:
            # A measurement with no identity attached: the bypass filament is still
            # whatever it was, it just has a TD now
            self.set_bypass_filament(dict(self.bypass_filament, td=measured_td))
            self.log_info("TD-1: measured TD %.2f applied to bypass filament" % measured_td)

        elif tag is not None:
            uid, metadata = tag
            if isinstance(metadata, dict) and metadata.get('material'):
                name, material, vendor, color, temperature = self._filament_from_metadata(metadata)
                self.log_info("NFC: bypass filament attributes set from tag metadata (uid %s)" % uid)
                self.set_bypass_filament({
                    'filament_name': name,
                    'material': material,
                    'vendor': vendor,
                    'color': color,
                    'td': measured_td,
                    'spool_id': -1,
                    'temperature': temperature,
                })
            else:
                self.log_info("NFC: tag %s has no usable filament data for bypass" % uid)


    def set_bypass_filament(self, filament):
        # Always replace, never mutate in place, or webhooks won't see the change
        self.bypass_filament = filament
        self.var_manager.set(VARS_MMU_BYPASS_FILAMENT, filament, write=True)
        self.movement_telemetry.state_changed()


# -----------------------------------------------------------------------------------------------------------
# NFC reader LED indicators (optional feature; transient flashes)
#
# The LED manager is feature-agnostic so the policy is here. A shared NFC read gives a brief
# "tag read" flash (a deep-read variant when metadata was parsed) on the reader's unit; a failed
# lookup gives a brief "fail" flash. Both are short-lived, self-clearing transient flashes on the
# initiating unit's nfc_led_segment - transitory only.
# The pending spool_id overlay (pending/expiring) is NOT here: it is base functionality (see
# _pending_led_* above), driven by the pending lifecycle, so it also works for a manual
# NEXT_SPOOLID with no reader. _nfc_led_unit remembers which unit initiated the in-flight read so
# the async fail flash targets it; nfc_lookup_pending allows only one shared lookup at a time.
# -----------------------------------------------------------------------------------------------------------

    NFC_LED_OPERATIONS = ('nfc_read', 'nfc_deep_read', 'nfc_fail')

    def _nfc_led_enabled(self, unit):
        # Engaged when the unit maps at least one nfc_* indicator effect (effect_nfc_* in [mmu_leds])
        return any(self.led_manager.effect_name(unit.unit_index, op) for op in self.NFC_LED_OPERATIONS)

    def _reader_led_segment(self, unit, configured, gate=None):
        # 'auto' (or empty) -> 'status' for a shared/off-path reader, the gate's own 'exit'
        # LEDs for a per-gate one. An explicit configured value applies to both, and is
        # taken at face value - if you name a segment, you get it.
        if configured and configured != 'auto':
            return configured
        if gate is not None:
            return 'exit'
        # A shared read wants 'status', but plenty of boards have no status LEDs at all (the
        # ViViD ships exit-only) - and flashing a segment with zero LEDs makes the whole
        # acknowledgment invisible. Prefer 'status', fall back to the segment every board has.
        # A unit with neither is no worse off than before: _set_led drops it either way.
        if self._segment_led_count(unit, 'status'):
            return 'status'
        return 'exit'

    def _nfc_led_segment(self, unit, gate=None):
        return self._reader_led_segment(unit, unit.p.nfc_led_segment, gate=gate)

    def _segment_led_count(self, unit, segment):
        leds = getattr(unit, 'leds', None)
        if leds is None:
            return 0
        return leds.get_status().get(segment, 0)

    def _nfc_led_flash(self, operation, duration=None, default=None, defer=False, unit=None, gate=None):
        """Flash the effect mapped to 'operation' (effect_<operation> in [mmu_leds]) on the
        initiating unit's segment (self-clearing). With 'gate' the flash is scoped to that
        gate's LEDs (per-gate reader); without it, the whole segment of the last shared-read
        unit. An explicit 'duration' overrides; otherwise the config default (3rd field of
        effect_<operation>) is used, falling back to 'default'. No-op without a unit or a
        mapped effect."""
        if unit is None:
            unit = self._nfc_led_unit
        if unit is None:
            self.log_debug("NFC: '%s' flash skipped - no initiating unit recorded" % operation)
            return
        effect = self.led_manager.effect_name(unit.unit_index, operation)
        if not effect:
            self.log_debug("NFC: '%s' flash skipped - no effect mapped in [mmu_leds]" % operation)
            return
        if duration is None:
            duration = self.led_manager.effect_duration(unit.unit_index, operation, default)
        self.led_manager.set_transient_effect(unit, effect, segment=self._nfc_led_segment(unit, gate=gate),
                                              gate=gate, duration=duration, defer=defer)

    def _nfc_led_on_read(self, unit, deep, gate=None):
        """Tag read acknowledgment: a brief flash - whole segment for the shared reader, the
        gate's own LEDs for a per-gate reader. Transitory - if the async lookup resolves the
        result takes over (pending overlay / gate map render); if it fails the fail flash
        fires; if nothing follows (e.g. Spoolman off) the flash simply self-clears."""
        if gate is None:
            self._nfc_led_unit = unit # Targets the later shared fail flash
        operation = 'nfc_deep_read' if deep else 'nfc_read'
        self._nfc_led_flash(operation, default=NFC_LED_READ_FLASH, unit=unit, gate=gate)

    def _nfc_led_on_fail(self):
        """Failed shared lookup (-1/-2 while a lookup is in flight): brief flash on the unit that
        initiated the read. A manual NEXT_SPOOLID cancel (no lookup in flight) is ignored."""
        if not self.nfc_lookup_pending:
            self.log_debug("NFC: fail flash skipped - no lookup in flight (late/duplicate result or manual cancel)")
            return
        self._nfc_led_flash('nfc_fail', default=NFC_LED_FAIL_FLASH, defer=True) # Queue behind the read flash so it isn't cut short

    def _nfc_led_on_gate_fail(self, gate):
        """Failed per-gate lookup (LOOKUP=-1/-2 from Moonraker): brief fail flash on that
        gate's LEDs, queued behind the read flash so the chain plays out like the shared
        reader's. No in-flight guard needed - only Moonraker sends per-gate results."""
        unit = self.mmu_unit(gate)
        if unit is None:
            return
        self._nfc_led_flash('nfc_fail', default=NFC_LED_FAIL_FLASH, defer=True, unit=unit, gate=gate)


# -----------------------------------------------------------------------------------------------------------
# TD-1 scanner LED indicators (optional feature; transient flashes)
#
# The same shape as the NFC flashes above, on td1_led_segment. What differs is what counts
# as an event: a TD-1 re-measures filament left in front of it on every poll, so "a reading
# arrived" is not one. The events worth showing are the ones the user caused - a measurement
# staged from the off-path scanner, one applied to a gate, or a capture that timed out.
# The pending countdown is not here: it is the base overlay, shared with a pending spool_id
# or tag, and driven by the pending lifecycle (see _pending_led_sync).
# -----------------------------------------------------------------------------------------------------------

    TD1_LED_OPERATIONS = ('td1_read', 'td1_fail')

    def _td1_led_flash(self, operation, unit, default=None, defer=False, gate=None):
        """Flash the effect mapped to 'operation' on the unit's td1_led_segment, scoped to
        'gate' for an in-path scanner. No-op without a unit or a mapped effect."""
        if unit is None:
            return
        effect = self.led_manager.effect_name(unit.unit_index, operation)
        if not effect:
            self.log_debug("TD-1: '%s' flash skipped - no effect mapped in [mmu_leds]" % operation)
            return
        duration = self.led_manager.effect_duration(unit.unit_index, operation, default)
        segment = self._reader_led_segment(unit, unit.p.td1_led_segment, gate=gate)
        self.led_manager.set_transient_effect(unit, effect, segment=segment, gate=gate,
                                              duration=duration, defer=defer)

    def _td1_led_on_measure(self, unit, gate=None):
        """A measurement landed: on the gate's own LEDs when it was attributed to one, on
        the unit's segment when it was staged from the off-path scanner instead. Only fires
        for a reading that actually changed something - apply() and stage() both drop a
        repeat, which is what stops filament left in the scanner flashing on every poll."""
        self._td1_led_flash('td1_read', unit, default=TD1_LED_READ_FLASH, gate=gate)

    def _td1_led_on_fail(self, unit, gate=None):
        """Filament crossed the scanner and nothing arrived in time. Queued behind any read
        flash so the chain plays out like the NFC reader's."""
        self._td1_led_flash('td1_fail', unit, default=TD1_LED_FAIL_FLASH, defer=True, gate=gate)


# -----------------------------------------------------------------------------------------------------------
# ERROR HANDLING AND RESUME LOGIC
# -----------------------------------------------------------------------------------------------------------

    def mmu_error_from(self, ee):
        """
        A Klipper command_error from part way through an MMU operation in a print, as an MmuError
        so it pauses like any MMU failure. Out of a print, or once Klipper has shut down, the
        original error is re-raised so the gcode command still fails as it always has.
        """
        if isinstance(ee, MmuError):
            return ee
        if self.printer.is_shutdown() or not self.is_in_print():
            raise ee
        return MmuError("Klipper error: %s" % str(ee), hint="Resolve the cause of the Klipper error, %s" % HINT_RELOAD)


    # reason may be an MmuError, whose hint (what to do next) is shown with it.
    # recover=False suppresses the sensor-based position guess but keeps the normal
    # pause/error handling. For callers whose failure left the position genuinely unknown.
    def handle_mmu_error(self, reason, force_in_print=False, recover=True):
        hint = getattr(reason, 'hint', None)
        context = getattr(reason, 'context', None)
        reason = str(reason)
        self.mmu_errors_handled += 1
        self.psm.fix_started_state() # Get out of 'started' state before transition to mmu pause

        run_pause_macro = run_error_macro = recover_pos = send_event = False
        if self.is_in_print(force_in_print):
            if not self.is_mmu_paused():
                self._disable_filament_monitoring() # Disable filament monitoring while in paused state
                self._track_pause_start()
                self.psm.resume_to_state = 'printing' if self.is_in_print() else 'ready'
                self.psm.reason_for_pause = reason # Only store reason on first error
                self.psm.pause_hint = hint
                self._display_mmu_error(context)
                self.psm.paused_extruder = self.mmu_unit().extruder_name()
                self.psm.paused_extruder_temp = self.printer.lookup_object(self.psm.paused_extruder).heater.target_temp
                residual = (self._residual_restore or {}).get(self.psm.paused_extruder)
                if residual and residual['raised']:
                    self.psm.paused_extruder_temp = residual['target'] # Resume at the new filament's temp, not the residual raise
                self.log_trace("Saved desired extruder temperature: %.1f%sC" % (self.psm.paused_extruder_temp, UI_DEGREE))
                self.set_hotend_off_timer(self.p.disable_heater)
                self.run_gcode_script("SET_IDLE_TIMEOUT TIMEOUT=%d" % self.p.timeout_pause) # Set alternative pause idle_timeout
                self.log_trace("Extruder heater will be disabled in %s" % (self._seconds_to_string(self.p.disable_heater)))
                self.log_trace("Idle timeout in %s" % self._seconds_to_string(self.p.timeout_pause))
                self._save_toolhead_position_and_park('pause') # if already paused this is a no-op
                run_error_macro = True
                run_pause_macro = not self.is_printer_paused()
                send_event = True
                recover_pos = self.p.filament_recovery_on_pause
                self.psm.set_print_state("pause_locked")
            else:
                self.log_error("MMU issue detected whilst printer is paused\nReason: %s" % reason)
                if hint:
                    self.log_always(hint)
                if not self.error_dialog.active:
                    self._show_mmu_error_dialog("Print is still paused", reason, hint, still_paused=True, context=context, unlock_first=self.is_mmu_paused_and_locked()) # e.g. RESUME failed after clearing it
                recover_pos = self.p.filament_recovery_on_pause

        else: # Not in a print (standalone operation)
            self.log_error("MMU issue: %s" % reason)
            # Restore original position if parked because there will be no resume
            if self.saved_toolhead_operation:
                self._restore_toolhead_position(self.saved_toolhead_operation)

        # Be deliberate about order of these tasks
        if run_error_macro:
            self.wrap_gcode_command(self.p.error_macro)

        if run_pause_macro:
            # Report errors and ensure we always pause
            self.wrap_gcode_command(self.p.pause_macro, exception=False)
            self.pause_resume.send_pause_command()

        if recover_pos:
            if recover:
                self.recover_filament_pos(message=True)
            else:
                self.log_always("Filament position is unknown. Use MMU_RECOVER to establish it")

        # Intention is not to sync unless we have to but will be restored on resume/continue_printing
        self.reset_sync_gear_to_extruder(force_grip=True)

        if send_event:
            self.printer.send_event("mmu:mmu_paused") # Notify MMU paused event


    # Displays MMU error/pause as pop-up dialog and/or via console
    def _display_mmu_error(self, context=None):
        self._show_mmu_error_dialog("Print paused", self.psm.reason_for_pause, self.psm.pause_hint, context=context, unlock_first=True) # About to be paused and locked
        self.log_error("MMU issue detected. Print paused\nReason: %s" % self.psm.reason_for_pause)
        self.log_always(self.psm.pause_hint or "After fixing, call RESUME to continue printing (MMU_UNLOCK to restore temperature)")


    def _show_mmu_error_dialog(self, msg, reason, hint=None, still_paused=False, context=None, unlock_first=False):
        if self.p.show_error_dialog:
            self.error_dialog.show_error(msg, reason, hint, context=context, still_paused=still_paused, unlock_first=unlock_first)


    def _clear_mmu_error_dialog(self):
        # When disabled, leave any other prompt (e.g. a user's own) alone unless ours is open
        if self.p.show_error_dialog or self.error_dialog.active:
            self.error_dialog.close()


    def _mmu_unlock(self):
        if self.is_mmu_paused():
            self.run_gcode_script("SET_IDLE_TIMEOUT TIMEOUT=%d" % self.default_idle_timeout)
            self.set_hotend_off_timer()

            # Important to wait for stable temperature to resume exactly how we paused
            if self.psm.paused_extruder_temp:
                self.log_info("Enabled extruder heater")
            self._ensure_safe_extruder_temperature("pause", wait=True)
            self.psm.set_print_state("paused")


    # Continue after load/unload/change_tool/runout operation or pause/error
    def _continue_after(self, operation, force_in_print=False, restore=True):
        self.log_debug("Continuing from %s state after %s" % (self.psm.print_state, operation))
        if self.is_mmu_paused() and operation == 'resume':
            # Cancel any pending shared-NFC spool_id: resuming (e.g. after pausing to load a
            # spool) may not fire a movement action, so it wouldn't be caught by _set_action.
            self._clear_pending()
            self.psm.reason_for_pause = self.psm.pause_hint = None
            self._ensure_safe_extruder_temperature("pause", wait=True)
            self.psm.paused_extruder_temp = None
            self._track_pause_end()
            if self.is_in_print(force_in_print):
                self._enable_filament_monitoring() # Enable filament monitoring while printing
            self.psm.set_print_state(self.psm.resume_to_state)
            self.psm.resume_to_state = "ready"
            self.printer.send_event("mmu:mmu_resumed")

        elif self.is_mmu_paused():
            # If paused we can only continue on resume
            return

        if self.is_printing(force_in_print):
            # Only where filament should reach the nozzle: a completed load, or an interrupted toolchange/load
            if operation != 'unload' and (self.filament_pos == FILAMENT_POS_LOADED or self._next_tool != TOOL_GATE_UNKNOWN):
                self.sensor_manager.confirm_loaded() # Can throw MmuError
                if self._next_tool != TOOL_GATE_UNKNOWN:
                    self._print_toolchange_done = True # Pending toolchange is confirmed, later ones are the slicer's
            self.is_handling_runout = False
            self.initialize_encoder(dwell=None) # Encoder 0000

            # Re-establish known syncing state so next tension test will work
            synced = self.reset_sync_gear_to_extruder(force_grip=False, force_in_print=force_in_print)

            # Adjust filament tension if filament in extruder and currently synced.
            # This will avoid false clog detection with encoder (slight tension)
            # or neutral tension with sync-feedback input
            if synced:
                self._adjust_filament_tension()

            # Re-establish desired syncing state AND grip (servo) position
            self.reset_sync_gear_to_extruder(force_grip=True, force_in_print=force_in_print)

        # Good place to reset the _next_tool marker because after any user fix on toolchange error/pause
        self._next_tool = TOOL_GATE_UNKNOWN

        # Restore print position as final step so no delay
        self._restore_toolhead_position(operation, restore=restore)

        # Ensure espooler print assist is in correct state if fitted
        self._adjust_espooler_assist()

        # Ready to continue printing...


    def _clear_macro_state(self, reset=False):
        if self.printer.lookup_object('gcode_macro %s' % self.p.clear_position_macro, None) is not None:
            self.wrap_gcode_command("%s%s" % (self.p.clear_position_macro, " RESET=1" if reset else ""))
        self._persist_park_retraction()


    def _save_toolhead_position_and_park(self, operation, next_pos=None):
        if operation not in ['complete', 'cancel'] and 'xyz' not in self.toolhead.get_status(self.reactor.monotonic())['homed_axes']:
            self.run_gcode_script(self.p.toolhead_homing_macro)
            self.movequeue_wait()

        eventtime = self.reactor.monotonic()
        homed = self.toolhead.get_status(eventtime)['homed_axes']
        if 'xyz' in homed:
            if not self.saved_toolhead_operation:
                # Save toolhead position

                # This is paranoia so I can be absolutely sure that Happy Hare leaves toolhead the same way when we are done
                gcode_pos = self.gcode_move.get_status(eventtime)['gcode_position']
                toolhead_gcode_pos = " ".join(["%s:%.1f" % (a, v) for a, v in zip("XYZE", gcode_pos)])
                self.log_debug("Saving toolhead gcode state and position (%s) for %s" % (toolhead_gcode_pos, operation))
                self.run_gcode_script("SAVE_GCODE_STATE NAME=%s" % TOOLHEAD_POSITION_STATE)
                self.saved_toolhead_operation = operation

                # Save toolhead velocity limits and set user defined for macros
                self.saved_toolhead_max_accel = self.toolhead.max_accel
                self.saved_toolhead_min_cruise_ratio = self.toolhead.get_status(eventtime).get('minimum_cruise_ratio', None)

                params = ""
                if self.p.macro_toolhead_max_accel > 0:
                    params += " ACCEL=%.4f" % self.p.macro_toolhead_max_accel

                if self.saved_toolhead_min_cruise_ratio is not None:
                    params += " MINIMUM_CRUISE_RATIO=%.4f" % self.p.macro_toolhead_min_cruise_ratio

                if params:
                    self.run_gcode_script(f"SET_VELOCITY_LIMIT{params}")

                # Record the intended X,Y resume position (this is also passed to the pause/resume restore position in pause is later called)
                if next_pos:
                    # Saved last_position includes the gcode offset, next_pos does not
                    saved_state = self.gcode_move.saved_states[TOOLHEAD_POSITION_STATE]
                    saved_state['last_position'][:2] = [next_pos[i] + saved_state['base_position'][i] for i in range(2)]

                # Make sure we record the current speed/extruder overrides
                if self.tool_selected >= 0:
                    mmu_state = self.gcode_move.saved_states[TOOLHEAD_POSITION_STATE]
                    self.tool_speed_multipliers[self.tool_selected] = mmu_state['speed_factor'] * 60 # Caution, klipper's gcode_move state is not a multiplier here!
                    self.tool_extrusion_multipliers[self.tool_selected] = mmu_state['extrude_factor']

                # This will save the print position in the macro and apply park
                self.wrap_gcode_command(self.p.save_position_macro)
                self.wrap_gcode_command(self.p.park_macro)
            else:
                # Re-apply parking for new operation (this will not change the saved position in macro)

                self.saved_toolhead_operation = operation # Update operation in progress
                # Force re-park now because user may not be using HH client_macros. This can result
                # in duplicate calls to parking macro but it is idempotent and will ignore
                self.wrap_gcode_command(self.p.park_macro)
        else:
            self.log_debug("Cannot save toolhead position or z-hop for %s because not homed" % operation)
        self._persist_park_retraction()


    def _restore_toolhead_position(self, operation, restore=True):
        eventtime = self.reactor.monotonic()
        if self.saved_toolhead_operation:
            # Inject speed/extruder overrides into gcode state restore data
            if self.tool_selected >= 0:
                mmu_state = self.gcode_move.saved_states[TOOLHEAD_POSITION_STATE]
                mmu_state['speed_factor'] = self.tool_speed_multipliers[self.tool_selected] / 60 # Caution, klipper's gcode_move state is not a multiplier here!
                mmu_state['extrude_factor'] = self.tool_extrusion_multipliers[self.tool_selected]

            # If this is the final "restore toolhead position" call then allow macro to restore position, then sanity check
            # Note: if user calls BASE_RESUME, print will restart but from incorrect position that could be restored later!
            if not self.is_paused() or operation == "resume":
                # Controlled by the RESTORE=0 flag to MMU_LOAD, MMU_EJECT, MMU_CHANGE_TOOL (only real use case is final unload and perhaps initial load)
                # Outside a print the retraction a load ends with is left in place
                restore_macro = "%s RESTORE=%d UNRETRACT=%d" % (self.p.restore_position_macro, int(restore), int(self._in_print()))
                # Restore macro position and clear saved
                self.wrap_gcode_command(restore_macro) # Restore macro position and clear saved

                if restore:
                    # Paranoia: no matter what macros do ensure position and state is good. Either last, next or none (current x,y)
                    sequence_vars_macro = self.printer.lookup_object("gcode_macro _MMU_SEQUENCE_VARS", None)
                    travel_speed = 200
                    if sequence_vars_macro:
                        if sequence_vars_macro.variables.get('restore_xy_pos', 'last') == 'none' and self.saved_toolhead_operation in ['toolchange']:
                            # Don't change x,y position on toolchange
                            self.gcode_move.saved_states[TOOLHEAD_POSITION_STATE]['last_position'][:2] = self.gcode_move.last_position[:2]
                        travel_speed = sequence_vars_macro.variables.get('park_travel_speed', travel_speed)
                    gcode_pos = self.gcode_move.saved_states[TOOLHEAD_POSITION_STATE]['last_position']
                    display_gcode_pos = " ".join(["%s:%.1f" % (a, v) for a, v in zip("XYZE", gcode_pos)])
                    self.run_gcode_script("RESTORE_GCODE_STATE NAME=%s MOVE=1 MOVE_SPEED=%.1f" % (TOOLHEAD_POSITION_STATE, travel_speed))
                    self.log_debug("Ensuring correct gcode state and position (%s) after %s" % (display_gcode_pos, operation))

                self._clear_saved_toolhead_position()

                # Always restore toolhead velocity limits
                if self.saved_toolhead_max_accel:
                    cmd = "SET_VELOCITY_LIMIT ACCEL=%.4f" % self.saved_toolhead_max_accel
                    if self.saved_toolhead_min_cruise_ratio is not None:
                        cmd += " MINIMUM_CRUISE_RATIO=%.4f" % self.saved_toolhead_min_cruise_ratio
                    self.run_gcode_script(cmd)
                    self.saved_toolhead_max_accel = None
            else:
                pass # Resume will call here again shortly so we can ignore for now
        else:
            # Ensure all saved state is cleared
            self._clear_macro_state()
            self._clear_saved_toolhead_position()
        self._persist_park_retraction()


    def _clear_saved_toolhead_position(self):
        self.saved_toolhead_operation = ''


    def _disable_filament_monitoring(self):
        eventtime = self.reactor.monotonic()
        enabled = self.filament_monitoring_enabled
        self.filament_monitoring_enabled = False
        if enabled:
            self.runout_last_disable_time = eventtime # Only the outermost suspend opens the window

        self.log_trace("Disabling FlowGuard and runout detection")
        self.sensor_manager.disable_runout(self.gate_selected)
        self._apply_flowguard_scope(eventtime)

        # Active unit only - disarming restores gear current on the SELECTED gate, so doing
        # this for another unit would drive the wrong stepper
        self.mmu_unit().sync_feedback.deactivate_tangle_prevention(eventtime)
        return enabled


    def _enable_filament_monitoring(self):
        eventtime = self.reactor.monotonic()
        enabled = self.filament_monitoring_enabled
        self.filament_monitoring_enabled = True

        self.log_trace("Enabling FlowGuard and runout detection")
        self.sensor_manager.enable_runout(self.gate_selected)
        if not enabled:
            self.runout_last_enable_time = eventtime # Only the transition closes the window
        self._apply_flowguard_scope(eventtime)
        self.mmu_unit().sync_feedback.activate_tangle_prevention(eventtime)


    def _handle_unit_selected(self, unit, prev_unit):
        # Selecting a unit changes which unit FlowGuard belongs to, not whether monitoring
        # is on, so re-scope it even when nothing else about monitoring changed
        self._apply_flowguard_scope()


    def _handle_gate_selected(self, gate, prev_gate):
        # With an encoder per gate the selected gate's wheel is the one to watch
        if len(self.mmu_unit().encoders) > 1 or TOOL_GATE_BYPASS in (gate, prev_gate):
            self._apply_flowguard_scope()


    def _apply_flowguard_scope(self, eventtime=None):
        """
        FlowGuard raises clog/tangle without consulting the sensor arming, and it is per-unit,
        so it must be armed on the selected unit and disarmed on every other. Re-applied on
        both a monitoring state change and a unit change. Disarm first so hardware shared
        between units (e.g. an encoder) ends up armed for the selected unit.
        """
        eventtime = self.reactor.monotonic() if eventtime is None else eventtime
        # Bypass filament passes no encoder or buffer, so there is nothing for FlowGuard to watch
        monitored = self.filament_monitoring_enabled and self.gate_selected != TOOL_GATE_BYPASS
        active_unit = self.mmu_unit() if monitored else None

        for unit in self.mmu_machine.units:
            if unit is not active_unit:
                unit.sync_feedback.deactivate_flowguard(eventtime)
        if active_unit is not None:
            active_unit.sync_feedback.activate_flowguard(eventtime)


    @contextlib.contextmanager
    def wrap_suspend_filament_monitoring(self):
        enabled = self._disable_filament_monitoring()
        try:
            yield self
        finally:
            if enabled:
                self._enable_filament_monitoring()


    @contextlib.contextmanager
    def wrap_suspend_calibration_events(self):
        # Calibration can select other gates/units. Suppress edges on every sensor
        # before they queue a callback, while retaining readings and button feedback.
        helpers = {sensor.runout_helper for sensor in self.sensor_manager.all_sensors_map.values()}
        for helper in helpers:
            helper.suspend_events(True)
        try:
            with self.wrap_suspend_filament_monitoring():
                yield self
        finally:
            for helper in helpers:
                helper.suspend_events(False)


    @contextlib.contextmanager
    def wrap_suspend_toolhead_events(self):
        """
        Suspend events on the extruder entry and toolhead sensors while a load or unload
        moves filament across them. The only use of an insert there is bypass autoload,
        which is never wanted from an edge the operation itself caused.

        Gate sensors are left alone: an edge on those during the operation is the user
        or a real runout and must still be honoured.
        """
        sensors = self.mmu_unit().toolhead_wrapper.sensors
        helpers = {
            sensors[name].runout_helper
            for name in (SENSOR_EXTRUDER_ENTRY, SENSOR_TOOLHEAD) if name in sensors
        }
        for helper in helpers:
            helper.suspend_events(True)
        try:
            yield self
        finally:
            for helper in helpers:
                helper.suspend_events(False)


    @contextlib.contextmanager
    def wrap_suspend_insert_events(self):
        """
        Suspend the selected gate's insert/remove events for the duration of an operation
        that owns that gate's filament.

        Separate from wrap_suspend_filament_monitoring, which only disables the runout
        branch. The case this covers is a USER insertion arriving mid-operation - typically
        filament pushed in just after MMU_PRELOAD was issued. gcode.run_script serializes
        the handler behind the running command, so without this the event fires the instant
        the operation completes and starts a second, redundant preload. Suspension drops
        the edge rather than deferring it, which is the whole point.

        Scoped to sensor_manager.active_sensors_map - the selected gate only - so an
        insertion on any other gate still queues and is honoured in turn.
        """
        self.sensor_manager.suspend_sensor_events(True)
        try:
            yield self
        finally:
            self.sensor_manager.suspend_sensor_events(False)


    # To suppress visual filament position
    @contextlib.contextmanager
    def wrap_suppress_visual_log(self):
        log_visual = self.p.log_visual
        self.p.log_visual = 0
        try:
            yield self
        finally:
            self.p.log_visual = log_visual


# -----------------------------------------------------------------------------------------------------------
# FILAMENT POSITION & (OPTIONAL) ENCODER ACCESS
# -----------------------------------------------------------------------------------------------------------

    @contextlib.contextmanager
    def require_encoder(self):
        """
        Context: Forces encoder to validate despite user config by overriding 'encoder_move_validation' setting.
        """
        params = self.mmu_unit().p
        prev = params.encoder_move_validation
        if not self.has_encoder():
            self.log_assertion("Encoder required for chosen operation but not present on MMU")
            params.encoder_move_validation = False
        else:
            params.encoder_move_validation = True
        try:
            yield self
        finally:
            params.encoder_move_validation = prev


    def _encoder_dwell(self, dwell=False):
        """
        For all encoder methods, 'dwell' means:
          True  - gives klipper a little extra time to deliver all encoder pulses when absolute accuracy is required
          False - wait for moves to complete and then read encoder
          None  - just read encoder without delay (caller responsible for ensuring prior movements have completed)
        """
        if dwell is True:
            self.movequeue_dwell(self.mmu_unit().p.encoder_dwell)
            self.movequeue_wait()
        elif dwell is False:
            self.movequeue_wait()
        if dwell is not None and self.has_encoder():
            # An analog encoder's counts lag the movement: wait until they have all arrived
            self.encoder().wait_for_counts()


    def initialize_encoder(self, dwell=False):
        if not self.has_encoder(): return

        self._encoder_dwell(dwell)
        self.encoder().reset_counts()


    def get_encoder_counts(self, dwell=False):
        if not self.has_encoder(): return 0.

        self._encoder_dwell(dwell)
        return self.encoder().get_counts()


    def get_encoder_distance(self, dwell=False):
        if not self.has_encoder(): return 0.

        self._encoder_dwell(dwell)
        return self.encoder().get_distance()


    def set_encoder_distance(self, distance, dwell=False):
        if not self.has_encoder(): return

        self._encoder_dwell(dwell)
        self.encoder().set_distance(distance)


    def adjust_encoder_distance(self, adjustment):
        """
        Apply distance adjustment to encoder. No need to wait/dwell
        """
        if not self.has_encoder(): return

        current = self.encoder().get_distance()
        self.encoder().set_distance(current + adjustment)


    def initialize_filament_position(self, dwell=False):
        self.initialize_encoder(dwell=dwell)
        self.drive().set_filament_position(0.)


    def set_filament_direction(self, direction):
        self.filament_direction = direction


    def set_filament_pos_state(self, state, silent=False, source=None, homing_overshoot_mm=None):
        if state in (FILAMENT_POS_UNLOADED, FILAMENT_POS_UNKNOWN):
            self.td1.release()
        previous = self.filament_pos
        changed = previous != state
        if changed:
            self.filament_pos = state
        if self.extruder_progress_ref is None:
            self.extruder_progress_held = None # No longer where an extruder move left it
        if state == FILAMENT_POS_LOADED and self.extruder_progress_ref is not None:
            # The filament has joined the melt, so it reaches the nozzle
            self._set_extruder_progress(self.mmu_unit().toolhead_wrapper.p.toolhead_extruder_to_nozzle)
        # A repeated position can still carry a sensor-anchored homing result
        if self.movement_telemetry.listeners and (changed or source is not None or homing_overshoot_mm is not None):
            self.movement_telemetry.state('filament_pos_changed',
                unit=self.mmu_unit().name, gate=self.gate_selected,
                previous=previous, filament_pos=state, source=source,
                homing_overshoot_mm=homing_overshoot_mm,
                filament_pos_name=FILAMENT_POS_NAME_MAP.get(state, 'UNKNOWN'))
        if changed:
            if self.gate_selected != TOOL_GATE_BYPASS or state == FILAMENT_POS_UNLOADED or state == FILAMENT_POS_LOADED:
                if not silent:
                    self._display_visual_state()

            # Minimal save_variable writes
            if state in [FILAMENT_POS_LOADED, FILAMENT_POS_UNLOADED]:
                self.var_manager.set(VARS_MMU_FILAMENT_POS, state, write=True)
            elif self.var_manager.get(VARS_MMU_FILAMENT_POS, 0) != FILAMENT_POS_UNKNOWN:
                self.var_manager.set(VARS_MMU_FILAMENT_POS, FILAMENT_POS_UNKNOWN, write=True)

            # Type-B: lane is now parked so disable its idle gear stepper
            if state == FILAMENT_POS_UNLOADED:
                self.disable_idle_gear_stepper()

        # Good place to ensure espooler state if fitted
        self._adjust_espooler_assist()


# -----------------------------------------------------------------------------------------------------------
# MISC HELPERS
# -----------------------------------------------------------------------------------------------------------

    def _set_last_tool(self, tool):
        self._last_tool = tool
        self.var_manager.set(VARS_MMU_LAST_TOOL, tool, write=True)


    def _adjust_espooler_assist(self):
        """
        Ensure espooler print assist is in correct state based on whether the filament is in the extruder or not
        """
        if self.has_espooler():
            if self.filament_pos == FILAMENT_POS_LOADED:
                if ESPOOLER_PRINT in self.mmu_unit().p.espooler_operations and self.mmu_unit().p.espooler_printing_power == 0:
                    # Enable in-print assist because filament is in the extruder
                    self.espooler().set_print_assist_mode(self.gate_selected)
            else:
                # Ensure in-print assist mode is removed
                # (it could have been enabled manually with MMU_ESPOOLER)
                self.espooler().reset_print_assist_mode()


    def _gate_homing_string(self):
        return "ENCODER" if self.mmu_unit().p.gate_homing_endstop == SENSOR_ENCODER else "%s sensor" % self.mmu_unit().p.gate_homing_endstop


    def _set_extruder_temperature(self, temp, extruder_name=None):
        # M104 only reaches the active extruder, which need not be this unit's (toolchanger/IDEX)
        extruder_name = extruder_name or self.mmu_unit().extruder_name()
        if self.toolhead.get_extruder().get_name() == extruder_name:
            self.run_gcode_script("M104 S%.1f" % temp)
        else:
            self.run_gcode_script("SET_HEATER_TEMPERATURE HEATER=%s TARGET=%.1f" % (extruder_name, temp))


    def _ensure_safe_extruder_temperature(self, source="auto", wait=False):
        extruder_name = self.mmu_unit().extruder_name()
        if source == "pause" and self.psm.paused_extruder:
            # Restore the extruder that was paused even if another unit has since been selected
            extruder_name = self.psm.paused_extruder
        extruder = self.printer.lookup_object(extruder_name)
        current_temp = extruder.get_status(0)['temperature']
        current_target_temp = extruder.heater.target_temp
        new_target_temp = current_temp
        klipper_minimum_temp = extruder.get_heater().min_extrude_temp
        gate_temp = self._gate_temperature(self.gate_selected)
        filament_temp_known = self.gate_selected >= 0 or (
            self.gate_selected == TOOL_GATE_BYPASS and bool(self.bypass_filament.get('temperature'))
        )
        residual_temp = self.mmu_unit().extruder_wrapper.get_filament_temp()
        restart_hotend_off_timer = False
        self.log_trace(
            f"_ensure_safe_extruder_temperature: "
            f"current_temp={current_temp}, "
            f"paused_extruder_temp={self.psm.paused_extruder_temp}, "
            f"current_target_temp={current_target_temp}, "
            f"klipper_minimum_temp={klipper_minimum_temp}, "
            f"gate_temp={gate_temp}, "
            f"residual_temp={residual_temp}, "
            f"default_extruder_temp={self.p.default_extruder_temp}, "
            f"source={source}"
        )

        if source == "pause":
            new_target_temp = self.psm.paused_extruder_temp if self.psm.paused_extruder_temp is not None else current_temp # Pause temp should not be None
            if self.psm.paused_extruder_temp is not None and self.psm.paused_extruder_temp < klipper_minimum_temp:
                # Don't wait if just messing with cold printer
                wait = False

        elif source == "auto": # Normal case
            # Choose the new filament's temp from the target before any residual raise
            residual_state = self._residual_restore
            prior = residual_state.get(extruder_name) if residual_state is not None else None
            requested_temp = prior['original'] if prior is not None and prior['raised'] else current_target_temp
            if self.is_mmu_paused() and self.psm.paused_extruder in (None, extruder_name):
                # In a pause we always want to restore the temp we paused at
                if self.is_mmu_paused_and_locked():
                    # Nothing else turns this heat off before RESUME or MMU_UNLOCK, so restart the
                    # pause's heater off timer once heated. Not before: it could fire inside the wait
                    restart_hotend_off_timer = True
                if self.psm.paused_extruder_temp is not None:
                    new_target_temp = self.psm.paused_extruder_temp
                    source = "pause"
                else: # Pause temp should not be None
                    new_target_temp = current_temp
                    source = "current"

            elif self.is_printing():
                if requested_temp < klipper_minimum_temp:
                    # Almost certainly means the initial tool change before slicer has set
                    if filament_temp_known:
                        new_target_temp = gate_temp
                        source = "gatemap"
                    else:
                        new_target_temp = self.p.default_extruder_temp
                        source = "mmu default"
                else:
                    # While actively printing, we want to defer to the slicer for temperature
                    new_target_temp = requested_temp
                    source = "slicer"

            else:
                # Standalone "just messing" case
                if requested_temp > klipper_minimum_temp:
                    new_target_temp = requested_temp
                    source = "current"
                else:
                    if filament_temp_known:
                        new_target_temp = gate_temp
                        source = "gatemap"
                    else:
                        new_target_temp = self.p.default_extruder_temp
                        source = "mmu default"

            # Final safety check
            if new_target_temp <= klipper_minimum_temp:
                new_target_temp = self.p.default_extruder_temp
                source = "mmu default"

            # Hot enough to expel the residual filament, but only inside a load whose purge HH runs
            if residual_state is not None:
                if prior is None:
                    prior = residual_state[extruder_name] = {
                        'original': current_target_temp, 'raised': False,
                        'wrapper': self.mmu_unit().extruder_wrapper,
                    }
                prior['target'] = new_target_temp
            if residual_state is not None and residual_temp > new_target_temp + self.p.extruder_temp_variance:
                prior['raised'] = True
                base_msg = "%s temp" % self._temperature_label(new_target_temp, source)
                residual_material = self.mmu_unit().extruder_wrapper.filament_remaining_material
                residual_msg = "previous filament (%s)" % residual_material if residual_material else "previous filament"
                residual_msg = "to clear %s, above %s %.1f%sC" % (residual_msg, base_msg, new_target_temp, UI_DEGREE)
                new_target_temp = residual_temp
                source = "previous filament"

        if new_target_temp > current_target_temp:
            if source == "previous filament":
                self.log_error("Alert: Heating extruder to %.1f%sC %s" % (new_target_temp, UI_DEGREE, residual_msg))
            elif source in ["mmu default", "gatemap"]:
                # We use error log channel to avoid heating surprise. This will also cause popup in Klipperscreen
                self.log_error("Alert: Automatically heating extruder to %s temp (%.1f%sC)" % (source, new_target_temp, UI_DEGREE))
            else:
                self.log_info("Heating extruder to %s temp (%.1f%sC)" % (source, new_target_temp, UI_DEGREE))
            wait = True # Always wait to warm up

        try:
            if restart_hotend_off_timer:
                self.set_hotend_off_timer()

            if new_target_temp > 0:
                self._set_extruder_temperature(new_target_temp, extruder_name)

                # Optionally wait until temperature is stable or at minimum safe temp so extruder can move
                if wait and new_target_temp >= klipper_minimum_temp and abs(new_target_temp - current_temp) > self.p.extruder_temp_variance:
                    self._wait_for_extruder_temperature(new_target_temp, source, extruder_name)
        finally:
            if restart_hotend_off_timer and self.is_mmu_paused_and_locked():
                self.set_hotend_off_timer(self.p.disable_heater)


    def _wait_for_extruder_temperature(self, temp, source, extruder_name):
        with self.wrap_action(ACTION_HEATING):
            self.log_info("Waiting for extruder to reach target (%s) temperature: %.1f%sC" % (source, temp, UI_DEGREE))
            self.run_gcode_script(
                f"TEMPERATURE_WAIT "
                f"SENSOR={extruder_name} "
                f"MINIMUM={temp - self.p.extruder_temp_variance:.1f} "
                f"MAXIMUM={temp + self.p.extruder_temp_variance:.1f}"
            )


    def _gate_temperature(self, gate):
        if gate == TOOL_GATE_BYPASS:
            temp = self.bypass_filament.get('temperature') or 0
        else:
            temp = self.gate_temperature[gate] if gate >= 0 else 0
        return temp if temp > 0 else self.p.default_extruder_temp


    # An unset gate map temp is the default temp so say so rather than imply the filament is known
    def _temperature_label(self, temp, source):
        if source == "mmu default" or (source == "gatemap" and temp == self.p.default_extruder_temp):
            return "default"
        return "new filament"


    # Residual filament temp is honored for loads outside the slicer's control: the initial
    # toolchange of a print and everything standalone
    def _residual_applies(self):
        return not (self.is_printing() or self.is_in_print()) or (not self._print_toolchange_done and not self.is_handling_runout)


    # Only raise when HH runs the purge, because it can't know when a slicer purge is complete
    @contextlib.contextmanager
    def _wrap_residual_heating(self, purge):
        macro = self._macro_name(self.p.purge_macro)
        owns_purge = purge == PURGE_STANDALONE and bool(
            macro and self.printer.lookup_object("gcode_macro %s" % macro, None)
        )
        if self._residual_restore is not None or not owns_purge or not self._residual_applies():
            yield
            return

        self._residual_restore = {}
        try:
            yield
        finally:
            self._end_residual_heating(success=False) # No-op if the load completed


    def _end_residual_heating(self, success=True):
        """
        Once the load (and purge) is complete, drop from the residual filament temp to the new
        filament temp and record that as what is now in the nozzle
        """
        restore, self._residual_restore = self._residual_restore, None
        if restore is None:
            return
        selected = self.mmu_unit().extruder_name()
        for extruder_name, state in restore.items():
            heater = self.printer.lookup_object(extruder_name).get_heater()
            loaded = success and extruder_name == selected
            if state['raised'] and not loaded:
                state['wrapper'].residual_heating_failed = True
            # Back to the original target unless it was cold, which isn't a usable temp
            new_temp = state['original'] if not loaded and state['original'] >= heater.min_extrude_temp else state['target']
            source = self._temperature_label(new_temp, "current" if state['original'] >= heater.min_extrude_temp else "gatemap")
            if state['raised'] and heater.target_temp > new_temp + self.p.extruder_temp_variance:
                self.log_info("Reducing extruder to %.1f%sC (%s temp) after %s" % (new_temp, UI_DEGREE, source, "purge" if loaded else "error"))
                self._set_extruder_temperature(new_temp, extruder_name)
                if loaded and (self.is_printing() or self.is_in_print()):
                    self._wait_for_extruder_temperature(new_temp, source, extruder_name)
            if loaded:
                state['wrapper'].set_filament_temp(new_temp)
                state['wrapper'].residual_heating_failed = False


    def selected_tool_string(self, tool=None):
        if tool is None:
            tool = self.tool_selected
        if tool == TOOL_GATE_BYPASS:
            return "Bypass"
        elif tool == TOOL_GATE_UNKNOWN:
            return "Unknown"
        else:
            return "T%d" % tool


    def selected_gate_string(self, gate=None):
        if gate is None:
            gate = self.gate_selected
        if gate == TOOL_GATE_BYPASS:
            return "bypass"
        elif gate == TOOL_GATE_UNKNOWN:
            return "unknown"
        else:
            return "#%d" % gate


    def gate_name(self, gate=None):
        if gate is None:
            gate = self.gate_selected
        if gate == TOOL_GATE_BYPASS:
            return "bypass"
        elif gate == TOOL_GATE_UNKNOWN:
            return "unknown gate"
        return "gate %d" % gate


    def selected_unit_string(self, unit=None):
        return " (unit #%d)" % self.unit_selected if self.mmu_machine.num_units > 1 else ""


    def _set_action(self, action):
        if action == self.action: return action
        old_action = self.action
        self.action = action

        # Any real FILAMENT movement operation other than the preload that consumes it
        # invalidates a pending shared-NFC spool_id. Do it BEFORE action_changed so the pending
        # LED (and its countdown) is torn down before this action paints its own effect - no
        # stomp. Preload grabs the pending up front (_grab_pending) so ACTION_PRELOAD is exempt.
        # Selector moves (SELECTING, and the HOMING an unhomed selector performs first) and
        # HEATING (a cold-extruder wait inside a bypass load, which consumes the pending at
        # its success tail) don't touch filament, so the natural "scan tag -> select
        # gate/bypass -> load" flow survives them.
        if action not in (ACTION_IDLE, ACTION_PRELOAD, ACTION_SELECTING, ACTION_HOMING, ACTION_HEATING):
            self._clear_pending()

        self.led_manager.action_changed(action, old_action)
        self.call_macro_if_defined(
            self.p.action_changed_macro,
            "ACTION='%s' OLD_ACTION='%s'" % (self._get_action_string(), self._get_action_string(old_action))
        )
        return old_action


    @contextlib.contextmanager
    def wrap_action(self, new_action):
        old_action = self._set_action(new_action)
        try:
            yield (old_action, new_action)
        finally:
            self._set_action(old_action)


    def _enable_mmu(self):
        if self.is_enabled: return
        self.reinit()
        self._load_persisted_state()
        self.is_enabled = True
        self.printer.send_event("mmu:enabled")
        self.log_always("MMU enabled")
        self._schedule_mmu_bootup_tasks()


    def _disable_mmu(self):
        if not self.is_enabled: return
        self._clear_pending() # Drop any pending shared-NFC spool_id/metadata on disable
        self._disable_filament_monitoring()
        self.set_hotend_off_timer()
        self.run_gcode_script("SET_IDLE_TIMEOUT TIMEOUT=%d" % self.default_idle_timeout)
        self.motors_onoff(on=False) # Will also unsync gear
        self.is_enabled = False
        self.printer.send_event("mmu:disabled")
        self.psm.set_print_state("standby")
        self.log_always("MMU disabled")


    def motors_onoff(self, on=False, motor="all"):
        if motor in ["all", "gear", "gears"]:
            if on:
                self.reset_sync_gear_to_extruder(force_grip=True)
            else:
                self.reset_sync_gear_to_extruder(False, force_grip=True)

        for mmu_unit in self.mmu_machine.units:
            mmu_unit.motors_onoff(on, motor)


    # On type-B MMUs the filament is permanently gripped by the gear so an idle lane
    # doesn't need its driver energized. Disabling saves power/heat and Klipper
    # re-enables on the next move

    def disable_idle_gear_stepper(self, gate=None):
        # No-op unless gate is a type-B lane. Leave a gear synced to extruder (printing) energized
        if gate is None:
            gate = self.gate_selected
        if gate < 0:
            return

        mmu_unit = self.mmu_unit(gate)
        if not (mmu_unit.multigear and mmu_unit.filament_always_gripped):
            return

        drive = mmu_unit.drive_obj(gate)
        if drive.is_synced_to_extruder():
            return

        drive.mmu_gear_stepper.do_enable(False)
        self.log_trace("Type-B idle gear stepper for gate %d disabled" % gate)


    def disable_all_idle_gear_steppers(self):
        disabled_any = False
        for mmu_unit in self.mmu_machine.units:
            if not (mmu_unit.multigear and mmu_unit.filament_always_gripped):
                continue
            for drive in mmu_unit.drives:
                if not drive.is_synced_to_extruder():
                    drive.mmu_gear_stepper.do_enable(False)
                    disabled_any = True
        if disabled_any:
            self.log_trace("All type-B idle gear steppers de-energized")


    def _random_failure(self):
        """
        For developer testing to introduce random failures in loading/unload operations
        """
        if self.p.test_random_failures and random.randint(0, 10) == 0:
            raise MmuError("Randomized testing failure")


# -----------------------------------------------------------------------------------------------------------
# TOOL SELECTION FUNCTIONS
# -----------------------------------------------------------------------------------------------------------

    def refresh_tool_gate(self, quiet=False):
        """
        Ensure correct tool mapping to gate and visualize state
        """
        self.gate_maps.ensure_ttg_match()
        if not quiet:
            msg = self._mmu_visual_to_string()
            msg += "\n%s" % self.get_filament_position_string()
            self.log_info(msg, color=True)


    def _get_current_override(self):
        status = self.gcode_move.get_status(0)
        return status["speed_factor"], status["extrude_factor"]


    def _restore_tool_override(self, tool):
        if tool < 0 or tool != self.tool_selected:
            return

        speed_factor = self.tool_speed_multipliers[tool]
        extrude_factor = self.tool_extrusion_multipliers[tool]

        speed_percent = round(speed_factor * 100)
        extrude_percent = round(extrude_factor * 100)

        current_speed_factor, current_extrude_factor = self._get_current_override()

        self.run_gcode_script(f"M220 S{speed_percent}")
        self.run_gcode_script(f"M221 S{extrude_percent}")

        if (
            current_speed_factor != speed_factor
            or current_extrude_factor != extrude_factor
        ):
            self.log_debug(
                f"Restored speed/extrusion multiplier for tool "
                f"T{tool} ({speed_percent}%/{extrude_percent}%)"
            )


    def _record_tool_override(self):
        tool = self.tool_selected
        if tool < 0:
            return

        current_speed_factor, current_extrude_factor = self._get_current_override()

        old_speed_factor = self.tool_speed_multipliers[tool]
        old_extrude_factor = self.tool_extrusion_multipliers[tool]

        if (
            old_speed_factor != current_speed_factor
            or old_extrude_factor != current_extrude_factor
        ):
            self.tool_speed_multipliers[tool] = current_speed_factor
            self.tool_extrusion_multipliers[tool] = current_extrude_factor

            speed_percent = round(current_speed_factor * 100)
            extrude_percent = round(current_extrude_factor * 100)

            self.log_debug(
                f"Saved speed/extrusion multiplier for tool "
                f"T{tool} ({speed_percent}%/{extrude_percent}%)"
            )


    def _set_tool_override(self, tool, speed_percent, extrude_percent):
        tools = range(self.num_gates) if tool == -1 else [tool]

        for i in tools:
            if speed_percent is not None:
                self.tool_speed_multipliers[i] = speed_percent / 100
            if extrude_percent is not None:
                self.tool_extrusion_multipliers[i] = extrude_percent / 100

            self._restore_tool_override(i)  # Update now if tool is selected

        target = "all tools" if tool == -1 else f"tool T{tool}"

        if speed_percent is not None:
            self.log_debug(f"Set speed multiplier for {target} to {speed_percent}%")
        if extrude_percent is not None:
            self.log_debug(f"Set extrusion multiplier for {target} to {extrude_percent}%")


    # Primary method to select and loads tool. Assumes we are unloaded
    def _select_and_load_tool(self, tool, purge=None):

        try:
            self.log_debug('Loading tool %s...' % self.selected_tool_string(tool))
            from_gate = self.gate_selected
            self.select_tool(tool)
            gate = self.ttg_map[tool] if tool >= 0 else self.gate_selected
            if tool >= 0:
                # The EndlessSpool test below needs an exact GATE_EMPTY, and gate_status is
                # otherwise only corrected at bootup - a gate left GATE_UNKNOWN would skip
                # the path and load an empty gate. Scoped to this gate; a no-op without
                # gate sensors. Attributes are kept: the temperature is about to be used.
                self.gate_maps.validate_gate_status([gate], clear_attributes=False)
            if self.gate_status[gate] == GATE_EMPTY:
                if self.endless_spool_enabled and self.p.endless_spool_on_load:
                    next_gate, msg = self.gate_maps.get_next_endless_spool_gate(tool, gate)
                    if next_gate == -1:
                        raise MmuError("Gate %d is empty!\nNo alternatives gates available after checking %s" % (gate, msg))

                    self.log_error("Gate %d is empty! Checking for alternative gates %s" % (gate, msg))
                    self.log_info("Remapping %s to gate %d" % (self.selected_tool_string(tool), next_gate))
                    self.gate_maps.remap_tool(tool, next_gate)
                    self.select_tool(tool)

                else:
                    raise MmuError(
                        f"Gate {gate} is empty (and EndlessSpool on load is disabled)\n"
                        f"Load gate, remap tool to another gate, or correct the state with "
                        f"'MMU_CHECK_GATE GATE={gate}' or "
                        f"'MMU_GATE_MAP GATE={gate} AVAILABLE=1'"
                    )

            # Determine purge volume for toolchange/load. Valid only during toolchange/load operation
            (self.toolchange_purge_volume, self._slicer_purge_volume, self._material_purge_volume,
             self._purge_residual_length, self._purge_fragment_length) = self._calc_purge_volume(self._last_tool, tool)

            self.load_sequence(purge=purge)
            self._restore_tool_override(self.tool_selected) # Restore M220 and M221 overrides

        finally:
            self.toolchange_purge_volume = self._slicer_purge_volume = self._material_purge_volume = 0.
            self._purge_residual_length = self._purge_fragment_length = 0.


    def _calc_purge_volume(self, from_tool, to_tool, from_material=None):
        """
        Helper to determine purge volume for toolchange.
        Uses new printer toolhead for residuals and, unless from_material is given,
        the material recorded for the filament in its extruder

          Rtn:
            Tuple (total purge volume, slicer portion of volume, material change portion of volume,
                   toolhead residual length, cut fragment length)

          TODO FIXME: This is no longer correct if switching between toolheads because
                      color in previous toolhead is not the last slicer color
        """
        bypass = to_tool == TOOL_GATE_BYPASS

        svolume = 0.

        slicer_purge_volumes = self.slicer_tool_map['purge_volumes']
        if slicer_purge_volumes and to_tool >= 0: # The slicer's volumes are per tool
            if from_tool >= 0: 
                svolume = slicer_purge_volumes[from_tool][to_tool]
            else:   
                # Assume worse case because we don't know from_tool
                svolume = max(row[to_tool] for row in slicer_purge_volumes)
            svolume *= self.p.purge_volume_multiplier

        # Always add volume of residual filament (cut fragment and bit always left in the hotend)
        if bypass:
            to_unit = self.mmu_unit()
            to_material = self.bypass_filament.get('material', '')
        else:
            # A gate that no tool maps to still loads its own filament
            to_gate = self.ttg_map[to_tool] if to_tool >= 0 else self.gate_selected
            to_unit = self.mmu_unit(gate=to_gate)
            to_material = self.gate_material[to_gate] if to_gate >= 0 else ''
        wrapper = to_unit.extruder_wrapper
        remaining = wrapper.get_status(0)['extruder_filament_remaining']
        fragment = wrapper.filament_cut_fragment
        extruder = self.printer.lookup_object(wrapper.extruder_name(), None)
        filament_area = getattr(extruder, 'filament_area', None) or math.pi * (1.75 / 2) ** 2

        # Extra volume to flush out a different material
        if from_material is None:
            from_material = to_unit.extruder_wrapper.filament_remaining_material
        mvolume = 0.
        if self.gate_maps.is_material_change(from_material, to_material):
            mvolume = self.p.purge_material_change_volume

        total = svolume + mvolume + filament_area * remaining
        total = max(total, self.p.purge_change_min_volume)

        return total, svolume, mvolume, remaining - fragment, fragment


    def _record_residual_filament(self):
        """
        Record what the bypass filament leaves in the nozzle, where known, so the next load can purge for it.
        A gate's is recorded when it loads. Not unless the last load's purge is known to have completed:
        what was there before may still be in the nozzle
        """
        filament = self.active_filament
        wrapper = self.mmu_unit().extruder_wrapper
        if self.gate_selected != TOOL_GATE_BYPASS or not wrapper.load_purged:
            return
        if filament.get('material'):
            wrapper.set_filament_material(filament['material'])
        if filament.get('color'):
            wrapper.set_filament_color(filament['color'])
        temp = filament.get('temperature') or 0
        if temp > 0 and not wrapper.get_filament_temp():
            wrapper.set_filament_temp(temp)


    def _load_extruder_only(self, purge):
        """
        Load just the extruder, as for the bypass. The filament pushes out what the last one
        left in the extruder, as a full load's does
        """
        try:
            (self.toolchange_purge_volume, self._slicer_purge_volume, self._material_purge_volume,
             self._purge_residual_length, self._purge_fragment_length) = self._calc_purge_volume(self._last_tool, self.tool_selected)
            self.load_sequence(bowden_move=0., extruder_only=True, purge=purge)
        finally:
            self.toolchange_purge_volume = self._slicer_purge_volume = self._material_purge_volume = 0.
            self._purge_residual_length = self._purge_fragment_length = 0.


    def _recover_failed_bypass_load(self):
        """
        Only a toolhead sensor can say whether a failed bypass load got the filament in
        """
        if self.gate_selected != TOOL_GATE_BYPASS or self.sensor_manager.check_sensor(SENSOR_TOOLHEAD) is None:
            self.set_filament_pos_state(FILAMENT_POS_UNKNOWN)
        else:
            self.recover_filament_pos()


    # Primary method to unload current tool but retain selection
    def _unload_tool(self, form_tip=None, prev_tool=None):
        if self.filament_pos == FILAMENT_POS_UNLOADED:
            self.log_info("Tool already unloaded")
            return

        self.log_debug("Unloading tool %s" % self.selected_tool_string())
        # Use the actual tool that was in use *before* this toolchange began
        # Falls back to current selection if not provided (backwards compatible)
        self._set_last_tool(self.tool_selected if prev_tool is None else prev_tool)
        self._record_tool_override() # Remember M220 and M221 overrides
        self.unload_sequence(form_tip=form_tip)


    # Important to always inform use of "toolchange" operation is case there is an error and manual recovery is necessary
    def _note_toolchange(self, m117_msg):
        self._last_toolchange = m117_msg
        if self.p.log_m117_messages:
            self.run_gcode_script("M117 %s" % m117_msg)


    # Tell the sequence macros about where to move to next
    def _set_next_position(self, next_pos):
        if next_pos:
            self.wrap_gcode_command("SET_GCODE_VARIABLE MACRO=%s VARIABLE=next_xy VALUE=%s,%s" % (self.p.park_macro, next_pos[0], next_pos[1]))
            self.wrap_gcode_command("SET_GCODE_VARIABLE MACRO=%s VARIABLE=next_pos VALUE=True" % self.p.park_macro)
        else:
            self.wrap_gcode_command("SET_GCODE_VARIABLE MACRO=%s VARIABLE=next_pos VALUE=False" % self.p.park_macro)


    def _unit_owns_selection(self, mmu_unit, gate):
        """Whether a real gate or an integrated bypass belongs to mmu_unit."""
        if mmu_unit.owns_gate(gate):
            return True
        if gate == TOOL_GATE_BYPASS:
            # Only an owned bypass is a selector position. A standalone one borrows
            # the first unit's extruder and sensors but is independent of every selector.
            return mmu_unit is self.mmu_machine.unit_with_bypass
        return False


    def _unit_may_have_filament(self, mmu_unit):
        """Whether selector motion on mmu_unit may be obstructed by filament."""
        return (
            self.filament_pos != FILAMENT_POS_UNLOADED and
            (self.gate_selected == TOOL_GATE_UNKNOWN or
             self._unit_owns_selection(mmu_unit, self.gate_selected))
        )


    def home_unit(self, mmu_unit, reselect=True):
        """
        Home the specific mmu unit
        Params:
          reselect - whether to reselect gate (default is True)
        """
        selector = mmu_unit.selector
        if not selector.requires_homing: return # Class-B and other non-physical selectors

        prev_gate = self.gate_selected
        owns_selection = self._unit_owns_selection(mmu_unit, prev_gate)

        # Selector homing never moves filament. Refuse unless the target unit is definitely
        # empty; an unrelated unit may still home without disturbing the active filament.
        if self._unit_may_have_filament(mmu_unit):
            if prev_gate == TOOL_GATE_UNKNOWN:
                raise MmuError(
                    "Cannot home %s because filament state or gate ownership is unknown. "
                    "Use MMU_RECOVER GATE=xx first" % mmu_unit.name)
            raise MmuError("Cannot home %s because it may have filament loaded. Unload filament first" % mmu_unit.name)

        # An unrelated unit can home without disturbing the active gate. For the owning unit
        # (or an empty, as-yet-unselected machine), invalidate the logical selection before the
        # physical move and restore it afterwards only when requested.
        scoped_selection = owns_selection or prev_gate == TOOL_GATE_UNKNOWN
        try:
            if scoped_selection:
                self._set_gate_selected(TOOL_GATE_UNKNOWN)
            selector.home()
            if scoped_selection and reselect:
                self.select_gate(prev_gate if prev_gate != TOOL_GATE_UNKNOWN else mmu_unit.first_gate)
        except MmuError:
            if scoped_selection:
                self._set_gate_selected(TOOL_GATE_UNKNOWN)
            raise


    def select_gate(self, gate):
        mmu_unit = self.mmu_unit(gate)
        selector = mmu_unit.selector

        # Keep homing outside the selection error handler. home_unit() preserves the owning
        # gate when an unload fails and invalidates it itself when selector homing fails; the
        # blanket unselect below would otherwise erase the recovery identity in the first case.
        # A standalone bypass is no selector position, so it needs no unit homed
        standalone_bypass = gate == TOOL_GATE_BYPASS and self.mmu_machine.unit_with_bypass is None
        if gate != self.gate_selected and not selector.is_homed and not mmu_unit.selector_held and not standalone_bypass:
            self.log_info(f"MMU selector for gate {gate} not homed, will home before continuing")
            self.home_unit(mmu_unit, reselect=False)

        try:
            if gate == self.gate_selected:
                selector.select_gate(gate) # Always give selector a chance to fix position
            else:
                self._next_gate = gate # Valid only during the gate selection process
                selector.select_gate(gate)
                self._set_gate_selected(gate) # Will send gate/unit changed events

        except MmuError as ee:
            self.unselect_gate()
            raise ee

        finally:
            self._next_gate = None


    def unselect_gate(self):
        self.selector().select_gate(TOOL_GATE_UNKNOWN) # Required for type-B MMU's to unsync
        self._set_gate_selected(TOOL_GATE_UNKNOWN)


    def select_tool(self, tool):
        if tool < 0 or tool >= self.num_gates:
            self.log_always("Tool %s does not exist" % self.selected_tool_string(tool))
            return

        gate = self.ttg_map[tool]
        if tool == self.tool_selected and gate == self.gate_selected:
            self.select_gate(gate) # Some selectors need to be re-synced
            return

        self.log_debug("Selecting tool %s on gate %d..." % (self.selected_tool_string(tool), gate))
        self.select_gate(gate)
        self._set_tool_selected(tool)
        self.log_info("Tool %s enabled%s" % (self.selected_tool_string(tool), (" on gate %d" % gate) if tool != gate else ""))


    def select_bypass(self):
        if (
            self.tool_selected == TOOL_GATE_BYPASS and
            self.gate_selected == TOOL_GATE_BYPASS
        ):
            return

        self.log_info("Selecting filament bypass...")
        self.select_gate(TOOL_GATE_BYPASS)
        self._set_tool_selected(TOOL_GATE_BYPASS)
        self.set_filament_direction(DIRECTION_LOAD)
        self.log_info("Bypass enabled")


    def unselect_bypass_before_calibration(self):
        """
        Calibrating or resetting a bypass position can change which unit owns the bypass, and
        with it the extruder and sensors a selected bypass uses. Drop the selection first.
        Returns whether it was dropped, for reselect_bypass_after_calibration()
        """
        owner_by_position = not any(unit.show_bypass for unit in self.mmu_machine.units)
        if self.gate_selected != TOOL_GATE_BYPASS or not owner_by_position:
            return False
        self._set_gate_selected(TOOL_GATE_UNKNOWN)
        return True


    def reselect_bypass_after_calibration(self):
        """
        Select the bypass again on the unit that now owns it, unless calibration left a gate selected
        """
        if self.gate_selected != TOOL_GATE_UNKNOWN:
            return
        owner = self.mmu_machine.unit_with_bypass
        if owner is not None and not owner.calibrator.check_calibrated(CALIBRATED_SELECTOR):
            self.log_info("Bypass is no longer selected. Use MMU_SELECT_BYPASS once the selector on %s is calibrated" % owner.name)
            return
        try:
            with self.wrap_sync_gear_to_extruder():
                self.select_bypass()
        except MmuError as ee:
            self.handle_mmu_error(ee)


    def _set_tool_selected(self, tool):
        if tool != self.tool_selected:
            self.tool_selected = tool
            self.printer.send_event("mmu:tool_selected", self.tool_selected)
            self.var_manager.set(VARS_MMU_TOOL_SELECTED, self.tool_selected, write=True)


    def _set_gate_selected(self, gate):
        prev_gate = self.gate_selected
        if gate == prev_gate:
            return
        prev_extruder = self.mmu_unit().extruder_wrapper

        # IMPORTANT: ---------------------------------------------------------
        # That this is the only block outside reinit() where gate_selected
        # is mutated because gate_selected event must be called and sync
        # state must be corrected
        if prev_gate >= 0:
            self.drive(prev_gate).sync_mode(DRIVE_UNSYNCED)
            self.disable_idle_gear_stepper(prev_gate) # Type-B: disable lane we are leaving
        self.td1.release()
        self.gate_selected = gate
        if gate >= 0 and (prev_gate < 0 or self.drive(gate) is not self.drive(prev_gate)):
            self.drive(gate).reset_extruder_anchor() # The extruder has not been moving this gate's filament
        if gate >= 0:
            self.drive(gate).hold_position()
        # --------------------------------------------------------------------

        new_unit_index = self.mmu_unit(gate).unit_index
        self._set_unit_selected(new_unit_index)

        # Each toolhead keeps its own retraction
        extruder = self.mmu_unit(gate).extruder_wrapper
        if extruder is not prev_extruder:
            prev_extruder.set_retracted_length(self.park_retracted_length())
            self._set_park_retracted_length(extruder.retracted_length)

        self.printer.send_event("mmu:gate_selected", self.gate_selected, prev_gate)
        self.mmu_unit(gate).calibrator.restore_gear_rd()

        # Update from/to leds after selection
        self.led_manager.gate_map_changed(prev_gate)
        self.led_manager.gate_map_changed(gate)

        self.var_manager.set(VARS_MMU_GATE_SELECTED, self.gate_selected, write=True)
        if self.movement_telemetry.listeners:
            self.movement_telemetry.state('gate_changed', previous_gate=prev_gate,
                                         gate=gate, unit=self.mmu_unit(gate).name)

        # A real gate in use means the bypass filament is gone
        if gate >= 0 and self.bypass_filament:
            self.set_bypass_filament({})


    def _set_unit_selected(self, unit_index):
        prev_unit = self.unit_selected
        if unit_index == prev_unit:
            return

        self.unit_selected = unit_index
        self.printer.send_event("mmu:unit_selected", self.unit_selected, prev_unit)



# -----------------------------------------------------------------------------------------------------------
# MOONRAKER HOOKS (SLICER INTEGRATION)
# -----------------------------------------------------------------------------------------------------------

    def _moonraker_push_lane_data(self, gate_ids = None):
        gate_ids = [(i, self.gate_spool_id[i]) for i in range(self.num_gates)] if gate_ids is None else gate_ids
        if gate_ids:
            try:
                webhooks = self.printer.lookup_object('webhooks')
                webhooks.call_remote_method("moonraker_push_lane_data", gate_ids=gate_ids)
            except Exception as e:
                self.log_debug("Failed to push lane data to Moonraker: %s" % str(e))


    def _moonraker_sync_lane_data(self):
        # Push all current gate data to Moonraker
        self._moonraker_push_lane_data()

        # Request cleanup of old lanes that no longer exist
        try:
            webhooks = self.printer.lookup_object('webhooks')
            webhooks.call_remote_method("moonraker_cleanup_lane_data", num_gates=self.num_gates)
        except Exception as e:
            self.log_debug("Failed to cleanup old lane data: %s" % str(e))



# -----------------------------------------------------------------------------------------------------------
# MOONRAKER SPOOLMAN INTEGRATION
# -----------------------------------------------------------------------------------------------------------

    def _spoolman_sync(self, quiet = True):
        """
        Synchronize gate and filament data with Spoolman based on the configured support mode.

        Behavior depends on `self.p.spoolman_support`:

        - SPOOLMAN_PULL:
            Pull gate assignments and filament attributes from the Spoolman
            database, replacing the local gate map.

        - SPOOLMAN_PUSH:
            Push local gate assignments to Spoolman (for visualization), and
            update local gate map filament attributes from Spoolman, potentially
            overwriting local attribute data.

        - SPOOLMAN_READONLY:
            Update local filament attributes from Spoolman without modifying
            gate assignments.

        Args:
            quiet (bool): If True, suppress non-critical logging during synchronization.
        """
        if self.p.spoolman_support == SPOOLMAN_PULL:   # Remote gate map
            self._spoolman_pull_gate_map(quiet=quiet)
    
        elif self.p.spoolman_support == SPOOLMAN_PUSH: # Local gate map
            self._spoolman_push_gate_map(quiet=quiet)
    
        elif self.p.spoolman_support == SPOOLMAN_READONLY: # Get filament attributes only
            self._spoolman_update_filaments(quiet=quiet)


    def _spoolman_activate_spool(self, spool_id=-1):
        """
        Activate or deactivate a Spoolman spool via Moonraker.

        Args:
            spool_id: Spool ID to activate. 0 deactivates; negative values
                result in no action.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        try:
            webhooks = self.printer.lookup_object('webhooks')
            if spool_id < 0:
                self.log_debug("Spoolman spool_id not set for current gate")
            else:
                if spool_id == 0:
                    self.log_debug("Deactivating spoolman spool...")
                    spool_id = None  # id=0 no longer deactivates
                else:
                    self.log_debug("Activating spoolman spool %s..." % spool_id)
                webhooks.call_remote_method("spoolman_set_active_spool", spool_id=spool_id)
        except Exception as e:
            self.log_error("Error while setting active spool: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))


    def _spoolman_update_filaments(self, gate_ids=None, quiet=True):
        """
        Request filament attributes from Spoolman for specified gates.

        Args:
            gate_ids: Optional list of (gate_id, spool_id) pairs. If None,
                all gates with valid spool IDs are requested.
            quiet: If True, suppress non-critical output.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        if gate_ids is None:
            pruned_gate_ids = [(g, self.gate_spool_id[g])
                               for g in range(self.num_gates)
                               if self.gate_spool_id[g] >= 0]
        else:
            pruned_gate_ids = [(g, sid) for g, sid in gate_ids if sid >= 0]

        if pruned_gate_ids:
            # A caller-supplied gate set is a targeted (re)assignment - fetch those spools live
            # so out-of-band Spoolman edits are reflected. A full sync (gate_ids is None) uses
            # the Moonraker cache to avoid a per-spool fan-out.
            refresh = gate_ids is not None
            self.log_debug("Requesting gate/spool_id pairs from Spoolman: %s (refresh=%s)" % (pruned_gate_ids, refresh))
            try:
                webhooks = self.printer.lookup_object('webhooks')
                webhooks.call_remote_method("spoolman_get_filaments",
                                            gate_ids=pruned_gate_ids,
                                            silent=quiet,
                                            refresh=refresh)
            except Exception as e:
                self.log_error("Error while fetching filament attributes from spoolman: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))


    def _spoolman_push_gate_map(self, gate_ids=None, quiet=True):
        """
        Push the current gate-to-spool mapping to Spoolman.

        Args:
            gate_ids: Optional list of (gate_id, spool_id) pairs. If None,
                all gates are pushed.
            quiet: If True, suppress non-critical output.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        self.log_debug("Pushing gate mapping to Spoolman")
        if gate_ids is None:
            gate_ids = [(i, self.gate_spool_id[i]) for i in range(self.num_gates)]
        try:
            webhooks = self.printer.lookup_object('webhooks')
            self.log_debug("Storing gate map in spoolman db...")
            webhooks.call_remote_method("spoolman_push_gate_map", gate_ids=gate_ids, silent=quiet)
        except Exception as e:
            self.log_error("Error while pushing gate map to spoolman: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))


    def _spoolman_pull_gate_map(self, quiet=True):
        """
        Request and apply the gate map stored in Spoolman.

        Args:
            quiet: If True, suppress non-critical output.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        self.log_debug("Requesting the gate map from Spoolman")
        try:
            webhooks = self.printer.lookup_object('webhooks')
            webhooks.call_remote_method("spoolman_pull_gate_map", silent=quiet)
        except Exception as e:
            self.log_error("Error while requesting gate map from spoolman: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))


    def _spoolman_clear_gate_map(self, sync=False, quiet=True):
        """
        Clear spool-to-gate associations in Spoolman.

        Args:
            sync: If True, request synchronous clearing.
            quiet: If True, suppress non-critical output.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        self.log_debug("Requesting to clear the gate map in Spoolman")
        try:
            webhooks = self.printer.lookup_object('webhooks')
            webhooks.call_remote_method("spoolman_clear_spools_for_printer", sync=sync, silent=quiet)
        except Exception as e:
            self.log_error("Error while clearing spoolman gate mapping: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))


    def _spoolman_refresh(self, fix, quiet=True):
        """
        Refresh the Spoolman cache to pick up external changes.

        Args:
            fix: Whether to request corrective reconciliation.
            quiet: If True, suppress non-critical output.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        self.log_debug("Requesting to refresh the spoolman gate cache")
        try:
            webhooks = self.printer.lookup_object('webhooks')
            webhooks.call_remote_method("spoolman_refresh", fix=fix, silent=quiet)
        except Exception as e:
            self.log_error("Error while refreshing spoolman gate cache: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))


    def _spoolman_set_spool_gate(self, spool_id, gate, sync=False, quiet=True):
        """
        Force a spool-to-gate association in Spoolman.

        Args:
            spool_id: Spool ID to associate.
            gate: Gate ID to assign the spool to.
            sync: If True, request synchronous update.
            quiet: If True, suppress non-critical output.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        self.log_debug("Setting spool %d to gate %d directly in spoolman db" % (spool_id, gate))
        try:
            webhooks = self.printer.lookup_object('webhooks')
            webhooks.call_remote_method("spoolman_set_spool_gate",
                                        spool_id=spool_id, gate=gate,
                                        sync=sync, silent=quiet)
        except Exception as e:
            self.log_error("Error while setting spoolman gate association: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))


    def _spoolman_unset_spool_gate(self, spool_id=None, gate=None, sync=False, quiet=True):
        """
        Remove a spool-to-gate association in Spoolman.

        Args:
            spool_id: Optional spool ID to unassign.
            gate: Optional gate ID to clear.
            sync: If True, request synchronous update.
            quiet: If True, suppress non-critical output.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        self.log_debug("Unsetting spool %s or gate %s in spoolman db" % (spool_id, gate))
        try:
            webhooks = self.printer.lookup_object('webhooks')
            webhooks.call_remote_method("spoolman_unset_spool_gate",
                                        spool_id=spool_id, gate=gate,
                                        sync=sync, silent=quiet)
        except Exception as e:
            self.log_error("Error while unsetting spoolman gate association: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))


    def _spoolman_display_spool_info(self, spool_id):
        """
        Request and display detailed information for a spool.

        Args:
            spool_id: Spool ID to query.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        try:
            webhooks = self.printer.lookup_object('webhooks')
            webhooks.call_remote_method("spoolman_get_spool_info", spool_id=spool_id)
        except Exception as e:
            self.log_error("Error while displaying spool info: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))


    def _spoolman_display_spool_location(self, printer=None):
        """
        Request and display the spool location map.

        Args:
            printer: Optional printer identifier to filter results.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        try:
            webhooks = self.printer.lookup_object('webhooks')
            webhooks.call_remote_method("spoolman_display_spool_location", printer=printer)
        except Exception as e:
            self.log_error("Error while displaying spool location map: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))


    def _nfc_tag_read(self, uid, gate=None, metadata=None, unit=None):
        """
        Entry point for a tag read from a unit's NFC manager. Two independent
        concerns:
          1. Record the uid (and, if a deep read produced it, metadata) into the local
             gate map - immediately for a known (per-gate) reader, or staged as pending
             for a shared reader (applied to whichever gate the next load/preload
             targets). This happens even when Spoolman is disabled.
          2. If Spoolman is active, resolve the UID to a spool (optionally
             auto-creating). A resolved spool is authoritative and overrides the
             metadata-derived attributes.

        'unit' is the mmu_unit whose reader produced the read (targets the read/fail
        LED flashes - whole segment for shared, the gate's own LEDs for per-gate).
        """
        # Resolve the reader's unit (nfc_deep_read is per-unit). Callers always pass it; fall
        # back to the gate's unit for a per-gate read that didn't.
        if unit is None and gate is not None:
            unit = self.mmu_unit(gate)

        # LED feedback: a brief "tag read" flash - whole segment for a shared read, the
        # gate's own LEDs for a per-gate read. If the async lookup resolves, the result
        # takes over (pending overlay / gate map render); a failure queues the fail flash.
        if unit is not None and self._nfc_led_enabled(unit):
            self._nfc_led_on_read(unit, deep=bool(metadata), gate=gate)
        if gate is None:
            self._stage_pending_tag(uid, metadata, unit)
        else:
            self._apply_tag_to_gate(gate, uid, metadata)
        # Record the UID unconditionally, regardless of Spoolman mode, AFTER
        # _apply_tag_to_gate above: that method compares the incoming uid against the
        # CURRENT gate_spool_rfid to detect "a new physical tag" (clearing a stale
        # spool_id) - updating the map before that comparison would make every read look
        # unchanged. _apply_tag_to_gate already writes rfid itself except under
        # SPOOLMAN_PULL (remote owns filament attributes there), which would otherwise
        # leave gate_spool_rfid perpetually blank and NFC neighbor-field arbitration
        # (find_gate_by_rfid) unable to answer "whose tag is this?" on a PULL-mode
        # machine. This call is a no-op when the value is already current (see
        # set_gate_rfid). Local identity cache only; does not affect what's authoritative
        # or pushed to Spoolman.
        if gate is not None and uid:
            self.gate_maps.set_gate_rfid(gate, uid)
        if self.p.spoolman_support != SPOOLMAN_OFF:
            self._spoolman_get_spool_by_uid(uid, gate=gate, metadata=metadata, unit=unit)


    def stage_pending_measurement(self, record, removed=False):
        """
        Stage an off-path TD-1 reading to be applied to the gate preloaded next.

        Mirrors _stage_pending_tag and shares its timeout. No LED overlay - the base
        pending phase belongs to a pending spool_id.
        """
        self.pending_measurement = record
        self._arm_pending_timer()
        self._pending_led_sync()
        # log_info, not log_debug - the only acknowledgment an off-path scanner produces
        self.log_info("TD-1: %s TD %.2f, color %s - staged for the next gate loaded"
                      % ("filament removed," if removed else "measured",
                         record['td'], record['color']))


    def _stage_pending_tag(self, uid, metadata, unit=None):
        """
        Stage a tag (uid, with or without deep-read metadata) from a shared reader
        to be applied to the gate that the next load/preload targets (mirrors
        pending_spool_id). A resolved Spoolman spool takes precedence in
        _check_pending_filament.
        """
        self.pending_tag = (uid, metadata)
        self.pending_tag_source = (None if unit is None else unit.unit_index, metadata is not None)
        self._arm_pending_timer()
        self._pending_led_sync()
        # log_info, not log_debug: this is the ONLY acknowledgment a shared reader produces.
        # A per-gate read says "gate N filament set from tag ..." (_apply_tag_to_gate), so at
        # debug level a shared read looked like nothing had happened at all.
        if isinstance(metadata, dict) and metadata.get('material'):
            name, material, vendor, _color, temperature = self._filament_from_metadata(metadata)
            self.log_info("NFC: tag %s read: %s %s %s @ %dC - staged for the next gate loaded"
                          % (uid, vendor, material, name, temperature))
        else:
            self.log_info("NFC: tag %s read, but it carries no usable filament data - staged for the next gate loaded"
                          % uid)


    def _apply_tag_to_gate(self, gate, uid, metadata):
        """
        Populate the local gate map for 'gate' from a scanned tag: always records the
        uid, and additionally applies filament attributes if the tag carried usable
        metadata. Does not assign a spool_id from metadata alone; if a Spoolman spool
        later resolves for this tag it takes precedence and overwrites these attributes.

        A uid different from the observed UID and every known Spoolman alias means the
        physical spool changed, so any existing spool_id is cleared. An alternate tag
        registered to the same spool keeps the assignment while becoming the newly
        observed gate UID.
        """
        if self.p.spoolman_support == SPOOLMAN_PULL:
            return # Remote gate map owns filament attributes, including rfid/spool_id

        mod_gate_ids = []
        uid_norm = self.gate_maps.normalize_gate_rfid(uid)
        known_uids = self.gate_maps.gate_spool_rfid_aliases[gate]
        same_spool = (uid_norm is not None and
                      (uid_norm == self.gate_maps.gate_spool_rfid[gate] or uid_norm in known_uids))
        if not same_spool and self.gate_maps.gate_spool_id[gate] > 0:
            self.gate_maps.renew_gate_map() # Copy before mutation so webhooks sees the change
            mod_gate_ids = self.gate_maps.assign_spool_id(gate, -1)

        if isinstance(metadata, dict) and metadata.get('material'):
            name, material, vendor, color, temperature = self._filament_from_metadata(metadata)
            self.gate_maps.set_gate_filament_from_tag(
                gate, name=name, material=material, vendor=vendor,
                color=color, temperature=temperature, rfid=uid)
            self.log_info("NFC: gate %d filament set from tag: %s %s %s @ %dC" % (
                gate, vendor, material, name, temperature))
        else:
            self.gate_maps.set_gate_filament_from_tag(gate, rfid=uid)
            self.log_info("NFC: tag %s recorded for gate %d (no usable filament data)" % (uid, gate))

        if mod_gate_ids:
            if self.p.spoolman_support == SPOOLMAN_PUSH:
                self._spoolman_push_gate_map(mod_gate_ids)
            elif self.p.spoolman_support == SPOOLMAN_READONLY:
                self._spoolman_update_filaments(mod_gate_ids)


    def _filament_from_metadata(self, metadata):
        """
        Map parsed tag metadata to (name, material, vendor, color, temperature).
        Nozzle temperature is the median of the tag's min/max range (matching the
        Spoolman filament default), falling back to a single bound or the printer
        default.
        """
        def _mi(v):
            try:
                return int(v)
            except (TypeError, ValueError):
                return None
        material = str(metadata.get('material') or '').strip()
        vendor   = str(metadata.get('brand') or '').strip()
        color    = str(metadata.get('color_hex') or '').strip().lstrip('#')
        detail   = str(metadata.get('material_detail') or '').strip().replace('_', ' ')
        name     = detail or material
        min_t, max_t = _mi(metadata.get('min_temp')), _mi(metadata.get('max_temp'))
        if min_t is not None and max_t is not None:
            temperature = int(round((min_t + max_t) / 2.0))
        elif max_t is not None:
            temperature = max_t
        elif min_t is not None:
            temperature = min_t
        else:
            temperature = int(self.p.default_extruder_temp)
        return name, material, vendor, color, temperature


    def _load_tigertag_registry(self):
        """
        With nfc_tigertag_registry on, add the TigerTag IDs Moonraker downloaded into
        <config>/mmu/optional/tigertag to the tag parser's tables. Once, at startup: a newer
        download takes effect on the next restart. One line in mmu.log (not the console)
        records the outcome, so a load that adds nothing can still be confirmed.

        Printer-wide, because there is one parser and one set of tables for every unit. Whether
        a unit's tags use them is that unit's nfc_deep_read: without it a tag is never parsed
        (MmuNfcManager._want_metadata), so only its UID is read.

        Every startup first resets the tables to the built-in ones: RESTART keeps the parser
        module loaded, so without it IDs an earlier startup added would survive the option
        being turned off, or a table Moonraker shrank or deleted
        """
        from .unit.nfc import tag_parser, tigertag_registry
        tag_parser.reset_tigertag_registry()
        if not self.p.nfc_tigertag_registry:
            return
        cache_dir = tigertag_registry.cache_dir(self.printer.get_start_args().get('config_file'))
        if not cache_dir:
            return
        import os
        found = sum(os.path.isfile(os.path.join(cache_dir, t.file + ".json")) for t in tigertag_registry.TABLES)
        if not found:
            self.log_to_file("TigerTag registry: no downloaded tables in %s yet, using the built-in tables" % cache_dir, prefix='')
            return
        try:
            added = tag_parser.load_tigertag_registry(cache_dir)
        except Exception as e:
            self.log_to_file("TigerTag registry: couldn't load from %s: %s" % (cache_dir, str(e)), prefix='')
            return
        self.log_to_file("TigerTag registry: loaded %d of %d tables from %s, %d new ID(s)"
                         % (found, len(tigertag_registry.TABLES), cache_dir, added), prefix='')


    def nfc_deep_read_enabled(self, unit):
        """
        True when 'unit's NFC reader should perform a deep read (read and parse the
        full tag contents, not just the UID). Per-unit master switch for all metadata
        behavior on that unit: parsing tag data, populating the local gate map from it,
        and (with the flags below) auto-creating a Spoolman spool. False for a None unit.
        """
        return unit is not None and bool(unit.p.nfc_deep_read)

    def nfc_auto_create_enabled(self, unit):
        """
        True when scanning an unknown NFC/RFID tag on 'unit' should auto-create a Spoolman
        spool from parsed tag data. Requires all of: a deep read on that unit (to have the
        metadata), the machine-level opt-in flag, and a writable Spoolman mode (auto-create
        is a write, so OFF/READONLY are excluded).
        """
        return (self.nfc_deep_read_enabled(unit)
                and bool(self.p.spoolman_nfc_auto_create)
                and self.p.spoolman_support not in (SPOOLMAN_OFF, SPOOLMAN_READONLY))


    def _spoolman_get_spool_by_uid(self, uid, gate=None, metadata=None, quiet=True, unit=None):
        """
        Resolve a scanned NFC/RFID tag UID to a spool via Spoolman.

        On a successful lookup Moonraker calls back with either
        'MMU_GATE_MAP NEXT_SPOOLID=<spool_id>' (gate is None) or
        'MMU_GATE_MAP GATE=<gate> SPOOLID=<spool_id>' (gate supplied).

        When the UID is unknown, spoolman_nfc_auto_create is enabled and the
        reader supplied parsed tag 'metadata' (material etc.), Moonraker creates
        a vendor/filament/spool from that data and registers the UID against it -
        turning the miss into a positive resolution. Auto-create is a write, so
        it is suppressed in OFF/READONLY modes regardless of the flag.

        Args:
            uid: Tag UID read from the NFC reader.
            gate: Optional gate the tag was read on. If None the resolved
                spool becomes the pending spool_id (shared reader); otherwise
                it is assigned directly to that gate (per-gate reader).
            metadata: Optional parsed tag payload (dict) from a deep tag read;
                required for auto-create, ignored otherwise. None for UID-only readers.
            quiet: If True, suppress non-critical output.
            unit: The mmu_unit whose reader produced the read (gates the per-unit
                nfc_deep_read that auto-create depends on). Defaults to the gate's unit.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        if unit is None and gate is not None:
            unit = self.mmu_unit(gate)
        save = self.nfc_auto_create_enabled(unit)
        self.log_debug("Requesting spool lookup for tag uid %s (gate %s, save %s) from spoolman" % (uid, gate, save))
        try:
            webhooks = self.printer.lookup_object('webhooks')
            webhooks.call_remote_method("spoolman_get_spool_by_uid",
                                        uid=uid, gate=gate, metadata=metadata, save=save, silent=quiet,
                                        prefer_db_temps=bool(self.p.spoolman_nfc_prefer_db_temps))
            # Shared-reader lookups (gate is None) are guarded until NEXT_SPOOLID
            # resolves, so no further shared reads dispatch a competing request.
            # Per-gate lookups are deliberate/rare and stay outside the guard.
            if gate is None:
                self._nfc_set_lookup_pending(True)
        except Exception as e:
            self.log_error("Error while looking up spool by tag uid: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))


    def _spoolman_register_tag(self, uid, metadata=None):
        """
        Manual (MMU_NFC REGISTER on a shared reader) report-only tag registration:
        resolve the UID in Spoolman - auto-creating a spool from tag metadata when
        spoolman_nfc_auto_create is enabled and the mode is writable - and report the
        outcome to the console. Unlike a normal shared read, NO callback follows:
        no pending spool_id, no gate map change, no lookup guard. Note: deliberately
        does not require the per-unit nfc_deep_read gate that nfc_auto_create_enabled()
        applies to automatic reads - REGISTER always performs an explicit deep read.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF:
            self.log_error("Cannot register tag: spoolman_support is off")
            return
        save = (bool(self.p.spoolman_nfc_auto_create)
                and self.p.spoolman_support not in (SPOOLMAN_OFF, SPOOLMAN_READONLY)
                and metadata is not None)
        self.log_debug("Registering tag uid %s with spoolman (report only, save %s)" % (uid, save))
        try:
            webhooks = self.printer.lookup_object('webhooks')
            webhooks.call_remote_method("spoolman_get_spool_by_uid",
                                        uid=uid, gate=None, metadata=metadata, save=save,
                                        silent=False, report_only=True,
                                        prefer_db_temps=bool(self.p.spoolman_nfc_prefer_db_temps))
        except Exception as e:
            self.log_error("Error while registering tag uid: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))


    def _spoolman_migrate_tags(self, direction, dry_run=False, quiet=False):
        """Ask Moonraker to move tag UIDs between the extra field and native tags"""
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        try:
            webhooks = self.printer.lookup_object('webhooks')
            webhooks.call_remote_method("spoolman_migrate_tags",
                                        direction=direction, dry_run=dry_run, silent=quiet)
        except Exception as e:
            self.log_error("Error while migrating tags: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))

    def _spoolman_set_spool_uid(self, spool_id, uid, append=False, quiet=True, gate=None):
        """
        Write NFC/RFID tag UID(s) onto a spool record in Spoolman so future
        scans of those tags resolve to this spool_id. Called by
        'MMU_SPOOLMAN_TAG SPOOLID=.. RFID=..', by a per-gate 'MMU_NFC REGISTER=1
        APPEND=1' binding a newly scanned tag onto the gate's assigned spool, and
        by 'MMU_SPOOLMAN_TAG GATE=.. SPOOLID=.. REGISTER=1'.

        This is the opposite direction to _spoolman_register_tag / MMU_NFC REGISTER=1
        (without APPEND), which takes a UID and finds (or auto-creates) a spool for it.
        Here the spool already exists and the tag is bound onto it - the case auto-create
        cannot serve.

        Args:
            spool_id: Spool ID to associate the tag with.
            uid: Tag UID (or comma-separated UIDs) to write onto the spool record.
            append: If True, add to the spool's existing UID(s) instead of replacing them.
            quiet: If True, suppress non-critical output.
            gate: If given, Moonraker confirms the write by calling back
                'MMU_GATE_MAP GATE=<gate> SPOOLID=<spool_id>' - the gate map is only
                updated once the write has actually succeeded, never optimistically.
        """
        if self.p.spoolman_support == SPOOLMAN_OFF: return
        self.log_debug("Registering tag uid %s against spool %s in spoolman db (append=%s)" % (uid, spool_id, append))
        try:
            webhooks = self.printer.lookup_object('webhooks')
            webhooks.call_remote_method("spoolman_set_spool_uid",
                                        spool_id=spool_id, uid=uid, append=append, silent=quiet, gate=gate)
        except Exception as e:
            self.log_error("Error while registering tag uid on spool: %s\n%s" % (str(e), SPOOLMAN_CONFIG_ERROR))



# -----------------------------------------------------------------------------------------------------------
# RUNOUT HANDLING
# -----------------------------------------------------------------------------------------------------------

    def _runout(self, event_type=None, sensor=None):
        """
        Handler for all "runout" type events including "clog" and "tangle".

        Args:
          event_type - type of runout, if None then caller isn't sure (runout or clog)
          sensor     - sensor that triggered the event or None if forced
        """
        # Any event raised before this point belongs to the same physical runout we are about to
        # handle, so a second sensor reporting it later can be recognized as a duplicate
        self.runout_last_handled_time = self.reactor.monotonic()

        # The encoder's own trip is marked in telemetry before the update that says it was disarmed
        trip_scope = self.mmu_unit().sync_feedback.telemetry_encoder_trip_scope(sensor == "Encoder")
        with trip_scope, self.wrap_suspend_filament_monitoring(): # Don't want runout accidentally triggering during handling
            self.is_handling_runout = (event_type == "runout") # Best starting assumption
            self.runout_sensor = self.runout_sensor_kind(sensor)

            # Only the entry sensor sees the end while the gear still holds the filament, and even then the
            # sensors after the gear have the last word. They are read now, before parking's retract can
            # pull the end back over one that has just cleared, and again whenever it matters
            self.runout_gate = self.gate_selected
            self.runout_past_gear = self.runout_sensor != SENSOR_ENTRY_PREFIX
            self.runout_at_toolhead = []
            self.runout_note_filament_end()
            self._save_toolhead_position_and_park('runout') # includes "clog" and "tangle"

            type_str = event_type or "runout/clog/tangle"
            where = "%s (%s)" % (self.selected_tool_string(), self.gate_name())
            sensor = sensor or "unknown sensor"
            flowguard_reason, self.flowguard_trip_reason = self.flowguard_trip_reason, None
            if self.tool_selected < 0:
                raise MmuError("Filament %s on an unknown or bypass tool\nManual intervention is required" % type_str)

            if self.filament_pos != FILAMENT_POS_LOADED and event_type is None:
                raise MmuError("Filament %s occurred but filament is marked as not loaded(?)\nManual intervention is required" % type_str)

            self.log_debug("Issue on tool T%d" % self.tool_selected)

            # Check for clog/tangle by looking for filament at the gate (or in the encoder)
            if event_type is None:
                if not self.check_filament_runout():
                    if self.has_encoder():
                        if sensor == "Encoder":
                            self.mmu_unit().sync_feedback.telemetry_encoder_trip(
                                'clog', "Encoder saw no filament movement over %.1f mm of extrusion "
                                "(triggering parameter: flowguard_encoder_max_motion)"
                                % self.encoder().get_clog_detection_length())
                        self.encoder().note_clog_detection_length()
                    # Eliminate runout
                    event_type = "clog/tangle"
                    self.is_handling_runout = False
                    raise MmuError(
                        "A clog/tangle has been detected on %s and requires manual intervention" % where,
                        hint="Check the nozzle and extruder for a clog and the spool for %s for a tangle, %s"
                             % (self.gate_name(), HINT_RELOAD)
                    )
                else:
                    # We definitely have a filament runout
                    if sensor == "Encoder" and self.has_encoder():
                        self.mmu_unit().sync_feedback.telemetry_encoder_trip(
                            'runout', "Encoder saw no filament movement and the gate is presumed empty")
                    type_str = event_type = "runout"
                    self.is_handling_runout = True # Will remain true until complete and continue or resume after error

            if event_type == "runout":
                # Whatever saw the runout, it is acted on later: if the end has by now reached the toolhead
                # nothing can recover it, so no swap is to be started
                self.runout_note_filament_end()
                if self.runout_at_toolhead:
                    raise MmuError(
                        "Filament runout detected on %s by %s, and the filament end has already passed: %s\n"
                        "It is too far from the MMU to be recovered. Manual intervention is required"
                        % (where, sensor, ", ".join(self.runout_at_toolhead)),
                        hint="Find where the filament ended or broke before the extruder, clear it, " + HINT_RELOAD
                    )

                if self.endless_spool_enabled:
                    # A forced runout names no sensor, so isn't subject to the unit's list
                    if self.runout_sensor and self.runout_sensor not in self.mmu_unit().p.endless_spool_runout_sensors:
                        raise MmuError(
                            "Runout detected on %s by %s\nEndlessSpool is not attempted for this sensor on MMU unit '%s' "
                            "('endless_spool_runout_sensors') - manual intervention is required" % (where, sensor, self.mmu_unit().name),
                            hint="Load a new spool (MMU_UNLOAD the old filament first if needed), %s" % HINT_RELOAD
                        )
                    self._next_tool = self.tool_selected # Valid only during the reload process - cleared in _continue_after()
                    self.gate_maps.set_gate_status(self.gate_selected, GATE_EMPTY) # Indicate current gate is empty
                    next_gate, msg = self.gate_maps.get_next_endless_spool_gate(self.tool_selected, self.gate_selected)
                    if next_gate == -1:
                        raise MmuError(
                            "Runout detected on %s by %s\nNo alternative gates available after checking %s" % (where, sensor, msg),
                            hint="Load a new spool (MMU_UNLOAD the old filament first if needed), %s" % HINT_RELOAD
                        )

                    self.log_error("A runout has been detected. Checking for alternative gates %s" % msg)
                    self.log_info("Remapping T%d to gate %d" % (self.tool_selected, next_gate))

                    try:
                        self.runout_swapping = True
                        if self.p.endless_spool_eject_gate >= 0:
                            self.log_info("Ejecting filament remains to designated waste gate %d" % self.p.endless_spool_eject_gate)
                            self.select_gate(self.p.endless_spool_eject_gate)
                        self._unload_tool(form_tip=FORM_TIP_STANDALONE)
                        self._eject_from_gate() # Push completely out of gate
                        self.select_gate(next_gate) # Necessary if unloaded to waste gate
                        self.gate_maps.remap_tool(self.tool_selected, next_gate)
                        self._select_and_load_tool(self.tool_selected, purge=PURGE_STANDALONE) # if user has set up standalone purging, respect option and purge.
                    except (MmuError, self.printer.command_error) as e:
                        ee = self.mmu_error_from(e)
                        raise ee.with_context("Occurred during EndlessSpool swap of %s to gate %d" % (where, next_gate)) from e
                    finally:
                        self.runout_swapping = False

                    self._continue_after("endless_spool")
                    self.pause_resume.send_resume_command() # Undo what runout sensor handling did
                    return
                else:
                    raise MmuError(
                        "Runout detected on %s by %s\nEndlessSpool mode is off - manual intervention is required" % (where, sensor),
                        hint="Load a new spool (MMU_UNLOAD the old filament first if needed), %s" % HINT_RELOAD
                    )

            reason = "A %s has been detected on %s by %s and requires manual intervention" % (type_str, where, sensor)
            if flowguard_reason:
                reason += "\nFlowGuard trip reason: %s" % flowguard_reason
            if event_type == "clog":
                hint = "Check the nozzle and extruder of %s for a clog, %s" % (where, HINT_RELOAD)
            elif event_type == "tangle":
                hint = "Check the spool for %s for a tangle or snag, %s" % (self.gate_name(), HINT_RELOAD)
            else:
                hint = None
            raise MmuError(reason, hint=hint)


    # Wait for all movement to stop
    def movequeue_wait(self):
        self.toolhead.wait_moves()


    def movequeue_dwell(self, dwell):
        if dwell > 0.:
            self.toolhead.dwell(dwell)



# -----------------------------------------------------------------------------------------------------------
# INTERNAL (HIDDEN) PRINT WORKFLOW WRAPPER COMMANDS
# -----------------------------------------------------------------------------------------------------------

class MmuWrapperCancelPrintCommand(BaseCommand):

    CMD = "CANCEL_PRINT"
    HELP_BRIEF = "Internal wrapper around default CANCEL_PRINT command"
    HELP_PARAMS = "%s: %s\n" % (CMD, HELP_BRIEF)
    HELP_SUPPLEMENT = ""

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, None, CATEGORY_INTERNAL)

    def _run(self, gcmd):
        if self.mmu.is_enabled:
            self.mmu.psm.fix_started_state() # Get out of 'started' state before transition to cancelled
            self.mmu.log_debug("MMU CANCEL_PRINT wrapper called")
            self.mmu._clear_mmu_error_dialog()
            self.mmu._save_toolhead_position_and_park("cancel")
            self.mmu.wrap_gcode_command("__CANCEL_PRINT", exception=None)
            self.mmu.psm.on_print_end("cancelled")
        else:
            self.mmu.wrap_gcode_command("__CANCEL_PRINT", exception=None)


class MmuWrapperResumeCommand(BaseCommand):

    CMD = "RESUME"
    HELP_BRIEF = "Internal wrapper around default RESUME command"
    HELP_PARAMS = "%s: %s\n" % (CMD, HELP_BRIEF)
    HELP_SUPPLEMENT = ""

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, None, CATEGORY_INTERNAL)

    def _run(self, gcmd):
        if not self.mmu.is_enabled:
            # User defined or Klipper default behavior
            self.mmu.wrap_gcode_command(" ".join(("__RESUME", gcmd.get_raw_command_parameters())), None)
            return

        self.mmu.log_debug("MMU RESUME wrapper called")
        if not self.mmu.is_paused():
            self.mmu.log_always("Print is not paused. Resume ignored.")
            return

        force_in_print = bool(gcmd.get_int('FORCE_IN_PRINT', 0, minval=0, maxval=1)) # Mimic in-print
        try:
            self.mmu._clear_mmu_error_dialog()
            if self.mmu.is_mmu_paused_and_locked():
                self.mmu._mmu_unlock()

            # Decide if we are ready to resume and give user opportunity to fix state first
            if self.mmu.sensor_manager.check_sensor(SENSOR_TOOLHEAD) is True and not self.mmu._fragment_covers_toolhead_sensor():
                self.mmu.set_filament_pos_state(FILAMENT_POS_LOADED, silent=True)
                self.mmu.log_always("Automatically set filament state to LOADED based on toolhead sensor")
            if self.mmu.filament_pos not in [FILAMENT_POS_UNLOADED, FILAMENT_POS_LOADED]:
                raise MmuError(
                    "Cannot resume because filament position not indicated as fully loaded (or unloaded).\nEnsure filament is loaded/unloaded and run MMU_RECOVER LOADED=1 or MMU_RECOVER LOADED=0 or just MMU_RECOVER to reset state, then RESUME again",
                    hint="Finish loading or unloading the filament, run MMU_RECOVER (MMU_RECOVER LOADED=1 if it is loaded to the nozzle), then RESUME"
                )

            # Prevent BASE_RESUME from moving toolhead
            if TOOLHEAD_POSITION_STATE in self.mmu.gcode_move.saved_states:
                try:
                    self.mmu.gcode_move.saved_states['PAUSE_STATE']['last_position'][:3] = self.mmu.gcode_move.last_position[:3]
                except KeyError:
                    self.mmu.log_error("PAUSE_STATE not defined!")

            self.mmu.wrap_gcode_command(" ".join(("__RESUME", gcmd.get_raw_command_parameters())), exception=None)
            try:
                self.mmu._continue_after("resume", force_in_print=force_in_print)
            except self.mmu.printer.command_error as ee:
                # The print is already running again, so a failed restore move must pause it again
                raise self.mmu.mmu_error_from(ee) from ee
        except MmuError as ee:
            self.mmu.handle_mmu_error(ee)


class MmuWrapperPauseCommand(BaseCommand):

    CMD = "PAUSE"
    HELP_BRIEF = "Internal wrapper around default PAUSE command"
    HELP_PARAMS = "%s: %s\n" % (CMD, HELP_BRIEF)
    HELP_SUPPLEMENT = ""

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, None, CATEGORY_INTERNAL)

    def _run(self, gcmd):
        if self.mmu.is_enabled:
            self.mmu.psm.fix_started_state() # Get out of 'started' state
            self.mmu.log_debug("MMU PAUSE wrapper called")
            self.mmu._save_toolhead_position_and_park("pause")
        self.mmu.wrap_gcode_command(" ".join(("__PAUSE", gcmd.get_raw_command_parameters())), exception=None)


class MmuWrapperClearPauseCommand(BaseCommand):

    CMD = "CLEAR_PAUSE"
    HELP_BRIEF = "Internal wrapper around default CLEAR_PAUSE command"
    HELP_PARAMS = "%s: %s\n" % (CMD, HELP_BRIEF)
    HELP_SUPPLEMENT = ""

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, None, CATEGORY_INTERNAL)

    def _run(self, gcmd):
        if self.mmu.is_enabled:
            self.mmu.log_debug("MMU CLEAR_PAUSE wrapper called")
            self.mmu._clear_mmu_error_dialog()
            self.mmu._clear_macro_state()
            if self.mmu.saved_toolhead_operation == 'pause':
                self.mmu._clear_saved_toolhead_position()
        self.mmu.wrap_gcode_command("__CLEAR_PAUSE", exception=None)
