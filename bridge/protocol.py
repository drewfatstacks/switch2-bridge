"""Dr.Dabber Switch 2 BLE protocol: pure frame encode/decode, no I/O.

Faithful 1:1 port of web/protocol.js (hardware-validated 2026-11-07 frames).
Sources: micahelj/dr-dabber-ha and akxmkassa/switch-studio; byte layouts match.
"""

import math
import unicodedata
from datetime import datetime, timezone

UUIDS = {
    "control":    "0000fee7-0000-1000-8000-00805f9b34fb",
    "write":      "0000fec1-0000-1000-8000-00805f9b34fb",  # host -> device, write-without-response
    "notify":     "0000fec2-0000-1000-8000-00805f9b34fb",  # device -> host, ~2 Hz
    "deviceInfo": "0000180a-0000-1000-8000-00805f9b34fb",  # standard DIS
    "battery":    "0000180f-0000-1000-8000-00805f9b34fb",  # standard BAS
}

ON = 0xAA
OFF = 0x00
UNIT_F = 0x0F
UNIT_C = 0x0C

LIMITS = {
    "tempF": (250, 650),
    "tempC": (121, 343),
    "holdS": (10, 90),
    "autoShutoffMin": (5, 60),   # 1..60 accepted by newer firmware per switch-studio; 5..60 verified on hw
    "brightness": (0, 100),
    "sessionExtend": (0, 9),
    "presets": (1, 5),
}

LED_MODES = {
    0: "Stealth", 1: "Calm", 2: "Purple", 3: "Blue", 4: "Cyan", 5: "Green", 6: "Yellow",
    7: "Orange", 8: "Red", 9: "Pink", 10: "Cali Sunset", 11: "Purple Haze", 12: "Northern Lights",
    13: "Vegas Nights", 14: "Blue Dream", 15: "Strawberry Cough", 16: "Florida Groves",
    17: "Lime Light", 18: "Candy Cane", 19: "Deck the Halls", 23: "Custom color",
    24: "Blue Cheese", 25: "Golden Goat", 26: "Grape Ape", 27: "Miami Vice", 28: "Purple Urkle",
    29: "Candy Corn", 30: "Redrum", 31: "Skull & Bones", 32: "Witches Brew", 33: "Jack-O-Lantern",
    34: "Poinsettia", 35: "Icicles", 36: "Sleigh Bells", 37: "Wintergreen",
}
LED_MODE_CUSTOM = 23

HEATING_PROFILES = {
    0xA1: "Steady", 0xB1: "Ascent", 0xC1: "Descent", 0xD1: "Valley", 0xE1: "Hill",
}

PRESET_COLORS = {1: "#a131e6", 2: "#4e95ff", 3: "#00e1ed", 4: "#ff9d2e", 5: "#ffffff"}


class ProtocolError(Exception):
    pass


def f_to_c(f):
    # math.floor(x + 0.5) = JS Math.round (half toward +inf, not banker's).
    return math.floor((f - 32) * 5 / 9 + 0.5)


def c_to_f(c):
    return math.floor(c * 9 / 5 + 32 + 0.5)


def frame(op, payload):
    """[op, len, *payload, op] with len = len(payload)+3."""
    payload = bytes(payload)
    total = len(payload) + 3
    return bytes([op, total]) + payload + bytes([op])


def _expect(name, v, lo, hi):
    if not isinstance(v, int) or isinstance(v, bool) or v < lo or v > hi:
        raise ProtocolError(f"{name} must be {lo}..{hi}")


# ---- host -> device --------------------------------------------------------

def clock_sync(now=None):
    """b1 09 y16 month day hour minute b1 (UTC, minute resolution)."""
    if now is None:
        now = datetime.now()
    if now.tzinfo is None:
        now = now.astimezone()          # JS `new Date()` local -> UTC getters
    now = now.astimezone(timezone.utc)
    y = now.year
    return frame(0xB1, [y >> 8, y & 0xFF, now.month, now.day, now.hour, now.minute])


