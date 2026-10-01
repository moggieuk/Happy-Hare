# Happy Hare test harness - toolhead_unload_test.
#
# With a toolhead or extruder entry sensor the reverse-homing distance of the extruder unload is
# compared with the distance expected from the tip forming/cutting park position. A missed cut
# leaves the filament longer by the cut fragment, so it takes that much further to clear the
# sensor. Without such a sensor the existing encoder (or sync-feedback buffer) check is
# used, and the same parameter decides whether a failure warns or pauses.
#
# GEOMETRY. Sensors use the configured distances from the gears and nozzle. 3ms exercises
# the extruder-entry sensor; ercf_vvd disables it here to exercise the toolhead-sensor branch.
#
# A CUT is modelled by wrapping the harness tip-forming effect, in place of whichever tip macro
# the profile configures: after the extruder retracts, the macro reports output_park_pos as a
# cut fragment further back than the retraction alone, and (unless the cut is "missed") the
# filament end is moved back by that fragment without moving the extruder - which is what the
# blade does.
#
#   ./venv/bin/python -m unittest test.test_mmu_toolhead_unload_test
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest
from unittest import mock

from test.hh import session

logging.getLogger().setLevel(logging.CRITICAL)

FILAMENT_POS_UNLOADED = 0
FILAMENT_POS_HOMED_ENTRY = 5
FILAMENT_POS_HOMED_TS = 8
TIP_AT_GATE = -40.0
FRAGMENT = 10.0


class UnloadTestCase(unittest.TestCase):
    PROFILE = '3ms'
    SESSION_KWARGS = {}
    DISABLE_SENSORS = ()
    LOAD_CONFIG = ''

    def setUp(self):
        self.hh = session(self.PROFILE, **self.SESSION_KWARGS)
        self.hh.boot(calibrate=True)
        self.addCleanup(self.hh.close)
        self.assertEqual(self.hh.errors, [], 'bootup was not clean')
        self.fil = self.hh.filament()
        self.unit = self.hh.mmu.mmu_unit(0)
        self.hh.place_filament(0, position=TIP_AT_GATE)
        self.hh.run_gcode('MMU_PRELOAD GATE=0')
        self.hh.heat_extruder(220)
        self.hh.mmu.select_gate(0)
        if self.LOAD_CONFIG:
            self.hh.run_gcode('MMU_TEST_CONFIG ' + self.LOAD_CONFIG)
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.errors, [], 'load was not clean')
        for sensor in self.DISABLE_SENSORS:
            self.hh.run_gcode('MMU_SENSORS SENSOR=%s ENABLE=0' % sensor)
        self.warnings = []
        self.debug = []
        self._patch_log('log_warning', self.warnings)
        self._patch_log('log_debug', self.debug)

    def _patch_log(self, name, sink):
        original = getattr(self.hh.mmu, name)

        def record(msg, *args, **kwargs):
            sink.append(msg)
            return original(msg, *args, **kwargs)

        patcher = mock.patch.object(self.hh.mmu, name, side_effect=record)
        patcher.start()
        self.addCleanup(patcher.stop)

    def set_level(self, level):
        self.hh.mmu.p.toolhead_unload_test = level

    def tip_effect(self, fragment=0., missed=False, slip=0.):
        """
        Replace the tip-forming effect with a cut of `fragment` mm (missed or not), or with tip
        forming whose filament lags the extruder by `slip` mm.
        """
        effects = self.hh.printer.harness_macro_effects
        name = self.hh.mmu._macro_name(self.hh.mmu.p.form_tip_macro)
        replaced = effects[name]
        form_tip = effects['_MMU_FORM_TIP']
        form_tip_macro = self.hh.printer.lookup_object('gcode_macro _MMU_FORM_TIP')
        toolhead = self.unit.toolhead_wrapper.p

        def effect(macro, gcmd):
            gate = self.hh.mmu.gate_selected
            before = self.fil.tip[gate]
            form_tip(form_tip_macro, gcmd)
            retracted = before - self.fil.tip[gate]
            if fragment:
                park_pos = (retracted + toolhead.toolhead_residual_filament
                            + self.hh.mmu.park_retracted_length() + fragment)
                macro.variables = dict(macro.variables, output_park_pos=park_pos)
                if not missed:
                    self.fil.place(gate, self.fil.tip[gate] - fragment)
            if slip:
                self.fil.advance(gate, slip, 'slip')

        self.addCleanup(effects.__setitem__, name, replaced)
        effects[name] = effect

    def unload(self):
        self.hh.run_gcode('MMU_UNLOAD')

    def unload_warnings(self):
        return [w for w in self.warnings if 'to clear the' in w]

    def limit_extruder_grip(self):
        """The extruder alone can't pull back a filament end that has left its gears"""
        advance = self.fil.advance

        def gripped(gate, delta, reason='', motor_mode=None):
            if (motor_mode or self.fil._motion_mode(gate, reason)) == 'extruder' and delta < 0:
                delta = max(delta, -max(0., self.fil.tip[gate] - self.fil._extruder_position(gate)))
            return advance(gate, delta, reason, motor_mode)

        self.fil.advance = gripped


