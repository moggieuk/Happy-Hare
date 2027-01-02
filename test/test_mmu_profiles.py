# Happy Hare test harness - machine profile breadth.
#
# Everything else in the suite runs on BoxTurtle. This file is the regression net for
# CONFIG BREADTH: it boots genuinely different machines, so a renamed parameter, a broken
# [% if %] guard or a missing template section shows up here rather than on a user's
# printer.
#
# There are 19 shipped machine types. Nine profiles boot in the harness today:
#
#   boxturtle  4 gates,  VirtualSelector       - Type B, the default everywhere else
#   tradrack  10 gates,  LinearServoSelector   - a PHYSICAL selector, so the suite is not
#                                                shaped around one selector type
#   3ms        4 gates,  VirtualSelector       - zero-length Bowden; gate homing aliases the
#                                                extruder-entry sensor as mmu_shared_exit
#   chameleon  4 gates,  RotarySelector        - a fourth selector class, and the only one
#                                                with no servo: releasing drives the carriage
#                                                to the OPPOSING gate's offset
#   pico_mmu   4 gates,  ServoSelector         - boots uncalibrated because its 140-degree
#                                                servo has no universally safe gate defaults
#   mmx        4 gates,  ServoSelector         - vendor-supplied gate angles, including a
#                                                full load/unload behavioral test
#   kms        4 gates,  VirtualSelector       - default KMS buffer with per-gate exit sensors
#   night_owl  2 gates,  VirtualSelector       - OwlFC-Mini with a shared NFC reader, bowden
#                                                TD-1, heater and environment sensor
#   qidi       4 gates,  VirtualSelector       - fixed QIDI v2 board, shared hub sensor,
#                                                THR-hosted extruder sensor and stock dryer
#   quattrobox_v2 4 gates, VirtualSelector     - Chameleon X5 board defaults: heater, BME280s,
#                                                proportional buffer, shared NFC and TD-1
#   emu        5 gates,  VirtualSelector       - with quattrobox_v2, the shipped profiles
#                                                with a PROPORTIONAL (analog) buffer sensor
#   emu_ebb    5 gates,  VirtualSelector       - EMU on per-gate EBB36/42 gen1 boards,
#                                                with one shared exit LED chain
#   ercf 1.1   9 gates,  LinearServoSelector   - unit0 of ercf_vvd; encoder gate homing
#   vvd 1.0    4 gates,  IndexedSelector       - unit1 of ercf_vvd; a third selector class
#
# The last two arrive together as `ercf_vvd`, the only MULTI-UNIT profile (13 gates across
# two units). Getting them in closed all three of the buckets this comment used to list as
# blockers, because a real user's config supplied exactly what was missing:
#
#   "13 need the machine x board pin selection" - a board choice is all that was needed;
#       ercf_vvd carries BOARD_TYPE_ERB_1 and BOARD_TYPE_VVD_1_0.
#   "2 need a heater_generic fake" - added (klippy_root/extras/heater_generic.py); ViViD
#       and KMS now both boot with their real heater configuration.
#   "1 needs an unselected choice param" - the MMU serial device, whose symbol NAME comes
#       from `ls /dev/serial/by-id/*` (Kconfig:112-116) and so does not exist on a host with
#       no MMU attached. The answer is to omit it: the choice falls back to ..._OTHER and
#       the harness fakes every [mcu] anyway.
#
# The remaining machines should mostly be a board selection away.
#
#   ./venv/bin/python -m unittest test.test_mmu_profiles
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import re
import unittest

from test.hh import session
from test.hh.profiles import CONSOLE_PROFILES

logging.getLogger().setLevel(logging.CRITICAL)

# profile -> (gates, selector class name of the FIRST unit)
BOOTABLE = {
    'boxturtle': (4, 'VirtualSelector'),
    'tradrack': (10, 'LinearServoSelector'),
    'tradrack_encoder': (10, 'LinearServoSelector'),
    '3ms': (4, 'VirtualSelector'),
    # Needs two symbols the vendor Kconfig leaves open (a board and a gate homing sensor) or it
    # does not render at all - see the profile's own comment in test/hh/profiles.py.
    'chameleon': (4, 'RotarySelector'),
    'pico_mmu': (4, 'ServoSelector'),
    'mmx': (4, 'ServoSelector'),
    'kms': (4, 'VirtualSelector'),
    'night_owl': (2, 'VirtualSelector'),
    'qidi': (4, 'VirtualSelector'),
    'qidi_plus4': (4, 'VirtualSelector'),
    'qidi_plus4_encoder_per_gate': (4, 'VirtualSelector'),
    'quattrobox_v2': (4, 'VirtualSelector'),
    'emu': (5, 'VirtualSelector'),
    'emu_ebb': (5, 'VirtualSelector'),
    'emu_emb_c': (5, 'VirtualSelector'),
    # The only multi-unit entry. 13 is a CROSS-UNIT SUM (unit0 9 + unit1 4), not one unit's
    # count, and the selector named here is unit0's - unit1 is an IndexedSelector and gets
    # its own assertions in TestMultiUnitMachine below.
    'ercf_vvd': (13, 'LinearServoSelector'),
    'tradrack_max_gates': (24, 'LinearServoSelector'),
    'boxturtle_max_gates': (24, 'VirtualSelector'),
}

# Selector classes reached only through a non-first unit, so the BOOTABLE table above cannot
# name them. Keep in step with TestSelectorCoverage.
EXERCISED_BY_LATER_UNITS = {'IndexedSelector'}

FILAMENT_POS_UNLOADED = 0
FILAMENT_POS_LOADED = 10
TIP_AT_GATE = -40.0


