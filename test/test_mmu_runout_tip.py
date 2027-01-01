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
# The built-in tip also stands in wherever no 'form_tip_macro' is configured. Its retract comes
# from the toolhead geometry so that the end always stays in the extruder gears.
#
# A sensor runout is only believed if no sensor nearer the spool still sees filament. An MMU
# sensor contradicted that way is ignored as faulty; the extruder and toolhead sensors pause,
# because filament that snapped in the bowden looks the same.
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

    def test_shared_exit_runout_is_ignored_while_the_entry_sensor_sees_filament(self):
        self.set_sensor('unit0:mmu_shared_exit', False)
        self.sensor_runout('unit0:mmu_shared_exit')
        self.assertIn("Ignoring runout reported by unit0:mmu_shared_exit", self.said())
        self.assertIn("mmu_entry", self.said())
        self.assertEqual(self.issues(), [])
        self.assertEqual(self.mmu.gate_selected, 0)
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)

    def test_extruder_runout_pauses(self):
        self.exhaust(self.fil.layout['extruder_entry'] + 5.0)
        self.sensor_runout('default:extruder')
        self.assert_paused_on_gate_0("Filament runout occurred at the extruder entry")

    def test_extruder_runout_with_filament_still_at_the_mmu_is_a_break_or_a_fault(self):
        self.set_sensor('default:extruder', False)
        self.sensor_runout('default:extruder')
        self.assert_paused_on_gate_0("filament is still detected by", "the filament has broken or the 'extruder' sensor is faulty")

    def test_an_unload_that_is_not_a_runout_still_cuts(self):
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.ran(), [CUT_TIP])
        self.assertNotIn(BUILTIN, self.said())
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_showconfig_describes_runout_handling(self):
        self.hh.run_gcode('MMU_STATUS SHOWCONFIG=1')
        said = self.said()
        self.assertIn("A runout that leaves the filament end past the MMU gear uses the built-in tip forming", said)
        self.assertIn("EndlessSpool is attempted after a runout seen by: " + ALL_SENSORS, said)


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

    def test_a_standalone_unload_forms_the_built_in_tip(self):
        self.assertEqual(self.mmu.p.form_tip_macro, '')
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertIn(BUILTIN, self.said())
        self.assertNotIn("Using the built-in tip forming in place of", self.said())
        self.assertEqual(self.issues(), [])
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_UNLOADED)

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
        self.assert_paused_on_gate_0("filament is still detected by", "the filament has broken or the 'toolhead' sensor is faulty")

    def test_showconfig_says_the_built_in_tip_is_used(self):
        self.hh.run_gcode('MMU_STATUS SHOWCONFIG=1')
        self.assertIn("built-in tip forming (no 'form_tip_macro')", self.said())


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

    def test_default_is_every_capable_sensor(self):
        self.assertEqual(self.params.endless_spool_runout_sensors, ['mmu_entry', 'mmu_exit', 'mmu_shared_exit', 'encoder'])

    def test_toolhead_and_extruder_sensors_are_refused(self):
        for sensor in ('toolhead', 'extruder'):
            with self.assertRaisesRegex(Exception, "can't include '%s'" % sensor):
                self.hh.run_gcode('MMU_TEST_CONFIG ENDLESS_SPOOL_RUNOUT_SENSORS=mmu_entry,%s' % sensor)
            self.assertEqual(self.params.endless_spool_runout_sensors, ['mmu_entry', 'mmu_exit', 'mmu_shared_exit', 'encoder'])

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

    def test_every_sensor_is_ticked_by_default(self):
        for name in ('boxturtle', 'qidi_plus4', 'tradrack_encoder', 'ercf_mmu_cutter'):
            self.assertEqual(self.rendered(profiles.get(name)), ALL_SENSORS, name)

    def test_a_cleared_tick_leaves_the_sensor_out(self):
        profile = profiles.get('boxturtle').derive('boxturtle_no_exit_runout', syms={'BOOL_ENDLESS_SPOOL_RUNOUT_EXIT': False})
        self.assertEqual(self.rendered(profile), 'mmu_entry, mmu_shared_exit, encoder')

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
