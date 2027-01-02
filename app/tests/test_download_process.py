"""Real download processes that hang, die or are canceled. Only what runs in them is made up."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
import signal
import time
from unittest.mock import patch

import pytest

import download_process
import ytdl
from naming import NameClaims
from tests.test_download_queue import dq_env  # noqa: F401
from tests.test_queue_nothing_lost import SONGS, URLS, _queue
from download_process import Download


class Works(Download):
    def _download(self):
        self.status_queue.put({"status": "downloading", "filename": "x", "downloaded_bytes": 1, "total_bytes": 2})
        self.status_queue.put({"status": "finished"})


class Hangs(Download):
    def _download(self):
        self.status_queue.put({"status": "postprocessing"})
        time.sleep(600)


class HangsOnce(Works):
    def _download(self):
        marker = os.path.join(self.state_dir, "hung")
        if not os.path.exists(marker):
            open(marker, "w").close()
            time.sleep(600)
        super()._download()


class WaitsForAnother(Works):
    def _download(self):
        NameClaims(self.state_dir, "other").choose(self.state_dir, "Song", "id", "key")
        released = time.monotonic() + 4

        def waiting():
            self.status_queue.put({"status": "postprocessing"})
            if time.monotonic() > released:
                NameClaims(self.state_dir, "other").release_all()

        NameClaims(self.state_dir, "me").choose(self.state_dir, "Song", "id", "key", waiting=waiting)
        super()._download()


@pytest.fixture
def stall_after():
    """Silence counts as a hang after this many seconds: more than a process needs to start."""
    with patch.object(download_process, "_STALL_SECONDS", 3), patch.object(signal, "SIGKILL", 9, create=True):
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


async def test_downloads_that_hang_give_their_places_to_the_others(dq_env, stall_after):  # noqa: F811
    queue = _queue(dq_env)
    await _add(queue, SONGS[:3], Hangs)
    others = await _run(queue, SONGS[3:5], Works)
    hung = [queue.done.get(url).info for url in URLS[:3]]
    assert [info.status for info in others] == ["finished"] * 2
    assert [info.status for info in hung] == ["error"] * 3
    assert all("no progress" in info.msg and "twice" in info.msg for info in hung)
    queue.close()


@pytest.mark.parametrize("kind", [HangsOnce, WaitsForAnother])
async def test_a_hang_gets_a_second_try_and_waiting_is_no_hang(dq_env, stall_after, kind):  # noqa: F811
    queue = _queue(dq_env)
    info, = await _run(queue, SONGS[:1], kind)
    assert (info.status, info.msg) == ("finished", None)
    queue.close()


async def test_helper_processes_that_die_do_not_stop_later_downloads(dq_env, stall_after):  # noqa: F811
    queue = _queue(dq_env)
    await _run(queue, SONGS[:1], Works)
    # Running out of memory kills any process it likes.
    for process in multiprocessing.active_children():
        process.kill()
        process.join()
    info, = await _run(queue, SONGS[1:2], Works)
    assert (info.status, info.msg) == ("finished", None)
    queue.close()


async def test_a_canceled_process_ends_and_frees_its_place(dq_env, stall_after):  # noqa: F811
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


class IgnoresInterrupt(Hangs):
    def _signal_group(self, sig):
        return True if sig == signal.SIGINT else super()._signal_group(sig)


async def test_a_process_that_ignores_being_stopped_cannot_keep_the_server_from_ending(dq_env, stall_after):  # noqa: F811
    queue = _queue(dq_env)
    await _add(queue, SONGS[:2], IgnoresInterrupt)
    downloads = [queue.queue.get(url) for url in URLS[:2]]
    while any(download.info.status != "postprocessing" for download in downloads):
        await asyncio.sleep(0.02)
    pids = {download.proc.pid for download in downloads}

    def running():
        return pids & {process.pid for process in multiprocessing.active_children()}

    assert running() == pids
    with patch.object(download_process, "_STALL_SECONDS", 600), patch.object(ytdl, "_STOP_GRACE_SECONDS", 0.3, create=True):
        queue.close()
    # Python waits for these before it exits.
    # The queue's own thread can be collecting one right now. It counts as alive until that is done.
    # No await: the server's event loop has ended by now, and would clean up by itself.
    gone_by = time.monotonic() + 5
    while running() and time.monotonic() < gone_by:
        time.sleep(0.02)
    assert not running()
