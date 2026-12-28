# Happy Hare test harness - load, unload and tool change.
#
# The core product function, and until now completely untested. A tool change is the whole
# machine working together: unload the current tool through the extruder and bowden back
# to its gate, select another gate, load that one forward to the nozzle.
#
# WHAT MAKES A FULL LOAD POSSIBLE HERE
#
#  - filament_compression is modelled after the extruder entry. BoxTurtle's
#    extruder_homing_endstop is filament_compression: the MMU pushes filament until it
#    meets the stationary extruder gears, then expands the buffer to the compression switch within its
#    configured max range. Without that sensor in the layout a load dies with "Failed to
#    reach extruder 'filament_compression' endstop".
#  - the shipped config/macros/*.cfg are loaded verbatim. An unload refuses to run without
#    _MMU_FORM_TIP ("Filament tip forming macro not found"). They are COPIED not rendered
#    by the installer (Makefile:148), so the harness reads them raw.
#  - the extruder is pre-heated. Otherwise HH auto-heats and reports it through log_error
#    (mmu_controller.py:2456), which lands in the error sentinel.
#
# GEOMETRY. park -100, entry -150, gate 0, extruder entry +700, BoxTurtle compression
# +710 (12mm maximum travel, 8mm centered sensor range), nozzle +740.
# A loaded filament sits at +768 - past the nozzle by toolhead_extruder_to_nozzle.
#
#   ./venv/bin/python -m unittest test.test_mmu_toolchange
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest

from test.hh import session
from test.hh.filament import SWITCH_HYSTERESIS

logging.getLogger().setLevel(logging.CRITICAL)

FILAMENT_POS_UNLOADED = 0
FILAMENT_POS_LOADED = 10
GATE_EMPTY = 0
GATE_AVAILABLE = 1
TIP_AT_GATE = -40.0         # past the entry switch: where a user's push leaves it
TOOL_UNKNOWN = -2


class ToolchangeTestCase(unittest.TestCase):
    # This suite exercises Box Turtle's real split exit/shared-exit geometry.
    PROFILE = 'boxturtle'
    PRELOAD_GATES = (0,)

    def setUp(self):
        self.hh = session(self.PROFILE)
        self.hh.boot()
        self.assertEqual(self.hh.errors, [], 'bootup was not clean')
        self.fil = self.hh.filament()
        for gate in self.PRELOAD_GATES:
            self.hh.place_filament(gate, position=TIP_AT_GATE)
            self.hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
        self.assertEqual(self.hh.errors, [], 'preload was not clean')
        self.hh.heat_extruder(220)

    def tearDown(self):
        self.hh.close()

    def nozzle(self):
        """Where a fully loaded filament tip sits."""
        return self.fil.layout['toolhead'] + 28.0


