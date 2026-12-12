"""POST /api/admin/users/{user_id}/copy-from (portal contract capability
user_data_copy, spec AUTH-55..61): one account's data copied to another, every
registered part in one transaction. Go's twin is
server/routes/user_data_test.go."""
from __future__ import annotations

from typing import Any, Callable

from app.core import db, encryption
from app.core.db import Transaction
from app.models import user_data, users
from app.models import portal
from app.models import shortcuts
from app.tests.route_support import RoutesTestCase

PLAYLISTS, SONGS = "test_playlists", "test_songs"


def copy_path(to: int) -> str:
    return f"/api/admin/users/{to}/copy-from"


class UserDataCase(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        # These tests register parts of their own and check the exact list:
        # the app's parts (app/models/video_user_data.py, tested in
        # test_video_user_data) are set aside while they run.
        app_parts = list(user_data._parts)
        user_data._parts.clear()
        self.addCleanup(user_data._parts.extend, app_parts)
        # The app's own buckets: a table for each, as BUCKETS makes at startup.
        buckets = db.BUCKETS
        db.BUCKETS = buckets + (PLAYLISTS, SONGS)
        self.addCleanup(setattr, db, "BUCKETS", buckets)
        connection = self.store.connect()
        try:
            for bucket in (PLAYLISTS, SONGS):
                connection.execute(f'CREATE TABLE IF NOT EXISTS "{bucket}" (key PRIMARY KEY NOT NULL, value BLOB NOT NULL)')
        finally:
            connection.close()
        self.alice = users.create_user(self.store, "Alice", users.ROLE_USER)
        self.bob = users.create_user(self.store, "Bob", users.ROLE_USER)

    def register_parts(self) -> Callable[[], None]:
        """Playlists by the helper, songs by a copy of their own that points
        each one at the copied playlist, and games, not copied. Answers a
        remove that takes all three out again (the test's cleanup does too)."""
        removers = [
            user_data.register_user_data_records("playlists", PLAYLISTS),
            user_data.register_user_data("songs", copy_songs),
            user_data.register_user_data_not_copied("games", "shared with other players"),
        ]
        for remove in removers:
            self.addCleanup(remove)

        def remove_all() -> None:
            for remove in removers:
                remove()

        return remove_all

    def post(self, to: int, cookie: str = "", **body: Any) -> tuple[int, Any]:
        cookie = cookie or self.owner_cookie
        return self.call("POST", copy_path(to), cookie=cookie, body={**body, "csrf_token": self.csrf(cookie)})

    def put_playlist(self, user_id: int, name: str) -> dict[str, Any]:
        with self.store.transaction() as tx:
            number = tx.next_sequence(PLAYLISTS)
            record = {"id": number, "user_id": user_id, "name": name, "songs": ["a", "b"]}
            tx.put(PLAYLISTS, number, record)
        return record

    def playlists_of(self, user_id: int) -> dict[str, dict[str, Any]]:
        return {record["name"]: record for _, record in self.store.all(PLAYLISTS) if record["user_id"] == user_id}

    def songs_of(self, user_id: int) -> list[dict[str, Any]]:
        return [record for _, record in self.store.all(SONGS) if record["user_id"] == user_id]

    def part(self, reply: Any, name: str) -> dict[str, Any]:
        found = [each for each in reply["parts"] if each["name"] == name]
        self.assertEqual(len(found), 1, reply)
        return found[0]


def copy_songs(tx: Transaction, from_user: users.User, to_user: users.User, ids: user_data.IDMap, options: user_data.CopyOptions) -> user_data.PartReport:
    report = user_data.PartReport()
    for _, song in tx.all(SONGS):
        if song["user_id"] != from_user.id:
            continue
        playlist = ids.get("playlists", song["playlist_id"])
        if playlist is None:
            report.skipped += 1
            continue
        made = encryption.url_token(12)
        tx.put(SONGS, made, {"id": made, "user_id": to_user.id, "playlist_id": playlist})
        report.copied += 1
    return report


class Refusals(UserDataCase):
    def test_the_contract_says_what_is_refused(self) -> None:
        other = users.create_user(self.store, "Oli", users.ROLE_ADMIN)
        for to, body, status, code in [
            (self.bob.id, {"from_user_id": self.bob.id}, 400, "invalid"),
            (self.bob.id, {"from_user_id": self.alice.id, "on_name_clash": "replace"}, 400, "invalid"),
            (self.bob.id, {"from_user_id": 9999}, 404, "not_found"),
            (9999, {"from_user_id": self.bob.id}, 404, "not_found"),
            # The owner, here the instance's seat, is never copied to or from.
            (self.bob.id, {"from_user_id": self.owner.id}, 409, "conflict"),
            (self.owner.id, {"from_user_id": self.bob.id}, 409, "conflict"),
        ]:
            status_got, reply = self.post(to, **body)
            self.assertEqual((status_got, reply.get("code")), (status, code), (to, body, reply))
        # Only the owner (or an instance admin) acts on an admin, on either side.
        for to, source in [(self.bob.id, other.id), (other.id, self.bob.id)]:
            status, reply = self.post(to, self.admin_cookie, from_user_id=source)
            self.assertEqual((status, reply.get("code")), (403, "owner_required"), reply)
        self.assertEqual(self.post(self.bob.id, from_user_id=other.id)[0], 200)
        self.assertEqual(self.post(self.bob.id, self.instance_admin_cookie, from_user_id=other.id)[0], 200)
        # An ordinary account is no admin.
        status, reply = self.post(self.bob.id, self.user_cookie, from_user_id=self.alice.id)
        self.assertEqual((status, reply.get("code")), (403, "not_admin"), reply)

    def test_a_service_account_is_never_copied_but_may_copy(self) -> None:
        self.set_config(api_keys_enabled=True)
        credential, _, account = portal.connect_portal(self.store, self.owner.id, portal.DEFAULT_PORTAL_NAME, 24 * 3600)
        status, reply = self.call("POST", copy_path(self.bob.id), key=credential, body={"from_user_id": self.alice.id})
        self.assertEqual(status, 200, reply)
        status, reply = self.call("POST", copy_path(self.bob.id), key=credential, body={"from_user_id": account.id})
        self.assertEqual((status, reply.get("code")), (409, "conflict"), reply)
        status, reply = self.call("POST", copy_path(account.id), key=credential, body={"from_user_id": self.alice.id})
        self.assertEqual((status, reply.get("code")), (409, "conflict"), reply)



class Copying(UserDataCase):
    def test_a_failing_part_leaves_nothing_and_then_it_succeeds_once_removed(self) -> None:
        self.register_parts()
        self.put_playlist(self.alice.id, "Road trip")
        shortcuts.set_shortcuts(self.store, self.alice.id, {"search": "Mod+K"})

        def broken(*_: Any) -> user_data.PartReport:
            raise RuntimeError("broken on purpose")

        remove = user_data.register_user_data("broken", broken)
        self.assertEqual(self.post(self.bob.id, from_user_id=self.alice.id)[0], 500)
        self.assertEqual(self.playlists_of(self.bob.id), {})
        self.assertEqual(users.get_user(self.store, self.bob.id).shortcuts, {})
        remove()
        status, reply = self.post(self.bob.id, from_user_id=self.alice.id)
        self.assertEqual((status, self.part(reply, "playlists")["copied"]), (200, 1), reply)
        self.assertEqual(users.get_user(self.store, self.bob.id).shortcuts, {"search": "Mod+K"})

    def test_every_part_answers_in_registration_order_and_a_later_part_reads_the_id_map(self) -> None:
        self.register_parts()
        road = self.put_playlist(self.alice.id, "Road trip")
        self.store.put(SONGS, "s1", {"id": "s1", "user_id": self.alice.id, "playlist_id": road["id"]})
        status, reply = self.post(self.bob.id, from_user_id=self.alice.id)
        self.assertEqual((status, reply["dry_run"]), (200, False), reply)
        wanted = []
        wanted.append("themes")
        wanted.append("shortcuts")
        wanted += ["playlists", "songs"]
        self.assertEqual([each["name"] for each in reply["parts"]], wanted)
        self.assertEqual(self.part(reply, "playlists")["clashes"], [])
        self.assertEqual(reply["not_copied"], [{"name": "games", "reason": "shared with other players"}])
        # The copied song points at the copied playlist, not at Alice's.
        copied = self.playlists_of(self.bob.id)["Road trip"]
        songs = self.songs_of(self.bob.id)
        self.assertNotEqual(copied["id"], road["id"])
        self.assertEqual((copied["songs"], len(songs), songs[0]["playlist_id"]), (["a", "b"], 1, copied["id"]))
        self.assertEqual((len(self.playlists_of(self.alice.id)), len(self.songs_of(self.alice.id))), (1, 1), "the source changed")

    def test_the_template_parts_come_first_whatever_the_registration_order(self) -> None:
        self.addCleanup(user_data.register_user_data_not_copied("early", "registered first"))
        names = [part.name for part in user_data.all_parts()]
        self.assertEqual(names[-1], "early")
        self.assertEqual(len(names) - 1, len(user_data.template_parts()))

    def test_registering_a_name_twice_raises(self) -> None:
        remove = user_data.register_user_data_not_copied("games", "shared")
        self.addCleanup(remove)
        with self.assertRaises(ValueError):
            user_data.register_user_data_not_copied("games", "again")
        for part in user_data.template_parts():
            with self.assertRaises(ValueError):
                user_data.register_user_data_not_copied(part.name, "again")
        remove()
        user_data.register_user_data_not_copied("games", "after removing")()

    def test_the_three_clash_modes(self) -> None:
        for mode, copied, skipped, names in [
            ("", 2, 0, {"favorites", "Favorites (from Alice)", "Road trip"}),
            ("suffix", 2, 0, {"favorites", "Favorites (from Alice)", "Road trip"}),
            # A part with nothing to merge treats merge as suffix.
            ("merge", 2, 0, {"favorites", "Favorites (from Alice)", "Road trip"}),
            ("skip", 1, 1, {"favorites", "Road trip"}),
        ]:
            with self.subTest(mode=mode):
                remove_parts = self.register_parts()
                for owner, name in [(self.alice.id, "Favorites"), (self.alice.id, "Road trip"), (self.bob.id, "favorites")]:
                    self.put_playlist(owner, name)
                body = {"from_user_id": self.alice.id}
                if mode:
                    body["on_name_clash"] = mode
                status, reply = self.post(self.bob.id, **body)
                got = self.part(reply, "playlists")
                self.assertEqual((status, got["copied"], got["skipped"], got["merged"], got["clashes"]), (200, copied, skipped, 0, ["Favorites"]), reply)
                self.assertEqual(set(self.playlists_of(self.bob.id)), names)
                # Start the next mode clean.
                remove_parts()
                for key, _ in self.store.all(PLAYLISTS):
                    self.store.delete(PLAYLISTS, key)

    def test_a_suffix_is_cut_to_the_limit_and_numbered(self) -> None:
        options = user_data.CopyOptions(from_name="Alice")
        got = options.suffixed_name("x" * 100, 80)
        self.assertEqual((len(got), got.endswith(" (from Alice)")), (80, True))
        taken = {"A (from Alice)"}
        self.assertEqual(options.suffixed_name("A", 80, lambda name: name in taken), "A (from Alice 2)")
        self.assertEqual(options.suffix(), " (from Alice)")

    def test_names_clash_trimmed_and_in_any_case_and_the_list_is_capped(self) -> None:
        self.register_parts()
        for number in range(60):
            self.put_playlist(self.alice.id, f"List {number}")
            self.put_playlist(self.bob.id, f"  LIST {number} ")
        status, reply = self.post(self.bob.id, from_user_id=self.alice.id, on_name_clash="skip")
        got = self.part(reply, "playlists")
        self.assertEqual((status, got["skipped"], got["copied"], len(got["clashes"])), (200, 60, 0, 50), reply)

    def test_a_dry_run_writes_nothing_and_sends_no_event(self) -> None:
        self.register_parts()
        self.put_playlist(self.alice.id, "Road trip")
        status, reply = self.post(self.bob.id, from_user_id=self.alice.id, dry_run=True)
        self.assertEqual((status, reply["dry_run"], self.part(reply, "playlists")["copied"]), (200, True, 1), reply)
        self.assertEqual(self.playlists_of(self.bob.id), {})

    def test_shortcuts_are_copied_only_to_an_account_with_none_of_its_own(self) -> None:
        shortcuts.set_shortcuts(self.store, self.alice.id, {"search": "Mod+K", "save": "Mod+S"})
        shortcuts.set_shortcuts(self.store, self.bob.id, {"save": "Mod+Shift+S"})
        status, reply = self.post(self.bob.id, from_user_id=self.alice.id)
        self.assertEqual((status, self.part(reply, "shortcuts")["skipped"]), (200, 2), reply)
        self.assertEqual(users.get_user(self.store, self.bob.id).shortcuts, {"save": "Mod+Shift+S"})

