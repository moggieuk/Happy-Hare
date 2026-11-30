# Happy Hare test harness - milestones A2 through A5.
#
# Loads a real rendered BoxTurtle config into a fake Klipper and drives it all the
# way to mmu:bootup, with no printer and no Klipper.
#
#   A2  [mmu_machine] config-loads and builds the whole MMU tree
#   A2c the isinstance(mcu.MCU_endstop) invariant that the NFC feature depends on
#   A3  klippy:connect - the extruder-stepper swap
#   A4  klippy:ready
#   A5  mmu:bootup, with the error sentinel
#
# THE ERROR SENTINEL IS MANDATORY, NOT DECORATION. cmd_MMU_BOOTUP wraps its whole
# body in `except Exception -> log_assertion` and then fires mmu:bootup
# unconditionally (extras/mmu/mmu_controller.py:307-456). A test that asserts only
# on the event passes while bootup is entirely broken. Every test that boots must
# also assert hh.errors == [].
#
# Run with the repo venv (needs jinja2 for template rendering, greenlet for the
# reactor):
#   ./venv/bin/python -m unittest test.test_mmu_bootup
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import logging
import re
import unittest
from unittest.mock import patch

from test.hh import profiles, session
from test.hh.bootstrap import PRINTER_STUB

# HH logs a lot at INFO during construction; keep test output readable.
logging.getLogger().setLevel(logging.CRITICAL)


class BootedSessionMixin:
    """One booted session per class - construction is the expensive part."""

    PROFILE = 'boxturtle'
    KWARGS = {}

    @classmethod
    def setUpClass(cls):
        cls.hh = session(cls.PROFILE, **cls.KWARGS)
        cls.hh.boot()

    @classmethod
    def tearDownClass(cls):
        cls.hh.close()


class TestConfigLoad(unittest.TestCase):
    """A2: the section loop builds the MMU tree."""

    @classmethod
    def setUpClass(cls):
        cls.hh = session('boxturtle')
        cls.hh.build()          # steps 1-4 only, no connect/ready

    @classmethod
    def tearDownClass(cls):
        cls.hh.close()

    def test_mmu_object_exists(self):
        mmu = self.hh.printer.lookup_object('mmu')
        self.assertIsNotNone(mmu)
        self.assertEqual(mmu.num_gates, 4)

    def test_units_and_gates(self):
        machine = self.hh.printer.lookup_object('mmu_machine')
        self.assertEqual(len(machine.units), 1)
        unit = machine.units[0]
        self.assertEqual(unit.name, 'unit0')
        self.assertEqual(unit.num_gates, 4)
        self.assertEqual(unit.first_gate, 0)

    def test_gear_steppers_registered(self):
        for suffix in ('', '_1', '_2', '_3'):
            name = 'mmu_stepper unit0_gear%s' % suffix
            self.assertIn(name, self.hh.printer.objects, name)

    def test_selector_is_virtual(self):
        """
        BoxTurtle is Type-B. This matters beyond topology: cmd_MMU_BOOTUP skips
        home_unit for a VirtualSelector (extras/mmu/mmu_controller.py:385-405), which
        is what lets bootup complete before the harness has a working HomingMove.
        """
        unit = self.hh.printer.lookup_object('mmu_machine').units[0]
        self.assertEqual(type(unit.selector).__name__, 'VirtualSelector')

    def test_sensors_registered(self):
        """HH registers each sensor as a filament_switch_sensor for UI visibility."""
        names = self.hh.object_names('filament_switch_sensor')
        self.assertTrue(names, 'no filament_switch_sensor objects registered')
        joined = ' '.join(names)
        for expected in ('mmu_entry_0', 'mmu_exit_0', 'mmu_shared_exit'):
            self.assertIn(expected, joined)

    def test_optional_subsystems_built(self):
        unit = self.hh.printer.lookup_object('mmu_machine').units[0]
        self.assertIsNotNone(getattr(unit, 'espooler', None), 'espooler missing')
        self.assertIsNotNone(getattr(unit, 'buffer', None), 'buffer missing')
        self.assertIsNotNone(getattr(unit, 'leds', None), 'leds missing')

    def test_status_fields_exist_before_ready(self):
        status = self.hh.mmu.get_status(self.hh.reactor.monotonic())
        for key in ('encoder', 'sync_feedback_state', 'sync_feedback_enabled',
                    'sync_feedback_bias_raw', 'sync_feedback_bias_modelled',
                    'sync_feedback_flow_rate', 'sync_feedback_flow_rate_calibrated',
                    'sync_feedback_rd_correction',
                    'flowguard', 'tangle_prevention'):
            self.assertIn(key, status)
            self.assertIsNone(status[key])

    def test_no_errors_during_config_load(self):
        self.assertEqual(self.hh.errors, [])

    def test_kalico_status_is_an_integer(self):
        for detected, expected in ((False, 0), (True, 1)):
            with self.subTest(kalico=detected), patch.object(self.hh.mmu, 'kalico', detected):
                status = self.hh.mmu.get_status(self.hh.reactor.monotonic())
                self.assertIs(type(status['kalico']), int)
                self.assertEqual(status['kalico'], expected)

    def test_status_exposes_live_gate_parking_distance(self):
        mmu = self.hh.mmu
        for parking in (-13., 10.):
            with self.subTest(parking=parking), patch.object(mmu.mmu_unit().p, 'gate_parking_distance', parking):
                self.assertEqual(mmu.get_status(0)['gate_parking_distance'], parking)


