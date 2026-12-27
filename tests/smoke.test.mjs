import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync, existsSync } from 'node:fs';

const root = new URL('..', import.meta.url);
const read = (p) => readFileSync(new URL(p, root), 'utf8');

const INDEX = read('web/index.html');
const LEGACY = () => read('web/legacy/index.html');

const ID = (id) => new RegExp(`id="${id}"`);

test('connection label distinguishes simulation from hardware', () => {
  const source = read('web/ember.js');
  const body = source.slice(source.indexOf('function renderLink('), source.indexOf('function renderStatusLine('));
  const els = { connText: {}, connDot: {} };
  const render = new Function('els', 'document', `${body}; return renderLink;`)(els, {});
  render({ link: 'connected', sim: true });
  assert.equal(els.connText.textContent, 'simulator');
  render({ link: 'connected', sim: false });
  assert.equal(els.connText.textContent, 'connected');
});

// ---- every id the brief + plan require in the new Ember page ----------------
// (sessFill joined 2026-11-25: the hero session progress bar)

const REQUIRED_IDS = [
  // hero (widget + full)
  'tempNow', 'tempUnit', 'statusLine', 'countdown', 'sessionCount', 'sessFill',
  'lastSession', 'lastElapsed', 'lastCount', 'lastTime',
  // battery
  'battPct', 'battFill', 'battCharge',
  // primary controls
  'banner', 'btnHeat',
  // presets editor (full)
  'presetChips', 'presetEdit', 'tempSlider', 'tempOut',
  'holdSlider', 'holdOut', 'profileSel',
  // lights (full)
  'ledSel', 'brightSlider', 'brightOut', 'customColors', 'btnColors',
  'col1', 'col2', 'col3',
  // settings (full)
  'unitF', 'unitC', 'hapticChk', 'soundChk', 'shutoffSlider', 'shutoffOut',
  'btnExtend', 'extendOut',
  // cleaning assist (full)
  'btnClean', 'cleanStatus', 'cleanBar', 'cleanFill',
  // device + usage (full)
  'deviceKv', 'statsKv', 'renameInput', 'btnRename',
  // frame log (full)
  'log', 'btnClearLog',
  // service card (full; containers must exist in the single page even
  // though widget CSS hides them)
  'serviceCard', 'btnPause', 'btnResume', 'btnStopDay', 'btnRelease',
  'lanUrl', 'resumeLine',
];

test('index.html: every required id present', () => {
  const missing = REQUIRED_IDS.filter((id) => !ID(id).test(INDEX));
  assert.deepEqual(missing, [], `missing ids in web/index.html: ${missing.join(', ')}`);
});

test('index.html: heat stays in the widget and clean lives in full-only Cleaning assist', () => {
  const [widget, full] = INDEX.split('id="fullOnly"');
  assert.match(widget, ID('btnHeat'));
  assert.doesNotMatch(widget, ID('btnClean'));
  assert.match(full, /<h2>Cleaning assist<\/h2>[^]*?id="btnClean"[^]*?id="cleanStatus"/);
});

test('both widget counts link to the shared history with a way back', () => {
  assert.match(INDEX, /<a [^>]*id="sessionCount"[^>]*href="#sessions"/);
  assert.match(INDEX, /<a [^>]*id="lastCount"[^>]*href="#sessions"/);
  assert.match(INDEX, /<section [^>]*id="sessions"[^>]*>\s*<h2[^>]*><a href="#hero"/);
});

test('index.html: the glow div exists for the heating halo', () => {
  assert.ok(/class="glow"/.test(INDEX) || /id="glow"/.test(INDEX),
    'a positioned glow element must sit behind the temp');
});

test('index.html: glow rides in the digits wrapper + session rail under countdown', () => {
  // the halo centers on the number itself, not the temp+unit box
  assert.match(INDEX, /class="num"><span id="tempNow">--<\/span><div class="glow"/);
  // hero session rail (2026-12-12 redesign: moved from the hero-top hairline
  // — where it read as a stray second border — to under the countdown)
  assert.match(INDEX, /class="sessrail"/);
  assert.match(INDEX, /id="sessFill"/);
});

// ---- icon discipline (the old broken-icon bug must never return) ------------

