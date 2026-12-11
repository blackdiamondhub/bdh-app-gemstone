"""The Gemstone connector against the SDK's fake hub, through the runtime's real signed execute endpoint.

The Gemstone cloud is ``tests.FakeGemstone`` behind the real ``cloud`` bridge.
Every ``cloud.write`` during a command is also reported to a ``VendorDouble``
right before it is sent: a write without a passed ``ap.preflight`` fails the
test (``ExecuteHarness`` is strict).
"""

import ast
import asyncio
import contextlib
import datetime as dt
import itertools
import json
import pathlib
import random
import threading
from unittest import skipUnless
from unittest.mock import patch

from bdh_sdk import appliances as ap
from bdh_sdk.rpc import BrokerError
from bdh_sdk.storage import app_state
from bdh_sdk.testing import ExecuteHarness, FakeAppliances, VendorDouble
from django.test import TestCase
from pygemstone.models import DeviceState

from gemstone.connector import (
    apply,
    cloud,
    contract,
    core,
    reads,
    send,
    snapshot,
    worker,
    write,
)
from gemstone.plugin import spec

from .tests import Fresh

PACKAGE = pathlib.Path(__file__).resolve().parents[1]
_AUTOMATE = worker._automate  # ConnectorCase stubs it; some tests run the real one
OTHER = "someone-else@example.com"


class _Owned:
    """A logged-in client of its own: the fake cloud, with every write tagged by which login sent it."""

    WRITES = ("set_on_state", "play_pattern", "create_timer", "update_timer", "set_timer_enabled",
              "delete_timer", "update_events_settings", "save_pattern", "save_folder", "delete_pattern")

    def __init__(self, fake, n, email, log):
        self._fake, self.n, self.email, self._log = fake, n, email, log

    def __getattr__(self, name):
        attr = getattr(self._fake, name)
        if name not in self.WRITES:
            return attr

        async def write(*args, **kwargs):
            self._log.append((self.n, self.email, name, args[:1]))
            return await attr(*args, **kwargs)
        return write


class _StubResponse:
    status = 200

    def __init__(self, body):
        self.body = body

    async def text(self):
        return self.body

    async def json(self, content_type=None):
        return json.loads(self.body)


class _StubSession:
    """An aiohttp-shaped session answering ``body`` to every request; records (method, url, kwargs)."""

    def __init__(self, body):
        self.body = body
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))

        @contextlib.asynccontextmanager
        async def cm():
            yield _StubResponse(self.body)

        return cm()


class ConnectorCase(Fresh, TestCase):
    """Two controllers (House, Hot Tub) on one account; the hub is ``FakeAppliances``."""

    def setUp(self):
        super().setUp()
        app_state("gemstone").set("rules_version", core.RULES_VERSION)
        self.vendor = VendorDouble()
        real = cloud.write

        def guarded(fn, *, invalidate=(), before=None, **kw):
            def go():
                if before is not None:
                    before()
                else:
                    cloud.current().check_account()
                self.vendor.write("cloud")

            return real(fn, invalidate=invalidate, before=go, **kw)

        patch.object(cloud, "write", guarded).start()
        self.hub = FakeAppliances("gemstone")
        self.harness = ExecuteHarness(spec, self.hub, vendor=self.vendor)
        self.addCleanup(self.harness.close)
        self.account = cloud.account_hash(cloud.credentials())
        patch.object(worker, "_automate", lambda connected, now=None: []).start()  # tests drive automations

    def lid(self, cid):
        return write.local_id(self.account, cid)

    def connect(self, *ids):
        worker.sync_once()
        keys = {cid: self.hub.connect(self.lid(cid), f"gem-{cid}") for cid in ids}
        worker.sync_once()
        return keys

    def send(self, key, control, value, *, principal="admin", correlation_id=None):
        t = self.hub.ticket(key, control, value, principal=principal)
        # SDK 0.67: a page ticket stands only with its session's visitor id (what ap.ticket(request) carries).
        res = self.hub._op_command({"key": key, "control": control, "value": value, "ticket": t,
                                    "vid": getattr(t, "vid", ""), "correlation_id": correlation_id,
                                    "reasons": getattr(ap, "REASONS_LEVEL", 1)})
        self.last_id = res.get("command_id")  # the hub's command id (what the page undoes a try by)
        if not res.get("command_id"):
            return res.get("state"), res.get("reason")
        out = self.hub.status(res["command_id"])
        return out.state, out.reason

    def sent(self):
        return [w for w in self.fake.writes if w[0] != "wait"]


class ProposalTests(ConnectorCase):
    def test_controllers_are_proposed_until_an_admin_connects_them(self):
        self.assertEqual(worker.sync_once(), {})
        for cid in ("house", "tub"):
            p = self.hub.proposals[("gemstone", self.lid(cid))]
            self.assertEqual((p["type"], p.get("extends")), ("lights/1", contract.ID))
        self.assertEqual(self.hub.reports, [])  # nothing reported before Connect
        self.assertEqual(reads.hub("house"), {"status": "proposed", "key": None})
        self.assertEqual(snapshot.connected_ids(), set())

    def test_the_local_id_pins_the_account_and_controller_but_never_the_email(self):
        self.assertNotIn("example", self.lid("house"))
        self.assertEqual(write.parse_local_id(self.lid("house")), (self.account, "house"))
        self.assertIsNone(write.parse_local_id("house"))

    def test_a_connected_controller_is_reported(self):
        keys = self.connect("house")
        self.assertEqual(worker.sync_once(), {"house": keys["house"]})
        self.assertEqual(snapshot.connected_ids(), {"house"})
        self.assertIs(self.hub.appliances[keys["house"]]["values"]["on"], True)
        self.assertFalse(any(r.get("key") == "gem-tub" for r in self.hub.reports))

    def test_a_reconnected_controller_is_reported_again_at_once(self):
        """What the worker last said is per connection: disconnecting forgets it (no stale dedupe)."""
        keys = self.connect("house")
        self.hub.proposals[("gemstone", self.lid("house"))].pop("key", None)  # disconnected
        worker.sync_once()
        before = len([r for r in self.hub.reports if r["op"] == "report"])
        self.hub.proposals[("gemstone", self.lid("house"))]["key"] = keys["house"]
        worker.sync_once()
        self.assertEqual(len([r for r in self.hub.reports if r["op"] == "report"]), before + 1)

    def test_unreadable_settings_refuse_before_any_write(self):
        """The account check asks the hub now (settings.strict), never a cached email."""
        from bdh_sdk import settings as sdk_settings
        keys = self.connect("house")
        self.fake.writes.clear()
        with patch.object(cloud, "app_setting", side_effect=sdk_settings.SettingsUnavailable("down")):
            self.assertEqual(self.send(keys["house"], "power", False), ("refused", "hub_unreachable"))
        self.assertEqual(self.vendor.writes, [])


class ExecuteTests(ConnectorCase):
    def setUp(self):
        super().setUp()
        self.keys = self.connect("house", "tub")
        self.fake.writes.clear()

    def test_every_device_control_takes_one_permit_before_it_writes(self):
        h, t = self.keys["house"], self.keys["tub"]
        for key, control, value in (
            (t, "power", True),
            (h, "brightness_pct", 40),
            (h, "gemstone_play", {"pattern": "p-ours"}),
            (h, "gemstone_play", {"color": "#00ff00", "name": "Green"}),
            (h, "gemstone_preview", {"spec": {"colors": ["#ff0000"], "animation": "chase"}}),
            (t, "gemstone_dark_tonight", True),
            (t, "power", False),
        ):
            with self.subTest(control=control, value=value):
                before = len(self.vendor.writes)
                state, reason = self.send(key, control, value)
                self.assertIn(state, ("dispatched", "observed", "confirmed"), reason)
                self.assertGreater(len(self.vendor.writes), before)
        self.assertEqual(self.vendor.violations, [])
        for cid, _ in self.hub.commands.items():
            self.assertLessEqual(self.hub.writes_permitted(cid), 1)

    def test_tonight_autopilot_and_timers_go_to_the_anchor_only(self):
        h, t = self.keys["house"], self.keys["tub"]  # "house" sorts first: it is the anchor
        self.assertEqual(self.send(t, "gemstone_tonight", {"on_offset": -20, "off_time": "22:00"}),
                         ("refused", "invalid_value"))
        self.assertEqual(self.vendor.writes, [])
        state, _ = self.send(h, "gemstone_tonight", {"on_offset": -20, "off_time": "22:00"})
        self.assertIn(state, ("dispatched", "observed", "confirmed"))
        self.assertEqual(self.fake.events_raw["schedule"]["offTime"], "22:00")
        self.assertEqual(len(self.vendor.writes), 1)

    def test_undo_is_by_the_hub_command_id_of_the_try(self):
        """The page undoes a try by the command id the hub answered for it, never by a correlation id (the
        real hub rewrites a page's correlation id: ``test_hub_seam`` runs this through it)."""
        h = self.keys["house"]
        state, reason = self.send(h, "gemstone_preview", {"spec": {"colors": ["#ff0000"], "animation": "chase", "name": "Mine"},
                                                                  "start": True},
                                  correlation_id="try-1")
        self.assertIn(state, ("dispatched", "observed", "confirmed"), reason)
        tried = self.last_id
        self.assertTrue(tried)
        self.assertEqual(self.fake.states["house"]["pattern"]["name"], "Mine")
        self.assertEqual(self.send(h, "gemstone_undo", {"of": "try-1"}), ("refused", "invalid_value"))
        self.assertEqual(self.fake.states["house"]["pattern"]["name"], "Mine")  # a refused undo changes nothing
        state, _ = self.send(h, "gemstone_undo", {"of": tried})
        self.assertIn(state, ("dispatched", "observed", "confirmed"))
        self.assertEqual(self.fake.states["house"]["pattern"]["name"], "Warm white")
        self.assertEqual(self.send(h, "gemstone_undo", {"of": tried}), ("refused", "invalid_value"))  # once

    def test_a_changed_account_is_refused_without_a_write(self):
        self.broker.settings[("gemstone", "gemstone_email")] = "someone-else@example.com"
        self.assertEqual(self.send(self.keys["house"], "power", False), ("refused", "connector_changed"))
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.vendor.writes, [])

    def test_a_controller_gone_from_the_account_is_refused(self):
        self.fake.devices_ = [d for d in self.fake.devices_ if d.id != "tub"]
        cloud.forget()
        self.assertEqual(self.send(self.keys["tub"], "power", True), ("refused", "connector_changed"))
        self.assertEqual(self.vendor.writes, [])

    def test_bad_values_are_refused_before_the_permit(self):
        h = self.keys["house"]
        for control, value in (("gemstone_play", {"pattern": "nope"}), ("gemstone_play", {}),
                               ("gemstone_timer_edit", {"op": "explode"})):
            with self.subTest(control=control, value=value):
                state, reason = self.send(h, control, value)
                self.assertEqual(state, "refused")
        self.assertEqual(self.vendor.writes, [])

    def test_guests_are_clamped_and_kept_off_admin_controls(self):
        h = self.keys["house"]
        self.hub.share(h)
        state, _ = self.send(h, "power", True, principal="guest")
        self.assertIn(state, ("dispatched", "observed", "confirmed"))
        self.assertTrue(core.until()["guest"])  # a guest's lights go off by the guest deadline
        for control, value in (("gemstone_autopilot", {"enabled": False}),
                               ("gemstone_timer_edit", {"op": "delete", "id": "t-house"})):
            self.assertEqual(self.send(h, control, value, principal="guest")[0], "refused", control)
        self.assertEqual(self.send(h, "gemstone_keep_on", {"until": ""}, principal="guest"),
                         ("refused", "invalid_value"))
        self.assertIsNotNone(core.until())

    def test_brightness_on_lights_that_are_off_still_takes_the_permit(self):
        state, _ = self.send(self.keys["tub"], "brightness_pct", 50)  # the tub is off
        self.assertIn(state, ("dispatched", "observed", "confirmed"))
        self.assertEqual(self.sent(), [])
        cid = next(iter(self.hub.commands))
        self.assertEqual(self.hub.writes_permitted(cid), 1)


SDK067 = hasattr(ap, "Confirmed")