class TestEveryBootableProfile(unittest.TestCase):
    """
    One boot per machine. Deliberately built as separate test methods rather than a loop
    so a failure names the machine that broke.
    """

    def _boot(self, name):
        hh = session(name)
        self.addCleanup(hh.close)       # runs even if an assertion fails
        hh.boot()
        return hh

    def _check(self, name):
        gates, selector = BOOTABLE[name]
        hh = self._boot(name)
        self.assertTrue(hh.fired('mmu:bootup'), '%s never reached bootup' % name)
        self.assertEqual(hh.errors, [], '%s booted with errors' % name)
        self.assertEqual(hh.mmu.num_gates, gates)
        unit = hh.mmu.mmu_unit(0)
        self.assertEqual(type(unit.selector).__name__, selector)
        return hh

    def test_a_description_ends_with_the_spoolman_mode_the_machine_boots_in(self):
        for name in ('boxturtle', 'ercf_vvd', 'tradrack', 'tradrack_encoder'):      # off, readonly, pull, push
            hh = self._boot(name)
            self.assertTrue(hh.profile.description.endswith(' · Spoolman %s' % hh.mmu.p.spoolman_support), name)

    def test_priming_a_machine_that_pulls_from_spoolman_sets_the_weights_without_an_error(self):
        hh = self._boot('tradrack')
        hh.prime_gate_map(seed=7)
        self.assertEqual(hh.errors, [])
        self.assertEqual(hh.mmu.gate_initial_weight[0], 1000)
        self.assertEqual(hh.mmu.gate_remaining_weight[1], 0)

    def test_the_toolhead_selected_in_menuconfig_is_its_display_name(self):
        hh = self._boot('kms')
        from extras.mmu.telemetry.capture import ReplayState
        self.assertEqual(hh.mmu.mmu_unit(0).toolhead_wrapper.display_name, 'Jabberwocky')
        toolhead = ReplayState(hh.mmu)()['printer']['mmu_machine']['units']['unit0']['toolhead']
        self.assertEqual(toolhead['display_name'], 'Jabberwocky')
        self.assertEqual(self._boot('encoder_shared').mmu.mmu_unit(0).toolhead_wrapper.display_name, '')

    def test_every_console_profile_names_its_toolhead(self):
        for profile in CONSOLE_PROFILES:
            hh = self._boot(profile.name)
            self.assertTrue(hh.mmu.mmu_unit(0).toolhead_wrapper.display_name, profile.name)

    def test_boxturtle(self):
        hh = self._check('boxturtle')
        unit = hh.mmu.mmu_unit(0)
        self.assertEqual(unit.p.gate_homing_endstop, 'mmu_shared_exit')
        self.assertEqual(unit.p.gate_homing_max, 300)
        self.assertEqual(unit.p.gate_parking_distance, -100)
        self.assertEqual(unit.p.gate_preload_endstop, 'mmu_exit')
        self.assertEqual(unit.p.gate_preload_homing_max, 200)
        self.assertEqual(unit.p.gate_preload_parking_distance, 10)
        self.assertEqual(unit.p.sync_gear_current, 70)

        model = hh.filament()
        self.assertEqual(model.layout['mmu_exit'], 0)
        self.assertEqual(model.layout['mmu_shared_exit'], 150)
        hh.place_filament(0, position=-40)
        hh.run_gcode('MMU_PRELOAD GATE=0')
        self.assertAlmostEqual(model.tip[0], 10)
        self.assertTrue(model.triggered('mmu_exit_0'))
        self.assertFalse(model.triggered('unit0:mmu_shared_exit'))

    def test_boxturtle_nfc_defaults_are_valid_for_its_split_endstops(self):
        from test.hh import profiles
        profile = profiles.Profile(
            'boxturtle_nfc_defaults',
            syms={
                'MMU_TYPE_BOX_TURTLE_1_0': True,
                'MMU_HAS_NFC_READER': True,
                'MMU_HAS_COMMON_NFC_READER': True,
            })
        hh = session(profile)
        self.addCleanup(hh.close)
        hh.boot()
        unit = hh.mmu.mmu_unit(0)
        self.assertEqual(unit.p.gate_homing_endstop, 'mmu_shared_exit')
        self.assertEqual(unit.p.gate_preload_endstop, 'mmu_exit')
        self.assertEqual(unit.p.nfc_gate_clear_distance, -70)
        self.assertEqual(unit.p.nfc_preload_clear_distance, 70)
        self.assertEqual(hh.errors, [])

    def test_tradrack(self):
        """
        A physical selector, which matters: it takes a different construction path from
        BoxTurtle's VirtualSelector and gets no coverage anywhere else.
        """
        hh = self._check('tradrack')
        self.assertTrue(hasattr(hh.mmu.mmu_unit(0).selector, 'selector_stepper'))

    def test_tradrack_max_gates(self):
        self._check('tradrack_max_gates')

    def test_tradrack_encoder(self):
        hh = self._check('tradrack_encoder')
        unit = hh.mmu.mmu_unit(0)
        self.assertIsNotNone(unit.encoder)
        self.assertEqual(unit.p.gate_homing_endstop, 'mmu_shared_exit')
        self.assertEqual(unit.p.gate_endstop_to_encoder, 31)
        self.assertEqual(unit.p.gate_parking_distance, -48)

    def test_boxturtle_max_gates(self):
        self._check('boxturtle_max_gates')

    def test_3ms_load_unload_round_trip(self):
        hh = self._check('3ms')
        unit = hh.mmu.mmu_unit(0)
        self.assertFalse(unit.require_bowden_move)
        self.assertEqual(unit.calibrator.get_bowden_length(), 0)
        self.assertEqual(unit.p.gate_homing_endstop, 'extruder')
        # Preload must cover the complete gate-to-extruder path. Once parked,
        # ordinary gate homing only has to cover the 250 mm parking offset.
        self.assertEqual(unit.p.gate_homing_max, 500)
        self.assertEqual(unit.p.gate_parking_distance, -250)
        self.assertEqual(unit.p.gate_preload_homing_max, 1500)
        self.assertEqual(unit.p.gate_preload_parking_distance, -250)
        self.assertEqual(unit.p.gate_final_eject_distance, 1500)
        extruder_sensor = unit.toolhead_wrapper.sensors['extruder']
        self.assertIsNotNone(extruder_sensor)
        for gate_sensors in hh.mmu.sensor_manager.gate_sensors:
            self.assertIs(gate_sensors['extruder'], extruder_sensor)
            self.assertIs(gate_sensors['mmu_shared_exit'], extruder_sensor)

        # Exercise the complete zero-Bowden choreography, not just construction of
        # the alias: preload parks behind the extruder sensor, load homes straight
        # back to it and enters the toolhead, then unload returns to the same park.
        # A zero load buffer is deliberately smaller than the 8 mm entry-to-extruder
        # offset. It used to make the adjusted buffer negative and turn subtracting
        # that buffer into an unintended positive "fast Bowden" move.
        unit.p.bowden_load_homing_buffer = 0.
        load_bowden_results = []
        unload_bowden_results = []
        load_telemetry = []
        unload_telemetry = []
        unload_extruder_results = []
        state_transitions = []
        original_load_bowden = hh.mmu._load_bowden
        original_unload_bowden = hh.mmu._unload_bowden
        original_unload_extruder = hh.mmu._unload_extruder

        def record_load_bowden(*args, **kwargs):
            result = original_load_bowden(*args, **kwargs)
            load_bowden_results.append(result)
            return result

        def record_unload_bowden(*args, **kwargs):
            result = original_unload_bowden(*args, **kwargs)
            unload_bowden_results.append(result)
            return result

        def record_unload_extruder(*args, **kwargs):
            result = original_unload_extruder(*args, **kwargs)
            unload_extruder_results.append(result)
            return result

        hh.mmu._load_bowden = record_load_bowden
        hh.mmu._unload_bowden = record_unload_bowden
        hh.mmu._unload_extruder = record_unload_extruder
        unit.calibrator.note_load_telemetry = lambda *args: load_telemetry.append(args)
        unit.calibrator.note_unload_telemetry = lambda *args: unload_telemetry.append(args)

        model = hh.filament()
        hh.place_filament(0, position=TIP_AT_GATE)
        hh.run_gcode('MMU_PRELOAD GATE=0')
        self.assertAlmostEqual(model.tip[0], TIP_AT_GATE)

        from extras.mmu.mmu_constants import (
            FILAMENT_POS_HOMED_ENTRY,
            FILAMENT_POS_HOMED_EXTRUDER,
            FILAMENT_POS_IN_EXTRUDER,
            GATE_AVAILABLE,
        )
        original_set_filament_pos_state = hh.mmu.set_filament_pos_state

        def record_filament_pos_state(state, *args, **kwargs):
            changed = hh.mmu.filament_pos != state
            result = original_set_filament_pos_state(state, *args, **kwargs)
            if changed:
                state_transitions.append(state)
            return result

        hh.mmu.set_filament_pos_state = record_filament_pos_state

        hh.heat_extruder(220)
        hh.mmu.select_gate(0)
        hh.run_gcode('MMU_LOAD')
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.assertGreater(model.tip[0], model.layout['extruder'])
        self.assertEqual(state_transitions, [
            FILAMENT_POS_HOMED_ENTRY,
            FILAMENT_POS_HOMED_EXTRUDER,
            FILAMENT_POS_LOADED,
        ])

        state_transitions.clear()
        hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertAlmostEqual(model.tip[0], TIP_AT_GATE, places=3)
        self.assertEqual(state_transitions, [
            FILAMENT_POS_IN_EXTRUDER,
            FILAMENT_POS_HOMED_ENTRY,
            FILAMENT_POS_UNLOADED,
        ])
        self.assertEqual(load_bowden_results, [])
        self.assertEqual(unload_bowden_results, [])
        self.assertEqual(len(unload_extruder_results), 1)
        self.assertIs(unload_extruder_results[0][2], True)
        self.assertGreaterEqual(load_telemetry[0][2], 0.)
        self.assertEqual(unload_telemetry[0][2], 0.)
        self.assertEqual(hh.mmu.gate_status[0], GATE_AVAILABLE)

        # mmu_shared_exit is an implementation alias for the extruder sensor,
        # not a second physical switch. The parked filament should occupy its
        # dedicated lane up to one clear sensor in the visual representation.
        unloaded_visual = hh.mmu.get_filament_position_string()
        self.assertEqual(unloaded_visual.count('◯'), 1)
        self.assertGreater(unloaded_visual.split('◯', 1)[0].count('■'), 20)
        self.assertEqual(hh.errors, [])

    def test_3ms_unload_rehomes_when_extruder_datum_was_not_observed(self):
        hh = self._check('3ms')
        model = hh.filament()
        hh.place_filament(0, position=TIP_AT_GATE)
        hh.run_gcode('MMU_PRELOAD GATE=0')
        hh.heat_extruder(220)
        hh.mmu.select_gate(0)
        hh.run_gcode('MMU_LOAD')

        # Model the defensive path in _unload_extruder(): the entry sensor is
        # already reported clear, so HOMED_ENTRY is only an assumption and must
        # not be used as a precise reference for a direct parking move.
        check_sensor = hh.mmu.sensor_manager.check_sensor

        def report_extruder_clear(sensor):
            if sensor == 'extruder':
                return False
            return check_sensor(sensor)

        direct_parks = []
        fallback_homes = []
        fallback_homed_states = []
        park_at_gate = hh.mmu._park_at_gate
        unload_gate = hh.mmu._unload_gate
        set_gate_homed_state = hh.mmu._set_gate_homed_state

        def record_direct_park(*args, **kwargs):
            direct_parks.append((args, kwargs))
            return park_at_gate(*args, **kwargs)

        def record_fallback_home(*args, **kwargs):
            fallback_homes.append((args, kwargs))
            return unload_gate(*args, **kwargs)

        def record_fallback_homed_state(*args, **kwargs):
            result = set_gate_homed_state(*args, **kwargs)
            fallback_homed_states.append(hh.mmu.filament_pos)
            return result

        # Isolate datum recovery from mechanical grip: this fixture simulates
        # an extruder that has already released despite stale position state.
        model._gripped = lambda gate: False
        hh.mmu.sensor_manager.check_sensor = report_extruder_clear
        hh.mmu._park_at_gate = record_direct_park
        hh.mmu._unload_gate = record_fallback_home
        hh.mmu._set_gate_homed_state = record_fallback_homed_state
        hh.run_gcode('MMU_UNLOAD')

        from extras.mmu.mmu_constants import FILAMENT_POS_HOMED_ENTRY
        self.assertEqual(direct_parks, [])
        self.assertEqual(len(fallback_homes), 1)
        self.assertEqual(fallback_homed_states, [FILAMENT_POS_HOMED_ENTRY])
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertAlmostEqual(model.tip[0], TIP_AT_GATE, places=3)
        self.assertEqual(hh.errors, [])

    def test_3ms_recovery_uses_extruder_state_for_shared_entry_sensor(self):
        hh = self._check('3ms')
        model = hh.filament()
        hh.mmu.select_gate(0)

        from extras.mmu.mmu_constants import (
            FILAMENT_POS_IN_EXTRUDER,
            FILAMENT_POS_UNKNOWN,
        )

        # The shared entry sensor cannot prove how far filament extends into the
        # toolhead. Treat a trigger conservatively so a subsequent unload starts
        # with extraction, even when recovery is not permitted to heat and probe.
        hh.place_filament(0, position=model.layout['extruder_entry'])
        hh.mmu.set_filament_pos_state(FILAMENT_POS_UNKNOWN, silent=True)
        hh.mmu.recover_filament_pos(strict=True, can_heat=False, silent=True)
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_IN_EXTRUDER)

        # A clear shared entry sensor, with no other filament detection, is the
        # normal parked state and must still recover as fully unloaded.
        hh.place_filament(0, position=TIP_AT_GATE)
        hh.mmu.set_filament_pos_state(FILAMENT_POS_UNKNOWN, silent=True)
        hh.mmu.recover_filament_pos(strict=True, can_heat=False, silent=True)
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertEqual(hh.errors, [])

    def test_night_owl_recovery_leaves_a_forward_preload_park_unloaded(self):
        hh = session('night_owl', virtual_nfc=True)
        self.addCleanup(hh.close)
        hh.boot()
        hh.mmu.select_gate(0)

        from extras.mmu.mmu_constants import FILAMENT_POS_IN_BOWDEN, FILAMENT_POS_UNKNOWN

        # A preload parks past the exit sensor, an unload well short of it: the sensor is
        # covered either way, so only the last known state tells a preload from a part load
        hh.place_filament(0, position=hh.preload_park(0))
        hh.mmu.set_filament_pos_state(FILAMENT_POS_UNLOADED, silent=True)
        hh.mmu.recover_filament_pos(can_heat=False, silent=True)
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)

        hh.mmu.set_filament_pos_state(FILAMENT_POS_UNKNOWN, silent=True)
        hh.mmu.recover_filament_pos(can_heat=False, silent=True)
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_IN_BOWDEN)
        self.assertEqual(hh.errors, [])

    def test_no_bowden_mode_rejects_non_extruder_gate_endstop(self):
        hh = self._check('3ms')
        unit = hh.mmu.mmu_unit(0)

        with self.assertRaises(Exception) as cm:
            hh.run_gcode('MMU_TEST_CONFIG UNIT=0 gate_homing_endstop=encoder')
        self.assertIn("gate_homing_endstop must be 'extruder'", str(cm.exception))
        self.assertEqual(unit.p.gate_homing_endstop, 'extruder')

        unit.require_bowden_move = True
        hh.run_gcode('MMU_TEST_CONFIG UNIT=0 gate_homing_endstop=encoder')
        self.assertEqual(unit.p.gate_homing_endstop, 'encoder')

        with self.assertRaises(Exception) as cm:
            hh.run_gcode('MMU_TEST_CONFIG UNIT=0 gate_homing_endstop=extruder')
        self.assertIn("requires require_bowden_move to be 0", str(cm.exception))
        self.assertEqual(unit.p.gate_homing_endstop, 'encoder')

    def test_no_bowden_mode_rejects_shared_exit_preload_endstop(self):
        """
        MmuSensorManager aliases mmu_shared_exit to the extruder sensor on a no-bowden unit,
        but only inside the per-gate map. _shared_gate_path_occupied resolves against the
        global registry, where that alias does not exist - so a unit configured to preload
        against the alias would run with the shared-path occupancy guard silently dead.
        They are the same switch; the name that resolves is the one to use.
        """
        hh = self._check('3ms')
        unit = hh.mmu.mmu_unit(0)

        with self.assertRaises(Exception) as cm:
            hh.run_gcode('MMU_TEST_CONFIG UNIT=0 gate_preload_endstop=mmu_shared_exit')
        self.assertIn("gate_preload_endstop must be 'extruder'", str(cm.exception))
        self.assertEqual(unit.p.gate_preload_endstop, 'extruder')

        # Every other choice is still free, and the restriction is tied to no-bowden only.
        hh.run_gcode('MMU_TEST_CONFIG UNIT=0 gate_preload_endstop=extruder')
        self.assertEqual(unit.p.gate_preload_endstop, 'extruder')
        unit.require_bowden_move = True
        hh.run_gcode('MMU_TEST_CONFIG UNIT=0 gate_preload_endstop=mmu_shared_exit')
        self.assertEqual(unit.p.gate_preload_endstop, 'mmu_shared_exit')

    def test_bowden_homing_buffers_reject_negative_config(self):
        from test.hh import profiles

        for parameter in (
                'PARAM_BOWDEN_LOAD_HOMING_BUFFER',
                'PARAM_BOWDEN_UNLOAD_HOMING_BUFFER'):
            with self.subTest(parameter=parameter):
                profile = profiles.get('3ms').derive(
                    '3ms_negative_%s' % parameter.lower(),
                    syms={parameter: -1})
                hh = session(profile)
                self.addCleanup(hh.close)
                with self.assertRaisesRegex(
                        Exception,
                        r"must have minimum of 0"):
                    hh.boot()

    def test_chameleon(self):
        """
        The only RotarySelector, and the only machine whose selector position doubles as the
        filament grip. Its release path is exercised in test_mmu_selector.TestRotarySelector;
        what is checked here is that a 3D Chameleon config renders and loads at all - it did
        not until the bracketed list defaults in Kconfig.3d_chameleon were fixed, which
        Klipper's getintlist rejects outright.
        """
        hh = self._check('chameleon')
        selector = hh.mmu.mmu_unit(0).selector
        self.assertEqual(len(selector.p.selector_release_gates), 4)
        self.assertEqual(len(selector.p.selector_gate_directions), 4)

    def test_pico_mmu(self):
        """PicoMMU must boot safely and require calibration rather than exceed its 140 degree servo range."""
        hh = self._check('pico_mmu')
        selector = hh.mmu.mmu_unit(0).selector
        self.assertEqual(selector.servo_gate_angles, [-1, -1, -1, -1])

    def test_mmx(self):
        """MMX's vendor-specific gate angles must override the unsafe generic 360 degree defaults."""
        hh = self._check('mmx')
        selector = hh.mmu.mmu_unit(0).selector
        self.assertEqual(selector.servo_gate_angles, [60, 0, 180, 120])

    def test_kms(self):
        """KMS defaults keep its per-gate exits active for runtime sensorless experiments."""
        hh = self._check('kms')
        unit = hh.mmu.mmu_unit(0)
        self.assertEqual(unit.p.gate_homing_endstop, 'mmu_exit')
        self.assertEqual(unit.p.gate_preload_endstop, 'mmu_exit')
        for gate in range(4):
            self.assertIsNotNone(hh.sensor('mmu_exit_%d' % gate))

        hh.run_gcode('MMU_TEST_CONFIG UNIT=0 gate_preload_endstop=none')
        self.assertEqual(unit.p.gate_preload_endstop, 'none')
        self.assertEqual(hh.errors, [])

    def test_night_owl(self):
        """Night Owl boots with its reader, TD-1, heater and a humidity-reporting sensor."""
        hh = session('night_owl', virtual_nfc=True)
        self.addCleanup(hh.close)
        with self.assertNoLogs(level='WARNING'):
            hh.boot()
        self.assertTrue(hh.fired('mmu:bootup'))
        self.assertEqual(hh.errors, [])
        self.assertEqual(hh.mmu.num_gates, 2)
        unit = hh.mmu.mmu_unit(0)
        self.assertEqual(type(unit.selector).__name__, 'VirtualSelector')
        self.assertEqual(unit.p.gate_homing_endstop, 'mmu_exit')
        self.assertEqual(unit.p.gate_preload_endstop, 'mmu_exit')

        self.assertEqual(unit.filament_heater, 'heater_generic unit0_heater')
        self.assertEqual(unit.environment_sensor, 'temperature_sensor unit0_Env')
        self.assertEqual(unit.td1_devices, ['TD1-OWL'] * 2)
        self.assertEqual(sorted(hh.nfc_chips), ['unit0_nfc'])

        at = len(hh.console)
        hh.run_gcode('MMU_HEATER DRY=1')
        self.assertIn('Target humidity: 25.0% (current: 40.0%)', '\n'.join(hh.console[at:]))
        self.assertEqual(hh.errors, [])

    def test_night_owl_fan(self):
        """The everything-at-once Night Owl adds a managed fan to what night_owl has."""
        hh = session('night_owl_fan', virtual_nfc=True)
        self.addCleanup(hh.close)
        with self.assertNoLogs(level='WARNING'):
            hh.boot()
        self.assertEqual(hh.errors, [])
        unit = hh.mmu.mmu_unit(0)
        self.assertEqual(unit.filament_heater, 'heater_generic unit0_heater')
        self.assertEqual(unit.environment_sensor, 'temperature_sensor unit0_Env')
        self.assertEqual(unit.td1_devices, ['TD1-OWL'] * 2)
        self.assertEqual(sorted(hh.nfc_chips), ['unit0_nfc'])
        self.assertIsNotNone(hh.printer.lookup_object('fan_generic _unit0_fan', None))

        at = len(hh.console)
        hh.run_gcode('MMU_FAN')
        self.assertTrue(hh.console[at:])
        self.assertEqual(hh.errors, [])

    def test_qidi_toolchange_after_seeded_calibration(self):
        """The seeded bowden length runs from the shared-exit gate endstop, not the gate."""
        hh = session('qidi')
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        self.assertEqual(hh.mmu.mmu_unit(0).calibrator._bowden_lengths[0], 750.)
        hh.heat_extruder(220)
        for gate in (0, 1):
            hh.place_filament(gate, position=-40)
            hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
        hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(hh.errors, [])
        self.assertEqual(hh.mmu.tool_selected, 1)

    def toolchange(self, profile):
        hh = session(profile)
        self.addCleanup(hh.close)
        hh.boot(calibrate=True, gates_loaded_at=-40)
        hh.heat_extruder(220)
        hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(hh.errors, [])
        self.assertEqual(hh.mmu.tool_selected, 1)

    def test_ercf_quattrobox_counts_each_encoder_separately(self):
        """Two units with their own encoders: each one only sees its own unit's gates."""
        self.toolchange('ercf_quattrobox')

    def test_tradrack_encoder_homes_to_the_extruder_by_collision(self):
        """The encoder stops once the gear slips against the stationary extruder."""
        self.toolchange('tradrack_encoder')

    def test_qidi(self):
        """QIDI boots with its fixed board, THR sensor and normal dryer setup."""
        with self.assertNoLogs(level='WARNING'):
            hh = self._check('qidi')
        unit = hh.mmu.mmu_unit(0)
        self.assertEqual(unit.p.gate_homing_endstop, 'mmu_shared_exit')
        self.assertEqual(unit.p.gate_preload_endstop, 'mmu_shared_exit')
        self.assertEqual(unit.p.gate_preload_homing_max, 1500)
        self.assertEqual(unit.p.extruder_homing_endstop, 'extruder')
        self.assertEqual(unit.filament_heater, 'heater_generic unit0_heater')
        self.assertEqual(unit.environment_sensor, 'temperature_sensor unit0_Env')
        self.assertEqual(unit.toolhead_wrapper.p.toolhead_extruder_to_nozzle, 72)
        self.assertEqual(unit.toolhead_wrapper.p.toolhead_sensor_to_nozzle, 62)
        self.assertEqual(unit.toolhead_wrapper.p.toolhead_entry_to_extruder, 8)
        cutter = hh.printer.lookup_object('gcode_macro _MMU_CUT_TIP_VARS').variables
        self.assertFalse(cutter['cutter_before_extruder'])
        self.assertEqual(cutter['blade_pos'], 55)
        self.assertEqual(cutter['retract_length'], 15)
        self.assertEqual(cutter['pushback_length'], 0)

        model = hh.filament()
        self.assertEqual(model.layout['mmu_entry'], -400)
        self.assertEqual(model.layout['mmu_shared_exit'], 150)
        self.assertEqual(model.layout['extruder'], 892)
        self.assertEqual(model.layout['toolhead'], 910)
        # Reproduce make console's startup preload of every gate. No other
        # filament may leave the shared sensor asserted after the selected gate
        # is ejected and preloaded again.
        from extras.mmu.mmu_constants import GATE_AVAILABLE
        for gate in range(4):
            hh.place_filament(gate, position=-40)
            hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
            self.assertEqual(hh.mmu.gate_status[gate], GATE_AVAILABLE)
            self.assertFalse(model.triggered('unit0:mmu_shared_exit'))

        hh.run_gcode('MMU_SELECT GATE=0')
        hh.run_gcode('MMU_EJECT')
        hh.run_gcode('MMU_PRELOAD')
        self.assertEqual(hh.mmu.gate_status[0], GATE_AVAILABLE)
        self.assertFalse(model.triggered('unit0:mmu_shared_exit'))
        self.assertEqual(hh.errors, [])
        at = len(hh.console)
        hh.run_gcode('MMU_STATUS')
        status = re.sub(r'<[^>]+>', '', '\n'.join(hh.console[at:]))
        self.assertIn('■◉■■■■■◯', status)

    def test_qidi_plus4(self):
        """QIDI Box on a Plus4: the hall sensor is the extruder entry, the cutter is before it."""
        hh = self._check('qidi_plus4')
        from extras.mmu.unit.mmu_toolhead_wrapper import MmuHallEndstop
        unit = hh.mmu.mmu_unit(0)
        self.assertIsInstance(unit.toolhead_wrapper.sensors['extruder'], MmuHallEndstop)
        self.assertIsNotNone(unit.encoder)      # The Plus4 hub's motion sensor on PB0
        self.assertIsNone(unit.buffer)
        self.assertEqual(unit.p.extruder_homing_endstop, 'extruder')
        cutter = hh.printer.lookup_object('gcode_macro _MMU_CUT_TIP_VARS').variables
        self.assertTrue(cutter['cutter_before_extruder'])
        self.assertGreater(cutter['blade_pos'], unit.toolhead_wrapper.p.toolhead_extruder_to_nozzle)
        self.assertEqual(cutter['retract_length'], 50)

    def test_qidi_plus4_encoder_per_gate(self):
        """The same machine with an encoder on every gate, as menuconfig generates them."""
        hh = self._check('qidi_plus4_encoder_per_gate')
        from extras.mmu.unit.mmu_toolhead_wrapper import MmuHallEndstop
        unit = hh.mmu.mmu_unit(0)
        self.assertIsInstance(unit.toolhead_wrapper.sensors['extruder'], MmuHallEndstop)
        self.assertEqual([e.name for e in unit.encoders], ['unit0_encoder%d' % g for g in range(4)])
        hh.pins.assert_bound('PA2', 'adc')
        hh.pins.assert_bound('PA3', 'adc')

    def test_quattrobox_v2(self):
        """QuattroBox v2 boots with every Chameleon X5 component and preloads clear of the hub."""
        hh = session('quattrobox_v2', virtual_nfc=True)
        self.addCleanup(hh.close)
        with self.assertNoLogs(level='WARNING'):
            hh.boot()
        self.assertTrue(hh.fired('mmu:bootup'))
        self.assertEqual(hh.errors, [])
        self.assertEqual(hh.mmu.num_gates, 4)
        unit = hh.mmu.mmu_unit(0)
        self.assertEqual(type(unit.selector).__name__, 'VirtualSelector')
        self.assertEqual(unit.p.gate_homing_endstop, 'mmu_shared_exit')
        self.assertEqual(unit.p.gate_preload_endstop, 'mmu_exit')

        self.assertEqual(unit.encoder.resolution, 0.979)
        self.assertEqual(unit.buffer.buffer_spring_state, 'tension')
        self.assertEqual(unit.buffer.buffer_range, 16)
        self.assertEqual(unit.buffer.buffer_maxrange, 16)
        self.assertEqual(unit.filament_heater, 'heater_generic unit0_heater')
        self.assertEqual(unit.environment_sensor, 'temperature_sensor unit0_Chamber')
        self.assertEqual(unit.td1_devices, ['TD1-QB2'] * 4)
        self.assertEqual(sorted(hh.nfc_chips), ['unit0_nfc'])

        fileconfig = hh.fileconfig
        self.assertEqual(fileconfig.get('mmu_buffer unit0', 'analog_pin'), 'unit0:PC2')
        for name in ('Chamber', 'Outside'):
            self.assertEqual(fileconfig.get('temperature_sensor unit0_%s' % name,
                                            'sensor_type'), 'BME280')
        for name in ('Heater_A', 'Heater_B'):
            self.assertEqual(fileconfig.get('temperature_sensor unit0_%s' % name,
                                            'sensor_type'), 'Generic 3950')
        self.assertEqual(fileconfig.get('heater_generic unit0_heater', 'sensor_type'),
                         'temperature_combined')
        self.assertEqual(fileconfig.get('mmu_nfc_reader unit0_nfc', 'reader_type'), 'pn532')
        for gate in range(4):
            self.assertTrue(fileconfig.has_section('gcode_button unit0_eject%d' % gate))

        model = hh.filament()
        self.assertEqual(model.layout['mmu_shared_exit'], 150)
        from extras.mmu.mmu_constants import GATE_AVAILABLE
        for gate in range(4):
            hh.place_filament(gate, position=-40)
            hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
            self.assertEqual(hh.mmu.gate_status[gate], GATE_AVAILABLE)
            self.assertAlmostEqual(model.tip[gate], 10)
            self.assertFalse(model.triggered('unit0:mmu_shared_exit'))

        hh.run_gcode('MMU_SELECT GATE=0')
        hh.run_gcode('MMU_EJECT')
        hh.run_gcode('MMU_PRELOAD')
        self.assertEqual(hh.mmu.gate_status[0], GATE_AVAILABLE)
        self.assertFalse(model.triggered('unit0:mmu_shared_exit'))
        self.assertEqual(hh.errors, [])

    def test_non_qidi_hardware_controlled_driver_warns_and_boots(self):
        from test.hh import profiles
        profile = profiles.BOXTURTLE.derive(
            'boxturtle_hardware_drivers_runtime',
            syms={'CHOICE_GEAR_TMC_NONE': True})
        hh = session(profile)
        self.addCleanup(hh.close)

        with self.assertLogs(level='WARNING') as captured:
            hh.boot()

        self.assertTrue(hh.fired('mmu:bootup'))
        self.assertEqual(hh.errors, [])
        self.assertTrue(any(
            'has no software-controlled TMC; assuming motor current and driver mode '
            'are controlled in hardware' in line
            for line in captured.output))

    def _check_emu_heaters(self, hh):
        unit = hh.mmu.mmu_unit(0)
        expected = ['heater_generic unit0_heater%d' % gate for gate in range(5)]
        self.assertEqual(unit.filament_heaters, expected)
        self.assertTrue(unit.environment_manager.has_per_gate_heaters())
        hh.run_gcode('MMU_HEATER TEMP=45 GATES=0')
        for gate, name in enumerate(expected):
            self.assertEqual(hh.printer.lookup_object(name).get_temp()[1],
                             45 if gate == 0 else 0)
        from extras.mmu.telemetry.capture import TelemetryCapture
        capture = TelemetryCapture(hh.mmu)
        try:
            facts = capture.read()['records'][0]['state']
            self.assertTrue(facts['printer']['mmu_machine']['units'][unit.name]
                            ['has_per_gate_heaters'])
        finally:
            capture.close()

    def test_emu(self):
        hh = self._check('emu')
        self._check_emu_heaters(hh)

        # EMU's unmodified board choice is SLB, independently wired for every gate.
        from test.hh import cfg, profiles
        parser = cfg.assemble(cfg.render(profiles.get('emu')))
        sensors = dict(parser.items('mmu_sensors unit0'))
        for gate in range(5):
            self.assertEqual(sensors['mmu_entry_switch_pin_%d' % gate],
                             '^unit0_gate%d:PA1' % gate)
            self.assertEqual(
                dict(parser.items('neopixel _unit0_gate%d_leds' % gate))['pin'],
                'unit0_gate%d:PA4' % gate)

        # The SLB routes exactly one hardware i2c bus (i2c2) to every gate MCU, and
        # the board file offers it to the per-gate sensor by chipdef name.
        for gate in range(5):
            sensor = dict(parser.items('temperature_sensor unit0_Env%d' % gate))
            self.assertEqual(sensor['i2c_mcu'], 'unit0_gate%d' % gate)
            self.assertEqual(sensor['i2c_bus'], 'i2c2_PB10_PB11')

    def test_emu_ebb(self):
        hh = self._check('emu_ebb')
        self._check_emu_heaters(hh)

        # The shipped EBB defaults must remain internally valid too.  This caught the
        # obsolete BOARD_TYPE_EBB_1_0 guard: it left one-pixel chains mapped as (1-5).
        from test.hh import cfg, profiles
        defaults = profiles.EMU.derive(
            'emu_ebb_defaults', syms={'BOARD_TYPE_EBB_GEN1': True})
        default_parser = cfg.assemble(cfg.render(defaults))
        default_leds = dict(default_parser.items('mmu_leds unit0'))
        self.assertEqual(default_leds['entry_leds'].splitlines(), [
            'neopixel:_unit0_gate%d_leds (5)' % gate for gate in range(5)])
        self.assertEqual(default_leds['exit_leds'].splitlines(), [
            'neopixel:_unit0_gate%d_leds (1,2,3,4)' % gate for gate in range(5)])
        self.assertNotIn('entry_led_counts', default_leds)
        self.assertNotIn('exit_led_counts', default_leds)
        for gate in range(5):
            chain = dict(default_parser.items(
                'neopixel _unit0_gate%d_leds' % gate))
            self.assertEqual(chain['chain_count'], '5')

        # Every gate uses the EBB pin map, but only gate 0's five-pixel chain is assigned
        # to the logical exit segment (one pixel per gate).
        parser = cfg.assemble(cfg.render(profiles.get('emu_ebb')))
        sensors = dict(parser.items('mmu_sensors unit0'))
        for gate in range(5):
            self.assertEqual(sensors['mmu_entry_switch_pin_%d' % gate],
                             '^unit0_gate%d:PB7' % gate)
            chain = dict(parser.items('neopixel _unit0_gate%d_leds' % gate))
            self.assertEqual(chain['pin'], 'unit0_gate%d:PD3' % gate)
            self.assertEqual(chain['chain_count'], '5')
            # Same single-bus fact on the EBB: i2c3 carries the per-gate sensor.
            sensor = dict(parser.items('temperature_sensor unit0_Env%d' % gate))
            self.assertEqual(sensor['i2c_mcu'], 'unit0_gate%d' % gate)
            self.assertEqual(sensor['i2c_bus'], 'i2c3_PB3_PB4')
        leds = dict(parser.items('mmu_leds unit0'))
        self.assertEqual(leds['entry_leds'], '')
        self.assertEqual(leds['exit_leds'], 'neopixel:_unit0_gate0_leds (1-5)')
        self.assertEqual(
            len(hh.mmu.mmu_unit(0).leds.virtual_chains['exit'].leds), 5)

    def test_emu_multi_led_button_pcb_layouts(self):
        from test.hh import cfg, profiles
        layouts = (
            ('slb', profiles.EMU,
             'neopixel:_unit0_gate%d_box (1)', 'neopixel:_unit0_gate%d_box (1)',
             'neopixel:_unit0_gate%d_leds (1,2,3,4)',
             'neopixel:_unit0_gate%d_leds (1)', 4, 1,
             ['^!unit0_gate%d:PB2' % gate for gate in range(5)]),
            ('ebb', profiles.EMU.derive(
                'emu_ebb_led_defaults', syms={'BOARD_TYPE_EBB_GEN1': True}),
             'neopixel:_unit0_gate%d_leds (5)', 'neopixel:_unit0_gate%d_leds (2)',
             'neopixel:_unit0_gate%d_leds (1,2,3,4)',
             'neopixel:_unit0_gate%d_leds (1)', 5, 2,
             ['^!unit0_gate%d:PB6' % gate for gate in range(5)]),
            ('emb_c', profiles.EMU_EMB_C,
             'neopixel:_unit0_gate%d_leds (5)', 'neopixel:_unit0_gate%d_leds (2)',
             'neopixel:_unit0_gate%d_leds (1,2,3,4)',
             'neopixel:_unit0_gate%d_leds (1)', 5, 2,
             ['^!unit0:%s' % pin for pin in ('PA10', 'PD9', 'PD8', 'PC7', 'PC6')]),
        )
        for (label, profile, multi_entry, standard_entry, multi_exit, standard_exit,
             multi_count, standard_count, button_pins) in layouts:
            with self.subTest(board=label):
                with cfg._env(cfg._SINGLE_UNIT_ENV):
                    kconfig = cfg._kconfig(profile.name, profile.syms)
                self.assertNotEqual(kconfig.syms[
                    'BOOL_EMU_MULTI_LED_BUTTON_PCB'].visibility, 0)
                self.assertTrue(kconfig.is_enabled('BOOL_EMU_MULTI_LED_BUTTON_PCB'))

                default = cfg.assemble(cfg.render(profile))
                default_leds = dict(default.items('mmu_leds unit0'))
                self.assertEqual(default_leds['entry_leds'].splitlines(), [
                    multi_entry % gate for gate in range(5)])
                self.assertEqual(default_leds['exit_leds'].splitlines(), [
                    multi_exit % gate for gate in range(5)])
                self.assertEqual(dict(default.items(
                    'neopixel _unit0_gate0_leds'))['chain_count'], str(multi_count))
                for gate, pin in enumerate(button_pins):
                    self.assertEqual(default.get('gcode_button unit0_eject%d' % gate, 'pin'),
                                     pin)

                standard = profile.derive(
                    'emu_%s_standard_button' % label,
                    syms={'BOOL_EMU_MULTI_LED_BUTTON_PCB': False})
                standard = cfg.assemble(cfg.render(standard))
                standard_leds = dict(standard.items('mmu_leds unit0'))
                self.assertEqual(standard_leds['entry_leds'].splitlines(), [
                    standard_entry % gate for gate in range(5)])
                self.assertEqual(standard_leds['exit_leds'].splitlines(), [
                    standard_exit % gate for gate in range(5)])
                self.assertEqual(dict(standard.items(
                    'neopixel _unit0_gate0_leds'))['chain_count'], str(standard_count))
                for gate, pin in enumerate(button_pins):
                    self.assertEqual(standard.get('gcode_button unit0_eject%d' % gate, 'pin'),
                                     pin)

                for enabled in (False, True):
                    with self.subTest(pcb=enabled):
                        manual_pin = button_pins[0].replace('^!', '^')
                        custom = profile.derive(
                            'emu_%s_custom_button_%s' % (label, enabled),
                            syms={'BOOL_EMU_MULTI_LED_BUTTON_PCB': enabled,
                                  'PIN_EJECT_BUTTON_0': manual_pin})
                        custom = cfg.assemble(cfg.render(custom))
                        self.assertEqual(custom.get('gcode_button unit0_eject0', 'pin'),
                                         manual_pin)

        other = profiles.EMU.derive(
            'emu_other_led_layout', syms={'BOARD_TYPE_OTHER': True})
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kconfig = cfg._kconfig(other.name, other.syms)
        self.assertEqual(kconfig.syms[
            'BOOL_EMU_MULTI_LED_BUTTON_PCB'].visibility, 0)
        self.assertFalse(kconfig.is_enabled('BOOL_EMU_MULTI_LED_BUTTON_PCB'))

    def test_emu_emb_c(self):
        self._check('emu_emb_c')

        from test.hh import cfg, profiles
        pins = (
            ('PC4', 'PA7', '!PA6', '!PC5', 0),
            ('PA4', 'PA3', '!PA2', '!PA5', 0),
            ('PA0', 'PC3', '!PC2', '!PA1', 0),
            ('PC0', 'PC15', '!PC14', '!PC1', 0),
            ('PC0', 'PC11', '!PC10', '!PC13', 1),
        )
        led_pins = ('PA15', 'PC8', 'PC9', 'PD0', 'PD1')
        fan_pins = ('PA13', 'PB15', 'PB14', 'PB13', 'PB1')
        for lanes in range(2, 6):
            with self.subTest(lanes=lanes):
                profile = profiles.EMU_EMB_C.derive(
                    'emu_emb_c_%d_lanes' % lanes, syms={'PARAM_NUM_GATES': lanes})
                parser = cfg.assemble(cfg.render(profile))
                self.assertEqual(
                    [section for section in parser.sections() if section.startswith('mcu ')],
                    ['mcu unit0'])
                sensors = dict(parser.items('mmu_sensors unit0'))
                leds = dict(parser.items('mmu_leds unit0'))
                unit = dict(parser.items('mmu_unit unit0'))
                self.assertEqual(unit['fans'].split(', '), [
                    '_unit0_fan%d' % gate for gate in range(lanes)])
                self.assertEqual(leds['entry_leds'].splitlines(), [
                    'neopixel:_unit0_gate%d_leds (5)' % gate for gate in range(lanes)])
                self.assertEqual(leds['exit_leds'].splitlines(), [
                    'neopixel:_unit0_gate%d_leds (1,2,3,4)' % gate
                    for gate in range(lanes)])
                for gate in range(lanes):
                    suffix = '' if gate == 0 else '_%d' % gate
                    uart, step, direction, enable, address = pins[gate]
                    tmc = dict(parser.items('tmc2209 mmu_stepper unit0_gear%s' % suffix))
                    gear = dict(parser.items('mmu_stepper unit0_gear%s' % suffix))
                    chain = dict(parser.items('neopixel _unit0_gate%d_leds' % gate))
                    button = dict(parser.items('gcode_button unit0_eject%d' % gate))
                    fan = dict(parser.items('fan_generic _unit0_fan%d' % gate))
                    self.assertEqual(tmc['uart_pin'], 'unit0:%s' % uart)
                    self.assertEqual(tmc['uart_address'], str(address))
                    self.assertEqual(gear['step_pin'], 'unit0:%s' % step)
                    self.assertEqual(gear['dir_pin'], '!unit0:%s' % direction[1:])
                    self.assertEqual(gear['enable_pin'], '!unit0:%s' % enable[1:])
                    self.assertEqual(chain['pin'], 'unit0:%s' % led_pins[gate])
                    self.assertEqual(chain['chain_count'], '5')
                    self.assertEqual(button['pin'], ('^!unit0:%s' % (
                        ('PA10', 'PD9', 'PD8', 'PC7', 'PC6')[gate])))
                    self.assertEqual(fan['pin'], 'unit0:%s' % fan_pins[gate])
                    self.assertIn('mmu_entry_switch_pin_%d' % gate, sensors)
                    self.assertIn('mmu_exit_switch_pin_%d' % gate, sensors)
                self.assertNotIn('mmu_stepper unit0_gear_%d' % lanes,
                                 parser.sections())
                self.assertNotIn('temperature_sensor unit0_Env0',
                                 parser.sections())
                self.assertIn('temperature_sensor _unit0_mcu',
                              parser.sections())
                self.assertFalse(any(section.startswith('controller_fan ')
                                     for section in parser.sections()))

                with cfg._env(cfg._SINGLE_UNIT_ENV):
                    kconfig = cfg._kconfig(profile.name, profile.syms)
                self.assertTrue(kconfig.is_enabled('MMU_HAS_ENVIRONMENT_SENSOR'))
                self.assertTrue(kconfig.is_enabled('EXTERNAL_ENVIRONMENT_SENSOR_SETUP'))
                self.assertEqual(kconfig.syms['PARAM_ENVIRONMENT_SENSOR_GATE_0'].visibility,
                                 0)

                rendered = cfg.render(profile)
                self.assertIn('https://github.com/jacksky6/TCA9548A-klipper-addon',
                              '\n'.join(rendered.values()))
                parser = cfg.assemble(rendered)
                unit = dict(parser.items('mmu_unit unit0'))
                self.assertEqual(unit['environment_sensors'].split(', '), [
                    'unit0_Env%d' % gate for gate in range(lanes)])
                self.assertFalse(any(section.startswith('temperature_sensor unit0_Env')
                                     for section in parser.sections()))

    def test_external_per_gate_environment_sensors_are_opt_in_for_emu_boards(self):
        from test.hh import cfg, profiles
        boards = (
            ('slb', profiles.EMU),
            ('ebb', profiles.EMU_EBB),
            ('other', profiles.EMU.derive(
                'emu_other_external_environment',
                syms={'MMU_HAS_PER_GATE_MCU': False, 'BOARD_TYPE_OTHER': True})),
            ('manual', profiles.EMU.derive(
                'emu_manual_external_environment',
                syms={'MMU_HAS_PER_GATE_MCU': False, 'BOARD_TYPE_MANUAL': True})),
        )
        for label, profile in boards:
            with self.subTest(board=label):
                with cfg._env(cfg._SINGLE_UNIT_ENV):
                    kconfig = cfg._kconfig(profile.name, profile.syms)
                self.assertNotEqual(kconfig.syms[
                    'BOOL_EXTERNAL_PER_GATE_ENVIRONMENT_SENSORS'].visibility, 0)
                self.assertFalse(kconfig.is_enabled('EXTERNAL_ENVIRONMENT_SENSOR_SETUP'))

                external = profile.derive(
                    'emu_%s_external_environment' % label,
                    syms={'BOOL_EXTERNAL_PER_GATE_ENVIRONMENT_SENSORS': True})
                parser = cfg.assemble(cfg.render(external))
                unit = dict(parser.items('mmu_unit unit0'))
                self.assertEqual(unit['environment_sensors'].split(', '), [
                    'unit0_Env%d' % gate for gate in range(5)])
                self.assertFalse(any(section.startswith('temperature_sensor unit0_Env')
                                     for section in parser.sections()))

    def test_ercf_vvd(self):
        """Two units, two selector classes, 13 gates - see TestMultiUnitMachine."""
        self._check('ercf_vvd')

    def test_each_profile_reaches_a_determinate_filament_state(self):
        """
        A powered-on machine with no filament must know it is unloaded. Anything else and
        HH tells the user to run MMU_RECOVER, which is what the error assertion catches -
        but assert the state directly too, since it is the thing that matters.
        """
        for name in BOOTABLE:
            with self.subTest(profile=name):
                hh = self._boot(name)
                self.assertEqual(hh.mmu.filament_pos, 0)    # FILAMENT_POS_UNLOADED

    def test_gate_count_matches_the_rendered_config(self):
        """Guards against a profile silently rendering a different machine."""
        from test.hh import cfg, profiles
        for name, (gates, _selector) in BOOTABLE.items():
            with self.subTest(profile=name):
                parser = cfg.assemble(cfg.render(profiles.get(name)))
                # SUMMED over units, so the multi-unit entry is checked against the same
                # total HH reports as num_gates rather than against unit0 alone.
                rendered = sum(int(dict(parser.items(section))['num_gates'])
                               for section in parser.sections()
                               if section.startswith('mmu_unit '))
                self.assertEqual(rendered, gates)


