# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Printer-independent replay checkpoints and rotated JSONL recording.
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
import asyncio
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from copy import deepcopy
import json
import logging
from pathlib import Path


# The Moonraker process cannot import extras.mmu, so this mirrors capture.apply_changes.
def apply_delta(state, changes):
    for change in changes:
        target = state
        for key in change['path'][:-1]:
            target = target.setdefault(key, {})
        key = change['path'][-1]
        if change.get('remove'):
            target.pop(key, None)
        else:
            target[key] = deepcopy(change['value'])


# The sync controller's records (extras/mmu/telemetry/README.md). They are not moves: a browser is sent them
# only if it asks, and they are counted apart from the moves kept for a browser that joins late
SYNC_FEEDBACK_EVENTS = frozenset(('sync_feedback', 'sync_feedback_reset', 'flowguard'))
SYNC_FEEDBACK_HISTORY = 3600  # Updates of each unit kept in a checkpoint: about half an hour of printing


def keep_sync_feedback(header, record):
    """Add a record of the sync controller that is leaving the records kept to what a checkpoint says the
    controller did, in the form Happy Hare gives it in a session record: this mirrors mmu_sync_feedback.py."""
    event = record['event']
    if event not in ('sync_feedback', 'sync_feedback_reset'):
        return
    kept = header.setdefault('sync_feedback_history', [])
    unit = next((entry for entry in kept if entry['unit'] == record['unit']), None)
    if event == 'sync_feedback_reset':
        if unit is None:
            unit = dict(unit=record['unit'], columns=list(record.get('columns') or ()), rows=[], resets=[], marks=[])
            kept.append(unit)
        said = {key: value for key, value in record.items() if key not in ('event', 'sequence', 'timestamp')}
        unit['resets'].append(dict(said, row=len(unit['rows'])))
        return
    if unit is None:
        return  # Nothing says what its numbers are
    rows = unit['rows']
    marks = {key: record[key] for key in ('autotune', 'rd_note', 'trigger', 'reason', 'source') if key in record}
    if marks:
        unit['marks'].append(dict(marks, row=len(rows)))
    rows.append([record['timestamp'], record['gate']] + list(record['v']))
    spare = len(rows) - SYNC_FEEDBACK_HISTORY
    if spare >= SYNC_FEEDBACK_HISTORY // 8:  # Trimmed a stretch at a time, not at every update
        del rows[:spare]
        unit['marks'] = [dict(mark, row=mark['row'] - spare) for mark in unit['marks'] if mark['row'] >= spare]
        # The run the oldest row belongs to is still described: its reset stands before the first row
        gone = [reset for reset in unit['resets'] if reset['row'] <= spare]
        unit['resets'] = ([dict(gone[-1], row=0)] if gone else []) + [
            dict(reset, row=reset['row'] - spare) for reset in unit['resets'] if reset['row'] > spare]


class TelemetryHistory:
    def __init__(self, limit=6000, sync_feedback_limit=SYNC_FEEDBACK_HISTORY):
        self.limit = limit  # Records of moves and state kept
        self.sync_feedback_limit = sync_feedback_limit  # The sync controller's records kept among them
        self.header = None
        self.records = deque()
        self.updates = 0  # How many of the records kept are the sync controller's
        self.header_updates = 0  # How many of this session's records before those kept were

    def append(self, batch):
        committed = []
        for record in batch['records']:
            if record['event'] == 'session':
                self.header = deepcopy(record)
                self.records.clear()
                self.updates = self.header_updates = 0
                committed.append(record)
            elif record['sequence'] > self.sequence:
                self.records.append(record)
                self.updates += record['event'] in SYNC_FEEDBACK_EVENTS
                committed.append(record)
                # The oldest goes first, whichever kind it is: what a browser is sent has no gaps
                while (len(self.records) - self.updates > self.limit or self.updates > self.sync_feedback_limit):
                    oldest = self.records.popleft()
                    if oldest['event'] in SYNC_FEEDBACK_EVENTS:
                        self.updates -= 1
                        self.header_updates += 1
                    self._advance(self.header, oldest)
        return committed

    @property
    def sequence(self):
        return self.records[-1]['sequence'] if self.records else self.header['sequence'] if self.header else 0

    @staticmethod
    def _advance(header, record):
        if record['event'] == 'state_delta':
            apply_delta(header['state'], record['changes'])
        elif record['event'] in SYNC_FEEDBACK_EVENTS:
            keep_sync_feedback(header, record)
        header.update(sequence=record['sequence'], timestamp=record['timestamp'], checkpoint=True)

    def read(self, after=None, limit=128, history='start', sync_feedback=True):
        """Without `sync_feedback` the sync controller's records are left out, and the rest numbered as if
        they had never been sent: a browser that does not know them would make a step of each, and one that
        met a gap in the numbers would stop. `after` and the numbers returned are then in that numbering."""
        if self.header is None:
            raise ValueError('Telemetry has no initial state')
        skipped = 0 if sync_feedback else self.header_updates
        first, last = self.header['sequence'] - skipped, self.sequence - skipped - (0 if sync_feedback else self.updates)
        reset = after is None or after < first or after > last
        header = deepcopy(self.header) if reset else None
        if reset and history == 'current':
            for record in self.records:
                self._advance(header, record)
        if reset and not sync_feedback:
            header.pop('sync_feedback_history', None)
            header['sequence'] = last if history == 'current' else first
        cursor = header['sequence'] if reset else after
        records = [header] if reset else []
        more = False
        for record in self.records:
            if not sync_feedback:
                if record['event'] in SYNC_FEEDBACK_EVENTS:
                    skipped += 1
                    continue
                if skipped:
                    record = dict(record, sequence=record['sequence'] - skipped)
            if record['sequence'] > cursor:
                if len(records) >= limit:
                    more = True
                    break
                records.append(record)
        return dict(schema='happy_hare.motion', version=1, session_id=self.header['session_id'],
                    reset=reset, more=more, records=records)


