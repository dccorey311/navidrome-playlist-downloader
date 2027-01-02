"""No song may vanish from the download queue, whenever the server is stopped."""

from __future__ import annotations

import asyncio
import os
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import persistent_queue
import ytdl
from cookie_file import cookie_problem
from tests.test_download_queue import _make_download, dq_env  # noqa: F401
from ytdl import DownloadQueue

START = "_DownloadQueue__start_download"
URLS = [f"https://www.youtube.com/watch?v=video{i:06}" for i in range(38)]
SONGS = [{"url": url, "id": url[-11:], "title": f"Band - {i}", "duration": 200,
          "wanted": [{"title": str(i), "artists": ["Band"]}]} for i, url in enumerate(URLS)]


def _queue(env):
    env.YTDL_OPTIONS = {}
    return DownloadQueue(env, AsyncMock())


def _saved(env) -> list[str]:
    return [key for key, _ in _queue(env).queue.saved_items()]


async def test_all_songs_of_an_import_are_saved_when_it_answers(dq_env):  # noqa: F811
    queue = _queue(dq_env)
    with patch.object(DownloadQueue, START, new=AsyncMock()), \
            patch.object(DownloadQueue, "_DownloadQueue__extract_info", side_effect=AssertionError, create=True):
        await queue.add_songs(SONGS)
    # As if the power went out right after the answer.
    assert sorted(_saved(dq_env)) == sorted(URLS)
    info = _queue(dq_env).queue.saved_items()[0][1]
    assert info.wanted == SONGS[0]["wanted"] and info.title == "Band - 0"


async def test_nothing_is_queued_when_it_cannot_be_saved(dq_env):  # noqa: F811
    queue = _queue(dq_env)
    with patch.object(DownloadQueue, START, new=AsyncMock()) as started, \
            patch("persistent_queue.AtomicJsonStore.save", side_effect=OSError("full")):
        with pytest.raises(OSError):
            await queue.add_songs(SONGS)
    assert queue.queue.empty() and not started.called


async def test_a_song_that_is_already_waiting_is_not_queued_twice(dq_env):  # noqa: F811
    queue = _queue(dq_env)
    with patch.object(DownloadQueue, START, new=AsyncMock()) as started:
        await queue.add_songs(SONGS[:1])
        other = {**SONGS[0], "wanted": [{"title": "0 again", "artists": ["Band"]}]}
        await queue.add_songs([other, SONGS[1]])
        await asyncio.sleep(0)
    assert started.call_count == 2
    assert len(queue.queue.get(URLS[0]).info.wanted) == 2


async def test_being_stopped_while_starting_loses_nothing(dq_env):  # noqa: F811
    first = _queue(dq_env)
    with patch.object(DownloadQueue, START, new=AsyncMock()):
        await first.add_songs(SONGS)
        second = _queue(dq_env)
        real, writes = persistent_queue.AtomicJsonStore.save, []

        def stopped_after_four(store, data):
            if len(writes) == 4:
                raise KeyboardInterrupt
            writes.append(1)
            return real(store, data)

        with patch("persistent_queue.AtomicJsonStore.save", stopped_after_four):
            with pytest.raises(KeyboardInterrupt):
                await second._DownloadQueue__import_queue()
        assert sorted(_saved(dq_env)) == sorted(URLS)
        third = _queue(dq_env)
        await third._DownloadQueue__import_queue()
    assert sorted(key for key, _ in third.queue.items()) == sorted(URLS)


async def test_a_finished_song_is_listed_before_it_leaves_the_queue(dq_env):  # noqa: F811
    queue = _queue(dq_env)
    download = _make_download(dq_env, status="error")
    await queue.queue.put(download)
    with patch.object(queue.queue, "delete", side_effect=KeyboardInterrupt):
        with pytest.raises(KeyboardInterrupt):
            await queue._post_download_cleanup(download)
    assert [key for key, _ in _queue(dq_env).done.saved_items()] == [download.info.url]


