"""The Tonight page's own handlers in a real browser (SDK 0.67 results; UX B1/B2, reviewer r1 #3/#4).

The real page, state and command views run in this test's Django (the ``FakeAppliances`` hub and the fake
Gemstone cloud of :class:`ConnectorCase`). Playwright routes every request to ``http://gs.test`` through the
Django test client, so the page talks to the same in-process views the connector tests use; ``bdh.ticket``
is the fake hub's (the shell isn't here). Run with ``GEMSTONE_BROWSER_TESTS=1`` and Playwright's Chromium
installed (the browser test image); skipped otherwise.
"""

import asyncio
import json
import mimetypes
import os
import time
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
        self.close_on_poll = False  # each status poll runs the hub past the confirm window (sweep)
        self.answers = []  # (method, path tail, status, body) of each command call, for failure messages
        # ``hold(body)`` True keeps that command POST unanswered (a slow hub) in ``held`` until ``release()``.
        self.hold = None
        self.held = []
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

    def open(self, w=1920, h=1080):
        ctx = self.browser.new_context(viewport={"width": w, "height": h})
        self.addCleanup(ctx.close)
        page = ctx.new_page()
        page.on("pageerror", lambda e: self.errors.append(str(e)))
        page.route("**/*", self._handle)
        page.expose_function("pyTicket", self._ticket)
        page.goto(BASE + reverse("gemstone_index"), wait_until="domcontentloaded")
        page.wait_for_function("document.querySelectorAll('#t-grid > *').length > 0", timeout=20000)
        page.evaluate("() => { window.bdh = window.bdh || {}; window.bdh.ticket = (r) => window.pyTicket(r); }")
        page.wait_for_timeout(300)
        return page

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

        # Someone turns the lights off at the controller: the next reading (taken after the confirmation)
        # says so.
        self.fake.states["house"]["onState"] = False
        self.fake.states["tub"]["onState"] = False
        cloud.forget()
        page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")
        page.wait_for_function("document.getElementById('t-name').textContent === 'Lights off'", timeout=30000)

    def test_an_older_hubs_final_sent_is_neutral_and_never_moves_the_hero(self):
        self.rewrite = self.sent_final
        page = self.open()
        before = page.inner_text("#t-name")
        self.play_first(page)
        r = self.final_pill(page)
        self.assertEqual(r, {"tone": "t-res sent", "pill": "Sent", "line": "Check the lights to be sure."})
        self.assertEqual(page.inner_text("#t-name"), before)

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
        text, cls = self._undo_with_tub({"state": "refused", "reason": "busy", "final": True})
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
        text, cls = self._undo_with_tub({"state": "refused", "reason": "busy", "final": True}, edit=True)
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

    def test_a_schedule_change_claims_nothing_until_the_hub_answers(self):
        self.rewrite = self._confirm_tonight
        page = self.open()
        self._sched(page)
        to = self._other_off_time(page)
        self.hold = lambda body: body.get("control") == "gemstone_tonight"
        page.select_option("#gs-pop select.g-sel", to)
        self.pump_until(page, lambda: len(self.held) == 1)
        page.wait_for_timeout(500)
        self.assertIsNone(page.evaluate(TOAST))  # nothing said before the answer
        self.assertEqual(page.get_attribute("#t-sched", "aria-busy"), "true")  # the chip spins
        self.assertTrue(page.evaluate("() => document.querySelector('#gs-pop select.g-sel').disabled"))
        self.release()
        self.wait(page, "() => /Lights go off at/.test(document.getElementById('gs-toast-text').textContent)")
        self.assertEqual(page.get_attribute("#t-sched", "aria-busy"), "false")
        self.assertFalse(page.evaluate("() => document.querySelector('#gs-pop select.g-sel').disabled"))

    def test_a_schedule_change_gemstone_does_not_acknowledge_says_sent_not_the_new_time(self):
        """Gemstone answers a schedule write with nothing to check, so the hub ends it Sent: the page says
        Sent (and keeps the chosen time), never "Lights go off at ..."."""
        self.close_on_poll = True
        page = self.open()
        self._sched(page)
        to = self._other_off_time(page)
        page.select_option("#gs-pop select.g-sel", to)
        self.wait(page, "() => !document.getElementById('gs-toast').hidden")
        page.wait_for_timeout(500)
        self.assertEqual(page.evaluate(TOAST), "Sent. Check the lights to be sure.")
        self.assertEqual(page.get_attribute("#t-sched", "aria-busy"), "false")

    def test_lights_stay_off_tonight_turns_the_hero_off_only_on_the_answer(self):
        page = self.open()
        self.assertNotEqual(page.inner_text("#t-name"), "Lights off")
        self._sched(page)
        self.hold = lambda body: body.get("control") == "gemstone_dark_tonight"
        page.click("#gs-pop .g-tg")
        self.pump_until(page, lambda: len(self.held) == 1)
        page.wait_for_timeout(500)
        self.assertIsNone(page.evaluate(TOAST))
        self.assertNotEqual(page.inner_text("#t-name"), "Lights off")  # not before the answer
        self.release()
        self.wait(page, "() => /Lights stay off tonight/.test(document.getElementById('gs-toast-text').textContent)")
        self.assertEqual(page.inner_text("#t-name"), "Lights off")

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

    def test_an_unconfirmed_schedule_change_is_amber(self):
        def timeout(j):
            rec = self.hub.commands.get(j["command_id"]) or {}
            if rec.get("control") != "gemstone_tonight":
                return j
            return dict(j, state="timed_out", final=True, text={"words": "Not confirmed", "detail": "Check the lights"})
        page = self.open()
        self._sched(page)
        self.rewrite = timeout
        page.select_option("#gs-pop select.g-sel", self._other_off_time(page))
        self.wait(page, "() => !document.getElementById('gs-toast').hidden")
        page.wait_for_timeout(500)
        self.assertEqual(page.evaluate(TOAST),
                         "Not confirmedThe lights may not have changed. Check them, then try again.")
        self.assertEqual(page.evaluate("() => document.getElementById('gs-toast').className"), "g-toast warn")

    def test_an_older_hubs_final_sent_for_lights_off_tonight_says_sent_and_moves_nothing(self):
        self.rewrite = self.sent_final
        page = self.open()
        before = page.inner_text("#t-name")
        self._sched(page)
        page.click("#gs-pop .g-tg")
        self.wait(page, "() => !document.getElementById('gs-toast').hidden")
        page.wait_for_timeout(800)
        self.assertEqual(page.evaluate(TOAST), "Sent. Check the lights to be sure.")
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
