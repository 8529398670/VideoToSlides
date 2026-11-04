"""What this app adds on top of the template's account system: the Holder's
overlay of database settings, the Google secret staying out of the config
schema, soft-deleted jobs, what goes with a deleted account, and which of the
app's own requests stay out of the activity log.

Run from the project root:  .venv/bin/python -m unittest discover -s app/tests -t .
"""
from __future__ import annotations

import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from app.core import config, config_live, config_schema, db, encryption, request_log, settings
from app.core.db import BUCKET_GOOGLE_ACCOUNTS, BUCKET_JOBS
from app.main import purge_once
from app.models import RESTORE_WINDOW, RestoreExpiredError, RestoreForbiddenError, combined, credentials, google_accounts, jobs, to_iso, users, utc_now
from app.tests.support import new_holder


def write(path: Path, raw: str) -> None:
    path.write_text(raw, encoding="utf-8")


class OverlayTest(unittest.TestCase):
    def test_a_database_setting_survives_a_reload_of_the_file(self) -> None:
        holder, path = new_holder(self)
        overrides = {"max_concurrent": 3}
        holder.set_overlay(lambda base: settings.apply_config(base, overrides))
        self.assertEqual(holder.get().jobs_max_concurrent, 3)
        self.assertEqual(holder.base().jobs_max_concurrent, 1)

        edited = config_live.read_raw(path).replace("max_concurrent: 1", "max_concurrent: 2", 1)
        edited = edited.replace("max_height: 1080", "max_height: 720", 1)
        write(path, edited)
        holder.poll()
        holder.poll()
        self.assertEqual(holder.base().jobs_max_concurrent, 2, "the file's value is the new default")
        self.assertEqual(holder.get().jobs_max_concurrent, 3, "the reload dropped the override")
        self.assertEqual(holder.get().youtube_max_height, 720, "a key with no override follows the file")

    def test_the_dispatcher_hears_about_both_kinds_of_change(self) -> None:
        holder, path = new_holder(self)
        seen: list[int] = []
        holder.on_change(lambda _old, new: seen.append(new.jobs_max_concurrent))
        holder.set_overlay(lambda base: settings.apply_config(base, {"max_concurrent": 4}))
        write(path, config_live.read_raw(path).replace("rate_limit_max: 1200", "rate_limit_max: 700 ", 1))
        holder.poll()
        holder.poll()
        self.assertEqual(seen, [4, 4])

    def test_upload_chunk_size_waits_for_a_restart(self) -> None:
        holder, path = new_holder(self)
        write(path, config_live.read_raw(path).replace("chunk_bytes: 33554432", "chunk_bytes: 16777216", 1))
        holder.poll()
        holder.poll()
        self.assertEqual(holder.get().upload_chunk_bytes, 33554432, "the route's body limit is set at startup")


class GoogleSecretTest(unittest.TestCase):
    def secret_holder(self) -> tuple[config_live.Holder, Path]:
        holder, path = new_holder(self)
        raw = config_live.read_raw(path)
        raw = raw.replace('  client_id: ""\n', '  client_id: "id.apps.googleusercontent.com"\n  client_secret: "s3cret-value"\n', 1)
        write(path, raw)
        return holder, path

    def test_it_is_read_but_is_not_a_setting(self) -> None:
        holder, path = self.secret_holder()
        holder.poll()
        holder.poll()
        self.assertEqual(holder.get().google_client_secret, "s3cret-value")
        self.assertTrue(holder.get().google_enabled)
        self.assertIsNone(config_schema.schema_key("google.client_secret"))

    def test_it_never_reaches_the_settings_screen_or_a_change_record(self) -> None:
        holder, path = self.secret_holder()
        holder.poll()
        holder.poll()
        self.assertNotIn("s3cret-value", str(holder.snapshot()))
        before = config.parse(config_live.read_raw(path), str(path))
        after = config.parse(config_live.read_raw(path).replace("s3cret-value", "other-value"), str(path))
        self.assertEqual(config_schema.diff(before, after), [])

    def test_a_client_id_alone_is_switched_off_not_invalid(self) -> None:
        """The secret can come from the app's Settings instead, so the file
        cannot insist on it; the feature just stays off until both exist."""
        holder, path = new_holder(self)
        write(path, config_live.read_raw(path).replace('  client_id: ""\n', '  client_id: "id"\n', 1))
        holder.poll()
        holder.poll()
        self.assertEqual(holder.get().google_client_id, "id")
        self.assertFalse(holder.get().google_enabled)


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = db.open_store(self.root / "app.db", encryption.generate_key_hex(), True)
        self.owner = users.create_user(self.store, "Owner", users.ROLE_ADMIN)
        self.user = users.create_user(self.store, "User", users.ROLE_USER)

    def job(self, user_id: int | None = None) -> jobs.Job:
        return jobs.create_job(self.store, user_id or self.user.id, jobs.SOURCE_YOUTUBE, "t", source_url="https://youtu.be/x")

    def age(self, job_id: int) -> None:
        """Put a job's deletion past the undo window."""
        old = to_iso(utc_now() - RESTORE_WINDOW - timedelta(minutes=1))
        self.store.update_value(BUCKET_JOBS, job_id, lambda record: record.update(deleted_at=old))


