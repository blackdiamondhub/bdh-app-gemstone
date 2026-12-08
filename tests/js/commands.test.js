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

test('command: refused, failed and thrown results are not ok; superseded is', async () => {
  const d = deps({
    house: { state: 'refused', reason: 'invalid_value', text: { words: 'Not changed', detail: 'Brightness is 1 to 100 %' } },
    tub: { state: 'failed', reason: 'superseded' },
  });
  const res = await core.command(d, CTRLS, ['house', 'tub'], 'brightness_pct', 40);
  assert.deepEqual(res.results.map((r) => r.ok), [false, true]);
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
