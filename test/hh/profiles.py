# Happy Hare test harness - machine profiles.
#
# A profile is a set of Kconfig symbol overrides, exactly as menuconfig would
# produce, from which the REAL shipped templates under config/ are rendered. We do
# not hand-write .cfg fixtures: the ones already in test/installer/ demonstrably
# rotted (they are still on the v3.00 `{param_x}` placeholder format with sections
# that no longer exist), and rendering the real templates means a renamed parameter
# or a broken [% if %] guard shows up as a bootup failure.
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import os


class UnitProfile:
    """
    One unit of a multi-unit machine: its own Kconfig symbols, plus the identity env
    install.sh:401-432 hands each unit (UNIT_NAME / MCU_NAME / UNIT_INDEX).

    A unit gets a SEPARATE Kconfig parse, not a slice of a shared one - see the MULTI-UNIT
    note in cfg.py for why that is forced rather than chosen.

    index must match the unit's position in Profile.units: it becomes UNIT_INDEX, which
    Kconfig.name:6 uses to build the default display name ('BoxTurtle-0', 'VVD-1', ...).
    mcu_name defaults to name, as it does in install.sh:421-422.
    filament_layout overrides the profile's simulator geometry for this unit's gates.
    """

    def __init__(self, name, syms=None, index=0, mcu_name=None, filament_layout=None):
        self.name = name
        self.syms = dict(syms or {})
        self.index = index
        self.mcu_name = mcu_name or name
        self.filament_layout = dict(filament_layout or {})

    def derive(self, name=None, syms=None, index=None, mcu_name=None, filament_layout=None):
        merged = dict(self.syms)
        merged.update(syms or {})
        return UnitProfile(name or self.name, merged,
                           self.index if index is None else index,
                           mcu_name or self.mcu_name,
                           self.filament_layout if filament_layout is None else filament_layout)

    def __repr__(self):
        return 'UnitProfile(%r)' % (self.name,)


SPOOLMAN_MODE_SYMS = {'CHOICE_SPOOLMAN_SUPPORT_OFF': 'off', 'CHOICE_SPOOLMAN_SUPPORT_RO': 'readonly',
                      'CHOICE_SPOOLMAN_SUPPORT_PUSH': 'push', 'CHOICE_SPOOLMAN_SUPPORT_PULL': 'pull'}

MAX_DESCRIPTION = 102


class Profile:
    """
    syms:         Kconfig symbol -> value. True/False for bool/tristate, str/int
                  otherwise. Applied in order, so a later entry can refine an
                  earlier one. On a MULTI-UNIT profile these are the shared
                  (entry-point) symbols only; per-unit ones live in `units`.
    extra_params: jinja render params applied AFTER the Kconfig dict, for the
                  handful the installer computes rather than stores
                  (PARAM_TOTAL_NUM_GATES is filled in automatically by
                  cfg.render(), as the cross-unit sum where that applies).
    units:        list of UnitProfile, or None/empty for a single-unit machine.
                  Supplying it is what selects cfg.py's multi-unit render path;
                  every profile below except ERCF_VVD is the one-unit case.
    filament_layout: optional simulator-only overrides for physical sensor positions.
                  This never affects rendered printer configuration.
    unit_name:    single-unit only: the Klipper object name, as install.sh passes it
                  once menuconfig has renamed the unit (default unit0).
    max_gates:    the most gates a unit can configure, as ./install.sh -g passes it
                  (default: Kconfig's own, 12).
    description:  one line for the profile picker. Read back with the Spoolman mode the
                  syms select appended, so it cannot disagree with them. What is built
                  in, joined by ' · ' in this order and only where present: MMU type
                  and gates, NFC, TD-1, encoder, buffer, tip, purge. At most
                  MAX_DESCRIPTION characters as the picker shows it.
    parameters:   [mmu_parameters] option -> value, set on the assembled config. For
                  options with no Kconfig symbol, which the shipped template leaves
                  commented out for the user to hand-edit (the default_* reset lists).
    """

    def __init__(self, name, syms=None, extra_params=None, description='', units=None,
                 filament_layout=None, unit_name=None, max_gates=None, parameters=None):
        self.name = name
        self.unit_name = unit_name
        self.max_gates = max_gates
        self.syms = dict(syms or {})
        self.extra_params = dict(extra_params or {})
        self._description = description
        self.units = list(units or [])
        self.filament_layout = dict(filament_layout or {})
        self.parameters = dict(parameters or {})

    def derive(self, name, syms=None, extra_params=None, description='', units=None,
               filament_layout=None, unit_name=None, max_gates=None, parameters=None):
        merged_syms = dict(self.syms)
        merged_syms.update(syms or {})
        merged_params = dict(self.extra_params)
        merged_params.update(extra_params or {})
        return Profile(
            name, merged_syms, merged_params, description or self._description,
            units if units is not None else self.units,
            self.filament_layout if filament_layout is None else filament_layout,
            unit_name or self.unit_name, max_gates or self.max_gates,
            dict(self.parameters, **(parameters or {})))

    @property
    def spoolman_mode(self):
        # Syms are applied in order, so the last choice set is the one that holds
        chosen = [SPOOLMAN_MODE_SYMS[sym] for sym, value in self.syms.items() if value and sym in SPOOLMAN_MODE_SYMS]
        return chosen[-1] if chosen else 'off'

    @property
    def description(self):
        return '%s · Spoolman %s' % (self._description, self.spoolman_mode)

    def __repr__(self):
        return 'Profile(%r)' % (self.name,)


def clone_across_units(name, base, unit_names, description=''):
    """
    Turn a SINGLE-unit profile into a multi-unit one by repeating it per unit.

    A test fixture builder, not a machine: no real printer is two identical BoxTurtles. It
    exists because the honest way to get a multi-unit config is to render one, and the
    alternative that tests reached for instead - deriving a single-unit profile with
    extra_params={'UNIT_NAME': 'unit1', ...} - is quietly WRONG. That injects the names as
    jinja params after the Kconfig was already parsed under unit0's env, so the pins still say
    'unit0:' inside sections named 'unit1': a config wired to the wrong board.

    Deliberately NOT added to PROFILES. Use it when a test needs a multi-unit shape rather than
    a particular machine; use ERCF_VVD when it needs a real one.
    """
    return Profile(
        name,
        units=[UnitProfile(unit, syms=base.syms, index=index)
               for index, unit in enumerate(unit_names)],
        description=description or ('%s repeated across %s'
                                    % (base.name, ', '.join(unit_names))))


# BoxTurtle is the first-milestone profile on purpose: a Type-B machine with selector_type
# VirtualSelector, so there is no carriage to model at all. It exercises 4 gates, multigear
# steppers, an espooler, LEDs, a buffer and entry/exit/shared-exit sensors.
#
# It is NOT true (as this comment used to say) that bootup depends on a VirtualSelector-only
# skip of home_unit. Nothing autohomes at bootup on any of these machines:
# config/base/mmu_parameters.cfg renders startup_home_selector: 0 for EVERY physical selector,
# and mmu_controller.py:386-388 additionally logs-and-continues for an uncalibrated one. Physical
# selectors now home and move filament too - see test_mmu_selector.py.
BOXTURTLE = Profile(
    'boxturtle',
    syms={
        'PARAM_TOOLHEAD_DISPLAY_NAME': 'Stealthburner Clockwork2 Rapido HF',
        'MMU_TYPE_BOX_TURTLE_1_0': True,
        # Match the physical BoxTurtle split explicitly in the simulator:
        # normal loading homes at the shared hub, while crossload/preload uses
        # the independent per-gate exit sensor.
        'CHOICE_GATE_HOMING_ENDSTOP_SHARED_EXIT': True,
        'CHOICE_GATE_PRELOAD_ENDSTOP_EXIT': True,
        'PARAM_GATE_PRELOAD_PARKING_DISTANCE': 10,
        # Keep optional NFC fixtures neutral/safe unless their derived profile
        # explicitly enables neighbor or self-jog behavior. These are harness
        # controls, not changes to the BoxTurtle installer defaults.
        'PARAM_NFC_GATE_JOG_SCAN_WINDOW': '-50, 480',
        'PARAM_NFC_PRELOAD_JOG_SCAN_WINDOW': '0, 480',
        'PARAM_NFC_NEIGHBOR_CHECK': False,
        'PARAM_NFC_GATE_CLEAR_DISTANCE': 0,
        'PARAM_NFC_PRELOAD_CLEAR_DISTANCE': 0,
    },
    description='BoxTurtle 1.0 (4 gates) · buffer · form tip',
    # The per-gate exit is just past each drive, while the shared exit is at
    # the downstream hub. BoxTurtle parks 10 mm beyond the former when
    # preloading and 100 mm before the latter after normal gate homing. Leave
    # 150 mm between them so that retraction parks 50 mm beyond the per-gate
    # exit instead of landing on (and numerically just behind) that switch.
    filament_layout={'mmu_shared_exit': 150.0})

# Stable, deliberately neutral fixture for tests of generic MMU behavior. BoxTurtle's real
# defaults evolve with the machine; motion, NFC-validation and encoder tests should not all
# change meaning whenever that happens. Profile-specific tests and make console continue to
# use BOXTURTLE above, while this fixture preserves the former per-gate homing/parking shape
# and keeps optional NFC arbitration disabled until a test explicitly enables it.
BOXTURTLE_TEST = BOXTURTLE.derive(
    'boxturtle_test',
    syms={
        'CHOICE_GATE_HOMING_ENDSTOP_EXIT': True,
        'CHOICE_GATE_PRELOAD_ENDSTOP_DEFAULT': True,
        'PARAM_GATE_PRELOAD_PARKING_DISTANCE': -100,
        'PARAM_SYNC_GEAR_CURRENT': 50,
        'PARAM_NFC_GATE_JOG_SCAN_WINDOW': '-50, 50',
        'PARAM_NFC_PRELOAD_JOG_SCAN_WINDOW': '-50, 50',
        'PARAM_NFC_NEIGHBOR_CHECK': False,
        'PARAM_NFC_GATE_CLEAR_DISTANCE': 0,
        'PARAM_NFC_PRELOAD_CLEAR_DISTANCE': 0,
    },
    description='Neutral BoxTurtle fixture for generic harness tests')

