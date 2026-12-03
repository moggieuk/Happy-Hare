# Happy Hare test harness - static NFC receiver-gain configuration.

import unittest
from unittest import mock

from test.hh.bootstrap import install
from test.hh import cfg, profiles, session

install()

from extras.mmu.unit.nfc import pn5180_driver, pn7160_driver, rc522_driver
from extras.mmu.unit.nfc.pn532_driver import _PN532Base
from extras.mmu.unit.nfc.mmu_nfc_reader import MmuNfcReader
from extras.mmu.unit.nfc.reader_factory import rx_gain_from_config
from extras.mmu.unit.nfc.rx_gain import RX_GAIN_DB


class ConfigError(Exception):
    pass


class FakeConfig:
    error = ConfigError

    def __init__(self, gain):
        self.gain = gain

    def getint(self, _name, default=None, minval=None):
        value = default if self.gain is None else self.gain
        if minval is not None and value < minval:
            raise self.error('below minimum')
        return value

    def get_name(self):
        return 'mmu_nfc_reader gate0'


class TestGainValidation(unittest.TestCase):

    def test_every_documented_hardware_value_is_accepted(self):
        for reader_type, gains in RX_GAIN_DB.items():
            for gain in (0,) + gains:
                self.assertEqual(
                    rx_gain_from_config(FakeConfig(gain), reader_type), gain)

    def test_value_from_another_chip_is_rejected(self):
        with self.assertRaises(ConfigError) as caught:
            rx_gain_from_config(FakeConfig(60), 'pn5180')
        self.assertIn('33, 40, 50, 57', str(caught.exception))
        self.assertIn('pn5180', str(caught.exception))


class TestGainTemplate(unittest.TestCase):

    def reader_gain(self, base, symbol, gain, reader):
        profile = profiles.get(base).derive(
            base + '_rx_gain_test', syms={symbol: gain})
        parser = cfg.assemble(cfg.render(profile))
        return dict(parser.items('mmu_nfc_reader ' + reader))['rx_gain']

    def test_common_reader_gain_is_rendered(self):
        self.assertEqual(
            self.reader_gain('nfc_pn5180', 'PARAM_NFC_READER_RX_GAIN',
                             40, 'unit0_nfc'),
            '40')

    def test_per_gate_reader_gain_is_rendered(self):
        self.assertEqual(
            self.reader_gain('nfc_per_gate', 'PARAM_NFC_READER_RX_GAIN_0',
                             38, 'unit0_nfc0'),
            '38')


class FakeSpi:
    def __init__(self, register_value=0):
        self.register_value = register_value
        self.writes = []

    def spi_transfer(self, _data):
        return {'response': [0, self.register_value]}

    def spi_send(self, data):
        self.writes.append(list(data))


