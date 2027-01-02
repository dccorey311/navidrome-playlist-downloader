"""Import jobs: fetch a playlist and the library, match every track, report progress.

A finished import can be matched again, and its songs looked up on YouTube.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import secrets
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

import httpx

from navidrome.library import Library
from navidrome.matcher import MatchResult, MatchStatus, match_track
from navidrome.providers.base import Provider, ProviderError, SourcePlaylist, SourceTrack
from navidrome.providers.youtube import Extractor, YouTubeRefused
from navidrome.subsonic import (
    Credentials,
    NavidromeUnavailable,
    SubsonicClient,
    SubsonicError,
)
from navidrome.urls import (
    PlaylistRef,
    Source,
    UrlError,
    find_playlist_link,
    is_short_spotify,
    parse_playlist_url,
    resolve_spotify_short_link,
)
from navidrome.video_search import UNREAD, VIDEO_SEARCH_CONCURRENCY, VideoMatch, find_videos

log = logging.getLogger(__name__)

# How long what YouTube had for a song is taken for granted, and for how many songs.
FOUND_FOR_S = 12 * 3600
MAX_FOUND = 2000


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
    _changed_at: float = field(default_factory=time.monotonic)

    def touch(self) -> None:
        self.version += 1
        self._changed_at = time.monotonic()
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

    def is_running(self) -> bool:
        return self.task is not None and not self.task.done()

    def last_change(self) -> float:
        return self._changed_at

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
    stopped: bool = False  # by the user, before all songs were looked up

    def cancel(self) -> None:
        if not self.finished:
            Job.cancel(self)
            self.state, self.stopped = JobState.DONE, True
            self.touch()

    def progress(self) -> dict[str, Any]:
        return {**Job.progress(self), "stopped": self.stopped}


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
    # The video that was sent to the download queue for a row, by its index.
    downloads: dict[int, str] = field(default_factory=dict)
    created: float = field(default_factory=time.time)

    def last_change(self) -> float:
        return max(Job.last_change(self), self.search.last_change() if self.search else 0.0)

    def is_running(self) -> bool:
        return Job.is_running(self) or (self.search is not None and self.search.is_running())

    def cancel(self) -> None:
        if Job.is_running(self):
            Job.cancel(self)
            # Said here: a task that is cancelled before its first step never runs at all.
            self.state = JobState.DONE if self.rows else JobState.ERROR
            self.error = "Import cancelled."
            self.touch()
        if self.search:
            self.search.cancel()

    def candidate_ids(self) -> set[str]:
        return {c.song.id for row in self.rows for c in row.result.candidates}

    def video_ids(self, index: int) -> set[str]:
        """The videos that may be downloaded for a row: its own, or those a search found."""
        if index >= len(self.rows):
            return set()
        found = self.videos.get(index)
        ids = {video.id for video in found.choices if not video.problem} if found else set()
        own = self.rows[index].source.source_id
        if self.source == Source.YOUTUBE and own and not found:
            ids.add(own)
        return ids

    def wanted(self, index: int, video_id: str) -> dict[str, Any]:
        """The song of a row as the download checks it against the video."""
        found = self.videos.get(index)
        titles = [v.listed_title for v in found.choices if v.id == video_id] if found else []
        return {**self.rows[index].source.to_public(), "listed_title": "".join(titles[:1])}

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
            data["downloads"] = {str(i): video_id for i, video_id in self.downloads.items()}
            data["search"] = self.search_to_public() if self.search else None
        return data

    def search_to_public(self) -> dict[str, Any]:
        assert self.search is not None
        found = [{"index": i, **match.to_public()} for i, match in sorted(self.videos.items())]
        return {**self.search.progress(), "results": found}


def _own_video(job: ImportJob, row: Row) -> str | None:
    return row.source.source_id if job.source == Source.YOUTUBE else None


def _song_key(job: ImportJob, row: Row) -> str:
    """The same for songs that a search can't tell apart."""
    return repr(replace(row.source, source_id=_own_video(job, row)))


ProviderFactory = Callable[[Source], Provider]


