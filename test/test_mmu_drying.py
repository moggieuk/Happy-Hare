# Happy Hare filament drying cycle tests.
#
# Klipper's I2C environment drivers expose humidity on their own chip object
# ("aht10 <name>", "htu21d <name>", ...), not on the temperature_sensor. The harness
# reports a steady 40% there, so each test swaps in a stand-in it can fail and zero.

import sys
import unittest
from unittest import mock

from test.hh import profiles, session
from test.hh.bootstrap import PRINTER_STUB

ENV_CHECK_INTERVAL = 30
GATE_UNKNOWN, GATE_EMPTY = -1, 0 # As in mmu_constants


class _FakeHumidityChip:
    """Stand-in for a Klipper aht10/htu21d/sht3x/bme280 chip object."""

    def __init__(self, temperature, humidity):
        self.temperature = temperature
        self.humidity = humidity

    def get_status(self, eventtime=None):
        return {'temperature': round(self.temperature, 2), 'humidity': self.humidity}


class TestDryingHumidity(unittest.TestCase):

    def setUp(self):
        self.hh = session('qidi')
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.unit = self.hh.mmu.mmu_unit(0)
        self.manager = self.unit.environment_manager
        self.sensor_name = self.unit.environment_sensor.split()[-1]

    def _add_chip(self, temperature, humidity):
        chip = _FakeHumidityChip(temperature, humidity)
        self.hh.printer.objects['aht10 %s' % self.sensor_name] = chip
        return chip

    def _dry(self, humidity=20):
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_HEATER DRY=1 TEMP=45 TIMER=60 HUMIDITY=%d' % humidity)
        self.hh.settle()
        return '\n'.join(self.hh.console[at:])

    def test_failed_read_does_not_end_drying_early(self):
        chip = self._add_chip(45., 40)
        self._dry()
        self.assertTrue(self.manager.is_drying())

        # Klipper zeroes temperature and humidity on a failed read and stops sampling
        chip.temperature, chip.humidity = 0., 0
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertTrue(self.manager.is_drying())
        self.hh.run_gcode('MMU_HEATER')
        self.assertEqual(self.hh.errors, [])

        at = len(self.hh.console)
        chip.temperature, chip.humidity = 45., 15
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertFalse(self.manager.is_drying())
        self.assertIn('humidity goal 20.0% reached', '\n'.join(self.hh.console[at:]))

    def test_a_real_zero_humidity_reading_still_meets_the_goal(self):
        chip = self._add_chip(45., 40)
        self._dry()

        at = len(self.hh.console)
        chip.humidity = 0
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertFalse(self.manager.is_drying())
        self.assertIn('humidity goal 20.0% reached', '\n'.join(self.hh.console[at:]))

    def test_humidity_goal_without_a_humidity_reading_is_warned(self):
        del self.hh.printer.objects['aht10 %s' % self.sensor_name]
        output = self._dry()
        self.assertTrue(self.manager.is_drying())
        self.assertIn('reports no humidity reading', output)
        self.assertIn('20.0% humidity goal is ignored', output)

    def test_no_warning_when_the_sensor_reports_humidity(self):
        self._add_chip(45., 40)
        output = self._dry()
        self.assertTrue(self.manager.is_drying())
        self.assertNotIn('reports no humidity reading', output)
        self.assertEqual(self.hh.errors, [])



class TestDryingVent(unittest.TestCase):

    def setUp(self):
        self.hh = session('qidi')
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.unit = self.hh.mmu.mmu_unit(0)
        self.vent = self.hh.printer.lookup_object('gcode_macro _MMU_VENT')

    def test_vent_macro_is_told_which_unit_is_drying(self):
        self.hh.run_gcode('MMU_HEATER DRY=1 TEMP=45 TIMER=60 VENT_INTERVAL=1')
        self.hh.settle()
        self.assertEqual(self.vent.calls, [])
        self.hh.reactor.advance(60 + ENV_CHECK_INTERVAL)
        self.assertEqual(self.vent.calls[0], '_MMU_VENT UNIT=%s OPEN=1' % self.unit.name)


