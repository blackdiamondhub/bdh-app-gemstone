// Pure helpers behind the Tonight page. Run: node --test tests/js/*.test.js
'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const core = require('../../gemstone/static/gemstone/gemstone-core.js');

// Small deterministic PRNG so failures reproduce.
function rng(seed) {
  let s = seed >>> 0;
  return () => { s = (s * 1664525 + 1013904223) >>> 0; return s / 2 ** 32; };
}

test('fitBox: every light lands inside the thumbnail, clear of the edges', () => {
  const r = rng(7);
  for (let i = 0; i < 2000; i++) {
    const aspect = 0.4 + r() * 3;
    const boxW = 80 + r() * 400, boxH = 60 + r() * 300, pad = 0.08;
    const n = 1 + Math.floor(r() * 40);
    // Mix of spread-out layouts, tight clusters, flat lines and lights right at the photo's edges.
    const cx = r(), cy = r(), spread = r() < 0.3 ? 0.02 : r(), flat = r() < 0.2;
    const pts = Array.from({ length: n }, () => [
      Math.min(1, Math.max(0, r() < 0.1 ? Math.round(r()) : cx + (r() - 0.5) * spread)),
      Math.min(1, Math.max(0, flat ? cy : cy + (r() - 0.5) * spread)),
    ]);
    const f = core.fitBox(pts, aspect, boxW, boxH, pad);
    assert.ok(Math.abs(f.pw / f.ph - aspect) < 1e-9, 'picture keeps its aspect ratio');
    const xs = pts.map((p) => f.ox + p[0] * f.pw), ys = pts.map((p) => f.oy + p[1] * f.ph);
    const eps = 1e-6;
    for (let k = 0; k < n; k++) {
      assert.ok(xs[k] >= -eps && xs[k] <= boxW + eps && ys[k] >= -eps && ys[k] <= boxH + eps,
        `light ${pts[k]} cut off (case ${i}): ${xs[k]},${ys[k]} in ${boxW}x${boxH}`);
    }
    // The padding is kept on every side, and the lights fill the box one way (contain, not smaller).
    const gapL = Math.min(...xs), gapR = boxW - Math.max(...xs), gapT = Math.min(...ys), gapB = boxH - Math.max(...ys);
    const minGap = Math.min(gapL, gapR, gapT, gapB);
    assert.ok(minGap > 0, `no margin round the lights (case ${i})`);
    const fillsW = Math.abs(gapL - gapR) < 1e-6 && Math.abs(gapL - minGap) < 1e-6;
    const fillsH = Math.abs(gapT - gapB) < 1e-6 && Math.abs(gapT - minGap) < 1e-6;
    assert.ok(fillsW || fillsH, `lights not scaled to fit (case ${i})`);
  }
});

test('fitBox: a single light or none still gives a usable picture', () => {
  const one = core.fitBox([[0.5, 0.5]], 1.5, 200, 100);
  assert.ok(Number.isFinite(one.s) && one.s > 0);
  assert.ok(Math.abs(one.ox + 0.5 * one.pw - 100) < 1e-9 && Math.abs(one.oy + 0.5 * one.ph - 50) < 1e-9);
  // No layout: the whole picture, contained.
  const none = core.fitBox([], 2, 200, 100);
  assert.ok(none.pw <= 200 + 1e-9 && none.ph <= 100 + 1e-9);
  assert.ok(Math.abs(none.pw - 200) < 1e-9 || Math.abs(none.ph - 100) < 1e-9);
});

const ON_TIMES = [null, '16:30', '17:00', '17:07', '18:45', '19:59', '21:30', '21:45', '21:59', '22:00', '22:30'];
const hhmm = (m) => String(Math.floor(m / 60) % 24).padStart(2, '0') + ':' + String(m % 60).padStart(2, '0');

test('offTimeOptions: guests only get times after the on time and by 10 PM', () => {
  const lim = core.nightMin(core.GUEST_LAST);
  for (const on of ON_TIMES) {
    for (const fallback of [undefined, '18:00']) {
      const after = core.nightMin(on || fallback || '17:00');
      const opts = core.offTimeOptions({ on_at: on }, { admin: false, guestFallback: fallback });
      for (const t of opts) {
        assert.ok(core.nightMin(t) > after, `${t} not after on time ${on || fallback}`);
        assert.ok(core.nightMin(t) <= lim, `${t} after 10 PM`);
      }
      // Nothing allowed is left out.
      for (let m = 17 * 60; m <= lim; m += 15) {
        if (m > after) assert.ok(opts.includes(hhmm(m)), `${hhmm(m)} missing for on time ${on}`);
      }
    }
  }
  assert.deepEqual(core.offTimeOptions({ on_at: '22:00' }, {}), []);
  assert.deepEqual(core.offTimeOptions({ on_at: '21:45' }, {}), ['22:00']);
});

