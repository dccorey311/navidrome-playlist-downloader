"""Minimal async Subsonic/OpenSubsonic client for Navidrome.

Every call is made with the logged-in user's own salt/token pair. The plaintext password
is only ever used inside :func:`make_token` during login and is never stored.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from dataclasses import dataclass
from typing import Any

import httpx

log = logging.getLogger(__name__)

API_VERSION = "1.16.1"
CLIENT_NAME = "playlist-importer"
# Reading the whole library: songs per request, and requests at the same time.
PAGE_SIZE = 500
PAGES_AT_ONCE = 4
RETRY_STATUSES = frozenset({502, 503, 504})
ERROR_WRONG_CREDENTIALS = 40
ERROR_NOT_AUTHORIZED = 50
ERROR_NOT_FOUND = 70


class SubsonicError(Exception):
    """Navidrome answered with status="failed"."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(f"Subsonic error {code}: {message}")
        self.code = code
        self.message = message


class NavidromeUnavailable(Exception):
    """Navidrome could not be reached or returned a non-API response."""


@dataclass(frozen=True, slots=True)
class Credentials:
    username: str
    salt: str
    token: str


def make_token(password: str, salt: str | None = None) -> tuple[str, str]:
    """Return ``(salt, token)`` where token = md5(password + salt)."""
    salt = salt or secrets.token_hex(8)
    token = hashlib.md5((password + salt).encode("utf-8"), usedforsecurity=False).hexdigest()
    return salt, token


@dataclass(frozen=True, slots=True)
class Song:
    id: str
    title: str
    artist: str
    artists: tuple[str, ...]
    album: str
    duration_s: int | None

    @classmethod
    def from_api(cls, raw: dict[str, Any]) -> Song:
        names = tuple(
            str(a["name"])
            for a in raw.get("artists") or []
            if isinstance(a, dict) and a.get("name")
        )
        duration = raw.get("duration")
        return cls(
            id=str(raw["id"]),
            title=str(raw.get("title") or ""),
            artist=str(raw.get("artist") or ""),
            artists=names,
            album=str(raw.get("album") or ""),
            duration_s=int(duration)
            if isinstance(duration, int | float) and duration > 0
            else None,
        )

    def to_public(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "duration_s": self.duration_s,
        }


