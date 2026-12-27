import * as protocol from '../protocol.js';
import { Switch2Client, SimulatedSwitch2 } from '../device.js';

const $ = (id) => document.getElementById(id);

const els = {
  connDot: $('connDot'), connText: $('connText'),
  btnConnect: $('btnConnect'), btnRelease: $('btnRelease'), banner: $('banner'), app: $('app'),
  tempNow: $('tempNow'), tempUnit: $('tempUnit'), targetLine: $('targetLine'), sessionLine: $('sessionLine'),
  btnHeat: $('btnHeat'), heatLabel: $('heatLabel'),
  battPct: $('battPct'), battCharge: $('battCharge'), battFill: $('battFill'),
  presetChips: $('presetChips'), presetEdit: $('presetEdit'),
  tempSlider: $('tempSlider'), tempOut: $('tempOut'),
  holdSlider: $('holdSlider'), holdOut: $('holdOut'), profileSel: $('profileSel'),
  ledSel: $('ledSel'), brightSlider: $('brightSlider'), brightOut: $('brightOut'),
  customColors: $('customColors'), btnColors: $('btnColors'),
  unitF: $('unitF'), unitC: $('unitC'), hapticChk: $('hapticChk'),
  shutoffSlider: $('shutoffSlider'), shutoffOut: $('shutoffOut'),
  btnExtend: $('btnExtend'), extendOut: $('extendOut'),
  btnClean: $('btnClean'), cleanStatus: $('cleanStatus'), cleanBar: $('cleanBar'), cleanFill: $('cleanFill'),
  deviceKv: $('deviceKv'), statsKv: $('statsKv'), renameInput: $('renameInput'), btnRename: $('btnRename'),
  log: $('log'), btnClearLog: $('btnClearLog'),
};

const simMode = new URLSearchParams(location.search).has('sim');

const client = simMode ? new SimulatedSwitch2() : new Switch2Client();
let editSlot = 0;                       // slot shown in the preset editor

// ---------- log -----------------------------------------------------------------

const LOG_MAX = 250;
let lastStatusLogAt = 0;

function logLine(cls, text) {
  const row = document.createElement('div');
  row.className = cls;
  const t = document.createElement('time');
  t.textContent = new Date().toLocaleTimeString([], { hour12: false });
  row.append(t, document.createTextNode(text));
  els.log.prepend(row);
  while (els.log.children.length > LOG_MAX) els.log.lastChild.remove();
}

function frameSummary(f) {
  if (f.type === 'status') {
    return `a9 status temp=${f.currentTemp}${f.unit} preset=${f.preset} heat=${f.heating ? 1 : 0} `
      + `batt=${f.battery}${f.charging ? ' charging' : ''} left=${f.sessionLeftSec}s`;
  }
  if (f.type === 'written') return `${f.hex} tx ${f.kind || ''}`;
  return `${f.hex} rx ${f.type}${f.preset != null ? ' preset' + f.preset : ''}`;
}

function onFrame(f) {
  const now = performance.now();
  if (f.type === 'status') {
    if (now - lastStatusLogAt < 5000) return;   // status pushes ~2 Hz; throttle
    lastStatusLogAt = now;
    logLine('rx st', frameSummary(f));
  } else if (f.type === 'written') {
    logLine('tx', frameSummary(f));
  } else {
    logLine('rx', frameSummary(f));
  }
}

// ---------- helpers --------------------------------------------------------------

const busyCtl = new Set();   // controls the user is dragging/editing: don't sync them

function dragging(input) {
  const on = (e) => { busyCtl.add(input); };
  const off = () => busyCtl.delete(input);
  input.addEventListener('pointerdown', on);
  input.addEventListener('pointerup', off);
  input.addEventListener('keyup', on);
  input.addEventListener('keyup', off);
  input.addEventListener('focus', on);
  input.addEventListener('blur', () => setTimeout(off, 150));
}

function sliderUnit() {
  const st = client.status;
  return st ? st.unit : 'F';
}

function fmtTemp(tempFOrC, unit) {
  return `${Math.round(tempFOrC)}\u00b0${unit}`;
}

function timeFmt(min) {
  const m = Math.floor(min), h = Math.floor(m / 60);
  return h ? `${h} h ${m % 60} m` : `${m} m`;
}

function showBanner(msg, kind = 'warn') {
  els.banner.textContent = msg;
  els.banner.style.borderLeftColor = kind === 'error' ? 'var(--err)' : 'var(--warn)';
  els.banner.hidden = !msg;
}

