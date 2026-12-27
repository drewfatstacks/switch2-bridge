// Ember UI: bridge-API client (WS + REST) and renderer for the single
// responsive page — widget below 700px, full app at/above. No framework,
// no build step; ES modules only.

import * as protocol from './protocol.js';
import { initHistory } from './history.js';
import {
  formatCountdown, minutesLabel, logBody,
  CLEAN_SECONDS, heatFrac, warmRgb, warmTint, mixRgb,
  sessionBarPct, tempReached, tempBelow,
} from './format.js';
import { createAtTempSound, UNLOCK_EVENTS } from './sound.js';

const $ = (id) => document.getElementById(id);

const els = {
  connDot: $('connDot'), connText: $('connText'),
  banner: $('banner'), hero: $('hero'),
  tempNow: $('tempNow'), tempUnit: $('tempUnit'),
  statusLine: $('statusLine'), countdown: $('countdown'), sessionCount: $('sessionCount'),
  sessFill: $('sessFill'),
  battWidget: $('battWidget'), battPct: $('battPct'),
  battFill: $('battFill'), battCharge: $('battCharge'),
  btnHeat: $('btnHeat'), btnClean: $('btnClean'),
  presetChips: $('presetChips'), presetEdit: $('presetEdit'),
  presetEditSlot: $('presetEditSlot'),
  tempSlider: $('tempSlider'), tempOut: $('tempOut'),
  holdSlider: $('holdSlider'), holdOut: $('holdOut'), profileSel: $('profileSel'),
  ledSel: $('ledSel'), brightSlider: $('brightSlider'), brightOut: $('brightOut'),
  customColors: $('customColors'), btnColors: $('btnColors'),
  unitF: $('unitF'), unitC: $('unitC'), hapticChk: $('hapticChk'), soundChk: $('soundChk'),
  shutoffSlider: $('shutoffSlider'), shutoffOut: $('shutoffOut'),
  btnExtend: $('btnExtend'), extendOut: $('extendOut'),
  cleanStatus: $('cleanStatus'), cleanBar: $('cleanBar'), cleanFill: $('cleanFill'),
  deviceKv: $('deviceKv'), statsKv: $('statsKv'),
  renameInput: $('renameInput'), btnRename: $('btnRename'),
  log: $('log'), btnClearLog: $('btnClearLog'),
  serviceCard: $('serviceCard'),
  btnPause: $('btnPause'), btnResume: $('btnResume'),
  btnStopDay: $('btnStopDay'), btnRelease: $('btnRelease'),
  resumeLine: $('resumeLine'), lanUrl: $('lanUrl'),
};

// ---------------------------------------------------------------------------
// BridgeClient: WS snapshot stream + REST commands, reconnect backoff
// 1s -> 2s -> 4s -> 8s (cap); 3s status polling while the WS is down.
// ---------------------------------------------------------------------------

const WS_BACKOFF = [1000, 2000, 4000, 8000];
const POLL_FALLBACK_MS = 3000;

class BridgeClient {
  constructor({ onSnapshot, onLog, onStatus } = {}) {
    this.onSnapshot = onSnapshot || (() => {});
    this.onLog = onLog || (() => {});
    this.onStatus = onStatus || (() => {});   // transport up/down notices
    this.snapshot = null;
    this._ws = null;
    this._backoff = null;                       // pending reconnect timer
    this._backoffStep = 0;
    this._pollTimer = null;
    this._pollVersion = 0;
    this._stopping = false;
  }

  start() {
    this._connect();
  }

  stop() {
    this._stopping = true;
    clearTimeout(this._backoff);
    clearInterval(this._pollTimer);
    if (this._ws) {
      try { this._ws.close(); } catch { /* already gone */ }
      this._ws = null;
    }
  }

  _connect() {
    if (this._stopping) return;
    const url = `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws`;
    let ws;
    try {
      ws = new WebSocket(url);
    } catch {
      this._startPolling();
      this._scheduleReconnect();
      return;
    }
    this._ws = ws;
    ws.onopen = () => {
      this._backoffStep = 0;                    // success resets the ladder
      this._stopPolling();
      this.onStatus('live');
    };
    ws.onmessage = (ev) => {
      let msg;
      try { msg = JSON.parse(ev.data); } catch { return; }
      if (msg.type === 'snapshot') {
        this.snapshot = msg;
        this.onSnapshot(msg);
      } else if (msg.type === 'log') {
        this.onLog(msg.lines || []);
      }
    };
    ws.onclose = () => {
      if (this._ws === ws) this._ws = null;
      if (this._stopping) return;
      if (!this._pollTimer) this.onStatus('down');
      this._startPolling();                     // REST fallback while WS is down
      this._scheduleReconnect();
    };
    ws.onerror = () => { /* onclose follows */ };
  }

