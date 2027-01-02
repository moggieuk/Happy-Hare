# Happy Hare test harness - a motor moves only the filament it holds.
#
# The filament model has the gear move filament only while it spans the gear, the extruder only
# while it spans the extruder gears, and a synced move while it spans either. Without that a
# runout whose end has passed the gear unloads as if the gear still had it. It is what lets a
# test show an extruder failing to push a runout's end back to the MMU:
#
#   - the rule itself, on a bare model
#   - QIDI Plus4 (blade before the extruder): cutting the tip of a runout that is past the gear
#     leaves an end nothing can move, where the built-in tip gets it back to the gear
#   - how far that reaches: no further than the extruder's own grip
#   - a jam taken for a runout on an encoder-only unit (needs no grip: nothing can move it)
#
#   ./venv/bin/python -m unittest test.test_mmu_runout_grip
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest
from unittest.mock import patch

from test.hh import profiles, session
from test.hh.filament import FilamentPath, GEAR_BEHIND_PARK, GEAR_PAST_ENTRY
from test.test_mmu_runout_tip import RunoutCase

logging.getLogger().setLevel(logging.CRITICAL)

FILAMENT_POS_LOADED = 10
GATE_EMPTY = 0
TIP_AT_GATE = -40.0


class TestGripRule(unittest.TestCase):
    """The rule on a bare model: entry -150, gear -140, extruder gears 700"""

    def setUp(self):
        self.fil = FilamentPath(2)
        self.gear = self.fil.layout['mmu_entry'] + GEAR_PAST_ENTRY
        self.gears = self.fil.layout['extruder_entry']
        self.fil.place(0, 760.0)

    def strand(self, past):
        self.fil.exhaust(0, at=self.gear + past)
        self.fil.enforce_grip()

    def test_turned_off_the_gear_moves_filament_it_has_lost(self):
        self.fil.exhaust(0, at=self.gear + 30.0)
        self.fil.enforce_grip(enable=False)
        self.fil.advance(0, -50.0, motor_mode='gear')
        self.assertAlmostEqual(self.fil.tip[0], 710.0)

    def test_the_gear_is_just_inside_the_entry_switch_unless_told(self):
        self.assertEqual(self.fil.gear_position(0), self.gear)
        self.fil.enforce_grip(gear=-20.0)
        self.assertEqual(self.fil.gear_position(0), -20.0)

    def test_the_gear_moves_filament_it_holds(self):
        self.fil.enforce_grip()
        self.fil.advance(0, -50.0, motor_mode='gear')
        self.assertAlmostEqual(self.fil.tip[0], 710.0)

    def test_the_gear_cannot_move_filament_whose_end_is_past_it(self):
        self.strand(30.0)
        self.fil.advance(0, -50.0, motor_mode='gear')
        self.assertAlmostEqual(self.fil.tip[0], 760.0)
        self.assertAlmostEqual(self.fil.tail[0], self.gear + 30.0)

    def test_the_gear_cannot_home_filament_whose_end_is_past_it(self):
        self.strand(30.0)
        self.assertIsNone(self.fil.trip_distance(0, -900.0, ['mmu_exit'], sought=False))

    def test_the_gear_lets_go_of_filament_it_feeds_off_its_end(self):
        self.fil.exhaust(0, at=self.gear - 10.0)
        self.fil.enforce_grip()
        self.fil.advance(0, 50.0, motor_mode='gear')
        self.assertAlmostEqual(self.fil.tail[0], self.gear)

    def test_the_extruder_moves_filament_only_while_it_holds_it(self):
        self.strand(100.0)
        self.fil.advance(0, -200.0, motor_mode='extruder')
        self.assertAlmostEqual(self.fil.tip[0], self.gears)
        self.assertAlmostEqual(self.fil.tail[0], self.gear + 40.0)

    def test_a_synced_move_carries_on_once_the_extruder_has_pushed_the_end_back_to_the_gear(self):
        self.strand(30.0)
        self.fil.advance(0, -200.0, motor_mode='synced')
        self.assertAlmostEqual(self.fil.tip[0], 560.0)

    def test_a_synced_move_stops_when_the_end_is_out_of_the_extruders_reach(self):
        self.strand(100.0)
        self.fil.advance(0, -200.0, motor_mode='synced')
        self.assertAlmostEqual(self.fil.tip[0], self.gears)

    def test_a_filament_offered_at_the_gate_is_fed_onto_the_gear(self):
        """Past the entry switch but short of the gear: a forward move takes it, a reverse does not"""
        self.fil.place(0, self.gear - 5.0)
        self.fil.advance(0, -3.0, motor_mode='gear')
        self.assertAlmostEqual(self.fil.tip[0], self.gear - 5.0)
        self.fil.advance(0, 20.0, motor_mode='gear')
        self.assertAlmostEqual(self.fil.tip[0], self.gear + 15.0)

    def test_a_filament_short_of_the_entry_switch_is_not_fed(self):
        self.fil.place(0, self.fil.layout['mmu_entry'] - 5.0)
        self.fil.advance(0, 20.0, motor_mode='gear')
        self.assertAlmostEqual(self.fil.tip[0], self.fil.layout['mmu_entry'] - 5.0)

    def test_the_layout_can_say_where_the_gear_is(self):
        fil = FilamentPath(2, layout={'mmu_gear': -30.0})
        self.assertEqual(fil.gear_position(0), -30.0)

    def test_an_end_just_past_the_entry_switch_is_still_in_the_gear(self):
        self.fil.exhaust_at_entry(0)
        self.assertGreater(self.fil.tail[0], self.fil.layout['mmu_entry'])
        self.assertLess(self.fil.tail[0], self.gear)
        self.fil.advance(0, -50.0, motor_mode='gear')
        self.assertAlmostEqual(self.fil.tip[0], 710.0)

    def test_the_bypass_is_left_alone(self):
        self.fil.enforce_grip()
        self.fil.place(self.fil.bypass, 760.0)
        self.fil.advance(self.fil.bypass, -100.0, motor_mode='extruder')
        self.assertAlmostEqual(self.fil.tip[self.fil.bypass], 660.0)


