# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Verify replay checkpoints and independently loadable rotated logs.
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
import json
from pathlib import Path
import tempfile
import unittest
from components.mmu_telemetry_store import TelemetryHistory, TelemetryRecorder


HEADER = dict(event='session', schema='happy_hare.motion', version=1,
              session_id='test', sequence=0, timestamp=0, state={'parameter': 10})

def event(seq, kind='cut', **fields):
    return dict(sequence=seq, timestamp=seq, event=kind, **fields)


class TestTelemetryStore(unittest.TestCase):
    def test_current_checkpoint_includes_edited_parameters(self):
        history = TelemetryHistory()
        history.append(dict(records=[HEADER, event(1, 'toolchange'), event(2, 'state_delta',
            changes=[dict(path=['parameter'], value=20)]), event(3, 'toolchange'), event(4)]))
        current = history.read(history='current')
        self.assertEqual([r['sequence'] for r in current['records']], [4])
        self.assertEqual(current['records'][0]['state'], {'parameter': 20})
        self.assertEqual(history.read()['records'][0]['state'], {'parameter': 10})

    def test_records_are_shared_but_the_checkpoint_is_a_copy(self):
        history = TelemetryHistory()
        record = event(1)
        history.append(dict(records=[HEADER, record]))
        batch = history.read(0)
        self.assertIs(batch['records'][0], record)
        batch = history.read()
        batch['records'][0]['state']['parameter'] = 99
        self.assertEqual(history.read()['records'][0]['state'], {'parameter': 10})

    def test_rollover_checkpoint(self):
        history = TelemetryHistory(2)
        history.append(dict(records=[HEADER, event(1, 'state_delta', changes=[dict(path=['parameter'],value=30)]),event(2),event(3)]))
        self.assertEqual(history.read(0)['records'][0]['state'], {'parameter':30})

    def test_each_rotated_file_has_current_baseline_and_startup_preserves_log(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'motion.jsonl'
            recorder = TelemetryRecorder(path, 1, 3, 'on')
            recorder.write([HEADER, event(1, 'state_delta', changes=[dict(path=['parameter'],value=40)]), event(2)])
            recorder.close()
            records = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual(records[0]['state'], {'parameter':40})
            self.assertEqual([r['sequence'] for r in records], [1,2])
            recorder = TelemetryRecorder(path, 10000, 3, 'on')
            recorder.write([HEADER]); recorder.close()
            self.assertEqual(json.loads(Path(str(path)+'.1').read_text().splitlines()[0])['state'], {'parameter':40})

    def test_toolchange_mode_records_from_klippers_start_to_its_mode_off(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'motion.jsonl'
            path.write_text('older\n')
            recorder = TelemetryRecorder(path, 10000, 3, 'toolchange')
            recorder.write([HEADER, event(1, 'state_delta', changes=[dict(path=['parameter'],value=50)]), event(2),
                            event(3, 'toolchange', toolchange_id=7, label='T1'), event(4, 'recording_start'), event(5),
                            event(6, 'state_delta', changes=[dict(path=['parameter'],value=60)]),
                            event(7, 'toolchange_end'), event(8), event(9, 'recording_end', reason='unloaded'),
                            event(10, 'record_mode', mode='off'), event(11)])  # Klipper says when it is over
            lines = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual([r['event'] for r in lines], ['session', 'toolchange', 'cut', 'state_delta', 'toolchange_end',
                                                           'cut', 'recording_end'])
            self.assertEqual(lines[0]['state'], {'parameter': 50})              # Known state where the recording begins
            # The command that is loading is named in the file, where the start mark was: no number is missing
            self.assertEqual((lines[1]['toolchange_id'], lines[1]['label']), (7, 'T1'))
            self.assertEqual([r['sequence'] for r in lines], [3, 4, 5, 6, 7, 8, 9])
            self.assertEqual(Path(str(path)+'.1').read_text(), 'older\n')       # One slot in the rolling set
            self.assertEqual(recorder.mode, 'off')
            self.assertIsNone(recorder.file)

    def test_a_command_with_no_start_mark_opens_no_file_and_stays_armed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'motion.jsonl'
            recorder = TelemetryRecorder(path, 10000, 3, 'toolchange')
            recorder.write([HEADER, event(1, 'toolchange'), event(2), event(3, 'toolchange_end')])  # An unload, say
            self.assertFalse(path.exists())
            self.assertEqual(recorder.mode, 'toolchange')

    def test_a_long_toolchange_recording_is_split_by_size_and_each_piece_replays(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'motion.jsonl'
            recorder = TelemetryRecorder(path, 400, 20, 'toolchange')
            reset = event(3, 'sync_feedback_reset', unit='unit0', gate=1, hard=True, columns=['d_mm'])
            ticks = [event(4 + i, 'sync_feedback', unit='unit0', gate=1, v=[i]) for i in range(12)]
            earlier = event(1, 'sync_feedback_reset', unit='unit0', gate=0, hard=True, columns=['d_mm'])
            recorder.write([HEADER, earlier, event(2, 'recording_start'), reset] + ticks)
            recorder.close()
            names = sorted(Path(directory).iterdir(), key=lambda piece: -int(piece.suffix[1:] or 0) if piece.suffix != '.jsonl' else 0)
            pieces = [[json.loads(line) for line in piece.read_text().splitlines()] for piece in names]
            self.assertGreater(len(pieces), 2)
            self.assertEqual([piece[0]['event'] for piece in pieces], ['session'] * len(pieces))
            self.assertNotIn('sync_feedback_history', pieces[0][0])   # An earlier tool's is not part of this one
            for piece in pieces[1:]:
                kept = piece[0]['sync_feedback_history'][0]
                self.assertEqual((kept['unit'], kept['columns'], kept['resets'][0]['row']), ('unit0', ['d_mm'], 0))
                self.assertEqual(kept['resets'][0]['gate'], 1)
                # What the piece's checkpoint holds and what follows it are every update so far, once
                updates = [row[2] for row in kept['rows']] + [r['v'][0] for r in piece[1:]]
                self.assertEqual(updates, list(range(len(updates))))
                self.assertEqual(piece[1]['sequence'], piece[0]['sequence'] + 1)
            self.assertEqual(updates, list(range(12)))

    def test_a_checkpoint_larger_than_the_size_limit_does_not_rotate_the_log_at_every_record(self):
        # The checkpoint holds what the sync controller did, which can be more than a small max_log_size:
        # counted against the limit, every record after it began a new file and pushed an older one out
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'motion.jsonl'
            recorder = TelemetryRecorder(path, 2000, 3, 'on')
            reset = event(1, 'sync_feedback_reset', unit='unit0', gate=1, hard=True, columns=['d_mm'])
            ticks = [event(2 + i, 'sync_feedback', unit='unit0', gate=1, v=[i]) for i in range(400)]
            recorder.write([HEADER, reset] + ticks)
            recorder.close()
            pieces = [[json.loads(line) for line in piece.read_text().splitlines()]
                      for piece in Path(directory).iterdir()]
            self.assertEqual(len(pieces), 4)                          # The file and its three backups
            for piece in pieces:
                self.assertEqual(piece[0]['event'], 'session')
            self.assertTrue(any(len(json.dumps(piece[0])) > 2000 for piece in pieces))
            # Every file but the one still being written holds its checkpoint and then a limit's worth of records
            closed = sorted(pieces, key=lambda piece: piece[0]['sequence'])[:-1]
            for piece in closed:
                self.assertGreaterEqual(sum(len(json.dumps(r, separators=(',', ':'))) + 1 for r in piece[1:]), 2000)

    def test_off_mode_writes_nothing_but_tracks_state(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'motion.jsonl'
            recorder = TelemetryRecorder(path, 10000, 3)
            recorder.write([HEADER, event(1, 'state_delta', changes=[dict(path=['parameter'],value=70)])])
            self.assertFalse(path.exists())
            self.assertEqual(recorder.header['state'], {'parameter': 70})

    def test_record_mode_records_switch_the_recorder_in_stream_order(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'motion.jsonl'
            recorder = TelemetryRecorder(path, 10000, 3)
            recorder.write([HEADER, event(1, 'record_mode', mode='on'), event(2), event(3, 'record_mode', mode='off'), event(4)])
            self.assertEqual([r['event'] for r in map(json.loads, path.read_text().splitlines())], ['session', 'cut'])
            self.assertEqual(recorder.mode, 'off')
            self.assertIsNone(recorder.file)

    def test_repeating_a_mode_does_not_rotate_the_log(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'motion.jsonl'
            recorder = TelemetryRecorder(path, 10000, 3)
            recorder.write([HEADER, event(1, 'record_mode', mode='on'), event(2), event(3, 'record_mode', mode='on'), event(4)])
            self.assertEqual([r['event'] for r in map(json.loads, path.read_text().splitlines())], ['session', 'cut', 'cut'])
            self.assertFalse(Path(str(path)+'.1').exists())

    def test_a_new_baseline_inside_a_toolchange_recording_is_written_to_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'motion.jsonl'
            recorder = TelemetryRecorder(path, 10000, 3, 'toolchange')
            reset = dict(HEADER, state={'parameter': 80}, sequence=10, checkpoint=True)
            recorder.write([HEADER, event(1, 'toolchange'), event(2, 'recording_start'), event(3), reset, event(11),
                            event(12, 'toolchange_end')])
            lines = [json.loads(line) for line in path.read_text().splitlines()]
            self.assertEqual([r['event'] for r in lines], ['session', 'toolchange', 'cut', 'session', 'cut', 'toolchange_end'])
            self.assertEqual(lines[3]['state'], {'parameter': 80})

    # The sync controller's records

    def flow(self, count, start=1, gate=0):
        reset = event(start, 'sync_feedback_reset', unit='unit0', gate=gate, tool=gate, hard=True, columns=['d_mm'])
        return [reset] + [event(start + 1 + i, 'sync_feedback', unit='unit0', gate=gate, v=[i]) for i in range(count)]

    def test_the_sync_controllers_records_do_not_push_moves_out_of_what_is_kept(self):
        history = TelemetryHistory(limit=4, sync_feedback_limit=10)
        history.append(dict(records=[HEADER, event(1), event(2)] + self.flow(8, start=3)))
        self.assertEqual([r['sequence'] for r in history.read()['records']], list(range(0, 12)))
        self.assertNotIn('sync_feedback_history', history.header)

    def test_updates_that_leave_are_kept_in_the_checkpoint_as_happy_hare_gives_them(self):
        history = TelemetryHistory(limit=4, sync_feedback_limit=3)
        records = self.flow(6)
        records[3].update(trigger='clog', reason='why')
        history.append(dict(records=[HEADER] + records))
        batch = history.read()
        kept = batch['records'][0]['sync_feedback_history']
        self.assertEqual(len(kept), 1)
        self.assertEqual((kept[0]['unit'], kept[0]['columns']), ('unit0', ['d_mm']))
        self.assertEqual(kept[0]['rows'], [[2, 0, 0], [3, 0, 1], [4, 0, 2]])     # time, gate, then the numbers
        self.assertEqual([(r['row'], r['gate'], r['hard']) for r in kept[0]['resets']], [(0, 0, True)])
        self.assertEqual(kept[0]['marks'], [dict(trigger='clog', reason='why', row=2)])
        self.assertEqual([r['sequence'] for r in batch['records']], [4, 5, 6, 7])  # The checkpoint, then what is still kept
        # A browser that joins at the current state is given all of them in the checkpoint
        current = history.read(history='current')['records']
        self.assertEqual(len(current), 1)
        self.assertEqual([row[2] for row in current[0]['sync_feedback_history'][0]['rows']], list(range(6)))
        self.assertEqual(len(history.header['sync_feedback_history'][0]['rows']), 3)  # Reading it changed nothing

    def test_the_oldest_updates_kept_in_a_checkpoint_give_way_and_their_run_is_still_described(self):
        from components import mmu_telemetry_store as store
        header = dict(HEADER)
        limit = store.SYNC_FEEDBACK_HISTORY
        records = self.flow(limit + limit // 8 + 5)
        records.insert(10, event(0, 'sync_feedback_reset', unit='unit0', gate=0, hard=False, columns=['d_mm']))
        records[limit + 20].update(rd_note='late')
        for record in records:
            store.keep_sync_feedback(header, record)
        kept = header['sync_feedback_history'][0]
        self.assertLessEqual(len(kept['rows']), limit + limit // 8)
        self.assertEqual(kept['rows'][-1][2], limit + limit // 8 + 4)
        self.assertEqual([(r['row'], r['hard']) for r in kept['resets']], [(0, False)])
        note = kept['marks'][0]
        self.assertEqual(kept['rows'][note['row']][2], limit + 18)                # Still on the update it was made on

    def test_a_browser_that_does_not_ask_is_sent_no_sync_records_and_sees_no_gap(self):
        history = TelemetryHistory(limit=3, sync_feedback_limit=2)
        history.append(dict(records=[HEADER, event(1)] + self.flow(4, start=2) + [event(7), event(8)]))
        self.assertIn('sync_feedback_history', history.header)                    # Some have left what is kept
        plain = history.read(sync_feedback=False)
        self.assertEqual([r['event'] for r in plain['records']], ['session', 'cut', 'cut'])
        self.assertNotIn('sync_feedback_history', plain['records'][0])
        numbers = [r['sequence'] for r in plain['records']]
        self.assertEqual(numbers, list(range(numbers[0], numbers[0] + 3)))
        # It carries on from what it acknowledged, in its own numbering
        history.append(dict(records=self.flow(1, start=9) + [event(11)]))
        more = history.read(after=numbers[-1], sync_feedback=False)
        self.assertFalse(more['reset'])
        self.assertEqual([(r['event'], r['sequence']) for r in more['records']], [('cut', numbers[-1] + 1)])
        self.assertEqual(history.read(after=numbers[-1] + 1, sync_feedback=False)['records'], [])
        # The records themselves are not renumbered: a browser that asks is sent them as they came
        self.assertEqual(history.read(after=10)['records'][0]['sequence'], 11)
        current = history.read(history='current', sync_feedback=False)['records']
        self.assertEqual([r['sequence'] for r in current], [numbers[-1] + 1])

    def test_size_rotation_keeps_movement_pair_together(self):
        for kind in ('movement', 'selector_movement'):
            with self.subTest(kind=kind), tempfile.TemporaryDirectory() as directory:
                self.check_movement_pair_rotation(directory, kind)

    def check_movement_pair_rotation(self, directory, kind):
        path = Path(directory)/'motion.jsonl'
        recorder = TelemetryRecorder(path, 1, 3, 'on')
        recorder.write([HEADER, event(1, kind+'_start', move_id=1), event(2),
                        event(3, kind+'_outcome', move_id=1)])
        recorder.close()
        records = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertEqual([r['sequence'] for r in records], [0,1,2,3])


class TestTelemetryWriter(unittest.IsolatedAsyncioTestCase):
    async def test_close_during_failed_write_does_not_lose_stop_signal(self):
        import asyncio
        import threading
        from components.mmu_telemetry_store import TelemetryWriter
        entered, release = threading.Event(), threading.Event()
        warnings = []
        class BrokenRecorder:
            closed = False
            def write(self, records):
                entered.set()
                release.wait(2)
                raise OSError('disk failed')
            def close(self): self.closed = True
        recorder = BrokenRecorder()
        writer = TelemetryWriter(recorder, warnings.append)
        writer.submit([HEADER])
        while not entered.is_set():
            await asyncio.sleep(.001)
        closing = asyncio.create_task(writer.close())
        await asyncio.sleep(0)
        release.set()
        await asyncio.wait_for(closing, 2)
        self.assertTrue(recorder.closed)
        self.assertEqual(warnings, ['unable to write log'])
        await writer.close()

class TestEncoderTripInACheckpoint(unittest.TestCase):
    def test_which_detector_tripped_is_kept_with_the_mark(self):
        from components import mmu_telemetry_store as store
        header = {}
        store.keep_sync_feedback(header, dict(event='sync_feedback_reset', unit='unit0', gate=0, columns=['d_mm']))
        store.keep_sync_feedback(header, dict(event='sync_feedback', unit='unit0', gate=0, timestamp=1., v=[0.],
                                              trigger='clog', reason='why', source='encoder'))
        self.assertEqual(header['sync_feedback_history'][0]['marks'],
                         [dict(trigger='clog', reason='why', source='encoder', row=0)])

