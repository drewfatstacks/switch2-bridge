"""Threaded HTTP + WebSocket server: the seam between bridge and browsers.

`run_blocking(host, port, supervisor, session, sim=False)` is Task 6's
entrypoint: the supervisor's asyncio loop runs on a dedicated daemon
thread, HTTP on a `ThreadingHTTPServer`, and every command/service
request reaches the loop via `asyncio.run_coroutine_threadsafe(...)` —
bounded by a generous timeout (commands legitimately take ~0.75 s:
250 ms write gaps plus the echo round trip), never a hang. Timeouts
answer `{"error": "device busy"}`.

WebSocket is hand-rolled RFC 6455, server side only: the handshake's
`Sec-WebSocket-Accept = b64(sha1(key + GUID))` — the RFC 6455 §1.3
sample key `dGhlIHNhbXBsZSBub25jZQ==` -> `s3pPLMBiTxaQ9kYGzzhZRbK+xOo=`
is pinned in tests (the only vector a real browser accepts). Text
frames only, no fragmentation. Client frames are ignored beyond close;
a close frame and an abrupt socket death tear the client down
identically.

Push discipline (a spec anti-goal, enforced): snapshots push only when
dirty, coalesced per client at <= 4 Hz; with zero WS clients the server
generates no device traffic and never polls the device. The dirty flag
is set by `on_change` callbacks wired as `on_device_change` /
`on_device_log` (Task 6's session factory re-wires them per
supervisor reconnect). Log lines batch from a bounded 200-entry ring
that can never raise into the session (guarded, drop-oldest,
non-blocking).

Snapshot JSON (Task 5 renders it verbatim): `link`, `sim`,
`releasedUntil`, `device`, `status`, `presets`, `analytics`,
`cleaning`, `lan`, plus the session's `customColors` for the color
editor. Every canonical section is present even while disconnected —
nulls / empty dicts / zeros — so the UI renders a "waiting for device"
state instead of chasing missing keys. Reads never touch the loop
thread: sections merge from a private deep copy the session handed
`on_change` (the committed session deep-copies per change), link state
from plain supervisor attributes, so a wedged device loop can never
break /api/status.
"""

import asyncio
import base64
import copy
import hashlib
import http.server
import ipaddress
import json
import pathlib
import posixpath
import socket
import struct
import threading
import time
from collections import deque
from urllib.parse import unquote, urlparse

from .device import CommandError, DeviceSession
from .history import SessionHistory
from .protocol import ProtocolError
from .supervisor import Supervisor

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
PUSH_MIN_INTERVAL = 0.25           # 4 Hz coalesce floor (spec anti-goal)
LOG_BATCH_S = 0.5                  # log lines batch <= every 500 ms
LOG_RING_MAX = 200                 # "last 200 ring"
CALL_TIMEOUT_S = 2.0               # generous bound; commands take ~0.75 s
IDLE_TICK_S = 0.2                  # service-thread wait granularity
WS_MAX_FRAME = 1 << 20             # 1 MiB cap on client-declared lengths

# Where the UI lives (repo web/ dir): bridge/server.py -> repo root -> web.
DEFAULT_WEB_ROOT = pathlib.Path(__file__).resolve().parent.parent / "web"

# Small content-type map for the static file surface (no gamut of MIMEs:
# exactly what the UI tree uses; unknown extensions serve octet-stream).
CONTENT_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
}

SERVICE_OPS = ("pause", "resume", "release_for_phone", "stop_for_day")

HISTORY_NETWORKS = tuple(ipaddress.ip_network(network) for network in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7",
))


def history_allowed(host):
    address = ipaddress.ip_address(host)
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback or any(address in network for network in HISTORY_NETWORKS)