class TestInitialStatusSchema(unittest.TestCase):
    """The first status snapshot must establish every public subscription field."""

    def test_top_level_fields_do_not_change_after_ready(self):
        expected_nfc_units = {
            'boxturtle': 0,
            'nfc_spoolman': 1,
            'ercf_vvd': 2,
        }
        for profile, nfc_units in expected_nfc_units.items():
            with self.subTest(profile=profile):
                hh = session(profile)
                try:
                    hh.build()
                    initial = hh.mmu.get_status(hh.reactor.monotonic())

                    hh.connect().ready()
                    ready = hh.mmu.get_status(hh.reactor.monotonic())

                    self.assertEqual(set(initial), set(ready))
                    self.assertIn('nfc', initial)
                    self.assertEqual(len(initial['nfc']), nfc_units)
                    if profile == 'ercf_vvd':
                        self.assertTrue(any(st['shared'] is not None for st in initial['nfc']))
                        self.assertTrue(any(st['gates'] for st in initial['nfc']))
                    self.assertEqual(hh.errors, [])
                finally:
                    hh.close()


class TestVersionMismatch(unittest.TestCase):
    """
    extras/mmu_machine.py:44-47 is meant to turn a stale `happy_hare_version` into a
    friendly "Looks like you upgraded" config.error. A prior bug (self.p.happy_hare_version
    - self.p was never defined) turned that exact branch into an AttributeError instead,
    which Klipper would have shown as a generic "Internal error during connect" rather
    than the intended message. No Session/config-rendering needed: the check runs before
    anything else in MmuMachine.__init__ touches the config.
    """

    def test_stale_version_raises_config_error_not_attribute_error(self):
        from test.hh import install
        install()

        import configparser
        from configfile import ConfigWrapper, error as ConfigError
        import extras.mmu_machine as mmu_machine

        fileconfig = configparser.RawConfigParser()
        fileconfig.add_section('mmu_machine')
        fileconfig.set('mmu_machine', 'happy_hare_version', '3.99.0')
        config = ConfigWrapper(None, fileconfig, {}, 'mmu_machine')

        with self.assertRaises(ConfigError) as cm:
            mmu_machine.load_config(config)
        self.assertIn('3.99.0', str(cm.exception))


class TestUnitName(unittest.TestCase):
    """
    Unit names must satisfy the same rule menuconfig's MMU_UNITS validator applies
    ([a-z][a-z0-9_-]*). In particular mmu_vars.cfg (save_variables) lowercases keys,
    so a mixed case name would never round-trip its persisted state.
    """

    @classmethod
    def setUpClass(cls):
        from test.hh import install
        install()

    def _build_unit(self, name):
        import configparser
        from configfile import ConfigWrapper
        from extras.mmu.mmu_unit import MmuUnit

        section = 'mmu_unit %s' % name
        fileconfig = configparser.RawConfigParser()
        fileconfig.add_section(section)
        config = ConfigWrapper(None, fileconfig, {}, section)
        return MmuUnit(config, None, 0, 0)

    def test_invalid_unit_names_raise_config_error(self):
        from configfile import error as ConfigError
        for name in ('BoxTurtle', 'unit0A', '0unit', '_unit', 'unit.0', 'unit#1'):
            with self.subTest(name=name):
                with self.assertRaises(ConfigError) as cm:
                    self._build_unit(name)
                self.assertIn("Unit name '%s' is invalid" % name, str(cm.exception))

    def test_valid_unit_names_pass_name_check(self):
        from configfile import error as ConfigError
        for name in ('unit0', 'mmu', 'box_turtle', 'night-owl2'):
            with self.subTest(name=name):
                # Fails later on the missing num_gates option, not on the name
                with self.assertRaises(ConfigError) as cm:
                    self._build_unit(name)
                self.assertIn('num_gates', str(cm.exception))


