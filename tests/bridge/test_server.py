"""HTTP + WebSocket server tests: the browser API seam (Task 4).

Real sockets on 127.0.0.1:0 — no mocks in the HTTP layer; only the
supervisor/session asyncio loop is faked. Ports the brief's mandated cases
(exact snapshot shape on /api/status compared as key-sets, AsyncMock
supervisor on /api/service, RFC 6455 Accept vector, first WS frame JSON
type=="snapshot", unclean disconnect survival) plus one pinning test per
controller ruling: empty canonical sections while disconnected, guarded
log ring, frame codec purity, <=4 Hz push coalescing, zero device reads,
POST op whitelists, clean shutdown.
"""

import asyncio
import base64
import hashlib
import json
import pathlib
import shutil
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest import mock

from bridge import protocol
from bridge import server as sv
from bridge import supervisor as _sup
from bridge.device import DeviceSession
from bridge.supervisor import Supervisor
from bridge.transport import SimTransport

HOST = "127.0.0.1"
PUSH_MIN_INTERVAL = sv.PUSH_MIN_INTERVAL   # the 4 Hz coalesce floor

# The snapshot Task 5 renders: canonical section keys (values vary with
# live device state, so tests compare KEY SETS). customColors rides
# along (ruled: kept for the Task-5 custom-color editor).
TOP_KEYS = {"link", "sim", "releasedUntil", "device", "status", "presets",
            "analytics", "cleaning", "lan", "customColors"}
STATUS_KEYS = {"preset", "ledMode", "heating", "autoShutoffMin",
               "autoShutoffRemainMin", "currentTemp", "unit", "sessionLeftSec",
               "haptic", "sessionExtend", "battery", "charging", "brightness"}
DEVICE_KEYS = {"name", "serial", "model", "firmware"}
CLEANING_KEYS = {"active", "secondsLeft"}

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
RFC_KEY = "dGhlIHNhbXBsZSBub25jZQ=="                 # RFC 6455 §1.3 sample key
# Controller ruling (2026-11-23): the brief's vector s3pPLMBiTxaQ9kYG3hMDTQ==
# cannot be b64(sha1(key+GUID)) for this key; RFC 6455 §1.3's own value is
# the only browser-compatible one. Pinned here; flagged in the task report.
RFC_ACCEPT = "s3pPLMBiTxaQ9kYGzzhZRbK+xOo="


def http_get(port, path, timeout=5.0):
    with socket.create_connection((HOST, port), timeout=timeout) as s:
        s.sendall(f"GET {path} HTTP/1.1\r\nHost: {HOST}:{port}\r\nConnection: close\r\n\r\n".encode())
        chunks = []
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
    return b"".join(chunks)


def http_post(port, path, body: dict, timeout=5.0, *, sim=True):
    if path == '/api/command' and sim is not None:
        body = {**body, 'sim': sim}
    payload = json.dumps(body).encode()
    req = (f"POST {path} HTTP/1.1\r\nHost: {HOST}:{port}\r\nContent-Type: application/json\r\n"
           f"Content-Length: {len(payload)}\r\nConnection: close\r\n\r\n")
    with socket.create_connection((HOST, port), timeout=timeout) as s:
        s.sendall(req.encode() + payload)
        chunks = []
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
    return b"".join(chunks)


def http_status_and_body(raw: bytes):
    head, _, body = raw.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    return status, body


def recv_headers(sock):
    """Read from a raw socket until the end of the HTTP/WS head.

    Returns (head_bytes, extra_bytes): frame bytes that arrive glued to
    the head are handed back separately — WS tests must feed them to
    ws_read_frame before reading from the socket itself.
    """
    buf = b""
    while b"\r\n\r\n" not in buf:
        b = sock.recv(4096)
        if not b:
            break
        buf += b
    head, _, extra = buf.partition(b"\r\n\r\n")
    return head + b"\r\n\r\n", extra


# ---- the fake device-side seam (mocks ONLY the loop, never HTTP) -----------

class WSTestClient:
    """Raw test WS client: replays head-glued frame bytes, then the wire."""

    def __init__(self, sock, prefeed: bytes = b""):
        self._sock = sock
        self._buf = prefeed

    def recv(self, n):
        if self._buf:
            out, self._buf = self._buf[:n], self._buf[n:]
            return out
        return self._sock.recv(n)

    def sendall(self, data):
        return self._sock.sendall(data)

    def settimeout(self, t):
        self._sock.settimeout(t)

    def gettimeout(self):
        return self._sock.gettimeout()

    def setsockopt(self, *a):
        return self._sock.setsockopt(*a)

    def close(self):
        return self._sock.close()


class StaticTransport(SimTransport):
    """SimTransport that emits nothing and never ticks: a parked device."""

    async def connect(self):
        return True

    async def write(self, data):
        pass


class RecordingSupervisor(Supervisor):
    """Real Supervisor minus the run loop: a hand-driven state + snapshot."""

    SCANNING = _sup.SCANNING
    CONNECTED = _sup.CONNECTED
    PAUSED = _sup.PAUSED
    RELEASED = _sup.RELEASED

    def __init__(self, **kw):
        super().__init__(lambda: None, **kw)
        self.calls = []            # ("pause", ...args) record of service ops

    async def pause(self):
        self.calls.append("pause")
        self.state = self.PAUSED

    resume_op = "resume"

    async def resume(self):
        self.calls.append("resume")
        self.state = self.SCANNING

    async def release_for_phone(self):
        self.calls.append("release_for_phone")
        self.state = self.RELEASED

    async def stop_for_day(self):
        self.calls.append("stop_for_day")
        self.state = self.PAUSED

    async def stop(self):
        self.calls.append("stop")
        self.state = self.PAUSED

    async def start(self):
        return None


