# Tests for the interactive console (test/console.py) and install-directory profiles.
#
# A dev tool with no test rots, which is what --script is for: it runs the same code path
# as the prompt, so the loop, the renderer, the meta-commands and the header are all
# exercised without a TTY.
#
# The install-directory tests deliberately SYNTHESIZE an install-shaped tree from the
# harness's own render rather than running ./install.sh. Running the installer needs
# menuconfig (a curses TUI), and a headless `olddefconfig` config does not produce a
# bootable machine - it leaves the gate-0 gear pins empty. Synthesizing keeps the test
# deterministic and offline while still exercising the real loader.
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import contextlib
import gc
import io
import json
import logging
import os
import shutil
import socket
import sys
import tempfile
import time
import unittest
import weakref
from types import SimpleNamespace
from unittest import mock

from test.hh import cfg as cfg_mod
from test.hh import profiles, session
from test import console as console_mod

logging.getLogger().setLevel(logging.CRITICAL)


NEUTRAL_SGR = {'0', '', '39', '22', '49'}


def check_no_line_leaks(case, rendered):
    """
    No line may end with a colour or bold still open - see the pink-terminal bug.

    Module level rather than a TestRenderer method because it is the strongest assertion
    available about wrap_ansi() too: a wrapped row is a line like any other.
    """
    for line in rendered.split('\n'):
        codes = __import__('re').findall(r'\x1b\[([0-9;]*)m', line)
        if codes:
            case.assertIn(codes[-1], NEUTRAL_SGR,
                          'line ends with attribute %r still open: %r' % (codes[-1], line))


def visible(text):
    """`text` with every escape sequence removed - what the terminal actually shows."""
    return console_mod._CSI.sub('', text)


class FakeTty(io.StringIO):
    """A StringIO that claims to be a terminal, for the tty-gated paths."""

    def isatty(self):
        return True

    def fileno(self):
        return 1


@contextlib.contextmanager
def no_tty():
    """
    The mirror image of FakeTty: force both streams to look like pipes.

    Console derives its interactive defaults from sys.stdout.isatty() (test/console.py:478)
    and _arm_tick re-checks stdout AND stdin at call time, so a test that pins the
    NON-interactive behavior has to say so rather than inherit it. Without this the
    affected tests pass under `make test | cat` - and under CI, and under an agent's piped
    shell - then fail for anyone running the same suite straight from a terminal, which is
    the one way it is most often run by hand.
    """
    with mock.patch.object(sys, 'stdout', io.StringIO()), \
            mock.patch.object(sys, 'stdin', io.StringIO()):
        yield


def make_install_tree(root, printer_cfg=True, macros=True, mmu_vars=True):
    """An install-shaped directory, laid out exactly as ./install.sh -z -t leaves one."""
    rendered = cfg_mod.render(profiles.get('boxturtle'))
    base = os.path.join(root, 'mmu', 'base')
    os.makedirs(base)
    for tmpl, text in rendered.items():
        with open(os.path.join(base, os.path.basename(tmpl)), 'w', encoding='utf-8') as f:
            f.write(text)
    if macros:
        mdir = os.path.join(root, 'mmu', 'macros')
        os.makedirs(mdir)
        for name, text in cfg_mod.macro_files().items():
            with open(os.path.join(mdir, os.path.basename(name)), 'w',
                      encoding='utf-8') as f:
                f.write(text)
    if mmu_vars:
        # The installer ships this, but printer.cfg does not include it - it is reached
        # via [save_variables]. The loader must skip it.
        with open(os.path.join(root, 'mmu', 'mmu_vars.cfg'), 'w', encoding='utf-8') as f:
            f.write('[save_variables]\nfilename: /nonexistent/mmu_vars.cfg\n')
    if printer_cfg:
        with open(os.path.join(root, 'printer.cfg'), 'w', encoding='utf-8') as f:
            f.write('[include mmu/base/*.cfg]\n')
            if macros:
                f.write('[include mmu/macros/*.cfg]\n')
    return root


def make_multi_unit_tree(root, units=('unit0', 'unit1')):
    """
    A genuine multi-unit install tree, laid out as a real multi-unit install leaves one:
    one mmu_hardware_<unit>.cfg and one mmu_parameters_<unit>.cfg per unit (Makefile
    hh_unit_config_files), with mmu.cfg and mmu_macro_vars.cfg shared.

    Rendered through cfg.render()'s MULTI-UNIT path, which produces exactly those filenames
    and needs no post-processing - so the tree really is what the installer would write.

    This used to fake it by deriving boxturtle per unit with
    extra_params={'UNIT_NAME': unit, 'MCU_NAME': unit} and patching mmu.cfg's `units:` line
    with a regex. That produced sections named 'unit1' whose PINS still said 'unit0:', because
    extra_params are jinja params applied long after kconfiglib expanded $(MCU_NAME) at parse
    time. It did not matter for what these tests assert, but it was a misleading fixture to
    leave lying around now that a real path exists.
    """
    base = os.path.join(root, 'mmu', 'base')
    os.makedirs(base)
    os.makedirs(os.path.join(root, 'mmu', 'macros'))

    rendered = cfg_mod.render(profiles.clone_across_units(
        'boxturtle_x%d' % len(units), profiles.get('boxturtle'), units))
    for name, text in rendered.items():
        with open(os.path.join(base, os.path.basename(name)), 'w', encoding='utf-8') as fh:
            fh.write(text)

    for name, text in cfg_mod.macro_files().items():
        with open(os.path.join(root, 'mmu', 'macros', os.path.basename(name)), 'w',
                  encoding='utf-8') as fh:
            fh.write(text)
    with open(os.path.join(root, 'printer.cfg'), 'w', encoding='utf-8') as fh:
        fh.write('[include mmu/base/*.cfg]\n[include mmu/macros/*.cfg]\n')
    return root


class TestMultiUnit(unittest.TestCase):
    """
    Two units, 8 gates. The harness copes with this; the console used to assume one unit in
    two places (LED effect_state[0], and stripping the unit: prefix off sensor names).
    """

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix='hh-multiunit-')
        make_multi_unit_tree(cls.root)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def test_the_harness_boots_two_units_cleanly(self):
        hh = session(self.root)
        self.addCleanup(hh.close)
        hh.boot()
        machine = hh.mmu.mmu_machine
        self.assertEqual([u.name for u in machine.units], ['unit0', 'unit1'])
        self.assertEqual([u.num_gates for u in machine.units], [4, 4])
        self.assertEqual([u.first_gate for u in machine.units], [0, 4],
                         'gates must be contiguous across units')
        self.assertEqual(hh.mmu.num_gates, 8)
        self.assertEqual(hh.errors, [], 'multi-unit bootup was not clean')

    def test_each_units_pins_name_its_own_mcu(self):
        """
        Guards the FIXTURE, not the console. The tree used to be built by injecting
        UNIT_NAME/MCU_NAME as jinja params, which renamed the sections but left every pin
        pointing at unit0's board - a config wired to the wrong hardware that still loaded and
        booted. Nothing here noticed, so assert it directly.
        """
        import re
        base = os.path.join(self.root, 'mmu', 'base')
        for unit in ('unit0', 'unit1'):
            with open(os.path.join(base, 'mmu_hardware_%s.cfg' % unit),
                      encoding='utf-8') as fh:
                chips = {m.group(1) for m in re.finditer(r'[:!^~]?(unit\d+):', fh.read())}
            self.assertEqual(chips, {unit},
                             '%s hardware references chips %s' % (unit, sorted(chips)))

    def test_sensors_are_qualified_per_unit(self):
        hh = session(self.root)
        self.addCleanup(hh.close)
        hh.boot()
        names = hh.sensors()
        self.assertIn('unit0:mmu_shared_exit', names)
        self.assertIn('unit1:mmu_shared_exit', names)
        # A bare name is now ambiguous and must say so rather than pick one silently
        with self.assertRaises(KeyError) as ctx:
            hh.sensor('mmu_shared_exit')
        self.assertIn('ambiguous', str(ctx.exception))

    def _console(self, argv):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', self.root, '--plain', '--no-log'] + argv))
        self.addCleanup(console.close)
        console.boot()
        return console

    def test_the_console_sees_both_units(self):
        console = self._console(['--no-preload'])
        self.assertEqual(console.num_units, 2)
        self.assertEqual([u.name for u in console.units], ['unit0', 'unit1'])
        self.assertEqual(console.unit_of(0).name, 'unit0')
        self.assertEqual(console.unit_of(7).name, 'unit1')
        self.assertIsNone(console.unit_of(99))

    def test_the_sensor_header_keeps_unit_prefixes_when_multi_unit(self):
        """Otherwise both units' shared_exit render as the same ambiguous cell."""
        console = self._console(['--no-preload', '--header', 'sensors'])
        text = '\n'.join(console.header_lines())
        self.assertIn('unit0:mmu_shared_exit=', text)
        self.assertIn('unit1:mmu_shared_exit=', text)

    def test_the_filament_header_groups_gates_by_unit(self):
        console = self._console(['--no-preload', '--header', 'filament'])
        text = '\n'.join(console.header_lines())
        self.assertIn('Unit 0', text)
        self.assertIn('Unit 1', text)
        self.assertIn('gate 7', text, 'the second unit\'s gates are missing')

    def test_every_header_group_survives_multi_unit(self):
        console = self._console(['--no-preload', '--header',
                                 ','.join(console_mod.Console.GROUPS)])
        self.assertTrue(console.header_lines())      # must not raise


class TestInstallDirLoader(unittest.TestCase):
    """cfg.load_install_dir - reading a real install instead of rendering templates."""

    def setUp(self):
        self.root = tempfile.mkdtemp(prefix='hh-installdir-')
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)

    def test_printer_cfg_includes_drive_the_file_set_and_order(self):
        make_install_tree(self.root)
        loaded = cfg_mod.load_install_dir(profiles.get(self.root))
        names = list(loaded)
        # mmu.cfg carries [mmu_machine] and MUST be parsed before the steppers in
        # mmu_hardware*.cfg, which is why Klipper's include glob is sorted.
        self.assertTrue(names[0].endswith('mmu.cfg'), names)
        self.assertTrue(any('mmu_hardware' in n for n in names), names)
        self.assertTrue(any('/macros/' in n for n in names), names)

    def test_mmu_vars_is_skipped(self):
        make_install_tree(self.root)
        loaded = cfg_mod.load_install_dir(profiles.get(self.root))
        self.assertFalse([n for n in loaded if n.endswith('mmu_vars.cfg')], sorted(loaded))

    def test_falls_back_to_globs_when_there_is_no_printer_cfg(self):
        """Pointing straight at the mmu/ directory has to work too."""
        make_install_tree(self.root, printer_cfg=False)
        mmu_dir = os.path.join(self.root, 'mmu')
        loaded = cfg_mod.load_install_dir(profiles.get(mmu_dir))
        self.assertTrue(list(loaded)[0].endswith('mmu.cfg'), list(loaded))

    def test_a_directory_that_is_not_an_install_says_so(self):
        with self.assertRaises(AssertionError) as ctx:
            cfg_mod.load_install_dir(profiles.get(self.root))
        self.assertIn('install.sh', str(ctx.exception))

    def test_macro_files_are_not_asserted_token_free(self):
        """
        config/macros/*.cfg are copied verbatim, not rendered, and legitimately contain
        the installer's own [[ ]] delimiter as a nested Klipper list literal. Asserting
        them would fail every install-directory boot.
        """
        make_install_tree(self.root)
        loaded = cfg_mod.load_install_dir(profiles.get(self.root))
        self.assertTrue(any('|min' in t or '|max' in t
                            for n, t in loaded.items() if '/macros/' in n),
                        'fixture no longer contains the token that used to false-positive')
        cfg_mod.assert_sane(loaded)                 # must not raise

    def test_unknown_profile_name_still_errors_helpfully(self):
        with self.assertRaises(KeyError) as ctx:
            profiles.get('not_a_profile')
        self.assertIn('boxturtle', str(ctx.exception))


class TestInstallDirBoots(unittest.TestCase):
    """An install directory must produce the same machine the profile does."""

    @classmethod
    def setUpClass(cls):
        cls.root = tempfile.mkdtemp(prefix='hh-installboot-')
        make_install_tree(cls.root)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.root, ignore_errors=True)

    def test_boots_cleanly_and_matches_the_boxturtle_profile(self):
        hh = session(self.root)
        self.addCleanup(hh.close)
        hh.boot()
        self.assertEqual(hh.errors, [], 'bootup from an install dir was not clean')
        self.assertEqual(hh.mmu.num_gates, 4)

        ref = session('boxturtle')
        self.addCleanup(ref.close)
        ref.boot()
        self.assertEqual(hh.mmu.num_gates, ref.mmu.num_gates)
        # A drift between the harness profiles and real installer output should be a test
        # failure, not a surprise in the console. Compare the whole parameter set rather
        # than a hand-picked few - same rendered templates in, so it must match exactly.
        keys = [k for k in dir(ref.mmu.p)
                if not k.startswith('_') and not callable(getattr(ref.mmu.p, k))]
        self.assertGreater(len(keys), 50, 'parameter introspection found almost nothing')
        differing = {k: (getattr(hh.mmu.p, k, '<missing>'), getattr(ref.mmu.p, k))
                     for k in keys
                     if getattr(hh.mmu.p, k, '<missing>') != getattr(ref.mmu.p, k)}
        self.maxDiff = None
        self.assertEqual(differing, {}, 'install dir and boxturtle profile disagree')

    def test_filament_moves_so_the_console_is_actually_usable(self):
        hh = session(self.root)
        self.addCleanup(hh.close)
        hh.boot()
        fil = hh.filament()
        hh.place_filament(0, position=-40.0)
        hh.run_gcode('MMU_PRELOAD GATE=0')
        hh.reactor.advance(0.)
        self.assertEqual(hh.mmu.gate_status[0], 1, 'preload did not mark the gate available')
        expected = (fil.layout['mmu_exit']
                    + hh.mmu.mmu_unit(0).p.gate_preload_parking_distance)
        self.assertAlmostEqual(fil.tip[0], expected, places=1)
        self.assertEqual(hh.errors, [])


class TestOutputHandler(unittest.TestCase):
    """The gcode.register_output_handler hook the console streams through."""

    def test_handlers_see_info_and_raw_interleaved_in_order(self):
        hh = session('boxturtle')
        self.addCleanup(hh.close)
        hh.boot()
        seen = []
        hh.gcode.register_output_handler(seen.append)
        hh.gcode.respond_info('first')
        hh.gcode.respond_raw('!! second')
        hh.gcode.respond_info('third')
        self.assertEqual(seen, ['first', '!! second', 'third'])

    def test_a_broken_handler_cannot_break_the_machine(self):
        hh = session('boxturtle')
        self.addCleanup(hh.close)
        hh.boot()
        hh.gcode.register_output_handler(lambda msg: 1 / 0)
        before = len(hh.gcode.console)
        hh.gcode.respond_info('still recorded')
        self.assertEqual(len(hh.gcode.console), before + 1)


class TestDumpVarsMacro(unittest.TestCase):
    """MMU_DUMP_VARS is a read-only macro whose output is useful in the simulator."""

    def test_dump_vars_renders_live_status(self):
        hh = session('boxturtle')
        self.addCleanup(hh.close)
        hh.boot()
        before = len(hh.console)

        hh.run_gcode('MMU_DUMP_VARS')

        output = '\n'.join(hh.console[before:])
        self.assertIn("printer['mmu'].num_gates = 4", output)
        self.assertIn("printer['mmu_machine'].happy_hare_version =", output)
        self.assertNotIn("printer['mmu_stepper ", output)
        self.assertEqual(hh.errors, [])

    def test_verbose_dump_includes_stepper_status(self):
        hh = session('boxturtle')
        self.addCleanup(hh.close)
        hh.boot()
        before = len(hh.console)

        hh.run_gcode('MMU_DUMP_VARS VERBOSE=1')

        output = '\n'.join(hh.console[before:])
        self.assertIn("printer['mmu_stepper ", output)
        self.assertEqual(hh.errors, [])


class TestRenderer(unittest.TestCase):
    """html_to_ansi - HH emits HTML, not ANSI (extras/mmu/mmu_logger.py:96)."""

    SAMPLE = '<span style="color:#90EE90">green</span> <b>bold</b> gap'

    def test_colour_becomes_ansi_in_every_mode(self):
        for mode, expect in (('truecolor', '\033[38;2;144;238;144m'),   # 90EE90
                             ('256', '\033[38;5;120m'),
                             ('16', '\033[92m')):
            out = console_mod.html_to_ansi(self.SAMPLE, color=True, mode=mode)
            self.assertIn(expect, out, mode)
            self.assertIn('\033[1m', out, mode)
            self.assertNotIn('<span', out, mode)
            self.assertNotIn('<b>', out, mode)

    def test_the_default_mode_is_not_truecolor(self):
        """Truecolor must be opt-in - see the pink-background bug."""
        out = console_mod.html_to_ansi(self.SAMPLE, color=True)
        self.assertNotIn('\033[38;2;', out)
        self.assertIn('\033[38;5;', out)

    def test_plain_strips_markup_entirely(self):
        out = console_mod.html_to_ansi(self.SAMPLE, color=False)
        self.assertEqual(out, 'green bold gap')
        self.assertNotIn('\033', out)

    NEUTRAL = NEUTRAL_SGR

    def test_error_is_red_without_its_mark_in_color(self):
        for out in (console_mod.html_to_ansi('!! boom', color=True), console_mod.error_line('boom', True)):
            self.assertNotIn('!!', out)
            self.assertIn('\033[1;31m', out)
        self.assertEqual(console_mod.html_to_ansi('!! boom', color=False), '!! boom')
        self.assertEqual(console_mod.error_line('boom', False), '!! boom')

    def assert_no_line_leaks(self, rendered):
        check_no_line_leaks(self, rendered)

    def test_a_multiline_span_does_not_leak_colour_across_lines(self):
        """
        Happy Hare's warnings are ONE multi-line message whose span opens before the first
        newline and closes after the last. Balanced per message, but a colour crossing a
        line break is what turned the terminal pink: ESC[2K and scrolling both act with the
        current attributes.
        """
        msg = ('<span style="color:#FF69B4">Warning: not calibrated\n'
               '- Use MMU_CALIBRATE_BOWDEN\n'
               '- and then re-run</span>')
        out = console_mod.html_to_ansi(msg, color=True, mode='truecolor')
        self.assert_no_line_leaks(out)
        # ...but the colour must still be applied to every line, not just the first
        for line in out.split('\n'):
            self.assertIn('\x1b[38;2;255;105;180m', line, line)
        # and the same must hold in the default mode
        self.assert_no_line_leaks(console_mod.html_to_ansi(msg, color=True))

    def test_an_unclosed_span_still_cannot_leak(self):
        out = console_mod.html_to_ansi('<span style="color:#FF69B4">no closing tag',
                                       color=True)
        self.assert_no_line_leaks(out)

    def test_an_error_does_not_leak_red(self):
        out = console_mod.html_to_ansi('!! preload failed\nGate marked as empty', color=True)
        self.assert_no_line_leaks(out)
        for line in out.split('\n'):
            self.assertIn('31m', line, line)

    def test_bold_is_re_established_per_line_too(self):
        out = console_mod.html_to_ansi('<b>bold first\nbold second</b>', color=True)
        self.assert_no_line_leaks(out)
        self.assertEqual(out.count('\x1b[1m'), 2, out)

    def test_real_happy_hare_warnings_never_leak(self):
        """The regression, driven through the actual MMU rather than a fixture."""
        hh = session('boxturtle')
        self.addCleanup(hh.close)
        hh.boot()
        hh.filament()
        hh.run_gcode('MMU_STATUS')
        seen_colour = False
        for msg in hh.gcode.console + hh.gcode.raw:
            out = console_mod.html_to_ansi(msg, color=True)
            self.assert_no_line_leaks(out)
            seen_colour = seen_colour or '\x1b[38;' in out     # 38;5 by default, 38;2 if truecolor
        self.assertTrue(seen_colour, 'no coloured output at all - test proves nothing')

    # HH's palette (mmu_logger.py:100-106) plus a dynamic gate colour and a shorthand
    HH_COLOURS = ('C0C0C0', 'FF69B4', '90EE90', '87CEEB', '4169E1', 'F0A')

    def test_no_emitted_parameter_can_be_read_as_a_background_colour(self):
        """
        THE pink-background bug. A terminal without truecolor does not ignore
        ESC[38;2;R;G;Bm - it reads the channels as separate SGR codes. #FF69B4's green is
        0x69 = 105, and SGR 105 is bright-magenta BACKGROUND. So no default-mode parameter
        may ever land in 40-47 or 100-107.
        """
        import re
        for mode in ('256', '16'):
            for hexcol in self.HH_COLOURS:
                seq = console_mod.fg(*console_mod._hex_to_rgb(hexcol), mode=mode)
                for param in re.findall(r'\d+', seq):
                    self.assertFalse(40 <= int(param) <= 47 or 100 <= int(param) <= 107,
                                     'mode %s colour #%s emits %r, and %s is a background '
                                     'colour on a terminal that cannot parse it'
                                     % (mode, hexcol, seq, param))

    def test_truecolor_is_only_used_when_the_terminal_advertises_it(self):
        import unittest.mock as mock
        for env, expect in ((None, '256'), ('', '256'), ('truecolor', 'truecolor'),
                            ('24bit', 'truecolor'), ('8bit', '256')):
            environ = {} if env is None else {'COLORTERM': env}
            with mock.patch.dict(os.environ, environ, clear=True):
                got = 'truecolor' if console_mod.truecolor_supported() else '256'
                self.assertEqual(got, expect, 'COLORTERM=%r' % env)

    def test_the_16_colour_mode_only_uses_plain_foreground_codes(self):
        for hexcol in self.HH_COLOURS:
            seq = console_mod.fg(*console_mod._hex_to_rgb(hexcol), mode='16')
            code = int(seq[2:-1])
            self.assertTrue(30 <= code <= 37 or 90 <= code <= 97, (hexcol, seq))

    def test_each_mode_keeps_hh_palette_colours_distinguishable(self):
        """A safe mode is no good if every colour collapses to the same one."""
        probe = ('FF69B4', '90EE90', '87CEEB')      # HH's pink, green and cyan
        for mode in ('truecolor', '256'):
            seqs = {console_mod.fg(*console_mod._hex_to_rgb(h), mode=mode) for h in probe}
            self.assertEqual(len(seqs), 3, 'mode %s collapsed distinct colors' % mode)
        # 16 colors genuinely cannot represent everything, but these three are different
        # hues and must not all land on the same slot (they used to all become white).
        seqs = {console_mod.fg(*console_mod._hex_to_rgb(h), mode='16') for h in probe}
        self.assertEqual(len(seqs), 3, '16-colour mode collapsed three distinct hues')

    def test_greys_do_not_become_a_random_hue_in_16_colour_mode(self):
        for hexcol, expect in (('C0C0C0', '\033[37m'), ('000000', '\033[30m'),
                               ('FFFFFF', '\033[97m')):
            self.assertEqual(console_mod.fg(*console_mod._hex_to_rgb(hexcol), mode='16'),
                             expect, hexcol)

    def test_short_and_long_hex_colours_are_handled(self):
        """HH's CONSOLE_COLOR_SPAN_RE accepts 3-8 hex digits, not just 6."""
        for digits, expect in (('F0A', '\x1b[38;2;255;0;170m'),
                               ('FF69B4', '\x1b[38;2;255;105;180m'),
                               ('FF69B4AA', '\x1b[38;2;255;105;180m')):
            out = console_mod.html_to_ansi(
                '<span style="color:#%s">x</span>' % digits, color=True, mode='truecolor')
            self.assertIn(expect, out, digits)
            self.assertNotIn('<span', out, digits)

    def test_non_breaking_spaces_become_spaces(self):
        """UI_SPACE is \\u00a0; the file logger substitutes it but the console path does not."""
        self.assertNotIn(' ', console_mod.html_to_ansi('a b', color=True))


