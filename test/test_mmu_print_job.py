# Tests for playing a print job in the console (`/print job`, test/console.py) and for the
# fake Klipper G-code it relies on: KEY=VALUE parsing, gcode_move's movement modes, the
# extruder heater commands and the speed override HH saves and restores around a toolchange.
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import contextlib
import io
import logging
import os
import tempfile
import unittest
from unittest.mock import patch
from types import SimpleNamespace

from test.hh import install, session
from test.hh import print_job
from test import console as console_mod

logging.getLogger().setLevel(logging.CRITICAL)

install()  # put the fake klippy tree on sys.path before importing gcode

import gcode as gcode_mod  # noqa: E402


class TestGcodeParser(unittest.TestCase):

    def parse(self, line):
        printer = SimpleNamespace(get_reactor=lambda: SimpleNamespace(mutex=lambda: None))
        return gcode_mod.GCodeDispatch(printer)._parse(line)[1]

    def test_an_empty_value_does_not_swallow_the_next_parameter(self):
        params = self.parse('MMU_SLICER_TOOL_MAP PURGE_VOLUMES= NUM_SLICER_TOOLS=4')
        self.assertEqual(params, {'PURGE_VOLUMES': '', 'NUM_SLICER_TOOLS': '4'})

    def test_a_trailing_comment_is_not_parsed(self):
        params = self.parse('MMU_CHANGE_TOOL TOOL=1 NEXT_POS="1,2" ; T1 X=9')
        self.assertEqual(params, {'TOOL': '1', 'NEXT_POS': '1,2'})
        self.assertEqual(self.parse('G1 X10 E1 ; Y20')['X'], '10')
        self.assertNotIn('Y', self.parse('G1 X10 E1 ; Y20'))


class TestFakeKlipperGcode(unittest.TestCase):

    def setUp(self):
        self.hh = session('boxturtle')
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.toolhead = self.hh.printer.lookup_object('toolhead')

    def e(self):
        return self.toolhead.get_position()[3]

    def extruded(self, script):
        before = self.e()
        self.hh.run_gcode(script)
        return round(self.e() - before, 6)

    def test_relative_and_absolute_extrusion(self):
        self.assertEqual(self.extruded('M83\nG1 E10 F300'), 10.)
        self.assertEqual(self.extruded('G1 E-2'), -2.)
        self.assertEqual(self.extruded('M82\nG92 E0\nG1 E5'), 5.)
        self.assertEqual(self.extruded('G1 E8'), 3.)

    def test_g91_makes_extrusion_relative_whatever_m82_says(self):
        self.assertEqual(self.extruded('M82\nG92 E0\nG91\nG1 E2\nG1 E2'), 4.)
        # And M83 keeps E relative while G90 makes XYZ absolute
        self.extruded('G90\nM83\nG1 X10 Y10 E1\nG1 X10 Y10 E1')
        self.assertEqual(self.toolhead.get_position()[:2], [10., 10.])
        self.assertEqual(self.extruded('G1 E1'), 1.)

    def test_extruder_heater_commands(self):
        heater = self.hh.printer.lookup_object('extruder').get_heater()
        self.hh.run_gcode('M104 S230')
        self.assertEqual(heater.get_temp()[1], 230.)
        self.hh.run_gcode('M109 S215')
        self.assertEqual(heater.get_temp(), (215., 215.))

    def test_speed_override_survives_hh_saving_and_restoring_it(self):
        gcode_move = self.hh.printer.lookup_object('gcode_move')
        self.assertEqual(gcode_move.get_status()['speed_factor'], 1.)
        self.hh.run_gcode('M220 S50\nG1 X10 F6000')
        self.assertEqual(gcode_move.get_status()['speed_factor'], .5)
        self.assertEqual(gcode_move.speed, 50.)


