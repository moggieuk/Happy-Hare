# Happy Hare test harness - unsynced extrusion across resets and manual handoffs.
# This file may be distributed under the terms of the GNU GPLv3 license.

import unittest
from unittest import mock

from test.hh import session
from test.hh.bootstrap import PRINTER_STUB

PRE_UNLOAD = '''
[gcode_macro ACCOUNTING_PRE_UNLOAD]
gcode:
    M83
    G1 E-10 F600
'''


class TestUnsyncedPositionAccounting(unittest.TestCase):
    def setUp(self):
        # No encoder and an already released servo: neither introduces an
        # incidental wait before an extruder-only composable step.
        self.hh = session('tradrack', printer_stub=PRINTER_STUB + PRE_UNLOAD)
        self.addCleanup(self.hh.close)
        self.hh.boot(calibrate=True, selected_gate=0)
        self.hh.heat_extruder(220)
        self.hh.place_filament(0, position=-10.)
        self.hh.run_gcode('MMU_PRELOAD GATE=0')
        self.hh.run_gcode('MMU_LOAD')
        self.mmu = self.hh.mmu
        self.drive = self.mmu.drive()
        self.assertEqual(self.hh.errors, [])
        from extras.mmu.mmu_constants import DRIVE_UNSYNCED, FILAMENT_POS_LOADED
        self.assertEqual(self.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.assertEqual(self.drive.get_sync_mode(), DRIVE_UNSYNCED)
        self.assertFalse(self.mmu.has_encoder())

    def _unload_with_retraction(self, poll):
        self.mmu.p.pre_unload_macro = 'ACCOUNTING_PRE_UNLOAD'
        def pre_unload(macro, gcmd):
            if poll:
                self.mmu.get_status(self.hh.reactor.monotonic())
            macro.run_body(gcmd)
        self.hh.printer.harness_macro_effects['ACCOUNTING_PRE_UNLOAD'] = pre_unload
        positions = []
        original = self.mmu._unload_extruder
        def unload(*args, **kwargs):
            positions.append(self.drive.get_filament_position())
            return original(*args, **kwargs)
        with mock.patch.object(self.mmu, '_unload_extruder', side_effect=unload):
            self.hh.run_gcode('MMU_UNLOAD SKIP_TIP=1')
        self.assertEqual(self.hh.errors, [])
        self.assertEqual(positions, [-10.], 'The pre-unload retraction must survive the internal position reset')

    def test_pre_unload_retraction_without_status_poll(self):
        self._unload_with_retraction(poll=False)

    def test_pre_unload_retraction_with_status_poll(self):
        self._unload_with_retraction(poll=True)

    def test_bowden_progress_counts_down_on_unload(self):
        """
        0% is the gate homing point and 100% the extruder entrance. The unload's start point was
        read from the extruder, still the driving stepper after the extruder unload, and progress
        then measured on the gear: it read 0% and counted up.
        """
        self.hh.set_pacing(1.)
        self.addCleanup(self.hh.set_pacing, 0.)
        model = self.hh.filament()
        homing_point = model.landmark(self.mmu.mmu_unit().p.gate_homing_endstop, 0)
        bowden_length = self.mmu.mmu_unit().calibrator.get_bowden_length()
        samples = []
        def sample(eventtime):
            progress = self.mmu._get_bowden_progress()
            if progress >= 0:
                samples.append((progress, model.tip[0]))
            return eventtime + 0.5
        timer = self.hh.reactor.register_timer(sample, self.hh.reactor.monotonic())
        self.addCleanup(self.hh.reactor.unregister_timer, timer)
        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertGreater(len(samples), 5)
        for progress, tip in samples:
            self.assertAlmostEqual(progress, (tip - homing_point) / bowden_length * 100., delta=3)

    def test_extruder_progress_follows_the_filament_end(self):
        """0% is the extruder gears and 100% the nozzle, held where the last extruder move left it and 100% once loaded, else -1"""
        status = lambda: self.mmu.get_status(self.hh.reactor.monotonic())['extruder_progress']
        self.assertEqual(status(), 100, 'loaded filament reaches the nozzle')
        self.hh.set_pacing(1.)
        self.addCleanup(self.hh.set_pacing, 0.)
        samples = []
        def sample(eventtime):
            progress = status()
            if progress >= 0:
                samples.append(progress)
            return eventtime + 0.25
        timer = self.hh.reactor.register_timer(sample, self.hh.reactor.monotonic())
        self.addCleanup(self.hh.reactor.unregister_timer, timer)

        self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertGreater(samples[0], 90)
        self.assertEqual(samples, sorted(samples, reverse=True))
        self.assertEqual(samples[-1], 0)
        self.assertEqual(status(), -1, 'the bowden unload that followed leaves it unknown')

        del samples[:]
        self.hh.run_gcode('MMU_LOAD')
        self.assertEqual(self.hh.errors, [])
        self.assertLess(samples[0], 10)
        self.assertEqual(samples, sorted(samples))
        self.assertGreater(samples[-1], 90)
        self.assertEqual(status(), 100)

    def test_extruder_progress_rests_where_tip_forming_parked_the_filament(self):
        tetn = self.mmu.mmu_unit().toolhead_wrapper.p.toolhead_extruder_to_nozzle
        seen = []
        original = self.mmu._unload_extruder
        def unload(*args, **kwargs):
            seen.append((self.mmu._get_extruder_progress(), -self.drive.get_filament_position()))
            return original(*args, **kwargs)
        with mock.patch.object(self.mmu, '_unload_extruder', side_effect=unload):
            self.hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(self.hh.errors, [])
        (progress, park_pos), = seen
        self.assertGreater(park_pos, 0)
        self.assertEqual(progress, round((tetn - park_pos) / tetn * 100))

    def test_extruder_progress_is_forgotten_on_reset_and_recovery(self):
        self.assertEqual(self.mmu._get_extruder_progress(), 100)
        self.hh.run_gcode('MMU_RESET CONFIRM=1')
        self.assertEqual(self.mmu._get_extruder_progress(), -1)
        self.mmu.hold_extruder_progress(25.)
        self.hh.run_gcode('MMU_RECOVER LOADED=0')
        self.assertEqual(self.mmu._get_extruder_progress(), -1)

    def _queued_retraction(self, command, wait_first=False, synced=False):
        if synced:
            from extras.mmu.mmu_constants import DRIVE_GEAR_SYNCED_TO_EXTRUDER
            self.drive.sync_mode(DRIVE_GEAR_SYNCED_TO_EXTRUDER)
        toolhead = self.mmu.toolhead
        stepper = self.drive.mmu_extruder_stepper.stepper
        original_note = stepper.harness_note_motion
        original_flush = toolhead.flush_step_generation
        original_wait = toolhead.wait_moves
        pending = []
        def drain(original):
            while pending:
                original_note(pending.pop(0))
            return original()
        start = self.drive.get_filament_position()
        # The fake normally updates stepper positions during G1 immediately.
        # Defer only that update until a real HH flush/wait, modeling Klipper's
        # queued step generation without modifying any production call path.
        with mock.patch.object(toolhead, 'flush_step_generation', side_effect=lambda: drain(original_flush)), \
             mock.patch.object(toolhead, 'wait_moves', side_effect=lambda: drain(original_wait)):
            self.hh.run_gcode('M83')
            with mock.patch.object(stepper, 'harness_note_motion', side_effect=pending.append):
                self.hh.run_gcode('G1 E-10 F600')
            self.assertEqual(pending, [-10.])
            if wait_first:
                self.hh.run_gcode('M400')
            self.hh.run_gcode(command)
        self.assertEqual(pending, [])
        self.assertEqual(self.hh.errors, [])
        return self.drive.get_filament_position() - start

    def test_composable_step_keeps_pending_extrusion(self):
        delta = self._queued_retraction('_MMU_STEP_MOVE MOVE=-5 MOTOR=extruder')
        self.assertAlmostEqual(delta, -15.)

    def test_composable_step_keeps_already_flushed_extrusion(self):
        delta = self._queued_retraction('_MMU_STEP_MOVE MOVE=-5 MOTOR=extruder', wait_first=True)
        self.assertAlmostEqual(delta, -15.)

    def test_composable_step_keeps_pending_synced_extrusion(self):
        delta = self._queued_retraction('_MMU_STEP_MOVE MOVE=-5 MOTOR=extruder', synced=True)
        self.assertAlmostEqual(delta, -15.)


class TestBowdenProgressFromEntrySensor(unittest.TestCase):
    def test_unload_starts_short_by_the_entry_sensor_distance(self):
        """Reverse homing off the extruder entry sensor leaves the filament end short of the extruder entrance"""
        hh = session('ercf_vvd')
        self.addCleanup(hh.close)
        hh.boot(calibrate=True, selected_gate=0)
        hh.heat_extruder(220)
        hh.place_filament(0, position=-10.)
        hh.run_gcode('MMU_PRELOAD GATE=0')
        hh.run_gcode('MMU_LOAD')
        mmu = hh.mmu
        unit = mmu.mmu_unit()
        started = []
        original = mmu._fast_bowden_move
        def fast_move(*args, **kwargs):
            started.append(mmu._get_bowden_progress())
            return original(*args, **kwargs)
        with mock.patch.object(mmu, '_fast_bowden_move', side_effect=fast_move):
            hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(hh.errors, [])
        short = unit.toolhead_wrapper.p.toolhead_entry_to_extruder / unit.calibrator.get_bowden_length()
        self.assertEqual(started, [round((1. - short) * 100)])

