// Dr.Dabber Switch 2 BLE protocol: pure frame encode/decode, no I/O.
//
// Sources: micahelj/dr-dabber-ha (protocol.py, frames captured 2026-11-07,
// verified on hardware fw V2.0.0) and akxmkassa/switch-studio engine.js
// (independent Web Bluetooth implementation; byte layout matches exactly).

export const UUIDS = {
  control:    '0000fee7-0000-1000-8000-00805f9b34fb',
  write:      '0000fec1-0000-1000-8000-00805f9b34fb',   // host -> device, write-without-response
  notify:     '0000fec2-0000-1000-8000-00805f9b34fb',   // device -> host, ~2 Hz
  deviceInfo: '0000180a-0000-1000-8000-00805f9b34fb',   // standard DIS
  battery:    '0000180f-0000-1000-8000-00805f9b34fb',   // standard BAS
};

export const ON = 0xAA, OFF = 0x00;
export const UNIT_F = 0x0F, UNIT_C = 0x0C;

export const LIMITS = {
  tempF: [250, 650],
  tempC: [121, 343],
  holdS: [10, 90],
  autoShutoffMin: [5, 60],   // 1..60 accepted by newer firmware per switch-studio; 5..60 is the range verified on hw
  brightness: [0, 100],
  sessionExtend: [0, 9],
  presets: [1, 5],
};

export const PRESET_COLORS = { 1: '#a131e6', 2: '#4e95ff', 3: '#00e1ed', 4: '#ff9d2e', 5: '#ffffff' };

// LED mode byte -> name (official app bundle, drdabber.app, 2026-12-12).
// 20-22 map to nothing in the official app; 23 = custom (BD/BE/BF colors).
export const LED_MODES = {
  0: 'Stealth', 1: 'Calm', 2: 'Purple', 3: 'Blue', 4: 'Cyan', 5: 'Green', 6: 'Yellow',
  7: 'Orange', 8: 'Red', 9: 'Pink', 10: 'Cali Sunset', 11: 'Purple Haze', 12: 'Northern Lights',
  13: 'Vegas Nights', 14: 'Blue Dream', 15: 'Strawberry Cough', 16: 'Florida Groves',
  17: 'Lime Light', 18: 'Candy Cane', 19: 'Deck the Halls', 23: 'Custom color',
  24: 'Blue Cheese', 25: 'Golden Goat', 26: 'Grape Ape', 27: 'Miami Vice', 28: 'Purple Urkle',
  29: 'Candy Corn', 30: 'Redrum', 31: 'Skull & Bones', 32: 'Witches Brew', 33: 'Jack-O-Lantern',
  34: 'Poinsettia', 35: 'Icicles', 36: 'Sleigh Bells', 37: 'Wintergreen',
};
export const LED_MODE_CUSTOM = 23;

export const HEATING_PROFILES = {
  0xA1: 'Steady', 0xB1: 'Ascent', 0xC1: 'Descent', 0xD1: 'Valley', 0xE1: 'Hill',
};

export function fToC(f) { return Math.round((f - 32) * 5 / 9); }
export function cToF(c) { return Math.round(c * 9 / 5 + 32); }

export function hex(d) {
  return Array.from(d, (b) => b.toString(16).padStart(2, '0')).join('');
}

export class ProtocolError extends Error {}

function frame(op, payload) {
  const total = payload.length + 3;                    // [op, len, ...payload, op]
  const out = new Uint8Array(total);
  out[0] = out[total - 1] = op;
  out[1] = total;
  out.set(payload, 2);
  return out;
}

function expect(name, v, lo, hi) {
  if (!Number.isInteger(v) || v < lo || v > hi) throw new ProtocolError(`${name} must be ${lo}..${hi}`);
}

// ---- host -> device --------------------------------------------------------------