class TestExtruderEntrySensor(UnloadTestCase):

    def test_good_cut_passes(self):
        self.set_level(2)
        self.tip_effect(FRAGMENT)
        self.unload()
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertTrue(any('Unload homing took' in d for d in self.debug))

    def test_missed_cut_warns_and_continues(self):
        self.set_level(1)
        self.tip_effect(FRAGMENT, missed=True)
        self.unload()
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        warnings = self.unload_warnings()
        self.assertEqual(len(warnings), 1)
        self.assertIn('extruder entry sensor', warnings[0])
        self.assertIn('may not have been cut', warnings[0])

    def test_missed_cut_pauses_at_the_sensor(self):
        self.set_level(2)
        self.tip_effect(FRAGMENT, missed=True)
        self.unload()
        self.assertTrue(any('may not have been cut' in e for e in self.hh.errors), self.hh.errors)
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_HOMED_ENTRY)

    def test_missed_cut_is_ignored_by_default(self):
        self.tip_effect(FRAGMENT, missed=True)
        self.unload()
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.unload_warnings(), [])
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_fragment_too_small_to_resolve_is_not_checked(self):
        self.set_level(2)
        self.tip_effect(1.5, missed=True)
        self.unload()
        self.assertEqual(self.hh.errors, [])
        self.assertTrue(any('too small to detect' in d for d in self.debug))

    def test_tip_forming_slip_beyond_the_margin_warns(self):
        self.set_level(1)
        self.tip_effect(slip=self.unit.p.toolhead_unload_safety_margin + 5.)
        self.unload()
        warnings = self.unload_warnings()
        self.assertEqual(len(warnings), 1)
        self.assertIn('slipped during tip forming', warnings[0])

    def test_normal_tip_forming_passes(self):
        self.set_level(2)
        self.unload()
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_skip_tip_passes(self):
        self.set_level(2)
        self.hh.run_gcode('MMU_UNLOAD SKIP_TIP=1')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_missed_cut_pauses_in_the_gcode_unload_sequence(self):
        self.set_level(2)
        self.tip_effect(FRAGMENT, missed=True)
        self.hh.mmu.p.gcode_unload_sequence = 1
        effects = self.hh.printer.harness_macro_effects
        self.addCleanup(effects.pop, '_MMU_UNLOAD_SEQUENCE', None)
        effects['_MMU_UNLOAD_SEQUENCE'] = lambda macro, gcmd: macro.run_body(gcmd)
        self.unload()
        self.assertTrue(any('may not have been cut' in e for e in self.hh.errors), self.hh.errors)


class TestToolheadSensor(UnloadTestCase):
    PROFILE = 'ercf_vvd'
    DISABLE_SENSORS = ('extruder',)

    def test_good_cut_passes(self):
        self.set_level(2)
        self.tip_effect(FRAGMENT)
        self.unload()
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_missed_cut_warns(self):
        self.set_level(1)
        self.tip_effect(FRAGMENT, missed=True)
        self.unload()
        self.assertEqual(self.hh.errors, [])
        warnings = self.unload_warnings()
        self.assertEqual(len(warnings), 1)
        self.assertIn('toolhead sensor', warnings[0])

    def test_missed_cut_pauses_at_the_sensor(self):
        self.set_level(2)
        self.tip_effect(FRAGMENT, missed=True)
        self.unload()
        self.assertTrue(any('may not have been cut' in e for e in self.hh.errors), self.hh.errors)
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_HOMED_TS)


