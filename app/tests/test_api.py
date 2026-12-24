"""HTTP handler tests for ``main`` using mocked ``web.Request`` (no TestServer)."""

from __future__ import annotations

import json
import os
import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import main


@pytest.fixture
def mock_dqueue(monkeypatch):
    d = MagicMock()
    d.initialize = AsyncMock(return_value=None)
    d.add_music = AsyncMock(return_value={"status": "ok"})
    d.retry = AsyncMock(return_value={"status": "ok"})
    d.cancel = AsyncMock(return_value={"status": "ok"})
    d.clear = AsyncMock(return_value={"status": "ok"})
    d.start_pending = AsyncMock(return_value={"status": "ok"})
    d.cancel_add = MagicMock()
    d.queue = MagicMock()
    d.done = MagicMock()
    d.pending = MagicMock()
    d.queue.saved_items = MagicMock(return_value=[])
    d.done.saved_items = MagicMock(return_value=[])
    d.pending.saved_items = MagicMock(return_value=[])
    d.queue.items = MagicMock(return_value=[])
    d.done.items = MagicMock(return_value=[])
    d.pending.items = MagicMock(return_value=[])
    d.get = MagicMock(return_value=([], []))
    monkeypatch.setattr(main, "dqueue", d)
    return d


def _json_request(body: dict | None):
    req = MagicMock(spec=web.Request)
    req.json = AsyncMock(return_value=body)
    return req


@pytest.mark.asyncio
async def test_add_ok(mock_dqueue):
    resp = await main.add(_json_request({"url": " https://example.com/watch?v=1 "}))
    assert resp.status == 200
    assert json.loads(resp.text)["status"] == "ok"
    mock_dqueue.add_music.assert_awaited_once_with("https://example.com/watch?v=1")


@pytest.mark.asyncio
async def test_add_ignores_every_old_option(mock_dqueue):
    """Including ones that used to be refused, such as a clip that ends before it starts."""
    resp = await main.add(_json_request({
        "url": "https://example.com/watch?v=1", "download_type": "video", "codec": 7, "format": "nope",
        "quality": None, "folder": "x", "clip_start": 90, "clip_end": 66, "sponsorblock": "maybe",
        "ytdl_options_presets": ["missing"], "ytdl_options_overrides": "not json", "auto_start": False,
    }))
    assert resp.status == 200
    mock_dqueue.add_music.assert_awaited_once_with("https://example.com/watch?v=1")


@pytest.mark.parametrize("url, expected", [
    ("https://www.youtube.com/watch?v=abc&t=90", "https://www.youtube.com/watch?v=abc"),
    ("https://youtu.be/abc?t=1m30s", "https://youtu.be/abc"),
    ("https://music.youtube.com/watch?v=abc&t=90&list=RD", "https://music.youtube.com/watch?v=abc&list=RD"),
    ("https://www.youtube.com/watch?v=abc", "https://www.youtube.com/watch?v=abc"),
    ("https://example.com/watch?v=abc&t=90", "https://example.com/watch?v=abc&t=90"),
    ("https://notyoutube.com/?t=90", "https://notyoutube.com/?t=90"),
])
def test_timestamps_are_stripped_from_youtube_links_only(url, expected):
    assert main._strip_timestamp(url) == expected


@pytest.mark.asyncio
async def test_retry_passes_failed_download_id(mock_dqueue):
    req = _json_request({"id": "https://example.com/watch?v=1"})
    resp = await main.retry(req)
    assert resp.status == 200
    mock_dqueue.retry.assert_awaited_once_with("https://example.com/watch?v=1")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"id": ""}, {"id": ["a"]}, {"ids": ["a"]}])
async def test_retry_rejects_missing_or_non_string_id(mock_dqueue, body):
    with pytest.raises(web.HTTPBadRequest):
        await main.retry(_json_request(body))
    mock_dqueue.retry.assert_not_awaited()


@pytest.mark.asyncio
async def test_add_missing_url_returns_400(mock_dqueue):
    req = _json_request({"download_type": "video", "quality": "best", "format": "any"})
    with pytest.raises(web.HTTPBadRequest):
        await main.add(req)
    mock_dqueue.add.assert_not_called()


