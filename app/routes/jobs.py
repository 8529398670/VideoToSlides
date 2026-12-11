"""A signed-in user's jobs: list them, look at one, cancel, retry, delete --
one at a time, or a whole batch (playlist or dropped folder) at once.

Every handler works only on the caller's own jobs (owned_job). Starting a
job is not here -- it happens when an upload completes (uploads.py) or a
YouTube URL is submitted (youtube.py).
"""
from __future__ import annotations

from typing import Annotated, Any, Literal

from anyio import from_thread
from msgspec import Meta
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.apidocs import ADMIN, PUBLIC, SESSION_ONLY, Reply, route
from app.routes.video_types import PAGE_ONLY, RAW, TAG, CombinedPath, JobPath, SlidePath, UploadPath
from app.core.db import Store
from app.core.logs import KIND_ADMIN
from app.core.security import actor_from, check_csrf
from app.google import oauth
from app.jobs import crops, detection, exports, files, retime
from app.models import RestoreError, combined, jobs
from app.pipeline import crop, levels
from app.routes.helpers import (
    bad_request,
    error,
    forbidden,
    get_config,
    get_dispatcher,
    get_store,
    not_found,
    owned_job,
    parse_id,
    read_json,
    restore_refused,
    run,
    Refused,
)
from app.routes.logs import audit


# Longer than any video a job can hold; sec past the end is refused later.
MAX_SLIDE_SEC = 7 * 24 * 3600


class JobList(Reply):
    jobs: list[dict[str, Any]]


@route(
    "GET /api/jobs", summary="List videos", tag=TAG,
    description="Every video on this account, newest first: status, progress, title, batch and slide counts.",
    mcp="list_jobs", read_only=True,
)
def list_jobs(request: Request) -> JobList:
    found = jobs.list_user_jobs(get_store(request), actor_from(request).user.id)
    return JobList(jobs=[job.to_public() for job in found])

def own_job(request: Request, job_id: int) -> jobs.Job:
    """The caller's job. Someone else's answers exactly like a missing one,
    so ids cannot be probed. Ownership is per account, admins included."""
    job = jobs.get_job(get_store(request), job_id)
    if job is None or job.deleted or job.user_id != actor_from(request).user.id:
        raise Refused(404, "no such job")
    return job


@route(
    "GET /api/jobs/{job_id}", summary="Get a video", tag=TAG, errors=(404,),
    description="One video in full, including every slide: number, timestamps, and whether it is left out of the deck.",
    mcp="get_job", read_only=True,
)
def get_job(request: Request, body: JobPath) -> dict[str, Any]:
    job = own_job(request, body.job_id)
    # Where frames for moving a slide come from: "local", "stream", or None.
    return {**job.to_public(with_slides=True), "retime": retime.availability(get_store(request), job)}

async def _checked_body(request: Request) -> dict | None:
    """The JSON body, or None when it is malformed or its csrf token is wrong."""
    body = await read_json(request)
    if body is None or not check_csrf(request, body.get("csrf_token")):
        return None
    return body


async def _csrf_ok(request: Request) -> bool:
    return await _checked_body(request) is not None


@route(
    "POST /api/jobs/{job_id}/cancel", summary="Cancel a video", tag=TAG, errors=(404, 409),
    description="Stop a video that is queued or being processed. It stays in the list as cancelled and can be run again with retry_job.",
    mcp="cancel_job",
)
def cancel_job(request: Request, body: JobPath) -> dict[str, Any]:
    job = own_job(request, body.job_id)
    cancelled = jobs.cancel_job(get_store(request), job.id)
    if cancelled is None:
        raise Refused(409, "the job is not running")
    # Handlers run in a worker thread; the dispatcher lives on the event loop.
    from_thread.run(get_dispatcher(request).cancel, get_store(request).scope, job.id)
    return cancelled.to_public()

