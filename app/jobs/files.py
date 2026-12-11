"""Where a job's files live. <storage> is the storage directory of the
instance the job belongs to (instances/<iid>/storage, Store.storage_dir), so
one instance's videos, slides and decks are never beside another's.
Everything is under <storage>/jobs/<id>/:

    source.<ext>      the video, until extraction succeeds (see jobs.keep_source)
    scan.<ext>        instead, for YouTube: a small copy to find the slides in,
                      kept so Review can re-detect without downloading again
    full.<ext>        with scan.<ext>: the full-resolution video the slides
                      are captured from, downloaded while the scan copy is
                      scanned; deleted like source.<ext>
    .full-download/   its partial files while it downloads
    timeline.npz      the scan's measurements, for re-detecting (runner.py)
    motion.png        where the picture moves (a webcam pane), for builds.py
    slides/           full-size slide images: the "folder of images"
    thumbs/           review-grid thumbnails, same names
    deck.pptx         the last PowerPoint export
    deck.pdf          the last PDF export
    images.zip        the slides folder, zipped for download

A combined deck (every video of a batch in one) lives in
<storage>/combined/<id>/deck.pptx and deck.pdf, uploads still arriving in
<storage>/uploads/<id>.part, and yt-dlp's scratch files in <storage>/tmp/.

Paths come only from here, built from the instance's database, a job id and
fixed names -- nothing a client sends ever becomes part of a path, and no
path is built from the app directory.
"""
from __future__ import annotations

import os
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from app.core.db import Store
from app.pipeline.runner import SLIDES_DIR, THUMBS_DIR

DECK_FILE = "deck.pptx"
PDF_FILE = "deck.pdf"
ZIP_FILE = "images.zip"
SOURCE_STEM = "source"


JOBS_DIR = "jobs"
COMBINED_DIR = "combined"
UPLOADS_DIR = "uploads"
TMP_DIR = "tmp"


def _area(store: Store, name: str) -> Path:
    """One of the storage directory's areas, made on first use: a new
    instance starts with an empty storage directory."""
    path = store.storage_dir / name
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return path


def tmp_dir(store: Store) -> Path:
    """Scratch space for yt-dlp (partial downloads, a cookie jar while it
    runs), inside the instance whose job or user it is for."""
    return _area(store, TMP_DIR)


def job_dir(store: Store, job_id: int) -> Path:
    return _area(store, JOBS_DIR) / str(int(job_id))


def combined_dir(store: Store, combined_id: int) -> Path:
    return _area(store, COMBINED_DIR) / str(int(combined_id))


def delete_combined_files(store: Store, combined_id: int) -> None:
    shutil.rmtree(combined_dir(store, combined_id), ignore_errors=True)


def slides_dir(store: Store, job_id: int) -> Path:
    return job_dir(store, job_id) / SLIDES_DIR


def thumbs_dir(store: Store, job_id: int) -> Path:
    return job_dir(store, job_id) / THUMBS_DIR


def source_path(store: Store, job_id: int, source_file: str | None) -> Path | None:
    if not source_file:
        return None
    path = job_dir(store, job_id) / Path(source_file).name
    return path if path.is_file() else None


def upload_part_path(store: Store, upload_id: str) -> Path:
    # Upload ids are url_token output; refuse anything else outright.
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", upload_id):
        raise ValueError("bad upload id")
    return _area(store, UPLOADS_DIR) / f"{upload_id}.part"


def safe_extension(filename: str, allowed: tuple[str, ...]) -> str | None:
    suffix = Path(filename).suffix.lower()
    return suffix if suffix in allowed else None


def download_name(title: str, extension: str) -> str:
    """A filename for Content-Disposition: the job title with anything odd
    replaced, so a title can never smuggle a path or a header break."""
    stem = re.sub(r"[^A-Za-z0-9 ._()-]+", "_", title).strip(" ._") or "slides"
    return f"{stem[:120]}{extension}"


def delete_job_files(store: Store, job_id: int) -> None:
    shutil.rmtree(job_dir(store, job_id), ignore_errors=True)


def delete_source(store: Store, job_id: int, source_file: str | None) -> None:
    path = source_path(store, job_id, source_file)
    if path is not None:
        path.unlink(missing_ok=True)


def build_zip(store: Store, job_id: int, slide_files: list[str], title: str) -> Path:
    """Zip the given slides (stored, not deflated: they are already JPEGs)
    into one folder named after the job."""
    target = job_dir(store, job_id) / ZIP_FILE
    # A uniquely named partial file, so two downloads at once cannot write
    # into the same one; the rename makes whichever finishes last the copy.
    descriptor, partial_name = tempfile.mkstemp(dir=target.parent, prefix="images.", suffix=".part")
    os.close(descriptor)
    partial = Path(partial_name)
    folder = download_name(title, "")
    try:
        with zipfile.ZipFile(partial, "w", compression=zipfile.ZIP_STORED) as archive:
            for name in slide_files:
                archive.write(slides_dir(store, job_id) / name, f"{folder}/{name}")
        partial.replace(target)
    finally:
        partial.unlink(missing_ok=True)
    return target
