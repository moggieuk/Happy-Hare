# Happy Hare test harness - QIDI Box on a QIDI Plus4.
#
# The qidi_plus4 profile is the Plus4 toolhead preset at its defaults: the extruder-entry
# sensor is the analog hall-effect filament width sensor (MmuHallEndstop over two ADC pins)
# and the cutter blade sits before the extruder gears. The harness drives the hall sensor
# from the filament model by feeding both ADCs readings on either side of hall_min_diameter
# (see _SensorHandle in test/hh/bootstrap.py).
#
# The hall sensor sits where it was measured on a real Plus4 (24mm above the gears), not
# where the config says, so TestCutCheckOnTheMeasuredSensor can show what a wrong
# toolhead_entry_to_extruder does to the cut check.
#
#   ./venv/bin/python -m unittest test.test_mmu_qidi_plus4
#
# This file may be distributed under the terms of the GNU GPLv3 license.

from contextlib import ExitStack
import logging
import sys
import unittest
from unittest import mock

from test.hh import install, profiles, session

logging.getLogger().setLevel(logging.CRITICAL)

FILAMENT_POS_UNLOADED = 0
FILAMENT_POS_LOADED = 10
TIP_AT_GATE = -40.0


class TestCalibration(unittest.TestCase):

    def test_one_adc(self):
        profile = profiles.get('qidi_plus4').derive('one_adc', syms={
            'PIN_HALL_ADC2': '', 'PARAM_HALL_RAW_DIA1': 4000, 'PARAM_HALL_RAW_DIA2': 5000})
        hh = session(profile)
        self.addCleanup(hh.close)
        hh.boot()
        hall = hh.sensor('extruder')
        self.assertIsNone(hall.sensor.mcu_adc2)
        for present in (True, False):
            hall._feed_hall(present)
            self.assertEqual(hall.present, present)

    def test_equal_raw_points_rejected(self):
        install()
        from extras.mmu.unit.mmu_toolhead_wrapper import MmuHallEndstop
        config = mock.Mock(error=ValueError)
        with self.assertRaisesRegex(ValueError, 'hall_raw_dia1.*hall_raw_dia2'):
            MmuHallEndstop(config, 'extruder', 'PA2', 'PA3', 1.5, 14397, 2., 14397)


class Plus4Case(unittest.TestCase):

    profile = 'qidi_plus4'

    def setUp(self):
        self.hh = session(self.profile)
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.assertEqual(self.hh.errors, [])
        self.mmu = self.hh.mmu
        self.unit = self.mmu.mmu_unit(0)
        self.fil = self.hh.filament()
        self.hall = self.hh.sensor('extruder')
        self.moves = []
        move_filament = self.mmu.move_filament

        def record(trace, dist, *args, **kwargs):
            if trace:
                self.moves.append((trace, kwargs.get('endstop_name')))
            return move_filament(trace, dist, *args, **kwargs)

        self.mmu.move_filament = record
        self.hh.heat_extruder(220)
        self.hh.place_filament(0, position=TIP_AT_GATE)
        self.hh.run_gcode('MMU_PRELOAD GATE=0')
        self.hh.run_gcode('MMU_SELECT GATE=0')

    def hall_reading(self):
        """What the hall sensor itself reports - the status Mainsail/Fluidd show."""
        status = self.hall.sensor.get_status(self.hh.reactor.monotonic())
        return status['Diameter'], status['filament_detected']

    def load(self):
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.errors, [], 'load was not clean')
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)