class SubsonicClient:
    """Thin wrapper over the Subsonic REST API with retries on transient errors."""

    def __init__(
        self,
        base_url: str,
        http: httpx.AsyncClient,
        *,
        retries: int = 3,
        backoff_s: float = 0.4,
    ) -> None:
        self._base = base_url.rstrip("/") + "/rest/"
        self._http = http
        self._retries = retries
        self._backoff = backoff_s

    @staticmethod
    def _auth(creds: Credentials) -> dict[str, str]:
        return {
            "u": creds.username,
            "t": creds.token,
            "s": creds.salt,
            "v": API_VERSION,
            "c": CLIENT_NAME,
            "f": "json",
        }

    async def _call(
        self,
        creds: Credentials,
        endpoint: str,
        params: list[tuple[str, str]] | None = None,
        *,
        post: bool = False,
    ) -> dict[str, Any]:
        # POST sends everything (auth included) as a form body so nothing lands in URLs.
        fields = list(self._auth(creds).items()) + (params or [])
        url = self._base + endpoint
        last_exc: Exception | None = None
        for attempt in range(self._retries):
            if attempt:
                await asyncio.sleep(self._backoff * (2 ** (attempt - 1)))
            try:
                if post:
                    resp = await self._http.post(url, data=_form(fields))
                else:
                    resp = await self._http.get(url, params=fields)
            except httpx.TransportError as exc:
                last_exc = exc
                log.warning("Could not reach Navidrome (%s)", endpoint)
                # A write may have been applied if the request got out; only retry it
                # when the connection itself failed.
                if post and not isinstance(exc, httpx.ConnectError | httpx.ConnectTimeout):
                    break
                continue
            if resp.status_code in RETRY_STATUSES:
                last_exc = NavidromeUnavailable(f"HTTP {resp.status_code}")
                # A gateway in between says 502 or 504 also when Navidrome did get the write.
                if post and resp.status_code != 503:
                    break
                continue
            return _parse(resp, endpoint)
        raise NavidromeUnavailable("Navidrome is unreachable") from last_exc

    # --- endpoints -------------------------------------------------------------------

    async def ping(self, creds: Credentials) -> None:
        await self._call(creds, "ping")

    async def all_songs(self, creds: Credentials) -> list[Song]:
        """Every song the user can see. An empty search lists them all, in a fixed order."""
        songs = await self._songs(creds, 0, PAGE_SIZE)
        # Should Navidrome ever send fewer than asked for, that is the size of a page.
        size = len(songs)
        offset = size
        full = size > 0
        while full:
            offsets = [offset + i * size for i in range(PAGES_AT_ONCE if size == PAGE_SIZE else 1)]
            pages = await asyncio.gather(*(self._songs(creds, start, size) for start in offsets))
            for page in pages:
                songs += page
            offset += size * len(pages)
            full = all(len(page) == size for page in pages)
        return songs

    async def _songs(self, creds: Credentials, offset: int, count: int) -> list[Song]:
        data = await self._call(
            creds,
            "search3",
            [
                ("query", '""'),
                ("songCount", str(count)),
                ("songOffset", str(offset)),
                ("artistCount", "0"),
                ("albumCount", "0"),
            ],
        )
        songs = (data.get("searchResult3") or {}).get("song") or []
        return [Song.from_api(s) for s in songs if isinstance(s, dict) and s.get("id")]

    async def get_playlists(self, creds: Credentials) -> list[dict[str, Any]]:
        data = await self._call(creds, "getPlaylists")
        return list((data.get("playlists") or {}).get("playlist") or [])

    async def get_playlist(self, creds: Credentials, playlist_id: str) -> dict[str, Any]:
        data = await self._call(creds, "getPlaylist", [("id", playlist_id)])
        playlist = data.get("playlist")
        if not isinstance(playlist, dict):
            raise SubsonicError(ERROR_NOT_FOUND, "Playlist not found")
        return playlist

    async def create_playlist(
        self,
        creds: Credentials,
        song_ids: list[str],
        *,
        name: str | None = None,
        playlist_id: str | None = None,
    ) -> dict[str, Any] | None:
        """Create a playlist, or replace the song list of ``playlist_id`` (used to reorder)."""
        params: list[tuple[str, str]] = []
        if playlist_id:
            params.append(("playlistId", playlist_id))
        if name:
            params.append(("name", name))
        params += [("songId", sid) for sid in song_ids]
        data = await self._call(creds, "createPlaylist", params, post=True)
        playlist = data.get("playlist")
        return playlist if isinstance(playlist, dict) else None

    async def update_playlist(
        self,
        creds: Credentials,
        playlist_id: str,
        *,
        name: str | None = None,
        public: bool | None = None,
        add_song_ids: list[str] | None = None,
        remove_indexes: list[int] | None = None,
    ) -> None:
        params: list[tuple[str, str]] = [("playlistId", playlist_id)]
        if name is not None:
            params.append(("name", name))
        if public is not None:
            params.append(("public", "true" if public else "false"))
        params += [("songIdToAdd", sid) for sid in add_song_ids or []]
        params += [("songIndexToRemove", str(i)) for i in remove_indexes or []]
        await self._call(creds, "updatePlaylist", params, post=True)

    async def delete_playlist(self, creds: Credentials, playlist_id: str) -> None:
        await self._call(creds, "deletePlaylist", [("id", playlist_id)], post=True)


def _form(params: list[tuple[str, str]]) -> dict[str, list[str]]:
    form: dict[str, list[str]] = {}
    for key, value in params:
        form.setdefault(key, []).append(value)
    return form


def _parse(resp: httpx.Response, endpoint: str) -> dict[str, Any]:
    try:
        payload = resp.json()
    except ValueError as exc:
        log.warning("Navidrome returned something other than JSON (%s)", endpoint)
        raise NavidromeUnavailable("Unexpected response from Navidrome") from exc
    body = payload.get("subsonic-response") if isinstance(payload, dict) else None
    if not isinstance(body, dict):
        raise NavidromeUnavailable("Unexpected response from Navidrome")
    if body.get("status") != "ok":
        err = body.get("error") or {}
        raise SubsonicError(int(err.get("code", 0)), str(err.get("message", "Unknown error")))
    return body