@skipUnless(SDK067, "SDK 0.67: Confirmed, sampled_at and the visitor id")
class Sdk067Tests(ConnectorCase):
    """Gemstone 0.3.0b3 on SDK 0.67 (plan-delta-h2 §13.7, §13.9; M8 vid gate)."""

    def setUp(self):
        super().setUp()
        self.keys = self.connect("house", "tub")
        self.fake.writes.clear()

    def reports(self, key):
        return [r for r in self.hub.reports if r["op"] == "report" and r.get("key") == key]

    def test_the_contract_controls_without_a_sensor_are_the_ones_confirmed(self):
        self.assertEqual(write.CONFIRMS, {"gemstone_play", "gemstone_preview", "gemstone_undo", "gemstone_keep_on",
                                          "gemstone_dark_tonight", "gemstone_tonight", "gemstone_autopilot",
                                          "gemstone_timer_edit"})
        self.assertNotIn("power", write.CONFIRMS)
        self.assertNotIn("brightness_pct", write.CONFIRMS)

    def test_a_class_c_action_gemstone_acknowledged_is_confirmed(self):
        h = self.keys["house"]
        for key, control, value in (
            (h, "gemstone_play", {"pattern": "p-ours"}),
            (h, "gemstone_play", {"color": "#00ff00", "name": "Green"}),
            (h, "gemstone_preview", {"spec": {"colors": ["#ff0000"], "animation": "chase"}}),
        ):
            with self.subTest(control=control):
                self.assertEqual(self.send(key, control, value), ("confirmed", None))

    def test_a_schedule_edit_read_back_on_every_light_is_confirmed(self):
        self.fake.seed_wife()
        sched = core.schedules()[0]
        self.assertEqual(self.send(self.keys["house"], "gemstone_timer_edit", {"op": "disable", "id": sched["id"]}),
                         ("confirmed", None))
        self.assertEqual(len(self.fake.ops("set_timer_enabled")), 2)

    # -- reviewer r1 #1: Confirmed needs Gemstone's positive acknowledgment for every write ---------------

    def test_a_play_reply_without_a_transaction_id_is_only_sent(self):
        """pygemstone 0.3.0 answers "" for a 200 without ``data.txId``: sent, not acknowledged."""
        self.fake.tx_reply = lambda op, cid: ""
        for value in ({"pattern": "p-ours"}, {"color": "#00ff00", "name": "Green"}):
            with self.subTest(value=value):
                state, _ = self.send(self.keys["house"], "gemstone_play", value)
                self.assertEqual(state, "dispatched")
                self.assertTrue(self.sent())

    def test_a_blank_or_non_string_reply_is_not_an_acknowledgment(self):
        for reply in ("", "   ", None, 0, {"txId": "x"}, "None", "null", " none "):
            self.assertFalse(send.has_tx(reply), reply)
        self.assertTrue(send.has_tx("tx-1"))
        for reply in (None, 1, "True", {}):
            self.assertFalse(send.landed(reply), reply)
        self.assertTrue(send.landed(True))

    # -- reviewer r2 #1: the transaction id is checked raw, at pygemstone's HTTP boundary -------------

    def _real_client(self, body):
        """Our pygemstone client over a stubbed HTTP session answering ``body`` (a JSON text) to every PUT."""
        session = _StubSession(body)
        client = cloud._client_class()("me@example.com", "pw", session=session)

        async def headers():
            return {}

        client._auth.bearer_headers = headers
        return client, session

    def _through_real_client(self, body):
        """The fake's play and on/off answer what our real client returns for Gemstone's HTTP ``body``."""
        client, session = self._real_client(body)
        fake_play, fake_on = self.fake.play_pattern, self.fake.set_on_state

        async def play_pattern(cid, pattern):
            await fake_play(cid, pattern)
            return await client.play_pattern(cid, pattern)

        async def set_on_state(cid, on):
            await fake_on(cid, on)
            return await client.set_on_state(cid, on)

        self.fake.play_pattern, self.fake.set_on_state = play_pattern, set_on_state
        return session

    NO_TX = tuple({"null": '{"data": {"txId": null}}', "missing": '{"data": {}}', "empty": '{"data": {"txId": ""}}',
             "text None": '{"data": {"txId": "None"}}', "data null": '{"data": null}', "no body": "",
             "blank": '{"data": {"txId": "  "}}', "number": '{"data": {"txId": 0}}'}.items())

    def test_a_null_missing_empty_or_none_transaction_id_is_never_confirmed(self):
        """pygemstone 0.3.0 turns ``txId: null`` into the text "None": the id is checked before that, so
        a play or an on/off (Lights off tonight) whose reply carries no real id is only sent."""
        h = self.keys["house"]
        for name, body in self.NO_TX:
            for control, value in (("gemstone_play", {"pattern": "p-ours"}), ("gemstone_dark_tonight", True)):
                with self.subTest(reply=name, control=control):
                    self.fake.play_pattern, self.fake.set_on_state = (type(self.fake).play_pattern.__get__(self.fake),
                                                                      type(self.fake).set_on_state.__get__(self.fake))
                    session = self._through_real_client(body)
                    self.assertEqual(self.send(h, control, value), ("dispatched", None))
                    self.assertEqual([c[0] for c in session.calls], ["PUT"])
                    self.assertIn("/deviceControl/", session.calls[0][1])

    def test_a_real_transaction_id_through_the_client_is_confirmed(self):
        """Positive control for the test above: the same path with an id is Confirmed."""
        session = self._through_real_client('{"data": {"txId": "8f2c-1"}}')
        self.assertEqual(self.send(self.keys["house"], "gemstone_play", {"pattern": "p-ours"}), ("confirmed", None))
        self.assertTrue(session.calls[0][1].endswith("/deviceControl/play/pattern"))

    def test_our_client_answers_the_raw_checked_id_where_pygemstone_answers_none(self):
        from pygemstone import GemstoneClient
        from pygemstone.models import Pattern

        pattern = Pattern.from_api(self.fake.states["house"]["pattern"])
        for name, body in self.NO_TX:
            with self.subTest(reply=name):
                ours, _ = self._real_client(body)
                self.assertEqual(asyncio.run(ours.play_pattern("house", pattern)), "")
                self.assertEqual(asyncio.run(ours.set_on_state("house", False)), "")
        ours, _ = self._real_client('{"data": {"txId": " 8f2c-1 "}}')
        self.assertEqual(asyncio.run(ours.set_on_state("house", False)), "8f2c-1")
        # Why the wrapper exists: the library's own answer for a null id looks like an id.
        plain, _ = self._real_client('{"data": {"txId": null}}')
        plain.__class__ = GemstoneClient
        self.assertEqual(asyncio.run(plain.set_on_state("house", False)), "None")

    def test_the_connector_logs_in_with_the_checked_client(self):
        from pygemstone import GemstoneClient

        async def login(self):
            return None

        async def go():
            with patch.object(GemstoneClient, "login", login):
                c = await cloud._default_factory("me@example.com", "pw")
            try:
                return type(c)
            finally:
                await cloud._close_client(c)

        cls = asyncio.run(go())
        self.assertTrue(issubclass(cls, GemstoneClient))
        self.assertEqual(cls.set_on_state.__qualname__.split(".")[-2], "AckClient")
        self.assertEqual(cls.play_pattern.__qualname__.split(".")[-2], "AckClient")

    def test_local_only_effects_are_never_confirmed(self):
        """Keep On, and ending Lights off tonight, change only the connector's own state (send.take): Gemstone
        was never asked, so it can't have confirmed them."""
        h = self.keys["house"]
        for control, value in (("gemstone_keep_on", {"until": "23:00"}), ("gemstone_keep_on", {"until": ""}),
                               ("gemstone_dark_tonight", False)):
            with self.subTest(control=control, value=value):
                self.assertEqual(self.send(h, control, value), ("dispatched", None))
        self.assertEqual(self.sent(), [])

    def test_lights_off_tonight_is_confirmed_only_with_the_off_acknowledged(self):
        """Lights off tonight also turns the lights off (one deviceControl write): Confirmed only when
        Gemstone answered that write with a transaction id."""
        h = self.keys["house"]
        self.fake.tx_reply = lambda op, cid: ""
        self.assertEqual(self.send(h, "gemstone_dark_tonight", True), ("dispatched", None))
        self.assertEqual([w[0] for w in self.sent()], ["on"])
        self.fake.tx_reply = lambda op, cid: f"tx-{op}-{cid}"
        self.assertEqual(self.send(h, "gemstone_dark_tonight", True), ("confirmed", None))

    def test_autopilot_settings_have_no_acknowledgment_so_are_only_sent(self):
        """``PUT /events/settings`` answers nothing pygemstone returns: sent, never confirmed."""
        h = self.keys["house"]
        self.assertEqual(self.send(h, "gemstone_tonight", {"on_offset": -20, "off_time": "22:00"}),
                         ("dispatched", None))
        self.assertEqual(self.send(h, "gemstone_autopilot", {"brightness": 50}), ("dispatched", None))
        self.assertEqual(len(self.fake.ops("events_settings")), 2)

    def test_a_guest_play_needs_the_vendor_acknowledgment_not_just_its_own_rule(self):
        """A guest's play arms its off-time (local) and plays (vendor): the local half is no confirmation."""
        h = self.keys["house"]
        self.hub.share(h)
        self.fake.tx_reply = lambda op, cid: ""
        self.assertEqual(self.send(h, "gemstone_play", {"pattern": "p-ours"}, principal="guest")[0], "dispatched")
        self.fake.tx_reply = lambda op, cid: "tx-ok"
        self.assertEqual(self.send(h, "gemstone_play", {"pattern": "p-ours"}, principal="guest")[0], "confirmed")

    def test_several_writes_confirm_only_when_every_one_is_acknowledged(self):
        replies = iter(["tx-1", "", "tx-3"])
        with cloud.operation():
            with send.permitted(lambda: None, writes=None) as some:
                send.write(lambda c: c.set_on_state("house", True), cid="house", ack=lambda r: bool(next(replies)))
                send.write(lambda c: c.set_on_state("tub", True), cid="tub", ack=lambda r: bool(next(replies)))
            self.assertEqual((some.sent, some.acked, some.confirmed), (2, 1, False))
            with send.permitted(lambda: None, writes=None) as every:
                send.write(lambda c: c.set_on_state("house", False), cid="house", ack=send.has_tx)
                send.write(lambda c: c.set_on_state("tub", False), cid="tub", ack=send.has_tx)
            self.assertEqual((every.sent, every.acked, every.confirmed), (2, 2, True))
            with send.permitted(lambda: None, writes=None) as unchecked:
                send.write(lambda c: c.set_on_state("house", True), cid="house")  # no ack checker
            self.assertFalse(unchecked.confirmed)
            with send.permitted(lambda: None) as local:
                send.take()
            self.assertEqual((local.passed, local.confirmed), (True, False))

    def test_a_schedule_edit_that_stops_partway_is_never_confirmed(self):
        self.fake.seed_wife()
        sched = core.schedules()[0]
        real = self.fake.set_timer_enabled
        calls = []

        async def second_fails(cid, tid, enabled):
            calls.append(cid)
            if len(calls) == 2:
                raise ConnectionResetError("reply lost")
            return await real(cid, tid, enabled)

        self.fake.set_timer_enabled = second_fails
        state, _ = self.send(self.keys["house"], "gemstone_timer_edit", {"op": "disable", "id": sched["id"]})
        self.assertNotEqual(state, "confirmed")
        self.assertEqual(len(calls), 2)

    def test_power_waits_for_the_lights_it_is_never_confirmed_by_the_app(self):
        answers = []
        real = self.hub.ack
        with patch.object(self.hub, "ack", lambda aid, answer: (answers.append(answer), real(aid, answer))[1]):
            states = [self.send(self.keys["tub"], "power", on)[0] for on in (False, True)]
            self.assertTrue(self.sent(), "power wrote to the lights")
            self.send(self.keys["house"], "gemstone_play", {"pattern": "p-ours"})
        self.assertNotIn("confirmed", states)
        self.assertEqual([(a or {}).get("result") for a in answers], ["accepted", "accepted", "confirmed"])

    def test_a_class_c_action_that_wrote_nothing_is_only_sent(self):
        """Confirmed is Gemstone's word on a write it took; with no write there is nothing it took."""
        with patch.object(write, "_run", lambda cid, cmd, admin: None):
            state, _ = self.send(self.keys["house"], "gemstone_play", {"pattern": "p-ours"})
        self.assertEqual(self.sent(), [])
        self.assertEqual(state, "dispatched")

    def test_a_write_that_sent_nothing_is_not_confirmed(self):
        """Brightness on lights that are off takes the permit and writes nothing: not a vendor success."""
        state, _ = self.send(self.keys["tub"], "brightness_pct", 50)
        self.assertNotEqual(state, "confirmed")
        self.assertEqual(self.sent(), [])

    def test_a_refused_action_is_not_confirmed(self):
        self.assertEqual(self.send(self.keys["house"], "gemstone_play", {"pattern": "nope"})[0], "refused")

    def test_every_report_carries_when_gemstone_was_asked(self):
        h = self.keys["house"]
        cloud.forget()
        worker.sync_once()
        r = self.reports(h)[-1]
        self.assertIs(r["report_sample_time"], True)
        self.assertEqual(r["sampled_at"], core.state("house")["read_at"])
        self.assertLessEqual(r["sampled_at"], r["observed_at"])

    @skipUnless(hasattr(FakeAppliances, "_readings"), "the SDK fake settles from plain readings from 0.67.0b2")
    def test_a_power_change_settles_observed_from_the_next_reading(self):
        """§13.7: power has a sensor (``on``), so its result is the lights read back. The next poll's plain
        report, sampled after the permit, settles it observed (SDK 0.67.0b2 fake, as the hub)."""
        h = self.keys["house"]
        self.assertEqual(self.send(h, "power", False), ("dispatched", None))
        cid = list(self.hub.commands)[-1]
        cloud.forget()
        worker.sync_once()
        got = self.hub.status(cid)
        self.assertEqual((got.state, got.value_observed), ("observed", False))

    @skipUnless(hasattr(FakeAppliances, "_readings"), "the SDK fake settles from plain readings from 0.67.0b2")
    def test_power_settles_observed_while_the_cloud_lags_behind_the_write(self):
        """Live MI 12-11: on and off both timed out though the light changed. Gemstone's cloud shows a
        change seconds late, so the poll the write pokes read the old state and the next poll (TICK)
        came after the hub stopped looking. The connector follows a sent power or brightness change:
        uncached reads, reported, until one shows it (here, the third read after the write)."""
        for control, value, cid, sensor in (("power", False, "house", "on"), ("power", True, "tub", "on"),
                                            ("brightness_pct", 40, "house", "brightness_pct")):
            with self.subTest(control=control, value=value):
                key = self.keys[cid]
                if control == "brightness_pct":
                    self.fake.states["house"].update(onState=True)
                stale = json.loads(json.dumps(self.fake.states[cid]))
                cloud.forget()
                self.assertEqual(self.send(key, control, value), ("dispatched", None))
                command = list(self.hub.commands)[-1]
                self.assertEqual(worker.following()[(cid, control)].want, {sensor: value})
                real, lag = self.fake.device_state, {"n": 2}

                async def lagging(c, real=real, lag=lag, stale=stale, cid=cid):
                    if c == cid and lag["n"] > 0:
                        lag["n"] -= 1
                        return DeviceState.from_api(json.loads(json.dumps(stale)))
                    return await real(c)

                with patch.object(self.fake, "device_state", lagging):
                    cloud.forget()
                    worker.sync_once()  # the poll the write poked: still the old state
                    self.assertEqual(self.hub.status(command).state, "dispatched")
                    worker.follow_once()  # still old
                    self.assertEqual(self.hub.status(command).state, "dispatched")
                    worker.follow_once()  # caught up
                got = self.hub.status(command)
                self.assertEqual((got.state, got.value_observed), ("observed", value))
                self.assertNotIn((cid, control), worker.following())  # seen: no more follow-up reads

    def test_a_change_is_followed_only_until_the_hub_stops_looking(self):
        h = self.keys["house"]
        self.send(h, "power", False)
        until = worker.following()[("house", "power")].until
        self.fake.states["house"]["onState"] = True  # never shows it
        worker.follow_once(now=until - 1)
        self.assertIn(("house", "power"), worker.following())
        worker.follow_once(now=until + 1)
        self.assertNotIn(("house", "power"), worker.following())

    def test_a_change_that_sent_nothing_or_is_confirmed_is_not_followed(self):
        self.send(self.keys["tub"], "brightness_pct", 50)  # off: nothing written
        self.send(self.keys["house"], "gemstone_play", {"pattern": "p-ours"})  # Gemstone's ack is its result
        self.assertEqual(worker.following(), {})

    @skipUnless(hasattr(FakeAppliances, "_readings"), "the SDK fake settles from plain readings from 0.67.0b2")
    def test_a_reading_still_showing_the_old_power_settles_nothing(self):
        """Negative control: the lights read back still on (the controller didn't apply it) leave it open."""
        h = self.keys["house"]
        self.assertEqual(self.send(h, "power", False), ("dispatched", None))
        cid = list(self.hub.commands)[-1]
        self.fake.states["house"]["onState"] = True
        cloud.forget()
        worker.sync_once()
        self.assertEqual(self.hub.status(cid).state, "dispatched")

    def test_a_cached_state_reports_its_read_time_not_when_it_was_packaged(self):
        h = self.keys["house"]
        cloud.forget()
        with patch.object(core.time, "time", return_value=1_000_000.0):
            core.state("house")  # Gemstone asked "then"
        worker.report(h, "house")  # the cached copy, later
        worker.sync_once()
        for r in self.reports(h)[-2:]:
            self.assertEqual(r["sampled_at"], 1_000_000.0)
            self.assertGreater(r["observed_at"], 1_000_000.0)

    def test_a_scheduled_report_carries_its_sample_time_too(self):
        h = self.keys["house"]
        cloud.forget()
        worker.report(h, "house", cause="connector_schedule")
        r = self.reports(h)[-1]
        self.assertEqual(r["cause"], "connector_schedule")
        self.assertEqual(r["sampled_at"], core.state("house")["read_at"])

    def test_a_command_without_the_tickets_visitor_id_is_refused(self):
        """M8 vid gate: the fake hub (like the real one) refuses a page ticket without its session's vid."""
        h = self.keys["house"]
        t = self.hub.ticket(h, "gemstone_play", {"pattern": "p-ours"})
        res = self.hub._op_command({"key": h, "control": "gemstone_play", "value": {"pattern": "p-ours"},
                                    "ticket": str(t), "reasons": ap.REASONS_LEVEL})
        self.assertEqual((res.get("state"), res.get("reason")), ("refused", "bad_ticket"))
        self.assertEqual(self.vendor.writes, [])

    def test_paused_control_is_refused_paused_and_sends_nothing(self):
        self.hub.paused = True
        self.assertEqual(self.send(self.keys["house"], "gemstone_play", {"pattern": "p-ours"}), ("refused", "paused"))
        self.assertEqual(self.vendor.writes, [])

    # -- the page's backend (views.command): the ticket with its visitor id, and the words ----------------

    def post_command(self, control, value, ticket):
        from django.urls import reverse
        return self.client.post(reverse("gemstone_command"),
                                {"cid": "house", "control": control, "value": value, "bdh_ticket": str(ticket),
                                 "request_id": "r1"}, content_type="application/json")

    def test_the_view_sends_the_tickets_visitor_id(self):
        value = {"pattern": "p-ours"}
        t = self.hub.ticket(self.keys["house"], "gemstone_play", value, request_id="r1")
        r = self.post_command("gemstone_play", value, t)
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual((r.json()["state"], r.json()["text"]["words"]), ("confirmed", "Done"))
        self.assertEqual(r.json()["text"]["detail"], "Confirmed by Gemstone Lights")

    def test_the_view_refuses_a_ticket_from_another_visitor(self):
        value = {"pattern": "p-ours"}
        t = self.hub.ticket(self.keys["house"], "gemstone_play", value, request_id="r1", session="other")
        with patch.object(ap, "_request_vid", lambda request, v: self.hub.vid("s1")):
            r = self.post_command("gemstone_play", value, t)
        self.assertEqual((r.json()["state"], r.json()["reason"]), ("refused", "bad_ticket"))
        self.assertEqual(self.vendor.writes, [])

    def test_paused_words_guest_and_admin(self):
        from gemstone import views
        res = ap.CommandResult("c1", "refused", "paused")
        guest = views.result(res)["text"]
        admin = views.result(res, admin=True)["text"]
        self.assertEqual((guest["words"], guest["detail"]), ("Not sent", "Control is paused for now. Try again later."))
        self.assertEqual((admin["words"], admin["detail"]), ("Not sent", "Control is paused for maintenance."))
        for word in ("hub", "maintenance", "rollback"):
            self.assertNotIn(word, json.dumps(guest).lower())

    def test_a_final_dispatched_reads_sent_with_no_waiting_line(self):
        from gemstone import views
        final = views.result(ap.CommandResult("c1", "dispatched", None, ended=True))
        pending = views.result(ap.CommandResult("c1", "dispatched", None))
        self.assertEqual((final["final"], final["text"]["words"], final["text"]["detail"]), (True, "Sent", ""))
        self.assertEqual(pending["text"]["detail"], "Waiting for the lights")
        self.assertNotEqual(final["text"], pending["text"])


