import { test } from 'node:test';
import assert from 'node:assert/strict';
import * as p from '../web/protocol.js';

const h = (s) => Uint8Array.from(s.match(/../g) || [], (x) => parseInt(x, 16));

// frames captured from a real Switch 2 (from dr-dabber-ha tests, 2026-11-07)
const IDLE = h('a914000100011c000f0000560f00aa0064aa3ca9');
const HEAT = h('a914000500011c aa0f0000690f3caa0064aa3ca9'.replace(/ /g, ''));

test('status parse: idle frame captured on hardware', () => {
  const s = p.decodeFrame(IDLE);
  assert.equal(s.type, 'status');
  assert.equal(s.preset, 1);
  assert.equal(s.heating, false);
  assert.equal(s.currentTemp, 86);
  assert.equal(s.unit, 'F');
  assert.equal(s.battery, 100);
  assert.equal(s.charging, true);
  assert.equal(s.brightness, 60);
  assert.equal(s.haptic, true);
  assert.equal(s.autoShutoffMin, 15);
  assert.equal(s.ledMode, 28);
  assert.equal(p.LED_MODES[s.ledMode], 'Purple Urkle');
  // Official app bundle (drdabber.app, read 2026-12-12): 2024 holiday
  // modes returned + the Christmas 2026 set. Must stay 1:1 with protocol.py.
  assert.equal(p.LED_MODES[18], 'Candy Cane');
  assert.equal(p.LED_MODES[19], 'Deck the Halls');
  assert.equal(p.LED_MODES[34], 'Poinsettia');
  assert.equal(p.LED_MODES[35], 'Icicles');
  assert.equal(p.LED_MODES[36], 'Sleigh Bells');
  assert.equal(p.LED_MODES[37], 'Wintergreen');
});

test('status parse: heating frame captured on hardware', () => {
  const s = p.decodeFrame(HEAT);
  assert.equal(s.heating, true);
  assert.equal(s.preset, 5);
  assert.equal(s.currentTemp, 105);
  assert.equal(s.sessionLeftSec, 60);
  assert.equal(s.battery, 100);
});

test('malformed frames degrade instead of throwing', () => {
  assert.equal(p.decodeFrame(IDLE.slice(0, -1)).type, 'malformed_status');
  assert.throws(() => p.decodeFrame(new Uint8Array(0)), p.ProtocolError);
});

test('settings frame matches a frame sent+confirmed on hardware', () => {
  const st = p.decodeFrame(IDLE);
  assert.equal(p.hex(p.encodeSettings(st, { preset: 2 })),
    'b914000200001c000f0f00aa003c0000000000b9');
  assert.equal(p.encodeSettings(st, { heating: true })[10], 0xAA);
  assert.equal(p.encodeSettings(st, { unit: 'C' })[9], 0x0C);
  assert.equal(p.encodeSettings(st, { brightness: 40 })[13], 0x28);
  assert.equal(p.encodeSettings(st, { ledMode: 0 })[6], 0);
  assert.equal(p.encodeSettings(st, { ledMode: 34 })[6], 34);
});

test('settings echo: single change leaves other bytes identical', () => {
  const st = p.decodeFrame(IDLE);
  const f = p.encodeSettings(st, { heating: true });
  const base = p.encodeSettings(st, {});
  let diffs = 0;
  for (let i = 0; i < 20; i++) if (f[i] !== base[i]) diffs++;
  assert.equal(diffs, 1);
  assert.equal(f[10], 0xAA);
});

test('settings validation rejects out-of-range values', () => {
  const st = p.decodeFrame(IDLE);
  for (const bad of [{ preset: 6 }, { brightness: 101 }, { autoShutoffMin: 2 }, { autoShutoffMin: 61 },
    { ledMode: 22 }, { ledMode: 38 }, { ledMode: -1 }, { unit: 'K' }, { sessionExtend: 10 }]) {
    assert.throws(() => p.encodeSettings(st, bad), p.ProtocolError, JSON.stringify(bad));
  }
});

test('settings echo: unknown current LED mode does not block writes', () => {
  // Newer firmware may report a mode we do not name yet: the echo must
  // pass through (any byte), deliberate writes stay known-modes-only.
  const st38 = { ...p.decodeFrame(IDLE), ledMode: 38 };
  assert.equal(p.encodeSettings(st38, { brightness: 40 })[6], 38);
  assert.equal(p.encodeSettings(st38, {})[6], 38);
  const st999 = { ...p.decodeFrame(IDLE), ledMode: 999 };
  assert.throws(() => p.encodeSettings(st999, {}), p.ProtocolError);
  assert.throws(() => p.encodeSettings(p.decodeFrame(IDLE), { ledMode: 38 }), p.ProtocolError);
});

test('settings: integral-float mode ids behave as their int (twin parity)', () => {
  // JS has no int/float split: 18.0 IS 18 here. This pins the parity the
  // Python twin was fixed to match (it used to TypeError at f[6] = 18.0).
  const st = p.decodeFrame(IDLE);
  assert.equal(p.encodeSettings(st, { ledMode: 18.0 })[6], 18);
  assert.throws(() => p.encodeSettings(st, { ledMode: 22.5 }), p.ProtocolError);
});