class TestBootupOutput(unittest.TestCase):
    """
    cmd_MMU_BOOTUP prints Happy Hare's welcome and its calibration warnings. The console
    used to register its output handler AFTER boot(), so the entire startup was captured by
    the harness and never shown - the welcome simply vanished.
    """

    def test_the_handler_is_registered_before_boot_so_startup_is_captured(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--no-preload', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()
        self.assertTrue(console.startup_output, 'no bootup output captured at all')
        self.assertTrue(console.hh.fired('mmu:bootup'), 'bootup never ran')

    def test_a_gate_left_unknown_is_one_its_sensors_cannot_vouch_for(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--no-log', '--plain', '--profile', 'boxturtle2_ercf', '--seed', '3']))
        self.addCleanup(console.close)
        console.boot()
        from extras.mmu.mmu_constants import GATE_UNKNOWN
        mmu = console.hh.mmu
        unknown = [gate for gate in range(mmu.num_gates) if mmu.gate_maps.gate_status[gate] == GATE_UNKNOWN]
        self.assertTrue(unknown, 'the seed left no gate unknown')
        for gate in unknown:
            self.assertIsNot(mmu.sensor_manager.check_gate_sensor('mmu_exit', gate), True,
                             'gate %d is unknown with filament at its exit sensor' % gate)

    def test_the_welcome_message_reaches_the_banner(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--no-preload', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            console.banner()
        out = buf.getvalue()
        self.assertIn('Happy Hare', out)
        self.assertIn('Ready', out, 'the welcome banner is missing')
        self.assertIn('(\\_/)', out, 'the rabbit is missing')

    def test_startup_output_is_not_swallowed_by_the_preload(self):
        """_preload_all clears the sink; it must not clear the bootup output with it."""
        console = console_mod.Console(console_mod.parse_args(['--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()
        joined = ' '.join(console.startup_output)
        self.assertIn('Ready', joined)
        self.assertEqual(console.sink, [], 'preload noise leaked into the console history')

    def test_box_turtle_banner_filament_row_matches_post_preload_status(self):
        """The cached welcome must not retain its pre-preload sensor readings."""
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'boxturtle', '--no-log']))
        self.addCleanup(console.close)
        console.boot()

        banner = '\n'.join(console.startup_output)
        banner_row = next(line for line in banner.split('\n') if line.startswith('[T0]'))
        expected, _plain = console.hh.mmu.logger._color_message(
            console.hh.mmu.get_filament_position_string())
        self.assertEqual(banner_row, expected)
        self.assertIn('<span style="color:#', banner_row)
        self.assertNotIn('{{', banner_row)
        self.assertNotIn('{5}', banner_row)
        self.assertTrue(console.hh.sensor('mmu_exit_0').present)
        self.assertFalse(console.hh.sensor('unit0:mmu_shared_exit').present)

    def test_box_turtle_eject_row_matches_the_now_empty_physical_gate(self):
        """Eject output must not retain the entry reading from before model removal."""
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'boxturtle', '--no-log']))
        self.addCleanup(console.close)
        console.boot()

        with contextlib.redirect_stdout(io.StringIO()):
            console.run_command('MMU_EJECT')

        row = console.hh.mmu.get_filament_position_string()
        self.assertIn('EMPTY', row)
        self.assertFalse(console.hh.sensor('mmu_entry_0').present)
        self.assertFalse(console.hh.sensor('mmu_exit_0').present)

    def test_box_turtle_unload_parks_between_exit_and_shared_exit(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'boxturtle', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()

        with contextlib.redirect_stdout(io.StringIO()):
            console.run_command('MMU_LOAD')
            console.run_command('MMU_UNLOAD')

        self.assertAlmostEqual(console.fil.tip[0], 50, places=5)
        self.assertTrue(console.hh.sensor('mmu_entry_0').present)
        self.assertTrue(console.hh.sensor('mmu_exit_0').present)
        self.assertFalse(console.hh.sensor('unit0:mmu_shared_exit').present)
        self.assertEqual(console.failures, 0)
        self.assertEqual(console.hh.errors, [])

    def test_vivid_gate_that_stays_available_keeps_its_park(self):
        """A gate map change between available values must leave the filament where Happy Hare parked it."""
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'ercf_vvd', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()

        with contextlib.redirect_stdout(io.StringIO()):
            console.run_command('T9')
            console.run_command('MMU_UNLOAD')
            self.assertEqual(console.hh.mmu.gate_status[10], 2)
            console.run_command('MMU_GATE_MAP GATE=10 AVAILABLE=1')

        self.assertEqual(console.hh.mmu.gate_status[10], 1)
        self.assertTrue(console.hh.sensor('mmu_exit_10').present)
        self.assertEqual(console.failures, 0)

    def test_preload_requires_explicit_filament_placement_after_eject(self):
        """Raw gcode must preserve the missing-filament failure; /place sets the scene."""
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'boxturtle', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()

        with contextlib.redirect_stdout(io.StringIO()) as output:
            console.run_command('MMU_EJECT')
            console.run_command('MMU_PRELOAD GATE=0')

        self.assertIn("Couldn't pick up filament at gate 0", output.getvalue())
        self.assertEqual(console.hh.mmu.gate_status[0], 0)
        self.assertFalse(console.hh.sensor('mmu_entry_0').present)

        with contextlib.redirect_stdout(io.StringIO()):
            console.meta('/place 0 -40')
            console.run_command('MMU_PRELOAD GATE=0')

        self.assertEqual(console.hh.mmu.gate_status[0], 1)
        self.assertTrue(console.hh.sensor('mmu_entry_0').present)
        self.assertTrue(console.hh.sensor('mmu_exit_0').present)
        self.assertFalse(console.hh.sensor('unit0:mmu_shared_exit').present)

    def test_bare_place_reports_its_usage(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'boxturtle', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()

        with contextlib.redirect_stdout(io.StringIO()) as output:
            console.meta('/place')

        self.assertIn('usage: /place GATE POS|out', output.getvalue())

    def test_remove_is_seen_by_happy_hare(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'boxturtle', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()

        with contextlib.redirect_stdout(io.StringIO()):
            console.meta('/remove 0')

        self.assertEqual(console.hh.mmu.gate_status[0], 0)
        self.assertFalse(console.hh.sensor('mmu_entry_0').present)

    def test_place_out_clears_a_gate_path_without_turning_it_into_runout(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'boxturtle', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()

        with contextlib.redirect_stdout(io.StringIO()):
            console.fil.exhaust(0, sync=False)
            console.meta('/place 0 out')

        self.assertEqual(console.hh.mmu.gate_status[0], 1)
        self.assertFalse(console.hh.sensor('mmu_entry_0').present)
        self.assertFalse(console.hh.sensor('mmu_exit_0').present)
        self.assertFalse(console.hh.sensor('unit0:mmu_shared_exit').present)
        self.assertEqual(console.fil.tail[0], float('-inf'))

    def test_insert_fires_entry_autoload_when_enabled(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'boxturtle', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()

        with contextlib.redirect_stdout(io.StringIO()) as output:
            console.meta('/place 0 out')
            console.meta('/insert 0')

        self.assertIn('Preloading gate 0...', output.getvalue())
        self.assertEqual(console.hh.mmu.gate_status[0], 1)
        self.assertTrue(console.hh.sensor('mmu_entry_0').present)
        self.assertTrue(console.hh.sensor('mmu_exit_0').present)
        self.assertFalse(console.hh.sensor('unit0:mmu_shared_exit').present)

    def test_insert_does_not_preload_when_gate_autoload_is_disabled(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'boxturtle', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()
        console.hh.mmu.mmu_unit(1).p.gate_autoload = 0

        with contextlib.redirect_stdout(io.StringIO()) as output:
            console.meta('/place 1 out')
            console.meta('/insert 1')

        self.assertNotIn('Preloading gate 1...', output.getvalue())
        self.assertTrue(console.hh.sensor('mmu_entry_1').present)
        self.assertFalse(console.hh.sensor('mmu_exit_1').present)
        self.assertEqual(console.fil.tip[1], console_mod.TIP_AT_GATE)

    def test_insert_at_a_used_up_spool_gives_it_a_new_weight(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'boxturtle', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()
        mmu = console.hh.mmu
        self.assertEqual(mmu.gate_remaining_weight[1], 0)

        with contextlib.redirect_stdout(io.StringIO()):
            console.meta('/insert 1')

        self.assertTrue(100 <= mmu.gate_remaining_weight[1] <= mmu.gate_initial_weight[1])

    def test_insert_after_runout_refills_and_fires_vivid_entry_sensor(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'ercf_vvd', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()

        with contextlib.redirect_stdout(io.StringIO()) as output:
            console.meta('/runout 11')
            self.assertFalse(console.hh.sensor('mmu_entry_11').present)
            console.meta('/advance 0.51')  # Clear the entry sensor's event_delay window
            console.meta('/insert 11')

        self.assertIn('Preloading gate 11', output.getvalue())
        self.assertEqual(console.fil.tail[11], float('-inf'))
        self.assertTrue(console.hh.sensor('mmu_entry_11').present)
        self.assertEqual(console.hh.mmu.gate_status[11], 1)

    def test_reset_rebuilds_the_profile_startup_state(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'boxturtle', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()
        original_session = console.hh

        with contextlib.redirect_stdout(io.StringIO()):
            console.meta('/remove 0')
            console.meta('/sensor mmu_entry_0 disable')
            output = io.StringIO()
            with mock.patch.object(console, 'clear_log') as clear_log, contextlib.redirect_stdout(output):
                console.meta('/reset')
            expected = io.StringIO()
            with contextlib.redirect_stdout(expected):
                console.banner()
            self.assertEqual(output.getvalue(), expected.getvalue())
            self.assertTrue(console.startup_output)
            self.assertIn('Happy Hare console', output.getvalue())
            self.assertIn('/help for meta-commands', output.getvalue())
            clear_log.assert_called_once_with()

        self.assertIsNot(console.hh, original_session)
        self.assertEqual(console.hh.mmu.gate_status[0], 1)
        self.assertTrue(console.hh.sensor('mmu_entry_0').present)
        self.assertTrue(console.hh.sensor('mmu_entry_0').sensor.runout_helper.sensor_enabled)
        self.assertTrue(console.hh.sensor('mmu_exit_0').present)
        self.assertFalse(console.hh.sensor('unit0:mmu_shared_exit').present)

    def _avail_row(self, console):
        """The gate-availability row of the bootup table. One sink entry is one MESSAGE, and
        the whole table arrives as a single multi-line one, so split before matching."""
        for entry in console.startup_output:
            for line in entry.split('\n'):
                if line.startswith('Avail:'):
                    return line
        self.fail('bootup printed no gate table')

    def test_bootup_reports_the_gates_the_console_is_about_to_preload(self):
        """
        __MMU_BOOTUP prints the gate table, and _preload_all() runs after boot() returns - so
        the banner used to say the whole machine was unknown about one that is fully loaded by
        the time the prompt appears, and that banner is the last thing on screen. boot() now
        seeds it (Session.seed_loaded_gates) exactly as a real printer's mmu_vars.cfg would.

        The default profile is ercf_vvd, which is what makes this worth asserting: both units
        re-derive their gates from the mmu_entry switches at bootup. Seeding the map alone left
        ViViD's four reading EMPTY.
        """
        console = console_mod.Console(console_mod.parse_args(['--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()
        # AFTER boot(), never before: importing `extras` while the fake klippy tree is not yet
        # on sys.path binds the repo's own extras/ into sys.modules and every later session in
        # this process fails root.install()'s leak assertion.
        from extras.mmu.mmu_constants import GATE_AVAILABLE
        mmu = console.hh.mmu
        self.assertEqual(mmu.gate_status, [GATE_AVAILABLE] * mmu.num_gates)
        row = self._avail_row(console)
        self.assertNotIn('?', row, 'a gate still reads unknown in the bootup table: %r' % row)
        self.assertNotIn('-', row, 'a gate still reads empty in the bootup table: %r' % row)
        self.assertEqual(console.hh.errors, [], 'seeding made bootup dirty')

    def test_no_preload_still_boots_an_unknown_machine(self):
        """
        The seeding is tied to the preload, not to booting - --no-preload is a cold start.
        Tradrack has no entry switches, so nothing can tell its gates' state at bootup.
        """
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'tradrack', '--no-preload', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()
        self.assertIn('?', self._avail_row(console))


class TestMmuLog(unittest.TestCase):
    """
    Happy Hare's own mmu.log, which the harness otherwise writes into a doomed tmpdir.

    These run the console in a SUBPROCESS on purpose. MmuLogger binds to the process-global
    logging.getLogger('mmu') and skips handler creation when one already exists
    (extras/mmu/mmu_logger.py:51), so the FIRST session to boot in a process fixes the log
    path for every later one. One session per process is exactly how the console runs, but
    in this shared test process an in-process assertion would depend on test ordering.
    """

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix='hh-log-')
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)

    def _console(self, extra):
        import subprocess
        script = os.path.join(self.dir, 'cmds.txt')
        with open(script, 'w', encoding='utf-8') as fh:
            fh.write('MMU_STATUS\n')
        proc = subprocess.run(
            [sys.executable, '-m', 'test.console', '--plain', '--header', 'off',
             '--no-preload', '--script', script] + extra,
            cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
            capture_output=True, text=True, timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stdout[-1500:] + proc.stderr[-1500:])
        return proc.stdout

    def test_the_log_lands_in_log_dir_and_survives_the_session(self):
        out = self._console(['--log-dir', self.dir])
        path = os.path.join(self.dir, 'mmu.log')
        self.assertIn(path, out, 'the banner did not report the log path')
        self.assertTrue(os.path.exists(path), 'no log written')
        with open(path, encoding='utf-8', errors='replace') as fh:
            body = fh.read()
        self.assertIn('Happy Hare', body)

    def test_the_log_is_replaced_each_run(self):
        stale = os.path.join(self.dir, 'mmu.log')
        with open(stale, 'w', encoding='utf-8') as fh:
            fh.write('STALE CONTENT FROM A PREVIOUS RUN\n')
        self._console(['--log-dir', self.dir])
        with open(stale, encoding='utf-8', errors='replace') as fh:
            body = fh.read()
        self.assertNotIn('STALE CONTENT', body, "the previous run's log was kept")
        self.assertIn('Happy Hare', body)

    def test_no_log_writes_nothing_outside_the_temp_dir(self):
        out = self._console(['--no-log', '--log-dir', self.dir])
        self.assertFalse(os.path.exists(os.path.join(self.dir, 'mmu.log')))
        self.assertNotIn('Log: ', out, '--no-log still advertised a log path')

    def test_without_log_dir_the_default_stays_in_the_doomed_tmpdir(self):
        """The harness default must not change - parallel test runs would collide."""
        hh = session('boxturtle')
        self.addCleanup(hh.close)
        self.assertEqual(os.path.dirname(hh.mmu_log), hh.tmpdir)


class TestPinnedHeader(unittest.TestCase):
    """
    The scroll-region header. The property that matters is that ESC[r is always emitted on
    the way out: leaving DECSTBM set shrinks the user's terminal permanently, with nothing
    on screen to explain why.
    """

    def _pin(self):
        console = console_mod.Console(console_mod.parse_args(['--header', 'machine']))
        console.header_lines = lambda: ['line one', 'line two']
        return console_mod.PinnedHeader(console)

    def _capture(self, fn):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fn()
        return buf.getvalue()

    def test_install_clears_the_screen_before_the_first_render(self):
        pin = self._pin()
        out = self._capture(pin.install)
        self.assertIn('\x1b[2J', out, 'screen not cleared')
        self.assertIn('\x1b[H', out, 'cursor not homed')
        # The region must be reserved during install - after the clear, before the banner -
        # or the very first repaint paints over the banner.
        region = __import__('re').search(r'\x1b\[\d+;\d+r', out)
        self.assertIsNotNone(region, 'no scroll region reserved during install')
        self.assertLess(out.index('\x1b[2J'), region.start(),
                        'region reserved before the screen was cleared')
        self._capture(pin.restore)

    def test_a_header_that_changes_height_leaves_the_cursor_at_the_bottom_of_the_log(self):
        """The prompt is down there; sending the cursor to the top of the log writes over what is on screen."""
        pin = self._pin()
        self._capture(pin.install)
        pin.console.header_lines = lambda: ['line one', 'line two', 'line three']
        out = self._capture(lambda: self.assertTrue(pin.repaint()))
        top, bottom, row = map(int, __import__('re').search(r'\x1b\[(\d+);(\d+)r\x1b8\x1b\[(\d+);1H', out).groups())
        self.assertEqual(row, bottom)
        self.assertFalse(self._capture(lambda: self.assertFalse(pin.repaint())).count('r\x1b8'))
        self._capture(pin.restore)

    def test_each_header_row_resets_before_erasing(self):
        """ESC[2K erases with the CURRENT attributes, so a leaked colour would fill rows."""
        pin = self._pin()
        out = self._capture(lambda: (pin.install(), pin.repaint()))
        self.assertEqual(out.count('\x1b[0m\x1b[2K'), out.count('\x1b[2K'),
                         'an erase was not preceded by a reset')
        self._capture(pin.restore)

    def test_repaint_sets_a_region_and_homes_each_row(self):
        pin = self._pin()
        out = self._capture(lambda: (pin.install(), pin.repaint()))
        self.assertRegex(out, r'\x1b\[\d+;\d+r')     # DECSTBM
        self.assertIn('\x1b[1;1H', out)              # painted from the top row
        self.assertIn('\x1b[2K', out)                # each row cleared before writing
        self.assertEqual(out.count('\x1b7'), out.count('\x1b8'), 'unbalanced cursor save')
        self._capture(pin.restore)

    def test_restore_always_resets_the_region(self):
        pin = self._pin()
        self._capture(lambda: (pin.install(), pin.repaint()))
        out = self._capture(pin.restore)
        self.assertIn('\x1b[r', out)

    def test_restore_is_idempotent_and_safe_when_never_installed(self):
        pin = self._pin()
        self.assertEqual(self._capture(pin.restore), '', 'reset a region it never set')
        self._capture(lambda: (pin.install(), pin.restore()))
        self.assertEqual(self._capture(pin.restore), '', 'reset twice')

    def test_a_taller_header_re_sets_the_region(self):
        pin = self._pin()
        self._capture(lambda: (pin.install(), pin.repaint()))
        first = pin.height
        pin.console.header_lines = lambda: ['a', 'b', 'c', 'd', 'e']
        out = self._capture(pin.repaint)
        self.assertGreater(pin.height, first)
        self.assertRegex(out, r'\x1b\[\d+;\d+r')
        self._capture(pin.restore)

    def test_pinning_requires_a_tty_a_header_and_no_opt_out(self):
        """
        --script and piped stdout must stay on the inline path or the escape sequences end
        up in the captured output. This mirrors interact()'s guard exactly.
        """
        def would_pin(argv, isatty):
            args = console_mod.parse_args(argv)
            return bool(args.header) and not args.inline_header and isatty

        self.assertTrue(would_pin(['--header', 'machine'], True))
        self.assertFalse(would_pin(['--header', 'machine'], False), 'pinned on a pipe')
        self.assertFalse(would_pin(['--header', 'off'], True), 'pinned with no header')
        self.assertFalse(would_pin(['--header', 'machine', '--inline-header'], True),
                         '--inline-header ignored')


class TestScrollbackTee(unittest.TestCase):
    """
    The buffer behind /scroll.

    It exists because a DECSTBM scroll region is not backed by the terminal's own scrollback:
    rows that scroll out of the region are discarded, so with a pinned header there is
    nothing to scroll back to unless the console keeps the lines itself.
    """

    def _tee(self, maxlen=100):
        import collections
        stream = io.StringIO()
        buf = collections.deque(maxlen=maxlen)
        return console_mod.ScrollbackTee(stream, buf), stream, buf

    def test_every_write_is_forwarded_verbatim(self):
        tee, stream, _ = self._tee()
        tee.write('one\ntwo')
        tee.write('\n')
        self.assertEqual(stream.getvalue(), 'one\ntwo\n')

    def test_a_line_split_across_writes_is_reassembled(self):
        """print() emits the text and the '\\n' as two separate write() calls."""
        tee, _, buf = self._tee()
        tee.write('hello')
        self.assertEqual(list(buf), [], 'committed a line before its newline arrived')
        tee.write('\n')
        self.assertEqual(list(buf), ['hello'])

    def test_a_multi_line_write_is_split_and_the_tail_held(self):
        tee, _, buf = self._tee()
        tee.write('a\nb\nc')
        self.assertEqual(list(buf), ['a', 'b'])
        tee.write('\n')
        self.assertEqual(list(buf), ['a', 'b', 'c'])

    def test_the_buffer_is_bounded(self):
        tee, _, buf = self._tee(maxlen=3)
        tee.write(''.join('%d\n' % i for i in range(10)))
        self.assertEqual(list(buf), ['7', '8', '9'])
        self.assertEqual(tee.lines, 10, 'the count of lines written stopped at the bound')

    def test_a_quiet_tee_keeps_the_line_and_shows_nothing(self):
        """While the pager has the screen: output belongs in the log, not across the pane."""
        tee, stream, buf = self._tee()
        tee.quiet = True
        tee.write('said while scrolled back\n')
        self.assertEqual(stream.getvalue(), '')
        self.assertEqual(list(buf), ['said while scrolled back'])

    def test_the_tee_forwards_everything_input_needs(self):
        """
        NOT tidiness. input() only takes the readline path when sys.stdout has a real
        fileno(), isatty() and str encoding/errors. Replace __getattr__ with a handful of
        explicit methods and history, completion and the Shift-Up binding vanish - silently,
        only on a real terminal, never in this suite.
        """
        tee, _, _ = self._tee()
        tee.raw_stream = FakeTty()
        self.assertTrue(tee.isatty())
        self.assertEqual(tee.fileno(), 1)
        for name in ('encoding', 'errors', 'flush', 'writable'):
            self.assertTrue(hasattr(tee, name), 'the tee hides stdout.%s' % name)

    def test_control_sequences_bypass_the_buffer(self):
        """
        The whole reason raw_stdout() exists. The pager repaints a full pane per keypress;
        if those frames were captured, the buffer would grow every time it was scrolled.
        """
        console = console_mod.Console(console_mod.parse_args(['--header', 'machine']))
        console.header_lines = lambda: ['line one', 'line two']
        real = FakeTty()
        with mock.patch.object(sys, 'stdout',
                               console_mod.ScrollbackTee(real, console.scrollback)):
            console.tee = sys.stdout
            pin = console_mod.PinnedHeader(console)
            pin.install()
            pin.repaint()
            console.clear_log()
            pin.restore()
        self.assertEqual(list(console.scrollback), [],
                         'cursor control leaked into the scrollback buffer')
        self.assertIn('\x1b[2K', real.getvalue(), 'the escapes did not reach the terminal')

    def test_clear_repairs_the_status_band_not_just_the_log(self):
        """
        /clear is the only way back from a corrupted display, so it has to re-reserve the
        scroll region and repaint the band - not merely erase below it. repaint() on its own
        will not do it: it re-runs _set_region only when the header changes HEIGHT, so a
        band scribbled on by a stray escape sequence would stay scribbled on forever.
        """
        console = console_mod.Console(console_mod.parse_args(['--header', 'machine']))
        console.header_lines = lambda: ['line one', 'line two']
        real = FakeTty()
        with mock.patch.object(sys, 'stdout', real):
            console.pinned = console_mod.PinnedHeader(console).install()
            real.truncate(0), real.seek(0)
            console.clear_log()
            console.pinned.restore()
        out = real.getvalue()
        self.assertIn('\x1b[2J', out, 'the screen was not cleared')
        self.assertRegex(out, r'\x1b\[\d+;\d+r', 'the scroll region was not re-reserved')
        self.assertIn('\x1b[1;1H', out, 'the status band was not repainted')
        self.assertIn('line one', out, 'the header content was not redrawn')
        self.assertIn('\x1b[?7h', out, 'autowrap was not restored')

    def test_simulator_lines_are_marked_and_dimmed(self):
        """
        info() exists so the banner cannot be mistaken for MMU output - it lands directly
        under cmd_MMU_BOOTUP's real text. '#' rather than '!' because '!!' is already this
        console's marker for a command that raised.
        """
        console = console_mod.Console(console_mod.parse_args([]))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            console.color = True
            console.info('first line\nsecond line')
        rendered = buf.getvalue()
        for line in rendered.rstrip('\n').split('\n'):
            self.assertIn(console_mod.INFO_PREFIX, visible(line), line)
            self.assertIn('\x1b[%sm' % console_mod.INFO_COLOUR, line, 'not dimmed: %r' % line)
        self.assertEqual(visible(rendered), '# first line\n# second line\n')
        check_no_line_leaks(self, rendered)

    def test_the_info_colour_survives_being_wrapped_by_the_pager(self):
        """
        Why the mark is grey and not SGR 2. _sgr_state() tracks foreground and bold, so a
        colour is re-opened on each wrapped row; faint would be dropped at the wrap and the
        continuation rows would come back at full brightness.
        """
        line = console_mod.paint(console_mod.INFO_PREFIX + 'a banner line long enough to wrap',
                                 console_mod.INFO_COLOUR, True)
        rows = console_mod.wrap_ansi(line, 12)
        self.assertGreater(len(rows), 1, 'nothing wrapped')
        for row in rows:
            self.assertIn('\x1b[%sm' % console_mod.INFO_COLOUR, row, row)

    def test_redraw_repairs_the_screen_and_keeps_the_log(self):
        """The difference from /clear: the history is repainted, not thrown away."""
        console = console_mod.Console(console_mod.parse_args(['--header', 'machine']))
        console.header_lines = lambda: ['line one', 'line two']
        console.scrollback.extend(['first log line', 'second log line'])
        real = FakeTty()
        with mock.patch.object(sys, 'stdout', real):
            console.pinned = console_mod.PinnedHeader(console).install()
            real.truncate(0), real.seek(0)
            console.redraw()
            console.pinned.restore()
        out = real.getvalue()
        self.assertIn('line one', out, 'the status band was not redrawn')
        self.assertIn('second log line', out, 'the log was not repainted')
        self.assertEqual(len(console.scrollback), 2, '/redraw discarded the history')

    def test_the_tee_is_removed_even_when_the_body_raises(self):
        console = console_mod.Console(console_mod.parse_args([]))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(RuntimeError):
                with console.scrollback_stdout(True):
                    self.assertIsNot(sys.stdout, buf)
                    raise RuntimeError('boom')
            self.assertIs(sys.stdout, buf, 'stdout was left teed')
        self.assertIsNone(console.tee)

    def test_no_tee_is_installed_when_disabled(self):
        console = console_mod.Console(console_mod.parse_args(['--scrollback', '0']))
        self.assertIsNone(console.scrollback)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with console.scrollback_stdout(True) as tee:
                self.assertIsNone(tee)
                self.assertIs(sys.stdout, buf)

    def test_echo_records_what_readline_wrote_but_stdout_never_carried(self):
        console = console_mod.Console(console_mod.parse_args([]))
        with contextlib.redirect_stdout(io.StringIO()):
            with console.scrollback_stdout(True):
                console.echo('mmu[T0 g0]> MMU_STATUS')
        self.assertEqual(list(console.scrollback), ['mmu[T0 g0]> MMU_STATUS'])


class TestAnsiWrap(unittest.TestCase):
    """wrap_ansi() - logical buffer lines into the rows a terminal would show."""

    COLOURED = console_mod.html_to_ansi(
        '<span style="color:#FF69B4">a warning long enough to need wrapping</span>',
        color=True)

    def test_width_counts_printable_columns_not_escape_bytes(self):
        self.assertEqual(len(console_mod.wrap_ansi(self.COLOURED[:0] + 'x' * 10, 10)), 1)
        rows = console_mod.wrap_ansi(console_mod.html_to_ansi('<b>0123456789</b>'), 10)
        self.assertEqual(len(rows), 1, rows)

    def test_a_long_line_splits_at_the_width(self):
        for row in console_mod.wrap_ansi(self.COLOURED, 12):
            self.assertLessEqual(len(visible(row)), 12, repr(row))

    def test_the_visible_text_survives_wrapping(self):
        rows = console_mod.wrap_ansi(self.COLOURED, 7)
        self.assertEqual(''.join(visible(r) for r in rows), visible(self.COLOURED))

    def test_each_row_reopens_the_colour_and_closes_it(self):
        rows = console_mod.wrap_ansi(self.COLOURED, 12)
        self.assertGreater(len(rows), 1, 'nothing was wrapped')
        check_no_line_leaks(self, '\n'.join(rows))
        for row in rows:
            self.assertIn('\x1b[38;5;', row, 'a wrapped row lost the colour: %r' % row)

    def test_an_escape_sequence_is_never_split_across_rows(self):
        for row in console_mod.wrap_ansi(self.COLOURED, 3):
            self.assertNotIn('\x1b', visible(row), 'a sequence was cut in half: %r' % row)

    def test_degenerate_inputs_terminate(self):
        self.assertEqual(console_mod.wrap_ansi('', 10), [''])
        self.assertEqual(len(console_mod.wrap_ansi('abc', 1)), 3)
        self.assertEqual(console_mod.wrap_ansi('abc', 0), ['abc'])


class TestLedSwatches(unittest.TestCase):
    """
    Console._swatches - the LED row, with no printer in sight.

    A lit LED is a solid block rather than '##' because '##' was painted in the LED's own
    colour, and a white or grey LED (mmu_breathing_white_fast, mmu_sparkle, white_light for
    an uncolored gate) then looked exactly like ordinary text - which is what made a lit
    row read as "some default-coloured thing I do not recognize".
    """

    def swatches(self, data, per_gate, color=False, mode='auto'):
        console = console_mod.Console(
            console_mod.parse_args(['--plain', '--no-log', '--color', mode]))
        console.color = color
        return console._swatches(data, per_gate)

    ON, OFF = console_mod.Console.LED_ON, console_mod.Console.LED_OFF

    def test_lit_and_unlit_use_different_glyphs(self):
        got = self.swatches([(1., 0., 0., 0.), (0., 0., 0., 0.)], 1)
        self.assertEqual(got, '%s %s' % (self.ON, self.OFF))

    def test_one_led_per_gate_is_spaced_by_gate(self):
        self.assertEqual(self.swatches([(0., 0.5, 0., 0.)] * 4, 1),
                         ' '.join([self.ON] * 4))

    def test_several_leds_per_gate_run_together_within_the_gate(self):
        """
        ViViD is 28 exit LEDs over 4 gates. Ungrouped that was a 117-column row, and
        PinnedHeader.repaint writes header rows by absolute position without wrapping, so it
        soft-wrapped over the row beneath. Grouped it fits, and you can see the gates.
        """
        got = self.swatches([(0., 0., 1., 0.)] * 28, 7)
        self.assertEqual(got, ' '.join([self.ON * 7] * 4))
        # The width claim, separately: len() is the column count only because this call is
        # unpainted and a block is one column. 59 + the '  led Unit 1 exit    ' prefix and the
        # '  [gate_status]' suffix is 95, which fits the 100-column band; ungrouped 2-column
        # swatches were 83, i.e. a 117-column row.
        self.assertEqual(len(visible(got)), 59)

    def test_uneven_led_counts_define_the_gate_boundaries(self):
        got = self.swatches([(0., 0., 1., 0.)] * 6, [1, 2, 3])
        self.assertEqual(got, ' '.join([self.ON, self.ON * 2, self.ON * 3]))

    def test_a_whole_segment_in_one_group_has_no_gaps(self):
        """How status and logo arrive - neither is indexed by gate."""
        self.assertEqual(self.swatches([(1., 1., 1., 0.)] * 4, 4), self.ON * 4)

    def test_the_white_channel_counts_as_lit(self):
        """An RGBW chain lit only on W read as off while rgbw[:3] was dropping it."""
        self.assertEqual(self.swatches([(0., 0., 0., 1.)], 1), self.ON)

    def test_a_near_black_led_is_marked_dim_and_painted_visibly(self):
        """
        black_light (0.01,0,0.02) - an idle status segment under filament_color, and any
        black filament - is (3,0,5) of 255, which paints to xterm 16: blacker than the grey
        used for OFF. Lit has to be more visible than unlit, not less.
        """
        got = self.swatches([(0.01, 0., 0.02, 0.)], 1, color=True)
        self.assertIn(console_mod.Console.LED_DIM, got, 'a near-black LED must say it is dim')
        self.assertNotIn('\x1b[38;5;16m', got, 'still painted pure black')

    def test_a_bright_led_is_left_exactly_as_it_is(self):
        """The floor is for the bottom of the range only - it must not touch anything else."""
        # Each depth pinned: 'auto' would resolve through the runner's $COLORTERM,
        # and a truecolor terminal once turned this test red on CI-green code.
        for mode in ('256', 'truecolor'):
            with self.subTest(mode=mode):
                self.assertEqual(
                    self.swatches([(0.25, 0.25, 0.25, 0.)], 1, color=True, mode=mode),
                    console_mod.paint(self.ON, console_mod.fg(64, 64, 64, mode)[2:-1]))

    def test_a_lit_led_is_painted_in_its_own_colour(self):
        # As above: assert each depth rather than whichever one the ambient
        # $COLORTERM happens to pick, and cover the truecolor paint path too.
        for mode in ('256', 'truecolor'):
            with self.subTest(mode=mode):
                got = self.swatches([(1., 0., 0., 0.), (0., 0., 0., 0.)], 1,
                                    color=True, mode=mode)
                sgr = '2' if mode == 'truecolor' else '5'
                self.assertIn('\x1b[38;%s;' % sgr, got, 'the lit LED lost its colour')
                self.assertIn('\x1b[90m', got, 'the unlit LED should be grey')
                check_no_line_leaks(self, got)

    def test_a_degenerate_group_size_still_terminates(self):
        self.assertEqual(self.swatches([(0., 0., 0., 0.)] * 2, 0), self.OFF + ' ' + self.OFF)


class TestPagerView(unittest.TestCase):
    """LogPager.move() - all of the pager's arithmetic, with no terminal in sight."""

    move = staticmethod(console_mod.LogPager.move)

    def test_the_view_opens_at_the_live_tail(self):
        self.assertEqual(self.move(0, None, 100, 20), 0)

    def test_scrolling_stops_at_both_ends(self):
        self.assertEqual(self.move(0, 'down', 100, 20), 0, 'scrolled past the newest line')
        self.assertEqual(self.move(80, 'up', 100, 20), 80, 'scrolled past the oldest line')

    def test_a_page_is_a_screenful(self):
        self.assertEqual(self.move(0, 'pgup', 100, 20), 20)
        self.assertEqual(self.move(20, 'pgdn', 100, 20), 0)

    def test_home_and_end_go_to_the_extremes(self):
        self.assertEqual(self.move(5, 'home', 100, 20), 80)
        self.assertEqual(self.move(50, 'end', 100, 20), 0)

    def test_half_a_page_is_half_a_screenful(self):
        self.assertEqual(self.move(0, 'halfup', 100, 20), 10)
        self.assertEqual(self.move(10, 'halfdn', 100, 20), 0)
        self.assertEqual(self.move(0, 'halfup', 100, 1), 1, 'a one-row pane did not move')

    def test_a_buffer_shorter_than_the_screen_never_scrolls(self):
        for key in ('up', 'pgup', 'halfup', 'home'):
            self.assertEqual(self.move(0, key, 5, 20), 0, key)

    def test_an_opening_offset_is_clamped(self):
        self.assertEqual(self.move(9999, None, 100, 20), 80)


class TestPagerKeys(unittest.TestCase):
    """
    LogPager._read_key() over a pipe, so no tty is needed.

    Esc is both the prefix of every arrow key and the pager's own quit key, and nothing tells
    them apart except waiting - which is what the timeout is for and why it is tested.
    """

    def setUp(self):
        self.read_fd, self.write_fd = os.pipe()
        self.addCleanup(os.close, self.read_fd)
        self.pager = console_mod.LogPager(
            console_mod.Console(console_mod.parse_args([])))
        self.pager.ESC_WAIT = 0.05

    def _key(self, data):
        os.write(self.write_fd, data)
        stdin = mock.Mock()
        stdin.fileno.return_value = self.read_fd
        with mock.patch.object(sys, 'stdin', stdin):
            return self.pager._read_key()

    def test_the_arrow_keys_are_decoded(self):
        self.assertEqual(self._key(b'\x1b[A'), 'up')
        self.assertEqual(self._key(b'\x1bOB'), 'down')

    def test_a_modified_arrow_falls_back_to_its_final_byte(self):
        """Ctrl-Up is ESC[1;5A. Anything that ends in 'A' should still scroll up."""
        self.assertEqual(self._key(b'\x1b[1;5A'), 'up')

    def test_shift_arrows_page(self):
        """Shift-Up opens the pager where readline can bind it, so it carries on upwards."""
        self.assertEqual(self._key(b'\x1b[1;2A'), 'pgup')
        self.assertEqual(self._key(b'\x1b[1;2B'), 'pgdn')

    def test_the_vi_control_keys_page(self):
        """Ctrl-D is not quit in here: it is vi's half page down, beside Ctrl-U."""
        self.assertEqual(self._key(b'\x15'), 'halfup')
        self.assertEqual(self._key(b'\x04'), 'halfdn')
        self.assertEqual(self._key(b'\x02'), 'pgup')
        self.assertEqual(self._key(b'\x06'), 'pgdn')

    def test_paging_and_jump_keys_are_decoded(self):
        self.assertEqual(self._key(b'\x1b[5~'), 'pgup')
        self.assertEqual(self._key(b'\x1b[6~'), 'pgdn')
        self.assertEqual(self._key(b'\x1b[H'), 'home')
        self.assertEqual(self._key(b'\x1b[F'), 'end')

    def test_the_bare_keys_work_too(self):
        self.assertEqual(self._key(b'k'), 'up')
        self.assertEqual(self._key(b'G'), 'end')
        self.assertEqual(self._key(b'q'), 'quit')
        self.assertEqual(self._key(b'\x03'), 'quit')

    def test_a_bare_escape_quits_rather_than_hanging(self):
        self.assertEqual(self._key(b'\x1b'), 'quit')

    def test_an_unknown_sequence_is_ignored_rather_than_acted_on(self):
        self.assertIsNone(self._key(b'\x1b[99~'))

    def test_an_unknown_plain_key_does_nothing(self):
        self.assertIsNone(self._key(b'z'))


class TestPagerKeepsTheSimulatorRunning(unittest.TestCase):
    """
    The pager is modal for the keyboard only. The prompt's idle timer is disarmed while it is
    open, so it runs the same tick itself: a web UI is still answered, and what the simulator
    says goes to the end of the log instead of across the pane.
    """

    def _paging(self, lines=50):
        import collections
        with no_tty():
            console = console_mod.Console(console_mod.parse_args(['--live']))
        console.hh = mock.Mock()
        console.hh.reactor.monotonic.return_value = 1000.0
        console.hh.reactor._g_dispatch = None
        console.clock_epoch = 1000.0
        console.scrollback = collections.deque(maxlen=100)
        self.screen = io.StringIO()
        console.tee = console_mod.ScrollbackTee(self.screen, console.scrollback)
        console.tee.write(''.join('line %d\n' % i for i in range(lines)))
        self.screen.truncate(0)
        self.screen.seek(0)
        pager = console_mod.LogPager(console)
        pager.geometry = lambda: (1, 11, 80)        # a ten-row pane and its status bar
        pager._rows = pager._wrap(80)
        pager._seen = pager._log_mark()
        console._pager, console.tee.quiet = pager, True     # as run() leaves them
        return console, pager

    def test_the_tick_runs_away_from_the_prompt_while_the_pager_is_open(self):
        console, pager = self._paging()
        console.advance = mock.Mock()
        self.assertFalse(console._at_prompt)
        console._last_tick = time.monotonic() - 1.
        with mock.patch.object(console_mod, 'raw_stdout', lambda: self.screen):
            pager._service()
        console.advance.assert_called_once()

    def test_output_goes_to_the_end_of_the_log_and_not_over_the_pane(self):
        console, pager = self._paging()
        with mock.patch.object(sys, 'stdout', console.tee):
            console._reprint(lambda: print('said by the simulator'))
        self.assertEqual(self.screen.getvalue(), '', 'printed over the pager, prompt and all')
        self.assertEqual(console.scrollback[-1], 'said by the simulator')

    def test_a_view_at_the_end_follows_new_output(self):
        console, pager = self._paging()
        console.tee.write('new\n')
        with mock.patch.object(console_mod, 'raw_stdout', lambda: self.screen):
            pager.refresh()
        self.assertEqual(pager.offset, 0)
        self.assertIn('new', self.screen.getvalue())

    def test_a_view_scrolled_back_stays_on_the_rows_being_read(self):
        console, pager = self._paging()
        pager.offset = 20
        console.tee.write('new 1\nnew 2\n')
        with mock.patch.object(console_mod, 'raw_stdout', lambda: self.screen):
            pager.refresh()
        self.assertEqual(pager.offset, 22)
        self.assertIn('line 20', self.screen.getvalue())
        self.assertNotIn('new 1', self.screen.getvalue())

    def test_a_full_log_still_takes_new_lines(self):
        """len() of a full deque does not change, so the count of lines written is what tells."""
        console, pager = self._paging(lines=100)
        console.tee.write('new\n')
        with mock.patch.object(console_mod, 'raw_stdout', lambda: self.screen):
            pager.refresh()
        self.assertEqual(pager._rows[-1], 'new')

    def test_a_log_cleared_underneath_is_wrapped_afresh(self):
        console, pager = self._paging()
        console.scrollback.clear()
        console.tee.write('after the clear\n')
        with mock.patch.object(console_mod, 'raw_stdout', lambda: self.screen):
            pager.refresh()
        self.assertEqual(pager._rows, ['after the clear'])


class TestScrollBindings(unittest.TestCase):
    """
    The Shift-Up key binding.

    The two readline dialects are NOT interchangeable and the wrong one is worse than none:
    libedit ignores GNU's '"key": "macro"' form and inserts the tail of the escape sequence
    as literal text, so Shift-Up types ';2A' at the prompt.
    """

    def test_the_libedit_dialect_uses_bind_dash_s(self):
        lines = console_mod.scroll_binding_lines('editline')
        self.assertTrue(all(line.startswith('bind -s ') for line in lines), lines)

    def test_the_gnu_dialect_uses_the_colon_form(self):
        lines = console_mod.scroll_binding_lines('readline')
        self.assertTrue(all(line.startswith('"\\e') for line in lines), lines)
        self.assertNotIn('bind -s', ''.join(lines))

    def test_both_dialects_bracket_the_line_with_ctrl_a_and_ctrl_e(self):
        """\\001 and \\005 are what let a half-typed line survive as trailing arguments."""
        for backend in ('editline', 'readline'):
            for line in console_mod.scroll_binding_lines(backend):
                self.assertIn(r'\001/scroll ', line, backend)
                self.assertIn(r'\005\n', line, backend)

    def test_shift_up_is_bound_but_plain_up_is_not(self):
        """Plain Up must stay command history - that is the point of a modal pager."""
        joined = ''.join(console_mod.scroll_binding_lines('editline'))
        self.assertIn(r'\e[1;2A', joined)
        self.assertNotIn(r'"\e[A"', joined)

    def test_the_backend_falls_back_to_the_docstring(self):
        """readline.backend only exists on 3.13+, and `make console` picks its interpreter."""
        with mock.patch.object(console_mod, 'readline') as fake:
            fake.backend = None
            fake.__doc__ = 'Importing this module enables ... using libedit readline.'
            self.assertEqual(console_mod.readline_backend(), 'editline')
            fake.__doc__ = 'Importing this module enables ... using GNU readline.'
            self.assertEqual(console_mod.readline_backend(), 'readline')

    def test_nothing_is_bound_on_libedit(self):
        """
        Measured, not assumed: libedit delivers only the FIRST character of a macro
        immediately and holds the rest until the next input event, so Shift-Up would leave a
        lone '/' on the line and then corrupt whatever the user typed next. No key beats a
        key that does that.
        """
        console = console_mod.Console(console_mod.parse_args([]))
        with mock.patch.object(console_mod, 'readline') as fake:
            fake.backend = 'editline'
            self.assertFalse(console._install_scroll_bindings())
        fake.parse_and_bind.assert_not_called()

    def test_the_bindings_are_installed_on_gnu_readline(self):
        console = console_mod.Console(console_mod.parse_args([]))
        with mock.patch.object(console_mod, 'readline') as fake:
            fake.backend = 'readline'
            self.assertTrue(console._install_scroll_bindings())
        self.assertTrue(fake.parse_and_bind.called)

    def test_installing_the_bindings_never_raises(self):
        console = console_mod.Console(console_mod.parse_args([]))
        with mock.patch.object(console_mod, 'readline') as fake:
            fake.parse_and_bind.side_effect = RuntimeError('no such dialect')
            fake.backend = 'readline'
            self.assertFalse(console._install_scroll_bindings())


class TestTimestamps(unittest.TestCase):
    """
    /timestamp. The clock is the VIRTUAL one, so these can drive it with advance() rather
    than waiting - which is also the only reason the feature is worth having.
    """

    def _console(self):
        with no_tty():                              # pin the non-interactive defaults
            console = console_mod.Console(console_mod.parse_args(['--plain', '--no-log']))
        console.color = True
        console.wall_start = 1000000.0              # a fixed instant, so the text is stable
        console.clock_epoch = 1000.0
        console.hh = mock.Mock()
        console.hh.reactor.monotonic.return_value = 1000.0
        return console

    def _emit(self, console, text):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            console.emit(text)
        return buf.getvalue()

    def test_off_by_default_and_output_is_untouched(self):
        console = self._console()
        self.assertFalse(console.timestamps)
        self.assertEqual(self._emit(console, 'a\nb'), 'a\nb\n')

    def test_only_the_first_line_is_stamped_and_the_rest_line_up(self):
        console = self._console()
        console.timestamps = True
        rendered = visible(self._emit(console, 'first\nsecond\nthird'))
        head, second, third = rendered.rstrip('\n').split('\n')
        stamp = console.sim_time()
        self.assertTrue(head.startswith(stamp + ' '), head)
        # The indent has to equal the stamp's width or the block reads ragged
        self.assertEqual(second, ' ' * (len(stamp) + 1) + 'second')
        self.assertEqual(third, ' ' * (len(stamp) + 1) + 'third')

    def test_the_stamp_is_dimmed_and_leaks_no_colour(self):
        console = self._console()
        console.timestamps = True
        rendered = self._emit(console, 'a line')
        self.assertIn('\x1b[%sm' % console_mod.TIME_COLOUR, rendered)
        check_no_line_leaks(self, rendered)

    def test_a_blank_continuation_line_is_not_padded(self):
        """Padding an empty line only leaves trailing whitespace behind."""
        console = self._console()
        console.timestamps = True
        rendered = visible(self._emit(console, 'head\n\ntail'))
        self.assertEqual(rendered.rstrip('\n').split('\n')[1], '')

    def test_the_clock_follows_the_virtual_one_not_the_wall(self):
        """/advance an hour and the stamp moves an hour, however long you actually sat there."""
        console = self._console()
        before = console.sim_time()
        console.hh.reactor.monotonic.return_value = 1000.0 + 3600
        after = console.sim_time()
        self.assertNotEqual(before, after, 'the stamp ignored the virtual clock')
        self.assertEqual(
            time.strftime(console_mod.TIME_FORMAT, time.localtime(1000000.0 + 3600)), after)

    def test_the_stamp_is_a_fixed_width(self):
        """Continuation lines are indented by len(stamp), so it must not vary."""
        console = self._console()
        widths = set()
        for offset in (0, 3600, 7200, 3600 * 13):
            console.hh.reactor.monotonic.return_value = 1000.0 + offset
            widths.add(len(console.sim_time()))
        self.assertEqual(len(widths), 1, widths)

    def test_the_meta_command_toggles(self):
        console = self._console()
        with contextlib.redirect_stdout(io.StringIO()):
            console.meta('/timestamp')
            self.assertTrue(console.timestamps)
            console.meta('/timestamp')
            self.assertFalse(console.timestamps)
            console.meta('/timestamp on')
            self.assertTrue(console.timestamps)
            console.meta('/timestamp off')
            self.assertFalse(console.timestamps)


class TestLiveClock(unittest.TestCase):
    """
    Live mode - the clock running while you sit at the prompt.

    A signal and not a thread, and that is not a style choice: the reactor is greenlet-based
    and greenlets belong to the thread that created them, so pumping it from a worker dies
    with 'greenlet.error: Cannot switch to a different thread'. Everything here therefore
    checks main-thread behavior and the arm/disarm discipline that keeps a tick out of a
    dispatch.
    """

    def _console(self, argv=()):
        with no_tty():                              # pin the non-interactive defaults
            console = console_mod.Console(console_mod.parse_args(list(argv)))
        console.hh = mock.Mock()
        console.hh.reactor.monotonic.return_value = 1000.0
        # Explicitly None: a bare Mock attribute is truthy, and the tick reads _g_dispatch
        # to tell whether the reactor is mid-callback.
        console.hh.reactor._g_dispatch = None
        console.clock_epoch = 1000.0
        console._at_prompt = True                   # where a tick is allowed to run
        return console

    def test_both_default_off_when_not_interactive(self):
        """--script must stay byte-for-byte reproducible; a clock in the output cannot."""
        console = self._console()                   # _console() pins stdout to a pipe
        self.assertFalse(console.live)
        self.assertFalse(console.timestamps)

    def test_the_flags_override_the_default_either_way(self):
        self.assertTrue(self._console(['--live', '--timestamp']).live)
        self.assertTrue(self._console(['--live', '--timestamp']).timestamps)
        self.assertFalse(self._console(['--no-live']).live)
        self.assertFalse(self._console(['--no-timestamp']).timestamps)

    def test_a_real_prompt_turns_both_on(self):
        with mock.patch.object(sys, 'stdout', FakeTty()):
            console = console_mod.Console(console_mod.parse_args([]))
        self.assertTrue(console.live, 'live should default on at a terminal')
        self.assertTrue(console.timestamps)

    def test_script_mode_stays_off_even_on_a_terminal(self):
        with mock.patch.object(sys, 'stdout', FakeTty()):
            console = console_mod.Console(console_mod.parse_args(['--script', 'f.txt']))
        self.assertFalse(console.live)
        self.assertFalse(console.timestamps)

    def test_disarming_is_not_gated_on_the_flag(self):
        """
        _arm_tick(False) has to fire whatever self.live says, or /live off would clear the
        flag and leave the itimer running - a signal every second with nothing to catch it.
        """
        console = self._console(['--no-live'])
        with mock.patch('signal.setitimer') as setitimer:
            console._arm_tick(False)
        setitimer.assert_called_once()
        self.assertEqual(setitimer.call_args[0][1], 0, 'did not cancel the timer')

    def test_a_tick_does_nothing_when_live_is_off(self):
        console = self._console(['--no-live'])
        console.advance = mock.Mock()
        console._tick()
        console.advance.assert_not_called()

    def test_a_tick_delivered_late_does_not_run(self):
        """
        The race the _at_prompt flag exists for. setitimer(0) stops FUTURE signals, but one
        already taken by the C handler is still flagged and Python runs the Python-level
        handler at the next bytecode boundary - by then inside the command that just
        started, where advance() asserts 'called from inside a callback'.
        """
        console = self._console(['--live'])
        console._at_prompt = False                  # what interact() sets before dispatching
        console.advance = mock.Mock()
        console._tick()
        console.advance.assert_not_called()

    def test_a_tick_stays_out_of_a_live_dispatch(self):
        console = self._console(['--live'])
        console.hh.reactor._g_dispatch = object()   # the reactor is inside a callback
        console.advance = mock.Mock()
        console._tick()
        console.advance.assert_not_called()

    def test_a_tick_cannot_re_enter_itself(self):
        """Python runs a pending handler at the next bytecode boundary - including one
        inside the handler."""
        console = self._console(['--live'])
        console._ticking = True
        console.advance = mock.Mock()
        console._tick()
        console.advance.assert_not_called()

    def test_a_tick_advances_by_real_elapsed_time_and_is_capped(self):
        console = self._console(['--live'])
        console.advance = mock.Mock()
        with mock.patch.object(console_mod.time, 'monotonic', return_value=500.0):
            console._last_tick = 499.0
            console._tick()
        self.assertAlmostEqual(console.advance.call_args[0][0], 1.0, places=3)

        console.advance.reset_mock()
        with mock.patch.object(console_mod.time, 'monotonic', return_value=9999.0):
            console._last_tick = 0.0                # a slept laptop, or a SIGSTOP
            console._tick()
        self.assertEqual(console.advance.call_args[0][0], console_mod.LIVE_MAX_CATCHUP)

    def test_a_command_run_for_the_web_ui_is_not_counted_again_by_the_tick(self):
        console = self._console(['--live'])
        console.advance = mock.Mock()
        wall = [499.125]
        console._service_bridge = lambda: wall.__setitem__(0, wall[0] + 7.0)    # a paced MMU_LOAD
        with mock.patch.object(console_mod.time, 'monotonic', side_effect=lambda: wall[0]):
            console._last_tick = 499.0
            console._tick()
        self.assertAlmostEqual(console.advance.call_args[0][0], 0.125, places=3)
        self.assertAlmostEqual(console._last_tick, 506.125, places=3)

    def test_a_failing_tick_stops_the_clock_instead_of_repeating(self):
        console = self._console(['--live'])
        console.advance = mock.Mock(side_effect=RuntimeError('reactor went bang'))
        console._reprint = lambda fn: fn()
        with mock.patch('signal.setitimer'), contextlib.redirect_stdout(io.StringIO()) as buf:
            with mock.patch.object(console_mod.time, 'monotonic', return_value=500.0):
                console._last_tick = 499.0
                console._tick()
        self.assertFalse(console.live, 'a broken clock kept ticking')
        self.assertIn('reactor went bang', buf.getvalue())

    def test_the_meta_command_toggles_and_reports(self):
        console = self._console(['--live'])
        with mock.patch('signal.setitimer'), mock.patch('signal.signal'), \
                mock.patch.object(sys, 'stdout', FakeTty()), \
                mock.patch.object(sys, 'stdin', FakeTty()):
            console.meta('/live off')
            self.assertFalse(console.live)
            console.meta('/live')
            self.assertTrue(console.live)
            printed = sys.stdout.getvalue()
        self.assertIn('live clock off', printed)
        self.assertIn('live clock on', printed)

    def test_live_refuses_to_arm_off_a_terminal(self):
        """
        script() has no arm/disarm discipline, so a '/live on' in a command file would leave
        an itimer running and the next tick would land inside a dispatch.
        """
        console = self._console(['--live'])
        # no_tty() has to cover the CALL, not just construction: _arm_tick re-reads both
        # streams every time, which is exactly the discipline under test.
        with no_tty(), mock.patch('signal.setitimer') as setitimer, mock.patch('signal.signal'):
            self.assertFalse(console._arm_tick(True), 'armed a timer with no terminal')
        setitimer.assert_not_called()

    def test_live_says_so_when_it_cannot_arm(self):
        console = self._console(['--no-live'])
        with mock.patch('signal.setitimer'), contextlib.redirect_stdout(io.StringIO()) as buf:
            console.meta('/live on')
        self.assertFalse(console.live)
        self.assertIn('unavailable', buf.getvalue())


class TestSlicedAdvance(unittest.TestCase):
    """
    advance() has a per-call iteration cap and the LED effects animate at 24fps, so a single
    long call dies partway through the seventh virtual minute. Slicing gets there because
    the counter resets per call.
    """

    def _console(self):
        console = console_mod.Console(console_mod.parse_args([]))
        console.hh = mock.Mock()
        return console

    def test_a_short_advance_is_one_call(self):
        console = self._console()
        console.advance(5.0)
        console.hh.reactor.advance.assert_called_once_with(5.0)

    def test_a_long_advance_is_sliced_and_totals_correctly(self):
        console = self._console()
        console.advance(600.0)
        steps = [c[0][0] for c in console.hh.reactor.advance.call_args_list]
        self.assertGreater(len(steps), 1, 'not sliced - this is what used to raise')
        self.assertAlmostEqual(sum(steps), 600.0, places=6)
        self.assertLessEqual(max(steps), console_mod.ADVANCE_SLICE)

    def test_zero_and_negative_do_nothing(self):
        console = self._console()
        console.advance(0.)
        console.advance(-5.)
        console.hh.reactor.advance.assert_not_called()


class TestProfilePicker(unittest.TestCase):

    def profiles(self):
        return [
            SimpleNamespace(name='zeta', description='Last profile'),
            SimpleNamespace(name='ercf_vvd', description='Default profile'),
            SimpleNamespace(name='alpha', description='First profile'),
        ]

    def choose(self, answers):
        answers = iter(answers)
        return console_mod.choose_startup_profile(
            self.profiles(), input_fn=lambda _prompt: next(answers))

    def test_descriptions_fit_the_picker(self):
        for profile in profiles.CONSOLE_PROFILES:
            shown = profile.description + (' (default)' if profile.name == console_mod.DEFAULT_PROFILE else '')
            with self.subTest(profile=profile.name):
                self.assertLessEqual(len(shown), profiles.MAX_DESCRIPTION)

    def test_enter_chooses_the_default(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.choose(['']), 'ercf_vvd')

    def test_a_number_or_name_selects_a_profile(self):
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(self.choose(['2']), 'alpha')
            self.assertEqual(self.choose(['ZETA']), 'zeta')

    def test_invalid_choice_reprompts_with_guidance(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(self.choose(['99', 'alpha']), 'alpha')
        self.assertIn('Choose 1-3', out.getvalue())

    def test_noninteractive_omission_keeps_the_default(self):
        with no_tty(), mock.patch.object(console_mod, 'choose_startup_profile') as choose:
            args = console_mod.select_startup_profile(console_mod.parse_args([]))
        self.assertEqual(args.profile, 'ercf_vvd')
        choose.assert_not_called()

    def test_interactive_omission_opens_the_picker(self):
        with mock.patch.object(sys, 'stdin', FakeTty()), \
                mock.patch.object(sys, 'stdout', FakeTty()), \
                mock.patch.object(console_mod, 'choose_startup_profile', return_value='emu') as choose:
            args = console_mod.select_startup_profile(console_mod.parse_args([]))
        self.assertEqual(args.profile, 'emu')
        choose.assert_called_once_with()

    def test_explicit_profile_and_script_skip_the_picker(self):
        for argv in (['--profile', 'boxturtle'], ['--script', 'commands.txt']):
            with self.subTest(argv=argv), \
                    mock.patch.object(sys, 'stdin', FakeTty()), \
                    mock.patch.object(sys, 'stdout', FakeTty()), \
                    mock.patch.object(console_mod, 'choose_startup_profile') as choose:
                args = console_mod.select_startup_profile(console_mod.parse_args(argv))
            choose.assert_not_called()
            self.assertEqual(args.profile,
                             'boxturtle' if '--profile' in argv else 'ercf_vvd')


class TestHeaderGroups(unittest.TestCase):
    """
    header_groups() - shared by --header and /header so the two cannot drift. They used to
    parse the value separately, which is exactly how 'all' ends up working in one and not
    the other.
    """

    GROUPS = console_mod.Console.GROUPS

    def test_all_expands_to_every_group(self):
        self.assertEqual(console_mod.header_groups('all', self.GROUPS), list(self.GROUPS))

    def test_off_and_its_synonyms_are_empty(self):
        for text in ('off', 'none', '', '  ', None):
            self.assertEqual(console_mod.header_groups(text, self.GROUPS), [], repr(text))

    def test_case_does_not_matter(self):
        self.assertEqual(console_mod.header_groups('ALL', self.GROUPS), list(self.GROUPS))
        self.assertEqual(console_mod.header_groups('OFF', self.GROUPS), [])

    def test_a_list_is_kept_in_the_order_given(self):
        self.assertEqual(console_mod.header_groups('leds,machine', self.GROUPS),
                         ['leds', 'machine'])

    def test_an_unknown_group_is_rejected_and_says_so(self):
        with self.assertRaises(ValueError) as caught:
            console_mod.header_groups('machine,bogus', self.GROUPS)
        self.assertIn('bogus', str(caught.exception))
        self.assertIn('all/off', str(caught.exception))

    def test_the_flag_accepts_all_too(self):
        self.assertEqual(console_mod.parse_args(['--header', 'all']).header,
                         list(self.GROUPS))

    def test_the_meta_command_accepts_all(self):
        console = console_mod.Console(console_mod.parse_args(['--header', 'machine']))
        with contextlib.redirect_stdout(io.StringIO()):
            console.meta('/header all')
            self.assertEqual(console.args.header, list(self.GROUPS))
            console.meta('/header off')
            self.assertEqual(console.args.header, [])


class TestScrollArguments(unittest.TestCase):
    """parse_scroll_args() and the history tidy-up that follows the key macro."""

    def test_a_leading_integer_is_an_offset(self):
        self.assertEqual(console_mod.parse_scroll_args('50'), (50, ''))
        self.assertEqual(console_mod.parse_scroll_args(''), (0, ''))

    def test_the_rest_is_the_recovered_half_typed_line(self):
        self.assertEqual(console_mod.parse_scroll_args('MMU_SELECT GATE=1'),
                         (0, 'MMU_SELECT GATE=1'))
        self.assertEqual(console_mod.parse_scroll_args('50 MMU_SELECT'), (50, 'MMU_SELECT'))

    def test_the_scroll_line_is_dropped_and_the_typing_pushed_back(self):
        with mock.patch.object(console_mod, 'readline') as fake:
            fake.get_current_history_length.return_value = 4
            fake.get_history_item.return_value = '/scroll MMU_ST'
            console_mod.Console._recover_typed('MMU_ST')
        fake.remove_history_item.assert_called_once_with(3)
        fake.add_history.assert_called_once_with('MMU_ST')

    def test_a_hand_typed_scroll_leaves_an_unrelated_history_entry_alone(self):
        with mock.patch.object(console_mod, 'readline') as fake:
            fake.get_current_history_length.return_value = 4
            fake.get_history_item.return_value = 'MMU_STATUS'
            console_mod.Console._recover_typed('')
        fake.remove_history_item.assert_not_called()
        fake.add_history.assert_not_called()


class TestConsoleScript(unittest.TestCase):
    """
    End to end through main(), the same path the prompt uses.

    PINNED TO BOXTURTLE on purpose. These tests are about console MECHANICS - header groups,
    /sensor, /log - and they name specific sensors (mmu_entry_0) and issue unit-less commands
    (MMU_HOME). Both are properties of the machine, not of the console, so following whatever
    --profile happens to be the default made them fail the moment the default became a
    multi-unit ERCF+ViViD: it has no per-gate entry sensors on unit0, and MMU_HOME there
    requires a UNIT. The default profile gets its own coverage below instead.

    ALSO PINNED TO --no-sim-time, now purely because unpaced is faster. It used to be a finding:
    BoxTurtle and EMU are the two shipped profiles with per-gate entry sensors AND
    gate_autoload, and paced they PRELOADED TWICE:

        > MMU_PRELOAD GATE=1
        Preloading filament in gate 1...
        Preloading...
        Preloading filament in current gate...     <- nobody asked for this one
        Preloading...

    A preload crosses the entry sensor, so it raises an insert event, and with gate_autoload
    set HH answered by starting another preload. Unpaced it never surfaced, because the entry
    sensor's event_delay defers the insert by 0.5s and no virtual time ever passed. Paced, the
    deferred event landed mid-operation, so an MMU_LOAD (which preloads first when the gate is
    not already available) picked it up during the bowden move and logged "Operation not
    possible. Filament is loaded" - by then the machine WAS loaded.

    Fixed in __MMU_SENSOR_INSERT: an entry insert only means "the user pushed filament in"
    when mmu.action is ACTION_IDLE. During a preload, load or scan the MMU is driving filament
    across that sensor itself, so the event is logged and ignored. Both symptoms are gone
    with simulated time on; the pin stays for speed.
    """

    PROFILE = 'boxturtle'

    def _run(self, lines, extra_args=()):
        fd, path = tempfile.mkstemp(suffix='.txt')
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write('\n'.join(lines) + '\n')
        self.addCleanup(os.unlink, path)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            # --profile first so a caller can still override it in extra_args (argparse keeps
            # the last occurrence)
            # --no-sim-time: this class is about console MECHANICS on boxturtle, and boxturtle is
            # one of the two shipped profiles where a PACED load raises a spurious insert event
            # mid-operation (see the note on TestConsoleScript). Unpaced is also faster.
            rc = console_mod.main(['--profile', self.PROFILE, '--plain', '--no-sim-time',
                                   '--script', path] + list(extra_args))
        return rc, buf.getvalue()

    def _make_console(self, argv):
        """A booted Console on THIS class's profile, closed on teardown."""
        console = console_mod.Console(
            console_mod.parse_args(['--profile', self.PROFILE, '--no-sim-time'] + list(argv)))
        self.addCleanup(console.close)
        console.boot()
        return console

    def test_a_clean_session_runs_every_command_and_exits_zero(self):
        rc, out = self._run(['MMU_STATUS', 'MMU_HOME', 'MMU_CHANGE_TOOL TOOL=1',
                             '/advance 12'])
        self.assertEqual(rc, 0, out[-2000:])
        self.assertIn('Ready', out)                  # the bootup welcome
        self.assertIn('Happy Hare', out)             # MMU_STATUS banner
        self.assertIn('LOADED IN NOZZLE', out)       # the tool change really loaded
        self.assertNotIn('!!', out)

    def test_the_log_path_is_reported_and_tailable(self):
        root = tempfile.mkdtemp(prefix='hh-scriptlog-')
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        rc, out = self._run(['MMU_STATUS', '/log 3'],
                            ['--header', 'off', '--log-dir', root])
        self.assertEqual(rc, 0, out[-2000:])
        self.assertIn(os.path.join(root, 'mmu.log'), out)
        self.assertIn('| ', out, '/log printed no tail')

    def test_the_header_reports_state_and_follows_the_clock(self):
        rc, out = self._run(['/advance 5'], ['--header', 'machine'])
        self.assertEqual(rc, 0, out)
        self.assertIn('t=+', out)
        # /advance must move the virtual clock, which is otherwise frozen at the prompt
        stamps = [float(s) for s in __import__('re').findall(r't=\+([0-9.]+)s', out)]
        self.assertTrue(stamps and max(stamps) >= 5.0, stamps)

    def test_every_header_group_renders(self):
        rc, out = self._run(['MMU_STATUS'],
                            ['--header', ','.join(console_mod.Console.GROUPS)])
        self.assertEqual(rc, 0, out[-2000:])
        self.assertIn('gate 0', out)                 # filament group
        self.assertIn('mmu_entry_0=', out)           # sensors group

    def test_sensor_rows_have_no_v3_alias_duplicates(self):
        """
        status['sensors'] injects v3 aliases (mmu_pre_gate IS mmu_entry, mmu_gear IS
        mmu_exit, mmu_gate IS mmu_shared_exit), so iterating it shows phantom rows. The
        header must use get_sensor_states(all_sensors=True) instead.
        """
        rc, out = self._run(['MMU_STATUS'], ['--header', 'sensors'])
        self.assertEqual(rc, 0, out[-2000:])
        for phantom in ('mmu_pre_gate=', 'mmu_gear='):
            self.assertNotIn(phantom, out)

    def test_an_unknown_command_is_reported_rather_than_swallowed(self):
        rc, out = self._run(['NOT_A_REAL_COMMAND'], ['--header', 'off'])
        self.assertEqual(rc, 0, out)
        self.assertIn('no such command', out)

    def test_a_bad_parameter_does_not_end_the_session(self):
        rc, out = self._run(['MMU_TEST_MOVE MOVE=abc', 'MMU_STATUS'], ['--header', 'off'])
        self.assertIn('Unable to parse', out)
        self.assertIn('Happy Hare', out)             # the next command still ran
        self.assertEqual(rc, 1, 'a session that reported !! should exit non-zero')

    def test_a_bare_T_command_runs_the_shipped_toolchange_macro(self):
        rc, out = self._run(['T1'], ['--header', 'off'])
        self.assertEqual(rc, 0, out)
        self.assertIn('Tool T1 enabled', out)
        self.assertIn('Load of', out)
        self.assertNotIn('does not run macro bodies', out)
        self.assertNotIn('!!', out)

    def test_mmu_cold_pull_runs_its_macro_body(self):
        rc, out = self._run(
            ['MMU_COLD_PULL MATERIAL=PLA HOT_TEMP=180 COLD_TEMP=170 '
             'PULL_TEMP=175 MIN_EXTRUDE_TEMP=175 CLEAN_LENGTH=2'],
            ['--header', 'off'])
        self.assertEqual(rc, 0, out[-2000:])
        self.assertIn('Cold Pull based on PLA profile', out)
        self.assertIn('Heating extruder to 180', out)
        self.assertIn('>>>>> PULL NOW <<<<<', out)
        self.assertIn('Cold pull is successful', out)

    def test_mmu_cold_pull_rejects_an_unknown_material(self):
        rc, out = self._run(['MMU_COLD_PULL MATERIAL=WOOD'], ['--header', 'off'])
        self.assertEqual(rc, 1, out[-2000:])
        self.assertIn('Unknown material', out)

    def test_mmu_help_works(self):
        """
        MMU_HELP enumerates gcode.ready_gcode_handlers (mmu_help.py:155). The fake dispatch
        only had base_commands, so this used to fail with
        "'GCodeDispatch' object has no attribute 'ready_gcode_handlers'".
        """
        rc, out = self._run(['MMU_HELP'], ['--header', 'off'])
        self.assertEqual(rc, 0, out[-2000:])
        self.assertNotIn('ready_gcode_handlers', out)
        self.assertIn('Happy Hare MMU commands', out)
        self.assertIn('MMU_CHANGE_TOOL', out)

    def test_mmu_help_only_marks_actual_gcode_macros(self):
        rc, out = self._run(
            ['MMU_HELP ALL=1 INTERNAL=1'],
            ['--header', 'off', '--profile', 'nfc_per_gate'])
        self.assertEqual(rc, 0, out[-2000:])
        self.assertIn('MMU_RFID_INIT', out)
        self.assertNotIn('MMU_RFID_INIT²', out)
        self.assertIn('MMU_RFID_READ', out)
        self.assertNotIn('MMU_RFID_READ²', out)
        self.assertIn('MMU_COLD_PULL²', out)

    def test_mmu_help_keeps_directly_registered_commands_internal(self):
        args = ['--header', 'off', '--profile', 'nfc_per_gate']
        rc, out = self._run(['MMU_HELP'], args)
        self.assertEqual(rc, 0, out[-2000:])
        self.assertNotIn('MMU_RFID_INIT', out)
        self.assertNotIn('MMU_STEPPER_STATUS', out)
        self.assertIn('MMU_DUMP_VARS²', out)

        rc, out = self._run(['MMU_HELP INTERNAL=1'], args)
        self.assertEqual(rc, 0, out[-2000:])
        self.assertIn('MMU_RFID_INIT', out)
        self.assertIn('MMU_STEPPER_STATUS', out)

    def test_vars_reports_both_status_objects(self):
        rc, out = self._run(['/vars'], ['--header', 'off'])
        self.assertEqual(rc, 0, out[-2000:])
        self.assertIn('[mmu] live', out)
        self.assertIn('[mmu_machine]', out)
        self.assertIn('filament_pos', out)           # from mmu
        self.assertIn('num_units', out)              # from mmu_machine
        self.assertIn('selector_type', out)          # from its per-unit sub-dict

    def test_vars_can_select_one_object(self):
        rc, out = self._run(['/vars machine'], ['--header', 'off'])
        self.assertEqual(rc, 0, out)
        self.assertIn('[mmu_machine]', out)
        self.assertNotIn('[mmu] live', out)
        rc, out = self._run(['/vars mmu'], ['--header', 'off'])
        self.assertIn('[mmu] live', out)
        self.assertNotIn('[mmu_machine]', out)

    def test_vars_file_shows_the_sessions_own_mmu_vars_cfg(self):
        """
        The saved-variables file is real and per-session. Showing it is the answer to "does
        the harness even have an mmu_vars.cfg?" - it does, in a tempdir, discarded on exit.
        """
        rc, out = self._run(['/vars file'], ['--header', 'off'])
        self.assertEqual(rc, 0, out[-2000:])
        self.assertIn('mmu_vars.cfg', out)
        self.assertIn('[Variables]', out)
        self.assertIn('mmu__revision', out)

    def test_a_default_boot_does_not_warn_that_calibration_is_incomplete(self):
        """
        Calibration is seeded INSIDE boot(), before __MMU_BOOTUP runs. Seeding afterwards
        (which is what this used to do) left the banner warning about a machine that was
        calibrated a millisecond later.
        """
        rc, out = self._run(['MMU_STATUS'], ['--header', 'off'])
        self.assertEqual(rc, 0, out[-2000:])
        self.assertNotIn('Calibration steps are not complete', out)
        self.assertNotIn('not found in mmu_vars.cfg', out)

    def test_no_calibrate_boots_cold_so_the_warnings_are_real(self):
        """The counterpart: --no-calibrate is how you drive MMU_CALIBRATE_* for real."""
        rc, out = self._run(['MMU_STATUS'], ['--header', 'off', '--no-calibrate'])
        self.assertEqual(rc, 0, out[-2000:])
        self.assertIn('Calibration steps are not complete', out)

    def test_state_was_renamed_to_vars(self):
        rc, out = self._run(['/state'], ['--header', 'off'])
        self.assertIn('unknown meta-command /state', out)

    def test_sensor_can_be_disabled_so_happy_hare_ignores_it(self):
        rc, out = self._run(['/sensor mmu_entry_1 disable', '/sensor mmu_entry_1 enable'],
                            ['--header', 'off'])
        self.assertEqual(rc, 0, out[-1500:])
        self.assertIn('mmu_entry_1 disabled', out)
        self.assertIn('mmu_entry_1 enabled', out)

    def test_gate_map_empty_removes_filament_from_the_gate_sensors(self):
        console = self._make_console(['--no-log', '--plain', '--header', 'off'])
        hh = console.hh
        # Put this gate through every fitted sensor; other gates remain merely parked.
        hh.place_filament(0, position=800.)
        affected = [name for name in console.fil.sensor_names()
                    if console.fil.gate_of(name) == 0
                    # Buffer switches report stored slack/tension, not filament
                    # presence, and are intentionally not all true at once.
                    and not console.fil.models_sensor(name)]
        self.assertTrue(affected, 'profile has no modelled sensors for gate 0')
        self.assertTrue(all(hh.sensor(name).present for name in affected),
                        'precondition: filament did not cover every sensor')

        with contextlib.redirect_stdout(io.StringIO()):
            console.run_command('MMU_GATE_MAP GATE=0 AVAILABLE=0 QUIET=1')

        self.assertEqual(hh.mmu.gate_maps.gate_status[0], 0)
        self.assertTrue(all(not hh.sensor(name).present for name in affected),
                        'EMPTY left one or more gate-path sensors triggered')

    def test_gate_map_reset_restores_the_primed_filament_defaults(self):
        console = self._make_console(['--no-log', '--plain', '--header', 'off'])
        hh = console.hh
        maps = hh.mmu.gate_maps
        attrs = ('gate_filament_name', 'gate_material', 'gate_vendor', 'gate_color',
                 'gate_temperature', 'gate_speed_override', 'gate_spool_id',
                 'gate_spool_rfid')
        initial = {attr: getattr(maps, attr)[0] for attr in attrs}

        with contextlib.redirect_stdout(io.StringIO()):
            console.run_command('MMU_GATE_MAP GATE=0 AVAILABLE=0 QUIET=1')
            console.run_command('MMU_GATE_MAP GATE=0 RESET=1 QUIET=1')

        self.assertEqual({attr: getattr(maps, attr)[0] for attr in attrs}, initial)
        self.assertEqual(maps.gate_status[0], 0,
                         'RESET must not recreate filament removed from the simulator')

    def test_gate_map_available_parks_filament_through_the_entry_sensor(self):
        console = self._make_console(['--no-preload', '--no-log', '--plain',
                                      '--header', 'off'])
        hh = console.hh

        for available in (1, 2):
            with self.subTest(available=available):
                # Force a real status transition for both availability values.
                with contextlib.redirect_stdout(io.StringIO()):
                    console.run_command('MMU_GATE_MAP GATE=0 AVAILABLE=0 QUIET=1')
                    console.run_command(
                        'MMU_GATE_MAP GATE=0 AVAILABLE=%d QUIET=1' % available)
                self.assertEqual(hh.mmu.gate_maps.gate_status[0], available)
                self.assertTrue(hh.sensor('mmu_entry_0').present)
                self.assertFalse(hh.sensor('mmu_exit_0').present)

    def test_gate_map_unknown_does_not_move_filament_or_change_sensors(self):
        console = self._make_console(['--no-preload', '--no-log', '--plain',
                                      '--header', 'off'])
        hh = console.hh
        hh.place_filament(0, position=20.)
        before_tip = console.fil.tip[0]
        before_sensors = {name: hh.sensor(name).present for name in hh.sensors()}

        with contextlib.redirect_stdout(io.StringIO()):
            console.run_command('MMU_GATE_MAP GATE=0 AVAILABLE=-1 QUIET=1')

        self.assertEqual(hh.mmu.gate_maps.gate_status[0], -1)
        self.assertEqual(console.fil.tip[0], before_tip)
        self.assertEqual({name: hh.sensor(name).present for name in hh.sensors()},
                         before_sensors)

    def test_bulk_gate_map_status_update_does_not_move_filament(self):
        """Moonraker/UI MAP callbacks describe state; only AVAILABLE is a console action."""
        console = self._make_console(['--no-preload', '--no-log', '--plain',
                                      '--header', 'off'])
        hh = console.hh
        hh.place_filament(0, position=20.)
        before_tip = console.fil.tip[0]
        before_sensors = {name: hh.sensor(name).present for name in hh.sensors()}

        with contextlib.redirect_stdout(io.StringIO()):
            console.run_command(
                'MMU_GATE_MAP MAP="{0: {\'status\': 0, \'spool_id\': 5}}" '
                'FROM_SPOOLMAN=1 QUIET=1')

        self.assertEqual(hh.mmu.gate_maps.gate_status[0], 0,
                         'precondition: bulk callback did not change map status')
        self.assertEqual(console.fil.tip[0], before_tip)
        self.assertEqual({name: hh.sensor(name).present for name in hh.sensors()},
                         before_sensors)

    def test_gate_map_with_escaped_quotes_is_parsed_as_klipper_does(self):
        """A UI sends the map as JSON inside a quoted value, each inner quote backslash-escaped."""
        console = self._make_console(['--no-preload', '--no-log', '--plain',
                                      '--header', 'off'])
        hh = console.hh

        with contextlib.redirect_stdout(io.StringIO()):
            console.run_command(
                r'''MMU_GATE_MAP MAP="{0: {\"status\": 1, \"spool_id\": -1, '''
                r'''\"name\": \"Bob's \\\"PLA\\\"; #1\", \"material\": \"PLA+\"}}" QUIET=1''')

        self.assertEqual(hh.mmu.gate_maps.gate_filament_name[0], 'Bob\'s "PLA"; #1')
        self.assertEqual(hh.mmu.gate_maps.gate_material[0], 'PLA+')

    def test_extended_parameters_follow_klippers_shlex_rules(self):
        console = self._make_console(['--no-preload', '--no-log', '--plain',
                                      '--header', 'off'])
        parse = console.hh.gcode._parse

        self.assertEqual(parse("CMD A='x y' B=\"p;q\" C= D=1 ; E=2")[1],
                         {'A': 'x y', 'B': 'p;q', 'C': '', 'D': '1'})
        self.assertEqual(parse(r'CMD A="a \"b\" \\ c" B=2 # C=3')[1],
                         {'A': 'a "b" \\ c', 'B': '2'})
        with self.assertRaises(console.hh.gcode.error):
            parse('CMD A="unclosed')

    def test_a_disabled_sensor_reads_as_the_third_state(self):
        """Disabled is None, distinct from clear - the header must show it differently."""
        console = self._make_console(['--no-preload', '--no-log', '--plain', '--header', 'sensors'])
        # /sensor echoes the new state on stdout (console.py _meta_sensor), so the
        # meta() calls must be captured - a bare one leaks '  mmu_entry_1 disabled'
        # into the test runner's output. header_lines() returns rather than prints,
        # so the assertions stay outside the capture and keep their diagnostics.
        def quiet_meta(cmd):
            with contextlib.redirect_stdout(io.StringIO()):
                console.meta(cmd)

        self.assertIn('mmu_entry_1=0', '\n'.join(console.header_lines()))
        quiet_meta('/sensor mmu_entry_1 disable')
        self.assertIn('mmu_entry_1=-', '\n'.join(console.header_lines()))
        quiet_meta('/sensor mmu_entry_1 enable')
        self.assertIn('mmu_entry_1=0', '\n'.join(console.header_lines()))

    def test_sensor_rejects_a_bad_action(self):
        rc, out = self._run(['/sensor mmu_entry_1 sideways'], ['--header', 'off'])
        self.assertIn('unknown action', out)

    def test_clear_empties_the_log_history(self):
        console = self._make_console(['--no-preload', '--no-log', '--plain', '--header', 'off'])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            console.run_command('MMU_STATUS')
            console.scrollback.append('something to scroll back to')
            self.assertTrue(console.sink, 'nothing to clear')
            console.meta('/clear')
        self.assertEqual(console.sink, [], '/clear did not empty the log')
        # sink is raw MMU messages, scrollback is what the terminal showed. Two objects,
        # two purposes, and /clear has to empty both or the pager still holds the old log.
        self.assertEqual(list(console.scrollback), [], '/clear left the scrollback behind')

    def test_the_status_section_ends_in_a_heavy_rule(self):
        """The boundary between state and output has to be visually distinct from the top."""
        console = self._make_console(['--no-preload', '--no-log', '--header', 'machine'])
        block = console.header_block()
        self.assertIn('━', block[-1], 'no heavy rule closing the status section')
        self.assertNotIn('━', console.rule(), 'the light rule should not be heavy')
        self.assertIn('─', console.rule())

    def test_print_meta_command_makes_an_error_pause_instead_of_fail(self):
        console = self._make_console(['--no-log', '--header', 'off'])
        with contextlib.redirect_stdout(io.StringIO()):
            console.meta('/print start')
            self.assertTrue(console.hh.mmu.is_printing())
            console.run_command('MMU_PAUSE MSG="Gate 1 jammed"')
            self.assertTrue(console.hh.mmu.is_mmu_paused())
            console.meta('/print end')
        self.assertFalse(console.hh.mmu.is_printing())

    def test_serve_starts_the_web_ui_api_and_close_stops_it(self):
        console = self._make_console(['--no-log', '--header', 'off', '--serve', '0'])
        self.assertIsNotNone(console.bridge)
        port = console.bridge.port
        self.assertGreater(port, 0)
        # The pause dialog is a real macro body here, and its host commands go to the UI
        with contextlib.redirect_stdout(io.StringIO()):
            console.meta('/print start')
            console.run_command('MMU_PAUSE MSG="Gate 1 jammed"')
        sent = [e['message'] for e in console.bridge.gcode_store]
        self.assertIn('// action:prompt_show', sent)
        self.assertFalse([l for l in console.sink if l.startswith('action:prompt_')])
        console.close()
        with self.assertRaises(OSError):
            socket.create_connection(('127.0.0.1', port), timeout=1)

    def test_the_web_api_is_off_without_a_terminal_and_never_in_scripts(self):
        # Tests and pipes must not fight over a port, so it only defaults on at a terminal
        console = self._make_console(['--no-log', '--header', 'off'])
        self.assertIsNone(console.bridge)
        self.assertEqual(console.web_api_lines(), [])

    def test_no_serve_beats_serve_and_accepts_both_spellings(self):
        for flag in ('--no-serve', '--no_serve'):
            console = self._make_console(['--no-log', '--header', 'off', '--serve', '0', flag])
            self.assertIsNone(console.bridge, flag)

    def test_the_banner_says_where_to_point_mainsail(self):
        console = self._make_console(['--no-log', '--header', 'off', '--serve', '0'])
        port = console.bridge.port
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            console.banner()
            console.meta('/web')
        out = buf.getvalue()
        self.assertIn('host 127.0.0.1  port %d' % port, out)
        self.assertIn('--no-serve', out)
        self.assertIn('VUE_APP_PORT=%d' % port, out)
        self.assertIn('http://127.0.0.1:%d/sim/console/' % port, out)

    def test_web_command_is_printed_to_terminal_and_executed(self):
        console = self._make_console(['--no-log', '--no-serve', '--header', 'off'])
        output = io.StringIO()
        with contextlib.redirect_stdout(output), mock.patch.object(console, 'run_command') as run:
            console._run_for_bridge('MMU_STATUS\n\nMMU_HELP')
        self.assertIn('MMU_STATUS', output.getvalue())
        self.assertIn('MMU_HELP', output.getvalue())
        self.assertEqual([call.args[0] for call in run.call_args_list], ['MMU_STATUS', 'MMU_HELP'])

    def test_command_parse_errors_are_forwarded_to_web_console(self):
        console = self._make_console(['--no-log', '--header', 'off', '--serve', '0'])
        with contextlib.redirect_stdout(io.StringIO()):
            console._run_for_bridge('MMU_TEST_MOVE MOVE=banana')
        self.assertTrue(any(e['message'].startswith('!!') and 'banana' in e['message'] for e in console.bridge.gcode_store))

    def test_unknown_command_is_reported_to_web_console(self):
        console = self._make_console(['--no-log', '--header', 'off', '--serve', '0'])
        with contextlib.redirect_stdout(io.StringIO()):
            console._run_for_bridge('mmu_sensor')
        messages = [e['message'] for e in console.bridge.gcode_store]
        self.assertEqual(messages.count('Unknown command:"MMU_SENSOR"'), 1)

    def test_serve_host_is_forwarded_and_advertised(self):
        console = self._make_console(['--no-log', '--header', 'off', '--serve-host', '192.168.0.157'])
        with mock.patch('test.console.WebUiBridge') as bridge_type:
            bridge = bridge_type.return_value.start.return_value
            bridge.host, bridge.port = '192.168.0.157', 7125
            console._start_bridge(7125)
            self.assertEqual(bridge_type.call_args.kwargs['host'], '192.168.0.157')
            self.assertIn('http://192.168.0.157:7125/sim/console/', console.web_api_lines()[1])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                console._meta_web([])
            self.assertIn('VUE_APP_HOSTNAME=192.168.0.157', out.getvalue())
        console.bridge = None

    def test_default_web_port_is_7125(self):
        from test.console import API_PORT, parse_args
        self.assertEqual(parse_args([]).serve_host, '127.0.0.1')
        self.assertEqual(API_PORT, 7125)
        self.assertEqual(parse_args(['--serve']).serve, 7125)
        self.assertEqual(parse_args(['--serve', '8771']).serve, 8771)

    def test_a_resize_during_a_repaint_is_painted_afterwards_not_inside_it(self):
        from test.console import PinnedHeader
        console = self._make_console(['--no-log', '--header', 'machine'])
        header = PinnedHeader(console)
        header.active = True

        class Out:
            busy, resizes, flushes = False, 1, 0
            def write(self, text):
                pass
            def flush(self):
                if self.busy:
                    raise RuntimeError('reentrant call inside stdout')
                self.busy, self.flushes = True, self.flushes + 1
                try:
                    if self.resizes:
                        self.resizes -= 1
                        header._on_resize()         # the next SIGWINCH lands mid-flush
                finally:
                    self.busy = False

        out = Out()
        with mock.patch('test.console.raw_stdout', return_value=out):
            header._on_resize()
        self.assertGreaterEqual(out.flushes, 3)     # the interrupted paint finished, then one more ran

    def test_a_resize_repaints_the_log_and_the_prompt_as_well_as_the_header(self):
        from test.console import PinnedHeader
        console = self._make_console(['--no-log', '--header', 'machine'])
        console.pinned = header = PinnedHeader(console)
        header.active, console._at_prompt = True, True
        out = io.StringIO()
        with mock.patch('test.console.raw_stdout', return_value=out), mock.patch.object(sys.stdout, 'isatty', return_value=True), \
                mock.patch.object(console, 'redraw') as redraw:
            header._on_resize()
        redraw.assert_called_once_with()
        self.assertTrue(out.getvalue().endswith(console.prompt()))

    def test_gate_status_wraps_to_the_terminal_so_the_leds_keep_their_own_row(self):
        import os, re, shutil
        console = self._make_console(['--no-log', '--header', 'gates,leds'])
        with mock.patch.object(shutil, 'get_terminal_size', return_value=os.terminal_size((40, 24))):
            lines = console._hdr_gates(console._status())
        self.assertGreater(len(lines), 1)
        for line in lines:
            self.assertLessEqual(len(re.sub(r'\x1b\[[0-9;]*m', '', line)), 40, line)

    def test_a_taken_default_port_moves_to_a_free_one_and_says_so(self):
        taken = socket.socket()
        self.addCleanup(taken.close)
        taken.bind(('127.0.0.1', 0))
        taken.listen(1)
        port = taken.getsockname()[1]
        console = self._make_console(['--no-log', '--header', 'off'])
        self.addCleanup(console.close)
        console._start_bridge(port)
        self.assertNotIn(console.bridge.port, (port, 0))
        lines = console.web_api_lines()
        self.assertIn('Warning: port %d is in use' % port, lines[0])
        self.assertIn('http://127.0.0.1:%d/sim/console/' % console.bridge.port, '\n'.join(lines))

    def test_a_taken_named_port_warns_without_stopping_console_or_trying_another(self):
        taken = socket.socket()
        self.addCleanup(taken.close)
        taken.bind(('127.0.0.1', 0))
        taken.listen(1)
        port = taken.getsockname()[1]
        console = self._make_console(['--no-log', '--header', 'off'])
        console._start_bridge(port, explicit=True)
        self.assertIsNone(console.bridge)
        self.assertIn('Web API not started: port %d' % port, console.web_api_lines()[0])
        self.assertIn('Console remains available', console.web_api_lines()[0])

    def test_help_shows_how_to_choose_the_port_and_address(self):
        from test.console import parse_args
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            parse_args(['--help'])
        self.assertIn("make console ARGS='--profile boxturtle2_ercf --serve 7131 --serve-host 0.0.0.0'", out.getvalue())

    def test_meta_commands_do_not_crash(self):
        rc, out = self._run(['/help', '/help tag', '/filament', '/runout 0',
                             '/sensor mmu_entry_1 off', '/sensor mmu_exit_0 disable',
                             '/vars', '/clear', '/redraw', '/log 3', '/errors', '/scroll',
                             '/scroll 5', '/s', '/timestamp', '/timestamp off',
                             '/live on', '/live off', '/advance 600', '/badmeta'],
                            ['--header', 'off'])
        self.assertEqual(rc, 0, out[-2000:])
        self.assertIn('Screen and session', out)
        self.assertIn('unknown meta-command', out)

    def test_help_lists_every_meta_command(self):
        """
        /help IS the discovery surface - a command missing from it does not exist as far
        as anyone is concerned, and nothing else would catch that.
        """
        listed = {usage.split()[0].lstrip('/')
                  for usage, _, _ in console_mod.Console._help_entries()}
        implemented = ({name[len('_meta_'):] for name in dir(console_mod.Console)
                        if name.startswith('_meta_')}
                       | set(console_mod.Console.META_ALIASES))
        # An alias need not be advertised; a command must be
        self.assertEqual(implemented - listed - set(console_mod.Console.META_ALIASES),
                         set(), 'meta-command missing from /help')
        self.assertEqual(listed - implemented, set(), '/help lists a command that is gone')

    def test_an_install_directory_works_as_a_profile(self):
        root = tempfile.mkdtemp(prefix='hh-consoledir-')
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        make_install_tree(root)
        rc, out = self._run(['MMU_STATUS'], ['--profile', root, '--header', 'off'])
        self.assertEqual(rc, 0, out[-2000:])
        self.assertIn('Happy Hare', out)


class TestClosedConsoleIsFreed(unittest.TestCase):
    """A closed console must not keep its printer alive - TestTheDefaultProfile boots one per test"""

    def boot_and_close(self):
        console = console_mod.Console(
            console_mod.parse_args(['--plain', '--no-log', '--header', 'off']))
        try:
            console.boot()
            for command in ('MMU_SELECT GATE=%d' % (console.hh.mmu.num_gates - 1), 'MMU_LOAD', 'MMU_UNLOAD'):
                console._dispatch(command)
            return weakref.ref(console.hh.printer)
        finally:
            console.close()

    def test_printer_is_freed(self):
        first = self.boot_and_close()
        # NFC readers are registered by name, so only the latest printer may stay reachable
        self.boot_and_close()
        gc.collect()
        self.assertIsNone(first())


class TestTheDefaultProfile(unittest.TestCase):
    """
    Whatever `make console` boots with NO arguments, which is the way almost everyone runs it.

    Deliberately does not name the profile: the point is that the DEFAULT works, so this keeps
    holding if the default changes again. TestConsoleScript pins boxturtle precisely so that
    this class is the only one asserting on the default.
    """

    def setUp(self):
        # No --profile: take whatever the default is
        self.console = console_mod.Console(
            console_mod.parse_args(['--plain', '--no-log', '--header', 'off']))
        self.addCleanup(self.console.close)
        self.console.boot()

    def test_it_boots_cleanly(self):
        self.assertTrue(self.console.hh.fired('mmu:bootup'))
        self.assertEqual(self.console.hh.errors, [])

    def test_ercf_filament_line_does_not_show_a_sync_feedback_buffer(self):
        """The default multi-unit fixture must reflect which unit actually owns a buffer."""
        mmu = self.console.hh.mmu
        self.assertEqual(mmu.mmu_unit(0).name, 'unit0')
        self.assertFalse(mmu.mmu_unit(0).has_buffer(), 'ERCF fixture gained a phantom buffer')
        mmu.gate_selected = 0
        ercf_line = mmu.get_filament_position_string()
        self.assertNotIn(' [   ] ', ercf_line)

        self.assertTrue(mmu.mmu_unit(9).has_buffer(), 'ViViD fixture lost its real buffer')
        mmu.gate_selected = 9
        vivid_line = mmu.get_filament_position_string()
        self.assertIn(' [   ] ', vivid_line)

    def test_it_moves_filament_on_the_last_gate(self):
        """
        The LAST gate, so a multi-unit default is exercised on its final unit - the case that
        needs contiguous gate numbering, per-unit selector homing and per-unit calibration all
        to be right at once. On a single-unit default it is simply the last gate.

        A load and unload rather than a bare boot, because "the default boots" was never the
        weak claim; "the default can do the thing the console exists for" was. boot() has
        already preloaded every gate and prepared the selectors.
        """
        hh = self.console.hh
        last = hh.mmu.num_gates - 1
        hh.errors.clear()
        for command in ('MMU_SELECT GATE=%d' % last, 'MMU_LOAD', 'MMU_UNLOAD'):
            self.console._dispatch(command)
            self.assertEqual(hh.errors, [], 'failed on %r' % command)
        self.assertEqual(hh.mmu.filament_pos, 0, 'did not end up unloaded')

    def test_every_gate_starts_with_plausible_filament(self):
        """
        A fresh machine reports "Unknown | 200C | Unknown" on every gate, which makes anything
        that presents filament attributes - the gate table, the LED filament_color effect, the
        Spoolman paths - impossible to eyeball. Priming gives each gate real-looking metadata.
        """
        hh = self.console.hh
        maps = hh.mmu.gate_maps
        num_gates = hh.mmu.num_gates
        low, high = hh.FILAMENT_TEMP_RANGE
        self.assertEqual(len(self.console.hh.primed), num_gates)
        for gate in range(num_gates):
            with self.subTest(gate=gate):
                self.assertIn(maps.gate_vendor[gate], hh.FILAMENT_VENDORS)
                self.assertIn(maps.gate_material[gate], hh.FILAMENT_MATERIALS)
                self.assertTrue(maps.gate_color[gate], 'no colour on gate %d' % gate)
                self.assertTrue(low <= maps.gate_temperature[gate] <= high,
                                maps.gate_temperature[gate])
                # The name is a product name and HH renders it next to the vendor, so it
                # must not repeat it ("Prusa | Prusa PLA")
                self.assertNotIn(maps.gate_vendor[gate], maps.gate_filament_name[gate])

    def test_the_bootup_banner_shows_a_homed_machine_with_a_gate_selected(self):
        """
        __MMU_BOOTUP renders the selector row and the filament row, so homing after boot()
        returned left the banner reporting 'Selct: XXXX' and tool 'T?' about a machine a later
        MMU_STATUS described as homed with a gate selected.

        The two rows are read out of the banner rather than off the objects, because the
        complaint was about what the banner SAYS.
        """
        joined = '\n'.join(self.console.startup_output)
        selct = next(l for l in joined.split('\n') if l.startswith('Selct:'))
        self.assertNotIn('X', selct, 'the selector reads as unhomed at bootup')
        self.assertNotIn('[T?]', joined, 'bootup rendered an unknown tool')

    def test_selected_available_gate_has_a_filament_triangle(self):
        """An available gate keeps its tip marker even while filament is parked at the gate."""
        from extras.mmu.mmu_constants import GATE_AVAILABLE, UI_SOLID_TRIANGLE

        mmu = self.console.hh.mmu
        self.assertEqual(mmu.filament_pos, 0, 'precondition: filament is parked at the gate')
        self.assertGreaterEqual(mmu.gate_status[mmu.gate_selected], GATE_AVAILABLE)
        selct = next(
            line for line in mmu._mmu_visual_to_string().split('\n')
            if line.startswith('Selct:')
        )
        self.assertIn(UI_SOLID_TRIANGLE, selct)

    def test_unknown_gate_keeps_its_colored_swatch_and_selector_triangle(self):
        """Unknown describes availability, so it must not hide known filament color."""
        from extras.mmu.mmu_constants import GATE_UNKNOWN, UI_SOLID_SQUARE, UI_SOLID_TRIANGLE

        mmu = self.console.hh.mmu
        gate = mmu.gate_selected
        mmu.gate_status[gate] = GATE_UNKNOWN
        mmu.gate_color[gate] = 'ff0000'
        square = '{{ff0000}}%s{{}}' % UI_SOLID_SQUARE
        triangle = '{{ff0000}}%s{{}}' % UI_SOLID_TRIANGLE

        visual = mmu._mmu_visual_to_string().split('\n')
        avail = next(line for line in visual if line.startswith('Avail:'))
        selct = next(line for line in visual if line.startswith('Selct:'))
        self.assertIn('|%s?%s|' % (square, square), avail)
        self.assertIn('|\\%s/|' % triangle, selct)

        gate_row = mmu.gate_maps.gate_map_to_string().splitlines()[gate + 2]
        self.assertIn('(%s?%s)' % (square, square), gate_row)

    def test_gate_without_color_renders_the_webui_grey(self):
        from extras.mmu.mmu_constants import UNKNOWN_FILAMENT_COLOR, UI_SOLID_SQUARE

        mmu = self.console.hh.mmu
        gate = mmu.gate_selected
        mmu.gate_color[gate] = ''
        grey = '{{%s}}' % UNKNOWN_FILAMENT_COLOR.lstrip('#').lower()
        square = '%s%s{{}}' % (grey, UI_SOLID_SQUARE)

        gate_row = mmu.gate_maps.gate_map_to_string().splitlines()[gate + 2]
        self.assertIn('(%s' % square, gate_row)
        self.assertIn(grey, mmu.get_filament_position_string())

    def test_residual_of_unknown_color_is_stored_empty_and_renders_the_webui_grey(self):
        from extras.mmu.mmu_constants import UNKNOWN_FILAMENT_COLOR, VARS_MMU_FILAMENT_REMAINING_COLOR

        mmu = self.console.hh.mmu
        mmu.gate_color[mmu.gate_selected] = 'ff0000'
        wrapper = mmu.mmu_unit().extruder_wrapper
        wrapper.set_filament_cut_fragment(5.)
        self.assertEqual(wrapper.filament_remaining_color, '')
        # The legacy saved variable keeps the grey for UIs that do not yet read empty as unknown
        saved = wrapper.var_manager.get
        self.assertEqual(saved(VARS_MMU_FILAMENT_REMAINING_COLOR, None, wrapper.name), '')
        self.assertEqual(saved(VARS_MMU_FILAMENT_REMAINING_COLOR, None), UNKNOWN_FILAMENT_COLOR)
        self.assertIn('{{%s}}' % UNKNOWN_FILAMENT_COLOR.lstrip('#').lower(), mmu.get_filament_position_string())

    def test_the_homing_chatter_stays_out_of_the_banner(self):
        """
        Homing has to precede bootup, but "Homing unit 0... / Homed" is setup rather than
        bootup output - and startup_output prints under the welcome, so leaving it in put three
        lines of it above the rabbit.
        """
        joined = '\n'.join(self.console.startup_output)
        self.assertNotIn('Homing unit ', joined)
        self.assertIn('Ready', joined, 'the welcome should still be there')

    def test_the_bootup_banner_already_shows_the_primed_map(self):
        """
        __MMU_BOOTUP prints the gate/filament table, so priming has to happen BEFORE it.
        Priming afterwards left the banner showing "Unknown" on every gate while a later
        MMU_STATUS showed the real thing - the same class of bug as the stale calibration
        warnings, and fixed the same way.
        """
        joined = ' '.join(self.console.startup_output)
        self.assertIn('Ready', joined, 'precondition: this is the bootup output')
        self.assertNotIn('Unknown', joined)

    def test_an_interactive_start_picks_its_own_seed_and_a_script_or_given_seed_does_not(self):
        parse = console_mod.parse_args
        self.assertGreater(console_mod.startup_seed(parse(['--no-log'])), 0)
        self.assertIsNone(console_mod.startup_seed(parse(['--no-log', '--script', 'x'])))
        self.assertEqual(console_mod.startup_seed(parse(['--no-log', '--seed', '7'])), 7)

    def test_preloads_park_behind_the_encoder_on_a_machine_with_two_encoders(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'ercf_quattrobox', '--no-serve', '--no-moonraker', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()
        self.assertLess(max(console.fil.tip[:8]), console.fil.layout['mmu_encoder'])
        self.assertFalse(console.hh.sensors()['unit0:mmu_shared_exit'].runout_helper.filament_present)

    def test_a_seeded_start_leaves_the_spent_spool_empty_and_bootup_corrects_what_its_sensors_can(self):
        from test.hh.filament import TIP_ABSENT
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'boxturtle', '--seed', '5', '--no-serve', '--no-log', '--plain']))
        self.addCleanup(console.close)
        console.boot()
        mmu = console.hh.mmu
        self.assertEqual(mmu.gate_remaining_weight[1], 0)
        self.assertEqual(mmu.gate_status[1], 0)
        self.assertEqual(console.fil.tip[1], TIP_ABSENT)
        # Every BoxTurtle gate has an exit sensor, so bootup resolves the gates seeded unknown
        self.assertIn(console._weathered_gate_status().count(-1), (1, 2))
        self.assertEqual(list(mmu.gate_status).count(-1), 0)
        table = next(m for m in console.startup_output if 'Avail: ' in m)
        self.assertIn(' - ', table.split('Avail: ')[1].split('\n')[0].replace('\xa0', ' '))
        self.assertEqual(self.console.hh.mmu.gate_status.count(1), self.console.hh.mmu.num_gates)  # No seed: untouched

    def test_priming_is_reproducible_and_varied(self):
        """
        Seeded on purpose: the point is data that LOOKS real, not data that changes every run.
        Varied across gates, identical across runs with the same seed.
        """
        first = self.console.hh.prime_gate_map(seed=7)
        second = self.console.hh.prime_gate_map(seed=7)
        self.assertEqual(first, second, 'same seed produced different data')
        self.assertGreater(len({(a['vendor'], a['material']) for a in first.values()}), 1,
                           'every gate got the same filament')
        mmu = self.console.hh.mmu
        self.assertEqual(mmu.gate_initial_weight[:-1], [1000] * (mmu.num_gates - 1))
        self.assertEqual(mmu.gate_remaining_weight[1], 0)
        self.assertEqual(mmu.gate_remaining_weight[6], 2)
        self.assertEqual(mmu.gate_remaining_weight[-1], -1)
        self.assertEqual(mmu.gate_initial_weight[-1], -1)
        weights = list(mmu.gate_remaining_weight)
        occupancy = list(mmu.gate_status)
        self.console.hh.prime_gate_map(seed=7)
        self.assertEqual(mmu.gate_remaining_weight, weights)
        self.assertEqual(mmu.gate_status, occupancy)

    def test_pacing_makes_an_operation_take_virtual_time(self):
        """
        At pace 0 a whole MMU_LOAD completes without the clock moving, so nothing time-driven
        is observable - the LED effect never reaches a second frame and every action transition
        lands in the same instant. Pacing spends each move's real duration in virtual time.
        """
        hh = self.console.hh
        self.assertEqual(hh.pacing_wall, 0., 'the suite must never sleep')
        hh.set_pacing(0.)                           # the console default is 1; measure from 0
        gate = hh.mmu.num_gates - 1
        self.console._dispatch('MMU_SELECT GATE=%d' % gate)

        before = hh.reactor.monotonic()
        self.console._dispatch('MMU_LOAD')
        instant = hh.reactor.monotonic() - before
        self.console._dispatch('MMU_UNLOAD')

        hh.set_pacing(1.)
        self.addCleanup(hh.set_pacing, 0.)
        before = hh.reactor.monotonic()
        self.console._dispatch('MMU_LOAD')
        paced = hh.reactor.monotonic() - before

        self.assertAlmostEqual(instant, 0., places=3, msg='pace 0 should not move the clock')
        self.assertGreater(paced, 1., 'pacing did not spend virtual time')

        # AND THE OPERATION MUST STILL HAVE WORKED. Pacing runs timers between moves, which is
        # the same hazard reactor-level dispatch hit: it left every gate GATE_EMPTY instead of
        # GATE_AVAILABLE, silently, with no error (see Console._dispatch). So assert the
        # OUTCOME - an empty error list was measurably not enough to catch that.
        from extras.mmu.mmu_constants import FILAMENT_POS_LOADED, FILAMENT_POS_UNLOADED
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.console._dispatch('MMU_UNLOAD')
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_UNLOADED)
        self.assertNotIn(0, hh.mmu.gate_maps.gate_status, 'a gate went EMPTY during a paced run')
        self.assertEqual(hh.errors, [])

    def test_a_paced_move_holds_real_time_for_as_long_as_it_takes(self):
        """
        The work done between a move's slices (status pushes, the repaint) is part of the time
        the move takes. Sleeping each slice's full share on top of it ran the simulator slower
        than the machine: a quarter of a second of travel took 0.28s.
        """
        import sys
        hh = self.console.hh
        mq = hh.printer.lookup_object('motion_queuing')
        module = sys.modules[type(mq).__module__]

        class Clock:
            now = 100.
            def monotonic(self):
                return self.now
            def sleep(self, seconds):
                self.now += seconds
        clock = Clock()
        self.addCleanup(setattr, module, 'time', module.time)
        module.time = clock
        observer = getattr(hh.printer, 'harness_pace_observer', None)
        self.addCleanup(setattr, hh.printer, 'harness_pace_observer', observer)
        hh.printer.harness_pace_observer = lambda: clock.sleep(0.02)   # work that takes time
        self.addCleanup(hh.set_pacing, 0., wall=0.)
        hh.set_pacing(1., wall=1.)

        for _ in mq.pace_move(1., 2.):
            pass
        self.assertAlmostEqual(clock.now - 100., 1., delta=0.03)

    def test_output_is_stamped_when_happy_hare_said_it(self):
        """
        _drain() runs AFTER a command returns, so stamping there gave every line of an
        operation the same reading - the clock as it stood at the END. Under /realtime a load
        reported eight identical stamps while the clock had moved 11 seconds, which hid the
        very progression /timestamp exists to show.
        """
        hh = self.console.hh
        hh.set_pacing(1.)
        self.addCleanup(hh.set_pacing, 0.)
        gate = hh.mmu.num_gates - 1
        self.console._dispatch('MMU_SELECT GATE=%d' % gate)

        mark = len(self.console.sink)
        self.console._dispatch('MMU_LOAD')
        stamps = self.console.sink_stamp[mark:]
        self.assertGreater(len(stamps), 2, 'expected several lines from a load')
        self.assertGreater(len(set(stamps)), 1,
                           'every line of a paced load carried the same timestamp')
        self.assertEqual(stamps, sorted(stamps), 'stamps must not go backwards')
        self.assertEqual(len(self.console.sink), len(self.console.sink_stamp),
                         'the two lists are indexed in lockstep')

    def test_output_is_printed_while_the_command_is_still_running(self):
        """
        Streaming, not buffering. Output used to be held until the command returned, so a paced
        load printed a dozen correct-looking timestamps all in one burst - the timings said the
        operation took 11 seconds and the screen said it took none.

        Asserting on WHEN emit() is called, by recording the clock at each call: more than one
        distinct reading is only possible if lines went out mid-command.
        """
        hh = self.console.hh
        hh.set_pacing(1.)
        self.addCleanup(hh.set_pacing, 0.)
        gate = hh.mmu.num_gates - 1
        self.console._dispatch('MMU_SELECT GATE=%d' % gate)

        clocks = []
        original = self.console.emit
        self.console.emit = lambda text, stamp=None: clocks.append(hh.reactor.monotonic())
        self.addCleanup(setattr, self.console, 'emit', original)

        self.console.run_command('MMU_LOAD')
        self.assertGreater(len(clocks), 2, 'expected several lines from a load')
        self.assertGreater(len(set(clocks)), 1,
                           'every line was printed at the same instant - still buffering')

    def test_clearing_the_sink_clears_the_stamps_with_it(self):
        """Out of step and _drain() would stamp lines with another line's clock."""
        self.assertEqual(len(self.console.sink), len(self.console.sink_stamp))
        self.console._dispatch('MMU_STATUS')
        self.assertEqual(len(self.console.sink), len(self.console.sink_stamp))
        self.console._clear_sink()
        self.assertEqual(self.console.sink, [])
        self.assertEqual(self.console.sink_stamp, [])

    def test_the_header_reports_how_fast_moves_are_shown(self):
        """
        Next to the clock, because that is the field it explains: t= moves by a move's whole
        duration however fast it is shown. Absent where moves take no simulated time.
        """
        console, hh = self.console, self.console.hh
        console.args.header = ['machine']
        self.addCleanup(console._set_realtime, console.args.realtime)

        for factor, shown in ((1., 'realtime=x1'), (0.1, 'realtime=x10'), (0., 'realtime=instant')):
            console._set_realtime(factor)
            self.assertIn(shown, '\n'.join(console.header_lines()))
        hh.set_pacing(0.)
        self.assertNotIn('realtime', '\n'.join(console.header_lines()))

    def test_realtime_scales_the_wait_and_not_the_simulated_time(self):
        """A 10s move is 10s on the simulator's clock at any speed; only the real wait changes."""
        console, hh = self.console, self.console.hh
        mq = hh.printer.lookup_object('motion_queuing')
        module = sys.modules[type(mq).__module__]

        class Clock:
            now = slept = 0.
            def monotonic(self):
                return self.now
            def sleep(self, seconds):
                self.now += seconds
                self.slept += seconds
        self.addCleanup(console._apply_realtime)            # Last, once the rest is as it was
        self.addCleanup(setattr, module, 'time', module.time)
        self.addCleanup(setattr, console.args, 'wall', console.args.wall)
        self.addCleanup(setattr, console.args, 'realtime', console.args.realtime)
        console.args.wall = True

        for factor, waited, slices in ((1., 10., 200), (0.1, 1., 20), (0., 0., 1)):
            module.time = clock = Clock()
            mq.pace_deadline = None
            console._set_realtime(factor)
            before = hh.reactor.monotonic()
            steps = list(mq.pace_move(10., 5.))
            self.assertAlmostEqual(hh.reactor.monotonic() - before, 10.)
            self.assertAlmostEqual(clock.slept, waited)
            self.assertEqual(len(steps), slices)

    def test_a_paced_preload_still_marks_the_gate_available(self):
        """
        The specific silent failure reactor dispatch caused. Preload is the most timer-sensitive
        path in the harness - HH's own tail concludes the gate is not loaded if the entry sensor
        is still triggered afterwards - so it is the one to pin.
        """
        hh = self.console.hh
        hh.set_pacing(1.)
        self.addCleanup(hh.set_pacing, 0.)
        hh.place_filament(0, position=console_mod.TIP_AT_GATE)
        self.console._dispatch('MMU_PRELOAD GATE=0')
        self.assertNotEqual(hh.mmu.gate_maps.gate_status[0], 0,
                            'paced preload left the gate EMPTY')
        self.assertEqual(hh.errors, [])

    def test_a_paced_move_is_walked_rather_than_jumped(self):
        """
        A single long move used to do one advance() and one sleep(), so it FROZE for the whole
        of it - no LED frames, no repaint, no intermediate position. A load looked like three
        blocks with nothing happening in between.

        Each move is now walked in slices, the model and the clock advancing together, so the
        filament genuinely travels and there are hundreds of repaint opportunities.
        """
        hh = self.console.hh
        gate = hh.mmu.num_gates - 1
        self.console._dispatch('MMU_SELECT GATE=%d' % gate)

        seen = []
        hh.printer.harness_pace_observer = lambda: seen.append(round(self.console.fil.tip[gate], 2))
        self.addCleanup(setattr, hh.printer, 'harness_pace_observer', None)
        hh.set_pacing(1.)
        self.addCleanup(hh.set_pacing, 0.)
        self.console._dispatch('MMU_LOAD')

        self.assertGreater(len(seen), 50, 'a whole load produced only a handful of updates')
        self.assertGreater(len(set(seen)), 50, 'the filament did not move between updates')
        # The load ends retracted to reduce ooze, and that toolhead move is walked too
        fed = seen[:seen.index(max(seen)) + 1]
        self.assertEqual(fed, sorted(fed), 'a load should only feed filament forwards until its final retraction')
        self.assertLess(max(seen) - seen[-1], 5.)

    def test_gate9_compression_rises_only_during_forced_extruder_home(self):
        """ViViD's buffer must stay uncompressed throughout its Bowden move."""
        from extras.mmu.mmu_constants import (
            FILAMENT_POS_HOMED_ENTRY,
            FILAMENT_POS_HOMED_EXTRUDER,
            FILAMENT_POS_LOADED,
        )
        console = self.console
        hh = console.hh
        hh.set_pacing(1.)
        # The shared toolhead sensor now disables extruder homing by default. Opt in
        # explicitly so this test continues to exercise ViViD's compression-home path.
        hh.run_gcode(
            'MMU_TEST_CONFIG UNIT=1 QUIET=1 '
            'extruder_force_homing=1 '
            'extruder_homing_endstop=filament_compression'
        )
        compression = hh.sensor('unit1:filament_compression')
        previous = [compression.present]
        rising_reasons = []
        filament_states = []

        def observe(gate, delta, start_tip, start_tail):
            if gate != 9:
                return
            present = compression.present
            if present and not previous[0]:
                rising_reasons.append(console.fil.history[-1][2])
            previous[0] = present

        console.fil.observers.append(observe)
        hh.run_gcode('MMU_SELECT GATE=9')
        original_set_state = hh.mmu.set_filament_pos_state

        def record_state(state, silent=False):
            filament_states.append(state)
            return original_set_state(state, silent=silent)

        hh.mmu.set_filament_pos_state = record_state
        self.addCleanup(setattr, hh.mmu, 'set_filament_pos_state', original_set_state)
        hh.run_gcode('MMU_LOAD')

        self.assertEqual(rising_reasons,
                         ['homing -> unit1:filament_compression'])
        self.assertNotIn(FILAMENT_POS_HOMED_ENTRY, filament_states,
                         'compression homing must not masquerade as entry-sensor homing')
        self.assertIn(FILAMENT_POS_HOMED_EXTRUDER, filament_states)
        self.assertEqual(hh.mmu.filament_pos, FILAMENT_POS_LOADED)
        self.assertEqual(hh.errors, [])

    def test_pacing_does_not_change_where_the_filament_ends_up(self):
        """
        Slicing a move must be exact - the totals cannot drift from the unpaced answer.
        Both loads follow an unload, so a tip cut's fragment shortens them alike.
        """
        hh = self.console.hh
        gate = hh.mmu.num_gates - 1
        self.console._dispatch('MMU_SELECT GATE=%d' % gate)
        self.console._dispatch('MMU_LOAD')
        self.console._dispatch('MMU_UNLOAD')
        self.console._dispatch('MMU_LOAD')
        unpaced = round(self.console.fil.tip[gate], 4)
        self.console._dispatch('MMU_UNLOAD')

        hh.set_pacing(1.)
        self.addCleanup(hh.set_pacing, 0.)
        self.console._dispatch('MMU_LOAD')
        self.assertAlmostEqual(round(self.console.fil.tip[gate], 4), unpaced, places=3)
        self.assertEqual(hh.errors, [])

    def test_pacing_is_skipped_inside_a_reactor_callback(self):
        """
        advance() asserts if it re-enters a callback, so the pacer must no-op there. Only
        top-level dispatch - the console, and the tests - is paced.
        """
        hh = self.console.hh
        hh.set_pacing(1.)
        self.addCleanup(hh.set_pacing, 0.)
        mq = hh.printer.lookup_object('motion_queuing')
        self.assertIsNotNone(mq._pace_factor(), 'precondition: pacing is on at top level')
        inside = []
        hh.reactor.register_callback(lambda et: inside.append(mq._pace_factor()))
        hh.reactor.advance(0.)
        self.assertEqual(inside, [None], 'a move inside a callback must not be paced')

    def test_a_spool_lookup_resolves_instead_of_timing_out(self):
        """
        The fake Moonraker holds a REAL MmuServer, seeded to agree with the primed gate map.
        Without it a UID lookup is dispatched and nothing ever answers, so an NFC read ends in
        "Automatic assignment of id timed out" 20 seconds later.
        """
        hh = self.console.hh
        self.assertIsNotNone(hh.moonraker_link, 'Moonraker should be attached by default')
        before = len(hh.console)
        # run_command prints; keep it out of the runner's output
        with contextlib.redirect_stdout(io.StringIO()):
            self.console.run_command('_MMU_TEST NFC_READ=1 DEEP=1 UID=BADCAFE003')
        said = ' '.join(hh.console[before:])
        self.assertIn('Spool ID', said)
        self.assertNotIn('timed out', said)

    def test_no_moonraker_leaves_calls_unanswered(self):
        """The counterpart - what a printer with Moonraker down looks like."""
        console = console_mod.Console(console_mod.parse_args(
            ['--plain', '--no-log', '--header', 'off', '--no-preload', '--no-moonraker']))
        self.addCleanup(console.close)
        console.boot()
        self.assertIsNone(console.hh.moonraker_link)

    def test_no_prime_leaves_the_gate_map_alone(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--plain', '--no-log', '--header', 'off', '--no-prime']))
        self.addCleanup(console.close)
        console.boot()
        self.assertEqual(console.hh.primed, {})
        self.assertEqual(console.hh.mmu.gate_maps.gate_vendor[0], '')

    def test_the_selector_header_reports_the_carriage_and_the_servo(self):
        """
        The default profile has physical selectors, so the group must render something. Both
        positions are shown because a lasting disagreement between them is a bug - see
        Console._hdr_selector.
        """
        self.console.args.header = ['selector']
        lines = self.console.header_lines()
        self.assertTrue(lines, 'the selector group rendered nothing')
        text = '\n'.join(lines)
        self.assertIn('carriage=', text)
        self.assertIn('cmd=', text)
        self.assertIn('HOMED', text)
        self.assertIn('servo=', text)                # unit0 is a LinearServoSelector

    def test_showconfig_works_on_a_gate_of_every_unit(self):
        """
        SHOWCONFIG used to die with "'NoneType' object has no attribute
        'get_clog_detection_length'" on any unit without an encoder: mmu.encoder() returns
        None there, and mmu_status.py called it unguarded.

        The gate is selected explicitly on purpose. The bug only showed up because boot
        happens to leave the LAST gate selected, and a test that relied on that would stop
        testing anything the day boot order changed.

        _dispatch, not run_command: run_command catches and prints '!!', so a regression
        would pass silently. _dispatch lets the exception out, which is the assertion.
        """
        for unit in self.console.hh.mmu.mmu_machine.units:
            self.console._dispatch('MMU_SELECT GATE=%d' % unit.first_gate)
            del self.console.sink[:]
            with contextlib.redirect_stdout(io.StringIO()):
                self.console._dispatch('MMU_STATUS SHOWCONFIG=1')
            shown = '\n'.join(self.console.sink)
            self.assertIn('PRELOAD SEQUENCE (UNIT %d):' % unit.unit_index, shown)
            self.assertIn('LOAD SEQUENCE (UNIT %d):' % unit.unit_index, shown)
            self.assertIn('UNLOAD SEQUENCE (UNIT %d):' % unit.unit_index, shown)

    def _encoder_line(self):
        del self.console.sink[:]
        with contextlib.redirect_stdout(io.StringIO()):
            self.console.run_command('MMU_STATUS')
        for msg in self.console.sink:
            for line in msg.split('\n'):
                if 'Encoder reads' in line:
                    return line.strip()
        return ''

    def test_the_status_reports_each_units_own_encoder(self):
        """
        The reading printed under a unit's heading has to be THAT unit's.

        mmu.get_encoder_distance() takes no gate and resolves through gate_selected, so with
        a gate on the non-encoder unit selected it returned 0. and printed it under the
        encoder unit's heading - the right guard, the wrong object.
        """
        units = self.console.hh.mmu.mmu_machine.units
        with_encoder = [u for u in units if u.has_encoder()]
        if not with_encoder:
            self.skipTest('the default profile has no encoder to mis-report')
        self.console._dispatch('MMU_SELECT GATE=%d' % with_encoder[0].first_gate)
        self.console._dispatch('MMU_TEST_MOVE MOVE=50')
        self.console._dispatch('MMU_TEST_MOVE MOVE=-50')
        expected = with_encoder[0].encoder.get_distance()
        self.assertNotEqual(expected, 0., 'nothing to distinguish a wrong reading from')
        # Select a gate on a DIFFERENT unit - the case that used to zero the reading
        elsewhere = [u for u in units if not u.has_encoder()]
        if not elsewhere:
            self.skipTest('single-unit default: nothing to select away to')
        self.console._dispatch('MMU_SELECT GATE=%d' % elsewhere[0].first_gate)
        self.assertIn('%.1fmm' % expected, self._encoder_line())

    def test_placing_the_carriage_by_hand_moves_the_tracked_position(self):
        """/selector is how a user stands in for physically sliding the carriage."""
        axis = self.console.hh.printer.harness_selectors[0]
        # meta() prints; keep it out of the runner's output
        with contextlib.redirect_stdout(io.StringIO()):
            self.console.meta('/selector gate 0')
            self.assertAlmostEqual(axis.carriage, axis.nominal_gate_offsets()[0], places=3)
            self.console.meta('/selector end')
            self.assertAlmostEqual(axis.carriage, axis.travel_max, places=3)
            self.console.meta('/selector home')
            self.assertAlmostEqual(axis.carriage, axis.travel_min, places=3)


class TestTd1Simulation(unittest.TestCase):
    """
    /td1 - holding filament in front of a virtual TD-1 scanner.

    Two topologies, because they fail differently. The DEFAULT profile carries an
    off-path ("off-bowden") scanner on unit0, so the bench gesture - present, then
    preload - is reachable from `make console` with no arguments at all; `td1_shared`
    puts one in the bowden, where a measurement is produced by a load rather than by
    hand.

    The scanner is modelled as a lens, not as an event: it re-measures whatever is in
    front of it on every poll. That is what the device does, and getting it wrong is
    silent - a frozen scan_time leaves an in-path capture reporting "filament found
    but not measured", which looks like a Happy Hare bug rather than a harness one.
    """

    def _console(self, *argv):
        console = console_mod.Console(console_mod.parse_args(
            ['--plain', '--no-log', '--header', 'off', '--no-sim-time'] + list(argv)))
        self.addCleanup(console.close)
        console.boot()
        return console

    @staticmethod
    def _meta(console, line):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            console.meta(line)
        return out.getvalue()

    @staticmethod
    def _preload(console, gate):
        with contextlib.redirect_stdout(io.StringIO()):
            console.meta('/place %d -40' % gate)
            console.run_command('MMU_PRELOAD GATE=%d' % gate)

    # -- off-path, on the default profile ----------------------------------
    def test_presenting_filament_stages_it_for_the_next_gate_preloaded(self):
        console = self._console()
        mmu = console.hh.mmu
        self.assertIsNotNone(mmu.mmu_unit(0).td1_manager.shared_device,
                             'the default profile lost its off-path TD-1')

        self.assertIn('staged', self._meta(console, '/td1 4.2 ff8800'))
        self.assertIsNotNone(mmu.pending_measurement)

        self._preload(console, 3)
        self.assertEqual(mmu.gate_td[3], 4.2)
        self.assertEqual(mmu.gate_td1_color[3], 'ff8800')
        self.assertEqual(console.hh.errors, [])

    def test_the_outcome_line_only_appears_when_happy_hare_is_silent(self):
        """
        A measurement Happy Hare accepts is announced by Happy Hare, so echoing the
        device outcome beside it says the same thing twice. The line earns its place
        only where nothing else reports - a dedupe, a fault, a disconnect.
        """
        console = self._console()
        accepted = self._meta(console, '/td1 4.2 ff8800')
        self.assertIn('staged for the next gate loaded', accepted)
        self.assertNotIn('TD-1 TD1-BENCH:', accepted)

        deduped = self._meta(console, '/td1 4.2 ff8800')
        self.assertIn('TD-1 TD1-BENCH: status_only: already staged', deduped)

    def test_the_same_filament_presented_twice_only_stages_once(self):
        """
        A re-measurement is not a new filament. The dedupe is real behavior, so the
        command has to SAY it declined - otherwise it reads as a broken command.
        """
        console = self._console()
        self._meta(console, '/td1 4.2 ff8800')
        self.assertIn('already staged', self._meta(console, '/td1 4.2 ff8800'))

    def test_taking_the_filament_away_restarts_the_pending_window(self):
        """
        Removal is not a cancel. It is the BETTER moment to start the countdown - you
        have finished at the bench and are walking to the printer - so the staged
        measurement must survive it, and the scanner must read as present-but-idle
        rather than as an unplug.
        """
        console = self._console()
        self._meta(console, '/td1 4.2')
        self._meta(console, '/td1 off')
        device = console.hh.mmu.td1.devices['TD1-BENCH']
        self.assertTrue(device.connected, 'removal must not read as an unplug')
        self.assertIsNone(console.hh.moonraker.td1.record('TD1-BENCH'))
        self.assertIsNotNone(console.hh.mmu.pending_measurement,
                             'removal discarded the staged measurement')
        self._preload(console, 3)
        self.assertEqual(console.hh.mmu.gate_td[3], 4.2)

    def test_unplugging_a_scanner_disconnects_it_and_plugging_it_back_recovers(self):
        console = self._console()
        self._meta(console, '/td1 unplug')
        self.assertFalse(console.hh.mmu.td1.devices['TD1-BENCH'].connected)
        self.assertIn('unplugged', self._meta(console, '/td1'))
        self._meta(console, '/td1 plug')
        self.assertTrue(console.hh.mmu.td1.devices['TD1-BENCH'].connected)

    def test_a_device_fault_is_reported_as_one(self):
        console = self._console()
        self._meta(console, '/td1 fail')
        device = console.hh.mmu.td1.devices['TD1-BENCH']
        self.assertTrue(device.connected, 'a faulty scanner is still plugged in')
        self.assertIn('simulated optical fault', device.error or '')

    def test_a_bare_tag_lists_the_readers_and_the_spools_it_can_resolve(self):
        console = self._console()
        report = self._meta(console, '/tag')
        self.assertIn('unit0_nfc', report)
        self.assertIn('shared on unit 0 - present by hand', report)
        self.assertIn('BADCAFE005 (PLA Matte)', report)

    def test_a_bare_td1_reports_every_scanner(self):
        console = self._console()
        self.assertIn('nothing presented', self._meta(console, '/td1'))
        self._meta(console, '/td1 1.25 00ff00')
        report = self._meta(console, '/td1')
        self.assertIn('TD 1.25, color 00ff00', report)

    def test_an_unparseable_measurement_explains_the_grammar(self):
        console = self._console()
        self.assertIn('usage:', self._meta(console, '/td1 bogus'))

    def test_the_default_profile_carries_both_topologies_at_once(self):
        """
        unit0 off-path, unit1 in-path - the same split as the NFC readers, and for the
        same reason: they are different code paths and one machine should exercise
        both. unit1's is ONE scanner serving every gate on the unit, which is spelled
        as the same serial repeated; unit0's gates have no in-path scanner at all.
        """
        console = self._console()
        unit0 = console.hh.mmu.mmu_unit(0).td1_manager
        unit1 = console.hh.mmu.mmu_unit(9).td1_manager
        self.assertEqual(unit0.shared_device.serial, 'TD1-BENCH')
        self.assertEqual([unit0.serial_for(g) for g in range(9)], [''] * 9)
        self.assertIsNone(unit1.shared_device)
        self.assertEqual([unit1.serial_for(g) for g in range(9, 13)], ['TD1-VVD'] * 4)
        self.assertEqual(console.hh.mmu.td1.gates_for('TD1-VVD'), [9, 10, 11, 12])

    def test_one_scanner_measures_several_gates_on_the_vvd_unit(self):
        """
        Two gates off one scanner, which is the case attribution has to get right: the
        reading is written to whichever gate's filament produced it, not to whoever
        asked last.
        """
        console = self._console()
        self._meta(console, '/td1 3.3 00ff00 10')
        console._dispatch('MMU_CHECK_GATE GATES=9,10 TD1=1')
        self.assertEqual(console.hh.mmu.gate_td[9:11], [3.3, 3.3])
        self.assertEqual(console.hh.mmu.gate_td[:9], [None] * 9, 'unit0 was measured too')
        self.assertEqual(console.hh.errors, [])

    def test_nfc_and_td1_report_in_the_same_shape(self):
        """
        The point of the default profile carrying both: the two status reports are
        read side by side, so they are grouped and punctuated the same way. This is
        the assertion that notices if one of them drifts.
        """
        console = self._console()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            console.run_command('MMU_NFC')
            console.run_command('MMU_TD1')
        message = out.getvalue()
        self.assertIn('MMU NFC readers:', message)
        self.assertIn('MMU TD-1 readers:', message)
        for head in ('shared:   enabled=1, active=1, alive=1,',
                     'offpath:  enabled=1, connected=1, mode=',
                     'gate 12:  enabled=1, active=1, alive=1,',
                     'gate 12:  enabled=1, connected=1, mode='):
            self.assertIn(head, message)
        # Both group by unit, and only because this machine has more than one
        self.assertEqual(message.count('Unit 0:'), 2)
        self.assertEqual(message.count('Unit 1:'), 2)

    # -- in-path, where filament crossing the scanner is the measurement ----
    def test_an_in_path_scanner_measures_the_gates_check_gate_loads(self):
        console = self._console('--profile', 'td1_shared')
        self._meta(console, '/td1 3.3 00ff00')
        console._dispatch('MMU_CHECK_GATE GATES=0,1 TD1=1')
        self.assertEqual(console.hh.mmu.gate_td[:2], [3.3, 3.3])
        self.assertEqual(console.hh.mmu.gate_td1_color[:2], ['00ff00', '00ff00'])
        self.assertEqual(console.hh.errors, [])

    def test_a_gate_with_no_scanner_of_its_own_says_so(self):
        console = self._console('--profile', 'td1_advanced')
        self.assertIn('no TD-1 scanner serves gate 2', self._meta(console, '/td1 1.5 ffffff 2'))


class TestPromptRedraw(unittest.TestCase):
    """
    Output arriving while you sit at the prompt - a pending timeout, the NFC poll - is
    printed above the prompt, which is then rebuilt. What gets rebuilt must be what you
    typed and nothing else.
    """

    PROFILE = 'boxturtle'

    def _console(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', self.PROFILE, '--plain', '--no-log', '--header', 'off',
             '--no-sim-time']))
        self.addCleanup(console.close)
        console.boot()
        return console

    def test_a_stale_readline_buffer_is_not_redrawn_as_typing(self):
        """
        macOS libedit can hand back the PREVIOUS command from get_line_buffer() until
        the first keystroke of the next line. Without the baseline, a timeout firing at
        an untouched prompt redraws it as '> MMU_GATE_MAP', which reads as if the user
        typed it.
        """
        console = self._console()
        console._prompt_buffer = 'MMU_GATE_MAP'
        with mock.patch.object(console_mod, 'HAVE_READLINE', True), \
                mock.patch.object(console_mod, 'readline', create=True) as rl:
            rl.get_line_buffer.return_value = 'MMU_GATE_MAP'
            self.assertEqual(console._line_buffer(), '')
            # Anything actually typed differs from the baseline and survives
            rl.get_line_buffer.return_value = 'MMU_GATE_MAP GATE=1'
            self.assertEqual(console._line_buffer(), 'MMU_GATE_MAP GATE=1')

    def test_a_clean_prompt_keeps_real_typing(self):
        console = self._console()
        console._prompt_buffer = ''
        with mock.patch.object(console_mod, 'HAVE_READLINE', True), \
                mock.patch.object(console_mod, 'readline', create=True) as rl:
            rl.get_line_buffer.return_value = 'MMU_HO'
            self.assertEqual(console._line_buffer(), 'MMU_HO')
            rl.get_line_buffer.return_value = ''
            self.assertEqual(console._line_buffer(), '')


class TestSharedNfcSimulation(unittest.TestCase):
    """
    /tag against a SHARED reader, which is the half /tag could not previously reach.

    A common reader is bound to no gate, so VirtualNfcChip._visible_tag() never
    consults the filament model for it - a tag attached to a gate's filament is
    invisible to it however the selector is parked. Presenting by hand is the only
    route, and it is the gesture the default profile's unit0 exists to exercise.

    UIDs come from Session.spools_for_gate_map's 'BADCAFE%03X' scheme, so a lookup
    actually resolves in the fake Spoolman rather than erroring as an unknown tag.
    """

    def setUp(self):
        self.console = console_mod.Console(console_mod.parse_args(
            ['--plain', '--no-log', '--header', 'off', '--no-sim-time']))
        self.addCleanup(self.console.close)
        self.console.boot()

    def _meta(self, line):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.console.meta(line)
        return out.getvalue()

    def _preload(self, gate):
        with contextlib.redirect_stdout(io.StringIO()):
            self.console.meta('/place %d -40' % gate)
            self.console.run_command('MMU_PRELOAD GATE=%d' % gate)

    def test_presenting_a_tag_resolves_its_spool_onto_the_next_gate_preloaded(self):
        self._meta('/tag BADCAFE005 unit0')
        self._preload(0)
        mmu = self.console.hh.mmu
        self.assertEqual(mmu.gate_spool_rfid[0], 'BADCAFE005')
        self.assertEqual(mmu.gate_filament_name[0], 'PLA Matte')
        self.assertEqual(self.console.hh.errors, [])

    def test_a_staged_tag_and_when_it_is_discarded_are_in_status(self):
        mmu = self.console.hh.mmu
        self._meta('/tag BADCAFE005 unit0')
        now = mmu.reactor.monotonic()
        status = mmu.get_status(now)
        self.assertEqual(status['pending_nfc_tag'], dict(uid='BADCAFE005', unit=0, deep_read=False))
        self.assertIsInstance(status['pending_spool_id_timeout'], int)
        self.assertTrue(now < status['pending_spool_id_timeout'] <= now + mmu.p.spoolman_pending_id_timeout + 1)
        mmu.cancel_pending()
        status = mmu.get_status(mmu.reactor.monotonic())
        self.assertIsNone(status['pending_nfc_tag'])
        self.assertIsNone(status['pending_spool_id_timeout'])

    def test_a_gate_with_no_reader_says_so_and_names_the_unit(self):
        """
        No fallback: acting on the shared reader would touch every other gate on the
        unit. The error is the documentation - it prints the command to run.
        """
        for typed in ('/tag BADCAFE005 0', '/tag BADCAFE005'):
            message = self._meta(typed)
            self.assertIn('gate 0 has no NFC reader of its own', message)
            self.assertIn('/tag BADCAFE005 unit0', message)
        self.assertIsNone(self.console.hh.chip('unit0_nfc').presented)
        self.assertIsNone(self.console.fil.tags.get(0))

    def test_a_unit_addresses_its_shared_reader(self):
        message = self._meta('/tag BADCAFE005 unit0')
        self.assertNotIn('!!', message)
        self.assertEqual(self.console.hh.chip('unit0_nfc').presented.uid, 'BADCAFE005')
        self._preload(0)
        self.assertEqual(self.console.hh.mmu.gate_spool_rfid[0], 'BADCAFE005')

    def test_the_reader_name_is_accepted_too(self):
        """What the config calls it, and what /tag prints in the listing."""
        self._meta('/tag BADCAFE005 unit0_nfc')
        self.assertEqual(self.console.hh.chip('unit0_nfc').presented.uid, 'BADCAFE005')

    def test_a_unit_with_no_shared_reader_says_so(self):
        self.assertIn('no shared NFC reader', self._meta('/tag BADCAFE005 unit1'))

    def test_a_gate_with_its_own_reader_still_gets_a_filament_placement(self):
        """The fallback must not swallow the per-gate form - unit1's gates have one."""
        self._meta('/tag BADCAFE009 9')
        self.assertIsNotNone(self.console.fil.tags.get(9))
        self.assertIsNone(self.console.hh.chip('unit1_nfc01').presented)

    def test_a_second_tag_is_read_once_the_cooldown_expires(self):
        """
        NFC_TAG_HOLD_TIME stands the reader down for 5s after it acts on a tag, which
        is longer than the poll interval - so the wait has to outlast it or presenting
        two tags in a row looks broken.
        """
        self._meta('/tag BADCAFE005 unit0')
        chip = self.console.hh.chip('unit0_nfc')
        before = chip.reads
        self._meta('/tag BADCAFE007 unit0')
        self.assertGreater(chip.reads, before, 'the second tag was never read')

    def test_taking_the_tag_off_leaves_the_reader_seeing_nothing(self):
        self._meta('/tag BADCAFE005 unit0')
        self._meta('/tag off unit0')
        self.assertIsNone(self.console.hh.chip('unit0_nfc').presented)

    def test_an_unknown_target_names_the_shared_readers(self):
        message = self._meta('/tag BADCAFE005 no_such_reader')
        self.assertIn('unit0 (unit0_nfc)', message)

    def test_off_on_a_gate_points_at_the_command_that_does_it(self):
        # Gate 9's tag lives on its filament, so /remove is what takes it away
        self.assertIn('/remove 9', self._meta('/tag off 9'))


class TestBufferAndEncoderCommands(unittest.TestCase):
    """/buffer and /encoder edit simulator objects that are not MMU_TEST_CONFIG parameters."""

    def setUp(self):
        self.console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'ercf_vvd', '--no-log', '--plain']))
        self.addCleanup(self.console.close)
        self.console.boot()
        self.units = self.console.hh.mmu.mmu_machine.units

    def meta(self, line):
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.console.meta(line)
        return output.getvalue()

    def test_buffer_edit_updates_the_object_and_physical_model(self):
        buffer = next(u.buffer for u in self.units if u.buffer is not None)
        output = self.meta('/buffer %s RANGE=12 MAXRANGE=20 SPRING=neutral' % buffer.name)
        self.assertNotIn('!!', output)
        self.assertEqual((buffer.buffer_range, buffer.buffer_maxrange, buffer.buffer_spring_state), (12, 20, 'neutral'))
        self.assertEqual(self.console.hh.filament().buffers[buffer.name]['maxrange'], 20)
        self.assertIn('RANGE=12 MAXRANGE=20 SPRING=neutral', output)
        self.assertIn('RANGE=12 MAXRANGE=20 SPRING=neutral', self.meta('/buffer %s' % buffer.name))

    def test_buffer_reports_and_sets_the_switch_hysteresis(self):
        buffer = next(u.buffer for u in self.units if u.buffer is not None and u.buffer.proportional_sensor is None)
        model = self.console.hh.filament()
        self.assertIn('HYSTERESIS=0', self.meta('/buffer %s' % buffer.name))
        self.assertEqual(model.buffers[buffer.name]['hysteresis'], 0)
        output = self.meta('/buffer %s HYSTERESIS=0.5' % buffer.name)
        self.assertNotIn('!!', output)
        self.assertIn('HYSTERESIS=0.5', output)
        self.assertEqual(model.buffers[buffer.name]['hysteresis'], .5)
        # It is the buffer's own: another setting changed afterwards leaves it as it was set
        self.assertIn('HYSTERESIS=0.5', self.meta('/buffer %s RANGE=%g' % (buffer.name, buffer.buffer_range - 1)))
        self.assertEqual(model.buffers[buffer.name]['hysteresis'], .5)
        self.assertNotIn('!!', self.meta('/buffer %s HYSTERESIS=1' % buffer.name))
        for bad in ('HYSTERESIS=-1', 'HYSTERESIS=nan', 'HYSTERESIS=%g' % buffer.buffer_range):
            self.assertIn('!!', self.meta('/buffer %s %s' % (buffer.name, bad)), bad)
        self.assertEqual(model.buffers[buffer.name]['hysteresis'], 1)

    def test_buffer_rejects_invalid_values_and_unknown_names(self):
        buffer = next(u.buffer for u in self.units if u.buffer is not None)
        before = (buffer.buffer_range, buffer.buffer_maxrange, buffer.buffer_spring_state)
        for bad in ('RANGE=999', 'RANGE=abc', 'SPRING=bad', 'WIDTH=1'):
            self.assertIn('!!', self.meta('/buffer %s %s' % (buffer.name, bad)), bad)
        self.assertIn('!!', self.meta('/buffer missing RANGE=1'))
        self.assertEqual((buffer.buffer_range, buffer.buffer_maxrange, buffer.buffer_spring_state), before)

    def test_encoder_edit_validates_values_and_preserves_position(self):
        encoder = self.units[0].encoder
        # Model one physical encoder shared by both units using the gate map.
        self.units[1].encoders = [encoder]
        self.units[1].encoders_by_gate = [encoder] * self.units[1].num_gates
        encoder.add_unit(self.units[1])
        encoder.set_distance(100)
        distance = encoder.get_distance()
        self.assertNotIn('!!', self.meta('/encoder %s RESOLUTION=0.25' % encoder.name))
        self.assertLessEqual(abs(encoder.get_distance() - distance), .125)
        self.assertEqual(encoder.get_resolution(), .25)
        for bad in ('RESOLUTION=0', 'AVERAGE_SAMPLES=1.5', 'DESIRED_HEADROOM=nan', 'ENCODER_PIN=PA1'):
            self.assertIn('!!', self.meta('/encoder %s %s' % (encoder.name, bad)), bad)
        self.assertEqual(encoder.get_resolution(), .25)

    def test_an_edit_reaches_the_telemetry_stream_at_once(self):
        from extras.mmu.telemetry.capture import TelemetryCapture
        buffer = next(u.buffer for u in self.units if u.buffer is not None)
        capture = TelemetryCapture(self.console.hh.mmu)
        self.addCleanup(capture.close)
        self.meta('/buffer %s RANGE=%g' % (buffer.name, buffer.buffer_range - 1))
        records = capture.read()['records']
        self.assertEqual([r['event'] for r in records], ['session', 'state_delta', 'sim_settings_changed'])
        self.assertTrue(any(c['path'][-1] == 'buffer_range' for c in records[1]['changes']))


if __name__ == '__main__':
    unittest.main()

class TestForcedEntrySensor(unittest.TestCase):
    """Forcing an empty gate's entry sensor starts a preload that cannot find any filament."""

    def setUp(self):
        self.console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'kms', '--plain', '--no-log', '--header', 'off']))
        self.addCleanup(self.console.close)
        self.out = io.StringIO()
        with contextlib.redirect_stdout(self.out):
            self.console.boot()
            self.console.meta('/remove 1')
            self.console.advance(3.)                            # A sensor is ignored just after it changes

    def test_the_preload_takes_its_time_and_the_sensor_holds_until_released(self):
        hh = self.console.hh
        entry = hh.sensor('mmu_entry_1')
        before = hh.reactor.monotonic()
        with contextlib.redirect_stdout(self.out):
            self.console.meta('/sensor mmu_entry_1 on')
            self.console.advance(1.)                            # The insert is acted on after a delay
        # Two homing attempts of 300mm at 50mm/s
        self.assertGreaterEqual(hh.reactor.monotonic() - before, 12.)
        self.assertTrue(entry.present, 'the moves let the forced sensor go')
        # Not empty: the sensor still says there is filament
        self.assertEqual(hh.mmu.gate_maps.gate_status[1], -1)
        with contextlib.redirect_stdout(self.out):
            self.console.meta('/sensor mmu_entry_1 auto')
        self.assertFalse(entry.present)
        self.assertEqual(hh.errors, [])


class TestEventDuringACommand(unittest.TestCase):
    def test_an_insert_during_a_tool_change_preloads_once_it_has_finished(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'kms', '--plain', '--no-log', '--header', 'off']))
        self.addCleanup(console.close)
        hh = None
        with contextlib.redirect_stdout(io.StringIO()):
            console.boot()
            hh = console.hh
            console.meta('/remove 2')
            console.advance(3.)                                 # A sensor is ignored just after it changes

            def push(eventtime):
                hh.filament().force('mmu_entry_2', True)
                hh.sensor('mmu_entry_2').set(True)
                return hh.reactor.NEVER
            hh.reactor.register_timer(push, hh.reactor.monotonic() + 3.)
            mark = len(console.sink)
            console.run_command('MMU_CHANGE_TOOL TOOL=1')
            console._finish_event_moves()
        said = [line for line in console.sink[mark:] if 'Preloading gate 2' in line or 'Load of' in line]
        # Queued behind the tool change, as Klipper's gcode mutex would have it
        self.assertEqual(len(said), 2, said)
        self.assertIn('Load of', said[0])
        self.assertIn('Preloading gate 2', said[1])