test("offTimeOptions: an admin's later off time stays selectable for a guest, nothing else extra", () => {
  for (const on of ON_TIMES) {
    for (const off of ['17:15', '21:00', '22:00', '23:30', '01:00']) {
      const opts = core.offTimeOptions({ on_at: on, off_time: off }, { admin: false });
      const after = core.nightMin(on || '17:00');
      const extra = opts.filter((t) => !core.guestOk({ on_at: on }, t));
      if (core.nightMin(off) > after && !core.guestOk({ on_at: on }, off)) assert.deepEqual(extra, [off]);
      else assert.deepEqual(extra, []);
      if (core.nightMin(off) <= after) assert.ok(!opts.includes(off), `${off} offered before on time ${on}`);
      const sorted = opts.slice().sort((a, b) => core.nightMin(a) - core.nightMin(b));
      assert.deepEqual(opts, sorted, 'in night order');
    }
  }
});

test('offTimeOptions: admins get 5 PM to 3 AM in night order', () => {
  const opts = core.offTimeOptions({ on_at: '21:00' }, { admin: true });
  assert.equal(opts[0], '17:00');
  assert.equal(opts[opts.length - 1], '03:00');
  assert.equal(opts.length, 41);
  assert.ok(opts.indexOf('23:45') < opts.indexOf('00:00'));
});

test('checkLightsAt: when to look after a schedule Gemstone does not confirm; tomorrow once it passed', () => {
  const f = (t) => 'T' + t;
  assert.equal(core.NO_SCHED_ACK, "Gemstone doesn't confirm schedules. ");
  assert.equal(core.checkLightsAt('21:00', '10:00', f), 'Check the lights at T21:00.');
  assert.equal(core.checkLightsAt('21:00', '20:59', f), 'Check the lights at T21:00.');
  assert.equal(core.checkLightsAt('21:00', '21:00', f), 'Check the lights tomorrow at T21:00.');
  assert.equal(core.checkLightsAt('21:00', '23:30', f), 'Check the lights tomorrow at T21:00.');
  // after midnight is later in the night, both ways
  assert.equal(core.checkLightsAt('01:00', '23:30', f), 'Check the lights at T01:00.');
  assert.equal(core.checkLightsAt('22:00', '00:30', f), 'Check the lights tomorrow at T22:00.');
  // No on time known yet: "at sunset" (UX), never a bare "Check the lights."
  assert.equal(core.checkLightsAt('', '10:00', f), 'Check the lights at sunset.');
  assert.equal(core.checkLightsAt(null, '23:30', f), 'Check the lights at sunset.');
});

test('a superseded change is stale: no outcome, no pill, and it never counts as done', () => {
  const sup = { id: 'house', name: 'House', ok: false, superseded: true, state: 'failed', reason: 'superseded' };
  const seen = { id: 'tub', name: 'Hot Tub', ok: true, state: 'observed' };
  const bad = { id: 'tub', name: 'Hot Tub', ok: false, state: 'refused', error: 'x' };
  assert.equal(core.resultPhase([sup]), 'superseded');
  assert.equal(core.isStale([sup]), true);
  assert.equal(core.resultFor([sup], 'Lights go off at 10 PM'), null);
  assert.equal(core.resultPill('superseded'), null);
  assert.deepEqual(core.summarize([sup]), { level: 'superseded', text: '' });
  // Next to a real answer it isn't a success either (reviewer r6): the change never reached that light, so
  // nothing claims every light did. It has no error words of its own: the partial words just name it.
  assert.equal(core.resultPhase([sup, seen]), 'notsent');
  assert.equal(core.isStale([sup, seen]), false);
  assert.deepEqual(core.summarize([sup, seen]), { level: 'partial', text: "House didn't change." });
  assert.equal(core.resultFor([sup, seen], 'Playing Sunset').line, 'Changed on Hot Tub. Couldn\u2019t send to House. Try again.');
  assert.equal(core.resultPhase([sup, bad]), 'notsent');
  assert.equal(core.resultFor([sup, bad]).line, 'Try again.', 'not "Changed on House": it never changed');
  assert.equal(core.resultPhase([]), 'notsent');
});

