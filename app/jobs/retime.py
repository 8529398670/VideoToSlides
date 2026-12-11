"""Moving a finished slide to another frame of its video (Review -> Adjust
time), and the previews shown while choosing one.

Previews come from the quickest video at hand: the job's local copy (the
small scan copy a YouTube job keeps, or an upload kept with keep_source),
else the stream straight from YouTube. The frame that becomes the slide
comes from the best one: a full-resolution file on disk, else the
full-resolution stream; the scan copy only when the stream fails, scaled
to the slide size like the worker's own fallback.

The first move keeps the detected capture in slides_detected/, so going
back to the detected time needs no video at all.

Times snap to the frame grid of the video the slides were captured from:
frame k is at k / fps.
"""
from __future__ import annotations

import shutil
import tempfile
import threading
import time
from pathlib import Path

from PIL import Image

from app.core.config import Config
from app.core.db import Store
from app.jobs import files, worker
from app.models import jobs
from app.pipeline import crop, extract, probe, runner
from app.sources import youtube

DEFAULT_FPS = 30.0
PREVIEW_WIDTH = 960
PREVIEW_QUALITY = 80
# A signed stream URL lasts hours; resolving one takes seconds.
STREAM_TTL_SECONDS = 600
# ffmpeg processes for previews at once, across every user.
PREVIEW_GRABS = 2

LOCAL = "local"
STREAM = "stream"

# Keyed by (instance, job id): job ids are counted per instance, so a job
# id alone would hand one instance's stream to another's job.
_streams: dict[tuple[str, int], tuple[float, youtube.Stream]] = {}
_streams_lock = threading.Lock()
_previews = threading.BoundedSemaphore(PREVIEW_GRABS)
_moves = threading.Lock()


class RetimeError(Exception):
    """Why a slide can't be moved right now. The message is safe to show."""


def availability(store: Store, job: jobs.Job) -> str | None:
    """Where frames for this job can come from: LOCAL, STREAM, or None when
    the video is gone (an upload that was not kept)."""
    if _local_video(store, job) is not None:
        return LOCAL
    if job.source_kind == jobs.SOURCE_YOUTUBE and job.source_url:
        return STREAM
    return None


def _tmp(store: Store) -> Path:
    return files.tmp_dir(store)


def _local_video(store: Store, job: jobs.Job) -> Path | None:
    return files.source_path(store, job.id, job.source_file)


def _full_video(store: Store, job: jobs.Job) -> Path | None:
    """A full-resolution video on disk: a kept full download, or a kept
    source that is not the scan copy."""
    found = worker.existing_full(files.job_dir(store, job.id))
    if found is not None:
        return found
    local = _local_video(store, job)
    return local if local is not None and not worker.is_scan_copy(local.name) else None


def _stream(cfg: Config, store: Store, job: jobs.Job) -> youtube.Stream:
    now = time.monotonic()
    with _streams_lock:
        cached = _streams.get((store.scope, job.id))
        if cached is not None and now - cached[0] < STREAM_TTL_SECONDS:
            return cached[1]
    if job.source_kind != jobs.SOURCE_YOUTUBE or not job.source_url:
        raise RetimeError("this video is no longer on the server -- run it again with the video to move slides")
    sign_in = worker.sign_in_for(store, job.user_id)
    try:
        stream = youtube.resolve_stream(job.source_url, cfg.youtube_max_height, sign_in, files.tmp_dir(store))
    except youtube.YouTubeError as failure:
        worker.after_youtube(store, job.user_id, sign_in, failure)
        raise RetimeError(f"YouTube refused the video: {failure}") from None
    worker.after_youtube(store, job.user_id, sign_in)
    with _streams_lock:
        _streams[(store.scope, job.id)] = (time.monotonic(), stream)
    return stream


def fps_of(cfg: Config, store: Store, job: jobs.Job) -> float:
    """The capture video's frame rate. Older jobs learn it here, once."""
    if job.fps:
        return job.fps
    found = 0.0
    video = _full_video(store, job) or _local_video(store, job)
    if video is not None:
        try:
            found = probe.get_video_info(str(video)).fps
        except probe.ProbeError:
            found = 0.0
    if not found:
        with _streams_lock:
            cached = _streams.get((store.scope, job.id))
        if cached is not None and cached[1].fps:
            found = float(cached[1].fps)
    if not found:
        return DEFAULT_FPS
    jobs.set_fps(store, job.id, found)
    return found


def snap(sec: float, fps: float) -> tuple[int, float]:
    """The frame nearest `sec`, and its time."""
    frame = max(0, round(float(sec) * fps))
    return frame, round(frame / fps, 3)


def _seek(frame: int, fps: float) -> float:
    """Where to seek for exactly frame k: ffmpeg keeps the first frame at
    or after the seek time, so half a frame early lands on k."""
    return max(0.0, (frame - 0.5) / fps)


