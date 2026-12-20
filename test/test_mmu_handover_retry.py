# Happy Hare test harness - retrying a tool change whose load snags at the toolhead entry.
#
# On a Plus4 with the QIDI Box (2026-12-18) a load right after a cut snagged at
# the toolhead entry. The first attempt stalled homing to the hall sensor. After an unload,
# the second attempt reached the hall sensor with 22mm of gear
# travel the encoder never saw, and the move to the nozzle then measured nothing ("Move to
# nozzle failed"). A later load went through untouched, so the snag was intermittent.
#
# retry_tool_change_on_error (upstream, off by default) recovers the filament position,
# unloads and loads the same tool once more before pausing. These tests pin what it does for
# those failures on the qidi_plus4 profile at its preset defaults:
#   - a snag that has cleared by the retry costs one unload and reload, and no pause
#   - a snag that persists still pauses after the second attempt
#   - outside a print the retry needs STANDALONE=1, which a console cycle test must pass
#   - the retry doesn't cut filament that stopped past the blade but short of the gears
#
# The snag is the filament model's jam(): the tip can't advance past a point and the gear slips.
#
#   ./venv/bin/python -m unittest test.test_mmu_handover_retry
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest

from test.hh import profiles, session

logging.getLogger().setLevel(logging.CRITICAL)

FILAMENT_POS_UNLOADED = 0
FILAMENT_POS_LOADED = 10
TIP_AT_GATE = -40.0

ABOVE_HALL = 10.        # mm before the hall sensor: homing to it stalls (first attempt on 18 Dec)
PAST_HALL = 2.          # mm past the hall sensor, above the blade: the nozzle move fails (second attempt)
PAST_BLADE = 8.         # mm past the hall sensor, so past the blade (4mm below it) but short of the gears


def retry_profile(name, retry):
    return profiles.get(name).derive(
        '%s_retry_%d' % (name, retry), syms={'PARAM_RETRY_TOOL_CHANGE_ON_ERROR': retry})


class HandoverCase(unittest.TestCase):
    RETRY = 1
    PROFILE = 'qidi_plus4'

    def setUp(self):
        self.hh = session(retry_profile(self.PROFILE, self.RETRY))
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.assertEqual(self.hh.errors, [], 'bootup was not clean')
        self.mmu = self.hh.mmu
        self.fil = self.hh.filament()
        self.assertEqual(self.mmu.p.retry_tool_change_on_error, self.RETRY)
        for gate in (0, 1):
            self.hh.place_filament(gate, position=TIP_AT_GATE)
            self.hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
        self.hh.heat_extruder(220)
        self.assertEqual(self.hh.errors, [], 'preload was not clean')
        self.attempts = 0
        self.clear_on_retry = False
        load = self.mmu._select_and_load_tool

        def counting_load(*args, **kwargs):
            self.attempts += 1
            if self.attempts > 1 and self.clear_on_retry:
                self.fil.unjam(1)
            return load(*args, **kwargs)

        self.mmu._select_and_load_tool = counting_load

    def gcode(self, script, settle=0.5):
        self.hh.run_gcode(script)
        self.hh.settle(settle)

    def start_print(self):
        """Load T0 and enter a print before exercising the change to T1."""
        self.gcode('MMU_CHANGE_TOOL TOOL=0')
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.gcode('MMU_PRINT_START', settle=1.0)
        self.assertEqual(self.hh.errors, [], 'print start failed')
        self.assertTrue(self.mmu.is_printing())
        self.attempts = 0

    def said(self, text):
        """In the console or the error log since the snag was set"""
        return any(text in line for line in self.hh.console[self.console_mark:] + self.hh.errors[self.error_mark:])

    def snag(self, before_hall=None, past_hall=None):
        self.console_mark, self.error_mark = len(self.hh.console), len(self.hh.errors)
        self.gcode_mark = len(self.hh.gcode.executed)
        hall = self.fil.layout['extruder']
        self.fil.jam(1, ahead=hall - before_hall if before_hall is not None else hall + past_hall)

    def cuts(self):
        return sum(line.strip().startswith('_MMU_CUT_TIP') for line in self.hh.gcode.executed[self.gcode_mark:])

    def assert_changed_to_t1(self):
        self.assertFalse(self.mmu.is_mmu_paused(), self.mmu.psm.reason_for_pause)
        self.assertEqual(self.mmu.tool_selected, 1)
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)