class TestDryingRotationWhilePrinting(unittest.TestCase):
    """The QIDI Box turns its spools with a gear per gate (gear_rotates_spool)."""

    def setUp(self):
        self.hh = session('qidi')
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.unit = self.hh.mmu.mmu_unit(0)
        self.manager = self.unit.environment_manager
        self.toolhead = self.hh.printer.lookup_object('toolhead')
        self.stepper_enable = self.hh.printer.lookup_object('stepper_enable')
        self.motion_queuing = self.hh.printer.lookup_object('motion_queuing')
        self.mcu = self.hh.printer.lookup_object('mcu')
        for gate in (1, 2):
            self.hh.run_gcode('MMU_GATE_MAP GATE=%d AVAILABLE=0 QUIET=1' % gate)
            # Gears are auto-enabled by their steps on real Klipper
            self._enable(gate).motor_enable(0.)

    def _est(self):
        return self.mcu.estimated_print_time(self.hh.reactor.monotonic())

    def _gear(self, gate):
        return self.unit.drive_obj(gate).mmu_gear_stepper

    def _enable(self, gate):
        return self.stepper_enable.lookup_enable(self._gear(gate).stepper.get_name())

    def _moves(self, gate, since=0):
        return self._gear(gate).manual_trapq.moves[since:]

    def _record_queueing(self, step_gen_ahead=0.):
        """Records (est_print_time, restart point, queued end time) for every background move"""
        queued = []
        restart = self.motion_queuing.calc_step_gen_restart
        note = self.motion_queuing.note_mcu_movequeue_activity

        def calc_step_gen_restart(est_print_time):
            if step_gen_ahead:
                self.motion_queuing.last_step_gen_time = est_print_time + step_gen_ahead
            return restart(est_print_time)

        def note_mcu_movequeue_activity(mq_time, *args, **kwargs):
            est = self._est()
            point = max(est + self._gear(1).BACKGROUND_MOVE_START_TIME, calc_step_gen_restart(est))
            queued.append((est, point, mq_time))
            return note(mq_time, *args, **kwargs)

        self.addCleanup(mock.patch.stopall)
        mock.patch.object(self.motion_queuing, 'calc_step_gen_restart', side_effect=calc_step_gen_restart).start()
        mock.patch.object(self.motion_queuing, 'note_mcu_movequeue_activity', side_effect=note_mcu_movequeue_activity).start()
        return queued

    def _dry_and_rotate(self, in_print=True, rotate_in_print=1, gates='GATES=1,2 '):
        self.unit.p.heater_rotate_in_print = rotate_in_print
        if in_print:
            self.hh.run_gcode('MMU_TEST_CONFIG test_force_in_print=1')
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_HEATER DRY=1 %sROTATE=1 ROTATE_INTERVAL=1 TEMP=45 TIMER=60' % gates)
        # Rotation runs on the third check
        self.hh.reactor.advance(3 * ENV_CHECK_INTERVAL + 20)
        return '\n'.join(self.hh.console[at:])

    def _no_background_moves(self):
        return mock.patch.object(type(self._gear(1)), 'can_background_move', return_value=False)

    def test_idle_gears_rotate_without_stalling_the_toolhead(self):
        dwells = len(self.toolhead.dwells)
        before = {gate: len(self._moves(gate)) for gate in (0, 1, 2)}
        queued = self._record_queueing()

        self._dry_and_rotate()

        self.assertTrue(self.manager.is_drying())
        self.assertEqual(len(self.toolhead.dwells), dwells)
        self.assertEqual(self._moves(0, before[0]), [])
        ends = {}
        for gate in (1, 2):
            moves = self._moves(gate, before[gate])
            self.assertGreater(len(moves), 1) # Split into short moves
            self.assertAlmostEqual(sum(m['axes_r'][0] * self._distance(m) for m in moves), -100., places=3)
            ends[gate] = max(m['print_time'] + m['accel_t'] + m['cruise_t'] + m['decel_t'] for m in moves)
            el = self._enable(gate)
            self.assertFalse(el.is_motor_enabled())
            self.assertGreaterEqual(el.transitions[-1][0], ends[gate])
        # One spool after the other
        self.assertGreaterEqual(self._moves(2, before[2])[0]['print_time'], ends[1])
        self.assertTrue(queued)
        self.assertEqual(self.hh.errors, [])

    @staticmethod
    def _distance(move):
        accel_d = .5 * move['cruise_v'] * move['accel_t']
        return 2. * accel_d + move['cruise_v'] * move['cruise_t']

    def test_configured_rotation_distance_while_printing(self):
        self.unit.p.heater_rotate_distance = 50.
        before = {gate: len(self._moves(gate)) for gate in (1, 2)}
        queued = self._record_queueing()
        self._dry_and_rotate()
        for gate in (1, 2):
            moves = self._moves(gate, before[gate])
            self.assertTrue(moves)
            self.assertAlmostEqual(sum(m['axes_r'][0] * self._distance(m) for m in moves), -50., places=3)
        self._assert_bounded(queued)
        self.assertEqual(self.hh.errors, [])

    def test_configured_rotation_speed_while_printing(self):
        self.unit.p.heater_rotate_speed = 10.
        before = {gate: len(self._moves(gate)) for gate in (1, 2)}
        queued = self._record_queueing()
        self._dry_and_rotate()
        for gate in (1, 2):
            moves = self._moves(gate, before[gate])
            self.assertTrue(moves)
            self.assertAlmostEqual(max(m['cruise_v'] for m in moves), 10.)
            self.assertAlmostEqual(sum(m['axes_r'][0] * self._distance(m) for m in moves), -100., places=3)
        self._assert_bounded(queued)
        self.assertEqual(self.hh.errors, [])

    def _assert_bounded(self, queued):
        segment_time = sys.modules[type(self.manager).__module__].ROTATE_SEGMENT_TIME
        self.assertTrue(queued)
        for _, point, mq_time in queued:
            self.assertLessEqual(mq_time, point + segment_time + 1e-6)

    def test_little_is_queued_ahead_so_a_step_flush_never_waits_long(self):
        queued = self._record_queueing()
        self._dry_and_rotate()
        self._assert_bounded(queued)

    def test_moves_start_after_steps_already_generated(self):
        queued = self._record_queueing(step_gen_ahead=0.7)
        before = len(self._moves(1))
        self._dry_and_rotate()
        self._assert_bounded(queued)
        for (est, _, _), move in zip(queued, self._moves(1, before)):
            self.assertGreaterEqual(move['print_time'], est + 0.7)

    def test_skipped_while_printing_unless_enabled(self):
        before = len(self._moves(1))
        at = len(self.hh.console)
        self._dry_and_rotate(rotate_in_print=0)
        self.hh.reactor.advance(2 * 60) # Two more rotation intervals
        output = self.hh.console[at:]
        self.assertTrue(self.manager.is_drying())
        self.assertEqual(self._moves(1, before), [])
        self.assertFalse(any('Rotating spools' in line for line in output))
        skipped = [line for line in output if 'rotation is skipped while printing' in line]
        self.assertEqual(len(skipped), 1)
        self.assertIn('set heater_rotate_in_print', skipped[0])

    def test_skipped_while_printing_when_not_possible(self):
        before = len(self._moves(1))
        with self._no_background_moves():
            output = self._dry_and_rotate()
        self.assertTrue(self.manager.is_drying())
        self.assertEqual(self._moves(1, before), [])
        self.assertIn('needs a gear per gate', output)
        self.assertEqual(self.hh.errors, [])

    def test_rotation_requested_while_printing_is_not_refused(self):
        self.hh.run_gcode('MMU_TEST_CONFIG test_force_in_print=1')
        with self._no_background_moves():
            self.hh.run_gcode('MMU_HEATER DRY=1 GATES=1,2 ROTATE=1 TEMP=45 TIMER=60')
            self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertTrue(self.manager.is_drying())
        self.assertEqual(self.hh.errors, [])

    def test_a_shared_heater_rotates_without_explicit_gates(self):
        before = {gate: len(self._moves(gate)) for gate in (1, 2)}
        output = self._dry_and_rotate(gates='')
        self.assertTrue(self.manager.is_drying())
        for gate in (1, 2):
            self.assertGreater(len(self._moves(gate, before[gate])), 0)
        self.assertNotIn('cannot rotate', output)
        self.assertEqual(self.hh.errors, [])

    def test_nothing_rotates_while_paused(self):
        before = len(self._moves(1))
        with mock.patch.object(type(self.hh.mmu), 'is_paused', return_value=True):
            self._dry_and_rotate()
        self.assertEqual(self._moves(1, before), [])
        self.assertTrue(self.manager.is_drying())

    def test_stopping_the_cycle_finishes_the_move_and_turns_the_gear_off(self):
        before = len(self._moves(1))
        self.unit.p.heater_rotate_in_print = 1
        self.hh.run_gcode('MMU_TEST_CONFIG test_force_in_print=1')
        self.hh.run_gcode('MMU_HEATER DRY=1 GATES=1,2 ROTATE=1 ROTATE_INTERVAL=1 TEMP=45 TIMER=60')
        # The third check (60s) starts the rotation
        self.hh.reactor.advance(2 * ENV_CHECK_INTERVAL + 0.01)
        moved = len(self._moves(1, before))
        self.assertGreater(moved, 0)
        self.hh.run_gcode('MMU_HEATER STOP=1')
        self.hh.reactor.advance(10)
        self.assertEqual(len(self._moves(1, before)), moved)
        self.assertFalse(self._enable(1).is_motor_enabled())
        self.assertEqual(len(self._moves(2)), 0)

    def test_an_error_while_rotating_does_not_stop_drying(self):
        with mock.patch.object(type(self._gear(1)), 'do_background_move', side_effect=Exception('boom')):
            output = self._dry_and_rotate()
        self.assertTrue(self.manager.is_drying())
        self.assertIn('Spool rotation while printing stopped: boom', output)

    def test_outside_a_print_rotation_is_unchanged(self):
        before = len(self._moves(1))
        output = self._dry_and_rotate(in_print=False, rotate_in_print=0)
        self.assertIn('Rotating spools in gates: 0,1,2,3...', output)
        self.assertGreater(len(self._moves(1, before)), 0)


class TestDryingRotationOnKalico(unittest.TestCase):
    """Kalico releases up to v2026.10.00 have no motion_queuing, so rotation is skipped in a print."""

    SESSION_KWARGS = {'kalico': True}

    def setUp(self):
        self.hh = session('qidi', **self.SESSION_KWARGS)
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.assertEqual(self.hh.errors, [], 'bootup was not clean')
        self.unit = self.hh.mmu.mmu_unit(0)
        self.manager = self.unit.environment_manager
        for gate in (1, 2):
            self.hh.run_gcode('MMU_GATE_MAP GATE=%d AVAILABLE=0 QUIET=1' % gate)

    def _gear(self, gate):
        return self.unit.drive_obj(gate).mmu_gear_stepper

    def _dry_and_rotate(self):
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_HEATER DRY=1 GATES=1,2 ROTATE=1 ROTATE_INTERVAL=1 TEMP=45 TIMER=60')
        self.hh.reactor.advance(3 * ENV_CHECK_INTERVAL + 20)
        return '\n'.join(self.hh.console[at:])

    def test_background_moves_are_not_available(self):
        self.assertFalse(self._gear(1).can_background_move())
        self.assertFalse(self.manager.can_rotate_while_printing())

    def test_drying_continues_without_rotation_while_printing(self):
        self.unit.p.heater_rotate_in_print = 1
        self.hh.run_gcode('MMU_TEST_CONFIG test_force_in_print=1')
        moves = len(self._gear(1).manual_trapq.moves)
        output = self._dry_and_rotate()
        self.assertTrue(self.manager.is_drying())
        self.assertEqual(len(self._gear(1).manual_trapq.moves), moves)
        self.assertIn('needs a gear per gate and a recent Klipper or Kalico', output)
        self.assertEqual(self.hh.errors, [])

    def test_outside_a_print_rotation_is_unchanged(self):
        moves = len(self._gear(1).manual_trapq.moves)
        output = self._dry_and_rotate()
        self.assertIn('Rotating spools in gates: 0,1,2,3...', output)
        self.assertGreater(len(self._gear(1).manual_trapq.moves), moves)
        self.assertEqual(self.hh.errors, [])

    def test_shared_heater_limit_applies(self):
        heater = self.hh.printer.lookup_object('heaters').heaters[self.unit.filament_heater.split()[-1]]
        self.hh.run_gcode('MMU_GATE_MAP GATE=0 MATERIAL=PLA AVAILABLE=1 QUIET=1')
        self.hh.run_gcode('MMU_HEATER DRY=1 GATES=1,2 TEMP=60 TIMER=60')
        self.assertEqual(heater.target_temp, 45.)


