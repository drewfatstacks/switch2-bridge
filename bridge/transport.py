"""Frame transports: the abstract link seam + a simulated Switch 2 for dev.

`FrameTransport` is the only I/O surface `DeviceSession` sees; Task 3's
`BleakTransport` implements the same ABC. `SimTransport` ports the state
semantics of `SimulatedSwitch2` (web/device.js:340-430) — 2 Hz tick loop,
settings echo, cleaning countdown — replaying the real spike dump on connect
so downstream tasks develop against captured bytes.

Ledger ruling (pre-flight #2): host frames (B9/C6/B3/BD-BF/D1-D2) are parsed
here by opcode + fixed layout manually. `protocol.decode_frame` stays the
device->host port and is never extended to decode host opcodes.
"""

import asyncio
from abc import ABC, abstractmethod
from collections.abc import Callable

from . import protocol

# Captured frames from the 2026-11-23 bleak spike (Task 1 fixtures): the
# connect-time state dump, plus the first status frame it must reproduce.
from .fixtures import SPIKE_DUMP, SPIKE_A9

# Initial virtual-device state == the captured device (SPIKE_A9):
# battery 43, temp 86 F, preset 3 (target 475); preset targets per fixtures.
INITIAL_STATUS = protocol.decode_frame(SPIKE_A9)
PRESET_TARGETS_F = {1: 400, 2: 450, 3: 475, 4: 500, 5: 540}
CLEAN_SECONDS = 37          # JS sim's countdown start
COOL_FLOOR_F = 75           # JS sim's idle cool-down floor


class FrameTransport(ABC):
    """One BLE link to a Switch 2. Subclasses own the platform I/O.

    Callbacks default to no-ops: the owning session wires its own as soon as
    it takes the transport (the brief constructs `SimTransport()` bare).
    """

    def __init__(self, on_frame: Callable[[bytes], None] = lambda _f: None,
                 on_link_lost: Callable[[], None] = lambda: None):
        self.on_frame = on_frame
        self.on_link_lost = on_link_lost
        # DIS firmware string, filled by subclasses at connect (None until
        # then; stays None when the device exposes no DIS read).
        self.firmware: str | None = None

    @abstractmethod
    async def connect(self) -> bool:
        """Establish the link. True on success; False if the device is absent."""

    @abstractmethod
    async def disconnect(self):
        """Tear the link down; never raises."""

    @abstractmethod
    async def write(self, data: bytes) -> None:
        """Push one frame to the device. Raises if the link just died."""

    @abstractmethod
    def is_alive(self) -> bool:
        """True while the link is up."""


