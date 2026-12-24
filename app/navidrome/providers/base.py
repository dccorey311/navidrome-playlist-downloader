"""Provider interface: a provider turns a validated playlist URL into a list of tracks."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from navidrome.urls import PlaylistRef


class ProviderError(Exception):
    """A user-facing problem reading a playlist (private, not found, layout changed...)."""


@dataclass(frozen=True, slots=True)
class SourceTrack:
    title: str
    artists: list[str]
    album: str | None = None
    duration_ms: int | None = None
    source_id: str | None = None

    def to_public(self) -> dict[str, Any]:
        return {
            "title": self.title,
            "artists": self.artists,
            "album": self.album,
            "duration_ms": self.duration_ms,
            "source_id": self.source_id,
        }


@dataclass(slots=True)
class SourcePlaylist:
    name: str
    tracks: list[SourceTrack]
    warnings: list[str] = field(default_factory=list)


class Provider(Protocol):
    async def fetch(self, ref: PlaylistRef, max_tracks: int) -> SourcePlaylist:
        """Return up to ``max_tracks + 1`` tracks (the extra one signals truncation)."""
        ...
