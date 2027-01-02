"""JSON API. Every Navidrome call uses the session user's own credentials."""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Any
from weakref import WeakValueDictionary

from aiohttp import web
from pydantic import BaseModel, Field, StringConstraints

from navidrome.config import Settings
from navidrome.imports import ImportStore
from navidrome.jobs import ImportJob, ImportRunner, Job, JobState, SearchJob
from navidrome.security import (
    SESSION,
    ApiError,
    client_ip,
    delete_session_cookie,
    session_cookie,
    set_session_cookie,
)
from navidrome.sessions import LoginRateLimiter, Session, SessionStore
from navidrome.subsonic import (
    ERROR_NOT_AUTHORIZED,
    ERROR_NOT_FOUND,
    ERROR_WRONG_CREDENTIALS,
    Credentials,
    NavidromeUnavailable,
    SubsonicClient,
    SubsonicError,
    make_token,
)
from navidrome.turn import ImportTurn
from navidrome.urls import Source
from navidrome.video_search import watch_url

log = logging.getLogger(__name__)

ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}$"
SongId = Annotated[str, StringConstraints(pattern=ID_PATTERN)]
PlaylistName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]
SSE_KEEPALIVE_S = 15.0

# Puts videos in the download queue: each has url, id, title, duration and the "wanted" songs.
# When it returns, all of them are saved. When it raises, none is.
QueueSongs = Callable[[list[dict[str, Any]]], Awaitable[object]]


@dataclass(slots=True)
class Services:
    settings: Settings
    sessions: SessionStore
    limiter: LoginRateLimiter
    subsonic: SubsonicClient
    runner: ImportRunner
    queue: QueueSongs
    turn: ImportTurn
    imports: ImportStore
    _changing: WeakValueDictionary[str, asyncio.Lock] = field(default_factory=WeakValueDictionary)

    def changing(self, playlist_id: str) -> asyncio.Lock:
        """Held from reading a playlist until it is changed: songs are removed by position."""
        return self._changing.setdefault(playlist_id, asyncio.Lock())


SERVICES = web.AppKey("services", Services)


def _path_id(request: web.Request, name: str) -> str:
    value = request.match_info[name]
    if not re.fullmatch(ID_PATTERN, value):
        raise ApiError(422, f"Invalid input ({name}).")
    return value


async def _body[T: BaseModel](request: web.Request, model: type[T]) -> T:
    # Only JSON: another site's page can send a form, but not JSON, without asking first.
    if request.content_type != "application/json":
        raise ApiError(422, "Invalid input.")
    try:
        data = await request.json()
    except ValueError as exc:
        raise ApiError(422, "Invalid input.") from exc
    return model.model_validate(data)


# --- auth -------------------------------------------------------------------------------


class LoginBody(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=512)]


async def get_session(request: web.Request) -> web.Response:
    svc = request.app[SERVICES]
    session = svc.sessions.get(session_cookie(request))
    if session is None:
        return web.json_response({"authenticated": False})
    return web.json_response(_session_info(session, svc))


def _session_info(session: Session, svc: Services) -> dict[str, Any]:
    return {
        "authenticated": True,
        "username": session.creds.username,
        "csrf_token": session.csrf_token,
        "max_tracks": svc.settings.max_playlist_tracks,
        "navidrome_url": svc.settings.navidrome_public_url,
    }


async def login(request: web.Request) -> web.Response:
    # JSON-only + SameSite=Strict cookies protect this from login CSRF.
    svc = request.app[SERVICES]
    body = await _body(request, LoginBody)
    ip = client_ip(request, svc.settings.trusted_proxy_header)
    wait = svc.limiter.retry_after(ip)
    if wait:
        raise ApiError(
            429,
            f"Too many failed logins. Try again in {wait // 60 + 1} minutes.",
            {"Retry-After": str(wait)},
        )
    salt, token = make_token(body.password)
    creds = Credentials(username=body.username, salt=salt, token=token)
    try:
        await svc.subsonic.ping(creds)
    except SubsonicError as exc:
        if exc.code == ERROR_WRONG_CREDENTIALS:
            svc.limiter.record_failure(ip)
            log.info("Login failed from %s", ip)
            raise ApiError(401, "Wrong username or password.") from exc
        raise
    svc.limiter.record_success(ip)
    old = session_cookie(request)
    if old:
        svc.sessions.destroy(old)
    session = svc.sessions.create(creds)
    response = web.json_response(_session_info(session, svc))
    set_session_cookie(request, response, session)
    log.info("Login from %s", ip)
    return response


async def logout(request: web.Request) -> web.Response:
    svc, session = request.app[SERVICES], request[SESSION]
    svc.sessions.destroy(session.id)
    if not svc.sessions.of(session.creds.username):
        svc.imports.cancel(session.creds.username)
    response = web.json_response({"ok": True})
    delete_session_cookie(request, response)
    return response


