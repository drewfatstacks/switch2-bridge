// Pure formatting helpers for the Ember UI (node-testable, no DOM).

const DEG = '\u00b0';

/** "0:42" | "1:05" from a seconds count. */
function mmss(sec) {
  const s = Math.max(0, Math.round(sec || 0));
  const m = Math.floor(s / 60);
  return `${m}:${String(s % 60).padStart(2, '0')}`;
}

/**
 * The hero countdown slot (Task 5 brief, exact strings):
 * - cleaning.active overrides everything (the device heats to clean) -> m:ss
 * - heating            -> m:ss from status.sessionLeftSec
 * - heating, sessionLeftSec 0 (a fresh A9 before it latches the session
 *   seconds) -> "~N min" from status.autoShutoffRemainMin
 * - idle / unknown     -> "ready"
 */
export function formatCountdown(status, cleaning) {
  const st = status || {};
  const cl = cleaning || {};
  if (cl.active) return mmss(cl.secondsLeft);
  if (st.heating) {
    if (st.sessionLeftSec > 0) return mmss(st.sessionLeftSec);
    return `~${Math.max(0, st.autoShutoffRemainMin || 0)} min`;
  }
  return 'ready';
}

/**
 * "412°" + unit -> "412°F" / "212°C"; "--°F" while the temp is unknown.
 * (currentTemp is in the device's OWN unit — A9's review-focus seam.)
 */
export function tempLabel(status) {
  const st = status || {};
  const n = st.currentTemp == null ? '--' : Math.round(st.currentTemp);
  return `${n}${DEG}${st.unit === 'C' ? 'C' : 'F'}`;
}

/**
 * "session #1351" — the lifetime heating-cycle count, shown only when
 * analytics are known (empty string otherwise).
 */
export function sessionCountLabel(analytics) {
  const n = analytics && analytics.totalHeatingCycles;
  return n == null ? '' : `session #${n}`;
}

/** "1 h 5 m" / "5 m" for usage minute counts. */
export function minutesLabel(min) {
  const m = Math.floor(min || 0);
  const h = Math.floor(m / 60);
  return h ? `${h} h ${m % 60} m` : `${m} m`;
}

// ---------------------------------------------------------------------------
// Hero heat feedback (2026-11-25): pure math over device-reported A9/F1 fields
// only — no derived time, no fake state (spec anti-goal).
// ---------------------------------------------------------------------------

/** Cleaning assist burns for ~37 s (same constant the Cleaning card bar uses). */
export const CLEAN_SECONDS = 37;

/** Warmth scale endpoints per unit: ambient floor -> top-preset ceiling. */
const HEAT_SCALE_F = [75, 650];
const HEAT_SCALE_C = [24, 343];

function clamp01(v) {
  return Number.isFinite(v) ? Math.max(0, Math.min(1, v)) : 0;
}

/**
 * 0..1 warmth of the *reported* temp, unit-aware (F and C pages ramp the
 * same). Ambient room temp -> 0, top of the preset range -> 1. Unknown
 * temp -> 0 (neutral page). Works idle too: the hero cools as the device
 * cools, because it follows the real currentTemp byte.
 */
export function heatFrac(status) {
  const st = status || {};
  if (st.currentTemp == null) return 0;
  const [lo, hi] = st.unit === 'C' ? HEAT_SCALE_C : HEAT_SCALE_F;
  return clamp01((st.currentTemp - lo) / (hi - lo));
}

const WARM_STOPS = [
  [236, 138, 78],   // 0.00 - the ember accent (#e68a4e)
  [255, 122, 44],   // 0.55 - heating ember
  [255, 74, 20],    // 1.00 - near-max heat
];

/** Linear [r,g,b] between two stops. */
export function mixRgb(a, b, t) {
  return a.map((v, i) => Math.round(v + (b[i] - v) * clamp01(t)));
}

/**
 * The heat color for a warmth level (heatFrac output): ember accent at
 * ambient, hotter red as the temp climbs. One shared ramp feeds the hero
 * wash, the glow, the session-bar fill and the digits' tint.
 */
export function warmRgb(level) {
  const l = clamp01(level);
  const [a, b, t] = l < 0.55
    ? [WARM_STOPS[0], WARM_STOPS[1], l / 0.55]
    : [WARM_STOPS[1], WARM_STOPS[2], (l - 0.55) / 0.45];
  return mixRgb(a, b, t);
}

/** Text warm-tint mix value for the hero digits (0 = neutral page text). */
export function warmTint(level) {
  return Math.min(0.5, 0.75 * clamp01(level));
}

/**
 * 0..100 fill for the hero session bar. Precedence mirrors formatCountdown:
 * cleaning always wins (the device heats to clean); a heating session
 * drains with the device's own sessionLeftSec; before that byte latches
 * (fresh A9 shows 0) the bar fills with real temp progress toward the
 * target — so it peaks right as the device gets to temperature, then
 * empties as session time runs down. sessionPeakSec is the grow-only max
 * the UI latched this run: the denominator keeps the bar honest through
 * session-extend jumps without ever guessing a duration.
 */
export function sessionBarPct(status, cleaning, targetTemp, sessionPeakSec) {
  const st = status || {};
  const cl = cleaning || {};
  const pct = (f) => (Number.isFinite(f) ? Math.round(clamp01(f) * 1000) / 10 : 0);
  if (cl.active) return pct(cl.secondsLeft / CLEAN_SECONDS);
  if (!st.heating) return 0;
  if (st.sessionLeftSec > 0) {
    const peak = Math.max(sessionPeakSec || 0, st.sessionLeftSec);
    if (peak > 0) return pct(st.sessionLeftSec / peak);
  }
  if (st.currentTemp == null || targetTemp == null || !Number.isFinite(targetTemp)) return 100;
  const [lo] = st.unit === 'C' ? HEAT_SCALE_C : HEAT_SCALE_F;
  return pct((st.currentTemp - lo) / (targetTemp - lo));
}

/** Cross tolerance (A9 reports whole degrees). */
function tempTol(status) {
  return (status && status.unit) === 'C' ? 2 : 4;
}

/** True when the reported temp has reached the target (whole-degree noise). */
export function tempReached(status, targetTemp) {
  const st = status || {};
  if (targetTemp == null || st.currentTemp == null) return false;
  return st.currentTemp >= targetTemp - tempTol(st);
}

/** True when clearly below the target — re-arms the at-temp pulse. */
export function tempBelow(status, targetTemp) {
  const st = status || {};
  if (targetTemp == null || st.currentTemp == null) return false;
  return st.currentTemp < targetTemp - 2.5 * tempTol(st);
}

/**
 * The frame-log line body after the timestamp: `"<hex> <kind>"`.
 * Prototype frames carry hex (A3/A9/...); supervisor "sys" lines carry a
 * human message ("session stop failed: ...") and NO hex — render that in
 * the hex column instead of "undefined".
 */
export function logBody({ hex, message, kind } = {}) {
  const col = hex ?? message ?? '';
  return `${col ? col + ' ' : ''}${kind || ''}`;
}
