# A unit sharing an encoder it doesn't define: another unit's, or one in the user's own
# config, named by PARAM_ENCODER_NAME. Analog capabilities follow the named owner.
# Value files are written and refreshed the way install.sh's unit passes
# do (see test_shared_buffer.py for the helper).
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import tempfile
import unittest

from test.hh import cfg, profiles
from test.installer.test_shared_buffer import _Install, _menu_prompts

ENCODER_OWNER = profiles.get('encoder').syms                   # BoxTurtle + encoder
TRADRACK_OWNER = dict(profiles.get('tradrack').syms, MMU_HAS_ENCODER=True)
NO_ENCODER = profiles.get('boxturtle').syms


def _sharing(syms, name=None):
    shared = dict(syms, MMU_HAS_ENCODER=True, MMU_SHARED_ENCODER=True)
    if name is not None:
        shared['PARAM_ENCODER_NAME'] = name
    return shared


def _single(syms):
    with cfg._env(cfg._SINGLE_UNIT_ENV):
        return cfg._kconfig('shared_encoder', syms)


class TestSharedEncoderMenu(unittest.TestCase):

    def test_the_shared_question_comes_first_then_the_name(self):
        self.assertEqual(_menu_prompts(_single(ENCODER_OWNER), 'Encoder config')[:3],
                         ['Use shared encoder?', 'Per-gate encoders?', 'Encoder name'])
        self.assertEqual(_menu_prompts(_single(_sharing(ENCODER_OWNER)), 'Encoder config')[:2],
                         ['Use shared encoder?', 'Shared encoder object name'])

    def test_an_owners_name_defaults_to_its_unit_and_a_sharers_to_blank(self):
        self.assertEqual(_single(ENCODER_OWNER).syms['PARAM_ENCODER_NAME'].str_value, 'unit0')
        kc = _single(_sharing(ENCODER_OWNER))
        self.assertEqual(kc.syms['PARAM_ENCODER_NAME'].str_value, '')
        self.assertTrue(kc.is_enabled('W30'))

    def test_a_sharer_hides_the_encoders_own_settings(self):
        kc = _single(_sharing(ENCODER_OWNER, 'xyz'))
        prompts = _menu_prompts(kc, 'Encoder config')
        self.assertNotIn('Type', prompts)
        self.assertIn('Gate endstop to encoder distance', prompts)
        self.assertFalse(kc.is_enabled('W30'))

    def test_the_name_validator_takes_an_object_name_or_blank(self):
        validator = _single(ENCODER_OWNER).syms['PARAM_ENCODER_NAME'].validator
        for good in ('xyz', 'box_enc', 'a-1', ''):
            self.assertTrue(validator.fullmatch(good), good)
        for bad in ('XYZ', '1abc', 'a b', 'a:b'):
            self.assertFalse(validator.fullmatch(bad), bad)


class TestSharedEncoderRender(unittest.TestCase):

    def test_a_single_unit_can_share_an_encoder_of_its_own_config(self):
        parser = cfg.assemble(cfg.render(profiles.ENCODER.derive(
            'encoder_private_share', syms=_sharing({}, 'xyz'))))
        self.assertEqual(dict(parser.items('mmu_unit unit0'))['encoder'], 'xyz')
        self.assertFalse([s for s in parser.sections() if s.startswith('mmu_encoder')])

    def test_an_owners_section_is_named_from_its_encoder_name(self):
        parser = cfg.assemble(cfg.render(profiles.ENCODER.derive(
            'encoder_named', syms=dict(PARAM_ENCODER_NAME='box_enc'))))
        self.assertEqual(dict(parser.items('mmu_unit unit0'))['encoder'], 'box_enc')
        self.assertTrue(parser.has_section('mmu_encoder box_enc'))
        self.assertFalse(parser.has_section('mmu_encoder unit0'))

    def test_a_sharer_names_an_owners_custom_name(self):
        profile = profiles.Profile('encoder_custom_owner', units=[
            profiles.UnitProfile('unit0', index=0, syms=dict(
                ENCODER_OWNER, PARAM_ENCODER_NAME='box_enc')),
            profiles.UnitProfile('unit1', index=1, syms=_sharing(NO_ENCODER, 'box_enc')),
        ])
        parser = cfg.assemble(cfg.render(profile))
        self.assertEqual(dict(parser.items('mmu_unit unit1'))['encoder'], 'box_enc')
        self.assertEqual([s for s in parser.sections() if s.startswith('mmu_encoder')],
                         ['mmu_encoder box_enc'])


