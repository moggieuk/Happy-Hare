# Happy Hare test harness - homing to the gear stepper's stallguard "touch" endstop.
#
# The shipped template registers this endstop as plain 'mmu_gear_touch' on every gear stepper
# with a diag pin. Per-gate sensors are different: they register as mmu_entry_<n>/mmu_exit_<n>.
# A config edited by hand may still use mmu_gear_touch_<n>.
#
# The harness has no stallguard. The filament model trips the endstop at a fixed position,
# so this covers finding the endstop, not stall detection.
#
#   ./venv/bin/python -m unittest test.test_mmu_gear_touch
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest
from unittest.mock import patch

from test.hh import cfg, profiles, session

logging.getLogger().setLevel(logging.CRITICAL)

CONTACT = 700.0         # Where the tip meets the extruder gears
TIP_AT_GATE = -40.0

SINGLE_GEAR = profiles.get('tradrack').derive(
    'gear_touch_single',
    syms={
        'PIN_GEAR_DIAG': 'unit0:PA1',
        'MMU_HAS_SENSOR_GEAR_TOUCH': True,
        'CHOICE_EXTRUDER_HOMING_ENDSTOP_TOUCH': True,
    },
    filament_layout={'mmu_gear_touch': CONTACT})

# BoxTurtle's board has a diag pin for each of its four gear steppers
BOXTURTLE = profiles.get('boxturtle')
MULTI_GEAR = BOXTURTLE.derive(
    'gear_touch_multi',
    filament_layout=dict(BOXTURTLE.filament_layout, mmu_gear_touch=CONTACT))

# Two of them: gates 4-7 are on unit1, so gate 6 is that unit's gear 2
TWO_UNITS = profiles.clone_across_units('gear_touch_two_units', MULTI_GEAR, ('unit0', 'unit1'))
TWO_UNITS.filament_layout = MULTI_GEAR.filament_layout


class GearTouchTestCase(unittest.TestCase):

    def boot(self, profile):
        self.hh = session(profile)
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.assertEqual(self.hh.errors, [], 'bootup was not clean')
        self.fil = self.hh.filament()

    def boot_with_suffixed_name(self, profile, section, gate):
        assemble = cfg.assemble

        def suffixed(*args, **kwargs):
            fileconfig = assemble(*args, **kwargs)
            fileconfig.set('mmu_stepper %s' % section, 'extra_endstops',
                           'mmu_gear_touch_%d=tmc2209_%s:virtual_endstop' % (gate, section))
            return fileconfig

        with patch.object(cfg, 'assemble', suffixed):
            self.boot(profile)

    def check_homes(self, gate):
        self.hh.run_gcode('MMU_SELECT GATE=%d' % gate)
        self.hh.place_filament(gate, position=CONTACT - 100.)
        self.hh.run_gcode('MMU_TEST_HOMING_MOVE ENDSTOP=mmu_gear_touch MOTOR=gear MOVE=200 '
                          'STOP_ON_ENDSTOP=1')
        self.assertEqual(self.hh.errors, [])
        self.assertAlmostEqual(self.fil.tip[gate], CONTACT, places=3)


class TestSingleGear(GearTouchTestCase):

    def setUp(self):
        self.boot(SINGLE_GEAR)

    def test_homes_on_the_first_gate(self):
        self.check_homes(0)

    def test_homes_on_a_later_gate(self):
        self.check_homes(2)

    def test_reverse_homing_is_refused(self):
        self.hh.run_gcode('MMU_SELECT GATE=0')
        with self.assertRaisesRegex(Exception, 'Cannot reverse home on virtual'):
            self.hh.run_gcode('MMU_TEST_HOMING_MOVE ENDSTOP=mmu_gear_touch MOTOR=gear MOVE=-50 '
                              'STOP_ON_ENDSTOP=-1')

    def test_bowden_calibration(self):
        self.hh.place_filament(0, position=TIP_AT_GATE)
        self.hh.run_gcode('MMU_SELECT GATE=0')
        self.hh.run_gcode('MMU_CALIBRATE_BOWDEN')
        self.assertEqual(self.hh.errors, [])
        # Measured from tradrack's gate endstop
        expected = CONTACT - self.fil.position('mmu_shared_exit')
        self.assertIn('Calibrated bowden length is %.1fmm' % expected, '\n'.join(self.hh.console))


class TestMultiGear(GearTouchTestCase):

    def test_homes_on_the_base_gear(self):
        self.boot(MULTI_GEAR)
        self.check_homes(0)

    def test_homes_on_an_additional_gear(self):
        self.boot(MULTI_GEAR)
        self.check_homes(2)

    def test_a_gate_suffixed_name_still_works(self):
        self.boot_with_suffixed_name(MULTI_GEAR, 'unit0_gear_2', gate=2)
        self.check_homes(2)


class TestSecondUnit(GearTouchTestCase):

    def test_homes_on_the_second_unit(self):
        self.boot(TWO_UNITS)
        self.check_homes(6)

    def test_a_suffixed_name_uses_the_printer_wide_gate_number(self):
        self.boot_with_suffixed_name(TWO_UNITS, 'unit1_gear_2', gate=6)
        self.check_homes(6)


if __name__ == '__main__':
    unittest.main()