class TestDryingRotationOnOldKlipper(TestDryingRotationOnKalico):
    """Klipper before motion_queuing uses the same emulator."""

    SESSION_KWARGS = {'old_klipper': True}


class TestDryingEnclosureLimit(unittest.TestCase):
    """The QIDI Box has one heater, so every spool in it is heated, selected for drying or not."""

    def setUp(self):
        self.hh = session('qidi')
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.unit = self.hh.mmu.mmu_unit(0)
        self.manager = self.unit.environment_manager
        heater_name = self.unit.filament_heater.split()[-1]
        self.heater = self.hh.printer.lookup_object('heaters').heaters[heater_name]
        for gate in range(4):
            self.hh.run_gcode('MMU_GATE_MAP GATE=%d AVAILABLE=0 QUIET=1' % gate)

    def _load(self, gate, material='PLA'):
        self.hh.run_gcode('MMU_GATE_MAP GATE=%d MATERIAL=%s AVAILABLE=1 QUIET=1' % (gate, material))

    def _dry(self, temp=60):
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_HEATER DRY=1 GATES=1,2 TEMP=%d TIMER=60' % temp)
        return '\n'.join(self.hh.console[at:])

    def test_filament_in_an_unselected_gate_limits_the_temperature(self):
        self._load(0)
        output = self._dry()
        self.assertTrue(self.manager.is_drying())
        self.assertEqual(self.heater.target_temp, 45.)
        self.assertIn('limited to 45.0°C, the maximum for PLA in gate 0', output)
        self.assertIn('Drying temp: 45.0', output)

    def test_unknown_material_counts_as_the_default_drying_temperature(self):
        self.unit.p.heater_default_dry_temp = 50.
        self._load(0, material='MYSTERY')
        self._dry()
        self.assertEqual(self.heater.target_temp, 50.)

    def test_no_limit_with_all_gates_empty(self):
        output = self._dry()
        self.assertEqual(self.heater.target_temp, 60.)
        self.assertNotIn('limited', output)

    def test_the_limit_never_raises_the_temperature(self):
        self._load(0, material='PETG')
        output = self._dry(temp=50)
        self.assertEqual(self.heater.target_temp, 50.)
        self.assertNotIn('limited', output)

    def test_limit_applies_when_filament_is_loaded_during_drying(self):
        self._dry()
        self._load(0)
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertEqual(self.heater.target_temp, 45.)

    def test_limit_is_kept_for_the_rest_of_the_cycle(self):
        self._load(0)
        self._dry()
        self.hh.run_gcode('MMU_GATE_MAP GATE=0 AVAILABLE=0 QUIET=1')
        self.hh.reactor.advance(2 * ENV_CHECK_INTERVAL)
        self.assertTrue(self.manager.is_drying())
        self.assertEqual(self.heater.target_temp, 45.)

    def test_a_manual_temperature_is_limited_too(self):
        self._load(0)
        self._dry()
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_HEATER TEMP=60')
        self.assertEqual(self.heater.target_temp, 45.)
        self.assertIn('limited to 45.0°C', '\n'.join(self.hh.console[at:]))
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertEqual(self.heater.target_temp, 45.)

        # Still limited after the filament is unloaded
        self.hh.run_gcode('MMU_GATE_MAP GATE=0 AVAILABLE=0 QUIET=1')
        self.hh.run_gcode('MMU_HEATER TEMP=60')
        self.hh.reactor.advance(2 * ENV_CHECK_INTERVAL)
        self.assertEqual(self.heater.target_temp, 45.)

    def test_a_lower_manual_temperature_is_used(self):
        self._load(0)
        self._dry()
        self.hh.run_gcode('MMU_HEATER TEMP=40')
        self.assertEqual(self.heater.target_temp, 40.)

    def test_raw_heater_control_outside_a_cycle_is_unchanged(self):
        self._load(0)
        self.hh.run_gcode('MMU_HEATER TEMP=60')
        self.assertFalse(self.manager.is_drying())
        self.assertEqual(self.heater.target_temp, 60.)


class TestDryingDuringPause(unittest.TestCase):
    """heater_pause_temp turns the drying heater off or lowers it while the print is paused."""

    def setUp(self):
        self.hh = session('qidi')
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.unit = self.hh.mmu.mmu_unit(0)
        self.manager = self.unit.environment_manager
        heater_name = self.unit.filament_heater.split()[-1]
        self.heater = self.hh.printer.lookup_object('heaters').heaters[heater_name]
        for gate in range(4):
            self.hh.run_gcode('MMU_GATE_MAP GATE=%d AVAILABLE=0 QUIET=1' % gate)
        self.paused = False
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(type(self.hh.mmu), 'is_paused', side_effect=lambda: self.paused).start()

    def _dry(self, temp=60, timer=60):
        self.hh.run_gcode('MMU_HEATER DRY=1 GATES=1,2 TEMP=%d TIMER=%d' % (temp, timer))

    def _pause(self, paused=True):
        at = len(self.hh.console)
        self.paused = paused
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        return '\n'.join(self.hh.console[at:])

    def test_drying_continues_through_a_pause_by_default(self):
        self.assertEqual(self.unit.p.heater_pause_temp, -1.)
        self._dry()
        output = self._pause()
        self.assertEqual(self.heater.target_temp, 60.)
        self.assertNotIn('Print paused', output)

    def test_heater_off_while_paused_and_back_on_resume(self):
        self.unit.p.heater_pause_temp = 0.
        self._dry()
        output = self._pause()
        self.assertEqual(self.heater.target_temp, 0.)
        self.assertIn('Print paused: drying heater turned off until resume', output)
        self.assertTrue(self.manager.is_drying())
        output = self._pause(False)
        self.assertEqual(self.heater.target_temp, 60.)
        self.assertIn('Print resumed: drying heater restored', output)

    def test_heater_lowered_while_paused(self):
        self.unit.p.heater_pause_temp = 30.
        self._dry()
        output = self._pause()
        self.assertEqual(self.heater.target_temp, 30.)
        self.assertIn('limited to 30.0°C until resume', output)
        self._pause(False)
        self.assertEqual(self.heater.target_temp, 60.)

    def test_pause_temperature_never_raises_the_heater(self):
        self.unit.p.heater_pause_temp = 55.
        self._dry(temp=50)
        self._pause()
        self.assertEqual(self.heater.target_temp, 50.)

    def test_drying_started_while_paused_starts_lowered(self):
        self.unit.p.heater_pause_temp = 0.
        self.paused = True
        self._dry()
        self.assertEqual(self.heater.target_temp, 0.)
        self._pause(False)
        self.assertEqual(self.heater.target_temp, 60.)

    def test_manual_temperature_while_paused_is_used_on_resume(self):
        self.unit.p.heater_pause_temp = 0.
        self._dry()
        self._pause()
        self.hh.run_gcode('MMU_HEATER TEMP=50')
        self.assertEqual(self.heater.target_temp, 0.)
        self._pause(False)
        self.assertEqual(self.heater.target_temp, 50.)

    def test_filament_loaded_while_paused_limits_the_restored_temperature(self):
        self.unit.p.heater_pause_temp = 0.
        self._dry()
        self._pause()
        self.hh.run_gcode('MMU_GATE_MAP GATE=0 MATERIAL=PLA AVAILABLE=1 QUIET=1')
        self._pause(False)
        self.assertEqual(self.heater.target_temp, 45.)

    def test_the_drying_timer_keeps_running_while_paused(self):
        self.unit.p.heater_pause_temp = 0.
        self._dry(timer=1)
        self._pause()
        self.hh.reactor.advance(ENV_CHECK_INTERVAL + 1)
        self.assertFalse(self.manager.is_drying())
        self.assertEqual(self.heater.target_temp, 0.)
        # Nothing comes back on resume once the cycle is over
        self._pause(False)
        self.assertEqual(self.heater.target_temp, 0.)

    def test_raw_heater_control_outside_a_cycle_is_unchanged(self):
        self.unit.p.heater_pause_temp = 0.
        self.paused = True
        self.hh.run_gcode('MMU_HEATER TEMP=50')
        self.assertEqual(self.heater.target_temp, 50.)

    def test_manual_temperature_before_the_pause_is_noticed_is_restored(self):
        # The command applies the pause before the 30 s check sees it
        self.unit.p.heater_pause_temp = 0.
        self._dry()
        self.paused = True
        self.hh.run_gcode('MMU_HEATER TEMP=50')
        self.assertEqual(self.heater.target_temp, 0.)
        self._pause(False)
        self.assertEqual(self.heater.target_temp, 50.)

    def test_disabling_the_option_while_paused_says_why(self):
        self.unit.p.heater_pause_temp = 0.
        self._dry()
        self._pause()
        self.unit.p.heater_pause_temp = -1.
        at = len(self.hh.console)
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        output = '\n'.join(self.hh.console[at:])
        self.assertEqual(self.heater.target_temp, 60.)
        self.assertIn('heater_pause_temp disabled: drying heater restored', output)
        self.assertNotIn('Print resumed', output)

    def test_status_shows_the_pause(self):
        self.unit.p.heater_pause_temp = 30.
        self._dry()
        self._pause()
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_HEATER')
        output = '\n'.join(self.hh.console[at:])
        self.assertIn('Paused: drying heater limited to 30.0°C until resume', output)
        self._pause(False)
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_HEATER')
        self.assertNotIn('Paused:', '\n'.join(self.hh.console[at:]))

    def test_resume_on_the_last_check_does_not_heat_again(self):
        self.unit.p.heater_pause_temp = 0.
        self._dry(timer=1)
        self._pause()
        with mock.patch.object(self.manager, '_heater_on', wraps=self.manager._heater_on) as heater_on:
            self._pause(False)
            self.assertFalse(self.manager.is_drying())
        heater_on.assert_not_called()
        self.assertEqual(self.heater.target_temp, 0.)


