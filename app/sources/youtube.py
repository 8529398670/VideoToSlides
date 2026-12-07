"""YouTube videos, playlists and channel tabs, through yt-dlp.

Only YouTube hosts are accepted. yt-dlp has a generic extractor that will
fetch any URL it is given, and a server that fetches arbitrary URLs on a
signed-in user's say-so can be pointed at its own internal network -- the
allowlist is what keeps this a YouTube feature rather than a proxy.

Downloads are video-only: slides need pixels, not sound, and skipping the
audio stream also skips the merge step that would otherwise need extra
scratch space.

yt-dlp needs a JavaScript runtime for YouTube's player code; deno and node
are both enabled and whichever is installed is used.

A user's own YouTube cookies (app/models/youtube_cookies.py), when they gave
some, go along as a SignIn: written to a private temporary file for the one
call, read back afterwards (yt-dlp saves the cookies YouTube rotated), and
deleted.
"""
from __future__ import annotations

import os
import re
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import parse_qs, urlencode, urlsplit

ALLOWED_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
URL_MAX = 2048
JS_RUNTIMES = {"deno": {}, "node": {}}
ANSI = re.compile(r"\x1b\[[0-9;]*m")
PLACEHOLDER_TITLES = {"[Private video]", "[Deleted video]"}
STREAM_MAX_WAIT_SECONDS = 30
# Browsers yt-dlp can read cookies from, in the order the page lists them.
BROWSERS = ("chrome", "firefox", "safari", "edge", "brave", "chromium", "opera", "vivaldi")
# Phrases in yt-dlp's errors that mean "YouTube wants a signed-in session".
SIGN_IN_HINTS = ("sign in", "cookies", "age-restricted", "members-only", "confirm you're not a bot", "login required")


class YouTubeError(Exception):
    """A URL that cannot be used, or a download that failed. Safe to show.
    signed_out: YouTube refused because the request was not signed in (or
    the cookies it carried no longer are)."""

    def __init__(self, message: str, signed_out: bool = False) -> None:
        super().__init__(message)
        self.signed_out = signed_out


@dataclass
class SignIn:
    """A user's cookies for one yt-dlp call. `updated` is the jar as yt-dlp
    left it afterwards, when that differs."""
    cookies_txt: str
    updated: str | None = None


@contextmanager
def _cookie_file(sign_in: SignIn | None, tmp_dir: Path | None) -> Iterator[str | None]:
    """A private copy of the cookies for yt-dlp's cookiefile option, removed
    afterwards. The copy yt-dlp rewrote is kept on sign_in.updated."""
    if sign_in is None:
        yield None
        return
    directory = str(tmp_dir) if tmp_dir is not None and Path(tmp_dir).is_dir() else None
    fd, path = tempfile.mkstemp(prefix="ytcookies-", suffix=".txt", dir=directory)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(sign_in.cookies_txt)
        yield path
        try:
            updated = Path(path).read_text(encoding="utf-8")
        except OSError:
            updated = None
        if updated and updated != sign_in.cookies_txt:
            sign_in.updated = updated
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


@dataclass
class Playlist:
    """Where a batch of videos came from: a playlist, or a channel tab."""
    title: str
    url: str
    # The list= id; None for a channel tab, which has no playlist links.
    list_id: str | None


@dataclass
class Entry:
    url: str
    title: str
    # 1-based position in the playlist, counting videos that were skipped.
    index: int | None = None
    video_id: str | None = None

    def playlist_info(self, playlist: Playlist | None) -> dict | None:
        """What a job keeps about its playlist, for the deck's notes."""
        if playlist is None:
            return None
        video_url = None
        if playlist.list_id and self.video_id:
            query = {"v": self.video_id, "list": playlist.list_id}
            if self.index:
                query["index"] = str(self.index)
            video_url = "https://www.youtube.com/watch?" + urlencode(query)
        return {"title": playlist.title, "url": playlist.url, "index": self.index, "video_url": video_url}


def normalize_url(raw: object) -> str | None:
    """The URL if it points at YouTube over http(s), otherwise None."""
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url or len(url) > URL_MAX:
        return None
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or (parts.hostname or "").lower() not in ALLOWED_HOSTS:
        return None
    if parts.username or parts.password or parts.port:
        return None
    return url


def video_id(url: str | None) -> str | None:
    """The v= id of a watch URL, or the path of a youtu.be one."""
    if not url:
        return None
    parts = urlsplit(url)
    if (parts.hostname or "").lower() == "youtu.be":
        return parts.path.strip("/") or None
    return (parse_qs(parts.query).get("v") or [None])[0]


