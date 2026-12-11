'use strict';
// Hub commands from the page (seam S5): GemstoneCore.anchor, command and summarize.

const test = require('node:test');
const assert = require('node:assert/strict');
const core = require('../../gemstone/static/gemstone/gemstone-core.js');

const CTRLS = [
  { id: 'tub', name: 'Hot Tub', connected: true, key: 'gem-tub' },
  { id: 'house', name: 'House', connected: true, key: 'gem-house' },
  { id: 'deck', name: 'Deck', connected: false, key: null },
];

function deps(answers) {
  let n = 0;
  const calls = { tickets: [], posts: [] };
  return {
    calls,
    id: () => 'id' + (++n),
    ticket: async (req) => { calls.tickets.push(req); return { ticket: 't-' + req.key }; },
    post: async (body) => {
      calls.posts.push(body);
      const a = answers[body.cid];
      if (a instanceof Error) throw a;
      return a || { state: 'observed', final: true, command_id: 'c-' + body.cid };
    },
  };
}

// A hub whose commands go dispatched -> ``final`` after ``polls`` status reads.
function pollingDeps(final, polls) {
  const d = deps({});
  const seen = [];
  d.post = async (body) => ({ state: 'dispatched', final: false, command_id: 'c-' + body.cid });
  d.status = async (id) => { seen.push(id); return seen.length >= polls ? final : { state: 'dispatched', final: false }; };
  d.sleep = async () => {};
  d.seen = seen;
  return d;
}

test('anchor: the lowest connected id, the same rule as the connector', () => {
  assert.equal(core.anchor(CTRLS), 'house');
  assert.equal(core.anchor([{ id: 'b', connected: true, key: 'k' }, { id: 'a', connected: true, key: null }]), 'b');
  assert.equal(core.anchor([{ id: 'a', connected: false, key: 'k' }]), null);
  assert.equal(core.anchor(null), null);
});

test('command: one ticket and one post per connected controller, sharing a correlation id', async () => {
  const d = deps({});
  const res = await core.command(d, CTRLS, ['house', 'tub'], 'power', (cid) => cid === 'house');
  assert.equal(res.results.length, 2);
  assert.ok(res.results.every((r) => r.ok));
  assert.deepEqual(d.calls.tickets.map((t) => [t.key, t.control, t.value]),
    [['gem-house', 'power', true], ['gem-tub', 'power', false]]);
  // The ticket is for exactly what is posted, under the same request id.
  d.calls.posts.forEach((p, i) => {
    assert.equal(p.request_id, d.calls.tickets[i].request_id);
    assert.equal(p.value, d.calls.tickets[i].value);
    assert.equal(p.correlation_id, res.correlation);
    assert.equal(p.bdh_ticket, 't-' + d.calls.tickets[i].key);
  });
});

test('command: a controller waiting to connect gets no ticket and no post', async () => {
  const d = deps({});
  const res = await core.command(d, CTRLS, ['deck', 'house'], 'power', true, 'try-1');
  assert.equal(res.correlation, 'try-1');
  assert.deepEqual(res.results.map((r) => [r.id, r.ok, r.code || null]), [['deck', false, 'not_connected'], ['house', true, null]]);
  assert.deepEqual(d.calls.tickets.map((t) => t.key), ['gem-house']);
});

test('command: refused, failed and thrown results are not ok; superseded is neither ok nor an error', async () => {
  const d = deps({
    house: { state: 'refused', reason: 'invalid_value', text: { words: 'Not changed', detail: 'Brightness is 1 to 100 %' } },
    tub: { state: 'failed', reason: 'superseded' },
  });
  const res = await core.command(d, CTRLS, ['house', 'tub'], 'brightness_pct', 40);
  assert.deepEqual(res.results.map((r) => r.ok), [false, false]);
  assert.deepEqual(res.results.map((r) => !!r.superseded), [false, true]);
  assert.equal(res.results[1].error, undefined, 'a superseded change is not an error');
  assert.equal(res.results[0].error, 'Not changed. Brightness is 1 to 100 %');
  const e = Object.assign(new Error('x'), { code: 'no_shell' });
  const res2 = await core.command(deps({ house: e }), CTRLS, ['house'], 'power', true);
  assert.equal(res2.results[0].ok, false);
  assert.equal(res2.results[0].error, 'x', 'the page words no_shell by role; core passes them on');
});

