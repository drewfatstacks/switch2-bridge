// At-temperature beep: a soft triple tone synthesized with the Web Audio
// API, plus this page's on/off choice for it. No audio files, no
// dependencies. Design: docs/superpowers/specs/2026-12-26-at-temp-sound.md

export const SOUND = Object.freeze({
  freqHz: 880,    // one pitch for every tone
  tones: 3,
  toneS: 0.11,    // each tone's length
  gapS: 0.07,     // silence between tones
  fadeS: 0.012,   // fade in/out, so a tone never clicks
  peak: 0.125,   // fraction of full scale: quiet on purpose (halved on the owner's ear)
});

export const SOUND_STORAGE_KEY = 'ember.sound';

/**
 * Input events that may unlock audio. Per MDN's user-activation list,
 * pointerdown counts as user activation only for a mouse pointer and
 * pointerup for touch and pen, so a touch tap needs pointerup; keydown
 * covers the keyboard.
 */
export const UNLOCK_EVENTS = Object.freeze(['pointerdown', 'pointerup', 'keydown']);

/**
 * Schedule the beep on a RUNNING AudioContext, starting at context time
 * `when`. Returns the beep's length in seconds.
 */
export function scheduleBeep(ctx, when = ctx.currentTime) {
  const step = SOUND.toneS + SOUND.gapS;
  for (let i = 0; i < SOUND.tones; i++) {
    const t0 = when + i * step;
    const osc = ctx.createOscillator();
    osc.type = 'sine';
    osc.frequency.value = SOUND.freqHz;
    const gain = ctx.createGain();
    gain.gain.setValueAtTime(0, t0);
    gain.gain.linearRampToValueAtTime(SOUND.peak, t0 + SOUND.fadeS);
    gain.gain.setValueAtTime(SOUND.peak, t0 + SOUND.toneS - SOUND.fadeS);
    gain.gain.linearRampToValueAtTime(0, t0 + SOUND.toneS);
    osc.connect(gain);
    gain.connect(ctx.destination);
    osc.start(t0);
    osc.stop(t0 + SOUND.toneS);
  }
  return SOUND.tones * SOUND.toneS + (SOUND.tones - 1) * SOUND.gapS;
}

/**
 * This page's at-temperature sound: the on/off choice (remembered per
 * browser) and the one AudioContext that plays it.
 *
 * Browsers only let a page make sound after a tap or keypress, so call
 * `unlock()` from a gesture handler. `play()` never resumes the context
 * itself: outside a gesture that promise can sit unresolved, and tones
 * scheduled meanwhile would all fire at once, late, once it resolves.
 */
export function createAtTempSound({ storage, AudioContextCtor } = {}) {
  // Reading globalThis.localStorage can itself throw where storage is
  // blocked, so it is resolved inside the guard on every use.
  const store = () => {
    try {
      return storage !== undefined ? storage : globalThis.localStorage;
    } catch {
      return null;
    }
  };
  const readStored = () => {
    try {
      const s = store();
      return s ? s.getItem(SOUND_STORAGE_KEY) === '1' : false;
    } catch {
      return false;
    }
  };

  let enabled = readStored();
  let ctx = null;

  return {
    isEnabled() {
      return enabled;
    },

    setEnabled(on) {
      enabled = !!on;
      try {
        const s = store();
        if (s) s.setItem(SOUND_STORAGE_KEY, enabled ? '1' : '0');
      } catch {
        // Storage blocked or full: the choice lasts until the page reloads.
      }
    },

    /** True only when a beep was scheduled. */
    play() {
      if (!enabled || !ctx || ctx.state !== 'running') return false;
      try {
        scheduleBeep(ctx);
      } catch {
        // A failing beep must never break the page update that called it.
        return false;
      }
      return true;
    },

    /** Call from a tap or keypress. True only when the context runs afterwards. */
    async unlock() {
      if (!enabled) return false;
      if (!ctx) {
        const Ctor = AudioContextCtor !== undefined
          ? AudioContextCtor : globalThis.AudioContext;
        if (!Ctor) return false;
        try {
          ctx = new Ctor();
        } catch {
          return false;                      // no audio device, or the browser refused
        }
      }
      if (ctx.state !== 'running') {
        try {
          await ctx.resume();
        } catch {
          return false;
        }
      }
      return ctx.state === 'running';
    },
  };
}
