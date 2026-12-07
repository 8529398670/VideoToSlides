"""Find more slides (per-job detection levels from a saved scan), the scan
timeline they rest on, and per-user YouTube cookies.

Run from the project root:  .venv/bin/python -m unittest discover -s app/tests -t .
"""
from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from app.core import db
from app.jobs import detection, files
from app.models import jobs, youtube_cookies
from app.pipeline import detect, levels, runner, scan
from app.pipeline import tunables as T
from app.sources import youtube


def synthetic_timeline(duration: float = 1200.0, step: float = 1 / 6) -> scan.Timeline:
    """A lecture: quiet slides with clear changes every ~40s, some fainter
    changes, and a talking-head stretch (constant mid-size changes) in the
    middle."""
    t = np.arange(step, duration, step)
    rng = np.random.default_rng(7)
    diff = rng.uniform(0.2, 0.8, t.size).astype(np.float32)
    for k, cut in enumerate(np.arange(20, duration, 40)):
        i = int(np.searchsorted(t, cut))
        if 400 <= cut <= 600:
            continue
        diff[i] = 12.0 if k % 3 else 3.6  # every third change is faint: found normally, not by strict
    talking = (t >= 400) & (t <= 600)
    diff[talking] = np.where(rng.random(talking.sum()) < 0.05, 4.0, 0.5)
    gradual = np.full(t.size, np.nan, dtype=np.float32)
    area = np.full(t.size, np.nan, dtype=np.float32)
    return scan.Timeline(t=t, diff=diff, gradual=gradual, area=area, window_sec=2.0)


def estimate(timeline: scan.Timeline, level: str, duration: float = 1200.0) -> int:
    with levels.applied(None):
        base = scan.candidates_from_timeline(timeline)
    choice = levels.clean({"level": level})
    with levels.applied(choice):
        interval = levels.interval_of(choice)
        cuts = [] if interval else scan.candidates_from_timeline(timeline)
        scenes, _, _ = detect.plan_captures(cuts, duration, interval, density_cuts=base)
    return len(scenes)


class TimelineTests(unittest.TestCase):
    def test_hard_cuts_and_min_gap(self) -> None:
        t = np.array([1.0, 1.2, 1.4, 5.0, 5.3], dtype=np.float64)
        diff = np.array([10.0, 10.0, 0.0, 10.0, 0.0], dtype=np.float32)
        nan = np.full(5, np.nan, dtype=np.float32)
        found = scan.candidates_from_timeline(scan.Timeline(t, diff, nan, nan, 2.0))
        # 1.2 is within MIN_GAP_SEC of 1.0.
        self.assertEqual([c["start_sec"] for c in found], [1.0, 5.0])

    def test_gradual_change_needs_area_and_a_quiet_window(self) -> None:
        t = np.array([1.0, 4.0, 4.5, 9.0], dtype=np.float64)
        diff = np.array([10.0, 0.5, 0.5, 0.5], dtype=np.float32)
        gradual = np.array([np.nan, 9.0, 9.0, 9.0], dtype=np.float32)
        area = np.array([np.nan, 0.5, 0.5, 0.01], dtype=np.float32)
        found = scan.candidates_from_timeline(scan.Timeline(t, diff, gradual, area, 2.0))
        # 4.0: a broad fade 3s after the cut. 4.5: held off (a cut 0.5s ago).
        # 9.0: too small an area.
        self.assertEqual([c["start_sec"] for c in found], [1.0, 4.0])

    def test_save_and_load(self) -> None:
        timeline = synthetic_timeline(60.0)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / runner.TIMELINE_FILE
            timeline.save(path)
            loaded = scan.Timeline.load(path)
        assert loaded is not None
        self.assertTrue(np.array_equal(loaded.t, timeline.t))
        self.assertTrue(np.array_equal(loaded.diff, timeline.diff))
        self.assertEqual(loaded.window_sec, timeline.window_sec)