test('command: the change stays pending until the hub answers finally', async () => {
  const d = pollingDeps({ state: 'observed', final: true }, 3);
  const res = await core.command(d, CTRLS, ['house'], 'power', true);
  assert.equal(d.seen.length, 3);
  assert.deepEqual(d.seen, ['c-house', 'c-house', 'c-house']);
  assert.equal(res.results[0].ok, true);
  assert.equal(res.results[0].state, 'observed');
});

test('command: accepted or dispatched alone is not done', async () => {
  for (const state of ['accepted', 'dispatched']) {
    const d = deps({ house: { state, final: false, command_id: 'c1' } });
    const res = await core.command(d, CTRLS, ['house'], 'power', true);  // no status to poll
    assert.equal(res.results[0].ok, false, state);
  }
});

test('command: timed out is "not confirmed", its own outcome, never "didn\'t change"', async () => {
  const d = pollingDeps({ state: 'timed_out', final: true, text: { words: 'Not confirmed', detail: 'Check the lights' } }, 1);
  const res = await core.command(d, CTRLS, ['house'], 'power', true);
  const r = res.results[0];
  assert.deepEqual([r.ok, r.unconfirmed, r.error], [false, true, 'Not confirmed. Check the lights']);
  assert.deepEqual(core.summarize(res.results), { level: 'unconfirmed', text: 'Not confirmed. Check the lights.' });
});

test('command: still not final when the page stops asking is "not confirmed"', async () => {
  const d = pollingDeps({ state: 'observed', final: true }, 999);
  d.pollMs = [0, 0, 0];
  const res = await core.command(d, CTRLS, ['house'], 'power', true);
  assert.equal(d.seen.length, 3);
  assert.equal(res.results[0].unconfirmed, true);
  assert.equal(res.results[0].ok, false);
});

test('command: the page waits long enough for a schedule edit (tens of seconds)', () => {
  const total = core.POLL_MS.reduce((a, b) => a + b, 0);
  assert.ok(total >= 60000 && total <= 120000, String(total));
});

test('command: a status read that fails keeps it pending, not failed', async () => {
  const d = pollingDeps({ state: 'observed', final: true }, 3);
  const real = d.status;
  let n = 0;
  d.status = async (id) => { if (++n === 1) throw new Error('blip'); return real(id); };
  const res = await core.command(d, CTRLS, ['house'], 'power', true);
  assert.equal(res.results[0].ok, true);
});

test('command never rejects, even when the ticket fails', async () => {
  const d = deps({});
  d.ticket = async () => { throw new Error('denied'); };
  const res = await core.command(d, CTRLS, ['house'], 'power', true);
  assert.deepEqual(res.results.map((r) => [r.ok, r.error]), [[false, 'denied']]);
});

test('summarize: ok, fail with the first reason, partial names what did not change', () => {
  assert.deepEqual(core.summarize([{ ok: true }]), { level: 'ok', text: '' });
  assert.deepEqual(core.summarize([{ ok: false, error: 'Offline', name: 'House' }]), { level: 'fail', text: 'Offline' });
  assert.deepEqual(core.summarize([{ ok: true, name: 'House' }, { ok: false, error: 'Offline', name: 'Hot Tub' }]),
    { level: 'partial', text: "Hot Tub didn't change: Offline" });
  assert.deepEqual(core.summarize([{ ok: true, name: 'Deck' }, { ok: false, error: 'Offline', name: 'House' },
    { ok: false, error: 'Offline', name: 'Hot Tub' }]), { level: 'partial', text: "House and Hot Tub didn't change: Offline" });
  assert.deepEqual(core.summarize([{ ok: true, name: 'House' },
    { ok: false, unconfirmed: true, error: 'Not confirmed. Check the lights', name: 'Hot Tub' }]),
  { level: 'unconfirmed', text: 'Hot Tub: not confirmed. Check the lights.' });
});

test('names in sentences use "and", never "+"', () => {
  assert.equal(core.andList(['House']), 'House');
  assert.equal(core.andList(['House', 'Hot Tub']), 'House and Hot Tub');
  assert.equal(core.andList(['Deck', 'House', 'Hot Tub']), 'Deck, House and Hot Tub');
  const fs = require('node:fs'), path = require('node:path');
  for (const f of ['gemstone.js', 'gemstone-core.js']) {
    const src = fs.readFileSync(path.join(__dirname, '../../gemstone/static/gemstone', f), 'utf8');
    assert.ok(!/join\(' \+ '\)/.test(src), f + ' joins names with " + "');
  }
});

