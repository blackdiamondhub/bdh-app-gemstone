"""The Gemstone connector against the SDK's fake hub, through the runtime's real signed execute endpoint.

The Gemstone cloud is ``tests.FakeGemstone`` behind the real ``cloud`` bridge.
Every ``cloud.write`` during a command is also reported to a ``VendorDouble``
right before it is sent: a write without a passed ``ap.preflight`` fails the
test (``ExecuteHarness`` is strict).
"""

import ast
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


class PartlyConnectedTests(ConnectorCase):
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
