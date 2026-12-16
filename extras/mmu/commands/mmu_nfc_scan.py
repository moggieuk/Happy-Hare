# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Implements MMU_NFC_SCAN command - read a gate's NFC/RFID spool tag by jogging
# the filament to the gate's reader (homing against the reader-as-endstop).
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


class MmuNfcScanCommand(BaseCommand):

    CMD = "MMU_NFC_SCAN"

    HELP_BRIEF = "Read the NFC/RFID spool tag for a gate by jogging filament to its reader"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "GATE = #(int) Gate to scan (default: current gate)\n"
    )
    HELP_SUPPLEMENT = (
        "Jogs the filament within the unit's 'nfc_gate_jog_scan_window' until the spool's\n"
        "RFID tag reaches the gate's reader, reads it, then re-parks the filament.\n"
        "Examples:\n"
        + f"{CMD}        ...Jog and scan the RFID/NFC tag on the current gate\n"
        + f"{CMD} GATE=2 ...Jog and scan the RFID/NFC tag on gate 2\n"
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
        # BaseCommand wrapper already logs commandline + handles HELP=1.
        mmu = self.mmu

        if self.check_if_disabled(): return
        if self.check_if_printing(): return

        current_gate = mmu.gate_selected
        active_unit = mmu.mmu_unit()

        gate = gcmd.get_int('GATE', current_gate, minval=0, maxval=mmu.num_gates - 1)
        scan_unit = mmu.mmu_unit(gate)

        # Fail fast before announcing/selecting: the gate must actually have a reader
        nfc_manager = scan_unit.nfc_manager
        if nfc_manager is None or not nfc_manager.has_gate_nfc_reader(gate):
            mmu.log_error("Operation not possible: No NFC reader configured for gate %d" % gate)
            return
        if not nfc_manager.is_enabled(gate=gate):
            mmu.log_error("Operation not possible: NFC reader for gate %d is disabled (re-enable with MMU_NFC GATE=%d ENABLE=1)" % (gate, gate))
            return

        # The scan jogs the filament about and homes it back to the gate, so there has to
        # BE filament in the gate. Without this the datum home just runs its full length
        # and fails with a homing error that says nothing about the real cause.
        if mmu.gate_status[gate] == GATE_EMPTY:
            mmu.log_error("Operation not possible: gate %d is empty - preload it first "
                          "(MMU_PRELOAD GATE=%d). If that is wrong, mark it available with "
                          "'MMU_GATE_MAP GATE=%d AVAILABLE=1'" % (gate, gate, gate))
            return

        if self.check_if_not_calibrated(CALIBRATED_ESSENTIAL, check_gates=[gate], mmu_unit=scan_unit): return

        filament_pos = mmu.filament_pos
        is_unloaded = filament_pos == FILAMENT_POS_UNLOADED

        # Crossloading only permits operating on another gate while filament is loaded.
        # Jogging the filament in the gate that owns the active load would disturb the
        # path to the extruder, regardless of whether this MMU can crossload.
        if gate == current_gate and self.check_if_loaded():
            return

        # Selecting a different gate with filament loaded requires a crossload-capable MMU -
        # and, if the gate endstop is a per-unit SHARED resource (mmu_shared_exit, extruder
        # entry, or the encoder), can_crossload alone isn't enough: it says the selector won't
        # jam, not that the shared path is clear. Check both.
        can_continue = (
            is_unloaded
            or scan_unit is not active_unit
            or (active_unit.can_crossload
                and not mmu._shared_gate_path_occupied(scan_unit.p.gate_homing_endstop, gate))
        )
        if not can_continue:
            if self.check_if_loaded(): return
            self.mmu.log_error("Operation not possible: Can't crossload on this mmu type")
            return

        # The scan jogs forward past the gate endstop, toward a selector held at another gate
        if scan_unit.crossload_in_place(gate):
            self.mmu.log_error("Operation not possible: Can't NFC scan another gate while filament is loaded on this mmu type")
            return

        mmu.log_always("Scanning gate %d for NFC tag..." % gate)
        try:
            with mmu.wrap_sync_gear_to_extruder():
                with mmu.wrap_suppress_visual_log():
                    with mmu.wrap_action(ACTION_CHECKING):
                        if gate != current_gate:
                            mmu.select_gate(gate)

                        try:
                            mmu._jog_scan()
                            # Type-B: disable idle gear stepper after the scan
                            mmu.disable_idle_gear_stepper(gate)

                        finally:
                            if mmu.gate_selected != current_gate:
                                # Restore previous gate if necessary or easy
                                if mmu.is_in_print() or active_unit.multigear or filament_pos != FILAMENT_POS_UNLOADED:
                                    mmu.select_gate(current_gate)
                                    # filament_pos is machine-wide: hand back the loaded gate's
                                    mmu.set_filament_pos_state(filament_pos, silent=True)
                                else:
                                    # Lazy gate reselection - side effect of changed tool/gate
                                    mmu.gate_maps.ensure_ttg_match()
                                    mmu.initialize_encoder() # Encoder 0000

        except MmuError as ee:
            mmu.handle_mmu_error(ee.with_message("NFC scan for gate %d failed: %s" % (gate, str(ee))))
