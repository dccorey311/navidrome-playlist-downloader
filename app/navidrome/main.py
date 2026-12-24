"""Application factory."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException

from navidrome.api import Services, router
from navidrome.config import Settings, get_settings
from navidrome.jobs import ImportRunner, ProviderFactory
from navidrome.logging_setup import setup_logging
from navidrome.providers.base import Provider
from navidrome.providers.spotify import SpotifyProvider
from navidrome.providers.youtube import YouTubeProvider
from navidrome.security import SecurityMiddleware
from navidrome.sessions import LoginRateLimiter, SessionStore
from navidrome.subsonic import (
    ERROR_NOT_AUTHORIZED,
    ERROR_NOT_FOUND,
    ERROR_WRONG_CREDENTIALS,
    NavidromeUnavailable,
    SubsonicClient,
    SubsonicError,
)
from navidrome.urls import FETCH_TIMEOUT, Source

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
NAVIDROME_TIMEOUT = httpx.Timeout(15.0, connect=5.0)
PURGE_INTERVAL_S = 60


def _default_providers(http: httpx.AsyncClient) -> ProviderFactory:
    spotify, youtube = SpotifyProvider(http), YouTubeProvider()

    def factory(source: Source) -> Provider:
        return spotify if source is Source.SPOTIFY else youtube

    return factory


def create_app(
    settings: Settings | None = None,
    *,
    navidrome_transport: httpx.AsyncBaseTransport | None = None,
    outbound_transport: httpx.AsyncBaseTransport | None = None,
    providers: ProviderFactory | None = None,
    subsonic_backoff_s: float = 0.4,
) -> FastAPI:
    settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with (
            httpx.AsyncClient(timeout=NAVIDROME_TIMEOUT, transport=navidrome_transport) as nd,
            httpx.AsyncClient(timeout=FETCH_TIMEOUT, transport=outbound_transport) as out,
        ):
            subsonic = SubsonicClient(settings.navidrome_url, nd, backoff_s=subsonic_backoff_s)
            sessions = SessionStore(settings.session_ttl_minutes * 60)
            app.state.services = Services(
                settings=settings,
                sessions=sessions,
                limiter=LoginRateLimiter(
                    settings.login_max_failures,
                    settings.login_window_minutes * 60,
                    settings.login_lockout_minutes * 60,
                ),
                subsonic=subsonic,
                runner=ImportRunner(
                    subsonic=subsonic,
                    http=out,
                    providers=providers or _default_providers(out),
                    max_tracks=settings.max_playlist_tracks,
                    threshold=settings.match_auto_tick_threshold,
                    concurrency=settings.match_concurrency,
                ),
            )
            purger = asyncio.create_task(_purge_loop(sessions))
            log.info("started", extra={"navidrome": settings.navidrome_url})
            try:
                yield
            finally:
                purger.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await purger

    app = FastAPI(
        title="Navidrome Playlist Importer",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    app.add_middleware(SecurityMiddleware)
    _register_errors(app)

    @app.get("/healthz", include_in_schema=False)
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    app.include_router(router)
    app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
    return app


async def _purge_loop(sessions: SessionStore) -> None:
    while True:
        await asyncio.sleep(PURGE_INTERVAL_S)
        sessions.purge_expired()


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"error": message}, status_code=status)


def _register_errors(app: FastAPI) -> None:
    @app.exception_handler(HTTPException)
    async def http_error(_: Request, exc: HTTPException) -> JSONResponse:
        resp = _error(exc.status_code, str(exc.detail))
        for key, value in (exc.headers or {}).items():
            resp.headers[key] = value
        return resp

    @app.exception_handler(RequestValidationError)
    async def validation_error(_: Request, exc: RequestValidationError) -> JSONResponse:
        fields = sorted({".".join(str(p) for p in e["loc"][1:]) for e in exc.errors()} - {""})
        detail = f" ({', '.join(fields)})" if fields else ""
        return _error(422, f"Invalid input{detail}.")

    @app.exception_handler(NavidromeUnavailable)
    async def navidrome_down(_: Request, __: NavidromeUnavailable) -> JSONResponse:
        return _error(503, "Navidrome is unreachable right now. Try again in a moment.")

    @app.exception_handler(SubsonicError)
    async def subsonic_error(request: Request, exc: SubsonicError) -> JSONResponse:
        if exc.code == ERROR_WRONG_CREDENTIALS:
            session = getattr(request.state, "session", None)
            if session is not None:
                request.app.state.services.sessions.destroy(session.id)
            return _error(401, "Navidrome no longer accepts your login. Please log in again.")
        if exc.code == ERROR_NOT_AUTHORIZED:
            return _error(403, "Navidrome says you aren't allowed to do that.")
        if exc.code == ERROR_NOT_FOUND:
            return _error(404, "Not found in Navidrome.")
        log.warning("subsonic error", extra={"code": exc.code})
        return _error(502, f"Navidrome reported an error: {exc.message}")


def build_app() -> FastAPI:
    """Entrypoint for ``uvicorn --factory app.main:build_app``."""
    settings = get_settings()
    setup_logging(settings.log_level)
    return create_app(settings)
