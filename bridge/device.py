"""DeviceSession: owns one transport, tracks one Switch 2 in a snapshot.

The session is the sole writer to the device: every command serializes
through a 250 ms write queue (the hardware lockup rule), and each command
awaits its actual write so callers see echoed state on return — commands
dropped by a link loss raise CommandError instead of pretending success.
Incoming frames are decoded and folded into `snapshot` (`_apply` ports
web/device.js:186-235 `_onNotify`/`_absorb`); `on_change` fires with a
deep copy after any mutation (callers may keep/serialize it) and `on_log`
records every frame in both directions.

Snapshot sections (Task 4's JSON shape): `device`, `status`, `presets`,
`analytics`, `cleaning`; inner keys use the plan's names where given,
otherwise the decoder's field names.
"""

import asyncio
import copy
import time
from collections.abc import Callable

from . import protocol
from .transport import FrameTransport

MIN_WRITE_GAP = 0.250          # seconds between writes (hardware rule)
STATUS_FIELDS = ("preset", "ledMode", "heating", "autoShutoffMin",
                 "autoShutoffRemainMin", "currentTemp", "unit", "sessionLeftSec",
                 "haptic", "sessionExtend", "battery", "charging", "brightness")
PRESET_FIELDS = ("tempF", "tempC", "profile", "holdS")


class CommandError(protocol.ProtocolError):
    """A command was issued with nothing to echo (no A9 yet) or link dead."""


def _empty_snapshot() -> dict:
    return {
        "device": {"name": None, "serial": None, "model": None,
                   "firmware": None},
        "status": {f: None for f in STATUS_FIELDS},
        "presets": {},
        "analytics": {},
        "cleaning": {"active": False, "secondsLeft": 0},
        # Not in Task 4's canonical JSON merge; session-level detail for the
        # custom-color editor (per-slot RGB from AD/AE/AF echoes), keyed by
        # the decoder's field names.
        "customColors": {str(i): None for i in (1, 2, 3)},
    }