def _options(**extra: object) -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        # The container's filesystem is read-only outside the data dir, and a
        # cache of YouTube player code is not worth a writable path.
        "cachedir": False,
        "js_runtimes": JS_RUNTIMES,
        "socket_timeout": 30,
        **extra,
    }


def _message(error: Exception) -> str:
    text = ANSI.sub("", str(error)).replace("ERROR: ", "").strip()
    return text.splitlines()[0][:300] if text else "YouTube download failed"


def _failure(error: Exception, sign_in: SignIn | None) -> YouTubeError:
    """yt-dlp's error as a YouTubeError, flagged when it is a sign-in
    refusal, with a pointer to what to do about it."""
    message = _message(error)
    if not any(hint in message.lower() for hint in SIGN_IN_HINTS):
        return YouTubeError(message)
    advice = ("your YouTube cookies may have expired -- add fresh ones under YouTube sign-in"
              if sign_in is not None else "add your YouTube cookies under YouTube sign-in and try again")
    return YouTubeError(f"{message} ({advice})", signed_out=True)


def browser_cookies(browser: str):  # -> http.cookiejar.CookieJar
    """The cookies of a browser on this machine (yt-dlp's reader). Raises
    YouTubeError with a message safe to show."""
    if browser not in BROWSERS:
        raise YouTubeError("unknown browser")
    from yt_dlp.cookies import extract_cookies_from_browser

    class Quiet:
        def debug(self, *_args: object, **_kwargs: object) -> None: ...
        def info(self, *_args: object, **_kwargs: object) -> None: ...
        def warning(self, *_args: object, **_kwargs: object) -> None: ...
        def error(self, *_args: object, **_kwargs: object) -> None: ...

    try:
        return extract_cookies_from_browser(browser, logger=Quiet())
    except Exception as error:  # noqa: BLE001 -- missing profile, locked database, Keychain refusal, ...
        text = _message(error)
        if browser == "safari" and ("permission" in text.lower() or "operation not permitted" in text.lower()):
            text = "macOS blocked reading Safari's cookies -- give the server Full Disk Access, or use another browser"
        raise YouTubeError(f"couldn't read {browser}'s cookies: {text}") from None


def expand(url: str, max_items: int, sign_in: SignIn | None = None,
           tmp_dir: Path | None = None) -> tuple[Playlist | None, list[Entry]]:
    """(the playlist or None, the videos). A plain video URL is one entry
    -- even one carrying &list=, which is a video someone was watching inside
    a playlist, not a request for the playlist. A /playlist?list= URL, or a
    channel tab like /@name/videos, expands to its videos (flat: titles and
    URLs only, nothing downloaded)."""
    import yt_dlp  # heavy; only the processes that need it pay for it

    try:
        with _cookie_file(sign_in, tmp_dir) as cookiefile:
            options = _options(extract_flat="in_playlist", skip_download=True, noplaylist=True,
                               playlistend=max_items, **({"cookiefile": cookiefile} if cookiefile else {}))
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=False)
    except Exception as error:  # noqa: BLE001 -- yt-dlp raises many types; all mean "cannot use this"
        raise _failure(error, sign_in) from None
    if not info:
        raise YouTubeError("nothing found at that URL")

    if info.get("_type") != "playlist":
        return None, [Entry(url=info.get("webpage_url") or url, title=info.get("title") or url)]

    entries: list[Entry] = []
    for index, entry in enumerate(info.get("entries") or [], 1):
        if not entry or entry.get("title") in PLACEHOLDER_TITLES:
            continue
        # A channel's top level lists its tabs (Videos, Shorts, ...), which
        # are playlists rather than videos; only videos become jobs.
        if entry.get("ie_key") not in (None, "Youtube"):
            continue
        video_id = entry.get("id")
        entry_url = entry.get("url") or (f"https://www.youtube.com/watch?v={video_id}" if video_id else None)
        if entry_url:
            entries.append(Entry(url=entry_url, title=entry.get("title") or entry_url, index=index, video_id=video_id))
        if len(entries) >= max_items:
            break
    if not entries:
        raise YouTubeError("no videos found in that playlist or channel (for a channel, use its /videos page)")
    page = info.get("webpage_url") or url
    list_id = (parse_qs(urlsplit(page).query).get("list") or [None])[0]
    return Playlist(title=info.get("title") or page, url=page, list_id=list_id), entries


