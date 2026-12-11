"""Cutting a finished job's slides to the slide area, or undoing it -- from
Review (routes/jobs.py) or `manage crop-job`. The detection itself is in
app/pipeline/crop.py; the files are moved around by runner.recrop.

One crop at a time per process: two quick clicks must not both move the
slide folders around.
"""
from __future__ import annotations

import threading

from PIL import Image

from app.core.config import Config
from app.core.db import Store
from app.jobs import files
from app.models import jobs
from app.pipeline import crop, runner

_lock = threading.Lock()


class CropError(Exception):
    """Why a crop can't be applied right now. The message is safe to show."""


def detect(store: Store, job: jobs.Job) -> crop.CropResult:
    """Where the slide area of a finished job is, from its uncropped captures
    and the motion map its scan saved (jobs made before motion maps have
    none, so a webcam there is not known)."""
    directory = files.job_dir(store, job.id)
    frames = runner.frames_dir(directory)
    return crop.find_slide_box([frames / slide["file"] for slide in job.slides], runner.load_motion(directory))


def apply(cfg: Config, store: Store, job_id: int, box: crop.Box | None) -> jobs.Job:
    """Cut the job's slides to `box` (None: back to full frames) and record
    it. Raises CropError when the job can't be changed now."""
    with _lock:
        job = jobs.get_job(store, job_id)
        if job is None or job.status != jobs.STATUS_READY or not job.slides:
            raise CropError("only a finished job with slides can be cropped")
        if any(state.get("status") == jobs.EXPORT_WORKING for state in job.exports.values()):
            raise CropError("a deck is being made from these slides -- crop when it is done")
        directory = files.job_dir(store, job.id)
        names = [slide["file"] for slide in job.slides]
        with Image.open(runner.frames_dir(directory) / names[0]) as first:
            full_size = first.size
        size = runner.recrop(directory, names, box)
        record = runner.crop_record(box, *full_size) if box is not None else None
        updated = jobs.set_crop(store, job.id, record, *size)
        if updated is None:
            raise CropError("the job changed while it was being cropped -- try again")
        return updated
