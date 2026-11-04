"""The URL map -- the only place that knows every route this server answers.
Read build_routes top to bottom to see the whole surface.

Two halves. The template's: logging in, managing who can log in, issuing
the API keys that let non-browser callers in, and reading the UI's text. And
this app's: getting videos in (uploads, YouTube), following and steering the
jobs that turn them into slides, and exporting the result as a PowerPoint or
Google Slides deck. Every job route is "any signed-in user, own jobs only".

Protection comes from where a route is registered. group() attaches guards to
each route it builds, so a protected route cannot be written without its
guard, and the list below is a complete statement of who may call what.
Guards attach per route (Starlette's Route(middleware=...)), not per path
prefix, so a group never leaks onto routes outside it.
"""
from __future__ import annotations

from typing import Callable, Sequence

from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import BaseRoute, Route

from app.core.config import Config
from app.core.security import Guard, RequireAdmin, RequireAPIKey, RequireLogin, RequireOwner, RequireSession
from app.core.static_files import StaticServer
from app.mcp.protocol import Server as MCPServer
from app.routes import (
    account,
    admin,
    api_keys,
    app_settings,
    auth,
    combined,
    exports,
    google,
    invite_links,
    join,
    jobs,
    logs,
    mcp_tools,
    meta,
    settings,
    slides,
    team,
    uploads,
    youtube,
)
from app.routes.api_keys import RequireAPIKeys
from app.routes.helpers import get_config, not_found


class RequireMCP(Guard):
    """Makes /mcp answer 404 while server.mcp or auth.api_keys is off --
    exactly what an unregistered route would say. Checked per request rather
    than by registering /mcp or not, because both can be switched while the
    server runs."""

    def refuse(self, request: Request) -> Response | None:
        cfg = get_config(request)
        if not cfg.mcp_enabled or not cfg.api_keys_enabled:
            return not_found("not found")
        return None


def group(*guards: type) -> Callable[..., Route]:
    """A route builder whose routes all run behind the given guards, in
    order. Usage: signed_in = group(RequireLogin); signed_in("/api/me", me)."""
    middleware = [Middleware(guard) for guard in guards]

    def route(path: str, endpoint: Callable, methods: Sequence[str] = ("GET",),
              max_body_size: int | None = None) -> Route:
        # max_body_size replaces the app-wide limit for this one route.
        return Route(path, endpoint, methods=list(methods), middleware=middleware, max_body_size=max_body_size)

    return route