def _grab(cfg: Config, store: Store, job: jobs.Job, frame: int, fps: float, out: Path, full: bool) -> None:
    """Write frame k to `out`. full: from the best video there is (for the
    slide); otherwise from the quickest (for a preview)."""
    seek = _seek(frame, fps)
    local = _local_video(store, job)
    best = _full_video(store, job) if full else local
    if best is not None and extract.grab_frame(["-i", str(best)], seek, out):
        return
    if job.source_kind == jobs.SOURCE_YOUTUBE and job.source_url:
        stream = _stream(cfg, store, job)
        if extract.grab_frame(stream.ffmpeg_input(), seek, out):
            return
        with _streams_lock:  # a stale signature: resolve afresh next time
            _streams.pop((store.scope, job.id), None)
    if local is not None and local != best and extract.grab_frame(["-i", str(local)], seek, out):
        return
    if availability(store, job) is None:
        raise RetimeError("this video is no longer on the server -- run it again with the video to move slides")
    raise RetimeError("could not read that frame of the video")


def preview(cfg: Config, store: Store, job: jobs.Job, sec: float) -> bytes:
    """A JPEG of the frame at `sec`, cut to the job's crop, for choosing."""
    if job.status != jobs.STATUS_READY:
        raise RetimeError("only a finished job's slides can be moved")
    fps = fps_of(cfg, store, job)
    frame, _ = snap(sec, fps)
    if job.duration_sec and frame / fps > job.duration_sec:
        frame, _ = snap(job.duration_sec, fps)
    with _previews, tempfile.TemporaryDirectory(dir=_tmp(store)) as work:
        out = Path(work) / "frame.jpg"
        _grab(cfg, store, job, frame, fps, out, full=False)
        with Image.open(out) as image:
            image = image.convert("RGB")
            if job.crop:
                image = image.crop(crop.pixel_box(tuple(job.crop["box"]), image.width, image.height))
            if image.width > PREVIEW_WIDTH:
                image = image.resize((PREVIEW_WIDTH, max(1, round(image.height * PREVIEW_WIDTH / image.width))),
                                     Image.LANCZOS)
            image.save(out, "JPEG", quality=PREVIEW_QUALITY)
        return out.read_bytes()


def move(cfg: Config, store: Store, job_id: int, n: int, sec: float | None) -> jobs.Job:
    """Make slide n show the frame at `sec`, or with None, the frame
    detection chose. Rewrites its uncropped capture, its slide (cut to the
    crop) and its thumbnail, then records the time."""
    with _moves:
        job = jobs.get_job(store, job_id)
        if job is None or job.status != jobs.STATUS_READY:
            raise RetimeError("only a finished job's slides can be moved")
        if any(state.get("status") == jobs.EXPORT_WORKING for state in job.exports.values()):
            raise RetimeError("a deck is being made from these slides -- move them when it is done")
        slide = next((slide for slide in job.slides if slide["n"] == n), None)
        if slide is None:
            raise KeyError(n)
        directory = files.job_dir(store, job.id)
        name = slide["file"]
        frame_path = runner.frames_dir(directory) / name
        backup = directory / runner.SLIDES_DETECTED_DIR / name
        with Image.open(frame_path) as current:
            size = current.size

        if sec is None:
            if "auto_captured_sec" not in slide:
                return job
            target = float(slide["auto_captured_sec"])
            if backup.is_file():
                shutil.copyfile(backup, frame_path)
            else:
                _capture(cfg, store, job, target, frame_path, size)
        else:
            fps = fps_of(cfg, store, job)
            _, target = snap(sec, fps)
            if job.duration_sec and target > job.duration_sec:
                raise RetimeError("that time is past the end of the video")
            if not backup.is_file():
                backup.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(frame_path, backup)
            _capture(cfg, store, job, target, frame_path, size)

        if job.crop:
            crop.crop_image(frame_path, files.slides_dir(store, job.id) / name, tuple(job.crop["box"]))
        extract.make_thumbnail(frame_path, files.thumbs_dir(store, job.id) / name)
        updated = jobs.set_slide_time(store, job.id, n, target)
        if updated is None:
            raise RetimeError("the job changed while the slide was being moved -- try again")
        if sec is None:
            backup.unlink(missing_ok=True)
        return updated


def _capture(cfg: Config, store: Store, job: jobs.Job, sec: float, target: Path, size: tuple[int, int]) -> None:
    """Grab the frame at `sec` over `target`, at the slides' size (decks
    assume one size, and a fallback frame may be smaller)."""
    fps = fps_of(cfg, store, job)
    frame, _ = snap(sec, fps)
    with tempfile.TemporaryDirectory(dir=_tmp(store)) as work:
        out = Path(work) / "frame.jpg"
        _grab(cfg, store, job, frame, fps, out, full=True)
        extract.match_size(out, size)
        shutil.move(str(out), target)