class TestUnitsNotNamedByIndex(unittest.TestCase):
    """
    Nothing may assume units are called unit0, unit1, ... A rename in menuconfig
    produces exactly this: every section, pin and sensor carrying the new names.
    """

    @classmethod
    def setUpClass(cls):
        from test.hh import profiles, session
        profile = profiles.clone_across_units('named_units', profiles.BOXTURTLE, ['right', 'left'])
        cls.hh = session(profile)
        cls.hh.boot()

    @classmethod
    def tearDownClass(cls):
        cls.hh.close()

    def test_boots_clean(self):
        self.assertEqual(self.hh.errors, [])

    def test_units_are_in_configured_order(self):
        units = self.hh.mmu.mmu_machine.units
        self.assertEqual([u.name for u in units], ['right', 'left'])
        self.assertEqual([u.first_gate for u in units], [0, 4])


class TestSingleUnitNamed(unittest.TestCase):
    """A single unit renamed in menuconfig renders and boots under its own name."""

    def test_boots_clean(self):
        from test.hh import profiles, session
        hh = session(profiles.BOXTURTLE.derive('boxturtle_named_box', unit_name='box'))
        try:
            hh.boot()
            self.assertEqual(hh.errors, [])
            self.assertEqual([u.name for u in hh.mmu.mmu_machine.units], ['box'])
        finally:
            hh.close()


class TestSharedEncoderOwnerAfterSharer(unittest.TestCase):
    """Reordering units may put a unit sharing an encoder before the unit that owns it."""

    def test_boots_clean(self):
        from test.hh import profiles, session
        p = profiles.get('encoder_shared')
        owner, sharer = p.units
        hh = session(p.derive('encoder_shared_reordered',
                              units=[sharer.derive(index=0), owner.derive(index=1)]))
        try:
            hh.boot()
            self.assertEqual(hh.errors, [])
            units = hh.mmu.mmu_machine.units
            self.assertEqual([u.name for u in units], ['unit1', 'unit0'])
            self.assertIs(units[0].encoder, units[1].encoder)
        finally:
            hh.close()


