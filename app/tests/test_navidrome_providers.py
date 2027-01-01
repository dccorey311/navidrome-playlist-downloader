from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
import yt_dlp
from aiohttp import web

from navidrome import api, server
from navidrome.providers.base import ProviderError
from navidrome.providers.spotify import SpotifyProvider
from navidrome.providers.spotify_parse import parse_embed_page, parse_song_count
from navidrome.providers.youtube import (
    SignedOutExtractor,
    YouTubeProvider,
    YouTubeRefused,
    entry_to_track,
    needs_full_extraction,
    ytdlp_extract,
)
from navidrome.sessions import SessionStore
from navidrome.urls import PlaylistRef, Source
from tests.test_navidrome_api import make_settings

SP_ID = "37i9dQZF1DXcBWIGoYBM5M"


def embed_page(tracks: list[dict[str, Any]], name: str = "Today’s Top Hits") -> str:
    state = {
        "props": {
            "pageProps": {
                "state": {
                    "data": {
                        "entity": {
                            "type": "playlist",
                            "name": name,
                            "uri": f"spotify:playlist:{SP_ID}",
                            "trackList": tracks,
                        }
                    }
                }
            }
        }
    }
    return (
        '<html><head></head><body><script id="__NEXT_DATA__" type="application/json">'
        f"{json.dumps(state)}</script></body></html>"
    )


def sp_track(title: str, artists: str, ms: int = 200_000, tid: str = "abc") -> dict[str, Any]:
    return {
        "uri": f"spotify:track:{tid}",
        "title": title,
        "subtitle": artists,
        "duration": ms,
        "entityType": "track",
        "isPlayable": True,
    }


def test_parse_embed_page() -> None:
    playlist = parse_embed_page(
        embed_page([sp_track("Stop The Wedding!", "Ashe"), sp_track("Duet", "A, B\u00a0C")])
    )
    assert playlist.name == "Today’s Top Hits"
    assert playlist.tracks[0].title == "Stop The Wedding!"
    assert playlist.tracks[0].artists == ["Ashe"]
    assert playlist.tracks[0].duration_ms == 200_000
    assert playlist.tracks[0].source_id == "abc"
    assert playlist.tracks[1].artists == ["A", "B C"]


def test_parse_embed_not_found_page() -> None:
    page = (
        '<script id="__NEXT_DATA__" type="application/json">'
        '{"props": {"pageProps": {"status": 404, "title": "Page not found"}}}</script>'
    )
    with pytest.raises(ProviderError, match="isn't readable"):
        parse_embed_page(page)


def test_parse_embed_layout_changed() -> None:
    with pytest.raises(ProviderError, match="layout"):
        parse_embed_page("<html>nothing here</html>")


def test_parse_song_count() -> None:
    assert parse_song_count('<meta name="music:song_count" content="250"/>') == 250
    assert parse_song_count("<meta>") is None


@pytest.mark.anyio
async def test_spotify_provider_warns_when_truncated() -> None:
    tracks = [sp_track(f"Song {i}", "Artist", tid=str(i)) for i in range(100)]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/embed/"):
            return httpx.Response(200, text=embed_page(tracks))
        return httpx.Response(200, text='<meta name="music:song_count" content="240"/>')

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        playlist = await SpotifyProvider(http).fetch(PlaylistRef(Source.SPOTIFY, SP_ID), 500)
    assert len(playlist.tracks) == 100
    assert playlist.warnings == ["Spotify only exposed 100 of 240 tracks."]


@pytest.mark.anyio
async def test_spotify_provider_404() -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(404, text="nope"))
    ) as http:
        with pytest.raises(ProviderError, match="doesn't exist"):
            await SpotifyProvider(http).fetch(PlaylistRef(Source.SPOTIFY, SP_ID), 500)


@pytest.mark.parametrize(
    ("entry", "title", "artists"),
    [
        (
            {"title": "Get Lucky", "channel": "Daft Punk - Topic", "duration": 248},
            "Get Lucky",
            ["Daft Punk"],
        ),
        (
            {"title": "Song - Remastered 2011", "channel": "Band - Topic"},
            "Song - Remastered 2011",
            ["Band"],
        ),
        (
            {
                "title": "Rick Astley - Never Gonna Give You Up (Official Music Video)",
                "channel": "Rick Astley",
            },
            "Never Gonna Give You Up",
            ["Rick Astley"],
        ),
        ({"title": "Hello (Official Video)", "channel": "AdeleVEVO"}, "Hello", ["Adele"]),
        (
            {"title": "x", "track": "Real Title", "artists": ["A", "B"], "album": "LP"},
            "Real Title",
            ["A", "B"],
        ),
        ({"title": "Song", "artist": "A, B"}, "Song", ["A", "B"]),
        (
            {"title": "BELLAKEO (Video Oficial) - Peso Pluma, Anitta", "channel": "Peso Pluma"},
            "BELLAKEO",
            ["Peso Pluma", "Anitta"],
        ),
        (
            {"title": "Drake - You Broke My Heart", "channel": "Drake"},
            "You Broke My Heart",
            ["Drake"],
        ),
        (
            {"title": "Simon & Garfunkel - The Boxer", "channel": "SimonGarfunkelVEVO"},
            "The Boxer",
            ["Simon", "Garfunkel"],
        ),
    ],
)
def test_entry_to_track(entry: dict[str, Any], title: str, artists: list[str]) -> None:
    track = entry_to_track(entry)
    assert track is not None
    assert (track.title, track.artists) == (title, artists)