function guard(fn) {
  return async (...args) => {
    try {
      await fn(...args);
    } catch (err) {
      showBanner(String(err.message || err), 'error');
    }
  };
}

// ---------- render ---------------------------------------------------------------

function renderConnection() {
  const c = client;
  const mode = simMode ? ' (sim)' : '';
  if (!c.connected) {
    els.connDot.className = 'dot off';
    els.app.classList.add('disabled');
    els.btnRelease.hidden = true;
    els.btnConnect.textContent = c.device ? 'Reconnect' : 'Connect';
    els.btnConnect.disabled = false;
    return;
  }
  els.connDot.className = 'dot on';
  els.app.classList.remove('disabled');
  els.btnRelease.hidden = false;
  els.btnConnect.textContent = 'Connected';
  els.btnConnect.disabled = true;
}

function renderHero() {
  const st = client.status;
  if (!st) {
    els.tempNow.textContent = '--';
    els.targetLine.textContent = 'waiting for device status';
    els.sessionLine.textContent = '';
    els.btnHeat.disabled = true;
    els.battPct.textContent = '--';
    els.battFill.style.width = '0%';
    return;
  }
  const u = st.unit;
  const target = client.presets[st.preset];
  els.tempNow.textContent = st.currentTemp;
  els.tempUnit.textContent = `\u00b0${u}`;
  els.targetLine.textContent = target
    ? `target ${fmtTemp(u === 'F' ? target.tempF : target.tempC, u)}`
    : 'target --';
  els.sessionLine.textContent = st.heating
    ? `session ${st.sessionLeftSec}s left${st.autoShutoffRemainMin ? ` / shutoff in ${st.autoShutoffRemainMin} min` : ''}`
    : 'no session';

  els.btnHeat.disabled = false;
  els.btnHeat.className = 'heat' + (st.heating ? ' on' : '');
  els.heatLabel.textContent = st.heating ? 'Stop heat' : 'Start heat';

  els.battPct.textContent = st.battery;
  els.battCharge.textContent = client.charging ? 'charging' : '';
  const w = Math.max(0, Math.min(100, st.battery));
  els.battFill.style.width = `${w}%`;
  els.battFill.style.background = w <= 20 ? 'var(--err)' : w <= 40 ? 'var(--warn)' : 'var(--ok)';
}

function renderPresets() {
  const st = client.status;
  const chips = els.presetChips;
  chips.replaceChildren();
  for (const slot of [1, 2, 3, 4, 5]) {
    const b = document.createElement('button');
    b.className = 'chip' + (st && st.preset === slot ? ' active' : '');
    b.style.setProperty('--chip-color', protocol.PRESET_COLORS[slot]);
    const pres = client.presets[slot];
    const u = sliderUnit();
    b.innerHTML = `<div class="n">${slot}</div><div class="t">${
      pres ? fmtTemp(u === 'F' ? pres.tempF : pres.tempC, u) : '--'}</div>`;
    b.addEventListener('click', guard(async () => {
      editSlot = slot;                      // editor follows what the user activates
      await client.setPreset(slot);
    }));
    chips.append(b);
  }

  // editor follows the active preset unless the user picked another slot
  editSlot = editSlot || (st ? st.preset : 1);
  els.presetEdit.hidden = !st;
  if (!st) return;

  const u = sliderUnit();
  const pres = client.presets[editSlot];
  if (pres && !busyCtl.has(els.tempSlider)) {
    const v = u === 'F' ? pres.tempF : protocol.fToC(pres.tempF);
    els.tempSlider.min = u === 'F' ? 250 : 121;
    els.tempSlider.max = u === 'F' ? 650 : 343;
    els.tempSlider.step = u === 'F' ? 5 : 3;
    els.tempSlider.value = v;
    els.tempOut.value = fmtTemp(v, u);
  }
  const hold = client.holds[editSlot];
  if (hold != null && !busyCtl.has(els.holdSlider)) {
    els.holdSlider.value = hold;
    els.holdOut.value = `${hold}s`;
  }
  const prof = client.profiles[editSlot];
  if (prof && els.profileSel.dataset.loaded === '1') els.profileSel.value = String(prof.code);
}

function renderLights() {
  const st = client.status;
  if (!st) return;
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
  els.customColors.hidden = st.ledMode !== protocol.LED_MODE_CUSTOM;
}

