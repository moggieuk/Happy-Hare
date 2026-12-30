# Happy Hare: a recording says when it was made, and which print it is of.
# This file may be distributed under the terms of the GNU GPLv3 license.

import time
import unittest

from test.hh import session


class TestTelemetryPrint(unittest.TestCase):
    def setUp(self):
        self.hh = session('emu')
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True, selected_gate=0)
        self.assertEqual(self.hh.errors, [])
        self.mmu = self.hh.mmu
        from extras.mmu.telemetry.capture import TelemetryCapture
        self.capture = TelemetryCapture(self.mmu)
        self.addCleanup(self.capture.close)

    def records(self):
        return self.capture.read()['records']

    def state(self, name):
        self.mmu.psm.set_print_state(name, call_macro=False)

    def events(self):
        return [record for record in self.records() if record['event'] in ('print_start', 'print_end')]

    def test_the_session_record_says_when_the_printers_clock_read_zero(self):
        header = self.records()[0]
        self.assertEqual(header['event'], 'session')
        # A record's date and time is the epoch plus its timestamp: now, for a record stamped now
        self.assertAlmostEqual(header['clock_epoch'] + self.mmu.reactor.monotonic(), time.time(), delta=5)

    def test_a_print_is_marked_where_it_starts_and_ends_and_named_for_its_file(self):
        self.mmu.print_stats.filename = 'benchy.gcode'
        self.state('started')
        self.state('printing')
        self.state('complete')
        events = self.events()
        self.assertEqual([event['event'] for event in events], ['print_start', 'print_end'])
        self.assertEqual(events[0]['filename'], 'benchy.gcode')
        self.assertEqual(events[1]['print_state'], 'complete')

    def test_a_pause_is_part_of_the_print_it_paused(self):
        self.state('printing')
        self.state('pause_locked')
        self.state('paused')
        self.state('printing')
        self.assertEqual([event['event'] for event in self.events()], ['print_start'])
        self.state('cancelled')
        self.assertEqual(self.events()[-1]['print_state'], 'cancelled')

    def test_a_print_cut_short_by_a_reset_is_ended(self):
        self.state('printing')
        self.hh.run_gcode('MMU_RESET CONFIRM=1')
        self.assertEqual([event['event'] for event in self.events()], ['print_start', 'print_end'])
        self.assertEqual(self.events()[-1]['print_state'], 'ready')
        # And a reset outside a print ends nothing
        self.hh.run_gcode('MMU_RESET CONFIRM=1')
        self.assertEqual(len(self.events()), 2)

    def test_a_pause_outside_a_print_starts_and_ends_nothing(self):
        self.state('ready')
        self.state('pause_locked')
        self.state('ready')
        self.assertEqual(self.events(), [])

    def test_the_state_says_which_print_is_under_way_for_a_recording_that_begins_part_way_through(self):
        self.mmu.print_stats.filename = 'benchy.gcode'
        self.state('printing')
        from extras.mmu.telemetry.capture import TelemetryCapture
        later = TelemetryCapture(self.mmu)
        self.addCleanup(later.close)
        mmu = later.read()['records'][0]['state']['printer']['mmu']
        self.assertEqual((mmu['print_state'], mmu['print_file']), ('printing', 'benchy.gcode'))


if __name__ == '__main__':
    unittest.main()
