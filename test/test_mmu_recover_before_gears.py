# Happy Hare test harness - recovering filament that stopped between the entry sensor and the gears.
#
# With the cutter before the extruder, a load that snags past the blade but short of the gears
# leaves the entry sensor covered by filament the extruder never gripped. Cutting it would leave
# a loose piece in the toolhead, so the unload that follows must not.
#
#   ./venv/bin/python -m unittest test.test_mmu_recover_before_gears
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest

from test.hh import profiles, session

logging.getLogger().setLevel(logging.CRITICAL)

FILAMENT_POS_UNLOADED = 0
FILAMENT_POS_IN_BOWDEN = 3
FILAMENT_POS_IN_EXTRUDER = 9
TIP_AT_GATE = -40.0
PAST_BLADE = 8.         # mm past the entry sensor: past the blade (4mm below it), short of the gears (24mm)


class TestUnloadAfterSnagBeforeGears(unittest.TestCase):

    def setUp(self):
        self.hh = session(profiles.get('qidi_plus4'))
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.mmu = self.hh.mmu
        self.fil = self.hh.filament()
        for gate in (0, 1):
            self.hh.place_filament(gate, position=TIP_AT_GATE)
            self.hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
        self.hh.heat_extruder(220)
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.hh.run_gcode('MMU_PRINT_START')
        self.hh.settle(1.0)
        self.assertEqual(self.hh.errors, [], 'setup was not clean')

    def cuts(self):
        return sum(line.strip().startswith('_MMU_CUT_TIP') for line in self.hh.gcode.executed[self.mark:])

    def test_unload_does_not_cut_filament_the_gears_never_gripped(self):
        self.mark = len(self.hh.gcode.executed)
        self.fil.jam(1, ahead=self.fil.layout['extruder'] + PAST_BLADE)
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        self.hh.settle(0.5)
        self.assertTrue(self.mmu.is_mmu_paused())
        self.assertTrue(any('Move to nozzle failed' in e for e in self.hh.errors))
        self.assertEqual(self.cuts(), 1) # T0's
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.cuts(), 1)
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_failed_grip_check_recovers_as_in_the_extruder(self):
        move_filament = self.mmu.move_filament

        def failing(trace, *args, **kwargs):
            if trace and trace.startswith('Checking extruder grip'):
                raise self.hh.printer.command_error("Stepper fault")
            return move_filament(trace, *args, **kwargs)

        self.mmu.move_filament = failing
        self.mmu.set_filament_pos_state(FILAMENT_POS_IN_BOWDEN, silent=True)
        self.hh.run_gcode('MMU_RECOVER')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_IN_EXTRUDER)


if __name__ == '__main__':
    unittest.main()