def test_entry_to_track_skips_unavailable() -> None:
    assert entry_to_track({"title": "[Deleted video]"}) is None
    assert entry_to_track({"title": ""}) is None


def test_needs_full_extraction() -> None:
    assert not needs_full_extraction({"title": "A - B", "channel": "x"})
    assert not needs_full_extraction({"title": "B", "channel": "A - Topic"})
    assert needs_full_extraction({"title": "B", "channel": "Some Uploader"})


@pytest.mark.anyio
async def test_youtube_provider_flat_then_selective_full() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def extract(url: str, opts: dict[str, Any]) -> dict[str, Any]:
        calls.append((url, opts))
        if "playlist" in url:
            return {
                "title": "My Mix",
                "entries": [
                    {
                        "id": "v1",
                        "title": "Get Lucky",
                        "channel": "Daft Punk - Topic",
                        "duration": 248,
                    },
                    {"id": "v2", "title": "Mystery Song", "channel": "random uploader"},
                    {"id": "v3", "title": "[Private video]"},
                ],
            }
        return {"track": "Mystery Song", "artists": ["Real Artist"], "duration": 180}

    playlist = await YouTubeProvider(extract).fetch(PlaylistRef(Source.YOUTUBE, "PLx"), 500)
    assert playlist.name == "My Mix"
    assert [(t.title, t.artists) for t in playlist.tracks] == [
        ("Get Lucky", ["Daft Punk"]),
        ("Mystery Song", ["Real Artist"]),
    ]
    assert calls[0] == (
        "https://www.youtube.com/playlist?list=PLx",
        {"extract_flat": "in_playlist", "playlistend": 501},
    )
    assert [c[0] for c in calls[1:]] == ["https://www.youtube.com/watch?v=v2"]
    assert playlist.warnings == ["1 private or deleted videos were skipped."]


@pytest.mark.anyio
async def test_youtube_provider_empty() -> None:
    with pytest.raises(ProviderError):
        await YouTubeProvider(lambda u, o: {"entries": []}).fetch(
            PlaylistRef(Source.YOUTUBE, "PLx"), 500
        )


class Reader:
    """Stands in for ytdlp_extract; notes which requests came with cookies."""

    def __init__(self, signed_out: Exception | None = None) -> None:
        self.signed_out = signed_out
        self.cookies: list[str | None] = []

    def __call__(self, url: str, extra: dict, *, cookiefile: str | None = None) -> dict:
        self.cookies.append(cookiefile)
        if self.signed_out and cookiefile is None:
            raise self.signed_out
        return {"id": "x"}


def test_songs_are_searched_for_without_the_uploaded_cookies() -> None:
    read = Reader()
    assert SignedOutExtractor(lambda: "cookies.txt", read)("url", {}) == {"id": "x"}
    assert read.cookies == [None]


def test_cookies_are_used_for_what_cannot_be_read_without_them() -> None:
    read = Reader(ProviderError("age limit", needs_login=True))
    search = SignedOutExtractor(lambda: "cookies.txt", read)
    search("url", {})
    search("url", {})
    assert read.cookies == [None, "cookies.txt"] * 2


def test_a_refusal_is_not_answered_with_more_requests_without_cookies() -> None:
    read = Reader(YouTubeRefused("no"))
    search = SignedOutExtractor(lambda: "cookies.txt", read)
    search("url", {})
    search("url", {})
    assert read.cookies == [None, "cookies.txt", "cookies.txt"]


def test_a_refusal_without_cookies_to_fall_back_on_is_reported() -> None:
    read = Reader(YouTubeRefused("no"))
    with pytest.raises(YouTubeRefused):
        SignedOutExtractor(lambda: None, read)("url", {})
    assert read.cookies == [None]


async def test_the_importer_searches_signed_out_and_reads_playlists_signed_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read = Reader()
    monkeypatch.setattr(server, "ytdlp_extract", read)
    importer = server.Importer(
        settings=make_settings(),
        sessions=SessionStore(60),
        queue=AsyncMock(),
        cookiefile=lambda: "cookies.txt",
    )
    app = web.Application()
    running = importer.run(app)
    await anext(running)
    app[api.SERVICES].runner.extract("url", {})
    importer._ytdlp("url", {})
    await running.aclose()
    assert read.cookies == [None, "cookies.txt"]


def test_youtube_is_read_with_the_uploaded_cookies_and_never_writes_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cookies = tmp_path / "cookies.txt"
    text = (
        "# Netscape HTTP Cookie File\n"
        ".youtube.com\tTRUE\t/\tTRUE\t4102444800\tSID\tvalue\n"
    )
    cookies.write_text(text)
    sent = []

    def extract_info(self: yt_dlp.YoutubeDL, url: str, download: bool) -> dict:
        assert download is False
        sent.append(self.cookiejar.get_cookie_header(url))
        return {"id": "x"}

    monkeypatch.setattr(yt_dlp.YoutubeDL, "extract_info", extract_info)
    url = "https://www.youtube.com/playlist?list=PL1"
    before = cookies.stat().st_mtime_ns
    ytdlp_extract(url, {}, cookiefile=str(cookies))
    ytdlp_extract(url, {})
    assert sent == ["SID=value", None]
    assert cookies.read_text() == text and cookies.stat().st_mtime_ns == before
