"""Jobs: one video on its way to becoming a folder of slide images.

A job is created by an upload finishing or a YouTube URL being submitted,
picked up by the dispatcher (app/jobs/dispatcher.py), and run by a worker
process (app/jobs/worker.py) that reports progress here. The files live in
<storage>/jobs/<id>/; this record is everything else.

Status moves one way: queued -> starting -> [downloading] -> scanning ->
extracting -> filtering -> ready, or to failed/cancelled from any active
state. Retry puts a failed or cancelled job back to queued.

A YouTube video is normally downloaded ahead of time, while other videos are
being processed: queued -> fetching (a download-only worker) -> queued again
with its video on disk, and only then claimed for processing. "downloading"
remains for a worker that has to fetch the video itself.

Every change goes through store.update_value, and every mutate function
checks the status it expects first. That matters here more than anywhere
else in the app: the worker process and the web server both write these
records, and a progress update arriving just after a cancel must not
resurrect the job.

Deleting is soft, like deleting an API key: the job is cancelled if it was
running, leaves every listing, and can be put back for RESTORE_WINDOW, with
its files. The hourly purge then removes the record and the files.
"""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Callable

from app.core.db import BUCKET_JOBS, Record, Store, Transaction
from app.models import RestoreGoneError, deleted_long_ago, from_iso, mark_deleted, to_iso, unmark_deleted, users, utc_now

STATUS_QUEUED = "queued"
STATUS_FETCHING = "fetching"
STATUS_STARTING = "starting"
STATUS_DOWNLOADING = "downloading"
STATUS_SCANNING = "scanning"
STATUS_EXTRACTING = "extracting"
STATUS_FILTERING = "filtering"
STATUS_READY = "ready"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"

# A worker process owns the job while it is in one of these.
RUNNING_STATUSES = (STATUS_STARTING, STATUS_DOWNLOADING, STATUS_SCANNING, STATUS_EXTRACTING, STATUS_FILTERING)
ACTIVE_STATUSES = (STATUS_QUEUED, STATUS_FETCHING) + RUNNING_STATUSES
# A ready job can be run again too -- to pick up pipeline improvements. Its
# slides and exclusions are replaced.
RETRYABLE_STATUSES = (STATUS_FAILED, STATUS_CANCELLED, STATUS_READY)

SOURCE_UPLOAD = "upload"
SOURCE_YOUTUBE = "youtube"

EXPORT_PPTX = "pptx"
EXPORT_GSLIDES = "gslides"
EXPORT_PDF = "pdf"
EXPORT_KINDS = (EXPORT_PPTX, EXPORT_GSLIDES, EXPORT_PDF)

EXPORT_WORKING = "working"
EXPORT_DONE = "done"
EXPORT_FAILED = "failed"

# The file id inside a Google Slides link, for decks exported before the id
# was recorded on its own.
SLIDES_ID_PATTERN = re.compile(r"/presentation/d/([A-Za-z0-9_-]+)")

TITLE_MAX = 200
ERROR_MAX = 500


