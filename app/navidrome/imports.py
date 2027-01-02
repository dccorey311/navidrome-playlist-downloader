"""The imports of each user, kept over a login that ends and a restart of the server.

A review of a long playlist is half an hour of searching and ticking. It belongs to the user
rather than to a login, and is written to a file, so nothing of it is lost.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from collections import OrderedDict
from typing import Any

from state_store import AtomicJsonStore

from navidrome.jobs import ImportJob, JobState, Row, SearchJob
from navidrome.matcher import MatchResult, MatchStatus, ScoredCandidate
from navidrome.providers.base import SourceTrack
from navidrome.subsonic import Song
from navidrome.video_search import Video, VideoMatch

log = logging.getLogger(__name__)

MAX_PER_USER = 5
MAX_AGE_S = 30 * 24 * 3600
INTERRUPTED = "The app was restarted during the search. Search again for the other songs."


class _ImportsFile(AtomicJsonStore):
    """Is given each import as JSON, so that only a changed one has to be written out anew."""

    @staticmethod
    def _serialize(payload: dict[str, Any]) -> str:
        empty = AtomicJsonStore._serialize({**payload, "imports": []})
        return f"{empty.removesuffix(']}\n')}{','.join(payload['imports'])}]}}\n"


class ImportStore:
    def __init__(self, path: str | None = None) -> None:
        self._users: dict[str, OrderedDict[str, ImportJob]] = {}
        self._store = _ImportsFile(f"{path}.json", kind="imports") if path else None
        self._saved: object = None
        # The JSON of each import by its id, and the version of it that this is.
        self._json: dict[str, tuple[object, str]] = {}
        self._saving = asyncio.Lock()
        if self._store:
            self._load((self._store.load() or {}).get("imports"))
            self._saved = self._signature()

    def add(self, username: str, job: ImportJob) -> None:
        jobs = self._users.setdefault(username.casefold(), OrderedDict())
        jobs[job.id] = job
        while len(jobs) > MAX_PER_USER:
            # Failed ones first: a few mistyped links must not push out a review.
            failed = (key for key, old in jobs.items() if old.state is JobState.ERROR)
            jobs.pop(next(failed, next(iter(jobs)))).cancel()

    def of(self, username: str) -> list[ImportJob]:
        """Oldest first."""
        return list(self._users.get(username.casefold(), {}).values())

    def get(self, username: str, job_id: str) -> ImportJob | None:
        return self._users.get(username.casefold(), {}).get(job_id)

    def latest(self, username: str) -> ImportJob | None:
        """The one to go on with: a failed one leaves nothing to do."""
        usable = [job for job in self.of(username) if job.state is not JobState.ERROR]
        return usable[-1] if usable else None

    def busy(self, username: str) -> bool:
        """Whether something is being matched or searched for this user."""
        return any(job.is_running() for job in self.of(username))

    def last_change(self, username: str) -> float:
        """When (``time.monotonic``) the user's imports last got on."""
        return max((job.last_change() for job in self.of(username)), default=0.0)

    def cancel(self, username: str) -> None:
        for job in self.of(username):
            job.cancel()

    # --- the file -----------------------------------------------------------------------

    def _finished(self) -> list[tuple[str, ImportJob]]:
        return [(u, j) for u, jobs in self._users.items() for j in jobs.values() if j.rows]

    def _signature(self) -> object:
        return [_version(job) for _, job in self._finished()]

    async def save(self) -> None:
        """Write what has changed. Raises OSError, after which the next call tries again."""
        if self._store is not None:
            # A stop of the server cancels the caller, not the write: the last save has to
            # wait for it, or the older one could land on top.
            await asyncio.shield(asyncio.create_task(self._write(self._store)))

    async def _write(self, store: AtomicJsonStore) -> None:
        async with self._saving:
            if self._signature() == self._saved:
                return
            written: dict[str, tuple[object, str]] = {}
            for user, job in self._finished():
                known = self._json.get(job.id)
                if known is None or known[0] != _version(job):
                    state = {"user": user, **_to_state(job)}
                    known = _version(job), json.dumps(state, separators=(",", ":"))
                    await asyncio.sleep(0)  # a long one takes a moment, and others are waiting
                written[job.id] = known
            self._json = written
            await asyncio.to_thread(store.save, {"imports": [text for _, text in written.values()]})
            self._saved = [version for version, _ in written.values()]

    def _load(self, saved: Any) -> None:
        for item in saved if isinstance(saved, list) else []:
            try:
                if time.time() - item["created"] < MAX_AGE_S:
                    self.add(item["user"], _from_state(item))
            except (KeyError, TypeError, ValueError, AttributeError):
                log.warning("Skipped a saved import that can't be read")


def _version(job: ImportJob) -> object:
    # With the search's id: each search counts its versions from 0.
    return job.id, job.version, job.search and (job.search.id, job.search.version)


def _to_state(job: ImportJob) -> dict[str, Any]:
    search = job.search
    return {
        "id": job.id,
        "created": job.created,
        "playlist_name": job.playlist_name,
        "source": job.source,
        "warnings": job.warnings,
        "rows": [
            {
                "source": dataclasses.asdict(row.source),
                "status": row.result.status.value,
                "candidates": [dataclasses.asdict(c) for c in row.result.candidates],
            }
            for row in job.rows
        ],
        "videos": {str(i): dataclasses.asdict(match) for i, match in job.videos.items()},
        "downloads": {str(i): video_id for i, video_id in job.downloads.items()},
        "search": search
        and {
            "total": search.total,
            "done": search.done,
            "error": search.error,
            "stopped": search.stopped,
            "finished": search.finished,
        },
    }


def _from_state(saved: dict[str, Any]) -> ImportJob:
    job = ImportJob(
        id=saved["id"],
        state=JobState.DONE,
        created=saved["created"],
        playlist_name=saved["playlist_name"],
        source=saved["source"],
        warnings=list(saved["warnings"]),
        rows=[
            Row(
                index,
                SourceTrack(**row["source"]),
                MatchResult(
                    MatchStatus(row["status"]),
                    tuple(
                        ScoredCandidate(
                            Song(**{**c["song"], "artists": tuple(c["song"]["artists"])}),
                            c["score"],
                        )
                        for c in row["candidates"]
                    ),
                ),
            )
            for index, row in enumerate(saved["rows"])
        ],
        videos={
            int(index): VideoMatch(
                MatchStatus(match["status"]),
                tuple(Video(**video) for video in match["choices"]),
                match["reason"],
            )
            for index, match in saved["videos"].items()
        },
        downloads={int(index): str(vid) for index, vid in saved["downloads"].items()},
    )
    job.total = job.done = len(job.rows)
    if search := saved["search"]:
        job.search = SearchJob(
            state=JobState.DONE,
            total=search["total"],
            done=search["done"],
            error=search["error"] if search["finished"] else INTERRUPTED,
            stopped=search["stopped"],
        )
    return job