class TestMaxGatesPerUnit(unittest.TestCase):
    """Every per-gate option exists up to the most gates one unit can configure."""

    @staticmethod
    def _kconfig(name, syms, max_gates=None):
        from test.hh import cfg
        env = dict(cfg._SINGLE_UNIT_ENV)
        if max_gates:
            env['F_MAX_GATES'] = str(max_gates)
        with cfg._env(env):
            return cfg._kconfig(name, syms)

    def test_the_limit_defaults_to_12_and_is_saved(self):
        from test.hh import profiles
        tradrack = profiles.get('tradrack').syms
        for max_gates, expected in ((None, profiles.DEFAULT_MAX_GATES),
                                    (profiles.MAX_GATES, profiles.MAX_GATES)):
            with self.subTest(max_gates=max_gates):
                kc = self._kconfig('max_gates', tradrack, max_gates)
                self.assertEqual(int(kc.variables['max_gates'].expanded_value), expected)
                self.assertEqual(int(kc.variables['max_gate'].expanded_value), expected - 1)
                self.assertEqual(kc.syms['MAX_GATES'].str_value, str(expected))
                self.assertIn('PIN_ENTRY_SENSOR_%d' % (expected - 1), kc.syms)
                self.assertNotIn('PIN_ENTRY_SENSOR_%d' % expected, kc.syms)

    def test_a_saved_limit_is_kept_without_install_sh(self):
        import os
        import tempfile
        from test.hh import cfg, profiles
        with tempfile.TemporaryDirectory() as tmp:
            saved = os.path.join(tmp, '.mmu_config')
            with open(saved, 'w') as f:
                f.write('CONFIG_MAX_GATES=%d\n' % profiles.MAX_GATES)
            with cfg._env(dict(cfg._SINGLE_UNIT_ENV, KCONFIG_CONFIG=saved)):
                kc = cfg._kconfig('saved_max_gates', profiles.get('tradrack').syms)
        self.assertEqual(kc.syms['MAX_GATES'].str_value, str(profiles.MAX_GATES))

    def test_a_gate_count_above_the_limit_is_kept_and_warned(self):
        from test.hh import profiles
        tradrack = profiles.get('tradrack').syms
        self.assertFalse(self._kconfig('at_max_gates', dict(
            tradrack, PARAM_NUM_GATES=profiles.DEFAULT_MAX_GATES)).is_enabled('W35'))
        kc = self._kconfig('above_max_gates', dict(tradrack, PARAM_NUM_GATES=14))
        self.assertEqual(kc.syms['PARAM_NUM_GATES'].str_value, '14')
        self.assertTrue(kc.is_enabled('W35'))
        self.assertTrue(kc.is_enabled('SHOW_PER_UNIT_WARNINGS'))
        self.assertFalse(self._kconfig('raised_max_gates', dict(tradrack, PARAM_NUM_GATES=14),
                                       profiles.MAX_GATES).is_enabled('W35'))

    def test_every_entry_and_exit_sensor_pin_renders(self):
        from test.hh import cfg, profiles
        profile = profiles.get('tradrack_max_gates')
        sensors = dict(cfg.assemble(cfg.render(profile)).items('mmu_sensors unit0'))
        for gate in range(profiles.MAX_GATES):
            with self.subTest(gate=gate):
                self.assertEqual(sensors['mmu_entry_switch_pin_%d' % gate],
                                 profile.syms['PIN_ENTRY_SENSOR_%d' % gate])
                self.assertEqual(sensors['mmu_exit_switch_pin_%d' % gate],
                                 profile.syms['PIN_EXIT_SENSOR_%d' % gate])

    def test_every_sensor_boots(self):
        from test.hh import profiles
        hh = session('tradrack_max_gates')
        self.addCleanup(hh.close)
        hh.boot()
        self.assertEqual(hh.errors, [])
        last = profiles.MAX_GATES - 1
        self.assertFalse(hh.sensor('mmu_entry_%d' % last).present)
        self.assertFalse(hh.sensor('mmu_exit_%d' % last).present)

    def test_every_gear_stepper_renders(self):
        from test.hh import cfg, profiles
        profile = profiles.get('boxturtle_max_gates')
        parser = cfg.assemble(cfg.render(profile))
        last = profiles.MAX_GATES - 1
        gear = dict(parser.items('mmu_stepper unit0_gear_%d' % last))
        self.assertEqual(gear['step_pin'], profile.syms['PIN_GEAR_STEP_%d' % last])
        self.assertIn('tmc2209 mmu_stepper unit0_gear_%d' % last, parser.sections())


