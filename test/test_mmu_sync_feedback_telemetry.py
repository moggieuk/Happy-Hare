# Happy Hare: the sync controller's updates are kept in memory and put in the motion telemetry stream.
# This file may be distributed under the terms of the GNU GPLv3 license.

import json
import os
import math
import unittest
from unittest.mock import MagicMock, patch

from test.hh import session


class TestSyncFeedbackTelemetry(unittest.TestCase):
    def setUp(self):
        self.hh = session('emu')
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True, selected_gate=0)
        self.assertEqual(self.hh.errors, [])
        self.mmu = self.hh.mmu
        self.sf = self.mmu.mmu_unit(0).sync_feedback
        self.sf.p.sync_feedback_enabled = True
        self.sf.active = True
        self.telemetry = self.mmu.movement_telemetry
        from extras.mmu.telemetry.capture import TelemetryCapture
        from extras.mmu.unit.mmu_sync_feedback import TELEMETRY_COLUMNS, TELEMETRY_HISTORY
        self.Capture, self.columns, self.limit = TelemetryCapture, TELEMETRY_COLUMNS, TELEMETRY_HISTORY

    def capture(self, **kwargs):
        capture = self.Capture(self.mmu, **kwargs)
        self.addCleanup(capture.close)
        return capture

    def reset(self, hard=True):
        self.sf._reset_controller(self.mmu.reactor.monotonic(), hard_reset=hard)

    def tick(self, move=2.0, state=0.1):
        self.sf._do_update(self.mmu.reactor.monotonic(), move, state)

    def value(self, numbers, name):
        return numbers[self.columns.index(name)]

    def test_an_update_with_nothing_listening_is_kept_in_memory_and_reads_no_state(self):
        self.assertEqual(self.telemetry.listeners, [])
        with patch.object(self.telemetry, 'sync_feedback') as sent, \
                patch('extras.mmu.telemetry.capture.ReplayState.__call__', side_effect=AssertionError('state read')):
            self.reset()
            self.tick()
            self.tick()
        sent.assert_not_called()
        history = self.sf.telemetry_history()
        self.assertEqual(len(history['rows']), 3)  # The reset's own update, then two more
        self.assertEqual(history['columns'], list(self.columns))
        self.assertEqual(history['unit'], self.mmu.mmu_unit(0).name)
        self.assertEqual([len(row) for row in history['rows']], [2 + len(self.columns)] * 3)
        self.assertEqual(history['rows'][1][1], 0)  # The gate
        self.assertEqual(self.value(history['rows'][1][2:], 'd_mm'), 2.0)
        self.assertEqual(self.value(history['rows'][1][2:], 'sensor'), 0.1)

    def test_an_update_is_one_record_with_no_state_read_or_delta(self):
        capture = self.capture()
        self.reset()
        before = capture.sequence
        with patch.object(capture, '_read', side_effect=AssertionError('state read')):
            self.tick()
        self.assertEqual(capture.sequence, before + 1)
        record = capture.records[-1]
        self.assertEqual(record['event'], 'sync_feedback')
        self.assertEqual(record['unit'], self.mmu.mmu_unit(0).name)
        self.assertEqual(record['gate'], 0)
        self.assertEqual(len(record['v']), len(self.columns))
        self.assertEqual(self.value(record['v'], 'd_mm'), 2.0)
        for name in ('rd_current', 'rd_tuned', 'rd_target', 'rd_ref', 'x_est', 'c_est', 'relief_headroom'):
            self.assertIsNotNone(self.value(record['v'], name), name)
        self.assertFalse([r for r in capture.records if r['event'] == 'state_delta' and r['sequence'] > before])

    def test_a_reset_is_recorded_before_its_update_and_says_what_the_run_started_with(self):
        capture = self.capture()
        self.reset()
        kinds = [record['event'] for record in capture.records]
        self.assertEqual(kinds[-2:], ['sync_feedback_reset', 'sync_feedback'])
        said = capture.records[-2]
        self.assertTrue(said['hard'])
        self.assertEqual(said['gate'], 0)
        self.assertEqual(said['tool'], self.mmu.tool_selected)
        self.assertEqual(said['columns'], list(self.columns))
        self.assertEqual(said['rd_start'], round(self.mmu.mmu_unit(0).calibrator.get_gear_rd(), 4))
        self.assertEqual(said['flowguard_max_relief'], self.sf.p.flowguard_max_relief)
        for name in ('sensor_type', 'twolevel_active', 'buffer_range_mm', 'buffer_max_range_mm'):
            self.assertIn(name, said)
        self.reset(hard=False)
        self.assertFalse(capture.records[-2]['hard'])

    def test_a_trip_an_autotune_and_a_note_are_carried_only_by_the_update_that_has_them(self):
        capture = self.capture()
        self.reset()
        self.tick()
        self.assertFalse({'trigger', 'reason', 'autotune', 'rd_note'} & set(capture.records[-1]))
        status = self.sf.ctrl.update(self.mmu.reactor.monotonic(), 2.0, 0.1)
        status['output']['flowguard'].update(trigger='clog', reason='why')
        status['output']['autotune'] = dict(rd=20.1234567, note='tuned', save=True)
        status['output']['rd_note'] = 'snapped'
        self.sf._telemetry_update(status, True, tripped=True)
        record = capture.records[-1]
        self.assertEqual((record['trigger'], record['reason'], record['rd_note']), ('clog', 'why', 'snapped'))
        self.assertEqual(record['autotune'], dict(rd=20.1235, note='tuned', save=True))
        marks = self.sf.telemetry_history()['marks']
        self.assertEqual(marks, [dict(autotune=record['autotune'], rd_note='snapped', trigger='clog', reason='why',
                                      row=2)])

    def test_a_number_that_is_not_finite_is_sent_as_null(self):
        capture = self.capture()
        self.reset()
        status = self.sf.ctrl.update(self.mmu.reactor.monotonic(), 2.0, 0.1)
        status['output'].update(rd_target=math.nan, x_est=math.inf)
        self.sf._telemetry_update(status, False)
        record = capture.records[-1]
        self.assertIsNone(self.value(record['v'], 'rd_target'))
        self.assertIsNone(self.value(record['v'], 'x_est'))
        json.dumps(capture.read()['records'], allow_nan=False)  # As Moonraker's recorder writes them

    def test_a_new_consumer_is_given_what_was_kept_in_its_baseline(self):
        self.reset()
        self.tick()
        self.tick()
        capture = self.capture()
        header = capture.read()['records'][0]
        self.assertEqual(header['event'], 'session')
        kept, = header['sync_feedback_history']
        self.assertEqual(len(kept['rows']), 3)
        self.assertEqual(kept['resets'][0]['row'], 0)
        self.assertTrue(kept['resets'][0]['hard'])
        json.dumps(header, allow_nan=False)

    def test_the_baseline_holds_what_came_before_it_and_the_records_what_came_after(self):
        self.reset()
        capture = self.capture()
        self.tick()
        self.tick()
        batch = capture.read()['records']
        self.assertEqual(len(batch[0]['sync_feedback_history'][0]['rows']), 1)
        self.assertEqual([r['event'] for r in batch[1:]], ['sync_feedback', 'sync_feedback'])
        # Acknowledged records fold into the baseline: a consumer that starts again is not told them twice
        capture.fold_through(batch[1]['sequence'])
        again = capture.read()['records']
        self.assertEqual(len(again[0]['sync_feedback_history'][0]['rows']), 2)
        self.assertEqual([r['event'] for r in again[1:]], ['sync_feedback'])
        # And one that asks only for where things are now is told it all in the baseline
        current = capture.read(history='current')['records']
        self.assertEqual(len(current), 1)
        self.assertEqual(len(current[0]['sync_feedback_history'][0]['rows']), 3)

    def test_the_history_is_bounded_and_keeps_the_reset_of_the_run_it_begins_in(self):
        self.reset()
        status = self.sf.ctrl.update(self.mmu.reactor.monotonic(), 2.0, 0.1)
        for _ in range(self.limit + 10):
            self.sf._telemetry_update(status, False)
        kept = self.sf.telemetry_history()
        self.assertEqual(len(kept['rows']), self.limit)
        self.assertEqual([reset['row'] for reset in kept['resets']], [0])

    def test_flowguard_turned_off_between_updates_is_recorded(self):
        capture = self.capture()
        self.sf.p.flowguard_enabled = True
        self.sf.activate_flowguard(self.mmu.reactor.monotonic())
        self.assertTrue(self.sf.flowguard_active)
        self.sf.deactivate_flowguard(self.mmu.reactor.monotonic())
        record = capture.records[-1]
        self.assertEqual((record['event'], record['active'], record['gate']), ('flowguard', False, 0))

    def arm(self):
        self.sf.p.flowguard_enabled = True
        self.sf.activate_flowguard(self.mmu.reactor.monotonic())

    def kinds(self, capture):
        return [r['event'] for r in capture.records if r['event'].startswith(('sync_feedback', 'flowguard'))]

    def test_flowguard_turned_on_with_the_gear_unsynced_does_not_start_the_controller(self):
        # Nothing is loaded before a print's first load and after its last unload, and each was a reset
        self.assertTrue(self.mmu.mmu_unit(0).has_buffer())
        self.sf.active = False
        capture = self.capture()
        with patch.object(self.sf.ctrl, 'reset', wraps=self.sf.ctrl.reset) as restarted:
            self.arm()
        self.assertTrue(self.sf.flowguard_active)
        restarted.assert_not_called()
        self.assertEqual(self.kinds(capture), ['flowguard'])
        self.assertIsNone(self.sf.telemetry_history())

    def test_flowguard_turned_on_before_any_extrusion_rereads_the_sensor_within_the_same_run(self):
        # Every load in a print was two resets a second apart: the gear synced, then FlowGuard turned on
        capture = self.capture()
        self.reset()
        with patch.object(self.sf, '_get_sensor_state', return_value=0.5), \
                patch.object(self.sf.ctrl, 'reset', wraps=self.sf.ctrl.reset) as restarted:
            self.arm()
        self.assertEqual(self.kinds(capture), ['sync_feedback_reset', 'sync_feedback', 'sync_feedback', 'flowguard'])
        self.assertEqual(restarted.call_count, 1)           # The controller itself was still started again
        self.assertFalse(restarted.call_args.kwargs['hard_reset'])
        self.assertEqual(self.sf.estimated_state, 0.5)
        self.assertEqual(self.value(capture.records[-2]['v'], 'sensor'), 0.5)
        history = self.sf.telemetry_history()
        self.assertEqual(len(history['rows']), 2)
        self.assertEqual([(r['row'], r['hard']) for r in history['resets']], [(0, True)])

    def test_flowguard_turned_on_again_after_extrusion_is_a_new_run(self):
        capture = self.capture()
        self.reset()
        self.arm()
        self.tick()
        self.sf.deactivate_flowguard(self.mmu.reactor.monotonic())
        self.arm()
        resets = [r['hard'] for r in capture.records if r['event'] == 'sync_feedback_reset']
        self.assertEqual(resets, [True, False])
        history = self.sf.telemetry_history()
        self.assertEqual([(r['row'], r['hard']) for r in history['resets']], [(0, True), (3, False)])
        # And once more with nothing extruded since: no third
        self.sf.deactivate_flowguard(self.mmu.reactor.monotonic())
        self.arm()
        self.assertEqual(len([r for r in capture.records if r['event'] == 'sync_feedback_reset']), 2)

    def test_the_reset_command_with_the_gear_unsynced_resets_nothing_and_says_so(self):
        self.sf.active = False
        capture = self.capture()
        with patch.object(self.mmu, 'log_always') as said:
            self.hh.run_gcode('MMU_SYNC_FEEDBACK RESET=1')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.kinds(capture), [])
        self.assertIsNone(self.sf.telemetry_history())
        self.assertEqual([call.args[0] for call in said.call_args_list],
                         ['Sync feedback is not active (gear not synced to extruder) so there is nothing to reset'])
        self.sf.active = True
        self.hh.run_gcode('MMU_SYNC_FEEDBACK RESET=1')
        self.assertEqual(self.kinds(capture), ['sync_feedback_reset', 'sync_feedback'])
        self.assertTrue(capture.records[-2]['hard'])

    def test_the_gear_unsynced_with_the_feature_switched_off_is_no_longer_active(self):
        # Switched off while synced, then unsynced: switched on again with RESET=1 there is still
        # nothing to reset, and the next sync is the start that is recorded
        capture = self.capture()
        self.hh.run_gcode('MMU_SYNC_FEEDBACK ENABLE=0')
        self.sf._handle_mmu_unsynced()
        self.assertFalse(self.sf.active)
        self.hh.run_gcode('MMU_SYNC_FEEDBACK ENABLE=1 RESET=1')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(self.kinds(capture), [])
        self.sf._handle_mmu_synced()
        self.assertEqual(self.kinds(capture)[:1], ['sync_feedback_reset'])
        self.assertTrue(capture.records[-len(self.kinds(capture))]['hard'])

    def test_the_update_that_trips_is_recorded_before_the_pause_it_causes(self):
        # Handling a trip pauses the print, which may not return until it is resumed (the
        # simulator showed the tripping update missing from the stream)
        capture = self.capture()
        self.sf.p.flowguard_enabled = True
        self.reset()
        self.sf.activate_flowguard(self.mmu.reactor.monotonic())
        status = self.sf.ctrl.update(self.mmu.reactor.monotonic(), 2.0, 0.1)
        status['output']['flowguard'].update(trigger='clog', reason='why', active=True)
        seen = []
        with patch.object(self.sf, 'get_active_sensors', side_effect=lambda: seen.append(dict(capture.records[-1]))
                          or (False, False, False)), \
                patch.object(self.mmu.sensor_manager, 'get_sensor_obj', return_value=None):
            self.sf._process_status(self.mmu.reactor.monotonic(), status)
        self.assertEqual((seen[0]['event'], seen[0].get('trigger')), ('sync_feedback', 'clog'))
        self.assertTrue(self.value(seen[0]['v'], 'active'))
        self.assertEqual(len([r for r in capture.records if r.get('trigger')]), 1)

    def test_the_update_that_trips_carries_the_flow_rate_of_its_own_rotation_distances(self):
        # It is recorded ahead of the pause, which used to be ahead of where these are worked out
        capture = self.capture()
        self.sf.p.flowguard_enabled = True
        self.reset()
        self.sf.activate_flowguard(self.mmu.reactor.monotonic())
        self.sf.flow_rate, self.sf.rd_correction, self.sf._rd_start = 100., 0., 4.
        status = self.sf.ctrl.update(self.mmu.reactor.monotonic(), 2.0, 0.1)
        status['output'].update(rd_current=6., rd_tuned=5.)
        status['output']['flowguard'].update(trigger='clog', reason='why', active=True)
        with patch.object(self.sf, 'get_active_sensors', return_value=(False, False, False)), \
                patch.object(self.mmu.sensor_manager, 'get_sensor_obj', return_value=None), \
                patch.object(self.mmu.sensor_manager, 'has_sensor', return_value=True):
            self.sf._process_status(self.mmu.reactor.monotonic(), status)
        tripped, = [r for r in capture.records if r.get('trigger')]
        self.assertEqual(self.value(tripped['v'], 'flow_rate'), 83.33)
        self.assertEqual(self.value(tripped['v'], 'rd_correction'), 25.)

    def test_updates_whose_reset_record_has_expired_are_still_described_to_a_new_consumer(self):
        # A consumer that stops acknowledging: the reset goes, and every update after it is still to be sent
        capture = self.capture(limit=8)
        self.reset()                    # The reset record and its own update
        for _ in range(7):
            self.tick()
        self.assertEqual([r['event'] for r in capture.records], ['sync_feedback'] * 8)
        batch = capture.read()['records']
        kept, = batch[0]['sync_feedback_history']
        self.assertEqual(kept['rows'], [])
        self.assertEqual(kept['columns'], list(self.columns))
        reset, = kept['resets']
        self.assertEqual((reset['row'], reset['hard'], reset['columns']), (0, True, list(self.columns)))
        self.assertEqual(len(batch), 9)
        json.dumps(batch[0], allow_nan=False)
        # Once its first update has gone into the history too, that says it, and only once
        self.tick()
        kept, = capture.read()['records'][0]['sync_feedback_history']
        self.assertEqual((len(kept['rows']), [r['row'] for r in kept['resets']]), (1, [0]))

    def test_a_later_run_whose_reset_record_has_expired_is_described_after_the_rows_before_it(self):
        self.reset()
        self.tick()
        capture = self.capture(limit=4)
        self.reset(hard=False)          # A second run: its reset record, then its own update
        self.tick()
        self.tick()
        # The reset is still among the records: they describe the run, and the history does not
        kept, = capture.read()['records'][0]['sync_feedback_history']
        self.assertEqual((len(kept['rows']), [r['row'] for r in kept['resets']]), (2, [0]))
        self.tick()
        self.assertEqual([r['event'] for r in capture.records], ['sync_feedback'] * 4)
        kept, = capture.read()['records'][0]['sync_feedback_history']
        self.assertEqual(len(kept['rows']), 2)
        self.assertEqual([(r['row'], r['hard']) for r in kept['resets']], [(0, True), (2, False)])

    def trip(self, trigger='clog'):
        """A trip that FlowGuard handles: the sensor it is assigned to is told, as when it pauses the print."""
        self.sf.p.flowguard_enabled = True
        self.reset()
        self.sf.activate_flowguard(self.mmu.reactor.monotonic())
        status = self.sf.ctrl.update(self.mmu.reactor.monotonic(), 2.0, 0.1)
        status['output']['flowguard'].update(trigger=trigger, reason='why', active=True)
        sensor = MagicMock()
        sensor.runout_helper.sensor_enabled = True
        with patch.object(self.mmu.sensor_manager, 'get_sensor_obj', return_value=sensor):
            self.sf._process_status(self.mmu.reactor.monotonic(), status)
        sensor.runout_helper.note_clog_tangle.assert_called_once_with(trigger)

    def flowguard(self):
        return self.mmu.get_status(self.mmu.reactor.monotonic())['flowguard']

    def test_what_tripped_is_reported_while_the_print_is_paused_and_not_once_it_resumes(self):
        # The controller forgets a trip at its next update, so a dial read Off through the pause
        self.trip('tangle')
        self.mmu.psm.print_state = 'pause_locked'
        self.tick()
        self.assertFalse(self.sf.flowguard_status.get('trigger'))
        status = self.flowguard()
        self.assertEqual((status['trigger'], status['reason'], status['active']), ('tangle', 'why', False))
        self.mmu.psm.print_state = 'paused'
        self.assertEqual(self.flowguard()['trigger'], 'tangle')
        self.mmu.psm.set_print_state('printing', call_macro=False)
        self.assertFalse(self.flowguard()['trigger'])
        self.mmu.psm.print_state = 'paused'
        self.assertFalse(self.flowguard()['trigger'])

    def test_what_tripped_is_not_reported_once_the_print_it_paused_is_over(self):
        self.trip()
        self.mmu.psm.print_state = 'pause_locked'
        self.assertEqual(self.flowguard()['trigger'], 'clog')
        self.mmu.psm.print_state = 'cancelled'
        self.tick()
        self.assertFalse(self.flowguard()['trigger'])

    def test_a_later_pause_for_something_else_does_not_report_a_trip_from_a_print_that_is_over(self):
        # The trip was only hidden when its print ended, so MMU_PAUSE FORCE_IN_PRINT=1 brought it back
        for ending in ('cancelled', 'complete', 'error'):
            self.mmu.psm.set_print_state('printing', call_macro=False)
            self.trip()
            self.mmu.psm.set_print_state('pause_locked', call_macro=False)
            self.tick()                 # The controller's own report of the trip goes at its next update
            self.assertEqual(self.flowguard()['trigger'], 'clog', ending)
            self.mmu.psm.set_print_state(ending, call_macro=False)
            self.assertFalse(self.flowguard()['trigger'], ending)
            self.mmu.psm.set_print_state('pause_locked', call_macro=False)
            status = self.flowguard()
            self.assertFalse(status['trigger'] or status['reason'], ending)
            self.assertIsNone(self.sf.flowguard_trip, ending)

    def test_a_trigger_that_flowguard_is_not_handling_is_not_a_trip(self):
        capture = self.capture()
        self.reset()
        status = self.sf.ctrl.update(self.mmu.reactor.monotonic(), 2.0, 0.1)
        status['output']['flowguard'].update(trigger='clog', reason='why')
        self.sf._process_status(self.mmu.reactor.monotonic(), status)
        self.assertNotIn('trigger', capture.records[-1])

    def test_a_unit_that_has_done_nothing_adds_nothing_to_a_baseline(self):
        self.assertNotIn('sync_feedback_history', self.capture().read()['records'][0])



