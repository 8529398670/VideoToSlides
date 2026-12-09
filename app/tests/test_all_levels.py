"""Capturing every detection level in one run (runner.py, "all levels"), and
switching a finished job between those levels without running again.

Run from the project root:  .venv/bin/python -m unittest discover -s app/tests -t .
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np
from PIL import Image

from app.core import db
from app.jobs import detection
from app.models import jobs
from app.pipeline import levels, probe, runner
from app.tests.test_find_more import synthetic_timeline

DURATION = 1200.0


def picture(t: float) -> Image.Image:
    """What the fake video shows at t: one pattern per 40-second slide (the
    synthetic timeline changes slide every 40s from 20s on), so captures of
    one slide are duplicates and captures of two are not."""
    rng = np.random.default_rng(int((t - 20) // 40) + 1000 if t >= 20 else 999)
    cells = rng.integers(0, 256, (9, 16), dtype=np.uint8)
    return Image.fromarray(np.kron(cells, np.ones((40, 40), dtype=np.uint8))).convert("RGB")


def fake_extract(video_path, out_dir, timestamps, extract_workers, report, log, full_resolution):  # noqa: ANN001
    work = out_dir / runner.WORK_DIR
    work.mkdir(parents=True, exist_ok=True)
    paths: list[Path | None] = []
    for i, t in enumerate(timestamps):
        path = work / f"frame_{i:05d}.jpg"
        picture(t).save(path, quality=95)
        paths.append(path)
    return paths, set()


def run(out_dir: Path, choice: dict | None, all_levels: bool) -> runner.Result:
    info = probe.VideoInfo(width=640, height=360, fps=30.0, nb_frames=int(DURATION * 30))
    with mock.patch.object(runner.probe, "get_video_info", return_value=info), \
            mock.patch.object(runner, "_extract", side_effect=fake_extract):
        return runner.process_video(Path("video.mp4"), out_dir, 1, 1, lambda stage, fraction: None,
                                    log=lambda message: None, reuse_scan=True, detect_choice=choice,
                                    all_levels=all_levels)


class AllLevelsRunTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def job_dir(self, name: str) -> Path:
        directory = self.root / name
        directory.mkdir()
        synthetic_timeline(DURATION).save(directory / runner.TIMELINE_FILE)
        runner.save_motion(np.zeros((90, 160), dtype=np.float32), directory)
        return directory

    def test_each_level_matches_its_own_run(self) -> None:
        together = run(self.job_dir("all"), None, True)
        self.assertTrue(together.all_levels)
        self.assertEqual([slide.n for slide in together.slides], list(range(1, len(together.slides) + 1)))
        found = {}
        for level in levels.LADDER:
            alone = run(self.job_dir(level), {"level": level}, False)
            mine = [slide for slide in together.slides if level in (slide.levels or {})]
            self.assertEqual([slide.captured_sec for slide in mine], [slide.captured_sec for slide in alone.slides], level)
            self.assertEqual([slide.levels[level]["build"] for slide in mine],
                             [slide.build_step for slide in alone.slides], level)
            self.assertEqual([slide.levels[level]["start"] for slide in mine],
                             [slide.start_sec for slide in alone.slides], level)
            found[level] = len(mine)
        self.assertLess(found["strict"], found["default"])
        # A capture can sit at a slightly different moment at another level
        # (the next cut differs), so the union can be a little larger.
        self.assertGreaterEqual(len(together.slides), max(found.values()))
        files = sorted(path.name for path in (self.root / "all" / runner.SLIDES_DIR).iterdir())
        self.assertEqual(files, [slide.file for slide in together.slides])

    def test_the_slides_own_fields_are_the_jobs_level(self) -> None:
        together = run(self.job_dir("all"), {"level": "strict"}, True)
        self.assertEqual(together.counts["slides"],
                         sum(1 for slide in together.slides if "strict" in (slide.levels or {})))
        for slide in together.slides:
            if "strict" in (slide.levels or {}):
                self.assertEqual(slide.build_step, slide.levels["strict"]["build"])

    def test_interval_and_knobs_run_one_level(self) -> None:
        self.assertFalse(run(self.job_dir("interval"), {"level": "interval", "interval_sec": 60.0}, True).all_levels)
        knobs = {"level": "relaxed", "knobs": {"min_slide_sec": 2.0}}
        self.assertFalse(run(self.job_dir("knobs"), knobs, True).all_levels)


def slide(n: int, kept: dict[str, bool]) -> dict:
    return {"n": n, "file": runner.slide_name(n), "start_sec": float(n), "captured_sec": float(n) + 0.5,
            "energy": 0.0, "build_step": kept.get("default", False),
            "levels": {level: {"build": build, "start": float(n)} for level, build in kept.items()}}


class SwitchLevelTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = db.open_store(root / "app.db", "0" * 64, False)
        self.cfg = SimpleNamespace(jobs_dir=root / "jobs")
        job = jobs.create_job(self.store, 1, jobs.SOURCE_YOUTUBE, "Lecture", source_url="https://youtu.be/x")
        jobs.claim_queued(self.store, 1)
        slides = [
            slide(1, {"strict": False, "default": False, "relaxed": False, "loose": False}),
            slide(2, {"relaxed": False, "loose": True}),            # only the looser levels find it
            slide(3, {"default": True, "relaxed": True, "loose": False}),  # a build step until loose
            slide(4, {"strict": False, "default": False, "relaxed": False, "loose": False}),
        ]
        jobs.finish_job(self.store, job.id, 640, 360, DURATION, {"slides": 3}, slides, all_levels=True)
        self.job_id = job.id

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def job(self) -> jobs.Job:
        found = jobs.get_job(self.store, self.job_id)
        assert found is not None
        return found

    def test_only_the_current_levels_slides_show(self) -> None:
        public = self.job().to_public(with_slides=True)
        self.assertEqual([item["n"] for item in public["slides"]], [1, 3, 4])
        self.assertEqual(public["slide_count"], 3)
        self.assertEqual(public["included_count"], 2)  # 3 is a build step
        self.assertEqual(public["level_counts"], {"strict": 2, "default": 3, "relaxed": 4, "loose": 4})
        self.assertTrue(public["all_levels"])

    def test_switching_shows_the_level_and_keeps_hand_made_choices(self) -> None:
        jobs.set_slide_excluded(self.store, self.job_id, 4, True)   # by hand
        switched = jobs.switch_level(self.store, self.job_id, "loose")
        assert switched is not None
        self.assertEqual(switched.detect, {"level": "loose"})
        by_n = {item["n"]: item for item in switched.to_public(with_slides=True)["slides"]}
        self.assertEqual(sorted(by_n), [1, 2, 3, 4])
        self.assertTrue(by_n[2]["excluded"], "loose's build step starts out left out")
        self.assertFalse(by_n[3]["excluded"], "no longer a build step at loose")
        self.assertTrue(by_n[4]["excluded"], "left out by hand stays left out")
        back = jobs.switch_level(self.store, self.job_id, "default")
        assert back is not None
        self.assertIsNone(back.detect)
        self.assertEqual([item["n"] for item in back.included_slides], [1])

    def test_reset_forgets_hand_made_choices(self) -> None:
        jobs.set_slide_excluded(self.store, self.job_id, 4, True)
        jobs.reset_slides_excluded(self.store, self.job_id)
        switched = jobs.switch_level(self.store, self.job_id, "strict")
        assert switched is not None
        self.assertEqual([item["n"] for item in switched.included_slides], [1, 4])

    def test_switch_refused_for_an_ordinary_job_or_an_unprepared_level(self) -> None:
        self.assertIsNone(jobs.switch_level(self.store, self.job_id, "interval"))
        other = jobs.create_job(self.store, 1, jobs.SOURCE_YOUTUBE, "Other", source_url="https://youtu.be/y")
        jobs.claim_queued(self.store, 1)
        jobs.finish_job(self.store, other.id, 640, 360, DURATION, {}, [slide(1, {})])
        self.assertIsNone(jobs.switch_level(self.store, other.id, "loose"))
        self.assertEqual(len(jobs.get_job(self.store, other.id).shown_slides), 1)  # type: ignore[union-attr]

    def test_preview_is_exact(self) -> None:
        answer = detection.preview(self.cfg, self.job(), {"level": "relaxed"})
        self.assertTrue(answer["exact"])
        self.assertEqual(answer["estimate"], 4)
        self.assertEqual(len(answer["times"]), 4)

    def test_redetect_asks_for_every_level_only_for_a_plain_level(self) -> None:
        queued = jobs.redetect_job(self.store, self.job_id, {"level": "relaxed"}, all_levels=True)
        assert queued is not None
        self.assertTrue(queued.all_levels)
        self.assertTrue(levels.is_plain({"level": "loose"}))
        self.assertFalse(levels.is_plain({"level": "interval", "interval_sec": 10.0}))
        self.assertFalse(levels.is_plain({"level": "loose", "knobs": {"min_slide_sec": 1.0}}))


if __name__ == "__main__":
    unittest.main()
