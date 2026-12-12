"""This app's parts of an account's data, for copying one account's data to
another (POST /api/admin/users/{user_id}/copy-from) and for mirrors
(app/models/user_data.py, app/models/mirrors.py). Imported at startup by
app/main.py, which is what registers them.

- jobs: the person's videos and their slides. A copy is a new job with its
  own files: <storage>/jobs/<id>/ is copied without the video itself
  (source.*, full.*), which is large and is deleted after extraction anyway,
  and without images.zip, which is built again on the next download. Only
  ready jobs are copied: a job still running belongs to a worker, and one
  that failed or was cancelled has nothing in it. The copy's Google Slides
  deck stays the original's: the copy has none until it is converted again
  (converting a copy must never replace, or trash, someone else's deck).
  A job's batch label (a playlist, a dropped folder) is its name for the
  clash rule: a batch the target already has is skipped, suffixed
  ("Lectures (from Alice)"), or merged into the target's batch of that name.
- combined: the all-in-one decks of a batch: the order and the left-out
  videos, pointing at the copied jobs. Its files are not copied; the deck is
  made again on the next convert.

Not registered, on purpose:
- uploads: videos still arriving from a browser, which no one else can finish.
- google_accounts, youtube_cookies, oauth_states: sign-in credentials for
  Google and YouTube. Never copied or mirrored.
- settings: the whole server's video settings, in control.db, nobody's own.
"""
from __future__ import annotations

import copy as copy_module
import re
import shutil
from pathlib import Path
from typing import Any

from app.core.db import BUCKET_COMBINED, BUCKET_JOBS, Record, Store, Transaction
from app.jobs import files
from app.models import jobs as video_jobs
from app.models import mark_deleted
from app.models.mirrors import MirrorFields, MirrorSkip, MirrorSync
from app.models.user_data import (
    CLASH_MERGE,
    CLASH_SKIP,
    CopyOptions,
    IDMap,
    PartReport,
    name_key,
    register_user_data,
    register_user_data_not_copied,
)
from app.models.users import User

PART_JOBS = "jobs"
PART_COMBINED = "combined"
# The id map's entry for a batch label that was renamed by the clash rule.
BATCHES = "job_batches"

# What a copy of a job's directory leaves behind (top level only): the video
# (kept only while a run may need it, and as big as the video), its partial
# download, and the zip, which is built again when it is asked for.
LEFT_BEHIND = re.compile(r"^(?:source\.|full\.|\.full-download$|images\.zip$|.*\.part$)")


def _settled(record: Record) -> bool:
    """A job no worker or export is busy with: ready, with no export running."""
    if record.get("status") != video_jobs.STATUS_READY:
        return False
    return not any(state.get("status") == video_jobs.EXPORT_WORKING for state in (record.get("exports") or {}).values())


def _copy_tree(source: Path, target: Path) -> None:
    """Copies a job's directory to target, which must not exist yet."""

    def ignore(directory: str, names: list[str]) -> list[str]:
        if Path(directory) != source:
            return []
        return [name for name in names if LEFT_BEHIND.match(name)]

    shutil.copytree(source, target, ignore=ignore)


def _as_copy(record: Record, new_id: int, user_id: int, target_dir: Path | None) -> Record:
    """record as a job of user_id's with id new_id: the original's Google
    deck left behind, and source_file dropped when the video was not copied."""
    made = copy_module.deepcopy(record)
    made["id"] = new_id
    made["user_id"] = user_id
    made["gslides"] = None
    exports = dict(made.get("exports") or {})
    exports.pop(video_jobs.EXPORT_GSLIDES, None)
    made["exports"] = exports
    # The video stays behind (LEFT_BEHIND); a dry run, which writes no files,
    # answers what the copy would hold.
    source_file = made.get("source_file")
    if source_file:
        name = Path(source_file).name
        missing = LEFT_BEHIND.match(name) if target_dir is None else not (target_dir / name).is_file()
        if missing:
            made["source_file"] = None
    return made


def _batches_of(tx: Transaction, user_id: int) -> set[str]:
    """The batch labels user_id has, by name_key: in live jobs and combined decks."""
    found: set[str] = set()
    for _, record in tx.all(BUCKET_JOBS):
        if record.get("user_id") == user_id and record.get("deleted_at") is None and record.get("batch"):
            found.add(name_key(record["batch"]))
    for _, record in tx.all(BUCKET_COMBINED):
        if record.get("user_id") == user_id and record.get("batch"):
            found.add(name_key(record["batch"]))
    return found


# ---------------------------------------------------------------------------
# jobs
# ---------------------------------------------------------------------------


