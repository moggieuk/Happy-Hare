# MCU UART byte transport for PN532 readers. PN532 framing stays in the driver.
#
# Copyright (C) 2026 jacksky6 <43677241+jacksky6@users.noreply.github.com>
# This file may be distributed under the terms of the GNU GPLv3 license.

from collections import deque
import random
import threading


BRIDGE_VERSION = 1
MAX_FRAGMENT = 40
RX_BUFFER_SIZE = 4096
MAX_OPERATIONS = 32
REQUEST_TIMEOUT = 0.250
WRITE, CLEAR_RX, QUIET = 1, 2, 3
QUERY = 'pn532_uart_query oid=%c sequence=%u operation=%c data=%*s'
RESULT = 'pn532_uart_result oid=%c sequence=%u status=%c data=%*s'
RX_DATA = 'pn532_uart_rx oid=%c epoch=%u sequence=%u status=%c data=%*s'
STATUS_FLAGS = (
    'RX buffer overflow', 'UART overrun', 'UART framing error',
    'UART noise', 'UART parity error', 'TX buffer full', 'invalid request',
)


class MCUUARTTransport:
    """One configured MCU port, with a reopenable, non-blocking serial handle.

    All public I/O runs on the reactor. Serial-thread callbacks only update
    bounded receive state or schedule one completion per outstanding command.
    A clear and subsequent writes are confirmed in order; read() never queries
    the MCU or waits, and does not expose an unconfirmed exchange.
    """

    def __init__(self, config):
        printer = config.get_printer()
        self._section = config.get_name()
        self._config_error = config.error
        self._reactor = printer.get_reactor()
        mcu_name = config.get('uart_mcu').strip()
        if not mcu_name:
            raise config.error('[%s]: uart_mcu must name an MCU' % self._section)
        mcu_section = 'mcu' if mcu_name == 'mcu' else 'mcu ' + mcu_name
        self._mcu = printer.lookup_object(mcu_section, None)
        if self._mcu is None:
            raise config.error("[%s]: uart_mcu '%s' has no [%s] section"
                               % (self._section, mcu_name, mcu_section))
        self._channel = config.getint('uart_channel', minval=0, maxval=3)
        self.port_name = '%s:uart%d' % (mcu_name, self._channel)
        # Printer-scoped, like the existing NFC serial/software-I2C registries:
        # all units share it, while a Klipper restart creates a fresh registry.
        registry = getattr(printer, '_mmu_nfc_uart_ports', None)
        if registry is None:
            registry = printer._mmu_nfc_uart_ports = {}
        key = (self._mcu, self._channel)
        if key in registry:
            raise config.error('[%s] and [%s] use the same MCU UART port %s'
                               % (self._section, registry[key], self.port_name))
        registry[key] = self._section
        self._oid = self._mcu.create_oid()
        self._cmd = None
        self._opened = self._shutdown = False
        self._sequence = random.getrandbits(32)
        self._queue = deque()
        self._pending = None
        self._timer = self._reactor.register_timer(self._on_timer)
        self._lock = threading.Lock()
        self._error = None
        self._rx_buffer = bytearray()
        self._rx_epoch = None
        self._rx_sequence = 0
        self._mcu.register_config_callback(self._build_config)
        printer.register_event_handler('klippy:shutdown', self._handle_shutdown)
        printer.register_event_handler('klippy:disconnect', self._handle_shutdown)

    def _build_config(self):
        constants = self._mcu.get_constants()
        if (constants.get('PN532_UART_BRIDGE_VERSION') != BRIDGE_VERSION
                or constants.get('PN532_UART_BRIDGE_RX_PUSH') != 1
                or constants.get('PN532_UART_BRIDGE_FRAGMENT') != MAX_FRAGMENT):
            raise self._config_error(
                '[%s]: %s requires PN532 UART bridge protocol %d with RX push '
                'and %d-byte fragments; install matching bridge firmware'
                % (self._section, self.port_name, BRIDGE_VERSION, MAX_FRAGMENT))
        self._mcu.add_config_cmd('config_pn532_uart oid=%d channel=%d'
                                 % (self._oid, self._channel))
        self._cmd = self._mcu.lookup_command(
            QUERY, cq=self._mcu.alloc_command_queue())
        for callback, fmt in ((self._handle_result, RESULT),
                              (self._handle_rx, RX_DATA)):
            if hasattr(self._mcu, 'register_serial_response'):
                self._mcu.register_serial_response(callback, fmt, self._oid)
            else:
                self._mcu.register_response(callback, fmt.split()[0], self._oid)

    def _io_error(self, message):
        return IOError('[%s] %s: %s'
                       % (self._section, self.port_name, message))

    @staticmethod
    def _status_error(status):
        names = [name for bit, name in enumerate(STATUS_FLAGS)
                 if status & (1 << bit)]
        return 'status 0x%02x (%s)' % (status, ', '.join(names) or 'unknown')

    def _check(self):
        with self._lock:
            error = self._error
        if error:
            raise self._io_error(error)
        if self._shutdown or not self._opened or self._cmd is None:
            raise self._io_error('bridge is unavailable')

    def open(self):
        if self._shutdown or self._cmd is None or self._mcu.is_fileoutput():
            raise self._io_error('bridge is unavailable')
        if not self._opened:
            with self._lock:
                self._error = None
            self._opened = True
        return self

    def close(self):
        self._opened = False
        self._queue.clear()
        with self._lock:
            self._rx_epoch = None
            self._rx_buffer.clear()
        # Keep a command already sent until its confirmation/timeout. Reopening
        # must not send a new exchange ahead of that outstanding command.

    def _handle_shutdown(self):
        self._shutdown = True
        self.close()
        self._pending = None
        self._reactor.update_timer(self._timer, self._reactor.NEVER)

    def _fail(self, message):
        self._queue.clear()
        self._pending = None
        with self._lock:
            self._error = self._error or message
            self._rx_epoch = None
            self._rx_buffer.clear()
        self._reactor.update_timer(self._timer, self._reactor.NEVER)

    def _enqueue(self, operations):
        self._check()
        if len(self._queue) + bool(self._pending) + len(operations) > MAX_OPERATIONS:
            self._fail('UART operation queue full')
            self._check()
        self._queue.extend(operations)
        self._send_next()
        self._check()

    def _send_next(self):
        if self._pending is not None or not self._queue or not self._opened:
            return
        with self._lock:
            error = self._error
        if error:
            self._fail(error)
            return
        operation, data = self._queue.popleft()
        self._sequence = (self._sequence + 1) & 0xffffffff
        deadline = self._reactor.monotonic() + (
            data if operation == QUIET else REQUEST_TIMEOUT)
        pending = [self._sequence, operation, deadline, None]
        with self._lock:
            self._pending = pending
            if operation == CLEAR_RX:
                # Install before sending: new RX may precede the confirmation.
                self._rx_epoch = self._sequence
                self._rx_sequence = 0
                self._rx_buffer.clear()
        self._reactor.update_timer(self._timer, deadline)
        if operation != QUIET:
            try:
                self._cmd.send([self._oid, self._sequence, operation, data])
            except Exception as exc:
                self._fail('MCU send failed: %s' % exc)

    def _handle_result(self, params):
        with self._lock:
            pending = self._pending
            if (self._shutdown or pending is None or pending[1] == QUIET
                    or params['sequence'] != pending[0] or pending[3] is not None):
                return
            pending[3] = params
        self._reactor.register_async_callback(
            lambda eventtime: self._finish(pending))

    def _finish(self, pending):
        if self._pending is not pending:
            return  # A late callback after timeout, shutdown or another exchange.
        self._pending = None
        self._reactor.update_timer(self._timer, self._reactor.NEVER)
        if pending[3]['status']:
            self._fail(self._status_error(pending[3]['status']))
        else:
            self._send_next()

    def _on_timer(self, eventtime):
        pending = self._pending
        if pending is None:
            return self._reactor.NEVER
        if pending[1] == QUIET:
            self._pending = None
            self._send_next()
        elif pending[3] is not None:
            self._finish(pending)
        else:
            self._fail('MCU response timed out (operation %d)' % pending[1])
        # update_timer() inside a running timer is ignored by Klipper.
        return (self._pending[2] if self._pending is not None
                else self._reactor.NEVER)

    def _handle_rx(self, params):
        with self._lock:
            if (not self._opened or self._shutdown or self._error
                    or self._rx_epoch is None or params['epoch'] != self._rx_epoch):
                return
            data = bytes(params['data'])
            error = None
            if params['sequence'] != self._rx_sequence:
                error = 'RX report sequence mismatch (expected %d, got %d)' % (
                    self._rx_sequence, params['sequence'])
            elif params['status']:
                error = self._status_error(params['status'])
            elif len(data) > MAX_FRAGMENT:
                error = 'RX report exceeds firmware fragment limit'
            elif len(self._rx_buffer) + len(data) > RX_BUFFER_SIZE:
                error = 'host RX buffer overflow'
            if error:
                self._error = error
                self._rx_buffer.clear()
            else:
                self._rx_sequence = (self._rx_sequence + 1) & 0xffffffff
                self._rx_buffer.extend(data)

    def write(self, data):
        data = bytes(data)
        self._enqueue([(WRITE, data[i:i + MAX_FRAGMENT])
                       for i in range(0, len(data), MAX_FRAGMENT)])
        return len(data)

    def reset_input_buffer(self, quiet_time=0.):
        self._check()
        # Immediately discard old reports, including while the clear is queued.
        with self._lock:
            self._rx_epoch = None
            self._rx_buffer.clear()
        operations = [(QUIET, quiet_time)] if quiet_time else []
        self._enqueue(operations + [(CLEAR_RX, b'')])

    def read(self, size=256):
        self._check()
        if size < 0:
            raise ValueError('size must be nonnegative')
        with self._lock:
            if self._error:
                raise self._io_error(self._error)
            # Retain early new-epoch data, but do not expose it until every
            # preceding clear/write has succeeded. Never wait here.
            if self._pending is not None or self._queue:
                return b''
            if self._rx_epoch is None:
                raise self._io_error('RX is not synchronized; clear RX first')
            data = bytes(self._rx_buffer[:size])
            del self._rx_buffer[:size]
            return data

    def flush(self):
        """Wait cooperatively for writes/clears, only outside homing probes."""
        self._check()
        while self._pending is not None or self._queue:
            self._reactor.pause(self._reactor.monotonic() + 0.001)
            self._check()