COMMAND_ARGS = {
    "start_heat": (),
    "stop_heat": (),
    "clean_start": (),
    "clean_stop": (),
    "set_preset_temp": ("slot", "temp_f"),
    "set_hold_time": ("slot", "seconds"),
    "set_heating_profile": ("slot", "code"),
    "set_setting": ("changes",),
    "rename": ("name",),
    "set_custom_color": ("slot", "r", "g", "b"),
}

STATUS_FIELDS = ("preset", "ledMode", "heating", "autoShutoffMin",
                "autoShutoffRemainMin", "currentTemp", "unit",
                "sessionLeftSec", "haptic", "sessionExtend", "battery",
                "charging", "brightness")


def _empty_sections() -> dict:
    """Canonical empty sections: present while disconnected, zero-read."""
    return {
        "device": {"name": None, "serial": None, "model": None},
        "status": {f: None for f in STATUS_FIELDS},
        "presets": {},
        "analytics": {},
        "cleaning": {"active": False, "secondsLeft": 0},
    }


# ---- WS frame codec: module-level pure functions (tests target these) ------

def ws_accept(key: str) -> str:
    """RFC 6455 Sec-WebSocket-Accept for a client `Sec-WebSocket-Key`."""
    digest = hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
    return base64.b64encode(digest).decode("ascii")


def ws_send_text(payload: bytes | str) -> bytes:
    """Encode one server->client text frame (FIN, unmasked, no frag)."""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    n = len(payload)
    if n < 126:
        head = bytes((0x81, n))
    elif n < 65536:
        head = bytes((0x81, 126)) + struct.pack("!H", n)
    else:
        head = bytes((0x81, 127)) + struct.pack("!Q", n)
    return head + payload


def ws_read_frame(recv_source, timeout: float = 5.0):
    """Read one whole frame from a socket-like source.

    Returns the payload bytes (text frames; client masking stripped),
    or None on a close frame, EOF, or timeout. `recv_source` needs only
    `.recv(n)`; tests feed canned segments through it.
    """
    set_timeout = getattr(recv_source, "settimeout", None)
    if callable(set_timeout):
        try:
            get_timeout = getattr(recv_source, "gettimeout", None)
            prior = get_timeout() if callable(get_timeout) else None
            set_timeout(timeout)
        except (OSError, ValueError):
            set_timeout = None
    buf = bytearray()

    def fill(n):
        while len(buf) < n:
            chunk = recv_source.recv(65536)
            if not chunk:
                raise ConnectionError("EOF mid-frame")
            buf.extend(chunk)

    try:
        fill(2)
        opcode = buf[0] & 0x0F
        masked = bool(buf[1] & 0x80)
        length = buf[1] & 0x7F
        off = 2
        if length == 126:
            fill(4)
            length = struct.unpack("!H", bytes(buf[2:4]))[0]
            off = 4
        elif length == 127:
            fill(10)
            length = struct.unpack("!Q", bytes(buf[2:10]))[0]
            off = 10
        if length > WS_MAX_FRAME:
            # A client-declared 64-bit length can claim gigabytes; the
            # server ignores client payloads anyway — treat a junk frame
            # as malformed (caller tears down, exactly like a close).
            return None
        if opcode == 0x8:                   # close: caller tears down
            return None
        if masked:
            fill(off + 4)
            key = bytes(buf[off:off + 4])
            fill(off + 4 + length)
            payload = bytes(buf[off + 4:off + 4 + length])
            return bytes(b ^ key[i & 3] for i, b in enumerate(payload))
        fill(off + length)
        return bytes(buf[off:off + length])
    except (OSError, TimeoutError, ConnectionError):
        return None
    finally:
        if callable(set_timeout):
            try:
                set_timeout(prior)
            except (OSError, ValueError):
                pass


# ---- LAN address discovery ----------------------------------------------------