class TestWhereTheGearIs(unittest.TestCase):
    """What a session takes the gear's place to be when the profile's layout does not say"""

    def boot(self, profile):
        hh = session(profile)
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        return hh, hh.filament()

    def test_a_gear_on_every_gate_is_just_inside_the_entry_switch(self):
        hh, fil = self.boot('boxturtle_test')
        self.assertTrue(hh.mmu.mmu_unit(0).multigear)
        self.assertEqual(fil.gear_position(0), fil.landmark('mmu_entry', 0) + GEAR_PAST_ENTRY)

    def test_one_gear_behind_a_selector_is_just_behind_the_parked_tip(self):
        hh, fil = self.boot('ercf_mmu_cutter')
        unit = hh.mmu.mmu_unit(0)
        self.assertFalse(unit.multigear)
        parked = fil.landmark('mmu_encoder', 0) + unit.p.gate_parking_distance
        self.assertEqual(fil.gear_position(0), parked - GEAR_BEHIND_PARK)

    def test_a_recoverable_runout_past_the_gear_moves_the_gear_within_reach(self):
        hh, fil = self.boot('boxturtle_test')
        end = fil.layout['mmu_shared_exit'] + 2.0
        hh.exhaust_within_reach(0, end)
        self.assertEqual(fil.tail[0], end)
        self.assertEqual(fil.gear_position(0), fil.layout['mmu_exit'] - 5.0)


