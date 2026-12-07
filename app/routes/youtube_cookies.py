"""A user's YouTube cookies (from a signed-in youtube.com session), so their
downloads run signed in. See app/models/youtube_cookies.py.

    GET  /api/youtube/cookies          what is saved (never the cookies)
    POST /api/youtube/cookies          {cookies: "<cookies.txt>"} -- replace
    POST /api/youtube/cookies/import   {browser} -- read them from a browser
    POST /api/youtube/cookies/delete

Saving and importing need a browser session, not an API key: handing the
server a credential for an outside account is a person's decision, like
linking Google.

Importing reads a browser on the machine the server runs on, so it is only
offered when that machine is plausibly the user's own: the owner's account,
on a server not running in the container. Anyone else would be handed the
owner's YouTube session.
"""
from __future__ import annotations

from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from app.apidocs import SESSION_ONLY, route
from app.core.layout import in_container
from app.core.logs import KIND_AUTH
from app.core.security import actor_from, check_csrf
from app.models import users, youtube_cookies
from app.routes.helpers import bad_request, error, forbidden, get_config, get_store, not_found, read_json, run
from app.routes.logs import audit
from app.routes.video_types import PAGE_ONLY, RAW, TAG
from app.sources import youtube

COOKIES_MAX_CHARS = youtube_cookies.MAX_BYTES


def can_import(request: Request) -> bool:
    return not in_container() and actor_from(request).user.id == users.get_owner_id(get_store(request))


async def _status(request: Request) -> dict[str, Any]:
    saved = await run(youtube_cookies.get, get_store(request), actor_from(request).user.id)
    return {
        "enabled": get_config(request).youtube_enabled,
        "saved": saved.to_public() if saved else None,
        "can_import": await run(can_import, request),
        "browsers": list(youtube.BROWSERS),
    }


async def _checked(request: Request) -> dict[str, Any] | JSONResponse:
    if not get_config(request).youtube_enabled:
        return not_found("YouTube import is switched off")
    body = await read_json(request)
    if body is None:
        return bad_request("malformed request body")
    if not check_csrf(request, body.get("csrf_token")):
        return forbidden("invalid csrf token")
    return body


@route("GET /api/youtube/cookies", summary="YouTube cookies status", tag=TAG, mcp_http=PAGE_ONLY)
async def status(request: Request) -> dict[str, Any]:
    return JSONResponse(await _status(request))


@route("POST /api/youtube/cookies", summary="Save YouTube cookies", tag=TAG, access=SESSION_ONLY, raw_body=RAW,
       errors=(400, 404))
async def save(request: Request) -> dict[str, Any]:
    """{cookies: text}: a Netscape cookies.txt, a JSON export (Cookie-Editor,
    EditThisCookie) or a Cookie header. Only the YouTube and Google cookies
    in it are kept."""
    body = await _checked(request)
    if isinstance(body, JSONResponse):
        return body
    raw = body.get("cookies")
    if not isinstance(raw, str) or len(raw) > COOKIES_MAX_CHARS:
        return bad_request("cookies must be text: a cookies.txt, a JSON export or a Cookie header", "cookies")
    try:
        text, count, expires_at = await run(youtube_cookies.parse_text, raw)
    except youtube_cookies.CookiesError as failure:
        return bad_request(str(failure), "cookies")
    await run(youtube_cookies.save, get_store(request), actor_from(request).user.id, text, count, expires_at,
              youtube_cookies.SOURCE_UPLOAD)
    audit(request, KIND_AUTH, "youtube cookies saved")
    return JSONResponse(await _status(request))


@route("POST /api/youtube/cookies/import", summary="Import YouTube cookies from a browser", tag=TAG,
       access=SESSION_ONLY, raw_body=RAW, errors=(400, 403, 404))
async def import_from_browser(request: Request) -> dict[str, Any]:
    """{browser}: read the cookies of a browser on the server's own machine.
    The owner only, and not in the container."""
    body = await _checked(request)
    if isinstance(body, JSONResponse):
        return body
    if not await run(can_import, request):
        return forbidden("importing from a browser only works for the owner, on a server running on their own computer")
    browser = body.get("browser")
    if browser not in youtube.BROWSERS:
        return bad_request("unknown browser", "browser")
    try:
        jar = await run(youtube.browser_cookies, browser)
        text, count, expires_at = await run(youtube_cookies.filter_jar, jar)
    except (youtube.YouTubeError, youtube_cookies.CookiesError) as failure:
        return error(400, str(failure))
    await run(youtube_cookies.save, get_store(request), actor_from(request).user.id, text, count, expires_at,
              youtube_cookies.SOURCE_BROWSER_PREFIX + browser)
    audit(request, KIND_AUTH, f"youtube cookies imported from {browser}")
    return JSONResponse(await _status(request))


@route("POST /api/youtube/cookies/delete", summary="Remove YouTube cookies", tag=TAG, access=SESSION_ONLY,
       raw_body=RAW, errors=(404,))
async def delete(request: Request) -> dict[str, Any]:
    body = await _checked(request)
    if isinstance(body, JSONResponse):
        return body
    store, user_id = get_store(request), actor_from(request).user.id
    if await run(youtube_cookies.get, store, user_id) is not None:
        await run(youtube_cookies.delete, store, user_id)
        audit(request, KIND_AUTH, "youtube cookies removed")
    return JSONResponse(await _status(request))
