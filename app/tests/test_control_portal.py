"""ProjectPortal's control key and the service account it makes in each new
instance (spec INST-26, INST-33): that account starts with owner_sign_in on,
may reissue the instance admins' login links (instance_admin_sign_in) and
nothing more; the control key renames instances and appoints their instance
admins; a 503 instance_offline reaches the caller as a 503. Go twin:
server/routes/control_portal_test.go."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from app.models import api_keys, portal, users
from app.models.credentials import set_user_disabled, set_user_role
from app.tests.route_support import RoutesTestCase


class ControlPortalTest(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.set_config(instances=replace(self.holder.get().instances, owner_two_factor_required=False))
        claire = self.sign_in(self.control_owner.id, self.control)
        status, connected = self.send(claire, "/api/owner/portal/connect", days=30)
        self.assertEqual(status, 201, connected)
        self.control_key = connected["credential"]
        status, created = self.call("POST", "/api/owner/instances", key=self.control_key, body={"name": "Family"})
        self.assertEqual(status, 201, created)
        self.new_iid = created["iid"]
        self.first_admin_id = created["admin_user_id"]
        self.portal_key = created["portal_key"]["credential"]
        self.new_store, release = self.manager.acquire(self.new_iid)
        self.addCleanup(release)
        accounts = portal.portal_accounts(self.new_store)
        self.assertEqual(len(accounts), 1)
        self.portal_id = accounts[0].user.id

    def login_works(self, login_path: str) -> bool:
        status, _ = self.call("POST", "/api/login", body={"credential": login_path.removeprefix("/login/")}, client=self.browser())
        return status == 200

    def test_the_control_made_portal_signs_the_owner_in(self) -> None:
        account = users.get_user(self.new_store, self.portal_id)
        self.assertTrue(account.made_by_control and account.signs_in_owner, account)
        status, reply = self.call("POST", "/api/portal/owner-login-link", key=self.portal_key, body={})
        self.assertEqual(status, 200, reply)
        self.assertTrue(self.login_works(reply["login_path"]))
        # An account Connect makes keeps today's default: off until the owner says.
        seat_id = users.get_owner_id(self.new_store)
        _, _, connected = portal.connect_portal(self.new_store, seat_id, "Other portal", 3600)
        self.assertFalse(connected.signs_in_owner or connected.made_by_control)

    def test_the_control_made_portal_reissues_instance_admin_links(self) -> None:
        status, me = self.call("GET", "/api/me", key=self.portal_key)
        self.assertEqual(status, 200, me)
        self.assertIn("instance_admin_sign_in", me["capabilities"])

        reissue = f"/api/admin/users/{self.first_admin_id}/reissue-login"
        for round_ in (1, 2):
            status, reply = self.call("POST", reissue, key=self.portal_key, body={})
            self.assertEqual(status, 200, f"reissue {round_}: {reply}")
            self.assertTrue(self.login_works(reply["login_path"]), f"reissued link {round_} does not sign in")

        # Everything else on an instance admin stays the seat's.
        user = f"/api/admin/users/{self.first_admin_id}"
        soon = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        for path, body in {
            "/role": {"role": "admin"},
            "/disabled": {"disabled": True},
            "/revoke-access": {},
            # No "/reset-two-factor": this app was built without two_factor,
            # so the route does not exist here (405, not a refusal).
            "/delete": {},
            "/expiry": {"expires_at": soon},
            "/rename": {"display_name": "Renamed"},
        }.items():
            status, reply = self.call("POST", user + path, key=self.portal_key, body=body)
            self.assertEqual((status, reply.get("code")), (403, "owner_required"), f"the portal on an instance admin's {path}: {reply}")
        admin = users.get_user(self.new_store, self.first_admin_id)
        self.assertEqual(admin.role, users.ROLE_INSTANCE_ADMIN)
        self.assertFalse(admin.disabled)

        # No other caller gets it: a Connect-made service account, an admin, or
        # another instance admin.
        seat_id = users.get_owner_id(self.new_store)
        other_key, _, _ = portal.connect_portal(self.new_store, seat_id, "Other portal", 3600)
        an_admin = users.create_user(self.new_store, "An admin", users.ROLE_ADMIN)
        admin_key, _ = api_keys.issue_api_key(self.new_store, an_admin.id, "admin", users.ROLE_ADMIN, 3600)
        peer = users.create_user(self.new_store, "Peer", users.ROLE_ADMIN)
        set_user_role(self.new_store, peer.id, seat_id, users.ROLE_INSTANCE_ADMIN)
        peer_key, _ = api_keys.issue_api_key(self.new_store, peer.id, "peer", users.ROLE_ADMIN, 3600)
        for label, key in (("a Connect-made service account", other_key), ("an admin", admin_key), ("another instance admin", peer_key)):
            status, reply = self.call("POST", reissue, key=key, body={})
            self.assertEqual((status, reply.get("code")), (403, "owner_required"), f"{label} reissued an instance admin's link: {reply}")

        # A disabled control-made account loses it with everything else.
        set_user_disabled(self.new_store, self.portal_id, True)
        self.assertNotEqual(self.call("POST", reissue, key=self.portal_key, body={})[0], 200)

    def test_a_control_key_renames_and_appoints(self) -> None:
        base = f"/api/owner/instances/{self.new_iid}"
        status, reply = self.call("POST", base + "/rename", key=self.control_key, body={"name": "School"})
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.manager.get(self.new_iid).name, "School")

        newcomer = users.create_user(self.new_store, "Newcomer", users.ROLE_USER)
        status, reply = self.call("POST", base + "/admins", key=self.control_key, body={"user_id": newcomer.id, "on": True})
        self.assertEqual(status, 200, reply)
        self.assertEqual(users.get_user(self.new_store, newcomer.id).role, users.ROLE_INSTANCE_ADMIN)
        status, reply = self.call("POST", base + "/admins", key=self.control_key, body={"user_id": self.first_admin_id, "on": False})
        self.assertEqual(status, 200, reply)
        self.assertEqual(users.get_user(self.new_store, self.first_admin_id).role, users.ROLE_ADMIN)
        status, reply = self.call("POST", base + "/admins", key=self.control_key, body={"user_id": self.portal_id, "on": True})
        self.assertEqual(status, 403, f"the portal's own account appointed: {reply}")
        self.assertEqual(self.call("POST", "/api/owner/instances/AAAAAAAAAAAA/rename", key=self.control_key, body={"name": "X"})[0], 404)
        # The key inside the instance still reaches none of it.
        self.assertEqual(self.call("POST", base + "/rename", key=self.portal_key, body={"name": "X"})[0], 404)

    def test_an_offline_instance_answers_503_to_control(self) -> None:
        """A 503 instance_offline that a handler states reaches the caller as a
        503 with Retry-After, not as the generic 500 (INST-38)."""
        self.manager.set_offline(self.new_iid, True)
        self.addCleanup(self.manager.set_offline, self.new_iid, False)
        response = self.request("POST", f"/api/owner/instances/{self.new_iid}/admins", key=self.control_key, body={"user_id": self.first_admin_id, "on": True})
        self.assertEqual(response.status_code, 503, response.text)
        self.assertEqual(response.json().get("code"), "instance_offline", response.text)
        self.assertTrue(response.headers.get("retry-after"))
