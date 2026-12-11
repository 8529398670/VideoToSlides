"""`python -m app worker <iid> <job_id>` -- turn one job's video into slides.
`python -m app worker <iid> <job_id> fetch` -- only download its YouTube
video, ahead of its turn (the dispatcher runs these while others are
processed).

Started by the dispatcher, one process per job, never by hand (though running
it by hand against a job in the "starting" state works, which is useful when
debugging the pipeline). <iid> is the instance the job is in: the worker
opens that instance's database, the same one the server has open -- SQLite's
WAL mode allows that -- and only that instance's files, and reports progress
through the job model, so the rules there (a cancel always wins) hold here
too. It holds the instance the way the server does (instances.Manager), so a
restore of that instance waits for it, and an archived one is refused.

A separate process rather than a thread in the server: the scan keeps every
core busy for minutes, a crash in a decoder takes down only this job, and
cancelling is killing a process group rather than asking a thread nicely.
"""
from __future__ import annotations

import shutil
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Callable

from app.core import config, db, instances, machine, settings
from app.models import settings as settings_model
from app.jobs import files
from app.models import jobs
from app.models import youtube_cookies
from app.pipeline import levels, probe, runner
from app.pipeline import tunables as T
from app.pipeline.probe import ProbeError
from app.sources import youtube

PROGRESS_WRITE_INTERVAL = 0.5


class WorkerError(Exception):
    """A failure whose message is meant for the person who started the job."""


def throttled_fetch_reporter(store: db.Store, job_id: int) -> Callable[[float], None]:
    last = {"at": 0.0}

    def report(fraction: float) -> None:
        now = time.monotonic()
        if now - last["at"] < PROGRESS_WRITE_INTERVAL and fraction < 1.0:
            return
        last["at"] = now
        jobs.set_fetch_progress(store, job_id, fraction)

    return report


SCAN_STEM = "scan"
# The full-resolution video of a two-pass job, downloaded while the scan
# copy is scanned, and the folder its partial files are written to.
FULL_STEM = "full"
FULL_TEMP_DIR = ".full-download"
FULL_WAIT_INTERVAL = 0.5


def two_pass(cfg: config.Config) -> bool:
    """Whether YouTube videos are downloaded as a small scan copy to find
    the slides in, with the full-resolution video downloaded alongside it
    for capturing them."""
    return 0 < cfg.youtube_scan_height < cfg.youtube_max_height


def is_scan_copy(source_file: str | None) -> bool:
    return bool(source_file) and source_file.split(".")[0] == SCAN_STEM


def sign_in_for(store: db.Store, user_id: int) -> youtube.SignIn | None:
    cookies_txt = youtube_cookies.cookies_for(store, user_id)
    return youtube.SignIn(cookies_txt) if cookies_txt else None


def after_youtube(store: db.Store, user_id: int, sign_in: youtube.SignIn | None,
                  error: youtube.YouTubeError | None = None) -> None:
    """Keep what a yt-dlp call learned about the user's cookies: the jar it
    rewrote, and whether YouTube still took them as signed in."""
    if sign_in is None:
        return
    if sign_in.updated:
        youtube_cookies.refresh(store, user_id, sign_in.cookies_txt, sign_in.updated)
    youtube_cookies.set_stale(store, user_id, sign_in.cookies_txt, error is not None and error.signed_out)


def download_video(cfg: config.Config, store: db.Store, job: jobs.Job, directory,
                   on_progress: Callable[[float], None]):
    """Download a YouTube job's video: the scan copy, or the whole video
    when two-pass is off. Returns (path, title)."""
    assert job.source_url
    sign_in = sign_in_for(store, job.user_id)
    if two_pass(cfg):
        height, name, smallest = cfg.youtube_scan_height, SCAN_STEM, True
    else:
        height, name, smallest = cfg.youtube_max_height, files.SOURCE_STEM, False
    try:
        found = youtube.download(job.source_url, directory, files.tmp_dir(store), height, on_progress,
                                 sign_in=sign_in, name=name, smallest_fallback=smallest)
    except youtube.YouTubeError as error:
        after_youtube(store, job.user_id, sign_in, error)
        raise
    after_youtube(store, job.user_id, sign_in)
    return found


