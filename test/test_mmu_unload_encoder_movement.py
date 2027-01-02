# Happy Hare test harness - an unload the encoder saw nothing of.
#
# Where the encoder validates moves, an unload from the extruder back to the gate has to be seen
# by it: the filament passes through the encoder on its way. An encoder that stays still for the
# whole bowden unload and the gate homing means nothing moved - a jam the gear slips against, or
# a filament end the gear no longer holds. Gate homing on the encoder cannot tell: "the encoder
# stopped moving" is also how it knows the filament has cleared it. So the unload is failed
# rather than the gate being parked and the next filament loaded into an occupied bowden.
#
#   ./venv/bin/python -m unittest test.test_mmu_unload_encoder_movement
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest
from unittest.mock import patch

from test.hh import profiles, session

logging.getLogger().setLevel(logging.CRITICAL)

FILAMENT_POS_UNKNOWN = -1
FILAMENT_POS_UNLOADED = 0
FILAMENT_POS_LOADED = 10
TIP_AT_GATE = -40.0
NOT_SEEN = 'encoder saw no filament movement'


class EncoderOnlyCase(unittest.TestCase):
    """An ERCF with its sensors disabled once loaded, so the encoder is all there is to ask."""
    OFF = ('mmu_entry_0', 'extruder', 'toolhead')
    PRE_UNLOAD_TEST = 0

    def profile(self):
        return 'ercf_mmu_cutter'

    def setUp(self):
        self.hh = session(self.profile())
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
        for name in self.OFF:
            self.hh.run_gcode('SET_FILAMENT_SENSOR SENSOR=%s ENABLE=0' % name)
        self.assertEqual(self.hh.errors, [], 'setup was not clean')
        self.mmu.mmu_unit().p.bowden_pre_unload_test = self.PRE_UNLOAD_TEST
        self.loaded = self.fil.tip[0]

    def jam(self):
        """The filament can't move either way: the gear turns and slips"""
        self.fil.jam(0, ahead=self.loaded, behind=self.loaded)
        self.hh.settle()

    def said(self):
        return ' '.join(self.hh.errors).lower()


class TestUnloadTheEncoderSawNothingOf(EncoderOnlyCase):

    def test_a_normal_unload_is_seen_and_succeeds(self):
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_an_unload_that_moves_nothing_fails(self):
        self.jam()
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertIn(NOT_SEEN, self.said())
        self.assertNotEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertEqual(self.fil.tip[0], self.loaded)

    def test_a_jam_taken_for_a_runout_does_not_load_the_next_spool(self):
        """The buzz can't tell this jam from a runout, but the unload that follows can"""
        self.jam()
        self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.assertIn('a runout has been detected', self.said())
        self.assertIn(NOT_SEEN, self.said())
        self.assertEqual(self.mmu.gate_selected, 0)
        self.assertLess(self.fil.tip[1], 0., "gate 1's filament was loaded into an occupied bowden")

    def test_a_jam_stops_automatic_toolchange_retries(self):
        self.mmu.p.retry_tool_change_on_error = 1
        self.jam()
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1 STANDALONE=1')
        self.assertIn(NOT_SEEN, self.said())
        self.assertNotIn('retrying', self.said())
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_UNKNOWN)
        self.assertEqual(self.mmu.gate_selected, 0)
        self.assertLess(self.fil.tip[1], 0.)

    def test_chunk_failure_stops_toolchange_retries(self):
        self.mmu.mmu_unit().p.bowden_move_chunk = 100.
        self.mmu.p.retry_tool_change_on_error = 1
        self.jam()
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1 STANDALONE=1')
        self.assertIn('failed to unload bowden', self.said())
        self.assertNotIn('retrying', self.said())
        self.assertNotEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertEqual(self.mmu.gate_selected, 0)
        self.assertLess(self.fil.tip[1], 0.)

    def test_pause_recovery_does_not_clear_a_jammed_path(self):
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.hh.run_gcode('MMU_PRINT_START')
        self.hh.settle(1.)
        self.assertTrue(self.mmu.is_printing())
        self.mmu.p.filament_recovery_on_pause = 1
        self.jam()
        self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.hh.settle(0.5)
        self.assertTrue(self.mmu.is_mmu_paused())
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_UNKNOWN)
        self.assertEqual(self.mmu.gate_selected, 0)
        self.assertLess(self.fil.tip[1], 0.)

    def test_an_exhausted_spool_still_swaps(self):
        """The end of the filament is past the encoder, and is seen coming back through it"""
        self.fil.exhaust(0, at=self.fil.layout['mmu_encoder'] + 20.0)
        self.hh.settle()
        self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.assertNotIn(NOT_SEEN, self.said())
        self.assertEqual(self.mmu.gate_selected, 1)
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)

    def test_without_encoder_validation_the_unload_is_not_judged(self):
        self.hh.run_gcode('MMU_TEST_CONFIG ENCODER_MOVE_VALIDATION=0')
        self.jam()
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertNotIn(NOT_SEEN, self.said())


