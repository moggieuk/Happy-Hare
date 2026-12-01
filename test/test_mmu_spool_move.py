# Happy Hare test harness - a spool id given to another gate leaves its old gate behind.
#
# The old gate's name, material and color described a spool that is now recorded
# elsewhere. Where Spoolman is in use the old gate is cleared, and its status is what its
# sensors can say of it: empty, or unknown if something is still there.
#
#   ./venv/bin/python -m unittest test.test_mmu_spool_move
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest

from test.hh import session

logging.getLogger().setLevel(logging.CRITICAL)

GATE_UNKNOWN = -1


class TestSpoolMovedToAnotherGate(unittest.TestCase):

    OLD, NEW = 1, 2     # Neither is the selected gate

    def setUp(self):
        self.hh = session('boxturtle')
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.gm = self.hh.mmu.gate_maps
        self.hh.mmu.p.spoolman_support = 'readonly'
        for gate in (self.OLD, self.NEW):
            self.hh.sensor('mmu_entry_%d' % gate).sensor.runout_helper.filament_present = True
        self.hh.run_gcode('MMU_GATE_MAP GATE=%d AVAILABLE=1 MATERIAL=PETG COLOR=abcdef '
                          'NAME=Galaxy TEMP=240 SPOOLID=42 QUIET=1' % self.OLD)

    def test_the_old_gate_is_cleared_and_its_status_left_to_be_checked(self):
        self.hh.run_gcode('MMU_GATE_MAP GATE=%d SPOOLID=42 QUIET=1' % self.NEW)
        self.assertEqual(self.gm.gate_spool_id[self.NEW], 42)
        self.assertEqual((self.gm.gate_spool_id[self.OLD], self.gm.gate_material[self.OLD], self.gm.gate_color[self.OLD],
                          self.gm.gate_filament_name[self.OLD]), (-1, '', '', ''))
        # Its entry sensor still sees filament, of a spool nobody has named
        self.assertEqual(self.gm.gate_status[self.OLD], GATE_UNKNOWN)


if __name__ == '__main__':
    unittest.main()
