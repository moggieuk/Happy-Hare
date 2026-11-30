import os
import tempfile
import unittest

import jinja2

from installer.parser import ConfigBuilder
from installer.upgrades import Upgrades
from test.hh import cfg, profiles

SECTION = 'gcode_macro _MMU_SERVO_CUTTER_VARS'


class TestServoCutter(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.parser = cfg.assemble(cfg.render(profiles.get('ercf_mmu_cutter')))
        env = jinja2.Environment('{%', '%}', '{', '}', undefined=jinja2.StrictUndefined)
        cls.template = env.from_string(cls.parser['gcode_macro SERVO_CUTTER_ACTION']['gcode'])

    def test_generated_defaults(self):
        self.assertEqual(self.parser[SECTION]['variable_blade_pos'], '35')
        self.assertNotIn('variable_feed_length', self.parser[SECTION])

    def test_move_accounts_for_signed_parking(self):
        for parking, expected in ((-13, 58), (-23, 68), (10, 35), (0, 45)):
            with self.subTest(parking=parking):
                body = self.template.render(printer={
                    'mmu': {'gate_parking_distance': parking},
                    SECTION: dict(blade_pos=35, cut_length=10, cut_attempts=1)},
                    action_respond_info=lambda msg: '')
                self.assertIn('_MMU_STEP_MOVE MOVE=%s' % expected, body)

    def installed(self, parking=(-13,), blade=None):
        config = ConfigBuilder()
        config.read_buf('[%s]\nvariable_feed_length: 48\n' % SECTION)
        if blade is not None:
            config.set(SECTION, 'variable_blade_pos', str(blade))
        for i, value in enumerate(parking):
            config.read_buf('[mmu_unit_parameters unit%d]\ngate_parking_distance: %s\n' % (i, value))
        return config

    def test_installed_conversion_is_idempotent(self):
        for parking, expected in ((-13, '35'), (10, '58')):
            with self.subTest(parking=parking):
                config = self.installed((parking,))
                Upgrades().migrate_servo_cutter(config)
                Upgrades().migrate_servo_cutter(config)
                self.assertEqual(config.get(SECTION, 'variable_blade_pos'), expected)
                self.assertFalse(config.has_option(SECTION, 'variable_feed_length'))

    def test_differing_units_use_first_unit(self):
        config = self.installed((-13, -23))
        Upgrades().migrate_servo_cutter(config)
        Upgrades().migrate_servo_cutter(config)
        self.assertEqual(config.get(SECTION, 'variable_blade_pos'), '35')
        self.assertFalse(config.has_option(SECTION, 'variable_feed_length'))

    def test_first_unit_follows_machine_order(self):
        config = self.installed((-13, -23))
        config.read_buf('[mmu_machine]\nunits: unit1, unit0\n')
        Upgrades().migrate_servo_cutter(config)
        self.assertEqual(config.get(SECTION, 'variable_blade_pos'), '25')

    def test_matching_units_can_be_converted(self):
        config = self.installed((-13, -13))
        Upgrades().migrate_servo_cutter(config)
        self.assertEqual(config.get(SECTION, 'variable_blade_pos'), '35')

    def test_saved_menuconfig_converts_explicit_feed(self):
        for filter_defaults in (False, True):
            with self.subTest(filter_defaults=filter_defaults), cfg._env(cfg._SINGLE_UNIT_ENV):
                kc = cfg._new_kconfig('servo-cutter-migration')
                with tempfile.TemporaryDirectory() as tmp:
                    path = os.path.join(tmp, '.mmu_config')
                    with open(path, 'w') as handle:
                        handle.write('CONFIG_MMU_HAS_SERVO_CUTTER=y\n'
                                     'CONFIG_PARAM_GATE_PARKING_DISTANCE=-13\n'
                                     'CONFIG_VAR_SERVO_CUTTER_FEED_LENGTH=48\n')
                    kc.load_config(path, filter_defaults=filter_defaults)
                    self.assertEqual(kc.get('VAR_SERVO_CUTTER_BLADE_POS'), '35')
                    self.assertNotIn('VAR_SERVO_CUTTER_FEED_LENGTH', kc.syms)
                    kc.write_config(path)
                    with open(path) as handle:
                        self.assertNotIn("CONFIG_VAR_SERVO_CUTTER_FEED_LENGTH", handle.read())
                    kc.load_config(path, filter_defaults=filter_defaults)
                    self.assertEqual(kc.get('VAR_SERVO_CUTTER_BLADE_POS'), '35')

    def test_same_version_refresh_converts_installed_value_once(self):
        from installer import build
        with tempfile.TemporaryDirectory() as tmp, cfg._env(dict(cfg._SINGLE_UNIT_ENV, OUT=tmp)):
            kc = cfg._kconfig('cutter-refresh', profiles.get('ercf_mmu_cutter').syms)
            source = os.path.join(tmp, 'installed.cfg')
            with open(source, 'w') as handle:
                handle.write('[mmu_machine]\nhappy_hare_version: %s\n'
                             '[mmu_unit_parameters unit0]\ngate_parking_distance: -23\n'
                             '[%s]\nvariable_feed_length: 61\n' % (cfg.hh_version(), SECTION))
            parameters = source
            for i in range(2):
                target = os.path.join(tmp, 'pass%d.cfg' % i)
                build.build_config_file('config/base/mmu_macro_vars.cfg', target, kc,
                                        [source] if i == 0 else [parameters, source],
                                        {'PARAM_TOTAL_NUM_GATES': 8})
                parsed = ConfigBuilder(target)
                self.assertEqual(parsed.get(SECTION, 'variable_blade_pos'), '38')
                self.assertFalse(parsed.has_option(SECTION, 'variable_feed_length'))
                source = target

    def test_saved_default_feed_is_converted_too(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._new_kconfig('cutter-default-migration')
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, '.mmu_config')
                with open(path, 'w') as handle:
                    handle.write('CONFIG_MMU_HAS_SERVO_CUTTER=y\n'
                                 'CONFIG_PARAM_GATE_PARKING_DISTANCE=-23\n'
                                 'CONFIG_VAR_SERVO_CUTTER_FEED_LENGTH=48 #~DEFAULT~#\n')
                kc.load_config(path, filter_defaults=True)
                self.assertEqual(kc.get('VAR_SERVO_CUTTER_BLADE_POS'), '25')

    def test_multi_unit_saved_menuconfig_uses_first_unit(self):
        env = dict(cfg._SINGLE_UNIT_ENV, F_MULTI_UNIT='y', F_MULTI_UNIT_ENTRY_POINT='y',
                   UNIT_NAME='unit1,unit0')
        for filter_defaults in (False, True):
            with self.subTest(filter_defaults=filter_defaults), cfg._env(env):
                kc = cfg._new_kconfig('multi-cutter-migration')
                with tempfile.TemporaryDirectory() as tmp:
                    path = os.path.join(tmp, '.mmu_config')
                    with open(path, 'w') as handle:
                        handle.write('CONFIG_MMU_UNITS="unit1,unit0"\n'
                                     'CONFIG_MMU_HAS_SERVO_CUTTER=y\n'
                                     'CONFIG_VAR_SERVO_CUTTER_FEED_LENGTH=48 #~DEFAULT~#\n')
                    for unit, parking in (('unit0', -13), ('unit1', -23)):
                        with open(path + '_' + unit, 'w') as handle:
                            handle.write('CONFIG_PARAM_GATE_PARKING_DISTANCE=%d #~DEFAULT~#\n' % parking)
                    kc.load_config(path, filter_defaults=filter_defaults)
                    self.assertEqual(kc.get('VAR_SERVO_CUTTER_BLADE_POS'), '25')
                    kc.write_config(path)
                    kc.load_config(path, filter_defaults=filter_defaults)
                    self.assertEqual(kc.get('VAR_SERVO_CUTTER_BLADE_POS'), '25')

    def test_existing_blade_position_wins_and_old_variable_is_removed(self):
        config = self.installed(blade=41)
        Upgrades().migrate_servo_cutter(config)
        self.assertEqual(config.get(SECTION, 'variable_blade_pos'), '41')
        self.assertFalse(config.has_option(SECTION, 'variable_feed_length'))