def existing_full(directory: Path) -> Path | None:
    """A finished full-resolution download left by an earlier run (kept
    with keep_source, or by a run that failed). yt-dlp writes partial files
    to FULL_TEMP_DIR and moves the video here only once it is complete."""
    found = sorted(path for path in directory.glob(f"{FULL_STEM}.*") if path.is_file())
    return found[0] if found else None


class FullDownload:
    """Downloads a two-pass job's full-resolution video in a background
    thread, so it arrives while the scan copy is downloaded and scanned;
    the slides are then captured from it locally, in parallel, instead of
    one by one from YouTube. A daemon thread: if the job ends first (fails,
    or is cancelled), the worker process exits and takes the download
    with it, and the next run clears its partial files."""

    def __init__(self, cfg: config.Config, store: db.Store, job: jobs.Job, directory: Path) -> None:
        self.progress = 0.0
        self.path: Path | None = existing_full(directory)
        self.error: Exception | None = None
        self._done = threading.Event()
        if self.path is not None:
            self.progress = 1.0
            self._done.set()
            return
        self._args = (cfg, store, job, directory)
        threading.Thread(target=self._run, name=f"full-download-{job.id}", daemon=True).start()

    def _on_progress(self, fraction: float) -> None:
        self.progress = fraction

    def _run(self) -> None:
        cfg, store, job, directory = self._args
        assert job.source_url
        temp = directory / FULL_TEMP_DIR
        shutil.rmtree(temp, ignore_errors=True)
        temp.mkdir(parents=True, exist_ok=True)
        sign_in = sign_in_for(store, job.user_id)
        try:
            path, _ = youtube.download(job.source_url, directory, temp, cfg.youtube_max_height,
                                       self._on_progress, sign_in=sign_in, name=FULL_STEM)
            after_youtube(store, job.user_id, sign_in)
            self.path = path
        except youtube.YouTubeError as error:
            after_youtube(store, job.user_id, sign_in, error)
            self.error = error
        except Exception as error:  # noqa: BLE001 -- the stream is the fallback
            self.error = error
        finally:
            shutil.rmtree(temp, ignore_errors=True)
            self._done.set()

    @property
    def done(self) -> bool:
        return self._done.is_set()

    def wait(self, on_progress: Callable[[float], None]) -> Path | None:
        while not self._done.wait(FULL_WAIT_INTERVAL):
            on_progress(self.progress)
        return self.path


def wants_full(cfg: config.Config, job: jobs.Job, source: Path | None) -> bool:
    """Whether this run scans a small copy and so needs the full video:
    it has one already, or is about to download one."""
    if job.source_kind != jobs.SOURCE_YOUTUBE or not job.source_url:
        return False
    return is_scan_copy(source.name) if source is not None else two_pass(cfg)


def full_resolution(cfg: config.Config, store: db.Store, job: jobs.Job, full: FullDownload | None,
                    report: Callable[[str, float], None]):
    """Where to capture the full-resolution frames from: the background
    download, waited for; or, if it failed, the stream straight from
    YouTube (slow: one request per frame). None when there is no scan copy."""
    if full is None:
        return None

    def resolve() -> Path | youtube.Stream:
        if not full.done:
            log(job.id, "waiting for the full-resolution download to finish")
        path = full.wait(lambda fraction: report(jobs.STATUS_DOWNLOADING, fraction))
        if path is not None:
            return path
        log(job.id, f"full-resolution download failed, capturing from the stream instead: {full.error}")
        sign_in = sign_in_for(store, job.user_id)
        try:
            stream = youtube.resolve_stream(job.source_url, cfg.youtube_max_height, sign_in, files.tmp_dir(store))
        except youtube.YouTubeError as error:
            after_youtube(store, job.user_id, sign_in, error)
            raise
        after_youtube(store, job.user_id, sign_in)
        return stream

    return resolve


