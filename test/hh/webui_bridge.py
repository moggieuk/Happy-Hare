# Happy Hare test harness - a Moonraker-compatible API so a real Mainsail/Fluidd can talk to
# the simulated printer.
#
# WHAT IT IS FOR. Everything the web UIs show about Happy Hare (the MMU panel, the pause
# dialog, the console) is driven by Moonraker's JSON-RPC websocket. This serves just enough of
# that API from the harness that an unmodified Mainsail connects, renders the live MMU state,
# pops the real pause dialog Happy Hare sends, and sends its button
# presses back as gcode. It is a development and documentation aid, not a Moonraker clone:
# unknown methods get a JSON-RPC error and are logged so the gap is visible.
#
# THREADING. Sockets are served from threads, but the simulated printer is single threaded
# and must only be touched from the console's thread. Threads therefore never execute
# anything: they parse a request and put it on `inbox`. The console calls service() between
# keystrokes (from its idle tick), which runs the queued requests and writes the replies.
# Pushes the other way (gcode output, status changes) are plain socket writes, so they are
# safe from any thread.
#
# Standard library only: the harness has no websocket dependency and `make test` must not
# gain one.
#
# This file may be distributed under the terms of the GNU GPLv3 license.

import base64
import collections
import hashlib
import http.server
import json
import os
import queue
import pathlib
import select
import shutil
import socket
import tempfile
import re

from test.hh.console_support import ConsoleSupport
import struct
import sys
import threading
import time
import urllib.parse

WS_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'
RPC_METHOD_NOT_FOUND = -32601
RPC_SERVER_ERROR = -32000
STATUS_PERIOD = 0.25                # seconds between notify_status_update pushes, as Klipper's subscriptions
REQUEST_TIMEOUT = 20.0              # an HTTP caller waits this long for the console thread
GCODE_STORE_LINES = 1000
MAX_MESSAGE_BYTES = 8_000_000      # one WebSocket message; a configuration upload is the largest legitimate one
MAX_BODY_BYTES = 8_000_000         # an HTTP request body
SEND_TIMEOUT = 5.0                 # a client that stops reading is dropped after this
LOOPBACK_HOSTS = {'localhost', '127.0.0.1', '::1'}


def simulator_stream(mmu, capture):
    """The printer's stream, but over a capture the simulator owns: it keeps recording while no browser is
    connected, so one that connects later can replay from the start, and it survives a profile restart."""
    import uuid
    from extras.mmu.telemetry.stream import TelemetryStream

    class SimulatorStream(TelemetryStream):
        def __init__(self, mmu, capture):
            super().__init__(mmu)
            self.capture = capture
            self._attach(capture)

        def _idle(self):
            pass

        def _fold(self):
            pass  # Acknowledged records stay, for the next browser; the capture's own limit bounds them

        def _renew_capture(self):
            pass

        def reset_capture(self, mmu, capture):
            """Keep connected consumers, but replace a restarted simulator's source."""
            self.mmu, self.capture = mmu, capture
            self._attach(capture)
            self.stream_id = uuid.uuid4().hex
            for client in self.clients.values():
                client.update(after=None, inflight=None)

    return SimulatorStream(mmu, capture)


CONSOLE_REPO = 'https://github.com/moggieuk/Happy-Hare-Console.git'
CONSOLE_MISSING = ('The Happy Hare Console was not found at %%s\n\n'
                   'Clone it beside this checkout and build it:\n\n    git clone %s\n    make -C Happy-Hare-Console build\n\n'
                   'or set HH_CONSOLE_DIR to the built folder (dist) of a checkout elsewhere.\n' % CONSOLE_REPO)
CONSOLE_CHECKOUT = pathlib.Path(__file__).resolve().parents[3] / 'Happy-Hare-Console'


def console_dir():
    """The Console's web folder: HH_CONSOLE_DIR, else what a Happy-Hare-Console checkout beside this one builds."""
    named = os.environ.get('HH_CONSOLE_DIR')
    if named:
        return pathlib.Path(named).expanduser()
    # Before it had a build the site was the checkout's console folder
    unbuilt = CONSOLE_CHECKOUT / 'console'
    return unbuilt if (unbuilt / 'index.html').is_file() else CONSOLE_CHECKOUT / 'dist'


class RpcError(Exception):
    def __init__(self, message, code=RPC_SERVER_ERROR):
        super().__init__(message)
        self.code = code