@pytest.mark.asyncio
async def test_add_invalid_json_body(mock_dqueue):
    req = MagicMock(spec=web.Request)
    req.json = AsyncMock(side_effect=json.JSONDecodeError("msg", "", 0))
    with pytest.raises(web.HTTPBadRequest):
        await main.add(req)


@pytest.mark.asyncio
async def test_delete_missing_ids(mock_dqueue):
    req = _json_request({"where": "queue"})
    with pytest.raises(web.HTTPBadRequest):
        await main.delete(req)


@pytest.mark.asyncio
async def test_delete_queue_calls_cancel(mock_dqueue):
    req = _json_request({"where": "queue", "ids": ["http://x"]})
    resp = await main.delete(req)
    assert resp.status == 200
    mock_dqueue.cancel.assert_awaited_once_with(["http://x"])


@pytest.mark.asyncio
async def test_delete_done_calls_clear_without_delete_files_defaults_false(mock_dqueue):
    req = _json_request({"where": "done", "ids": ["http://x"]})
    resp = await main.delete(req)
    assert resp.status == 200
    mock_dqueue.clear.assert_awaited_once_with(["http://x"], delete_files=False)


@pytest.mark.asyncio
async def test_delete_done_calls_clear_with_delete_files_true(mock_dqueue):
    req = _json_request({"where": "done", "ids": ["http://x"], "delete_files": True})
    resp = await main.delete(req)
    assert resp.status == 200
    mock_dqueue.clear.assert_awaited_once_with(["http://x"], delete_files=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_value", ["yes", 1])
async def test_delete_rejects_non_boolean_delete_files(mock_dqueue, bad_value):
    req = _json_request({"where": "done", "ids": ["http://x"], "delete_files": bad_value})
    with pytest.raises(web.HTTPBadRequest):
        await main.delete(req)
    mock_dqueue.cancel.assert_not_awaited()
    mock_dqueue.clear.assert_not_awaited()


@pytest.mark.asyncio
async def test_start_pending(mock_dqueue):
    req = _json_request({"ids": ["a"]})
    resp = await main.start(req)
    assert resp.status == 200
    mock_dqueue.start_pending.assert_awaited_once_with(["a"])


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"ids": "abc"}, {"ids": []}, {"ids": [1, 2]}])
async def test_start_rejects_malformed_ids(mock_dqueue, body):
    req = _json_request(body)
    with pytest.raises(web.HTTPBadRequest):
        await main.start(req)
    mock_dqueue.start_pending.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"where": "queue"},
        {"where": "queue", "ids": "abc"},
        {"where": "queue", "ids": []},
        {"where": "queue", "ids": [1, 2]},
    ],
)
async def test_delete_rejects_malformed_ids(mock_dqueue, body):
    req = _json_request(body)
    with pytest.raises(web.HTTPBadRequest):
        await main.delete(req)
    mock_dqueue.cancel.assert_not_awaited()
    mock_dqueue.clear.assert_not_awaited()


@pytest.mark.asyncio
async def test_history_shape(mock_dqueue):
    req = MagicMock(spec=web.Request)
    resp = await main.history(req)
    assert resp.status == 200
    data = json.loads(resp.text)
    assert set(data.keys()) == {"done", "queue", "pending"}


@pytest.mark.asyncio
async def test_history_reads_in_memory_queues_not_disk_state(mock_dqueue):
    fake_queue_dl = MagicMock()
    fake_queue_dl.info = {"id": "q1", "title": "Queued"}
    fake_done_dl = MagicMock()
    fake_done_dl.info = {"id": "d1", "title": "Done"}
    fake_pending_dl = MagicMock()
    fake_pending_dl.info = {"id": "p1", "title": "Pending"}
    mock_dqueue.queue.items.return_value = [("q1", fake_queue_dl)]
    mock_dqueue.done.items.return_value = [("d1", fake_done_dl)]
    mock_dqueue.pending.items.return_value = [("p1", fake_pending_dl)]

    req = MagicMock(spec=web.Request)
    resp = await main.history(req)
    assert resp.status == 200
    data = json.loads(resp.text)
    assert [item["id"] for item in data["queue"]] == ["q1"]
    assert [item["id"] for item in data["done"]] == ["d1"]
    assert [item["id"] for item in data["pending"]] == ["p1"]
    mock_dqueue.queue.saved_items.assert_not_called()
    mock_dqueue.done.saved_items.assert_not_called()
    mock_dqueue.pending.saved_items.assert_not_called()