# The EMU's per-gate heaters are the user's own [heater_generic] sections
EMU_HEATERS_STUB = PRINTER_STUB + ''.join('''
[heater_generic unit0_heater%d]
heater_pin: unit0_gate%d:PA1
sensor_type: Generic 3950
sensor_pin: unit0_gate%d:PA2
control: watermark
min_temp: 0
max_temp: 100
''' % (g, g, g) for g in range(5))


class TestDryingDuringPausePerGate(unittest.TestCase):
    """With a heater per gate (EMU) every active gate heater follows heater_pause_temp."""

    def setUp(self):
        profile = profiles.get('emu').derive('emu_heaters', syms={
            'MMU_HAS_HEATER': True, 'PARAM_MAX_CONCURRENT_HEATERS': 2})
        self.hh = session(profile, printer_stub=EMU_HEATERS_STUB)
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.unit = self.hh.mmu.mmu_unit(0)
        self.manager = self.unit.environment_manager
        heaters = self.hh.printer.lookup_object('heaters').heaters
        self.heaters = [heaters['unit0_heater%d' % g] for g in range(4)]
        self.paused = False
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(type(self.hh.mmu), 'is_paused', side_effect=lambda: self.paused).start()

    def _targets(self):
        return [h.target_temp for h in self.heaters]

    def test_active_gate_heaters_follow_the_pause(self):
        self.assertTrue(self.manager.has_per_gate_heaters())
        self.unit.p.heater_pause_temp = 30.
        self.hh.run_gcode('MMU_HEATER DRY=1 GATES=1,2 TEMP=50 TIMER=60')
        self.assertEqual(self._targets(), [0., 50., 50., 0.])
        self.paused = True
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertEqual(self._targets(), [0., 30., 30., 0.])
        self.paused = False
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertEqual(self._targets(), [0., 50., 50., 0.])

    def test_command_on_one_gate_while_paused_others_still_follow(self):
        # Setting one gate before the check must not stop the other gate following the pause
        self.unit.p.heater_pause_temp = 0.
        self.hh.run_gcode('MMU_HEATER DRY=1 GATES=0,1 TEMP=50 TIMER=60')
        self.assertEqual(self._targets(), [50., 50., 0., 0.])
        self.paused = True
        self.hh.run_gcode('MMU_HEATER TEMP=45 GATES=0')
        self.assertEqual(self._targets(), [0., 50., 0., 0.])
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertEqual(self._targets(), [0., 0., 0., 0.])
        self.hh.reactor.advance(2 * ENV_CHECK_INTERVAL)
        self.assertEqual(self._targets(), [0., 0., 0., 0.])

    def test_command_on_one_gate_before_resume_others_still_restored(self):
        self.unit.p.heater_pause_temp = 0.
        self.hh.run_gcode('MMU_HEATER DRY=1 GATES=0,1 TEMP=50 TIMER=60')
        self.paused = True
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertEqual(self._targets(), [0., 0., 0., 0.])
        self.paused = False
        self.hh.run_gcode('MMU_HEATER TEMP=45 GATES=0')
        self.assertEqual(self._targets(), [45., 0., 0., 0.])
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertEqual(self._targets(), [45., 50., 0., 0.])
        self.hh.reactor.advance(2 * ENV_CHECK_INTERVAL)
        self.assertEqual(self._targets(), [45., 50., 0., 0.])

    def test_finished_gate_is_still_raw_control_while_paused(self):
        # Gates 0 and 1 finish after two minutes and gate 2 starts, the cycle keeps running
        self.unit.p.heater_pause_temp = 0.
        self.hh.run_gcode('MMU_HEATER DRY=1 GATES=0,1,2 TEMP=50 TIMER=2')
        self.hh.reactor.advance(5 * ENV_CHECK_INTERVAL)
        self.assertEqual(self._targets(), [0., 0., 50., 0.])
        self.paused = True
        self.hh.run_gcode('MMU_HEATER TEMP=45 GATES=0')
        self.assertEqual(self._targets()[0], 45.)
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertEqual(self._targets(), [45., 0., 0., 0.])
        self.paused = False
        self.hh.reactor.advance(ENV_CHECK_INTERVAL)
        self.assertEqual(self._targets(), [45., 0., 50., 0.])


class TestDryingStatus(unittest.TestCase):
    """printer.mmu.drying: the running cycle of each unit, or None."""

    def setUp(self):
        self.hh = session('qidi')
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.unit = self.hh.mmu.mmu_unit(0)
        sensor_name = self.unit.environment_sensor.split()[-1]
        self.hh.printer.objects['aht10 %s' % sensor_name] = _FakeHumidityChip(25., 60)

    def _drying(self):
        return self.hh.mmu.get_status(self.hh.reactor.monotonic())['drying']

    def test_no_cycle_reports_none(self):
        self.assertEqual(self._drying(), [None])

    def test_running_cycle_is_reported_and_stays_fixed(self):
        self.hh.run_gcode('MMU_HEATER DRY=1 TEMP=45 TIMER=60 HUMIDITY=20')
        self.hh.settle()
        cycle = self._drying()[0]
        self.assertEqual((cycle['temp'], cycle['humidity_target']), (45, 20))
        self.assertGreater(cycle['end_time'], cycle['start_time'])
        self.hh.reactor.advance(ENV_CHECK_INTERVAL * 2)
        self.assertEqual(self._drying()[0], cycle)

    def test_stopped_cycle_reports_none_again(self):
        self.hh.run_gcode('MMU_HEATER DRY=1 TEMP=45 TIMER=60')
        self.hh.settle()
        self.hh.run_gcode('MMU_HEATER STOP=1')
        self.hh.settle()
        self.assertEqual(self._drying(), [None])


