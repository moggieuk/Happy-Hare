# Fake Klipper `klippy/extras/homing.py` for the Happy Hare test harness.
#
# This module must EXIST even for configs that never home, because
# extras/mmu/unit/selectors/__init__.py pkgutil-imports every selector module and
# mmu_linear_servo_selector.py:35 does `from ....homing import Homing, HomingMove`
# at module scope.
#
# HomingMove IS IMPLEMENTED, backed by the 1-D filament model
# (test/hh/filament.py). The contract it has to satisfy is set by
# MmuGenericRail.home (extras/mmu_stepper.py:414-459):
#
#     mstepper.set_position([forcepos, 0, 0, 0])
#     init_mcu_pos = mstepper.get_steppers()[0].get_mcu_position()
#     hmove = HomingMove(printer, endstops, mstepper)
#     hmove.homing_move([movepos, 0, 0, 0], speed)
#     ... optional retract + second homing_move, then check_no_movement() ...
#     trig_mcu_pos = <the stepper_positions entry matching this stepper>.trig_pos
#     travelled = (trig_mcu_pos - init_mcu_pos) * step_dist
#
# So we must: arm the endstops, decide where the first one trips, move the model and
# the stepper there, and record trig_pos. `mstepper` stands in for the toolhead and
# implements the ManualStepper-ish interface (get_position / set_position /
# get_steppers / get_last_move_time / drip_move / flush_step_generation).
#
# We do NOT call toolhead.drip_move: with no real motion system nothing would ever
# drive an endstop, so the trigger point is computed from the model instead. Motion
# fidelity (acceleration, step timing, drip pacing) is explicitly out of scope here.
#
# NO TRIGGER is signalled the same way real Klipper does - printer.command_error("No
# trigger on ... after full movement") - so HH's retry and error handling runs for
# real rather than being bypassed.
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging

import mcu as mcu_mod

HOMING_START_DELAY = 0.001
ENDSTOP_SAMPLE_TIME = .000015
ENDSTOP_SAMPLE_COUNT = 4


class StepperPosition:
    def __init__(self, stepper, endstop_name):
        self.stepper = stepper
        self.endstop_name = endstop_name
        self.stepper_name = stepper.get_name()
        self.start_pos = stepper.get_mcu_position()
        self.start_cmd_pos = stepper.mcu_to_commanded_position(self.start_pos)
        self.halt_pos = self.trig_pos = None

    def note_home_end(self, trigger_time=None):
        self.halt_pos = self.trig_pos = self.stepper.get_mcu_position()


def _expand(endstops):
    """
    Flatten any MmuCompoundEndstop into its children so the model can pick a winner
    among the real leaves. Returns [(endstop_obj, name), ...].

    MmuCompoundEndstop keeps `endstops` plus an `endstop_names` map
    (extras/mmu/mmu_sensor_utils.py:499-530); homing to a compound must be able to
    trip whichever child would physically fire first, which is the whole point of the
    first-wins design the NFC preload relies on.
    """
    flat = []
    for endstop, name in endstops:
        children = getattr(endstop, 'endstops', None)
        names = getattr(endstop, 'endstop_names', None)
        if children and names is not None:
            for child in children:
                flat.append((child, names.get(child, name)))
        else:
            flat.append((endstop, name))
    return flat


def _home_wait_all(endstops, print_time):
    """
    Close out every armed endstop, as real Klipper's HomingMove.homing_move does
    (it calls mcu_endstop.home_wait(move_end_print_time) on each endstop after the
    drip move, on both the hit and the miss path).

    HH's host-polled endstops rely on this: MmuVirtualEndstopSensor.home_wait
    clears the homing completion, and MmuNfcEndstop.home_wait stops the manager's
    presence probe. Skipping it left probe state armed after the move, which the
    real firmware path never does.

    Errors are swallowed: on the miss path home_wait raises "No trigger ..." by
    design, and the caller has its own command_error to raise. We only need the
    side effects.
    """
    for endstop, _name in endstops:
        home_wait = getattr(endstop, 'home_wait', None)
        if home_wait is None:
            continue
        try:
            home_wait(print_time)
        except Exception:
            pass


_NFC_POLL_TICK_LIMIT = 64


