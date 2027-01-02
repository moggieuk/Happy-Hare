# Happy Hare test harness - the sensors seen while the bypass is selected.
#
#   ./venv/bin/python -m unittest test.test_mmu_bypass_sensors
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest
from unittest import mock

from test.hh import session

logging.getLogger().setLevel(logging.CRITICAL)


class BypassSensorsTestCase(unittest.TestCase):
    def test_a_bypass_no_unit_owns_keeps_the_toolhead_sensors(self):
        hh = session('qidi_plus4')
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        self.assertIsNone(hh.mmu.mmu_machine.unit_with_bypass)
        toolhead = {name for name in hh.mmu.sensor_manager.get_status() if name in ('extruder', 'toolhead')}
        self.assertTrue(toolhead)
        hh.mmu.select_bypass()
        self.assertEqual(set(hh.mmu.sensor_manager.get_status()), toolhead)


    def test_a_bypass_with_no_servo_angle_selects_without_an_error(self):
        hh = session('pico_mmu')
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        hh.run_gcode('MMU_SELECT_BYPASS')
        self.assertEqual(hh.errors, [])
        self.assertEqual(hh.mmu.gate_selected, -2)


class BypassLoadTestCase(unittest.TestCase):
    def test_a_bypass_load_reaches_the_toolhead_sensor(self):
        hh = session('ercf_mmu_cutter')
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        hh.heat_extruder()
        hh.run_gcode('MMU_SELECT BYPASS=1')
        hh.run_gcode('MMU_LOAD')
        self.assertEqual(hh.errors, [])
        self.assertEqual(hh.mmu.filament_pos, 10)
        self.assertTrue(hh.mmu.sensor_manager.get_status()['toolhead'])
        hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(hh.errors, [])
        self.assertEqual(hh.mmu.filament_pos, 0)

    def test_an_unloaded_bypass_filament_is_out_of_the_extruder_sensor_once_a_gate_is_selected(self):
        hh = session('ercf_vvd')
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        hh.heat_extruder()
        hh.run_gcode('MMU_SELECT BYPASS=1')
        hh.run_gcode('MMU_LOAD')
        hh.run_gcode('MMU_UNLOAD')
        hh.run_gcode('MMU_SELECT GATE=7')
        self.assertEqual(hh.errors, [])
        self.assertFalse(hh.mmu.sensor_manager.get_status()['extruder'])


