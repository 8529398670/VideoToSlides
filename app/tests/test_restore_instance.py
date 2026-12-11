"""Restoring one instance (spec INST-37, INST-38): an export holds one instance
and never secret.key, it comes back while the other instances keep serving, a
busy instance is given up on and left as it was, and a file that is not this
instance's export changes nothing."""
from __future__ import annotations

import io
import json
import tarfile
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from app.core import backup, config, db, encryption, instance_export, instances, restore_instance
from app.models import users
from app.tests.support import new_holder


class RestoreInstanceTestCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        holder, _ = new_holder(self, app_dir=str(self.root / "data"))
        self.cfg = holder.boot()
        self.cfg.app_dir.mkdir(parents=True, exist_ok=True)
        self.manager = instances.Manager.open(self.cfg)
        self.addCleanup(self.manager.close)
        self.north = self.manager.create("North").iid
        self.south = self.manager.create("South").iid
        self.photo = instances.storage_dir(self.cfg.app_dir, self.north) / "photos" / "a.txt"
        self.photo.parent.mkdir(parents=True)
        self.photo.write_text("original")

    def store(self, iid: str, cfg: config.Config | None = None) -> db.Store:
        cfg = cfg or self.cfg
        return db.open_store(instances.database_path(cfg.app_dir, iid), instances.root(cfg.secret_key, iid), cfg.encrypt_at_rest)

    def names(self, iid: str, cfg: config.Config | None = None) -> list[str]:
        return [user.display_name for user in users.list_users(self.store(iid, cfg)) if user.kind != users.KIND_OWNER]

    def export(self, iid: str, include_key: bool = False, name: str = "") -> Path:
        path = self.root / (name or f"instance-{iid}.tar.gz")
        instance_export.write_file(self.manager, self.cfg, iid, path, include_key)
        return path

    def members(self, path: Path) -> set[str]:
        with tarfile.open(path, "r:gz") as archive:
            return set(archive.getnames())


class ExportTest(RestoreInstanceTestCase):
    def test_holds_one_instance_and_never_secret_key(self) -> None:
        plain = self.export(self.north)
        names = self.members(plain)
        self.assertLessEqual({"manifest.json", "instance.json", "app.db", "storage/photos/a.txt"}, names)
        self.assertFalse({"secret.key", "instance.key", "control.db", "config.yaml"} & names)
        with tarfile.open(plain, "r:gz") as archive:
            manifest = json.load(archive.extractfile("manifest.json"))  # type: ignore[arg-type]
            row = json.load(archive.extractfile("instance.json"))  # type: ignore[arg-type]
        self.assertEqual(manifest["instance"], self.north)
        self.assertNotIn("instances", manifest)
        self.assertEqual(manifest["format"], backup.FORMAT_VERSION)
        self.assertFalse(manifest["contains_key"])
        self.assertEqual(manifest["key_fingerprint"], encryption.key_fingerprint(self.cfg.secret_key))
        self.assertEqual((row["iid"], row["name"], row["status"]), (self.north, "North", "active"))

    def test_the_instance_key_only_on_request_and_never_the_container_key(self) -> None:
        keyed = self.export(self.north, include_key=True)
        self.assertIn("instance.key", self.members(keyed))
        self.assertNotIn("secret.key", self.members(keyed))
        with tarfile.open(keyed, "r:gz") as archive:
            packed = archive.extractfile("instance.key").read().decode().strip()  # type: ignore[union-attr]
        self.assertEqual(packed, instances.root(self.cfg.secret_key, self.north))
        self.assertNotEqual(packed, self.cfg.secret_key)

    def test_writes_to_a_stream_that_cannot_seek(self) -> None:
        class Pipe(io.RawIOBase):
            def __init__(self) -> None:
                self.chunks: list[bytes] = []

            def writable(self) -> bool:
                return True

            def write(self, data) -> int:  # type: ignore[no-untyped-def]
                self.chunks.append(bytes(data))
                return len(data)

        pipe = Pipe()
        instance_export.write(self.manager, self.cfg, self.north, pipe)  # type: ignore[arg-type]
        with tarfile.open(fileobj=io.BytesIO(b"".join(pipe.chunks)), mode="r:gz") as archive:
            self.assertIn("app.db", archive.getnames())

    def test_unknown_and_purged_instances_write_nothing(self) -> None:
        sink = io.BytesIO()
        with self.assertRaises(instances.Unknown):
            instance_export.write(self.manager, self.cfg, "AAAAAAAAAAAA", sink)
        self.manager.archive(self.south)
        self.manager.purge_archived(datetime(2999, 1, 1, tzinfo=timezone.utc), 0)
        with self.assertRaises(instances.Purged):
            instance_export.write(self.manager, self.cfg, self.south, sink)
        self.assertEqual(sink.getvalue(), b"")


