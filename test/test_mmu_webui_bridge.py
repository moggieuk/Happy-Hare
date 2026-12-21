# Happy Hare test harness - the Moonraker-compatible API that lets a real Mainsail/Fluidd talk to
# the simulator (test/hh/webui_bridge.py, `make console ARGS=--serve`).
#
# A raw socket stands in for the browser: it does the websocket handshake, sends JSON-RPC and
# reads what the bridge pushes. The bridge only ever touches the session from service(), so the
# tests call that from this thread exactly as the console's idle tick does.
#
#   ./venv/bin/python -m unittest test.test_mmu_webui_bridge
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import base64
import json
import logging
import os
import select
import socket
import struct
import time
import unittest

from test.hh import session
from test.hh.webui_bridge import WebUiBridge

logging.getLogger().setLevel(logging.CRITICAL)

TIP_AT_GATE = -40.0


class WebSocketClient:
    """The least a browser does: handshake, masked text frames out, unmasked text frames in."""

    def __init__(self, port):
        self.sock = socket.create_connection(('127.0.0.1', port), timeout=5)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall(('GET /websocket HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nUpgrade: websocket\r\n'
                           'Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n'
                           'Sec-WebSocket-Version: 13\r\n\r\n' % (port, key)).encode())
        head = b''
        while b'\r\n\r\n' not in head:
            head += self.sock.recv(1)
        self.handshake = head.decode()
        self.next_id = 0

    def send(self, method, **params):
        self.next_id += 1
        payload = json.dumps({'jsonrpc': '2.0', 'id': self.next_id, 'method': method,
                              'params': params}).encode()
        mask = os.urandom(4)
        header = bytes([0x81]) + (bytes([0x80 | len(payload)]) if len(payload) < 126
                                  else bytes([0x80 | 126]) + struct.pack('>H', len(payload)))
        self.sock.sendall(header + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(payload)))
        return self.next_id

    def _read(self, n):
        buf = b''
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError('closed')
            buf += chunk
        return buf

    def receive(self):
        n = self._read(2)[1] & 0x7F
        if n == 126:
            n = struct.unpack('>H', self._read(2))[0]
        elif n == 127:
            n = struct.unpack('>Q', self._read(8))[0]
        return json.loads(self._read(n))

    def close(self):
        self.sock.close()


