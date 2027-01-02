# Happy Hare test harness - what a runout does depends on where the filament end is.
#
# The sensor that sees a runout says where the end of the filament is, and so whether the MMU
# gear still holds it:
#
#   mmu_entry                           - before the gear. The unload is a normal one, with the
#                                         user's 'form_tip_macro', cutter included.
#   mmu_exit, mmu_shared_exit, encoder  - past the gear. Only the extruder can move the filament
#     (and a forced MMU_TEST_RUNOUT)      and it has to push the end back to the gear, so nothing
#                                         may shorten it: a built-in tip is formed in place of
#                                         any macro, with a warning when it overrides one.
#   extruder, toolhead                  - at the toolhead. Nothing can recover it: a pause.
#
# The event says where the end was when the sensor tripped, and it is handled later: an entry
# runout whose end has since cleared a sensor after the gear is handled as past the gear.
#
# The built-in tip's retract comes from the toolhead geometry so that the end always stays in the
# extruder gears. An unload that is not such a runout never uses it: with no 'form_tip_macro' no
# tip is formed, as before.
#
# A sensor runout contradicted by a sensor nearer the spool that still sees filament always
# pauses: the filament has broken or a sensor is faulty, and which can't be told.
#
# Each unit lists the sensors that may start an EndlessSpool swap
# ('endless_spool_runout_sensors'), ticked per sensor in that unit's menuconfig.
#
#   ./venv/bin/python -m unittest test.test_mmu_runout_tip
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import re
import unittest

from test.hh import cfg, profiles, session

logging.getLogger().setLevel(logging.CRITICAL)

FILAMENT_POS_UNLOADED = 0
FILAMENT_POS_LOADED = 10
GATE_EMPTY = 0
TIP_AT_GATE = -40.0
FORM_TIP = '_MMU_FORM_TIP'
CUT_TIP = '_MMU_CUT_TIP'
BUILTIN = "Forming tip (built-in"
OVERRIDE = "Using the built-in tip forming in place of '%s'"
ALL_SENSORS = 'mmu_entry, mmu_exit, mmu_shared_exit, encoder'
SENSOR_RUNOUT = '__MMU_SENSOR_RUNOUT EVENTTIME=%.3f SENSOR=%s'


class RunoutCase(unittest.TestCase):
    PROFILE = None

    def setUp(self):
        self.hh = session(self.PROFILE)
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.mmu = self.hh.mmu
        self.fil = self.hh.filament()
        for gate in (0, 1):
            self.hh.place_filament(gate, position=TIP_AT_GATE)
            self.hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
        self.hh.heat_extruder(220)
        self.hh.run_gcode('MMU_ENDLESS_SPOOL GROUPS=%s ENABLE=1' % ','.join(['1'] * self.mmu.num_gates))
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.mark()

    def mark(self):
        self.errors_before = len(self.hh.errors)
        self.executed_before = len(self.hh.gcode.executed)
        self.console_before = len(self.hh.console)

    def exhaust(self, at):
        self.fil.exhaust(0, at=at)
        self.hh.settle()
        self.mark()

    def past_the_gear(self):
        """The spool's end is past the gear, the shared exit and the encoder"""
        layout = self.fil.layout
        self.exhaust(max(layout['mmu_shared_exit'], layout['mmu_encoder']) + 20.0)

    def before_the_gear(self):
        """The spool's end has cleared the entry sensor but the gear still holds the filament"""
        self.exhaust(self.fil.layout['mmu_entry'] + 50.0)

    def sensor_runout(self, sensor, gate=None):
        cmd = SENSOR_RUNOUT % (self.hh.reactor.monotonic(), sensor)
        if gate is not None:
            cmd += ' GATE=%d' % gate
        self.hh.run_gcode(cmd)

    def set_sensor(self, name, present):
        self.hh.sensor(name).sensor.runout_helper.filament_present = bool(present)

    def issues(self):
        return [e for e in self.hh.errors[self.errors_before:] if 'MMU issue' in e]

    def said(self):
        return re.sub(r'<[^>]+>', '', '\n'.join(str(line) for line in self.hh.console[self.console_before:]))

    def ran(self):
        """Which of the tip macros ran"""
        names = {line.split()[0] for line in self.hh.gcode.executed[self.executed_before:] if line.split()}
        return sorted(names & {FORM_TIP, CUT_TIP})

    def assert_swapped(self):
        self.assertEqual(self.issues(), [])
        self.assertEqual(self.mmu.gate_status[0], GATE_EMPTY)
        self.assertEqual(self.mmu.gate_selected, 1)
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)

    def assert_paused_on_gate_0(self, *texts):
        issues = self.issues()
        self.assertEqual(len(issues), 1, issues)
        for text in texts:
            self.assertIn(text, issues[0])
        self.assertEqual(self.mmu.gate_selected, 0)


