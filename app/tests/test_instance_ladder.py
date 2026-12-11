"""The ladder inside an instance (spec INST-26, INST-27), as a matrix: every
kind of actor against every kind of account, for every action an admin takes
on someone else's account.

  - Nobody acts on the seat.
  - Only the seat acts on an instance admin.
  - An instance admin acts on admins and below; an admin on users and viewers;
    a user on nobody (the 403 not_admin every admin route gives).

Go twin: server/routes/instance_ladder_test.go."""
from __future__ import annotations

from datetime import timedelta
from typing import Any, Callable, NamedTuple

from app.models import to_iso, users, utc_now
from app.models import portal
from app.tests.route_support import RoutesTestCase, make_instance_admin


class Action(NamedTuple):
    name: str
    method: str
    suffix: str
    body: Callable[[users.User], dict[str, Any]] | None


def role_below(target: users.User) -> str:
    return {
        users.ROLE_INSTANCE_ADMIN: users.ROLE_ADMIN,
        users.ROLE_ADMIN: users.ROLE_USER,
        users.ROLE_USER: users.ROLE_VIEWER,
    }.get(target.role, users.ROLE_USER)


ACTIONS = [
    Action("rename", "POST", "/rename", lambda target: {"display_name": "Renamed"}),
    Action("disable", "POST", "/disabled", lambda target: {"disabled": True}),
    Action("revoke access", "POST", "/revoke-access", lambda target: {}),
    Action("delete", "POST", "/delete", lambda target: {}),
    Action("reissue login", "POST", "/reissue-login", lambda target: {}),
    Action("cancel login link", "POST", "/cancel-login-link", lambda target: {}),
    Action("expiry", "POST", "/expiry", lambda target: {"expires_at": to_iso(utc_now() + timedelta(hours=48))}),
    Action("role down", "POST", "/role", lambda target: {"role": role_below(target)}),
    Action("reset two-factor", "POST", "/reset-two-factor", lambda target: {}),
    Action("sessions", "GET", "/sessions", None),
]


def rank(user: users.User) -> int:
    """Where an account stands on the ladder: the seat above everyone."""
    if user.is_seat:
        return 5
    if user.role == users.ROLE_INSTANCE_ADMIN:
        return 4
    if user.role == users.ROLE_ADMIN:
        return 3
    return 1


def may_act(actor: users.User, target: users.User) -> bool:
    """The ladder as the spec states it."""
    if target.is_seat:
        return False
    if actor.is_seat:
        return True
    if rank(actor) < 3:
        return False
    return rank(actor) > rank(target)