class SimTransport(FrameTransport):
    """Virtual Switch 2: captured dump on connect + a 2 Hz simulated clock.

    Echo semantics mirror the real device: settings (B9) and cleaning (C6)
    writes apply immediately and push a fresh A9 (and F1); preset-temp writes
    echo A3; custom-color writes echo AD/AE/AF; renames echo C1/C2.
    `seconds_left` counts down on the 2 Hz tick while cleaning is active.
    """

    TICK_S = 0.5

    def __init__(self, on_frame: Callable[[bytes], None] = lambda _f: None,
                 on_link_lost: Callable[[], None] = lambda: None):
        super().__init__(on_frame, on_link_lost)
        s = INITIAL_STATUS
        self.sim = {
            "preset": s["preset"], "ledMode": s["ledMode"],
            "heating": s["heating"], "autoShutoffMin": s["autoShutoffMin"],
            "unit": s["unit"], "sessionLeft": s["sessionLeftSec"],
            "haptic": s["haptic"], "sessionExtend": s["sessionExtend"],
            "battery": s["battery"], "charging": s["charging"],
            "brightness": s["brightness"], "temp": s["currentTemp"],
            "targetsF": dict(PRESET_TARGETS_F),
            "cleaning": {"active": False, "secondsLeft": 0},
            "cleaningStart": CLEAN_SECONDS,
            "on": False,
        }
        self._tick_task = None
        self.firmware = "sim"          # the DIS string the real link reads

    # -- link surface -------------------------------------------------------

    def is_alive(self) -> bool:
        return self.sim["on"]

    async def connect(self) -> bool:
        if self.sim["on"]:
            return True
        self.sim["on"] = True
        self._emit(SPIKE_A9)                      # status first, per the spike
        for frame in SPIKE_DUMP:                  # then the captured burst
            self._emit(frame)
        self._tick_task = asyncio.get_running_loop().create_task(self._tickloop())
        return True

    async def disconnect(self):
        self.sim["on"] = False
        if self._tick_task is not None:
            self._tick_task.cancel()
            try:
                await self._tick_task
            except asyncio.CancelledError:
                pass
            self._tick_task = None

    def _emit(self, frame: bytes):
        if self.sim["on"]:
            self.on_frame(frame)

    def simulate_power_off(self):
        """Test hook: kill the link as the supervisor's WinRT handler would."""
        self.sim["on"] = False
        self.on_link_lost()

    # -- device clock -------------------------------------------------------

    def _status_frame(self) -> bytes:
        s = self.sim
        f = bytearray(protocol.frame(0xA9, [0] * 17))
        f[2] = 0                                     # flags
        f[3] = s["preset"]
        f[6] = s["ledMode"]
        f[7] = protocol.ON if s["heating"] else protocol.OFF
        f[8] = s["autoShutoffMin"]
        f[9] = s["autoShutoffMin"]                   # remain == configured here
        t = s["temp"]
        f[10], f[11] = t >> 8, t & 0xFF
        f[12] = protocol.UNIT_C if s["unit"] == "C" else protocol.UNIT_F
        f[13] = s["sessionLeft"]
        f[14] = protocol.ON if s["haptic"] else protocol.OFF
        f[15] = s["sessionExtend"]
        f[16] = s["battery"]
        f[17] = protocol.ON if s["charging"] else protocol.OFF
        f[18] = s["brightness"]
        return bytes(f)

    def _cleaning_frame(self, active: bool, seconds_left: int) -> bytes:
        return protocol.frame(0xF1, [protocol.ON if active else protocol.OFF,
                                     seconds_left])

    async def _tickloop(self):
        while self.sim["on"]:
            self._tick()
            await asyncio.sleep(self.TICK_S)

    def _tick(self):
        s = self.sim
        if s["cleaning"]["active"]:
            left = max(0, s["cleaning"]["secondsLeft"] - 1)
            s["cleaning"]["secondsLeft"] = left
            if left == 0:
                s["cleaning"]["active"] = False
                s["heating"] = False
                self._emit(self._cleaning_frame(False, 0))
        if s["heating"]:
            s["temp"] = min(s["targetsF"][s["preset"]], s["temp"] + 11)
            s["sessionLeft"] = max(0, s["sessionLeft"] - 1)
        else:
            s["temp"] = max(COOL_FLOOR_F, s["temp"] - 8)
        self._emit(self._status_frame())
        if s["cleaning"]["active"]:
            self._emit(self._cleaning_frame(True, s["cleaning"]["secondsLeft"]))

    # -- host frames (manual parse: decode_frame never sees host opcodes) ---

    async def write(self, data: bytes) -> None:
        d = bytes(data)
        if not self.sim["on"]:
            raise protocol.ProtocolError("sim link is down")
        if not d or d[0] != d[-1] or len(d) < 4:
            raise protocol.ProtocolError("malformed host frame")
        op = d[0]
        if op == 0xB9 and len(d) == 20:              # settings -> echo status
            self._apply_settings(d)
            self._emit(self._status_frame())
        elif op == 0xC6 and len(d) == 4:            # cleaning -> F1 + status
            cleaning = self.sim["cleaning"]
            cleaning["active"] = d[2] == protocol.ON
            if cleaning["active"]:
                cleaning["secondsLeft"] = CLEAN_SECONDS
                self.sim["heating"] = True          # the device heats to clean
            else:
                cleaning["secondsLeft"] = 0
                self.sim["heating"] = False
            self._emit(self._cleaning_frame(cleaning["active"],
                                            cleaning["secondsLeft"]))
            self._emit(self._status_frame())
        elif op == 0xB3 and len(d) == 8:            # preset temp -> echo A3
            slot = d[2]
            temp_f = (d[3] << 8) | d[4]
            if not 1 <= slot <= 5 or not 250 <= temp_f <= 650:
                raise protocol.ProtocolError("bad preset temp write")
            c = protocol.f_to_c(temp_f)
            self.sim["targetsF"][slot] = temp_f
            self._emit(protocol.frame(0xA3, [slot, temp_f >> 8, temp_f & 0xFF,
                                             c >> 8, c & 0xFF]))
        elif op in (0xBD, 0xBE, 0xBF) and len(d) == 6:   # custom colors -> AD/AE/AF
            slot = op - 0xBC
            self._emit(protocol.frame(0xAC + slot, [d[2], d[3], d[4]]))
        elif op in (0xD1, 0xD2):                    # rename -> echo C1/C2
            self._emit(protocol.frame(0xC1 if op == 0xD1 else 0xC2, d[2:-1]))
        # B1 clock / B2 dump: the connect burst already carries their echoes.

    def _apply_settings(self, d: bytes):
        s = self.sim
        s["preset"] = d[3]
        s["ledMode"] = d[6]
        s["autoShutoffMin"] = d[8]
        s["unit"] = "C" if d[9] == protocol.UNIT_C else "F"
        s["heating"] = d[10] == protocol.ON
        if s["heating"] and not s["sessionLeft"]:
            s["sessionLeft"] = 99
        if not s["heating"]:
            s["sessionLeft"] = 0
        s["haptic"] = d[11] == protocol.ON
        s["sessionExtend"] = d[12]
        s["brightness"] = d[13]