  _scheduleReconnect() {
    if (this._stopping) return;
    clearTimeout(this._backoff);
    const wait = WS_BACKOFF[Math.min(this._backoffStep, WS_BACKOFF.length - 1)];
    this._backoffStep = Math.min(this._backoffStep + 1, WS_BACKOFF.length - 1);
    this._backoff = setTimeout(() => this._connect(), wait);
  }

  _startPolling() {
    if (this._pollTimer) return;
    const poll = async () => {
      const version = ++this._pollVersion;
      try {
        const r = await fetch('/api/status', { cache: 'no-store', signal: AbortSignal.timeout(2500) });
        if (!r.ok) throw new Error('Status unavailable');
        const snap = await r.json();
        if (version === this._pollVersion && !this._stopping) {
          this.snapshot = { type: 'snapshot', ...snap };
          this.onSnapshot(this.snapshot);
        }
      } catch {
        if (version === this._pollVersion && !this._stopping) this.onStatus('down');
      }
    };
    poll();
    this._pollTimer = setInterval(poll, POLL_FALLBACK_MS);
  }

  _stopPolling() {
    this._pollVersion++;
    clearInterval(this._pollTimer);
    this._pollTimer = null;
  }

  // ---- REST ---------------------------------------------------------------

  async command(op, args = {}) {
    return this._post('/api/command', { op, ...args, sim: this.snapshot?.sim });
  }

  async service(op) {
    const r = await this._post('/api/service', { op });
    // Service ops don't set the WS dirty flag: the link change would
    // otherwise sit unseen until the next device frame (which pause/
    // release intentionally stop). Pull one snapshot right away so the
    // UI reflects the new service state immediately.
    try {
      const resp = await fetch('/api/status', { cache: 'no-store' });
      if (resp.ok) {
        const snap = await resp.json();
        this.snapshot = { type: 'snapshot', ...snap };
        this.onSnapshot(this.snapshot);
      }
    } catch { /* next WS frame covers it */ }
    return r;
  }

