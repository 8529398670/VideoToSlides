"""The full-resolution video of a two-pass YouTube job, downloaded in the
background while the scan copy is scanned (worker.FullDownload).

Run from the project root:  .venv/bin/python -m unittest discover -s app/tests -t .
"""
from __future__ import annotations

import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from app.core import db
from app.jobs import worker
from app.models import jobs
from app.sources import youtube


class FullDownloadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.store = db.open_store(root / "app.db", "0" * 64, False)
        self.directory = root / "job"
        self.directory.mkdir()
        self.cfg = SimpleNamespace(youtube_max_height=1080, youtube_scan_height=360, tmp_dir=root / "tmp")
        self.job = jobs.create_job(self.store, 1, jobs.SOURCE_YOUTUBE, "t", source_url="https://youtu.be/x")
        self.reports: list[tuple[str, float]] = []

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def report(self, stage: str, fraction: float) -> None:
        self.reports.append((stage, fraction))

    def fake_download(self, release: threading.Event | None = None, fail: bool = False):
        def download(url, target_dir, temp_dir, height, on_progress, sign_in=None, name="source", **_):
            self.assertEqual((name, height), (worker.FULL_STEM, 1080))
            self.assertTrue(temp_dir.is_dir())
            on_progress(0.5)
            if release is not None:
                release.wait(5)
            if fail:
                raise youtube.YouTubeError("nope")
            path = target_dir / f"{name}.mp4"
            path.write_bytes(b"video")
            return path, "title"
        return download

    def test_waits_for_the_download_and_returns_the_file(self) -> None:
        release = threading.Event()
        with mock.patch.object(youtube, "download", self.fake_download(release)):
            full = worker.FullDownload(self.cfg, self.store, self.job, self.directory)
            resolve = worker.full_resolution(self.cfg, self.store, self.job, full, self.report)
            threading.Timer(1.2, release.set).start()
            found = resolve()
        self.assertEqual(found, self.directory / "full.mp4")
        self.assertTrue(found.is_file())
        self.assertIn((jobs.STATUS_DOWNLOADING, 0.5), self.reports)
        self.assertFalse((self.directory / worker.FULL_TEMP_DIR).exists())

    def test_a_finished_download_from_an_earlier_run_is_reused(self) -> None:
        (self.directory / "full.webm").write_bytes(b"video")
        with mock.patch.object(youtube, "download", side_effect=AssertionError("downloaded again")):
            full = worker.FullDownload(self.cfg, self.store, self.job, self.directory)
        self.assertTrue(full.done)
        self.assertEqual(full.wait(lambda fraction: None), self.directory / "full.webm")

    def test_a_failed_download_falls_back_to_the_stream(self) -> None:
        stream = youtube.Stream(url="https://example.invalid/v", headers={}, width=1920, height=1080)
        with mock.patch.object(youtube, "download", self.fake_download(fail=True)), \
                mock.patch.object(youtube, "resolve_stream", return_value=stream):
            full = worker.FullDownload(self.cfg, self.store, self.job, self.directory)
            found = worker.full_resolution(self.cfg, self.store, self.job, full, self.report)()
        self.assertIs(found, stream)
        self.assertIsInstance(full.error, youtube.YouTubeError)

    def test_only_scan_copies_want_the_full_video(self) -> None:
        self.assertTrue(worker.wants_full(self.cfg, self.job, None))
        self.assertTrue(worker.wants_full(self.cfg, self.job, Path("scan.mp4")))
        self.assertFalse(worker.wants_full(self.cfg, self.job, Path("source.mp4")))
        self.cfg.youtube_scan_height = 0
        self.assertFalse(worker.wants_full(self.cfg, self.job, None))
        upload = jobs.create_job(self.store, 1, jobs.SOURCE_UPLOAD, "u", source_file="source.mp4")
        self.assertFalse(worker.wants_full(self.cfg, upload, Path("scan.mp4")))


if __name__ == "__main__":
    unittest.main()