class TestUnloadTheEncoderSawNothingOfWithNoCutterStep(TestUnloadTheEncoderSawNothingOf):
    """Without the MMU cutter's pick-up after the unload there is nothing else to notice"""

    def profile(self):
        return profiles.get('ercf_mmu_cutter').derive('ercf_encoder_alone', syms={
            'MMU_HAS_SERVO_CUTTER': False, 'VAR_SEQUENCE_USER_POST_UNLOAD_EXTENSION': ''})


class TestEncoderUnloadMacro(TestUnloadTheEncoderSawNothingOfWithNoCutterStep):

    def setUp(self):
        super().setUp()
        self.mmu.p.gcode_unload_sequence = 1
        self.hh.printer.harness_macro_effects['_MMU_UNLOAD_SEQUENCE'] = lambda m, g: m.run_body(g)

    def test_failed_pretest_aborts_macro_after_partial_movement(self):
        self.mmu.mmu_unit().p.bowden_pre_unload_test = 1
        self.mmu.p.retry_tool_change_on_error = 1
        self.fil.jam(0, ahead=self.loaded, behind=self.loaded - 100.)
        self.hh.settle()
        with patch.object(self.mmu, '_unload_gate', wraps=self.mmu._unload_gate) as park:
            self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1 STANDALONE=1')
        self.assertIn('bowden pre-unload test failed', self.said())
        self.assertNotIn('retrying', self.said())
        park.assert_not_called()
        self.assertEqual(self.mmu.gate_selected, 0)
        self.assertLess(self.fil.tip[1], 0.)

    def test_failed_pretest_stops_swap_without_move_validation(self):
        self.mmu.mmu_unit().p.bowden_pre_unload_test = 1
        self.mmu.mmu_unit().p.encoder_move_validation = 0
        self.jam()
        self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.assertIn('bowden pre-unload test failed', self.said())
        self.assertNotEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertEqual(self.mmu.gate_selected, 0)
        self.assertLess(self.fil.tip[1], 0.)


class TestPreUnloadTestSeesTheJamFirst(EncoderOnlyCase):
    """With 'bowden_pre_unload_test' the jam is caught on the first step, not after the whole bowden"""
    PRE_UNLOAD_TEST = 1

    def test_pretest_can_use_all_remaining_travel(self):
        unit = self.mmu.mmu_unit()
        unit.calibrator.update_bowden_length(300.)
        unit.p.encoder_move_step_size = 15.
        for remaining in (15., 10.):
            with self.subTest(remaining=remaining):
                unit.p.bowden_unload_homing_buffer = 300. - remaining
                with patch.object(self.mmu, 'move_filament', wraps=self.mmu.move_filament) as move, \
                     patch.object(self.mmu, '_fast_bowden_move', wraps=self.mmu._fast_bowden_move) as fast:
                    ratio, buffer = self.mmu._unload_bowden(300.)
                move.assert_any_call('Bowden pre-unload test', -remaining)
                fast.assert_not_called()
                self.assertIsNone(ratio)
                self.assertEqual(buffer, 300. - remaining)

    def test_a_jam_fails_the_pre_unload_test_and_is_not_retried(self):
        self.mmu.p.retry_tool_change_on_error = 1
        self.jam()
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1 STANDALONE=1')
        self.assertIn('bowden pre-unload test failed', self.said())
        self.assertNotIn('retrying', self.said())
        self.assertNotEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertEqual(self.mmu.gate_selected, 0)
        self.assertLess(self.fil.tip[1], 0.)


if __name__ == '__main__':
    unittest.main()