class TestMachineNfcDefaults(unittest.TestCase):
    """Machine-specific NFC defaults must override the generic Kconfig values."""

    def _defaults(self, profile_name, unit_name=None):
        from test.hh import cfg, profiles
        profile = profiles.get(profile_name)
        syms = dict(profile.syms)
        if unit_name is not None:
            syms = dict(next(unit.syms for unit in profile.units if unit.name == unit_name))
        # EMU offers NFC as an addition rather than forcing the hardware capability on.
        # Activate it here so the hidden runtime parameter derived from the menu bool is
        # resolved exactly as it will be in an NFC-equipped EMU configuration.
        syms['MMU_HAS_NFC_READER'] = True
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('%s-nfc-defaults' % profile_name, syms)
        return {
            name: kc.get(name)
            for name in (
                'PARAM_NFC_GATE_JOG_SCAN_WINDOW',
                'PARAM_NFC_PRELOAD_JOG_SCAN_WINDOW',
                'PARAM_NFC_GATE_CLEAR_DISTANCE',
                'PARAM_NFC_PRELOAD_CLEAR_DISTANCE',
                'PARAM_NFC_NEIGHBOR_CHECK',
            )
        }

    def test_emu(self):
        self.assertEqual(self._defaults('emu'), {
            'PARAM_NFC_GATE_JOG_SCAN_WINDOW': '0, 480',
            'PARAM_NFC_PRELOAD_JOG_SCAN_WINDOW': '0, 480',
            'PARAM_NFC_GATE_CLEAR_DISTANCE': '70',
            'PARAM_NFC_PRELOAD_CLEAR_DISTANCE': '70',
            'PARAM_NFC_NEIGHBOR_CHECK': '1',
        })

    def test_vivid(self):
        self.assertEqual(self._defaults('ercf_vvd', 'unit1'), {
            'PARAM_NFC_GATE_JOG_SCAN_WINDOW': '-300, 200',
            'PARAM_NFC_PRELOAD_JOG_SCAN_WINDOW': '-300, 200',
            'PARAM_NFC_GATE_CLEAR_DISTANCE': '-70',
            'PARAM_NFC_PRELOAD_CLEAR_DISTANCE': '-70',
            'PARAM_NFC_NEIGHBOR_CHECK': '1',
        })


