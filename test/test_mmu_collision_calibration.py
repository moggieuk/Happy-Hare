"""Issue #1587: validate collision calibration before motion and home back safely."""
import unittest
from unittest.mock import patch

from test.hh import session


class TestCollisionCalibration(unittest.TestCase):
    def setUp(self):
        self.hh = session('tradrack_encoder')
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True, selected_gate=0)
        self.assertEqual(self.hh.errors, [])
        self.mmu = self.hh.mmu
        self.unit = self.mmu.mmu_unit()
        self.hh.place_filament(0, position=self.hh.filament().position('mmu_shared_exit')
                               + self.unit.p.gate_parking_distance)

    def rejected_without_motion(self, args, message):
        with patch.object(self.mmu, '_unload_tool') as unload:
            with self.assertRaisesRegex(self.hh.gcode.error, message):
                self.hh.run_gcode('MMU_CALIBRATE_BOWDEN ' + args)
        unload.assert_not_called()
        self.assertFalse(self.mmu.calibrating)

    def test_forced_collision_requires_estimate_even_with_sensor(self):
        self.unit.p.extruder_homing_endstop = 'extruder'
        with patch.object(self.mmu.sensor_manager, 'has_sensor', return_value=True):
            self.rejected_without_motion('COLLISION=1', 'BOWDEN_LENGTH')

    def test_no_current_control_warns_and_calibrates(self):
        with patch.object(self.mmu.drive(), 'tmc_obj', return_value=None), \
             patch.object(self.unit.selector, 'filament_release', side_effect=self.release_spring):
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN COLLISION=1 BOWDEN_LENGTH=600 REPEATS=1 SAVE=0')
        self.assertEqual(self.hh.errors, [])
        self.assertIn('no gear current control', '\n'.join(self.hh.console))
        self.assertIn('Calibrated bowden length is 690.0mm', '\n'.join(self.hh.console))

    def test_selector_without_spring_measurement_calibrates(self):
        with patch.object(self.unit.selector, 'can_measure_spring', False, create=True), \
             patch.object(self.hh.filament(), 'BOWDEN_SLACK', 0.), \
             patch.object(self.unit.selector, 'filament_release', return_value=0.):
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN COLLISION=1 BOWDEN_LENGTH=600 REPEATS=1 SAVE=0')
        self.assertEqual(self.hh.errors, [])
        self.assertIn('Calibrated bowden length is 690.0mm', '\n'.join(self.hh.console))

    def test_no_encoder_is_rejected(self):
        self.unit.p.extruder_homing_endstop = 'extruder'
        with patch.object(self.unit, 'has_encoder', return_value=False), \
             patch.object(self.mmu.sensor_manager, 'has_sensor', return_value=True):
            self.rejected_without_motion('COLLISION=1 BOWDEN_LENGTH=500', 'encoder')

    def test_failed_overlong_attempt_returns_to_gate_without_blind_unload(self):
        original = self.unit.calibrator.get_bowden_length()
        # Model a stiff filament with no spring-back; the simulator's default
        # 5mm compliance otherwise needs a release effect it does not implement.
        with patch.object(self.hh.filament(), 'BOWDEN_SLACK', 0.), \
             patch.object(self.unit.selector, 'filament_release', return_value=0.), \
             patch.object(self.mmu, '_unload_bowden', wraps=self.mmu._unload_bowden) as blind:
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN COLLISION=1 BOWDEN_LENGTH=2000 REPEATS=2')
        blind.assert_not_called()
        self.assertAlmostEqual(self.hh.filament().tip[0],
                               self.hh.filament().position('mmu_shared_exit') + self.unit.p.gate_parking_distance,
                               places=2)
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertEqual(self.unit.calibrator.get_bowden_length(), original)
        self.assertIn('All 2 attempts', '\n'.join(self.hh.errors))
        self.assertEqual(self.unit.p.extruder_homing_endstop, 'encoder')
        self.assertFalse(self.mmu.calibrating)

    def release_spring(self, measure=False):
        fil = self.hh.filament()
        spring = fil.unabsorbed[0]
        fil.place(0, fil.tip[0]) # Release elastic compression; servo physics is not simulated.
        return spring if measure else 0.

    def test_success_measures_from_switch_not_park_or_slipped_gear_travel(self):
        with patch.object(self.unit.selector, 'filament_release', side_effect=self.release_spring):
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN COLLISION=1 BOWDEN_LENGTH=2000 REPEATS=2')
        self.assertEqual(self.hh.errors, [])
        self.assertAlmostEqual(self.unit.calibrator.get_bowden_length(),
                               self.hh.filament()._extruder_position(0)
                               - self.hh.filament().position('mmu_shared_exit'), places=2)
        self.assertAlmostEqual(self.hh.filament().tip[0],
                               self.hh.filament().position('mmu_shared_exit') + self.unit.p.gate_parking_distance,
                               places=2)

    def test_success_with_encoder_gate_datum(self):
        self.unit.p.gate_homing_endstop = 'encoder'
        with patch.object(self.unit.selector, 'filament_release', side_effect=self.release_spring):
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN COLLISION=1 BOWDEN_LENGTH=2000 REPEATS=1')
        self.assertEqual(self.hh.errors, [])
        self.assertAlmostEqual(self.unit.calibrator.get_bowden_length(),
                               self.hh.filament()._extruder_position(0)
                               - self.hh.filament().position('mmu_encoder'), delta=2.)
        self.assertEqual(self.mmu.filament_pos, 0)

    def test_short_estimate_with_save_zero_preserves_calibration(self):
        original = self.unit.calibrator.get_bowden_length()
        with patch.object(self.unit.selector, 'filament_release', side_effect=self.release_spring):
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN COLLISION=1 BOWDEN_LENGTH=600 REPEATS=1 SAVE=0')
        self.assertEqual(self.hh.errors, [])
        self.assertIn('Calibrated bowden length is 690.0mm', '\n'.join(self.hh.console))
        self.assertEqual(self.unit.calibrator.get_bowden_length(), original)
        self.assertEqual(self.mmu.filament_pos, 0)

    def test_sensor_method_keeps_default_and_needs_no_collision_hardware(self):
        from extras.mmu.commands.mmu_calibration_commands import MmuCalibrateBowdenCommand
        self.unit.p.extruder_homing_endstop = 'extruder'
        with patch.object(self.mmu.sensor_manager, 'has_sensor', return_value=True), \
             patch.object(self.mmu.drive(), 'tmc_obj', return_value=None), \
             patch.object(self.unit.selector, 'can_measure_spring', False, create=True), \
             patch.object(MmuCalibrateBowdenCommand, '_calibrate_bowden_length_sensor', return_value=690.) as sensor:
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN SAVE=0')
        sensor.assert_called_once_with(self.unit.p.bowden_homing_max)
        self.assertIn("using 'bowden_homing_max'", '\n'.join(self.hh.console))
        self.assertEqual(self.hh.errors, [])

    def test_failed_recovery_aborts_without_retry_or_save(self):
        from extras.mmu.mmu_utils import MmuError
        original = self.unit.calibrator.get_bowden_length()
        with patch.object(self.mmu, '_unload_gate', side_effect=MmuError('gate did not clear')) as park, \
             patch.object(self.unit.selector, 'filament_release', return_value=1.):
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN COLLISION=1 BOWDEN_LENGTH=2000 REPEATS=2')
        park.assert_called_once()
        self.assertIn('gate did not clear', '\n'.join(self.hh.errors))
        self.assertEqual(self.unit.calibrator.get_bowden_length(), original)
        self.assertEqual(self.unit.p.extruder_homing_endstop, 'encoder')
        self.assertFalse(self.mmu.calibrating)

    def test_homing_error_also_returns_to_gate(self):
        from extras.mmu.mmu_utils import MmuError
        with patch.object(self.mmu, '_home_to_extruder', side_effect=MmuError('probe failed')):
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN COLLISION=1 BOWDEN_LENGTH=400 REPEATS=1')
        self.assertIn('probe failed', '\n'.join(self.hh.errors))
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertAlmostEqual(self.hh.filament().tip[0],
                               self.hh.filament().position('mmu_shared_exit') + self.unit.p.gate_parking_distance,
                               places=2)

    def test_coarse_encoder_clean_collision_does_not_warn_of_slippage(self):
        with patch.object(self.mmu.encoder(), 'get_resolution', return_value=3.), \
             patch.object(self.mmu.encoder(), 'movement_min', return_value=4.5), \
             patch.object(self.mmu, 'move_filament', return_value=(9., False, 0., 9.)), \
             patch.object(self.mmu, 'log_warning') as warning:
            self.mmu._home_to_extruder_collision_detection(150.)
        warning.assert_not_called()

    def test_slip_before_collision_still_warns_on_standard_encoder(self):
        moves = [(3., False, 1.6, 1.4), (3., False, 1.6, 1.4), (3., False, 0., 3.)]
        with patch.object(self.mmu, 'move_filament', side_effect=moves), \
             patch.object(self.mmu, 'log_warning') as warning:
            self.mmu._home_to_extruder_collision_detection(150.)
        warning.assert_called_once()

    def test_short_reverse_measurement_aborts_without_save(self):
        original = self.unit.calibrator.get_bowden_length()
        with patch.object(self.mmu, '_unload_gate', return_value=-15.), \
             patch.object(self.unit.selector, 'filament_release', return_value=1.):
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN COLLISION=1 BOWDEN_LENGTH=600 REPEATS=2')
        self.assertIn('may still be in the bowden', '\n'.join(self.hh.errors))
        self.assertEqual(self.unit.calibrator.get_bowden_length(), original)
        self.assertNotEqual(self.mmu.filament_pos, 0)

    def test_recovery_budget_covers_configured_extruder_homing_max(self):
        self.unit.p.extruder_homing_max = 300
        with patch.object(self.unit.selector, 'filament_release', side_effect=self.release_spring):
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN COLLISION=1 BOWDEN_LENGTH=400 HOMING_MAX=150 REPEATS=1 SAVE=0')
        self.assertEqual(self.hh.errors, [])
        self.assertIn('Calibrated bowden length is 690.0mm', '\n'.join(self.hh.console))

    def test_encoder_upstream_of_gate_endstop_is_not_rejected(self):
        fil = self.hh.filament()
        fil.layout['mmu_encoder'] = fil.position('mmu_shared_exit') - 110.
        self.unit.p.gate_endstop_to_encoder = -110.
        self.unit.p.gate_parking_distance = -150.
        self.unit.p.gate_homing_max = 200.
        self.hh.place_filament(0, position=fil.position('mmu_shared_exit') - 150.)
        with patch.object(self.unit.selector, 'filament_release', side_effect=self.release_spring):
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN COLLISION=1 BOWDEN_LENGTH=600 REPEATS=1 SAVE=0')
        self.assertEqual(self.hh.errors, [])
        self.assertIn('Calibrated bowden length is 690.0mm', '\n'.join(self.hh.console))