class TestEventOutputWhileServing(unittest.TestCase):
    def test_a_preload_started_from_the_web_ui_prints_its_first_line(self):
        console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'kms', '--plain', '--no-log', '--header', 'off', '--serve', '0', '--live']))
        self.addCleanup(console.close)
        with contextlib.redirect_stdout(io.StringIO()):
            console.boot()
            console.meta('/remove 1')
            console.advance(3.)                                 # A sensor is ignored just after it changes
        console.live = console._at_prompt = True
        console.bridge.clients.add(mock.Mock())
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'sim.console.sensor',
                   'params': {'name': 'mmu_entry_1', 'triggered': True}}
        console.bridge.inbox.put((None, json.dumps(request), None))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), mock.patch.object(console_mod, 'raw_stdout', lambda: out), \
                mock.patch('time.sleep'):
            for _ in range(8):
                console._last_tick = time.monotonic() - 1.
                console._tick()
        self.assertIn('Preloading gate 1...', out.getvalue())
        self.assertIn('was not able to complete preload', out.getvalue())


class TestWaitsTakeTime(unittest.TestCase):
    """What a printer waits for, the simulator waits for."""

    def setUp(self):
        self.console = console_mod.Console(console_mod.parse_args(
            ['--profile', 'kms', '--plain', '--no-log', '--header', 'off']))
        self.addCleanup(self.console.close)
        self.out = io.StringIO()
        with contextlib.redirect_stdout(self.out):
            self.console.boot()

    def test_a_dwell_takes_its_time(self):
        hh = self.console.hh
        before = hh.reactor.monotonic()
        hh.mmu.movequeue_dwell(2.)
        self.assertAlmostEqual(hh.reactor.monotonic() - before, 2., places=3)

    def test_timers_run_while_a_command_pauses(self):
        reactor = self.console.hh.reactor
        fired = []
        def timer(eventtime):
            fired.append(eventtime)
            return reactor.NEVER
        start = reactor.monotonic()
        reactor.register_timer(timer, start + 1.)
        reactor.pause(start + 2.)
        self.assertAlmostEqual(reactor.monotonic() - start, 2., places=3)
        self.assertEqual(len(fired), 1, 'the pause skipped over a timer that was due')

    def test_a_heater_takes_time_to_heat_and_cools_when_off(self):
        hh = self.console.hh
        heater = hh.printer.lookup_object('extruder').get_heater()
        start = heater.smoothed_temp
        before = hh.reactor.monotonic()
        with contextlib.redirect_stdout(self.out):
            self.console.run_command('M109 S%d' % (start + 30))
        self.assertAlmostEqual(heater.smoothed_temp, start + 30)
        self.assertAlmostEqual(hh.reactor.monotonic() - before, 30 / heater.heat_rate, places=3)
        with contextlib.redirect_stdout(self.out):
            self.console.run_command('M104 S0')
            self.console.advance(5.)
        self.assertAlmostEqual(heater.smoothed_temp, start + 30 - 5 * heater.cool_rate, places=3)
        self.assertEqual(hh.errors, [])


