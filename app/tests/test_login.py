"""The login in front of the whole server, tested on the real application.

One server for the module: ``main.app`` belongs to the first event loop that runs it.
"""

from __future__ import annotations

import asyncio
import os
import re
from pathlib import Path
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
import pytest_asyncio
import socketio
from aiohttp import CookieJar, web
from aiohttp.test_utils import TestClient, TestServer
from yt_dlp.cookies import YoutubeDLCookieJar

import main
from tests.fake_navidrome import FakeNavidrome
from tests.http_client import Http

pytestmark = pytest.mark.asyncio(loop_scope="module")

HTTPS = {"X-Forwarded-Proto": "https"}
CREDENTIALS = {"username": "alice", "password": "secret"}
SAFE = ("GET", "HEAD", "OPTIONS")

# Everything that answers without a login.
PUBLIC = {
    ("GET", "/"), ("GET", "/robots.txt"), ("GET", "/healthz"), ("GET", "/api/session"),
    ("POST", "/api/login"),
}


@pytest_asyncio.fixture(loop_scope="module", scope="module")
async def server():
    importer = main.navidrome_importer
    importer.navidrome_transport = FakeNavidrome().transport
    importer.subsonic_backoff_s = 0
    async with TestServer(main.app) as running:
        yield running


@pytest_asyncio.fixture(loop_scope="module")
async def visitor(server):
    client = TestClient(server, cookie_jar=CookieJar(unsafe=True))
    yield Http(client)
    await client.session.close()  # client.close() would stop the server too


@pytest_asyncio.fixture(loop_scope="module")
async def user(visitor):
    """Logged in; ``user.csrf`` holds the header a change needs."""
    reply = await visitor.post("/api/login", json=CREDENTIALS)
    assert reply.status == 200, reply.text
    visitor.csrf = {"X-CSRF-Token": reply.json()["csrf_token"]}
    return visitor


def routes():
    """Each route of the application, with its placeholders filled in."""
    found = set()
    for resource in main.app.router.resources():
        path = resource.canonical or "/"
        if isinstance(resource, web.StaticResource):
            if path != "/":  # the UI's own files
                found |= {("GET", path + "/x.mp3"), ("GET", path + "/.metube/cookies.txt")}
            continue
        path = re.sub(r"\{\w+\}", "abc", path)
        found |= {(route.method, path) for route in resource if route.method != "HEAD"}
    return found


async def test_the_route_list_is_complete():
    paths = {path for _, path in routes()}
    assert paths >= {
        "/add", "/browse", "/retry", "/cancel-add", "/delete", "/start", "/history", "/version",
        "/upload-cookies", "/delete-cookies", "/cookie-status", "/download/x.mp3",
        "/audio_download/x.mp3", "/socket.io/", "/api/import", "/api/playlists/abc",
    }
    assert routes() >= PUBLIC


async def test_every_other_route_needs_a_session(visitor):
    for method, path in sorted(routes() - PUBLIC):
        reply = await visitor.request(method, path)
        assert reply.status == 401, (method, path, reply.status)
        assert "log in" in reply.json()["error"]
        reply = await visitor.request(method, path, cookies={"npi_session": "made-up"})
        assert reply.status == 401, (method, path)


async def test_the_page_itself_needs_no_session(visitor):
    for path in ("/", "/index.html"):
        reply = await visitor.get(path)
        assert reply.status == 200 and "<html>" in reply.text
    # A browser that kept the page would go on showing the old app after an update.
    assert (await visitor.get("/")).headers["Cache-Control"] == "no-cache"
    assert (await visitor.get("/healthz")).json() == {"status": "ok"}
    assert (await visitor.get("/docs")).status == 404


async def test_every_change_needs_the_csrf_token(user, monkeypatch):
    queue = AsyncMock()
    monkeypatch.setattr(main, "dqueue", queue)
    changes = [r for r in routes() - PUBLIC if r[0] not in SAFE and r[1] != "/socket.io/"]
    assert ("POST", "/add") in changes and ("DELETE", "/api/playlists/abc") in changes
    for method, path in changes:
        for headers in ({}, {"X-CSRF-Token": "forged"}):
            reply = await user.request(method, path, json={"url": "https://x"}, headers=headers)
            assert reply.status == 403, (method, path, reply.status)
            assert "Security token" in reply.json()["error"]
    assert queue.mock_calls == []


