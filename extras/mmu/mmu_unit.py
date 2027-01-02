# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Definition of basic physical characteristics of MMU (including type/style)
#   - allows for hardware configuration validation
#
# Implementation of MMU "Toolhead" to allow for:
#   - "drip" homing and movement without pauses
#   - bi-directional syncing of extruder to gear rail or gear rail to extruder
#   - extra "standby" endstops
#   - extruder endstops and extruder only homing
#   - switchable drive steppers on rails
#
# Kinematics logic based on code by Kevin O'Connor <kevin@koconnor.net>
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#

import logging, importlib, math, os, time, re, traceback, contextlib

from dataclasses                        import dataclass, replace
from itertools                          import chain

# Klipper imports

# Happy Hare imports
from ..mmu_stepper                      import MmuStepper
from .mmu_constants                     import *
from .unit.mmu_encoder                  import MmuEncoder
from .unit.mmu_buffer                   import MmuBuffer
from .unit.mmu_espooler                 import MmuESpooler
from .unit.mmu_leds                     import MmuLeds
from .unit.mmu_sensors                  import MmuSensors
from .unit.mmu_unit_parameters          import MmuUnitParameters
from .unit.mmu_calibrator               import MmuCalibrator
from .unit.mmu_toolhead_wrapper         import MmuToolheadWrapper
from .unit.mmu_extruder_wrapper         import MmuExtruderWrapper
from .unit.mmu_drive                    import MmuDrive
from .unit.mmu_sync_feedback            import MmuSyncFeedback
from .unit.selectors                    import SELECTOR_REGISTRY
from .unit.selectors.mmu_base_selectors import VirtualSelector
from .unit.mmu_environment_manager      import MmuEnvironmentManager
from .unit.mmu_fan_manager              import MmuFanManager
from .unit.mmu_nfc_manager              import MmuNfcManager
from .unit.mmu_td1_manager              import MmuTd1Manager
from .mmu_utils                         import MmuError


# Default selector classes for known vendors
SELECTOR_VIRTUAL           = 'VirtualSelector'         # Type-B design
SELECTOR_LINEAR            = 'LinearSelector'          # Type-A with linear stepper
SELECTOR_LINEAR_SERVO      = 'LinearServoSelector'     # Type-A with linear stepper and servo filament grip
SELECTOR_SERVO             = 'ServoSelector'           # Type-A with servo gate selector
SELECTOR_ROTARY            = 'RotarySelector'          # Type-A (Chameleon) design
SELECTOR_MACRO             = 'MacroSelector'           # Fully user implemented
SELECTOR_INDEXED           = 'IndexedSelector'         # Type-A with rotating indexed stepper gate selection (BTT ViViD design)
SELECTOR_LINEAR_MULTI_GEAR = 'LinearMultiGearSelector' # Type-C with linear stepper