class TestSnagThatClears(HandoverCase):
    """The intermittent case: the snag is gone by the time the retry reloads."""

    def setUp(self):
        super().setUp()
        self.start_print()
        self.clear_on_retry = True

    def test_stall_before_the_hall_sensor_is_retried(self):
        self.snag(before_hall=ABOVE_HALL)
        self.gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.attempts, 2)
        self.assertTrue(self.said('did not reach extruder'))
        self.assertTrue(self.said('Retrying...'))
        self.assert_changed_to_t1()

    def test_failed_move_to_the_nozzle_is_retried(self):
        self.snag(past_hall=PAST_HALL)
        self.gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.attempts, 2)
        self.assertTrue(self.said('Move to nozzle failed'))
        self.assertFalse(self.said('did not reach extruder'))
        self.assertTrue(self.said('Retrying...'))
        self.assert_changed_to_t1()


    def test_retry_does_not_cut_filament_that_never_reached_the_gears(self):
        # Past the blade but not gripped: a cut here would leave a loose piece between the blade
        # and the gears. The extruder can't move this filament, so there is no tip to form; the
        # only cut in the change is the one that took T0 out.
        self.snag(past_hall=PAST_BLADE)
        self.gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertTrue(self.said('Move to nozzle failed'))
        self.assertEqual(self.attempts, 2)
        self.assertEqual(self.cuts(), 1)
        self.assert_changed_to_t1()


class TestSnagThatPersists(HandoverCase):
    """A real blockage: one retry, then the pause, as without the option."""

    def setUp(self):
        super().setUp()
        self.start_print()

    def test_pauses_after_the_second_attempt(self):
        self.snag(before_hall=ABOVE_HALL)
        self.gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.attempts, 2)
        self.assertTrue(self.mmu.is_mmu_paused())
        self.assertIn('Occurred when changing tool', self.mmu.psm.reason_for_pause)



class TestRetryOff(HandoverCase):
    RETRY = 0

    def test_first_failure_pauses(self):
        self.start_print()
        self.snag(before_hall=ABOVE_HALL)
        self.gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.attempts, 1)
        self.assertTrue(self.mmu.is_mmu_paused())


class TestOutsideAPrint(HandoverCase):
    """A console cycle test isn't printing: only STANDALONE=1 turns the retry on there."""

    def setUp(self):
        super().setUp()
        self.gcode('MMU_CHANGE_TOOL TOOL=0')
        self.assertFalse(self.mmu.is_printing())
        self.attempts = 0
        self.clear_on_retry = True
        self.snag(before_hall=ABOVE_HALL)

    def test_no_retry_without_standalone(self):
        self.gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.attempts, 1)
        self.assertNotEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)

    def test_standalone_retries(self):
        self.gcode('MMU_CHANGE_TOOL TOOL=1 STANDALONE=1')
        self.assertEqual(self.attempts, 2)
        self.assert_changed_to_t1()


class TestNonCutterRetry(HandoverCase):
    """Conventional tip forming must survive the retry's early-load exemption."""
    PROFILE = 'boxturtle'

    def setUp(self):
        super().setUp()
        self.assertFalse(self.mmu.has_toolhead_cutter)
        self.start_print()
        self.formed_on = []
        form_tip = self.mmu.form_tip_standalone

        def recording_form_tip(*args, **kwargs):
            self.formed_on.append(self.mmu.gate_selected)
            return form_tip(*args, **kwargs)

        self.mmu.form_tip_standalone = recording_form_tip

    def jam_before_gears(self):
        self.fil.jam(1, ahead=self.fil._extruder_position(1) - 10.)

    def assert_t0_parked(self):
        park = self.fil.layout['mmu_shared_exit'] + self.mmu.mmu_unit().p.gate_parking_distance
        self.assertAlmostEqual(self.fil.tip[0], park, places=1)

    def test_early_snag_retries_without_forming_an_unloaded_tip(self):
        self.clear_on_retry = True
        self.jam_before_gears()
        self.gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.attempts, 2)
        self.assertEqual(self.formed_on, [0])
        self.assert_changed_to_t1()
        self.assert_t0_parked()
        self.assertGreater(self.fil.tip[1], self.fil._extruder_position(1))

    def test_persistent_early_snag_pauses_without_forming_an_unloaded_tip(self):
        self.jam_before_gears()
        self.gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.attempts, 2)
        self.assertEqual(self.formed_on, [0])
        self.assertTrue(self.mmu.is_mmu_paused())
        self.assertNotEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.assertLess(self.fil.tip[1], self.fil._extruder_position(1))
        self.assert_t0_parked()

    def test_failure_after_loading_still_forms_tip_before_retry_unload(self):
        from extras.mmu.mmu_utils import MmuError

        load = self.mmu._select_and_load_tool

        def fail_once_after_load(*args, **kwargs):
            result = load(*args, **kwargs)
            if self.attempts == 1:
                # Keep the real load's physical and logical state. A late failure
                # must not suppress tip forming when withdrawing from the nozzle.
                self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)
                self.assertGreater(self.fil.tip[1], self.fil._extruder_position(1))
                raise MmuError('Injected failure after loading the nozzle')
            return result

        self.mmu._select_and_load_tool = fail_once_after_load
        self.gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.attempts, 2)
        self.assertEqual(self.formed_on, [0, 1])
        self.assert_changed_to_t1()
        self.assert_t0_parked()
        self.assertGreater(self.fil.tip[1], self.fil._extruder_position(1))


if __name__ == '__main__':
    unittest.main()