test('mixed confirmed and superseded lights: never an unqualified success, in every aggregate (reviewer r6)', () => {
  const sup = { id: 'tub', name: 'Hot Tub', ok: false, superseded: true, state: 'failed', reason: 'superseded' };
  const conf = { id: 'house', name: 'House', ok: true, confirmed: true, state: 'confirmed', at: 1 };
  const sent = { id: 'house', name: 'House', ok: false, sent: true, state: 'dispatched', final: true };
  const unk = { id: 'house', name: 'House', ok: false, unconfirmed: true, state: 'timed_out', error: 'Not confirmed. Check the lights' };
  for (const rows of [[conf, sup], [sup, conf]]) {
    assert.equal(core.resultPhase(rows), 'notsent');
    assert.notEqual(core.resultPill(core.resultPhase(rows)).tone, 'conf');
    assert.equal(core.summarize(rows).level, 'partial');
    assert.equal(core.summarize(rows).text, "Hot Tub didn't change.");
    const r = core.resultFor(rows, 'Lights off');
    assert.equal(r.pill, 'Not sent');
    assert.equal(r.line, 'Changed on House. Couldn\u2019t send to Hot Tub. Try again.');
  }
  // Only sent on one, replaced on the other: neither "Sent" nor done.
  assert.equal(core.summarize([sent, sup]).level, 'fail');
  assert.equal(core.resultPhase([sent, sup]), 'notsent');
  // Not confirmed on one, replaced on the other: not sent wins (the replaced one never went).
  assert.equal(core.resultPhase([unk, sup]), 'notsent');
  assert.equal(core.summarize([unk, sup]).level, 'partial');
  // A replaced light next to a refusal: the refusal's words, the replaced one only named.
  const refused = { id: 'house', name: 'House', ok: false, state: 'refused', error: 'Busy' };
  assert.deepEqual(core.summarize([conf, refused, sup]).text, "House and Hot Tub didn't change: Busy");
  // Every light replaced: still stale and silent.
  assert.equal(core.resultPhase([sup, Object.assign({}, sup, { id: 'house', name: 'House' })]), 'superseded');
});

test('stayOffPassed: tonight\'s on time has passed (night order); unknown is never passed', () => {
  assert.equal(core.stayOffPassed('16:45', '16:44'), false);
  assert.equal(core.stayOffPassed('16:45', '16:45'), true);
  assert.equal(core.stayOffPassed('16:45', '23:30'), true);
  assert.equal(core.stayOffPassed('16:45', '01:00'), true, 'after midnight is later in the night');
  assert.equal(core.stayOffPassed('16:45', '12:00'), false);
  assert.equal(core.stayOffPassed(null, '23:30'), false);
  assert.equal(core.stayOffPassed('', '23:30'), false);
});

// A fake toast element and clock for showToast.
function toastBench() {
  let t = 0, seq = 0;
  const jobs = new Map();
  const timers = { set: (f, ms) => { const id = ++seq; jobs.set(id, { f, at: t + ms }); return id; }, clear: (id) => jobs.delete(id) };
  const el = new EventTarget();
  el.hidden = true;
  const tick = (ms) => {
    const end = t + ms;
    for (;;) {
      const due = [...jobs.entries()].filter(([, j]) => j.at <= end).sort((a, b) => a[1].at - b[1].at)[0];
      if (!due) break;
      t = due[1].at; jobs.delete(due[0]); due[1].f();
    }
    t = end;
  };
  const deps = { now: () => t, timers };
  const fire = (type, target) => {
    const e = new Event(type);
    if (target) Object.defineProperty(e, 'target', { value: target });
    el.dispatchEvent(e);
  };
  return { el, tick, deps, fire };
}

test('toast times (UX r6): one-line success 4 s, Sent with a line 8 s, Not confirmed / Not sent 10 s', () => {
  assert.deepEqual(core.TOAST_MS, { ok: 4000, sent: 8000, warn: 10000, err: 10000 });
  for (const [kind, ms] of Object.entries(core.TOAST_MS)) {
    const b = toastBench();
    core.showToast(b.el, ms, b.deps);
    assert.equal(b.el.hidden, false, kind);
    b.tick(ms - 1);
    assert.equal(b.el.hidden, false, kind + ' still up just before its time');
    b.tick(1);
    assert.equal(b.el.hidden, true, kind + ' gone at its time');
  }
});