function renderSettings() {
  const st = client.status;
  if (!st) return;
  els.unitF.classList.toggle('active', st.unit === 'F');
  els.unitC.classList.toggle('active', st.unit === 'C');
  els.hapticChk.checked = st.haptic;
  if (!busyCtl.has(els.shutoffSlider)) {
    els.shutoffSlider.value = st.autoShutoffMin;
    els.shutoffOut.value = `${st.autoShutoffMin} min`;
  }
  els.extendOut.value = st.sessionExtend;
}

function renderCleaning() {
  const c = client.cleaning;
  const active = client.cleaningActive;
  els.btnClean.disabled = !client.connected;
  els.btnClean.textContent = active ? 'Stop' : 'Start cleaning';
  els.cleanStatus.textContent = active ? `running, ${c.secondsLeft}s left` : 'idle';
  els.cleanBar.hidden = !active;
  if (active) els.cleanFill.style.width = `${Math.max(0, Math.min(100, (c.secondsLeft / 37) * 100))}%`;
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

function renderInfo() {
  const advName = client.device?.name || '';
  kv(els.deviceKv, [
    ['Bluetooth name', client.deviceName || advName],
    ['Manufacturer', client.deviceInfo.manufacturer],
    ['Model', client.deviceInfo.model],
    ['Firmware', client.deviceInfo.firmware],
    ['Software', client.deviceInfo.software],
    ['Hardware', client.deviceInfo.hardware],
    ['Serial', client.deviceInfo.serial],
    ['Build', client.deviceInfo.build],
  ]);
}

function renderStats() {
  const a = client.analytics;
  kv(els.statsKv, [
    ['Favorite temp', a.favoriteTempF ? `${a.favoriteTempF}\u00b0F / ${a.favoriteTempC}\u00b0C` : null],
    ['Heating cycles', a.totalHeatingCycles],
    ['Most cycles in a day', a.mostCyclesInADay],
    ['Charge cycles', a.totalChargeCycles],
    ['Favorite profile', a.favoriteHeatingProfile ? (protocol.HEATING_PROFILES[a.favoriteHeatingProfile] || 'Custom') : null],
    ['Favorite light mode', a.favoriteLightMode != null ? (protocol.LED_MODES[a.favoriteLightMode] ?? a.favoriteLightMode) : null],
    ['Favorite hold', a.favoriteHoldTime ? `${a.favoriteHoldTime}s` : null],
    ['Total time', a.totalTimeMin ? timeFmt(a.totalTimeMin) : null],
    ['Device resets', a.totalDeviceResets],
  ]);
}

function renderAll() {
  renderConnection();
  renderHero();
  renderPresets();
  renderLights();
  renderSettings();
  renderCleaning();
  renderInfo();
  renderStats();
}

// ---------- controls -------------------------------------------------------------

async function doConnect() {
  showBanner('');
  try {
    if (!client.connected) await client.connect();
  } catch (err) {
    if (String(err).includes('User cancelled')) return;
    showBanner(`Connect failed: ${err.message || err}`, 'error');
  }
  renderConnection();
}

function heatToggle() {
  return guard(() => (client.status?.heating ? client.stopHeat() : client.startHeat()))();
}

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
  // Fallback for a mode id the firmware reports but our table doesn't
  // name yet: renderLights shows it as "Mode NN" instead of a blank row.
  els.ledFallback = document.createElement('option');
  els.ledFallback.hidden = true;
  els.ledSel.append(els.ledFallback);
  els.profileSel.dataset.loaded = '1';
}