def _format(height: int, smallest_fallback: bool) -> str:
    """A video-only format at most `height` tall (the best one: formats
    are ranked best first), preferring H.264 (the cheapest to decode) in
    mp4 over plain https (seekable without a playlist). Past that, the best
    there is -- or, for a scan copy, the smallest."""
    fallback = "wv*/w" if smallest_fallback else "bv*/b"
    # bv: video only (no audio to download); bv*: may carry audio too.
    return (f"bv[height<={height}][vcodec^=avc1][protocol^=http]/bv[height<={height}][ext=mp4][protocol^=http]/"
            f"bv[height<={height}][protocol^=http]/bv*[height<={height}]/b[height<={height}]/{fallback}")


def download(url: str, target_dir: Path, tmp_dir: Path, max_height: int,
             on_progress: Callable[[float], None] | None = None, sign_in: SignIn | None = None,
             name: str = "source", smallest_fallback: bool = False) -> tuple[Path, str]:
    """Download one video into target_dir as <name>.<ext>. Returns (path,
    title)."""
    import yt_dlp

    def hook(status: dict) -> None:
        if on_progress is None or status.get("status") != "downloading":
            return
        total = status.get("total_bytes") or status.get("total_bytes_estimate") or 0
        if total:
            on_progress(min(1.0, (status.get("downloaded_bytes") or 0) / total))

    try:
        with _cookie_file(sign_in, tmp_dir) as cookiefile:
            options = _options(
                format=_format(int(max_height), smallest_fallback),
                noplaylist=True,
                paths={"home": str(target_dir), "temp": str(tmp_dir)},
                outtmpl={"default": f"{name}.%(ext)s"},
                progress_hooks=[hook],
                retries=3,
                fragment_retries=3,
                overwrites=True,
                **({"cookiefile": cookiefile} if cookiefile else {}),
            )
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=True)
    except Exception as error:  # noqa: BLE001
        raise _failure(error, sign_in) from None

    downloads = (info or {}).get("requested_downloads") or []
    path = Path(downloads[0]["filepath"]) if downloads and downloads[0].get("filepath") else None
    if path is None or not path.is_file():
        raise YouTubeError("the download finished but produced no file")
    return path, (info or {}).get("title") or url


@dataclass
class Stream:
    """Where ffmpeg can read a video straight from YouTube: a direct media
    URL and the HTTP headers it must be fetched with. The URL is signed and
    expires within hours, so it is resolved just before use."""
    url: str
    headers: dict[str, str]
    width: int | None
    height: int | None
    # YouTube answers 403 for a freshly signed URL until this Unix time.
    available_at: float = 0.0
    fps: float | None = None

    def wait_until_available(self) -> None:
        delay = self.available_at - time.time()
        if delay > 0:
            time.sleep(min(delay + 0.5, STREAM_MAX_WAIT_SECONDS))

    def ffmpeg_input(self) -> list[str]:
        """ffmpeg options that go before -i, then the input itself."""
        header_text = "".join(f"{key}: {value}\r\n" for key, value in self.headers.items())
        options = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "4"]
        if header_text:
            options += ["-headers", header_text]
        return options + ["-i", self.url]


def resolve_stream(url: str, max_height: int, sign_in: SignIn | None = None,
                   tmp_dir: Path | None = None) -> Stream:
    """The full-resolution stream to capture slides from, without
    downloading it: yt-dlp picks the format and signs its URL, and ffmpeg
    then seeks straight to each capture time with HTTP range requests."""
    import yt_dlp

    try:
        with _cookie_file(sign_in, tmp_dir) as cookiefile:
            options = _options(format=_format(int(max_height), False), noplaylist=True,
                               **({"cookiefile": cookiefile} if cookiefile else {}))
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=False) or {}
                chosen = (info.get("requested_formats") or [info])[0]
                media_url = chosen.get("url")
                if not media_url or not str(chosen.get("protocol", "https")).startswith("http"):
                    raise YouTubeError("no directly readable stream")
                headers = {key: value for key, value in (chosen.get("http_headers") or {}).items() if value}
                cookie = ydl.cookiejar.get_cookie_header(media_url)
                if cookie:
                    headers["Cookie"] = cookie
    except YouTubeError:
        raise
    except Exception as error:  # noqa: BLE001
        raise _failure(error, sign_in) from None
    stream = Stream(url=media_url, headers=headers, width=chosen.get("width"), height=chosen.get("height"),
                    available_at=float(chosen.get("available_at") or 0), fps=chosen.get("fps") or None)
    stream.wait_until_available()
    return stream