class TestKmsGeometry(ToolchangeTestCase):
    PROFILE = 'kms'

    def test_manual_contact_compresses_then_withdraws_without_extruder_grip(self):
        self.hh.mmu.select_gate(0)
        self.hh.place_filament(0,-20.)
        geometry = self.fil.buffers['unit0']
        self.hh.run_gcode('MMU_TEST_MOVE MOVE=720')
        self.assertAlmostEqual(self.fil.tip[0],700.)
        self.assertAlmostEqual(geometry['travel'][0],0.)
        self.hh.run_gcode('MMU_TEST_MOVE MOVE=10')
        self.assertAlmostEqual(self.fil.tip[0],700.)
        self.assertAlmostEqual(geometry['travel'][0],10.)
        self.assertFalse(self.hh.sensor('filament_tension').present)
        self.hh.run_gcode('MMU_TEST_MOVE MOVE=-20')
        self.assertAlmostEqual(self.fil.tip[0],690.)
        self.assertAlmostEqual(geometry['travel'][0],0.)
        self.assertAlmostEqual(geometry['excess'][0],0.)
        self.assertTrue(self.hh.sensor('filament_tension').present)
        self.assertEqual(self.hh.errors,[])

    def test_compression_home_uses_calibrated_gears_not_entry_sensor_offset(self):
        self.hh.calibrate()
        params = self.hh.mmu.mmu_unit(0).toolhead_wrapper.p
        self.assertAlmostEqual(params.toolhead_entry_to_extruder,8.9)
        gears = self.fil.layout['extruder_entry']
        self.assertEqual(self.fil._extruder_position(0),gears)
        self.assertAlmostEqual(self.fil.position('extruder'),gears-8.9)
        self.assertAlmostEqual(self.fil.layout['toolhead'],
            gears+params.toolhead_extruder_to_nozzle-params.toolhead_sensor_to_nozzle)
        records = []
        unsubscribe = self.hh.mmu.movement_telemetry.subscribe(records.append)
        self.addCleanup(unsubscribe)
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.errors,[])
        start = next(r for r in records if r['event']=='movement_start'
                     and r.get('label')=='Homing filament to extruder endstop')
        end = next(r for r in records if r['event']=='movement_outcome' and r['move_id']==start['move_id'])
        self.assertAlmostEqual(end['actual_mm'],30.5)


