"""Backups: one comes back whole -- control.db and every instance -- leaves the
key out unless asked, is refused rather than half-restored when the key or the
file is wrong, and a restore keeps what it replaced. A backup from before
instances (format 1) still comes back, where such a server kept its files."""
from __future__ import annotations

import io
import json
import os
import sqlite3
import tarfile
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from app.core import backup, config, db, encryption, instances, server_lock
from app.models import users
from app.models import two_factor
from app.tests.support import new_holder


class BackupTestCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        holder, _ = new_holder(self, app_dir=str(self.root / "data"))
        self.cfg = replace(holder.boot(), backups=replace(holder.boot().backups, enabled=True, keep=2))
        self.cfg.app_dir.mkdir(parents=True, exist_ok=True)
        self.manager = instances.Manager.open(self.cfg)
        self.addCleanup(self.manager.close)
        self.iid = self.manager.create("North").iid
        self.other = self.manager.create("South").iid
        self.storage = instances.storage_dir(self.cfg.app_dir, self.iid)
        (self.storage / "photos").mkdir(parents=True)
        (self.storage / "photos" / "a.txt").write_text("original")
        self.store = self.open_instance(self.cfg, self.iid)

    def open_instance(self, cfg: config.Config, iid: str) -> db.Store:
        return db.open_store(instances.database_path(cfg.app_dir, iid), instances.root(cfg.secret_key, iid), cfg.encrypt_at_rest)

    def names(self, cfg: config.Config | None = None, iid: str | None = None) -> list[str]:
        cfg = cfg or self.cfg
        return [user.display_name for user in users.list_users(self.open_instance(cfg, iid or self.iid)) if user.kind != users.KIND_OWNER]

    def members(self, path: Path) -> set[str]:
        with tarfile.open(path, "r:gz") as archive:
            return set(archive.getnames())

    def write_tar(self, name: str, members: list[tarfile.TarInfo]) -> Path:
        path = self.root / name
        with tarfile.open(path, "w:gz") as archive:
            for member in members:
                archive.addfile(member, io.BytesIO(b"x" * member.size))
        return path


class CreateTest(BackupTestCase):
    def test_leaves_the_key_out_unless_asked(self) -> None:
        plain = backup.create(self.manager, self.cfg)
        names = self.members(plain.path)
        self.assertLessEqual({
            "manifest.json", "control.db", "config.yaml",
            f"instances/{self.iid}/app.db", f"instances/{self.other}/app.db",
            f"instances/{self.iid}/storage/photos/a.txt",
        }, names)
        self.assertNotIn("secret.key", names)
        self.assertNotIn("app.db", names)
        self.assertFalse(plain.manifest.contains_key)
        self.assertEqual(plain.manifest.format, 2)
        self.assertEqual(sorted(plain.manifest.instances), sorted([self.iid, self.other]))
        self.assertEqual(plain.manifest.key_fingerprint, encryption.key_fingerprint(self.cfg.secret_key))
        self.assertNotIn(plain.manifest.key_fingerprint, self.cfg.secret_key)
        self.assertEqual(plain.path.stat().st_mode & 0o777, 0o600)

        keyed = backup.create(self.manager, self.cfg, out=str(self.root / "with-key.tar.gz"), include_key=True)
        self.assertIn("secret.key", self.members(keyed.path))
        self.assertTrue(keyed.manifest.contains_key)

    def test_the_manifest_lists_every_instance_that_still_has_files(self) -> None:
        self.manager.archive(self.other)
        made = backup.create(self.manager, self.cfg)
        self.assertEqual(sorted(made.manifest.instances), sorted([self.iid, self.other]), "an archived instance keeps its files, so its backup")
        with tarfile.open(made.path, "r:gz") as archive:
            raw = json.load(archive.extractfile("manifest.json"))  # type: ignore[arg-type]
        self.assertEqual(raw["instances"], made.manifest.instances)
        self.assertEqual(raw["format"], backup.FORMAT_VERSION)

    def test_sees_writes_still_in_the_wal(self) -> None:
        """Copying app.db by hand would miss these. The connection stays open
        so nothing checkpoints them into the main file first."""
        keeper = self.store.connect()
        self.addCleanup(keeper.close)
        keeper.execute("SELECT count(*) FROM users").fetchone()  # connect() alone opens nothing
        users.create_user(self.store, "In the wal", users.ROLE_USER)
        wal = instances.database_path(self.cfg.app_dir, self.iid).with_name("app.db-wal")
        self.assertGreater(wal.stat().st_size, 0)
        made = backup.create(self.manager, self.cfg)
        keeper.close()
        self.store = None  # type: ignore[assignment]
        backup.restore(self.cfg, str(made.path))
        self.assertEqual(self.names(), ["In the wal"])