# --- whose turn it is to import ---------------------------------------------------------


def _turn_info(request: web.Request) -> web.Response:
    return web.json_response(request.app[SERVICES].turn.to_public(request[SESSION]))


async def get_turn(request: web.Request) -> web.Response:
    return _turn_info(request)


async def keep_turn(request: web.Request) -> web.Response:
    """Somebody is still busy on the page, for example ticking songs."""
    request.app[SERVICES].turn.touch(request[SESSION])
    return _turn_info(request)


async def finish_turn(request: web.Request) -> web.Response:
    request.app[SERVICES].turn.finish(request[SESSION])
    return _turn_info(request)


# --- import -----------------------------------------------------------------------------


class ImportBody(BaseModel):
    url: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2048)]


class CreateBody(BaseModel):
    name: PlaylistName
    song_ids: list[SongId] = Field(min_length=1, max_length=5000)
    public: bool = False
    append_to: SongId | None = None


def _job(request: web.Request) -> ImportJob:
    """The import named in the path, among the user's own."""
    username = request[SESSION].creds.username
    job = request.app[SERVICES].imports.get(username, _path_id(request, "job_id"))
    if job is None:
        raise ApiError(404, "That import is no longer available. Start it again.")
    request.app[SERVICES].turn.touch(request[SESSION])
    return job


def _job_in_turn(request: web.Request) -> ImportJob:
    """The import named in the path, to work on: only in the user's own turn."""
    job = _job(request)
    request.app[SERVICES].turn.take(request[SESSION])
    return job


def _finished_job(request: web.Request) -> ImportJob:
    job = _job_in_turn(request)
    if job.state is not JobState.DONE:
        raise ApiError(409, "The import hasn't finished yet.")
    return job


async def start_import(request: web.Request) -> web.Response:
    svc, session = request.app[SERVICES], request[SESSION]
    body = await _body(request, ImportBody)
    svc.turn.take(session)
    username = session.creds.username
    svc.imports.cancel(username)  # a search that was left running, maybe on another device
    job = svc.runner.start(body.url, session.creds)
    svc.imports.add(username, job)
    return web.json_response(job.progress())


async def current_import(request: web.Request) -> web.Response:
    """What the user was working on, for a page that was closed or a login that ended."""
    job = request.app[SERVICES].imports.latest(request[SESSION].creds.username)
    return web.json_response({"id": job.id if job else None})


async def get_import(request: web.Request) -> web.Response:
    return web.json_response(_job(request).to_public())


async def import_events(request: web.Request) -> web.StreamResponse:
    return await _events(request, _job(request))


async def _events(request: web.Request, job: Job) -> web.StreamResponse:
    response = web.StreamResponse(
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        }
    )
    await response.prepare(request)
    version = -1
    # Writing to a page that has gone raises ConnectionResetError, which aiohttp handles.
    while not job.finished or job.version != version:
        await job.wait_for_change(version, SSE_KEEPALIVE_S)
        if job.version == version:
            await response.write(b": keepalive\n\n")
            continue
        version = job.version
        await response.write(f"data: {json.dumps(job.progress())}\n\n".encode())
    return response


async def create_from_import(request: web.Request) -> web.Response:
    svc, session = request.app[SERVICES], request[SESSION]
    job = _finished_job(request)
    body = await _body(request, CreateBody)
    if not set(body.song_ids) <= job.candidate_ids():
        raise ApiError(400, "Some selected songs aren't part of this import.")
    if len(body.song_ids) > svc.settings.max_playlist_tracks:
        raise ApiError(400, "Too many songs selected.")

    creds = session.creds
    if body.append_to:
        async with svc.changing(body.append_to):
            playlist = await _owned_playlist(svc, creds, body.append_to)
            await svc.subsonic.update_playlist(creds, body.append_to, add_song_ids=body.song_ids)
        playlist_id, name = body.append_to, str(playlist.get("name") or body.name)
    else:
        created = await svc.subsonic.create_playlist(creds, body.song_ids, name=body.name)
        playlist_id = str(created["id"]) if created and created.get("id") else ""
        if not playlist_id:
            playlist_id = await _find_newest_by_name(svc, creds, body.name)
        name = body.name
    if body.public:
        try:
            await svc.subsonic.update_playlist(creds, playlist_id, public=True)
        except (NavidromeUnavailable, SubsonicError) as exc:
            # Without saying that the songs are in, this asks for a second try: twice the songs.
            raise ApiError(
                502,
                f'The songs are in "{name}", but it couldn\'t be made public. '
                "You can do that in the Playlists tab.",
            ) from exc
    log.info(
        "%s a playlist with %d songs",
        "Appended to" if body.append_to else "Created",
        len(body.song_ids),
    )
    return web.json_response(
        {
            "id": playlist_id,
            "name": name,
            "added": len(body.song_ids),
            "url": _web_url(svc, playlist_id),
        }
    )