class ReconnectTests(ConnectorCase):
    def reports(self, key):
        return [r for r in self.hub.reports if r["op"] == "report" and r.get("key") == key]

    def test_every_pass_reports_every_connected_controller_even_unchanged(self):
        """A remove and reconnect under the same key between two passes can't be seen by the
        connector, so nothing is deduplicated: the next pass reports it whatever its values."""
        keys = self.connect("house")
        n = len(self.reports(keys["house"]))
        for i in range(1, 4):
            worker.sync_once()
            self.assertEqual(len(self.reports(keys["house"])), n + i)

    def test_same_key_reconnect_with_unchanged_values_is_reported_on_the_next_pass(self):
        keys = self.connect("house")
        self.hub.appliances[keys["house"]]["values"] = {}  # the hub forgot it (removed and connected again)
        worker.sync_once()
        self.assertIs(self.hub.appliances[keys["house"]]["values"]["on"], True)


class AccountPinTests(ConnectorCase):
    """A command uses the account it was checked against, from the check to the write."""

    def setUp(self):
        super().setUp()
        self.keys = self.connect("house", "tub")
        self.fake.writes.clear()

    def queue(self, key, control, value):
        self.hub.auto_dispatch = False
        t = self.hub.ticket(key, control, value, principal="admin")
        res = self.hub._op_command({"key": key, "control": control, "value": value, "ticket": t, "vid": getattr(t, "vid", "")})
        self.assertTrue(res.get("command_id"), res)
        return res["command_id"]

    def test_settings_changed_while_a_command_is_queued(self):
        cid = self.queue(self.keys["house"], "power", False)
        self.broker.settings[("gemstone", "gemstone_email")] = "someone-else@example.com"
        self.hub.dispatch(cid)
        out = self.hub.status(cid)
        self.assertEqual((out.state, out.reason), ("refused", "connector_changed"))
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.vendor.writes, [])
        self.assertNotIn("someone-else@example.com", self.logins)

    def test_a_new_password_for_the_same_account_is_not_a_new_account(self):
        cid = self.queue(self.keys["house"], "power", False)
        self.broker.secrets[("gemstone", "gemstone_password")] = "new-pw"
        self.hub.dispatch(cid)
        self.assertIn(self.hub.status(cid).state, ("dispatched", "observed", "confirmed"))
        self.assertEqual(self.logins, ["me@example.com"] * len(self.logins))

    def test_settings_changed_during_the_reads_before_the_write(self):
        cloud.forget()
        real = self.fake.devices

        async def devices(homegroup_id=None):
            self.broker.settings[("gemstone", "gemstone_email")] = "someone-else@example.com"
            return await real(homegroup_id)

        self.fake.devices = devices
        self.assertEqual(self.send(self.keys["house"], "power", False), ("refused", "connector_changed"))
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.vendor.writes, [])
        self.assertNotIn("someone-else@example.com", self.logins)  # never logged in as the new account

    def test_reads_are_cached_per_account(self):
        calls = []

        async def fn(client):
            calls.append(1)
            return len(calls)

        self.assertEqual(cloud.read("probe", 60, fn), 1)
        self.assertEqual(cloud.read("probe", 60, fn), 1)
        other = ("someone-else@example.com", "pw")
        with cloud.operation(other):  # a command checked against another account
            self.assertIsNone(cloud.peek("probe", 60))
            self.assertEqual(cloud.read("probe", 60, fn), 2)
        with patch.object(cloud, "saved_credentials", lambda: other), cloud.operation():  # the next poll
            self.assertEqual(cloud.peek("probe", 60), 2)
        self.assertEqual(cloud.peek("probe", 60), 1)

    def test_rules_armed_for_another_account_are_ignored(self):
        apply.set_dark(True, self.local(19), allowed={"house"})
        apply.set_until(["tub"], "20:00", admin=True, now=self.local(19))
        self.fake.states["tub"]["onState"] = True
        cloud.forget("state:")
        self.assertIsNotNone(core.until())
        self.assertIsNotNone(core.dark())
        self.fake.writes.clear()
        with patch.object(cloud, "saved_credentials", lambda: ("someone-else@example.com", "pw")), \
                cloud.operation():
            self.assertEqual(core.until_rules(), {})
            self.assertIsNone(core.until())
            self.assertIsNone(core.dark())
            self.assertEqual(apply.enforce_until(self.local(20, 1)), [])
        self.assertEqual(self.sent(), [])
        self.assertEqual(core.until_rules()["tub"]["at"], self.local(20).isoformat())  # still armed for its own


