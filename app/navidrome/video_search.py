"""Finds a song on YouTube: search, look the first results up, score them like library songs."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote_plus

from navidrome.matcher import (
    TOP_N,
    UNCERTAIN_FLOOR,
    MatchStatus,
    ScoredCandidate,
    build_queries,
    classify,
    rank_candidates,
)
from navidrome.normalize import version_flags
from navidrome.providers.base import ProviderError, SourceTrack
from navidrome.providers.youtube import Extractor, YouTubeRefused, entry_to_track
from navidrome.subsonic import Song

LOOKUPS = 3

SEARCH_OPTIONS = {"extract_flat": True, "playlistend": LOOKUPS}
# Unlike when a playlist is read, a video that can't be played is of no use here.
VIDEO_OPTIONS = {
    "noplaylist": True,
    "ignore_no_formats_error": False,
    "format": "bestaudio/best",
}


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


def _as_song(entry: dict[str, Any]) -> Song | None:
    """A looked-up video in the shape the matcher compares."""
    track = entry_to_track(entry)
    if track is None or not track.source_id:
        return None
    # YouTube's song name can leave out the "(Live)" that only the video's title has.
    dropped = version_flags(str(entry.get("title") or "")) - version_flags(track.title)
    return Song(
        id=track.source_id,
        title=" ".join([track.title, *(f"({flag})" for flag in sorted(dropped))]),
        artist=", ".join(track.artists),
        artists=tuple(track.artists),
        album=track.album or "",
        duration_s=round(track.duration_ms / 1000) if track.duration_ms else None,
    )


async def find_videos(track: SourceTrack, extract: Extractor, threshold: float) -> VideoMatch:
    """Look *track* up on YouTube Music, then on YouTube if that has nothing like it.

    A search or video that fails counts as not found; only :class:`YouTubeRefused` is raised.
    """
    query = build_queries(track)[0]
    entries: dict[str, dict[str, Any]] = {}
    ranked: list[ScoredCandidate] = []

    async def get(url: str, options: dict[str, Any]) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(extract, url, options)
        except YouTubeRefused:
            raise
        except ProviderError:
            return {}

    for search_url in (
        f"https://music.youtube.com/search?q={quote_plus(query)}#songs",
        f"ytsearch5:{query}",
    ):
        found = (await get(search_url, SEARCH_OPTIONS)).get("entries") or []
        ids = [str(e["id"]) for e in found if isinstance(e, dict) and e.get("id")]
        for video_id in ids[:LOOKUPS]:
            if video_id not in entries:
                entries[video_id] = await get(watch_url(video_id), VIDEO_OPTIONS)
        songs = [song for entry in entries.values() if (song := _as_song(entry))]
        ranked = rank_candidates(track, songs)
        if ranked and ranked[0].score >= UNCERTAIN_FLOOR:
            break

    choices = tuple(
        Video(
            id=c.song.id,
            title=str(entries[c.song.id].get("title") or c.song.title),
            channel=str(entries[c.song.id].get("channel") or c.song.artist),
            duration_s=c.song.duration_s,
            score=c.score,
        )
        for c in ranked[:TOP_N]
        if c.score >= UNCERTAIN_FLOOR
    )
    return VideoMatch(classify(choices[0].score if choices else None, threshold), choices)
