# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Implements composable MMU step commands:
#   MMU_STEP_LOAD_GATE
#   MMU_STEP_UNLOAD_GATE
#   MMU_STEP_LOAD_BOWDEN
#   MMU_STEP_UNLOAD_BOWDEN
#   MMU_STEP_HOME_EXTRUDER
#   MMU_STEP_LOAD_TOOLHEAD
#   MMU_STEP_UNLOAD_TOOLHEAD
#   MMU_STEP_HOMING_MOVE
#   MMU_STEP_MOVE
#   MMU_STEP_SET_FILAMENT
#   MMU_STEP_SET_ACTION
#
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#

# Happy Hare imports
from ..mmu_constants     import *
from ..mmu_utils         import MmuError
from .mmu_base_command   import *
from .mmu_misc_mixins    import MoveMixin


class MmuStepLoadGateCommand(BaseCommand):

    CMD = "_MMU_STEP_LOAD_GATE"
    HELP_BRIEF = "User composable loading step: Move filament from gate to start of bowden"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "TARGET = mm   Optional signed position from gate endstop after homing (starts parked)\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD} ...Load filament from the gate to the start of the bowden (used in custom load sequences)\n"
        + f"{CMD} TARGET=45 ...Home then position 45mm past the endstop, compensating encoder overshoot; abort on failure\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, self.HELP_SUPPLEMENT, CATEGORY_STEPS)

    def _run(self, gcmd):
        mmu = self.mmu
        target = gcmd.get_float('TARGET', None)

        try:
            if target is not None:
                if not mmu.is_enabled or mmu.gate_selected < 0:
                    raise MmuError("TARGET requires an enabled MMU with a selected gate")
                if mmu.filament_pos != FILAMENT_POS_UNLOADED:
                    raise MmuError("TARGET requires filament parked in the selected gate")
                if mmu._shared_gate_path_occupied(mmu.mmu_unit().p.gate_homing_endstop, mmu.gate_selected):
                    raise MmuError("Cannot load to TARGET: shared gate path is occupied")
            with mmu.wrap_sync_gear_to_extruder():
                if target is None:
                    mmu._load_gate()
                else:
                    overshoot = mmu._load_gate(home_to_edge=True)
                    # A short target can require retracting after encoder pickup.
                    mmu.move_filament("Position from gate endstop", target - overshoot)
                    mmu.movequeue_wait() # Finish positioning before a following cutter command.
        except MmuError as ee:
            if target is not None:
                # A caller such as the cutter must not continue after failed homing.
                raise gcmd.error("_MMU_STEP_LOAD_GATE: %s" % str(ee)) from ee
            mmu.handle_mmu_error(ee.with_message("_MMU_STEP_LOAD_GATE: %s" % str(ee)))


class MmuStepUnloadGateCommand(BaseCommand):

    CMD = "_MMU_STEP_UNLOAD_GATE"
    HELP_BRIEF = "User composable unloading step: Move filament from start of bowden and park in the gate"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "FULL   = [0|1]\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD}        ...Unload filament from the bowden and park in the gate (fast, minimal homing)\n"
        + f"{CMD} FULL=1 ...Unload with full homing distance (use when starting position is uncertain)\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, self.HELP_SUPPLEMENT, CATEGORY_STEPS)

    def _run(self, gcmd):
        mmu = self.mmu

        full = bool(gcmd.get_int('FULL', 0, minval=0, maxval=1))
        homing_buffer, mmu.step_unload_homing_buffer = mmu.step_unload_homing_buffer, 0.
        try:
            with mmu.wrap_sync_gear_to_extruder():
                mmu._unload_gate(extra_homing=None if full else homing_buffer)
        except MmuError as ee:
            mmu.handle_mmu_error(ee.with_message("_MMU_STEP_UNLOAD_GATE: %s" % str(ee)))


class MmuStepLoadBowdenCommand(BaseCommand):

    CMD = "_MMU_STEP_LOAD_BOWDEN"
    HELP_BRIEF = "User composable loading step: Smart loading of bowden"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "LENGTH    = mm   Override the default calibrated bowden length)\n"
        + "START_POS = mm   Position of filament past the gate homing point at start of move\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD}            ...Load the bowden using the calibrated length\n"
        + f"{CMD} LENGTH=650 ...Load 650mm of bowden instead of the calibrated length\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, self.HELP_SUPPLEMENT, CATEGORY_STEPS)

    def _run(self, gcmd):
        mmu = self.mmu

        length = gcmd.get_float('LENGTH', None, minval=0.)
        start_pos = gcmd.get_float('START_POS', 0.)
        try:
            with mmu.wrap_sync_gear_to_extruder():
                mmu._load_bowden(length, start_pos=start_pos)
        except MmuError as ee:
            mmu.handle_mmu_error(ee.with_message("_MMU_STEP_LOAD_BOWDEN: %s" % str(ee)))