test('the note: exact words for admins and guests, and guests never hear about the hub', () => {
  assert.equal(core.waitNote(['Hot Tub'], true),
    'Hot Tub isn\u2019t connected to the hub yet. Connect it in Settings \u2192 Connectors.');
  assert.equal(core.waitNote(['House', 'Hot Tub'], true),
    'House and Hot Tub aren\u2019t connected to the hub yet. Connect them in Settings \u2192 Connectors.');
  assert.equal(core.waitNote(['Hot Tub'], false), 'Hot Tub can\u2019t be changed right now.');
  assert.equal(core.waitNote(['House', 'Hot Tub'], false), 'House and Hot Tub can\u2019t be changed right now.');
  assert.equal(core.waitNote([], true), '');
  for (const names of [['Hot Tub'], ['House', 'Hot Tub']]) {
    assert.ok(!/hub|Settings|Connect/i.test(core.waitNote(names, false)));
  }
  assert.equal(core.setupIdleLine('Hot Tub'), 'Hot Tub: not connected to the hub yet. Settings \u2192 Connectors.');
});

test('a light that is not connected never shows On or Off, a pattern or a dot', () => {
  const states = [undefined, {}, { on: true }, { on: false }, { on: true, pattern: { name: 'Candy cane' } }];
  for (const admin of [true, false]) {
    for (const state of states) {
      const lab = core.lightLabel({ id: 'tub', name: 'Hot Tub', connected: false, state }, admin);
      assert.equal(lab.text, admin ? 'Not connected' : 'Not available');
      assert.equal(lab.dot, null);
      assert.ok(!/\b(On|Off)\b|Candy/.test(lab.text));
    }
  }
  assert.deepEqual(core.lightLabel({ connected: true, state: { on: true, pattern: { name: 'Blue' } } }, true), { text: 'Blue', dot: 'on' });
  assert.deepEqual(core.lightLabel({ connected: true, state: { on: false } }, false), { text: 'Off', dot: 'off' });
  // Chips: dimmed, never ticked, whatever the saved selection says.
  assert.equal(core.chipClass({ connected: false, online: true }, true), 'chip-c idle');
  assert.equal(core.chipClass({ connected: true, online: true }, true), 'chip-c on');
});