@pytest.mark.asyncio
async def test_version_json(mock_dqueue):
    req = MagicMock(spec=web.Request)
    resp = await main.version(req)
    assert resp.status == 200
    body = json.loads(resp.text)
    assert "yt-dlp" in body and "version" in body


@pytest.mark.asyncio
async def test_cookie_status(mock_dqueue):
    req = MagicMock(spec=web.Request)
    resp = await main.cookie_status(req)
    assert resp.status == 200
    data = json.loads(resp.text)
    assert data.get("status") == "ok"
    assert "has_cookies" in data


@pytest.mark.asyncio
async def test_options_add_cors(mock_dqueue):
    req = MagicMock(spec=web.Request)
    resp = await main.add_cors(req)
    assert resp.status == 200


@pytest.mark.asyncio
async def test_upload_cookies_missing_field(mock_dqueue):
    req = MagicMock(spec=web.Request)
    reader = MagicMock()
    field = MagicMock()
    field.name = "wrongname"
    reader.next = AsyncMock(side_effect=[field, None])
    req.multipart = AsyncMock(return_value=reader)
    resp = await main.upload_cookies(req)
    assert resp.status == 400


def test_is_within_state_dir_blocks_state_subtree():
    state_dir = main._STATE_DIR_REAL
    assert main._is_within_state_dir(state_dir)
    assert main._is_within_state_dir(os.path.join(state_dir, "cookies.txt"))
    assert main._is_within_state_dir(os.path.join(state_dir, "queue", "item.json"))


def test_is_within_state_dir_allows_sibling_downloads():
    download_dir = os.path.realpath(main.config.DOWNLOAD_DIR)
    assert not main._is_within_state_dir(os.path.join(download_dir, "video.mp4"))
    assert not main._is_within_state_dir("/tmp/unrelated/video.mp4")


@pytest.mark.asyncio
async def test_download_blocks_state_dir_files(monkeypatch):
    download_dir = Path(main.config.DOWNLOAD_DIR)
    state_dir = download_dir / ".metube"
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "cookies.txt").write_text("# Netscape HTTP Cookie File\n", encoding="utf-8")
    (download_dir / "video.mp4").write_bytes(b"video")
    # request.path is already percent-decoded by aiohttp; state_dir_guard must
    # not decode it a second time, or a filename containing a literal '%'
    # gets mangled into a false 404.
    percent_filename = "100% done.mp4"
    (download_dir / percent_filename).write_bytes(b"percent video")
    svg_filename = "poc.svg"
    (download_dir / svg_filename).write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'><script>1</script></svg>")

    monkeypatch.setattr(main.config, "STATE_DIR", str(state_dir))
    monkeypatch.setattr(main, "_STATE_DIR_REAL", os.path.realpath(str(state_dir)))

    try:
        async with TestClient(TestServer(main.app)) as client:
            blocked = await client.get("/download/.metube/cookies.txt")
            assert blocked.status == 404

            allowed = await client.get("/download/video.mp4")
            assert allowed.status == 200
            assert await allowed.read() == b"video"
            # A downloaded file is the remote site's content on MeTube's origin:
            # it must never run scripts there (an .svg or .xml can). Media
            # can't, and a sandboxed media document wouldn't play.
            assert allowed.headers["X-Content-Type-Options"] == "nosniff"
            assert "Content-Security-Policy" not in allowed.headers

            svg = await client.get("/download/" + svg_filename)
            assert svg.status == 200
            assert svg.headers["Content-Type"] == "image/svg+xml"
            assert svg.headers["Content-Security-Policy"] == "sandbox"

            # The app itself is not sandboxed.
            index = await client.get("/")
            assert "Content-Security-Policy" not in index.headers

            percent_resp = await client.get("/download/" + quote(percent_filename))
            assert percent_resp.status == 200
            assert await percent_resp.read() == b"percent video"
    finally:
        (state_dir / "cookies.txt").unlink(missing_ok=True)
        (download_dir / "video.mp4").unlink(missing_ok=True)
        (download_dir / percent_filename).unlink(missing_ok=True)
        (download_dir / svg_filename).unlink(missing_ok=True)
        state_dir.rmdir()