# BoxTurtle + one COMMON NFC reader serving all gates and the bypass (RC522 over SPI).
#
# MMU_HAS_COMMON_NFC_READER is what gates both the [mmu_nfc_reader NAME] section AND
# the `nfc_reader:` key on [mmu_unit]. Both it and MMU_HAS_PER_GATE_NFC_READERS default
# to n, so MMU_HAS_NFC_READER alone renders NO reader - a reader is opt-in.
#
# History worth keeping: this used to be gated on MMU_HAS_SHARED_NFC_READER, which meant
# "shared across MMU UNITS" and carried `depends on MULTI_UNIT`, making it unreachable on
# a one-unit machine. The section rendered but `nfc_reader:` did not, so the reader was
# orphaned and NFC silently did nothing. The harness caught that; it is now fixed.
NFC_SINGLE = BOXTURTLE_TEST.derive(
    'nfc_single',
    syms={'MMU_HAS_NFC_READER': True, 'MMU_HAS_COMMON_NFC_READER': True},
    description='BoxTurtle 1.0 (4 gates) · NFC shared RC522 · buffer · form tip')

# One reader per gate. This is the profile that exercises the per-gate read/LED path
# and MmuNfcEndstop, and the one that surfaces the mmu_nfc_reader.py:132 crash.
NFC_PER_GATE = BOXTURTLE_TEST.derive(
    'nfc_per_gate',
    syms={'MMU_HAS_NFC_READER': True, 'MMU_HAS_PER_GATE_NFC_READERS': True},
    description='BoxTurtle 1.0 (4 gates) · NFC per-gate RC522 · buffer · form tip')

# Per-gate readers with gate 2 switched OFF at the menuconfig toggle while its reader NAME
# is left behind, which is what a real .mmu_config looks like after someone edits the name
# and later deselects the gate: PARAM_NFC_READER_GATE_2 only hides the prompt, and
# installer/build.py reads the raw user_value regardless of visibility, so the stale name
# survives. The template used to render it anyway - gate 2 got a reader it had been told
# not to have. Deliberately does NOT clear PARAM_NFC_READER_2: clearing it is exactly what
# hides the bug. A sibling of NFC_PER_GATE rather than a change to it, because the neighbor
# and scan suites need all four gates populated.
NFC_PER_GATE_SPARSE = NFC_PER_GATE.derive(
    'nfc_per_gate_sparse',
    syms={'PARAM_NFC_READER_GATE_2': False, 'PARAM_NFC_READER_2': 'unit0_nfc2'},
    description='BoxTurtle 1.0 (4 gates) · NFC per-gate RC522, none on gate 2 · buffer · form tip')

# Per-gate readers with NFC neighbor-field CHECKING switched on (no eviction motion): a tag
# positively registered to a neighboring gate is refused rather than attributed, but nothing
# is jogged. This is the "fast-fail" half of the feature (MmuNfcFieldArbiter), reachable with
# no window/direction configuration at all.
NFC_NEIGHBOR_CHECK = NFC_PER_GATE.derive(
    'nfc_neighbor_check',
    syms={'PARAM_NFC_NEIGHBOR_CHECK': True},
    description='BoxTurtle 1.0 (4 gates) · NFC per-gate RC522, neighbor check · buffer · form tip')

# Per-gate readers with neighbor EVICTION switched on too. The jog is BACKWARD (-40): a
# backward jog is unconditionally legal regardless of gate_homing_endstop (only a FORWARD
# jog is restricted to the per-gate mmu_exit sensor - see _validate_nfc_neighbor_evict_distance),
# so this value works whatever endstop a derived profile happens to use. -40 also has to fit
# inside the negative half of nfc_gate_jog_scan_window (default -50, 50), which it does.
NFC_NEIGHBOR_EVICT = NFC_PER_GATE.derive(
    'nfc_neighbor_evict',
    syms={'PARAM_NFC_NEIGHBOR_EVICT_DISTANCE': '-40'},
    description='BoxTurtle 1.0 (4 gates) · NFC per-gate RC522, neighbor evict · buffer · form tip')

# BoxTurtle + one TD-1 scanner serving every gate on the unit.
#
# TD-1 is the odd one out among the optional features: the scanner is a USB device owned
# by Moonraker's [td1] component, so there are no pins, no bus and no klipper section.
# MMU_HAS_TD1 renders a serial on [mmu_unit] and the capture policy on
# [mmu_unit_parameters]; there is no scan geometry, so that is the whole of the setup.
TD1_SHARED = BOXTURTLE_TEST.derive(
    'td1_shared',
    syms={'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
          'MMU_HAS_TD1': True, 'PARAM_TD1_BOWDEN_DEVICE': 'TD1-0042'},
    description='BoxTurtle 1.0 (4 gates) · TD-1 bowden · buffer · form tip')

# The other topology: a scanner filament never passes through, that you present filament
# to by hand. Its readings are staged as pending for the next gate preloaded, exactly as
# a shared NFC reader's tag is - so it needs no gate assignment at all.
TD1_OFFPATH = BOXTURTLE_TEST.derive(
    'td1_offpath',
    syms={'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
          'MMU_HAS_TD1': True, 'MMU_HAS_OFFPATH_TD1': True,
          'PARAM_TD1_DEVICE': 'TD1-0099'},
    description='BoxTurtle 1.0 (4 gates) · TD-1 off-path · buffer · form tip')

# Both at once, as the NFC readers allow
TD1_BOTH = BOXTURTLE_TEST.derive(
    'td1_both',
    syms={'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
          'MMU_HAS_TD1': True, 'PARAM_TD1_BOWDEN_DEVICE': 'TD1-0042',
          'MMU_HAS_OFFPATH_TD1': True, 'PARAM_TD1_DEVICE': 'TD1-0099'},
    description='BoxTurtle 1.0 (4 gates) · TD-1 bowden + off-path · buffer · form tip')

# One scanner per gate, each gate's its own.
TD1_PER_GATE = BOXTURTLE_TEST.derive(
    'td1_per_gate',
    syms={'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
          'MMU_HAS_TD1': True, 'MMU_HAS_PER_GATE_TD1': True,
          'PARAM_TD1_DEVICE_0': 'TD1-0040', 'PARAM_TD1_DEVICE_1': 'TD1-0041',
          'PARAM_TD1_DEVICE_2': 'TD1-0042', 'PARAM_TD1_DEVICE_3': 'TD1-0043'},
    description='BoxTurtle 1.0 (4 gates) · TD-1 per-gate · buffer · form tip')

# The feature switched on and nothing filled in - what you get by ticking the box in
# menuconfig and moving on. Must render no assignment at all rather than an empty one,
# which klipper rejects at boot.
TD1_UNCONFIGURED = BOXTURTLE_TEST.derive(
    'td1_unconfigured',
    syms={'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
          'MMU_HAS_TD1': True},
    description='BoxTurtle 1.0 (4 gates) · TD-1 enabled, no scanner · buffer · form tip')

# The awkward per-gate layout, with both capture policies on and a non-default measurement
# wait. Gates 0 and 3 share a scanner, and gate 2 is deliberately left without one: the
# per-gate list has to carry a placeholder for that gate so the list index stays the local
# gate number.
#
# Gate 2 keeps a serial ON PURPOSE. Switching a gate's scanner off only hides the prompt
# and kconfig keeps the hidden value, so this is what changing your mind leaves behind -
# the template has to render the entry blank regardless.
TD1_ADVANCED = BOXTURTLE_TEST.derive(
    'td1_advanced',
    syms={'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
          'MMU_HAS_TD1': True, 'MMU_HAS_PER_GATE_TD1': True,
          'PARAM_TD1_DEVICE_0': 'TD1-0042', 'PARAM_TD1_DEVICE_1': 'TD1-0043',
          'PARAM_TD1_DEVICE_GATE_2': False, 'PARAM_TD1_DEVICE_2': 'TD1-0099',
          'PARAM_TD1_DEVICE_3': 'TD1-0042',
          'PARAM_TD1_CAPTURE_TIMEOUT': '8',
          'PARAM_TD1_AUTO_UPDATE': True,
          'PARAM_TD1_CAPTURE_ON_LOAD': True},
    description='BoxTurtle 1.0 (4 gates) · TD-1 per-gate: 2 share, 1 none, auto · buffer · form tip')

# Per-gate readers with the self-jog ratification escalation switched on for MMU_NFC_SCAN,
# independent of neighbor eviction above (nfc_neighbor_evict_distance stays 0 here) - a
# still-detected tag is confirmed/discarded by jogging THIS gate's own filament further off
# park, not a neighbor's. Backward (-40): no window-fit check applies (this is a plain
# jog-and-restore off park, not a re-home), only the same shared-endstop direction rule as
# NFC_NEIGHBOR_EVICT. nfc_preload_clear_distance is left at its default (mirrors this value)
# so preload gets the same escalation for free.
NFC_GATE_CLEAR = NFC_PER_GATE.derive(
    'nfc_gate_clear',
    syms={'PARAM_NFC_GATE_CLEAR_DISTANCE': '-40'},
    description='BoxTurtle 1.0 (4 gates) · NFC per-gate RC522, gate clear · buffer · form tip')

# PN5180 is the second SPI reader type, and the only one needing pins beyond the SPI
# bus: BUSY (how the driver paces every command) and RST (its only recovery route).
# Both are required by the driver, so the template must emit them or config load dies
# with "Option 'busy_pin' ... must be specified".
NFC_PN5180 = BOXTURTLE.derive(
    'nfc_pn5180',
    syms={'MMU_HAS_NFC_READER': True, 'MMU_HAS_COMMON_NFC_READER': True,
          'CHOICE_NFC_READER_TYPE_PN5180': True,
          'PIN_NFC_READER_CS': 'unit0:PA4',
          'PIN_NFC_READER_BUSY': 'unit0:PB0',
          'PIN_NFC_READER_RESET': 'unit0:PB1'},
    description='BoxTurtle 1.0 (4 gates) · NFC shared PN5180 · buffer · form tip')