class OneWritePerPermitTests(ConnectorCase):
    def setUp(self):
        super().setUp()
        self.keys = self.connect("house", "tub")
        self.fake.writes.clear()

    def test_a_slow_login_past_the_send_by_time_sends_nothing(self):
        cloud.reset()  # the command has to log in again
        hub, deadline = self.hub, self.hub.deadline_s
        real = cloud.client_factory

        async def slow(email, password):
            hub.advance(deadline + 5)
            return await real(email, password)

        patch.object(cloud, "client_factory", slow).start()
        state, reason = self.send(self.keys["tub"], "power", True)
        self.assertEqual(state, "refused", reason)
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.vendor.writes, [])

    def test_a_lost_reply_is_one_vendor_call_and_never_resent(self):
        calls = []

        async def set_on_state(cid, on):
            calls.append((cid, on))
            raise ConnectionResetError("reply lost")

        self.fake.set_on_state = set_on_state
        state, _ = self.send(self.keys["tub"], "power", True)
        self.assertEqual(calls, [("tub", True)])
        self.assertEqual(len(self.vendor.writes), 1)
        self.assertNotIn(state, ("observed", "refused"))  # it may have been sent: not "Nothing was sent"
        self.assertEqual(self.vendor.violations, [])

    def test_a_second_write_under_a_one_write_permit_is_not_sent(self):
        async def on(client):
            await client.set_on_state("tub", True)

        with send.permitted(lambda: None):
            send.write(on)
            with self.assertRaises(send.TooManyWrites):
                send.write(on)
        self.assertEqual(len(self.fake.ops("on")), 1)

    def test_a_later_write_of_a_schedule_edit_past_send_by_is_not_sent(self):
        async def on(client):
            await client.set_on_state("tub", True)

        send_by = ap._clock() + 60
        with cloud.operation(cloud.credentials(), send_by=send_by), send.permitted(lambda: None, writes=None):
            send.write(on)
            send.write(on)  # before send_by: fine
            with patch.object(ap, "_clock", lambda: send_by + 1), self.assertRaises(send.SendByPassed):
                send.write(on)
        self.assertEqual(len(self.fake.ops("on")), 2)

    def test_only_a_schedule_edit_gets_more_than_one_write(self):
        src = pathlib.Path(write.__file__).read_text(encoding="utf-8")
        self.assertIn('writes = None if cmd.control == "gemstone_timer_edit" else 1', src)
        self.assertEqual(src.count("send.permitted("), 1)


class GuestCapTests(ConnectorCase):
    """Every path a guest turns lights on by arms each controller's guest off-time (22:00 here)."""

    def paths(self, spec):
        return {
            "power on": lambda: apply.power(["house", "tub"], True, admin=False, now=self.local(19)),
            "play": lambda: apply.play(["house", "tub"], {"id": "p-ours"}, admin=False, now=self.local(19)),
            "preview start": lambda: apply.live(["house", "tub"], spec, admin=False, start=True, now=self.local(19)),
            "preview": lambda: apply.live(["house", "tub"], spec, admin=False, now=self.local(19)),
        }

    def at(self, cid):
        rule = core.until_rules().get(cid)
        return rule and dt.datetime.fromisoformat(rule["at"])

    def test_each_controller_keeps_an_earlier_time_and_a_later_one_is_capped(self):
        spec = {"colors": ["#ff0000"], "animation": "chase", "name": "Mine"}
        for name, go in self.paths(spec).items():
            for case in ("none", "mixed"):
                with self.subTest(path=name, rules=case):
                    apply.set_until(["house", "tub"], "", admin=True)
                    if case == "mixed":
                        apply.set_until(["house"], "21:00", admin=True, now=self.local(19))
                        apply.set_until(["tub"], "23:30", admin=True, now=self.local(19))
                    go()
                    self.assertEqual(self.at("house"), self.local(21 if case == "mixed" else 22))
                    self.assertEqual(self.at("tub"), self.local(22))
                    stored = app_state("gemstone").get("until")
                    self.assertEqual(stored["account"], self.account)  # persisted, per controller
                    self.assertEqual(sorted(stored["lights"]), ["house", "tub"])

    def test_undo_back_to_on_is_capped_and_back_to_off_is_not(self):
        out = apply.live(["house", "tub"], {"colors": ["#ff0000"], "animation": "chase"}, admin=True,
                         start=True, now=self.local(19))
        apply.set_until(["house", "tub"], "23:30", admin=True, now=self.local(19))
        apply.undo(out["undo"], admin=False, now=self.local(19))
        self.assertTrue(self.fake.states["house"]["onState"])
        self.assertEqual(self.at("house"), self.local(22))  # was on: back on, held to the guest time
        self.assertFalse(self.fake.states["tub"]["onState"])
        self.assertEqual(self.at("tub"), self.local(23, 30))  # was off: nothing turned on

    def test_admins_arm_nothing(self):
        spec = {"colors": ["#ff0000"], "animation": "chase"}
        apply.power(["house", "tub"], True, admin=True, now=self.local(19))
        apply.play(["house"], {"id": "p-ours"}, admin=True, now=self.local(19))
        apply.live(["house"], spec, admin=True, start=True, now=self.local(19))
        self.assertEqual(core.until_rules(), {})

    def test_through_execute_a_guest_play_is_capped(self):
        keys = self.connect("house", "tub")
        self.hub.share(keys["tub"])
        state, reason = self.send(keys["tub"], "gemstone_play", {"pattern": "p-ours"}, principal="guest")
        self.assertIn(state, ("dispatched", "observed", "confirmed"), reason)
        self.assertTrue(core.until_rules()["tub"]["guest"])
        self.assertNotIn("house", core.until_rules())


class PartlyConnectedTests(ConnectorCase):
    def test_editing_a_partly_connected_schedule_down_to_its_connected_light_is_refused(self):
        """Old ∪ new lights must all be connected: dropping the Hot Tub would delete its timer."""
        house = self.connect("house")["house"]
        self.fake.seed_wife()
        sched = core.schedules()[0]
        self.fake.writes.clear()
        value = {"op": "save", "schedule": {"id": sched["id"], "name": "House only", "lights": ["house"],
                                            "design": "p-ours", "repeat": "daily", "days": [], "on": "sunset",
                                            "on_offset": 0, "off": "22:00"}}
        self.assertEqual(self.send(house, "gemstone_timer_edit", value), ("refused", "not_bound"))
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.vendor.writes, [])


class NotBoundTests(ConnectorCase):
    def test_an_edit_naming_a_light_that_isnt_connected_is_not_bound(self):
        house = self.connect("house")["house"]
        self.fake.seed_wife()
        self.fake.writes.clear()
        value = {"op": "save", "schedule": {"name": "Both", "lights": ["house", "tub"], "design": "p-ours",
                                            "repeat": "daily", "days": [], "on": "sunset", "on_offset": 0,
                                            "off": "22:00"}}
        self.assertEqual(self.send(house, "gemstone_timer_edit", value), ("refused", "not_bound"))
        # The app's schedule runs on both lights, and the Hot Tub isn't connected: deleting or
        # pausing it is refused too.
        sched = core.schedules()[0]
        self.assertEqual(sorted(sched["lights"]), ["house", "tub"])
        for op in ("delete", "disable"):
            self.assertEqual(self.send(house, "gemstone_timer_edit", {"op": op, "id": sched["id"]}),
                             ("refused", "not_bound"), op)
        # Turning Autopilot on picks its lights later, so all of them must be connected.
        self.assertEqual(self.send(house, "gemstone_autopilot", {"enabled": True}), ("refused", "not_bound"))
        self.assertEqual(self.sent(), [])
        self.assertEqual(self.vendor.writes, [])


class NegativeControlTests(ConnectorCase):
    def test_a_write_without_the_permit_fails_the_harness(self):
        keys = self.connect("house")
        self.fake.writes.clear()

        def unguarded(fn, *, invalidate=(), ack=None, **kw):
            return cloud.write(fn, invalidate=invalidate, **kw)  # skips send's permit (and its ack count)

        with patch.object(send, "write", unguarded), self.assertRaises(AssertionError) as cm:
            self.send(keys["house"], "power", False)
        self.assertIn("without a passed ap.preflight", str(cm.exception))


class AutomationTests(ConnectorCase):
    def test_rules_saved_before_hub_commands_are_dropped_once(self):
        store = app_state("gemstone")
        store.delete("rules_version")
        store.set("until", {"at": "2026-11-21T22:00:00+00:00", "from": "x", "ids": ["house"], "guest": False})
        store.set("dark", {"until": "2026-11-22T06:00:00+00:00", "from": "x", "ids": ["house"]})
        self.assertIsNone(core.until())
        self.assertIsNone(core.dark())
        # A rule armed after the drop stays, however soon after the upgrade.
        apply.set_dark(True, self.local(19), allowed={"house"})
        self.assertFalse(worker.drop_legacy_rules())
        self.assertEqual(core.dark()["ids"], ["house"])

    def test_keep_on_waits_for_lights_that_arent_connected(self):
        apply.set_until(["house", "tub"], "20:00", admin=True, now=self.local(19))
        self.fake.states["tub"]["onState"] = True
        cloud.forget("state:")
        self.assertEqual(apply.enforce_until(self.local(20, 1), allowed={"house"}), ["house"])
        self.assertEqual(core.until()["ids"], ["tub"])