class TestCutterBeforeExtruder(RunoutCase):
    """QIDI Plus4: '_MMU_CUT_TIP' with the blade before the extruder, entry and shared exit sensors, encoder"""
    PROFILE = 'qidi_plus4'

    def test_forced_runout_forms_the_built_in_tip_and_swaps(self):
        self.past_the_gear()
        self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.assertEqual(self.ran(), [])
        self.assertIn(BUILTIN, self.said())
        self.assertIn(OVERRIDE % CUT_TIP, self.said())
        self.assert_swapped()

    def test_shared_exit_runout_forms_the_built_in_tip_and_swaps(self):
        self.past_the_gear()
        self.sensor_runout('unit0:mmu_shared_exit')
        self.assertEqual(self.ran(), [])
        self.assertIn(OVERRIDE % CUT_TIP, self.said())
        self.assert_swapped()

    def test_encoder_runout_forms_the_built_in_tip_and_swaps(self):
        self.past_the_gear()
        self.mmu._runout(sensor="Encoder")
        self.assertEqual(self.ran(), [])
        self.assertIn(OVERRIDE % CUT_TIP, self.said())
        self.assert_swapped()

    def test_entry_runout_is_a_normal_unload_that_cuts(self):
        self.before_the_gear()
        self.sensor_runout('mmu_entry_0', gate=0)
        self.assertEqual(self.ran(), [CUT_TIP])
        self.assertNotIn(BUILTIN, self.said())
        self.assert_swapped()

    def test_entry_runout_handled_after_the_end_passed_the_gear_does_not_cut(self):
        """The event is the entry sensor's, but by the time it is handled the shared exit is clear"""
        self.before_the_gear()
        when = self.hh.reactor.monotonic()
        self.past_the_gear()
        self.assertFalse(self.hh.sensor('unit0:mmu_shared_exit').sensor.runout_helper.filament_present)
        self.hh.run_gcode('__MMU_SENSOR_RUNOUT EVENTTIME=%.6f SENSOR=mmu_entry_0 GATE=0' % when)
        self.assertEqual(self.ran(), [])
        self.assertIn(BUILTIN, self.said())
        self.assertIn("it has since passed: mmu_shared_exit", self.said())
        self.assert_swapped()

    def test_entry_runout_handled_after_the_end_reached_the_extruder_pauses(self):
        self.before_the_gear()
        when = self.hh.reactor.monotonic()
        self.exhaust(self.fil.layout['extruder_entry'] + 5.0)
        self.hh.run_gcode('__MMU_SENSOR_RUNOUT EVENTTIME=%.6f SENSOR=mmu_entry_0 GATE=0' % when)
        self.assertEqual(self.ran(), [])
        self.assert_paused_on_gate_0("the filament end has already passed", "extruder")

    def test_entry_runout_whose_end_passes_the_gear_while_parking_does_not_cut(self):
        """The grip is read again just before the tip is chosen, not only when the runout is first handled"""
        self.before_the_gear()
        park = self.mmu._save_toolhead_position_and_park

        def park_then_lose_grip(*args, **kwargs):
            park(*args, **kwargs)
            self.past_the_gear()
        self.mmu._save_toolhead_position_and_park = park_then_lose_grip
        self.addCleanup(setattr, self.mmu, '_save_toolhead_position_and_park', park)

        self.sensor_runout('mmu_entry_0', gate=0)
        self.assertEqual(self.ran(), [])
        self.assertIn(BUILTIN, self.said())
        self.assert_swapped()

    def test_unload_after_a_paused_entry_runout_whose_end_then_passed_the_gear_does_not_cut(self):
        """Paused on the runout (no EndlessSpool), the end is moved on by hand before the unload"""
        self.mmu.endless_spool_enabled = False
        self.before_the_gear()
        self.sensor_runout('mmu_entry_0', gate=0)
        self.assertEqual(len(self.issues()), 1, self.issues())
        self.assertFalse(self.mmu.runout_gear_lost_filament())
        self.past_the_gear()
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.ran(), [])
        self.assertIn(BUILTIN, self.said())
        self.assertTrue(self.mmu.runout_past_gear)

    def test_shared_exit_runout_handled_after_the_end_reached_the_extruder_pauses(self):
        self.past_the_gear()
        when = self.hh.reactor.monotonic()
        self.exhaust(self.fil.layout['extruder_entry'] + 5.0)
        self.assertIs(self.mmu.sensor_manager.check_sensor('extruder'), False)
        self.hh.run_gcode('__MMU_SENSOR_RUNOUT EVENTTIME=%.6f SENSOR=unit0:mmu_shared_exit' % when)
        self.assertEqual(self.ran(), [])
        self.assertNotIn(BUILTIN, self.said())
        self.assert_paused_on_gate_0("the filament end has already passed", "extruder")

    def test_encoder_runout_with_the_end_at_the_extruder_pauses(self):
        self.exhaust(self.fil.layout['extruder_entry'] + 5.0)
        with self.assertRaisesRegex(Exception, "by Encoder, and the filament end has already passed: extruder"):
            self.mmu._runout(sensor="Encoder")
        self.assertNotIn(BUILTIN, self.said())
        self.assertEqual(self.mmu.gate_selected, 0)
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)

    def test_a_sensor_the_unit_excludes_pauses(self):
        self.mmu.mmu_unit().p.endless_spool_runout_sensors = ['mmu_entry', 'encoder']
        self.past_the_gear()
        self.sensor_runout('unit0:mmu_shared_exit')
        self.assert_paused_on_gate_0("EndlessSpool is not attempted for this sensor", "endless_spool_runout_sensors")
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)

    def test_a_forced_runout_is_not_subject_to_the_units_list(self):
        self.mmu.mmu_unit().p.endless_spool_runout_sensors = []
        self.past_the_gear()
        self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.assert_swapped()

    def test_shared_exit_runout_pauses_while_the_entry_sensor_sees_filament(self):
        self.set_sensor('unit0:mmu_shared_exit', False)
        self.sensor_runout('unit0:mmu_shared_exit')
        self.assert_paused_on_gate_0("Filament runout reported by unit0:mmu_shared_exit",
                                     "filament is still detected by: mmu_entry",
                                     "the filament has broken or a sensor is faulty")
        self.assertEqual(self.ran(), [])
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)

    def test_extruder_runout_pauses(self):
        self.exhaust(self.fil.layout['extruder_entry'] + 5.0)
        self.sensor_runout('default:extruder')
        self.assert_paused_on_gate_0("Filament runout occurred at the extruder entry")

    def test_extruder_runout_with_filament_still_at_the_mmu_is_a_break_or_a_fault(self):
        self.set_sensor('default:extruder', False)
        self.sensor_runout('default:extruder')
        self.assert_paused_on_gate_0("Filament runout reported by default:extruder", "filament is still detected by",
                                     "the filament has broken or a sensor is faulty")

    def test_an_unload_that_is_not_a_runout_still_cuts(self):
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.ran(), [CUT_TIP])
        self.assertNotIn(BUILTIN, self.said())
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_showconfig_describes_runout_handling(self):
        self.hh.run_gcode('MMU_STATUS SHOWCONFIG=1')
        said = self.said()
        self.assertIn("A runout that leaves the filament end past the MMU gear uses the built-in tip forming", said)
        self.assertIn("EndlessSpool is attempted after a runout seen by: mmu_entry, mmu_shared_exit, encoder", said)


