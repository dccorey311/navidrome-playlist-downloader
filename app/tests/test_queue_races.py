"""Several people using the download queue at the same moment, and a disk that is full."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import ytdl
from tests.test_download_queue import dq_env  # noqa: F401
from tests.test_queue_nothing_lost import SONGS, START, URLS, _queue
from ytdl import Download, DownloadQueue

EXTRACT = "_DownloadQueue__extract_info"


def _video(_self, url, *_args):
    return {"_type": "video", "id": url[-11:], "title": "Band - Song", "url": url, "webpage_url": url}


def _events(queue) -> list[tuple[str, str]]:
    """What the browsers were told, in order."""
    return [(name, getattr(args[0], "url", args[0])) for name, args, _ in queue.notifier.mock_calls]


async def _until(reached):
    for _ in range(500):
        if reached():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("timed out")


async def test_the_server_starts_although_the_disk_is_full(dq_env):  # noqa: F811
    first = _queue(dq_env)
    with patch.object(DownloadQueue, START, new=AsyncMock()):
        await first.add_songs(SONGS[:5])
        await first.done.put_all(first.queue.dict.values())
    with patch("ytdl.AtomicJsonStore.save", side_effect=OSError("full")):
        assert len(_queue(dq_env).done.dict) == 5


async def test_songs_saved_in_the_queue_start_although_the_disk_is_full(dq_env):  # noqa: F811
    first = _queue(dq_env)
    with patch.object(DownloadQueue, START, new=AsyncMock()) as started:
        await first.add_songs(SONGS[:5])
        await asyncio.sleep(0)
        started.reset_mock()
        with patch("ytdl.AtomicJsonStore.save", side_effect=OSError("full")):
            second = _queue(dq_env)
            await second._DownloadQueue__import_queue()
        await asyncio.sleep(0)
    assert started.call_count == 5


async def test_songs_can_be_canceled_when_the_disk_is_full(dq_env):  # noqa: F811
    queue = _queue(dq_env)
    with patch.object(DownloadQueue, START, new=AsyncMock()):
        await queue.add_songs(SONGS[:3])
        with patch("ytdl.AtomicJsonStore.save", side_effect=OSError("full")):
            await queue.cancel(URLS[:3])
    assert queue.queue.empty()
    assert queue.notifier.canceled.await_count == 3


async def test_a_song_canceled_as_it_finishes_is_shown_as_finished(dq_env):  # noqa: F811
    queue = _queue(dq_env)
    with patch.object(DownloadQueue, START, new=AsyncMock()):
        await queue.add_songs(SONGS[:1])
    download = queue.queue.get(URLS[0])
    download.info.status = "finished"
    download.proc = MagicMock(is_alive=lambda: False)
    await asyncio.gather(queue._post_download_cleanup(download), queue.cancel(URLS[:1]))
    await asyncio.sleep(0)
    assert queue.done.exists(URLS[0]) and queue.queue.empty()
    assert queue.notifier.completed.await_count == 1 and not queue.notifier.canceled.called