class TestLoad(ToolchangeTestCase):

    def test_load_reaches_the_nozzle(self):
        self.hh.mmu.select_gate(0)
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.assertGreater(self.fil.tip[0], self.fil.layout['extruder_entry'],
                           'filament should be past the extruder')
        self.assertEqual(self.hh.errors, [])

    def test_load_homes_to_the_extruder_via_compression(self):
        """
        The sequence, not just the endpoint: gate homing, then a bowden move that ends by
        homing onto the compression sensor at the extruder.
        """
        self.hh.mmu.select_gate(0)
        self.hh.run_gcode('MMU_LOAD')
        reasons = [r for _g, _d, r in self.fil.history]
        self.assertTrue(any('unit0:mmu_shared_exit' in r for r in reasons),
                        'never homed to the gate')
        self.assertTrue(any('filament_compression' in r for r in reasons),
                        'never homed to the extruder compression sensor')

    def test_compression_reverse_home_records_the_switch_release(self):
        records = []
        unsubscribe = self.hh.mmu.movement_telemetry.subscribe(records.append)
        self.addCleanup(unsubscribe)
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.errors, [])
        start = next(r for r in records if r['event']=='movement_start'
                     and r['label']=='Reverse homing off compression sensor')
        end = next(r for r in records if r['event']=='movement_outcome' and r['move_id']==start['move_id'])
        self.assertTrue(start['sensors'][start['endstop']])
        self.assertFalse(end['sensors'][start['endstop']])
        self.assertTrue(end['homed'])
        # No hysteresis unless /buffer gives one: the switch lets go as soon as the extruder draws on it
        self.assertEqual(SWITCH_HYSTERESIS, 0.)
        self.assertAlmostEqual(end['actual_mm'], 0., places=5)

    def test_buffer_switches_latch_until_the_hysteresis_is_returned(self):
        """A switch closes at its threshold and lets go the hysteresis its buffer was given inside it."""
        geometry = next(iter(self.fil.buffers.values()))
        geometry['contact'][0] = True
        self.fil._drive_mode = lambda gate: 'gear'
        for hysteresis in (1., 2.):
            geometry['hysteresis'] = hysteresis
            for suffix, threshold, direction in [('filament_compression',geometry['compression_travel'],-1),
                                                  ('filament_tension',geometry['tension_travel'],1)]:
                name = next(n for n in self.fil.sensor_names() if n.endswith(suffix))
                geometry['travel'][0] = threshold
                geometry['switch_state'][0].clear()
                self.assertTrue(self.fil._buffer_triggered(name,0))
                self.assertEqual(self.fil.trip_distance(0, direction*5,[name],sought=True),(name,0.))
                self.assertEqual(self.fil.trip_distance(0, direction*5,[name],sought=False),(name,hysteresis))
                geometry['travel'][0] = threshold+direction*hysteresis/2
                self.assertTrue(self.fil._buffer_triggered(name,0))
                geometry['travel'][0] = threshold+direction*hysteresis
                self.assertFalse(self.fil._buffer_triggered(name,0))
                self.assertFalse(self.fil._buffer_triggered(name,0))
                geometry['travel'][0] = threshold+direction*hysteresis/2
                self.assertFalse(self.fil._buffer_triggered(name,0))
                geometry['travel'][0] = threshold
                self.assertTrue(self.fil._buffer_triggered(name,0))

    def test_a_switch_lets_go_where_it_closed_unless_given_hysteresis(self):
        geometry = next(iter(self.fil.buffers.values()))
        geometry['contact'][0] = True
        self.assertEqual(geometry['hysteresis'], 0.)
        name = next(n for n in self.fil.sensor_names() if n.endswith('filament_compression'))
        geometry['travel'][0] = geometry['compression_travel']
        geometry['switch_state'][0].clear()
        self.assertTrue(self.fil._buffer_triggered(name,0))
        geometry['travel'][0] = geometry['compression_travel'] - 0.01
        self.assertFalse(self.fil._buffer_triggered(name,0))

    def test_compression_home_includes_buffer_travel(self):
        """Compression trips after the tip reaches the extruder plus the centered compression threshold."""
        self.hh.mmu.select_gate(0)
        self.hh.run_gcode('MMU_LOAD')
        moves = [d for _g, d, reason in self.fil.history
                 if 'homing -> unit0:filament_compression' in reason]
        buffer = self.hh.mmu.mmu_machine.units[0].buffer
        expected = (self.fil._extruder_position(0)
                    + (buffer.buffer_maxrange + buffer.buffer_range) / 2
                    - self.fil.layout['mmu_shared_exit'])
        self.assertTrue(moves)
        # Loading immediately reverse-homes off compression with the extruder; that
        # second transition includes any hysteresis the simulated switch was given.
        self.assertAlmostEqual(max(moves), expected, places=3)

    def test_paced_load_shows_all_three_buffer_states(self):
        """The console pacer exposes tension, neutral and compression while loading."""
        seen = set()
        self.hh.set_pacing(1.)
        self.hh.printer.harness_pace_observer = lambda: seen.add((
            self.hh.sensor('filament_tension').present,
            self.hh.sensor('filament_compression').present,
        ))
        self.addCleanup(setattr, self.hh.printer, 'harness_pace_observer', None)
        self.hh.mmu.select_gate(0)
        self.hh.run_gcode('MMU_LOAD')
        self.assertTrue({(True, False), (False, False), (False, True)} <= seen)

    def test_bowden_distance_is_travelled(self):
        """Gate (0) to extruder (+700) really is covered, not skipped."""
        self.hh.mmu.select_gate(0)
        before = self.fil.tip[0]
        self.hh.run_gcode('MMU_LOAD')
        self.assertGreater(self.fil.tip[0] - before,
                           self.fil.layout['extruder_entry'] - before - 1.0)

    def test_load_is_tool_driven_not_gate_driven(self):
        """
        MMU_LOAD loads the CURRENT TOOL's gate, not whichever gate happens to be
        selected: selecting gate 3 and then loading re-selects gate 0, because tool 0
        maps there through the TTG map. Worth pinning - the opposite is the natural
        assumption, and it silently loads a different gate than you asked for.

        To refuse an empty gate, address it by TOOL - see
        TestToolChange.test_changing_to_an_empty_gate_is_refused.
        """
        self.hh.mmu.select_gate(3)
        self.assertEqual(self.hh.mmu.gate_selected, 3)
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.mmu.gate_selected, 0,
                         'MMU_LOAD should follow the tool, not the selected gate')
        self.assertEqual(self.hh.errors, [])

    def test_bowden_length_is_auto_calibrated_on_first_load(self):
        """
        With no calibrated bowden length, the first load measures it from the gate
        sensor. Pinned because it means the first load takes a different path from
        every later one.
        """
        self.hh.mmu.select_gate(0)
        self.hh.run_gcode('MMU_LOAD')
        self.assertIn('calibrat', ' '.join(self.hh.console).lower())

    def test_gate_stays_available_after_loading(self):
        self.hh.mmu.select_gate(0)
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.mmu.gate_status[0], GATE_AVAILABLE)