class TestEndMovesWhileHandled(RunoutCase):
    """
    QIDI Plus4 in a print, with the shipped parking macros run for real: parking retracts, which can pull
    the filament end back over a switch it had only just cleared. What was seen clear must still count
    """
    PROFILE = 'qidi_plus4'
    PARK_MACROS = ('_MMU_PARK', '_MMU_SAVE_POSITION', '_MMU_RETRACT', '_MMU_UNRETRACT',
                   '_MMU_RESTORE_POSITION', '_MMU_CLEAR_POSITION')

    def setUp(self):
        super().setUp()
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.hh.run_gcode('MMU_PRINT_START')
        self.hh.settle(1.0)
        for name in self.PARK_MACROS:
            self.hh.printer.harness_macro_effects[name] = lambda macro, gcmd: macro.run_body(gcmd)
        self.mark()

    def end_just_past(self, sensor, by=0.5):
        with self.hh.quiet_sensors():
            self.fil.exhaust(0, at=self.fil.layout[sensor] + by)
        self.mark()

    def test_a_shared_exit_seen_clear_before_parking_rules_out_a_cut(self):
        self.end_just_past('mmu_shared_exit')
        self.assertIs(self.mmu.sensor_manager.check_sensor('mmu_shared_exit'), False)
        self.sensor_runout('mmu_entry_0', gate=0)
        self.assertEqual(self.ran(), [])
        self.assertIn(BUILTIN, self.said())

    def test_an_extruder_entry_seen_clear_before_parking_rules_out_a_swap(self):
        self.end_just_past('extruder')
        self.assertIs(self.mmu.sensor_manager.check_sensor('extruder'), False)
        self.sensor_runout('mmu_entry_0', gate=0)
        self.assert_paused_on_gate_0("the filament end has already passed", "extruder")
        self.assertEqual(self.ran(), [])

    def test_an_extruder_entry_that_clears_during_pre_unload_stops_the_swap(self):
        self.end_just_past('extruder', by=-0.5) # Shared exit clear, extruder entry still covered
        self.assertIs(self.mmu.sensor_manager.check_sensor('extruder'), True)
        wrap = self.mmu.wrap_gcode_command

        def wrap_then_advance(command, *args, **kwargs):
            result = wrap(command, *args, **kwargs)
            if command == self.mmu.p.pre_unload_macro:
                with self.hh.quiet_sensors():
                    self.fil.exhaust(0, at=self.fil.layout['extruder'] + 0.5)
                self.assertIs(self.mmu.sensor_manager.check_sensor('extruder'), False)
            return result
        self.mmu.wrap_gcode_command = wrap_then_advance
        self.addCleanup(setattr, self.mmu, 'wrap_gcode_command', wrap)

        self.sensor_runout('mmu_entry_0', gate=0)
        self.assertNotIn(BUILTIN, self.said())
        self.assert_paused_on_gate_0("The filament end has passed: extruder", "the EndlessSpool swap was stopped")
        self.assertFalse(self.mmu.runout_swapping)

    def test_a_manual_unload_is_still_allowed_once_the_end_is_at_the_toolhead(self):
        self.end_just_past('extruder')
        self.sensor_runout('mmu_entry_0', gate=0)
        self.assertEqual(len(self.issues()), 1, self.issues())
        self.mark()
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertNotIn("EndlessSpool swap was stopped", '\n'.join(self.issues()))
        self.assertIn(BUILTIN, self.said())


