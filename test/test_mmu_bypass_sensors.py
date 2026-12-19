# Happy Hare test harness - the sensors seen while the bypass is selected.
#
#   ./venv/bin/python -m unittest test.test_mmu_bypass_sensors
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest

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
