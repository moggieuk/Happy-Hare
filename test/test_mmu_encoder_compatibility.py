"""Legacy encoder behavior: these tests also run on the parent of PR #1615."""
import logging
import unittest

from test.hh import session

logging.getLogger().setLevel(logging.CRITICAL)


class TestLegacyEncoderCompatibility(unittest.TestCase):
    def boot(self, profile):
        hh = session(profile)
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        self.assertEqual(hh.errors, [])
        return hh

    def test_no_encoder_remains_optional_across_gate_selection(self):
        hh = self.boot('boxturtle_test')
        mmu = hh.mmu
        for gate in mmu.mmu_unit(0).gate_range():
            hh.run_gcode('MMU_SELECT GATE=%d' % gate)
            self.assertFalse(mmu.has_encoder())
            self.assertIsNone(mmu.encoder())
            self.assertIsNone(mmu.encoder(gate))
            self.assertIsNone(mmu.get_status(hh.reactor.monotonic())['encoder'])
        hh.run_gcode('MMU_STATUS')
        self.assertEqual(hh.errors, [])

    def test_single_wheel_gate_changes_preserve_measurement_and_monitoring(self):
        hh = self.boot('encoder')
        mmu = hh.mmu
        hh.run_gcode('MMU_SELECT GATE=0')
        hh.run_gcode('MMU_TEST_CONFIG flowguard_encoder_mode=2')
        mmu._enable_filament_monitoring()
        encoder = mmu.encoder()
        encoder.set_distance(37.)
        distance = encoder.get_distance()
        resolution = encoder.get_resolution()
        generation = encoder.get_flowguard_generation()
        for gate in (1, 3, 0):
            hh.run_gcode('MMU_SELECT GATE=%d' % gate)
            self.assertIs(mmu.encoder(), encoder)
            self.assertIs(mmu.encoder(gate), encoder)
            self.assertEqual(encoder.get_distance(), distance)
            self.assertEqual(encoder.get_resolution(), resolution)
            self.assertTrue(encoder.is_flowguard_enabled())
            self.assertEqual(encoder.get_flowguard_generation(), generation)
        mmu._disable_filament_monitoring()
        self.assertFalse(encoder.is_flowguard_enabled())
        self.assertEqual(hh.errors, [])

    def test_single_wheel_keeps_sensor_name_saved_calibration_and_status(self):
        from extras.mmu.mmu_constants import CALIBRATED_ENCODER
        hh = self.boot('encoder')
        mmu = hh.mmu
        unit = mmu.mmu_unit(0)
        encoder = unit.encoder
        self.assertEqual(encoder.endstop_sensor.registration_name, 'encoder')
        self.assertTrue(unit.calibrator.calibration_status & CALIBRATED_ENCODER)
        self.assertAlmostEqual(mmu.var_manager.get('mmu_encoder_resolution', None,
                                                  namespace=encoder.name),
                               encoder.get_resolution(), places=4)
        hh.run_gcode('MMU_SELECT GATE=2')
        encoder.set_distance(15.)
        status = mmu.get_status(hh.reactor.monotonic())
        self.assertEqual(status['encoder']['encoder_pos'], round(encoder.get_distance(), 1))
        hh.run_gcode('MMU_STATUS')
        self.assertTrue(any('Encoder reads ' in line for line in hh.console))
        self.assertFalse(any('Encoder per gate' in line for line in hh.console))
        self.assertEqual(hh.errors, [])

    def test_same_physical_wheels_queued_event_still_works_after_gate_change(self):
        hh = self.boot('encoder')
        mmu = hh.mmu
        hh.run_gcode('MMU_SELECT GATE=0')
        hh.run_gcode('MMU_TEST_CONFIG flowguard_encoder_mode=2')
        mmu._enable_filament_monitoring()
        encoder = mmu.encoder()
        encoder.active = True
        queued = []
        encoder._exec_gcode = queued.append
        now = hh.reactor.monotonic()
        encoder._runout_event_handler(now, now, encoder.get_flowguard_generation())
        self.assertEqual(len(queued), 1)
        hh.run_gcode('MMU_SELECT GATE=1')
        runouts = []
        mmu._runout = lambda **kwargs: runouts.append(mmu.gate_selected)
        hh.run_gcode(queued[0])
        self.assertEqual(runouts, [1])
        self.assertEqual(hh.errors, [])


if __name__ == '__main__':
    unittest.main()