class TestSharedEncoderSaved(unittest.TestCase):

    def test_shared_analog_defaults_follow_the_owner_and_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = _Install(tmp, ('unit0', 'unit1'))
            install.save('unit0', dict(profiles.ENCODER_ANALOG.syms,
                                      PARAM_ENCODER_NAME='hall'))
            kc = install.save('unit1', _sharing(TRADRACK_OWNER, 'hall'))
            self.assertEqual(kc.syms['PARAM_ENCODER_MOVE_VALIDATION'].str_value, '0')
            self.assertNotEqual(kc.syms['PARAM_EXTRUDER_HOMING_ENDSTOP'].str_value, 'encoder')
            self.assertEqual(kc.syms['MMU_HAS_ANALOG_ENCODER'].visibility, 0)
            self.assertFalse(install.stale('unit1'))
            install.save('unit0', dict(ENCODER_OWNER, PARAM_ENCODER_NAME='hall'))
            self.assertTrue(install.stale('unit1'))
            kc = install.refresh('unit1')
            self.assertEqual(kc.syms['PARAM_ENCODER_MOVE_VALIDATION'].str_value, '1')
            self.assertEqual(kc.syms['PARAM_EXTRUDER_HOMING_ENDSTOP'].str_value, 'encoder')
            self.assertFalse(install.stale('unit1'))

    def test_external_analog_capability_survives_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = _Install(tmp, ('unit0',))
            install.save('unit0', dict(_sharing(TRADRACK_OWNER, 'external'),
                                      MMU_HAS_ANALOG_ENCODER=True))
            kc = install.refresh('unit0')
            self.assertEqual(kc.syms['PARAM_ENCODER_MOVE_VALIDATION'].str_value, '0')
            self.assertNotEqual(kc.syms['PARAM_EXTRUDER_HOMING_ENDSTOP'].str_value, 'encoder')

    def test_an_analog_owner_saved_after_its_sharer_is_picked_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = _Install(tmp, ('unit0', 'unit1'))
            install.save('unit0', _sharing(TRADRACK_OWNER, 'unit1'))
            install.save('unit1', profiles.ENCODER_ANALOG.syms)
            self.assertTrue(install.stale('unit0'))
            kc = install.refresh('unit0')
            self.assertEqual(kc.syms['PARAM_ENCODER_MOVE_VALIDATION'].str_value, '0')
            self.assertNotEqual(kc.syms['PARAM_EXTRUDER_HOMING_ENDSTOP'].str_value, 'encoder')
            self.assertFalse(install.stale('unit0'))

    def test_shared_analog_render_and_explicit_opt_ins(self):
        for opt_in in (False, True):
            with self.subTest(opt_in=opt_in):
                sharer = _sharing(TRADRACK_OWNER, 'hall')
                if opt_in:
                    sharer.update(PARAM_ENCODER_MOVE_VALIDATION=1,
                                  CHOICE_GATE_HOMING_ENDSTOP_ENCODER=True,
                                  CHOICE_EXTRUDER_HOMING_ENDSTOP_ENCODER=True)
                profile = profiles.Profile('shared_analog_%s' % opt_in, units=[
                    profiles.UnitProfile('unit0', index=0, syms=dict(
                        profiles.ENCODER_ANALOG.syms, PARAM_ENCODER_NAME='hall')),
                    profiles.UnitProfile('unit1', index=1, syms=sharer),
                ])
                parser = cfg.assemble(cfg.render(profile))
                params = dict(parser.items('mmu_unit_parameters unit1'))
                self.assertEqual(params['encoder_move_validation'], '1' if opt_in else '0')
                for name in ('gate_homing_endstop', 'extruder_homing_endstop'):
                    self.assertEqual(params[name] == 'encoder', opt_in, name)

    def test_a_sharers_name_saved_as_a_default_survives_a_refresh(self):
        """A pick list saved the owner's name as a #~DEFAULT~# value."""
        with tempfile.TemporaryDirectory() as tmp:
            install = _Install(tmp, ('unit0', 'unit1'))
            install.save('unit0', ENCODER_OWNER)
            with open(install.path('unit1'), 'w') as f:
                f.write('CONFIG_MMU_TYPE_TRADRACK_1_0=y\n'
                        'CONFIG_MMU_HAS_ENCODER=y\n'
                        'CONFIG_MMU_SHARED_ENCODER=y\n'
                        'CONFIG_PARAM_ENCODER_NAME="unit0" #~DEFAULT~#\n')
            kc = install.refresh('unit1')
            self.assertEqual(kc.syms['PARAM_ENCODER_NAME'].str_value, 'unit0')
            self.assertFalse(kc.is_enabled('W30'))

    def test_an_older_placeholder_name_is_blanked_and_warned(self):
        """Older installs started a sharer's name from '-specify name-'."""
        with tempfile.TemporaryDirectory() as tmp:
            install = _Install(tmp, ('unit0', 'unit1'))
            with open(install.path('unit1'), 'w') as f:
                f.write('CONFIG_MMU_TYPE_TRADRACK_1_0=y\n'
                        'CONFIG_MMU_HAS_ENCODER=y\n'
                        'CONFIG_MMU_SHARED_ENCODER=y\n'
                        'CONFIG_PARAM_ENCODER_NAME="-specify name-" #~DEFAULT~#\n')
            kc = install.refresh('unit1')
            self.assertEqual(kc.syms['PARAM_ENCODER_NAME'].str_value, '')
            self.assertTrue(kc.is_enabled('W30'))

    def test_turning_sharing_on_starts_from_a_blank_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = _Install(tmp, ('unit0', 'unit1'))
            install.save('unit1', ENCODER_OWNER)
            with cfg._env(install.env('unit1')):
                kc = cfg._new_kconfig('toggle')
                kc.warn = False
                kc.load_config(install.path('unit1'), filter_defaults=True)
                kc.syms['MMU_SHARED_ENCODER'].set_value(2)
            self.assertEqual(kc.syms['PARAM_ENCODER_NAME'].str_value, '')

    def test_an_older_sharers_typed_name_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = _Install(tmp, ('unit0', 'unit1'))
            with open(install.path('unit1'), 'w') as f:
                f.write('CONFIG_MMU_TYPE_TRADRACK_1_0=y\n'
                        'CONFIG_MMU_HAS_ENCODER=y\n'
                        'CONFIG_MMU_SHARED_ENCODER=y\n'
                        'CONFIG_PARAM_ENCODER_NAME="unit0"\n')
            self.assertEqual(install.refresh('unit1').syms['PARAM_ENCODER_NAME'].str_value,
                             'unit0')

    def test_a_digital_encoder_keeps_existing_shared_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = _Install(tmp, ('unit0', 'unit1'))
            install.save('unit0', _sharing(NO_ENCODER, 'unit1'))
            install.save('unit1', ENCODER_OWNER)
            self.assertFalse(install.stale('unit0'))


