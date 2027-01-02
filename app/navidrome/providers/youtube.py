"""YouTube / YouTube Music provider: reads playlist metadata with yt-dlp (no media is fetched)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Callable
from typing import Any

import yt_dlp
from feeds import closing_ydl
from yt_dlp.extractor.youtube import YoutubeIE, YoutubeMusicSearchURLIE

from navidrome.normalize import (
    clean_channel_name,
    clean_youtube_title,
    normalize_artist,
    split_artist_title,
    split_artists,
)
from navidrome.providers.base import ProviderError, SourcePlaylist, SourceTrack
from navidrome.urls import PlaylistRef

log = logging.getLogger(__name__)

UNAVAILABLE_TITLES = frozenset({"[private video]", "[deleted video]", "[unavailable video]"})
MAX_FULL_EXTRACTIONS = 30
FULL_EXTRACTION_CONCURRENCY = 4

REFUSED_MSG = (
    "YouTube is refusing requests from this server right now. "
    "Nothing is wrong with the songs: try again in an hour or so."
)
BAD_COOKIES_MSG = (
    "The uploaded YouTube cookies can't be read. Upload them again or delete them, "
    "in the Download tab."
)
# What yt-dlp reports when YouTube turns the server away, whatever the video.
_REFUSAL_SIGNS = (
    "http error 429",
    "too many requests",
    "not a bot",
    "rate-limited",
    "unusual traffic",
)

# A video or playlist that may be readable with the uploaded cookies...
_LOGIN_SIGNS = ("sign in", "log in", "login", "private", "members", "age", "does not exist")
# ...and one that nobody can play here.
_GONE_SIGNS = (
    "video unavailable",
    "not available",
    "removed",
    "terminated",
    "blocked it",
    "deleted",
)

# All there is to know about a video, without its player's JavaScript (several requests and seconds
# that only matter for a download). It still asks a player, so a video that can't be played fails.
# These are the players yt-dlp itself uses where it can't run JavaScript.
QUICK_LOOK = {
    "extractor_args": {
        "youtube": {
            "player_client": list(getattr(YoutubeIE, "_DEFAULT_JSLESS_CLIENTS", ())),
            "skip": ["hls", "dash"],
        }
    }
}

# What a video's page says about it, without asking any player.
PAGE_ONLY = {
    "extractor_args": {
        "youtube": {"player_client": ["web"], "player_skip": ["js"], "skip": ["hls", "dash"]}
    }
}

Extractor = Callable[[str, dict[str, Any]], dict[str, Any]]


class YouTubeRefused(ProviderError):
    """YouTube has stopped answering this server; asking for more makes it worse."""


def is_refusal(message: str) -> bool:
    message = message.lower()
    return any(sign in message for sign in _REFUSAL_SIGNS)


def is_delivered(entry: dict[str, Any]) -> bool:
    """A label's own track, whose picture is its cover on a wide background."""
    return str(entry.get("description") or "").startswith("Provided to YouTube by")


def has_cover(entry: dict[str, Any]) -> bool:
    sizes = [
        (thumb.get("width"), thumb.get("height"))
        for thumb in entry.get("thumbnails") or []
        if isinstance(thumb, dict) and thumb.get("width")
    ]
    return is_delivered(entry) or not sizes or any(width == height for width, height in sizes)


class _QuietLogger:
    def debug(self, msg: str) -> None:
        pass

    def info(self, msg: str) -> None:
        pass

    def warning(self, msg: str) -> None:
        pass

    def error(self, msg: str) -> None:
        log.debug("yt-dlp error: %s", msg[:200])


class MusicSearchIE(YoutubeMusicSearchURLIE):
    """YouTube Music's search, with all that it lists about a song.

    yt-dlp keeps the title only. The artists, album and length show which results are worth a
    look, and the explicit mark ("E") is the only thing that tells a song from its clean version.
    """

    @classmethod
    def ie_key(cls) -> str:
        return YoutubeMusicSearchURLIE.ie_key()  # takes its place

    def _music_reponsive_list_entry(self, renderer: dict[str, Any]) -> dict[str, Any] | None:
        entry = super()._music_reponsive_list_entry(renderer)
        if not entry or entry.get("ie_key") != "Youtube":
            return entry
        try:
            return {**entry, **_listed_facts(renderer)}
        except (KeyError, IndexError, TypeError, AttributeError):
            return entry  # laid out differently: each song is then looked up


_LENGTH = re.compile(r"(?:(\d+):)?(\d?\d):(\d\d)")


