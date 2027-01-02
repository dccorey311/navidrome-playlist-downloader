"""Every path that starts a download uses the fixed settings and the one folder."""

from __future__ import annotations

import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import main
from download_options import DownloadOptions
from naming import OUTPUT_TEMPLATE
from download_process import Download, WORKING_DIR_NAME
from download_info import DownloadInfo
from ytdl import DownloadQueue

URL = "https://example.com/watch?v=1"


@pytest.fixture
def cfg(tmp_path):
    songs = tmp_path / "downloads"
    state = songs / ".metube"
    state.mkdir(parents=True)
    config = MagicMock()
    config.STATE_DIR = str(state)
    config.DOWNLOAD_DIR = config.AUDIO_DOWNLOAD_DIR = config.TEMP_DIR = str(songs)
    config.MAX_CONCURRENT_DOWNLOADS = 3
    config.ALLOW_PRIVATE_ADDRESSES = False
    config.YTDL_OPTIONS = {}
    config.DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT = 0
    config.CLEAR_COMPLETED_AFTER = 0
    config.DELETE_FILE_ON_TRASHCAN = "false"
    return config


def video(url=URL, **extra):
    return {"_type": "video", "id": url[-1], "title": "Song", "url": url, "webpage_url": url, **extra}


def patched(extract):
    return (
        patch("ytdl.validate_url", return_value=None),
        patch.object(DownloadQueue, "_DownloadQueue__extract_info", lambda self, url, *_a, **_k: extract(url)),
        patch.object(DownloadQueue, "_DownloadQueue__start_download", new=AsyncMock()),
    )


async def run(cfg, extract, action):
    dq = DownloadQueue(cfg, AsyncMock())
    a, b, c = patched(extract)
    with a, b, c:
        result = await action(dq)
    return dq, result


def assert_fixed(download, cfg, clip=None):
    """*clip*: the start and end times, the one thing that isn't fixed."""
    info = download.info
    expected = DownloadOptions.fixed().download_info_fields()
    if clip:
        expected |= {"clip_start": clip[0], "clip_end": clip[1]}
    assert {k: getattr(info, k) for k in expected} == expected
    assert (info.download_type, info.format, info.quality, info.audio_tags) == ("audio", "mp3", "best", "with_cover")
    params = yt_dlp_params(download)
    assert params["format"] == "bestaudio[ext=mp3]/bestaudio/best"
    assert params["writethumbnail"] is True
    assert [p["key"] for p in params["postprocessors"]] == [
        "FFmpegExtractAudio", "FFmpegThumbnailsConvertor", "FFmpegMetadata", "EmbedThumbnail"]
    extract_audio = params["postprocessors"][0]
    assert (extract_audio["preferredcodec"], extract_audio["preferredquality"]) == ("mp3", 0)
    assert ("download_ranges" in params) == bool(clip)
    if clip:
        section, = params["download_ranges"]({}, None)
        assert (section["start_time"], section["end_time"]) == (clip[0] or 0, clip[1] or float("inf"))
    assert params["outtmpl"] == {"default": OUTPUT_TEMPLATE}
    assert params["paths"]["home"] == cfg.DOWNLOAD_DIR
    return params


def yt_dlp_params(download):
    """What the download process hands to yt-dlp."""
    seen = {}

    def fake(params):
        seen.update(params)
        return MagicMock(download=MagicMock(return_value=0))

    download.status_queue = MagicMock()
    with patch.object(download, "_make_youtube_dl", side_effect=fake), patch("download_process.install_socket_guard"), \
            patch("download_process.os.setpgrp", create=True), patch("download_process.signal.signal"), \
            patch("download_process.signal.set_wakeup_fd"):
        download._download()
    download.status_queue = None
    return seen


@pytest.mark.parametrize("body", [
    {"url": URL},
    {"url": URL, "download_type": "video", "folder": "x", "sponsorblock": True},
])
async def test_add_always_uses_the_fixed_settings(cfg, monkeypatch, body):
    async def action(dq):
        monkeypatch.setattr(main, "dqueue", dq)
        request = MagicMock(json=AsyncMock(return_value=body))
        return await main.add(request)

    dq, response = await run(cfg, video, action)
    assert json.loads(response.text)["status"] == "ok"
    assert_fixed(dq.queue.get(URL), cfg)


