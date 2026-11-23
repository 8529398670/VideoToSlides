"""The slide images themselves, full size and thumbnail. Served through
these routes rather than as static files because they are private: only the
job's owner can fetch them.

Image URLs carry ?r=<run>, which changes whenever a job is retried, so a
long private cache is safe -- a new run is a new URL."""
from __future__ import annotations

from pathlib import Path

from typing import Any

from starlette.requests import Request
from starlette.responses import FileResponse, Response

from app.apidocs import ADMIN, PUBLIC, SESSION_ONLY, route
from app.routes.video_types import PAGE_ONLY, RAW, TAG, CombinedPath, JobPath, SlidePath, UploadPath
from app.jobs import files
from app.pipeline import runner
from app.models.jobs import Job
from app.routes.helpers import get_config, not_found, owned_job

IMAGE_CACHE = "private, max-age=604800, immutable"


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
    path: Path = directory_of(get_config(request), job.id) / name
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
    return await _serve(request, lambda cfg, job_id: runner.frames_dir(files.job_dir(cfg, job_id)))