class TestToolheadMacrosTakeTime(unittest.TestCase):
    def test_cutting_and_forming_a_tip_last_long_enough_to_be_seen_when_paced(self):
        for profile, action in (('ercf_vvd', 'Cutting Tip'), ('tradrack', 'Forming Tip')):
            with self.subTest(profile=profile), no_tty():
                console = console_mod.Console(console_mod.parse_args(
                    ['--profile', profile, '--no-serve', '--no-log', '--plain', '--header', 'off', '--no-sim-time']))
                self.addCleanup(console.close)
                console.boot()
                seen = set()
                console.hh.printer.harness_pace_observer = lambda: seen.add(console.hh.mmu.get_status(0)['action'])
                console.hh.set_pacing(0.2, wall=False)
                console.run_command('MMU_LOAD')
                console.run_command('MMU_UNLOAD')
                self.assertIn(action, seen)

    def test_a_purge_lasts_long_enough_to_be_seen_when_paced(self):
        with no_tty():
            console = console_mod.Console(console_mod.parse_args(
                ['--profile', 'ercf_vvd', '--no-serve', '--no-log', '--plain', '--header', 'off', '--no-sim-time']))
            self.addCleanup(console.close)
            console.boot()
            seen = set()
            console.hh.printer.harness_pace_observer = lambda: seen.add(console.hh.mmu.get_status(0)['action'])
            console.hh.set_pacing(0.2, wall=False)
            console.run_command('MMU_SELECT GATE=0')
            console.run_command('MMU_LOAD')
            self.assertIn('Purging', seen)


