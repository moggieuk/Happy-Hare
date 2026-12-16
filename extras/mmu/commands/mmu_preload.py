# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Implements MMU_PRELOAD command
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


class MmuPreloadCommand(BaseCommand):

    CMD = "MMU_PRELOAD"

    HELP_BRIEF = "Preloads filament at specified or current gate"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "GATE = #(int)\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD}        ...Preload filament into the current gate\n"
        + f"{CMD} GATE=3 ...Preload filament into gate 3\n"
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
        if self.check_if_printing(): return

        current_gate = mmu.gate_selected
        active_unit = mmu.mmu_unit()

        # Special hidden use case for preload buttons where only local gate is known
        lgate = gcmd.get_int('LGATE', None)
        if lgate is not None:
            preload_unit = self.get_unit(gcmd, mode="optional")
            if preload_unit is None:
                raise gcmd.error("UNIT parameter is required with LGATE")
            lgate = gcmd.get_int('LGATE', 0, minval=0, maxval=preload_unit.num_gates - 1)
            gate = preload_unit.logical_gate(lgate) # Convert to global logical gate index

        else:
            gate = gcmd.get_int('GATE', current_gate, minval=0, maxval=mmu.num_gates - 1)
            preload_unit = mmu.mmu_unit(gate)

        if self.check_if_not_calibrated(CALIBRATED_ESSENTIAL, check_gates=[gate], mmu_unit=preload_unit): return

        filament_pos = mmu.filament_pos
        is_unloaded = filament_pos == FILAMENT_POS_UNLOADED

        # Selecting a different gate with filament loaded requires a crossload-capable MMU -
        # and, if the preload endstop is a per-unit SHARED resource (mmu_shared_exit, extruder
        # entry, or the encoder), can_crossload alone isn't enough: it says the selector won't
        # jam, not that the shared path is clear. Check both.
        preload_endstop = preload_unit.p.gate_preload_endstop or preload_unit.p.gate_homing_endstop
        can_continue = (
            is_unloaded
            or preload_unit is not active_unit
            or (active_unit.can_crossload
                and not mmu._shared_gate_path_occupied(preload_endstop, gate))
        )

        if not can_continue:
            # If being loaded is preventing the preload give specific error
            if self.check_if_loaded(): return
            self.mmu.log_error("Operation not possible: Can't crossload on this mmu type")
            return

        # Trying to preload current gate and it's already loaded?
        if gate == current_gate and self.check_if_loaded():
            return

        can_preload = (
            filament_pos == FILAMENT_POS_UNLOADED
            or preload_endstop == SENSOR_GATE_NONE
            or mmu.sensor_manager.has_gate_sensor(SENSOR_EXIT_PREFIX, gate)
            or (preload_endstop == SENSOR_ENCODER and preload_unit.encoder_path_is_private(gate, current_gate))
            or (
                   not is_unloaded
                   and preload_unit is not active_unit
               )
            )

        if not can_preload:
            self.mmu.log_error("Operation not possible: Perhaps no exit sensors or filament still loaded")
            return

        # Grab any pending shared-NFC spool_id NOW so the preload owns it locally - immune
        # to the assignment timeout during the moves below; applied on preload success.
        pending = mmu._grab_pending()
        try:
            with mmu.wrap_sync_gear_to_extruder(), preload_unit.wrap_hold_selector(preload_unit.crossload_in_place(gate)):
                with mmu.wrap_suppress_visual_log():
                    with mmu.wrap_action(ACTION_PRELOAD):
                        if gate != current_gate:
                            mmu.select_gate(gate)

                        try:
                            mmu._preload_gate(pending=pending)
                            # Type-B: disable idle gear stepper after preload
                            mmu.disable_idle_gear_stepper(gate)

                        finally:
                            if mmu.gate_selected != current_gate:
                                # If necessary or easy restore previous gate
                                if mmu.is_in_print() or active_unit.multigear or filament_pos != FILAMENT_POS_UNLOADED:
                                    mmu.select_gate(current_gate)
                                    # filament_pos is machine-wide, not per gate, so preloading
                                    # ANOTHER gate has just overwritten it - the park at the end
                                    # of the preload leaves it FILAMENT_POS_UNLOADED. Handing the
                                    # selector back without also handing back the state it
                                    # describes would tell a resuming print that nothing is
                                    # loaded while this gate's filament is still in the extruder.
                                    # Silent: it is a restoration, not a transition.
                                    mmu.set_filament_pos_state(filament_pos, silent=True)
                                else:
                                    # Lazy gate reselection means we have side effect of changed tool/gate
                                    mmu.gate_maps.ensure_ttg_match()
                                    mmu.initialize_encoder() # Encoder 0000

        except MmuError as ee:
            mmu.handle_mmu_error(ee.with_message("Filament preload for gate %d failed: %s" % (gate, str(ee))))
