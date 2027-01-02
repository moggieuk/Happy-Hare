# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Implements MMU_TEST_CONFIG command
#
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#

import logging
from typing                import Sequence

# Happy Hare imports
from ..mmu_constants       import *
from ..mmu_utils           import MmuError
from ..mmu_base_parameters import TunableParametersBase, ParamSpec, _REQUIRED
from .mmu_base_command     import *


# -----------------------------------------------------------------------------------------------------------
# Parameters for special calibrated values (these are persisted in mmu_vars.cfg
# This allows exposing them like other tuneable parameters
# -----------------------------------------------------------------------------------------------------------

class MmuCalibrationParameters(TunableParametersBase):

    def _calibrated_bowden_length(self):
        return self._mmu.mmu_unit().calibrator.get_bowden_length()

    def _on_calibrated_bowden_length(self, old, new):
        if new != old:
            self._mmu.mmu_unit().calibrator.update_bowden_length(new)

    def _calibrated_rotation_distance(self):
        return self._mmu.mmu_unit().calibrator.get_gear_rd()

    def _on_calibrated_rotation_distance(self, old, new):
        if new != old:
            self._mmu.mmu_unit().calibrator.update_gear_rd(new)

    def _calibrated_encoder_clog_length(self):
        return self._mmu.mmu_unit().calibrator.get_clog_detection_length() # None if not calibrated yet

    def _on_calibrated_encoder_clog_length(self, old, new):
        if new != old:
            self._mmu.mmu_unit().calibrator.update_clog_detection_length(new, push=True)

    _SPECS: Sequence[ParamSpec] = (
        ParamSpec('calibrated_bowden_length',       'float', _calibrated_bowden_length,       section="CALIBRATION", limits=dict(minval=0.0), on_change=_on_calibrated_bowden_length),
        ParamSpec('calibrated_rotation_distance',   'float', _calibrated_rotation_distance,   section="CALIBRATION", limits=dict(minval=0.0), on_change=_on_calibrated_rotation_distance),
        ParamSpec('calibrated_encoder_clog_length', 'float', _calibrated_encoder_clog_length, section="CALIBRATION", limits=dict(minval=0.0), on_change=_on_calibrated_encoder_clog_length),
    )

    def __init__(self, mmu):
        self._mmu = mmu
        super().__init__(None)


    def _load_from_config(self):
        self._not_in_configfile.clear()

        for spec in self._SPECS:
            default = self._resolve_default(spec)

            if default is _REQUIRED:
                raise ValueError(f"Required parameter '{spec.name}' missing (no config source available)")

            setattr(self, spec.name, default)
            self._not_in_configfile.add(spec.name)



# -----------------------------------------------------------------------------------------------------------
# MmuTestConfig Command
# -----------------------------------------------------------------------------------------------------------