def lan_address() -> str:
    """Local LAN IP via a UDP connect() to a public IP (no packets sent)."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        except OSError:
            return "127.0.0.1"


# ---- the server -----------------------------------------------------------------

class BridgeServer(http.server.ThreadingHTTPServer):
    """ThreadingHTTPServer + supervisor loop thread + WS client registry."""

    daemon_threads = True
    allow_reuse_address = not hasattr(socket, 'SO_EXCLUSIVEADDRUSE')

    def server_bind(self):
        # On Windows SO_REUSEADDR can let two bridges share one port.
        if hasattr(socket, 'SO_EXCLUSIVEADDRUSE'):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(self, addr, supervisor: Supervisor,
                 session: DeviceSession | None,
                 loop: asyncio.AbstractEventLoop | None = None,
                 sim: bool = False, web_root: str | pathlib.Path | None = None):
        self.supervisor = supervisor
        self.session = session
        self.sim = bool(sim)
        self.web_root = pathlib.Path(web_root) if web_root is not None \
            else DEFAULT_WEB_ROOT
        self._own_loop = loop is None
        self.loop = loop if loop is not None else asyncio.new_event_loop()
        self._clients = []                   # handshaken WS sockets
        self._clients_lock = threading.Lock()
        self._pushers = []                   # pusher threads, one per client
        self._pushers_lock = threading.Lock()
        self._dirty = threading.Event()      # wake hint; truth is _change_seq
        self._change_seq = 0                 # bumped on every device change
        self._stopped = threading.Event()    # shutdown flag
        self._log_ring = deque(maxlen=LOG_RING_MAX)
        self._log_base = 0                   # global index of ring[0]
        self._log_lock = threading.Lock()
        self._live = {}                      # last on_change deep copy
        self._live_lock = threading.Lock()
        self._snapshot_reads = 0
        # Device-side callback wiring: the session the server was handed
        # (sim/dev mode). The supervisor's factory (Task 6) re-wires each
        # reconnect's fresh session to the same two publics below.
        if session is not None:
            session.on_change = self.on_device_change
            session.on_log = self.on_device_log
            with self._live_lock:
                # The session may be mutating on the loop thread (I3):
                # a live-session handoff can always race a plain deep
                # copy — retry the copy; on persistent races fall back
                # to empty sections (on_change will refresh them).
                for _ in range(50):
                    try:
                        self._live = copy.deepcopy(session.snapshot)
                        break
                    except RuntimeError:
                        continue
                else:
                    self._live = {}
        if supervisor is not None:
            supervisor.on_log = self.on_device_log
            # Link transitions (connect / drop / pause / release) must reach
            # WS clients immediately: the device pushes frames only while
            # connected, so a power-off would otherwise leave browsers on
            # their last snapshot ("connected") until the next poll.
            supervisor.on_state = self.on_link_state
        super().__init__(addr, BridgeHandler)
        self.history = SessionHistory(None if sim else pathlib.Path.home() / ".ember" / "sessions.sqlite3")
        self.port = self.server_address[1]
        # Trust only this computer's own names, never an arbitrary Host that
        # happens to resolve to our address. LAN bookmarks often use mDNS.
        hostname = socket.gethostname().lower().rstrip('.')
        short = hostname.split('.')[0]
        self.hostnames = {hostname, short, f'{short}.local'} if short else set()
        host = self.server_address[0]
        self.lan_url = f"http://{lan_address() if host == '0.0.0.0' else host}:{self.port}"

    # ---- lifecycle ---------------------------------------------------------

    def start(self):
        self._http_thread = threading.Thread(target=self.serve_forever,
                                            name="bridge-http", daemon=True)
        self._http_thread.start()
        if self._own_loop:
            threading.Thread(target=self.loop.run_forever,
                             name="supervisor-loop", daemon=True).start()

    def shutdown(self):
        """Bounded teardown: HTTP off, WS clients closed, session stopped."""
        self._stopped.set()
        self._dirty.set()                   # wake parked pushers
        try:
            super().shutdown()
        except Exception:
            pass
        with self._clients_lock:
            clients, self._clients = list(self._clients), []
        for c in clients:
            try:
                c.close()
            except OSError:
                pass
        with self._pushers_lock:
            pushers = list(self._pushers)
        for p in pushers:
            p.join(timeout=1.0)
        if self.session is not None:
            try:
                self.call(self.session.stop())
            except Exception:
                pass
        sup_stop = getattr(self.supervisor, "stop", None)
        if callable(sup_stop):
            try:
                self.call(sup_stop())
            except Exception:
                pass
        try:
            super().server_close()
        except Exception:
            pass
        self.history.close()
        if self._own_loop:
            self.loop.call_soon_threadsafe(self.loop.stop)

    # ---- cross-thread loop calls --------------------------------------------

    def call(self, coro, timeout: float = CALL_TIMEOUT_S, *, cancel_on_timeout=False):
        """Run a coroutine on the loop; wait with a generous bound."""
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)
        try:
            return fut.result(timeout)
        except TimeoutError:
            if cancel_on_timeout:
                fut.cancel()
            raise

    def command_session(self):
        """The live session: the supervisor's, else the one handed in."""
        live = getattr(self.supervisor, "session", None)
        return live if live is not None else self.session

    # ---- device-side callback surface (never raises into the session) ------

    def on_device_change(self, snapshot_copy):
        """Session on_change: stash the deep copy, set the dirty flag.

        Called on the supervisor's loop thread — bounded, non-blocking;
        the ring/snapshot work happens on pusher threads.
        """
        self.history.observe(snapshot_copy)
        with self._live_lock:
            self._live = snapshot_copy
        with self._clients_lock:              # seq under its own small lock
            self._change_seq += 1
        self._dirty.set()                     # wake hint; pushers re-check seq

    def on_device_log(self, entry: dict):
        """Session/supervisor on_log: append to the bounded ring, guarded."""
        try:
            if not isinstance(entry, dict):
                return
            line = dict(entry)
            if "ts" not in line:
                line["ts"] = time.time()
            with self._log_lock:
                if len(self._log_ring) == self._log_ring.maxlen:
                    self._log_base += 1       # drop-oldest
                self._log_ring.append(line)
        except Exception:
            pass                             # never raise into the session

    def _mark_dirty(self):
        with self._clients_lock:
            self._change_seq += 1
        self._dirty.set()

    def on_link_state(self, old, new):
        """Supervisor transition sink: touch, then the normal dirty pass."""
        if new != "connected":
            self.history.disconnect()
        self.on_device_log({"dir": "sys", "kind": "link",
                            "message": f"{old} -> {new}"})
        self._mark_dirty()

    def _change_pending(self) -> int:
        """The current change sequence (pushers compare against their last)."""
        with self._clients_lock:
            return self._change_seq

    # ---- snapshot (frozen JSON shape; zero loop-thread reads) ------------------

    def device_snapshot(self) -> dict:
        """The canonical snapshot: sections + link state + sim + lan."""
        self._snapshot_reads += 1
        with self._live_lock:
            live = self._live
        out = _empty_sections()
        for key in out:
            if key in live:
                out[key] = copy.deepcopy(live[key])
        if "customColors" in live:            # Task 5 color-editor seam
            out["customColors"] = copy.deepcopy(live["customColors"])
        sup = self.supervisor
        out["link"] = getattr(sup, "state", None) or "scanning"
        out["releasedUntil"] = getattr(sup, "released_until_iso", None)
        out["sim"] = self.sim
        out["lan"] = {"url": self.lan_url}
        return out

    def snapshot_json(self) -> bytes:
        return json.dumps(self.device_snapshot()).encode("utf-8")

    def snapshot_frame(self) -> bytes:
        """The WS push message: {"type": "snapshot", <snapshot>}."""
        payload = {"type": "snapshot"}
        payload.update(self.device_snapshot())
        return ws_send_text(json.dumps(payload).encode("utf-8"))

    # ---- WS client registry + pushers -----------------------------------------

    def add_client(self, sock):
        with self._clients_lock:
            self._clients.append(sock)

    def remove_client(self, sock):
        with self._clients_lock:
            try:
                self._clients.remove(sock)
            except ValueError:
                pass

    @property
    def client_count(self) -> int:
        with self._clients_lock:
            return len(self._clients)

    def take_logs(self, cursor: int):
        """Lines past `cursor` from the ring; returns (lines, new_cursor)."""
        with self._log_lock:
            start = max(cursor, self._log_base)
            lines = list(self._log_ring)[start - self._log_base:]
            return lines, start + len(lines)

    def _send(self, sock, frame: bytes) -> bool:
        try:
            sock.sendall(frame)
            return True
        except OSError:                      # died mid-push: same as close
            self.remove_client(sock)
            return False

    def _log_frame(self, lines) -> bytes:
        return ws_send_text(json.dumps(
            {"type": "log", "lines": lines}).encode("utf-8"))

    def _push_loop(self, sock, initial_seq: int | None = None):
        """One pusher per client: dirty-coalesced snapshots (<= 4 Hz) plus
        log batches (<= 500 ms). Exits when the client dies or we stop.

        The dirty Event is only a wake hint — one pusher clearing it can
        strand another's wake — so the truth is the change sequence:
        every idle tick re-checks it, and a push happens when the seq
        moved past what this client last pushed. Starvation-free for any
        number of clients without ever exceeding 4 Hz.

        `initial_seq` must be the seq captured BEFORE the client's first
        snapshot was sent (ws_serve): anything after that is new state
        the client has not seen yet.
        """
        with self._pushers_lock:
            self._pushers.append(threading.current_thread())
        cursor = self._log_base
        # The first snapshot was already sent by ws_serve; the pusher's
        # clock starts there (no duplicate immediate push).
        last_push = time.monotonic()
        last_seq = self._change_pending() if initial_seq is None else initial_seq
        last_log = time.monotonic() - LOG_BATCH_S   # first batch may fire now
        try:
            while not self._stopped.is_set():
                if self._dirty.wait(timeout=IDLE_TICK_S):
                    self._dirty.clear()
                if self._stopped.is_set():
                    return
                with self._clients_lock:
                    if sock not in self._clients:
                        return
                now = time.monotonic()
                if now - last_log >= LOG_BATCH_S:
                    lines, cursor = self.take_logs(cursor)
                    if lines and not self._send(sock, self._log_frame(lines)):
                        return
                    last_log = now
                if self._change_pending() == last_seq:
                    continue               # nothing new for this client
                wait = PUSH_MIN_INTERVAL - (time.monotonic() - last_push)
                if wait > 0:
                    time.sleep(wait)        # coalesce: never faster than 4 Hz
                if self._stopped.is_set():
                    return
                last_push = time.monotonic()
                last_seq = self._change_pending()
                if not self._send(sock, self.snapshot_frame()):
                    return
        finally:
            with self._pushers_lock:
                try:
                    self._pushers.remove(threading.current_thread())
                except ValueError:
                    pass


