"""Chunked video uploads from the browser.

    POST /api/uploads                      {filename, size, batch?} -> {id, chunk_bytes}
    POST /api/uploads/{id}/chunk?offset=N  raw bytes, X-CSRF-Token header
    POST /api/uploads/{id}/complete        -> the new job
    POST /api/uploads/{id}/abort

Chunks rather than one request: a lecture recording is gigabytes, and one
request that size is one network hiccup away from starting over. Each chunk
is its own request with its own body limit (uploads.chunk_bytes, applied to
the chunk route alone), and is accepted only at exactly the offset received
so far -- so a retried chunk is harmless and a gap is impossible.

The chunk body is raw bytes, so the CSRF token travels in a header instead
of the JSON body. It is checked by the same check_csrf.
"""
from __future__ import annotations

import os

from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.apidocs import ADMIN, PUBLIC, SESSION_ONLY, route
from app.routes.video_types import PAGE_ONLY, RAW, TAG, CombinedPath, JobPath, SlidePath, UploadPath
from app.core.db import Store
from app.core.error_codes import CODE_INSTANCE_QUOTA
from app.core.security import actor_from, check_csrf
from app.jobs import files
from app.models import jobs, uploads
from app.pipeline.tunables import VIDEO_EXTENSIONS
from app.routes.helpers import (
    bad_request,
    error,
    forbidden,
    get_config,
    get_dispatcher,
    get_store,
    not_found,
    read_json,
    run,
    Refused,
)
from app.routes.instance_limits import instance_rules
from app.routes.owner_instances import folder_bytes

CSRF_HEADER = "x-csrf-token"
BATCH_MAX = 200


def video_room(request: Request, size: int) -> None:
    """Refuse a video that would take the request's instance past the
    storage the owner allows it (Instances -> Limits, storage_bytes; 0 is no
    limit). Everything the instance keeps is under its storage directory, so
    that is what is measured. A YouTube video's size is not known before it
    is downloaded, so it is refused only once the instance is full (size 0).
    Reads the disk: call it from a worker thread."""
    limits, _ = instance_rules(request)
    if limits.storage_bytes == 0:
        return
    used = folder_bytes(get_store(request).storage_dir)
    if used + size > limits.storage_bytes or used >= limits.storage_bytes:
        raise Refused(413, "this instance has no room left for that video", code=CODE_INSTANCE_QUOTA)


async def _owned_upload(request: Request) -> uploads.Upload | None:
    upload_id = request.path_params.get("upload_id", "")
    try:
        files.upload_part_path(get_store(request), upload_id)
    except ValueError:
        return None
    upload = await run(uploads.get_upload, get_store(request), upload_id)
    if upload is None or upload.user_id != actor_from(request).user.id:
        return None
    return upload


def _create_part_file(store: Store, upload_id: str) -> None:
    path = files.upload_part_path(store, upload_id)
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600))


@route("POST /api/uploads", summary="Start a video upload", tag=TAG, raw_body=RAW, errors=(400, 404, 413), mcp_http=PAGE_ONLY)
async def start_upload(request: Request) -> dict[str, Any]:
    body = await read_json(request)
    if body is None:
        return bad_request("malformed request body")
    if not check_csrf(request, body.get("csrf_token")):
        return forbidden("invalid csrf token")
    cfg = get_config(request)
    filename, size, batch = body.get("filename"), body.get("size"), body.get("batch")
    if not isinstance(filename, str) or not filename.strip():
        return bad_request("filename is required")
    if files.safe_extension(filename, VIDEO_EXTENSIONS) is None:
        return bad_request("not a supported video type (" + ", ".join(VIDEO_EXTENSIONS) + ")")
    if not isinstance(size, int) or isinstance(size, bool) or size <= 0:
        return bad_request("size must be a positive whole number of bytes")
    if size > cfg.upload_max_bytes:
        return error(413, "that video is larger than this server accepts")
    if batch is not None and (not isinstance(batch, str) or len(batch) > BATCH_MAX):
        return bad_request("batch must be a short name")
    try:
        await run(video_room, request, size)
    except Refused as refusal:
        return refusal.response(request)

    upload = await run(uploads.create_upload, get_store(request), actor_from(request).user.id,
                       os.path.basename(filename.strip()), size, (batch or "").strip() or None)
    await run(_create_part_file, get_store(request), upload.id)
    return JSONResponse({"id": upload.id, "chunk_bytes": cfg.upload_chunk_bytes})