@route(
    "POST /api/jobs/{job_id}/retry", summary="Run a video again", tag=TAG, errors=(404, 409),
    description="Queue a finished, failed or cancelled video again. A finished one's slides are replaced, including any choices made about them.",
    mcp="retry_job", destructive=True,
)
def retry_job(request: Request, body: JobPath) -> dict[str, Any]:
    retried = retry_checked(get_store(request), own_job(request, body.job_id))
    if isinstance(retried, str):
        raise Refused(409, retried)
    from_thread.run_sync(get_dispatcher(request).poke)
    return retried.to_public()

def retry_checked(store: Store, job: jobs.Job) -> jobs.Job | str:
    """Put a job back in the queue, or say why not. Shared with the MCP tool."""
    if job.status == jobs.STATUS_READY and not job.can_rerun:
        return "the uploaded video was not kept after processing -- upload it again"
    retried = jobs.retry_job(store, job.id)
    return "only a finished, failed or cancelled job can be run again" if retried is None else retried


@route("POST /api/jobs/{job_id}/delete", summary="Delete a video", tag=TAG, raw_body=RAW, errors=(404,), mcp_http=PAGE_ONLY)
async def delete_job(request: Request, body: JobPath) -> dict[str, Any]:
    """Takes the job out of every listing; restore_job puts it back, and the
    purge removes it and its files once the undo window has passed. A running
    job is stopped first, and comes back cancelled.

    With delete_google, the job's Google Slides deck goes to the Drive trash
    first; if that fails nothing is deleted, so the person can try again or
    keep the deck. Undo does not bring that deck back out of the trash."""
    body = await _checked_body(request)
    if body is None:
        return forbidden("invalid csrf token")
    job = await owned_job(request)
    if job is None:
        return not_found("no such job")
    store = get_store(request)
    if body.get("delete_google") is True and job.gslides_file_id:
        try:
            await run(exports.delete_google_deck, store, get_config(request), job)
        except (exports.ExportError, oauth.GoogleError) as failure:
            return error(502, f"the Google Slides deck could not be deleted: {failure}")
        await run(jobs.forget_gslides, store, job.id, job.gslides_file_id)
    await _remove(request, job)
    if job.batch:
        await run(_drop_empty_combined, store, get_config(request), job.user_id, job.batch)
    audit(request, KIND_ADMIN, "job deleted", {"job_id": job.id, "title": job.title})
    return JSONResponse({"ok": True})


@route("POST /api/jobs/{job_id}/restore", summary="Restore a deleted video", tag=TAG, raw_body=RAW, errors=(403, 404, 409), mcp_http=PAGE_ONLY)
async def restore_job(request: Request, body: JobPath) -> dict[str, Any]:
    """Undo delete_job or delete_batch, one job at a time, within the
    RESTORE_WINDOW. Someone else's job answers like a missing one."""
    if not await _csrf_ok(request):
        return forbidden("invalid csrf token")
    job_id = parse_id(request.path_params.get("job_id", ""))
    store, actor = get_store(request), actor_from(request)
    found = None if job_id is None else await run(jobs.get_job, store, job_id)
    if found is None or found.user_id != actor.user.id:
        return not_found("no such job")
    try:
        restored = await run(jobs.restore_job, store, found.id, actor.user.id, actor.is_admin)
    except RestoreError as refusal:
        return restore_refused(refusal)
    audit(request, KIND_ADMIN, "job restored", {"job_id": found.id})
    return JSONResponse(restored.to_public())


async def _remove(request: Request, job: jobs.Job) -> None:
    store = get_store(request)
    if job.active:
        await run(jobs.cancel_job, store, job.id)
        await get_dispatcher(request).cancel(store.scope, job.id)
    await run(jobs.soft_delete_job, store, job.id, actor_from(request).user.id)