  async _post(url, body) {
    let r;
    try {
      r = await fetch(url, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
    } catch (e) {
      // plain voice: the panel never prints transport jargon
      throw new Error('Bridge unreachable — check the device before retrying');
    }
    let data = {};
    try { data = await r.json(); } catch { /* empty body */ }
    if (!r.ok || data.error) {
      // data.error is bridge-authored and already plain; a bare status is
      // the one string we translate ourselves
      throw new Error(data.error
        || `the bridge could not send that (code ${r.status})`);
    }
    return data;
  }
}

// ---------------------------------------------------------------------------
// view mode: matchMedia at 699.9px; CSS does the layout
// ---------------------------------------------------------------------------

const mq = window.matchMedia('(max-width: 699.9px)');

function applyMode() {
  document.body.dataset.mode = mq.matches ? 'widget' : 'full';
  if (client.snapshot) renderStatusLine(client.snapshot);
}

// ---------------------------------------------------------------------------
// rendering
// ---------------------------------------------------------------------------

const LOG_MAX = 250;
const hasStatus = (st) => st && st.currentTemp != null;

function showBanner(msg) {
  els.banner.textContent = msg || '';
  els.banner.hidden = !msg;
}

function guard(fn) {
  return async (...args) => {
    try {
      await fn(...args);
      showBanner('');               // a success retires the last failure
    } catch (err) {
      showBanner(String(err.message || err));
    }
  };
}

function hhmmLocal(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return '';
  return d.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', hour12: true });
}

function renderLink(snap) {
  const link = snap.link;
  const dot = els.connDot;
  const baseTitle = 'Ember \u2014 Not Connected';
  if (link === 'connected') {
    dot.className = 'dot on';
    els.connText.textContent = snap.sim ? 'simulator' : 'connected';
    document.title = snap.sim ? 'Ember \u2014 Simulator' : '\u25cf Ember \u2014 Connected';
  } else if (link === 'offline') {
    dot.className = 'dot off';
    els.connText.textContent = 'bridge offline';
  } else if (link === 'released') {
    dot.className = 'dot wait';
    const till = hhmmLocal(snap.releasedUntil);
    els.connText.textContent = till ? `released \u2014 resumes ${till}` : 'released';
  } else if (link === 'paused') {
    dot.className = 'dot off';
    els.connText.textContent = 'paused';
  } else if (link === 'connecting') {
    dot.className = 'dot wait';
    els.connText.textContent = 'connecting\u2026';
  } else {
    dot.className = 'dot wait';
    els.connText.textContent = 'waiting for device';
  }
  if (link !== 'connected') document.title = baseTitle;
}

function renderStatusLine(snap) {
  const st = snap.status || {};
  if (snap.link !== 'connected') {
    // the topbar owns the link state (dot + "waiting for device" /
    // "connecting…" / "released — resumes HH:MM" / "paused"); printing the
    // same string here duplicated it 225px below. The hero stays quiet.
    els.statusLine.textContent = '';
    return;
  }
  if (!hasStatus(st)) {
    els.statusLine.textContent = '';
    return;
  }
  const cleaning = snap.cleaning || {};
  if (cleaning.active) {
    els.statusLine.textContent = 'cleaning';
    return;
  }
  const unit = st.unit === 'C' ? 'C' : 'F';
  const target = heroTarget(snap, false, unit);
  if (st.heating) {
    // the target, not the current temp: the digits above already own
    // "how hot"; this line answers "heating to WHAT". Once the device
    // reports arrival, it switches to the arrival word — the digits and
    // the target momentarily agree, and saying "heating ->" again would
    // just duplicate the number a third time.
    if (target == null) {
      els.statusLine.textContent = 'heating';
    } else if (tempReached(st, target)) {
      els.statusLine.textContent = `at ${target}\u00b0${unit}`;
    } else {
      els.statusLine.textContent = `heating \u2192 ${target}\u00b0${unit}`;
    }
  } else {
    const ready = Number.isFinite(target)
      ? `ready \u00b7 target ${target}\u00b0${unit}`
      : 'ready';
    if (els.statusLine.textContent !== ready) els.statusLine.textContent = ready;
  }
}

// ---------------------------------------------------------------------------
// hero heat feedback — view state. Every number derives from reported
// frames; the bridge never fakes state (spec anti-goal).
// ---------------------------------------------------------------------------

// --text: the neutral digits color the warm tint mixes out of
const TEXT_RGB = [244, 240, 234];
const AT_TEMP_PULSE_MS = 2600;   // attemp-pulse is 2.4s; settle after

let sessionPeakSec = 0;          // max sessionLeftSec seen this heating run
let prevHeating = false;         // run transitions arm/reset the pulse
let pulseArmed = false;          // may the next target-reach pulse?
let pulseTimer = null;
const atTempSound = createAtTempSound();   // this page's beep and its on/off choice

/**
 * Width setter with first-paint honesty: the first DATA-BEARING
 * assignment lands with the transition suppressed (the text beside it is
 * already final — a gauge must never animate toward its first true value);
 * unknown-value paints before it don't consume the priming, and every
 * later assignment animates the delta as usual.
 */
const primedEls = new WeakSet();
function setWidthPrimed(el, width, live) {
  if (live && !primedEls.has(el)) {
    primedEls.add(el);
    el.style.transition = 'none';
    el.style.width = width;
    requestAnimationFrame(() => requestAnimationFrame(() => {
      el.style.transition = '';
    }));
    return;
  }
  el.style.width = width;
}

/**
 * The heating run's target temp in the device's OWN unit: the active
 * preset's target while heating, the top of the range while cleaning
 * (the device burns at max). null until the preset echo has arrived.
 */
function heroTarget(snap, cleaning, unit) {
  if (cleaning) {
    return unit === 'C' ? protocol.LIMITS.tempC[1] : protocol.LIMITS.tempF[1];
  }
  const st = snap.status || {};
  const pres = (snap.presets || {})[String(st.preset)];
  return pres ? (unit === 'C' ? pres.tempC : pres.tempF) : null;
}

function renderHero(snap) {
  const st = snap.status || {};
  const known = snap.link === 'connected' && hasStatus(st);
  const unit = st.unit === 'C' ? 'C' : 'F';
  const cleaning = !!(snap.cleaning && snap.cleaning.active);
  const heating = !!(known && (st.heating || cleaning));   // device heats to clean

  els.tempNow.textContent = known ? Math.round(st.currentTemp) : '--';
  els.tempUnit.textContent = `\u00b0${unit}`;
  els.countdown.textContent = heating ? formatCountdown(st, snap.cleaning) : '';
  els.btnHeat.classList.toggle('heating', !!(known && st.heating && !cleaning));
  els.hero.classList.toggle('is-heating', heating);   // glow toggle
  els.hero.classList.toggle('is-unknown', !known);    // dim the "--" when dead
  els.btnHeat.disabled = !known || cleaning;
  // never "STOP HEAT (disabled)": during a clean cycle the control is a
  // disabled START sketch — the cycle's stop is the CLEAN button itself
  els.btnHeat.textContent =
    (known && st.heating && !cleaning) ? 'STOP HEAT' : 'START';

  // warmth ramp from the reported temp: hero wash, glow, digit tint all
  // follow heatFrac — the section warms as the device heats, cools with it
  const hero = els.hero.style;
  const level = known ? heatFrac(st) : 0;
  const warm = warmRgb(level);
  hero.setProperty('--heat', level.toFixed(3));
  hero.setProperty('--warm-rgb', warm.join(','));
  hero.setProperty('--glow-c', `rgba(${warm.join(',')},${(0.4 + 0.2 * level).toFixed(3)})`);
  hero.setProperty('--glow-o', (0.55 + 0.45 * level).toFixed(3));
  hero.setProperty('--temp-c', `rgb(${mixRgb(TEXT_RGB, warm, warmTint(level)).join(',')})`);

  // session bar: peak latch is grow-only per run (honest through
  // session-extend bumps, never a guessed duration), reset when idle
  if (known && st.heating && st.sessionLeftSec > sessionPeakSec) {
    sessionPeakSec = st.sessionLeftSec;
  }
  if (!known || !st.heating) sessionPeakSec = 0;
  const target = known ? heroTarget(snap, cleaning, unit) : null;
  const pct = known
    ? sessionBarPct(st, snap.cleaning, target, sessionPeakSec) : 0;
  setWidthPrimed(els.sessFill, `${pct}%`, heating);

  // at-temp pulse: fires when a run reaches its target — armed at every
  // heating start (the device buzzes on any arrival, a warm reheat
  // included) and re-armed when the temp clearly dips below the target.
  if (heating !== prevHeating) {
    prevHeating = heating;
    if (heating) pulseArmed = true;
    else {
      clearTimeout(pulseTimer);
      els.hero.classList.remove('at-temp');
    }
  }
  if (known && heating && target != null) {
    if (tempBelow(st, target)) pulseArmed = true;
    if (pulseArmed && tempReached(st, target)
        && !els.hero.classList.contains('at-temp')) {
      pulseArmed = false;
      clearTimeout(pulseTimer);
      els.hero.classList.add('at-temp');
      atTempSound.play();
      pulseTimer = setTimeout(
        () => els.hero.classList.remove('at-temp'), AT_TEMP_PULSE_MS);
    }
  }

  const batt = known ? st.battery : null;
  els.battWidget.hidden = batt == null;
  els.battPct.textContent = batt == null ? '--' : batt;
  const w = batt == null ? 0 : Math.max(0, Math.min(100, batt));
  setWidthPrimed(els.battFill, `${w}%`, !!known);
  els.battFill.style.background =
    w <= 15 ? 'var(--err)' : w <= 40 ? 'var(--amber)' : 'var(--green)';
  const charging = !!(known && st.charging);
  // attribute (not the .hidden property): SVG elements don't reflect it
  els.battCharge.toggleAttribute('hidden', !charging);
  // meter semantics for assistive tech (role="meter" sits on #battWidget)
  els.battWidget.setAttribute('aria-valuenow', String(w));
}

const busyCtl = new Set();   // dragging/editing controls: don't sync them

function dragging(input) {
  const on = () => busyCtl.add(input);
  const off = () => busyCtl.delete(input);
  input.addEventListener('pointerdown', on);
  input.addEventListener('pointerup', off);
  input.addEventListener('pointercancel', off);
  input.addEventListener('keydown', on);
  input.addEventListener('keyup', off);
  input.addEventListener('blur', () => setTimeout(off, 150));
}

let editSlot = 0;             // preset slot shown in the editor
let presetSig = '';           // chips change only when their inputs change

function presetTempLabel(pres, unit) {
  const value = pres?.[`temp${unit}`];
  return value == null ? '--' : `${value}\u00b0${unit}`;
}

function renderPresets(snap) {
  const st = snap.status || {};
  const presets = snap.presets || {};
  const unit = st.unit === 'C' ? 'C' : 'F';
  const chips = els.presetChips;
  const known = snap.link === 'connected' && hasStatus(st);
  // rebuild only when what the chips show actually changes — the status
  // stream runs at up to 4 Hz and unchanged data must not churn the DOM
  const sig = JSON.stringify([known, st.preset, unit, presets]);
  if (sig !== presetSig) {
    presetSig = sig;
    for (const slot of [1, 2, 3, 4, 5]) {
      let chip = chips.children[slot - 1];
      if (!chip) {
        chip = document.createElement('button');
        chip.className = 'chip';
        chip.style.setProperty('--chip-color', protocol.PRESET_COLORS[slot]);
        chip.innerHTML = '<span class="n"></span><span class="led"></span><div class="t"></div>';
        chip.querySelector('.n').textContent = slot;
        chip.addEventListener('click', guard(() => client.command('set_setting', { changes: { preset: slot } })));
        chips.append(chip);
      }
      const label = presetTempLabel(presets[slot], unit);
      chip.disabled = !known;
      chip.classList.toggle('active', st.preset === slot);
      chip.setAttribute('aria-pressed', st.preset === slot);
      chip.setAttribute('aria-label', `Preset ${slot}, ${label}`);
      chip.querySelector('.t').textContent = label;
    }
  }

  const editing = [els.tempSlider, els.holdSlider].some(control => busyCtl.has(control));
  if (!editing || !known) editSlot = known ? st.preset : 0;
  els.presetEdit.hidden = !known || !presets[editSlot];
  if (els.presetEdit.hidden) return;
  els.presetEditSlot.textContent = `preset ${editSlot}`;

  const pres = presets[String(editSlot)];
  if (pres?.[`temp${unit}`] != null && !busyCtl.has(els.tempSlider)) {
    const v = unit === 'F' ? pres.tempF : pres.tempC;
    els.tempSlider.min = unit === 'F' ? 250 : 121;
    els.tempSlider.max = unit === 'F' ? 650 : 343;
    els.tempSlider.step = unit === 'F' ? 5 : 3;
    els.tempSlider.value = v;
    els.tempOut.value = `${Math.round(v)}\u00b0${unit}`;
  }
  if (pres?.holdS != null && !busyCtl.has(els.holdSlider)) {
    els.holdSlider.value = pres.holdS;
    els.holdOut.value = `${pres.holdS}s`;
  }
  if (pres?.profile != null && els.profileSel.dataset.loaded === '1') {
    els.profileSel.value = String(pres.profile);
    if (els.profileSel.selectedIndex < 0 && els.profileFallback) {
      // firmware profile our table doesn't name: label it, never blank
      els.profileFallback.value = String(pres.profile);
      els.profileFallback.textContent = `Profile ${pres.profile}`;
      els.profileFallback.hidden = false;
      els.profileSel.value = String(pres.profile);
    }
  }
}

const pendingColors = new Set();

function renderLights(snap) {
  const st = snap.status || {};
  if (snap.link !== 'connected' || !hasStatus(st)) return;
  if (!busyCtl.has(els.brightSlider)) {
    els.brightSlider.value = st.brightness;
    els.brightOut.value = st.brightness;
  }
  els.ledSel.value = String(st.ledMode);
  if (els.ledFallback && els.ledSel.value !== String(st.ledMode)) {
    // firmware mode our table doesn't name: label it instead of a blank row
    els.ledFallback.value = String(st.ledMode);
    els.ledFallback.textContent = `Mode ${st.ledMode}`;
    els.ledFallback.hidden = false;
    els.ledSel.value = String(st.ledMode);
  } else if (els.ledFallback && !els.ledFallback.hidden) {
    els.ledFallback.hidden = true;
  }
  // custom-color editor: only when the bridge reports per-slot colors
  const known = !!snap.customColors;
  els.customColors.hidden = !known;
  if (known) {
    for (const slot of [1, 2, 3]) {
      const c = snap.customColors[String(slot)];
      const el = $(`col${slot}`);
      if (c && el && !pendingColors.has(el)) {
        el.value = `#${[c.r, c.g, c.b].map((x) => x.toString(16).padStart(2, '0')).join('')}`;
      }
    }
  }
}

function renderSettings(snap) {
  const st = snap.status || {};
  if (snap.link !== 'connected' || !hasStatus(st)) return;
  els.unitF.classList.toggle('active', st.unit !== 'C');
  els.unitC.classList.toggle('active', st.unit === 'C');
  els.unitF.setAttribute('aria-pressed', st.unit !== 'C');
  els.unitC.setAttribute('aria-pressed', st.unit === 'C');
  els.hapticChk.checked = !!st.haptic;
  if (!busyCtl.has(els.shutoffSlider)) {
    els.shutoffSlider.value = st.autoShutoffMin;
    els.shutoffOut.value = `${st.autoShutoffMin} min`;
  }
  els.extendOut.value = st.sessionExtend ?? 0;
}

function renderCleaning(snap) {
  const c = snap.cleaning || {};
  const st = snap.status || {};
  const known = snap.link === 'connected' && hasStatus(st);
  // interlock: starting a clean (a ~37 s max-temp burn) is refused while a
  // heating session runs — it would end the session. While a clean cycle is
  // already on, the same button is its STOP control and stays live.
  els.btnClean.disabled = !known || (!!st.heating && !c.active);
  els.btnClean.textContent = c.active ? 'STOP CLEAN' : 'CLEAN';
  els.cleanStatus.textContent = c.active ? `running, ${c.secondsLeft}s left` : 'idle';
  els.cleanBar.hidden = !c.active;
  if (c.active) {
    els.cleanFill.style.width = `${Math.max(0, Math.min(100, (c.secondsLeft / CLEAN_SECONDS) * 100))}%`;
  }
}

function kv(dl, pairs) {
  dl.replaceChildren();
  for (const [k, v] of pairs) {
    if (v == null || v === '') continue;
    const dt = document.createElement('dt'); dt.textContent = k;
    const dd = document.createElement('dd'); dd.textContent = String(v);
    dl.append(dt, dd);
  }
}

let infoSig = '';             // device/analytics are latched — rebuild on change only

function renderInfo(snap) {
  const dev = snap.device || {};
  const a = snap.analytics || {};
  const sig = JSON.stringify([dev, a]);
  if (sig === infoSig) return;
  infoSig = sig;
  kv(els.deviceKv, [
    ['Bluetooth name', dev.name],
    ['Model', dev.model],
    ['Firmware', dev.firmware],
    ['Serial', dev.serial],
  ]);
  kv(els.statsKv, [
    ['Favorite temp', a.favoriteTempF != null
      ? `${a.favoriteTempF}\u00b0F / ${a.favoriteTempC}\u00b0C` : null],
    ['Heating cycles', a.totalHeatingCycles],
    ['Most cycles in a day', a.mostCyclesInADay],
    ['Charge cycles', a.totalChargeCycles],
    ['Favorite profile', a.favoriteHeatingProfile != null
      ? (protocol.HEATING_PROFILES[a.favoriteHeatingProfile] || 'Custom') : null],
    ['Favorite light mode', a.favoriteLightMode != null
      ? (protocol.LED_MODES[a.favoriteLightMode] ?? a.favoriteLightMode) : null],
    ['Favorite hold', a.favoriteHoldTime ? `${a.favoriteHoldTime}s` : null],
    ['Total time', a.totalTimeMin ? minutesLabel(a.totalTimeMin) : null],
    ['Device resets', a.totalDeviceResets],
  ]);
}

function renderService(snap) {
  const offline = snap.link === 'offline';
  const stopped = snap.link === 'paused' || snap.link === 'released';
  els.btnResume.disabled = offline || !stopped;
  els.btnPause.disabled = els.btnStopDay.disabled = offline || snap.link === 'paused';
  els.btnRelease.disabled = offline || stopped;
  els.lanUrl.textContent = (snap.lan && snap.lan.url) || '';
  const released = snap.link === 'released' && snap.releasedUntil;
  els.resumeLine.hidden = !released;
  if (released) els.resumeLine.textContent = `resumes ${hhmmLocal(snap.releasedUntil)}`;
}

function renderAll(snap) {
  const available = snap.link === 'connected' && hasStatus(snap.status);
  for (const control of deviceControls) control.disabled = !available;
  renderLink(snap);
  renderStatusLine(snap);
  renderHero(snap);
  renderPresets(snap);
  renderLights(snap);
  renderSettings(snap);
  renderCleaning(snap);
  renderInfo(snap);
  renderService(snap);
  // custom-painted range tracks: mirror every slider's current value
  // into --fill (busy sliders read their dragged value, so this is safe
  // mid-drag too)
  document.querySelectorAll('input[type="range"]').forEach(paintRange);
}

/**
 * Range fill for the painted tracks: --fill is the slider's value as a
 * percent of its own min/max. One delegated listener covers live drags;
 * renderAll's pass covers programmatic syncs.
 */
function paintRange(el) {
  const min = Number(el.min) || 0;
  const max = Number(el.max) || 100;
  const pct = (100 * (Number(el.value) - min)) / (max - min || 1);
  el.style.setProperty('--fill', `${Math.max(0, Math.min(100, pct))}%`);
}

document.addEventListener('input', (ev) => {
  if (ev.target instanceof HTMLInputElement && ev.target.type === 'range') {
    paintRange(ev.target);
  }
});

// ---------------------------------------------------------------------------
// frame log (full mode only, but always wired)
// ---------------------------------------------------------------------------

function logLine(l) {
  const row = document.createElement('div');
  row.className = l.dir;
  const t = document.createElement('time');
  const when = l.ts ? new Date(l.ts * 1000) : new Date();
  t.textContent = when.toLocaleTimeString('en-US', { hour12: true });
  row.append(t, document.createTextNode(logBody(l)));
  els.log.prepend(row);
  while (els.log.children.length > LOG_MAX) els.log.lastChild.remove();
}

function onLogLines(lines) {
  for (const l of lines) logLine(l);
}

// ---------------------------------------------------------------------------
// controls
// ---------------------------------------------------------------------------

function buildSelects() {
  const groups = [
    ['Solid colors', [0, 1, 2, 3, 4, 5, 6, 7, 8, 9]],
    ['Themes', [10, 11, 12, 13, 14, 15, 16, 17, 24, 25, 26, 27, 28]],
    ['Holiday 2024', [18, 19]],
    ['Halloween 2026', [29, 30, 31, 32, 33]],
    ['Christmas 2026', [34, 35, 36, 37]],
    ['Custom', [23]],
  ];
  for (const [label, ids] of groups) {
    const og = document.createElement('optgroup');
    og.label = label;
    for (const id of ids) {
      const o = document.createElement('option');
      o.value = String(id);
      o.textContent = protocol.LED_MODES[id];
      og.append(o);
    }
    els.ledSel.append(og);
  }
  for (const [code, name] of Object.entries(protocol.HEATING_PROFILES)) {
    const o = document.createElement('option');
    o.value = code;
    o.textContent = name;
    els.profileSel.append(o);
  }
  // 0xF1 = a custom heating curve stored on the device: a protocol-allowed
  // code with no table name. It needs a real option, or the select renders
  // blank whenever the active preset uses one (the sim's preset 3 does).
  const customCurve = document.createElement('option');
  customCurve.value = String(0xF1);
  customCurve.textContent = 'Custom curve';
  els.profileSel.append(customCurve);
  // Fallback for any other unknown code: same pattern as the LED select —
  // label it instead of shipping a blank labeled control.
  els.profileFallback = document.createElement('option');
  els.profileFallback.hidden = true;
  els.profileSel.append(els.profileFallback);
  // Fallback for a mode id the firmware reports but our table doesn't
  // name yet: renderLights shows it as "Mode NN" instead of a blank row.
  els.ledFallback = document.createElement('option');
  els.ledFallback.hidden = true;
  els.ledSel.append(els.ledFallback);
  els.profileSel.dataset.loaded = '1';
}

function wireControls() {
  els.btnHeat.addEventListener('click', guard(async () => {
    const st = (client.snapshot && client.snapshot.status) || {};
    await client.command(st.heating ? 'stop_heat' : 'start_heat');
  }));

  els.btnClean.addEventListener('click', guard(async () => {
    const c = (client.snapshot && client.snapshot.cleaning) || {};
    await client.command(c.active ? 'clean_stop' : 'clean_start');
  }));

  els.tempSlider.addEventListener('input', () => {
    const u = unitOf();
    els.tempOut.value = `${els.tempSlider.value}\u00b0${u}`;
  });
  els.tempSlider.addEventListener('change', () => {
    const u = unitOf();
    const tempF = u === 'F' ? Number(els.tempSlider.value)
      : protocol.cToF(Number(els.tempSlider.value));
    const clamped = Math.min(protocol.LIMITS.tempF[1],
      Math.max(protocol.LIMITS.tempF[0], Math.round(tempF)));
    guard(() => client.command('set_preset_temp', { slot: editSlot, temp_f: clamped }))();
  });

  els.holdSlider.addEventListener('input', () => {
    els.holdOut.value = `${els.holdSlider.value}s`;
  });
  // Hold-time and heating-profile writes are experimental (fw V2.0.0
  // may ignore them): the rows render last-known device state, and a
  // change sends the frame under guard() — the device's own echo (if
  // the firmware answers) refreshes the row on the next snapshot.
  els.holdSlider.addEventListener('change', () => {
    guard(() => client.command('set_hold_time',
      { slot: editSlot, seconds: Number(els.holdSlider.value) }))();
  });

  els.profileSel.addEventListener('change', () => {
    guard(() => client.command('set_heating_profile',
      { slot: editSlot, code: Number(els.profileSel.value) }))();
  });

  els.ledSel.addEventListener('change', () => {
    guard(() => client.command('set_setting',
      { changes: { ledMode: Number(els.ledSel.value) } }))();
  });

  els.brightSlider.addEventListener('input', () => {
    els.brightOut.value = els.brightSlider.value;
  });
  els.brightSlider.addEventListener('change', () => {
    guard(() => client.command('set_setting',
      { changes: { brightness: Number(els.brightSlider.value) } }))();
  });

  const pickers = [...els.customColors.querySelectorAll('input')];
  for (const picker of pickers) picker.addEventListener('input', () => pendingColors.add(picker));
  els.btnColors.addEventListener('click', () => {
    guard(async () => {
      const colors = pickers.map(picker => picker.value);
      for (const slot of [1, 2, 3]) {
        const v = colors[slot - 1];
        await client.command('set_custom_color', {
          slot,
          r: parseInt(v.slice(1, 3), 16),
          g: parseInt(v.slice(3, 5), 16),
          b: parseInt(v.slice(5, 7), 16),
        });
      }
      await client.command('set_setting', { changes: { ledMode: protocol.LED_MODE_CUSTOM } });
      pickers.forEach((picker, index) => {
        if (picker.value === colors[index]) pendingColors.delete(picker);
      });
    })();
  });

  els.unitF.addEventListener('click', () =>
    guard(() => client.command('set_setting', { changes: { unit: 'F' } }))());
  els.unitC.addEventListener('click', () =>
    guard(() => client.command('set_setting', { changes: { unit: 'C' } }))());

  els.hapticChk.addEventListener('change', () =>
    guard(() => client.command('set_setting',
      { changes: { haptic: els.hapticChk.checked } }))());

  // a page preference, not a device setting: never synced from the
  // device, never disabled while it is away
  els.soundChk.checked = atTempSound.isEnabled();
  els.soundChk.addEventListener('change', async () => {
    atTempSound.setEnabled(els.soundChk.checked);
    // the same tap unlocks audio; one preview beep shows the volume
    if (els.soundChk.checked && await atTempSound.unlock()) atTempSound.play();
  });
  // browsers only let a page make sound after a tap or keypress
  for (const type of UNLOCK_EVENTS) {
    window.addEventListener(type, () => { atTempSound.unlock(); }, true);
  }

  els.shutoffSlider.addEventListener('input', () => {
    els.shutoffOut.value = `${els.shutoffSlider.value} min`;
  });
  els.shutoffSlider.addEventListener('change', () => {
    guard(() => client.command('set_setting',
      { changes: { autoShutoffMin: Number(els.shutoffSlider.value) } }))();
  });

  els.btnExtend.addEventListener('click', () => {
    const st = (client.snapshot && client.snapshot.status) || {};
    const next = Math.min(9, (st.sessionExtend ?? 0) + 1);
    guard(() => client.command('set_setting',
      { changes: { sessionExtend: next } }))();
  });

  els.btnRename.addEventListener('click', () => {
    const name = els.renameInput.value.trim();
    if (!name) return;
    guard(() => client.command('rename', { name }))();
  });

  els.btnClearLog.addEventListener('click', () => els.log.replaceChildren());

  els.btnPause.addEventListener('click', () => guard(() => client.service('pause'))());
  els.btnResume.addEventListener('click', () => guard(() => client.service('resume'))());
  els.btnStopDay.addEventListener('click', () => guard(() => client.service('stop_for_day'))());
  els.btnRelease.addEventListener('click', () => guard(() => client.service('release_for_phone'))());

  for (const el of [els.tempSlider, els.holdSlider, els.brightSlider, els.shutoffSlider]) {
    dragging(el);
  }
  window.addEventListener('blur', () => busyCtl.clear());
}

function unitOf() {
  const st = (client.snapshot && client.snapshot.status) || {};
  return st.unit === 'C' ? 'C' : 'F';
}

// ---------------------------------------------------------------------------
// boot
// ---------------------------------------------------------------------------

const deviceControls = [els.ledSel, els.brightSlider, els.btnColors, els.unitF, els.unitC,
  els.hapticChk, els.shutoffSlider, els.btnExtend, els.renameInput, els.btnRename,
  ...els.customColors.querySelectorAll('input')];
const updateHistory = initHistory(els.sessionCount);
const client = new BridgeClient({
  onSnapshot: (snap) => {
    renderAll(snap);
    updateHistory(snap);
  },
  onLog: onLogLines,
  onStatus: (state) => {
    if (state === 'down') {
      client.snapshot = { ...client.snapshot, link: 'offline' };
      renderAll(client.snapshot);
      updateHistory(null);
      showBanner('');
    }
  },
});

function boot() {
  applyMode();
  mq.addEventListener('change', applyMode);
  buildSelects();
  renderAll({ link: 'scanning' });
  wireControls();
  client.start();
}

boot();