# Deliberately MIXED: gate 0 is PN5180, gates 1-3 stay RC522. The per-gate params are
# rendered from lists built by symbol-name suffix (installer/build.py:252-268), so a
# type chosen for one gate only is the case where an off-by-one or a missing list entry
# shows up - a uniform-PN5180 profile would not catch it.
NFC_PN5180_PER_GATE = BOXTURTLE.derive(
    'nfc_pn5180_per_gate',
    syms={'MMU_HAS_NFC_READER': True, 'MMU_HAS_PER_GATE_NFC_READERS': True,
          'CHOICE_NFC_READER_TYPE_PN5180_0': True,
          'PIN_NFC_READER_CS_0': 'unit0:PA4',
          'PIN_NFC_READER_BUSY_0': 'unit0:PB0',
          'PIN_NFC_READER_RESET_0': 'unit0:PB1'},
    description='BoxTurtle 1.0 (4 gates) · NFC per-gate PN5180 (gate 0) + RC522 · buffer · form tip')

# PN532 is the first I2C reader type to get a profile at all - before this the whole
# MCU_I2C_from_config path was unrendered and untested. Common reader, hardware bus.
NFC_PN532 = BOXTURTLE.derive(
    'nfc_pn532',
    syms={'MMU_HAS_NFC_READER': True, 'MMU_HAS_COMMON_NFC_READER': True,
          'CHOICE_NFC_READER_TYPE_PN532': True,
          'PARAM_NFC_READER_I2C_BUS': 'i2c1'},
    description='BoxTurtle 1.0 (4 gates) · NFC shared PN532/I2C · buffer · form tip')

# THE POINT OF SOFTWARE I2C. Every PN532 is hardwired to address 0x24 (36), so they
# cannot share a bus. Two gates, two DISTINCT pin pairs, both at 36 - which is only a
# valid config because each pin pair is its own bit-banged bus.
#
# Two gates rather than one on purpose: installer/build.py:252-259 un-groups an indexed
# symbol back to a scalar when only ONE exists under a prefix, so a single-gate profile
# would not render through the (PARAM_..._|d)[i] list form the template uses.
NFC_PN532_SW_I2C = BOXTURTLE.derive(
    'nfc_pn532_sw_i2c',
    syms={'MMU_HAS_NFC_READER': True, 'MMU_HAS_PER_GATE_NFC_READERS': True,
          'CHOICE_NFC_READER_TYPE_PN532_0': True,
          'CHOICE_NFC_READER_I2C_SOFTWARE_0': True,
          'PIN_NFC_READER_I2C_SCL_0': 'unit0:PB8',
          'PIN_NFC_READER_I2C_SDA_0': 'unit0:PB9',
          'CHOICE_NFC_READER_TYPE_PN532_1': True,
          'CHOICE_NFC_READER_I2C_SOFTWARE_1': True,
          'PIN_NFC_READER_I2C_SCL_1': 'unit0:PC4',
          'PIN_NFC_READER_I2C_SDA_1': 'unit0:PC5'},
    description='BoxTurtle 1.0 (4 gates) · NFC per-gate PN532/soft I2C (gates 0-1) + RC522 · buffer')

# PN532 over HSU/UART - the only reader that is NOT MCU-mediated. klippy opens a host
# serial port itself, so the rendered section has no pins at all: just serial + baud.
#
# The template used to dispatch SPI-vs-I2C on reader_type ("is it rc522/pn5180?"), which
# stopped working the moment pn532 gained a second transport - a UART reader would have
# rendered a full I2C block. Dispatch is on PARAM_NFC_READER_INTERFACE now, and this
# profile is what pins that: it is a pn532 that must NOT emit i2c_address.
NFC_PN532_UART = BOXTURTLE.derive(
    'nfc_pn532_uart',
    syms={'MMU_HAS_NFC_READER': True, 'MMU_HAS_COMMON_NFC_READER': True,
          'CHOICE_NFC_READER_TYPE_PN532_UART': True,
          'PARAM_NFC_READER_SERIAL':
              '/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0'},
    description='BoxTurtle 1.0 (4 gates) · NFC shared PN532/UART · buffer · form tip')

# MIXED per-gate, for the same reason NFC_PN5180_PER_GATE is mixed: gate 0 on UART and
# the rest on RC522 is where a missing per-gate list entry shows up. A uniform-UART
# profile would not catch an interface list that silently fell back to a scalar.
#
# Two UART gates would need two USB adapters in reality; one is enough to prove the
# rendering, and the port-uniqueness check has its own unit test.
NFC_PN532_UART_PER_GATE = BOXTURTLE.derive(
    'nfc_pn532_uart_per_gate',
    syms={'MMU_HAS_NFC_READER': True, 'MMU_HAS_PER_GATE_NFC_READERS': True,
          'CHOICE_NFC_READER_TYPE_PN532_UART_0': True,
          'PARAM_NFC_READER_SERIAL_0':
              '/dev/serial/by-id/usb-1a86_USB_Serial-if00-port0'},
    description='BoxTurtle 1.0 (4 gates) · NFC per-gate PN532/UART (gate 0) + RC522 · buffer · form tip')

NFC_PN532_MCU_UART = BOXTURTLE.derive(
    'nfc_pn532_mcu_uart',
    syms={'MMU_HAS_NFC_READER': True, 'MMU_HAS_COMMON_NFC_READER': True,
          'CHOICE_NFC_READER_TYPE_PN532_MCU_UART': True,
          'PARAM_NFC_READER_UART_MCU': 'rfid',
          'PARAM_NFC_READER_UART_CHANNEL': 0},
    description='BoxTurtle + common PN532 on an externally defined UART bridge MCU')

# Keep the bridge MCU outside the generated config, just as a user would. These
# profiles cover real template generation; transport/driver boot is tested with
# a reactive MCU in test_mmu_nfc_mcu_uart.py, not a nonexistent bridge firmware.
NFC_PN532_MCU_UART_PER_GATE = BOXTURTLE.derive(
    'nfc_pn532_mcu_uart_per_gate',
    syms=dict({'MMU_HAS_NFC_READER': True, 'MMU_HAS_PER_GATE_NFC_READERS': True},
              **{'CHOICE_NFC_READER_TYPE_PN532_MCU_UART_%d' % i: True
                 for i in range(4)}),
    description='BoxTurtle + four PN532 readers on the four channels of one UART HUB')

# PN532 over SPI: a chip whose DEFAULT transport is i2c, on the SPI branch of the
# template. RC522/PN5180 get away without an `interface:` key because spi is their
# default; a pn532 does not, and without it klippy quietly builds an I2C reader and
# then rejects the leftover cs_pin.
NFC_PN532_SPI = BOXTURTLE.derive(
    'nfc_pn532_spi',
    syms={'MMU_HAS_NFC_READER': True, 'MMU_HAS_COMMON_NFC_READER': True,
          'CHOICE_NFC_READER_TYPE_PN532_SPI': True,
          'PIN_NFC_READER_CS': 'unit0:PA4'},
    description='BoxTurtle 1.0 (4 gates) · NFC shared PN532/SPI · buffer · form tip')

# Mixed per-gate, for the same reason as NFC_PN532_UART_PER_GATE: gate 0 PN532/SPI
# beside RC522 gates is where the interface key must appear on exactly one gate.
NFC_PN532_SPI_PER_GATE = BOXTURTLE.derive(
    'nfc_pn532_spi_per_gate',
    syms={'MMU_HAS_NFC_READER': True, 'MMU_HAS_PER_GATE_NFC_READERS': True,
          'CHOICE_NFC_READER_TYPE_PN532_SPI_0': True,
          'PIN_NFC_READER_CS_0': 'unit0:PA4'},
    description='BoxTurtle 1.0 (4 gates) · NFC per-gate PN532/SPI (gate 0) + RC522 · buffer · form tip')

# The round-trip profile: per-gate NFC + Spoolman in a WRITABLE mode + auto-create
# + deep read. All four are needed or the interesting paths gate themselves off:
#   spoolman_support defaults to 'off' (mmu_machine_parameters.py), and MMU_GATE_MAP
#     refuses NEXT_SPOOLID in 'pull' mode, so 'push' is the mode to test
#   spoolman_nfc_auto_create gates the create-from-tag path
#   nfc_deep_read (per-unit) gates whether tag metadata is applied at all, and
#     nfc_auto_create_enabled() is deep_read AND auto_create AND writable
NFC_SPOOLMAN = NFC_PER_GATE.derive(
    'nfc_spoolman',
    syms={
        'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
        'PARAM_SPOOLMAN_NFC_AUTO_CREATE': True,
        'PARAM_NFC_DEEP_READ': True,
    },
    description='BoxTurtle 1.0 (4 gates) · NFC per-gate RC522, auto-create · buffer · form tip')

# Same but with a unit-level (non-per-gate) reader, for the shared-reader pending
# spool_id flow. NOTE: the reader is currently orphaned by a template bug (see
# test_mmu_nfc.TestSingleReaderWiring), so tests needing a live shared reader inject
# through _MMU_TEST NFC_READ=1 instead, which bypasses the reader layer by design.
NFC_SPOOLMAN_SHARED = NFC_SINGLE.derive(
    'nfc_spoolman_shared',
    syms={
        'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
        'PARAM_SPOOLMAN_NFC_AUTO_CREATE': True,
        'PARAM_NFC_DEEP_READ': True,
    },
    description='BoxTurtle 1.0 (4 gates) · NFC shared RC522, auto-create · buffer · form tip')

# Tradrack: a second real machine, and importantly a PHYSICAL selector
# (LinearServoSelector) rather than BoxTurtle's VirtualSelector - so the tests are not all
# shaped around one selector type.
TRADRACK = Profile(
    'tradrack',
    syms={
        'PARAM_TOOLHEAD_DISPLAY_NAME': 'A4T WWBMG Dragon HF MZE',
        'MMU_TYPE_TRADRACK_1_0': True,
        # The one profile where Spoolman decides what is in each gate
        'CHOICE_SPOOLMAN_SUPPORT_PULL': True,
    },
    description='Tradrack 1.0 (10 gates) · form tip')

