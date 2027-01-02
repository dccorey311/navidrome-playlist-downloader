"""Whole downloads through yt-dlp and ffmpeg, from a web server on this machine.

The only stand-in is the site: a small extractor describes "videos" whose audio
comes from a local server. Needs ffmpeg and the fork start method, as in the
image and in CI.
"""

from __future__ import annotations

import asyncio
import functools
import http.server
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from yt_dlp.extractor.common import InfoExtractor

from naming import NameClaims
from download_process import Download
from ytdl import DownloadQueue

pytestmark = pytest.mark.skipif(
    not sys.platform.startswith("linux") or not shutil.which("ffmpeg") or not shutil.which("ffprobe"),
    reason="needs Linux with ffmpeg and ffprobe",
)

SECONDS = 4
VIDEOS = {
    "aaaaaaaaaaa": {"title": "Daft Punk - One More Time (Official Video)", "channel": "Uploader"},
    "bbbbbbbbbbb": {"title": "Daft Punk - One More Time", "channel": "Daft Punk"},
    "ccccccccccc": {"title": "x", "track": "Get Lucky", "artists": ["Daft Punk", "Pharrell Williams"],
                    "album": "Random Access Memories", "channel": "Daft Punk - Topic"},
    "ddddddddddd": {"title": "AC/DC - Back In Black", "channel": "acdcVEVO"},
    "eeeeeeeeeee": {"title": "Rain", "channel": "Rain Sounds"},
}
# A song without an album is refused, so all of these have one.
VIDEOS = {video_id: {"album": "Album", **video} for video_id, video in VIDEOS.items()}
# What must never reach the download folder, and why.
WRONG = {
    "fffffffffff": ({"title": "Ana - Song", "channel": "Ana"}, "album"),
    "ggggggggggg": ({"title": "Ana - Song", "channel": "Ana", "album": "A", "cover": "wide.jpg"}, "square"),
    "hhhhhhhhhhh": ({"title": "Ana - Song", "channel": "Ana", "album": "A", "cover": "gone.jpg"}, "cover"),
    "iiiiiiiiiii": ({"title": "Ana - Song", "channel": "Ana", "album": "A", "duration": 9}, "long"),
}


class SiteIE(InfoExtractor):
    _VALID_URL = r"https?://127\.0\.0\.1:(?P<port>\d+)/watch\?v=(?P<id>\w+)"

    def _real_extract(self, url):
        port, video_id = self._match_valid_url(url).group("port", "id")
        base = f"http://127.0.0.1:{port}"
        video = dict(VIDEOS[video_id] if video_id in VIDEOS else WRONG[video_id][0])
        cover = video.pop("cover", "cover.jpg")
        return {
            "id": video_id, "duration": SECONDS, **video, "webpage_url": f"https://www.youtube.com/watch?v={video_id}",
            "description": "More: https://www.youtube.com/watch?v=zzzzzzzzzzz",
            "formats": [{"format_id": "a", "url": f"{base}/audio.webm", "vcodec": "none", "acodec": "opus",
                         "ext": "webm"}],
            "thumbnails": [{"url": f"{base}/{cover}", "width": 300, "height": 300}],
        }


class QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *_args):
        pass


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp("site")
    ffmpeg = ["ffmpeg", "-v", "error", "-y"]
    subprocess.run([*ffmpeg, "-f", "lavfi", "-i", f"sine=duration={SECONDS}", "-c:a", "libopus",
                    str(root / "audio.webm")], check=True)
    for name, size in (("cover.jpg", "300x300"), ("wide.jpg", "1280x720")):
        subprocess.run([*ffmpeg, "-f", "lavfi", "-i", f"color=red:size={size}", "-frames:v", "1",
                        str(root / name)], check=True)
    server = http.server.ThreadingHTTPServer(
        ("127.0.0.1", 0), functools.partial(QuietHandler, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()


@pytest.fixture
def cfg(tmp_path):
    songs = tmp_path / "downloads"
    (songs / ".metube").mkdir(parents=True)
    config = MagicMock()
    config.STATE_DIR = str(songs / ".metube")
    config.DOWNLOAD_DIR = config.AUDIO_DOWNLOAD_DIR = config.TEMP_DIR = str(songs)
    config.MAX_CONCURRENT_DOWNLOADS = 4
    config.ALLOW_PRIVATE_ADDRESSES = True
    config.YTDL_OPTIONS = {}
    config.DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT = 0
    config.CLEAR_COMPLETED_AFTER = 0
    config.DELETE_FILE_ON_TRASHCAN = "false"
    yield config


async def download(cfg, site, *ids, feed=None, clip=(), fails=False, wanted=None):
    """Queue *ids* (as one playlist or channel, given *feed*) and wait for all of them."""
    make = Download._make_youtube_dl

    def with_site(self, params):
        ydl = make(self, params)
        extractor = SiteIE()
        extractor.set_downloader(ydl)
        ydl._ies = {SiteIE.ie_key(): SiteIE, **ydl._ies}
        ydl._ies_instances[SiteIE.ie_key()] = extractor
        return ydl

    def extract(_self, url, *_args):
        if feed is not None and url.endswith("/list"):
            return {"_type": "playlist", **feed, "entries": [flat(f"{site}/watch?v={i}") for i in ids]}
        return flat(url)

    def flat(url):
        return {"_type": "video", "id": url[-11:], "title": "?", "url": url, "webpage_url": url}

    dq = DownloadQueue(cfg, AsyncMock())
    with patch.object(Download, "_make_youtube_dl", with_site), \
            patch.object(DownloadQueue, "_DownloadQueue__extract_info", extract):
        if feed is not None:
            await dq.add_music(f"{site}/list")
        else:
            for n, i in enumerate(ids):
                await dq.add_music(f"{site}/watch?v={i}" if n == ids.index(i) else f"{site}/watch?v={i}&n={i}",
                                   *clip, **({"wanted": wanted} if wanted else {}))
        for _ in range(1200):
            # A download leaves the queue a moment before it is among the done.
            if dq.queue.empty() and dq.notifier.completed.await_count == len(ids):
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError("timed out")
    infos = [d.info for _, d in dq.done.items()]
    assert fails or [i.msg for i in infos if i.status != "finished"] == []
    dq.close()
    return infos


def songs(cfg):
    return sorted(name for name in os.listdir(cfg.DOWNLOAD_DIR) if name != ".metube")


def probe(cfg, name):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_format", "-show_streams", "-of", "json",
                          os.path.join(cfg.DOWNLOAD_DIR, name)], check=True, capture_output=True).stdout
    data = json.loads(out)
    tags = {k.lower(): v for k, v in data["format"]["tags"].items()}
    streams = {s["codec_type"]: s for s in data["streams"]}
    return float(data["format"]["duration"]), tags, streams


async def test_songs_are_whole_tagged_mp3s_with_a_cover(cfg, site):
    infos = await download(cfg, site, "aaaaaaaaaaa", "ccccccccccc", "ddddddddddd", "eeeeeeeeeee")
    names = songs(cfg)
    assert [n for n in names if "Black" not in n] == [
        "Daft Punk - Get Lucky.mp3", "Daft Punk - One More Time.mp3", "Rain Sounds - Rain.mp3"]
    acdc = next(n for n in names if "Black" in n)
    assert acdc.startswith("AC") and acdc.endswith("DC - Back In Black.mp3")
    assert sorted(i.filename for i in infos) == names and all(i.size for i in infos)

    for name, artist, title in (
        ("Daft Punk - One More Time.mp3", "Daft Punk", "One More Time"),
        ("Daft Punk - Get Lucky.mp3", "Daft Punk, Pharrell Williams", "Get Lucky"),
        (acdc, "AC/DC", "Back In Black"),
        ("Rain Sounds - Rain.mp3", "Rain Sounds", "Rain"),
    ):
        duration, tags, streams = probe(cfg, name)
        assert abs(duration - SECONDS) < 0.3
        assert (tags["artist"], tags["title"]) == (artist, title)
        assert streams["audio"]["codec_name"] == "mp3"
        assert streams["video"]["disposition"]["attached_pic"] == 1


async def test_two_videos_with_one_name_both_download_at_the_same_moment(cfg, site):
    await download(cfg, site, "aaaaaaaaaaa", "bbbbbbbbbbb")
    names = songs(cfg)
    assert len(names) == 2 and "Daft Punk - One More Time.mp3" in names
    assert (set(names) - {"Daft Punk - One More Time.mp3"}) <= {
        "Daft Punk - One More Time [aaaaaaaaaaa].mp3", "Daft Punk - One More Time [bbbbbbbbbbb].mp3"}


