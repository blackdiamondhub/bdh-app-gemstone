"""The Tonight page's own handlers in a real browser (SDK 0.67 results; UX B1/B2, reviewer r1 #3/#4).

The real page, state and command views run in this test's Django (the ``FakeAppliances`` hub and the fake
Gemstone cloud of :class:`ConnectorCase`). Playwright routes every request to ``http://gs.test`` through the
Django test client, so the page talks to the same in-process views the connector tests use; ``bdh.ticket``
is the fake hub's (the shell isn't here). Run with ``GEMSTONE_BROWSER_TESTS=1`` and Playwright's Chromium
installed (the browser test image); skipped otherwise.
"""

import asyncio
import copy
import json
import mimetypes
import os
import time
import types
from concurrent.futures import ThreadPoolExecutor
from unittest import mock, skipUnless
from urllib.parse import urlsplit

from bdh_sdk import appliances as ap
from bdh_sdk.testing import FakeAppliances
from django.conf import settings
from django.contrib.staticfiles import finders
from django.test import tag
from django.urls import reverse

from gemstone import views

from .test_connector import ConnectorCase, cloud, worker

BASE = "http://gs.test"
_067 = "confirmed" in getattr(ap, "STATES", ())
PILL = "() => { const e = document.getElementById('t-res'); return e.hidden ? null : " \
       "{ tone: e.className, pill: e.querySelector('b').textContent, line: e.querySelector('span').textContent }; }"
TOAST = "() => { const t = document.getElementById('gs-toast'); return t.hidden ? null : " \
        "document.getElementById('gs-toast-text').textContent; }"
# A pinned evening (Mercer Island time), inside Autopilot's hours, for state shots that show the schedule card.
EVENING = __import__("datetime").datetime(2026, 12, 10, 19, 30,
                                          tzinfo=__import__("zoneinfo").ZoneInfo("America/Los_Angeles"))


