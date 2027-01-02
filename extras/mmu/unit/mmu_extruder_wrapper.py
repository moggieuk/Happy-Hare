# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Wrapper around klipper extruder that can track extruder movement, filament remaining,
#       current control, etc. Also optional implementation of a modified extruder stepper that
#       has homing ability
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#

import logging

# Happy Hare imports
from ...mmu_stepper        import MmuStepper
from ..mmu_constants       import *
from .mmu_extruder_monitor import ExtruderMonitor


class MmuExtruderWrapper():

    def __init__(self, config, name, mmu_unit):
        self.config = config
        self.mmu_unit = mmu_unit                # This physical MMU unit
        self.mmu_machine = mmu_unit.mmu_machine # Entire Logical combined MMU
        self.name = name.split()[-1]
        self.printer = config.get_printer()

        self.connected_units = [mmu_unit]       # mmu_unit is just the first to load, not necessarily all

        self.cut_fragment_position = None        # Estimated cut end of the cut fragment, mm from nozzle
        self.filament_cut_fragment = 0.          # Filament left in the hotend by a tip cut (excludes calibrated residual)
        self.filament_remaining_color = ''   # Color of remaining filament, empty if unknown
        self.filament_remaining_material = ""   # Material last fully loaded and purged into the extruder
        self.load_purged = False                # Whether the last load's purge is known to have completed (not after a restart)
        self.filament_remaining_temp = 0        # Nozzle temp that filament was run at (0 = unknown)
        self.retracted_length = 0.              # Park retraction of the filament in the hotend
        self.residual_heating_failed = False    # Load failed before the previous filament was purged

        # Per physical extruder, not per machine: units on different extruders each have their own
        self._run_current_percent = 100

        # Build homing extruder stepper if option enabled ---------------------------------------------------

        self.homing_extruder_stepper = None

        # Load the extruder TMC section if present - it enables software current control
        # (tip forming) and the stallguard touch endstop. Optional: without it the driver
        # settings are controlled in hardware, as on printers with no UART to the extruder.
        self._extruder_tmc = None
        for chip in TMC_CHIPS:
            section = f"{chip} {self.name}"
            if config.has_section(section):
                self._extruder_tmc = self.printer.load_object(config, section)
                logging.info(f"MMU: Loaded: [{section}]")
                break

        # Create MmuExtruderStepper for later insertion into PrinterExtruder on Toolhead (on klippy:connect)
        toolhead_section = config.getsection(self.name)
        self.homing_extruder_stepper = MmuExtruderStepper(toolhead_section, mmu_unit)

        # Nullify original extruder stepper definition so Klipper doesn't try to create it again. Restore config in handle_connect()
        self.old_ext_options = {}
        for i in SHAREABLE_STEPPER_PARAMS + OTHER_STEPPER_PARAMS:
            if config.fileconfig.has_option(self.extruder_name(), i):
                self.old_ext_options[i] = config.fileconfig.get(self.extruder_name(), i)
                config.fileconfig.remove_option(self.extruder_name(), i)

        # Register event handlers
        self.printer.register_event_handler('klippy:connect', self._handle_connect)
        self.printer.register_event_handler('klippy:ready', self._handle_ready)


    def add_unit(self, mmu_unit):
        self.connected_units.append(mmu_unit)


    def _handle_connect(self):
        self.mmu = self.mmu_machine.mmu_controller

        # Always load length of filament remaining in extruder (after cut), its color and material
        self.var_manager = self.mmu_machine.var_manager
        legacy_fragment = self.var_manager.get(VARS_MMU_FILAMENT_REMAINING, self.filament_cut_fragment, self.name)
        self.filament_cut_fragment = self.var_manager.get(VARS_MMU_FILAMENT_CUT_FRAGMENT, legacy_fragment, self.name)
        position = self.var_manager.get(VARS_MMU_FILAMENT_CUT_FRAGMENT_POSITION, None, self.name)
        if self.filament_cut_fragment > 0 and isinstance(position, (int, float)) and position > 0:
            self.cut_fragment_position = position
        self.filament_remaining_color = self.var_manager.get(VARS_MMU_FILAMENT_REMAINING_COLOR, self.filament_remaining_color, self.name)
        if self.filament_remaining_color.lower() == UNKNOWN_FILAMENT_COLOR.lower(): # Stored by earlier versions
            self.filament_remaining_color = ''
        self.filament_remaining_material = self.var_manager.get(VARS_MMU_FILAMENT_REMAINING_MATERIAL, self.filament_remaining_material, self.name)
        self.filament_remaining_temp = self.var_manager.get(VARS_MMU_FILAMENT_REMAINING_TEMP, self.filament_remaining_temp, self.name)
        self.retracted_length = self.var_manager.get(VARS_MMU_RETRACTED_LENGTH, self.retracted_length, self.name)


        # Setup extruder ------------------------------------------------------------------------------------

        printer_extruder = self.printer.lookup_object(self.extruder_name())

        # Restore original extruder options in case user macros reference them
        for key, value in self.old_ext_options.items():
            self.config.fileconfig.set(self.extruder_name(), key, value)

        # Now we can switch in homing MmuExtruderStepper
        printer_extruder.extruder_stepper = self.homing_extruder_stepper
        self.homing_extruder_stepper.stepper.set_trapq(printer_extruder.get_trapq())
        self.mmu.log_debug(f"Extruder {self.extruder_name()} replaced with homing extruder")

        self._extruder_stepper = printer_extruder.extruder_stepper


        # Find TMC for extruder for current control ---------------------------------------------------------

        self._extruder_tmc = self._extruder_current = None
        for chip in TMC_CHIPS:
            c = self.printer.lookup_object("%s %s" % (chip, self.extruder_name()), None)
            if c is not None:
                self._extruder_tmc = c
                self._extruder_current = c.get_status(0).get("run_current")
                break

        # All units sharing this extruder have registered by connect time.
        label = "Unit" if len(self.connected_units) == 1 else "Units"
        units = label + " " + ", ".join(str(u.unit_index) for u in self.connected_units)
        if self._extruder_tmc:
            msg = (
                "%s: Found %s on extruder '%s'. "
                "Current control enabled."
            ) % (units, chip, self.extruder_name())

            if self.homing_extruder_stepper.rail.virtual_endstops:
                msg += " Stallguard 'touch' extruder homing possible."

            self.mmu.log_debug(msg)
        else:
            logging.warning(
                "MMU: %s: Extruder '%s' has no software-controlled TMC; "
                "assuming motor current and driver mode are controlled in hardware"
                % (units, self.extruder_name()))
            self.mmu.log_debug(
                "%s: TMC driver not found for extruder '%s'. "
                "Cannot use current increase for tip forming move."
                % (units, self.extruder_name())
            )


        # This monitors extruder movement for toolhead connected to this MMU unit
        self.extruder_monitor = ExtruderMonitor(self, self.mmu)


    def _handle_ready(self):
        pass


    def extruder_name(self):
        return self.name


    def extruder_stepper_obj(self):
        return self._extruder_stepper


    def extruder_tmc_obj(self):
        return self._extruder_tmc


    def extruder_default_current(self):
        return self._extruder_current


    def run_current_percent(self):
        return self._run_current_percent


    def set_run_current_percent(self, percent):
        self._run_current_percent = percent


    def reinit(self):
        # Record only, and safe pre-connect. Enable/disable restores the driver to its
        # configured default, so all we do is forget what we believed
        self._run_current_percent = 100


    def set_filament_cut_fragment(self, length, color='', position=None):
        self.cut_fragment_position = position if length > 0 else None
        self.filament_cut_fragment = length
        self.var_manager.set(VARS_MMU_FILAMENT_REMAINING, max(0, round(length, 1))) # TODO TEMP Legacy non-namespaced name still read by Mainsail/Fluidd UI
        self.var_manager.set(VARS_MMU_FILAMENT_CUT_FRAGMENT, max(0, round(length, 1)), self.name)
        if self.cut_fragment_position is None:
            self.var_manager.delete(VARS_MMU_FILAMENT_CUT_FRAGMENT_POSITION, self.name)
        else:
            self.var_manager.set(VARS_MMU_FILAMENT_CUT_FRAGMENT_POSITION, self.cut_fragment_position, self.name)
        self.set_filament_color(color)


    # Color of what is left in the nozzle: the fragment a cut leaves, else the filament last loaded and purged
    def set_filament_color(self, color):
        self.filament_remaining_color = color
        # TODO TEMP duplicate non-namespaced for older Mainsail/Fluidd UI, which do not read empty as unknown
        self.var_manager.set(VARS_MMU_FILAMENT_REMAINING_COLOR, color or UNKNOWN_FILAMENT_COLOR)
        self.var_manager.set(VARS_MMU_FILAMENT_REMAINING_COLOR, color, self.name, write=True)


    # Park retraction of the filament left in this toolhead
    def set_retracted_length(self, length):
        if length != self.retracted_length:
            self.retracted_length = length
            self.var_manager.set(VARS_MMU_RETRACTED_LENGTH, length, self.name, write=True)


    # Only set once a load (and its purge) completes so a failed purge still counts as a material change
    def set_filament_material(self, material):
        self.filament_remaining_material = material
        self.var_manager.set(VARS_MMU_FILAMENT_REMAINING_MATERIAL, material, self.name, write=True)


    # Only a temp this heater can extrude at is used, else unknown (0)
    def get_filament_temp(self):
        temp = self.filament_remaining_temp
        heater = self.printer.lookup_object(self.name).get_heater()
        return temp if isinstance(temp, (int, float)) and heater.min_extrude_temp <= temp <= heater.max_temp else 0


    def set_filament_temp(self, temp):
        temp = int(round(temp))
        if abs(temp - self.get_filament_temp()) <= self.mmu.p.extruder_temp_variance:
            return
        self.filament_remaining_temp = temp
        self.var_manager.set(VARS_MMU_FILAMENT_REMAINING_TEMP, temp, self.name, write=True)


    def get_status(self, eventtime):
        residual = getattr(self.mmu_unit.toolhead_wrapper.p, "toolhead_residual_filament", 0)
        return {
            'extruder_name': self.name,
            'extruder_filament_remaining': round(self.filament_cut_fragment + residual, 2),
            'filament_cut_fragment': round(self.filament_cut_fragment, 2), # TODO Use this printer variable in UI's
            'filament_cut_fragment_position': None if self.cut_fragment_position is None else round(self.cut_fragment_position, 2),
            'filament_remaining_color': self.filament_remaining_color, # TODO Use this printer variable in UI's
            'filament_remaining_material': self.filament_remaining_material,
            'filament_remaining_temp': self.filament_remaining_temp,
        }