test('showToast: the timer starts when it appears; a new toast restarts it (one timer for the page)', () => {
  const b = toastBench();
  core.showToast(b.el, 4000, b.deps);
  b.tick(3000);
  core.showToast(b.el, 10000, b.deps);  // e.g. autopilot's "Not saved" after a gemstone.js toast
  b.tick(9999);
  assert.equal(b.el.hidden, false, 'the older 4 s timer never cuts the newer toast short');
  b.tick(1);
  assert.equal(b.el.hidden, true);
});

test('showToast: a tap closes it; its own button does not (the button acts)', () => {
  const b = toastBench();
  core.showToast(b.el, 8000, b.deps);
  b.fire('click', { closest: (s) => (s === 'button' ? {} : null) });
  assert.equal(b.el.hidden, false, 'the action button handles its own tap');
  b.fire('click', { closest: () => null });
  assert.equal(b.el.hidden, true, 'a tap on the toast closes it');
  // and nothing left over reopens or closes the next one early
  core.showToast(b.el, 4000, b.deps);
  b.tick(3999);
  assert.equal(b.el.hidden, false);
});

test('showToast: a finger or pointer on it holds it; leaving picks up the time that was left', () => {
  for (const [on, off] of [['pointerenter', 'pointerleave'], ['pointerdown', 'pointercancel']]) {
    const b = toastBench();
    core.showToast(b.el, 10000, b.deps);
    b.tick(6000);
    b.fire(on);
    b.tick(60000);
    assert.equal(b.el.hidden, false, on + ' holds it');
    b.fire(off);
    b.tick(3999);
    assert.equal(b.el.hidden, false, 'the 4 s that were left, not a fresh 10 s cut short, not 0');
    b.tick(1);
    assert.equal(b.el.hidden, true);
  }
  // A new toast while a pointer is on it waits too, for its full time once the pointer leaves.
  const b = toastBench();
  core.showToast(b.el, 4000, b.deps);
  b.fire('pointerenter');
  core.showToast(b.el, 8000, b.deps);
  b.tick(20000);
  assert.equal(b.el.hidden, false);
  b.fire('pointerleave');
  b.tick(7999);
  assert.equal(b.el.hidden, false);
  b.tick(1);
  assert.equal(b.el.hidden, true);
});

test('heroHidden matches the pinned bar observer', () => {
  const root = { top: 0, bottom: 1000, height: 1000 };
  const hero = (top, h) => ({ top, bottom: top + h, height: h });
  assert.equal(core.heroHidden(hero(28, 500), root, 140), false, 'at the top');
  assert.equal(core.heroHidden(hero(-300, 500), root, 140), false, 'still showing under the bar');
  assert.equal(core.heroHidden(hero(-360, 500), root, 140), true, 'tucked under the bar');
  assert.equal(core.heroHidden(hero(-4000, 500), root, 140), true, 'scrolled far down');
  // A hidden view lays out at zero size; that must never pin.
  assert.equal(core.heroHidden({ top: 0, bottom: 0, height: 0 }, root, 140), false);
  assert.equal(core.heroHidden(hero(-4000, 500), { top: 0, bottom: 0, height: 0 }, 140), false);
});

test('stripIndex: every colour of every pattern shows on a card strip', () => {
  // accent/isofade draw their off gaps on purpose (see the accent test below).
  const anims = Object.keys(core.MODES).filter((a) => !['accent', 'isofade'].includes(a))
    .concat(['rainbow', 'unknown_future_anim']);
  const pal = ['#100000', '#200000', '#300000', '#400000', '#500000', '#600000',
    '#700000', '#800000', '#900000', '#a00000', '#b00000', '#c00000'];
  for (const animation of anims) {
    for (let k = 1; k <= pal.length; k++) {
      for (const direction of [0, 1]) {
        const p = { animation, colors: pal.slice(0, k), speed: 128, direction };
        const seen = new Set();
        for (let j = 0; j < 13; j++) seen.add(core.colAt(core.stripIndex(j, p, 13), p, 1.3)[0]);
        if (k <= 13) assert.equal(seen.size, k, `${animation} with ${k} colours showed ${seen.size}`);
      }
    }
  }
});