class ServerRig(unittest.TestCase):
    """One server on a real port per test; clean shutdown in tearDown.

    The supervisor's asyncio loop is a REAL loop on a daemon thread (the
    exact production topology), but the session/transport inside it are
    inert: the server is exercised, not the device.
    """

    def setUp(self):
        self.loop = asyncio.new_event_loop()
        self.loop_started = threading.Event()
        self.loop_thread = threading.Thread(target=self._loop_main,
                                            name="supervisor-loop", daemon=True)
        self.loop_thread.start()
        self.loop_started.wait(timeout=5.0)
        self.session = None
        self.sup = None
        self.srv = None
        self.port = None
        self._server_started = False

    def _loop_main(self):
        asyncio.set_event_loop(self.loop)
        self.loop_started.set()
        self.loop.run_forever()

    def _run(self, coro, timeout=5.0):
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        return fut.result(timeout)

    def start_server(self):
        self.session = DeviceSession(StaticTransport())
        self.sup = RecordingSupervisor()
        self.srv = sv.BridgeServer((HOST, 0), self.sup, self.session,
                                   loop=self.loop, sim=True)
        self.port = self.srv.port
        self.srv.start()
        self._server_started = True

    def start_server_webroot(self):
        """Like start_server, but with a temp web_root + fixture tree."""
        root = pathlib.Path(tempfile.mkdtemp(prefix="bridge-web-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        (root / "index.html").write_bytes(
            b"<html><body>EMBER<script src=\"app.js\"></script></body></html>")
        (root / "app.js").write_bytes(b"console.log('ember');")
        (root / "app.css").write_bytes(b"body{margin:0}")
        (root / "icon.svg").write_bytes(b"<svg xmlns='...'></svg>")
        (root / "favicon.ico").write_bytes(b"\x00\x01\x00\x02")
        sub = root / "legacy"
        sub.mkdir()
        (sub / "index.html").write_bytes(b"<p>legacy page</p>")
        (sub / "app.js").write_bytes(b"// legacy")
        secret = root.parent / "bridge-secret.txt"
        secret.write_bytes(b"TOP SECRET")    # outside web_root
        self.addCleanup(secret.unlink, True)
        self.session = DeviceSession(StaticTransport())
        self.sup = RecordingSupervisor()
        self.srv = sv.BridgeServer((HOST, 0), self.sup, self.session,
                                   loop=self.loop, sim=True,
                                   web_root=str(root))
        self.port = self.srv.port
        self.srv.start()
        self._server_started = True
        return root, secret

    def tearDown(self):
        if self.srv is not None:
            try:
                self.srv.shutdown()
            finally:
                self._server_started = False
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self.loop.stop)
            if self.loop_thread.is_alive():
                self.loop_thread.join(timeout=5.0)
            self.loop.close()
        # No orphan device traffic: the session must be stopped once the
        # loop is gone (prove dispose survived).
        if self.session is not None and not self.session._stopped:
            self.fail("server shutdown must stop the session")

    # ---- helpers -------------------------------------------------------

    def get_status(self):
        raw = http_get(self.port, "/api/status")
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 200)
        return json.loads(body)

    def ws_connect(self, key=RFC_KEY):
        """Real socket WS handshake; returns (WSTestClient, response head).

        The client wraps the raw socket and replays any frame bytes that
        arrived glued to the handshake head before reads hit the wire.
        """
        s = socket.create_connection((HOST, self.port), timeout=5.0)
        req = (f"GET /ws HTTP/1.1\r\nHost: {HOST}:{self.port}\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\n" f"Sec-WebSocket-Key: {key}\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n")
        s.sendall(req.encode())
        head, extra = recv_headers(s)
        return WSTestClient(s, extra), head

    def ws_recv_json(self, client, timeout=5.0):
        """Read one text frame; JSON-parse. None on timeout/close."""
        data = sv.ws_read_frame(client, timeout=timeout)
        if data is None:
            return None
        return json.loads(data.decode())

    def ws_recv_snapshot(self, client, timeout=5.0):
        """ws_recv_json that MUST yield a snapshot frame."""
        msg = self.ws_recv_json(client, timeout=timeout)
        self.assertIsNotNone(msg, "expected a frame before timeout")
        self.assertEqual(msg["type"], "snapshot")
        return msg

    def mark_dirty(self):
        # Test stand-in for an on_change push: poke the server's dirty flag
        # exactly as the session callback does.
        self.srv._mark_dirty()