@dataclass
class Job:
    id: int
    user_id: int
    title: str
    source_kind: str
    status: str
    created_at: datetime
    updated_at: datetime
    source_url: str | None = None
    # Display label grouping the jobs from one playlist or one dropped folder.
    batch: str | None = None
    # For a video added as part of a YouTube playlist or channel tab:
    # {"title", "url", "index", "video_url"} -- the playlist's page, the
    # video's position in it, and a link that opens the video inside the
    # playlist (None for a channel tab). The deck's notes carry these.
    playlist: dict[str, Any] | None = None
    # The video's filename inside the job directory, while it exists.
    source_file: str | None = None
    progress: float = 0.0
    error: str | None = None
    # Bumped every time the job (re)runs. Image URLs carry it, so a retried
    # job's slides are never served from the browser's cache of the last run.
    run: int = 1
    width: int | None = None
    height: int | None = None
    duration_sec: float | None = None
    # Frames per second of the video the slides were captured from, for
    # stepping a slide's time one frame at a time. None for jobs from
    # before it was kept.
    fps: float | None = None
    counts: dict[str, int] = field(default_factory=dict)
    # [{n, file, start_sec, captured_sec, energy, build_step, excluded,
    #   auto_excluded, auto_captured_sec?, v?, levels?, touched?}]
    # auto_excluded is the choice detection made, so Review can put every
    # slide back to it. auto_captured_sec is the detected time, kept once
    # the slide is moved to another frame; v counts those moves, and image
    # URLs carry it. levels (all_levels jobs): {level: {"build", "start"}}
    # for each level that keeps the slide; touched: left out or brought back
    # by hand, so switching level keeps that choice.
    slides: list[dict[str, Any]] = field(default_factory=list)
    # {"pptx" | "pdf": {"status", "error", "at"}, "gslides": {"status", "error", "url", "at"}}
    exports: dict[str, dict[str, Any]] = field(default_factory=dict)
    # The job's Google Slides deck: {"file_id", "url"}. Kept apart from
    # `exports`, which re-runs and new exports reset, so converting again
    # replaces this deck instead of making another, and deleting the job can
    # offer to trash it.
    gslides: dict[str, str] | None = None
    finished_at: datetime | None = None
    # Set by soft_delete_job. See the module docstring.
    deleted_at: datetime | None = None
    deleted_by: int | None = None
    # The slide area the slides are cut to (Review -> Crop), leaving out a
    # webcam and the background: {"box": [x0, y0, x1, y1] as fractions of
    # the frame, "full_width", "full_height"}, or None for full frames.
    # width/height are the cropped size. Kept when the job runs again.
    crop: dict[str, Any] | None = None
    # How hard to look for slides (app/pipeline/levels.py): {"level", and
    # "interval_sec" / "knobs" when set}. None is the default level. Kept
    # when the job runs again.
    detect: dict[str, Any] | None = None
    # The next run re-detects from the saved scan instead of scanning again
    # (set by redetect_job, cleared by retry_job and when the run finishes).
    reuse_scan: bool = False
    # Captured for every level of levels.LADDER at once (runner.py): the
    # slides of all of them are kept, the job shows its current level's, and
    # switch_level changes level without running again. Before the run
    # finishes it is the request to run that way.
    all_levels: bool = False

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def deleted(self) -> bool:
        return self.deleted_at is not None

    @property
    def needs_download(self) -> bool:
        return self.source_kind == SOURCE_YOUTUBE and self.source_file is None

    @property
    def downloaded(self) -> bool:
        """Fetched ahead and waiting for a processing slot."""
        return self.status == STATUS_QUEUED and self.source_kind == SOURCE_YOUTUBE and self.source_file is not None

    @property
    def can_rerun(self) -> bool:
        """Whether running again can find the video: YouTube is downloaded
        again; an upload only if it was kept (jobs.keep_source)."""
        if self.status not in RETRYABLE_STATUSES:
            return False
        return self.source_kind == SOURCE_YOUTUBE or self.source_file is not None

    @property
    def gslides_file_id(self) -> str | None:
        if self.gslides and self.gslides.get("file_id"):
            return self.gslides["file_id"]
        match = SLIDES_ID_PATTERN.search(self.gslides_url or "")
        return match.group(1) if match else None

    @property
    def gslides_url(self) -> str | None:
        if self.gslides and self.gslides.get("url"):
            return self.gslides["url"]
        state = self.exports.get(EXPORT_GSLIDES) or {}
        return state.get("url") if state.get("status") == EXPORT_DONE else None

    @property
    def level(self) -> str:
        return (self.detect or {}).get("level", "default")

    def in_level(self, slide: dict[str, Any]) -> bool:
        """Whether the job's current level keeps this slide. Slides from an
        ordinary run belong to it whatever it is."""
        kept = slide.get("levels")
        return not kept or self.level in kept

    @property
    def shown_slides(self) -> list[dict[str, Any]]:
        """The slides of the current level: the ones Review, the counts and
        the decks know about. Every other slide is only kept for switching."""
        return [slide for slide in self.slides if self.in_level(slide)]

    @property
    def included_slides(self) -> list[dict[str, Any]]:
        return [slide for slide in self.shown_slides if not slide.get("excluded")]

    def level_counts(self) -> dict[str, int] | None:
        """How many slides each prepared level keeps, for an all_levels job."""
        if not self.all_levels:
            return None
        counts: dict[str, int] = {}
        for slide in self.slides:
            for level in slide.get("levels") or {}:
                counts[level] = counts.get(level, 0) + 1
        return counts

    def to_record(self) -> Record:
        record = asdict(self)
        for key in ("created_at", "updated_at", "finished_at", "deleted_at"):
            record[key] = to_iso(getattr(self, key))
        return record

    @classmethod
    def from_record(cls, record: Record) -> "Job":
        values = dict(record)
        for key in ("created_at", "updated_at", "finished_at", "deleted_at"):
            values[key] = from_iso(values.get(key))
        # Briefly, jobs were added with an "auto_crop" choice; cropping is
        # now done in Review.
        values.pop("auto_crop", None)
        return cls(**values)

    def to_public(self, with_slides: bool = False) -> dict[str, Any]:
        """What the browser sees. File names and paths stay server-side."""
        payload: dict[str, Any] = {
            "id": self.id,
            "title": self.title,
            "source_kind": self.source_kind,
            "source_url": self.source_url,
            "batch": self.batch,
            "status": self.status,
            "progress": round(self.progress, 3),
            "error": self.error,
            "run": self.run,
            "width": self.width,
            "height": self.height,
            "duration_sec": self.duration_sec,
            "fps": self.fps,
            "counts": self.counts,
            "slide_count": len(self.shown_slides),
            "included_count": len(self.included_slides),
            "build_step_count": sum(1 for slide in self.shown_slides if slide.get("build_step")),
            "hidden_build_steps": sum(1 for slide in self.shown_slides if slide.get("build_step") and slide.get("excluded")),
            "can_rerun": self.can_rerun,
            "downloaded": self.downloaded,
            "exports": self.exports,
            "gslides_url": self.gslides_url,
            "crop": self.crop["box"] if self.crop else None,
            "detect": self.detect or {"level": "default"},
            "all_levels": self.all_levels,
            # {level: slides it keeps}, for an all_levels job; else None.
            "level_counts": self.level_counts(),
            # The uncropped frame, which thumbnails always show.
            "frame_width": self.crop["full_width"] if self.crop else self.width,
            "frame_height": self.crop["full_height"] if self.crop else self.height,
            "created_at": to_iso(self.created_at),
            "finished_at": to_iso(self.finished_at),
        }
        if with_slides:
            payload["slides"] = [
                {
                    "n": slide["n"],
                    "start_sec": slide["start_sec"],
                    "captured_sec": slide["captured_sec"],
                    "excluded": slide.get("excluded", False),
                    "auto_excluded": auto_excluded(slide),
                    "build_step": slide.get("build_step", False),
                    "auto_captured_sec": slide.get("auto_captured_sec", slide["captured_sec"]),
                    "v": slide.get("v", 0),
                }
                for slide in self.shown_slides
            ]
        return payload


