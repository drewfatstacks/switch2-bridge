"""`python -m bridge` — the always-on Switch 2 bridge entrypoint.

    python -m bridge                       # real device, LAN on port 8765
    python -m bridge --sim                 # simulated device (dev)
    python -m bridge --scan-only           # radio sanity: list the Switch 2
    python -m bridge --host 127.0.0.1 --port 9000

Wiring (Task 4's carried contract): the supervisor's factory builds each
fresh `DeviceSession`, and every one built after the server exists gets
its `on_change`/`on_log` wired to the live `BridgeServer` — via the
`on_server` hook `run_blocking` fires right after constructing it. The
factory closes over a late-bound holder the hook fills; pre-server
sessions are left bare (the server wires its own handed session in its
constructor).

Real (non-sim) wiring: `Supervisor` over a factory building
`AutoScanBleakTransport` sessions — a `FrameTransport` whose `connect()`
runs `find_device()` (service UUID first, name second) and then
delegates to a real `BleakTransport` over the found device. The
supervisor's factory is sync, so discovery rides inside `connect()`:
an absent device returns False there and the supervisor's existing
backoff ladder arms — no committed Task-3 file needed to change.

`--scan-only` is Task 3's discovery UX for radio sanity: print the
candidate (name/address, rssi/uuids when the platform reports them) or
`no candidates`, exit 0 when found / 2 when absent / 1 on a scan error.
"""

import argparse
import asyncio
import sys

from .device import DeviceSession
from .protocol import ProtocolError
from .server import run_blocking
from .supervisor import Supervisor
from .transport import FrameTransport, SimTransport

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8765
# The Switch 2 advertises sparsely and namelessly while booting (live
# hardware capture: 8 advs over 18s ~= one per 2.2s, empty local name).
# A 3s burst window is a coin flip against that cadence and turned
# power-on into 30-120s of bounce. A 10s window spans ~4 quiet gaps, so
# the first boot packet is effectively certain to land inside it.
SCAN_TIMEOUT_S = 10.0
BACKGROUND_SCAN_S = 60.0


def build_parser() -> argparse.ArgumentParser:
    """The CLI surface (tested without touching sockets or the radio)."""
    parser = argparse.ArgumentParser(
        prog="python -m bridge",
        description="Always-on Dr.Dabber Switch 2 bridge: owns the BLE "
                    "link and serves the Ember UI + APIs on your private LAN.")
    parser.add_argument("--host", default=DEFAULT_HOST,
                        help="bind address (default: %(default)s for LAN); use 127.0.0.1 for local-only access")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help="bind port (default: %(default)s)")
    parser.add_argument("--sim", action="store_true",
                        help="serve a simulated Switch 2 instead of scanning "
                             "for real hardware")
    parser.add_argument("--scan-only", action="store_true",
                        help="scan for the Switch 2, print what the radio "
                             "sees, and exit (0 found / 2 no candidates / "
                             "1 scan failed)")
    return parser


class AutoScanBleakTransport(FrameTransport):
    """Discovery + bleak link in one FrameTransport.

    `connect()` runs the injected `scanner` (default: bleak_transport's
    `find_device`); on a hit it delegates to a `transport_cls` transport
    over the found device. Discovery stays separate from the connection
    attempt so an empty scan never announces a connection to clients.
    """

    def __init__(self, scanner=None, transport_cls=None):
        from . import bleak_transport
        super().__init__()
        self.scanner = scanner if scanner is not None \
            else bleak_transport.find_device
        self.transport_cls = transport_cls if transport_cls is not None \
            else bleak_transport.BleakTransport
        self.inner = None            # the live BleakTransport once connected

    @property
    def discovering(self):
        return self.inner is None

    async def connect(self) -> bool:
        try:
            device = await self.scanner(BACKGROUND_SCAN_S)
        except Exception as error:
            self.failure = f'Bluetooth scan failed: {error}'
            return False
        if device is None:
            return False
        self.inner = self.transport_cls(device, self.on_frame,
                                        self.on_link_lost)
        inner = self.inner
        connected = await inner.connect()
        if self.inner is not inner:
            await inner.disconnect()
            return False
        if not connected:
            self.failure = 'Device found but Bluetooth connection failed'
            self.inner = None
            return False
        self.firmware = self.inner.firmware   # DIS string for the fold
        return True

    async def read_firmware(self):
        if self.inner and not self.firmware:
            self.firmware = await self.inner.read_firmware()
        return self.firmware

    async def disconnect(self):
        inner, self.inner = self.inner, None
        if inner is not None:
            try:
                await inner.disconnect()
            except Exception:
                pass                             # never raises per the ABC

    async def write(self, data: bytes) -> None:
        if self.inner is None:
            raise ProtocolError("no device link is established")
        await self.inner.write(data)

    def is_alive(self) -> bool:
        return self.inner is not None and self.inner.is_alive()