# --- CORS (issue #155) -------------------------------------------------------
#
# The security property under test: credentials are granted only to an origin
# the operator named explicitly, and never under the '*' wildcard. Each test
# builds a fresh Application because main.app binds to the first event loop
# that runs it; the logic under test lives entirely in main.on_prepare, and the
# real main.add_cors preflight handler is mounted so the preflight path is the
# production one.

async def _cors_version(request):
    return web.Response(text="v")


def _cors_app():
    app = web.Application()
    app.router.add_route("OPTIONS", "/add", main.add_cors)
    app.router.add_get("/version", _cors_version)
    app.on_response_prepare.append(main.on_prepare)
    return app


async def _cors_headers(monkeypatch, origins, origin, path="/add", method="OPTIONS"):
    monkeypatch.setattr(main, "_cors_origins", origins)
    async with TestClient(TestServer(_cors_app())) as client:
        resp = await client.request(
            method, path,
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "content-type,authorization",
            },
        )
        return resp.headers


@pytest.mark.asyncio
async def test_cors_listed_origin_gets_credentials(monkeypatch):
    h = await _cors_headers(monkeypatch, ["https://www.youtube.com"], "https://www.youtube.com")
    assert h["Access-Control-Allow-Origin"] == "https://www.youtube.com"
    assert h["Access-Control-Allow-Credentials"] == "true"
    assert "Authorization" in h["Access-Control-Allow-Headers"]
    assert "Origin" in h["Vary"]


@pytest.mark.asyncio
async def test_cors_wildcard_never_grants_credentials(monkeypatch):
    h = await _cors_headers(monkeypatch, ["*"], "https://evil.example")
    # The wildcard still reflects the origin, exactly as before...
    assert h["Access-Control-Allow-Origin"] == "https://evil.example"
    # ...but must not hand out the user's session, nor let a page attempt
    # credentials of its own.
    assert "Access-Control-Allow-Credentials" not in h
    assert h["Access-Control-Allow-Headers"] == "Content-Type"


@pytest.mark.asyncio
async def test_cors_wildcard_mixed_with_named_origin_still_denies_credentials(monkeypatch):
    # '*' anywhere in the list disables credentials for everyone in it, so a
    # stray wildcard cannot silently widen a named grant.
    h = await _cors_headers(monkeypatch, ["*", "https://www.youtube.com"], "https://www.youtube.com")
    assert h["Access-Control-Allow-Origin"] == "https://www.youtube.com"
    assert "Access-Control-Allow-Credentials" not in h
    assert h["Access-Control-Allow-Headers"] == "Content-Type"


@pytest.mark.asyncio
async def test_cors_unlisted_origin_gets_nothing(monkeypatch):
    h = await _cors_headers(monkeypatch, ["https://www.youtube.com"], "https://evil.example")
    assert "Access-Control-Allow-Origin" not in h
    assert "Access-Control-Allow-Credentials" not in h


@pytest.mark.asyncio
async def test_cors_disabled_by_default(monkeypatch):
    h = await _cors_headers(monkeypatch, [], "https://www.youtube.com")
    assert "Access-Control-Allow-Origin" not in h
    assert "Access-Control-Allow-Credentials" not in h


@pytest.mark.asyncio
async def test_cors_credentials_apply_to_actual_response_not_just_preflight(monkeypatch):
    # The browser checks Allow-Credentials on the real response too, so a
    # preflight-only grant would still fail.
    h = await _cors_headers(
        monkeypatch, ["https://www.youtube.com"], "https://www.youtube.com",
        path="/version", method="GET")
    assert h["Access-Control-Allow-Credentials"] == "true"


@pytest.mark.asyncio
async def test_cors_origin_match_is_exact(monkeypatch):
    # Substring or suffix matching here would be a bypass.
    for impostor in (
        "https://www.youtube.com.evil.example",
        "https://evilwww.youtube.com",
        "http://www.youtube.com",
        "https://www.youtube.com:8443",
    ):
        h = await _cors_headers(monkeypatch, ["https://www.youtube.com"], impostor)
        assert "Access-Control-Allow-Origin" not in h, impostor
        assert "Access-Control-Allow-Credentials" not in h, impostor


