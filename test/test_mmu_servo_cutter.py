import unittest

from unittest import mock

from test.hh import session
from test.hh.filament import TIP_ABSENT


class TestGateLoadTarget(unittest.TestCase):
    def boot(self, profile='boxturtle'):
        hh = session(profile)
        self.addCleanup(hh.close)
        hh.boot(calibrate=True, selected_gate=0)
        hh.mmu.set_filament_pos_state(0)
        return hh

    def test_sensor_target_is_relative_to_endstop(self):
        hh = self.boot()
        fil = hh.filament()
        hh.place_filament(0, position=-100)
        hh.run_gcode('_MMU_STEP_LOAD_GATE TARGET=45')
        self.assertAlmostEqual(fil.tip[0], fil.layout['mmu_shared_exit'] + 45, places=2)
        self.assertEqual(hh.errors, [])

    def test_encoder_target_compensates_overshoot_in_both_directions(self):
        for target in (5, 250):
            with self.subTest(target=target):
                hh = self.boot('encoder')
                fil = hh.filament()
                hh.place_filament(0, position=-100)
                hh.run_gcode('_MMU_STEP_LOAD_GATE TARGET=%s' % target)
                self.assertAlmostEqual(fil.tip[0], fil.layout['mmu_encoder'] + target,
                                       delta=hh.mmu.encoder().resolution)
                self.assertEqual(hh.errors, [])

    def test_triggered_per_gate_sensor_is_rehomed_before_target_move(self):
        hh = self.boot()
        hh.run_gcode('MMU_TEST_CONFIG GATE_HOMING_ENDSTOP=mmu_exit GATE_PARKING_DISTANCE=10')
        fil = hh.filament()
        hh.place_filament(0, position=fil.layout['mmu_exit'] + 10)
        hh.run_gcode('_MMU_STEP_LOAD_GATE TARGET=35')
        self.assertAlmostEqual(fil.tip[0], fil.layout['mmu_exit'] + 35, places=2)
        self.assertEqual(hh.errors, [])

    def test_zero_and_negative_targets(self):
        for target in (0, -5):
            with self.subTest(target=target):
                hh = self.boot()
                fil = hh.filament()
                hh.place_filament(0, position=-100)
                hh.run_gcode('_MMU_STEP_LOAD_GATE TARGET=%s' % target)
                self.assertAlmostEqual(fil.tip[0], fil.layout['mmu_shared_exit'] + target, places=2)

    def test_without_target_still_only_homes(self):
        hh = self.boot()
        hh.place_filament(0, position=-100)
        hh.run_gcode('_MMU_STEP_LOAD_GATE')
        self.assertAlmostEqual(hh.filament().tip[0], hh.filament().layout['mmu_shared_exit'], places=2)

    def test_without_target_preserves_encoder_pickup_overshoot(self):
        hh = self.boot('encoder')
        hh.place_filament(0, position=-100)
        hh.run_gcode('_MMU_STEP_LOAD_GATE')
        self.assertAlmostEqual(hh.filament().tip[0], -100 + hh.mmu.mmu_unit().p.gate_homing_max, places=2)
        self.assertEqual(hh.errors, [])

    def test_occupied_shared_path_is_not_entered(self):
        hh = self.boot()
        fil = hh.filament()
        hh.place_filament(0, position=-100)
        hh.place_filament(1, position=fil.layout['mmu_shared_exit'] + 10)
        before = fil.tip[:]
        with self.assertRaises(hh.gcode.error):
            hh.run_gcode('_MMU_STEP_LOAD_GATE TARGET=45')
        self.assertEqual(fil.tip, before)

    def test_nonparked_filament_is_not_rehomed(self):
        hh = self.boot('encoder')
        hh.place_filament(0, position=150)
        hh.mmu.set_filament_pos_state(3)
        before = hh.filament().tip[:]
        with self.assertRaises(hh.gcode.error):
            hh.run_gcode('_MMU_STEP_LOAD_GATE TARGET=45')
        self.assertEqual(hh.filament().tip, before)

    def test_cutter_homes_positions_cuts_and_reparks(self):
        hh = self.boot('ercf_mmu_cutter')
        fil = hh.filament()
        hh.place_filament(0, position=-40)
        variables = hh.printer.lookup_object('gcode_macro _MMU_SERVO_CUTTER_VARS').variables
        cut_positions = []
        effects = hh.printer.harness_macro_effects
        close = effects['_CUTTER_CLOSE']
        def record_close(macro, gcmd):
            cut_positions.append(fil.tip[0])
            close(macro, gcmd)
        effects['_CUTTER_CLOSE'] = record_close
        hh.run_gcode('SERVO_CUTTER_ACTION')
        self.assertEqual(len(cut_positions), variables['cut_attempts'])
        self.assertAlmostEqual(cut_positions[0], fil.layout['mmu_encoder'] + variables['blade_pos'] + variables['cut_length'],
                               delta=hh.mmu.encoder().resolution)
        self.assertEqual(hh.mmu.filament_pos, 0)
        self.assertAlmostEqual(fil.tip[0], fil.layout['mmu_encoder'] + hh.mmu.mmu_unit().p.gate_parking_distance,
                               delta=hh.mmu.encoder().resolution * 2)
        self.assertNotIn('gate_parking_distance', hh.mmu.get_status(0))
        self.assertEqual(hh.errors, [])

    def test_failed_homing_aborts_before_cutter_closes(self):
        hh = self.boot('ercf_mmu_cutter')
        hh.place_filament(0, position=TIP_ABSENT)
        closed = []
        hh.printer.harness_macro_effects['_CUTTER_CLOSE'] = lambda macro, gcmd: closed.append(True)
        with self.assertRaises(hh.gcode.error):
            hh.run_gcode('SERVO_CUTTER_ACTION')
        self.assertEqual(closed, [])

    def test_failed_positioning_aborts_before_cutter_closes(self):
        hh = self.boot('ercf_mmu_cutter')
        hh.place_filament(0, position=-40)
        closed = []
        hh.printer.harness_macro_effects['_CUTTER_CLOSE'] = lambda macro, gcmd: closed.append(True)
        move = hh.mmu.move_filament
        def fail_target(trace_str, *args, **kwargs):
            if trace_str == 'Position from gate endstop':
                raise hh.gcode.error('Target move failed')
            return move(trace_str, *args, **kwargs)
        with mock.patch.object(hh.mmu, 'move_filament', side_effect=fail_target):
            with self.assertRaisesRegex(hh.gcode.error, 'Target move failed'):
                hh.run_gcode('SERVO_CUTTER_ACTION')
        self.assertEqual(closed, [])

    def test_target_motion_finishes_before_cutting(self):
        hh = self.boot('ercf_mmu_cutter')
        hh.place_filament(0, position=-40)
        events = []
        move, wait = hh.mmu.move_filament, hh.mmu.movequeue_wait
        def record_move(trace_str, *args, **kwargs):
            result = move(trace_str, *args, **kwargs)
            if trace_str == 'Position from gate endstop':
                events.append('target_queued')
            return result
        def record_wait(*args, **kwargs):
            result = wait(*args, **kwargs)
            events.append('waited')
            return result
        hh.printer.harness_macro_effects['_CUTTER_CLOSE'] = lambda macro, gcmd: events.append('cut')
        with mock.patch.object(hh.mmu, 'move_filament', side_effect=record_move), \
                mock.patch.object(hh.mmu, 'movequeue_wait', side_effect=record_wait):
            hh.run_gcode('SERVO_CUTTER_ACTION')
        self.assertIn('waited', events[events.index('target_queued') + 1:events.index('cut')])
