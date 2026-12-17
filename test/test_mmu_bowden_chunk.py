# Happy Hare test harness - opt-in chunked fast bowden move (bowden_move_chunk).
#
# The fast bowden move is one long gear move whose encoder reading is only checked once it has
# finished, so a snagged filament is ground for the rest of the bowden. With bowden_move_chunk
# set the move goes in equal chunks, and a chunk the encoder saw too little of
# (bowden_move_error_tolerance) stops the load or unload with an error.
#
# WHY THIS PROFILE. The `encoder` fixture is the neutral BoxTurtle plus an encoder. Most tests
# home its gates to their exit sensor with the encoder further on, so the bowden move starts
# and ends in the stretch the encoder can't see.
#
# The jam is the filament model's (FilamentPath.jam): the tip can't move past a point and the
# gear slips, so the encoder stops counting while the motor keeps turning.
#
#   ./venv/bin/python -m unittest test.test_mmu_bowden_chunk
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import unittest

from test.hh import profiles, session

logging.getLogger().setLevel(logging.CRITICAL)

FILAMENT_POS_UNLOADED = 0
FILAMENT_POS_LOADED = 10

CHUNK = 100
LOAD = 'Fast loading move through bowden'
UNLOAD = 'Fast unloading move through bowden'


class TestBowdenMoveChunk(unittest.TestCase):

    def boot(self, chunk=None, exit_homing=True, encoder_at=None, syms=None):
        profile = profiles.get('encoder')
        syms = dict(syms or {})
        layout = None
        if exit_homing:
            syms['CHOICE_GATE_HOMING_ENDSTOP_ENCODER'] = False
        if chunk is not None:
            syms['PARAM_BOWDEN_MOVE_CHUNK'] = chunk
        if encoder_at is not None:
            # The exit sensor is at 0, so the encoder is this far past the gate endstop
            syms['PARAM_GATE_ENDSTOP_TO_ENCODER'] = encoder_at
            layout = dict(profile.filament_layout, mmu_encoder=float(encoder_at))
        hh = session(profile.derive(
            'bowden_chunk_%s' % '_'.join(str(v) for v in (chunk, exit_homing, encoder_at, len(syms))),
            syms=syms, filament_layout=layout))
        self.addCleanup(hh.close)
        hh.boot(calibrate=True)
        self.assertEqual(hh.errors, [])
        hh.heat_extruder(220)
        hh.place_filament(0)
        hh.run_gcode('MMU_PRELOAD GATE=0')
        hh.run_gcode('MMU_SELECT GATE=0')
        self.fil = hh.filament()
        self.moves = []
        move_filament = hh.mmu.move_filament

        def record(trace, dist, *args, **kwargs):
            result = move_filament(trace, dist, *args, **kwargs)
            self.moves.append((trace, dist, result))
            return result

        hh.mmu.move_filament = record
        return hh

    def chunks(self, prefix):
        """(commanded, encoder) for each move with this trace."""
        return [(abs(dist), abs(result[2])) for trace, dist, result in self.moves
                if trace.startswith(prefix)]

    def unseen(self, prefix):
        """Gear travel in the moves with this trace that the encoder didn't see."""
        return sum(dist - seen for dist, seen in self.chunks(prefix))

    def test_off_by_default(self):
        hh = self.boot()
        self.assertEqual(hh.mmu.mmu_unit().p.bowden_move_chunk, 0)
        hh.run_gcode('MMU_LOAD')
        hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(hh.errors, [])
        self.assertEqual(len(self.chunks(LOAD)), 1)
        self.assertEqual(len(self.chunks(UNLOAD)), 1)

    def test_jammed_load_stops_within_a_chunk(self):
        hh = self.boot(chunk=CHUNK)
        self.fil.jam(0, ahead=350.)
        hh.run_gcode('MMU_LOAD')
        self.assertTrue(hh.errors)
        self.assertNotEqual(hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        # Stopped on the chunk that met the jam, well short of the whole bowden
        moved = sum(dist for dist, _ in self.chunks(LOAD))
        self.assertLess(moved, 350. + 2 * CHUNK)
        self.assertLess(self.unseen(LOAD), 2 * CHUNK)

    def test_jammed_unload_stops_within_a_chunk(self):
        hh = self.boot(chunk=CHUNK)
        hh.run_gcode('MMU_LOAD')
        self.assertEqual(hh.errors, [])
        self.moves = []
        self.fil.jam(0, behind=350.)
        hh.run_gcode('MMU_UNLOAD')
        self.assertTrue(hh.errors)
        self.assertNotEqual(hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertLess(self.unseen(UNLOAD), 2 * CHUNK)

    def assert_chunked_cycle_completes(self, hh):
        hh.run_gcode('MMU_LOAD')
        self.assertEqual(hh.errors, [])
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        hh.run_gcode('MMU_UNLOAD')
        self.assertEqual(hh.errors, [])
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertGreater(len(self.chunks(LOAD)), 1)
        self.assertGreater(len(self.chunks(UNLOAD)), 1)

    def test_encoder_past_the_gate_endstop_is_not_a_jam(self):
        # 80mm of the first load chunk and the last unload chunk is where the encoder can't see
        self.assert_chunked_cycle_completes(self.boot(chunk=CHUNK, encoder_at=80))

    def test_dead_space_longer_than_a_chunk_is_not_a_jam(self):
        # The encoder can't see the filament for the first two load chunks
        self.assert_chunked_cycle_completes(self.boot(chunk=50, encoder_at=100))
        # ...or for the last three unload chunks
        self.assert_chunked_cycle_completes(self.boot(chunk=CHUNK, encoder_at=300))

    def test_chunks_keep_the_bowden_move_speed(self):
        hh = self.boot(chunk=50)
        hh.run_gcode('MMU_TEST_CONFIG UNIT=0 gear_load_speed=30 gear_short_move_speed=80')
        made = []
        drive = hh.mmu.drive()
        move = drive.move

        def record(dist, speed, accel, **kwargs):
            made.append((round(abs(dist), 3), speed))
            return move(dist, speed, accel, **kwargs)

        drive.move = record
        hh.run_gcode('MMU_LOAD')
        self.assertEqual(hh.errors, [])
        sizes = {round(dist, 3) for dist, _ in self.chunks(LOAD)}
        self.assertEqual(len(sizes), 1)
        self.assertLess(max(sizes), 100.)       # under gear_short_move_threshold
        self.assertEqual({speed for dist, speed in made if dist in sizes}, {30.})

    def test_gate_endstop_with_no_dead_space_is_not_a_jam(self):
        self.assert_chunked_cycle_completes(self.boot(chunk=CHUNK, exit_homing=False))

    def test_chunks_are_equal_and_never_shorter_than_the_option(self):
        hh = self.boot(chunk=CHUNK)
        hh.run_gcode('MMU_LOAD')
        self.assertEqual(hh.errors, [])
        sizes = [dist for dist, _ in self.chunks(LOAD)]
        self.assertGreater(len(sizes), 1)
        self.assertGreaterEqual(min(sizes), CHUNK)
        self.assertLess(max(sizes), 2 * CHUNK)
        self.assertAlmostEqual(min(sizes), max(sizes), places=3)

    def test_espooler_min_distance_is_the_least_chunk(self):
        hh = self.boot(chunk=CHUNK, syms={'PARAM_ESPOOLER_MIN_DISTANCE': 180})
        self.assertTrue(hh.mmu.has_espooler())
        hh.run_gcode('MMU_LOAD')
        self.assertEqual(hh.errors, [])
        sizes = [dist for dist, _ in self.chunks(LOAD)]
        self.assertGreater(len(sizes), 1)
        self.assertGreaterEqual(min(sizes), 180.)

    def test_a_chunk_too_short_to_trust_is_rejected(self):
        hh = self.boot()
        with self.assertRaisesRegex(Exception, 'at least 50mm'):
            hh.run_gcode('MMU_TEST_CONFIG UNIT=0 bowden_move_chunk=30')
        self.assertEqual(hh.mmu.mmu_unit().p.bowden_move_chunk, 0)
        hh.run_gcode('MMU_TEST_CONFIG UNIT=0 bowden_move_chunk=50')
        self.assertEqual(hh.mmu.mmu_unit().p.bowden_move_chunk, 50)


if __name__ == '__main__':
    unittest.main()
