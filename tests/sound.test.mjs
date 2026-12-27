import { test } from 'node:test';
import assert from 'node:assert/strict';
import { SOUND, SOUND_STORAGE_KEY, UNLOCK_EVENTS, scheduleBeep, createAtTempSound }
  from '../web/sound.js';

// A scriptable stand-in for an AudioContext: records every node and
// automation event instead of making sound.
function fakeAudio(state = 'suspended') {
  const oscillators = [];
  const gains = [];
  const ctx = {
    state,
    currentTime: 100,
    destination: {},
    resume: async () => { ctx.state = 'running'; },
    createOscillator: () => {
      const osc = { type: '', frequency: { value: 0 }, outputs: [],
        startedAt: null, stoppedAt: null };
      osc.connect = (node) => osc.outputs.push(node);
      osc.start = (t) => { osc.startedAt = t; };
      osc.stop = (t) => { osc.stoppedAt = t; };
      oscillators.push(osc);
      return osc;
    },
    createGain: () => {
      // each envelope event: [value, time, kind], kind "set" or "ramp"
      const gain = { events: [], outputs: [] };
      gain.connect = (node) => gain.outputs.push(node);
      gain.gain = {
        setValueAtTime: (v, t) => gain.events.push([v, t, 'set']),
        linearRampToValueAtTime: (v, t) => gain.events.push([v, t, 'ramp']),
      };
      gains.push(gain);
      return gain;
    },
  };
  return { ctx, oscillators, gains };
}

function fakeStorage(initial = {}) {
  const map = new Map(Object.entries(initial));
  return {
    getItem: (k) => (map.has(k) ? map.get(k) : null),
    setItem: (k, v) => { map.set(k, String(v)); },
    dump: () => Object.fromEntries(map),
  };
}

const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-9, `${a} != ${b}`);

// ---- scheduleBeep -----------------------------------------------------------

test('scheduleBeep: three sine tones at one pitch, spaced and lasting per SOUND', () => {
  const { ctx, oscillators } = fakeAudio('running');
  const total = scheduleBeep(ctx, 50);
  assert.equal(oscillators.length, SOUND.tones);
  const step = SOUND.toneS + SOUND.gapS;
  oscillators.forEach((osc, i) => {
    assert.equal(osc.type, 'sine');
    assert.equal(osc.frequency.value, SOUND.freqHz);
    near(osc.startedAt, 50 + i * step);
    near(osc.stoppedAt, osc.startedAt + SOUND.toneS);
  });
  near(total, SOUND.tones * SOUND.toneS + (SOUND.tones - 1) * SOUND.gapS);
  assert.ok(total > 0.4 && total < 0.6, `total ${total}s should be about half a second`);
});

test('scheduleBeep: the envelope peaks at SOUND.peak and starts and ends at silence', () => {
  const { ctx, gains } = fakeAudio('running');
  scheduleBeep(ctx);
  assert.equal(gains.length, SOUND.tones);
  for (const gain of gains) {
    assert.equal(Math.max(...gain.events.map(([v]) => v)), SOUND.peak);
    assert.equal(gain.events[0][0], 0);
    assert.equal(gain.events[gain.events.length - 1][0], 0);
  }
  assert.equal(SOUND.peak, 0.125);   // halved on the owner's ear, 2026-12-26
});

test('scheduleBeep: every tone is wired through its own envelope to the speakers', () => {
  const { ctx, oscillators, gains } = fakeAudio('running');
  scheduleBeep(ctx);
  assert.deepEqual(oscillators.map((osc) => osc.outputs[0]), gains,
    'each tone runs through its own volume envelope');
  for (const gain of gains) {
    assert.deepEqual(gain.outputs, [ctx.destination], 'the envelope reaches the speakers');
  }
});

test('scheduleBeep: each tone fades in and out instead of switching on', () => {
  const { ctx, gains } = fakeAudio('running');
  scheduleBeep(ctx, 7);
  for (const gain of gains) {
    const [start, fadeIn, hold, fadeOut] = gain.events;
    assert.deepEqual([start[0], start[2]], [0, 'set']);
    assert.deepEqual([fadeIn[0], fadeIn[2]], [SOUND.peak, 'ramp']);
    near(fadeIn[1] - start[1], SOUND.fadeS);
    assert.deepEqual([hold[0], hold[2]], [SOUND.peak, 'set']);
    assert.deepEqual([fadeOut[0], fadeOut[2]], [0, 'ramp']);
    near(fadeOut[1] - hold[1], SOUND.fadeS);
  }
});

// ---- createAtTempSound: the preference --------------------------------------

test('createAtTempSound: only the exact string 1 is on; anything else is off', () => {
  for (const stored of [undefined, 'true', 'yes', '', '0']) {
    const initial = stored === undefined ? {} : { [SOUND_STORAGE_KEY]: stored };
    assert.equal(createAtTempSound({ storage: fakeStorage(initial) }).isEnabled(), false,
      `stored ${JSON.stringify(stored)} must read as off`);
  }
  assert.equal(
    createAtTempSound({ storage: fakeStorage({ [SOUND_STORAGE_KEY]: '1' }) }).isEnabled(), true);
});