class TestUnload(ToolchangeTestCase):

    def setUp(self):
        super().setUp()
        self.hh.mmu.select_gate(0)
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_LOADED)

    def test_unload_returns_filament_to_the_park_position(self):
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        park = (self.fil.layout['mmu_shared_exit']
                + self.hh.mmu.mmu_unit(0).p.gate_parking_distance)
        self.assertAlmostEqual(self.fil.tip[0], park, places=1)
        self.assertEqual(self.hh.errors, [])

    def test_full_unload_preserves_explicit_bowden_helper_length(self):
        requests = []
        original_unload_bowden = self.hh.mmu._unload_bowden

        def record_unload_bowden(length=None, *args, **kwargs):
            requests.append(length)
            return original_unload_bowden(length, *args, **kwargs)

        self.hh.mmu._unload_bowden = record_unload_bowden
        self.hh.run_gcode('MMU_UNLOAD')

        self.assertEqual(requests, [
            self.hh.mmu.mmu_unit().calibrator.get_bowden_length(),
        ])
        self.assertEqual(self.hh.errors, [])

    def test_unload_clears_the_path_sensors(self):
        """
        Everything downstream of the gate goes clear. The ENTRY switch does not, and must
        not: an unload parks the filament, and a parked filament is still gripped by the
        gear and still runs back through that switch to its spool. Only MMU_EJECT (or the
        user) clears it.
        """
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertFalse(self.hh.sensor('unit0:mmu_shared_exit').present)
        self.assertTrue(self.hh.sensor('mmu_entry_0').present)

    def test_unload_names_the_gate_it_is_unloading(self):
        """
        unload_sequence's banner used to be a bare "Unloading filament..." with no way to
        tell which lane it referred to on a multi-gate machine. Named like preload and
        eject now. Still info level - it is progress, not an outcome.
        """
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_UNLOAD')
        banners = [l for l in self.hh.console[at:] if l.lower().startswith('unloading')]
        self.assertEqual(banners, ['Unloading gate 0...'])

    def test_load_names_the_gate_it_is_loading(self):
        """The other half of the pair - load_sequence's banner, same shape."""
        self.hh.run_gcode('MMU_UNLOAD')
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_LOAD')
        banners = [l for l in self.hh.console[at:] if l.lower().startswith('loading')]
        self.assertEqual(banners, ['Loading gate 0...'])

    def test_load_unload_is_a_round_trip(self):
        """The whole point: a cycle must leave the machine where it started."""
        start = (self.fil.layout['mmu_shared_exit']
                 + self.hh.mmu.mmu_unit(0).p.gate_parking_distance)
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertAlmostEqual(self.fil.tip[0], start, places=1)
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertAlmostEqual(self.fil.tip[0], start, places=1)
        self.assertEqual(self.hh.errors, [])

    def test_tip_forming_macro_is_invoked(self):
        """
        An unload forms a tip first. HH refuses outright if _MMU_FORM_TIP is missing, so
        assert the macro is actually present - it is only there because the harness loads
        the shipped macro files.
        """
        self.assertIn('gcode_macro _MMU_FORM_TIP', self.hh.printer.objects)

    def test_empty_tip_forming_macro_skips_tip_forming(self):
        """
        menuconfig's slicer-only tip forming choice renders form_tip_macro empty. Out of a
        print HH still owns the tip, and with no macro an unload must just go ahead without
        one - as an empty purge_macro skips purging - not fail looking up macro ''.
        """
        self.hh.mmu.p.form_tip_macro = ''
        at = len(self.hh.console)
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertNotIn('Forming tip...', self.hh.console[at:])