class TestToolheadMovesArePaced(unittest.TestCase):
    def _console(self):
        with no_tty():
            console = console_mod.Console(console_mod.parse_args(
                ['--profile', 'ercf_vvd', '--no-serve', '--no-log', '--plain', '--header', 'off', '--no-sim-time']))
        self.addCleanup(console.close)
        with no_tty():
            console.boot()
        return console

    def test_a_toolhead_move_and_a_dwell_take_their_own_time_when_paced(self):
        console = self._console()
        reactor = console.hh.reactor
        console.run_command('M83')
        start = reactor.monotonic()
        console.run_command('G1 E10 F300')
        self.assertEqual(reactor.monotonic(), start)          # Unpaced: no time at all
        console.hh.set_pacing(1., wall=False)
        console.run_command('G1 E10 F300')
        console.run_command('G4 P500')
        self.assertAlmostEqual(reactor.monotonic() - start, 2.5, places=3)

    def test_a_move_that_travels_and_extrudes_takes_the_time_of_its_travel(self):
        """Klipper applies the feedrate to the travel; the extruder keeps up, however far it feeds."""
        console = self._console()
        reactor = console.hh.reactor
        console.run_command('G91')
        console.run_command('M83')
        console.hh.set_pacing(1., wall=False)
        start = reactor.monotonic()
        console.run_command('G1 Z1 E10 F60')
        self.assertAlmostEqual(reactor.monotonic() - start, 1., places=3)

    def test_a_restored_position_is_moved_to_at_the_speed_given_in_mm_per_second(self):
        console = self._console()
        toolhead = console.hh.printer.lookup_object('toolhead')
        console.run_command('SAVE_GCODE_STATE NAME=here')
        console.run_command('G91')
        console.run_command('G1 X10 F600')
        console.run_command('RESTORE_GCODE_STATE NAME=here MOVE=1 MOVE_SPEED=200')
        self.assertEqual(toolhead.moves[-1][1], 200.)