test('accent: "1 on, 3 off" lights every 4th light and leaves the rest dark', () => {
  const p = { animation: 'accent', colors: ['#ff7700'], params: { on: 1, off: 3 }, speed: 128, direction: 0 };
  for (let i = 0; i < 40; i++) {
    const [c, a] = core.colAt(i, p, 2.5);
    if (i % 4 === 0) assert.deepEqual([c.toLowerCase(), a > 0], ['#ff7700', true], `light ${i}`);
    else assert.equal(a, 0, `light ${i} should be off`);
  }
  // The card strip shows the gaps too, not a solid bar.
  const strip = Array.from({ length: 13 }, (_, j) => core.colAt(core.stripIndex(j, p, 13), p, 1.3)[1] > 0);
  assert.ok(strip.some(Boolean) && !strip.every(Boolean), 'strip shows lights and gaps');
  // Groups take the colours in turn; a background colour fills the off lights.
  const q = { animation: 'accent', colors: ['#ff0000', '#00ff00'], params: { on: 2, off: 1 }, background: '#0000ff' };
  assert.deepEqual([0, 1, 2, 3, 4, 5].map((i) => core.colAt(i, q, 0)[0].toLowerCase()),
    ['#ff0000', '#ff0000', '#0000ff', '#00ff00', '#00ff00', '#0000ff']);
  assert.ok(core.colAt(2, q, 0)[1] > 0, 'background is lit');
});

test('motionless: a length repeats each colour', () => {
  const p = { animation: 'motionless', colors: ['#ff0000', '#00ff00'], params: { length: 3 } };
  assert.deepEqual([0, 1, 2, 3, 4, 5, 6].map((i) => core.colAt(i, p, 0)[0]),
    ['#ff0000', '#ff0000', '#ff0000', '#00ff00', '#00ff00', '#00ff00', '#ff0000']);
  const seen = new Set();
  for (let j = 0; j < 13; j++) seen.add(core.colAt(core.stripIndex(j, p, 13), p, 1.3)[0]);
  assert.equal(seen.size, 2, 'both colours on the card strip');
});

test('sameDesign: background, params and the device round trip of a colour', () => {
  const live = { animation: 'accent', colors: ['#ff7600'], params: { on: 1, off: 3 } };
  assert.ok(core.sameDesign(live, { animation: 'accent', colors: ['#ff7700'] }), 'nearby shade is the same light');
  assert.ok(core.sameDesign(live, { animation: 'accent', colors: ['#ff7700'], params: { off: 3, on: 1 } }));
  assert.ok(!core.sameDesign(live, { animation: 'accent', colors: ['#ff7700'], params: { on: 2, off: 3 } }));
  assert.ok(!core.sameDesign(live, { animation: 'accent', colors: ['#ff7700'], background: '#0000ff' }));
  assert.ok(!core.sameDesign(live, { animation: 'accent', colors: ['#ff0000'] }));
});

test('titleTidy: drops the animation the card already labels', () => {
  assert.equal(core.titleTidy('Hungary - Motionless (copy)', 'motionless'), 'Hungary');
  assert.equal(core.titleTidy('Slovenia - Wave', 'wave'), 'Slovenia');
  assert.equal(core.titleTidy('Motionless - Canucks', 'motionless'), 'Canucks');
  assert.equal(core.titleTidy('Candy Chase: chase', 'chase'), 'Candy Chase');
  assert.equal(core.titleTidy('Australia - Flag', 'motionless'), 'Australia - Flag');
  assert.equal(core.titleTidy('Motionless', 'motionless'), 'Motionless');
  assert.equal(core.titleTidy('Wave (2)', 'wave'), 'Wave');
  assert.equal(core.titleTidy('Sunset (copy)', 'wave'), 'Sunset');
  assert.equal(core.titleTidy('Untitled (1)', 'wave'), 'Untitled (1)');
  assert.equal(core.titleTidy('', 'wave'), 'Untitled');
  assert.equal(core.titleTidy(null), 'Untitled');
});

test('orderGroup: most played, then most recent, then downloads, then original order', () => {
  const pats = ['a', 'b', 'c', 'd', 'e'].map((id, i) => ({ id, downloads: [5, 0, 9, 0, 0][i] }));
  const plays = { b: { n: 3, at: '2026-01-01' }, d: { n: 3, at: '2026-02-01' }, e: { n: 1, at: '2026-03-01' } };
  assert.deepEqual(core.orderGroup(pats, plays).map((p) => p.id), ['d', 'b', 'e', 'c', 'a']);
  assert.deepEqual(core.orderGroup(pats).map((p) => p.id), ['c', 'a', 'b', 'd', 'e']);
  assert.equal(core.GROUP_PAGE, 18);
});