export function encodeClockSync(now = new Date()) {
  const y = now.getUTCFullYear();
  // dr-dabber-ha clock_sync: b1 09 y16 month day hour minute b1 (UTC, minute resolution)
  return frame(0xB1, [y >> 8, y & 255, now.getUTCMonth() + 1, now.getUTCDate(),
    now.getUTCHours(), now.getUTCMinutes()]);
}

export const REQUEST_DUMP = frame(0xB2, [0xFF]);       // b2 04 ff b2 - one dump per connection

export function encodeSettings(st, changes = {}) {
  // 0xB9 full-settings frame; unchanged fields are echoed from the last A9 status.
  if (!st) throw new ProtocolError('need device status before writing settings');
  const v = {
    preset: st.preset, ledMode: st.ledMode, autoShutoffMin: st.autoShutoffMin,
    unit: st.unit, heating: !!st.heating, haptic: !!st.haptic,
    sessionExtend: st.sessionExtend, brightness: st.brightness,
    ...changes,
  };
  expect('preset', v.preset, 1, 5);
  if ('ledMode' in changes) {
    // deliberate write: known modes only (the picker offers no others).
    // JS has no int/float split: 18.0 IS 18 (Number.isInteger(18.0) is
    // true); the Python twin normalizes integral floats to match.
    if (!(v.ledMode in LED_MODES)) throw new ProtocolError('ledMode must be a known mode id');
  } else {
    // echo the device's current mode: any byte fits the frame; a mode
    // newer firmware reports but we don't name yet must not block
    // unrelated settings writes. Twin note: Python's isinstance(18.0,
    // int) is false while Number.isInteger(18.0) is true here —
    // unreachable (echoed values are decoder byte outputs, always
    // true ints), documented rather than fixed; JS cannot distinguish.
    expect('ledMode', v.ledMode, 0, 255);
  }
  expect('autoShutoffMin', v.autoShutoffMin, LIMITS.autoShutoffMin[0], LIMITS.autoShutoffMin[1]);
  if (v.unit !== 'F' && v.unit !== 'C') throw new ProtocolError("unit must be 'F' or 'C'");
  expect('sessionExtend', v.sessionExtend, LIMITS.sessionExtend[0], LIMITS.sessionExtend[1]);
  expect('brightness', v.brightness, LIMITS.brightness[0], LIMITS.brightness[1]);
  const f = new Uint8Array(20);
  f[0] = f[19] = 0xB9; f[1] = 20;
  f[3] = v.preset;
  f[6] = v.ledMode;
  f[8] = v.autoShutoffMin;
  f[9] = v.unit === 'C' ? UNIT_C : UNIT_F;
  f[10] = v.heating ? ON : OFF;
  f[11] = v.haptic ? ON : OFF;
  f[12] = v.sessionExtend;
  f[13] = v.brightness;
  return f;
}

export function encodeSetPresetTemp(slot, tempF) {
  // b3 08 slot ff16 cc16 b3 - verified on hardware
  expect('slot', slot, 1, 5);
  expect('temp_f', tempF, LIMITS.tempF[0], LIMITS.tempF[1]);
  const c = fToC(tempF);
  return frame(0xB3, [slot, tempF >> 8, tempF & 255, c >> 8, c & 255]);
}

export function encodeSetHoldTime(slot, seconds) {
  // b7 06 slot s16 b7 - switch-studio frame; ignored by fw V2.0.0 per dr-dabber-ha
  expect('slot', slot, 1, 5);
  expect('seconds', seconds, LIMITS.holdS[0], LIMITS.holdS[1]);
  return frame(0xB7, [slot, seconds >> 8, seconds & 255]);
}

export function encodeSetHeatingProfile(slot, code) {
  expect('slot', slot, 1, 5);
  if (!(code in HEATING_PROFILES) && code !== 0xF1) throw new ProtocolError(`heating profile code 0x${(code || 0).toString(16)} not allowed`);
  return frame(0xB5, [slot, code]);
}

export function encodeCleaning(start) {
  // c6 04 aa c6 / c6 04 00 c6 - verified on hardware
  return frame(0xC6, [start ? ON : OFF]);
}