REQUEST_DUMP = frame(0xB2, [0xFF])       # b2 04 ff b2 - one dump per connection


def encode_settings(status, changes=None):
    """0xB9 full-settings frame; unchanged fields echo the last A9 status."""
    if not status:
        raise ProtocolError("need device status before writing settings")
    changes = changes or {}
    # .get(): a missing field must fail range validation (JS: undefined -> ProtocolError),
    # never raise KeyError.
    v = {
        "preset": status.get("preset"), "ledMode": status.get("ledMode"),
        "autoShutoffMin": status.get("autoShutoffMin"), "unit": status.get("unit"),
        "heating": bool(status.get("heating")), "haptic": bool(status.get("haptic")),
        "sessionExtend": status.get("sessionExtend"), "brightness": status.get("brightness"),
        **changes,
    }
    _expect("preset", v["preset"], 1, 5)
    if "ledMode" in changes:
        # deliberate write: known modes only (the picker offers no others).
        # Integral floats normalize to int: JS cannot tell 18.0 from 18
        # (Number.isInteger(18.0) is true), so accepting them keeps the
        # twins 1:1 — a raw 18.0 used to raise a cryptic TypeError at
        # frame assembly. Non-ints (incl. unhashables) fail the isinstance
        # check before the membership hash can blow up.
        m = v["ledMode"]
        if isinstance(m, float) and m.is_integer():
            m = int(m)
            v["ledMode"] = m
        if isinstance(m, bool) or not isinstance(m, int) or m not in LED_MODES:  # JS `in` never matches true
            raise ProtocolError("ledMode must be a known mode id")
    else:
        # echo the device's current mode: any byte fits the frame; a mode
        # newer firmware reports but we don't name yet must not block
        # unrelated settings writes. Twin note: JS Number.isInteger(18.0)
        # is true while isinstance(18.0, int) is false — unreachable here
        # (echoed values are decoder byte outputs, always true ints), so
        # documented rather than fixed; JS cannot make the distinction.
        _expect("ledMode", v["ledMode"], 0, 255)
    _expect("autoShutoffMin", v["autoShutoffMin"], *LIMITS["autoShutoffMin"])
    if v["unit"] != "F" and v["unit"] != "C":
        raise ProtocolError("unit must be 'F' or 'C'")
    _expect("sessionExtend", v["sessionExtend"], *LIMITS["sessionExtend"])
    _expect("brightness", v["brightness"], *LIMITS["brightness"])
    f = bytearray(20)
    f[0] = f[19] = 0xB9
    f[1] = 20
    f[3] = v["preset"]
    f[6] = v["ledMode"]
    f[8] = v["autoShutoffMin"]
    f[9] = UNIT_C if v["unit"] == "C" else UNIT_F
    f[10] = ON if v["heating"] else OFF
    f[11] = ON if v["haptic"] else OFF
    f[12] = v["sessionExtend"]
    f[13] = v["brightness"]
    return bytes(f)


def encode_set_preset_temp(slot, temp_f):
    """b3 08 slot ff16 cc16 b3 - verified on hardware."""
    _expect("slot", slot, 1, 5)
    _expect("temp_f", temp_f, *LIMITS["tempF"])
    c = f_to_c(temp_f)
    return frame(0xB3, [slot, temp_f >> 8, temp_f & 0xFF, c >> 8, c & 0xFF])


def encode_set_hold_time(slot, seconds):
    """b7 06 slot s16 b7 - switch-studio frame; ignored by fw V2.0.0 per dr-dabber-ha."""
    _expect("slot", slot, 1, 5)
    _expect("seconds", seconds, *LIMITS["holdS"])
    return frame(0xB7, [slot, seconds >> 8, seconds & 0xFF])


def encode_set_heating_profile(slot, code):
    _expect("slot", slot, 1, 5)
    if code not in HEATING_PROFILES and code != 0xF1:
        raise ProtocolError(f"heating profile code 0x{code or 0:x} not allowed")
    return frame(0xB5, [slot, code])