class TestMfrcGainWrites(unittest.TestCase):

    def pn532(self, responses):
        driver = _PN532Base(
            'gate0', 0.250, 0.050, 0, False,
            sleep_fn=lambda _seconds: None, time_fn=lambda: 0.0)
        driver._transport_name = 'pn532/test'
        driver._transceive = mock.Mock(side_effect=responses)
        return driver

    def test_rc522_preserves_non_gain_register_bits(self):
        spi = FakeSpi(register_value=0x8B)
        driver = rc522_driver.RC522Driver(
            spi, 'gate0', debug=0, sleep_fn=lambda _seconds: None)
        self.assertTrue(driver.set_rx_gain(43))
        self.assertEqual(
            spi.writes[-1],
            [((rc522_driver._RFCfgReg << 1) & 0x7E), 0xEB])

    def test_pn532_all_transport_base_sets_profile_and_live_gain_then_verifies(self):
        driver = self.pn532([[], [], [0x59]])
        self.assertTrue(driver.set_rx_gain(38))
        self.assertEqual(driver._transceive.call_args_list, [
            mock.call([0x32, 0x0A, 0x59, 0xF4, 0x3F, 0x11, 0x4D, 0x85,
                       0x61, 0x6F, 0x26, 0x62, 0x87], 0x33,
                      read_len=12, timeout=0.200),
            mock.call([0x08, 0x63, 0x16, 0x59], 0x09, read_len=12, timeout=0.200),
            mock.call([0x06, 0x63, 0x16], 0x07, read_len=12, timeout=0.200),
        ])

    def test_pn532_zero_or_invalid_gain_does_not_touch_hardware(self):
        driver = self.pn532([])
        for gain in (0, 17, 24):
            self.assertFalse(driver.set_rx_gain(gain))
        driver._transceive.assert_not_called()

    def test_pn532_failed_profile_or_live_write_stops_the_sequence(self):
        for responses in ([None], [[], None]):
            with self.subTest(responses=responses):
                driver = self.pn532(responses)
                self.assertFalse(driver.set_rx_gain(23))
                self.assertEqual(driver._transceive.call_count, len(responses))

    def test_pn532_missing_or_wrong_readback_does_not_report_success(self):
        for response in (None, [], [0x59]):
            with self.subTest(response=response):
                driver = self.pn532([[], [], response])
                self.assertFalse(driver.set_rx_gain(23))
                self.assertEqual(driver._transceive.call_count, 3)

    def test_reader_zero_gain_keeps_the_existing_opt_out(self):
        reader = MmuNfcReader.__new__(MmuNfcReader)
        reader.rx_gain = 0
        reader.reader = mock.Mock(spec=['set_rx_gain'])
        reader._apply_rx_gain()
        reader.reader.set_rx_gain.assert_not_called()


class TestPn532GainReads(unittest.TestCase):

    def driver(self, payload):
        driver = _PN532Base(
            'gate0', 0.250, 0.050, 0, False,
            sleep_fn=lambda _seconds: None, time_fn=lambda: 0.0)
        driver._transport_name = 'pn532/test'
        driver._transceive = mock.Mock(return_value=payload)
        return driver

    def test_reads_live_register_without_writing_or_scanning(self):
        for db, code in ((18, 2), (23, 3), (33, 4), (38, 5), (43, 6), (48, 7)):
            with self.subTest(db=db):
                raw = (code << 4) | 0x09
                driver = self.driver([raw])
                self.assertEqual(driver.get_rx_gain(), (raw, db))
                driver._transceive.assert_called_once_with(
                    [0x06, 0x63, 0x16], 0x07, read_len=12, timeout=0.200)

    def test_unmapped_gain_code_is_reported_as_unknown(self):
        driver = self.driver([0x09])
        self.assertEqual(driver.get_rx_gain(), (0x09, None))

    def test_missing_or_malformed_response_fails_without_a_write(self):
        for payload in (None, [], [0x59, 0x38]):
            with self.subTest(payload=payload):
                driver = self.driver(payload)
                with self.assertRaisesRegex(RuntimeError, 'CIU_RFCfg'):
                    driver.get_rx_gain()
                self.assertEqual(driver._transceive.call_count, 1)

    def test_active_presence_probe_is_left_untouched(self):
        for stage in ('ack', 'response'):
            with self.subTest(stage=stage):
                driver = self.driver([0x59])
                driver._probe_stage = stage
                with self.assertRaisesRegex(RuntimeError, 'probe'):
                    driver.get_rx_gain()
                driver._transceive.assert_not_called()
                self.assertEqual(driver._probe_stage, stage)


