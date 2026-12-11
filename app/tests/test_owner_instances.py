"""The owner's side of instances (spec 14-instances.md): the Instances screen
is control's alone, a second instance needs the owner's two-factor, the owner
moves between control and an instance by hand-off links, an instance never
sees another, and the per-instance limits and overrides take hold. Go twin:
server/routes/owner_instances_test.go."""
from __future__ import annotations

import json
from dataclasses import replace

from starlette.requests import Request

from app.core import assets, encryption, instances, language, security
from app.core.static_files import StaticServer
from app.main import build_app
from app.core import db
from app.models import login_tokens
from app.models.sign_in import SignInRules
from app.models import users
from app.models import api_keys
from app.routes import two_factor as two_factor_routes
from app.models.attempts import MAX_FAILURES, AttemptGuard
from app.tests.route_support import RoutesTestCase, TestClient


class OwnerInstancesTest(RoutesTestCase):
    def claire(self):
        """The container owner, signed in to control."""
        return self.sign_in(self.control_owner.id, self.control)

    def test_the_instances_screen_is_controls_alone(self) -> None:
        status, reply = self.get(self.claire(), "/api/owner/instances")
        self.assertEqual((status, len(reply["instances"])), (200, 1), reply)

        # The seat is the owner inside its instance, and still sees nothing of
        # the others; an instance admin even less.
        status, _ = self.get(self.sign_in(self.owner.id), "/api/owner/instances")
        self.assertEqual(status, 404, "the seat listed instances")
        status, _ = self.get(self.sign_in(self.instance_admin.id), "/api/owner/instances")
        self.assertEqual(status, 404, "an instance admin listed instances")

    def test_control_reaches_no_instance_route(self) -> None:
        """Control reaches the owner's own screens and nothing of any
        instance (spec INST-8)."""
        claire = self.claire()
        paths = ["/api/admin/users", "/api/team"]
        paths.append("/api/admin/invite-links")
        for path in paths:
            self.assertEqual(self.get(claire, path)[0], 404, f"{path} from control")
        status, me = self.get(claire, "/api/me")
        self.assertEqual((status, me["owner"]), (200, True), me)

    def test_a_second_instance_needs_the_owners_two_factor(self) -> None:
        claire = self.claire()
        self.set_config(instances=replace(self.holder.get().instances, owner_two_factor_required=True))
        status, reply = self.send(claire, "/api/owner/instances", name="North")
        self.assertEqual((status, reply.get("code")), (403, "two_factor_needed"), reply)
        self.assertNotIn("Settings", str(reply), reply)
        # With two-factor switched off the owner cannot turn it on, so the
        # refusal says where to switch it on.
        self.set_config(two_factor_enabled=False)
        status, reply = self.send(claire, "/api/owner/instances", name="North")
        self.assertEqual(status, 403, reply)
        self.assertIn("switch two_factor on in Settings", str(reply), reply)
        self.set_config(two_factor_enabled=True)
        self.set_config(instances=replace(self.holder.get().instances, owner_two_factor_required=False))
        self.check_a_second_instance(claire)

    def test_a_second_instance_is_made_with_its_first_instance_admin(self) -> None:
        self.check_a_second_instance(self.claire())

    def check_a_second_instance(self, claire) -> None:
        status, reply = self.send(claire, "/api/owner/instances", name="North", admin_name="Nadia")
        self.assertEqual(status, 201, reply)
        iid = reply["iid"]
        # The first instance admin's link signs them in to the new instance only.
        nadia = self.browser()
        credential = reply["login_path"].removeprefix("/login/")
        self.assertTrue(credential.startswith(iid + "."), f"not scoped to the new instance: {credential}")
        status, reply = self.call("POST", "/api/login", body={"credential": credential}, client=nadia)
        self.assertEqual(status, 200, reply)
        _, me = self.get(nadia, "/api/me")
        self.assertEqual(me["account_role"], users.ROLE_INSTANCE_ADMIN, me)
        _, listed = self.get(nadia, "/api/admin/users")
        names = [item["display_name"] for item in listed["users"]]
        for first_instance in ("User", "Other admin", "Pia"):
            self.assertNotIn(first_instance, names, "the new instance sees the first one's accounts")

    def test_the_owner_enters_an_instance_and_comes_back(self) -> None:
        """The owner moves between control and an instance by hand-off links,
        and each move ends the session it left (spec INST-22)."""
        claire = self.claire()
        status, reply = self.send(claire, f"/api/owner/instances/{self.iid}/enter")
        self.assertEqual((status, reply.get("max_uses")), (200, 1), reply)
        left = self.cookie_of(claire)
        status, reply2 = self.call("POST", "/api/login", body={"credential": reply["login_path"].removeprefix("/login/")}, client=claire)
        self.assertEqual(status, 200, reply2)
        _, me = self.get(claire, "/api/me")
        self.assertEqual((me["kind"], me["id"]), (users.KIND_OWNER, self.owner.id), f"not the seat: {me}")
        self.assertNotEqual(self.call("GET", "/api/me", cookie=left)[0], 200, "the control session outlived the hand-off")

        # And back.
        status, reply = self.send(claire, "/api/owner/control")
        self.assertEqual(status, 200, reply)
        status, reply = self.call("POST", "/api/login", body={"credential": reply["login_path"].removeprefix("/login/")}, client=claire)
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.get(claire, "/api/owner/instances")[0], 200, "not back in control")

        # Nobody but the seat may ask for the way back.
        self.assertEqual(self.send(self.sign_in(self.user.id), "/api/owner/control")[0], 404, "a user")

    def test_an_instance_never_sees_another(self) -> None:
        """Nothing anyone in one instance can call shows another instance's
        data."""
        other, other_store, canary = self.second_instance()
        seat = self.sign_in(self.owner.id)
        for path in ("/api/admin/users", "/api/team", "/api/me", "/api/admin/storage", "/api/account/sessions"):
            _, reply = self.get(seat, path)
            self.assertNotIn(canary, json.dumps(reply), f"{path} shows the other instance")
        for user_id in range(1, 5):
            _, reply = self.get(seat, f"/api/admin/users/{user_id}/sessions")
            self.assertNotIn(canary, json.dumps(reply), f"user {user_id}")

        # A link from the other instance, or one of ours relabelled as theirs,
        # signs nobody in here or there.
        link = self.link(self.user.id)
        relabelled = other.iid + link.removeprefix(self.iid)
        status, reply = self.call("POST", "/api/login", body={"credential": relabelled}, client=self.browser())
        self.assertEqual(status, 400, reply)
        self.assertEqual(len(users.list_users(other_store)), 2, "the other instance changed")

    def test_an_unknown_instance_looks_like_a_wrong_link(self) -> None:
        """A scope that does not exist answers exactly like a wrong secret."""
        link = self.link(self.user.id)
        cut = link.rindex(".") + 1
        wrong_secret = link[:cut] + "A" * (len(link) - cut)
        unknown = instances.new_iid() + link.removeprefix(self.iid)
        first = self.call("POST", "/api/login", body={"credential": wrong_secret}, client=self.browser())
        second = self.call("POST", "/api/login", body={"credential": unknown}, client=self.browser())
        self.assertEqual(first, second)

    def test_guess_limits_are_per_instance(self) -> None:
        """Guess limits count per instance: account ids repeat across
        instances."""
        other, _, _ = self.second_instance()

        def key(scope: str, user_id: int):
            request = Request({"type": "http", "headers": []})
            request.state.binding = security.Binding()
            request.state.binding.scope, request.state.binding.store = scope, self.store
            return security.account_key(request, user_id)

        guard = AttemptGuard()
        two_factor_routes.CODES = guard
        self.addCleanup(setattr, two_factor_routes, "CODES", AttemptGuard())
        ours, theirs = key(self.iid, 2), key(other.iid, 2)
        for _ in range(MAX_FAILURES + 1):
            attempt = guard.reserve(ours)
            if attempt is not None:
                with attempt:
                    attempt.failed()
        self.assertIsNotNone(guard.reserve(theirs), "locking out an account locked out the same id in another instance")

    def test_an_instance_stops_at_its_account_limit(self) -> None:
        """An instance at its max_accounts takes no more; the seat does not
        count."""
        people = users.list_users(self.store)
        self.manager.set_limits(self.iid, instances.Limits(max_accounts=len(people) - 1))
        seat = self.sign_in(self.owner.id)
        status, reply = self.send(seat, "/api/admin/users", display_name="Zed", role="user")
        self.assertEqual((status, reply.get("code")), (409, "instance_full"), reply)
        self.manager.set_limits(self.iid, instances.Limits(max_accounts=len(people)))
        status, reply = self.send(seat, "/api/admin/users", display_name="Zed", role="user")
        self.assertEqual(status, 201, reply)

    def test_invite_links_switched_off_for_one_instance(self) -> None:
        """An instance with invite links switched off makes none, and its old
        links answer like bad ones."""
        owner = self.sign_in(self.owner.id)
        status, reply = self.send(owner, "/api/admin/invite-links", label="club", max_uses=5, days=7)
        self.assertEqual(status, 201, reply)
        credential = reply["join_path"].removeprefix("/join/")
        self.manager.set_auth_overrides(self.iid, instances.AuthOverrides(invite_links_off=True))
        status, _ = self.send(owner, "/api/admin/invite-links", label="again", max_uses=5, days=7)
        self.assertEqual(status, 404, "made a link")
        bad, _ = self.call("POST", "/api/join/create", body={"credential": credential[:-2] + "AA", "display_name": "Zed"}, client=self.browser())
        off, _ = self.call("POST", "/api/join/create", body={"credential": credential, "display_name": "Zed"}, client=self.browser())
        self.assertEqual(off, bad, f"a switched-off link answers {off}, a bad one {bad}")

    def test_an_instance_has_a_request_budget(self) -> None:
        """An instance past its requests_per_minute waits; control does not."""
        claire = self.claire()
        alice = self.sign_in(self.user.id)
        self.manager.set_limits(self.iid, instances.Limits(requests_per_minute=3))
        statuses = [self.get(alice, "/api/me")[0] for _ in range(4)]
        self.assertEqual((statuses[2], statuses[3]), (200, 429), statuses)
        self.assertEqual(self.get(claire, "/api/owner/instances")[0], 200, "control was held to the instance's budget")

    def test_a_control_key_lists_creates_renames_and_appoints_only(self) -> None:
        """ProjectPortal's control key lists, creates and renames instances,
        appoints their instance admins, and gets a key of its own inside each
        one it creates; everything else on the Instances screen stays the
        owner's session's (spec INST-33)."""
        claire = self.claire()
        self.set_config(instances=replace(self.holder.get().instances, owner_two_factor_required=False))
        status, connected = self.send(claire, "/api/owner/portal/connect", days=30)
        self.assertEqual(status, 201, connected)
        key = connected["credential"]
        self.assertTrue(key.startswith(instances.CONTROL_SCOPE + "."), f"not a control key: {key}")

        status, reply = self.call("GET", "/api/owner/instances", key=key)
        self.assertEqual((status, len(reply["instances"])), (200, 1), reply)
        status, created = self.call("POST", "/api/owner/instances", key=key, body={"name": "North"})
        self.assertEqual(status, 201, created)
        iid = created["iid"]
        inner = created["portal_key"]["credential"]
        self.assertTrue(inner.startswith(iid + "."), f"the portal key is not the new instance's: {inner}")
        status, me = self.call("GET", "/api/me", key=inner)
        self.assertEqual((status, me["scope"], me["kind"], me["role"]), (200, iid, "service", users.ROLE_ADMIN), me)
        self.assertEqual(self.call("GET", "/api/admin/users", key=inner)[0], 200, "the portal key runs accounts in its instance")
        self.assertEqual(self.call("GET", "/api/owner/instances", key=inner)[0], 404, "an instance key listed instances")

        # The rest stays the owner's session's alone, but renaming and
        # appointing instance admins (test_control_portal.py).
        for path in ("/archive", "/limits", "/auth-overrides", "/enter", "/export"):
            status, _ = self.call("POST", f"/api/owner/instances/{iid}{path}", key=key, body={"name": "X"})
            self.assertEqual(status, 404, f"the control key on {path}")
        for path in ("/api/owner/storage", f"/api/owner/instances/{iid}/accounts", "/api/admin/users"):
            self.assertEqual(self.call("GET", path, key=key)[0], 404, f"the control key on {path}")

        # The owner's own key in control is not a service account's: it lists
        # nothing either.
        own, _ = api_keys.issue_api_key(self.control, self.control_owner.id, "mine", users.ROLE_ADMIN, 3600)
        self.assertEqual(self.call("GET", "/api/owner/instances", key=own)[0], 404, "the owner's own key listed instances")

    def test_a_control_key_waits_for_the_owners_two_factor(self) -> None:
        """Connecting the portal in control, and a second instance made by its
        key, both wait for the owner's two-factor (spec INST-23)."""
        claire = self.claire()
        required = replace(self.holder.get().instances, owner_two_factor_required=True)
        self.set_config(instances=required)
        status, reply = self.send(claire, "/api/owner/portal/connect", days=30)
        self.assertEqual((status, reply.get("code")), (403, "two_factor_needed"), reply)
        self.set_config(instances=replace(required, owner_two_factor_required=False))
        _, connected = self.send(claire, "/api/owner/portal/connect", days=30)
        self.set_config(instances=required)
        status, reply = self.call("POST", "/api/owner/instances", key=connected["credential"], body={"name": "North"})
        self.assertEqual((status, reply.get("code")), (403, "two_factor_needed"), reply)
        # Inside an instance, Connect is as before instances: no two-factor asked.
        status, reply = self.send(self.sign_in(self.owner.id), "/api/owner/portal/connect", days=30)
        self.assertEqual(status, 201, reply)