async def check_again(request: web.Request) -> web.Response:
    svc, session = request.app[SERVICES], request[SESSION]
    job = _finished_job(request)
    svc.runner.check_again(job, session.creds)
    return web.json_response(job.progress())


# --- downloading what is missing --------------------------------------------------------


RowIndex = Annotated[int, Field(ge=0, le=100_000)]


class SearchBody(BaseModel):
    rows: list[RowIndex] = Field(min_length=1, max_length=5000)


class VideoRef(BaseModel):
    index: RowIndex
    video_id: str


class DownloadBody(BaseModel):
    songs: list[VideoRef] = Field(min_length=1, max_length=5000)


async def start_search(request: web.Request) -> web.Response:
    """Look songs of a Spotify playlist up on YouTube. Downloads nothing."""
    job = _finished_job(request)
    body = await _body(request, SearchBody)
    mine = request.app[SERVICES].imports.of(request[SESSION].creds.username)
    if any(other.search and not other.search.finished for other in mine):
        raise ApiError(409, "A search is already running.")
    if max(body.rows) >= len(job.rows):
        raise ApiError(400, "Some of these songs aren't part of this import.")
    request.app[SERVICES].runner.search_videos(job, sorted(set(body.rows)))
    return web.json_response(job.search_to_public())


def _search(job: ImportJob) -> SearchJob:
    if job.search is None:
        raise ApiError(404, "There is no search for this import.")
    return job.search


async def get_search(request: web.Request) -> web.Response:
    job = _job(request)
    _search(job)
    return web.json_response(job.search_to_public())


async def search_events(request: web.Request) -> web.StreamResponse:
    return await _events(request, _search(_job(request)))


async def cancel_search(request: web.Request) -> web.Response:
    _search(_job(request)).cancel()
    return web.json_response({"ok": True})


async def download_songs(request: web.Request) -> web.Response:
    """Queue videos that belong to this import, and only those."""
    job = _job_in_turn(request)
    body = await _body(request, DownloadBody)
    if any(song.video_id not in job.video_ids(song.index) for song in body.songs):
        raise ApiError(400, "Some of these videos aren't part of this import.")
    videos: dict[str, dict[str, Any]] = {}
    for song in body.songs:
        source = job.rows[song.index].source
        video = videos.setdefault(
            song.video_id,
            {
                "url": watch_url(song.video_id),
                "id": song.video_id,
                "title": " - ".join([*source.artists[:1], source.title]),
                "duration": source.duration_ms and source.duration_ms / 1000,
                "wanted": [],
            },
        )
        # What a YouTube playlist has itself can't be another song than that.
        if job.source != Source.YOUTUBE or song.video_id != source.source_id:
            video["wanted"].append(job.wanted(song.index, song.video_id))
    svc = request.app[SERVICES]
    try:
        await svc.queue(list(videos.values()))
    except OSError as exc:
        log.exception("Could not save the songs of an import")
        raise ApiError(
            507, "The songs couldn't be saved, maybe because the disk is full. None was queued."
        ) from exc
    job.downloads |= {song.index: song.video_id for song in body.songs}
    for song in body.songs:
        svc.runner.forget(job, song.index)
    job.touch()
    await _save_imports(svc)
    log.info("Queued %d songs of an import", len(videos))
    return web.json_response({"queued": len(videos)})


async def _save_imports(svc: Services) -> None:
    try:
        await svc.imports.save()
    except OSError:
        log.exception("Could not save the imports")  # tried again in a moment


async def _find_newest_by_name(svc: Services, creds: Credentials, name: str) -> str:
    mine = [p for p in await _own_playlists(svc, creds) if p.get("name") == name]
    if not mine:
        raise ApiError(502, "Navidrome didn't confirm the new playlist.")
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
            raise ApiError(404, "Playlist not found.") from exc
        raise
    if not _is_owner(playlist, creds):
        # Other users' public playlists are readable in Navidrome, but never exposed here.
        raise ApiError(404, "Playlist not found.")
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


async def list_playlists(request: web.Request) -> web.Response:
    svc = request.app[SERVICES]
    playlists = await _own_playlists(svc, request[SESSION].creds)
    items = [_summary(p, svc) for p in playlists]
    items.sort(key=lambda p: p["name"].casefold())
    return web.json_response({"playlists": items})


async def _requested_playlist(request: web.Request) -> dict[str, Any]:
    """The playlist named in the path, if the user owns it."""
    svc, session = request.app[SERVICES], request[SESSION]
    return await _owned_playlist(svc, session.creds, _path_id(request, "playlist_id"))