class TestGainQueryCommand(unittest.TestCase):

    def boot(self, profile='nfc_per_gate'):
        hh = session(profile)
        self.addCleanup(hh.close)
        hh.boot()
        return hh

    def pn532(self, reader, raw=0x59, actual=38, configured=23):
        chip = mock.Mock(spec=['get_rx_gain'])
        chip.get_rx_gain.return_value = (raw, actual)
        patch = mock.patch.multiple(
            reader, reader_type='pn532', rx_gain=configured, reader=chip)
        patch.start()
        self.addCleanup(patch.stop)
        return chip

    def test_gate_query_reports_actual_and_configured_without_tag_io(self):
        hh = self.boot()
        reader = hh.mmu.mmu_unit(2).nfc_manager.gate_readers[2]
        chip = self.pn532(reader)
        hh.run_gcode('MMU_NFC GATE=2 GAIN=1')
        output = '\n'.join(hh.console)
        for text in ('unit0_nfc2', 'CIU_RFCfg=0x59', 'actual_rx_gain=38 dB',
                     'configured_rx_gain=23 dB'):
            self.assertIn(text, output)
        self.assertEqual(chip.method_calls, [mock.call.get_rx_gain()])
        self.assertEqual(reader.rx_gain, 23)
        self.assertEqual(hh.errors, [])

    def test_shared_query_uses_the_existing_unit_selector(self):
        hh = self.boot('nfc_single')
        chip = self.pn532(hh.mmu.mmu_unit().nfc_manager.shared_reader)
        hh.run_gcode('MMU_NFC UNIT=unit0 SHARED=1 GAIN=1')
        self.assertIn('actual_rx_gain=38 dB', '\n'.join(hh.console))
        self.assertEqual(chip.method_calls, [mock.call.get_rx_gain()])
        self.assertEqual(hh.errors, [])

    def test_global_gate_selects_a_reader_on_another_unit(self):
        hh = self.boot('ercf_vvd')
        mgr = hh.mmu.mmu_unit(9).nfc_manager
        reader = mgr._reader_for(gate=9)
        chip = self.pn532(reader)
        hh.run_gcode('MMU_NFC GATE=9 GAIN=1')
        output = '\n'.join(hh.console)
        self.assertIn('unit1_nfc01', output)
        self.assertIn('actual_rx_gain=38 dB', output)
        self.assertEqual(chip.method_calls, [mock.call.get_rx_gain()])
        self.assertEqual(hh.errors, [])

    def test_multiple_gate_query_reads_only_the_selected_readers(self):
        hh = self.boot()
        mgr = hh.mmu.mmu_unit().nfc_manager
        chips = [self.pn532(mgr.gate_readers[g]) for g in (0, 2)]
        hh.run_gcode('MMU_NFC GATES=0,2 GAIN=1')
        for chip in chips:
            self.assertEqual(chip.method_calls, [mock.call.get_rx_gain()])
        self.assertEqual(hh.errors, [])

    def test_default_and_unknown_values_are_not_confused_with_a_measurement(self):
        hh = self.boot()
        reader = hh.mmu.mmu_unit().nfc_manager.gate_readers[2]
        self.pn532(reader, raw=0x09, actual=None, configured=0)
        hh.run_gcode('MMU_NFC GATE=2 GAIN=1')
        output = '\n'.join(hh.console)
        self.assertIn('CIU_RFCfg=0x09', output)
        self.assertIn('actual_rx_gain=unknown (code 0)', output)
        self.assertIn('configured_rx_gain=0 (chip default)', output)

    def test_offline_reader_is_not_implicitly_initialized(self):
        hh = self.boot()
        reader = hh.mmu.mmu_unit().nfc_manager.gate_readers[2]
        chip = self.pn532(reader)
        reader.alive = False
        hh.run_gcode('MMU_NFC GATE=2 GAIN=1')
        self.assertIn('INIT=1', '\n'.join(hh.errors))
        chip.get_rx_gain.assert_not_called()

    def test_unsupported_reader_reports_an_error(self):
        hh = self.boot()
        hh.run_gcode('MMU_NFC GATE=2 GAIN=1')
        self.assertIn('PN532', '\n'.join(hh.errors))

    def test_disabled_reader_is_not_implicitly_enabled(self):
        hh = self.boot()
        mgr = hh.mmu.mmu_unit().nfc_manager
        chip = self.pn532(mgr.gate_readers[2])
        mgr.gate_enabled[2] = False
        hh.run_gcode('MMU_NFC GATE=2 GAIN=1')
        self.assertIn('disabled', '\n'.join(hh.console))
        self.assertFalse(mgr.gate_enabled[2])
        chip.get_rx_gain.assert_not_called()

    def test_hardware_error_is_reported_without_reinitializing(self):
        hh = self.boot()
        chip = self.pn532(hh.mmu.mmu_unit().nfc_manager.gate_readers[2])
        chip.get_rx_gain.side_effect = RuntimeError('no response')
        hh.run_gcode('MMU_NFC GATE=2 GAIN=1')
        self.assertIn('no response', '\n'.join(hh.errors))
        self.assertEqual(chip.method_calls, [mock.call.get_rx_gain()])