class TestSharedHallSensor(unittest.TestCase):

    def test_two_units_share_one_hall_extruder_sensor(self):
        profile = profiles.Profile('qidi_plus4_shared_hall',
            syms={'TOOLHEAD_TYPE_QIDI_PLUS4': True}, units=[
                profiles.UnitProfile('unit0', {'MMU_TYPE_QIDI_BOX_1_0': True}),
                profiles.UnitProfile('unit1', {'MMU_TYPE_QIDI_BOX_1_0': True}, index=1),
            ])
        hh = session(profile)
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        self.assertEqual(hh.errors, [])
        from extras.mmu.unit.mmu_toolhead_wrapper import MmuHallEndstop

        first, second = hh.mmu.mmu_machine.units
        self.assertIsNot(first, second)
        wrapper = first.toolhead_wrapper
        self.assertIs(second.toolhead_wrapper, wrapper)
        self.assertEqual(wrapper.connected_units, [first, second])
        sensor = wrapper.sensors['extruder']
        self.assertIsInstance(sensor, MmuHallEndstop)
        for unit in (first, second):
            with self.subTest(unit=unit.name):
                self.assertIs(unit.toolhead_wrapper.sensors['extruder'], sensor)
                self.assertEqual(unit.p.extruder_homing_endstop, 'extruder')
                for gate in range(unit.first_gate, unit.first_gate + unit.num_gates):
                    self.assertIs(hh.mmu.sensor_manager.gate_sensors[gate]['extruder'], sensor)


class TestToolheadFallback(Plus4Case):
    profile = profiles.get('qidi_plus4').derive('plus4_optional_toolhead', syms={
        'MMU_HAS_SENSOR_TOOLHEAD': True, 'PIN_TOOLHEAD_SENSOR': 'PG13'})

    def test_forced_entry_home_counts_gap_once_in_bowden_travel(self):
        self.unit.p.extruder_force_homing = True
        with mock.patch.object(self.unit.calibrator, 'note_load_telemetry') as note:
            self.load()
        _, requested, travel, _ = note.call_args.args
        self.assertAlmostEqual(travel, requested, delta=0.5)

    def test_fragment_covering_toolhead_requires_entry_alignment(self):
        self.unit.extruder_wrapper.set_filament_cut_fragment(10., position=66.)
        load = self.mmu._load_extruder

        def covered(*args, **kwargs):
            self.hh.sensor('toolhead').set(True)
            return load(*args, **kwargs)

        with mock.patch.object(self.mmu, '_load_extruder', side_effect=covered), \
             mock.patch.object(self.mmu, 'move_filament', wraps=self.mmu.move_filament) as move:
            self.load()
        distances = {c.args[0]: c.args[1] for c in move.call_args_list if len(c.args) >= 2}
        self.assertEqual(distances['Loading filament to nozzle'], 72 - 10)
        self.assertEqual(distances['Aligning filament to extruder gear'], 22)

    def test_calibration_keeps_the_alignment_clearance(self):
        from extras.mmu.commands.mmu_calibration_commands import MmuCalibrateToolheadCommand
        tw = self.unit.toolhead_wrapper.p
        for mode in ('CLEAN', 'DIRTY'):
            with self.subTest(mode=mode), ExitStack() as stack:
                for name in ('_load_gate', '_load_bowden', '_home_to_extruder', '_unload_bowden', '_unload_gate'):
                    stack.enter_context(mock.patch.object(self.mmu, name, return_value=0.))
                probe = stack.enter_context(mock.patch.object(MmuCalibrateToolheadCommand, '_probe_toolhead',
                                                             return_value=(72., 62., 24.)))
                tw.toolhead_entry_to_extruder = 21.
                self.hh.run_gcode('MMU_CALIBRATE_TOOLHEAD %s=1 SAVE=1' % mode)
                probe.assert_called_once()
                self.assertEqual(self.hh.errors, [])
                self.assertEqual(tw.toolhead_entry_to_extruder, 22.)
                self.assertEqual(self.mmu._entry_sensor_position(tw), 96.)
                self.assertIn('toolhead_entry_to_extruder: 22.0', '\n'.join(self.hh.console))

    def test_active_toolhead_uses_its_own_datum(self):
        with mock.patch.object(self.mmu, 'move_filament', wraps=self.mmu.move_filament) as move:
            self.load()
        feeds = [c.args[1] for c in move.call_args_list if c.args[0] == 'Loading filament to nozzle']
        self.assertEqual(feeds, [62 - 2])

    def test_disabled_toolhead_falls_back_to_entry_alignment(self):
        self.hh.run_gcode('MMU_SENSORS SENSOR=toolhead ENABLE=0')
        with mock.patch.object(self.mmu, 'move_filament', wraps=self.mmu.move_filament) as move:
            self.load()
        distances = {c.args[0]: c.args[1] for c in move.call_args_list if len(c.args) >= 2}
        self.assertEqual(distances['Aligning filament to extruder gear'], 22)
        self.assertEqual(distances['Loading filament to nozzle'], 72)


