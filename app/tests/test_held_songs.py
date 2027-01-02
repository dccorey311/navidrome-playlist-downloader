"""A song that beets' script held back is a failed download with its reason, not a finished one."""

from __future__ import annotations

import json
import time
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from held_songs import held_songs
from tests.test_download_queue import dq_env  # noqa: F401
from download_process import Download
from download_info import DownloadInfo
from ytdl import DownloadQueue

URL = "https://www.youtube.com/watch?v=video00000"
REASON = "It is in your library already: Ana/Singles/Ana - Song.mp3"


@pytest.fixture
def env(dq_env):  # noqa: F811
    dq_env.YTDL_OPTIONS = {}
    return dq_env


def hold(env, file="Ana - Song.mp3", kept_as=None, at=None) -> None:
    folder = Path(env.DOWNLOAD_DIR, ".held")
    folder.mkdir(exist_ok=True)
    note = {"file": file, "kept_as": kept_as or file, "reason": REASON, "time": at or time.time() + 1}
    (folder / f"{note['kept_as']}.json").write_text(json.dumps(note), "utf-8")


async def finished(queue, number=1, file="Ana - Song.mp3") -> DownloadInfo:
    info = DownloadInfo(
        id=f"video00000{number}", title="Ana - Song", url=f"{URL}{number}", quality="best", download_type="audio",
        codec="auto", format="mp3", folder="", custom_name_prefix="", error=None, entry=None,
        playlist_item_limit=0, split_by_chapters=False, chapter_template="")
    info.status, info.filename, info.size = "finished", file, 5
    await queue.done.put(Download.record(info))
    return info


async def test_the_reason_reaches_the_page_and_outlives_a_restart(env):
    queue = DownloadQueue(env, AsyncMock())
    info, other = await finished(queue), await finished(queue, 2, "Ben - Other.mp3")
    hold(env)
    await queue.note_held_songs()
    assert (info.status, info.msg, info.filename) == ("error", f"Held back: {REASON}", None)
    queue.notifier.completed.assert_awaited_once_with(info)
    assert other.status == "finished"
    await queue.note_held_songs()
    queue.notifier.completed.assert_awaited_once()
    again = DownloadQueue(env, AsyncMock())
    await again.note_held_songs()
    assert again.done.get(info.url).info.msg == f"Held back: {REASON}"
    assert not again.notifier.completed.called
    assert "held_as" not in info.to_public_dict()


async def test_a_song_that_is_held_again_under_the_same_name_is_noticed_again(env):
    """Somebody emptied .held and tried the download once more."""
    queue = DownloadQueue(env, AsyncMock())
    await finished(queue)
    hold(env)
    await queue.note_held_songs()
    again = await finished(queue)
    hold(env, at=time.time() + 2)
    await queue.note_held_songs()
    assert again.status == "error"


async def test_only_the_latest_download_of_that_name_is_meant(env):
    queue = DownloadQueue(env, AsyncMock())
    first, second = await finished(queue, 1), await finished(queue, 2)
    second.timestamp = first.timestamp + 1
    hold(env)
    await queue.note_held_songs()
    assert (first.status, second.status) == ("finished", "error")
    again = DownloadQueue(env, AsyncMock())
    await again.note_held_songs()
    assert again.done.get(first.url).info.status == "finished"


async def test_an_old_note_says_nothing_about_a_new_download(env):
    queue = DownloadQueue(env, AsyncMock())
    info = await finished(queue)
    hold(env, at=time.time() - 3600)
    await queue.note_held_songs()
    assert info.status == "finished"


def test_unreadable_notes_are_left_out(env):
    assert held_songs(env.DOWNLOAD_DIR) == []
    hold(env)
    folder = Path(env.DOWNLOAD_DIR, ".held")
    for name, text in {"a.json": "{", "b.json": "[]", "c.json": '{"file": 1}', ".d.json": "{}", "e.mp3": ""}.items():
        (folder / name).write_text(text)
    assert [song.file for song in held_songs(env.DOWNLOAD_DIR)] == ["Ana - Song.mp3"]
