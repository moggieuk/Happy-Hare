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

    def test_extrusion_with_flowguard_off_is_part_of_the_run_it_follows(self):
        # A load that purges extrudes between the gear syncing and FlowGuard turning on. Nothing
        # was watching it, so FlowGuard turning on is not a second start
        capture = self.capture()
        self.reset()
        self.tick()
        self.tick()
        self.arm()
        self.assertEqual(len([r for r in capture.records if r['event'] == 'sync_feedback_reset']), 1)
        self.assertEqual([(r['row'], r['hard']) for r in self.sf.telemetry_history()['resets']], [(0, True)])
        # What is extruded from here is watched: turned off and on again it is a new run
        self.tick()
        self.sf.deactivate_flowguard(self.mmu.reactor.monotonic())
        self.tick()
        self.arm()
        self.assertEqual([r['hard'] for r in capture.records if r['event'] == 'sync_feedback_reset'], [True, False])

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

    def test_a_buffers_trip_says_in_status_that_it_was_the_buffers(self):
        self.assertEqual(self.flowguard()['source'], '')
        self.mmu.psm.set_print_state('printing', call_macro=False)
        self.trip()
        self.assertEqual(self.flowguard()['source'], 'buffer')
        self.mmu.psm.set_print_state('pause_locked', call_macro=False)
        self.tick()                     # Held once the controller has forgotten it
        status = self.flowguard()
        self.assertEqual((status['trigger'], status['source']), ('clog', 'buffer'))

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


