"""Reviews and searches outlive a login, a restart and a second device."""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from navidrome import imports as imports_module
from navidrome.api import SERVICES
from navidrome.imports import INTERRUPTED, MAX_AGE_S, MAX_PER_USER, ImportStore
from navidrome.jobs import VIDEO_SEARCH_CONCURRENCY, ImportJob, JobState, Row
from navidrome.matcher import MatchResult, MatchStatus
from navidrome.providers.base import SourcePlaylist, SourceTrack
from navidrome.providers.youtube import YouTubeRefused
from navidrome.security import login_guard
from navidrome.server import Importer, attach
from navidrome.sessions import SessionStore
from navidrome.video_search import UNREAD, find_videos
from tests.fake_navidrome import FakeNavidrome
from tests.http_client import Http
from tests.test_navidrome_api import FakeProvider, login, make_settings, wait_for_job
from tests.test_navidrome_download_missing import SPOTIFY, YOUTUBE, FakeYouTube, page, songs, video


@asynccontextmanager
async def server(youtube, tracks, state_path=None):
    nav = FakeNavidrome()
    nav.add_song("Hey Jude", "The Beatles", "1", 431)
    app = web.Application(middlewares=[login_guard])
    attach(app, Importer(
        settings=make_settings(), sessions=SessionStore(3600), queue=AsyncMock(),
        navidrome_transport=nav.transport, extract=youtube, subsonic_backoff_s=0,
        providers=lambda _source: FakeProvider(SourcePlaylist("Mix", tracks)),
        state_path=state_path,
    ))
    async with TestClient(TestServer(app)) as client:
        yield Http(client)


async def start(http: Http, url: str = SPOTIFY) -> tuple[str, dict[str, str]]:
    headers = {"X-CSRF-Token": await login(http)}
    job = (await http.post("/api/import", json={"url": url}, headers=headers)).json()["id"]
    await wait_for_job(http, job)
    return f"/api/import/{job}", headers


async def searched(http: Http, path: str) -> dict:
    for _ in range(500):
        data = (await http.get(f"{path}/search")).json()
        if data["state"] == "done":
            return data
        await asyncio.sleep(0.01)
    raise AssertionError("search did not finish")


@pytest.fixture
def youtube() -> FakeYouTube:
    youtube = FakeYouTube()
    for i in range(30):
        youtube.add(f"Nobody Song{i}", video(f"v{i}", f"Song{i}", "Nobody", album="A"))
    return youtube


TITLES = [f"Song{i}" for i in range(30)]


async def test_a_review_is_still_there_after_logging_in_again(youtube):
    async with server(youtube, songs(*TITLES[:3])) as http:
        assert (await http.get("/api/import")).status == 401
        path, headers = await start(http)
        await http.post(f"{path}/search", json={"rows": [0, 1]}, headers=headers)
        found = await searched(http, path)
        await http.post("/api/logout", json={}, headers=headers)
        assert (await http.get(path)).status == 401

        await login(http, "bob", "hunter2")
        assert (await http.get("/api/import")).json() == {"id": None}
        assert (await http.get(path)).status == 404

        await login(http)
        assert (await http.get("/api/import")).json() == {"id": path.rsplit("/", 1)[-1]}
        assert len((await http.get(path)).json()["rows"]) == 3
        assert await searched(http, path) == found


async def test_a_review_is_still_there_after_a_restart(youtube, tmp_path):
    state = str(tmp_path / "imports")
    tracks = [SourceTrack("Hey Jude", ["The Beatles"], "1", 431_000, "x", explicit=True),
              *songs(*TITLES[:3])]
    async with server(youtube, tracks, state) as http:
        path, headers = await start(http)
        await http.post(f"{path}/search", json={"rows": [1, 2]}, headers=headers)
        found = await searched(http, path)
        sent = {"songs": [{"index": 1, "video_id": "v0"}]}
        assert (await http.post(f"{path}/download", json=sent, headers=headers)).status == 200
        review = (await http.get(path)).json()
    async with server(youtube, tracks, state) as http:
        headers = {"X-CSRF-Token": await login(http)}
        assert f"/api/import/{(await http.get('/api/import')).json()['id']}" == path
        again = (await http.get(path)).json()
        assert again["rows"] == review["rows"] and again["downloads"] == {"1": "v0"}
        # A new run of the server numbers its searches anew.
        own = {"id": None, "version": None}
        assert {**await searched(http, path), **own} == {**found, **own}
        # And it can be worked on.
        assert (await http.post(f"{path}/check-again", json={}, headers=headers)).status == 200
        await wait_for_job(http, path.rsplit("/", 1)[-1])
        sent = {"songs": [{"index": 2, "video_id": "v1"}]}
        assert (await http.post(f"{path}/download", json=sent, headers=headers)).status == 200