def _listed_facts(renderer: dict[str, Any]) -> dict[str, Any]:
    """Artists, album, length and explicit mark from the line below a song's title."""
    columns = [
        [run["text"] for run in c["musicResponsiveListItemFlexColumnRenderer"]["text"]["runs"]]
        for c in renderer["flexColumns"][:2]
    ]
    parts: list[list[str]] = [[]]
    for text in columns[1]:
        if text.strip() == "\u2022":
            parts.append([])
        else:
            parts[-1].append(text)
    facts: dict[str, Any] = {
        "title": "".join(columns[0]),
        "artists": [a.strip() for a in parts[0] if a.strip() not in ("", "&", ",")],
        "explicit": any(
            badge["musicInlineBadgeRenderer"]["icon"]["iconType"] == "MUSIC_EXPLICIT_BADGE"
            for badge in renderer.get("badges") or []
            if "musicInlineBadgeRenderer" in badge
        ),
    }
    if length := _LENGTH.fullmatch("".join(parts[-1]).strip()):
        hours, minutes, seconds = (int(n or 0) for n in length.groups())
        facts["duration"] = hours * 3600 + minutes * 60 + seconds
        parts.pop()
    if len(parts) > 1:
        facts["album"] = "".join(parts[1]).strip()
    return facts


def _base_options() -> dict[str, Any]:
    return {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "skip_download": True,  # metadata only, always
        "ignore_no_formats_error": True,
        "socket_timeout": 15,
        "cachedir": False,
        "logger": _QuietLogger(),
    }


def ytdlp_extract(
    url: str, extra: dict[str, Any], *, cookiefile: str | None = None
) -> dict[str, Any]:
    """Run yt-dlp metadata extraction (``download=False``). Blocking; call in a thread."""
    options = {**_base_options(), **extra}
    if cookiefile:
        options["cookiefile"] = cookiefile
    try:
        # Not ``with YoutubeDL``: that would write the cookies file back.
        with closing_ydl(yt_dlp.YoutubeDL(options)) as ydl:
            ydl.add_info_extractor(MusicSearchIE())
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.YoutubeDLError as exc:
        if is_refusal(str(exc)):
            raise YouTubeRefused(REFUSED_MSG) from exc
        words = str(exc).lower()
        if isinstance(exc, yt_dlp.cookies.CookieLoadError) or "cookies" in words.split(":")[0]:
            raise ProviderError(BAD_COOKIES_MSG) from exc
        raise ProviderError(
            "This YouTube playlist couldn't be read. It may be private, deleted or region-locked.",
            needs_login=any(re.search(rf"\b{sign}\b", words) for sign in _LOGIN_SIGNS),
            gone=any(sign in words for sign in _GONE_SIGNS),
        ) from exc
    return ydl.sanitize_info(info) if isinstance(info, dict) else {}


class SignedOutExtractor:
    """Reads YouTube without the uploaded cookies for as long as YouTube lets it.

    Signed in, a YouTube Music search can leave out the artist's own track and show covers and
    remixes instead, so songs are only ever searched for signed out. Cookies are used for what
    can't be read without them (an age limit), and for a while for everything but that search
    once YouTube has refused. Any other error may pass, so it gets a second try.

    A video gets a quick look first. Only where that doesn't settle it, it is read in full.
    """

    REFUSED_FOR_S = 600

    def __init__(
        self, cookiefile: Callable[[], str | None], extract: Callable[..., dict[str, Any]]
    ) -> None:
        self._cookiefile = cookiefile
        self._extract = extract
        self._signed_in_until = 0.0
        self._in_full_until = 0.0

    def __call__(self, url: str, extra: dict[str, Any]) -> dict[str, Any]:
        cookiefile = self._cookiefile()
        songs = url.startswith("https://music.youtube.com/search")
        if cookiefile is None or songs:
            return self._twice(url, extra)
        if time.monotonic() >= self._signed_in_until:
            try:
                return self._twice(url, extra)
            except YouTubeRefused:
                log.warning("YouTube refuses requests without cookies; using them for now")
                self._signed_in_until = time.monotonic() + self.REFUSED_FOR_S
            except ProviderError as exc:
                if not exc.needs_login:
                    raise
        return self._extract(url, extra, cookiefile=cookiefile)

    def _twice(self, url: str, extra: dict[str, Any]) -> dict[str, Any]:
        video = url.startswith("https://www.youtube.com/watch")
        quick = video and time.monotonic() >= self._in_full_until
        try:
            info = self._extract(url, {**extra, **QUICK_LOOK} if quick else extra)
            # Only the other players list the square cover that some released tracks have.
            if not quick or not info.get("album") or has_cover(info):
                return info
        except YouTubeRefused:
            if not quick:
                raise
            # It may be this player alone that is refused.
            self._in_full_until = time.monotonic() + self.REFUSED_FOR_S
        except ProviderError as exc:
            if not quick and (exc.needs_login or exc.gone):
                raise
        return self._extract(url, extra)