class TestCutBeforeTheExtruder(unittest.TestCase):
    def test_the_tension_pulled_before_the_cut_leaves_the_filament_end_at_the_blade(self):
        """The gear tensions the filament for the cut and returns it after, so the cut check clears the hall sensor."""
        with no_tty():
            console = console_mod.Console(console_mod.parse_args(
                ['--profile', 'qidi_plus4', '--no-serve', '--no-log', '--plain', '--header', 'off', '--no-sim-time']))
        self.addCleanup(console.close)
        with no_tty():
            console.boot()
            console.run_command('MMU_LOAD')
            console.run_command('MMU_UNLOAD')
        self.assertEqual(console.hh.errors, [])
        self.assertEqual(console.hh.mmu.filament_pos, 0)


    def test_a_cut_end_that_springs_clear_of_the_hall_sensor_is_recorded_after_the_cut(self):
        with no_tty():
            console = console_mod.Console(console_mod.parse_args(
                ['--profile', 'qidi_plus4', '--no-serve', '--no-log', '--plain', '--header', 'off', '--no-sim-time']))
        self.addCleanup(console.close)
        with no_tty():
            console.boot()
            console.run_command('MMU_LOAD')
            from extras.mmu.telemetry.capture import TelemetryCapture
            capture = TelemetryCapture(console.hh.mmu)
            self.addCleanup(capture.close)
            console.cut_rng = SimpleNamespace(uniform=lambda low, high: high)
            console.run_command('MMU_UNLOAD')
        records = capture.read(limit=1000)['records']
        cut = next(i for i, r in enumerate(records) if r['event'] == 'cut')
        cleared = next(i for i, r in enumerate(records) if r['event'] == 'state_delta' and any(
            c['path'][-2:] == ['default:extruder', 'triggered'] and c['value'] is False for c in r['changes']))
        self.assertGreater(cleared, cut)
        self.assertEqual(console.hh.mmu.filament_pos, 0)


