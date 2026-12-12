"""Mirrors (portal contract capability user_data_mirror, spec AUTH-69..76): one
account's records kept copied into another's. The test parts are the copy
tests' (UserDataCase.register_parts): playlists mirror through the helper,
songs have a copy and no mirror, games are not copied. Go's twin is
server/routes/mirrors_test.go."""
from __future__ import annotations

from typing import Any

from app.models import credentials, mirrors, users
from app.tests.test_user_data import PLAYLISTS, UserDataCase


class MirrorCase(UserDataCase):
    def admin_post(self, path: str, cookie: str = "", **body: Any) -> tuple[int, Any]:
        cookie = cookie or self.owner_cookie
        return self.call("POST", path, cookie=cookie, body={**body, "csrf_token": self.csrf(cookie)})

    def make_mirror(self, **body: Any) -> dict[str, Any]:
        status, reply = self.admin_post("/api/admin/mirrors", **body)
        self.assertEqual(status, 200, (body, reply))
        return reply["mirror"]

    def sync_now(self, mirror: dict[str, Any]) -> dict[str, Any]:
        status, reply = self.admin_post(f"/api/admin/mirrors/{mirror['id']}/sync")
        self.assertEqual(status, 200, reply)
        return self.mirror_part(reply["mirror"], "playlists")

    def mirror_part(self, mirror: dict[str, Any], name: str) -> dict[str, Any]:
        found = [each for each in mirror["last_report"] if each["name"] == name]
        self.assertEqual(len(found), 1, mirror)
        return found[0]

    def save_playlist(self, playlist: dict[str, Any]) -> None:
        self.store.put(PLAYLISTS, playlist["id"], playlist)

    def drop_playlist(self, playlist: dict[str, Any]) -> None:
        self.store.delete(PLAYLISTS, playlist["id"])