test('index.html: never references paths outside web/', () => {
  assert.ok(!INDEX.includes('../assets'), 'no ../assets anywhere');
  assert.ok(!INDEX.includes('assets/icon'), 'no assets/icon anywhere');
  assert.ok(/(src|href)="icon\.svg"/.test(INDEX), 'icon referenced as plain icon.svg');
});

test('iOS Home Screen uses the bundled 180px Ember PNG', () => {
  assert.match(INDEX, /rel="apple-touch-icon" sizes="180x180" href="\/apple-touch-icon\.png"/);
  const icon = readFileSync(new URL('web/apple-touch-icon.png', root));
  assert.equal(icon.toString('hex', 0, 8), '89504e470d0a1a0a');
  assert.equal(icon.readUInt32BE(16), 180);
  assert.equal(icon.readUInt32BE(20), 180);
});

test('web/icon.svg exists and is an ember-styled dark square', () => {
  const svg = read('web/icon.svg');
  assert.match(svg, /<svg[^>]*viewBox="0 0 64 64"/);
  assert.match(svg, /#0d0b09|#1a1712/, 'dark ember background');
  assert.match(svg, /#e68a4e/, 'ember accent flame');
});

// ---- the wiring files --------------------------------------------------------

test('index.html: loads ember.css + ember.js as ES module', () => {
  assert.match(INDEX, /href="ember\.css"/);
  assert.match(INDEX, /<script type="module" src="ember\.js"><\/script>/);
});

test('ember.js exists and imports the format helpers', () => {
  const js = read('web/ember.js');
  assert.match(js, /from '\.\/format\.js'/);
  assert.match(js, /class BridgeClient/);
  assert.match(js, /matchMedia\('\(max-width: 699\.9px\)'\)/);
  assert.match(js, /body\.dataset\.mode\s*=/, 'mode lands on body.dataset');
  assert.match(js, /'widget'/, 'widget mode string');
  assert.match(js, /'full'/, 'full mode string');
});

test('ember.js: WS reconnect backoff capped at 8s', () => {
  const js = read('web/ember.js');
  assert.match(js, /1\s*000/, 'starts at 1s');
  assert.match(js, /= 8\s*000|8\s*000/, 'caps at 8s');
});

test('ember.js: hold slider + profile select POST their commands (experimental)', () => {
  // Final-review M3: the two rows must send — display-only is the bug.
  const js = read('web/ember.js');
  assert.match(js, /holdSlider\.addEventListener\('change'[\s\S]*?set_hold_time/,
    'hold slider change posts set_hold_time');
  assert.match(js, /profileSel\.addEventListener\('change'[\s\S]*?set_heating_profile/,
    'profile select change posts set_heating_profile');
  // slot rides the same editor slot as the temp slider
  assert.match(js, /set_hold_time',\s*\n?\s*\{ slot: editSlot, seconds: Number\(/,
    'set_hold_time sends the edited slot');
  assert.match(js, /set_heating_profile',\s*\n?\s*\{ slot: editSlot, code: Number\(/,
    'set_heating_profile sends the edited slot');
});

// ---- CSS responsive seam ----------------------------------------------------

test('phone history controls keep a 44px tap target', () => {
  const css = read('web/ember.css').split('@media (max-width: 699.9px) {')[1];
  assert.match(css, /\.history button,\s*\.history summary\s*\{[^}]*min-height:\s*44px/);
  assert.match(css, /#prevMonth,\s*#nextMonth\s*\{[^}]*min-width:\s*44px/);
});

test('ember.css: widget rules below 700px, full app at/above', () => {
  const css = read('web/ember.css');
  assert.match(css, /max-width:\s*699\.9px/, 'widget breakpoint');
  // full-mode cards visible at >=700px, hidden (display:none) in widget mode
  assert.match(css, /display:\s*none/, 'widget mode hides full-only sections');
});

test('ember.css: ember design tokens exact', () => {
  const css = read('web/ember.css');
  // 2026-12-12 redesign: START's purple gradient retired by user decision —
  // the primary control carries the ember accent instead (#cf6d30/#b95d24).
  // 2026-12-13 fix round: neutrals warmed (no blue cast) — the darkness is
  // ember-brown, and the muted grey no longer goes lavender inside the glow.
  for (const token of ['#0d0b09', '#1a1712', '#f4f0ea', '#e68a4e', '#9b948b',
    '#2e2a22', '#3ddc84', '#d5a53a', '#cf6d30', '#b95d24',
    'rgba(255, 130, 50, .35)']) {
    assert.ok(css.includes(token), `missing ember token ${token}`);
  }
});

// ---- hero heat feedback (2026-11-25) ------------------------------------------

test('ember.css + ember.js: session rail, warm ramp, at-temp pulse wired', () => {
  const css = read('web/ember.css');
  assert.match(css, /\.sessrail-fill/, 'session rail fill styled');
  assert.match(css, /--warm-rgb/, 'warm ramp var drives wash/glow/fill');
  assert.match(css, /calc\(var\(--heat\)/, 'wash strength scales with --heat');
  assert.match(css, /attemp-pulse/, 'at-temp halo blink');
  assert.match(css, /attemp-flare/, 'session bar flares in sync with the halo');
  assert.match(css, /opacity: \.07/, 'hard blink: real dark gaps, not a subtle brighten');
  // deliberate: the flash mirrors the device's own LED event and moves
  // nothing — reduced motion must NOT still it. Pinned as intent: the
  // ambient reduced-motion block may exist (it stills transitions only),
  // but the at-temp pulse and its rail flare stay OUTSIDE it.
  const rm = css.match(/@media \(prefers-reduced-motion: reduce\) \{([\s\S]*?)\r?\n\}\r?\n/);
  assert.ok(rm, 'reduced-motion ambient block exists');
  assert.ok(!/attemp/.test(rm[1]),
    'at-temp flash stays visible under prefers-reduced-motion');

  const js = read('web/ember.js');
  assert.match(js, /setWidthPrimed\(els\.sessFill/, 'JS drives the session rail');
  assert.match(js, /sessionPeakSec/, 'per-run peak latch for the bar denominator');
  assert.match(js, /classList\.add\('at-temp'\)/, 'at-temp pulse trigger');
  assert.match(js, /heatFrac|warmRgb/, 'warmth ramp from format.js');
});

test('ember.js + sound.js: the beep unlock listens on every activating event', () => {
  const js = read('web/ember.js');
  assert.match(js, /import \{[^}]*\bUNLOCK_EVENTS\b[^}]*\} from '\.\/sound\.js'/,
    'the page takes the unlock event list from the sound module');
  assert.match(js, /for \(const type of UNLOCK_EVENTS\)/,
    'one unlock listener per event in that list');
});

// ---- the legacy move ----------------------------------------------------------

test('web/legacy/index.html exists, script + css in the right places', () => {
  assert.ok(existsSync(new URL('web/legacy/index.html', root)),
    'web/legacy/index.html must exist');
  const legacy = LEGACY();
  // script in the same folder; css stays shared at web/app.css
  assert.match(legacy, /<script type="module" src="app\.js"><\/script>/);
  assert.match(legacy, /href="\.\.\/app\.css"/);
  // legacy must never reference paths outside web/ either (the old bug)
  assert.ok(!legacy.includes('../assets'), 'no ../assets in legacy page');
  assert.ok(!legacy.includes('ember.css'), 'legacy keeps the old stylesheet');
});

test('web/legacy/app.js exists, imports point at web/ shared files', () => {
  assert.ok(existsSync(new URL('web/legacy/app.js', root)), 'web/legacy/app.js must exist');
  const js = read('web/legacy/app.js');
  assert.match(js, /from '\.\.\/protocol\.js'/);
  assert.match(js, /from '\.\.\/device\.js'/);
  // legacy keeps its sim toggle (the ?webbt manual-testing route lives on)
  assert.match(js, /\?sim=|simMode/);
});

test('legacy is untouched old app (unrestyled): stylesheet stays app.css', () => {
  // the old page still loads the shared old css, NOT the ember restyle
  assert.ok(!LEGACY().includes('ember.css'));
});

test('web/protocol.js + web/device.js remain at web/ (shared by legacy)', () => {
  assert.ok(existsSync(new URL('web/protocol.js', root)));
  assert.ok(existsSync(new URL('web/device.js', root)));
  // protocol.test.mjs keeps passing against them
  const js = read('web/legacy/app.js');
  assert.match(js, /SimulatedSwitch2|Switch2Client/);
});