class TestLoad(Plus4Case):

    def test_final_feed_covers_the_alignment_gap(self):
        with mock.patch.object(self.mmu, 'move_filament', wraps=self.mmu.move_filament) as move:
            self.load()
        distances = {call.args[0]: call.args[1] for call in move.call_args_list if len(call.args) >= 2}
        self.assertEqual(distances['Aligning filament to extruder gear'], 22)
        # 24 mm to the gears, 72 mm to the nozzle, less 2 mm of residual filament.
        self.assertEqual(distances['Loading filament to nozzle'], 24 + 72 - 2 - 22)

    def test_step_sequence_takes_up_the_gap(self):
        # The harness stubs the macro. Run its four step commands directly.
        self.hh.run_gcode('_MMU_STEP_LOAD_GATE')
        self.hh.run_gcode('_MMU_STEP_LOAD_BOWDEN')
        self.hh.run_gcode('_MMU_STEP_HOME_EXTRUDER')
        with mock.patch.object(self.mmu, 'move_filament', wraps=self.mmu.move_filament) as move:
            self.hh.run_gcode('_MMU_STEP_LOAD_TOOLHEAD')
        self.assertEqual(self.hh.errors, [])
        feeds = [c.args[1] for c in move.call_args_list if c.args[0] == 'Loading filament to nozzle']
        self.assertEqual(feeds, [72])

    def test_gear_move_closes_gap_before_load_step(self):
        self.hh.run_gcode('_MMU_STEP_LOAD_GATE')
        self.hh.run_gcode('_MMU_STEP_LOAD_BOWDEN')
        self.hh.run_gcode('_MMU_STEP_HOME_EXTRUDER')
        self.hh.run_gcode('_MMU_STEP_MOVE MOVE=2 MOTOR=gear')
        with mock.patch.object(self.mmu, 'move_filament', wraps=self.mmu.move_filament) as move:
            self.hh.run_gcode('_MMU_STEP_LOAD_TOOLHEAD')
        self.assertEqual(self.hh.errors, [])
        feeds = [c.args[1] for c in move.call_args_list if c.args[0] == 'Loading filament to nozzle']
        self.assertEqual(feeds, [70])

    def test_step_alignment_is_consumed_once_even_when_bypassed(self):
        with mock.patch.object(self.mmu, '_home_to_extruder'), mock.patch.object(self.mmu, '_load_extruder') as load:
            for endstop, only, expected in (('extruder', 0, True), ('extruder', 1, False), ('encoder', 0, False)):
                with self.subTest(endstop=endstop, extruder_only=only):
                    self.unit.p.extruder_homing_endstop = endstop
                    self.hh.run_gcode('_MMU_STEP_HOME_EXTRUDER')
                    self.hh.run_gcode('_MMU_STEP_LOAD_TOOLHEAD EXTRUDER_ONLY=%d' % only)
                    load.assert_called_with(only, aligned_entry=expected)
                    self.hh.run_gcode('_MMU_STEP_LOAD_TOOLHEAD')
                    load.assert_called_with(0, aligned_entry=False)

    def test_extruder_only_feed_starts_at_gears(self):
        with mock.patch.object(self.mmu, 'move_filament', wraps=self.mmu.move_filament) as move:
            self.mmu._load_extruder(extruder_only=True)
        feeds = [c.args[1] for c in move.call_args_list if c.args[0] == 'Loading filament to nozzle']
        self.assertEqual(feeds, [72 - 2])

    def test_collision_feed_starts_at_gears(self):
        # The Plus4 fixture has no encoder. Stub the collision result at the gears.
        self.unit.p.extruder_homing_endstop = 'encoder'
        with mock.patch.object(self.mmu, '_home_to_extruder', return_value=0.) as home, \
             mock.patch.object(self.mmu, 'move_filament', wraps=self.mmu.move_filament) as move:
            self.load()
        home.assert_called_once()
        feeds = [c.args[1] for c in move.call_args_list if c.args[0] == 'Loading filament to nozzle']
        self.assertEqual(feeds, [72 - 2])

    def test_explicit_ooze_tuning_still_applies_after_alignment(self):
        self.unit.toolhead_wrapper.p.toolhead_ooze_reduction = 1.
        with mock.patch.object(self.mmu, 'move_filament', wraps=self.mmu.move_filament) as move:
            self.load()
        feeds = [c.args[1] for c in move.call_args_list if c.args[0] == 'Loading filament to nozzle']
        self.assertEqual(feeds, [72 - 2 + 2 - 1])

    def test_scan_stays_over_entry(self):
        layout = profiles.get('qidi_plus4').filament_layout
        for name in ('mmu_pre_gate', 'mmu_entry'):
            self.assertLess(layout[name], layout['mmu_shared_exit'] - 480.)

    def test_load_homes_at_the_extruder_on_the_hall_sensor(self):
        self.assertFalse(self.hall.present)
        self.load()
        homing = [endstop for trace, endstop in self.moves if trace.startswith('Homing filament to extruder')]
        self.assertTrue(homing, self.moves)
        self.assertTrue(all(endstop.endswith('extruder') for endstop in homing), homing)
        diameter, detected = self.hall_reading()
        self.assertTrue(detected)
        self.assertGreater(diameter, self.hall.sensor.hall_min_diameter)

    def test_hall_sensor_reads_clear_before_loading(self):
        diameter, detected = self.hall_reading()
        self.assertFalse(detected)
        self.assertLess(diameter, self.hall.sensor.hall_min_diameter)