async def test_a_restart_during_a_search_says_so(youtube, tmp_path):
    state = str(tmp_path / "imports")
    async with server(youtube, songs(*TITLES[:3]), state) as http:
        path, headers = await start(http)
        youtube.hold = threading.Event()
        await http.post(f"{path}/search", json={"rows": [0, 1, 2]}, headers=headers)
        await http.raw.server.app[SERVICES].imports.save()
    youtube.hold.set()
    async with server(youtube, songs(), state) as http:
        await login(http)
        assert (await searched(http, path))["error"] == INTERRUPTED


async def test_an_unwritable_or_damaged_file_stops_nothing(youtube, tmp_path, monkeypatch):
    (tmp_path / "imports.json").write_text("{ half a fi", encoding="utf-8")
    state = str(tmp_path / "imports")
    async with server(youtube, songs("One"), state) as http:
        path, _ = await start(http)
        store = http.raw.server.app[SERVICES].imports
        monkeypatch.setattr(store._store, "save", lambda _data: (_ for _ in ()).throw(OSError()))
        with pytest.raises(OSError):
            await store.save()
        assert (await http.get(path)).status == 200
        monkeypatch.undo()
        await store.save()
    assert len(ImportStore(state).of("alice")) == 1


def test_old_and_surplus_imports_go():
    store = ImportStore()
    jobs = [ImportJob(state=JobState.DONE) for _ in range(MAX_PER_USER + 1)]
    for job in jobs:
        store.add("Alice", job)
    assert store.of("alice") == jobs[1:] and store.latest("ALICE") is jobs[-1]
    jobs[-1].state = JobState.ERROR
    assert store.latest("alice") is jobs[-2]
    assert MAX_AGE_S > 7 * 24 * 3600


def test_nobody_is_logged_out_while_their_search_runs():
    now = [0.0]
    sessions = SessionStore(60, lambda: now[0])
    from navidrome.subsonic import Credentials

    alice = sessions.create(Credentials("alice", "s", "t"))
    sessions.is_busy = lambda session: session is alice
    now[0] = 1000
    assert sessions.purge_expired() == 0
    assert sessions.get(alice.id, touch=False) is alice
    sessions.is_busy = lambda _session: False
    now[0] = 2000
    assert sessions.purge_expired() == 1


async def test_two_devices_of_one_person_search_as_one(youtube):
    youtube.hold = threading.Event()
    async with server(youtube, songs(*TITLES)) as pc:
        path, on_pc = await start(pc)
        phone = Http(TestClient(pc.raw.server))
        on_phone = {"X-CSRF-Token": await login(phone)}
        rows = {"rows": list(range(30))}
        assert (await pc.post(f"{path}/search", json=rows, headers=on_pc)).status == 200
        assert (await phone.post(f"{path}/search", json=rows, headers=on_phone)).status == 409
        # Finishing on the phone also ends what runs on the computer.
        await phone.request("DELETE", "/api/importer", headers=on_phone)
        found = await searched(pc, path)
        assert found["stopped"] is True
        youtube.hold.set()
        await phone.raw.session.close()
    assert youtube.most_running <= VIDEO_SEARCH_CONCURRENCY


@pytest.mark.parametrize("slow", [0, 3, 5])
async def test_songs_being_looked_up_when_youtube_refuses_are_kept(slow):
    refused = threading.Event()

    class Timed(FakeYouTube):
        def _answer(self, url):
            if url.endswith(f"=v{slow}"):
                refused.wait(3)
                time.sleep(0.05)
            try:
                return super()._answer(url)
            except YouTubeRefused:
                refused.set()
                raise

    youtube = Timed()
    for i, title in enumerate(TITLES):
        youtube.add(f"Nobody {title}", video(f"v{i}", title, "Nobody", album="A"))
        if i >= 6:
            youtube.fail[f"Nobody {title}"] = YouTubeRefused("YouTube is refusing requests.")
    async with page(songs(*TITLES), youtube) as p:
        await p.open(SPOTIFY)
        await p.post("search", {"rows": list(range(30))})
        found = await p.search()
    assert found["error"] == "YouTube is refusing requests." and found["stopped"] is False
    kept = {r["index"] for r in found["results"]}
    assert kept == {int(url.split("=v")[1]) for url in youtube.calls if "watch?v=" in url}
    assert slow in kept and len(youtube.calls) < 30


