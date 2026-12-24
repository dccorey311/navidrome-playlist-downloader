"""JSON API. Every Navidrome call uses the session user's own credentials."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints

from navidrome.config import Settings
from navidrome.jobs import ImportJob, ImportRunner, JobState
from navidrome.security import client_ip
from navidrome.sessions import LoginRateLimiter, Session, SessionStore
from navidrome.subsonic import (
    ERROR_NOT_AUTHORIZED,
    ERROR_NOT_FOUND,
    ERROR_WRONG_CREDENTIALS,
    Credentials,
    SubsonicClient,
    SubsonicError,
    make_token,
)

log = logging.getLogger(__name__)
router = APIRouter(prefix="/api")

ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
SongId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
PlaylistName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]
PathId = Annotated[str, Path(pattern=ID_PATTERN)]
SSE_KEEPALIVE_S = 15.0


@dataclass(slots=True)
class Services:
    settings: Settings
    sessions: SessionStore
    limiter: LoginRateLimiter
    subsonic: SubsonicClient
    runner: ImportRunner

    @property
    def cookie_name(self) -> str:
        return "__Host-npi_session" if self.settings.cookie_secure else "npi_session"


def services(request: Request) -> Services:
    return request.app.state.services  # type: ignore[no-any-return]


Svc = Annotated[Services, Depends(services)]


def current_session(request: Request, svc: Svc) -> Session:
    session = svc.sessions.get(request.cookies.get(svc.cookie_name))
    if session is None:
        raise HTTPException(401, "Your session has expired. Please log in again.")
    request.state.session = session
    return session


def csrf_session(
    session: Annotated[Session, Depends(current_session)],
    x_csrf_token: Annotated[str | None, Header()] = None,
) -> Session:
    if not session.check_csrf(x_csrf_token):
        raise HTTPException(403, "Security token missing or invalid. Reload the page.")
    return session


ReadSession = Annotated[Session, Depends(current_session)]
WriteSession = Annotated[Session, Depends(csrf_session)]


# --- auth -------------------------------------------------------------------------------


class LoginBody(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=512)]


@router.get("/session")
async def get_session(request: Request, svc: Svc) -> dict[str, Any]:
    session = svc.sessions.get(request.cookies.get(svc.cookie_name))
    if session is None:
        return {"authenticated": False}
    return _session_info(session, svc)


def _session_info(session: Session, svc: Svc) -> dict[str, Any]:
    return {
        "authenticated": True,
        "username": session.creds.username,
        "csrf_token": session.csrf_token,
        "max_tracks": svc.settings.max_playlist_tracks,
        "navidrome_url": svc.settings.navidrome_public_url,
    }


@router.post("/login")
async def login(body: LoginBody, request: Request, response: Response, svc: Svc) -> dict[str, Any]:
    # JSON-only (enforced by FastAPI) + SameSite=Strict cookies protect this from login CSRF.
    ip = client_ip(request, svc.settings.trusted_proxy_header)
    wait = svc.limiter.retry_after(ip)
    if wait:
        raise HTTPException(
            429,
            f"Too many failed logins. Try again in {wait // 60 + 1} minutes.",
            headers={"Retry-After": str(wait)},
        )
    salt, token = make_token(body.password)
    creds = Credentials(username=body.username, salt=salt, token=token)
    try:
        await svc.subsonic.ping(creds)
    except SubsonicError as exc:
        if exc.code == ERROR_WRONG_CREDENTIALS:
            svc.limiter.record_failure(ip)
            log.info("login failed", extra={"ip": ip})
            raise HTTPException(401, "Wrong username or password.") from exc
        raise
    svc.limiter.record_success(ip)
    old = request.cookies.get(svc.cookie_name)
    if old:
        svc.sessions.destroy(old)
    session = svc.sessions.create(creds)
    response.set_cookie(
        svc.cookie_name,
        session.id,
        httponly=True,
        secure=svc.settings.cookie_secure,
        samesite="strict",
        path="/",
    )
    log.info("login ok", extra={"ip": ip})
    return _session_info(session, svc)


@router.post("/logout")
async def logout(session: WriteSession, response: Response, svc: Svc) -> dict[str, bool]:
    svc.sessions.destroy(session.id)
    response.delete_cookie(
        svc.cookie_name,
        path="/",
        secure=svc.settings.cookie_secure,
        httponly=True,
        samesite="strict",
    )
    return {"ok": True}


# --- import -----------------------------------------------------------------------------


class ImportBody(BaseModel):
    url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]


class CreateBody(BaseModel):
    name: PlaylistName
    song_ids: list[SongId] = Field(min_length=1, max_length=5000)
    public: bool = False
    append_to: SongId | None = None


def _job(session: Session, job_id: str) -> ImportJob:
    job = session.jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "That import is no longer available. Start it again.")
    return job


@router.post("/import")
async def start_import(body: ImportBody, session: WriteSession, svc: Svc) -> dict[str, Any]:
    job = svc.runner.start(body.url, session.creds)
    session.add_job(job)
    return job.progress()


@router.get("/import/{job_id}")
async def get_import(job_id: PathId, session: ReadSession) -> dict[str, Any]:
    return _job(session, job_id).to_public()


@router.get("/import/{job_id}/events")
async def import_events(job_id: PathId, request: Request, session: ReadSession) -> Response:
    job = _job(session, job_id)

    async def stream() -> AsyncIterator[str]:
        version = -1
        while not await request.is_disconnected():
            await job.wait_for_change(version, SSE_KEEPALIVE_S)
            if job.version == version:
                yield ": keepalive\n\n"
                continue
            version = job.version
            yield f"data: {json.dumps(job.progress())}\n\n"
            if job.finished:
                return

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@router.post("/import/{job_id}/create")
async def create_from_import(
    job_id: PathId, body: CreateBody, session: WriteSession, svc: Svc
) -> dict[str, Any]:
    job = _job(session, job_id)
    if job.state is not JobState.DONE:
        raise HTTPException(409, "The import hasn't finished yet.")
    if not set(body.song_ids) <= job.candidate_ids():
        raise HTTPException(400, "Some selected songs aren't part of this import.")
    if len(body.song_ids) > svc.settings.max_playlist_tracks:
        raise HTTPException(400, "Too many songs selected.")

    creds = session.creds
    if body.append_to:
        playlist = await _owned_playlist(svc, creds, body.append_to)
        await svc.subsonic.update_playlist(creds, body.append_to, add_song_ids=body.song_ids)
        if body.public:
            await svc.subsonic.update_playlist(creds, body.append_to, public=True)
        playlist_id, name = body.append_to, str(playlist.get("name") or body.name)
    else:
        created = await svc.subsonic.create_playlist(creds, body.song_ids, name=body.name)
        playlist_id = str(created["id"]) if created and created.get("id") else ""
        if not playlist_id:
            playlist_id = await _find_newest_by_name(svc, creds, body.name)
        if body.public:
            await svc.subsonic.update_playlist(creds, playlist_id, public=True)
        name = body.name
    log.info(
        "playlist written", extra={"tracks": len(body.song_ids), "append": bool(body.append_to)}
    )
    return {
        "id": playlist_id,
        "name": name,
        "added": len(body.song_ids),
        "url": _web_url(svc, playlist_id),
    }


async def _find_newest_by_name(svc: Services, creds: Credentials, name: str) -> str:
    mine = [p for p in await _own_playlists(svc, creds) if p.get("name") == name]
    if not mine:
        raise HTTPException(502, "Navidrome didn't confirm the new playlist.")
    newest = max(mine, key=lambda p: str(p.get("created") or ""))
    return str(newest["id"])


def _web_url(svc: Services, playlist_id: str) -> str:
    return f"{svc.settings.navidrome_public_url}/app/#/playlist/{playlist_id}/show"


# --- playlist manager -------------------------------------------------------------------


def _is_owner(playlist: dict[str, Any], creds: Credentials) -> bool:
    return str(playlist.get("owner") or "").casefold() == creds.username.casefold()


async def _own_playlists(svc: Services, creds: Credentials) -> list[dict[str, Any]]:
    return [p for p in await svc.subsonic.get_playlists(creds) if _is_owner(p, creds)]


async def _owned_playlist(svc: Services, creds: Credentials, playlist_id: str) -> dict[str, Any]:
    try:
        playlist = await svc.subsonic.get_playlist(creds, playlist_id)
    except SubsonicError as exc:
        if exc.code in (ERROR_NOT_FOUND, ERROR_NOT_AUTHORIZED):
            raise HTTPException(404, "Playlist not found.") from exc
        raise
    if not _is_owner(playlist, creds):
        # Other users' public playlists are readable in Navidrome, but never exposed here.
        raise HTTPException(404, "Playlist not found.")
    return playlist


def _summary(playlist: dict[str, Any], svc: Services) -> dict[str, Any]:
    pid = str(playlist.get("id"))
    return {
        "id": pid,
        "name": str(playlist.get("name") or ""),
        "song_count": int(playlist.get("songCount") or 0),
        "duration_s": int(playlist.get("duration") or 0),
        "public": bool(playlist.get("public")),
        "changed": playlist.get("changed"),
        "url": _web_url(svc, pid),
    }


@router.get("/playlists")
async def list_playlists(session: ReadSession, svc: Svc) -> dict[str, Any]:
    playlists = await _own_playlists(svc, session.creds)
    items = [_summary(p, svc) for p in playlists]
    items.sort(key=lambda p: p["name"].casefold())
    return {"playlists": items}


@router.get("/playlists/{playlist_id}")
async def get_playlist(playlist_id: PathId, session: ReadSession, svc: Svc) -> dict[str, Any]:
    playlist = await _owned_playlist(svc, session.creds, playlist_id)
    entries = [e for e in playlist.get("entry") or [] if isinstance(e, dict)]
    return {
        **_summary(playlist, svc),
        "tracks": [
            {
                "index": i,
                "id": str(e.get("id")),
                "title": str(e.get("title") or ""),
                "artist": str(e.get("artist") or ""),
                "album": str(e.get("album") or ""),
                "duration_s": int(e.get("duration") or 0),
            }
            for i, e in enumerate(entries)
        ],
    }


class UpdateBody(BaseModel):
    name: PlaylistName | None = None
    public: bool | None = None


@router.patch("/playlists/{playlist_id}")
async def update_playlist(
    playlist_id: PathId, body: UpdateBody, session: WriteSession, svc: Svc
) -> dict[str, bool]:
    await _owned_playlist(svc, session.creds, playlist_id)
    await svc.subsonic.update_playlist(
        session.creds, playlist_id, name=body.name, public=body.public
    )
    return {"ok": True}


class EntryRef(BaseModel):
    index: int = Field(ge=0, le=100_000)
    id: SongId


class RemoveBody(BaseModel):
    entries: list[EntryRef] = Field(min_length=1, max_length=5000)


def _entry_ids(playlist: dict[str, Any]) -> list[str]:
    return [str(e.get("id")) for e in playlist.get("entry") or [] if isinstance(e, dict)]


@router.post("/playlists/{playlist_id}/remove")
async def remove_tracks(
    playlist_id: PathId, body: RemoveBody, session: WriteSession, svc: Svc
) -> dict[str, int]:
    current = _entry_ids(await _owned_playlist(svc, session.creds, playlist_id))
    for ref in body.entries:
        if ref.index >= len(current) or current[ref.index] != ref.id:
            raise HTTPException(409, "The playlist changed meanwhile. Reload and try again.")
    indexes = sorted({ref.index for ref in body.entries})
    await svc.subsonic.update_playlist(session.creds, playlist_id, remove_indexes=indexes)
    return {"removed": len(indexes)}


class ReorderBody(BaseModel):
    song_ids: list[SongId] = Field(max_length=10_000)


@router.put("/playlists/{playlist_id}/tracks")
async def reorder_tracks(
    playlist_id: PathId, body: ReorderBody, session: WriteSession, svc: Svc
) -> dict[str, bool]:
    current = _entry_ids(await _owned_playlist(svc, session.creds, playlist_id))
    if sorted(current) != sorted(body.song_ids):
        raise HTTPException(409, "The playlist changed meanwhile. Reload and try again.")
    # Navidrome's createPlaylist with playlistId replaces the song list in the given order.
    await svc.subsonic.create_playlist(session.creds, body.song_ids, playlist_id=playlist_id)
    return {"ok": True}


@router.delete("/playlists/{playlist_id}")
async def delete_playlist(playlist_id: PathId, session: WriteSession, svc: Svc) -> dict[str, bool]:
    await _owned_playlist(svc, session.creds, playlist_id)
    await svc.subsonic.delete_playlist(session.creds, playlist_id)
    return {"ok": True}