class TestUnloadSequenceMacro(ToolchangeTestCase):
    """gcode_unload_sequence: 1 runs the shipped _MMU_UNLOAD_SEQUENCE and its step commands"""
    PROFILE = '3ms'

    def test_full_unload_through_the_sequence_macro(self):
        self.hh.mmu.select_gate(0)
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.hh.mmu.p.gcode_unload_sequence = 1
        self.hh.printer.harness_macro_effects['_MMU_UNLOAD_SEQUENCE'] = lambda m, g: m.run_body(g)
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)


class TestUnloadSequenceMacroParking(ToolchangeTestCase):
    """The sequence macro must park where the built-in unload does, bowden included"""

    def setUp(self):
        self.hh = session(self.PROFILE)
        self.hh.boot(calibrate=True)
        self.fil = self.hh.filament()
        self.hh.place_filament(0, position=TIP_AT_GATE)
        self.hh.run_gcode('MMU_PRELOAD GATE=0')
        self.hh.heat_extruder(220)
        self.hh.mmu.select_gate(0)

    def _unload_moves(self):
        start = len(self.fil.history)
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        return [(round(delta, 1), reason) for _, delta, reason in self.fil.history[start:]]

    def test_macro_unloads_like_the_built_in_sequence(self):
        self.hh.run_gcode('MMU_LOAD')
        built_in = self._unload_moves()
        built_in_park = self.fil.tip[0]

        self.hh.run_gcode('MMU_LOAD')
        self.hh.mmu.p.gcode_unload_sequence = 1
        self.hh.printer.harness_macro_effects['_MMU_UNLOAD_SEQUENCE'] = lambda m, g: m.run_body(g)
        self.assertEqual(self._unload_moves(), built_in)
        self.assertAlmostEqual(self.fil.tip[0], built_in_park, places=1)

    def test_an_aborted_macro_leaves_no_offset_for_a_later_step(self):
        self.hh.run_gcode('MMU_LOAD')
        self.hh.mmu.p.gcode_unload_sequence = 1
        gcode = self.hh.printer.lookup_object('gcode')

        def abort_after_toolhead(macro, gcmd):
            gcode.run_script_from_command('_MMU_STEP_UNLOAD_TOOLHEAD')
            self.assertGreater(self.hh.mmu.step_unload_overshoot, 0.)
            raise gcmd.error("simulated macro failure")

        self.hh.printer.harness_macro_effects['_MMU_UNLOAD_SEQUENCE'] = abort_after_toolhead
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertNotEqual(self.hh.errors, [])

        self.hh.mmu.p.gcode_unload_sequence = 0
        del self.hh.gcode.errors[:]
        self.hh.run_gcode('MMU_RECOVER')
        self.hh.run_gcode('MMU_UNLOAD')
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.hh.mmu.step_unload_overshoot, 0.)
        self.assertEqual(self.hh.mmu.step_unload_homing_buffer, 0.)