@pytest.mark.asyncio
async def test_cors_null_origin_is_not_trusted(monkeypatch):
    # Sandboxed iframes and some file:// contexts send Origin: null.
    h = await _cors_headers(monkeypatch, ["https://www.youtube.com"], "null")
    assert "Access-Control-Allow-Origin" not in h
    assert "Access-Control-Allow-Credentials" not in h


@pytest.mark.asyncio
async def test_cors_vary_appends_to_existing_value(monkeypatch):
    # Static responses can already carry a Vary; clobbering it would break
    # content negotiation.
    monkeypatch.setattr(main, "_cors_origins", ["https://www.youtube.com"])

    async def handler(request):
        return web.Response(text="x", headers={"Vary": "Accept-Encoding"})

    app = web.Application()
    app.router.add_get("/v", handler)
    app.on_response_prepare.append(main.on_prepare)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/v", headers={"Origin": "https://www.youtube.com"})
        assert resp.headers["Vary"] == "Accept-Encoding, Origin"


# --- Cross-origin request forgery -----------------------------------------
#
# CORS decides only whether a page may read a response. A cross-site
# text/plain or multipart POST needs no preflight, so without an origin check
# it reached the handler and acted, carrying whatever credentials the browser
# held. cross_origin_guard refuses those before they act; the WebSocket gets
# the same policy through _socketio_origin_allowed.

async def _guarded_post(request):
    return web.Response(text="acted")


def _guarded_app():
    app = web.Application(middlewares=[main.cross_origin_guard])
    app.router.add_post("/add", _guarded_post)
    app.router.add_get("/history", _guarded_post)
    return app


async def _guarded_status(monkeypatch, origins, headers, method="POST", path="/add"):
    monkeypatch.setattr(main, "_cors_origins", origins)
    async with TestClient(TestServer(_guarded_app())) as client:
        resp = await client.request(method, path, data='{"url": "x"}', headers=headers)
        return resp.status


_CROSS_SITE = {"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site",
               "Content-Type": "text/plain"}


@pytest.mark.asyncio
async def test_cross_site_post_is_refused(monkeypatch):
    # The advisory's proof of concept: a text/plain POST from another site.
    assert await _guarded_status(monkeypatch, [], _CROSS_SITE) == 403


@pytest.mark.asyncio
async def test_refusal_is_readable_by_the_refused_page(monkeypatch):
    # A bookmarklet on an unlisted site must be able to tell "refused" from
    # "MeTube is down", and one sent with credentials can only read a response
    # that allows them.
    monkeypatch.setattr(main, "_cors_origins", [])
    async with TestClient(TestServer(_guarded_app())) as client:
        resp = await client.post("/add", data="{}", headers=_CROSS_SITE)
        assert resp.status == 403
        assert resp.headers["Access-Control-Allow-Origin"] == "https://evil.example"
        assert resp.headers["Access-Control-Allow-Credentials"] == "true"
        assert "CORS_ALLOWED_ORIGINS" in await resp.text()
        assert "acted" not in await resp.text()


@pytest.mark.asyncio
async def test_same_site_sibling_post_is_refused(monkeypatch):
    # A sibling subdomain shares SameSite=Lax cookies with MeTube, so the
    # cookie's own protection does not cover it.
    headers = {**_CROSS_SITE, "Origin": "https://evil.home.example", "Sec-Fetch-Site": "same-site"}
    assert await _guarded_status(monkeypatch, [], headers) == 403


@pytest.mark.asyncio
async def test_same_origin_post_is_allowed(monkeypatch):
    headers = {"Origin": "https://metube.example", "Sec-Fetch-Site": "same-origin"}
    assert await _guarded_status(monkeypatch, [], headers) == 200


@pytest.mark.asyncio
async def test_non_browser_post_is_allowed(monkeypatch):
    # curl, the iOS shortcut and Raycast send neither header.
    assert await _guarded_status(monkeypatch, [], {}) == 200


@pytest.mark.asyncio
async def test_named_origin_post_is_allowed(monkeypatch):
    # A bookmarklet runs in the page it was clicked on, so it is cross-site by
    # construction; naming that site in CORS_ALLOWED_ORIGINS is what admits it.
    headers = {**_CROSS_SITE, "Origin": "https://www.youtube.com"}
    assert await _guarded_status(monkeypatch, ["https://www.youtube.com"], headers) == 200
    assert await _guarded_status(monkeypatch, ["https://www.youtube.com"], _CROSS_SITE) == 403