TRADRACK_ENCODER = TRADRACK.derive(
    'tradrack_encoder',
    syms={
        'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
        'MOD_BINKY': True,
        'MMU_HAS_ENCODER': True,
        # Binky occupies the board's shared-exit connector; wire that switch to the printer MCU.
        'PIN_SHARED_EXIT_SENSOR': '^mcu:PA6',
        'CHOICE_GATE_HOMING_ENDSTOP_SHARED_EXIT': True,
    },
    filament_layout={'mmu_shared_exit': 10.0, 'mmu_encoder': 41.0},
    description='Tradrack 1.0 (10 gates) · encoder · form tip')

# 3MS has no Bowden move: each gate feeds directly to the extruder-entry sensor. This
# exercises MmuSensorManager's alias from that sensor to mmu_shared_exit, which lets the
# otherwise generic gate-loading code use the toolhead sensor as its homing point.
THREE_MS = Profile(
    '3ms',
    syms={
        'PARAM_TOOLHEAD_DISPLAY_NAME': 'AntHead WWG2 Revo Voron',
        'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
        'MMU_TYPE_3MS_1_0': True,
        'BOARD_TYPE_MMB_2_0': True,
        'PIN_EXTRUDER_SENSOR': 'mcu:PA7',
    },
    description='3MS 1.0 (4 gates) · form tip',
    # The console presents filament at -40 mm and 3MS parks 250 mm behind its
    # extruder-entry datum. Put that datum at +210 mm so preload/load can reach it
    # within gate_homing_max and unload returns to the exact presented position.
    # The gears are 8 mm downstream of that sensor.
    filament_layout={
        'extruder_entry': 218.0,
        'extruder': 210.0,
        'filament_compression': 210.0,
    })

# 3D Chameleon: the ONLY profile with a RotarySelector, and the only machine where selecting a
# gate is not a bijection with a carriage position. There is one gear motor for all four gates,
# reversed on half of them (selector_gate_directions), and no servo - so "release the filament"
# is expressed as "drive the carriage to the offset of the OPPOSING gate"
# (selector_release_gates, [2, 3, 0, 1]). Nothing else in the harness exercises either idea, and
# the AttributeError at mmu_rotary_selector.py:229 sat in the release path until this profile
# reached it. See TestRotarySelector in test_mmu_selector.py.
#
# THREE SYMBOLS SET BEYOND THE MACHINE TYPE, all because the vendor Kconfig leaves them open and
# a real user would have to answer them at menuconfig:
#
#   BOARD_TYPE_MMB_2_0        Kconfig.3d_chameleon sets no board default (unlike box_turtle,
#       tradrack and emu, which each default one), so the choice falls to BOARD_TYPE_OTHER and
#       every pin renders empty - config load dies on "Invalid pin description ''". MMB 2.0 is
#       tradrack's own default and supplies the gear stepper and a selector stepper WITH an
#       endstop. Note that boards/Kconfig.chameleon_x5_1, despite
#       the name, is a QuattroBox per-gate board with four gear steppers and no selector pins.
#   MMU_HAS_SENSOR_SHARED_EXIT  The type ships no sensor and no encoder, which leaves the gate
#       homing choice on CHOICE_GATE_HOMING_ENDSTOP_NONE and renders gate_homing_endstop as ''
#       - a state Kconfig.endstops:129 itself calls "actually a config error", and which fails
#       as "Choice '' for option 'gate_homing_endstop' is not a valid choice". A single sensor
#       at the combiner exit is the shape of the machine (four gates, one output path) and the
#       cheapest honest answer; it is also what tradrack selects.
#   PIN_SHARED_EXIT_SENSOR  MMB 2.0's shared exit header (PA15) is the selector endstop on a
#       machine with a selector stepper, so the board leaves the sensor unassigned. PC7 is the
#       entry-0 header, which only a multigear MMU uses.
#
# filament_always_gripped renders 0 (no vendor override, and DEF_PROFILE's default is False in
# mmu_unit.py:97), which is what puts the lazy-grip release path in play at all. That is not
# unique - tradrack and ercf_vvd's ERCF unit render 0 too - but on those it means a servo lift.
CHAMELEON = Profile(
    'chameleon',
    syms={'PARAM_TOOLHEAD_DISPLAY_NAME': 'Diploduct BMG Ender 3 V2',
          'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
          'MMU_TYPE_3D_CHAMELEON_1_0': True,
          'BOARD_TYPE_MMB_2_0': True,
          'MMU_HAS_SENSOR_SHARED_EXIT': True,
          'PIN_SHARED_EXIT_SENSOR': '^unit0:PC7'},
    description='3D Chameleon 1.0 (4 gates) · form tip')

# HTLF: the second RotarySelector, and the one whose gates run the other way. Gate 0's cam lobe
# is the FARTHEST from home (AFC_HTLF.calculate_lobe_movement), so its CAD gate width is
# negative and every "the last gate is the far one" assumption in the rotary selector shows up
# here and nowhere on a Chameleon. ERB v2 is the board HTLF ships with, and its gear dir_pin
# default is inverted ('!') - the pin the per-gate gear direction must be applied ON TOP OF,
# rather than replace. The shared exit sensor is the same honest gate-homing answer Chameleon
# needs, for the same reason: the type selects no sensor of its own.
HTLF = Profile(
    'htlf',
    syms={'PARAM_TOOLHEAD_DISPLAY_NAME': 'XOL Metrix Sherpa Mini CNC Rapido 1 UHF',
          'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
          'MMU_TYPE_HTLF_1_0': True,
          'BOARD_TYPE_ERB_2': True,
          'MMU_HAS_SENSOR_SHARED_EXIT': True},
    description='HTLF 1.0 (4 gates) · form tip')

# PicoMMU and MMX are the two shipped ServoSelector machines. Like Chameleon, neither
# chooses a controller board or a gate-homing sensor on its own, so the harness supplies
# the same complete, ordinary setup a user must choose in menuconfig.
PICO_MMU = Profile(
    'pico_mmu',
    syms={'PARAM_TOOLHEAD_DISPLAY_NAME': 'E34M1 Sherpa Mini Alps v6',
          'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
          'MMU_TYPE_PICO_MMU_1_0': True,
          'BOARD_TYPE_MMB_2_0': True,
          'MMU_HAS_SENSOR_SHARED_EXIT': True},
    description='PicoMMU 1.0 (4 gates) · form tip')

MMX = Profile(
    'mmx',
    syms={'PARAM_TOOLHEAD_DISPLAY_NAME': 'Ender3 V3 KE',
          'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
          'MMU_TYPE_MMX_1_0': True,
          'BOARD_TYPE_MMB_2_0': True,
          'MMU_HAS_SENSOR_SHARED_EXIT': True},
    description='MMX 1.0 (4 gates) · form tip')

# KMS with its ordinary defaults. OPTION_KMS_BUFFER is deliberately not set here: the
# machine type implies it, and that default enables the four per-gate mmu_exit sensors.
# Keeping gate/preload symbols out of the profile makes this useful for console experiments
# that switch gate_preload_endstop to none at runtime with MMU_TEST_CONFIG. Jabberwocky is
# simply the randomly selected toolhead requested for this fixture.
KMS = Profile(
    'kms',
    syms={'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
          'MMU_TYPE_KMS_1_0': True,
          'TOOLHEAD_TYPE_JABBERWOCKY': True},
    description='KMS 1.0 (4 gates) · encoder · buffer · form tip')

# Night Owl at its shipped 2 gates on the OwlFC-Mini, with what a user adds to it: a common
# PN532 reader, a TD-1 in the shared bowden, an enclosure heater and an AHT2X environment
# sensor, which reports the humidity a drying cycle works to.
#
# The OwlFC-Mini has no heater output, thermistor input or I2C header, and Happy Hare does
# not create heater objects, so the [heater_generic] is what the user would hand-write in the
# misc hardware section, on the board's two spare switch inputs.
NIGHT_OWL = Profile(
    'night_owl',
    syms={
        'PARAM_TOOLHEAD_DISPLAY_NAME': 'Stealthburner G2E Dragon HF',
        'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
        'MMU_TYPE_NIGHT_OWL_1_0': True,
        'MMU_HAS_NFC_READER': True,
        'MMU_HAS_COMMON_NFC_READER': True,
        'CHOICE_NFC_READER_TYPE_PN532': True,
        'PARAM_NFC_READER_I2C_BUS': 'i2c1',
        'MMU_HAS_TD1': True,
        'PARAM_TD1_BOWDEN_DEVICE': 'TD1-OWL',
        'MMU_HAS_HEATER': True,
        'MMU_HAS_ENVIRONMENT_SENSOR': True,
        'PARAM_FILAMENT_HEATER': 'unit0_heater',
    },
    extra_params={'PARAM_MISC_HARDWARE': """[heater_generic unit0_heater]
heater_pin: unit0:PB10
sensor_type: Generic 3950
sensor_pin: unit0:PB2
control: watermark
min_temp: 0
max_temp: 70
"""},
    description='Night Owl 1.0 (2 gates) · NFC shared PN532 · TD-1 bowden · buffer · form tip')

# Night Owl with every optional environment feature at once: the reader, TD-1, heater and
# environment sensor above, plus a managed fan following that sensor. Not a practical machine
# (the OwlFC-Mini's fan header is always on, so the fan pin here is an MCU pin the board does
# not break out); it exists to show how a UI copes with a small unit that reports everything.
NIGHT_OWL_FAN = NIGHT_OWL.derive(
    'night_owl_fan',
    syms={'MMU_HAS_FANS': True, 'PIN_FAN': 'unit0:PA1'},
    description='Night Owl 1.0 (2 gates) + fan · NFC shared PN532 · TD-1 bowden · buffer · form tip')

