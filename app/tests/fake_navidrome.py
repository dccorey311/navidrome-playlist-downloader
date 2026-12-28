"""An in-memory fake of the Navidrome Subsonic API for httpx.MockTransport."""

from __future__ import annotations

import hashlib
import itertools
import unicodedata
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qsl

import httpx


@dataclass
class FakeNavidrome:
    users: dict[str, str] = field(default_factory=lambda: {"alice": "secret", "bob": "hunter2"})
    songs: list[dict[str, Any]] = field(default_factory=list)
    playlists: dict[str, dict[str, Any]] = field(default_factory=dict)
    calls: list[tuple[str, list[tuple[str, str]]]] = field(default_factory=list)
    fail_next: int = 0
    down: bool = False
    page_limit: int = 10_000
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))

    def add_song(self, title: str, artist: str, album: str = "", duration: int = 200) -> str:
        sid = f"s{len(self.songs) + 1}"
        self.songs.append(
            {"id": sid, "title": title, "artist": artist, "album": album, "duration": duration}
        )
        return sid

    def add_playlist(self, owner: str, name: str, song_ids: list[str], public: bool = False) -> str:
        pid = f"p{next(self._ids)}"
        self.playlists[pid] = {
            "id": pid,
            "name": name,
            "owner": owner,
            "public": public,
            "songs": list(song_ids),
            "created": f"2026-01-01T00:00:{len(self.playlists):02d}Z",
        }
        return pid

    # --- transport -------------------------------------------------------------------

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("connection refused", request=request)
        if self.fail_next:
            self.fail_next -= 1
            return httpx.Response(503, text="busy")
        params = list(request.url.params.multi_items())
        if request.method == "POST":
            params += parse_qsl(request.content.decode(), keep_blank_values=True)
        endpoint = request.url.path.rsplit("/", 1)[-1]
        self.calls.append((endpoint, params))
        single = dict(params)
        user = single.get("u", "")
        password = self.users.get(user)
        expected = (
            hashlib.md5((password + single.get("s", "")).encode()).hexdigest() if password else None
        )
        if expected is None or single.get("t") != expected:
            return self._fail(40, "Wrong username or password")
        handler = getattr(self, f"_ep_{endpoint}", None)
        if handler is None:
            return self._fail(0, "unknown endpoint")
        return handler(user, single, params)

    @staticmethod
    def _ok(**body: Any) -> httpx.Response:
        return httpx.Response(
            200, json={"subsonic-response": {"status": "ok", "version": "1.16.1", **body}}
        )

    @staticmethod
    def _fail(code: int, message: str) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "subsonic-response": {
                    "status": "failed",
                    "error": {"code": code, "message": message},
                }
            },
        )

    def _song(self, sid: str) -> dict[str, Any]:
        return next(s for s in self.songs if s["id"] == sid)

    def _playlist_view(self, pl: dict[str, Any], with_entries: bool) -> dict[str, Any]:
        entries = [self._song(s) for s in pl["songs"]]
        view = {
            "id": pl["id"],
            "name": pl["name"],
            "owner": pl["owner"],
            "public": pl["public"],
            "songCount": len(entries),
            "duration": sum(e["duration"] for e in entries),
            "created": pl["created"],
        }
        if with_entries:
            view["entry"] = entries
        return view

    # --- endpoints -------------------------------------------------------------------

    def _ep_ping(self, user: str, p: dict[str, str], _: list) -> httpx.Response:
        return self._ok()

    @staticmethod
    def _fold(text: str) -> str:
        decomposed = unicodedata.normalize("NFKD", text.lower())
        return "".join(c for c in decomposed if not unicodedata.combining(c))

    def _ep_search3(self, user: str, p: dict[str, str], _: list) -> httpx.Response:
        """Like Navidrome: every query word must appear in title/artist/album (accent-folded).
        An empty query lists all songs."""
        query = "" if p["query"] == '""' else p["query"]
        words = [w for w in self._fold(query).replace("(", " ").replace(")", " ").split()]
        hits = [
            s
            for s in self.songs
            if all(w in self._fold(f"{s['title']} {s['artist']} {s['album']}") for w in words)
        ]
        start = int(p.get("songOffset", 0))
        count = min(int(p.get("songCount", 20)), self.page_limit)
        return self._ok(searchResult3={"song": hits[start : start + count]})

    def _ep_getPlaylists(self, user: str, p: dict[str, str], _: list) -> httpx.Response:
        visible = [pl for pl in self.playlists.values() if pl["owner"] == user or pl["public"]]
        return self._ok(playlists={"playlist": [self._playlist_view(pl, False) for pl in visible]})

    def _ep_getPlaylist(self, user: str, p: dict[str, str], _: list) -> httpx.Response:
        pl = self.playlists.get(p.get("id", ""))
        if pl is None or (pl["owner"] != user and not pl["public"]):
            return self._fail(70, "not found")
        return self._ok(playlist=self._playlist_view(pl, True))

    def _ep_createPlaylist(self, user: str, p: dict[str, str], params: list) -> httpx.Response:
        song_ids = [v for k, v in params if k == "songId"]
        if p.get("playlistId"):
            pl = self.playlists.get(p["playlistId"])
            if pl is None or pl["owner"] != user:
                return self._fail(50, "not authorized")
            pl["songs"] = song_ids
        else:
            pl = self.playlists[self.add_playlist(user, p["name"], song_ids)]
        return self._ok(playlist=self._playlist_view(pl, True))

    def _ep_updatePlaylist(self, user: str, p: dict[str, str], params: list) -> httpx.Response:
        pl = self.playlists.get(p.get("playlistId", ""))
        if pl is None or pl["owner"] != user:
            return self._fail(50, "not authorized")
        if "name" in p:
            pl["name"] = p["name"]
        if "public" in p:
            pl["public"] = p["public"] == "true"
        remove = sorted({int(v) for k, v in params if k == "songIndexToRemove"}, reverse=True)
        for idx in remove:
            del pl["songs"][idx]
        pl["songs"] += [v for k, v in params if k == "songIdToAdd"]
        return self._ok()

    def _ep_deletePlaylist(self, user: str, p: dict[str, str], _: list) -> httpx.Response:
        pl = self.playlists.get(p.get("id", ""))
        if pl is None or pl["owner"] != user:
            return self._fail(50, "not authorized")
        del self.playlists[pl["id"]]
        return self._ok()
