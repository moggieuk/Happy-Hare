# Happy Hare MMU Software
#
# Copyright (C) 2022-2026  moggieuk#6538 (discord)
#                          moggieuk@hotmail.com
#
# Goal: Versioned motion events, independent of console/file log verbosity.
#
# Subscribers run on the printer thread and must not block. A consumer exception
# is isolated from motion and detaches that consumer. Endpoints are controller
# observations, not proof of physical filament movement; encoder readings are
# reported separately. An outcome can mean queue submission, not queue completion.
#
# (\_/)
# ( *,*)
# (")_(") Happy Hare Ready
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
import contextlib
import copy
import functools
import logging
import uuid


class MovementTelemetry:
    def __init__(self, reactor):
        self.reactor = reactor
        self.session_id = uuid.uuid4().hex
        self.move_id = 0
        self.listeners = []
        self.operations = []
        self.toolchange_depth = 0
        self.toolchange_serial = 0  # Identifies a command's start and end records to the consumers

    def subscribe(self, callback):
        self.listeners.append(callback)
        def unsubscribe():
            if callback in self.listeners:
                self.listeners.remove(callback)
        return unsubscribe

    def emit(self, event, move_id, **fields):
        record = dict(move_id=move_id, event=event, timestamp=self.reactor.monotonic(), **fields)
        for callback in tuple(self.listeners):
            try:
                callback(copy.deepcopy(record))
            except Exception:
                logging.exception('Movement telemetry subscriber failed; detached')
                if callback in self.listeners:
                    self.listeners.remove(callback)
        return record

    def sync_feedback(self, event, timestamp, **fields):
        """A record of the sync controller: many a minute while printing, so it is handed to each
        consumer as it is, not copied, and is never changed by one. The caller gives the time, which is
        also the time it keeps the update under."""
        record = dict(event=event, timestamp=timestamp, **fields)
        for callback in tuple(self.listeners):
            try:
                callback(record)
            except Exception:
                logging.exception('Movement telemetry subscriber failed; detached')
                if callback in self.listeners:
                    self.listeners.remove(callback)
        return record

    def state(self, event, **fields):
        """State observations share the stream, but do not form movement pairs."""
        operation = self.operations[-1] if self.operations else None
        start = operation.start_record if operation else None
        return self.emit(event, start['move_id'] if start else None, **fields)

    def toolchange_start(self, **fields):
        """Bracket a load, unload or toolchange command; nested commands share the outermost pair."""
        self.toolchange_depth += 1
        if self.toolchange_depth == 1:
            self.toolchange_serial += 1
            if self.listeners:
                self.state('toolchange', toolchange_id=self.toolchange_serial, **fields)

    def toolchange_end(self, **fields):
        self.toolchange_depth = max(0, self.toolchange_depth - 1)
        if self.toolchange_depth == 0 and self.listeners:
            self.state('toolchange_end', toolchange_id=self.toolchange_serial, **fields)

    def config_changed(self, scope, name, value):
        """A tunable value changed at runtime. Scope is the owning config section name."""
        if self.listeners:
            self.state('config_changed', scope=scope, name=name, value=value)

    def gate_map_changed(self):
        """The gate map was edited: the capture reads it now, not at whatever event comes next."""
        if self.listeners:
            self.state('gate_map_changed')

    def state_changed(self):
        """State the capture reads changed with no event of its own: it is read now."""
        if self.listeners:
            self.state('state_changed')

    def print_changed(self, event, **fields):
        """A print began (print_start) or ended (print_end): said in the stream, where the state
        the capture reads only says what the print's state now is."""
        if self.listeners:
            self.state(event, **fields)

    def command_end(self):
        """A command has finished: the capture reads what it changed without an event of its own."""
        if self.listeners:
            self.state('command_end')

    @property
    def current(self):
        return self.operations[-1]

    @contextlib.contextmanager
    def operation(self):
        operation = MovementOperation(self)
        self.operations.append(operation)
        try:
            yield operation
        except BaseException as exc:
            operation.finish(status='error', error=str(exc))
            raise
        finally:
            # Mark an unfinished start explicitly on early return.
            operation.finish(status='incomplete', error='No movement outcome reported')
            self.operations.pop()


class MovementOperation:
    def __init__(self, telemetry):
        self.telemetry = telemetry
        self.start_record = None
        self.finished = False
        self.error = None

    def start(self, **fields):
        if self.start_record is not None:
            raise RuntimeError('Movement already started')
        self.telemetry.move_id += 1
        self.start_record = self.telemetry.emit('movement_start', self.telemetry.move_id, **fields)

    def finish(self, **fields):
        if self.start_record is None or self.finished:
            return
        self.finished = True
        record = self.start_record
        outcome = dict(actual_mm=None, position_mm=None, homed=None,
                       encoder_mm=None, encoder_delta_mm=None, sensors=None,
                       error=self.error,
                       elapsed_s=max(0., self.telemetry.reactor.monotonic()-record['timestamp']))
        outcome.update(fields)
        self.telemetry.emit('movement_outcome', record['move_id'],
                            unit=record['unit'], gate=record['gate'], **outcome)


def movement_operation(function):
    """Guarantee a terminal outcome for every start, including exceptional exits."""
    @functools.wraps(function)
    def run(self, *args, **kwargs):
        with self.movement_telemetry.operation():
            return function(self, *args, **kwargs)
    return run