test('createAtTempSound: setEnabled persists 1 or 0 under the storage key', () => {
  const storage = fakeStorage();
  const sound = createAtTempSound({ storage });
  sound.setEnabled(true);
  assert.equal(storage.dump()[SOUND_STORAGE_KEY], '1');
  sound.setEnabled(false);
  assert.equal(storage.dump()[SOUND_STORAGE_KEY], '0');
  assert.equal(sound.isEnabled(), false);
});

test('createAtTempSound: storage that throws still works in memory', () => {
  const broken = {
    getItem: () => { throw new Error('blocked'); },
    setItem: () => { throw new Error('blocked'); },
  };
  const sound = createAtTempSound({ storage: broken });
  assert.equal(sound.isEnabled(), false);
  assert.doesNotThrow(() => sound.setEnabled(true));
  assert.equal(sound.isEnabled(), true);
});

// ---- createAtTempSound: playing ---------------------------------------------

test('createAtTempSound: play schedules nothing unless the context is running', () => {
  const audio = fakeAudio('suspended');
  let built = 0;
  class Ctor { constructor() { built += 1; return audio.ctx; } }
  const sound = createAtTempSound({
    storage: fakeStorage({ [SOUND_STORAGE_KEY]: '1' }), AudioContextCtor: Ctor });
  assert.equal(sound.play(), false);            // never unlocked: nothing is queued
  assert.equal(audio.oscillators.length, 0);
  return sound.unlock().then((ok) => {
    assert.equal(ok, true);
    assert.equal(sound.play(), true);
    assert.equal(audio.oscillators.length, SOUND.tones);
    assert.equal(built, 1);                     // one context per page
  });
});

test('createAtTempSound: a disabled sound creates no audio context and plays nothing', async () => {
  const audio = fakeAudio('running');
  let built = 0;
  class Ctor { constructor() { built += 1; return audio.ctx; } }
  const sound = createAtTempSound({ storage: fakeStorage(), AudioContextCtor: Ctor });
  assert.equal(await sound.unlock(), false);
  assert.equal(sound.play(), false);
  assert.equal(built, 0);
  assert.equal(audio.oscillators.length, 0);
});

test('createAtTempSound: no AudioContext API', async () => {
  const sound = createAtTempSound({
    storage: fakeStorage({ [SOUND_STORAGE_KEY]: '1' }), AudioContextCtor: undefined });
  assert.equal(await sound.unlock(), false);
  assert.equal(sound.play(), false);
});

test('createAtTempSound: an AudioContext that cannot be created reports not unlocked', async () => {
  class Ctor { constructor() { throw new Error('no audio device'); } }
  const sound = createAtTempSound({
    storage: fakeStorage({ [SOUND_STORAGE_KEY]: '1' }), AudioContextCtor: Ctor });
  await assert.doesNotReject(sound.unlock(), 'a failed constructor must not throw');
  assert.equal(await sound.unlock(), false);
  assert.equal(sound.play(), false);
});

test('createAtTempSound: a context that exists but is not running stays silent', () => {
  const audio = fakeAudio('suspended');
  audio.ctx.resume = () => new Promise(() => {});   // refused or still pending
  class Ctor { constructor() { return audio.ctx; } }
  const sound = createAtTempSound({
    storage: fakeStorage({ [SOUND_STORAGE_KEY]: '1' }), AudioContextCtor: Ctor });
  sound.unlock();                                  // deliberately not awaited
  assert.equal(audio.ctx.state, 'suspended');
  assert.equal(sound.play(), false);               // nothing may be queued for later
  assert.equal(audio.oscillators.length, 0);
});

test('createAtTempSound: switched off while the context runs means silence', async () => {
  const audio = fakeAudio('suspended');
  class Ctor { constructor() { return audio.ctx; } }
  const sound = createAtTempSound({
    storage: fakeStorage({ [SOUND_STORAGE_KEY]: '1' }), AudioContextCtor: Ctor });
  assert.equal(await sound.unlock(), true);
  sound.setEnabled(false);
  assert.equal(sound.play(), false);
  assert.equal(audio.oscillators.length, 0);
});

test('createAtTempSound: a context that fails while scheduling is reported as not played', async () => {
  const audio = fakeAudio('suspended');
  class Ctor { constructor() { return audio.ctx; } }
  const sound = createAtTempSound({
    storage: fakeStorage({ [SOUND_STORAGE_KEY]: '1' }), AudioContextCtor: Ctor });
  assert.equal(await sound.unlock(), true);
  audio.ctx.createOscillator = () => { throw new Error('audio device lost'); };
  assert.doesNotThrow(() => sound.play(),
    'a failing beep must not break the page update that called it');
  assert.equal(sound.play(), false);
});

// ---- which input events may unlock audio ------------------------------------

test('UNLOCK_EVENTS: covers mouse, touch or pen, and keyboard activation', () => {
  // MDN's user-activation list: pointerdown activates mouse pointers only,
  // and pointerup activates touch and pen, so a touch tap needs pointerup.
  assert.ok(UNLOCK_EVENTS.includes('pointerdown'), 'mouse press');
  assert.ok(UNLOCK_EVENTS.includes('pointerup'), 'touch and pen release');
  assert.ok(UNLOCK_EVENTS.includes('keydown'), 'keyboard');
});