class TestEncoderPosition(unittest.TestCase):
    def test_an_encoder_configured_before_the_shared_exit_counts_filament_that_has_not_reached_the_exit(self):
        with no_tty():
            console = console_mod.Console(console_mod.parse_args(
                ['--profile', 'qidi_plus4', '--no-serve', '--no-log', '--plain', '--header', 'off', '--no-sim-time']))
        self.addCleanup(console.close)
        with no_tty():
            console.boot()
            console.run_command('MMU_TEST_CONFIG GATE_ENDSTOP_TO_ENCODER=-10')
        mmu, fil = console.hh.mmu, console.fil
        gate = mmu.gate_selected
        exit_at = fil.landmark('mmu_shared_exit', gate)
        counted = mmu.encoder(gate).get_distance()
        fil.advance(gate, exit_at - 1. - fil.tip[gate])
        self.assertGreater(mmu.encoder(gate).get_distance(), counted)


class TestLiveFilamentPosition(unittest.TestCase):
    def test_the_live_position_advances_through_a_paced_move_and_ends_where_it_was_sent(self):
        with no_tty():
            console = console_mod.Console(console_mod.parse_args(
                ['--profile', 'ercf_vvd', '--no-serve', '--no-log', '--plain', '--header', 'off', '--no-sim-time']))
            self.addCleanup(console.close)
            console.boot()
            mmu, reactor = console.hh.mmu, console.hh.reactor
            seen = set()
            console.hh.printer.harness_pace_observer = lambda: seen.add(mmu.get_status(reactor.monotonic())['filament_position_live'])
            console.hh.set_pacing(0.2, wall=False)
            console.run_command('MMU_SELECT GATE=0')
            console.run_command('MMU_LOAD')
            status = mmu.get_status(reactor.monotonic())
            self.assertGreater(status['filament_position'], 700.)
            self.assertAlmostEqual(status['filament_position_live'], status['filament_position'], delta=0.1)
            self.assertGreater(len([pos for pos in seen if 100. < pos < 700.]), 5)   # The Bowden move, which filament_position reports only once it ends