def auto_excluded(slide: dict[str, Any]) -> bool:
    """The choice detection made for a slide. Slides from before it was
    kept fall back to the rule detection uses: build steps are left out."""
    return bool(slide.get("auto_excluded", slide.get("build_step")))


def clean_title(value: str) -> str:
    title = " ".join(str(value).split())
    return title[:TITLE_MAX] or "Untitled video"


def reserve_id(store: Store) -> int:
    """A job id for files that must be in place before the job exists --
    an uploaded video is moved into the job's directory first, so the
    dispatcher can never claim a queued job whose video is not there yet."""
    return store.next_sequence(BUCKET_JOBS)


def create_job(store: Store, user_id: int, source_kind: str, title: str, *, source_url: str | None = None,
               batch: str | None = None, source_file: str | None = None, job_id: int | None = None,
               playlist: dict[str, Any] | None = None) -> Job:
    now = utc_now()
    job = Job(
        id=job_id if job_id is not None else store.next_sequence(BUCKET_JOBS),
        user_id=user_id,
        title=clean_title(title),
        source_kind=source_kind,
        status=STATUS_QUEUED,
        created_at=now,
        updated_at=now,
        source_url=source_url,
        batch=clean_title(batch) if batch else None,
        playlist=playlist,
        source_file=source_file,
    )
    store.put(BUCKET_JOBS, job.id, job.to_record())
    return job