class TestPinBindings(unittest.TestCase):
    """
    A2: every pin description is recorded with the type it was bound as. This is the
    'accept any pin description and know whether it is digital / analog / pwm'
    requirement, and it is how a test proves e.g. that an espooler motor pin really
    became a pwm rather than a digital_out (HH branches on the section's `pwm`
    option at extras/mmu/unit/mmu_espooler.py:84-101).
    """

    @classmethod
    def setUpClass(cls):
        cls.hh = session('boxturtle')
        cls.hh.build()

    @classmethod
    def tearDownClass(cls):
        cls.hh.close()

    def test_stepper_pins_bound(self):
        self.hh.pins.assert_bound('unit0:PD4', 'stepper')     # gear step_pin

    def test_endstop_pins_bound(self):
        endstops = self.hh.pins.of_type('endstop')
        self.assertTrue(endstops, 'no endstop pins bound')
        # Every gate switch is pulled up in the shipped config
        self.assertTrue(any(b.pullup == 1 for b in endstops),
                        'expected at least one pulled-up endstop pin')

    def test_espooler_motor_pins_are_pwm_or_digital(self):
        """The espooler decides per-pin; assert we captured a concrete choice."""
        kinds = {b.type for b in self.hh.pins.bindings
                 if b.type in ('pwm', 'digital_out')}
        self.assertTrue(kinds, 'espooler bound no pwm/digital_out pins')

    def test_digital_espooler_ignores_scale(self):
        """With pwm off, value is on/off, so a hidden scale below it must not reject it."""
        hh = session(profiles.get('boxturtle').derive(
            'espooler_digital_low_scale',
            syms={'PARAM_ESPOOLER_PWM': 0, 'PARAM_ESPOOLER_SCALE': 0.5, 'PARAM_ESPOOLER_VALUE': 1}))
        try:
            hh.build()
            self.assertEqual(hh.errors, [])
            espooler = hh.printer.lookup_object('mmu_machine').units[0].espooler
            self.assertEqual(espooler.motor_mcu_pins['respool_0']._start_value, 1)
        finally:
            hh.close()

    def test_soft_pwm_espooler_rejects_fractional_shutdown(self):
        """Klipper's soft PWM only takes a 0 or full shutdown duty; the fake MCU doesn't check it."""
        from configfile import error as ConfigError
        hh = session(profiles.get('boxturtle').derive(
            'espooler_soft_pwm_fractional_shutdown',
            syms={'PARAM_ESPOOLER_SHUTDOWN_VALUE': 0.5}))
        try:
            with self.assertRaises(ConfigError) as cm:
                hh.build()
            self.assertIn('shutdown_value', str(cm.exception))
        finally:
            hh.close()

    def test_espooler_enable_pin_starts_at_configured_value(self):
        """BoxTurtle's gate 0 eSpooler enable pin (unit0:PA2) starts at `value` (0), not on."""
        starts = [b.obj._start_value for b in self.hh.pins.find('unit0:PA2')
                  if b.type == 'digital_out']
        self.assertEqual(starts, [0])

    def test_unknown_chip_is_rejected(self):
        """
        Chip registration is strict on purpose - auto-vivifying would let a pin typo
        in a shipped template pass silently.
        """
        with self.assertRaises(Exception):
            self.hh.pins.setup_pin('digital_out', 'nosuchchip:PA1')

    def test_pin_type_summary_is_available(self):
        summary = self.hh.pins.types_by_pin()
        self.assertIn('unit0:PD4', summary)
        # Multi-use pins really do get more than one binding
        self.assertTrue(all(isinstance(v, list) for v in summary.values()))


class TestEndstopInvariant(unittest.TestCase):
    """
    A2c: THE guard rail for the whole NFC feature. Do not delete.

    extras/mmu/mmu_filament_movement.py:329 gates NFC-compound preload on
    isinstance(gate_obj[0], mcu.MCU_endstop). If a switch-derived endstop is not an
    instance of that class, _build_gate_nfc_compound returns None and the caller
    falls back to a PLAIN LOAD - the feature under test silently disables itself and
    every NFC-preload test still passes.
    """

    @classmethod
    def setUpClass(cls):
        cls.hh = session('boxturtle')
        cls.hh.build()

    @classmethod
    def tearDownClass(cls):
        cls.hh.close()

    def test_gear_rail_endstops_are_mcu_endstops(self):
        import mcu
        rail = self.hh.printer.lookup_object('mmu_stepper unit0_gear').rail
        names = rail.get_all_endstop_names()
        self.assertTrue(names, 'gear rail has no endstops')
        for name in names:
            obj = rail.get_extra_endstop(name)[0]
            self.assertIsInstance(
                obj, mcu.MCU_endstop,
                "endstop %r is a %s, which fails the isinstance check at "
                "mmu_filament_movement.py:329 - NFC compound preload would "
                "silently fall back to a plain load"
                % (name, type(obj).__name__))

    def test_gate_and_exit_endstops_present(self):
        rail = self.hh.printer.lookup_object('mmu_stepper unit0_gear').rail
        names = rail.get_all_endstop_names()
        self.assertIn('mmu_entry_0', names)
        self.assertIn('mmu_exit_0', names)

    def test_print_time_and_eventtime_are_distinct(self):
        """
        HH deliberately separates the two clock domains (the source table at
        extras/mmu/mmu_sensor_utils.py:410-435 plus the _endstop_trigger_time
        overrides). If the harness unified them, every clock-domain bug in that code
        would be invisible.
        """
        mcu_obj = self.hh.printer.lookup_object('mcu')
        eventtime = self.hh.reactor.monotonic()
        self.assertNotEqual(mcu_obj.estimated_print_time(eventtime), eventtime)


