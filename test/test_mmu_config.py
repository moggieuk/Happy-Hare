# Happy Hare test harness - milestone A1.
#
# Pure strings: render the real shipped templates and assert the output is what the
# rest of the harness (and a real user) depends on. No fakes, no printer, no Klipper.
#
# This also stands as a direct regression test on the two installer/build.py
# functions the harness leans on (render_template, KConfig.as_dict), so a breaking
# change there fails fast and legibly here rather than surfacing later as a
# mysterious bootup failure.
#
# Requires jinja2 (installer/requirements.txt) - run with the repo venv:
#   ./venv/bin/python -m unittest test.test_mmu_config
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import ast
import contextlib
import io
import os
import re
import tempfile
import unittest

import jinja2

from test.hh import bootstrap, cfg, profiles

HARDWARE = 'config/base/mmu_hardware.cfg'
MMU = 'config/base/mmu.cfg'
PARAMS = 'config/base/mmu_parameters.cfg'
MACRO_VARS = 'config/base/mmu_macro_vars.cfg'


class TestKlipperTuningRender(unittest.TestCase):

    def test_shipped_defaults_and_custom_values_for_single_and_multi_unit(self):
        defaults = {
            'update_trsync': 0,
            'update_bit_max_time': 1,
            'update_aht10_commands': 0,
            'suppress_klipper_warnings': 0,
        }
        overrides = {
            'update_trsync': 1,
            'update_bit_max_time': 0,
            'update_aht10_commands': 1,
            'suppress_klipper_warnings': 1,
        }
        for name in ('boxturtle', 'ercf_vvd'):
            base = profiles.get(name)
            for label, expected in (('defaults', defaults), ('custom', overrides)):
                with self.subTest(profile=name, settings=label):
                    profile = base if label == 'defaults' else base.derive(
                        name + '_klipper_tuning',
                        syms={'PARAM_' + key.upper(): value
                              for key, value in expected.items()})
                    rendered = cfg.render(profile)
                    cfg.assert_sane(rendered)
                    params = cfg.assemble(rendered)['mmu_parameters']
                    self.assertNotIn('canbus_comms_retries', params)
                    for key, value in expected.items():
                        self.assertEqual(params.getint(key), value, key)