def get_job(store: Store, job_id: int) -> Job | None:
    record = store.get(BUCKET_JOBS, job_id)
    return None if record is None else Job.from_record(record)


def list_jobs(store: Store) -> list[Job]:
    """Every job, leaving out deleted ones."""
    return [job for job in (Job.from_record(record) for _, record in store.all(BUCKET_JOBS)) if not job.deleted]


def list_user_jobs(store: Store, user_id: int) -> list[Job]:
    """Newest first."""
    return sorted((job for job in list_jobs(store) if job.user_id == user_id), key=lambda job: job.id, reverse=True)


def soft_delete_job(store: Store, job_id: int, actor_id: int | None) -> bool:
    """Take a job out of every listing, restorable for RESTORE_WINDOW. A
    running job must be cancelled first, so a restored one never comes back
    half way through a run. False if there is no such job."""

    def mutate(record: Record) -> bool:
        mark_deleted(record, actor_id)
        return True

    return _update(store, job_id, mutate) is not None


def restore_job(store: Store, job_id: int, actor_id: int, actor_is_admin: bool) -> Job:
    """Undo soft_delete_job. Raises a RestoreError when the window has passed
    or the actor is neither whoever deleted it nor an admin."""
    with store.transaction() as tx:
        record = tx.get(BUCKET_JOBS, job_id)
        if record is None:
            raise RestoreGoneError()
        unmark_deleted(record, actor_id, actor_is_admin, users.owner_id_tx(tx))
        tx.put(BUCKET_JOBS, job_id, record)
    return Job.from_record(record)


def delete_user_jobs_tx(tx: Transaction, user_id: int, actor_id: int | None) -> int:
    """Everything an account being deleted still has, in the caller's
    transaction: cancelled and marked, for the purge to remove with its
    files."""
    count = 0
    for job_id, record in tx.all(BUCKET_JOBS):
        if record["user_id"] != user_id or record.get("deleted_at") is not None:
            continue
        if record["status"] in ACTIVE_STATUSES:
            record["status"] = STATUS_CANCELLED
        mark_deleted(record, actor_id)
        tx.put(BUCKET_JOBS, job_id, record)
        count += 1
    return count


def purge_deleted_jobs(store: Store) -> list[int]:
    """Remove the records of jobs past their undo window, and return their
    ids so the caller can remove the files."""
    gone: list[int] = []
    with store.transaction() as tx:
        for job_id, record in tx.all(BUCKET_JOBS):
            if deleted_long_ago(record):
                tx.delete(BUCKET_JOBS, job_id)
                gone.append(job_id)
    return gone


def _update(store: Store, job_id: int, mutate: Callable[[Record], bool]) -> Job | None:
    """Apply mutate under the write lock. mutate returns False to leave the
    record untouched (the job was not in a state that allows the change);
    the result is then None, as for a missing job."""
    applied = [False]

    def wrapped(record: Record) -> None:
        if mutate(record):
            record["updated_at"] = to_iso(utc_now())
            applied[0] = True

    record = store.update_value(BUCKET_JOBS, job_id, wrapped)
    return Job.from_record(record) if record is not None and applied[0] else None


# -- the dispatcher and the worker ---------------------------------------------


