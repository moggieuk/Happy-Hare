# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Verify acknowledged telemetry delivery and subscriber isolation.
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
import copy
import unittest
from test.hh import session


class TestTelemetryStream(unittest.TestCase):
    def setUp(self):
        self.hh = session('boxturtle')
        self.hh.boot(calibrate=True)
        from extras.mmu.telemetry.stream import TelemetryStream
        self.stream = TelemetryStream(self.hh.mmu)
        self.sent = []

    def tearDown(self):
        self.stream.close()
        self.hh.close()

    def subscribe(self, key='console'):
        return self.stream.subscribe(key, self.sent.append, lambda: False)

    def ack(self, batch, key='console'):
        self.stream.ack(key, batch['stream_id'], batch['delivery_id'])

    def emit(self, count=1):
        for i in range(count):
            self.hh.mmu.movement_telemetry.state('cut')

    def test_lazy_capture_and_disconnect_cleanup(self):
        self.assertIsNone(self.stream.capture)
        batch = self.subscribe()
        self.assertEqual(batch['records'][0]['event'], 'session')
        self.stream.unsubscribe('console')
        self.assertIsNone(self.stream.capture)
        self.assertNotEqual(self.subscribe()['stream_id'], batch['stream_id'])

    def test_one_outstanding_batch_and_wrong_ack_ignored(self):
        first = self.subscribe()
        self.emit(200)
        for i in range(4): self.stream.pump()
        self.assertEqual(self.sent, [])
        self.stream.ack('console', first['stream_id'], -1)
        self.stream.pump()
        self.assertEqual(self.sent, [])
        self.ack(first)
        self.stream.pump()
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(len(self.sent[0]['records']), 128)
        self.assertTrue(self.sent[0]['more'])
        self.stream.pump()
        self.assertEqual(len(self.sent), 1)
        self.ack(self.sent[-1]); self.stream.pump()
        self.assertEqual(self.sent[-1]['records'][0]['sequence'], 129)
        self.assertFalse(self.sent[-1]['more'])

    def test_slow_client_gets_explicit_checkpoint_after_overflow(self):
        first = self.subscribe()
        self.stream.capture.limit = 3
        self.emit(10)
        self.ack(first); self.stream.pump()
        reset = self.sent[-1]
        self.assertTrue(reset['reset'])
        self.assertTrue(reset['records'][0]['checkpoint'])
        self.assertEqual(len(self.stream.capture.records), 3)

    def test_clients_are_independent(self):
        first = self.subscribe('a'); self.subscribe('b')
        self.emit(); self.ack(first, 'a'); self.stream.pump()
        self.assertEqual(len(self.sent), 1)
        self.stream.unsubscribe('a')
        self.assertIsNotNone(self.stream.capture)
        self.stream.unsubscribe('b')
        self.assertIsNone(self.stream.capture)

    def test_a_lost_acknowledgement_is_resent_after_the_timeout(self):
        from unittest import mock
        first = self.subscribe()
        self.emit()
        self.stream.pump(); self.assertEqual(self.sent, [])       # The first batch is still unacknowledged
        later = self.hh.mmu.reactor.monotonic() + 6
        with mock.patch.object(self.hh.mmu.reactor, 'monotonic', return_value=later):
            self.stream.pump()
        self.assertEqual(len(self.sent), 1)
        self.assertNotEqual(self.sent[0]['delivery_id'], first['delivery_id'])
        self.assertEqual([r['event'] for r in self.sent[0]['records']], ['session', 'cut'])

    def test_a_failed_capture_is_replaced_and_consumers_get_a_new_baseline(self):
        from unittest import mock
        first = self.subscribe(); self.ack(first)
        failed = self.stream.capture
        with mock.patch.object(failed, 'state_provider', side_effect=RuntimeError('boom')):
            self.emit()                                          # The source detaches the failing capture
        self.assertTrue(failed.failed)
        self.assertEqual(self.hh.mmu.movement_telemetry.listeners, [])
        self.stream.pump()
        self.assertIsNot(self.stream.capture, failed)
        self.assertNotEqual(self.sent[-1]['stream_id'], first['stream_id'])
        self.assertTrue(self.sent[-1]['reset'])
        self.emit()
        self.assertEqual(len(self.hh.mmu.movement_telemetry.listeners), 1)

    def test_closing_with_notice_tells_each_consumer(self):
        self.subscribe()
        self.stream.close(notify=True)
        self.assertEqual(self.sent[-1]['closed'], True)
        self.assertEqual(self.stream.clients, {})

    def test_a_change_after_the_last_event_is_delivered_once_it_settles(self):
        first = self.subscribe(); self.ack(first)
        self.emit(); self.stream.pump(); self.ack(self.sent[-1])
        self.hh.mmu.gate_selected = 1
        self.stream.pump(); self.assertEqual(len(self.sent), 1)
        self.hh.mmu.reactor.advance(.5)
        self.stream.pump()
        self.assertEqual([r['event'] for r in self.sent[-1]['records']], ['state_delta'])

    def test_a_failed_settle_read_gets_the_capture_replaced(self):
        from unittest import mock
        first = self.subscribe(); self.ack(first)
        failed = self.stream.capture
        self.emit()
        with mock.patch.object(failed, 'state_provider', side_effect=RuntimeError('boom')):
            self.hh.mmu.reactor.advance(.5)
        self.assertTrue(failed.failed)
        self.stream.pump()
        self.assertIsNot(self.stream.capture, failed)

    def test_acknowledged_records_are_folded_so_only_the_unacknowledged_tail_is_kept(self):
        first = self.subscribe(); self.ack(first)
        self.emit(40)
        self.stream.pump()
        self.assertEqual(len(self.stream.capture.records), 40)
        self.ack(self.sent[-1])
        self.assertEqual(len(self.stream.capture.records), 0)
        self.emit(); self.stream.pump()
        self.assertEqual(self.sent[-1]['reset'], False)
        self.assertEqual([r['event'] for r in self.sent[-1]['records']], ['cut'])

    def test_a_consumer_that_has_not_acknowledged_pins_the_records(self):
        first = self.subscribe('a'); self.ack(first, 'a')
        self.subscribe('b')                                   # Never acknowledges its baseline
        self.emit(5); self.stream.pump()
        self.ack(self.sent[-1], 'a')
        self.assertEqual(len(self.stream.capture.records), 5)

    def test_a_late_subscriber_gets_the_current_state_without_folded_events(self):
        first = self.subscribe(); self.ack(first)
        self.hh.mmu.gate_selected = 1
        self.emit(); self.stream.pump(); self.ack(self.sent[-1])
        late = self.stream.subscribe('late', self.sent.append, lambda: False)
        self.assertEqual([r['event'] for r in late['records']], ['session'])
        self.assertEqual(late['records'][0]['state']['printer']['mmu']['gate'], 1)

    def test_a_stalled_consumer_gets_a_new_baseline_once_the_cap_is_passed(self):
        first = self.subscribe(); self.ack(first)
        self.emit(300)
        self.stream.pump()
        self.assertTrue(self.sent[-1]['reset'])
        self.assertLessEqual(len(self.stream.capture.records), self.stream.capture.limit)

    def test_a_recording_mode_change_commits_the_settled_state_then_tells_consumers_in_order(self):
        first = self.subscribe(); self.ack(first)
        self.hh.mmu.gate_selected = 1
        self.assertFalse(self.stream.set_record_mode('on'))   # A consumer is already subscribed
        self.stream.pump()
        records = self.sent[-1]['records']
        self.assertEqual([r['event'] for r in records], ['state_delta', 'record_mode'])
        self.assertEqual(records[1]['mode'], 'on')
        changes = {tuple(c['path']): c['value'] for c in records[0]['changes']}
        self.assertEqual(changes[('printer', 'mmu', 'gate')], 1)

    def test_a_subscriber_after_recording_was_requested_learns_it_with_its_baseline(self):
        self.assertTrue(self.stream.set_record_mode('toolchange'))     # Nobody subscribed: Moonraker must be asked
        batch = self.subscribe()
        self.assertEqual([r['event'] for r in batch['records']], ['session', 'record_mode'])
        self.assertEqual(batch['records'][1]['mode'], 'toolchange')

    # MODE=toolchange: one tool's load, print and unload

    def filament(self, loaded):
        from extras.mmu.mmu_constants import FILAMENT_POS_LOADED, FILAMENT_POS_UNLOADED
        self.hh.mmu.filament_pos = FILAMENT_POS_LOADED if loaded else FILAMENT_POS_UNLOADED

    def command(self, name, *steps, status='completed'):
        """A load, unload or toolchange command: each step is recorded, a bool first sets what is loaded."""
        telemetry = self.hh.mmu.movement_telemetry
        telemetry.toolchange_start(command=name)
        for step in steps:
            if isinstance(step, bool):
                self.filament(step)
            telemetry.state('cut')
        telemetry.toolchange_end(command=name, status=status)

    def marks(self):
        kinds = ('toolchange', 'toolchange_end', 'recording_start', 'recording_end', 'record_mode')
        return [r['event'] if r['event'] != 'recording_end' else 'recording_end:' + r['reason']
                for r in self.stream.capture.read()['records'] if r['event'] in kinds]

    def test_one_toolchange_is_a_load_the_print_and_the_unload(self):
        self.filament(False)
        self.stream.set_record_mode('toolchange'); self.subscribe()
        self.hh.mmu.movement_telemetry.toolchange_end(command='earlier')   # Armed while that command was running
        self.command('MMU_LOAD')                                            # Refused: nothing happened
        self.assertEqual(self.stream.record_mode, 'toolchange')
        self.assertNotIn('recording_start', self.marks())
        self.command('MMU_LOAD', None, True)
        self.assertEqual(self.stream.record_mode, 'toolchange')             # Loaded: the print is part of it
        self.emit(3)
        self.command('MMU_UNLOAD', None, False)
        self.assertEqual(self.stream.record_mode, 'off')
        self.assertEqual(self.marks()[-7:], ['toolchange', 'recording_start', 'toolchange_end', 'toolchange',
                                             'toolchange_end', 'recording_end:unloaded', 'record_mode'])
        # It begins before the first thing the load does
        events = [r['event'] for r in self.stream.capture.read()['records']]
        self.assertEqual(events[events.index('recording_start') + 1], 'cut')

    def test_a_toolchange_with_a_tool_loaded_begins_where_its_unload_is_done(self):
        self.filament(True)
        self.stream.set_record_mode('toolchange'); self.subscribe()
        self.command('MMU_CHANGE_TOOL', None, False, None, True)
        events = [r['event'] for r in self.stream.capture.read()['records']]
        start = events.index('recording_start')
        # The old tool's unload, and the state that says it is unloaded, come before the recording
        self.assertEqual(events[start - 3:start + 2], ['cut', 'state_delta', 'cut', 'recording_start', 'cut'])
        self.assertEqual(self.stream.record_mode, 'toolchange')
        # It ends where the next toolchange has unloaded it, before that loads another
        self.command('MMU_CHANGE_TOOL', None, False, None, True)
        self.assertEqual(self.stream.record_mode, 'off')
        events = [r['event'] for r in self.stream.capture.read()['records']]
        end = events.index('recording_end')
        self.assertEqual(events[end - 3:end], ['cut', 'state_delta', 'cut'])
        self.assertEqual(events[end + 1:], ['record_mode', 'cut', 'state_delta', 'cut', 'toolchange_end'])
        self.assertEqual(len([e for e in events if e == 'state_delta']), 4)  # No change is recorded twice

    def test_an_unload_on_its_own_never_begins_one(self):
        self.filament(True)
        self.stream.set_record_mode('toolchange'); self.subscribe()
        self.command('MMU_UNLOAD', None, False, None)
        self.assertEqual(self.stream.record_mode, 'toolchange')
        self.assertNotIn('recording_start', self.marks())

    def test_one_toolchange_ends_with_the_print_if_the_filament_stays_loaded(self):
        from unittest import mock
        self.filament(False)
        self.stream.set_record_mode('toolchange'); self.subscribe()
        with mock.patch.object(self.hh.mmu, 'is_in_print', return_value=True):
            self.command('MMU_CHANGE_TOOL', None, True)
            self.emit(2)
            self.assertEqual(self.stream.record_mode, 'toolchange')
        self.hh.mmu.movement_telemetry.state_changed()                      # The print state machine says so
        self.assertEqual(self.stream.record_mode, 'off')
        self.assertEqual(self.marks()[-2:], ['recording_end:print_end', 'record_mode'])

    def test_one_toolchange_ends_with_a_command_that_fails(self):
        self.filament(False)
        self.stream.set_record_mode('toolchange'); self.subscribe()
        self.command('MMU_LOAD', None, True)
        self.command('MMU_UNLOAD', None, status='error')
        self.assertEqual(self.stream.record_mode, 'off')
        self.assertEqual(self.marks()[-2:], ['recording_end:error', 'record_mode'])

    def test_saying_the_same_mode_again_does_not_announce_it_again(self):
        self.subscribe()
        self.stream.set_record_mode('on'); self.stream.set_record_mode('on')
        self.assertEqual([r['mode'] for r in self.stream.capture.records if r['event'] == 'record_mode'], ['on'])
        self.assertFalse(self.stream.set_record_mode('on'))            # Subscribed: nothing to wake

    def test_a_same_mode_request_still_wakes_moonraker_when_nobody_is_subscribed(self):
        self.assertTrue(self.stream.set_record_mode('on'))
        self.assertTrue(self.stream.set_record_mode('on'))

    def test_arming_one_toolchange_ignores_the_command_already_running(self):
        self.filament(False)
        self.stream.set_record_mode('on'); self.subscribe()
        telemetry = self.hh.mmu.movement_telemetry
        telemetry.toolchange_start(command='MMU_LOAD')          # Started while recording was on
        self.stream.set_record_mode('toolchange')
        telemetry.state('cut')
        telemetry.toolchange_end(command='MMU_LOAD')
        self.assertNotIn('recording_start', self.marks())
        self.command('MMU_LOAD', None, True)
        self.command('MMU_UNLOAD', None, False)
        self.assertEqual(self.stream.record_mode, 'off')
        # Consumers are told in the stream, straight after the end, so none works it out for itself
        tail = [(r['event'], r.get('mode')) for r in self.stream.capture.read()['records'][-3:]]
        self.assertEqual(tail, [('toolchange_end', None), ('recording_end', None), ('record_mode', 'off')])

    def test_a_capture_that_cannot_announce_the_mode_is_not_left_attached(self):
        from unittest import mock
        from extras.mmu.telemetry.capture import TelemetryCapture
        self.stream.record_mode = 'on'
        with mock.patch.object(TelemetryCapture, 'mark_record_mode', side_effect=RuntimeError('boom')):
            with self.assertRaises(RuntimeError):
                self.subscribe()
        self.assertIsNone(self.stream.capture)
        self.assertEqual(self.hh.mmu.movement_telemetry.listeners, [])

    def test_unknown_recording_mode_is_rejected(self):
        with self.assertRaises(ValueError):
            self.stream.set_record_mode('sometimes')

    def test_the_mode_is_a_status_variable_that_follows_the_command_and_the_end_of_a_toolchange(self):
        mmu, now = self.hh.mmu, self.hh.mmu.reactor.monotonic()
        self.assertEqual(mmu.get_status(now)['telemetry_mode'], 'off')
        self.hh.run_gcode('MMU_TELEMETRY MODE=toolchange')
        self.assertEqual(mmu.get_status(now)['telemetry_mode'], 'toolchange')
        mmu.movement_telemetry.toolchange_start(command='MMU_LOAD')
        mmu.movement_telemetry.toolchange_end(command='MMU_LOAD')   # Nothing recorded without a capture: still armed
        self.assertEqual(mmu.get_status(now)['telemetry_mode'], 'toolchange')
        self.hh.run_gcode('MMU_TELEMETRY MODE=off')
        self.assertEqual(mmu.get_status(now)['telemetry_mode'], 'off')

    def test_the_default_telemetry_mode_is_off_and_a_configured_one_applies_at_startup(self):
        from test.hh import profiles
        self.assertEqual((self.hh.mmu.p.default_telemetry_mode, self.hh.mmu.telemetry_api.stream.record_mode), ('off', 'off'))
        base = profiles.get('boxturtle')
        configured = profiles.Profile('boxturtle_telemetry_on', syms={
            **base.syms, 'CHOICE_DEFAULT_TELEMETRY_MODE_ON': True})
        from unittest import mock
        with session(configured) as hh, mock.patch.object(hh.mmu, 'log_warning') as warn:
            hh.boot(calibrate=True)
            self.assertEqual(hh.mmu.p.default_telemetry_mode, 'on')
            self.assertEqual(hh.mmu.telemetry_api.stream.record_mode, 'on')
            # Nothing records unless Moonraker subscribes: say so if it has not
            hh.reactor.advance(31.)
            self.assertEqual(sum('Moonraker has not started' in call.args[0] for call in warn.call_args_list), 1)

    def test_default_telemetry_mode_is_hidden_from_the_runtime_parameter_listing(self):
        self.assertNotIn('default_telemetry_mode', self.hh.mmu.p.format_params())
        self.assertIn('default_telemetry_mode', self.hh.mmu.p.format_params(include_hidden=True))

    def test_mmu_telemetry_command_sets_and_reports_the_mode(self):
        webhooks = self.hh.printer.lookup_object('webhooks')
        self.hh.run_gcode('MMU_TELEMETRY MODE=on')
        self.assertEqual(self.hh.mmu.telemetry_api.stream.record_mode, 'on')
        self.assertEqual([c[0] for c in webhooks.calls if c[0] == 'mmu_telemetry_wake'], ['mmu_telemetry_wake'])
        self.hh.run_gcode('MMU_TELEMETRY MODE=off')
        self.assertEqual(self.hh.mmu.telemetry_api.stream.record_mode, 'off')
        self.hh.run_gcode('MMU_TELEMETRY')                        # Reports only
        self.assertEqual(self.hh.mmu.telemetry_api.stream.record_mode, 'off')
        with self.assertRaises(Exception):
            self.hh.run_gcode('MMU_TELEMETRY MODE=sometimes')

    def test_current_checkpoint_matches_moonraker_history_without_old_events(self):
        from components.mmu_telemetry_store import TelemetryHistory
        self.subscribe()
        self.hh.mmu.gate_selected = 1
        self.emit()
        history = TelemetryHistory()
        history.append(self.stream.capture.read())
        for mode in ('start', 'current'):
            source = self.stream.capture.read(history=mode)
            self.assertEqual(source, history.read(history=mode))
        current = history.read(history='current')
        self.assertEqual(len(current['records']), 1)
        self.assertEqual(current['records'][0]['state']['printer']['mmu']['gate'], 1)