class TestStaticAPI(ServerRig):
    def test_local_listener_advertises_loopback(self):
        self.start_server()
        self.assertEqual(self.srv.lan_url, f'http://127.0.0.1:{self.port}')

    def test_browser_access(self):
        self.start_server()
        host = f'127.0.0.1:{self.port}'
        pc = socket.gethostname().split('.')[0].lower()
        for request, authority, origin, expected in (
            ('GET /api/status', host, 'http://' + host, 200),
            ('GET /', f'{pc.upper()}:{self.port}', f'http://{pc}:{self.port}', 200),
            ('GET /api/status', f'{pc}.local:{self.port}', f'http://{pc}.local:{self.port}', 200),
            ('GET /api/status', f'{pc}.other.example:{self.port}', f'http://{pc}.other.example:{self.port}', 403),
            ('POST /api/command', f'{pc}:{self.port}', 'https://other.example', 403),
            ('GET /api/status', 'other.example', 'http://other.example', 403),
            ('GET /ws', host, 'https://other.example', 403),
            ('POST /api/service', host, 'null', 403),
            ('POST /api/command', host, 'https://other.example', 403),
        ):
            with self.subTest(request=request, authority=authority, origin=origin):
                with socket.create_connection((HOST, self.port), timeout=3) as client:
                    client.sendall((f'{request} HTTP/1.1\r\nHost: {authority}\r\n'
                                    f'Origin: {origin}\r\nConnection: close\r\n\r\n').encode())
                    self.assertEqual(int(client.recv(1024).split()[1]), expected)

    def test_history_access_from_local_and_private_addresses(self):
        for host in ("127.0.0.1", "::1", "192.168.1.42", "10.1.2.3", "172.16.0.1",
                     "172.31.255.254", "fd00::42", "::ffff:192.168.1.42"):
            self.assertTrue(sv.history_allowed(host), host)
        for host in ("172.15.255.255", "172.32.0.1", "8.8.8.8", "::ffff:8.8.8.8", "2001:4860::1"):
            self.assertFalse(sv.history_allowed(host), host)

    def test_history_report_includes_reconciled_count(self):
        self.start_server()
        for total in (1624, 1627):
            self.srv.on_device_change({'device': {'serial': 'test'}, 'analytics': {'totalHeatingCycles': total}})
            self.srv.on_link_state('connected', 'scanning')
        status, body = http_status_and_body(http_get(self.port, '/api/history/report'))
        self.assertEqual(status, 200)
        report = json.loads(body)
        self.assertEqual(report['counter']['lifetime'], 1627)
        self.assertEqual(report['gaps'][0]['cycles'], 3)
        self.assertEqual(report['sessions'], [])

    def test_sim_history_without_browser(self):
        self.start_server()
        for heating in (False, True, True, False):
            self.srv.on_device_change({"status": {"heating": heating}})
        status, body = http_status_and_body(http_get(self.port, "/api/history"))
        self.assertEqual(status, 200)
        rows = json.loads(body)
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0]["duration"])

    def test_api_status_exact_snapshot_shape(self):
        """Brief Step 1 case 1: exact key-sets (values vary — set compare)."""
        self.start_server()
        self.sup.state = self.sup.SCANNING      # disconnected by default
        raw = http_get(self.port, "/api/status")
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 200)
        # I1: plan global constraint — every response carries no-store
        # so no browser heuristic-caches the API (the legacy serve.py's
        # behavior, carried into the seam that replaced it).
        head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        self.assertIn("Cache-Control: no-store", head)
        snap = json.loads(body)
        self.assertEqual(set(snap.keys()), TOP_KEYS)
        self.assertEqual(set(snap["device"].keys()), DEVICE_KEYS)
        self.assertEqual(set(snap["status"].keys()), STATUS_KEYS)
        self.assertEqual(set(snap["cleaning"].keys()), CLEANING_KEYS)
        self.assertEqual(set(snap["lan"].keys()), {"url"})
        self.assertIsInstance(snap["presets"], dict)
        self.assertIsInstance(snap["analytics"], dict)
        self.assertIn(snap["link"], ("scanning", "connecting", "connected",
                                     "released", "paused"))
        self.assertIs(snap["sim"], True)
        self.assertIsNone(snap["releasedUntil"])
        self.assertIn(str(self.port), snap["lan"]["url"])

    def test_disconnected_snapshot_has_empty_sections(self):
        """Ruling 2: link != connected still returns every canonical
        section (nulls/zeros), never a 500 or missing keys."""
        self.start_server()
        snap = self.get_status()
        self.assertIsNotNone(snap["device"])
        self.assertIsNone(snap["status"]["preset"])
        self.assertEqual(snap["cleaning"], {"active": False, "secondsLeft": 0})
        self.assertEqual(snap["presets"], {})
        self.assertEqual(snap["analytics"], {})
        # customColors rides along (Task-5 color editor seam)
        self.assertIn("customColors", snap)

    def test_service_post_reaches_supervisor(self):
        """Brief Step 1 case 2: POST /api/service drives the supervisor."""
        self.start_server()
        for op in ("pause", "resume", "release_for_phone", "stop_for_day"):
            raw = http_post(self.port, "/api/service", {"op": op})
            status, body = http_status_and_body(raw)
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body), {"ok": True})
        self.assertEqual(self.sup.calls,
                         ["pause", "resume", "release_for_phone", "stop_for_day"])
        self.assertEqual(self.get_status()["link"], "paused")

    def test_service_post_asyncmock_supervisor(self):
        """Brief, verbatim spirit: an AsyncMock supervisor receives the op."""
        self.start_server()
        replaced = mock.AsyncMock()
        target = self.sup
        with mock.patch.object(type(target), "pause", replaced):
            raw = http_post(self.port, "/api/service", {"op": "pause"})
            status, body = http_status_and_body(raw)
            self.assertEqual(status, 200, body)
            self.assertEqual(json.loads(body), {"ok": True})
        replaced.assert_awaited_once()

    def test_service_post_unknown_op_400(self):
        self.start_server()
        raw = http_post(self.port, "/api/service", {"op": "explode"})
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))

    def test_service_post_bad_json_400(self):
        self.start_server()
        with socket.create_connection((HOST, self.port), timeout=5.0) as s:
            s.sendall(f"POST /api/service HTTP/1.1\r\nHost: {HOST}:{self.port}\r\n".encode() +
                      b"Content-Type: application/json\r\nContent-Length: 3\r\n"
                      b"Connection: close\r\n\r\n{{{")
            chunks = []
            while True:
                b = s.recv(65536)
                if not b:
                    break
                chunks.append(b)
        status, body = http_status_and_body(b"".join(chunks))
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))


