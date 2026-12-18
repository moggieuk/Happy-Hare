# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Implements MMU_LOAD command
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


class MmuLoadCommand(BaseCommand):

    CMD = "MMU_LOAD"

    HELP_BRIEF = "Loads filament on current tool/gate or optionally loads just the extruder for bypass or recovery usage (EXTRUDER_ONLY=1)"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "EXTRUDER_ONLY = [0|1]\n"
        + "SKIP_PURGE    = [0|1]\n"
        + "RESTORE       = [0|1]\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD}                 ...Load filament from current gate\n"
        + f"{CMD} SKIP_PURGE=1    ...Load filament from current gate skipping purge macro\n"
        + f"{CMD} EXTRUDER_ONLY=1 ...Load filament into extruder (assumes filament is at extruder entrance)\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(
            name=self.CMD,
            handler=self._run,
            help_brief=self.HELP_BRIEF,
            help_params=self.HELP_PARAMS,
            help_supplement=self.HELP_SUPPLEMENT,
            category=CATEGORY_GENERAL,
            toolchange=True
        )

    def _run(self, gcmd):
        # Note: BaseCommand wrapper already logs commandline + handles HELP=1.
        mmu = self.mmu

        if self.check_if_disabled(): return

        in_bypass = (mmu.gate_selected == TOOL_GATE_BYPASS)
        extruder_only = bool(gcmd.get_int('EXTRUDER_ONLY', 0, minval=0, maxval=1) or in_bypass)
        if not extruder_only:
            if self.check_if_not_calibrated(CALIBRATED_ESSENTIAL, check_gates=[mmu.gate_selected]): return

        mmu.fix_started_state()

        skip_purge = bool(gcmd.get_int('SKIP_PURGE', 0, minval=0, maxval=1))
        restore = bool(gcmd.get_int('RESTORE', 1, minval=0, maxval=1))
        do_purge = PURGE_STANDALONE if not skip_purge else PURGE_NONE

        try:
            with mmu.wrap_sync_gear_to_extruder():
                with mmu.wrap_suspend_filament_monitoring(): # Don't want runout accidentally triggering during filament load
                    if mmu.filament_pos != FILAMENT_POS_UNLOADED:
                        mmu.log_always("Filament already loaded")
                        return

                    mmu._note_toolchange("> %s" % mmu.selected_tool_string())

                    if extruder_only:
                        # The filament pushes out what the last one left in the extruder, as a full load's does
                        try:
                            (mmu.toolchange_purge_volume, mmu._slicer_purge_volume, mmu._material_purge_volume,
                             mmu._purge_residual_length, mmu._purge_fragment_length) = mmu._calc_purge_volume(mmu._last_tool, mmu.tool_selected)
                            mmu.load_sequence(bowden_move=0., extruder_only=True, purge=do_purge)
                        finally:
                            mmu.toolchange_purge_volume = mmu._slicer_purge_volume = mmu._material_purge_volume = 0.
                            mmu._purge_residual_length = mmu._purge_fragment_length = 0.

                    else:
                        mmu._next_tool = mmu.tool_selected # Valid only during the load process - cleared in _continue_after()
                        mmu.last_statistics = {}
                        mmu._save_toolhead_position_and_park('load')
                        if mmu.tool_selected == TOOL_GATE_UNKNOWN:
                            mmu.log_error("Selected gate is not mapped to any tool. Will load filament but be sure to use MMU_TTG_MAP to assign tool")

                        mmu._select_and_load_tool(mmu.tool_selected, purge=do_purge)
                        mmu._persist_gate_statistics()
                        mmu._continue_after('load', restore=restore)

                    mmu._persist_swap_statistics()

        except (MmuError, mmu.printer.command_error) as ee:
            ee = mmu.mmu_error_from(ee)
            mmu.handle_mmu_error(ee.with_context("Occurred when loading tool: %s" % mmu._last_toolchange))
            if mmu.tool_selected == TOOL_GATE_BYPASS:
                mmu.set_filament_pos_state(FILAMENT_POS_UNKNOWN)
