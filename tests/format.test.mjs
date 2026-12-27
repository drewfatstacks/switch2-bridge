import { test } from 'node:test';
import assert from 'node:assert/strict';
import {
  formatCountdown, tempLabel, sessionCountLabel, logBody,
  CLEAN_SECONDS, heatFrac, warmRgb, warmTint, mixRgb,
  sessionBarPct, tempReached, tempBelow,
} from '../web/format.js';

// ---- formatCountdown(status, cleaning) ------------------------------------
// Spec: Task 5 brief Step 1 case list is the contract.

test('formatCountdown: heating counts m:ss from sessionLeftSec', () => {
  assert.equal(
    formatCountdown({ heating: true, sessionLeftSec: 42 }, { active: false, secondsLeft: 0 }),
    '0:42');
});

test('formatCountdown: heating, sessionLeftSec 0 -> "~15 min" from autoShutoffRemainMin', () => {
  assert.equal(
    formatCountdown({ heating: true, sessionLeftSec: 0, autoShutoffRemainMin: 15 },
      { active: false, secondsLeft: 0 }),
    '~15 min');
});

test('formatCountdown: idle -> "ready" (any idle status)', () => {
  assert.equal(
    formatCountdown({ heating: false, sessionLeftSec: 0, autoShutoffRemainMin: 15 },
      { active: false, secondsLeft: 0 }),
    'ready');
  assert.equal(
    formatCountdown({ heating: false, sessionLeftSec: 42 }, { active: false, secondsLeft: 0 }),
    'ready');
  assert.equal(formatCountdown({}, {}), 'ready');
});

test('formatCountdown: cleaning overrides heating', () => {
  // cleaning.active wins even while heating (the device heats to clean)
  assert.equal(
    formatCountdown({ heating: true, sessionLeftSec: 12 }, { active: true, secondsLeft: 37 }),
    '0:37');
});

test('formatCountdown: m:ss minutes roll over', () => {
  assert.equal(
    formatCountdown({ heating: true, sessionLeftSec: 65 }, { active: false, secondsLeft: 0 }),
    '1:05');
});

// ---- tempLabel(status) ------------------------------------------------------

test('tempLabel: number + degree + unit', () => {
  assert.equal(tempLabel({ currentTemp: 412, unit: 'F' }), '412\u00b0F');
  assert.equal(tempLabel({ currentTemp: 212, unit: 'C' }), '212\u00b0C');
});

test('tempLabel: unknown temp -> placeholder degrees', () => {
  assert.equal(tempLabel({ currentTemp: null, unit: 'F' }), '--\u00b0F');
});

// ---- sessionCountLabel(analytics) -------------------------------------------

test('sessionCountLabel: "session #N" from analytics.totalHeatingCycles', () => {
  assert.equal(sessionCountLabel({ totalHeatingCycles: 1351 }), 'session #1351');
});

test('sessionCountLabel: empty until analytics known', () => {
  assert.equal(sessionCountLabel({}), '');
  assert.equal(sessionCountLabel(null), '');
});

// ---- logBody(line) -----------------------------------------------------------
// I-1: device.py emits {dir, hex, kind}; supervisor.py emits
// {dir: "sys", kind, message} — NO hex. Sys lines must show the message,
// never "undefined".

test('logBody: prototype frames render "<hex> <kind>"', () => {
  assert.equal(logBody({ dir: 'tx', hex: 'a30303e8', kind: 'set_temp' }),
    'a30303e8 set_temp');
});

test('logBody: sys lines render the message, not "undefined"', () => {
  assert.equal(logBody({ dir: 'sys', kind: 'error', message: 'session stop failed: boom' }),
    'session stop failed: boom error');
});

test('logBody: kind only when hex/message absent', () => {
  assert.equal(logBody({ dir: 'sys', kind: 'session' }), 'session');
});

test('logBody: empty line renders empty (no stray space)', () => {
  assert.equal(logBody({}), '');
  assert.equal(logBody(), '');
});

// ---- hero heat feedback (2026-11-25): heatFrac / warmRgb --------------------
// The warmth of the page follows the reported temp byte — no fake state.

test('heatFrac: ambient floor -> top of range, unit-aware', () => {
  assert.equal(heatFrac({ currentTemp: 75, unit: 'F' }), 0);
  assert.equal(heatFrac({ currentTemp: 650, unit: 'F' }), 1);
  assert.equal(heatFrac({ currentTemp: 475, unit: 'F' }), 400 / 575);
  assert.equal(heatFrac({ currentTemp: 24, unit: 'C' }), 0);
  assert.equal(heatFrac({ currentTemp: 343, unit: 'C' }), 1);
  assert.equal(heatFrac({ currentTemp: 200, unit: 'C' }), 176 / 319);
});

test('heatFrac: clamps outside the scale, 0 when unknown', () => {
  assert.equal(heatFrac({ currentTemp: 700, unit: 'F' }), 1);
  assert.equal(heatFrac({ currentTemp: 60, unit: 'F' }), 0);
  assert.equal(heatFrac({ currentTemp: null, unit: 'F' }), 0);
  assert.equal(heatFrac(undefined), 0);
});

