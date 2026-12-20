# MCU UART ordering, receive isolation and fault recovery without real hardware.
# This file may be distributed under the terms of the GNU GPLv3 license.

from types import SimpleNamespace
import unittest
from unittest import mock
from unittest.mock import Mock

from test.hh.bootstrap import install
install()

from extras.mmu.unit.nfc import pn532_mcu_uart as uart
from extras.mmu.unit.nfc import reader_factory
from extras.mmu.unit.nfc.pn532_uart_driver import PN532UARTDriver
from test.hh.nfc_fixtures import PN532UartChip, PN532_UART_ACK, pn532_frame


class Reactor:
    NEVER = 1.e16

    def __init__(self):
        self.now = 10.
        self.timers = []

    def monotonic(self):
        return self.now

    def register_timer(self, callback, waketime=NEVER):
        timer = SimpleNamespace(callback=callback, waketime=waketime)
        self.timers.append(timer)
        return timer

    def update_timer(self, timer, waketime):
        timer.waketime = waketime

    def register_async_callback(self, callback):
        def run(eventtime):
            callback(eventtime)
            return self.NEVER
        self.register_timer(run, self.now)

    def pause(self, target):
        while True:
            timer = min(self.timers, key=lambda t: t.waketime)
            if timer.waketime > target:
                break
            self.now = timer.waketime
            timer.waketime = self.NEVER
            timer.waketime = timer.callback(self.now)
        self.now = target

    def advance(self, delta=0.):
        self.pause(self.now + delta)


class Printer:
    def __init__(self, reactor=None):
        self.reactor = reactor or Reactor()
        self.mcus = {}
        self.handlers = {}

    def get_reactor(self):
        return self.reactor

    def lookup_object(self, name, default=None):
        return self.mcus.get(name, default)

    def register_event_handler(self, event, callback):
        self.handlers.setdefault(event, []).append(callback)


def config(printer, name='unit0_nfc0', **options):
    options = dict({'uart_mcu': 'rfid', 'uart_channel': 0}, **options)
    cfg = Mock()
    cfg.get_name.return_value = 'mmu_nfc_reader ' + name
    cfg.get_printer.return_value = printer
    cfg.error = ValueError
    cfg.get.side_effect = lambda key, default=None: options.get(key, default)

    def getint(key, default=None, minval=None, maxval=None):
        value = options.get(key, default)
        if value is None:
            raise ValueError('Option %s must be specified' % key)
        value = int(value)
        if ((minval is not None and value < minval)
                or (maxval is not None and value > maxval)):
            raise ValueError('Option %s out of range' % key)
        return value
    cfg.getint.side_effect = getint
    return cfg


def mcu():
    chip = Mock()
    chip.create_oid.side_effect = iter(range(3, 100))
    chip.is_fileoutput.return_value = False
    chip.get_constants.return_value = {
        'PN532_UART_BRIDGE_VERSION': 1,
        'PN532_UART_BRIDGE_RX_PUSH': 1,
        'PN532_UART_BRIDGE_FRAGMENT': 40,
    }
    return chip


