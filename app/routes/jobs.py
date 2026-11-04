"""A signed-in user's jobs: list them, look at one, cancel, retry, delete --
one at a time, or a whole batch (playlist or dropped folder) at once.

Every handler works only on the caller's own jobs (owned_job). Starting a
job is not here -- it happens when an upload completes (uploads.py) or a
YouTube URL is submitted (youtube.py).
"""
from __future__ import annotations

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core.db import Store
from app.core.logs import KIND_ADMIN
from app.core.security import actor_from, check_csrf
from app.google import oauth
from app.jobs import crops, exports, files
from app.models import RestoreError, combined, jobs
from app.pipeline import crop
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
)
from app.routes.logs import audit


async def list_jobs(request: Request) -> Response:
    found = await run(jobs.list_user_jobs, get_store(request), actor_from(request).user.id)
    return JSONResponse([job.to_public() for job in found])


async def get_job(request: Request) -> Response:
    job = await owned_job(request)
    if job is None:
        return not_found("no such job")
    return JSONResponse(job.to_public(with_slides=True))


async def _checked_body(request: Request) -> dict | None:
    """The JSON body, or None when it is malformed or its csrf token is wrong."""
    body = await read_json(request)
    if body is None or not check_csrf(request, body.get("csrf_token")):
        return None
    return body


async def _csrf_ok(request: Request) -> bool:
    return await _checked_body(request) is not None


async def cancel_job(request: Request) -> Response:
    if not await _csrf_ok(request):
        return forbidden("invalid csrf token")
    job = await owned_job(request)
    if job is None:
        return not_found("no such job")
    cancelled = await run(jobs.cancel_job, get_store(request), job.id)
    if cancelled is None:
        return error(409, "the job is not running")
    await get_dispatcher(request).cancel(job.id)
    return JSONResponse(cancelled.to_public())


async def retry_job(request: Request) -> Response:
    if not await _csrf_ok(request):
        return forbidden("invalid csrf token")
    job = await owned_job(request)
    if job is None:
        return not_found("no such job")
    retried = await run(retry_checked, get_store(request), job)
    if isinstance(retried, str):
        return error(409, retried)
    get_dispatcher(request).poke()
    return JSONResponse(retried.to_public())


def retry_checked(store: Store, job: jobs.Job) -> jobs.Job | str:
    """Put a job back in the queue, or say why not. Shared with the MCP tool."""
    if job.status == jobs.STATUS_READY and not job.can_rerun:
        return "the uploaded video was not kept after processing -- upload it again"
    retried = jobs.retry_job(store, job.id)
    return "only a finished, failed or cancelled job can be run again" if retried is None else retried


async def delete_job(request: Request) -> Response:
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


async def restore_job(request: Request) -> Response:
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
        await get_dispatcher(request).cancel(job.id)
    await run(jobs.soft_delete_job, store, job.id, actor_from(request).user.id)


async def delete_batch(request: Request) -> Response:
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
        files.delete_combined_files(cfg, combo.id)


async def set_slide_excluded(request: Request) -> Response:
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


async def set_slides_excluded(request: Request) -> Response:
    """Several slides at once: {slides: [n, ...], excluded: bool}."""
    body = await read_json(request)
    if body is None:
        return bad_request("malformed request body")
    if not check_csrf(request, body.get("csrf_token")):
        return forbidden("invalid csrf token")
    excluded, numbers = body.get("excluded"), body.get("slides")
    if not isinstance(excluded, bool):
        return bad_request("excluded must be true or false")
    if not isinstance(numbers, list) or not all(isinstance(n, int) and not isinstance(n, bool) for n in numbers):
        return bad_request("slides must be a list of slide numbers")
    job = await owned_job(request)
    if job is None:
        return not_found("no such job")
    updated = await run(jobs.set_slides_excluded, get_store(request), job.id, numbers, excluded)
    if updated is None:
        return not_found("no such slide")
    return JSONResponse({"ok": True, "included_count": len(updated.included_slides)})


async def detect_crop(request: Request) -> Response:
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


async def set_crop(request: Request) -> Response:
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