test('warmRgb: ember accent at ambient, hot red at max, interp between', () => {
  assert.deepEqual(warmRgb(0), [236, 138, 78]);
  assert.deepEqual(warmRgb(0.55), [255, 122, 44]);
  assert.deepEqual(warmRgb(1), [255, 74, 20]);
  // halfway up the first segment is the midpoint of its stops
  assert.deepEqual(warmRgb(0.275), [246, 130, 61]);
  // out-of-range levels clamp to the end stops
  assert.deepEqual(warmRgb(-1), [236, 138, 78]);
  assert.deepEqual(warmRgb(2), [255, 74, 20]);
});

test('warmTint: digit tint factor capped at 0.5', () => {
  assert.equal(warmTint(0), 0);
  assert.ok(Math.abs(warmTint(0.3) - 0.225) < 1e-9);
  assert.equal(warmTint(0.7), 0.5);
  assert.equal(warmTint(1), 0.5);
});

test('mixRgb: linear channel blend, clamped t', () => {
  assert.deepEqual(mixRgb([0, 0, 0], [100, 200, 50], 0.5), [50, 100, 25]);
  assert.deepEqual(mixRgb([0, 0, 0], [100, 200, 50], 2), [100, 200, 50]);
});

// ---- sessionBarPct(status, cleaning, targetTemp, sessionPeakSec) ------------
// Hero session bar precedence mirrors formatCountdown: cleaning wins, the
// session drains with the device byte, heat-up fills toward the target.

test('sessionBarPct: idle is empty', () => {
  assert.equal(sessionBarPct({ heating: false, sessionLeftSec: 99 }, {}, 475, 99), 0);
  assert.equal(sessionBarPct({}, {}, null, 0), 0);
});

test('sessionBarPct: session drains with sessionLeftSec over the latched peak', () => {
  assert.equal(sessionBarPct(
    { heating: true, sessionLeftSec: 99, currentTemp: 300 }, {}, 475, 99), 100);
  assert.equal(sessionBarPct(
    { heating: true, sessionLeftSec: 50, currentTemp: 300 }, {}, 475, 100), 50);
  // works with temp unknown: the byte is the source
  assert.equal(sessionBarPct(
    { heating: true, sessionLeftSec: 50 }, {}, null, 100), 50);
});

test('sessionBarPct: peak is grow-only — sessions that extend jump back up', () => {
  // secondsLeftSec above the latched peak regrows the denominator
  assert.equal(sessionBarPct(
    { heating: true, sessionLeftSec: 210, currentTemp: 300 }, {}, 475, 99), 100);
});

test('sessionBarPct: pre-latch heat-up fills with temp progress toward target', () => {
  assert.equal(sessionBarPct(
    { heating: true, sessionLeftSec: 0, currentTemp: 275, unit: 'F' }, {}, 475, 0), 50);
  // C ramp uses the C ambient floor
  assert.equal(sessionBarPct(
    { heating: true, sessionLeftSec: 0, currentTemp: 135, unit: 'C' }, {}, 246, 0), 50);
  // overshoot clamps at full; target unknown stays full rather than lying
  assert.equal(sessionBarPct(
    { heating: true, sessionLeftSec: 0, currentTemp: 480, unit: 'F' }, {}, 475, 0), 100);
  assert.equal(sessionBarPct(
    { heating: true, sessionLeftSec: 0, currentTemp: 275, unit: 'F' }, {}, null, 0), 100);
});

test('sessionBarPct: cleaning beats heating, drains from CLEAN_SECONDS', () => {
  assert.equal(CLEAN_SECONDS, 37);
  assert.equal(sessionBarPct(
    { heating: true, sessionLeftSec: 99, currentTemp: 300 },
    { active: true, secondsLeft: 37 }, 475, 99), 100);
  assert.equal(sessionBarPct(
    { heating: true, sessionLeftSec: 99, currentTemp: 300 },
    { active: true, secondsLeft: 18 }, 475, 99), 48.6);
});

// ---- tempReached / tempBelow ------------------------------------------------
// At-temp pulse triggers: whole-degree A9 noise needs slack; "below" must
// be clearly below so overshoot wiggle cannot refire the pulse.

test('tempReached: at/above target within tolerance, unit-aware', () => {
  assert.equal(tempReached({ currentTemp: 471, unit: 'F' }, 475), true);
  assert.equal(tempReached({ currentTemp: 470, unit: 'F' }, 475), false);
  assert.equal(tempReached({ currentTemp: 244, unit: 'C' }, 246), true);
  assert.equal(tempReached({ currentTemp: 243, unit: 'C' }, 246), false);
});

test('tempReached: unknown temp or target is never reached', () => {
  assert.equal(tempReached({ currentTemp: null, unit: 'F' }, 475), false);
  assert.equal(tempReached({ currentTemp: 300, unit: 'F' }, null), false);
  assert.equal(tempReached({}, null), false);
});

test('tempBelow: clearly below re-arms the pulse; the zone between does not', () => {
  assert.equal(tempBelow({ currentTemp: 465, unit: 'F' }, 475), false);
  assert.equal(tempBelow({ currentTemp: 464, unit: 'F' }, 475), true);
  assert.equal(tempBelow({ currentTemp: 240, unit: 'C' }, 246), true);
  assert.equal(tempBelow({ currentTemp: 241, unit: 'C' }, 246), false);
  assert.equal(tempBelow({ currentTemp: null, unit: 'F' }, 475), false);
});