def _fire_nfc(endstop, eventtime):
    """
    Trip an NFC endstop the way the real thing does: by letting MmuNfcManager's poll
    discover the tag, rather than reaching in and completing the endstop ourselves.

    This matters because the poll loop IS the mechanism under test. A homing move ticks
    a non-blocking presence probe, and probe_poll() may answer None several times before
    a scan completes (see MmuNfcReader's probe contract) - behavior that only exists if
    something actually ticks it. Calling trigger_handler() directly would bypass the
    probe entirely and any test about it would be vacuous.

    The model has already been advanced to the trip point by the time we get here, so
    the tag is in the read window and the poll should find it within a few ticks. The
    tick budget only guards against looping forever on a genuine bug.

    Returns True if the poll tripped the endstop.
    """
    manager = getattr(endstop, '_poll_controller', None)
    if manager is None or getattr(manager, '_homing_endstop', None) is not endstop:
        return False        # Never armed (e.g. a disabled reader) - nothing to drive
    for _ in range(_NFC_POLL_TICK_LIMIT):
        manager._homing_poll(eventtime)
        if manager._homing_endstop is None:
            return True     # Detected: the poll disarmed itself
    raise AssertionError(
        'NFC presence probe never tripped %s after %d ticks, though the model says the '
        'tag is at the reader' % (endstop.name, _NFC_POLL_TICK_LIMIT))


def _fire(endstop, print_time, eventtime):
    """Trigger an endstop through whichever entry point its class provides."""
    if isinstance(endstop, mcu_mod.MCU_endstop):
        endstop.trigger(print_time)
        return True
    if type(endstop).__name__ == 'MmuNfcEndstop':
        if _fire_nfc(endstop, eventtime):
            return True
    handler = getattr(endstop, 'trigger_handler', None)
    if handler is not None:
        # Virtual sensors (MmuVirtualEndstopSensor and subclasses, incl. MmuNfcEndstop)
        # are driven by trigger_handler(eventtime, state)
        handler(eventtime, True)
        return True
    return False


