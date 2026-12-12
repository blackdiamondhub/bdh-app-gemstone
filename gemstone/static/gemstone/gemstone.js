/* Gemstone Lights — hub UI. Plain JS, no build step. */
(function () {
  'use strict';
  const root = document.getElementById('gs');
  if (!root) return;
  const D = root.dataset;
  const csrf = (root.querySelector('[name=csrfmiddlewaretoken]') || {}).value || '';
  const $ = (id) => document.getElementById(id);
  const SVGNS = 'http://www.w3.org/2000/svg';
  let S = JSON.parse($('gs-initial').textContent || '{}');
  // The same script drives the app and its Settings → Light setup page, which only has the setup elements.
  const SETUP = D.mode === 'setup';

  // ------------------------------------------------------------ helpers
  function h(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function sv(tag, attrs) {
    const e = document.createElementNS(SVGNS, tag);
    for (const k in attrs || {}) e.setAttribute(k, attrs[k]);
    return e;
  }
  const clone = (o) => JSON.parse(JSON.stringify(o));
  const mod = (a, n) => ((a % n) + n) % n;
  const clamp = (v, lo, hi) => Math.max(lo, Math.min(hi, v));
  // Gap between preview lights, as a share of the picture's width.
  const DOT_GAP = 1 / 30;
  function url(name, cid) {
    const u = D[name + 'Url'];
    return cid == null ? u : u.replace('CID', encodeURIComponent(cid));
  }
  async function api(u, body) {
    const init = { method: body === undefined ? 'GET' : 'POST', credentials: 'same-origin',
      headers: { 'X-CSRFToken': csrf, 'Accept': 'application/json' } };
    if (body instanceof FormData) init.body = body;
    else if (body !== undefined) { init.headers['Content-Type'] = 'application/json'; init.body = JSON.stringify(body); }
    let r;
    try { r = await fetch(u, init); } catch (e) { throw new Error("Can't reach the hub"); }
    let j = {};
    try { j = await r.json(); } catch (e) { /* not JSON */ }
    if (!r.ok) {
      const err = new Error(j.error || ('Something went wrong (' + r.status + ')'));
      err.status = r.status;
      throw err;
    }
    return j;
  }
  // ------------------------------------------------------------ hub commands
  // Everything that changes the lights is a hub command per controller (GemstoneCore.command):
  // the hub checks who asked and what they may do; the app's connector does the write.
  const Core = window.GemstoneCore;
  function newId() {
    const a = (window.crypto && crypto.getRandomValues) ? Array.from(crypto.getRandomValues(new Uint32Array(3))) : [Date.now(), Math.random() * 1e9, Math.random() * 1e9];
    return 'gs' + a.map((n) => Math.floor(n).toString(36)).join('');
  }
  // Outside the hub shell there is no ticket. Guests aren't told about the hub.
  const NO_SHELL = () => (S.admin ? 'Open Gemstone on the hub screen to change the lights'
    : 'Open Gemstone from the home screen.');
  const cmdDeps = {
    id: newId,
    ticket: (req) => (window.bdh && window.bdh.ticket ? window.bdh.ticket(req)
      : Promise.reject(Object.assign(new Error(NO_SHELL()), { code: 'no_shell' }))),
    post: (body) => api(url('command'), body),
    // Until the hub has a final answer the change stays pending (GemstoneCore.command polls this).
    status: (id) => api(url('commandStatus', id)),
  };
  // Send ``control`` = ``value`` to each controller in ``ids`` and wait for the hub's final answer.
  // Throws when none changed (``unconfirmed`` set when it may have: the lights didn't show it);
  // a toast names the ones that didn't when only some did. Resolves to { correlation, results }.
  async function cmd(ids, control, value, correlation) {
    const res = await Core.command(cmdDeps, S.controllers, ids, control, value, correlation);
    const sum = Core.summarize(res.results);
    if (sum.level === 'fail') throw Object.assign(new Error(sum.text), { correlation: res.correlation, results: res.results });
    if (sum.level === 'unconfirmed') throw Object.assign(new Error(sum.text), { unconfirmed: true, correlation: res.correlation, results: res.results });
    if (sum.level === 'partial') toast(sum.text, true);
    // Sent, and Gemstone didn't say it applied: say so, not "done". Callers keep this toast: their own
    // words ("Autopilot on", "The house is back…") follow only when it's not ``sent``.
    if (sum.level === 'sent') toast(sum.text, false);
    res.level = sum.level;
    return res;
  }
  // Account-wide changes (Autopilot, schedules) go to one connected controller, as one
  // command. The Plan tab and the Autopilot card send theirs through this. The result row has
  // ``sent`` when the hub's final word was "Sent" (the toast already says so).
  async function cmdAnchor(control, value) {
    const a = Core.anchor(S.controllers);
    if (!a) throw new Error('Waiting to connect');
    return (await cmd([a], control, value)).results[0];
  }
  window.GemstoneCmd = { anchor: cmdAnchor, admin: () => !!S.admin };
  const connectedIds = (ids) => ids.filter((id) => { const c = (S.controllers || []).find((x) => x.id === id); return c && c.connected; });
  function fmtTime(d) {
    if (!(d instanceof Date)) d = new Date(d);
    let hh = d.getHours(); const mm = d.getMinutes();
    if (hh === 0 && mm === 0) return 'Midnight';
    const ap = hh >= 12 ? 'PM' : 'AM';
    hh = hh % 12 || 12;
    return mm ? hh + ':' + String(mm).padStart(2, '0') + ' ' + ap : hh + ' ' + ap;
  }
  const hhmm = (d) => String(d.getHours()).padStart(2, '0') + ':' + String(d.getMinutes()).padStart(2, '0');
  const pretty = (name) => name.replace(/_/g, ' ').replace(/^./, (c) => c.toUpperCase());

  // ------------------------------------------------------------ toast + popover
  // ``action`` = { label, onTap } adds a button (e.g. "Show it again") and keeps the toast up longer.
  // ``err``: true = red (not sent), 'warn' = amber (not confirmed: it may have changed).
  function toast(parts, err, action) {
    const t = $('gs-toast'), tx = $('gs-toast-text'), b = $('gs-toast-act');
    tx.textContent = '';
    (Array.isArray(parts) ? parts : [parts]).forEach((p) => {
      if (p && typeof p === 'object' && p.line) tx.appendChild(h('span', 'g-tline', p.line));  // second line
      else if (p && typeof p === 'object') tx.appendChild(h('b', '', p.b));
      else tx.appendChild(document.createTextNode(String(p)));
    });
    t.classList.toggle('err', !!err && err !== 'warn' && err !== 'sent');
    t.classList.toggle('warn', err === 'warn');
    t.classList.toggle('sent', err === 'sent');  // final "Sent": neutral grey with the i (not green, not red)
    b.hidden = !action;
    b.onclick = action ? () => { t.hidden = true; action.onTap(); } : null;
    if (action) b.textContent = action.label;
    // How long it stays (UX): failures 10 s; "Sent" with what to check, or a toast with a button to act
    // on, 8 s; a one-line success 4 s. A tap closes it; a finger or pointer on it holds it.
    const kind = err && err !== 'sent' ? (err === 'warn' ? 'warn' : 'err') : err === 'sent' || action ? 'sent' : 'ok';
    Core.showToast(t, Core.TOAST_MS[kind]);
    placeToast(t);
  }
  // On a wide Create page the toast sits over the preview column (above "Show on house"), never over
  // the controls beside it.
  function placeToast(t) {
    const cl = root.classList.contains('in-create') && !window.matchMedia('(max-width: 700px)').matches
      && root.querySelector('#v-create .c-left');
    const box = cl && cl.getBoundingClientRect(), o = t.offsetParent && t.offsetParent.getBoundingClientRect();
    if (!box || !box.width || !o) { t.style.left = t.style.maxWidth = ''; return; }
    t.style.left = (box.left - o.left + box.width / 2) + 'px';
    t.style.maxWidth = Math.max(280, box.width - 32) + 'px';
  }
  // "Not confirmed" isn't a failure (it may have changed): no red.
  const fail = (e) => toast(e.message || String(e), !(e && e.unconfirmed));

  const pop = $('gs-pop');
  function openPop(anchor, build, cls) {
    pop.className = 'pop' + (cls ? ' ' + cls : '');
    pop.textContent = '';
    pop._for = null;
    build(pop);
    pop.hidden = false;
    const r = anchor.getBoundingClientRect(), R = root.getBoundingClientRect();
    const w = pop.offsetWidth, ph = pop.offsetHeight;
    let left = clamp(r.right - R.left - w, 10, R.width - w - 10);
    let top = r.bottom - R.top + 10;
    if (top + ph > R.height - 10) top = Math.max(10, r.top - R.top - ph - 10);
    pop.style.left = left + 'px';
    pop.style.top = top + 'px';
  }
  const closePop = () => { pop.hidden = true; };
  document.addEventListener('pointerdown', (e) => {
    if (!pop.hidden && !pop.contains(e.target) && !e.target.closest('[data-pop]')) closePop();
  }, true);
  function popItem(text, cls, onClick, small) {
    const b = h('button', 'it' + (cls ? ' ' + cls : ''), text);
    if (small) b.appendChild(h('small', '', small));
    if (onClick) b.onclick = onClick;
    return b;
  }

  // ------------------------------------------------------------ controllers + selection
  const ctrls = () => S.controllers || [];
  const ctrlById = (id) => ctrls().find((c) => c.id === id);
  let sel = [];
  try { sel = JSON.parse(localStorage.getItem('gs-sel') || '[]') || []; } catch (e) { sel = []; }
  // Only connected lights can be selected: a light the hub hasn't connected never looks changeable.
  const live = () => ctrls().filter((c) => c.connected);
  const idleCtrls = () => ctrls().filter((c) => !c.connected);
  function fixSel() {
    const ids = live().map((c) => c.id);
    sel = sel.filter((i) => ids.includes(i));
    if (!sel.length) sel = ids.slice();
  }
  const selCtrls = () => sel.map(ctrlById).filter((c) => c && c.connected);
  const namesOf = (list) => Core.andList(list.map((c) => c.name));
  // What a light the hub hasn't connected says instead of On or Off.
  const IDLE_WORD = () => Core.lightLabel(null, !!S.admin).text;
  // Tapping something that needs a connected light points at the note at the top.
  function flashWait() {
    const w = $('gs-wait');
    if (!w || w.hidden) return;
    w.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
    w.classList.remove('flash'); void w.offsetWidth; w.classList.add('flash');
  }
  function saveSel() { try { localStorage.setItem('gs-sel', JSON.stringify(sel)); } catch (e) { /* private mode */ } }

  function thumb(c) {
    const t = h('span', 'th');
    if (c.layout && c.layout.photo) t.style.backgroundImage = 'url("' + photoUrl(c) + '")';
    else t.innerHTML = '<svg viewBox="0 0 1000 500" preserveAspectRatio="xMidYMid slice">' + HOUSE + '</svg>';
    return t;
  }
  function renderChips() {
    root.querySelectorAll('[data-chips]').forEach((box) => {
      box.textContent = '';
      box.hidden = ctrls().length < 2;
      ctrls().forEach((c) => {
        if (!c.connected) {
          // Dimmed, never ticked, can't be selected: tapping it shows why.
          const b = h('button', Core.chipClass(c, false));
          b.setAttribute('aria-disabled', 'true');
          b.title = c.name + ': ' + IDLE_WORD();
          b.appendChild(h('span', 'ck', '✓'));
          b.appendChild(thumb(c));
          b.appendChild(document.createTextNode(c.name));
          b.onclick = flashWait;
          box.appendChild(b);
          return;
        }
        const on = sel.includes(c.id);
        const b = h('button', Core.chipClass(c, on));
        b.appendChild(h('span', 'ck', '✓'));
        b.appendChild(thumb(c));
        b.appendChild(document.createTextNode(c.name));
        b.onclick = () => {
          if (on) { if (sel.length === 1) return toast('At least one controller stays selected'); sel = sel.filter((i) => i !== c.id); }
          else sel.push(c.id);
          saveSel();
          renderView();
        };
        box.appendChild(b);
      });
    });
  }

  // ------------------------------------------------------------ pictures + scenes
  const HOUSE =
    '<rect x="0" y="440" width="1000" height="60" fill="#0d1117"/>' +
    '<polygon points="10,440 62,290 114,440" fill="#0c1913"/><polygon points="70,440 112,330 154,440" fill="#0a1510"/>' +
    '<polygon points="872,440 928,270 984,440" fill="#0c1913"/><polygon points="836,440 872,350 908,440" fill="#0a1510"/>' +
    '<rect x="676" y="104" width="44" height="80" fill="#1a202c"/>' +
    '<rect x="150" y="212" width="700" height="228" fill="#151a24"/>' +
    '<polygon points="100,212 500,80 900,212" fill="#1d2330"/>' +
    '<rect x="100" y="208" width="800" height="8" fill="#232a38"/>' +
    '<rect x="220" y="268" width="120" height="86" rx="4" fill="#f2b45c" opacity=".5"/>' +
    '<rect x="660" y="268" width="120" height="86" rx="4" fill="#f2b45c" opacity=".42"/>' +
    '<rect x="380" y="268" width="60" height="50" rx="3" fill="#f2b45c" opacity=".3"/>' +
    '<rect x="470" y="330" width="60" height="110" fill="#0e1117"/>' +
    '<circle cx="500" cy="160" r="20" fill="#f2b45c" opacity=".25"/>';
  const photoUrl = (c) => url('photo', c.id) + '?v=' + ((c.layout && c.layout.v) || 0);
  const aspectOf = (lay) => (lay && lay.photo && lay.aspect > 0 ? lay.aspect : 2);

  const { rnd, MODES, STILL, colAt, stripIndex, titleTidy, orderGroup, GROUP_PAGE, nextUntitled, nextCopyName, canRevert, sameDesign, dimOf } = window.GemstoneCore;
  function rgba(hex, a) {
    const v = parseInt(String(hex).slice(1), 16) || 0;
    return 'rgba(' + (v >> 16 & 255) + ',' + (v >> 8 & 255) + ',' + (v & 255) + ',' + a.toFixed(3) + ')';
  }

  // A picture (photo or built-in drawing) with LED dots along the light runs.
  class Scene {
    constructor(el, opts) {
      this.el = el;
      this.opts = opts || {};
      this.bg = h('canvas', 'scn');
      this.pic = h('div', 'scn pic');
      this.fx = h('canvas', 'scn');
      // Blurred copy of the photo filling the bars beside a whole-photo view (like the screensaver).
      this.blur = h('div', 'scn blur');
      [this.blur, this.bg, this.pic, this.fx].forEach((e) => { e.style.position = 'absolute'; e.style.pointerEvents = 'none'; });
      this.bg.style.inset = this.fx.style.inset = '0';
      this.bg.style.width = this.fx.style.width = '100%';
      this.bg.style.height = this.fx.style.height = '100%';
      this.blur.hidden = true;
      el.prepend(this.blur, this.bg, this.pic, this.fx);
      this.key = '';
      this.want = '';
      this.loading = '';
      this.size = '';
      this.runs = [];
      this.aspect = 2;
      this.photo = false;
    }
    set(ctrl, runs) {
      const lay = (ctrl && ctrl.layout) || { photo: false, runs: [] };
      const key = ctrl ? ctrl.id + '|' + (lay.photo ? lay.v : 'drawing') : 'none';
      const commit = (noPhoto) => {
        this.ctrl = ctrl;
        this.photo = !!(ctrl && lay.photo) && !noPhoto;
        this.aspect = noPhoto ? 2 : aspectOf(lay);
        // A photo that won't load: the drawing with its own run along the eave (layout.default_layout).
        this.runs = noPhoto ? [{ points: [[0.12, 0.42], [0.88, 0.42]] }] : runs || lay.runs || [];
        this.size = '';
      };
      const drawing = () => {
        this.blur.style.backgroundImage = '';
        this.pic.innerHTML = '<svg viewBox="0 0 1000 500" preserveAspectRatio="none" style="width:100%;height:100%;display:block">' + HOUSE + '</svg>';
      };
      this.want = key;
      // A photo that didn't load stays the drawing on every render of the same key (not the photo's layout).
      if (key === this.key) { this.loading = ''; commit(this.failed === key); return; }
      if (ctrl && lay.photo) {
        // Swap picture, aspect and lights together only once the new photo is
        // decoded, so it never shows stretched into the old one's shape.
        if (this.loading === key) return;
        this.loading = key;
        const img = h('img');
        img.src = photoUrl(ctrl);
        img.alt = '';
        img.style.cssText = 'width:100%;height:100%;display:block';
        const swap = (failed) => {
          if (this.want !== key) return;
          this.loading = '';
          this.key = key;
          this.pic.textContent = '';
          // A photo that won't load (not on this hub, gone): the built-in drawing, never a broken image.
          if (failed === true) { this.failed = key; drawing(); commit(true); this.fit(); this.drawn = ''; return; }
          this.failed = '';
          this.pic.appendChild(img);
          this.blur.style.backgroundImage = 'url("' + photoUrl(ctrl) + '")';
          commit();
          this.fit();
          this.drawn = '';
        };
        (img.decode ? img.decode() : Promise.resolve()).then(() => swap(false), () => swap(true));
        return;
      }
      this.key = key;
      this.loading = '';
      drawing();
      commit();
    }
    fit() {
      const w = this.el.clientWidth, hh = this.el.clientHeight, A = this.aspect;
      const sz = w + 'x' + hh + '|' + A + '|' + JSON.stringify(this.runs);
      if (sz === this.size) return;
      this.size = sz;
      this.w = w; this.h = hh;
      let s;
      const contain = Math.min(w / A, hh), cover = Math.max(w / A, hh);
      let x0 = 1, y0 = 1, x1 = 0, y1 = 0;
      this.runs.forEach((r) => r.points.forEach(([x, y]) => { x0 = Math.min(x0, x); x1 = Math.max(x1, x); y0 = Math.min(y0, y); y1 = Math.max(y1, y); }));
      if (x1 < x0) { x0 = 0; x1 = 1; y0 = 0; y1 = 1; }
      // Photos are always shown whole: filling the box when it's close to the
      // photo's shape, otherwise letterboxed over a blurred copy.
      const r = w / hh / A;
      const fill = this.photo && !this.opts.contain && r > 0.9 && r < 1.11;
      this.blur.hidden = !this.photo || this.opts.contain || fill;
      if (this.opts.contain || (this.photo && !fill)) s = contain;
      else if (fill) s = cover;
      else {
        const bw = Math.max(x1 - x0, 0.2), bh = Math.max(y1 - y0, 0.15);
        s = Math.max(contain, Math.min(cover, Math.min(0.9 * w / (bw * A), 0.75 * hh / bh)));
      }
      const pw = A * s, ph = s;
      let ox, oy;
      if (this.opts.contain || pw <= w) ox = (w - pw) / 2;
      else ox = clamp(w / 2 - ((x0 + x1) / 2) * pw, w - pw, 0);
      if (this.opts.contain || ph <= hh) oy = (hh - ph) / 2;
      else oy = clamp(hh * 0.45 - ((y0 + y1) / 2) * ph, hh - ph, 0);
      Object.assign(this, { s, pw, ph, ox, oy });
      // Thumbnails zoom to the lights: every light in the box, letterboxed with the background.
      if (this.opts.crop) {
        const pts = [];
        this.runs.forEach((r2) => r2.points.forEach((p) => pts.push(p)));
        Object.assign(this, window.GemstoneCore.fitBox(pts, A, w, hh, 0.08));
        this.blur.hidden = true;
      }
      Object.assign(this.pic.style, { left: this.ox + 'px', top: this.oy + 'px', width: this.pw + 'px', height: this.ph + 'px' });
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      [this.bg, this.fx].forEach((c) => { c.width = Math.max(1, Math.round(w * dpr)); c.height = Math.max(1, Math.round(hh * dpr)); });
            // Resizing cleared the lights canvas, so a still scene must repaint.
            this.drawn = '';
      this.dpr = dpr;
      const g = this.bg.getContext('2d');
      g.setTransform(dpr, 0, 0, dpr, 0, 0);
      g.clearRect(0, 0, w, hh);
      for (let i = 0; i < (this.photo ? 0 : 70); i++) {
        g.fillStyle = 'rgba(255,255,255,' + (0.15 + rnd(i + 3) * 0.5).toFixed(2) + ')';
        const r = 0.6 + rnd(i + 9) * 1.2;
        g.beginPath(); g.arc(rnd(i) * w, rnd(i + 99) * hh * 0.6, r, 0, 7); g.fill();
      }
      this.dots = this.layoutDots();
      // Resizing blanked the lights. Called from outside draw() (a re-render),
      // repaint now rather than on the next tick, or the lights blink off.
      if (!this.drawing && this.last) this.draw(...this.last);
    }
    toPx(p) { return [this.ox + p[0] * this.pw, this.oy + p[1] * this.ph]; }
    toPic(x, y) { return [clamp((x - this.ox) / this.pw, 0, 1), clamp((y - this.oy) / this.ph, 0, 1)]; }
    layoutDots() {
      // One dot per light, evenly spaced along the drawn paths. Spacing is a
      // share of the picture's width so a scene looks the same at any size;
      // the pattern flows on from one run into the next.
      const out = [];
      const gap = Math.max(this.opts.small ? 5 : 9, this.pw * DOT_GAP);
      let offset = 0;
      this.runs.forEach((run) => {
        const pts = run.points.map((p) => this.toPx(p));
        if (pts.length < 2) return;
        const segs = []; let L = 0;
        for (let i = 1; i < pts.length; i++) { const d = Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]); segs.push(d); L += d; }
        const n = Math.max(2, Math.round(L / gap));
        let si = 0, acc = 0;
        for (let j = 0; j < n; j++) {
          const d = ((j + 0.5) / n) * L;
          while (si < segs.length - 1 && acc + segs[si] < d) { acc += segs[si]; si++; }
          const k = segs[si] ? (d - acc) / segs[si] : 0;
          const a = pts[si], b = pts[si + 1];
          out.push([a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k, offset + j]);
        }
        offset += n;
      });
      return out;
    }
    draw(pattern, on, t) {
      if (!this.el.offsetParent) return;
      this.last = [pattern, on, t];
      this.drawing = true;
      try { this.fit(); } finally { this.drawing = false; }
      // Motionless or off scenes look the same every tick; don't repaint them.
      const still = !on || !pattern || (pattern.animation || 'motionless') === 'motionless';
      const sig = still ? this.size + '|' + (on ? JSON.stringify(pattern) : 'off') : '';
      if (still && sig === this.drawn) return;
      this.drawn = sig;
      const g = this.fx.getContext('2d');
      g.setTransform(this.dpr, 0, 0, this.dpr, 0, 0);
      g.clearRect(0, 0, this.w, this.h);
      const small = this.opts.small;
      const r = small ? 1.8 : 2.8, gr = small ? 5 : 8;
      if (!on || !pattern) {
        // Off: grey. On with no known pattern: plain dim white, never colours it isn't playing.
        g.fillStyle = on ? 'rgba(255,255,255,.35)' : 'rgba(120,128,140,.45)';
        this.dots.forEach(([x, y]) => { g.beginPath(); g.arc(x, y, r * 0.8, 0, 7); g.fill(); });
        return;
      }
      // No colours known (the connector sends ["#000000"] for none): plain dim white, not dark dots.
      if (!pattern.colors || !pattern.colors.some((c) => c && String(c).toLowerCase() !== '#000000')) {
        g.fillStyle = 'rgba(255,255,255,.35)';
        this.dots.forEach(([x, y]) => { g.beginPath(); g.arc(x, y, r * 0.8, 0, 7); g.fill(); });
        return;
      }
      const [bs, bc] = dimOf(pattern);
      this.dots.forEach(([x, y, i]) => {
        const [c, a] = colAt(i, pattern, t);
        const al = a * bs;
        g.fillStyle = rgba(c, 0.28 * al);
        g.beginPath(); g.arc(x, y, gr, 0, 7); g.fill();
        g.fillStyle = rgba(c, Math.min(1, 0.25 + al) * bc);
        g.beginPath(); g.arc(x, y, r, 0, 7); g.fill();
      });
    }
  }

  // Small LED-strip previews for cards and animation tiles.
  function strip(canvas, p, t) {
    const w = canvas.width, hh = canvas.height, g = canvas.getContext('2d');
    g.clearRect(0, 0, w, hh);
    const n = 13, y = hh * 0.5;
    const [bs, bc] = dimOf(p);
    for (let j = 0; j < n; j++) {
      const x = w * (0.06 + 0.88 * (j + 0.5) / n);
      const [c, a] = colAt(stripIndex(j, p, n), p, t);
      g.fillStyle = rgba(c, 0.3 * a * bs);
      g.beginPath(); g.arc(x, y, hh * 0.11, 0, 7); g.fill();
      g.fillStyle = rgba(c, Math.min(1, 0.25 + a * bs) * bc);
      g.beginPath(); g.arc(x, y, hh * 0.045, 0, 7); g.fill();
    }
  }

  // ------------------------------------------------------------ data
  let OURS = null, LIB = null, oursP = null;
  const gone = new Set(); // designs deleted on this screen whose delete is still going out
  let ORDER_PLAYS = null;
  const myPlays = {}; // plays from this screen since the last load: Recently played updates straight away
  const playsNow = () => Object.assign({}, (OURS && OURS.plays) || {}, myPlays);
  async function loadOurs(force) {
    if (OURS && !force) return OURS;
    // Tonight asks from several places at once: share one request.
    if (!oursP || force) { const p = api(url('ours')).finally(() => { if (oursP === p) oursP = null; }); oursP = p; }
    OURS = await oursP;
    // A delete still on its way to the cloud mustn't bring the card back.
    if (gone.size) OURS = Object.assign({}, OURS, { patterns: OURS.patterns.filter((q) => !gone.has(q.id)) });
    // Groups keep the order they had when the page opened, so a card never jumps under a finger.
    if (!ORDER_PLAYS) ORDER_PLAYS = OURS.plays || {};
    return OURS;
  }
  async function loadLib() {
    if (!LIB) LIB = (await api(url('library'))).patterns || [];
    return LIB;
  }
  // Writes reach the lights a couple of seconds after a tap (the cloud needs a
  // gap between commands), so the screen changes straight away and the write
  // goes out behind it. While any write is out, polled state is ignored so it
  // can't flip the screen back to what the lights showed before the tap.
  let pending = 0, stateT = null;
  async function refreshState() {
    if (pending) return;
    try {
      const s = await api(url('state'));
      if (pending) return;
      // A change Gemstone confirmed stays on the hero until a reading taken after it says otherwise.
      Core.applyHeld(s.controllers, HELD);
      S = s;
      schedSent = null;  // a reading of Gemstone's schedule replaces a schedule change only sent
      fixSel();
      checkTry();
      renderView();
    } catch (e) { /* keep the last state */ }
  }
  function refreshSoon(ms) { clearTimeout(stateT); stateT = setTimeout(refreshState, ms); }
  // Tonight's play and on/off: the switch and the card stay where the person put them (with a
  // spinner) while the change is out; the hero keeps what the lights were last seen doing until
  // they're seen to change. The pill says where the change is (GemstoneCore.resultPill).
  let W = null; // { ids, on, pattern }: sent, not yet seen
  // { cid: { on, pattern, at } }: changes Gemstone confirmed, shown until a later reading (GemstoneCore.applyHeld).
  const HELD = {};
  // The confirmation's time follows "Confirmed by Gemstone Lights" on the wall, never on a phone.
  const PHONE = window.matchMedia ? window.matchMedia('(max-width: 600px)') : { matches: false };
  function confirmedTime(results) {
    if (PHONE.matches) return '';
    const at = results.filter((x) => x.confirmed && x.at).map((x) => x.at)[0];
    return fmtTime(at ? new Date(at * 1000) : new Date());
  }
  let resTimer = null, resTok = 0;
  function showResult(r) {
    const el = $('t-res');
    if (!el) return;
    clearTimeout(resTimer);
    if (!r) { el.hidden = true; $('t-hero').classList.remove('g-res', 'g-res2'); return; }
    el.className = 't-res ' + r.tone;
    el.querySelector('b').textContent = r.pill;
    el.querySelector('span').textContent = r.line || '';
    el.hidden = false;
    // On a phone the hero is short: the pill takes the label's (and with a second line, the subtitle's) place.
    const hero = $('t-hero');
    hero.classList.add('g-res');
    hero.classList.toggle('g-res2', !!r.line);
    const ms = Core.PILL_MS[r.tone];
    if (ms) resTimer = setTimeout(() => { el.hidden = true; hero.classList.remove('g-res', 'g-res2'); }, ms);
  }
  // A pending command's progress for the pill: it never goes back (one light "sent", the next
  // "sending" still reads "Sent").
  function onPending(tok) {
    const phase = Core.progress();
    return (st) => { const at = phase(st); if (tok === resTok) showResult(Core.resultPill(at)); };
  }
  const wantOf = (c) => (W && c && W.ids.includes(c.id)
    ? { on: W.on, pattern: W.pattern || (c.state && c.state.pattern) } : (c && c.state) || {});
  // Only the newest Tonight change's answer moves the lights' state (a second tap while one is out):
  // an older one's answer, superseded or not, never does.
  let wantTok = 0;
  async function sendWant(list, want, control, value) {
    const me = { ids: list.map((c) => c.id), on: !!want.on, pattern: want.pattern || null };
    const tok = ++resTok, wt = ++wantTok;
    W = me;
    showResult(Core.resultPill('accepted'));
    renderView();
    pending++;
    const deps = Object.assign({}, cmdDeps, {
      onState: onPending(tok),
    });
    let res = { results: [] };
    try { res = await Core.command(deps, S.controllers, me.ids, control, value); } catch (e) { /* not sent */ }
    pending--;
    // Each light seen to change, or that Gemstone confirmed changed (final): now that's what it
    // shows. The others keep the last state they were seen in, so the hero and each light's card
    // agree with what the lights showed. A confirmed one is held until a later reading.
    const done = wt === wantTok ? res.results.filter((x) => x.state === 'observed' || x.state === 'confirmed') : [];
    const seenIds = new Set(done.map((x) => String(x.id)));
    list.forEach((c) => {
      if (!seenIds.has(String(c.id))) return;
      const was = c.state || {};
      c.state = Object.assign({}, was, { on: me.on }, me.pattern ? { pattern: me.pattern } : {});
      const row = done.find((x) => String(x.id) === String(c.id));
      if (row.confirmed) HELD[String(c.id)] = { on: me.on, pattern: me.pattern || was.pattern || null, at: row.at };
      else delete HELD[String(c.id)];
    });
    if (W === me) W = null;
    if (tok === resTok) {
      const r = Core.resultFor(res.results, Core.seenWords(me.on, me.pattern || ((list[0] || {}).state || {}).pattern),
        confirmedTime(res.results));
      const shell = res.results.find((x) => x.code === 'no_shell');
      if (r && shell) r.line = shell.error; // outside the hub's page: say where to open it
      showResult(r);  // null (replaced by a change from elsewhere): no pill
    }
    renderView();
    if (!pending) refreshSoon(2000);
    return res;
  }

  async function play(ref, preview) {
    const ids = sel.slice(), list = selCtrls();
    if (!list.length) return;
    if (ref && ref.id) {
      const was = playsNow()[ref.id] || {};
      myPlays[ref.id] = { n: (was.n || 0) + 1, at: new Date().toISOString() };
    }
    const pattern = preview || (ref.name ? { name: ref.name } : null);
    await sendWant(list.filter((c) => ids.includes(c.id)), { on: true, pattern },
      'gemstone_play', ref.id ? { pattern: ref.id } : { color: ref.color, name: ref.name || '' });
  }

  // ------------------------------------------------------------ lights switch (off = preview on the picture only)
  // The switch mirrors the real lights (on when any selected controller is on), or the change
  // that's out to them.
  let PV = null; // { ref, pat } previewed on the picture while the lights are off
  // Create's "Show on house" try: { prevName, prevOn, undo, ids, timer } while the design is on the lights.
  let T = null;
  const lightsOn = () => selCtrls().some((c) => c.state && c.state.on);
  const wantOn = () => selCtrls().some((c) => wantOf(c).on);
  function choose(ref, pat) {
    if (wantOn()) { PV = null; play(ref, pat); return; }
    PV = { ref, pat };
    renderView();
  }
  async function setLights(on) {
    const list = selCtrls();
    if (!list.length) return;
    if (on && PV) {
      const p = PV; PV = null;
      await play(p.ref, p.pat);
    } else {
      await sendWant(list, { on: !!on }, 'power', !!on);
    }
  }
  function renderLights() {
    const on = wantOn(), busy = !!W;
    root.querySelectorAll('[data-lights]').forEach((b) => {
      b.classList.toggle('on', on);
      b.classList.toggle('busy', busy);
      if (!b.querySelector('.g-spin')) b.appendChild(h('span', 'g-spin'));
      b.querySelector('.g-st').textContent = on ? 'LIVE' : 'PREVIEW';
      b.setAttribute('aria-pressed', on ? 'true' : 'false');
      b.setAttribute('aria-busy', busy ? 'true' : 'false');
    });
    const t = $('t-hero'), c = $('c-hero');
    t.classList.toggle('g-lv', lightsOn());
    t.classList.toggle('g-pvw', !lightsOn() && !!PV);
    // Create is a fitting room: only a "Show on house" try puts it on the lights.
    c.classList.toggle('g-lv', !!T);
    c.classList.toggle('g-pvw', !T);
    c.classList.toggle('c-try', !!T);
  }
  if (!SETUP) root.querySelectorAll('[data-lights]').forEach((b) => { b.onclick = () => setLights(!lightsOn()); });
  // What the Tonight / Patterns pictures show: the preview while the lights are off, else the real lights.
  function shown(c) {
    if (PV && !lightsOn()) return { pattern: PV.pat, on: true, preview: true };
    const st = (c && c.state) || {};
    return { pattern: st.pattern, on: !!st.on, preview: false };
  }
  function heroText(list, nameId, subId, aId) {
    if (!list.length) {
      // Nothing connected: the picture, never On or Off.
      if (aId) $(aId).textContent = '';
      $(nameId).textContent = ctrls().length ? IDLE_WORD() : '—';
      $(subId).textContent = '';
      return;
    }
    const first = list[0], s = shown(first);
    if (aId) $(aId).textContent = s.preview ? 'Preview' : 'Now playing';
    if (s.preview) {
      $(nameId).textContent = s.pattern.name || 'Preview';
      $(subId).textContent = 'On the picture only · real lights unchanged';
      return;
    }
    $(nameId).textContent = Core.heroName(list);
    $(subId).textContent = Core.statusLine(list);
  }
  const playPattern = (p) => choose({ id: p.id }, p);
  const SOLIDS = [['Warm white', '#fff1e0'], ['White', '#ffffff'], ['Red', '#e3262b'], ['Orange', '#ff7a1a'], ['Gold', '#ffb800'],
    ['Green', '#1fa64a'], ['Teal', '#14b8a6'], ['Blue', '#2f6bff'], ['Purple', '#8b3dff'], ['Pink', '#ff4fa3']];
  // Must match service.solid_id: the cloud only takes UUID pattern ids.
  const solidId = (hex) => 'bd450000-0000-4000-8000-000000' + hex.slice(1).toLowerCase();
  const solidPat = (name, hex) => ({ id: solidId(hex), name, colors: [hex], animation: 'motionless', brightness: 255, speed: 0, direction: 0 });

  // ------------------------------------------------------------ cards
  function card(p, opts) {
    opts = opts || {};
    const c = h('div', 'g-card');
    c.setAttribute('role', 'button');
    const pv = h('div', 'pv'); const cv = h('canvas');
    cv.width = 540; cv.height = 224; cv.style.objectFit = 'cover';
    pv.appendChild(cv); c.appendChild(pv);
    strip(cv, p, 1.3);
    const first = selCtrls()[0], want = wantOf(first);
    if (PV && !lightsOn() && PV.pat.id === p.id) {
      c.classList.add('g-pvw'); pv.appendChild(h('span', 'pl g-pvb', 'PREVIEW'));
    } else if (first && want.on && want.pattern && want.pattern.id === p.id) {
      c.classList.add('on'); pv.appendChild(h('span', 'pl' + (W ? ' busy' : ''), 'LIVE'));
    }
    const info = designInfo(p);
    const cb = h('div', 'g-cb');
    const nm = h('div', 'g-cn', titleTidy(p.name, p.animation, !info.stock));
    nm.title = p.name;
    const cm = h('div', 'g-cm'), cmt = h('div', 'g-cmt');
    if (!info.stock) {
      const own = h('span', 'g-own' + (info.guest ? ' guest' : ''), info.guest ? '👤' : '🏠');
      own.appendChild(h('span', 'g-ownl', info.guest ? ' Guest' : ' Custom'));
      cmt.append(own, document.createTextNode(' · '));
    }
    cmt.appendChild(document.createTextNode(pretty(p.animation || 'motionless')));
    cm.appendChild(cmt);
    if (isFav(p)) {
      const hp = h('span', 'g-hp', '♥');
      hp.setAttribute('aria-label', 'Favourite');
      cm.appendChild(hp);
    }
    const dots = h('button', 'g-dots', '⋯');
    dots.setAttribute('aria-label', 'More options');
    dots.setAttribute('data-pop', '');
    dots.onclick = (e) => { e.stopPropagation(); if (!pop.hidden && pop._for === p.id) { closePop(); return; } openCardMenu(dots, p); };
    cm.appendChild(dots);
    cb.append(nm, cm);
    c.appendChild(cb);
    // Press and hold opens the same menu; the tap that ends it doesn't play.
    let lpT = null, lpX = 0, lpY = 0, held = false;
    const cancel = () => { clearTimeout(lpT); lpT = null; };
    c.addEventListener('pointerdown', (e) => {
      held = false;
      if (e.button || e.target.closest('.g-dots')) return;
      lpX = e.clientX; lpY = e.clientY;
      cancel();
      lpT = setTimeout(() => { lpT = null; held = true; openCardMenu(c, p); }, 500);
    });
    c.addEventListener('pointermove', (e) => { if (lpT && Math.hypot(e.clientX - lpX, e.clientY - lpY) > 10) cancel(); });
    ['pointerup', 'pointercancel', 'pointerleave'].forEach((ev) => c.addEventListener(ev, cancel));
    c.addEventListener('contextmenu', (e) => { if (held || lpT) e.preventDefault(); });
    c.onclick = () => { if (held) { held = false; return; } playPattern(p); };
    return c;
  }
  // What a design is and what this user may do with it. Library patterns aren't in OURS: stock.
  function designInfo(p) {
    const mine = OURS && OURS.patterns.find((q) => q.id === p.id);
    const stock = !mine || !!mine.stock;
    const guest = !!(mine && mine.guest);
    return { mine, stock, guest, canEdit: !stock && (S.admin || guest), canDelete: !stock && (S.admin || guest) };
  }
  function openCardMenu(anchor, p) {
    const info = designInfo(p);
    openPop(anchor, (m) => {
      m._for = p.id;
      const hd = h('div', 'g-cmh', p.name || 'Untitled');
      if (!info.stock) hd.appendChild(h('small', '', info.guest ? 'Guest design' : 'Custom design'));
      m.appendChild(hd);
      m.appendChild(popItem(info.canEdit ? '✏️ Edit' : '✏️ Edit a copy', '', () => { closePop(); openCreate(p); }));
      const fav = isFav(p);
      m.appendChild(popItem(fav ? '♥ Remove from favourites' : '♡ Add to favourites', '', () => { closePop(); setFav(p, !fav); }));
      if (info.canDelete) {
        m.appendChild(h('hr'));
        m.appendChild(popItem('🗑 Delete', 'g-cdel', () => deleteDesign(p)));
      }
    }, 'g-cmenu');
  }
  // The card goes (and the Undo toast shows) straight away; the cloud delete,
  // which takes a few seconds, goes out behind it. The lights are left alone.
  async function deleteDesign(p, then) {
    closePop();
    const back = dropOurs(p.id);
    let undone = false;
    const req = api(url('designDelete'), { id: p.id });
    if (then) then();
    renderView();
    toast(['Deleted “', { b: p.name || 'Untitled' }, '”'], false, { label: 'Undo', onTap: () => { undone = true; restoreDesign(req, back); } });
    pending++;
    try {
      await req;
    } catch (e) {
      if (e.status !== 404 && !undone) { back(); fail(e); }
    } finally { gone.delete(p.id); pending--; reloadOursSoon(); }
  }
  // Undo shows the card again at once and restores it once the delete has gone through.
  async function restoreDesign(req, back) {
    back();
    renderView();
    pending++;
    try {
      let r;
      try { r = await req; } catch (e) { return; } // the delete never happened
      try {
        await api(url('designRestore'), { token: r.token });
        toast(['Restored ', { b: r.name || 'the design' }]);
      } catch (e) { fail(e.status === 404 ? new Error('Too late to undo') : e); }
    } finally { pending--; reloadOursSoon(); }
  }
  // Takes a design off the screen until the next load; the returned function puts it back.
  function dropOurs(id) {
    gone.add(id);
    const list = (OURS && OURS.patterns) || [];
    const i = list.findIndex((q) => q.id === id);
    const item = i >= 0 ? list.splice(i, 1)[0] : null;
    return () => {
      gone.delete(id);
      const now = (OURS && OURS.patterns) || [];
      if (item && !now.some((q) => q.id === id)) now.splice(Math.min(i, now.length), 0, item);
    };
  }
  // Reload once every write is done, so a half-finished delete or restore isn't shown.
  let oursT = null;
  function reloadOursSoon() {
    clearTimeout(oursT);
    oursT = setTimeout(async () => {
      if (pending) return;
      try { await loadOurs(true); } catch (e) { /* shown on the next refresh */ }
      if (!pending) { renderView(); refreshSoon(2000); }
    }, 300);
  }
  function solidTile(name, hex) {
    const b = h('button', 'solid');
    const i = h('i'); i.style.background = hex; i.style.boxShadow = '0 0 18px ' + hex;
    b.append(i, document.createTextNode(name));
    b.onclick = () => choose({ kind: 'solid', color: hex, name }, solidPat(name, hex));
    return b;
  }

  // ------------------------------------------------------------ views
  const VIEWS = ['tonight', 'create', 'plan'];
  let view = SETUP ? 'setup' : 'tonight';
  const scenes = {};
  const insets = new Map();
  function heroScene(key, el, opts) {
    if (!scenes[key]) scenes[key] = new Scene(el, opts);
    return scenes[key];
  }
  function routeFromHash() {
    let v = (location.hash || '').replace('#', '');
    // The old Patterns page is now the "All patterns" part of Tonight.
    const toAll = v === 'patterns';
    if (!VIEWS.includes(v) || (v === 'plan' && !$('v-plan'))) v = 'tonight';
    if (T && view === 'create' && v !== 'create') endTry(true, true);
    view = v;
    closePop();
    renderView();
    if (toAll) requestAnimationFrame(scrollToAll);
  }
  if (!SETUP) window.addEventListener('hashchange', routeFromHash);

  function renderShell() {
    root.querySelectorAll('.ri').forEach((a) => a.classList.toggle('on', a.dataset.view === view));
    root.classList.toggle('in-create', view === 'create');  // the toast sits above "Show on house"
    VIEWS.forEach((v) => { const sec = $('v-' + v); if (sec) sec.hidden = v !== view; });
    renderMsg();
  }
  function renderMsg() {
    const msg = $('gs-msg');
    msg.textContent = '';
    if (!S.configured) {
      msg.append(h('b', '', 'Gemstone isn\u2019t set up yet. '),
        document.createTextNode(S.admin ? 'Enter the Gemstone account email and password in this app\u2019s Settings.'
          : 'Ask an admin to enter the Gemstone account in this app\u2019s Settings.'));
    } else if (S.error) {
      msg.append(h('b', '', S.error + '. '), document.createTextNode('Trying again shortly\u2026'));
    } else if (!ctrls().length) {
      msg.append(h('b', '', 'No controllers found. '), document.createTextNode('Add your lights in the Gemstone app first.'));
    }
    msg.hidden = !msg.textContent;
    // Lights the hub hasn't connected yet show what they're doing but can't be changed.
    const wait = $('gs-wait'), idle = idleCtrls();
    if (wait) {
      wait.hidden = SETUP || !S.configured || !idle.length;
      $('gs-wait-text').textContent = Core.waitNote(idle.map((c) => c.name), !!S.admin);
    }
    root.classList.toggle('gs-waiting', !!ctrls().length && !live().length);
  }

  function renderView() {
    fixSel();
    if (SETUP) {
      renderMsg();
      $('v-setup').hidden = !S.configured || !ctrls().length;
      renderSetup();
      return;
    }
    renderShell();
    renderChips();
    renderLights();
    if (view === 'tonight') { renderTonight(); syncPinned(); }
    else if (view === 'create') renderCreate();
    else if (view === 'plan' && window.GemstonePlan) window.GemstonePlan.show(S);
    if (view !== 'tonight') setPinned(false);
  }

  // ------------------------------------------------------------ tonight
  let bright = null, brightTimer = null, brightLive = false, brightTok = 0;
  // The brightness last set on this pattern: the slider stays there (it never moves back on its
  // own) until another pattern plays.
  let brightSet = null; // { pct, pid }
  // While the brightness slider is moving the pictures follow it before the lights do.
  const withBright = (p) => (brightLive && p && bright != null
    ? Object.assign({}, p, { brightness: Math.round(Math.max(1, bright) * 255 / 100) }) : p);
  function renderTonight() {
    const list = selCtrls(), first = list[0];
    const sc = heroScene('t', $('t-hero'));
    sc.set(first);
    const st = (first && first.state) || {};
    heroText(list, 't-name', 't-sub', 't-a');
    // insets for the other selected controllers
    // Insets (and their canvases) are kept per controller and only updated,
    // so re-rendering doesn't pile up canvases on the display.
    const ins = $('t-insets'), want = list.slice(1).concat(idleCtrls()).slice(0, 3);
    const keep = new Set(want.map((c) => c.id));
    insets.forEach((v, id) => { if (!keep.has(id)) insets.delete(id); });
    want.forEach((c, i) => {
      let it = insets.get(c.id);
      if (!it) {
        const b = h('button', 'inset');
        const pic = h('div', 'pic'); b.appendChild(pic);
        const lb = h('div', 'lb'), tx = h('div'), nm = h('b'), sub = h('small'), dot = h('span', 'dot');
        tx.append(nm, sub); lb.append(tx, dot); b.appendChild(lb);
        b.onclick = () => {
          if (!ctrlById(c.id) || !ctrlById(c.id).connected) { flashWait(); return; }
          sel = [c.id].concat(sel.filter((x) => x !== c.id)); saveSel(); renderView();
        };
        b._scene = new Scene(pic, { small: true });
        it = { b, nm, sub, dot };
        insets.set(c.id, it);
      }
      it.b._c = c;
      it.nm.textContent = c.name;
      it.b.classList.toggle('idle', !c.connected);
      // A light that isn't connected never says On or Off and has no dot.
      const lab = Core.lightLabel(c, !!S.admin);
      it.sub.textContent = lab.text;
      it.dot.hidden = !lab.dot;
      it.dot.style.background = lab.dot === 'on' ? '#3ddc84' : '';
      it.dot.style.boxShadow = lab.dot === 'on' ? '0 0 8px #3ddc84' : '';
      it.b._scene.set(c);
      if (ins.children[i] !== it.b) ins.insertBefore(it.b, ins.children[i] || null);
    });
    while (ins.children.length > want.length) ins.lastChild.remove();
    const anyOn = list.some((c) => c.state && c.state.on);
    if (bright == null || !brightTimer) {
      const p = st.pattern;
      if (brightSet && !(p && p.id === brightSet.pid)) brightSet = null;
      setSlider($('t-bslider'), brightSet ? brightSet.pct : p ? Math.round(p.brightness * 100 / 255) : 100);
    }
    setSlider($('m-bslider'), sliders.get($('t-bslider')).value);
    ['t-bslider', 'm-bslider'].forEach((id) => $(id).classList.toggle('dis', !anyOn));
    $('t-bval').textContent = $('m-bval').textContent = anyOn ? sliders.get($('t-bslider')).value + '%' : '—';
    heroText(list, 'm-name', 'm-sub', 'm-k');
    renderMiniScene(first);
    renderMiniDots();
    renderSched();
    renderEvent();
    renderRecent();
    renderFavs();
    renderAll();
  }

  // Tonight's schedule: Autopilot's sunset-relative on time and its off time.
  const OFF_MIN = -120, OFF_MAX = 120, OFF_STEP = 5, GUEST_LAST = '22:00', NIGHT_ENDS = '06:00';
  const atToday = (t) => { const [hh, mm] = t.split(':').map(Number); const d = new Date(); d.setHours(hh, mm, 0, 0); return d; };
  const signed = (n) => (n < 0 ? '−' : '+') + Math.abs(n);
  function onLabel(sc) {
    if (sc.on_time === 'sunset') return '🌅 Sunset' + (sc.on_offset ? ' ' + signed(sc.on_offset) : '');
    if (sc.on_time === 'sunrise') return '🌄 Sunrise' + (sc.on_offset ? ' ' + signed(sc.on_offset) : '');
    return '🕔 ' + fmtTime(atToday(sc.on_time));
  }
  // When tonight's lights go off: an off time before morning is after midnight.
  function offAt(sc) {
    if (!/^\d\d:\d\d$/.test(sc.off_time || '')) return null;
    const d = atToday(sc.off_time), now = new Date();
    const late = sc.off_time < NIGHT_ENDS, early = hhmm(now) < NIGHT_ENDS;
    if (late && !early) d.setDate(d.getDate() + 1);
    if (!late && early) d.setDate(d.getDate() - 1);
    return d;
  }
  function leftTxt(ms) {
    const m = Math.max(1, Math.round(ms / 60e3)), hh = Math.floor(m / 60);
    return (hh ? hh + 'h ' : '') + (m % 60) + 'm';
  }
  let schedBusy = 0;  // schedule changes not yet handed to the lights (accepted, not dispatched)
  // A schedule change the hub handed to Gemstone ("Sent"; Gemstone doesn't confirm schedules): the chip
  // shows it, framed by the Sent toast, until the next reading of Gemstone's schedule (UX).
  let schedSent = null;
  const schedShown = () => (schedSent && S.schedule ? applySched(clone(S.schedule), schedSent) : S.schedule);
  // The schedule being edited (the sunset stepper), not sent yet. ``S.schedule`` is only ever what Gemstone
  // was read as or what the hub answered for: the chip never shows a request as if it were the schedule.
  let schedDraft = null;
  // ``body`` (a schedule change) applied to a schedule copy ``sc``: the same rule for a draft and an answer.
  function applySched(sc, body) {
    if ('dark' in body) sc.dark = body.dark ? { until: '' } : null;
    if ('off_time' in body) sc.off_time = body.off_time;
    if ('on_offset' in body) {
      sc.on_offset = body.on_offset;
      if (sc.on_time !== 'sunrise') sc.on_time = 'sunset';
      if (sc.sunset) { const t = atToday(sc.sunset); t.setMinutes(t.getMinutes() + sc.on_offset); sc.on_at = hhmm(t); }
    }
    return sc;
  }
  // The chip's first line and its caret. While a change is out the caret's place holds the spinner (UX):
  // the label stays, the chip keeps its size.
  function schedLabel(text) {
    const a = $('t-sched-a');
    a.textContent = text + ' ';
    const c = h('span', 't-caret' + (schedBusy ? ' busy' : ''), schedBusy ? '' : '▾');
    c.setAttribute('aria-hidden', 'true');
    a.appendChild(c);
  }
  function renderSched() {
    const sc = schedShown(), sn = S.schedule_now, b = $('t-sched');
    // A schedule change out to the lights: the chip spins until the hub answers (nothing is claimed yet).
    b.classList.toggle('busy', !!schedBusy);
    b.setAttribute('aria-busy', schedBusy ? 'true' : 'false');
    // A schedule that has the lights now or later tonight owns the pill, not Autopilot.
    if (sn && sn.until) {
      b.hidden = false;
      b.classList.remove('off');
      const now = new Date(), until = new Date(sn.until), starts = sn.starts ? new Date(sn.starts) : null;
      schedLabel((starts ? fmtTime(starts) : 'Now') + ' → ' + fmtTime(until));
      $('t-sched-b').textContent = '\u{1F4C5} ' + sn.name + ' \u00b7 '
        + (starts ? 'on at ' + fmtTime(starts) : 'off in ' + leftTxt(until - now));
      return;
    }
    b.hidden = !sc;
    if (!sc) return;
    b.classList.toggle('off', !!sc.dark);
    if (sc.dark) {
      // "Lights stay off tonight" is for tonight only (the connector keeps them off until morning).
      schedLabel('🌙 Off tonight');
      $('t-sched-b').textContent = 'Comes on again tomorrow';
      return;
    }
    const off = offAt(sc);
    schedLabel(onLabel(sc) + ' → ' + (off ? fmtTime(off) : '—'));
    const now = new Date(), on = sc.on_at ? atToday(sc.on_at) : null;
    // The card never says the lights are off (or still to come on) while one is on: someone turned them on
    // outside Autopilot's hours, or its off didn't take.
    const lit = ctrls().some((c) => c.connected && c.state && c.state.on);
    let sub;
    if (!sc.autopilot) sub = 'Autopilot is off';
    else if (off && now >= off) sub = lit ? 'On now \u00b7 Schedule is done for tonight' : 'Off for the night';
    else if (on && now < on && hhmm(now) >= NIGHT_ENDS) sub = lit ? 'On now \u00b7 Schedule starts at ' + fmtTime(on) : 'Comes on at ' + fmtTime(on);
    else if (off) sub = 'On · off in ' + leftTxt(off - now);
    else sub = 'On';
    $('t-sched-b').textContent = sub;
  }
  // Guests: off strictly after tonight's on time (or the fallback without a sunset), by GUEST_LAST.
  const core = window.GemstoneCore;
  const nightMin = core.nightMin;
  const guestAfter = (sc) => core.guestAfter(sc, S.guest_fallback);
  const offOptions = (sc) => core.offTimeOptions(sc, { admin: !!S.admin, guestFallback: S.guest_fallback });
  function buildSched(p) {
    buildSchedRows(p);
    // While a change is out to the lights its controls stay where they were put, and wait.
    p.setAttribute('aria-busy', schedBusy ? 'true' : 'false');
    if (schedBusy) p.querySelectorAll('button, select').forEach((x) => { x.disabled = true; });
  }
  function buildSchedRows(p) {
    // While a change is out the popover shows the schedule as it is (busy), not the request.
    const sc = (!schedBusy && schedDraft) || schedShown(), sn = S.schedule_now;
    if (sn && sn.until) {
      p.appendChild(h('div', 'g-schh', '')).appendChild(h('b', '', '\u{1F4C5} ' + sn.name));
      p.appendChild(h('div', 'g-schn', (sn.starts ? 'Runs tonight ' + fmtTime(new Date(sn.starts)) : 'Running now')
        + ' until ' + fmtTime(new Date(sn.until)) + '.'));
      p.appendChild(h('div', 'g-schs', S.admin ? 'Change it on the Plan tab.'
        : 'Playing a design takes over until the next schedule starts.'));
      return;
    }
    const hd = h('div', 'g-schh');
    const hb = hd.appendChild(h('b', '', 'Schedule'));
    // The phone's popover covers the chip: its heading spins instead while a change is out (UX).
    if (schedBusy) { const sp = h('span', 'g-spin g-schspin'); sp.setAttribute('aria-hidden', 'true'); hb.appendChild(sp); }
    const tg = h('button', 'g-tg' + (sc.dark ? '' : ' on'));
    tg.setAttribute('aria-label', sc.dark ? 'Schedule off tonight' : 'Schedule on');
    tg.appendChild(h('span', 'g-sw'));
    tg.onclick = () => setSchedule({ dark: !sc.dark });
    hd.appendChild(tg);
    p.appendChild(hd);
    if (sc.dark) {
      p.appendChild(h('div', 'g-schn', "Lights stay off tonight. They follow the schedule again tomorrow, or when someone turns them on."));
      return;
    }
    if (!sc.autopilot) p.appendChild(h('div', 'g-schn', 'Autopilot is off, so the lights only come on by hand.'));
    const r1 = h('div', 'g-schr');
    r1.appendChild(h('span', 'g-schl', 'On at sunset'));
    const st = h('div', 'g-step');
    const minus = h('button', '', '−'), plus = h('button', '', '+');
    st.append(minus, h('span', '', (sc.on_offset ? signed(sc.on_offset) : '0') + ' min'), plus);
    minus.disabled = sc.on_offset <= OFF_MIN;
    plus.disabled = sc.on_offset >= OFF_MAX;
    minus.onclick = () => nudgeOffset(-OFF_STEP);
    plus.onclick = () => nudgeOffset(OFF_STEP);
    r1.appendChild(st);
    p.appendChild(r1);
    if (sc.on_at) p.appendChild(h('div', 'g-schs', 'Today: lights on at ' + fmtTime(atToday(sc.on_at))));
    const r2 = h('div', 'g-schr');
    r2.appendChild(h('span', 'g-schl', 'Off at'));
    const s = h('select', 'g-sel');
    const opts = offOptions(sc);
    opts.forEach((t) => {
      const o = h('option', '', fmtTime(atToday(t)) + (t < NIGHT_ENDS ? ' (after midnight)' : ''));
      o.value = t;
      if (t === sc.off_time) o.selected = true;
      s.appendChild(o);
    });
    s.disabled = !opts.length;
    if (!opts.length) s.appendChild(h('option', '', 'No times left before ' + fmtTime(atToday(GUEST_LAST))));
    s.onchange = () => setSchedule({ off_time: s.value });
    r2.appendChild(s);
    p.appendChild(r2);
    if (!S.admin) p.appendChild(h('div', 'g-schs', 'Guests: lights off after they come on, by '
      + fmtTime(atToday(GUEST_LAST)) + ' at the latest'));
  }
  function redrawSched() {
    if (!pop.hidden && pop.classList.contains('g-schp')) { pop.textContent = ''; buildSched(pop); }
  }
  let nudgeT = null;
  function nudgeOffset(d) {
    if (schedBusy) return;
    // The stepper edits a draft; the chip keeps the schedule as it is until the hub answers.
    const sc = schedDraft || (schedDraft = clone(schedShown()));
    applySched(sc, { on_offset: clamp(sc.on_offset + d, OFF_MIN, OFF_MAX) });
    // A guest's off time must stay after the new on time: snap to the first valid option.
    if (!S.admin && sc.off_time && nightMin(sc.off_time) <= nightMin(guestAfter(sc))) {
      const first = offOptions(sc)[0];
      if (first) sc.off_time = first;
    }
    redrawSched();
    clearTimeout(nudgeT);
    nudgeT = setTimeout(() => {
      const want = schedDraft; schedDraft = null;
      if (!want) return;
      const body = { on_offset: want.on_offset };
      if (want.off_time !== schedShown().off_time) body.off_time = want.off_time;
      setSchedule(body);
    }, 700);
  }
  // Tonight's schedule and "Lights stay off tonight". The chip and popover keep showing the schedule as
  // it is, with a spinner (schedBusy), until the hub hands the change to Gemstone; nothing is claimed
  // before that. Then (UX): the spinner stops, the popover comes back, the chip shows the change framed
  // by the neutral "Sent" toast (Gemstone doesn't confirm schedules). A later answer replaces it: done
  // (one line, the usual words), red "Not sent" / "Try again." (or the P1 paused words), amber "Not
  // confirmed", and the chip goes back. The hero shows the lights off only for a light seen or confirmed
  // off, like a play.
  function schedSentToast(body) {
    const sc = applySched(clone(S.schedule || {}), body), fmt = (t) => fmtTime(atToday(t));
    let what, at;
    if ('dark' in body) {
      at = sc.on_at;
      what = body.dark ? 'Lights stay off tonight' : 'Lights come on at ' + (at ? fmt(at) : 'sunset');
    } else if ('on_offset' in body) {
      at = sc.on_at;
      what = 'Lights come on at ' + (at ? fmt(at) : 'sunset');
    } else {
      at = body.off_time;
      what = 'Lights go off at ' + fmt(at);
    }
    let check = Core.checkLightsAt(at, hhmm(new Date()), fmt);
    // Staying off once tonight's on time has passed (UX): the lights should be off already.
    if (body.dark && Core.stayOffPassed(at, hhmm(new Date()))) check = 'Check that the lights are off now.';
    // The phone: "Sent" / "Check the lights at 9 PM." (no room for the rest).
    toast(PHONE.matches ? [{ b: 'Sent' }, { line: check }]
      : [{ b: 'Sent' }, ' \u00b7 ' + what, { line: Core.NO_SCHED_ACK + check }], 'sent');
  }
  // Only the newest schedule change's result counts (a guest can edit again once one is Sent): an older
  // one's answer, superseded or not, never touches the chip, the schedule or the toasts.
  let schedGen = 0;
  async function setSchedule(body) {
    clearTimeout(nudgeT);
    schedDraft = null;
    const mine = {}, gen = ++schedGen, newest = () => gen === schedGen;
    let busy = true, told = false;
    const unbusy = () => { if (busy) { busy = false; schedBusy--; } };
    const sent = () => {
      unbusy();
      if (!newest()) return;
      schedSent = Object.assign({}, schedSent, body, { _by: mine });
      if (!told) { told = true; schedSentToast(body); }
      renderView(); redrawSched();
    };
    // Handed to Gemstone (dispatched, still pending): "Sent" now; a later answer can still replace it.
    const deps = Object.assign({}, cmdDeps, {
      onState: (st) => { if (Core.pendingPhase(st) === 'dispatched') sent(); },
    });
    schedBusy++;
    pending++;
    renderView(); redrawSched();
    let res = null;
    try {
      if ('dark' in body) {
        res = await Core.command(deps, S.controllers, connectedIds(ctrls().map((c) => c.id)),
          'gemstone_dark_tonight', !!body.dark);
      } else {
        const a = Core.anchor(S.controllers);
        if (a) {
          const v = {};
          if ('on_offset' in body) v.on_offset = body.on_offset;
          if ('off_time' in body) v.off_time = body.off_time;
          res = await Core.command(deps, S.controllers, [a], 'gemstone_tonight', v);
        }
      }
    } finally { unbusy(); pending--; }
    const results = (res && res.results) || [];
    const drop = () => { if (schedSent && schedSent._by === mine) schedSent = null; };
    if (!newest()) {
      // A newer change is out or answered: this answer is stale. The next reading reconciles.
      if (!pending) refreshSoon(2000);
      return;
    }
    const phase = Core.resultPhase(results);
    if (phase === 'superseded') {
      // Replaced by a change from elsewhere: claim nothing; the next reading shows what won.
      drop();
      renderView(); redrawSched();
      if (!pending) refreshSoon(0);
      return;
    }
    const done = results.filter((x) => x.state === 'observed' || x.state === 'confirmed');
    if (body.dark) {
      done.forEach((row) => {
        const c = ctrlById(row.id);
        if (!c) return;
        c.state = Object.assign({}, c.state, { on: false });
        if (row.confirmed) HELD[String(c.id)] = { on: false, pattern: null, at: row.at };
        else delete HELD[String(c.id)];
      });
    }
    if (!res) {
      drop();
      toast('Waiting to connect', true);
    } else if (phase === 'seen' || phase === 'confirmed') {
      drop();
      if (S.schedule) applySched(S.schedule, body);
      // Done: one line, the usual words (UX: no "Confirmed by" on a schedule).
      if ('dark' in body) toast(body.dark ? 'Lights stay off tonight' : 'Schedule back on');
      else if ('off_time' in body) toast(['Lights go off at ', { b: fmtTime(atToday(body.off_time)) }]);
      else if (S.schedule && S.schedule.on_at) toast(['Lights come on at ', { b: fmtTime(atToday(S.schedule.on_at)) }]);
    } else if (phase === 'sent') {
      sent();  // an older hub's final dispatched, or the hub's final word after the pending one
    } else {
      drop();
      const r = Core.resultFor(results);
      const shell = results.find((x) => x.code === 'no_shell');
      if (shell) r.line = shell.error;  // outside the hub's page: say where to open it
      if (r.tone === 'warn') {
        // It may or may not have taken: the schedule's words, not the lights' (UX).
        r.line = PHONE.matches ? 'Check the schedule, then try again.'
          : 'The schedule may not have changed. Check it, then try again.';
      }
      toast([{ b: r.pill }, { line: r.line }], r.tone === 'warn' ? 'warn' : true);
    }
    renderView(); redrawSched();
    if (!pending) refreshSoon(2000);
  }

  // Autopilot's event tonight (a holiday or a game): its patterns, folded away until asked for.
  // Whether it's open is remembered across reloads.
  const EV_KEY = 'gemstone.eventBar.expanded';
  let evOpen = false;
  try { evOpen = localStorage.getItem(EV_KEY) === '1'; } catch (e) { /* private mode */ }
  // A schedule that will take the lights back after an override (the pill covers one that has them).
  function renderSchNow() {
    const sn = S.schedule_now, box = $('t-sch');
    box.hidden = !sn || !sn.resumes;
    if (box.hidden) return;
    const when = (iso) => {
      const d = new Date(iso), today = new Date();
      const day = d.toDateString() === today.toDateString() ? ''
        : d.toLocaleDateString(undefined, { weekday: 'short' }) + ' ';
      return day + fmtTime(d);
    };
    $('t-sch-text').textContent = '\u{1F4C5} ' + sn.name + ' resumes ' + when(sn.resumes);
  }
  function renderEvent() {
    renderSchNow();
    const ev = S.tonight_event, box = $('t-ev');
    box.hidden = !ev;
    if (!ev) return;
    $('t-ev-name').textContent = (ev.emoji ? ev.emoji + ' ' : '') + ev.name;
    const pats = ev.patterns || [];
    const dots = $('t-ev-dots'), cols = [];
    pats.forEach((p) => (p.colors || []).forEach((c) => { if (!cols.includes(c)) cols.push(c); }));
    if (dots._key !== cols.join()) {
      dots._key = cols.join(); dots.textContent = '';
      cols.slice(0, 5).forEach((c) => { const i = h('i'); i.style.background = c; dots.appendChild(i); });
    }
    $('t-ev-n').textContent = pats.length + (pats.length === 1 ? ' pattern' : ' patterns');
    $('t-ev-x').textContent = evOpen ? 'Hide ▴' : 'Show ▾';
    $('t-evh').setAttribute('aria-expanded', evOpen ? 'true' : 'false');
    const row = $('t-evrow');
    row.hidden = !evOpen;
    if (!evOpen) return;
    const first = selCtrls()[0], fs = (first && first.state) || {};
    const key = JSON.stringify([ev.id, pats.map((p) => p.id), PV && !lightsOn() ? PV.pat.id : null,
      fs.on && fs.pattern ? fs.pattern.id : null]);
    if (row._key === key && row.children.length) return;
    row._key = key;
    row.textContent = '';
    pats.forEach((p) => row.appendChild(card(p)));
  }
  // Recently played strip: the last patterns played from any screen, newest first.
  async function renderRecent() {
    const wrap = $('t-recent-w'), row = $('t-recent');
    if (!S.configured || !ctrls().length) { wrap.hidden = true; return; }
    let o;
    try { o = await loadOurs(); } catch (e) { wrap.hidden = true; return; }
    if (view !== 'tonight') return;
    const byId = new Map((LIB || []).concat(o.patterns).map((p) => [p.id, p]));
    const plays = playsNow();
    const pats = Object.keys(plays).filter((id) => byId.has(id))
      .sort((a, b) => String(plays[b].at || '').localeCompare(String(plays[a].at || '')))
      .slice(0, GROUP_PAGE).map((id) => byId.get(id));
    wrap.hidden = !pats.length;
    if (pats.length) fillCards(row, pats);
  }
  // Favourites strip: hearted patterns only.
  async function renderFavs() {
    const row = $('t-favs');
    if (!S.configured || !ctrls().length) { row.textContent = ''; return; }
    let pats = [];
    try {
      pats = (await loadOurs()).patterns.filter((p) => p.fav);
    } catch (e) { row.textContent = ''; row.appendChild(h('div', 'empty', e.message)); return; }
    if (view !== 'tonight') return;
    if (!pats.length) {
      if (row._key !== 'empty') { row._key = 'empty'; row.textContent = ''; row.appendChild(h('div', 'empty', 'No favourites yet — tap ⋯ on any pattern below.')); }
      return;
    }
    fillCards(row, orderGroup(pats, ORDER_PLAYS).slice(0, GROUP_PAGE), '');
  }
  // Only rebuild the cards when what they show has changed.
  function cardsKey(pats) {
    const first = selCtrls()[0], fs = (first && first.state) || {};
    return JSON.stringify([pats.map((p) => [p.id, p.name, p.animation, p.colors, p.params || null, p.background || null, isFav(p), !!p.stock, !!p.guest]),
      PV && !lightsOn() ? PV.pat.id : null, fs.on && fs.pattern ? fs.pattern.id : null]);
  }
  function fillCards(el, pats, empty, opts) {
    const key = cardsKey(pats) + (empty || '') + JSON.stringify(opts || {});
    if (el._key === key && el.children.length) return;
    el._key = key;
    // Swap in one go: an emptied grid would shrink the page and clamp its scroll for a frame.
    if (!pats.length && empty) { el.replaceChildren(h('div', 'empty', empty)); return; }
    el.replaceChildren(...pats.map((p) => card(p, opts)));
  }

  // ------------------------------------------------------------ favourites (the ♡ on every card)
  const favOver = new Map(); // id -> fav, shown until the saved list catches up
  function isFav(p) {
    if (favOver.has(p.id)) return favOver.get(p.id);
    const mine = OURS && OURS.patterns.find((q) => q.id === p.id);
    return !!(mine ? mine.fav : p.fav);
  }
  async function setFav(p, fav) {
    const saved = OURS && OURS.patterns.some((q) => q.id === p.id);
    favOver.set(p.id, fav);
    renderView();
    pending++;
    try {
      await api(url('fav'), { id: p.id, fav });
      toast(fav ? (saved ? ['Added ', { b: p.name }, ' to favourites'] : ['Saved ', { b: p.name }, ' to your patterns ♥'])
        : ['Removed ', { b: p.name }, ' from favourites']);
      await loadOurs(true);
    } catch (e) { fail(e); }
    finally { favOver.delete(p.id); pending--; renderView(); if (!pending) refreshSoon(2000); }
  }

  // ------------------------------------------------------------ all patterns (chips + grid) and the library
  // Collapsible groups of at most GROUP_PAGE cards, "Show more" for the rest.
  // Open/closed is remembered per group; folders start open, library categories closed.
  const GRP_KEY = 'gs-grp';
  let grpOver = {};
  try { grpOver = JSON.parse(localStorage.getItem(GRP_KEY) || '{}') || {}; } catch (e) { grpOver = {}; }
  const grpMore = {}; // group key -> cards shown
  const grpIsOpen = (g) => (g.key in grpOver ? !!grpOver[g.key] : g.open !== false);
  function setGrpOpen(keys, open) {
    keys.forEach((k) => { grpOver[k] = open; });
    try { localStorage.setItem(GRP_KEY, JSON.stringify(grpOver)); } catch (e) { /* private mode */ }
  }
  // groups: [{ key, name, pats, open (default), head (false: no header) }], pats already ordered.
  function fillGroups(box, groups, rerender, empty) {
    if (!box._groups || box._key !== 'groups') { box._groups = new Map(); box._key = 'groups'; box._order = ''; box.replaceChildren(); }
    const m = box._groups;
    if (!groups.length) {
      m.clear(); box._order = '';
      if (empty) box.replaceChildren(h('div', 'empty', empty));
      return;
    }
    groups.forEach((g) => {
      let n = m.get(g.key);
      if (!n) {
        n = { wrap: h('div', 'g-fold'), head: h('button', 'g-fh'), body: h('div', 'g-grid'), more: h('button', 'g-more') };
        n.head.onclick = () => { setGrpOpen([g.key], !n.wrap.classList.contains('closed') ? false : true); rerender(); };
        n.more.onclick = () => { grpMore[g.key] = (grpMore[g.key] || GROUP_PAGE) + GROUP_PAGE; rerender(); };
        n.wrap.append(n.head, n.body, n.more);
        m.set(g.key, n);
      }
      const open = g.head === false || grpIsOpen(g);
      n.head.hidden = g.head === false;
      const hk = g.name + '|' + g.pats.length;
      if (n.head._key !== hk) {
        n.head._key = hk;
        n.head.replaceChildren(h('span', 'chev', '▾'), document.createTextNode(g.name), h('em', '', String(g.pats.length)));
      }
      n.head.setAttribute('aria-expanded', open ? 'true' : 'false');
      n.wrap.classList.toggle('closed', !open);
      if (!open) return;
      const lim = grpMore[g.key] || GROUP_PAGE;
      fillCards(n.body, g.pats.slice(0, lim), g.empty);
      const left = g.pats.length - lim;
      n.more.hidden = left <= 0;
      if (left > 0) n.more.textContent = 'Show ' + Math.min(GROUP_PAGE, left) + ' more · ' + left + ' left';
    });
    const order = groups.map((g) => g.key).join('\n');
    if (box._order !== order) {
      box._order = order;
      const keep = new Set(groups.map((g) => g.key));
      [...m.keys()].forEach((k) => { if (!keep.has(k)) m.delete(k); });
      box.replaceChildren(...groups.map((g) => m.get(g.key).wrap));
    }
  }
  let cat = '';
  async function renderAll() {
    const grid = $('t-grid'), chips = $('t-chips'), cx = $('t-cx');
    if (!S.configured || !ctrls().length) { grid.textContent = ''; grid._key = ''; chips.textContent = ''; $('t-count').textContent = ''; cx.hidden = true; return; }
    let o;
    try { o = await loadOurs(); } catch (e) { grid.textContent = ''; grid._key = ''; grid.appendChild(h('div', 'empty', e.message)); return; }
    if (view !== 'tonight') return;
    const folders = o.folders.filter((f) => f.count || f.guest);
    if (cat && cat !== 'solid' && !folders.some((f) => f.id === cat)) cat = '';
    const list = [{ id: '', name: 'All', count: o.patterns.length }].concat(folders,
      [{ id: 'solid', name: 'Solid colours', count: SOLIDS.length }]);
    const ckey = JSON.stringify([cat, list.map((f) => [f.id, f.name, f.count, !!f.guest])]);
    if (chips._key !== ckey) {
      chips._key = ckey;
      chips.textContent = '';
      list.forEach((f) => {
        const b = h('button', 'g-chip' + (cat === f.id ? ' on' : ''), (f.guest ? '🔒 ' : '') + f.name);
        if (f.count != null) b.appendChild(h('em', '', String(f.count)));
        b.onclick = () => pickCat(f.id);
        chips.appendChild(b);
      });
    }
    $('t-count').textContent = o.patterns.length + (o.patterns.length === 1 ? ' pattern' : ' patterns');
    const order = (pats) => orderGroup(pats, ORDER_PLAYS);
    let groups = [];
    if (cat === 'solid') {
      grid.classList.remove('g-grouped');
      if (grid._key !== 'solid') {
        grid._key = 'solid'; grid.textContent = '';
        SOLIDS.forEach(([n, c]) => grid.appendChild(solidTile(n, c)));
      }
    } else if (cat) {
      groups = [{ key: 'f:' + cat, name: '', head: false, pats: order(o.patterns.filter((p) => p.folder === cat)),
        empty: 'Nothing here yet — make one in Create' }];
    } else {
      const known = new Set(folders.map((f) => f.id));
      groups = folders.map((f) => ({ key: 'f:' + f.id, name: (f.guest ? '🔒 ' : '') + f.name,
        pats: order(o.patterns.filter((p) => p.folder === f.id)) })).filter((g) => g.pats.length);
      const loose = o.patterns.filter((p) => !p.folder || !known.has(p.folder));
      if (loose.length) groups.push({ key: 'f:', name: 'Not in a folder', pats: order(loose) });
    }
    if (cat !== 'solid') {
      grid.classList.add('g-grouped');
      fillGroups(grid, groups, renderAll, 'Nothing here yet — make one in Create');
    }
    const heads = cat ? [] : groups;
    cx.hidden = heads.length < 2;
    const anyOpen = heads.some(grpIsOpen);
    cx.textContent = anyOpen ? 'Collapse all' : 'Expand all';
    cx.onclick = () => { setGrpOpen(heads.map((g) => g.key), !anyOpen); renderAll(); };
    renderLib();
  }
  // Picking a chip keeps the header where it is when it's stuck, rather than jumping to the top.
  function pickCat(id) {
    cat = id;
    renderAll();
    const sc = $('v-tonight'), stk = $('t-stk');
    const top = sc.getBoundingClientRect().top + (pinned ? miniH() : 0);
    if (stk.getBoundingClientRect().top <= top + 1) scrollToAll();
  }
  // Scroll Tonight so the All patterns header sits at its stuck position.
  function scrollToAll() {
    const sc = $('v-tonight'), all = $('t-all');
    sc.scrollTop += all.getBoundingClientRect().top - sc.getBoundingClientRect().top - miniH();
  }
  let libOpen = false, libErr = '';
  async function renderLib() {
    const box = $('t-lib');
    $('t-libx').textContent = libOpen ? 'Hide ▴' : 'Show ▾';
    $('t-libh').setAttribute('aria-expanded', libOpen ? 'true' : 'false');
    box.hidden = !libOpen;
    if (!libOpen) return;
    let o, lib;
    try { [o, lib] = await Promise.all([loadOurs(), loadLib()]); libErr = ''; } catch (e) {
      libErr = e.message; box.textContent = ''; box._key = ''; box.appendChild(h('div', 'empty', libErr)); return;
    }
    if (view !== 'tonight' || !libOpen) return;
    const mine = new Set(o.patterns.map((p) => p.id));
    const cats = new Map();
    lib.filter((p) => !mine.has(p.id)).forEach((p) => {
      const c = p.category || 'Other';
      if (!cats.has(c)) cats.set(c, []);
      cats.get(c).push(p);
    });
    const groups = [...cats.keys()].sort((a, b) => (a === 'Other') - (b === 'Other') || a.localeCompare(b))
      .map((c) => ({ key: 'l:' + c, name: c, open: false, pats: orderGroup(cats.get(c), ORDER_PLAYS) }));
    fillGroups(box, groups, renderLib, "You've saved every library pattern");
  }
  if (!SETUP) {
    $('t-libh').onclick = () => {
      libOpen = !libOpen;
      if (libOpen) { const box = $('t-lib'); box._key = ''; box.textContent = ''; box.appendChild(h('div', 'empty', 'Loading the library…')); }
      renderLib();
    };
  }

  // ------------------------------------------------------------ pinned now-playing bar
  // Slides in when the hero scrolls away; the sticky chips header then sits below it.
  const MINI_H = 132;
  const miniH = () => $('g-mini').offsetHeight || MINI_H;
  let pinned = false;
  function setPinned(on) {
    if (pinned === on) return;
    pinned = on;
    $('g-mini').classList.toggle('g-show', on);
    $('g-mini').setAttribute('aria-hidden', on ? 'false' : 'true');
    $('v-tonight').classList.toggle('g-pinned', on);
  }
  // The observer below only fires on a change, so coming back to Tonight already
  // scrolled down (the hero was out of view the whole time) needs a manual check.
  function syncPinned() {
    if (SETUP || view !== 'tonight') return;
    const vt = $('v-tonight'), hero = $('t-hero');
    setPinned(window.GemstoneCore.heroHidden(hero.getBoundingClientRect(), vt.getBoundingClientRect(), MINI_H + 8));
  }
  // The bar's picture: the hero's scene zoomed to fit every light (fitBox), or
  // the card strip when there's no photo layout to show.
  const miniPhoto = (c) => !!(c && c.layout && c.layout.photo && (c.layout.runs || []).some((r) => r.points.length));
  function renderMiniScene(first) {
    const ph = $('m-ph');
    let cv = ph.querySelector('canvas.g-mstrip');
    if (!cv) { cv = h('canvas', 'g-mstrip'); cv.width = 600; cv.height = 220; ph.appendChild(cv); }
    const photo = miniPhoto(first);
    cv.hidden = photo;
    if (photo) {
      const sc = heroScene('m', ph, { crop: true, small: true });
      sc.set(first);
      [sc.blur, sc.bg, sc.pic, sc.fx].forEach((e) => { e.hidden = false; });
      sc.blur.hidden = true;
      if (pinned) sc.fit();
    } else if (scenes.m) {
      [scenes.m.blur, scenes.m.bg, scenes.m.pic, scenes.m.fx].forEach((e) => { e.hidden = true; });
    }
  }
  function renderMiniDots() {
    const s = shown(selCtrls()[0]), dots = $('m-dots');
    const cols = ((s.on && s.pattern && s.pattern.colors) || []).slice(0, 8);
    if (dots._key === cols.join()) return;
    dots._key = cols.join(); dots.textContent = '';
    cols.forEach((c) => { const i = h('i'); i.style.background = c; dots.appendChild(i); });
  }
  if (!SETUP) {
    const vt = $('v-tonight');
    // A popover is placed against its button; it'd be left behind by a scroll.
    vt.addEventListener('scroll', () => { if (!pop.hidden) closePop(); }, { passive: true });
    if ('IntersectionObserver' in window) {
      new IntersectionObserver((es) => es.forEach((e) => setPinned(!e.isIntersecting && view === 'tonight')),
        { root: vt, rootMargin: '-' + (MINI_H + 8) + 'px 0px 0px 0px' }).observe($('t-hero'));
      new IntersectionObserver((es) => es.forEach((e) => $('t-stk').classList.toggle('g-stuck', e.intersectionRatio < 1)),
        { root: vt, threshold: [1], rootMargin: '-1px 0px 0px 0px' }).observe($('t-stk'));
    }
    // Drag the horizontal strips with a mouse; a drag isn't a tap.
    root.querySelectorAll('.g-drag').forEach((el) => {
      let down = false, x0 = 0, s0 = 0, moved = false;
      el.addEventListener('mousedown', (e) => { down = true; moved = false; x0 = e.pageX; s0 = el.scrollLeft; });
      window.addEventListener('mousemove', (e) => {
        if (!down) return;
        const dx = e.pageX - x0;
        if (Math.abs(dx) > 5) moved = true;
        if (moved) el.scrollLeft = s0 - dx;
      });
      window.addEventListener('mouseup', () => { down = false; });
      el.addEventListener('click', (e) => { if (moved) { e.stopPropagation(); e.preventDefault(); moved = false; } }, true);
      el.addEventListener('wheel', (e) => {
        if (Math.abs(e.deltaY) > Math.abs(e.deltaX) && el.scrollWidth > el.clientWidth) { el.scrollLeft += e.deltaY; e.preventDefault(); }
      }, { passive: false });
    });
  }
  if (!SETUP) {
  $('t-sched').onclick = (e) => {
    if (!S.schedule && !(S.schedule_now && S.schedule_now.until)) return;
    openPop(e.currentTarget, buildSched, 'g-schp');
  };
  $('t-evh').onclick = () => {
    evOpen = !evOpen;
    try { localStorage.setItem(EV_KEY, evOpen ? '1' : '0'); } catch (e) { /* private mode */ }
    renderEvent();
  };
  }

  // ------------------------------------------------------------ sliders
  const sliders = new Map();
  function makeSlider(el, onMove, onCommit) {
    const st = { value: 0, onMove, onCommit };
    sliders.set(el, st);
    const at = (e) => { const r = el.getBoundingClientRect(); return Math.round(clamp((e.clientX - r.left) / r.width, 0, 1) * 100); };
    let dragging = false;
    el.addEventListener('pointerdown', (e) => { dragging = true; el.setPointerCapture(e.pointerId); setSlider(el, at(e)); onMove && onMove(st.value); });
    el.addEventListener('pointermove', (e) => { if (!dragging) return; setSlider(el, at(e)); onMove && onMove(st.value); });
    const end = () => { if (!dragging) return; dragging = false; onCommit && onCommit(st.value); };
    el.addEventListener('pointerup', end);
    el.addEventListener('pointercancel', end);
  }
  function setSlider(el, v) {
    const st = sliders.get(el);
    st.value = clamp(Math.round(v), 0, 100);
    el.querySelector('.f').style.width = Math.max(st.value, 4) + '%';
  }
  // The pinned bar's slider and the main one are the same control.
  const onBright = (src) => (v) => {
    $('t-bval').textContent = $('m-bval').textContent = Math.max(1, v) + '%'; bright = v; brightLive = true;
    ['t-bslider', 'm-bslider'].forEach((id) => { if ($(id) !== src) setSlider($(id), v); });
  };
  const commitBright = (v) => {
      clearTimeout(brightTimer);
      brightTimer = setTimeout(async () => {
        const pct = Math.max(1, v), list = selCtrls();
        brightTimer = null; brightLive = false;
        const lit = list.filter((c) => c.state && c.state.on);
        if (!lit.length) return;
        const pp = lit[0].state.pattern;
        brightSet = pp ? { pct, pid: pp.id } : null;
        // The slider stays where it was put; the pill says whether the lights took it.
        const tok = ++resTok, bt = ++brightTok;
        showResult(Core.resultPill('accepted'));
        pending++;
        const deps = Object.assign({}, cmdDeps, {
          onState: onPending(tok),
        });
        let res = { results: [] };
        try { res = await Core.command(deps, S.controllers, lit.map((c) => c.id), 'brightness_pct', pct); } catch (e) { /* not sent */ }
        pending--;
        // Only the newest brightness change's answer moves the lights' state.
        const seenIds = new Set(bt === brightTok ? res.results.filter((x) => x.state === 'observed').map((x) => String(x.id)) : []);
        lit.forEach((c) => { if (seenIds.has(String(c.id)) && c.state.pattern) c.state.pattern.brightness = Math.round(pct * 255 / 100); });
        if (tok === resTok) showResult(Core.resultFor(res.results, 'Brightness ' + pct + '%', confirmedTime(res.results)));
        if (!pending) refreshSoon(2000);
      }, 300);
    };
  if (!SETUP) ['t-bslider', 'm-bslider'].forEach((id) => makeSlider($(id), onBright($(id)), commitBright));

  // ------------------------------------------------------------ create
  const QUICK = [['Red', '#e3262b'], ['Green', '#1fa64a'], ['Warm white', '#fdf4bc'], ['Gold', '#ffb800'], ['Blue', '#2f6bff'],
    ['Purple', '#8b3dff'], ['Orange', '#ff7a1a'], ['Pink', '#ff4fa3'], ['White', '#ffffff'], ['Teal', '#14b8a6']];
  const C = { design: null, id: '', folder: null, selIdx: 0, more: false, dirty: false,
    saving: false, again: false, saveT: null, liveT: null, orig: null };
  const untitled = () => nextUntitled(OURS ? OURS.patterns.map((p) => p.name) : []);
  function newDesign() {
    C.design = { colors: ['#e3262b', '#1fa64a', '#fdf4bc', '#ffb800'], animation: 'starry', brightness: 100, speed: 128, direction: 0, name: untitled() };
    C.id = ''; C.folder = null; C.selIdx = 0; C.dirty = false;
    snapshot();
    if (!SETUP) savedText('');
  }
  // Spacing and background come from the design it was opened from (Create has no controls for them yet).
  const extras = () => Object.assign({}, C.design.params ? { params: Object.assign({}, C.design.params) } : {},
    C.design.background ? { background: C.design.background } : {});
  const spec = () => Object.assign({ colors: C.design.colors.slice(), animation: C.design.animation, brightness: C.design.brightness,
    speed: C.design.speed, direction: C.design.direction, name: C.design.name }, extras());
  // The design + folder as a string, to tell whether anything changed since Create opened.
  const editKey = () => JSON.stringify([spec(), C.folder ? C.folder.id : '']);
  function snapshot() { C.orig = { key: editKey(), id: C.id, spec: spec(), folder: C.folder }; }
  const revertable = () => canRevert(C.orig, { key: editKey(), id: C.id });
  newDesign();
  const previewPattern = () => Object.assign({ colors: C.design.colors, animation: C.design.animation, speed: C.design.speed,
    direction: C.design.direction, brightness: Math.round(C.design.brightness * 255 / 100) }, extras());

  function openCreate(p) {
    newDesign();
    C.design = { colors: (p.colors || ['#fff1e0']).slice(0, 20), animation: p.animation || 'motionless',
      brightness: clamp(Math.round((p.brightness == null ? 255 : p.brightness) * 100 / 255), 1, 100),
      speed: p.speed == null ? 128 : p.speed, direction: p.direction || 0, name: p.name || untitled() };
    if (p.params) C.design.params = Object.assign({}, p.params);
    if (p.background) C.design.background = p.background;
    const folder = OURS && p.folder ? OURS.folders.find((f) => f.id === p.folder) : null;
    if (folder && !folder.managed && (S.admin || folder.guest)) {
      C.id = p.id; C.folder = { id: folder.id, name: folder.name };
    } else if (p.name) {
      C.design.name = nextCopyName(p.name, OURS ? OURS.patterns.map((q) => q.name) : []);
    } else {
      C.design.name = untitled();
    }
    C.more = !STILL.has(C.design.animation) && !S.animations.some((a) => a.name === C.design.animation);
    C.more = C.more || S.more_animations.includes(C.design.animation);
    snapshot();
    location.hash = '#create';
    if (view === 'create') renderView();
  }
  function savedText(text, cls) {
    const el = $('c-saved');
    el.textContent = text;
    el.className = 'saved' + (cls ? ' ' + cls : '');
  }
  function defaultFolder() {
    if (C.folder) return C.folder;
    if (!S.admin) return { id: '', name: S.guest_folder };
    const own = OURS && OURS.folders.find((f) => !f.managed && !f.guest);
    return own ? { id: own.id, name: own.name } : { id: '', name: 'Our designs' };
  }
  function changed() {
    C.dirty = true;
    renderCreate();
    clearTimeout(C.saveT);
    savedText('Saving\u2026', 'wait');
    C.saveT = setTimeout(saveDesign, 1500);
    if (T) { tryIdle(); clearTimeout(C.liveT); C.liveT = setTimeout(pushLive, 800); }
  }
  async function saveDesign() {
    if (C.saving) { C.again = true; return; }
    C.saving = true;
    try {
      const f = defaultFolder();
      const r = await api(url('design'), { pattern: spec(), id: C.id, folder: f.id, name: C.design.name });
      C.id = r.id;
      C.folder = r.folder;
      if (r.name && document.activeElement !== $('c-title')) C.design.name = r.name;
      C.dirty = false;
      savedText('✓ Saved');
      if (OURS) loadOurs(true).catch(() => {});
      if (view === 'create') renderCreateHeader();
    } catch (e) {
      savedText('Not saved', 'err');
      fail(e);
    } finally {
      C.saving = false;
      if (C.again) { C.again = false; saveDesign(); }
    }
  }
  // One live push at a time; edits made while one is in flight send just the latest spec after it.
  async function pushLive() {
    if (C.pushing) { C.pushAgain = true; return; }
    if (!T) return;
    C.pushing = true;
    const ids = T.ids, list = ids.map(ctrlById).filter(Boolean), pat = previewPattern();
    list.forEach((c) => { c.state = { on: true, pattern: Object.assign({ name: C.design.name }, pat) }; });
    pending++;
    T.at = Date.now();
    const live = C.liveP = cmd(ids, 'gemstone_preview', { spec: spec() });
    try { await live; } catch (e) { fail(e); }
    finally {
      if (C.liveP === live) C.liveP = null;
      pending--;
      if (T) T.at = Date.now();
      C.pushing = false;
      if (C.pushAgain) { C.pushAgain = false; if (T) pushLive(); }
    }
  }

  // ---- fitting room: Create only reaches the lights through an explicit "Show on house" try,
  // which remembers what was playing and puts it back on Back, on leaving Create, or after idling.
  const TRY_IDLE_MS = 10 * 60 * 1000;
  function tryIdle() {
    if (!T) return;
    clearTimeout(T.timer);
    T.timer = setTimeout(() => endTry(true, true), TRY_IDLE_MS);
  }
  function houseNow() {
    const c = selCtrls()[0], st = (c && c.state) || {};
    return { on: !!st.on, name: st.on && st.pattern ? st.pattern.name || 'a pattern' : '' };
  }
  // A try whose start has an unknown outcome ("Not confirmed"): "On house" and Now playing keep what was
  // last confirmed (the state before the try), the same hold as a confirmed change (GemstoneCore.applyHeld):
  // a reading that shows the try's pattern replaces it only once HELD_LAG has passed.
  function holdBefore(t) {
    const at = Date.now() / 1000;
    t.before.forEach(([c, st]) => {
      st = st || {};
      HELD[String(c.id)] = { on: !!st.on, pattern: st.on ? st.pattern || null : null, at };
    });
  }
  // The controller as the page has it now: a reading replaces S.controllers, so a light kept from before it
  // (a try's ``before``) is an old object; write to the current one.
  const liveCtrl = (id) => ctrls().find((c) => String(c.id) === String(id));
  // What each light shows as a try's start goes out, read just before it: the connector keeps what Back puts
  // back from the same reading (its state cache), so only a light read here is held after a confirmed Back
  // (endTry). A light the page holds (a confirmed change the cloud hasn't shown yet), or no reading: no hold,
  // the next reading decides.
  async function freshBefore(t) {
    t.fresh = new Set();
    try {
      const s = await api(url('state'));
      (s.controllers || []).forEach((n) => {
        const id = String(n.id), b = t.before.find(([c]) => String(c.id) === id);
        if (!b || HELD[id] || !n.state) return;
        b[1] = n.state;
        t.fresh.add(id);
      });
    } catch (e) { /* no reading */ }
    if (t.ended) throw new Error('ended before the start went');  // Back first: nothing sent, nothing to undo
  }
  async function startTry() {
    // Only connected lights are tried on; a light the hub can't change is left as it is.
    const list = selCtrls(), ids = list.map((c) => c.id);
    if (!list.length || T) return;
    const h0 = houseNow();
    T = { prevName: h0.name, prevOn: h0.on, undo: null, ids, timer: null, at: Date.now(), before: list.map((c) => [c, c.state]) };
    clearTimeout(C.liveT);
    const pat = Object.assign({ name: C.design.name }, previewPattern());
    list.forEach((c) => { c.state = { on: true, pattern: pat }; });
    tryIdle();
    renderView();
    pending++;
    const t = T;
    // The start keeps what each controller was doing; Back undoes it by the hub's command id of the start
    // on each light (Core.undoOf). endTry waits on ``t.started``: leaving before it answers still undoes
    // it, once there is something to undo.
    t.started = freshBefore(t).then(() => cmd(ids, 'gemstone_preview', { spec: spec(), start: true })).then((r) => { t.undo = Core.undoOf(r.results); });
    try {
      await t.started;
    } catch (e) {
      if (!t.ended) {  // endTry waits on this start and speaks for it; otherwise (trying, or kept) say so here
        if (T === t) {
          T = null;
          clearTimeout(t.timer);
          t.before.forEach(([c, st]) => { (liveCtrl(c.id) || c).state = st; });
          if (e && e.unconfirmed) holdBefore(t);
          renderView();
        }
        const ft = Core.tryFailToast(e);
        toast(ft.parts, ft.err, ft.retry ? { label: 'Try again', onTap: startTry } : undefined);
      }
    } finally {
      pending--;
      if (!pending) refreshSoon(2000);
    }
  }
  function keepTry() {
    if (!T) return;
    clearTimeout(T.timer);
    T = null;
    renderView();
  }
  // Put the house back to what it showed before the try. ``told`` = say so in a toast with "Show it again".
  async function endTry(revert, told) {
    const t = T;
    if (!t) return;
    clearTimeout(t.timer);
    clearTimeout(C.liveT);
    T = null;
    t.ended = true;
    // Nothing is claimed until a reply says so. "The house is back" only when the restore came back ok on
    // every targeted controller; only "Sent" back (Gemstone didn't say it applied): that toast. A failed
    // restore always says so: not sent (red) or not confirmed (amber). A start that never applied changed
    // nothing, so nothing is sent and nothing is said about the house.
    let outcome = null, refusal = null;
    let refusedOn = null;  // the lights a mixed Back's refusal names
    if (revert) {
      const list = t.ids.map(ctrlById).filter(Boolean);
      // What the lights show now (the try): kept to put back if the undo doesn't go.
      const shown = t.before.map(([c]) => [c, (liveCtrl(c.id) || c).state]);
      // Only a light read as the start went (freshBefore) is shown back: for any other the page's ``before``
      // may not be what the connector puts back, so it stays as it is until the next reading.
      const fresh = (id) => !!(t.fresh && t.fresh.has(String(id)));
      t.before.forEach(([c, st]) => { if (fresh(c.id)) (liveCtrl(c.id) || c).state = st; });
      renderView();
      pending++;
      let undone = false, rows = [];
      try {
        // Wait for the start (it carries the undo handle) and any live push still in flight: a restore
        // sent before they answer would be overtaken by the preview landing after it.
        let applied = true;
        if (t.started) {
          await t.started.catch((e) => {
            applied = !!(e && e.unconfirmed);  // refused or failed outright: nothing changed
            if (e && e.unconfirmed) t.undo = Core.undoOf(e.results);
          });
        }
        if (!applied) {  // the start never went: nothing changed, every light shows what it did before
          t.before.forEach(([c, st]) => { (liveCtrl(c.id) || c).state = st; });
          renderView();
        }
        if (C.liveP) await C.liveP.catch(() => {});
        let r = null;
        if (t.undo) {
          undone = true;
          const of = t.undo;
          r = await cmd(t.ids.filter((id) => of[String(id)]), 'gemstone_undo', (cid) => ({ of: of[cid] }));
          rows = r.results || [];
        } else if (applied && !t.prevOn && list.length) r = await cmd(t.ids, 'power', false);
        if (r) rows = r.results || [];
        if (r) outcome = r.level === 'ok' ? 'back' : r.level === 'sent' ? 'sent'
          : r.level === 'superseded' ? null : 'not_sent';  // replaced by a newer change: say nothing
      } catch (e) {
        rows = (e && e.results) || [];
        refusal = e && !e.unconfirmed ? Core.refusalOf(e.results) : null;
        outcome = e && e.unconfirmed ? 'unconfirmed' : refusal ? 'refused' : 'not_sent';
      }
      finally { pending--; if (!pending) refreshSoon(2000); }
      // An undo that didn't go (refused, or not sent) changed nothing on that light: "On house" and Now
      // playing go back to what it still shows (the try), never the state before it, and no older
      // confirmed change held for it speaks for it now. Per light: one whose undo was Sent or Confirmed
      // keeps that result; a superseded one is the newer command's to decide (Core.notUndone).
      const notUndone = undone ? new Set(Core.notUndone(rows)) : new Set();
      if (notUndone.size) {
        shown.forEach(([c, st]) => {
          if (!notUndone.has(String(c.id))) return;
          (liveCtrl(c.id) || c).state = st;
          delete HELD[String(c.id)];
        });
        renderView();
      }
      // A light whose Back Gemstone confirmed (or that was seen put back) shows what it went back to at
      // once, and keeps it while Gemstone's cloud still reports the try (it reports a change seconds late,
      // and the page reads again 2 s after Back): held like a confirmed play (GemstoneCore.applyHeld).
      // Live MI 12-11 (0.3.0b6): "On house" and Now playing said the auto-saved try ("Untitled (1)") for
      // ~40 s after a confirmed Back, while the lights were already back on the earlier pattern.
      const backOk = rows.filter((row) => row && row.ok);
      backOk.forEach((row) => {
        const b = t.before.find(([c]) => String(c.id) === String(row.id));
        if (!b) return;
        // Not read as the start went (freshBefore): what went back is unknown here, so the light stays as it
        // is (no older hold speaks for it) and the next reading decides.
        if (!fresh(row.id)) { delete HELD[String(row.id)]; return; }
        const st = b[1] || {};
        (liveCtrl(row.id) || b[0]).state = st;
        // Held: what the page read as the start went is what the connector put back. Observed: a reading
        // already showed it back, so no hold (as a play: sendWant).
        if (row.confirmed) HELD[String(row.id)] = { on: !!st.on, pattern: st.on ? st.pattern || null : null, at: row.at };
        else delete HELD[String(row.id)];
      });
      if (backOk.length) renderView();
      // Some lights put back and the rest refused (none simply not sent): a refusal naming the lights
      // that still show the design, never "Not sent / Try again" (trying again can't help).
      const refusedIds = undone && outcome !== 'unconfirmed' ? Core.refusedOnly(rows) : null;
      if (refusedIds && refusedIds.length < rows.length) {
        outcome = 'refused';
        refusedOn = Core.andList(refusedIds.map((id) => (ctrlById(id) || {}).name || 'a light'));
        const r0 = rows.find((r) => r && r.state === 'refused') || {};
        refusal = refusal || { words: (r0.text && r0.text.words) || 'Not changed', detail: (r0.text && r0.text.detail) || '' };
      }
    } else renderView();
    const isSaved = !!(C.dirty || C.id);
    const saved = isSaved ? 'Your design was saved. ' : '';
    // A failed restore: the failure word first, then "Your design is saved." when it is (UX).
    const after = (line) => (isSaved ? 'Your design is saved. ' : '') + line;
    if (outcome === 'refused') {
      // Refused: grey ⓘ, for everyone, and no "Try again" (trying again can't help). The hub's own
      // refusal words are for the log, not the toast (UX).
      if (window.console) console.info('Gemstone: Back refused:', refusal.words, refusal.detail || '');
      toast([{ b: (refusedOn || 'Lights') + ' not put back' }, { line: after('Your design is still on ' + (refusedOn || 'the lights') + '.') }], 'sent');
    } else if (outcome === 'not_sent') {
      toast([{ b: 'Not sent' }, { line: after('Try again.') }], true);
    } else if (outcome === 'unconfirmed') {
      toast([{ b: 'Not confirmed' }, { line: after('The lights may not have changed. Check them, then try again.') }], 'warn');
    } else if (told && outcome === 'sent') {
      toast([saved, Core.SENT_TEXT],
        false, { label: 'Show it again', onTap: () => { if (view !== 'create') location.hash = '#create'; startTry(); } });
    } else if (told && outcome === 'back') {
      toast([saved, 'The house is back to ', { b: t.prevOn ? t.prevName : 'off' }, '.'],
        false, { label: 'Show it again', onTap: () => { if (view !== 'create') location.hash = '#create'; startTry(); } });
    }
  }
  // Polled state shows the lights changed under us (someone played something else): the try is over.
  function checkTry() {
    if (!T || pending || C.pushing || Date.now() - T.at < 20000) return;
    const c = T.ids.map(ctrlById).filter(Boolean)[0], st = c && c.state;
    if (!st) return;
    if (st.on && sameDesign(st.pattern, spec())) return;
    clearTimeout(T.timer);
    T = null;
    toast(st.on ? ['Someone changed the lights to ', { b: (st.pattern && st.pattern.name) || 'another pattern' }]
      : ['Someone turned the lights off'], false, { label: 'Show my design again', onTap: startTry });
  }

  function renderCreateHeader() {
    const t = $('c-title');
    t.contentEditable = 'true';
    if (document.activeElement !== t) t.textContent = C.design.name;
    $('c-pen').hidden = false;
    const f = defaultFolder(), fb = $('c-fold');
    fb.textContent = '';
    if (S.admin) { fb.append(document.createTextNode('📁 ' + f.name + ' ')); fb.appendChild(h('small', '', '▾')); }
    else { fb.append(document.createTextNode('🔒 📁 ' + S.guest_folder)); }
    fb.classList.toggle('locked', !S.admin);
    $('c-pname').textContent = t.textContent;
    const del = $('c-del');
    const mp = C.id && OURS && OURS.patterns.find((q) => q.id === C.id);
    if (del) del.hidden = !C.id || !!(mp && mp.stock);
    const dc = $('c-discard');
    if (dc) dc.hidden = !revertable();
  }
  function renderCreate() {
    const list = selCtrls();
    const sc = heroScene('c', $('c-hero'));
    sc.set(list[0]);
    renderCreateHeader();
    $('c-a').textContent = T ? 'Live' : 'Preview';
    const hn = houseNow(), hs = $('c-house');
    hs.hidden = !!T || !list.length;
    hs.classList.toggle('off', !hn.on);
    $('c-house-name').textContent = hn.on ? hn.name : 'Off';
    $('c-show').hidden = !!T || !list.length;
    $('c-bar').hidden = !T;
    if (T) $('c-revert').textContent = T.prevOn ? '\u21ba Back to ' + T.prevName : '\u21ba Turn lights off';
    const ps = $('c-pswatch'); ps.textContent = '';
    C.design.colors.forEach((c) => { const i = h('i'); i.style.background = c; ps.appendChild(i); });
    // colours
    const sws = $('c-sws'); sws.textContent = '';
    $('c-count').textContent = C.design.colors.length + (C.design.colors.length === 1 ? ' colour' : ' colours');
    C.design.colors.forEach((c, i) => {
      const b = h('button', 'swc' + (i === C.selIdx ? ' sel' : ''));
      b.style.background = c;
      b.onclick = () => {
        if (i === C.selIdx) { const pk = $('c-picker'); pk.value = c; pk.click(); return; }
        C.selIdx = i; renderCreate();
      };
      if (i === C.selIdx && C.design.colors.length > 1) {
        const x = h('span', 'x', '✕');
        x.onclick = (e) => { e.stopPropagation(); C.design.colors.splice(i, 1); C.selIdx = Math.min(C.selIdx, C.design.colors.length - 1); changed(); };
        b.appendChild(x);
      }
      sws.appendChild(b);
    });
    if (C.design.colors.length < 20) {
      const add = h('button', 'swc add', '+');
      add.onclick = () => { C.design.colors.push(C.design.colors[C.design.colors.length - 1] || '#ffffff'); C.selIdx = C.design.colors.length - 1; changed(); };
      sws.appendChild(add);
    }
    const qk = $('c-quick');
    if (!qk.childElementCount) QUICK.forEach(([n, c]) => {
      const b = h('button', 'chip');
      const dot = h('i'); dot.style.cssText = 'width:22px;height:22px;border-radius:50%;margin-right:10px;display:inline-block;background:' + c;
      b.append(dot, document.createTextNode(n));
      b.onclick = () => { C.design.colors[C.selIdx] = c; changed(); };
      qk.appendChild(b);
    });
    // animations
    const ag = $('c-anims'); ag.textContent = '';
    const anims = S.animations.map((a) => [a.label, a.name]).concat(C.more ? S.more_animations.map((n) => [pretty(n), n]) : []);
    anims.forEach(([label, name]) => {
      const b = h('button', 'at' + (C.design.animation === name ? ' on' : ''));
      const cv = h('canvas'); cv.width = 300; cv.height = 64; cv.dataset.anim = name;
      b.append(cv, h('span', '', label));
      b.onclick = () => { C.design.animation = name; changed(); };
      ag.appendChild(b);
    });
    $('c-more').textContent = C.more ? 'Fewer animations ‹' : 'More animations (' + S.more_animations.length + ') ›';
    setSlider($('c-speed'), C.design.speed * 100 / 255);
    setSlider($('c-bright'), C.design.brightness);
    $('c-bval').textContent = C.design.brightness + '%';
    const still = STILL.has(C.design.animation);
    $('c-dir').classList.toggle('dim', still);
    $('c-dirnote').textContent = still ? '· not used by ' + pretty(C.design.animation) : '';
    $('c-dir').querySelectorAll('span').forEach((s) => s.classList.toggle('on', +s.dataset.d === C.design.direction));
  }
  if (!SETUP) {
  $('c-picker').addEventListener('input', (e) => { C.design.colors[C.selIdx] = e.target.value; changed(); });
  $('c-more').onclick = (e) => { e.preventDefault(); C.more = !C.more; renderCreate(); };
  makeSlider($('c-speed'), (v) => { C.design.speed = Math.round(v * 255 / 100); }, () => changed());
  makeSlider($('c-bright'), (v) => { C.design.brightness = Math.max(1, v); $('c-bval').textContent = C.design.brightness + '%'; }, () => changed());
  $('c-dir').querySelectorAll('span').forEach((s) => { s.onclick = () => { C.design.direction = +s.dataset.d; changed(); }; });
  $('c-new').onclick = () => { newDesign(); renderCreate(); };
  $('c-del').onclick = () => {
    if (!C.id) return;
    // A save still on its way would bring the design straight back.
    clearTimeout(C.saveT); C.again = false; C.dirty = false;
    const p = (OURS && OURS.patterns.find((q) => q.id === C.id)) || { id: C.id, name: C.design.name };
    deleteDesign(p, () => { newDesign(); location.hash = '#tonight'; });
  };
  // Put back the saved design Create opened with. Auto-save already wrote the edits, so this
  // cancels any pending save and saves the original again (and re-shows it if trying it live).
  function discardEdits() {
    if (!revertable()) return;
    clearTimeout(C.saveT); C.again = false;
    const o = C.orig;
    C.design = Object.assign({}, o.spec, { colors: o.spec.colors.slice() });
    C.folder = o.folder; C.selIdx = 0;
    const t = $('c-title');
    t.textContent = C.design.name;  // before blur, so rename-on-blur sees no change
    if (document.activeElement === t) t.blur();
    C.dirty = true;
    savedText('Saving\u2026', 'wait');
    renderCreate();
    saveDesign();
    if (T) { clearTimeout(C.liveT); pushLive(); }
    toast(['Changes to ', { b: C.design.name }, ' discarded']);
  }
  $('c-discard').onclick = discardEdits;
  $('c-back').onclick = () => { location.hash = '#tonight'; };
  if ($('p-back')) $('p-back').onclick = () => { location.hash = '#tonight'; };
  const title = $('c-title');
  title.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); title.blur(); } });
  $('c-show').onclick = () => startTry();
  $('c-keep').onclick = () => keepTry();
  $('c-revert').onclick = () => endTry(true, false);
  $('c-house').onclick = () => { location.hash = '#tonight'; };
  title.addEventListener('blur', () => {
    const n = title.textContent.replace(/\s+/g, ' ').trim().slice(0, 60) || 'Untitled';
    if (n !== C.design.name) { C.design.name = n; changed(); } else title.textContent = n;
  });
  $('c-pen').onclick = () => { title.focus(); };
  $('c-fold').setAttribute('data-pop', '');
  $('c-fold').onclick = async (e) => {
    if (!S.admin) { toast('Guest designs are saved in "' + S.guest_folder + '" and cleaned up after ' + S.keep_days + ' days'); return; }
    const btn = e.currentTarget;
    try { await loadOurs(); } catch (err) { fail(err); return; }
    const cur = defaultFolder();
    openPop(btn, (p) => {
      p.appendChild(h('div', 'it dis', 'Save to folder'));
      OURS.folders.filter((f) => !f.managed).forEach((f) => {
        p.appendChild(popItem('📁 ' + f.name, f.id === cur.id ? 'on' : '', () => pickFolder(f),
          f.guest ? 'auto-cleans ' + S.keep_days + ' d' : String(f.count)));
      });
      p.appendChild(h('hr'));
      const nb = popItem('＋ New folder\u2026', 'new', () => {
        const inp = h('input'); inp.placeholder = 'Folder name'; inp.maxLength = 40;
        nb.replaceWith(inp); inp.focus();
        inp.addEventListener('keydown', async (ev) => {
          if (ev.key !== 'Enter') return;
          try {
            const f = await api(url('folders'), { name: inp.value });
            await loadOurs(true);
            pickFolder(f);
          } catch (err) { fail(err); }
        });
      });
      p.appendChild(nb);
    });
  };
  }
  function pickFolder(f) {
    closePop();
    C.folder = { id: f.id, name: f.name };
    renderCreateHeader();
    if (C.id || C.dirty) changed();
  }

  // ------------------------------------------------------------ setup
  const SU = { cid: null, runs: [], active: 0, tool: 'draw', hist: [], open: -1, saveT: null, drag: null, svg: null, saving: null };
  function setupCtrl() { return ctrlById(SU.cid); }
  function loadSetup(cid) {
    const c = ctrlById(cid);
    SU.cid = cid;
    SU.runs = clone((c.layout && c.layout.runs) || []);
    SU.active = 0; SU.hist = [];
    sSaved('');
  }
  function sSaved(text, cls) { const el = $('s-saved'); el.textContent = text; el.className = 'saved' + (cls ? ' ' + cls : ''); }
  function renderSetup() {
    if (!S.admin) return;
    const cs = ctrls();
    if (!cs.length) return;
    if (!SU.cid || !ctrlById(SU.cid)) loadSetup((selCtrls()[0] || cs[0]).id);
    const c = setupCtrl();
    const box = $('s-ctrls'); box.textContent = '';
    cs.forEach((x) => {
      const b = h('button', 'chip-c' + (x.id === SU.cid ? ' on' : ''));
      b.appendChild(thumb(x)); b.appendChild(document.createTextNode(x.name));
      b.onclick = async () => { if (x.id === SU.cid) return; await flushLayout(); loadSetup(x.id); renderSetup(); };
      box.appendChild(b);
    });
    box.hidden = cs.length < 2;
    $('s-acct').textContent = '';
    $('s-acct').append(h('b', '', '✓ '), document.createTextNode('Gemstone connected · ' + cs.length + (cs.length === 1 ? ' controller' : ' controllers')));
    const idleBox = $('s-idle');
    if (idleBox) {
      idleBox.textContent = '';
      cs.filter((x) => !x.connected).forEach((x) => {
        const row = h('div', 's-idle-row');
        row.append(h('i', 'fa-solid fa-triangle-exclamation'), document.createTextNode(' ' + Core.setupIdleLine(x.name)));
        idleBox.appendChild(row);
      });
      idleBox.hidden = !idleBox.children.length;
    }
    const lay = c.layout || {};
    const th = $('s-thumb'); th.textContent = '';
    if (lay.photo) th.style.backgroundImage = 'url("' + photoUrl(c) + '")';
    else { th.style.backgroundImage = ''; th.innerHTML = '<svg viewBox="0 0 1000 500" preserveAspectRatio="xMidYMid slice">' + HOUSE + '</svg>'; }
    $('s-upload').textContent = lay.photo ? '📷 Replace photo' : '📷 Add a photo';
    $('s-rmphoto').hidden = !lay.photo;
    $('s-ed').querySelectorAll('.tool [data-tool]').forEach((s) => s.classList.toggle('on', s.dataset.tool === SU.tool));
    const run = SU.runs[SU.active];
    const tip = $('s-tip'); tip.textContent = '';
    if (SU.tool === 'draw') tip.append(h('b', '', 'Tap along the lights'), document.createTextNode(' to add points to ' + (run ? runLabel(SU.active).toLowerCase() : 'a new run') + '. Drag a point to move it, tap it to delete it.'));
    else tip.append(h('b', '', 'Drag points'), document.createTextNode(' to move them. Tap a point to delete it, tap a line to cut it, or drag a line to bend it.'));
    const sc = heroScene('s', $('s-ed'), { contain: true });
    sc.set(c, SU.runs);
    renderRuns();
    renderOverlay();
  }
  function renderRuns() {
    const box = $('s-runs'); box.textContent = '';
    SU.runs.forEach((r, i) => {
      const row = h('div', 'run' + (i === SU.active ? ' on' : ''));
      const hd = h('div', 'rh');
      const tx = h('div', 'grow'); tx.append(document.createTextNode(runLabel(i)), h('small', '', r.points.length + ' points'));
      hd.appendChild(tx);
      // A run's points are in flow order, so reversing them flips which way patterns travel.
      const rev = h('button', 'dots rev', '⇄');
      rev.title = 'Reverse direction';
      rev.disabled = r.points.length < 2;
      rev.onclick = (e) => { e.stopPropagation(); pushHist(); r.points.reverse(); SU.active = i; runsChanged(); };
      hd.appendChild(rev);
      if (SU.runs.length > 1) {
        const del = h('button', 'dots', '🗑');
        del.title = 'Delete run';
        del.onclick = (e) => { e.stopPropagation(); pushHist(); SU.runs.splice(i, 1); SU.active = Math.max(0, Math.min(SU.active, SU.runs.length - 1)); runsChanged(); };
        hd.appendChild(del);
      }
      hd.onclick = () => { SU.active = i; renderSetup(); };
      row.appendChild(hd);
      box.appendChild(row);
    });
    $('s-add').disabled = SU.runs.length >= 8;
  }
  const SETUP_LIGHT = '#5aa0ff';
  function renderOverlay() {
    const ed = $('s-ed'), sc = scenes.s;
    if (!sc || !ed.offsetParent) return;
    sc.fit();
    if (!SU.svg) { SU.svg = sv('svg', { class: 'ov' }); SU.svg.style.cssText = 'position:absolute;top:0;left:0;pointer-events:none'; ed.insertBefore(SU.svg, $('s-tip')); }
    const g = SU.svg;
    g.setAttribute('width', sc.w); g.setAttribute('height', sc.h);
    g.textContent = '';
    // Setup shows where the lights are, not a pattern: every light is the same steady blue,
    // drawn above the run lines so none hide behind them; handles go on top.
    const runPts = SU.runs.map((r) => r.points.map((p) => sc.toPx(p)));
    runPts.forEach((pts, ri) => {
      const act = ri === SU.active;
      if (pts.length > 1) {
        g.appendChild(sv('polyline', { points: pts.map((p) => p.join(',')).join(' '), fill: 'none',
          stroke: act ? 'rgba(90,160,255,.5)' : 'rgba(255,255,255,.3)', 'stroke-width': act ? 3 : 2, 'stroke-dasharray': act ? '' : '8 6', 'stroke-linecap': 'round' }));
      }
    });
    (sc.dots || []).forEach(([x, y]) => g.appendChild(sv('circle', { class: 'lt', cx: x, cy: y, r: 4, fill: SETUP_LIGHT, stroke: '#0B0D10', 'stroke-width': 1 })));
    // Arrows along each run show which way patterns flow (first point to last).
    runPts.forEach((pts, ri) => flowArrows(pts).forEach(([x, y, a]) => g.appendChild(sv('path', {
      class: 'flow', d: 'M-9,-8 L5,0 L-9,8', transform: 'translate(' + x + ',' + y + ') rotate(' + a + ')', fill: 'none',
      stroke: ri === SU.active ? '#fff' : 'rgba(255,255,255,.6)', 'stroke-width': 4, 'stroke-linecap': 'round', 'stroke-linejoin': 'round', 'paint-order': 'stroke' }))));
    runPts.forEach((pts, ri) => {
      const act = ri === SU.active;
      pts.forEach((p) => g.appendChild(sv('circle', { cx: p[0], cy: p[1], r: act ? 11 : 8, fill: '#0B0D10',
        stroke: act ? '#5aa0ff' : 'rgba(255,255,255,.6)', 'stroke-width': 4 })));
      if (pts.length) {
        const s = pts[0];
        const lb = sv('text', { x: s[0], y: s[1] - 22, 'text-anchor': 'middle', 'font-size': 18, 'font-weight': 600, fill: '#fff', stroke: '#000', 'stroke-width': 4, 'paint-order': 'stroke' });
        lb.textContent = String(ri + 1);
        g.appendChild(lb);
      }
    });
  }
  // Evenly spaced [x, y, degrees] chevrons along a polyline, pointing toward its end.
  function flowArrows(pts) {
    const segs = []; let L = 0;
    for (let i = 1; i < pts.length; i++) { const d = Math.hypot(pts[i][0] - pts[i - 1][0], pts[i][1] - pts[i - 1][1]); segs.push(d); L += d; }
    if (L < 40) return [];
    const n = clamp(Math.round(L / 160), 1, 12), out = [];
    let si = 0, acc = 0;
    for (let j = 0; j < n; j++) {
      const d = ((j + 0.5) / n) * L;
      while (si < segs.length - 1 && acc + segs[si] < d) { acc += segs[si]; si++; }
      const a = pts[si], b = pts[si + 1], k = segs[si] ? (d - acc) / segs[si] : 0;
      out.push([a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k, Math.atan2(b[1] - a[1], b[0] - a[0]) * 180 / Math.PI]);
    }
    return out;
  }
  // Runs aren't named by people; the number is all that's shown and saved.
  function runLabel(i) { return 'Run ' + (i + 1); }
  function pushHist() { SU.hist.push(clone(SU.runs)); if (SU.hist.length > 60) SU.hist.shift(); }
  const runsValid = () => SU.runs.length >= 1 && SU.runs.every((r) => r.points.length >= 2);
  function runsChanged() {
    SU.runs.forEach((r, i) => { r.name = runLabel(i); });
    scenes.s && scenes.s.set(setupCtrl(), SU.runs);
    renderSetup();
    clearTimeout(SU.saveT);
    if (!runsValid()) { sSaved('Each run needs at least 2 points', 'wait'); return; }
    sSaved('Saving\u2026', 'wait');
    SU.saveT = setTimeout(() => saveLayout(), 800);
  }
  async function saveLayout(extra) {
    clearTimeout(SU.saveT); SU.saveT = null;
    const c = setupCtrl();
    if (!c) return;
    const body = Object.assign({}, extra || {});
    if (runsValid()) body.runs = SU.runs;
    if (!Object.keys(body).length) return;
    const p = api(url('layout', c.id), body).then((lay) => {
      c.layout = lay;
      sSaved('✓ Saved');
    }).catch((e) => { sSaved('Not saved', 'err'); fail(e); });
    SU.saving = p;
    await p;
  }
  async function flushLayout() {
    if (SU.saveT) await saveLayout();
    else if (SU.saving) await SU.saving;
  }
  if (SETUP) {
  $('s-ed').querySelectorAll('.tool [data-tool]').forEach((s) => { s.onclick = () => { SU.tool = s.dataset.tool; renderSetup(); }; });
  $('s-undo').onclick = () => {
    if (!SU.hist.length) return toast('Nothing to undo');
    SU.runs = SU.hist.pop();
    SU.active = Math.min(SU.active, SU.runs.length - 1);
    runsChanged();
  };
  function hitHandle(x, y) {
    let best = null, bd = 30;
    SU.runs.forEach((r, ri) => r.points.forEach((p, pi) => {
      const q = scenes.s.toPx(p), d = Math.hypot(q[0] - x, q[1] - y);
      if (d < bd || (d === bd && ri === SU.active)) { bd = d; best = { ri, pi }; }
    }));
    return best;
  }
  function hitSegment(x, y) {
    const r = SU.runs[SU.active];
    if (!r) return null;
    let best = null, bd = 22;
    for (let i = 1; i < r.points.length; i++) {
      const a = scenes.s.toPx(r.points[i - 1]), b = scenes.s.toPx(r.points[i]);
      const dx = b[0] - a[0], dy = b[1] - a[1], L2 = dx * dx + dy * dy || 1;
      const t = clamp(((x - a[0]) * dx + (y - a[1]) * dy) / L2, 0, 1);
      const d = Math.hypot(a[0] + t * dx - x, a[1] + t * dy - y);
      if (d < bd) { bd = d; best = i; }
    }
    return best;
  }
  const ed = $('s-ed');
  // A tap (no drag) on a point or on the selected run's line opens a small menu
  // there instead of moving anything. A tap that only closes an open menu does nothing.
  let popWasOpen = false;
  window.addEventListener('pointerdown', () => { popWasOpen = !pop.hidden; }, true);
  function popAt(cx, cy, build) {
    openPop({ getBoundingClientRect: () => ({ left: cx, right: cx + 90, top: cy, bottom: cy }) }, build, 'mini');
  }
  function deletePoint(ri, pi) {
    pushHist();
    const r = SU.runs[ri];
    r.points.splice(pi, 1);
    if (!r.points.length) {
      SU.runs.splice(ri, 1);
      SU.active = clamp(SU.active > ri ? SU.active - 1 : SU.active, 0, Math.max(0, SU.runs.length - 1));
    }
    runsChanged();
  }
  function cutLine(ri, i) {
    const r = SU.runs[ri], a = r.points.slice(0, i), b = r.points.slice(i);
    if (a.length >= 2 && b.length >= 2 && SU.runs.length >= 8) return toast('You already have the most runs (8)');
    pushHist();
    const parts = [];
    if (a.length >= 2) parts.push({ name: r.name, points: a });
    if (b.length >= 2) parts.push({ name: parts.length ? r.name + ' 2' : r.name, points: b });
    SU.runs.splice(ri, 1, ...parts);
    SU.active = clamp(ri, 0, Math.max(0, SU.runs.length - 1));
    if (!SU.runs.length) SU.active = 0;
    runsChanged();
  }
  ed.addEventListener('pointerdown', (e) => {
    if (e.target.closest('.tool') || !scenes.s || popWasOpen) return;
    const R = ed.getBoundingClientRect(), x = e.clientX - R.left, y = e.clientY - R.top;
    const hit = hitHandle(x, y);
    if (hit) {
      pushHist(); SU.active = hit.ri;
      SU.drag = Object.assign({ kind: 'point', x: e.clientX, y: e.clientY, moved: false }, hit);
      ed.setPointerCapture(e.pointerId); renderOverlay(); return;
    }
    if (SU.tool === 'draw') {
      pushHist();
      if (!SU.runs.length) SU.runs.push({ name: 'Run 1', points: [] });
      const r = SU.runs[SU.active];
      if (r.points.length >= 200) return toast('That run has the most points it can');
      r.points.push(scenes.s.toPic(x, y));
      runsChanged();
    } else {
      const seg = hitSegment(x, y);
      if (seg == null) return;
      pushHist();
      SU.runs[SU.active].points.splice(seg, 0, scenes.s.toPic(x, y));
      SU.drag = { kind: 'line', ri: SU.active, pi: seg, x: e.clientX, y: e.clientY, moved: false };
      ed.setPointerCapture(e.pointerId);
      renderOverlay();
    }
  });
  ed.addEventListener('pointermove', (e) => {
    const d = SU.drag;
    if (!d) return;
    if (!d.moved && Math.hypot(e.clientX - d.x, e.clientY - d.y) < 5) return;
    d.moved = true;
    const R = ed.getBoundingClientRect();
    SU.runs[d.ri].points[d.pi] = scenes.s.toPic(e.clientX - R.left, e.clientY - R.top);
    scenes.s.set(setupCtrl(), SU.runs);
    renderOverlay();
  });
  const endDrag = (e) => {
    const d = SU.drag;
    if (!d) return;
    SU.drag = null;
    if (d.moved) return runsChanged();
    // A tap: put things back as they were, then offer the menu.
    SU.runs = SU.hist.pop();
    renderOverlay();
    if (e.type !== 'pointerup') return;
    if (d.kind === 'point') {
      popAt(d.x, d.y, (p) => p.append(popItem('🗑 Delete point', '', () => { closePop(); deletePoint(d.ri, d.pi); })));
    } else {
      popAt(d.x, d.y, (p) => p.append(popItem('✂ Cut line here', '', () => { closePop(); cutLine(d.ri, d.pi); })));
    }
  };
  ed.addEventListener('pointerup', endDrag);
  ed.addEventListener('pointercancel', endDrag);
  $('s-add').onclick = () => {
    if (SU.runs.length >= 8) return;
    pushHist();
    SU.runs.push({ name: 'Run ' + (SU.runs.length + 1), points: [] });
    SU.active = SU.runs.length - 1; SU.tool = 'draw';
    runsChanged();
  };
  $('s-upload').onclick = () => $('s-file').click();
  $('s-file').addEventListener('change', async (e) => {
    const f = e.target.files && e.target.files[0];
    e.target.value = '';
    if (!f) return;
    await flushLayout();
    const fd = new FormData();
    fd.append('photo', f);
    sSaved('Uploading\u2026', 'wait');
    try {
      setupCtrl().layout = await api(url('upload', SU.cid), fd);
      sSaved('✓ Photo saved');
    } catch (err) { sSaved('Not saved', 'err'); fail(err); }
    renderSetup();
  });
  $('s-rmphoto').onclick = async () => {
    await flushLayout();
    const fd = new FormData(); fd.append('remove', '1');
    try { setupCtrl().layout = await api(url('upload', SU.cid), fd); sSaved('✓ Photo removed'); } catch (err) { fail(err); }
    renderSetup();
  };
  }

  // ------------------------------------------------------------ animation loop
  let tick = 0;
  function frame() {
    if (document.hidden) return;
    tick++;
    const t = tick / 4;
    const first = selCtrls()[0], st = (first && first.state) || {}, sh = shown(first);
    if (view === 'tonight') {
      const pat = withBright(sh.pattern);
      scenes.t && scenes.t.draw(pat, sh.on, t);
      $('t-insets').querySelectorAll('.inset').forEach((b) => {
        const c = b._c && ctrlById(b._c.id);
        // A light that isn't connected is drawn dark: the picture never says it's on.
        if (b._scene && c) b._scene.draw(c.state && c.state.pattern, !!(c.connected && c.state && c.state.on), t);
      });
      if (pinned) {
        const pc = $('m-ph');
        pc.classList.toggle('g-dim', !sh.on);
        if (miniPhoto(first)) scenes.m && scenes.m.draw(pat, sh.on, t);
        else if (pat) strip(pc.querySelector('canvas.g-mstrip'), pat, t);
      }
    } else if (view === 'create') {
      const p = previewPattern();
      scenes.c && scenes.c.draw(p, true, t);
      $('c-anims').querySelectorAll('canvas').forEach((cv) => strip(cv, Object.assign({}, p, { animation: cv.dataset.anim }), t));
    } else if (view === 'setup' && scenes.s) {
      // No pattern here: the lights are drawn static in the overlay (renderOverlay).
      if (scenes.s.el.offsetParent) scenes.s.fit();
      if (scenes.s.size && SU.svgSize !== scenes.s.size) { SU.svgSize = scenes.s.size; renderOverlay(); }
    }
    if (view === 'tonight' && tick % 20 === 0) renderSched();
  }
  setInterval(frame, 250);
  window.addEventListener('resize', () => { if (view === 'setup') renderOverlay(); });
  function busy() { const a = document.activeElement; return SU.drag || !pop.hidden || (a && (a.isContentEditable || a.tagName === 'INPUT')); }
  setInterval(() => { if (!document.hidden && !busy()) refreshState(); }, 30000);
  document.addEventListener('visibilitychange', () => { if (!document.hidden) refreshState(); });

  fixSel();
  if (SETUP) renderView();
  else routeFromHash();
})();