class TestDryingStatusCycle(unittest.TestCase):
    """The reported cycle follows the temperature cap and, with a heater per gate, the gate schedule."""

    def _drying(self, hh):
        return hh.mmu.get_status(hh.reactor.monotonic())['drying'][0]

    def test_temp_is_the_capped_target(self):
        hh = session('qidi')
        self.addCleanup(hh.close)
        hh.boot()
        sensor_name = hh.mmu.mmu_unit(0).environment_sensor.split()[-1]
        hh.printer.objects['aht10 %s' % sensor_name] = _FakeHumidityChip(25., 60)
        manager = hh.mmu.mmu_unit(0).environment_manager
        hh.run_gcode('MMU_HEATER DRY=1 TEMP=60 TIMER=60')
        hh.settle()
        manager._drying_temp_cap = 40.
        self.assertEqual(self._drying(hh)['temp'], 40.)

    def test_per_gate_end_is_unknown_until_every_gate_has_started(self):
        profile = profiles.get('emu').derive('emu_heaters_status', syms={
            'MMU_HAS_HEATER': True, 'PARAM_MAX_CONCURRENT_HEATERS': 2})
        hh = session(profile, printer_stub=EMU_HEATERS_STUB)
        self.addCleanup(hh.close)
        hh.boot()
        hh.run_gcode('MMU_HEATER DRY=1 GATES=0,1,2 TEMP=50 TIMER=2')
        cycle = self._drying(hh)
        self.assertIsNotNone(cycle['start_time'])
        self.assertIsNone(cycle['end_time'])
        hh.reactor.advance(5 * ENV_CHECK_INTERVAL)
        cycle = self._drying(hh)
        self.assertGreater(cycle['end_time'], cycle['start_time'] + 2 * 60)

    def test_per_gate_end_ignores_a_gate_that_finished_early(self):
        profile = profiles.get('emu').derive('emu_heaters_status_done', syms={
            'MMU_HAS_HEATER': True, 'PARAM_MAX_CONCURRENT_HEATERS': 2})
        hh = session(profile, printer_stub=EMU_HEATERS_STUB)
        self.addCleanup(hh.close)
        hh.boot()
        manager = hh.mmu.mmu_unit(0).environment_manager
        hh.run_gcode('MMU_HEATER DRY=1 GATES=0,1 TEMP=50 TIMER=60')
        active_end = manager._gate_drying[0]['end_time']
        # Gate 1 reached its humidity goal early but keeps its original, later deadline
        manager._gate_drying[1]['end_time'] = active_end + 3600
        complete = manager._state_set.__globals__['DRYING_STATE_COMPLETE']
        manager._gate_drying[1]['state'] = complete
        manager._state_set(1, complete)
        self.assertEqual(self._drying(hh)['end_time'], active_end)


class TestDryingRotation(unittest.TestCase):
    """The QIDI Box turns a spool by retracting its gear (gear_rotates_spool)."""

    def setUp(self):
        self.hh = session('qidi')
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.unit = self.hh.mmu.mmu_unit(0)
        self.moves = []
        real_move = self.hh.mmu.move_filament

        def record(trace_str, dist, speed=None, **kwargs):
            if trace_str.startswith("Rotating spool"):
                self.moves.append((self.hh.mmu.gate_selected, dist, speed))
            return real_move(trace_str, dist, speed=speed, **kwargs)
        self.hh.mmu.move_filament = record
        # Gates 0 and 1 ejected (spool end secured), 2 and 3 still hold filament
        self.hh.run_gcode('MMU_GATE_MAP GATES=0,1 AVAILABLE=0 QUIET=1')
        self.hh.run_gcode('MMU_GATE_MAP GATES=2,3 AVAILABLE=1 QUIET=1')

    def _rotate_once(self):
        self.hh.run_gcode('MMU_HEATER DRY=1 TEMP=45 TIMER=60 ROTATE=1 GATES=0,1')
        self.hh.settle()
        self.hh.reactor.advance(self.unit.p.heater_rotate_interval * 60 + ENV_CHECK_INTERVAL)

    def test_gates_with_filament_are_never_rotated(self):
        self._rotate_once()
        self.assertEqual(sorted({gate for gate, _, _ in self.moves}), [0, 1])

    def test_default_rotation_retracts_100mm_at_gear_speed(self):
        self._rotate_once()
        self.assertEqual(self.moves, [(0, -100.0, None), (1, -100.0, None)])

    def test_rotation_distance_and_speed_are_configurable(self):
        self.unit.p.heater_rotate_distance = 50.0
        self.unit.p.heater_rotate_speed = 80.0
        self._rotate_once()
        self.assertEqual(self.moves, [(0, -50.0, 80.0), (1, -50.0, 80.0)])


# BoxTurtle is type-B with an eSpooler; give it an enclosure heater and environment sensor
BOXTURTLE_DRYER = profiles.BOXTURTLE.derive(
    'boxturtle_dryer',
    syms={
        'MMU_HAS_HEATER': True,
        'MMU_HAS_ENVIRONMENT_SENSOR': True,
        'PARAM_FILAMENT_HEATER': 'unit0_heater',
    },
    extra_params={'PARAM_MISC_HARDWARE': """[heater_generic unit0_heater]
heater_pin: unit0:PB10
sensor_type: Generic 3950
sensor_pin: unit0:PB2
control: watermark
min_temp: 0
max_temp: 70
"""},
    description='BoxTurtle 1.0 (4 gates) · eSpooler · enclosure heater')

TIP_AT_GATE = -40.0 # Past the entry switch: where a user's push leaves it


class TestDryingESpoolerQueue(unittest.TestCase):

    def setUp(self):
        self.hh = session(BOXTURTLE_DRYER)
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.manager = self.hh.mmu.mmu_unit(0).environment_manager
        self.hh.run_gcode('MMU_GATE_MAP GATES=0,1,2 AVAILABLE=0 QUIET=1')
        self.hh.run_gcode('MMU_HEATER DRY=1 TEMP=45 TIMER=60 ROTATE=2')
        self.hh.settle()

    def test_pending_burst_skips_newly_loaded_gate(self):
        with mock.patch.object(self.manager, '_rotate_spool') as rotate:
            self.manager._rotate_spools_in_gates([0, 1, 2])
            self.hh.place_filament(1, position=TIP_AT_GATE)
            self.hh.run_gcode('MMU_PRELOAD GATE=1')
            self.assertGreater(self.hh.mmu.gate_status[1], GATE_EMPTY)
            self.manager._handle_espooler_burst_done(0)
            self.assertEqual(rotate.call_args_list, [mock.call(0), mock.call(2)])

    def test_pending_burst_is_discarded_on_stop(self):
        with mock.patch.object(self.manager, '_rotate_spool') as rotate:
            self.manager._rotate_spools_in_gates([0, 1])
            self.hh.run_gcode('MMU_HEATER STOP=1')
            self.manager._handle_espooler_burst_done(0)
            rotate.assert_called_once_with(0)


