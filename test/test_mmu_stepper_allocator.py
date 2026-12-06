# This file may be distributed under the terms of the GNU GPLv3 license.

import unittest
from unittest.mock import patch

from test.hh import install, session


class TestCartesianStepperAllocator(unittest.TestCase):
    def test_mmu_boots_with_each_klipper_allocator_signature(self):
        install()
        from stepper import MCU_stepper

        original = MCU_stepper.setup_itersolve
        for expected in ((b'x',), (1., 0., 0.)):
            with self.subTest(expected=expected):
                calls = []

                def setup_itersolve(stepper, allocator, *args):
                    if allocator == 'cartesian_stepper_alloc':
                        if len(expected) == 3 and len(args) == 1:
                            raise TypeError('expects 3 arguments, got 1')
                        self.assertEqual(args, expected)
                        calls.append(args)
                    return original(stepper, allocator, *args)

                with patch.object(MCU_stepper, 'setup_itersolve', setup_itersolve):
                    with session('boxturtle') as hh:
                        hh.boot()
                        self.assertEqual(hh.errors, [])
                self.assertTrue(calls)
