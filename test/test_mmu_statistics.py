# Happy Hare test harness - persisted statistics must reload.
#
# Kalico's toolhead returns numpy.float64 print times. numpy.float64 subclasses float,
# so round() and isinstance(float) both keep it, and numpy 2's repr() - np.float64(4.88)
# - is not a literal: the next boot's ast.literal_eval rejects the whole variable (#877).
#
# Run with the repo venv:
#   ./venv/bin/python -m unittest test.test_mmu_statistics
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import ast
import configparser
import logging
import re
import unittest

from test.hh import session

logging.getLogger().setLevel(logging.CRITICAL)


class NumpyLikeFloat(float):
    """Stands in for numpy.float64, which the test venv does not have."""
    def __repr__(self):
        return "np.float64(%s)" % float.__repr__(self)

    def __add__(self, other):
        return NumpyLikeFloat(float(self) + other)
    __radd__ = __add__

    def __sub__(self, other):
        return NumpyLikeFloat(float(self) - other)

    def __rsub__(self, other):
        return NumpyLikeFloat(other - float(self))

    def __round__(self, ndigits=None):
        return NumpyLikeFloat(round(float(self), ndigits))


def read_raw_var(hh, name):
    parser = configparser.ConfigParser()
    parser.read(hh.save_variables.filename)
    return parser.get('Variables', name)


class TestStatisticsPersistAsLiterals(unittest.TestCase):
    def setUp(self):
        self.hh = session('boxturtle')
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.mmu = self.hh.mmu

    def test_swap_time_from_numpy_print_time_reloads(self):
        toolhead = self.mmu.toolhead
        now = toolhead.get_last_move_time()
        toolhead.get_last_move_time = lambda: NumpyLikeFloat(now)
        self.mmu._track_time_start('pre_unload')
        toolhead.get_last_move_time = lambda: NumpyLikeFloat(now + 4.88)
        self.mmu._track_time_end('pre_unload')

        self.mmu._persist_swap_statistics()
        self.hh.reactor.advance(0.)

        stats = ast.literal_eval(read_raw_var(self.hh, 'mmu_statistics_swaps'))
        self.assertIs(type(stats['pre_unload']), float)
        self.assertAlmostEqual(stats['pre_unload'], 4.88)
        self.assertEqual(self.hh.errors, [])

    def test_gate_distance_from_numpy_position_reloads(self):
        self.mmu._track_gate_statistics('load_distance', 0, NumpyLikeFloat(12.5))

        self.mmu._persist_gate_statistics()
        self.hh.reactor.advance(0.)

        unit = self.mmu.mmu_unit(0)
        name = self.mmu.var_manager.namespace('mmu_statistics_gate_%d' % unit.local_gate(0), unit.name)
        stats = ast.literal_eval(read_raw_var(self.hh, name))
        self.assertIs(type(stats['load_distance']), float)
        self.assertEqual(self.hh.errors, [])


class TestStatisticsShortTimes(unittest.TestCase):
    """21.99s was shown as 21.10: the rounded fraction has to carry into the seconds."""
    def setUp(self):
        self.hh = session('boxturtle')
        self.addCleanup(self.hh.close)
        self.hh.boot()
        self.mmu = self.hh.mmu

    def track(self, name, seconds):
        toolhead = self.mmu.toolhead
        toolhead.get_last_move_time = lambda: 0.
        self.mmu._track_time_start(name)
        toolhead.get_last_move_time = lambda: seconds
        self.mmu._track_time_end(name)

    def test_mmu_stats_shows_the_carried_times(self):
        self.track('unload', 5.996)
        self.track('load', 21.99)
        self.track('total', 59.97)
        self.track('pause', 12.97)

        self.hh.run_gcode('MMU_STATS TOTAL=1')

        stats = next(msg for msg in self.hh.console if msg.startswith('MMU Statistics:'))
        row = next(line for line in stats.splitlines() if 'total' in line)
        self.assertEqual(re.findall(r'\d[\d:.]*', row), ['6.00', '22.0', '1:00'])
        self.assertIn('13.0 spent paused', stats)

    def test_rounding_at_the_format_limits(self):
        for seconds, expected in (
            (0, '0.00'), (0.994, '0.99'), (0.996, '1.00'), (9.994, '9.99'), (9.996, '10.0'),
            (10, '10.0'), (12.94, '12.9'), (12.96, '13.0'), (59.94, '59.9'), (59.96, '1:00'),
            (60.99, '1:00'), (3599.99, '59:59'), (3600, '1:00:00'),
        ):
            with self.subTest(seconds=seconds):
                self.assertEqual(self.mmu._seconds_to_short_string(seconds), expected)


if __name__ == '__main__':
    unittest.main()
