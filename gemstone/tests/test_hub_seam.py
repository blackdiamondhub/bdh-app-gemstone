"""Show on house, then Back, through the real hub (hub mode only).

Live MI 12-11 (0.3.0b5): Back was refused ``invalid_value``. The page undid its try by its own correlation id;
the real hub rewrites a correlation id that isn't a UUID (``consumer._correlation``), so the connector never
found it. ``FakeAppliances`` passes it through unchanged, which is why every fake-hub test passed.

Here the page's command goes to the hub's real ``/_broker/rpc/appliances.command`` (ticket, accept, the real
pipeline and execute transport); the hub's signed S4 body reaches the app's real runtime handler
(``bdh_sdk.runtime.endpoints.appliances_execute``), and the connector's ``ap.preflight`` / ``ap.report`` go back
to the hub's real broker. Only the HTTP hop from the supervisor to the container is short-cut. Any id the page
undoes by that the hub doesn't carry to the connector fails here.
"""
import importlib.util
import json
import os
import shutil
import tempfile
import uuid
from unittest import mock

from django.test import TransactionTestCase, tag

from gemstone.connector import cloud, worker, write
from gemstone.plugin import spec

from .tests import Fresh

HUB = importlib.util.find_spec("appliances") is not None and \
    importlib.util.find_spec("appliances.tests.h2_seam") is not None
DIGEST = "ghcr.io/blackdiamondhub/gemstone@sha256:" + "a" * 64
VERSION = "0.3.0b7"
PAGE_CORRELATION = "gs1vw4aguydx3g1pmekat"  # the page's own id for the try, as MI's net.json shows it