class LegacyUseTest(RoutesTestCase):
    """The Instances screen counts the credentials from before instances that
    were used in the last 30 days, each once however often, and stops counting
    when they are turned off (spec INST-16). Go twin: server/routes/
    legacy_use_test.go."""

    def setUp(self) -> None:
        # A server from before instances -- an app.db with one browser signed
        # in -- moved by Manager.open, instead of the fixture's fresh one.
        from pathlib import Path
        import tempfile

        from app.tests.support import new_holder

        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.holder, self.path = new_holder(self, app_dir=str(Path(directory.name) / "data"))
        self.set_config(rate_limit_max=100000, rate_limit_signin_max=100000)
        cfg = self.holder.get()
        self.holder._boot = cfg
        self.cfg = cfg
        cfg.app_dir.mkdir(parents=True, exist_ok=True)
        (cfg.app_dir / "logs").mkdir(exist_ok=True)
        old = db.open_store(cfg.database_path, cfg.secret_key, cfg.encrypt_at_rest)
        claire = users.create_user(old, "Claire", users.ROLE_ADMIN)
        alice = users.create_user(old, "Alice", users.ROLE_USER)
        users.ensure_owner(old)
        login = login_tokens.issue_login_token(old, alice.id, 3600)
        credential = login_tokens.redeem_login_token(old, login, SignInRules(3600)).session_credential
        self.assertEqual(credential.count("."), 1, f"legacy sessions are two-part: {credential}")
        self.alice_cookie = f"{cfg.session_cookie_name}={encryption.xchacha_encrypt_string(encryption.subkey(cfg.secret_key, encryption.PURPOSE_COOKIE), credential)}"

        self.manager = instances.Manager.open(cfg)
        self.addCleanup(self.manager.close)
        self.control = self.manager.control
        self.control_owner = users.get_user(self.control, users.get_owner_id(self.control))
        bundle = assets.resolve(cfg.static_dir, cfg.language_file)
        self.app = build_app(self.holder, self.manager, language.parse(bundle.language_yaml), StaticServer(bundle.static_dir))
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def test_the_instances_screen_counts_legacy_use(self) -> None:
        owner = self.sign_in(self.control_owner.id, self.control)

        def used() -> tuple[int | None, bool]:
            status, reply = self.get(owner, "/api/owner/instances")
            self.assertEqual(status, 200, reply)
            return reply.get("legacy_used_30d"), "legacy_used_30d" in reply

        self.assertEqual(used()[0], 0, "nothing used yet")
        for _ in range(3):
            status, reply = self.call("GET", "/api/me", cookie=self.alice_cookie)
            self.assertEqual(status, 200, f"the old session stopped working: {reply}")
        self.assertEqual(used()[0], 1, "one session used three times is one")

        status, reply = self.send(owner, "/api/owner/instances/legacy-credentials/end")
        self.assertEqual(status, 200, reply)
        self.assertFalse(used()[1], "a count after they were turned off")