test('nextUntitled: Untitled, then the first free (n), ignoring case and spaces', () => {
  assert.equal(core.nextUntitled([]), 'Untitled');
  assert.equal(core.nextUntitled(['Sunset']), 'Untitled');
  assert.equal(core.nextUntitled([' untitled ']), 'Untitled (1)');
  assert.equal(core.nextUntitled(['Untitled', 'Untitled (1)', 'Untitled (3)']), 'Untitled (2)');
});

test('nextCopyName: "Name (copy)", then "(copy 2)"..., from the base name', () => {
  assert.equal(core.nextCopyName('Sunset', ['Sunset']), 'Sunset (copy)');
  assert.equal(core.nextCopyName('Sunset', ['Sunset', 'sunset (copy)']), 'Sunset (copy 2)');
  assert.equal(core.nextCopyName('Sunset (copy)', ['Sunset', 'Sunset (copy)', 'Sunset (copy 2)']), 'Sunset (copy 3)');
  assert.equal(core.nextCopyName('Sunset (copy 2)', ['Sunset (copy 2)']), 'Sunset (copy)');
  assert.equal(core.nextCopyName('Wave (4)', []), 'Wave (copy)');
  assert.equal(core.nextCopyName('Route 66', ['Route 66']), 'Route 66 (copy)', 'a trailing number is part of the name');
  assert.equal(core.nextCopyName('', []), 'Untitled (copy)');
});

test('titleTidy: my designs keep "(copy)" so a copy is told apart from its original', () => {
  assert.equal(core.titleTidy('Megan (copy)', 'wave', true), 'Megan (copy)');
  assert.equal(core.titleTidy('Hungary - Motionless (copy 2)', 'motionless', true), 'Hungary (copy 2)');
  assert.equal(core.titleTidy('Sunset (copy)', 'wave'), 'Sunset', 'stock: old copy suffix still dropped');
  assert.equal(core.titleTidy('Wave (2)', 'wave', true), 'Wave (2)');
});

test('canRevert: only an edited saved design, never a copy/new one or an unchanged one', () => {
  assert.equal(core.canRevert({ key: 'a', id: 'x' }, { key: 'b', id: 'x' }), true);
  assert.equal(core.canRevert({ key: 'a', id: 'x' }, { key: 'a', id: 'x' }), false, 'nothing changed');
  assert.equal(core.canRevert({ key: 'a', id: '' }, { key: 'b', id: 'y' }), false, 'copy/new made this visit: Delete covers it');
  assert.equal(core.canRevert({ key: 'a', id: 'x' }, { key: 'b', id: 'z' }), false, 'a different design');
  assert.equal(core.canRevert(null, { key: 'b', id: 'x' }), false);
});

test('sameDesign: matches on animation and colours only', () => {
  const spec = { animation: 'twinkle', colors: ['#FF0000', '#00ff00'], name: 'Mine', brightness: 200 };
  assert.ok(core.sameDesign({ animation: 'twinkle', colors: ['#ff0000', '#00FF00'], name: 'Renamed', brightness: 40 }, spec));
  assert.ok(!core.sameDesign({ animation: 'chase', colors: spec.colors }, spec));
  assert.ok(!core.sameDesign({ animation: 'twinkle', colors: ['#ff0000'] }, spec));
  assert.ok(core.sameDesign({ colors: [] }, { animation: 'motionless', colors: [] }));
  assert.ok(!core.sameDesign(null, spec));
});

test('dimOf: brightness dims both glow and core, monotonically, never to black', () => {
  assert.deepEqual(core.dimOf({ brightness: 255 }), [1, 1]);
  assert.deepEqual(core.dimOf({}), [1, 1]);
  let prev = [-1, -1];
  for (let b = 0; b <= 255; b += 5) {
    const d = core.dimOf({ brightness: b });
    assert.ok(d[0] > prev[0] && d[1] > prev[1], 'not increasing at ' + b);
    assert.ok(d[0] > 0.2 && d[1] > 0.2 && d[0] <= 1 && d[1] <= 1);
    prev = d;
  }
  assert.ok(core.dimOf({ brightness: 60 })[1] < 0.6, 'core must dim visibly for the slim preview');
});

