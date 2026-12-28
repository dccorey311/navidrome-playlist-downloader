"""Finds a song on YouTube and scores the results like library songs.

A search is one quick request; looking a single video up takes several seconds. Most songs
are therefore settled by what the search itself says, and videos are only looked up for the rest.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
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
    classify,
    duration_similarity,
    rank_candidates,
)
from navidrome.normalize import clean_channel_name, version_flags
from navidrome.providers.base import ProviderError, SourceTrack
from navidrome.providers.youtube import Extractor, YouTubeRefused, entry_to_track
from navidrome.subsonic import Song

LOOKUPS = 3
RESULTS = 10

SEARCH_OPTIONS = {"extract_flat": True, "playlistend": RESULTS}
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


def _from_the_artist(track: SourceTrack, entry: dict[str, Any], song: Song) -> bool:
    """Whether a search result is on the artist's own channel and exactly as long as the song.

    Anybody can name a cover or a sped-up copy like the original.
    """
    channel = clean_channel_name(str(entry.get("channel") or entry.get("uploader") or ""))
    owner = Song(id="", title="", artist=channel, artists=(), album="", duration_s=None)
    same = duration_similarity(track.duration_ms, song.duration_s)
    return (artist_similarity(track.artists, owner) or 0) >= MIN_ARTIST and (
        same is None or same == 1
    )


async def find_videos(track: SourceTrack, extract: Extractor, threshold: float) -> VideoMatch:
    """Look *track* up on YouTube, then on YouTube Music if that has no clear match.

    A search or video that fails counts as not found; only :class:`YouTubeRefused` is raised.
    """
    query = build_queries(track)[0]
    entries: dict[str, dict[str, Any]] = {}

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

    def rank(found: list[dict[str, Any]]) -> list[ScoredCandidate]:
        return rank_candidates(track, [song for entry in found if (song := _as_song(entry))])

    results = {str(e["id"]): e for e in await search(f"ytsearch{RESULTS}:{query}")}
    for best in rank(list(results.values())):
        if best.score < threshold:
            break
        entry = results[best.song.id]
        if _from_the_artist(track, entry, best.song):
            return VideoMatch(MatchStatus.MATCHED, (_video(best, entry),))

    # Results of YouTube Music have nothing but a title, so these have to be looked up.
    music = await search(f"https://music.youtube.com/search?q={quote_plus(query)}#songs")
    likely = [c.song.id for c in rank(list(results.values())) if c.score >= UNCERTAIN_FLOOR]
    for ids in ([str(e["id"]) for e in music], likely):
        for video_id in [i for i in dict.fromkeys(ids) if i not in entries][:LOOKUPS]:
            entries[video_id] = await get(watch_url(video_id), VIDEO_OPTIONS)
            ranked = rank([entries[video_id]])
            if ranked and ranked[0].score >= threshold:
                break
        ranked = rank(list(entries.values()))
        if ranked and ranked[0].score >= UNCERTAIN_FLOOR:
            break
    else:
        ranked = []

    choices = tuple(
        _video(c, entries[c.song.id]) for c in ranked[:TOP_N] if c.score >= UNCERTAIN_FLOOR
    )
    return VideoMatch(classify(choices[0].score if choices else None, threshold), choices)


def _video(found: ScoredCandidate, entry: dict[str, Any]) -> Video:
    return Video(
        id=found.song.id,
        title=str(entry.get("title") or found.song.title),
        channel=str(entry.get("channel") or found.song.artist),
        duration_s=found.song.duration_s,
        score=found.score,
    )
