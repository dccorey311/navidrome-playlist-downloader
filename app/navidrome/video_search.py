"""Finds a song on YouTube and scores the results like library songs.

A search is one quick request; looking a single video up takes several seconds. Only a look
shows the album, though, and a video without one reaches the library as "[Unknown Album]" with a
widescreen picture for a cover. So YouTube Music's songs are looked up first, and the artist's
video is taken, by what the search itself says, only when none of them is the released track.
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from enum import IntEnum
from typing import Any
from urllib.parse import quote_plus

from navidrome.matcher import (
    MIN_ARTIST,
    TOP_N,
    UNCERTAIN_FLOOR,
    MatchStatus,
    ScoredCandidate,
    artist_similarity,
    build_queries,
    duration_similarity,
    same_title,
    score_candidate,
    title_similarity,
)
from navidrome.normalize import (
    clean_channel_name,
    clean_youtube_title,
    expose_extras,
    guests,
    normalize_text,
    recording_kinds,
    search_title_bare,
    strip_film_credit,
)
from navidrome.providers.base import ProviderError, SourceTrack
from navidrome.providers.youtube import Extractor, YouTubeRefused, entry_to_track
from navidrome.subsonic import Song

LOOKUPS = 3
MIN_LIKELY_ARTIST = 0.6
MIN_LIKELY_TITLE = 0.7
RESULTS = 10

SEARCH_OPTIONS = {"extract_flat": True, "playlistend": RESULTS}
# Unlike when a playlist is read, a video that can't be played is of no use here.
VIDEO_OPTIONS = {
    "noplaylist": True,
    "ignore_no_formats_error": False,
    "format": "bestaudio/best",
}


_LYRICS = re.compile(r"lyric|letra|paroles|karaoke|traduc")
_FILMED = re.compile(r"\b(?:video|videoclip|clip|mv)\b")
# Not "Live Through This", which is a studio album.
_LIVE_ALBUM = re.compile(
    r"\blive (?:at|in|from|on)\b|\blive(?: \d{4})?$|\bunplugged\b|\bin concert\b"
)


@dataclass(frozen=True, slots=True)
class Video:
    id: str
    title: str
    channel: str
    duration_s: int | None
    score: float

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "channel": self.channel,
            "duration_s": self.duration_s,
            "score": self.score,
            "url": watch_url(self.id),
        }


@dataclass(frozen=True, slots=True)
class VideoMatch:
    """``matched`` is found, ``uncertain`` needs a look, ``missing`` has no choices."""

    status: MatchStatus
    choices: tuple[Video, ...] = ()

    def to_public(self) -> dict[str, Any]:
        return {"status": self.status.value, "choices": [v.to_public() for v in self.choices]}


def watch_url(video_id: str) -> str:
    return f"https://www.youtube.com/watch?v={video_id}"


class Uploader(IntEnum):
    SOMEBODY = 0
    ARTIST_BY_NAME = 1  # a channel anybody could have named like that
    ARTIST = 2  # the artist's verified channel, or the label's own delivery to YouTube


@dataclass(frozen=True, slots=True)
class _Upload:
    """A video that may be the song. ``certain``: it is the very recording, from the artist."""

    entry: dict[str, Any]
    found: ScoredCandidate
    uploader: Uploader
    certain: bool
    released: bool  # the track of an album or single, not a video of the song
    lyrics: bool  # somebody else's lyric video
    order: tuple[Any, ...]  # best first


def _as_song(entry: dict[str, Any], track: SourceTrack) -> Song | None:
    """A video in the shape the matcher compares."""
    named = entry_to_track(entry)
    if named is None or not named.source_id:
        return None
    return Song(
        id=named.source_id,
        title=named.title,
        artist=", ".join(named.artists),
        artists=tuple(named.artists),
        # Spotify playlists don't name the album, so there is nothing to compare it with.
        album=(named.album or "") if track.album else "",
        duration_s=round(named.duration_ms / 1000) if named.duration_ms else None,
    )


def _uploader(track: SourceTrack, entry: dict[str, Any], artist: float) -> Uploader:
    channel = str(entry.get("channel") or entry.get("uploader") or "")
    delivered = str(entry.get("description") or "").startswith("Provided to YouTube by")
    if delivered and artist >= MIN_ARTIST:
        return Uploader.ARTIST
    name = clean_channel_name(channel)
    owner = Song(id="", title="", artist=name, artists=(), album="", duration_s=None)
    if (artist_similarity(track.artists, owner) or 0) < MIN_ARTIST:
        return Uploader.SOMEBODY
    return Uploader.ARTIST if entry.get("channel_is_verified") else Uploader.ARTIST_BY_NAME


def _same_name(track: SourceTrack, entry: dict[str, Any]) -> bool:
    """Whether the video's title is the song's and nothing else.

    What it says beyond that ("Olympics Closing Ceremony") is hardly ever a good sign, and no
    list of words could know it all.
    """
    # The "track" that YouTube knows can leave out what the title says.
    only_title = {k: entry.get(k) for k in ("id", "title", "channel", "uploader")}
    named = entry_to_track({**only_title, "title": expose_extras(str(entry.get("title") or ""))})
    if named is None:
        return False
    title = strip_film_credit(named.title)
    wanted = strip_film_credit(track.title)
    return any(same_title(name, title) for name in (wanted, search_title_bare(wanted)))


def _kinds(track: SourceTrack, *texts: Any) -> frozenset[str]:
    found = (recording_kinds(str(t or ""), track.title, track.artists) for t in texts)
    return frozenset().union(*found)


def _other_guests(track: SourceTrack, title: str) -> bool:
    """Whether somebody sings along who isn't on the song: that is another recording of it."""
    known = normalize_text(" ".join([track.title, *track.artists]))
    return any(normalize_text(name) not in known for name in guests(clean_youtube_title(title)))


