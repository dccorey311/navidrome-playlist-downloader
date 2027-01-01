from __future__ import annotations

import httpx
import pytest

from navidrome.urls import (
    find_playlist_link,
    MAX_REDIRECTS,
    PlaylistRef,
    Source,
    UrlError,
    fetch_limited,
    parse_playlist_url,
    resolve_spotify_short_link,
)

SP_ID = "37i9dQZF1DXcBWIGoYBM5M"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (f"https://open.spotify.com/playlist/{SP_ID}", PlaylistRef(Source.SPOTIFY, SP_ID)),
        (
            f"https://open.spotify.com/playlist/{SP_ID}?si=abc123",
            PlaylistRef(Source.SPOTIFY, SP_ID),
        ),
        (f"open.spotify.com/intl-de/playlist/{SP_ID}", PlaylistRef(Source.SPOTIFY, SP_ID)),
        (f"https://open.spotify.com/embed/playlist/{SP_ID}", PlaylistRef(Source.SPOTIFY, SP_ID)),
        (
            "https://music.youtube.com/playlist?list=PLabc_DEF-123",
            PlaylistRef(Source.YOUTUBE, "PLabc_DEF-123"),
        ),
        ("https://music.youtube.com/browse/VLPLabc123", PlaylistRef(Source.YOUTUBE, "PLabc123")),
        ("https://www.youtube.com/playlist?list=PLxyz", PlaylistRef(Source.YOUTUBE, "PLxyz")),
        (
            "https://youtube.com/watch?v=dQw4w9WgXcQ&list=PLxyz",
            PlaylistRef(Source.YOUTUBE, "PLxyz"),
        ),
        ("https://youtu.be/dQw4w9WgXcQ?list=PLxyz", PlaylistRef(Source.YOUTUBE, "PLxyz")),
        ("http://www.youtube.com/playlist?list=PLxyz", PlaylistRef(Source.YOUTUBE, "PLxyz")),
    ],
)
def test_accepts_valid(url: str, expected: PlaylistRef) -> None:
    assert parse_playlist_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "",
        "https://evil.example.com/playlist?list=PLxyz",
        "https://open.spotify.com.evil.com/playlist/" + SP_ID,
        "https://evil.com/?u=https://open.spotify.com/playlist/" + SP_ID,
        "https://user:pw@open.spotify.com/playlist/" + SP_ID,
        "https://open.spotify.com:8443/playlist/" + SP_ID,
        "ftp://open.spotify.com/playlist/" + SP_ID,
        "javascript:alert(1)",
        "https://open.spotify.com/track/" + SP_ID,
        "https://open.spotify.com/playlist/short",
        "https://www.youtube.com/watch?v=dQw4w9WgXcQ",
        "https://www.youtube.com/playlist?list=<script>",
        "https://127.0.0.1/playlist?list=PLxyz",
        "https://m.youtube.com/playlist?list=PLxyz",
        "https://x.com/" + "a" * 3000,
    ],
)
def test_rejects_invalid(url: str) -> None:
    with pytest.raises(UrlError):
        parse_playlist_url(url)


def test_short_link_must_be_resolved_first() -> None:
    with pytest.raises(UrlError):
        parse_playlist_url("https://spotify.link/abc")


def _client(handler) -> httpx.AsyncClient:  # type: ignore[no-untyped-def]
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.anyio
async def test_short_link_resolves_through_allowed_hops() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "spotify.link":
            return httpx.Response(307, headers={"location": "https://spotify.app.link/x?a=1"})
        if request.url.host == "spotify.app.link":
            return httpx.Response(
                302, headers={"location": f"https://open.spotify.com/playlist/{SP_ID}?si=1"}
            )
        return httpx.Response(200, text="ok")

    async with _client(handler) as http:
        ref = await resolve_spotify_short_link(http, "https://spotify.link/abc")
    assert ref == PlaylistRef(Source.SPOTIFY, SP_ID)


@pytest.mark.anyio
async def test_short_link_redirect_to_foreign_host_is_rejected() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "spotify.link":
            return httpx.Response(302, headers={"location": "http://169.254.169.254/latest"})
        raise AssertionError("must not fetch foreign hosts")

    async with _client(handler) as http:
        with pytest.raises(UrlError):
            await resolve_spotify_short_link(http, "https://spotify.link/abc")


@pytest.mark.anyio
async def test_short_link_html_fallback() -> None:
    body = f'<html><a href="https://open.spotify.com/playlist/{SP_ID}">open</a></html>'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body)

    async with _client(handler) as http:
        ref = await resolve_spotify_short_link(http, "https://spotify.link/abc")
    assert ref.playlist_id == SP_ID


@pytest.mark.anyio
async def test_redirect_loop_is_bounded() -> None:
    hits = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal hits
        hits += 1
        return httpx.Response(302, headers={"location": "https://spotify.link/again"})

    async with _client(handler) as http:
        with pytest.raises(UrlError):
            await resolve_spotify_short_link(http, "https://spotify.link/abc")
    assert hits == MAX_REDIRECTS + 1


@pytest.mark.anyio
async def test_response_size_is_capped() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 2048)

    async with _client(handler) as http:
        with pytest.raises(UrlError):
            await fetch_limited(
                http, "https://open.spotify.com/x", frozenset({"open.spotify.com"}), max_bytes=1024
            )


OTHER_ID = "0" * 22
LINK = f"https://open.spotify.com/playlist/{SP_ID}?si=abc"


@pytest.mark.parametrize(
    "text",
    [
        LINK,
        f"  {LINK}\n",
        f"Listen to my mix on Spotify! {LINK}.",
        f"(see {LINK})",
        f"<{LINK}>",
        f"open.spotify.com/playlist/{SP_ID}",
        f"spotify:playlist:{SP_ID}",
        f"spotify:user:somebody:playlist:{SP_ID}",
        f"https://open.spotify.com/intl-pt-BR/playlist/{SP_ID}",
        f"{LINK} {LINK}xyz",  # the same playlist, shared twice
        f"{LINK} and my profile https://open.spotify.com/user/somebody",
    ],
)
def test_finds_the_link_in_what_was_pasted(text: str) -> None:
    link = find_playlist_link(text)
    assert parse_playlist_url(link) == PlaylistRef(Source.SPOTIFY, SP_ID)


@pytest.mark.parametrize(
    "text",
    [
        f"{LINK} https://open.spotify.com/playlist/{OTHER_ID}",
        f"{LINK}https://open.spotify.com/playlist/{OTHER_ID}?si=1",
        f"{LINK}\nhttps://www.youtube.com/playlist?list=PLxyz",
        "https://spotify.link/abc https://spotify.link/abd",
    ],
)
def test_two_playlists_at_once_are_refused(text: str) -> None:
    with pytest.raises(UrlError, match="2 playlist links"):
        find_playlist_link(text)


def test_what_is_no_playlist_link_is_still_refused() -> None:
    for text in ("", "hello there", "https://open.spotify.com/track/" + SP_ID,
                 "https://notyoutube.com/playlist?list=PLxyz", "javascript:alert(1)",
                 "https://open.spotify.com.evil.com/playlist/" + SP_ID):
        with pytest.raises(UrlError):
            parse_playlist_url(find_playlist_link(text))
