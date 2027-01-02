"""Tests for ``DownloadQueue`` with mocked yt-dlp extraction."""

from __future__ import annotations

import asyncio
import copy
import json
import multiprocessing
import os
import re
import socket
import tempfile
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import time

import yt_dlp

import feeds
import ytdl
from download_options import DownloadOptions
from ytdl import (
    Download,
    DownloadInfo,
    DownloadQueue,
    _download_info_from_record,
    _download_info_to_record,
)


@pytest.fixture
def dq_env():
    with tempfile.TemporaryDirectory() as tmp:
        dl = os.path.join(tmp, "downloads")
        st = os.path.join(tmp, "state")
        os.makedirs(dl, exist_ok=True)
        os.makedirs(st, exist_ok=True)
        cfg = MagicMock()
        cfg.STATE_DIR = st
        cfg.DOWNLOAD_DIR = dl
        cfg.AUDIO_DOWNLOAD_DIR = dl
        cfg.TEMP_DIR = dl
        cfg.MAX_CONCURRENT_DOWNLOADS = 3
        # Explicit: an unset attribute on a MagicMock is truthy, which would
        # make validate_url bypass every SSRF check it is asked to run.
        cfg.ALLOW_PRIVATE_ADDRESSES = False
        cfg.YTDL_OPTIONS = {}
        cfg.DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT = 0
        cfg.CLEAR_COMPLETED_AFTER = 0
        cfg.DELETE_FILE_ON_TRASHCAN = 'false'
        yield cfg


def test_cancel_add_increments_generation(dq_env):
    notifier = MagicMock()
    dq = DownloadQueue(dq_env, notifier)
    before = dq._add_generation
    dq.cancel_add()
    assert dq._add_generation == before + 1


def test_download_queue_has_dedicated_executor_sized_from_config(dq_env):
    notifier = MagicMock()
    dq = DownloadQueue(dq_env, notifier)
    assert dq._download_executor is not None
    assert dq._download_executor._max_workers == 2 * int(dq_env.MAX_CONCURRENT_DOWNLOADS) + 2
    dq.close()


def test_close_cancels_running_downloads_before_shutdown(dq_env):
    notifier = MagicMock()
    dq = DownloadQueue(dq_env, notifier)

    running = MagicMock()
    running.started.return_value = True
    running.running.return_value = True
    idle = MagicMock()
    idle.started.return_value = False
    idle.running.return_value = False

    dq.queue.dict["u-running"] = running
    dq.queue.dict["u-idle"] = idle

    dq.close()

    # The active download's subprocess group is killed; the not-started one is
    # left alone. Executor is shut down afterwards.
    running.cancel.assert_called_once()
    idle.cancel.assert_not_called()
    assert dq._download_executor._shutdown


def test_get_returns_tuple_of_lists(dq_env):
    notifier = MagicMock()
    dq = DownloadQueue(dq_env, notifier)
    q, done = dq.get()
    assert q == [] and done == []


@pytest.mark.asyncio
async def test_add_single_video_goes_to_pending_when_auto_start_false(dq_env):
    notifier = AsyncMock()

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": url,
            "webpage_url": url,
        }

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add("https://example.com/watch?v=1", DownloadOptions(auto_start=False))
    assert result["status"] == "ok"
    assert dq.pending.exists("https://example.com/watch?v=1")


@pytest.mark.asyncio
async def test_add_unsupported_url_recorded_as_failed_entry(dq_env):
    """An unsupported/unextractable URL must show up as a red-cross entry in the
    done list, not just a transient toast and a server log line."""
    import ytdl

    notifier = AsyncMock()
    url = "https://example.com/not-a-video"

    def boom(self, url, *_args, **_kwargs):
        raise ytdl.yt_dlp.utils.YoutubeDLError(f'Unsupported URL: {url}')

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", boom):
        result = await dq.add(url, DownloadOptions())
    assert result["status"] == "error"
    assert dq.done.exists(url)
    failed = dq.done.get(url)
    assert failed.info.status == "error"
    assert failed.info.error == result["msg"]
    assert failed.info.url == url
    # The full URL stays in .url/.error for the detail panel; the display
    # title is shortened to the hostname so the Completed row stays readable.
    assert failed.info.title == "example.com"
    notifier.completed.assert_awaited()


@pytest.mark.asyncio
async def test_add_extractor_crash_recorded_as_failed_entry(dq_env):
    """yt-dlp lets an extractor bug escape as-is, not as a YoutubeDLError
    (#1108: GloboArticle's AttributeError on an m3u8 URL). It must fail the
    add like any extraction error, not reach aiohttp as a bare 500."""
    notifier = AsyncMock()
    url = "https://example.com/manifest.m3u8"

    def crash(self, url, *_args, **_kwargs):
        raise AttributeError("'NoneType' object has no attribute 'strip'")

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", crash):
        result = await dq.add(url, DownloadOptions())
    assert result["status"] == "error"
    assert "AttributeError" in result["msg"]
    assert "has no attribute 'strip'" in result["msg"]
    failed = dq.done.get(url)
    assert failed.info.status == "error"
    assert failed.info.error == result["msg"]


@pytest.mark.asyncio
@pytest.mark.parametrize("url", ["127.0.0.1:18443/probe", "//127.0.0.1:18443/probe"])
async def test_add_scheme_less_internal_url_refused_before_any_connection(dq_env, url):
    """validate_url passes inputs without '://' (bare IDs, ytsearch:), and
    yt-dlp's generic extractor turns a host-like one into https://host/...
    That is safe only because extraction is flat: the rewrite comes back as a
    url result, which re-enters add() and meets validate_url in its absolute
    form before anything is fetched. Real extraction, no mocks, so a change to
    the extraction params that follows url results in-process fails here."""
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    with patch.object(socket.socket, "connect", side_effect=AssertionError("connected")) as connect:
        result = await dq.add(url, DownloadOptions())
    connect.assert_not_called()
    assert result["status"] == "error"
    assert "internal address" in result["msg"]


@pytest.mark.asyncio
async def test_add_of_an_archived_video_says_it_is_in_the_archive(dq_env):
    """yt-dlp checks the download archive before extracting and returns None
    without raising, which used to surface as "Invalid/empty data was given"
    (#691). Real extraction, no mocks: the archive check runs before any
    network access, and this pins the yt-dlp notice the message relies on."""
    archive = os.path.join(dq_env.STATE_DIR, "archive.txt")
    with open(archive, "w") as f:
        f.write("youtube jNQXAC9IVRw\n")
    dq_env.YTDL_OPTIONS = {"download_archive": archive}
    dq = DownloadQueue(dq_env, AsyncMock())

    with patch("ytdl.validate_url", return_value=None), \
            patch.object(socket.socket, "connect", side_effect=AssertionError("connected")):
        result = await dq.add(
            "https://www.youtube.com/watch?v=jNQXAC9IVRw",
            DownloadOptions(download_type="audio", format="mp3"),
        )

    assert result["status"] == "error"
    assert "download archive" in result["msg"]
    assert not dq.queue.exists("https://www.youtube.com/watch?v=jNQXAC9IVRw")


@pytest.mark.asyncio
async def test_add_reports_an_error_swallowed_by_ignoreerrors(dq_env):
    """With ignoreerrors in the options, yt-dlp logs an extraction error and
    returns None instead of raising; the add should report that error."""
    dq = DownloadQueue(dq_env, AsyncMock())

    def fake_extract(self, url, logger=None):
        logger.error("ERROR: [youtube] abc: Private video")
        return None

    with patch("ytdl.validate_url", return_value=None), \
            patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add("https://www.youtube.com/watch?v=abc", DownloadOptions())

    assert result == {"status": "error", "msg": "ERROR: [youtube] abc: Private video"}