class TestNoEntrySensor(RunoutCase):
    """Encoder and shared exit only, with extruder and toolhead sensors: there is no entry sensor to look from"""
    PROFILE = 'encoder_shared'

    def setUp(self):
        super().setUp()
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.hh.run_gcode('MMU_PRINT_START')
        self.hh.settle(1.0)
        self.mark()

    def test_encoder_runout_with_the_end_past_the_extruder_sensor_pauses(self):
        with self.hh.quiet_sensors():
            self.fil.exhaust(0, at=self.fil.layout['extruder'] + 5.0)
        sm = self.mmu.sensor_manager
        self.assertNotIn('mmu_entry', sm.active_sensors_map)
        self.assertIs(sm.check_sensor('extruder'), False)
        self.assertIs(sm.check_sensor('toolhead'), True)
        enc = self.mmu.encoder()
        self.hh.run_gcode('__MMU_ENCODER_RUNOUT ENCODER=%s GENERATION=%d EVENTTIME=%.6f'
                          % (enc.name, enc.get_flowguard_generation(), self.hh.reactor.monotonic()))
        self.hh.settle(2.0)
        self.assertEqual(self.mmu.gate_selected, 0)
        self.assertTrue(self.mmu.is_mmu_paused())
        self.assert_paused_on_gate_0("the filament end has already passed", "extruder")

    def test_encoder_runout_with_the_toolhead_still_full_swaps(self):
        self.past_the_gear()
        self.mmu._runout(sensor="Encoder")
        self.assertIn(BUILTIN, self.said())
        self.assert_swapped()


class TestSensorsOfTheGateThatRanOut(RunoutCase):
    """Box Turtle: the sensors read are those of the gate named, whichever gate is selected"""
    PROFILE = 'boxturtle'

    def test_another_gate_being_selected_does_not_change_what_is_read(self):
        self.before_the_gear()
        sm = self.mmu.sensor_manager
        self.assertIs(sm.check_gate_sensor('mmu_exit', 0), True)
        self.assertIs(sm.check_gate_sensor('mmu_exit', 2), False)
        self.mmu.select_gate(2)
        self.assertEqual(self.mmu.gate_selected, 2)
        self.assertNotIn('mmu_exit', sm.sensors_clear_after('mmu_entry', 0))
        self.assertIn('mmu_exit', sm.sensors_clear_after('mmu_entry', 2))

    def test_entry_runout_ejected_to_an_empty_waste_gate_keeps_the_gears_grip(self):
        self.mmu.p.endless_spool_eject_gate = 2
        self.before_the_gear()
        self.sensor_runout('mmu_entry_0', gate=0)
        self.assertFalse(self.mmu.runout_past_gear)
        self.assertNotIn(BUILTIN, self.said())