# QIDI Box at its shipped defaults: fixed STM32F401xC controller, four hardware-current-
# controlled gear drivers, shared hub endstop, the buffer hub's tension feedback, the dryer
# heater and environment sensor, and the default Q2 toolhead with its cutter and an
# extruder-entry sensor on the separate THR toolhead MCU.
QIDI = Profile(
    'qidi',
    syms={
        'PARAM_TOOLHEAD_DISPLAY_NAME': 'QIDI Q1 Pro',
        'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
        'MMU_TYPE_QIDI_BOX_1_0': True,
    },
    description='QIDI Box 1.0 (4 gates) · NFC per-pair RC522 · buffer · cut tip',
    # Keep a compact simulated internal leg and ~750 mm hub-to-extruder leg.
    # Preload uses the production homing limit to find the shared hub sensor,
    # then retracts to park clear of the shared path.
    # The gear turns the spool to scan its tag, retracting up to 480 mm from the
    # hub, so the entry switch has to sit further upstream than that.
    filament_layout={
        'mmu_pre_gate': -400.0,
        'mmu_entry': -400.0,
        'mmu_shared_exit': 150.0,
        'extruder_entry': 900.0,
        'filament_compression': 900.0,
    })

# QIDI Box on a QIDI Plus4, with the Plus4 toolhead preset left at its defaults: the
# extruder-entry sensor is the hall-effect filament width sensor on the toolhead MCU
# (MmuHallEndstop over two ADC pins, driven by the harness from filament position), the
# cutter blade sits before the extruder gears, and the Plus4 hub's filament motion sensor
# on PB0 is the encoder (no buffer).
QIDI_PLUS4 = Profile(
    'qidi_plus4',
    syms={
        'MMU_TYPE_QIDI_BOX_1_0': True,
        'TOOLHEAD_TYPE_QIDI_PLUS4': True,
    },
    description='QIDI Box 1.0 (4 gates), Plus4 · NFC per-pair RC522 · encoder · cut tip before extruder',
    # Same compact internal leg and ~750 mm hub-to-extruder leg as the qidi profile. The
    # motion sensor is in the hub, so the encoder sits at the shared exit. The hall sensor
    # sits where it was measured on a real Plus4, 24 mm above the gears, rather than where
    # the config's toolhead_entry_to_extruder says, so a wrong config value shows.
    filament_layout={
        'mmu_shared_exit': 150.0,
        'mmu_encoder': 150.0,
        'extruder_entry': 900.0,
        'extruder': 900.0 - 24.0,
    })

# The Plus4 machine with an encoder on every gate instead of the hub's motion sensor: four
# wheels on spare Box inputs, each ahead of the point where the gates merge. Per-gate
# encoders as menuconfig generates them, on a machine that also has the hall sensor.
QIDI_PLUS4_ENCODER_PER_GATE = QIDI_PLUS4.derive(
    'qidi_plus4_encoder_per_gate',
    syms={
        'MMU_HAS_PER_GATE_ENCODERS': True,
        'PIN_ENCODER_0': 'unit0:PA1',
        'PIN_ENCODER_1': 'unit0:PA2',
        'PIN_ENCODER_2': 'unit0:PA3',
        'PIN_ENCODER_3': 'unit0:PA4',
    },
    description='QIDI Box 1.0 (4 gates), Plus4 · NFC RC522 · encoder per gate · cut tip before extruder',
    filament_layout={
        'mmu_shared_exit': 150.0,
        'mmu_encoder': 100.0,
        'extruder_entry': 900.0,
        'extruder': 900.0 - 24.0,
    })

# QuattroBox v2 on its Chameleon X5 board, which supplies nearly everything as defaults: eject
# buttons, a Binky encoder at the hub, a proportional buffer on the T2 port, the heater on HEAT0
# averaging two Generic 3950 (100K NTC, beta 3950) thermistors, a Chamber BME280 as the
# environment sensor and an Outside BME280 as misc hardware, plus vent servo and fans.
#
# Set beyond the machine type:
#   CHOICE_ENCODER_TYPE_BINKY_12  the current default, pinned so the profile keeps its meaning
#   PSF buffer                    OPTION_PSF_BUFFER exists only for EMU, so its effect (tension
#                                 resting state, 16 mm range) is spelled out here
#   PN532 on i2c1                 one common reader for every gate on the X5's I2C_0 header; the
#                                 board has no free pins for an SPI reader
#   TD-1 in the shared bowden     one scanner serving every gate
QUATTROBOX_V2 = Profile(
    'quattrobox_v2',
    syms={
        'PARAM_TOOLHEAD_DISPLAY_NAME': 'Afterburner Clockwork Dragon HF',
        'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
        'MMU_FAMILY_QUATTRO_BOX': True,
        'MMU_TYPE_QUATTRO_BOX_2_0': True,
        'CHOICE_ENCODER_TYPE_BINKY_12': True,
        'CHOICE_BUFFER_SPRING_STATE_TENSION': True,
        'PARAM_BUFFER_RANGE': 16,
        'PARAM_BUFFER_MAXRANGE': 16,
        'MMU_HAS_NFC_READER': True,
        'MMU_HAS_COMMON_NFC_READER': True,
        'CHOICE_NFC_READER_TYPE_PN532': True,
        'MMU_HAS_TD1': True,
        'PARAM_TD1_BOWDEN_DEVICE': 'TD1-QB2',
    },
    description='QuattroBox 2.0 (4 gates) · NFC shared PN532 · TD-1 bowden · encoder · analog buffer',
    # Preload parks 10 mm past the per-gate exit and gate parking is 30 mm before the hub, so
    # the hub needs the same clearance as BoxTurtle's. gate_endstop_to_encoder is 0: the
    # encoder sits at the hub.
    filament_layout={'mmu_shared_exit': 150.0, 'mmu_encoder': 150.0})

# EMU: 5 gates, and one of the two shipped profiles (with QuattroBox v2) that bring a
# PROPORTIONAL (analog) buffer sensor with them. It is the profile that exercises
# MmuAdcHelper's ADC compat shim for real, and the virtual compression/tension sensors
# derived from an analog reading rather than from switches.
#
# NOTE this is 5 gates on ONE unit. Genuine multi-unit needs F_MULTI_UNIT plus per-unit
# Kconfig loading (installer/build.py:481-491), which cfg.py deliberately bypasses - so
# multi-unit remains uncovered.
# The toolhead's whole path at a toolchange: tip cut against the pin, then a purge and wipe
QIDI_BLOBIFIER = QIDI.derive(
    'qidi_blobifier',
    syms={
        'MMU_HAS_BLOBIFIER': True,
        'PIN_BLOBIFIER_SERVO': 'PA1',
        'PIN_BLOBIFIER_BUCKET_SWITCH': '^PA2',
        # Simulator geometry: retract to 2.5mm short of the blade (55mm) for a quicker purge
        'VAR_CUT_TIP_RETRACT_LENGTH': 52.5,
    },
    description='QIDI Box 1.0 (4 gates) · NFC per-pair RC522 · buffer · cut tip · Blobifier purge')

EMU = Profile(
    'emu',
    syms={'PARAM_TOOLHEAD_DISPLAY_NAME': 'AntHead WWBMG Rapido 2 HF',
          'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
          'MMU_TYPE_EMU_1_0': True, 'MMU_HAS_HEATER': True},
    description='EMU 1.0 (5 gates) · analog buffer · form tip')

# The alternate EMU wiring: all five per-gate MCUs are EBB36/42 gen1 boards, with a
# single five-pixel exit chain attached to gate 0's EBB.  Keep the LED map explicit:
# EMU's vendor defaults describe the SLB's separate box/exit chains, while this fixture
# deliberately exercises the valid arrangement where one per-gate MCU drives the LEDs
# for the whole unit.
EMU_EBB = EMU.derive(
    'emu_ebb',
    syms={
        'BOARD_TYPE_EBB_GEN1': True,
        'PARAM_CHAIN_COUNT': 5,
        'PARAM_ENTRY_LEDS': '',
        'PARAM_EXIT_LEDS': 'neopixel:_unit0_gate0_leds (1-5)',
    },
    description='EMU 1.0 (5 gates) on EBB gen1 boards · analog buffer · form tip')

# EMB-C is a single CAN MCU with up to five independently driven EMU gates.
# Unlike SLB and EBB, it shares one MCU while retaining one five-pixel LED
# chain and one Front Button PCB eject input for each configured gate.
EMU_EMB_C = EMU.derive(
    'emu_emb_c',
    syms={
        'MMU_HAS_PER_GATE_MCU': False,
        'BOARD_TYPE_EMB_C': True,
    },
    description='EMU 1.0 (5 gates) on one EMB-C board · analog buffer · form tip')

# BoxTurtle plus an encoder, homing to it instead of to the gate switch. KMS also ships an
# encoder, but its exit sensors win the default homing choice, so _home_to_gate's encoder branch
# (extras/mmu/mmu_filament_movement.py:206-231) is a completely different algorithm from
# the endstop branch: it does not home at all, it makes a fixed-length move and asks
# whether the filament MOVED. Nothing else covers it.
#
# Unlike the proportional-buffer attempt described below, adding an encoder is safe:
# [mmu_encoder] has a real default for every dependent parameter (resolution 0.979,
# desired_headroom, the sample counts), so the section renders complete. That is the
# test for whether hand-enabling a feature is legitimate - render it and read the
# section, do not assume.
ENCODER = BOXTURTLE_TEST.derive(
    'encoder',
    syms={
        'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
        'MMU_HAS_ENCODER': True,
        'PIN_ENCODER': 'unit0:PA6',
        'CHOICE_GATE_HOMING_ENDSTOP_ENCODER': True,
    },
    description='BoxTurtle 1.0 (4 gates) · encoder · buffer · form tip')

# BoxTurtle + an analog wheel sensor as the encoder (MmuAnalogCounter): analog_pin instead of
# encoder_pin. Homing keeps the base fixture's per-gate exit sensors, since an analog encoder
# counts on the host and can't stop a homing move. Test-only.
ENCODER_ANALOG = BOXTURTLE_TEST.derive(
    'encoder_analog',
    syms={
        'MMU_HAS_ENCODER': True,
        'CHOICE_ENCODER_TYPE_ANALOG': True,
        'PIN_ENCODER_ANALOG': 'unit0:PC0',
    },
    description='BoxTurtle + an analog wheel sensor as the encoder')