async def test_a_logged_in_user_can_add(user, monkeypatch):
    queue = AsyncMock()
    queue.add_music.return_value = {"status": "ok"}
    monkeypatch.setattr(main, "dqueue", queue)
    reply = await user.post("/add", json={"url": "https://x"}, headers=user.csrf)
    assert reply.status == 200
    queue.add_music.assert_awaited_once_with("https://x", clip_start=None, clip_end=None)


async def test_login_over_plain_http(visitor):
    reply = await visitor.post("/api/login", json=CREDENTIALS)
    cookie = reply.headers["Set-Cookie"]
    assert cookie.startswith("npi_session=")
    assert "Secure" not in cookie
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/" in cookie
    assert "Strict-Transport-Security" not in reply.headers
    assert (await visitor.get("/history")).status == 200


async def test_login_behind_an_https_proxy(visitor):
    reply = await visitor.post("/api/login", json=CREDENTIALS, headers=HTTPS)
    cookie = reply.headers["Set-Cookie"]
    assert cookie.startswith("__Host-npi_session=")
    for flag in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/"):
        assert flag in cookie
    assert "Domain" not in cookie
    assert reply.headers["Strict-Transport-Security"]
    # The test client won't send a Secure cookie over HTTP by itself.
    sent = {**HTTPS, "Cookie": cookie.split(";")[0]}
    assert (await visitor.get("/history", headers=sent)).status == 200
    # Over HTTPS, only the cookie no other site can have set is believed.
    sent["Cookie"] = sent["Cookie"].removeprefix("__Host-")
    assert (await visitor.get("/history", headers=sent)).status == 401
    csrf = {"X-CSRF-Token": reply.json()["csrf_token"]}
    sent = {**HTTPS, **csrf, "Cookie": cookie.split(";")[0]}
    out = await visitor.post("/api/logout", headers=sent)
    assert out.status == 200
    assert out.headers["Set-Cookie"].startswith('__Host-npi_session=""') and "Secure" in out.headers["Set-Cookie"]


async def test_another_site_cannot_log_a_visitor_in(visitor):
    reply = await visitor.post("/api/login", json=CREDENTIALS, headers={"Origin": "https://evil.example"})
    assert reply.status == 403
    form = await visitor.post("/api/login", data=CREDENTIALS)
    assert form.status == 422


async def test_downloads_never_reach_the_state_directory(user, monkeypatch):
    songs = Path(main.config.DOWNLOAD_DIR)
    state = songs / ".metube"
    state.mkdir(exist_ok=True)
    files = {
        state / "cookies.txt": b"# Netscape HTTP Cookie File\n",
        songs / "song.mp3": b"song",
        # A literal % must not be decoded a second time.
        songs / "100% done.mp3": b"percent",
        songs / "poc.svg": b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>",
    }
    for path, content in files.items():
        path.write_bytes(content)
    monkeypatch.setattr(main.config, "STATE_DIR", str(state))
    monkeypatch.setattr(main, "_STATE_DIR_REAL", os.path.realpath(state))
    try:
        for prefix in ("/download/", "/audio_download/"):
            for path in (".metube/cookies.txt", ".metube", "x/../.metube/cookies.txt",
                         "%2emetube/cookies.txt", ".metube%2fcookies.txt", "/.metube/cookies.txt"):
                reply = await user.get(prefix + path)
                assert reply.status in (403, 404), (prefix, path)
                assert b"Netscape" not in reply.body

            song = await user.get(prefix + "song.mp3")
            assert (song.status, song.body) == (200, b"song")
            assert song.headers["X-Content-Type-Options"] == "nosniff"
            # Neither a sandboxed page nor the app's own policy would play it.
            assert "Content-Security-Policy" not in song.headers
            # Cloudflare would otherwise keep it, and serve it without a login.
            assert song.headers["Cache-Control"].startswith("private")

            assert (await user.get(prefix + quote("100% done.mp3"))).body == b"percent"
            svg = await user.get(prefix + "poc.svg")
            assert svg.headers["Content-Security-Policy"] == "sandbox"
    finally:
        for path in files:
            path.unlink(missing_ok=True)
        state.rmdir()


async def test_security_headers_on_every_kind_of_reply(visitor):
    for path, status in (("/", 200), ("/api/session", 200), ("/history", 401), ("/nope.js", 404)):
        reply = await visitor.get(path)
        assert reply.status == status
        assert "script-src 'self';" in reply.headers["Content-Security-Policy"]
        assert "frame-ancestors 'none'" in reply.headers["Content-Security-Policy"]
        assert reply.headers["X-Frame-Options"] == "DENY"
        assert reply.headers["Referrer-Policy"] == "no-referrer"
    assert (await visitor.get("/api/session")).headers["Cache-Control"] == "no-store"