function wireControls() {
  els.btnConnect.addEventListener('click', doConnect);
  els.btnRelease.addEventListener('click', guard(() => client.release()));
  els.btnHeat.addEventListener('click', heatToggle);

  els.btnClean.addEventListener('click', guard(() =>
    (client.cleaningActive ? client.stopCleaning() : client.startCleaning())));

  els.tempSlider.addEventListener('input', () => {
    const u = sliderUnit();
    els.tempOut.value = fmtTemp(els.tempSlider.value, u);
  });
  els.tempSlider.addEventListener('change', () => {
    const u = sliderUnit();
    const tempF = u === 'F' ? Number(els.tempSlider.value) : protocol.cToF(Number(els.tempSlider.value));
    const clamped = Math.min(protocol.LIMITS.tempF[1], Math.max(protocol.LIMITS.tempF[0], tempF));
    guard(() => client.setPresetTemp(editSlot, clamped))();
  });

  els.holdSlider.addEventListener('input', () => {
    els.holdOut.value = `${els.holdSlider.value}s`;
  });
  els.holdSlider.addEventListener('change', () => {
    guard(() => client.setHoldTime(editSlot, Number(els.holdSlider.value)))();
  });

  els.profileSel.addEventListener('change', () => {
    guard(() => client.setHeatingProfile(editSlot, Number(els.profileSel.value)))();
  });

  els.ledSel.addEventListener('change', () => {
    guard(() => client.setLedMode(Number(els.ledSel.value)))();
  });

  els.brightSlider.addEventListener('input', () => {
    els.brightOut.value = els.brightSlider.value;
  });
  els.brightSlider.addEventListener('change', () => {
    guard(() => client.setBrightness(Number(els.brightSlider.value)))();
  });

  els.btnColors.addEventListener('click', () => {
    const hexToRgb = (v) => ({
      r: parseInt(v.slice(1, 3), 16), g: parseInt(v.slice(3, 5), 16), b: parseInt(v.slice(5, 7), 16),
    });
    guard(async () => {
      await client.setCustomColor(1, ...Object.values(hexToRgb($('col1').value)));
      await client.setCustomColor(2, ...Object.values(hexToRgb($('col2').value)));
      await client.setCustomColor(3, ...Object.values(hexToRgb($('col3').value)));
      await client.setLedMode(protocol.LED_MODE_CUSTOM);
    })();
  });

  els.unitF.addEventListener('click', () => guard(() => client.setUnit('F'))());
  els.unitC.addEventListener('click', () => guard(() => client.setUnit('C'))());

  els.hapticChk.addEventListener('change', () => {
    guard(() => client.setHaptic(els.hapticChk.checked))();
  });

  els.shutoffSlider.addEventListener('input', () => {
    els.shutoffOut.value = `${els.shutoffSlider.value} min`;
  });
  els.shutoffSlider.addEventListener('change', () => {
    guard(() => client.setAutoShutoff(Number(els.shutoffSlider.value)))();
  });

  els.btnExtend.addEventListener('click', () => {
    const next = Math.min(9, (client.status?.sessionExtend ?? 0) + 1);
    guard(() => client.setSessionExtend(next))();
  });

  els.btnRename.addEventListener('click', () => {
    const name = els.renameInput.value.trim();
    if (!name) return;
    guard(() => client.rename(name))();
  });

  els.btnClearLog.addEventListener('click', () => els.log.replaceChildren());

  for (const el of [els.tempSlider, els.holdSlider, els.brightSlider, els.shutoffSlider]) dragging(el);
  window.addEventListener('blur', () => busyCtl.clear());
}

// slot tabs inside the preset editor
let slotTabsSeg = null;

function wireSlotTabs() {
  const tabs = document.createElement('div');
  tabs.className = 'row small';
  const label = document.createElement('label');
  label.textContent = 'Editing preset';
  tabs.append(label);
  slotTabsSeg = document.createElement('div');
  slotTabsSeg.className = 'seg';
  for (const slot of [1, 2, 3, 4, 5]) {
    const b = document.createElement('button');
    b.className = 'seg-btn';
    b.textContent = String(slot);
    b.addEventListener('click', () => {
      editSlot = slot;
      renderPresets();
    });
    slotTabsSeg.append(b);
  }
  tabs.append(slotTabsSeg);
  els.presetEdit.prepend(tabs);
}

function syncSlotTabs() {
  if (!slotTabsSeg) return;
  [...slotTabsSeg.children].forEach((b, i) => b.classList.toggle('active', editSlot === i + 1));
}

// ---------- boot -----------------------------------------------------------------

function boot() {
  buildSelects();
  wireControls();
  wireSlotTabs();

  client.onFrame = onFrame;
  client.onState = () => { renderAll(); syncSlotTabs(); };
  client.onConnection = (info) => {
    els.connText.textContent = info || (client.connected ? 'connected' : 'not connected');
  };

  if (!Switch2Client.supported() && !simMode) {
    showBanner('This browser has no Web Bluetooth. Use Chrome or Edge on this computer (desktop builds support it; Firefox does not).');
    els.btnConnect.disabled = true;
    els.connDot.className = 'dot off';
    els.app.classList.add('disabled');
  }

  if (simMode) {
    els.btnConnect.textContent = 'Connect (sim)';
    els.banner.textContent = 'Simulated device mode (?sim=1): no real Bluetooth is used.';
    els.banner.hidden = false;
  }

  renderAll();

  // cleaning "active" can lapse without any frame (early stop, freshness guard)
  setInterval(() => {
    if (client.cleaning.active && !client.cleaningActive) renderCleaning();
  }, 1000);
}

boot();
