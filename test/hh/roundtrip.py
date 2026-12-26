# Happy Hare test harness - the Klipper <-> Moonraker round trip.
#
# Runs the real MmuController (Klipper, sync/greenlet) and the real MmuServer
# (Moonraker, async/asyncio) in ONE process and closes the bidirectional contract.
#
# WHY TWO QUEUES RATHER THAN DIRECT CALLS. Production is fire-and-forget in both
# directions: Klipper's webhooks.call_remote_method hands off and returns
# immediately, and Moonraker's klippy_apis.run_gcode is awaited on Moonraker's own
# loop. Calling straight through would (a) let a Klipper gcode handler re-enter
# Moonraker mid-await, and (b) require nesting an asyncio loop inside a greenlet
# reactor callback. So each direction gets a queue and settle() alternates draining
# them until both are empty. That reproduces production ordering while staying fully
# deterministic - no sleeps, no nesting, no races.
#
#     Klipper                                    Moonraker
#     -------                                    ---------
#     webhooks.call_remote_method(...)  --->  webhooks.inbox
#                                                  |  settle() drains
#                                                  v
#                                             MmuServer.<method>(**kwargs)
#                                                  |
#     gcode.run_script("MMU_GATE_MAP ...") <---  klippy_apis.queue
#          ^  settle() drains
#
# A THIRD QUEUE, for TD-1 only. Its reply may not go through the gcode queue - Happy
# Hare wants the measurement during a command that is already running - so mmu_server
# answers the 'mmu/td1' endpoint instead:
#
#     webhooks.deliver("mmu/td1", ...) <---  klippy_apis.endpoint_queue
#          ^  settle() drains
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging

from .bootstrap import Session
from .moonraker import MoonrakerHarness

# Klipper calls this but mmu_server does NOT register it - Moonraker's own built-in
# spoolman component serves it (extras/mmu/mmu_controller.py:3030). Without a stub
# here the round trip would raise on any spool activation.
BUILTIN_METHODS = ('spoolman_set_active_spool',)


class MoonrakerLink:
    """
    The bidirectional pump between one Session and one MoonrakerHarness.

    Separate from RoundTrip because RoundTrip OWNS the session it builds, and the console
    already owns its own - so the console attaches a link to that instead. Nothing here
    touches session construction or teardown.
    """

    def __init__(self, klipper, moonraker):
        self.klipper = klipper
        self.moonraker = moonraker
        self.builtin_calls = []      # calls to Moonraker's own components
        self._settling = False

    def settle(self, max_rounds=40):
        """
        Run the contract to quiescence: alternately deliver queued Klipper->Moonraker
        calls and queued Moonraker->Klipper gcode until neither side has work. This
        is what lets a test assert on the final state of an inherently async flow.
        """
        assert not self._settling, 'settle() is not reentrant'
        self._settling = True
        try:
            for round_num in range(max_rounds):
                progressed = False

                # Moonraker -> Klipper: gcode callbacks (MMU_GATE_MAP / MMU_LOG)
                for command in self.moonraker.klippy.drain():
                    logging.debug('roundtrip: klipper <- %s', command)
                    self.klipper.gcode.run_script(command)
                    progressed = True
                # Moonraker -> Klipper: endpoint replies (TD-1)
                for path, args in self.moonraker.klippy.drain_endpoints():
                    logging.debug('roundtrip: klipper <- %s %r', path, args)
                    self.klipper.webhooks.deliver(path, **(args or {}))
                    progressed = True
                # Let any timers those handlers armed run (LED flashes, pending warn)
                self.klipper.reactor.advance(0.)

                # Klipper -> Moonraker: remote method calls
                for name, kwargs in self.klipper.webhooks.drain():
                    logging.debug('roundtrip: moonraker <- %s(%r)', name, kwargs)
                    self._dispatch(name, kwargs)
                    progressed = True

                if not progressed:
                    return round_num
            raise AssertionError(
                'settle() did not quiesce in %d rounds - the two sides are ping-'
                'ponging. Last Klipper gcode: %r; last Moonraker calls: %r'
                % (max_rounds, self.moonraker.klippy.gcode[-3:],
                   self.klipper.webhooks.calls[-3:]))
        finally:
            self._settling = False

    def enable_td1_bridge(self):
        """
        Answer TD-1 polls in the caller's own stack instead of from the queue.

        MmuTd1Bridge.refresh() blocks on reactor.pause() waiting for its reply, and a
        pause from the main greenlet runs no timers here (reactor.py:_sys_pause), so a
        queued reply would never arrive. Opt-in, since it breaks the two-queue
        discipline: attach_moonraker turns it on, RoundTrip leaves it off. The cost is
        that Moonraker latency is no longer modelled.
        """
        self.klipper.webhooks.sinks['mmu_td1_request'] = self._pump_td1
        return self

    def _pump_td1(self, name, kwargs):
        """One TD-1 round trip, out and back, without touching the other two queues."""
        self._dispatch(name, kwargs)
        for path, args in self.moonraker.klippy.drain_endpoints():
            logging.debug('roundtrip: klipper <- %s %r', path, args)
            self.klipper.webhooks.deliver(path, **(args or {}))

    def _dispatch(self, name, kwargs):
        if name in BUILTIN_METHODS:
            self.builtin_calls.append((name, kwargs))
            # Moonraker's spoolman component holds the active spool, where a web page asks for it
            return self.moonraker.run(self.moonraker.server.spoolman.set_active_spool(kwargs.get('spool_id')))
        handler = self.moonraker.server.remote_methods.get(name)
        if handler is None:
            raise AssertionError(
                'Klipper called remote method %r which Moonraker does not register. '
                'Either mmu_server dropped it, or it belongs to a built-in Moonraker '
                'component and should be listed in roundtrip.BUILTIN_METHODS. '
                'Registered: %s'
                % (name, ', '.join(sorted(self.moonraker.server.remote_methods))))
        return self.moonraker.run(handler(**kwargs))

    def advance(self, seconds):
        """
        Advance BOTH clocks together, then settle. Klipper's reactor and Moonraker's
        miss-cache clock are independent, so moving only one would leave the two
        halves seeing an inconsistent world.
        """
        self.klipper.reactor.advance(seconds)
        self.moonraker.advance(seconds)
        self.settle()
        return self


