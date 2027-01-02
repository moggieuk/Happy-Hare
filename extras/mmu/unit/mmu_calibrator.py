# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Manager class to handle all aspects of MMU unit calibration and autotuning. In
#       particular manage persistence of bowden lengths and gear rotation distances.
#
# Implements commands:
#   MMU_CALIBRATE_GEAR
#   MMU_CALIBRATE_ENCODER
#   MMU_CALIBRATE_BOWDEN
#   MMU_CALIBRATE_GATE
#   MMU_CALIBRATE_TOOLHEAD
#   MMU_CALIBRATE_PSENSOR
#
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
import logging

# Happy Hare imports
from ..mmu_constants import *
from ..mmu_utils     import MmuError


# Approximate moving average window lengths
AUTOTUNE_ENCODER_WINDOW_LENGTH = 10 # for encoder resolution updates
AUTOTUNE_BOWDEN_WINDOW_LENGTH = 10  # for bowden length updates

class MmuCalibrator:

    def __init__(self, config, mmu_unit, params):
        self.config = config
        self.mmu_unit = mmu_unit                # This physical MMU unit
        self.mmu_machine = mmu_unit.mmu_machine # Entire Logical combined MMU
        self.p = params                         # mmu_unit_parameters
        self.printer = config.get_printer()

        self.calibration_status = 0b0
        self._autotune_changes = {} # (setting, gate) -> original value for print-end summary

        # Klipper event handlers
        self.printer.register_event_handler('klippy:connect', self._handle_connect)
        self.printer.register_event_handler('klippy:ready',   self._handle_ready)


    def _handle_connect(self):
        self.mmu = self.mmu_machine.mmu_controller      # Shared MMU controller class
        self.var_manager = self.mmu_machine.var_manager # Quick access to save variables manager


    def _handle_ready(self):

        mmu = self.mmu
        u = self.mmu_unit

        def ensure_list_size(lst, size, default_value=UNCALIBRATED):
            lst = lst[:size]
            lst.extend([default_value] * (size - len(lst)))
            return lst

        # -------------------------------------------------------------------------------------------------------
        # Load bowden length configuration (calibration set with MMU_CALIBRATE_BOWDEN)
        # -------------------------------------------------------------------------------------------------------

        bowden_lengths = self.var_manager.get(VARS_MMU_BOWDEN_LENGTHS, None, namespace=u.name)
        bowden_home = self.var_manager.get(VARS_MMU_BOWDEN_HOME, None, namespace=u.name)
        if u.require_bowden_move and bowden_lengths is not None \
                and bowden_home is not None and bowden_home not in GATE_ENDSTOPS:
            # Assume unknown references (e.g. legacy mmu_gate) mean the current endstop.
            # Normalize storage before adjustment rereads it.
            mmu.log_warning(
                "Warning: %s = %r is not a valid gate homing endstop (expected one of %s). "
                "Keeping saved bowden lengths and re-stamping the reference to %s"
                % (self.var_manager.namespace(VARS_MMU_BOWDEN_HOME, namespace=u.name),
                   bowden_home, " / ".join(GATE_ENDSTOPS), u.p.gate_homing_endstop)
            )
            self.var_manager.set(VARS_MMU_BOWDEN_HOME, u.p.gate_homing_endstop, namespace=u.name)
        if u.require_bowden_move:
            if bowden_lengths is not None:
                if any(x < UNCALIBRATED for x in bowden_lengths):
                    mmu.log_warning(
                        "Warning: negative bowden lengths for %s coerced to uncalibrated: %s"
                        % (u.unit_label, bowden_lengths)
                    )
                bowden_lengths = [UNCALIBRATED if x < 0 else x for x in bowden_lengths] # Ensure -1 value for uncalibrated
                # Ensure list size
                if len(bowden_lengths) == u.num_gates:
                    mmu.log_debug("Loaded saved bowden lengths for %s: %s" % (u.unit_label, bowden_lengths))
                else:
                    var = self.var_manager.namespace(VARS_MMU_BOWDEN_LENGTHS, namespace=u.name)
                    mmu.log_error("Incorrect number of gates specified in %s. Adjusted length to %d gates" % (var, u.num_gates))
                    bowden_lengths = ensure_list_size(bowden_lengths, u.num_gates)

                # Ensure values are identical (just for optics) if variable_bowden_lengths is False
                if not u.variable_bowden_lengths:
                    bowden_lengths = [bowden_lengths[0]] * u.num_gates

                if not any(x == UNCALIBRATED for x in bowden_lengths):
                    self.mark_calibrated(CALIBRATED_BOWDENS)
            else:
                mmu.log_warning("Warning: Bowden lengths for %s not found in mmu_vars.cfg. Probably not calibrated yet" % u.unit_label)
                bowden_lengths = [UNCALIBRATED] * u.num_gates
        else:
            bowden_lengths = [0] * u.num_gates
            self.mark_calibrated(CALIBRATED_BOWDENS)

        self._bowden_lengths = bowden_lengths

        # Ensure the gate endstop is what was calibrated against. If not adjust
        if self.check_calibrated(CALIBRATED_BOWDENS):
            self.adjust_bowden_lengths_on_homing_change()

        self.var_manager.set(VARS_MMU_BOWDEN_LENGTHS, self._bowden_lengths, namespace=u.name)


        # -------------------------------------------------------------------------------------------------------
        # Load gear rotation distance configuration (calibration set with MMU_CALIBRATE_GEAR/GATE)
        # -------------------------------------------------------------------------------------------------------

        gear_steppers = [d.mmu_gear_stepper for d in u.drives]
        rds = [s.stepper.get_rotation_distance()[0] for s in gear_steppers[:u.num_gates]]
        self._default_rotation_distances = rds

        rotation_distances = self.var_manager.get(VARS_MMU_GEAR_ROTATION_DISTANCES, None, namespace=u.name)
        if rotation_distances is not None:
            rotation_distances = [UNCALIBRATED if x == 0 else x for x in rotation_distances] # Ensure -1 value for uncalibrated
            # Ensure list size
            if len(rotation_distances) == u.num_gates:
                mmu.log_debug("Loaded saved gear rotation distances for %s: %s" % (u.unit_label, rotation_distances))
            else:
                mmu.log_error("Incorrect number of gates specified in %s. Adjusted length" % self.var_manager.namespace(VARS_MMU_GEAR_ROTATION_DISTANCES, namespace=u.name))
                rotation_distances = ensure_list_size(rotation_distances, u.num_gates)

            # Ensure values are identical (just for optics) if variable_rotation_distances is False
            if not u.variable_rotation_distances:
                rotation_distances = [rotation_distances[0]] * u.num_gates

            if rotation_distances[0] != UNCALIBRATED:
                self.mark_calibrated(CALIBRATED_GEAR_0)
            if not any(x == UNCALIBRATED for x in rotation_distances):
                self.mark_calibrated(CALIBRATED_GEAR_RDS)
        else:
            mmu.log_warning("Warning: Gear rotation distances for %s not found in mmu_vars.cfg. Probably not calibrated yet" % u.unit_label)
            rotation_distances = [UNCALIBRATED] * u.num_gates

        self.var_manager.set(VARS_MMU_GEAR_ROTATION_DISTANCES, rotation_distances, namespace=u.name)
        self.rotation_distances = rotation_distances

        self.var_manager.write() # Save any updates immediately


    def mark_calibrated(self, step):
        self.calibration_status |= step


    def mark_not_calibrated(self, step):
        self.calibration_status &= ~step


    def check_calibrated(self, step):
        return (self.calibration_status & step) == step


    # -----------------------------------------------------------------------------------------------------------
    # Bowden length manipulation
    #
    # Notes:
    #  - The bowden length is the distance between the current choice of endstops.
    #    If those endstops change the bowden length must be adjusted
    #  - A calibrated bowden length must also be updated if the rotation_distance for
    #    that gate is updated
    #  - Testing has shown that the encoder based clog detection length is generally
    #    proportional to the bowden length
    # -----------------------------------------------------------------------------------------------------------

    def get_bowden_length(self, gate=None):
        """
        Returns the currently calibrated bowden length or the default for gate 0 if not calibrated
        Note: gate is not the logical gate so important to convert to local per-unit lgate but report gate in messages
        """
        if gate is None:
            gate = self.mmu.gate_selected
        # Another unit's gate has no entry here, so fall back to this unit's reference gate
        ref_gate = 0
        if self.mmu_unit.owns_gate(gate) and self.mmu_unit.variable_bowden_lengths:
            ref_gate = self.mmu_unit.local_gate(gate)
        return self._bowden_lengths[ref_gate]


    def update_bowden_length(self, length, gate=None, console_msg=False, reason="saved"):
        """
        Update bowden calibration for current gate and clog_detection if not yet calibrated
        Note: gate is not the logical gate so important to convert to local per-unit lgate but report gate in messages
        """
        if gate is None:
            gate = self.mmu.gate_selected
        mmu = self.mmu
        mmu_unit = self.mmu_unit
        if not mmu_unit.owns_gate(gate):
            mmu.log_debug("Cannot save bowden length for gate: %s" % mmu.selected_gate_string(gate))
            return
        lgate = mmu_unit.local_gate(gate)

        all_gates = not mmu_unit.variable_bowden_lengths

        mingate, maxgate = mmu_unit.gate_bounds()
        target = f"gates {mingate}-{maxgate}" if all_gates else f"gate {gate}"

        if length == UNCALIBRATED: # Reset
            if all_gates:
                self._bowden_lengths = [UNCALIBRATED] * mmu_unit.num_gates
            else:
                self._bowden_lengths[lgate] = UNCALIBRATED

            msg = f"Calibrated bowden length has been reset for {target}"

        else:
            length = round(length, 1)
            if all_gates:
                self._bowden_lengths = [length] * mmu_unit.num_gates
            else:
                self._bowden_lengths[lgate] = length

            msg = f"Calibrated bowden length ({length:.1f}mm) has been {reason} for {target}"

        if console_msg:
            mmu.log_always(msg)
        else:
            mmu.log_debug(msg)

        # Update calibration status
        if not any(x == UNCALIBRATED for x in self._bowden_lengths):
            self.mark_calibrated(CALIBRATED_BOWDENS)
        else:
            self.mark_not_calibrated(CALIBRATED_BOWDENS)

        # Persist
        self.var_manager.set(VARS_MMU_BOWDEN_LENGTHS, self._bowden_lengths, namespace=mmu_unit.name)
        if length != UNCALIBRATED:
            self.var_manager.set(VARS_MMU_BOWDEN_HOME, mmu_unit.p.gate_homing_endstop, namespace=mmu_unit.name)
        self.var_manager.write()


    def adjust_bowden_lengths_on_homing_change(self):
        """
        Adjust all bowden lengths if endstop is changed (e.g. from MMU_TEST_CONFIG or config change and reboot)
        Notes: - Calibrated bowden length is defined as distance from gate homing endstop to the extruder gear and
                 therefore isn't dependent on any extruder homing point
               - Parameter 'gate_homing_endstop' must be updated prior to call
        """
        mmu = self.mmu
        mmu_unit = self.mmu_unit

        current_home = self.var_manager.get(VARS_MMU_BOWDEN_HOME, None, namespace=mmu_unit.name)
        new_home = mmu_unit.p.gate_homing_endstop
        if current_home is None:
            # Without a baseline, assume the current endstop and preserve the lengths.
            mmu.log_debug("Recording bowden lengths reference endstop for %s: %s" % (mmu_unit.unit_label, new_home))
            self.var_manager.set(VARS_MMU_BOWDEN_HOME, new_home, namespace=mmu_unit.name)
            self.var_manager.write()
            return
        if new_home == current_home: return

        if new_home == SENSOR_ENCODER: # From gate endstop to encoder
            adjustment = -mmu_unit.p.gate_endstop_to_encoder
        else:                          # From encoder to gate_endstop
            adjustment = mmu_unit.p.gate_endstop_to_encoder

        # Update any calibrated value
        self._bowden_lengths = [length + adjustment if length != UNCALIBRATED else length for length in self._bowden_lengths]
        mmu.log_debug(
            f"Adjusted bowden lengths by {adjustment:.1f}mm: {self._bowden_lengths} "
            f"because of gate_homing_endstop change"
        )

        # Persist
        self.var_manager.set(VARS_MMU_BOWDEN_LENGTHS, self._bowden_lengths, namespace=mmu_unit.name)
        self.var_manager.set(VARS_MMU_BOWDEN_HOME, mmu_unit.p.gate_homing_endstop, namespace=mmu_unit.name)
        self.var_manager.write()


    def is_bowden_length_calibrated(self, gate=None):
        """
        Return True if bowden_length is calibrated for gate (or current gate)
        """
        if gate is None:
            gate = self.mmu.gate_selected
        if not self.mmu_unit.owns_gate(gate):
            return True
        return self._bowden_lengths[self.mmu_unit.local_gate(gate)] >= 0


    # -----------------------------------------------------------------------------------------------------------
    # Encoder based runout/clog/tangle length manipulation
    # -----------------------------------------------------------------------------------------------------------

    def get_clog_detection_length(self):
        if not self.mmu_unit.has_encoder(): return 0.
        return self.var_manager.get(VARS_MMU_ENCODER_CLOG_LENGTH, None, namespace=self.mmu_unit.encoder.name)


    def calc_clog_detection_length(self, bowden_length):
        cal_min = round(bowden_length * 0.02, 1) # 2% of bowden length seems to be good starting point
        return max(cal_min, 8.)                        # Never less than 8mm


    def update_clog_detection_length(self, cdl, push=False):
        """
        Persist the calibrated encoder clog detection length
        push=True flushes to disk immediately. The encoder picks the new value up itself on the
        next enable_flowguard() which pulls with get_clog_detection_length() when in auto mode
        """
        if not self.mmu_unit.has_encoder(): return
        if not cdl: return

        self.var_manager.set(VARS_MMU_ENCODER_CLOG_LENGTH, cdl, namespace=self.mmu_unit.encoder.name, write=push)


    # -----------------------------------------------------------------------------------------------------------
    # Gear stepper rotation distance manipulation
    # Notes:
    #  - If the rotation distance is changed for gate with calibrated bowden length then adjust bowden length
    # -----------------------------------------------------------------------------------------------------------

    def get_gear_rd(self, gate=None):
        """
        Return current calibrated gear rotation_distance or sensible default if not yet calibrated
        Note: gate is not the logical gate so important to convert to local per-unit lgate but report gate in messages
        """
        if gate is None:
            gate = self.mmu.gate_selected
        owned = self.mmu_unit.owns_gate(gate)
        idx = self.mmu_unit.local_gate(gate) if owned else 0
        rd = self.rotation_distances[idx] if owned else self._default_rotation_distances[0]

        if rd <= 0:
            rd = self._default_rotation_distances[idx]
            self.mmu.log_debug("Gate %d not calibrated, falling back to default rotation_distance: %.4f" % (gate, rd))

        return rd

    def get_default_gear_rd(self, gate=None):
        """
        Return the default gear rotation_distance for gate (from initial h/w config)
        Note: gate is not the logical gate so important to convert to local per-unit lgate but report gate in messages
        """
        if gate is None:
            gate = self.mmu.gate_selected
        lgate = self.mmu_unit.local_gate(gate) if self.mmu_unit.owns_gate(gate) else 0
        return self._default_rotation_distances[lgate]


    def restore_gear_rd(self, gate=None):
        """
        Restore the gear stepper rotation distance to the last calibrated value
        Note: gate is not the logical gate so important to convert to local per-unit lgate but report gate in messages
        """
        if gate is None:
            gate = self.mmu.gate_selected
        if not self.mmu_unit.owns_gate(gate):
            return
        rd = self.get_gear_rd(gate)
        mcu_stepper = self.mmu_unit.drive_obj(gate).mmu_gear_stepper.stepper
        if (
            rd > 0 and
            rd != mcu_stepper.get_rotation_distance()[0]
        ):
            self.mmu.log_debug("Restoring stepper to default rotation distance for gate %d: %.4f" % (gate, rd))
            mcu_stepper.set_rotation_distance(rd)


    def apply_gear_rd(self, rd, gate=None):
        """
        Apply rd to the gear stepper rotation distance without saving
        Note: gate is not the logical gate so important to convert to local per-unit lgate but report gate in messages
        """
        if gate is None:
            gate = self.mmu.gate_selected
        if rd and self.mmu_unit.owns_gate(gate):
            self.mmu.log_trace("Set stepper for gate %d gear motor rotation distance: %.4f" % (gate, rd))
            mcu_stepper = self.mmu_unit.drive_obj(gate).mmu_gear_stepper.stepper
            mcu_stepper.set_rotation_distance(rd)


    def update_gear_rd(self, rd, gate=None, console_msg=False):
        """
        Save rotation_distance for gate (and associated gates) adjusting any calibrated bowden length
        Note: gate is not the logical gate so important to convert to local per-unit lgate but report gate in messages
        """
        mmu = self.mmu
        mmu_unit = self.mmu_unit

        if gate is None:
            gate = mmu.gate_selected
        if not mmu_unit.owns_gate(gate):
            mmu.log_debug("Cannot save gear rotation_distance for gate: %s" % mmu.selected_gate_string(gate))
            return
        lgate = mmu_unit.local_gate(gate)

        all_gates = not mmu_unit.variable_rotation_distances

        mingate, maxgate = mmu_unit.gate_bounds()
        target = f"gates {mingate}-{maxgate}" if all_gates else f"gate {gate}"

        if rd == UNCALIBRATED: # Reset
            if all_gates:
                self.rotation_distances = [UNCALIBRATED] * mmu_unit.num_gates
            else:
                self.rotation_distances[lgate] = UNCALIBRATED

            msg = f"Gear rotation distance calibration has been reset for {target}"

        else:
            prev_rd = self.get_gear_rd(gate)
            rd = round(rd, 4)

            if all_gates:
                self.rotation_distances = [rd] * mmu_unit.num_gates
                updated_gates = mmu_unit.gate_range()
            else:
                self.rotation_distances[lgate] = rd
                updated_gates = [gate]

            msg = f"Calibrated rotation distance ({rd:.4f}) has been saved for {target}"

        if console_msg:
            mmu.log_always(msg)
        else:
            mmu.log_debug(msg)

        if rd != UNCALIBRATED:
            # Now adjust effected calibrated bowden lengths. The length is in gear mm so keeping the same
            # step count at the new rd scales it by rd/prev_rd. A bowden length shared across gates with
            # per-gate rd's can't be attributed to one gate's rd, so leave it alone.
            update_bowdens = updated_gates if mmu_unit.variable_bowden_lengths else [gate]
            if not mmu_unit.variable_bowden_lengths and mmu_unit.variable_rotation_distances:
                update_bowdens = []
            for g in update_bowdens:
                prev_bowden = self.get_bowden_length(g)
                if prev_bowden != UNCALIBRATED:
                    new_bl = prev_bowden * (rd / prev_rd)
                    self.update_bowden_length(new_bl, g, console_msg=console_msg, reason="updated")

        # Update calibration status
        if self.rotation_distances[0] != UNCALIBRATED:
            self.mark_calibrated(CALIBRATED_GEAR_0)
        else:
            self.mark_not_calibrated(CALIBRATED_GEAR_0)

        if not any(x == UNCALIBRATED for x in self.rotation_distances):
            self.mark_calibrated(CALIBRATED_GEAR_RDS)
        else:
            self.mark_not_calibrated(CALIBRATED_GEAR_RDS)

        # Persist
        self.var_manager.set(VARS_MMU_GEAR_ROTATION_DISTANCES, self.rotation_distances, namespace=mmu_unit.name, write=True)


    def is_gear_rd_calibrated(self, gate=None):
        """
        Return True if gear_rd is calibrated for gate (or current gate)
        """
        if gate is None:
            gate = self.mmu.gate_selected
        if not self.mmu_unit.owns_gate(gate):
            return True
        return self.rotation_distances[self.mmu_unit.local_gate(gate)] >= 0


    # -----------------------------------------------------------------------------------------------------------
    # Autotuning from telemetry data events
    # -----------------------------------------------------------------------------------------------------------

    def note_encoder_telemetry(self, gate, ratio):
        """
        Called to notify of encoder accuracy telemetry. If enabled uses an exponential
        moving average (EMA) filter to smooth adjustment of encoder resolution
        """
        if not self.mmu_unit.has_encoder(): return
        encoder = self.mmu_unit.encoder_for(gate)

        current_resolution = encoder.get_resolution()
        sampled_resolution = current_resolution * ratio

        msg = (
            f"Current encoder resolution: "
            f"{current_resolution:.4f}, New sample: {sampled_resolution:.4f} "
            f"(ratio: {ratio:.4f})"
        )

        if self.mmu_unit.p.autotune_encoder:
            initial_resolution = encoder.encoder_resolution

            if not self.is_gear_rd_calibrated(gate):
                self.mmu.log_info(f"Autotune: {msg}.\nIgnored because rotation distance not yet calibrated for gate")
                return

            if abs(sampled_resolution - initial_resolution) > 0.2 * initial_resolution:
                self.mmu.log_info(f"Autotune: {msg}.\nIgnored because not within 20% of h/w configured initial resolution and therefore likely erroneous")
                return

            new_resolution = self._ema_update(current_resolution, sampled_resolution, AUTOTUNE_ENCODER_WINDOW_LENGTH)
            self.mmu.log_info(f"Autotune: {msg} -> Updated: {new_resolution:.4f}")
            self._note_autotune_change('encoder', encoder.name, current_resolution)
            encoder.set_resolution(new_resolution)

        else:
            pass # Currently this option is hidden from user so we hide evidence of it
            #self.mmu.log_info(f"Autotune (disabled): {msg}. Ignored")


    def note_rd_telemetry(self, gate, new_rd):
        """
        Called to notify of rotation distance telemetry. If enabled uses an exponential
        moving average (EMA) filter to smooth adjustment of gear rotation distance
        """
        current_rd = self.get_gear_rd(gate)

        msg = (
            f"Current rotation_distance for gate {gate}: "
            f"{current_rd:.4f}mm, Revised: {new_rd:.4f}mm "
            f"({(new_rd - current_rd) / current_rd * 100.:+.2f}%)"
        )

        if self.mmu_unit.p.autotune_rotation_distance:
            self.mmu.log_info(f"Autotune: {msg} -> Updated")
            self._note_autotune_change('rd', gate, current_rd)
            gates = [gate] if self.mmu_unit.variable_rotation_distances else self.mmu_unit.gate_range()
            for g in gates:
                bowden = self.get_bowden_length(g)
                if bowden != UNCALIBRATED:
                    self._note_autotune_change('bowden', g, bowden)
            self.update_gear_rd(new_rd, gate=gate)

        else:
            self.mmu.log_info(f"Autotune (disabled): {msg}. Ignored")


    def note_load_telemetry(self, gate, bowden_length, bowden_travel, encoder_move_ratio):
        """
        Called after full load sequence to notify of possible bowden length and encoder
        calibration mismatch
        """
        if bowden_length > 0:
            self._autotune_bowden_length(gate, DIRECTION_LOAD, bowden_length, bowden_travel)
        if encoder_move_ratio is not None:
            self.note_encoder_telemetry(gate, encoder_move_ratio)


    def note_unload_telemetry(self, gate, bowden_length, bowden_travel, encoder_move_ratio):
        """
        Called after full unload sequence to notify of possible bowden length and encoder
        calibration mismatch
        """
        if bowden_length > 0:
            self._autotune_bowden_length(gate, DIRECTION_UNLOAD, bowden_length, bowden_travel)
        if encoder_move_ratio is not None:
            self.note_encoder_telemetry(gate, encoder_move_ratio)


    def _autotune_bowden_length(self, gate, direction, bowden_length, bowden_travel):
        """
        Use data from load or unload operation to auto-calibrate / auto-tune

        If the actual bowden travel is:
           > expected bowden length then we should consider shortening the calibrated length
           < expected bowden length then we should consider increasing the calibrated length

        Args:
          direction - direction of travel (load/unload)
          bowden_length      - current calibrated/expected length of bowden for gate
          bowden_travel      - actual filament movement including all homing moves
        """
        dir_str = "Loaded" if direction == DIRECTION_LOAD else "Unloaded"
        bowden_move_delta = bowden_travel - bowden_length

        msg = (
            f"Current bowden length for gate {gate}: "
            f"{bowden_length:.1f}mm, {dir_str}: {bowden_travel:.1f}mm "
            f"(delta: {bowden_move_delta:+.1f}mm)"
        )

        if self.mmu_unit.p.autotune_bowden_length:

            if not self.is_gear_rd_calibrated(gate):
                self.mmu.log_info(f"Autotune: {msg}.\nIgnored because rotation distance not yet calibrated for gate")
                return

            if bowden_length <= 0:
                self.mmu.log_debug(f"Autotune: {msg}.\nSkipped - no meaningful bowden length to autotune for this gate")
                return

            if abs(bowden_travel - bowden_length) > 0.2 * bowden_length:
                self.mmu.log_info(f"Autotune: {msg}.\nIgnored because not within 20% of previous value and therefore likely erroneous")
                return

            new_bowden_length = self._ema_update(bowden_length, bowden_travel, AUTOTUNE_BOWDEN_WINDOW_LENGTH)
            self.mmu.log_info(f"Autotune: {msg} -> Updated: {new_bowden_length:.1f}mm")
            self._note_autotune_change('bowden', gate, self.get_bowden_length(gate))
            self.update_bowden_length(new_bowden_length, gate=gate, console_msg=False, reason="saved")

        else:
            self.mmu.log_info(f"Autotune (disabled): {msg}. Ignored")


    def _note_autotune_change(self, setting, gate, before):
        """Remember the original value per gate, or per physical encoder name."""
        shared = (setting == 'rd' and not self.mmu_unit.variable_rotation_distances
                  or setting == 'bowden' and not self.mmu_unit.variable_bowden_lengths)
        gates = self.mmu_unit.gate_range() if shared else [gate]
        for g in gates:
            self._autotune_changes.setdefault((setting, g), before)

    def reset_autotune_changes(self):
        self._autotune_changes = {}

    def get_autotune_summary(self):
        """
        Returns list of compact "before -> after" lines, one per gate (plus encoder), for
        autotuned settings that actually changed. Consecutive gates with identical changes
        (e.g. shared rotation_distance) are collapsed into a single "Gates a-b" line
        """
        fmt = {
            'rd':      lambda b, a: "rotation_distance %.4f -> %.4f (%+.2f%%)" % (b, a, (a - b) / b * 100.),
            'bowden':  lambda b, a: "bowden_length %.1f -> %.1fmm" % (b, a),
            'encoder': lambda b, a: "resolution %.4f -> %.4f" % (b, a),
        }
        precision = {'rd': 4, 'bowden': 1, 'encoder': 4}
        encoders = {e.name: e for e in self.mmu_unit.encoders}
        current = {
            'rd': self.get_gear_rd,
            'bowden': self.get_bowden_length,
            'encoder': lambda name: encoders[name].get_resolution(),
        }

        by_gate = {}
        encoder_lines = []
        for (setting, gate), before in sorted(self._autotune_changes.items(), key=lambda kv: list(fmt).index(kv[0][0])):
            after = current[setting](gate)
            if round(before, precision[setting]) == round(after, precision[setting]):
                continue
            if setting == 'encoder':
                # Keep one original value per wheel, even when several gates share it.
                # Preserve the existing unit label for a single shared encoder.
                label = self.mmu_unit.unit_label if len(encoders) == 1 else gate
                encoder_lines.append("%s encoder: %s" % (label, fmt[setting](before, after)))
            else:
                by_gate.setdefault(gate, []).append(fmt[setting](before, after))

        # Runs of consecutive gates sharing the same text: [first, last, text]
        runs = []
        for gate in sorted(g for g in by_gate if g is not None):
            text = ", ".join(by_gate[gate])
            if runs and runs[-1][1] == gate - 1 and runs[-1][2] == text:
                runs[-1][1] = gate
            else:
                runs.append([gate, gate, text])

        lines = []
        for first, last, text in runs:
            if first == last:
                lines.append("Gate %d: %s" % (first, text))
            else:
                lines.append("Gates %d-%d: %s" % (first, last, text))
        lines.extend(encoder_lines)
        return lines


    def _ema_update(self, old_avg, new_val, window_length):
        """
        Compute one step of an Exponential Moving Average (EMA).

        Parameters:
            old_avg (float): previous EMA value
            new_val (float): new incoming sample
            window_length (int): desired equivalent window size (like SMA length)

        Returns:
            float: updated EMA value
        """
        if window_length <= 0:
            raise ValueError("window_length must be > 0")

        alpha = 2.0 / (window_length + 1.0)
        return (1 - alpha) * old_avg + alpha * new_val


    # -----------------------------------------------------------------------------------------------------------
    # Used by mmu controller, commands and various other unit components to validate and report on calibration
    # -----------------------------------------------------------------------------------------------------------

    def check_if_not_calibrated(self, required, silent=False, check_gates=None, use_autotune=True):
        """
        Validate calibration state for MMU unit and optionally report missing steps.

        This method checks whether the specified calibration categories (`required`)
        have been completed for the MMU unit. check_gates allows for a subset of gates
        to be considered.  If calibration is incomplete calibration, it builds a message
        describing the missing steps and logs it unless suppressed.

        Behavior:
        - Individual calibration categories may be:
            - Ignored entirely if a corresponding `skip_*` flag is set (and `use_autotune` is True)
            - Reported as "optional" if handled automatically via autocal/autotune
            - Reported as "required" otherwise
        - Messages are grouped per unit and separated into "Required" and "Optional"
          sections.

        Args:
            required (int):
                Bitmask of calibration categories to check (e.g. CALIBRATED_SELECTOR,
                CALIBRATED_GEAR_0, CALIBRATED_ENCODER, etc).

            silent (bool | None, optional):
                Controls logging behavior:
                - False (default): log as an error
                - True: do not log anything
                - None: log as non-error informational output (used during boot/status)

            check_gates (list[int] | None, optional):
                Subset of gates to validate. If None, all gates are checked.

            use_autotune (bool, optional):
                If True (default), allows skip/autocal/autotune settings to influence
                behavior:
                    - `skip_*` flags suppress checks entirely
                    - autocal/autotune-enabled items are reported as optional
                If False, all required calibration items are treated as required.

        Returns:
            bool:
                True if any required calibration is missing (i.e. not fully calibrated),
                False if all checked units satisfy the required calibration.
        """
        mmu = self.mmu
        u = self.mmu_unit
        sufficiently_calibrated = True

        if check_gates is None:
            check_gates = u.gate_range()

        rmsg = omsg = ""

        # Helper methods
        def should_check(bit, skip=False, allow_tune=False):
            return (
                (required & bit) and
                not u.calibrator.check_calibrated(bit) and
                not skip and
                not (allow_tune and use_autotune)
            )

        def add_msg(info, optional):
            nonlocal rmsg, omsg
            if optional:
                omsg += info
            else:
                rmsg += info

        # Selector ---------------------------------------------------

        if should_check(CALIBRATED_SELECTOR):
            unit_check_gates = [g for g in check_gates if u.manages_gate(g)]
            uncalibrated = u.selector.get_uncalibrated_gates(unit_check_gates)
            if uncalibrated:
                info = "\n- Use MMU_CALIBRATE_SELECTOR to calibrate selector for gates: %s" % ",".join(map(str, uncalibrated))
                add_msg(info, u.p.autocal_selector)

        # Rotation distance of first gate of unit --------------------

        if should_check(CALIBRATED_GEAR_0, u.p.skip_cal_rotation_distance, u.p.autotune_rotation_distance):
            uncalibrated = not u.calibrator.is_gear_rd_calibrated(u.first_gate)
            if uncalibrated:
                info = "\n- Use MMU_CALIBRATE_GEAR (on first gate)"
                info += " to calibrate gear rotation_distance for first gate of unit"
                add_msg(info, u.p.skip_cal_rotation_distance)

        # Encoder ----------------------------------------------------

        if u.has_encoder() and should_check(CALIBRATED_ENCODER, u.p.skip_cal_encoder, u.p.autotune_encoder):
            if len(u.encoders) > 1:
                missing = [g for g in u.gate_range() if not u.encoder_for(g).calibrated]
                info = ("\n- Use MMU_CALIBRATE_ENCODER with each of these gates selected "
                        "(one encoder per gate): %s" % ",".join(map(str, missing)))
            else:
                info = "\n- Use MMU_CALIBRATE_ENCODER (with first gate of unit selected)"
            add_msg(info, u.p.skip_cal_encoder)

        # Rotation distances of gates other than first gate ----------

        require_gear_0 = bool(required & CALIBRATED_GEAR_0)
        if (
            u.variable_rotation_distances and
            should_check(CALIBRATED_GEAR_RDS, u.p.skip_cal_rotation_distance, u.p.autotune_rotation_distance)
        ):
            uncalibrated = [
                g
                for g in range(u.first_gate, u.first_gate + u.num_gates)
                if (
                    not u.calibrator.is_gear_rd_calibrated(g) and
                    g in check_gates and
                    not (g == u.first_gate and require_gear_0)
                )
            ]
            if uncalibrated:
                if u.encoder:
                    info = "\n- Use MMU_CALIBRATE_GEAR (with appropriate gate selected) or MMU_CALIBRATE_GATE GATE=xx"
                    info += " to calibrate gear rotation_distance on gate: %s" % ",".join(map(str, uncalibrated))
                else:
                    info = "\n- Use MMU_CALIBRATE_GEAR (with appropriate gate selected)"
                    info += " to calibrate gear rotation_distance on gate: %s" % ",".join(map(str, uncalibrated))
                add_msg(info, u.p.autotune_rotation_distance)

        # Bowden length ----------------------------------------------

        if should_check(CALIBRATED_BOWDENS, False, u.p.autotune_bowden_length):
            if u.variable_bowden_lengths:
                uncalibrated = [
                    g
                    for g in range(u.first_gate, u.first_gate + u.num_gates)
                    if not u.calibrator.is_bowden_length_calibrated(g) and g in check_gates
                ]
                if uncalibrated:
                    info = "\n- Use MMU_CALIBRATE_BOWDEN (with appropriate gate selected)"
                    info += " to calibrate bowden length gates: %s" % ",".join(map(str, uncalibrated))
                    add_msg(info, u.p.autocal_bowden_length)
            else:
                uncalibrated = not u.calibrator.is_bowden_length_calibrated(u.first_gate)
                if uncalibrated:
                    info = "\n- Use MMU_CALIBRATE_BOWDEN (with first gate of unit selected) to calibrate bowden length"
                    add_msg(info, u.p.autocal_bowden_length)

        # Report -----------------------------------------------------

        if rmsg or omsg:
            msg = "Warning: Calibration steps are not complete for MMU %s:" % u.unit_label
            if rmsg:
                msg += "\nRequired:%s" % rmsg
                sufficiently_calibrated = False
            if omsg:
                msg += "\nOptional (handled by autocal/autotune):%s" % omsg
            if not silent:
                if silent is None: # Bootup/status use case to avoid looking like error
                    mmu.log_warning(msg)
                else:
                    if rmsg:
                        mmu.log_error(msg)
                    else:
                        mmu.log_warning(msg)

        return not sufficiently_calibrated
