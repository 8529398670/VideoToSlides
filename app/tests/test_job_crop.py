"""Cropping a finished job from Review (app/jobs/crops.py) and picking several
slides at once (jobs.set_slides_excluded).

Run from the project root:  .venv/bin/python -m unittest discover -s app/tests -t .
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from app.core import db
from app.jobs import crops, files
from app.models import jobs
from app.pipeline import runner


class JobCropTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = db.open_store(root / "app.db", "0" * 64, False)
        self.cfg = SimpleNamespace(jobs_dir=root / "jobs")
        job = jobs.create_job(self.store, 1, jobs.SOURCE_UPLOAD, "Lecture")
        jobs.claim_queued(self.store, 1)
        slides_dir = files.job_dir(self.cfg, job.id) / runner.SLIDES_DIR
        slides_dir.mkdir(parents=True)
        records = []
        for n in (1, 2, 3):
            Image.new("RGB", (1280, 720), (n * 40, 90, 120)).save(slides_dir / runner.slide_name(n), "JPEG")
            records.append({"n": n, "file": runner.slide_name(n), "start_sec": n * 10.0, "captured_sec": n * 10.0})
        jobs.finish_job(self.store, job.id, 1280, 720, 60.0, {}, records)
        self.job_id = job.id

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_crop_and_undo(self) -> None:
        run = jobs.get_job(self.store, self.job_id).run
        job = crops.apply(self.cfg, self.store, self.job_id, (0.25, 0.0, 0.75, 1.0))
        self.assertEqual((job.width, job.height), (640, 720))
        public = job.to_public(with_slides=True)
        self.assertEqual(public["crop"], [0.25, 0.0, 0.75, 1.0])
        self.assertEqual((public["frame_width"], public["frame_height"]), (1280, 720))
        self.assertEqual(job.run, run + 1)

        job = crops.apply(self.cfg, self.store, self.job_id, None)
        self.assertEqual((job.width, job.height), (1280, 720))
        self.assertIsNone(job.to_public()["crop"])

    def test_crop_waits_for_a_deck_being_made(self) -> None:
        jobs.start_export(self.store, self.job_id, [jobs.EXPORT_PPTX])
        with self.assertRaises(crops.CropError):
            crops.apply(self.cfg, self.store, self.job_id, (0.25, 0.0, 0.75, 1.0))

    def test_crop_is_kept_when_the_job_runs_again(self) -> None:
        crops.apply(self.cfg, self.store, self.job_id, (0.25, 0.0, 0.75, 1.0))
        jobs.retry_job(self.store, self.job_id)
        self.assertEqual(jobs.get_job(self.store, self.job_id).crop["box"], [0.25, 0.0, 0.75, 1.0])

    def test_exclude_a_range(self) -> None:
        job = jobs.set_slides_excluded(self.store, self.job_id, [1, 2], True)
        self.assertEqual([s["excluded"] for s in job.slides], [True, True, False])
        job = jobs.set_slides_excluded(self.store, self.job_id, [2], False)
        self.assertEqual([s["excluded"] for s in job.slides], [True, False, False])
        # One unknown number refuses the lot.
        self.assertIsNone(jobs.set_slides_excluded(self.store, self.job_id, [3, 9], True))
        self.assertFalse(jobs.get_job(self.store, self.job_id).slides[2]["excluded"])

    def test_old_records_with_auto_crop_still_load(self) -> None:
        record = jobs.get_job(self.store, self.job_id).to_record()
        record["auto_crop"] = True
        self.assertEqual(jobs.Job.from_record(record).id, self.job_id)


if __name__ == "__main__":
    unittest.main()