class TestReplacementFilament(RunoutCase):
    """Box Turtle: once another filament is loaded, the unload that follows is an ordinary one"""
    PROFILE = 'boxturtle'

    def test_unloading_the_replacement_before_resuming_runs_the_tip_macro(self):
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.hh.run_gcode('MMU_PRINT_START')
        self.hh.settle(1.0)
        self.mmu.endless_spool_enabled = False
        self.fil.exhaust(0, at=self.fil.layout['mmu_entry'] + 50.0)
        self.hh.settle(1.0)
        self.assertTrue(self.mmu.is_mmu_paused())
        self.hh.run_gcode('MMU_UNLOAD')
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.mmu.gate_selected, 1)
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)
        sm = self.mmu.sensor_manager
        self.assertIs(sm.check_gate_sensor('mmu_exit', 0), False)
        self.assertIs(sm.check_gate_sensor('mmu_exit', 1), True)
        self.assertTrue(self.mmu.is_handling_runout) # Until the print is resumed, for macros
        self.mark()
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.ran(), [FORM_TIP])
        self.assertNotIn(BUILTIN, self.said())

    def replace_with_failing(self, macro):
        """Pause on a runout, unload, then load gate 1 with 'macro' failing once the filament is at the nozzle"""
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.hh.run_gcode('MMU_PRINT_START')
        self.hh.settle(1.0)
        self.mmu.endless_spool_enabled = False
        self.fil.exhaust(0, at=self.fil.layout['mmu_entry'] + 50.0)
        self.hh.settle(1.0)
        self.assertTrue(self.mmu.is_mmu_paused())
        self.hh.run_gcode('MMU_UNLOAD')
        def fail(macro, gcmd):
            raise self.hh.printer.command_error('injected failure')
        self.assertTrue(macro)
        self.hh.printer.harness_macro_effects[macro.split()[0]] = fail
        self.mark()
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertIn('injected failure', '\n'.join(self.hh.errors[self.errors_before:]))
        self.assertEqual(self.mmu.gate_selected, 1)
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.mark()
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.ran(), [FORM_TIP])
        self.assertNotIn(BUILTIN, self.said())

    def test_a_failing_post_load_macro_still_leaves_the_next_unload_ordinary(self):
        self.replace_with_failing(self.mmu.p.post_load_macro)

    def test_a_failing_purge_macro_still_leaves_the_next_unload_ordinary(self):
        self.replace_with_failing(self.mmu.p.purge_macro)

    def test_replacing_the_filament_forgets_where_the_old_one_was_seen(self):
        self.past_the_gear()
        self.mmu.is_handling_runout = True
        self.mmu.runout_gate, self.mmu.runout_past_gear = 0, True
        self.assertTrue(self.mmu.runout_gear_lost_filament())
        self.mmu.runout_filament_replaced()
        self.assertFalse(self.mmu.runout_gear_lost_filament())
        self.assertIsNone(self.mmu.runout_gate)
        self.assertEqual(self.mmu.runout_at_toolhead, [])


class UnloadAfterSwapCase(RunoutCase):
    """Outside a print nothing resumes, so a forced runout's swap must itself leave the next unload ordinary"""
    EXPECT = None

    def test_the_unload_after_a_forced_runouts_swap_is_an_ordinary_one(self):
        self.past_the_gear()
        self.hh.run_gcode('MMU_TEST_RUNOUT TYPE=runout')
        self.assert_swapped()
        self.mark()
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.ran(), self.EXPECT)
        self.assertNotIn(BUILTIN, self.said())


class TestUnloadAfterSwapForming(UnloadAfterSwapCase):
    PROFILE, EXPECT = 'tradrack_encoder', [FORM_TIP]


class TestUnloadAfterSwapCutting(UnloadAfterSwapCase):
    PROFILE, EXPECT = 'qidi_plus4', [CUT_TIP]


class TestUnloadAfterSwapNoMacro(UnloadAfterSwapCase):
    PROFILE, EXPECT = 'ercf_mmu_cutter', []


