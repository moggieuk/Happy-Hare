# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Replay capture must remain independent of simulator geometry and the Happy Hare Console.
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
import copy
import json
import unittest
from unittest import mock
from test.hh import session


class TestTelemetryCapture(unittest.TestCase):
    def test_spool_weights_are_captured(self):
        self.hh.run_gcode('MMU_GATE_MAP GATE=0 INITIAL_WEIGHT=1000 WEIGHT=250')
        state = self.State(self.hh.mmu)()
        self.assertEqual(state['printer']['mmu']['gate_initial_weight'][0], 1000)
        self.assertEqual(state['printer']['mmu']['gate_remaining_weight'][0], 250)

    def test_gate_map_attributes_are_captured(self):
        self.hh.run_gcode('MMU_GATE_MAP GATE=1 MATERIAL=PETG NAME="Matte red" SPOOLID=12')
        mmu = self.State(self.hh.mmu)()['printer']['mmu']
        self.assertEqual(mmu['gate_material'][1], 'PETG')
        self.assertEqual(mmu['gate_filament_name'][1], 'Matte red')
        self.assertEqual(mmu['gate_spool_id'][1], 12)
        self.assertEqual(len(mmu['ttg_map']), self.hh.mmu.num_gates)

    def test_the_filament_position_is_captured(self):
        self.hh.mmu.drive().set_filament_position(12.345)
        self.assertEqual(self.State(self.hh.mmu)()['printer']['mmu']['filament_position'], 12.35)

    def setUp(self):
        self.hh = session('ercf_vvd_buffers')
        self.hh.boot(calibrate=True, selected_gate=0)
        from extras.mmu.telemetry.capture import TelemetryCapture, ReplayState, apply_changes, merge
        self.Capture, self.State, self.apply, self.merge = TelemetryCapture, ReplayState, apply_changes, merge
        self.captures = []

    def tearDown(self):
        for capture in self.captures:
            capture.close()
        self.hh.close()

    def capture(self, **kwargs):
        capture = self.Capture(self.hh.mmu, **kwargs)
        self.captures.append(capture)
        return capture

    def emit(self):
        self.hh.mmu.movement_telemetry.state('cut', cutter='toolhead')

    def test_a_capture_begun_inside_a_move_records_its_state_but_not_its_outcome(self):
        telemetry = self.hh.mmu.movement_telemetry
        with telemetry.operation() as move:
            move.start(unit='unit0', gate=0)     # Nobody is listening yet
            capture = self.capture()
            self.hh.mmu.drive().set_filament_position(42.)
            move.finish(status='ok')
        records = capture.read()['records']
        self.assertEqual([r['event'] for r in records], ['session', 'state_delta'])
        self.assertFalse(capture.open_moves)
        with telemetry.operation() as move:      # One it saw start is recorded whole
            move.start(unit='unit0', gate=0)
            move.finish(status='ok')
        self.assertEqual([r['event'] for r in capture.read()['records'][2:]], ['movement_start', 'movement_outcome'])

    def test_a_capture_that_fails_to_start_leaves_no_timer(self):
        reactor = self.hh.mmu.reactor
        with mock.patch.object(reactor, 'register_timer', wraps=reactor.register_timer) as register, \
                mock.patch.object(reactor, 'unregister_timer', wraps=reactor.unregister_timer) as unregister, \
                mock.patch.object(self.State, '__call__', side_effect=RuntimeError('unreadable')):
            with self.assertRaises(RuntimeError):
                self.Capture(self.hh.mmu)
        self.assertEqual(register.call_count, unregister.call_count)

    def test_baseline_uses_printer_facts_without_simulator_coordinates(self):
        with mock.patch.object(self.hh.mmu, 'get_status', side_effect=AssertionError('broad scan')):
            capture = self.capture()
            self.emit()
        records = capture.read()['records']
        baseline = records[0]
        self.assertEqual(baseline['event'], 'session')
        self.assertEqual(baseline['version'], 1)
        state = baseline['state']
        self.assertEqual(set(state['printer']), {'mmu', 'mmu_machine', 'toolhead'})
        self.assertEqual(state['printer']['toolhead']['axis_maximum'], [200, 200, 200])
        self.assertEqual(state['macros']['_MMU_SEQUENCE_VARS']['park_pause'], [50, 50, 5, 0, 2])
        self.assertEqual(state['printer']['mmu']['gate'], 0)
        self.assertEqual(state['printer']['mmu']['gate_status'], self.hh.mmu.gate_status)
        self.assertEqual(state['printer']['mmu_machine']['purge_macro'],
                         self.hh.mmu._macro_name(self.hh.mmu.p.purge_macro))
        unit = state['printer']['mmu_machine']['units']['unit0']
        self.assertEqual(unit['selector_type'], self.hh.mmu.mmu_machine.units[0].selector_type)
        self.assertIn('buffer_maxrange', unit['buffer'])
        self.assertIn('0', unit['bowden_lengths'])
        self.assertNotIn('tips', state)
        self.assertNotIn('layout', state)
        for record in records[1:]:
            self.assertNotIn('schema', record)
            self.assertNotIn('session_id', record)
            self.assertNotIn('state', record)
        json.dumps(records, allow_nan=False)

    def test_a_state_change_before_a_toolhead_move_is_recorded_ahead_of_it(self):
        capture = self.capture()
        self.hh.mmu.printer.lookup_object('extruder').get_heater().set_temp(220)
        self.hh.mmu.movement_telemetry.state('toolhead_move', to=[1, 2, 3])
        self.assertEqual([record['event'] for record in capture.read()['records'][-2:]],
                         ['state_delta', 'toolhead_move'])

    def test_an_unchanged_subtree_is_not_walked(self):
        from extras.mmu.telemetry.capture import changes

        class Unwalked(dict):
            def keys(self):
                raise AssertionError('walked')
        self.assertEqual(changes(dict(same=Unwalked(a=1), other=dict(b=1)), dict(same=Unwalked(a=1), other=dict(b=2))),
                         [dict(path=['other', 'b'], value=2)])

    def test_the_state_read_is_json_safe_and_detached_from_live_state(self):
        from extras.mmu.telemetry.capture import plain, changes
        mmu = self.hh.mmu
        mmu.gate_td[0] = float('nan')
        before = self.State(mmu)()
        self.assertEqual(before, plain(before))
        json.dumps(before, allow_nan=False)
        mmu.gate_material[1] = 'changed in place'
        self.assertEqual(changes(before, self.State(mmu)()),
                         [dict(path=['printer', 'mmu', 'gate_material'], value=list(mmu.gate_material))])

    def test_per_gate_heater_capability(self):
        unit = self.hh.mmu.mmu_machine.units[0]
        for heaters, expected in [([], False), ([None, None], False),
                                  (['heater_generic gate0', None], True)]:
            with self.subTest(heaters=heaters), mock.patch.object(unit, 'filament_heaters', heaters):
                capture = self.capture()
                facts = capture.read()['records'][0]['state']
                self.assertEqual(facts['printer']['mmu_machine']['units'][unit.name]
                                 ['has_per_gate_heaters'], expected)

    def test_extruder_nozzle_diameter_is_captured(self):
        self.hh.mmu.printer.lookup_object('extruder').nozzle_diameter = 0.6
        baseline = self.capture().read()['records'][0]['state']
        self.assertEqual(baseline['printer']['mmu_machine']['units']['unit0']['extruder']['nozzle_diameter'], 0.6)

    def test_extruder_target_temperature_is_captured(self):
        heater = self.hh.mmu.printer.lookup_object('extruder').get_heater()
        capture = self.capture()
        baseline = capture.read()['records'][0]['state']
        self.assertEqual(baseline['printer']['mmu_machine']['units']['unit0']['extruder']['target_temperature'], 0)
        heater.set_temp(220)
        self.emit()
        changes = [change for record in capture.read()['records'] if record['event'] == 'state_delta'
                   for change in record['changes']]
        self.assertIn(dict(path=['printer', 'mmu_machine', 'units', 'unit0', 'extruder', 'target_temperature'],
                           value=220), changes)

    def test_grip_state_and_always_gripped_are_captured(self):
        selector = self.hh.mmu.selector()
        unit = self.hh.mmu.mmu_unit()
        with mock.patch.object(selector, 'get_status', return_value={'grip': 'Gripped'}):
            capture = self.capture()
        baseline = capture.read()['records'][0]['state']['printer']
        self.assertEqual(baseline['mmu']['selector']['grip'], 'Gripped')
        self.assertEqual(baseline['mmu_machine']['units'][unit.name]['filament_always_gripped'],
                         unit.filament_always_gripped)
        with mock.patch.object(selector, 'get_status', return_value={'grip': 'Released'}):
            self.emit()
        delta = capture.read()['records'][1]
        self.assertIn(dict(path=['printer', 'mmu', 'selector', 'grip'], value='Released'), delta['changes'])

    def test_encoder_runtime_parameters_are_captured_as_configuration_changes(self):
        capture = self.capture()
        encoder = self.hh.mmu.mmu_unit().encoder
        baseline = capture.read()['records'][0]['state']
        parameters = baseline['printer']['mmu_machine']['units']['unit0']['encoder']['parameters']
        self.assertEqual(parameters['resolution'], encoder.get_resolution())
        encoder.desired_headroom += 1
        self.emit()
        changes = capture.read()['records'][1]['changes']
        self.assertTrue(any(change['path'][-3:] == ['encoder', 'parameters', 'desired_headroom'] for change in changes))

    def test_only_changed_leaves_are_saved_before_the_next_event(self):
        capture = self.capture()
        old = capture.read()['records'][0]['state']
        unit = self.hh.mmu.mmu_unit()
        unit.buffer.buffer_range += 1
        self.emit()
        records = capture.read()['records']
        self.assertEqual([r['event'] for r in records], ['session', 'state_delta', 'cut'])
        delta = records[1]['changes']
        self.assertEqual(len(delta), 1)
        self.assertEqual(delta[0]['path'][-1], 'buffer_range')
        self.apply(old, delta)
        state = self.State(self.hh.mmu)
        self.assertEqual(old, self.merge(state(), state.static()))
        self.emit()
        self.assertEqual(len(capture.read()['records']), 4)

    def test_baseline_holds_full_parameter_sets_read_once(self):
        capture = self.capture()
        state = capture.read()['records'][0]['state']['printer']['mmu_machine']
        unit = state['units']['unit0']
        self.assertIn('log_level', state['parameters'])
        self.assertIn('gate_homing_endstop', unit['parameters'])
        self.assertIn('toolhead_residual_filament', unit['toolhead']['parameters'])

    def test_a_gate_map_edit_is_recorded_at_once_as_a_delta_with_no_event_of_its_own(self):
        capture = self.capture()
        before = len(capture.read()['records'])
        self.hh.run_gcode('MMU_GATE_MAP GATE=1 COLOR=ff0000')
        records = capture.read()['records'][before:]
        self.assertEqual([r['event'] for r in records], ['state_delta'])
        self.assertIn(['printer', 'mmu', 'gate_color'], [c['path'][:3] for c in records[0]['changes']])

    def test_a_tool_map_edit_is_recorded_at_once(self):
        capture = self.capture()
        before = len(capture.read()['records'])
        self.hh.run_gcode('MMU_TTG_MAP TOOL=0 GATE=2')
        records = capture.read()['records'][before:]
        self.assertEqual({r['event'] for r in records}, {'state_delta'})
        self.assertIn(['printer', 'mmu', 'ttg_map'], [c['path'][:3] for r in records for c in r['changes']])

    def test_parameter_edit_is_one_delta(self):
        capture = self.capture()
        self.hh.run_gcode('MMU_TEST_CONFIG UNIT=0 TOOLHEAD_RESIDUAL_FILAMENT=3')
        records = capture.read()['records']
        deltas = [r for r in records if r['event'] == 'state_delta']
        self.assertEqual([r['event'] for r in records].count('config_changed'), 0)
        paths = [c['path'] for d in deltas for c in d['changes']]
        self.assertIn(['printer', 'mmu_machine', 'units', 'unit0', 'toolhead', 'parameters',
                       'toolhead_residual_filament'], paths)
        change = next(c for d in deltas for c in d['changes'] if c['path'][-1] == 'toolhead_residual_filament')
        self.assertEqual(change['value'], 3)

    def test_changing_a_parameter_back_still_records_each_change(self):
        capture = self.capture()
        original = self.hh.mmu.mmu_unit().toolhead_wrapper.p.toolhead_residual_filament
        self.hh.run_gcode('MMU_TEST_CONFIG UNIT=0 TOOLHEAD_RESIDUAL_FILAMENT=%s' % (original + 1))
        self.hh.run_gcode('MMU_TEST_CONFIG UNIT=0 TOOLHEAD_RESIDUAL_FILAMENT=%s' % original)
        # A shared toolhead is one record that updates every unit using it
        records = [r for r in capture.read()['records'] if r['event'] == 'state_delta']
        self.assertEqual([{c['value'] for c in r['changes']} for r in records], [{original + 1}, {original}])

    def test_unchanged_parameter_adds_no_record(self):
        capture = self.capture()
        before = len(capture.read()['records'])
        self.hh.run_gcode('MMU_TEST_CONFIG LOG_LEVEL=%d' % self.hh.mmu.p.log_level)
        self.assertEqual(len(capture.read()['records']), before)

    def test_edit_without_listener_emits_nothing(self):
        with mock.patch.object(self.hh.mmu.movement_telemetry, 'emit') as emit:
            self.hh.run_gcode('MMU_TEST_CONFIG LOG_LEVEL=2')
        emit.assert_not_called()

    def test_cancelled_edits_are_not_saved(self):
        capture = self.capture()
        buffer = self.hh.mmu.mmu_unit().buffer
        initial = buffer.buffer_range
        buffer.buffer_range += 3
        buffer.buffer_range = initial
        self.emit()
        self.assertEqual([r['event'] for r in capture.read()['records']], ['session', 'cut'])

    def test_bounded_history_rolls_forward_its_baseline(self):
        current = {'printer': {'mmu': {'gate': 0}}}
        with mock.patch.object(self.State, '__call__', lambda _: copy.deepcopy(current)):
            capture = self.capture(limit=3)
            for gate in range(1, 10):
                current['printer']['mmu']['gate'] = gate
                self.emit()
        result = capture.read()
        records = result['records']
        self.assertEqual(len(records), 4)
        self.assertTrue(records[0]['checkpoint'])
        restored = records[0]['state']
        for record in records[1:]:
            if record['event'] == 'state_delta':
                self.apply(restored, record['changes'])
        self.assertEqual(restored['printer']['mmu'], current['printer']['mmu'])
        self.assertTrue(capture.read(after=1)['reset'])
        self.assertEqual(capture.read(after=records[-1]['sequence'])['records'], [])

    def test_a_cutter_at_the_mmu_is_in_the_baseline(self):
        machine = lambda: self.State(self.hh.mmu)()['printer']['mmu_machine']
        self.assertIsNone(machine()['mmu_cutter'])
        self.hh.mmu.has_mmu_cutter = True
        self.assertEqual(machine()['mmu_cutter'], {'blade_pos': None, 'cut_length': None})  # No servo cutter variables on this profile

    def test_the_servo_cutter_variables_are_with_the_macros(self):
        mmu = self.hh.mmu
        mmu.has_mmu_cutter = True
        cutter = mock.Mock(variables=dict(blade_pos=35, cut_length=10))
        lookup = self.hh.printer.lookup_object
        self.hh.printer.lookup_object = lambda name, *default: (
            cutter if name == 'gcode_macro _MMU_SERVO_CUTTER_VARS' else lookup(name, *default))
        self.addCleanup(setattr, self.hh.printer, 'lookup_object', lookup)
        state = self.State(mmu)()
        self.assertEqual(state['macros']['_MMU_SERVO_CUTTER_VARS'], {'blade_pos': 35, 'cut_length': 10})
        self.assertEqual(state['printer']['mmu_machine']['mmu_cutter'], {'blade_pos': 35, 'cut_length': 10})

    def test_the_blobifier_approach_shaker_and_heights_are_with_the_macros(self):
        blobifier = mock.Mock(variables=dict(brush_clearance_x=20, purge_start=0.2, enable_shaker=1, shaker_arm_z=2))
        lookup = self.hh.printer.lookup_object
        self.hh.printer.lookup_object = lambda name, *default: (
            blobifier if name == 'gcode_macro _BLOBIFIER_VARS' else lookup(name, *default))
        self.addCleanup(setattr, self.hh.printer, 'lookup_object', lookup)
        self.assertEqual(self.State(self.hh.mmu)()['macros']['_BLOBIFIER_VARS'], blobifier.variables)

    def test_a_translucent_filament_colour_keeps_its_alpha_beside_the_six_digit_colour(self):
        mmu = self.hh.mmu
        colours = list(mmu.gate_color)
        self.addCleanup(mmu.gate_color.__setitem__, slice(None), colours)
        mmu.gate_color[:2] = ['ff000080', 'red']
        recorded = self.State(mmu)()['printer']['mmu']
        self.assertEqual(recorded['gate_color'][:2], ['ff0000', 'ff0000'])
        self.assertEqual(recorded['gate_color_alpha'][:2], ['80', ''])

    def test_a_tag_staged_by_a_shared_reader_and_its_discard_are_recorded_where_they_happen(self):
        mmu = self.hh.mmu
        self.addCleanup(mmu.cancel_pending)
        capture = self.capture()
        mmu._stage_pending_tag('04A1B2C3', dict(material='PLA'), mmu.mmu_unit(0))
        mmu.cancel_pending()
        staged, discarded = capture.read()['records'][1:3]
        self.assertEqual([staged['event'], discarded['event']], ['state_delta', 'state_delta'])
        self.assertIn(dict(path=['printer', 'mmu', 'pending_nfc_tag'], value=dict(uid='04A1B2C3', unit=0, deep_read=True)),
                      staged['changes'])
        self.assertIn(dict(path=['printer', 'mmu', 'pending_spool_id_timeout'], value=mmu.pending_spool_id_timeout or None),
                      discarded['changes'])
        self.assertIn(dict(path=['printer', 'mmu', 'pending_nfc_tag'], value=None), discarded['changes'])

    def test_the_unit_that_shows_the_bypass_and_the_filament_in_it_are_recorded(self):
        mmu = self.hh.mmu
        self.addCleanup(mmu.set_bypass_filament, {})
        capture = self.capture()
        units = capture.read()['records'][0]['state']['printer']['mmu_machine']['units']
        self.assertEqual({name: unit['has_bypass'] for name, unit in units.items()},
                         {unit.name: bool(unit.has_bypass()) for unit in mmu.mmu_machine.units})
        mmu.set_bypass_filament(dict(color='ff0000', material='PLA'))
        delta = capture.read()['records'][1]
        self.assertEqual(delta['event'], 'state_delta')
        self.assertIn(dict(path=['printer', 'mmu', 'bypass_filament', 'color'], value='ff0000'), delta['changes'])

    def test_the_td1_scanners_and_a_reading_stored_for_a_gate_are_recorded(self):
        mmu = self.hh.mmu
        capture = self.capture()
        state = capture.read()['records'][0]['state']['printer']
        self.assertEqual({name: (unit['td1_device'], unit['td1_devices']) for name, unit in state['mmu_machine']['units'].items()},
                         {unit.name: (unit.td1_device or None, unit.td1_devices or None) for unit in mmu.mmu_machine.units})
        self.assertEqual(state['mmu']['td1'], mmu.td1.get_status()['td1'])
        self.assertIsNone(state['mmu']['pending_td1'])
        mmu.mmu_unit(0).td1_manager.apply(0, dict(td=4., color='123456', scan_time='2026-09-19T00:00:00Z'))
        delta = capture.read()['records'][1]
        self.assertEqual(delta['event'], 'state_delta')
        self.assertIn(dict(path=['printer', 'mmu', 'gate_td1_color'], value=list(mmu.gate_td1_color)), delta['changes'])
        self.assertEqual(mmu.gate_td1_color[0], '123456')

    def test_sensor_enablement_and_macro_dimensions_are_recorded(self):
        mmu = self.hh.mmu
        mmu.p.form_tip_macro = '_MMU_CUT_TIP'
        macro = self.hh.printer.lookup_object('gcode_macro _MMU_CUT_TIP_VARS')
        capture = self.capture()
        recorded = capture.read()['records'][0]['state']['macros']['_MMU_CUT_TIP_VARS']
        for key in ('retract_length', 'pushback_length', 'rip_length'):
            self.assertEqual(recorded[key], macro.variables[key])
        name, (_, sensor) = next(iter(mmu.sensor_manager.get_sensor_states(all_sensors=True).items()))
        sensor.runout_helper.sensor_enabled = not sensor.runout_helper.sensor_enabled
        macro.variables['blade_pos'] += 1
        self.emit()
        delta = capture.read()['records'][1]
        self.assertEqual(delta['event'], 'state_delta')
        paths = [change['path'] for change in delta['changes']]
        self.assertIn(['printer', 'mmu', 'sensors', name, 'enabled'], paths)
        self.assertIn(['macros', '_MMU_CUT_TIP_VARS', 'blade_pos'], paths)

    def command_changes(self, capture, command):
        """Paths and values recorded by a command, which must add nothing but state deltas"""
        before = capture.sequence
        self.hh.run_gcode(command)
        self.assertFalse(capture.failed)
        records = capture.read(after=before)['records']
        self.assertEqual({r['event'] for r in records} - {'state_delta'}, set(), command)
        return {tuple(c['path']): c.get('value') for r in records for c in r['changes']}

    def test_a_macro_variable_set_from_gcode_is_recorded_at_once(self):
        capture = self.capture()
        with mock.patch.object(self.State, 'static', side_effect=AssertionError('parameters re-read')):
            changed = self.command_changes(
                capture, "SET_GCODE_VARIABLE MACRO=_MMU_SEQUENCE_VARS VARIABLE=park_pause VALUE='(200, 100, 5, 0, 2)'")
            self.assertEqual(changed, {('macros', '_MMU_SEQUENCE_VARS', 'park_pause'): [200, 100, 5, 0, 2]})
            self.assertEqual(self.command_changes(
                capture, 'SET_GCODE_VARIABLE MACRO=_MMU_SEQUENCE_VARS VARIABLE=restore_xy_pos VALUE="\'none\'"'), {})

    def test_a_command_that_changes_nothing_adds_no_record(self):
        capture = self.capture()
        self.assertEqual(self.command_changes(capture, 'MMU_STATUS QUIET=1'), {})

    def test_a_bowden_length_reset_is_recorded_when_the_command_ends(self):
        capture = self.capture()
        changed = self.command_changes(capture, 'MMU_CALIBRATE_BOWDEN RESET=1')
        self.assertIn(('printer', 'mmu_machine', 'units', 'unit0', 'bowden_lengths', '0'), changed)

    def test_a_gear_calibration_records_the_bowden_lengths_it_rescales(self):
        self.hh.run_gcode('MMU_SELECT GATE=9')          # A unit whose gates share one rotation distance
        capture = self.capture()
        calibrator = self.hh.mmu.mmu_unit().calibrator
        before = calibrator.get_bowden_length(9)
        changed = self.command_changes(capture, 'MMU_CALIBRATE_GEAR LENGTH=100 MEASURED=90')
        path = ('printer', 'mmu_machine', 'units', 'unit1', 'bowden_lengths', '9')
        self.assertNotEqual(calibrator.get_bowden_length(9), before)
        self.assertEqual(changed.get(path), calibrator.get_bowden_length(9))

    def test_a_calibrated_value_edit_is_recorded_when_the_command_ends(self):
        capture = self.capture()
        changed = self.command_changes(capture, 'MMU_TEST_CONFIG CALIBRATED_BOWDEN_LENGTH=432')
        self.assertEqual(changed.get(('printer', 'mmu_machine', 'units', 'unit0', 'bowden_lengths', '0')), 432)

    def test_a_parameter_a_command_assigns_directly_is_recorded_when_it_ends(self):
        capture = self.capture()
        parameters = ('printer', 'mmu_machine', 'units', 'unit0', 'parameters')
        self.assertTrue(self.hh.mmu.mmu_unit().sync_feedback.p.sync_feedback_enabled)
        changed = self.command_changes(capture, 'MMU_SYNC_FEEDBACK ENABLE=0')
        self.assertEqual(changed.get(parameters + ('sync_feedback_enabled',)), 0)
        self.assertTrue(self.hh.mmu.mmu_unit().p.flowguard_enabled)
        changed = self.command_changes(capture, 'MMU_FLOWGUARD UNIT=0 ENABLE=0')
        self.assertEqual(changed.get(parameters + ('flowguard_enabled',)), False)
        self.assertEqual(self.command_changes(capture, 'MMU_FLOWGUARD UNIT=0 ENABLE=0'), {})
        state = capture.read(history='current')['records'][0]['state']['printer']['mmu_machine']['units']['unit0']
        self.assertEqual(state['parameters']['sync_feedback_enabled'], 0)

    def test_a_parameter_put_back_within_a_command_is_not_recorded(self):
        capture = self.capture()
        mmu = self.hh.mmu
        with mock.patch.object(mmu.movement_telemetry, 'command_end', wraps=mmu.movement_telemetry.command_end) as end:
            with mmu.wrap_command(), mmu.wrap_suppress_visual_log():
                self.assertEqual(mmu.p.log_visual, 0)
        self.assertEqual(end.call_count, 1)
        self.assertEqual(capture.read(after=0)['records'], [])

    def test_a_sensor_disabled_or_enabled_is_recorded_at_once(self):
        capture = self.capture()
        path = ('printer', 'mmu', 'sensors', 'mmu_entry_0', 'enabled')
        self.assertIn(path[3], capture.state['printer']['mmu']['sensors'])
        self.assertEqual(self.command_changes(capture, 'MMU_SENSORS SENSOR=mmu_entry_0 ENABLE=0').get(path), False)
        self.assertEqual(self.command_changes(capture, 'SET_FILAMENT_SENSOR SENSOR=mmu_entry_0 ENABLE=1').get(path), True)

    def test_enabling_the_mmu_records_the_gate_it_forgets(self):
        self.hh.run_gcode('MMU ENABLE=0')
        capture = self.capture()
        self.assertEqual(capture.state['printer']['mmu']['gate'], 0)
        changed = self.command_changes(capture, 'MMU ENABLE=1')
        self.assertNotEqual(self.hh.mmu.gate_selected, 0)
        self.assertEqual(changed.get(('printer', 'mmu', 'gate')), self.hh.mmu.gate_selected)

    def test_a_purge_macro_refused_for_a_missing_blobifier_is_recorded_as_blank(self):
        capture = self.capture()
        self.assertIsNone(self.hh.printer.lookup_object('gcode_macro _BLOBIFIER_VARS', None))
        self.hh.run_gcode('MMU_TEST_CONFIG PURGE_MACRO=BLOBIFIER')
        self.assertEqual(self.hh.mmu.p.purge_macro, '')
        values = [c['value'] for r in capture.read(after=0)['records'] for c in r['changes']
                  if c['path'] == ['printer', 'mmu_machine', 'parameters', 'purge_macro']]
        self.assertEqual(values, [''])
        self.assertNotIn('BLOBIFIER', str(self.hh.mmu.config_changes))

    def test_the_parking_variables_follow_the_park_macro_in_use(self):
        mmu = self.hh.mmu
        park = self.hh.printer.lookup_object('gcode_macro _MMU_PARK')
        custom = mock.Mock(variables=dict(park.variables, next_xy=[7, 8], next_pos=True))
        lookup = self.hh.printer.lookup_object
        mmu.p.park_macro = 'MY_PARK'
        with mock.patch.object(self.hh.printer, 'lookup_object',
                               side_effect=lambda name, *default: custom if name == 'gcode_macro MY_PARK' else lookup(name, *default)):
            state = self.State(mmu)()
        self.assertEqual(state['macros']['_MMU_PARK']['next_xy'], [7, 8])
        self.assertNotIn('MY_PARK', state['macros'])

    def test_idle_change_waits_for_the_next_event(self):
        capture = self.capture()
        buffer = self.hh.mmu.mmu_unit().buffer
        buffer.buffer_range += 1
        self.assertEqual(capture.read(after=0)['records'], [])
        self.assertEqual(capture.sequence, 0)
        self.emit()
        self.assertEqual([r['event'] for r in capture.read(after=0)['records']], ['state_delta', 'cut'])

    def test_removals_are_distinct_from_null(self):
        from extras.mmu.telemetry.capture import changes
        old, new = {'a': 1, 'b': 2}, {'b': None}
        self.apply(old, changes(old, new))
        self.assertEqual(old, new)

    def test_state_assigned_after_the_last_event_is_recorded_once_events_stop(self):
        capture = self.capture()
        self.emit()
        self.hh.mmu.gate_selected = 1                      # Set just after the last event
        count = len(capture.records)
        self.hh.mmu.reactor.advance(.1)
        self.assertEqual(len(capture.records), count)
        self.hh.mmu.reactor.advance(.5)
        self.assertEqual(capture.records[-1]['event'], 'state_delta')
        self.assertIn(dict(path=['printer', 'mmu', 'gate'], value=1), capture.records[-1]['changes'])

    def test_settle_reads_state_once_per_burst_and_never_when_idle(self):
        capture = self.capture()
        with mock.patch.object(capture, 'state_provider', wraps=capture.state_provider) as provider:
            for i in range(10):
                self.emit()
                self.hh.mmu.reactor.advance(.1)            # Closer together than the quiet time
            self.assertEqual(provider.call_count, 10)
            self.hh.mmu.reactor.advance(.5)
            self.assertEqual(provider.call_count, 11)
            self.hh.mmu.reactor.advance(30.)
            self.assertEqual(provider.call_count, 11)

    def test_state_is_not_sampled_while_a_move_is_open(self):
        capture = self.capture()
        telemetry = self.hh.mmu.movement_telemetry
        telemetry.emit('selector_movement_start', 777, unit='unit0', gate=0)
        self.hh.mmu.gate_selected = 1
        self.hh.mmu.reactor.advance(2.)
        self.assertNotIn('state_delta', [r['event'] for r in capture.records])
        telemetry.emit('selector_movement_outcome', 777, unit='unit0', gate=0)
        self.hh.mmu.gate_selected = 2                      # Closed: sampling resumes
        self.hh.mmu.reactor.advance(.5)
        self.assertEqual(capture.records[-1]['event'], 'state_delta')
        self.assertIn(dict(path=['printer', 'mmu', 'gate'], value=2), capture.records[-1]['changes'])

    def test_closed_capture_stops_reading_state(self):
        capture = self.capture()
        self.emit()
        capture.close()
        capture.close()
        with mock.patch.object(capture, 'state_provider') as provider:
            self.hh.mmu.reactor.advance(2.)
        provider.assert_not_called()

    def test_failed_settle_read_marks_the_capture_failed_without_raising(self):
        capture = self.capture()
        self.emit()
        with mock.patch.object(capture, 'state_provider', side_effect=RuntimeError('boom')):
            self.hh.mmu.reactor.advance(.5)
        self.assertTrue(capture.failed)

    def test_readers_cannot_mutate_recording(self):
        capture = self.capture()
        self.emit()
        result = capture.read()
        result['records'][0]['state'].clear()
        result['records'][1]['event'] = 'changed'
        self.assertTrue(capture.read()['records'][0]['state'])
        self.assertEqual(capture.read()['records'][1]['event'], 'cut')

    def test_closing_capture_removes_all_state_collection_work(self):
        with mock.patch.object(self.State, '__call__', return_value={}) as provider:
            capture = self.capture()
            capture.close()
            provider.reset_mock()
            self.emit()
            provider.assert_not_called()
        self.assertNotIn(capture.on_event, self.hh.mmu.movement_telemetry.listeners)

    def test_status_capture_does_not_reinstall_g1_wrapper(self):
        gcode = self.hh.printer.lookup_object('gcode')
        before = dict(gcode.ready_gcode_handlers)
        self.capture()
        self.assertEqual(gcode.ready_gcode_handlers['G1'], before['G1'])


class TestSelectorGripSettles(unittest.TestCase):
    def setUp(self):
        self.hh = session('tradrack')
        self.hh.boot(calibrate=True, selected_gate=0)
        from extras.mmu.telemetry.capture import TelemetryCapture
        self.capture = TelemetryCapture(self.hh.mmu)

    def tearDown(self):
        self.capture.close()
        self.hh.close()

    def grip(self):
        return self.capture.state['printer']['mmu']['selector']['grip']

    def test_grip_is_recorded_after_each_command_including_the_last(self):
        for command, expected in (('MMU_GRIP', 'Gripped'), ('MMU_RELEASE', 'Released'), ('MMU_GRIP', 'Gripped')):
            self.hh.run_gcode(command)
            self.hh.mmu.reactor.advance(.5)
            self.assertEqual(self.grip(), expected, command)
            self.assertEqual(self.capture.records[-1]['event'], 'state_delta')