def _write_chunk(store: Store, upload_id: str, offset: int, data: bytes) -> None:
    with open(files.upload_part_path(store, upload_id), "r+b") as handle:
        handle.seek(offset)
        handle.write(data)


@route("POST /api/uploads/{upload_id}/chunk", summary="Send the next piece of an upload", tag=TAG, body_type="application/octet-stream", errors=(400, 404, 409), mcp_http=PAGE_ONLY)
async def upload_chunk(request: Request, body: UploadPath) -> dict[str, Any]:
    if not check_csrf(request, request.headers.get(CSRF_HEADER)):
        return forbidden("invalid csrf token")
    upload = await _owned_upload(request)
    if upload is None:
        return not_found("no such upload")
    raw_offset = request.query_params.get("offset", "")
    if not raw_offset.isdigit():
        return bad_request("offset is required")
    offset = int(raw_offset)
    if offset != upload.received:
        # Tell the client where to resume rather than just refusing.
        return JSONResponse({"error": "unexpected offset", "received": upload.received}, status_code=409)

    data = await request.body()
    if not data:
        return bad_request("empty chunk")
    if offset + len(data) > upload.size:
        return bad_request("chunk runs past the declared size")
    await run(_write_chunk, get_store(request), upload.id, offset, data)
    received = await run(uploads.advance, get_store(request), upload.id, offset, len(data))
    if received is None:
        current = await run(uploads.get_upload, get_store(request), upload.id)
        return JSONResponse({"error": "unexpected offset", "received": current.received if current else 0},
                            status_code=409)
    return JSONResponse({"received": received})


def _move_into_job(store: Store, upload: uploads.Upload, job_id: int, extension: str) -> str:
    directory = files.job_dir(store, job_id)
    directory.mkdir(parents=True, exist_ok=True)
    name = files.SOURCE_STEM + extension
    files.upload_part_path(store, upload.id).replace(directory / name)
    return name


@route("POST /api/uploads/{upload_id}/complete", summary="Finish an upload", tag=TAG, raw_body=RAW, status=201, errors=(404, 409), mcp_http=PAGE_ONLY)
async def complete_upload(request: Request, body: UploadPath) -> dict[str, Any]:
    body = await read_json(request)
    if body is None:
        return bad_request("malformed request body")
    if not check_csrf(request, body.get("csrf_token")):
        return forbidden("invalid csrf token")
    upload = await _owned_upload(request)
    if upload is None:
        return not_found("no such upload")
    if not upload.complete:
        return JSONResponse({"error": "upload is incomplete", "received": upload.received}, status_code=409)

    store = get_store(request)
    extension = files.safe_extension(upload.filename, VIDEO_EXTENSIONS) or ".mp4"
    title = os.path.splitext(upload.filename)[0]
    # Video first, job second: once the job exists it is queued, and the
    # dispatcher may claim it at once.
    job_id = await run(jobs.reserve_id, store)
    source_file = await run(_move_into_job, store, upload, job_id, extension)
    await run(uploads.delete_upload, store, upload.id)
    job = await run(jobs.create_job, store, upload.user_id, jobs.SOURCE_UPLOAD, title,
                    batch=upload.batch, source_file=source_file, job_id=job_id)
    get_dispatcher(request).poke()
    return JSONResponse(job.to_public(), status_code=201)


@route("POST /api/uploads/{upload_id}/abort", summary="Abandon an upload", tag=TAG, raw_body=RAW, errors=(404,), mcp_http=PAGE_ONLY)
async def abort_upload(request: Request, body: UploadPath) -> dict[str, Any]:
    body = await read_json(request)
    if body is None:
        return bad_request("malformed request body")
    if not check_csrf(request, body.get("csrf_token")):
        return forbidden("invalid csrf token")
    upload = await _owned_upload(request)
    if upload is None:
        return not_found("no such upload")
    store = get_store(request)
    await run(uploads.delete_upload, store, upload.id)
    await run(lambda: files.upload_part_path(store, upload.id).unlink(missing_ok=True))
    return JSONResponse({"ok": True})