class TestPn5180GainWrites(unittest.TestCase):

    def core(self, register_value=0xA4):
        core = pn5180_driver.PN5180Core.__new__(pn5180_driver.PN5180Core)
        core.rx_gain_code = None
        core.commands = []
        core.writes = []
        core._transceive_command = lambda data: core.commands.append(list(data)) or []
        core.read_register = lambda reg: register_value
        core.write_register = lambda reg, value: core.writes.append((reg, value))
        return core

    def test_gain_maps_to_rf_control_rx(self):
        core = self.core()
        driver = pn5180_driver.PN5180Driver.__new__(pn5180_driver.PN5180Driver)
        driver._name = 'gate0'
        driver._core = core
        self.assertTrue(driver.set_rx_gain(50))
        self.assertEqual(core.rx_gain_code, 2)
        self.assertEqual(core.writes[-1], (pn5180_driver.RF_CONTROL_RX, 0xA6))

    def test_protocol_load_reapplies_static_gain(self):
        core = self.core()
        core.rx_gain_code = 3
        core.load_rf_config(0x0D, 0x8D)
        self.assertEqual(
            core.commands, [[pn5180_driver.CMD_LOAD_RF_CONFIG, 0x0D, 0x8D]])
        self.assertEqual(core.writes[-1], (pn5180_driver.RF_CONTROL_RX, 0xA7))


class FakePn7160Handler:
    def __init__(self):
        self.commands = []
        self.events = []

    def command(self, frame, expected_gid, expected_oid, timeout=1.0):
        self.commands.append((list(frame), expected_gid, expected_oid, timeout))
        return [0x40, 0x02, 0x01, 0x00], []

    def connect_nci(self, reset, keep_config):
        self.events.append(('connect', reset, keep_config))

    def configure_total_duration(self):
        self.events.append(('duration',))

    def configure_rx_gain(self, code, db):
        self.events.append(('gain', code, db))

    def configure_discovery_map(self):
        self.events.append(('map',))


class TestPn7160GainWrites(unittest.TestCase):

    def test_both_enabled_rf_profiles_receive_i_and_q_gain(self):
        handler = FakePn7160Handler()
        handler._name = 'gate0'
        pn7160_driver.PN7160Handler.configure_rx_gain(handler, 6, 53)
        self.assertEqual(len(handler.commands), 2)
        frames = [call[0] for call in handler.commands]
        self.assertEqual([frame[7] for frame in frames], [0x3C, 0x20])
        for frame in frames:
            self.assertEqual(frame[:7], [0x20, 0x02, 0x0A, 0x01, 0xA0, 0x0D, 0x06])
            self.assertEqual(frame[8:], [0x44, 0x66, 0x0A, 0x00, 0x00])

    def test_full_setup_reapplies_gain_after_clear_config_reset(self):
        handler = FakePn7160Handler()
        driver = pn7160_driver.PN7160Driver.__new__(pn7160_driver.PN7160Driver)
        driver._handler = handler
        driver._rx_gain = (4, 44)
        driver._alive = False
        driver._needs_full_setup = True
        driver._setup_for_read(full=True)
        self.assertEqual(handler.events, [
            ('connect', True, False), ('duration',), ('gain', 4, 44), ('map',)])


if __name__ == '__main__':
    unittest.main()
