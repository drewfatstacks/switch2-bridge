// Web Bluetooth client for the Dr.Dabber Switch 2.
//
// Hardware rules (from dr-dabber-ha, verified on-device):
//  - one BLE connection at a time (phone app competes for the link)
//  - writes spaced >= 250 ms, write-without-response preferred
//  - settings (0xB9) must echo the latest 0xA9 status for unchanged fields
//  - one dump (0xB2) per connection; preset temps/holds arrive once
//  - the charging bit flickers off ~1 s every ~17 s on the charger: hold 40 s

import * as protocol from './protocol.js';

export const WRITE_GAP_MS = 250;
export const CHARGE_HOLD_MS = 40_000;
export const CLEANING_FRESH_MS = 3_000;   // no F1 for this long -> treat as idle
const RECONNECT_MIN_S = 2;
const RECONNECT_MAX_S = 60;

function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

export class Switch2Client {
  constructor() {
    this.device = null;            // BluetoothDevice
    this.server = null;            // BluetoothRemoteGATTServer
    this.writeChar = null;
    this.notifyChar = null;
    this.connected = false;

    this.status = null;            // last A9 frame (decoded)
    this.cleaning = { active: false, secondsLeft: 0 };
    this.presets = {};             // slot -> {tempF, tempC}
    this.holds = {};               // slot -> seconds
    this.profiles = {};            // slot -> {code, name}
    this.analytics = {};           // merged A2 facts
    this.deviceInfo = {};          // manufacturer/model/firmware/serial/software
    this.deviceName = '';          // assembled from C1/C2 chunks
    this.customColors = { 1: null, 2: null, 3: null };  // from AD/AE/AF echoes

    this.autoReconnect = true;
    this._released = false;
    this._writeTail = Promise.resolve();
    this._lastWriteAt = 0;
    this._lastWriteKind = '';
    this._chargingSeenAt = 0;
    this.lastCleaningAt = 0;
    this._connectSeq = 0;
    this._nameChunks = [];
    this._reconnectTimer = null;

    // UI hooks
    this.onFrame = null;           // (decodedFrame) => void       (log/raw view)
    this.onState = null;           // () => void                   (any state change)
    this.onConnection = null;      // (infoString) => void         (banner text)
  }

  get charging() {
    return !!this.status && (performance.now() - this._chargingSeenAt) < CHARGE_HOLD_MS;
  }

  get cleaningActive() {
    return this.cleaning.active
      && (performance.now() - this.lastCleaningAt) < CLEANING_FRESH_MS;
  }

  static supported() {
    return typeof navigator !== 'undefined' && !!navigator.bluetooth;
  }

  // ---- lifecycle -------------------------------------------------------------

  async pickDevice() {
    const options = {
      filters: [
        { services: [protocol.UUIDS.control] },
        { namePrefix: 'Switch' },
        { namePrefix: 'SWITCH' },
        { namePrefix: 'SW2' },
        { namePrefix: 'SWG' },
        { namePrefix: 'Dr.Dabber' },
      ],
      optionalServices: [protocol.UUIDS.control, protocol.UUIDS.deviceInfo, protocol.UUIDS.battery],
    };
    this.device = await navigator.bluetooth.requestDevice(options);
    this.device.addEventListener('gattserverdisconnected', () => this._onDisconnected('link lost'));
    this._released = false;
  }

  async connect() {
    if (!this.device) await this.pickDevice();
    this._released = false;
    if (this.connected) return;
    this.onConnection?.('connecting');
    this.server = await this.device.gatt.connect();

    const svc = await this.server.getPrimaryService(protocol.UUIDS.control);
    this.writeChar = await svc.getCharacteristic(protocol.UUIDS.write);
    this.notifyChar = await svc.getCharacteristic(protocol.UUIDS.notify);
    await this.notifyChar.startNotifications();
    this.notifyChar.addEventListener('characteristicvaluechanged', (e) => this._onNotify(e));

    this.connected = true;
    this.onConnection?.('connected');

    this._readInfoServices().catch(() => {});
    await this.write(protocol.encodeClockSync());
    await this.write(protocol.REQUEST_DUMP);
  }