async def test_a_full_disk_does_not_leave_a_song_stuck(dq_env):  # noqa: F811
    queue = _queue(dq_env)
    download = _make_download(dq_env, status="error")
    await queue.queue.put(download)
    with patch("persistent_queue.AtomicJsonStore.save", side_effect=OSError("full")):
        await queue._post_download_cleanup(download)
    await asyncio.sleep(0)
    assert queue.queue.empty() and queue.done.exists(download.info.url)
    queue.notifier.completed.assert_awaited_once()


async def test_after_a_refusal_the_other_songs_are_not_asked_for(dq_env):  # noqa: F811
    queue, asked = _queue(dq_env), []

    async def refused(download, *_args):
        asked.append(download.info.url)
        download.info.status = "error"
        download.info.msg = "ERROR: [youtube] x: HTTP Error 429: Too Many Requests"

    with patch.object(ytdl.Download, "start", refused), \
            patch.object(ytdl.Download, "close", MagicMock(), create=True):
        await queue.add_songs(SONGS)
        for _ in range(500):
            if queue.queue.empty():
                break
            await asyncio.sleep(0.01)
        assert len(asked) <= dq_env.MAX_CONCURRENT_DOWNLOADS
        # All of them are still there to be retried, with the reason.
        assert len(queue.done.dict) == len(SONGS)
        waiting = [d.info for d in queue.done.dict.values() if d.info.url not in asked]
        assert all(i.status == "error" and "wasn't tried" in i.msg for i in waiting)
        # Asking for songs again means: try now.
        assert queue._refused_until > time.monotonic()
        before = len(asked)
        await queue.add_songs(SONGS[-1:])
        await asyncio.sleep(0.05)
        assert len(asked) == before + 1


# --- cookies ----------------------------------------------------------------------------

HEADER = b"# Netscape HTTP Cookie File\n"


def _cookie(name=b"SID", domain=b".youtube.com", expires=b"4102444800"):
    return b"\t".join([domain, b"TRUE", b"/", b"TRUE", expires, name, b"made-up-value"]) + b"\n"


@pytest.mark.parametrize("content, problem", [
    (HEADER + _cookie(), ""),
    (b"# HTTP Cookie File\r\n\r\n#HttpOnly_" + _cookie(b"__Secure-3PSID"), ""),
    (b"\xef\xbb\xbf" + HEADER + _cookie(b"PREF") + _cookie(expires=b"0"), ""),
    (b"", "empty"),
    (b" \n", "empty"),
    (b'[{"domain": ".youtube.com"}]', "JSON"),
    (b"\xff\xfe\x00\x01", "not a cookies.txt"),
    (b"hello", "not a cookies.txt"),
    (_cookie(), "not a cookies.txt"),
    (HEADER, "not a cookies.txt"),
    (HEADER + _cookie(domain=b".example.com"), "no YouTube cookies"),
    (HEADER + _cookie(domain=b".notyoutube.com"), "no YouTube cookies"),
    (HEADER + _cookie(b"PREF"), "not of somebody who is signed in"),
    (HEADER + _cookie(expires=b"1000000000"), "expired"),
    (HEADER + _cookie(expires=b"1000000000.5"), "expired"),
    (HEADER + _cookie(expires="²".encode()), "damaged"),
    # yt-dlp refuses the whole file for one such line.
    (HEADER + _cookie() + _cookie(domain=b"www.youtube.com"), "damaged"),
    (HEADER + _cookie() + b'{"made-up": 1}\n', "damaged"),
])
def test_a_cookies_file_is_checked(content, problem):
    said = cookie_problem(content)
    assert problem in said and bool(said) == bool(problem)
    assert "made-up" not in said


def test_an_accepted_cookies_file_can_be_read_by_ytdlp(tmp_path):
    cookies = pytest.importorskip("yt_dlp.cookies")
    file = os.path.join(tmp_path, "cookies.txt")
    with open(file, "wb") as f:
        f.write(HEADER + b"#HttpOnly_" + _cookie())
    jar = cookies.YoutubeDLCookieJar(file)
    jar.load()
    assert [c.name for c in jar] == ["SID"]