class BypassRecoveryTestCase(unittest.TestCase):
    def boot(self, profile='qidi_plus4'):
        hh = session(profile)
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        self.assertEqual(hh.errors, [])
        hh.mmu.select_bypass()
        return hh

    def test_entry_only_insertion_does_not_claim_a_completed_load(self):
        for command in ('MMU_RECOVER', 'MMU_RECOVER BYPASS=1'):
            with self.subTest(command=command):
                hh = self.boot()
                mmu = hh.mmu
                mmu.set_filament_pos_state(-1)
                mmu.sensor_manager.get_sensor_obj('extruder').runout_helper.filament_present = True
                hh.run_gcode(command)
                self.assertEqual(hh.errors, [])
                self.assertEqual(mmu.filament_pos, 0)

    def test_automatic_recovery_of_entry_only_insertion(self):
        hh = self.boot()
        mmu = hh.mmu
        mmu.set_filament_pos_state(-1)
        mmu.sensor_manager.get_sensor_obj('extruder').runout_helper.filament_present = True
        mmu.recover_filament_pos(can_heat=False)
        self.assertEqual(mmu.filament_pos, 0)

    def test_bootup_does_not_promote_entry_only_insertion_to_loaded(self):
        hh = self.boot()
        mmu = hh.mmu
        mmu.set_filament_pos_state(0)
        mmu.sensor_manager.get_sensor_obj('extruder').runout_helper.filament_present = True
        hh.run_gcode('__MMU_BOOTUP')
        self.assertEqual(hh.errors, [])
        self.assertEqual(mmu.filament_pos, 0)

    def test_entry_only_keeps_a_previously_completed_load(self):
        hh = self.boot()
        mmu = hh.mmu
        mmu.set_filament_pos_state(10)
        mmu.sensor_manager.get_sensor_obj('extruder').runout_helper.filament_present = True
        hh.run_gcode('MMU_RECOVER')
        self.assertEqual(mmu.filament_pos, 10)
        mmu.sensor_manager.get_sensor_obj('extruder').runout_helper.filament_present = False
        hh.run_gcode('MMU_RECOVER')
        self.assertEqual(mmu.filament_pos, 0)

    def test_bypass_tool_with_unknown_gate_recovers_as_bypass(self):
        hh = self.boot()
        mmu = hh.mmu
        mmu._set_gate_selected(-1)
        mmu.set_filament_pos_state(-1)
        mmu.sensor_manager.get_sensor_obj('extruder').runout_helper.filament_present = True
        hh.run_gcode('MMU_RECOVER')
        self.assertEqual(hh.errors, [])
        self.assertEqual(mmu.gate_selected, -2)
        self.assertEqual(mmu.filament_pos, 0)

    def test_bootup_in_bypass_is_quiet(self):
        hh = self.boot()
        mmu = hh.mmu
        for name in ('extruder', 'toolhead'):
            sensor = mmu.sensor_manager.get_sensor_obj(name)
            if sensor:
                sensor.runout_helper.sensor_enabled = False
        mmu.set_filament_pos_state(0)
        seen = len(hh.console)
        hh.run_gcode('__MMU_BOOTUP')
        output = '\n'.join(hh.console[seen:])
        self.assertNotIn('Attempting to recover', output)
        self.assertNotIn('Making assumption', output)

    def test_explicit_loaded_override_still_works(self):
        hh = self.boot()
        hh.run_gcode('MMU_RECOVER BYPASS=1 LOADED=1')
        self.assertEqual(hh.mmu.filament_pos, 10)
        hh.run_gcode('MMU_RECOVER LOADED=0')
        self.assertEqual(hh.mmu.filament_pos, 0)