def claim_queued(store: Store, limit: int, downloaded_only: bool = False) -> list[Job]:
    """Move up to `limit` of the oldest queued jobs to starting and return
    them. The status check inside the transaction is what makes a claim
    exclusive. With downloaded_only, a YouTube video still to be fetched is
    left for the download worker (claim_for_download)."""
    claimed: list[Job] = []
    waiting = (job for job in list_jobs(store) if job.status == STATUS_QUEUED)
    for job in sorted(waiting, key=lambda job: job.id):
        if len(claimed) >= limit:
            break
        if downloaded_only and job.needs_download:
            continue

        def mutate(record: Record) -> bool:
            if record["status"] != STATUS_QUEUED:
                return False
            if downloaded_only and record["source_kind"] == SOURCE_YOUTUBE and not record.get("source_file"):
                return False
            record["status"] = STATUS_STARTING
            record["progress"] = 0.0
            record["error"] = None
            return True

        updated = _update(store, job.id, mutate)
        if updated is not None:
            claimed.append(updated)
    return claimed


def download_backlog(store: Store) -> int:
    """Videos fetched ahead or being fetched, not yet being processed."""
    return sum(1 for job in list_jobs(store) if job.status == STATUS_FETCHING or job.downloaded)


def claim_for_download(store: Store, limit: int) -> list[Job]:
    """Move up to `limit` of the oldest queued YouTube jobs whose video is
    not downloaded yet to fetching."""
    claimed: list[Job] = []
    waiting = (job for job in list_jobs(store) if job.status == STATUS_QUEUED and job.needs_download)
    for job in sorted(waiting, key=lambda job: job.id):
        if len(claimed) >= limit:
            break

        def mutate(record: Record) -> bool:
            if record["status"] != STATUS_QUEUED or record.get("source_file"):
                return False
            record["status"] = STATUS_FETCHING
            record["progress"] = 0.0
            record["error"] = None
            return True

        updated = _update(store, job.id, mutate)
        if updated is not None:
            claimed.append(updated)
    return claimed


def set_fetch_progress(store: Store, job_id: int, progress: float) -> bool:
    def mutate(record: Record) -> bool:
        if record["status"] != STATUS_FETCHING:
            return False
        record["progress"] = max(0.0, min(1.0, float(progress)))
        return True

    return _update(store, job_id, mutate) is not None


def finish_fetch(store: Store, job_id: int, source_file: str, title: str | None) -> bool:
    """Downloaded: back in the queue, now ready to process. Refused if the
    job was cancelled meanwhile."""

    def mutate(record: Record) -> bool:
        if record["status"] != STATUS_FETCHING:
            return False
        record["status"] = STATUS_QUEUED
        record["progress"] = 0.0
        record["source_file"] = source_file
        if title:
            record["title"] = clean_title(title)
        return True

    return _update(store, job_id, mutate) is not None


def fail_fetch(store: Store, job_id: int, error: str) -> bool:
    """A download worker that died: fail its job only if it is still
    fetching -- a finished download has already put it back in the queue."""

    def mutate(record: Record) -> bool:
        if record["status"] != STATUS_FETCHING:
            return False
        record["status"] = STATUS_FAILED
        record["error"] = str(error)[:ERROR_MAX] or "failed"
        record["finished_at"] = to_iso(utc_now())
        return True

    return _update(store, job_id, mutate) is not None


def set_stage(store: Store, job_id: int, status: str, progress: float) -> bool:
    """Progress from the worker. Refused once the job has left the running
    states -- a cancel always wins over a late progress report."""

    def mutate(record: Record) -> bool:
        if record["status"] not in RUNNING_STATUSES:
            return False
        record["status"] = status
        record["progress"] = max(0.0, min(1.0, float(progress)))
        return True

    return _update(store, job_id, mutate) is not None


def set_source(store: Store, job_id: int, source_file: str | None, title: str | None = None) -> None:
    def mutate(record: Record) -> bool:
        record["source_file"] = source_file
        if title:
            record["title"] = clean_title(title)
        return True

    _update(store, job_id, mutate)