# Define type/style of MMU and expand configuration for convenience. Validate hardware configuration
class MmuUnit:

    def __init__(self, config, mmu_machine, unit_index, first_gate):
        self.config = config
        self.mmu_machine = mmu_machine
        self.unit_index = unit_index
        self.first_gate = first_gate
        self.name = config.get_name().split()[-1]
        if not re.fullmatch(r"[a-z][a-z0-9_-]*", self.name):
            raise config.error("MMU: Unit name '%s' is invalid. Use only lowercase letters, digits, '_' and '-', starting with a letter" % self.name)
        self.printer = config.get_printer()

        self.num_gates = config.getint('num_gates')
        self.mmu_vendor = config.getchoice('vendor', {o: o for o in VENDORS}, VENDOR_OTHER)

        self.mmu_version_string = config.get('version', "1.0")
        version = re.sub("[^0-9.]", "", self.mmu_version_string) or "1.0"
        try:
            self.mmu_version = float(version)
        except ValueError:
            raise config.error(f"{self.config_label}: Invalid version parameter")

        self.display_name = config.get('display_name', UNIT_ALT_DISPLAY_NAMES.get(self.mmu_vendor, self.mmu_vendor))


        # ---------------------------------------------------------------------------------------------------
        # Determine default MMU "design" based on vendor
        # ---------------------------------------------------------------------------------------------------

        @dataclass(frozen=True)
        class MmuUnitProfile:
            selector_type: str = SELECTOR_VIRTUAL    # Selector type or no (Virtual) selector
            variable_rotation_distances: bool = True # Does each gate have different BMG drive gears (I.e. drive rotation distance is variable)
            variable_bowden_lengths: bool = False    # Does each gate of the MMU have different bowden path
            require_bowden_move: bool = True         # Does design require "bowden move" (i.e. non zero length bowden)
            filament_always_gripped: bool = False    # Is filament always gripped by MMU (overrides gear/extruder syncing assumptions)
            show_bypass: bool = False                # Does design has selectable filament bypass (only type-A and type-C). Only one allowed per mmu_machine!
            filament_buffer: bool = False            # Does design has buffer to catch loose filament on rewind (allows for faster loading speeds)
            gear_rotates_spool: bool = False         # Can the gear motor itself turn the spool (type-B without an eSpooler)

        DEF_PROFILE = MmuUnitProfile()

        VENDOR_PROFILES = {
            VENDOR_ERCF:         replace(DEF_PROFILE, selector_type=SELECTOR_LINEAR_SERVO, show_bypass=True, filament_buffer=True),
            VENDOR_TRADRACK:     replace(DEF_PROFILE, selector_type=SELECTOR_LINEAR_SERVO, variable_rotation_distances=False, filament_buffer=True),
            VENDOR_ANGRY_BEAVER: replace(DEF_PROFILE, filament_always_gripped=True),
            VENDOR_BOX_TURTLE:   replace(DEF_PROFILE, filament_always_gripped=True),
            VENDOR_NIGHT_OWL:    replace(DEF_PROFILE, filament_always_gripped=True),
            VENDOR_3MS:          replace(DEF_PROFILE, filament_always_gripped=True),
            VENDOR_3D_CHAMELEON: replace(DEF_PROFILE, selector_type=SELECTOR_ROTARY, variable_rotation_distances=False, variable_bowden_lengths=True),
            VENDOR_PICO_MMU:     replace(DEF_PROFILE, selector_type=SELECTOR_SERVO,  variable_rotation_distances=False),
            VENDOR_QUATTRO_BOX:  replace(DEF_PROFILE, filament_always_gripped=True),
            VENDOR_MMX:          replace(DEF_PROFILE, selector_type=SELECTOR_SERVO),
            VENDOR_MMX6:         replace(DEF_PROFILE, selector_type=SELECTOR_ROTARY),
            VENDOR_VVD:          replace(DEF_PROFILE, selector_type=SELECTOR_INDEXED, filament_always_gripped=True, gear_rotates_spool=True),
            VENDOR_KMS:          replace(DEF_PROFILE, filament_always_gripped=True),
            VENDOR_EMU:          replace(DEF_PROFILE, variable_bowden_lengths=True, filament_always_gripped=True),
            VENDOR_LOW_RIDER:    replace(DEF_PROFILE, selector_type=SELECTOR_ROTARY),
            VENDOR_QIDI:         replace(DEF_PROFILE, variable_rotation_distances=False, filament_always_gripped=True, gear_rotates_spool=True),
        }

        if self.mmu_vendor == VENDOR_PRUSA:
            raise config.error(f"{self.config_label}: Prusa MMU is not yet supported")

        profile = VENDOR_PROFILES.get(self.mmu_vendor, DEF_PROFILE)

        # Still allow MMU design attributes to be altered or set for custom MMU
        self.selector_type =               config.getchoice('selector_type', {o: o for o in SELECTOR_REGISTRY.keys()}, profile.selector_type)
        self.variable_rotation_distances = bool(config.getint('variable_rotation_distances', profile.variable_rotation_distances))
        self.variable_bowden_lengths =     bool(config.getint('variable_bowden_lengths', profile.variable_bowden_lengths))
        self.require_bowden_move =         bool(config.getint('require_bowden_move', profile.require_bowden_move))
        self.filament_always_gripped =     bool(config.getint('filament_always_gripped', profile.filament_always_gripped))
        self.show_bypass =                 bool(config.getint('show_bypass', profile.show_bypass))
        self.filament_buffer =             bool(config.getint('filament_buffer', profile.filament_buffer))
        self.gear_rotates_spool =          bool(config.getint('gear_rotates_spool', profile.gear_rotates_spool))

        # When set, gate selections switch the active gate/drive without moving the selector (see wrap_hold_selector)
        self.selector_held = False


        # ---------------------------------------------------------------------------------------------------
        # Optional fans, heater and environment sensors
        # ---------------------------------------------------------------------------------------------------

        # Helper to try common name prefixes to avoid long specification like:
        # 'temperature_sensor MMU_enclosure' or 'heater_generic MMU_heater'
        def resolve_object_name(config, obj_name, prefix, kind):
            if not obj_name:
                return ''

            candidates = [obj_name] if obj_name.startswith(prefix) else [prefix + obj_name, obj_name]

            errors = []
            for candidate in candidates:
                try:
                    self.printer.load_object(config, candidate)
                    return candidate
                except Exception as e:
                    errors.append("%s: %s" % (candidate, str(e)))

            raise config.error(
                "Object '%s' could not be loaded as a valid %s in [mmu_unit %s]\n"
                "Tried:\n%s" % (obj_name, kind, self.name, "\n".join(errors))
            )

        self.fan = config.get('fan', '')
        self.fans = list(config.getlist('fans', []))

        if len(self.fans) not in [0, self.num_gates]:
            raise config.error(f"{self.config_label}: 'fans' must be empty or a comma separated list of 'num_gates' elements")

        if self.fan and self.fans:
            raise config.error(f"{self.config_label}: Can't configure both single and per-gate MMU fans")

        self.fan = resolve_object_name(config, self.fan, "fan_generic ", "fan")
        self.fans = [
            resolve_object_name(config, name, "fan_generic ", "fan")
            for name in self.fans
        ]

        self.environment_sensor = config.get('environment_sensor', '')
        self.environment_sensors = list(config.getlist('environment_sensors', []))

        self.filament_heater    = config.get('filament_heater', '')
        self.filament_heaters = list(config.getlist('filament_heaters', []))
        self.max_concurrent_heaters = config.getint('max_concurrent_heaters', self.num_gates)

        if len(self.environment_sensors) not in [0, self.num_gates]:
            raise config.error(f"{self.config_label}: 'environment_sensors' must be empty or a comma separated list of 'num_gates' elements")

        if len(self.filament_heaters) not in [0, self.num_gates]:
            raise config.error(f"{self.config_label}: 'filament_heaters' must be empty or a comma separated list of 'num_gates' elements")

        if (self.environment_sensor or self.filament_heater) and \
                (self.environment_sensors or self.filament_heaters):
            raise config.error(f"{self.config_label}: Can't configure both single and per-gate MMU heaters/environment sensors")

        self.filament_heater = resolve_object_name(
            config, self.filament_heater, "heater_generic ", "heater"
        )
        self.environment_sensor = resolve_object_name(
            config, self.environment_sensor, "temperature_sensor ", "environment sensor"
        )

        self.filament_heaters = [
            resolve_object_name(config, name, "heater_generic ", "heater")
            for name in self.filament_heaters
        ]
        self.environment_sensors = [
            resolve_object_name(config, name, "temperature_sensor ", "environment sensor")
            for name in self.environment_sensors
        ]

        # Enclosure vent servo(s), opened by the environment manager while drying
        self.vent_servo = config.get('vent_servo', '')
        self.vent_servos = list(config.getlist('vent_servos', []))

        if len(self.vent_servos) not in [0, self.num_gates]:
            raise config.error(f"{self.config_label}: 'vent_servos' must be empty or a comma separated list of 'num_gates' elements")

        if self.vent_servo and self.vent_servos:
            raise config.error(f"{self.config_label}: Can't configure both single and per-gate MMU vent servos")

        def resolve_vent_servo(name):
            # Venting needs mmu_servo's scheduled moves; a plain [servo] would fail at runtime
            name = resolve_object_name(config, name, "mmu_servo ", "vent servo")
            if name and not name.startswith("mmu_servo "):
                raise config.error("Vent servo '%s' in [mmu_unit %s] must be an [mmu_servo] section" % (name, self.name))
            return name

        self.vent_servo = resolve_vent_servo(self.vent_servo)
        self.vent_servos = [resolve_vent_servo(name) for name in self.vent_servos]

        # Venting is part of the drying cycle, so without a heater the vent is never opened
        if self.has_vent_servo() and not self.has_heater():
            logging.warning(
                "MMU: mmu_unit '%s' has a vent servo but no filament heater; "
                "the vent only opens during a drying cycle so it will stay closed" % self.name)


        # ---------------------------------------------------------------------------------------------------
        # Optional NFC readers for spool rfid tags
        # ---------------------------------------------------------------------------------------------------

        # Create shared and per-gate NFC readers. We only store the reader names, the
        # klipper objects are loaded and referenced by the MmuNfcManager.
        # (all sensors are optional so any combination is possible)
        nfc_prefix = 'mmu_nfc_reader '

        def nfc_short_name(name):
            return name[len(nfc_prefix):] if name.startswith(nfc_prefix) else name

        self.nfc_reader = nfc_short_name(config.get('nfc_reader', ''))
        self.nfc_readers = [
            nfc_short_name(name) for name in config.getlist('nfc_readers', [])
        ]

        if len(self.nfc_readers) not in [0, self.num_gates]:
            raise config.error(f"{self.config_label}: 'nfc_readers' must be empty or a comma separated list of 'num_gates' elements")

        for name in [self.nfc_reader] + self.nfc_readers:
            if name and not config.has_section('mmu_nfc_reader %s' % name):
                raise config.error(f"{self.config_label}: MMU NFC reader section [mmu_nfc_reader {name}] not found!")

        # A name may repeat in 'nfc_readers' (e.g. 'a, a, b, b') - that's intentional,
        # not an error: it shares one physical reader between neighboring gates (one
        # antenna positioned between them). MmuNfcManager._lookup_or_create_reader()
        # creates the Klipper object once and reuses it for every gate that names it;
        # enable/active state stays independent per gate. Adjacency is a hardware-layout
        # fact, not something validated here. See installer/boards/custom/Kconfig.vvd
        # for the in-tree example (the ViViD machine).


        # ---------------------------------------------------------------------------------------------------
        # Optional TD-1 filament measurement scanners
        # ---------------------------------------------------------------------------------------------------

        # USB devices owned by Moonraker's [td1] component, not klipper objects, so
        # unlike NFC readers there is no section to validate - only serials to store.
        #
        # Same split as the NFC readers:
        #   'td1_device'  - a scanner filament does NOT pass through, that you present
        #                   filament to by hand. Its readings are staged as pending and
        #                   applied to the next gate preloaded, like a shared tag read.
        #   'td1_devices' - one entry per gate in local gate order, in the filament path.
        #                   Repeat a serial for a scanner sitting in a shared part of the
        #                   bowden; leave an entry blank for a gate with no scanner.
        # Both are optional and any combination is possible.
        self.td1_device = config.get('td1_device', '').strip()
        self.td1_devices = [
            name.strip() for name in config.getlist('td1_devices', [])
        ]

        # A blank entry means "no scanner on this gate", as in 'nfc_readers'. Reject a
        # literal '-' rather than treat it as a serial that never connects
        if any(name == '-' for name in self.td1_devices):
            raise config.error(
                "'td1_devices' uses a blank entry for a gate with no scanner, not '-' "
                "(unit '%s')" % self.name)

        if config.get('td1_device', None) is not None and not self.td1_device:
            raise config.error(f"{self.config_label}: 'td1_device' requires a Moonraker TD-1 USB serial number")

        if len(self.td1_devices) not in [0, self.num_gates]:
            raise config.error(f"{self.config_label}: 'td1_devices' must be empty or a comma separated list of 'num_gates' elements")

        # A serial may repeat within 'td1_devices' and across units: one physical scanner
        # can serve several gates or units, sharing one MmuTd1Device


        # ---------------------------------------------------------------------------------------------------
        # MMU Extruder
        # ---------------------------------------------------------------------------------------------------

        # Create extruder wrapper (may be shared so check for existence first)
        # This encapsulates extruder stepper control and filament remaining
        extruder_name = config.get('extruder_name', 'extruder')

        mmu_extruder_name = f"mmu_extruder {extruder_name}"
        self.extruder_wrapper = self.printer.lookup_object(mmu_extruder_name, None)
        if not self.extruder_wrapper:
            self.extruder_wrapper = MmuExtruderWrapper(config, mmu_extruder_name, self)
            self.printer.add_object(mmu_extruder_name, self.extruder_wrapper)
            logging.info("MMU: Created: [%s]" % mmu_extruder_name)
        else:
            self.extruder_wrapper.add_unit(self)


        # ---------------------------------------------------------------------------------------------------
        # MMU Drive (Gears)
        # ---------------------------------------------------------------------------------------------------

        self.multigear = False
        if config.get('gear_steppers', None):
            self.multigear = True
            self.mmu_gear_names = list(config.getlist('gear_steppers'))
            if len(self.mmu_gear_names) != self.num_gates:
                raise config.error(f"{self.config_label}: gear_steppers is not the correct length, expected {self.num_gates} elements")
        else:
            self.mmu_gear_names = [config.get('gear_stepper')] * self.num_gates

        # Find the TMC controller for base gear stepper so we can fill in missing config for other matching steppers
        # and ensure all gear steppers can be loaded
        gear_name = self.mmu_gear_names[0]
        gear_tmc = None
        base_gear_tmc_chip = base_tmc_section = None
        for chip in TMC_CHIPS:
            base_stepper_section = f"mmu_stepper {gear_name}"
            base_tmc_section = '%s %s' % (chip, base_stepper_section)
            if config.has_section(base_tmc_section):
                base_gear_tmc_chip = chip
                gear_tmc = self.printer.load_object(config, base_tmc_section) # Load base gear stepper now
                logging.info("MMU: Loaded: [%s]" % base_tmc_section)
                break

        if gear_tmc is None:
            if self.mmu_vendor == VENDOR_QIDI:
                logging.info("MMU: No software-controlled TMC for %s on QIDI %s" % (gear_name, self.unit_label))
            else:
                logging.warning(
                    "MMU: Gear stepper %s on %s has no software-controlled TMC; "
                    "assuming motor current and driver mode are controlled in hardware"
                    % (gear_name, self.unit_label))

        # If multiple gear steppers share all possible attributes (saves repeated configuration)
        if self.multigear:
            for i in range(1, self.num_gates):
                gear_name = self.mmu_gear_names[i]

                stepper_section = f"mmu_stepper {gear_name}"
                tmc_section = '%s %s' % (base_gear_tmc_chip, stepper_section)

                if not config.has_section(stepper_section):
                    raise config.error(f"{self.config_label}: Gear stepper configuration [{stepper_section}] not found")
                    break

                # Share base stepper config section with extra steppers
                for key in SHAREABLE_STEPPER_PARAMS:
                    if not config.fileconfig.has_option(stepper_section, key) and config.fileconfig.has_option(base_stepper_section, key):
                        base_value = config.fileconfig.get(base_stepper_section, key)
                        if base_value:
                            logging.info("MMU: Sharing gear stepper config %s=%s with [%s]" % (key, base_value, stepper_section))
                            config.fileconfig.set(stepper_section, key, base_value)

                # If tmc controller for this extra stepper matches the base we can fill in missing TMC config
                if config.has_section(tmc_section):
                    for key in SHAREABLE_TMC_PARAMS:
                        if config.fileconfig.has_option(base_tmc_section, key) and not config.fileconfig.has_option(tmc_section, key):
                            base_value = config.fileconfig.get(base_tmc_section, key)
                            if base_value:
                                logging.info("MMU: Sharing gear tmc config %s=%s with [%s]" % (key, base_value, tmc_section))
                                config.fileconfig.set(tmc_section, key, base_value)
                    _ = self.printer.load_object(config, tmc_section) # Load extra gear stepper now
                    logging.info("MMU: Loaded: [%s]" % tmc_section)
                else:
                    # Regardless of tmc chip type, find and try to load all extra gear steppers (may be complete config on different TMC)
                    for chip in TMC_CHIPS:
                        alt_tmc_section = '%s %s' % (chip, stepper_section)
                        if config.has_section(alt_tmc_section):
                            _ = self.printer.load_object(config, alt_tmc_section)
                            logging.info("MMU: Loaded: [%s]" % alt_tmc_section)
                            break

        # Now load the mmu_steppers and create control wrappers.
        # 'drives' is gate-indexed and repeats the same object on a single-gear unit, so
        # 'drives_unique' exists for anything that must touch each drive exactly once
        self.drives = []
        self.drives_unique = []
        drive = None
        for i, sname in enumerate(self.mmu_gear_names):
            if drive is None or self.multigear:
                section = f"mmu_stepper {sname}"
                # Force load now to force_rail=True [aka gear = self.printer.load_object(config, section)]
                c = config.getsection(section)
                gear = MmuStepper(c, default_mode='manual', force_rail=True)
                self.printer.add_object(c.get_name(), gear)
                logging.info(f"MMU: Loaded: [{section}]")
                drive = MmuDrive(config, self, gear, self.extruder_wrapper.homing_extruder_stepper)
                self.drives_unique.append(drive)

            logging.info(f"MMU: Created: MmuDrive for gate {self.first_gate + i} using mmu_stepper {sname}")
            self.drives.append(drive)


        # ---------------------------------------------------------------------------------------------------
        # Load subcomponents
        # This is done in a deliberate order, allows passing of parent ownership
        # and better config checking.
        # I.e. most of these objects have special constructors and are not designed
        # for regular klipper object loading
        # ---------------------------------------------------------------------------------------------------

        # Load parameters config for this unit
        params = c = config.getsection('mmu_unit_parameters %s' % self.name)
        self.p = MmuUnitParameters(c, self)
        logging.info("MMU: Read: [%s]" % c.get_name())

        # Create calibrator to oversee autotune / calibration updates based on available telemetry
        self.calibrator = MmuCalibrator(params, self, self.p)
        logging.info("MMU: Created: Calibrator for %s" % self.unit_label)

        # Load selector (reads it's own config from mmu_unit_parameters)
        selector_class = SELECTOR_REGISTRY.get(self.selector_type)
        if selector_class is None:
            raise self.config.error(
                "Invalid Selector class %s for unit '%s'. Options are: %s"
                % (self.selector_type, self.name, ",".join(SELECTOR_REGISTRY))
            )

        self.selector = selector_class(params, self, self.p)
        logging.info("MMU: Created %s selector" % self.selector_type)

        # Create toolhead wrapper (probably shared so check for existence first)
        # This encapsulates dimensions and provides possibility of dissimilar toolheads on IDEX printer,
        # however, for now the toolhead is a shared "default" definition in mmu.cfg
        toolhead_name = config.get('toolhead')
        section = 'mmu_toolhead %s' % toolhead_name
        self.toolhead_wrapper = self.printer.lookup_object(section, None)
        if not self.toolhead_wrapper:
            if config.has_section(section):
                c = config.getsection(section)
                self.toolhead_wrapper = MmuToolheadWrapper(c, self)
                self.printer.add_object(c.get_name(), self.toolhead_wrapper)
                logging.info("MMU: Created: [%s]" % c.get_name())
            else:
                raise config.error(f"{self.config_label}: MMU Printer toolhead section [{section}] not found!")
        else:
            self.toolhead_wrapper.add_unit(self)

        # Load mmu_sensors
        self.sensors = None
        section = 'mmu_sensors %s' % self.name
        if config.has_section(section):
            c = config.getsection(section)
            self.sensors = MmuSensors(c, self, self.p)
            #self.printer.add_object(c.get_name(), self.sensors) # Not exposing because we don't want direct access
            logging.info("MMU: Created: [%s]" % c.get_name())
        else:
            logging.info("MMU: - No mmu_sensors specified")

        # Load optional mmu_espooler
        self.espooler = None
        espooler_name = config.get('espooler', None)
        section = 'mmu_espooler %s' % espooler_name
        if config.has_section(section):
            c = config.getsection(section)
            self.espooler = MmuESpooler(c, self, self.p)
            #self.printer.add_object(c.get_name(), self.espooler) # Note exposing because we don't want direct access
            logging.info("MMU: Created: [%s]" % c.get_name())
        else:
            logging.info("MMU: - No mmu_espooler specified")

        # Load optional mmu_leds
        self.leds = None
        section = 'mmu_leds %s' % self.name
        if config.has_section(section):
            c = config.getsection(section)
            self.leds = MmuLeds(c, self, self.p)
            self.printer.add_object(c.get_name(), self.leds) # Must register
            logging.info("MMU: Created: [%s]" % c.get_name())
        else:
            logging.info("MMU: - No mmu_leds specified")

        # Load optional mmu_encoder(s). 'encoder' names one encoder that every gate shares (which
        # may itself be shared with another unit, so check for existence first), or one encoder
        # per gate for a unit with a wheel on each. Each physical encoder is one MmuEncoder with
        # its own resolution, calibration and measurement state; gates sharing one physical
        # encoder reference the same object
        self.encoders = []              # Distinct encoders, in gate order
        self.encoders_by_gate = []      # Local gate -> MmuEncoder (or empty without an encoder)
        encoder_names = config.getlist('encoder', None)
        if encoder_names:
            if len(encoder_names) not in (1, self.num_gates):
                raise config.error(
                    "[%s] encoder: name one encoder for every gate, or one per gate (%d), not %d"
                    % (config.get_name(), self.num_gates, len(encoder_names)))
            for encoder_name in encoder_names:
                section = 'mmu_encoder %s' % encoder_name
                encoder = self.printer.lookup_object(section, None)
                if not encoder:
                    if config.has_section(section):
                        c = config.getsection(section)
                        encoder = MmuEncoder(c, self, self.p)
                        self.printer.add_object(c.get_name(), encoder) # Must register
                        logging.info("MMU: Created: [%s]" % c.get_name())
                    else:
                        raise config.error(f"{self.config_label}: Encoder section [{section}] not found!")
                elif encoder not in self.encoders:
                    encoder.add_unit(self)
                if encoder not in self.encoders:
                    self.encoders.append(encoder)
                self.encoders_by_gate.append(encoder)
            if len(encoder_names) == 1:
                self.encoders_by_gate *= self.num_gates
        else:
            logging.info("MMU: - No mmu_encoder specified")
            self.calibrator.mark_calibrated(CALIBRATED_ENCODER)
        self._check_encoder_capabilities(config)
        # The encoders were not known when the parameters loaded
        try:
            self.p._validate_gate_endstop_to_encoder(self.p.gate_endstop_to_encoder)
        except ValueError as e:
            raise config.error("[%s] %s" % (config.get_name(), e))

        # Load optional sync-feedback mmu_buffer (can be a shared buffer so check for existence first)
        self.buffer = None
        buffer_name = config.get('buffer', None)
        if buffer_name:
            section = 'mmu_buffer %s' % buffer_name
            self.buffer = self.printer.lookup_object(section, None)
            if not self.buffer:
                if config.has_section(section):
                    c = config.getsection(section)
                    self.buffer = MmuBuffer(c, self, self.p)
                    self.printer.add_object(c.get_name(), self.buffer) # Must register
                    logging.info("MMU: Created: [%s]" % c.get_name())
                else:
                    raise config.error(f"{self.config_label}: Buffer section [{section}] not found!")
            else:
                self.buffer.add_unit(self)
        else:
            logging.info("MMU: - No mmu_buffer specified")

        # Create sync-feedback controller (created even if no buffer or encoder)
        self.sync_feedback = MmuSyncFeedback(params, self, self.p)
        logging.info("MMU: Created: sync-feedback / autotune controller for %s" % self.unit_label)

        # Create environment manager
        self.environment_manager = MmuEnvironmentManager(params, self, self.p)
        logging.info("MMU: Created: heater and environment manager for %s" % self.unit_label)

        # Create generic fan manager
        self.fan_manager = MmuFanManager(params, self, self.p)
        logging.info("MMU: Created: fan manager for %s" % self.unit_label)

        # Create NFC manager
        self.nfc_manager = MmuNfcManager(params, self, self.p)
        logging.info("MMU: Created: nfc manager for %s" % self.unit_label)

        # Create TD-1 manager
        self.td1_manager = MmuTd1Manager(params, self, self.p)
        logging.info("MMU: Created: td1 manager for %s" % self.unit_label)

        self.subcomponents = [
            self.calibrator,
            self.toolhead_wrapper,
            self.selector,
            self.sensors,
            self.espooler,
            self.leds,
            *self.encoders,
            self.buffer,
            self.sync_feedback,
            self.environment_manager,
            self.fan_manager,
            self.nfc_manager,
            self.td1_manager,
        ]


        # ---------------------------------------------------------------------------------------------------
        # Setup endstops for gear and extruder steppers
        # ---------------------------------------------------------------------------------------------------

        EXTRUDER_EXTRA_ENDSTOPS = {SENSOR_TOOLHEAD, SENSOR_COMPRESSION, SENSOR_TENSION}

        def iter_endstop_sensors(per_gate=True):
            if self.sensors is None:
                return ()

            if per_gate:
                sensor_groups = (
                    (self.sensors.entry_sensors or {}).values(),
                    (self.sensors.exit_sensors or {}).values(),
                    # Per-gate NFC readers as "tag detected" homing endstops
                    (self.nfc_manager.gate_endstops or {}).values() if self.nfc_manager else (),
                )
            else:
                sensor_groups = (
                    [self.sensors.shared_exit_sensor],
                    [self.buffer.compression_sensor] if self.buffer else [],
                    [self.buffer.tension_sensor] if self.buffer else [],
                    [encoder.endstop_sensor for encoder in self.encoders],
                    (self.toolhead_wrapper.sensors or {}).values(),
                )

            return (
                sensor
                for sensor in chain(*sensor_groups)
                if sensor is not None
            )

        def add_sensor_endstop(sensor, steppers, shared=False):
            sensor_name = sensor.name

            mcu_endstop = None
            if sensor.__class__.__name__ == "MmuSwitchSensor":
                sensor_pin = sensor.switch_pin
                pin_params = ppins.parse_pin(sensor_pin, True, True)
                share_name = "%s:%s" % (pin_params["chip_name"], pin_params["pin"])
                ppins.allow_multi_use_pin(share_name)

                for s in steppers:
                    if shared and mcu_endstop is not None:
                        s.rail.add_extra_endstop("", sensor_name, register=False, mcu_endstop=mcu_endstop)
                    else:
                        mcu_endstop = s.rail.add_extra_endstop(sensor_pin, sensor_name)

                e_type = "digital endstop"

            else:
                # We assume a virtual sensor that implement "software" endstop interface
                for s in steppers:
                    # The sensor here must implement the necessary endstop homing methods!
                    if shared and mcu_endstop is not None:
                        s.rail.add_extra_endstop("", sensor_name, register=False, mcu_endstop=mcu_endstop)
                    else:
                        mcu_endstop = s.rail.add_extra_endstop(None, sensor_name, mcu_endstop=sensor)

                e_type = "analog endstop"

            stepper_names = ", ".join(s.name for s in steppers)
            logging.info(f"MMU: Created {e_type} on stepper {stepper_names} for {self.unit_label} using {sensor_name}")
            return mcu_endstop

        ext = self.extruder_wrapper.homing_extruder_stepper
        ppins = self.printer.lookup_object("pins")

        # First create all the per-gate endstops for the specific gear drives.
        # Per-gate sensor names carry the GLOBAL gate number; self.drives is
        # local-indexed, so convert back with first_gate (correct for 2nd+ units).
        for sensor in iter_endstop_sensors(per_gate=True):
            sensor_name = sensor.runout_helper.name
            lgate = int(sensor_name.split("_")[-1]) - self.first_gate
            drives = [self.drives[lgate]] if self.multigear else self.drives[:1]
            steppers = [drive.mmu_gear_stepper for drive in drives]
            add_sensor_endstop(sensor, steppers)

        # Now create the (unit) shared endstops reusing existing endstops on shared components
        for sensor in iter_endstop_sensors(per_gate=False):
            sensor_name = sensor.runout_helper.name
            simple_sensor_name = sensor_name.split(":", 1)[-1]

            drives = self.drives if self.multigear else self.drives[:1]
            steppers = [drive.mmu_gear_stepper for drive in drives]
            stepper_names = ", ".join(s.name for s in steppers)

            # We create on the shared extruder first so existing mcu_endstop can be reused
            # when multiple units shared the same toolhead and/or sync-feedback-buffer
            if simple_sensor_name in EXTRUDER_EXTRA_ENDSTOPS:
                es = ext.rail.get_extra_endstop(sensor_name)

                if es is None:
                    # Binding with the extruder ensures rapid stopping of extruder stepper
                    # when endstop is hit on synced homing. Otherwise the extruder can continue
                    # to move a small 2-3mm, speed-dependent, distance.
                    mcu_endstop = add_sensor_endstop(sensor, [ext])
                else:
                    # Already exists
                    mcu_endstop = es[0]

                # Now just bind gear steppers to same endstop
                for s in steppers:
                    s.rail.add_extra_endstop("", sensor_name, register=False, mcu_endstop=mcu_endstop)

                logging.info(f"MMU: Shared {sensor_name} endstop with stepper {stepper_names} for {self.unit_label}")

            else:
                # Create one endstop for the first gear stepper, then bind the rest to it
                add_sensor_endstop(sensor, steppers, shared=True)

        # Event handlers
        self.printer.register_event_handler('klippy:connect', self.handle_connect)
        self.printer.register_event_handler("mmu:unit_selected", self._handle_unit_selected)


    def handle_connect(self):
        self.mmu = self.mmu_machine.mmu_controller # Master MMU controller

        # Each drive resolved its own tmc chip and default current at connect. Report per gate:
        # a single-gear unit shares one drive across all of them, so every gate is covered
        gate_tmcs = [drive.tmc_obj() for drive in self.drives]
        gates_with_tmc    = [i + self.first_gate for i, tmc in enumerate(gate_tmcs) if tmc is not None]
        gates_without_tmc = [i + self.first_gate for i, tmc in enumerate(gate_tmcs) if tmc is None]

        if gates_with_tmc:
            self.mmu.log_debug(
                "Unit %d: Found TMC on gear_stepper (gates: %s). Current control enabled. Stallguard 'touch' homing possible"
                % (self.unit_index, ", ".join(map(str, gates_with_tmc)))
            )

        if gates_without_tmc:
            self.mmu.log_debug(
                "Unit %d: TMC driver not found for gear stepper (gates: %s), cannot use current reduction for collision detection or while synchronized printing"
                % (self.unit_index, ", ".join(map(str, gates_without_tmc)))
            )


    def _handle_unit_selected(self, unit_index, prev_unit_index):
        """
        Handler for unit changed event
        To avoid race conditions, only the selected unit takes action
        """
        if unit_index != self.unit_index: return

        if prev_unit_index is not None:
            # Tell previous unit to deactivate
            self.mmu.log_debug(f"Unit {prev_unit_index} deactivated")
            self.mmu_machine.get_mmu_unit_by_index(prev_unit_index).extruder_monitor().disable()

        # Activate this unit
        self.mmu.log_debug(f"Unit {unit_index} activated")
        self.extruder_monitor().enable()


    def reinit(self):
        # Drives and the extruder wrapper are not subcomponents (shared objects deliberately are
        # not), so walk them here. The wrapper may be shared with another unit, but its reset is
        # idempotent so reaching it once per unit costs nothing
        for drive in self.drives_unique:
            drive.reinit()
        self.extruder_wrapper.reinit()

        for obj in self.subcomponents:
            if obj is not None:
                method = getattr(obj, "reinit", None)
                if callable(method):
                    method()


    def has_buffer(self):
        return self.buffer is not None

    def has_encoder(self):
        return bool(self.encoders)


    def encoder_for(self, gate):
        """The encoder that measures 'gate' (a global gate of this unit), or None."""
        if not self.encoders:
            return None
        if self.owns_gate(gate):
            return self.encoders_by_gate[self.local_gate(gate)]
        return self.encoders[0]     # Bypass, unknown or another unit's gate


    def encoder_path_is_private(self, gate, other_gate):
        """
        True if 'gate' can be homed into its encoder while 'other_gate' is loaded: each has its
        own wheel, and gate_post_encoder_clearance (the path past a wheel before the gates
        merge, 0 or less if not known) covers the furthest that a preload, an NFC neighbor
        eviction or an NFC scan can push the filament.
        """
        if not (self.owns_gate(gate) and self.owns_gate(other_gate)):
            return False
        if self.encoder_for(gate) is self.encoder_for(other_gate):
            return False
        p = self.p
        if p.gate_post_encoder_clearance <= 0:
            return False
        window = p.nfc_gate_jog_scan_window
        reach = max(
            p.gate_homing_max * p.gate_load_attempts + (max(window[1], 0.) if window else 0.),
            p.gate_preload_homing_max * p.gate_preload_attempts,
        )
        if any(window):
            # A scan homes forward again from its datum to re-park
            reach = max(reach, 2 * p.gate_homing_max)
        if p.gate_post_encoder_clearance < reach:
            self.mmu.log_debug(
                "gate_post_encoder_clearance (%.1fmm) is less than the %.1fmm that homing gate %d "
                "can reach past its encoder" % (p.gate_post_encoder_clearance, reach, gate))
            return False
        return True


    @property
    def encoder(self):
        """
        The encoder in use: the selected gate's while this unit has it selected, else the
        unit's first. With one encoder for every gate (the usual case) that is always the same
        object, so code written for one encoder per unit keeps working unchanged.
        """
        if not self.encoders:
            return None
        if len(self.encoders) == 1:
            return self.encoders[0]
        return self.encoder_for(self.mmu_machine.mmu_controller.gate_selected)


    # The encoder as a homing endstop, which an encoder whose counts arrive late can't do well
    ENCODER_HOMING_PARAMS = ('gate_homing_endstop', 'gate_preload_endstop', 'extruder_homing_endstop')

    def _check_encoder_capabilities(self, config):
        """
        Uses the encoder's counter backend doesn't support (an analog one: its counts arrive
        after the move) are opt-in: off by default, honoured with a warning when set explicitly
        in [mmu_unit_parameters]. Only a default that would use one unasked stops the start.
        With an encoder per gate, each of them is checked.
        """
        for encoder in self.encoders:
            self._check_one_encoder(config, encoder)

    def _check_one_encoder(self, config, encoder):
        if encoder.supports_homing() and encoder.supports_move_validation():
            return
        params = config.getsection('mmu_unit_parameters %s' % self.name)
        present = {str(o).strip().lower() for o in params.get_prefix_options('')}
        late = "its counts arrive up to %.2fs after the move" % encoder.report_latency()

        if not encoder.supports_move_validation():
            if 'encoder_move_validation' not in present:
                self.p.encoder_move_validation = 0
            elif self.p.encoder_move_validation:
                logging.warning(
                    "MMU: [%s] encoder_move_validation: 1 with analog [mmu_encoder %s]: %s, "
                    "so a move may be judged short" % (params.get_name(), encoder.name, late))

        if not encoder.supports_homing():
            for name in self.ENCODER_HOMING_PARAMS:
                if getattr(self.p, name) != SENSOR_ENCODER:
                    continue
                # Parameters have already resolved preload inheritance. Check the raw
                # option to attribute an inherited encoder choice to the gate's opt-in.
                source = name
                if name == 'gate_preload_endstop' and not params.get(name, '').strip():
                    source = 'gate_homing_endstop'
                if source not in present:
                    raise config.error(
                        "[%s] %s defaults to '%s', but [mmu_encoder %s] is analog (%s). Set %s "
                        "to another endstop, or to '%s' to home on it anyway"
                        % (params.get_name(), name, SENSOR_ENCODER, encoder.name, late, name,
                           SENSOR_ENCODER))
                logging.warning(
                    "MMU: [%s] %s: %s with analog [mmu_encoder %s]: %s, so homing stops late"
                    % (params.get_name(), name, SENSOR_ENCODER, encoder.name, late))

    def has_espooler(self):
        return self.espooler is not None

    def has_leds(self):
        return self.leds is not None

    def has_heater(self):
        return bool(self.filament_heater or any(self.filament_heaters))

    def has_vent_servo(self):
        return bool(self.vent_servo or any(self.vent_servos))

    def has_fan(self):
        return bool(self.fan or any(self.fans))

    def has_per_gate_fans(self):
        return bool(self.fans)

    def has_bypass(self):
        return self.mmu_machine.unit_with_bypass is self

    def has_filament_buffer(self):
        return self.filament_buffer

    def has_td1(self):
        return bool(self.td1_device or any(self.td1_devices))

    def motors_onoff(self, on=False, motor="all"):
        if motor in ["all", "gear", "gears"]:
            drives = self.drives if motor == "gears" else [self.drives[0]]
            for d in drives:
                s = d.mmu_gear_stepper
                s.do_enable(on)

        if motor in ["all", "selector"]:
            if on:
                self.selector.enable_motors()
                self.selector.filament_hold_move() # Aka selector move position
            else:
                self.selector.disable_motors()


    @property
    def config_label(self):
        """Use the section name when the user needs to edit the config."""
        return f"Unit '{self.name}'"


    @property
    def unit_label(self):
        """Short reference for operations and logs. Keep names for config and object lookups."""
        return f"unit {self.unit_index}"


    @property
    def status_label(self):
        """Identify custom names in reports without repeating the default unitN."""
        label = f"Unit {self.unit_index}"
        return label if self.name == f"unit{self.unit_index}" else f"{label} ('{self.name}')"


    def manages_gate(self, gate):
        if not isinstance(gate, int): return False
        if gate == TOOL_GATE_UNKNOWN:
            return True
        if gate == TOOL_GATE_BYPASS and self.selector.has_bypass() and self.has_bypass():
            return True
        return (self.first_gate <= gate < self.first_gate + self.num_gates)


    def owns_gate(self, gate):
        """
        True only for a real gate on this unit. Unlike manages_gate() this excludes the
        bypass/unknown sentinels, which have no slot in any per-gate array.
        """
        return isinstance(gate, int) and gate >= 0 and self.manages_gate(gate)


    def gate_bounds(self):
        return self.first_gate, self.first_gate + self.num_gates - 1


    def gate_range(self):
        return list(range(self.first_gate, self.first_gate + self.num_gates))


    @property
    def can_crossload(self):
        """
        Whether other gates on this unit can be operated while filament is loaded. A type-C
        selector can't move with filament loaded, so it crossloads in place: other gates must
        home to their own exit sensor and park behind it, short of the selector.
        """
        if self.selector_type == SELECTOR_LINEAR_MULTI_GEAR:
            return (
                self.p.gate_preload_endstop == SENSOR_EXIT_PREFIX
                and self.p.gate_preload_parking_distance < 0
                and self.sensors is not None
                and all(self.sensors.exit_sensors.get(gate) is not None for gate in self.gate_range())
            )
        return self.selector_type in [SELECTOR_VIRTUAL, SELECTOR_SERVO, SELECTOR_INDEXED, SELECTOR_MACRO, SELECTOR_ROTARY]


    def crossload_in_place(self, gate):
        """
        True if operating on 'gate' is a type-C crossload, where the selector must stay put
        because this unit has filament from another gate (or the bypass) loaded through it.
        """
        return (
            self.selector_type == SELECTOR_LINEAR_MULTI_GEAR
            and self.mmu.filament_pos != FILAMENT_POS_UNLOADED
            and self is self.mmu.mmu_unit()
            and gate != self.mmu.gate_selected
        )


    @contextlib.contextmanager
    def wrap_hold_selector(self, hold=True):
        """
        Hold this unit's selector in place for the enclosed gate selections. hold=False is a no-op.
        """
        prev = self.selector_held
        self.selector_held = prev or hold
        try:
            yield self
        finally:
            self.selector_held = prev


    def local_gate(self, gate, force_physical=False):
        """
        Convert mmu_machine gate number to relative gate on mmu_unit

        A gate this unit doesn't own has no local equivalent, so it raises. Callers that can
        legitimately be asked about another unit's gate must test owns_gate() first.

        Args:
          'force_physical' will default to local gate 0 if bypass/unknown and is safe for
           array lookup - but only for those sentinels
        """
        if not isinstance(gate, int):
            raise MmuError("Gate %s is not a gate number" % (gate,))

        if gate < 0:
            lgate = gate # bypass/unknown
        elif self.manages_gate(gate):
            lgate = gate - self.first_gate
        else:
            raise MmuError("Gate %d is not managed by %s (range=%d-%d)"
                           % (gate, self.unit_label, *self.gate_bounds()))

        return lgate if not force_physical else max(0, lgate)


    def logical_gate(self, lgate):
        """
        Convert mmu_unit local gate number to logical mmu_machine number
        """
        if lgate < 0: return lgate # Leave bypass/unknown as is
        return lgate + self.first_gate


    def gear_name(self, gate):
        """
        Return gear name associated with gate
        """
        lgate = self.local_gate(gate, True)
        return self.mmu_gear_names[lgate]

    def drive_obj(self, gate):
        lgate = self.local_gate(gate, True)
        return self.drives[lgate]

    def gear_tmc_obj(self, gate):
        return self.drive_obj(gate).tmc_obj()

    def gear_default_current(self, gate):
        return self.drive_obj(gate).default_current()


    # Parallel accessors extruder stepper to match MMU gear stepper accessors
    def extruder_name(self):
        return self.extruder_wrapper.extruder_name()

    def extruder_stepper_obj(self):
        return self.extruder_wrapper.extruder_stepper_obj()

    def extruder_tmc_obj(self):
        return self.extruder_wrapper.extruder_tmc_obj()

    def extruder_default_current(self):
        return self.extruder_wrapper.extruder_default_current()

    def extruder_monitor(self):
        return self.extruder_wrapper.extruder_monitor