class BypassUnitTestCase(unittest.TestCase):
    def boot(self, owner=None, first_has_sensors=True):
        from test.hh.bootstrap import PRINTER_STUB
        from test.hh.profiles import EXTRA_EXTRUDER_STUB

        def edit(fc):
            for index in (0, 1):
                fc.set('mmu_unit unit%d' % index, 'show_bypass', str(int(owner == index)))
            fc.add_section('mmu_toolhead second')
            for key, value in fc.items('mmu_toolhead default'):
                fc.set('mmu_toolhead second', key, value)
            fc.set('mmu_toolhead second', 'extruder_switch_pin', 'unit1:bypass_entry')
            fc.set('mmu_toolhead second', 'toolhead_switch_pin', 'unit1:bypass_toolhead')
            fc.set('mmu_unit unit1', 'toolhead', 'second')
            if not first_has_sensors:
                fc.remove_option('mmu_toolhead default', 'extruder_switch_pin')
                fc.remove_option('mmu_toolhead default', 'toolhead_switch_pin')

        hh = session('ercf_vvd_dual_extruder', config_edit=edit,
                     printer_stub=PRINTER_STUB + EXTRA_EXTRUDER_STUB)
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        self.assertEqual(hh.errors, [])
        return hh

    def assert_bypass_unit(self, hh, index):
        mmu = hh.mmu
        unit = mmu.mmu_machine.units[index]
        self.assertIs(mmu.mmu_unit(), unit)
        self.assertEqual(mmu.unit_selected, index)
        self.assertIs(mmu.drive(), unit.drive_obj(-2))
        self.assertEqual(mmu.mmu_unit().extruder_name(), 'extruder' if index == 0 else 'extruder1')
        sm = mmu.sensor_manager
        for name, sensor in unit.toolhead_wrapper.sensors.items():
            self.assertIs(sm.get_sensor_obj(name), sensor)
            self.assertEqual(sm.get_qualified_endstop_name(name), '%s:%s' % (unit.toolhead_wrapper.name, name))

    def test_queries_read_the_requested_toolhead_without_selecting_it(self):
        hh = self.boot(owner=1)
        hh.mmu.select_gate(0)
        sm = hh.mmu.sensor_manager
        sm.gate_sensors[0]['extruder'].runout_helper.filament_present = False
        sm.gate_sensors[9]['extruder'].runout_helper.filament_present = True
        for gate in (9, -2):
            self.assertIs(sm.get_sensors_after(4, gate)['extruder'], True)
            self.assertIs(sm.get_all_sensors_for_gate(gate)['extruder'], True)
        self.assertIs(sm.check_sensor('extruder'), False)
        self.assertEqual(hh.mmu.gate_selected, 0)

    def test_standalone_bypass_returns_to_first_units_extruder_and_sensors(self):
        hh = self.boot()
        hh.mmu.select_gate(9)
        hh.run_gcode('MMU_SELECT BYPASS=1')
        self.assertEqual(hh.errors, [])
        self.assert_bypass_unit(hh, 0)
        self.assertNotIn('mmu_shared_exit', hh.mmu.sensor_manager.active_sensors_map)

    def test_standalone_bypass_is_independent_of_the_first_units_selector(self):
        from extras.mmu.mmu_constants import CALIBRATED_SELECTOR
        hh = self.boot()
        mmu = hh.mmu
        mmu.select_gate(9)
        first = mmu.mmu_machine.units[0]
        first.selector.is_homed = False
        first.calibrator.calibration_status &= ~CALIBRATED_SELECTOR
        for command in ('MMU_SELECT_BYPASS', 'MMU_SELECT BYPASS=1'):
            with self.subTest(command=command):
                mmu.select_gate(9)
                hh.run_gcode(command)
                self.assertEqual(hh.errors, [])
                self.assertEqual(mmu.gate_selected, -2)
                self.assertFalse(first.selector.is_homed)
                self.assertFalse(mmu._unit_owns_selection(first, -2))

    def test_a_selector_bypass_position_is_homed_to_even_when_not_shown(self):
        hh = self.boot()
        mmu = hh.mmu
        mmu.select_gate(9)
        selector = mmu.mmu_machine.units[0].selector
        selector.bypass_offset = 60.
        selector.is_homed = False
        hh.run_gcode('MMU_SELECT_BYPASS')
        self.assertEqual(hh.errors, [])
        self.assertEqual(mmu.gate_selected, -2)
        self.assertTrue(selector.is_homed)

    def test_a_bypass_position_on_the_second_unit_makes_it_the_owner(self):
        hh = self.boot()
        mmu = hh.mmu
        second = mmu.mmu_machine.units[1]
        with mock.patch.object(second.selector, 'has_bypass', return_value=True):
            self.assertIs(mmu.mmu_machine.unit_with_bypass, second)
            mmu.select_bypass()
            self.assertEqual(hh.errors, [])
            self.assert_bypass_unit(hh, 1)

    def test_a_bypass_position_on_a_unit_that_is_not_the_owner_is_never_selected(self):
        hh = self.boot(owner=1)
        mmu = hh.mmu
        first = mmu.mmu_machine.units[0]
        first.selector.bypass_offset = 60.
        mmu.select_gate(9)
        carriage = first.selector.selector_stepper.commanded_pos
        mmu.select_bypass()
        self.assertEqual(hh.errors, [])
        self.assert_bypass_unit(hh, 1)
        self.assertEqual(first.selector.selector_stepper.commanded_pos, carriage)
        self.assertFalse(first.manages_gate(-2))

    def test_resetting_the_owners_calibration_moves_the_selected_bypass_to_its_new_owner(self):
        hh = self.boot()
        mmu = hh.mmu
        mmu.mmu_machine.units[0].selector.bypass_offset = 60.
        with mock.patch.object(mmu.mmu_machine.units[1].selector, 'has_bypass', return_value=True):
            mmu.select_bypass()
            self.assert_bypass_unit(hh, 0)
            hh.run_gcode('MMU_CALIBRATE_SELECTOR UNIT=0 RESET=1')
            self.assertEqual(hh.errors, [])
            self.assertEqual(mmu.gate_selected, -2)
            self.assert_bypass_unit(hh, 1)

    def test_integrated_bypass_homes_its_owners_selector(self):
        hh = self.boot(owner=0)
        mmu = hh.mmu
        mmu.select_gate(9)
        first = mmu.mmu_machine.units[0]
        first.selector.is_homed = False
        hh.run_gcode('MMU_SELECT_BYPASS')
        self.assertEqual(hh.errors, [])
        self.assertTrue(first.selector.is_homed)
        self.assertTrue(mmu._unit_owns_selection(first, -2))

    def test_autoload_ignores_the_other_toolheads_extruder_sensor(self):
        hh = self.boot()
        mmu = hh.mmu
        mmu.select_bypass()
        mmu.set_filament_pos_state(0)
        other = mmu.mmu_machine.units[1].toolhead_wrapper.sensors['extruder'].runout_helper
        other.filament_present = True
        with mock.patch.object(mmu, 'load_sequence') as load:
            hh.run_gcode('__MMU_SENSOR_INSERT SENSOR=%s' % other.name)
        self.assertEqual(hh.errors, [])
        load.assert_not_called()

    def test_sensorless_first_unit_does_not_borrow_second_toolheads_sensors(self):
        hh = self.boot(first_has_sensors=False)
        hh.mmu.select_bypass()
        self.assert_bypass_unit(hh, 0)
        self.assertEqual(hh.mmu.sensor_manager.active_sensors_map, {})

    def test_owned_bypass_uses_its_owners_extruder_and_sensors(self):
        for owner in (0, 1):
            with self.subTest(owner=owner):
                hh = self.boot(owner=owner)
                hh.mmu.select_gate(9 if owner == 0 else 0)
                hh.mmu.select_bypass()
                self.assert_bypass_unit(hh, owner)
                shared = hh.mmu.mmu_machine.units[owner].sensors.shared_exit_sensor
                self.assertIs(hh.mmu.sensor_manager.get_sensor_obj('mmu_shared_exit'), shared)