test('preset temp frames: hardware frame, validation, boundaries', () => {
  assert.equal(p.hex(p.encodeSetPresetTemp(3, 475)), 'b3080301db00f6b3');
  for (const bad of [[0, 475], [6, 475], [3, 249], [3, 651], [3, 250.5]]) {
    assert.throws(() => p.encodeSetPresetTemp(...bad), p.ProtocolError, JSON.stringify(bad));
  }
  assert.equal(p.hex(p.encodeSetPresetTemp(1, 650)), 'b30801028a0157b3');
  assert.equal(p.hex(p.encodeSetPresetTemp(1, 250)), 'b3080100fa0079b3');
});

test('cleaning frame matches hardware frame', () => {
  assert.equal(p.hex(p.encodeCleaning(true)), 'c604aac6');
  assert.equal(p.hex(p.encodeCleaning(false)), 'c60400c6');
});

test('dump, clock, hold, profile, color, rename encoders', () => {
  assert.equal(p.hex(p.REQUEST_DUMP), 'b204ffb2');
  const clock = p.encodeClockSync(new Date(Date.UTC(2026, 10, 7, 13, 45, 0))); // Nov 7 2026 13:45Z
  assert.equal(clock.length, 9);
  assert.equal(clock[0], 0xB1);
  assert.equal((clock[2] << 8) | clock[3], 2026);
  assert.equal(clock[4], 11);
  assert.equal(clock[5], 7);
  assert.equal(clock[6], 13);
  assert.equal(clock[7], 45);

  // b7 06 slot s16 b7 layout mirrors the a7 echo captured on hardware
  assert.equal(p.hex(p.encodeSetHoldTime(3, 50)), 'b706030032b7');
  assert.throws(() => p.encodeSetHoldTime(3, 9), p.ProtocolError);
  assert.throws(() => p.encodeSetHoldTime(3, 91), p.ProtocolError);

  assert.equal(p.hex(p.encodeSetHeatingProfile(2, 0xB1)), 'b50502b1b5');
  assert.throws(() => p.encodeSetHeatingProfile(2, 0x42), p.ProtocolError);
  assert.throws(() => p.encodeSetHeatingProfile(9, 0xA1), p.ProtocolError);

  assert.equal(p.hex(p.encodeCustomColor(1, 255, 0, 128)), 'bd06ff0080bd');
  assert.equal(p.hex(p.encodeCustomColor(2, 0, 255, 0)), 'be0600ff00be');
  assert.equal(p.hex(p.encodeCustomColor(3, 0, 0, 255)), 'bf060000ffbf'.slice(0, 10) + 'bf');

  const [c1, c2] = p.encodeDeviceName('Switch 2');
  assert.equal(c1.length, 20);
  assert.equal(c2.length, 15);
  assert.equal(c1[0], 0xD1);
  assert.equal(c2[0], 0xD2);
  assert.equal(new TextDecoder().decode(c1.slice(2, 10)), 'Switch 2');
});

test('notification decoders against captured frames', () => {
  const cleaning = p.decodeFrame(h('f105aa1df1'));
  assert.deepEqual([cleaning.active, cleaning.secondsLeft], [true, 29]);

  const aa = p.decodeFrame(h('aa130301db00f600020d0111320000000000aa'));
  assert.equal(aa.type, 'custom_profile');
  assert.equal(aa.preset, 3);
  assert.equal(aa.points[0].tempF, 475);
  assert.equal(aa.points[0].tempC, 246);

  // a7 echo captured on hardware: slot 3, 50 s
  const hold = p.decodeFrame(h('a706030032a7'));
  assert.deepEqual([hold.preset, hold.seconds], [3, 50]);

  // a3 preset-temp echo layout per switch-studio: a3 07 slot ff16 cc16 a3
  const a3 = p.decodeFrame(h('a3070301db00f6a3'));
  assert.deepEqual([a3.preset, a3.tempF, a3.tempC], [3, 475, 246]);

  const an = p.decodeFrame(h('a21401db00f6000300020064b11c00320002'));
  assert.equal(an.type, 'analytics');
  assert.equal(an.subtype, 0x14);
  assert.equal(an.favoriteTempF, 475);
  assert.equal(an.favoriteTempC, 246);
  assert.equal(an.totalHeatingCycles, 3);
  assert.equal(an.mostCyclesInADay, 2);
  assert.equal(an.totalChargeCycles, 100);
  assert.equal(an.favoriteHeatingProfile, 0xB1);
  assert.equal(an.favoriteLightMode, 28);
  assert.equal(an.totalTimeMin, 50);
  assert.equal(an.totalDeviceResets, 2);

  const name1 = p.decodeFrame(h('c1034fc1'));
  assert.equal(name1.type, 'name_chunk');
  assert.equal(name1.first, true);

  const info = p.decodeFrame(h('c40a' + Array.from('V2.0.0 B', (c) => c.charCodeAt(0).toString(16).padStart(2, '0')).join('')));
  assert.equal(info.type, 'info');
  assert.equal(info.text, 'V2.0.0 B');
});

test('temp conversions match hardware frames', () => {
  assert.equal(p.fToC(475), 246);   // from b3080301db00f6b3
  assert.equal(p.fToC(650), 343);
  assert.equal(p.fToC(250), 121);
  assert.equal(p.cToF(343), 649);  // 650 F rounds to 343 C, reversing gives 649.4
});

test('unknown opcode is reported, not fatal', () => {
  const u = p.decodeFrame(h('99deadbeef99'));
  assert.equal(u.type, 'unknown');
});
