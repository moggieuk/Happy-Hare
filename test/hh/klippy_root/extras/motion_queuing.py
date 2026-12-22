# Fake Klipper `klippy/extras/motion_queuing.py` for the Happy Hare test harness.
#
# Worth being explicit about why this is a fake and not a shortcut: this module does
# NOT EXIST in mainline Klipper v0.13.0-111, yet extras/mmu_stepper.py:542-544
# requires it (printer.load_object(config, 'motion_queuing') then allocate_trapq() /
# lookup_trapq_append()). It only appears in a much newer checkout. So on mainline
# there is no "use real Klipper" option for this surface at all - the fake is the
# only way to load an MmuStepper. If the optional real-Klipper tier is ever built it
# must pin the newer checkout.
#
# Surface used by HH, with call counts: check_step_generation_scan_windows x16,
# allocate_trapq x6, lookup_trapq_append x6, note_mcu_movequeue_activity x3,
# drip_update_time x1, wipe_trapq x1.
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import time


class Trapq:
    """List-backed stand-in for the chelper trapq struct."""

    def __init__(self, index):
        self.index = index
        self.moves = []

    def __repr__(self):
        return 'Trapq(%d, %d moves)' % (self.index, len(self.moves))


class PrinterMotionQueuing:
    # How finely a PACED move is walked. 50ms is ~20 updates a second, which is smooth to an
    # eye and cheap enough that a long move does not turn into thousands of reactor passes.
    PACE_TICK = 0.05
    # ... and the ceiling on slices per move, so a 60-second one does not run 1200 of them.
    PACE_MAX_SLICES = 400
    # The most real time a move makes up for work done since the last one. Longer than this
    # is the machine standing idle, not the simulator running late.
    PACE_CATCH_UP = 0.25

    def __init__(self, config):
        self.printer = config.get_printer()
        self.trapqs = []
        self.scan_window_checks = 0
        self.movequeue_activity = []
        self.pending_moves = []
        self.pace_deadline = None
        # Set by the harness (test/hh/bootstrap.py) to observe plain filament moves.
        # callable(trapq, signed_distance_mm)
        self.move_observer = None
        # Toolhead extrusion does not use an MmuStepper manual trapq.  The fake
        # toolhead reports its E-axis delta here so the harness can model a gear
        # synchronized to the extruder without conflating it with manual moves.
        # callable(signed_distance_mm)
        self.toolhead_move_observer = None

    def allocate_trapq(self):
        tq = Trapq(len(self.trapqs))
        self.trapqs.append(tq)
        return tq

    def wipe_trapq(self, trapq):
        trapq.moves = []

    def lookup_trapq_append(self):
        def trapq_append(trapq, print_time, accel_t, cruise_t, decel_t,
                         start_pos_x, start_pos_y, start_pos_z,
                         axes_r_x, axes_r_y, axes_r_z,
                         start_v, cruise_v, accel):
            trapq.moves.append({
                'print_time': print_time,
                'accel_t': accel_t, 'cruise_t': cruise_t, 'decel_t': decel_t,
                'start_pos': (start_pos_x, start_pos_y, start_pos_z),
                'axes_r': (axes_r_x, axes_r_y, axes_r_z),
                'start_v': start_v, 'cruise_v': cruise_v, 'accel': accel,
            })
            # THE hook for plain (non-homing) filament moves - notably the final park
            # in _unload_gate, which homing never sees. MmuStepper._submit_move
            # (extras/mmu_stepper.py:853-861) is the sole producer of these, and the
            # signed distance is exactly recoverable from the trapezoid:
            #
            #   force_move.calc_move_time gives dist = speed * (accel_t + cruise_t)
            #   with cruise_v == speed, so signed dist = axes_r_x * cruise_v *
            #   (accel_t + cruise_t) - exact for both the accel and zero-accel branches.
            #
            # Homing moves do NOT appear here (they go through HomingMove, which only
            # calls set_position), so there is no double counting. The retract inside
            # MmuGenericRail.home DOES appear, and should.
            distance = axes_r_x * cruise_v * (accel_t + cruise_t)
            # As in Klipper, queuing a move takes no time: it runs when the queue is next
            # noted, by which point the caller has recorded where the move ends.
            self.pending_moves.append((trapq, distance, accel_t + cruise_t + decel_t))
        return trapq_append

    def _run_pending_moves(self):
        """Optionally let each queued move take TIME, walking the filament along as it goes."""
        while self.pending_moves:
            self._run_move(*self.pending_moves.pop(0))

    def _run_move(self, trapq, distance, duration):
        """Effect a plain trapq move: walk it, telling the observer each slice's share."""
        for amount in self.pace_move(duration, distance):
            self._note_move(trapq, amount)

    def pace_move(self, duration, total):
        """
        Walk a move of `total` (mm, signed) taking `duration` seconds, yielding the amount to
        apply for each slice and spending the time between yields.

        THE reusable pacer - a plain trapq move is not the only kind that should take time.
        Homing moves never reach trapq_append (they go through the fake HomingMove), so before
        this existed an unload spent all of its 9 seconds inside the ONE bowden move while tip
        forming and every homing move to a sensor happened in the same instant.

        Unpaced (the default, and every test) it yields `total` once and takes no time at all.

        Paced, it is sliced at PACE_TICK with the caller's model, the clock, the repaint and the
        sleep all advancing together - a single advance() plus a single sleep() froze for the
        whole move: no LED frames, no repaint, no intermediate position.

        Slices are yielded as EXACT differences of cumulative position, so the last one absorbs
        the rounding and the total a caller applies is the total it asked for.
        """
        factor = self._pace_factor()
        if factor is None or duration <= 0.:
            yield total
            return

        spent = duration * factor
        reactor = self.printer.get_reactor()
        observer = getattr(self.printer, 'harness_pace_observer', None)
        wall = getattr(self.printer, 'harness_pace_wall', 0.) or 0.
        # Sliced by the real time it is watched for, where it is: a move shown ten times faster
        # needs a tenth of the updates
        shown = spent * wall if wall > 0. else spent
        # Cap the slice COUNT, not the tick: a 60-second paced move should not run 1200
        # iterations, and past ~20 updates/second there is nothing left for an eye to gain.
        cap = getattr(self.printer, 'harness_pace_max_slices', None) or self.PACE_MAX_SLICES
        slices = max(1, min(cap, int(round(shown / self.PACE_TICK))))
        applied = elapsed = 0.
        for index in range(slices):
            done = (index + 1) / slices
            yield total * done - applied
            applied = total * done
            step = spent * done - elapsed
            elapsed = spent * done
            if reactor.in_dispatch():
                # Started by an event: wait out the time, and say that somebody has to run it
                self.printer.harness_pace_parked = getattr(self.printer, 'harness_pace_parked', 0) + 1
                try:
                    reactor.pause(reactor.monotonic() + step)
                finally:
                    self.printer.harness_pace_parked -= 1
                continue
            reactor.advance(step)
            if observer is not None:
                observer()
            if wall > 0.:
                # Sleep to when the slice should end, so the work done meanwhile is not added
                now = time.monotonic()
                if self.pace_deadline is None or now - self.pace_deadline > self.PACE_CATCH_UP:
                    self.pace_deadline = now
                self.pace_deadline += step * wall
                if self.pace_deadline > now:
                    time.sleep(self.pace_deadline - now)

    def _note_move(self, trapq, distance):
        # THE hook for plain (non-homing) filament moves - notably the final park in
        # _unload_gate, which homing never sees. MmuStepper._submit_move
        # (extras/mmu_stepper.py:853-861) is the sole producer of these, and the signed
        # distance is exactly recoverable from the trapezoid:
        #
        #   force_move.calc_move_time gives dist = speed * (accel_t + cruise_t) with
        #   cruise_v == speed, so signed dist = axes_r_x * cruise_v * (accel_t + cruise_t)
        #   - exact for both the accel and zero-accel branches.
        #
        # Homing moves do NOT appear here (they go through HomingMove, which only calls
        # set_position), so there is no double counting. The retract inside
        # MmuGenericRail.home DOES appear, and should.
        if self.move_observer is not None and distance:
            self.move_observer(trapq, distance)

    def note_toolhead_move(self, distance):
        if self.toolhead_move_observer is not None and distance:
            self.toolhead_move_observer(distance)

    def _pace_factor(self):
        """
        The pacing factor if this move should be paced, else None.

        None covers three cases that all mean "just move": pacing off (the default),
        a zero-length move, and being inside a reactor callback where nobody runs the clock on
        for it. With harness_pace_callbacks set somebody does: the move then pauses for its
        time, as it would on a printer, and whoever set it keeps advancing until it is done.
        """
        factor = getattr(self.printer, 'harness_pacing', 0.) or 0.
        if factor <= 0.:
            return None
        if (self.printer.get_reactor().in_dispatch()
                and not getattr(self.printer, 'harness_pace_callbacks', False)):
            return None
        return factor

    def check_step_generation_scan_windows(self):
        self.scan_window_checks += 1

    def note_mcu_movequeue_activity(self, mq_time, set_step_gen_time=False):
        self.movequeue_activity.append(mq_time)
        self._run_pending_moves()

    MIN_KIN_TIME = 0.100
    SDS_CHECK_TIME = 0.001

    # Klipper's step generation runs ahead of the print time; tests set this to model that
    last_step_gen_time = 0.

    def calc_step_gen_restart(self, est_print_time):
        # Klipper: no earlier than the steps already generated plus the flush delay
        kin_time = max(est_print_time + self.MIN_KIN_TIME, self.last_step_gen_time)
        return kin_time + self.SDS_CHECK_TIME

    def drip_update_time(self, next_print_time, drip_completion):
        return next_print_time

    def check_drip_timing(self, next_print_time, drip_completion):
        return next_print_time

    def setup_mcu_movequeue(self, mcu):
        pass

    def allocate_syncemitter(self, *args, **kwargs):
        return None

    def flush_moves(self, print_time, clear_history_time=0.):
        pass

    def get_status(self, eventtime=None):
        return {'trapqs': len(self.trapqs)}


def load_config(config):
    return PrinterMotionQueuing(config)