# -----------------------------------------------------------------------------------------------------------
# EXPERIMENTAL: RAW EJECT AND PRELOAD OPERATIONS ASYNC FROM REGULAR MMU MANAGEMENT
#               IT IS NOT CURRENTLY USED (see mmu_filament_movement.py for current logic)
# -----------------------------------------------------------------------------------------------------------
#
#    def can_async_eject(self, gate):
#        """
#        Return True if can eject, else the reason why not
#        """
#        if self.mmu.is_printing():  # TODO may be able to relax with new mmu_stepper
#            return "because actively printing"
#
#        if not self.manages_gate(self.mmu.gate_selected):
#            return True
#
#        if not self.can_crossload:
#            return "because MMU can't crossload"
#
#        return True
#
#
#    def can_async_preload(self, gate):
#        """
#        Return True if can preload, else the reason why not
#        """
#        if self.mmu.is_printing():  # TODO may be able to relax with new mmu_stepper
#            return "because actively printing"
#
#        if not self.mmu.sensor_manager.has_gate_sensor(SENSOR_EXIT_PREFIX, gate):
#            return "because MMU doesn't have an exit sensor fot this gate"
#
#        if not self.can_crossload:
#            return "because MMU can't crossload"
#
#        if not self.manages_gate(self.mmu.gate_selected):
#            return True
#
#        if self.mmu.filament_pos != FILAMENT_POS_UNLOADED:
#            return "because MMU is not unloaded"
#
#        return True
#
#
#    def preload(self, gate):
#        """
#        Preload filament into a gate
#        """
#        lgate = self.local_gate(gate, False)
#        mmu = self.mmu
#
#        can_preload = self.can_async_preload(gate)
#        if can_preload is not True:
#            raise MmuError(f"Not possible to preload filament right now: {can_preload}")
#
#        gate_sensor = mmu.sensor_manager.check_gate_sensor(SENSOR_EXIT_PREFIX, gate)
#        if gate_sensor is not None:
#            if gate_sensor:
#                mmu.log_always("Filament already preloaded")
#                mmu.gate_maps.set_gate_status(gate, GATE_AVAILABLE)
#                return
#            else:
#                # Minimal load to mmu exit sensor if fitted
#                endstop_name = mmu.sensor_manager.get_gate_sensor_name(SENSOR_EXIT_PREFIX, gate)
#                mmu.log_always("Preloading...")
#                msg = "Homing to %s sensor" % endstop_name
#                actual, homed = home_gear_motor(msg, self.p.gate_preload_homing_max, homing_move=1, endstop_name=endstop_name)
#                if homed:
#                    self._move_gear_motor("Final parking", self.p.gate_preload_parking_distance)
#                    mmu.gate_maps.set_gate_status(gate, GATE_AVAILABLE)
#                    mmu._check_pending_filament(gate) # Have spool_id ready?
#                    mmu.log_always("Filament detected and loaded in gate %d" % gate)
#                    return
## TODO vvv this part of preload is problematic async
##        else:
##            # Full gate load if no mmu exit sensor
##            for _ in range(u.p.gate_preload_attempts):
##                mmu.log_always("Loading...")
##                try:
##                    mmu._load_gate(allow_retry=False)
##                    mmu._check_pending_filament(gate) # Have spool_id ready?
##                    mmu.log_always("Parking...")
##                    mmu._unload_gate()
##                    mmu.log_always("Filament detected and parked in gate %d" % mmu.gate_selected)
##                    return
##                except MmuError as ee:
##                    # Exception just means filament is not loaded yet, so continue
##                    mmu.log_trace("Exception on preload: %s" % str(ee))
## TODO ^^^ this part of preload is problematic async
#
#        if mmu.sensor_manager.check_gate_sensor(SENSOR_ENTRY_PREFIX, gate):
#            mmu.gate_maps.set_gate_status(gate, GATE_UNKNOWN)
#            mmu.log_warning("Filament detected by mmu entry %d sensor but did not complete preload" % gate)
#        else:
#            mmu.gate_maps.set_gate_status(gate, GATE_EMPTY)
#            raise MmuError("Filament not detected")
#
#
#    def eject(self, gate):
#        """
#        Fully eject filament from a gate so it can be removed safely
#        """
#        lgate = self.local_gate(gate, False)
#        mmu = self.mmu
#
#        can_eject = self.can_async_eject(gate)
#        if can_eject is not True:
#            raise MmuError(f"Not possible to eject filament right now: {can_eject}")
#
#        mmu.log_always("Ejecting...")
#        if (
#            mmu.sensor_manager.has_gate_sensor(SENSOR_EXIT_PREFIX, gate) and
#            mmu.sensor_manager.check_gate_sensor(SENSOR_EXIT_PREFIX, gate)
#        ):
#            endstop_name = mmu.sensor_manager.get_gate_sensor_name(SENSOR_EXIT_PREFIX, gate)
#            msg = "Reverse homing off %s sensor" % endstop_name
#            actual, homed = self._home_gear_motor(lgate, msg, -self.p.gate_homing_max, homing_move=-1, endstop_name=endstop_name)
#            if homed:
#                self.log_debug("Endstop %s reached after %.1fmm" % (endstop_name, actual))
#            else:
#                raise MmuError("Filament did not exit gate homing sensor: %s" % endstop_name)
#
#        if self.p.gate_final_eject_distance > 0:
#            msg = "Ejecting filament out of gate"
#            if self.sensor_manager.check_gate_sensor(SENSOR_ENTRY_PREFIX, gate) is not None:
#                # Use homing move so we don't "over eject"
#                self._home_gear_motor(lgate, msg, -self.p.gate_final_eject_distance, homing_move=-1, endstop_name=SENSOR_ENTRY_PREFIX)
#            else:
#                self._move_gear_motor(lgate, msg, -self.p.gate_final_eject_distance)
#
#        mmu.gate_maps.set_gate_status(gate, GATE_EMPTY)
#        mmu.log_always("The filament in gate %d can be removed" % gate)
#
#
#    def _move_gear_motor(self, lgate, msg, move):
#        mmu.log_warning(f"TODO: move_gear_motor(lgate={lgate}, msg={msg}, move={move}")
#        # TODO future impl with no-toolhead logic
#
#
#    def _home_gear_motor(self, lgate, msg, move, homing_move, endstop_name):
#        mmu.log_warning(f"TODO: home_gear_motor(lgate={lgate}, msg={msg}, move={move}, homing_move={homing_move}, endstop_name={endstop_name})")
#        # TODO future impl with no-toolhead logic