def set_playlist(store: Store, job_id: int, playlist: dict[str, Any] | None) -> Job | None:
    def mutate(record: Record) -> bool:
        record["playlist"] = playlist
        return True

    return _update(store, job_id, mutate)


def finish_job(store: Store, job_id: int, width: int, height: int, duration_sec: float,
               counts: dict[str, int], slides: list[dict[str, Any]], crop: dict[str, Any] | None = None,
               fps: float | None = None, all_levels: bool = False) -> bool:
    def mutate(record: Record) -> bool:
        if record["status"] not in RUNNING_STATUSES:
            return False
        record.update(
            status=STATUS_READY, progress=1.0, error=None, width=width, height=height,
            duration_sec=round(duration_sec, 2), counts=counts,
            # Build steps start out excluded: the completed slide after them
            # holds everything they show. One click in review brings any back.
            slides=[dict(slide, excluded=bool(slide.get("build_step")), auto_excluded=bool(slide.get("build_step")))
                    for slide in slides],
            exports={}, finished_at=to_iso(utc_now()), crop=crop, reuse_scan=False,
            fps=round(fps, 4) if fps else None, all_levels=all_levels,
        )
        return True

    return _update(store, job_id, mutate) is not None


def fail_job(store: Store, job_id: int, error: str) -> bool:
    def mutate(record: Record) -> bool:
        if record["status"] not in ACTIVE_STATUSES:
            return False
        record["status"] = STATUS_FAILED
        record["error"] = str(error)[:ERROR_MAX] or "failed"
        record["finished_at"] = to_iso(utc_now())
        return True

    return _update(store, job_id, mutate) is not None


def requeue_interrupted(store: Store) -> int:
    """At server start: work that was running when the server stopped has no
    worker any more. Jobs go back to the queue; half-done exports are marked
    failed so the button comes back."""
    count = 0
    for job in list_jobs(store):
        stuck_export = any(state.get("status") == EXPORT_WORKING for state in job.exports.values())
        if job.status not in RUNNING_STATUSES and job.status != STATUS_FETCHING and not stuck_export:
            continue

        def mutate(record: Record) -> bool:
            if record["status"] == STATUS_FETCHING:
                record["status"] = STATUS_QUEUED
                record["progress"] = 0.0
            if record["status"] in RUNNING_STATUSES:
                record["status"] = STATUS_QUEUED
                record["progress"] = 0.0
                record["run"] = record.get("run", 1) + 1
            for state in record.get("exports", {}).values():
                if state.get("status") == EXPORT_WORKING:
                    state["status"] = EXPORT_FAILED
                    state["error"] = "interrupted by a server restart"
            return True

        if _update(store, job.id, mutate) is not None:
            count += 1
    return count


# -- the owner's actions ------------------------------------------------------


def cancel_job(store: Store, job_id: int) -> Job | None:
    def mutate(record: Record) -> bool:
        if record["status"] not in ACTIVE_STATUSES:
            return False
        record["status"] = STATUS_CANCELLED
        record["finished_at"] = to_iso(utc_now())
        return True

    return _update(store, job_id, mutate)


def retry_job(store: Store, job_id: int) -> Job | None:
    def mutate(record: Record) -> bool:
        if record["status"] not in RETRYABLE_STATUSES:
            return False
        record.update(status=STATUS_QUEUED, progress=0.0, error=None, slides=[], counts={}, exports={},
                      finished_at=None, run=record.get("run", 1) + 1, reuse_scan=False)
        return True

    return _update(store, job_id, mutate)


