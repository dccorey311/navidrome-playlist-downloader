"""Import jobs: fetch a playlist, match every track with bounded concurrency, report progress."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import httpx

from navidrome.matcher import MatchResult, match_track
from navidrome.providers.base import Provider, ProviderError, SourcePlaylist, SourceTrack
from navidrome.subsonic import (
    Credentials,
    NavidromeUnavailable,
    Song,
    SubsonicClient,
    SubsonicError,
)
from navidrome.urls import (
    PlaylistRef,
    Source,
    UrlError,
    is_short_spotify,
    parse_playlist_url,
    resolve_spotify_short_link,
)

log = logging.getLogger(__name__)


class JobState(StrEnum):
    FETCHING = "fetching"
    MATCHING = "matching"
    DONE = "done"
    ERROR = "error"


@dataclass(slots=True)
class Row:
    index: int
    source: SourceTrack
    result: MatchResult

    def to_public(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "source": self.source.to_public(),
            "status": self.result.status.value,
            "candidates": [
                {**c.song.to_public(), "score": c.score} for c in self.result.candidates
            ],
        }


@dataclass(slots=True)
class ImportJob:
    id: str
    state: JobState = JobState.FETCHING
    playlist_name: str = ""
    source: str = ""
    total: int = 0
    done: int = 0
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    rows: list[Row] = field(default_factory=list)
    version: int = 0
    task: asyncio.Task[None] | None = None
    _changed: asyncio.Event = field(default_factory=asyncio.Event)

    def touch(self) -> None:
        self.version += 1
        self._changed.set()
        self._changed = asyncio.Event()

    async def wait_for_change(self, since: int, max_wait_s: float) -> None:
        """Return once ``version`` differs from ``since``, or after ``max_wait_s`` seconds."""
        if self.version != since:
            return
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._changed.wait(), max_wait_s)

    @property
    def finished(self) -> bool:
        return self.state in (JobState.DONE, JobState.ERROR)

    def cancel(self) -> None:
        if self.task and not self.task.done():
            self.task.cancel()

    def candidate_ids(self) -> set[str]:
        return {c.song.id for row in self.rows for c in row.result.candidates}

    def progress(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state.value,
            "playlist_name": self.playlist_name,
            "source": self.source,
            "total": self.total,
            "done": self.done,
            "warnings": self.warnings,
            "error": self.error,
            "version": self.version,
        }

    def to_public(self) -> dict[str, Any]:
        data = self.progress()
        if self.state is JobState.DONE:
            data["rows"] = [r.to_public() for r in self.rows]
        return data


ProviderFactory = Callable[[Source], Provider]


@dataclass(slots=True)
class ImportRunner:
    """Everything an import needs; one instance per app."""

    subsonic: SubsonicClient
    http: httpx.AsyncClient
    providers: ProviderFactory
    max_tracks: int
    threshold: float
    concurrency: int

    def start(self, url: str, creds: Credentials) -> ImportJob:
        job = ImportJob(id=secrets.token_urlsafe(12))
        job.task = asyncio.create_task(self._run(job, url, creds))
        return job

    async def resolve(self, url: str) -> PlaylistRef:
        if is_short_spotify(url):
            return await resolve_spotify_short_link(self.http, url)
        return parse_playlist_url(url)

    async def _run(self, job: ImportJob, url: str, creds: Credentials) -> None:
        try:
            ref = await self.resolve(url)
            job.source = ref.source.value
            job.touch()
            playlist = await self.providers(ref.source).fetch(ref, self.max_tracks)
            log.info(
                "playlist fetched",
                extra={
                    "source": ref.source.value,
                    "playlist_id": ref.playlist_id,
                    "tracks": len(playlist.tracks),
                },
            )
            self._apply_limit(job, playlist)
            await self._match_all(job, playlist.tracks, creds)
            job.state = JobState.DONE
        except (UrlError, ProviderError) as exc:
            job.state, job.error = JobState.ERROR, str(exc)
        except httpx.HTTPError:
            job.state, job.error = JobState.ERROR, "The playlist site couldn't be reached."
        except NavidromeUnavailable:
            job.state, job.error = JobState.ERROR, "Navidrome is unreachable right now."
        except SubsonicError as exc:
            job.state, job.error = JobState.ERROR, f"Navidrome refused the search: {exc.message}"
        except asyncio.CancelledError:
            job.state, job.error = JobState.ERROR, "Import cancelled."
            raise
        except Exception:
            log.exception("import failed")
            job.state, job.error = JobState.ERROR, "Something went wrong during the import."
        finally:
            job.touch()

    def _apply_limit(self, job: ImportJob, playlist: SourcePlaylist) -> None:
        job.playlist_name = playlist.name[:200]
        job.warnings = list(playlist.warnings)
        if len(playlist.tracks) > self.max_tracks:
            playlist.tracks = playlist.tracks[: self.max_tracks]
            job.warnings.append(
                f"The playlist has more than {self.max_tracks} tracks; "
                f"only the first {self.max_tracks} were imported."
            )
        if not playlist.tracks:
            raise ProviderError("The playlist has no readable tracks.")
        job.total = len(playlist.tracks)
        job.state = JobState.MATCHING
        job.touch()

    async def _match_all(
        self, job: ImportJob, tracks: list[SourceTrack], creds: Credentials
    ) -> None:
        semaphore = asyncio.Semaphore(self.concurrency)

        async def search(query: str) -> list[Song]:
            return await self.subsonic.search_songs(creds, query, count=20)

        async def one(index: int, track: SourceTrack) -> Row:
            async with semaphore:
                result = await match_track(track, search, self.threshold)
            job.done += 1
            job.touch()
            return Row(index, track, result)

        rows = await asyncio.gather(*(one(i, t) for i, t in enumerate(tracks)))
        job.rows = sorted(rows, key=lambda r: r.index)