  async _readInfoServices() {
    try {
      const dis = await this.server.getPrimaryService(protocol.UUIDS.deviceInfo);
      const chars = {
        manufacturer: '00002a29-0000-1000-8000-00805f9b34fb',
        model: '00002a24-0000-1000-8000-00805f9b34fb',
        hardware: '00002a27-0000-1000-8000-00805f9b34fb',
        firmware: '00002a26-0000-1000-8000-00805f9b34fb',
        software: '00002a28-0000-1000-8000-00805f9b34fb',
      };
      for (const [key, uuid] of Object.entries(chars)) {
        const ch = await dis.getCharacteristic(uuid).catch(() => null);
        if (!ch) continue;
        const v = await ch.readValue().catch(() => null);
        if (!v) continue;
        this.deviceInfo[key] = new TextDecoder().decode(v).replace(/\0/g, '').trim();
      }
      const bas = await this.server.getPrimaryService(protocol.UUIDS.battery).catch(() => null);
      if (bas) {
        const ch = await bas.getCharacteristic('00002a19-0000-1000-8000-00805f9b34fb').catch(() => null);
        if (ch) {
          const v = await ch.readValue().catch(() => null);
          if (v) this.deviceInfo.batteryServicePct = v.getUint8(0);
        }
      }
      this.onState?.();
    } catch { /* optional services may be absent; ignore */ }
  }

  async release() {   // hand the link back to the phone app
    this._released = true;
    this.autoReconnect = false;
    this._cancelReconnect();
    try { this.device?.gatt.disconnect(); } catch { /* ignore */ }
    this.connected = false;
    this.onConnection?.('released for phone app');
    this.onState?.();
  }

  async disconnect() {
    this._released = true;
    this._cancelReconnect();
    try { this.device?.gatt.disconnect(); } catch { /* ignore */ }
    this.connected = false;
    this.onConnection?.('disconnected');
    this.onState?.();
  }

  _cancelReconnect() {
    if (this._reconnectTimer) { clearTimeout(this._reconnectTimer); this._reconnectTimer = null; }
  }

  _onDisconnected(reason) {
    const wasConnected = this.connected;
    this.connected = false;
    this.writeChar = null;
    this.notifyChar = null;
    this.status = null;
    this.onConnection?.(reason || 'disconnected');
    if (wasConnected && this.autoReconnect && !this._released) this._scheduleReconnect();
    this.onState?.();
  }

  _scheduleReconnect(attempt = 1) {
    this._cancelReconnect();
    const delayS = Math.min(RECONNECT_MIN_S * 2 ** (attempt - 1), RECONNECT_MAX_S);
    this.onConnection?.(`reconnecting in ${delayS}s`);
    this._reconnectTimer = setTimeout(async () => {
      this._reconnectTimer = null;
      if (this._released || !this.device) return;
      try {
        await this.connect();
      } catch {
        this._scheduleReconnect(attempt + 1);
      }
    }, delayS * 1000);
  }

  // ---- incoming --------------------------------------------------------------

  _onNotify(e) {
    const dv = e.target.value;
    const bytes = new Uint8Array(dv.buffer, dv.byteOffset, dv.byteLength);
    let frame;
    try {
      frame = protocol.decodeFrame(bytes);
    } catch (err) {
      frame = { type: 'malformed', opcode: bytes[0], hex: protocol.hex(bytes), error: String(err.message || err) };
    }
    this._absorb(frame);
    this.onFrame?.(frame);
  }

  _absorb(f) {
    let changed = false;
    switch (f.type) {
      case 'status':
        if (f.charging) this._chargingSeenAt = performance.now();
        this.status = f;
        changed = true;
        break;
      case 'cleaning':
        this.cleaning = { active: f.active, secondsLeft: f.secondsLeft };
        this.lastCleaningAt = performance.now();
        changed = true;
        break;
      case 'preset_temp':
        this.presets[f.preset] = { tempF: f.tempF, tempC: f.tempC };
        changed = true;
        break;
      case 'hold_time':
        this.holds[f.preset] = f.seconds;
        changed = true;
        break;
      case 'heating_profile':
        this.profiles[f.preset] = { code: f.profile, name: f.profileName };
        changed = true;
        break;
      case 'analytics':
        Object.assign(this.analytics, f);
        changed = true;
        break;
      case 'name_chunk':
        if (f.first) this._nameChunks = [f.chunk];
        else this._nameChunks.push(f.chunk);
        this.deviceName = this._nameChunks.map((c) => new TextDecoder().decode(c)).join('');
        changed = true;
        break;
      case 'serial':
        this.deviceInfo.serial = f.serial;
        changed = true;
        break;
      case 'info':
        this.deviceInfo.build = f.text;
        changed = true;
        break;
      case 'custom_profile':
        // AA point 1 doubles as the preset stage-1 temp if no A3 was seen
        if (!this.presets[f.preset] && f.points[0]?.tempF) {
          this.presets[f.preset] = { tempF: f.points[0].tempF, tempC: f.points[0].tempC };
          changed = true;
        }
        break;
      case 'unknown':
        // custom-colour echoes: ad/ae/af 06 rr gg bb xx
        if (f.raw && f.raw.length >= 6 && f.opcode >= 0xAD && f.opcode <= 0xAF && f.raw[1] === 6) {
          this.customColors[f.opcode - 0xAC] = { r: f.raw[2], g: f.raw[3], b: f.raw[4] };
          changed = true;
        }
        return;
      default:
        return;
    }
    if (changed) this.onState?.();
  }

