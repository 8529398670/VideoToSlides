"""A user's YouTube sign-in, as cookies, so their downloads run signed in.

YouTube refuses or degrades many anonymous downloads ("sign in to confirm
you're not a bot", age-restricted videos, members-only videos). A user can
give the server the cookies of a signed-in youtube.com session -- uploaded or
pasted as a Netscape-format cookies.txt, a JSON export (Cookie-Editor,
EditThisCookie) or a Cookie request header copied from the browser's
developer tools, or (on a server running on the user's own computer) read
straight from a browser there -- and their jobs then download with them.

Like a Google refresh token, the cookies are a credential: kept in the
user's own record (encrypted at rest like every record), used only for that
user's jobs, never sent back to the browser, and deleted with the account.
Only cookies for YouTube and Google domains are kept; whatever else an
export dragged along is dropped before anything is stored.
"""
from __future__ import annotations

import http.cookiejar
import json
import os
import tempfile
import time
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone

from app.core.db import BUCKET_YOUTUBE_COOKIES, Record, Store
from app.models import from_iso, to_iso, utc_now

MAX_BYTES = 256 * 1024
# A cookie domain is kept when it is one of these or a subdomain of one.
KEEP_DOMAINS = ("youtube.com", "google.com")
# At least one of these marks a signed-in Google session.
SIGNED_IN_NAMES = {"SAPISID", "__Secure-1PSID", "__Secure-3PSID", "__Secure-1PAPISID", "__Secure-3PAPISID", "SID", "LOGIN_INFO"}
SOURCE_UPLOAD = "upload"
SOURCE_BROWSER_PREFIX = "browser:"
HEADER = "# Netscape HTTP Cookie File\n"


class CookiesError(Exception):
    """Cookies that cannot be used. The message is safe to show."""


@dataclass
class YouTubeCookies:
    user_id: int
    cookies_txt: str
    source: str
    count: int
    saved_at: datetime
    # The earliest expiry among the sign-in cookies, or None for session-only.
    expires_at: datetime | None = None
    # Set when a download with these cookies was refused as signed out.
    stale: bool = False

    def to_record(self) -> Record:
        return {
            "user_id": self.user_id,
            "cookies_txt": self.cookies_txt,
            "source": self.source,
            "count": self.count,
            "saved_at": to_iso(self.saved_at),
            "expires_at": to_iso(self.expires_at) if self.expires_at else None,
            "stale": self.stale,
        }

    @classmethod
    def from_record(cls, record: Record) -> "YouTubeCookies":
        return cls(
            user_id=record["user_id"],
            cookies_txt=record["cookies_txt"],
            source=record.get("source", SOURCE_UPLOAD),
            count=record.get("count", 0),
            saved_at=from_iso(record["saved_at"]),
            expires_at=from_iso(record["expires_at"]) if record.get("expires_at") else None,
            stale=bool(record.get("stale")),
        )

    def to_public(self) -> dict:
        """What the page may see: never the cookies themselves."""
        return {
            "source": self.source,
            "count": self.count,
            "saved_at": to_iso(self.saved_at),
            "expires_at": to_iso(self.expires_at) if self.expires_at else None,
            "stale": self.stale,
        }


def _kept(domain: str) -> bool:
    host = domain.lstrip(".").lower()
    return any(host == keep or host.endswith("." + keep) for keep in KEEP_DOMAINS)


def _line(cookie: http.cookiejar.Cookie) -> str:
    domain = cookie.domain
    include_subdomains = "TRUE" if domain.startswith(".") else "FALSE"
    expires = "" if cookie.expires is None else str(int(cookie.expires))
    return "\t".join([domain, include_subdomains, cookie.path or "/", "TRUE" if cookie.secure else "FALSE",
                      expires, cookie.name, cookie.value or ""])


def filter_jar(jar: http.cookiejar.CookieJar) -> tuple[str, int, datetime | None]:
    """(cookies.txt holding only the YouTube/Google cookies, how many, the
    earliest sign-in cookie expiry). Raises CookiesError when nothing usable
    is left."""
    now = time.time()
    kept = [c for c in jar if _kept(c.domain) and (c.expires is None or c.expires > now)]
    if not kept:
        raise CookiesError("no YouTube or Google cookies found -- export them while on youtube.com")
    signed_in = [c for c in kept if c.name in SIGNED_IN_NAMES]
    if not signed_in:
        raise CookiesError("these cookies aren't signed in to YouTube -- sign in on youtube.com, then export again")
    expiries = [c.expires for c in signed_in if c.expires]
    expires_at = datetime.fromtimestamp(min(expiries), tz=timezone.utc) if expiries else None
    text = HEADER + "".join(_line(c) + "\n" for c in kept)
    return text, len(kept), expires_at


def _cookie(domain: str, name: str, value: str, path: str = "/", secure: bool = True,
            expires: int | None = None) -> http.cookiejar.Cookie:
    return http.cookiejar.Cookie(
        version=0, name=name, value=value, port=None, port_specified=False, domain=domain,
        domain_specified=True, domain_initial_dot=domain.startswith("."), path=path or "/", path_specified=True,
        secure=secure, expires=expires, discard=expires is None, comment=None, comment_url=None, rest={})