class TestDryingRotationOfLoadedGates(unittest.TestCase):
    """ROTATE=2 rotates loaded spools one at a time by feeding each part way into the bowden."""

    PROFILE = BOXTURTLE_DRYER

    def setUp(self):
        self.hh = session(self.PROFILE)
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.mmu = self.hh.mmu
        self.unit = self.mmu.mmu_unit(0)
        self.manager = self.unit.environment_manager
        for gate in (0, 1, 2): # Gate 3 stays empty
            self.hh.place_filament(gate, position=TIP_AT_GATE)
            self.hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
        self.mmu.select_gate(3)
        self.assertEqual(self.hh.errors, [])
        self.length = self.unit.calibrator.get_bowden_length(0) / 2.
        self.step = self.unit.p.heater_rotate_distance

        # What each loaded gate did: ('load'|'unload', gate, bowden_move) or ('feed', gate, dist, speed).
        # A gear that turns an empty spool retracts instead: (gate, filament_pos at the time) in retracts
        self.events = []
        self.retracts = []
        real_load, real_unload, real_move = self.mmu.load_sequence, self.mmu.unload_sequence, self.mmu.move_filament

        def load(bowden_move=None, **kwargs):
            self.events.append(('load', self.mmu.gate_selected, bowden_move))
            return real_load(bowden_move=bowden_move, **kwargs)

        def unload(bowden_move=None, **kwargs):
            self.events.append(('unload', self.mmu.gate_selected, bowden_move))
            return real_unload(bowden_move=bowden_move, **kwargs)

        def move(trace_str, dist, speed=None, **kwargs):
            if trace_str == "Rotating spool for drying":
                if dist > 0:
                    self.events.append(('feed', self.mmu.gate_selected, dist, speed))
                else:
                    self.retracts.append((self.mmu.gate_selected, self.mmu.filament_pos))
            return real_move(trace_str, dist, speed=speed, **kwargs)

        self.mmu.load_sequence, self.mmu.unload_sequence, self.mmu.move_filament = load, unload, move

    def _dry(self, rotate=2, extra=''):
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_HEATER DRY=1 TEMP=45 TIMER=600 ROTATE=%d ROTATE_INTERVAL=1 %s' % (rotate, extra))
        self.hh.settle()
        return '\n'.join(self.hh.console[at:])

    def _rotate(self, times=1):
        # One rotation every 90s with a 1 minute interval checked every 30s
        for _ in range(times):
            self.hh.reactor.advance(90)
            self.hh.settle()

    def _gate_walk(self, gate, speed=None):
        # Half the bowden fed heater_rotate_distance at a time (one move per rotation), then
        # unloaded in the same rotation as the last feed
        step = self.unit.p.heater_rotate_distance # May be changed by a test
        walk, fed = [('load', gate, step)], step
        while fed < self.length - 0.01:
            move = min(step, self.length - fed)
            walk.append(('feed', gate, move, speed))
            fed += move
        return walk + [('unload', gate, self.length)]

    def test_loaded_gates_rotate_one_at_a_time_and_loop(self):
        rotations = len(self._gate_walk(0)) - 1 # Every load or feed is one rotation
        self._dry()
        self._rotate(3 * rotations + 1)
        self.assertEqual(self.events,
                         self._gate_walk(0) + self._gate_walk(1) + self._gate_walk(2) + [('load', 0, self.step)])
        self.assertTrue(self.manager.is_drying())
        self.assertEqual(self.hh.errors, [])

    def test_nothing_moves_before_the_first_interval(self):
        self._dry()
        self.hh.reactor.advance(30)
        self.hh.settle()
        self.assertEqual(self.events, [])

    def test_needs_a_gripping_gear(self):
        # filament_always_gripped is the one test, even with an eSpooler or a gear that turns the spool
        self.unit.filament_always_gripped = False
        output = self._dry()
        self.assertIn('its gear does not always grip the filament', output)
        self.assertIn('Rotating empty spools only', output)
        self.assertFalse(self.manager.get_drying_snapshot()['rotate_loaded'])
        self.assertTrue(self.manager.get_drying_snapshot()['rotate_enabled'])
        self._rotate(3)
        self.assertEqual(self.events, [])

    def test_rotation_distance_and_speed_are_configurable(self):
        self.unit.p.heater_rotate_distance = 200.
        self.unit.p.heater_rotate_speed = 30.
        walk = self._gate_walk(0, speed=30.)
        self._dry()
        self._rotate(len(walk) - 1)
        self.assertEqual(self.events, walk)

    def test_gate_rests_in_the_bowden_between_rotations(self):
        self._dry()
        self._rotate()
        self.assertEqual(self.mmu.gate_selected, 0)
        self.assertEqual(self.mmu.filament_pos, 3) # FILAMENT_POS_IN_BOWDEN
        gear = self.unit.drive_obj(0).mmu_gear_stepper.stepper.get_name()
        self.assertFalse(self.hh.printer.lookup_object('stepper_enable').lookup_enable(gear).is_motor_enabled())
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_HEATER')
        self.assertIn('gate 0 is %.0f of %.0fmm into the bowden' % (self.step, self.length), '\n'.join(self.hh.console[at:]))

    def test_explicit_gates_are_the_only_ones_rotated(self):
        self._dry(extra='GATES=1,3')
        self._rotate(5)
        self.assertEqual({e[1] for e in self.events}, {1})

    def test_a_new_cycle_after_stop_rotates_its_own_gates(self):
        # As on a real QIDI Box: GATES=0,2, gate 0 is fed once, STOP, then GATES=2,3
        self._dry(extra='GATES=0,2')
        self._rotate()
        self.assertEqual(self.events, [('load', 0, self.step)])
        self.hh.run_gcode('MMU_HEATER STOP=1')
        self.hh.settle()
        self.assertEqual(self.events[-1], ('unload', 0, self.step))
        self.events.clear()
        self._dry(extra='GATES=2,3')
        self._rotate(2)
        self.assertEqual(self.events[:1], [('load', 2, self.step)])
        self.assertEqual(self.hh.errors, [])

    def test_a_gate_of_unknown_status_is_rotated(self):
        # After a restart the gate map can show '?' for loaded gates, as on a real QIDI Box
        self.mmu.gate_maps.set_gate_status(2, GATE_UNKNOWN)
        self._dry(extra='GATES=2,3')
        self._rotate()
        self.assertEqual(self.events, [('load', 2, self.step)])
        self.assertEqual(self.hh.errors, [])

    def _shared_exit(self):
        return self.hh.filament().layout['mmu_shared_exit']

    def _gate_moved(self, gate):
        return any(g == gate and dist for g, dist, *_ in self.hh.filament().history)

    def test_a_gate_found_empty_is_skipped(self):
        # Gate 3 has no filament but isn't known to be empty. Its entry switch shows the lane
        # clear, so it is marked empty without moving and the walk carries on with the next gate
        self.mmu.gate_maps.set_gate_status(3, GATE_UNKNOWN)
        output = self._dry(extra='GATES=0,3')
        self.manager._walk_last_gate = 0 # Start at gate 3
        self.hh.filament().history.clear()
        self._rotate()
        self.assertEqual(self.mmu.gate_status[3], GATE_EMPTY)
        self.assertFalse(self._gate_moved(3))
        self.assertTrue(self.manager.get_drying_snapshot()['rotate_loaded'])
        self._rotate()
        self.assertEqual([e for e in self.events if e[1] == 0][:1], [('load', 0, self.step)])
        self.assertTrue(self.manager.is_drying())
        self.assertEqual(self.hh.errors, [])
        self.assertNotIn('stopped for the rest', output)

    def test_a_lane_no_switch_sees_is_skipped_once_its_pickup_finds_nothing(self):
        # With no entry switch only a pickup can tell: gate 3 is tried, nothing moves or triggers,
        # so it is marked empty and skipped, as MMU_CHECK_GATE would
        sm = self.mmu.sensor_manager
        check = sm.check_gate_sensor

        def without_entry(name, gate):
            return None if name == 'mmu_entry' and gate == 3 else check(name, gate)
        self.mmu.gate_maps.set_gate_status(3, GATE_UNKNOWN)
        self._dry(extra='GATES=0,3')
        self.manager._walk_last_gate = 0 # Start at gate 3
        self.hh.filament().history.clear()
        with mock.patch.object(sm, 'check_gate_sensor', side_effect=without_entry):
            self._rotate()
        self.assertTrue(self._gate_moved(3)) # The pickup was tried
        self.assertEqual(self.mmu.gate_status[3], GATE_EMPTY)
        self.assertEqual(self.mmu.filament_pos, 0) # FILAMENT_POS_UNLOADED
        self.assertEqual(self.events, []) # Picked up nothing, so nothing loaded
        self.assertTrue(self.manager.get_drying_snapshot()['rotate_loaded'])
        self._rotate()
        self.assertEqual(self.events[:1], [('load', 0, self.step)])
        self.assertEqual(self.hh.errors, [])

    def test_a_jammed_gate_stops_rotation_and_is_not_marked_empty(self):
        # Gate 0 jams just short of the gate homing switch while its entry switch still sees the
        # filament: not an empty lane. Its gate and the filament position are left unknown, and no
        # other gate is loaded on the next interval
        self.hh.filament().jam(0, ahead=self._shared_exit() - 10.)
        self._dry()
        self._rotate()
        self.assertEqual(self.mmu.gate_status[0], GATE_UNKNOWN)
        self.assertEqual(self.mmu.filament_pos, -1) # FILAMENT_POS_UNKNOWN
        self.assertEqual(self.events, [])
        self.assertEqual(len(self.hh.errors), 1)
        self.assertIn('Drying rotation of gate 0 failed', self.hh.errors[0])
        self.assertFalse(self.manager.get_drying_snapshot()['rotate_loaded'])
        self._rotate(3)
        self.assertEqual(self.events, []) # Gate 1 is never loaded
        self.assertNotIn(0, {gate for gate, _ in self.retracts}) # Nor is gate 0 turned as an empty spool
        self.assertNotEqual(self.mmu.gate_status[0], GATE_EMPTY)
        self.assertTrue(self.manager.is_drying())

    def test_filament_in_the_shared_path_stops_rotation(self):
        # Gate 2's filament is past the shared exit though the MMU is recorded as unloaded (pushed
        # in by hand, say). The live switch wins: nothing is selected or loaded into the occupied path
        self.hh.place_filament(2, position=self._shared_exit() + 20.)
        self.assertEqual(self.mmu.filament_pos, 0) # FILAMENT_POS_UNLOADED
        self._dry()
        self._rotate()
        self.assertEqual(self.events, [])
        self.assertEqual(self.mmu.gate_selected, 3)
        self.assertEqual(len(self.hh.errors), 1)
        self.assertIn("Drying rotation of gate 0 failed: Filament is in the shared path at 'mmu_shared_exit'", self.hh.errors[0])
        self.assertTrue(self.manager.is_drying())
        self.assertFalse(self.manager.get_drying_snapshot()['rotate_loaded'])

    def _hold_command_during_rotation(self, command=None):
        # A command paused part way through a move holds the G-code mutex, and the step must wait
        # for it. Klipper's run_script() takes the mutex; the harness's doesn't, so this one does
        gcode = self.hh.gcode
        mutex = gcode.get_mutex()
        real_run_script = gcode.run_script

        def run_script(script):
            with mutex:
                real_run_script(script)
        self._dry()
        with mock.patch.object(gcode, 'run_script', run_script):
            mutex.lock()
            try:
                self._rotate()
                self.assertEqual(self.events, [], 'moved filament while another command held the mutex')
                if command is not None:
                    command()
            finally:
                mutex.unlock()
            self.hh.settle()

    def test_queued_step_does_not_run_in_a_new_cycle(self):
        def restart():
            self.hh.gcode.run_script_from_command('MMU_HEATER STOP=1')
            self.hh.gcode.run_script_from_command(
                'MMU_HEATER DRY=1 TEMP=45 TIMER=600 ROTATE=2 ROTATE_INTERVAL=1 GATES=1')
        self._hold_command_during_rotation(restart)
        self.assertEqual(self.events, [])
        self.assertEqual(self.retracts, [])
        self._rotate()
        self.assertEqual(self.events, [('load', 1, self.step)])
        self.assertEqual(self.hh.errors, [])

    def test_a_step_waits_for_the_command_running_now(self):
        self._hold_command_during_rotation()
        self.assertEqual(self.events, [('load', 0, self.step)])
        self.assertEqual(self.hh.errors, [])

    def test_says_when_no_gate_is_loaded(self):
        output = self._dry(extra='GATES=3')
        self._rotate(3)
        said = '\n'.join(self.hh.console)
        self.assertEqual(said.count('No loaded gate to rotate'), 1)
        self.assertEqual(self.events, [])

    def test_rotate_1_never_moves_loaded_gates(self):
        self._dry(rotate=1)
        self._rotate(4)
        self.assertEqual(self.events, [])

    def test_stop_unloads_the_gate_and_restores_the_selection(self):
        self._dry()
        self._rotate()
        self.hh.run_gcode('MMU_HEATER STOP=1')
        self.hh.settle()
        self.assertEqual(self.events[-1], ('unload', 0, self.step))
        self.assertEqual(self.mmu.filament_pos, 0) # FILAMENT_POS_UNLOADED
        self.assertEqual(self.mmu.gate_selected, 3)
        self.assertEqual(self.mmu.gate_status[0], 1) # Still available, parked at its gate
        self.assertEqual(self.hh.errors, [])

    def test_cycle_end_unloads_the_gate(self):
        self.hh.run_gcode('MMU_HEATER DRY=1 TEMP=45 TIMER=2 ROTATE=2 ROTATE_INTERVAL=1')
        self.hh.settle()
        self._rotate(2)
        self.hh.reactor.advance(120)
        self.hh.settle()
        self.assertFalse(self.manager.is_drying())
        self.assertEqual(self.events[-1][0], 'unload')
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertEqual(self.mmu.gate_selected, 3)
        self.assertEqual(self.hh.errors, [])

    def test_waits_while_the_toolhead_is_loaded(self):
        self.hh.heat_extruder(220)
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.mmu.filament_pos, 10) # FILAMENT_POS_LOADED
        self.events.clear()
        output = self._dry()
        self.assertIn('Loaded spools will rotate once the toolhead is unloaded', output)
        self._rotate(3)
        self.assertEqual(self.events, [])
        self.assertTrue(self.manager.is_drying())

    def test_starts_once_the_toolhead_is_unloaded(self):
        # As the start message promises: an unload with no gate out in the bowden doesn't stop rotation
        self.hh.heat_extruder(220)
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        self._dry()
        self._rotate()
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertNotIn('stopped for the rest of the drying cycle', '\n'.join(self.hh.console[at:]))
        self.events.clear()
        self._rotate()
        self.assertEqual(self.events[0][0], 'load')
        self.assertTrue(self.manager.get_drying_snapshot()['rotate_loaded'])
        self.assertEqual(self.hh.errors, [])

    def test_tool_change_unloads_the_gate_first_and_stops_rotation(self):
        self._dry()
        self._rotate()
        self.hh.heat_extruder(220)
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.events[1], ('unload', 0, self.step)) # Before the tool change's own load
        self.assertEqual(self.events[2][:2], ('load', 1))
        self.assertEqual(self.mmu.gate_selected, 1)
        self.assertEqual(self.mmu.filament_pos, 10)
        self.assertIn('stopped for the rest of the drying cycle', '\n'.join(self.hh.console[at:]))
        self.hh.run_gcode('MMU_UNLOAD')
        self.events.clear()
        self._rotate(3)
        self.assertEqual(self.events, [])
        self.assertTrue(self.manager.is_drying())

    def test_print_start_unloads_the_gate_and_stops_rotation(self):
        self._dry()
        self._rotate()
        self.hh.printer.send_event("mmu:printing", self.hh.reactor.monotonic())
        self.hh.settle()
        self.assertEqual(self.events[-1], ('unload', 0, self.step))
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertFalse(self.manager.get_drying_snapshot()['rotate_loaded'])
        self.assertEqual(self.manager.get_drying_snapshot()['rotate_stopped'], 'a print started')

    def test_a_failed_move_stops_rotation_but_not_drying(self):
        from extras.mmu.mmu_utils import MmuError
        self._dry()
        self._rotate()
        real_move = self.mmu.move_filament

        def fail(trace_str, dist, **kwargs):
            if trace_str == "Rotating spool for drying":
                raise MmuError("simulated jam")
            return real_move(trace_str, dist, **kwargs)
        self.mmu.move_filament = fail
        self._rotate()
        self.assertEqual(len(self.hh.errors), 1)
        self.assertIn('Drying rotation of gate 0 failed: simulated jam', self.hh.errors[0])
        self.assertTrue(self.manager.is_drying())
        self.assertFalse(self.manager.get_drying_snapshot()['rotate_loaded'])

    def test_another_operation_moving_the_gate_is_noticed(self):
        self._dry()
        self._rotate()
        self.hh.run_gcode('MMU_UNLOAD') # Stops rotation too, as any unload does
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertIsNone(self.manager.get_drying_snapshot()['rotate_gate'])