class TestMCUUARTTransport(unittest.TestCase):
    def setUp(self):
        self.printer = Printer()
        self.reactor = self.printer.reactor
        self.mcu = self.printer.mcus['mcu rfid'] = mcu()
        self.port = uart.MCUUARTTransport(config(self.printer))
        self.port._build_config()
        self.cmd = self.mcu.lookup_command.return_value
        self.port.open()

    def confirm(self, status=0, pending=None):
        pending = self.port._pending if pending is None else pending
        self.port._handle_result({'sequence': pending[0], 'status': status})
        self.reactor.advance()

    def push(self, data=b'', port=None, **values):
        port = self.port if port is None else port
        params = dict(epoch=port._rx_epoch, sequence=port._rx_sequence,
                      status=0, data=data)
        params.update(values)
        port._handle_rx(params)

    def synchronize(self):
        self.port.reset_input_buffer()
        self.confirm()
        self.cmd.reset_mock()

    def test_config_uses_existing_firmware_and_both_modern_responses(self):
        self.mcu.add_config_cmd.assert_called_once_with(
            'config_pn532_uart oid=3 channel=0')
        registrations = self.mcu.register_serial_response.call_args_list
        self.assertEqual([(c.args[1], c.args[2]) for c in registrations],
                         [(uart.RESULT, 3), (uart.RX_DATA, 3)])
        self.mcu.register_response.assert_not_called()

    def test_legacy_registration_uses_message_names(self):
        del self.mcu.register_serial_response
        self.port._build_config()
        self.assertEqual([c.args[1] for c in
                          self.mcu.register_response.call_args_list],
                         ['pn532_uart_result', 'pn532_uart_rx'])

    def test_capability_mismatch_is_a_config_error(self):
        for key in self.mcu.get_constants.return_value:
            with self.subTest(key=key):
                constants = self.mcu.get_constants.return_value
                saved = constants.pop(key)
                with self.assertRaisesRegex(ValueError, 'matching bridge firmware'):
                    self.port._build_config()
                constants[key] = saved

    def test_configuration_registers_resources_without_io(self):
        self.cmd.send.assert_not_called()
        self.mcu.create_oid.assert_called_once()
        self.mcu.register_config_callback.assert_called_once()
        self.assertEqual(set(self.printer.handlers),
                         {'klippy:shutdown', 'klippy:disconnect'})

    def test_duplicate_port_rejected_across_units_but_other_endpoints_work(self):
        with self.assertRaisesRegex(ValueError, 'same MCU UART port'):
            uart.MCUUARTTransport(config(self.printer, 'unit1_nfc0'))
        cfg = config(self.printer, 'unit1_nfc1')
        cfg.getint.return_value = 1
        cfg.getint.side_effect = None
        other = uart.MCUUARTTransport(cfg)
        self.assertNotEqual(other._oid, self.port._oid)
        self.printer.mcus['mcu other'] = mcu()
        cfg = config(self.printer, 'unit1_nfc2')
        cfg.get.side_effect = lambda key: 'other'
        uart.MCUUARTTransport(cfg)

    def test_undefined_mcu_names_the_reader(self):
        with self.assertRaisesRegex(ValueError, r'unit1_nfc0.*\[mcu missing\]'):
            uart.MCUUARTTransport(config(self.printer, 'unit1_nfc0', uart_mcu='missing'))

    def test_channel_missing_out_of_range_and_blank_mcu_rejected(self):
        for values in ({'uart_channel': None}, {'uart_channel': -1},
                       {'uart_channel': 4}, {'uart_mcu': ''}):
            with self.subTest(values=values), self.assertRaises(ValueError):
                cfg = config(self.printer, 'invalid')
                if 'uart_channel' in values:
                    cfg.getint.side_effect = ValueError('invalid channel')
                else:
                    cfg.get.side_effect = None
                    cfg.get.return_value = ''
                uart.MCUUARTTransport(cfg)

    def test_clear_and_fragmented_write_wait_for_confirmations_without_pausing(self):
        start = self.reactor.now
        data = bytes(range(93))
        self.port.reset_input_buffer()
        self.assertEqual(self.port.write(data), 93)
        self.assertEqual(self.cmd.send.call_count, 1)
        self.assertEqual(self.cmd.send.call_args.args[0][2], uart.CLEAR_RX)
        for part in (data[:40], data[40:80], data[80:]):
            self.confirm()
            self.assertEqual(self.cmd.send.call_args.args[0][2:],
                             [uart.WRITE, part])
        self.confirm()
        self.assertEqual(self.reactor.now, start)
        self.assertFalse(self.port._queue)
        self.assertIsNone(self.port._pending)

    def test_read_empty_partial_and_no_mcu_queries(self):
        self.synchronize()
        self.assertEqual(self.port.read(), b'')
        self.push(b'abc')
        self.push(b'def')
        self.assertEqual(self.port.read(2), b'ab')
        self.assertEqual(self.port.read(0), b'')
        self.assertEqual(self.port.read(), b'cdef')
        self.cmd.send.assert_not_called()
        with self.assertRaises(ValueError):
            self.port.read(-1)

    def test_early_new_reports_retained_but_not_delivered_before_confirmation(self):
        self.port.reset_input_buffer()
        self.push(b'new')
        self.assertEqual(self.port.read(), b'')
        self.confirm()
        self.assertEqual(self.port.read(), b'new')

    def test_buffered_and_inflight_old_epochs_are_discarded(self):
        self.synchronize()
        old_epoch = self.port._rx_epoch
        self.push(b'buffered')
        self.port.write(b'x')
        self.port.reset_input_buffer()
        self.push(b'late old', epoch=old_epoch)
        self.confirm()  # Starts the queued clear.
        self.push(b'late old', epoch=old_epoch)
        self.push(b'new', sequence=0)
        self.confirm()
        self.assertEqual(self.port.read(), b'new')

    def test_status_failure_cancels_queued_write_and_requires_reopen(self):
        self.port.reset_input_buffer()
        self.port.write(b'must not send')
        self.confirm(status=64)
        with self.assertRaisesRegex(IOError, 'invalid request'):
            self.port.read()
        with self.assertRaises(IOError):
            self.port.reset_input_buffer()
        self.cmd.send.assert_called_once()
        self.port.close()
        self.port.open()
        self.port.reset_input_buffer()
        self.confirm()
        self.push(b'ok')
        self.assertEqual(self.port.read(), b'ok')

    def test_timeout_does_not_retry_or_accept_late_confirmation(self):
        self.port.reset_input_buffer()
        old = self.port._pending
        self.port.write(b'never')
        self.reactor.advance(uart.REQUEST_TIMEOUT)
        with self.assertRaisesRegex(IOError, 'MCU response timed out'):
            self.port.read()
        self.confirm(pending=old)
        self.cmd.send.assert_called_once()
        self.assertFalse(self.port._queue)

    def test_wrong_and_duplicate_confirmations_cannot_advance_twice(self):
        self.port.reset_input_buffer()
        self.port.write(b'x' * 80)
        first = self.port._pending
        self.port._handle_result({'sequence': first[0] - 1, 'status': 0})
        self.assertEqual(self.cmd.send.call_count, 1)
        for _ in range(10):
            self.port._handle_result({'sequence': first[0], 'status': 0})
        self.reactor.advance()
        self.assertEqual(self.cmd.send.call_count, 2)
        self.confirm(pending=first)
        self.assertEqual(self.cmd.send.call_count, 2)

    def test_uart_error_sequence_gap_and_oversized_fragment_latch(self):
        for values, message in (({'status': 5}, 'UART framing error'),
                                ({'sequence': 1}, 'sequence mismatch'),
                                ({'data': bytes(41)}, 'fragment limit')):
            with self.subTest(values=values):
                self.port.close()
                self.port.open()
                self.synchronize()
                self.push(**values)
                self.push(b'ignored')
                with self.assertRaisesRegex(IOError, message):
                    self.port.read()
                self.assertEqual(len(self.port._rx_buffer), 0)

    def test_receive_error_prevents_following_queued_write(self):
        self.port.reset_input_buffer()
        self.port.write(b'never')
        self.push(status=1)
        self.confirm()
        self.cmd.send.assert_called_once()
        with self.assertRaisesRegex(IOError, 'RX buffer overflow'):
            self.port.read()

    def test_host_buffer_limit_is_enforced(self):
        self.synchronize()
        for start in range(0, uart.RX_BUFFER_SIZE, 40):
            self.push(bytes(min(40, uart.RX_BUFFER_SIZE - start)))
        self.push(b'x')
        with self.assertRaisesRegex(IOError, 'host RX buffer overflow'):
            self.port.read()

    def test_queue_is_bounded_and_failure_discards_everything(self):
        self.port.reset_input_buffer()
        with self.assertRaisesRegex(IOError, 'queue full'):
            self.port.write(bytes(uart.MAX_OPERATIONS * uart.MAX_FRAGMENT))
        self.cmd.send.assert_called_once()
        self.assertFalse(self.port._queue)

    def test_abort_quiet_window_is_async_and_precedes_clear_and_next_write(self):
        self.synchronize()
        start = self.reactor.now
        self.port.write(b'cancel')
        self.port.reset_input_buffer(quiet_time=.020)
        self.port.write(b'next')
        self.confirm()
        self.assertEqual(self.reactor.now, start)
        self.reactor.advance(.019)
        self.assertEqual(self.cmd.send.call_count, 1)
        self.reactor.advance(.0011)
        self.assertEqual(self.cmd.send.call_args.args[0][2], uart.CLEAR_RX)
        self.confirm()
        self.assertEqual(self.cmd.send.call_args.args[0][3], b'next')

    def test_close_reopen_preserves_outstanding_command_order_and_oid(self):
        self.port.reset_input_buffer()
        old = self.port._pending
        self.port.write(b'dropped')
        self.port.close()
        self.port.open()
        self.port.reset_input_buffer()
        self.cmd.send.assert_called_once()
        self.confirm(pending=old)
        self.assertEqual(self.cmd.send.call_args.args[0][2], uart.CLEAR_RX)
        self.confirm()
        self.mcu.create_oid.assert_called_once()
        self.mcu.register_config_callback.assert_called_once()

    def test_shutdown_stops_queue_and_reopen(self):
        self.port.reset_input_buffer()
        pending = self.port._pending
        self.port.write(b'never')
        self.port._handle_shutdown()
        self.confirm(pending=pending)
        self.reactor.advance(1.)
        self.cmd.send.assert_called_once()
        with self.assertRaisesRegex(IOError, 'unavailable'):
            self.port.open()

    def test_send_error_latches_and_does_not_retry(self):
        self.cmd.send.side_effect = RuntimeError('link down')
        with self.assertRaisesRegex(IOError, 'MCU send failed: link down'):
            self.port.reset_input_buffer()
        self.cmd.send.assert_called_once()

    def test_sequence_wrap_and_cache_isolation(self):
        self.port._sequence = 0xffffffff
        self.synchronize()
        self.assertEqual(self.port._rx_epoch, 0)
        self.port._rx_sequence = 0xffffffff
        self.push(b'a')
        self.push(b'b')
        cfg = config(self.printer, 'unit0_nfc1')
        cfg.getint.side_effect = None
        cfg.getint.return_value = 1
        other = uart.MCUUARTTransport(cfg)
        other._build_config()
        other.open()
        other.reset_input_buffer()
        other._handle_result({'sequence': other._pending[0], 'status': 0})
        self.reactor.advance()
        self.push(b'c', port=other)
        self.assertEqual(self.port.read(), b'ab')
        self.assertEqual(other.read(), b'c')

    def test_flush_yields_until_confirmed_and_reports_timeout(self):
        self.port.reset_input_buffer()
        self.reactor.register_timer(
            lambda t: (self.confirm() or self.reactor.NEVER), self.reactor.now + .003)
        self.port.flush()
        self.assertIsNone(self.port._pending)
        self.port.write(b'x')
        with self.assertRaisesRegex(IOError, 'timed out'):
            self.port.flush()