class TestEncoderInSyncFeedbackTelemetry(unittest.TestCase):
    """A unit with a buffer and an encoder says the encoder's clog detection in the controller's own updates."""

    def setUp(self):
        self.hh = session('kms')
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True, selected_gate=0)
        self.assertEqual(self.hh.errors, [])
        self.mmu = self.hh.mmu
        self.unit = self.mmu.mmu_unit(0)
        self.assertTrue(self.unit.has_buffer() and self.unit.has_encoder())
        self.sf = self.unit.sync_feedback
        self.sf.p.sync_feedback_enabled = True
        self.sf.active = True
        self.encoder = self.unit.encoder
        self.sf.p.flowguard_encoder_mode = 2  # The profile has the encoder's detection off
        self.assertTrue(self.encoder.enable_flowguard(self.unit))
        self.encoder.active = True
        from extras.mmu.telemetry.capture import TelemetryCapture
        from extras.mmu.unit.mmu_sync_feedback import TELEMETRY_COLUMNS, TELEMETRY_ENCODER_COLUMNS
        self.columns = list(TELEMETRY_COLUMNS) + list(TELEMETRY_ENCODER_COLUMNS)
        self.capture = TelemetryCapture(self.mmu)
        self.addCleanup(self.capture.close)
        self.sf._reset_controller(self.mmu.reactor.monotonic(), hard_reset=True)

    def value(self, numbers, name):
        return numbers[self.columns.index(name)]

    def test_the_reset_names_the_encoders_columns_and_says_what_the_encoder_is(self):
        said = next(r for r in reversed(self.capture.records) if r['event'] == 'sync_feedback_reset')
        self.assertEqual(said['columns'], self.columns)
        self.assertEqual(said['encoder'], dict(name=self.encoder.name, desired_headroom=self.encoder.desired_headroom,
                                               detection_mode=self.sf.p.flowguard_encoder_mode))

    def test_an_update_carries_the_encoders_numbers_and_is_still_one_record(self):
        self.encoder.min_headroom = 3.25
        self.encoder.extrusion_flowrate = 0.9
        before = self.capture.sequence
        self.sf._do_update(self.mmu.reactor.monotonic(), 2.0, 0.1)
        self.assertEqual(self.capture.sequence, before + 1)
        numbers = self.capture.records[-1]['v']
        self.assertEqual(len(numbers), len(self.columns))
        self.assertEqual(self.value(numbers, 'enc_min_headroom'), 3.25)
        self.assertEqual(self.value(numbers, 'enc_flow_rate'), 0.9)
        self.assertEqual(self.value(numbers, 'enc_detection_length'), round(self.encoder.detection_length, 4))
        self.assertEqual(self.value(numbers, 'enc_active'), 1)
        self.assertEqual(self.sf.telemetry_history()['columns'], self.columns)

    def test_the_encoders_own_timer_adds_nothing_to_the_stream(self):
        before = self.capture.sequence
        for _ in range(8):
            self.encoder._extruder_pos_update_event(self.mmu.reactor.monotonic())
        self.assertEqual(self.capture.sequence, before)

    def test_an_encoder_armed_by_another_unit_says_nothing_of_this_one(self):
        self.encoder.active_mmu_unit = None
        self.sf._do_update(self.mmu.reactor.monotonic(), 2.0, 0.1)
        numbers = self.capture.records[-1]['v']
        self.assertIsNone(self.value(numbers, 'enc_headroom'))
        self.assertEqual(self.value(numbers, 'enc_active'), 0)

    def test_the_encoders_trip_is_an_update_of_its_own_that_says_it_was_the_encoder(self):
        self.sf._do_update(self.mmu.reactor.monotonic(), 2.0, 0.1)
        rows = len(self.sf.telemetry_history()['rows'])
        self.sf.telemetry_encoder_trip('clog', 'why')
        record = self.capture.records[-1]
        self.assertEqual(record['event'], 'sync_feedback')
        self.assertEqual((record['trigger'], record['reason'], record['source']), ('clog', 'why', 'encoder'))
        self.assertEqual(self.value(record['v'], 'd_mm'), 0)
        history = self.sf.telemetry_history()
        self.assertEqual(len(history['rows']), rows + 1)
        self.assertEqual(history['marks'][-1], dict(trigger='clog', reason='why', source='encoder', row=rows))

    def test_the_encoders_clog_is_held_in_status_as_the_encoders_and_a_runout_is_not(self):
        flowguard = lambda: self.sf.get_status()['flowguard']
        self.mmu.psm.set_print_state('printing', call_macro=False)
        self.sf.telemetry_encoder_trip('runout', 'gate empty')
        status = flowguard()
        self.assertEqual((status['trigger'], status['source']), ('', ''))
        self.sf.telemetry_encoder_trip('clog', 'why')
        for state in ('printing', 'pause_locked', 'paused'):
            self.mmu.psm.print_state = state
            status = flowguard()
            self.assertEqual((status['trigger'], status['reason'], status['source']), ('clog', 'why', 'encoder'), state)
        # Resumed, or over: it is forgotten
        self.sf._handle_printing()
        self.assertEqual((flowguard()['trigger'], flowguard()['source']), ('', ''))
        self.sf.telemetry_encoder_trip('clog', 'why')
        self.mmu.psm.set_print_state('cancelled', call_macro=False)
        self.assertEqual((flowguard()['trigger'], flowguard()['source']), ('', ''))

    def test_a_trigger_the_controller_makes_during_the_pause_does_not_replace_what_paused_the_print(self):
        # FlowGuard is off while paused, so a trigger the controller then reports is suppressed: it
        # paused nothing, and status went on to say it in place of the encoder's clog
        self.mmu.psm.set_print_state('printing', call_macro=False)
        self.sf.telemetry_encoder_trip('clog', 'why')
        self.mmu.psm.set_print_state('pause_locked', call_macro=False)
        self.sf.deactivate_flowguard(self.mmu.reactor.monotonic())
        self.sf.flowguard_status = dict(self.sf.flowguard_status, trigger='tangle', reason='stuck')
        status = self.sf.get_status()['flowguard']
        self.assertEqual((status['trigger'], status['reason'], status['source']), ('clog', 'why', 'encoder'))
        self.assertEqual(self.sf.flowguard_trip, dict(trigger='clog', reason='why', source='encoder'))
        # Resumed, the controller's own is reported again
        self.sf._handle_printing()
        status = self.sf.get_status()['flowguard']
        self.assertEqual((status['trigger'], status['source']), ('tangle', 'buffer'))

    def test_the_encoders_trip_says_what_was_watching_when_it_tripped(self):
        # The runout handler turns FlowGuard off before it marks the trip: the trip's own update still says
        # each detector as it was, as an update the controller trips on does
        self.sf._do_update(self.mmu.reactor.monotonic(), 2.0, 0.1)
        before = self.capture.records[-1]['v']
        self.assertEqual(self.value(before, 'enc_active'), 1)
        self.sf.deactivate_flowguard(self.mmu.reactor.monotonic())
        self.sf.telemetry_encoder_trip('clog', 'why')
        numbers = self.capture.records[-1]['v']
        self.assertEqual(self.capture.records[-1]['trigger'], 'clog')
        self.assertEqual(self.value(numbers, 'enc_active'), 1)
        self.assertEqual(self.value(numbers, 'active'), self.value(before, 'active'))

    def test_a_runout_the_encoder_raised_that_is_a_clog_is_marked_as_the_encoders(self):
        from extras.mmu.mmu_utils import MmuError
        self.sf._do_update(self.mmu.reactor.monotonic(), 2.0, 0.1)
        with patch.object(self.mmu, 'check_filament_runout', return_value=False), \
                patch.object(self.mmu, '_save_toolhead_position_and_park'), \
                patch.object(self.mmu, 'tool_selected', 0), patch.object(self.mmu, 'filament_pos', 10):
            with self.assertRaises(MmuError):
                self.mmu._runout(sensor="Encoder")
        record = next(r for r in reversed(self.capture.records) if r.get('trigger'))
        self.assertEqual((record['trigger'], record['source']), ('clog', 'encoder'))
        self.assertIn('flowguard_encoder_max_motion', record['reason'])


