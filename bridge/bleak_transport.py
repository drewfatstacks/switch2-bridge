"""Thin bleak adapter: the only module that imports bleak.

All supervision logic lives in `supervisor.py`; all session semantics
live in `device.py`. This file only maps bleak surfaces to the
`FrameTransport` seam so tests never need a radio:

- `find_device(timeout)`: scan by service UUID `0000fee7-…` (primary
  identity), with an exact, case-insensitive model name fallback.
- `BleakTransport.connect()`: wrap `BleakClient(device)`, subscribe
  notifications on FEC2 (`on_frame(bytes(data))`), route the WinRT
  disconnect callback to `on_link_lost()`.
- Writes go to FEC1 with `response=False` (write-without-response,
  matching the spike).

"""

from bleak import BleakClient, BleakScanner
from bleak.backends.device import BLEDevice

import asyncio

from . import protocol
from .transport import FrameTransport

DEVICE_NAME = "Switch 2"
# The device advertises sparsely while booting (~1 packet / 2.2s, nameless;
# hardware capture 2026-11-24). The window must span several quiet gaps.
SCAN_TIMEOUT_S = 10.0


def _match(device, advertisement) -> bool:
    """The device's two identity signals: its service UUID (present even
    in the nameless boot advertisements) or its (case-insensitive) name."""
    if str(protocol.UUIDS["control"]).lower() in [
            str(u).lower() for u in advertisement.service_uuids]:
        return True
    name = advertisement.local_name or device.name or ''
    return DEVICE_NAME.casefold() == name.casefold()


async def find_device(timeout: float = SCAN_TIMEOUT_S) -> BLEDevice | None:
    """Locate the Switch 2: one continuous watch for the whole window,
    returning the first advertisement that matches either identity
    signal. Continuous (not burst) because boot advertising is ~1 packet
    every 2.2s: an event-driven return fires the moment one lands, and
    even a full-window miss is one *short* backoff cycle, not a coin
    flip stacked on a coin flip."""
    seen = asyncio.get_running_loop().create_future()

    def _cb(device, adv):
        if not seen.done() and _match(device, adv):
            seen.set_result(device)

    scanner = BleakScanner(detection_callback=_cb)
    await scanner.start()
    try:
        return await asyncio.wait_for(seen, timeout=timeout)
    except asyncio.TimeoutError:
        return None
    finally:
        try:
            await scanner.stop()
        except Exception:
            pass                      # stop is best-effort; loop owns radio


class BleakTransport(FrameTransport):
    """One BLE link to a Switch 2 via bleak on Windows/WinRT."""

    def __init__(self, device: BLEDevice,
                 on_frame=lambda _f: None, on_link_lost=lambda: None):
        super().__init__(on_frame, on_link_lost)
        self.device = device
        self.client: BleakClient | None = None

    async def connect(self) -> bool:
        if self.client is not None and self.client.is_connected:
            return True
        self.client = BleakClient(
            self.device, disconnected_callback=self._on_disconnect)
        try:
            await self.client.connect()
            await self.client.start_notify(
                protocol.UUIDS["notify"],
                lambda _char, data: self.on_frame(bytes(data)))
        except asyncio.CancelledError:
            await self.disconnect()
            raise
        except Exception:
            await self.disconnect()
            return False
        return True

    async def read_firmware(self):
        # DIS version string, best-effort. This device family exposes no
        # 0x2A26 Firmware Revision at all: the build string ("SW2-261202-011",
        # live-verified 2026-12-12) rides 0x2A28 Software Revision, so try
        # that first and keep 0x2A26 as the generic-DIS fallback. A missing
        # read must never fail the connect or block the bootstrap writes.
        for uuid in ("00002a28-0000-1000-8000-00805f9b34fb",
                     "00002a26-0000-1000-8000-00805f9b34fb"):
            try:
                raw = await self.client.read_gatt_char(uuid)
                self.firmware = raw.decode(
                    "utf-8", "replace").replace("\x00", "").strip() or None
            except Exception:
                self.firmware = None
            if self.firmware:
                break
        return self.firmware

    def _on_disconnect(self, _client):
        self.on_link_lost()

    async def disconnect(self):
        client, self.client = self.client, None
        if client is None:
            return
        try:
            await client.disconnect()
        except Exception:
            pass                              # never raises per the ABC

    async def write(self, data: bytes) -> None:
        if self.client is None:
            raise protocol.ProtocolError("bleak link is down")
        await self.client.write_gatt_char(
            protocol.UUIDS["write"], bytes(data), response=False)

    def is_alive(self) -> bool:
        return self.client is not None and self.client.is_connected
