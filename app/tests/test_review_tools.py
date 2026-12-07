"""Review's tools for putting things right: resetting the slide choice to
what detection made (jobs.reset_slides_excluded), and moving a slide to
another frame of its video (app/jobs/retime.py), with their routes.

The video is made here with ffmpeg: 10 frames a second, each frame a flat
grey whose brightness is its frame number times 4, so the frame a capture
shows can be read back from its pixels.

Run from the project root:  .venv/bin/python -m unittest discover -s app/tests -t .
"""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from app.core import db
from app.jobs import files, retime
from app.models import jobs
from app.pipeline import extract, runner

FPS = 10
SECONDS = 6
WIDTH, HEIGHT = 160, 90
HAVE_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def make_video(path: Path) -> None:
    """Frame k is grey level 4k (0..236), flat, at 10 fps."""
    subprocess.run(
        ["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
         "-i", f"nullsrc=s={WIDTH}x{HEIGHT}:r={FPS}:d={SECONDS},format=gray,geq=lum='N*4'",
         "-c:v", "libx264", "-qp", "0", "-pix_fmt", "yuv444p", "-g", "30", str(path)],
        check=True, stdin=subprocess.DEVNULL,
    )


def frame_of(path: Path) -> int:
    """Which frame a capture shows, from the brightness of its middle."""
    with Image.open(path) as image:
        grey = image.convert("L").getpixel((image.width // 2, image.height // 2))
    return round(grey / 4)


def make_finished_job(store: db.Store, cfg, user_id: int, captures: list[float],
                      build_steps: tuple[int, ...] = ()) -> int:
    """A finished upload kept with its video, its slides captured at these
    times the way the pipeline does."""
    job = jobs.create_job(store, user_id, jobs.SOURCE_UPLOAD, "Lecture")
    jobs.claim_queued(store, user_id)
    directory = files.job_dir(cfg, job.id)
    (directory / runner.SLIDES_DIR).mkdir(parents=True)
    (directory / runner.THUMBS_DIR).mkdir(parents=True)
    make_video(directory / "source.mp4")
    jobs.set_source(store, job.id, "source.mp4")
    records = []
    for n, sec in enumerate(captures, start=1):
        name = runner.slide_name(n)
        frame = round(sec * FPS)
        assert extract.grab_frame(["-i", str(directory / "source.mp4")], (frame - 0.5) / FPS if frame else 0.0,
                                  directory / runner.SLIDES_DIR / name)
        extract.make_thumbnail(directory / runner.SLIDES_DIR / name, directory / runner.THUMBS_DIR / name)
        records.append({"n": n, "file": name, "start_sec": sec, "captured_sec": sec, "build_step": n in build_steps})
    jobs.finish_job(store, job.id, WIDTH, HEIGHT, float(SECONDS), {}, records, fps=FPS)
    return job.id


class ResetTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = db.open_store(Path(self.tmp.name) / "app.db", "0" * 64, False)
        job = jobs.create_job(self.store, 1, jobs.SOURCE_UPLOAD, "Lecture")
        jobs.claim_queued(self.store, 1)
        records = [{"n": n, "file": runner.slide_name(n), "start_sec": n, "captured_sec": n, "build_step": n == 2}
                   for n in (1, 2, 3)]
        jobs.finish_job(self.store, job.id, 1280, 720, 60.0, {}, records)
        self.job_id = job.id

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def excluded(self) -> list[bool]:
        return [slide["excluded"] for slide in jobs.get_job(self.store, self.job_id).slides]

    def test_reset_puts_the_detected_choice_back(self) -> None:
        self.assertEqual(self.excluded(), [False, True, False])
        jobs.set_slides_excluded(self.store, self.job_id, [1, 3], True)
        jobs.set_slides_excluded(self.store, self.job_id, [2], False)
        self.assertEqual(self.excluded(), [True, False, True])
        job = jobs.reset_slides_excluded(self.store, self.job_id)
        self.assertEqual([slide["excluded"] for slide in job.slides], [False, True, False])
        public = job.to_public(with_slides=True)["slides"]
        self.assertEqual([slide["auto_excluded"] for slide in public], [False, True, False])

    def test_slides_from_before_the_choice_was_kept_fall_back_to_build_steps(self) -> None:
        record = jobs.get_job(self.store, self.job_id).to_record()
        for slide in record["slides"]:
            slide.pop("auto_excluded")
            slide["excluded"] = True
        self.store.put(db.BUCKET_JOBS, self.job_id, record)
        self.assertEqual([slide["excluded"] for slide in jobs.reset_slides_excluded(self.store, self.job_id).slides],
                         [False, True, False])

    def test_reset_refuses_a_job_that_is_not_finished(self) -> None:
        jobs.retry_job(self.store, self.job_id)
        self.assertIsNone(jobs.reset_slides_excluded(self.store, self.job_id))


@unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
class RetimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = db.open_store(root / "app.db", "0" * 64, False)
        self.cfg = SimpleNamespace(jobs_dir=root / "jobs", tmp_dir=root / "tmp", youtube_max_height=1080)
        self.job_id = make_finished_job(self.store, self.cfg, 1, [1.0, 3.0])
        self.directory = files.job_dir(self.cfg, self.job_id)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def slide(self, n: int) -> dict:
        return next(slide for slide in jobs.get_job(self.store, self.job_id).slides if slide["n"] == n)

    def test_the_slides_start_on_their_frames(self) -> None:
        self.assertEqual(frame_of(self.directory / runner.SLIDES_DIR / runner.slide_name(1)), 10)
        self.assertEqual(frame_of(self.directory / runner.SLIDES_DIR / runner.slide_name(2)), 30)

    def test_one_frame_on_and_one_back(self) -> None:
        for step, expected in ((1, 11), (-2, 9)):
            sec = (expected) / FPS
            job = retime.move(self.cfg, self.store, self.job_id, 1, sec)
            slide = next(slide for slide in job.slides if slide["n"] == 1)
            self.assertAlmostEqual(slide["captured_sec"], expected / FPS)
            self.assertEqual(frame_of(self.directory / runner.SLIDES_DIR / slide["file"]), expected)
            self.assertEqual(frame_of(self.directory / runner.THUMBS_DIR / slide["file"]), expected)
        self.assertEqual(self.slide(1)["auto_captured_sec"], 1.0)
        self.assertEqual(self.slide(1)["v"], 2)
        # The other slide is untouched.
        self.assertNotIn("v", self.slide(2))

    def test_times_snap_to_whole_frames(self) -> None:
        retime.move(self.cfg, self.store, self.job_id, 1, 2.0 + 0.04)
        self.assertAlmostEqual(self.slide(1)["captured_sec"], 2.0)
        self.assertEqual(frame_of(self.directory / runner.SLIDES_DIR / runner.slide_name(1)), 20)

    def test_back_to_the_detected_frame(self) -> None:
        retime.move(self.cfg, self.store, self.job_id, 1, 4.0)
        # Gone, so the detected frame must come from the saved capture.
        (self.directory / "source.mp4").unlink()
        job = retime.move(self.cfg, self.store, self.job_id, 1, None)
        slide = next(slide for slide in job.slides if slide["n"] == 1)
        self.assertEqual(slide["captured_sec"], 1.0)
        self.assertNotIn("auto_captured_sec", slide)
        self.assertEqual(frame_of(self.directory / runner.SLIDES_DIR / slide["file"]), 10)
        self.assertFalse((self.directory / runner.SLIDES_DETECTED_DIR / slide["file"]).exists())

    def test_a_cropped_job_cuts_the_new_frame_too(self) -> None:
        from app.jobs import crops
        crops.apply(self.cfg, self.store, self.job_id, (0.25, 0.0, 0.75, 1.0))
        retime.move(self.cfg, self.store, self.job_id, 2, 0.5)
        name = runner.slide_name(2)
        with Image.open(self.directory / runner.SLIDES_DIR / name) as cut:
            self.assertEqual(cut.width, WIDTH // 2)
        self.assertEqual(frame_of(self.directory / runner.SLIDES_DIR / name), 5)
        self.assertEqual(frame_of(self.directory / runner.SLIDES_FULL_DIR / name), 5)
        with Image.open(self.directory / runner.SLIDES_FULL_DIR / runner.slide_name(1)) as other:
            self.assertEqual(other.width, WIDTH)

    def test_moving_clears_decks_made_before(self) -> None:
        jobs.start_export(self.store, self.job_id, [jobs.EXPORT_PPTX])
        with self.assertRaises(retime.RetimeError):
            retime.move(self.cfg, self.store, self.job_id, 1, 2.0)
        jobs.finish_export(self.store, self.job_id, jobs.EXPORT_PPTX)
        job = retime.move(self.cfg, self.store, self.job_id, 1, 2.0)
        self.assertEqual(job.exports, {})

    def test_refusals(self) -> None:
        with self.assertRaises(KeyError):
            retime.move(self.cfg, self.store, self.job_id, 9, 1.0)
        with self.assertRaises(retime.RetimeError):
            retime.move(self.cfg, self.store, self.job_id, 1, SECONDS + 5.0)
        (self.directory / "source.mp4").unlink()
        jobs.set_source(self.store, self.job_id, None)
        job = jobs.get_job(self.store, self.job_id)
        self.assertIsNone(retime.availability(self.cfg, job))
        with self.assertRaises(retime.RetimeError):
            retime.move(self.cfg, self.store, self.job_id, 1, 2.0)

    def test_preview_shows_the_frame(self) -> None:
        job = jobs.get_job(self.store, self.job_id)
        image = retime.preview(self.cfg, self.store, job, 2.3)
        path = Path(self.tmp.name) / "peek.jpg"
        path.write_bytes(image)
        self.assertEqual(frame_of(path), 23)

    def test_older_jobs_learn_their_frame_rate(self) -> None:
        record = jobs.get_job(self.store, self.job_id).to_record()
        record["fps"] = None
        self.store.put(db.BUCKET_JOBS, self.job_id, record)
        job = jobs.get_job(self.store, self.job_id)
        self.assertEqual(retime.fps_of(self.cfg, self.store, job), FPS)
        self.assertEqual(jobs.get_job(self.store, self.job_id).fps, FPS)


try:
    from app.tests.route_support import RoutesTestCase
except ImportError:  # httpx is missing: the route tests are skipped
    RoutesTestCase = None


if RoutesTestCase is not None:
    @unittest.skipUnless(HAVE_FFMPEG, "needs ffmpeg")
    class ReviewToolRouteTests(RoutesTestCase):
        def setUp(self) -> None:
            super().setUp()
            self.job_id = make_finished_job(self.store, self.cfg, self.owner.id, [1.0, 3.0], build_steps=(2,))

        def post(self, path: str, body: dict | None = None, cookie: str = "") -> tuple[int, dict]:
            cookie = cookie or self.owner_cookie
            return self.call("POST", path, cookie=cookie, body={**(body or {}), "csrf_token": self.csrf(cookie)})

        def test_reset(self) -> None:
            self.post(f"/api/jobs/{self.job_id}/slides/exclude", {"slides": [1, 2], "excluded": False})
            status, reply = self.post(f"/api/jobs/{self.job_id}/slides/reset")
            self.assertEqual((status, reply), (200, {"ok": True, "included_count": 1}))
            status, _ = self.post(f"/api/jobs/{self.job_id}/slides/reset", cookie=self.user_cookie)
            self.assertEqual(status, 404)

        def test_get_job_says_frames_can_be_had(self) -> None:
            status, job = self.call("GET", f"/api/jobs/{self.job_id}", cookie=self.owner_cookie)
            self.assertEqual((status, job["retime"], job["fps"]), (200, "local", FPS))
            self.assertEqual(job["slides"][0]["auto_captured_sec"], 1.0)

        def test_move_and_restore(self) -> None:
            status, reply = self.post(f"/api/jobs/{self.job_id}/slides/1/time", {"sec": 1.1})
            self.assertEqual(status, 200)
            self.assertEqual((reply["captured_sec"], reply["auto_captured_sec"], reply["v"]), (1.1, 1.0, 1))
            status, reply = self.post(f"/api/jobs/{self.job_id}/slides/1/time", {"sec": None})
            self.assertEqual((status, reply["captured_sec"], reply["auto_captured_sec"]), (200, 1.0, 1.0))

        def test_move_refusals(self) -> None:
            self.assertEqual(self.post(f"/api/jobs/{self.job_id}/slides/9/time", {"sec": 1.0})[0], 404)
            self.assertEqual(self.post(f"/api/jobs/{self.job_id}/slides/1/time", {"sec": -1.0})[0], 400)
            self.assertEqual(self.post(f"/api/jobs/{self.job_id}/slides/1/time", {"sec": 99.0})[0], 409)
            self.assertEqual(self.post(f"/api/jobs/{self.job_id}/slides/1/time", {"sec": 1.0},
                                       cookie=self.user_cookie)[0], 404)

        def test_peek(self) -> None:
            response = self.request("GET", f"/api/jobs/{self.job_id}/peek?t=2.5", cookie=self.owner_cookie)
            self.assertEqual((response.status_code, response.headers["content-type"]), (200, "image/jpeg"))
            path = Path(self.tmp_dir_for_test()) / "peek.jpg"
            path.write_bytes(response.content)
            self.assertEqual(frame_of(path), 25)
            response = self.request("GET", f"/api/jobs/{self.job_id}/peek?t=1", cookie=self.user_cookie)
            self.assertEqual(response.status_code, 404)

        def tmp_dir_for_test(self) -> str:
            directory = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
            return directory


if __name__ == "__main__":
    unittest.main()
