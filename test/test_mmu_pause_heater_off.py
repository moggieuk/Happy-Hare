# Happy Hare test harness - the pause's hotend off timer after a load or unload heats the extruder again.
#
# An MMU error in a print pauses and locks the MMU, raises idle_timeout to timeout_pause (72000s by
# default) and arms a timer that turns the extruder heater off after disable_heater (600s). If the
# user then runs MMU_LOAD or MMU_UNLOAD before RESUME or MMU_UNLOCK, HH heats the extruder back to the
# paused temperature. That heat must still be turned off after disable_heater, and the timer must not
# fire inside the heat-up wait, because Klipper's TEMPERATURE_WAIT never gives up.
#
#   ./venv/bin/python -m unittest test.test_mmu_pause_heater_off
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest
from unittest.mock import patch

from test.hh import session

logging.getLogger().setLevel(logging.CRITICAL)


class TestPauseHeaterOffAfterReheat(unittest.TestCase):

    PAUSED_TEMP = 210.

    def setUp(self):
        self.hh = session('boxturtle')
        self.hh.boot(calibrate=True)
        self.assertEqual(self.hh.errors, [], 'bootup was not clean')
        self.mmu = self.hh.mmu
        self.heater = self.hh.printer.lookup_object('extruder').get_heater()
        self.idle_timeout = self.hh.printer.lookup_object('idle_timeout')
        self.mmu.select_gate(0)

    def tearDown(self):
        self.hh.close()

    def advance(self, seconds):
        for _ in range(int(seconds) // 60): # advance() caps iterations, so slice it
            self.hh.reactor.advance(60.)

    def pause_and_let_heater_turn_off(self):
        self.heater.set_temp(self.PAUSED_TEMP)
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.hh.run_gcode('MMU_PRINT_START')
        self.mmu.handle_mmu_error("test pause", force_in_print=True)
        self.assertTrue(self.mmu.is_mmu_paused_and_locked())
        self.assertEqual(self.idle_timeout.idle_timeout, self.mmu.p.timeout_pause)
        self.advance(self.mmu.p.disable_heater + 60)
        self.assertEqual(self.heater.target_temp, 0, 'pause did not turn the heater off')

    def assert_heater_turned_off_again(self, after):
        self.assertTrue(self.mmu.is_mmu_paused_and_locked())
        self.advance(self.mmu.p.disable_heater + 60)
        self.assertEqual(self.heater.target_temp, 0,
                         'extruder heater still on %ds after %s in a locked pause'
                         % (self.mmu.p.disable_heater + 60, after))

    def test_mmu_load_in_a_locked_pause_is_turned_off_again(self):
        self.hh.place_filament(0, position=-40.0)
        self.hh.run_gcode('MMU_PRELOAD GATE=0')
        self.pause_and_let_heater_turn_off()

        self.hh.run_gcode('MMU_LOAD')

        self.assertEqual(self.heater.target_temp, self.PAUSED_TEMP, 'expected MMU_LOAD to restore the paused temperature')
        self.assert_heater_turned_off_again('MMU_LOAD')

    def test_mmu_unload_in_a_locked_pause_is_turned_off_again(self):
        self.hh.place_filament(0, position=-40.0)
        self.hh.run_gcode('MMU_PRELOAD GATE=0')
        self.hh.run_gcode('MMU_LOAD')
        self.assertTrue(self.mmu.filament_pos > 0, 'expected gate 0 to be loaded')
        self.pause_and_let_heater_turn_off()

        self.hh.run_gcode('MMU_UNLOAD')

        self.assertEqual(self.heater.target_temp, self.PAUSED_TEMP, 'expected MMU_UNLOAD to restore the paused temperature')
        self.assert_heater_turned_off_again('MMU_UNLOAD')

    def test_failed_heat_up_wait_still_restarts_the_timer(self):
        self.pause_and_let_heater_turn_off()

        def failing_wait(gcmd):
            raise gcmd.error("test: heat-up wait aborted")
        with patch.dict(self.hh.gcode.base_commands, {'TEMPERATURE_WAIT': failing_wait}):
            with self.assertRaises(Exception):
                self.mmu._ensure_safe_extruder_temperature(wait=True) # as the load and unload paths call it

        self.assertEqual(self.heater.target_temp, self.PAUSED_TEMP)
        self.assert_heater_turned_off_again('a failed heat-up wait')

    def test_unlock_still_hands_over_to_idle_timeout(self):
        # Unchanged: MMU_UNLOCK restores the paused temp and the normal idle_timeout, and the
        # pause's timer stays off
        self.pause_and_let_heater_turn_off()

        self.hh.run_gcode('MMU_UNLOCK')

        self.assertEqual(self.heater.target_temp, self.PAUSED_TEMP)
        self.assertEqual(self.idle_timeout.idle_timeout, self.mmu.default_idle_timeout)
        self.advance(self.mmu.p.disable_heater + 60)
        self.assertEqual(self.heater.target_temp, self.PAUSED_TEMP)

    def test_resume_keeps_the_heater_on(self):
        self.pause_and_let_heater_turn_off()
        self.mmu._ensure_safe_extruder_temperature(wait=True) # as the load and unload paths call it

        self.mmu._mmu_unlock()
        self.mmu._continue_after('resume')

        self.advance(self.mmu.p.disable_heater + 60)
        self.assertEqual(self.heater.target_temp, self.PAUSED_TEMP)


class TestPauseHeaterOffDuringSlowHeatUp(unittest.TestCase):
    """
    The harness TEMPERATURE_WAIT completes at once and, run from the test, never lets a timer
    fire. Here it is replaced by the shape of Klipper's own loop (heaters.py cmd_TEMPERATURE_WAIT:
    pause a second, read the sensor, no timeout) with a hotend that heats slower than the shortest
    allowed disable_heater, and MMU_LOAD runs from a reactor callback so timers fire during the wait
    """

    PAUSED_TEMP = 210.
    DISABLE_HEATER = 60       # minval of disable_heater
    COOLED_TEMP = 40.
    HEAT_RATE = 1.5           # C/s, so the heat-up takes about 112s, longer than DISABLE_HEATER
    COOL_RATE = 1.
    HANG = 1800.              # a real TEMPERATURE_WAIT would wait forever

    def setUp(self):
        self.hh = session('boxturtle')
        self.hh.boot(calibrate=True)
        self.assertEqual(self.hh.errors, [], 'bootup was not clean')
        self.mmu = self.hh.mmu
        self.mmu.p.disable_heater = self.DISABLE_HEATER
        self.heaters = self.hh.printer.lookup_object('heaters')
        self.heater = self.hh.printer.lookup_object('extruder').get_heater()
        self.mmu.select_gate(0)
        self.hung = None
        self.waited = []

    def tearDown(self):
        self.hh.close()

    def _temperature_wait(self, gcmd):
        heater = self.heaters.lookup_heater(gcmd.get('SENSOR'))
        minimum = gcmd.get_float('MINIMUM')
        maximum = gcmd.get_float('MAXIMUM')
        reactor = self.hh.reactor
        eventtime = start = reactor.monotonic()
        while not minimum <= heater.smoothed_temp <= maximum:
            if eventtime - start > self.HANG:
                self.hung = (heater.target_temp, heater.smoothed_temp)
                return
            eventtime = reactor.pause(eventtime + 1.)
            if heater.target_temp > heater.smoothed_temp:
                heater.smoothed_temp = min(heater.target_temp, heater.smoothed_temp + self.HEAT_RATE)
            else:
                heater.smoothed_temp = max(heater.target_temp, 25., heater.smoothed_temp - self.COOL_RATE)
        self.waited.append(eventtime - start)

    def test_heat_up_longer_than_disable_heater_completes_and_is_turned_off_again(self):
        self.hh.place_filament(0, position=-40.0)
        self.hh.run_gcode('MMU_PRELOAD GATE=0')
        self.heater.set_temp(self.PAUSED_TEMP)
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.hh.run_gcode('MMU_PRINT_START')
        self.mmu.handle_mmu_error("test pause", force_in_print=True)
        self.assertTrue(self.mmu.is_mmu_paused_and_locked())
        self.hh.reactor.advance(self.DISABLE_HEATER + 60.)
        self.assertEqual(self.heater.target_temp, 0, 'pause did not turn the heater off')
        self.heater.smoothed_temp = self.COOLED_TEMP

        with patch.dict(self.hh.gcode.base_commands, {'TEMPERATURE_WAIT': self._temperature_wait}):
            done = self.hh.reactor.register_callback(lambda eventtime: self.hh.run_gcode('MMU_LOAD'))
            for _ in range(int(self.HANG) // 60 + 2):
                if done.test():
                    break
                self.hh.reactor.advance(60.)

        self.assertIsNone(self.hung, 'TEMPERATURE_WAIT still waiting after %ds (target, temperature): %r'
                          % (self.HANG, self.hung))
        self.assertTrue(done.test(), 'MMU_LOAD did not finish')
        self.assertTrue(self.waited and self.waited[0] > self.DISABLE_HEATER,
                        'expected a heat-up longer than disable_heater, waited %r' % self.waited)
        self.assertEqual(self.heater.target_temp, self.PAUSED_TEMP)

        self.hh.reactor.advance(self.DISABLE_HEATER + 60.)
        self.assertEqual(self.heater.target_temp, 0,
                         'extruder heater still on %ds after MMU_LOAD in a locked pause'
                         % (self.DISABLE_HEATER + 60))


if __name__ == '__main__':
    unittest.main()