class TestEncoderAlonePrints(unittest.TestCase):
    """A unit with an encoder and no buffer, through prints as the print state machine starts and ends them."""

    def setUp(self):
        self.hh = session('ercf_mmu_cutter')
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True, selected_gate=0)
        self.mmu = self.hh.mmu
        self.unit = self.mmu.mmu_unit(0)
        self.sf = self.unit.sync_feedback
        self.encoder = self.unit.encoder
        self.hh.run_gcode('MMU_TEST_CONFIG flowguard_encoder_mode=2')  # The profile has it off
        from extras.mmu.telemetry.capture import TelemetryCapture
        from extras.mmu.unit.mmu_sync_feedback import TELEMETRY_ENCODER_COLUMNS
        self.columns = ['d_mm'] + list(TELEMETRY_ENCODER_COLUMNS)
        self.capture = TelemetryCapture(self.mmu)
        self.addCleanup(self.capture.close)

    def flow(self):
        return [r for r in self.capture.records if r['event'].startswith('sync_feedback')]

    def print_once(self):
        self.hh.run_gcode('MMU_PRINT_START')
        self.mmu.set_print_state('printing')
        self.hh.run_gcode('MMU_PRINT_END')

    def test_each_print_begins_a_run_of_its_own_on_the_same_gate(self):
        self.print_once()
        self.print_once()
        resets = [r for r in self.flow() if r['event'] == 'sync_feedback_reset']
        self.assertEqual([(r['gate'], r['hard']) for r in resets], [(0, True), (0, True)])

    def test_a_prints_first_update_says_the_detection_is_active(self):
        self.hh.run_gcode('MMU_PRINT_START')
        self.mmu.set_print_state('printing')
        self.assertTrue(self.encoder.active)
        reset, first = self.flow()[:2]
        self.assertEqual(reset['event'], 'sync_feedback_reset')
        self.assertEqual(first['v'][self.columns.index('enc_active')], 1)

    def test_turning_the_detection_off_in_a_print_ends_its_updates(self):
        self.hh.run_gcode('MMU_PRINT_START')
        self.mmu.set_print_state('printing')
        monitor = self.unit.extruder_monitor()
        self.assertIn(self.sf._handle_encoder_movement, monitor._callbacks)
        self.hh.run_gcode('MMU_TEST_CONFIG flowguard_encoder_mode=0')
        self.assertNotIn(self.sf._handle_encoder_movement, monitor._callbacks)
        self.assertEqual(self.flow()[-1]['v'][self.columns.index('enc_active')], 0)
        before = len(self.flow())
        self.sf._handle_encoder_movement(self.mmu.reactor.monotonic(), 5.)
        self.sf.deactivate_flowguard(self.mmu.reactor.monotonic())
        self.assertEqual(len(self.flow()), before)


class TestEncoderPerGateTelemetry(unittest.TestCase):
    """With an encoder per gate, another gate's updates are another wheel's: a run of their own."""

    def test_selecting_another_gate_in_a_print_begins_a_run_for_its_encoder(self):
        hh = session('qidi_plus4_encoder_per_gate')
        self.addCleanup(hh.close)
        hh.boot(calibrate=True, selected_gate=0)
        mmu = hh.mmu
        unit = mmu.mmu_unit(0)
        self.assertTrue(len(unit.encoders) > 1 and not unit.has_buffer())
        hh.run_gcode('MMU_TEST_CONFIG flowguard_encoder_mode=2')
        from extras.mmu.telemetry.capture import TelemetryCapture
        capture = TelemetryCapture(mmu)
        self.addCleanup(capture.close)
        hh.run_gcode('MMU_PRINT_START')
        mmu.set_print_state('printing')
        first = unit.encoder.name
        hh.run_gcode('MMU_SELECT GATE=3')
        self.assertNotEqual(unit.encoder.name, first)
        resets = [r for r in capture.records if r['event'] == 'sync_feedback_reset']
        self.assertEqual([(r['gate'], r['hard'], r['encoder']['name']) for r in resets],
                         [(0, True, first), (3, True, unit.encoder.name)])
        self.assertIn(unit.sync_feedback._handle_encoder_movement, unit.extruder_monitor()._callbacks)