def redetect_job(store: Store, job_id: int, detect: dict[str, Any], all_levels: bool = False) -> Job | None:
    """Run a finished job again with another detection choice, from its
    saved scan where it has one. Like retry_job, the slides and exports go;
    the crop stays. all_levels: capture for every level at once (Job.all_levels)."""
    def mutate(record: Record) -> bool:
        if record["status"] not in RETRYABLE_STATUSES:
            return False
        record.update(status=STATUS_QUEUED, progress=0.0, error=None, slides=[], counts={}, exports={},
                      finished_at=None, run=record.get("run", 1) + 1, reuse_scan=True,
                      detect=None if detect == {"level": "default"} else detect, all_levels=all_levels)
        return True

    return _update(store, job_id, mutate)


def switch_level(store: Store, job_id: int, level: str) -> Job | None:
    """Show another prepared level of an all_levels job: no run, the slides
    are all there. Each slide the new level keeps takes that level's build
    step and start time; one never left out or brought back by hand takes
    that level's choice too, and one that was keeps it. Decks already made
    show the old level, so their states are cleared. None if the job is not
    a finished all_levels job, a deck is being made, or the level was not
    prepared."""

    def mutate(record: Record) -> bool:
        if record["status"] != STATUS_READY or not record.get("all_levels") or exporting(record):
            return False
        slides = record["slides"]
        if not any(level in (slide.get("levels") or {}) for slide in slides):
            return False
        for slide in slides:
            info = (slide.get("levels") or {}).get(level)
            if info is None:
                continue
            slide["build_step"] = bool(info["build"])
            slide["start_sec"] = info["start"]
            slide["auto_excluded"] = bool(info["build"])
            if not slide.get("touched"):
                slide["excluded"] = bool(info["build"])
        shown = [slide for slide in slides if level in (slide.get("levels") or {})]
        counts = record.setdefault("counts", {})
        counts["slides"] = len(shown)
        counts["build_steps"] = sum(1 for slide in shown if slide["build_step"])
        record.update(detect=None if level == "default" else {"level": level}, exports={})
        return True

    return _update(store, job_id, mutate)


def set_crop(store: Store, job_id: int, crop: dict[str, Any] | None, width: int, height: int) -> Job | None:
    """Record a finished job's new crop. The run number moves on too: image
    URLs carry it, and the images just changed. Decks already made show the
    old crop, so their states are cleared."""

    def mutate(record: Record) -> bool:
        if record["status"] != STATUS_READY or exporting(record):
            return False
        record.update(crop=crop, width=width, height=height, exports={}, run=record.get("run", 1) + 1)
        return True

    return _update(store, job_id, mutate)


def set_build_steps(store: Store, job_id: int, flags: list[bool], start_secs: list[float]) -> Job | None:
    """Re-mark build steps on a finished job (`manage detect-builds`).
    Exclusions the user made by hand on other slides are kept; slides that
    stop being build steps are included again."""

    def mutate(record: Record) -> bool:
        if record["status"] != STATUS_READY or len(record["slides"]) != len(flags):
            return False
        for slide, flag, start in zip(record["slides"], flags, start_secs):
            was = bool(slide.get("build_step"))
            slide["build_step"] = flag
            slide["start_sec"] = start
            slide["auto_excluded"] = flag
            if flag:
                slide["excluded"] = True
            elif was:
                slide["excluded"] = False
        record.setdefault("counts", {})["build_steps"] = sum(flags)
        return True

    return _update(store, job_id, mutate)


def exporting(record: Record) -> bool:
    """A deck is being built from the slide images right now."""
    return any(state.get("status") == EXPORT_WORKING for state in (record.get("exports") or {}).values())


def set_slides_excluded(store: Store, job_id: int, numbers: list[int], excluded: bool) -> Job | None:
    """Leave several slides out of the deck, or bring them back, at once (a
    range picked in Review). None if the job is not ready or a number is
    not one of its slides."""
    wanted = set(numbers)

    def mutate(record: Record) -> bool:
        if record["status"] != STATUS_READY or not wanted <= {slide["n"] for slide in record["slides"]}:
            return False
        for slide in record["slides"]:
            if slide["n"] in wanted:
                slide["excluded"] = bool(excluded)
                slide["touched"] = True
        return True

    return _update(store, job_id, mutate)