export function encodeCustomColor(slot, r, g, b) {
  // bd/be/bf 06 r g b bd - echo arrives as ad/ae/af
  expect('slot', slot, 1, 3);
  expect('red', r, 0, 255); expect('green', g, 0, 255); expect('blue', b, 0, 255);
  return frame(0xBD + (slot - 1), [r, g, b]);
}

export function encodeDeviceName(name) {
  // d1 + 17 bytes, d2 + 12 bytes (ASCII 32..126, unknown -> '?', pad 0). Total <= 29 chars.
  if (typeof name !== 'string') throw new ProtocolError('name must be a string');
  const chars = Array.from(name.slice(0, 29), (_, i) => {
    const c = name.charCodeAt(i);
    return c >= 32 && c <= 126 ? c : 0x3F;
  });
  const chunk = (from, len) => {
    const b = chars.slice(from, from + len);
    while (b.length < len) b.push(0);
    return frame(0xD1 + (from === 0 ? 0 : 1), b);
  };
  return [chunk(0, 17), chunk(17, 12)];
}

// ---- device -> host --------------------------------------------------------------

const u16 = (d, i) => (d[i] << 8) | d[i + 1];
const u32 = (d, i) => ((d[i] << 24) >>> 0) + (d[i + 1] << 16) + (d[i + 2] << 8) + d[i + 3];

function text(d, from, to) {
  // glove: TextDecoder + strip control/space-invalid chars
  const s = new TextDecoder('utf-8').decode(d.slice(from, to));
  return Array.from(s).filter((ch) => ch === ' ' || !/\p{C}|\p{Z}/u.test(ch)).join('');
}

function need(d, n, what) {
  if (d.length < n) throw new ProtocolError(`${what} frame needs >= ${n} bytes, got ${d.length}`);
}

function wellFormed(d, op) {
  return d.length >= 4 && d[0] === op && d[d.length - 1] === op && d[1] === d.length;
}