# -----------------------------------------------------------------------------------------------------------
# MMU UNIT STATUS
# -----------------------------------------------------------------------------------------------------------

    def get_status(self, eventtime):
        unit_info = {
            'name': self.name,
            'display_name': self.display_name,
            'vendor': self.mmu_vendor,
            'version': self.mmu_version_string,
            'num_gates': self.num_gates,
            'first_gate': self.first_gate,
            'selector_type': self.selector_type,
            'is_homed': self.selector.is_homed,
            'variable_rotation_distances': self.variable_rotation_distances,
            'variable_bowden_lengths': self.variable_bowden_lengths,
            'require_bowden_move': self.require_bowden_move,
            'filament_always_gripped': self.filament_always_gripped,
            'has_bypass': self.has_bypass(),
            'can_crossload': self.can_crossload,
            'multi_gear': self.multigear,
            'filament_buffer': self.filament_buffer,
        }

        if self.environment_sensor or self.filament_heater:
            # Single heater/sensor
            unit_info['environment_sensor'] = self.environment_sensor
            unit_info['filament_heater'] = self.filament_heater

        elif self.environment_sensors or self.filament_heaters:
            # Per-gate heater/sensors
            unit_info['environment_sensors'] = self.environment_sensors
            unit_info['filament_heaters'] = self.filament_heaters

        if len(self.encoders) > 1:
            # Per-gate encoders, each a [mmu_encoder] object with its own status
            unit_info['encoders'] = [encoder.name for encoder in self.encoders_by_gate]

        if self.fan:
            unit_info['fan'] = self.fan
        elif self.fans:
            unit_info['fans'] = self.fans

        if self.vent_servo:
            unit_info['vent_servo'] = self.vent_servo
        elif self.vent_servos:
            unit_info['vent_servos'] = self.vent_servos

        if self.nfc_reader:
            # Single (shared) NFC reader
            unit_info['nfc_reader'] = self.nfc_reader

        elif self.nfc_readers:
            # Per-gate NFC reader
            unit_info['nfc_readers'] = self.nfc_readers

        if self.td1_device:
            # Off-path TD-1 scanner, presented to by hand
            unit_info['td1_device'] = self.td1_device

        if self.td1_devices:
            # Per-gate TD-1 scanners, in the filament path
            unit_info['td1_devices'] = self.td1_devices

        return unit_info
