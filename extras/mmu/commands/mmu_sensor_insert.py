# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Implements MMU_SENSOR_INSERT command
#
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#

# Happy Hare imports
from ..mmu_constants   import *
from ..mmu_utils       import MmuError
from .mmu_base_command import *


class MmuSensorInsertCommand(BaseCommand):
    """
    Callback to handle insert event from an MMU sensor.

    Params:
        EVENTTIME will contain reactor time that the sensor triggered
                  and command was queued
        SENSOR    will contain sensor name
        GATE      will be set if specific mmu entry or mmu exit sensor
    """

    CMD = "__MMU_SENSOR_INSERT"

    HELP_BRIEF = "Internal MMU filament insertion handler"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "EVENTTIME = #(float)\n"
        + "SENSOR    = _sensor_name_\n"
        + "GATE      = #(int)\n"
    )
    HELP_SUPPLEMENT = ""  # Internal callback command

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(
            name=self.CMD,
            handler=self._run,
            help_brief=self.HELP_BRIEF,
            help_params=self.HELP_PARAMS,
            help_supplement=self.HELP_SUPPLEMENT,
            category=CATEGORY_INTERNAL
        )

    def _run(self, gcmd):
        # BaseCommand wrapper already logs commandline + handles HELP=1.
        mmu = self.mmu

        if not mmu.is_enabled: return
        mmu.fix_started_state()

        eventtime = gcmd.get_float('EVENTTIME', mmu.reactor.monotonic())
        gate = gcmd.get_int('GATE', None)
        raw_sensor = gcmd.get('SENSOR', "")
        sensor = mmu.sensor_manager.get_unprefixed_sensor_name(raw_sensor)

        try:
            with mmu.wrap_sync_gear_to_extruder():

                # Insert callbacks are queued behind any running command, so the
                # filament may have gone again by the time this one is delivered.
                queued = mmu.sensor_manager.event_was_queued(eventtime)
                sensor_state = mmu.sensor_manager.check_event_sensor(raw_sensor, gate, eventtime=eventtime)
                if sensor_state is False:
                    if queued:
                        mmu.log_debug("Ignoring stale insert on %s (no longer detects filament)" % raw_sensor)
                    else:
                        mmu.log_warning(
                            "Insert on %s ignored because the sensor bounced (no longer detects filament). "
                            "Consider increasing sensor_min_debounce_delay" % raw_sensor
                        )
                    return
                if sensor_state is None:
                    mmu.log_assertion(
                        "Insert handler suspects sensor malfunction on %s (cannot be read). Ignored"
                        % raw_sensor
                    )
                    return

                if sensor.startswith(SENSOR_ENTRY_PREFIX) and gate is not None:
                    # Entry detection proves filament presence, but not a completed preload.
                    mmu.gate_maps.set_gate_status(gate, GATE_UNKNOWN)

                    # Never start autoload during another MMU operation.
                    if mmu.action != ACTION_IDLE:
                        mmu._check_pending_filament(gate)  # Have spool_id ready?
                        mmu.log_debug("Not autoloading gate %d: an MMU operation is already "
                                      "in progress" % gate)
                    elif not mmu.is_printing() and mmu.mmu_unit(gate).p.gate_autoload:
                        # MMU_PRELOAD consumes pending NFC data before moving.
                        mmu.gcode.run_script_from_command("MMU_PRELOAD GATE=%d" % gate)
                    else:
                        mmu._check_pending_filament(gate)  # Have spool_id ready?

                elif sensor == SENSOR_EXTRUDER_ENTRY:
                    if mmu.gate_selected != TOOL_GATE_BYPASS:
                        msg = "bypass not selected"
                    elif mmu.is_printing():
                        msg = "actively printing"  # Should not get here!
                    elif mmu.filament_pos != FILAMENT_POS_UNLOADED:
                        msg = "extruder cannot be verified as unloaded. Try running MMU_RECOVER to fix state"
                    elif not mmu.p.bypass_autoload:
                        msg = "bypass autoload is disabled"
                    else:
                        mmu.log_debug("Autoloading extruder")
                        with mmu.wrap_suspend_filament_monitoring():
                            mmu._note_toolchange("> Bypass")
                            mmu.load_sequence(
                                bowden_move=0.,
                                extruder_only=True,
                                purge=PURGE_NONE
                            )
                        return

                    mmu.log_debug("Ignoring extruder insertion because %s" % msg)

                else:
                    mmu.log_assertion(
                        "Unexpected/unhandled sensor insert event on %s. Ignored"
                        % raw_sensor
                    )

        except MmuError as ee:
            mmu.handle_mmu_error(ee)