del UnloadAfterSwapCase # A base for the three above, not a case of its own


class TestTipForming(RunoutCase):
    """Tradrack: '_MMU_FORM_TIP', shared exit sensor and encoder only"""
    PROFILE = 'tradrack_encoder'

    def test_forced_runout_overrides_the_forming_macro(self):
        self.past_the_gear()
        self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.assertEqual(self.ran(), [])
        self.assertIn(OVERRIDE % FORM_TIP, self.said())
        self.assert_swapped()

    def test_an_unload_that_is_not_a_runout_runs_the_macro(self):
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.ran(), [FORM_TIP])
        self.assertNotIn(BUILTIN, self.said())


class TestNoTipMacro(RunoutCase):
    """ERCF with a cutter at the MMU: no 'form_tip_macro', entry, extruder and toolhead sensors, encoder"""
    PROFILE = 'ercf_mmu_cutter'

    def test_an_unload_that_is_not_a_runout_forms_no_tip(self):
        """'None / slicer only' is kept: no built-in tip, and so no post form tip hook either"""
        self.assertEqual(self.mmu.p.form_tip_macro, '')
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertNotIn(BUILTIN, self.said())
        self.assertNotIn('_MMU_POST_FORM_TIP', [line.split()[0] for line in self.hh.gcode.executed[self.executed_before:] if line.split()])
        self.assertEqual(self.issues(), [])
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_a_built_in_tip_with_nothing_to_retract_is_not_a_jam(self):
        """A very short toolhead already retracted leaves no travel: no move is made and none is expected"""
        self.mmu.mmu_unit().toolhead_wrapper.p.toolhead_extruder_to_nozzle = 12.0
        self.mmu._set_park_retracted_length(6.0)
        self.assertEqual(self.mmu.builtin_tip_retract(), 0.)
        self.past_the_gear()
        self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.assertIn("Forming tip (built-in, retracting 0.0mm)", self.said())
        self.assertNotIn("No encoder movement", '\n'.join(self.issues()))

    def test_forced_runout_swaps_without_an_override_warning(self):
        self.past_the_gear()
        self.hh.run_gcode('MMU_TEST_RUNOUT')
        self.assertIn(BUILTIN, self.said())
        self.assertNotIn("Using the built-in tip forming in place of", self.said())
        self.assert_swapped()

    def test_toolhead_runout_pauses(self):
        self.exhaust(self.fil.layout['toolhead'] + 2.0)
        self.sensor_runout('default:toolhead')
        self.assert_paused_on_gate_0("Filament runout occurred in the toolhead")

    def test_toolhead_runout_with_filament_still_upstream_is_a_break_or_a_fault(self):
        self.set_sensor('default:toolhead', False)
        self.sensor_runout('default:toolhead')
        self.assert_paused_on_gate_0("Filament runout reported by default:toolhead", "filament is still detected by",
                                     "the filament has broken or a sensor is faulty")

    def test_showconfig_says_no_tip_is_formed_but_for_a_runout_past_the_gear(self):
        self.hh.run_gcode('MMU_STATUS SHOWCONFIG=1')
        self.assertIn("Tip is formed by slicer only when printing", self.said())
        self.assertIn("A runout that leaves the filament end past the MMU gear uses the built-in tip forming", self.said())


class RealSwitchCase(unittest.TestCase):
    """Runouts raised by the switches themselves during a print, not by injecting the event"""
    PROFILE = None

    def setUp(self):
        self.hh = session(self.PROFILE)
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.mmu = self.hh.mmu
        self.hh.place_filament(0, position=TIP_AT_GATE)
        self.hh.run_gcode('MMU_PRELOAD GATE=0')
        self.hh.heat_extruder(220)
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.hh.run_gcode('MMU_PRINT_START')
        self.hh.settle(1.0)
        self.errors_before = len(self.hh.errors)

    def issues(self):
        return [e for e in self.hh.errors[self.errors_before:] if 'MMU issue' in e]

    def clear(self, name):
        self.hh.sensor(name).clear()
        self.hh.settle(1.0)