class TelemetryRecorder:
    """Called only on a dedicated worker. Every rotated file is independently replayable."""
    def __init__(self, path, max_bytes, backups, mode='off'):
        self.path = Path(path)
        self.max_bytes, self.backups = max_bytes, backups
        self.header = None
        self.file = None
        self.size = 0  # Bytes of records written since the file's checkpoint, which is not counted
        self.active_moves = set()
        self.command = None  # The start record of the load, unload or toolchange command under way
        self.mode = mode  # on, toolchange (one tool's load, print and unload, then off) or off; Klipper decides

    def fresh(self):
        """The same destination and limits with nothing open, for a recording that starts over"""
        return TelemetryRecorder(self.path, self.max_bytes, self.backups)

    def _rotate(self):
        if self.file:
            self.file.close()
            self.file = None
        for index in range(self.backups, 0, -1):
            source = self.path if index == 1 else Path(str(self.path) + '.' + str(index-1))
            target = Path(str(self.path) + '.' + str(index))
            if source.exists():
                source.replace(target)
        self.file = self.path.open('w', encoding='utf-8')
        self.size = 0

    def _line(self, record):
        line = json.dumps(record, allow_nan=False, separators=(',', ':')) + '\n'
        self.file.write(line)
        self.size += len(line.encode('utf-8'))

    def _checkpoint(self, record):
        """Write a baseline. It is not counted against max_bytes: it holds what the sync controller did, which
        can be more than a small limit, and every record after it would then begin another file."""
        self._line(record)
        self.size = 0

    def set_mode(self, mode):
        if mode == self.mode:
            return  # Saying it again must not close and rotate the log
        self.close()
        self.mode = mode
        if mode == 'on' and self.header is not None:
            self._rotate()
            self._checkpoint(self.header)

    def write(self, records):
        for record in records:
            if record['event'] == 'record_mode':
                self.set_mode(record['mode'])
                continue
            if record['event'] == 'session':
                self.header = deepcopy(record)
                self.active_moves.clear()
                if self.mode == 'on':
                    self._rotate()
                    self._checkpoint(record)
                elif self.mode == 'toolchange':
                    self.command = None
                    if self.file is not None:
                        self._checkpoint(record)  # A new baseline inside a segment: the Happy Hare Console restarts its replay here
                continue
            if self.header is None:
                raise ValueError('Recording requires an initial checkpoint')
            if self.mode == 'toolchange':
                self._write_toolchange(record)
            elif self.mode == 'on':
                self._write_on(record)
            else:
                TelemetryHistory._advance(self.header, record)
            if record['event'] == 'toolchange':
                self.command = record
            elif record['event'] == 'toolchange_end':
                self.command = None
        if self.file:
            self.file.flush()

    def _write_on(self, record):
        if self.size >= self.max_bytes and not self.active_moves:
            self._rotate()
            self._checkpoint(self.header)
        self._line(record)
        if record['event'] in ('movement_start', 'selector_movement_start'):
            self.active_moves.add(record['move_id'])
        elif record['event'] in ('movement_outcome', 'selector_movement_outcome'):
            self.active_moves.discard(record['move_id'])
        TelemetryHistory._advance(self.header, record)

    def _write_toolchange(self, record):
        """One tool's load, print and unload: its own file, from Klipper's recording_start record. Klipper's
        record_mode off closes it. A long one is split by size as any recording is."""
        if self.file is None:
            if record['event'] != 'recording_start':
                TelemetryHistory._advance(self.header, record)
                return
            # What the sync controller did with earlier tools is not part of this one
            self.header.pop('sync_feedback_history', None)
            self._rotate()
            self._checkpoint(self.header)
            if self.command is not None:
                # The command that is loading began before the file did. Its start record stands where
                # this one does, so that the Happy Hare Console names the toolchange and can go to it
                record = dict(self.command, sequence=record['sequence'], timestamp=record['timestamp'])
            self._line(record)
            TelemetryHistory._advance(self.header, record)
            return
        self._write_on(record)

    def close(self):
        if self.file:
            self.file.close()
            self.file = None


class TelemetryWriter:
    """Bounded asynchronous handoff; all file operations stay on one worker."""
    def __init__(self, recorder, failed, capacity=64):
        self.recorder, self.failed = recorder, failed
        self.queue = asyncio.Queue(maxsize=capacity)
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='mmu-telemetry')
        self.task = asyncio.create_task(self._run())
        self.stopped = False

    def submit(self, records):
        if self.stopped:
            return
        try:
            self.queue.put_nowait(records)
        except asyncio.QueueFull:
            self.stopped = True
            self.failed('disk writer queue is full')

    async def _run(self):
        loop = asyncio.get_running_loop()
        while True:
            records = await self.queue.get()
            try:
                if records is None:
                    return
                await loop.run_in_executor(self.executor, self.recorder.write, records)
            except Exception:
                self.stopped = True
                logging.exception('MMU telemetry recording stopped')
                self.failed('unable to write log')
                while not self.queue.empty():
                    self.queue.get_nowait()
                    self.queue.task_done()
            finally:
                self.queue.task_done()

    async def close(self):
        if self.task is None:
            return
        self.stopped = True
        # Drain before sending the stop signal: an I/O failure discards queued data.
        await self.queue.join()
        await self.queue.put(None)
        await self.task
        try:
            await asyncio.get_running_loop().run_in_executor(self.executor, self.recorder.close)
        finally:
            self.executor.shutdown(wait=False)
            self.task = None
