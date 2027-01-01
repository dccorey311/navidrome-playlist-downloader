"""Adds the importer and the login to the aiohttp application."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from aiohttp import web
from aiohttp.typedefs import Handler

from navidrome import api
from navidrome.config import Settings
from navidrome.imports import ImportStore
from navidrome.jobs import ImportRunner, ProviderFactory
from navidrome.providers.base import Provider
from navidrome.providers.spotify import SpotifyProvider
from navidrome.providers.youtube import (
    Extractor,
    SignedOutExtractor,
    YouTubeProvider,
    ytdlp_extract,
)
from navidrome.security import GATE, Gate, add_security_headers
from navidrome.sessions import LoginRateLimiter, SessionStore
from navidrome.subsonic import SubsonicClient
from navidrome.turn import ImportTurn
from navidrome.urls import FETCH_TIMEOUT, Source

log = logging.getLogger(__name__)

NAVIDROME_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
PURGE_INTERVAL_S = 60
SAVE_INTERVAL_S = 3


@dataclass(slots=True)
class Importer:
    """What the importer needs from its surroundings. Tests replace the network parts."""

    settings: Settings
    sessions: SessionStore
    queue: api.QueueSongs
    # The cookies file YouTube is read with, looked up per request: it can be
    # uploaded or deleted at any time.
    cookiefile: Callable[[], str | None] = lambda: None
    state_path: str | None = None  # where the imports are kept; None to keep them in memory
    navidrome_transport: httpx.AsyncBaseTransport | None = None
    outbound_transport: httpx.AsyncBaseTransport | None = None
    providers: ProviderFactory | None = None
    extract: Extractor | None = None  # yt-dlp
    subsonic_backoff_s: float = 0.4
    public_handlers: set[Handler] = field(default_factory=set)

    async def run(self, app: web.Application) -> AsyncIterator[None]:
        settings = self.settings
        async with (
            httpx.AsyncClient(timeout=NAVIDROME_TIMEOUT, transport=self.navidrome_transport) as nd,
            httpx.AsyncClient(timeout=FETCH_TIMEOUT, transport=self.outbound_transport) as out,
        ):
            subsonic = SubsonicClient(settings.navidrome_url, nd, backoff_s=self.subsonic_backoff_s)
            imports = ImportStore(self.state_path)
            self.sessions.is_busy = lambda session: imports.busy(session.creds.username)
            app[api.SERVICES] = api.Services(
                settings=settings,
                sessions=self.sessions,
                limiter=LoginRateLimiter(
                    settings.login_max_failures,
                    settings.login_window_minutes * 60,
                    settings.login_lockout_minutes * 60,
                ),
                subsonic=subsonic,
                queue=self.queue,
                turn=ImportTurn(imports),
                imports=imports,
                runner=ImportRunner(
                    subsonic=subsonic,
                    http=out,
                    providers=self.providers or self._default_providers(out),
                    max_tracks=settings.max_playlist_tracks,
                    threshold=settings.match_auto_tick_threshold,
                    extract=self.extract or SignedOutExtractor(self.cookiefile, ytdlp_extract),
                ),
            )
            loops = [
                asyncio.create_task(_purge_loop(self.sessions)),
                asyncio.create_task(_save_loop(imports)),
            ]
            log.info("Using Navidrome at %s", settings.navidrome_url)
            try:
                yield
            finally:
                for loop in loops:
                    loop.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await loop
                await _save(imports)

    def _ytdlp(self, url: str, extra: dict[str, Any]) -> dict[str, Any]:
        return ytdlp_extract(url, extra, cookiefile=self.cookiefile())

    def _default_providers(self, http: httpx.AsyncClient) -> ProviderFactory:
        spotify, youtube = SpotifyProvider(http), YouTubeProvider(self.extract or self._ytdlp)

        def factory(source: Source) -> Provider:
            return spotify if source is Source.SPOTIFY else youtube

        return factory


async def _purge_loop(sessions: SessionStore) -> None:
    while True:
        await asyncio.sleep(PURGE_INTERVAL_S)
        sessions.purge_expired()


async def _save(imports: ImportStore) -> None:
    try:
        await imports.save()
    except Exception:
        log.exception("Could not save the imports")


async def _save_loop(imports: ImportStore) -> None:
    while True:
        await asyncio.sleep(SAVE_INTERVAL_S)
        await _save(imports)


async def healthz(_request: web.Request) -> web.Response:
    return web.json_response({"status": "ok"})


def attach(
    app: web.Application,
    importer: Importer,
    *,
    prefix: str = "/",
    public_handlers: Iterable[Handler] = (),
    public_files: Path | None = None,
) -> None:
    """Add the importer's routes to *app* and require a login for everything else.

    *public_handlers* and *public_files* (a static route's directory) are what can be
    reached without one. ``security.login_guard`` must be among the app's middlewares.
    """
    # httpx logs full request URLs at INFO, which would include Subsonic tokens.
    for name in ("httpx", "httpcore"):
        logging.getLogger(name).setLevel(logging.WARNING)
    app[GATE] = Gate(
        sessions=importer.sessions,
        api_prefix=prefix + "api/",
        socket_path=prefix + "socket.io",
        public_handlers={healthz, api.get_session, api.login, *public_handlers},
        polled_handlers={api.get_turn},
        public_files=public_files.resolve() if public_files else None,
    )
    app.router.add_get(prefix + "healthz", healthz)
    api.add_routes(app, prefix + "api")
    app.on_response_prepare.append(add_security_headers)
    app.cleanup_ctx.append(importer.run)
