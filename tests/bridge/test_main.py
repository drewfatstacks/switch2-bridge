"""Entrypoint tests: `python -m bridge` wiring, --sim/--scan-only paths,
and the autostart scripts' DryRun / BRIDGE_TASK_EXEC contracts (Task 6).

The seam is `build_parser()` + `build_app(args)` + `run_scan_only(...)`:
parsing and wiring are unit-test objects. The one integration test boots
the real sim stack through `run_blocking` on port 0 (the OS assigns) and
reports over HTTP — no fixed ports. Autostart scripts run as real
`powershell` subprocesses; DryRun must print the equivalent command and
touch nothing, and with `BRIDGE_TASK_EXEC` set the non-DryRun path logs
the command to that file instead of touching Task Scheduler, so these
tests never register a real task.
"""

import asyncio
import gc
import http.client
import io
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import warnings
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from bridge import __main__ as main_mod
from bridge.device import DeviceSession
from bridge.protocol import ProtocolError
from bridge.server import run_blocking
from bridge.supervisor import Supervisor
from bridge.transport import FrameTransport, SimTransport
from bridge.fixtures import SPIKE_A9, SPIKE_DUMP

REPO_ROOT = pathlib.Path(main_mod.__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "bridge" / "autostart"


def parse(argv):
    return main_mod.build_parser().parse_args(argv)


# ---- argparse ------------------------------------------------------------------

class TestArgparseDefaults(unittest.TestCase):

    def test_defaults(self):
        args = parse([])
        self.assertEqual(args.host, "0.0.0.0")
        self.assertEqual(parse(['--sim']).host, '0.0.0.0')
        self.assertEqual(args.port, 8765)
        self.assertFalse(args.sim)
        self.assertFalse(args.scan_only)

    def test_all_flags(self):
        args = parse(["--host", "127.0.0.1", "--port", "9000",
                      "--sim", "--scan-only"])
        self.assertEqual((args.host, args.port), ("127.0.0.1", 9000))
        self.assertTrue(args.sim)
        self.assertTrue(args.scan_only)

    def test_port_must_be_an_int(self):
        with self.assertRaises(SystemExit):
            with redirect_stderr(io.StringIO()):   # keep suite output clean
                parse(["--port", "not-a-port"])


# ---- build_app wiring ------------------------------------------------------------

class _FakeServer:
    """The on_server hook target: the BridgeServer callback surface."""

    def __init__(self):
        self.changes, self.logs = [], []

    def on_device_change(self, snap):
        self.changes.append(snap)

    def on_device_log(self, entry):
        self.logs.append(entry)


class TestBuildAppWiring(unittest.TestCase):
    """Factory + hook contract (Task 4's on_server pattern, carried): each
    session the supervisor's factory builds AFTER the hook fired must be
    wired to that live server instance."""

    def test_sim_wiring(self):
        args = parse(["--sim"])
        supervisor, session, sim, run_kwargs = main_mod.build_app(args)
        self.assertIsInstance(supervisor, Supervisor)
        self.assertTrue(sim)
        # the pre-built session rides to run_blocking (constructor wiring)
        self.assertIsInstance(session, DeviceSession)
        self.assertIsInstance(session.transport, SimTransport)
        # the factory builds more sim sessions, each a FRESH instance
        fresh = supervisor.session_factory()
        self.assertIsInstance(fresh, DeviceSession)
        self.assertIsInstance(fresh.transport, SimTransport)
        self.assertIsNot(fresh, session)

    def test_on_server_hook_wires_future_factory_sessions(self):
        supervisor, _session, _sim, run_kwargs = main_mod.build_app(
            parse(["--sim"]))
        server = _FakeServer()
        run_kwargs["on_server"](server)
        fresh = supervisor.session_factory()
        # bound methods: identity is per-access; equal == same func+server
        self.assertEqual(fresh.on_change, server.on_device_change)
        self.assertEqual(fresh.on_log, server.on_device_log)
        self.assertIs(fresh.on_change.__self__, server)
        # pre-hook sessions stay unwired (the server wires its own handed
        # session in the constructor; the factory only wires post-hook)
        fresh2 = supervisor.session_factory()
        self.assertEqual(fresh2.on_log, server.on_device_log)

    def test_on_server_hook_signature_fits_run_blocking(self):
        import inspect
        _sup, _ses, _sim, run_kwargs = main_mod.build_app(parse(["--sim"]))
        self.assertEqual(set(run_kwargs), {"on_server"})
        self.assertEqual(list(inspect.signature(
            run_kwargs["on_server"]).parameters), ["server"])

    def test_real_wiring_builds_autoscan_bleak_factory(self):
        args = parse([])
        supervisor, session, sim, run_kwargs = main_mod.build_app(args)
        self.assertFalse(sim)
        self.assertIsNone(session)          # real mode: supervisor owns it
        fresh = supervisor.session_factory()
        self.assertIsInstance(fresh, DeviceSession)
        self.assertEqual(type(fresh.transport).__name__,
                         "AutoScanBleakTransport")


class _FakeBleakTransport(FrameTransport):
    """Stands in for BleakTransport against the injected transport_cls."""

    def __init__(self, device, on_frame=lambda _f: None,
                 on_link_lost=lambda: None):
        super().__init__(on_frame, on_link_lost)
        self.device = device
        self.up = False

    async def connect(self) -> bool:
        self.up = bool(self.device)
        if self.up:
            self.on_frame(SPIKE_A9)
            self.firmware = "fake-fw"   # BleakTransport reads DIS here
        return self.up

    async def disconnect(self):
        self.up = False

    async def write(self, data: bytes) -> None:
        if not self.up:
            raise ProtocolError("link down")

    def is_alive(self) -> bool:
        return self.up


class TestScanStatus(unittest.IsolatedAsyncioTestCase):
    async def test_slow_setup_and_active_dump_reach_ready(self):
        class SlowTransport(_FakeBleakTransport):
            async def connect(self):
                self.up = True
                await asyncio.sleep(0.2)
                return True

        transport = SlowTransport(object())
        session = DeviceSession(transport)
        supervisor = Supervisor(lambda: session)
        ready = asyncio.Event()
        supervisor.on_state = lambda old, new: ready.set() if new == 'connected' else None
        with mock.patch('bridge.supervisor.FIRST_STATUS_TIMEOUT_S', 0.15):
            task = asyncio.create_task(supervisor._attempt_connection())
            try:
                async with asyncio.timeout(3):
                    while session.startup_progress_at is None and not task.done():
                        await asyncio.sleep(0.01)
                    self.assertFalse(task.done())
                    for frame in SPIKE_DUMP[:5]:
                        await asyncio.sleep(0.05)
                        transport.on_frame(frame)
                    self.assertFalse(ready.is_set())
                    transport.on_frame(SPIKE_A9)
                    await ready.wait()
            finally:
                transport.on_link_lost()
                await task

    async def test_stalled_setup_has_a_hard_limit(self):
        class StalledTransport(_FakeBleakTransport):
            async def connect(self):
                self.up = True
                await asyncio.Event().wait()

        transport = StalledTransport(object())
        supervisor = Supervisor(lambda: DeviceSession(transport))
        with mock.patch('bridge.supervisor.STARTUP_LIMIT_S', 0.08):
            result = await asyncio.wait_for(supervisor._attempt_connection(), 1)
        self.assertFalse(result)
        self.assertFalse(transport.is_alive())

    async def test_link_without_status_is_retried_not_reported_ready(self):
        class SilentTransport(_FakeBleakTransport):
            async def connect(self):
                self.up = True
                return True

        transport = SilentTransport(object())
        supervisor = Supervisor(lambda: DeviceSession(transport))
        events = []
        supervisor.on_state = lambda old, new: events.append(new)
        with mock.patch('bridge.supervisor.FIRST_STATUS_TIMEOUT_S', 0.04):
            result = await asyncio.wait_for(supervisor._attempt_connection(), 1)
        self.assertFalse(result)
        self.assertNotIn('connected', events)
        self.assertFalse(transport.is_alive())

    async def test_firmware_lookup_follows_bootstrap(self):
        writes = []
        read = asyncio.Event()

        class DeferredFirmware(_FakeBleakTransport):
            async def connect(self):
                self.up = True
                self.on_frame(SPIKE_A9)
                return True

            async def write(self, data):
                writes.append(data)

            async def read_firmware(self):
                read.set()
                return 'late version'

        session = DeviceSession(DeferredFirmware(object()))
        task = asyncio.create_task(session.run())
        try:
            await asyncio.wait_for(read.wait(), 2)
            self.assertEqual(len(writes), 2)
            await asyncio.sleep(0.02)
            self.assertEqual(session.snapshot['device']['firmware'], 'late version')
        finally:
            await session.stop()
            await task

    async def test_empty_scans_stay_quiet_until_a_device_is_found(self):
        found = asyncio.Event()
        connecting = asyncio.Event()
        connected = asyncio.Event()
        events = []

        async def scanner(timeout):
            return object() if found.is_set() else None

        def factory():
            return DeviceSession(main_mod.AutoScanBleakTransport(scanner, _FakeBleakTransport))

        def on_state(old, new):
            events.append((old, new))
            if new == 'connecting':
                connecting.set()
            if new == 'connected':
                connected.set()

        supervisor = Supervisor(factory)
        supervisor.on_state = on_state
        for _ in range(3):
            await supervisor._attempt_connection()
        self.assertEqual(events, [])
        self.assertEqual(supervisor.snapshot()['link'], 'scanning')
        found.set()
        await supervisor.start()
        try:
            await asyncio.wait_for(connecting.wait(), timeout=2)
            await asyncio.wait_for(connected.wait(), timeout=2)
            self.assertEqual(events, [('scanning', 'connecting'), ('connecting', 'connected')])
        finally:
            await supervisor.stop()


class TestAutoScanBleakTransport(unittest.TestCase):
    def test_name_fallback_matches_only_exact_model(self):
        from bridge import bleak_transport
        device = mock.Mock()
        device.name = None
        adv = mock.Mock(service_uuids=[], local_name='SWITCH 2')
        self.assertTrue(bleak_transport._match(device, adv))
        adv.local_name = 'Other Switch 2 device'
        self.assertFalse(bleak_transport._match(device, adv))

    def test_advertised_name_wins_over_old_cached_name(self):
        from bridge import bleak_transport
        adv = mock.Mock(service_uuids=[], local_name=bleak_transport.DEVICE_NAME)
        device = mock.Mock()
        device.name = 'Old name'
        self.assertTrue(bleak_transport._match(device, adv))

    """connect() = discovery then the real transport (the supervisor's
    factory stays sync; discovery rides inside connect)."""

    def _make(self, scan_result):
        async def scanner(timeout):
            if isinstance(scan_result, Exception):
                raise scan_result
            return scan_result

        return main_mod.AutoScanBleakTransport(
            scanner=scanner, transport_cls=_FakeBleakTransport)

    def test_absent_device_connects_false(self):
        t = self._make(None)
        self.assertFalse(asyncio.run(t.connect()))
        self.assertFalse(t.is_alive())

    def test_scan_error_connects_false(self):
        t = self._make(OSError("radio off"))
        self.assertFalse(asyncio.run(t.connect()))
        self.assertFalse(t.is_alive())

    def test_found_device_delegates_to_real_transport(self):
        t = self._make(object())
        self.assertTrue(asyncio.run(t.connect()))
        self.assertTrue(t.is_alive())
        asyncio.run(t.disconnect())
        self.assertFalse(t.is_alive())

    def test_found_device_forwards_inner_firmware(self):
        """The session folds the transport's DIS string into the snapshot;
        the wrapper must forward what the inner bleak link read at connect
        (live finding 2026-12-12: without the forward the UI row stays
        empty even though the device serves the string on 0x2A28)."""
        t = self._make(object())
        self.assertTrue(asyncio.run(t.connect()))
        self.assertEqual(t.firmware, "fake-fw")
        asyncio.run(t.disconnect())

    def test_boot_scan_window_is_hardware_evidenced(self):
        """The 3s burst missed the Switch's sparse boot advertising ~half
        the time (live capture: 8 nameless advs over 18s -> ~1 per 2.2s).
        The scan window must cover a full boot-advertising quiet gap with
        margin: >= 9 scan intervals so one 2.2s-spaced packet is a near
        certainty, not a coin flip."""
        self.assertGreaterEqual(main_mod.SCAN_TIMEOUT_S, 9.0)


# ---- --sim end-to-end through run_blocking ---------------------------------------

class TestSimServerBoots(unittest.TestCase):
    """The full --sim stack on a real bound port: status shows connected,
    Switch 2 Demo, sim=true — proving the factory's fresh session wired
    its on_change to the live server (no wiring -> name stays null).
    """

    def test_status_reaches_connected_over_http(self):
        args = parse(["--sim"])
        supervisor, session, sim, run_kwargs = main_mod.build_app(args)
        stop_event = threading.Event()
        ports = []
        original_hook = run_kwargs["on_server"]

        def on_server(server):
            ports.append(server.port)
            original_hook(server)

        # run_blocking's loop thread GCs with the loop unclosed (harmless
        # shutdown fast-path) -> the warning is noise; keep output pristine
        # without asserting on shutdown internals owned by Task 4.
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", ResourceWarning)
            # and its startup print (a feature live, noise in a suite):
            # print() resolves sys.stdout per call, so the redirect covers
            # the bridge thread too.
            captured = io.StringIO()
            with redirect_stdout(captured):
                thread = threading.Thread(
                    target=lambda: run_blocking("127.0.0.1", 0, supervisor,
                                                session, sim=sim,
                                                on_server=on_server,
                                                stop_event=stop_event),
                    daemon=True)
                thread.start()
                try:
                    deadline = time.monotonic() + 15.0
                    while not ports:
                        if time.monotonic() > deadline:
                            self.fail("run_blocking never constructed the "
                                      "server")
                        time.sleep(0.02)
                    port = ports[0]
                    snap = None
                    deadline = time.monotonic() + 15.0
                    while time.monotonic() < deadline:
                        try:
                            conn = http.client.HTTPConnection(
                                "127.0.0.1", port, timeout=5)
                            conn.request("GET", "/api/status")
                            resp = conn.getresponse()
                            body = resp.read()
                            conn.close()
                            if resp.status == 200:
                                snap = json.loads(body.decode("utf-8"))
                        except OSError:
                            pass
                        if snap and snap.get("link") == "connected" and \
                                (snap.get("device") or {}).get("name"):
                            break
                        time.sleep(0.05)
                    self.assertIsNotNone(snap,
                                          "no /api/status response parsed")
                    self.assertEqual(snap["link"], "connected")
                    self.assertEqual(snap["device"]["name"], "Switch 2 Demo")
                    self.assertTrue(snap["sim"])
                    self.assertTrue(snap["lan"]["url"].endswith(f":{port}"))
                finally:
                    stop_event.set()
                    thread.join(timeout=8.0)
                gc.collect()          # loop GCs inside the warning filter
            self.assertIn("listening", captured.getvalue())  # it did print
        self.assertFalse(thread.is_alive())


# ---- --scan-only ----------------------------------------------------------------

class _Dev:
    name = "Switch 2 Demo"
    address = "02:00:00:00:00:01"


class _RichDev(_Dev):
    rssi = -79
    uuids = ["0000fee7-0000-1000-8000-00805f9b34fb"]


class TestScanOnly(unittest.TestCase):

    def test_found_exit_0_prints_identity(self):
        lines = []

        async def scanner(timeout):
            return _Dev()

        rc = main_mod.run_scan_only(scanner=scanner, timeout=0.01,
                                    out=lines.append)
        self.assertEqual(rc, 0)
        text = "\n".join(lines)
        self.assertIn("Switch 2 Demo", text)
        self.assertIn("02:00:00:00:00:01", text)
        self.assertNotIn("rssi", text)          # absent attrs stay hidden

    def test_found_with_rssi_and_uuids_prints_them(self):
        lines = []

        async def scanner(timeout):
            return _RichDev()

        rc = main_mod.run_scan_only(scanner=scanner, timeout=0.01,
                                    out=lines.append)
        self.assertEqual(rc, 0)
        text = "\n".join(lines)
        self.assertIn("rssi=-79", text)
        self.assertIn("0000fee7-0000-1000-8000-00805f9b34fb", text)

    def test_no_candidates_exit_2(self):
        lines = []

        async def scanner(timeout):
            return None

        rc = main_mod.run_scan_only(scanner=scanner, timeout=0.01,
                                    out=lines.append)
        self.assertEqual(rc, 2)
        self.assertIn("no candidates", "\n".join(lines).lower())

    def test_scan_error_exit_1(self):
        lines = []

        async def scanner(timeout):
            raise OSError("radio off")

        rc = main_mod.run_scan_only(scanner=scanner, timeout=0.01,
                                    out=lines.append)
        self.assertEqual(rc, 1)
        self.assertIn("scan failed", "\n".join(lines).lower())


# ---- bleak import probe (final-review Must-Fix 2) -----------------------------------

class TestBleakProbe(unittest.TestCase):
    """Final-review M2: the real (non-sim) path must fail loudly when the
    interpreter lacks bleak — a clean stderr message and exit 2, never a
    "working" bridge that scans forever with the failure buried in the
    frame log. --sim and --scan-only contracts stay intact.
    """

    def setUp(self):
        # Make any import of bridge.bleak_transport genuinely re-run: the
        # module may already be cached by earlier tests (the real bleak is
        # installed on this host), which would bypass the failure entirely.
        import builtins
        import bridge
        self._bridge_pkg = bridge
        self._saved_mod = sys.modules.pop("bridge.bleak_transport", None)
        self._saved_attr = bridge.__dict__.pop("bleak_transport", None)
        self._saved_import = builtins.__import__

    def tearDown(self):
        import builtins
        builtins.__import__ = self._saved_import
        if self._saved_attr is not None:
            setattr(self._bridge_pkg, "bleak_transport", self._saved_attr)
        if self._saved_mod is not None:
            sys.modules["bridge.bleak_transport"] = self._saved_mod
        else:
            sys.modules.pop("bridge.bleak_transport", None)

    def _bleakless(self):
        """Point __import__ at a wrapper that refuses exactly the probe's
        imports, delegating everything else to the real machinery."""
        import builtins
        real_import = builtins.__import__

        def bleakless(name, *args, **kwargs):
            if name in ("bleak", "bridge.bleak_transport"):
                raise ImportError("No module named 'bleak'")
            return real_import(name, *args, **kwargs)

        builtins.__import__ = bleakless

    def test_real_path_exit2_stderr_message_when_bleak_missing(self):
        """main() on the real path: stderr gets the actionable message,
        SystemExit(2) — the loud, early death the review demanded."""
        import builtins
        self._bleakless()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as cm:
                main_mod.main([])              # real (non-sim) device mode
        self.assertEqual(cm.exception.code, 2)
        text = stderr.getvalue()
        self.assertIn("bleak is not installed for this interpreter", text)
        self.assertIn(sys.executable, text)
        self.assertIn('-m pip install -r requirements.txt', text)

    def test_sim_path_unaffected_by_missing_bleak(self):
        """--sim never runs the probe: it boots bleak-free. The probe must
        not even be called, and main must proceed to build_app/run_blocking
        and return 0."""
        supervisor, session = object(), object()
        run_kwargs = {"on_server": lambda server: None}

        def fake_build_app(args, **kwargs):
            return supervisor, session, True, run_kwargs

        ran = []

        def fake_run_blocking(*args, **kwargs):
            ran.append(True)

        with mock.patch.object(main_mod, "_check_bleak") as probe, \
                mock.patch.object(main_mod, "build_app", fake_build_app), \
                mock.patch.object(main_mod, "run_blocking", fake_run_blocking):
            rc = main_mod.main(["--sim"])
        self.assertEqual(rc, 0)                    # boots fine without bleak
        probe.assert_not_called()                  # sim: probe never runs
        self.assertEqual(ran, [True])              # the stack actually ran

    def test_scan_only_probe_fails_loudly_too(self):
        """--scan-only uses the same probe: consistent, not a raw traceback."""
        self._bleakless()
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            with self.assertRaises(SystemExit) as cm:
                main_mod.main(["--scan-only"])
        self.assertEqual(cm.exception.code, 2)
        self.assertIn("bleak is not installed for this interpreter",
                      stderr.getvalue())

    def test_probe_passes_silently_when_bleak_imports(self):
        """bleak present (this host has it): the probe returns None, so the
        real path proceeds past it unchanged."""
        self.assertIsNone(main_mod._check_bleak())


# ---- autostart scripts --------------------------------------------------------------

class TestAutostartScripts(unittest.TestCase):
    """DryRun prints the equivalent command and registers nothing; with
    BRIDGE_TASK_EXEC set, the real path logs the command to that file
    instead of Task Scheduler (tests prove both without registering)."""

    TASK = "Switch2BridgeTestDoNotUse"

    def _powershell(self, script, script_args=(), extra_env=None):
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-File", str(SCRIPTS / script), "-TaskName", self.TASK]
        cmd += list(script_args)
        env = dict(os.environ, **(extra_env or {}))
        result = subprocess.run(cmd, capture_output=True, text=True,
                                timeout=60, cwd=str(REPO_ROOT), env=env)
        self.assertEqual(result.returncode, 0,
                         f"{script} failed: {result.stderr}")
        return result.stdout

    def _task_exists(self):
        r = subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "if (Get-ScheduledTask -TaskName '%s' -ErrorAction "
             "SilentlyContinue) { 'yes' } else { 'no' }" % self.TASK],
            capture_output=True, text=True, timeout=30)
        return r.stdout.strip().lower() == "yes"

    def test_install_dryrun_prints_equivalent_registers_nothing(self):
        out = self._powershell("install-task.ps1", ["-DryRun"])
        self.assertIn("Register-ScheduledTask", out)
        self.assertIn(self.TASK, out)
        self.assertIn(str(REPO_ROOT / '.venv' / 'Scripts' / 'python.exe'), out)
        self.assertIn("-m bridge --port 8765", out)
        self.assertIn("AtLogOn", out)
        self.assertIn("-RestartCount 3", out)
        self.assertIn("-RestartInterval", out)
        # and the working directory is the repo root this test runs in
        self.assertIn(str(REPO_ROOT), out)
        self.assertFalse(self._task_exists())

    def test_install_via_exec_seam_logs_full_command(self):
        with tempfile.TemporaryDirectory() as td:
            seam = os.path.join(td, "exec.log")
            out = self._powershell("install-task.ps1",
                                   extra_env={"BRIDGE_TASK_EXEC": seam})
            self.assertIn("logged", out.lower())   # told us it was a log
            logged = pathlib.Path(seam).read_text(encoding="utf-8")
        self.assertIn("Register-ScheduledTask", logged)
        self.assertIn(self.TASK, logged)
        self.assertIn(str(REPO_ROOT / '.venv' / 'Scripts' / 'python.exe'), logged)
        self.assertIn("-m bridge --port 8765", logged)
        self.assertIn("AtLogOn", logged)
        self.assertIn("-RestartCount 3", logged)
        self.assertIn("-RestartInterval", logged)
        self.assertIn(str(REPO_ROOT).lower(), logged.lower())
        self.assertFalse(self._task_exists())

    def test_uninstall_dryrun_prints_equivalent(self):
        out = self._powershell("uninstall-task.ps1", ["-DryRun"])
        self.assertIn("Unregister-ScheduledTask", out)
        self.assertIn(self.TASK, out)
        self.assertFalse(self._task_exists())

    def test_uninstall_via_exec_seam_logs_command(self):
        with tempfile.TemporaryDirectory() as td:
            seam = os.path.join(td, "exec.log")
            self._powershell("uninstall-task.ps1",
                             extra_env={"BRIDGE_TASK_EXEC": seam})
            logged = pathlib.Path(seam).read_text(encoding="utf-8")
        self.assertIn("Unregister-ScheduledTask", logged)
        self.assertIn(self.TASK, logged)
        self.assertIn("SilentlyContinue", logged)   # idempotent uninstall


if __name__ == "__main__":
    unittest.main()