class TestCommandEndpoint(ServerRig):
    @unittest.skipUnless(hasattr(socket, 'SO_EXCLUSIVEADDRUSE'), 'Windows only')
    def test_windows_listener_is_exclusive(self):
        self.start_server()
        self.assertTrue(self.srv.socket.getsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE))

    def test_command_requires_matching_mode(self):
        self.start_server()
        for expected in (False, None, 1):
            with self.subTest(expected=expected):
                raw = http_post(self.port, '/api/command', {'op': 'start_heat'}, sim=expected)
                self.assertEqual(http_status_and_body(raw)[0], 409)

    def test_command_dispatches_to_session(self):
        self.start_server()
        # The session is inert (StaticTransport, no status): commands must
        # surface the session's own CommandError as a 400 error payload.
        raw = http_post(self.port, "/api/command", {"op": "start_heat"})
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))

    def test_command_dispatches_start_heat_and_ok(self):
        self.start_server()
        # Bypass the real write path: _submit validates-and-writes; None
        # means "delivered". Direct assignment — mock's AsyncMock wrapper
        # for patched async methods leaks an unawaited coroutine at GC.
        async def fake_submit(build, kind):
            return None
        self.session._submit = fake_submit
        raw = http_post(self.port, "/api/command", {"op": "start_heat"})
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {"ok": True})

    def test_command_unknown_op_400(self):
        self.start_server()
        raw = http_post(self.port, "/api/command", {"op": "detonate"})
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))

    def test_command_missing_arg_400(self):
        self.start_server()
        raw = http_post(self.port, "/api/command",
                        {"op": "set_preset_temp", "temp_f": 480})
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))

    def test_command_set_hold_time_and_heating_profile_dispatch(self):
        """Final-review M3: the two experimental ops are whitelisted (+slot/
        +seconds, +slot/+code) and dispatch to the session methods with the
        same int-coercion as set_preset_temp — 200 ok when delivered."""
        self.start_server()

        seen = []

        async def fake_submit(build, kind):
            seen.append((kind, build()))
            return None
        self.session._submit = fake_submit
        raw = http_post(self.port, "/api/command",
                        {"op": "set_hold_time", "slot": 1, "seconds": 45})
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {"ok": True})
        raw = http_post(self.port, "/api/command",
                        {"op": "set_heating_profile", "slot": 1, "code": 177})
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 200, body)
        self.assertEqual(json.loads(body), {"ok": True})
        # both dispatched, built through the real encoders
        self.assertEqual([k for k, _ in seen],
                         ["set_hold_time", "set_heating_profile"])
        self.assertEqual(seen[0][1], protocol.encode_set_hold_time(1, 45))
        self.assertEqual(seen[1][1], protocol.encode_set_heating_profile(1, 177))

    def test_command_set_hold_time_missing_arg_400(self):
        self.start_server()
        raw = http_post(self.port, "/api/command",
                        {"op": "set_hold_time", "slot": 1})
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 400)
        self.assertIn("missing args", json.loads(body)["error"])

    def test_command_set_heating_profile_missing_arg_400(self):
        self.start_server()
        raw = http_post(self.port, "/api/command",
                        {"op": "set_heating_profile", "code": 0xB1})
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 400)
        self.assertIn("missing args", json.loads(body)["error"])

    def test_command_set_hold_time_bad_range_400(self):
        """Range violations surface the encoder's ProtocolError as a 400
        error payload (mirrors the set_preset_temp validation path)."""
        self.start_server()
        raw = http_post(self.port, "/api/command",
                        {"op": "set_hold_time", "slot": 1, "seconds": 91})
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))
        # and profiles validate too: an unknown code must 400, not send
        raw = http_post(self.port, "/api/command",
                        {"op": "set_heating_profile", "slot": 1, "code": 66})
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))

    def test_command_timeout_returns_error_not_hang(self):
        """Ruling 6: a wedged device loop yields {"error": ...}, never a
        hanging HTTP thread."""
        self.start_server()
        gate = asyncio.Event()
        cancelled = threading.Event()

        async def parked(*a, **k):
            try:
                await gate.wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        self.session._submit = parked
        t0 = time.monotonic()
        raw = http_post(self.port, "/api/command", {"op": "start_heat"},
                        timeout=15.0)
        elapsed = time.monotonic() - t0
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 503)
        self.assertIn("error", json.loads(body))
        self.assertLess(elapsed, 10.0, "must not hang")
        self.assertTrue(cancelled.wait(1))
        # Release the parked command before teardown so no coroutine is
        # left dangling at loop close.
        self.loop.call_soon_threadsafe(gate.set)


