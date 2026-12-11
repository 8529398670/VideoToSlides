"""Key rotation: everything the key protects comes through still readable, a
failure before the marker changes nothing, and a stop at any point after it
ends with the key and the data matching."""
from __future__ import annotations

import base64
import gzip
import json
import os
import tempfile
import types
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Callable

from app.core import config, config_secret, db, encryption, instances, rotate, server_lock
from app.core import backup
from app.core import logs
from app.models import users
from app.models import two_factor
from app.tests.support import pin_switches


class Deployment:
    """A real config.yaml and secret.key, so that load does what it does after
    a crash, with control.db and two instances: the first holds a two-factor
    user and a log day sealed under its own root, the second another user. The
    control log has one plain day, one gzipped day and a broken line."""

    def __init__(self, test: unittest.TestCase, encrypt_at_rest: bool = True) -> None:
        directory = tempfile.TemporaryDirectory()
        test.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.path = self.root / "config.yaml"
        config.write_new(self.path)
        pin_switches(self.path)
        raw = self.path.read_text(encoding="utf-8").replace('app_dir: ""', f'app_dir: "{self.root / "data"}"', 1)
        if not encrypt_at_rest:
            raw = raw.replace("encrypt_at_rest: true", "encrypt_at_rest: false", 1)
        self.path.write_text(raw, encoding="utf-8")
        self.cfg = config.load_path(self.path, True)

        manager = instances.Manager.open(self.cfg)
        try:
            self.iids: list[str] = []
            self.users: list[int] = []
            for index, name in enumerate(("North", "South")):
                iid = manager.create(name).iid
                self.iids.append(iid)
                with manager.borrow(iid) as store:
                    user = users.create_user(store, "Second factor" if index == 0 else "Other", users.ROLE_USER)
                    self.users.append(user.id)
                    if index == 0:
                        self.secret = two_factor.start_setup(store, user.id)
        finally:
            manager.close()
        self.user = types.SimpleNamespace(id=self.users[0])

        def line(text: str) -> bytes:
            sealed = encryption.xchacha_encrypt_bytes(self.cfg.secret_key, json.dumps({"msg": text}).encode())
            return base64.b64encode(sealed) + b"\n"

        (self.cfg.logs.dir / "2026-11-01.jsonl").write_bytes(line("plain day") + b"this line was cut sho")
        with gzip.open(self.cfg.logs.dir / "2026-10-31.jsonl.gz", "wb") as zipped:
            zipped.write(line("gzipped day"))
        self.instance_logs = instances.instance_dir(self.cfg.app_dir, self.iids[0]) / config.LOGS_DIR_NAME
        self.instance_logs.mkdir(mode=0o700)
        instance_key = encryption.subkey(instances.root(self.cfg.secret_key, self.iids[0]), encryption.PURPOSE_LOGS)
        sealed = encryption.xchacha_encrypt_bytes(instance_key, json.dumps({"msg": "instance day"}).encode())
        (self.instance_logs / "2026-11-02.jsonl").write_bytes(base64.b64encode(sealed) + b"\n")

    def assert_whole(self, test: unittest.TestCase) -> config.Config:
        """As a fresh process would find it: the key on disk opens control.db
        and each instance under its own root, and the sealed fields and the
        logs read back."""
        cfg = config.load_path(self.path, True)
        manager = instances.Manager.open(cfg)
        test.addCleanup(manager.close)
        test.assertEqual(len(manager.active()), 2)
        for index, iid in enumerate(self.iids):
            with manager.borrow(iid) as store:
                test.assertEqual(store.root, instances.root(cfg.secret_key, iid))
                record = store.get(db.BUCKET_USERS, self.users[index])
                test.assertIsNotNone(record, f"the key does not open instance {iid}")
                if index == 0:
                    test.assertEqual(encryption.xchacha_decrypt_string(encryption.subkey(store.root, encryption.PURPOSE_TOTP), record["totp_pending"]), self.secret)
        reader = logs.Logger(cfg.logs, cfg.secret_key, cfg.encrypt_at_rest)
        for day, wanted in (("2026-11-01", "plain day"), ("2026-10-31", "gzipped day")):
            records, _ = reader.read_day(day, logs.Query(""), -1, 10)
            test.assertEqual(len(records), 1, day)
            test.assertIn(wanted, json.dumps(records))
        mine = logs.Logger(replace(cfg.logs, dir=self.instance_logs), instances.root(cfg.secret_key, self.iids[0]), cfg.encrypt_at_rest)
        records, _ = mine.read_day("2026-11-02", logs.Query(""), -1, 10)
        test.assertIn("instance day", json.dumps(records))
        test.assertFalse(config_secret.rotation_pending(cfg.app_dir))
        test.assertFalse(config_secret.rotation_dir(cfg.app_dir).exists())
        return cfg

    def make_backup(self) -> backup.Result:
        manager = instances.Manager.open(self.cfg)
        try:
            return backup.create(manager, self.cfg)
        finally:
            manager.close()

    def store(self, cfg: config.Config | None = None, index: int = 0) -> db.Store:
        """An instance's database opened as a fresh process would, nothing held."""
        cfg = cfg or self.cfg
        return db.open_store(instances.database_path(cfg.app_dir, self.iids[index]), instances.root(cfg.secret_key, self.iids[index]), cfg.encrypt_at_rest)