class TestEncoderAloneTelemetry(unittest.TestCase):
    """A unit with an encoder and no buffer makes the updates itself, at the rate a sync controller would."""

    def setUp(self):
        self.hh = session('ercf_mmu_cutter')
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True, selected_gate=0)
        self.assertEqual(self.hh.errors, [])
        self.mmu = self.hh.mmu
        self.unit = self.mmu.mmu_unit(0)
        self.assertTrue(self.unit.has_encoder() and not self.unit.has_buffer())
        self.sf = self.unit.sync_feedback
        self.sf.p.flowguard_encoder_mode = 2  # The profile has the encoder's detection off
        self.encoder = self.unit.encoder
        self.encoder.active = True
        self.monitor = self.unit.extruder_monitor()
        from extras.mmu.telemetry.capture import TelemetryCapture
        from extras.mmu.unit.mmu_sync_feedback import TELEMETRY_ENCODER_COLUMNS
        self.columns = ['d_mm'] + list(TELEMETRY_ENCODER_COLUMNS)
        self.capture = TelemetryCapture(self.mmu)
        self.addCleanup(self.capture.close)

    def test_an_encoder_alone_says_its_clog_in_status_too(self):
        flowguard = lambda: self.sf.get_status()['flowguard']
        self.assertEqual((flowguard()['trigger'], flowguard()['reason'], flowguard()['source']), ('', '', ''))
        self.mmu.psm.set_print_state('printing', call_macro=False)
        self.sf.telemetry_encoder_trip('clog', 'why')   # Held though nothing of it is in the history yet
        self.mmu.psm.set_print_state('pause_locked', call_macro=False)
        status = flowguard()
        self.assertEqual((status['trigger'], status['reason'], status['source']), ('clog', 'why', 'encoder'))
        self.assertNotIn('level', status)
        self.mmu.psm.set_print_state('complete', call_macro=False)
        self.assertEqual(flowguard()['trigger'], '')

    def now(self):
        return self.mmu.reactor.monotonic()

    def flow(self):
        return [r for r in self.capture.records if r['event'].startswith('sync_feedback')]

    def value(self, numbers, name):
        return numbers[self.columns.index(name)]

    def test_arming_says_what_the_updates_are_and_how_the_encoder_starts(self):
        self.sf.activate_flowguard(self.now())
        reset, first = self.flow()
        self.assertEqual(reset['event'], 'sync_feedback_reset')
        self.assertEqual(reset['columns'], self.columns)
        self.assertTrue(reset['hard'])
        self.assertEqual((reset['gate'], reset['unit']), (0, self.unit.name))
        self.assertEqual(reset['encoder']['name'], self.encoder.name)
        self.assertNotIn('rd_start', reset)
        self.assertEqual(len(first['v']), len(self.columns))
        self.assertEqual(self.value(first['v'], 'd_mm'), 0)
        self.assertEqual(self.value(first['v'], 'enc_active'), 1)
        self.assertEqual(self.value(first['v'], 'enc_detection_length'), round(self.encoder.detection_length, 4))

    def test_an_update_is_made_on_the_extruders_movement_event_and_never_by_the_encoders_timer(self):
        self.sf.activate_flowguard(self.now())
        self.assertEqual(self.monitor._callbacks[self.sf._handle_encoder_movement]['threshold'],
                         self.sf.p.sync_feedback_extrude_threshold)
        before = self.capture.sequence
        for _ in range(8):
            self.encoder._extruder_pos_update_event(self.now())
        self.assertEqual(self.capture.sequence, before)
        self.sf._handle_encoder_movement(self.now(), 5.5)
        self.assertEqual(self.capture.sequence, before + 1)
        self.assertEqual(self.value(self.capture.records[-1]['v'], 'd_mm'), 5.5)
        history = self.sf.telemetry_history()
        self.assertEqual(history['columns'], self.columns)
        self.assertEqual(len(history['rows']), 2)

    def test_disarming_makes_a_last_update_that_says_so_and_then_no_more(self):
        self.sf.activate_flowguard(self.now())
        self.sf.deactivate_flowguard(self.now())
        last = self.flow()[-1]
        self.assertEqual(self.value(last['v'], 'enc_active'), 0)
        self.assertNotIn(self.sf._handle_encoder_movement, self.monitor._callbacks)
        before = self.capture.sequence
        self.sf._handle_encoder_movement(self.now(), 5.5)
        self.assertEqual(self.capture.sequence, before)

    def test_arming_again_on_the_same_gate_carries_the_run_on_and_another_gate_begins_one(self):
        self.sf.activate_flowguard(self.now())
        self.sf.deactivate_flowguard(self.now())
        self.sf.activate_flowguard(self.now())
        self.assertEqual([r['hard'] for r in self.flow() if r['event'] == 'sync_feedback_reset'], [True, False])
        self.sf.deactivate_flowguard(self.now())
        with patch.object(self.mmu, 'gate_selected', 1):
            self.sf.activate_flowguard(self.now())
        self.assertTrue(self.flow()[-2]['hard'])

    def test_its_trip_is_an_update_with_its_own_columns(self):
        self.sf.activate_flowguard(self.now())
        self.sf.telemetry_encoder_trip('clog', 'why')
        record = self.capture.records[-1]
        self.assertEqual((record['trigger'], record['source']), ('clog', 'encoder'))
        self.assertEqual(len(record['v']), len(self.columns))

    def test_a_clog_is_marked_before_the_update_that_says_the_encoder_was_turned_off(self):
        # The runout handler turns the encoder's detection off before it knows what the runout is. The
        # trip is still said first, while the encoder is said to be watching, and never as a reactivation
        from extras.mmu.mmu_utils import MmuError
        self.mmu.filament_monitoring_enabled = True
        self.sf.activate_flowguard(self.now())
        self.sf._handle_encoder_movement(self.now(), 4.)
        before = len(self.flow())
        with patch.object(self.mmu, 'check_filament_runout', return_value=False), \
                patch.object(self.mmu, '_save_toolhead_position_and_park'), \
                patch.object(self.mmu, 'tool_selected', 0), patch.object(self.mmu, 'filament_pos', 10):
            with self.assertRaises(MmuError):
                self.mmu._runout(sensor="Encoder")
        after = [r for r in self.flow()[before:] if r['event'] == 'sync_feedback']
        self.assertEqual([(r.get('trigger'), self.value(r['v'], 'enc_active')) for r in after[:2]],
                         [('clog', 1), (None, 0)])
        # A consumer that joins later is given the same order, and the movement the trip carries is the
        # disarming update's own
        history = self.sf.telemetry_history()
        column = lambda name: [row[2 + self.columns.index(name)] for row in history['rows'][:4]]
        self.assertEqual(column('enc_active'), [1, 1, 1, 0])
        self.assertEqual(column('d_mm')[2:], [self.value(after[0]['v'], 'd_mm'), 0])
        self.assertEqual(history['marks'][0]['row'], 2)

    def test_a_runout_that_is_given_up_on_still_says_the_encoder_was_turned_off_before_it_is_on_again(self):
        # The handler leaves early, with no trip marked, and the encoder is armed again on the way out: the
        # update held for the trip is still the encoder as it was disarmed, not as it is by then
        from extras.mmu.mmu_utils import MmuError
        for given_up in (dict(tool_selected=-1), dict(tool_selected=0, filament_pos=0)):
            self.mmu.filament_monitoring_enabled = True
            self.sf.activate_flowguard(self.now())
            before = len(self.flow())
            with patch.object(self.mmu, '_save_toolhead_position_and_park'), \
                    patch.multiple(self.mmu, **given_up):
                with self.assertRaises(MmuError):
                    self.mmu._runout(sensor="Encoder")
            after = [r for r in self.flow()[before:] if r['event'] == 'sync_feedback']
            self.assertEqual([(r.get('trigger'), self.value(r['v'], 'enc_active')) for r in after],
                             [(None, 0), (None, 1)], given_up)
            self.assertIsNone(self.sf._telemetry_encoder_held)
            self.sf.deactivate_flowguard(self.now())

    def test_nothing_is_recorded_with_the_encoders_detection_off(self):
        self.sf.p.flowguard_encoder_mode = 0
        self.sf.activate_flowguard(self.now())
        self.assertEqual(self.flow(), [])
        self.assertIsNone(self.sf.telemetry_history())