async def test_a_song_that_breaks_the_search_is_named_and_the_rest_goes_on(youtube):
    youtube.fail["Nobody Song1"] = RuntimeError("a bug")
    async with page(songs(*TITLES[:4]), youtube) as p:
        await p.open(SPOTIFY)
        await p.post("search", {"rows": [0, 1, 2, 3]})
        found = await p.search()
    by_row = {r["index"]: r for r in found["results"]}
    assert [by_row[i]["status"] for i in range(4)] == ["matched", "unchecked", "matched", "matched"]
    assert by_row[1]["reason"] == UNREAD


# --- the videos of a YouTube playlist ---------------------------------------------------

LISTED = SourceTrack("Song (Official Video)", ["Band"], None, 200_000, "own")


async def test_a_released_video_of_the_playlist_is_taken():
    youtube = FakeYouTube()
    youtube.add("Band Song", video("own", "Song", "Band", album="A"))
    match = await find_videos(LISTED, youtube, 0.85, own="own")
    assert (match.status, [c.id for c in match.choices]) == (MatchStatus.MATCHED, ["own"])


async def test_a_video_without_an_album_is_replaced_by_the_released_track():
    youtube = FakeYouTube()
    youtube.add("x", video("own", "Band - Song (Official Video)", ""))
    youtube.add("Band Song", video("real", "Song", "Band", album="A"))
    match = await find_videos(LISTED, youtube, 0.85, own="own")
    assert (match.status, [c.id for c in match.choices]) == (MatchStatus.MATCHED, ["real"])


async def test_a_clean_version_in_a_youtube_playlist_is_replaced():
    youtube = FakeYouTube()
    youtube.add("x", video("own", "Song", "Band", album="A"))
    youtube.add("Band Song", video("real", "Song", "Band", album="A", explicit=True))
    listed = youtube._answer

    def answer(url):
        reply = listed(url)
        for entry in reply.get("entries") or []:
            entry |= {"artists": ["Band"], "album": "A", "duration": 200,
                      "explicit": entry["id"] == "real"}
        return reply

    youtube._answer = answer
    match = await find_videos(LISTED, youtube, 0.85, own="own")
    assert (match.status, [c.id for c in match.choices]) == (MatchStatus.MATCHED, ["real"])


async def test_a_youtube_playlist_can_be_searched_too(youtube):
    youtube.add("x", video("id-Song1", "Song1", "Nobody", album="A"))
    async with page(songs("Song0", "Song1"), youtube) as p:
        await p.open(YOUTUBE)
        await p.post("search", {"rows": [0, 1]})
        found = {r["index"]: r["choices"][0]["id"] for r in (await p.search())["results"]}
        assert found == {0: "v0", 1: "id-Song1"}
        refs = [{"index": i, "video_id": v} for i, v in found.items()]
        assert (await p.post("download", {"songs": refs})).status == 200
        assert [bool(song["wanted"]) for song in p.queued()] == [True, False]


async def test_a_video_with_a_problem_cannot_be_downloaded(youtube):
    youtube.add("Nobody Other", video("noalbum", "Other", "Nobody"))
    async with page(songs("Other"), youtube) as p:
        await p.open(SPOTIFY)
        await p.post("search", {"rows": [0]})
        [result] = (await p.search())["results"]
        assert result["choices"][0]["problem"]
        reply = await p.post("download", {"songs": [{"index": 0, "video_id": "noalbum"}]})
        assert reply.status == 400


async def test_a_song_that_is_in_the_playlist_twice_is_searched_once(youtube):
    async with page(songs("Song0", "Song1", "Song0"), youtube) as p:
        await p.open(f"My mix: {SPOTIFY}!")
        await p.post("search", {"rows": [0, 1, 2]})
        found = await p.search()
    assert found["done"] == found["total"] == 3
    assert {r["index"]: r["choices"][0]["id"] for r in found["results"]} == {0: "v0", 1: "v1", 2: "v0"}
    assert len(youtube.calls) == 4


async def test_an_import_that_is_cancelled_at_once_still_ends(youtube):
    async with page(songs("Song0"), youtube) as p:
        await p.open(SPOTIFY)
        services = p.http.raw.server.app[SERVICES]
        [alice] = services.sessions.of("alice")
        job = services.imports.latest("alice")
        services.runner.check_again(job, alice.creds)
        job.cancel()
        begun = services.runner.start(SPOTIFY, alice.creds)
        begun.cancel()
        await asyncio.sleep(0.05)
        assert (job.state, begun.state) == (JobState.DONE, JobState.ERROR)
        assert (await p.post("check-again")).status == 200
        assert (await p.job())["error"] is None