class LevelTests(unittest.TestCase):
    def test_levels_find_more_as_they_loosen(self) -> None:
        timeline = synthetic_timeline()
        counts = [estimate(timeline, level) for level in ("strict", "default", "relaxed", "loose")]
        self.assertEqual(counts, sorted(counts), counts)
        self.assertLess(counts[0], counts[1])  # strict drops the faint changes
        self.assertLess(counts[2], counts[3])  # loose keeps the talking-head stretch

    def test_default_level_is_the_normal_pipeline(self) -> None:
        timeline = synthetic_timeline()
        cuts = scan.candidates_from_timeline(timeline)
        scenes = detect.merge_cut_bursts(detect.add_opening_slide(detect.suppress_noise_runs(cuts), cuts))
        self.assertEqual(estimate(timeline, "default"), len(scenes))

    def test_interval_spacing(self) -> None:
        scenes = detect.interval_scenes(95.0, 10.0)
        self.assertEqual([s["start_sec"] for s in scenes], [float(k * 10) for k in range(10)])
        _, times, _ = detect.plan_captures([], 95.0, 10.0)
        self.assertTrue(all(scene["start_sec"] < when < scene["start_sec"] + 10 for scene, when in zip(scenes, times)))

    def test_applied_puts_values_back(self) -> None:
        before = T.COARSE_DIFF_THRESH, T.NOISE_FILTER_ENABLED, T.MAX_BURST_SEC
        choice = levels.clean({"level": "loose", "knobs": {"noise_filter": False}})
        with levels.applied(choice):
            self.assertLess(T.COARSE_DIFF_THRESH, before[0])
            self.assertFalse(T.NOISE_FILTER_ENABLED)
            self.assertGreater(T.MAX_BURST_SEC, 0)
        self.assertEqual((T.COARSE_DIFF_THRESH, T.NOISE_FILTER_ENABLED, T.MAX_BURST_SEC), before)

    def test_burst_cap(self) -> None:
        cuts = [{"start_sec": 10 + 0.5 * k, "energy": 5.0} for k in range(40)]  # 20s of constant motion
        self.assertEqual(len(detect.merge_cut_bursts(cuts)), 1)
        with levels.applied({"level": "default", "knobs": {"max_burst_sec": 6.0}}):
            self.assertEqual(len(detect.merge_cut_bursts(cuts)), 4)

    def test_knobs_override_the_level(self) -> None:
        values = levels.resolve(levels.clean({"level": "relaxed", "knobs": {"min_slide_sec": 7}}))
        self.assertEqual(values["min_slide_sec"], 7.0)

    def test_clean_refuses_bad_choices(self) -> None:
        for bad in ({"level": "nope"}, {"level": "interval", "interval_sec": 0.5},
                    {"knobs": {"unknown": 1}}, {"knobs": {"coarse_diff_thresh": "x"}},
                    {"knobs": {"noise_filter": 1}}, {"knobs": {"region_min_diff": 5}}):
            with self.assertRaises(levels.DetectError, msg=str(bad)):
                levels.clean(bad)


class RedetectJobTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = db.open_store(root / "app.db", "0" * 64, False)
        self.cfg = SimpleNamespace(jobs_dir=root / "jobs")
        job = jobs.create_job(self.store, 1, jobs.SOURCE_YOUTUBE, "Lecture", source_url="https://youtu.be/x")
        jobs.claim_queued(self.store, 1)
        crop = {"box": [0.1, 0.1, 0.9, 0.9], "full_width": 1280, "full_height": 720}
        jobs.finish_job(self.store, job.id, 1024, 576, 1200.0, {"slides": 1},
                        [{"n": 1, "file": runner.slide_name(1), "start_sec": 0.0, "captured_sec": 5.0}], crop=crop)
        self.job_id = job.id

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_redetect_keeps_crop_and_reuses_the_scan(self) -> None:
        queued = jobs.redetect_job(self.store, self.job_id, {"level": "loose"})
        assert queued is not None
        self.assertEqual(queued.status, jobs.STATUS_QUEUED)
        self.assertEqual(queued.run, 2)
        self.assertTrue(queued.reuse_scan)
        self.assertEqual(queued.detect, {"level": "loose"})
        self.assertIsNotNone(queued.crop)
        self.assertEqual(queued.slides, [])

    def test_retry_scans_again_but_keeps_the_level(self) -> None:
        jobs.redetect_job(self.store, self.job_id, {"level": "relaxed"})
        jobs.claim_queued(self.store, 1)
        jobs.fail_job(self.store, self.job_id, "boom")
        retried = jobs.retry_job(self.store, self.job_id)
        assert retried is not None
        self.assertFalse(retried.reuse_scan)
        self.assertEqual(retried.detect, {"level": "relaxed"})

    def test_preview_without_a_saved_scan(self) -> None:
        job = jobs.get_job(self.store, self.job_id)
        assert job is not None
        answer = detection.preview(self.cfg, job, {"level": "relaxed"})
        self.assertFalse(answer["available"])

    def test_preview_values_apply_the_level_once(self) -> None:
        job = jobs.get_job(self.store, self.job_id)
        assert job is not None
        answer = detection.preview(self.cfg, job, {"level": "loose"})
        self.assertAlmostEqual(answer["values"]["coarse_diff_thresh"], round(T.COARSE_DIFF_THRESH * 0.35, 4))

    def test_preview_from_a_saved_scan(self) -> None:
        job = jobs.get_job(self.store, self.job_id)
        assert job is not None
        directory = files.job_dir(self.cfg, job.id)
        directory.mkdir(parents=True)
        synthetic_timeline().save(directory / runner.TIMELINE_FILE)
        default = detection.preview(self.cfg, job, {"level": "default"})
        loose = detection.preview(self.cfg, job, {"level": "loose"})
        self.assertTrue(default["available"])
        self.assertGreater(loose["estimate"], default["estimate"])
        self.assertEqual(len(loose["times"]), loose["estimate"])


def cookie_line(domain: str, name: str, value: str = "v", expires: int | None = None) -> str:
    expires = int(time.time()) + 86400 * 30 if expires is None else expires
    return "\t".join([domain, "TRUE", "/", "TRUE", str(expires), name, value])