async def get_playlist(request: web.Request) -> web.Response:
    playlist = await _requested_playlist(request)
    entries = [e for e in playlist.get("entry") or [] if isinstance(e, dict)]
    tracks = [
        {
            "index": i,
            "id": str(e.get("id")),
            "title": str(e.get("title") or ""),
            "artist": str(e.get("artist") or ""),
            "album": str(e.get("album") or ""),
            "duration_s": int(e.get("duration") or 0),
        }
        for i, e in enumerate(entries)
    ]
    return web.json_response({**_summary(playlist, request.app[SERVICES]), "tracks": tracks})


class UpdateBody(BaseModel):
    name: PlaylistName | None = None
    public: bool | None = None


async def update_playlist(request: web.Request) -> web.Response:
    svc, session = request.app[SERVICES], request[SESSION]
    body = await _body(request, UpdateBody)
    playlist_id = str((await _requested_playlist(request))["id"])
    await svc.subsonic.update_playlist(
        session.creds, playlist_id, name=body.name, public=body.public
    )
    return web.json_response({"ok": True})


class EntryRef(BaseModel):
    index: int = Field(ge=0, le=100_000)
    id: SongId


class RemoveBody(BaseModel):
    entries: list[EntryRef] = Field(min_length=1, max_length=5000)


def _entry_ids(playlist: dict[str, Any]) -> list[str]:
    return [str(e.get("id")) for e in playlist.get("entry") or [] if isinstance(e, dict)]


async def remove_tracks(request: web.Request) -> web.Response:
    svc, session = request.app[SERVICES], request[SESSION]
    body = await _body(request, RemoveBody)
    indexes = sorted({ref.index for ref in body.entries})
    async with svc.changing(_path_id(request, "playlist_id")):
        playlist = await _requested_playlist(request)
        playlist_id, current = str(playlist["id"]), _entry_ids(playlist)
        for ref in body.entries:
            if ref.index >= len(current) or current[ref.index] != ref.id:
                raise ApiError(409, "The playlist changed meanwhile. Reload and try again.")
        await svc.subsonic.update_playlist(session.creds, playlist_id, remove_indexes=indexes)
    return web.json_response({"removed": len(indexes)})


class ReorderBody(BaseModel):
    song_ids: list[SongId] = Field(max_length=10_000)


async def reorder_tracks(request: web.Request) -> web.Response:
    svc, session = request.app[SERVICES], request[SESSION]
    body = await _body(request, ReorderBody)
    async with svc.changing(_path_id(request, "playlist_id")):
        playlist = await _requested_playlist(request)
        playlist_id, current = str(playlist["id"]), _entry_ids(playlist)
        if sorted(current) != sorted(body.song_ids):
            raise ApiError(409, "The playlist changed meanwhile. Reload and try again.")
        # Navidrome's createPlaylist with playlistId replaces the song list in the given order.
        await svc.subsonic.create_playlist(session.creds, body.song_ids, playlist_id=playlist_id)
    return web.json_response({"ok": True})


async def delete_playlist(request: web.Request) -> web.Response:
    svc, session = request.app[SERVICES], request[SESSION]
    playlist_id = str((await _requested_playlist(request))["id"])
    await svc.subsonic.delete_playlist(session.creds, playlist_id)
    return web.json_response({"ok": True})


def add_routes(app: web.Application, prefix: str) -> None:
    get, post = app.router.add_get, app.router.add_post
    get(prefix + "/session", get_session)
    post(prefix + "/login", login)
    post(prefix + "/logout", logout)

    get(prefix + "/importer", get_turn)
    post(prefix + "/importer", keep_turn)
    app.router.add_delete(prefix + "/importer", finish_turn)
    post(prefix + "/import", start_import)
    get(prefix + "/import", current_import)
    get(prefix + "/import/{job_id}", get_import)
    get(prefix + "/import/{job_id}/events", import_events)
    post(prefix + "/import/{job_id}/create", create_from_import)
    post(prefix + "/import/{job_id}/check-again", check_again)
    post(prefix + "/import/{job_id}/search", start_search)
    get(prefix + "/import/{job_id}/search", get_search)
    get(prefix + "/import/{job_id}/search/events", search_events)
    post(prefix + "/import/{job_id}/search/cancel", cancel_search)
    post(prefix + "/import/{job_id}/download", download_songs)

    get(prefix + "/playlists", list_playlists)
    get(prefix + "/playlists/{playlist_id}", get_playlist)
    app.router.add_patch(prefix + "/playlists/{playlist_id}", update_playlist)
    app.router.add_delete(prefix + "/playlists/{playlist_id}", delete_playlist)
    post(prefix + "/playlists/{playlist_id}/remove", remove_tracks)
    app.router.add_put(prefix + "/playlists/{playlist_id}/tracks", reorder_tracks)
