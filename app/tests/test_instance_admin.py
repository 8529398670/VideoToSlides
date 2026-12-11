"""Instance admins and what is the owner's alone (spec INST-26..30, INST-37):
only the owner makes or unmakes an instance admin, an instance admin sets
password access and lets their own key mint keys, the disk is control's, each
instance has its own log, and one instance downloads on its own. Go twin:
server/routes/instance_admin_test.go."""
from __future__ import annotations

import io
import json
import tarfile
from datetime import datetime, timezone
from typing import Any

from app.core import instances
from app.models import users
from app.models import api_keys
from app.tests.route_support import RoutesTestCase, make_instance_admin


class InstanceAdminTest(RoutesTestCase):
    def claire(self) -> Any:
        return self.sign_in(self.control_owner.id, self.control)

    def test_only_the_owner_makes_instance_admins(self) -> None:
        """Only the owner makes or unmakes an instance admin, from inside the
        instance as its seat or from the Instances screen (spec INST-26,
        INST-27)."""
        bob = users.create_user(self.store, "Bob", users.ROLE_ADMIN)
        carl = users.create_user(self.store, "Carl", users.ROLE_ADMIN)
        pia = self.instance_admin

        def role(client: Any, user: users.User, to: str) -> tuple[int, Any]:
            return self.send(client, f"/api/admin/users/{user.id}/role", role=to)

        status, reply = role(self.sign_in(bob.id), self.user, users.ROLE_INSTANCE_ADMIN)
        self.assertEqual((status, reply.get("code")), (403, "owner_required"), f"an admin made an instance admin: {reply}")
        pia_client = self.sign_in(pia.id)
        status, reply = role(pia_client, self.user, users.ROLE_INSTANCE_ADMIN)
        self.assertEqual((status, reply.get("code")), (403, "owner_required"), f"an instance admin made another: {reply}")
        status, reply = role(self.sign_in(self.owner.id), bob, users.ROLE_INSTANCE_ADMIN)
        self.assertEqual(status, 200, f"the seat could not: {reply}")
        status, reply = role(pia_client, bob, users.ROLE_USER)
        self.assertEqual((status, reply.get("code")), (403, "owner_required"), f"an instance admin demoted another: {reply}")
        status, reply = role(pia_client, carl, users.ROLE_USER)
        self.assertEqual(status, 200, f"an instance admin could not demote an admin: {reply}")

        # From control, acting as the instance's seat.
        claire = self.claire()
        path = f"/api/owner/instances/{self.iid}/admins"
        status, reply = self.send(claire, path, user_id=carl.id, on=True)
        self.assertEqual(status, 200, reply)
        self.assertEqual(users.get_user(self.store, carl.id).role, users.ROLE_INSTANCE_ADMIN)
        status, reply = self.send(claire, path, user_id=carl.id, on=False)
        self.assertEqual(status, 200, reply)
        self.assertEqual(users.get_user(self.store, carl.id).role, users.ROLE_ADMIN)
        self.assertEqual(self.send(claire, path, user_id=self.owner.id, on=True)[0], 409, "the seat")
        self.assertEqual(self.send(claire, path, user_id=999, on=True)[0], 404, "no account")

        # The accounts list leaves the seat out.
        status, reply = self.get(claire, f"/api/owner/instances/{self.iid}/accounts")
        self.assertEqual(status, 200, reply)
        for row in reply["users"]:
            self.assertNotEqual(row["kind"], users.KIND_OWNER, "the seat is listed")
        # And none of this is anyone else's.
        status, _ = self.send(self.sign_in(self.owner.id), path, user_id=carl.id, on=True)
        self.assertEqual(status, 404, "the seat used the Instances screen")

    def test_an_instance_admin_lets_their_own_key_mint_keys(self) -> None:
        """An instance admin lets their own key make keys; a service account's
        keys stay the owner's to switch (spec INST-29)."""
        pia = self.instance_admin
        bob = users.create_user(self.store, "Bob", users.ROLE_ADMIN)
        _, pia_key = api_keys.issue_api_key(self.store, pia.id, "hub", users.ROLE_ADMIN, 3600)
        _, bob_key = api_keys.issue_api_key(self.store, bob.id, "hub", users.ROLE_ADMIN, 3600)
        status, reply = self.send(self.sign_in(pia.id), f"/api/keys/{pia_key.id}/mint-keys", may_mint_keys=True)
        self.assertEqual(status, 200, reply)
        status, _ = self.send(self.sign_in(bob.id), f"/api/keys/{bob_key.id}/mint-keys", may_mint_keys=True)
        self.assertEqual(status, 403, "an admin")

    def drain(self) -> None:
        """Write what is queued in every log: no writer thread runs in a test
        app."""
        control = self.app.state.logs
        for logger in [control] + [child for child in (control.for_scope(row.iid) for row in self.manager.active()) if child is not None]:
            while not logger._queue.empty():
                logger._write(logger._queue.get_nowait())
            logger.flush()

    def test_an_instance_admin_reads_only_their_own_log(self) -> None:
        """Each instance has its own log. Its instance admins read it, and
        nothing in it is another instance's; deleting from it stays the
        owner's (INST-29)."""
        _, other_store, canary = self.second_instance()
        pia = self.sign_in(self.instance_admin.id)
        ola = self.sign_in(make_instance_admin(other_store, "Ola").id, other_store)
        status, reply = self.send(pia, "/api/admin/users", display_name="Zed", role="user")
        self.assertEqual(status, 201, reply)
        status, reply = self.send(ola, "/api/admin/users", display_name=canary + "-made", role="user")
        self.assertEqual(status, 201, reply)
        self.drain()

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        def read(client: Any) -> str:
            status, reply = self.get(client, f"/api/owner/logs/days/{today}")
            self.assertEqual(status, 200, reply)
            return json.dumps(reply)

        ours = read(pia)
        self.assertIn("Zed", ours)
        self.assertTrue(canary not in ours and "Ola" not in ours, f"an instance's log holds another's: {ours}")
        theirs = read(ola)
        self.assertIn(canary + "-made", theirs)
        self.assertTrue("Zed" not in theirs and "Pia" not in theirs, f"an instance's log holds another's: {theirs}")

        # The settings are config.yaml's, the owner's.
        _, days = self.get(pia, "/api/owner/logs/days")
        self.assertIsNone(days.get("settings"), f"an instance admin sees the settings: {days}")
        _, days = self.get(self.sign_in(self.owner.id), "/api/owner/logs/days")
        self.assertIsNotNone(days.get("settings"), f"the owner lost the settings: {days}")
        # Deleting stays the owner's; anyone below an instance admin sees no log.
        self.assertEqual(self.send(pia, "/api/owner/logs/prune")[0], 404, "an instance admin pruned")
        bob = users.create_user(self.store, "Bob", users.ROLE_ADMIN)
        for client in (self.sign_in(bob.id), self.sign_in(self.user.id)):
            self.assertEqual(self.get(client, "/api/owner/logs/days")[0], 404)
        # The control log has neither instance's people in it.
        claire = self.claire()
        self.drain()
        control = read(claire)
        self.assertTrue("Zed" not in control and canary not in control, f"the control log holds an instance's entries: {control}")

    def exported(self, client: Any, iid: str, include_key: bool) -> tuple[int, dict[str, bytes]]:
        """Post an export request and read the archive's members by name."""
        token = self.call("GET", "/api/me", client=client)[1]["csrf_token"]
        response = client.post(f"/api/owner/instances/{iid}/export", json={"include_key": include_key, "csrf_token": token})
        if response.status_code != 200:
            return response.status_code, {}
        members = {}
        with tarfile.open(fileobj=io.BytesIO(response.content), mode="r:gz") as archive:
            for member in archive.getmembers():
                body = archive.extractfile(member)
                members[member.name] = body.read() if body is not None else b""
        return 200, members

    def test_the_owner_exports_one_instance(self) -> None:
        """One instance downloads on its own: its database and row, never
        secret.key, and its own key only when asked for (spec INST-37)."""
        self.second_instance()
        claire = self.claire()
        status, members = self.exported(claire, self.iid, False)
        self.assertEqual(status, 200)
        manifest = json.loads(members["manifest.json"])
        self.assertEqual(manifest["instance"], self.iid)
        self.assertTrue(members["app.db"] and members["instance.json"], sorted(members))
        self.assertNotIn("instance.key", members, "the key went in unasked")
        self.assertNotIn("secret.key", members, "secret.key went in")
        _, members = self.exported(claire, self.iid, True)
        self.assertEqual(members["instance.key"].decode().strip(), instances.root(self.cfg.secret_key, self.iid), "the instance's key is not its root")
        self.assertNotIn("secret.key", members, "secret.key went in")
        self.assertEqual(self.exported(self.sign_in(self.owner.id), self.iid, False)[0], 404, "the seat exported")
        self.assertEqual(self.exported(claire, instances.new_iid(), False)[0], 404, "a made-up instance")
