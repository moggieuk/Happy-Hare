# Happy Hare test harness - switch order and filament position boundaries.
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest

from test.hh import session

logging.getLogger().setLevel(logging.CRITICAL)

HOMED_GATE, HOMED_ENTRY, LOADED = 1, 5, 10


class SensorPathTest(unittest.TestCase):
    def boot(self, profile='boxturtle', gate=0):
        hh = session(profile)
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        self.mmu = hh.mmu
        self.mmu.select_gate(gate)
        self.sm = self.mmu.sensor_manager
        return self.sm

    def set_switch(self, gate, name, state):
        helper = self.sm.gate_sensors[gate][name].runout_helper
        helper.sensor_enabled = state is not None
        helper.filament_present = state is True

    def test_homing_boundary_belongs_to_the_loaded_side(self):
        sm = self.boot()
        self.set_switch(0, 'mmu_entry', True)
        self.set_switch(0, 'mmu_exit', None)
        self.set_switch(0, 'mmu_shared_exit', False)
        for loading, before, after in (
            (True, [('mmu_entry', True), ('mmu_exit', None), ('mmu_shared_exit', False)], []),
            (False, [('mmu_entry', True), ('mmu_exit', None)], [('mmu_shared_exit', False)]),
        ):
            with self.subTest(loading=loading):
                self.assertEqual(list(sm.get_sensors_before(HOMED_GATE, 0, loading).items()), before)
                self.assertEqual(list(sm.get_sensors_after(HOMED_GATE, 0, loading).items()), after)
                self.assertIs(sm.check_any_sensors_before(HOMED_GATE, 0, loading), True)
                self.assertIs(sm.check_all_sensors_before(HOMED_GATE, 0, loading), not loading)
                self.assertIs(sm.check_any_sensors_after(HOMED_GATE, 0, loading), None if loading else False)
                self.assertIs(sm.check_all_sensors_after(HOMED_GATE, 0, loading), None if loading else False)

    def test_switch_boundary_is_exclusive_even_when_disabled(self):
        sm = self.boot()
        self.set_switch(0, 'mmu_entry', True)
        self.set_switch(0, 'mmu_exit', None)
        self.set_switch(0, 'mmu_shared_exit', False)
        for loading in (True, False):
            self.assertEqual(sm.get_sensors_before('mmu_exit', 0, loading), {'mmu_entry': True})
            self.assertEqual(sm.get_sensors_after('mmu_exit', 0, loading), {'mmu_shared_exit': False})
        self.assertEqual(sm.get_sensors_after('mmu_entry', 0), {'mmu_exit': None, 'mmu_shared_exit': False})
        self.assertIs(sm.check_any_sensors_before('mmu_exit', 0), True)
        self.assertIs(sm.check_all_sensors_after('mmu_exit', 0), False)
        self.assertEqual(sm.get_sensors_before('unknown', 0), {})
        self.assertEqual(sm.get_sensors_after('unknown', 0), {})

    def test_disabled_is_unknown_and_absent_is_omitted(self):
        sm = self.boot('encoder_shared')
        self.set_switch(0, 'extruder', None)
        self.set_switch(0, 'toolhead', None)
        self.assertEqual(sm.get_sensors_before(LOADED, 0), {'extruder': None, 'toolhead': None})
        self.assertIsNone(sm.check_all_sensors_in_path())
        self.assertIsNone(sm.check_any_sensors_in_path())
        self.assertIsNone(sm.check_for_runout())
        self.assertEqual(sm.sensors_clear_after('mmu_entry', 0), [])
        self.set_switch(0, 'extruder', False)
        self.assertEqual(sm.sensors_clear_after('mmu_entry', 0), ['extruder'])

    def test_private_exit_is_a_position_only_when_parking_retracts(self):
        sm = self.boot('ercf_vvd_buffers', 10)
        p = self.mmu.mmu_unit(10).p
        self.assertEqual(p.gate_homing_endstop, 'mmu_exit')
        self.set_switch(10, 'mmu_exit', False)
        for distance in (10., 0., -10.):
            with self.subTest(distance=distance):
                p.gate_parking_distance = distance
                self.assertEqual('mmu_exit' in sm.get_all_sensors_for_gate(10), distance < 0)
                self.assertIn('mmu_exit', sm.sensors_clear_after('mmu_entry', 10))

    def test_non_selected_gate_across_units(self):
        sm = self.boot('ercf_vvd_buffers')
        self.set_switch(10, 'mmu_entry', True)
        self.set_switch(10, 'mmu_exit', False)
        self.assertIn('mmu_exit', sm.sensors_clear_after('mmu_entry', 10))
        self.assertEqual(sm.sensors_contradicting_runout('mmu_exit', 10), ['mmu_entry'])
        self.assertEqual(self.mmu.gate_selected, 0)

    def test_no_bowden_alias_keeps_both_positions(self):
        sm = self.boot('3ms')
        self.set_switch(0, 'extruder', False)
        self.assertEqual(sm.sensors_clear_after('mmu_entry', 0), ['mmu_shared_exit', 'extruder'])
        self.assertEqual(sm.get_sensors_after(HOMED_GATE, 0), {'extruder': False})

    def test_bypass_and_unknown_gate(self):
        sm = self.boot('ercf_mmu_cutter')
        self.mmu.select_bypass()
        self.assertEqual(list(sm.get_sensors_before(LOADED, -2)), ['extruder', 'toolhead'])
        self.assertEqual(list(sm.get_sensors_after(HOMED_ENTRY, -2)), ['toolhead'])
        self.mmu._set_gate_selected(-1)
        self.assertEqual(sm.get_sensors_before(LOADED, -1), {})
        self.assertEqual(sm.get_sensors_after(HOMED_GATE, -1), {})

    def test_numeric_query_uses_requested_gate_and_unit(self):
        sm = self.boot('ercf_vvd_buffers')
        self.set_switch(0, 'mmu_entry', False)
        self.set_switch(10, 'mmu_entry', True)
        self.set_switch(10, 'mmu_exit', True)
        self.set_switch(10, 'extruder', True)
        self.set_switch(10, 'toolhead', None)
        self.assertEqual(sm.get_sensors_before(HOMED_GATE, 10), {'mmu_entry': True, 'mmu_exit': True})
        self.assertEqual(sm.get_sensors_after(HOMED_GATE, 10), {'extruder': True, 'toolhead': None})
        self.assertIs(sm.check_all_sensors_before(HOMED_GATE, 10), True)
        self.assertIs(sm.check_any_sensors_after(HOMED_GATE, 10), True)
        self.assertIs(sm.check_sensor('mmu_entry'), False)
        self.assertEqual(self.mmu.gate_selected, 0)

    def test_entry_alone_cannot_select_a_gate(self):
        self.boot('ercf_mmu_cutter')
        self.set_switch(1, 'mmu_entry', True)
        self.assertIsNone(self.mmu.gate_maps.validate_gate_selected())

    def test_exit_must_clear_after_both_parking_and_preload(self):
        self.boot('ercf_vvd_buffers')
        self.set_switch(10, 'mmu_entry', True)
        self.set_switch(10, 'mmu_exit', True)
        p = self.mmu.mmu_unit(10).p
        for park, preload, expected in ((10., 10., None), (-10., 0., None), (0., -10., None), (-10., -10., 10)):
            with self.subTest(park=park, preload=preload):
                p.gate_parking_distance = park
                p.gate_preload_parking_distance = preload
                self.assertEqual(self.mmu.gate_maps.validate_gate_selected(), expected)

    def test_shared_exit_requires_one_unambiguous_lane(self):
        self.boot()
        validate = self.mmu.gate_maps.validate_gate_selected
        self.set_switch(0, 'mmu_shared_exit', True)
        self.assertIsNone(validate())
        self.set_switch(1, 'mmu_entry', True)
        self.set_switch(1, 'mmu_exit', True)
        self.assertEqual(validate(), 1)
        self.mmu.mmu_unit(0).p.gate_parking_distance = 0.
        self.assertIsNone(validate())
        self.mmu.mmu_unit(0).p.gate_parking_distance = -100.
        for state in (None, True):
            self.set_switch(2, 'mmu_exit', state)
            self.assertIsNone(validate())
        self.set_switch(2, 'mmu_exit', False)
        for name in ('mmu_entry', 'mmu_exit', 'mmu_shared_exit'):
            for state in (False, None):
                with self.subTest(name=name, state=state):
                    self.set_switch(1, name, state)
                    self.assertIsNone(validate())
            self.set_switch(1, name, True)

    def test_startup_corrects_only_a_unique_feeding_gate(self):
        for lanes, saved, expected in (((1,), 0, 1), ((1, 2), 2, 2)):
            with self.subTest(lanes=lanes):
                hh = session('boxturtle')
                try:
                    def seed():
                        hh.mmu.filament_pos = LOADED
                        self.sm = hh.mmu.sensor_manager
                        for gate in lanes:
                            self.set_switch(gate, 'mmu_entry', True)
                            self.set_switch(gate, 'mmu_exit', True)
                        self.set_switch(1, 'mmu_shared_exit', True)

                    hh.boot(calibrate=True, selected_gate=saved, selected_tool=saved, pre_bootup=seed)
                    self.assertEqual(hh.errors, [])
                    self.assertEqual(hh.mmu.gate_selected, expected)
                finally:
                    hh.close()