# Two BoxTurtles where unit1 shares unit0's encoder AND buffer through the "Use shared ...?"
# flags. An owner's section is named after its unit by default, so the sharer names unit0
# and renders neither section of its own.
#
# gate_endstop_to_encoder is a per-unit distance, so unit1 sets its own (25) rather than the
# 10 unit0 gets by default.
#
# A test fixture, not a machine anyone would run, so - like the buffer and dual-extruder
# variants - it is deliberately absent from the registry and the console picker.
# PB7 rather than the ENCODER profile's PA6, which that profile spends on an espooler pin;
# the fake klipper does not care about a double-booked pin, but a fixture that claims to
# model a real machine should not carry one.
SHARED_ENCODER = Profile(
    'shared_encoder',
    units=[
        UnitProfile('unit0', index=0, syms=dict(
            ENCODER.syms, PIN_ENCODER='unit0:PB7')),
        UnitProfile('unit1', index=1, syms=dict(
            {k: v for k, v in ENCODER.syms.items() if k != 'PIN_ENCODER'},
            MMU_SHARED_ENCODER=True,
            PARAM_ENCODER_NAME='unit0',
            MMU_SHARED_SYNC_FEEDBACK_BUFFER=True,
            PARAM_SYNC_FEEDBACK_BUFFER_NAME='unit0',
            PARAM_GATE_ENDSTOP_TO_ENCODER=25)),
    ],
    description="two BoxTurtles, unit1 sharing unit0's encoder and buffer")

# Two encoder-only units sharing one [mmu_encoder] (the [mmu_unit] `encoder` key is
# shareable). No buffers, so flowguard_active is a pure encoder flag. unit1 shares unit0's
# encoder via MMU_SHARED_ENCODER, so only unit0 renders a section. Gates home to the encoder
# and the toolhead has entry and toolhead sensors so the profile can load, and therefore run
# toolchanges in a print.
ENCODER_SHARED = Profile(
    'encoder_shared',
    syms={
        'MMU_HAS_SENSOR_TOOLHEAD': True,
        'MMU_HAS_SENSOR_EXTRUDER': True,
        'PIN_TOOLHEAD_SENSOR': 'PG13',
        'PIN_EXTRUDER_SENSOR': 'PG14',
    },
    units=[
        UnitProfile('unit0', index=0, syms={
            'MMU_TYPE_TRADRACK_1_0': True,
            'MMU_HAS_ENCODER': True,
            'PIN_ENCODER': 'mcu:PA6',
            'BOOL_FLOWGUARD_ENCODER_MODE': True,        # mode 2 (auto), as shipped
            'CHOICE_GATE_HOMING_ENDSTOP_ENCODER': True,
        }),
        UnitProfile('unit1', index=1, syms={
            'MMU_TYPE_TRADRACK_1_0': True,
            'MMU_HAS_ENCODER': True,
            'MMU_SHARED_ENCODER': True,
            'PARAM_ENCODER_NAME': 'unit0',
            'BOOL_FLOWGUARD_ENCODER_MODE': True,
            'CHOICE_GATE_HOMING_ENDSTOP_ENCODER': True,
        }),
    ],
    description='Tradrack x2, encoder-only, both units on one shared encoder')

# NOTE on ADC coverage: `emu` brings a proportional sensor with its machine type and is the
# shipped profile used to exercise that path. MmuAdcHelper's compat shim is covered directly
# by test_mmu_adc_compat.py.
# The only MULTI-UNIT profile, and a transcription of a REAL machine rather than a
# combination assembled to hit features. Two genuinely different units on one printer:
#
#   unit0  ERCF 1.1sb on ERB v1   9 gates  LinearServoSelector  encoder gate homing
#   unit1  ViViD 1.0 on ViViD 1.0 4 gates  IndexedSelector      mmu_exit gate homing
#
# 13 gates in total, which is the point of PARAM_TOTAL_NUM_GATES being a cross-unit sum.
# Beyond the real machine it has a toolhead cutter and entry sensors on every gate, so the
# console's default exercises tip cutting and entry-sensor gate status on both units.
#
# What ONLY this profile covers:
#   - two units at all: per-unit Kconfig parses, contiguous gate numbering (unit1 owns
#     gates 9-12), and sensors qualified per unit
#   - IndexedSelector, a third selector class - and one that self-calibrates and
#     self-homes at handle_ready (mmu_indexed_selector.py:137-140)
#   - a common reader coexisting with a per-gate list, on DIFFERENT units. unit0 has a
#     shared PN532 (nfc_reader='unit0_nfc') through the generic wiring prompts; unit1's
#     CUSTOM_NFC_READER_SETUP hides that menu entirely and hand-writes two custom readers
#     instead (boards/custom/Kconfig.vvd), one per adjacent gate pair, so nfc_readers
#     renders DENSE - 'unit1_nfc01, unit1_nfc01, unit1_nfc23, unit1_nfc23' - with no
#     common reader of its own (nfc_reader is blank).
#   - a machine whose filament_heater must resolve, i.e. the heater_generic fake
#   - LEDs on a chain declared OUTSIDE Happy Hare's own config (unit0 points at
#     'neopixel:cabinet_leds' from the user's printer.cfg - see bootstrap.PRINTER_STUB)
#
# TRANSCRIPTION RULES, learned the hard way - see the omit list below. Only symbols the
# user actually CHOSE are set here; everything else is left to Kconfig's select/imply/
# default chains, which is the whole reason profiles are symbol sets and not saved .cfg
# files. Notably absent, and deliberately:
#
#   MULTI_UNIT / MULTI_UNIT_ENTRY_POINT / MMU_UNITS
#       No prompt (Kconfig:146-162) - env-driven. Supplying `units` below IS the
#       declaration; cfg.py sets the env and MMU_UNITS derives from the joined names.
#   PREFERS_CHOICE_GATE_HOMING_ENDSTOP_ENCODER
#       No prompt, and unnecessary: Kconfig.ercf:9 selects MMU_HAS_ENCODER at family
#       level and :26 implies the preference, so gate_homing_endstop lands on 'encoder'
#       with nothing set. Verified by rendering.
#   CUSTOM_LED_SETUP / CUSTOM_ENVIRONMENT_SENSOR_SETUP / CUSTOM_HEATER_SETUP
#       No prompt; derived from MMU_TYPE_VVD_1_0. They suppress the generic template
#       blocks so the board's own PARAM_MISC_HARDWARE text wins.
#   CHOICE_MMU_SERIAL_DEVICE_USB_... / CHOICE_BUFFER_SERIAL_DEVICE_...
#       Kconfig:112-116 builds these symbol NAMES by shelling out to
#       `ls /dev/serial/by-id/*`, so on a host with no MMU plugged in they do not exist
#       and setting one raises KeyError. Harmless to omit: the choice falls back to
#       ..._OTHER and the harness fakes every [mcu] while ignoring the transport
#       (klippy_root/mcu.py:44-48).
ERCF_VVD = Profile(
    'ercf_vvd',
    syms={
        # Printer-level, shared by both units. MMU_HAS_SENSOR_TOOLHEAD/_EXTRUDER are read
        # back off this parse and handed down to each unit as env, mirroring
        # install.sh:424-426.
        'MMU_HAS_SENSOR_TOOLHEAD': True,
        'MMU_HAS_SENSOR_EXTRUDER': True,
        'PIN_TOOLHEAD_SENSOR': 'PG13',
        'PIN_EXTRUDER_SENSOR': 'PG14',
        'TOOLHEAD_TYPE_STEALTHBURNER_CLOCKWORK2_REVO_VORON': True,
        # Defaults the tip choice to cutting, so form_tip_macro renders _MMU_CUT_TIP
        'MMU_HAS_TOOLHEAD_CUTTER': True,
        'PARAM_ENDLESS_SPOOL_ENABLED': True,
        # Spoolman READONLY, with auto-create on. Readonly rather than off so a UID->spool
        # lookup is actually dispatched on an NFC read (mmu_controller.py:3284 gates that on
        # spoolman_support != off) - which is what the console is for. Readonly rather than
        # push/pull because it is the mode that still lets nfc_auto_create_enabled() (deep_read
        # AND auto_create AND WRITABLE) come out False, so the guard is exercised rather than
        # the happy path. NFC_SPOOLMAN covers push.
        'CHOICE_SPOOLMAN_SUPPORT_RO': True,
        'PARAM_SPOOLMAN_NFC_AUTO_CREATE': True,
        # Longer than the 20s default: this is the window to walk from the bench
        # scanner/reader to the printer and preload a gate
        'PARAM_SPOOLMAN_PENDING_ID_TIMEOUT': 30,
        'CHOICE_LOG_FILE_LEVEL_TRACE': True,
        # Both default y (macro_vars/Kconfig.software:30,41); turned off on this machine, so
        # mmu_macro_vars.cfg gets check_gates/load_initial_tool = False at print start.
        'BOOL_SOFTWARE_CHECK_GATES': False,
        'BOOL_SOFTWARE_LOAD_INITIAL_TOOL': False,
    },
    units=[
        # ERCF 1.1 with the Springy + Binky mods. Those two are NOT cosmetic: together they
        # set PARAM_VERSION to '1.1sb' and switch the encoder from TCRT5000 to Binky-8
        # (Kconfig.ercf:157-162, :198-199), taking encoder resolution 0.7059 -> 0.979.
        UnitProfile('unit0', index=0, syms={
            'MMU_FAMILY_ERCF': True,     # MMU_TYPE_ERCF_1_1 is in a choice nested under it
            'MMU_TYPE_ERCF_1_1': True,
            'BOARD_TYPE_ERB_1': True,
            'MOD_BINKY': True,
            'MOD_SPRINGY': True,
            # Set EXPLICITLY, and not redundantly: this machine has a Binky-12 wheel
            # (resolution 0.979), but ERCF 1.1 + MOD_BINKY now defaults the choice to
            # Binky-8 (Kconfig.ercf:198) for a resolution of 1.469 - a 50% difference. The
            # generic default at Kconfig.encoder:67 is still Binky-12, which is what this
            # machine's stored config recorded. Pinning it keeps the profile faithful to the
            # hardware rather than to whichever default currently wins.
            'CHOICE_ENCODER_TYPE_BINKY_12': True,
            'PARAM_HAS_BYPASS': True,
            # ERCF 1.1 does not imply entry sensors; ERB v1 supplies the nine pins
            'MMU_HAS_SENSOR_ENTRY': True,
            'SERVO_TYPE_SAVOX_SH0255MG': True,
            'PARAM_SERVO_MAX_ANGLE': 180,
            # ALL FOUR segments, so the console exercises every LED effect path.
            #
            # exit stays on 'cabinet_leds', an external chain Happy Hare does not declare
            # (see PRINTER_STUB) - that combination is the point of it. The other three go
            # on '_unit0_leds', the chain the template already emits on PIN_NEOPIXEL
            # (unit0:gpio21, boards/Kconfig.erb_1:70) because ERCF does not set
            # CUSTOM_LED_SETUP. Nothing referenced it before, so it was dead config on a
            # perfectly good fake pin. PARAM_CHAIN_COUNT defaults to PARAM_NUM_GATES = 9
            # (Kconfig.leds:103-107); 16 covers entry 9 + status 4 + logo 3.
            #
            # 9 entry and 9 exit LEDs over 9 gates satisfy mmu_leds.py:101-102's
            # num_leds % num_gates == 0; status and logo are unconstrained.
            'MMU_HAS_LEDS': True,
            'PARAM_CHAIN_COUNT': 16,
            'PARAM_EXIT_LEDS': 'neopixel:cabinet_leds (1-9)',
            'PARAM_ENTRY_LEDS': 'neopixel:_unit0_leds (1-9)',
            'PARAM_STATUS_LEDS': 'neopixel:_unit0_leds (10-13)',
            'PARAM_LOGO_LEDS': 'neopixel:_unit0_leds (14-16)',
            'CHOICE_EXTRUDER_HOMING_ENDSTOP_ENCODER': True,
            # A shared PN532 over host serial - the only NFC transport that is not
            # MCU-mediated. Lives on unit0 (generic wiring prompts) rather than unit1: VVD's
            # CUSTOM_NFC_READER_SETUP hides that whole menu and hand-writes its own per-gate
            # readers instead (boards/custom/Kconfig.vvd), so it has no common reader at all.
            'MMU_HAS_NFC_READER': True,
            'MMU_HAS_COMMON_NFC_READER': True,
            'CHOICE_NFC_READER_TYPE_PN532_UART': True,
            'PARAM_NFC_READER_SERIAL': '/dev/serial/shared_nfc',
            # An off-path TD-1, beside the shared NFC reader above and used the same
            # way: present a spool by hand and the reading is staged for the next gate
            # preloaded. No gate assignment, no scan geometry. unit1 has an in-path one
            'MMU_HAS_TD1': True,
            'MMU_HAS_OFFPATH_TD1': True,
            'PARAM_TD1_DEVICE': 'TD1-BENCH',
        }),
        # ViViD 1.0. Its buffer lives on a SECOND mcu (OPTION_VVD_BUFFER selects
        # MMU_HAS_BUFFER_MCU), so this unit alone renders two [mcu] sections.
        UnitProfile('unit1', index=1, syms={
            'MMU_TYPE_VVD_1_0': True,
            'BOARD_TYPE_VVD_1_0': True,
            'OPTION_VVD_BUFFER': True,
            # Explicit, because the derived default from UNIT_INDEX would be 'VVD-1'
            'PARAM_DISPLAY_NAME': 'VVD-11',
            'MMU_HAS_EJECT_BUTTONS': True,
            'PIN_EJECT_BUTTON_0': 'unit1:pin0',
            'PIN_EJECT_BUTTON_1': 'unit1:pin1',
            'PIN_EJECT_BUTTON_2': 'unit1:pin2',
            'PIN_EJECT_BUTTON_3': 'unit1:pin3',
            # An in-path TD-1 in this unit's shared bowden - the other topology, so
            # one machine carries both. Without MMU_HAS_PER_GATE_TD1 the template
            # renders the serial once per gate, which is how one scanner serving every
            # gate is expressed, and is what the attribution debt exists for
            'MMU_HAS_TD1': True,
            'PARAM_TD1_BOWDEN_DEVICE': 'TD1-VVD',
        },
            # The gear turns the spool to scan its tag, retracting up to 300 mm from
            # the gate, so the entry switch has to sit further upstream than that.
            filament_layout={'mmu_pre_gate': -400.0, 'mmu_entry': -400.0}),
    ],
    # Non-identity maps, so the console starts with something to look at in MMU_TTG_MAP and
    # MMU_ENDLESS_SPOOL_GROUPS and RESET=1 has a configured default to restore:
    #   - T0/T1 swap gates within unit0, T9/T10 within unit1
    #   - T6, T7 and T8 all print from gate 6, with the two gates that leaves without a
    #     tool (7, 8) grouped behind it as its endless spool spares
    #   - gates 3 and 9 form a group that spans both units; 11 and 12 one inside unit1
    parameters={
        # Tool:                        T0 T1 T2 T3 T4 T5 T6 T7 T8  T9  T10 T11 T12
        'default_ttg_map':              '1, 0, 2, 3, 4, 5, 6, 6, 6, 10, 9,  11, 12',
        # Gate:                        #0 #1 #2 #3 #4 #5 #6 #7 #8  #9  #10 #11 #12
        'default_endless_spool_groups': '0, 1, 2, 3, 4, 5, 6, 6, 6, 3,  7,  8,  8',
    },
    description='ERCF 1.1sb (9 gates) + ViViD 1.0 (4 gates) · NFC · TD-1 · cut tip')