class TestDryingRotationOfLoadedGatesOnAGearTurnedUnit(TestDryingRotationOfLoadedGates):
    """The same on a QIDI Box: no eSpooler, the gear itself turns the spool both ways."""

    PROFILE = 'qidi'

    def test_expiry_during_empty_spool_move_prevents_a_new_load(self):
        self._dry()
        move = self.mmu.move_filament

        def expire(trace_str, dist, **kwargs):
            result = move(trace_str, dist, **kwargs)
            if trace_str == "Rotating spool for drying" and dist < 0:
                now = self.hh.reactor.monotonic()
                self.manager._drying_end_time = now
                self.manager._check_mmu_environment(now)
            return result

        with mock.patch.object(self.mmu, 'move_filament', expire):
            self._rotate()
        self.assertFalse(self.manager.is_drying())
        self.assertEqual(self.events, [])
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertEqual(self.hh.errors, [])

    def test_queued_step_does_not_retract_a_newly_preloaded_gate(self):
        def preload():
            self.hh.place_filament(3, position=TIP_AT_GATE)
            self.hh.gcode.run_script_from_command('MMU_PRELOAD GATE=3')
            self.assertGreater(self.mmu.gate_status[3], GATE_EMPTY)
        self._hold_command_during_rotation(preload)
        self.assertEqual(self.retracts, [])
        self.assertEqual(self.events, [('load', 0, self.step)])
        self.assertEqual(self.hh.errors, [])

    def test_empty_spools_turn_only_while_no_loaded_gate_is_out(self):
        self._dry()
        self._rotate(len(self._gate_walk(0)) + 1) # A whole walk of gate 0 and the start of gate 1
        self.assertTrue(self.retracts)
        self.assertEqual({gate for gate, _ in self.retracts}, {3}) # Only the empty gate
        self.assertEqual({pos for _, pos in self.retracts}, {0}) # FILAMENT_POS_UNLOADED: nothing in the bowden
        self.assertEqual(self.hh.errors, [])