class TestToolChange(ToolchangeTestCase):
    PRELOAD_GATES = (0, 1, 2)

    def test_change_to_a_tool_loads_that_gate(self):
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        self.assertEqual(self.hh.mmu.tool_selected, 0)
        self.assertEqual(self.hh.mmu.gate_selected, 0)
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.assertEqual(self.hh.errors, [])

    def test_swapping_tools_unloads_the_old_and_loads_the_new(self):
        """
        The complete cycle. Gate 0's filament must come all the way back to its park
        position while gate 2's goes to the nozzle - that is what a tool change IS.
        """
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        self.assertGreater(self.fil.tip[0], self.fil.layout['extruder_entry'])

        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=2')
        self.assertEqual(self.hh.mmu.tool_selected, 2)
        self.assertEqual(self.hh.mmu.gate_selected, 2)
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        park = (self.fil.layout['mmu_shared_exit']
                + self.hh.mmu.mmu_unit(0).p.gate_parking_distance)
        self.assertAlmostEqual(self.fil.tip[0], park, places=1)
        self.assertGreater(self.fil.tip[2], self.fil.layout['extruder_entry'])
        self.assertEqual(self.hh.errors, [])

    def test_only_one_gate_is_loaded_at_a_time(self):
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        loaded = [g for g in range(self.hh.mmu.num_gates)
                  if self.fil.tip[g] > self.fil.layout['extruder_entry']]
        self.assertEqual(loaded, [1])

    def test_changing_to_the_same_tool_is_a_no_op(self):
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        moves = len(self.fil.history)
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.hh.mmu.tool_selected, 1)
        self.assertEqual(len(self.fil.history), moves,
                         'reselecting the loaded tool should move no filament')
        self.assertEqual(self.hh.errors, [])

    def test_tx_macros_exist_but_their_bodies_do_not_run(self):
        """
        A HARNESS LIMITATION, pinned so nobody assumes T1 is covered.

        The shipped macros are loaded, so [gcode_macro T1] exists and HH's "macro not
        found" checks pass. But the fake gcode_macro records a call and does NOT render or
        execute the macro BODY - doing so would mean evaluating ~2000 lines of Jinja
        against live printer state. So T1 changes nothing.

        Consequence: anything driven purely by a macro body - Tx, the print start/end
        sequences, park/cut/purge - is NOT covered. Address the underlying command
        (MMU_CHANGE_TOOL) to test the real behavior.
        """
        self.assertIn('gcode_macro T1', self.hh.printer.objects)
        before = self.hh.mmu.tool_selected
        self.hh.run_gcode('T1')
        self.assertEqual(self.hh.mmu.tool_selected, before,
                         'if this now changes, macro bodies execute and this test and '
                         'the README coverage map should be updated')

    def test_a_sequence_of_changes_stays_consistent(self):
        """
        Three changes in a row. Catches state that leaks between operations - the kind of
        thing that only shows up on the second or third toolchange of a print.
        """
        for tool in (0, 2, 1):
            with self.subTest(tool=tool):
                self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=%d' % tool)
                self.assertEqual(self.hh.mmu.tool_selected, tool)
                self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_LOADED)
                loaded = [g for g in range(self.hh.mmu.num_gates)
                          if self.fil.tip[g] > self.fil.layout['extruder_entry']]
                self.assertEqual(loaded, [tool])
        self.assertEqual(self.hh.errors, [])

    def test_changing_to_an_empty_gate_is_refused(self):
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=3')     # gate 3 never preloaded
        self.assertTrue(self.hh.errors)
        self.assertNotEqual(self.hh.mmu.filament_pos, FILAMENT_POS_LOADED)


class TestStateTracking(ToolchangeTestCase):
    PRELOAD_GATES = (0, 1)

    def test_filament_pos_progresses_through_the_state_machine(self):
        """
        filament_pos is HH's own belief about where the filament is. It must track the
        physical model, not drift from it.
        """
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)

    def test_tool_and_gate_track_each_other(self):
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.hh.mmu.tool_selected, 1)
        self.assertEqual(self.hh.mmu.gate_selected, 1)

    def test_status_reports_a_loaded_tool(self):
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        status = self.hh.mmu.get_status(self.hh.reactor.monotonic())
        self.assertEqual(status['tool'], 0)
        self.assertEqual(status['gate'], 0)
        self.assertEqual(status['filament'], 'Loaded')