@pytest.mark.asyncio
async def test_wildcard_admits_any_origin(monkeypatch):
    # '*' is what the README tells extension users to set; it keeps working.
    assert await _guarded_status(monkeypatch, ["*"], _CROSS_SITE) == 200


@pytest.mark.asyncio
async def test_cross_site_get_is_not_blocked(monkeypatch):
    # Safe methods change nothing; reading is CORS's job.
    assert await _guarded_status(monkeypatch, [], _CROSS_SITE, method="GET", path="/history") == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("headers, expected", [
    # Browsers without Sec-Fetch-Site fall back to comparing Origin with Host.
    ({"Origin": "http://metube.example:8081", "Host": "metube.example:8081"}, 200),
    ({"Origin": "https://evil.example", "Host": "metube.example:8081"}, 403),
    # A reverse proxy that rewrites Host usually passes the original along.
    ({"Origin": "https://metube.example", "Host": "127.0.0.1:8081",
      "X-Forwarded-Host": "metube.example"}, 200),
    ({"Origin": "null", "Host": "metube.example"}, 403),
])
async def test_legacy_browser_origin_falls_back_to_host(monkeypatch, headers, expected):
    assert await _guarded_status(monkeypatch, [], headers) == expected


@pytest.fixture
def mock_browse(monkeypatch):
    m = AsyncMock(return_value={"status": "ok", "title": "L", "entries": []})
    monkeypatch.setattr(main, "browse_playlist", m)
    return m


@pytest.mark.asyncio
async def test_browse_returns_helper_result_and_passes_args(mock_browse, monkeypatch):
    expected = {
        "status": "ok",
        "title": "L",
        "entries": [{"url": "https://example.com/a", "title": "A", "duration": 3}],
    }
    mock_browse.return_value = expected
    req = _json_request(
        {
            "url": "  https://example.com/pl  ",
            "playlist_item_limit": "7",
        }
    )
    resp = await main.browse(req)
    assert resp.status == 200
    assert json.loads(resp.text) == expected
    mock_browse.assert_awaited_once_with(
        main.config, "https://example.com/pl", 0
    )


@pytest.mark.asyncio
async def test_browse_defaults_limit_from_config(mock_browse, monkeypatch):
    monkeypatch.setattr(main.config, "DEFAULT_OPTION_PLAYLIST_ITEM_LIMIT", 25)
    resp = await main.browse(_json_request({"url": "https://example.com/pl"}))
    assert resp.status == 200
    call = mock_browse.await_args
    assert call.args[1:] == ("https://example.com/pl", 25)


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{}, {"url": ""}, {"url": "   "}, {"url": None}])
async def test_browse_requires_url(mock_browse, body):
    with pytest.raises(web.HTTPBadRequest):
        await main.browse(_json_request(body))
    mock_browse.assert_not_awaited()


def test_browse_route_is_registered_on_the_real_app():
    registered = {
        (r.method, r.resource.canonical)
        for r in main.app.router.routes()
        if r.resource is not None
    }
    path = main.config.URL_PREFIX + "browse"
    assert ("POST", path) in registered
    assert ("OPTIONS", path) in registered


def test_guard_is_installed_on_the_real_app():
    assert main.cross_origin_guard in main.app.middlewares
    assert main.sio.eio.cors_allowed_origins is main._socketio_origin_allowed


async def _socketio_handshake_status(monkeypatch, origins, headers):
    import socketio

    monkeypatch.setattr(main, "_cors_origins", origins)
    sio = socketio.AsyncServer(cors_allowed_origins=main._socketio_origin_allowed)
    app = web.Application()
    sio.attach(app)
    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/socket.io/?EIO=4&transport=polling", headers=headers)
        return resp.status


@pytest.mark.asyncio
async def test_socketio_refuses_cross_site_connection(monkeypatch):
    # Browsers apply no CORS to WebSockets: accepting this handshake would let
    # any page read the queue, history and configuration.
    assert await _socketio_handshake_status(monkeypatch, [], _CROSS_SITE) == 400