class OperationTests(ConnectorCase):
    """A command or a poll is one operation: one account snapshot, its own client, its checked targets.
    Nothing is read again after it was checked."""

    def setUp(self):
        super().setUp()
        self.keys = self.connect("house", "tub")
        self.fake.writes.clear()
        self.clients, self.sent_by = [], []

        async def factory(email, password):
            self.logins.append(email)
            client = _Owned(self.fake, len(self.clients) + 1, email, self.sent_by)
            self.clients.append(client)
            return client

        cloud.reset()  # no idle client from before: every login below is one of these
        patch.object(cloud, "client_factory", factory).start()

    def at_dispatch(self, hook):
        """Run ``hook`` once, between a command's login and its write (inside the write's account check)."""
        real = cloud.Operation.check_account
        fired = []

        def check(op, read=None):
            if op.send_by is not None and not fired:
                fired.append(1)
                hook()
            return real(op, read)

        patch.object(cloud.Operation, "check_account", check).start()
        return fired

    def other_login(self):
        """Another operation (a page request, the next poll) logs in meanwhile, after a reset."""
        cloud.reset()

        def go():
            with cloud.operation(cloud.strict_saved()) as op:  # the account in the settings now
                op.login()
        th = threading.Thread(target=go)
        th.start()
        th.join()

    def test_a_replaced_shared_client_gets_no_late_write(self):
        fired = self.at_dispatch(self.other_login)
        state, reason = self.send(self.keys["house"], "power", False)
        self.assertEqual(fired, [1])
        self.assertIn(state, ("dispatched", "observed", "confirmed"), reason)
        self.assertGreaterEqual(len(self.clients), 2)
        # The one write went through the command's own client; the new one sent nothing.
        self.assertEqual(self.sent_by, [(1, "me@example.com", "set_on_state", ("house",))])

    def test_a_new_account_logged_in_meanwhile_gets_no_write_at_all(self):
        def switch():
            self.broker.settings[("gemstone", "gemstone_email")] = OTHER
            self.other_login()

        fired = self.at_dispatch(switch)
        self.assertEqual(self.send(self.keys["house"], "power", False), ("refused", "connector_changed"))
        self.assertEqual(fired, [1])
        self.assertIn(OTHER, self.logins)  # the other operation did log in as the new account ...
        self.assertEqual(self.sent_by, [])  # ... and nothing was written, through either client
        self.assertEqual(self.vendor.writes, [])

    def test_an_account_change_during_preflight_writes_nothing(self):
        """The saved account is checked again after the hub's preflight, right before the write."""
        real = ap.preflight
        switched = []

        def preflight(cmd):
            out = real(cmd)
            self.broker.settings[("gemstone", "gemstone_email")] = OTHER  # while the hub answered
            switched.append(out)
            return out

        with patch.object(ap, "preflight", preflight):
            state, reason = self.send(self.keys["house"], "power", False)
        self.assertEqual(switched, [None])  # preflight passed: the permit was taken once
        self.assertEqual(self.sent_by, [])
        self.assertEqual(self.vendor.writes, [])
        self.assertEqual(self.fake.ops("on"), [])
        self.assertNotIn(OTHER, self.logins)  # no new login for the new account either
        # Nothing was sent; the permit was taken, so the S4 seam allows no refusal any more: the
        # attempt is uncertain and the hub settles the command from the readings ("Not confirmed"
        # when they don't show the change; the light stays as it was).
        self.assertEqual((state, reason), ("accepted", None))
        (rec,) = self.hub.commands.values()
        self.assertEqual([a["state"] for a in rec["attempts"]], ["uncertain"])
        self.assertIs(self.fake.states["house"]["onState"], True)

    def test_after_preflight_a_changed_account_gives_no_answer_and_no_write(self):
        """write.execute's own answer, before the runtime maps it."""
        from gemstone.connector import write as gem_write

        captured = []
        real = gem_write.execute

        def execute(appliance, cmd):
            out = real(appliance, cmd)
            captured.append(out)
            return out

        real_pf = ap.preflight

        def preflight(cmd):
            out = real_pf(cmd)
            self.broker.settings[("gemstone", "gemstone_email")] = OTHER
            return out

        with patch.object(gem_write, "execute", execute), patch.object(ap, "preflight", preflight), \
                self.assertLogs("gemstone", "WARNING") as logs:
            self.send(self.keys["house"], "power", False)
        self.assertEqual(captured, [None])  # no answer after the permit: never a refusal, never a resend
        self.assertTrue(any("AccountChanged" in line for line in logs.output), logs.output)
        self.assertEqual(self.vendor.writes, [])

    def test_the_send_by_time_is_checked_at_the_write_itself(self):
        real = ap.preflight
        late = []

        def preflight(cmd):
            out = real(cmd)
            if out is None:  # passed: the clock runs out between the permit and the write
                late.append(patch.object(ap, "_clock", lambda: cmd.send_by + 1))
                late[-1].start()
            return out

        try:
            with patch.object(ap, "preflight", preflight):
                state, _ = self.send(self.keys["house"], "power", False)
        finally:
            for p in late:
                p.stop()
        self.assertEqual(len(late), 1)
        self.assertEqual(self.sent_by, [])
        self.assertNotEqual(state, "observed")

    def test_a_poll_is_fenced_on_its_account(self):
        """The account changes while a poll reads: its results are dropped, nothing reported or written."""
        apply.set_until(["house"], "20:00", admin=True, now=self.local(19))  # due: an automation would write
        patch.object(worker, "_automate", _AUTOMATE).start()
        self.hub.reports.clear()
        cloud.forget()
        real = self.fake.devices
        mine = cloud.account_hash(("me@example.com", ""))
        theirs = cloud.account_hash((OTHER, ""))
        before = snapshot.registrations()

        async def devices(homegroup_id=None):
            self.broker.settings[("gemstone", "gemstone_email")] = OTHER
            return await real(homegroup_id)

        self.fake.devices = devices
        self.assertEqual(worker.tick(now=self.local(20, 1)), {})
        self.assertEqual([r for r in self.hub.reports if r["op"] in ("report", "register", "signal")], [])
        self.assertEqual(self.sent_by, [])
        self.assertEqual(snapshot.registrations(), before)
        self.assertNotIn(OTHER, self.logins)
        keys = list(cloud._cache)
        self.assertTrue(any(k.startswith(mine + "|") for k in keys))
        self.assertFalse(any(k.startswith(theirs + "|") for k in keys), keys)
        self.assertIn("house", core.until_rules())  # not enforced under the new account

    def test_an_account_change_during_the_automations_writes_nothing(self):
        apply.set_until(["house"], "20:00", admin=True, now=self.local(19))
        patch.object(worker, "_automate", _AUTOMATE).start()
        real = apply.enforce_until

        def enforce(now=None, *, allowed=None):
            self.broker.settings[("gemstone", "gemstone_email")] = OTHER
            return real(now, allowed=allowed)

        patch.object(apply, "enforce_until", enforce).start()
        self.hub.reports.clear()
        worker.tick(now=self.local(20, 1))
        self.assertEqual(self.sent_by, [])
        self.assertFalse(any(r.get("cause") == "connector_schedule" for r in self.hub.reports))

    def test_the_writer_touches_only_the_timers_it_checked(self):
        """A timer joins the schedule in the Gemstone app after the edit was checked: it isn't touched."""
        self.fake.add_timer("t-house", "house")
        cloud.forget()
        sched = core.schedules()[0]
        self.assertEqual(sched["lights"], ["house"])
        real = core.check_save

        def check_save(body, *a, **kw):
            out = real(body, *a, **kw)
            self.fake.add_timer("t-tub", "tub")  # same timer data: the same schedule, if read again
            cloud.forget("timers")
            return out

        value = {"op": "save", "schedule": {"id": sched["id"], "name": "Renamed", "lights": ["house"],
                                            "design": "p-ours", "repeat": "daily", "days": [], "on": "sunset",
                                            "on_offset": -30, "off": "22:00"}}
        with patch.object(core, "check_save", check_save):
            state, reason = self.send(self.keys["house"], "gemstone_timer_edit", value)
        self.assertIn(state, ("dispatched", "observed", "confirmed"), reason)
        self.assertEqual([w[2] for w in self.sent_by], ["update_timer"])
        self.assertEqual(self.fake.ops("update_timer"), [("house", "t-house")])
        self.assertNotIn("tub", {a[0] for op in ("delete_timer", "update_timer", "create_timer")
                                 for a in self.fake.ops(op)})
        self.assertIn("t-tub", self.fake.timers)

    def test_a_write_outside_the_checked_targets_is_not_sent(self):
        async def off(client):
            await client.set_on_state("tub", False)

        with cloud.operation() as op:
            op.resolve({"house": None})
            with self.assertRaises(cloud.OutsideTargets):
                send.write(off, cid="tub")
            with self.assertRaises(RuntimeError):
                op.resolve({"tub": None})  # set once
        self.assertEqual(self.sent_by, [])

    def test_a_schedule_edit_that_stops_partway_says_which_part(self):
        self.fake.seed_wife()
        cloud.forget()
        sched = core.schedules()[0]
        real = self.fake.update_timer

        async def update_timer(timer):
            if timer.assignee_id == "tub":
                raise ConnectionResetError("reply lost")
            return await real(timer)

        self.fake.update_timer = update_timer
        value = {"op": "save", "schedule": {"id": sched["id"], "name": "Renamed", "lights": ["house", "tub"],
                                            "design": "p-ours", "repeat": "daily", "days": [], "on": "sunset",
                                            "on_offset": -30, "off": "22:00"}}
        state, _ = self.send(self.keys["house"], "gemstone_timer_edit", value)
        self.assertNotIn(state, ("observed", "refused"))
        command_id = list(self.hub.commands)[-1]
        self.assertEqual(core.partial(command_id), "Changed on House. Hot Tub may not have changed.")
        from gemstone import views
        out = views.result(self.hub.status(command_id))
        self.assertEqual(out["text"]["detail"], "Changed on House. Hot Tub may not have changed.")

    def test_outside_an_operation_nothing_reaches_the_cloud(self):
        async def fn(client):
            return 1

        def bare():
            out = []
            for call in (lambda: cloud.read("x", 0, fn), lambda: cloud.write(fn), lambda: cloud.current()):
                try:
                    call()
                    out.append("ran")
                except cloud.NoOperation:
                    out.append("refused")
            return out

        res = []
        th = threading.Thread(target=lambda: res.append(bare()))  # a new thread has no operation
        th.start()
        th.join()
        self.assertEqual(res, [["refused"] * 3])
        self.assertEqual(self.sent_by, [])


class GuestRuleRaceTests(ConnectorCase):
    """Armed rules change atomically per controller, and the worker clears only the rule it enforced."""

    def two_guests(self):
        out = []

        def guest(cid):
            with cloud.operation():
                apply.power([cid], True, admin=False, now=self.local(19))
            out.append(cid)

        threads = [threading.Thread(target=guest, args=(cid,)) for cid in ("house", "tub")]
        for th in threads:
            th.start()
        for th in threads:
            th.join(10)
        return out

    def racing_reads(self):
        """Both commands read the rules before either saves, if nothing stops them."""
        gate = threading.Barrier(2, timeout=0.5)
        real = core._until_store

        def until_store():
            out = real()
            try:
                gate.wait()
            except threading.BrokenBarrierError:
                pass
            return out

        patch.object(core, "_until_store", until_store).start()

    def test_two_concurrent_guest_commands_on_different_controllers_both_keep_their_deadline(self):
        self.racing_reads()
        self.assertEqual(sorted(self.two_guests()), ["house", "tub"])
        patch.stopall()
        rules = app_state("gemstone").get("until")["lights"]
        self.assertEqual(sorted(rules), ["house", "tub"])
        self.assertTrue(all(r["guest"] and r["rule"] for r in rules.values()))

    def test_negative_control_without_the_lock_one_deadline_is_lost(self):
        self.racing_reads()
        with patch.object(core, "rules_lock", contextlib.nullcontext()):
            self.two_guests()
        patch.stopall()
        self.assertEqual(len(app_state("gemstone").get("until")["lights"]), 1)

    def test_the_worker_doesnt_clear_a_rule_armed_while_it_enforced_the_old_one(self):
        apply.set_until(["house"], "20:00", admin=True, now=self.local(19))
        old = core.until_rules()["house"]["rule"]
        real = send.write

        def write(fn, **kw):
            # A guest command arms a new time for the same lights while the worker's write is out.
            core.change_until(lambda r: r.__setitem__("house", core.new_rule(self.local(21, 30), self.local(20, 1),
                                                                                 guest=True)))
            return real(fn, **kw)

        with patch.object(apply.send, "write", write):
            self.assertEqual(apply.enforce_until(self.local(20, 1)), ["house"])
        rule = core.until_rules()["house"]
        self.assertNotEqual(rule["rule"], old)
        self.assertEqual(rule["at"], self.local(21, 30).isoformat())

    def test_the_worker_skips_a_rule_re_armed_before_its_write(self):
        apply.set_until(["house"], "20:00", admin=True, now=self.local(19))
        real = core.all_until_rules
        calls = []

        def all_until_rules():
            out = real()
            calls.append(1)
            if len(calls) == 1:  # after the worker's first look, before its write
                core.change_until(lambda r: r.__setitem__("house", core.new_rule(
                    self.local(21, 30), self.local(20, 1), guest=True)))
            return out

        with patch.object(apply, "all_until_rules", all_until_rules):
            self.assertEqual(apply.enforce_until(self.local(20, 1)), [])
        self.assertEqual(self.fake.ops("on"), [])
        self.assertEqual(core.until_rules()["house"]["at"], self.local(21, 30).isoformat())

    # -- a due "keep on until" and a guest turning the same light on, in every order

    WORKER = ("W:read", "W:live", "W:write", "W:clear")
    GUEST = ("G:arm", "G:write")

    @classmethod
    def orders(cls):
        """Every interleaving of the worker's steps with the guest's, each keeping its own order."""
        n = len(cls.WORKER) + len(cls.GUEST)
        for at in itertools.combinations(range(n), len(cls.GUEST)):
            w, g, out = iter(cls.WORKER), iter(cls.GUEST), []
            for i in range(n):
                out.append(next(g) if i in at else next(w))
            yield tuple(out)

    def interleave(self, order, arm=None):
        """Run the worker's enforce_until and a guest's power-on in ``order``; the light ends on?

        The controller lock is out of the way here (it would serialise these steps): this checks
        the rule tokens on their own. :class:`ControllerLockTests` checks the lock.
        """
        now = self.local(20, 1)
        with cloud.operation():
            apply.set_until(["house"], "20:00", admin=True, now=self.local(19))  # due at ``now``
        self.fake.states["house"]["onState"] = True
        self.fake.writes.clear()
        turn = {"i": 0, "order": list(order)}
        cv = threading.Condition()

        def step(name, fn):
            def run(*a, **kw):
                who = threading.current_thread().name
                label = f"{who}:{name}"
                with cv:
                    if not cv.wait_for(lambda: turn["order"][turn["i"]:turn["i"] + 1] == [label], timeout=5):
                        raise AssertionError(f"{label} never got its turn in {order}")
                try:
                    return fn(*a, **kw)
                finally:
                    with cv:
                        turn["i"] += 1
                        cv.notify_all()
            return run

        def done(who):
            # An actor that stopped early (the worker skipping a rule that isn't live) gives up its turns.
            with cv:
                turn["order"] = turn["order"][:turn["i"]] + [s for s in turn["order"][turn["i"]:]
                                                              if not s.startswith(who + ":")]
                cv.notify_all()

        real_write = send.write

        def write(fn, **kw):
            return step("write", real_write)(fn, **kw)

        patches = [patch.object(apply, "all_until_rules", step("read", core.all_until_rules)),
                   patch.object(apply, "rule_live", step("live", core.rule_live)),
                   patch.object(apply, "clear_until_if", step("clear", core.clear_until_if)),
                   patch.object(apply, "arm_until", step("arm", arm or core.arm_until)),
                   patch.object(apply, "controller_lock", lambda cid: contextlib.nullcontext()),
                   patch.object(apply.send, "write", write)]
        errors = []

        def worker_side():
            try:
                with cloud.operation():
                    apply.enforce_until(now)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                done("W")

        def guest_side():
            try:
                with cloud.operation():
                    apply.power(["house"], True, admin=False, now=now)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                done("G")

        for x in patches:
            x.start()
        try:
            threads = [threading.Thread(target=worker_side, name="W"), threading.Thread(target=guest_side, name="G")]
            for th in threads:
                th.start()
            for th in threads:
                th.join(10)
        finally:
            for x in patches:
                x.stop()
        self.assertEqual(errors, [], order)
        return now

    def enforceable(self, now):
        """The light is off, or its own rule turns it off by the guest's deadline."""
        if not self.fake.states["house"]["onState"]:
            return True
        deadline = apply.guest_deadline(now)
        rule = core.until_rules().get("house")
        if rule is None or dt.datetime.fromisoformat(rule["at"]) > deadline:
            return False
        with cloud.operation():
            apply.enforce_until(deadline)
        return not self.fake.states["house"]["onState"]

    def reset_rules(self):
        app_state("gemstone").delete("until")

    def test_a_due_off_and_a_guest_power_on_in_every_order_leave_no_light_on_without_a_deadline(self):
        orders = list(self.orders())
        self.assertEqual(len(orders), 15)
        for order in orders:
            with self.subTest(order=" ".join(order)):
                self.reset_rules()
                now = self.interleave(order)
                self.assertTrue(self.enforceable(now))
                self.assertEqual(core.retiring_rules(), {})  # the worker finished every retired rule

    def test_arming_always_installs_a_fresh_rule(self):
        with cloud.operation():
            apply.set_until(["house"], "20:00", admin=True, now=self.local(19))
            old = core.until_rules()["house"]
            apply.power(["house"], True, admin=False, now=self.local(20, 1))  # old one due
        new = core.until_rules()["house"]
        self.assertNotEqual(new["rule"], old["rule"])
        self.assertEqual(dt.datetime.fromisoformat(new["at"]), apply.guest_deadline(self.local(20, 1)))
        self.assertEqual(list(core.retiring_rules()), [old["rule"]])  # still enforced, on its own id
        with cloud.operation():
            apply.set_until(["house"], "20:00", admin=True, now=self.local(19))
            earlier = core.until_rules()["house"]
            apply.power(["house"], True, admin=False, now=self.local(19, 30))  # still to come: time kept
        kept = core.until_rules()["house"]
        self.assertNotEqual(kept["rule"], earlier["rule"])
        self.assertEqual(kept["at"], earlier["at"])

    def test_negative_control_keeping_the_old_rule_leaves_a_light_on_with_no_deadline(self):
        def keep_old(ids, at, now, *, guest, keep_earlier):
            def cap(rules):
                for cid in ids:
                    cur = rules.get(cid)
                    if keep_earlier and cur and dt.datetime.fromisoformat(cur["at"]) <= at:
                        continue  # the old token survives: the worker's clear then removes the guest's limit
                    rules[cid] = core.new_rule(at, now, guest=guest)
            return core.change_until(cap)

        bad = []
        for order in self.orders():
            self.reset_rules()
            now = self.interleave(order, arm=keep_old)
            if not self.enforceable(now):
                bad.append(order)
        self.assertIn(("W:read", "W:live", "G:arm", "W:write", "G:write", "W:clear"), bad)

    def test_lights_off_tonight_expiry_clears_only_the_night_it_saw(self):
        apply.set_dark(True, self.local(19), allowed={"house"})
        seen = core.dark()
        apply.set_dark(True, self.local(19, 5), allowed={"tub"})  # a new value (both lights)
        self.assertFalse(core.clear_dark_if(seen["rule"]))
        self.assertEqual(core.dark()["ids"], ["house", "tub"])


