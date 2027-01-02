"""End-to-end tests: login -> import -> match -> create, against a fake Navidrome."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from navidrome.api import SERVICES
from navidrome.config import Settings
from navidrome.providers.base import Provider, SourcePlaylist, SourceTrack
from navidrome.security import login_guard
from navidrome.server import Importer, attach
from navidrome.sessions import SessionStore
from navidrome.urls import PlaylistRef
from tests.fake_navidrome import FakeNavidrome
from tests.http_client import Http

SP_URL = "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=secret"


class FakeProvider:
    def __init__(self, playlist: SourcePlaylist) -> None:
        self.playlist = playlist
        self.refs: list[PlaylistRef] = []

    async def fetch(self, ref: PlaylistRef, max_tracks: int) -> SourcePlaylist:
        self.refs.append(ref)
        return SourcePlaylist(
            self.playlist.name, self.playlist.tracks[: max_tracks + 1], list(self.playlist.warnings)
        )


@pytest.fixture
def nav() -> FakeNavidrome:
    nd = FakeNavidrome()
    nd.add_song("Get Lucky", "Daft Punk", "Random Access Memories", 248)  # s1
    nd.add_song("Hey Jude", "The Beatles", "1", 431)  # s2
    nd.add_song("Senorita", "Shawn Mendes & Camila Cabello", "Shawn Mendes", 191)  # s3
    nd.add_song("Titanium (Alesso Remix)", "David Guetta", "Remixes", 300)  # s4
    return nd


@pytest.fixture
def provider() -> FakeProvider:
    return FakeProvider(
        SourcePlaylist(
            "Road Trip",
            [
                SourceTrack("Hey Jude - Remastered 2015", ["The Beatles"], None, 431_000),
                SourceTrack("Get Lucky (feat. Pharrell Williams)", ["Daft Punk"], None, 248_000),
                SourceTrack("Titanium", ["David Guetta", "Sia"], None, 245_000),
                SourceTrack("Not In Library", ["Nobody"], None, 200_000),
                SourceTrack("Señorita", ["Shawn Mendes", "Camila Cabello"], None, 191_000),
            ],
        )
    )


def make_settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "navidrome_url": "http://navidrome:4533",
        "navidrome_public_url": "https://music.example.com",
        "max_playlist_tracks": 500,
    }
    return Settings(**{**base, **overrides})


@asynccontextmanager
async def serve(
    settings: Settings, nav: FakeNavidrome, provider: Provider, queue: AsyncMock | None = None
) -> AsyncIterator[Http]:
    app = web.Application(middlewares=[login_guard])
    queue = queue or AsyncMock()
    attach(
        app,
        Importer(
            settings=settings,
            queue=queue,
            sessions=SessionStore(settings.session_ttl_minutes * 60),
            navidrome_transport=nav.transport,
            providers=lambda _source: provider,
            subsonic_backoff_s=0,
        ),
    )
    async with TestClient(TestServer(app)) as c:
        yield Http(c)


@pytest.fixture
async def client(nav: FakeNavidrome, provider: FakeProvider) -> AsyncIterator[Http]:
    async with serve(make_settings(), nav, provider) as c:
        yield c


async def login(
    client: Http, user: str = "alice", password: str = "secret", ip: str = "203.0.113.7"
) -> str:
    resp = await client.post(
        "/api/login",
        json={"username": user, "password": password},
        headers={"CF-Connecting-IP": ip},
    )
    assert resp.status == 200, resp.text
    return resp.json()["csrf_token"]


async def wait_for_job(client: Http, job_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        data = (await client.get(f"/api/import/{job_id}")).json()
        if data["state"] in ("done", "error"):
            return data
        await asyncio.sleep(0.02)
    raise AssertionError("import did not finish")


async def test_full_import_match_create_flow(
    client: Http, nav: FakeNavidrome, provider: FakeProvider
) -> None:
    assert (await client.get("/api/session")).json() == {"authenticated": False}
    csrf = await login(client)
    assert (await client.get("/api/session")).json()["username"] == "alice"

    started = await client.post("/api/import", json={"url": SP_URL}, headers={"X-CSRF-Token": csrf})
    assert started.status == 200
    job = await wait_for_job(client, started.json()["id"])
    assert job["state"] == "done", job
    assert job["playlist_name"] == "Road Trip" and job["total"] == job["done"] == 5
    assert provider.refs[0].playlist_id == "37i9dQZF1DXcBWIGoYBM5M"

    statuses = [r["status"] for r in job["rows"]]
    assert statuses == ["matched", "matched", "uncertain", "missing", "matched"]
    assert job["rows"][3]["candidates"] == []
    assert job["rows"][1]["candidates"][0]["id"] == "s1"

    # The user keeps matched rows in source order (Hey Jude, Get Lucky, Señorita).
    selected = [r["candidates"][0]["id"] for r in job["rows"] if r["status"] == "matched"]
    created = await client.post(
        f"/api/import/{job['id']}/create",
        json={"name": "Road Trip", "song_ids": selected, "public": True},
        headers={"X-CSRF-Token": csrf},
    )
    assert created.status == 200, created.text
    body = created.json()
    pl = nav.playlists[body["id"]]
    assert pl["owner"] == "alice" and pl["public"] is True
    assert pl["songs"] == ["s2", "s1", "s3"]
    assert body["url"] == f"https://music.example.com/app/#/playlist/{body['id']}/show"
    assert body["added"] == 3

    # Append to the same playlist.
    appended = await client.post(
        f"/api/import/{job['id']}/create",
        json={"name": "Road Trip", "song_ids": ["s4"], "append_to": body["id"]},
        headers={"X-CSRF-Token": csrf},
    )
    assert appended.status == 200
    assert nav.playlists[body["id"]]["songs"] == ["s2", "s1", "s3", "s4"]


async def test_create_rejects_foreign_song_ids(client: Http) -> None:
    csrf = await login(client)
    job_id = (await client.post(
        "/api/import", json={"url": SP_URL}, headers={"X-CSRF-Token": csrf}
    )).json()["id"]
    await wait_for_job(client, job_id)
    resp = await client.post(
        f"/api/import/{job_id}/create",
        json={"name": "x", "song_ids": ["s999"]},
        headers={"X-CSRF-Token": csrf},
    )
    assert resp.status == 400


async def test_sse_progress_stream(client: Http) -> None:
    csrf = await login(client)
    job_id = (await client.post(
        "/api/import", json={"url": SP_URL}, headers={"X-CSRF-Token": csrf}
    )).json()["id"]
    resp = await client.get(f"/api/import/{job_id}/events")
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = [line for line in resp.text.splitlines() if line.startswith("data: ")]
    assert '"state": "done"' in events[-1]


async def test_invalid_url_reports_error(client: Http) -> None:
    csrf = await login(client)
    job_id = (await client.post(
        "/api/import", json={"url": "https://evil.example.com/x"}, headers={"X-CSRF-Token": csrf}
    )).json()["id"]
    job = await wait_for_job(client, job_id)
    assert job["state"] == "error" and "Spotify" in job["error"]


async def test_csrf_required_for_state_changes(client: Http) -> None:
    await login(client)
    assert (await client.post("/api/import", json={"url": SP_URL})).status == 403
    assert (
        (await client.post(
            "/api/import", json={"url": SP_URL}, headers={"X-CSRF-Token": "forged"}
        )).status
        == 403
    )
    assert (await client.post("/api/logout", json={})).status == 403


async def test_login_requires_json(client: Http) -> None:
    resp = await client.post("/api/login", data={"username": "alice", "password": "secret"})
    assert resp.status == 422


async def test_cookie_flags_and_logout(client: Http) -> None:
    credentials = {"username": "alice", "password": "secret"}
    # The test server speaks plain HTTP, so HTTPS is what a proxy in front of it says.
    https = {"X-Forwarded-Proto": "https"}
    resp = await client.post("/api/login", json=credentials, headers=https)
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith("__Host-npi_session=")
    for flag in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
        assert flag.lower() in cookie.lower()
    assert "secret" not in cookie
    resp = await client.post("/api/login", json=credentials)
    csrf = resp.json()["csrf_token"]
    assert (await client.post("/api/logout", json={}, headers={"X-CSRF-Token": csrf})).status == 200
    assert (await client.get("/api/playlists")).status == 401


async def test_wrong_password_and_rate_limit(client: Http) -> None:
    for _ in range(5):
        resp = await client.post(
            "/api/login",
            json={"username": "alice", "password": "bad"},
            headers={"CF-Connecting-IP": "198.51.100.1"},
        )
        assert resp.status == 401
    locked = await client.post(
        "/api/login",
        json={"username": "alice", "password": "secret"},
        headers={"CF-Connecting-IP": "198.51.100.1"},
    )
    assert locked.status == 429 and int(locked.headers["retry-after"]) > 0
    await login(client, ip="198.51.100.2")


async def test_navidrome_down(client: Http, nav: FakeNavidrome) -> None:
    nav.down = True
    resp = await client.post("/api/login", json={"username": "alice", "password": "secret"})
    assert resp.status == 503
    assert "unreachable" in resp.json()["error"]


async def test_playlist_manager_only_sees_own_playlists(
    client: Http, nav: FakeNavidrome
) -> None:
    mine = nav.add_playlist("alice", "Mine", ["s1", "s2", "s3"])
    bobs_public = nav.add_playlist("bob", "Bob Public", ["s1"], public=True)
    bobs_private = nav.add_playlist("bob", "Bob Private", ["s2"])
    csrf = await login(client)
    h = {"X-CSRF-Token": csrf}

    names = [p["name"] for p in (await client.get("/api/playlists")).json()["playlists"]]
    assert names == ["Mine"]
    assert (await client.get(f"/api/playlists/{bobs_public}")).status == 404
    assert (await client.get(f"/api/playlists/{bobs_private}")).status == 404
    assert (await client.delete(f"/api/playlists/{bobs_public}", headers=h)).status == 404
    assert bobs_public in nav.playlists

    detail = (await client.get(f"/api/playlists/{mine}")).json()
    assert [t["id"] for t in detail["tracks"]] == ["s1", "s2", "s3"]

    assert (
        (await client.patch(
            f"/api/playlists/{mine}", json={"name": "Renamed", "public": True}, headers=h
        )).status
        == 200
    )
    assert nav.playlists[mine]["name"] == "Renamed" and nav.playlists[mine]["public"]

    assert (
        (await client.put(
            f"/api/playlists/{mine}/tracks", json={"song_ids": ["s3", "s1", "s2"]}, headers=h
        )).status
        == 200
    )
    assert nav.playlists[mine]["songs"] == ["s3", "s1", "s2"]
    assert (
        (await client.put(
            f"/api/playlists/{mine}/tracks", json={"song_ids": ["s3", "s1"]}, headers=h
        )).status
        == 409
    )

    stale = await client.post(
        f"/api/playlists/{mine}/remove", json={"entries": [{"index": 0, "id": "s1"}]}, headers=h
    )
    assert stale.status == 409
    removed = await client.post(
        f"/api/playlists/{mine}/remove", json={"entries": [{"index": 1, "id": "s1"}]}, headers=h
    )
    assert removed.status == 200
    assert nav.playlists[mine]["songs"] == ["s3", "s2"]

    assert (await client.delete(f"/api/playlists/{mine}", headers=h)).status == 200
    assert mine not in nav.playlists


async def test_security_headers_and_no_docs(client: Http) -> None:
    resp = await client.get("/healthz")
    assert resp.json() == {"status": "ok"}
    assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
    assert "script-src 'self'" in resp.headers["content-security-policy"]
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["referrer-policy"] == "no-referrer"
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert (await client.get(path)).status == 401


async def test_body_size_limit(client: Http) -> None:
    resp = await client.post(
        "/api/login", data=b"x" * (300 * 1024), headers={"content-type": "application/json"}
    )
    assert resp.status == 413


async def test_track_limit_enforced(nav: FakeNavidrome) -> None:
    tracks = [SourceTrack(f"Song {i}", ["A"]) for i in range(5)]
    provider = FakeProvider(SourcePlaylist("Big", tracks))
    async with serve(make_settings(max_playlist_tracks=3), nav, provider) as c:
        csrf = await login(c)
        job_id = (await c.post(
            "/api/import", json={"url": SP_URL}, headers={"X-CSRF-Token": csrf}
        )).json()["id"]
        job = await wait_for_job(c, job_id)
    assert job["total"] == 3
    assert any("more than 3 tracks" in w for w in job["warnings"])


async def test_imports_are_private_to_the_session(client: Http) -> None:
    csrf = await login(client)
    h = {"X-CSRF-Token": csrf}
    job_id = (await client.post("/api/import", json={"url": SP_URL}, headers=h)).json()["id"]
    await wait_for_job(client, job_id)

    client.raw.session.cookie_jar.clear()
    h = {"X-CSRF-Token": await login(client, "bob", "hunter2")}
    assert (await client.get(f"/api/import/{job_id}")).status == 404
    assert (await client.get(f"/api/import/{job_id}/events")).status == 404
    body = {"name": "x", "song_ids": ["s1"]}
    assert (await client.post(f"/api/import/{job_id}/create", json=body, headers=h)).status == 404


async def test_a_double_click_removes_a_song_once(client: Http, nav: FakeNavidrome) -> None:
    async def slowly(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.02)
        return nav.handle(request)

    playlist = nav.add_playlist("alice", "Mix", ["s1", "s2", "s3"])
    headers = {"X-CSRF-Token": await login(client)}
    client.raw.server.app[SERVICES].subsonic._http._transport = httpx.MockTransport(slowly)
    first = {"entries": [{"index": 0, "id": "s1"}]}
    replies = await asyncio.gather(*(
        client.post(f"/api/playlists/{playlist}/remove", json=first, headers=headers)
        for _ in range(2)
    ))
    assert sorted(reply.status for reply in replies) == [200, 409]
    assert nav.playlists[playlist]["songs"] == ["s2", "s3"]


async def test_a_playlist_that_cannot_be_made_public_is_said_to_exist(
    client: Http, nav: FakeNavidrome
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("updatePlaylist"):
            raise httpx.ReadTimeout("too slow", request=request)
        return nav.handle(request)

    headers = {"X-CSRF-Token": await login(client)}
    started = await client.post("/api/import", json={"url": SP_URL}, headers=headers)
    job = (await wait_for_job(client, started.json()["id"]))["id"]
    client.raw.server.app[SERVICES].subsonic._http._transport = httpx.MockTransport(handle)
    body = {"name": "Mix", "song_ids": ["s1"], "public": True}
    reply = await client.post(f"/api/import/{job}/create", json=body, headers=headers)
    assert [p["name"] for p in nav.playlists.values()] == ["Mix"]
    assert reply.status == 502 and 'The songs are in "Mix"' in reply.json()["error"]