class DeviceSession:
    """One device link: rx pump, tx write queue, JSON snapshot state."""

    def __init__(self, transport: FrameTransport,
                 on_change=None, on_log=None):
        self.transport = transport
        self.on_change = on_change
        self.on_log = on_log
        self.snapshot = _empty_snapshot()
        self.last_status = None                  # decoded A9 (echo source)
        self.startup_progress_at = None
        self._outbox: asyncio.Queue = asyncio.Queue()   # (frame, kind, future)
        self._writer = None
        self._last_write_time = 0.0
        self._running = False
        self._alive = False
        self._stopped = False
        self._link_lost = asyncio.Event()
        self._cmd_lock = asyncio.Lock()          # serializes command producers
        self._name_chunks = []                   # C1/C2 accumulation

        # Rx wiring: frames apply as they arrive (single event loop, no queue).
        transport.on_frame = self._apply
        transport.on_link_lost = self._on_link_lost

    async def run(self):
        """Connect, clock-sync + request the dump, pump frames forever.

        Terminal after stop(): returns immediately without reconnecting
        (stop() is one-way — build a new session to talk to the device again).
        """
        if self._stopped:
            return
        # Pre-arm the loss latch BEFORE connecting: a power-cut landing
        # anywhere in the connect window must still wake run().
        self._link_lost.clear()
        if not await self.transport.connect():
            return
        if self._stopped:                        # stop() landed mid-connect
            await self.transport.disconnect()
            return
        self._running = True
        self._alive = True
        # DIS firmware string, read by the transport at connect: fold it
        # into the snapshot now (frames may never fire it) and tell the
        # consumers once. The dump/status frames below refresh the rest.
        fw = getattr(self.transport, "firmware", None)
        if fw:
            self.snapshot["device"]["firmware"] = fw
            if self.on_change:
                self.on_change(copy.deepcopy(self.snapshot))
        self._writer = asyncio.get_running_loop().create_task(self._write_loop())
        try:
            # The bootstrap writes go INSIDE the protecting try (Task-3
            # review finding): clock_sync/REQUEST_DUMP can raise (link
            # loss -> CommandError, an exploding sink, a racing stop())
            # and the finally must still cancel the writer — a parked
            # _write_loop() with nothing to wake it would otherwise
            # outlive run() forever.
            await self._submit_bootstrap(protocol.clock_sync(), "clock_sync")
            await self._submit_bootstrap(protocol.REQUEST_DUMP, "request_dump")
            self.startup_progress_at = time.monotonic()
            if not fw and hasattr(self.transport, 'read_firmware') and self._alive:
                try:
                    version = await asyncio.wait_for(self.transport.read_firmware(), timeout=1.5)
                except Exception:
                    version = None
                if version and self._alive:
                    self.snapshot['device']['firmware'] = version
                    if self.on_change:
                        self.on_change(copy.deepcopy(self.snapshot))
            await self._link_lost.wait()         # frames arrive via self._apply
        finally:
            self._running = False
            self._cancel_writer()

    def _on_link_lost(self):
        self._alive = False
        self._link_lost.set()

    # ---- receiving ---------------------------------------------------------

    def _apply(self, frame: bytes):
        try:
            f = protocol.decode_frame(frame)
        except protocol.ProtocolError:
            self._log("rx", frame, kind="malformed")
            return
        if self.last_status is None and self.startup_progress_at is not None:
            self.startup_progress_at = time.monotonic()
        self._log("rx", frame, kind=f.get("type"))
        # About-to-mutate note: `changed` gates the deep-copied on_change
        # push below; the live snapshot may keep mutating after this.
        t = f.get("type")
        snap = self.snapshot
        changed = False
        if t == "status":
            self.last_status = f
            snap["status"] = {k: f.get(k) for k in STATUS_FIELDS}
            changed = True
        elif t in ("preset_temp", "heating_profile", "hold_time"):
            slot = str(f.get("preset"))
            entry = snap["presets"].setdefault(slot, dict.fromkeys(PRESET_FIELDS))
            if t == "preset_temp":
                entry["tempF"] = f.get("tempF")
                entry["tempC"] = f.get("tempC")
            elif t == "heating_profile":
                entry["profile"] = f.get("profile")
            else:
                entry["holdS"] = f.get("seconds")
            changed = True
        elif t == "analytics":
            snap["analytics"].update({k: v for k, v in f.items() if k not in
                                      ("type", "opcode", "hex", "raw", "subtype")})
            changed = True
        elif t == "cleaning":
            snap["cleaning"] = {"active": f.get("active"),
                                "secondsLeft": f.get("secondsLeft")}
            changed = True
        elif t == "name_chunk":
            chunk = f.get("chunk") or b""
            if f.get("first"):
                self._name_chunks = [chunk]
            else:
                self._name_chunks.append(chunk)
            name = b"".join(self._name_chunks).split(b"\x00", 1)[0]
            snap["device"]["name"] = name.decode("ascii", "replace").strip()
            changed = True
        elif t == "serial":
            snap["device"]["serial"] = f.get("serial")
            changed = True
        elif t == "info":
            snap["device"]["model"] = f.get("text")
            changed = True
        elif t == "custom_color":
            # AD/AE/AF first-class decode (slot r g b): the primary path.
            snap["customColors"][str(f["preset"])] = {
                "r": f["r"], "g": f["g"], "b": f["b"]}
            changed = True
        elif t == "unknown":
            # Fallback salvage: an AD-AF-shaped frame the decoder didn't
            # model (e.g. future firmware variants) still populates the
            # color editor rather than vanishing.
            raw = f.get("raw") or b""
            if len(raw) >= 6 and 0xAD <= f.get("opcode", 0) <= 0xAF and raw[1] == 6:
                slot = str(f["opcode"] - 0xAC)      # AD=1, AE=2, AF=3
                snap["customColors"][slot] = {"r": raw[2], "g": raw[3], "b": raw[4]}
                changed = True
        if changed and self.on_change:
            # Deep copy: consumers may hold or serialize it from another
            # thread while _apply keeps mutating the live snapshot at 2 Hz.
            self.on_change(copy.deepcopy(self.snapshot))

    def _log(self, direction: str, frame: bytes, kind):
        if self.on_log:
            self.on_log({"dir": direction, "hex": frame.hex(), "kind": kind})

    # ---- sending: one queue, 250 ms floor ----------------------------------

    async def _submit_bootstrap(self, frame: bytes, kind: str):
        """run()'s connect writes: log + enqueue, no ready-check, wait for send."""
        self._log("tx", frame, kind=kind)
        fut = await self._enqueue(frame, kind)
        await fut

    async def _enqueue(self, frame: bytes | Callable[[], bytes], kind: str) -> asyncio.Future:
        fut = asyncio.get_running_loop().create_future()
        await self._outbox.put((frame, kind, fut))
        return fut

    async def _write_loop(self):
        loop = asyncio.get_running_loop()
        fut = None
        try:
            while self._alive:
                frame, kind, fut = await self._outbox.get()
                if not self._alive:                # link died: drop
                    return
                elapsed = loop.time() - self._last_write_time
                wait = MIN_WRITE_GAP - elapsed
                if wait > 0:
                    await asyncio.sleep(wait)       # was mid-pace. finally covers
                if not self._alive:                # died while pacing
                    return
                if fut.cancelled():
                    continue
                if callable(frame):
                    try:
                        frame = frame()
                        self._log('tx', frame, kind=kind)
                    except Exception as error:
                        fut.set_exception(error)
                        continue
                try:
                    await self.transport.write(frame)
                except Exception:
                    self._on_link_lost()           # write failed mid-link
                    return
                self._last_write_time = loop.time()
                if not fut.done():
                    fut.set_result(None)
                fut = None
        finally:
            # Cancellation-safe cleanup: whatever way the loop ends (its own
            # death checks, run()'s finally cancelling it mid-item, stop()),
            # the in-flight future settles and everything queued behind it
            # is drained — no orphans.
            if fut is not None and not fut.done():
                fut.set_exception(CommandError("dropped: link lost"))
            self._drain_queue()

    def _drain_queue(self):
        while True:
            try:
                _frame, _kind, fut = self._outbox.get_nowait()
            except asyncio.QueueEmpty:
                return
            if not fut.done():
                fut.set_exception(CommandError("dropped: link lost"))

    def _cancel_writer(self):
        if self._writer is not None:
            self._writer.cancel()
            self._writer = None

    # ---- commands (serialize: lock + gap queue) ------------------------------

    def _check_ready(self):
        if self._stopped or not self._alive:
            raise CommandError("link is dead" if self.last_status is not None
                               else "no device status yet")
        if self.last_status is None:
            raise CommandError("no device status yet")

    async def _submit(self, build: Callable[[], bytes], kind: str):
        """Public single-frame command: ready-check, then a locked write."""
        self._check_ready()
        async with self._cmd_lock:
            self._check_ready()                    # re-check under the lock
            fut = await self._enqueue(build, kind)
        await fut                               # completes after the real write

    async def start_heat(self):
        await self._submit(
            lambda: protocol.encode_settings(self.last_status, {"heating": True}),
            "start_heat")

    async def stop_heat(self):
        await self._submit(
            lambda: protocol.encode_settings(self.last_status, {"heating": False}),
            "stop_heat")

    async def set_setting(self, changes: dict):
        await self._submit(
            lambda: protocol.encode_settings(self.last_status, changes),
            "set_setting")

    async def clean_start(self):
        await self._submit(lambda: protocol.encode_cleaning(True), "clean_start")

    async def clean_stop(self):
        await self._submit(lambda: protocol.encode_cleaning(False), "clean_stop")

    async def set_preset_temp(self, slot: int, temp_f: int):
        await self._submit(lambda: protocol.encode_set_preset_temp(slot, temp_f),
                           "set_preset_temp")

    async def set_hold_time(self, slot: int, seconds: int):
        """Experimental: the B7 frame parses/sends fine but fw V2.0.0 has
        been seen to ignore it (per dr-dabber-ha); the snapshot stays
        truth-only via the device's own A7 echo, if any."""
        await self._submit(lambda: protocol.encode_set_hold_time(slot, seconds),
                           "set_hold_time")

    async def set_heating_profile(self, slot: int, code: int):
        """Experimental: B5 profile write; fw V2.0.0 may ignore it like the
        other experimental frames. `code` is the profile byte (0xA1 Steady,
        ..., 0xE1 Hill, 0xF1 custom) — the encoder range-checks it."""
        await self._submit(
            lambda: protocol.encode_set_heating_profile(slot, code),
            "set_heating_profile")

    async def set_custom_color(self, slot: int, r: int, g: int, b: int):
        await self._submit(lambda: protocol.encode_custom_color(slot, r, g, b),
                           "set_custom_color")

    async def rename(self, name: str):
        """Atomic: the lock spans BOTH frames, so no command can interleave
        D1/[other]/D2 and leave the device with a torn name."""
        c1, c2 = protocol.encode_device_name(name)
        self._check_ready()
        async with self._cmd_lock:
            self._check_ready()                    # re-check under the lock
            for frame, kind in ((c1, "rename_1"), (c2, "rename_2")):
                self._log("tx", frame, kind=kind)
                fut = await self._enqueue(frame, kind)
                await fut                          # inside the lock: D1 sent
                                                  # before D2 is even built

    async def stop(self):
        """Disconnect, drain the queue, stop all callbacks. Idempotent."""
        if self._stopped:
            return
        self._stopped = True
        self._alive = False
        self._link_lost.set()                   # wakes run() if it's waiting
        self._drain_queue()
        self._cancel_writer()
        await self.transport.disconnect()