# Synthetic variant for tests that specifically need unit-scoped sync-feedback state on BOTH
# sides of a unit hand-off. Keep it out of the default console profile: the real ERCF unit0
# above has no sync-feedback buffer, and adding one makes its filament status line lie.
ERCF_VVD_BUFFERS = ERCF_VVD.derive(
    'ercf_vvd_buffers',
    units=[
        ERCF_VVD.units[0].derive(syms={
            'MMU_HAS_SYNC_FEEDBACK_BUFFER': True,
            'CHOICE_BUFFER_SPRING_STATE_TENSION': True,
            'MMU_HAS_SENSOR_BUFFER_PROPORTIONAL': True,
            'PIN_BUFFER_ANALOG': 'PF6',
        }),
        ERCF_VVD.units[1],
    ],
    description='Synthetic ercf_vvd variant with buffers on both units')

# The only machine whose two units drive DIFFERENT physical extruders. Everything else, including
# ercf_vvd itself, leaves both on the default one and so shares a single MmuExtruderWrapper - which
# hides anything that treats extruder state as machine-wide. Needs [extruder1] and its mandatory
# TMC section added to the printer stub; see EXTRA_EXTRUDER_STUB.
ERCF_VVD_DUAL_EXTRUDER = ERCF_VVD.derive(
    'ercf_vvd_dual_extruder',
    units=[
        ERCF_VVD.units[0],
        ERCF_VVD.units[1].derive(syms={'PARAM_EXTRUDER_NAME': 'extruder1'}),
    ],
    description='ercf_vvd with each unit on its own extruder')

# Appended to bootstrap.PRINTER_STUB by tests using the profile above. The TMC section is not
# optional - MmuExtruderWrapper raises without one for the extruder it is given.
EXTRA_EXTRUDER_STUB = """
[extruder1]
step_pin: mcu:PB1
dir_pin: mcu:PB2
enable_pin: !mcu:PB3
microsteps: 16
full_steps_per_rotation: 200
rotation_distance: 22.0
nozzle_diameter: 0.400
filament_diameter: 1.750
heater_pin: mcu:PB4
sensor_type: EPCOS 100K B57560G104F
sensor_pin: mcu:PB5
control: pid
pid_Kp: 22.2
pid_Ki: 1.08
pid_Kd: 114
min_temp: 0
max_temp: 300

[tmc2209 extruder1]
uart_pin: mcu:PB6
run_current: 0.6
"""

# Kconfig's default for the most gates one unit can configure, and a raised one
# (./install.sh -g). Every per-gate symbol must exist up to it, or the gates above that point
# render with blank pins.
DEFAULT_MAX_GATES = 12
MAX_GATES = 24


def _per_gate_pins(gates, base, *pins, prefix='unit0:'):
    return {'PIN_%s_%d' % (pin, gate): '%sgpio%d' % (prefix, base + 100 * k + gate)
            for k, pin in enumerate(pins) for gate in gates}


