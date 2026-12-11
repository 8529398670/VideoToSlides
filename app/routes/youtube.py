"""Queue YouTube videos: one URL in, one job per video out.

Expanding a playlist is a network call to YouTube, done here so the user
sees at once how many jobs a URL became (and gets an error for a bad URL
straight away rather than from a failed job later). The downloads
themselves happen in the workers.
"""
from __future__ import annotations

from typing import Any

from typing import Annotated

from anyio import from_thread
from msgspec import Meta
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.core.config import Config
from app.core.db import Store
from app.core.security import actor_from, check_csrf
from app.jobs import files
from app.models import jobs, youtube_cookies
from app.apidocs import Reply, route
from app.apidocs import Request as RequestType
from app.routes.helpers import Refused, get_config, get_dispatcher, get_store
from app.routes.uploads import video_room
from app.routes.video_types import TAG
from app.sources import youtube


def _queue(store: Store, user_id: int, playlist: youtube.Playlist | None, entries: list[youtube.Entry]) -> list[jobs.Job]:
    return [
        jobs.create_job(store, user_id, jobs.SOURCE_YOUTUBE, entry.title, source_url=entry.url,
                        batch=playlist.title if playlist else None, playlist=entry.playlist_info(playlist))
        for entry in entries
    ]


def queue_url(store: Store, cfg: Config, user_id: int, raw_url: Any) -> list[jobs.Job]:
    """Queue what a URL names. Raises youtube.YouTubeError for a bad one, with
    a message safe to show. Shared with the MCP tool."""
    url = youtube.normalize_url(raw_url)
    if url is None:
        raise youtube.YouTubeError("that is not a YouTube URL")
    cookies_txt = youtube_cookies.cookies_for(store, user_id)
    sign_in = youtube.SignIn(cookies_txt) if cookies_txt else None
    try:
        playlist, entries = youtube.expand(url, cfg.youtube_max_playlist_items, sign_in, files.tmp_dir(store))
    except youtube.YouTubeError as failure:
        if sign_in is not None:
            youtube_cookies.set_stale(store, user_id, sign_in.cookies_txt, failure.signed_out)
        raise
    return _queue(store, user_id, playlist, entries)


class AddYoutube(RequestType):
    url: Annotated[str, Meta(min_length=1, max_length=2048, description="A YouTube video, playlist or channel tab address.")]


class Queued(Reply):
    batch: str | None
    jobs: list[dict[str, Any]]


@route(
    "POST /api/jobs/youtube", summary="Add a YouTube video or playlist", tag=TAG, status=201, errors=(400, 404, 413),
    description="Queue a YouTube video, playlist or channel tab for slide extraction: one job per video. "
    "It runs in the background; follow it with list_jobs.",
    mcp="add_youtube",
)
def add_youtube(request: Request, body: AddYoutube) -> Queued:
    cfg = get_config(request)
    if not cfg.youtube_enabled:
        raise Refused(404, "YouTube import is switched off")
    video_room(request, 0)
    try:
        created = queue_url(get_store(request), cfg, actor_from(request).user.id, body.url)
    except youtube.YouTubeError as failure:
        raise Refused(400, str(failure)) from None
    from_thread.run_sync(get_dispatcher(request).poke)
    return Queued(batch=created[0].batch if created else None, jobs=[job.to_public() for job in created])