class TestUnknownEncoderHint(unittest.TestCase):
    """A shared name no other unit owns gets a dim hint that it is the user's own section."""

    def hint(self, kc):
        from test.installer.test_shared_buffer import _menu_comments
        return [c for c in _menu_comments(kc, 'Encoder config') if c.startswith('No other unit')]

    def test_only_an_unknown_name_is_hinted(self):
        import kconfiglib
        with tempfile.TemporaryDirectory() as tmp:
            install = _Install(tmp, ('unit0', 'unit1'))
            install.save('unit0', dict(ENCODER_OWNER, PARAM_ENCODER_NAME='box_enc'))
            kc = install.parse('unit1', _sharing(TRADRACK_OWNER, 'xyz'))
            found = self.hint(kc)
            self.assertEqual(len(found), 1)
            node = next(n for n in kc.node_iter()
                        if n.item == kconfiglib.COMMENT and n.prompt[0] == found[0])
            self.assertTrue(getattr(node, 'dim', False))
            self.assertEqual(kc.syms['SHARED_ENCODER_FOUND'].str_value, 'n')
            kc = install.parse('unit1', _sharing(TRADRACK_OWNER, 'box_enc'))
            self.assertEqual(kc.syms['SHARED_ENCODER_FOUND'].str_value, 'y')
            for syms in (_sharing(TRADRACK_OWNER, 'box_enc'),       # another unit's
                         _sharing(TRADRACK_OWNER, ''),              # W30 says it instead
                         TRADRACK_OWNER):                           # its own
                with self.subTest(syms=syms.get('PARAM_ENCODER_NAME')):
                    self.assertEqual(self.hint(install.parse('unit1', syms)), [])


class TestOwnerNameWarning(unittest.TestCase):

    def test_two_owners_of_one_name_are_warned(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = _Install(tmp, ('unit0', 'unit1'))
            install.save('unit0', dict(ENCODER_OWNER, PARAM_ENCODER_NAME='box_enc'))
            self.assertTrue(install.parse('unit1', dict(
                TRADRACK_OWNER, PARAM_ENCODER_NAME='box_enc')).is_enabled('W34'))
            self.assertFalse(install.parse('unit1', TRADRACK_OWNER).is_enabled('W34'))
            # A sharer naming it is the point
            self.assertFalse(install.parse('unit1', _sharing(
                TRADRACK_OWNER, 'box_enc')).is_enabled('W34'))

    def test_a_blank_owner_name_is_warned(self):
        self.assertTrue(_single(dict(ENCODER_OWNER, PARAM_ENCODER_NAME='')).is_enabled('W34'))
        self.assertFalse(_single(ENCODER_OWNER).is_enabled('W34'))


if __name__ == "__main__":
    unittest.main()