class RestoreTest(RestoreInstanceTestCase):
    def test_an_instance_comes_back_while_the_others_keep_serving(self) -> None:
        users.create_user(self.store(self.north), "Before", users.ROLE_USER)
        exported = self.export(self.north)
        users.create_user(self.store(self.north), "After", users.ROLE_USER)
        self.photo.write_text("changed")

        # South stays borrowed throughout, as a request in flight would hold it.
        south_store, south_release = self.manager.acquire(self.south)
        self.addCleanup(south_release)
        users.create_user(south_store, "Southerner", users.ROLE_USER)

        result = restore_instance.restore(self.manager, self.cfg, str(exported), iid=self.north)
        self.assertFalse(result.rekeyed)
        self.assertEqual(self.names(self.north), ["Before"])
        self.assertEqual(self.photo.read_text(), "original")
        self.assertEqual((result.saved / "storage" / "photos" / "a.txt").read_text(), "changed")
        self.assertTrue((result.saved / "app.db").is_file())
        self.assertFalse(instances.valid_iid(result.saved.name), "the folder set aside is shaped like an instance")
        self.assertEqual(self.manager.get(self.north).status, instances.STATUS_ACTIVE)
        self.assertEqual(self.names(self.south), ["Southerner"])
        with self.manager.borrow(self.north) as store:
            self.assertEqual([user.display_name for user in users.list_users(store) if user.kind != users.KIND_OWNER], ["Before"])

    def test_keeps_the_registry_row_and_the_log_as_they_are_now(self) -> None:
        exported = self.export(self.north)
        self.manager.rename(self.north, "Renamed since")
        log = instances.instance_dir(self.cfg.app_dir, self.north) / "logs"
        log.mkdir()
        (log / "2026-11-01.jsonl").write_text("after the export\n")
        restore_instance.restore(self.manager, self.cfg, str(exported))
        self.assertEqual(self.manager.refresh(self.north).name, "Renamed since")
        self.assertEqual((log / "2026-11-01.jsonl").read_text(), "after the export\n")

    def test_waits_for_a_request_already_inside_and_then_restores(self) -> None:
        users.create_user(self.store(self.north), "Before", users.ROLE_USER)
        exported = self.export(self.north)
        users.create_user(self.store(self.north), "After", users.ROLE_USER)
        _, release = self.manager.acquire(self.north)
        threading.Timer(0.3, release).start()
        started = time.monotonic()
        restore_instance.restore(self.manager, self.cfg, str(exported))
        self.assertGreaterEqual(time.monotonic() - started, 0.25)
        self.assertEqual(self.names(self.north), ["Before"])

    def test_gives_up_on_a_busy_instance_and_leaves_it_as_it_was(self) -> None:
        exported = self.export(self.north)
        users.create_user(self.store(self.north), "Kept", users.ROLE_USER)
        _, release = self.manager.acquire(self.north)  # still borrowed, as a long request would hold it
        self.addCleanup(release)
        with mock.patch.object(restore_instance, "OFFLINE_WAIT_SECONDS", 0.1):
            with self.assertRaises(instances.Busy):
                restore_instance.restore(self.manager, self.cfg, str(exported))
        self.assertEqual(self.manager.refresh(self.north).status, instances.STATUS_ACTIVE)
        self.assertEqual(self.names(self.north), ["Kept"])
        self.assertEqual(self.photo.read_text(), "original")
        self.assertEqual([entry.name for entry in (self.cfg.app_dir / "instances").iterdir() if "before-restore" in entry.name], [])

    def test_an_instance_being_restored_opens_for_nobody(self) -> None:
        back = self.manager.take_offline(self.north, 1)
        with self.assertRaises(instances.Offline):
            self.manager.acquire(self.north)
        with self.assertRaises(instances.Offline):
            self.manager.take_offline(self.north, 1)
        back()
        _, release = self.manager.acquire(self.north)
        release()

    def test_refuses_a_file_that_is_not_this_instances_export(self) -> None:
        exported = self.export(self.north)
        with self.assertRaisesRegex(restore_instance.RestoreError, "holds instance"):
            restore_instance.restore(self.manager, self.cfg, str(exported), iid=self.south)
        whole = backup.create(self.manager, self.cfg)
        with self.assertRaises(restore_instance.RestoreError):  # control.db is not an entry an export holds
            restore_instance.restore(self.manager, self.cfg, str(whole.path))
        for name in ("storage/../../x", "../x", "/tmp/x", "stranger", "control.db"):
            with self.subTest(name):
                member = tarfile.TarInfo(name)
                member.size = 1
                path = self.root / "escaping.tar.gz"
                with tarfile.open(path, "w:gz") as archive:
                    archive.addfile(member, io.BytesIO(b"x"))
                with self.assertRaisesRegex(restore_instance.RestoreError, "never contains"):
                    restore_instance.restore(self.manager, self.cfg, str(path))
        link = tarfile.TarInfo("storage/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        path = self.root / "link.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            archive.addfile(link)
        with self.assertRaises(restore_instance.RestoreError):
            restore_instance.restore(self.manager, self.cfg, str(path))
        text = self.root / "plain.txt"
        text.write_text("hello")
        with self.assertRaises(restore_instance.RestoreError):
            restore_instance.restore(self.manager, self.cfg, str(text))

        self.manager.archive(self.north)
        with self.assertRaisesRegex(restore_instance.RestoreError, "archived"):
            restore_instance.restore(self.manager, self.cfg, str(exported))

        self.assertEqual([entry.name for entry in (self.cfg.app_dir / "instances").iterdir() if "before-restore" in entry.name], [])
        self.assertEqual([entry.name for entry in self.cfg.app_dir.iterdir() if entry.name.startswith(".restore-instance-")], [])

    def test_an_instance_this_container_does_not_have(self) -> None:
        exported = self.export(self.north)
        other_root = Path(tempfile.mkdtemp(dir=self.root))
        holder, _ = new_holder(self, app_dir=str(other_root / "data"))
        cfg = replace(holder.boot(), secret_key=self.cfg.secret_key)
        cfg.app_dir.mkdir(parents=True, exist_ok=True)
        elsewhere = instances.Manager.open(cfg)
        self.addCleanup(elsewhere.close)
        with self.assertRaisesRegex(restore_instance.RestoreError, "no instance"):
            restore_instance.restore(elsewhere, cfg, str(exported))

    def test_a_different_encrypt_at_rest_is_refused_before_anything_changes(self) -> None:
        exported = self.export(self.north)
        plain = replace(self.cfg, encrypt_at_rest=False)
        with self.assertRaisesRegex(restore_instance.RestoreError, "encrypt_at_rest"):
            restore_instance.restore(self.manager, plain, str(exported))


class AnotherKeyTest(RestoreInstanceTestCase):
    """An export made before a key rotation, or on another container."""

    def setUp(self) -> None:
        super().setUp()
        users.create_user(self.store(self.north), "Before", users.ROLE_USER)
        self.old_key = self.cfg.secret_key
        self.plain = self.export(self.north, name="plain.tar.gz")
        self.keyed = self.export(self.north, include_key=True, name="keyed.tar.gz")
        self.current = replace(self.cfg, secret_key=encryption.generate_key_hex())

    def test_needs_the_key_it_was_made_under(self) -> None:
        with self.assertRaisesRegex(restore_instance.RestoreError, "different key"):
            restore_instance.restore(self.manager, self.current, str(self.plain))
        wrong = self.root / "wrong.key"
        wrong.write_text(encryption.generate_key_hex() + "\n")
        with self.assertRaisesRegex(restore_instance.RestoreError, "not the key"):
            restore_instance.restore(self.manager, self.current, str(self.plain), key_file=str(wrong))
        self.assertEqual(self.names(self.north), ["Before"])
        self.assertEqual([entry.name for entry in (self.cfg.app_dir / "instances").iterdir() if "before-restore" in entry.name], [])

    def test_a_retired_key_moves_it_onto_the_current_one(self) -> None:
        retired = self.root / "secret.key.retired"
        retired.write_text(self.old_key + "\n")
        result = restore_instance.restore(self.manager, self.current, str(self.plain), key_file=str(retired))
        self.assertTrue(result.rekeyed)
        self.assertEqual(self.names(self.north, self.current), ["Before"])

    def test_the_packed_instance_key_is_enough(self) -> None:
        result = restore_instance.restore(self.manager, self.current, str(self.keyed))
        self.assertTrue(result.rekeyed)
        self.assertEqual(self.names(self.north, self.current), ["Before"])

    def test_a_packed_key_that_does_not_open_the_database_is_refused(self) -> None:
        bad = self.root / "bad.tar.gz"
        with tarfile.open(self.keyed, "r:gz") as source, tarfile.open(bad, "w:gz") as target:
            for member in source:
                body = source.extractfile(member)
                if member.name == "instance.key":
                    raw = (encryption.generate_key_hex() + "\n").encode()
                    member.size = len(raw)
                    body = io.BytesIO(raw)
                target.addfile(member, body)
        with self.assertRaisesRegex(restore_instance.RestoreError, "does not open its database"):
            restore_instance.restore(self.manager, self.current, str(bad))
        self.assertEqual(self.names(self.north), ["Before"])


if __name__ == "__main__":
    unittest.main()