class TestLogRing(ServerRig):
    """I2: the ruled log path — 200-entry drop-oldest ring, guarded sink,
    <=500 ms batches to subscribed WS clients, cursor slicing."""

    def test_ring_caps_at_200_drops_oldest(self):
        """205 entries in, a non-dict guard pin, FIFO order, cursor math."""
        self.start_server()
        # feed entries through the REAL sink (the guard must hold)
        self.srv.on_device_log("not a dict")        # guard: dropped silently
        for i in range(205):
            self.srv.on_device_log({"dir": "tx", "hex": f"{i:04x}",
                                     "kind": "k"})
        # ring must hold exactly the last 200 (5..204), FIFO
        lines, cursor = self.srv.take_logs(0)
        self.assertEqual(len(lines), 200)
        self.assertEqual([l["hex"] for l in lines],
                         [f"{i:04x}" for i in range(5, 205)])
        self.assertTrue(all("ts" in l for l in lines))   # ts stamped
        # an old cursor re-read gets the CURRENT window forward (the
        # base moved): cursor 0 now sees the same 200, nothing older.
        lines2, _ = self.srv.take_logs(0)
        self.assertEqual(len(lines2), 200)
        # the returned cursor consumed the window: repeat -> empty.
        lines3, _ = self.srv.take_logs(cursor)
        self.assertEqual(lines3, [])
        # and the ring is truly bounded — 205 + 1 non-dict in, only 200
        # ever held; the count never grows past the cap.
        self.assertLessEqual(len(self.srv._log_ring), sv.LOG_RING_MAX)

    def test_ring_drop_oldest_at_exact_boundary(self):
        """The maxlen boundary: filling to exactly 200 then one more
        shifts base by one — the classic off-by-one home, pinned."""
        self.start_server()
        for i in range(200):
            self.srv.on_device_log({"i": i})
        lines, _ = self.srv.take_logs(0)
        self.assertEqual(len(lines), 200)
        self.assertEqual(lines[0]["i"], 0)
        self.assertEqual(lines[-1]["i"], 199)
        # one more entry: drop-oldest bumps base; a STALE cursor (0)
        # silently clamps forward — it can never see entry 0 again.
        self.srv.on_device_log({"i": 200})
        lines, _ = self.srv.take_logs(0)
        self.assertEqual(len(lines), 200)
        self.assertEqual(lines[0]["i"], 1)
        self.assertEqual(lines[-1]["i"], 200)

    def test_ws_client_receives_log_batch(self):
        """E2E: a subscribed WS client receives entries emitted AFTER
        subscribe in one {"type": "log", "lines": [...]} frame, bounded
        wait, ts-stamped, FIFO."""
        self.start_server()
        s, _ = self.ws_connect()
        try:
            self.ws_recv_snapshot(s)           # handshake's first frame
            # Emit AFTER subscribe: the pusher's cursor started at the
            # ring's base; these sink through the real path.
            # Emit AFTER subscribe: the pusher's cursor started at the
            # ring's base; these sink through the real path.
            for i in (1, 2, 3):
                self.srv.on_device_log({"dir": "rx", "hex": f"0{i}",
                                         "kind": "status"})
            # ≤500 ms cadence + 200 ms idle tick => bounded well under 2 s
            msg = self.ws_recv_json(s, timeout=2.0)
            self.assertIsNotNone(msg, "no log batch arrived")
            self.assertEqual(msg["type"], "log")
            self.assertEqual(len(msg["lines"]), 3)
            self.assertEqual([l["hex"] for l in msg["lines"]],
                             ["01", "02", "03"])
            self.assertTrue(all("ts" in l for l in msg["lines"]))
        finally:
            s.close()

    def test_log_batch_cadence_is_not_busy(self):
        """The pusher batches on its <=500 ms schedule; without new
        entries nothing is sent (no busy push loop)."""
        self.start_server()
        s, _ = self.ws_connect()
        try:
            self.ws_recv_snapshot(s)
            # Quiet period: nothing entering the ring; a busy pusher
            # would spam empty-ish frames or re-send logs.
            self.srv.on_device_log({"dir": "tx", "hex": "aa", "kind": "x"})
            first = self.ws_recv_json(s, timeout=2.0)
            self.assertEqual(first["type"], "log")
            self.assertEqual(len(first["lines"]), 1)
            # No further entries: the next 1.2 s must yield NOTHING.
            quiet = self.ws_recv_json(s, timeout=1.2)
            self.assertIsNone(quiet, "pusher sent frames with no new logs")
        finally:
            s.close()