class TestUnload(Plus4Case):

    def setUp(self):
        super().setUp()
        self.load()
        self.moves.clear()

    def test_hall_margin_respects_tuning_and_gate_speed(self):
        self.unit.p.toolhead_unload_safety_margin = 10.
        self.assertEqual(self.mmu._entry_homing_margin(self.unit), 10.)
        self.unit.p.toolhead_unload_safety_margin = 0.
        normal = self.mmu._entry_homing_margin(self.unit)
        self.mmu.gate_speed_override[0] = 150
        self.assertGreater(self.mmu._entry_homing_margin(self.unit), normal)

    @mock.patch("extras.mmu.mmu_controller.MmuController.park_retracted_length", return_value=0.)
    def test_delayed_hall_release_with_zero_margin(self, _retraction):
        self.unit.p.toolhead_unload_safety_margin = 0.
        self.mmu.p.toolhead_unload_test = 2
        self.unit.toolhead_wrapper.p.toolhead_residual_filament = 0.
        # Start with filament at the nozzle, with no residual or retraction.
        self.fil.tip[0] = self.fil.layout["extruder"] + 24. + 72.
        self.hall.sensor.report_time = 0.020
        # Model the switch opening late by shifting its release point upstream.
        self.fil.layout['extruder'] -= 0.25 + 3 * self.hall.sensor.report_time * self.unit.p.virtual_sensor_homing_speed
        self.hh.run_gcode('MMU_UNLOAD SKIP_TIP=1')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_zero_margin_reaches_measured_entry(self):
        self.unit.p.toolhead_unload_safety_margin = 0.
        self.hh.run_gcode('MMU_UNLOAD SKIP_TIP=1')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_cut_check_reaches_measured_entry(self):
        self.unit.p.toolhead_unload_safety_margin = 0.
        with mock.patch.object(self.mmu, 'move_filament', wraps=self.mmu.move_filament) as move:
            self.hh.run_gcode('MMU_UNLOAD')
        pulls = [c.args[1] for c in move.call_args_list if c.args[0] == 'Verifying cut off extruder sensor']
        self.assertEqual(len(pulls), 1)
        # Release must have time to cross the filter threshold after the tip clears.
        self.assertGreaterEqual(-pulls[0], 4 + self.unit.p.virtual_sensor_homing_speed * 3 * self.hall.sensor.report_time)
        self.assertEqual(self.hh.errors, [])

    def test_cut_parks_at_blade(self):
        self.hh.run_gcode('MMU_UNLOAD')
        macro = self.hh.printer.lookup_object('gcode_macro _MMU_CUT_TIP')
        self.assertEqual(macro.variables['output_park_pos'], 92.)

    def test_hall_sensor_reads_clear_after_unload(self):
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        diameter, detected = self.hall_reading()
        self.assertFalse(detected)
        self.assertLess(diameter, self.hall.sensor.hall_min_diameter)

    def test_unload_parks_back_from_the_shared_hub(self):
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        hub = self.fil.layout['mmu_shared_exit']
        self.assertFalse(self.fil.triggered('unit0:mmu_shared_exit'))
        self.assertAlmostEqual(hub - self.fil.tip[0], abs(self.unit.p.gate_parking_distance), places=1)

    def test_unload_cuts_before_the_extruder_and_leaves_the_hall_sensor_clear(self):
        start, console = len(self.hh.gcode.executed), len(self.hh.console)
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertIn('_MMU_CUT_TIP', [line.split()[0] for line in self.hh.gcode.executed[start:] if line.strip()])
        self.assertTrue(any('blade before extruder' in line for line in self.hh.console[console:]))
        self.assertFalse(self.hall_reading()[1])


