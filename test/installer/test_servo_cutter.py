import os
import tempfile
import unittest

from installer import build
from installer.parser import ConfigBuilder
from test.hh import cfg, profiles

SECTION = 'gcode_macro _MMU_SERVO_CUTTER_VARS'


class TestServoCutterUpgrade(unittest.TestCase):

    def test_upgrade_converts_feed_length_to_blade_pos(self):
        with tempfile.TemporaryDirectory() as tmp, cfg._env(dict(cfg._SINGLE_UNIT_ENV, OUT=tmp)):
            kc = cfg._kconfig('cutter-upgrade', profiles.get('ercf_mmu_cutter').syms)
            source = os.path.join(tmp, 'installed.cfg')
            with open(source, 'w') as handle:
                handle.write('[mmu_machine]\nhappy_hare_version: 4.2.0\nunits: unit0\n'
                             '[mmu_unit_parameters unit0]\ngate_parking_distance: -23\n'
                             '[%s]\nvariable_feed_length: 61\n' % SECTION)
            target = os.path.join(tmp, 'mmu_macro_vars.cfg')
            build.build_config_file('config/base/mmu_macro_vars.cfg', target, kc, [source],
                                    {'PARAM_TOTAL_NUM_GATES': 8})
            parsed = ConfigBuilder(target)
            self.assertEqual(parsed.get(SECTION, 'variable_blade_pos'), '38')
            self.assertFalse(parsed.has_option(SECTION, 'variable_feed_length'))
