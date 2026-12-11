"""The slide images themselves, full size and thumbnail. Served through
these routes rather than as static files because they are private: only the
job's owner can fetch them.

Image URLs carry ?r=<run>.<v>: the run changes whenever a job is retried
or cropped, and v whenever a slide is moved to another frame, so a long
private cache is safe -- a new image is a new URL."""
from __future__ import annotations

from pathlib import Path

from typing import Annotated, Any

from msgspec import Meta

from starlette.requests import Request
from starlette.responses import FileResponse, Response

from app.apidocs import ADMIN, PUBLIC, QUERY, SESSION_ONLY, route
from app.routes.video_types import PAGE_ONLY, RAW, TAG, CombinedPath, JobPath, SlidePath, UploadPath
from app.jobs import files, retime
from app.pipeline import runner
from app.models.jobs import Job
from app.routes.helpers import error, get_config, get_store, not_found, owned_job, run

IMAGE_CACHE = "private, max-age=604800, immutable"
# A frame of the video never changes, but the crop it is cut to can.
PEEK_CACHE = "private, max-age=300"


def _slide_file(job: Job, raw_n: str) -> str | None:
    if not raw_n.isdigit():
        return None
    n = int(raw_n)
    for slide in job.slides:
        if slide["n"] == n:
            return slide["file"]
    return None


async def _serve(request: Request, directory_of) -> Response:
    job = await owned_job(request)
    name = None if job is None else _slide_file(job, request.path_params.get("n", ""))
    if job is None or name is None:
        return not_found("no such slide")
    path: Path = directory_of(get_store(request), job.id) / name
    if not path.is_file():
        return not_found("no such slide")
    return FileResponse(path, media_type="image/jpeg", headers={"cache-control": IMAGE_CACHE})


@route("GET /api/jobs/{job_id}/slides/{n}", summary="A slide image", tag=TAG, reply_type="image/jpeg", errors=(404,), mcp_http=PAGE_ONLY)
async def slide_image(request: Request, body: SlidePath) -> Response:
    return await _serve(request, files.slides_dir)


@route("GET /api/jobs/{job_id}/thumbs/{n}", summary="A slide thumbnail", tag=TAG, reply_type="image/jpeg", errors=(404,), mcp_http=PAGE_ONLY)
async def thumb_image(request: Request, body: SlidePath) -> Response:
    return await _serve(request, files.thumbs_dir)


@route("GET /api/jobs/{job_id}/frames/{n}", summary="A slide's uncropped frame", tag=TAG, reply_type="image/jpeg", errors=(404,), mcp_http=PAGE_ONLY)
async def frame_image(request: Request, body: SlidePath) -> Response:
    """The uncropped capture, for drawing a crop on in Review."""
    return await _serve(request, lambda store, job_id: runner.frames_dir(files.job_dir(store, job_id)))


class PeekQuery(JobPath):
    t: Annotated[float, QUERY, Meta(ge=0, le=7 * 24 * 3600, description="Seconds into the video.", extra={"error": "t must be a time within the video"})] = 0.0


@route("GET /api/jobs/{job_id}/peek", summary="A frame of the video at any moment", tag=TAG, reply_type="image/jpeg",
       errors=(400, 404, 409), mcp_http=PAGE_ONLY)
async def peek_frame(request: Request, body: PeekQuery) -> Response:
    """The frame at t, cut to the job's crop and scaled down: what a slide
    would show if moved there (Review -> Adjust time)."""
    job = await owned_job(request)
    if job is None:
        return not_found("no such job")
    try:
        image = await run(retime.preview, get_config(request), get_store(request), job, body.t)
    except retime.RetimeError as failure:
        return error(409, str(failure))
    return Response(image, media_type="image/jpeg", headers={"cache-control": PEEK_CACHE})