class TestConnect(BootedSessionMixin, unittest.TestCase):
    """A3: klippy:connect."""

    def test_extruder_stepper_was_swapped(self):
        """
        MmuExtruderWrapper strips [extruder]'s stepper options during the section
        loop so PrinterExtruder builds no stepper, then restores them and swaps in
        its own homing-capable stepper at connect
        (extras/mmu/unit/mmu_extruder_wrapper.py:67-69, 91-101).
        """
        extruder = self.hh.printer.lookup_object('extruder')
        wrappers = [o for o in self.hh.printer.objects.values()
                    if type(o).__name__ == 'MmuExtruderWrapper']
        self.assertEqual(len(wrappers), 1)
        self.assertIs(extruder.extruder_stepper,
                      wrappers[0].homing_extruder_stepper)
        self.assertEqual(type(extruder.extruder_stepper).__name__,
                         'MmuExtruderStepper')

    def test_extruder_stepper_options_restored(self):
        """The stripped options must be put back, or a later reload sees a gap."""
        self.assertTrue(self.hh.fileconfig.has_option('extruder', 'step_pin'))

    def test_connect_fired(self):
        self.assertTrue(self.hh.fired('klippy:connect'))


class TestReady(BootedSessionMixin, unittest.TestCase):
    """A4: klippy:ready."""

    def test_mmu_is_ready(self):
        self.assertTrue(self.hh.fired('mmu:initialized'))

    def test_pause_family_was_wrapped(self):
        """
        HH renames the originals to __PAUSE/etc via the register_command(name, None)
        return-and-remove idiom (extras/mmu/mmu_controller.py:243-252) and logs an
        error for any it cannot find - which the error sentinel would catch.
        """
        commands = self.hh.gcode.base_commands
        for name in ('PAUSE', 'RESUME', 'CLEAR_PAUSE', 'CANCEL_PRINT'):
            self.assertIn('__' + name, commands, 'original %s not renamed' % name)
            self.assertIn(name, commands, '%s replacement not registered' % name)

    def test_mmu_commands_registered(self):
        commands = self.hh.gcode.base_commands
        for name in ('MMU', 'MMU_GATE_MAP', 'MMU_NFC', 'MMU_NFC_SCAN',
                     'MMU_PRELOAD', 'MMU_STATUS', '_MMU_TEST', '__MMU_BOOTUP'):
            self.assertIn(name, commands)

    def test_get_status_is_servable(self):
        status = self.hh.mmu.get_status(self.hh.reactor.monotonic())
        self.assertTrue(status['enabled'])
        self.assertEqual(status['num_gates'], 4)
        self.assertIsNone(status['encoder'])
        for key in ('sync_feedback_state', 'sync_feedback_enabled',
                    'sync_feedback_bias_raw', 'sync_feedback_bias_modelled',
                    'sync_feedback_flow_rate', 'sync_feedback_flow_rate_calibrated',
                    'sync_feedback_rd_correction',
                    'flowguard', 'tangle_prevention'):
            self.assertIn(key, status)
            self.assertIsNotNone(status[key])