# Mixed selectors with a shared downstream buffer and independent gate encoders.
ERCF_QUATTROBOX = Profile(
    'ercf_quattrobox',
    syms={
        'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
        'MMU_HAS_SENSOR_TOOLHEAD': True,
        'MMU_HAS_SENSOR_EXTRUDER': True,
        'PIN_TOOLHEAD_SENSOR': 'PG13',
        'PIN_EXTRUDER_SENSOR': 'PG14',
        'TOOLHEAD_TYPE_STEALTHBURNER_CLOCKWORK2_REVO_VORON': True,
        'MMU_HAS_TOOLHEAD_CUTTER': True,
    },
    units=[
        UnitProfile('unit0', index=0, syms={
            'MMU_FAMILY_ERCF': True,
            'MMU_TYPE_ERCF_1_1': True,
            'BOARD_TYPE_ERB_1': True,
            'PARAM_NUM_GATES': 8,
            'MMU_HAS_SENSOR_ENTRY': True,
            'MMU_HAS_SENSOR_EXIT': False,
            'MMU_HAS_SENSOR_SHARED_EXIT': True,
            'PIN_SHARED_EXIT_SENSOR': '^unit0:gpio220',
            **_per_gate_pins(range(8), 100, 'ENTRY_SENSOR', prefix='^unit0:'),
            'CHOICE_ENCODER_TYPE_BINKY_12': True,
            'MMU_HAS_SYNC_FEEDBACK_BUFFER': True,
            'MMU_HAS_SENSOR_BUFFER_COMPRESSION': True,
            'MMU_HAS_SENSOR_BUFFER_TENSION': True,
            'MMU_HAS_SENSOR_BUFFER_PROPORTIONAL': True,
            'PIN_BUFFER_COMPRESSION': '^mcu:PF4',
            'PIN_BUFFER_TENSION': '^mcu:PF5',
            'PIN_BUFFER_ANALOG': 'mcu:PF6',
            'CHOICE_BUFFER_SPRING_STATE_TENSION': True,
            'PARAM_BUFFER_RANGE': 12,
            'PARAM_BUFFER_MAXRANGE': 16,
        }),
        UnitProfile('unit1', index=1, syms={
            'MMU_FAMILY_QUATTRO_BOX': True,
            'MMU_TYPE_QUATTRO_BOX_2_0': True,
            'PARAM_NUM_GATES': 4,
            'MMU_HAS_SENSOR_ENTRY': True,
            'MMU_HAS_SENSOR_EXIT': True,
            'MMU_HAS_SENSOR_SHARED_EXIT': True,
            'MMU_HAS_ENCODER': True,
            'CHOICE_ENCODER_TYPE_BINKY_12': True,
            'MMU_SHARED_SYNC_FEEDBACK_BUFFER': True,
            'PARAM_SYNC_FEEDBACK_BUFFER_NAME': 'unit0',
        }),
    ],
    filament_layout={'mmu_shared_exit': 150.0},
    description='ERCF 1.1 (8 gates) + QuattroBox 2.0 (4 gates) · encoder · analog buffer · cut tip')


# Two BoxTurtles (4 gates each, virtual selectors) and an ERCF (8 gates, servo selector with an
# encoder) sharing one toolhead: three units, with the virtual-selector units first.
_BOXTURTLE_UNIT = {
    'MMU_TYPE_BOX_TURTLE_1_0': True,
    # As the standalone BoxTurtle profile: normal loading homes at the shared hub,
    # preloading uses each gate's own exit sensor.
    'CHOICE_GATE_HOMING_ENDSTOP_SHARED_EXIT': True,
    'CHOICE_GATE_PRELOAD_ENDSTOP_EXIT': True,
    'PARAM_GATE_PRELOAD_PARKING_DISTANCE': 10,
}
BOXTURTLE2_ERCF = Profile(
    'boxturtle2_ercf',
    syms={
        'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
        'MMU_HAS_SENSOR_TOOLHEAD': True,
        'MMU_HAS_SENSOR_EXTRUDER': True,
        'PIN_TOOLHEAD_SENSOR': 'PG13',
        'PIN_EXTRUDER_SENSOR': 'PG14',
        'TOOLHEAD_TYPE_STEALTHBURNER_CLOCKWORK2_REVO_VORON': True,
        'MMU_HAS_TOOLHEAD_CUTTER': True,
        'PARAM_ENDLESS_SPOOL_ENABLED': True,
    },
    units=[
        UnitProfile('unit0', index=0, syms=dict(_BOXTURTLE_UNIT)),
        UnitProfile('unit1', index=1, syms=dict(_BOXTURTLE_UNIT)),
        UnitProfile('unit2', index=2, syms={
            'MMU_FAMILY_ERCF': True,
            'MMU_TYPE_ERCF_1_1': True,
            'BOARD_TYPE_ERB_1': True,
            'PARAM_NUM_GATES': 8,
            'MOD_BINKY': True,
            'MOD_SPRINGY': True,
            'CHOICE_ENCODER_TYPE_BINKY_12': True,
            'PARAM_HAS_BYPASS': True,
            'MMU_HAS_SENSOR_ENTRY': True,
            'SERVO_TYPE_SAVOX_SH0255MG': True,
            'PARAM_SERVO_MAX_ANGLE': 180,
            'CHOICE_EXTRUDER_HOMING_ENDSTOP_ENCODER': True,
        }),
    ],
    filament_layout={'mmu_shared_exit': 150.0},
    description='2x BoxTurtle 1.0 (4 gates each) + ERCF 1.1sb (8 gates) · encoder · buffer · cut tip')


# A single ERCF whose only cutter is at the MMU: no tip is formed or cut at the toolhead, and
# the servo cutter trims each unloaded filament as the post-unload extension.
ERCF_MMU_CUTTER = Profile(
    'ercf_mmu_cutter',
    syms={
        'CHOICE_SPOOLMAN_SUPPORT_PUSH': True,
        'MMU_FAMILY_ERCF': True,
        'MMU_TYPE_ERCF_1_1': True,
        'BOARD_TYPE_ERB_1': True,
        'PARAM_NUM_GATES': 8,
        'MOD_BINKY': True,
        'MOD_SPRINGY': True,
        'CHOICE_ENCODER_TYPE_BINKY_12': True,
        'MMU_HAS_SENSOR_ENTRY': True,
        'SERVO_TYPE_SAVOX_SH0255MG': True,
        'PARAM_SERVO_MAX_ANGLE': 180,
        'CHOICE_EXTRUDER_HOMING_ENDSTOP_ENCODER': True,
        'MMU_HAS_SENSOR_TOOLHEAD': True,
        'MMU_HAS_SENSOR_EXTRUDER': True,
        'PIN_TOOLHEAD_SENSOR': 'PG13',
        'PIN_EXTRUDER_SENSOR': 'PG14',
        'TOOLHEAD_TYPE_STEALTHBURNER_CLOCKWORK2_REVO_VORON': True,
        'CHOICE_FORM_TIP_MACRO_SLICER': True,
        'MMU_HAS_SERVO_CUTTER': True,
        'PIN_SERVO_CUTTER_SERVO': 'PG15',
        'VAR_SEQUENCE_USER_POST_UNLOAD_EXTENSION': 'SERVO_CUTTER_ACTION',
    },
    description='ERCF 1.1sb (8 gates) · encoder · cut tip at MMU')

TRADRACK_MAX_GATES = TRADRACK.derive(
    'tradrack_max_gates',
    syms=dict({'CHOICE_SPOOLMAN_SUPPORT_OFF': True,
               'PARAM_NUM_GATES': MAX_GATES,
               'MMU_HAS_SENSOR_ENTRY': True,
               'MMU_HAS_SENSOR_EXIT': True},
              **_per_gate_pins(range(MAX_GATES), 100, 'ENTRY_SENSOR', 'EXIT_SENSOR', prefix='^unit0:')),
    max_gates=MAX_GATES,
    description='Tradrack with a raised gate limit, every entry/exit sensor wired')

# BoxTurtle's board wires four gear steppers; the rest are given fake pins.
BOXTURTLE_MAX_GATES = BOXTURTLE.derive(
    'boxturtle_max_gates',
    syms=dict({'PARAM_NUM_GATES': MAX_GATES},
              **_per_gate_pins(range(4, MAX_GATES), 300,
                               'GEAR_STEP', 'GEAR_DIR', 'GEAR_ENABLE', 'GEAR_UART')),
    max_gates=MAX_GATES,
    description='Multigear BoxTurtle with a raised gate limit')

# Profiles that `make console` can boot without extra fixture-only printer sections. This is
# also the startup picker's source, so its list and the accepted profile objects stay one
# thing. The buffered and dual-extruder ERCF variants below are registered for tests but are
# deliberately absent: one is synthetic and the other needs EXTRA_EXTRUDER_STUB. So is the
# TD-1 profile with no scanner, which runs as a plain BoxTurtle.
CONSOLE_PROFILES = (ERCF_VVD, ERCF_QUATTROBOX, BOXTURTLE2_ERCF, ERCF_MMU_CUTTER, BOXTURTLE, TRADRACK, TRADRACK_ENCODER, THREE_MS, CHAMELEON, HTLF, PICO_MMU, MMX, KMS, NIGHT_OWL, NIGHT_OWL_FAN, QIDI, QIDI_BLOBIFIER, QIDI_PLUS4,
                    QIDI_PLUS4_ENCODER_PER_GATE,
                    QUATTROBOX_V2, EMU, EMU_EBB, EMU_EMB_C, ENCODER,
                    NFC_SINGLE, NFC_PER_GATE, NFC_PER_GATE_SPARSE, NFC_NEIGHBOR_CHECK,
                    NFC_NEIGHBOR_EVICT, NFC_GATE_CLEAR,
                    NFC_PN5180, NFC_PN5180_PER_GATE, NFC_PN532, NFC_PN532_SW_I2C,
                    NFC_PN532_UART, NFC_PN532_UART_PER_GATE,
                    NFC_PN532_SPI, NFC_PN532_SPI_PER_GATE,
                    NFC_SPOOLMAN, NFC_SPOOLMAN_SHARED,
                    TD1_SHARED, TD1_PER_GATE, TD1_ADVANCED,
                    TD1_OFFPATH, TD1_BOTH)

PROFILES = {p.name: p for p in CONSOLE_PROFILES +
            (BOXTURTLE_TEST, ERCF_VVD_BUFFERS, ERCF_VVD_DUAL_EXTRUDER, ENCODER_SHARED, ENCODER_ANALOG,
             TD1_UNCONFIGURED,
             TRADRACK_MAX_GATES, BOXTURTLE_MAX_GATES,
             NFC_PN532_MCU_UART, NFC_PN532_MCU_UART_PER_GATE)}


def get(name):
    """
    A registered profile name, or a path to an installed config directory.

    The path form lets the harness run against what './install.sh -z -t' actually
    produced (in /tmp/mmu_test/printer_data/config) rather than against templates the
    harness rendered itself - hand edits included. See cfg.InstallDirProfile.
    """
    try:
        return PROFILES[name]
    except KeyError:
        pass
    if os.sep in name or name.startswith('~') or os.path.isdir(name):
        from .cfg import InstallDirProfile
        profile = InstallDirProfile(name)
        if not os.path.isdir(profile.path):
            raise KeyError("no such install directory: %s" % profile.path)
        return profile
    raise KeyError("unknown profile %r; known: %s (or a path to an installed "
                   "config directory)" % (name, ', '.join(sorted(PROFILES))))
