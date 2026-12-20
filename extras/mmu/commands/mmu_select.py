# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Implements the MMU_SELECT command (including BYPASS=1)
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


class MmuSelectCommand(BaseCommand):

    CMD = "MMU_SELECT"

    HELP_BRIEF = "Select the specified logical tool (following TTG map) or physical gate"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "TOOL   = #(int) Logical tool index (0..num_gates-1)\n"
        + "GATE   = #(int) Physical gate index (0..num_gates-1)\n"
        + "BYPASS = [0|1]\n"
        + "QUIET  = [0|1]\n"
        + "(must specify TOOL, GATE, or BYPASS)\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD} TOOL=2   ...Select tool 2 (moves selector to the mapped gate but does not load)\n"
        + f"{CMD} GATE=0   ...Select physical gate 0 directly\n"
        + f"{CMD} BYPASS=1 ...Select the bypass (for direct-to-extruder loading)\n"
    )

    def __init__(self, mmu):
        super().__init__(mmu)
        self.register(
            name=self.CMD,
            handler=self._run,
            help_brief=self.HELP_BRIEF,
            help_params=self.HELP_PARAMS,
            help_supplement=self.HELP_SUPPLEMENT,
            category=CATEGORY_GENERAL
        )

    def _run(self, gcmd):
        # Note: BaseCommand wrapper already logs commandline + handles HELP=1.
        mmu = self.mmu

        if self.check_if_disabled(): return
        if self.check_if_loaded(): return
        gate = gcmd.get_int('GATE', -1, minval=0, maxval=mmu.num_gates - 1)
        bypass = gcmd.get_int('BYPASS', -1, minval=0, maxval=1)
        if bypass != -1:
            # Only an integrated bypass is a selector position
            owner = mmu.mmu_machine.unit_with_bypass
            if owner is not None and self.check_if_not_calibrated(CALIBRATED_SELECTOR, mmu_unit=owner): return
        elif self.check_if_not_calibrated(CALIBRATED_SELECTOR, check_gates=[gate] if gate >= 0 else None): return
        mmu.fix_started_state()

        quiet = gcmd.get_int('QUIET', 0, minval=0, maxval=1)
        tool = gcmd.get_int('TOOL', -1, minval=0, maxval=mmu.num_gates - 1)
        if tool == -1 and gate == -1 and bypass == -1:
            raise gcmd.error("Error on 'MMU_SELECT': missing TOOL, GATE or BYPASS")

        try:
            with mmu.wrap_sync_gear_to_extruder():
                if bypass != -1:
                    mmu.select_bypass()

                elif tool != -1:
                    mmu.select_tool(tool)

                else:
                    mmu.select_gate(gate)

                # Ensure correct tool/gate mapping and display visual to user
                mmu.refresh_tool_gate(quiet=quiet)
        except MmuError as ee:
            mmu.handle_mmu_error(ee)