# -----------------------------------------------------------------------------------------------------------
# EXTENDED EXTRUDER STEPPER THAT ALLOWS HOMING
# Useful only when in manual mode (not operating as an extruder)
# -----------------------------------------------------------------------------------------------------------

class MmuExtruderStepper(MmuStepper):

    def __init__(self, config, unit):
        MmuStepper.__init__(self, config, default_mode='extruder', force_rail=True)


    # ----------------------------------------------------------------------
    # ExtruderStepper overrides
    # ----------------------------------------------------------------------

    # Override simply to add QUIET option to control console logging
    def cmd_SET_PRESSURE_ADVANCE(self, gcmd):
        pressure_advance = gcmd.get_float('ADVANCE', self.pressure_advance, minval=0.)
        smooth_time = gcmd.get_float('SMOOTH_TIME', self.pressure_advance_smooth_time, minval=0., maxval=.200)
        self._set_pressure_advance(pressure_advance, smooth_time)
        msg = ("pressure_advance: %.6f\n"
               "pressure_advance_smooth_time: %.6f"
               % (pressure_advance, smooth_time))
        self.printer.set_rollover_info(self.name, "%s: %s" % (self.name, msg))
        if not gcmd.get_int('QUIET', 0, minval=0, maxval=1):
            gcmd.respond_info(msg, log=False)