  // ---- outgoing --------------------------------------------------------------

  write(frame, kind = '') {
    if (!this.connected || !this.writeChar) return Promise.reject(new Error('not connected'));
    const run = async () => {
      const since = performance.now() - this._lastWriteAt;
      if (since < WRITE_GAP_MS) await sleep(WRITE_GAP_MS - since);
      const method = (this.writeChar.properties?.writeWithoutResponse && this.writeChar.writeValueWithoutResponse)
        ? this.writeChar.writeValueWithoutResponse.bind(this.writeChar)
        : this.writeChar.writeValue.bind(this.writeChar);
      await method(frame);
      this._lastWriteAt = performance.now();
      this._lastWriteKind = kind;
      this.onFrame?.({ type: 'written', opcode: frame[0], hex: protocol.hex(frame), dir: 'tx', kind });
    };
    this._writeTail = this._writeTail.then(run, run);
    return this._writeTail;
  }

  /** Change one or more settings (0xB9, echoing current state). */
  async setSetting(changes, kind) {
    await this.write(protocol.encodeSettings(this.status, changes), kind);
  }

  startHeat() { return this.setSetting({ heating: true }, 'heat on'); }
  stopHeat() { return this.setSetting({ heating: false }, 'heat off'); }
  setPreset(slot) { return this.setSetting({ preset: slot }, `preset ${slot}`); }
  setLedMode(m) { return this.setSetting({ ledMode: m }, 'led mode'); }
  setBrightness(b) { return this.setSetting({ brightness: b }, 'brightness'); }
  setAutoShutoff(min) { return this.setSetting({ autoShutoffMin: min }, 'auto-shutoff'); }
  setUnit(u) { return this.setSetting({ unit: u }, `unit °${u}`); }
  setHaptic(on) { return this.setSetting({ haptic: on }, 'haptics'); }
  setSessionExtend(n) { return this.setSetting({ sessionExtend: n }, 'session extend'); }

  setPresetTemp(slot, tempF) {
    // optimistic local update: the device only dumps preset temps once per connection
    this.presets[slot] = { tempF, tempC: protocol.fToC(tempF) };
    this.onState?.();
    return this.write(protocol.encodeSetPresetTemp(slot, tempF), `preset ${slot} temp`);
  }

  setHoldTime(slot, seconds) {
    this.holds[slot] = seconds;
    this.onState?.();
    return this.write(protocol.encodeSetHoldTime(slot, seconds), `preset ${slot} hold`);
  }

  setHeatingProfile(slot, code) {
    this.profiles[slot] = { code, name: protocol.HEATING_PROFILES[code] || 'Custom' };
    this.onState?.();
    return this.write(protocol.encodeSetHeatingProfile(slot, code), `preset ${slot} profile`);
  }

  startCleaning() { return this.write(protocol.encodeCleaning(true), 'cleaning on'); }
  stopCleaning() { return this.write(protocol.encodeCleaning(false), 'cleaning off'); }

  setCustomColor(slot, r, g, b) {
    this.customColors[slot] = { r, g, b };
    this.onState?.();
    return this.write(protocol.encodeCustomColor(slot, r, g, b), `custom colour ${slot}`);
  }

  async rename(name) {
    const [c1, c2] = protocol.encodeDeviceName(name);
    await this.write(c1, 'rename 1/2');
    await this.write(c2, 'rename 2/2');
  }
}

// ---- simulation -------------------------------------------------------------------
// Pushes fake frames through the same absorb path so the UI can be exercised
// without hardware (open the app with ?sim=1).

export class SimulatedSwitch2 extends Switch2Client {
  constructor() {
    super();
    this.device = { name: 'Switch 2 (simulated)', id: 'sim' };
    this.sim = {
      preset: 1, ledMode: 4, heating: false, autoShutoffMin: 15, unit: 'F',
      sessionLeft: 0, haptic: true, sessionExtend: 3, battery: 78, brightness: 60,
      temp: 75, sink: null, timer: null, tick: 0,
      cleaning: { active: false, secondsLeft: 0 },
      presets: { ...Object.fromEntries([1, 2, 3, 4, 5].map((s) => [s, s === 1 ? 420 : s === 2 ? 550 : 650])) },
    };
  }