class _Schedule:
    """Actors in threads, one moving at a time: at each yield point a seeded RNG picks who goes next.

    The controller lock is the schedule's own (:meth:`lock`): an actor waiting for it is parked,
    not blocked, so every interleaving the lock allows can come up and none it forbids.
    ``exclusive=False`` makes it a lock in name only (the negative control).
    """

    def __init__(self, seed, check, *, exclusive=True):
        self.rng = random.Random(seed)
        self.check, self.exclusive = check, exclusive
        self.cv = threading.Condition()
        self.parked, self.done, self.errors = {}, set(), []
        self.go = self.running = None
        self.owner, self.depth = None, 0
        self.steps = 0

    def point(self, label, wants_lock=False):
        me = threading.current_thread().name
        with self.cv:
            self.parked[me] = wants_lock
            self.running = None
            self.cv.notify_all()
            if not self.cv.wait_for(lambda: self.go == me, timeout=20):
                raise AssertionError(f"{me} never resumed at {label}")
            self.go = None
            del self.parked[me]
            if wants_lock and self.exclusive:
                self.owner = me
                self.depth += 1

    @contextlib.contextmanager
    def lock(self, cid):
        me = threading.current_thread().name
        if self.exclusive and self.owner == me:
            self.depth += 1  # re-entered by the holder: no yield
        else:
            self.point("lock", wants_lock=True)
        try:
            yield
        finally:
            if self.exclusive:
                self.depth -= 1
                if self.depth == 0:
                    self.owner = None

    def actor(self, name, fn):
        def run():
            try:
                self.point("start")
                fn()
            except Exception as exc:  # noqa: BLE001
                self.errors.append((name, exc))
            finally:
                with self.cv:
                    self.done.add(name)
                    self.running = None
                    self.cv.notify_all()
        return threading.Thread(target=run, name=name)

    def run(self, actors):
        threads = [self.actor(name, fn) for name, fn in actors]
        names = {t.name for t in threads}
        for t in threads:
            t.start()
        while True:
            with self.cv:
                if not self.cv.wait_for(lambda: self.running is None and len(self.parked) + len(self.done) == len(names),
                                        timeout=20):
                    raise AssertionError("an actor neither parked nor finished")
                if self.done == names:
                    break
                self.check()
                ready = sorted(n for n, wants in self.parked.items()
                               if not (wants and self.exclusive and self.owner not in (None, n)))
                if not ready:
                    raise AssertionError("deadlock")
                self.steps += 1
                self.go = self.running = self.rng.choice(ready)
                self.cv.notify_all()
        for t in threads:
            t.join(5)
        self.check()


class ControllerLockTests(ConnectorCase):
    """Every transition of one controller runs under its lock; a guest's light always has a deadline.

    Random mixes of guest and admin power, play, preview, undo, brightness and "keep on until",
    with the cap worker firing, on one controller (the House), a few hundred seeds. After every
    step: if the light is on because of a guest, a rule of its own turns it off by that guest's
    deadline; and a brightness change never turned an off light on.
    """

    SEEDS = 300
    SPEC = {"colors": ["#ff0000"], "animation": "chase", "name": "Mine"}

    def setUp(self):
        super().setUp()
        self.ctx = threading.local()
        self.because, self.violations = "admin", []
        self.writing = ("admin", "", None)
        fake = self.fake
        real_on, real_play = fake.set_on_state, fake.play_pattern

        def who():
            # The fake runs on the cloud's loop thread: who is writing is what the write wrapper saw.
            role, _, deadline = self.writing
            return ("guest", deadline) if role == "guest" else role

        async def set_on_state(cid, on):
            out = await real_on(cid, on)
            if cid == "house":
                self.because = who() if on else None
            return out

        async def play_pattern(cid, pattern):
            was_on = fake.states[cid]["onState"]
            out = await real_play(cid, pattern)
            if cid == "house":
                if self.writing[1] == "brightness" and not was_on:
                    self.violations.append("brightness turned the light on")
                self.because = who()
            return out

        fake.set_on_state, fake.play_pattern = set_on_state, play_pattern

    # -- the invariant, read straight from the store and the fake cloud

    def rules_now(self):
        v = app_state("gemstone").get("until") or {}
        out = []
        if isinstance(v.get("lights"), dict) and "house" in v["lights"]:
            out.append(v["lights"]["house"])
        out += [r for r in (v.get("retiring") or {}).values() if r.get("cid") == "house"]
        return out

    def check(self):
        if not self.fake.states["house"]["onState"] or not isinstance(self.because, tuple):
            return
        deadline = self.because[1]
        if not any(dt.datetime.fromisoformat(r["at"]) <= deadline for r in self.rules_now()):
            self.violations.append(f"on because of a guest with no rule by {deadline:%H:%M}")

    # -- the actors

    def pick(self, rng, role, undo):
        """One random operation for ``role`` (a guest, an admin or the worker)."""
        now = self.local(rng.choice((19, 21, 23)), rng.choice((0, 30)))
        if role == "worker":
            return "enforce", lambda: apply.enforce_until(self.local(rng.choice((20, 22, 23)), 59))
        admin = role == "admin"
        choices = {
            "on": lambda: apply.power(["house"], True, admin=admin, now=now),
            "off": lambda: apply.power(["house"], False, admin=admin, now=now),
            "play": lambda: undo.append(apply.play(["house"], {"id": "p-ours"}, admin=admin, now=now)["undo"]),
            "preview": lambda: undo.append(apply.live(["house"], self.SPEC, admin=admin, start=True, now=now)["undo"]),
            "undo": lambda: apply.undo(undo.pop(), admin=admin, now=now) if undo else None,
            "brightness": lambda: apply.brightness(["house"], rng.randint(1, 100), admin=admin, now=now),
            "until": lambda: apply.set_until(["house"], rng.choice(("20:00", "22:30", "23:45")), admin=admin, now=now),
        }
        name = rng.choice(sorted(choices))
        fn = choices[name]
        if name == "until":
            def fn(fn=fn):  # "keep on until" sets how long the light stays on: an admin's, or a guest's now
                fn()
                if self.fake.states["house"]["onState"]:
                    if admin:
                        self.because = "admin"
                    elif isinstance(self.because, tuple):
                        self.because = ("guest", apply.guest_deadline(now))
        return name, fn, now

    def actor(self, seed, role):
        rng, undo = random.Random(seed), []

        def run():
            for _ in range(rng.randint(2, 4)):
                picked = self.pick(rng, role, undo)
                name, fn = picked[0], picked[1]
                self.ctx.role, self.ctx.op = role, name
                if len(picked) == 3:
                    self.ctx.deadline = apply.guest_deadline(picked[2])
                with cloud.operation():
                    try:
                        fn()
                    except (core.Invalid, core.Forbidden):
                        pass  # nothing to undo, a guest clearing a limit: refused, nothing changed
        return run

    def one(self, seed, *, exclusive=True, patches=()):
        app_state("gemstone").delete("until")
        self.fake.states["house"]["onState"] = True
        self.because, self.violations = "admin", []
        cloud.forget()
        sched = _Schedule(seed, self.check, exclusive=exclusive)
        real_write, real_state, real_rules = send.write, core.state, core.all_until_rules

        def write(fn, **kw):
            sched.point("write")
            ctx = self.ctx
            self.writing = (ctx.role, ctx.op, getattr(ctx, "deadline", None))
            out = real_write(fn, **kw)
            sched.point("written")  # the vendor's reply: others may run before the writer goes on
            return out

        def state(cid):
            sched.point("state")
            return real_state(cid)

        def all_until_rules():
            sched.point("rules")
            return real_rules()

        with patch.object(apply.send, "write", write), patch.object(apply, "state", state), \
                patch.object(apply, "all_until_rules", all_until_rules), \
                patch.object(apply, "controller_lock", sched.lock), contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            sched.run([("G", self.actor(seed * 7 + 1, "guest")), ("A", self.actor(seed * 7 + 2, "admin")),
                       ("W", self.actor(seed * 7 + 3, "worker"))])
        self.assertEqual(sched.errors, [], seed)
        if isinstance(self.because, tuple) and self.fake.states["house"]["onState"]:
            with cloud.operation():  # and the worker really does turn it off by then
                apply.enforce_until(self.because[1])
            if self.fake.states["house"]["onState"]:
                self.violations.append("the worker left a guest's light on past its deadline")
        return self.violations, sched.steps

    def test_a_guest_lit_light_always_has_its_deadline_in_every_seed(self):
        steps = 0
        for seed in range(self.SEEDS):
            violations, n = self.one(seed)
            self.assertEqual(violations, [], f"seed {seed}")
            steps += n
        self.assertGreater(steps, self.SEEDS * 5)  # the actors really interleaved

    def test_negative_control_without_the_lock_brightness_turns_an_off_light_on(self):
        bad = [seed for seed in range(self.SEEDS) if "brightness turned the light on" in self.one(seed, exclusive=False)[0]]
        self.assertTrue(bad)

    def test_negative_control_an_off_that_clears_every_rule_loses_a_guest_deadline(self):
        def old_off(cid, *, clear):
            # The 0a76352 off: the write, then every rule dropped, outside the controller's lock.
            send.write(lambda c: c.set_on_state(cid, False), invalidate=(f"state:{cid}",), cid=cid)
            if clear:
                with core.rules_lock:
                    v = app_state("gemstone").get("until")
                    if v:
                        v["lights"].pop(cid, None)
                        v["retiring"] = {k: r for k, r in (v.get("retiring") or {}).items() if r["cid"] != cid}
                        app_state("gemstone").set("until", v)
        bad = []
        for seed in range(self.SEEDS):
            violations, _ = self.one(seed, patches=[patch.object(apply, "_turn_off", old_off)])
            if any("no rule" in v or "past its deadline" in v for v in violations):
                bad.append(seed)
        self.assertTrue(bad)

    def test_brightness_on_a_light_that_is_off_never_writes(self):
        self.fake.states["house"]["onState"] = False
        with cloud.operation():
            self.assertEqual(apply.brightness(["house"], 50, admin=False, now=self.local(19))["changed"], [])
        self.assertEqual(self.fake.ops("play"), [])
        self.assertEqual(core.until_rules(), {})

    def test_brightness_reads_the_light_fresh_not_from_the_cache(self):
        with cloud.operation():
            core.state("house")  # cached: on
        self.fake.states["house"]["onState"] = False  # turned off outside the hub
        with cloud.operation():
            self.assertEqual(apply.brightness(["house"], 50, admin=True)["changed"], [])
        self.assertFalse(self.fake.states["house"]["onState"])

    def test_a_guest_brightness_change_keeps_the_light_capped(self):
        with cloud.operation():
            apply.brightness(["house"], 50, admin=False, now=self.local(19))
        rule = core.until_rules()["house"]
        self.assertTrue(rule["guest"])
        self.assertEqual(dt.datetime.fromisoformat(rule["at"]), apply.guest_deadline(self.local(19)))

    def test_an_off_clears_only_the_rules_it_saw(self):
        real = send.write

        def write(fn, **kw):
            out = real(fn, **kw)
            # A rule armed after the off's look (only possible without the lock) must survive the cleanup.
            core.change_until(lambda r: r.__setitem__("house", core.new_rule(self.local(22), self.local(19),
                                                                                 guest=True)))
            return out

        with cloud.operation():
            apply.set_until(["house"], "20:00", admin=True, now=self.local(19))
            with patch.object(apply.send, "write", write):
                apply.power(["house"], False, admin=True)
        self.assertEqual(core.until_rules()["house"]["at"], self.local(22).isoformat())

    def test_every_light_write_is_under_the_controller_lock(self):
        held = []
        real = send.write

        def write(fn, *, cid=None, **kw):
            held.append(core.controller_lock(cid)._is_owned())
            return real(fn, cid=cid, **kw)

        with patch.object(apply.send, "write", write), cloud.operation():
            apply.set_until(["house"], "20:00", admin=True, now=self.local(19))
            out = apply.live(["house"], self.SPEC, admin=False, start=True, now=self.local(19))
            apply.undo(out["undo"], admin=False, now=self.local(19))
            apply.play(["house"], {"id": "p-ours"}, admin=False, now=self.local(19))
            apply.brightness(["house"], 30, admin=False, now=self.local(19))
            apply.power(["house"], False, admin=False)
            apply.power(["house"], True, admin=True)
            apply.enforce_until(self.local(23, 59))
            apply.set_dark(True, self.local(23), allowed={"house"})
        self.assertGreaterEqual(len(held), 7)  # live, undo, play, brightness, off, on, dark
        self.assertTrue(all(held), held)