def _from_json(text: str) -> http.cookiejar.CookieJar:
    """A JSON export: a list of {domain, name, value, path, secure,
    expirationDate} objects, or an object holding one under "cookies"."""
    try:
        data = json.loads(text)
    except ValueError:
        raise CookiesError("that looks like JSON but doesn't parse") from None
    if isinstance(data, dict):
        data = data.get("cookies")
    if not isinstance(data, list):
        raise CookiesError("that JSON isn't a list of cookies")
    jar = http.cookiejar.CookieJar()
    for item in data:
        if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("domain"), str):
            continue
        expires = item.get("expirationDate", item.get("expires"))
        usable = isinstance(expires, (int, float)) and not isinstance(expires, bool) and expires > 0
        jar.set_cookie(_cookie(item["domain"], item["name"], str(item.get("value", "")), str(item.get("path") or "/"),
                               bool(item.get("secure", True)), int(expires) if usable else None))
    return jar


def _from_header(text: str) -> http.cookiejar.CookieJar:
    """A Cookie request header ("a=1; b=2"), as the browser's developer tools
    copy it from a youtube.com request. It carries no domains or expiry, so
    every cookie is taken as a .youtube.com session cookie."""
    line = " ".join(text.split())
    if line.lower().startswith("cookie:"):
        line = line[len("cookie:"):]
    jar = http.cookiejar.CookieJar()
    for part in line.split(";"):
        name, equals, value = part.strip().partition("=")
        if equals and name and " " not in name:
            jar.set_cookie(_cookie(".youtube.com", name, value.strip()))
    return jar


def _looks_like_header(text: str) -> bool:
    """No line has a cookies.txt's seven fields, but there is a name=value."""
    return "\t" not in text and "=" in text and not any(
        len(line.split()) >= 7 for line in text.splitlines() if line.strip() and not line.startswith("#"))


def _tabbed(text: str) -> str:
    """Pasting can turn a cookies.txt's tabs into spaces; put them back on
    lines that have none, where the seven fields are still clear."""
    lines = []
    for line in text.splitlines():
        if line.strip() and not line.startswith("#") and "\t" not in line:
            fields = line.split(None, 6)
            if len(fields) == 7:
                line = "\t".join(fields)
        lines.append(line)
    return "\n".join(lines) + "\n"


def parse_text(raw: str) -> tuple[str, int, datetime | None]:
    """Check uploaded or pasted cookies and keep only what matters: a
    Netscape cookies.txt, a JSON export, or a Cookie header. See filter_jar."""
    if not isinstance(raw, str) or not raw.strip():
        raise CookiesError("the cookies are empty")
    if len(raw.encode("utf-8")) > MAX_BYTES:
        raise CookiesError("that's too big to be YouTube's cookies")
    text = raw.lstrip("\ufeff").strip()
    if text[0] in "[{":
        return filter_jar(_from_json(text))
    if _looks_like_header(text):
        return filter_jar(_from_header(text))
    text = _tabbed(text)
    # MozillaCookieJar insists on the magic first line; some exporters omit it.
    if not text.startswith("# Netscape HTTP Cookie File") and not text.startswith("# HTTP Cookie File"):
        text = HEADER + text
    jar = http.cookiejar.MozillaCookieJar()
    fd, path = tempfile.mkstemp(prefix="cookies-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        try:
            with warnings.catch_warnings():
                # The stdlib warns ("http.cookiejar bug!") before raising
                # LoadError on a malformed line; the error says enough.
                warnings.simplefilter("ignore")
                jar.load(path, ignore_discard=True, ignore_expires=True)
        except (http.cookiejar.LoadError, OSError, ValueError):
            raise CookiesError("that isn't cookies.txt text, a JSON export or a Cookie header") from None
    finally:
        os.unlink(path)
    return filter_jar(jar)


def save(store: Store, user_id: int, cookies_txt: str, count: int, expires_at: datetime | None,
         source: str) -> YouTubeCookies:
    cookies = YouTubeCookies(user_id=user_id, cookies_txt=cookies_txt, source=source, count=count,
                             saved_at=utc_now(), expires_at=expires_at)
    store.put(BUCKET_YOUTUBE_COOKIES, user_id, cookies.to_record())
    return cookies


def get(store: Store, user_id: int) -> YouTubeCookies | None:
    record = store.get(BUCKET_YOUTUBE_COOKIES, user_id)
    return None if record is None else YouTubeCookies.from_record(record)


def cookies_for(store: Store, user_id: int) -> str | None:
    found = get(store, user_id)
    return found.cookies_txt if found else None


def refresh(store: Store, user_id: int, used_txt: str, new_txt: str) -> None:
    """Keep the jar yt-dlp wrote back after a download (YouTube rotates
    some cookies), but only when the user still has the cookies that were
    used: never resurrect cookies they removed or replaced meanwhile."""
    record = store.get(BUCKET_YOUTUBE_COOKIES, user_id)
    if record is None or record.get("cookies_txt") != used_txt or new_txt == used_txt:
        return
    jar = http.cookiejar.MozillaCookieJar()
    fd, path = tempfile.mkstemp(prefix="cookies-", suffix=".txt")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(new_txt)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            jar.load(path, ignore_discard=True, ignore_expires=True)
        text, count, expires_at = filter_jar(jar)
    except (CookiesError, http.cookiejar.LoadError, OSError, ValueError):
        return
    finally:
        os.unlink(path)
    record.update(cookies_txt=text, count=count, expires_at=to_iso(expires_at) if expires_at else None)
    store.put(BUCKET_YOUTUBE_COOKIES, user_id, record)


def set_stale(store: Store, user_id: int, used_txt: str, stale: bool) -> None:
    record = store.get(BUCKET_YOUTUBE_COOKIES, user_id)
    if record is None or record.get("cookies_txt") != used_txt or bool(record.get("stale")) == stale:
        return
    record["stale"] = stale
    store.put(BUCKET_YOUTUBE_COOKIES, user_id, record)


def delete(store: Store, user_id: int) -> None:
    store.delete(BUCKET_YOUTUBE_COOKIES, user_id)
