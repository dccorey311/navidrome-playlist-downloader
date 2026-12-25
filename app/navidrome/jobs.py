"""Import jobs: fetch a playlist, match every track with bounded concurrency, report progress.

A finished import can be matched again, and its songs looked up on YouTube.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import httpx

from navidrome.matcher import MatchResult, MatchStatus, match_track
from navidrome.providers.base import Provider, ProviderError, SourcePlaylist, SourceTrack
from navidrome.providers.youtube import Extractor, YouTubeRefused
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
from navidrome.video_search import VideoMatch, find_videos

log = logging.getLogger(__name__)

# Songs looked up on YouTube at the same time. Each one is several requests.
VIDEO_SEARCH_CONCURRENCY = 3


class JobState(StrEnum):
    FETCHING = "fetching"
    MATCHING = "matching"
    SEARCHING = "searching"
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


@dataclass(slots=True, kw_only=True)
class Job:
    """Work in the background, with progress that a page can wait for."""

    id: str = field(default_factory=lambda: secrets.token_urlsafe(12))
    state: JobState
    total: int = 0
    done: int = 0
    error: str | None = None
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

    def progress(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "state": self.state.value,
            "total": self.total,
            "done": self.done,
            "error": self.error,
            "version": self.version,
        }


@dataclass(slots=True, kw_only=True)
class SearchJob(Job):
    """Looking up some of an import's songs on YouTube. The results go to the import."""

    state: JobState = JobState.SEARCHING

    def cancel(self) -> None:
        if not self.finished:
            Job.cancel(self)
            self.state = JobState.DONE
            self.touch()


@dataclass(slots=True, kw_only=True)
class ImportJob(Job):
    state: JobState = JobState.FETCHING
    playlist_name: str = ""
    source: str = ""
    warnings: list[str] = field(default_factory=list)
    rows: list[Row] = field(default_factory=list)
    search: SearchJob | None = None
    # What YouTube had for a row, by its index.
    videos: dict[int, VideoMatch] = field(default_factory=dict)

    def cancel(self) -> None:
        Job.cancel(self)
        if self.search:
            self.search.cancel()

    def candidate_ids(self) -> set[str]:
        return {c.song.id for row in self.rows for c in row.result.candidates}

    def video_ids(self, index: int) -> set[str]:
        """The videos that may be downloaded for a row: its own, or those a search found."""
        if index >= len(self.rows):
            return set()
        if self.source == Source.YOUTUBE:
            own = self.rows[index].source.source_id
            return {own} if own else set()
        found = self.videos.get(index)
        return {video.id for video in found.choices} if found else set()

    def progress(self) -> dict[str, Any]:
        return {
            **Job.progress(self),
            "playlist_name": self.playlist_name,
            "source": self.source,
            "warnings": self.warnings,
        }

    def to_public(self) -> dict[str, Any]:
        data = self.progress()
        if self.state is JobState.DONE:
            data["rows"] = [r.to_public() for r in self.rows]
        return data

    def search_to_public(self) -> dict[str, Any]:
        assert self.search is not None
        found = [{"index": i, **match.to_public()} for i, match in sorted(self.videos.items())]
        return {**self.search.progress(), "results": found}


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
    extract: Extractor

    def start(self, url: str, creds: Credentials) -> ImportJob:
        job = ImportJob()
        job.task = asyncio.create_task(self._run(job, url, creds))
        return job

    def check_again(self, job: ImportJob, creds: Credentials) -> None:
        """Match the songs that had no certain match once more; matched rows stay as they are."""
        job.state, job.error = JobState.MATCHING, None
        job.task = asyncio.create_task(self._check_again(job, creds))

    def search_videos(self, job: ImportJob, indexes: list[int]) -> SearchJob:
        rows = [job.rows[i] for i in indexes]
        job.search = SearchJob(total=len(rows))
        job.search.task = asyncio.create_task(self._search_videos(job, job.search, rows))
        return job.search

    async def resolve(self, url: str) -> PlaylistRef:
        if is_short_spotify(url):
            return await resolve_spotify_short_link(self.http, url)
        return parse_playlist_url(url)

    async def _run(self, job: ImportJob, url: str, creds: Credentials) -> None:
        try:
            with self._reported(job, failed=JobState.ERROR):
                ref = await self.resolve(url)
                job.source = ref.source.value
                job.touch()
                playlist = await self.providers(ref.source).fetch(ref, self.max_tracks)
                log.info("Read a %s playlist: %d songs", ref.source.value, len(playlist.tracks))
                self._apply_limit(job, playlist)
                job.rows = await self._match_all(job, dict(enumerate(playlist.tracks)), creds)
                job.state = JobState.DONE
        finally:
            job.touch()

    async def _check_again(self, job: ImportJob, creds: Credentials) -> None:
        open_rows = {
            row.index: row.source
            for row in job.rows
            if row.result.status is not MatchStatus.MATCHED
        }
        job.total, job.done = len(open_rows), 0
        job.touch()
        try:
            # The review stays usable when this fails, so the import remains "done".
            with self._reported(job, failed=JobState.DONE):
                for row in await self._match_all(job, open_rows, creds):
                    job.rows[row.index] = row
                job.state = JobState.DONE
        finally:
            job.touch()

    async def _search_videos(self, job: ImportJob, search: SearchJob, rows: list[Row]) -> None:
        semaphore = asyncio.Semaphore(VIDEO_SEARCH_CONCURRENCY)

        async def one(row: Row) -> None:
            async with semaphore:
                job.videos[row.index] = await find_videos(row.source, self.extract, self.threshold)
            search.done += 1
            search.touch()

        try:
            # Leaving the group cancels the songs that are still waiting.
            async with asyncio.TaskGroup() as group:
                for row in rows:
                    group.create_task(one(row))
        except* YouTubeRefused as refused:
            search.error = str(refused.exceptions[0])
            log.warning("Stopped a search after %d of %d songs", search.done, search.total)
        except* Exception:
            log.exception("video search failed")
            search.error = "Something went wrong during the search."
        finally:
            search.state = JobState.DONE
            search.touch()

    @staticmethod
    @contextlib.contextmanager
    def _reported(job: ImportJob, *, failed: JobState) -> Iterator[None]:
        """Turn whatever goes wrong into the job's error message and the *failed* state."""
        try:
            yield
        except (UrlError, ProviderError) as exc:
            job.state, job.error = failed, str(exc)
        except httpx.HTTPError:
            job.state, job.error = failed, "The playlist site couldn't be reached."
        except NavidromeUnavailable:
            job.state, job.error = failed, "Navidrome is unreachable right now."
        except SubsonicError as exc:
            job.state, job.error = failed, f"Navidrome refused the search: {exc.message}"
        except asyncio.CancelledError:
            job.state, job.error = failed, "Import cancelled."
            raise
        except Exception:
            log.exception("import failed")
            job.state, job.error = failed, "Something went wrong during the import."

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
        self, job: ImportJob, tracks: dict[int, SourceTrack], creds: Credentials
    ) -> list[Row]:
        semaphore = asyncio.Semaphore(self.concurrency)

        found: dict[tuple[str, int], list[Song]] = {}

        async def search(query: str, count: int) -> list[Song]:
            # Songs by one artist share a search.
            if (query, count) not in found:
                found[query, count] = await self.subsonic.search_songs(creds, query, count)
            return found[query, count]

        async def one(index: int, track: SourceTrack) -> Row:
            async with semaphore:
                result = await match_track(track, search, self.threshold)
            job.done += 1
            job.touch()
            return Row(index, track, result)

        return await asyncio.gather(*(one(i, t) for i, t in tracks.items()))