@tag("browser")
@skipUnless(os.environ.get("GEMSTONE_BROWSER_TESTS") == "1", "Run in the browser test image.")
@skipUnless(_067, "SDK 0.67 results (confirmed, final dispatched)")
class TonightPageTests(ConnectorCase):
    def setUp(self):
        super().setUp()
        os.environ.setdefault("DJANGO_ALLOW_ASYNC_UNSAFE", "true")
        self.keys = self.connect("house", "tub")
        self.admin = True
        p = mock.patch.object(views, "is_admin", lambda request: self.admin)
        p.start()
        self.addCleanup(p.stop)
        # ``rewrite(data)`` changes each command answer before the page sees it (e.g. an older hub's final
        # dispatched); None leaves the real answer.
        self.rewrite = None
        self.rewrite_state = None  # ``fn(state_json)`` changes each /api/state/ answer in place
        self.state_gets = 0
        self.posts = []
        self.bodies = []  # each command POST's body, in order
        self.close_on_poll = False  # each status poll runs the hub past the confirm window (sweep)
        self.answers = []  # (method, path tail, status, body) of each command call, for failure messages
        # ``hold(body)`` True keeps that command POST unanswered (a slow hub) in ``held`` until ``release()``.
        self.hold = None
        self.held = []
        self.park_state = False  # True: /api/state/ requests wait in ``parked`` until unpark()
        self.parked = []
        self.fail_state = False  # True: /api/state/ answers 503 (no reading)
        from playwright.sync_api import sync_playwright
        self.pw = sync_playwright().start()
        self.addCleanup(self.pw.stop)
        self.browser = self.pw.chromium.launch(args=["--no-sandbox"])
        self.addCleanup(self.browser.close)
        self.errors = []

    def tearDown(self):
        self.assertEqual(self.errors, [])
        super().tearDown()

    # -- plumbing ------------------------------------------------------------------------------------

    def _handle(self, route):
        req = route.request
        if not req.url.startswith(BASE):
            return route.abort()
        u = urlsplit(req.url)
        if u.path.startswith(settings.STATIC_URL):
            found = finders.find(u.path[len(settings.STATIC_URL):])
            if not found:
                return route.fulfill(status=404, body="")
            with open(found, "rb") as f:
                return route.fulfill(status=200, body=f.read(),
                                     headers={"content-type": mimetypes.guess_type(found)[0] or "text/plain"})
        full = u.path + (f"?{u.query}" if u.query else "")
        if self.park_state and req.method == "GET" and u.path == reverse("gemstone_state"):
            self.parked.append(route)  # no /api/state/ answer until unpark()
            return None
        if self.fail_state and req.method == "GET" and u.path == reverse("gemstone_state"):
            return route.fulfill(status=503, body='{"error": "no reading"}', headers={"content-type": "application/json"})
        real_run = asyncio.run

        def run_off_loop(coro, **kw):  # the fake cloud's calls, off Playwright's running loop
            with ThreadPoolExecutor(1) as pool:
                return pool.submit(real_run, coro, **kw).result()

        cmd = reverse("gemstone_command")
        with mock.patch("asyncio.run", run_off_loop):
            if req.method == "GET" and u.path.startswith(cmd) and u.path != cmd:
                # The connector's next poll: Gemstone is asked again and reports what the lights show.
                cloud.forget()
                with cloud.operation():
                    worker.sync_once()
                if self.close_on_poll:
                    # The hub's window for a control with no sensor runs out: a final dispatched ("Sent").
                    self.hub.advance(600)
                    self.hub.sweep()
            if req.method == "POST":
                body = json.loads(req.post_data_buffer or b"{}") if u.path == cmd else {}
                if body and self.hold and self.hold(body):
                    self.held.append(route)
                    return None
                if body:
                    self.posts.append(body.get("control"))
                    self.bodies.append(body)
                r = self.client.generic("POST", full, req.post_data_buffer or b"",
                                        content_type=req.headers.get("content-type", "application/json"))
            else:
                r = self.client.get(full)
        data = b"".join(r.streaming_content) if getattr(r, "streaming", False) else r.content
        if u.path.startswith(cmd):
            self.answers.append((req.method, u.path[len(cmd):], r.status_code, data[:300]))
        if u.path == reverse("gemstone_state") and r.status_code == 200:
            self.state_gets += 1
            if self.rewrite_state:
                j = json.loads(data)
                self.rewrite_state(j)
                data = json.dumps(j).encode()
        if self.rewrite and u.path.startswith(cmd) and r.status_code == 200:
            j = json.loads(data)
            if j.get("command_id"):
                data = json.dumps(self.rewrite(j)).encode()
        route.fulfill(status=r.status_code, body=data, headers={"content-type": r.get("Content-Type", "text/html")})

    def unpark(self):
        self.park_state = False
        parked, self.parked = self.parked, []
        for route in parked:
            self._handle(route)

    def release(self):
        """Answer the held command POSTs now (the hub reaches them only now)."""
        self.hold = None
        held, self.held = self.held, []
        for route in held:
            self._handle(route)

    def pump_until(self, page, cond, timeout=20):
        deadline = time.monotonic() + timeout
        while not cond() and time.monotonic() < deadline:
            page.wait_for_timeout(100)
        self.assertTrue(cond(), f"posts={self.posts} held={len(self.held)} answers={self.answers[-6:]}")

    @staticmethod
    def is_start(body):
        return body.get("control") == "gemstone_preview" and bool((body.get("value") or {}).get("start"))

    def _ticket(self, req):
        return {"ticket": str(self.hub.ticket(req["key"], req["control"], req["value"],
                                              request_id=req.get("request_id")))}

    # Each toast as it shows: { on, off, text } (performance.now ms), so a test can time how long it stayed. A toast
    # replaced while it's up (new text) ends there and the new one starts.
    REC = ("() => { const t = document.getElementById('gs-toast'), x = document.getElementById('gs-toast-text');"
           " const L = window.__toasts = [];"
           " new MutationObserver(() => { const n = performance.now(), last = L[L.length - 1];"
           " if (t.hidden) { if (last && last.off == null) last.off = n; return; }"
           " if (!last || last.off != null || last.text !== x.textContent) {"
           " if (last && last.off == null) last.off = n; L.push({ on: n, off: null, text: x.textContent }); } })"
           ".observe(t, { attributes: true, attributeFilter: ['hidden'], childList: true, subtree: true,"
           " characterData: true }); }")

    def open(self, w=1920, h=1080, at=None):
        """``at``: a time-zone-aware datetime the browser's clock is fixed at (timers still run)."""
        kw = {"timezone_id": str(at.tzinfo)} if at else {}
        ctx = self.browser.new_context(viewport={"width": w, "height": h}, **kw)
        self.addCleanup(ctx.close)
        page = ctx.new_page()
        if at:
            page.clock.set_fixed_time(at)
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.route("**/*", self._handle)
        page.expose_function("pyTicket", self._ticket)
        page.goto(BASE + reverse("gemstone_index"), wait_until="domcontentloaded")
        page.wait_for_function("document.querySelectorAll('#t-grid > *').length > 0", timeout=20000)
        page.evaluate("() => { window.bdh = window.bdh || {}; window.bdh.ticket = (r) => window.pyTicket(r); }")
        page.evaluate(self.REC)
        page.wait_for_timeout(300)
        return page

    def toast_ms(self, page, pattern, timeout=40):
        """How long the first toast matching ``pattern`` (a JS regex source) stayed up, in ms."""
        js = ("() => { const e = window.__toasts.find(t => new RegExp(" + json.dumps(pattern) + ").test(t.text));"
              " return e && e.off != null ? e.off - e.on : null; }")
        h = page.wait_for_function(js, timeout=timeout * 1000)
        return h.json_value()

    def wait(self, page, js, timeout=30000):
        """``page.wait_for_function``; on a timeout the failure says what the toast and pill showed."""
        from playwright.sync_api import TimeoutError as PwTimeout
        try:
            page.wait_for_function(js, timeout=timeout)
        except PwTimeout:
            self.fail(f"timed out on {js[:80]!r}; toast={page.evaluate(TOAST)!r} pill={page.evaluate(PILL)!r}"
                      f" posts={self.posts} errors={self.errors} answers={self.answers[-6:]}")

    def final_pill(self, page):
        page.wait_for_function("() => { const e = document.getElementById('t-res');"
                               " return !e.hidden && !e.classList.contains('busy'); }", timeout=30000)
        return page.evaluate(PILL)

    def play_first(self, page):
        """Tap the first pattern card: the lights are on (the fake's default), so it plays (gemstone_play)."""
        name = page.evaluate("() => document.querySelector('#t-grid .g-card .nm, #t-grid .g-card').textContent.trim()")
        page.evaluate("() => document.querySelector('#t-grid .g-card').click()")
        return name

    @staticmethod
    def sent_final(j):
        return dict(j, **views.result(ap.CommandResult(j["command_id"], "dispatched", None, ended=True), admin=True))

    # -- B1/B2: Play ---------------------------------------------------------------------------------

    def test_a_confirmed_play_is_outlined_says_who_and_updates_the_hero_at_once(self):
        page = self.open(1920, 1080)
        before = page.inner_text("#t-name")
        self.play_first(page)
        r = self.final_pill(page)
        self.assertEqual(r["tone"], "t-res conf")
        self.assertTrue(r["pill"].startswith("Playing "), r)
        self.assertRegex(r["line"], r"^Confirmed by Gemstone Lights \u00b7 \d{1,2}(:\d\d)? (AM|PM)$")
        # B2: the hero shows the confirmed pattern now (final), not what the lights were last read as.
        hero = page.inner_text("#t-name")
        self.assertEqual("Playing " + hero, r["pill"])
        self.assertNotEqual(hero, before)
        # Visibly a vendor confirmation, not a reading: outlined, not the solid green fill.
        fill = page.evaluate("() => getComputedStyle(document.querySelector('#t-res b')).backgroundColor")
        self.assertNotEqual(fill, "rgba(31, 140, 66, 0.92)")
        self.assertEqual(set(self.posts), {"gemstone_play"})  # one per selected light

    def test_a_confirmed_play_on_a_phone_has_no_time_and_the_taller_hero(self):
        page = self.open(390, 844)
        self.play_first(page)
        r = self.final_pill(page)
        self.assertEqual((r["tone"], r["line"]), ("t-res conf", "Confirmed by Gemstone Lights"))
        self.assertEqual(page.evaluate("() => document.getElementById('t-hero').getBoundingClientRect().height"), 262)

    def test_a_later_reading_replaces_the_confirmed_hero_and_an_older_one_does_not(self):
        page = self.open()
        self.play_first(page)
        self.final_pill(page)
        hero = page.inner_text("#t-name")
        self.assertNotEqual(hero, "Lights off")

        # A read older than the confirmation (a cached copy from before it) still showing the lights off
        # doesn't undo the confirmed hero (GemstoneCore.applyHeld).
        def stale(j):
            for c in j.get("controllers") or []:
                c["state"] = dict(c.get("state") or {}, on=False, read_at=1.0)
        self.rewrite_state = stale
        gets = self.state_gets
        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        deadline = time.monotonic() + 20
        while self.state_gets <= gets and time.monotonic() < deadline:
            page.wait_for_timeout(200)
        self.assertGreater(self.state_gets, gets)
        page.wait_for_timeout(300)
        self.assertEqual(page.inner_text("#t-name"), hero)
        self.rewrite_state = None

        # Someone turns the lights off at the controller: a reading that still disagrees HELD_LAG (30 s)
        # after the confirmation says so (an earlier one may be the cloud catching up).
        self.fake.states["house"]["onState"] = False
        self.fake.states["tub"]["onState"] = False

        def later(j):
            for c in j.get("controllers") or []:
                st = c.get("state") or {}
                if st.get("read_at"):
                    st["read_at"] += 31
        self.rewrite_state = later
        cloud.forget()
        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        page.wait_for_function("document.getElementById('t-name').textContent === 'Lights off'", timeout=30000)

    def test_a_confirmed_play_stays_in_the_hero_while_the_cloud_still_shows_the_old_pattern(self):
        """Live MI 12-11: "Now playing" went back to the old pattern 2 s after a confirmed play: the next
        reading was newer than the confirmation but Gemstone's cloud hadn't caught up yet."""
        page = self.open()
        old = json.loads(json.dumps(self.fake.states["house"]))
        self.play_first(page)
        self.final_pill(page)
        hero = page.inner_text("#t-name")
        self.assertNotEqual(hero, old["pattern"]["name"])
        self.fake.states["house"] = old  # newer reads, the old pattern
        cloud.forget()
        gets = self.state_gets
        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        self.pump_until(page, lambda: self.state_gets > gets)
        page.wait_for_timeout(500)
        self.assertEqual(page.inner_text("#t-name"), hero)
        self.shot(page, "now-playing-held")

    # -- live MI 12-11: a photo that won't load, and a "Show on house" whose outcome is unknown ----------

    def shot(self, page, name):
        out = os.environ.get("GEMSTONE_SHOTS")
        if out:
            os.makedirs(out, exist_ok=True)
            vp = page.viewport_size
            page.screenshot(path=os.path.join(out, f"{name}-{vp['width']}.png"))

    # Lit pixels on the Tonight picture's lights canvas: how many, how many coloured, how many green, and
    # their mean height as a share of the picture (pic box), for the fallback drawing's eave dots.
    DOTS = ("() => { const hero = document.getElementById('t-hero'); const cs = hero.querySelectorAll(':scope > canvas.scn');"
            " const cv = cs[cs.length - 1], pic = hero.querySelector(':scope > .pic'); if (!cv || !pic) return null;"
            " const k = cv.width / cv.getBoundingClientRect().width, d = cv.getContext('2d').getImageData(0, 0, cv.width, cv.height).data;"
            " let lit = 0, hue = 0, green = 0, white = 0, ys = 0;"
            " for (let i = 0; i < d.length; i += 4) { if (d[i + 3] < 60) continue; lit++;"
            " const mx = Math.max(d[i], d[i + 1], d[i + 2]), mn = Math.min(d[i], d[i + 1], d[i + 2]);"
            " if (mx - mn > 40) hue++; if (mn > 200) white++; if (d[i + 1] > d[i] + 60 && d[i + 1] > d[i + 2] + 60) green++;"
            " ys += Math.floor(i / 4 / cv.width) / k; }"
            " const hr = hero.getBoundingClientRect(), pr = pic.getBoundingClientRect();"
            " return { lit, hue, green, white, y: lit ? (hr.top + ys / lit - pr.top) / pr.height : null }; }")

    def _photo_404(self):
        from bdh_sdk.storage import app_state
        for cid in ("house", "tub"):
            app_state("gemstone").set(f"layout:{cid}", {"photo": True, "v": 7, "aspect": 1.5,
                                                         "runs": [{"name": "A", "points": [[0.1, 0.5], [0.9, 0.5]]}]})

    def _rerender(self, page):
        gets = self.state_gets
        cloud.forget()
        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        self.pump_until(page, lambda: self.state_gets > gets)
        page.wait_for_timeout(600)

    def test_a_photo_that_does_not_load_shows_the_drawing_and_the_title_whole(self):
        """The light's photo is on another hub (404 here): the drawing, never a broken image."""
        from gemstone.connector import core
        self._photo_404()
        # What the house really plays: Warm white (warm white LEDs), as on MI.
        self.fake.states["house"]["pattern"]["colors"] = [core.WARM_INT]
        cloud.forget()  # the reading cached at set-up still says the fixture's colours
        for w, h in ((1920, 1080), (390, 844)):
            with self.subTest(width=w):
                page = self.open(w, h)
                self.assertEqual(page.evaluate("() => JSON.parse(document.getElementById('gs-initial').textContent)"
                                               ".controllers[0].layout.photo"), True)
                page.wait_for_function("() => { const p = document.querySelector('#t-hero .pic');"
                                       " return p && (p.querySelector('svg') || p.querySelector('img')); }", timeout=20000)
                page.wait_for_timeout(500)
                self.assertEqual(page.evaluate("() => document.querySelectorAll('#t-hero img').length"), 0)
                self.assertGreaterEqual(page.evaluate("() => document.querySelectorAll('#t-hero .pic svg').length"), 1)
                # The title is all there: not cut by the picture box.
                self.assertTrue(page.evaluate("() => { const t = document.getElementById('t-name');"
                                              " return t.scrollWidth <= t.clientWidth + 1 && t.getBoundingClientRect().width > 0; }"))
                self.shot(page, "photo-404")

    def test_the_fallback_drawings_dots_are_the_playing_patterns_colours_or_dim_white(self):
        """UX on 0.3.0b4: under "Warm white" the fallback drawing's eave showed other colours. The dots are
        the playing pattern's colours; with none known, plain dim white."""
        self._photo_404()
        green = 0xFF00  # pure green on the controller
        for colors, want in (([green], "green"), ([], "white"), (None, "white")):
            with self.subTest(colors=colors):
                if colors is None:  # on, playing a pattern the hub doesn't name
                    self.fake.states["house"]["pattern"] = None
                else:
                    self.fake.states["house"]["pattern"]["colors"] = colors
                    self.fake.states["house"]["pattern"]["animation"] = "motionless"
                cloud.forget()
                page = self.open(1280, 800)
                page.wait_for_function("() => !!document.querySelector('#t-hero .pic svg')", timeout=20000)
                page.wait_for_timeout(800)
                d = page.evaluate(self.DOTS)
                self.assertGreater(d["lit"], 0, d)
                if want == "green":
                    self.assertGreater(d["green"], 0, d)
                    self.assertEqual(d["hue"], d["green"], f"colours other than the pattern's: {d}")
                else:
                    self.assertEqual(d["hue"], 0, f"colours on a pattern with none known: {d}")
                    self.assertEqual(d["white"], d["lit"], f"not plain white (grey reads as off): {d}")

    def test_the_fallback_drawing_stays_across_renders_of_the_same_light(self):
        """Review of 0.3.0b4: a second render of the same light (a state poll) put the photo's layout back
        (aspect and runs) under the drawing, so the dots left the eave."""
        self._photo_404()
        page = self.open(1280, 800)
        page.wait_for_function("() => !!document.querySelector('#t-hero .pic svg')", timeout=20000)
        page.wait_for_timeout(600)
        first = page.evaluate(self.DOTS)
        self.assertAlmostEqual(first["y"], 0.42, delta=0.03, msg=first)
        for _ in range(2):
            self._rerender(page)
            d = page.evaluate(self.DOTS)
            self.assertEqual(page.evaluate("() => document.querySelectorAll('#t-hero img').length"), 0)
            self.assertAlmostEqual(d["y"], 0.42, delta=0.03, msg=d)

    def test_a_show_on_house_whose_outcome_is_unknown_is_amber_and_clear_of_the_button(self):
        """Live MI 12-11: the start's outcome was unknown (CloudError after the permit) and the page said
        "Couldn't reach the lights · Try again" (the not-sent words) in a toast over "Show on house".

        Hub response that triggers it (rewritten here): the gemstone_preview command's status
        ``{"state": "timed_out", "reason": null, "final": true}`` (uncertain, the window ran out)."""
        def unknown(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            if rec.get("control") == "gemstone_preview":
                return dict(j, state="timed_out", reason=None, final=True)
            return j
        self.rewrite = unknown
        start = json.loads(json.dumps(self.fake.states))
        for w, h in ((1920, 1080), (390, 844)):
            with self.subTest(width=w):
                self.fake.states.clear()
                self.fake.states.update(json.loads(json.dumps(start)))  # each width starts from Warm white
                cloud.forget()
                page = self.open(w, h)
                page.evaluate("() => { location.hash = '#create'; }")
                page.wait_for_selector("#c-show", state="visible")
                before = page.inner_text("#c-house-name")
                page.click("#c-show")
                self.wait(page, "() => /Not confirmed/.test(document.getElementById('gs-toast-text').textContent)")
                t = page.evaluate("() => { const t = document.getElementById('gs-toast');"
                                  " return { cls: t.className, text: t.textContent,"
                                  " act: document.getElementById('gs-toast-act').hidden }; }")
                self.assertIn("warn", t["cls"])
                self.assertNotIn("reach", t["text"])
                self.assertTrue(t["act"], "no Try again: it may have gone out")
                overlap = page.evaluate("() => { const a = document.getElementById('gs-toast').getBoundingClientRect(),"
                                        " b = document.getElementById('c-show').getBoundingClientRect();"
                                        " return !(a.bottom <= b.top || a.top >= b.bottom || a.right <= b.left"
                                        " || a.left >= b.right); }")
                self.assertFalse(overlap, "the toast covers Show on house")
                if w > 700:
                    # Inside the preview column: never over the colours, Speed or Brightness beside it.
                    box = page.evaluate("() => { const a = document.getElementById('gs-toast').getBoundingClientRect(),"
                                        " c = document.querySelector('#v-create .c-left').getBoundingClientRect();"
                                        " return { l: a.left, r: a.right, cl: c.left, cr: c.right }; }")
                    self.assertGreaterEqual(box["l"], box["cl"], box)
                    self.assertLessEqual(box["r"], box["cr"], box)
                    self.assertLessEqual(box["r"], 1200, box)
                # "On house" keeps the last confirmed pattern although the lights now read as the try
                # (the fake cloud took it): only a confirmed or observed result moves it.
                self.assertNotEqual(self.fake.states["house"]["pattern"]["name"], before)
                self._rerender(page)
                self.assertEqual(page.inner_text("#c-house-name"), before)
                self.shot(page, "preview-unknown")

    def test_an_older_hubs_final_sent_is_neutral_and_never_moves_the_hero(self):
        """r2 nit (before stable): a final Sent for a different pattern leaves the hero as it was, at both
        widths. Only a later reading of the lights may move it (test_a_later_reading_replaces_...)."""
        self.rewrite = self.sent_final
        start = copy.deepcopy(self.fake.states)
        for w, h in ((1920, 1080), (390, 844)):
            with self.subTest(width=w):
                # Each width from the same lights: the first width's play reached the fake cloud.
                self.fake.states = copy.deepcopy(start)
                cloud.forget()
                page = self.open(w, h, at=EVENING)
                before = page.inner_text("#t-name")
                played = self.play_first(page)
                self.assertNotEqual(played, before, "the test must play a different pattern")
                r = self.final_pill(page)
                self.assertEqual(r, {"tone": "t-res sent", "pill": "Sent", "line": "Check the lights to be sure."})
                page.wait_for_timeout(600)  # anything the answer would redraw has drawn
                self.assertEqual(page.inner_text("#t-name"), before)
                self.shot(page, "final-sent-other-pattern")

    @skipUnless(hasattr(FakeAppliances, "_readings"), "the SDK fake settles from plain readings from 0.67.0b2")
    def test_power_read_back_is_the_solid_observed_pill(self):
        """UX B1: a reading of the lights (observed) is the solid green pill, with no second line."""
        page = self.open()
        page.evaluate("() => document.querySelector('[data-lights]').click()")
        r = self.final_pill(page)
        self.assertEqual(r["tone"], "t-res ok")
        self.assertEqual(r["line"], "")

    # -- r1 #3: Autopilot and Create's undo never overwrite a final Sent -----------------------------

    def test_autopilot_only_sent_keeps_the_sent_toast(self):
        self.close_on_poll = True
        page = self.open()
        page.evaluate("() => { location.hash = '#plan'; }")
        page.wait_for_selector("#ap-on", state="visible", timeout=20000)
        on = page.get_attribute("#ap-on", "aria-pressed")
        page.click("#ap-on")
        self.wait(page, f"() => !document.getElementById('gs-toast').hidden && "
                        f"document.getElementById('ap-on').getAttribute('aria-pressed') !== '{on}'")
        page.wait_for_timeout(800)  # the read-back after the command
        self.assertEqual(page.evaluate(TOAST), "Sent. Check the lights to be sure.")
        self.assertIn("gemstone_autopilot", self.posts)

    def _ap_fail(self, j_fn):
        def rw(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            return j_fn(j) if rec.get("control") == "gemstone_autopilot" else j
        self.rewrite = rw
        page = self.open()
        page.evaluate("() => { location.hash = '#plan'; }")
        page.wait_for_selector("#ap-on", state="visible", timeout=20000)
        on = page.get_attribute("#ap-on", "aria-pressed")
        page.click("#ap-on")
        self.wait(page, "() => !document.getElementById('gs-toast').hidden && "
                        "/^Not/.test(document.getElementById('gs-toast-text').textContent)")
        page.wait_for_timeout(300)
        self.assertEqual(page.get_attribute("#ap-on", "aria-pressed"), on)  # put back
        return page

    HUB = types.MappingProxyType({"words": "HUBWORDS", "detail": "HUBDETAIL"})

    def test_an_autopilot_save_the_hub_refused_says_not_saved_never_the_hubs_text(self):
        for state in ("refused", "failed"):
            with self.subTest(state=state):
                page = self._ap_fail(lambda j, s=state: dict(j, state=s, reason="busy", final=True, text=dict(self.HUB)))
                self.assertEqual(page.evaluate(TOAST), "Not savedTry again.")
                self.assertEqual(page.evaluate("() => document.getElementById('gs-toast').className"), "g-toast err")

    def test_a_paused_autopilot_save_says_not_saved_and_the_p1_words(self):
        page = self._ap_fail(lambda j: dict(j, state="refused", reason="paused", final=True, text=dict(self.HUB)))
        self.assertEqual(page.evaluate(TOAST), "Not savedControl is paused for maintenance.")
        self.assertEqual(page.evaluate("() => document.getElementById('gs-toast').className"), "g-toast err")

    def test_an_unconfirmed_autopilot_save_is_amber(self):
        page = self._ap_fail(lambda j: dict(j, state="timed_out", final=True, text=dict(self.HUB)))
        self.assertEqual(page.evaluate(TOAST), "Not confirmedThe plan may not have saved. Check it, then try again.")
        self.assertEqual(page.evaluate("() => document.getElementById('gs-toast').className"), "g-toast warn")

    def test_undo_only_sent_never_says_the_house_is_back(self):
        page = self.open()
        page.evaluate("() => { location.hash = '#create'; }")
        page.wait_for_selector("#c-show", state="visible")
        page.click("#c-show")
        page.wait_for_function("() => document.getElementById('c-hero').classList.contains('c-try')")
        page.wait_for_timeout(1500)
        self.fake.tx_reply = lambda op, cid: ""  # Gemstone answers the undo without saying it applied
        self.close_on_poll = True
        page.evaluate("() => { location.hash = '#tonight'; }")
        self.wait(page, "() => { const t = document.getElementById('gs-toast-text');"
                        " return !document.getElementById('gs-toast').hidden && /Sent|back/.test(t.textContent); }")
        page.wait_for_timeout(500)
        text = page.evaluate(TOAST)
        self.assertNotIn("back to", text)
        self.assertIn("Sent. Check the lights to be sure.", text)
        self.assertIn("gemstone_undo", self.posts)

    def test_undo_gemstone_confirmed_says_the_house_is_back(self):
        """Negative control: with Gemstone's acknowledgment the usual words stay."""
        page = self.open()
        page.evaluate("() => { location.hash = '#create'; }")
        page.wait_for_selector("#c-show", state="visible")
        page.click("#c-show")
        page.wait_for_function("() => document.getElementById('c-hero').classList.contains('c-try')")
        page.wait_for_timeout(1500)
        page.evaluate("() => { location.hash = '#tonight'; }")
        page.wait_for_function("() => /back to/.test(document.getElementById('gs-toast-text').textContent)",
                               timeout=30000)

    # -- r2 #2: a preview undo says the house is back only when every light came back ----------------

    def _undo_with_tub(self, answer, edit=False):
        """Show a design on both lights, then leave: the House's undo comes back, the Hot Tub's gets ``answer``.
        ``edit``: change a colour first, so the design is saved before leaving."""
        tub = self.keys["tub"]

        def rewrite(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            if rec.get("key") == tub and rec.get("control") == "gemstone_undo":
                return dict(j, **answer)
            return j

        page = self.open()
        page.evaluate("() => { location.hash = '#create'; }")
        page.wait_for_selector("#c-show", state="visible")
        page.click("#c-show")
        page.wait_for_function("() => document.getElementById('c-hero').classList.contains('c-try')")
        page.wait_for_timeout(1500)
        if edit:
            page.evaluate("() => { const p = document.getElementById('c-picker'); p.value = '#ff0000';"
                          " p.dispatchEvent(new Event('input')); }")
            page.wait_for_timeout(2500)  # the live push (800 ms) and the save (1.5 s) both answered
        self.rewrite = rewrite
        page.evaluate("() => { location.hash = '#tonight'; }")
        self.wait(page, "() => { const t = document.getElementById('gs-toast');"
                        " return !t.hidden && /Not sent|Not confirmed|back to/.test(t.textContent); }")
        page.wait_for_timeout(1500)  # nothing later replaces it
        self.assertEqual(self.posts.count("gemstone_undo"), 2, self.answers)
        return page.evaluate(TOAST), page.evaluate("() => document.getElementById('gs-toast').className")

    def test_a_partial_undo_says_not_sent_never_the_house_is_back(self):
        text, cls = self._undo_with_tub({"state": "failed", "reason": "busy", "final": True})
        self.assertNotIn("back to", text)
        self.assertTrue(text.endswith("Not sentTry again."), text)  # head, then its second line
        self.assertEqual(cls, "g-toast err")

    def test_an_undo_one_light_did_not_confirm_says_not_confirmed_in_amber(self):
        text, cls = self._undo_with_tub({"state": "timed_out", "final": True,
                                         "text": {"words": "Not confirmed", "detail": "Check the lights"}})
        self.assertNotIn("back to", text)
        self.assertTrue(text.endswith("Not confirmedThe lights may not have changed. Check them, then try again."),
                        text)
        self.assertEqual(cls, "g-toast warn")

    # -- UX r3: a saved design says so after the failure word, as "Your design is saved." ------------

    def test_a_failed_undo_of_a_saved_design_says_your_design_is_saved_after_not_sent(self):
        text, cls = self._undo_with_tub({"state": "failed", "reason": "busy", "final": True}, edit=True)
        self.assertTrue(text.endswith("Not sentYour design is saved. Try again."), text)
        self.assertNotIn("was saved", text)
        self.assertEqual(cls, "g-toast err")

    def test_an_unconfirmed_undo_of_a_saved_design_says_your_design_is_saved_after_not_confirmed(self):
        text, cls = self._undo_with_tub({"state": "timed_out", "final": True,
                                         "text": {"words": "Not confirmed", "detail": "Check the lights"}}, edit=True)
        self.assertTrue(text.endswith("Not confirmedYour design is saved. The lights may not have changed."
                                      " Check them, then try again."), text)
        self.assertNotIn("was saved", text)
        self.assertEqual(cls, "g-toast warn")

    def test_an_undo_both_lights_came_back_says_the_house_is_back(self):
        """Negative control for the two above: the same two-light undo, both acknowledged."""
        text, cls = self._undo_with_tub({})
        self.assertIn("The house is back to", text)
        self.assertEqual(cls, "g-toast")

    def test_back_sent_on_one_light_and_refused_on_the_other_puts_back_only_the_sent_one(self):
        """Reviewer r1 (b6): a mixed Back, House "Sent" (the hub's final dispatched) and Hot Tub refused
        (the connector kept no undo for it). Only the Hot Tub goes back to the try; the House keeps its undo
        result. Checked when the answer renders (before the next reading) and after a reading."""
        from gemstone.connector import write
        house = self.keys["house"]

        def rewrite(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            if rec.get("key") == house and rec.get("control") == "gemstone_undo":
                return self.sent_final(j)
            return j

        page = self.open(390, 844, at=EVENING)
        page.evaluate("() => { location.hash = '#create'; }")
        page.wait_for_selector("#c-show", state="visible")
        before = self.fake.states["house"]["pattern"]["name"]
        page.click("#c-show")
        page.wait_for_function("() => document.getElementById('c-hero').classList.contains('c-try')")
        page.wait_for_timeout(1500)
        tried = self.fake.states["tub"]["pattern"]["name"]
        self.assertNotEqual(tried, before)
        for k in [k for k in write._undo if k[0] == "tub"]:
            del write._undo[k]
        self.rewrite = rewrite
        page.evaluate("() => { document.getElementById('gs-toast').hidden = true; }")
        page.click("#c-revert")
        self.pump_until(page, lambda: self.posts.count("gemstone_undo") == 2)
        self.wait(page, "() => !document.getElementById('gs-toast').hidden")
        # Lead/UX (b6): only refusals failed, so a refusal naming the refused light, grey, no Try again.
        t = page.evaluate("() => { const t = document.getElementById('gs-toast');"
                          " return { cls: t.className, text: document.getElementById('gs-toast-text').textContent,"
                          " act: document.getElementById('gs-toast-act').hidden }; }")
        self.assertEqual(t["text"], "Hot Tub not put backYour design is still on Hot Tub.", t)
        self.assertEqual(t["cls"], "g-toast sent", t)
        self.assertTrue(t["act"], "no Try again button")
        self.shot(page, "undo-mixed")
        page.evaluate("() => { location.hash = '#tonight'; }")
        page.wait_for_selector("#t-sub", state="visible")

        def sub():
            return page.inner_text("#t-sub")
        self.assertIn(before + " on House", sub())
        self.assertIn(tried + " on Hot Tub", sub())
        self._rerender(page)
        self.assertIn(before + " on House", sub())
        self.assertIn(tried + " on Hot Tub", sub())

    # -- UX (b6): the schedule card said "Off for the night" under LIVE lights that were on ---------------

    def test_after_the_off_time_the_schedule_card_never_says_off_while_a_light_is_on(self):
        """After Autopilot's off time (9 PM here) with a light on (turned on by hand, or an off that didn't
        take), the card says the lights are on; with every light off it still says "Off for the night"."""
        from gemstone.connector import reads
        real = reads.schedule  # the test site has no sunset: tonight's on time is 4:15 PM
        self.enterContext(mock.patch.object(reads, "schedule", lambda *a, **k: dict(real(*a, **k), on_at="16:15")))
        late = EVENING.replace(hour=22, minute=0)
        early = EVENING.replace(hour=14, minute=0)
        for w, h in ((1920, 1080), (390, 844)):
            with self.subTest(width=w):
                page = self.open(w, h, at=late)
                page.wait_for_selector("#t-sched-b", state="visible")
                self.assertIn("9", page.inner_text("#t-sched"))  # the off time is 9 PM: the card is past it
                self.assertEqual(page.inner_text("#t-sched-b"), "On now \u00b7 Schedule is done for tonight")
                self.shot(page, "sched-lit-done")
                page = self.open(w, h, at=early)  # before the on time, with the lights on
                page.wait_for_selector("#t-sched-b", state="visible")
                self.assertEqual(page.inner_text("#t-sched-b"), "On now \u00b7 Schedule starts at 4:15 PM")
                self.shot(page, "sched-lit-starts")
        for cid in ("house", "tub"):
            self.fake.states[cid]["onState"] = False
        cloud.forget()
        with cloud.operation():
            worker.sync_once()  # the connector reads the lights off
        page = self.open(at=late)
        page.wait_for_selector("#t-sched-b", state="visible")
        self.assertEqual(page.inner_text("#t-sched-b"), "Off for the night")
        page = self.open(at=early)
        page.wait_for_selector("#t-sched-b", state="visible")
        self.assertEqual(page.inner_text("#t-sched-b"), "Comes on at 4:15 PM")

    # -- live MI 12-11 (0.3.0b5): Back after "Show on house" was refused invalid_value ---------------------

    def _show_then_back(self, w, h, refuse, at=None):
        """Create, Show on house on the House, then ↺ Back. ``refuse``: the connector has nothing to undo by
        then (its undo store is empty, as after a restart), so it refuses the undo ``invalid_value``: the
        hub's answer the page gets is ``{"state": "refused", "reason": "invalid_value", "final": true,
        "text": {"icon": "info", "words": "Not changed: that value isn't allowed", "tone": "neutral"}}``,
        the one MI answered 0.3.0b5's undo with. Returns (page, name before, name of the try)."""
        from gemstone.connector import write
        page = self.open(w, h, at=at)
        page.evaluate("() => { location.hash = '#create'; }")
        page.wait_for_selector("#c-show", state="visible")
        before = page.inner_text("#c-house-name")
        page.click("#c-show")
        page.wait_for_function("() => document.getElementById('c-hero').classList.contains('c-try')")
        page.wait_for_timeout(1500)
        tried = self.fake.states["house"]["pattern"]["name"]
        self.assertNotEqual(tried, before)
        if refuse:
            write._undo.clear()
        page.evaluate("() => { document.getElementById('gs-toast').hidden = true; }")
        page.click("#c-revert")
        self.pump_until(page, lambda: "gemstone_undo" in self.posts)
        if refuse:
            # The refusal rendered (its toast): checked before the page's next reading (2 s on) could paper
            # over what the answer itself left on screen.
            self.wait(page, "() => !document.getElementById('gs-toast').hidden")
        else:
            page.wait_for_timeout(2500)  # Back answered ok (it says nothing: the house is just back)
        # The page undid each light by the hub's command id of its start (never its own correlation id).
        starts = [b for b in self.bodies if self.is_start(b)]
        undos = [b for b in self.bodies if b.get("control") == "gemstone_undo"]
        self.assertTrue(starts and undos, self.bodies)
        for u in undos:
            of = (u.get("value") or {}).get("of")
            self.assertNotEqual(of, u.get("correlation_id"))
            self.assertEqual((self.hub.commands.get(of) or {}).get("control"), "gemstone_preview", u)
        return page, before, tried

    def test_a_refused_undo_keeps_the_try_on_house_and_says_so_as_a_refusal(self):
        """Live MI 12-11 (0.3.0b5): Back was refused, and the page then said "On house: Eric" (the state before
        the try) while the light still played the try, in a red "Not sent / Try again." toast. A refused
        undo changed nothing: "On house" and Now playing stay on the try; the toast is the hub's refusal,
        neutral, with no Try again."""
        start = json.loads(json.dumps(self.fake.states))
        for w, h in ((1920, 1080), (390, 844)):
            with self.subTest(width=w):
                self.fake.states.clear()
                self.fake.states.update(json.loads(json.dumps(start)))  # each width starts from Warm white
                cloud.forget()
                page, before, tried = self._show_then_back(w, h, refuse=True, at=EVENING)
                self.assertEqual(self.fake.states["house"]["pattern"]["name"], tried)  # nothing was undone
                self.wait(page, "() => !document.getElementById('gs-toast').hidden")
                t = page.evaluate("() => { const t = document.getElementById('gs-toast');"
                                  " return { cls: t.className, text: document.getElementById('gs-toast-text').textContent,"
                                  " act: document.getElementById('gs-toast-act').hidden }; }")
                self.assertEqual(t["cls"], "g-toast sent", t)
                # UX: its own head, grey for everyone; the hub's words ("Not changed: …") go to the log only.
                self.assertEqual(t["text"], "Lights not put backYour design is still on the lights.", t)
                self.assertNotIn("Try again", t["text"])
                self.assertNotIn("Not sent", t["text"])
                self.assertTrue(t["act"], "no Try again button: trying again can't help")
                self.assertEqual(page.inner_text("#c-house-name"), tried)
                self.shot(page, "undo-refused")
                page.evaluate("() => { location.hash = '#tonight'; }")
                page.wait_for_selector("#t-name", state="visible")
                # Now playing: the try, still on the House. The big line names it when every lit light plays
                # it; otherwise it says "Lights on" and the line under it names each light's pattern.
                def now():
                    return page.inner_text("#t-name") + " | " + page.inner_text("#t-sub")
                self.assertTrue(page.inner_text("#t-name") == tried or tried + " on House" in now(), now())
                self.assertNotEqual(page.inner_text("#t-name"), before)
                self.assertNotIn(before + " on House", now())
                self.shot(page, "undo-refused-tonight")
                self._rerender(page)  # the next reading (the lights still play the try) never brings back before
                self.assertNotEqual(page.inner_text("#t-name"), before)
                self.assertNotIn(before + " on House", now())

    def test_back_after_show_on_house_undoes_it_by_the_hub_command_id(self):
        """Negative control: the same Back, the connector still holding the undo: the house is back."""
        start = json.loads(json.dumps(self.fake.states))
        for w, h in ((1920, 1080), (390, 844)):
            with self.subTest(width=w):
                self.fake.states.clear()
                self.fake.states.update(json.loads(json.dumps(start)))
                cloud.forget()
                page, before, tried = self._show_then_back(w, h, refuse=False, at=EVENING)
                self.assertEqual(self.fake.states["house"]["pattern"]["name"], start["house"]["pattern"]["name"])
                text = page.evaluate(TOAST) or ""
                self.assertNotIn("Not", text)
                self.assertEqual(page.inner_text("#c-house-name"), before)
                self.shot(page, "undo-back")
                self._rerender(page)
                self.assertEqual(page.inner_text("#c-house-name"), before)

    def _autosave_show_back(self, w, h, start, outside=None, stale=False):
        """Create at EVENING: a Solid edit (it auto-saves as "Untitled…"), Show on house, a reading while the
        try is on, then Back, confirmed. From the Show on, every reading still shows the try (Gemstone's cloud
        lagging). ``outside(fake_states)``: the lights change after the page's last reading and before the Show
        (the page hasn't read it). ``stale``: the page's reading as the Show goes fails, so what Back puts back
        is unknown to the page. Checks "On house" after Back is confirmed and before any further /api/state/
        answer (what went back; with ``stale``, still the try), then after it. Returns (page, "On house" before
        the Show, the try's name, what went back)."""
        self.fake.states.clear()
        self.fake.states.update(json.loads(json.dumps(start)))
        cloud.forget()
        self.rewrite_state = None
        page = self.open(w, h, at=EVENING)
        page.evaluate("() => { location.hash = '#create'; }")
        page.wait_for_selector("#c-show", state="visible")
        shown = page.inner_text("#c-house-name")
        self.assertEqual(shown, start["house"]["pattern"]["name"])
        page.click("#c-anims button:has-text('Solid')")  # an edit: the design auto-saves (1.5 s on)
        self.wait(page, "() => /Saved|saved/.test(document.getElementById('c-saved').textContent)")
        self.assertEqual(page.inner_text("#c-saved"), "✓ Saved", (self.errors, self.answers[-4:]))
        self.assertTrue(page.inner_text("#c-title").startswith("Untitled"), page.inner_text("#c-title"))
        if outside:
            outside(self.fake.states)
            cloud.forget()
            self.assertEqual(page.inner_text("#c-house-name"), shown)  # the page hasn't read it
        self.fail_state = stale
        p0 = len(self.posts)
        page.click("#c-show")
        page.wait_for_function("() => document.getElementById('c-hero').classList.contains('c-try')")
        page.wait_for_timeout(1500)
        self.fail_state = False
        if stale:
            self.assertEqual(self.posts[p0:].count("gemstone_preview"), 2, self.posts)  # the try went without it
        tried = self.fake.states["house"]["pattern"]["name"]
        self.assertNotEqual(tried, shown)
        # A reading while the try is on (it replaces the page's controllers); from now on every reading shows it.
        seen = {}

        def capture(j):
            for c in j.get("controllers") or []:
                if c.get("state"):
                    seen[str(c["id"])] = json.loads(json.dumps(c["state"]))
        self.rewrite_state = capture
        self._rerender(page)
        self.assertEqual(((seen.get("house") or {}).get("pattern") or {}).get("name"), tried, seen)

        def lag(j):
            for c in j.get("controllers") or []:
                st, was = c.get("state") or {}, seen.get(str(c["id"]))
                if was and st.get("read_at"):
                    c["state"] = dict(was, read_at=st["read_at"])  # a fresh reading, the old answer
        self.rewrite_state = lag
        page.evaluate("() => { document.getElementById('gs-toast').hidden = true; }")
        self.park_state = True
        n = len(self.answers)
        page.click("#c-revert")
        self.pump_until(page, lambda: "gemstone_undo" in self.posts
                        and self.fake.states["house"]["pattern"]["name"] != tried
                        and sum(b'"confirmed"' in a[3] for a in self.answers[n:]) >= 2)
        page.wait_for_function("() => !document.getElementById('c-hero').classList.contains('c-try')")
        page.wait_for_timeout(400)
        put_back = self.fake.states["house"]["pattern"]["name"]
        self.assertNotEqual(put_back, tried)  # the lights went back
        # Confirmed, and no reading answered since: "On house" already says what went back (unknown if stale).
        self.assertEqual(page.inner_text("#c-house-name"), tried if stale else put_back, f"parked={len(self.parked)}")
        gets = self.state_gets
        self.unpark()  # the page's reading 2 s after Back (if it asked yet): newer than the undo, still the try
        self.pump_until(page, lambda: self.state_gets > gets)
        page.wait_for_timeout(600)
        return page, shown, tried, put_back

    def test_a_confirmed_back_shows_what_went_back_at_once_while_the_cloud_still_shows_the_try(self):
        """Live MI 12-11 (0.3.0b6): a Solid edit (auto-saved as "Untitled (1)"), Show on house, then Back, Gemstone
        confirmed in 0.9 s. "On house" and Now playing then said "Untitled (1)" for ~40 s while the lights were
        back on Eric: the page's reading 2 s after Back was newer than the undo, but Gemstone's cloud still
        reported the try, and nothing held the confirmed Back. "On house" and Now playing show the pattern from
        before the try once Back is confirmed, before any further reading, and keep it while the cloud lags."""
        start = json.loads(json.dumps(self.fake.states))
        for w, h in ((1920, 1080), (390, 844)):
            with self.subTest(width=w):
                page, before, tried, put_back = self._autosave_show_back(w, h, start)
                self.assertEqual(put_back, before)
                self.assertEqual(page.inner_text("#c-house-name"), before)
                self._rerender(page)  # and the next one
                self.assertEqual(page.inner_text("#c-house-name"), before)
                self.shot(page, "back-held")
                page.evaluate("() => { location.hash = '#tonight'; }")
                page.wait_for_selector("#t-name", state="visible")
                now = page.inner_text("#t-name") + " | " + page.inner_text("#t-sub")
                self.assertEqual(page.inner_text("#t-name"), before, now)
                self.assertNotIn(tried, now)
                self._rerender(page)
                self.assertEqual(page.inner_text("#t-name"), before)
                self.shot(page, "back-held-tonight")
                # The cloud catches up: a reading naming it agrees, and the page goes on with readings.
                self.rewrite_state = None
                self._rerender(page)
                self.assertEqual(page.inner_text("#t-name"), before)

    def test_a_confirmed_back_holds_what_the_connector_put_back_not_the_page_s_older_reading(self):
        """Reviewer on b7: the hold came from the page's own last reading, while Back puts back what the connector
        kept as the try started. Here the lights changed (Candy cane) after the page last read them: the page
        showed Warm white, the connector kept Candy cane and put it back. "On house" and Now playing show Candy
        cane, never Warm white, while the cloud still shows the try."""
        from .tests import pat
        start = json.loads(json.dumps(self.fake.states))

        def outside(states):
            states["house"]["pattern"] = pat("p-lib", "Candy cane")  # a fixture the fake cloud has
        for w, h in ((1920, 1080), (390, 844)):
            with self.subTest(width=w):
                page, shown, tried, put_back = self._autosave_show_back(w, h, start, outside)
                self.assertEqual((shown, put_back), ("Warm white", "Candy cane"))
                self.assertEqual(page.inner_text("#c-house-name"), "Candy cane")
                page.evaluate("() => { location.hash = '#tonight'; }")
                page.wait_for_selector("#t-name", state="visible")
                now = page.inner_text("#t-name") + " | " + page.inner_text("#t-sub")
                self.assertEqual(page.inner_text("#t-name"), "Candy cane", now)
                self.assertNotIn("Warm white", now)
                self.assertNotIn(tried, now)
                self.shot(page, "back-held-outside")
                self.rewrite_state = None

    def test_a_confirmed_back_leaves_a_light_the_page_didn_t_read_as_the_try_went_until_a_reading(self):
        """Reviewer on 56af79b: a light not read as the try went (the reading failed, or a hold kept it out) was
        still shown back from the page's older ``before`` (Warm white) while the connector put back Candy cane.
        Such a light stays on the try, before Back's answer and after it, until a reading says what it shows."""
        from .tests import pat
        start = json.loads(json.dumps(self.fake.states))

        def outside(states):
            states["house"]["pattern"] = pat("p-lib", "Candy cane")
        for w, h in ((1920, 1080), (390, 844)):
            with self.subTest(width=w):
                page, shown, tried, put_back = self._autosave_show_back(w, h, start, outside, stale=True)
                self.assertEqual((shown, put_back), ("Warm white", "Candy cane"))
                self.assertEqual(page.inner_text("#c-house-name"), tried)  # the lagging reading: still the try
                page.evaluate("() => { location.hash = '#tonight'; }")
                page.wait_for_selector("#t-name", state="visible")
                now = page.inner_text("#t-name") + " | " + page.inner_text("#t-sub")
                self.assertIn(tried + " on House", now)  # both lights still on the try: "Untitled on House · …"
                self.assertNotIn("Warm white", now)
                self.assertNotIn("Candy cane", now)
                # The cloud catches up: the reading decides.
                self.rewrite_state = None
                self._rerender(page)
                self.assertEqual(page.inner_text("#t-name"), "Candy cane")
                self.shot(page, "back-unread")

    # -- r3 HIGH: leaving Create before the preview answers claims nothing until a restore does -------

    def _try_held(self, hold):
        """Open Create, tap Show on house with ``hold`` holding the matching command POSTs unanswered (the page
        sends to one light at a time, so one is held at a time)."""
        page = self.open()
        page.evaluate("() => { location.hash = '#create'; }")
        page.wait_for_selector("#c-show", state="visible")
        self.hold = hold
        page.click("#c-show")
        return page

    def test_leaving_before_the_preview_answers_waits_then_undoes_it(self):
        page = self._try_held(self.is_start)
        self.pump_until(page, lambda: len(self.held) == 1)
        page.evaluate("() => { location.hash = '#tonight'; }")
        page.wait_for_timeout(2000)
        # Nothing has been applied that could be restored yet, so nothing is restored and nothing is claimed.
        self.assertNotIn("back to", page.evaluate(TOAST) or "")
        self.assertNotIn("gemstone_undo", self.posts)
        self.release()  # the previews land; the page now undoes them by their correlation id
        self.wait(page, "() => /back to/.test(document.getElementById('gs-toast-text').textContent)")
        self.assertEqual(self.posts.count("gemstone_undo"), 2, self.answers)
        self.assertNotIn("gemstone_power", self.posts)

    def test_a_preview_that_never_applied_is_not_undone_and_claims_nothing(self):
        page = self._try_held(self.is_start)
        self.pump_until(page, lambda: len(self.held) == 1)
        page.evaluate("() => { location.hash = '#tonight'; }")
        page.wait_for_timeout(1000)

        def refuse(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            if rec.get("control") == "gemstone_preview":
                return dict(j, state="refused", reason="busy", final=True)
            return j
        self.rewrite = refuse
        self.release()
        page.wait_for_timeout(3000)
        self.assertIsNone(page.evaluate(TOAST))  # the house never changed: nothing to say about it
        self.assertNotIn("gemstone_undo", self.posts)
        self.assertNotIn("gemstone_power", self.posts)

    def test_leaving_during_a_live_push_waits_for_it_before_the_undo(self):
        page = self._try_held(None)
        page.wait_for_function("() => document.getElementById('c-hero').classList.contains('c-try')")
        page.wait_for_timeout(1500)
        self.hold = lambda body: body.get("control") == "gemstone_preview"  # the next (live) preview
        page.evaluate("() => { const p = document.getElementById('c-picker'); p.value = '#00ff00';"
                      " p.dispatchEvent(new Event('input')); }")
        self.pump_until(page, lambda: len(self.held) == 1)
        page.evaluate("() => { location.hash = '#tonight'; }")
        page.wait_for_timeout(1500)
        # An undo sent now would be overtaken by the live preview landing after it.
        self.assertNotIn("gemstone_undo", self.posts)
        self.release()
        self.wait(page, "() => /back to/.test(document.getElementById('gs-toast-text').textContent)")
        last_preview = max(i for i, c in enumerate(self.posts) if c == "gemstone_preview")
        self.assertGreater(self.posts.index("gemstone_undo"), last_preview)

    def test_a_kept_try_whose_start_fails_still_says_so(self):
        page = self._try_held(self.is_start)
        self.pump_until(page, lambda: len(self.held) == 1)
        page.click("#c-keep")

        def fail_start(j):
            return dict(j, state="refused", reason="busy", final=True)
        self.rewrite = fail_start
        self.release()
        self.wait(page, "() => /reach the lights/.test(document.getElementById('gs-toast-text').textContent)")

    # -- r3: Tonight's schedule and "Lights stay off tonight" say nothing until the hub answers ---------

    def _sched(self, page):
        page.click("#t-sched")
        page.wait_for_selector("#gs-pop.g-schp", state="visible", timeout=20000)

    def _other_off_time(self, page):
        opts = page.eval_on_selector_all("#gs-pop select.g-sel option",
                                         "os => os.filter(o => !o.selected && o.value).map(o => o.value)")
        self.assertTrue(opts, "no other off time to pick")
        return opts[0]

    def _confirm_tonight(self, j):
        """A hub that confirmed the schedule write (the fake has no acknowledgment for it, so it never does)."""
        rec = self.hub.commands.get(j["command_id"]) or {}
        return dict(j, state="confirmed", final=True) if rec.get("control") == "gemstone_tonight" else j

    def _staged(self, control):
        """Answers for ``control`` follow ``self.stage``: 'pending' = handed to Gemstone, still pending
        (dispatched, not final); 'final' = the hub's final "Sent"; 'refuse' = a later refusal."""
        self.stage = "pending"

        def rw(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            if rec.get("control") != control:
                return j
            if self.stage == "refuse":
                return dict(j, state="refused", reason="busy", final=True,
                            text={"words": "HUBWORDS", "detail": "HUBDETAIL"})
            return dict(j, state="dispatched", reason=None, final=self.stage == "final")
        self.rewrite = rw

    def _chip(self, page):
        # ``a``: the label without its caret (the caret's place holds the spinner while busy, UX r5).
        return page.evaluate("() => { const b = document.getElementById('t-sched'), r = b.getBoundingClientRect();"
                             " const a = document.getElementById('t-sched-a'), c = a.querySelector('.t-caret');"
                             " return { a: a.textContent.replace('\u25be', '').trim(),"
                             " caret: c ? c.textContent : null, spin: !!(c && c.classList.contains('busy')),"
                             " last: !!c && a.lastElementChild === c,"
                             " b: document.getElementById('t-sched-b').textContent,"
                             " busy: b.getAttribute('aria-busy'), w: Math.round(r.width), h: Math.round(r.height) }; }")

    def _sel(self, page):
        return page.eval_on_selector("#gs-pop select.g-sel", "s => ({ v: s.value, off: s.disabled })")

    @staticmethod
    def _label(page, value):
        return page.eval_on_selector(f"#gs-pop select.g-sel option[value='{value}']",
                                     "o => o.textContent.replace(' (after midnight)', '')")

    def test_a_schedule_change_claims_nothing_until_the_hub_answers(self):
        self.rewrite = self._confirm_tonight
        page = self.open()
        self._sched(page)
        to = self._other_off_time(page)
        before, sel = self._chip(page), self._sel(page)
        self.hold = lambda body: body.get("control") == "gemstone_tonight"
        page.select_option("#gs-pop select.g-sel", to)
        self.pump_until(page, lambda: len(self.held) == 1)
        page.wait_for_timeout(500)
        self.assertIsNone(page.evaluate(TOAST))  # nothing said before the answer
        during = self._chip(page)
        # The chip and popover keep the schedule as it is, plus the spinner: not the request.
        self.assertEqual((during["a"], during["b"], during["busy"]), (before["a"], before["b"], "true"))
        self.assertEqual(self._sel(page), {"v": sel["v"], "off": True})
        self.release()
        self.wait(page, "() => /^Lights go off at/.test(document.getElementById('gs-toast-text').textContent)")
        self.assertEqual(self._chip(page)["busy"], "false")
        self.assertEqual(self._sel(page), {"v": to, "off": False})
        # Done is one line, no "Confirmed by" (UX).
        self.assertEqual(page.evaluate("() => document.querySelectorAll('#gs-toast-text .g-tline').length"), 0)
        self.assertNotIn("Confirmed", page.evaluate(TOAST))

    def test_the_spinner_never_resizes_the_chip_or_hides_its_label(self):
        for w, h in ((1920, 1080), (390, 844)):
            with self.subTest(width=w):
                page = self.open(w, h)
                before = self._chip(page)
                self._sched(page)
                self.hold = lambda body: body.get("control") == "gemstone_tonight"
                page.select_option("#gs-pop select.g-sel", self._other_off_time(page))
                self.pump_until(page, lambda: len(self.held) == 1)
                page.wait_for_timeout(300)
                during = self._chip(page)
                self.assertEqual(during["busy"], "true")
                self.assertEqual((during["w"], during["h"], during["a"]), (before["w"], before["h"], before["a"]))
                self.assertGreaterEqual(during["h"], 48)
                # UX r5: the spinner takes the caret's place, right after the label, never a corner.
                self.assertEqual((before["caret"], before["spin"], before["last"]), ("\u25be", False, True))
                self.assertEqual((during["caret"], during["spin"], during["last"]), ("", True, True))
                spin = page.evaluate("() => { const c = document.querySelector('#t-sched-a .t-caret'),"
                                     " s = getComputedStyle(c), r = c.getBoundingClientRect();"
                                     " return { anim: s.animationName, w: r.width, h: r.height,"
                                     " corner: getComputedStyle(document.getElementById('t-sched'), '::after').animationName }; }")
                self.assertEqual(spin["anim"], "gs-spin")
                self.assertEqual(spin["corner"], "none")
                if w == 1920:
                    self.assertGreaterEqual(min(spin["w"], spin["h"]), 24)
                self.release()

    SENT_WALL = (r"^Sent \u00b7 {what}Gemstone doesn't confirm schedules\. "
                 r"Check the lights (tomorrow )?at {at}\.$")

    def test_an_off_time_gemstone_took_says_sent_stops_the_spinner_and_shows_it(self):
        """Handed to Gemstone (dispatched, still pending): the spinner stops, the popover comes back, the
        chip shows the new off time, framed by the neutral Sent toast (UX); never "Lights go off at" alone."""
        import re
        self._staged("gemstone_tonight")
        page = self.open()
        self._sched(page)
        to = self._other_off_time(page)
        label = self._label(page, to)
        before, sel = self._chip(page), self._sel(page)
        self.hold = lambda body: body.get("control") == "gemstone_tonight"
        page.select_option("#gs-pop select.g-sel", to)
        self.pump_until(page, lambda: len(self.held) == 1)
        page.wait_for_timeout(300)
        self.assertEqual(self._chip(page)["a"], before["a"])  # not before it was sent
        self.release()
        self.wait(page, "() => !document.getElementById('gs-toast').hidden")
        text = page.evaluate(TOAST)
        self.assertRegex(text, self.SENT_WALL.format(what=re.escape("Lights go off at " + label), at=re.escape(label)))
        self.assertEqual(page.evaluate("() => document.getElementById('gs-toast').className"), "g-toast sent")
        after = self._chip(page)
        self.assertEqual(after["busy"], "false")
        self.assertIn(label, after["a"])
        self.assertEqual(self._sel(page), {"v": to, "off": False})
        # The hub's final word: still Sent, nothing else said. Then a reading of Gemstone's schedule (here:
        # it still has the old off time) replaces the change that was only sent.
        old = sel["v"]
        self.rewrite_state = lambda j: j.get("schedule") and j["schedule"].update(off_time=old)
        self.stage = "final"
        page.wait_for_timeout(4000)
        self.assertNotIn("Not", page.evaluate(TOAST) or "")
        self.wait(page, f"() => document.getElementById('t-sched-a').textContent.replace('\u25be', '').trim()"
                        f" === {before['a']!r}")

    def test_a_refusal_after_sent_replaces_it_and_puts_the_chip_back(self):
        self._staged("gemstone_tonight")
        page = self.open()
        self._sched(page)
        before = self._chip(page)
        to = self._other_off_time(page)
        label = self._label(page, to)
        page.select_option("#gs-pop select.g-sel", to)
        self.wait(page, "() => /^Sent/.test(document.getElementById('gs-toast-text').textContent)")
        self.assertIn(label, self._chip(page)["a"])
        self.stage = "refuse"
        self.wait(page, "() => /^Not sent/.test(document.getElementById('gs-toast-text').textContent)")
        self.assertEqual(page.evaluate(TOAST), "Not sentTry again.")
        self.assertEqual(page.evaluate("() => document.getElementById('gs-toast').className"), "g-toast err")
        page.wait_for_timeout(300)
        self.assertEqual(self._chip(page)["a"], before["a"])

    def test_an_off_time_sent_on_a_phone_says_sent_and_when_to_look(self):
        import re
        self._staged("gemstone_tonight")
        page = self.open(390, 844)
        self._sched(page)
        to = self._other_off_time(page)
        label = self._label(page, to)
        page.select_option("#gs-pop select.g-sel", to)
        self.wait(page, "() => !document.getElementById('gs-toast').hidden")
        self.assertRegex(page.evaluate(TOAST), r"^SentCheck the lights (tomorrow )?at " + re.escape(label) + r"\.$")

    def test_lights_stay_off_tonight_sent_names_tonights_on_time_and_keeps_the_hero(self):
        import re
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from gemstone.connector import reads
        self._staged("gemstone_dark_tonight")
        # Tonight's on time (the test site has no sunset, so set it): the Sent line names it.
        real = reads.schedule
        self.enterContext(mock.patch.object(reads, "schedule", lambda *a, **k: dict(real(*a, **k), on_at="16:45")))
        # The page's clock is pinned before the on time: after it the line says to check the lights now
        # (test_stay_off_after_the_on_time_passed_*), so an unpinned clock failed every evening.
        page = self.open(at=datetime(2026, 12, 10, 14, 0, tzinfo=ZoneInfo("America/Los_Angeles")))
        hero = page.inner_text("#t-name")
        before = self._chip(page)
        self._sched(page)
        self.hold = lambda body: body.get("control") == "gemstone_dark_tonight"
        page.click("#gs-pop .g-tg")
        self.pump_until(page, lambda: len(self.held) >= 1)
        page.wait_for_timeout(300)
        self.assertEqual(self._chip(page)["a"], before["a"])  # not "Schedule off" before it was sent
        self.release()
        self.wait(page, "() => !document.getElementById('gs-toast').hidden")
        text = page.evaluate(TOAST)
        self.assertRegex(text, self.SENT_WALL.format(what=re.escape("Lights stay off tonight"),
                                                     at=re.escape("4:45 PM")))
        self.assertEqual(page.inner_text("#t-name"), hero)  # Sent never turns the hero off
        # The request, framed by Sent: tonight only (the connector keeps the lights off until morning).
        after = self._chip(page)
        self.assertEqual((after["a"], after["b"]), ("\U0001f319 Off tonight", "Comes on again tomorrow"))

    def test_a_schedule_change_gemstone_does_not_acknowledge_ends_sent_through_the_real_hub(self):
        """No rewrite: the fake hub and connector as they are. Gemstone answers a schedule write with nothing
        to check, so it ends Sent (never "Lights go off at ..." alone)."""
        self.close_on_poll = True
        page = self.open()
        self._sched(page)
        page.select_option("#gs-pop select.g-sel", self._other_off_time(page))
        self.wait(page, "() => !document.getElementById('gs-toast').hidden")
        page.wait_for_timeout(500)
        self.assertRegex(page.evaluate(TOAST), r"^Sent \u00b7 Lights go off at ")
        self.assertEqual(self._chip(page)["busy"], "false")

    def test_lights_stay_off_tonight_turns_the_hero_off_only_on_the_answer(self):
        page = self.open()
        self.assertNotEqual(page.inner_text("#t-name"), "Lights off")
        before = self._chip(page)
        self._sched(page)
        self.hold = lambda body: body.get("control") == "gemstone_dark_tonight"
        page.click("#gs-pop .g-tg")
        self.pump_until(page, lambda: len(self.held) == 1)
        page.wait_for_timeout(500)
        self.assertIsNone(page.evaluate(TOAST))
        self.assertNotEqual(page.inner_text("#t-name"), "Lights off")  # not before the answer
        self.assertEqual(self._chip(page)["a"], before["a"])  # nor "Off tonight" on the chip
        self.assertEqual(page.get_attribute("#gs-pop .g-tg", "aria-label"), "Schedule on")
        self.release()
        self.wait(page, "() => document.getElementById('gs-toast-text').textContent === 'Lights stay off tonight'")
        self.assertEqual(page.inner_text("#t-name"), "Lights off")
        self.assertEqual(self._chip(page)["a"], "\U0001f319 Off tonight")

    def test_a_refused_schedule_change_says_not_sent_and_puts_the_time_back(self):
        def refuse(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            return dict(j, state="refused", reason="busy", final=True) if rec.get("control") == "gemstone_tonight" else j
        page = self.open()
        self._sched(page)
        was = page.eval_on_selector("#gs-pop select.g-sel", "s => s.value")
        self.rewrite = refuse
        page.select_option("#gs-pop select.g-sel", self._other_off_time(page))
        self.wait(page, "() => !document.getElementById('gs-toast').hidden")
        page.wait_for_timeout(500)
        self.assertEqual(page.evaluate(TOAST), "Not sentTry again.")
        self.assertEqual(page.evaluate("() => document.getElementById('gs-toast').className"), "g-toast err")
        self.assertEqual(page.eval_on_selector("#gs-pop select.g-sel", "s => s.value"), was)
        self.assertEqual(self._chip(page)["busy"], "false")

    def test_an_unconfirmed_schedule_change_is_amber_in_the_schedules_words(self):
        """UX r5: the schedule's words, not the lights'; shorter on a phone."""
        def timeout(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            if rec.get("control") != "gemstone_tonight":
                return j
            return dict(j, state="timed_out", final=True, text={"words": "Not confirmed", "detail": "Check the lights"})
        for (w, h), line in (((1920, 1080), "The schedule may not have changed. Check it, then try again."),
                             ((390, 844), "Check the schedule, then try again.")):
            with self.subTest(width=w):
                self.rewrite = None
                page = self.open(w, h)
                self._sched(page)
                self.rewrite = timeout
                page.select_option("#gs-pop select.g-sel", self._other_off_time(page))
                self.wait(page, "() => !document.getElementById('gs-toast').hidden")
                page.wait_for_timeout(500)
                self.assertEqual(page.evaluate(TOAST), "Not confirmed" + line)
                self.assertEqual(page.evaluate("() => document.getElementById('gs-toast').className"), "g-toast warn")

    def test_an_older_hubs_final_sent_for_lights_off_tonight_says_sent_and_moves_nothing(self):
        self.rewrite = self.sent_final
        page = self.open()
        before = page.inner_text("#t-name")
        self._sched(page)
        page.click("#gs-pop .g-tg")
        self.wait(page, "() => !document.getElementById('gs-toast').hidden")
        page.wait_for_timeout(800)
        # No on time known (no sunset for the site): no time is made up; "at sunset" (UX r5).
        self.assertEqual(page.evaluate(TOAST), "Sent \u00b7 Lights stay off tonightGemstone doesn't confirm schedules. "
                                               "Check the lights at sunset.")
        self.assertEqual(page.evaluate("() => document.getElementById('gs-toast').className"), "g-toast sent")
        self.assertEqual(page.inner_text("#t-name"), before)

    def test_a_paused_schedule_change_says_the_p1_words_for_guests_and_admins(self):
        self.hub.paused = True
        for admin, words in ((False, "Control is paused for now. Try again later."),
                             (True, "Control is paused for maintenance.")):
            with self.subTest(admin=admin):
                self.admin = admin
                page = self.open()
                before = page.inner_text("#t-name")
                self._sched(page)
                page.click("#gs-pop .g-tg")
                self.wait(page, "() => !document.getElementById('gs-toast').hidden")
                page.wait_for_timeout(500)
                self.assertEqual(page.evaluate(TOAST), "Not sent" + words)
                self.assertEqual(page.evaluate("() => document.getElementById('gs-toast').className"), "g-toast err")
                self.assertEqual(page.inner_text("#t-name"), before)

    # -- UX r5: the busy popover, and back on with no on time known ---------------------------------

    OPACITY = ("el => { let o = 1; for (let e = el; e; e = e.parentElement) o *= parseFloat(getComputedStyle(e).opacity);"
               " return Math.round(o * 100) / 100; }")

    def test_a_busy_popover_dims_every_control_the_same_and_the_phone_heading_spins(self):
        for w, h in ((1920, 1080), (390, 844)):
            with self.subTest(width=w):
                page = self.open(w, h)
                self._sched(page)
                ctl = ["#gs-pop .g-tg", "#gs-pop .g-step button:first-child", "#gs-pop .g-step button:last-child",
                       "#gs-pop select.g-sel"]
                idle = [page.eval_on_selector(s, self.OPACITY) for s in ctl]
                self.hold = lambda body: body.get("control") == "gemstone_tonight"
                page.select_option("#gs-pop select.g-sel", self._other_off_time(page))
                self.pump_until(page, lambda: len(self.held) == 1)
                page.wait_for_timeout(300)
                busy = [page.eval_on_selector(s, self.OPACITY) for s in ctl]
                self.assertEqual(busy, [0.45] * 4, f"idle={idle}")  # the same dim on all, - and + included
                spin = page.evaluate("() => { const s = document.querySelector('#gs-pop .g-schh .g-schspin');"
                                     " return s ? getComputedStyle(s).display : null; }")
                self.assertEqual(spin, "inline-block" if w == 390 else "none")
                self.release()
                self.wait(page, "() => document.getElementById('t-sched').getAttribute('aria-busy') === 'false'")
                self.assertIsNone(page.query_selector("#gs-pop .g-schspin"))
                self.assertNotEqual(page.eval_on_selector("#gs-pop select.g-sel", self.OPACITY), 0.45)

    def test_back_on_tonight_with_no_on_time_known_says_sunset(self):
        page = self.open()  # the test site has no sunset: no on time known
        self._sched(page)
        page.click("#gs-pop .g-tg")
        self.wait(page, "() => document.getElementById('gs-toast-text').textContent === 'Lights stay off tonight'")
        self.assertEqual(self._chip(page)["a"], "\U0001f319 Off tonight")
        self._staged("gemstone_dark_tonight")
        page.wait_for_selector("#gs-pop .g-tg[aria-label='Schedule off tonight']", timeout=20000)
        page.click("#gs-pop .g-tg")
        # Read in the same tick it shows (the Sent toast hides itself after 4 s).
        text = page.wait_for_function("() => { const t = document.getElementById('gs-toast'),"
                                      " x = document.getElementById('gs-toast-text').textContent;"
                                      " return !t.hidden && /^Sent/.test(x) ? x : null; }", timeout=30000).json_value()
        self.assertEqual(text, "Sent \u00b7 Lights come on at sunsetGemstone doesn't confirm schedules. "
                               "Check the lights at sunset.")

    # -- r5 HIGH: only the newest change's result counts ---------------------------------------------

    def _ordered(self, *controls):
        """Answers for ``controls`` by the order their changes were made (one key per control and value): ``self.stages[i]``
        for the i-th: 'pending' (dispatched, not final; the default), 'superseded', 'observed' or 'refuse'.
        ``self.delivered`` holds each i whose staged answer reached the page."""
        self.stages, self.delivered, order, keys = {}, set(), [], {}  # keys: as first seen (the POST's answer)

        def rw(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            if rec.get("control") not in controls:
                return j
            k = keys.setdefault(j["command_id"], json.dumps([rec.get("control"), rec.get("value")], sort_keys=True))
            if k not in order:
                order.append(k)
            i = order.index(k)
            st = self.stages.get(i, "pending")
            if st != "pending":
                self.delivered.add(i)
            if st == "superseded":
                return dict(j, state="failed", reason="superseded", final=True, text=None)
            if st == "observed":
                return dict(j, state="observed", reason=None, final=True)
            if st == "refuse":
                return dict(j, state="refused", reason="busy", final=True,
                            text={"words": "HUBWORDS", "detail": "HUBDETAIL"})
            return dict(j, state="dispatched", reason=None, final=False)
        self.rewrite = rw

    def test_an_older_schedule_answer_after_a_newer_sent_changes_nothing(self):
        """10 PM reaches Sent, the guest picks 11 PM (Sent too), then 10 PM's answer lands: superseded, done
        or refused, it never moves the chip, the schedule or the toast off 11 PM."""
        import re
        for older in ("superseded", "observed", "refuse"):
            with self.subTest(older=older):
                self._ordered("gemstone_tonight")
                page = self.open()
                self._sched(page)
                first = self._other_off_time(page)
                page.select_option("#gs-pop select.g-sel", first)
                self.wait(page, "() => /^Sent/.test(document.getElementById('gs-toast-text').textContent)")
                self.assertIn(self._label(page, first), self._chip(page)["a"])
                second = self._other_off_time(page)
                label = self._label(page, second)
                page.select_option("#gs-pop select.g-sel", second)
                self.wait(page, "() => /^Sent \u00b7 Lights go off at " + re.escape(label)
                          + "/.test(document.getElementById('gs-toast-text').textContent)")
                want = page.evaluate(TOAST)
                # Both are still out: the older one's pending answers never re-frame the chip as its own.
                seen = set()
                for _ in range(30):
                    seen.add(self._chip(page)["a"])
                    page.wait_for_timeout(100)
                self.assertTrue(all(a.endswith("\u2192 " + label) for a in seen), seen)
                self.stages[0] = older
                self.pump_until(page, lambda: 0 in self.delivered)
                page.wait_for_timeout(800)
                # Not "Lights go off at 10 PM", nor "Not sent" (the Sent toast may have hidden itself by now).
                self.assertIn(page.evaluate(TOAST), (want, None))
                self.assertTrue(self._chip(page)["a"].endswith("\u2192 " + label), self._chip(page))
                self.assertEqual(self._sel(page)["v"], second)
                page.context.close()  # its poller stops: the next subtest's answers are its own

    def test_a_schedule_change_superseded_elsewhere_claims_nothing(self):
        """The only change on this page is replaced by one from elsewhere: no success, the chip goes back."""
        self._ordered("gemstone_tonight")
        page = self.open()
        self._sched(page)
        before, old = self._chip(page), self._sel(page)["v"]
        to = self._other_off_time(page)
        page.select_option("#gs-pop select.g-sel", to)
        self.wait(page, "() => /^Sent/.test(document.getElementById('gs-toast-text').textContent)")
        sent = page.evaluate(TOAST)
        # The change that replaced it (elsewhere) left Gemstone at the old time.
        self.rewrite_state = lambda j: j.get("schedule") and j["schedule"].update(off_time=old)
        self.stages[0] = "superseded"
        self.pump_until(page, lambda: 0 in self.delivered)
        self.wait(page, f"() => document.getElementById('t-sched-a').textContent.replace('\u25be', '').trim()"
                        f" === {before['a']!r}")
        self.assertIn(page.evaluate(TOAST), (None, sent))  # never "Lights go off at ...", never "Not sent"

    def test_an_older_play_answer_after_a_newer_tap_never_moves_the_hero(self):
        """Play a pattern, then (while it's out) turn the lights off: the play's answer, landing after the
        newer tap, never puts its pattern on the hero; the newer one's answer does move the lights."""
        self._ordered("gemstone_play", "power")
        page = self.open()
        hero = page.inner_text("#t-name")
        self.assertEqual(page.get_attribute("[data-lights]:not(.g-mlights)", "aria-pressed"), "true")
        names = page.evaluate("() => [...document.querySelectorAll('#t-grid .g-card')].map(c =>"
                              " (c.querySelector('.g-cn') || c).textContent.trim())")
        pick = next((i for i, n in enumerate(names) if n not in hero), None)
        self.assertIsNotNone(pick, (hero, names))
        page.evaluate(f"() => document.querySelectorAll('#t-grid .g-card')[{pick}].click()")
        self.pump_until(page, lambda: "gemstone_play" in self.posts)
        page.wait_for_timeout(500)
        page.evaluate("() => document.querySelector('[data-lights]:not(.g-mlights)').click()")
        self.pump_until(page, lambda: "power" in self.posts)
        page.wait_for_timeout(300)
        self.stages[0] = "observed"  # the play's answer, while the lights-off tap is still out
        self.pump_until(page, lambda: 0 in self.delivered)
        page.wait_for_timeout(800)
        self.assertEqual(page.inner_text("#t-name"), hero)  # never the older tap's pattern
        self.assertNotIn(names[pick], page.inner_text("#t-name"))
        live = "() => document.getElementById('t-hero').classList.contains('g-lv')"
        self.assertTrue(page.evaluate(live))  # still on: the lights-off answer isn't in yet
        self.stages[1] = "observed"
        self.pump_until(page, lambda: 1 in self.delivered)
        self.wait(page, "() => !document.getElementById('t-hero').classList.contains('g-lv')")
        self.assertNotIn(names[pick], page.inner_text("#t-name"))

    def test_an_autopilot_save_superseded_elsewhere_claims_nothing(self):
        def rw(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            if rec.get("control") == "gemstone_autopilot":
                return dict(j, state="failed", reason="superseded", final=True, text=None)
            return j
        self.rewrite = rw
        page = self.open()
        page.evaluate("() => { location.hash = '#plan'; }")
        page.wait_for_selector("#ap-on", state="visible", timeout=20000)
        page.click("#ap-on")
        self.pump_until(page, lambda: "gemstone_autopilot" in self.posts)
        page.wait_for_timeout(2500)
        self.assertIsNone(page.evaluate(TOAST))  # never "Autopilot on/off", never "Not saved"

    # -- r1 #4: every light refused because control is paused --------------------------------------

    def test_paused_says_the_p1_words_for_guests_and_admins(self):
        self.hub.paused = True
        for admin, words in ((False, "Control is paused for now. Try again later."),
                             (True, "Control is paused for maintenance.")):
            with self.subTest(admin=admin):
                self.admin = admin
                page = self.open()
                self.play_first(page)
                r = self.final_pill(page)
                self.assertEqual(r, {"tone": "t-res err", "pill": "Not sent", "line": words})

    # -- r6 HIGH: a light a newer change replaced isn't a success; the rest never claims the whole house -

    PARTIAL_LINE = r"Changed on [^.]+\. Couldn\u2019t send to [^.]+\. Try again\."

    def _split(self, control, other=None):
        """``control``'s answer: the Hot Tub's replaced by a newer change (failed, superseded); the House's
        ``other`` (default: Gemstone confirmed it)."""
        tub = self.keys["tub"]

        def rw(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            if rec.get("control") != control:
                return j
            if rec.get("key") == tub:
                return dict(j, state="failed", reason="superseded", final=True, text=None)
            return dict(j, **(other or {"state": "confirmed", "reason": None, "final": True}))
        self.rewrite = rw

    def test_an_undo_one_light_superseded_says_not_sent_never_the_house_is_back(self):
        text, cls = self._undo_with_tub({"state": "failed", "reason": "superseded", "final": True, "text": None})
        self.assertNotIn("back to", text)
        self.assertTrue(text.endswith("Not sentTry again."), text)
        self.assertEqual(cls, "g-toast err")

    def test_lights_off_tonight_confirmed_on_one_light_and_superseded_on_the_other_is_not_done(self):
        import re
        page = self.open()
        before = self._chip(page)
        self._split("gemstone_dark_tonight")
        self._sched(page)
        page.click("#gs-pop .g-tg")
        self.wait(page, "() => !document.getElementById('gs-toast').hidden")
        page.wait_for_timeout(800)
        text = page.evaluate(TOAST)
        self.assertNotEqual(text, "Lights stay off tonight")
        self.assertRegex(text, "^Not sent" + self.PARTIAL_LINE + "$")
        self.assertEqual(page.evaluate("() => document.getElementById('gs-toast').className"), "g-toast err")
        # The chip never says the whole schedule is off tonight.
        self.assertEqual(self._chip(page)["a"], before["a"])
        self.assertFalse(re.search("Off tonight", self._chip(page)["a"]))

    def test_a_schedule_change_both_lights_confirmed_is_done(self):
        """Negative control for the one above: every light confirmed is the one-line done."""
        def rw(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            return dict(j, state="confirmed", final=True) if rec.get("control") == "gemstone_dark_tonight" else j
        self.rewrite = rw
        page = self.open()
        self._sched(page)
        page.click("#gs-pop .g-tg")
        self.wait(page, "() => document.getElementById('gs-toast-text').textContent === 'Lights stay off tonight'")
        self.assertEqual(self._chip(page)["a"], "\U0001f319 Off tonight")

    def test_a_play_confirmed_on_one_light_and_superseded_on_the_other_is_not_a_success(self):
        self._split("gemstone_play")
        page = self.open()
        self.play_first(page)
        r = self.final_pill(page)
        self.assertEqual((r["tone"], r["pill"]), ("t-res err", "Not sent"), r)
        self.assertRegex(r["line"], "^" + self.PARTIAL_LINE + "$")

    # -- UX r6 A: staying off after tonight's on time has passed --------------------------------------

    def _stay_off_sent(self, w, h, hour, minute=0):
        from datetime import datetime
        from zoneinfo import ZoneInfo

        from gemstone.connector import reads
        self._staged("gemstone_dark_tonight")
        real = reads.schedule
        self.enterContext(mock.patch.object(reads, "schedule", lambda *a, **k: dict(real(*a, **k), on_at="16:45")))
        page = self.open(w, h, at=datetime(2026, 12, 10, hour, minute, tzinfo=ZoneInfo("America/Los_Angeles")))
        self._sched(page)
        page.click("#gs-pop .g-tg")
        return page.wait_for_function("() => { const t = document.getElementById('gs-toast'),"
                                      " x = document.getElementById('gs-toast-text').textContent;"
                                      " return !t.hidden && /^Sent/.test(x) ? x : null; }", timeout=30000).json_value()

    def test_stay_off_after_the_on_time_passed_says_check_the_lights_are_off_now(self):
        self.assertEqual(self._stay_off_sent(1920, 1080, 21),
                         "Sent \u00b7 Lights stay off tonightGemstone doesn't confirm schedules. "
                         "Check that the lights are off now.")

    def test_stay_off_after_the_on_time_passed_on_a_phone(self):
        self.assertEqual(self._stay_off_sent(390, 844, 21), "SentCheck that the lights are off now.")

    def test_stay_off_before_the_on_time_names_it(self):
        self.assertEqual(self._stay_off_sent(1920, 1080, 15),
                         "Sent \u00b7 Lights stay off tonightGemstone doesn't confirm schedules. "
                         "Check the lights at 4:45 PM.")

    # -- UX r6 B: how long each result toast stays; a tap closes it; a pointer on it holds it ---------

    def assertStayed(self, ms, want):
        self.assertGreaterEqual(ms, want - 50)
        self.assertLess(ms, want + 1500)

    def test_a_one_line_success_toast_stays_4_s(self):
        page = self.open()
        self._sched(page)
        page.click("#gs-pop .g-tg")
        self.assertStayed(self.toast_ms(page, "^Lights stay off tonight$"), 4000)

    def test_a_sent_toast_with_what_to_check_stays_8_s(self):
        self.rewrite = self.sent_final
        page = self.open()
        self._sched(page)
        page.click("#gs-pop .g-tg")
        self.assertStayed(self.toast_ms(page, "^Sent"), 8000)

    def test_not_sent_and_not_confirmed_toasts_stay_10_s(self):
        def timeout(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            if rec.get("control") != "gemstone_tonight":
                return j
            return dict(j, state="timed_out", final=True, text={"words": "Not confirmed", "detail": "Check the lights"})
        page = self.open()
        self._sched(page)
        self.rewrite = timeout
        page.select_option("#gs-pop select.g-sel", self._other_off_time(page))
        self.assertStayed(self.toast_ms(page, "^Not confirmed"), 10000)
        page.context.close()
        self.rewrite = None
        self.hub.paused = True
        page = self.open()
        self._sched(page)
        page.click("#gs-pop .g-tg")
        self.assertStayed(self.toast_ms(page, "^Not sent"), 10000)

    def test_an_autopilot_save_failure_toast_stays_10_s(self):
        page = self._ap_fail(lambda j: dict(j, state="refused", reason="busy", final=True))
        self.assertStayed(self.toast_ms(page, "^Not saved"), 10000)

    def test_a_toast_with_a_button_to_act_on_stays_8_s(self):
        """"The house is back to …" with "Show it again": something to act on, so 8 s, not a 4 s success."""
        page = self.open()
        page.evaluate("() => { location.hash = '#create'; }")
        page.wait_for_selector("#c-show", state="visible")
        page.click("#c-show")
        page.wait_for_function("() => document.getElementById('c-hero').classList.contains('c-try')")
        page.wait_for_timeout(1500)
        page.mouse.move(5, 300)  # not resting where the toast shows (a pointer on it holds it)
        page.evaluate("() => { location.hash = '#tonight'; }")
        self.assertStayed(self.toast_ms(page, "back to"), 8000)

    def test_a_tap_closes_a_toast(self):
        self.rewrite = self.sent_final
        page = self.open()
        self._sched(page)
        page.click("#gs-pop .g-tg")
        self.wait(page, "() => /^Sent/.test(document.getElementById('gs-toast-text').textContent)"
                        " && !document.getElementById('gs-toast').hidden")
        page.keyboard.press("Escape")  # the popover closed, so nothing covers the toast
        page.click("#gs-toast-text")
        self.assertLess(self.toast_ms(page, "^Sent", timeout=2), 3000)

    def test_a_pointer_on_a_toast_holds_it_until_it_leaves(self):
        self.rewrite = self.sent_final
        page = self.open()
        self._sched(page)
        page.click("#gs-pop .g-tg")
        self.wait(page, "() => /^Sent/.test(document.getElementById('gs-toast-text').textContent)"
                        " && !document.getElementById('gs-toast').hidden")
        page.keyboard.press("Escape")  # the popover closed, so nothing covers the toast
        page.hover("#gs-toast-text")
        page.wait_for_timeout(10000)  # past its 8 s
        self.assertRegex(page.evaluate(TOAST) or "", "^Sent")
        page.mouse.move(2, 2)
        page.wait_for_timeout(300)
        self.assertRegex(page.evaluate(TOAST) or "", "^Sent")  # the time it had left, not gone at once
        self.assertGreater(self.toast_ms(page, "^Sent", timeout=12), 10000)