def capture_fps(scan_fps: float, full: FullDownload | None) -> float:
    """The frame rate of the video the slides were captured from: the full
    download's when there is one (a scan copy can have a lower rate)."""
    if full is not None and full.path is not None and full.path.is_file():
        try:
            return probe.get_video_info(str(full.path)).fps
        except ProbeError:
            pass
    return scan_fps


def fetch(cfg: config.Config, store: db.Store, job: jobs.Job) -> None:
    """Download the video into the job's directory and put the job back in
    the queue, ready to process. A cancel meanwhile wins: the download is
    then thrown away (and the process is usually killed before this)."""
    if not job.source_url:
        raise WorkerError("the job has no YouTube link")
    directory = files.job_dir(store, job.id)
    directory.mkdir(parents=True, exist_ok=True)
    source, title = download_video(cfg, store, job, directory, throttled_fetch_reporter(store, job.id))
    if jobs.finish_fetch(store, job.id, source.name, title):
        log(job.id, f"downloaded ahead {title!r}")
    else:
        source.unlink(missing_ok=True)


def throttled_reporter(store: db.Store, job_id: int) -> Callable[[str, float], None]:
    """Progress arrives from several threads, many times a second. Write a
    stage change at once and otherwise at most twice a second."""
    lock = threading.Lock()
    last = {"stage": "", "at": 0.0}

    def report(stage: str, fraction: float) -> None:
        now = time.monotonic()
        with lock:
            if stage == last["stage"] and now - last["at"] < PROGRESS_WRITE_INTERVAL and fraction < 1.0:
                return
            last["stage"], last["at"] = stage, now
        jobs.set_stage(store, job_id, stage, fraction)

    return report


def log(job_id: int, message: str) -> None:
    print(f"[job {job_id}] {message}", flush=True)


def process(cfg: config.Config, store: db.Store, job: jobs.Job) -> None:
    directory = files.job_dir(store, job.id)
    directory.mkdir(parents=True, exist_ok=True)
    report = throttled_reporter(store, job.id)

    source = files.source_path(store, job.id, job.source_file)
    # Started first, so it shares the time the scan copy takes to download.
    full = FullDownload(cfg, store, job, directory) if wants_full(cfg, job, source) else None
    if source is None:
        if job.source_kind != jobs.SOURCE_YOUTUBE or not job.source_url:
            raise WorkerError("the uploaded video is no longer on the server -- upload it again")
        report(jobs.STATUS_DOWNLOADING, 0.0)
        source, title = download_video(cfg, store, job, directory,
                                       lambda fraction: report(jobs.STATUS_DOWNLOADING, fraction))
        jobs.set_source(store, job.id, source.name, title)
        log(job.id, f"downloaded {title!r}")

    if job.detect:
        log(job.id, f"detection: {job.detect}")
    # Every level at once, when asked for (Find more slides) or when an
    # admin made it the default (Settings); only a plain level can be.
    all_levels = (job.all_levels or T.ALL_LEVELS) and levels.is_plain(job.detect)
    if all_levels:
        log(job.id, "capturing for every detection level")
    scan_workers, extract_workers = machine.worker_plan(cfg)
    result = runner.process_video(
        source, directory, scan_workers, extract_workers, report,
        log=lambda message: log(job.id, message),
        reuse_scan=job.reuse_scan, detect_choice=job.detect,
        full_resolution=full_resolution(cfg, store, job, full, report),
        all_levels=all_levels,
    )
    # A crop set in Review survives running the video again.
    crop = None
    if job.crop and result.slides:
        full_size = (result.width, result.height)
        result.width, result.height = runner.recrop(directory, [s.file for s in result.slides], tuple(job.crop["box"]))
        crop = runner.crop_record(tuple(job.crop["box"]), *full_size)
    finished = jobs.finish_job(
        store, job.id, result.width, result.height, result.duration_sec, result.counts,
        [
            {"n": s.n, "file": s.file, "start_sec": s.start_sec, "captured_sec": s.captured_sec,
             "energy": s.energy, "build_step": s.build_step, **({"levels": s.levels} if s.levels else {})}
            for s in result.slides
        ],
        crop=crop, fps=capture_fps(result.fps, full), all_levels=result.all_levels,
    )
    if not finished:
        log(job.id, "cancelled before it finished; result discarded")
        return
    log(job.id, f"done: {len(result.slides)} slides")
    # A scan copy is small and is what lets Review re-detect without
    # downloading again, so it stays; a full video only with keep_source.
    if not cfg.jobs_keep_source and not is_scan_copy(source.name):
        files.delete_source(store, job.id, source.name)
        jobs.set_source(store, job.id, None)
    if not cfg.jobs_keep_source and full is not None and full.path is not None:
        full.path.unlink(missing_ok=True)