class RoundTrip:
    """
    A joined Klipper + Moonraker session. Both halves are REAL Happy Hare code; only
    their surroundings are faked.
    """

    def __init__(self, profile='nfc_spoolman', spools=(), num_gates=4,
                 hostname='testprinter', klipper_kwargs=None,
                 moonraker_kwargs=None):
        self.klipper = Session(profile, **(klipper_kwargs or {}))
        self.moonraker = MoonrakerHarness(
            spools=list(spools), num_gates=num_gates, hostname=hostname,
            **(moonraker_kwargs or {}))
        self.link = MoonrakerLink(self.klipper, self.moonraker)

    # -- lifecycle ---------------------------------------------------------
    def __enter__(self):
        return self.boot()

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def boot(self):
        self.klipper.boot()
        self.moonraker.component_init()
        # Bootup itself calls out to Moonraker (_spoolman_sync /
        # _moonraker_sync_lane_data), so settle before handing back a quiet machine.
        self.settle()
        return self

    def close(self):
        self.moonraker.close()
        self.klipper.close()

    # -- the pump, on the link ---------------------------------------------
    @property
    def builtin_calls(self):
        return self.link.builtin_calls

    def settle(self, max_rounds=40):
        return self.link.settle(max_rounds)

    def _dispatch(self, name, kwargs):
        return self.link._dispatch(name, kwargs)

    def advance(self, seconds):
        self.link.advance(seconds)
        return self

    # -- driving -----------------------------------------------------------
    def run_gcode(self, script):
        self.klipper.gcode.run_script(script)
        self.settle()
        return self

    def present_tag(self, uid, gate=None, unit=0, deep=True, **metadata):
        """
        Inject a tag read at the exact point a real reader hands off, using HH's own
        _MMU_TEST NFC_READ=1 hook (extras/mmu/commands/mmu_dev_test.py:1148 ->
        nfc_manager._dispatch_lookup). Every reader-level guard is bypassed by
        construction, so this needs no reader hardware and no driver.

        gate=None targets the unit's shared reader; gate=N a per-gate reader.
        """
        parts = ['_MMU_TEST', 'NFC_READ=1', 'UID=%s' % uid,
                 'DEEP=%d' % (1 if deep else 0)]
        if gate is not None:
            parts.append('GATE=%d' % gate)
        else:
            parts.append('UNIT=%d' % unit)
        for key, value in metadata.items():
            parts.append('%s=%s' % (key.upper(), value))
        return self.run_gcode(' '.join(parts))

    # -- shortcuts ---------------------------------------------------------
    @property
    def mmu(self):
        return self.klipper.mmu

    @property
    def db(self):
        return self.moonraker.db

    @property
    def errors(self):
        return self.klipper.errors

    def gate_map_commands(self):
        return self.moonraker.klippy.commands('MMU_GATE_MAP')

    def remote_calls(self, name=None):
        if name is None:
            return list(self.klipper.webhooks.calls)
        return self.klipper.webhooks.calls_to(name)

    def led_effects(self, unit=0):
        """The LED manager's recorded per-segment effect state for a unit."""
        return dict(self.klipper.printer.lookup_object('mmu')
                    .led_manager.effect_state.get(unit, {}))


def roundtrip(**kwargs):
    return RoundTrip(**kwargs)