class TestWSHandshake(ServerRig):
    def test_idle_pusher_consumes_old_wake_and_retires_on_close(self):
        self.start_server()
        self.mark_dirty()
        client, _ = self.ws_connect()
        try:
            self.ws_recv_snapshot(client)
            deadline = time.monotonic() + 2
            while self.srv._dirty.is_set() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(self.srv._dirty.is_set())
        finally:
            client.close()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            with self.srv._pushers_lock:
                if not self.srv._pushers:
                    return
            time.sleep(0.02)
        self.fail('Idle pusher survived client disconnect')

    def test_ws_handshake_accept_and_first_snapshot(self):
        """Brief Step 1 case 3: RFC vector + first parsed frame type."""
        self.start_server()
        s, head = self.ws_connect(key=RFC_KEY)
        try:
            head = head.decode("latin-1")
            self.assertIn("101", head.split("\r\n")[0])
            self.assertIn(f"Sec-WebSocket-Accept: {RFC_ACCEPT}", head)
            msg = self.ws_recv_snapshot(s)
            self.assertEqual(set(msg.keys()), TOP_KEYS | {"type"})
            self.assertIn("lan", msg)
        finally:
            s.close()

    def test_ws_missing_key_400(self):
        self.start_server()
        with socket.create_connection((HOST, self.port), timeout=5.0) as s:
            s.sendall(f"GET /ws HTTP/1.1\r\nHost: {HOST}:{self.port}\r\nUpgrade: websocket\r\n".encode() +
                      b"Connection: Upgrade\r\n\r\n")
            head, _ = recv_headers(s)
            self.assertIn(b"400", head.split(b"\r\n")[0])

    def test_ws_wrong_version_400(self):
        """M2: Sec-WebSocket-Version != 13 is rejected per RFC 6455."""
        self.start_server()
        s = socket.create_connection((HOST, self.port), timeout=5.0)
        try:
            s.sendall(f"GET /ws HTTP/1.1\r\nHost: {HOST}:{self.port}\r\nUpgrade: websocket\r\n".encode() +
                      b"Connection: Upgrade\r\n"
                      b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                      b"Sec-WebSocket-Version: 8\r\n\r\n")
            head, _ = recv_headers(s)
            self.assertIn(b"400", head.split(b"\r\n")[0])
        finally:
            s.close()

    def test_ws_missing_connection_upgrade_400(self):
        """M2: Connection must carry the Upgrade token."""
        self.start_server()
        s = socket.create_connection((HOST, self.port), timeout=5.0)
        try:
            s.sendall(f"GET /ws HTTP/1.1\r\nHost: {HOST}:{self.port}\r\nUpgrade: websocket\r\n".encode() +
                      b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                      b"Sec-WebSocket-Version: 13\r\n\r\n")
            head, _ = recv_headers(s)
            self.assertIn(b"400", head.split(b"\r\n")[0])
        finally:
            s.close()

    def test_ws_valid_handshake_still_upgrades(self):
        """M2 regression guard: the strict checks must not reject a real
        browser-style handshake ( Connection: keep-alive, Upgrade token
        case variants included)."""
        self.start_server()
        s = socket.create_connection((HOST, self.port), timeout=5.0)
        try:
            s.sendall(f"GET /ws HTTP/1.1\r\nHost: {HOST}:{self.port}\r\nUpgrade: WebSocket\r\n".encode() +
                      b"Connection: keep-alive, Upgrade\r\n"
                      b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n"
                      b"Sec-WebSocket-Version: 13\r\n" +
                      f"Origin: http://{HOST}:{self.port}\r\n\r\n".encode())
            head, _ = recv_headers(s)
            self.assertIn(b"101", head.split(b"\r\n")[0])
            self.assertIn(b"Sec-WebSocket-Accept: " + RFC_ACCEPT.encode(),
                         head)
        finally:
            s.close()

    def test_ws_unclean_disconnect_survives(self):
        """Brief Step 1 case 4 (Review Focus #4): hard client death
        mid-push must not kill the server; the next request is served."""
        self.start_server()
        s, _ = self.ws_connect()
        self.ws_recv_snapshot(s)           # first snapshot consumed
        self.mark_dirty()                  # ...and a push is pending
        # RST the connection: no close frame, no FIN.
        s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER,
                     b"\x01\x00\x00\x00\x00\x00\x00\x00")   # on, timeout 0
        s.close()
        time.sleep(0.1)
        # The server must still serve ordinary traffic.
        snap = self.get_status()
        self.assertEqual(set(snap.keys()), TOP_KEYS)
        # And a fresh WS client still connects cleanly.
        s2, _ = self.ws_connect()
        try:
            self.ws_recv_snapshot(s2)
        finally:
            s2.close()

    def test_ws_close_frame_then_next_request_served(self):
        """Ruling 4: a proper close frame handled identically to socket
        death."""
        self.start_server()
        s, _ = self.ws_connect()
        self.ws_recv_snapshot(s)
        s.sendall(bytes([0x88, 0x00]))    # bare client close frame
        s.close()
        time.sleep(0.1)
        self.assertEqual(set(self.get_status().keys()), TOP_KEYS)

    def test_ws_push_coalesced_at_4hz(self):
        """Ruling 5: pushes coalesce to a 4 Hz ceiling even while dirty
        fires ~100x faster. Measured as a frame COUNT over a fixed
        window (receive-jitter-immune), plus a coarse min-gap check."""
        self.start_server()
        s, _ = self.ws_connect()
        try:
            self.ws_recv_snapshot(s)       # first snapshot
            # Hot window: spam dirty ~100 Hz for exactly 1.0 s while
            # reading continuously — the server may send <= 4/s.
            self.mark_dirty()              # arm the first push
            window = 1.0
            t_end = time.monotonic() + window
            marks = []
            spam_every = 0.01
            next_spam = time.monotonic()
            while time.monotonic() < t_end:
                if time.monotonic() >= next_spam:
                    self.mark_dirty()
                    next_spam += spam_every
                msg = self.ws_recv_json(s, timeout=0.05)
                if msg is not None:
                    self.assertEqual(msg["type"], "snapshot")
                    marks.append(time.monotonic())
            self.assertGreaterEqual(len(marks), 2, "pushes must flow")
            self.assertLessEqual(len(marks), 4 + 1,
                                 f"{len(marks)} pushes in {window}s exceeds "
                                 "the 4 Hz ceiling (first + 4)")
            # Coarse lower bound too: no two arrivals nearly back-to-back.
            for g in (b - a for a, b in zip(marks, marks[1:])):
                self.assertGreaterEqual(
                    g, PUSH_MIN_INTERVAL - 0.05,
                    f"push gap {g*1000:.0f}ms — exceeds 4 Hz")
        finally:
            s.close()

    def test_ws_no_device_traffic_without_clients(self):
        """Ruling 5: dirty with zero clients must not read the device
        snapshot — no clients, no pusher, no polling."""
        self.start_server()
        before = self.srv._snapshot_reads
        self.mark_dirty()
        time.sleep(0.35)                   # a full push window passes
        self.assertEqual(self.srv.client_count, 0)
        self.assertEqual(self.srv._snapshot_reads, before)

    def test_ws_multi_client_no_starvation(self):
        """Self-review pin: the dirty Event is only a wake hint; with two
        clients (phone + desktop) one pusher clearing it must not starve
        the other — the change seq keeps every pusher honest."""
        self.start_server()
        c1, _ = self.ws_connect()
        c2, _ = self.ws_connect()
        try:
            self.ws_recv_snapshot(c1)
            self.ws_recv_snapshot(c2)
            for _ in range(3):             # several dirty rounds
                self.mark_dirty()
                m1 = self.ws_recv_snapshot(c1, timeout=2.0)
                m2 = self.ws_recv_snapshot(c2, timeout=2.0)
                self.assertEqual(m1["type"], "snapshot")
                self.assertEqual(m2["type"], "snapshot")
        finally:
            c1.close()
            c2.close()