class MmuTestConfigCommand(BaseCommand):

    CMD = "MMU_TEST_CONFIG"

    HELP_BRIEF = "Runtime adjustment of MMU configuration for testing or in-print tweaking purposes"
    HELP_PARAMS = (
        f"{CMD}: {HELP_BRIEF}\n"
        + "UNIT  = #(int)|_name_ Specify unit by name, number (optional if single unit or changing shared parameters))\n"
        + "ALL   = [0|1]  Report all parameters even if not in user configfile (i.e system default values)\n"
        + "QUIET = [0|1]  Suppress non essential console messages\n"
        + "(no parameters to dump of current settings)\n"
    )
    HELP_SUPPLEMENT = (
        "Examples:\n"
        + f"{CMD} extruder_homing_max=150 log_level=2 ...set the extruder_homing_max parameter to 150 and console logging to 2 (debug) level\n"
        + f"{CMD} toolhead_ooze_reduction=2.5 QUIET=1 ...silently set toolhead_ooze_reduction\n"
        + f"{CMD} UNIT=1 sync_to_extruder=1           ...turn on extruder syncing for mmu unit 1\n"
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
        # Note: BaseCommand wrapper already logs commandline + handles HELP=1.
        mmu = self.mmu

        mmu_unit = self.get_unit(gcmd, mode="optional") # None if not specified by user

        raw_params = gcmd.get_command_parameters()
        raw_keys_lc = {k.lower() for k in raw_params.keys()}

        quiet = bool(gcmd.get_int('QUIET', 0, minval=0, maxval=1))
        show_all = bool(gcmd.get_int('ALL', 0, minval=0, maxval=1))

        machine_params  = mmu.p                           # MmuMachineParameters
        param_sets = [machine_params]

        if mmu_unit is not None:
            unit_params     = mmu_unit.p                  # MmuUnitParameters
            selector_params = mmu_unit.selector.p         # *Selector*Parameters
            toolhead_params = mmu_unit.toolhead_wrapper.p # MmuPrinterToolhead Parameters
            param_sets.extend([unit_params, selector_params, toolhead_params])

        if mmu.gate_selected >= 0:
            calibration_params = MmuCalibrationParameters(mmu)
            param_sets.extend([calibration_params]) # Calibrated parameters

        applied = set()
        guarded = set()
        unknown = set()
        known = set()

        try:
            for params in param_sets:
                p_applied, p_guarded, p_unknown = params.apply_gcmd(gcmd, strict=False)
                applied.update(p_applied)
                guarded.update(p_guarded)
                unknown.update(p_unknown)
                known.update(params.get_known_param_names())

        except Exception as e:
            raise gcmd.error(str(e))

        # There shouldn't be overlap in parameter names but be sure
        unknown -= known
        guarded &= known

        applied = sorted(applied)
        guarded = sorted(guarded)
        unknown = sorted(unknown)

        # Fail if user attempted anything invalid
        if unknown:
            suffix = "\nPerhaps because you didn't specify a unit?" if mmu_unit is None else ""
            raise gcmd.error("Unknown parameter(s): %s%s" % (", ".join(unknown), suffix))
        if guarded:
            raise gcmd.error("Parameter(s) not available for runtime change: %s" % ", ".join(guarded))
        # Report what changed
        if applied and not quiet:
            mmu.log_info("Applied parameters: %s" % ", ".join(applied))
            mmu.log_info("(remember these are temporary changes until next restart)")

        if mmu_unit is not None and {'toolhead_unload_safety_margin', 'virtual_sensor_homing_speed'} & set(applied):
            mmu._warn_unload_margin_below_release_allowance(mmu_unit)

        # Nothing applied so list current params unless QUIET=1
        if not applied and not quiet:
            msg = []
            msg.append("Shared MMU machine parameters ----------------")
            msg.append(machine_params.format_params(include_hidden=False, include_guarded_out=show_all, include_not_in_configfile=show_all))

            if mmu_unit:
                msg.append(f"\nMMU {mmu_unit.status_label} parameters ----------------")
                msg.append(unit_params.format_params(include_hidden=False, include_guarded_out=show_all, include_not_in_configfile=show_all))

                if selector_params.get_known_param_names():
                    msg.append(selector_params.format_params(include_hidden=False, include_guarded_out=show_all, include_not_in_configfile=show_all))

                if toolhead_params.get_known_param_names():
                    toolhead_name = mmu_unit.toolhead_wrapper.name
                    msg.append(f"\nMMU toolhead '{toolhead_name}' used by {mmu_unit.unit_label} ----------------")
                    msg.append(toolhead_params.format_params(include_hidden=False, include_guarded_out=show_all, include_not_in_configfile=show_all))

                if mmu.gate_selected >= 0:
                    msg.append(f"\nCalibrated values for {mmu.mmu_unit().status_label} / gate {mmu.gate_selected} ----------------")
                    msg.append(calibration_params.format_params(include_hidden=False, include_guarded_out=show_all, include_not_in_configfile=True))
                else:
                    msg.append("\nNo calibrated values because gate is unknown")

            else:
                msg.append("\nNo MMU unit parameters because UNIT wasn't specified")

            mmu.log_info("\n".join(msg))