class WebSocketConnection:
    """One connected client. Frames out are unmasked, frames in are masked (RFC 6455)."""

    def __init__(self, sock):
        self.sock = sock
        self.lock = threading.Lock()
        self.open = True

    def send_text(self, text):
        self._send(0x1, text.encode('utf-8'))

    def close(self):
        if self.open:
            try:
                self._send(0x8, b'')
            except OSError:
                pass
            self.open = False

    def _send_all(self, data):
        view, deadline = memoryview(data), time.monotonic() + SEND_TIMEOUT
        while view:
            _, writable, _ = select.select([], [self.sock], [], max(0., deadline - time.monotonic()))
            if not writable:
                raise OSError('client stopped reading')
            try:
                view = view[self.sock.send(view, socket.MSG_DONTWAIT):]
            except BlockingIOError:
                pass

    def _send(self, opcode, payload):
        if not self.open:
            return
        header = bytearray([0x80 | opcode])
        n = len(payload)
        if n < 126:
            header.append(n)
        elif n < 1 << 16:
            header += bytes([126]) + struct.pack('>H', n)
        else:
            header += bytes([127]) + struct.pack('>Q', n)
        with self.lock:
            try:
                self._send_all(bytes(header) + payload)
            except OSError:
                self.open = False

    def _read(self, n):
        buf = b''
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError('closed')
            buf += chunk
        return buf

    def messages(self):
        """Yield each complete text message, answering pings, until the peer closes."""
        message = b''
        while True:
            b0, b1 = self._read(2)
            fin, opcode = b0 & 0x80, b0 & 0x0F
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack('>H', self._read(2))[0]
            elif n == 127:
                n = struct.unpack('>Q', self._read(8))[0]
            if not b1 & 0x80:
                raise ConnectionError('client frames must be masked')
            if len(message) + n > MAX_MESSAGE_BYTES:
                raise ConnectionError('message too large')
            mask = self._read(4)
            payload = self._read(n)
            payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
            if opcode == 0x8:
                return
            if opcode == 0x9:
                self._send(0xA, payload)
                continue
            if opcode == 0xA:
                continue
            message += payload                    # text, binary or continuation
            if fin:
                yield message.decode('utf-8', 'replace')
                message = b''


class _Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A browser tab closing mid-request is routine, not worth a traceback
        if not isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            super().handle_error(request, client_address)