class TestReadySaveVariables(unittest.TestCase):
    """
    A4: the startup flush must not run on the klippy:ready dispatch.

    Klipper runs the whole ready handler loop inside reactor.assert_no_pause()
    (klippy.py:159-165), and since commit 332fbf236 SAVE_VARIABLE goes through
    aio_executor and pauses the calling greenlet. SaveVariableManager.handle_ready
    used to issue it inline, which raised ReactorError - reported to the user as
    "Internal error during ready callback: Unable to save variable", the ReactorError
    itself being swallowed by the bare except in klipper's cmd_SAVE_VARIABLE.

    Needs its own sessions rather than BootedSessionMixin: the whole point is what
    ready() does, and it runs both klipper generations.
    """

    def _ready_session(self, klipper_aio):
        hh = session('boxturtle', klipper_aio=klipper_aio)
        self.addCleanup(hh.close)
        hh.build()
        hh.connect()
        hh.ready()          # must not raise ReactorError
        return hh

    def test_startup_flush_survives_ready_dispatch(self):
        for klipper_aio in (True, False):
            with self.subTest(klipper_aio=klipper_aio):
                hh = self._ready_session(klipper_aio)
                # The flush is deferred to a reactor callback, so it has not happened
                # yet - pump the reactor to let it run.
                hh.reactor.advance(0.)
                revisions = [v for name, v in hh.save_variables.writes
                             if name == 'mmu__revision']
                self.assertEqual(len(revisions), 1,
                                 'expected exactly one startup revision bump, got %r'
                                 % (revisions,))
                self.assertEqual(hh.errors, [])

    def test_flush_is_abandoned_if_the_printer_shut_down(self):
        """
        Deferring opens a window that did not exist before: a klippy:ready handler
        registered after SaveVariableManager can throw, and klipper then calls
        invoke_shutdown (klippy.py:168) before our callback gets to run. Writing into
        a shut-down printer at that point would raise out of the reactor.
        """
        hh = self._ready_session(klipper_aio=True)
        hh.printer.in_shutdown_state = True
        hh.reactor.advance(0.)
        self.assertEqual(hh.save_variables.writes, [])

    def test_nothing_is_written_during_ready_dispatch(self):
        """
        The guarantee is structural, not incidental. Before the fix this held only
        because mmu_machine.py:99 happens to construct SaveVariableManager last, so
        its handler ran after every other ready handler had staged its values.
        """
        for klipper_aio in (True, False):
            with self.subTest(klipper_aio=klipper_aio):
                hh = self._ready_session(klipper_aio)
                self.assertEqual(hh.save_variables.writes, [])


class TestBootup(BootedSessionMixin, unittest.TestCase):
    """A5: mmu:bootup - the headline milestone."""

    def test_bootup_completed_cleanly(self):
        self.assertTrue(self.hh.fired('mmu:bootup'))
        # See the module docstring: without this the test above is vacuous.
        self.assertEqual(self.hh.errors, [])

    def test_no_recovery_needed_on_a_fresh_machine(self):
        """
        A powered-on machine with no filament must report a determinate state.
        FILAMENT_POS_UNLOADED == 0. Anything else means report_necessary_recovery
        (extras/mmu/mmu_filament_movement.py:2858-2880) would tell the user to run
        MMU_RECOVER, which is exactly what the error assertion above catches.
        """
        self.assertEqual(self.hh.mmu.filament_pos, 0)
        self.assertEqual(self.hh.mmu.gate_selected, 0)

    def test_event_sequence(self):
        events = [e for e in self.hh.printer.events_fired
                  if e in ('klippy:connect', 'klippy:ready', 'mmu:initialized',
                           'mmu:bootup')]
        self.assertEqual(events, ['klippy:connect', 'klippy:ready',
                                  'mmu:initialized', 'mmu:bootup'])

    def test_spoolman_sync_was_attempted(self):
        """
        Bootup calls _spoolman_sync / _moonraker_sync_lane_data, which reach Moonraker
        via webhooks.call_remote_method. With spoolman off there should be lane data
        but no spoolman traffic - either way the calls are recorded, which is the hook
        the round-trip milestone builds on.
        """
        self.assertIsInstance(self.hh.webhooks.calls, list)

    def test_no_unhandled_gcode(self):
        """
        Keep the set of commands HH issues that nothing handles VISIBLE. It is empty
        today; if it grows, that is a real signal about a missing fake and should be
        reviewed rather than silently tolerated.
        """
        unhandled = sorted(set(c.split()[0] for c in self.hh.gcode.unhandled))
        self.assertEqual(unhandled, [])


class TestSensorDriving(BootedSessionMixin, unittest.TestCase):
    """
    First test of HH BEHAVIOR rather than construction: drive a sensor through its
    real button callback and observe HH react.
    """

    def test_initial_state_is_coherent(self):
        """
        The buffer's spring sits at its configured resting state. Without this the
        machine is physically incoherent and check_filament_in_mmu concludes filament
        is present (extras/mmu/mmu_filament_movement.py:2987-2992).
        """
        unit = self.hh.printer.lookup_object('mmu_machine').units[0]
        self.assertEqual(unit.buffer.buffer_spring_state, 'tension')
        self.assertTrue(self.hh.sensor('filament_tension').present)
        self.assertFalse(self.hh.sensor('filament_compression').present)

    def test_gate_sensors_start_clear(self):
        for name in ('mmu_entry_0', 'mmu_exit_0'):
            self.assertFalse(self.hh.sensor(name).present, name)

    def test_driving_a_sensor_updates_hh_state(self):
        entry = self.hh.sensor('mmu_entry_0')
        try:
            entry.set(True)
            self.assertTrue(entry.present)
            self.assertTrue(self.hh.mmu.sensor_manager.check_sensor('mmu_entry'))
        finally:
            entry.set(False)
        self.assertFalse(entry.present)

    def test_sensor_lookup_errors_are_helpful(self):
        with self.assertRaises(KeyError):
            self.hh.sensor('no_such_sensor')