class TestPreloadWhilePaused(ToolchangeTestCase):
    """
    Preloading during an ACTIVE print is not supported - it would stall extruder movement
    and show up in the part. Pause -> preload -> resume is the realistic way to refill a
    lane mid-job, and it is a different predicate: is_printing() is "printing AND NOT
    paused" (mmu_print_state_machine.py:247), so a paused machine gets past
    check_if_printing, while is_in_print() - "printing OR paused" - is what
    mmu_preload.py's finally uses to hand the selector back.

    Only works on a machine that can crossload (mmu_unit.py:136), since the printing
    gate's filament is still loaded. BoxTurtle's VirtualSelector can.
    """

    def setUp(self):
        super().setUp()
        self.hh.mmu.select_gate(0)
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.hh.mmu.psm.set_print_state('paused', call_macro=False)

    def test_preload_is_allowed_while_paused(self):
        self.hh.place_filament(2, position=TIP_AT_GATE)
        self.hh.run_gcode('MMU_PRELOAD GATE=2')
        self.assertEqual(self.hh.mmu.gate_status[2], GATE_AVAILABLE)
        self.assertEqual(self.hh.errors, [])

    def test_the_printing_gate_is_handed_back(self):
        """The is_in_print() branch in mmu_preload.py's finally - resume must find gate 0."""
        self.hh.place_filament(2, position=TIP_AT_GATE)
        self.hh.run_gcode('MMU_PRELOAD GATE=2')
        self.assertEqual(self.hh.mmu.gate_selected, 0)
        self.assertEqual(self.hh.errors, [])

    def test_the_printing_gates_filament_pos_survives(self):
        """
        filament_pos is machine-wide, not per gate. A crossload preload of gate 2 ends by
        parking, which sets FILAMENT_POS_UNLOADED, so mmu_preload.py's finally has to hand
        back the STATE along with the selector. Without that a pause -> preload -> resume
        left HH believing nothing was loaded while gate 0's filament was still in the
        extruder - which is the state a resume then acts on.
        """
        self.hh.place_filament(2, position=TIP_AT_GATE)
        self.hh.run_gcode('MMU_PRELOAD GATE=2')
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.assertEqual(self.hh.errors, [])

    def test_a_failed_preload_still_hands_the_state_back(self):
        """
        The restore lives in a finally, so it must survive the preload failing - an empty
        gate 2 must not leave the printing gate looking unloaded either.
        """
        self.hh.place_filament(2, position=-100000.0)
        self.hh.run_gcode('MMU_PRELOAD GATE=2')
        self.assertEqual(self.hh.mmu.gate_status[2], GATE_EMPTY)
        self.assertEqual(self.hh.mmu.gate_selected, 0)
        self.assertEqual(self.hh.mmu.filament_pos, FILAMENT_POS_LOADED)

    def test_preload_is_refused_while_actively_printing(self):
        self.hh.mmu.psm.set_print_state('printing', call_macro=False)
        self.hh.place_filament(2, position=TIP_AT_GATE)
        self.hh.run_gcode('MMU_PRELOAD GATE=2')
        self.assertIn('printing', ' '.join(self.hh.errors).lower())
        self.assertEqual(self.hh.mmu.gate_selected, 0)


class TestWaitForTemp(ToolchangeTestCase):
    PRELOAD_GATES = ()

    def test_missing_fan_warning_names_the_user_setting(self):
        # The stub printer has no [fan]
        self.hh.printer.harness_macro_effects['_WAIT_FOR_TEMP'] = (
            lambda macro, gcmd: macro.run_body(gcmd))
        tip_vars = self.hh.printer.lookup_object('gcode_macro _MMU_FORM_TIP_VARS')
        tip_vars.variables = dict(tip_vars.variables, toolchange_fan_assist=True, toolchange_temp=200)
        self.hh.run_gcode('_WAIT_FOR_TEMP')
        self.assertTrue(any("Ignoring 'variable_toolchange_fan_assist' option" in e.replace('\xa0', ' ')
                            for e in self.hh.errors), self.hh.errors)


if __name__ == '__main__':
    unittest.main()