class TestMCUUARTDriver(unittest.TestCase):
    """Real factory, transport, HSU parser and PN532 commands over a fake MCU.

    Confirmations and RX arrive on separate reactor turns. A deliberately slow
    bridge can therefore exercise behavior a synchronous fake serial port hides.
    """

    def setUp(self):
        self.printer = Printer()
        self.reactor = self.printer.reactor
        self.mcu = self.printer.mcus['mcu rfid'] = mcu()
        self.driver = self.build()
        self.port = self.driver._uart_transport
        self.port._build_config()
        self.chip = PN532UartChip('04851FAF732681')
        self.writes = []
        self.tx = bytearray()
        self.epoch = self.sequence = 0
        self.confirm_delay = .001
        self.clear_status = 0
        self.silent_scan = False
        self.drop_confirmations = False
        self.mcu.lookup_command.return_value.send.side_effect = self.send

    def build(self, name='unit0_nfc0', **options):
        cfg = config(self.printer, name, **options)
        driver = reader_factory.create_reader(
            cfg, {}, 'pn532', 0, interface='uart',
            sleep_fn=lambda seconds: self.reactor.advance(seconds), crc_delay=0.)
        driver._now = self.reactor.monotonic
        return driver

    def later(self, delay, callback):
        def run(eventtime):
            callback()
            return self.reactor.NEVER
        self.reactor.register_timer(run, self.reactor.now + delay)

    def send(self, values):
        oid, sequence, operation, data = values
        status = self.clear_status if operation == uart.CLEAR_RX else 0
        if not self.drop_confirmations:
            self.later(self.confirm_delay, lambda: self.port._handle_result(
                {'sequence': sequence, 'status': status}))
        if operation == uart.CLEAR_RX:
            self.epoch, self.sequence = sequence, 0
            return
        data = bytes(data)
        self.writes.append(data)
        if data == PN532_UART_ACK:
            self.chip.aborts += 1
            return
        self.tx.extend(data)
        start = self.tx.find(b'\x00\x00\xff')
        if start < 0 or len(self.tx) < start + 5:
            return
        length = self.tx[start + 3] + 7
        if len(self.tx) < start + length:
            return
        frame = bytes(self.tx[start:start + length])
        prefix = bytes(self.tx[:start])
        del self.tx[:start + length]
        command = frame[6]
        # Reproduce the bridge's observed pre-SAM requirement rather than
        # accepting a driver which forgets the wake prefix or splits its write.
        if command in (0x02, 0x14) and command not in self.chip.commands:
            if prefix != self.driver._WAKE_PREAMBLE:
                return
        self.chip.commands.append(command)
        if command == 0x4A and self.silent_scan:
            return
        if command == 0x40:
            page = frame[9]
            reply = pn532_frame(0x41, [0] + list(range(page * 4, page * 4 + 16)))
        else:
            reply = self.chip._reply_for(command)
        if reply is not None:
            combined = PN532_UART_ACK + reply
            # Deliberately split within the ACK, not just between complete frames.
            for i, fragment in enumerate((combined[:3], combined[3:])):
                params = dict(epoch=self.epoch, sequence=self.sequence,
                              status=0, data=fragment)
                self.sequence += 1
                self.later(.003 + i * .002,
                           lambda params=params: self.port._handle_rx(params))

    def test_live_gain_query_sends_only_read_register_over_mcu_transport(self):
        with mock.patch.object(self.chip, '_reply_for',
                               return_value=pn532_frame(0x07, [0x59])):
            self.assertEqual(self.driver.get_rx_gain(), (0x59, 38))
        self.assertEqual(self.chip.commands, [0x06])
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0], b'\x00\x00\xff\x04\xfc\xd4\x06\x63\x16\xad\x00')

    def test_factory_configures_without_opening_and_uses_same_pn532_driver(self):
        self.assertIsInstance(self.driver, PN532UARTDriver)
        self.assertIsNone(self.driver._serial)
        self.assertFalse(self.writes)
        self.mcu.create_oid.assert_called_once()

    def test_source_conflicts_and_fixed_baud_rejected(self):
        for options, message in (({'serial': '/dev/test'}, 'mutually exclusive'),
                                 ({'baud': 9600}, '115200'),
                                 ({'uart_mcu': ''}, 'must name an MCU'),
                                 ({'uart_channel': None}, 'must be specified'),
                                 ({'uart_channel': 4}, 'out of range')):
            with self.subTest(options=options), self.assertRaisesRegex(ValueError, message):
                self.build('invalid', **options)

    def test_channel_without_mcu_is_rejected(self):
        cfg = config(self.printer, serial='/dev/test')
        cfg.get.side_effect = lambda key, default=None: (
            {'serial': '/dev/test', 'uart_channel': 0}.get(key, default))
        with self.assertRaisesRegex(ValueError, 'uart_channel requires uart_mcu'):
            reader_factory.create_reader(cfg, {}, 'pn532', 0, interface='uart')

    def test_init_combines_wake_and_command_then_reads_firmware_and_uid(self):
        self.driver.init()
        self.assertEqual(self.chip.commands[:2], [0x02, 0x14])
        for write in self.writes[:2]:
            self.assertTrue(write.startswith(self.driver._WAKE_PREAMBLE))
        self.assertTrue(self.driver.is_alive())
        target = self.driver.read_target()
        self.assertEqual(target['uid'], '04851FAF732681')

    def test_slow_confirmation_does_not_consume_pn532_ack_timeout(self):
        self.confirm_delay = .100
        self.driver.init()
        self.assertTrue(self.driver.is_alive())

    def test_read_pages_reuses_existing_pn532_commands_and_releases_target(self):
        self.driver.init()
        self.assertIsNotNone(self.driver.read_target())
        raw = self.driver.ntag_read_user_memory(start_page=4, end_page=15)
        self.assertEqual(raw, bytearray(range(16, 64)))
        self.assertEqual(self.chip.commands.count(0x40), 3)
        self.assertIsNone(self.driver.current_target)
        self.assertEqual(self.chip.commands[-1], 0x52)

    def test_probe_start_and_poll_do_not_wait_for_mcu(self):
        start = self.reactor.now
        self.assertTrue(self.driver.probe_start())
        self.assertIsNone(self.driver.probe_poll())
        self.assertEqual(self.reactor.now, start)
        self.reactor.advance(.020)
        self.assertIsNone(self.driver.probe_poll())  # Complete ACK.
        self.assertTrue(self.driver.probe_poll())   # Complete target response.
        self.assertEqual(self.reactor.now, start + .020)

    def test_no_card_is_false_without_faulting_transport(self):
        self.chip.clear()
        self.driver.probe_start()
        self.reactor.advance(.020)
        self.assertIsNone(self.driver.probe_poll())
        self.assertFalse(self.driver.probe_poll())
        self.assertFalse(self.driver._faulted)

    def test_watchdog_cancel_does_not_sleep_and_next_scan_waits_for_cleanup(self):
        self.silent_scan = True
        self.driver.probe_start()
        self.reactor.advance(2.010)
        start = self.reactor.now
        self.assertFalse(self.driver.probe_poll())
        self.assertEqual(self.reactor.now, start)
        self.assertIsNone(self.driver._probe_stage)
        self.assertTrue(self.driver.probe_start())
        self.silent_scan = False
        self.reactor.advance(.030)
        self.assertIsNone(self.driver.probe_poll())
        self.assertTrue(self.driver.probe_poll())
        self.assertEqual(self.chip.aborts, 1)

    def test_failed_clear_is_fatal_and_never_sends_pn532_frame(self):
        self.clear_status = 64
        with self.assertRaisesRegex(RuntimeError, 'invalid request'):
            self.driver.init()
        self.assertFalse(self.writes)
        self.assertTrue(self.driver._faulted)
        self.assertIsNone(self.driver._serial)

    def test_probe_receive_error_latches_driver_until_explicit_init(self):
        self.driver.probe_start()
        self.reactor.advance(.020)
        self.port._handle_rx(dict(epoch=self.port._rx_epoch,
                                  sequence=999, status=0, data=b'bad'))
        self.assertFalse(self.driver.probe_poll())
        self.assertTrue(self.driver._faulted)
        count = len(self.writes)
        self.assertFalse(self.driver.probe_start())
        self.assertEqual(len(self.writes), count)
        self.driver.init()
        self.assertTrue(self.driver.is_alive())
        self.mcu.create_oid.assert_called_once()

    def test_clear_exception_is_not_swallowed_and_write_is_not_attempted(self):
        self.driver._open()
        self.port.reset_input_buffer = Mock(side_effect=IOError('clear failed'))
        with self.assertRaisesRegex(RuntimeError, 'clear failed'):
            self.driver._send([0x4A, 1, 0])
        self.assertFalse(self.writes)
        self.assertTrue(self.driver._faulted)
