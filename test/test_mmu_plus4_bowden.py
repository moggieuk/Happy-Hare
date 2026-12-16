"""Plus4 Bowden lengths refer to the gears, even with a short entry alignment."""

import unittest
from unittest.mock import patch

from test.hh import session


class TestPlus4Bowden(unittest.TestCase):

    def setUp(self):
        self.hh = session('qidi_plus4')
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.hh.heat_extruder(220)
        self.hh.place_filament(0, position=-40.)
        self.hh.run_gcode('MMU_PRELOAD GATE=0')
        self.hh.run_gcode('MMU_SELECT GATE=0')
        self.assertEqual(self.hh.errors, [])
        self.mmu = self.hh.mmu
        self.unit = self.mmu.mmu_unit(0)
        self.calibrator = self.unit.calibrator

    def test_zero_buffer_stops_at_entry_before_alignment(self):
        self.calibrator.update_bowden_length(750.)
        self.unit.p.bowden_load_homing_buffer = 0.
        with patch.object(self.mmu, 'move_filament', wraps=self.mmu.move_filament) as move, \
             patch.object(self.calibrator, 'note_load_telemetry') as telemetry:
            self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.errors, [])
        distances = {c.args[0]: c.args[1] for c in move.call_args_list if len(c.args) >= 2}
        self.assertEqual(distances['Fast loading move through bowden'], 750 - 24)
        self.assertEqual(distances['Aligning filament to extruder gear'], 22)
        self.assertEqual(distances['Loading filament to nozzle'], 72)
        self.assertEqual(telemetry.call_args.args[2], 750.)

    def test_first_load_calibrates_to_gears(self):
        self.calibrator.update_bowden_length(-1.)
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.calibrator.get_bowden_length(), 750.)

    def test_sensor_calibration_retracts_only_actual_travel(self):
        with patch.object(self.mmu, '_unload_bowden', wraps=self.mmu._unload_bowden) as unload:
            self.hh.run_gcode('MMU_CALIBRATE_BOWDEN SAVE=1')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.calibrator.get_bowden_length(), 750.)
        unload.assert_called_once_with(748.)