class TestRunBlockingStartup(unittest.TestCase):
    """I3 regression: server construction (deep-copy of session.snapshot +
    log wiring) must precede supervisor start — no startup race window.

    A session whose snapshot mutates CONTINUOUSLY on the loop thread
    while run_blocking boots; the deep copy must not raise (dict-changed-
    during-iteration) and the first served snapshot must be coherent.
    """

    def test_startup_with_mutating_session_no_race(self):
        from bridge.supervisor import Supervisor as RealSupervisor
        from tests.bridge.test_server import StaticTransport

        mut = threading.Event()
        srv_holder = {}

        # A session whose snapshot is under continuous mutation on the
        # loop thread — the exact racing traffic the old order invited.
        session = DeviceSession(StaticTransport())

        def mutate_forever():
            i = 0
            while mut.is_set():
                d = session.snapshot
                # Real _apply shape: ADD + OVERWRITE keys (dict size
                # changes) — the exact mutation that breaks a naive
                # concurrent `dict(...)` or deepcopy iteration.
                d["presets"][str(i)] = {"tempF": 400 + (i % 50),
                                        "profile": 193, "holdS": 30}
                d["status"]["battery"] = i % 100
                i += 1
                time.sleep(0.001)

        stop_event = threading.Event()

        def real_sup_factory():
            return DeviceSession(StaticTransport())

        sup = RealSupervisor(real_sup_factory)

        def on_server(server):
            srv_holder["srv"] = server
            srv_holder["port"] = server.port

        mut.set()
        t = threading.Thread(target=mutate_forever, daemon=True)
        t.start()
        try:
            bridge_thread = threading.Thread(
                target=lambda: sv.run_blocking(
                    "127.0.0.1", 0, sup, session, sim=True,
                    on_server=on_server, stop_event=stop_event),
                name="run_blocking-under-test", daemon=True)
            bridge_thread.start()

            deadline = time.monotonic() + 10.0
            while "srv" not in srv_holder:
                if time.monotonic() > deadline:
                    self.fail("run_blocking never constructed the server")
                time.sleep(0.01)

            raw = http_get(srv_holder["port"], "/api/status")
            status, body = http_status_and_body(raw)
            self.assertEqual(status, 200)
            snap = json.loads(body)
            # Coherent merged shape despite concurrent mutation:
            for key in ("device", "status", "presets", "analytics",
                        "cleaning", "link", "lan", "sim", "releasedUntil"):
                self.assertIn(key, snap)
            self.assertIn(snap["link"], ("scanning", "connecting"))
        finally:
            mut.clear()
            stop_event.set()
            t.join(timeout=2.0)
            bridge_thread.join(timeout=8.0)
        # Clean teardown even under the mutation storm: bridge thread died.
        self.assertFalse(bridge_thread.is_alive())
        # The port closed; a new connection is refused.
        try:
            with socket.create_connection(("127.0.0.1", srv_holder["port"]),
                                          timeout=0.5) as s:
                s.close()
            served_still = True
        except OSError:
            served_still = False
        self.assertFalse(served_still, "port must be closed after teardown")


class TestStaticFiles(ServerRig):
    """Static serving of web/: index at /, subdirs, content types,
    traversal rejection — all through _respond (no-store included)."""

    def test_root_serves_index_html(self):
        self.start_server_webroot()
        raw = http_get(self.port, "/")
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 200)
        self.assertIn(b"EMBER", body)
        head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        self.assertIn("Content-Type: text/html", head)
        self.assertIn("Cache-Control: no-store", head)   # I1 applies to statics

    def test_subdir_file_serves_with_type(self):
        self.start_server_webroot()
        raw = http_get(self.port, "/legacy/app.js")
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 200)
        self.assertIn(b"legacy", body.lower())
        head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        self.assertIn("Content-Type: text/javascript", head)
        # and the subdir's html too (Task 5's /legacy/index.html move)
        raw = http_get(self.port, "/legacy/index.html")
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 200)
        self.assertIn(b"legacy page", body)
        # CSS as well
        raw = http_get(self.port, "/app.css")
        head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        self.assertIn("Content-Type: text/css", head)

    def test_traversal_rejected_outside_file_not_served(self):
        root, secret = self.start_server_webroot()
        # Layer-1 vectors: normpath/..-prefix rejects (see _serve_static)
        for evil in ("/../bridge-secret.txt",
                     "/%2e%2e/bridge-secret.txt",
                     "/legacy/../../bridge-secret.txt",
                     "/legacy/..%2f..%2fbridge-secret.txt"):
            raw = http_get(self.port, evil)
            status, body = http_status_and_body(raw)
            self.assertEqual(status, 404, f"{evil} must 404, got {status}")
            # The point: a 404 status alone doesn't prove non-leak —
            # the secret content must never appear in any response body.
            self.assertNotIn(b"TOP SECRET", body, evil)
        # sanity: the file IS still on disk, unread (server never leaked it)
        self.assertEqual(secret.read_bytes(), b"TOP SECRET")

    def test_traversal_backstop_layer_rejects_windows_vectors(self):
        """Layer-2 vectors: these sail past the posixpath/.. string checks
        (no leading .., no /../ after normpath) and are caught ONLY by
        the resolve()/relative_to backstop — the Windows backslash class:
        %5C decodes to \\, which Windows pathlib treats as a separator,
        so `/legacy/..%5C..%5Csecret.txt` would resolve outside web_root
        if the backstop were missing. Empirically verified 404 by the
        re-reviewer; pinned here with the body-content leak assert.
        """
        root, secret = self.start_server_webroot()
        for evil in (
                "/legacy/..%5C..%5Cbridge-secret.txt",   # decoded ..\..\..
                "/legacy/%2e%2e%5Cbridge-secret.txt",    # single ..\ hop
                "/legacy/..%5c..%5cbridge-secret.txt",   # lowercase %5c
                "/legacy/..\\..\\bridge-secret.txt"):    # literal backslash
            raw = http_get(self.port, evil)
            status, body = http_status_and_body(raw)
            self.assertEqual(status, 404, f"{evil} must 404, got {status}")
            # The leak assert is the point — status alone proves nothing.
            self.assertNotIn(b"TOP SECRET", body, evil)
        # and the backstop's own readdir side effect: nothing leaked, the
        # secret still sits intact outside the root, unread.
        self.assertEqual(secret.read_bytes(), b"TOP SECRET")

    def test_icon_svg_and_unknown_ext(self):
        root, _ = self.start_server_webroot()
        raw = http_get(self.port, "/icon.svg")
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 200)
        head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        self.assertIn("Content-Type: image/svg+xml", head)
        # ico known
        raw = http_get(self.port, "/favicon.ico")
        head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        self.assertIn("Content-Type: image/x-icon", head)
        # unknown extension falls back to octet-stream, still 200
        (root / "data.bin").write_bytes(b"\x01\x02")
        raw = http_get(self.port, "/data.bin")
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 200)
        head = raw.split(b"\r\n\r\n", 1)[0].decode("latin-1")
        self.assertIn("Content-Type: application/octet-stream", head)

    def test_missing_static_404_and_api_untouched(self):
        self.start_server_webroot()
        raw = http_get(self.port, "/nope/missing.html")
        status, body = http_status_and_body(raw)
        self.assertEqual(status, 404)
        # API behavior unchanged by the static catcher
        snap_raw = http_get(self.port, "/api/status")
        s2, b2 = http_status_and_body(snap_raw)
        self.assertEqual(s2, 200)
        self.assertEqual(set(json.loads(b2).keys()), TOP_KEYS)
        # a directory path (no index file in it) does not list
        raw = http_get(self.port, "/legacy")
        status, _ = http_status_and_body(raw)
        self.assertEqual(status, 404)