def copy_jobs(tx: Transaction, from_user: User, to_user: User, ids: IDMap, options: CopyOptions) -> PartReport:
    report = PartReport()
    store: Store = tx.store
    existing = _batches_of(tx, to_user.id)
    taken = set(existing)
    renamed: dict[str, str | None] = {}  # name_key(batch) -> label, or None when skipped
    theirs = sorted(
        (record for _, record in tx.all(BUCKET_JOBS) if record.get("user_id") == from_user.id and record.get("deleted_at") is None),
        key=lambda record: record["id"],
    )
    for record in theirs:
        if not _settled(record):
            report.skipped += 1
            continue
        batch = record.get("batch")
        merged = False
        if batch:
            key = name_key(batch)
            if key not in renamed:
                if key in existing:
                    report.clash(batch)
                    if options.on_name_clash == CLASH_SKIP:
                        renamed[key] = None
                    elif options.on_name_clash == CLASH_MERGE:
                        renamed[key] = batch
                    else:
                        label = options.suffixed_name(batch, video_jobs.TITLE_MAX, lambda candidate: name_key(candidate) in taken)
                        taken.add(name_key(label))
                        renamed[key] = label
                else:
                    renamed[key] = batch
                if renamed[key] is not None:
                    ids.set(BATCHES, batch, renamed[key])
            if renamed[key] is None:
                report.skipped += 1
                continue
            merged = key in existing and options.on_name_clash == CLASH_MERGE
            batch = renamed[key]
        new_id = tx.next_sequence(BUCKET_JOBS)
        target_dir: Path | None = None
        if not options.dry_run:
            source_dir = files.job_dir(store, record["id"])
            target_dir = files.job_dir(store, new_id)
            if source_dir.is_dir():
                options.undo(lambda path=target_dir: shutil.rmtree(path, ignore_errors=True))
                _copy_tree(source_dir, target_dir)
        made = _as_copy(record, new_id, to_user.id, target_dir)
        made["batch"] = batch
        tx.put(BUCKET_JOBS, new_id, made)
        ids.set(PART_JOBS, record["id"], new_id)
        if merged:
            report.merged += 1
        else:
            report.copied += 1
    return report


class JobsMirror:
    """Keeps ready jobs in step, files and all. A job a worker or an export is
    busy with, on either side, waits for the next sync (MirrorSkip): the
    copy keeps its last settled state meanwhile."""

    def fields(self) -> MirrorFields:
        # Jobs have no name of their own: two videos may share a title.
        return MirrorFields(name_field="-")

    def list(self, tx: Transaction, user: User) -> dict[str, Record]:
        return {str(record["id"]): record for _, record in tx.all(BUCKET_JOBS) if record.get("user_id") == user.id}

    def write(self, tx: Transaction, user: User, record_id: str, record: Record, sync: MirrorSync) -> tuple[str, Record]:
        if not _settled(record):
            raise MirrorSkip()
        store: Store = tx.store
        source_dir = files.job_dir(store, int(record["id"]))
        if not record_id:
            if record.get("deleted_at") is not None:
                raise MirrorSkip()
            new_id = tx.next_sequence(BUCKET_JOBS)
            target_dir = files.job_dir(store, new_id)
            if source_dir.is_dir():
                sync.undo(lambda path=target_dir: shutil.rmtree(path, ignore_errors=True))
                _copy_tree(source_dir, target_dir)
            stored = _as_copy(record, new_id, user.id, target_dir)
            tx.put(BUCKET_JOBS, new_id, stored)
            return str(new_id), stored

        own_id = int(record_id)
        own = tx.get(BUCKET_JOBS, own_id)
        if own is None or not _settled(own):
            raise MirrorSkip()
        target_dir = files.job_dir(store, own_id)
        if record.get("deleted_at") is None and source_dir.is_dir():
            # Copied beside the job's directory, and swapped in once the sync
            # is kept: a sync that is not kept leaves the job's files as they were.
            fresh = target_dir.with_name(f".{own_id}.mirror")
            shutil.rmtree(fresh, ignore_errors=True)
            sync.undo(lambda path=fresh: shutil.rmtree(path, ignore_errors=True))
            _copy_tree(source_dir, fresh)
            sync.after(lambda new=fresh, old=target_dir: _swap(new, old))
            stored = _as_copy(record, own_id, user.id, fresh)
        else:
            stored = _as_copy(record, own_id, user.id, target_dir)
        # Each side keeps its own Google deck.
        stored["gslides"] = own.get("gslides")
        if (own.get("exports") or {}).get(video_jobs.EXPORT_GSLIDES):
            stored["exports"][video_jobs.EXPORT_GSLIDES] = own["exports"][video_jobs.EXPORT_GSLIDES]
        tx.put(BUCKET_JOBS, own_id, stored)
        return record_id, stored

    def delete(self, tx: Transaction, user: User, record: Record, sync: MirrorSync) -> None:
        """The original is gone: the copy goes the way a deleted job goes,
        marked, and its files removed by the hourly purge."""
        own = tx.get(BUCKET_JOBS, int(record["id"]))
        if own is None:
            return
        if own.get("status") in video_jobs.ACTIVE_STATUSES:
            own["status"] = video_jobs.STATUS_CANCELLED
        mark_deleted(own, None)
        tx.put(BUCKET_JOBS, own["id"], own)