class SoftDeleteTest(StoreCase):
    def test_deleted_is_gone_from_listings_and_comes_back_whole(self) -> None:
        job = self.job()
        self.assertTrue(jobs.soft_delete_job(self.store, job.id, self.user.id))
        self.assertEqual(jobs.list_user_jobs(self.store, self.user.id), [])
        self.assertTrue(jobs.get_job(self.store, job.id).deleted)
        restored = jobs.restore_job(self.store, job.id, self.user.id, False)
        self.assertFalse(restored.deleted)
        self.assertEqual([j.id for j in jobs.list_user_jobs(self.store, self.user.id)], [job.id])

    def test_a_deleted_job_is_never_claimed(self) -> None:
        job = self.job()
        jobs.cancel_job(self.store, job.id)
        jobs.soft_delete_job(self.store, job.id, self.user.id)
        self.assertEqual(jobs.claim_queued(self.store, 5), [])

    def test_only_whoever_deleted_it_or_an_admin_restores(self) -> None:
        job = self.job()
        jobs.soft_delete_job(self.store, job.id, self.owner.id)
        with self.assertRaises(RestoreForbiddenError):
            jobs.restore_job(self.store, job.id, self.user.id, False)
        jobs.restore_job(self.store, job.id, self.owner.id, True)

    def test_the_window_closes_and_the_purge_takes_record_and_files(self) -> None:
        job = self.job()
        kept = self.job()
        jobs.soft_delete_job(self.store, job.id, self.user.id)
        jobs.soft_delete_job(self.store, kept.id, self.user.id)
        self.age(job.id)
        with self.assertRaises(RestoreExpiredError):
            jobs.restore_job(self.store, job.id, self.user.id, False)

        cfg = _config(self.root)
        for job_id in (job.id, kept.id):
            (cfg.jobs_dir / str(job_id)).mkdir(parents=True)
        purge_once(self.store, cfg)
        self.assertIsNone(jobs.get_job(self.store, job.id))
        self.assertFalse((cfg.jobs_dir / str(job.id)).exists())
        self.assertIsNotNone(jobs.get_job(self.store, kept.id), "still inside its undo window")
        self.assertTrue((cfg.jobs_dir / str(kept.id)).exists())


class DeleteAccountTest(StoreCase):
    def test_what_an_account_made_goes_with_it(self) -> None:
        running = self.job()
        other = self.job(self.owner.id)
        google_accounts.save_account(self.store, self.user.id, "refresh-token", "a@example.com")
        deck = combined.save_choice(self.store, self.user.id, "Batch", "Batch", [running.id], [])

        credentials.delete_user(self.store, self.user.id, self.owner.id)

        job = jobs.get_job(self.store, running.id)
        self.assertTrue(job.deleted)
        self.assertEqual(job.status, jobs.STATUS_CANCELLED, "must not be picked up by the dispatcher")
        self.assertIsNone(self.store.get(BUCKET_GOOGLE_ACCOUNTS, self.user.id), "a refresh token must not outlive the account")
        self.assertFalse(jobs.get_job(self.store, other.id).deleted, "someone else's job is untouched")

        self.age(running.id)
        cfg = _config(self.root)
        purge_once(self.store, cfg)
        self.assertIsNone(jobs.get_job(self.store, running.id))
        self.assertIsNone(combined.get(self.store, deck.id))


class RequestLogTest(unittest.TestCase):
    def test_polling_and_images_are_quiet_and_changes_are_not(self) -> None:
        quiet = ["/api/jobs", "/api/jobs/12", "/api/combined", "/api/jobs/12/thumbs/3", "/api/jobs/12/slides/3", "/api/jobs/12/frames/3"]
        for path in quiet:
            self.assertTrue(request_log._static_asset("GET", path), path)
        loud = [("POST", "/api/jobs/12/delete"), ("POST", "/api/jobs/youtube"), ("GET", "/api/jobs/12/download/pptx"), ("GET", "/api/me")]
        for method, path in loud:
            self.assertFalse(request_log._static_asset(method, path), path)


def _config(root: Path) -> config.Config:
    return config.Config(
        project_name="t", project_dir=root, url="http://127.0.0.1:1", url_source="", config_file=root / "config.yaml",
        config_created=False, config_warning="", app_dir=root, database_path=root / "app.db", storage_dir=root / "storage",
        static_dir="", language_file="", host="127.0.0.1", port=1, secure_cookies=False, cookie_name="session",
        session_ttl_seconds=1, login_token_ttl_seconds=1, api_keys_enabled=True, api_key_ttl_seconds=1, secret_key="0" * 64,
    )


if __name__ == "__main__":
    unittest.main()