class TestCutCheckOnTheMeasuredSensor(unittest.TestCase):
    """
    On a real Plus4 the hall sensor sits above the blade: ~24mm above the gears, with the blade
    20mm above them. After a cut the filament end is below the sensor, so the cut check has to
    pull it clear with the gear. toolhead_entry_to_extruder must say the sensor is above the
    blade for that; with 0 the check expects the sensor already clear and, on hardware, flagged
    every good cut as not cut. The profile puts the sensor where it was measured.
    """

    def unload(self, profile):
        hh = session(profile)
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        hh.heat_extruder(220)
        hh.place_filament(0, position=TIP_AT_GATE)
        hh.run_gcode('MMU_PRELOAD GATE=0')
        hh.run_gcode('MMU_SELECT GATE=0')
        hh.run_gcode('MMU_LOAD')
        self.assertEqual(hh.errors, [], 'load was not clean')
        hh.run_gcode('MMU_UNLOAD')
        return hh

    def test_the_preset_value_passes_a_good_cut(self):
        hh = self.unload('qidi_plus4')
        self.assertEqual(hh.errors, [])
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_entry_zero_flags_a_good_cut_as_not_cut(self):
        hh = self.unload(profiles.get('qidi_plus4').derive('qidi_plus4_entry_0', syms={
            'PARAM_TOOLHEAD_ENTRY_TO_EXTRUDER': 0}))
        self.assertTrue(any('Tip may not have been cut' in error for error in hh.errors), hh.errors)


class TestFourGateCycle(unittest.TestCase):
    """The commissioning check, in simulation: two load, cut and unload cycles per gate."""

    def test_two_cycles_on_every_gate(self):
        hh = session('qidi_plus4')
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        hh.heat_extruder(220)
        for gate in range(4):
            hh.place_filament(gate, position=TIP_AT_GATE)
            hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
        for gate in range(4):
            for cycle in range(2):
                with self.subTest(gate=gate, cycle=cycle):
                    hh.run_gcode('MMU_SELECT GATE=%d' % gate)
                    hh.run_gcode('MMU_LOAD')
                    self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_LOADED)
                    hh.run_gcode('MMU_UNLOAD')
                    self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)
                    self.assertEqual(hh.errors, [])

