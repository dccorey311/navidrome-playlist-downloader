"""Playlist URL validation and safe outbound fetching (allowlisted hosts only)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import parse_qs, urljoin, urlsplit

import httpx

MAX_URL_LENGTH = 2048
MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
FETCH_TIMEOUT = httpx.Timeout(10.0, connect=5.0)
BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)

SPOTIFY_HOSTS = frozenset({"open.spotify.com"})
SPOTIFY_SHORT_HOSTS = frozenset({"spotify.link"})
# spotify.link is a branch.io short link; it may hop through spotify.app.link.
SPOTIFY_REDIRECT_HOSTS = SPOTIFY_HOSTS | SPOTIFY_SHORT_HOSTS | {"spotify.app.link"}
YOUTUBE_HOSTS = frozenset({"music.youtube.com", "www.youtube.com", "youtube.com", "youtu.be"})
ALLOWED_INPUT_HOSTS = SPOTIFY_HOSTS | SPOTIFY_SHORT_HOSTS | YOUTUBE_HOSTS

_SPOTIFY_ID = re.compile(r"^[A-Za-z0-9]{22}$")
_SPOTIFY_PATH = re.compile(r"^/(?:intl-[A-Za-z-]+/)?(?:user/[^/]+/)?(?:embed/)?playlist/([^/]+)/?$")
# A link in a shared text. Two that were pasted without a space between them are two links.
_LINK = re.compile(
    r"(?:https?://|(?<![\w.@/-])(?:open\.spotify\.com|spotify\.link|(?:www\.|music\.)?youtube\.com"
    r"|youtu\.be)/)(?:(?!https?://)[^\s<>\"])+",
    re.IGNORECASE,
)
_SPOTIFY_URI = re.compile(r"\bspotify:(?:user:[^:\s]+:)?playlist:([A-Za-z0-9]{22})\b")
_YT_LIST_ID = re.compile(r"^[A-Za-z0-9_-]{2,64}$")
_SPOTIFY_URL_IN_BODY = re.compile(
    r"https://open\.spotify\.com/[A-Za-z0-9_/\-]*playlist/[A-Za-z0-9]{22}"
)


class UrlError(ValueError):
    """The URL is not an accepted playlist link. The message is user-facing."""


class Source(StrEnum):
    SPOTIFY = "spotify"
    YOUTUBE = "youtube"


@dataclass(frozen=True, slots=True)
class PlaylistRef:
    source: Source
    playlist_id: str

    @property
    def canonical_url(self) -> str:
        if self.source is Source.SPOTIFY:
            return f"https://open.spotify.com/playlist/{self.playlist_id}"
        return f"https://www.youtube.com/playlist?list={self.playlist_id}"


def _split(url: str) -> tuple[str, str, dict[str, list[str]]]:
    url = url.strip()
    if not url or len(url) > MAX_URL_LENGTH:
        raise UrlError("Please paste a playlist link.")
    if "://" not in url:
        url = "https://" + url
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UrlError("That doesn't look like a valid link.") from exc
    if parts.scheme not in {"http", "https"}:
        raise UrlError("Only http(s) links are supported.")
    if parts.username or parts.password or port not in {None, 80, 443}:
        raise UrlError("That doesn't look like a valid link.")
    host = (parts.hostname or "").lower().rstrip(".")
    return host, parts.path, parse_qs(parts.query)


def is_short_spotify(url: str) -> bool:
    host, _, _ = _split(url)
    return host in SPOTIFY_SHORT_HOSTS


def parse_playlist_url(url: str) -> PlaylistRef:
    """Validate a pasted URL and extract the playlist reference.

    spotify.link URLs must be resolved first with :func:`resolve_spotify_short_link`.
    """
    host, path, query = _split(url)
    if host not in ALLOWED_INPUT_HOSTS:
        raise UrlError("Only Spotify and YouTube (Music) playlist links are supported.")
    if host in SPOTIFY_SHORT_HOSTS:
        raise UrlError("Short links must be resolved first.")
    if host in SPOTIFY_HOSTS:
        match = _SPOTIFY_PATH.match(path)
        if not match or not _SPOTIFY_ID.match(match.group(1)):
            raise UrlError("That Spotify link isn't a playlist link.")
        return PlaylistRef(Source.SPOTIFY, match.group(1))

    list_id = (query.get("list") or [""])[0]
    if host == "music.youtube.com" and path.startswith("/browse/VL"):
        list_id = path.removeprefix("/browse/VL").strip("/")
    if not list_id:
        raise UrlError("That YouTube link isn't a playlist link (it has no list= parameter).")
    if not _YT_LIST_ID.match(list_id):
        raise UrlError("That YouTube playlist ID doesn't look valid.")
    return PlaylistRef(Source.YOUTUBE, list_id)


def find_playlist_link(text: str) -> str:
    """The one playlist link in a pasted text, which may be a whole shared message."""
    text = _SPOTIFY_URI.sub(r" https://open.spotify.com/playlist/\1 ", text)
    links = [link.rstrip(".,;:!?'\u2019\u201d)]}*") for link in _LINK.findall(text)]
    if not links:
        return text
    playlists: dict[object, str] = {}
    for link in links:
        try:
            playlists.setdefault(link if is_short_spotify(link) else parse_playlist_url(link), link)
        except UrlError:
            continue
    if len(playlists) > 1:
        raise UrlError(
            f"There are {len(playlists)} playlist links in there. Please import one at a time."
        )
    return next(iter(playlists.values()), links[0])


async def fetch_limited(
    http: httpx.AsyncClient,
    url: str,
    allowed_hosts: frozenset[str],
    *,
    user_agent: str = BROWSER_UA,
    max_bytes: int = MAX_RESPONSE_BYTES,
) -> tuple[str, httpx.Response, str]:
    """GET ``url`` following redirects manually; every hop must stay on ``allowed_hosts``.

    Returns ``(final_url, response, body_text)``. The body is capped at ``max_bytes``.
    """
    current = url
    for _ in range(MAX_REDIRECTS + 1):
        host, _, _ = _split(current)
        if host not in allowed_hosts:
            raise UrlError("The link redirected somewhere unexpected.")
        request = http.build_request(
            "GET", current, headers={"User-Agent": user_agent, "Accept-Language": "en"}
        )
        resp = await http.send(request, stream=True, follow_redirects=False)
        try:
            if resp.is_redirect:
                location = resp.headers.get("location", "")
                if not location:
                    raise UrlError("The link redirected somewhere unexpected.")
                current = urljoin(current, location)
                continue
            chunks: list[bytes] = []
            size = 0
            async for chunk in resp.aiter_bytes():
                size += len(chunk)
                if size > max_bytes:
                    raise UrlError("The page was unexpectedly large.")
                chunks.append(chunk)
            body = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
            return current, resp, body
        finally:
            await resp.aclose()
    raise UrlError("The link redirected too many times.")


async def resolve_spotify_short_link(http: httpx.AsyncClient, url: str) -> PlaylistRef:
    """Follow a spotify.link short URL to its open.spotify.com playlist."""
    final_url, _, body = await fetch_limited(
        http, url, SPOTIFY_REDIRECT_HOSTS, user_agent="curl/8.5", max_bytes=1024 * 1024
    )
    host, _, _ = _split(final_url)
    if host in SPOTIFY_HOSTS:
        return parse_playlist_url(final_url)
    # Some short-link pages answer with HTML that embeds the target instead of a redirect.
    found = _SPOTIFY_URL_IN_BODY.search(body)
    if found:
        return parse_playlist_url(found.group(0))
    raise UrlError("Couldn't resolve that spotify.link short link to a playlist.")