// Live MI 12-11: "Now playing" went back to the old pattern 2 s after a confirmed play. Gemstone's
// cloud shows a change seconds late, so a reading taken after the confirmation still had the old
// pattern, and any newer reading replaced the held one.
test('applyHeld keeps a confirmed change against a newer reading the cloud has not caught up with', () => {
  const eric = { id: 'p-eric', name: 'Eric' }, cougars = { id: 'p-cougs', name: 'Cougars' };
  const mk = (readAt, pattern, on = true) => [{ id: 6, state: { on, pattern, read_at: readAt } }];
  let held = { 6: { on: true, pattern: eric, at: 100 } };
  let c = mk(102, cougars);  // newer, still the old pattern
  core.applyHeld(c, held);
  assert.equal(c[0].state.pattern.name, 'Eric');
  assert.ok(held[6], 'still held');
  c = mk(102, cougars, false);  // newer, still off (an "on" the cloud hasn't shown)
  core.applyHeld(c, held);
  assert.equal(c[0].state.on, true);
  c = mk(99, cougars);  // older: never replaces it
  core.applyHeld(c, held);
  assert.equal(c[0].state.pattern.name, 'Eric');
  c = mk(103, { id: 'p-eric', name: 'Eric' });  // the cloud caught up: the reading takes over
  core.applyHeld(c, held);
  assert.equal(held[6], undefined);
  // Someone changed it since: a reading that still disagrees after HELD_LAG replaces it.
  held = { 6: { on: true, pattern: eric, at: 100 } };
  c = mk(100 + core.HELD_LAG + 1, cougars);
  core.applyHeld(c, held);
  assert.equal(c[0].state.pattern.name, 'Cougars');
  assert.equal(held[6], undefined);
  // A held "off" is agreed with by any reading that is off.
  held = { 6: { on: false, pattern: null, at: 100 } };
  c = mk(101, cougars, false);
  core.applyHeld(c, held);
  assert.equal(held[6], undefined);
});

// Review of 0.3.0b4: a newer reading that named no pattern (on, pattern unknown) counted as agreeing
// and dropped the held pattern at once.
test('applyHeld: a reading without a pattern is not agreement; the held pattern stays until named or HELD_LAG', () => {
  const eric = { id: 'p-eric', name: 'Eric' };
  const mk = (readAt, pattern) => [{ id: 6, state: { on: true, pattern, read_at: readAt } }];
  const held = { 6: { on: true, pattern: eric, at: 100 } };
  for (const none of [null, undefined]) {
    const c = mk(105, none);
    core.applyHeld(c, held);
    assert.equal(c[0].state.pattern.name, 'Eric');
    assert.ok(held[6], 'still held');
  }
  const named = mk(106, { id: 'p-eric', name: 'Eric' });
  core.applyHeld(named, held);
  assert.equal(held[6], undefined, 'a reading naming it ends the hold');
  const h2 = { 6: { on: true, pattern: eric, at: 100 } };
  const late = mk(100 + core.HELD_LAG + 1, null);
  core.applyHeld(late, h2);
  assert.equal(h2[6], undefined, 'HELD_LAG passed: the reading stands');
  // A held pattern by name only (no id): the same.
  const h3 = { 6: { on: true, pattern: { name: 'Mine' }, at: 100 } };
  core.applyHeld(mk(101, null), h3);
  assert.ok(h3[6]);
});

// Live MI 12-11: a "Show on house" whose outcome was unknown said "Couldn't reach the lights · Try
// again", the not-sent words, inviting a second send of something that may have gone out.
test('tryFailToast: maybe sent is amber Not confirmed with no Try again; not sent is red with it', () => {
  const unk = core.tryFailToast(Object.assign(new Error('x'), { unconfirmed: true }));
  assert.equal(unk.err, 'warn');
  assert.equal(unk.retry, false);
  assert.deepEqual(unk.parts, [{ b: 'Not confirmed' }, { line: 'The lights may not have changed. Check them, then try again.' }]);
  assert.ok(!JSON.stringify(unk.parts).includes('reach'));
  const bad = core.tryFailToast(new Error('Gemstone didn\u2019t answer. Nothing was sent.'));
  assert.equal(bad.err, true);
  assert.equal(bad.retry, true);
});
test('undoOf: Back undoes each light by the hub command id of its start, never a correlation id', () => {
  const of = core.undoOf([
    { id: 'house', command_id: '28f22cb6-5e68-443d-bb49-0b40bd9e4dd6', state: 'confirmed', ok: true },
    { id: 'tub', command_id: 'c2', state: 'timed_out', unconfirmed: true },   // may have applied: undo it
    { id: 'shed', command_id: 'c3', state: 'refused' },                       // never went: nothing to undo
    { id: 'eave', command_id: 'c4', state: 'failed' },
    { id: 'porch', code: 'error', error: 'Not sent' },                         // no answer: no id
  ]);
  assert.deepEqual(of, { house: '28f22cb6-5e68-443d-bb49-0b40bd9e4dd6', tub: 'c2' });
  assert.equal(core.undoOf([{ id: 'house', state: 'refused', command_id: 'x' }]), null);
  assert.equal(core.undoOf([]), null);
  assert.equal(core.undoOf(undefined), null);
});