class WebUiBridge:
    """
    A Moonraker-compatible server over a harness session.

    `session` is the harness Session. `run_gcode(script)` is how a script from the UI is
    executed - the console passes its own so output streams to the terminal as usual.
    """

    def __init__(self, session, run_gcode, port=7125, host='127.0.0.1', log=None):
        self.session = session
        self.run_gcode = run_gcode
        self.port = port
        self.host = host
        self.log = log or (lambda text: None)
        self.inbox = queue.Queue()
        self._deferred_requests = []
        self.clients = set()
        self.subscriptions = {}                   # connection -> {object: fields or None}
        self.last_sent = {}                       # connection -> {object: status}
        self.database = {}                        # namespace -> {key: value}
        self.gcode_store = collections.deque(maxlen=GCODE_STORE_LINES)
        self.unsupported = collections.Counter()  # method -> times asked for
        self._sent_active_spool = None            # the active spool the pages were last told of
        self.started = time.time()
        self._next_status = 0.0
        self._next_telemetry = 0.0
        self._server = None
        self.console_support = ConsoleSupport(session)
        self.telemetry_stream = simulator_stream(session.mmu, self.console_support.telemetry_capture)
        self.restart_profile = None
        # The interactive console has its own: how fast moves are shown, not their simulated time
        self.set_realtime = lambda factor: self.session.set_pacing(factor)
        self.realtime = lambda: self.session.pacing
        self.profile_name = ""
        self.uploads = tempfile.TemporaryDirectory(prefix="hh-console-")
        self._upload_root = None                  # The configuration directory the running session was booted from, if uploaded

    @property
    def telemetry_capture(self):
        return self.console_support.telemetry_capture

    # -- lifecycle -------------------------------------------------------------
    def start(self):
        bridge = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = 'HTTP/1.1'

            def log_message(self, *args):
                pass

            def do_OPTIONS(self):
                if not bridge._trusted(self):
                    return bridge._refuse(self)
                self.send_response(204)
                self._cors()
                self.send_header('Content-Length', '0')
                self.end_headers()

            def do_GET(self):
                if not bridge._trusted(self):
                    return bridge._refuse(self)
                if self.headers.get('Upgrade', '').lower() == 'websocket':
                    bridge._serve_websocket(self)
                else:
                    bridge._serve_http(self, None)

            def do_POST(self):
                if not bridge._trusted(self):
                    return bridge._refuse(self)
                try:
                    n = int(self.headers.get('Content-Length') or 0)
                except ValueError:
                    n = -1
                if not 0 <= n <= MAX_BODY_BYTES:
                    return bridge._refuse(self, 413 if n > 0 else 400, 'Bad request body')
                bridge._serve_http(self, self.rfile.read(n) if n else b'')

            def _cors(self):
                # Only a page the bridge trusts (see _trusted) ever gets this far, so echo its origin.
                self.send_header('Access-Control-Allow-Origin', self.headers.get('Origin') or '*')
                self.send_header('Vary', 'Origin')
                self.send_header('Access-Control-Allow-Headers', 'Content-Type')
                self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')

        try:
            self._server = _Server((self.host, self.port), Handler)
        except OSError:
            self.console_support.close()
            self.uploads.cleanup()
            raise
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()
        return self

    def close(self):
        self.telemetry_stream.close()
        self.console_support.close()
        self.uploads.cleanup()
        for conn in list(self.clients):
            conn.close()
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None

    # -- socket side (any thread) ----------------------------------------------
    def _trusted(self, handler):
        """A request is from this machine's own pages: web pages elsewhere must not be able to drive the console.
        Cross-site requests are caught by Origin, DNS rebinding by Host. Serving beyond localhost
        (--serve-host) is a deliberate choice, so then only the origin must match the host asked for."""
        host = urllib.parse.urlparse('//' + handler.headers.get('Host', '')).hostname
        local = self.host in LOOPBACK_HOSTS
        if local and host not in LOOPBACK_HOSTS:
            return False
        origin = handler.headers.get('Origin')
        if origin is None:
            return True
        origin_host = urllib.parse.urlparse(origin).hostname
        return origin_host in LOOPBACK_HOSTS or origin_host == host

    @staticmethod
    def _refuse(handler, status=403, text='Forbidden'):
        data = text.encode()
        handler.send_response(status)
        handler.send_header('Content-Type', 'text/plain')
        handler.send_header('Content-Length', str(len(data)))
        handler.send_header('Connection', 'close')
        handler.end_headers()
        handler.wfile.write(data)
        handler.close_connection = True

    def _serve_websocket(self, handler):
        key = handler.headers.get('Sec-WebSocket-Key', '')
        if not key:
            return self._refuse(handler, 400, 'Missing WebSocket key')
        accept = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        handler.send_response(101, 'Switching Protocols')
        handler.send_header('Upgrade', 'websocket')
        handler.send_header('Connection', 'Upgrade')
        handler.send_header('Sec-WebSocket-Accept', accept)
        handler.end_headers()
        handler.wfile.flush()
        conn = WebSocketConnection(handler.connection)
        self.clients.add(conn)
        self.log('web UI connected')
        try:
            for text in conn.messages():
                self.inbox.put((conn, text, None))
        except (OSError, ConnectionError):
            pass
        finally:
            self.clients.discard(conn)
            self.subscriptions.pop(conn, None)
            self.last_sent.pop(conn, None)
            conn.open = False
            handler.close_connection = True
            self.log('web UI disconnected')

    def _serve_http(self, handler, body):
        parsed = urllib.parse.urlparse(handler.path)
        params = {k: v[-1] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        if body:
            try:
                sent = json.loads(body)
            except ValueError:
                sent = None
            if isinstance(sent, dict):
                params.update(sent)
        # The Happy Hare Console (a repository of its own): index plus its flat modules and stylesheet.
        # The page uses relative URLs, so the directory form of the address is required.
        if parsed.path == '/sim/console':
            handler.send_response(301)
            handler.send_header('Location', '/sim/console/')
            handler.send_header('Content-Length', '0')
            handler.end_headers()
            return
        web_dir = console_dir()
        name = 'index.html' if parsed.path == '/sim/console/' else parsed.path.removeprefix('/sim/console/')
        if parsed.path.startswith('/sim/console') and re.fullmatch(r'index\.html|[\w-]+\.(js|css)', name) \
                and (web_dir / name).is_file():
            self._reply(handler, 200, (web_dir / name).read_bytes(),
                        {'js': 'text/javascript', 'css': 'text/css'}.get(name.rsplit('.', 1)[-1], 'text/html'))
            return
        if parsed.path == '/sim/console/':
            self._reply(handler, 404, (CONSOLE_MISSING % web_dir).encode(), 'text/plain; charset=utf-8')
            return
        method = parsed.path.strip('/').replace('/', '.')
        if method == 'server.database.item':
            method = 'server.database.get_item' if body is None else 'server.database.post_item'
        if method == 'server.spoolman.spool_id':
            method = 'server.spoolman.get_spool_id' if body is None else 'server.spoolman.post_spool_id'
        done = threading.Event()
        box = {}
        request = json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
        self.inbox.put((None, request, (done, box)))
        if done.wait(REQUEST_TIMEOUT) and 'result' in box:
            payload, status = json.dumps({'result': box['result']}, default=str), 200
        else:
            payload, status = json.dumps({'error': {'code': 404, 'message': box.get(
                'error', 'Not found: %s' % parsed.path)}}), 404
        self._reply(handler, status, payload.encode(), 'application/json', cors=True)

    @staticmethod
    def _reply(handler, status, data, content_type, no_store=False, cors=False):
        handler.send_response(status)
        handler.send_header('Content-Type', content_type)
        if no_store:
            handler.send_header('Cache-Control', 'no-store')
        handler.send_header('Content-Length', str(len(data)))
        if cors:
            handler._cors()
        handler.end_headers()
        handler.wfile.write(data)

    def _pump_telemetry(self, now):
        if now >= self._next_telemetry:
            self._next_telemetry = now + .25
            self.telemetry_stream.pump()

    def _pump_status(self, now):
        if self.clients and now >= self._next_status:
            self._next_status = now + STATUS_PERIOD
            self.push_status()

    def notify(self, method, params):
        text = json.dumps({'jsonrpc': '2.0', 'method': method, 'params': params}, default=str)
        for conn in list(self.clients):
            conn.send_text(text)

    # -- console side (single thread) ------------------------------------------
    def host_output(self, msg):
        """A line of gcode output, as Moonraker would relay it to the UI's console."""
        self.gcode_store.append({'message': msg, 'time': time.time(), 'type': 'response'})
        self.notify('notify_gcode_response', [msg])

    def has_pending_requests(self):
        return bool(self._deferred_requests or self.inbox.qsize())

    # What runs a printer command, or changes the machine: these wait for the command under way to end.
    # Everything else is answered at once, as Moonraker answers while Klipper is busy
    COMMAND_METHODS = frozenset((
        'printer.gcode.script', 'printer.print.pause', 'printer.print.resume', 'printer.print.cancel',
        'printer.firmware_restart', 'sim.console.sensor', 'sim.console.restart', 'server.spoolman.proxy'))

    def service_during_move(self):
        """Answer what only reads, and deliver completed moves and status changes, without executing
        another printer command: a client can connect and subscribe in the middle of one."""
        for _ in range(self.inbox.qsize()):
            try:
                item = self.inbox.get_nowait()
            except queue.Empty:
                break
            try:
                method = json.loads(item[1]).get('method')
            except (ValueError, AttributeError):
                method = None
            if method in self.COMMAND_METHODS:
                self._deferred_requests.append(item)
            else:
                self._handle(*item)
        now = time.monotonic()
        self._pump_telemetry(now)
        self._pump_status(now)                    # as Moonraker does while a command runs

    def service(self):
        """Run every queued request. Call from the thread that owns the session."""
        while True:
            try:
                conn, text, waiter = (self._deferred_requests.pop(0)
                                      if self._deferred_requests else self.inbox.get_nowait())
            except queue.Empty:
                break
            self._handle(conn, text, waiter)
        now = time.monotonic()
        self._pump_telemetry(now)
        self._pump_status(now)
        self._pump_active_spool()

    def _handle(self, conn, text, waiter):
        try:
            request = json.loads(text)
        except ValueError:
            return
        reply = {'jsonrpc': '2.0', 'id': request.get('id')}
        method = request.get('method', '')
        try:
            fn = getattr(self, 'rpc_' + method.replace('.', '_'), None)
            if fn is None:
                self.unsupported[method] += 1
                raise RpcError('Method not found: %s' % method, RPC_METHOD_NOT_FOUND)
            reply['result'] = fn(conn, request.get('params') or {})
        except RpcError as exc:
            reply['error'] = {'code': exc.code, 'message': str(exc)}
        except Exception as exc:                  # noqa: BLE001 - one bad request must not kill the console
            reply['error'] = {'code': RPC_SERVER_ERROR, 'message': '%s: %s' % (type(exc).__name__, exc)}
        if waiter is not None:
            done, box = waiter
            box.update({'result': reply['result']} if 'result' in reply
                       else {'error': reply['error']['message']})
            done.set()
        elif conn is not None:
            conn.send_text(json.dumps(reply, default=str))

    # -- status ----------------------------------------------------------------
    def _objects(self):
        return self.session.printer.objects

    def _status_of(self, name, fields=None):
        obj = self._objects().get(name)
        getter = getattr(obj, 'get_status', None)
        if getter is None:
            return None
        try:
            status = getter(self.session.reactor.monotonic())
        except Exception:                         # noqa: BLE001
            return None
        status = json.loads(json.dumps(status, default=str))
        if fields:
            status = {k: v for k, v in status.items() if k in fields}
        return status

    def _query(self, wanted):
        status = {}
        for name, fields in wanted.items():
            one = self._status_of(name, fields)
            if one is not None:
                status[name] = one
        return status

    def push_status(self):
        for conn, wanted in list(self.subscriptions.items()):
            now = self._query(wanted)
            before = self.last_sent.setdefault(conn, {})
            changed = {}
            for name, status in now.items():
                diff = {k: v for k, v in status.items() if before.get(name, {}).get(k, object()) != v}
                if diff:
                    changed[name] = diff
            if changed:
                self.last_sent[conn] = now
                conn.send_text(json.dumps({'jsonrpc': '2.0', 'method': 'notify_status_update',
                                           'params': [changed, self.session.reactor.monotonic()]},
                                          default=str))

    # -- Moonraker API ---------------------------------------------------------
    def rpc_server_connection_identify(self, conn, params):
        return {'connection_id': id(conn) & 0xFFFFFFFF}

    def rpc_server_info(self, conn, params):
        return {
            'klippy_connected': True, 'klippy_state': 'ready',
            'components': ['database', 'file_manager', 'klippy_apis', 'machine', 'history',
                           'mmu_server'] + (['spoolman'] if self._spoolman() is not None else []),
            'failed_components': [], 'registered_directories': ['config', 'gcodes'],
            'warnings': [], 'websocket_count': len(self.clients),
            'moonraker_version': 'v0.9.3-sim', 'missing_klippy_requirements': [],
            'api_version': [1, 5, 0], 'api_version_string': '1.5.0',
        }

    def rpc_server_config(self, conn, params):
        return {'config': {'server': {'host': self.host, 'port': self.port}}, 'orig': {},
                'files': []}

    def rpc_server_temperature_store(self, conn, params):
        return {}

    def rpc_server_gcode_store(self, conn, params):
        count = int(params.get('count', GCODE_STORE_LINES))
        return {'gcode_store': list(self.gcode_store)[-count:]}

    def rpc_server_database_list(self, conn, params):
        return {'namespaces': sorted(self.database), 'backups': []}

    def rpc_server_database_get_item(self, conn, params):
        value = self.database.get(params.get('namespace'), {})
        key = params.get('key')
        for part in filter(None, (key or '').split('.')):
            if not isinstance(value, dict) or part not in value:
                raise RpcError("Key '%s' in namespace '%s' not found" % (key, params.get('namespace')))
            value = value[part]
        return {'namespace': params.get('namespace'), 'key': key, 'value': value}

    def rpc_server_database_post_item(self, conn, params):
        space = self.database.setdefault(params.get('namespace'), {})
        parts = [p for p in (params.get('key') or '').split('.') if p]
        for part in parts[:-1]:
            space = space.setdefault(part, {})
        if parts:
            space[parts[-1]] = params.get('value')
        return {'namespace': params.get('namespace'), 'key': params.get('key'),
                'value': params.get('value')}

    rpc_server_database_delete_item = rpc_server_database_post_item

    def rpc_server_webcams_list(self, conn, params):
        return {'webcams': []}

    def rpc_server_announcements_list(self, conn, params):
        return {'entries': [], 'feeds': []}

    def rpc_server_sensors_list(self, conn, params):
        return {'sensors': {}}

    def rpc_machine_device_power_devices(self, conn, params):
        return {'devices': []}

    def _spoolman(self):
        """The session's fake Spoolman, where it has a Moonraker."""
        return getattr(getattr(self.session, 'moonraker', None), 'db', None)

    def _spoolman_component(self):
        """Moonraker's own [spoolman], which holds the active spool."""
        return getattr(getattr(getattr(self.session, 'moonraker', None), 'server', None), 'spoolman', None)

    def _active_spool(self):
        return getattr(self._spoolman_component(), 'spool_id', None)

    def _pump_active_spool(self):
        """Tell the pages when the active spool changes, whether Happy Hare or a page set it."""
        spool_id = self._active_spool()
        if spool_id != self._sent_active_spool:
            self._sent_active_spool = spool_id
            self.notify('notify_active_spool_set', [{'spool_id': spool_id}])

    def rpc_server_spoolman_status(self, conn, params):
        return {'spoolman_connected': self._spoolman() is not None, 'pending_reports': [],
                'spool_id': self._active_spool()}

    def rpc_server_spoolman_get_spool_id(self, conn, params):
        return {'spool_id': self._active_spool()}

    def rpc_server_spoolman_post_spool_id(self, conn, params):
        """A page picks the active spool, or clears it by sending none."""
        component, db = self._spoolman_component(), self._spoolman()
        if component is None or db is None:
            raise RpcError('Spoolman server not available')
        spool_id = params.get('spool_id')
        if spool_id is not None and spool_id not in db.spools:
            raise RpcError('Spool id %s not found' % spool_id)
        component.spool_id = spool_id
        self._pump_active_spool()
        return {'spool_id': spool_id}

    def rpc_server_spoolman_proxy(self, conn, params):
        """Moonraker's pass-through to Spoolman's REST API, in its v1 and v2 reply forms."""
        db = self._spoolman()
        if db is None:
            raise RpcError('Spoolman server not available')
        query = params.get('query')
        reply = db.handle(params.get('request_method', 'GET'),
                          'http://spoolman/api' + params.get('path', '') + ('?' + query if query else ''),
                          params.get('body'))
        if not params.get('use_v2_response'):
            if reply.has_error():
                raise RpcError(str(reply.error or reply.status_code))
            return reply.json()
        if reply.has_error():
            return {'response': None, 'error': {'status_code': reply.status_code, 'message': str(reply.error or '')}}
        return {'response': reply.json(), 'error': None}

    def rpc_sim_unsupported(self, conn, params):
        """Not Moonraker: which methods a UI asked for that this bridge does not serve."""
        return dict(self.unsupported)

    def rpc_server_files_roots(self, conn, params):
        return [{'name': 'config', 'path': '/sim/config', 'permissions': 'rw'},
                {'name': 'gcodes', 'path': '/sim/gcodes', 'permissions': 'rw'}]

    def rpc_server_files_list(self, conn, params):
        return []

    def rpc_server_files_get_directory(self, conn, params):
        return {'dirs': [], 'files': [], 'disk_usage': {'total': 0, 'used': 0, 'free': 0},
                'root_info': {'name': params.get('path', 'gcodes').split('/')[0], 'permissions': 'rw'}}

    def rpc_server_job_queue_status(self, conn, params):
        return {'queued_jobs': [], 'queue_state': 'ready'}

    def rpc_server_history_totals(self, conn, params):
        return {'job_totals': {'total_jobs': 0, 'total_time': 0, 'total_print_time': 0,
                               'total_filament_used': 0, 'longest_job': 0, 'longest_print': 0}}

    def rpc_server_history_list(self, conn, params):
        return {'count': 0, 'jobs': []}

    def rpc_machine_system_info(self, conn, params):
        return {'system_info': {'cpu_info': {'cpu_count': 4, 'total_memory': 4194304,
                                             'cpu_desc': 'Happy Hare simulator'},
                                'distribution': {'name': 'Simulator'}, 'network': {}}}

    def rpc_machine_proc_stats(self, conn, params):
        return {'moonraker_stats': [], 'throttled_state': None, 'cpu_temp': None,
                'network': {}, 'system_cpu_usage': {'cpu': 0.0}, 'system_uptime': time.time() - self.started,
                'system_memory': {'total': 0, 'available': 0, 'used': 0}, 'websocket_connections': len(self.clients)}

    def rpc_machine_update_status(self, conn, params):
        return {'version_info': {}, 'github_rate_limit': 60, 'github_requests_remaining': 60,
                'github_limit_reset_time': 0, 'busy': False}

    def rpc_printer_info(self, conn, params):
        return {'state': 'ready', 'state_message': 'Printer is ready', 'hostname': 'mmu-sim',
                'software_version': 'sim', 'cpu_info': 'Happy Hare simulator',
                'klipper_path': '/sim/klipper', 'python_path': '/sim/python',
                'log_file': '/sim/klippy.log', 'config_file': '/sim/printer.cfg'}

    def rpc_printer_objects_list(self, conn, params):
        return {'objects': [n for n in self._objects() if self._status_of(n) is not None]}

    def rpc_printer_objects_query(self, conn, params):
        wanted = params.get('objects') or {}
        return {'eventtime': self.session.reactor.monotonic(), 'status': self._query(wanted)}

    def rpc_printer_objects_subscribe(self, conn, params):
        wanted = params.get('objects') or {}
        self.subscriptions[conn] = wanted
        status = self._query(wanted)
        self.last_sent[conn] = status
        return {'eventtime': self.session.reactor.monotonic(), 'status': status}

    def rpc_printer_gcode_help(self, conn, params):
        return self.session.gcode.get_command_help()

    def rpc_printer_gcode_script(self, conn, params):
        script = params.get('script', '')
        self.gcode_store.append({'message': script, 'time': time.time(), 'type': 'command'})
        self.notify('notify_gcode_command', [script])
        errors = len(self.session.errors)
        failure = self.run_gcode(script)
        failure = failure if isinstance(failure, str) else ''   # The console runner returns its first failure
        if failure or len(self.session.errors) > errors:   # A failed command is an error reply, as with Moonraker
            raise RpcError(failure or '; '.join(self.session.errors[errors:]))
        return 'ok'

    def rpc_printer_print_pause(self, conn, params):
        return self.rpc_printer_gcode_script(conn, {'script': 'PAUSE'})

    def rpc_printer_print_resume(self, conn, params):
        return self.rpc_printer_gcode_script(conn, {'script': 'RESUME'})

    def rpc_printer_print_cancel(self, conn, params):
        return self.rpc_printer_gcode_script(conn, {'script': 'CANCEL_PRINT'})

    def rpc_printer_firmware_restart(self, conn, params):
        raise RpcError('Not available in the simulator')

    rpc_printer_restart = rpc_printer_emergency_stop = rpc_printer_firmware_restart

    def rpc_server_mmu_telemetry_subscribe(self, conn, params):
        if conn is None:
            raise RpcError('Telemetry requires a WebSocket')
        return self.telemetry_stream.subscribe(conn,
            lambda batch: conn.send_text(json.dumps(dict(jsonrpc='2.0',
                method='notify_mmu_telemetry', params=[batch]))),
            lambda: not conn.open, params.get('history', 'start'))

    def rpc_server_mmu_telemetry_ack(self, conn, params):
        return self.telemetry_stream.ack(conn, params.get('stream_id'), params.get('delivery_id'))

    def rpc_server_mmu_telemetry_unsubscribe(self, conn, params):
        return self.telemetry_stream.unsubscribe(conn)

    def rpc_sim_console_setup(self, conn, params):
        from test.hh.profiles import CONSOLE_PROFILES
        units = self.session.mmu.mmu_machine.units
        index = int(params.get('unit', 0))
        if not 0 <= index < len(units):
            raise RpcError('Unknown MMU unit')
        return dict(connection_kind='simulator', profile=self.profile_name,
                    profiles=[dict(name=p.name, description=p.description) for p in CONSOLE_PROFILES],
                    units=[u.name for u in units], parameters=self.console_support.parameters(index),
                    macro_parameters=self.console_support.macro_parameters(), realtime=self.realtime())

    def rpc_sim_console_realtime(self, conn, params):
        factor = params.get('factor')
        if isinstance(factor, bool) or not isinstance(factor, (int, float)) or not 0 <= factor <= 1:
            raise RpcError('Choose a factor from 0 (instant) to 1 (real time)')
        return {'realtime': self.set_realtime(factor)}

    def rpc_sim_console_sensor(self, conn, params):
        name = params.get('name')
        sensors = self.session.mmu.sensor_manager.get_sensor_states(all_sensors=True)
        enabled, triggered, follow = params.get('enabled'), params.get('triggered'), params.get('follow')
        if name not in sensors or not (isinstance(enabled, bool) or isinstance(triggered, bool) or follow is True):
            raise RpcError('Choose an available sensor and an enabled or triggered state, or to follow the filament')
        model = self.session.filament()
        if isinstance(enabled, bool):
            self.run_gcode('MMU_SENSORS SENSOR=%s ENABLE=%d' % (name, enabled))
        if isinstance(triggered, bool):
            # Held, as a stuck switch would be, until it is told to follow the filament again
            model.force(name, triggered)
            self.session.sensor(name).set(triggered)
        elif follow is True:
            model.release(name)
            self.session.reactor.advance(0.)
        helper = sensors[name][1].runout_helper
        return {'enabled': bool(helper.sensor_enabled), 'triggered': bool(helper.filament_present),
                'forced': name in model.forced}

    def rpc_sim_console_restart(self, conn, params):
        from test.hh.profiles import CONSOLE_PROFILES
        if self.restart_profile is None:
            raise RpcError('Profile restart requires the interactive console')
        profile, root = params.get('profile'), None
        try:
            label = None
            if 'files' in params:
                root = self._store_upload(params['files'])
                profile = str(self._upload_config_dir(root))
                from test.hh.cfg import install_version_problem
                problem = install_version_problem(p.read_text() for p in pathlib.Path(profile).glob('mmu/base/*.cfg'))
                if problem:
                    raise RpcError(problem)
                label = pathlib.PurePosixPath(params['files'][0]['name']).parts[0]
                label = 'uploaded config' if label.endswith('.cfg') else label
            elif profile not in {p.name for p in CONSOLE_PROFILES}:
                raise RpcError('Choose an available simulator profile')
            self.restart_profile(profile)
        except BaseException:
            if root is not None:
                shutil.rmtree(root, ignore_errors=True)
            raise
        # The previous upload is only needed until its replacement has booted
        if self._upload_root is not None:
            shutil.rmtree(self._upload_root, ignore_errors=True)
        self._upload_root = root
        if label:
            self.profile_name = label
        self.notify('notify_klippy_ready', [])  # As after a Klipper restart: live views resubscribe to the new session
        return {'profile': self.profile_name}

    def _store_upload(self, files):
        """Write an uploaded configuration directory to temporary storage and return its root."""
        if not isinstance(files, list) or not files or len(files) > 500:
            raise RpcError('Supply a configuration directory with at most 500 files')
        root = pathlib.Path(tempfile.mkdtemp(dir=self.uploads.name))
        total = 0
        for item in files:
            if not isinstance(item, dict) or not isinstance(item.get('name'), str) or not isinstance(item.get('text'), str):
                raise RpcError('Each uploaded file needs a name and text')
            name, text = item['name'], item['text']
            path = pathlib.PurePosixPath(name)
            if path.is_absolute() or '..' in path.parts or not name.endswith('.cfg'):
                raise RpcError('Supply relative .cfg filenames')
            total += len(text.encode())
            if total > 5_000_000:
                raise RpcError('Configuration upload exceeds 5 MB')
            # Only printer.cfg's [include mmu/...] lines and the files under mmu/ are ever read
            for inc in re.findall(r'(?im)^\s*\[include\s+([^]]+)\]', text):
                inc = pathlib.PurePosixPath(inc.strip())
                if (inc.parts[:1] == ('mmu',) or 'mmu' in path.parts) and (inc.is_absolute() or '..' in inc.parts):
                    raise RpcError('Includes must stay within the uploaded configuration')
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        return root

    @staticmethod
    def _upload_config_dir(root):
        """
        The folder to boot from: the one holding the outermost printer.cfg, else the one holding mmu/,
        else the one holding an mmu folder kept under another name (mmu.old), which becomes mmu/.
        """
        for found in (root.rglob('printer.cfg'), (p.parents[1] for p in root.rglob('mmu/base/mmu.cfg')),
                      (p.parents[1] for p in root.rglob('base/mmu.cfg') if p.parents[1] != root)):
            found = sorted(found, key=lambda p: len(p.parts))
            if len(found) > 1 and len(found[0].parts) == len(found[1].parts):
                break
            if found and found[0].name not in ('printer.cfg', 'mmu') and not (found[0].parent / 'mmu').exists():
                found[0] = found[0].rename(found[0].parent / 'mmu')
            if found and (found[0].parent / 'mmu' / 'base' / 'mmu.cfg').is_file():
                return found[0].parent
        raise RpcError('Choose the folder holding printer.cfg, or its mmu folder')