@route("POST /api/batches/delete", summary="Delete a batch", tag=TAG, raw_body=RAW, errors=(400, 404), mcp_http=PAGE_ONLY)
async def delete_batch(request: Request) -> dict[str, Any]:
    """Every video of one batch, and its combined deck. The videos can be put
    back one by one (restore_job); the combined deck is made from them, so it
    is simply made again. With delete_google, all their Google Slides decks go
    to the Drive trash first; if any of that fails nothing is deleted here
    (decks already trashed stay in the Drive trash, where they can be
    restored)."""
    body = await _checked_body(request)
    if body is None:
        return forbidden("invalid csrf token")
    batch = body.get("batch")
    if not isinstance(batch, str) or not batch:
        return bad_request("malformed request body")
    store, cfg = get_store(request), get_config(request)
    user_id = actor_from(request).user.id
    found = [job for job in await run(jobs.list_user_jobs, store, user_id) if job.batch == batch]
    combo = await run(combined.find, store, user_id, batch)
    if not found and combo is None:
        return not_found("no such batch")

    if body.get("delete_google") is True:
        decks = [item for item in found if item.gslides_file_id]
        if combo is not None and combo.gslides_file_id:
            decks.append(combo)
        failures = 0
        last = ""
        for item in decks:
            try:
                await run(exports.delete_google_deck, store, cfg, item)
            except (exports.ExportError, oauth.GoogleError) as failure:
                failures += 1
                last = str(failure)
        if failures:
            return error(502, f"{failures} of {len(decks)} Google Slides deck(s) could not be deleted: {last}")
        for job in found:
            if job.gslides_file_id:
                await run(jobs.forget_gslides, store, job.id, job.gslides_file_id)

    for job in found:
        await _remove(request, job)
    if combo is not None:
        await run(combined.delete, store, combo.id)
        await run(files.delete_combined_files, cfg, combo.id)
    audit(request, KIND_ADMIN, "batch deleted", {"batch": batch, "jobs": [job.id for job in found]})
    return JSONResponse({"ok": True, "deleted": len(found), "job_ids": [job.id for job in found]})


def _drop_empty_combined(store, cfg, user_id: int, batch: str) -> None:
    """The batch's last video is gone, so its combined deck record and file
    go too. A Google deck it made stays in Drive."""
    if any(other.batch == batch for other in jobs.list_user_jobs(store, user_id)):
        return
    combo = combined.find(store, user_id, batch)
    if combo is not None:
        combined.delete(store, combo.id)
        files.delete_combined_files(store, combo.id)


@route("POST /api/jobs/{job_id}/slides/{n}/exclude", summary="Leave one slide out, or put it back", tag=TAG, raw_body=RAW, errors=(400, 404), mcp_http=PAGE_ONLY)
async def set_slide_excluded(request: Request, body: SlidePath) -> dict[str, Any]:
    body = await read_json(request)
    if body is None:
        return bad_request("malformed request body")
    if not check_csrf(request, body.get("csrf_token")):
        return forbidden("invalid csrf token")
    excluded = body.get("excluded")
    if not isinstance(excluded, bool):
        return bad_request("excluded must be true or false")
    job = await owned_job(request)
    raw_n = request.path_params.get("n", "")
    if job is None or not raw_n.isdigit():
        return not_found("no such slide")
    updated = await run(jobs.set_slide_excluded, get_store(request), job.id, int(raw_n), excluded)
    if updated is None:
        return not_found("no such slide")
    return JSONResponse({"ok": True, "included_count": len(updated.included_slides)})


class SlidesExcluded(JobPath):
    slides: Annotated[list[int], Meta(max_length=100000, description="Slide numbers, from get_job.")]
    excluded: Annotated[bool, Meta(description="true leaves the slides out of the deck, false puts them back.")]


class IncludedCount(Reply):
    ok: bool
    included_count: int


@route(
    "POST /api/jobs/{job_id}/slides/exclude", summary="Leave slides out, or put them back", tag=TAG, errors=(404,),
    description="Choose which slides go in the deck. excluded: true leaves the numbered slides out, false puts them back.",
    mcp="set_slides_excluded",
)
def set_slides_excluded(request: Request, body: SlidesExcluded) -> IncludedCount:
    job = own_job(request, body.job_id)
    updated = jobs.set_slides_excluded(get_store(request), job.id, body.slides, body.excluded)
    if updated is None:
        raise Refused(404, "no such slide")
    return IncludedCount(ok=True, included_count=len(updated.included_slides))

