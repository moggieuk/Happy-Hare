import unittest

from test.hh import session


class TestServoCutter(unittest.TestCase):

    def test_unload_cuts_at_blade_pos_from_gate_endstop_and_reparks(self):
        hh = session('ercf_mmu_cutter')
        self.addCleanup(hh.close)
        hh.boot(calibrate=True, gates_loaded_at=-40)
        hh.heat_extruder(220)
        fil = hh.filament()
        encoder = fil.layout['mmu_encoder']
        variables = hh.printer.lookup_object('gcode_macro _MMU_SERVO_CUTTER_VARS').variables
        cuts = []
        effects = hh.printer.harness_macro_effects
        close = effects['_CUTTER_CLOSE']
        def record_close(macro, gcmd):
            cuts.append(fil.tip[0] - encoder)
            close(macro, gcmd)
        effects['_CUTTER_CLOSE'] = record_close

        hh.run_gcode('MMU_CHANGE_TOOL TOOL=0')
        hh.run_gcode('MMU_UNLOAD')

        tolerance = hh.mmu.encoder().resolution * 2
        self.assertEqual(hh.errors, [])
        self.assertEqual(len(cuts), variables['cut_attempts'])
        self.assertAlmostEqual(cuts[0], variables['blade_pos'] + variables['cut_length'], delta=tolerance)
        self.assertEqual(hh.mmu.filament_pos, 0)
        self.assertAlmostEqual(fil.tip[0] - encoder, hh.mmu.mmu_unit().p.gate_parking_distance, delta=tolerance)