test('refusalOf: every light refused is the hub refusal in its own words; anything else is not one', () => {
  const words = { icon: 'info', words: 'Not changed: that value isn\u2019t allowed', tone: 'neutral', detail: '' };
  assert.deepEqual(core.refusalOf([{ id: 'house', state: 'refused', reason: 'invalid_value', text: words }]),
    { words: 'Not changed: that value isn\u2019t allowed', detail: '' });
  assert.deepEqual(core.refusalOf([{ id: 'house', state: 'refused', reason: 'invalid_value' }]),
    { words: 'Not changed', detail: '' });
  // One light refused, one not sent at all: not a refusal (the red not-sent words speak).
  assert.equal(core.refusalOf([{ id: 'house', state: 'refused', text: words }, { id: 'tub', code: 'error' }]), null);
  assert.equal(core.refusalOf([{ id: 'house', state: 'refused', text: words }, { id: 'tub', state: 'confirmed', ok: true }]), null);
  assert.equal(core.refusalOf([{ id: 'house', state: 'failed', reason: 'busy' }]), null);
  assert.equal(core.refusalOf([]), null);
  // A light a newer change replaced says nothing; the rest still speak.
  assert.deepEqual(core.refusalOf([{ id: 'house', state: 'refused', text: words },
    { id: 'tub', state: 'failed', reason: 'superseded', superseded: true }]).words, words.words);
});
test('notUndone: only a light whose undo definitely didn\u2019t go goes back to the try', () => {
  // The rows Core.command gives: one per light.
  const rows = [
    { id: 'house', state: 'dispatched', final: true, sent: true },             // Sent: keeps its result
    { id: 'tub', state: 'refused', reason: 'invalid_value' },                  // refused: still the try
    { id: 'shed', state: 'confirmed', ok: true, confirmed: true },             // Confirmed: undone
    { id: 'eave', state: 'observed', ok: true },
    { id: 'porch', state: 'timed_out', unconfirmed: true },                    // maybe: not claimed either way
    { id: 'deck', state: 'failed', reason: 'superseded', superseded: true },  // the newer command decides
    { id: 'gate', state: 'failed', reason: 'busy' },                           // not sent
    { id: 'dock', code: 'error', error: 'Not sent' },                          // never posted
  ];
  assert.deepEqual(core.notUndone(rows), ['tub', 'gate', 'dock']);
  assert.deepEqual(core.notUndone([]), []);
  assert.deepEqual(core.notUndone(undefined), []);
});test('refusedOnly: a Back whose failed lights were all refused is a refusal; any real not-sent is not', () => {
  const sent = { id: 'house', state: 'dispatched', final: true, sent: true };
  const ok = { id: 'shed', state: 'confirmed', ok: true };
  const refused = { id: 'tub', state: 'refused', reason: 'invalid_value' };
  assert.deepEqual(core.refusedOnly([sent, refused]), ['tub']);
  assert.deepEqual(core.refusedOnly([ok, refused, { id: 'eave', state: 'refused' }]), ['tub', 'eave']);
  assert.deepEqual(core.refusedOnly([refused]), ['tub']);
  assert.equal(core.refusedOnly([sent, refused, { id: 'gate', state: 'failed', reason: 'busy' }]), null);
  assert.equal(core.refusedOnly([sent, refused, { id: 'dock', code: 'error' }]), null);
  assert.equal(core.refusedOnly([sent, ok]), null);
  assert.deepEqual(core.refusedOnly([refused, { id: 'deck', state: 'failed', reason: 'superseded', superseded: true }]), ['tub']);
  assert.equal(core.refusedOnly([]), null);
});