class RestoreTest(BackupTestCase):
    def test_brings_the_data_back_and_keeps_what_it_replaced(self) -> None:
        users.create_user(self.store, "Before", users.ROLE_USER)
        made = backup.create(self.manager, self.cfg)
        users.create_user(self.store, "After", users.ROLE_USER)
        users.create_user(self.open_instance(self.cfg, self.other), "Southerner", users.ROLE_USER)
        (self.storage / "photos" / "a.txt").write_text("changed")

        result = backup.restore(self.cfg, str(made.path))
        self.assertFalse(result.rekeyed)
        self.assertEqual(self.names(), ["Before"])
        self.assertEqual(self.names(iid=self.other), [], "the other instance was not put back too")
        self.assertEqual((self.storage / "photos" / "a.txt").read_text(), "original")
        self.assertEqual((result.saved_instances / self.iid / "storage" / "photos" / "a.txt").read_text(), "changed")
        self.assertTrue(result.saved_database.is_file())
        self.assertEqual(result.saved_database.name.split(".before-restore-")[0], "control.db")
        self.assertTrue(result.saved_config.is_file())
        # What came back is a working registry: a fresh manager reads it.
        again = instances.Manager.open(self.cfg)
        self.addCleanup(again.close)
        self.assertEqual(sorted(row.iid for row in again.active()), sorted([self.iid, self.other]))

    def test_each_instances_log_stays_where_it_was(self) -> None:
        """A backup holds no logs, so the restore carries each instance's log
        from the folder it set aside into the instance put back."""
        logs_dir = instances.instance_dir(self.cfg.app_dir, self.iid) / config.LOGS_DIR_NAME
        logs_dir.mkdir(parents=True)
        (logs_dir / "2026-11-01.jsonl").write_text("one line\n")
        made = backup.create(self.manager, self.cfg)
        result = backup.restore(self.cfg, str(made.path))
        self.assertEqual((logs_dir / "2026-11-01.jsonl").read_text(), "one line\n")
        self.assertFalse((result.saved_instances / self.iid / config.LOGS_DIR_NAME).exists())

    def test_refused_while_a_server_runs(self) -> None:
        made = backup.create(self.manager, self.cfg)
        path = self.cfg.app_dir / config.SERVER_LOCK_NAME
        lock = server_lock.acquire(path)
        self.addCleanup(lock.release)
        self.assertTrue(server_lock.held(path))
        with self.assertRaises(backup.ServerRunningError):
            backup.restore(self.cfg, str(made.path))

    def test_refuses_the_wrong_key_before_touching_anything(self) -> None:
        users.create_user(self.store, "Kept", users.ROLE_USER)
        made = backup.create(self.manager, self.cfg)
        other = replace(self.cfg, secret_key=encryption.generate_key_hex())
        with self.assertRaisesRegex(backup.BackupError, "different key"):
            backup.restore(other, str(made.path))
        wrong = self.root / "wrong.key"
        wrong.write_text(encryption.generate_key_hex() + "\n")
        with self.assertRaisesRegex(backup.BackupError, "not the key"):
            backup.restore(other, str(made.path), key_file=str(wrong))
        self.assertEqual(self.names(), ["Kept"])
        left = [name for name in os.listdir(self.cfg.app_dir) if "before-restore" in name or name.startswith(".restore-")]
        self.assertEqual(left, [])

    def test_refuses_one_instances_export_and_names_the_right_command(self) -> None:
        staging = self.root / "staging"
        staging.mkdir()
        (staging / "manifest.json").write_text(json.dumps({"format": 2, "instance": self.iid}))
        with self.assertRaisesRegex(backup.BackupError, "restore-instance"):
            backup._read_manifest(staging)

    def test_a_manifest_that_names_something_else_is_refused(self) -> None:
        made = backup.create(self.manager, self.cfg)
        staging = self.root / "unpacked"
        with tarfile.open(made.path, "r:gz") as archive:
            archive.extractall(staging, filter="data")
        raw = json.loads((staging / "manifest.json").read_text())
        raw["instances"] = ["../escape-me!"]
        (staging / "manifest.json").write_text(json.dumps(raw))
        with self.assertRaisesRegex(backup.BackupError, "cannot be one"):
            backup._read_manifest(staging)
        raw["instances"] = ["AAAAAAAAAAAA"]
        (staging / "manifest.json").write_text(json.dumps(raw))
        with self.assertRaisesRegex(backup.BackupError, "does not hold its database"):
            backup._read_manifest(staging)

    def test_moves_an_old_backup_onto_the_current_key(self) -> None:
        """Two-factor secret included, so secret.key itself never changes.
        Each instance moves from its old root to its new one."""
        user = users.create_user(self.store, "Second factor", users.ROLE_USER)
        secret = two_factor.start_setup(self.store, user.id)
        made = backup.create(self.manager, self.cfg)
        old_key = self.root / "secret.key.retired"
        old_key.write_text(self.cfg.secret_key + "\n")

        current = replace(self.cfg, secret_key=encryption.generate_key_hex())
        result = backup.restore(current, str(made.path), key_file=str(old_key))
        self.assertTrue(result.rekeyed)
        store = self.open_instance(current, self.iid)
        record = store.get(db.BUCKET_USERS, user.id)
        self.assertEqual(encryption.xchacha_decrypt_string(encryption.subkey(store.root, encryption.PURPOSE_TOTP), record["totp_pending"]), secret)
        self.assertEqual(self.names(current, self.other), [])
        control = db.open_store(instances.control_path(current.app_dir), current.secret_key, True)
        self.assertEqual(len(control.all(db.BUCKET_INSTANCES)), 2)

    def without_bucket(self, made: Path, bucket: str) -> Path:
        """A backup as code from before bucket existed made it: every database
        with that table gone, as the Python template's every backup would be
        once a new bucket is added."""
        unpacked = self.root / "unpacked"
        with tarfile.open(made, "r:gz") as archive:
            archive.extractall(unpacked, filter="data")
        for path in (unpacked / backup.CONTROL_NAME, unpacked / "instances" / self.iid / backup.DATABASE_NAME, unpacked / "instances" / self.other / backup.DATABASE_NAME):
            connection = sqlite3.connect(path)
            connection.execute(f'DROP TABLE "{bucket}"')
            connection.commit()
            connection.close()
        older = self.root / "older.tar.gz"
        with tarfile.open(older, "w:gz") as archive:
            for name in sorted(os.listdir(unpacked)):
                archive.add(unpacked / name, arcname=name)
        return older

    def test_brings_back_a_backup_from_before_a_bucket_existed(self) -> None:
        users.create_user(self.store, "Older", users.ROLE_USER)
        older = self.without_bucket(backup.create(self.manager, self.cfg).path, db.BUCKET_JOB_RUNS)
        users.create_user(self.store, "Newer", users.ROLE_USER)
        result = backup.restore(self.cfg, str(older))
        self.assertFalse(result.rekeyed)
        self.assertEqual(self.names(), ["Older"])
        self.assertEqual(self.open_instance(self.cfg, self.iid).all(db.BUCKET_JOB_RUNS), [])

    def test_moves_such_a_backup_onto_the_current_key_too(self) -> None:
        users.create_user(self.store, "Older", users.ROLE_USER)
        older = self.without_bucket(backup.create(self.manager, self.cfg).path, db.BUCKET_JOB_RUNS)
        old_key = self.root / "secret.key.retired"
        old_key.write_text(self.cfg.secret_key + "\n")
        current = replace(self.cfg, secret_key=encryption.generate_key_hex())
        result = backup.restore(current, str(older), key_file=str(old_key))
        self.assertTrue(result.rekeyed)
        self.assertEqual(self.names(current), ["Older"])

    def test_a_missing_bucket_does_not_excuse_the_ones_present(self) -> None:
        users.create_user(self.store, "Older", users.ROLE_USER)
        self.without_bucket(backup.create(self.manager, self.cfg).path, db.BUCKET_JOB_RUNS)
        with self.assertRaises(db.DecodeError):
            db.check_file(self.root / "unpacked" / "instances" / self.iid / backup.DATABASE_NAME, encryption.generate_key_hex(), True)

    def test_uses_a_key_packed_in_the_backup(self) -> None:
        users.create_user(self.store, "Packed", users.ROLE_USER)
        made = backup.create(self.manager, self.cfg, include_key=True)
        current = replace(self.cfg, secret_key=encryption.generate_key_hex())
        backup.restore(current, str(made.path))
        self.assertEqual(self.names(current), ["Packed"])

    def test_refuses_entries_a_backup_never_holds(self) -> None:
        cases = {
            "parent": "../evil", "nested": "storage/../../evil", "absolute": "/tmp/evil", "stranger": "something-else",
            "instance-escape": "instances/../evil", "instance-name": "instances/not-an-id/app.db",
            "instance-file": f"instances/{self.iid}/evil", "instance-deep": f"instances/{self.iid}/app.db/x",
        }
        for label, name in cases.items():
            with self.subTest(label):
                member = tarfile.TarInfo(name)
                member.size = 1
                with self.assertRaises(backup.BackupError):
                    backup.restore(self.cfg, str(self.write_tar(f"{label}.tar.gz", [member])))
        link = tarfile.TarInfo("storage/link")
        link.type = tarfile.SYMTYPE
        link.linkname = "/etc/passwd"
        with self.assertRaises(backup.BackupError):
            backup.restore(self.cfg, str(self.write_tar("symlink.tar.gz", [link])))
        text = self.root / "plain.txt"
        text.write_text("hello")
        with self.assertRaises(backup.BackupError):
            backup.restore(self.cfg, str(text))

    def test_refuses_a_newer_format(self) -> None:
        staging = self.root / "staging"
        staging.mkdir()
        (staging / "manifest.json").write_text(f'{{"format": {backup.FORMAT_VERSION + 1}}}')
        with self.assertRaisesRegex(backup.BackupError, "format"):
            backup._read_manifest(staging)

    def test_refuses_a_newer_schema(self) -> None:
        staging = self.root / "staging"
        staging.mkdir()
        fields = {
            "format": backup.FORMAT_VERSION, "app": "x", "created_at": "", "encrypt_at_rest": True,
            "key_fingerprint": "", "contains_key": False, "schema_version": db.latest_schema_version() + 1,
        }
        (staging / "manifest.json").write_text(json.dumps(fields))
        with self.assertRaisesRegex(backup.BackupError, "newer version"):
            backup._read_manifest(staging)


