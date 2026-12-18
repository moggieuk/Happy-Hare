import os
import tempfile
import unittest

from installer import build
from installer.parser import ConfigBuilder
from test.hh import cfg, profiles

BLOBIFIER = 'gcode_macro _BLOBIFIER_VARS'
PURGE = 'gcode_macro _MMU_PURGE_VARS'

INSTALLED = (
    '[mmu_machine]\nhappy_hare_version: 4.2.0\nunits: unit0\n'
    '[mmu_parameters]\npurge_change_min_volume: 10\n'
    '[%s]\nvariable_purge_length: 120\nvariable_purge_length_modifier: 0.8\n'
    'variable_purge_length_minimum: 25\nvariable_include_extruder_residual: 0\n'
    '[%s]\nvariable_extra_purge_length: 7.5\n' % (BLOBIFIER, PURGE)
)


class TestPurgeSettingsUpgrade(unittest.TestCase):

    def build(self, template, name, installed=INSTALLED):
        syms = dict(profiles.get('boxturtle').syms, MMU_HAS_BLOBIFIER=True, PIN_BLOBIFIER_SERVO='unit0:PA1')
        with tempfile.TemporaryDirectory() as tmp, cfg._env(dict(cfg._SINGLE_UNIT_ENV, OUT=tmp)):
            kc = cfg._kconfig('purge-upgrade', syms)
            source = os.path.join(tmp, 'installed.cfg')
            with open(source, 'w') as handle:
                handle.write(installed)
            target = os.path.join(tmp, name)
            with self.assertLogs(level='WARNING') as logs:
                build.build_config_file(template, target, kc, [source], {'PARAM_TOTAL_NUM_GATES': 4})
            return ConfigBuilder(target), '\n'.join(logs.output)

    def test_blobifier_settings_move_to_happy_hare(self):
        parsed, warnings = self.build('config/base/mmu_macro_vars.cfg', 'mmu_macro_vars.cfg')
        for option in ('purge_length', 'purge_length_modifier', 'include_extruder_residual'):
            self.assertFalse(parsed.has_option(BLOBIFIER, 'variable_' + option), option)
        self.assertEqual(parsed.get(BLOBIFIER, 'variable_purge_length_minimum'), '25')
        self.assertEqual(parsed.get(PURGE, 'variable_purge_length_addition'), '7.5')
        self.assertFalse(parsed.has_option(PURGE, 'variable_extra_purge_length'))
        self.assertIn('include_extruder_residual removed', warnings)

    def test_modifier_becomes_the_purge_volume_multiplier(self):
        parsed, _ = self.build('config/base/mmu.cfg', 'mmu.cfg')
        self.assertEqual(parsed.get('mmu_parameters', 'purge_volume_multiplier'), '0.8')
        self.assertEqual(parsed.get('mmu_parameters', 'purge_change_min_volume'), '10')

    def test_zero_modifier_is_kept(self):
        installed = INSTALLED.replace('purge_length_modifier: 0.8', 'purge_length_modifier: 0')
        parsed, _ = self.build('config/base/mmu.cfg', 'mmu.cfg', installed)
        self.assertEqual(parsed.get('mmu_parameters', 'purge_volume_multiplier'), '0')