# ---- HTTP handler ----------------------------------------------------------------

class BridgeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "EmberBridge/1.0"

    @property
    def bridge(self) -> BridgeServer:
        return self.server

    def setup(self):
        super().setup()
        self.connection.settimeout(CALL_TIMEOUT_S + 1.0)

    def log_message(self, fmt, *args):       # keep the console useful
        pass

    def _allow_request(self):
        # Bind browser access to this interface, including WebSocket upgrades.
        # Native clients may omit Origin; this is not LAN authentication.
        local, port = self.connection.getsockname()[:2]
        names = self.bridge.hostnames | {local}
        if ipaddress.ip_address(local).is_loopback:
            names.add('localhost')
        hosts = self.headers.get_all('Host', [])
        origins = self.headers.get_all('Origin', [])
        host = hosts[0].lower() if len(hosts) == 1 else ''
        allowed = {f'{name}:{port}' for name in names}
        if port == 80:
            allowed.update(names)
        if (history_allowed(self.client_address[0]) and host in allowed
                and (not origins or origins == ['http://' + host])):
            return True
        self._respond_json(403, {'error': 'Use the local or private bridge URL directly'})
        return False

    # -- GET ---------------------------------------------------------------

    def do_GET(self):
        if not self._allow_request():
            return
        path = urlparse(self.path).path
        if path in ("/api/history", "/api/history/report"):
            try:
                history = self.bridge.history
                rows = history.report() if path.endswith('/report') else history.rows()
            except Exception:
                self._respond_json(503, {"error": "Session history unavailable"})
                return
            self._respond_json(200, rows)
            return
        if path == "/api/status":
            try:
                body = self.bridge.snapshot_json()
            except Exception as e:
                self._respond_json(500, {"error": f"snapshot failed: {e}"})
                return
            self._respond(200, body)
            return
        if path == "/ws":
            if not self._try_ws_upgrade():
                return
            sock = self.connection         # handshake bytes already flushed
            self.close_connection = True
            ws_serve(self.bridge, sock)     # owns this thread until client death
            return
        if not path.startswith("/api/"):
            self._serve_static(path)
            return
        self._respond_json(404, {"error": f"not found: {path}"})

    # -- static web/ serving ---------------------------------------------------------

    def _serve_static(self, path: str):
        """Serve web_root files: / -> index.html, subdirs allowed, any
        escape outside the root rejected. Bodies ride the same _respond
        path as the API (Content-Length + Cache-Control: no-store)."""
        # URL-decode FIRST, then normalize: %-encoded separators must be
        # indistinguishable from literal ones before the escape check.
        rel = unquote(path)
        rel = posixpath.normpath(rel.lstrip("/"))
        if rel in (".", ""):
            rel = "index.html"
        if rel.startswith("/") or rel.startswith("..") \
                or f"/../" in f"/{rel}/":
            self._respond_json(404, {"error": "not found"})
            return
        root = self.bridge.web_root.resolve()
        target = (root / rel).resolve()
        try:
            target.relative_to(root)       # ValueError on any escape
        except ValueError:
            self._respond_json(404, {"error": "not found"})
            return
        if not target.is_file():          # no directory listing, ever
            self._respond_json(404, {"error": "not found"})
            return
        try:
            body = target.read_bytes()
        except OSError:
            self._respond_json(404, {"error": "not found"})
            return
        ctype = CONTENT_TYPES.get(target.suffix.lower(),
                                  "application/octet-stream")
        self._respond(200, body, ctype=ctype)

    # -- POST ----------------------------------------------------------------

    def do_POST(self):
        if not self._allow_request():
            return
        path = urlparse(self.path).path
        if path == "/api/command":
            self._handle_command()
            return
        if path == "/api/service":
            self._handle_service()
            return
        self._respond_json(404, {"error": f"not found: {path}"})

    def _read_json_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if not 0 <= length <= 65536:
                return None
            raw = self.rfile.read(length) if length > 0 else b""
            return json.loads(raw or b"{}")
        except (ValueError, OSError, RecursionError):
            return None

    def _handle_service(self):
        body = self._read_json_body()
        if body is None:
            self._respond_json(400, {"error": "request body must be JSON"})
            return
        op = body.get("op") if isinstance(body, dict) else None
        if not isinstance(op, str) or op not in SERVICE_OPS:
            self._respond_json(400, {"error": f"unknown op: {op!r}"})
            return
        method = getattr(self.bridge.supervisor, op, None)
        if not callable(method):
            self._respond_json(400, {"error": f"unknown op: {op!r}"})
            return
        try:
            self.bridge.call(method())
            self._respond_json(200, {"ok": True})
        except asyncio.TimeoutError:
            self._respond_json(503, {"error": "device busy"})
        except Exception as e:
            self._respond_json(400, {"error": str(e)})

    def _handle_command(self):
        body = self._read_json_body()
        if body is None:
            self._respond_json(400, {"error": "request body must be JSON"})
            return
        op = body.get("op") if isinstance(body, dict) else None
        if not isinstance(op, str) or op not in COMMAND_ARGS:
            self._respond_json(400, {"error": f"unknown op: {op!r}"})
            return
        if body.get('sim') is not self.bridge.sim:
            self._respond_json(409, {'error': 'Bridge mode changed. Reload and verify the device before retrying.'})
            return
        missing = [k for k in COMMAND_ARGS[op] if k not in body]
        if missing:
            self._respond_json(400, {"error": f"missing args: {missing}"})
            return
        session = self.bridge.command_session()
        if session is None:
            self._respond_json(400, {"error": "no device session"})
            return
        try:
            self.bridge.call(_command_coro(session, op, body), cancel_on_timeout=True)
            self._respond_json(200, {"ok": True})
        except asyncio.TimeoutError:
            self._respond_json(503, {"error": "device busy"})
        except (CommandError, ProtocolError, ValueError, TypeError,
                KeyError) as e:
            self._respond_json(400, {"error": str(e)})
        except Exception as e:
            self._respond_json(400, {"error": str(e)})

    # -- WebSocket upgrade ------------------------------------------------------

    def _try_ws_upgrade(self) -> bool:
        key = self.headers.get("Sec-WebSocket-Key")
        upgrade = (self.headers.get("Upgrade") or "").strip().lower()
        # RFC 6455 §4.2.1: Upgrade: websocket, Connection carries the
        # "Upgrade" token, version must be 13. Real browsers always send
        # all three; anything else is not a WebSocket handshake.
        connection = self.headers.get("Connection") or ""
        conn_tokens = {t.strip().lower() for t in connection.split(",")}
        version = (self.headers.get("Sec-WebSocket-Version") or "").strip()
        if (not key or upgrade != "websocket" or "upgrade" not in conn_tokens
                or version != "13"):
            self._respond_json(400, {"error": "bad websocket upgrade"})
            return False
        self.send_response(101, "Switching Protocols")
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", ws_accept(key))
        self.end_headers()
        self.wfile.flush()
        return True

    # -- plumbing ----------------------------------------------------------------

    def _respond(self, status: int, body: bytes, ctype: str = "application/json"):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        # Plan global constraint: every response carries this, so no
        # browser ever heuristic-caches snapshot/API JSON (the seam the
        # legacy serve.py set; kept when it was superseded here).
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.close_connection = True
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _respond_json(self, status: int, obj):
        self._respond(status, json.dumps(obj).encode("utf-8"))