@dataclass(slots=True)
class ImportRunner:
    """Everything an import needs; one instance per app."""

    subsonic: SubsonicClient
    http: httpx.AsyncClient
    providers: ProviderFactory
    max_tracks: int
    threshold: float
    extract: Extractor
    # Of all searches together: YouTube sees one server, whoever asks.
    _searching: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(VIDEO_SEARCH_CONCURRENCY)
    )
    # What earlier searches found and when, whoever asked: it costs YouTube nothing to ask again.
    _found: dict[str, tuple[float, VideoMatch]] = field(default_factory=dict)

    def start(self, url: str, creds: Credentials) -> ImportJob:
        job = ImportJob()
        job.task = asyncio.create_task(self._run(job, url, creds))
        return job

    def check_again(self, job: ImportJob, creds: Credentials) -> None:
        """Match the songs that had no certain match once more; matched rows stay as they are."""
        job.state, job.error = JobState.MATCHING, None
        job.task = asyncio.create_task(self._check_again(job, creds))

    def search_videos(self, job: ImportJob, indexes: list[int]) -> SearchJob:
        # A song that is in the playlist twice is searched once.
        same: dict[str, list[Row]] = {}
        for row in (job.rows[i] for i in indexes):
            same.setdefault(_song_key(job, row), []).append(row)
        job.search = SearchJob(total=len(indexes))
        job.search.task = asyncio.create_task(
            self._search_videos(job, job.search, list(same.values()))
        )
        return job.search

    def forget(self, job: ImportJob, index: int) -> None:
        """Search for a song anew next time: if its download worked, nobody will have to."""
        self._found.pop(_song_key(job, job.rows[index]), None)

    def _remember(self, key: str, match: VideoMatch) -> None:
        if match.status is MatchStatus.UNCHECKED:
            return
        self._found.pop(key, None)  # so that the oldest is always first
        self._found[key] = (time.monotonic(), match)
        if len(self._found) > MAX_FOUND:
            del self._found[next(iter(self._found))]

    def _remembered(self, key: str) -> VideoMatch | None:
        found_at, match = self._found.get(key, (0.0, None))
        return match if time.monotonic() - found_at < FOUND_FOR_S else None

    async def resolve(self, url: str) -> PlaylistRef:
        url = find_playlist_link(url)
        if is_short_spotify(url):
            return await resolve_spotify_short_link(self.http, url)
        return parse_playlist_url(url)

    async def _run(self, job: ImportJob, url: str, creds: Credentials) -> None:
        try:
            with self._reported(job, failed=JobState.ERROR):
                ref = await self.resolve(url)
                job.source = ref.source.value
                job.touch()
                # Both take a while, so the library is read while the playlist is.
                loading = asyncio.create_task(self._load_library(creds))
                try:
                    playlist = await self.providers(ref.source).fetch(ref, self.max_tracks)
                    log.info("Read a %s playlist: %d songs", ref.source.value, len(playlist.tracks))
                    self._apply_limit(job, playlist)
                    library = await loading
                finally:
                    loading.cancel()
                    await asyncio.gather(loading, return_exceptions=True)
                if not len(library):
                    job.warnings.append("Navidrome shows no songs in your library.")
                job.rows = await self._match_all(job, dict(enumerate(playlist.tracks)), library)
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
                library = await self._load_library(creds)
                for row in await self._match_all(job, open_rows, library):
                    job.rows[row.index] = row
                job.state = JobState.DONE
        finally:
            job.touch()

    async def _search_videos(
        self, job: ImportJob, search: SearchJob, songs: list[list[Row]]
    ) -> None:
        async def one(rows: list[Row]) -> None:
            row = rows[0]
            key = _song_key(job, row)
            if not (match := self._remembered(key)):
                async with self._searching:
                    if search.error:
                        return  # not searched: no result, so the page offers it again
                    try:
                        match = await find_videos(
                            row.source, self.extract, self.threshold, own=_own_video(job, row)
                        )
                    except YouTubeRefused as exc:
                        # Songs that are being looked up right now still end normally.
                        search.error = str(exc)
                        search.touch()
                        return
                    except Exception:
                        log.exception("Could not search for song %d", row.index)
                        match = VideoMatch(MatchStatus.UNCHECKED, (), UNREAD)
                self._remember(key, match)
            job.videos |= {row.index: match for row in rows}
            search.done += len(rows)
            search.touch()

        try:
            await asyncio.gather(*(one(rows) for rows in songs))
            if search.error:
                log.warning("Stopped a search after %d of %d songs", search.done, search.total)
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

    async def _load_library(self, creds: Credentials) -> Library:
        """Read anew each time: a song that has just been added must be found."""
        started = time.monotonic()
        songs = await self.subsonic.all_songs(creds)
        library = await asyncio.to_thread(Library, songs)
        log.info("Read a library of %d songs in %.1f s", len(library), time.monotonic() - started)
        return library

    async def _match_all(
        self, job: ImportJob, tracks: dict[int, SourceTrack], library: Library
    ) -> list[Row]:
        rows = []
        for index, track in tracks.items():
            # In a thread, so that the server goes on answering.
            result = await asyncio.to_thread(match_track, track, library, self.threshold)
            rows.append(Row(index, track, result))
            job.done += 1
            job.touch()
        return rows