USAGE = "usage: python -m app worker <instance id> <job_id> [fetch]"


def run(arguments: list[str]) -> None:
    if (not 2 <= len(arguments) <= 3 or not instances.valid_iid(arguments[0]) or not arguments[1].isdigit()
            or arguments[2:] not in ([], ["fetch"])):
        raise SystemExit(USAGE)
    iid, job_id = arguments[0], int(arguments[1])
    fetching = arguments[2:] == ["fetch"]
    cfg = config.load()
    # The server moves a database from before instances on its first start;
    # a worker never does.
    if not instances.control_path(cfg.app_dir).is_file():
        raise SystemExit(f"no {instances.CONTROL_FILE_NAME} in {cfg.app_dir}: start the server first")
    manager = instances.Manager.open(cfg)
    try:
        # What the owner changed in Video settings (the whole server's, in
        # control.db), as of this job's start.
        overrides = settings_model.get_overrides(manager.control)
        settings.apply_tunables(overrides)
        cfg = settings.apply_config(cfg, overrides)
        try:
            store, release = manager.acquire(iid)
        except instances.InstanceError:
            # Archived, deleted or being restored since the job was claimed:
            # the next start of the server requeues it.
            return
        try:
            run_job(cfg, store, job_id, fetching)
        finally:
            release()
    finally:
        manager.close()


def run_job(cfg: config.Config, store: db.Store, job_id: int, fetching: bool) -> None:
    """One job, in the instance database it belongs to."""
    job = jobs.get_job(store, job_id)
    if fetching:
        if job is None or job.status != jobs.STATUS_FETCHING:
            return
        if cfg.jobs_low_priority:
            machine.lower_priority()
        try:
            fetch(cfg, store, job)
        except (WorkerError, youtube.YouTubeError) as error:
            log(job_id, f"download failed: {error}")
            jobs.fail_fetch(store, job_id, str(error))
        except Exception as error:  # noqa: BLE001
            traceback.print_exc(file=sys.stderr)
            jobs.fail_fetch(store, job_id, f"download failed ({type(error).__name__}) -- see the server log")
        return
    if job is None or job.status != jobs.STATUS_STARTING:
        # Claimed by the dispatcher, then cancelled before this process got
        # here -- nothing to do.
        return

    if cfg.jobs_low_priority:
        machine.lower_priority()
    try:
        process(cfg, store, job)
    except (WorkerError, ProbeError, youtube.YouTubeError) as error:
        log(job_id, f"failed: {error}")
        jobs.fail_job(store, job_id, str(error))
    except Exception as error:  # noqa: BLE001 -- anything else is a bug; record it and keep the detail in the log
        traceback.print_exc(file=sys.stderr)
        jobs.fail_job(store, job_id, f"processing failed ({type(error).__name__}) -- see the server log")
