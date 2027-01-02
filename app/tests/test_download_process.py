"""Real download processes that die or are canceled. Only what runs in them is made up."""

from __future__ import annotations

import asyncio
import multiprocessing
import signal
import time
from unittest.mock import patch

import pytest

import ytdl
from tests.test_download_queue import dq_env  # noqa: F401
from tests.test_queue_nothing_lost import SONGS, URLS, _queue
from ytdl import Download


class Works(Download):
    def _download(self):
        self.status_queue.put({"status": "downloading", "filename": "x", "downloaded_bytes": 1, "total_bytes": 2})
        self.status_queue.put({"status": "finished"})


class Hangs(Download):
    def _download(self):
        self.status_queue.put({"status": "postprocessing"})
        time.sleep(600)


@pytest.fixture(autouse=True)
def no_process_left():
    with patch.object(signal, "SIGKILL", 9, create=True):
        yield
    for process in multiprocessing.active_children():
        process.kill()


async def _add(queue, songs, kind):
    with patch.object(ytdl, "Download", kind):
        await queue.add_songs(songs)


async def _run(queue, songs, kind):
    await _add(queue, songs, kind)
    for _ in range(600):
        if all(queue.done.exists(song["url"]) and not queue.queue.exists(song["url"]) for song in songs):
            return [queue.done.get(song["url"]).info for song in songs]
        await asyncio.sleep(0.05)
    raise AssertionError("timed out")


async def test_helper_processes_that_die_do_not_stop_later_downloads(dq_env):  # noqa: F811
    queue = _queue(dq_env)
    await _run(queue, SONGS[:1], Works)
    # Running out of memory kills any process it likes.
    for process in multiprocessing.active_children():
        process.kill()
        process.join()
    info, = await _run(queue, SONGS[1:2], Works)
    assert (info.status, info.msg) == ("finished", None)
    queue.close()


async def test_a_canceled_process_ends_and_frees_its_place(dq_env):  # noqa: F811
    queue = _queue(dq_env)
    await _add(queue, SONGS[:1], Hangs)
    download = queue.queue.get(URLS[0])
    while download.info.status != "postprocessing":
        await asyncio.sleep(0.02)
    await queue.cancel(URLS[:1])
    while queue.queue.exists(URLS[0]):
        await asyncio.sleep(0.02)
    assert queue.done.empty() and not download.running()
    queue.close()