def test_failed_imports_push_out_no_review():
    store = ImportStore()
    review = ImportJob(state=JobState.DONE)
    store.add("alice", review)
    for _ in range(MAX_PER_USER * 2):
        store.add("alice", ImportJob(state=JobState.ERROR))
    assert store.latest("alice") is review
    assert len(store.of("alice")) == MAX_PER_USER


async def test_a_second_short_search_is_saved_too(youtube, tmp_path):
    state = str(tmp_path / "imports")
    async with server(youtube, songs(*TITLES[:2]), state) as http:
        path, headers = await start(http)
        for row in (0, 1):
            await http.post(f"{path}/search", json={"rows": [row]}, headers=headers)
            await searched(http, path)
            await http.raw.server.app[SERVICES].imports.save()
        [saved] = ImportStore(state).of("alice")
        assert set(saved.videos) == {0, 1}


async def test_a_save_cut_off_by_a_stop_does_not_undo_the_last_one(tmp_path):
    state = str(tmp_path / "imports")
    store = ImportStore(state)
    missing = MatchResult(MatchStatus.MISSING, ())
    job = ImportJob(state=JobState.DONE, rows=[Row(0, *songs("One"), missing)])
    store.add("alice", job)
    write, begun, go_on = store._store.save, threading.Event(), threading.Event()

    def slow_disk(data):
        if not begun.is_set():
            begun.set()
            go_on.wait(5)
        write(data)

    store._store.save = slow_disk
    first = asyncio.create_task(store.save())
    await asyncio.to_thread(begun.wait, 5)
    first.cancel()
    await asyncio.gather(first, return_exceptions=True)
    job.downloads = {0: "v0"}
    job.touch()
    last = asyncio.create_task(store.save())
    await asyncio.sleep(0.1)
    go_on.set()
    await last
    await asyncio.sleep(0.1)
    assert ImportStore(state).latest("alice").downloads == {0: "v0"}


async def test_half_an_emoji_in_a_title_stops_no_saving(tmp_path):
    state = str(tmp_path / "imports")
    store = ImportStore(state)
    missing = MatchResult(MatchStatus.MISSING, ())
    for name, title in (("alice", "Song \ud83d"), ("bob", "S\u00f6ng \U0001f600")):
        store.add(name, ImportJob(state=JobState.DONE, rows=[Row(0, *songs(title), missing)]))
    await store.save()
    again = ImportStore(state)
    assert again.latest("alice").rows[0].source.title == "Song \ud83d"
    assert again.latest("bob").rows[0].source.title == "S\u00f6ng \U0001f600"


async def test_saving_writes_out_only_the_import_that_changed(tmp_path, monkeypatch):
    def review(title: str) -> ImportJob:
        row = Row(0, *songs(title), MatchResult(MatchStatus.MISSING, ()))
        return ImportJob(state=JobState.DONE, rows=[row])

    written = []
    to_state = imports_module._to_state
    monkeypatch.setattr(
        imports_module, "_to_state", lambda job: written.append(job.id) or to_state(job)
    )
    state = str(tmp_path / "imports")
    store = ImportStore(state)
    jobs = [review(f"Song{i}") for i in range(MAX_PER_USER)]
    for job in jobs:
        store.add("alice", job)
    store.add("bob", other := review("Other"))
    await store.save()
    written.clear()
    jobs[2].downloads = {0: "v0"}
    jobs[2].touch()
    await store.save()
    assert written == [jobs[2].id]

    store.add("alice", newest := review("Newest"))  # the oldest goes
    await store.save()
    again = ImportStore(state)
    assert [job.id for job in again.of("alice")] == [*(job.id for job in jobs[1:]), newest.id]
    assert again.get("alice", jobs[2].id).downloads == {0: "v0"}
    assert again.latest("bob").id == other.id


async def test_cancelled_searches_do_not_pile_up(youtube):
    youtube.hold = threading.Event()
    async with page(songs(*TITLES), youtube) as p:
        await p.open(SPOTIFY)
        for _ in range(3):
            await p.post("search", {"rows": list(range(30))})
            await asyncio.sleep(0.05)
            await p.post("search/cancel")
        youtube.hold.set()
        await p.post("search", {"rows": [0]})
        assert (await p.search())["results"][0]["status"] == "matched"
    assert youtube.most_running <= VIDEO_SEARCH_CONCURRENCY