class MmuStepUnloadBowdenCommand(BaseCommand):

    CMD = "_MMU_STEP_UNLOAD_BOWDEN"
    HELP_BRIEF = "User composable unloading step: Smart unloading of bowden"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "LENGTH   = mm   Override the default calibrated bowden length)\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD}            ...Unload the bowden using the calibrated length\n"
        + f"{CMD} LENGTH=650 ...Unload 650mm of bowden instead of the calibrated length\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, self.HELP_SUPPLEMENT, CATEGORY_STEPS)

    def _run(self, gcmd):
        mmu = self.mmu

        length = gcmd.get_float('LENGTH', None, minval=0.)
        start_pos, mmu.step_unload_overshoot = mmu.step_unload_overshoot, 0.
        try:
            with mmu.wrap_sync_gear_to_extruder():
                _, mmu.step_unload_homing_buffer = mmu._unload_bowden(length, start_pos=start_pos)
        except MmuError as ee:
            mmu.handle_mmu_error(ee.with_message("_MMU_STEP_UNLOAD_BOWDEN: %s" % str(ee)))


class MmuStepHomeExtruderCommand(BaseCommand):

    CMD = "_MMU_STEP_HOME_EXTRUDER"
    HELP_BRIEF = "User composable loading step: Home to extruder sensor or entrance through collision detection"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD} ...Home filament to the extruder entrance (sensor or collision detection)\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, self.HELP_SUPPLEMENT, CATEGORY_STEPS)

    def _run(self, gcmd):
        mmu = self.mmu

        mmu.step_entry_aligned = False
        try:
            with mmu.wrap_sync_gear_to_extruder():
                mmu._home_to_extruder(mmu.mmu_unit().p.extruder_homing_max)
            mmu.step_entry_aligned = mmu.mmu_unit().p.extruder_homing_endstop == SENSOR_EXTRUDER_ENTRY
        except MmuError as ee:
            mmu.handle_mmu_error(ee.with_message("_MMU_STEP_HOME_EXTRUDER: %s" % str(ee)))


class MmuStepLoadToolheadCommand(BaseCommand):

    CMD = "_MMU_STEP_LOAD_TOOLHEAD"
    HELP_BRIEF = "User composable loading step: Toolhead loading"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "EXTRUDER_ONLY   = [0|1] Extruder only load (e.g. when in bypass)\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD}                 ...Load filament from the extruder entrance into the nozzle\n"
        + f"{CMD} EXTRUDER_ONLY=1 ...Load the extruder only (e.g. when using bypass)\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, self.HELP_SUPPLEMENT, CATEGORY_STEPS)

    def _run(self, gcmd):
        mmu = self.mmu

        extruder_only = gcmd.get_int('EXTRUDER_ONLY', 0)
        # Consume once, even on failure or an extruder-only load.
        aligned, mmu.step_entry_aligned = mmu.step_entry_aligned, False
        try:
            with mmu.wrap_sync_gear_to_extruder():
                mmu._load_extruder(extruder_only, aligned_entry=aligned and not extruder_only)
        except MmuError as ee:
            mmu.handle_mmu_error(ee.with_message("_MMU_STEP_LOAD_TOOLHEAD: %s" % str(ee)))


class MmuStepUnloadToolheadCommand(BaseCommand):

    CMD = "_MMU_STEP_UNLOAD_TOOLHEAD"
    HELP_BRIEF = "User composable unloading step: Toolhead unloading"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "EXTRUDER_ONLY   = [0|1] Extruder only unload (e.g. when in bypass)\n"
        + "PARK_POS        = mm    The starting position of the filament in extruder (after tip forming / retraction)\n"
        + "CUT_FRAGMENT    = mm    Length cut off by tip cutting, used to detect a missed cut (default: current unload's)\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD}                 ...Unload filament from the nozzle back to the extruder entrance\n"
        + f"{CMD} PARK_POS=35     ...Unload assuming the tip is parked 35mm inside the extruder\n"
        + f"{CMD} EXTRUDER_ONLY=1 ...Unload the extruder only (e.g. when using bypass)\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, self.HELP_SUPPLEMENT, CATEGORY_STEPS)

    def _run(self, gcmd):
        mmu = self.mmu

        extruder_only = bool(gcmd.get_int('EXTRUDER_ONLY', 0))
        park_pos = gcmd.get_float('PARK_POS', -mmu.drive().get_filament_position())
        cut_fragment = gcmd.get_float('CUT_FRAGMENT', mmu.unload_cut_fragment, minval=0.)
        try:
            with mmu.wrap_sync_gear_to_extruder():
                park_pos = min(
                    mmu.mmu_unit().toolhead_wrapper.p.toolhead_extruder_to_nozzle,
                    max(0, park_pos)
                )
                mmu.drive().set_filament_position(-park_pos)
                _, mmu.step_unload_overshoot, _ = mmu._unload_extruder(extruder_only=extruder_only, cut_fragment=cut_fragment)
        except MmuError as ee:
            mmu.handle_mmu_error(ee.with_message("_MMU_STEP_UNLOAD_TOOLHEAD: %s" % str(ee)))