class LadderTest(RoutesTestCase):
    def test_the_ladder_inside_an_instance(self) -> None:
        seat, pia, adam, alice = self.owner, self.instance_admin, self.admin, self.user
        actors = [seat, pia, adam, alice]
        cookies = {actor.id: self.session(actor.id) for actor in actors}

        # A fresh account of each kind for every case, so one case's delete or
        # demotion never changes the next.
        def target(kind: str) -> users.User:
            if kind == "seat":
                return seat
            if kind == "instance admin":
                return make_instance_admin(self.store, "Other instance admin")
            role = {"admin": users.ROLE_ADMIN, "user": users.ROLE_USER, "viewer": users.ROLE_VIEWER}[kind]
            return users.create_user(self.store, "Target " + kind, role)

        for actor in actors:
            cookie = cookies[actor.id]
            for kind in ("seat", "instance admin", "admin", "user", "viewer"):
                for action in ACTIONS:
                    victim = target(kind)
                    # Your own account is your own business, with its own rules.
                    if victim.id == actor.id:
                        continue
                    path = f"/api/admin/users/{victim.id}{action.suffix}"
                    if action.body is None:
                        status, reply = self.call(action.method, path, cookie=cookie)
                    else:
                        status, reply = self.call(action.method, path, cookie=cookie, body={**action.body(victim), "csrf_token": self.csrf(cookie)})
                    what = f"{actor.display_name} -> {kind}: {action.name}"
                    allowed = may_act(actor, victim)
                    if allowed:
                        self.assertTrue(200 <= status <= 299, f"{what}: refused, {status} {reply}")
                    else:
                        self.assertFalse(200 <= status <= 299, f"{what}: allowed, {status} {reply}")
                        if rank(actor) < 3:
                            self.assertEqual((status, reply.get("code")), (403, "not_admin"), f"{what}: a non-admin should get 403 not_admin, got {status} {reply}")
                        else:
                            self.assertEqual(status, 403, f"{what}: should be 403, got {status} {reply}")
                        if kind != "seat":
                            # The refused change did not happen.
                            after = users.get_user(self.store, victim.id)
                            self.assertTrue(
                                after is not None and (after.display_name, after.role, after.disabled) == (victim.display_name, victim.role, victim.disabled),
                                f"{what}: refused, but the account changed: {after}",
                            )

    def test_the_control_made_portal_on_the_ladder(self) -> None:
        """The service account a control key made in this instance
        (ProjectPortal's, INST-33) stands where an admin stands, with one step
        more: it may reissue an instance admin's login link
        (instance_admin_sign_in, INST-26). Nothing else on an instance admin,
        and nothing on the seat."""
        self.set_config(api_keys_enabled=True)
        key, _, portal_user = portal.connect_portal_from_control(self.store, portal.DEFAULT_PORTAL_NAME, 3600)
        targets: dict[str, Callable[[], users.User]] = {
            "seat": lambda: self.owner,
            "instance admin": lambda: make_instance_admin(self.store, "Other instance admin"),
            "admin": lambda: users.create_user(self.store, "Target admin", users.ROLE_ADMIN),
            "user": lambda: users.create_user(self.store, "Target user", users.ROLE_USER),
        }
        for kind, make_target in targets.items():
            for action in ACTIONS:
                victim = make_target()
                path = f"/api/admin/users/{victim.id}{action.suffix}"
                body = action.body(victim) if action.body is not None else None
                status, reply = self.call(action.method, path, key=key, body=body)
                what = f"the control-made portal -> {kind}: {action.name}"
                allowed = may_act(portal_user, victim) or (victim.is_instance_admin and action.suffix == "/reissue-login")
                if allowed:
                    self.assertTrue(200 <= status <= 299, f"{what}: refused, {status} {reply}")
                else:
                    self.assertEqual(status, 403, f"{what}: should be 403, got {status} {reply}")

    def test_only_the_seat_promotes_to_instance_admin(self) -> None:
        """Making someone an instance admin is the seat's alone (INST-27); an
        admin may still make a user an admin (AUTH-27)."""
        for actor in (self.instance_admin, self.admin):
            cookie = self.session(actor.id)
            user = users.create_user(self.store, "Climber", users.ROLE_USER)
            path = f"/api/admin/users/{user.id}/role"
            status, reply = self.call("POST", path, cookie=cookie, body={"role": users.ROLE_INSTANCE_ADMIN, "csrf_token": self.csrf(cookie)})
            self.assertEqual((status, reply.get("code")), (403, "owner_required"), f"{actor.display_name} made an instance admin: {status} {reply}")
            status, reply = self.call("POST", path, cookie=cookie, body={"role": users.ROLE_ADMIN, "csrf_token": self.csrf(cookie)})
            self.assertEqual(status, 200, f"{actor.display_name} could not make an admin: {reply}")
        seat = self.session(self.owner.id)
        user = users.create_user(self.store, "Chosen", users.ROLE_USER)
        status, reply = self.call("POST", f"/api/admin/users/{user.id}/role", cookie=seat, body={"role": users.ROLE_INSTANCE_ADMIN, "csrf_token": self.csrf(seat)})
        self.assertEqual(status, 200, f"the seat: {reply}")

    def test_container_powers_are_the_owners_alone(self) -> None:
        """What reaches outside the instance is the owner's (INST-28): an
        instance admin and an admin get the 404 an unknown route gets. The
        instance's own log is the instance admin's too (INST-29); never a
        plain admin's."""
        container = ["/api/owner/instances", f"/api/owner/instances/{self.iid}/accounts", "/api/owner/storage"]
        container.append("/api/owner/settings")
        container.append("/api/owner/portal")
        for actor in (self.instance_admin, self.admin):
            cookie = self.session(actor.id)
            for path in container:
                self.assertEqual(self.call("GET", path, cookie=cookie)[0], 404, f"{actor.display_name} GET {path}")
            status, _ = self.call("GET", "/api/owner/logs/days", cookie=cookie)
            if actor is self.admin:
                self.assertEqual(status, 404, "an admin read the log")
            posts = [f"/api/owner/instances/{self.iid}/export"]
            posts.append("/api/owner/logs/prune")
            for path in posts:
                status, _ = self.call("POST", path, cookie=cookie, body={"csrf_token": self.csrf(cookie)})
                self.assertEqual(status, 404, f"{actor.display_name} POST {path}")