@route(
    "POST /api/jobs/{job_id}/slides/reset", summary="Put the slide choice back to what was detected", tag=TAG,
    errors=(404, 409),
    description="Every slide goes back in or out of the deck as detection first chose: build steps out, the rest in.",
    mcp="reset_slide_selection",
)
def reset_slide_selection(request: Request, body: JobPath) -> IncludedCount:
    job = own_job(request, body.job_id)
    updated = jobs.reset_slides_excluded(get_store(request), job.id)
    if updated is None:
        raise Refused(409, "only a finished job's slides can be chosen")
    return IncludedCount(ok=True, included_count=len(updated.included_slides))


class SlideTime(SlidePath):
    sec: Annotated[float | None, Meta(description="Seconds into the video, or null for the frame detection chose.")] = None


class SlideTimeReply(Reply):
    ok: bool
    n: int
    captured_sec: float
    auto_captured_sec: float
    v: int


@route(
    "POST /api/jobs/{job_id}/slides/{n}/time", summary="Move a slide to another moment of the video", tag=TAG,
    errors=(400, 404, 409),
    description=(
        "Make the slide show the frame at sec (seconds into the video, snapped to a whole frame), or with sec null, "
        "the frame detection chose. Its image and thumbnail change, and decks made before are cleared."
    ),
    mcp="set_slide_time",
)
def set_slide_time(request: Request, body: SlideTime) -> SlideTimeReply:
    job = own_job(request, body.job_id)
    if body.sec is not None and not 0 <= body.sec <= MAX_SLIDE_SEC:
        raise Refused(400, "sec must be a time within the video")
    try:
        updated = retime.move(get_config(request), get_store(request), job.id, body.n, body.sec)
    except KeyError:
        raise Refused(404, "no such slide") from None
    except retime.RetimeError as failure:
        raise Refused(409, str(failure)) from None
    slide = next(slide for slide in updated.slides if slide["n"] == body.n)
    return SlideTimeReply(ok=True, n=body.n, captured_sec=slide["captured_sec"],
                          auto_captured_sec=slide.get("auto_captured_sec", slide["captured_sec"]), v=slide.get("v", 0))


@route("POST /api/jobs/{job_id}/crop/detect", summary="Find the slide area", tag=TAG, raw_body=RAW, errors=(404,), mcp_http=PAGE_ONLY)
async def detect_crop(request: Request, body: JobPath) -> dict[str, Any]:
    """Where the slide area is -- a suggestion for Review to show, not applied."""
    body = await read_json(request)
    if body is None:
        return bad_request("malformed request body")
    if not check_csrf(request, body.get("csrf_token")):
        return forbidden("invalid csrf token")
    job = await owned_job(request)
    if job is None or job.status != jobs.STATUS_READY or not job.slides:
        return not_found("no such finished job")
    found = await run(crops.detect, get_config(request), job)
    return JSONResponse({"box": list(found.box) if found.box else None, "reason": found.reason})


@route("POST /api/jobs/{job_id}/crop", summary="Crop a video's slides", tag=TAG, raw_body=RAW, errors=(400, 404, 409), mcp_http=PAGE_ONLY)
async def set_crop(request: Request, body: JobPath) -> dict[str, Any]:
    """{box: [x0, y0, x1, y1] | null}: cut every slide to the box, as
    fractions of the frame, or go back to full frames."""
    body = await read_json(request)
    if body is None:
        return bad_request("malformed request body")
    if not check_csrf(request, body.get("csrf_token")):
        return forbidden("invalid csrf token")
    raw = body.get("box")
    try:
        box = None if raw is None else crop.parse_box(raw)
    except ValueError as failure:
        return bad_request(str(failure))
    job = await owned_job(request)
    if job is None:
        return not_found("no such job")
    try:
        updated = await run(crops.apply, get_config(request), get_store(request), job.id, box)
    except crops.CropError as failure:
        return error(409, str(failure))
    return JSONResponse(updated.to_public(with_slides=True))