class MmuStepHomingMoveCommand(MoveMixin, BaseCommand):

    CMD = "_MMU_STEP_HOMING_MOVE"
    HELP_BRIEF = "User composable loading step: Generic homing move"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "(see MMU_TEST_HOMING_MOVE HELP=1 for options)\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD} MOVE=50 ENDSTOP=extruder STOP_ON_ENDSTOP=1 ...Home up to 50mm onto the extruder entry sensor\n"
        + f"{CMD} MOVE=100 MOTOR=gear ENDSTOP=encoder STOP_ON_ENDSTOP=1 ...Home the gear motor up to 100mm using the encoder\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, self.HELP_SUPPLEMENT, CATEGORY_STEPS)

    def _run(self, gcmd):
        mmu = self.mmu

        allow_bypass = bool(gcmd.get_int('ALLOW_BYPASS', 0, minval=0, maxval=1))
        try:
            with mmu.wrap_sync_gear_to_extruder():
                self._homing_move_cmd(
                    gcmd,
                    "User defined step homing move",
                    allow_bypass=allow_bypass
                )
        except MmuError as ee:
            mmu.handle_mmu_error(ee.with_message("_MMU_STEP_HOMING_MOVE: %s" % str(ee)))


class MmuStepMoveCommand(MoveMixin, BaseCommand):

    CMD = "_MMU_STEP_MOVE"
    HELP_BRIEF = "User composable loading step: Generic move"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "(see MMU_TEST_MOVE HELP=1 for options)\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD} MOVE=50                    ...Move filament 50mm on the gear motor\n"
        + f"{CMD} MOVE=100 MOTOR=gear+extruder ...Move filament 100mm with the gear synced to the extruder\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, self.HELP_SUPPLEMENT, CATEGORY_STEPS)

    def _run(self, gcmd):
        mmu = self.mmu

        allow_bypass = bool(gcmd.get_int('ALLOW_BYPASS', 0, minval=0, maxval=1))
        try:
            with mmu.wrap_sync_gear_to_extruder():
                self._move_cmd(
                    gcmd,
                    "User defined step move",
                    allow_bypass=allow_bypass
                )
        except MmuError as ee:
            mmu.handle_mmu_error(ee.with_message("_MMU_STEP_MOVE: %s" % str(ee)))


class MmuStepSetFilamentCommand(BaseCommand):

    CMD = "_MMU_STEP_SET_FILAMENT"
    HELP_BRIEF = "User composable loading step: Set filament position state"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "STATE   = _state_ Filament position state\n"
        + "SILENT  = [0|1]   Set to suppress logging of new position\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD} STATE=0          ...Mark filament as fully unloaded\n"
        + f"{CMD} STATE=10 SILENT=1 ...Mark filament as loaded without logging (values are FILAMENT_POS_* constants)\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, self.HELP_SUPPLEMENT, CATEGORY_STEPS)

    def _run(self, gcmd):
        mmu = self.mmu

        state = gcmd.get_int('STATE', minval=FILAMENT_POS_UNKNOWN, maxval=FILAMENT_POS_LOADED)
        silent = gcmd.get_int('SILENT', 0)
        mmu.set_filament_pos_state(state, silent)


class MmuStepSetActionCommand(BaseCommand):

    CMD = "_MMU_STEP_SET_ACTION"
    HELP_BRIEF = "User composable loading step: Set action state"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "RESTORE = [0|1]   Set to restore previous action state\n"
        + "STATE   = _state_ Set action state and save previous for restore operation\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD} STATE=1   ...Set the action state (e.g. 1 = Loading; values are ACTION_* constants) saving the previous\n"
        + f"{CMD} RESTORE=1 ...Restore the previously saved action state\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(self.CMD, self._run, self.HELP_BRIEF, self.HELP_PARAMS, self.HELP_SUPPLEMENT, CATEGORY_STEPS)

    def _run(self, gcmd):
        mmu = self.mmu

        if gcmd.get_int('RESTORE', 0):
            if mmu._old_action is not None:
                mmu._set_action(mmu._old_action)
            mmu._old_action = None
        else:
            state = gcmd.get_int('STATE', minval=ACTION_IDLE, maxval=ACTION_PURGING)
            if mmu._old_action is None:
                mmu._old_action = mmu._set_action(state)
            else:
                mmu._set_action(state)