class WebUiBridgeTestCase(unittest.TestCase):
    PROFILE = 'boxturtle'

    def setUp(self):
        self.hh = session(self.PROFILE)
        self.hh.boot(calibrate=True)
        self.bridge = WebUiBridge(self.hh, self.hh.run_gcode, port=0).start()
        self.client = WebSocketClient(self.bridge.port)

    def tearDown(self):
        self.client.close()
        self.bridge.close()
        self.hh.close()

    def serve(self, until, timeout=5.0):
        """Service the inbox from this thread until `until()` is true."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.bridge.service()
            if until():
                return
            time.sleep(0.01)
        self.fail('bridge never produced the expected result')

    def call(self, method, **params):
        request_id = self.client.send(method, **params)
        self.serve(lambda: select.select([self.client.sock], [], [], 0)[0])
        while True:
            reply = self.client.receive()
            if reply.get('id') == request_id:
                return reply


class TestWebUiBridge(WebUiBridgeTestCase):
    def test_motion_delivery_handles_ack_but_defers_commands(self):
        batch = self.call('server.mmu.telemetry.subscribe')['result']
        self.hh.mmu.movement_telemetry.state('cut')
        self.bridge.inbox.put((None, json.dumps(dict(method='printer.gcode.script',
                                                    params=dict(script='MMU_LOAD'))), None))
        conn = next(iter(self.bridge.clients))
        self.bridge.inbox.put((conn, json.dumps(dict(method='server.mmu.telemetry.ack', params=dict(
            stream_id=batch['stream_id'], delivery_id=batch['delivery_id']))), None))
        self.bridge._next_telemetry = 0
        self.bridge.service_during_move()
        self.assertTrue(self.bridge.has_pending_requests())
        self.assertEqual(len(self.bridge._deferred_requests), 1)
        self.client.receive()  # Acknowledgement reply precedes the next delivery.
        notification = self.client.receive()
        self.assertEqual(notification['method'], 'notify_mmu_telemetry')
        self.assertTrue(any(r.get('event') == 'cut' for r in notification['params'][0]['records']))

    def test_a_view_can_open_the_telemetry_stream_during_a_move(self):
        request_id = self.client.send('server.mmu.telemetry.subscribe')
        deadline = time.monotonic() + 5.
        while not self.bridge.inbox.qsize() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.bridge.service_during_move()
        self.assertFalse(self.bridge.has_pending_requests())
        reply = self.client.receive()
        self.assertEqual(reply['id'], request_id)
        self.assertTrue(reply['result']['records'])

    def test_a_client_can_connect_and_subscribe_during_a_move(self):
        sent = [self.client.send('sim.console.setup'),
                self.client.send('printer.objects.subscribe', objects=dict(mmu=['filament_pos'])),
                self.client.send('sim.console.realtime', factor=0.5)]
        deadline = time.monotonic() + 5.
        while self.bridge.inbox.qsize() < len(sent) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.bridge.service_during_move()
        self.assertFalse(self.bridge.has_pending_requests())
        replies = [self.client.receive() for _ in sent]
        self.assertEqual([r['id'] for r in replies], sent)
        self.assertEqual(replies[0]['result']['connection_kind'], 'simulator')
        self.assertEqual(replies[1]['result']['status'], dict(mmu=dict(filament_pos=self.hh.mmu.filament_pos)))

    def test_status_changes_are_pushed_during_a_move(self):
        self.call('printer.objects.subscribe', objects=dict(mmu=['filament_pos']))
        self.hh.mmu.filament_pos += 1
        self.bridge._next_status = 0
        self.bridge.service_during_move()
        notification = self.client.receive()
        self.assertEqual(notification['method'], 'notify_status_update')
        self.assertEqual(notification['params'][0], dict(mmu=dict(filament_pos=self.hh.mmu.filament_pos)))

    def test_a_finished_command_is_reported_on_the_next_status_tick(self):
        self.call('printer.objects.subscribe', objects=dict(mmu=['gate']))
        self.bridge._next_status = float('inf')
        self.call('printer.gcode.script', script='MMU_SELECT GATE=2')
        request_id = self.client.send('server.info')
        seen = []
        while not seen or seen[-1].get('id') != request_id:
            self.serve(lambda: select.select([self.client.sock], [], [], 0)[0])
            seen.append(self.client.receive())
        self.assertNotIn('notify_status_update', [m.get('method') for m in seen])
        self.bridge._next_status = 0
        self.bridge.service()
        update = self.client.receive()
        while update.get('method') != 'notify_status_update':
            update = self.client.receive()
        self.assertEqual(update['params'][0], dict(mmu=dict(gate=2)))

    def test_telemetry_subscription_ack_and_unsubscribe(self):
        batch = self.call('server.mmu.telemetry.subscribe')['result']
        self.assertEqual(batch['records'][0]['event'], 'session')
        self.hh.mmu.movement_telemetry.state('cut')
        self.bridge.telemetry_stream.pump()
        self.assertIsNotNone(self.bridge.telemetry_stream.clients[next(iter(self.bridge.clients))]['inflight'])
        self.call('server.mmu.telemetry.ack', stream_id=batch['stream_id'], delivery_id=batch['delivery_id'])
        self.bridge.telemetry_stream.pump()
        self.serve(lambda: select.select([self.client.sock], [], [], 0)[0])
        notification = self.client.receive()
        self.assertEqual(notification['method'], 'notify_mmu_telemetry')
        self.assertTrue(any(r.get('event') == 'cut'
                            for r in notification['params'][0]['records']))
        self.call('server.mmu.telemetry.unsubscribe')
        self.assertEqual(self.bridge.telemetry_stream.clients, {})

    def test_handshake_completes_and_the_server_reports_klippy_ready(self):
        self.assertIn('101 Switching Protocols', self.client.handshake)
        info = self.call('server.info')['result']
        self.assertEqual(info['klippy_state'], 'ready')
        self.assertTrue(info['klippy_connected'])

    def test_objects_include_the_mmu_with_its_status(self):
        self.assertIn('mmu', self.call('printer.objects.list')['result']['objects'])
        status = self.call('printer.objects.query', objects={'mmu': ['print_state', 'pause_hint']})['result']['status']
        self.assertEqual(set(status['mmu']), {'print_state', 'pause_hint'})
        self.assertEqual(status['mmu']['pause_hint'], '')

    def test_unknown_method_is_a_json_rpc_error_and_is_counted(self):
        reply = self.call('machine.made_up')
        self.assertEqual(reply['error']['code'], -32601)
        self.assertEqual(self.bridge.unsupported['machine.made_up'], 1)

    def test_gcode_script_runs_in_the_session(self):
        mark = len(self.hh.gcode.executed)
        self.assertEqual(self.call('printer.gcode.script', script='MMU_STATUS')['result'], 'ok')
        self.assertIn('MMU_STATUS', self.hh.gcode.executed[mark:])

    def test_subscription_pushes_only_what_changed(self):
        self.call('printer.objects.subscribe', objects={'mmu': ['print_state']})
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.hh.run_gcode('MMU_PRINT_START')
        self.bridge.push_status()
        update = self.client.receive()
        self.assertEqual(update['method'], 'notify_status_update')
        self.assertEqual(update['params'][0]['mmu']['print_state'], self.hh.mmu.psm.print_state)

    def request(self, method, path='/printer/info', headers=None, body=None):
        import http.client
        conn = http.client.HTTPConnection('127.0.0.1', self.bridge.port, timeout=5)
        conn.putrequest(method, path, skip_host=True)
        for name, value in {'Host': '127.0.0.1:%d' % self.bridge.port, **(headers or {})}.items():
            conn.putheader(name, value)
        conn.putheader('Content-Length', str(len(body or b'')))
        conn.endheaders(body)
        response = conn.getresponse()
        status, allow = response.status, response.getheader('Access-Control-Allow-Origin')
        conn.close()
        return status, allow

    def test_pages_from_elsewhere_cannot_use_the_bridge(self):
        self.assertEqual(self.request('GET', headers={'Origin': 'https://example.com'})[0], 403)
        self.assertEqual(self.request('POST', headers={'Origin': 'https://example.com'}, body=b'{}')[0], 403)
        self.assertEqual(self.request('OPTIONS', headers={'Origin': 'https://example.com'})[0], 403)
        self.assertEqual(self.request('GET', headers={'Host': 'attacker.example'})[0], 403)   # DNS rebinding

    def test_local_pages_are_allowed_and_get_their_own_origin_back(self):
        self.assertEqual(self.request('OPTIONS', headers={'Origin': 'http://localhost:8000'}), (204, 'http://localhost:8000'))

    def test_oversized_bodies_are_refused(self):
        from test.hh.webui_bridge import MAX_BODY_BYTES
        import http.client
        conn = http.client.HTTPConnection('127.0.0.1', self.bridge.port, timeout=5)
        conn.putrequest('POST', '/printer/info', skip_host=True)
        conn.putheader('Host', '127.0.0.1:%d' % self.bridge.port)
        conn.putheader('Content-Length', str(MAX_BODY_BYTES + 1))
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 413)
        conn.close()

    def test_unmasked_websocket_frames_close_the_connection(self):
        self.client.sock.sendall(bytes([0x81, 2]) + b'{}')
        with self.assertRaises((ConnectionError, OSError)):
            self.client.receive()

    def test_http_database_item_is_served_like_moonraker(self):
        import http.client, threading
        box = {}

        def post():
            conn = http.client.HTTPConnection('127.0.0.1', self.bridge.port, timeout=5)
            conn.request('POST', '/server/database/item',
                         json.dumps({'namespace': 'mainsail', 'key': 'a.b', 'value': 3}))
            box['status'] = conn.getresponse().status
            conn.close()

        thread = threading.Thread(target=post)
        thread.start()
        self.serve(lambda: not thread.is_alive())
        self.assertEqual(box['status'], 200)
        self.assertEqual(self.call('server.database.get_item', namespace='mainsail', key='a.b')['result']['value'], 3)


class TestPauseDialogReachesTheUi(WebUiBridgeTestCase):
    def setUp(self):
        super().setUp()
        for gate in (0, 1):
            self.hh.place_filament(gate, position=TIP_AT_GATE)
            self.hh.run_gcode('MMU_PRELOAD GATE=%d' % gate)
        self.hh.heat_extruder(220)
        self.hh.gcode.register_output_handler(self.bridge.host_output) # All output, as Moonraker relays it

    def pushed(self):
        lines = []
        self.client.sock.settimeout(0.2)
        try:
            while True:
                message = self.client.receive()
                if message.get('method') == 'notify_gcode_response':
                    lines.append(message['params'][0])
        except (socket.timeout, ConnectionError):
            pass
        return lines

    def test_error_dialog_arrives_as_action_prompt_lines_ending_in_show(self):
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.hh.run_gcode('MMU_PRINT_START')
        self.hh.run_gcode('MMU_PAUSE FORCE_IN_PRINT=1 MSG="Gate 1 jammed"')
        self.bridge.service()
        prompts = [l for l in self.pushed() if l.startswith('// action:prompt_')]
        self.assertEqual(prompts[0], '// action:prompt_begin Happy Hare Pause Notice')
        self.assertIn('// action:prompt_text Gate 1 jammed', prompts)
        self.assertNotIn('// action:prompt_text Print paused', prompts)
        self.assertTrue([p for p in prompts if p.startswith('// action:prompt_footer_button RESUME|RESUME|')], prompts)
        self.assertEqual(prompts[-1], '// action:prompt_show')

    def test_dialog_text_is_not_duplicated_into_the_terminal_console(self):
        self.hh.printer.lookup_object('print_stats').set_state('printing')
        self.hh.run_gcode('MMU_PRINT_START')
        mark = len(self.hh.gcode.console)
        self.hh.run_gcode('MMU_PAUSE FORCE_IN_PRINT=1 MSG="Gate 1 jammed"')
        self.assertFalse([m for m in self.hh.gcode.console[mark:] if m.startswith('action:prompt_')])




class TestConsoleSharedObjects(WebUiBridgeTestCase):
    PROFILE = 'ercf_vvd'

    def test_toolhead_edit_through_gcode_script_reaches_both_units(self):
        reply = self.call('printer.gcode.script', script='MMU_TEST_CONFIG UNIT=0 TOOLHEAD_RESIDUAL_FILAMENT=3')
        self.assertIn('result', reply)
        for unit in self.hh.mmu.mmu_machine.units:
            self.assertEqual(unit.toolhead_wrapper.p.toolhead_residual_filament, 3)

    def test_failed_script_is_an_error_reply(self):
        self.assertIn('error', self.call('printer.gcode.script', script='MMU_TEST_CONFIG UNIT=0 EXTRUDER_SWITCH_PIN=PA1'))


if __name__ == '__main__':
    unittest.main()
