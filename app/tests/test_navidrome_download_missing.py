"""Download missing, the YouTube search for Spotify songs, and Check again."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from navidrome import jobs
from navidrome.jobs import VIDEO_SEARCH_CONCURRENCY
from navidrome.matcher import MatchStatus
from navidrome.providers.base import ProviderError, SourcePlaylist, SourceTrack
from navidrome.providers.youtube import YouTubeRefused, is_refusal, ytdlp_extract
from navidrome.security import login_guard
from navidrome.server import Importer, attach
from navidrome.sessions import SessionStore
from navidrome.video_search import find_videos
from tests.fake_navidrome import FakeNavidrome
from tests.http_client import Http
from tests.test_navidrome_api import FakeProvider, login, make_settings, wait_for_job

SPOTIFY = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
YOUTUBE = "https://www.youtube.com/playlist?list=PLabcdefghijklmnop"


def video(vid: str, title: str, artist: str = "", duration: int = 200, **more: Any) -> dict:
    return {
        "id": vid, "title": title, "channel": artist or "Someone", "duration": duration,
        **({"track": title, "artists": [artist]} if artist else {}), **more,
    }


# What a real search says about each video, without looking it up.
SEARCH_FIELDS = ("id", "title", "channel", "channel_is_verified", "duration")


UNTAGGED: dict[str, Any] = {"track": "", "artists": []}  # YouTube only has the title


class FakeYouTube:
    """Stands in for yt-dlp: search results by query, and the videos themselves."""

    def __init__(self) -> None:
        self.videos: dict[str, dict] = {}
        self.music: dict[str, list[str]] = {}
        self.plain: dict[str, list[str]] = {}
        self.fail: dict[str, Exception] = {}  # by query or video id
        self.calls: list[str] = []
        self.hold: threading.Event | None = None
        self.running = self.most_running = 0
        self._lock = threading.Lock()

    def add(self, query: str, *videos: dict, plain: bool = False) -> None:
        self.videos |= {v["id"]: v for v in videos}
        (self.plain if plain else self.music)[query] = [v["id"] for v in videos]

    def __call__(self, url: str, options: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self.calls.append(url)
            self.running += 1
            self.most_running = max(self.most_running, self.running)
        try:
            if self.hold:
                self.hold.wait(5)
            return self._answer(url)
        finally:
            with self._lock:
                self.running -= 1

    def _answer(self, url: str) -> dict[str, Any]:
        query = parse_qs(urlsplit(url).query)
        if url.startswith("https://www.youtube.com/watch?v="):
            key, answer = query["v"][0], self.videos.get(query["v"][0], {})
        elif url.startswith("ytsearch10:"):
            key = url.removeprefix("ytsearch10:")
            answer = {"entries": [
                {k: v for k, v in self.videos[i].items() if k in SEARCH_FIELDS}
                for i in self.plain.get(key, [])
            ]}
        else:
            assert url.startswith("https://music.youtube.com/search?q=") and url.endswith("#songs")
            key = query["q"][0]
            answer = {"entries": [
                {"id": i, "title": self.videos[i]["title"]} for i in self.music.get(key, [])
            ]}
        if key in self.fail:
            raise self.fail[key]
        return dict(answer)


@pytest.fixture
def youtube() -> FakeYouTube:
    return FakeYouTube()


# --- finding one song -------------------------------------------------------------------

SONG = SourceTrack("Slow Weather", ["Ana Ruiz", "Kite"], "Harbor", 200_000)


async def find(youtube: FakeYouTube, track: SourceTrack = SONG):
    return await find_videos(track, youtube, 0.85)


async def test_a_clear_match_is_found(youtube):
    youtube.add("Ana Ruiz Slow Weather", video("good", "Slow Weather", "Ana Ruiz", album="Harbor"))
    match = await find(youtube)
    assert match.status is MatchStatus.MATCHED
    assert match.choices[0].to_public() == {
        "id": "good", "title": "Slow Weather", "channel": "Ana Ruiz", "duration_s": 200,
        "score": 1.0, "problem": "", "url": "https://www.youtube.com/watch?v=good",
    }
    assert youtube.calls == [
        "https://music.youtube.com/search?q=Ana+Ruiz+Slow+Weather#songs",
        "https://www.youtube.com/watch?v=good",
    ]


async def test_the_query_is_url_encoded(youtube):
    await find(youtube, SourceTrack("Rock & Röll #1", ["AC/DC"]))
    assert "q=AC%2FDC+Rock+%26+R%C3%B6ll+%231#songs" in youtube.calls[0]


def looked_up(youtube: FakeYouTube) -> list[str]:
    return [c.rsplit("=")[-1] for c in youtube.calls if "watch?v=" in c]


async def test_only_the_first_three_results_are_looked_up(youtube):
    youtube.add(
        "Ana Ruiz Slow Weather", *(video(f"v{i}", "Slow Weather", "Ana Ruiz", 210) for i in range(5))
    )
    match = await find(youtube)
    assert looked_up(youtube) == ["v0", "v1", "v2"]
    assert len(match.choices) == 3


async def test_nothing_more_is_looked_up_after_a_clear_match(youtube):
    songs = (video(f"v{i}", "Slow Weather", "Ana Ruiz", album="Harbor") for i in range(3))
    youtube.add("Ana Ruiz Slow Weather", *songs)
    assert (await find(youtube)).status is MatchStatus.MATCHED
    assert looked_up(youtube) == ["v0"]


async def test_the_artists_own_video_is_never_ticked_without_an_album(youtube):
    """It would be "[Unknown Album]" with a widescreen cover, however sure it is the song."""
    youtube.add(
        "Ana Ruiz Slow Weather",
        video("copy", "Ana Ruiz - Slow Weather", "Lyrics Planet"),
        video("own", "Ana Ruiz - Slow Weather (Official Audio)", "Ana Ruiz", channel_is_verified=True),
        plain=True,
    )
    match = await find(youtube)
    assert match.status is MatchStatus.UNCERTAIN and "album" in match.reason
    assert match.choices[0].id == "own" and match.choices[0].problem
    assert looked_up(youtube)[0] == "own"


async def test_the_released_track_beats_the_artists_music_video(youtube):
    """A video has no album and a widescreen cover: "[Unknown Album]" in the library."""
    query = "Ana Ruiz Slow Weather"
    clip = video("clip", "Ana Ruiz - Slow Weather (Official Video)", "Ana Ruiz",
                 channel_is_verified=True, **UNTAGGED)
    youtube.add(query, clip, plain=True)
    youtube.add(query, video("song", "Slow Weather", "Ana Ruiz", album="Harbor"))
    match = await find(youtube)
    assert match.status is MatchStatus.MATCHED and [c.id for c in match.choices] == ["song"]


async def test_a_song_with_an_album_beats_one_without(youtube):
    youtube.add(
        "Ana Ruiz Slow Weather",
        video("clip", "Slow Weather", "Ana Ruiz", channel_is_verified=True),
        video("song", "Slow Weather", "Ana Ruiz", album="Harbor"),
    )
    assert [c.id for c in (await find(youtube)).choices] == ["song"]


async def test_somebody_elses_sped_up_remix_is_never_the_song(youtube):
    """What "Cake By The Ocean" by DNCE was once taken for."""
    track = SourceTrack("Cake By The Ocean", ["DNCE"], None, 219_000)
    remix = video(
        "remix", "Cake By The Ocean (Techno Sped Up)", "SPEDA", 131, album="Cake By The Ocean",
        artists=["SPEDA", "Fast Error404", "DNCE -"],
    )
    for plain in (True, False):
        youtube.add("DNCE Cake By The Ocean", remix, plain=plain)
    assert (await find(youtube, track)).status is MatchStatus.MISSING

    youtube.add("DNCE Cake By The Ocean", remix, video("own", "Cake By The Ocean", "DNCE", 219,
                                                       album="SWAAY"))
    assert [c.id for c in (await find(youtube, track)).choices] == ["own"]


@pytest.mark.parametrize(
    "doubtful",
    [
        video("x", "Ana Ruiz - Slow Weather", "Lyrics Planet"),  # somebody else's upload
        video("x", "Ana Ruiz - Slow Weather (Official Video)", "Ana Ruiz", 215),  # an intro
        video("x", "Ana Ruiz - Slow Weather (Live)", "Ana Ruiz", channel_is_verified=True),
        video("x", "Ana Ruiz - Slow Weather", "Ana Ruiz"),  # anybody can take that name
    ],
)
async def test_a_doubtful_search_result_is_looked_into(youtube, doubtful):
    query = "Ana Ruiz Slow Weather"
    youtube.add(query, doubtful, plain=True)
    youtube.add(query, video("song", "Slow Weather", "Ana Ruiz", album="Harbor"))
    assert [c.id for c in (await find(youtube)).choices] == ["song"]


@pytest.mark.parametrize(
    "wrong",
    [
        video("x", "Slow Weather (Live)", "Ana Ruiz"),
        # The song's name can hide what only the video's title says.
        video("x", "Slow Weather (Live at Harbor Hall)", "Ana Ruiz", track="Slow Weather"),
        video("x", "Slow Weather", "Ana Ruiz", album="Live in Lisbon"),
        video("x", "Slow Weather (Kite Remix)", "Ana Ruiz"),
        video("x", "Slow Weather (Acoustic)", "Ana Ruiz"),
        video("x", "Slow Weather (Instrumental)", "Ana Ruiz"),
        video("x", "Slow Weather", "Tribute Kings"),
        video("x", "Slow Weather", "Karaoke Planet"),
        video("x", "Fast Weather Report", "Ana Ruiz"),
        video("x", "Slow Weather (Super Slowed)", "Ana Ruiz"),
        video("x", "Slow Weather (TEKK SPED UP)", "Ana Ruiz"),
        video("x", "Slow Weather (Made Famous by Ana Ruiz)", "Ana Ruiz"),
        video("x", "Slow Weather (GRAMMYs on CBS)", "Ana Ruiz"),
        video("x", "Slow Weather | Glastonbury 2019", "Ana Ruiz"),
        video("x", "Slow Weather ft. Kite (Ao Vivo)", "Ana Ruiz"),
        video("x", "Slow Weather (Spanish Version)", "Ana Ruiz"),
        video("x", "Slow Weather", "Ana Ruiz", 240),  # a music video with a story
        video("x", "Slow Weather", "Ana Ruiz", 160),  # sped up without saying so
    ],
)
async def test_another_recording_or_artist_is_not_offered(youtube, wrong):
    query = "Ana Ruiz Slow Weather"
    youtube.add(query, wrong)
    youtube.add(query, wrong, plain=True)
    match = await find(youtube)
    assert match.status is MatchStatus.MISSING and match.choices == ()


@pytest.mark.parametrize(
    "unsure",
    [
        video("x", "Ana Ruiz - Slow Weather", "Sunset Sounds", **UNTAGGED),
        video("x", "Ana Ruiz - Slow Weather (feat. Moss)", "Ana Ruiz", **UNTAGGED),  # not on it
        video("x", "Slow Weather (Harbor Remembrance Day)", "Ana Ruiz"),  # whatever that is
        video("x", "Slow Weather", "Ana Ruiz", 208),
    ],
)
async def test_what_may_be_the_song_needs_a_look(youtube, unsure):
    youtube.add("Ana Ruiz Slow Weather", unsure, plain=True)
    match = await find(youtube)
    assert match.status is MatchStatus.UNCERTAIN and [c.id for c in match.choices] == ["x"]


async def test_other_peoples_lyric_videos_are_the_last_resort(youtube):
    query = "Ana Ruiz Slow Weather"
    lyrics = video("lyrics", "Ana Ruiz - Slow Weather (Lyrics)", "99planet", **UNTAGGED)
    plain = video("plain", "Ana Ruiz - Slow Weather", "Sunset Sounds", 203, **UNTAGGED)
    youtube.add(query, lyrics, plain, plain=True)
    assert [c.id for c in (await find(youtube)).choices] == ["plain"]

    youtube.add(query, lyrics, plain=True)
    match = await find(youtube)
    assert match.status is MatchStatus.UNCERTAIN and [c.id for c in match.choices] == ["lyrics"]


@pytest.mark.parametrize(
    "good",
    [
        video("x", "Ana Ruiz - Slow Weather (Official Music Video)", "AnaRuizVEVO", 201, **UNTAGGED),
        video("x", "Ana Ruiz - Slow Weather (Official Lyric Video)", "Ana Ruiz", **UNTAGGED),
        video("x", "Ana Ruiz - Slow Weather ft. Kite", "Ana Ruiz", **UNTAGGED),
        video("x", "Slow Weather (Remastered 2011)", "Ana Ruiz - Topic", **UNTAGGED),
        # Delivered by the label, on a channel with another name.
        video("x", "Slow Weather", "Kite Records", artists=["Ana Ruiz"],
              description="Provided to YouTube by Harbor Music"),
    ],
)
async def test_the_artists_uploads_are_found_if_they_have_an_album(youtube, good):
    for more, status in (({"album": "Harbor"}, MatchStatus.MATCHED), ({}, MatchStatus.UNCERTAIN)):
        youtube.add("Ana Ruiz Slow Weather", {**good, **more})
        youtube.add("Ana Ruiz Slow Weather", {**good, **more}, plain=True)
        match = await find(youtube)
        assert match.status is status and match.choices[0].id == "x"
        assert bool(match.choices[0].problem) is (not more)


async def test_the_plain_song_beats_its_music_video(youtube):
    youtube.add(
        "Ana Ruiz Slow Weather",
        video("clip", "Ana Ruiz - Slow Weather (Official Video)", "Ana Ruiz", channel_is_verified=True),
        video("song", "Slow Weather", "Ana Ruiz", channel_is_verified=True, album="Harbor"),
        plain=True,
    )
    assert [c.id for c in (await find(youtube)).choices] == ["song"]


async def test_altered_songs_do_not_use_up_the_lookups(youtube):
    query = "Ana Ruiz Slow Weather"
    altered = [video(f"v{i}", "Slow Weather (Sped Up)", "Ana Ruiz") for i in range(5)]
    youtube.add(query, *altered, video("song", "Slow Weather", "Ana Ruiz", album="Harbor"))
    assert (await find(youtube)).status is MatchStatus.MATCHED
    assert looked_up(youtube) == ["song"]


async def test_plain_youtube_is_asked_when_youtube_music_is_unsure(youtube):
    query = "Ana Ruiz Slow Weather"
    youtube.add(query, video("long", "Slow Weather", "Ana Ruiz", 210))
    own = video("own", "Slow Weather", "Ana Ruiz", album="Harbor")
    youtube.add(query, own, plain=True)
    match = await find(youtube)
    assert match.status is MatchStatus.MATCHED and match.choices[0].id == "own"


@pytest.mark.parametrize(
    ("wanted", "title", "status"),
    [
        ("Slow Weather - Live", "Slow Weather (Live)", MatchStatus.MATCHED),
        ("Slow Weather - Live", "Slow Weather", MatchStatus.UNCERTAIN),
        ("Slow Weather - Kite Remix", "Slow Weather (Kite Remix)", MatchStatus.MATCHED),
        ("Slow Weather - Kite Remix", "Slow Weather (Kite Remix) (Live)", MatchStatus.MISSING),
        ("Slow Weather (Ana's Version)", "Slow Weather (Ana's Version)", MatchStatus.MATCHED),
        ("Live Forever", "Live Forever", MatchStatus.MATCHED),
        ("Live Forever", "Live Forever (Live)", MatchStatus.MISSING),
        ("Cover Me Up", "Cover Me Up", MatchStatus.MATCHED),
    ],
)
async def test_the_version_that_the_playlist_names(youtube, wanted, title, status):
    track = SourceTrack(wanted, ["Ana Ruiz"], None, 200_000)
    youtube.add(f"Ana Ruiz {wanted}", video("x", title, "Ana Ruiz", album="Harbor"), plain=True)
    assert (await find(youtube, track)).status is status


async def test_the_studio_version_beats_a_live_one(youtube):
    youtube.add(
        "Ana Ruiz Slow Weather",
        video("live", "Slow Weather (Live)", "Ana Ruiz"),
        video("studio", "Slow Weather", "Ana Ruiz", album="Harbor"),
    )
    match = await find(youtube)
    assert match.status is MatchStatus.MATCHED and match.choices[0].id == "studio"


async def test_plain_youtube_is_asked_when_youtube_music_has_nothing_like_it(youtube):
    query = "Ana Ruiz Slow Weather"
    youtube.add(query, video("other", "Something Else", "Nobody"))
    youtube.add(
        query,
        {"id": "clip", "title": "Ana Ruiz - Slow Weather (Official Video)", "channel": "AnaRuizVEVO",
         "duration": 201, "album": "Harbor"},
        plain=True,
    )
    match = await find(youtube)
    assert f"ytsearch10:{query}" in youtube.calls
    assert [c.id for c in match.choices] == ["clip"]
    assert match.status is MatchStatus.MATCHED


async def test_nothing_like_it_anywhere(youtube):
    youtube.add("Ana Ruiz Slow Weather", video("other", "Something Else", "Nobody"))
    match = await find(youtube)
    assert match.status is MatchStatus.MISSING and match.choices == ()


async def test_a_video_that_cannot_be_read_is_skipped(youtube):
    youtube.add(
        "Ana Ruiz Slow Weather",
        video("gone", "Slow Weather", "Ana Ruiz"), video("good", "Slow Weather", "Ana Ruiz"),
    )
    youtube.fail["gone"] = ProviderError("deleted")
    assert [c.id for c in (await find(youtube)).choices] == ["good"]


@pytest.mark.parametrize(
    ("message", "refused"),
    [
        ("ERROR: [youtube] x: Sign in to confirm you’re not a bot. Use --cookies", True),
        ("ERROR: Unable to download API page: HTTP Error 429: Too Many Requests", True),
        ("The current session has been rate-limited by YouTube for up to an hour.", True),
        ("ERROR: [youtube] x: Private video. Sign in if you've been granted access", False),
        ("ERROR: [youtube] x: Video unavailable", False),
    ],
)
def test_telling_a_refusal_from_a_bad_video(monkeypatch, message, refused):
    import yt_dlp

    assert is_refusal(message) is refused

    def extract_info(*_args, **_kwargs):
        raise yt_dlp.utils.DownloadError(message)

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract_info)
    with pytest.raises(ProviderError) as raised:
        ytdlp_extract("https://www.youtube.com/watch?v=x", {})
    assert isinstance(raised.value, YouTubeRefused) is refused


# --- over the API -----------------------------------------------------------------------


class Page:
    """A logged-in browser with a finished import."""

    def __init__(self, http: Http, nav: FakeNavidrome, queue: AsyncMock) -> None:
        self.http, self.nav, self.queue = http, nav, queue
        self.csrf: dict[str, str] = {}
        self.path = ""

    async def open(self, url: str) -> dict[str, Any]:
        self.csrf = {"X-CSRF-Token": await login(self.http)}
        started = await self.http.post("/api/import", json={"url": url}, headers=self.csrf)
        self.path = f"/api/import/{started.json()['id']}"
        return await self.job()

    async def job(self) -> dict[str, Any]:
        return await wait_for_job(self.http, self.path.rsplit("/", 1)[-1])

    async def post(self, action: str, body: dict | None = None):
        return await self.http.post(f"{self.path}/{action}", json=body or {}, headers=self.csrf)

    async def search(self) -> dict[str, Any]:
        for _ in range(500):
            data = (await self.http.get(f"{self.path}/search")).json()
            if data["state"] == "done":
                return data
            await asyncio.sleep(0.01)
        raise AssertionError("search did not finish")

    def queued(self) -> list[dict[str, Any]]:
        return [song for sent in self.queue.await_args_list for song in sent.args[0]]

    def queued_ids(self) -> list[str]:
        return [song["id"] for song in self.queued()]


@asynccontextmanager
async def page(tracks: list[SourceTrack], youtube: FakeYouTube) -> AsyncIterator[Page]:
    nav = FakeNavidrome()
    nav.add_song("Hey Jude", "The Beatles", "1", 431)
    nav.add_song("Titanium (Alesso Remix)", "David Guetta", "Remixes", 300)
    queue = AsyncMock()
    settings = make_settings()
    app = web.Application(middlewares=[login_guard])
    attach(app, Importer(
        settings=settings,
        sessions=SessionStore(3600),
        queue=queue,
        navidrome_transport=nav.transport,
        providers=lambda _source: FakeProvider(SourcePlaylist("Mix", tracks)),
        extract=youtube,
        subsonic_backoff_s=0,
    ))
    async with TestClient(TestServer(app)) as client:
        yield Page(Http(client), nav, queue)


def songs(*titles: str) -> list[SourceTrack]:
    return [SourceTrack(t, ["Nobody"], None, 200_000, f"id-{t}") for t in titles]


async def test_a_youtube_playlist_queues_its_own_videos(youtube):
    tracks = [
        SourceTrack("Hey Jude", ["The Beatles"], None, 431_000, "jude"),
        SourceTrack("Titanium", ["David Guetta", "Sia"], None, 245_000, "titan"),
        *songs("One", "Two"),
    ]
    async with page(tracks, youtube) as p:
        job = await p.open(YOUTUBE)
        assert [r["status"] for r in job["rows"]] == ["matched", "uncertain", "missing", "missing"]
        missing = [
            {"index": r["index"], "video_id": r["source"]["source_id"]}
            for r in job["rows"] if r["status"] == "missing"
        ]
        reply = await p.post("download", {"songs": missing})
        assert (reply.status, reply.json()) == (200, {"queued": 2})
        # In one go, so that a restart can't lose some of them.
        assert p.queue.await_count == 1
        assert p.queued()[0] == {
            "url": "https://www.youtube.com/watch?v=id-One", "id": "id-One",
            "title": "Nobody - One", "duration": 200, "wanted": [],
        }
        assert p.queued_ids() == ["id-One", "id-Two"]
        # An uncertain row has its own button.
        reply = await p.post("download", {"songs": [{"index": 1, "video_id": "titan"}]})
        assert reply.status == 200
        assert p.queued_ids()[-1] == "titan"
        job = await p.job()
        assert job["rows"][2]["status"] == "missing"
        assert job["downloads"] == {"1": "titan", "2": "id-One", "3": "id-Two"}


async def test_songs_that_cannot_be_saved_are_not_said_to_be_queued(youtube):
    async with page(songs("One", "Two"), youtube) as p:
        await p.open(YOUTUBE)
        p.queue.side_effect = OSError("No space left on device")
        reply = await p.post("download", {"songs": [{"index": 0, "video_id": "id-One"}]})
        assert reply.status == 507 and "couldn't be saved" in reply.json()["error"]
        assert (await p.job())["downloads"] == {}


async def test_spotify_songs_are_searched_and_nothing_is_queued_before_asked(youtube):
    youtube.add("Nobody One", video("one", "One", "Nobody", album="A"))
    youtube.add("Nobody Two", video("two", "Two", "Nobody", 210))
    async with page(songs("One", "Two", "Three"), youtube) as p:
        await p.open(SPOTIFY)
        assert (await p.http.get(f"{p.path}/search")).status == 404
        # Not even its own id: that one is Spotify's.
        reply = await p.post("download", {"songs": [{"index": 0, "video_id": "id-One"}]})
        assert reply.status == 400

        started = await p.post("search", {"rows": [0, 1, 2]})
        assert started.status == 200 and started.json()["total"] == 3
        found = await p.search()
        assert found["error"] is None and found["done"] == 3
        assert [(r["index"], r["status"], [c["id"] for c in r["choices"]]) for r in found["results"]] == [
            (0, "matched", ["one"]), (1, "uncertain", ["two"]), (2, "missing", []),
        ]
        events = await p.http.get(f"{p.path}/search/events")
        assert '"state": "done"' in events.text
        assert p.queue.await_count == 0

        # Only videos the search returned, and each only for its own song.
        for index, vid in ((0, "two"), (0, "made-up"), (2, "one"), (99, "one")):
            reply = await p.post("download", {"songs": [{"index": index, "video_id": vid}]})
            assert reply.status == 400, (index, vid)
        assert p.queue.await_count == 0
        reply = await p.post("download", {"songs": [{"index": 0, "video_id": "one"}]})
        assert reply.json() == {"queued": 1}
        [song] = p.queued()
        # The download checks the video against the song once more.
        assert song["id"] == "one"
        assert [(w["title"], w["artists"]) for w in song["wanted"]] == [("One", ["Nobody"])]


async def test_a_few_songs_at_a_time_and_a_failure_stops_nothing(youtube):
    titles = [f"Song{i}" for i in range(9)]
    for i, title in enumerate(titles):
        youtube.add(f"Nobody {title}", video(f"v{i}", title, "Nobody", album="A"))
    youtube.fail["Nobody Song2"] = ProviderError("odd page")
    async with page(songs(*titles), youtube) as p:
        await p.open(SPOTIFY)
        await p.post("search", {"rows": list(range(9))})
        found = await p.search()
    assert [r["status"] == "matched" for r in found["results"]] == [i != 2 for i in range(9)]
    assert 1 <= youtube.most_running <= VIDEO_SEARCH_CONCURRENCY


async def test_the_search_stops_when_youtube_refuses_and_keeps_its_results(youtube):
    titles = [f"Song{i}" for i in range(30)]
    for i, title in enumerate(titles):
        youtube.add(f"Nobody {title}", video(f"v{i}", title, "Nobody"))
        if i >= 6:
            youtube.fail[f"Nobody {title}"] = YouTubeRefused("YouTube is refusing requests.")
    async with page(songs(*titles), youtube) as p:
        await p.open(SPOTIFY)
        await p.post("search", {"rows": list(range(30))})
        found = await p.search()
        assert found["error"] == "YouTube is refusing requests."
        assert {0, 1, 2, 3} <= {r["index"] for r in found["results"]} <= set(range(6))
        assert len(youtube.calls) < 30
        # The rest can be searched later; what was found stays.
        youtube.fail.clear()
        await p.post("search", {"rows": list(range(6, 30))})
        found = await p.search()
        assert found["error"] is None and len(found["results"]) >= 28


async def search_all(p) -> dict:
    """Import the playlist anew, as a friend would, and search for both of its songs."""
    await p.open(SPOTIFY)
    await p.post("search", {"rows": [0, 1]})
    return await p.search()


async def test_a_song_searched_before_is_not_asked_for_again(youtube):
    youtube.add("Nobody One", video("v1", "One", "Nobody", album="A"))
    async with page(songs("One", "Two"), youtube) as p:
        first = await search_all(p)
        assert [r["status"] for r in first["results"]] == ["matched", "missing"]
        youtube.calls.clear()
        again = await search_all(p)
        assert again["results"] == first["results"] and again["done"] == 2
        assert youtube.calls == []


async def test_a_song_whose_download_went_wrong_is_searched_anew(youtube):
    """It is only searched for again if it never reached the library."""
    youtube.add("Nobody One", video("v1", "One", "Nobody", album="A"))
    async with page(songs("One", "Two"), youtube) as p:
        await search_all(p)
        await p.post("download", {"songs": [{"index": 0, "video_id": "v1"}]})
        youtube.add("Nobody One", video("v2", "One", "Nobody", album="A"))
        found = await search_all(p)
        assert found["results"][0]["choices"][0]["id"] == "v2"


@pytest.mark.parametrize("error", [ProviderError("timed out"), YouTubeRefused("no")])
async def test_what_youtube_did_not_answer_is_asked_again(youtube, error):
    youtube.add("Nobody One", video("v1", "One", "Nobody", album="A"))
    youtube.fail["Nobody One"] = error
    async with page(songs("One", "Two"), youtube) as p:
        assert "matched" not in [r["status"] for r in (await search_all(p))["results"]]
        youtube.fail.clear()
        assert (await search_all(p))["results"][0]["status"] == "matched"


async def test_what_was_found_does_not_count_forever(youtube, monkeypatch):
    youtube.add("Nobody One", video("v1", "One", "Nobody", album="A"))
    async with page(songs("One", "Two"), youtube) as p:
        await search_all(p)
        youtube.calls.clear()
        monkeypatch.setattr(jobs, "FOUND_FOR_S", 0)
        await search_all(p)
        assert youtube.calls


async def test_cancelling_a_search(youtube):
    youtube.hold = threading.Event()
    async with page(songs("One", "Two", "Three", "Four", "Five"), youtube) as p:
        await p.open(SPOTIFY)
        await p.post("search", {"rows": [0, 1, 2, 3, 4]})
        assert (await p.post("search", {"rows": [0]})).status == 409
        assert (await p.post("search/cancel")).status == 200
        found = await p.search()
        youtube.hold.set()
        await asyncio.sleep(0.05)
        assert found["results"] == [] and found["error"] is None
        assert len(youtube.calls) <= VIDEO_SEARCH_CONCURRENCY
        assert (await p.search())["results"] == []


async def test_check_again_finds_what_has_reached_the_library(youtube):
    tracks = [SourceTrack("Hey Jude", ["The Beatles"], None, 431_000, "jude"), *songs("One", "Two")]
    async with page(tracks, youtube) as p:
        before = await p.open(YOUTUBE)
        await p.post("download", {"songs": [{"index": 1, "video_id": "id-One"}]})
        assert (await p.post("check-again")).status == 200
        assert [r["status"] for r in (await p.job())["rows"]] == ["matched", "missing", "missing"]

        new = p.nav.add_song("One", "Nobody", "", 200)
        p.nav.calls.clear()
        await p.post("check-again")
        after = await p.job()
        assert [r["status"] for r in after["rows"]] == ["matched", "matched", "missing"]
        assert after["rows"][0] == before["rows"][0]
        assert after["rows"][1]["candidates"][0]["id"] == new
        # Certain matches aren't looked up again, and the new one can go in the playlist.
        assert not any("Jude" in str(params) for _, params in p.nav.calls)
        reply = await p.post("create", {"name": "Mix", "song_ids": ["s1", new]})
        assert reply.status == 200


async def test_check_again_keeps_the_review_when_navidrome_is_away(youtube):
    async with page(songs("One"), youtube) as p:
        before = await p.open(YOUTUBE)
        p.nav.down = True
        await p.post("check-again")
        after = await p.job()
        assert after["state"] == "done" and "unreachable" in after["error"]
        assert after["rows"] == before["rows"]


async def test_another_user_cannot_use_an_import(youtube):
    async with page(songs("One"), youtube) as p:
        await p.open(YOUTUBE)
        p.http.raw.session.cookie_jar.clear()
        p.csrf = {"X-CSRF-Token": await login(p.http, "bob", "hunter2")}
        body = {"songs": [{"index": 0, "video_id": "id-One"}], "rows": [0]}
        for action in ("download", "search", "search/cancel", "check-again"):
            assert (await p.post(action, body)).status == 404
        assert (await p.http.get(f"{p.path}/search")).status == 404
        assert p.queue.await_count == 0
