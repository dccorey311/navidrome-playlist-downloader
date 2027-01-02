"""Several people using the download queue at the same moment, and a disk that is full."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import persistent_queue
from tests.test_download_queue import dq_env  # noqa: F401
from tests.test_queue_nothing_lost import SONGS, START, URLS, _queue
from download_process import Download
from ytdl import DownloadQueue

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


@pytest.mark.parametrize("ways", [("url", "url"), ("songs", "songs"), ("songs", "url"), ("url", "songs")])
async def test_one_song_asked_for_by_two_people_at_once_runs_once(dq_env, ways):  # noqa: F811
    queue = _queue(dq_env)
    add = {"url": lambda: queue.add_music(URLS[0]), "songs": lambda: queue.add_songs(SONGS[:1])}
    with patch.object(DownloadQueue, START, new=AsyncMock()) as started, \
            patch.object(DownloadQueue, EXTRACT, _video), patch("ytdl.validate_url", return_value=None):
        # Another song is being written to disk as they ask.
        results = await asyncio.gather(queue.add_songs(SONGS[1:2]), *(add[way]() for way in ways))
        await asyncio.sleep(0)
    assert all(r["status"] == "ok" for r in results)
    assert [c.args[0].info.url for c in started.call_args_list].count(URLS[0]) == 1


async def test_a_song_canceled_while_its_import_is_queued_does_not_come_back(dq_env):  # noqa: F811
    queue = _queue(dq_env)
    canceling = []

    async def added(info):
        if info.url == URLS[0]:
            canceling.append(asyncio.create_task(queue.cancel(URLS[-1:])))
            await _until(canceling[0].done)

    queue.notifier.added.side_effect = added
    with patch.object(DownloadQueue, START, new=AsyncMock()):
        await queue.add_songs(SONGS)
    assert not queue.queue.exists(URLS[-1])
    assert [name for name, url in _events(queue) if url == URLS[-1]][-1:] != ["added"]


async def test_a_song_asked_for_again_that_fails_at_once_stays_in_the_list(dq_env):  # noqa: F811
    queue = _queue(dq_env)

    async def sent(_info):
        # Sending to a browser lets other work run.
        for _ in range(3):
            await asyncio.sleep(0)

    async def fails(download, *_args):
        download.info.status, download.info.msg = "error", "Held back: no album"

    queue.notifier.added.side_effect = sent
    with patch.object(Download, "start", fails):
        for _ in range(2):
            await queue.add_songs(SONGS)
            await _until(queue.queue.empty)
    assert sorted(key for key, _ in queue.done.items()) == sorted(URLS)


async def test_the_server_starts_although_the_disk_is_full(dq_env):  # noqa: F811
    first = _queue(dq_env)
    with patch.object(DownloadQueue, START, new=AsyncMock()):
        await first.add_songs(SONGS[:5])
        await first.done.put_all(first.queue.dict.values())
    with patch("persistent_queue.AtomicJsonStore.save", side_effect=OSError("full")):
        assert len(_queue(dq_env).done.dict) == 5


async def test_songs_saved_in_the_queue_start_although_the_disk_is_full(dq_env):  # noqa: F811
    first = _queue(dq_env)
    with patch.object(DownloadQueue, START, new=AsyncMock()) as started:
        await first.add_songs(SONGS[:5])
        await asyncio.sleep(0)
        started.reset_mock()
        with patch("persistent_queue.AtomicJsonStore.save", side_effect=OSError("full")):
            second = _queue(dq_env)
            await second._DownloadQueue__import_queue()
        await asyncio.sleep(0)
    assert started.call_count == 5


async def test_songs_can_be_canceled_when_the_disk_is_full(dq_env):  # noqa: F811
    queue = _queue(dq_env)
    with patch.object(DownloadQueue, START, new=AsyncMock()):
        await queue.add_songs(SONGS[:3])
        with patch("persistent_queue.AtomicJsonStore.save", side_effect=OSError("full")):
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


async def test_clearing_and_asking_again_for_many_songs_writes_the_list_once(dq_env):  # noqa: F811
    queue = _queue(dq_env)
    with patch.object(DownloadQueue, START, new=AsyncMock()):
        await queue.add_songs(SONGS)
        await queue.done.put_all([queue.queue.get(url) for url in URLS])
        queue.queue.dict.clear()
        real = persistent_queue.AtomicJsonStore.save
        with patch("persistent_queue.AtomicJsonStore.save", autospec=True, side_effect=real) as save:
            await queue.add_songs(SONGS[:20])
            assert save.call_count == 2  # the queue, and the finished list
            await queue.clear(URLS)
            assert save.call_count == 3
    assert queue.done.empty()
    assert queue.notifier.cleared.await_count == len(SONGS)