class LegacyBackupTest(BackupTestCase):
    """A format 1 backup, as a server from before instances made one: app.db
    and storage/ at the top. It goes back where such a server kept them, and
    what a later server made steps aside so the next start migrates it."""

    def legacy_backup(self) -> Path:
        store = db.open_store(self.root / "old.db", self.cfg.secret_key, True)
        users.create_user(store, "Old timer", users.ROLE_USER)
        manifest = {
            "format": 1, "app": "x", "created_at": "2026-01-01T00:00:00+00:00", "encrypt_at_rest": True,
            "key_fingerprint": encryption.key_fingerprint(self.cfg.secret_key), "contains_key": False, "schema_version": store.schema_version(),
        }
        path = self.root / "legacy.tar.gz"
        with tarfile.open(path, "w:gz") as archive:
            raw = json.dumps(manifest).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size = len(raw)
            archive.addfile(info, io.BytesIO(raw))
            archive.add(self.root / "old.db", arcname="app.db")
            body = b"legacy"
            info = tarfile.TarInfo("storage/x.txt")
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))
        return path

    def test_goes_back_where_a_server_from_before_instances_kept_it(self) -> None:
        result = backup.restore(self.cfg, str(self.legacy_backup()))
        self.assertEqual([user.display_name for user in users.list_users(db.open_store(self.cfg.database_path, self.cfg.secret_key, True)) if user.kind != users.KIND_OWNER], ["Old timer"])
        self.assertEqual((self.cfg.storage_dir / "x.txt").read_bytes(), b"legacy")
        self.assertFalse(instances.control_path(self.cfg.app_dir).exists(), "control.db was left for the next start to find beside an app.db")
        self.assertFalse((self.cfg.app_dir / "instances").exists())
        self.assertTrue(result.saved_database.is_file())
        self.assertTrue((result.saved_instances / self.iid).is_dir())


class ScheduleTest(BackupTestCase):
    def test_follows_the_settings(self) -> None:
        clock = [datetime(2026, 11, 5, 3, 0, 0, tzinfo=timezone.utc)]
        with mock.patch.object(backup, "now", lambda: clock[0]):
            off = replace(self.cfg, backups=replace(self.cfg.backups, enabled=False))
            self.assertEqual(backup.run_scheduled(self.manager, off), (None, 0))
            manual = backup.create(self.manager, self.cfg)
            for day in range(4):
                made, _ = backup.run_scheduled(self.manager, self.cfg)
                self.assertIsNotNone(made, f"day {day}")
                clock[0] += timedelta(hours=1)
                self.assertEqual(backup.run_scheduled(self.manager, self.cfg), (None, 0), f"day {day}, an hour later")
                clock[0] += timedelta(hours=23)
        names = backup._auto_backups(self.cfg.backups.dir)
        self.assertEqual(len(names), self.cfg.backups.keep)
        self.assertEqual(names[0], "auto-20261108-030000.tar.gz")
        self.assertTrue(manual.path.is_file(), "a backup made by hand was pruned")


if __name__ == "__main__":
    unittest.main()