class TestSharedEncoderAndBuffer(unittest.TestCase):
    """
    A second unit sharing the first unit's encoder and buffer through the "Shared with
    existing unit?" flags boots, and both units resolve the same objects.

    The sharer still needs its own gate_endstop_to_encoder: the distance is from THAT unit's
    gate endstop to the shared encoder, and is read from the unit's parameters, not from the
    encoder object. Asserted here because this is where the value is actually read.

    Its own session rather than BootedSessionMixin: a multi-unit machine is three Kconfig
    parses, and this profile is deliberately not in the PROFILES registry (a fixture, not a
    machine anyone would run - see the note in profiles.py).
    """

    @classmethod
    def setUpClass(cls):
        cls.hh = session(profiles.SHARED_ENCODER)
        cls.hh.boot()

    @classmethod
    def tearDownClass(cls):
        cls.hh.close()

    def test_the_machine_boots(self):
        self.assertEqual(self.hh.errors, [])

    def test_both_units_resolved_the_one_encoder_and_buffer(self):
        """
        Not merely "no error" - the SAME objects. A sharer that quietly built its own would
        be a second encoder or buffer with its own pins and calibration, which is the
        failure the whole shared path exists to prevent.
        """
        units = self.hh.printer.lookup_object('mmu_machine').units
        self.assertEqual([u.name for u in units], ['unit0', 'unit1'])
        for kind in ('encoder', 'buffer'):
            for unit in units:
                with self.subTest(kind=kind, unit=unit.name):
                    self.assertIsNotNone(getattr(unit, kind))
                    self.assertIs(getattr(unit, kind), getattr(units[0], kind))
            self.assertIn('mmu_%s unit0' % kind, self.hh.printer.objects)
            self.assertNotIn('mmu_%s unit1' % kind, self.hh.printer.objects)

    def test_each_unit_keeps_its_own_encoder_offset(self):
        """
        unit0 has a shared_exit endstop, so Kconfig gives it 10; unit1 shares the encoder
        but sets its own 25, which must not be lost or replaced by the owner's value.
        """
        units = self.hh.printer.lookup_object('mmu_machine').units
        self.assertEqual([u.p.gate_endstop_to_encoder for u in units], [10.0, 25.0])


class TestNoExtruderTmc(BootedSessionMixin, unittest.TestCase):
    """
    Machines whose mainboard has no UART to the extruder driver (Ender 3 V3 SE + MMX)
    cannot carry a [tmc<chip> extruder] section. Config load and boot must succeed
    without one: MmuExtruderWrapper degrades to hardware-controlled driver settings
    instead of raising. Regression - v3.4.x had no such requirement and this machine
    booted there.
    """

    PROFILE = 'mmx'

    @classmethod
    def setUpClass(cls):
        stub = re.sub(r'^\[tmc2209 extruder\]\n(?:[^\n]*\n)*\n', '', PRINTER_STUB, flags=re.M)
        assert 'tmc2209 extruder' not in stub  # sanity: the strip must have worked
        cls.hh = session(cls.PROFILE, printer_stub=stub)
        cls.hh.boot()

    @classmethod
    def tearDownClass(cls):
        cls.hh.close()

    def test_boot_succeeds_without_extruder_tmc(self):
        self.assertEqual(self.hh.errors, [])

    def test_wrapper_reports_no_extruder_tmc(self):
        wrapper = self.hh.printer.lookup_object('mmu_extruder extruder')
        self.assertIsNone(wrapper.extruder_tmc_obj())

    def test_gear_tmc_is_unaffected(self):
        unit = self.hh.printer.lookup_object('mmu_machine').units[0]
        self.assertIsNotNone(unit.drives[0].tmc_obj())


if __name__ == '__main__':
    unittest.main()