class TestMotorsOffThenHoming(Plus4Case):
    """
    Happy Hare #1532: on v3, any homing move after MMU_MOTORS_OFF shut Klipper down with
    KeyError 'stepper_mmu_gear' from the kinematics' calc_position, which real Klipper calls
    to work out where a homing move stopped. The fake HomingMove doesn't need a position, so
    each homing move here also asks the kinematics for one, keyed exactly as Klipper's
    homing.py keys it: by the names of kin.get_steppers().
    """

    def setUp(self):
        super().setUp()
        self.hh.place_filament(1, position=TIP_AT_GATE)
        self.hh.run_gcode('MMU_PRELOAD GATE=1')
        self.positions = []
        homing = sys.modules['extras.homing'].HomingMove
        homing_move = homing.homing_move
        test = self

        def klipper_homing_move(self, *args, **kwargs):
            kin = self.toolhead.get_kinematics()
            stepper_positions = {s.get_name(): s.get_commanded_position() for s in kin.get_steppers()}
            test.positions.append(kin.calc_position(stepper_positions))
            return homing_move(self, *args, **kwargs)

        patcher = mock.patch.object(homing, 'homing_move', klipper_homing_move)
        patcher.start()
        self.addCleanup(patcher.stop)
        # Step 1 of the report: a gate selected with its filament sitting at the gate sensor
        with self.hh.quiet_sensors():
            self.hh.place_filament(0, position=self.fil.layout['mmu_shared_exit'] + 10.)
        self.assertTrue(self.hh.sensor('mmu_shared_exit').present)
        self.hh.run_gcode('MMU_MOTORS_OFF')
        self.assertEqual(self.hh.errors, [])

    def test_homing_move_off_the_gate_sensor(self):
        self.hh.run_gcode('MMU_TEST_HOMING_MOVE MOVE=-50 ENDSTOP=mmu_shared_exit STOP_ON_ENDSTOP=-1')
        self.assertEqual(self.hh.errors, [])
        self.assertTrue(self.positions)
        self.assertFalse(self.hh.sensor('mmu_shared_exit').present)

    def test_eject_homes_off_the_gate_sensor(self):
        self.hh.run_gcode('MMU_TEST_HOMING_MOVE MOVE=-50 ENDSTOP=mmu_shared_exit STOP_ON_ENDSTOP=-1')
        self.hh.run_gcode('MMU_MOTORS_OFF')
        self.positions.clear()
        self.hh.run_gcode('MMU_EJECT GATE=1')
        self.assertEqual(self.hh.errors, [])
        self.assertTrue(self.positions)
        self.assertEqual(self.mmu.gate_status[1], 0)    # GATE_EMPTY


class TestDoublePressCut(unittest.TestCase):
    """
    QIDI's stock cut presses the cutter twice, holding each press for 0.5 s, because one
    press can leave the filament joined. On v4 that is configuration: _MMU_CUT_TIP_VARS
    cut_iterations (press, dwell cut_dwell_time, release, then again) - no code needed.
    The cut motion macro's body runs here, so this is the shipped macro's own G-code.
    """

    def presses(self, profile):
        hh = session(profile)
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        hh.printer.harness_macro_effects['_CUT_TIP_DO_CUT_MOTION'] = lambda macro, gcmd: macro.run_body(gcmd)
        start = len(hh.gcode.executed)
        hh.run_gcode('_CUT_TIP_DO_CUT_MOTION PIN_PARK_X_LOC=304 PIN_PARK_Y_LOC=25')
        self.assertEqual(hh.errors, [])
        lines = hh.gcode.executed[start:]
        events = [line.split('EVENT=')[1].strip('"') for line in lines if line.startswith('_MMU_SEND_TELEMETRY')]
        dwells = [line for line in lines if line.startswith('G4 ')]
        return events, dwells

    def test_two_presses_with_half_second_holds_when_configured(self):
        events, dwells = self.presses(profiles.get('qidi_plus4').derive('qidi_plus4_double_cut', syms={
            'VAR_CUT_TIP_ITERATIONS': 2, 'VAR_CUT_TIP_CUT_DWELL_TIME': 500}))
        self.assertEqual(events, ['cut', 'release', 'cut', 'release'])
        self.assertEqual(dwells[0], 'G4 P500.0')     # The hold at the bottom of each press
        self.assertEqual(dwells[-1], 'G4 P500.0')

    def test_the_plus4_preset_presses_twice_like_qidi(self):
        events, dwells = self.presses('qidi_plus4')
        self.assertEqual(events, ['cut', 'release', 'cut', 'release'])
        self.assertEqual(dwells[0], 'G4 P500.0')

    def test_one_press_otherwise(self):
        for profile in ('qidi', profiles.get('qidi_plus4').derive('qidi_plus4_single_cut',
                                                                   syms={'VAR_CUT_TIP_ITERATIONS': 1})):
            with self.subTest(profile=getattr(profile, 'name', profile)):
                events, _ = self.presses(profile)
                self.assertEqual(events, ['cut', 'release'])


del Plus4Case


if __name__ == '__main__':
    unittest.main()