class TestMachinePerGateI2cBus(unittest.TestCase):
    """
    Board files offer the per-gate i2c buses the board actually routes, by chipdef name,
    to both per-gate i2c consumers (environment sensor and NFC reader). The feature
    files carry no chipdef knowledge of their own.
    """

    def _nfc_profile(self, profile_name):
        from test.hh import cfg, profiles
        base = profiles.get(profile_name)
        syms = dict(base.syms)
        syms['MMU_HAS_NFC_READER'] = True
        syms['MMU_HAS_PER_GATE_NFC_READERS'] = True
        for gate in range(5):
            syms['CHOICE_NFC_READER_TYPE_PN532_%d' % gate] = True
        return base.derive('%s_per_gate_nfc_i2c' % profile_name, syms=syms)

    def _check_gates(self, profile, expected_bus):
        from test.hh import cfg, profiles
        parser = cfg.assemble(cfg.render(profile))
        for gate in range(5):
            with self.subTest(gate=gate):
                sensor = dict(parser.items('temperature_sensor unit0_Env%d' % gate))
                self.assertEqual(sensor['i2c_mcu'], 'unit0_gate%d' % gate)
                self.assertEqual(sensor['i2c_bus'], expected_bus)
                reader = dict(parser.items('mmu_nfc_reader unit0_nfc%d' % gate))
                self.assertEqual(reader['i2c_mcu'], 'unit0_gate%d' % gate)
                self.assertEqual(reader['i2c_bus'], expected_bus)

    def test_emu(self):
        self._check_gates(self._nfc_profile('emu'), 'i2c2_PB10_PB11')

    def test_emu_ebb(self):
        self._check_gates(self._nfc_profile('emu_ebb'), 'i2c3_PB3_PB4')

    def test_env_sensor_custom_bus_name(self):
        from test.hh import cfg, profiles
        base = profiles.get('emu')
        syms = dict(base.syms)
        syms['CHOICE_ENVIRONMENT_SENSOR_I2C_BUS_OTHER_0'] = True
        syms['PARAM_ENVIRONMENT_SENSOR_I2C_BUS_0'] = 'i2c1_PB6_PB7'
        parser = cfg.assemble(cfg.render(
            base.derive('emu_env_custom_bus', syms=syms)))
        self.assertEqual(
            dict(parser.items('temperature_sensor unit0_Env0'))['i2c_bus'],
            'i2c1_PB6_PB7')
        self.assertEqual(
            dict(parser.items('temperature_sensor unit0_Env1'))['i2c_bus'],
            'i2c2_PB10_PB11')

    def test_empty_custom_environment_bus_uses_hardware_default(self):
        from test.hh import cfg, profiles
        base = profiles.get('emu')
        syms = dict(base.syms)
        syms['CHOICE_ENVIRONMENT_SENSOR_I2C_BUS_OTHER_0'] = True
        syms['PARAM_ENVIRONMENT_SENSOR_I2C_BUS_0'] = ''
        parser = cfg.assemble(cfg.render(
            base.derive('emu_env_default_bus', syms=syms)))
        sensor = dict(parser.items('temperature_sensor unit0_Env0'))
        self.assertNotIn('i2c_bus', sensor)
        self.assertNotIn('i2c_software_scl_pin', sensor)
        self.assertNotIn('i2c_software_sda_pin', sensor)

    def test_software_environment_pins_still_render(self):
        from test.hh import cfg, profiles
        base = profiles.get('emu')
        syms = dict(base.syms)
        syms['CHOICE_ENVIRONMENT_SENSOR_I2C_SOFTWARE_0'] = True
        syms['PIN_ENVIRONMENT_SENSOR_I2C_SCL_0'] = 'unit0_gate0:PB6'
        syms['PIN_ENVIRONMENT_SENSOR_I2C_SDA_0'] = 'unit0_gate0:PB7'
        parser = cfg.assemble(cfg.render(
            base.derive('emu_env_software_bus', syms=syms)))
        sensor = dict(parser.items('temperature_sensor unit0_Env0'))
        self.assertNotIn('i2c_bus', sensor)
        self.assertEqual(sensor['i2c_software_scl_pin'], 'unit0_gate0:PB6')
        self.assertEqual(sensor['i2c_software_sda_pin'], 'unit0_gate0:PB7')

    def test_nfc_reader_custom_bus_name(self):
        from test.hh import cfg, profiles
        base = self._nfc_profile('emu')
        syms = dict(base.syms)
        syms['CHOICE_NFC_READER_I2C_BUS_OTHER_0'] = True
        syms['PARAM_NFC_READER_I2C_BUS_0'] = 'i2c1_PB6_PB7'
        parser = cfg.assemble(cfg.render(
            base.derive('emu_nfc_custom_bus', syms=syms)))
        self.assertEqual(
            dict(parser.items('mmu_nfc_reader unit0_nfc0'))['i2c_bus'],
            'i2c1_PB6_PB7')
        self.assertEqual(
            dict(parser.items('mmu_nfc_reader unit0_nfc1'))['i2c_bus'],
            'i2c2_PB10_PB11')

    def test_bus_members_are_only_offered_by_the_selected_board(self):
        """Members are declared in board files and depend on the board type."""
        from test.hh import cfg, profiles
        ebb = 'CHOICE_ENVIRONMENT_SENSOR_I2C_BUS_EBB_I2C3_PB3_PB4_0'
        slb = 'CHOICE_ENVIRONMENT_SENSOR_I2C_BUS_SLB_I2C2_PB10_PB11_0'
        for label, (offered, withheld) in {
            'emu': (slb, ebb),
            'emu_ebb': (ebb, slb),
        }.items():
            with self.subTest(machine=label):
                with cfg._env(cfg._SINGLE_UNIT_ENV):
                    kc = cfg._kconfig('%s_i2c_bus_members' % label,
                                      profiles.get(label).syms)
                self.assertGreater(kc.syms[offered].visibility, 0)
                self.assertEqual(kc.syms[withheld].visibility, 0)