async def test_a_later_video_with_the_same_name_leaves_the_first_file_alone(cfg, site):
    await download(cfg, site, "aaaaaaaaaaa")
    path = os.path.join(cfg.DOWNLOAD_DIR, "Daft Punk - One More Time.mp3")
    before = os.stat(path)
    await download(cfg, site, "bbbbbbbbbbb")
    assert songs(cfg) == ["Daft Punk - One More Time [bbbbbbbbbbb].mp3", "Daft Punk - One More Time.mp3"]
    assert (os.stat(path).st_ino, os.stat(path).st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


async def test_the_same_video_gives_one_file_at_once_and_later(cfg, site):
    infos = await download(cfg, site, "aaaaaaaaaaa", "aaaaaaaaaaa")
    assert len(infos) == 2 and songs(cfg) == ["Daft Punk - One More Time.mp3"]
    again = await download(cfg, site, "aaaaaaaaaaa")
    assert songs(cfg) == ["Daft Punk - One More Time.mp3"]
    assert again[-1].filename == "Daft Punk - One More Time.mp3" and again[-1].size


async def test_a_part_of_a_song_and_the_whole_song_leave_each_other_alone(cfg, site):
    part, = await download(cfg, site, "aaaaaaaaaaa", clip=(1, 3))
    assert songs(cfg) == [part.filename] == ["Daft Punk - One More Time.mp3"]
    duration, tags, streams = probe(cfg, part.filename)
    assert abs(duration - 2) < 0.3 and abs(part.duration - 2) < 0.3
    assert (tags["artist"], tags["title"], tags["clip"]) == ("Daft Punk", "One More Time", "1-3")
    assert streams["audio"]["codec_name"] == "mp3" and "video" in streams

    whole, = await download(cfg, site, "aaaaaaaaaaa")
    assert whole.filename == "Daft Punk - One More Time [aaaaaaaaaaa].mp3"
    assert abs(probe(cfg, whole.filename)[0] - SECONDS) < 0.3
    assert abs(probe(cfg, part.filename)[0] - 2) < 0.3

    # Asking for either again makes no third file.
    await download(cfg, site, "aaaaaaaaaaa", clip=(1, 3))
    await download(cfg, site, "aaaaaaaaaaa")
    assert len(songs(cfg)) == 2

    rest, = await download(cfg, site, "aaaaaaaaaaa", clip=(2.5,))
    assert len(songs(cfg)) == 3 and abs(probe(cfg, rest.filename)[0] - 1.5) < 0.3


@pytest.mark.parametrize("feed", [
    {"id": "PL1", "title": "My Playlist"},
    {"id": "UC1", "channel_id": "UC1", "channel": "A Channel", "title": "A Channel - Videos"},
])
async def test_playlists_and_channels_make_no_subfolder(cfg, site, feed):
    await download(cfg, site, "aaaaaaaaaaa", "ccccccccccc", feed=feed)
    assert songs(cfg) == ["Daft Punk - Get Lucky.mp3", "Daft Punk - One More Time.mp3"]


async def test_a_killed_download_process_is_replaced(cfg, site, tmp_path):
    choose, killed = NameClaims.choose, tmp_path / "killed"

    def killed_once(self, *args, **kwargs):
        name = choose(self, *args, **kwargs)
        if not killed.exists():
            killed.touch()
            os.kill(os.getpid(), signal.SIGKILL)
        return name

    with patch.object(NameClaims, "choose", killed_once):
        await download(cfg, site, "aaaaaaaaaaa")
    assert killed.exists() and songs(cfg) == ["Daft Punk - One More Time.mp3"]


@pytest.mark.parametrize("video_id", WRONG)
async def test_a_song_that_must_not_enter_the_library_leaves_no_trace(cfg, site, video_id):
    info, = await download(cfg, site, video_id, fails=True)
    assert info.status == "error" and info.msg.startswith("Held back: ") and WRONG[video_id][1] in info.msg
    assert info.filename is None and songs(cfg) == []


async def test_a_video_that_is_not_the_wanted_song_is_held_back(cfg, site):
    wanted = {"title": "Get Lucky", "artists": ["Daft Punk"], "duration_ms": SECONDS * 1000}
    info, = await download(cfg, site, "aaaaaaaaaaa", fails=True, wanted=wanted)
    assert "another song or version" in info.msg and songs(cfg) == []
    # The list still has the failed one.
    infos = await download(cfg, site, "ccccccccccc", fails=True, wanted=wanted)
    assert [(i.id, i.status) for i in infos] == [("aaaaaaaaaaa", "error"), ("ccccccccccc", "finished")]
    assert songs(cfg) == ["Daft Punk - Get Lucky.mp3"]


async def test_a_damaged_earlier_download_is_replaced(cfg, site):
    await download(cfg, site, "aaaaaaaaaaa")
    path = os.path.join(cfg.DOWNLOAD_DIR, "Daft Punk - One More Time.mp3")
    size = os.path.getsize(path)
    os.truncate(path, size - 30_000)  # more than the two seconds that may be missing
    await download(cfg, site, "aaaaaaaaaaa")
    assert songs(cfg) == ["Daft Punk - One More Time.mp3"] and os.path.getsize(path) == size