  async connect() {
    this.connected = true;
    this.onConnection?.('connected (simulated)');
    const emit = async (u8) => {
      try {
        const f = protocol.decodeFrame(u8);
        this._absorb(f);
        this.onFrame?.(f);
      } catch { /* ignore */ }
    };
    // initial dump: status + preset temps + holds + analytics
    await emit(this._statusFrame());
    for (const slot of [1, 2, 3, 4, 5]) {
      const t = this.sim.presets[slot];
      const c = protocol.fToC(t);
      await emit(new Uint8Array([0xA3, 7, slot, t >> 8, t & 255, c >> 8, c & 255, 0xA3]));
      const hold = (30 + slot * 5) & 255;
      await emit(new Uint8Array([0xA7, 6, slot, 0x00, hold, 0xA7]));
    }
    // analytics subtype 0x14: fav 550 F/288 C, 60 heat cycles, 5/day, 64 charge cycles,
    // fav profile Ascent, fav light 28, 500 min total, 2 resets
    await emit(new Uint8Array([0xA2, 0x14, 0x02, 0x26, 0x01, 0x20, 0x00, 0x3C, 0x00, 0x05,
      0x00, 0x40, 0xB1, 0x1C, 0x01, 0xF4, 0x00, 0x02]));
    this.sim.timer = setInterval(() => this._tick(emit), 500);
    this._emit = emit;
  }

  _statusFrame() {
    const s = this.sim;
    const f = new Uint8Array(20);
    f[0] = f[19] = 0xA9; f[1] = 20; f[2] = 0;
    f[3] = s.preset; f[6] = s.ledMode; f[7] = s.heating ? 0xAA : 0; f[8] = s.autoShutoffMin;
    f[9] = s.autoShutoffMin; f[12] = s.unit === 'C' ? 0x0C : 0x0F;
    f[13] = s.sessionLeft; f[14] = s.haptic ? 0xAA : 0; f[15] = s.sessionExtend;
    f[16] = s.battery; f[17] = 0; f[18] = s.brightness;
    f[10] = s.temp >> 8; f[11] = s.temp & 255;
    return f;
  }

  async _tick(emit) {
    this.sim.tick += 1;
    const s = this.sim;
    if (s.heating) {
      s.temp = Math.min(s.presets[s.preset], s.temp + 11);
      this.sim.sessionLeft = Math.max(0, s.sessionLeft - 1);
    } else {
      s.temp = Math.max(75, s.temp - 8);
    }
    if (s.cleaning.active && (s.cleaning.secondsLeft = Math.max(0, s.cleaning.secondsLeft - 1)) === 0 && s.tick) {
      s.cleaning.active = false;
      await emit(new Uint8Array([0xF1, 4, 0x00, 0, 0xF1]));
    }
    await emit(this._statusFrame());
    if (s.cleaning.active) {
      await emit(new Uint8Array([0xF1, 4, 0xAA, s.cleaning.secondsLeft, 0xF1]));
    }
  }

  async write(frame) {
    const tag = (f, data) => this.onFrame?.({ type: 'written', opcode: f[0], hex: protocol.hex(f), dir: 'tx', kind: data });
    await sleep(20);
    const op = frame[0];
    if (op === 0xB3) { this.sim.presets[frame[2]] = (frame[3] << 8) | frame[4]; tag(frame, 'preset temp (sim)'); }
    else if (op === 0xB7) { tag(frame, 'hold (sim ignored by old fw)'); }
    else if (op === 0xB9) {
      const s = this.sim;
      s.preset = frame[3]; s.ledMode = frame[6]; s.autoShutoffMin = frame[8];
      s.unit = frame[9] === 0x0C ? 'C' : 'F';
      s.heating = frame[10] === 0xAA; if (s.heating && !s.sessionLeft) s.sessionLeft = 99;
      if (!s.heating) s.sessionLeft = 0;
      s.haptic = frame[11] === 0xAA; s.sessionExtend = frame[12]; s.brightness = frame[13];
      tag(frame, 'settings (sim)');
    } else if (op === 0xC6) {
      this.sim.cleaning.active = frame[2] === 0xAA; this.sim.cleaning.secondsLeft = 37;
      tag(frame, 'cleaning (sim)');
      setTimeout(() => this._emit?.(new Uint8Array([
        0xF1, 4, this.sim.cleaning.active ? 0xAA : 0x00, this.sim.cleaning.active ? 37 : 0, 0xF1])), 60);
    }
    else if (op >= 0xBD && op <= 0xBF) { tag(frame, 'custom colour (sim)'); }
    else tag(frame, 'write (sim)');
    return this.onState?.();
  }

  async release() { this.disconnect(); }
  async disconnect() {
    clearInterval(this.sim.timer);
    this.connected = false;
    this.onConnection?.('disconnected (sim)');
    this.onState?.();
  }
}
