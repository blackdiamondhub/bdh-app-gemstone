/* Gemstone Lights — pure helpers shared by the UI and its Node tests (tests/js). No DOM. */
(function (root) {
  'use strict';

  // Scale and offset that show every point (photo coordinates, 0..1 of the
  // picture's width/height) inside a boxW×boxH box. The points' bounding box,
  // padded by ``pad`` of its larger side, is fitted whole (contain) and centred;
  // the rest of the box is letterboxed. ``aspect`` is the picture's width/height.
  // Returns { s, pw, ph, ox, oy }: the picture is drawn pw×ph at (ox, oy).
  function fitBox(points, aspect, boxW, boxH, pad) {
    const A = aspect > 0 ? aspect : 2;
    pad = pad == null ? 0.08 : pad;
    let x0 = Infinity, y0 = Infinity, x1 = -Infinity, y1 = -Infinity;
    (points || []).forEach((p) => {
      x0 = Math.min(x0, p[0]); x1 = Math.max(x1, p[0]);
      y0 = Math.min(y0, p[1]); y1 = Math.max(y1, p[1]);
    });
    if (!(x1 >= x0)) { x0 = 0; x1 = 1; y0 = 0; y1 = 1; pad = 0; }
    // Bounding box in units of the picture's height.
    const bw = (x1 - x0) * A, bh = y1 - y0;
    const m = pad * Math.max(bw, bh, 0.05);
    const s = Math.min(boxW / (bw + 2 * m), boxH / (bh + 2 * m));
    const pw = A * s, ph = s;
    const ox = boxW / 2 - ((x0 + x1) / 2) * pw;
    const oy = boxH / 2 - ((y0 + y1) / 2) * ph;
    return { s, pw, ph, ox, oy };
  }

  // Off times offered in the Schedule popover ("HH:MM", in night order).
  // Guests: strictly after tonight's on time (or the fallback without a sunset)
  // and no later than GUEST_LAST. Admins: any quarter hour from 17:00 to 03:00.
  const GUEST_LAST = '22:00', NIGHT_ENDS = '06:00';
  const nightMin = (t) => { const [hh, mm] = t.split(':').map(Number); return hh * 60 + mm + (t < NIGHT_ENDS ? 1440 : 0); };
  const guestAfter = (sc, fallback) => sc.on_at || fallback || '17:00';
  function guestOk(sc, t, fallback) {
    return nightMin(t) > nightMin(guestAfter(sc, fallback)) && nightMin(t) <= nightMin(GUEST_LAST);
  }
  function offTimeOptions(sc, o) {
    o = o || {};
    const admin = !!o.admin, out = [], last = admin ? 27 * 60 : 22 * 60;
    for (let m = 17 * 60; m <= last; m += 15) {
      const t = String(Math.floor(m / 60) % 24).padStart(2, '0') + ':' + String(m % 60).padStart(2, '0');
      if (admin || guestOk(sc, t, o.guestFallback)) out.push(t);
    }
    // An admin's later off time stays selectable for guests, as long as it's after the on time.
    if (sc.off_time && !out.includes(sc.off_time)
        && (admin || nightMin(sc.off_time) > nightMin(guestAfter(sc, o.guestFallback)))) out.push(sc.off_time);
    const key = (t) => (t < NIGHT_ENDS ? '1' : '0') + t;
    return out.sort((x, y) => (key(x) < key(y) ? -1 : 1));
  }

  // Whether the Tonight hero has scrolled out from under the pinned bar: the same
  // test as the IntersectionObserver (root shrunk by ``top`` px at the top).
  function heroHidden(hero, rootRect, top) {
    if (!hero || !rootRect || !(hero.height > 0) || !(rootRect.height > 0)) return false;
    return hero.bottom <= rootRect.top + top || hero.top >= rootRect.bottom;
  }

  // ---------------------------------------------------------- pattern drawing
  const mod = (a, n) => ((a % n) + n) % n;
  function rnd(i) { const x = Math.sin(i * 12.9898) * 43758.5453; return x - Math.floor(x); }
  const MODES = {
    motionless: 'solid', starry: 'twinkle', glitter: 'twinkle', flicker: 'twinkle', glitch: 'twinkle',
    chase: 'chase', marquee: 'chase', pacman: 'chase', ghost: 'chase', pyramid_chase: 'chase',
    wave: 'wave', gradient_wave: 'wave', sway: 'wave', pulse: 'pulse', multipulse: 'pulse', tremor: 'pulse',
    fade: 'fade', isofade: 'isofade', smooth: 'smooth', fireworks: 'fireworks', accent: 'accent',
  };
  const STILL = new Set(['motionless', 'starry', 'fade', 'pulse', 'flicker', 'glitter', 'accent']);
  // A design's lengths (from the cloud's extraParameters), with the controller's defaults.
  const pint = (v, d) => { const x = Math.round(Number(v)); return v != null && x >= 0 && x <= 200 ? x : d; };
  function lengths(p) {
    const q = p.params || {};
    switch (MODES[p.animation]) {
      case 'accent': case 'isofade':
        return { on: Math.max(1, pint(q.on, 1)), off: pint(q.off, p.animation === 'accent' ? 3 : 0) };
      case 'smooth': return { on: Math.max(1, pint(q.length, 10)), off: pint(q.spacing, 0) };
      case 'solid': return { on: Math.max(1, pint(q.length, 1)), off: 0 };
      default: return null;
    }
  }
  // An unlit LED: the design's background colour, or dark.
  const OFF = (p) => (p.background ? [p.background, 1] : ['#000000', 0]);
  // A dimmed LED in modes that dim rather than switch off: the background replaces the dim.
  const dim = (p, c, a) => (p.background ? [p.background, 1] : [c, a]);
  // Colour and brightness (0..1) of LED ``i`` for pattern ``p`` at time ``t`` seconds.
  function colAt(i, p, t) {
    const cs = p.colors && p.colors.length ? p.colors : ['#fff1e0'];
    const n = cs.length;
    const T = t * (0.25 + 1.5 * ((p.speed == null ? 128 : p.speed) / 255)) * (p.direction === 1 ? -1 : 1);
    switch (MODES[p.animation] || 'flow') {
      case 'solid': return [cs[Math.floor(i / lengths(p).on) % n], 1];
      case 'accent': {
        const L = lengths(p), g = L.on + L.off;
        return mod(i, g) < L.on ? [cs[Math.floor(i / g) % n], 1] : OFF(p);
      }
      case 'isofade': {
        const L = lengths(p), g = L.on + L.off;
        if (mod(i, g) >= L.on) return OFF(p);
        return [cs[mod(Math.floor(i / g) + Math.floor(Math.abs(T) / 1.5), n)], 0.55 + 0.45 * Math.abs(Math.sin(Math.abs(T) * 2.1))];
      }
      case 'smooth': {
        const L = lengths(p), g = L.on + L.off, x = i - T * 8;
        return mod(x, g) < L.on ? [cs[mod(Math.floor(x / g), n)], 1] : OFF(p);
      }
      case 'twinkle': return rnd(i * 7 + Math.floor(Math.abs(T) * 3)) > 0.72 ? [cs[i % n], 1] : dim(p, cs[i % n], 0.22);
      case 'chase': { const s = Math.floor(T * 6), c = cs[mod(Math.floor((i - s) / 4), n)]; return mod(i - s, 8) < 5 ? [c, 1] : dim(p, c, 0.06); }
      case 'wave': return [cs[mod(Math.floor((i / 9 - T * 2) / Math.PI), n)], 0.2 + 0.8 * (Math.sin(i / 9 - T * 2) + 1) / 2];
      case 'pulse': return [cs[Math.floor(i / 12) % n], 0.25 + 0.75 * (Math.sin(Math.abs(T) * 2.5 + i / 40) + 1) / 2];
      case 'fade': return [cs[mod(Math.floor(i / 50) + Math.floor(Math.abs(T) / 1.5), n)], 0.55 + 0.45 * Math.abs(Math.sin(Math.abs(T) * 2.1))];
      case 'fireworks': {
        const b = Math.floor(i / 40), ph = mod(Math.abs(T) * 0.8 + rnd(b) * 3, 3), d = Math.abs((i % 40) - 20);
        return ph < 1 && d < ph * 20 ? [cs[b % n], 1 - ph * 0.7] : dim(p, cs[b % n], 0.05);
      }
      default: return [cs[mod(Math.floor((i - T * 8) / 20), n)], 1];
    }
  }
  // LEDs per colour band in colAt, by mode.
  const BAND = { chase: 4, wave: 9 * Math.PI, pulse: 12, fade: 50, fireworks: 40, flow: 20 };
  // The LED index that dot ``j`` of an ``n``-dot strip preview samples. The dots
  // span exactly one cycle of the pattern's colours, closer together than a band,
  // so every colour shows (a 3-colour motionless strip was all red at j*3 spacing).
  // Spaced designs (accent, isofade) sample LED by LED so the gaps show.
  function stripIndex(j, p, n) {
    n = n || 13;
    const mode = MODES[p.animation] || 'flow';
    if (mode === 'twinkle' || mode === 'accent' || mode === 'isofade') return j;
    const k = Math.max(1, (p.colors && p.colors.length) || 1);
    if (mode === 'solid') {
      const L = lengths(p).on;
      return L === 1 ? j : Math.floor((j + 0.5) * k * L / n);
    }
    if (mode === 'smooth') { const L = lengths(p); return Math.floor((j + 0.5) * (L.on + L.off) * k / n); }
    const band = BAND[mode];
    if (mode === 'fireworks') return Math.floor((j + 0.5) * k / n) * band + band / 2;
    return Math.floor((j + 0.5) * band * k / n);
  }
  // A card title without the animation it already shows as a label or an old copy suffix:
  // "Hungary - Motionless (copy)" -> "Hungary", "Motionless - Canucks" -> "Canucks".
  // "Untitled (n)" keeps its number: it's the only thing telling those designs apart.
  // ``mine`` (saved here, not stock) keeps "(copy)" / "(copy n)": it tells a copy from its original.
  const ALIASES = { motionless: ['motionless', 'solid', 'static', 'still'] };
  function titleTidy(name, animation, mine) {
    const full = String(name || '').trim();
    if (!full) return 'Untitled';
    const anim = String(animation || 'motionless').toLowerCase();
    const words = new Set([anim, anim.replace(/_/g, ' '), anim.replace(/_/g, '-')].concat(ALIASES[anim] || []));
    const copy = (mine ? / \((copy(?: \d+)?)\)$/i : / \((copy|\d+)\)$/i).exec(full);
    let core = copy ? full.slice(0, copy.index).trim() : full;
    for (const w of words) {
      const esc = w.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const suffix = new RegExp('\\s*[-–—:|]\\s*' + esc + '$', 'i');
      const prefix = new RegExp('^' + esc + '\\s*[-–—:|]\\s*', 'i');
      const next = core.replace(suffix, '').replace(prefix, '').trim();
      if (next) core = next;
    }
    return core + (copy && (mine || /^untitled$/i.test(core)) ? copy[0] : '');
  }

  // Patterns in the order a group shows them: most played here (then most
  // recently), then most downloaded, then the order they came in.
  function orderGroup(pats, plays) {
    plays = plays || {};
    return (pats || []).map((p, i) => ({ p, i, pl: plays[p.id] || {} }))
      .sort((a, b) => ((b.pl.n || 0) - (a.pl.n || 0))
        || String(b.pl.at || '').localeCompare(String(a.pl.at || ''))
        || ((b.p.downloads || 0) - (a.p.downloads || 0))
        || (a.i - b.i))
      .map((x) => x.p);
  }
  const GROUP_PAGE = 18;

  // A new design's name: "Untitled", or "Untitled (n)" with the first free n.
  function nextUntitled(names) {
    const taken = new Set((names || []).map((n) => String(n || '').trim().toLowerCase()));
    if (!taken.has('untitled')) return 'Untitled';
    for (let i = 1; ; i++) if (!taken.has('untitled (' + i + ')')) return 'Untitled (' + i + ')';
  }

  // The name for a copy of ``name``: "Sunset" -> "Sunset (copy)", then "Sunset (copy 2)"... (first
  // free, ignoring case). A copy of a copy, or an old "Sunset (1)", counts from "Sunset".
  function nextCopyName(name, names) {
    let base = String(name || '').trim().replace(/\s*\((copy(?: \d+)?|\d+)\)$/i, '').trim();
    if (!base) base = 'Untitled';
    const taken = new Set((names || []).map((n) => String(n || '').trim().toLowerCase()));
    if (!taken.has((base + ' (copy)').toLowerCase())) return base + ' (copy)';
    for (let i = 2; ; i++) if (!taken.has((base + ' (copy ' + i + ')').toLowerCase())) return base + ' (copy ' + i + ')';
  }

  // Whether Create's "Discard changes" can put back the saved design it opened. ``orig`` is the
  // snapshot taken when Create opened ({key, id}), ``now`` the current {key, id}; ``key`` is the
  // design + folder as a string. A copy or new design made this visit has no saved original
  // (orig.id is ''), so Delete covers it instead.
  function canRevert(orig, now) {
    return !!(orig && now && orig.id && now.id === orig.id && now.key !== orig.key);
  }

  // Whether the lights' pattern is still the design pushed from Create, or someone changed it.
  // Name and brightness are ignored: the cloud may rename it and brightness is a live slider.
  function sameDesign(pattern, spec) {
    if (!pattern || !spec) return false;
    const pc = pattern.colors || [], sc = spec.colors || [];
    const prm = (x) => JSON.stringify(Object.keys((x && x.params) || {}).sort().map((k) => [k, x.params[k]]));
    return (pattern.animation || 'motionless') === (spec.animation || 'motionless')
      && pc.length === sc.length && pc.every((c, i) => sameColor(c, sc[i]))
      && (!spec.background || sameColor(pattern.background, spec.background))
      && (!spec.params || prm(pattern) === prm(spec));
  }

  // The device colour (gamma-corrected RGB, as service.hex_to_int) a screen colour is sent as.
  const LED_GAMMA = 2.8;
  function toDevice(hex) {
    const m = /^#?([0-9a-f]{6})$/i.exec(String(hex || ''));
    if (!m) return null;
    const v = parseInt(m[1], 16), rgb = [(v >> 16) & 255, (v >> 8) & 255, v & 255], top = Math.max(...rgb);
    return top ? rgb.map((c) => Math.round(top * Math.pow(c / top, LED_GAMMA))) : rgb;
  }
  // Whether two screen colours drive the lights the same (the cloud hands back the
  // device colour, so an edited colour comes back as a nearby shade).
  function sameColor(a, b) {
    if (String(a || '').toLowerCase() === String(b || '').toLowerCase()) return true;
    const x = toDevice(a), y = toDevice(b);
    return !!(x && y) && x.every((c, i) => Math.abs(c - y[i]) <= 2);
  }
  // How a pattern's brightness dims a drawn light: [glow, core] alpha factors.
  // Full brightness is [1, 1]; the core dims too so small previews show the change.
  function dimOf(p) {
    const b = Math.max(0, Math.min(1, ((p && p.brightness != null) ? p.brightness : 255) / 255));
    return [0.35 + 0.65 * b, 0.3 + 0.7 * b];
  }

  // ------------------------------------------------------------ hub commands
  // Changing the lights is a hub command per controller (seam S5): the page asks the hub
  // shell for a ticket for exactly {key, control, value}, then posts it to its backend,
  // which submits the command. ``deps`` = { ticket(req) -> Promise<{ticket}>,
  // post(body) -> Promise<result>, id() -> string } so Node tests can drive it.

  // The connected controller with the lowest id: account-wide changes (tonight's window,
  // Autopilot, schedules) go to it alone, so one change is one command.
  function anchor(ctrls) {
    const ids = (ctrls || []).filter((c) => c.connected && c.key).map((c) => String(c.id)).sort();
    return ids.length ? ids[0] : null;
  }

  // "House", "House and Hot Tub", "Deck, House and Hot Tub": names in sentences use "and".
  function andList(names) {
    const n = (names || []).filter((x) => x != null && x !== '').map(String);
    if (n.length < 2) return n.join('');
    return n.slice(0, -1).join(', ') + ' and ' + n[n.length - 1];
  }

  // The note at the top when some lights aren't connected to the hub (admins: where to fix it;
  // guests: only that they can't be changed, never the hub).
  function waitNote(names, admin) {
    if (!names || !names.length) return '';
    const one = names.length === 1, list = andList(names);
    if (!admin) return list + ' can\u2019t be changed right now.';
    return list + (one ? ' isn\u2019t' : ' aren\u2019t') + ' connected to the hub yet. Connect ' +
      (one ? 'it' : 'them') + ' in Settings \u2192 Connectors.';
  }

  // What a light's small card says, and its status dot ('on' | 'off' | null). A light the hub
  // hasn't connected never says On or Off (or what it plays): it can't be changed from here.
  function lightLabel(c, admin) {
    if (!c || !c.connected) return { text: admin ? 'Not connected' : 'Not available', dot: null };
    const st = c.state || {};
    if (!st.on) return { text: 'Off', dot: 'off' };
    return { text: (st.pattern && st.pattern.name) || 'On', dot: 'on' };
  }

  // A controller chip's classes: one that isn't connected is dimmed and never ticked.
  function chipClass(c, selected) {
    if (!c || !c.connected) return 'chip-c idle';
    return 'chip-c' + (selected ? ' on' : '') + (c.online ? '' : ' off');
  }

  // Settings: one line for each light that isn't connected to the hub.
  const setupIdleLine = (name) => name + ': not connected to the hub yet. Settings \u2192 Connectors.';

  // How long the page keeps a change pending while it asks the hub for the final answer: a
  // schedule edit can take tens of seconds. Then it says "not confirmed" (it may have changed).
  const POLL_MS = [1000, 1000, 2000, 2000, 3000, 3000, 5000, 5000, 5000, 5000, 10000, 10000, 10000, 10000, 10000];
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  // ``confirmed`` (SDK 0.67): Gemstone said it applied a change the lights can't be read back for.
  const FINAL = ['observed', 'confirmed', 'timed_out', 'refused', 'failed'];

  async function settle(deps, r) {
    if (!r || r.final || FINAL.includes(r.state) || !r.command_id || !deps.status) return r;
    const wait = deps.sleep || sleep;
    for (const ms of (deps.pollMs || POLL_MS)) {
      await wait(ms);
      try {
        const s = await deps.status(r.command_id);
        if (s && s.state) r = Object.assign({}, r, s);
      } catch (e) { /* keep asking until the time is up */ }
      if (deps.onState && !(r.final || FINAL.includes(r.state))) deps.onState(r.state);
      if (r.final || FINAL.includes(r.state)) return r;
    }
    // Still not final: it may or may not have changed.
    return Object.assign({}, r, { state: 'timed_out', final: true, pending: true,
      text: { words: 'Not confirmed', detail: 'Check the lights', level: 'warn' } });
  }

  // One command per controller in ``ids``, sharing a correlation id. ``value`` is a value
  // or a function of the controller id. Every command is posted first (in order), then each
  // stays pending until the hub's answer is final (``deps.status`` is polled, all at once):
  // one light's slow answer never holds the next light's command back. Resolves to
  // [{ id, name, ok, unconfirmed, state, reason, text, command_id, error, code }], one per
  // controller, in order; never rejects.
  // The rows a newer change didn't replace: only these say what happened.
  const live = (results) => (results || []).filter((r) => !r.superseded);
  async function command(deps, ctrls, ids, control, value, correlation) {
    const byId = {};
    (ctrls || []).forEach((c) => { byId[String(c.id)] = c; });
    const corr = correlation || deps.id();
    const out = [], waits = [];
    const fail = (row, e) => {
      row.code = e && e.code ? e.code : 'error';
      row.error = e && e.message ? e.message : 'Not sent';
    };
    for (const cid of ids) {
      const c = byId[String(cid)] || { id: cid, name: String(cid) };
      const row = { id: String(cid), name: c.name || String(cid), ok: false };
      out.push(row);
      if (!c.connected || !c.key) {
        row.code = 'not_connected'; row.error = 'Waiting to connect';
        continue;
      }
      const v = typeof value === 'function' ? value(String(cid)) : value;
      const requestId = deps.id();
      let first;
      try {
        const t = await deps.ticket({ key: c.key, control, value: v, request_id: requestId });
        first = await deps.post({ cid: String(cid), control, value: v, request_id: requestId,
          correlation_id: corr, bdh_ticket: t.ticket });
      } catch (e) { fail(row, e); continue; }
      if (deps.onState && first && !(first.final || FINAL.includes(first.state))) deps.onState(first.state);
      waits.push(settle(deps, first).then((r) => {
        Object.assign(row, { state: r.state, reason: r.reason, command_id: r.command_id, final: r.final,
          text: r.text || null });
        row.ok = r.state === 'observed' || r.state === 'confirmed';
        // A newer change on the same control replaced it (a slider moved on, a second edit): not an
        // error, and never a success either. Its result is stale: the newer change's result speaks.
        row.superseded = r.state === 'failed' && r.reason === 'superseded';
        // Gemstone said it applied it (a vendor confirmation, not a reading of the lights).
        row.confirmed = r.state === 'confirmed';
        row.at = r.at || null;
        // Sent, and that is the hub's final word (Gemstone's answer didn't say it applied): "Sent",
        // never the pending "Sent · Waiting for the lights…", and never an error.
        row.sent = !row.ok && r.state === 'dispatched' && r.final === true;
        // Sent, but the lights didn't show it in time: maybe changed, maybe not.
        row.unconfirmed = r.state === 'timed_out';
        if (row.unconfirmed) {
          const t = r.text || {};
          row.error = [t.words || 'Not confirmed', t.detail || 'Check the lights'].join('. ');
        } else if (!row.ok && !row.sent && !row.superseded) {
          const t = r.text || {};
          row.error = [t.words, t.detail].filter(Boolean).join('. ') || 'Not changed';
        }
      }, (e) => fail(row, e)));
    }
    await Promise.all(waits);
    return { correlation: corr, results: out };
  }

  // What to tell the person after ``command``:
  // { level: 'ok' | 'partial' | 'unconfirmed' | 'fail', text }.
  // Partial results name what didn't change, so nobody assumes every light did. "Not confirmed"
  // (sent, the lights didn't show it) is its own outcome, never "didn't change".
  // Superseded rows say nothing (a newer change speaks for them); all superseded: 'superseded', and the
  // caller shows no outcome.
  // Only when a newer change replaced EVERY light is the result stale and silent. When it replaced only
  // some, the change didn't reach every light it was for: those count as not changed (never a success),
  // so nothing claims the whole house did; the partial words name them.
  function summarize(all) {
    if (!live(all).length && all.length) return { level: 'superseded', text: '' };
    const results = all || [];
    const ok = results.filter((r) => r.ok), unk = results.filter((r) => !r.ok && r.unconfirmed);
    const bad = results.filter((r) => !r.ok && !r.unconfirmed && !r.sent);
    if (!bad.length && !unk.length) {
      return results.some((r) => r.sent) ? { level: 'sent', text: SENT_TEXT } : { level: 'ok', text: '' };
    }
    if (bad.length) {
      const err = (bad.find((r) => r.error) || {}).error, first = err || 'Not changed';
      if (!ok.length && !unk.length) return { level: 'fail', text: first };
      // A replaced light has no error of its own: just its name ("Hot Tub didn't change.").
      return { level: 'partial', text: andList(bad.map((r) => r.name)) + " didn't change" + (err ? ': ' + err : '.') };
    }
    const first = unk[0].error || 'Not confirmed. Check the lights';
    if (!ok.length) return { level: 'unconfirmed', text: first + '.' };
    return { level: 'unconfirmed', text: andList(unk.map((r) => r.name)) + ': ' + first.replace(/^Not/, 'not') + '.' };
  }

  // Tonight's result pill: where a change is, in the same words for admins and guests.
  // Never a reason code. Pending: "Sending…", then "Sent · Waiting for the lights…" once the
  // hub has handed it to the lights; final: the state the lights were seen in, "Not confirmed"
  // (it may have changed) or "Not sent".
  const PILL = {
    accepted: { pill: 'Sending\u2026', line: '', tone: 'busy' },
    dispatched: { pill: 'Sent \u00b7 Waiting for the lights\u2026', line: '', tone: 'busy' },
    unconfirmed: { pill: 'Not confirmed', line: 'The lights may not have changed. Check them, then try again.', tone: 'warn' },
    notsent: { pill: 'Not sent', line: 'Try again.', tone: 'err' },
    // Final: sent, and Gemstone's answer didn't say it applied (an older hub, or no acknowledgment).
    // Neutral, never green: nobody saw the lights change. Not the pending pill's words or spinner.
    sent: { pill: 'Sent', line: 'Check the lights to be sure.', tone: 'sent' },
  };
  const SENT_TEXT = 'Sent. Check the lights to be sure.';
  // Gemstone's own acknowledgment: final, but not a reading of the lights. ``time`` (the wall only)
  // follows it: "Confirmed by Gemstone Lights · 6:11 PM".
  const CONFIRMED_BY = 'Confirmed by Gemstone Lights';
  const confirmedLine = (time) => CONFIRMED_BY + (time ? ' \u00b7 ' + time : '');
  // How long a final pill stays (ms), unless the next action replaces it. Pending ones stay.
  const PILL_MS = { ok: 4000, conf: 6000, sent: 6000, warn: 10000, err: 10000 };
  // A hub command state while it's pending: 'accepted' until the hub has sent it, then 'dispatched'.
  const pendingPhase = (state) => (state === 'dispatched' || state === 'sending' ? 'dispatched' : 'accepted');
  // One change's pending phase over all its commands: it never goes back ("sent" for one light
  // stays "sent" while the next is still being sent).
  function progress() {
    let at = 'accepted';
    return (state) => { if (pendingPhase(state) === 'dispatched') at = 'dispatched'; return at; };
  }
  // ``phase`` 'seen': the lights were read back (solid green); 'confirmed': Gemstone acknowledged it
  // (outlined green, the second line says who); ``time`` only on the wall.
  function resultPill(phase, seen, time) {
    if (phase === 'superseded') return null;  // stale: no pill, the newer change's result speaks
    if (phase === 'seen') return { pill: seen || 'Done', line: '', tone: 'ok' };
    if (phase === 'confirmed') return { pill: seen || 'Done', line: confirmedLine(time), tone: 'conf' };
    return Object.assign({}, PILL[phase] || PILL.notsent);
  }
  // One phase for a change sent to several lights, the worst outcome: "not sent" (red) if any
  // wasn't sent, else "not confirmed" (amber) if any may not have changed, else "sent" (grey) if
  // any was only sent, else 'confirmed' (outlined) if any was only acknowledged, else 'seen' (green).
  // 'superseded' when a newer change replaced every one: a stale result, never shown or applied.
  // A light a newer change replaced while others answered counts as not sent: success needs every light.
  function resultPhase(all) {
    if (!all || !all.length) return 'notsent';
    if (!live(all).length) return 'superseded';
    const results = all;
    if (results.every((r) => r.ok)) return results.some((r) => r.confirmed) ? 'confirmed' : 'seen';
    if (results.some((r) => !r.ok && !r.unconfirmed && !r.sent)) return 'notsent';
    if (results.some((r) => r.unconfirmed)) return 'unconfirmed';
    return 'sent';
  }
  // The pill for a change to several lights: the worst outcome's pill; when the lights didn't
  // all end the same way, the second line says which did what ("Changed on House. Couldn't send
  // to Hot Tub. Try again."). Names only, never a reason code.
  function resultFor(all, seen, time) {
    const phase = resultPhase(all);
    const r = resultPill(phase, seen, time);
    if (phase === 'seen' || phase === 'confirmed' || phase === 'superseded') return r;
    const results = all;
    const ok = results.filter((x) => x.ok), unk = results.filter((x) => !x.ok && x.unconfirmed);
    const bad = results.filter((x) => !x.ok && !x.unconfirmed && !x.sent);
    const sent = results.filter((x) => x.sent);
    // Control is paused (P1): the hub's paused words (guest-safe, or the admin's), never "Try again."
    if (!ok.length && !unk.length && !sent.length && bad.length && bad.every((x) => x.reason === 'paused')) {
      const t = bad[0].text || {};
      r.line = t.detail || PAUSED_LINE;
      return r;
    }
    // Every light the same: the plain words.
    if (!ok.length && !sent.length && !(unk.length && bad.length)) return r;
    if (!ok.length && !unk.length && !bad.length) return r;
    const names = (xs) => andList(xs.map((x) => x.name));
    const parts = [];
    if (ok.length) parts.push('Changed on ' + names(ok) + '.');
    if (sent.length) parts.push('Sent to ' + names(sent) + '.');
    if (unk.length) parts.push(names(unk) + ' may not have changed.');
    if (bad.length) parts.push('Couldn\u2019t send to ' + names(bad) + '. Try again.');
    r.line = parts.join(' ');
    return r;
  }
  // The hero's second line: which lights are on and, when they play different patterns, what
  // each one plays ("Warm white on House · Blue on Hot Tub"), so the hero never says a pattern
  // plays on a light that's showing another one.
  // The hero's big line: the pattern every lit light plays, "Lights on" when they play different
  // ones (the line under it says which), "Lights off" only when no light is on.
  function heroName(list) {
    const on = (list || []).filter((c) => c.state && c.state.on);
    if (!on.length) return (list || []).length ? 'Lights off' : '\u2014';
    const p = (c) => c.state.pattern || {}, key = (c) => String(p(c).id || p(c).name || '');
    if (!on.every((c) => key(c) === key(on[0]))) return 'Lights on';
    return p(on[0]).name || 'On';
  }
  function statusLine(list) {
    if (!list || !list.length) return '';
    const isOn = (c) => !!(c.state && c.state.on);
    const on = list.filter(isOn), off = list.filter((c) => !isOn(c));
    const names = (xs) => andList(xs.map((c) => c.name));
    if (!on.length) return 'Off \u00b7 ' + names(list);
    const pat = (c) => c.state.pattern || {};
    const key = (c) => String(pat(c).id || pat(c).name || '');
    let head;
    if (on.every((c) => key(c) === key(on[0]))) {
      head = 'Playing on ' + names(on);
    } else {
      const groups = [];
      on.forEach((c) => {
        const g = groups.find((x) => x.k === key(c));
        if (g) g.cs.push(c); else groups.push({ k: key(c), name: pat(c).name || 'On', cs: [c] });
      });
      head = groups.map((g) => g.name + ' on ' + names(g.cs)).join(' \u00b7 ');
    }
    return head + (off.length ? ' \u00b7 ' + names(off) + ' off' : '');
  }
  // The words for a state the lights were seen in.
  const seenWords = (on, pattern) => (on ? 'Playing ' + ((pattern && pattern.name) || 'the lights') : 'Lights off');

  // A schedule change Gemstone took but doesn't confirm (UX): when to look at the lights. ``t`` and
  // ``now`` HH:MM; "tomorrow at" once that time has passed tonight (night order: after midnight is later).
  const NO_SCHED_ACK = 'Gemstone doesn\'t confirm schedules. ';
  function checkLightsAt(t, now, fmt) {
    if (!t) return 'Check the lights at sunset.';  // no on time known yet (UX)
    return 'Check the lights ' + (nightMin(now) >= nightMin(t) ? 'tomorrow ' : '') + 'at ' + fmt(t) + '.';
  }
  // Tonight's on time ``t`` has passed (``now`` HH:MM, night order); unknown (sunset): not known to have.
  const stayOffPassed = (t, now) => !!t && nightMin(now) >= nightMin(t);
  // The guest-safe paused words (P1) when the hub's text is missing.
  const PAUSED_LINE = 'Control is paused for now. Try again later.';
  // The hero's state after a change Gemstone confirmed (it's final), until a later reading says
  // otherwise: ``held`` = { cid: { on, pattern, at } } (``at`` the hub's time of the confirmation, s).
  // A reading taken after it (``read_at``) that agrees with it replaces it; an older one (a cached
  // read) doesn't. Gemstone's cloud reports a change several seconds late, so a newer reading that
  // still disagrees only replaces it once HELD_LAG has passed (someone changed the lights since).
  const HELD_LAG = 30;
  // A reading that names no pattern doesn't agree with a held one: the held pattern stays until a
  // reading names it, or HELD_LAG passes.
  const heldAgrees = (st, hd) => !!st.on === !!hd.on
    && (!hd.on || !hd.pattern || (!!st.pattern && ((hd.pattern.id != null && st.pattern.id === hd.pattern.id)
      || (hd.pattern.id == null && st.pattern.name === hd.pattern.name))));
  function applyHeld(ctrls, held) {
    (ctrls || []).forEach((c) => {
      const hd = held[String(c.id)];
      if (!hd) return;
      const st = c.state || {};
      if (st.read_at != null && hd.at != null && st.read_at > hd.at
        && (heldAgrees(st, hd) || st.read_at > hd.at + HELD_LAG)) { delete held[String(c.id)]; return; }
      c.state = Object.assign({}, st, { on: hd.on }, hd.pattern ? { pattern: hd.pattern } : {});
    });
  }
  const isStale = (results) => resultPhase(results) === 'superseded';
  // The toast for a "Show on house" start that failed (``e`` from cmd): one that may have reached the
  // lights (``unconfirmed``: the cloud didn't answer, the lights didn't show it) is amber "Not
  // confirmed" with no "Try again" (that could change them twice); one that never went is red.
  function tryFailToast(e) {
    if (e && e.unconfirmed) {
      return { parts: [{ b: 'Not confirmed' }, { line: PILL.unconfirmed.line }], err: 'warn', retry: false };
    }
    return { parts: 'Couldn\u2019t reach the lights', err: true, retry: true };
  }
  // What Back undoes a "Show on house" start by: the hub's command id of the start on each light
  // (``{ cid: command_id }``, from ``command``'s results). Never the page's correlation id: the hub
  // rewrites that, so the connector never sees it. A light whose start was refused or failed has
  // nothing to undo. Null when no light has.
  function undoOf(results) {
    const of = {};
    (results || []).forEach((r) => {
      if (r && r.command_id && r.state !== 'refused' && r.state !== 'failed') of[String(r.id)] = r.command_id;
    });
    return Object.keys(of).length ? of : null;
  }
  // A change the hub (or the connector) refused on every light it still speaks for: the hub's own words
  // (``{ words, detail }``), shown as a refusal (neutral, no "Try again": trying again can't help).
  // Null when anything else happened (not sent, not confirmed, partly done).
  function refusalOf(results) {
    const rows = live(results);
    if (!rows.length || !rows.every((r) => r.state === 'refused')) return null;
    const t = rows[0].text || {};
    return { words: t.words || 'Not changed', detail: t.detail || '' };
  }
  // The lights whose undo definitely didn't go: refused, or not sent (failed, or never posted). Their
  // lights still show the try. A light whose undo was Sent, Confirmed, seen or maybe-changed (timed out)
  // keeps that result; a superseded one lets the newer command decide. Ids, as strings.
  function notUndone(results) {
    return (results || []).filter((r) => r && !r.superseded && !r.ok && !r.sent && !r.unconfirmed
      && (r.state === 'refused' || r.state === 'failed' || !r.state)).map((r) => String(r.id));
  }
  // The lights whose undo didn't go, when every one of them was refused (none simply not sent): a
  // refusal, not "Not sent / Try again". Null when nothing failed or any failure was a real not-sent.
  function refusedOnly(results) {
    const ids = notUndone(results);
    if (!ids.length) return null;
    const rows = (results || []).filter((r) => r && ids.includes(String(r.id)));
    return rows.length === ids.length && rows.every((r) => r.state === 'refused') ? ids : null;
  }
  // Result toasts (UX), from the moment one appears: a one-line success 4 s; "Sent" with what to check
  // 8 s; "Not confirmed" / "Not sent" (and other failures) 10 s.
  const TOAST_MS = { ok: 4000, sent: 8000, warn: 10000, err: 10000 };
  // The page's one toast (gemstone.js, autopilot.js and plan.js all show theirs in it) has one timer,
  // so one script's timer never cuts another's toast short. A tap closes it; while a finger or pointer
  // is on it, the timer stops, and picks up where it was when it leaves. ``now`` and ``timers`` are for tests.
  const TOASTS = new WeakMap();
  function showToast(el, ms, deps) {
    const d = deps || {};
    const now = d.now || (() => Date.now());
    const T = d.timers || { set: (f, t) => setTimeout(f, t), clear: (id) => clearTimeout(id) };
    let s = TOASTS.get(el);
    if (!s) {
      s = { id: null, end: 0, left: 0, held: false };
      s.arm = (t) => { T.clear(s.id); s.end = now() + t; s.id = T.set(() => { s.id = null; el.hidden = true; }, t); };
      const hold = () => {
        if (s.held) return;
        s.held = true;
        if (s.id != null) { T.clear(s.id); s.id = null; s.left = Math.max(0, s.end - now()); }
      };
      const go = () => {
        if (!s.held) return;
        s.held = false;
        if (!el.hidden) s.arm(s.left);
      };
      el.addEventListener('pointerenter', hold);
      el.addEventListener('pointerdown', hold);
      el.addEventListener('pointerleave', go);
      el.addEventListener('pointercancel', go);
      el.addEventListener('click', (e) => {
        // The toast's own button ("Show it again", "Undo") does its own thing (and may show a new toast).
        if (e && e.target && e.target.closest && e.target.closest('button')) return;
        T.clear(s.id); s.id = null; s.held = false; el.hidden = true;
      });
      TOASTS.set(el, s);
    }
    el.hidden = false;
    if (s.held) { T.clear(s.id); s.id = null; s.left = ms; } else s.arm(ms);
  }
  const api = { PILL, PILL_MS, TOAST_MS, showToast, SENT_TEXT, NO_SCHED_ACK, checkLightsAt, stayOffPassed, isStale, CONFIRMED_BY, PAUSED_LINE, applyHeld, HELD_LAG, tryFailToast, undoOf, refusalOf, notUndone, refusedOnly, pendingPhase, progress, resultPill, resultPhase, resultFor, heroName, statusLine, seenWords, fitBox, offTimeOptions, nightMin, guestAfter, guestOk, heroHidden, GUEST_LAST, NIGHT_ENDS,
    mod, rnd, MODES, STILL, lengths, colAt, stripIndex, titleTidy, orderGroup, GROUP_PAGE, nextUntitled, nextCopyName, canRevert, sameDesign, sameColor, toDevice,
    dimOf, anchor, command, summarize, andList, waitNote, setupIdleLine, POLL_MS, lightLabel, chipClass };
  root.GemstoneCore = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window !== 'undefined' ? window : globalThis);
