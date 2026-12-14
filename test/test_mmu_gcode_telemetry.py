# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: MMU-owned extrusion commands, independent of physical queue completion.
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
import math
import unittest
from unittest import mock
import greenlet
from test.hh import session
from test.hh.console_support import ConsoleSupport


class TestGcodeTelemetry(unittest.TestCase):
    def setUp(self):
        self.hh = session('boxturtle')
        self.hh.boot(calibrate=True, selected_gate=0)
        self.hh.heat_extruder(220)
        self.records = []
        self.unsubscribe = self.hh.mmu.movement_telemetry.subscribe(self.records.append)
        self.scope = self.hh.mmu.gcode_telemetry.scope

    def tearDown(self):
        self.unsubscribe()
        self.hh.close()

    def run_gcode(self, text):
        self.hh.gcode.run_script_from_command(text)

    def outcomes(self):
        return [r for r in self.records if r['event'] == 'movement_outcome']

    def handler(self):
        original = self.hh.gcode.register_command('G1', None)
        self.hh.gcode.register_command('G1', original)
        return original

    def test_real_g1_extrusion_updates_physical_step_count(self):
        # _do_form_tip must measure actual G1 travel when calculating fragments.
        stepper = self.hh.printer.lookup_object('toolhead').get_extruder().extruder_stepper.stepper
        before = stepper.get_mcu_position()
        self.run_gcode('M83\nG1 E-29.5 F1500')
        measured = (before-stepper.get_mcu_position())*stepper.get_step_dist()
        self.assertAlmostEqual(measured, 29.5, places=2)

    def test_restore_keeps_extrusion_and_preserves_absolute_e_origin(self):
        stepper = self.hh.printer.lookup_object('toolhead').get_extruder().extruder_stepper.stepper
        before = stepper.get_mcu_position()
        self.run_gcode('G90\nM82\nG92 E0\nG1 E10 F300\nSAVE_GCODE_STATE NAME=a\nM83\nG1 E-4\nRESTORE_GCODE_STATE NAME=a\nG1 E12')
        measured = (stepper.get_mcu_position()-before)*stepper.get_step_dist()
        self.assertAlmostEqual(measured, 8, places=2)
        self.assertEqual(self.hh.errors, [])

    def test_coordinate_resets_and_restore_do_not_create_physical_extrusion(self):
        stepper = self.hh.printer.lookup_object('toolhead').get_extruder().extruder_stepper.stepper
        self.run_gcode('M83\nG1 E3 F300')
        before = stepper.get_mcu_position()
        self.run_gcode('G92 E200\nSAVE_GCODE_STATE NAME=a\nG92 E0\nRESTORE_GCODE_STATE NAME=a MOVE=1')
        self.assertEqual(stepper.get_mcu_position(), before)

    def test_manual_and_synced_moves_update_each_motor_once(self):
        drive = self.hh.mmu.drive()
        gear = drive.mmu_gear_stepper.get_steppers()[0]
        extruder = drive.mmu_extruder_stepper.get_steppers()[0]
        for motor, expected in [('gear', (4,0)), ('extruder', (0,4)), ('gear+extruder', (4,4))]:
            with self.subTest(motor=motor):
                before = [s.get_mcu_position() for s in (gear,extruder)]
                self.hh.mmu.move_filament('Accounting audit',4,motor=motor)
                for stepper, start, distance in zip((gear,extruder),before,expected):
                    self.assertAlmostEqual((stepper.get_mcu_position()-start)*stepper.get_step_dist(),distance,places=2)

    def test_synced_g1_updates_both_motors_with_one_source_outcome(self):
        from extras.mmu.mmu_constants import DRIVE_GEAR_SYNCED_TO_EXTRUDER
        drive = self.hh.mmu.drive()
        drive.sync_mode(DRIVE_GEAR_SYNCED_TO_EXTRUDER)
        motors = [drive.mmu_gear_stepper.get_steppers()[0],drive.mmu_extruder_stepper.get_steppers()[0]]
        before = [s.get_mcu_position() for s in motors]
        support = ConsoleSupport(self.hh)
        self.addCleanup(support.close)
        with self.scope('MMU_TEST'):
            self.run_gcode('M83\nG1 E3 F300')
        for stepper, start in zip(motors,before):
            self.assertAlmostEqual((stepper.get_mcu_position()-start)*stepper.get_step_dist(),3,places=2)
        records = support.read_telemetry()['records']
        self.assertEqual([e['actual_mm'] for e in records if e['event']=='movement_outcome'], [3])

    def test_permanent_handler_excludes_print_moves(self):
        self.hh.mmu.psm.print_state = "printing"
        original = self.handler()
        self.run_gcode('M83\nG1 E1 F300')
        with self.scope('MMU_TEST'):
            with self.scope('NESTED_MACRO'):
                self.run_gcode('G1 E2 F300\nG1 E-1')
            self.assertIs(self.handler(), original)
        self.assertIs(self.handler(), original)
        self.run_gcode('G1 E1')
        self.assertEqual([r['actual_mm'] for r in self.outcomes()], [2, -1])

    def test_registered_mmu_command_owns_nested_gcode(self):
        from extras.mmu.commands.mmu_base_command import BaseCommand
        BaseCommand(self.hh.mmu).register('MMU_CAPTURE_TEST',
            lambda gcmd: self.run_gcode('M83\nG1 E2 F300'),
            'Test extrusion', '', log=False)
        self.run_gcode('MMU_CAPTURE_TEST')
        self.assertEqual([r['actual_mm'] for r in self.outcomes()], [2])

    def test_registered_command_scope_cleans_up_on_help_unit_dispatch_and_error(self):
        from extras.mmu.commands.mmu_base_command import BaseCommand
        owners = self.hh.mmu.gcode_telemetry.owners
        calls = []
        def handler(gcmd, unit):
            calls.append(owners[greenlet.getcurrent()][-1][0])
            if gcmd.get_int('FAIL', 0):
                raise gcmd.error('Expected test error')
            return True
        BaseCommand(self.hh.mmu).register('MMU_SCOPE_TEST', handler,
            'Test scope', '', per_unit=True, log=False)
        self.run_gcode('MMU_SCOPE_TEST HELP=1')
        self.assertEqual(calls, [])
        self.assertEqual(owners, {})
        self.run_gcode('MMU_SCOPE_TEST UNIT=ALL')
        self.assertEqual(calls, ['MMU_SCOPE_TEST'])
        self.assertEqual(owners, {})
        with self.assertRaisesRegex(Exception, 'Expected test error'):
            self.run_gcode('MMU_SCOPE_TEST UNIT=0 FAIL=1')
        self.assertEqual(owners, {})

    def test_coordinate_resets_and_flow_override(self):
        with self.scope('MMU_TEST'):
            self.run_gcode('G90\nM82\nG92 E100\nG1 E102 F300\nM83\nG1 E-1\nM221 S200\nG1 E3')
        self.assertEqual([r['actual_mm'] for r in self.outcomes()], [2, -1, 6])

    def test_relative_extrusion_is_read_under_the_name_kalico_and_older_klipper_use(self):
        move = self.hh.printer.lookup_object('gcode_move')
        telemetry = self.hh.mmu.gcode_telemetry
        original = telemetry.original
        def older(gcmd):
            # The fake's own handler reads the current name
            move.allow_absolute_extrude = move.__dict__.pop('absolute_extrude')
            try:
                return original(gcmd)
            finally:
                move.absolute_extrude = move.__dict__.pop('allow_absolute_extrude')
        self.run_gcode('G90\nM83\nG1 E4 F300')
        self.records.clear()
        move.absolute_extrude = move.__dict__.pop('allow_absolute_extrude')
        with mock.patch.object(telemetry, 'original', older):
            self.run_gcode('G1 E10')
        move.allow_absolute_extrude = move.__dict__.pop('absolute_extrude')
        self.assertEqual([r['requested_mm'] for r in self.records if r['event'] == 'movement_start'], [10])

    def test_a_failure_while_observing_leaves_the_move_to_klipper(self):
        stepper = self.hh.printer.lookup_object('toolhead').get_extruder().extruder_stepper.stepper
        before = stepper.get_mcu_position()
        # Something the observation reads is not what it expects
        self.hh.printer.lookup_object('gcode_move').axis_map = None
        self.run_gcode('M83\nG1 E5 F300')
        self.assertAlmostEqual((stepper.get_mcu_position()-before)*stepper.get_step_dist(), 5, places=2)
        self.assertEqual(self.outcomes(), [])

    def test_unowned_greenlet_and_non_extrusion_commands_are_excluded(self):
        self.hh.mmu.psm.print_state = "printing"
        self.run_gcode('M83')
        with self.scope('MMU_TEST'):
            greenlet.greenlet(lambda: self.run_gcode('G1 E1 F300')).switch()
            self.run_gcode('G0 E1\nG1 X1\nG1 E0')
        self.assertEqual(self.outcomes(), [])

    def test_later_extension_handler_is_called_and_preserved(self):
        original = self.hh.gcode.register_command('G1', None)
        calls = []
        def extension(gcmd):
            calls.append(gcmd.get_commandline())
            return original(gcmd)
        self.hh.gcode.register_command('G1', extension)
        with self.scope('MMU_TEST'):
            self.run_gcode('M83\nG1 E1 F300')
        self.assertIs(self.handler(), extension)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(self.outcomes()), 1)

    def test_install_preserves_an_existing_extension(self):
        from extras.mmu.telemetry.gcode import GcodeExtrusionTelemetry
        previous = self.hh.gcode.register_command('G1', None)
        calls = []
        def extension(gcmd):
            calls.append(gcmd.get_commandline())
            return previous(gcmd)
        self.hh.gcode.register_command('G1', extension)
        wrapper = GcodeExtrusionTelemetry(self.hh.mmu)
        wrapper.install()
        self.assertIs(wrapper.original, extension)
        self.run_gcode('M83\nG1 E1 F300')
        with wrapper.scope('MMU_TEST'):
            self.run_gcode('G1 E2')
        self.assertEqual(len(calls), 2)
        self.assertEqual([r['actual_mm'] for r in self.outcomes()], [1, 2])

    def test_extension_installed_during_scope_remains_safe_after_scope(self):
        calls = []
        with self.scope('MMU_TEST'):
            original = self.hh.gcode.register_command('G1', None)
            def extension(gcmd):
                calls.append(gcmd.get_commandline())
                return original(gcmd)
            self.hh.gcode.register_command('G1', extension)
            self.run_gcode('M83\nG1 E2 F300')
        self.run_gcode('G1 E1')
        with self.scope('NEXT_MMU_TEST'):
            self.run_gcode('G1 E3')
        self.assertIs(self.handler(), extension)
        self.assertEqual(len(calls), 3)
        self.assertEqual([r['actual_mm'] for r in self.outcomes()], [2, 1, 3])

    def test_scopes_and_repeated_ready_do_not_modify_command_registration(self):
        wrapper = self.hh.mmu.gcode_telemetry
        with mock.patch.object(self.hh.gcode, 'register_command', side_effect=AssertionError('handler mutation')):
            wrapper.install()
            with self.scope('MMU_TEST'):
                with self.scope('NESTED'):
                    self.run_gcode('M83\nG1 E1 F300')
        self.assertEqual(len(self.outcomes()), 1)

    def test_printing_path_does_not_query_greenlet_or_coordinates(self):
        self.hh.mmu.psm.print_state = "printing"
        with mock.patch.object(greenlet, 'getcurrent', side_effect=AssertionError('idle ownership lookup')):
            self.run_gcode('M83\nG1 E1 F300')
        self.assertEqual(self.outcomes(), [])

    def test_existing_movement_operation_prevents_duplicate_g1_events(self):
        telemetry = self.hh.mmu.movement_telemetry
        with self.scope('MMU_TEST'):
            with telemetry.operation():
                self.run_gcode('M83\nG1 E1 F300')
        self.assertEqual(self.outcomes(), [])

    def test_unsynced_g1_moves_filament_only_when_gripped_by_extruder(self):
        from extras.mmu.mmu_constants import DRIVE_EXTRUDER_ONLY
        self.hh.mmu.drive().sync_mode(DRIVE_EXTRUDER_ONLY)
        model = self.hh.filament()
        self.hh.place_filament(0, 750)
        with self.scope('MMU_TEST'):
            self.run_gcode('M83\nG1 E2 F300')
        self.assertAlmostEqual(model.tip[0], 752)
        self.hh.place_filament(0, 100)
        with self.scope('MMU_TEST'):
            self.run_gcode('G1 E2')
        self.assertAlmostEqual(model.tip[0], 100)

    def test_error_cleans_scope_without_replacing_handler(self):
        original = self.handler()
        self.run_gcode('M83')
        with self.assertRaises(Exception):
            with self.scope('MMU_TEST'):
                self.run_gcode('G1 E1 F0')
        self.assertIs(self.handler(), original)
        self.assertEqual(self.outcomes()[0]['status'], 'error')
        self.assertEqual(self.hh.mmu.gcode_telemetry.owners, {})
        self.run_gcode('G1 E1 F300')
        self.assertEqual(len(self.outcomes()), 2)

    def test_feed_override_reports_multiplier_and_resolves_command_speed(self):
        with self.scope('MMU_TEST'):
            self.run_gcode('M220 S50\nM83\nG1 E2 F600')
        move = self.hh.printer.lookup_object('gcode_move')
        self.assertEqual(move.get_status()['speed_factor'], .5)
        self.assertEqual(move.get_status()['speed'], 600)
        self.assertEqual(self.outcomes()[0]['speed_mm_s'], 5)

    def test_no_listener_leaves_handler_untouched(self):
        self.unsubscribe()
        original = self.handler()
        with self.scope('MMU_TEST'):
            self.assertIs(self.handler(), original)
            self.assertEqual(self.hh.mmu.gcode_telemetry.owners, {})
            self.run_gcode('M83\nG1 E1 F300')
        self.assertEqual(self.outcomes(), [])

    def test_coordinated_move_uses_path_feed_rate(self):
        with self.scope('MMU_TEST'):
            self.run_gcode('G91\nM83\nG1 X3 Y4 E10 F300')
        outcome = self.outcomes()[0]
        self.assertEqual(outcome['actual_mm'], 10)
        self.assertEqual(outcome['estimated_duration_s'], 1)
        self.assertEqual(outcome['extrusion_speed_mm_s'], 10)

    def test_macro_scope_emits_one_source_pair_per_extrusion_command(self):
        support = ConsoleSupport(self.hh)
        try:
            self.hh.gcode.register_command('TEST_EXTRUSION_MACRO',
                lambda gcmd: self.run_gcode('M83\nG1 E2 F300\nG1 E-1'))
            self.hh.mmu.wrap_gcode_command('TEST_EXTRUSION_MACRO', exception=None)
            self.run_gcode('G1 E4')
            with self.scope('MMU_TEST'):
                self.run_gcode('G0 E1\nG1 X1')
            records = support.read_telemetry()['records']
            self.assertEqual([r['actual_mm'] for r in records if r['event']=='movement_outcome'], [2,-1,4])
            self.assertEqual(sum(r['event'] == 'movement_start' for r in records), 3)
            self.assertEqual(sum(r['event'] == 'movement_outcome' for r in records), 3)
        finally:
            support.close()


    def test_idle_and_paused_g1_are_captured_but_resumed_printing_is_not(self):
        self.run_gcode('M83')
        for state in ['ready', 'printing', 'paused', 'pause_locked', 'printing', 'complete']:
            self.hh.mmu.psm.print_state = state
            self.run_gcode('G1 E2 F300')
        self.assertEqual([r['actual_mm'] for r in self.outcomes()], [2, 2, 2, 2])
        starts = [r for r in self.records if r['event'] == 'movement_start']
        self.assertTrue(all(r['context'] == [] for r in starts))

    def moves(self):
        return [r for r in self.records if r['event'] == 'toolhead_move']

    def test_scoped_travel_is_recorded_as_a_toolhead_move(self):
        with self.scope('MMU_TEST'):
            self.run_gcode('G90\nG1 X10 Y20 Z5 F6000\nG0 X30\nG1 X30')
        moves = self.moves()
        self.assertEqual([m['command'] for m in moves], ['G1', 'G0'])
        self.assertEqual([m['to'] for m in moves], [[10, 20, 5], [30, 20, 5]])
        self.assertEqual(moves[1]['from'], [10, 20, 5])
        self.assertEqual(moves[0]['context'], ['MMU_TEST'])
        self.assertEqual(moves[0]['speed_mm_s'], 100)

    def test_a_toolhead_move_is_timed_from_rest_to_rest_at_the_toolhead_acceleration(self):
        toolhead = self.hh.printer.lookup_object('toolhead')
        with self.scope('MMU_TEST'), mock.patch.object(toolhead, 'max_accel', 1000.):
            self.run_gcode('G90\nG1 X20 F6000\nG1 X21')
        long, short = self.moves()
        self.assertEqual(long['acceleration_mm_s2'], 1000)
        self.assertAlmostEqual(long['estimated_duration_s'], 20/100+100/1000)
        self.assertAlmostEqual(short['estimated_duration_s'], 2*math.sqrt(1/1000))  # Never reaches its speed

    def test_a_move_in_z_is_held_to_the_z_limits(self):
        kinematics = self.hh.printer.lookup_object('toolhead').get_kinematics()
        with self.scope('MMU_TEST'), mock.patch.object(kinematics, 'max_z_velocity', 5., create=True), \
                mock.patch.object(kinematics, 'max_z_accel', 50., create=True):
            self.run_gcode('G90\nG1 Z2 F6000')
        move = self.moves()[0]
        self.assertEqual((move['speed_mm_s'], move['acceleration_mm_s2']), (5, 50))

    def test_a_move_that_also_extrudes_is_one_movement_carrying_its_toolhead_path(self):
        with self.scope('MMU_TEST'):
            self.run_gcode('G91\nM83\nG1 X3 Y4 E10 F300')
        self.assertEqual(self.moves(), [])
        path = self.outcomes()[0]['toolhead']
        self.assertEqual((path['from'], path['to'], path['speed_mm_s']), ([0, 0, 0], [3, 4, 0], 5))

    def test_toolhead_move_is_in_gcode_coordinates_with_their_origin(self):
        with self.scope('MMU_TEST'):
            self.run_gcode('G90\nG1 X10 Y10\nSET_GCODE_OFFSET Z=2\nG1 Z5')
        move = self.moves()[-1]
        self.assertEqual((move['to'], move['origin']), ([10, 10, 5], [0, 0, 2]))

    def test_print_travel_outside_a_command_is_passed_straight_through(self):
        self.hh.mmu.psm.print_state = "printing"
        printer = self.hh.printer
        with mock.patch.object(printer, 'lookup_object', wraps=printer.lookup_object) as lookup:
            self.run_gcode('G90\nG1 X10 Y20\nG0 X30')
        self.assertNotIn(mock.call('gcode_move'), lookup.call_args_list)
        self.assertEqual(self.moves(), [])

    def test_unscoped_non_extrusion_commands_are_not_captured(self):
        self.run_gcode('M83\nG0 E1\nG1 X1\nG1 E0')
        self.assertEqual(self.outcomes(), [])


if __name__ == '__main__':
    unittest.main()