def _allowed(wanted: frozenset[str]) -> frozenset[str]:
    """An acoustic song may well have been played live ("MTV Unplugged")."""
    return wanted | {"live"} if "acoustic" in wanted else wanted


def _judge(track: SourceTrack, entry: dict[str, Any], threshold: float) -> _Upload | None:
    """What to make of a video; None if it is another recording and must not be offered."""
    song = _as_song(entry, track)
    if song is None:
        return None
    wanted = _kinds(track, track.title)
    title = str(entry.get("title") or "")
    channel = entry.get("channel") or entry.get("uploader")
    kinds = _kinds(track, title, entry.get("track"), song.artist)
    kinds |= _kinds(track, channel) - {"live"}  # "Live Nation" says nothing about the video
    if _LIVE_ALBUM.search(normalize_text(str(entry.get("album") or ""))):
        kinds |= {"live"}
    if kinds - _allowed(wanted):
        return None

    length = duration_similarity(track.duration_ms, song.duration_s)
    artist = artist_similarity(track.artists, song)
    score = score_candidate(track, song)
    if length == 0 or (artist is not None and artist < MIN_LIKELY_ARTIST):
        return None
    if title_similarity(track.title, song.title) < MIN_LIKELY_TITLE or score < UNCERTAIN_FLOOR:
        return None

    uploader = _uploader(track, entry, artist or 0)
    exact = (
        (length is None or length == 1)
        and wanted <= kinds
        and _same_name(track, entry)
        and not _other_guests(track, title)
    )
    words = normalize_text(title)
    certain = (
        exact
        and uploader is not Uploader.SOMEBODY
        and artist is not None
        and artist >= MIN_ARTIST
        and score >= threshold
    )
    released = bool(str(entry.get("album") or "").strip())
    lyrics = uploader is Uploader.SOMEBODY and bool(_LYRICS.search(f"{words} {channel}".lower()))
    order = (
        not certain,
        not (certain and released),
        -uploader,
        lyrics,
        not exact,
        bool(_FILMED.search(words)),  # the plain song rather than its music video
        -score,
        -(length or 0),
    )
    return _Upload(entry, ScoredCandidate(song, score), uploader, certain, released, lyrics, order)


async def find_videos(track: SourceTrack, extract: Extractor, threshold: float) -> VideoMatch:
    """Look *track* up on YouTube Music, and on YouTube if the released track isn't there.

    Only the artist's own upload of the very recording is ``matched``. Other uploads of it are
    ``uncertain``, and other recordings (live, sped up, covers...) are left out.

    A search or video that fails counts as not found; only :class:`YouTubeRefused` is raised.
    """
    query = build_queries(track)[0]

    async def get(url: str, options: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(extract, url, options)
        except YouTubeRefused:
            raise
        except ProviderError:
            return {}

    async def search(url: str) -> list[dict[str, Any]]:
        found = (await get(url, SEARCH_OPTIONS)).get("entries") or []
        return [e for e in found if isinstance(e, dict) and e.get("id")]

    def judge(entries: list[dict[str, Any]]) -> list[_Upload]:
        judged = (_judge(track, entry, threshold) for entry in entries)
        return sorted((u for u in judged if u), key=lambda upload: upload.order)

    # Results of YouTube Music have nothing but a title, so these have to be looked up.
    music = await search(f"https://music.youtube.com/search?q={quote_plus(query)}#songs")
    allowed = _allowed(_kinds(track, track.title))
    titles = [
        (not same_title(track.title, title), str(entry["id"]))
        for entry in music
        if (title := str(entry.get("title") or ""))
        and title_similarity(track.title, title) >= MIN_LIKELY_TITLE
        and _kinds(track, title) <= allowed
    ]
    songs = [video_id for _, video_id in sorted(titles, key=lambda t: t[0])]

    looked_up: dict[str, dict[str, Any]] = {}
    uploads: list[_Upload] = []
    for video_id in list(dict.fromkeys(songs))[:LOOKUPS]:
        looked_up[video_id] = await get(watch_url(video_id), VIDEO_OPTIONS)
        uploads = judge(list(looked_up.values()))
        if uploads and uploads[0].certain and uploads[0].released:
            return VideoMatch(MatchStatus.MATCHED, (_video(uploads[0]),))

    # No released track. The artist's own upload will do, and needs no look.
    if uploads and uploads[0].certain:
        return VideoMatch(MatchStatus.MATCHED, (_video(uploads[0]),))
    results = judge(await search(f"ytsearch{RESULTS}:{query}"))
    if results and results[0].certain and results[0].uploader is Uploader.ARTIST:
        return VideoMatch(MatchStatus.MATCHED, (_video(results[0]),))

    found = [upload.found.song.id for upload in results]
    for video_id in [i for i in found if i not in looked_up][:LOOKUPS]:
        looked_up[video_id] = await get(watch_url(video_id), VIDEO_OPTIONS)
        uploads = judge(list(looked_up.values()))
        if uploads and uploads[0].certain:
            return VideoMatch(MatchStatus.MATCHED, (_video(uploads[0]),))

    # Other people's lyric videos are a last resort.
    choices = [u for u in uploads if not u.lyrics] or uploads
    status = MatchStatus.UNCERTAIN if choices else MatchStatus.MISSING
    return VideoMatch(status, tuple(_video(upload) for upload in choices[:TOP_N]))


def _video(upload: _Upload) -> Video:
    entry, found = upload.entry, upload.found
    return Video(
        id=found.song.id,
        title=str(entry.get("title") or found.song.title),
        channel=str(entry.get("channel") or found.song.artist),
        duration_s=found.song.duration_s,
        score=found.score,
    )