class TestToolheadSwitch(RealSwitchCase):
    PROFILE = 'ercf_mmu_cutter'

    def test_the_toolhead_switch_clearing_in_a_print_pauses(self):
        self.clear('default:toolhead')
        issues = self.issues()
        self.assertEqual(len(issues), 1, issues)
        self.assertIn("Filament runout reported by default:toolhead", issues[0])

    def test_filament_arriving_is_not_a_runout_and_does_not_hide_the_next_one(self):
        """The switch is clear when the print starts, then sees filament arrive and leave again"""
        switch = self.hh.sensor('default:toolhead')
        switch.sensor.runout_helper.filament_present = False # As if clear before the print, without an event
        executed = len(self.hh.gcode.executed)
        switch.set(True)
        self.hh.settle(0.1)
        raised = [line for line in self.hh.gcode.executed[executed:] if line.startswith('__MMU_SENSOR_RUNOUT')]
        self.assertEqual(raised, [])
        switch.clear()
        self.hh.settle(1.0)
        raised = [line for line in self.hh.gcode.executed[executed:] if line.startswith('__MMU_SENSOR_RUNOUT')]
        self.assertEqual(len(raised), 1, raised)
        self.assertEqual(len(self.issues()), 1, self.issues())

    def test_a_deliberate_unload_in_a_print_does_not_pause(self):
        """The toolhead switch clears during the unload, while monitoring is suspended"""
        self.hh.run_gcode('MMU_UNLOAD')
        self.hh.settle(1.0)
        self.assertEqual(self.issues(), [])
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)


class TestStuckEntrySwitch(RealSwitchCase):
    """Box Turtle: the entry switch stays asserted while both exits clear. The runout is not to be lost"""
    PROFILE = 'boxturtle'

    def test_the_first_exit_to_clear_pauses_with_endless_spool_off(self):
        self.mmu.endless_spool_enabled = False
        self.clear('mmu_exit_0')
        issues = self.issues()
        self.assertEqual(len(issues), 1, issues)
        self.assertIn("Filament runout reported by mmu_exit_0", issues[0])
        self.assertIn("filament is still detected by: mmu_entry", issues[0])

    def test_the_first_exit_to_clear_pauses_with_endless_spool_on(self):
        self.mmu.endless_spool_enabled = True
        self.clear('mmu_exit_0')
        self.assertEqual(len(self.issues()), 1, self.issues())
        self.assertEqual(self.mmu.gate_selected, 0)


class TestBuiltinTipRetract(unittest.TestCase):
    """The retract is sized from the toolhead so that the filament end stays in the extruder gears"""

    def setUp(self):
        self.hh = session('tradrack_encoder')
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.mmu = self.hh.mmu
        self.toolhead = self.mmu.mmu_unit().toolhead_wrapper.p
        self.mmu.mmu_unit().p.toolhead_unload_safety_margin = 10.0
        self.mmu._set_park_retracted_length(0.)

    def retract(self, extruder_to_nozzle):
        self.toolhead.toolhead_extruder_to_nozzle = extruder_to_nozzle
        return self.mmu.builtin_tip_retract()

    def test_long_toolhead_is_limited_to_the_maximum(self):
        self.assertEqual(self.retract(72.0), 30.0)

    def test_medium_toolhead_keeps_the_safety_margin(self):
        self.assertEqual(self.retract(35.0), 17.5)
        self.assertEqual(self.retract(50.0), 25.0)

    def test_short_toolhead_never_retracts_more_than_half_way_to_the_gears(self):
        self.assertEqual(self.retract(12.0), 6.0)

    def test_retraction_already_made_is_taken_off(self):
        self.mmu._set_park_retracted_length(2.0)
        self.assertEqual(self.retract(72.0), 28.0)

    def test_the_end_always_stays_in_the_gears(self):
        for extruder_to_nozzle in (5.0, 8.0, 15.0, 22.0, 40.0, 72.0, 120.0):
            self.assertLess(self.retract(extruder_to_nozzle), extruder_to_nozzle)