def reset_slides_excluded(store: Store, job_id: int) -> Job | None:
    """Put every slide back to the choice detection made. None if the job
    is not ready."""

    def mutate(record: Record) -> bool:
        if record["status"] != STATUS_READY:
            return False
        for slide in record["slides"]:
            slide["excluded"] = auto_excluded(slide)
            slide.pop("touched", None)
        return True

    return _update(store, job_id, mutate)


def set_fps(store: Store, job_id: int, fps: float) -> None:
    """Record a frame rate learned after the job finished (older jobs)."""

    def mutate(record: Record) -> bool:
        if record.get("fps"):
            return False
        record["fps"] = round(fps, 4)
        return True

    _update(store, job_id, mutate)


def set_slide_time(store: Store, job_id: int, n: int, captured_sec: float) -> Job | None:
    """Record that slide n now shows the frame at captured_sec (its image
    files were already rewritten). The detected time is kept the first
    time, and v moves on so the browser fetches the new image. Decks made
    before show the old frame, so their states are cleared. None if the job
    is not ready, a deck is being made, or there is no such slide."""

    def mutate(record: Record) -> bool:
        if record["status"] != STATUS_READY or exporting(record):
            return False
        for slide in record["slides"]:
            if slide["n"] == n:
                slide.setdefault("auto_captured_sec", slide["captured_sec"])
                slide["captured_sec"] = round(float(captured_sec), 3)
                if abs(slide["captured_sec"] - slide["auto_captured_sec"]) < 0.0005:
                    slide.pop("auto_captured_sec")
                slide["v"] = int(slide.get("v", 0)) + 1
                record["exports"] = {}
                return True
        return False

    return _update(store, job_id, mutate)


def set_slide_excluded(store: Store, job_id: int, n: int, excluded: bool) -> Job | None:
    def mutate(record: Record) -> bool:
        if record["status"] != STATUS_READY:
            return False
        for slide in record["slides"]:
            if slide["n"] == n:
                slide["excluded"] = bool(excluded)
                slide["touched"] = True
                return True
        return False

    return _update(store, job_id, mutate)


def start_export(store: Store, job_id: int, kinds: list[str]) -> Job | None:
    """Mark exports as working, refusing if any requested one already is --
    a double click must not build the same deck twice at once."""

    def mutate(record: Record) -> bool:
        if record["status"] != STATUS_READY:
            return False
        exports = record.setdefault("exports", {})
        if any(exports.get(kind, {}).get("status") == EXPORT_WORKING for kind in kinds):
            return False
        for kind in kinds:
            exports[kind] = {"status": EXPORT_WORKING, "error": None, "url": None, "at": to_iso(utc_now())}
        return True

    return _update(store, job_id, mutate)


def finish_export(store: Store, job_id: int, kind: str, *, error: str | None = None, url: str | None = None,
                  file_id: str | None = None) -> None:
    def mutate(record: Record) -> bool:
        if kind == EXPORT_GSLIDES and file_id and not error:
            record["gslides"] = {"file_id": file_id, "url": url}
        record.setdefault("exports", {})[kind] = {
            "status": EXPORT_FAILED if error else EXPORT_DONE,
            "error": str(error)[:ERROR_MAX] if error else None,
            "url": url,
            "at": to_iso(utc_now()),
        }
        return True

    _update(store, job_id, mutate)



def forget_gslides(store: Store, job_id: int, file_id: str) -> Job | None:
    """The deck was trashed in Drive; stop pointing at it. Refused while a
    Google export is running or once the job points at a different deck --
    either way a newer deck must not be forgotten."""

    def mutate(record: Record) -> bool:
        exports = record.setdefault("exports", {})
        if exports.get(EXPORT_GSLIDES, {}).get("status") == EXPORT_WORKING:
            return False
        if Job.from_record(record).gslides_file_id != file_id:
            return False
        record["gslides"] = None
        exports.pop(EXPORT_GSLIDES, None)
        return True

    return _update(store, job_id, mutate)