class TestOneToolchangeWithRealCommands(unittest.TestCase):
    """MODE=toolchange against the commands themselves: where a load begins and an unload is done is read
    from what they really record."""
    def setUp(self):
        self.hh = session('boxturtle')
        self.hh.boot(calibrate=True, selected_gate=0)
        for gate in range(3):
            self.hh.place_filament(gate, position=-40.)
            self.hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
        self.hh.heat_extruder(220)
        self.hh.run_gcode('MMU_TEST_CONFIG purge_macro=""')
        from extras.mmu.telemetry.stream import TelemetryStream
        self.stream = TelemetryStream(self.hh.mmu)

    def tearDown(self):
        self.stream.close()
        self.hh.close()

    def record(self, *commands):
        """Arm, run the commands, and return the marks, each with the event after it, and the mode left."""
        self.stream.set_record_mode('toolchange')
        self.stream.subscribe('console', lambda batch: None, lambda: False)
        for command in commands:
            self.hh.run_gcode(command)
        records = self.stream.capture.read()['records']
        kinds = ('toolchange', 'toolchange_end', 'recording_start', 'recording_end')
        detail = [(r['event'], r.get('command') or r.get('reason') or '',
                   records[i + 1]['event'] if i + 1 < len(records) else None)
                  for i, r in enumerate(records) if r['event'] in kinds]
        mode = self.stream.record_mode
        self.stream.set_record_mode('off')
        self.stream.unsubscribe('console')
        return [mark[:2] for mark in detail], detail, mode

    def test_a_load_with_nothing_loaded_begins_it_and_the_next_toolchange_ends_it_at_its_unload(self):
        marks, detail, mode = self.record('MMU_CHANGE_TOOL TOOL=0', 'MMU_CHANGE_TOOL TOOL=0', 'MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(marks, [
            ('toolchange', 'MMU_CHANGE_TOOL'), ('recording_start', ''), ('toolchange_end', 'MMU_CHANGE_TOOL'),
            ('toolchange', 'MMU_CHANGE_TOOL'), ('toolchange_end', 'MMU_CHANGE_TOOL'),  # Already loaded: nothing done
            ('toolchange', 'MMU_CHANGE_TOOL'), ('recording_end', 'unloaded'), ('toolchange_end', 'MMU_CHANGE_TOOL')])
        self.assertEqual(detail[0][2], 'recording_start')        # Straight after the command's own start
        self.assertEqual(mode, 'off')

    def test_armed_with_a_tool_loaded_it_begins_inside_the_toolchange_and_ends_with_the_unload(self):
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        marks, detail, mode = self.record('MMU_CHANGE_TOOL TOOL=1', 'MMU_UNLOAD')
        self.assertEqual(marks, [
            ('toolchange', 'MMU_CHANGE_TOOL'), ('recording_start', ''), ('toolchange_end', 'MMU_CHANGE_TOOL'),
            ('toolchange', 'MMU_UNLOAD'), ('toolchange_end', 'MMU_UNLOAD'), ('recording_end', 'unloaded')])
        self.assertNotEqual(detail[0][2], 'recording_start')     # The old tool is unloaded first
        self.assertEqual(mode, 'off')

    def test_an_unload_that_fails_ends_it_and_says_so(self):
        # The command catches its own error and hands it to handle_mmu_error(), so nothing is raised
        # through the scope that marks the command's end: the recording was left open, and the mode armed
        self.stream.set_record_mode('toolchange')
        self.stream.subscribe('console', lambda batch: None, lambda: False)
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        self.hh.filament().jam(0, behind=300.)
        self.hh.run_gcode('MMU_UNLOAD')
        records = self.stream.capture.read()['records']
        ends = [r for r in records if r['event'] == 'toolchange_end']
        self.assertEqual([r['status'] for r in ends], ['completed', 'error'])
        self.assertEqual([r['reason'] for r in records if r['event'] == 'recording_end'], ['error'])
        self.assertEqual(self.stream.record_mode, 'off')

    def fail_capture(self):
        from unittest import mock
        failed = self.stream.capture
        with mock.patch.object(failed, 'state_provider', side_effect=RuntimeError('boom')):
            self.hh.mmu.movement_telemetry.state_changed()
        self.assertTrue(failed.failed)
        self.stream.pump()
        self.assertIsNot(self.stream.capture, failed)

    def recording_marks(self):
        return [(r['event'], r.get('reason')) for r in self.stream.capture.read()['records']
                if r['event'] in ('recording_start', 'recording_end')]

    def test_a_capture_that_fails_ends_the_recording_under_way_as_an_error(self):
        # The replacement took the mode and not the recording: the unload did not end it, and the next
        # load began a second one. What the failed capture knew of it may be stale, so it is ended there
        self.stream.set_record_mode('toolchange')
        self.stream.subscribe('console', lambda batch: None, lambda: False)
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        self.fail_capture()
        records = self.stream.capture.read()['records']
        tail = [(r['event'], r.get('reason') or r.get('mode')) for r in records
                if r['event'] in ('recording_end', 'record_mode')][-2:]
        self.assertEqual(tail, [('recording_end', 'error'), ('record_mode', 'off')])
        self.assertEqual(self.stream.record_mode, 'off')
        self.assertIsNone(self.stream.capture.recording)
        self.hh.run_gcode('MMU_UNLOAD')
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=1')
        self.assertEqual(self.recording_marks(), [('recording_end', 'error')])

    def test_a_capture_that_fails_before_a_recording_begins_leaves_it_armed(self):
        self.stream.set_record_mode('toolchange')
        self.stream.subscribe('console', lambda batch: None, lambda: False)
        self.fail_capture()
        self.assertEqual(self.stream.record_mode, 'toolchange')
        self.assertEqual(self.recording_marks(), [])
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.recording_marks(), [('recording_start', None), ('recording_end', 'unloaded')])
        self.assertEqual(self.stream.record_mode, 'off')

    def test_an_unload_alone_leaves_it_armed(self):
        self.hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        marks, detail, mode = self.record('MMU_UNLOAD')
        self.assertEqual(marks, [('toolchange', 'MMU_UNLOAD'), ('toolchange_end', 'MMU_UNLOAD')])
        self.assertEqual(mode, 'toolchange')