def build_routes(static_server: StaticServer, cfg: Config) -> list[BaseRoute]:
    """cfg is the configuration the server started with: it decides only
    what is set up once (the activity log's routes). Everything a request
    reads, it reads from the running configuration."""
    public = group()
    signed_in = group(RequireLogin)
    sessions_only = group(RequireLogin, RequireSession)
    # API keys: any signed-in user manages their own, from a browser session.
    my_keys = group(RequireAPIKeys, RequireLogin, RequireSession)
    # Admin only: deciding who gets in.
    admins = group(RequireAdmin)
    # The two admin routes that hand out a login link also require a browser
    # session. A login link becomes a session, and a session can mint API
    # keys -- so if an admin-scoped key could create accounts or reissue
    # links, a leaked key could turn itself into a fresh session and a fresh
    # key, and revoking the leaked one would not end the compromise. The rule
    # is: an API key may use what an account can do, but it never creates
    # credentials. See RequireSession.
    #
    # Deleting an account requires a session too, for a different reason: it
    # cannot be undone. A leaked admin key can disable accounts, which an
    # admin can reverse; it must not be able to erase them. Who may delete
    # whom (the owner rules) is enforced in credentials.delete_user.
    admin_sessions = group(RequireAdmin, RequireSession)
    # Admin view of every key in the app -- "who has standing access" -- and
    # the ability to revoke or delete someone else's.
    admin_keys = group(RequireAPIKeys, RequireAdmin, RequireSession)
    # Linking an outside account is a person's decision, like minting a key.
    signed_in_browser = group(RequireLogin, RequireSession)
    # An upload chunk is the one body bigger than server.body_limit_bytes.
    chunk_limit = cfg.upload_chunk_bytes + 65536
    # The activity log and the Settings screen: the owner only, from a
    # browser session -- not other admins, not any API key, not the signed
    # out; all of them get 404 (see RequireOwner).
    owner = group(RequireOwner)

    routes: list[BaseRoute] = [
        # Public: the login link's page and the call it makes, the UI's text
        # (needed to render the signed-out page at all), and the healthcheck.
        # Opening a login link only shows a page; the link is spent by the
        # POST that page sends when the person confirms. See auth.py.
        public("/login/{credential:path}", static_server.serve_login_page),
        public("/api/login", auth.redeem_login_link, ["POST"]),
        public("/api/language", meta.get_language),
        public("/api/health", meta.get_health),
        # Google sends the browser back here; the user is identified by the
        # single-use state, not the cookie. See app/routes/google.py.
        public("/api/google/callback", google.callback),
        # Public: invite links (see join.py). Holding the link is the
        # permission; like a login link, the GET only serves the page.
        public("/join/{credential:path}", static_server.serve_login_page),
        public("/api/join/info", join.join_info, ["POST"]),
        public("/api/join/match", join.join_match, ["POST"]),
        public("/api/join/claim", join.join_claim, ["POST"]),
        public("/api/join/create", join.join_create, ["POST"]),
        # Any signed-in user.
        signed_in("/api/me", account.me),
        signed_in("/api/account/rename", account.rename, ["POST"]),
        # A session only: a PIN lets its holder sign in through an invite
        # link, so a key that could set one could turn itself into a session.
        sessions_only("/api/account/pin", account.set_pin, ["POST"]),
        # A session only, for the same reason as every route that hands out
        # a login link: the link becomes a session. See admin_sessions above.
        sessions_only("/api/account/login-link", account.create_my_login_link, ["POST"]),
        signed_in("/api/logout", account.logout, ["POST"]),
        signed_in("/api/team", team.list_team),
        # Getting videos in.
        signed_in("/api/uploads", uploads.start_upload, ["POST"]),
        signed_in("/api/uploads/{upload_id}/chunk", uploads.upload_chunk, ["POST"], max_body_size=chunk_limit),
        signed_in("/api/uploads/{upload_id}/complete", uploads.complete_upload, ["POST"]),
        signed_in("/api/uploads/{upload_id}/abort", uploads.abort_upload, ["POST"]),
        signed_in("/api/jobs/youtube", youtube.add_youtube, ["POST"]),
        signed_in("/api/batches/delete", jobs.delete_batch, ["POST"]),
        # The caller's own jobs.
        signed_in("/api/jobs", jobs.list_jobs),
        signed_in("/api/jobs/{job_id}", jobs.get_job),
        signed_in("/api/jobs/{job_id}/cancel", jobs.cancel_job, ["POST"]),
        signed_in("/api/jobs/{job_id}/retry", jobs.retry_job, ["POST"]),
        signed_in("/api/jobs/{job_id}/delete", jobs.delete_job, ["POST"]),
        signed_in("/api/jobs/{job_id}/restore", jobs.restore_job, ["POST"]),
        signed_in("/api/jobs/{job_id}/slides/{n}", slides.slide_image),
        signed_in("/api/jobs/{job_id}/thumbs/{n}", slides.thumb_image),
        signed_in("/api/jobs/{job_id}/frames/{n}", slides.frame_image),
        signed_in("/api/jobs/{job_id}/slides/{n}/exclude", jobs.set_slide_excluded, ["POST"]),
        signed_in("/api/jobs/{job_id}/slides/exclude", jobs.set_slides_excluded, ["POST"]),
        signed_in("/api/jobs/{job_id}/crop", jobs.set_crop, ["POST"]),
        signed_in("/api/jobs/{job_id}/crop/detect", jobs.detect_crop, ["POST"]),
        signed_in("/api/jobs/{job_id}/export", exports.start_export, ["POST"]),
        signed_in("/api/jobs/{job_id}/gslides/delete", exports.delete_gslides, ["POST"]),
        signed_in("/api/jobs/{job_id}/download/pptx", exports.download_pptx),
        signed_in("/api/jobs/{job_id}/download/pdf", exports.download_pdf),
        signed_in("/api/jobs/{job_id}/download/images", exports.download_images),
        # A whole batch in one deck.
        signed_in("/api/combined", combined.list_combined),
        signed_in("/api/combined", combined.start_combined_export, ["POST"]),
        signed_in("/api/combined/{combined_id}/download/pptx", combined.download_combined_pptx),
        signed_in("/api/combined/{combined_id}/download/pdf", combined.download_combined_pdf),
        signed_in("/api/combined/{combined_id}/gslides/delete", combined.delete_combined_gslides, ["POST"]),
        # Google Slides export.
        signed_in("/api/google", google.status),
        signed_in_browser("/api/google/connect", google.connect, ["POST"]),
        signed_in_browser("/api/google/disconnect", google.disconnect, ["POST"]),
        my_keys("/api/keys", api_keys.list_my_keys),
        my_keys("/api/keys", api_keys.create_my_key, ["POST"]),
        my_keys("/api/keys/{key_id}/revoke", api_keys.revoke_my_key, ["POST"]),
        my_keys("/api/keys/{key_id}/delete", api_keys.delete_my_key, ["POST"]),
        my_keys("/api/keys/{key_id}/restore", api_keys.restore_my_key, ["POST"]),
        # Server-wide settings: admins, and saving only from a browser.
        admins("/api/settings", app_settings.get_settings),
        admin_sessions("/api/settings", app_settings.save_settings, ["POST"]),
        admins("/api/admin/users", admin.list_users),
        admin_sessions("/api/admin/users", admin.create_user, ["POST"]),
        admin_sessions("/api/admin/users/{user_id}/reissue-login", admin.reissue_login, ["POST"]),
        admins("/api/admin/users/{user_id}/disabled", admin.set_user_disabled, ["POST"]),
        admins("/api/admin/users/{user_id}/revoke-access", admin.revoke_access, ["POST"]),
        admin_sessions("/api/admin/users/{user_id}/delete", admin.delete_user, ["POST"]),
        # Invite links: one link for a group, each person who opens it joins
        # as a new user (see invite_links.py). Creating one needs a session for
        # the same reason as creating a user -- the link mints accounts and
        # sessions. Deleting one needs a session like deleting a user. Listing
        # and switching one off are safe for an admin key.
        admins("/api/admin/invite-links", invite_links.list_invite_links),
        admin_sessions("/api/admin/invite-links", invite_links.create_invite_link, ["POST"]),
        admins("/api/admin/invite-links/{link_id}/revoke", invite_links.revoke_invite_link, ["POST"]),
        admin_sessions("/api/admin/invite-links/{link_id}/delete", invite_links.delete_invite_link, ["POST"]),
        admin_sessions("/api/admin/invite-links/{link_id}/restore", invite_links.restore_invite_link, ["POST"]),
        admin_keys("/api/admin/keys", api_keys.list_all_keys),
        admin_keys("/api/admin/keys/{key_id}/revoke", api_keys.revoke_any_key, ["POST"]),
        admin_keys("/api/admin/keys/{key_id}/delete", api_keys.delete_any_key, ["POST"]),
        admin_keys("/api/admin/keys/{key_id}/restore", api_keys.restore_any_key, ["POST"]),
        # config.yaml, as the owner's Settings screen. See settings.py.
        owner("/api/owner/settings", settings.get_settings),
        owner("/api/owner/settings", settings.save_settings, ["POST"]),
    ]

    # The activity log (app/core/logs.py). Switched off in config.yaml, none
    # of it exists and track.js sends nothing.
    if cfg.logs.enabled:
        routes += [
            # What someone did on the page, sent by track.js. Theirs to send,
            # the owner's to read.
            signed_in("/api/logs/events", logs.record_ui_events, ["POST"]),
            owner("/api/owner/logs/days", logs.list_log_days),
            owner("/api/owner/logs/days/{date}", logs.get_log_day),
            owner("/api/owner/logs/days/{date}/download", logs.download_log_day),
            owner("/api/owner/logs/days/{date}/delete", logs.delete_log_day, ["POST"]),
            owner("/api/owner/logs/prune", logs.prune_logs, ["POST"]),
        ]

    # MCP: agents calling the app with an API key (see app/mcp and
    # mcp_tools.py). Keys only -- RequireAPIKey turns a browser session away --
    # and every tool runs at the key's effective role, so this is the API above
    # in another shape, not a wider one.
    #
    # Always registered: server.mcp and auth.api_keys can be switched while
    # the server runs, so RequireMCP checks them per request and answers 404
    # when either is off -- without API keys nothing could authenticate to it.
    mcp = MCPServer(mcp_tools.build_registry())
    routes += [
        group(RequireMCP, RequireAPIKey)("/mcp", mcp.endpoint, ["POST"]),
        group(RequireMCP)("/mcp", mcp.method_not_allowed, ["GET", "DELETE"]),
    ]

    return routes + [
        # Any other /api/ path is a JSON 404, not the index.html fallback.
        Route("/api/{rest:path}", meta.unknown_api),
        # Catch-all static serving. Must stay last -- it matches every
        # remaining path, so anything added after this line never runs.
        Route("/{path:path}", static_server.endpoint),
    ]