class TestRunoutSensorList(unittest.TestCase):

    def setUp(self):
        self.hh = session('boxturtle')
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.params = self.hh.mmu.mmu_unit().p

    def test_the_units_list_is_the_sensors_it_has(self):
        self.assertEqual(self.params.endless_spool_runout_sensors, ['mmu_entry', 'mmu_exit', 'mmu_shared_exit'])

    def test_a_config_without_the_option_lists_every_capable_sensor(self):
        spec = next(s for s in type(self.params)._SPECS if s.name == 'endless_spool_runout_sensors')
        self.assertEqual(spec.default, ['mmu_entry', 'mmu_exit', 'mmu_shared_exit', 'encoder'])

    def test_toolhead_and_extruder_sensors_are_refused(self):
        for sensor in ('toolhead', 'extruder'):
            with self.assertRaisesRegex(Exception, "can't include '%s'" % sensor):
                self.hh.run_gcode('MMU_TEST_CONFIG ENDLESS_SPOOL_RUNOUT_SENSORS=mmu_entry,%s' % sensor)
            self.assertEqual(self.params.endless_spool_runout_sensors, ['mmu_entry', 'mmu_exit', 'mmu_shared_exit'])

    def test_unknown_sensor_is_refused(self):
        with self.assertRaisesRegex(Exception, "unknown sensor 'mmu_gate'"):
            self.hh.run_gcode('MMU_TEST_CONFIG ENDLESS_SPOOL_RUNOUT_SENSORS=mmu_gate')

    def test_the_list_can_be_changed_while_running(self):
        self.hh.run_gcode('MMU_TEST_CONFIG ENDLESS_SPOOL_RUNOUT_SENSORS=mmu_entry,encoder')
        self.assertEqual(self.params.endless_spool_runout_sensors, ['mmu_entry', 'encoder'])

    def test_kind_of_sensor_is_taken_from_its_name(self):
        kind = self.hh.mmu.runout_sensor_kind
        self.assertEqual(kind('mmu_entry_3'), 'mmu_entry')
        self.assertEqual(kind('mmu_exit_0'), 'mmu_exit')
        self.assertEqual(kind('mmu_shared_exit'), 'mmu_shared_exit')
        self.assertEqual(kind('Encoder'), 'encoder')
        self.assertIsNone(kind('TEST'))
        self.assertIsNone(kind(None))


class TestRunoutSensorListPerUnit(unittest.TestCase):
    """Each unit has its own list: the one consulted is the unit of the gate that ran out"""

    def setUp(self):
        self.hh = session('ercf_vvd_buffers')
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True)
        self.mmu = self.hh.mmu

    def test_units_keep_separate_lists(self):
        first = self.mmu.mmu_machine.get_mmu_unit_by_index(0)
        second = self.mmu.mmu_machine.get_mmu_unit_by_index(1)
        self.assertIsNot(first.p, second.p)
        second.p.endless_spool_runout_sensors = ['mmu_entry']
        self.assertIn('encoder', first.p.endless_spool_runout_sensors)
        self.assertNotIn('encoder', second.p.endless_spool_runout_sensors)


class TestRunoutSensorsMenuconfig(unittest.TestCase):
    """Menuconfig's ticks are written as the unit's list"""

    def rendered(self, profile):
        for text in cfg.render(profile).values():
            for line in str(text).splitlines():
                if line.startswith('endless_spool_runout_sensors'):
                    return line.split(':', 1)[1].strip()
        return None

    def test_every_sensor_the_unit_has_is_ticked_by_default(self):
        for name, expected in (('boxturtle', 'mmu_entry, mmu_exit, mmu_shared_exit'),
                               ('qidi_plus4', 'mmu_entry, mmu_shared_exit, encoder'),
                               ('tradrack_encoder', 'mmu_shared_exit, encoder'),
                               ('ercf_mmu_cutter', 'mmu_entry, encoder')):
            self.assertEqual(self.rendered(profiles.get(name)), expected, name)

    def test_a_cleared_tick_leaves_the_sensor_out(self):
        profile = profiles.get('boxturtle').derive('boxturtle_no_exit_runout', syms={'BOOL_ENDLESS_SPOOL_RUNOUT_EXIT': False})
        self.assertEqual(self.rendered(profile), 'mmu_entry, mmu_shared_exit')

    def test_clearing_only_the_ticks_shown_leaves_the_list_empty(self):
        """The ticks for sensors the unit lacks are hidden, and must not then be written as set"""
        profile = profiles.get('tradrack_encoder').derive('tradrack_encoder_no_runout_swap', syms={
            'BOOL_ENDLESS_SPOOL_RUNOUT_SHARED_EXIT': False,
            'BOOL_ENDLESS_SPOOL_RUNOUT_ENCODER': False,
        })
        self.assertEqual(self.rendered(profile), '')

    def test_every_tick_cleared_leaves_the_list_empty(self):
        profile = profiles.get('boxturtle').derive('boxturtle_no_runout_swap', syms={
            'BOOL_ENDLESS_SPOOL_RUNOUT_ENTRY': False,
            'BOOL_ENDLESS_SPOOL_RUNOUT_EXIT': False,
            'BOOL_ENDLESS_SPOOL_RUNOUT_SHARED_EXIT': False,
            'BOOL_ENDLESS_SPOOL_RUNOUT_ENCODER': False,
        })
        self.assertEqual(self.rendered(profile), '')


if __name__ == '__main__':
    unittest.main()
