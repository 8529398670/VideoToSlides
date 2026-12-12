"""View links (portal contract capability view_links, spec AUTH-62..68): an
account opened read-only, with no sign-in. Go's twin is
server/routes/view_links_test.go."""
from __future__ import annotations

from datetime import timedelta
from typing import Any

from app.core.db import BUCKET_VIEW_LINKS
from app.models import credentials, to_iso, users, utc_now
from app.tests.route_support import RoutesTestCase


class ViewLinks(RoutesTestCase):
    def open_view(self, view_path: str) -> tuple[Any, int]:
        """Opens a view path in a new browser, and says whether it worked."""
        client = self.browser()
        status, _ = self.call("POST", "/api/view", body={"credential": view_path.removeprefix("/view/")}, client=client)
        return client, status

    def signed_in(self, client: Any) -> bool:
        return self.get(client, "/api/me")[0] == 200

    def test_a_view_link_shows_the_account_read_only(self) -> None:
        alice = self.sign_in(self.user.id)
        status, made = self.send(alice, "/api/account/view-links", label="for Mum")
        self.assertEqual(status, 200, made)
        view_path = made["view_path"]
        self.assertTrue(view_path.startswith("/view/"), made)
        link = made["link"]
        self.assertEqual((link["label"], link["max_uses"], link["live"]), ("for Mum", 0, True), link)
        self.assertIsNotNone(link["expires_at"], link)

        viewer, status = self.open_view(view_path)
        self.assertEqual(status, 200)
        status, me = self.get(viewer, "/api/me")
        self.assertEqual((status, me["id"], me["role"], me["viewing"]["label"]), (200, self.user.id, users.ROLE_VIEWER, "for Mum"), me)
        self.assertIsNone(me["login_link"])
        # Writes are refused, and so is a look at how the account signs in.
        status, reply = self.send(viewer, "/api/account/view-links")
        self.assertEqual((status, reply.get("code")), (403, "view_only"), reply)
        for path in ("/api/account/sessions", "/api/account/view-links", "/api/keys"):
            status, reply = self.get(viewer, path)
            self.assertEqual((status, reply.get("code")), (403, "view_only"), (path, reply))
        status, reply = self.send(viewer, "/api/account/sessions/revoke-others")
        self.assertEqual(status, 403, reply)
        # Signing out is allowed.
        status, reply = self.send(viewer, "/api/logout")
        self.assertEqual(status, 200, reply)
        self.assertFalse(self.signed_in(viewer), "still viewing after signing out")
        # Alice is untouched.
        self.assertTrue(self.signed_in(alice), "the account's own session ended")
        status, _ = self.call("POST", "/api/view", body={"credential": "nope.nope"}, client=self.browser())
        self.assertEqual(status, 400, "a bad link")

    def test_revoking_or_expiring_a_view_link_ends_its_views(self) -> None:
        alice = self.sign_in(self.user.id)
        _, made = self.send(alice, "/api/account/view-links", max_uses=2)
        view_path, link_id = made["view_path"], made["link"]["id"]
        first, _ = self.open_view(view_path)
        second, _ = self.open_view(view_path)
        self.assertEqual(self.open_view(view_path)[1], 400, "a third visit")
        # Used up, it opens no more, and the views it opened stay.
        self.assertTrue(self.signed_in(first) and self.signed_in(second), "a used-up link ended its views")
        status, reply = self.send(alice, f"/api/account/view-links/{link_id}/revoke")
        self.assertEqual((status, reply["ended"]), (200, 2), reply)
        self.assertFalse(self.signed_in(first) or self.signed_in(second), "a revoked link's views are still open")

        _, made = self.send(alice, "/api/account/view-links")
        viewer, _ = self.open_view(made["view_path"])
        expired_id = made["link"]["id"]

        def lapse(record: dict) -> None:
            record["expires_at"] = to_iso(utc_now() - timedelta(minutes=1))

        self.store.update_value(BUCKET_VIEW_LINKS, expired_id, lapse)
        self.assertFalse(self.signed_in(viewer), "an expired link's view is still open")
        # Someone else's link is not found.
        status, _ = self.send(self.sign_in(self.owner.id), f"/api/account/view-links/{link_id}/revoke")
        self.assertEqual(status, 404, "someone else's")

    def test_admins_make_view_links_by_the_owner_rule(self) -> None:
        peer = users.create_user(self.store, "Pia2", users.ROLE_ADMIN)
        other = users.create_user(self.store, "Oli", users.ROLE_ADMIN)
        admin = self.sign_in(peer.id)
        base = "/api/admin/users/"
        status, reply = self.send(admin, f"{base}{self.user.id}/view-links", expires_in_minutes=0)
        self.assertEqual((status, reply["link"]["expires_at"]), (200, None), reply)
        status, reply = self.send(admin, f"{base}{other.id}/view-links")
        self.assertEqual((status, reply.get("code")), (403, "owner_required"), "another admin's")
        status, _ = self.send(admin, f"{base}{self.owner.id}/view-links")
        self.assertEqual(status, 403, "the owner's")
        status, _ = self.send(admin, f"{base}9999/view-links")
        self.assertEqual(status, 404, "nobody's")
        status, _ = self.send(admin, f"{base}{self.user.id}/view-links", max_uses=5000)
        self.assertEqual(status, 400, "too many uses")
        status, listed = self.get(admin, f"{base}{self.user.id}/view-links")
        self.assertEqual((status, len(listed["links"])), (200, 1), listed)
        link_id = listed["links"][0]["id"]
        status, reply = self.send(admin, f"{base}{self.user.id}/view-links/{link_id}/revoke")
        self.assertEqual(status, 200, reply)
        # An ordinary account is no admin.
        alice = self.sign_in(self.user.id)
        status, _ = self.send(alice, f"{base}{peer.id}/view-links")
        self.assertEqual(status, 403, "a user")

    def test_revoking_everything_revokes_view_links(self) -> None:
        alice = self.sign_in(self.user.id)
        _, made = self.send(alice, "/api/account/view-links")
        viewer, _ = self.open_view(made["view_path"])
        credentials.revoke_all_credentials(self.store, self.user.id, False)
        self.assertFalse(self.signed_in(viewer), "a view outlived revoking everything")
        self.assertEqual(self.open_view(made["view_path"])[1], 400, "the link still opens")