class SourceTests(TestCase):
    def calls(self, path):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        out = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) \
                    and isinstance(node.func.value, ast.Name):
                out.add(f"{node.func.value.id}.{node.func.attr}")
        return out

    def test_only_send_calls_the_cloud_write_and_only_writers_call_send(self):
        writers = {"apply.py", "vendor_config.py", "library.py"}
        for path in sorted(PACKAGE.rglob("*.py")):
            if "tests" in path.parts:
                continue
            calls = self.calls(path)
            rel = path.relative_to(PACKAGE).as_posix()
            if rel != "connector/send.py":
                self.assertNotIn("cloud.write", calls, rel)
            if path.name not in writers or path.parent.name != "connector":
                self.assertNotIn("send.write", calls, rel)

    BANNED = {"GemstoneClient", "aiohttp", "client_factory", "_default_factory", "_loop", "_Loop", "Operation",
              "_client", "_relogin", "_send", "_call", "_client_now", "_set"}
    # Operation's private methods are banned as attributes (op._set); other modules may use the same bare name.
    ATTR_ONLY = {"_send", "_call", "_set"}

    def reaches_vendor(self, source):
        """Lines that hold a client, log in or build an operation outside ``cloud.Operation``."""
        found = []
        for node in ast.walk(ast.parse(source)):
            used = None
            if isinstance(node, ast.Attribute) and node.attr in self.BANNED:
                used = node.attr
            elif isinstance(node, ast.Name) and node.id in self.BANNED - self.ATTR_ONLY:
                used = node.id
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                mods = [node.module or ""] if isinstance(node, ast.ImportFrom) else [n.name for n in node.names]
                if any(m.split(".")[0] == "aiohttp" for m in mods) or {n.name for n in node.names} & self.BANNED:
                    used = "import " + ",".join(mods)
            if used:
                found.append(f"{node.lineno} {used}")
        return found

    def test_only_the_operation_reaches_the_vendor_client(self):
        """Every vendor read and write goes through ``cloud.Operation``: nothing else holds a client,
        logs in, or builds an operation of its own (``cloud.operation()`` opens one)."""
        found = []
        for path in sorted(PACKAGE.rglob("*.py")):
            rel = path.relative_to(PACKAGE).as_posix()
            if "tests" in path.parts or rel == "connector/cloud.py":
                continue
            found += [f"{rel}:{f}" for f in self.reaches_vendor(path.read_text(encoding="utf-8"))]
        self.assertEqual(found, [], "these reach the vendor client outside cloud.Operation")

    def test_negative_control_the_guard_flags_a_side_door(self):
        for src in ("cloud._loop.run(fn(None))", "c = cloud.client_factory", "from pygemstone import GemstoneClient",
                    "import aiohttp", "op = cloud.Operation(creds)", "cloud.current()._client.set_on_state('h', 1)",
                    "cloud.current()._set('_targets', {})", "cloud.current()._send('h', 'x', fn)"):
            with self.subTest(src=src):
                self.assertTrue(self.reaches_vendor(src))
        self.assertEqual(self.reaches_vendor("from pygemstone import Timer\ncloud.read('k', 1, fn)"), [])
        # an unrelated local helper with the same bare name is not a side door
        self.assertEqual(self.reaches_vendor("def _set(a, m):\n    return a\nRUNNERS = {'x': _set}"), [])

    def test_an_operation_is_fixed_once_opened(self):
        op = cloud.Operation(("me@example.com", "pw"), send_by=5.0)
        for name, value in (("creds", ("x", "y")), ("account", "x"), ("send_by", None), ("_client", object())):
            with self.subTest(name=name), self.assertRaises(AttributeError):
                setattr(op, name, value)
        op.resolve({"house"})
        with self.assertRaises(RuntimeError):
            op.resolve({"tub"})
        self.assertEqual(op.creds, ("me@example.com", "pw"))

    def light_writes(self, source):
        """``(function, call)`` for each ``send.write`` and each write that can turn a light on."""
        out = []
        for fn in ast.walk(ast.parse(source)):
            if not isinstance(fn, ast.FunctionDef):
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                f = node.func
                if f.attr == "write" and isinstance(f.value, ast.Name) and f.value.id == "send":
                    out.append((fn.name, "send.write"))
                elif f.attr == "play_pattern" or (f.attr == "set_on_state" and not (
                        len(node.args) == 2 and isinstance(node.args[1], ast.Constant) and node.args[1].value is False)):
                    out.append((fn.name, f.attr))
        return out

    def stray_light_writes(self, source):
        tree = ast.parse(source)
        lambdas_to_turn_on = {id(n) for call in ast.walk(tree) if isinstance(call, ast.Call)
                              and isinstance(call.func, ast.Name) and call.func.id == "_turn_on"
                              for arg in call.args[1:2] for n in ast.walk(arg)}
        bad = []
        for fn in ast.walk(tree):
            if not isinstance(fn, ast.FunctionDef):
                continue
            for node in ast.walk(fn):
                if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                    continue
                f = node.func
                if f.attr == "write" and isinstance(f.value, ast.Name) and f.value.id == "send":
                    if fn.name not in ("_turn_on", "_turn_off"):
                        bad.append(f"{fn.name}: send.write")
                elif f.attr == "play_pattern" or (f.attr == "set_on_state" and not (
                        len(node.args) == 2 and isinstance(node.args[1], ast.Constant) and node.args[1].value is False)):
                    if id(node) not in lambdas_to_turn_on and fn.name != "_turn_on":
                        bad.append(f"{fn.name}: {f.attr}")
        return bad

    def test_every_light_write_goes_through_turn_on_or_turn_off(self):
        """One door for a light: a write that can leave it on is ``_turn_on``'s (the guest cap, the lock)."""
        source = (PACKAGE / "connector" / "apply.py").read_text()
        self.assertEqual(self.stray_light_writes(source), [])
        self.assertTrue(any(f == "_turn_on" for f, _ in self.light_writes(source)))

    def test_negative_control_the_guard_flags_a_light_turned_on_around_turn_on(self):
        side_door = "def brightness(c, cid):\n    send.write(lambda c: c.play_pattern(cid, p), cid=cid)\n"
        self.assertEqual(self.stray_light_writes(side_door), ["brightness: send.write", "brightness: play_pattern"])

    def test_the_page_has_no_way_to_write_the_lights(self):
        from gemstone import views
        src = pathlib.Path(views.__file__).read_text(encoding="utf-8")
        for name in ("apply", "vendor_config", "send"):
            self.assertNotIn(f"connector import {name}", src)
            self.assertNotRegex(src, rf"\b{name}\.(play|power|brightness|set_|live|undo|save_schedule)")
        self.assertEqual(ap.contract(contract.ID).extends, "lights/1")


class _InstantWake:
    """The worker's wake event, without the waits: the loop runs poll after poll at once."""

    def wait(self, timeout=None):
        return True

    def clear(self):
        pass

    def set(self):
        pass


class WorkerSurvivesEveryPollFailureTests(TestCase):
    """A poll that raises, at any step, never ends the worker thread: the next poll still runs.

    On a hub, a restart of the broker made ``cloud.saved_credentials`` raise ``BrokerError`` while
    ``cloud.operation()`` was being entered, outside every try in ``tick``; the thread died and the
    connector stopped registering and reporting until the app was restarted.
    """

    POLLS = 3

    def _broker_down(*args, **kwargs):
        raise BrokerError("broker connection failed after connecting: RemoteDisconnected", "unavailable",
                          maybe_sent=True)

    def _boom(*args, **kwargs):
        raise RuntimeError("boom")

    # Every step of tick(), including the ones outside its own try blocks.
    STEPS = (
        ("legacy rules", "drop_legacy_rules", _boom),
        ("credentials read (broker down)", "cloud.saved_credentials", _broker_down),
        ("operation enter", "cloud.operation", _boom),
        ("sync", "sync_once", _broker_down),
        ("automations", "_automate", _boom),
        ("cleanup", "run_cleanup", _boom),
        ("outside plays", "core.note_outside_plays", _boom),
    )

    def _target(self, dotted):
        owner, _, name = dotted.rpartition(".")
        return ({"": worker, "cloud": cloud, "core": core}[owner], name)

    def _run_loop(self, loop_body=None):
        """Run worker._run in a thread for POLLS polls; return (polls run, uncaught errors)."""
        stop = threading.Event()
        polls, died = [], []
        real_tick = worker.tick

        def tick(*args, **kwargs):
            polls.append(1)
            if len(polls) >= self.POLLS:
                stop.set()
            return real_tick(*args, **kwargs)

        def hook(args):
            died.append(args.exc_type)
            stop.set()

        self.reached = {}

        def failing(dotted, fn):
            def run(*args, **kwargs):
                self.reached[dotted] = self.reached.get(dotted, 0) + 1
                return fn(*args, **kwargs)
            return run

        stack = contextlib.ExitStack()
        # A healthy poll first: a saved account, one controller, every later step a no-op.
        stack.enter_context(patch.object(worker, "_wake", _InstantWake()))
        stack.enter_context(patch.object(worker, "tick", tick))
        stack.enter_context(patch.object(cloud, "saved_credentials", lambda: ("a@example.com", "pw")))
        stack.enter_context(patch.object(worker, "drop_legacy_rules", lambda: None))
        stack.enter_context(patch.object(worker, "sync_once", lambda now=None: {"house": object()}))
        stack.enter_context(patch.object(worker, "_automate", lambda connected, now=None: []))
        stack.enter_context(patch.object(worker, "run_cleanup", lambda now=None: None))
        stack.enter_context(patch.object(core, "note_outside_plays", lambda now=None: None))
        stack.enter_context(patch.object(threading, "excepthook", hook))
        if loop_body is not None:
            stack.enter_context(patch.object(worker, "_guarded_tick", loop_body))
        with stack:
            for dotted, fn in self._failing:
                stack.enter_context(patch.object(*self._target(dotted), failing(dotted, fn)))
            t = threading.Thread(target=worker._run, args=(stop,), daemon=True)
            t.start()
            t.join(10)
            self.assertFalse(t.is_alive(), "the worker loop never stopped")
        return len(polls), died

    def test_every_step_that_raises_leaves_the_loop_running(self):
        for label, dotted, fn in self.STEPS:
            with self.subTest(step=label):
                self._failing = [(dotted, fn)]
                polls, died = self._run_loop()
                self.assertEqual(died, [], f"{label}: the worker thread died")
                self.assertEqual(polls, self.POLLS, f"{label}: the next poll didn't run")
                self.assertEqual(self.reached.get(dotted), self.POLLS, f"{label}: the step never ran")

    def test_every_step_raising_at_once_still_polls_again(self):
        self._failing = [(dotted, fn) for _, dotted, fn in self.STEPS]
        polls, died = self._run_loop()
        self.assertEqual((polls, died), (self.POLLS, []))

    def test_negative_control_an_unguarded_loop_dies_on_the_broker_error(self):
        self._failing = [("cloud.saved_credentials", self.STEPS[1][2])]
        polls, died = self._run_loop(loop_body=lambda: worker.tick())
        self.assertEqual(polls, 1)
        self.assertEqual(died, [BrokerError])

    def test_the_failure_is_logged_by_type_only(self):
        self._failing = [("cloud.saved_credentials", self.STEPS[1][2])]
        with self.assertLogs("gemstone", level="ERROR") as logs:
            self._run_loop()
        text = "\n".join(logs.output)
        self.assertIn("BrokerError", text)
        self.assertNotIn("RemoteDisconnected", text)