def encode_cleaning(start):
    """c6 04 aa c6 / c6 04 00 c6 - verified on hardware."""
    return frame(0xC6, [ON if start else OFF])


def encode_custom_color(slot, r, g, b):
    """bd/be/bf 06 r g b bd - echo arrives as ad/ae/af."""
    _expect("slot", slot, 1, 3)
    _expect("red", r, 0, 255)
    _expect("green", g, 0, 255)
    _expect("blue", b, 0, 255)
    return frame(0xBD + (slot - 1), [r, g, b])


def encode_device_name(name):
    """d1 + 17 bytes, d2 + 12 bytes (ASCII 32..126, unknown -> '?', pad 0). <=29 chars."""
    if not isinstance(name, str):
        raise ProtocolError("name must be a string")
    chars = [ord(c) if 32 <= ord(c) <= 126 else 0x3F for c in name[:29]]

    def chunk(from_, length):
        b = chars[from_:from_ + length]
        b = b + [0] * (length - len(b))
        return frame(0xD1 + (0 if from_ == 0 else 1), b)

    return chunk(0, 17), chunk(17, 12)


# ---- device -> host --------------------------------------------------------

def _u16(d, i):
    return (d[i] << 8) | d[i + 1]


def _u32(d, i):
    return ((d[i] << 24) | (d[i + 1] << 16) | (d[i + 2] << 8) | d[i + 3]) & 0xFFFFFFFF