class TestDryingRotationOfLoadedGatesOnAGrippedUnit(TestDryingRotationOfLoadedGates):
    """A QIDI Box set up as vendor 'Other' with filament_always_gripped: 1, as on a real machine.
    The gear grips the filament but isn't known to turn the spool, and there is no eSpooler.
    Loaded spools are a normal partial load and unload, so they still rotate; empty ones can't."""

    PROFILE = 'qidi'

    def setUp(self):
        super().setUp()
        self.unit.gear_rotates_spool = False
        self.assertTrue(self.unit.filament_always_gripped)
        self.assertFalse(self.unit.has_espooler())

    def test_only_loaded_spools_rotate(self):
        output = self._dry()
        self.assertIn('Only loaded spools will rotate', output)
        self.assertNotIn('ignoring', output)
        self.assertTrue(self.manager.get_drying_snapshot()['rotate_loaded'])
        self._rotate(len(self._gate_walk(0)) + 1)
        self.assertEqual(self.events[:len(self._gate_walk(0))], self._gate_walk(0))
        self.assertEqual(self.retracts, []) # The empty gate 3 is never turned
        self.assertEqual(self.hh.errors, [])

    def test_rotate_1_is_ignored(self):
        output = self._dry(rotate=1)
        self.assertIn('Rotation requested but no eSpooler and the gear motor cannot turn the spool - ignoring', output)
        self.assertFalse(self.manager.get_drying_snapshot()['rotate_enabled'])

    def test_needs_a_gripping_gear(self):
        self.unit.filament_always_gripped = False
        output = self._dry()
        self.assertIn('its gear does not always grip the filament', output)
        self.assertIn('No spools will rotate', output)
        self.assertNotIn('ignoring', output) # Said once, not again as for ROTATE=1
        self.assertFalse(self.manager.get_drying_snapshot()['rotate_enabled'])
        self._rotate(3)
        self.assertEqual(self.events, [])

    def test_status_says_rotation_is_not_enabled(self):
        self._dry(rotate=0)
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_HEATER')
        self.assertIn('Spool rotation not enabled', '\n'.join(self.hh.console[at:]))


class TestDryingRotationOfLoadedGatesPerGate(unittest.TestCase):
    """With a heater per gate (EMU) ROTATE=2 dries and rotates the loaded gates without GATES."""

    def setUp(self):
        profile = profiles.get('emu').derive('emu_heaters_rotate', syms={
            'MMU_HAS_HEATER': True, 'PARAM_MAX_CONCURRENT_HEATERS': 4})
        self.hh = session(profile, printer_stub=EMU_HEATERS_STUB)
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.mmu = self.hh.mmu
        self.manager = self.mmu.mmu_unit(0).environment_manager
        for gate in (0, 1):
            self.hh.place_filament(gate, position=TIP_AT_GATE)
            self.hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
        self.assertEqual(self.hh.errors, [])

    def _start_gate_zero(self):
        self.hh.run_gcode('MMU_HEATER DRY=1 TEMP=45 TIMER=600 ROTATE=2 ROTATE_INTERVAL=1')
        self.hh.settle()
        self.hh.reactor.advance(90)
        self.hh.settle()
        self.assertEqual(self.manager.get_drying_snapshot()['rotate_gate'], 0)

    def _check_parked_then_next_gate(self):
        self.assertEqual(self.manager._get_active_gates(), [1])
        self.assertEqual(self.mmu.filament_pos, 0)
        self.assertIsNone(self.manager.get_drying_snapshot()['rotate_gate'])
        self.hh.reactor.advance(90)
        self.hh.settle()
        self.assertEqual(self.manager.get_drying_snapshot()['rotate_gate'], 1)
        self.assertEqual(self.hh.errors, [])

    def test_completed_gate_is_parked_before_next_feed(self):
        self._start_gate_zero()
        self.manager._gate_drying[0]['end_time'] = self.hh.reactor.monotonic() + 1
        self.hh.reactor.advance(30)
        self.hh.settle()
        self._check_parked_then_next_gate()

    def test_timer_during_parking_does_not_start_next_gate_early(self):
        self._start_gate_zero()
        unload = self.mmu.unload_sequence

        def tick(**kwargs):
            self.manager._check_mmu_environment(self.hh.reactor.monotonic())
            return unload(**kwargs)

        with mock.patch.object(self.mmu, 'unload_sequence', tick):
            self.hh.run_gcode('MMU_HEATER STOP=1 GATES=0')
            self.hh.settle()
        self._check_parked_then_next_gate()

    def test_cancelled_gate_is_parked_while_other_gates_keep_drying(self):
        self._start_gate_zero()
        self.hh.run_gcode('MMU_HEATER STOP=1 GATES=0')
        self.hh.settle()
        self._check_parked_then_next_gate()

    def test_loaded_gates_rotate_without_gates(self):
        self.assertTrue(self.manager.has_per_gate_heaters())
        loads = []
        real_load = self.mmu.load_sequence

        def load(bowden_move=None, **kwargs):
            loads.append(self.mmu.gate_selected)
            return real_load(bowden_move=bowden_move, **kwargs)
        self.mmu.load_sequence = load

        at = len(self.hh.console)
        self.hh.run_gcode('MMU_HEATER DRY=1 TEMP=45 TIMER=600 ROTATE=2 ROTATE_INTERVAL=1')
        self.hh.settle()
        output = '\n'.join(self.hh.console[at:])
        self.assertNotIn('requires explicit GATES', output)
        self.assertTrue(self.manager.is_drying())
        self.assertTrue(self.manager.get_drying_snapshot()['rotate_loaded'])
        self.hh.reactor.advance(90)
        self.hh.settle()
        self.assertEqual(loads, [0])
        self.assertEqual(self.hh.errors, [])


class TestDryingRotationOfLoadedGatesUnavailable(unittest.TestCase):

    def test_needs_a_type_b_unit(self):
        hh = session('ercf_vvd')
        self.addCleanup(hh.close)
        hh.boot()
        at = len(hh.console)
        hh.run_gcode('MMU_HEATER UNIT=1 DRY=1 TEMP=45 TIMER=60 ROTATE=2')
        hh.settle()
        output = '\n'.join(hh.console[at:])
        self.assertIn('ROTATE=2 cannot rotate loaded spools on', output)
        self.assertIn('it needs a type-B MMU', output)
        manager = hh.mmu.mmu_machine.units[1].environment_manager
        self.assertTrue(manager.is_drying())
        self.assertTrue(manager.get_drying_snapshot()['rotate_enabled'])
        self.assertFalse(manager.get_drying_snapshot()['rotate_loaded'])


if __name__ == '__main__':
    unittest.main()
