# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Implements MMU_TEST_PURGE command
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


class MmuTestPurgeCommand(BaseCommand):
    """
    Convenience macro for calling the standalone purging macro.
    """

    CMD = "MMU_TEST_PURGE"

    HELP_BRIEF = "Convenience macro for calling the standalone purging macro"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "LAST_TOOL           = t\n"
        + "NEXT_TOOL           = t\n"
        + "EXTRUDER_ONLY       = 1 To prevent syncing with MMU\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD}                          ...Run the standalone purge macro for the current tool\n"
        + f"{CMD} LAST_TOOL=0 NEXT_TOOL=2  ...Purge using the volume calculated for a change from tool 0 to tool 2\n"
        + f"{CMD} EXTRUDER_ONLY=1          ...Purge without syncing the MMU gear motor\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(
            name=self.CMD,
            handler=self._run,
            help_brief=self.HELP_BRIEF,
            help_params=self.HELP_PARAMS,
            help_supplement=self.HELP_SUPPLEMENT,
            category=CATEGORY_TESTING
        )

    def _run(self, gcmd):
        # BaseCommand wrapper already logs commandline + handles HELP=1.
        mmu = self.mmu

        if self.check_if_disabled(): return

        extruder_only = bool(gcmd.get_int('EXTRUDER_ONLY', 0, minval=0, maxval=1))
        last_tool = gcmd.get_int('LAST_TOOL', mmu._last_tool, minval=0, maxval=mmu.num_gates - 1)
        next_tool = gcmd.get_int('NEXT_TOOL', mmu.tool_selected, minval=0, maxval=mmu.num_gates - 1)
        next_tool = max(0, next_tool)


        if not mmu.p.purge_macro:
            mmu.log_warning("Purge not possible because `purge_macro` is not defined")
            return

        _last_tool, _next_tool = mmu._last_tool, mmu._next_tool
        mmu._last_tool, mmu._next_tool = last_tool, next_tool  # Valid only during this test
        try:
            with mmu.wrap_sync_gear_to_extruder():

                # Determine purge volume for test (mimic regular call to purge macro)
                from_material = mmu.gate_material[mmu.ttg_map[last_tool]] if last_tool >= 0 else ""
                (mmu.toolchange_purge_volume, mmu._slicer_purge_volume, mmu._material_purge_volume,
                 mmu._purge_residual_length, mmu._purge_fragment_length) = mmu._calc_purge_volume(
                    last_tool, next_tool, from_material=from_material
                )

                msg = "Note that the suggested purge volume is based on the current MMU_SLICER_TOOL_MAP"
                msg += "\nIf this is not set you might find it useful to run 'MMU_CALC_PURGE_VOLUMES MULTIPLIER=..'"
                msg += "\nto create a purge volume map from current filament colors."
                msg += "\nYou can also specify 'LAST_TOOL=.. NEXT_TOOL=..' to this command to override currently loaded tool"
                mmu.log_info(msg)

                mmu.purge_standalone(extruder_only=extruder_only)

        except MmuError as ee:
            mmu.handle_mmu_error(ee)

        finally:
            mmu.toolchange_purge_volume = mmu._slicer_purge_volume = mmu._material_purge_volume = 0.
            mmu._purge_residual_length = mmu._purge_fragment_length = 0.
            mmu._last_tool, mmu._next_tool = _last_tool, _next_tool  # Restore real values