class TestBoxTurtleRender(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.rendered = cfg.render(profiles.get('boxturtle'))

    def test_no_silent_misrender(self):
        """
        Chip-less pins (':PD5' rather than 'unit0:PD5') and leftover template
        tokens are the two ways this pipeline produces wrong-but-parseable config.
        Neither raises on its own, so assert explicitly.
        """
        cfg.assert_sane(self.rendered)

    def test_hardware_sections(self):
        secs = cfg.sections(self.rendered[HARDWARE])
        for expected in ('mcu unit0', 'mmu_unit unit0', 'mmu_sensors unit0',
                         'mmu_espooler unit0', 'mmu_leds unit0', 'mmu_buffer unit0',
                         'neopixel _unit0_leds',
                         'tmc2209 mmu_stepper unit0_gear', 'mmu_stepper unit0_gear'):
            self.assertIn(expected, secs)
        # 4 gates -> gear + gear_1..gear_3, each with its own TMC section
        for i in ('', '_1', '_2', '_3'):
            self.assertIn('mmu_stepper unit0_gear%s' % i, secs)
            self.assertIn('tmc2209 mmu_stepper unit0_gear%s' % i, secs)

    def test_led_effect_defaults_are_preserved(self):
        leds = dict(cfg.assemble(self.rendered).items('mmu_leds unit0'))
        self.assertEqual(leds['exit_effect'], 'gate_status')
        self.assertEqual(leds['entry_effect'], 'filament_color')
        self.assertEqual(leds['status_effect'], 'filament_color')

    SEGMENT_LEDS = {
        'PARAM_ENTRY_LEDS': 'neopixel:_unit0_leds (5-8)',
        'PARAM_STATUS_LEDS': 'neopixel:_unit0_leds (9)',
        'PARAM_LOGO_LEDS': 'neopixel:_unit0_leds (10)',
    }

    def test_led_effect_choices_are_hidden_for_empty_segments(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kconfig = cfg._kconfig(
                'boxturtle_led_effect_visibility',
                profiles.get('boxturtle').syms)

        self.assertGreater(kconfig.named_choices['CHOICE_EXIT_EFFECT'].visibility, 0)
        for choice in ('CHOICE_ENTRY_EFFECT', 'CHOICE_STATUS_EFFECT', 'CHOICE_LOGO_EFFECT'):
            self.assertEqual(kconfig.named_choices[choice].visibility, 0, choice)

        # The template still gets each segment's default
        leds = dict(cfg.assemble(self.rendered).items('mmu_leds unit0'))
        self.assertEqual(leds['logo_effect'], '(0, 0, 0.3)')

    def test_exit_effect_choice_is_hidden_without_exit_leds(self):
        profile = profiles.get('boxturtle').derive(
            'boxturtle_no_exit_leds',
            syms=dict(PARAM_EXIT_LEDS='', PARAM_ENTRY_LEDS='neopixel:_unit0_leds (1-4)'))
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kconfig = cfg._kconfig(profile.name, profile.syms)
        self.assertEqual(kconfig.named_choices['CHOICE_EXIT_EFFECT'].visibility, 0)
        self.assertGreater(kconfig.named_choices['CHOICE_ENTRY_EFFECT'].visibility, 0)
        leds = dict(cfg.assemble(cfg.render(profile)).items('mmu_leds unit0'))
        self.assertEqual(leds['exit_effect'], 'gate_status')

    def test_led_effect_choices_are_shown_when_segments_have_leds(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kconfig = cfg._kconfig(
                'boxturtle_led_effect_visible_segments',
                dict(profiles.get('boxturtle').syms, **self.SEGMENT_LEDS))

        for choice in ('CHOICE_EXIT_EFFECT', 'CHOICE_ENTRY_EFFECT',
                       'CHOICE_STATUS_EFFECT', 'CHOICE_LOGO_EFFECT'):
            self.assertGreater(kconfig.named_choices[choice].visibility, 0, choice)

    def test_led_effect_custom_and_on_choices_render(self):
        profile = profiles.get('boxturtle').derive(
            'boxturtle_led_effect_custom',
            syms=dict(self.SEGMENT_LEDS, **{
                'CHOICE_EXIT_EFFECT_CUSTOM': True,
                'PARAM_EXIT_EFFECT_CUSTOM': '(0.25, 0.5, 0.75)',
                'CHOICE_ENTRY_EFFECT_CUSTOM': True,
                'PARAM_ENTRY_EFFECT_CUSTOM': 'mmu_rainbow',
                'CHOICE_STATUS_EFFECT_ON': True,
            }))
        leds = dict(cfg.assemble(cfg.render(profile)).items('mmu_leds unit0'))
        self.assertEqual(leds['exit_effect'], '(0.25, 0.5, 0.75)')
        self.assertEqual(leds['entry_effect'], 'mmu_rainbow')
        self.assertEqual(leds['status_effect'], 'on')
        self.assertEqual(leds['logo_effect'], '(0, 0, 0.3)')

    def test_led_effect_custom_value_is_nested_under_the_custom_choice(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kconfig = cfg._kconfig('boxturtle_led_effect_nesting', profiles.get('boxturtle').syms)
        for seg in ('EXIT', 'ENTRY', 'STATUS', 'LOGO'):
            with self.subTest(segment=seg):
                sym = kconfig.syms['PARAM_%s_EFFECT_CUSTOM' % seg]
                self.assertIsNone(sym.choice)
                self.assertEqual({n.parent.item.name for n in sym.nodes},
                                 {'CHOICE_%s_EFFECT_CUSTOM' % seg})
                self.assertNotIn(sym, kconfig.named_choices['CHOICE_%s_EFFECT' % seg].syms)

    def test_led_effect_custom_value_defaults_when_selected(self):
        profile = profiles.get('boxturtle').derive(
            'boxturtle_led_effect_custom_default',
            syms=dict(self.SEGMENT_LEDS, CHOICE_STATUS_EFFECT_CUSTOM=True))
        leds = dict(cfg.assemble(cfg.render(profile)).items('mmu_leds unit0'))
        self.assertEqual(leds['status_effect'], '(1, 1, 1)')

    def test_saved_status_gate_status_falls_back_to_the_default(self):
        # gate_status was offered for the status segment but never implemented there
        with cfg._env(cfg._SINGLE_UNIT_ENV), tempfile.TemporaryDirectory() as tmp:
            kc = cfg._kconfig('status_gate_status_saved', dict(
                profiles.get('boxturtle').syms, CHOICE_STATUS_EFFECT_SLICER_COLOR=True,
                **self.SEGMENT_LEDS))
            path = os.path.join(tmp, '.mmu_config')
            kc.write_config(path)
            with open(path) as f:
                saved = f.read()
            self.assertIn('CONFIG_CHOICE_STATUS_EFFECT_SLICER_COLOR=y\n', saved)
            saved = saved.replace('CONFIG_CHOICE_STATUS_EFFECT_SLICER_COLOR=y',
                                  'CONFIG_CHOICE_STATUS_EFFECT_GATE_STATUS=y')
            with open(path, 'w') as f:
                f.write(saved)
            reloaded = cfg._new_kconfig('status_gate_status_reload')
            reloaded.warn = False
            reloaded.load_config(path, filter_defaults=True)
        self.assertEqual(reloaded.syms['PARAM_STATUS_EFFECT'].str_value, 'filament_color')

    def test_led_effect_choices_render_into_the_unit_config(self):
        profile = profiles.get('boxturtle').derive(
            'boxturtle_led_effect_choices',
            syms={
                'PARAM_ENTRY_LEDS': 'neopixel:_unit0_leds (5-8)',
                'PARAM_STATUS_LEDS': 'neopixel:_unit0_leds (9)',
                'CHOICE_EXIT_EFFECT_OFF': True,
                'CHOICE_ENTRY_EFFECT_GATE_STATUS': True,
                'CHOICE_STATUS_EFFECT_SLICER_COLOR': True,
            })
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kconfig = cfg._kconfig(profile.name, profile.syms)
        for choice in ('CHOICE_EXIT_EFFECT', 'CHOICE_ENTRY_EFFECT',
                       'CHOICE_STATUS_EFFECT'):
            self.assertGreater(kconfig.named_choices[choice].visibility, 0)

        leds = dict(cfg.assemble(cfg.render(profile)).items('mmu_leds unit0'))
        self.assertEqual(leds['exit_effect'], 'off')
        self.assertEqual(leds['entry_effect'], 'gate_status')
        self.assertEqual(leds['status_effect'], 'slicer_color')

    def test_serialized_config_home_does_not_quote_save_variables_path(self):
        env = dict(cfg._SINGLE_UNIT_ENV,
                   CONFIG_KLIPPER_CONFIG_HOME='"~/printer_data/config"')
        with cfg._env(env):
            kconfig = cfg._kconfig(
                'quoted_config_home', profiles.get('boxturtle').syms)

        self.assertEqual(kconfig.get('PARAM_MMU_VARS_CFG'),
                         '~/printer_data/config/mmu/mmu_vars.cfg')
        rendered = cfg._render_templates(
            (MACRO_VARS,), kconfig, {'PARAM_TOTAL_NUM_GATES': 4})
        self.assertIn(
            'filename: ~/printer_data/config/mmu/mmu_vars.cfg\n',
            rendered[MACRO_VARS])

    def test_mmu_sections(self):
        secs = cfg.sections(self.rendered[MMU])
        for expected in ('mmu_machine', 'mmu_parameters', 'mmu_toolhead default'):
            self.assertIn(expected, secs)
        # The LED effect palette the session-5 work renamed
        for effect in ('mmu_led_effect mmu_breathing_purple_slow',
                       'mmu_led_effect mmu_breathing_purple_fast',
                       'mmu_led_effect mmu_red_strobe',
                       'mmu_led_effect mmu_green_strobe_fast'):
            self.assertIn(effect, secs)

    def test_parameters_and_macro_var_sections(self):
        self.assertIn('mmu_unit_parameters unit0', cfg.sections(self.rendered[PARAMS]))
        parser = cfg.assemble(self.rendered)
        params = dict(parser.items('mmu_unit_parameters unit0'))
        self.assertEqual(params['gate_homing_endstop'], 'mmu_shared_exit')
        self.assertEqual(params['gate_homing_max'], '300')
        self.assertEqual(params['gate_parking_distance'], '-100')
        self.assertEqual(params['gate_preload_endstop'], 'mmu_exit')
        self.assertEqual(params['gate_preload_homing_max'], '200')
        self.assertEqual(params['gate_preload_parking_distance'], '10')

        secs = cfg.sections(self.rendered[MACRO_VARS])
        # HH reads .variables off these at connect/ready
        # (extras/mmu/mmu_controller.py:205-207, 219-221)
        for expected in ('save_variables', 'pause_resume', 'extruder',
                         'virtual_sdcard', 'display_status',
                         'gcode_macro _MMU_SEQUENCE_VARS'):
            self.assertIn(expected, secs)

    def test_bowden_homing_max_is_menuconfigurable(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kconfig = cfg._kconfig(
                'boxturtle_bowden_homing_max', profiles.get('boxturtle').syms)
        self.assertGreater(
            kconfig.syms['PARAM_BOWDEN_HOMING_MAX'].visibility, 0)
        self.assertEqual(kconfig.get('PARAM_BOWDEN_HOMING_MAX'), '2000')

        params = cfg.assemble(self.rendered)['mmu_unit_parameters unit0']
        self.assertEqual(params.getfloat('bowden_homing_max'), 2000.0)

        profile = profiles.get('boxturtle').derive(
            'boxturtle_custom_bowden_homing_max',
            syms={'PARAM_BOWDEN_HOMING_MAX': 2750.5})
        params = cfg.assemble(cfg.render(profile))['mmu_unit_parameters unit0']
        self.assertEqual(params.getfloat('bowden_homing_max'), 2750.5)

    def test_sensorless_preload_choice_renders_none_and_one_attempt(self):
        profile = profiles.get('boxturtle').derive(
            'boxturtle_sensorless_preload',
            syms={'CHOICE_GATE_PRELOAD_ENDSTOP_NONE': True})
        rendered = cfg.render(profile)
        parser = cfg.assemble(rendered)
        params = dict(parser.items('mmu_unit_parameters unit0'))

        self.assertEqual(params['gate_preload_endstop'], 'none')
        # The prompt is hidden in this mode, but the typed symbol retains an explicit value.
        self.assertEqual(params['gate_preload_attempts'], '1')

    def test_every_rendered_macro_variable_is_a_valid_klipper_literal(self):
        """Real Klipper rejects the entire config if any variable is not a Python literal."""
        parser = cfg.assemble(self.rendered, macros=False)
        for section in parser.sections():
            if not section.startswith('gcode_macro '):
                continue
            for option, value in parser.items(section):
                if option.startswith('variable_'):
                    with self.subTest(section=section, option=option, value=value):
                        ast.literal_eval(value)

    def test_unit_topology_is_self_consistent(self):
        """
        The [mmu_unit] body drives the whole construction tree, so a template
        regression here would surface as a confusing failure much later.
        """
        parser = cfg.assemble(self.rendered)
        unit = dict(parser.items('mmu_unit unit0'))
        self.assertEqual(unit['selector_type'], 'VirtualSelector')
        gears = [g.strip() for g in unit['gear_steppers'].split(',')]
        self.assertEqual(gears, ['unit0_gear', 'unit0_gear_1',
                                 'unit0_gear_2', 'unit0_gear_3'])
        # num_gates is per-unit; [mmu_machine] only names the units
        self.assertEqual(int(unit['num_gates']), 4)
        machine = dict(parser.items('mmu_machine'))
        self.assertEqual([u.strip() for u in machine['units'].split(',')], ['unit0'])

    def test_happy_hare_version_is_substituted(self):
        """
        [mmu_machine] happy_hare_version comes from $HH_VERSION via the Kconfig.
        If the env var is unset it renders as the literal '$HH_VERSION', and
        extras/mmu_machine.py:44-47 then either raises "not installed correctly" or
        blows up comparing major.minor - so pin it to the canonical VERSION.
        """
        machine = dict(cfg.assemble(self.rendered).items('mmu_machine'))
        self.assertEqual(machine['happy_hare_version'], cfg.hh_version())
        self.assertNotIn('$', machine['happy_hare_version'])

    def test_section_order_is_load_bearing(self):
        """
        [mmu_machine] MUST be processed before [mmu_stepper unit0_gear].

        MmuUnit force-loads each gear stepper itself with force_rail=True
        (extras/mmu/mmu_unit.py:305-312). If Klipper's generic section loop reached
        [mmu_stepper unit0_gear] first - it has its own load_config_prefix
        (extras/mmu_stepper.py:1311) - the stepper would be built WITHOUT a rail and
        HH's subsequent add_object would collide. Production works only because the
        sorted glob of mmu/base/*.cfg puts mmu.cfg ahead of mmu_hardware.cfg.
        """
        parser = cfg.assemble(self.rendered)
        order = parser.sections()
        self.assertLess(order.index('mmu_machine'),
                        order.index('mmu_stepper unit0_gear'),
                        'mmu.cfg must sort before mmu_hardware.cfg - see '
                        'test/hh/cfg.py BASE_TEMPLATES')

    def test_assemble_tolerates_duplicate_extruder_section(self):
        """
        [extruder] appears in both the printer stub (stepper options, which
        MmuExtruderWrapper needs at extras/mmu/unit/mmu_extruder_wrapper.py:64-65)
        and mmu_macro_vars.cfg (extrude limits). RawConfigParser(strict=False) must
        merge rather than raise.
        """
        stub = ('[extruder]\n'
                'step_pin: mcu:PA1\n'
                'dir_pin: mcu:PA2\n'
                'enable_pin: !mcu:PA3\n'
                'rotation_distance: 22.0\n'
                'microsteps: 16\n'
                'full_steps_per_rotation: 200\n')
        parser = cfg.assemble(self.rendered, printer_stub=stub)
        extruder = dict(parser.items('extruder'))
        self.assertEqual(extruder['step_pin'], 'mcu:PA1')          # from the stub
        self.assertIn('max_extrude_only_distance', extruder)       # from the template


class TestConditionalMacroDefaults(unittest.TestCase):

    def test_hidden_feature_menus_keep_rendering_defaults_active(self):
        """Menu visibility must not turn required Jinja values into empty strings."""
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('conditional_macro_defaults', {
                'INSTALL_CLIENT_MACROS': False,
                'MMU_HAS_TOOLHEAD_CUTTER': False,
                'MMU_HAS_BLOBIFIER': False,
                'MMU_HAS_SERVO_CUTTER': False,
            })

        expected = {
            'VAR_CLIENT_UNLOAD_TOOL_ON_CANCEL': 'False',
            'VAR_CUT_TIP_RESTORE_POSITION': 'False',
            'VAR_CUT_TIP_BLADE_POS': '37.5',
            'VAR_CUT_TIP_CUTTER_BEFORE_EXTRUDER': 'False',
            'VAR_CUT_TIP_TENSION_LENGTH': '10.0',
            'VAR_BLOBIFIER_PURGE_SPD': '400',
            'VAR_SERVO_CUTTER_SERVO_DURATION': '1.5',
        }
        for name, value in expected.items():
            with self.subTest(symbol=name):
                self.assertEqual(kc.syms[name].str_value, value)
                self.assertTrue(kc.syms[name].config_string)


class TestEncoderValidationOptions(unittest.TestCase):

    # .cfg option -> (Kconfig symbol, shipped default, custom value)
    OPTIONS = {
        'encoder_move_step_size':            ('PARAM_ENCODER_MOVE_STEP_SIZE', 15.0, 20.5),
        'bowden_pre_unload_error_tolerance': ('PARAM_BOWDEN_PRE_UNLOAD_ERROR_TOLERANCE', 50, 35),
        'bowden_move_error_tolerance':       ('PARAM_BOWDEN_MOVE_ERROR_TOLERANCE', 60, 70),
        'toolhead_move_error_tolerance':     ('PARAM_TOOLHEAD_MOVE_ERROR_TOLERANCE', 80, 90),
        'toolhead_post_load_tighten':        ('PARAM_TOOLHEAD_POST_LOAD_TIGHTEN', 60, 25),
        'bowden_move_chunk':                 ('PARAM_BOWDEN_MOVE_CHUNK', 0, 150),
    }

    @staticmethod
    def _params(profile):
        return cfg.assemble(cfg.render(profile))['mmu_unit_parameters unit0']

    def test_defaults_and_custom_values_render_with_an_encoder(self):
        params = self._params(profiles.get('encoder'))
        for option, (_, default, _) in self.OPTIONS.items():
            with self.subTest(option=option):
                self.assertEqual(params.getfloat(option), default)

        profile = profiles.get('encoder').derive(
            'encoder_custom_validation_options',
            syms={sym: custom for sym, _, custom in self.OPTIONS.values()})
        params = self._params(profile)
        for option, (_, _, custom) in self.OPTIONS.items():
            with self.subTest(option=option):
                self.assertEqual(params.getfloat(option), custom)

    def test_not_rendered_without_an_encoder(self):
        params = self._params(profiles.get('boxturtle'))
        for option in self.OPTIONS:
            with self.subTest(option=option):
                self.assertNotIn(option, params)

    def test_dependent_prompts_hide_but_keep_rendering_defaults(self):
        hidden_by = {
            'PARAM_BOWDEN_PRE_UNLOAD_TEST': ['PARAM_BOWDEN_PRE_UNLOAD_ERROR_TOLERANCE'],
            'PARAM_ENCODER_MOVE_VALIDATION': ['PARAM_BOWDEN_ALLOWABLE_ENCODER_DELTA',
                                              'PARAM_BOWDEN_APPLY_CORRECTION',
                                              'PARAM_BOWDEN_MOVE_ERROR_TOLERANCE',
                                              'PARAM_BOWDEN_MOVE_CHUNK',
                                              'PARAM_TOOLHEAD_MOVE_ERROR_TOLERANCE',
                                              'PARAM_TOOLHEAD_POST_LOAD_TIGHTEN'],
        }
        defaults = {sym: default for sym, default, _ in self.OPTIONS.values()}
        defaults.update(PARAM_BOWDEN_ALLOWABLE_ENCODER_DELTA=20.0, PARAM_BOWDEN_APPLY_CORRECTION=0)
        for switch, dependents in hidden_by.items():
            syms = dict(profiles.get('encoder').syms, **{switch: 0})
            with cfg._env(cfg._SINGLE_UNIT_ENV):
                kc = cfg._kconfig('encoder_without_' + switch.lower(), syms)
                kc_on = cfg._kconfig('encoder_with_' + switch.lower(), profiles.get('encoder').syms)
            for sym in dependents:
                with self.subTest(switch=switch, symbol=sym):
                    self.assertEqual(kc.syms[sym].visibility, 0)
                    self.assertGreater(kc_on.syms[sym].visibility, 0)
                    self.assertEqual(float(kc.syms[sym].str_value), defaults[sym])


class TestHeaterRotateInPrint(unittest.TestCase):
    """The experimental in-print rotation option only shows once a rotate interval is set."""

    def _kconfig(self, name, **syms):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            return cfg._kconfig(name, dict(profiles.get('qidi').syms, **syms))

    def test_defaults_off_in_the_rendered_parameters(self):
        rendered = cfg.render(profiles.get('qidi'))[PARAMS]
        self.assertRegex(rendered, r'(?m)^heater_rotate_in_print\s*: 0\s')

    def test_rotation_distance_and_speed_render_their_defaults(self):
        rendered = cfg.render(profiles.get('qidi'))[PARAMS]
        self.assertRegex(rendered, r'(?m)^heater_rotate_distance\s*: 100(\.0)?\s')
        self.assertRegex(rendered, r'(?m)^heater_rotate_speed\s*: 0(\.0)?\s')

    def test_not_offered_with_a_shared_gear(self):
        vvd = profiles.get('ercf_vvd').units[-1].syms
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('rotate_in_print_shared_gear', vvd)
        self.assertTrue(kc.is_enabled('MMU_GEAR_ROTATES_SPOOL'))
        self.assertGreater(kc.syms['PARAM_HEATER_ROTATE_INTERVAL'].visibility, 0)
        self.assertEqual(kc.syms['PARAM_HEATER_ROTATE_IN_PRINT'].visibility, 0)

    def test_shown_only_with_a_rotate_interval(self):
        sym = 'PARAM_HEATER_ROTATE_IN_PRINT'
        self.assertGreater(self._kconfig('rotate_interval_set').syms[sym].visibility, 0)
        # Empty input is now rejected by the float editor.
        for interval in ('0', '0.0', '-1'):
            with self.subTest(interval=interval):
                kc = self._kconfig('rotate_interval_unset', PARAM_HEATER_ROTATE_INTERVAL=interval,
                                   PARAM_HEATER_ROTATE_IN_PRINT=1)
                self.assertEqual(kc.syms[sym].visibility, 0)
                with tempfile.TemporaryDirectory() as tmp:
                    path = os.path.join(tmp, '.mmu_config')
                    with cfg._chdir(cfg.INSTALLER):
                        kc.write_config(path)
                    with open(path) as f:
                        self.assertNotIn('CONFIG_%s=' % sym, f.read())


class TestHeaterRotateLoadedSpools(unittest.TestCase):
    """MMU_HEATER ROTATE=2 settings render for a gripped type-B unit with neither an eSpooler
    nor a gear that turns the spool (Night Owl)."""

    def test_rotate_settings_render_for_a_gripped_type_b_unit(self):
        rendered = cfg.render(profiles.get('night_owl'))[PARAMS]
        self.assertRegex(rendered, r'(?m)^heater_rotate_interval\s*: 5(\.0)?\s')
        self.assertRegex(rendered, r'(?m)^heater_rotate_distance\s*: 100(\.0)?\s')
        self.assertRegex(rendered, r'(?m)^heater_rotate_speed\s*: 0(\.0)?\s')
        self.assertNotRegex(rendered, r'(?m)^heater_rotate_in_print')

    def test_not_for_a_type_a_unit(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('rotate_loaded_type_a', dict(profiles.get('tradrack').syms, MMU_HAS_HEATER=True))
        self.assertFalse(kc.is_enabled('MMU_CAN_ROTATE_LOADED_SPOOLS'))
        self.assertEqual(kc.syms['PARAM_HEATER_ROTATE_DISTANCE'].visibility, 0)


class TestAdvancedEncoderEspoolerOptions(unittest.TestCase):

    # section -> {.cfg option: (Kconfig symbol, shipped default, custom value)}
    OPTIONS = {
        'mmu_encoder unit0': {
            'desired_headroom':    ('PARAM_ENCODER_DESIRED_HEADROOM', 5.0, 7.5),
            'average_samples':     ('PARAM_ENCODER_AVERAGE_SAMPLES', 4, 6),
            'flowrate_samples':    ('PARAM_ENCODER_FLOWRATE_SAMPLES', 20, 30),
            'no_movement_samples': ('PARAM_ENCODER_NO_MOVEMENT_SAMPLES', 10, 15),
        },
        'mmu_espooler unit0': {
            'pwm':            ('PARAM_ESPOOLER_PWM', 1, 1),
            'hardware_pwm':   ('PARAM_ESPOOLER_HARDWARE_PWM', 0, 1),
            'cycle_time':     ('PARAM_ESPOOLER_CYCLE_TIME', 0.1, 0.01),
            'scale':          ('PARAM_ESPOOLER_SCALE', 1, 2),
            'value':          ('PARAM_ESPOOLER_VALUE', 0, 0.5),
            'shutdown_value': ('PARAM_ESPOOLER_SHUTDOWN_VALUE', 0, 0.25),
        },
    }

    def test_defaults_and_custom_values_render(self):
        custom = {sym: value for options in self.OPTIONS.values()
                  for sym, _, value in options.values()}
        for label, profile, column in (
                ('defaults', profiles.get('encoder'), 1),
                ('custom', profiles.get('encoder').derive('encoder_custom_advanced', syms=custom), 2)):
            config = cfg.assemble(cfg.render(profile))
            for section, options in self.OPTIONS.items():
                for option, values in options.items():
                    with self.subTest(label=label, section=section, option=option):
                        self.assertEqual(config[section].getfloat(option), values[column])

    def test_pwm_only_options_still_render_with_pwm_off(self):
        pwm_only = ('hardware_pwm', 'cycle_time', 'scale')
        espooler = self.OPTIONS['mmu_espooler unit0']
        custom = {espooler[option][0]: espooler[option][2] for option in pwm_only}
        for label, syms, column in (('defaults', {}, 1), ('custom', custom, 2)):
            profile = profiles.get('encoder').derive(
                'encoder_espooler_digital_' + label, syms=dict(syms, PARAM_ESPOOLER_PWM=0))
            section = cfg.assemble(cfg.render(profile))['mmu_espooler unit0']
            self.assertEqual(section.getint('pwm'), 0)
            for option in pwm_only:
                with self.subTest(label=label, option=option):
                    self.assertEqual(section.getfloat(option), espooler[option][column])


class TestHardwareConfigurationWarnings(unittest.TestCase):

    @staticmethod
    def _kconfig(name, syms):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            return cfg._kconfig(name, syms)

    def test_missing_shared_heater_name_is_warned(self):
        syms = dict(profiles.get('qidi').syms, PARAM_FILAMENT_HEATER='')
        self.assertTrue(self._kconfig('missing_heater_name', syms).is_enabled('W13'))

        syms['PARAM_FILAMENT_HEATER'] = 'qidi_heater'
        self.assertFalse(self._kconfig('configured_heater_name', syms).is_enabled('W13'))

    def test_missing_shared_environment_sensor_name_is_warned(self):
        syms = dict(profiles.get('qidi').syms, PARAM_ENVIRONMENT_SENSOR='')
        self.assertTrue(self._kconfig('missing_environment_name', syms).is_enabled('W14'))

        syms['PARAM_ENVIRONMENT_SENSOR'] = 'qidi_environment'
        self.assertFalse(self._kconfig('configured_environment_name', syms).is_enabled('W14'))

    def test_missing_per_gate_environment_sensor_names_are_warned(self):
        syms = dict(profiles.get('emu').syms)
        syms.update({'PARAM_ENVIRONMENT_SENSOR_GATE_%d' % gate: False
                     for gate in range(5)})
        self.assertTrue(self._kconfig('missing_per_gate_environment_names', syms).is_enabled('W14'))
        self.assertFalse(self._kconfig(
            'configured_per_gate_environment_names', profiles.get('emu').syms
        ).is_enabled('W14'))

    def test_a_per_gate_environment_sensor_above_gate_11_is_seen(self):
        syms = dict(profiles.get('emu').syms, PARAM_NUM_GATES=profiles.MAX_GATES)
        syms.update({'PARAM_ENVIRONMENT_SENSOR_GATE_%d' % gate: False
                     for gate in range(profiles.MAX_GATES - 1)})
        with cfg._env(dict(cfg._SINGLE_UNIT_ENV, F_MAX_GATES=str(profiles.MAX_GATES))):
            kc = cfg._kconfig('last_gate_environment_name', syms)
        self.assertFalse(kc.is_enabled('W14'))


class TestCustomHardwareCapabilities(unittest.TestCase):

    def test_custom_nfc_capability_is_declared_with_the_other_custom_hardware(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kconfig = cfg._kconfig('custom_nfc_capability', profiles.get('qidi').syms)
        self.assertTrue(any(
            node.filename.endswith('Kconfig.capabilities')
            for node in kconfig.syms['CUSTOM_NFC_READER_SETUP'].nodes
        ))

    def test_custom_nfc_setup_does_not_enable_nfc_without_the_capability(self):
        profile = profiles.get('qidi').derive(
            'custom_nfc_without_capability',
            syms={'MMU_HAS_NFC_READER': False},
            extra_params={'CUSTOM_NFC_READER_SETUP': True})
        rendered = cfg.render(profile)
        self.assertNotIn('nfc_deep_read', rendered[PARAMS])


class TestBlobifierFirmwareDetection(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        profile = profiles.get('boxturtle').derive(
            'blobifier_firmware_detection', syms={'MMU_HAS_BLOBIFIER': True})
        cls.parser = cfg.assemble(cfg.render(profile))
        env = jinja2.Environment('{%', '%}', '{', '}', undefined=jinja2.StrictUndefined)
        cls.template = env.from_string(
            cls.parser['gcode_macro _BLOBIFIER_HOME_STEPPER']['gcode'])

    def test_uses_runtime_firmware_and_preserves_initialization_guard(self):
        for kalico, syntax in ((0, 'try_home'), (1, '2')):
            for initialized in (0, 1):
                with self.subTest(kalico=kalico, initialized=initialized):
                    # No _BLOBIFIER_VARS.firmware: firmware selection must come from MMU status.
                    rendered = self.template.render(printer={
                        'mmu': {'kalico': kalico},
                        'gcode_macro BLOBIFIER': {'initialized': initialized},
                    })
                    commands = [line.strip() for line in rendered.splitlines()
                                if line.strip().startswith('MANUAL_STEPPER ')]
                    expected = [] if not initialized else [
                        'MANUAL_STEPPER STEPPER=stepper_blobifier ENABLE=1 SET_POSITION=30 SYNC=1',
                        'MANUAL_STEPPER STEPPER=stepper_blobifier MOVE=0 SPEED=20 STOP_ON_ENDSTOP=' + syntax,
                    ]
                    self.assertEqual(commands, expected)

    def test_generated_variables_do_not_require_firmware_selection(self):
        self.assertNotIn('variable_firmware', self.parser['gcode_macro _BLOBIFIER_VARS'])


class TestBlobifierHooksRender(unittest.TestCase):

    def test_defaults_custom_hooks_and_disabled_cleaning(self):
        defaults = {
            'user_pre_blobifier_extension': '',
            'clean_macro': 'BLOBIFIER_CLEAN',
            'user_post_purge_extension': '',
            'user_post_blobifier_extension': '',
        }
        custom = {
            'user_pre_blobifier_extension': 'MY_PARK',
            'clean_macro': 'MY_CLEAN PASSES=2',
            'user_post_purge_extension': 'RESPOND MSG="purge complete"',
            'user_post_blobifier_extension': 'MY_GANTRY_WIPE',
        }
        for name in ('boxturtle', 'ercf_vvd'):
            for label, enabled, expected in (
                    ('blobifier_disabled', False, defaults),
                    ('defaults', True, defaults),
                    ('custom', True, custom),
                    ('cleaning_disabled', True, dict(defaults, clean_macro=''))):
                with self.subTest(profile=name, settings=label):
                    syms = {'MMU_HAS_BLOBIFIER': enabled}
                    if label in ('custom', 'cleaning_disabled'):
                        syms.update({'VAR_BLOBIFIER_' + key.upper(): value
                                     for key, value in expected.items()})
                    profile = profiles.get(name).derive(
                        name + '_blobifier_hooks_' + label, syms=syms)
                    rendered = cfg.render(profile)
                    cfg.assert_sane(rendered)
                    parser = cfg.assemble(rendered, macros=False)
                    if not enabled:
                        self.assertNotIn('gcode_macro _BLOBIFIER_VARS', parser)
                        continue
                    variables = parser['gcode_macro _BLOBIFIER_VARS']
                    for key, value in expected.items():
                        self.assertEqual(ast.literal_eval(variables['variable_' + key]),
                                         value, key)


class TestMenuconfigMacroStrings(unittest.TestCase):

    def _pre_unload_value(self, configured, profile_name):
        profile = profiles.get('boxturtle').derive(
            profile_name,
            syms={'VAR_SEQUENCE_USER_PRE_UNLOAD_EXTENSION': configured})
        rendered = cfg.render(profile)
        parser = cfg.assemble(rendered, macros=False)
        raw = dict(parser.items('gcode_macro _MMU_SEQUENCE_VARS'))[
            'variable_user_pre_unload_extension']
        return raw, ast.literal_eval(raw)

    def test_plain_gcode_is_rendered_as_a_string_literal(self):
        raw, value = self._pre_unload_value('MY_PRE_UNLOAD', 'macro_string_plain')
        self.assertEqual(raw, '"MY_PRE_UNLOAD"')
        self.assertEqual(value, 'MY_PRE_UNLOAD')

    def test_empty_hook_is_an_empty_string_not_a_blank_value(self):
        raw, value = self._pre_unload_value('', 'macro_string_empty')
        self.assertEqual(raw, '""')
        self.assertEqual(value, '')

    def test_arbitrary_quotes_backslashes_and_newlines_survive_round_trip(self):
        configured = 'RESPOND MSG="can\'t unload" PATH=C:\\tmp\\tool\\nM117 done'
        raw, value = self._pre_unload_value(configured, 'macro_string_escaping')
        self.assertEqual(value, configured.replace('\\n', '\n'))
        self.assertIn('\\"', raw)
        self.assertIn('\\\\tmp', raw)
        self.assertIn('\\n', raw)

    def test_malformed_quoted_input_does_not_abort_jinja_rendering(self):
        configured = 'RESPOND MSG="unterminated'
        raw, value = self._pre_unload_value(configured, 'macro_string_malformed_quote')
        self.assertEqual(value, configured)
        self.assertTrue(raw.startswith('"'))

    def test_unexpected_internal_value_renders_invalid_sentinel_instead_of_raising(self):
        cfg._prepare_imports()
        from installer import build

        class Unstringable:
            def __str__(self):
                raise RuntimeError('cannot stringify')

        with self.assertLogs(level='ERROR'):
            rendered = build.klipper_string_literal(Unstringable())
        self.assertEqual(rendered, build.INVALID_KLIPPER_STRING_LITERAL)
        with self.assertRaises((SyntaxError, ValueError)):
            ast.literal_eval(rendered)

    def test_existing_manually_quoted_workaround_is_not_double_quoted(self):
        raw, value = self._pre_unload_value("'LEGACY_PRE_UNLOAD'",
                                            'macro_string_legacy_quotes')
        self.assertEqual(raw, '"LEGACY_PRE_UNLOAD"')
        self.assertEqual(value, 'LEGACY_PRE_UNLOAD')

    def test_optional_blobifier_fan_name_uses_the_same_encoding(self):
        profile = profiles.get('boxturtle').derive(
            'macro_string_blobifier',
            syms={'MMU_HAS_BLOBIFIER': True,
                  'VAR_BLOBIFIER_FAN_NAME': 'fan_generic fan0'})
        rendered = cfg.render(profile)
        parser = cfg.assemble(rendered, macros=False)
        raw = dict(parser.items('gcode_macro _BLOBIFIER_VARS'))['variable_fan_name']
        self.assertEqual(raw, '"fan_generic fan0"')
        self.assertEqual(ast.literal_eval(raw), 'fan_generic fan0')


class TestEnvironmentSensorReportTime(unittest.TestCase):

    # Choice member -> (sensor_type, i2c_address, report-time option or None), per the
    # Klipper drivers: aht10.py, bme280.py (fixed 0.8s, no option), htu21d.py, sht3x.py and lm75.py
    SENSOR_TYPES = {
        'AHT10':  ('AHT10',  '56',  'aht10_report_time'),
        'AHT1X':  ('AHT1X',  '56',  'aht10_report_time'),
        'AHT2X':  ('AHT2X',  '56',  'aht10_report_time'),
        'AHT3X':  ('AHT3X',  '56',  'aht10_report_time'),
        'BME280': ('BME280', '118', None),
        'HTU21D': ('HTU21D', '64',  'htu21d_report_time'),
        'SI7013': ('SI7013', '64',  'htu21d_report_time'),
        'SI7020': ('SI7020', '64',  'htu21d_report_time'),
        'SI7021': ('SI7021', '64',  'htu21d_report_time'),
        'SHT21':  ('SHT21',  '64',  'htu21d_report_time'),
        'SHT3X':  ('SHT3X',  '68',  'sht3x_report_time'),
        'LM75':   ('LM75',   '72',  'lm75_report_time'),
    }
    CHOICE = 'CHOICE_ENVIRONMENT_SENSOR_TYPE_'

    def _single_sensor(self, name, choice, extra=None):
        profile = profiles.get('boxturtle').derive(
            name,
            syms=dict({
                'MMU_HAS_ENVIRONMENT_SENSOR': True,
                choice: True,
            }, **(extra or {})))
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig(name, profile.syms)
        rendered = cfg.render(profile)
        parser = cfg.assemble(rendered, macros=False)
        sensor = dict(parser.items('temperature_sensor unit0_Env'))
        return kc, sensor

    def _per_gate_sensors(self, name, syms):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig(name, dict({
                'MMU_TYPE_EMU_1_0': True,
                'MMU_HAS_PER_GATE_MCU': True,
            }, **syms))
        rendered = cfg._render_templates(
            (HARDWARE,), kc,
            {'PARAM_TOTAL_NUM_GATES': kc.getint('PARAM_NUM_GATES')})
        parser = cfg.assemble(rendered, macros=False)
        sensors = [dict(parser.items('temperature_sensor unit0_Env%d' % gate))
                   for gate in range(kc.getint('PARAM_NUM_GATES'))]
        return kc, sensors

    def _assert_sensor(self, sensor, member):
        # All driver alternatives must stay covered by the source declaration.
        from installer.build import template_managed_options
        with cfg._chdir(cfg.REPO_ROOT):
            managed = template_managed_options(HARDWARE)['temperature_sensor']
        self.assertFalse(set(sensor) - managed, set(sensor) - managed)
        sensor_type, address, option = self.SENSOR_TYPES[member]
        self.assertEqual(sensor['sensor_type'], sensor_type)
        self.assertEqual(sensor['i2c_address'], address)
        report_options = {k for k in sensor if k.endswith('_report_time')}
        self.assertEqual(report_options, {option} if option else set())
        self.assertNotIn('htu21d_resolution', sensor)
        self.assertNotIn('htu21d_hold_master', sensor)
        if option:
            self.assertEqual(sensor[option], '60')

    def test_every_shared_type_renders_its_driver_options(self):
        for member in self.SENSOR_TYPES:
            with self.subTest(member=member):
                _, sensor = self._single_sensor(
                    'environment_sensor_type_%s' % member.lower(), self.CHOICE + member)
                self._assert_sensor(sensor, member)

    def test_every_per_gate_type_renders_its_driver_options(self):
        members = list(self.SENSOR_TYPES)
        syms = {'%s%s_%d' % (self.CHOICE, member, gate): True
                for gate, member in enumerate(members)}
        syms['PARAM_NUM_GATES'] = len(members)
        kc, sensors = self._per_gate_sensors('environment_sensor_types_per_gate', syms)
        self.assertEqual(len(sensors), len(members))
        for gate, member in enumerate(members):
            with self.subTest(gate=gate, member=member):
                self._assert_sensor(sensors[gate], member)

    def test_shared_and_per_gate_offer_the_same_types(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('environment_sensor_type_members', {})
        pattern = re.compile(r'^%s([A-Z0-9]+?)(_0)?$' % self.CHOICE)
        shared, per_gate = set(), set()
        for name in kc.syms:
            m = pattern.match(name)
            if m:
                (per_gate if m.group(2) else shared).add(m.group(1))
        self.assertEqual(shared, set(self.SENSOR_TYPES))
        self.assertEqual(per_gate, set(self.SENSOR_TYPES))

    def test_zero_report_time_leaves_klipper_default(self):
        for member in ('AHT2X', 'HTU21D', 'SHT3X', 'LM75'):
            with self.subTest(member=member):
                kc, sensor = self._single_sensor(
                    'environment_sensor_zero_report_time_%s' % member.lower(),
                    self.CHOICE + member,
                    {'PARAM_ENVIRONMENT_SENSOR_REPORT_TIME': 0})
                self.assertEqual(
                    kc.syms['PARAM_ENVIRONMENT_SENSOR_REPORT_TIME'].str_value, '0')
                self.assertNotIn(self.SENSOR_TYPES[member][2], sensor)

        _, sensors = self._per_gate_sensors('environment_sensor_zero_report_time_per_gate', {
            self.CHOICE + 'AHT2X_0': True,
            'PARAM_ENVIRONMENT_SENSOR_REPORT_TIME_0': 0,
            self.CHOICE + 'HTU21D_1': True,
            'PARAM_ENVIRONMENT_SENSOR_REPORT_TIME_1': 0,
        })
        self.assertNotIn('aht10_report_time', sensors[0])
        self.assertNotIn('htu21d_report_time', sensors[1])

    def test_report_time_between_zero_and_klipper_minimum_is_rejected(self):
        # A rejected user value falls back to the default
        min_five = ((0, '0'), (1, '60'), (4, '60'), (5, '5'), (300, '300'), (301, '60'))
        min_one = ((0, '0'), (1, '1'), (4, '4'), (300, '300'), (301, '60'))
        cases = {'AHT2X': min_five, 'HTU21D': min_five, 'SHT3X': min_one, 'LM75': min_one}
        base = dict(profiles.get('boxturtle').syms, MMU_HAS_ENVIRONMENT_SENSOR=True)
        for member, member_cases in cases.items():
            for value, expected in member_cases:
                with self.subTest(member=member, value=value):
                    with cfg._env(cfg._SINGLE_UNIT_ENV):
                        kc = cfg._kconfig('environment_sensor_report_time_range', dict(base, **{
                            self.CHOICE + member: True,
                            'PARAM_ENVIRONMENT_SENSOR_REPORT_TIME': value}))
                    self.assertEqual(
                        kc.syms['PARAM_ENVIRONMENT_SENSOR_REPORT_TIME'].str_value, expected)

        for gate, member in ((1, 'HTU21D'), (2, 'SHT3X'), (3, 'LM75')):
            for value, expected in cases[member]:
                with self.subTest(gate=gate, member=member, value=value):
                    with cfg._env(cfg._SINGLE_UNIT_ENV):
                        kc = cfg._kconfig('environment_sensor_report_time_range_per_gate', {
                            'MMU_TYPE_EMU_1_0': True,
                            'MMU_HAS_PER_GATE_MCU': True,
                            '%s%s_%d' % (self.CHOICE, member, gate): True,
                            'PARAM_ENVIRONMENT_SENSOR_REPORT_TIME_%d' % gate: value})
                    self.assertEqual(
                        kc.syms['PARAM_ENVIRONMENT_SENSOR_REPORT_TIME_%d' % gate].str_value,
                        expected)

    def test_htu21d_resolution_and_hold_master_render_only_when_chosen(self):
        resolution = 'CHOICE_ENVIRONMENT_SENSOR_HTU21D_RESOLUTION_'
        hold_master = 'PARAM_ENVIRONMENT_SENSOR_HTU21D_HOLD_MASTER'

        _, sensor = self._single_sensor(
            'environment_sensor_htu21d_options', self.CHOICE + 'HTU21D',
            {resolution + 'TEMP14_HUM12': True, hold_master: 1})
        self.assertEqual(sensor['htu21d_resolution'], 'TEMP14_HUM12')
        self.assertEqual(sensor['htu21d_hold_master'], '1')

        # Values left over from an HTU21D-family type must not reach another driver
        _, sensor = self._single_sensor(
            'environment_sensor_htu21d_options_on_aht', self.CHOICE + 'AHT2X',
            {resolution + 'TEMP14_HUM12': True, hold_master: 1})
        self.assertNotIn('htu21d_resolution', sensor)
        self.assertNotIn('htu21d_hold_master', sensor)

        _, sensors = self._per_gate_sensors('environment_sensor_htu21d_options_per_gate', {
            self.CHOICE + 'SI7021_0': True,
            resolution + 'TEMP11_HUM11_0': True,
            hold_master + '_0': 1,
            self.CHOICE + 'HTU21D_1': True,
            self.CHOICE + 'AHT2X_2': True,
            resolution + 'TEMP13_HUM10_2': True,
            hold_master + '_2': 1,
        })
        self.assertEqual(sensors[0]['htu21d_resolution'], 'TEMP11_HUM11')
        self.assertEqual(sensors[0]['htu21d_hold_master'], '1')
        for gate in (1, 2):
            with self.subTest(gate=gate):
                self.assertNotIn('htu21d_resolution', sensors[gate])
                self.assertNotIn('htu21d_hold_master', sensors[gate])

    def test_aht_sensor_uses_selected_report_time_parameter(self):
        kc, sensor = self._single_sensor(
            'environment_sensor_aht_report_time',
            'CHOICE_ENVIRONMENT_SENSOR_TYPE_AHT2X')

        self.assertEqual(kc.get('PARAM_SENSOR_REPORT_TIME_PARAM'),
                         'aht10_report_time')
        self.assertEqual(sensor['sensor_type'], 'AHT2X')
        self.assertEqual(sensor['aht10_report_time'], '60')

    def test_bme280_sensor_omits_unsupported_report_time_parameter(self):
        kc, sensor = self._single_sensor(
            'environment_sensor_bme_report_time',
            'CHOICE_ENVIRONMENT_SENSOR_TYPE_BME280')

        self.assertEqual(kc.get('PARAM_SENSOR_REPORT_TIME_PARAM'), '')
        self.assertEqual(sensor['sensor_type'], 'BME280')
        self.assertNotIn('aht10_report_time', sensor)
        self.assertNotIn('bme_report_time', sensor)
        self.assertNotIn('bme280_report_time', sensor)

    def test_htu21d_sensor_uses_its_own_report_time_and_address(self):
        kc, sensor = self._single_sensor(
            'environment_sensor_htu21d_report_time',
            'CHOICE_ENVIRONMENT_SENSOR_TYPE_HTU21D')

        self.assertEqual(kc.get('PARAM_SENSOR_REPORT_TIME_PARAM'), 'htu21d_report_time')
        self.assertEqual(sensor['sensor_type'], 'HTU21D')
        self.assertEqual(sensor['htu21d_report_time'], '60')
        self.assertEqual(sensor['i2c_address'], '64')
        self.assertNotIn('aht10_report_time', sensor)

    def test_htu21d_per_gate_sensor(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('environment_sensor_htu21d_per_gate', {
                'MMU_TYPE_EMU_1_0': True,
                'MMU_HAS_PER_GATE_MCU': True,
                'CHOICE_ENVIRONMENT_SENSOR_TYPE_HTU21D_0': True,
            })
        rendered = cfg._render_templates(
            (HARDWARE,), kc,
            {'PARAM_TOTAL_NUM_GATES': kc.getint('PARAM_NUM_GATES')})
        sensor = dict(cfg.assemble(rendered, macros=False).items('temperature_sensor unit0_Env0'))
        self.assertEqual(sensor['sensor_type'], 'HTU21D')
        self.assertEqual(sensor['htu21d_report_time'], '60')
        self.assertEqual(sensor['i2c_address'], '64')

    def test_mixed_per_gate_sensors_select_report_parameter_independently(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('environment_sensor_mixed_per_gate', {
                'MMU_TYPE_EMU_1_0': True,
                'MMU_HAS_PER_GATE_MCU': True,
                'CHOICE_ENVIRONMENT_SENSOR_TYPE_BME280_0': True,
                'CHOICE_ENVIRONMENT_SENSOR_TYPE_AHT1X_1': True,
            })

        rendered = cfg._render_templates(
            (HARDWARE,), kc,
            {'PARAM_TOTAL_NUM_GATES': kc.getint('PARAM_NUM_GATES')})
        parser = cfg.assemble(rendered, macros=False)
        bme = dict(parser.items('temperature_sensor unit0_Env0'))
        aht = dict(parser.items('temperature_sensor unit0_Env1'))

        self.assertEqual(kc.get('PARAM_SENSOR_REPORT_TIME_PARAM_0'), '')
        self.assertEqual(kc.get('PARAM_SENSOR_REPORT_TIME_PARAM_1'),
                         'aht10_report_time')
        self.assertEqual(bme['sensor_type'], 'BME280')
        self.assertNotIn('aht10_report_time', bme)
        self.assertNotIn('bme_report_time', bme)
        self.assertNotIn('bme280_report_time', bme)
        self.assertEqual(aht['sensor_type'], 'AHT1X')
        self.assertEqual(aht['aht10_report_time'], '60')


class TestOptionalBlobifierBucketSwitch(unittest.TestCase):

    def _render_mmu(self, name, syms):
        profile = profiles.get('boxturtle').derive(
            name,
            syms=dict({
                'MMU_HAS_BLOBIFIER': True,
                'PIN_BLOBIFIER_SERVO': 'unit0:PA1',
            }, **syms))
        return cfg.render(profile)[MMU]

    def test_blobifier_does_not_require_a_bucket_switch(self):
        mmu = self._render_mmu('blobifier_without_bucket_switch', {
            'MMU_HAS_BLOBIFIER_BUCKET_SWITCH': False,
        })
        self.assertNotIn('gcode_button bucket', cfg.sections(mmu))
        self.assertNotIn('gcode_macro _BLOBIFIER_BUCKET_SWITCH', cfg.sections(mmu))

    def test_bucket_switch_defaults_to_enabled(self):
        mmu = self._render_mmu('blobifier_default_bucket_switch', {})
        self.assertIn('gcode_button bucket', cfg.sections(mmu))

        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('no_blobifier_bucket_switch_warning', {
                'MMU_HAS_BLOBIFIER': False,
            })
        self.assertFalse(kc.is_enabled('SW4'))

    def test_bucket_switch_is_rendered_when_enabled(self):
        mmu = self._render_mmu('blobifier_with_bucket_switch', {
            'MMU_HAS_BLOBIFIER_BUCKET_SWITCH': True,
            'PIN_BLOBIFIER_BUCKET_SWITCH': '^unit0:PA2',
        })
        parser = cfg.assemble({MMU: mmu})
        self.assertEqual(
            dict(parser.items('gcode_button bucket'))['pin'],
            '^unit0:PA2')
        self.assertEqual(
            dict(parser.items('gcode_button bucket'))['debounce_delay'],
            '0.5')
        self.assertEqual(
            dict(parser.items('gcode_macro _BLOBIFIER_BUCKET_SWITCH'))['variable_armed'],
            '0')
        button_gcode = dict(parser.items('gcode_button bucket'))
        self.assertIn('RESPOND PREFIX="BLOBIFIER"', button_gcode['press_gcode'])
        self.assertIn('Bucket switch pressed', button_gcode['press_gcode'])
        self.assertIn('resetting count', button_gcode['release_gcode'])
        self.assertIn('reset ignored', button_gcode['release_gcode'])

    def test_enabled_bucket_switch_without_a_pin_is_rendered_and_warned(self):
        mmu = self._render_mmu('blobifier_bucket_switch_missing_pin', {
            'MMU_HAS_BLOBIFIER_BUCKET_SWITCH': True,
            'PIN_BLOBIFIER_BUCKET_SWITCH': '',
        })
        self.assertIn('gcode_button bucket', cfg.sections(mmu))

        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('blobifier_bucket_switch_missing_pin_warning', {
                'MMU_HAS_BLOBIFIER': True,
                'MMU_HAS_BLOBIFIER_BUCKET_SWITCH': True,
                'PIN_BLOBIFIER_BUCKET_SWITCH': '',
            })
        self.assertTrue(kc.is_enabled('SW4'))

class TestBlobifierTmcDriverChoice(unittest.TestCase):
    """Driver section comes from Kconfig; a hand edit is reverted on every install."""

    def _render_mmu(self, name, syms, base=None):
        profile = (base or profiles.get('boxturtle')).derive(
            name,
            syms=dict({
                'MMU_HAS_BLOBIFIER': True,
                'CHOICE_BLOBIFIER_TYPE_STEPPER': True,
                'PIN_BLOBIFIER_STEP': 'unit0:PD4',
                'PIN_BLOBIFIER_DIR': '!unit0:PD3',
                'PIN_BLOBIFIER_ENABLE': '!unit0:PD6',
                'PIN_BLOBIFIER_ENDSTOP': '^!unit0:PC15',
            }, **syms))
        return cfg.render(profile)[MMU]

    @staticmethod
    def _drivers(mmu):
        return [s for s in cfg.sections(mmu)
                if s.startswith('tmc') and s.endswith('manual_stepper stepper_blobifier')]

    def test_uart_driver_is_the_default(self):
        mmu = self._render_mmu('blobifier_tmc_default', {
            'PIN_BLOBIFIER_UART': 'unit0:PC14',
        })
        self.assertEqual(self._drivers(mmu), ['tmc2209 manual_stepper stepper_blobifier'])
        driver = dict(cfg.assemble({MMU: mmu}).items(
            'tmc2209 manual_stepper stepper_blobifier'))
        self.assertEqual(driver['uart_pin'], 'unit0:PC14')
        self.assertEqual(driver['run_current'], '0.6')
        self.assertEqual(driver['hold_current'], '0.1')
        self.assertEqual(driver['sense_resistor'], '0.110')
        self.assertNotIn('cs_pin', driver)

    def test_spi_driver_replaces_the_section_rather_than_adding_one(self):
        mmu = self._render_mmu('blobifier_tmc2240', {
            'CHOICE_BLOBIFIER_TMC2240_SPI': True,
            'PIN_BLOBIFIER_CS': 'unit0:PC14',
            'PIN_BLOBIFIER_SPI_SCLK': 'unit0:PG8',
            'PIN_BLOBIFIER_SPI_MOSI': 'unit0:PG6',
            'PIN_BLOBIFIER_SPI_MISO': 'unit0:PG7',
            # A saved hardware bus must not leak into software-SPI output.
            'PARAM_BLOBIFIER_SPI_BUS': 'spi2',
        })
        # Exactly one, or Klipper's mux registry rejects the second at boot
        self.assertEqual(self._drivers(mmu), ['tmc2240 manual_stepper stepper_blobifier'])
        driver = dict(cfg.assemble({MMU: mmu}).items(
            'tmc2240 manual_stepper stepper_blobifier'))
        self.assertEqual(driver['cs_pin'], 'unit0:PC14')
        self.assertEqual(driver['spi_software_sclk_pin'], 'unit0:PG8')
        self.assertEqual(driver['spi_software_miso_pin'], 'unit0:PG7')
        self.assertNotIn('uart_pin', driver)
        self.assertNotIn('spi_bus', driver)
        # tmc2240 takes 'rref', not 'sense_resistor' - Klipper rejects the unknown option
        self.assertNotIn('sense_resistor', driver)

    def test_partial_spi_pins_do_not_silently_select_hardware_spi(self):
        """Keep the requested wiring visible; missing pins must not select another bus."""
        mmu = self._render_mmu('blobifier_tmc2240_partial_spi', {
            'CHOICE_BLOBIFIER_TMC2240_SPI': True,
            'PIN_BLOBIFIER_CS': 'unit0:PC14',
            'PIN_BLOBIFIER_SPI_SCLK': 'unit0:PG8',
        })
        driver = dict(cfg.assemble({MMU: mmu}).items(
            'tmc2240 manual_stepper stepper_blobifier'))
        self.assertEqual(driver['cs_pin'], 'unit0:PC14')
        self.assertEqual(driver['spi_software_sclk_pin'], 'unit0:PG8')
        self.assertEqual(driver['spi_software_mosi_pin'], '')
        self.assertEqual(driver['spi_software_miso_pin'], '')
        self.assertNotIn('spi_bus', driver)

    def test_partial_spi_pins_are_warned(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('blobifier_partial_spi_warning', {
                'MMU_HAS_BLOBIFIER': True,
                'MMU_HAS_BLOBIFIER_BUCKET_SWITCH': False,
                'CHOICE_BLOBIFIER_TYPE_STEPPER': True,
                'CHOICE_BLOBIFIER_TMC5160': True,
                'PIN_BLOBIFIER_CS': 'unit0:PC14',
            })
        pins = ('SCLK', 'MOSI', 'MISO')
        for mask in range(8):
            with self.subTest(mask=mask):
                for index, pin in enumerate(pins):
                    kc.syms['PIN_BLOBIFIER_SPI_' + pin].set_value(
                        'unit0:PG%d' % index if mask & (1 << index) else '')
                self.assertEqual(kc.is_enabled('SW6'), mask not in (0, 7))
        kc.syms['PIN_BLOBIFIER_SPI_MISO'].set_value('')
        for choice in ('CHOICE_BLOBIFIER_TMC2209', 'CHOICE_BLOBIFIER_TMC_NONE'):
            kc.syms[choice].set_value(2)
            self.assertFalse(kc.is_enabled('SW6'))

    def test_named_hardware_spi_bus(self):
        mmu = self._render_mmu('blobifier_named_spi', {
            'CHOICE_BLOBIFIER_TMC5160': True,
            'PIN_BLOBIFIER_CS': 'unit0:PC14',
            'PARAM_BLOBIFIER_SPI_BUS': 'spi2',
        })
        driver = dict(cfg.assemble({MMU: mmu}).items(
            'tmc5160 manual_stepper stepper_blobifier'))
        self.assertEqual(driver['spi_bus'], 'spi2')
        self.assertNotIn('spi_software_sclk_pin', driver)
        self.assertEqual(driver['sense_resistor'], '0.075')

    def test_5160_default_bus_and_custom_resistor(self):
        mmu = self._render_mmu('blobifier_5160_custom_resistor', {
            'CHOICE_BLOBIFIER_TMC5160': True,
            'PIN_BLOBIFIER_CS': 'unit0:PC14',
            'PARAM_BLOBIFIER_SENSE_RESISTOR': '0.050',
        })
        self.assertEqual(self._drivers(mmu), ['tmc5160 manual_stepper stepper_blobifier'])
        driver = dict(cfg.assemble({MMU: mmu}).items(self._drivers(mmu)[0]))
        self.assertEqual(driver['sense_resistor'], '0.050')
        self.assertNotIn('spi_bus', driver)
        self.assertNotIn('spi_software_sclk_pin', driver)
        self.assertNotIn('uart_pin', driver)
        self.assertNotIn('driver_slope_control', driver)

    def test_spi_settings_survive_save_and_reload(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('blobifier_save_spi', {
                'MMU_HAS_BLOBIFIER': True,
                'CHOICE_BLOBIFIER_TYPE_STEPPER': True,
                'CHOICE_BLOBIFIER_TMC5160': True,
                'PIN_BLOBIFIER_CS': 'mcu:PC14',
                'PARAM_BLOBIFIER_SPI_BUS': 'spi2',
                'PARAM_BLOBIFIER_SENSE_RESISTOR': '0.050',
            })
            with tempfile.TemporaryDirectory() as tmp:
                path = os.path.join(tmp, '.mmu_config')
                kc.write_config(path)
                for filter_defaults in (True, False):
                    with self.subTest(filter_defaults=filter_defaults):
                        loaded = cfg._new_kconfig('blobifier_reload_spi')
                        # menuconfig filters defaults; the builder preserves them.
                        loaded.load_config(path, filter_defaults=filter_defaults)
                        mmu = cfg._render_templates(
                            (MMU,), loaded, {'PARAM_TOTAL_NUM_GATES': 4})[MMU]
                        driver = dict(cfg.assemble({MMU: mmu}).items(
                            'tmc5160 manual_stepper stepper_blobifier'))
                        self.assertEqual(driver['cs_pin'], 'mcu:PC14')
                        self.assertEqual(driver['spi_bus'], 'spi2')
                        self.assertEqual(driver['sense_resistor'], '0.050')
                        self.assertNotIn('uart_pin', driver)

    def test_multi_unit_renders_one_shared_blobifier_driver(self):
        mmu = self._render_mmu('two_units_blobifier_spi', {
            'CHOICE_BLOBIFIER_TMC5160': True,
            'PIN_BLOBIFIER_CS': 'unit0:PC14',
            'PARAM_BLOBIFIER_SPI_BUS': 'spi2',
        }, base=TWO_UNIT)
        self.assertEqual(self._drivers(mmu), ['tmc5160 manual_stepper stepper_blobifier'])
        driver = dict(cfg.assemble({MMU: mmu}).items(self._drivers(mmu)[0]))
        self.assertEqual(driver['cs_pin'], 'unit0:PC14')
        self.assertEqual(driver['spi_bus'], 'spi2')

    def test_disabling_blobifier_hides_prompts_and_emits_no_driver(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('blobifier_disabled_spi', {'MMU_HAS_BLOBIFIER': False})
        import kconfiglib
        for name, sym_type in (
                ('PIN_BLOBIFIER_CS', kconfiglib.STRING),
                ('PIN_BLOBIFIER_SPI_SCLK', kconfiglib.STRING),
                ('PARAM_BLOBIFIER_SPI_BUS', kconfiglib.STRING),
                ('PARAM_BLOBIFIER_SENSE_RESISTOR', kconfiglib.FLOAT)):
            self.assertEqual(kc.syms[name].orig_type, sym_type)
            self.assertEqual(kc.syms[name].visibility, 0)
        self.assertEqual(kc.syms['PARAM_BLOBIFIER_TMC'].str_value, '')
        self.assertFalse(kc.is_enabled('BOOL_BLOBIFIER_TMC_SPI'))
        self.assertFalse(kc.is_enabled('SW5'))
        self.assertFalse(kc.is_enabled('SW6'))
        mmu = self._render_mmu('blobifier_disabled_output', {'MMU_HAS_BLOBIFIER': False})
        self.assertEqual(self._drivers(mmu), [])

    def test_hardware_controlled_driver_emits_no_section(self):
        mmu = self._render_mmu('blobifier_tmc_none', {'CHOICE_BLOBIFIER_TMC_NONE': True})
        self.assertIn('manual_stepper stepper_blobifier', cfg.sections(mmu))
        self.assertEqual(self._drivers(mmu), [])

    # Option sets Klipper's own driver modules accept, chip by chip. Every
    # entry below was read off klippy/extras/tmc*.py, not off our templates -
    # an option a chip does not take is a hard config error at boot, not a
    # warning, so the blobifier never comes back until the line is deleted.
    DRIVER_MATRIX = (
        # label      chip choice   klipper section  bus pin     extra syms
        ('2209',     'TMC2209',    'tmc2209', 'uart_pin', {}),
        ('2226',     'TMC2226',    'tmc2209', 'uart_pin', {}),
        ('2208',     'TMC2208',    'tmc2208', 'uart_pin', {}),
        ('2130',     'TMC2130',    'tmc2130', 'cs_pin',   {}),
        ('2660',     'TMC2660',    'tmc2660', 'cs_pin',   {}),
        ('5160',     'TMC5160',    'tmc5160', 'cs_pin',   {}),
        ('2240_spi', 'TMC2240_SPI','tmc2240', 'cs_pin',   {}),
        ('2240_uart','TMC2240_UART','tmc2240', 'uart_pin', {}),
    )

    # sense_resistor is the shunt value; the TMC2240 has no shunt and sizes
    # current from rref instead. The TMC2660 is spreadCycle-only with no
    # hold_current, so both of those lines must be absent for it.
    EXPECTED_OPTIONS = {
        '2209':      {'run_current', 'hold_current', 'interpolate',
                      'stealthchop_threshold', 'sense_resistor'},
        '2226':      {'run_current', 'hold_current', 'interpolate',
                      'stealthchop_threshold', 'sense_resistor'},
        '2208':      {'run_current', 'hold_current', 'interpolate',
                      'stealthchop_threshold', 'sense_resistor'},
        '2130':      {'run_current', 'hold_current', 'interpolate',
                      'stealthchop_threshold', 'sense_resistor'},
        '2660':      {'run_current', 'interpolate', 'sense_resistor'},
        '5160':      {'run_current', 'hold_current', 'interpolate',
                      'stealthchop_threshold', 'sense_resistor'},
        '2240_spi':  {'run_current', 'hold_current', 'interpolate',
                      'stealthchop_threshold', 'rref'},
        '2240_uart': {'run_current', 'hold_current', 'interpolate',
                      'stealthchop_threshold', 'rref'},
    }

    def _render_driver(self, label, choice, section, bus_pin, extra):
        syms = {'CHOICE_BLOBIFIER_' + choice: True}
        syms['PIN_BLOBIFIER_' +
             ('UART' if bus_pin == 'uart_pin' else 'CS')] = 'unit0:PC14'
        syms.update(extra)
        mmu = self._render_mmu('blobifier_matrix_' + label, syms)
        full = section + ' manual_stepper stepper_blobifier'
        self.assertEqual(self._drivers(mmu), [full])
        return dict(cfg.assemble({MMU: mmu}).items(full))

    def test_every_chip_renders_only_options_that_chip_accepts(self):
        for label, choice, section, bus_pin, extra in self.DRIVER_MATRIX:
            with self.subTest(chip=label):
                driver = self._render_driver(label, choice, section, bus_pin, extra)
                other_pin = 'cs_pin' if bus_pin == 'uart_pin' else 'uart_pin'
                self.assertEqual(driver[bus_pin], 'unit0:PC14')
                self.assertNotIn(other_pin, driver)
                self.assertEqual(set(driver) - {bus_pin},
                                 self.EXPECTED_OPTIONS[label])

    def test_chip_specific_current_defaults(self):
        """The shunt fitted to the stick differs per chip; rref is not a shunt."""
        expected = {'2209': ('sense_resistor', '0.110'),
                    '2226': ('sense_resistor', '0.150'),
                    '2208': ('sense_resistor', '0.110'),
                    '2130': ('sense_resistor', '0.110'),
                    '2660': ('sense_resistor', '0.110'),
                    '5160': ('sense_resistor', '0.075'),
                    '2240_spi': ('rref', '12000')}
        for label, choice, section, bus_pin, extra in self.DRIVER_MATRIX:
            if label not in expected:
                continue
            with self.subTest(chip=label):
                driver = self._render_driver(label, choice, section, bus_pin, extra)
                option, value = expected[label]
                self.assertEqual(driver[option], value)

    def test_tmc2660_omits_hold_current_and_stealthchop(self):
        """Klipper's tmc2660 has neither option and rejects the config outright."""
        driver = self._render_driver('2660', 'TMC2660', 'tmc2660', 'cs_pin', {})
        self.assertNotIn('hold_current', driver)
        self.assertNotIn('stealthchop_threshold', driver)
        # sense_resistor has no Klipper default for this chip - it must be emitted
        self.assertEqual(driver['sense_resistor'], '0.110')

    def test_the_chip_choice_carries_the_bus(self):
        """One choice, not two.

        Every chip but the TMC2240 is single-bus, so a separate bus prompt
        showed a single option almost everywhere. The bus is part of the
        chip entry instead, and the TMC2240 simply appears twice.
        """
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('blobifier_chip_bus', {
                'MMU_HAS_BLOBIFIER': True,
                'CHOICE_BLOBIFIER_TYPE_STEPPER': True,
            })
        expected = {'TMC2209': False, 'TMC2226': False, 'TMC2208': False,
                    'TMC2130': True, 'TMC2660': True, 'TMC5160': True,
                    'TMC2240_SPI': True, 'TMC2240_UART': False,
                    'TMC_NONE': False}
        # Kconfig.purging is sourced by both the shared and the per-unit
        # tree, so every member appears twice - dedupe.
        members = list(dict.fromkeys(
            m.name for m in kc.named_choices['CHOICE_BLOBIFIER_TMC'].syms))
        self.assertEqual(members, ['CHOICE_BLOBIFIER_' + c for c in expected])
        for chip, spi in expected.items():
            with self.subTest(chip=chip):
                kc.syms['CHOICE_BLOBIFIER_' + chip].set_value(2)
                self.assertEqual(kc.is_enabled('BOOL_BLOBIFIER_TMC_SPI'), spi)

    def test_both_tmc2240_entries_use_the_same_klipper_module(self):
        """They differ in how the chip is wired, not in the driver."""
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('blobifier_2240_pair', {
                'MMU_HAS_BLOBIFIER': True,
                'CHOICE_BLOBIFIER_TYPE_STEPPER': True,
            })
        for chip in ('TMC2240_SPI', 'TMC2240_UART'):
            with self.subTest(chip=chip):
                kc.syms['CHOICE_BLOBIFIER_' + chip].set_value(2)
                self.assertEqual(kc.get('PARAM_BLOBIFIER_TMC'), 'tmc2240')
                self.assertTrue(kc.is_enabled('BOOL_BLOBIFIER_TMC_HAS_RREF'))

    def test_existing_chips_render_exactly_as_before_the_bus_split(self):
        """Pins the three chips that shipped in #1235 so this stays additive.

        rref is the one addition, and 12000 is Klipper's own default for it,
        so an installed machine's behaviour is unchanged either way.
        """
        unchanged = {
            'tmc2209': ({'CHOICE_BLOBIFIER_TMC2209': True,
                         'PIN_BLOBIFIER_UART': 'unit0:PC14'},
                        {'uart_pin': 'unit0:PC14', 'run_current': '0.6',
                         'hold_current': '0.1', 'interpolate': 'true',
                         'stealthchop_threshold': '99999999',
                         'sense_resistor': '0.110'}),
            'tmc5160': ({'CHOICE_BLOBIFIER_TMC5160': True,
                         'PIN_BLOBIFIER_CS': 'unit0:PC14'},
                        {'cs_pin': 'unit0:PC14', 'run_current': '0.6',
                         'hold_current': '0.1', 'interpolate': 'true',
                         'stealthchop_threshold': '99999999',
                         'sense_resistor': '0.075'}),
            'tmc2240': ({'CHOICE_BLOBIFIER_TMC2240_SPI': True,
                         'PIN_BLOBIFIER_CS': 'unit0:PC14'},
                        {'cs_pin': 'unit0:PC14', 'run_current': '0.6',
                         'hold_current': '0.1', 'interpolate': 'true',
                         'stealthchop_threshold': '99999999',
                         'rref': '12000'}),
        }
        for section, (syms, expected) in unchanged.items():
            with self.subTest(chip=section):
                mmu = self._render_mmu('blobifier_parity_' + section, syms)
                full = section + ' manual_stepper stepper_blobifier'
                self.assertEqual(self._drivers(mmu), [full])
                self.assertEqual(dict(cfg.assemble({MMU: mmu}).items(full)), expected)

    def test_config_saved_before_the_bus_split_still_resolves(self):
        """A real installed .mmu_config, predating both changes at once.

        It names no bus at all, so the bus has to fall out of the chip
        choice or olddefconfig moves the machine onto the wrong one. And
        it still spells the pins with the STEPPER infix, so the value only
        survives if HH_RENAMED_SYMBOLS carries it across. Those are the two
        ways this change could silently break an installed machine, and this
        is the fixture where they meet - so the pin names here are
        deliberately the OLD ones and must not be renamed.
        """
        legacy = ('CONFIG_MMU_HAS_BLOBIFIER=y\n'
                  'CONFIG_CHOICE_BLOBIFIER_TYPE_STEPPER=y\n'
                  'CONFIG_%s=y\n'
                  'CONFIG_PIN_BLOBIFIER_STEPPER_%s="unit0:PC14"\n')
        for chip, pin, section, wanted_spi in (
                ('CHOICE_BLOBIFIER_TMC2209', 'UART', 'tmc2209', False),
                ('CHOICE_BLOBIFIER_TMC5160', 'CS', 'tmc5160', True),
                ('CHOICE_BLOBIFIER_TMC2240', 'CS', 'tmc2240', True)):
            with self.subTest(chip=chip):
                with cfg._env(cfg._SINGLE_UNIT_ENV):
                    kc = cfg._new_kconfig('legacy_' + chip)
                    with tempfile.TemporaryDirectory() as tmp:
                        path = os.path.join(tmp, '.mmu_config')
                        with open(path, 'w') as handle:
                            handle.write(legacy % (chip, pin))
                        kc.load_config(path, filter_defaults=True)
                        mmu = cfg._render_templates(
                            (MMU,), kc, {'PARAM_TOTAL_NUM_GATES': 4})[MMU]
                self.assertEqual(kc.is_enabled('BOOL_BLOBIFIER_TMC_SPI'), wanted_spi)
                full = section + ' manual_stepper stepper_blobifier'
                self.assertEqual(self._drivers(mmu), [full])
                driver = dict(cfg.assemble({MMU: mmu}).items(full))
                self.assertEqual(driver['cs_pin' if wanted_spi else 'uart_pin'],
                                 'unit0:PC14')

    def test_missing_driver_pin_is_warned(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('blobifier_tmc_missing_uart_pin', {
                'MMU_HAS_BLOBIFIER': True,
                'CHOICE_BLOBIFIER_TYPE_STEPPER': True,
                'PIN_BLOBIFIER_UART': '',
            })
        self.assertTrue(kc.is_enabled('SW5'))

        # Whichever bus the chip lands on, SW5 must key off that bus's pin.
        for chip, pin in (('TMC2226', 'UART'), ('TMC2208', 'UART'),
                          ('TMC2130', 'CS'), ('TMC2660', 'CS'),
                          ('TMC5160', 'CS'), ('TMC2240_SPI', 'CS')):
            with self.subTest(chip=chip):
                kc.syms['CHOICE_BLOBIFIER_' + chip].set_value(2)
                self.assertTrue(kc.is_enabled('SW5'))
                kc.syms['PIN_BLOBIFIER_' + pin].set_value('unit0:PC14')
                self.assertFalse(kc.is_enabled('SW5'))
                kc.syms['PIN_BLOBIFIER_' + pin].set_value('')

        # A TMC2240 moved to UART must warn about the UART pin, not the CS one
        kc.syms['CHOICE_BLOBIFIER_TMC2240_UART'].set_value(2)
        kc.syms['PIN_BLOBIFIER_CS'].set_value('unit0:PC14')
        self.assertTrue(kc.is_enabled('SW5'))
        kc.syms['PIN_BLOBIFIER_UART'].set_value('unit0:PC13')
        self.assertFalse(kc.is_enabled('SW5'))
        kc.syms['PIN_BLOBIFIER_CS'].set_value('')
        kc.syms['PIN_BLOBIFIER_UART'].set_value('')

        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('blobifier_tmc_none_needs_no_pin', {
                'MMU_HAS_BLOBIFIER': True,
                'CHOICE_BLOBIFIER_TYPE_STEPPER': True,
                'CHOICE_BLOBIFIER_TMC_NONE': True,
            })
        self.assertFalse(kc.is_enabled('SW5'))


# Deliberately TWO IDENTICAL BOXTURTLES rather than the real ercf_vvd profile. The point is
# to test the multi-unit RENDER PATH, so both units being the machine every other test
# already trusts means a failure here is the path and not an ERCF or ViViD quirk. It lives
# in this file rather than the PROFILES registry because it is a test fixture, not a machine
# anyone would run.
# Note there are NO shared syms. MULTI_UNIT, MULTI_UNIT_ENTRY_POINT and MMU_UNITS all have
# no prompt (Kconfig:146-162) - they are driven purely by env, so setting them here would warn
# and do nothing. Supplying `units` is the whole declaration; cfg.py derives the rest, which is
# why clone_across_units() needs to say so little.
TWO_UNIT = profiles.clone_across_units(
    'two_boxturtles', profiles.get('boxturtle'), ('unit0', 'unit1'),
    description='two BoxTurtles, for the multi-unit render path')


class TestMmuCfgTunables(unittest.TestCase):
    """mmu.cfg callback macros and servo geometry come from Kconfig, defaulting to the old literals"""

    MACROS = {
        'pause_macro': 'PAUSE',
        'action_changed_macro': '_MMU_ACTION_CHANGED',
        'print_state_changed_macro': '_MMU_PRINT_STATE_CHANGED',
        'mmu_event_macro': '_MMU_EVENT',
        'post_preload_macro': '_MMU_POST_PRELOAD',
        'pre_unload_macro': '_MMU_PRE_UNLOAD',
        'post_form_tip_macro': '_MMU_POST_FORM_TIP',
        'post_unload_macro': '_MMU_POST_UNLOAD',
        'pre_load_macro': '_MMU_PRE_LOAD',
        'post_load_macro': '_MMU_POST_LOAD',
        'unload_sequence_macro': '_MMU_UNLOAD_SEQUENCE',
        'load_sequence_macro': '_MMU_LOAD_SEQUENCE',
    }
    GANTRY = {'maximum_servo_angle': '180', 'minimum_pulse_width': '0.00075',
              'maximum_pulse_width': '0.00225', 'initial_angle': '180'}
    CUTTER = {'maximum_servo_angle': '180', 'minimum_pulse_width': '0.0005',
              'maximum_pulse_width': '0.0025'}
    SERVOS = {
        'MMU_HAS_TOOLHEAD_CUTTER': True,
        'MMU_HAS_GANTRY_BUMPER_SERVO': True,
        'PIN_GANTRY_BUMPER_SERVO': 'unit0:PA3',
        'MMU_HAS_SERVO_CUTTER': True,
        'PIN_SERVO_CUTTER_SERVO': 'unit0:PA4',
        'MMU_HAS_BLOBIFIER': True,
        'PIN_BLOBIFIER_SERVO': 'unit0:PA1',
        'MMU_HAS_BLOBIFIER_BUCKET_SWITCH': False,
    }

    def _render(self, name, syms):
        rendered = cfg.render(profiles.get('boxturtle').derive(name, syms=syms))
        cfg.assert_sane(rendered)
        return cfg.assemble({MMU: rendered[MMU]}, macros=False)

    def _assert_options(self, parser, section, expected):
        options = dict(parser.items(section))
        for key, value in expected.items():
            with self.subTest(section=section, option=key):
                self.assertEqual(options[key], value)

    def test_defaults_match_previous_literals(self):
        parser = self._render('mmu_cfg_tunable_defaults', self.SERVOS)
        self._assert_options(parser, 'mmu_parameters', self.MACROS)
        self._assert_options(parser, 'mmu_servo mmu_gantry_servo', self.GANTRY)
        self._assert_options(parser, 'mmu_servo cut_servo', self.CUTTER)
        self._assert_options(parser, 'mmu_servo blobifier', {
            'maximum_servo_angle': '180', 'minimum_pulse_width': '0.00053',
            'maximum_pulse_width': '0.0023'})
        # Only the gantry servo set an initial angle before it was optional
        self.assertNotIn('initial_angle', parser['mmu_servo cut_servo'])
        self.assertNotIn('initial_angle', parser['mmu_servo blobifier'])

    def test_initial_angle_toggles(self):
        parser = self._render('mmu_cfg_tunable_initial_angles', dict(self.SERVOS, **{
            'BOOL_GANTRY_SERVO_INITIAL_ANGLE': False,
            'BOOL_SERVO_CUTTER_INITIAL_ANGLE': True,
            'BOOL_BLOBIFIER_SERVO_INITIAL_ANGLE': True,
        }))
        self.assertNotIn('initial_angle', parser['mmu_servo mmu_gantry_servo'])
        self._assert_options(parser, 'mmu_servo cut_servo', {'initial_angle': '70'})
        self._assert_options(parser, 'mmu_servo blobifier', {'initial_angle': '180'})

    def test_gantry_defaults_survive_hidden_prompts(self):
        # Gantry servo enabled (e.g. implied) while tip cutting, and so its prompts, is off
        syms = dict(self.SERVOS, MMU_HAS_TOOLHEAD_CUTTER=False)
        parser = self._render('mmu_cfg_tunable_hidden_gantry', syms)
        self._assert_options(parser, 'mmu_servo mmu_gantry_servo', self.GANTRY)

    def test_values_are_rendered(self):
        parser = self._render('mmu_cfg_tunable_values', dict(self.SERVOS, **{
            'PARAM_PAUSE_MACRO': 'MY_PAUSE',
            'PARAM_LOAD_SEQUENCE_MACRO': 'MY_LOAD_SEQUENCE',
            'PARAM_GANTRY_SERVO_MAXIMUM_ANGLE': 270,
            'PARAM_GANTRY_SERVO_MIN_PULSE_WIDTH': '0.0006',
            'PARAM_GANTRY_SERVO_MAX_PULSE_WIDTH': '0.0024',
            'PARAM_GANTRY_SERVO_INITIAL_ANGLE': 170,
            'PARAM_SERVO_CUTTER_MAXIMUM_ANGLE': 60,
            'PARAM_SERVO_CUTTER_MIN_PULSE_WIDTH': '0.0007',
            'PARAM_SERVO_CUTTER_MAX_PULSE_WIDTH': '0.0023',
            'BOOL_SERVO_CUTTER_INITIAL_ANGLE': True,
            'PARAM_SERVO_CUTTER_INITIAL_ANGLE': 15,
            'PARAM_BLOBIFIER_SERVO_MAXIMUM_ANGLE': 270,
            'BOOL_BLOBIFIER_SERVO_INITIAL_ANGLE': True,
            'PARAM_BLOBIFIER_SERVO_INITIAL_ANGLE': 160,
        }))
        self._assert_options(parser, 'mmu_parameters', dict(
            self.MACROS, pause_macro='MY_PAUSE', load_sequence_macro='MY_LOAD_SEQUENCE'))
        self._assert_options(parser, 'mmu_servo mmu_gantry_servo', {
            'maximum_servo_angle': '270', 'minimum_pulse_width': '0.0006',
            'maximum_pulse_width': '0.0024', 'initial_angle': '170'})
        self._assert_options(parser, 'mmu_servo cut_servo', {
            'maximum_servo_angle': '60', 'minimum_pulse_width': '0.0007',
            'maximum_pulse_width': '0.0023', 'initial_angle': '15'})
        self._assert_options(parser, 'mmu_servo blobifier', {
            'maximum_servo_angle': '270', 'initial_angle': '160'})

    STEPPER = {
        'MMU_HAS_BLOBIFIER': True,
        'CHOICE_BLOBIFIER_TYPE_STEPPER': True,
        'MMU_HAS_BLOBIFIER_BUCKET_SWITCH': False,
        'PIN_BLOBIFIER_STEP': 'unit0:PD4',
        'PIN_BLOBIFIER_DIR': '!unit0:PD3',
        'PIN_BLOBIFIER_ENABLE': '!unit0:PD6',
        'PIN_BLOBIFIER_ENDSTOP': '^!unit0:PC15',
    }

    def test_blobifier_stepper_defaults_match_previous_literals(self):
        parser = self._render('mmu_cfg_tunable_stepper_defaults', self.STEPPER)
        self._assert_options(parser, 'manual_stepper stepper_blobifier', {
            'microsteps': '4', 'gear_ratio': '1:1', 'rotation_distance': '62.83',
            'position_min': '0', 'position_max': '21', 'homing_speed': '20',
            'velocity': '150', 'accel': '1000'})

    def test_blobifier_stepper_values_are_rendered(self):
        parser = self._render('mmu_cfg_tunable_stepper_values', dict(self.STEPPER, **{
            'PARAM_BLOBIFIER_STEPPER_MICROSTEPS': 16,
            'PARAM_BLOBIFIER_STEPPER_GEAR_RATIO': '57:11, 2:1',
            'PARAM_BLOBIFIER_STEPPER_ROTATION_DISTANCE': '40.5',
            'PARAM_BLOBIFIER_STEPPER_POSITION_MIN': '-1',
            'PARAM_BLOBIFIER_STEPPER_POSITION_MAX': '25',
            'PARAM_BLOBIFIER_STEPPER_HOMING_SPEED': '10',
            'PARAM_BLOBIFIER_STEPPER_VELOCITY': '120',
            'PARAM_BLOBIFIER_STEPPER_ACCEL': '800',
        }))
        self._assert_options(parser, 'manual_stepper stepper_blobifier', {
            'microsteps': '16', 'gear_ratio': '57:11, 2:1', 'rotation_distance': '40.5',
            'position_min': '-1', 'position_max': '25', 'homing_speed': '10',
            'velocity': '120', 'accel': '800'})

    def test_multi_unit_renders_macro_defaults(self):
        rendered = cfg.render(TWO_UNIT)
        parser = cfg.assemble({MMU: rendered[MMU]}, macros=False)
        self._assert_options(parser, 'mmu_parameters', self.MACROS)


class TestConsoleStatistics(unittest.TestCase):
    """mmu.cfg console statistics options come from Kconfig, defaulting to the old literals"""

    DEFAULTS = {
        'console_stat_columns': 'unload, load, post_load, total',
        'console_stat_rows': 'total, total_average, job, job_average, last',
        'console_gate_stat': 'emoticon',
        'console_always_output_full': '1',
        'console_show_colored_text': '1',
        'console_show_filament_color': '1',
    }

    def _options(self, rendered):
        cfg.assert_sane(rendered)
        parser = cfg.assemble({MMU: rendered[MMU]}, macros=False)
        return {k: parser['mmu_parameters'][k] for k in self.DEFAULTS}

    def test_defaults_match_previous_literals(self):
        rendered = cfg.render(profiles.get('boxturtle').derive('console_stat_defaults', syms={}))
        self.assertEqual(self._options(rendered), self.DEFAULTS)

    def test_values_are_rendered(self):
        rendered = cfg.render(profiles.get('boxturtle').derive('console_stat_values', syms={
            'PARAM_CONSOLE_STAT_COLUMNS': 'pre_load, purge, total',
            'PARAM_CONSOLE_STAT_ROWS': 'last, job',
            'CHOICE_CONSOLE_GATE_STAT_PERCENTAGE': True,
            'PARAM_CONSOLE_ALWAYS_OUTPUT_FULL': 0,
            'PARAM_CONSOLE_SHOW_COLORED_TEXT': 0,
            'PARAM_CONSOLE_SHOW_FILAMENT_COLOR': 0,
        }))
        self.assertEqual(self._options(rendered), {
            'console_stat_columns': 'pre_load, purge, total',
            'console_stat_rows': 'last, job',
            'console_gate_stat': 'percentage',
            'console_always_output_full': '0',
            'console_show_colored_text': '0',
            'console_show_filament_color': '0',
        })

    def test_multi_unit_renders_defaults(self):
        self.assertEqual(self._options(cfg.render(TWO_UNIT)), self.DEFAULTS)


class TestMultiUnitRender(unittest.TestCase):
    """
    A multi-unit render is THREE Kconfig parses with different env, not one
    (install.sh:385-432). Everything here is a way for that plumbing to be silently wrong.
    """

    @classmethod
    def setUpClass(cls):
        cls.rendered = cfg.render(TWO_UNIT)

    def test_no_silent_misrender(self):
        """
        The cheapest and most specific check on the per-unit env: get MCU_NAME wrong and
        unit1's pins render as ':PD5' rather than 'unit1:PD5'.
        """
        cfg.assert_sane(self.rendered)

    def test_produces_the_installers_file_set_in_include_order(self):
        """
        Per-unit files carry a _<unit> suffix (Makefile:151-158) while mmu.cfg and
        mmu_macro_vars.cfg stay single. Insertion order IS include order for assemble(),
        and Klipper's glob is sorted.
        """
        self.assertEqual(list(self.rendered), [
            'config/base/mmu.cfg',
            'config/base/mmu_hardware_unit0.cfg',
            'config/base/mmu_hardware_unit1.cfg',
            'config/base/mmu_macro_vars.cfg',
            'config/base/mmu_parameters_unit0.cfg',
            'config/base/mmu_parameters_unit1.cfg',
        ])

    def test_each_unit_gets_its_own_mcu_pins(self):
        """
        THE test for per-parse env. kconfiglib expands $(MCU_NAME) into every board pin
        default at parse time, so if the second parse reused the first's env, unit1's
        hardware would be full of 'unit0:' pins - a valid-looking config wired to the wrong
        board.
        """
        for unit in ('unit0', 'unit1'):
            hw = self.rendered['config/base/mmu_hardware_%s.cfg' % unit]
            chips = {m.group(1) for m in re.finditer(r'[:!^~]?(unit\d+):', hw)}
            self.assertEqual(chips, {unit},
                             '%s references chips %s' % (unit, sorted(chips)))

    def test_units_are_declared_on_mmu_machine(self):
        parser = cfg.assemble(self.rendered)
        self.assertEqual(dict(parser.items('mmu_machine'))['units'], 'unit0,unit1')

    def test_gate_counts_are_per_unit_and_the_total_is_their_sum(self):
        """
        PARAM_TOTAL_NUM_GATES is the CROSS-UNIT SUM (build.py:481-492), not this unit's
        count. It drives the Tx macro wrappers, which are printer-wide - so a machine with
        4+4 gates needs T0..T7, and getting it wrong silently loses half the tools.
        """
        parser = cfg.assemble(self.rendered)
        for unit in ('unit0', 'unit1'):
            self.assertEqual(int(dict(parser.items('mmu_unit %s' % unit))['num_gates']), 4)
        tools = sorted(int(m.group(1)) for m in
                       (re.fullmatch(r'gcode_macro T(\d+)', s) for s in parser.sections())
                       if m)
        self.assertEqual(tools, list(range(8)),
                         'expected T0..T7 for a 4+4 gate machine')

    def test_a_multi_unit_render_does_not_leak_env_into_later_renders(self):
        """
        The env-leak guard, and the reason _env() restores rather than just assigns.

        ORDER IS LOAD-BEARING: the multi-unit render has to happen BETWEEN the two
        single-unit ones, because a leak only shows in a parse that follows it. A leaked
        MCU_NAME=unit1 would re-render boxturtle against unit1's MCU - wrong output, not an
        error, and assert_sane cannot see it because the pins are still well-formed.

        This also fails if the _render_cache key ever stops accounting for the units, since
        a stale cache would hand back the first render and hide a genuine leak.
        """
        before = cfg.render(profiles.get('boxturtle'))
        cfg.render(TWO_UNIT)
        # A distinct name so the cache cannot answer this from the first call
        again = cfg.render(profiles.Profile(
            'boxturtle_after_multi_unit',
            syms=dict(profiles.get('boxturtle').syms),
            description='env-leak guard'))

        self.assertEqual(sorted(before), sorted(again))
        for name in before:
            self.assertEqual(before[name], again[name],
                             '%s changed after an intervening multi-unit render - env '
                             'leaked out of _env()' % name)


# A component is named in TWO places in the generated config: the `encoder : X` /
# `buffer : X` line in [mmu_unit] and the `[mmu_encoder X]` / `[mmu_buffer X]` section that
# defines it. The section is always named after the owning unit, and only a unit sharing
# another's component chooses the name it points at, so the two cannot disagree.
class TestComponentNames(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.shared = cfg.render(profiles.SHARED_ENCODER)
        cfg.assert_sane(cls.shared)

    @staticmethod
    def _declared(hardware, unit, option):
        """The component name a unit's [mmu_unit] section points at."""
        parser = cfg.assemble({'mmu_hardware': hardware}, macros=False)
        return dict(parser.items('mmu_unit %s' % unit))[option]

    def test_an_owned_component_is_named_after_its_unit(self):
        rendered = cfg.render(profiles.get('boxturtle').derive('owned_names', syms={
            'MMU_HAS_ENCODER': True,
            'PIN_ENCODER': 'unit0:PB7',
        }))
        cfg.assert_sane(rendered)
        sections = cfg.sections(rendered[HARDWARE])
        for kind in ('encoder', 'buffer'):
            with self.subTest(kind=kind):
                self.assertIn('mmu_%s unit0' % kind, sections)
                self.assertEqual(self._declared(rendered[HARDWARE], 'unit0', kind), 'unit0')

    def test_a_name_saved_by_an_older_install_names_the_section_too(self):
        """
        v4.0 prompted for these names on an owning unit but named the section after the
        unit, so a typed name left [mmu_unit] pointing at nothing. It now names the section.
        """
        rendered = cfg.render(profiles.get('boxturtle').derive('stale_names', syms={
            'MMU_HAS_ENCODER': True,
            'PIN_ENCODER': 'unit0:PB7',
            'PARAM_ENCODER_NAME': 'headcoder',
            'PARAM_SYNC_FEEDBACK_BUFFER_NAME': 'shared_bowden_buffer'}))
        cfg.assert_sane(rendered)
        sections = cfg.sections(rendered[HARDWARE])
        for kind, name in (('encoder', 'headcoder'), ('buffer', 'shared_bowden_buffer')):
            with self.subTest(kind=kind):
                self.assertIn('mmu_%s %s' % (kind, name), sections)
                self.assertNotIn('mmu_%s unit0' % kind, sections)
                self.assertEqual(self._declared(rendered[HARDWARE], 'unit0', kind), name)

    def test_only_the_owning_unit_defines_a_shared_component(self):
        """The sharer points at the owner's sections and renders none of its own."""
        owner = self.shared['config/base/mmu_hardware_unit0.cfg']
        sharer = self.shared['config/base/mmu_hardware_unit1.cfg']
        for kind in ('encoder', 'buffer'):
            with self.subTest(kind=kind):
                self.assertIn('mmu_%s unit0' % kind, cfg.sections(owner))
                self.assertEqual(
                    [s for s in cfg.sections(sharer) if s.startswith('mmu_%s ' % kind)], [])
                self.assertEqual(self._declared(owner, 'unit0', kind), 'unit0')
                self.assertEqual(self._declared(sharer, 'unit1', kind), 'unit0')

    @staticmethod
    def _encoder_offsets(rendered):
        offsets = {}
        for unit in ('unit0', 'unit1'):
            name = 'config/base/mmu_parameters_%s.cfg' % unit
            params = dict(cfg.assemble({name: rendered[name]}, macros=False).items(
                'mmu_unit_parameters %s' % unit))
            offsets[unit] = params.get('gate_endstop_to_encoder')
        return offsets

    def test_a_sharer_sets_its_own_encoder_offset(self):
        """gate_endstop_to_encoder is per unit, so a sharer's own value is rendered."""
        self.assertEqual(self._encoder_offsets(self.shared), {'unit0': '10', 'unit1': '25'})

    def test_a_sharer_gets_its_own_encoder_offset_default(self):
        """
        With no value set, the sharer gets the Kconfig default from its own exit sensor.
        The harness renders explicit values even on hidden symbols, so only the default
        shows whether the prompt is visible on a sharer: hidden, it rendered as an empty,
        unparsable `gate_endstop_to_encoder :`.
        """
        owner, sharer = profiles.SHARED_ENCODER.units
        syms = dict(sharer.syms)
        del syms['PARAM_GATE_ENDSTOP_TO_ENCODER']
        rendered = cfg.render(profiles.SHARED_ENCODER.derive(
            'shared_encoder_default_offset',
            units=[owner, profiles.UnitProfile('unit1', syms, index=1)]))
        cfg.assert_sane(rendered)
        self.assertEqual(self._encoder_offsets(rendered), {'unit0': '10', 'unit1': '10'})


class TestSelectorTypeChoice(unittest.TestCase):
    """
    The CHOICE_SELECTOR_TYPE menu (installer/Kconfig.selector_type, depends on MMU_CUSTOM) is
    not exercised by any Profile - every real machine picks its selector implicitly, through
    its own mmu_types/Kconfig.<vendor> defaults, never through this menu. So a broken choice
    here has no other test to catch it; hence going straight at kconfiglib rather than adding a
    whole custom-MMU profile just to reach one menu.

    LinearMultiGearSelector specifically had a typo'd symbol name (LINEAR_MUTLI_GEAR_SELECTOR)
    at the choice-option declaration, while the PARAM_SELECTOR_TYPE default (and
    Kconfig.speeds' depends on) used the correctly-spelled LINEAR_MULTI_GEAR_SELECTOR - a
    symbol that therefore never existed, so selecting this option in the installer silently
    fell through to the "VirtualSelector # Safety" catch-all instead.
    """

    def test_choosing_linear_multi_gear_selector_sets_the_matching_param(self):
        with cfg._env({}):
            kc = cfg._kconfig('linear-multi-gear-selector-choice', {
                'MMU_CUSTOM': True,
                'CHOICE_SELECTOR_TYPE_LINEAR_MULTI_GEAR_SELECTOR': True,
            })
        self.assertEqual(kc.syms['PARAM_SELECTOR_TYPE'].str_value, 'LinearMultiGearSelector')


class TestRenderKconfigReuse(unittest.TestCase):
    """Rendering reuses parse trees without leaking one profile's values into another."""

    def setUp(self):
        cfg._render_cache.clear()
        cfg._render_kconfig_cache.clear()

    def tearDown(self):
        cfg._render_cache.clear()
        cfg._render_kconfig_cache.clear()

    def test_single_unit_profiles_share_one_parse_and_reset_values(self):
        original = cfg._new_kconfig
        parses = []

        def counted(label):
            parses.append(label)
            return original(label)

        cfg._new_kconfig = counted
        self.addCleanup(setattr, cfg, '_new_kconfig', original)

        first = profiles.get('boxturtle').derive(
            'reuse_first', syms={'PARAM_GATE_PARKING_DISTANCE': -81})
        second = profiles.get('boxturtle').derive(
            'reuse_second', syms={'PARAM_GATE_PARKING_DISTANCE': -82})
        first_parser = cfg.assemble(cfg.render(first))
        second_parser = cfg.assemble(cfg.render(second))

        self.assertEqual(len(parses), 1)
        self.assertEqual(dict(first_parser.items('mmu_unit_parameters unit0'))[
            'gate_parking_distance'], '-81')
        self.assertEqual(dict(second_parser.items('mmu_unit_parameters unit0'))[
            'gate_parking_distance'], '-82')

    def test_multi_unit_environments_never_share_a_tree(self):
        original = cfg._new_kconfig
        parses = []

        def counted(label):
            parses.append(label)
            return original(label)

        cfg._new_kconfig = counted
        self.addCleanup(setattr, cfg, '_new_kconfig', original)

        cfg.render(TWO_UNIT)

        self.assertEqual(len(parses), 3)
        self.assertEqual(set(parses), {
            'two_boxturtles', 'two_boxturtles:unit0', 'two_boxturtles:unit1'})


class TestPreviousKconfigSelections(unittest.TestCase):
    """Unavailable dynamic devices remain selectable through a stable previous option."""

    KCONFIG_TEMPLATE = '''\
mainmenu "Previous selection test"

config CURRENT_AVAILABLE
  bool
  default %s

choice DEVICE_CHOICE
  prompt "Select device"
  default DEVICE_PREVIOUS if "$(saved-config-value,PARAM_DEVICE)" != ""
  default DEVICE_CURRENT if CURRENT_AVAILABLE

  config DEVICE_PREVIOUS
    bool "Previous selection: $(saved-config-value,PARAM_DEVICE)"
    depends on "$(saved-config-value,PARAM_DEVICE)" != ""

  config DEVICE_CURRENT
    bool "Current device"
    depends on CURRENT_AVAILABLE

  config DEVICE_OTHER
    bool "Other"
endchoice

config PARAM_DEVICE
  string
  default "$(saved-config-value,PARAM_DEVICE)" if DEVICE_PREVIOUS
  default "/dev/current" if DEVICE_CURRENT
  default "/dev/other" if DEVICE_OTHER
'''

    @classmethod
    def setUpClass(cls):
        cfg._prepare_imports()
        import kconfiglib
        cls.kconfiglib = kconfiglib

    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.kconfig_path = os.path.join(self.tmpdir.name, 'Kconfig')
        self.config_path = os.path.join(self.tmpdir.name, '.config')

    def tearDown(self):
        self.tmpdir.cleanup()

    def _parse(self, current_available):
        with open(self.kconfig_path, 'w') as f:
            f.write(self.KCONFIG_TEMPLATE % ('y' if current_available else 'n'))
        with cfg._env({'KCONFIG_CONFIG': self.config_path}):
            return self.kconfiglib.Kconfig(self.kconfig_path, warn=False)

    def test_previous_option_survives_discovery_changes_and_tracks_new_selection(self):
        kc = self._parse(current_available=True)
        self.assertEqual(kc.named_choices['DEVICE_CHOICE'].selection.name,
                         'DEVICE_CURRENT')
        kc.write_config(self.config_path, save_old=False)

        with open(self.config_path) as f:
            saved = f.read()
        self.assertIn('CONFIG_PARAM_DEVICE="/dev/current" #~DEFAULT~#', saved)

        kc = self._parse(current_available=False)
        kc.load_config(self.config_path)
        self.assertEqual(kc.named_choices['DEVICE_CHOICE'].selection.name,
                         'DEVICE_PREVIOUS')
        self.assertEqual(kc.syms['PARAM_DEVICE'].str_value, '/dev/current')
        self.assertEqual(kc.syms['DEVICE_PREVIOUS'].nodes[0].prompt[0],
                         'Previous selection: /dev/current')

        kc.syms['DEVICE_OTHER'].set_value(2)
        kc.write_config(self.config_path, save_old=False)
        kc = self._parse(current_available=False)
        kc.load_config(self.config_path)
        self.assertEqual(kc.named_choices['DEVICE_CHOICE'].selection.name,
                         'DEVICE_OTHER')
        self.assertEqual(kc.syms['PARAM_DEVICE'].str_value, '/dev/other')

    def test_canbus_discovery_aggregates_interfaces_and_splits_selection(self):
        klipper_home = os.path.join(self.tmpdir.name, 'klipper')
        python_path = os.path.join(self.tmpdir.name, 'klippy-env', 'bin', 'python')
        mock_bin = os.path.join(self.tmpdir.name, 'bin')
        os.makedirs(os.path.dirname(python_path))
        os.makedirs(mock_bin)
        os.makedirs(os.path.join(klipper_home, 'scripts'))
        ip_path = os.path.join(mock_bin, 'ip')
        with open(ip_path, 'w') as f:
            f.write('''#!/bin/sh
echo "2: can0: <NOARP,UP> mtu 16 qdisc pfifo_fast state UNKNOWN mode DEFAULT group default"
echo "3: vlan-1: <NOARP,UP> mtu 16 qdisc pfifo_fast state UNKNOWN mode DEFAULT group default"
echo "4: can1: <NOARP,UP> mtu 16 qdisc pfifo_fast state UNKNOWN mode DEFAULT group default"
''')
        os.chmod(ip_path, 0o755)
        with open(python_path, 'w') as f:
            f.write('''#!/bin/sh
case "$2" in
  can0) echo "Found canbus_uuid=aaa111aaa111" ;;
  vlan-1) echo "Found canbus_uuid=bbb222bbb222" ;;
  can1) echo "Found canbus_uuid=ccc333ccc333" ;;
esac
''')
        os.chmod(python_path, 0o755)

        syms = dict(profiles.get('boxturtle').syms)
        syms['CHOICE_MMU_CONNECTION_TYPE_SERIAL'] = False
        syms['CHOICE_MMU_CONNECTION_TYPE_CANBUS'] = True
        with cfg._env({'KLIPPER_HOME': klipper_home,
                       'PATH': mock_bin + os.pathsep + os.environ['PATH']}):
            kc = cfg._kconfig('multi-interface-canbus-discovery', syms)

        choice = kc.named_choices['CHOICE_MMU_CANBUS_CONNECTION']
        prompts = [node.prompt[0] for symbol in choice.syms
                   for node in symbol.nodes if node.prompt]
        self.assertIn('can0:aaa111aaa111', prompts)
        self.assertIn('vlan-1:bbb222bbb222', prompts)
        self.assertIn('can1:ccc333ccc333', prompts)

        kc.syms['CHOICE_MMU_CANBUS_UUID_VLAN_1_BBB222BBB222'].set_value(2)
        self.assertEqual(kc.syms['PARAM_MMU_CANBUS_UUID'].str_value,
                         'bbb222bbb222')
        self.assertEqual(kc.syms['PARAM_MMU_CANBUS_INTERFACE'].str_value,
                         'vlan-1')

    def test_canbus_discovery_uses_real_klipper_home_override(self):
        install_home = os.path.join(self.tmpdir.name, 'test-install', 'klipper')
        real_home = os.path.join(self.tmpdir.name, 'real', 'klipper')
        python_path = os.path.join(self.tmpdir.name, 'real', 'klippy-env',
                                   'bin', 'python')
        mock_bin = os.path.join(self.tmpdir.name, 'bin')
        os.makedirs(install_home)
        os.makedirs(os.path.dirname(python_path))
        os.makedirs(os.path.join(real_home, 'scripts'))
        os.makedirs(mock_bin)

        query_path = os.path.join(real_home, 'scripts', 'canbus_query.py')
        with open(query_path, 'w') as f:
            f.write('# mock canbus query\n')
        ip_path = os.path.join(mock_bin, 'ip')
        with open(ip_path, 'w') as f:
            f.write('#!/bin/sh\necho "2: can0: <NOARP,UP> mtu 16"\n')
        os.chmod(ip_path, 0o755)
        with open(python_path, 'w') as f:
            f.write('#!/bin/sh\n'
                    'echo "Found canbus_uuid=abc123abc123"\n')
        os.chmod(python_path, 0o755)

        syms = dict(profiles.get('boxturtle').syms)
        syms['CHOICE_MMU_CONNECTION_TYPE_SERIAL'] = False
        syms['CHOICE_MMU_CONNECTION_TYPE_CANBUS'] = True
        with cfg._env({'KLIPPER_HOME': install_home,
                       'REAL_KLIPPER_HOME': real_home,
                       'PATH': mock_bin + os.pathsep + os.environ['PATH']}):
            kc = cfg._kconfig('real-klipper-home-canbus-discovery', syms)

        choice = kc.named_choices['CHOICE_MMU_CANBUS_CONNECTION']
        prompts = [node.prompt[0] for symbol in choice.syms
                   for node in symbol.nodes if node.prompt]
        self.assertIn('can0:abc123abc123', prompts)

    def test_failed_canbus_queries_produce_no_discovered_choices(self):
        klipper_home = os.path.join(self.tmpdir.name, 'klipper')
        python_path = os.path.join(self.tmpdir.name, 'klippy-env', 'bin', 'python')
        mock_bin = os.path.join(self.tmpdir.name, 'bin')
        os.makedirs(os.path.dirname(python_path))
        os.makedirs(mock_bin)
        os.makedirs(os.path.join(klipper_home, 'scripts'))

        ip_path = os.path.join(mock_bin, 'ip')
        with open(ip_path, 'w') as f:
            f.write('#!/bin/sh\necho "2: vlan1: <NOARP,UP> mtu 16"\n')
        os.chmod(ip_path, 0o755)
        with open(python_path, 'w') as f:
            f.write('#!/bin/sh\necho "CAN query failed" >&2\nexit 1\n')
        os.chmod(python_path, 0o755)

        syms = dict(profiles.get('boxturtle').syms)
        syms['CHOICE_MMU_CONNECTION_TYPE_SERIAL'] = False
        syms['CHOICE_MMU_CONNECTION_TYPE_CANBUS'] = True
        with cfg._env({'KLIPPER_HOME': klipper_home,
                       'PATH': mock_bin + os.pathsep + os.environ['PATH']}):
            kc = cfg._kconfig('failed-canbus-query', syms)

        choice = kc.named_choices['CHOICE_MMU_CANBUS_CONNECTION']
        discovered = [node.prompt[0] for symbol in choice.syms
                      for node in symbol.nodes
                      if node.prompt and ':' in node.prompt[0]
                      and not node.prompt[0].startswith('Previous selection:')]
        self.assertEqual(discovered, [])
        self.assertEqual(choice.selection.name,
                         'CHOICE_MMU_CANBUS_UUID_OTHER')

    def test_all_real_connection_choices_expose_their_previous_values(self):
        values = {
            'PARAM_MMU_SERIAL_DEVICE': '/dev/previous-main',
            'PARAM_MMU_CANBUS_UUID': 'abc123def456',
            'PARAM_BUFFER_SERIAL_DEVICE': '/dev/previous-buffer',
            'PARAM_BUFFER_CANBUS_UUID': 'def456abc123',
            'PARAM_BUFFER_CANBUS_INTERFACE': 'can2',
        }
        for gate in range(5):
            values['PARAM_MMU_SERIAL_DEVICE_%d' % gate] = \
                '/dev/previous-gate-%d' % gate
            values['PARAM_MMU_CANBUS_UUID_%d' % gate] = \
                'abc123def4%02d' % gate
            values['PARAM_MMU_CANBUS_INTERFACE_%d' % gate] = \
                'can%d' % (gate % 3)
        with open(self.config_path, 'w') as f:
            for name, value in values.items():
                f.write('CONFIG_%s="%s" #~DEFAULT~#\n' % (name, value))

        env = {
            'KCONFIG_CONFIG': self.config_path,
            'UNIT_NAME': 'unit0',
            'MCU_NAME': 'unit0',
            'UNIT_INDEX': '0',
            'F_MULTI_UNIT': '',
            'F_MULTI_UNIT_ENTRY_POINT': '',
        }
        emu_syms = dict(profiles.get('emu').syms)
        emu_syms['CHOICE_MMU_CONNECTION_TYPE_SERIAL'] = True
        # Select the saved entries explicitly.  Board Kconfigs can prefer a currently
        # discovered MCU, and letting /dev/serial/by-id leak into this fixture makes the
        # result depend on whether the test happens to run on a live printer.
        for gate in range(5):
            emu_syms['CHOICE_MMU_SERIAL_DEVICE_PREVIOUS_%d' % gate] = True
        with cfg._env(env):
            kc = cfg._kconfig('previous-connection-selections', emu_syms)

        for gate in range(5):
            choice = kc.named_choices['CHOICE_MMU_SERIAL_CONNECTION_%d' % gate]
            self.assertEqual(choice.selection.name,
                             'CHOICE_MMU_SERIAL_DEVICE_PREVIOUS_%d' % gate)
            name = 'PARAM_MMU_SERIAL_DEVICE_%d' % gate
            self.assertEqual(kc.syms[name].str_value, values[name])
            canbus = kc.syms['CHOICE_MMU_CANBUS_UUID_PREVIOUS_%d' % gate]
            self.assertEqual(canbus.nodes[0].prompt[0],
                             'Previous selection: %s:%s' % (
                                 values['PARAM_MMU_CANBUS_INTERFACE_%d' % gate],
                                 values['PARAM_MMU_CANBUS_UUID_%d' % gate]))

        emu_canbus_syms = dict(profiles.get('emu').syms)
        emu_canbus_syms['CHOICE_MMU_CONNECTION_TYPE_SERIAL'] = False
        emu_canbus_syms['CHOICE_MMU_CONNECTION_TYPE_CANBUS'] = True
        with cfg._env(env):
            kc = cfg._kconfig('previous-canbus-gate-selections',
                              emu_canbus_syms)
        for gate in range(5):
            choice = kc.named_choices['CHOICE_MMU_CANBUS_CONNECTION_%d' % gate]
            self.assertEqual(choice.selection.name,
                             'CHOICE_MMU_CANBUS_UUID_PREVIOUS_%d' % gate)
            interface = 'PARAM_MMU_CANBUS_INTERFACE_%d' % gate
            self.assertEqual(kc.syms[interface].str_value, values[interface])

        vvd = profiles.get('ercf_vvd').units[1]
        buffer_env = {
            'KCONFIG_CONFIG': self.config_path,
            'UNIT_NAME': vvd.name,
            'MCU_NAME': vvd.mcu_name,
            'UNIT_INDEX': str(vvd.index),
            'F_MULTI_UNIT': 'y',
            'F_MULTI_UNIT_ENTRY_POINT': '',
        }
        buffer_syms = dict(vvd.syms)
        buffer_syms['CHOICE_BUFFER_CONNECTION_TYPE_SERIAL'] = True
        buffer_syms['CHOICE_BUFFER_SERIAL_DEVICE_PREVIOUS'] = True
        with cfg._env(buffer_env):
            kc = cfg._kconfig('previous-buffer-selection', buffer_syms)

        buffer_choice = kc.named_choices['CHOICE_BUFFER_SERIAL_CONNECTION']
        self.assertEqual(buffer_choice.selection.name,
                         'CHOICE_BUFFER_SERIAL_DEVICE_PREVIOUS')
        self.assertEqual(kc.syms['PARAM_BUFFER_SERIAL_DEVICE'].str_value,
                         values['PARAM_BUFFER_SERIAL_DEVICE'])
        buffer_canbus = kc.syms['CHOICE_BUFFER_CANBUS_UUID_PREVIOUS']
        self.assertEqual(buffer_canbus.nodes[0].prompt[0],
                         'Previous selection: %s:%s' % (
                             values['PARAM_BUFFER_CANBUS_INTERFACE'],
                             values['PARAM_BUFFER_CANBUS_UUID']))

        buffer_canbus_syms = dict(vvd.syms)
        buffer_canbus_syms['CHOICE_BUFFER_CONNECTION_TYPE_SERIAL'] = False
        buffer_canbus_syms['CHOICE_BUFFER_CONNECTION_TYPE_CANBUS'] = True
        with cfg._env(buffer_env):
            kc = cfg._kconfig('previous-buffer-canbus-selection',
                              buffer_canbus_syms)
        self.assertEqual(kc.syms['PARAM_BUFFER_CANBUS_INTERFACE'].str_value,
                         values['PARAM_BUFFER_CANBUS_INTERFACE'])

        base_env = dict(buffer_env)
        base_env.update({
            'UNIT_NAME': 'unit0',
            'MCU_NAME': 'unit0',
            'UNIT_INDEX': '0',
            'F_MULTI_UNIT': '',
        })
        base_syms = dict(profiles.get('boxturtle').syms)
        base_syms['CHOICE_MMU_CONNECTION_TYPE_CANBUS'] = True
        base_syms['CHOICE_MMU_CANBUS_UUID_PREVIOUS'] = True
        with cfg._env(base_env):
            kc = cfg._kconfig('previous-base-canbus-selection', base_syms)

        base_choice = kc.named_choices['CHOICE_MMU_CANBUS_CONNECTION']
        self.assertEqual(base_choice.selection.name,
                         'CHOICE_MMU_CANBUS_UUID_PREVIOUS')
        self.assertEqual(kc.syms['PARAM_MMU_CANBUS_UUID'].str_value,
                         values['PARAM_MMU_CANBUS_UUID'])
        self.assertEqual(kc.syms['PARAM_MMU_CANBUS_INTERFACE'].str_value,
                         'can0')
        self.assertEqual(base_choice.selection.nodes[0].prompt[0],
                         'Previous selection: can0:%s' %
                         values['PARAM_MMU_CANBUS_UUID'])
        base_serial = kc.syms['CHOICE_MMU_SERIAL_DEVICE_PREVIOUS']
        self.assertEqual(base_serial.nodes[0].prompt[0],
                         'Previous selection: %s' %
                         values['PARAM_MMU_SERIAL_DEVICE'])


class TestVividAlwaysGripped(unittest.TestCase):

    def test_vvd_renders_filament_always_gripped(self):
        rendered = cfg.render(profiles.get('ercf_vvd'))['config/base/mmu_hardware_unit1.cfg']
        self.assertRegex(rendered, r'(?m)^filament_always_gripped\s*: 1\s')


# ---------------------------------------------------------------------------
# LED chain-name resolution - a render-level guard, because it must also cover
# machine types the harness does not boot.
#
# QuattroBox v1.0/v1.1 have no default board, so they die on empty pins at boot long
# before the LED load - the render path is the only place their generated config can be
# checked. v2 defaults to the Chameleon X5 and boots as the quattrobox_v2 profile; it is
# kept here so all three versions get the same render check. These are inline fixtures
# rather than PROFILES-registry entries for that reason (see the note above TWO_UNIT).
# ---------------------------------------------------------------------------


def _quattro_box(version):
    """A QuattroBox profile for one version (version in {'1_0', '1_1', '2_0'})."""
    return profiles.Profile('quattro_box_%s' % version, syms={
        'MMU_FAMILY_QUATTRO_BOX': True,
        'MMU_TYPE_QUATTRO_BOX_%s' % version: True,
    })


def _vivid():
    # VVD otherwise only appears as the second unit of ercf_vvd; a single-unit render
    # fixture is the cleanest way to assert its chain names directly.
    return profiles.Profile('vivid', syms={
        'MMU_TYPE_VVD_1_0': True, 'BOARD_TYPE_VVD_1_0': True,
    })


class TestLedChainReferencesResolve(unittest.TestCase):
    """
    Every neopixel chain a [mmu_leds <unit>] segment references must be declared by a
    [neopixel ...] section (or be the user's cabinet chain, present in the printer stub).
    mmu_leds.py:42 loads each chain with printer.load_object() and raises "MMU LED chain
    ... cannot be loaded" for a name with no section - a config that renders fine but dies
    at klippy:ready, which only a boot would otherwise catch.

    The regression this guards: QuattroBox's LED defaults referenced neopixel:$(UNIT_NAME)
    _leds while mmu_hardware.cfg emits [neopixel _[[UNIT_NAME]]_leds] (leading underscore),
    so a stock QuattroBox loaded a phantom 1-LED chain and never started. ViViD is the
    deliberate contrast: it sets CUSTOM_LED_SETUP and declares its own underscore-less
    [neopixel <unit>_leds_1/2] on its custom board, so its underscore-less references are
    CORRECT and must keep resolving - the tests below pin that down so a well-intentioned
    "match the _<unit> convention" edit cannot silently break it.
    """

    SEGMENTS = ('exit_leds', 'entry_leds', 'status_leds', 'logo_leds')

    def _assembled(self, profile):
        return cfg.assemble(cfg.render(profile), printer_stub=bootstrap.PRINTER_STUB)

    def _unresolved(self, profile):
        """(section, segment, chain) for every referenced chain with no [neopixel] section."""
        parser = self._assembled(profile)
        declared = {s.split(' ', 1)[1] for s in parser.sections()
                    if s.startswith('neopixel ')}
        bad = []
        for sec in parser.sections():
            if not sec.startswith('mmu_leds '):
                continue
            items = dict(parser.items(sec))
            for seg in self.SEGMENTS:
                for part in items.get(seg, '').split(';'):
                    part = part.strip()
                    if part.startswith('neopixel:'):
                        chain = part.split()[0][len('neopixel:'):]
                        if chain not in declared:
                            bad.append('%s.%s -> %s' % (sec, seg, chain))
        return bad

    def test_quattro_box_segments_reference_the_generated_chain(self):
        """
        Fail-before/pass-after for the QuattroBox fix. The template emits
        [neopixel _unit0_leds] and QuattroBox is neither per-gate nor custom, so every
        segment must reference exactly that name - not the underscore-less unit0_leds the
        pre-fix defaults used.
        """
        for version in ('1_0', '1_1', '2_0'):
            profile = _quattro_box(version)
            parser = self._assembled(profile)
            self.assertIn('neopixel _unit0_leds', parser.sections(),
                          'quattro_box_%s must get the generated chain' % version)
            items_by_sec = {s: dict(parser.items(s))
                            for s in parser.sections() if s.startswith('mmu_leds ')}
            for sec, items in items_by_sec.items():
                for seg in self.SEGMENTS:
                    for part in items.get(seg, '').split(';'):
                        part = part.strip()
                        if not part:
                            continue
                        self.assertTrue(
                            part.startswith('neopixel:_unit0_leds'),
                            '%s %s = %r (expected neopixel:_unit0_leds ...)' % (version, seg, part))

    def test_every_led_chain_reference_resolves(self):
        """
        The invariant across every machine type that references a neopixel chain: the
        QuattroBox fix, ViViD's underscore-less-but-declared chains, the standard _<unit>
        machines, and the multi-unit ercf_vvd (whose unit0 also references the printer's
        cabinet_leds) must all have every referenced chain declared.
        """
        profiles_to_check = (
            ('quattro_box_1_0', _quattro_box('1_0')),
            ('quattro_box_1_1', _quattro_box('1_1')),
            ('quattro_box_2_0', _quattro_box('2_0')),
            ('vivid', _vivid()),
            ('boxturtle', profiles.get('boxturtle')),
            ('emu', profiles.get('emu')),
            ('ercf_vvd', profiles.get('ercf_vvd')),
        )
        for name, profile in profiles_to_check:
            with self.subTest(profile=name):
                self.assertEqual(
                    self._unresolved(profile), [],
                    '%s references a neopixel chain with no [neopixel] section: %s'
                    % (name, self._unresolved(profile)))

    def test_check_actually_catches_a_mismatch(self):
        """
        Guard against the resolver going vacuous: force the pre-fix underscore-less value
        back in on QuattroBox and _unresolved must flag all three segments. Without this,
        a silent bug in _unresolved would let test_every_led_chain_reference_resolves pass
        for the wrong reason.
        """
        profile = profiles.Profile('quattro_box_prefix', syms={
            'MMU_FAMILY_QUATTRO_BOX': True, 'MMU_TYPE_QUATTRO_BOX_1_0': True,
            'PARAM_EXIT_LEDS': 'neopixel:unit0_leds (1-4)',
            'PARAM_STATUS_LEDS': 'neopixel:unit0_leds (5-14)',
            'PARAM_LOGO_LEDS': 'neopixel:unit0_leds (15-32)',
        })
        self.assertEqual(len(self._unresolved(profile)), 3)


class TestPerGateEffectsDefinedOnGates(unittest.TestCase):
    """
    mmu_led_manager.py paints these effects per gate (as '<effect>_<segment>_<gate>'), and
    mmu_led_effect.py only creates the per-gate instances when define_on is empty or lists
    'gates'. An effect assigned to one of these actions but defined only on whole segments
    renders fine and then fails to light anything - EMU's effect_checking used
    mmu_breathing_white_fast, which was defined on 'exit, status' only.
    """

    PER_GATE_ACTIONS = (
        'checking', 'preloading', 'gate_selected',
        'gate_available', 'gate_available_sel',
        'gate_unknown', 'gate_unknown_sel',
        'gate_empty', 'gate_empty_sel',
        'pending_spoolid', 'pending_spoolid_expiring',
    )

    def _not_on_gates(self, profile):
        parser = cfg.assemble(cfg.render(profile))
        bad = []
        for sec in parser.sections():
            if not sec.startswith('mmu_leds '):
                continue
            items = dict(parser.items(sec))
            for action in self.PER_GATE_ACTIONS:
                effect = items.get('effect_' + action, '').split(',')[0].strip()
                effect_sec = 'mmu_led_effect ' + effect
                if not effect or not parser.has_section(effect_sec):
                    continue
                define_on = parser.get(effect_sec, 'define_on', fallback='')
                segments = [s.strip() for s in define_on.split(',') if s.strip()]
                if segments and 'gates' not in segments:
                    bad.append('%s.effect_%s -> %s (define_on: %s)'
                               % (sec, action, effect, define_on))
        return bad

    def test_every_per_gate_effect_is_defined_on_gates(self):
        for profile in profiles.CONSOLE_PROFILES:
            with self.subTest(profile=profile.name):
                self.assertEqual(self._not_on_gates(profile), [])


class TestEmuMcus(unittest.TestCase):
    """EMU's MCU topology: one per gate by default, or one board for the unit."""

    def test_every_gate_mcu_has_a_connection(self):
        hw = cfg.render(profiles.get('emu'))[HARDWARE]
        mcus = re.findall(r'^\[mcu (\S+)\]\n(?:serial|canbus_uuid) *: *(\S*)', hw, re.M)
        self.assertEqual([name for name, _ in mcus], ['unit0_gate%d' % i for i in range(5)])
        self.assertTrue(all(value for _, value in mcus), mcus)

    def test_one_gate_on_serial_while_the_rest_follow_the_unit(self):
        syms = dict(profiles.get('emu').syms, CHOICE_MMU_CONNECTION_TYPE_CANBUS=True,
                    CHOICE_MMU_CONNECTION_TYPE_SERIAL_3=True)
        hw = cfg.render(profiles.get('emu').derive('emu_gate3_serial', syms=syms))[HARDWARE]
        mcus = re.findall(r'^\[mcu unit0_gate(\d)\]\n(serial|canbus_uuid) *:', hw, re.M)
        self.assertEqual(mcus, [('0', 'canbus_uuid'), ('1', 'canbus_uuid'), ('2', 'canbus_uuid'),
                                ('3', 'serial'), ('4', 'canbus_uuid')])

    def test_one_mcu_and_cpu_sensor_with_per_gate_off(self):
        syms = dict(profiles.get('emu').syms, MMU_HAS_PER_GATE_MCU=False)
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kc = cfg._kconfig('emu-one-mcu', syms)
        self.assertEqual(kc.syms['MMU_HAS_PER_GATE_MCU'].visibility, 2)
        self.assertEqual(kc.syms['BOARD_TYPE_MMB_2_0'].visibility, 2)

        hw = cfg.render(profiles.get('emu').derive('emu_one_mcu', syms=syms))[HARDWARE]
        self.assertEqual([s for s in cfg.sections(hw) if s.startswith('mcu ')], ['mcu unit0'])
        self.assertEqual(re.findall(r'^sensor_mcu *: *(\S+)', hw, re.M), ['unit0'])


if __name__ == '__main__':
    unittest.main()