@route("POST /api/jobs/{job_id}/detect/preview", summary="Estimate a detection choice", tag=TAG, raw_body=RAW,
       errors=(400, 404), mcp_http=PAGE_ONLY)
async def preview_detect(request: Request, body: JobPath) -> dict[str, Any]:
    """{detect: {level, interval_sec?, knobs?}}: how many slides that choice
    would find, from the saved scan -- before duplicate filtering -- and
    every knob's resulting value. Nothing is changed."""
    body = await read_json(request)
    if body is None:
        return bad_request("malformed request body")
    if not check_csrf(request, body.get("csrf_token")):
        return forbidden("invalid csrf token")
    try:
        choice = levels.clean(body.get("detect"))
    except levels.DetectError as failure:
        return bad_request(str(failure))
    job = await owned_job(request)
    if job is None or job.status not in jobs.RETRYABLE_STATUSES or not job.duration_sec:
        return not_found("no such finished job")
    return JSONResponse(await run(detection.preview, get_config(request), job, choice))


class Redetect(JobPath):
    level: Annotated[Literal["strict", "default", "relaxed", "loose", "interval"], Meta(
        description="How hard to look: strict finds fewer slides, relaxed and loose more; interval captures every interval_sec seconds whatever the picture does.")] = "default"
    interval_sec: Annotated[float, Meta(ge=levels.INTERVAL_MIN_SEC, le=levels.INTERVAL_MAX_SEC, description="Seconds between captures, for level interval.")] = levels.INTERVAL_DEFAULT_SEC
    knobs: Annotated[dict[str, Any], Meta(description="Exact values that override the level: coarse_diff_thresh, gradual_min_area, min_slide_sec, max_burst_sec, noise_filter, noise_min_rate, region_min_diff.")] = {}
    all_levels: Annotated[bool, Meta(description="Capture for every level (strict to loose) in this run, so later level changes are instant. Only for a level other than interval, with no knobs.")] = False


@route(
    "POST /api/jobs/{job_id}/redetect", summary="Find slides again", tag=TAG, errors=(400, 404, 409),
    description="Run a finished video again with another detection level -- use it when too few (or too many) slides were found. "
    "It reuses the saved scan, so it is much quicker than a full run. The slides are replaced, including any choices made about them; the crop is kept. "
    "A video already captured at every level (all_levels) switches to strict, default, relaxed or loose at once instead, without running: "
    "the reply then has switched: true, and slides left out or brought back by hand stay that way.",
    mcp="redetect_job", destructive=True,
)
def redetect(request: Request, body: Redetect) -> dict[str, Any]:
    job = own_job(request, body.job_id)
    try:
        choice = levels.clean({"level": body.level, "interval_sec": body.interval_sec, "knobs": body.knobs})
    except levels.DetectError as failure:
        raise Refused(400, str(failure)) from None
    plain = levels.is_plain(choice)
    if job.all_levels and plain and job.status == jobs.STATUS_READY:
        # Every level's slides are already here: switch, no run.
        switched = jobs.switch_level(get_store(request), job.id, levels.level_of(choice))
        if switched is None:
            raise Refused(409, "a deck is being made from this video -- try again when it is done")
        return {**switched.to_public(), "switched": True}
    if not job.can_rerun:
        raise Refused(409, "the uploaded video was not kept after processing -- upload it again"
                      if job.status in jobs.RETRYABLE_STATUSES else "only a finished, failed or cancelled job can be run again")
    queued = jobs.redetect_job(get_store(request), job.id, choice, all_levels=body.all_levels and plain)
    if queued is None:
        raise Refused(409, "only a finished, failed or cancelled job can be run again")
    from_thread.run_sync(get_dispatcher(request).poke)
    return queued.to_public()