def _text(d, start, end):
    """Decode UTF-8, keep ' ' plus non-control / non-space-separator chars."""
    s = d[start:end].decode("utf-8", errors="replace")
    return "".join(ch for ch in s
                   if ch == " " or (unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Co", "Cn", "Zs", "Zl", "Zp")))


def _need(d, n, what):
    if len(d) < n:
        raise ProtocolError(f"{what} frame needs >= {n} bytes, got {len(d)}")


def _well_formed(d, op):
    return len(d) >= 4 and d[0] == op and d[-1] == op and d[1] == len(d)


def decode_frame(data):
    d = bytes(data)
    if not len(d):
        raise ProtocolError("empty frame")
    op = d[0]
    base = {"opcode": op, "hex": d.hex(), "raw": d}

    if op == 0xA9:  # status, ~2 Hz
        if not _well_formed(d, 0xA9) or len(d) != 20:
            return {**base, "type": "malformed_status"}
        s = {
            **base, "type": "status",
            "flags": d[2],
            "preset": d[3],
            "ledMode": d[6],
            "heating": d[7] == ON,
            "autoShutoffMin": d[8],
            "autoShutoffRemainMin": d[9],
            "currentTemp": _u16(d, 10),          # in the device's unit
            "unit": "C" if d[12] == UNIT_C else "F",
            "sessionLeftSec": d[13],
            "haptic": d[14] == ON,
            "sessionExtend": d[15],
            "battery": d[16],
            "charging": d[17] == ON,             # flickers off ~1 s every ~17 s on the charger
            "brightness": d[18],
        }
        if d[2] & 0x80:                          # studio-firmware flag byte
            s["studio"] = {
                "fwHold": bool(d[2] & 1), "fwReady": bool(d[2] & 2), "fwOn": bool(d[2] & 4),
            }
            raw = _u16(d, 4)
            if raw != 0xFFFF and 0 < raw <= 4000:
                s["studio"]["sensorC10"] = raw
        return s
    if op == 0xA3:                               # preset target temp echo
        _need(d, 7, "preset_temp")
        return {**base, "type": "preset_temp", "preset": d[2], "tempF": _u16(d, 3), "tempC": _u16(d, 5)}
    if op == 0xA5:                               # heating profile echo
        _need(d, 4, "heating_profile")
        return {**base, "type": "heating_profile", "preset": d[2], "profile": d[3],
                "profileName": HEATING_PROFILES.get(d[3], "Custom" if d[3] == 0xF1 else "-")}
    if op == 0xA7:                               # hold-time echo
        _need(d, 5, "hold_time")
        return {**base, "type": "hold_time", "preset": d[2], "seconds": _u16(d, 3)}
    if op in (0xAA, 0xAB):                       # custom heating curve points 1-3 / 4-6
        _need(d, 18, "custom_profile")
        first_idx = 1 if op == 0xAA else 4
        return {**base, "type": "custom_profile", "preset": d[2],
                "points": [{"index": first_idx + i, "tempF": _u16(d, 3 + 5 * i),
                            "tempC": _u16(d, 5 + 5 * i), "time": d[7 + 5 * i]} for i in range(3)]}
    if op == 0xAC:                               # custom curve marker
        return {**base, "type": "custom_profile_marker", "preset": d[2]}
    if op == 0xA1:                               # clock echo
        _need(d, 8, "clock")
        return {**base, "type": "clock", "year": _u16(d, 2), "month": d[4],
                "day": d[5], "hour": d[6], "minute": d[7]}
    if op == 0xA2:                               # usage analytics, subtype in d[1]
        sub = d[1]
        a = {**base, "type": "analytics", "subtype": sub}
        if sub == 0x14:
            _need(d, 18, "analytics20")
            a.update({
                "favoriteTempF": _u16(d, 2), "favoriteTempC": _u16(d, 4),
                "totalHeatingCycles": _u16(d, 6), "mostCyclesInADay": _u16(d, 8),
                "totalChargeCycles": _u16(d, 10), "favoriteHeatingProfile": d[12],
                "favoriteLightMode": d[13], "totalTimeMin": _u16(d, 14), "totalDeviceResets": _u16(d, 16),
            })
        elif sub in (17, 19):
            _need(d, 18 if sub == 19 else 16, f"analytics{sub}")
            a.update({
                "favoriteTempF": _u16(d, 2), "favoriteTempC": _u16(d, 4),
                "totalHeatingCycles": _u16(d, 6), "mostCyclesInADay": _u16(d, 8),
                "totalChargeCycles": _u16(d, 10), "favoriteHeatingProfile": d[12],
                "favoriteLightMode": d[13], "totalDeviceResets": _u16(d, 14),
                "favoriteHoldTime": _u16(d, 16) if sub == 19 else 0,
            })
        elif sub == 7:
            _need(d, 6, "analytics7")
            a["totalTimeMin"] = _u32(d, 2)
        elif sub == 11:
            _need(d, 10, "analytics11")
            a.update({"totalTimeMin": _u32(d, 2), "totalOperationTimeMin": _u32(d, 6)})
        elif sub == 13:
            _need(d, 12, "analytics13")
            a["vaporProfileCycles"] = [_u16(d, 2 * i) for i in range(1, 6)]
        return a
    if op in (0xAD, 0xAE, 0xAF):                  # custom LED color echoes
        _need(d, 6, "custom_color")              # (BD/BE/BF writes' replies)
        return {**base, "type": "custom_color",
                "preset": op - 0xAC,             # AD=1, AE=2, AF=3
                "r": d[2], "g": d[3], "b": d[4]}
    if op == 0xA8:                               # factory reset status (display only)
        return {**base, "type": "factory_reset_status", "status": d[2]}
    if op in (0xC1, 0xC2):                       # device name chunks
        return {**base, "type": "name_chunk", "first": op == 0xC1, "chunk": d[2:-1]}
    if op == 0xC3:                               # serial
        return {**base, "type": "serial", "serial": _text(d, 2, 11 if d[2] == 0x47 else 10)}
    if op == 0xC4:                               # info text
        _need(d, 10, "info")
        return {**base, "type": "info", "text": _text(d, 2, 10)}
    if op == 0xE1:                               # self-test status
        _need(d, 6, "device_status")
        return {**base, "type": "device_status", "deviceStatus": d[2], "batteryStatus": d[3],
                "pcbStatus": d[4], "eChamberStatus": d[5]}
    if op == 0xF1:                               # cleaning assist
        _need(d, 4, "cleaning")
        return {**base, "type": "cleaning", "active": d[2] == ON,
                "secondsLeft": d[3], "rawStatus": d[2]}
    return {**base, "type": "unknown"}