class TestMoldingTheBuiltinJob(unittest.TestCase):

    LINES = ['MMU_START_SETUP INITIAL_TOOL=2 TOOL_MATERIALS="!materials!"', 'T1', 'T2',
             'MMU_CHANGE_TOOL TOOL=3 NEXT_POS="1,2" ; T3', '; T2 in a comment', 'T0']

    def test_tools_fold_onto_the_gates_that_exist(self):
        for gates, tools in ((1, ['0', '0', '0', '0', '0']), (2, ['0', '1', '0', '1', '0']),
                             (4, ['2', '1', '2', '3', '0']), (13, ['2', '1', '2', '3', '0'])):
            molded = print_job.mold(self.LINES, gates)
            self.assertEqual(molded[0], 'MMU_START_SETUP INITIAL_TOOL=%s TOOL_MATERIALS='
                                        '"!materials!"' % tools[0])
            self.assertEqual([molded[1], molded[2], molded[3], molded[5]],
                             ['T' + tools[1], 'T' + tools[2],
                              'MMU_CHANGE_TOOL TOOL=%s NEXT_POS="1,2" ; T3' % tools[3],
                              'T' + tools[4]])
            self.assertEqual(molded[4], '; T2 in a comment')

    def test_metadata_follows_the_gate_map_and_the_tool_count(self):
        gate_maps = SimpleNamespace(ttg_map=[1, 0], gate_color=['ff0000', ''],
                                    gate_temperature=[200, 0], gate_material=['PLA', ''],
                                    gate_filament_name=['Red', ''])
        colors, temps, materials, names = print_job.gate_map_metadata(gate_maps, 3, 215)
        self.assertEqual(colors, ['000000', 'ff0000', '000000'])
        self.assertEqual(temps, ['215', '200', '215'])
        self.assertEqual(materials, ['PLA', 'PLA', 'PLA'])
        self.assertEqual(names, ['', 'Red', ''])


class TestGeneratingTheTestJob(unittest.TestCase):

    def test_options_default_and_are_checked(self):
        self.assertEqual(print_job.test_job_options([], seed=7),
                         dict(print_job.TEST_JOB_OPTIONS, seed=7))
        options = print_job.test_job_options(['end=CLOG', 'TOOLCHANGES=5', 'Length=120'])
        self.assertEqual((options['end'], options['toolchanges'], options['length']),
                         ('clog', 5, 120.))
        for bad in ('END=jam', 'TOOLCHANGES=-1', 'LENGTH=1', 'WANDER=80', 'SEED=x', 'clog'):
            with self.assertRaises(ValueError):
                print_job.test_job_options([bad])

    def job(self, gates=4, **options):
        return print_job.generate(gates, **dict(print_job.TEST_JOB_OPTIONS, **options))

    def test_toolchanges_go_through_the_gates_in_turn(self):
        lines = self.job(gates=3, toolchanges=4)
        self.assertEqual([line for line in lines if line.startswith('T')],
                         ['T1', 'T2', 'T0', 'T1'])
        extruded = sum(float(line.split('E')[1].split()[0]) for line in lines
                       if line.startswith('G1 X') and ' E' in line and 'prime' not in line)
        self.assertAlmostEqual(extruded, 5 * 300. + 4.5)

    def test_the_feed_wanders_within_its_bound_and_repeats_with_the_seed(self):
        gears = [float(line.split('=')[1]) for line in self.job(seed=1, wander=3.)
                 if line.startswith('/feed GEAR=')]
        self.assertEqual(len(gears), 3 * 12)
        self.assertGreater(len(set(gears)), 10)
        self.assertTrue(all(0.97 <= gear <= 1.03 for gear in gears), gears)
        self.assertEqual(self.job(seed=1), self.job(seed=1))
        self.assertNotEqual(self.job(seed=1), self.job(seed=2))
        self.assertFalse([line for line in self.job(wander=0.) if line.startswith('/feed GEAR')])

    def test_a_fault_ending_stops_one_end_feeding(self):
        for end, fault in (('tangle', '/feed GEAR=0'), ('clog', '/feed EXTRUDER=0')):
            lines = self.job(end=end)
            self.assertIn(fault, lines)
            self.assertGreater(lines.index(fault), lines.index('M118 Layer 3 done'))
            self.assertEqual(lines.count(fault), 1)
            self.assertIn('/feed off', lines[lines.index(fault):])