class CookieTests(unittest.TestCase):
    def test_keeps_only_youtube_and_google(self) -> None:
        text = "\n".join([
            "# Netscape HTTP Cookie File",
            cookie_line(".youtube.com", "SAPISID", "secret"),
            cookie_line(".youtube.com", "PREF"),
            cookie_line(".google.com", "SID"),
            cookie_line(".example.com", "session"),
            cookie_line(".notyoutube.com", "SAPISID"),
        ])
        kept, count, expires_at = youtube_cookies.parse_text(text)
        self.assertEqual(count, 3)
        self.assertNotIn("example.com", kept)
        self.assertNotIn("notyoutube.com", kept)
        self.assertIsNotNone(expires_at)

    def test_signed_out_jar_is_refused(self) -> None:
        text = "\n".join(["# Netscape HTTP Cookie File", cookie_line(".youtube.com", "PREF"),
                          cookie_line(".youtube.com", "VISITOR_INFO1_LIVE")])
        with self.assertRaisesRegex(youtube_cookies.CookiesError, "signed in"):
            youtube_cookies.parse_text(text)

    def test_other_sites_only_is_refused(self) -> None:
        with self.assertRaisesRegex(youtube_cookies.CookiesError, "no YouTube"):
            youtube_cookies.parse_text("# Netscape HTTP Cookie File\n" + cookie_line(".example.com", "SID"))

    def test_expired_cookies_do_not_count(self) -> None:
        text = "# Netscape HTTP Cookie File\n" + cookie_line(".youtube.com", "SAPISID", expires=1000)
        with self.assertRaises(youtube_cookies.CookiesError):
            youtube_cookies.parse_text(text)

    def test_garbage_is_refused(self) -> None:
        for bad in ("", "   ", "not a cookie file at all"):
            with self.assertRaises(youtube_cookies.CookiesError):
                youtube_cookies.parse_text(bad)

    def test_pasted_cookies_txt_with_spaces_for_tabs(self) -> None:
        line = cookie_line(".youtube.com", "SAPISID").replace("\t", "    ")
        _, count, _ = youtube_cookies.parse_text("  \n" + line + "\n")
        self.assertEqual(count, 1)

    def test_json_export(self) -> None:
        exported = ('[{"domain": ".youtube.com", "name": "SAPISID", "value": "a", "path": "/", "secure": true,'
                    ' "expirationDate": 4102444800.5}, {"domain": ".example.com", "name": "x", "value": "y"},'
                    ' {"domain": ".google.com", "name": "SID", "value": "b", "session": true}]')
        kept, count, expires_at = youtube_cookies.parse_text(exported)
        self.assertEqual(count, 2)
        self.assertNotIn("example.com", kept)
        self.assertEqual(expires_at.year, 2100)
        with self.assertRaises(youtube_cookies.CookiesError):
            youtube_cookies.parse_text("[not json")

    def test_cookie_header(self) -> None:
        kept, count, expires_at = youtube_cookies.parse_text("cookie: PREF=f6=4; SAPISID=abc/def; SID=g=h")
        self.assertEqual(count, 3)
        self.assertIn(".youtube.com\tTRUE\t/\tTRUE\t\tSID\tg=h", kept)
        self.assertIsNone(expires_at)
        with self.assertRaisesRegex(youtube_cookies.CookiesError, "signed in"):
            youtube_cookies.parse_text("PREF=1; VISITOR_INFO1_LIVE=2")

    def test_header_is_optional(self) -> None:
        _, count, _ = youtube_cookies.parse_text(cookie_line(".youtube.com", "SAPISID"))
        self.assertEqual(count, 1)

    def test_store_refresh_and_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = db.open_store(Path(tmp) / "app.db", "0" * 64, False)
            text, count, expires_at = youtube_cookies.parse_text(cookie_line(".youtube.com", "SAPISID", "one"))
            youtube_cookies.save(store, 5, text, count, expires_at, youtube_cookies.SOURCE_UPLOAD)
            self.assertNotIn("cookies_txt", youtube_cookies.get(store, 5).to_public())
            youtube_cookies.set_stale(store, 5, text, True)
            self.assertTrue(youtube_cookies.get(store, 5).stale)
            rotated = "# Netscape HTTP Cookie File\n" + cookie_line(".youtube.com", "SAPISID", "two") + "\n"
            youtube_cookies.refresh(store, 5, text, rotated)
            self.assertIn("two", youtube_cookies.cookies_for(store, 5))
            # A refresh for cookies the user has since replaced is ignored.
            youtube_cookies.refresh(store, 5, text, rotated.replace("two", "three"))
            self.assertNotIn("three", youtube_cookies.cookies_for(store, 5))
            youtube_cookies.delete(store, 5)
            self.assertIsNone(youtube_cookies.cookies_for(store, 5))

    def test_cookie_file_is_private_and_removed(self) -> None:
        sign_in = youtube.SignIn("# Netscape HTTP Cookie File\n")
        with tempfile.TemporaryDirectory() as tmp:
            with youtube._cookie_file(sign_in, Path(tmp)) as path:
                assert path is not None
                self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
                Path(path).write_text("# Netscape HTTP Cookie File\nrotated\n")
            self.assertFalse(Path(path).exists())
        self.assertIn("rotated", sign_in.updated or "")

    def test_sign_in_errors_are_flagged(self) -> None:
        failure = youtube._failure(Exception("ERROR: Sign in to confirm you're not a bot"), None)
        self.assertTrue(failure.signed_out)
        self.assertIn("YouTube sign-in", str(failure))
        self.assertFalse(youtube._failure(Exception("ERROR: Video unavailable"), None).signed_out)


if __name__ == "__main__":
    unittest.main()
