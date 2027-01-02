"""Stopping the server while pages are open."""

from __future__ import annotations

import asyncio
import runpy
import time
from pathlib import Path

import socketio
from aiohttp import CookieJar, web
from aiohttp.test_utils import TestClient, TestServer

from tests.fake_navidrome import FakeNavidrome
from tests.http_client import Http
from tests.test_navidrome_api import login

DOCKER_KILLS_AFTER_S = 10


async def test_an_open_page_does_not_hold_up_a_stop(monkeypatch):
    """As the app itself is started, with the page's socket left open."""
    started = {}
    monkeypatch.setattr(web, "run_app", lambda app, **options: started.update(options, app=app))
    runpy.run_path(str(Path(__file__).parents[1] / "main.py"), run_name="__main__")
    main = started["app"]
    for context in main.cleanup_ctx:
        if importer := getattr(context, "__self__", None):
            importer.navidrome_transport = FakeNavidrome().transport

    server = TestServer(main)
    await server.start_server(shutdown_timeout=started.get("shutdown_timeout", 60))
    page = Http(TestClient(server, cookie_jar=CookieJar(unsafe=True)))
    await login(page)
    socket = socketio.AsyncClient(http_session=page.raw.session, reconnection=False)
    await socket.connect(str(server.make_url("/")), transports=["websocket"])
    begun = time.monotonic()
    async with asyncio.timeout(DOCKER_KILLS_AFTER_S):
        await server.runner.cleanup()
    assert time.monotonic() - begun < DOCKER_KILLS_AFTER_S / 2
    await socket.disconnect()
    await page.raw.close()