@pytest.mark.asyncio
async def test_add_ssrf_rejected_url_recorded_as_failed_entry(dq_env):
    """A URL rejected by the SSRF guard (before yt-dlp ever runs) must also
    surface as a failed entry, not just an error status returned to the caller."""
    notifier = AsyncMock()
    url = "file:///etc/passwd"

    dq = DownloadQueue(dq_env, notifier)
    result = await dq.add(url, DownloadOptions())
    assert result["status"] == "error"
    assert dq.done.exists(url)
    failed = dq.done.get(url)
    assert failed.info.status == "error"
    assert failed.info.error == result["msg"]
    notifier.completed.assert_awaited()


@pytest.mark.asyncio
async def test_add_does_not_resolve_hostname_when_proxied(dq_env):
    """With a remote-DNS proxy configured, adding a URL must not look its host
    up here: that both leaks the hostname to the local resolver and fails closed
    when only the proxy can resolve it (issue #1079)."""
    dq_env.YTDL_OPTIONS = {"proxy": "socks5h://tor:9050"}
    notifier = AsyncMock()

    def fake_extract(self, url, *_args, **_kwargs):
        return {"_type": "video", "id": "vid1", "title": "t", "webpage_url": url}

    dq = DownloadQueue(dq_env, notifier)
    with patch("url_guard.socket.getaddrinfo", side_effect=AssertionError("resolved")), \
         patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add(
            "https://only-the-proxy-can-resolve.invalid/x",
            DownloadOptions(auto_start=False),
        )
    assert result["status"] == "ok"
    dq.close()


@pytest.mark.asyncio
async def test_add_resolves_hostname_when_not_proxied(dq_env):
    """Without a proxy the address check still runs and still rejects."""
    notifier = AsyncMock()
    url = "https://internal.invalid/x"

    dq = DownloadQueue(dq_env, notifier)
    with patch("url_guard.socket.getaddrinfo",
               return_value=[(socket.AF_INET, socket.SOCK_STREAM, socket.IPPROTO_TCP, "",
                              ("169.254.169.254", 0))]):
        result = await dq.add(url, DownloadOptions(auto_start=False))
    assert result["status"] == "error"
    dq.close()


@pytest.mark.asyncio
async def test_cancel_removes_from_pending(dq_env):
    notifier = AsyncMock()

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": url,
            "webpage_url": url,
        }

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        await dq.add("https://example.com/pending", DownloadOptions(auto_start=False))
    url = "https://example.com/pending"
    await dq.cancel([url])
    assert not dq.pending.exists(url)
    notifier.canceled.assert_awaited()


@pytest.mark.asyncio
async def test_cancel_before_start_marks_download_canceled(dq_env):
    """Regression test for the race condition where cancel() arrives after the
    download has been placed in the queue and ``__start_download`` has been
    scheduled via ``asyncio.create_task`` but has not yet executed. Without the
    fix, the pending task would run ``download.start()`` despite the user
    cancelling, because its ``download.canceled`` guard was never flipped."""
    notifier = AsyncMock()

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": url,
            "webpage_url": url,
        }

    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/race"
    start_mock = AsyncMock()
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add(url, DownloadOptions())
        assert dq.queue.exists(url)
        download = dq.queue.get(url)
        assert download.canceled is False
        await dq.cancel([url])
        assert not dq.queue.exists(url)
        assert download.canceled is True
        notifier.canceled.assert_awaited_with(url)


@pytest.mark.asyncio
async def test_start_pending_moves_to_queue(dq_env):
    notifier = AsyncMock()

    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": url,
            "webpage_url": url,
        }

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        await dq.add("https://example.com/startme", DownloadOptions(auto_start=False))
    url = "https://example.com/startme"
    # Starting will spawn real download — cancel immediately before worker runs much
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", AsyncMock()):
        await dq.start_pending([url])
    assert not dq.pending.exists(url)
    # It is in the queue now and starts on its own, so it must not keep
    # advertising the Start button the UI draws for 'pending' (#1081), and the
    # client has to be told before the concurrency slot frees up.
    assert dq.queue.get(url).info.status == "queued"
    assert notifier.updated.await_args[0][0].status == "queued"


@pytest.mark.asyncio
async def test_queued_download_is_not_offered_as_startable(dq_env):
    """A download waiting on a MAX_CONCURRENT_DOWNLOADS slot used to sit at
    'pending', which is the status the UI draws a Start button for — but
    start_pending has nothing to do for an item already in the queue, so the
    button silently did nothing and still reported success (#1081).
    """
    notifier = AsyncMock()
    dq_env.MAX_CONCURRENT_DOWNLOADS = 1
    dq = DownloadQueue(dq_env, notifier)
    released = asyncio.Event()

    def fake_extract(self, url, *_args, **_kwargs):
        return {"_type": "video", "id": url[-1], "title": f"Video {url[-1]}",
                "url": url, "webpage_url": url}

    async def blocking_start(self, notifier_, executor=None):
        await released.wait()

    first, second = "https://example.com/v1", "https://example.com/v2"
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch("ytdl.Download.start", blocking_start), \
         patch("ytdl.Download.close", lambda self: None):
        for url in (first, second):
            await dq.add(url, DownloadOptions())
        await asyncio.sleep(0)

        # The first holds the only slot; the second is waiting behind it.
        assert dq.queue.get(second).info.status == "queued"
        assert not dq.pending.exists(second)

        released.set()
        # Let both finish and their state writes land before the fixture
        # deletes the state directory; returning straight away raced the
        # store's writer thread and failed teardown with "Directory not empty".
        for _ in range(200):
            if dq.queue.empty():
                break
            await asyncio.sleep(0.01)
        assert dq.queue.empty()

    dq.close()