class TestFragmentCoversToolheadSensor(UnloadTestCase):
    """With no pushback a long fragment [48, 79] lies on the toolhead sensor at 75.8, where uncut filament would be"""
    PROFILE = 'ercf_vvd'
    DISABLE_SENSORS = ('extruder',)
    LONG_FRAGMENT = 31.0

    def setUp(self):
        super().setUp()
        self.set_level(2)
        self.hh.printer.lookup_object('gcode_macro _MMU_CUT_TIP_VARS').variables['pushback_length'] = 0

    def test_missed_cut_pauses_at_the_sensor(self):
        self.tip_effect(self.LONG_FRAGMENT, missed=True)
        self.unload()
        self.assertTrue(any('may not have been cut' in e for e in self.hh.errors), self.hh.errors)
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_HOMED_TS)

    def test_missed_cut_that_also_slipped_pauses_at_the_sensor(self):
        self.tip_effect(self.LONG_FRAGMENT, missed=True)
        effects = self.hh.printer.harness_macro_effects
        name = self.hh.mmu._macro_name(self.hh.mmu.p.form_tip_macro)
        effect = effects[name]

        def slipped(macro, gcmd):
            effect(macro, gcmd)
            gate = self.hh.mmu.gate_selected
            self.fil.place(gate, self.fil.tip[gate] + 15.) # The filament was retracted 15mm less than the motor moved

        effects[name] = slipped
        self.unload()
        self.assertTrue(any('may not have been cut' in e for e in self.hh.errors), self.hh.errors)
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_HOMED_TS)

    def test_good_cut_unloads_past_the_fragment(self):
        self.tip_effect(self.LONG_FRAGMENT)
        # The model has no fragment, so hold the sensor down while the filament end is pulled back
        mmu = self.hh.mmu
        move_filament = mmu.move_filament

        def held(trace, dist, *args, **kwargs):
            if trace == 'Reverse homing off toolhead sensor':
                kwargs = dict(kwargs, homing_move=0, endstop_name=None)
                actual, _, measured, delta = move_filament(trace, dist, *args, **kwargs)
                return actual, False, measured, delta
            return move_filament(trace, dist, *args, **kwargs)

        unload_extruder = mmu._unload_extruder

        def covered(*args, **kwargs):
            self.hh.sensor('toolhead').set(True)
            mmu.move_filament = held
            return unload_extruder(*args, **kwargs)

        mmu._unload_extruder = covered
        self.unload()
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertTrue(any('Cut fragment covers toolhead sensor' in d for d in self.debug))

    def test_good_cut_passes_when_checking_the_sensor_ejects_the_filament(self):
        self.unit.p.toolhead_unload_safety_margin = 20. # Longer than the encoder step, so the exit move is validated
        self.limit_extruder_grip()
        self.test_good_cut_unloads_past_the_fragment()

    def test_good_cut_passes_with_the_filament_end_left_at_the_gears(self):
        self.LONG_FRAGMENT += 5. # Leaves the end 0.1mm inside the gears: too little travel for the encoder to see
        self.unit.p.toolhead_unload_safety_margin = 20.
        self.limit_extruder_grip()
        self.test_good_cut_unloads_past_the_fragment()


class TestEncoderCheck(UnloadTestCase):
    """Without toolhead sensors the parameter decides what the existing encoder check does."""
    PROFILE = 'ercf_vvd'
    DISABLE_SENSORS = ('extruder', 'toolhead')

    def setUp(self):
        super().setUp()
        move_filament = self.hh.mmu.move_filament

        def encoder_sees_nothing(trace_str, dist, *args, **kwargs):
            actual, homed, measured, delta = move_filament(trace_str, dist, *args, **kwargs)
            if trace_str == 'Unloading extruder':
                return actual, homed, 0., abs(actual)
            return actual, homed, measured, delta

        patcher = mock.patch.object(self.hh.mmu, 'move_filament', side_effect=encoder_sees_nothing)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_default_keeps_the_existing_warning(self):
        self.unload()
        self.assertIn(
            "Warning: Encoder not sensing any movement during final extruder retraction move\n"
            "Concluding filament either stuck in the extruder, tip forming erroneously completely "
            "ejected filament or filament was not fully loaded\n"
            "Will attempt to continue...",
            self.warnings)

    def test_pause_turns_it_into_an_error(self):
        self.set_level(2)
        self.unload()
        self.assertTrue(any('Encoder not sensing any movement' in e for e in self.hh.errors), self.hh.errors)