class RotateTest(unittest.TestCase):
    def test_keeps_everything_readable(self) -> None:
        d = Deployment(self)
        old_key = d.cfg.secret_key
        result = rotate.run(d.cfg)
        self.assertEqual(result.log_files, 3)

        cfg = d.assert_whole(self)
        self.assertNotEqual(cfg.secret_key, old_key)
        self.assertEqual(encryption.key_fingerprint(cfg.secret_key), result.new_fingerprint)
        self.assertEqual(config_secret.read_secret(result.retired_key), old_key)
        self.assertEqual(result.retired_key.stat().st_mode & 0o777, 0o600)
        self.assertTrue((cfg.logs.dir / "2026-11-01.jsonl").read_bytes().endswith(b"this line was cut sho"), "a broken line was dropped")

    def test_every_instance_moves_to_the_root_of_the_new_key(self) -> None:
        """Not just opens: under the old key's roots nothing may still read."""
        d = Deployment(self)
        old_key = d.cfg.secret_key
        rotate.run(d.cfg)
        cfg = d.assert_whole(self)
        for index, iid in enumerate(d.iids):
            path = instances.database_path(cfg.app_dir, iid)
            with self.assertRaises(db.DecodeError):
                db.check_file(path, instances.root(old_key, iid), True)
            db.check_file(path, instances.root(cfg.secret_key, iid), True)
        with self.assertRaises(db.DecodeError):
            db.check_file(instances.control_path(cfg.app_dir), old_key, True)

    def test_refuses_a_running_server(self) -> None:
        d = Deployment(self)
        lock = server_lock.acquire(d.cfg.app_dir / config.SERVER_LOCK_NAME)
        self.addCleanup(lock.release)
        with self.assertRaises(rotate.ServerRunningError):
            rotate.run(d.cfg)

    def test_a_failure_before_the_marker_changes_nothing(self) -> None:
        d = Deployment(self)
        wrong = replace(d.cfg, secret_key=encryption.generate_key_hex())
        with self.assertRaises(rotate.RotateError):
            rotate.run(wrong)
        self.assertFalse(d.cfg.secret_file.with_name("secret.key.next").exists())
        self.assertEqual(d.assert_whole(self).secret_key, d.cfg.secret_key)

    def test_a_stop_after_the_marker_finishes_forward(self) -> None:
        # put moves one staged file to its live path, which is all a half
        # finished swap is.
        def put(d: Deployment, relative: str) -> None:
            os.replace(config_secret.rotation_dir(d.cfg.app_dir) / config_secret.ROTATION_DATABASES / relative, d.cfg.app_dir / relative)

        def nothing(d: Deployment) -> None:
            pass

        def control_only(d: Deployment) -> None:
            put(d, "control.db")

        def one_instance(d: Deployment) -> None:
            control_only(d)
            put(d, f"instances/{d.iids[0]}/app.db")

        def one_log_file(d: Deployment) -> None:
            one_instance(d)
            os.replace(config_secret.rotation_dir(d.cfg.app_dir) / "logs" / "2026-11-01.jsonl", d.cfg.logs.dir / "2026-11-01.jsonl")

        def all_the_data(d: Deployment) -> None:
            config_secret.finish_rotation_data(d.cfg.app_dir, d.cfg.database_path, d.cfg.logs.dir)

        def the_key(d: Deployment) -> None:
            all_the_data(d)
            config_secret.finish_rotation_key(d.cfg.secret_file)

        stops: list[Callable[[Deployment], None]] = [nothing, control_only, one_instance, all_the_data, the_key]
        stops.append(one_log_file)
        for stop in stops:
            with self.subTest(stop.__name__):
                d = Deployment(self)
                new_key = config_secret.generate_secret()
                rotate.stage(d.cfg, new_key)
                config_secret.write_secret(d.cfg.secret_file.with_name("secret.key.next"), new_key)
                config_secret.mark_rotation(d.cfg.app_dir)
                stop(d)
                self.assertEqual(d.assert_whole(self).secret_key, new_key)

    def test_a_stop_before_the_marker_is_forgotten(self) -> None:
        d = Deployment(self)
        new_key = config_secret.generate_secret()
        rotate.stage(d.cfg, new_key)
        config_secret.write_secret(d.cfg.secret_file.with_name("secret.key.next"), new_key)
        cfg = config.load_path(d.path, True)
        self.assertEqual(cfg.secret_key, d.cfg.secret_key, "an uncommitted key was picked up")
        rotate.run(cfg)
        d.assert_whole(self)

    def test_a_leftover_log_is_not_replayed_onto_the_new_database(self) -> None:
        """A crash can leave an app.db-wal behind. Moved over a new app.db it
        would be replayed onto a file it does not belong to."""
        d = Deployment(self)
        path = instances.database_path(d.cfg.app_dir, d.iids[0])
        root = instances.root(d.cfg.secret_key, d.iids[0])
        keeper = db.Store(path, root, True).connect()
        self.addCleanup(keeper.close)
        keeper.execute("SELECT count(*) FROM users").fetchone()  # connect() alone opens nothing
        users.create_user(db.Store(path, root, True), "In the wal", users.ROLE_USER)
        new_key = config_secret.generate_secret()
        rotate.stage(d.cfg, new_key)
        config_secret.write_secret(d.cfg.secret_file.with_name("secret.key.next"), new_key)
        config_secret.mark_rotation(d.cfg.app_dir)
        wal = path.with_name("app.db-wal")
        self.assertTrue(wal.exists())
        leftover = wal.read_bytes()
        config_secret.finish_rotation_data(d.cfg.app_dir, d.cfg.database_path, d.cfg.logs.dir)
        self.assertFalse(wal.exists())
        self.assertTrue(leftover)
        config_secret.finish_rotation_key(d.cfg.secret_file)
        config_secret.clear_rotation(d.cfg.app_dir)
        store = db.open_store(path, instances.root(new_key, d.iids[0]), True)
        self.assertIn("In the wal", [user.display_name for user in users.list_users(store)])

    def test_the_container_half_leaves_the_key_to_the_host(self) -> None:
        d = Deployment(self)
        new_key = config_secret.generate_secret()
        key_file = d.root / "next.key"
        key_file.write_text(new_key + "\n")
        rotate.run(d.cfg, new_key_file=str(key_file))
        self.assertTrue(config_secret.rotation_pending(d.cfg.app_dir))
        self.assertEqual(config_secret.read_secret(d.cfg.secret_file), d.cfg.secret_key)
        self.assertTrue(rotate.run(d.cfg, new_key_file=str(key_file)).resumed)

        # What docker/rotate-key.sh does on the host.
        d.cfg.secret_file.write_text(new_key + "\n")
        config_secret.clear_rotation(d.cfg.app_dir)
        cfg = d.assert_whole(self)
        self.assertEqual(cfg.secret_key, new_key)
        with self.assertRaisesRegex(rotate.RotateError, "already in use"):
            rotate.run(cfg, new_key_file=str(key_file))

    def test_a_backup_from_before_a_rotation_restores_with_the_retired_key(self) -> None:
        d = Deployment(self)
        made = d.make_backup()
        result = rotate.run(d.cfg)
        cfg = d.assert_whole(self)
        with self.assertRaises(backup.BackupError):
            backup.restore(cfg, str(made.path))
        restored = backup.restore(cfg, str(made.path), key_file=str(result.retired_key))
        self.assertTrue(restored.rekeyed)
        d.assert_whole(self)


if __name__ == "__main__":
    unittest.main()