class FollowLoopTests(TestCase):
    """The worker reads a followed change's lights every FOLLOW_EVERY s between its TICK polls."""

    def setUp(self):
        worker.reset()
        self.addCleanup(worker.reset)
        self.addCleanup(worker._wake.clear)

    def test_followed_lights_are_read_between_polls(self):
        ticks, follows, stop = [], [], threading.Event()

        def follow_once(now=None):
            follows.append(1)
            if len(follows) >= 3:
                stop.set()
                worker._wake.set()

        with patch.object(worker, "TICK", 3600), patch.object(worker, "FOLLOW_EVERY", 0.01), \
                patch.object(worker, "tick", lambda now=None: ticks.append(1)), \
                patch.object(worker, "follow_once", follow_once):
            worker.follow("house", "gem-house", 9e9, {"on": False})
            t = threading.Thread(target=worker._run, args=(stop,), daemon=True)
            t.start()
            t.join(5)
        self.assertFalse(t.is_alive(), "the worker loop never read the followed lights")
        self.assertEqual((len(ticks), len(follows)), (1, 3))  # one poll (the poke), then follow-ups only


class FollowReviewTests(ConnectorCase):
    """Review of 0.3.0b4: follows are per (controller, control) in the hub's write order, pinned to the
    account that sent them, never retried, deadline-checked per read, and queued only once a vendor write
    started."""

    def setUp(self):
        super().setUp()
        self.keys = self.connect("house", "tub")
        self.reads = []
        real = self.fake.device_state

        async def counted(cid, real=real):
            self.reads.append(cid)
            return await real(cid)
        p = patch.object(self.fake, "device_state", counted)
        p.start()
        self.addCleanup(p.stop)

    def fol(self, cid, control, want, order, until=9e9):
        return worker.follow(cid, self.keys[cid], until, want, control=control, account=self.account, order=order)

    # 1: the account that sent it
    def test_a_follow_queued_before_a_credential_change_is_dropped_unread(self):
        self.assertEqual(self.send(self.keys["house"], "power", False)[0], "dispatched")
        self.assertIn(("house", "power"), worker.following())
        self.broker.settings[("gemstone", "gemstone_email")] = OTHER  # between enqueue and poll
        self.reads.clear()
        worker.follow_once()
        self.assertEqual(worker.following(), {})
        self.assertEqual(self.reads, [], "read through the new account")

    # 2: per (controller, control), one read per controller, write order
    def test_a_brightness_edit_does_not_end_a_pending_power_follow(self):
        self.fol("house", "power", {"on": False}, (1.0, "a"))
        self.fol("house", "brightness_pct", {"brightness_pct": 40}, (2.0, "b"))
        self.assertEqual(set(worker.following()), {("house", "power"), ("house", "brightness_pct")})
        # The cloud shows the brightness, not yet the power.
        self.fake.states["house"].update(onState=True)
        self.fake.states["house"]["pattern"]["brightness"] = 102  # 40 %
        self.reads.clear()
        worker.follow_once()
        self.assertEqual(self.reads, ["house"], "one read per controller per pass")
        self.assertEqual(set(worker.following()), {("house", "power")})
        self.fake.states["house"]["onState"] = False
        worker.follow_once()
        self.assertEqual(worker.following(), {})

    def test_a_late_completion_never_brings_back_a_superseded_follow(self):
        self.assertTrue(self.fol("house", "power", {"on": False}, (10.0, "new")))
        self.assertFalse(self.fol("house", "power", {"on": True}, (5.0, "old")))  # finished after the newer
        self.assertEqual(worker.following()[("house", "power")].want, {"on": False})
        self.fake.states["house"]["onState"] = False
        worker.follow_once()  # the newer one is seen and ends
        self.assertEqual(worker.following(), {})
        self.assertFalse(self.fol("house", "power", {"on": True}, (5.0, "old")))  # ... and stays ended
        self.assertEqual(worker.following(), {})

    # 3: never retried, deadline per read, no-credentials expiry, a report the hub didn't take
    def test_a_429_drops_the_follow_with_one_read_and_no_retry(self):
        self.fol("house", "power", {"on": False}, (1.0, "a"))

        class GemstoneApiError(Exception):
            status = 429

        async def limited(cid):
            self.reads.append(cid)
            raise GemstoneApiError("Too Many Requests")
        logins = []
        real_factory = cloud.client_factory

        async def factory(*creds):
            logins.append(1)
            return await real_factory(*creds)
        with patch.object(self.fake, "device_state", limited), patch.object(cloud, "client_factory", factory):
            cloud.reset()
            worker.follow_once()
        self.assertEqual(self.reads, ["house"], "retried")
        self.assertLessEqual(len(logins), 1, "logged in again to retry")
        self.assertEqual(worker.following(), {})

    def test_the_deadline_is_checked_before_each_read(self):
        self.fol("house", "power", {"on": False}, (1.0, "a"), until=100)
        self.fol("tub", "power", {"on": True}, (1.0, "b"), until=100)
        times = iter([99, 101])  # the house read took the pass past the tub's deadline
        with patch.object(worker, "_clock", lambda: next(times)):
            self.reads.clear()
            worker.follow_once()
        self.assertEqual(self.reads, ["house"])
        self.assertNotIn(("tub", "power"), worker.following())
        self.assertIn(("house", "power"), worker.following())

    def test_expired_follows_are_dropped_without_credentials(self):
        self.fol("house", "power", {"on": False}, (1.0, "a"), until=100)
        self.broker.settings[("gemstone", "gemstone_email")] = ""
        self.reads.clear()
        worker.follow_once(now=200)
        self.assertEqual(worker.following(), {})
        self.assertEqual(self.reads, [])

    def test_a_match_the_hub_did_not_take_is_kept_and_tried_again(self):
        self.fol("house", "power", {"on": False}, (1.0, "a"))
        self.fake.states["house"]["onState"] = False
        with patch.object(ap, "report", lambda *a, **k: False):
            worker.follow_once()
        self.assertIn(("house", "power"), worker.following())
        worker.follow_once()
        self.assertEqual(worker.following(), {})

    # 4: queued at the real send boundary
    def _send_stopped_after_permit(self, stop):
        real = ap.preflight

        def preflight(cmd):
            out = real(cmd)
            stop(cmd)
            return out
        with patch.object(ap, "preflight", preflight):
            return self.send(self.keys["house"], "power", False)

    def test_a_write_stopped_by_the_account_check_after_the_permit_is_not_followed(self):
        def account(cmd):
            self.broker.settings[("gemstone", "gemstone_email")] = OTHER
        state, _ = self._send_stopped_after_permit(account)
        self.assertEqual(self.fake.ops("on"), [])
        self.assertEqual(worker.following(), {}, "followed a write that never went")
        self.assertNotEqual(state, "refused")  # the permit was taken: uncertain, not refused

    def test_a_write_stopped_by_the_send_deadline_after_the_permit_is_not_followed(self):
        late = []

        def deadline(cmd):
            late.append(patch.object(ap, "_clock", lambda: cmd.send_by + 1))
            late[-1].start()
        try:
            self._send_stopped_after_permit(deadline)
        finally:
            for p in late:
                p.stop()
        self.assertEqual(len(late), 1)
        self.assertEqual(self.fake.ops("on"), [])
        self.assertEqual(worker.following(), {})

    def test_a_started_write_whose_reply_failed_is_still_followed(self):
        async def lost(cid, on):
            self.fake.writes.append(("on", cid))
            raise ConnectionResetError("reply lost")
        with patch.object(self.fake, "set_on_state", lost):
            self.send(self.keys["house"], "power", False)
        self.assertIn(("house", "power"), worker.following())
class UnknownOutcomeLogTests(TestCase):
    """Live MI 12-11: a preview ended "outcome unknown (CloudError)" with nothing to say why. The log now
    names the vendor's HTTP status (a number), never its text."""

    def _err(self, status):
        class GemstoneApiError(Exception):
            pass
        cause = GemstoneApiError("upstream body: account a@example.com")
        cause.status = status
        try:
            raise cloud.CloudError("upstream body: account a@example.com") from cause
        except cloud.CloudError as exc:
            return exc

    def test_the_status_is_logged_and_the_text_never(self):
        cmd = type("Cmd", (), {"control": "gemstone_preview", "attempt_id": "a-1"})()
        for status, want in ((502, "CloudError from GemstoneApiError HTTP 502"),
                             ("502 Bad", "CloudError from GemstoneApiError)")):
            with self.subTest(status=status), self.assertLogs("gemstone", level="WARNING") as logs:
                self.assertIsNone(write._unknown(cmd, self._err(status)))
                text = "\n".join(logs.output)
                self.assertIn(want, text)
                self.assertNotIn("upstream", text)
                self.assertNotIn("Bad", text)


class VendorPatternBodyTests(ConnectorCase):
    """Live MI 12-11: every "Show on house" got HTTP 400 because a new design went out with
    ``referencePatternId: null``. The fake cloud now answers play/pattern the way the real one did
    (``tests.cloud_pattern_body``), and every body the app builds is held to it."""

    # The exact bodies sent to BDL-Gemstone, and the cloud's answers.
    REJECTED = {"id": "af6c6281-0093-476b-a0de-b8acad3b3de3", "name": "Untitled",
                "colors": [131811, 1156610, 7267837, 26367], "animation": "starry", "brightness": 255,
                "speed": 128, "direction": 0, "backgroundColor": 0, "referencePatternId": None}
    ACCEPTED = (dict(REJECTED, id="7eb9543e-6299-4fa2-81a9-120d40ae29ae",
                     referencePatternId="7eb9543e-6299-4fa2-81a9-120d40ae29ae"),
                {k: v for k, v in REJECTED.items() if k != "referencePatternId"})  # a saved design's shape
    LIVE_VALUE = {"spec": {"colors": ["#e3262b", "#1fa64a", "#fdf4bc", "#ffb800"], "animation": "starry",
                           "brightness": 100, "speed": 128, "direction": 0, "name": "Untitled"}, "start": True}

    def test_the_fake_cloud_answers_the_recorded_bodies_as_the_real_one_did(self):
        from pygemstone import GemstoneApiError

        from .tests import cloud_pattern_body
        with self.assertRaises(GemstoneApiError) as caught:
            cloud_pattern_body(self.REJECTED)
        self.assertEqual(caught.exception.status, 400)
        self.assertIn("Reference Pattern Id cannot be null", caught.exception.body)
        for body in self.ACCEPTED:
            cloud_pattern_body(body)

    def test_every_design_and_solid_the_app_builds_is_a_body_the_cloud_takes(self):
        from .tests import cloud_pattern_body
        specs = []
        for animation in sorted(contract.ANIMATION_NAMES):
            specs.append({"colors": ["#ff0000", "#00ff00"], "animation": animation})
            if animation in core.PARAMS:
                params = {ui: 3 for _, _, ui in core.PARAMS[animation]}
                specs.append({"colors": ["#ff0000"], "animation": animation, "params": params,
                              "background": "#000010"})
        for spec_ in specs:
            pid = "0b5e0000-0000-4000-8000-000000000001"
            with self.subTest(spec=spec_):
                body = core.pattern_from_spec(spec_, pattern_id=pid).to_api()
                cloud_pattern_body(body)
                self.assertEqual(body["referencePatternId"], pid)
        for color in ("#ff0000", core.WARM_HEX):
            with self.subTest(solid=color):
                body = core.solid_pattern(color).to_api()
                cloud_pattern_body(body)
                self.assertEqual(body["referencePatternId"], body["id"])

    def test_the_live_preview_now_plays(self):
        keys = self.connect("house")
        self.fake.writes.clear()
        state, reason = self.send(keys["house"], "gemstone_preview", self.LIVE_VALUE, correlation_id="try-1")
        self.assertIn(state, ("dispatched", "observed", "confirmed"), reason)
        played = self.fake.states["house"]["pattern"]
        self.assertEqual((played["name"], played["animation"]), ("Untitled", "starry"))
        self.assertEqual(played["referencePatternId"], played["id"])
        state, reason = self.send(keys["house"], "gemstone_play", {"color": "#00ff00", "name": "Green"})
        self.assertIn(state, ("dispatched", "observed", "confirmed"), reason)