class TestRunoutPastTheGear(RunoutCase):
    """
    QIDI Plus4, '_MMU_CUT_TIP' with the blade before the extruder. The gear is put where it holds a
    parked filament by its very end, which is as near the shared exit as it can be.
    """
    PROFILE = 'qidi_plus4'

    def setUp(self):
        super().setUp()
        self.gear = self.fil.tip[1]
        self.fil.enforce_grip(gear=self.gear)
        self.reach = self.fil.tip[0] - self.fil._extruder_position(0)

    def past_the_gear_by(self, distance):
        self.exhaust(self.gear + distance)

    def test_the_built_in_tip_returns_the_end_to_the_gear_and_swaps(self):
        self.past_the_gear_by(self.reach - 8.0)
        self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.assert_swapped()
        self.assertLessEqual(self.fil.tail[0], self.gear)

    def test_cutting_the_tip_would_strand_the_end_past_the_gear(self):
        """What a runout did before it formed the built-in tip: the cut end is before the extruder
        gears, so nothing holds the filament"""
        self.past_the_gear_by(self.reach - 8.0)
        with patch.object(type(self.mmu), 'runout_gear_lost_filament', lambda mmu: False):
            self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.assertEqual(self.ran(), ['_MMU_CUT_TIP'])
        self.assert_paused_on_gate_0('Unload sequence failed')
        self.assertLess(self.fil.tip[0], self.fil._extruder_position(0))
        self.assertGreater(self.fil.tail[0], self.gear)

    def test_an_end_beyond_the_extruders_reach_stops_the_swap(self):
        self.past_the_gear_by(self.reach + 20.0)
        self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.assert_paused_on_gate_0('Filament did not clear the extruder entry sensor')
        self.assertGreater(self.fil.tail[0], self.gear)

    def test_a_runout_seen_by_the_shared_exit_is_beyond_the_extruders_reach(self):
        """
        As the simulator has this machine, the shared exit is the parking distance (80mm) past the
        nearest the gear can be, and the extruder holds only the 68mm from its gears to a loaded
        tip. So the end is never returned and the swap stops. Worth a check against the real
        machine: if it is so there, a shared exit runout can only ever pause.
        """
        self.assertGreater(self.fil.layout['mmu_shared_exit'] - self.gear, self.reach)
        self.exhaust(self.fil.layout['mmu_shared_exit'] + 1.0)
        self.sensor_runout('unit0:mmu_shared_exit')
        self.assert_paused_on_gate_0('Filament did not clear the extruder entry sensor')


class TestJamTakenForARunout(unittest.TestCase):
    """
    An ERCF with an encoder and no sensor to ask. Filament that nothing can move looks like a
    runout to it (test_mmu_endless_spool.TestEncoderAlone), so EndlessSpool starts a swap.
    """

    def setUp(self):
        self.hh = session(profiles.get('ercf_mmu_cutter').derive('ercf_encoder_alone', syms={
            'MMU_HAS_SERVO_CUTTER': False, 'VAR_SEQUENCE_USER_POST_UNLOAD_EXTENSION': ''}))
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.fil = self.hh.filament()
        self.mmu = self.hh.mmu
        for gate in (0, 1):
            self.hh.place_filament(gate, position=TIP_AT_GATE)
            self.hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
        self.hh.heat_extruder(220)
        self.hh.run_gcode('MMU_ENDLESS_SPOOL GROUPS=%s ENABLE=1' % ','.join(['1'] * self.mmu.num_gates))
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)
        for name in ('mmu_entry_0', 'extruder', 'toolhead'):
            self.hh.run_gcode('SET_FILAMENT_SENSOR SENSOR=%s ENABLE=0' % name)
        self.loaded = self.fil.tip[0]
        self.fil.jam(0, ahead=self.loaded, behind=self.loaded)
        self.hh.settle()

    # BUG: the unload reports success though the encoder saw the filament move nowhere: the whole
    # bowden unload turns the gear against the jam. Gate 0 is marked empty and gate 1 is loaded
    # into a bowden that still holds gate 0's filament right up to the nozzle. With the extruder
    # or toolhead sensor enabled the unload does fail ("did not clear the extruder entry sensor"),
    # and with the ERCF's cutter step it fails only afterwards, picking the filament up to cut it.
    @unittest.expectedFailure
    def test_the_swap_stops_when_the_unload_moves_nothing(self):
        self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.assertEqual(self.fil.tip[0], self.loaded)
        self.assertEqual(self.mmu.gate_selected, 0)
        self.assertLess(self.fil.tip[1], 0.)


if __name__ == '__main__':
    unittest.main()