export function decodeFrame(data) {
  const d = data instanceof Uint8Array ? data : Uint8Array.from(data);
  if (!d.length) throw new ProtocolError('empty frame');
  const op = d[0];
  const base = { opcode: op, hex: hex(d), raw: d };

  switch (op) {
    case 0xA9: {  // status, ~2 Hz
      if (!wellFormed(d, 0xA9) || d.length !== 20) return { ...base, type: 'malformed_status' };
      const s = {
        ...base, type: 'status',
        flags: d[2],
        preset: d[3],
        ledMode: d[6],
        heating: d[7] === ON,
        autoShutoffMin: d[8],
        autoShutoffRemainMin: d[9],
        currentTemp: u16(d, 10),          // in the device's unit
        unit: d[12] === UNIT_C ? 'C' : 'F',
        sessionLeftSec: d[13],
        haptic: d[14] === ON,
        sessionExtend: d[15],
        battery: d[16],
        charging: d[17] === ON,           // flickers off ~1 s every ~17 s on the charger
        brightness: d[18],
      };
      if (d[2] & 0x80) {                  // studio-firmware flag byte
        s.studio = {
          fwHold: !!(d[2] & 1), fwReady: !!(d[2] & 2), fwOn: !!(d[2] & 4),
        };
        const raw = u16(d, 4);
        if (raw !== 0xFFFF && raw > 0 && raw <= 4000) s.studio.sensorC10 = raw;
      }
      return s;
    }
    case 0xA3: {                          // preset target temp echo
      need(d, 7, 'preset_temp');
      return { ...base, type: 'preset_temp', preset: d[2], tempF: u16(d, 3), tempC: u16(d, 5) };
    }
    case 0xA5: {                          // heating profile echo
      need(d, 4, 'heating_profile');
      return { ...base, type: 'heating_profile', preset: d[2], profile: d[3],
        profileName: HEATING_PROFILES[d[3]] || (d[3] === 0xF1 ? 'Custom' : '-') };
    }
    case 0xA7: {                          // hold-time echo ()
      need(d, 5, 'hold_time');
      return { ...base, type: 'hold_time', preset: d[2], seconds: u16(d, 3) };
    }
    case 0xAA:
    case 0xAB: {                          // custom heating curve points 1-3 / 4-6
      need(d, 18, 'custom_profile');
      const firstIdx = op === 0xAA ? 1 : 4;
      return { ...base, type: 'custom_profile', preset: d[2],
        points: [0, 1, 2].map((i) => ({
          index: firstIdx + i, tempF: u16(d, 3 + 5 * i), tempC: u16(d, 5 + 5 * i), time: d[7 + 5 * i],
        })) };
    }
    case 0xAC:                            // custom curve marker
      return { ...base, type: 'custom_profile_marker', preset: d[2] };
    case 0xA1: {                          // clock echo
      need(d, 8, 'clock');
      return { ...base, type: 'clock', year: u16(d, 2), month: d[4], day: d[5], hour: d[6], minute: d[7] };
    }
    case 0xA2: {                          // usage analytics, subtype in d[1]
      const sub = d[1];
      const a = { ...base, type: 'analytics', subtype: sub };
      if (sub === 0x14) {
        need(d, 18, 'analytics20');
        Object.assign(a, {
          favoriteTempF: u16(d, 2), favoriteTempC: u16(d, 4),
          totalHeatingCycles: u16(d, 6), mostCyclesInADay: u16(d, 8),
          totalChargeCycles: u16(d, 10), favoriteHeatingProfile: d[12],
          favoriteLightMode: d[13], totalTimeMin: u16(d, 14), totalDeviceResets: u16(d, 16),
        });
      } else if (sub === 17 || sub === 19) {
        need(d, sub === 19 ? 18 : 16, `analytics${sub}`);
        Object.assign(a, {
          favoriteTempF: u16(d, 2), favoriteTempC: u16(d, 4),
          totalHeatingCycles: u16(d, 6), mostCyclesInADay: u16(d, 8),
          totalChargeCycles: u16(d, 10), favoriteHeatingProfile: d[12],
          favoriteLightMode: d[13], totalDeviceResets: u16(d, 14),
          favoriteHoldTime: sub === 19 ? u16(d, 16) : 0,
        });
      } else if (sub === 7) {
        need(d, 6, 'analytics7');
        a.totalTimeMin = u32(d, 2);
      } else if (sub === 11) {
        need(d, 10, 'analytics11');
        Object.assign(a, { totalTimeMin: u32(d, 2), totalOperationTimeMin: u32(d, 6) });
      } else if (sub === 13) {
        need(d, 12, 'analytics13');
        a.vaporProfileCycles = [1, 2, 3, 4, 5].map((i) => u16(d, 2 * i));
      }
      return a;
    }
    case 0xA8:                            // factory reset status (display only)
      return { ...base, type: 'factory_reset_status', status: d[2] };
    case 0xC1:
    case 0xC2: {                          // device name chunks
      return { ...base, type: 'name_chunk', first: op === 0xC1, chunk: d.slice(2, d.length - 1) };
    }
    case 0xC3: {                          // serial
      return { ...base, type: 'serial', serial: text(d, 2, d[2] === 0x47 ? 11 : 10) };
    }
    case 0xC4: {                          // info text
      need(d, 10, 'info');
      return { ...base, type: 'info', text: text(d, 2, 10) };
    }
    case 0xE1: {                          // self-test status
      need(d, 6, 'device_status');
      return { ...base, type: 'device_status', deviceStatus: d[2], batteryStatus: d[3],
        pcbStatus: d[4], eChamberStatus: d[5] };
    }
    case 0xF1: {                          // cleaning assist
      need(d, 4, 'cleaning');
      return { ...base, type: 'cleaning', active: d[2] === ON, secondsLeft: d[3], rawStatus: d[2] };
    }
    default:
      return { ...base, type: 'unknown' };
  }
}