class TestUnitDiagnostics(unittest.TestCase):

    def test_bad_unit_option_names_the_unit(self):
        from test.hh import install, profiles
        install()
        import configfile

        for base, option, value in ((profiles.TRADRACK, 'selector_servo', 'missing_servo'),
                                    (profiles.MMX, 'selector_servo', 'missing_servo'),
                                    (profiles.BOXTURTLE, 'fans', 'one_fan')):
            with self.subTest(profile=base.name, option=option):
                two = profiles.clone_across_units('two_units', base, ('left', 'right'))
                hh = session(two, config_edit=lambda fc: fc.set('mmu_unit right', option, value))
                self.addCleanup(hh.close)
                with self.assertRaises(configfile.error) as error:
                    hh.build()
                self.assertIn("Unit 'right':", str(error.exception))
                self.assertIn('fans' if option == 'fans' else '[mmu_servo missing_servo]', str(error.exception))

    def test_shared_extruder_and_unit_leds(self):
        from test.hh import profiles
        two = profiles.clone_across_units('two_boxes', profiles.BOXTURTLE, ('left', 'right'))
        hh = session(two, config_edit=lambda fc: fc.remove_section('tmc2209 extruder'))
        self.addCleanup(hh.close)
        with self.assertLogs(level='WARNING') as captured:
            hh.boot()
        self.assertEqual(hh.mmu.mmu_unit(4).unit_label, 'unit 1')
        self.assertEqual(hh.mmu.mmu_unit(4).get_status(0)['name'], 'right')
        hh.run_gcode('MMU_LED UNIT=right')
        hh.run_gcode('MMU_STATUS')
        self.assertTrue(any("Unit 0 ('left'):" in line for line in hh.console))
        self.assertTrue(any("Unit 1 ('right'):" in line for line in hh.console))
        self.assertEqual(hh.errors, [])
        self.assertTrue(any("Extruder 'extruder'" in line and "Units 0, 1:" in line for line in captured.output))
        self.assertTrue(any("Unit 1 ('right') LEDs" in line for line in hh.console))