async def test_a_timestamp_in_the_link_makes_no_clip(cfg, monkeypatch):
    asked = []

    def extract(url):
        asked.append(url)
        return video(url)

    async def action(dq):
        monkeypatch.setattr(main, "dqueue", dq)
        body = {"url": "https://www.youtube.com/watch?v=abc&t=90"}
        return await main.add(MagicMock(json=AsyncMock(return_value=body)))

    dq, _ = await run(cfg, extract, action)
    assert asked == ["https://www.youtube.com/watch?v=abc"]
    assert_fixed(dq.queue.get(asked[0]), cfg)


def old_info(**changes):
    options = DownloadOptions(
        download_type="video", format="mp4", quality="720", folder="Shows", custom_name_prefix="p",
        clip_start=0.0, clip_end=66.0, sponsorblock=True, split_by_chapters=True, audio_tags="none",
        ytdl_options_presets=["A"], ytdl_options_overrides={"format": "worst"}, playlist_item_limit=2,
    )
    info = DownloadInfo(id="1", title="Song", url=URL, error=None, entry=None, **options.download_info_fields())
    for name, value in changes.items():
        setattr(info, name, value)
    return info


@pytest.mark.parametrize("clip", [(30.0, 66.0), (None, 66.0), (30.0, None)])
async def test_a_part_of_a_song(cfg, clip):
    dq, result = await run(cfg, lambda url: video(url, duration=200), lambda dq: dq.add_music(URL, *clip))
    assert result == {"status": "ok"}
    assert_fixed(dq.queue.get(URL), cfg, clip)


async def test_start_and_end_times_are_for_one_song(cfg):
    playlist = {"_type": "playlist", "id": "L", "title": "Mix", "entries": [video(), video(URL + "2")]}
    dq, result = await run(cfg, lambda _url: playlist, lambda dq: dq.add_music("https://example.com/list", 30))
    assert result["status"] == "error" and "single song" in result["msg"]
    assert dq.queue.empty()


async def test_a_start_after_the_end_of_the_song(cfg):
    dq, result = await run(cfg, lambda url: video(url, duration=200), lambda dq: dq.add_music(URL, 200))
    assert result["status"] == "error" and "3:20" in result["msg"]
    assert dq.queue.empty()


async def test_retry_of_an_old_video_only_keeps_its_times(cfg):
    async def action(dq):
        await dq.done.put(Download.record(old_info(status="error", msg="failed")))
        return await dq.retry(URL)

    dq, result = await run(cfg, video, action)
    assert result["status"] == "ok"
    assert_fixed(dq.queue.get(URL), cfg, (None, 66.0))


async def test_restored_items_use_the_fixed_settings_and_keep_their_status_and_times(cfg):
    before = DownloadQueue(cfg, AsyncMock())
    other = "https://example.com/watch?v=2"
    await before.queue.put(Download.record(old_info(status="queued")))
    await before.pending.put(Download.record(old_info(url=other, clip_end=None)))

    async def action(dq):
        await dq._DownloadQueue__import_queue()
        await dq._DownloadQueue__import_pending()

    dq, _ = await run(cfg, video, action)
    assert dq.queue.get(URL).info.status == "queued"
    assert not dq.pending.exists(URL)
    assert dq.pending.get(other).info.status == "pending"
    assert not dq.queue.exists(other)
    assert_fixed(dq.queue.get(URL), cfg, (None, 66.0))
    assert_fixed(dq.pending.get(other), cfg)


@pytest.mark.parametrize("feed", [
    {"id": "PL1", "title": "My Playlist"},
    {"id": "UC1", "channel_id": "UC1", "channel": "Some Channel", "title": "Some Channel - Videos"},
])
async def test_playlists_and_channels_go_straight_into_the_folder(cfg, feed):
    urls = [f"https://example.com/watch?v={i}" for i in range(3)]
    playlist = {"_type": "playlist", **feed, "entries": [video(u) for u in urls]}

    dq, result = await run(cfg, lambda _url: playlist, lambda dq: dq.add_music("https://example.com/list"))
    assert result["status"] == "ok"
    assert [url for url, _ in dq.queue.items()] == urls
    for url in urls:
        assert_fixed(dq.queue.get(url), cfg)
    assert os.listdir(cfg.DOWNLOAD_DIR) == [".metube"]