class TestDebugLogDeprecated(unittest.TestCase):
    """sync_feedback_debug_log wrote a file from the printer on every update. It is still read, so that a cfg
    from before it went loads, and does nothing."""
    def boot(self, edit=None):
        hh = session('boxturtle', config_edit=edit)
        hh.build()
        self.addCleanup(hh.close)
        with patch.object(hh.mmu, 'log_warning') as warned:
            hh.boot(calibrate=True)
        return hh, [call.args[0] for call in warned.call_args_list if 'sync_feedback_debug_log' in call.args[0]]

    def test_a_cfg_that_still_sets_it_loads_with_one_warning_and_writes_no_file(self):
        def edit(config):
            sections = [name for name in config.sections() if name.startswith('mmu_unit_parameters')]
            self.assertTrue(sections)
            for name in sections:
                config.set(name, 'sync_feedback_debug_log', '1')
        hh, warnings = self.boot(edit)
        self.assertEqual(len(warnings), 1)
        self.assertIn('deprecated', warnings[0])
        feedback = hh.mmu.mmu_unit(0).sync_feedback
        self.assertFalse(feedback.ctrl.cfg.log_sync)
        feedback._reset_controller(hh.mmu.reactor.monotonic())
        feedback._do_update(hh.mmu.reactor.monotonic(), 2.0, 0.1)
        logs = os.path.dirname(hh.printer.start_args['log_file'])
        self.assertEqual([name for name in os.listdir(logs) if name.startswith('sync_')], [])

    def test_a_cfg_without_it_is_not_warned(self):
        self.assertEqual(self.boot()[1], [])

    def test_it_is_not_offered_as_a_runtime_parameter(self):
        hh, _ = self.boot()
        params = hh.mmu.mmu_unit(0).p
        self.assertNotIn('sync_feedback_debug_log', str(params.format_params(include_not_in_configfile=True)))
        self.assertIn('sync_feedback_extrude_threshold', str(params.format_params(include_not_in_configfile=True)))


if __name__ == '__main__':
    unittest.main()