@pytest.mark.asyncio
async def test_socketio_accepts_own_ui_when_origins_are_named(monkeypatch):
    # With a bare list, engine.io admitted only the listed origins, so naming a
    # bookmarklet's site locked MeTube's own UI out of its socket.
    headers = {"Origin": "https://metube.example", "Sec-Fetch-Site": "same-origin"}
    assert await _socketio_handshake_status(monkeypatch, ["https://www.youtube.com"], headers) == 200


# Issue #1085: browsers send Sec-Fetch-Site only to HTTPS or localhost, so a
# plain-HTTP LAN instance is judged by Origin vs Host alone, and a proxy that
# rewrites Host (nginx `Host $host` drops the port) makes the UI's own
# requests look cross-origin. The check stays strict; the log says why.
_PROXIED_PLAIN_HTTP_UI = {"Origin": "http://192.168.1.100:6510", "Host": "192.168.1.100"}


def _refusal_logs(caplog):
    return [r.getMessage() for r in caplog.records if "Refused cross-origin" in r.getMessage()]


@pytest.mark.asyncio
async def test_host_rewriting_proxy_refusal_explains_the_proxy(monkeypatch, caplog):
    caplog.set_level("WARNING", logger="main")
    assert await _guarded_status(monkeypatch, [], _PROXIED_PLAIN_HTTP_UI) == 403
    [msg] = _refusal_logs(caplog)
    assert "POST /add from http://192.168.1.100:6510" in msg
    assert "addressed to Host 192.168.1.100." in msg
    assert "proxy_set_header Host $http_host" in msg


@pytest.mark.asyncio
async def test_host_rewriting_proxy_passes_with_forwarded_host(monkeypatch):
    headers = {**_PROXIED_PLAIN_HTTP_UI, "X-Forwarded-Host": "192.168.1.100:6510"}
    assert await _guarded_status(monkeypatch, [], headers) == 200


@pytest.mark.asyncio
async def test_listing_the_ui_address_admits_it(monkeypatch):
    # What the reporter did, and what the log suggests as the alternative.
    assert await _guarded_status(monkeypatch, ["http://192.168.1.100:6510"], _PROXIED_PLAIN_HTTP_UI) == 200


@pytest.mark.asyncio
async def test_cross_site_refusal_keeps_the_bookmarklet_hint(monkeypatch, caplog):
    caplog.set_level("WARNING", logger="main")
    assert await _guarded_status(monkeypatch, [], _CROSS_SITE) == 403
    [msg] = _refusal_logs(caplog)
    assert "If this is a bookmarklet or extension you use" in msg
    assert "proxy" not in msg


@pytest.mark.asyncio
async def test_socketio_refusal_is_logged_once_with_the_hint(monkeypatch, caplog):
    caplog.set_level("WARNING", logger="main")
    assert await _socketio_handshake_status(monkeypatch, [], _PROXIED_PLAIN_HTTP_UI) == 400
    [msg] = _refusal_logs(caplog)
    assert "Socket.IO connection from http://192.168.1.100:6510" in msg
    assert "proxy_set_header Host $http_host" in msg


@pytest.mark.asyncio
async def test_connect_builds_payload_on_the_event_loop(mock_dqueue, monkeypatch):
    """The connect handler must run ``dqueue.get()`` and the serializer inline
    on the event loop, not in a worker thread. A thread would iterate the queue
    dicts while the loop mutates them (``RuntimeError: dictionary changed size
    during iteration`` -> the client gets no ``all`` event), and the encoder
    reads ``DownloadInfo`` objects the progress hooks are updating.
    ``_save_dict_async`` serializes on the loop for exactly this reason; the
    connect payload follows that pattern."""
    emitted = []

    async def fake_emit(event, data=None, to=None):
        emitted.append((event, data))

    monkeypatch.setattr(main.sio, 'emit', fake_emit)
    monkeypatch.setattr(main.config, 'YTDL_OPTIONS_FILE', '')

    loop = asyncio.get_running_loop()
    offloaded = []
    original_run_in_executor = loop.run_in_executor

    async def spy_run_in_executor(executor, func, *args):
        offloaded.append(func)
        return await original_run_in_executor(executor, func, *args)

    monkeypatch.setattr(loop, 'run_in_executor', spy_run_in_executor)

    await main.connect('sid-1', {})

    # Nothing was dispatched to a worker thread: the payload gather+serialize
    # ran on the loop (and with YTDL_OPTIONS_FILE off, the
    # background finish task has no work either).
    assert offloaded == []
    # ...and the connect still delivered its catalog to the client.
    assert 'configuration' in [e for e, _ in emitted]