class HomingMove:
    def __init__(self, printer, endstops, toolhead=None):
        self.printer = printer
        self.endstops = list(endstops)
        self.toolhead = toolhead
        self.stepper_positions = []

    def get_mcu_endstops(self):
        return [es for es, _name in self.endstops]

    def calc_toolhead_pos(self, kin_spos, offsets):
        raise NotImplementedError('calc_toolhead_pos is not needed by Happy Hare')

    def homing_move(self, movepos, speed, probe_pos=False,
                    triggered=True, check_triggered=True):
        toolhead = self.toolhead
        printer = self.printer
        reactor = printer.get_reactor()
        model = getattr(printer, 'harness_filament', None)
        gate = self._gate()
        # Sensor callbacks may alter sync while the homing move is in progress.
        self.filament_motor_mode = model._motion_mode(gate, '') if model is not None and gate is not None else None

        # A SELECTOR homing move, or a filament one? MmuGenericRail.home() passes the
        # MmuStepper it is homing as our 'toolhead', so the selector axes published by the
        # Session can be matched on identity. Non-None means this move is on the selector
        # carriage and has nothing to do with any gate's filament.
        axis = self._selector_axis()

        start_pos = toolhead.get_position()
        start_axis = start_pos[0]
        target_axis = movepos[0]
        delta = target_axis - start_axis
        print_time = toolhead.get_last_move_time()
        eventtime = reactor.monotonic()

        # Arm every endstop, exactly as Klipper does
        leaves = _expand(self.endstops)
        for endstop, _name in self.endstops:
            endstop.home_start(print_time, ENDSTOP_SAMPLE_TIME,
                               ENDSTOP_SAMPLE_COUNT, 1. / speed if speed else 0.001,
                               triggered=triggered)

        self.stepper_positions = [
            StepperPosition(stepper, name)
            for endstop, name in self.endstops
            for stepper in endstop.get_steppers()
        ]

        # THE TWO BRANCHES BELOW MUST STAY SEPARATE - do not "simplify" them into one.
        #
        # A SELECTOR move is resolved against the carriage's PHYSICAL position, because
        # start_axis is the frame rail.home() just rebased to `forcepos` and means nothing.
        # It then reports real travel through harness_note_motion and halts at `movepos`,
        # which is what real Klipper does for probe_pos=False and what leaves
        # MmuStepper.commanded_pos at position_endstop for _home_selector.
        #
        # A FILAMENT move is resolved against the filament model, which already tracks
        # position independently, and halts at start_axis + travel. That is the behavior the
        # whole filament/sensor model was built and validated against. HH measures it from
        # commanded coordinates (do_homing_move returns trig_pos/halt_pos); the travel is
        # registered on the stepper as well, for the position read back while it moves.
        if axis is not None:
            winner, travel = self._resolve_selector(axis, leaves, axis.carriage, delta)
        else:
            winner, travel = self._resolve(model, leaves, delta, triggered)
        # As Klipper's drip_move: until it halts, the stepper reports the whole move
        if hasattr(toolhead, 'commanded_pos'):
            toolhead.commanded_pos = target_axis

        # May be None: a filament homing move with NO gate selected is something a developer
        # can genuinely provoke (_MMU_TEST's movement probes do). _resolve already bails out on
        # it, but the miss path below used to reach FilamentPath.advance(None) and die on
        # `self.tip[None]`.
        gate = self._gate()

        if winner is None:
            # Full movement with no trigger. Move the model the whole way, leave the
            # axis at the target, then fail the way real Klipper does so HH's own
            # retry/error paths run.
            #
            # A selector move advances no filament: the carriage is a different axis, and
            # feeding its displacement into the gate model would push a gate's filament by
            # the selector's travel. Only the axis position matters here.
            if axis is not None:
                self._move_selector(axis, delta, speed)
            elif model is not None and gate is not None:
                self._advance_filament(
                    model, gate, delta, speed,
                    'homing MISS [%s]' % ','.join(n for _e, n in leaves))
            toolhead.set_position([target_axis, 0., 0., 0.])
            toolhead.flush_step_generation()
            _home_wait_all(self.endstops, print_time)
            names = ', '.join(name for _es, name in leaves)
            raise printer.command_error(
                'No trigger on %s after full movement' % (names or 'endstop',))

        endstop, name = winner
        signed = travel if delta > 0 else -travel
        if axis is not None:
            self._move_selector(axis, signed, speed)
            halt_axis = target_axis
        else:
            if model is not None and gate is not None:
                self._advance_filament(model, gate, signed, speed, 'homing -> %s' % name)
            halt_axis = start_axis + signed
        toolhead.set_position([halt_axis, 0., 0., 0.])
        toolhead.flush_step_generation()
        _fire(endstop, print_time, eventtime)
        logging.debug('homing: %s tripped after %.3fmm (axis %.3f -> %.3f)',
                      name, travel, start_axis, halt_axis)

        _home_wait_all(self.endstops, print_time)
        for sp in self.stepper_positions:
            sp.note_home_end(print_time)
        if probe_pos:
            # The trigger position, as real Klipper's probe_pos branch reports
            # it. The non-probe branch reports the move TARGET instead (its
            # `trigpos = movepos`), which is what a manual_home without probe_pos
            # does on Kalico - HH measures distances from trig_pos, so the two
            # must stay distinct here.
            return [halt_axis, 0., 0., 0.]
        return movepos

    def _resolve(self, model, leaves, delta, sought=True):
        """Pick the endstop that trips first, and how far the move gets."""
        if model is None or not delta:
            return None, None
        gate = self._gate()
        if gate is None:
            return None, None

        switch_names = []
        nfc_leaves = []
        for endstop, name in leaves:
            if 'mmu_nfc' in name or type(endstop).__name__ == 'MmuNfcEndstop':
                nfc_leaves.append((endstop, name))
            else:
                switch_names.append(name)

        candidates = []
        trip = model.trip_distance(gate, delta, switch_names, sought=sought)
        if trip is not None:
            name, distance = trip
            endstop = self._lookup(leaves, name)
            if endstop is not None:
                candidates.append((distance, endstop, name))

        # An NFC "endstop" trips on tag presence rather than a switch position
        for endstop, name in nfc_leaves:
            distance = model.nfc_trip_distance(gate, delta)
            if distance is not None:
                candidates.append((distance, endstop, name))

        if not candidates:
            return None, None
        candidates.sort(key=lambda c: c[0])
        distance, endstop, name = candidates[0]
        return (endstop, name), distance

    def _selector_axis(self):
        """
        The SelectorAxis whose stepper we are homing, or None for a filament-path move.

        Matched on identity against printer.harness_selectors (published by the Session,
        empty for a VirtualSelector machine) so a BoxTurtle session behaves exactly as it did
        before selector support existed.
        """
        for candidate in (getattr(self.printer, 'harness_selectors', None) or ()):
            if candidate.stepper is self.toolhead:
                return candidate
        return None

    def _pace_slices(self, total, speed):
        """
        Slice a homing move so it can take time, like a plain one does.

        Homing moves never reach trapq_append, so they were the whole reason a paced unload
        spent all of its seconds inside the ONE bowden move while every home-to-sensor step
        happened in the same instant. Duration is distance/speed - the same arithmetic the real
        trapezoid reduces to at cruise.

        Yields `total` once when there is nothing to pace against (no speed, or pacing off),
        so the unpaced path is exactly as it was.
        """
        mq = self.printer.lookup_object('motion_queuing', None)
        if mq is None or not speed:
            yield total
            return
        for amount in mq.pace_move(abs(total) / float(speed), total):
            yield amount

    def _advance_filament(self, model, gate, total, speed, reason):
        # The stepper travels with the filament, so a position read back partway is where it has got to
        for amount in self._pace_slices(total, speed):
            model.advance(gate, amount, reason, motor_mode=self.filament_motor_mode)
            for stepper in self.toolhead.get_steppers():
                stepper.harness_note_motion(amount)

    def _move_selector(self, axis, delta, speed=None):
        """
        Move the carriage and register the travel on the mcu, which is where
        MmuGenericRail.home() reads it back from.

        axis.advance() clamps at the ends of travel and returns what actually happened, so
        driving into the hard stop reports the shorter distance - which is the whole point of
        MMU_CALIBRATE_SELECTOR AUTO=1's "search for the end of the selector" step.
        """
        moved = 0.
        for amount in self._pace_slices(delta, speed):
            step = axis.advance(amount)
            for stepper in axis.stepper.get_steppers():
                stepper.harness_note_motion(step)
            moved += step
        return moved

    def _resolve_selector(self, axis, leaves, start, delta):
        """
        Pick the selector endstop that trips first.

        Independent of gate_selected on purpose - unlike the filament path. Selecting a gate
        is precisely what sets gate_selected, so the selector must be drivable before any
        gate is chosen; keying off it (as _resolve does) is what made every physical-selector
        homing move bail out with "No trigger".
        """
        candidates = []
        for endstop, name in leaves:
            distance = axis.trip_distance(name, start, delta)
            if distance is not None:
                candidates.append((distance, endstop, name))
        if not candidates:
            return None, None
        candidates.sort(key=lambda c: c[0])
        distance, endstop, name = candidates[0]
        return (endstop, name), distance

    def _lookup(self, leaves, name):
        for endstop, endstop_name in leaves:
            if endstop_name == name:
                return endstop
        return None

    def _gate(self):
        mmu = self.printer.lookup_object('mmu', None)
        if mmu is None:
            return None
        model = getattr(self.printer, 'harness_filament', None)
        if model is not None:
            return model.slot(mmu.gate_selected)
        gate = mmu.gate_selected
        return gate if gate is not None and gate >= 0 else None

    def check_no_movement(self):
        """Klipper returns the stepper name when nothing moved, else None."""
        for sp in self.stepper_positions:
            if sp.start_pos == sp.trig_pos:
                return sp.stepper_name
        return None