COOKIES = (
    b"# Netscape HTTP Cookie File\n"
    b"#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t4102444800\tSID\tmade-up\n"
)


async def test_a_cookies_file_of_up_to_a_megabyte_can_be_uploaded(user, monkeypatch):
    try:
        for size, status in ((900_000, 200), (1_000_001, 400)):
            reply = await user.post("/upload-cookies", data={"cookies": COOKIES.ljust(size, b"#")}, headers=user.csrf)
            assert reply.status == status, reply.text
        assert os.path.getsize(main.COOKIES_PATH) == 900_000
        # The YouTube playlist reader uses the same file, from the next request on.
        assert main.navidrome_importer.cookiefile() == main.COOKIES_PATH
        assert (await user.get("/cookie-status")).json()["has_cookies"] is True
        assert (await user.post("/delete-cookies", headers=user.csrf)).status == 200
        assert main.navidrome_importer.cookiefile() is None
    finally:
        Path(main.COOKIES_PATH).unlink(missing_ok=True)
        main.config.remove_runtime_override("cookiefile")
    big = await user.post("/api/import", json={"url": "x" * 300_000}, headers=user.csrf)
    assert big.status == 413
    assert (await user.post("/add", data=b"x" * 2_000_000, headers=user.csrf)).status == 413


async def test_uploaded_cookies_from_an_editor_can_be_read_by_ytdlp(user):
    try:
        content = b"\xef\xbb\xbf" + COOKIES  # as Windows' Notepad can save it
        assert (await user.post("/upload-cookies", data={"cookies": content}, headers=user.csrf)).status == 200
        jar = YoutubeDLCookieJar(main.COOKIES_PATH)
        jar.load()
        assert [c.name for c in jar] == ["SID"]
    finally:
        Path(main.COOKIES_PATH).unlink(missing_ok=True)
        main.config.remove_runtime_override("cookiefile")


async def connect(server, http, transport):
    # With the visitor's cookie jar, as in a browser.
    client = socketio.AsyncClient(reconnection=False, http_session=http.raw.session)
    events = []
    client.on("all", lambda data: events.append("all"))
    await client.connect(str(server.make_url("/")), transports=[transport])
    client.events = events
    return client


async def until(condition):
    for _ in range(200):
        if condition():
            return True
        await asyncio.sleep(0.02)
    return False


@pytest.mark.parametrize("transport", ["polling", "websocket"])
async def test_sockets_need_a_session_and_close_on_logout(server, visitor, transport):
    with pytest.raises(socketio.exceptions.ConnectionError):
        await connect(server, visitor, transport)

    reply = await visitor.post("/api/login", json=CREDENTIALS)
    client = await connect(server, visitor, transport)
    try:
        assert await until(lambda: client.events == ["all"])
        assert len(main._session_sockets) == 1
        csrf = {"X-CSRF-Token": reply.json()["csrf_token"]}
        assert (await visitor.post("/api/logout", headers=csrf)).status == 200
        assert await until(lambda: not client.connected)
        assert main._session_sockets == {}
    finally:
        await client.disconnect()


async def test_an_expired_session_closes_its_sockets_but_not_the_downloads(server, user, monkeypatch):
    queue = AsyncMock()
    monkeypatch.setattr(main, "dqueue", queue)
    queue.get = lambda: ([], [])
    client = await connect(server, user, "websocket")
    try:
        store = main.navidrome_importer.sessions
        monkeypatch.setattr(store, "_ttl", -1)
        assert store.purge_expired() >= 1
        assert await until(lambda: not client.connected)
        assert queue.mock_calls == []
    finally:
        await client.disconnect()


async def test_an_open_socket_does_not_keep_a_session_alive(server, user):
    [session] = main.navidrome_importer.sessions._sessions.values()
    before = session.last_seen = session.last_seen - 100
    client = await connect(server, user, "polling")
    try:
        assert await until(lambda: client.events == ["all"])
        assert session.last_seen == before
        await user.get("/history")
        assert session.last_seen > before
    finally:
        # A polling client only stops at once when the server ends it.
        await user.post("/api/logout", headers=user.csrf)
        assert await until(lambda: not client.connected)


async def test_no_secret_reaches_the_log(user, caplog):
    caplog.set_level("DEBUG")
    await user.post("/api/login", json=CREDENTIALS)
    await user.get("/api/playlists")
    text = "\n".join(r.getMessage() for r in caplog.records if r.name.split(".")[0] != "asyncio")
    assert "secret" not in text and "t=" not in text and "&s=" not in text