async def test_ytdl_options_cannot_change_the_result(cfg):
    cfg.YTDL_OPTIONS = {
        "outtmpl": {"default": "%(uploader)s/%(title)s.%(ext)s"}, "paths": {"home": "/elsewhere"},
        "format": "worst", "writethumbnail": False, "cookiefile": "/state/cookies.txt",
    }
    dq, _ = await run(cfg, video, lambda dq: dq.add_music(URL))
    params = assert_fixed(dq.queue.get(URL), cfg)
    assert params["cookiefile"] == "/state/cookies.txt"


async def test_unfinished_files_are_kept_apart_and_cleaned_up(cfg):
    dq, _ = await run(cfg, video, lambda dq: dq.add_music(URL))
    download = dq.queue.get(URL)
    temp = Path(yt_dlp_params(download)["paths"]["temp"])
    assert temp.parent == Path(cfg.TEMP_DIR) / WORKING_DIR_NAME
    temp.mkdir(parents=True)
    (temp / "Song.webm.part").write_text("half")
    download.close()
    assert os.listdir(cfg.DOWNLOAD_DIR) == [".metube"]


async def test_leftovers_of_a_killed_server_are_removed_at_startup(cfg):
    stale = Path(cfg.TEMP_DIR) / WORKING_DIR_NAME / "old"
    stale.mkdir(parents=True)
    (stale / "Song.webm.part").write_text("half")
    DownloadQueue(cfg, AsyncMock())
    assert os.listdir(cfg.DOWNLOAD_DIR) == [".metube"]


OLD_STATE = {
    "queue": [{"url": URL, "status": "queued"}],
    "pending": [{"url": URL + "2", "status": "pending"}],
    "completed": [
        {"url": URL + "3", "status": "finished", "filename": "Shows/p.Song.mp4", "size": 5,
         "chapter_files": [{"filename": "Shows/c1.mp4", "size": 1}]},
        {"url": URL + "4", "status": "error", "msg": "boom", "clip_end": 66.0,
         "entry": {"playlist_index": "01", "playlist_title": "Mix"}},
    ],
}


async def test_old_state_files_load_and_an_old_subscriptions_file_is_left_alone(cfg):
    """Files as MeTube 4ac327c wrote them, with the fields this app no longer offers."""
    state = Path(cfg.STATE_DIR)
    base = {
        "id": "1", "title": "Song", "quality": "best", "download_type": "video", "codec": "h264",
        "format": "mp4", "folder": "Shows", "custom_name_prefix": "p", "playlist_item_limit": 0,
        "split_by_chapters": True, "sponsorblock": True, "audio_tags": "with_cover", "chapter_template": "x",
        "subtitle_language": "en", "subtitle_mode": "prefer_manual", "ytdl_options_presets": ["A"],
        "ytdl_options_overrides": {}, "timestamp": 1,
    }
    for name, items in OLD_STATE.items():
        (state / f"{name}.json").write_text(json.dumps({
            "schema_version": 2, "kind": f"persistent_queue:{name}",
            "items": [{"key": item["url"], "info": {**base, **item}} for item in items],
        }))
    subscriptions = json.dumps({"schema_version": 2, "kind": "subscriptions", "items": [{"id": "s1"}]})
    (state / "subscriptions.json").write_text(subscriptions)

    async def action(dq):
        await dq._DownloadQueue__import_queue()
        await dq._DownloadQueue__import_pending()

    dq, _ = await run(cfg, video, action)
    assert dq.queue.exists(URL) and dq.pending.exists(URL + "2")
    finished = dq.done.get(URL + "3").info
    assert (finished.status, finished.filename, finished.format) == ("finished", "Shows/p.Song.mp4", "mp4")
    assert dq.done.get(URL + "4").info.entry["playlist_title"] == "Mix"
    assert (state / "subscriptions.json").read_text() == subscriptions
    assert not [name for name in os.listdir(state) if "invalid" in name or "corrupt" in name]


def test_nothing_about_subscriptions_is_left():
    paths = [r.resource.canonical for r in main.app.router.routes() if r.resource is not None]
    assert not [p for p in paths if "subscri" in p or "presets" in p or "formats" in p]
    assert not [k for k in main.Config._DEFAULTS if "SUBSCRI" in k or "OUTPUT_TEMPLATE" in k]
    for source in Path(main.__file__).parent.glob("*.py"):
        text = source.read_text(encoding="utf-8")
        assert "import subscriptions" not in text and "from subscriptions" not in text
        assert "'subscription" not in text or source.name == "confined_ydl.py"  # the protected state file name