class TestMultiUnitMachine(unittest.TestCase):
    """
    `ercf_vvd` is the only profile with two units, so everything here is unreachable
    elsewhere: contiguous gate numbering ACROSS units, per-unit selector classes and homing
    strategies, and a sparse per-gate device list.
    """

    @classmethod
    def setUpClass(cls):
        cls.hh = session('ercf_vvd')
        cls.hh.boot()

    @classmethod
    def tearDownClass(cls):
        cls.hh.close()

    def test_boots_clean(self):
        self.assertTrue(self.hh.fired('mmu:bootup'))
        self.assertEqual(self.hh.errors, [])

    def test_gates_are_numbered_contiguously_across_units(self):
        """
        unit1 owns gates 9-12, not 0-3. Every per-gate lookup in HH goes through
        mmu_unit(gate) + local_gate(gate), so an off-by-one here would silently address the
        wrong unit's hardware.
        """
        units = self.hh.mmu.mmu_machine.units
        self.assertEqual([(u.name, u.first_gate, u.num_gates) for u in units],
                         [('unit0', 0, 9), ('unit1', 9, 4)])
        self.assertEqual(self.hh.mmu.num_gates, 13)
        for gate, expected in ((0, 'unit0'), (8, 'unit0'), (9, 'unit1'), (12, 'unit1')):
            self.assertEqual(self.hh.mmu.mmu_unit(gate).name, expected,
                             'gate %d resolved to the wrong unit' % gate)

    def test_each_unit_keeps_its_own_selector_and_homing_strategy(self):
        """
        The units disagree on both, which is the point: a printer-wide assumption about
        either would pass on every other profile and fail here.
        """
        by_name = {u.name: u for u in self.hh.mmu.mmu_machine.units}
        self.assertEqual(type(by_name['unit0'].selector).__name__, 'LinearServoSelector')
        self.assertEqual(type(by_name['unit1'].selector).__name__, 'IndexedSelector')
        self.assertEqual(by_name['unit0'].p.gate_homing_endstop, 'encoder')
        self.assertEqual(by_name['unit1'].p.gate_homing_endstop, 'mmu_exit')

    def test_indexed_selector_self_calibrates_and_self_homes(self):
        """
        IndexedSelector marks itself homed and calibrated at handle_ready
        (mmu_indexed_selector.py:137-140) - "design doesn't need homing or calibration".
        Its LinearServoSelector neighbor does NOT, so this asserts the two coexist.
        """
        by_name = {u.name: u for u in self.hh.mmu.mmu_machine.units}
        self.assertTrue(by_name['unit1'].selector.is_homed)
        self.assertFalse(by_name['unit0'].selector.is_homed,
                         'unit0 is uncalibrated in the harness, so it must NOT claim homed')

    def test_per_gate_nfc_readers_are_shared_across_a_gate_pair(self):
        """
        The ViViD hand-writes two physical readers, each covering an adjacent gate pair
        (boards/custom/Kconfig.vvd:120-133), so nfc_readers renders DENSE - every gate
        populated, with gates 0/1 and 2/3 naming the SAME reader - rather than sparse.
        mmu_nfc_manager._lookup_or_create_reader dedupes by name for exactly this case
        ("Already created (e.g. shared between gates)").

        unit1 has CUSTOM_NFC_READER_SETUP set, which hides the generic wiring menu
        entirely (installer/Kconfig.nfc_reader), so it has no common reader of its own -
        that lives on unit0 instead (test_a_common_reader_can_coexist_with_per_gate_ones).
        """
        from test.hh import cfg, profiles
        parser = cfg.assemble(cfg.render(profiles.get('ercf_vvd')))
        raw = dict(parser.items('mmu_unit unit1'))['nfc_readers']
        self.assertEqual([p.strip() for p in raw.split(',')],
                         ['unit1_nfc01', 'unit1_nfc01', 'unit1_nfc23', 'unit1_nfc23'])

        unit1 = {u.name: u for u in self.hh.mmu.mmu_machine.units}['unit1']
        self.assertEqual(len(unit1.nfc_readers), 4)
        self.assertEqual([bool(r) for r in unit1.nfc_readers], [True, True, True, True])
        self.assertEqual(unit1.nfc_reader, '', 'unit1 must have no common reader')

    def test_a_common_reader_can_coexist_with_per_gate_ones(self):
        """
        THE regression test for blank-preserving getlist, moved here from unit1 once
        unit1's per-gate list stopped being sparse (see the test above). unit0 renders a
        common reader (the generic wiring prompts, unaffected by CUSTOM_NFC_READER_SETUP)
        alongside unit1's own per-gate list on the SAME multi-unit machine - two
        different mechanisms coexisting without either one clobbering the other.
        """
        unit0 = {u.name: u for u in self.hh.mmu.mmu_machine.units}['unit0']
        self.assertEqual(unit0.nfc_reader, 'unit0_nfc')
        self.assertEqual(unit0.nfc_readers, [])

    def test_vivid_custom_environment_sensor_is_not_generated_twice(self):
        from test.hh import cfg, profiles
        rendered = cfg.render(profiles.get('ercf_vvd'))
        hardware = rendered['config/base/mmu_hardware_unit1.cfg']
        self.assertEqual(
            hardware.count('[temperature_sensor unit1_env_left]'),
            1)

    def test_filament_heater_resolves(self):
        """
        ViViD selects MMU_HAS_HEATER, so [mmu_machine] carries filament_heater and
        mmu_unit.py:145-162 resolves it with the SENTINEL default - a missing
        heater_generic fake is a hard config error, not a skipped section.
        """
        unit1 = {u.name: u for u in self.hh.mmu.mmu_machine.units}['unit1']
        self.assertEqual(unit1.filament_heater, 'heater_generic unit1_heater')
        heater = self.hh.printer.lookup_object(unit1.filament_heater)
        self.assertIn('temperature', heater.get_status(0))

    def test_encoder_resolution_follows_the_binky_12_wheel(self):
        """
        Pinned in the profile rather than derived: ERCF 1.1 + MOD_BINKY now defaults to
        Binky-8 (1.469), but this machine has a Binky-12 (0.979).
        """
        encoder = self.hh.printer.lookup_object('mmu_encoder unit0')
        self.assertAlmostEqual(encoder.resolution, 0.979, places=4)


class TestSelectorCoverage(unittest.TestCase):
    """
    9 selector classes exist; 5 are reachable through a bootable profile. Recorded as a
    test so the gap is visible in the suite rather than only in a document.
    """

    def test_selector_registry_is_fully_populated(self):
        from extras.mmu.unit.selectors import SELECTOR_REGISTRY
        self.assertGreaterEqual(len(SELECTOR_REGISTRY), 8)

    def test_which_selectors_are_actually_exercised(self):
        exercised = ({selector for _gates, selector in BOOTABLE.values()}
                     | EXERCISED_BY_LATER_UNITS)
        self.assertEqual(
            exercised,
            {'VirtualSelector', 'LinearServoSelector', 'IndexedSelector', 'RotarySelector',
             'ServoSelector'},
            'update this and the README coverage map when a profile adds another selector '
            'type')


class TestProportionalBufferSensor(unittest.TestCase):
    """
    EMU's analog buffer sensor - the only place a shipped profile exercises the ADC path.

    A proportional sensor reports a normalized value in [-1.0, +1.0] and DERIVES the
    virtual filament_compression / filament_tension sensors from it by threshold, rather
    than reading switches. Those derived sensors have no switch_pin at all, which is what
    made this profile fail to load before the harness learned to dispatch by sensor kind.
    """

    def setUp(self):
        self.hh = session('emu')
        self.hh.boot()
        self.assertEqual(self.hh.errors, [])
        self.prop = self.hh.sensor('filament_proportional')
        self.sm = self.hh.mmu.sensor_manager

    def tearDown(self):
        self.hh.close()

    def compression(self):
        return self.sm.check_sensor('filament_compression')

    def tension(self):
        return self.sm.check_sensor('filament_tension')

    def test_an_adc_pin_really_is_bound(self):
        adc = self.hh.pins.of_type('adc')
        self.assertTrue(adc, 'EMU should bind an analog buffer pin')

    def test_resting_state_matches_the_configured_spring(self):
        """
        The buffer declares buffer_spring_state: tension, so at rest the analog reading
        must sit at the tension end and the derived tension sensor must be the one
        triggered. Expressed as a RAW VALUE and left to derive - forcing the virtual
        sensor directly leaves it stuck, because the derivation only re-evaluates on a
        threshold crossing.
        """
        unit = self.hh.mmu.mmu_unit(0)
        self.assertEqual(unit.buffer.buffer_spring_state, 'tension')
        self.assertAlmostEqual(self.prop.value, -1.0, places=2)
        self.assertTrue(self.tension())
        self.assertFalse(self.compression())

    def test_compression_end(self):
        self.prop.feed(self.prop.neutral_value() + self.prop.sensor._d_pos)
        self.assertAlmostEqual(self.prop.value, 1.0, places=2)
        self.assertTrue(self.compression())
        self.assertFalse(self.tension())

    def test_reading_is_normalised_not_raw(self):
        sensor = self.prop.sensor
        self.prop.feed(sensor._neutral_point)
        self.assertAlmostEqual(self.prop.value, 0.0, places=2)
        self.assertAlmostEqual(sensor.value_raw, sensor._neutral_point, places=3)

    def test_derived_sensors_have_no_switch_pin(self):
        """The property that broke this profile, pinned so it cannot regress silently."""
        for name in ('filament_tension', 'filament_compression'):
            with self.subTest(sensor=name):
                self.assertEqual(self.hh.sensor(name).kind, 'virtual')
        self.assertEqual(self.hh.sensor('filament_proportional').kind, 'proportional')
        self.assertEqual(self.hh.sensor('mmu_entry_0').kind, 'switch')


class TestProportionalVirtualSensorThresholds(unittest.TestCase):
    """
    The configured threshold is the assertion point on both sides of zero.  Once asserted,
    each virtual sensor releases one hysteresis interval inward, producing a stable neutral
    core and preventing chatter at the assertion boundary.
    """

    def setUp(self):
        self.hh = session('emu')
        self.hh.boot()
        self.prop = self.hh.sensor('filament_proportional')
        self.sensor = self.prop.sensor
        self.sm = self.hh.mmu.sensor_manager

    def tearDown(self):
        self.hh.close()

    def feed_normalised(self, value):
        """Feed a raw reading that normalizes to `value` in [-1, +1]."""
        span = self.sensor._d_pos if value >= 0 else self.sensor._d_neg
        self.prop.feed(self.sensor._neutral_point + value * span)
        return self.sensor.value

    def test_thresholds_are_symmetric_with_an_inward_release_band(self):
        self.assertAlmostEqual(self.sensor._vsensor_tension_trigger, -0.900, places=3)
        self.assertAlmostEqual(self.sensor._vsensor_tension_release, -0.864, places=3)
        self.assertAlmostEqual(self.sensor._vsensor_compression_release, 0.864, places=3)
        self.assertAlmostEqual(self.sensor._vsensor_compression_trigger, 0.900, places=3)

    def test_a_centred_filament_reads_neither(self):
        self.feed_normalised(0.0)
        self.assertFalse(self.sm.check_sensor('filament_tension'))
        self.assertFalse(self.sm.check_sensor('filament_compression'))

    def test_moderate_tension_is_neutral(self):
        self.feed_normalised(-0.5)
        self.assertFalse(self.sm.check_sensor('filament_tension'))
        self.assertFalse(self.sm.check_sensor('filament_compression'))

    def test_tension_uses_state_dependent_hysteresis(self):
        self.feed_normalised(-0.91)
        self.assertTrue(self.sm.check_sensor('filament_tension'))
        self.feed_normalised(-0.88)
        self.assertTrue(self.sm.check_sensor('filament_tension'),
                        'tension should remain asserted inside its hysteresis band')
        self.feed_normalised(-0.86)
        self.assertFalse(self.sm.check_sensor('filament_tension'))

    def test_compression_uses_state_dependent_hysteresis(self):
        self.feed_normalised(0.91)
        self.assertTrue(self.sm.check_sensor('filament_compression'))
        self.feed_normalised(0.88)
        self.assertTrue(self.sm.check_sensor('filament_compression'),
                        'compression should remain asserted inside its hysteresis band')
        self.feed_normalised(0.86)
        self.assertFalse(self.sm.check_sensor('filament_compression'))

    def test_can_jump_directly_between_extremes(self):
        self.feed_normalised(-1.0)
        self.assertTrue(self.sm.check_sensor('filament_tension'))
        self.feed_normalised(1.0)
        self.assertFalse(self.sm.check_sensor('filament_tension'))
        self.assertTrue(self.sm.check_sensor('filament_compression'))


class TestAdcCompatMatrixOnRealMachine(unittest.TestCase):
    """
    The ADC compat shim across all six combinations, on a real machine rather than in
    isolation: 3 Klipper API generations x 2 callback payload shapes. Only one combination
    ever runs on a given Klipper, so the rest is dead code that only a matrix reaches.
    (test_mmu_adc_compat.py covers the shim's own logic; this proves a whole machine boots
    and reads correctly under each.)
    """

    def test_every_api_and_payload_combination_boots_and_reads(self):
        for api in ('new', 'old', 'oldest'):
            for payload in ('pair', 'samples'):
                with self.subTest(api=api, payload=payload):
                    hh = session('emu', adc_api=api, adc_payload=payload)
                    try:
                        hh.boot()
                        self.assertEqual(hh.errors, [])
                        prop = hh.sensor('filament_proportional')
                        # resting value derived through this API/payload combination
                        self.assertAlmostEqual(prop.value, -1.0, places=2)
                        prop.feed(prop.neutral_value() + prop.sensor._d_pos)
                        self.assertAlmostEqual(prop.value, 1.0, places=2)
                    finally:
                        hh.close()


