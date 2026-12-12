"""This app's parts of an account's data (app/models/video_user_data.py):
videos (jobs, with their files) and combined decks, copied with
POST /api/admin/users/{user_id}/copy-from and kept in step by a mirror."""
from __future__ import annotations

from typing import Any

from app.core.db import BUCKET_COMBINED, BUCKET_JOBS
from app.jobs import files
from app.models import jobs as video_jobs
from app.models import mirrors, user_data, users
from app.models import video_user_data  # noqa: F401  registers the parts
from app.tests.route_support import RoutesTestCase


class VideoUserData(RoutesTestCase):
    def setUp(self) -> None:
        super().setUp()
        names = [part.name for part in user_data.all_parts()]
        self.assertIn("jobs", names)
        self.assertLess(names.index("jobs"), names.index("combined"))
        self.alice = users.create_user(self.store, "Alice", users.ROLE_USER)
        self.bob = users.create_user(self.store, "Bob", users.ROLE_USER)

    # -- helpers -----------------------------------------------------------

    def job(self, user_id: int, title: str, status: str = video_jobs.STATUS_READY, batch: str | None = None,
            with_files: bool = True) -> dict[str, Any]:
        made = video_jobs.create_job(self.store, user_id, video_jobs.SOURCE_UPLOAD, title, batch=batch, source_file="source.mp4")

        def finish(record: dict[str, Any]) -> None:
            record["status"] = status
            record["slides"] = [{"n": 1, "file": "0001.jpg", "excluded": False}, {"n": 2, "file": "0002.jpg", "excluded": False}]
            record["exports"] = {"pptx": {"status": "done", "error": None, "at": None},
                                 "gslides": {"status": "done", "error": None, "url": "https://docs.google.com/presentation/d/abc/edit"}}
            record["gslides"] = {"file_id": "abc", "url": "https://docs.google.com/presentation/d/abc/edit"}

        record = self.store.update_value(BUCKET_JOBS, made.id, finish)
        if with_files:
            folder = files.job_dir(self.store, made.id)
            (folder / "slides").mkdir(parents=True, exist_ok=True)
            (folder / "slides" / "0001.jpg").write_bytes(b"slide one " + title.encode())
            (folder / "source.mp4").write_bytes(b"a large video")
            (folder / "images.zip").write_bytes(b"zip")
            (folder / "deck.pptx").write_bytes(b"deck")
        return record

    def combined(self, user_id: int, batch: str, job_ids: list[int]) -> dict[str, Any]:
        with self.store.transaction() as tx:
            number = tx.next_sequence(BUCKET_COMBINED)
            record = {"id": number, "user_id": user_id, "batch": batch, "title": batch, "created_at": None, "updated_at": None,
                      "job_ids": job_ids, "left_out": [], "exports": {"pptx": {"status": "done"}},
                      "gslides": {"file_id": "deck", "url": "https://docs.google.com/presentation/d/deck/edit"}}
            tx.put(BUCKET_COMBINED, number, record)
        return record

    def jobs_of(self, user_id: int) -> list[dict[str, Any]]:
        return sorted((record for _, record in self.store.all(BUCKET_JOBS) if record["user_id"] == user_id), key=lambda r: r["id"])

    def combined_of(self, user_id: int) -> list[dict[str, Any]]:
        return [record for _, record in self.store.all(BUCKET_COMBINED) if record["user_id"] == user_id]

    def copy(self, **body: Any) -> dict[str, Any]:
        cookie = self.owner_cookie
        status, reply = self.call("POST", f"/api/admin/users/{self.bob.id}/copy-from", cookie=cookie,
                                  body={"from_user_id": self.alice.id, **body, "csrf_token": self.csrf(cookie)})
        self.assertEqual(status, 200, reply)
        return reply

    @staticmethod
    def part(reply: dict[str, Any], name: str) -> dict[str, Any]:
        return next(each for each in reply["parts"] if each["name"] == name)

    def alice_data(self) -> tuple[dict[str, Any], dict[str, Any]]:
        lecture = self.job(self.alice.id, "Lecture 1", batch="Lectures")
        single = self.job(self.alice.id, "A talk")
        self.job(self.alice.id, "Running", status=video_jobs.STATUS_SCANNING, with_files=False)
        self.job(self.alice.id, "Broken", status=video_jobs.STATUS_FAILED, with_files=False)
        self.combined(self.alice.id, "Lectures", [lecture["id"]])
        return lecture, single

    # -- copy ----------------------------------------------------------------

    def test_a_dry_run_counts_and_writes_nothing(self) -> None:
        self.alice_data()
        before = sorted(path.name for path in (self.store.storage_dir / "jobs").iterdir())
        reply = self.copy(dry_run=True)
        self.assertTrue(reply["dry_run"])
        self.assertEqual((self.part(reply, "jobs")["copied"], self.part(reply, "jobs")["skipped"]), (2, 2), reply)
        self.assertEqual(self.part(reply, "combined")["copied"], 1, reply)
        self.assertIn({"name": "uploads", "reason": "videos still arriving from a browser: only that browser can finish them"}, reply["not_copied"])
        self.assertEqual(self.jobs_of(self.bob.id), [])
        self.assertEqual(sorted(path.name for path in (self.store.storage_dir / "jobs").iterdir()), before)

    def test_ready_jobs_are_copied_with_their_slides_but_not_the_video_or_the_google_deck(self) -> None:
        lecture, single = self.alice_data()
        reply = self.copy()
        copies = self.jobs_of(self.bob.id)
        self.assertEqual([record["title"] for record in copies], ["Lecture 1", "A talk"], reply)
        for original, made in zip((lecture, single), copies):
            self.assertNotEqual(made["id"], original["id"])
            self.assertIsNone(made["gslides"])
            self.assertNotIn("gslides", made["exports"])
            self.assertEqual(made["exports"]["pptx"]["status"], "done")
            self.assertIsNone(made["source_file"])
            folder = files.job_dir(self.store, made["id"])
            self.assertEqual((folder / "slides" / "0001.jpg").read_bytes(), b"slide one " + original["title"].encode())
            self.assertTrue((folder / "deck.pptx").is_file())
            self.assertFalse((folder / "source.mp4").exists())
            self.assertFalse((folder / "images.zip").exists())
        # The original is untouched.
        self.assertEqual(video_jobs.get_job(self.store, lecture["id"]).gslides_file_id, "abc")
        deck = self.combined_of(self.bob.id)
        self.assertEqual(len(deck), 1)
        self.assertEqual((deck[0]["batch"], deck[0]["job_ids"], deck[0]["exports"], deck[0]["gslides"]),
                         ("Lectures", [copies[0]["id"]], {}, None))

    def test_a_batch_the_target_has_is_suffixed_merged_or_skipped(self) -> None:
        self.alice_data()
        mine = self.job(self.bob.id, "Bob's lecture", batch="lectures")
        self.combined(self.bob.id, "lectures", [mine["id"]])

        reply = self.copy(on_name_clash="skip", dry_run=True)
        self.assertEqual((self.part(reply, "jobs")["copied"], self.part(reply, "jobs")["skipped"]), (1, 3), reply)
        self.assertEqual(self.part(reply, "jobs")["clashes"], ["Lectures"])
        self.assertEqual(self.part(reply, "combined")["skipped"], 1, reply)

        reply = self.copy(on_name_clash="merge", dry_run=True)
        self.assertEqual((self.part(reply, "jobs")["copied"], self.part(reply, "jobs")["merged"]), (1, 1), reply)
        self.assertEqual(self.part(reply, "combined")["merged"], 1, reply)

        self.copy()
        batches = sorted(str(record["batch"]) for record in self.jobs_of(self.bob.id))
        self.assertEqual(batches, ["Lectures (from Alice)", "None", "lectures"])
        self.assertEqual(sorted(record["batch"] for record in self.combined_of(self.bob.id)), ["Lectures (from Alice)", "lectures"])

    # -- mirror --------------------------------------------------------------

    def test_a_mirror_keeps_ready_jobs_in_step_and_waits_while_one_runs(self) -> None:
        lecture, _single = self.alice_data()
        mirror = mirrors.create_mirror(self.store, self.alice.id, self.bob.id, False, "suffix", None)
        copies = self.jobs_of(self.bob.id)
        self.assertEqual(len(copies), 2)
        self.assertEqual(len(self.combined_of(self.bob.id)), 1)
        copy_id = next(record["id"] for record in copies if record["title"] == "Lecture 1")
        self.assertIsNone(copies[0]["gslides"])

        # A change to the original follows, files and all; the copy keeps its own deck.
        def change(record: dict[str, Any]) -> None:
            record["slides"][1]["excluded"] = True
            record["title"] = "Lecture one"

        self.store.update_value(BUCKET_JOBS, lecture["id"], change)
        (files.job_dir(self.store, lecture["id"]) / "slides" / "0002.jpg").write_bytes(b"new slide")
        mirrors.sync_mirror(self.store, mirror.id)
        made = video_jobs.get_job(self.store, copy_id)
        self.assertEqual((made.title, made.slides[1]["excluded"], made.gslides), ("Lecture one", True, None))
        self.assertEqual((files.job_dir(self.store, copy_id) / "slides" / "0002.jpg").read_bytes(), b"new slide")
        self.assertFalse(files.job_dir(self.store, copy_id).with_name(f".{copy_id}.mirror").exists())

        # Running again: the copy keeps its last ready state.
        self.store.update_value(BUCKET_JOBS, lecture["id"], lambda record: record.update(status=video_jobs.STATUS_SCANNING, slides=[]))
        mirrors.sync_mirror(self.store, mirror.id)
        made = video_jobs.get_job(self.store, copy_id)
        self.assertEqual((made.status, len(made.slides)), (video_jobs.STATUS_READY, 2))

        # Deleted for good: the copy goes the way a deleted job goes.
        self.store.delete(BUCKET_JOBS, lecture["id"])
        mirrors.sync_mirror(self.store, mirror.id)
        self.assertTrue(video_jobs.get_job(self.store, copy_id).deleted)
