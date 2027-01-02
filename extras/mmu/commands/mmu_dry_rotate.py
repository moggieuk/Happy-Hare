# -*- coding: utf-8 -*-
# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Internal command that moves loaded gates for spool rotation while drying (MMU_HEATER ROTATE=2)
#
# Implements command:
#   __MMU_DRY_ROTATE
#
# The environment manager queues this from its timer so the filament moves run as a command, never
# in the middle of another one.
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#

# Happy Hare imports
from ..mmu_constants                import *
from ..unit.mmu_environment_manager import DRY_ROTATE_GCODE
from .mmu_base_command              import *


class MmuDryRotateCommand(BaseCommand):

    CMD = DRY_ROTATE_GCODE

    HELP_BRIEF = "Internal drying handler that rotates loaded spools"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "UNIT   = #(int)|_name_\n"
        + "CYCLE  = #(int) Drying cycle that queued this command\n"
        + "FINISH = [0|1] Unload the gate being rotated and restore the gate selection\n"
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
            category=CATEGORY_INTERNAL,
            per_unit=True,
        )

    def _run(self, gcmd, mmu_unit):
        # BaseCommand wrapper already logs commandline + handles HELP=1.
        mmu = self.mmu
        em = mmu_unit.environment_manager
        # Check after taking the G-code mutex, before touching the new cycle's queue or gear.
        if gcmd.get_int('CYCLE') != em.rotation_cycle:
            return
        finish = bool(gcmd.get_int('FINISH', 0, minval=0, maxval=1))
        action = em.finish_loaded_rotation if finish else em.run_loaded_rotation

        if not mmu.is_enabled:
            # Nothing moves: a finish only reports a gate left in the bowden, a step just clears its queued flag
            action()
            return

        # As for other load/unload commands: restore gear sync and grip state after the moves
        with mmu.wrap_sync_gear_to_extruder():
            action()