class TestEncoderCheckNearTheGears(UnloadTestCase):
    """Unsynced, the encoder can only see travel up to the gears"""
    PROFILE = 'ercf_vvd'
    DISABLE_SENSORS = ('extruder', 'toolhead')

    def test_good_cut_passes_with_the_filament_end_left_at_the_gears(self):
        self.set_level(2)
        self.unit.p.toolhead_unload_safety_margin = 20. # Longer than the encoder step
        self.hh.printer.lookup_object('gcode_macro _MMU_CUT_TIP_VARS').variables['pushback_length'] = 0
        self.tip_effect(36.) # Leaves the end 0.1mm inside the gears: too little travel for the encoder to see
        self.limit_extruder_grip()
        self.unload()
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_jam_10mm_inside_gears_pauses_before_bowden_unload(self):
        self.set_level(2)
        self.hh.printer.lookup_object('gcode_macro _MMU_CUT_TIP_VARS').variables['pushback_length'] = 0
        self.tip_effect(26.1) # 10mm of grip plus the default 10mm margin exceeds the 15mm step
        self.fil.jam(0, behind=self.fil._extruder_position(0) + 10.)
        self.unload()
        self.assertTrue(any('Encoder not sensing any movement' in e for e in self.hh.errors), self.hh.errors)
        self.assertNotIn('Unloading bowden tube', self.debug)


class TestOvershoot(UnloadTestCase):
    PROFILE = 'ercf_vvd'
    DISABLE_SENSORS = ('extruder', 'toolhead')

    def test_position_beyond_the_gears_adds_nothing_to_the_overshoot(self):
        mmu = self.hh.mmu
        mmu.reset_sync_gear_to_extruder(True, force_grip=True)
        mmu.drive().set_filament_position(-(self.unit.toolhead_wrapper.p.toolhead_extruder_to_nozzle + 10.))
        synced, overshoot, _ = mmu._unload_extruder(validate=False)
        self.assertTrue(synced)
        self.assertEqual(overshoot, self.unit.p.toolhead_unload_safety_margin)


class TestProportionalCheck(UnloadTestCase):
    """Without toolhead sensors a tension-sprung proportional buffer probes the extruder grip"""
    PROFILE = 'quattrobox_v2'
    SESSION_KWARGS = {'virtual_nfc': True}
    LOAD_CONFIG = 'toolhead_entry_tension_test=0'

    def setUp(self):
        super().setUp()
        move_filament = self.hh.mmu.move_filament
        prop = self.hh.sensor('filament_proportional')

        def extruder_still_grips(trace_str, dist, *args, **kwargs):
            result = move_filament(trace_str, dist, *args, **kwargs)
            if trace_str == 'Unloading extruder':
                prop.feed(prop.neutral_value()) # Synced unload relaxes the buffer
            elif trace_str.startswith('Proportional unload validation step'):
                prop.feed(prop._extreme_value())
            return result

        patcher = mock.patch.object(self.hh.mmu, 'move_filament', side_effect=extruder_still_grips)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_pause_reports_the_grip_without_promising_to_continue(self):
        self.set_level(2)
        self.unload()
        self.assertTrue(any('extruder is still gripping' in e for e in self.hh.errors), self.hh.errors)
        self.assertFalse([w for w in self.warnings if 'Will attempt to continue' in w], self.warnings)


class TestThreshold(UnloadTestCase):
    """The threshold rules, driven directly."""

    def check(self, actual, expected, cut_fragment, buffer_slack=0.):
        self.set_level(1)
        self.hh.mmu._check_unload_homing_distance('toolhead', actual, expected, cut_fragment, buffer_slack)
        return self.unload_warnings()

    def test_cut_fires_past_half_the_fragment(self):
        self.assertEqual(self.check(34.9, 30., 10.), [])
        self.assertEqual(len(self.check(35.1, 30., 10.)), 1)

    def test_tip_forming_uses_the_safety_margin(self):
        margin = self.unit.p.toolhead_unload_safety_margin
        self.assertEqual(self.check(30. + margin - 0.1, 30., 0.), [])
        self.assertEqual(len(self.check(30. + margin + 0.1, 30., 0.)), 1)

    def test_buffer_slack_that_hides_the_fragment_skips_the_check(self):
        self.assertEqual(self.check(40., 30., 10., buffer_slack=5.), [])
        self.assertTrue(any('sync-feedback buffer travel' in d for d in self.debug))

    def test_smaller_buffer_slack_still_checks(self):
        self.assertEqual(len(self.check(40., 30., 10., buffer_slack=4.)), 1)

    def test_tip_forming_adds_buffer_slack_to_the_margin(self):
        margin = self.unit.p.toolhead_unload_safety_margin
        self.assertEqual(self.check(30. + margin + 4., 30., 0., buffer_slack=5.), [])


if __name__ == '__main__':
    unittest.main()