def build_app(args, *, scanner=None, transport_cls=None):
    """Parse-level wiring: everything `run_blocking` needs, no sockets.

    Returns `(supervisor, session, sim, run_kwargs)`:
    - `sim` mode: the supervisor's factory builds `SimTransport`
      sessions, and ONE extra session is pre-built and handed back so
      `run_blocking` passes it to the server constructor (the proven
      Task-4 sim pattern: constructor wires callbacks + deep-copies the
      at-rest snapshot before the supervisor starts).
    - real mode: the factory builds `AutoScanBleakTransport` sessions;
      `session` is None (the supervisor owns every session).
    - `run_kwargs` is exactly `{"on_server": hook}` — the hook that fills
      the factory's late-bound holder with the live server.
    """
    holder = {}                                  # {server: BridgeServer}
    live = holder                                # factory's closure target

    if args.sim:
        def factory():
            session = DeviceSession(SimTransport())
            srv = live.get("server")
            if srv is not None:
                session.on_change = srv.on_device_change
                session.on_log = srv.on_device_log
            return session
    else:
        def factory():
            session = DeviceSession(
                AutoScanBleakTransport(scanner=scanner,
                                       transport_cls=transport_cls))
            srv = live.get("server")
            if srv is not None:
                session.on_change = srv.on_device_change
                session.on_log = srv.on_device_log
            return session

    supervisor = Supervisor(factory)
    session = factory() if args.sim else None
    # The pre-built sim session is wired by run_blocking's server
    # constructor (not the hook): the hook wires sessions the FACTORY
    # builds from then on. Mark it server-owned by not wiring here.

    def on_server(server):
        live["server"] = server

    return supervisor, session, bool(args.sim), {"on_server": on_server}


def run_scan_only(scanner=None, timeout: float = SCAN_TIMEOUT_S,
                  out=print) -> int:
    """Radio sanity: one scan pass, print the candidate, return a code.

    Exit codes: 0 found, 2 no candidates, 1 scan failed. `scanner` is
    injectable (tests); default is bleak's find_device. Prints
    name/address, plus rssi/uuids when the platform's result carries
    them (WinRT results may not).
    """
    from . import bleak_transport
    if scanner is None:
        scanner = bleak_transport.find_device
    try:
        device = asyncio.run(scanner(timeout))
    except Exception as e:
        out(f"scan failed: {e}")
        return 1
    if device is None:
        out("no candidates")
        return 2
    line = f"{device.name!r} @ {device.address}"
    rssi = getattr(device, "rssi", None)
    if rssi is not None:
        line += f" rssi={rssi}"
    uuids = getattr(device, "uuids", None)
    if uuids:
        line += f" uuids={','.join(uuids)}"
    out(line)
    return 0


def _check_bleak() -> str | None:
    """Probe the real path's one hard dependency: the bleak import.

    Report the interpreter that actually launched the bridge, since a
    different installation on PATH may have its own copy of bleak.
    """
    try:
        from . import bleak_transport       # noqa: F401  (import probe)
        return None
    except ImportError as e:
        return (f"bleak is not installed for this interpreter ({e}); "
                "real-device mode needs it. Run: "
                f'& "{sys.executable}" -m pip install -r requirements.txt - or use '
                "--sim for the simulated device (see README 'Install').")


def _bleak_probe_fail(err: str):
    """The probe failed on a path that needs the radio: loud, then exit 2
    (the scan-only 'radio unusable' code; `sys.exit(main())` turns the
    raised SystemExit into the process exit code)."""
    print(f"error: {err}", file=sys.stderr)
    raise SystemExit(2)


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.scan_only:
        # Same probe, consistent on every path where the bleak transport
        # would actually be used: scan-only means it surfaces here too,
        # as a clean actionable error (not a raw import traceback).
        err = _check_bleak()
        if err is not None:
            _bleak_probe_fail(err)
        return run_scan_only()
    if not args.sim:
        # Up-front probe on the REAL path: a missing bleak must be a
        # loud, actionable exit - never a "working" bridge that scans
        # forever with the failure buried in the frame log. --sim needs
        # no radio.
        err = _check_bleak()
        if err is not None:
            _bleak_probe_fail(err)

    supervisor, session, sim, run_kwargs = build_app(args)
    if args.host == DEFAULT_HOST:
        print("LAN access enabled without a password. Use only on a trusted private network. "
              "For local access only, use --host 127.0.0.1.", flush=True)
    print(f"Switch 2 bridge starting on {args.host}:{args.port}"
          f"{' (simulated device)' if sim else ''}...", flush=True)
    run_blocking(args.host, args.port, supervisor, session, sim=sim,
                 **run_kwargs)
    return 0


if __name__ == "__main__":
    sys.exit(main())