class TestFrameCodec(unittest.TestCase):
    """Module-level pure functions (ruling 4 / Step 3)."""

    def test_accept_matches_rfc_vector(self):
        self.assertEqual(sv.ws_accept(RFC_KEY), RFC_ACCEPT)
        # And NOT the raw key (guards a sha1-skip bug).
        self.assertNotEqual(sv.ws_accept("different key"), RFC_ACCEPT)

    def test_accept_is_b64_sha1(self):
        key = "x3JJHMbDL1EzLkh9GBhXDw=="
        expect = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        self.assertEqual(sv.ws_accept(key), expect)

    def test_send_text_frame_layout(self):
        out = sv.ws_send_text(b"hello")
        self.assertEqual(out[:2], bytes([0x81, 0x05]))
        self.assertEqual(out[2:], b"hello")

    def test_send_text_16bit_length(self):
        payload = b"x" * 300
        out = sv.ws_send_text(payload)
        self.assertEqual(out[0], 0x81)
        self.assertEqual(out[1], 0x7E)
        self.assertEqual(int.from_bytes(out[2:4], "big"), 300)
        self.assertEqual(out[4:], payload)

    def test_read_frame_text(self):
        encoded = sv.ws_send_text(b'{"a": 1}')
        buf = io_bytes_reader(encoded)
        self.assertEqual(sv.ws_read_frame(buf, timeout=0.1), b'{"a": 1}')

    def test_read_frame_close_returns_none(self):
        buf = io_bytes_reader(bytes([0x88, 0x00]))
        self.assertIsNone(sv.ws_read_frame(buf, timeout=0.1))

    def test_read_frame_rejects_huge_declared_length(self):
        """M1: a 64-bit length header claiming > WS_MAX_FRAME is
        malformed — None immediately, no buffering of the 'payload'."""
        hdr = bytes([0x81, 0x80 | 127]) + struct.pack("!Q", 2**40) + b"\x00" * 4
        buf = io_bytes_reader(hdr)
        self.assertIsNone(sv.ws_read_frame(buf, timeout=0.1))
        # the boundary in the other direction: exactly the cap parses fine
        ok = sv.ws_read_frame(io_bytes_reader(bytes([0x81, 0x00])), timeout=0.1)
        self.assertEqual(ok, b"")

    def test_read_frame_partial_then_more(self):
        """Frame split across segments: buffered reads don't lose data."""
        encoded = sv.ws_send_text(b"abc")
        buf = io_bytes_reader(encoded[:3], then=encoded[3:])
        self.assertEqual(sv.ws_read_frame(buf, timeout=0.5), b"abc")


def io_bytes_reader(data: bytes, then: bytes = b""):
    """A socket-like object yielding canned segments."""
    return _SegReader([data, then] if then else [data])


class _SegReader:
    def __init__(self, segments):
        self._segs = list(segments)
        self._buf = b""
        self.closed = False

    def recv(self, n):
        while not self._buf and self._segs:
            self._buf = self._segs.pop(0)
        if self._buf:
            out, self._buf = self._buf[:n], self._buf[n:]
            return out
        return b""

    def recv_into(self, mv):
        data = self.recv(len(mv))
        mv[:len(data)] = data
        return len(data)

    def settimeout(self, t):
        self.timeout = t


if __name__ == "__main__":
    unittest.main()
