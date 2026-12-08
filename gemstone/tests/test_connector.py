"""The Gemstone connector against the SDK's fake hub, through the runtime's real signed execute endpoint.

The Gemstone cloud is ``tests.FakeGemstone`` behind the real ``cloud`` bridge.
Every ``cloud.write`` during a command is also reported to a ``VendorDouble``
right before it is sent: a write without a passed ``ap.preflight`` fails the
test (``ExecuteHarness`` is strict).
"""

import ast
import datetime as dt
import pathlib
from unittest.mock import patch

from bdh_sdk import appliances as ap
from bdh_sdk.storage import app_state
from bdh_sdk.testing import ExecuteHarness, FakeAppliances, VendorDouble
from django.test import TestCase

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


class ConnectorCase(Fresh, TestCase):
    """Two controllers (House, Hot Tub) on one account; the hub is ``FakeAppliances``."""

    def setUp(self):
        super().setUp()
        app_state("gemstone").set("rules_version", core.RULES_VERSION)
        self.vendor = VendorDouble()
        real = cloud.write

        def guarded(fn, *, invalidate=(), before=None):
            def go():
                if before is not None:
                    before()
                self.vendor.write("cloud")

            return real(fn, invalidate=invalidate, before=go)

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
        res = self.hub._op_command({"key": key, "control": control, "value": value, "ticket": t,
                                    "correlation_id": correlation_id})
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
                self.assertIn(state, ("dispatched", "observed"), reason)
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
        self.assertIn(state, ("dispatched", "observed"))
        self.assertEqual(self.fake.events_raw["schedule"]["offTime"], "22:00")
        self.assertEqual(len(self.vendor.writes), 1)

    def test_undo_is_by_the_correlation_id_of_the_try(self):
        h = self.keys["house"]
        state, reason = self.send(h, "gemstone_preview", {"spec": {"colors": ["#ff0000"], "animation": "chase", "name": "Mine"},
                                                                  "start": True},
                                  correlation_id="try-1")
        self.assertIn(state, ("dispatched", "observed"), reason)
        self.assertEqual(self.fake.states["house"]["pattern"]["name"], "Mine")
        self.assertEqual(self.send(h, "gemstone_undo", {"of": "other"}), ("refused", "invalid_value"))
        state, _ = self.send(h, "gemstone_undo", {"of": "try-1"})
        self.assertIn(state, ("dispatched", "observed"))
        self.assertEqual(self.fake.states["house"]["pattern"]["name"], "Warm white")
        self.assertEqual(self.send(h, "gemstone_undo", {"of": "try-1"}), ("refused", "invalid_value"))  # once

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
        self.assertIn(state, ("dispatched", "observed"))
        self.assertTrue(core.until()["guest"])  # a guest's lights go off by the guest deadline
        for control, value in (("gemstone_autopilot", {"enabled": False}),
                               ("gemstone_timer_edit", {"op": "delete", "id": "t-house"})):
            self.assertEqual(self.send(h, control, value, principal="guest")[0], "refused", control)
        self.assertEqual(self.send(h, "gemstone_keep_on", {"until": ""}, principal="guest"),
                         ("refused", "invalid_value"))
        self.assertIsNotNone(core.until())

    def test_brightness_on_lights_that_are_off_still_takes_the_permit(self):
        state, _ = self.send(self.keys["tub"], "brightness_pct", 50)  # the tub is off
        self.assertIn(state, ("dispatched", "observed"))
        self.assertEqual(self.sent(), [])
        cid = next(iter(self.hub.commands))
        self.assertEqual(self.hub.writes_permitted(cid), 1)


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
        res = self.hub._op_command({"key": key, "control": control, "value": value, "ticket": t})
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
        self.assertIn(self.hub.status(cid).state, ("dispatched", "observed"))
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
        for scope in (lambda: cloud.pinned(other),  # a command pinned to another account
                      lambda: patch.object(cloud, "saved_credentials", lambda: other)):  # the worker, after a change
            with self.subTest(scope=scope), scope():
                self.assertIsNone(cloud.peek("probe", 60))
        with cloud.pinned(other):
            self.assertEqual(cloud.read("probe", 60, fn), 2)
        self.assertEqual(cloud.peek("probe", 60), 1)

    def test_rules_armed_for_another_account_are_ignored(self):
        apply.set_dark(True, self.local(19), allowed={"house"})
        apply.set_until(["tub"], "20:00", admin=True, now=self.local(19))
        self.fake.states["tub"]["onState"] = True
        cloud.forget("state:")
        self.assertIsNotNone(core.until())
        self.assertIsNotNone(core.dark())
        self.fake.writes.clear()
        with patch.object(cloud, "saved_credentials", lambda: ("someone-else@example.com", "pw")):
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
        with send.permitted(lambda: None, send_by=send_by, writes=None):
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
                    apply._drop_until(["house", "tub"])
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
        self.assertIn(state, ("dispatched", "observed"), reason)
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

        def unguarded(fn, *, invalidate=()):
            return cloud.write(fn, invalidate=invalidate)  # skips send's permit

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

    def test_the_page_has_no_way_to_write_the_lights(self):
        from gemstone import views
        src = pathlib.Path(views.__file__).read_text(encoding="utf-8")
        for name in ("apply", "vendor_config", "send"):
            self.assertNotIn(f"connector import {name}", src)
            self.assertNotRegex(src, rf"\b{name}\.(play|power|brightness|set_|live|undo|save_schedule)")
        self.assertEqual(ap.contract(contract.ID).extends, "lights/1")