@pytest.mark.asyncio
async def test_connect_emits_all_first_and_preserves_the_two_tuple_payload(mock_dqueue, monkeypatch):
    """The UI's ``'all'`` handler indexes ``data[0]`` (in-flight) and
    ``data[1]`` (history); the 2-tuple shape is load-bearing. ``'all'`` also
    has to lead, so the client's state is populated before any event that
    depends on it."""
    emitted = []

    async def fake_emit(event, data=None, to=None):
        emitted.append((event, data))

    # One in-flight and one finished entry so the 2-tuple is observable.
    mock_dqueue.get = MagicMock(return_value=([{"id": "q"}], [{"id": "d"}]))
    monkeypatch.setattr(main.sio, 'emit', fake_emit)
    monkeypatch.setattr(main.config, 'YTDL_OPTIONS_FILE', '')

    await main.connect('sid-1', {})

    events = [e for e, _ in emitted]
    assert events[0] == 'all'
    all_payload = json.loads(dict(emitted)['all'])
    # [[in-flight], [history]] -- exactly the historical shape.
    assert list(all_payload) == [[{"id": "q"}], [{"id": "d"}]]


@pytest.mark.asyncio
async def test_connect_dispatches_slow_finish_events_off_the_ack_path(mock_dqueue, monkeypatch):
    """The socket.io connect ACK is sent only when the ``connect`` handler
    returns, so the ``ytdl_options_changed`` emit, which touches the file
    system, must not be awaited inline. It follows from a background task."""
    emitted = []

    async def fake_emit(event, data=None, to=None):
        emitted.append(event)

    called = []

    def slow_options_time():
        called.append(True)
        return {"success": True, "msg": "", "update_time": 1}

    monkeypatch.setattr(main.sio, 'emit', fake_emit)
    monkeypatch.setattr(main.config, 'YTDL_OPTIONS_FILE', 'options.json')
    monkeypatch.setattr(main, 'get_options_update_time', slow_options_time)

    await main.connect('sid-1', {})

    assert not called
    assert emitted == ['all', 'configuration']

    for _ in range(100):
        if 'ytdl_options_changed' in emitted:
            break
        await asyncio.sleep(0.01)
    assert emitted == ['all', 'configuration', 'ytdl_options_changed']


@pytest.mark.parametrize("content_type, sandboxed", [
    ("video/mp4", False),
    ("audio/mpeg", False),
    ("image/jpeg", False),
    ("image/webp", False),
    ("image/svg+xml", True),
    ("application/xml", True),
    ("text/html", True),
    ("text/plain", True),
    ("application/octet-stream", True),
])
def test_downloads_that_can_run_scripts_are_sandboxed(content_type, sandboxed):
    assert main._sandbox_download(content_type) is sandboxed


@pytest.mark.asyncio
@pytest.mark.parametrize("name, first, revalidated", [
    ("clip.mp4", None, ""),
    ("song.mp3", None, ""),
    ("cover.jpg", None, ""),
    ("drawing.svg", "sandbox", "sandbox"),
    ("feed.xml", "sandbox", "sandbox"),
    ("clip.mp4.gz", "sandbox", "sandbox"),
    ("no_extension", "sandbox", "sandbox"),
])
async def test_revalidated_download_keeps_its_policy(tmp_path, name, first, revalidated):
    """Issue #1150: a browser merges a 304's headers into its cached copy, so a
    'sandbox' policy on a video's 304 stopped it from playing a second time."""
    (tmp_path / name).write_bytes(b"content")
    app = web.Application()
    app.router.add_static(main.config.URL_PREFIX + "download/", tmp_path)
    app.on_response_prepare.append(main.download_headers)

    async with TestClient(TestServer(app)) as client:
        url = f"{main.config.URL_PREFIX}download/{name}"
        full = await client.get(url)
        assert full.status == 200
        assert full.headers.get("Content-Security-Policy") == first

        cached = await client.get(url, headers={"If-None-Match": full.headers["ETag"]})
        assert cached.status == 304
        assert cached.headers.get("Content-Security-Policy") == revalidated
        assert cached.headers["X-Content-Type-Options"] == "nosniff"