class TestLedEffectParams(unittest.TestCase):
    """The [mmu_leds] effect_* options come from PARAM_EFFECT_* Kconfig tokens; EMU
    overrides some of them and defines unit-scoped effects in PARAM_MISC_LED_EFFECTS."""

    EMU_EFFECTS = ('mmu_static_white', 'mmu_static_white_dim', 'mmu_static_red')
    COLORS = {'logo_effect': '(0, 0, 0.3)', 'white_light': '(1, 1, 1)',
              'black_light': '(.01, 0, .02)', 'empty_light': '(0, 0, 0)',
              'filament_color_intensity': '0.5'}
    COLOR_PARAMS = ('PARAM_WHITE_LIGHT', 'PARAM_BLACK_LIGHT', 'PARAM_EMPTY_LIGHT',
                    'PARAM_FILAMENT_COLOR_INTENSITY')

    def _leds(self, profile, unit='unit0'):
        from test.hh import cfg, profiles
        if isinstance(profile, str):
            profile = profiles.get(profile)
        parser = cfg.assemble(cfg.render(profile))
        return parser, dict(parser.items('mmu_leds %s' % unit))

    @staticmethod
    def _canonical(value):
        return re.sub(r'\s+', ' ', value).strip()

    def test_stock_defaults_match_the_previous_template(self):
        _, leds = self._leds('boxturtle')
        effects = {o: self._canonical(v) for o, v in leds.items() if o.startswith('effect_')}
        self.assertEqual(len(effects), 25)
        self.assertEqual(effects['effect_gate_available'], 'mmu_static_green, (0, 0.5, 0)')
        self.assertEqual(effects['effect_error'], 'mmu_red_strobe, (1, 0, 0), 10')
        self.assertEqual(effects['effect_td1_fail'], 'mmu_red_strobe, (1, 0, 0), 3')

    def test_stock_colors_match_the_previous_template(self):
        for name in ('boxturtle', 'emu'):
            with self.subTest(profile=name):
                _, leds = self._leds(name)
                self.assertEqual({o: leds[o] for o in self.COLORS}, self.COLORS)

    def test_menuconfig_colors_render(self):
        from test.hh import profiles
        profile = profiles.get('boxturtle').derive(
            'boxturtle_led_color_param',
            syms={'BOOL_CUSTOMIZE_LED_EFFECTS': True,
                  'PARAM_WHITE_LIGHT': '(0.8, 0.8, 0.8)',
                  'PARAM_FILAMENT_COLOR_INTENSITY': '0.25'})
        _, leds = self._leds(profile)
        self.assertEqual(leds['white_light'], '(0.8, 0.8, 0.8)')
        self.assertEqual(leds['filament_color_intensity'], '0.25')
        self.assertEqual(leds['black_light'], '(.01, 0, .02)')

    def test_logo_effect_accepts_off_rgb_and_effect_names(self):
        from test.hh import profiles
        for value, expected in (('off', 'off'), ('(0, 0.5, 1)', (0.0, 0.5, 1.0)),
                                ('mmu_rainbow', 'mmu_rainbow')):
            with self.subTest(value=value):
                syms = ({'CHOICE_LOGO_EFFECT_OFF': True} if value == 'off' else
                        {'CHOICE_LOGO_EFFECT_CUSTOM': True, 'PARAM_LOGO_EFFECT_CUSTOM': value})
                syms.update(PARAM_CHAIN_COUNT=5, PARAM_LOGO_LEDS='neopixel:_unit0_leds (5)')
                profile = profiles.get('boxturtle').derive(
                    'boxturtle_logo_effect_%s' % re.sub(r'\W', '', value), syms=syms)
                _, leds = self._leds(profile)
                self.assertEqual(leds['logo_effect'], value)
                hh = session(profile)
                try:
                    hh.boot()
                    self.assertEqual(hh.errors, [])
                    self.assertEqual(hh.mmu.mmu_unit(0).leds.logo_effect, expected)
                finally:
                    hh.close()

    def test_emu_overrides_only_its_effects(self):
        _, stock = self._leds('boxturtle')
        parser, emu = self._leds('emu')
        differing = {o for o in stock if o.startswith('effect_')
                     and self._canonical(stock[o]) != self._canonical(emu[o])}
        self.assertEqual(differing, {'effect_gate_available', 'effect_gate_available_sel',
                                     'effect_gate_empty_sel', 'effect_loading',
                                     'effect_loading_extruder', 'effect_unloading',
                                     'effect_unloading_extruder', 'effect_checking'})
        self.assertEqual(emu['effect_gate_available'].split(',')[0], 'mmu_static_white_dim_unit0')
        for name in self.EMU_EFFECTS:
            self.assertEqual(parser.get('mmu_led_effect %s_unit0' % name, 'unit'), 'unit0')

    def test_stock_machines_define_no_extra_effects(self):
        parser, _ = self._leds('boxturtle')
        self.assertFalse([s for s in parser.sections() if s.startswith('mmu_led_effect')
                          and s.endswith('_unit0')])

    def test_menuconfig_value_renders(self):
        from test.hh import profiles
        profile = profiles.get('boxturtle').derive(
            'boxturtle_led_effect_param',
            syms={'BOOL_CUSTOMIZE_LED_EFFECTS': True,
                  'PARAM_EFFECT_ERROR': 'mmu_sparkle, (1, 0, 0), 5'})
        _, leds = self._leds(profile)
        self.assertEqual(self._canonical(leds['effect_error']), 'mmu_sparkle, (1, 0, 0), 5')

    def test_menu_is_shown_by_the_flag_and_defaults_apply_while_hidden(self):
        from test.hh import cfg, profiles
        for name, flag, value in (('boxturtle', False, 'mmu_static_green, (0, 0.5, 0)'),
                                  ('emu', False, 'mmu_static_white_dim_unit0, (0.1, 0.1, 0.1)'),
                                  ('boxturtle', True, 'mmu_static_green, (0, 0.5, 0)')):
            with self.subTest(profile=name, flag=flag):
                with cfg._env(cfg._SINGLE_UNIT_ENV):
                    kc = cfg._kconfig('led_effect_flag_%s_%s' % (name, flag), dict(
                        profiles.get(name).syms, BOOL_CUSTOMIZE_LED_EFFECTS=flag))
                self.assertEqual(kc.syms['PARAM_EFFECT_GATE_AVAILABLE'].visibility > 0, flag)
                self.assertEqual(self._canonical(kc.get('PARAM_EFFECT_GATE_AVAILABLE')), value)
                # Every effect prompt sits in the menuconfig's submenu (separator comments aside)
                node, children = kc.syms['BOOL_CUSTOMIZE_LED_EFFECTS'].nodes[0], []
                self.assertTrue(node.is_menuconfig)
                child = node.list
                while child:
                    if hasattr(child.item, 'name'):
                        children.append(child.item.name)
                    child = child.next
                self.assertEqual(tuple(children[:4]), self.COLOR_PARAMS)
                self.assertEqual(len(children), 29)
                self.assertTrue(all(c.startswith('PARAM_EFFECT_') for c in children[4:]), children)

    def test_two_emus_define_their_own_effects_on_their_own_unit(self):
        from test.hh import profiles
        two = profiles.clone_across_units('two_emus', profiles.get('emu'), ('unit0', 'unit1'),
                                          description='two EMUs')
        for unit in ('unit0', 'unit1'):
            parser, leds = self._leds(two, unit)
            self.assertEqual(leds['effect_gate_available'].split(',')[0],
                             'mmu_static_white_dim_%s' % unit)
            for name in self.EMU_EFFECTS:
                self.assertEqual(parser.get('mmu_led_effect %s_%s' % (name, unit), 'unit'), unit)
        hh = session(two)
        try:
            hh.boot()
            self.assertEqual(hh.errors, [])
            effects = hh.printer.lookup_object('mmu_led_effect').effects
            for unit in ('unit0', 'unit1'):
                scoped = [e for e in effects if 'mmu_static_white_%s' % unit in e.name]
                self.assertTrue(scoped, unit)
                self.assertTrue(all(chain.startswith('%s_mmu_' % unit)
                                    for e in scoped for chain in e.configChains))
        finally:
            hh.close()

    def test_unknown_effect_unit_is_rejected(self):
        hh = session('emu')
        try:
            hh.boot()
            from extras.mmu_led_effect import MmuLedEffect
            section = 'mmu_led_effect mmu_static_white_unit0'
            hh.fileconfig.set(section, 'unit', 'typo')
            with self.assertRaisesRegex(Exception, "Unknown MMU unit 'typo'"):
                MmuLedEffect(hh.config.getsection(section))
        finally:
            hh.close()

class TestSelectorMicrosteps(unittest.TestCase):
    """[mmu_stepper <unit>_selector] microsteps comes from PARAM_SELECTOR_MICROSTEPS."""

    def _microsteps(self, profile):
        from test.hh import cfg
        return cfg.assemble(cfg.render(profile)).get('mmu_stepper unit0_selector', 'microsteps')

    def test_default_matches_the_previous_template(self):
        from test.hh import profiles
        self.assertEqual(self._microsteps(profiles.get('tradrack')), '16')

    def test_menuconfig_value_renders(self):
        from test.hh import profiles
        profile = profiles.get('tradrack').derive(
            'tradrack_selector_microsteps', syms={'PARAM_SELECTOR_MICROSTEPS': 8})
        self.assertEqual(self._microsteps(profile), '8')


if __name__ == '__main__':
    unittest.main()


class TestServoCutterAtMmu(unittest.TestCase):
    def test_a_toolchange_cuts_the_unloaded_filament_at_the_mmu(self):
        hh = session('ercf_mmu_cutter')
        self.addCleanup(hh.close)
        hh.boot(calibrate=True, gates_loaded_at=TIP_AT_GATE, prime=True)
        self.assertTrue(hh.mmu.has_mmu_cutter)
        self.assertEqual(hh.mmu.p.form_tip_macro, '')
        hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        self.assertNotIn('Servo cutter closed', ' '.join(hh.console).replace('\xa0', ' '))
        hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertIn('Servo cutter closed', ' '.join(hh.console).replace('\xa0', ' '))
        self.assertEqual(hh.mmu.gate_selected, 1)


class TestErcfQuattroBox(unittest.TestCase):
    def test_shared_buffer_separate_encoders_and_filament_sensors(self):
        hh = session('ercf_quattrobox')
        self.addCleanup(hh.close)
        hh.boot(calibrate=True, selected_gate=0)
        self.assertEqual(hh.errors, [])
        ercf, quattro = hh.mmu.mmu_machine.units
        self.assertEqual([(u.first_gate, u.num_gates) for u in (ercf, quattro)],
                         [(0, 8), (8, 4)])
        self.assertEqual(ercf.selector_type, 'LinearServoSelector')
        self.assertEqual(quattro.selector_type, 'VirtualSelector')
        self.assertIs(ercf.buffer, quattro.buffer)
        self.assertIsNot(ercf.encoder, quattro.encoder)
        sensors = hh.sensors()
        for gate in range(12):
            self.assertIn('mmu_entry_%d' % gate, sensors)
        for gate in range(8):
            self.assertNotIn('mmu_exit_%d' % gate, sensors)
        for gate in range(8, 12):
            self.assertIn('mmu_exit_%d' % gate, sensors)
        for name in ('unit0:mmu_shared_exit', 'unit1:mmu_shared_exit',
                     'default:extruder', 'default:toolhead',
                     'unit0:filament_compression', 'unit0:filament_tension'):
            self.assertIn(name, sensors)
        self.assertTrue(ercf.buffer.tension_sensor.runout_helper.filament_present)
        model = hh.filament()
        geometry = model.buffers['unit0']
        geometry['travel'][0] = geometry['maxrange']
        model.sync(0)
        self.assertTrue(ercf.buffer.compression_sensor.runout_helper.filament_present)
        self.assertFalse(ercf.buffer.tension_sensor.runout_helper.filament_present)