class BypassCalibrationTestCase(unittest.TestCase):
    def test_a_first_bypass_position_can_be_calibrated_and_makes_the_unit_the_owner(self):
        hh = session('ercf_vvd', config_edit=lambda fc: fc.set('mmu_unit unit0', 'show_bypass', '0'))
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        selector = hh.mmu.mmu_machine.units[0].selector
        self.assertFalse(selector.has_bypass())
        self.assertFalse(hh.mmu.mmu_machine.get_status(0)['unit_0']['has_bypass'])
        hh.run_gcode('MMU_CALIBRATE_SELECTOR UNIT=0 BYPASS=1')
        self.assertEqual(hh.errors, [])
        self.assertTrue(selector.has_bypass())
        self.assertTrue(hh.mmu.mmu_machine.get_status(0)['unit_0']['has_bypass'])


class BypassSequenceTestCase(unittest.TestCase):
    """Real command/sequence code with motion scripted at move_filament.

    The harness filament model has no bypass lane. Script only that boundary;
    assert motor choices, sensor transitions, distances, final states and errors.
    """
    def setUp(self):
        from unittest import mock

        def edit(fc):
            fc.set('mmu_unit unit0', 'show_bypass', '0')

        self.hh = session('ercf_vvd', config_edit=edit)
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.assertEqual(self.hh.errors, [])
        self.mmu = self.hh.mmu
        self.mmu.select_bypass()
        self.hh.heat_extruder(220)
        self.mmu.set_filament_pos_state(0)
        self.sm = self.mmu.sensor_manager
        self.set_sensor('extruder', False)
        self.set_sensor('toolhead', False)
        self.homing_succeeds = True
        self.moves = []
        patcher = mock.patch.object(self.mmu, 'move_filament', side_effect=self.move)
        patcher.start()
        self.addCleanup(patcher.stop)

    def set_sensor(self, name, present):
        self.sm.get_sensor_obj(name).runout_helper.filament_present = present

    def move(self, trace, distance, **kwargs):
        self.moves.append((trace, distance, kwargs))
        homing = kwargs.get('homing_move', 0)
        tw = self.mmu.mmu_unit().toolhead_wrapper.p
        actual = distance
        if homing and self.homing_succeeds:
            self.set_sensor(kwargs['endstop_name'], homing > 0)
            if homing > 0:
                actual = tw.toolhead_extruder_to_nozzle - tw.toolhead_sensor_to_nozzle
            else:
                actual = -tw.toolhead_sensor_to_nozzle - self.mmu.drive().get_filament_position()
        self.mmu.drive().set_filament_position(self.mmu.drive().get_filament_position() + actual)
        return actual, bool(homing and self.homing_succeeds), 0., abs(actual)

    def assert_extruder_only(self):
        self.assertTrue(self.moves)
        self.assertTrue(all(kw.get('motor') == 'extruder' for _, _, kw in self.moves), self.moves)
        self.assertFalse(any(kw.get('endstop_name') == 'extruder' for _, _, kw in self.moves), self.moves)

    def test_load_homes_then_feeds_remaining_nozzle_distance(self):
        self.set_sensor('extruder', True)
        self.hh.run_gcode('MMU_RECOVER')
        self.hh.run_gcode('MMU_LOAD SKIP_PURGE=1')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, 10)
        self.assert_extruder_only()
        self.assertEqual([m[0] for m in self.moves], ['Homing to toolhead sensor', 'Loading filament to nozzle'])
        self.assertEqual(self.moves[0][2]['homing_move'], 1)
        tw = self.mmu.mmu_unit().toolhead_wrapper.p
        self.assertAlmostEqual(self.moves[1][1], tw.toolhead_sensor_to_nozzle - tw.toolhead_residual_filament - tw.toolhead_ooze_reduction)

    def test_entry_only_recovery_can_be_followed_by_loading(self):
        self.sm.get_sensor_obj('toolhead').runout_helper.sensor_enabled = False
        self.set_sensor('extruder', True)
        self.hh.run_gcode('MMU_RECOVER')
        self.hh.run_gcode('MMU_LOAD SKIP_PURGE=1')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, 10)
        self.assertEqual([m[0] for m in self.moves], ['Loading filament to nozzle'])
        self.assert_extruder_only()

    def test_missed_load_homing_leaves_unloaded_for_a_retry(self):
        self.set_sensor('extruder', True)
        self.homing_succeeds = False
        self.hh.run_gcode('MMU_LOAD SKIP_PURGE=1')
        self.assertTrue(any('did not reach the toolhead sensor' in e for e in self.hh.errors))
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertEqual(len(self.moves), 1)
        self.assert_extruder_only()
        self.homing_succeeds = True
        previous_errors = self.hh.errors
        self.hh.run_gcode('MMU_LOAD SKIP_PURGE=1')
        self.assertEqual(self.hh.errors, previous_errors)
        self.assertEqual(self.mmu.filament_pos, 10)

    def test_unexpected_covered_toolhead_rejects_load_without_motion(self):
        self.set_sensor('toolhead', True)
        self.hh.run_gcode('MMU_LOAD SKIP_PURGE=1')
        self.assertTrue(any('sensor malfunction' in e for e in self.hh.errors))
        self.assertEqual(self.moves, [])
        self.assertEqual(self.mmu.filament_pos, 10)

    def test_unload_reverse_homes_then_exits_gears_and_requests_manual_removal(self):
        self.set_sensor('extruder', True)
        self.set_sensor('toolhead', True)
        self.mmu.set_filament_pos_state(10)
        self.hh.run_gcode('MMU_UNLOAD SKIP_TIP=1')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assert_extruder_only()
        self.assertEqual([m[0] for m in self.moves], ['Reverse homing off toolhead sensor', 'Unloading extruder'])
        self.assertEqual(self.moves[0][2]['homing_move'], -1)
        self.assertTrue(any('Please pull the filament out' in line for line in self.hh.console))
        # The manually removable tail can still cover the entry sensor.
        self.hh.run_gcode('MMU_RECOVER')
        self.assertEqual(self.mmu.filament_pos, 0)

    def test_entry_only_unload_does_not_try_to_pull_clear_of_upstream_sensor(self):
        self.sm.get_sensor_obj('toolhead').runout_helper.sensor_enabled = False
        self.set_sensor('extruder', True)
        self.mmu.set_filament_pos_state(10)
        self.hh.run_gcode('MMU_UNLOAD SKIP_TIP=1')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertEqual([m[0] for m in self.moves], ['Unloading extruder'])
        self.assert_extruder_only()
        self.hh.run_gcode('MMU_RECOVER')
        self.assertEqual(self.mmu.filament_pos, 0)

    def test_missed_unload_homing_does_not_claim_success(self):
        self.set_sensor('toolhead', True)
        self.mmu.set_filament_pos_state(10)
        self.homing_succeeds = False
        self.hh.run_gcode('MMU_UNLOAD SKIP_TIP=1')
        self.assertTrue(any('did not clear the toolhead sensor' in e for e in self.hh.errors))
        self.assertNotEqual(self.mmu.filament_pos, 0)
        self.assertEqual(len(self.moves), 1)
        self.assert_extruder_only()
        self.assertFalse(any('Please pull the filament out' in line for line in self.hh.console))

    def test_recovery_respects_toolhead_presence_and_absence(self):
        self.set_sensor('extruder', True)
        self.set_sensor('toolhead', True)
        self.hh.run_gcode('MMU_RECOVER')
        self.assertEqual(self.mmu.filament_pos, 10)
        self.set_sensor('toolhead', False)
        self.hh.run_gcode('MMU_RECOVER')
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertEqual(self.moves, [])

    def test_cut_fragment_does_not_recover_as_loaded_filament(self):
        self.set_sensor('toolhead', True)
        tw = self.mmu.mmu_unit().toolhead_wrapper.p
        self.mmu.mmu_unit().extruder_wrapper.set_filament_cut_fragment(
            10., '', position=tw.toolhead_sensor_to_nozzle + 5.)
        self.hh.run_gcode('MMU_RECOVER')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, 0)

    def test_tip_cutting_remains_extruder_only(self):
        from unittest import mock
        self.set_sensor('toolhead', True)
        self.mmu.set_filament_pos_state(10)
        with mock.patch.object(self.mmu, '_do_form_tip', return_value=(10., 10., True)) as tip, \
                mock.patch.object(self.mmu, 'form_tip_standalone', wraps=self.mmu.form_tip_standalone) as form:
            self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        tip.assert_called_once()
        form.assert_called_once_with(extruder_only=True, builtin=False)
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assert_extruder_only()

    def test_unload_with_both_sensors_clear_finishes_as_unloaded_without_motion(self):
        self.mmu.set_filament_pos_state(10)
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertEqual(self.moves, [])
        self.assertFalse(any('Please pull the filament out' in line for line in self.hh.console))

    def test_unload_with_both_sensors_clear_forgets_the_bypass_spool(self):
        self.mmu.set_bypass_filament({'spool_id': 7, 'material': 'PLA'})
        self.mmu.set_filament_pos_state(10)
        with mock.patch.object(self.mmu, '_spoolman_activate_spool') as activate:
            self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.bypass_filament, {})
        activate.assert_called_once_with(0)

    def test_unload_with_entry_covered_and_toolhead_clear_still_exits_the_gears(self):
        self.set_sensor('extruder', True)
        self.mmu.set_filament_pos_state(10)
        with mock.patch.object(self.mmu, '_do_form_tip') as tip:
            self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        tip.assert_not_called()
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertEqual([m[0] for m in self.moves], ['Unloading extruder'])
        self.assert_extruder_only()
        self.assertTrue(any('Please pull the filament out' in line for line in self.hh.console))

    def test_tip_forming_ignores_the_encoder_the_bypass_filament_never_passes(self):
        self.set_sensor('toolhead', True)
        self.mmu.set_filament_pos_state(10)
        start = len(self.hh.console)
        with mock.patch.object(self.mmu, '_do_form_tip', return_value=(25., 0., False)):
            self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertFalse(any('adjusted encoder' in line or '(e:' in line for line in self.hh.console[start:]))

    def test_autoload_purges_like_a_commanded_load(self):
        self.set_sensor('extruder', True)
        with mock.patch.object(self.mmu, 'purge_standalone') as purge:
            self.hh.run_gcode('__MMU_SENSOR_INSERT SENSOR=%s' % self.sm.get_sensor_obj('extruder').runout_helper.name)
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, 10)
        purge.assert_called_once()

    def test_bypass_filament_sets_the_temperature_and_what_the_extruder_holds(self):
        self.mmu.set_bypass_filament({'material': 'ABS', 'color': 'ff0000', 'temperature': 260, 'spool_id': -1})
        self.assertEqual(self.mmu._gate_temperature(-2), 260)
        self.set_sensor('extruder', True)
        with mock.patch.object(self.mmu, 'purge_standalone'):
            self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.errors, [])
        status = self.mmu.mmu_unit().extruder_wrapper.get_status(0)
        self.assertEqual(status['filament_remaining_material'], 'ABS')
        self.assertEqual(status['filament_remaining_color'], 'ff0000')

    def test_a_cold_load_heats_to_the_bypass_filament_temperature(self):
        heater = self.hh.printer.lookup_object('extruder').heater
        heater.set_temp(0)
        self.mmu.set_bypass_filament({'material': 'ABS', 'color': '', 'temperature': 260, 'spool_id': -1})
        self.set_sensor('extruder', True)
        self.hh.run_gcode('MMU_LOAD SKIP_PURGE=1')
        self.assertEqual(self.mmu.filament_pos, 10)
        self.assertEqual(heater.target_temp, 260)

    def test_a_cut_records_what_the_bypass_filament_leaves_in_the_nozzle(self):
        self.set_sensor('extruder', True)
        with mock.patch.object(self.mmu, 'purge_standalone'):
            self.hh.run_gcode('MMU_LOAD')
        self.mmu.set_bypass_filament({'material': 'ABS', 'color': 'ff0000', 'spool_id': -1})
        with mock.patch.object(self.mmu, '_do_form_tip', return_value=(10., 10., True)):
            self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        status = self.mmu.mmu_unit().extruder_wrapper.get_status(0)
        self.assertEqual(status['filament_remaining_material'], 'ABS')
        self.assertEqual(status['filament_remaining_color'], 'ff0000')

    def test_flowguard_is_not_armed_while_the_bypass_is_selected(self):
        unit = self.mmu.mmu_unit()
        unit.p.flowguard_encoder_mode = 1
        self.mmu._enable_filament_monitoring()
        self.addCleanup(self.mmu._disable_filament_monitoring)
        self.assertFalse(unit.encoder.is_flowguard_enabled())
        self.assertFalse(unit.sync_feedback.flowguard_active)

    def test_a_failed_autoload_leaves_unloaded_for_a_retry(self):
        self.set_sensor('extruder', True)
        self.homing_succeeds = False
        self.hh.run_gcode('__MMU_SENSOR_INSERT SENSOR=%s' % self.sm.get_sensor_obj('extruder').runout_helper.name)
        self.assertTrue(self.hh.errors)
        self.assertEqual(self.mmu.filament_pos, 0)

    def test_a_cut_after_a_restart_keeps_the_record_of_an_unconfirmed_purge(self):
        wrapper = self.mmu.mmu_unit().extruder_wrapper
        wrapper.set_filament_material('ABS')
        self.assertFalse(wrapper.load_purged) # As at startup: whether the last purge completed isn't known
        self.set_sensor('toolhead', True)
        self.mmu.set_filament_pos_state(10)
        self.mmu.set_bypass_filament({'material': 'PLA', 'color': 'ff0000', 'spool_id': -1})
        with mock.patch.object(self.mmu, '_do_form_tip', return_value=(10., 10., True)):
            self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(wrapper.filament_remaining_material, 'ABS')

    def test_unloading_a_gate_leaves_the_residual_record_alone(self):
        wrapper = self.mmu.mmu_unit().extruder_wrapper
        wrapper.set_filament_material('ABS')
        wrapper.load_purged = True
        self.mmu.select_gate(0)
        self.mmu.gate_material[0] = 'PLA'
        self.mmu._record_residual_filament()
        self.assertEqual(wrapper.filament_remaining_material, 'ABS')

    def test_selector_calibration_is_refused_while_the_bypass_is_loaded(self):
        selector = self.mmu.mmu_machine.units[0].selector
        self.mmu.set_filament_pos_state(10)
        self.hh.run_gcode('MMU_CALIBRATE_SELECTOR UNIT=0 BYPASS=1')
        self.assertTrue(any('currently using bypass' in e for e in self.hh.errors))
        self.assertFalse(selector.has_bypass())
        self.assertEqual(self.mmu.gate_selected, -2)