class Mirrors(MirrorCase):
    def test_a_one_way_mirror_keeps_the_copies_current(self) -> None:
        self.register_parts()
        road = self.put_playlist(self.alice.id, "Road trip")
        self.put_playlist(self.bob.id, "Road trip")

        mirror = self.make_mirror(from_user_id=self.alice.id, to_user_id=self.bob.id)
        self.assertEqual(self.mirror_part(mirror, "playlists")["copied"], 1, mirror)
        not_mirrored = {each["name"] for each in mirror["not_mirrored"]}
        self.assertTrue({"songs", "games"} <= not_mirrored and "playlists" not in not_mirrored, not_mirrored)
        copy = self.playlists_of(self.bob.id).get("Road trip (from Alice)")
        self.assertIsNotNone(copy, self.playlists_of(self.bob.id))
        self.assertEqual(len(copy["songs"]), 2)

        # Nothing changed, nothing to do.
        got = self.sync_now(mirror)
        self.assertEqual((got["copied"], got["updated"]), (0, 0), got)
        # A change follows, keeping the copy's own name.
        road["songs"] = ["a", "b", "c"]
        self.save_playlist(road)
        self.assertEqual(self.sync_now(mirror)["updated"], 1)
        copy = self.playlists_of(self.bob.id).get("Road trip (from Alice)")
        self.assertEqual(len(copy["songs"]), 3, self.playlists_of(self.bob.id))
        # So does a new name.
        road["name"] = "Holiday"
        self.save_playlist(road)
        self.sync_now(mirror)
        self.assertIn("Holiday", self.playlists_of(self.bob.id))
        # One-way, Bob's own change to the copy goes nowhere.
        copy = self.playlists_of(self.bob.id)["Holiday"]
        copy["songs"] = ["z"]
        self.save_playlist(copy)
        self.sync_now(mirror)
        self.assertEqual((len(road["songs"]), len(self.playlists_of(self.alice.id)["Holiday"]["songs"])), (3, 3), "one-way went back")
        # A delete follows.
        self.drop_playlist(road)
        self.assertEqual(self.sync_now(mirror)["deleted"], 1)
        self.assertNotIn("Holiday", self.playlists_of(self.bob.id), "the copy outlived its record")
        # A copy Bob deletes stays deleted.
        walk = self.put_playlist(self.alice.id, "Walk")
        self.sync_now(mirror)
        self.drop_playlist(self.playlists_of(self.bob.id)["Walk"])
        walk["songs"] = ["x"]
        self.save_playlist(walk)
        self.assertEqual(self.sync_now(mirror)["copied"], 0)
        self.assertNotIn("Walk", self.playlists_of(self.bob.id), "a deleted copy came back")

    def test_a_two_way_mirror_goes_both_ways(self) -> None:
        self.register_parts()
        self.put_playlist(self.alice.id, "Alice's")
        self.put_playlist(self.bob.id, "Bob's")
        mirror = self.make_mirror(from_user_id=self.alice.id, to_user_id=self.bob.id, two_way=True)
        self.assertEqual(self.mirror_part(mirror, "playlists")["copied"], 2, mirror)
        self.assertEqual((len(self.playlists_of(self.alice.id)), len(self.playlists_of(self.bob.id))), (2, 2), "not both ways")

        # Bob's change to Alice's record goes back to her.
        mine = self.playlists_of(self.bob.id)["Alice's"]
        mine["songs"] = ["from bob"]
        self.save_playlist(mine)
        self.assertEqual(self.sync_now(mirror)["updated"], 1)
        self.assertEqual(self.playlists_of(self.alice.id)["Alice's"]["songs"], ["from bob"])

        # Both change: a conflict, and with no updated_at the source wins.
        hers, his = self.playlists_of(self.alice.id)["Bob's"], self.playlists_of(self.bob.id)["Bob's"]
        hers["songs"], his["songs"] = ["hers"], ["his"]
        self.save_playlist(hers)
        self.save_playlist(his)
        self.assertEqual(self.sync_now(mirror)["conflicts"], 1)
        self.assertEqual(self.playlists_of(self.bob.id)["Bob's"]["songs"][0], "hers")

        # A delete on either side deletes the other.
        self.drop_playlist(self.playlists_of(self.bob.id)["Alice's"])
        self.assertEqual(self.sync_now(mirror)["deleted"], 1)
        self.assertNotIn("Alice's", self.playlists_of(self.alice.id), "two-way delete did not go back")

    def test_mirrors_do_not_chain(self) -> None:
        self.register_parts()
        cat = users.create_user(self.store, "Cat", users.ROLE_USER)
        self.put_playlist(self.alice.id, "Alice's")
        self.put_playlist(self.bob.id, "Bob's")
        self.make_mirror(from_user_id=self.alice.id, to_user_id=self.bob.id)
        self.make_mirror(from_user_id=self.bob.id, to_user_id=cat.id)
        got = self.playlists_of(cat.id)
        self.assertEqual(list(got), ["Bob's"], f"Cat has {got}")
        # Gathering both into one account is two mirrors.
        self.make_mirror(from_user_id=self.alice.id, to_user_id=cat.id)
        self.assertEqual(len(self.playlists_of(cat.id)), 2)

    def test_mirrors_refuse_what_a_copy_refuses(self) -> None:
        other = users.create_user(self.store, "Oli", users.ROLE_ADMIN)
        for body, status, code in [
            ({"from_user_id": self.bob.id, "to_user_id": self.bob.id}, 400, "invalid"),
            ({"from_user_id": self.bob.id, "to_user_id": self.alice.id, "on_name_clash": "replace"}, 400, "invalid"),
            ({"from_user_id": 9999, "to_user_id": self.bob.id}, 404, "not_found"),
            ({"from_user_id": self.owner.id, "to_user_id": self.bob.id}, 409, "conflict"),
        ]:
            got, reply = self.admin_post("/api/admin/mirrors", **body)
            self.assertEqual((got, reply.get("code")), (status, code), (body, reply))
        self.make_mirror(from_user_id=self.bob.id, to_user_id=self.alice.id)
        status, reply = self.admin_post("/api/admin/mirrors", from_user_id=self.alice.id, to_user_id=self.bob.id)
        self.assertEqual(status, 409, f"the same pair: {reply}")
        status, reply = self.admin_post("/api/admin/mirrors", self.admin_cookie, from_user_id=other.id, to_user_id=self.bob.id)
        self.assertEqual((status, reply.get("code")), (403, "owner_required"), f"another admin: {reply}")
        self.assertEqual(self.call("GET", "/api/admin/mirrors", cookie=self.user_cookie)[0], 403, "a user")
        self.assertEqual(self.admin_post("/api/admin/mirrors/9999/sync")[0], 404, "no mirror")

    def test_ending_a_mirror_keeps_or_removes_the_copies(self) -> None:
        self.register_parts()
        self.put_playlist(self.alice.id, "Road trip")
        self.put_playlist(self.bob.id, "Bob's own")
        mirror = self.make_mirror(from_user_id=self.alice.id, to_user_id=self.bob.id)
        path = f"/api/admin/mirrors/{mirror['id']}/delete"
        status, reply = self.admin_post(path)
        self.assertEqual((status, reply["removed"]), (200, 0), reply)
        self.assertEqual(len(self.playlists_of(self.bob.id)), 2, "the copies went with the mirror")
        self.assertEqual(self.admin_post(path)[0], 404, "twice")

        self.drop_playlist(self.playlists_of(self.bob.id)["Road trip"])
        mirror = self.make_mirror(from_user_id=self.alice.id, to_user_id=self.bob.id)
        path = f"/api/admin/mirrors/{mirror['id']}/delete"
        status, reply = self.admin_post(path, remove_copies=True)
        self.assertEqual((status, reply["removed"]), (200, 1), reply)
        self.assertEqual(list(self.playlists_of(self.bob.id)), ["Bob's own"])
        self.assertEqual(len(self.playlists_of(self.alice.id)), 1, "the original went too")

    def test_the_mirrors_job_syncs_every_mirror(self) -> None:
        self.register_parts()
        self.make_mirror(from_user_id=self.alice.id, to_user_id=self.bob.id)
        self.put_playlist(self.alice.id, "Later")
        self.assertEqual(mirrors.sync_all_mirrors(self.store), (1, ""))
        self.assertIn("Later", self.playlists_of(self.bob.id), "not synced")
        # Deleting an account ends its mirrors and leaves the copies.
        credentials.delete_user(self.store, self.alice.id, None)
        self.assertEqual(mirrors.list_mirrors(self.store), [])
        self.assertIn("Later", self.playlists_of(self.bob.id))
