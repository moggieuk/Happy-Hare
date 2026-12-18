# Per-gate encoder Kconfig / template installer tests.
#
# With "Per-gate encoders?" the `encoder` list on [mmu_unit] names one [mmu_encoder NAME]
# section per gate, and mmu_unit.py rejects a name it cannot find a section for, so the list
# and the sections have to agree. Kconfig owns both, so a refresh must leave them as rendered.
#
# Single file run:
#   make test UT='test_encoder_per_gate.py' JOBS=1

import sys
import unittest
from unittest import mock

from installer.parser import ConfigBuilder
from test.hh import cfg, profiles
from test.installer.test_build import _HardwareRefresh
from test.installer.test_shared_components import Scratch

sys.path.insert(0, cfg.KCONFIGLIB)
import shared_components as sc  # noqa: E402

PER_GATE = {
    "MMU_HAS_ENCODER": True,
    "MMU_HAS_PER_GATE_ENCODERS": True,
    "PIN_ENCODER_0": "unit0:PB0",
    "PIN_ENCODER_1": "unit0:PB1",
    "PIN_ENCODER_2": "unit0:PB2",
    "PIN_ENCODER_3": "unit0:PB3",
}
NAMES = ["unit0_encoder%d" % gate for gate in range(4)]


def assembled(label, syms):
    return cfg.assemble(cfg.render(profiles.get("boxturtle_test").derive(label, syms=syms)))


def encoder_names(parser):
    return [name.strip() for name in parser["mmu_unit unit0"]["encoder"].split(",")]


def encoder_sections(parser):
    return sorted(s[len("mmu_encoder "):] for s in parser.sections()
                  if s.startswith("mmu_encoder "))


class TestRender(unittest.TestCase):

    def test_every_gate_is_named_and_has_its_own_section_and_pin(self):
        parser = assembled("encoder_per_gate", PER_GATE)
        self.assertEqual(encoder_names(parser), NAMES)
        self.assertEqual(encoder_sections(parser), NAMES)
        self.assertEqual([parser["mmu_encoder %s" % name]["encoder_pin"] for name in NAMES],
                         ["unit0:PB%d" % gate for gate in range(4)])

    def test_gates_given_the_same_name_render_one_section(self):
        parser = assembled("encoder_per_gate_shared_wheel",
                           dict(PER_GATE, PARAM_ENCODER_1=NAMES[0]))
        self.assertEqual(encoder_names(parser), [NAMES[0], NAMES[0], NAMES[2], NAMES[3]])
        self.assertEqual(encoder_sections(parser), [NAMES[0], NAMES[2], NAMES[3]])

    def test_a_gate_that_shares_an_encoder_needs_no_pin(self):
        with cfg._env(cfg._SINGLE_UNIT_ENV):
            kconfig = cfg._kconfig("encoder_per_gate_shared_pin", dict(
                PER_GATE, MMU_TYPE_BOX_TURTLE_1_0=True, PARAM_ENCODER_1=NAMES[0], PIN_ENCODER_1=""))
        self.assertFalse(kconfig.is_enabled("W8"))
        self.assertTrue(kconfig.is_enabled("ENCODER_GATE_SHARES_1"))
        self.assertFalse(kconfig.is_enabled("ENCODER_GATE_SHARES_2"))

    def test_an_analog_gate_renders_its_analog_pin_and_thresholds(self):
        parser = assembled("encoder_per_gate_analog", dict(
            PER_GATE, CHOICE_ENCODER_TYPE_ANALOG_3=True, PIN_ENCODER_ANALOG_3="unit0:PC3"))
        analog = parser["mmu_encoder %s" % NAMES[3]]
        self.assertEqual(analog["analog_pin"], "unit0:PC3")
        self.assertIn("analog_high", analog)
        self.assertNotIn("encoder_pin", analog)
        self.assertNotIn("analog_pin", parser["mmu_encoder %s" % NAMES[2]])


class TestClearance(unittest.TestCase):

    def parameters(self, label, syms):
        return cfg.render(profiles.get("boxturtle_test").derive(label, syms=syms))[
            "config/base/mmu_parameters.cfg"]

    def test_the_clearance_is_rendered_only_with_per_gate_encoders(self):
        per_gate = self.parameters("encoder_clearance", dict(PER_GATE, PARAM_GATE_POST_ENCODER_CLEARANCE=250))
        self.assertRegex(per_gate, r"(?m)^gate_post_encoder_clearance\s*: 250\b")
        single = self.parameters("encoder_no_clearance",
                                 {"MMU_HAS_ENCODER": True, "PIN_ENCODER": "unit0:PA6"})
        self.assertNotIn("gate_post_encoder_clearance", single)


class TestBeforeASharedExit(unittest.TestCase):

    def test_a_distance_past_a_shared_exit_is_warned(self):
        syms = profiles.get("qidi_plus4_encoder_per_gate").syms
        with cfg._env(dict(cfg._SINGLE_UNIT_ENV)):
            default = cfg._kconfig("encoder_before_exit", syms)
            past = cfg._kconfig("encoder_past_exit", dict(syms, PARAM_GATE_ENDSTOP_TO_ENCODER=10))
        self.assertEqual(float(default.syms["PARAM_GATE_ENDSTOP_TO_ENCODER"].str_value), -50)
        self.assertFalse(default.is_enabled("W36"))
        self.assertTrue(past.is_enabled("W36"))
        self.assertTrue(past.is_enabled("SHOW_PER_UNIT_WARNINGS"))


class TestRefresh(_HardwareRefresh):

    def test_a_refresh_keeps_the_list_and_every_section(self):
        installed = self.build("boxturtle", PER_GATE, "replace", [])
        for mode in ("refresh", "merge"):
            with self.subTest(mode=mode):
                built = ConfigBuilder(self.build("boxturtle", PER_GATE, mode, [installed]))
                self.assertEqual(built.get(self.UNIT, "encoder"), ", ".join(NAMES))
                for name in NAMES:
                    self.assertIn("mmu_encoder %s" % name, built.sections())
                self.assertNotIn("mmu_encoder unit0", built.sections())


class TestSharing(Scratch):

    def test_a_per_gate_unit_is_not_an_encoder_another_unit_can_share(self):
        owner = "CONFIG_MMU_HAS_ENCODER=y\n"
        self.install(["unit0", "unit1", "unit2"],
                     unit0=owner, unit1=owner + "CONFIG_MMU_HAS_PER_GATE_ENCODERS=y\n")
        with self.env("unit2"):
            self.assertEqual([o.unit for o in sc.owners("encoder")], ["unit0"])
