# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Implements MMU_STATUS command
#
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
import re

# Happy Hare imports
from ..mmu_constants    import *
from ..mmu_utils        import MmuError
from .mmu_base_command  import *


class MmuStatusCommand(BaseCommand):

    CMD = "MMU_STATUS"

    HELP_BRIEF = "Complete dump of current MMU state and important configuration"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "SHOWCONFIG = [0|1]\n"
        + "DETAIL     = [0|1]\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD}              ...Show current MMU state (gates, tool, filament position)\n"
        + f"{CMD} DETAIL=1     ...Show verbose status including per-gate detail\n"
        + f"{CMD} SHOWCONFIG=1 ...Also display the key configuration values in use\n"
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

        config = gcmd.get_int('SHOWCONFIG', 0, minval=0, maxval=1)
        detail = gcmd.get_int('DETAIL', 0, minval=0, maxval=1)
        on_off = lambda x: "ON" if x else "OFF"

        lines = []

        status_suffix = (
            " (DISABLED)"
            if not mmu.is_enabled
            else " (PAUSED)"
            if mmu.is_mmu_paused()
            else ""
        )
        lines.append(
            f"MMU: Happy Hare v{mmu.mmu_machine.happy_hare_version} "
            f"controlling {mmu.mmu_machine.num_units} units:{status_suffix}"
        )

        for i in range(mmu.mmu_machine.num_units):
            unit = mmu.mmu_machine.get_mmu_unit_by_index(i)

            if unit.mmu_vendor != unit.display_name:
                lines.append(f"\n{UI_SOLID_CIRCLE} {unit.display_name}, a {unit.mmu_vendor} v{unit.mmu_version_string}")
            else:
                lines.append(f"\n{UI_SOLID_CIRCLE} {unit.mmu_vendor} v{unit.mmu_version_string}")

            first, last = unit.gate_bounds()
            active = " ACTIVE" if (mmu.mmu_machine.num_units > 1 and i == self.mmu.unit_selected) else ""
            lines.append(f" (gates {first}-{last}){active}\n")
            lines.append(f"{UI_CASCADE} Connected to extruder: {unit.extruder_name()}\n")
            lines.append(f"{UI_CASCADE} {unit.selector.get_mmu_status_config()}\n")
            if unit.has_encoder():
                if len(unit.encoders) > 1:
                    others = ", ".join(f"{e.name} {e.get_distance():.1f}mm" for e in unit.encoders if e is not unit.encoder)
                    lines.append(f"{UI_CASCADE} Encoder per gate, {unit.encoder.name} reads {unit.encoder.get_distance():.1f}mm ({others})\n")
                else:
                    lines.append(f"{UI_CASCADE} Encoder reads {unit.encoder.get_distance():.1f}mm\n")
            if unit.has_buffer():
                lines.append(f"{UI_CASCADE} Buffer reads {unit.sync_feedback.get_sync_feedback_string(detail=True)}\n")


        # This is all now the currently active unit ---------

        mmu_unit = mmu.mmu_unit()

        lines.append(f"\nPrint state is {mmu.psm.print_state.upper()}")

        lines.append(
            f". Tool {mmu.selected_tool_string()} selected on gate "
            f"{mmu.selected_gate_string()}{mmu.selected_unit_string()}"
        )

        if mmu.saved_toolhead_operation:
            lines.append(". Toolhead position saved")

        lines.append(
            f"\nMMU gear stepper at {mmu.gear_run_current()}% current and is "
            f"{'SYNCED' if mmu.drive().is_synced_to_extruder() else 'NOT SYNCED'} "
            f"to extruder"
        )

        if mmu._standalone_sync:
            lines.append(". Standalone sync mode is ENABLED")

        if mmu_unit.has_buffer() and mmu_unit.sync_feedback.is_enabled():
            lines.append(
                "\nSync feedback indicates filament in bowden is: "
                f"{mmu_unit.sync_feedback.get_sync_feedback_string(detail=True).upper()}"
            )

            if not mmu_unit.sync_feedback.is_active():
                lines.append(" (not currently active)")
        else:
            lines.append("\nSync feedback is disabled/unavailable")

        if mmu.gate_selected >= 0:
            fil_pos_str = FILAMENT_POS_NAME_MAP.get(mmu.filament_pos, "INVALID")
            lines.append(f"\nFilament position believed to be: {fil_pos_str}")

        if config:

            # Temp scalar pulled for _f_calc() use
            self.calibrated_bowden_length = mmu_unit.calibrator.get_bowden_length()
            self.encoder_clog_detection_length = mmu.encoder().get_effective_clog_detection_length(mmu_unit) if mmu.has_encoder() else 0.
            self.toolchange_retract = mmu.toolchange_retract
            self.filament_cut_fragment = mmu_unit.extruder_wrapper.filament_cut_fragment
            self.buffer_range = mmu_unit.buffer.buffer_range if mmu_unit.has_buffer() else 0.
            unit_suffix = f" (UNIT {mmu_unit.unit_index})" if mmu.mmu_machine.num_units > 1 else ""

            lines.append(f"\n\nPRELOAD SEQUENCE{unit_suffix}:")

            # Gate preloading ---------------------------------------------------

            preload = mmu._preload_profile()
            if preload.endstop == SENSOR_GATE_NONE:
                lines.append(
                    "\n- Filament preloads with one fixed forward move of "
                    f"{self._f_calc('gate_preload_homing_max')}; no endstop is used and "
                    "filament presence cannot be verified"
                )
                lines.append("\n- No separate preload parking move is performed")
            else:
                preload_endstop = (
                    "ENCODER motion detection"
                    if preload.endstop == SENSOR_ENCODER
                    else f"{preload.endstop.upper()} sensor"
                )
                attempts = f", with up to {preload.attempts} attempts" if preload.attempts > 1 else ""
                lines.append(
                    "\n- Filament preloads by homing a maximum of "
                    f"{self._f_calc('gate_preload_homing_max')} to {preload_endstop}{attempts}"
                )
                if preload.endstop == SENSOR_ENCODER:
                    lines.append(
                        "\n- Filament reverse-homes until encoder motion clears, then parks by moving "
                        f"{self._f_calc('gate_preload_parking_distance')}"
                    )
                else:
                    lines.append(
                        "\n- Filament is parked by moving "
                        f"{self._f_calc('gate_preload_parking_distance')} from the preload endstop"
                    )

            self._append_preload_rfid_summary(lines, mmu_unit, preload)

            lines.append(f"\n\nLOAD SEQUENCE{unit_suffix}:")

            # Gate loading -------------------------------------------------------

            lines.append(
                "\n- Filament loads into gate from parked position by homing a maximum of "
                f"{self._f_calc('gate_homing_max')} to {mmu._gate_homing_string()}"
            )

            # Bowden loading -----------------------------------------------------

            if mmu_unit.require_bowden_move:
                correction = (
                    " CORRECTED"
                    if mmu_unit.p.bowden_apply_correction
                    else ""
                )

                if self.calibrated_bowden_length > 0:
                    if mmu._must_home_to_extruder():
                        if mmu_unit.p.extruder_homing_endstop == SENSOR_EXTRUDER_ENTRY:
                            move = self._f_calc("calibrated_bowden_length - bowden_load_homing_buffer - toolhead_entry_to_extruder")
                        else:
                            move = self._f_calc("calibrated_bowden_length - bowden_load_homing_buffer")
                        lines.append(f"\n- Bowden is loaded with a fast{correction} {move} move ")

                    elif mmu.sensor_manager.has_sensor(SENSOR_TOOLHEAD):
                        move = self._f_calc("calibrated_bowden_length - bowden_load_homing_buffer")
                        lines.append(f"\n- Bowden is loaded with a fast{correction} {move} move ")

                    else:
                        lines.append(f"\n- Bowden is loaded with a full fast{correction} {self._f_calc('calibrated_bowden_length')} move")

                else:
                    lines.append(
                        "\n- Bowden is not yet calibrated so will perform "
                        f"homing move of up to {self._f_calc('bowden_homing_max')}"
                    )
            else:
                lines.append("\n- No fast bowden move is required")

            # Extruder homing ----------------------------------------------------

            if mmu._must_home_to_extruder():
                if mmu_unit.p.extruder_homing_endstop == SENSOR_EXTRUDER_ENCODER:
                    lines.append(
                        f"\n- Filament finds extruder entrance by homing a maximum of {self._f_calc('bowden_load_homing_buffer + extruder_homing_max')} "
                        f"to extruder using ENCODER COLLISION detection "
                        f"(at {{5}}{mmu_unit.p.extruder_collision_homing_current}%{{6}} current)"
                    )
                elif mmu_unit.p.extruder_homing_endstop == SENSOR_GEAR_TOUCH:
                    lines.append(
                        f"\n- Filament finds extruder entrance by homing homes a maximum of {self._f_calc('bowden_load_homing_buffer + extruder_homing_max')} "
                        f"to extruder using 'touch' (stallguard) detection "
                        f"(at {{5}}{mmu_unit.p.extruder_collision_homing_current}%{{6}} current)"
                    )
                else:
                    lines.append(
                        f"\n- Filament finds extruder entrance by homing a maximum of {self._f_calc('bowden_load_homing_buffer + extruder_homing_max')} "
                        f"to {mmu_unit.p.extruder_homing_endstop.upper()} sensor"
                    )

                # Adjustments to get exactly to extruder entrance
                if mmu_unit.p.extruder_homing_endstop == SENSOR_EXTRUDER_ENTRY:
                    lines.append(f" and then moving {self._f_calc('toolhead_entry_to_extruder')}")
                elif mmu_unit.has_buffer() and mmu_unit.p.extruder_homing_endstop == SENSOR_COMPRESSION:
                    lines.append(f" and then moving -{self._f_calc('buffer_range / 2')} to center sync-feedback buffer")

            elif mmu.sensor_manager.has_sensor(SENSOR_TOOLHEAD):
                lines.append("\n- No extruder homing is necessary because will home to toolhead sensor")

            else:
                lines.append("\n- WARNING: no extruder homing is performed - extruder loading cannot be precise")

            # Extruder loading ---------------------------------------------------

            if mmu.sensor_manager.has_sensor(SENSOR_TOOLHEAD):
                if mmu._must_home_to_extruder():
                    move = self._f_calc('toolhead_homing_max') # Already consumed bowden homing buffer
                else:
                    move = self._f_calc('bowden_load_homing_buffer + toolhead_homing_max')

                lines.append(
                    f"\n- Extruder (synced) loads by homing a maximum of {move} "
                    "to TOOLHEAD sensor before moving the last "
                    f"{self._f_calc('toolhead_sensor_to_nozzle - toolhead_residual_filament - toolhead_ooze_reduction - toolchange_retract - filament_cut_fragment')} "
                    "to the nozzle"
                )

            else:
                lines.append(
                    "\n- Extruder (synced) loads by moving "
                    f"{self._f_calc('toolhead_extruder_to_nozzle - toolhead_residual_filament - toolhead_ooze_reduction - toolchange_retract - filament_cut_fragment')} "
                    "to the nozzle"
                )

            # Purging ------------------------------------------------------------

            if mmu.p.force_purge_standalone:
                if mmu.p.purge_macro:
                    lines.append(
                        "\n- Purging is always managed by Happy Hare using "
                        f"'{mmu.p.purge_macro}' macro with extruder purging current of "
                        f"{{5}}{mmu.p.extruder_purge_current}%{{6}}"
                    )
                else:
                    lines.append("\n- No purging is performed!")
            else:
                if mmu.p.purge_macro:
                    lines.append(
                        "\n- Purging is managed by slicer when printing. "
                        "Otherwise by Happy Hare using "
                        f"'{mmu.p.purge_macro}' macro with extruder purging current of "
                        f"{{5}}{mmu.p.extruder_purge_current}%{{6}} when not printing"
                    )
                else:
                    lines.append("\n- Purging is managed by slicer only when printing")

            # Tightening ---------------------------------------------------------

            has_tension = mmu.sensor_manager.has_sensor(SENSOR_TENSION)
            has_compression = mmu.sensor_manager.has_sensor(SENSOR_COMPRESSION)
            has_proportional = mmu.sensor_manager.has_sensor(SENSOR_PROPORTIONAL)

            if (
                mmu_unit.p.toolhead_post_load_tighten
                and not mmu_unit.p.sync_to_extruder
                and mmu.can_use_encoder()
                and mmu_unit.p.flowguard_encoder_mode
            ):
                lines.append(
                    "\n- Filament in bowden is tightened by "
                    f"{self._f_calc('toolhead_post_load_tighten% * encoder_clog_detection_length')} at reduced gear "
                    "current to prevent false encoder flowguard detection"
                )

            elif (
                mmu_unit.has_buffer()
                and mmu_unit.p.toolhead_post_load_tension_adjust
                and (
                    mmu_unit.p.sync_to_extruder
                    or mmu_unit.p.sync_purge
                )
                and (has_tension or has_compression or has_proportional)
                and mmu_unit.sync_feedback.is_enabled()
            ):
                lines.append(
                    "\n- Filament in bowden will be adjusted a maximum of "
                    f"{(mmu_unit.buffer.buffer_range or mmu_unit.buffer.buffer_maxrange):.1f}mm "
                    "to neutralize tension"
                )

            lines.append(f"\n\nUNLOAD SEQUENCE{unit_suffix}:")

            # Tip forming --------------------------------------------------------

            if mmu.p.force_form_tip_standalone:
                if mmu.p.form_tip_macro:
                    lines.append(
                        "\n- Tip is always formed by Happy Hare using "
                        f"'{mmu.p.form_tip_macro}' macro after initial retract of "
                        f"{self._f_calc('toolchange_retract')} with extruder current of "
                        f"{{5}}{mmu.p.extruder_form_tip_current}%{{6}}"
                    )
                else:
                    lines.append(
                        "\n- Tip is always formed by Happy Hare with its built-in tip forming "
                        f"(no 'form_tip_macro'), retracting {mmu.builtin_tip_retract():.1f}mm"
                    )
            else:
                if mmu.p.form_tip_macro:
                    lines.append(
                        "\n- Tip is formed by slicer when printing. "
                        "Otherwise by Happy Hare using "
                        f"'{mmu.p.form_tip_macro}' macro after initial retract of "
                        f"{self._f_calc('toolchange_retract')} with extruder current of "
                        f"{{5}}{mmu.p.extruder_form_tip_current}%{{6}}"
                    )
                else:
                    lines.append(
                        "\n- Tip is formed by slicer when printing. Otherwise by Happy Hare with its built-in "
                        f"tip forming (no 'form_tip_macro'), retracting {mmu.builtin_tip_retract():.1f}mm"
                    )

            if mmu.p.form_tip_macro:
                lines.append(
                    "\n- A runout that leaves the filament end past the MMU gear uses the built-in tip forming "
                    f"instead (retracting {mmu.builtin_tip_retract():.1f}mm) so that the extruder can push the filament back"
                )
            allowed = mmu_unit.p.endless_spool_runout_sensors
            lines.append(
                "\n- EndlessSpool is attempted after a runout seen by: %s" % (", ".join(allowed) if allowed else "no sensor")
            )

            before_extruder_cut = mmu.cutter_before_extruder()
            if before_extruder_cut:
                cut_vars = mmu.cut_tip_vars()
                blade_pos = self.blade_pos = float(cut_vars['blade_pos']) # Temp scalar for _f_calc() use
                tetn = mmu_unit.toolhead_wrapper.p.toolhead_extruder_to_nozzle
                lines.append(
                    f"\n- Filament is cut BEFORE the extruder, {blade_pos:.1f}mm from the nozzle "
                    f"({blade_pos - tetn:.1f}mm before the extruder gears). The cut fragment is pushed back past "
                    "the gears and purged by the next load"
                )
                error = mmu.cut_pushback_error()
                if error:
                    lines.append(f". {{5}}{error}{{6}}")

            # Extruder unloading -------------------------------------------------

            if before_extruder_cut:
                lines.append(
                    "\n- Filament end is left before the extruder so no extruder unload is needed and the bowden "
                    f"unload is {self._f_calc('blade_pos - toolhead_extruder_to_nozzle')} shorter"
                )
                if mmu.sensor_manager.has_sensor(SENSOR_EXTRUDER_ENTRY):
                    method = "the EXTRUDER sensor"
                elif mmu.can_use_encoder():
                    method = "a short gear-only pull measured by the encoder"
                elif mmu.sensor_manager.has_sensor(SENSOR_TENSION):
                    method = "a short gear-only pull watched by the sync-feedback buffer"
                else:
                    method = None
                lines.append(
                    f". The cut is verified with {method} and a missed cut will pause" if method
                    else ". The cut can't be verified (no extruder sensor, encoder or sync-feedback buffer)"
                )
            elif mmu.sensor_manager.has_sensor(SENSOR_EXTRUDER_ENTRY):
                lines.append(
                    "\n- Extruder (synced) unloads by reverse homing a maximum of "
                    f"{self._f_calc('toolhead_entry_to_extruder + toolhead_extruder_to_nozzle - toolhead_residual_filament - toolhead_ooze_reduction - toolchange_retract + toolhead_unload_safety_margin')} "
                    "to EXTRUDER sensor"
                )
            elif mmu.sensor_manager.has_sensor(SENSOR_TOOLHEAD):
                lines.append(
                    "\n- Extruder (optionally synced) unloads by reverse homing a maximum "
                    f"{self._f_calc('toolhead_sensor_to_nozzle - toolhead_residual_filament - toolhead_ooze_reduction - toolchange_retract + toolhead_unload_safety_margin')} "
                    "to TOOLHEAD sensor"
                )
                lines.append(
                    ", then unloads by moving "
                    f"{self._f_calc('toolhead_extruder_to_nozzle - toolhead_sensor_to_nozzle + toolhead_unload_safety_margin')} "
                    "to exit extruder"
                )
            else:
                lines.append(
                    "\n- Extruder (optionally synced) unloads by moving "
                    f"{self._f_calc('toolhead_extruder_to_nozzle + toolhead_unload_safety_margin')} "
                    "less tip-cutting reported park position to exit extruder"
                )

            unload_test = mmu.p.toolhead_unload_test
            if unload_test != TOOLHEAD_UNLOAD_TEST_DEFAULT and not before_extruder_cut:
                if mmu.sensor_manager.has_sensor(SENSOR_EXTRUDER_ENTRY) or mmu.sensor_manager.has_sensor(SENSOR_TOOLHEAD):
                    method = "the distance to clear the sensor compared with the tip park position"
                elif mmu.sensor_manager.has_sensor(SENSOR_PROPORTIONAL):
                    method = "the sync-feedback buffer"
                elif mmu.has_encoder():
                    method = "the encoder"
                else:
                    method = None
                if method:
                    lines.append(
                        f". Unload is tested using {method} and will "
                        f"{'pause' if unload_test == TOOLHEAD_UNLOAD_TEST_PAUSE else 'warn'} on failure"
                    )
                else:
                    lines.append(". Unload test is enabled but no sensor or encoder is available to perform it")

            # Bowden unloading ---------------------------------------------------

            if mmu_unit.require_bowden_move:
                if self.calibrated_bowden_length > 0:
                    if (
                        mmu.has_encoder()
                        and mmu_unit.p.bowden_pre_unload_test
                        and not mmu.sensor_manager.has_sensor(SENSOR_EXTRUDER_ENTRY)
                    ):
                        lines.append(
                            "\n- Bowden is unloaded with a short "
                            f"{self._f_calc('encoder_move_step_size')} validation move before "
                            f"{self._f_calc('calibrated_bowden_length - bowden_unload_homing_buffer - encoder_move_step_size')} "
                            "fast move"
                        )
                    else:
                        lines.append(
                            "\n- Bowden is unloaded with a fast "
                            f"{self._f_calc('calibrated_bowden_length - bowden_unload_homing_buffer')} move"
                        )
                else:
                    lines.append(
                        "\n- Bowden is not yet calibrated so will perform "
                        f"homing move of up to {self._f_calc('bowden_homing_max')}"
                    )
            else:
                lines.append("\n- No fast bowden move is required")

            # Gate homing --------------------------------------------------------

            using = "using" if mmu_unit.p.gate_homing_endstop == SENSOR_ENCODER else "to"
            lines.append(
                "\n- Filament finds gate by homing a maximum of "
                f"{self._f_calc('bowden_unload_homing_buffer + gate_homing_max')} {using} {mmu._gate_homing_string()} "
            )

            # Gate parking -------------------------------------------------------

            lines.append(
                f"\n- Filament is parked by moving {self._f_calc('gate_parking_distance')} from the gate endstop ({mmu._gate_homing_string()})"
            )

        if not detail:
            lines.append("\n\nFor details on TTG and EndlessSpool groups add 'DETAIL=1'")
            if not config:
                lines.append(", for configuration summary add 'SHOWCONFIG=1'")

        lines.append(f"\n\n{mmu._mmu_visual_to_string()}")
        lines.append(f"\n{mmu.get_filament_position_string()}")

        if detail:
            lines.append(f"\n\n{mmu.gate_maps.ttg_map_to_string()}")
            if mmu.endless_spool_enabled:
                lines.append(f"\n\n{mmu.gate_maps.es_groups_to_string()}")
            lines.append(f"\n\n{mmu.gate_maps.gate_map_to_string()}")

        msg = "".join(lines)

        mmu.log_always(msg, color=True)

        # Always warn if not fully calibrated or needs recovery
        mmu.report_necessary_recovery(use_autotune=False)


    def _append_preload_rfid_summary(self, lines, mmu_unit, preload):
        """Describe the RFID/NFC paths which can contribute to a preload."""
        first, last = mmu_unit.gate_bounds()
        gates = list(range(first, last + 1))
        manager = mmu_unit.nfc_manager

        configured = []
        enabled = []
        if manager is not None:
            configured = [gate for gate in gates if manager.has_gate_nfc_reader(gate)]
            enabled = [gate for gate in configured if manager.is_enabled(gate=gate)]

        if preload.endstop in (SENSOR_GATE_NONE, SENSOR_ENCODER):
            reason = (
                "fixed preload has no endstop"
                if preload.endstop == SENSOR_GATE_NONE
                else "encoder homing cannot be combined with an NFC endstop"
            )
            lines.append(f"\n- RFID/NFC scanning during preload is OFF ({reason})")
        elif enabled:
            gate_text = self._gate_list(enabled)
            neg, pos = preload.jog_scan_window if len(preload.jog_scan_window) == 2 else (0., 0.)
            lines.append(
                f"\n- RFID/NFC scanning during preload is ON for {gate_text}: tags are detected "
                f"during the homing move; after the preload endstop the forward scan range is "
                f"0.0mm to +{max(0., pos):.1f}mm (configured endstop-relative window "
                f"{neg:+.1f}mm to {pos:+.1f}mm)"
            )
            disabled = [gate for gate in configured if gate not in enabled]
            if disabled:
                lines.append(f"; readers on {self._gate_list(disabled)} are disabled")
        elif configured:
            lines.append(
                "\n- RFID/NFC scanning during preload is OFF; per-gate readers are configured "
                f"for {self._gate_list(configured)} but disabled"
            )
        else:
            lines.append("\n- RFID/NFC scanning during preload is OFF; no per-gate readers are configured")

        if manager is not None and manager.has_shared_nfc_reader():
            state = "ON" if manager.is_enabled(shared=True) else "OFF"
            lines.append(
                f"\n- Shared RFID/NFC reader is {state}; it assigns a presented tag before "
                "preload and does not scan during preload motion"
            )


    @staticmethod
    def _gate_list(gates):
        """Compact a sorted gate list into user-facing ranges."""
        ranges = []
        start = previous = gates[0]
        for gate in gates[1:]:
            if gate == previous + 1:
                previous = gate
                continue
            ranges.append((start, previous))
            start = previous = gate
        ranges.append((start, previous))
        values = [str(start) if start == end else f"{start}-{end}" for start, end in ranges]
        return "gate " + values[0] if len(values) == 1 and "-" not in values[0] else "gates " + ", ".join(values)


    def _f_calc(self, formula):
        """
        Display property-based calculation with property names and values
        to make it easier for users to understand the calculation.
        """
        mmu = self.mmu
        mmu_unit = mmu.mmu_unit()
        ns = {}

        def _merge_obj(o):
            for k, v in vars(o).items():
                ns[k] = v
                ns[k.lower()] = v

        # Namespace priority (last wins)
        _merge_obj(self)                        # Local (special variables)
        _merge_obj(mmu_unit.p)                  # Unit parameters
        _merge_obj(mmu_unit.toolhead_wrapper.p) # Unit toolhead parameters
        _merge_obj(mmu.p)                       # Machine parameters

        # Replace percent syntax for evaluation:
        #   foo%  ->  (foo/100.0)
        eval_formula = re.sub(r'([A-Za-z_]\w*)%', r'(\1/100.0)', formula)

        def fmt_num(x):
            return f"{float(x):.1f}"

        def fmt_pct(x):
            x = float(x)
            return f"{int(round(x))}" if abs(x - round(x)) < 1e-9 else f"{x:.1f}"

        # Calculate numeric result
        result = eval(eval_formula, {"__builtins__": {}}, ns)

        is_single_var = re.fullmatch(r'[A-Za-z_]\w*', formula.strip())

        # Annotate variables in the original formula, preserving operators
        token_pat = re.compile(r'\b([A-Za-z_]\w*)(%)?')

        def annotate_token(match):
            name = match.group(1)
            is_percent = match.group(2) == '%'
            val = ns.get(name.lower(), 0.0)

            if is_percent:
                return f"{name}:{fmt_pct(val)}%" if not is_single_var else f"{name}%"

            return f"{name}:{fmt_num(val)}" if not is_single_var else name

        annotated_formula = token_pat.sub(annotate_token, formula)

        return f"{{5}}{result:.1f}mm{{6}} {{1}}({annotated_formula}){{0}}"