class Homing:
    def __init__(self, printer):
        self.printer = printer
        self.toolhead = printer.lookup_object('toolhead', None)
        self.changed_axes = []

    def set_axes(self, axes):
        self.changed_axes = axes

    def get_axes(self):
        return self.changed_axes

    def home_rails(self, rails, forcepos, movepos):
        raise NotImplementedError(
            'Homing.home_rails is only used by physical selectors, which the harness '
            'does not drive yet - use a VirtualSelector profile.')


class PrinterHoming:
    def __init__(self, config):
        self.printer = config.get_printer()

    def manual_home(self, toolhead, endstops, pos, speed,
                    probe_pos, triggered, check_triggered):
        """
        NOTE the `probe_pos` parameter. This is the NEWER Klipper signature - mainline
        v0.13.0-111 and forks such as Kalico have manual_home(self, toolhead, endstops,
        pos, speed, triggered, check_triggered) with no probe_pos and no return value.
        HH's do_homing_move introspects this signature and uses manual_home when
        probe_pos is present, driving HomingMove directly otherwise (a manual_home
        without probe_pos would report the move target as the trigger position),
        so this keeps the Klipper shape. (Mainline also lacks extras/motion_queuing.py,
        HH's other bleeding-edge dependency.)
        """
        hmove = HomingMove(self.printer, endstops, toolhead)
        try:
            return hmove.homing_move(pos, speed, probe_pos=probe_pos,
                                     triggered=triggered,
                                     check_triggered=check_triggered)
        except self.printer.command_error:
            if self.printer.is_shutdown():
                raise self.printer.command_error(
                    'Homing failed due to printer shutdown')
            raise

    def probing_move(self, mcu_probe, pos, speed):
        raise NotImplementedError('probing_move is not used by Happy Hare')


def load_config(config):
    # Required: the harness and tests (e.g. the Kalico manual_home signature test
    # in test_mmu_motion.py) do lookup_object('homing'), and the object only exists
    # because ToolHead preloads this module by name. Without a load_config here,
    # load_object returns its default and the lookup fails with
    # "Unknown config object 'homing'".
    return PrinterHoming(config)