def needs_full_extraction(entry: dict[str, Any]) -> bool:
    """A flat entry lacks a reliable artist: no artist field, no Topic channel, no "A - B"."""
    title = str(entry.get("title") or "").strip()
    if not title or title.lower() in UNAVAILABLE_TITLES:
        return False
    if entry.get("artists") or entry.get("artist"):
        return False
    channel = str(entry.get("channel") or entry.get("uploader") or "")
    if channel.lower().endswith(" - topic"):
        return False
    return split_artist_title(clean_youtube_title(title)) is None


def orient_split(split: tuple[str, str], channel: str) -> tuple[str, str]:
    """Return ``(artist, title)``; swaps "Title - Artist" when only the right side names
    the uploading channel."""
    left, right = split
    who = normalize_artist(channel)
    if who and who in normalize_artist(right) and who not in normalize_artist(left):
        return right, left
    return left, right


def entry_to_track(entry: dict[str, Any]) -> SourceTrack | None:
    raw_title = str(entry.get("track") or entry.get("title") or "").strip()
    if not raw_title or raw_title.lower() in UNAVAILABLE_TITLES:
        return None
    title = clean_youtube_title(raw_title)

    artists: list[str] = []
    if isinstance(entry.get("artists"), list):
        artists = [str(a).strip() for a in entry["artists"] if str(a).strip()]
    elif entry.get("artist"):
        artists = [a.strip() for a in str(entry["artist"]).split(",") if a.strip()]

    channel = str(entry.get("channel") or entry.get("uploader") or "").strip()
    if not artists:
        split = None if channel.lower().endswith(" - topic") else split_artist_title(title)
        if split:
            artist_part, title = orient_split(split, clean_channel_name(channel))
            title = clean_youtube_title(title)
            parts = split_artists(artist_part)
            artists = parts[1:] or parts
        elif channel:
            artists = [clean_channel_name(channel)]

    duration = entry.get("duration")
    album = entry.get("album")
    return SourceTrack(
        title=title or raw_title,
        artists=artists,
        album=str(album) if album else None,
        duration_ms=int(duration * 1000)
        if isinstance(duration, int | float) and duration
        else None,
        source_id=str(entry["id"]) if entry.get("id") else None,
    )


class YouTubeProvider:
    def __init__(self, extract: Extractor = ytdlp_extract) -> None:
        self._extract = extract

    async def fetch(self, ref: PlaylistRef, max_tracks: int) -> SourcePlaylist:
        options = {"extract_flat": "in_playlist", "playlistend": max_tracks + 1}
        info = await asyncio.to_thread(self._extract, ref.canonical_url, options)
        entries = [e for e in info.get("entries") or [] if isinstance(e, dict)]
        if not entries:
            raise ProviderError("That YouTube playlist is empty, private or unavailable.")
        entries = entries[: max_tracks + 1]
        await self._enrich(entries)

        tracks = [t for t in (entry_to_track(e) for e in entries) if t is not None]
        playlist = SourcePlaylist(name=str(info.get("title") or "Imported playlist"), tracks=tracks)
        skipped = len(entries) - len(tracks)
        if skipped:
            playlist.warnings.append(f"{skipped} private or deleted videos were skipped.")
        return playlist

    async def _enrich(self, entries: list[dict[str, Any]]) -> None:
        """Full extraction, only for entries whose artist can't be worked out (bounded)."""
        targets = [e for e in entries if e.get("id") and needs_full_extraction(e)]
        targets = targets[:MAX_FULL_EXTRACTIONS]
        semaphore = asyncio.Semaphore(FULL_EXTRACTION_CONCURRENCY)

        async def one(entry: dict[str, Any]) -> None:
            url = f"https://www.youtube.com/watch?v={entry['id']}"
            async with semaphore:
                try:
                    full = await asyncio.to_thread(
                        self._extract, url, {"noplaylist": True, **PAGE_ONLY}
                    )
                except ProviderError:
                    return
            for key in ("track", "artists", "artist", "album", "duration"):
                if full.get(key):
                    entry[key] = full[key]

        await asyncio.gather(*(one(e) for e in targets))