class TestPrintJob(unittest.TestCase):

    def console(self, profile='boxturtle'):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', profile, '--plain', '--no-sim-time', '--no-log', '--no-serve']))
        self.addCleanup(console.close)
        console.boot()
        return console

    def meta(self, console, line):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            console.meta(line)
        return out.getvalue()

    def test_the_builtin_job_prints_end_to_end(self):
        console = self.console()
        hh = console.hh
        started = hh.reactor.monotonic()
        out = self.meta(console, '/print job')
        self.assertEqual(hh.errors, [], out[-3000:])
        self.assertEqual(console.failures, 0, out[-3000:])
        self.assertIsNone(console.job)
        self.assertEqual(hh.mmu.psm.print_state, 'complete')
        self.assertEqual(hh.printer.lookup_object('print_stats').state, 'complete')
        self.assertEqual(hh.mmu.num_toolchanges, 4)         # the initial load, then T1 T2 T0
        self.assertIn('Checking gate 2...', out)            # the gate check really ran
        self.assertIn('Print job print_job.gcode complete', out)
        self.assertGreater(hh.reactor.monotonic() - started, 30.)
        self.assertEqual(hh.printer.harness_macro_effects.get('T1'), console._run_macro_body)

    def test_builtin_job_with_console_support_keeps_print_extrusion_out_of_trace(self):
        from test.hh.console_support import ConsoleSupport
        console = self.console()
        support = ConsoleSupport(console.hh)
        self.addCleanup(support.close)
        gcode = console.hh.gcode
        original = gcode.register_command('G1', None)
        gcode.register_command('G1', original)
        out = self.meta(console, '/print job')
        self.assertEqual(console.hh.errors, [], out[-3000:])
        self.assertEqual(console.hh.mmu.psm.print_state, 'complete')
        self.assertEqual(console.hh.mmu.num_toolchanges, 4)
        current = gcode.register_command('G1', None)
        gcode.register_command('G1', current)
        self.assertIs(current, original)
        events = support.read_telemetry()['records']
        self.assertTrue(any(e['event'] == 'movement_start' for e in events))
        # Only MMU-owned purge/retraction commands are captured, not the job's
        # coordinated XYZ/E printing moves.
        g1_moves = [e for e in events if e.get('source') == 'mmu_gcode']
        self.assertTrue(g1_moves)
        self.assertTrue(all(e['context'] and e['label'].startswith('G1 E') for e in g1_moves))

    def job_file(self, text):
        fd, path = tempfile.mkstemp(suffix='.gcode')
        with os.fdopen(fd, 'w') as fh:
            fh.write(text)
        self.addCleanup(os.unlink, path)
        return path

    def test_a_failing_command_errors_the_print(self):
        console = self.console()
        out = self.meta(console, '/print job %s' % self.job_file(
            'G90\nG1 X10 F600\nG1 X15 F0\nG1 X20 F600\n'))
        self.assertIn('failed at line 3', out)
        self.assertIsNone(console.job)
        self.assertEqual(console.hh.printer.lookup_object('print_stats').state, 'error')
        self.assertEqual(console.hh.printer.lookup_object('toolhead').get_position()[0], 10.)

    def test_cancel_print_in_the_job_stops_it(self):
        console = self.console()
        out = self.meta(console, '/print job %s' % self.job_file(
            'G90\nG1 X10 F600\nCANCEL_PRINT\nG1 X30 F600\n'))
        self.assertIn('cancelled at line 3', out)
        self.assertIsNone(console.job)
        self.assertEqual(console.hh.printer.lookup_object('print_stats').state, 'cancelled')
        self.assertEqual(console.hh.mmu.psm.print_state, 'cancelled')
        self.assertEqual(console.hh.printer.lookup_object('toolhead').get_position()[0], 10.)

    def test_a_job_needing_more_tools_than_the_mmu_has_fails_in_happy_hare(self):
        path = self.job_file(
            '; generated by PrusaSlicer 2.8.1\n'
            'MMU_START_SETUP INITIAL_TOOL=0 REFERENCED_TOOLS=!referenced_tools! '
            'TOOL_COLORS=!colors! TOOL_TEMPS=!temperatures! '
            'TOOL_MATERIALS=!materials! FILAMENT_NAMES=!filament_names! '
            'PURGE_VOLUMES=!purge_volumes! TOTAL_TOOLCHANGES=!total_toolchanges!\n'
            'MMU_START_CHECK\nMMU_START_LOAD_INITIAL_TOOL\n'
            'T4\nG1 X10 Y10 E1\nMMU_END\n')
        console = self.console()
        out = self.meta(console, '/print job %s' % path)
        self.assertIn('your MMU only has 4 gates', out)
        self.assertIsNone(console.job)
        self.assertEqual(console.hh.printer.lookup_object('print_stats').state, 'error')

    def test_an_unprocessed_job_using_a_tool_the_mmu_lacks_fails(self):
        console = self.console()
        out = self.meta(console, '/print job %s' % self.job_file(
            'G90\nG1 X10 F600\nT4\nG1 X20 F600\n'))
        self.assertIn('T4: no such tool, this MMU has 4 gates', out)
        self.assertIn('failed at line 3', out)
        self.assertEqual(console.hh.printer.lookup_object('print_stats').state, 'error')
        self.assertEqual(console.hh.printer.lookup_object('toolhead').get_position()[0], 10.)

    def test_the_test_job_prints_end_to_end_while_the_feed_wanders(self):
        console = self.console()
        hh = console.hh
        out = self.meta(console, '/print job test TOOLCHANGES=1 LENGTH=150 SEED=3')
        self.assertEqual(hh.errors, [], out[-3000:])
        self.assertEqual(console.failures, 0, out[-3000:])
        self.assertIn('Print job test_job.gcode complete', out)
        self.assertEqual(hh.mmu.psm.print_state, 'complete')
        self.assertEqual(hh.mmu.num_toolchanges, 2)         # the initial load, then T1
        self.assertEqual(console.fil.feed, {})

    def test_the_sync_controller_is_reset_once_a_load_and_never_with_nothing_loaded(self):
        # FlowGuard turning on was a second reset a second after each load's, and one before the
        # first load and after the last unload, where no gear is synced
        from extras.mmu.telemetry.capture import TelemetryCapture
        console = self.console()
        capture = TelemetryCapture(console.hh.mmu, limit=1000000)
        self.addCleanup(capture.close)
        out = self.meta(console, '/print job test TOOLCHANGES=3 LENGTH=50 SEED=3')
        self.assertIn('Print job test_job.gcode complete', out)
        self.assertEqual(console.hh.mmu.num_toolchanges, 4)  # the initial load, then three changes
        marks = [(r['event'], r.get('hard')) for r in capture.records
                 if r['event'] in ('toolchange', 'sync_feedback_reset')]
        changes = [i for i, (event, _) in enumerate(marks) if event == 'toolchange']
        resets = [i for i, (event, _) in enumerate(marks) if event == 'sync_feedback_reset']
        self.assertEqual(len(changes), 5, marks)             # four loads and the unload that ends the job
        self.assertEqual([marks[i][1] for i in resets], [True] * 4, marks)
        self.assertEqual([len([r for r in resets if a < r < b]) for a, b in zip(changes, changes[1:])],
                         [1, 1, 1, 1], marks)
        self.assertFalse([r for r in resets if r < changes[0] or r > changes[-1]], marks)

    def test_a_stretch_of_printing_is_shown_for_real_time_where_somebody_is_watching(self):
        # A job's printing passed in an instant, so a front end never saw FlowGuard watching
        console = self.console()
        moves = ['G1 X%d E1 F1800' % i for i in range(30)]
        lines = ['M83', 'G1 E-0.8 F2100', 'T1', 'G1 E0.8'] + moves[:10] + ['/feed GEAR=1.02', '; note'] + moves[10:]
        wall = console._job_print_wall(lines + ['MMU_END', 'G1 E-2', 'G1 Z10'])
        # The 30 moves and the G1 E0.8 before them are one stretch; the retracts either side are not
        self.assertEqual(sorted(wall), [3] + list(range(4, 14)) + list(range(16, 36)))
        self.assertAlmostEqual(sum(wall.values()), console.JOB_PRINT_WALL)

        slept = []
        with patch.object(console_mod.time, 'sleep', slept.append):
            self.meta(console, '/print job test TOOLCHANGES=1 LENGTH=150 SEED=3')
        self.assertEqual(sum(slept), 0)                    # nobody watching: nothing is waited for
        console.hh.printer.harness_pace_wall = 1.
        with patch.object(console_mod.time, 'sleep', slept.append):
            out = self.meta(console, '/print job test TOOLCHANGES=1 LENGTH=150 SEED=3')
        self.assertIn('Print job test_job.gcode complete', out)
        self.assertAlmostEqual(sum(slept), 2 * console.JOB_PRINT_WALL, delta=0.2)   # two loads' printing

    def test_the_test_job_ends_in_a_fault_that_flowguard_pauses(self):
        for end, reason in (('tangle', 'Tension stuck'), ('clog', 'Compression stuck')):
            console = self.console()
            out = self.meta(console, '/print job test END=%s TOOLCHANGES=1 LENGTH=50' % end)
            self.assertIn('FlowGuard detected a %s' % end, out[-6000:])
            self.assertIn(reason, out[-6000:])
            self.assertIsNotNone(console.job, out[-3000:])
            self.assertTrue(console.hh.mmu.is_paused())
            self.assertIn('/feed off ends it', out)
            self.assertEqual(list(console.fil.feed), [1])
            self.meta(console, '/print cancel')
            self.assertIsNone(console.job)
            self.assertEqual(console.fil.feed, {})

    def test_the_test_job_resumes_once_the_fault_is_cleared(self):
        console = self.console()
        self.meta(console, '/print job test END=tangle TOOLCHANGES=0 LENGTH=50')
        self.meta(console, '/feed off')
        with contextlib.redirect_stdout(io.StringIO()):
            console.run_command('MMU_UNLOCK')
            console.run_command('RESUME')
        out = self.meta(console, '/print resume')
        self.assertEqual(console.failures, 0, out[-3000:])
        self.assertIn('Print job test_job.gcode complete', out)
        self.assertEqual(console.hh.mmu.psm.print_state, 'complete')

    def test_an_encoder_notices_a_fault_once_it_is_watching_for_one(self):
        console = self.console('tradrack_encoder')
        out = self.meta(console, '/print job test END=tangle TOOLCHANGES=0 LENGTH=50')
        self.assertIn('Print job test_job.gcode complete', out)
        self.assertIn('The tangle went unnoticed', out)
        with contextlib.redirect_stdout(io.StringIO()):
            console.run_command('MMU_TEST_CONFIG FLOWGUARD_ENCODER_MODE=2 QUIET=1')
        for end in ('tangle', 'clog'):
            out = self.meta(console, '/print job test END=%s TOOLCHANGES=0 LENGTH=50' % end)
            self.assertIn('A clog/tangle has been detected', out[-6000:])
            self.assertIsNotNone(console.job, out[-3000:])
            self.meta(console, '/print cancel')

    def test_a_fault_needs_a_buffer_or_an_encoder_to_notice_it(self):
        console = self.console('tradrack')
        out = self.meta(console, '/print job test END=clog')
        self.assertIn('gate 2 has neither a sync-feedback buffer nor an encoder', out)
        self.assertIsNone(console.job)
        self.assertNotEqual(console.hh.printer.lookup_object('print_stats').state, 'printing')

    def test_a_bad_test_job_option_says_what_is_wrong(self):
        console = self.console()
        for option, message in (('END=jam', 'END is one of ok, clog, tangle'),
                                ('LENGTH=long', 'LENGTH=long is not a number'),
                                ('GATES=2', "unknown option 'GATES=2'")):
            out = self.meta(console, '/print job test %s' % option)
            self.assertIn(message, out)
            self.assertIsNone(console.job)

    START = ('MMU_START_SETUP INITIAL_TOOL=0\nMMU_START_CHECK\nM109 S215\n'
             'MMU_START_LOAD_INITIAL_TOOL\nM83\n')

    def buffer_travel(self, step):
        """How far the buffer is after 20mm printed, and how much the stepped gear over-feeds."""
        console = self.console()
        geometry = next(iter(console.fil.buffers.values()))
        over, set_feed = [], console.fil.set_feed

        def noted(gate, *args, **kwargs):
            calibrated, in_force = console.fil._gear_rd(gate)
            over.append(calibrated / in_force)
            return set_feed(gate, *args, **kwargs)
        console.fil.set_feed = noted
        out = self.meta(console, '/print job %s' % self.job_file(
            self.START + step + 'G1 E20 F300\n'))
        self.assertIn('complete', out[-3000:])
        self.assertEqual(console.fil.feed, {})
        return geometry['travel'][0], (over or [1.])[0]

    def test_a_feed_step_puts_the_difference_into_the_buffer(self):
        # The difference is of what the gear really feeds: its share of the move, at the rotation
        # distance sync feedback has stepped it to, against the calibrated one
        even, _ = self.buffer_travel('')
        for step, gear, extruder in (('/feed GEAR=1\n', 1., 1.), ('/feed GEAR=0.9\n', 0.9, 1.),
                                     ('/feed EXTRUDER=1.05\n', 1., 1.05)):
            travel, over = self.buffer_travel(step)
            self.assertNotAlmostEqual(over, 1., places=2) # the two-level buffer has stepped it
            self.assertAlmostEqual(travel - even, 20. * (gear * over - extruder), places=3, msg=step)

    def test_a_feed_is_true_at_the_calibrated_rotation_distance_not_the_one_in_force(self):
        # Sync feedback has usually stepped the rotation distance away from the calibrated one
        # by the time a job sets a feed (a two-level buffer always has): taking that as true
        # left a buffer in tension for good, and FlowGuard tripped on a healthy print
        console = self.console()
        gate = console.hh.mmu.gate_selected
        calibrated, _ = console.fil._gear_rd(gate)
        stepper = console.hh.mmu.mmu_unit(gate).drive_obj(gate).mmu_gear_stepper.stepper
        stepper.set_rotation_distance(calibrated * 0.92)
        feed = console.fil.set_feed(gate, gear=1.)
        self.assertAlmostEqual(feed.true_rd, calibrated)
        # So the gear, stepped to feed 8% more, does: the share left in the buffer is not zero
        self.assertAlmostEqual(console.fil._feed_error(gate)[0], 1. / 0.92 - 1., places=4)
        console.fil.clear_feed()

    def test_a_sensor_step_in_a_job_is_let_go_when_the_job_ends(self):
        console = self.console()
        out = self.meta(console, '/print job %s' % self.job_file(
            'G90\n/sensor mmu_shared_exit on\nG1 X10 F600\n'))
        self.assertIn('complete', out)
        self.assertEqual(console.fil.forced, {})

    def test_a_job_with_a_bad_simulator_step_does_not_start(self):
        console = self.console()
        for step, message in (('/sensor nosuch on', "no sensor 'nosuch'"),
                              ('/feed GEAR=fast', 'GEAR=fast: use [GATE]'),
                              ('/reset', 'the simulator steps in a job are')):
            out = self.meta(console, '/print job %s' % self.job_file('G90\n%s\n' % step))
            self.assertIn('line 2: ', out)
            self.assertIn(message, out)
            self.assertIsNone(console.job)

    def test_a_job_the_mmu_pauses_is_held_until_cancelled(self):
        console = self.console()
        out = self.meta(console, '/print job %s' % self.job_file(
            'MMU_GATE_MAP GATE=1 AVAILABLE=0\nMMU_CHANGE_TOOL TOOL=1\nG1 X20 F600\n'))
        self.assertIn('Gate 1 is empty', out)
        self.assertIsNotNone(console.job, out[-3000:])
        self.assertEqual(console.hh.printer.lookup_object('print_stats').state, 'paused')
        self.meta(console, '/print cancel')
        self.assertIsNone(console.job)
        self.assertEqual(console.hh.printer.lookup_object('print_stats').state, 'cancelled')


if __name__ == '__main__':
    unittest.main()
