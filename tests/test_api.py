"""End-to-end tests: login -> import -> match -> create, against a fake Navidrome."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.providers.base import Provider, SourcePlaylist, SourceTrack
from app.urls import PlaylistRef, Source
from tests.fake_navidrome import FakeNavidrome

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


@pytest.fixture
def client(nav: FakeNavidrome, provider: FakeProvider) -> Iterator[TestClient]:
    def providers(source: Source) -> Provider:
        return provider

    app = create_app(
        make_settings(),
        navidrome_transport=nav.transport,
        providers=providers,
        subsonic_backoff_s=0,
    )
    with TestClient(app, base_url="https://testserver") as c:
        yield c


def login(
    client: TestClient, user: str = "alice", password: str = "secret", ip: str = "203.0.113.7"
) -> str:
    resp = client.post(
        "/api/login",
        json={"username": user, "password": password},
        headers={"CF-Connecting-IP": ip},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["csrf_token"]


def wait_for_job(client: TestClient, job_id: str) -> dict[str, Any]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        data = client.get(f"/api/import/{job_id}").json()
        if data["state"] in ("done", "error"):
            return data
        time.sleep(0.02)
    raise AssertionError("import did not finish")


def test_full_import_match_create_flow(
    client: TestClient, nav: FakeNavidrome, provider: FakeProvider
) -> None:
    assert client.get("/api/session").json() == {"authenticated": False}
    csrf = login(client)
    assert client.get("/api/session").json()["username"] == "alice"

    started = client.post("/api/import", json={"url": SP_URL}, headers={"X-CSRF-Token": csrf})
    assert started.status_code == 200
    job = wait_for_job(client, started.json()["id"])
    assert job["state"] == "done", job
    assert job["playlist_name"] == "Road Trip" and job["total"] == job["done"] == 5
    assert provider.refs[0].playlist_id == "37i9dQZF1DXcBWIGoYBM5M"

    statuses = [r["status"] for r in job["rows"]]
    assert statuses == ["matched", "matched", "uncertain", "missing", "matched"]
    assert job["rows"][3]["candidates"] == []
    assert job["rows"][1]["candidates"][0]["id"] == "s1"

    # The user keeps matched rows in source order (Hey Jude, Get Lucky, Señorita).
    selected = [r["candidates"][0]["id"] for r in job["rows"] if r["status"] == "matched"]
    created = client.post(
        f"/api/import/{job['id']}/create",
        json={"name": "Road Trip", "song_ids": selected, "public": True},
        headers={"X-CSRF-Token": csrf},
    )
    assert created.status_code == 200, created.text
    body = created.json()
    pl = nav.playlists[body["id"]]
    assert pl["owner"] == "alice" and pl["public"] is True
    assert pl["songs"] == ["s2", "s1", "s3"]
    assert body["url"] == f"https://music.example.com/app/#/playlist/{body['id']}/show"
    assert body["added"] == 3

    # Append to the same playlist.
    appended = client.post(
        f"/api/import/{job['id']}/create",
        json={"name": "Road Trip", "song_ids": ["s4"], "append_to": body["id"]},
        headers={"X-CSRF-Token": csrf},
    )
    assert appended.status_code == 200
    assert nav.playlists[body["id"]]["songs"] == ["s2", "s1", "s3", "s4"]


def test_create_rejects_foreign_song_ids(client: TestClient) -> None:
    csrf = login(client)
    job_id = client.post(
        "/api/import", json={"url": SP_URL}, headers={"X-CSRF-Token": csrf}
    ).json()["id"]
    wait_for_job(client, job_id)
    resp = client.post(
        f"/api/import/{job_id}/create",
        json={"name": "x", "song_ids": ["s999"]},
        headers={"X-CSRF-Token": csrf},
    )
    assert resp.status_code == 400


def test_sse_progress_stream(client: TestClient) -> None:
    csrf = login(client)
    job_id = client.post(
        "/api/import", json={"url": SP_URL}, headers={"X-CSRF-Token": csrf}
    ).json()["id"]
    with client.stream("GET", f"/api/import/{job_id}/events") as resp:
        assert resp.headers["content-type"].startswith("text/event-stream")
        events = [line for line in resp.iter_lines() if line.startswith("data: ")]
    assert '"state": "done"' in events[-1]


def test_invalid_url_reports_error(client: TestClient) -> None:
    csrf = login(client)
    job_id = client.post(
        "/api/import", json={"url": "https://evil.example.com/x"}, headers={"X-CSRF-Token": csrf}
    ).json()["id"]
    job = wait_for_job(client, job_id)
    assert job["state"] == "error" and "Spotify" in job["error"]


def test_csrf_required_for_state_changes(client: TestClient) -> None:
    login(client)
    assert client.post("/api/import", json={"url": SP_URL}).status_code == 403
    assert (
        client.post(
            "/api/import", json={"url": SP_URL}, headers={"X-CSRF-Token": "forged"}
        ).status_code
        == 403
    )
    assert client.post("/api/logout", json={}).status_code == 403


def test_login_requires_json(client: TestClient) -> None:
    resp = client.post("/api/login", data={"username": "alice", "password": "secret"})
    assert resp.status_code == 422


def test_cookie_flags_and_logout(client: TestClient) -> None:
    resp = client.post("/api/login", json={"username": "alice", "password": "secret"})
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith("__Host-npi_session=")
    for flag in ("HttpOnly", "Secure", "SameSite=strict", "Path=/"):
        assert flag.lower() in cookie.lower()
    assert "secret" not in cookie
    csrf = resp.json()["csrf_token"]
    assert client.post("/api/logout", json={}, headers={"X-CSRF-Token": csrf}).status_code == 200
    assert client.get("/api/playlists").status_code == 401


def test_wrong_password_and_rate_limit(client: TestClient) -> None:
    for _ in range(5):
        resp = client.post(
            "/api/login",
            json={"username": "alice", "password": "bad"},
            headers={"CF-Connecting-IP": "198.51.100.1"},
        )
        assert resp.status_code == 401
    locked = client.post(
        "/api/login",
        json={"username": "alice", "password": "secret"},
        headers={"CF-Connecting-IP": "198.51.100.1"},
    )
    assert locked.status_code == 429 and int(locked.headers["retry-after"]) > 0
    login(client, ip="198.51.100.2")


def test_navidrome_down(client: TestClient, nav: FakeNavidrome) -> None:
    nav.down = True
    resp = client.post("/api/login", json={"username": "alice", "password": "secret"})
    assert resp.status_code == 503
    assert "unreachable" in resp.json()["error"]


def test_playlist_manager_only_sees_own_playlists(client: TestClient, nav: FakeNavidrome) -> None:
    mine = nav.add_playlist("alice", "Mine", ["s1", "s2", "s3"])
    bobs_public = nav.add_playlist("bob", "Bob Public", ["s1"], public=True)
    bobs_private = nav.add_playlist("bob", "Bob Private", ["s2"])
    csrf = login(client)
    h = {"X-CSRF-Token": csrf}

    names = [p["name"] for p in client.get("/api/playlists").json()["playlists"]]
    assert names == ["Mine"]
    assert client.get(f"/api/playlists/{bobs_public}").status_code == 404
    assert client.get(f"/api/playlists/{bobs_private}").status_code == 404
    assert client.delete(f"/api/playlists/{bobs_public}", headers=h).status_code == 404
    assert bobs_public in nav.playlists

    detail = client.get(f"/api/playlists/{mine}").json()
    assert [t["id"] for t in detail["tracks"]] == ["s1", "s2", "s3"]

    assert (
        client.patch(
            f"/api/playlists/{mine}", json={"name": "Renamed", "public": True}, headers=h
        ).status_code
        == 200
    )
    assert nav.playlists[mine]["name"] == "Renamed" and nav.playlists[mine]["public"]

    assert (
        client.put(
            f"/api/playlists/{mine}/tracks", json={"song_ids": ["s3", "s1", "s2"]}, headers=h
        ).status_code
        == 200
    )
    assert nav.playlists[mine]["songs"] == ["s3", "s1", "s2"]
    assert (
        client.put(
            f"/api/playlists/{mine}/tracks", json={"song_ids": ["s3", "s1"]}, headers=h
        ).status_code
        == 409
    )

    stale = client.post(
        f"/api/playlists/{mine}/remove", json={"entries": [{"index": 0, "id": "s1"}]}, headers=h
    )
    assert stale.status_code == 409
    removed = client.post(
        f"/api/playlists/{mine}/remove", json={"entries": [{"index": 1, "id": "s1"}]}, headers=h
    )
    assert removed.status_code == 200
    assert nav.playlists[mine]["songs"] == ["s3", "s2"]

    assert client.delete(f"/api/playlists/{mine}", headers=h).status_code == 200
    assert mine not in nav.playlists


def test_security_headers_and_no_docs(client: TestClient) -> None:
    resp = client.get("/healthz")
    assert resp.json() == {"status": "ok"}
    assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
    assert "script-src 'self'" in resp.headers["content-security-policy"]
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["referrer-policy"] == "no-referrer"
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert client.get(path).status_code == 404
    index = client.get("/")
    assert index.status_code == 200 and '<script src="/app.js"' in index.text


def test_body_size_limit(client: TestClient) -> None:
    resp = client.post(
        "/api/login", content=b"x" * (300 * 1024), headers={"content-type": "application/json"}
    )
    assert resp.status_code == 413


def test_track_limit_enforced(nav: FakeNavidrome) -> None:
    tracks = [SourceTrack(f"Song {i}", ["A"]) for i in range(5)]
    provider = FakeProvider(SourcePlaylist("Big", tracks))
    app = create_app(
        make_settings(max_playlist_tracks=3),
        navidrome_transport=nav.transport,
        providers=lambda s: provider,
        subsonic_backoff_s=0,
    )
    with TestClient(app, base_url="https://testserver") as c:
        csrf = login(c)
        job_id = c.post("/api/import", json={"url": SP_URL}, headers={"X-CSRF-Token": csrf}).json()[
            "id"
        ]
        job = wait_for_job(c, job_id)
    assert job["total"] == 3
    assert any("more than 3 tracks" in w for w in job["warnings"])
