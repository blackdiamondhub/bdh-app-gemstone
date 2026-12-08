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
      return a || { state: 'dispatched', command_id: 'c-' + body.cid };
    },
  };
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
  assert.equal(res2.results[0].error, 'Open Gemstone on the hub screen to change the lights');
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