@tag("selenium")  # app CI's job that runs the hub on Postgres (its row locks); not a browser test
class UndoThroughTheRealHubTests(Fresh, TransactionTestCase):
    def setUp(self):
        from django.db import connection

        # The real-hub job (the hub on Postgres: app CI's selenium job sets BDH_REQUIRE_DB_VENDOR) must run
        # these: a hub without its seam helper fails here, never skips. Standalone runs (app mode, or the
        # hub on SQLite, which can't take the pipeline's row locks) skip.
        real_hub = connection.vendor == "postgresql" or os.environ.get("BDH_REQUIRE_DB_VENDOR") == "postgresql"
        if not real_hub:
            self.skipTest("the hub's command pipeline locks rows: the real-hub (Postgres) job runs this")
        if not HUB:
            self.fail("the real-hub job has no appliances.tests.h2_seam: this test can't run, and must")
        super().setUp()
        from bdh_sdk import appliances as ap
        from bdh_sdk.runtime import commands, endpoints
        from django.contrib.auth import get_user_model
        from django.utils import timezone

        from appliances import registry
        from appliances.control import common, execute, pipeline
        from appliances.models import ApplianceProposal
        from appliances.tests import h2_seam
        from appliances.tests.base import supervisor_runs_admitted
        from appliances import connector_ops
        from broker import events_bridge
        from broker.models import AppInstall
        from broker.tests.base import make_install, reset_broker

        reset_broker()
        self.addCleanup(reset_broker)
        p = mock.patch.object(events_bridge, "send_to_install", lambda *a, **k: True)
        p.start()
        self.addCleanup(p.stop)
        AppInstall.objects.filter(app_id="gemstone").delete()
        self.admin = get_user_model().objects.create_user("stefan", is_staff=True)
        m = spec.manifest()
        self.install = make_install("gemstone", manifest=m, runtime=AppInstall.CONTAINER, version=VERSION,
                                    manifest_fetched_at=timezone.now(), manifest_image=DIGEST,
                                    admitted_image=DIGEST, publisher="blackdiamondhub")
        registry.approve("gemstone", DIGEST, m, self.admin)
        registry.record("gemstone", DIGEST, m)
        supervisor_runs_admitted(self, answer_mapping=False)

        # The connector's appliance calls go to the hub's real broker, signed with the install's token.
        prev = ap._backend
        ap.set_backend(h2_seam.Broker(self.install))
        self.addCleanup(ap.set_backend, prev if not isinstance(prev, ap.MemoryAppliancesBackend) else None)

        # The container: its claim store, and the fence variables the hub's body must match.
        tmp = tempfile.mkdtemp(prefix="gs-seam-")
        self.addCleanup(shutil.rmtree, tmp, True)
        prev_store = commands._store
        commands.set_store(commands.ClaimStore(os.path.join(tmp, "commands.sqlite")))
        self.addCleanup(commands.set_store, prev_store)
        env = mock.patch.dict(os.environ, {"BDH_IMAGE_DIGEST": DIGEST.rpartition("@")[2],
                                           "BDH_APP_VERSION": VERSION})
        env.start()
        self.addCleanup(env.stop)

        self.executed = []

        def loop(app_id, image, method, path, headers, body, timeout):
            b = json.loads(body)
            self.executed.append(b["command"])
            with cloud.operation():
                status, answer = endpoints.appliances_execute(spec, b)
            return status, "application/json", json.dumps(answer).encode(), image, "fp1"

        self.transport = execute.ExecuteTransport(dispatch=loop, tokens=lambda _i: [("tok", 1)])
        pipeline.set_transport(common.EXECUTE, self.transport)
        self.addCleanup(pipeline.set_transport, common.EXECUTE, None)

        # The House controller proposed, connected by the admin, and its control allowed.
        worker.sync_once()
        account = cloud.account_hash(cloud.credentials())
        prop = ApplianceProposal.objects.get(local_id=write.local_id(account, "house"))
        self.appliance = connector_ops.connect(prop.pk, self.admin)
        # (Only the hub's runtime modules and h2_seam/base: the hub's own test modules may not import under
        # the SDK this app pins.) The admin's "Allow control" on the House.
        from appliances.control import policy

        policy.approve(self.appliance.pk, self.admin)
        worker.sync_once()
        self.install.refresh_from_db()

    def page(self, control, value, request_id, correlation_id=None):
        """One command as the app's page sends it: through the broker RPC with a page ticket; then dispatched."""
        from django.test import Client

        from appliances.control import pipeline
        from appliances.models import Command
        from appliances.tests import h2_seam
        from broker import tickets

        browser = Client()
        browser.force_login(self.admin)  # the admin's real session, as the page's ticket names it
        self.install.refresh_from_db()
        ticket = tickets.mint_page(app_id="gemstone", install_pk=self.install.pk,
                                   generation=self.install.generation, session_key=browser.session.session_key,
                                   user_id=self.admin.pk, principal_class="admin", key=self.appliance.key,
                                   control=control, value=value, request_id=request_id)
        payload = {"key": self.appliance.key, "control": control, "value": value, "request_id": request_id,
                   "ticket": ticket, "reasons": 2}
        if correlation_id:
            payload["correlation_id"] = correlation_id
        res = h2_seam.Broker(self.install).rpc("appliances.command", payload)
        self.assertTrue(res.get("command_id"), res)
        pipeline.dispatch(uuid.UUID(res["command_id"]), self.transport)
        cmd = Command.objects.get(pk=res["command_id"])
        return res["command_id"], cmd

    def playing(self):
        return self.fake.states["house"]["pattern"]["name"]

    def test_back_undoes_the_try_by_the_hub_command_id(self):
        before = self.playing()
        tried, cmd = self.page("gemstone_preview", {"spec": {"colors": ["#ff0000"], "animation": "chase",
                                                             "name": "Mine"}, "start": True},
                               "try1", correlation_id=PAGE_CORRELATION)
        self.assertEqual(self.playing(), "Mine", (cmd.state, cmd.reason))
        # The hub keeps its own correlation id, never the page's string: nothing can undo by that.
        self.assertNotEqual(str(cmd.correlation_id), PAGE_CORRELATION)
        self.assertEqual(self.executed[-1]["command_id"], tried)

        undo, cmd = self.page("gemstone_undo", {"of": tried}, "back1")
        self.assertNotIn(cmd.state, ("refused", "failed", "not_sent"), cmd.reason)
        self.assertEqual(self.playing(), before)

    def test_a_refused_back_leaves_the_try_on_the_lights(self):
        """The 0.3.0b5 page's undo (by its correlation id) is refused, and the try stays on the light."""
        self.page("gemstone_preview", {"spec": {"colors": ["#ff0000"], "animation": "chase", "name": "Mine"},
                                       "start": True}, "try1", correlation_id=PAGE_CORRELATION)
        self.assertEqual(self.playing(), "Mine")
        _, cmd = self.page("gemstone_undo", {"of": PAGE_CORRELATION}, "back1")
        self.assertEqual((cmd.state, cmd.reason), ("refused", "invalid_value"))
        self.assertEqual(self.playing(), "Mine")