def _command_coro(session, op, body):
    """Build the session coroutine for a validated op."""
    if op == "start_heat":
        return session.start_heat()
    if op == "stop_heat":
        return session.stop_heat()
    if op == "clean_start":
        return session.clean_start()
    if op == "clean_stop":
        return session.clean_stop()
    if op == "set_preset_temp":
        return session.set_preset_temp(int(body["slot"]), int(body["temp_f"]))
    if op == "set_hold_time":
        return session.set_hold_time(int(body["slot"]), int(body["seconds"]))
    if op == "set_heating_profile":
        # `code` is the profile byte (0xA1..0xE1, 0xF1 custom); the
        # encoder range-checks it exactly like the other op args.
        return session.set_heating_profile(int(body["slot"]), int(body["code"]))
    if op == "set_setting":
        return session.set_setting(body["changes"])
    if op == "rename":
        return session.rename(body["name"])
    if op == "set_custom_color":
        return session.set_custom_color(
            int(body["slot"]), int(body["r"]), int(body["g"]), int(body["b"]))
    raise CommandError(f"unknown op: {op}")


# ---- one WS client, from handshake to death ----------------------------------------

def ws_serve(server: BridgeServer, sock):
    """Serve one WS client: first snapshot, then pushes; ignore all client
    frames beyond close (a close frame and abrupt socket death exit the
    same way — remove, close, pusher self-retires on its next tick).

    Client-frame reads are select()-gated: ws_read_frame maps a plain
    read timeout to None (its test-facing contract), so a quiet-but-
    healthy client must never be mistaken for a dead one here.
    """
    server.add_client(sock)
    # Capture the seq BEFORE the first snapshot: a change landing while
    # the handshake was in flight is state this client has not seen.
    initial_seq = server._change_pending()
    if not server._send(sock, server.snapshot_frame()):
        server.remove_client(sock)
        try:
            sock.close()
        except OSError:
            pass
        return
    threading.Thread(target=server._push_loop, args=(sock, initial_seq),
                     name="ws-pusher", daemon=True).start()
    try:
        while not server._stopped.is_set():
            if not _client_readable(sock, timeout=1.0):
                continue               # idle client: keep serving
            frame = ws_read_frame(sock, timeout=5.0)
            if frame is None:
                return                 # close frame or hard death
            # non-close client frames are ignored (server->client only)
    except OSError:
        pass
    finally:
        server.remove_client(sock)
        try:
            sock.close()
        except OSError:
            pass