test('the page uses those rules everywhere a light shows', () => {
  const fs = require('node:fs'), path = require('node:path');
  const js = fs.readFileSync(path.join(__dirname, '../../gemstone/static/gemstone/gemstone.js'), 'utf8');
  // Selection holds connected lights only, so every command, the subtitle and Create act on them alone.
  assert.match(js, /const selCtrls = \(\) => sel\.map\(ctrlById\)\.filter\(\(c\) => c && c\.connected\)/);
  assert.match(js, /const ids = live\(\)\.map\(\(c\) => c\.id\);\s*sel = sel\.filter/);
  assert.match(js, /Core\.lightLabel\(c, !!S\.admin\)/, 'insets word themselves through lightLabel');
  assert.match(js, /Core\.chipClass\(c, false\)/);
  assert.match(js, /!!\(c\.connected && c\.state && c\.state\.on\)/, 'an inset picture is drawn lit only when connected');
  assert.ok(!/\.state\.on\) \? .*'Off'/.test(js.slice(js.indexOf('function renderTonight'), js.indexOf('function renderSched'))),
    'renderTonight words On/Off itself');
  assert.match(js, /Core\.waitNote\(/);
  assert.match(js, /'Open Gemstone from the home screen\.'/);
  const plan = fs.readFileSync(path.join(__dirname, '../../gemstone/static/gemstone/plan.js'), 'utf8');
  assert.match(plan, /if \(!c\.connected\) \{[\s\S]{0,200}b\.disabled = true;[\s\S]{0,300}'Not connected'/);
  const ap = fs.readFileSync(path.join(__dirname, '../../gemstone/static/gemstone/autopilot.js'), 'utf8');
  const css = fs.readFileSync(path.join(__dirname, '../../gemstone/static/gemstone/gemstone.css'), 'utf8');
  assert.match(css, /\.gs-setwrap\{max-width:1200px;margin-left:auto;margin-right:auto\}/);
  const set = fs.readFileSync(path.join(__dirname, '../../gemstone/templates/gemstone/settings.html'), 'utf8');
  assert.ok(set.indexOf('class="gs-setwrap"') < set.indexOf('class="gs-back"'), 'the cap holds the back link and heading too');
  assert.match(ap, /if \(c\.connected === false\) \{[\s\S]{0,200}b\.disabled = true;[\s\S]{0,300}'Not connected'/);
});

test('the waiting note sits in Tonight, not beside the views in the main row', () => {
  const fs = require('node:fs');
  const html = fs.readFileSync(require('node:path').join(__dirname, '../../gemstone/templates/gemstone/index.html'), 'utf8');
  const main = html.slice(html.indexOf('<main class="gs-main">'));
  const tonight = main.slice(main.indexOf('id="v-tonight"'), main.indexOf('id="v-create"'));
  assert.ok(tonight.includes('id="gs-wait"'));
  // .gs-main is a flex row: its direct children are the overlay message, the mini bar and the views.
  const before = main.slice(0, main.indexOf('id="v-tonight"'));
  assert.ok(!before.includes('id="gs-wait"'));
});

// ---- Tonight's result pill (UX wording; the same for guests)

test('resultPill: the agreed words, and never a reason code', () => {
  assert.deepEqual(core.resultPill('accepted'), { pill: 'Sending\u2026', line: '', tone: 'busy' });
  assert.deepEqual(core.resultPill('dispatched'), { pill: 'Sent \u00b7 Waiting for the lights\u2026', line: '', tone: 'busy' });
  assert.deepEqual(core.resultPill('seen', 'Playing Warm white'), { pill: 'Playing Warm white', line: '', tone: 'ok' });
  assert.deepEqual(core.resultPill('seen', core.seenWords(false)), { pill: 'Lights off', line: '', tone: 'ok' });
  assert.deepEqual(core.resultPill('unconfirmed'),
    { pill: 'Not confirmed', line: 'The lights may not have changed. Check them, then try again.', tone: 'warn' });
  assert.deepEqual(core.resultPill('notsent'), { pill: 'Not sent', line: 'Try again.', tone: 'err' });
  // UX B1: Gemstone's acknowledgment is outlined and says who (with the time on the wall); a final Sent is
  // neutral and says to check.
  assert.deepEqual(core.resultPill('confirmed', 'Playing Sunset', '6:11 PM'),
    { pill: 'Playing Sunset', line: 'Confirmed by Gemstone Lights \u00b7 6:11 PM', tone: 'conf' });
  assert.deepEqual(core.resultPill('confirmed', 'Playing Sunset'),
    { pill: 'Playing Sunset', line: 'Confirmed by Gemstone Lights', tone: 'conf' });
  assert.deepEqual(core.resultPill('sent'), { pill: 'Sent', line: 'Check the lights to be sure.', tone: 'sent' });
  for (const phase of ['accepted', 'dispatched', 'unconfirmed', 'notsent', 'connector_changed', undefined]) {
    const r = core.resultPill(phase);
    assert.ok(!/_/.test(r.pill + r.line), 'no reason codes on screen: ' + phase);
  }
  // Amber and red stay 10 s (or until the next action); pending ones until final.
  assert.equal(core.PILL_MS.warn, 10000);
  assert.equal(core.PILL_MS.err, 10000);
  assert.equal(core.PILL_MS.busy, undefined);
});

test('resultPhase: the worst outcome, red over amber over green', () => {
  assert.equal(core.resultPhase([{ ok: true }, { ok: true }]), 'seen');
  assert.equal(core.resultPhase([{ ok: true }, { ok: false, unconfirmed: true }]), 'unconfirmed');
  assert.equal(core.resultPhase([{ ok: false, unconfirmed: true }, { ok: false }]), 'notsent');
  assert.equal(core.resultPhase([{ ok: false }, { ok: false, unconfirmed: true }, { ok: true }]), 'notsent');
  assert.equal(core.resultPhase([{ ok: true }, { ok: false }]), 'notsent');
  assert.equal(core.resultPhase([]), 'notsent');
  assert.equal(core.pendingPhase('accepted'), 'accepted');
  assert.equal(core.pendingPhase('dispatched'), 'dispatched');
});

test('resultFor: partial results name which lights did what, in the agreed words', () => {
  const H = (o) => Object.assign({ name: 'House' }, o), T = (o) => Object.assign({ name: 'Hot Tub' }, o);
  const seen = { ok: true, state: 'observed' }, unk = { ok: false, unconfirmed: true }, bad = { ok: false };
  // Every light the same: the plain pill.
  assert.deepEqual(core.resultFor([H(seen), T(seen)], 'Lights off'), { pill: 'Lights off', line: '', tone: 'ok' });
  assert.deepEqual(core.resultFor([H(unk), T(unk)]), core.resultPill('unconfirmed'));
  assert.deepEqual(core.resultFor([H(bad), T(bad)]), core.resultPill('notsent'));
  assert.deepEqual(core.resultFor([H(bad)]), core.resultPill('notsent'));
  // Some lights weren't sent: red, and which.
  assert.deepEqual(core.resultFor([H(seen), T(bad)]),
    { pill: 'Not sent', line: 'Changed on House. Couldn\u2019t send to Hot Tub. Try again.', tone: 'err' });
  // Some weren't confirmed: amber, and which.
  assert.deepEqual(core.resultFor([H(seen), T(unk)]),
    { pill: 'Not confirmed', line: 'Changed on House. Hot Tub may not have changed.', tone: 'warn' });
  // Both kinds: red wins, the line says both.
  assert.deepEqual(core.resultFor([H(unk), T(bad)]),
    { pill: 'Not sent', line: 'House may not have changed. Couldn\u2019t send to Hot Tub. Try again.', tone: 'err' });
  const three = [H(seen), T(seen), { name: 'Garage', ok: false }];
  assert.equal(core.resultFor(three).line, 'Changed on House and Hot Tub. Couldn\u2019t send to Garage. Try again.');
  for (const r of [core.resultFor([H(seen), T(bad)]), core.resultFor([H(unk), T(bad)])]) {
    assert.ok(!/_/.test(r.pill + r.line), 'no reason codes on screen');
    assert.ok(!/\+/.test(r.line), 'and, not +');
  }
});

test('statusLine: the hero never says a pattern plays on a light showing another one', () => {
  const L = (name, on, pid) => ({ name, state: { on, pattern: pid ? { id: pid, name: pid === 'w' ? 'Warm white' : 'Blue' } : null } });
  assert.equal(core.statusLine([L('House', true, 'w'), L('Hot Tub', true, 'w')]), 'Playing on House and Hot Tub');
  assert.equal(core.statusLine([L('House', true, 'w'), L('Hot Tub', true, 'b')]), 'Warm white on House \u00b7 Blue on Hot Tub');
  assert.equal(core.statusLine([L('House', true, 'w'), L('Hot Tub', false, 'b')]), 'Playing on House \u00b7 Hot Tub off');
  assert.equal(core.statusLine([L('House', false, 'w'), L('Hot Tub', false, 'b')]), 'Off \u00b7 House and Hot Tub');
  assert.equal(core.statusLine([]), '');
  // The big line agrees: one pattern only when every lit light plays it, never "off" while one is on.
  assert.equal(core.heroName([L('House', true, 'w'), L('Hot Tub', true, 'w')]), 'Warm white');
  assert.equal(core.heroName([L('House', true, 'w'), L('Hot Tub', true, 'b')]), 'Lights on');
  assert.equal(core.heroName([L('House', false, 'w'), L('Hot Tub', true, 'b')]), 'Blue');
  assert.equal(core.heroName([L('House', false, 'w'), L('Hot Tub', false, 'b')]), 'Lights off');
  // Whatever the mix, every light that's on is named next to its own pattern or under one shared one.
  const mix = [L('House', true, 'w'), L('Hot Tub', true, 'b'), L('Garage', true, 'w'), L('Deck', false, 'b')];
  assert.equal(core.statusLine(mix), 'Warm white on House and Garage \u00b7 Blue on Hot Tub \u00b7 Deck off');
});

test('command reports each pending state on the way to the final one', async () => {
  const d = deps({});
  const states = [];
  let n = 0;
  d.post = async (body) => ({ state: 'accepted', final: false, command_id: 'c-' + body.cid });
  d.status = async () => (++n < 2 ? { state: 'dispatched', final: false } : { state: 'observed', final: true });
  d.sleep = async () => {};
  d.onState = (s) => states.push(s);
  const res = await core.command(d, CTRLS, ['house'], 'power', false);
  assert.deepEqual(states, ['accepted', 'dispatched']);
  assert.equal(core.resultPhase(res.results), 'seen');
});

test('the page: the hero shows only what was seen; the switch and slider stay where they were put', () => {
  const fs = require('node:fs'), path = require('node:path');
  const js = fs.readFileSync(path.join(__dirname, '../../gemstone/static/gemstone/gemstone.js'), 'utf8');
  const html = fs.readFileSync(path.join(__dirname, '../../gemstone/templates/gemstone/index.html'), 'utf8');
  assert.match(html, /<div class="t-res" id="t-res" role="status"/);
  // Play and on/off say it in the pill, not a toast.
  assert.ok(!/toast\(\[('Playing '|on \? 'Turning on ')/.test(js));
  const send = js.slice(js.indexOf('async function sendWant'), js.indexOf('async function play('));
  // A light's state changes only once the hub saw that light change, or Gemstone confirmed it (final;
  // UX B2), and only that light's.
  assert.match(send, /const done = wt === wantTok \? res\.results\.filter\(\(x\) => x\.state === 'observed' \|\| x\.state === 'confirmed'\) : \[\];/);
  assert.match(send, /if \(!seenIds\.has\(String\(c\.id\)\)\) return;/);
  assert.equal((send.match(/c\.state =/g) || []).length, 1);
  assert.match(send, /Core\.resultFor\(res\.results,/);
  // The hero reads the seen state; the switch reads the wanted one.
  const hero = js.slice(js.indexOf('function shown('), js.indexOf('const playPattern'));
  assert.ok(!/wantOf|W\b/.test(hero), 'the hero never shows the wanted state');
  assert.match(js, /function renderLights\(\) \{\s*const on = wantOn\(\), busy = !!W;/);
  // The brightness slider never moves back on its own.
  const bright = js.slice(js.indexOf('const commitBright'), js.indexOf('// ------------------------------------------------------------ create'));
  assert.ok(!/old\.forEach|setSlider/.test(bright));
  // Outside the hub's page, a guest is told where to open it, without the word "hub".
  const guest = js.match(/: '(Open Gemstone from the home screen\.)'\)/);
  assert.ok(guest && !/hub/i.test(guest[1]));
});

test('progress never goes back from sent to sending', () => {
  const at = core.progress();
  assert.equal(at('accepted'), 'accepted');
  assert.equal(at('dispatched'), 'dispatched');
  assert.equal(at('accepted'), 'dispatched');
});

test('command posts every light before waiting on any: a slow answer holds nothing back', async () => {
  const d = deps({});
  const order = [];
  let release;
  const gate = new Promise((r) => { release = r; });
  d.post = async (body) => { order.push('post ' + body.cid); return { state: 'accepted', final: false, command_id: 'c-' + body.cid }; };
  d.status = async (id) => {
    order.push('status ' + id);
    if (id === 'c-house') await gate; // the first light's answer is slow
    return { state: 'observed', final: true };
  };
  d.sleep = async () => {};
  const done = core.command(d, CTRLS, ['house', 'tub'], 'power', false);
  await new Promise((r) => setTimeout(r, 10));
  // House's answer hasn't come yet, and the tub was posted and answered anyway.
  assert.deepEqual(order.filter((o) => o.startsWith('post')), ['post house', 'post tub']);
  assert.ok(order.includes('status c-tub'));
  release();
  const res = await done;
  assert.deepEqual(res.results.map((r) => [r.id, r.ok]), [['house', true], ['tub', true]]);
});

// -- SDK 0.67 terminal results (plan-delta-h2 §13.7 app-page gate) ---------------------------------------

test('confirmed: the poller stops at once and the change is done (every class-C action)', async () => {
  for (const control of ['gemstone_play', 'gemstone_preview', 'gemstone_undo', 'gemstone_keep_on',
    'gemstone_dark_tonight', 'gemstone_tonight', 'gemstone_autopilot', 'gemstone_timer_edit']) {
    // ``final`` left out on purpose: the state alone ends the wait (negative control: drop 'confirmed'
    // from FINAL and this keeps polling until the time is up).
    const d = pollingDeps({ state: 'confirmed' }, 1);
    const res = await core.command(d, CTRLS, ['house'], control, {});
    assert.equal(d.seen.length, 1, control);
    const r = res.results[0];
    assert.deepEqual([r.ok, r.sent, r.unconfirmed, r.state], [true, false, false, 'confirmed'], control);
    assert.deepEqual(core.summarize(res.results), { level: 'ok', text: '' });
    assert.equal(core.resultPhase(res.results), 'confirmed');
    assert.equal(core.resultFor(res.results, 'Playing Sunset').tone, 'conf');
  }
});

test('confirmed straight from the post needs no polling', async () => {
  const d = deps({ house: { state: 'confirmed', final: true, command_id: 'c1' } });
  let polled = 0;
  d.status = async () => { polled += 1; return { state: 'confirmed', final: true }; };
  const res = await core.command(d, CTRLS, ['house'], 'gemstone_play', { pattern: 'p' });
  assert.equal(polled, 0);
  assert.equal(res.results[0].ok, true);
});

test('a final dispatched reads "Sent": final, not an error, and visibly not the pending pill', async () => {
  const d = pollingDeps({ state: 'dispatched', final: true, text: { words: 'Sent', detail: '' } }, 2);
  const res = await core.command(d, CTRLS, ['house'], 'gemstone_tonight', {});
  const r = res.results[0];
  assert.equal(d.seen.length, 2, 'stops on final: true');
  assert.deepEqual([r.ok, r.sent, r.unconfirmed, r.error], [false, true, false, undefined]);
  assert.deepEqual(core.summarize(res.results), { level: 'sent', text: 'Sent. Check the lights to be sure.' });
  assert.equal(core.resultPhase(res.results), 'sent');
  const done = core.resultFor(res.results), waiting = core.resultPill('dispatched'), sending = core.resultPill('accepted');
  assert.deepEqual(done, { pill: 'Sent', line: 'Check the lights to be sure.', tone: 'sent' });
  // Visibly different from both pending pills: other words, and not the spinner's tone.
  for (const p of [waiting, sending]) {
    assert.notEqual(done.pill, p.pill);
    assert.notEqual(done.tone, p.tone);
    assert.equal(p.tone, 'busy');
  }
  assert.ok(core.PILL_MS.sent > 0, 'a final pill clears itself; a pending one stays');
  assert.equal(core.PILL_MS.busy, undefined);
});

test('a pending dispatched is never treated as the final "Sent"', async () => {
  const d = deps({ house: { state: 'dispatched', final: false, command_id: 'c1' } });
  const res = await core.command(d, CTRLS, ['house'], 'gemstone_tonight', {});  // no status: stays pending
  assert.equal(res.results[0].sent, false);
  assert.notEqual(core.resultPhase(res.results), 'sent');
});

test('mixed: one light confirmed and one only sent names both, amber/red never', () => {
  const H = { name: 'House', ok: true, state: 'confirmed' }, T = { name: 'Hot Tub', ok: false, sent: true };
  assert.deepEqual(core.resultFor([H, T]), { pill: 'Sent', line: 'Changed on House. Sent to Hot Tub.', tone: 'sent' });
  assert.deepEqual(core.summarize([H, T]), { level: 'sent', text: 'Sent. Check the lights to be sure.' });
  const bad = { name: 'Deck', ok: false };
  assert.equal(core.resultPhase([H, T, bad]), 'notsent');
});

test('power and brightness still need the lights: observed is done, a bare final dispatched is only sent', async () => {
  const seen = await core.command(pollingDeps({ state: 'observed', final: true }, 1), CTRLS, ['house'], 'power', true);
  assert.equal(seen.results[0].ok, true);
  const sent = await core.command(pollingDeps({ state: 'dispatched', final: true }, 1), CTRLS, ['house'], 'power', true);
  assert.equal(sent.results[0].ok, false);
});

test('the page: confirmed is outlined green, Sent neutral grey, observed solid; plan.js never says saved on Sent', () => {
  const fs = require('node:fs'), path = require('node:path');
  const css = fs.readFileSync(path.join(__dirname, '../../gemstone/static/gemstone/gemstone.css'), 'utf8');
  const rule = (sel) => { const m = css.match(new RegExp(sel.replace(/[.:]/g, '\\$&') + '\\{([^}]*)\\}')); return m ? m[1] : ''; };
  // Observed: the solid green fill. Confirmed: no fill, a green outline and an outlined check.
  assert.match(rule('.gs .t-res.ok b'), /background:rgba\(31,140,66,\.92\)/);
  assert.ok(!/rgba\(31,140,66/.test(rule('.gs .t-res.conf b')), 'confirmed is never the observed fill');
  assert.match(rule('.gs .t-res.conf b'), /box-shadow:inset 0 0 0 2px #2fb35a/);
  assert.match(rule('.gs .t-res.conf b:before'), /content:"\\2713"/);
  assert.match(rule('.gs .t-res.conf b:before'), /box-shadow:inset/);
  // Sent: neutral grey with an info mark, never green.
  assert.ok(!/(31,140,66|2fb35a|5fd38a)/.test(rule('.gs .t-res.sent b') + rule('.gs .t-res.sent b:before')));
  assert.match(rule('.gs .t-res.sent b:before'), /content:"i"/);
  assert.ok(!/animation/.test(rule('.gs .t-res.sent b:before') + rule('.gs .t-res.conf b:before')), 'no spinner on a final pill');
  const plan = fs.readFileSync(path.join(__dirname, '../../gemstone/static/gemstone/plan.js'), 'utf8');
  assert.match(plan, /toast\(r\.sent \? window\.GemstoneCore\.SENT_TEXT : r\.final \? DONE\[value\.op\]/);
  const js = fs.readFileSync(path.join(__dirname, '../../gemstone/static/gemstone/gemstone.js'), 'utf8');
  assert.match(js, /if \(sum\.level === 'sent'\) toast\(sum\.text, false\);/);
});// -- reviewer r1 #4: every light refused because control is paused --------------------------------------

test('paused: the hub\'s P1 words (guest or admin), never "Try again."', () => {
  const P = (name, detail) => ({ name, ok: false, state: 'refused', reason: 'paused', text: { words: 'Not sent', detail } });
  const guest = 'Control is paused for now. Try again later.', admin = 'Control is paused for maintenance.';
  assert.deepEqual(core.resultFor([P('House', guest), P('Hot Tub', guest)]), { pill: 'Not sent', line: guest, tone: 'err' });
  assert.deepEqual(core.resultFor([P('House', admin)]), { pill: 'Not sent', line: admin, tone: 'err' });
  // No hub text: the guest-safe words.
  assert.equal(core.resultFor([P('House', '')]).line, core.PAUSED_LINE);
  assert.equal(core.PAUSED_LINE, guest);
  // Negative control: a mix with another refusal keeps the per-light line.
  const other = { name: 'Hot Tub', ok: false, reason: 'not_bound' };
  assert.equal(core.resultFor([P('House', guest), other]).line, 'Try again.');
  assert.equal(core.resultFor([P('House', guest), { name: 'Hot Tub', ok: true, state: 'observed' }]).line,
    'Changed on Hot Tub. Couldn\u2019t send to House. Try again.');
});

// -- UX B2: the hero holds a confirmed change until a later reading -----------------------------------

test('applyHeld: a confirmed change stays on the hero until a reading taken after it', () => {
  const pat = { id: 'p-sun', name: 'Sunset' };
  const held = { house: { on: true, pattern: pat, at: 100 } };
  // A cached read from before the confirmation (read_at 90): the confirmed pattern stays, and so does the hold.
  const older = [{ id: 'house', state: { on: false, pattern: null, read_at: 90 } }, { id: 'tub', state: { on: false, read_at: 90 } }];
  core.applyHeld(older, held);
  assert.deepEqual([older[0].state.on, older[0].state.pattern], [true, pat]);
  assert.deepEqual([older[1].state.on], [false], 'only the confirmed light');
  assert.ok(held.house);
  // A reading after it that still disagrees (read_at 110) may be the cloud catching up: the hold stays.
  const lagging = [{ id: 'house', state: { on: false, pattern: null, read_at: 110 } }];
  core.applyHeld(lagging, held);
  assert.equal(lagging[0].state.on, true);
  assert.ok(held.house);
  // One HELD_LAG after it that still disagrees says what the lights do now, and the hold is gone.
  const newer = [{ id: 'house', state: { on: false, pattern: null, read_at: 100 + core.HELD_LAG + 10 } }];
  core.applyHeld(newer, held);
  assert.equal(newer[0].state.on, false);
  assert.equal(held.house, undefined);
});

test('the page: confirmed updates the hero and holds it; Autopilot and undo keep a final Sent', () => {
  const fs = require('node:fs'), path = require('node:path');
  const js = fs.readFileSync(path.join(__dirname, '../../gemstone/static/gemstone/gemstone.js'), 'utf8');
  const auto = fs.readFileSync(path.join(__dirname, '../../gemstone/static/gemstone/autopilot.js'), 'utf8');
  assert.match(js, /if \(row\.confirmed\) HELD\[String\(c\.id\)\] = /);
  assert.match(js, /Core\.applyHeld\(s\.controllers, HELD\);\s*S = s;/);
  assert.match(auto, /if \(msg && !\(res && \(res\.sent \|\| res\.superseded\)\)\) toast\(msg\);/);
  // "The house is back" only when the undo came back ok; Sent says Sent; anything else always says so.
  assert.match(js, /outcome = r\.level === 'ok' \? 'back' : r\.level === 'sent' \? 'sent'\s+: r\.level === 'superseded' \? null : 'not_sent';/);
  assert.match(js, /else if \(told && outcome === 'sent'\) \{/);
});