@pytest.mark.asyncio
async def test_add_entry_queues_single_video_without_reextracting(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    entry = {
        "_type": "video",
        "id": "vid1",
        "title": "Test Video",
        "url": "https://example.com/watch?v=1",
        "webpage_url": "https://example.com/watch?v=1",
        "playlist_index": "01",
        "playlist_title": "Playlist",
    }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", side_effect=AssertionError("should not re-extract")):
        result = await dq.add_entry(entry, DownloadOptions(auto_start=False))

    assert result["status"] == "ok"
    assert dq.pending.exists("https://example.com/watch?v=1")


@pytest.mark.asyncio
async def test_retry_restores_playlist_context(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"
    failed_info = DownloadInfo(
        id="vid1",
        title="Test Video",
        url=url,
        quality="best",
        download_type="video",
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error="temporary failure",
        entry={
            "playlist_index": "01",
            "playlist_title": "My Playlist",
            "playlist_count": 10,
        },
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
    )
    failed_info.status = "error"
    await dq.done.put(Download(None, None, "best", "any", {}, failed_info))

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": extracted_url,
            "webpage_url": extracted_url,
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.retry(url)

    assert result["status"] == "ok"
    queued = dq.queue.get(url)
    assert queued.download_dir == dq_env.DOWNLOAD_DIR
    assert queued.info.entry["playlist_index"] == "01"
    assert queued.info.entry["playlist_title"] == "My Playlist"


def _failed_playlist_item(url, **overrides):
    """A done-list entry for a playlist item that failed mid-download."""
    info = DownloadInfo(
        id="vid1",
        title="Test Video",
        url=url,
        quality="best",
        download_type="video",
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error="temporary failure",
        entry={
            "playlist_index": "01",
            "playlist_title": "My Playlist",
            "playlist_count": 10,
        },
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
        **overrides,
    )
    info.status = "error"
    return info


@pytest.mark.asyncio
async def test_retry_keeps_playlist_context_through_url_indirection(dq_env):
    # extract_flat=True makes yt-dlp hand back url/url_transparent results
    # unprocessed, so __add_entry recurses into add() a second time. The retry
    # context has to survive that hop or an album track loses its number.
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"
    resolved = "https://example.com/resolved?v=1"
    await dq.done.put(Download(None, None, "best", "any", {}, _failed_playlist_item(url)))

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        if extracted_url == url:
            return {"_type": "url", "url": resolved, "id": "vid1"}
        return {
            "_type": "video",
            "id": "vid1",
            "title": "Test Video",
            "url": extracted_url,
            "webpage_url": extracted_url,
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.retry(url)

    assert result["status"] == "ok"
    queued = dq.queue.get(resolved)
    assert queued.download_dir == dq_env.DOWNLOAD_DIR
    assert queued.info.entry["playlist_title"] == "My Playlist"


@pytest.mark.asyncio
async def test_add_entry_duplicate_while_pending_is_skipped_not_clobbered(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    entry = {
        "_type": "video",
        "id": "vid1",
        "title": "Original Title",
        "url": "https://example.com/watch?v=1",
        "webpage_url": "https://example.com/watch?v=1",
    }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", side_effect=AssertionError("should not re-extract")):
        first = await dq.add_entry(entry, DownloadOptions(auto_start=False))
        assert first["status"] == "ok"
        assert "msg" not in first

        dupe_entry = {**entry, "title": "Different Title"}
        second = await dq.add_entry(
            dupe_entry,
            DownloadOptions(download_type="audio", format="mp3", auto_start=False),
        )

    assert second["status"] == "ok"
    assert "Already in queue" in second["msg"]
    # The original pending download's options must survive untouched.
    pending_dl = dq.pending.get("https://example.com/watch?v=1")
    assert pending_dl.info.download_type == "video"
    assert pending_dl.info.title == "Original Title"


@pytest.mark.asyncio
async def test_add_entry_duplicate_while_queued_is_skipped(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    entry = {
        "_type": "video",
        "id": "vid1",
        "title": "Test Video",
        "url": "https://example.com/watch?v=1",
        "webpage_url": "https://example.com/watch?v=1",
    }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", side_effect=AssertionError("should not re-extract")), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        first = await dq.add_entry(entry, DownloadOptions())
        assert first["status"] == "ok"
        assert dq.queue.exists("https://example.com/watch?v=1")

        second = await dq.add_entry(entry, DownloadOptions())

    assert second["status"] == "ok"
    assert "Already in queue" in second["msg"]


@pytest.mark.asyncio
async def test_add_entry_reports_unusable_folder_instead_of_succeeding(dq_env):
    # An error reported as success would lose the video (issue #1082).
    dq = DownloadQueue(dq_env, AsyncMock())
    entry = {
        "_type": "video",
        "id": "vid1",
        "title": "Test Video",
        "url": "https://example.com/watch?v=1",
        "webpage_url": "https://example.com/watch?v=1",
    }

    with patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()):
        result = await dq.add_entry(entry, DownloadOptions(folder="../Missing"))

    assert result["status"] == "error"
    assert "Missing" in result["msg"]
    assert not dq.queue.exists("https://example.com/watch?v=1")


def _run_in_process(download):
    download.status_queue = MagicMock()
    with patch("ytdl.os.setpgrp", create=True), patch("ytdl.signal.set_wakeup_fd"), \
            patch("ytdl.signal.signal"):
        download._download()


@pytest.mark.asyncio
async def test_saved_download_that_cannot_be_restored_is_kept_as_failed(dq_env):
    url = "https://example.com/watch?v=1"
    first = DownloadQueue(dq_env, AsyncMock())
    entry = {"_type": "video", "id": "vid1", "title": "Test Video", "url": url, "webpage_url": url}
    await first.add_entry(entry, DownloadOptions(auto_start=False))
    assert first.pending.exists(url)

    notifier = AsyncMock()
    second = DownloadQueue(dq_env, notifier)
    unusable = (None, {"status": "error", "msg": "Download folder is unusable"})
    with patch.object(DownloadQueue, "_DownloadQueue__calc_download_path", return_value=unusable):
        await second._DownloadQueue__import_pending()

    assert not second.pending.exists(url)
    assert second.done.exists(url)
    restored = second.done.get(url).info
    assert restored.status == "error"
    assert "unusable" in restored.msg
    notifier.completed.assert_awaited_once()


@pytest.mark.asyncio
async def test_folder_inside_the_state_directory_is_refused(dq_env):
    # The Docker image keeps STATE_DIR inside DOWNLOAD_DIR.
    dq_env.STATE_DIR = os.path.join(dq_env.DOWNLOAD_DIR, ".metube")
    os.makedirs(dq_env.STATE_DIR)
    dq = DownloadQueue(dq_env, AsyncMock())
    url = "https://example.com/watch?v=1"
    entry = {"_type": "video", "id": "vid1", "title": "Test Video", "url": url, "webpage_url": url}

    for folder in (".metube", ".metube/sub", "Shows/../.metube"):
        result = await dq.add_entry(entry, DownloadOptions(folder=folder, auto_start=False))
        assert result["status"] == "error", folder
        assert "state directory" in result["msg"]
    assert not os.path.exists(os.path.join(dq_env.STATE_DIR, "sub"))

    result = await dq.add_entry(entry, DownloadOptions(folder="Shows", auto_start=False))
    assert result["status"] == "ok"


@pytest.mark.asyncio
async def test_queued_download_carries_the_state_dir(dq_env):
    dq = DownloadQueue(dq_env, AsyncMock())
    url = "https://example.com/watch?v=1"
    entry = {"_type": "video", "id": "vid1", "title": "Test Video", "url": url, "webpage_url": url}
    await dq.add_entry(entry, DownloadOptions(auto_start=False))
    assert dq.pending.get(url).state_dir == dq_env.STATE_DIR


def test_download_passes_the_state_dir_to_its_writer(dq_env):
    info = DownloadInfo(
        id="vid1", title="t", url="https://example.com/v", quality="best",
        download_type="video", codec="auto", format="any", folder="",
        custom_name_prefix="", error=None, entry=None, playlist_item_limit=0,
        split_by_chapters=False, chapter_template="",
    )
    dl = Download(dq_env.DOWNLOAD_DIR, dq_env.TEMP_DIR,
                  "best", "any", {}, info, state_dir=dq_env.STATE_DIR)
    ydl = dl._make_youtube_dl({"quiet": True})
    assert ydl._state_dir == os.path.realpath(dq_env.STATE_DIR)


@pytest.mark.asyncio
async def test_playlist_download_not_treated_as_channel(dq_env):
    """Real playlists (id != channel_id) must not be promoted to channel downloads."""
    notifier = AsyncMock()
    def fake_extract(self, url, *_args, **_kwargs):
        return {
            "_type": "playlist",
            "id": "PLxyz789",
            "channel_id": "UCabcd123",
            "channel": "Odin",
            "title": "My Playlist",
            "entries": [
                {
                    "id": "vid1",
                    "title": "Test Video",
                    "url": "https://example.com/watch?v=1",
                    "webpage_url": "https://example.com/watch?v=1",
                },
            ],
        }

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add(
            "https://www.youtube.com/playlist?list=PLxyz789",
            DownloadOptions(auto_start=False),
        )

    assert result["status"] == "ok"
    url = "https://example.com/watch?v=1"
    assert dq.pending.exists(url)
    download = dq.pending.get(url)
    assert download.info.entry["playlist_title"] == "My Playlist"
    assert "channel_index" not in download.info.entry
    assert download.download_dir == dq_env.DOWNLOAD_DIR


def _channel_extraction(entry_id, **extra):
    """A channel yt-dlp reported as a playlist, addressed by *entry_id*."""
    return {
        "_type": "playlist",
        "id": entry_id,
        "channel_id": "UCabcd123",
        "channel": "Odin",
        "title": "Odin",
        **extra,
        "entries": [
            {
                "id": "vid1",
                "title": "Salvia Plath - Pondering",
                "url": "https://example.com/watch?v=1",
                "webpage_url": "https://example.com/watch?v=1",
                "channel": "Odin",
                "upload_date": "20130804",
            },
        ],
    }


async def _add_and_get_context(dq_env, extraction, url):
    def fake_extract(self, _url, *_args, **_kwargs):
        return extraction

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add(url, DownloadOptions(auto_start=False))
    assert result["status"] == "ok"
    download = dq.pending.get("https://example.com/watch?v=1")
    assert download.download_dir == dq_env.DOWNLOAD_DIR
    return download.info.entry


@pytest.mark.asyncio
async def test_bare_handle_channel_url_is_treated_as_a_channel(dq_env):
    """A channel addressed as /@handle reports its id as the handle, not the
    channel id, and was taken for a playlist."""
    entry = await _add_and_get_context(
        dq_env,
        _channel_extraction("@odin", uploader_id="@odin"),
        "https://www.youtube.com/@odin",
    )

    assert entry["channel_index"] == "1"
    assert "playlist_index" not in entry


@pytest.mark.asyncio
async def test_legacy_vanity_channel_url_is_treated_as_a_channel(dq_env):
    """A legacy /c/Name URL reports the vanity name as its id, while
    uploader_id is still the handle."""
    entry = await _add_and_get_context(
        dq_env,
        _channel_extraction("Odin", uploader_id="@odin"),
        "https://www.youtube.com/c/Odin",
    )

    assert entry["channel_index"] == "1"
    assert "playlist_index" not in entry


@pytest.mark.asyncio
async def test_playlist_with_owner_uploader_id_is_still_a_playlist(dq_env):
    """A real playlist carries its owner's channel_id and uploader_id, but its
    own id matches neither, so it stays a playlist."""
    entry = await _add_and_get_context(
        dq_env,
        _channel_extraction("PLxyz789", uploader_id="@odin", title="My Playlist"),
        "https://www.youtube.com/playlist?list=PLxyz789",
    )

    assert entry["playlist_title"] == "My Playlist"
    assert "channel_index" not in entry


@pytest.mark.asyncio
async def test_channel_without_a_tab_queues_each_tabs_videos(dq_env):
    """A bare /@handle on a channel with several tabs is a playlist whose
    entries are the tabs, each a playlist itself. Each tab used to be queued
    as one 'video' row that downloaded the whole tab, and retrying it moved
    its files to a differently named folder (#1111)."""

    def tab(name, video_ids):
        return {
            "_type": "playlist",
            "id": "UCabcd123",
            "channel_id": "UCabcd123",
            "uploader_id": "@odin",
            "channel": "Odin",
            "title": f"Odin - {name}",
            "webpage_url": f"https://www.youtube.com/@odin/{name.lower()}",
            "entries": [
                {"_type": "url", "id": vid, "title": vid, "url": f"https://example.com/watch?v={vid}"}
                for vid in video_ids
            ],
        }

    def fake_extract(self, _url, *_args, **_kwargs):
        return {
            "_type": "playlist",
            "id": "@odin",
            "channel_id": "UCabcd123",
            "uploader_id": "@odin",
            "channel": "Odin",
            "title": "Odin",
            "entries": [tab("Videos", ["v1", "v2"]), tab("Shorts", ["s1"])],
        }

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        result = await dq.add("https://www.youtube.com/@odin", DownloadOptions(auto_start=False))

    assert result["status"] == "ok"
    queued = sorted(url for url, _ in dq.pending.items())
    assert queued == [f"https://example.com/watch?v={vid}" for vid in ("s1", "v1", "v2")]
    for _, download in dq.pending.items():
        # Every tab's videos go to the one download folder.
        assert download.download_dir == dq_env.DOWNLOAD_DIR
        assert download.info.entry["channel"] == "Odin"


# Constructs a real YoutubeDL and stubs only the network call: YoutubeDL fills
# its own default templates into the outtmpl dict in place, so params sharing
# that dict with YTDL_OPTIONS would rewrite the configuration.


@pytest.mark.asyncio
async def test_extraction_leaves_the_configured_outtmpl_alone(dq_env):
    dq_env.YTDL_OPTIONS = {"outtmpl": {"thumbnail": "thumbs/%(title)s.%(ext)s"}}
    configured = copy.deepcopy(dq_env.YTDL_OPTIONS)

    def extract_info(self, url, download=False):
        return {"_type": "video", "id": url[-1], "title": "Clip", "url": url, "webpage_url": url}

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch.object(yt_dlp.YoutubeDL, "extract_info", extract_info):
        for url in ("https://example.com/watch?v=1", "https://example.com/watch?v=2"):
            result = await dq.add(url, DownloadOptions(auto_start=False))
            assert result["status"] == "ok"

    assert dq_env.YTDL_OPTIONS == configured


def _feed_extract(feed):
    """Patch for __extract_info that returns a playlist/channel feed dict."""

    def fake_extract(self, url, *_args, **_kwargs):
        return copy.deepcopy(feed)

    return fake_extract


_CHANNEL_FEED = {
    "_type": "playlist",
    "id": "UC123",
    "title": "Vanessa - Videos",
    "channel": "Vanessa",
    "channel_id": "UC123",
    "uploader": "Vanessa",
    "extractor": "youtube:tab",
    "extractor_key": "YoutubeTab",
    "webpage_url": "https://example.com/@vanessa/videos",
    "entries": [
        {"id": "v1", "title": "One", "url": "https://example.com/v1",
         "webpage_url": "https://example.com/v1", "_type": "url"},
    ],
}

_PLAYLIST_FEED = {
    "_type": "playlist",
    "id": "PL123",
    "title": "My Playlist",
    "extractor": "generic",
    "extractor_key": "Generic",
    "webpage_url": "https://example.com/playlist?list=PL123",
    "entries": [
        {"id": "v1", "title": "One", "url": "https://example.com/v1",
         "webpage_url": "https://example.com/v1", "_type": "url"},
    ],
}


def _written_files(root):
    found = []
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            found.append(os.path.relpath(os.path.join(dirpath, f), root))
    return sorted(found)


def _serve_redirect_to_internal(hits):
    """A loopback server whose /start redirects to /secret on itself."""
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            if self.path == "/start":
                self.send_response(302)
                self.send_header("Location", "/secret")
                self.end_headers()
                return
            body = b"<html><head><title>internal admin</title></head></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.mark.asyncio
async def test_extraction_cannot_reach_internal_hosts(dq_env):
    """The metadata pass runs in the main process, outside the download
    subprocess's guard. A submitted URL that passed validate_url (here: as if it
    were a public host that redirects inward, or a rebinding name) must still not
    connect to an internal address, and the error must not say what answered."""
    hits: list = []
    server = _serve_redirect_to_internal(hits)
    try:
        url = f"http://127.0.0.1:{server.server_port}/start"
        dq = DownloadQueue(dq_env, AsyncMock())
        with patch("ytdl.validate_url", return_value=None):
            result = await dq.add(url, DownloadOptions(auto_start=False))
    finally:
        server.shutdown()
        server.server_close()

    assert hits == []
    assert result["status"] == "error"
    assert "internal admin" not in json.dumps(result)


@pytest.mark.asyncio
async def test_extraction_reaches_internal_hosts_when_private_addresses_allowed(dq_env):
    """ALLOW_PRIVATE_ADDRESSES still lets extraction reach the LAN."""
    dq_env.ALLOW_PRIVATE_ADDRESSES = True
    hits: list = []
    server = _serve_redirect_to_internal(hits)
    try:
        url = f"http://127.0.0.1:{server.server_port}/start"
        dq = DownloadQueue(dq_env, AsyncMock())
        await dq.add(url, DownloadOptions(auto_start=False))
    finally:
        server.shutdown()
        server.server_close()

    assert hits[:2] == ["/start", "/secret"]


@pytest.mark.asyncio
async def test_extraction_pass_never_writes_feed_metadata(dq_env):
    """The classification pass must not produce files: it runs before the add is
    known to succeed, and yt-dlp writes playlist files regardless of `download`."""
    dq_env.YTDL_OPTIONS = {"writeinfojson": True, "allow_playlist_files": True}
    captured: list = []

    class FakeYoutubeDL:
        def __init__(self, params=None):
            captured.append(params)
            self.params = dict(params or {})

        def close(self):
            pass

        def extract_info(self, url, download=False):
            return {"_type": "video", "id": "v", "title": "V", "url": url, "webpage_url": url}

    dq = DownloadQueue(dq_env, AsyncMock())
    with patch("ytdl.yt_dlp.YoutubeDL", FakeYoutubeDL):
        await dq.add("https://example.com/watch?v=1", DownloadOptions(auto_start=False))

    assert captured[0]["allow_playlist_files"] is False


def _upcoming_entry(url: str, *, release_timestamp: float | None = None) -> dict:
    return {
        "_type": "video",
        "id": "live1",
        "title": "Upcoming Stream",
        "url": url,
        "webpage_url": url,
        "live_status": "is_upcoming",
        "release_timestamp": release_timestamp if release_timestamp is not None else time.time() + 3600,
    }


@pytest.mark.asyncio
async def test_add_upcoming_stream_scheduled_without_starting(dq_env):
    notifier = AsyncMock()
    url = "https://example.com/live-upcoming"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        result = await dq.add_entry(_upcoming_entry(url), DownloadOptions())

    assert result["status"] == "ok"
    assert dq.queue.exists(url)
    download = dq.queue.get(url)
    assert download.info.status == "scheduled"
    assert download.info.live_status == "is_upcoming"
    assert download.info.live_release_timestamp is not None
    start_mock.assert_not_called()
    assert url in dq._scheduled_probe_at
    # The "scheduled to start at ..." message must include a UTC offset
    # (a naive datetime's %z would render as an empty string here).
    assert re.search(r"[+-]\d{4}$", download.info.error)


@pytest.mark.asyncio
async def test_add_upcoming_stream_without_start_time_is_scheduled(dq_env):
    # yt-dlp reports the key with None when the start time isn't known.
    url = "https://example.com/live-upcoming"
    entry = {**_upcoming_entry(url), "release_timestamp": None}

    dq = DownloadQueue(dq_env, AsyncMock())
    result = await dq.add_entry(entry, DownloadOptions())

    assert result["status"] == "ok"
    assert dq.queue.get(url).info.status == "scheduled"
    assert url in dq._scheduled_probe_at


@pytest.mark.asyncio
async def test_probe_scheduled_starts_when_live(dq_env):
    notifier = AsyncMock()
    url = "https://example.com/live-upcoming"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())

    download = dq.queue.get(url)

    def fake_probe_extract(self, probe_url, ytdl_options_presets=None, ytdl_options_overrides=None, video_password=None):
        assert probe_url == url
        return {
            "_type": "video",
            "id": "live1",
            "title": "Live Now",
            "url": url,
            "webpage_url": url,
            "live_status": "is_live",
            "formats": [{"format_id": "22"}],
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_probe_extract), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq._probe_scheduled_download(download)

    assert url not in dq._scheduled_probe_at
    assert download.info.live_status == "is_live"
    assert download.info.status == "queued"
    start_mock.assert_called_once_with(download)


@pytest.mark.asyncio
async def test_import_scheduled_re_registers_monitor(dq_env):
    notifier = AsyncMock()
    url = "https://example.com/live-restart"
    release = time.time() + 7200

    info = DownloadInfo(
        id="live1",
        title="Upcoming Stream",
        url=url,
        quality="best",
        download_type="video",
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error=None,
        entry=None,
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
        live_status="is_upcoming",
        live_release_timestamp=release,
    )
    info.status = "scheduled"

    dq = DownloadQueue(dq_env, notifier)
    start_mock = AsyncMock()
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq._DownloadQueue__add_download(info, True)

    assert dq.queue.exists(url)
    assert dq.queue.get(url).info.status == "scheduled"
    assert url in dq._scheduled_probe_at
    start_mock.assert_not_called()


@pytest.mark.asyncio
async def test_probe_transient_error_retries_without_failing(dq_env):
    """A single probe failure must not abandon the scheduled stream."""
    import ytdl

    notifier = AsyncMock()
    url = "https://example.com/live-transient"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())
    download = dq.queue.get(url)

    def boom(self, *args, **kwargs):
        raise ytdl.yt_dlp.utils.YoutubeDLError("temporary network glitch")

    before = time.time()
    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", boom):
        await dq._probe_scheduled_download(download)

    # Still scheduled, still monitored, probe rescheduled into the future.
    assert download.info.status == "scheduled"
    assert url in dq._scheduled_probe_at
    assert dq._scheduled_probe_at[url] >= before
    assert dq._scheduled_probe_failures[url] == 1
    notifier.completed.assert_not_called()


@pytest.mark.asyncio
async def test_probe_gives_up_after_max_failures(dq_env):
    import ytdl

    notifier = AsyncMock()
    url = "https://example.com/live-dead"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())
    download = dq.queue.get(url)

    def boom(self, *args, **kwargs):
        raise ytdl.yt_dlp.utils.YoutubeDLError("stream was deleted")

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", boom):
        for _ in range(ytdl._LIVE_PROBE_MAX_FAILURES):
            await dq._probe_scheduled_download(download)

    assert url not in dq._scheduled_probe_at
    assert not dq.queue.exists(url)
    assert dq.done.exists(url)
    assert download.info.status == "error"
    notifier.completed.assert_awaited()


@pytest.mark.asyncio
async def test_probe_recovers_after_transient_then_starts(dq_env):
    """A transient failure followed by a successful live probe should start the download."""
    import ytdl

    notifier = AsyncMock()
    url = "https://example.com/live-recover"
    start_mock = AsyncMock()

    dq = DownloadQueue(dq_env, notifier)
    with patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq.add_entry(_upcoming_entry(url), DownloadOptions())
    download = dq.queue.get(url)
    # The scheduling placeholder error is set on add.
    assert download.info.error

    def boom(self, *args, **kwargs):
        raise ytdl.yt_dlp.utils.YoutubeDLError("temporary glitch")

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", boom):
        await dq._probe_scheduled_download(download)
    assert dq._scheduled_probe_failures[url] == 1

    def live_now(self, *args, **kwargs):
        return {
            "_type": "video", "id": "live1", "title": "Live Now",
            "url": url, "webpage_url": url, "live_status": "is_live",
            "formats": [{"format_id": "22"}],
        }

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", live_now), \
         patch.object(DownloadQueue, "_DownloadQueue__start_download", start_mock):
        await dq._probe_scheduled_download(download)

    assert url not in dq._scheduled_probe_at
    assert url not in dq._scheduled_probe_failures
    assert download.info.status == "queued"
    # Placeholder error/msg cleared now that a real download is starting.
    assert download.info.error is None
    assert download.info.msg is None
    start_mock.assert_called_once_with(download)


def test_seconds_until_next_probe_none_when_empty(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    assert dq._seconds_until_next_probe() is None


def test_calc_download_path_allows_subfolder(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    path, err = dq._DownloadQueue__calc_download_path("video", "sub/dir")
    assert err is None
    assert os.path.realpath(path) == os.path.join(os.path.realpath(dq_env.DOWNLOAD_DIR), "sub", "dir")


def test_calc_download_path_rejects_sibling_prefix_escape(dq_env):
    """A folder resolving to a sibling sharing a name prefix must be rejected.

    Regression test: ``startswith`` would have accepted ``../downloads-secret``
    when the base directory is ``.../downloads``.
    """
    notifier = AsyncMock()
    base = os.path.realpath(dq_env.DOWNLOAD_DIR)
    sibling = base + "-secret"
    os.makedirs(sibling, exist_ok=True)
    dq = DownloadQueue(dq_env, notifier)
    escape_folder = os.path.join("..", os.path.basename(sibling), "x")
    path, err = dq._DownloadQueue__calc_download_path("video", escape_folder)
    assert path is None
    assert err is not None and err["status"] == "error"


def test_calc_download_path_rejects_parent_escape(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    path, err = dq._DownloadQueue__calc_download_path("video", "../../etc")
    assert path is None
    assert err is not None and err["status"] == "error"


def test_download_info_to_public_dict_excludes_server_only_fields():
    info = DownloadInfo(
        id="vid1",
        title="Test Video",
        url="https://example.com/watch?v=1",
        quality="best",
        download_type="video",
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error=None,
        entry={"id": "vid1", "huge": "x" * 100000},
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
    )
    info.subtitle_files = [{"filename": "a.srt", "size": 10}]
    public = info.to_public_dict()
    assert "entry" not in public
    assert "subtitle_files" not in public
    # Client-facing fields are still present.
    assert public["url"] == "https://example.com/watch?v=1"
    assert public["title"] == "Test Video"
    assert public["status"] == "pending"


def test_download_info_to_public_dict_excludes_video_password():
    # video_password is a secret: it must never reach the browser, whether via
    # Socket.IO broadcasts or the /history endpoint.
    info = DownloadInfo(
        id="vid1",
        title="Test Video",
        url="https://example.com/watch?v=1",
        quality="best",
        download_type="video",
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error=None,
        entry=None,
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
        video_password="s3cret pw",
    )
    public = info.to_public_dict()
    assert "video_password" not in public
    # Catch it leaking under any other key too, not just "video_password".
    assert "s3cret pw" not in json.dumps(public, default=str)


def test_download_info_to_record_excludes_video_password():
    # video_password must never be persisted to disk in plaintext.
    info = DownloadInfo(
        id="vid1",
        title="Test Video",
        url="https://example.com/watch?v=1",
        quality="best",
        download_type="video",
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error=None,
        entry=None,
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
        video_password="s3cret pw",
    )
    record = _download_info_to_record(info, include_entry=True)
    assert "video_password" not in record
    # Catch it leaking under any other key too, not just "video_password".
    assert "s3cret pw" not in json.dumps(record, default=str)


def test_download_info_from_record_defaults_video_password_to_none():
    info = DownloadInfo(
        id="vid1",
        title="Test Video",
        url="https://example.com/watch?v=1",
        quality="best",
        download_type="video",
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error=None,
        entry=None,
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
        video_password="s3cret pw",
    )
    record = _download_info_to_record(info, include_entry=True)
    restored = _download_info_from_record(record)
    assert restored.video_password is None


def _make_download(dq_env, *, download_type="video", status="downloading", filename=None):
    info = DownloadInfo(
        id="id1",
        title="t",
        url="http://example.com/v",
        quality="best",
        download_type=download_type,
        codec="auto",
        format="any",
        folder="",
        custom_name_prefix="",
        error=None,
        entry=None,
        playlist_item_limit=0,
        split_by_chapters=False,
        chapter_template="",
    )
    info.status = status
    info.filename = filename
    info.size = 123 if filename else None
    return Download(
        dq_env.DOWNLOAD_DIR, dq_env.TEMP_DIR, "best", "any", {}, info
    )


def test_download_close_releases_status_queue(dq_env):
    download = _make_download(dq_env)
    status_queue = MagicMock()
    proc = MagicMock()
    download.status_queue = status_queue
    download.proc = proc

    download.close()

    proc.close.assert_called_once()
    assert download.status_queue is None


def test_download_close_releases_status_queue_without_process(dq_env):
    download = _make_download(dq_env)
    download.status_queue = MagicMock()

    download.close()

    assert download.status_queue is None


def test_download_close_releases_status_queue_when_process_close_fails(dq_env):
    download = _make_download(dq_env)
    download.status_queue = MagicMock()
    download.proc = MagicMock()
    download.proc.close.side_effect = RuntimeError('close failed')

    with pytest.raises(RuntimeError, match='close failed'):
        download.close()

    assert download.status_queue is None


@pytest.mark.asyncio
async def test_post_download_cleanup_clears_filename_on_error(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    download = _make_download(dq_env, status="downloading", filename="../tmp/partial.mp4")
    await dq.queue.put(download)

    await dq._post_download_cleanup(download)

    assert download.info.status == "error"
    assert download.info.filename is None
    assert download.info.size is None


@pytest.mark.asyncio
async def test_post_download_cleanup_keeps_captured_subtitles_on_error(dq_env):
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    download = _make_download(dq_env, download_type="captions", status="downloading", filename="en.srt")
    download.info.subtitle_files = [{"filename": "en.srt", "size": 42}]
    await dq.queue.put(download)

    await dq._post_download_cleanup(download)

    assert download.info.status == "error"
    assert download.info.filename == "en.srt"


@pytest.mark.asyncio
async def test_clear_skips_deletion_outside_download_directory(dq_env):
    notifier = AsyncMock()
    dq_env.DELETE_FILE_ON_TRASHCAN = 'true'
    dq = DownloadQueue(dq_env, notifier)

    outside_dir = tempfile.mkdtemp()
    outside_file = os.path.join(outside_dir, "outside.txt")
    with open(outside_file, "w") as f:
        f.write("do not delete me")

    # A crafted/legacy relative filename that escapes DOWNLOAD_DIR via '..'.
    escaping_filename = os.path.relpath(outside_file, dq_env.DOWNLOAD_DIR)
    download = _make_download(dq_env, status="finished", filename=escaping_filename)
    await dq.done.put(download)

    await dq.clear([download.info.url])

    assert os.path.exists(outside_file)
    assert not dq.done.exists(download.info.url)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode, delete_files, expect_deleted",
    [
        ("false", False, False),
        ("false", True, False),
        ("true", False, True),
        ("true", True, True),
        ("ask", False, False),
        ("ask", True, True),
    ],
)
async def test_clear_respects_mode_and_delete_files_flag(dq_env, mode, delete_files, expect_deleted):
    notifier = AsyncMock()
    dq_env.DELETE_FILE_ON_TRASHCAN = mode
    dq = DownloadQueue(dq_env, notifier)

    filename = "keepme.mp4"
    file_path = os.path.join(dq_env.DOWNLOAD_DIR, filename)
    with open(file_path, "w") as f:
        f.write("data")

    download = _make_download(dq_env, status="finished", filename=filename)
    await dq.done.put(download)

    await dq.clear([download.info.url], delete_files=delete_files)

    assert os.path.exists(file_path) != expect_deleted
    assert not dq.done.exists(download.info.url)


@pytest.mark.asyncio
async def test_clear_in_ask_mode_without_delete_files_kwarg_keeps_file(dq_env):
    """Auto-clear and retry call clear() with no kwarg; in 'ask' mode there's
    nobody to ask, so the default must keep the file."""
    notifier = AsyncMock()
    dq_env.DELETE_FILE_ON_TRASHCAN = 'ask'
    dq = DownloadQueue(dq_env, notifier)

    filename = "keepme-auto.mp4"
    file_path = os.path.join(dq_env.DOWNLOAD_DIR, filename)
    with open(file_path, "w") as f:
        f.write("data")

    download = _make_download(dq_env, status="finished", filename=filename)
    await dq.done.put(download)

    await dq.clear([download.info.url])

    assert os.path.exists(file_path)
    assert not dq.done.exists(download.info.url)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["extraction", "url_guard"])
async def test_add_failure_record_keeps_the_options_retry_needs(dq_env, failure):
    # The failed row is what Retry re-submits; it used to be built without
    # these three, so a retry after a transient error silently dropped
    # SponsorBlock, wrote a cover the user turned off, and lost the password.
    dq = DownloadQueue(dq_env, AsyncMock())
    url = "https://example.com/watch?v=1" if failure == "extraction" else "http://127.0.0.1/x"

    def boom(self, *_args, **_kwargs):
        raise yt_dlp.utils.DownloadError("transient")

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", boom):
        res = await dq.add(
            url,
            DownloadOptions(
                download_type="audio",
                format="mp3",
                folder=None,
                sponsorblock=True,
                audio_tags="none",
                video_password="pw",
            ),
        )

    assert res["status"] == "error"
    info = dq.done.get(url).info
    assert info.sponsorblock is True
    assert info.audio_tags == "none"
    assert info.video_password == "pw"


@pytest.mark.asyncio
async def test_download_that_fails_to_start_becomes_a_failed_row(dq_env):
    # A start failure used to escape __start_download before the cleanup ran,
    # leaving the row at 'preparing' in the queue forever.
    notifier = AsyncMock()
    dq = DownloadQueue(dq_env, notifier)
    url = "https://example.com/watch?v=1"
    info = DownloadInfo(
        id="vid1", title="Test Video", url=url, quality="best", download_type="video",
        codec="auto", format="any", folder="", custom_name_prefix="", error=None, entry=None,
        playlist_item_limit=0, split_by_chapters=False, chapter_template="",
    )
    download = Download(dq_env.DOWNLOAD_DIR, dq_env.TEMP_DIR, "best", "any", {}, info)
    await dq.queue.put(download)

    with patch.object(Download, "start", new=AsyncMock(side_effect=OSError("Resource temporarily unavailable"))):
        await dq._DownloadQueue__start_download(download)

    assert not dq.queue.exists(url)
    failed = dq.done.get(url).info
    assert failed.status == "error"
    assert "Resource temporarily unavailable" in failed.msg


@pytest.mark.asyncio
async def test_a_worker_left_running_by_a_failed_start_is_stopped(dq_env):
    dq = DownloadQueue(dq_env, AsyncMock())
    url = "https://example.com/watch?v=1"
    info = DownloadInfo(
        id="vid1", title="Test Video", url=url, quality="best", download_type="video",
        codec="auto", format="any", folder="", custom_name_prefix="", error=None, entry=None,
        playlist_item_limit=0, split_by_chapters=False, chapter_template="",
    )
    download = Download(dq_env.DOWNLOAD_DIR, dq_env.TEMP_DIR, "best", "any", {}, info)
    await dq.queue.put(download)

    with patch.object(Download, "start", new=AsyncMock(side_effect=RuntimeError("notify failed"))), \
            patch.object(Download, "_kill_if_alive") as kill:
        await dq._DownloadQueue__start_download(download)

    kill.assert_called_once()
    assert dq.done.get(url).info.status == "error"


class _Processes:
    """Stands in for multiprocessing: each download process reports, then ends with an exit code."""

    def __init__(self, *runs):
        self.runs = list(runs)
        self.started = 0

    def Pipe(self, duplex):
        reader, self.reports = multiprocessing.Pipe(duplex=duplex)
        return reader, self.reports

    def Lock(self):
        return threading.Lock()

    def Process(self, target):
        return self

    def start(self):
        self.started += 1
        reports, self.exitcode = self.runs.pop(0)
        for report in reports:
            self.reports.send(report)

    def join(self, timeout=None):
        pass

    def is_alive(self):
        return False

    def close(self):
        pass


_DONE = ([{"status": "finished"}], 0)
_KILLED = ([{"status": "postprocessing"}], -9)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("runs", "tries", "status", "message"),
    [
        ([_DONE], 1, "finished", ""),
        ([_KILLED, _DONE], 2, "finished", ""),
        ([_KILLED, _KILLED], 2, "error", "stopped unexpectedly"),
        ([([], 1), ([], 1)], 2, "error", "exit code 1"),
        # yt-dlp said what is wrong: trying again is for the user to decide.
        ([([{"status": "error", "msg": "Private video"}], 0)], 1, "error", "Private video"),
    ],
)
async def test_a_process_that_dies_silently_is_tried_once_more(dq_env, runs, tries, status, message):
    dq = DownloadQueue(dq_env, AsyncMock())
    download = _make_download(dq_env, status="queued")
    await dq.queue.put(download)
    processes = _Processes(*runs)
    with patch.object(ytdl, "_MP_CTX", processes):
        await dq._DownloadQueue__start_download(download)
    info = dq.done.get(download.info.url).info
    assert (processes.started, info.status) == (tries, status)
    assert message in (info.msg or "")


def test_completed_record_with_a_format_no_longer_offered_still_loads(dq_env):
    # Loading built a full Download per completed record, which runs the
    # format mapping; one record with a retired format raised and stopped
    # the server from starting at all.
    rec = {
        "id": "x", "title": "t", "url": "https://example.com/x", "quality": "best",
        "download_type": "video", "codec": "auto", "format": "webm", "folder": "",
        "custom_name_prefix": "", "status": "finished", "timestamp": 1,
    }
    with open(os.path.join(dq_env.STATE_DIR, "completed.json"), "w") as f:
        json.dump({"schema_version": 2, "kind": "persistent_queue:completed",
                   "items": [{"key": rec["url"], "info": rec}]}, f)

    dq = DownloadQueue(dq_env, AsyncMock())

    assert dq.done.get("https://example.com/x").info.format == "webm"


@pytest.mark.asyncio
async def test_cancel_during_a_playlist_add_survives_another_add_starting(dq_env):
    # Canceling an item while its playlist is still being added keeps it out
    # of that playlist. Any other add starting meanwhile used to clear the
    # record of that cancel, and the playlist then queued the item anyway.
    import threading

    dq = DownloadQueue(dq_env, AsyncMock())
    playlist_url = "https://example.com/playlist"
    canceled = "https://example.com/watch?v=1"
    kept = "https://example.com/watch?v=2"
    other = "https://example.com/watch?v=other"
    release = threading.Event()

    def fake_extract(self, url, *_args, **_kwargs):
        if url == playlist_url:
            release.wait(5)
            return {"_type": "playlist", "id": "PL1", "title": "List", "entries": [
                {"_type": "url", "id": "1", "title": "One", "url": canceled, "webpage_url": canceled},
                {"_type": "url", "id": "2", "title": "Two", "url": kept, "webpage_url": kept},
            ]}
        return {"_type": "video", "id": url[-5:], "title": "T", "url": url, "webpage_url": url}

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        playlist_add = asyncio.create_task(dq.add(playlist_url, DownloadOptions(auto_start=False)))
        await asyncio.sleep(0.1)
        await dq.cancel([canceled])
        await dq.add(other, DownloadOptions(auto_start=False))
        release.set()
        await playlist_add

    assert dq.pending.exists(other)
    assert dq.pending.exists(kept)
    assert not dq.pending.exists(canceled)


@pytest.mark.asyncio
async def test_cancel_outside_any_add_does_not_block_a_later_add(dq_env):
    dq = DownloadQueue(dq_env, AsyncMock())
    url = "https://example.com/watch?v=1"

    def fake_extract(self, extracted_url, *_args, **_kwargs):
        return {"_type": "video", "id": "1", "title": "T", "url": extracted_url, "webpage_url": extracted_url}

    with patch.object(DownloadQueue, "_DownloadQueue__extract_info", fake_extract):
        await dq.add(url, DownloadOptions(auto_start=False))
        await dq.cancel([url])
        assert not dq.pending.exists(url)
        await dq.add_entry({"_type": "video", "id": "1", "title": "T", "url": url, "webpage_url": url},
                           DownloadOptions(auto_start=False))

    assert dq.pending.exists(url)


def test_every_download_info_field_has_a_default_for_old_records():
    # A field missing from _DOWNLOAD_INFO_DEFAULTS is simply absent on records
    # written before it existed, and reading it then raises AttributeError.
    from ytdl import _DOWNLOAD_INFO_DEFAULTS

    always_stored = {"id", "title", "url", "quality", "download_type", "format", "timestamp",
                     "ytdl_options_presets"}
    info = DownloadInfo(id="i", title="t", url="u", quality="best", download_type="video", codec="auto",
                        format="any", folder="", custom_name_prefix="", error=None, entry=None,
                        playlist_item_limit=0, split_by_chapters=False, chapter_template="")
    missing = set(info.__dict__) - set(_DOWNLOAD_INFO_DEFAULTS) - always_stored
    assert not missing, f"add defaults for {sorted(missing)} to _DOWNLOAD_INFO_DEFAULTS"


def test_record_from_an_old_version_gets_every_default():
    from ytdl import _DOWNLOAD_INFO_DEFAULTS

    info = _download_info_from_record({"id": "i", "title": "t", "url": "u", "quality": "best",
                                       "download_type": "video", "format": "any", "timestamp": 1})
    for name, default in _DOWNLOAD_INFO_DEFAULTS.items():
        assert getattr(info, name) == default, name
    info.subtitle_files.append("x")
    assert _DOWNLOAD_INFO_DEFAULTS["subtitle_files"] == []


# #1144: every YoutubeDL the main process builds must be closed, or its
# connection pool leaks two sockets per add until the process runs out of file
# descriptors. These use a real YoutubeDL with only the network call stubbed,
# since what they check is YoutubeDL's own close().


def _spy_on_close():
    """Patch YoutubeDL.close to record each instance closed, then really close it."""
    real_close = yt_dlp.YoutubeDL.close
    closed = []

    def close(self):
        closed.append(self)
        return real_close(self)

    return patch.object(yt_dlp.YoutubeDL, "close", close), closed


@pytest.mark.asyncio
async def test_extraction_closes_its_youtubedl(dq_env):
    def extract_info(self, url, download=False):
        self._request_director  # open the connection pool, as a real request does
        return {"_type": "video", "id": url[-1], "title": "Clip", "url": url, "webpage_url": url}

    patcher, closed = _spy_on_close()
    dq = DownloadQueue(dq_env, AsyncMock())
    with patcher, patch.object(yt_dlp.YoutubeDL, "extract_info", extract_info):
        for url in ("https://example.com/watch?v=1", "https://example.com/watch?v=2"):
            result = await dq.add(url, DownloadOptions(auto_start=False))
            assert result["status"] == "ok"

    assert len(closed) == 2
    assert all("_request_director" not in ydl.__dict__ for ydl in closed)


@pytest.mark.asyncio
async def test_failed_extraction_still_closes_its_youtubedl(dq_env):
    def extract_info(self, url, download=False):
        raise yt_dlp.utils.DownloadError("Video unavailable")

    patcher, closed = _spy_on_close()
    dq = DownloadQueue(dq_env, AsyncMock())
    with patcher, patch.object(yt_dlp.YoutubeDL, "extract_info", extract_info):
        result = await dq.add("https://example.com/watch?v=gone", DownloadOptions(auto_start=False))

    assert result["status"] == "error"
    assert len(closed) == 1


@pytest.mark.asyncio
async def test_closing_the_extractor_leaves_the_cookies_file_alone(dq_env):
    """close() would write the cookie jar back to cookiefile, in place, on every
    add and from concurrent extractions. The main process never wrote it before
    the fix and must not start."""
    cookiefile = os.path.join(dq_env.STATE_DIR, "cookies.txt")
    original = (
        "# Netscape HTTP Cookie File\n"
        ".example.com\tTRUE\t/\tTRUE\t2147483647\tSID\tsecret\n"
    )
    with open(cookiefile, "w") as f:
        f.write(original)
    dq_env.YTDL_OPTIONS = {"cookiefile": cookiefile}

    def extract_info(self, url, download=False):
        self.cookiejar  # load the jar, as a real extraction does
        return {"_type": "video", "id": "1", "title": "Clip", "url": url, "webpage_url": url}

    patcher, closed = _spy_on_close()
    dq = DownloadQueue(dq_env, AsyncMock())
    with patcher, patch.object(yt_dlp.YoutubeDL, "extract_info", extract_info):
        result = await dq.add("https://example.com/watch?v=1", DownloadOptions(auto_start=False))

    assert result["status"] == "ok"
    assert len(closed) == 1
    with open(cookiefile) as f:
        assert f.read() == original
    # Only the closed instance's params lost cookiefile, not the configuration.
    assert dq_env.YTDL_OPTIONS == {"cookiefile": cookiefile}


# The subscription and Browse scan (extract_flat_playlist) closes its YoutubeDL
# the same way: without writing the cookies file back, which raised after a
# successful scan when the file was read-only, and only once the lazy playlist
# has been read, since reading it afterwards opened a pool nothing closed.


def _flat_playlist_extract_info(self, url, download=False):
    self.cookiejar  # load the jar, as a real extraction does

    def lazy_entries():
        self._request_director  # fetching a further page opens the pool
        yield {"_type": "url", "id": "v1", "title": "One", "duration": 1,
               "url": "https://example.com/v1", "webpage_url": "https://example.com/v1"}

    return {"_type": "playlist", "id": "PL1", "entries": lazy_entries()}


def test_flat_playlist_scan_with_a_read_only_cookies_file(dq_env):
    cookiefile = os.path.join(dq_env.STATE_DIR, "cookies.txt")
    original = (
        "# Netscape HTTP Cookie File\n"
        ".example.com\tTRUE\t/\tTRUE\t2147483647\tSID\tsecret\n"
    )
    with open(cookiefile, "w") as f:
        f.write(original)
    os.chmod(cookiefile, 0o444)  # a :ro mount; root ignores this, the content check does not
    dq_env.YTDL_OPTIONS = {"cookiefile": cookiefile}

    patcher, closed = _spy_on_close()
    try:
        with patcher, patch.object(yt_dlp.YoutubeDL, "extract_info", _flat_playlist_extract_info):
            info, entries = feeds.extract_flat_playlist(
                dq_env, "https://example.com/playlist?list=PL1", 5)
    finally:
        os.chmod(cookiefile, 0o644)

    assert [e["id"] for e in entries] == ["v1"]
    assert len(closed) == 1
    with open(cookiefile) as f:
        assert f.read() == original
    assert dq_env.YTDL_OPTIONS == {"cookiefile": cookiefile}


def test_flat_playlist_scan_reads_the_lazy_playlist_before_closing(dq_env):
    patcher, closed = _spy_on_close()
    with patcher, patch.object(yt_dlp.YoutubeDL, "extract_info", _flat_playlist_extract_info):
        info, entries = feeds.extract_flat_playlist(
            dq_env, "https://example.com/playlist?list=PL1", 5)

    assert [e["id"] for e in entries] == ["v1"]
    assert len(closed) == 1
    assert "_request_director" not in closed[0].__dict__