def _client_readable(sock, timeout: float) -> bool:
    """True when the client socket has bytes waiting (or it died)."""
    try:
        import select
        ready, _, _ = select.select([sock], [], [], timeout)
        return bool(ready)
    except (OSError, ValueError):
        return True                    # non-selectable: fall through


# ---- Task 6 entrypoint ---------------------------------------------------------------

def run_blocking(host: str = "0.0.0.0", port: int = 8765,
                 supervisor: Supervisor = None,
                 session: DeviceSession = None, sim: bool = False, *,
                 on_server=None, stop_event: threading.Event = None) -> None:
    """Serve until Ctrl-C (or `stop_event`). The supervisor's loop gets a
    dedicated thread; print the LAN URL at startup (UDP connect() trick,
    no packets).

    Ordering matters (I3): the server is constructed BEFORE the supervisor
    starts — the constructor wires on_log/on_change (no pre-wiring log
    lapse) and deep-copies the session snapshot while the session is still
    at rest. The session handed here must not be running yet; Task 6's sim
    path constructs the session and passes it here before supervisor
    traffic begins, and the supervisor's own reconnects build fresh
    sessions against the wired callbacks.

    `on_server(server)` fires right after the BridgeServer is constructed
    and wired, still before the supervisor starts: it is the hook Task 6's
    session factory closes over to wire each fresh session's
    on_change/on_log to the live server. `stop_event` (tests/autostart)
    ends the serve loop and runs the bounded teardown.
    """
    loop = asyncio.new_event_loop()
    loop_thread = threading.Thread(target=loop.run_forever,
                                   name="supervisor-loop", daemon=True)
    loop_thread.start()
    loop_live = threading.Event()          # only set once run_forever is real
    loop.call_soon_threadsafe(loop_live.set)
    loop_live.wait(timeout=5.0)
    server = BridgeServer((host, port), supervisor, session, loop=loop,
                          sim=sim)
    if on_server is not None:
        on_server(server)
    # Supervisor starts only now: its log lines land in the already-wired
    # ring, and no session traffic can race the constructor's deep copy.
    asyncio.run_coroutine_threadsafe(
        supervisor.start(), loop).result(timeout=CALL_TIMEOUT_S)
    server.start()
    tail = " (simulated device)" if sim else ""
    print(f"Switch 2 bridge listening: {server.lan_url}{tail}", flush=True)
    try:
        while True:
            if stop_event is not None:
                if stop_event.wait(timeout=3600):
                    break                  # tests/autostart: bounded exit
            else:
                time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        loop.call_soon_threadsafe(loop.stop)
        loop_thread.join(timeout=5.0)
        if not loop_thread.is_alive():
            loop.close()