def _swap(new: Path, old: Path) -> None:
    """Puts the directory new where old is."""
    retired = old.with_name(old.name + ".old")
    shutil.rmtree(retired, ignore_errors=True)
    if old.exists():
        old.rename(retired)
    new.rename(old)
    shutil.rmtree(retired, ignore_errors=True)


# ---------------------------------------------------------------------------
# combined decks
# ---------------------------------------------------------------------------


def copy_combined(tx: Transaction, from_user: User, to_user: User, ids: IDMap, options: CopyOptions) -> PartReport:
    report = PartReport()
    targets = {name_key(record["batch"]): record for _, record in tx.all(BUCKET_COMBINED) if record.get("user_id") == to_user.id}
    theirs = sorted(
        (record for _, record in tx.all(BUCKET_COMBINED) if record.get("user_id") == from_user.id),
        key=lambda record: record["id"],
    )
    for record in theirs:
        job_ids = [ids.get(PART_JOBS, job_id) for job_id in record.get("job_ids", [])]
        job_ids = [job_id for job_id in job_ids if job_id is not None]
        if not job_ids:
            report.skipped += 1  # none of its videos was copied
            continue
        left_out = [ids.get(PART_JOBS, job_id) for job_id in record.get("left_out", [])]
        left_out = [job_id for job_id in left_out if job_id is not None]
        batch = ids.get(BATCHES, record["batch"], record["batch"])
        existing = targets.get(name_key(batch))
        if existing is not None:
            # Only a merge gets here: the jobs part renamed or skipped the
            # batch otherwise. The copied videos join the end of the target's.
            existing["job_ids"] = list(existing.get("job_ids", [])) + [job_id for job_id in job_ids if job_id not in existing.get("job_ids", [])]
            existing["left_out"] = list(existing.get("left_out", [])) + [job_id for job_id in left_out if job_id not in existing.get("left_out", [])]
            tx.put(BUCKET_COMBINED, existing["id"], existing)
            report.clash(batch)
            report.merged += 1
            continue
        new_id = tx.next_sequence(BUCKET_COMBINED)
        made = copy_module.deepcopy(record)
        made.update(id=new_id, user_id=to_user.id, batch=batch, job_ids=job_ids, left_out=left_out, exports={}, gslides=None)
        tx.put(BUCKET_COMBINED, new_id, made)
        targets[name_key(batch)] = made
        ids.set(PART_COMBINED, record["id"], new_id)
        report.copied += 1
    return report


class CombinedMirror:
    """Keeps a batch's all-in-one deck choices in step, pointing at the
    mirrored jobs. Each side keeps its own decks (exports, Google deck)."""

    def fields(self) -> MirrorFields:
        # The batch label is the jobs', which a mirror does not rename.
        return MirrorFields(name_field="-")

    def list(self, tx: Transaction, user: User) -> dict[str, Record]:
        return {str(record["id"]): record for _, record in tx.all(BUCKET_COMBINED) if record.get("user_id") == user.id}

    def write(self, tx: Transaction, user: User, record_id: str, record: Record, sync: MirrorSync) -> tuple[str, Record]:
        def mapped(values: list[Any]) -> list[int]:
            found = (sync.other(PART_JOBS, str(value)) for value in values)
            return [int(value) for value in found if value is not None]

        job_ids = mapped(record.get("job_ids", []))
        if not job_ids:
            raise MirrorSkip()  # its videos are not mirrored (yet)
        own: Record | None = None
        if record_id:
            own = tx.get(BUCKET_COMBINED, int(record_id))
            if own is None:
                raise MirrorSkip()
        elif any(other.get("user_id") == user.id and name_key(other.get("batch", "")) == name_key(record.get("batch", ""))
                 for _, other in tx.all(BUCKET_COMBINED)):
            raise MirrorSkip()  # this side has its own deck for that batch
        new_id = int(record_id) if record_id else tx.next_sequence(BUCKET_COMBINED)
        stored = copy_module.deepcopy(record)
        stored.update(
            id=new_id, user_id=user.id, job_ids=job_ids, left_out=mapped(record.get("left_out", [])),
            exports=(own or {}).get("exports") or {}, gslides=(own or {}).get("gslides"),
        )
        tx.put(BUCKET_COMBINED, new_id, stored)
        return str(new_id), stored

    def delete(self, tx: Transaction, user: User, record: Record, sync: MirrorSync) -> None:
        store: Store = tx.store
        tx.delete(BUCKET_COMBINED, record["id"])
        sync.after(lambda: files.delete_combined_files(store, int(record["id"])))


register_user_data(PART_JOBS, copy_jobs, mirror=JobsMirror())
register_user_data(PART_COMBINED, copy_combined, mirror=CombinedMirror())
register_user_data_not_copied("uploads", "videos still arriving from a browser: only that browser can finish them")