class TestIdleTimeoutStandIn(unittest.TestCase):
    def test_a_pause_after_a_load_reports_when_the_idle_timeout_expires_and_then_expires(self):
        with no_tty():
            console = console_mod.Console(console_mod.parse_args(
                ['--profile', 'ercf_vvd', '--no-serve', '--no-log', '--plain', '--header', 'off', '--no-sim-time']))
            self.addCleanup(console.close)
            console.boot()
            hh = console.hh
            idle = hh.printer.lookup_object('idle_timeout')
            console.run_command('MMU_LOAD')
            console.run_command('MMU_PAUSE FORCE_IN_PRINT=1')
            self.assertEqual(idle.state, 'Ready')
            now = hh.reactor.monotonic()
            deadline = hh.mmu.get_status(now)['idle_timeout_time']
            self.assertGreater(deadline, now)
            console._meta_advance(['5'])
            self.assertEqual(hh.mmu.get_status(hh.reactor.monotonic())['idle_timeout_time'], deadline)
            console.run_command('SET_IDLE_TIMEOUT TIMEOUT=30')
            console._meta_advance(['31'])
            self.assertEqual(idle.state, 'Idle')
            self.assertIsNone(hh.mmu.get_status(hh.reactor.monotonic())['idle_timeout_time'])


class TestWebProfileRestart(unittest.TestCase):
    def test_a_restart_from_the_web_keeps_the_pace_typed_at_the_console(self):
        from test.hh.webui_bridge import WebUiBridge
        with no_tty():
            console = console_mod.Console(console_mod.parse_args(
                ['--profile', 'boxturtle', '--no-serve', '--no-log', '--plain', '--header', 'off']))
            self.addCleanup(console.close)
            console.boot()
            console.bridge = WebUiBridge(console.hh, console._run_for_bridge, port=0)
            self.assertEqual(console.args.realtime, 1.)   # Real time unless asked otherwise
            with contextlib.redirect_stdout(io.StringIO()):
                console.meta('/realtime 0.5')
            console._restart_for_web('boxturtle')
            self.assertEqual((console.args.realtime, console.hh.pacing), (0.5, 1.))
            with contextlib.redirect_stdout(io.StringIO()):
                console.meta('/pace 0.25')       # The old name still works
            self.assertEqual(console.args.realtime, 0.25)

    def test_restart_rebinds_connected_telemetry_for_same_and_new_profile(self):
        from test.hh.webui_bridge import WebUiBridge
        with no_tty():
            console = console_mod.Console(console_mod.parse_args(
                ['--profile', 'boxturtle', '--no-serve', '--no-log', '--plain', '--header', 'off']))
            self.addCleanup(console.close)
            console.boot()
            bridge = WebUiBridge(console.hh, console._run_for_bridge, port=0)
            console.bridge = bridge
            batches = []
            first = bridge.telemetry_stream.subscribe('console', batches.append, lambda: False)
            for profile in ('boxturtle', 'ercf_vvd'):
                with self.subTest(profile=profile):
                    previous_mmu = console.hh.mmu
                    console._restart_for_web(profile)
                    stream = bridge.telemetry_stream
                    self.assertIs(stream.mmu, console.hh.mmu)
                    self.assertIs(stream.capture, bridge.console_support.telemetry_capture)
                    self.assertIsNot(stream.mmu, previous_mmu)
                    stream.pump()
                    baseline = batches[-1]
                    self.assertTrue(baseline['reset'])
                    self.assertNotEqual(baseline['stream_id'], first['stream_id'])
                    self.assertEqual(baseline['records'][0]['session_id'], console.hh.mmu.movement_telemetry.session_id)
                    stream.ack('console', first['stream_id'], first['delivery_id'])
                    self.assertIsNotNone(stream.clients['console']['inflight'])
                    stream.ack('console', baseline['stream_id'], baseline['delivery_id'])
                    console.hh.mmu.movement_telemetry.state('cut')
                    stream.pump()
                    self.assertTrue(any(r['event'] == 'cut' for r in batches[-1]['records']))
                    first = baseline
