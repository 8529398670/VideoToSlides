"""Turning a finished job into a PowerPoint, a PDF and/or a Google Slides
deck, and downloading the results.

POST /export answers at once and builds in the background; the job's
`exports` field reports progress, which the page polls. Downloads build the
zip on demand and stream the last-built deck.
"""
from __future__ import annotations

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response

from app.core.config import Config
from app.core.db import Store
from app.core.security import check_csrf
from app.google import oauth
from app.jobs import exports, files
from app.models import google_accounts, jobs
from app.routes.helpers import (
    bad_request,
    error,
    forbidden,
    get_config,
    get_store,
    not_found,
    owned_job,
    read_json,
    run,
    spawn,
)

PPTX_MIME = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
PDF_MIME = "application/pdf"


NOTHING_INCLUDED = "every slide is excluded -- include at least one"


def _google_ready(store, cfg, user_id: int) -> bool:
    return cfg.google_enabled and google_accounts.get_account(store, user_id) is not None


async def start_export(request: Request) -> Response:
    body = await read_json(request)
    if body is None:
        return bad_request("malformed request body")
    if not check_csrf(request, body.get("csrf_token")):
        return forbidden("invalid csrf token")
    kinds = [kind for kind in jobs.EXPORT_KINDS if body.get(kind) is True]
    if not kinds:
        return bad_request("choose PowerPoint, PDF or Google Slides")
    # Converting again replaces the job's Google deck unless a copy is asked for.
    gslides_new = body.get("gslides_new") is True

    job = await owned_job(request)
    if job is None:
        return not_found("no such job")
    cfg, store = get_config(request), get_store(request)
    started = await run(start_checked, store, cfg, job, kinds)
    if isinstance(started, str):
        return error(409, started) if started != NOTHING_INCLUDED else bad_request(started)
    spawn(request, run(exports.run_export, store, cfg, job.id, kinds, gslides_new))
    return JSONResponse(started.to_public())


def start_checked(store: Store, cfg: Config, job: jobs.Job, kinds: list[str]) -> jobs.Job | str:
    """Mark the export as started, or say why it cannot. The caller then runs
    it. Shared with the MCP tool."""
    if jobs.EXPORT_GSLIDES in kinds and not _google_ready(store, cfg, job.user_id):
        return "connect your Google account first (Google Slides, in the sidebar)"
    if not job.included_slides:
        return NOTHING_INCLUDED
    started = jobs.start_export(store, job.id, kinds)
    return "the job is not ready, or that export is already running" if started is None else started


async def delete_gslides(request: Request) -> Response:
    """Move the job's Google Slides deck to the Drive trash and forget it.
    The job and its slides stay; Convert makes a fresh deck afterwards."""
    body = await read_json(request)
    if body is None or not check_csrf(request, body.get("csrf_token")):
        return forbidden("invalid csrf token")
    job = await owned_job(request)
    if job is None:
        return not_found("no such job")
    if (job.exports.get(jobs.EXPORT_GSLIDES) or {}).get("status") == jobs.EXPORT_WORKING:
        return error(409, "the Google Slides deck is being updated -- try again when it finishes")
    file_id = job.gslides_file_id
    if not file_id:
        return not_found("this video has no Google Slides deck")
    store = get_store(request)
    try:
        await run(exports.delete_google_deck, store, get_config(request), job)
    except (exports.ExportError, oauth.GoogleError) as failure:
        return error(502, f"the Google Slides deck could not be deleted: {failure}")
    updated = await run(jobs.forget_gslides, store, job.id, file_id)
    if updated is None:
        return error(409, "the Google Slides deck is being updated -- try again when it finishes")
    return JSONResponse(updated.to_public())


async def download_pptx(request: Request) -> Response:
    job = await owned_job(request)
    if job is None:
        return not_found("no such job")
    path = files.job_dir(get_config(request), job.id) / files.DECK_FILE
    if not path.is_file():
        return not_found("no deck has been built yet")
    return FileResponse(path, media_type=PPTX_MIME, filename=files.download_name(job.title, ".pptx"),
                        headers={"cache-control": "no-store"})


async def download_pdf(request: Request) -> Response:
    job = await owned_job(request)
    if job is None:
        return not_found("no such job")
    path = files.job_dir(get_config(request), job.id) / files.PDF_FILE
    if not path.is_file():
        return not_found("no PDF has been built yet")
    return FileResponse(path, media_type=PDF_MIME, filename=files.download_name(job.title, ".pdf"),
                        headers={"cache-control": "no-store"})


async def download_images(request: Request) -> Response:
    job = await owned_job(request)
    if job is None or job.status != jobs.STATUS_READY:
        return not_found("no such job")
    try:
        path = await run(exports.build_images_zip, get_config(request), job)
    except exports.ExportError as failure:
        return bad_request(str(failure))
    return FileResponse(path, media_type="application/zip", filename=files.download_name(job.title, ".zip"),
                        headers={"cache-control": "no-store"})
